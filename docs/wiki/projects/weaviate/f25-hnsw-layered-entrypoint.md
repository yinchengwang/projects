---
project: weaviate
feature: hnsw-layered-entrypoint
title: HNSW 图索引：分层导航与入口点
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [hnsw, entryPointID, currentMaximumLayer, levelNormalizer, nodes, findBestEntrypointForNode, initialInsertOnce]
  - path: adapters/repos/db/vector/hnsw/insert.go
    symbols: [generateLevel, pickEntrypoint, GrowLayersTo, SetEntryPointWithMaxLayer]
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [knnSearchByVector, entrypointDistWithRepair, searchLayerByVectorWithDistancer, repairGlobalEntrypoint]
  - path: adapters/repos/db/vector/hnsw/vertex.go
    symbols: [vertex, connections, level, GrowLayersTo]
  - path: adapters/repos/db/vector/hnsw/commit_logger.go
    symbols: [AddNode, SetEntryPointWithMaxLayer]
---

# HNSW 图索引：分层导航与入口点

## 先讲个场景

一个 collection 写入了一百万条向量，用户发来一次最近邻查询。如果只有一张稠密的邻接图，查询得从某个固定起点出发，在几十万节点里逐跳游走——每一跳都要算当前节点所有邻居与查询向量的距离，走几十跳才能靠近目标区域。图的连通性保证了最终能走到，但「从远处走到近处」这段路是纯开销。

HNSW 的解法是把这张图叠成多层：底层（第 0 层）是完整的稠密图，包含所有节点；往上每层是下层的稀疏子集，层数越高节点越少、邻居越少。查询从最高层的唯一入口点出发，在稀疏图上贪心走几步就跨过一大片空间，把「当前最近节点」当作下一层的入口；逐层下降，每一层都用上一层的结果当起点继续贪心，直到第 0 层才用完整候选列表做精确搜索。高层只负责「把入口点挪到目标附近」，不产生最终结果；真正的结果在第 0 层算。

Weaviate 把这套装在 `hnsw` 结构里：一个 `entryPointID` 指向最高层上的全局入口，`currentMaximumLayer` 记录当前最高层号，每个节点是一个 `vertex`，它的 `connections` 按层存各自的邻居表，`level` 记这个节点最高到哪层。这一页盯住四件事：层是怎么随机分配的、入口点是怎么产生和更新的、查询怎么逐层下降、以及图存储的第一步到底读什么。

<figure class="wiki-viz" data-viz="weaviate-hnsw-layer-graph" data-kind="layer-graph" data-title="向量在多层图各有一份邻居副本的分层图"></figure>

## 一句话职责

`hnsw` 用 `levelNormalizer = 1/ln(M)` 与随机数生成每个新节点的层数（`generateLevel`），把节点放进 `nodes[i]` 这个 `vertex` 数组，每个 `vertex` 的 `connections` 按层存邻居；层数超过 `currentMaximumLayer` 的节点经 `SetEntryPointWithMaxLayer` 成为新的全局 `entryPointID`。查询 `knnSearchByVector` 先从 `entryPointID` / `currentMaximumLayer` 出发，用 `ef=1` 在 `level >= 1` 各层做贪心下降、每层只更新入口点不留候选集，最后在第 0 层用 `ef` 宽度搜出 Top-k。

## 机制是什么

### 层数是随机抽出来的，不是数据算出来的

`generateLevel()` 只有一行：`uint8(math.Floor(-math.Log(max(h.randFunc(), 1e-19)) * h.levelNormalizer))`。`randFunc` 默认是 `rand.Float64`，`levelNormalizer` 在构造时算成 `1 / math.Log(float64(uc.MaxConnections))`。这是一个指数分布：层数 0 的节点占绝大多数，每高一层节点数按约 `1/M` 的比例递减。所以最高层很稀疏——通常只有一个节点，它正好就是全局入口点。

这套分配与向量内容无关，只依赖随机数。好处是插入不需要重排已有节点，层数一次性定终身；坏处是 `randFunc` 变成测试里的关键注入点——`entrypoint_test.go`、`insert_test.go`、`delete_test.go` 都用固定 `randFunc` 控制层数来验证入口点晋升与修复逻辑。源码注释还记了一条待办：这个可注入的 `randFunc` 本是为消除墓碑测试偶发性临时加的，标注了「to be removed after fixing WEAVIATE-179」。

### 入口点是「层数最高的那个节点」

`hnsw` 的字段注释写得很直白：`entryPointID` 是最高层上的一个点，新插入的节点若层数更高就会成为新入口，且它的层数总是等于 `currentMaximumLayer`。插入路径在 `insert.go` 里完成这次晋升：新节点层数 `targetLevel` 大于当前最高层时，先 `commitLog.SetEntryPointWithMaxLayer(id, targetLevel)` 把这件事写进提交日志，再把 `h.currentMaximumLayer = targetLevel` 与 `h.entryPointID = id` 更新到内存。顺序是先落日志再改内存——崩溃恢复时靠日志重建入口点。

`initialInsertOnce`（`sync.Once`）保证空图上的第一次插入只发生一次，否则并发导入时多个 goroutine 会互相覆盖入口点。这是入口点维护里最容易被忽略的并发边界：入口点不是「随便挑一个节点」，而是「当前层数最高的节点」，空图上第一个节点的层数是 0，第二个若也是 0 就不该抢入口。

### 每层一份邻居，节点自己记层数

每个 `vertex`（`vertex.go`）的字段顺序是刻意的：`connections` 放最前面，让 GC 只扫描含指针的前缀；后面是 `sync.Mutex`、`level uint16`、`maintenance bool`。`connections` 是 `packedconn.Connections`，它用 `GrowLayersTo(level)` 把内部层数组扩到目标层，每层用变长打包存邻居 ID（按最大 ID 自适应 2/3/4/5/8 字节）。`connectionsAtLevelNoLock(level)` 直接 `GetLayer(uint8(level))` 取某一层邻居表。所以一个高层节点在每一层各有一份邻居列表——这就是「向量在多层图各有一份邻居副本」的物理含义：不是复制向量，而是复制邻接关系。

### 入口点损坏会拖垮整次搜索

`knnSearchByVector` 一开始读 `entryPointID` 与 `currentMaximumLayer`（都加 `RLock`），随后 `entrypointDistWithRepair` 先算入口点到查询向量的距离。若这个节点已被删除或不可用，函数不直接报错退出，而是走 `repairGlobalEntrypoint` 找一个新入口再重试——搜索入口点损坏是常见状态（删除会标记墓碑但图修复是异步的），把它当正常分支处理才能让查询不被偶发删除打断。这个修复路径与插入时的入口点晋升共用一套不变量：新入口必须可用、且位于当前最高层。

<figure class="wiki-viz" data-viz="weaviate-hnsw-descent-trace" data-kind="trace-path" data-title="查询从最高层逐层贪心下降到零层的轨迹"></figure>

## 数据结构长什么样

### `hnsw` 结构里的导航字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `entryPointID` | `uint64` | 全局入口节点 ID，始终处于最高层 |
| `currentMaximumLayer` | `int` | 当前图的最大层号，入口点所在层 |
| `levelNormalizer` | `float64` | `1/ln(M)`，随机数到层数的换算系数 |
| `nodes` | `[]*vertex` | 按 docID 索引的节点数组，元素是 `vertex` 指针 |
| `maximumConnections` | `int` | 非第 0 层每节点最大邻居数 |
| `maximumConnectionsLayerZero` | `int` | 第 0 层单独的（通常更高的）最大邻居数 |
| `efConstruction` / `ef` | `int` / `int64` | 建图期与查询期的候选列表宽度 |
| `initialInsertOnce` | `*sync.Once` | 空图首次插入只做一次 |

字段附近还有一组锁：`deleteLock`、`tombstoneLock`、`deleteVsInsertLock` 等，它们不参与导航逻辑，但决定了入口点更新与删除、压缩之间的互斥关系——`entryPointID` 的读写总在 `RLock` / `Lock` 之内。

### `vertex` 的字段布局

```go
type vertex struct {
    connections packedconn.Connections // 含指针，放最前便于 GC 扫描
    sync.Mutex
    level       uint16   // 该节点的最高层
    maintenance bool     // 是否正在被维护（不可作为入口）
}
```

`packedconn.Connections` 内部是 `upper []LayerData` 加一个下标为 0 的层（源码以 `c.layer(i)` 抽象访问）。`GrowLayersTo(uint8(level))` 把层数组扩展到 `level+1`；`GetLayer(uint8(level))` 返回该层邻居 ID 切片。邻居 ID 用变长打包，按该层最大 ID 选 2/3/4/5/8 字节——这让 64 位 docID 的图在 ID 较小时显著省内存。

### 提交日志里的入口点记录

`commit_logger.go` 定义 `HnswCommitType` 枚举，`AddNode` 与 `SetEntryPointMaxLevel` 是其中两个操作码。`AddNode(id, level)` 写节点创建事件，`SetEntryPointWithMaxLayer(id, level)` 写入口点切换事件。崩溃后从日志重放时，这两类事件重建出 `entryPointID` 与 `currentMaximumLayer`，所以入口点的持久化不依赖图的其余部分是否完整。

### 导航字段与数据字段的分界

把 `hnsw` 的字段按「导航」与「数据」分开看，能看清搜索第一步到底依赖什么。导航侧只有两个标量——`entryPointID` 与 `currentMaximumLayer`——加上一个换算系数 `levelNormalizer`；它们决定「从哪个点、哪一层起步」。数据侧是 `nodes []*vertex`、`cache`、`compressor`、`commitLog`，它们决定「邻居是谁、向量是多少、怎么恢复」。查询在 `RLock` 下只读走导航侧的两个标量就进入下降循环，数据侧按访问到的节点逐个懒加载。这个分界让「起步」极轻：一次查询开头只读两个整数，不需要遍历任何节点。

### 邻居打包的四档宽度

`packedconn.Connections` 按某层邻居 ID 的最大值选字节宽度：源码里 `make([]byte, len(values)*2/3/4/5/8)` 对应五种打包方案，由 `packSchemeAndCount` 把方案与计数塞进头部。`GetLayer(l)` 按方案解回 `[]uint64`。这意味着同一张图里低层（ID 跨度大）可能用 5 或 8 字节，高层（节点少、ID 也少）用 2 或 3 字节——层数越高，邻居表不仅条数少，每条也更窄。`GrowLayersTo(level)` 扩展的是 `upper` 切片，每层一个 `LayerData`，层 0 单独存。这套布局是「高层稀疏」在字节层面的兑现，而不是仅仅少存几条边。

### 维护标志与锁的位置

`vertex` 把 `sync.Mutex` 放在 `connections` 之后、`level` 与 `maintenance` 之前。`markAsMaintenance()` / `unmarkAsMaintenance()` 都在锁内改标志，`isUnderMaintenance()` 加锁读。查询选入口时检查这个标志——这是为什么 struct-layout 图把 `maintenance` 也列出来：它不是普通元数据，而是查询可见性判断的一部分。一个正在连边的高层节点即便层数最高，也不会被选为下降入口。

<figure class="wiki-viz" data-viz="weaviate-hnsw-entry-layout" data-kind="struct-layout" data-title="hnsw 与 vertex 中入口点和各层邻居表的字段布局"></figure>

## 怎么实现的

### 第一步：构造期把随机数换算成层数基准

`New` 构造 `hnsw` 时把 `levelNormalizer` 设为 `1 / math.Log(float64(uc.MaxConnections))`，`randFunc` 设为 `rand.Float64`。`MaxConnections` 就是非第 0 层的邻居上限 M。这个换算保证层数分布的期望与 M 挂钩：M 越大，`ln(M)` 越大，`levelNormalizer` 越小，同一随机数算出的层数越低——即 M 越大，层越稀疏、最高层节点越少。这是 HNSW 论文里「层间压缩比 1/M」的落地方式，用一个对数归一化的随机数一次性完成，不需要为每个节点做循环掷骰子。

### 第二步：插入时先定层，再扩邻居容器

插入路径拿到新节点后，`targetLevel := int(node.level)`，接着 `node.connections.GrowLayersTo(uint8(targetLevel))` 把邻居容器扩到目标层。这两行说明层数在构造节点时就已抽好（`node.level` 来自 `generateLevel`），插入只是按这个层数准备存储。`GrowLayersTo` 只扩不缩，所以一个节点一旦进入高层就始终保有那里的邻居槽位。

扩完容器，插入会算这个节点该从哪个入口开始找邻居。`findBestEntrypointForNode(ctx, currentMaximumLayer, targetLevel, entryPointID, vector, distancer)`（`index.go`）从 `currentMaxLevel` 往 `targetLevel` 逐层下降：每层把当前 `entryPointID` 作为唯一候选（`ef=1`）调 `searchLayerByVectorWithDistancer`，若结果里有可用节点（非 nil、非维护中）就用它替换入口，进入下一层。这步与查询的下降循环同构，只是 ef 固定为 1——插入时只需要一个「足够近的起点」，不需要精确候选集。

### 第三步：入口点晋升与并发保护

`pickEntrypoint`（`neighbor_connections.go`）在新节点层数超过当前最高层时接手：先把新节点标 `maintenance`，再在 `targetLevel > currentMaximumLayer` 时调 `commitLog.SetEntryPointWithMaxLayer(id, targetLevel)`，随后更新 `currentMaximumLayer` 与 `entryPointID`。整个过程在高位层锁内串行，`initialInsertOnce` 保证空图第一次插入不被并发覆盖。晋升之后新节点暂时处于维护状态，直到 `nfc.Do(ctx)` 完成邻居连接才 `unmarkAsMaintenance`——源码专门在晋升前显式解一次维护标记，注释解释这是为错误路径兜底，避免一个处于维护态的节点被当成入口。

晋升还有一个易错边界：提交日志写成功但内存更新失败时，日志里记了新入口、内存还是旧入口。这是可接受的，因为恢复以日志为准；反过来先改内存再写日志则会在崩溃后丢失入口切换。这个顺序在_delete_与并发插入的场景里尤其重要，测试 `entrypoint_concurrent_test.go` 用固定 `randFunc` 反复制造层数跃迁来验证不变量。

### 第四步：查询的第一件事是修入口

`knnSearchByVector` 先检查 `h.isEmpty()`，再在 `RLock` 下读 `entryPointID` 与 `currentMaximumLayer`。紧接着 `entrypointDistWithRepair` 尝试算入口点到查询向量的距离：压缩索引走 `compressor.NewDistancer(searchVec)`，未压缩走 `distToNode`。若距离计算返回 `storobj.ErrNotFound`，说明入口节点已被删除，函数调 `h.handleDeletedDocOfNode` 打墓碑，再 `repairGlobalEntrypoint(entryPointID, allowlist)` 找一个新入口，循环重试。只有 `errNoUsableEntrypoint`（连修复都找不到可用节点）才会让查询返回空结果——这是「图空了」与「入口坏了」两种状态的分界。

### 第五步：高层贪心下降只换入口

查询的核心循环写在 `knnSearchByVector` 里，注释写着「stop at layer 1, not 0」。对 `level := maxLayer; level >= 1; level--` 的每一层：`eps.Reset()` 后只把当前 `entryPointID` 与距离塞进一个容量 10 的最小堆，`ef` 传 1 调 `searchLayerByVectorWithDistancer`。返回的结果堆 `res` 里是一串候选，循环 `res.Pop()` 取第一个非 nil、非维护中的节点，把 `entryPointID` 与 `entryPointDistance` 更新为它然后 `break`——注意这里没有累积候选列表，上一层的候选全部丢弃，只把「最近的那个」作为下一层入口。这正是高层「粗定位」的含义：每一层只回答「从这儿往下走，哪个点离查询最近」，不做 Top-k 比较。

为什么第 0 层不在这个循环里？因为第 0 层要产出最终结果，需要 `ef` 宽度的动态候选集与完整打分，走的是循环之后那段带 `FilterStrategy`（ACORN / PATHSEER / SWEEPING）的搜索路径。把第 0 层混进 `ef=1` 的贪心循环会丢掉 Top-k 候选。这个边界是理解「分层导航」的关键：高层负责把入口挪到目标附近，底层负责在附近精确搜出结果。

### 第六步：`searchLayerByVectorWithDistancer` 里的候选与结果双堆

每一层的贪心由 `searchLayerByVectorWithDistancerWithStrategy`（`search.go`）执行。它从对象池借 `visited` 位图与两个优先队列：`candidates`（最小堆，容量 ef，待扩展）和 `results`（最大堆，容量 ef，当前最好的 ef 个）。先把入口点塞进两个堆，然后算 `worstResultDistance`。主循环不断从 `candidates` 取最近节点，读它的 `connectionsAtLevelNoLock(level)` 拿该层邻居，批量算距离，把比 `worstResultDistance` 更近的邻居加入两堆；当候选距离超过当前最差结果距离时停止扩展。ef 决定 `results` 的宽度——高层传入 1，所以每层的「精确搜索」退化成纯贪心；第 0 层传入查询 ef，才真正保留多个候选。

### 第七步：距离计算与压缩分支

层间下降与第 0 层搜索共用同一套距离抽象。`compressed.Load()` 为真时，`compressorDistancer` 由 `h.compressor.NewDistancer(queryVector)` 生成，距离经量化后的近似向量计算；否则用 `h.distancerProvider.New(queryVector)` 生成 `floatDistancer`，经 `cache` 取原始向量。`searchLayer...` 里还有 `batchDistancer` 批量距离接口，把一层里多个邻居的距离计算合并。这些分支不改变导航结构——无论向量是原始还是压缩，层的划分与入口点的角色都一样；量化只影响「距离算得多准、多快」，这是 b02 量化的主题。

### 第八步：图的存储从哪里起步

一次搜索最先读的数据其实很小：`entryPointID`、`currentMaximumLayer` 两个标量，加上入口节点的 `vertex.connections` 在最高层的邻居表。`hnsw` 的节点数组 `nodes` 按 docID 索引，`h.nodeByID(cand.ID)` 直接取指针。邻居 ID 用 `packedconn` 变长打包，`GetLayer(uint8(level))` 解出该层邻居。所以「搜索第一步读什么」的答案是：读两个导航标量 + 入口节点在该层的打包邻居表，然后才是每个邻居的向量（或从压缩器/缓存解码）。这也是 struct-layout 图要展示的字段顺序：入口点标量在 `hnsw` 里、邻居表在 `vertex.connections` 里、层数在 `vertex.level` 里。

### 第九步：删除与维护对导航的影响

`vertex.maintenance` 是一个布尔标志，`markAsMaintenance` / `unmarkAsMaintenance` 在插入连边期间包住新节点。查询的入口点选择会跳过维护中的节点，高层下降的候选也跳过——否则查询可能停在一个还没连完边的节点上，找不到好邻居。删除节点时先打墓碑、再由清理流程移除所有指向它的边；在清理完成前，入口点可能指向一个已删节点，这正是 `entrypointDistWithRepair` 存在的理由。导航的健壮性因此不来自「数据永远干净」，而来自「脏状态下有修复路径」。

### 第十步：从插入到可查的完整因果链

把十步连起来：插入时 `generateLevel` 抽层 → `GrowLayersTo` 备邻居槽 → 高层 `ef=1` 贪心找起点 → 连边并晋升入口 → 提交日志落盘；查询时读入口与最高层 → 修入口 → 每层 `ef=1` 下降换入口 → 第 0 层 `ef` 宽度精搜 → 返回 Top-k。链条上任何一环断裂都会让搜索失效：层数分布错了最高层不再稀疏，入口点没晋升就会从低层起步，高层若保留候选集就退化成全层精搜，第 0 层若用 `ef=1` 就会丢结果。理解这一页，就是理解这条链上每一步各自守住什么。

### 第十一步：`searchLayer...` 的停止条件

`searchLayerByVectorWithDistancerWithStrategy`（`search.go`）的主循环有两个堆：`candidates` 是待扩展的最小堆，`results` 是当前最好的 ef 个节点的最大堆。它先算 `worstResultDistance`（results 堆底的距离），然后反复从 candidates 取距离最小的节点，读该层邻居、批量算距离，把更近的塞进两个堆。当候选距离已经大于 `worstResultDistance`、且 results 已经装满 ef 个时，继续扩展不可能改进结果，循环停止。这里的停止条件直接解释了两件事：为什么高层传 `ef=1` 时一次只保留一个候选（贪心），以及为什么第 0 层传 `ef=N` 时能返回多个近邻——ef 就是 `results` 堆的容量上限。源码还用对象池借还 `visited` 位图与两个队列，避开每层分配——高频的逐层下降若每层都新建堆，分配本身会成为瓶颈。

### 第十二步：入口点修复的并发交接

`repairGlobalEntrypoint`（`delete.go`）不是简单换一个 ID。它在 `h.Lock` 下重新检查入口是否仍不可用，并用 `allowList` 排除已删除的候选；若并发操作已经先把入口换成了一个可用节点，它就放弃自己的修改，避免覆盖别人的结果。换好之后还要把新入口写进提交日志——源码注释强调内存与日志不能记录不同的入口点。这个「二次检查 + 日志落盘」的模式与插入晋升是同一套纪律：入口点是全局共享状态，任何修改都必须在锁内验证前提并持久化，否则并发删除与插入会把它改回一个坏值。这也解释了为什么 `hnsw` 有 `deleteLock`、`deleteVsInsertLock` 等一组专用锁——它们共同守住「入口点始终是最高层可用节点」这条不变量。

### 第十三步：最大连接数在两层之间的分工

`maximumConnections` 与 `maximumConnectionsLayerZero` 是两个独立字段，注释写明底层「usually higher」。高层图稀疏、邻居少用较低上限就够导航；底层要支撑精确搜索，需要更多出边保证连通与召回。这个分工与层数分布是配套的：随机层数决定每层有多少节点，最大连接数决定每个节点在每层连多少边——前者管稀疏度，后者管局部连通性。查询在高层贪心时只触及少量边，成本由 `maximumConnections` 控制；第 0 层精搜触及的边多，成本由 `maximumConnectionsLayerZero` 控制。把两者拆开，才能在「高层跳得远」与「底层找得准」之间独立调参。

### 空图首次插入的 `initialInsertOnce`

`hnsw` 里有一个专门的 `initialInsertOnce *sync.Once`，注释写明它的用途：让空图上的第一次插入只发生一次，否则并发导入时多个 goroutine 会各自把入口点写成自己，后写的覆盖先写的，图里留下一个没有出边的孤儿入口。这个字段与入口点晋升是两条不同的路径——晋升发生在「新节点层数更高」时，`initialInsertOnce` 处理的是「图里还没有任何节点」这个起点状态。删除路径里还有 `bootstrapEntrypoint`（`delete.go`）作为兜底：当最后一个可用节点被删、只剩一个节点时，把它重新扶正为入口并写日志。三者合起来覆盖入口点的三种边界：从无到有、被更高层取代、被删到只剩一个。理解入口点不能只看晋升那一行，要把这三条写入路径一起看，才知道它在任何状态下都有明确的产生者。

## 一次操作里数据怎么变

拿一张只有 5 个节点、最高层为 2 的图做一次查询，观察入口点与候选集在各层的变化。

| 步 | 层 | 入口点 | 本层 ef | 候选集留存 | 结果 |
|---|---|---|---|---|---|
| 0 | — | `entryPointID = E`（层 2） | — | — | 读两个导航标量 |
| 1 | 2 | E → A | 1 | 丢弃 | A 成为层 1 入口 |
| 2 | 1 | A → B | 1 | 丢弃 | B 成为层 0 入口 |
| 3 | 0 | B | ef（如 64） | 保留 64 个 | 精搜出 Top-k |

第 1、2 步的「候选集丢弃」是分层的精髓：每层只把最近的一个点传下去，不把这一层见过的其他候选带下去。高层图稀疏，从 E 走两跳就跨过半个空间；若把候选集层层累加，就退化成在一张稠密图上做宽搜索，分层的加速消失。

### 入口点晋升时的状态变化

再看一次层数更高的插入。原入口 E 在层 2，新节点 N 抽到层 3：

| 步 | `currentMaximumLayer` | `entryPointID` | 提交日志 |
|---|---|---|---|
| 插入前 | 2 | E | 已有 E 的 AddNode |
| `generateLevel` 得 3 | 2 | E | — |
| `SetEntryPointWithMaxLayer(N, 3)` | 2 | E | 写入切换事件 |
| 内存更新 | **3** | **N** | 切换事件已落盘 |
| N 标维护 → 连边 → 解维护 | 3 | N | AddNode / ReplaceLinks 事件 |

注意提交日志先于内存更新：崩溃若发生在两者之间，重放会以日志里的 N 为新入口。内存里 N 短暂处于维护态，此时查询若读到了 N 会跳过它——但内存更新与维护标记在同一临界区内，实际不会读到「入口是 N 且 N 仍维护」的窗口。

### 入口点损坏时的修复

若 E 被删除但 `entryPointID` 还指向它：查询第 0 步算出 `ErrNotFound` → `handleDeletedDocOfNode` 打墓碑 → `repairGlobalEntrypoint` 从最高层找一个未删、非维护的节点 E' → 重试距离计算 → 正常下降。若整个图都被删空，`errNoUsableEntrypoint` 让查询返回空结果而不是报错。这条路径把「删除是标记、清理是异步」造成的暂时不一致挡在查询之外。

### 从插入到下降的完整数据流

把入口点当成一条贯穿始终的数据线，可以看清它在哪几步被写、在哪几步被读。插入侧：`generateLevel` 抽层 → 新节点层数超过 `currentMaximumLayer` → `SetEntryPointWithMaxLayer` 写日志 → 内存 `entryPointID` / `currentMaximumLayer` 更新 → 节点标维护、连边、解维护。查询侧：读这两个标量 → 修复坏入口 → 高层逐层把它们更新成更近的节点 → 第 0 层用最终入口启动精搜。整条线里 `entryPointID` 只有一个写者（晋升路径）和多个读者（查询、插入找起点、缓存预填），所以源码用 `RLock` 包住读取、用独立的临界区串行化晋升——这是它能保持「入口始终是最高层节点」这个不变量的机制保障。

## 关键取舍

### 取舍一：层数随机而非按数据密度分配

按数据分布分层能让每层更均匀，但每次插入都要重算邻居并可能重排节点，破坏增量性。随机指数分布让层数一次性定终身、插入只影响局部。代价是层数分布有长尾——极少数节点层数很高，承担大部分跨层导航；这也是全局入口点只有一个的原因：最高层通常就一个节点。

### 取舍二：高层 ef=1、底层 ef=N

高层若用大 ef 能让入口点更准，但每层都维护候选集会让成本逼近底层精搜。Weaviate 固定 `ef=1`，把高层压缩成「纯贪心挪入口」，把搜索努力全部留到第 0 层。代价是入口点可能不是该层真正最近的点——但「足够近」已能把第 0 层搜索带到正确区域，这是精度与成本的务实交换。

### 取舍三：入口点持久化走提交日志而非图状态

入口点可从图重算（找层数最高的节点），但重算要扫全图；把它单独记成日志事件让恢复只需重放事件流。代价是内存与日志之间有一个短暂的不一致窗口，且晋升顺序必须先日志后内存。这是典型的「用可重放的增量日志换恢复速度」。

### 取舍四：维护标志挡住在建节点

节点连边期间标 `maintenance`，让查询跳过它，避免搜到半建好的图。代价是这类节点在插入高峰里短时间不可查——对最终一致性可接受。配合 `deleteVsInsertLock` 与墓碑机制，整个导航结构在并发删除、插入、压缩下保持「要么可用、要么有修复路径」。

## 边界与常见误解

**误解一：以为层数由向量分布决定。** 不是。`generateLevel()` 只用 `randFunc` 与 `levelNormalizer`，与向量内容完全无关。层数是一次性抽定的，插入不会因为数据变化而改层。

**误解二：以为多层图存了多份向量。** 不是。每个节点只有一个 `vertex`，向量从 `cache` 或压缩器按 docID 取；多的是 `connections` 按层的邻居表。`GrowLayersTo` 扩的是邻接层的容器，不是向量副本。

**误解三：以为高层搜索会累积候选集。** 不会。`knnSearchByVector` 在 `level >= 1` 每层 `eps.Reset()`、`ef=1`，只把最近的一个结果设为下一层入口，上一层的候选全部丢弃。只有第 0 层才用 `ef` 宽度保留候选。

**误解四：以为入口点是随便选的起点。** 不是。它始终是层数最高的节点，由 `currentMaximumLayer` 与 `entryPointID` 成对维护，晋升时先写 `SetEntryPointWithMaxLayer` 日志再改内存。`initialInsertOnce` 防止并发插入覆盖它。

**误解五：以为入口点损坏会让查询报错。** 不会。`entrypointDistWithRepair` 在遇到已删节点时打墓碑并 `repairGlobalEntrypoint` 找新入口重试；只有全图无可用节点才返回空结果。这是删除异步清理下的常态分支。

**误解六：以为第 0 层也走 `ef=1` 的下降循环。** 源码注释明确写「stop at layer 1, not 0」。第 0 层走的是后面带 FilterStrategy 的完整搜索路径，否则 Top-k 会被贪心剪掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/index.go` | `hnsw` | 导航字段与全局锁的容器 |
| `adapters/repos/db/vector/hnsw/index.go` | `entryPointID` / `currentMaximumLayer` | 全局入口与最高层，成对维护 |
| `adapters/repos/db/vector/hnsw/index.go` | `levelNormalizer` | `1/ln(M)`，随机数到层数的系数 |
| `adapters/repos/db/vector/hnsw/index.go` | `nodes` | 按 docID 索引的 `vertex` 数组 |
| `adapters/repos/db/vector/hnsw/index.go` | `findBestEntrypointForNode` | 插入时逐层找起点 |
| `adapters/repos/db/vector/hnsw/insert.go` | `generateLevel` | 指数分布的层数抽取 |
| `adapters/repos/db/vector/hnsw/insert.go` | `pickEntrypoint` | 高层插入时晋升入口 |
| `adapters/repos/db/vector/hnsw/search.go` | `knnSearchByVector` | 逐层下降 + 第 0 层精搜的主流程 |
| `adapters/repos/db/vector/hnsw/search.go` | `entrypointDistWithRepair` | 入口点损坏时的修复重试 |
| `adapters/repos/db/vector/hnsw/search.go` | `searchLayerByVectorWithDistancer` | 单层贪心（候选/结果双堆） |
| `adapters/repos/db/vector/hnsw/vertex.go` | `vertex` / `connections` / `level` | 节点字段布局与按层邻居表 |
| `adapters/repos/db/vector/hnsw/commit_logger.go` | `AddNode` / `SetEntryPointWithMaxLayer` | 节点与入口点切换的持久化事件 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/vector/hnsw/` 下入口点、层数生成与分层搜索的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分层图、层数指数分布与贪心下降的原始算法。
- [Weaviate 文档：向量索引](https://docs.weaviate.io/weaviate/manage-data/vector-index)：HNSW 配置项（efConstruction、maxConnections）的含义。
- [HNSW 算法图解](https://www.pinecone.io/learn/series/faiss/hnsw/)：分层导航与 ef 参数的直观说明。

## 与主核 / AI 的关系

主核 `engine/db/` 的向量索引也走图搜索，但没有 Weaviate 这样显式的多层入口点状态机。对照这一页，五条工程启示：

1. **分层是「粗定位 + 精搜」的职责分离。** 高层 ef=1 只挪入口、底层 ef=N 才出结果。让 agent 设计多阶段检索时，明确每阶段产出什么（入口 vs 候选 vs 结果），不要混用同一套宽度。

2. **随机层级换取增量性。** 层数一次抽定、不随数据重算，让插入保持局部。agent 的长期记忆若用分层结构，随机层级比按内容重排更容易做到并发安全与增量更新。

3. **关键导航状态要可重放。** 入口点单独记日志事件、恢复时重放，比从全图重算便宜。给 agent 的状态机把「当前入口/当前阶段」做成可持久化事件，崩溃后能续跑。

4. **脏数据下要有修复路径而非直接失败。** 入口点指向已删节点是常态，`entrypointDistWithRepair` 打墓碑再找新入口。agent 检索系统面对的索引总有删除与重建中的节点，把「修复重试」写成一等公民，比假设数据干净更健壮。

5. **维护标志是并发可见性的一部分。** 在建节点标 `maintenance`，让查询跳过半建好的图。agent 若做增量建索引，需要类似的「可见性闸门」，否则读者会读到不一致的中间态——这与数据库的 MVCC 是同一类问题的不同解法。
