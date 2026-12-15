---
project: weaviate
feature: hnsw-greedy-insert
title: HNSW 插入：贪心建图与邻居选择启发式
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/insert.go
    symbols: [addOne, findBestEntrypointForNode, publishNode, generateLevel, markAsMaintenance]
  - path: adapters/repos/db/vector/hnsw/neighbor_connections.go
    symbols: [neighborFinderConnector, doAtLevel, pickEntrypoint, writeLayer, connectNeighborAtLevel, maximumConnections]
  - path: adapters/repos/db/vector/hnsw/heuristic.go
    symbols: [selectNeighborsHeuristic, closestFirst, denyList, returnList]
  - path: adapters/repos/db/vector/hnsw/commit_logger.go
    symbols: [AddNode, ReplaceLinksAtLevel, AddLinkAtLevel, SetEntryPointWithMaxLayer]
  - path: adapters/repos/db/vector/hnsw/vertex.go
    symbols: [vertex, GrowLayersTo, appendConnectionAtLevelNoLock, connections]
---

# HNSW 插入：贪心建图与邻居选择启发式

## 先讲个场景

一批向量要写进已有的 HNSW 图，图里已经有几万个节点、最高层有唯一入口点。新点不能凭空挂一个邻居了事——它得先找到「靠近自己的那一片区域」，再从那片区域里挑出合适的连接对象，否则图会退化成一条链或者一坨稠密团：前者查询要走很多跳，后者每跳要算太多距离。

Weaviate 的做法是逐条增量建图，每条插入分两拍：第一拍从全局入口点出发，在高层用 `ef=1` 贪心下降到目标层，把「离新向量最近的那个已存在节点」当作搜索起点；第二拍以这个起点做一次 `efConstruction` 宽度的层内搜索，拿到一批候选邻居，再用一套「多样性优先」的启发式把它们剪到上限以内，最后把新点写进图、给它的每个邻居补一条反向边。整个过程 incremental：只动新点和它选中的邻居，不重排已有节点。

这一页盯住四个问题：贪心起点是怎么找出来的；候选邻居为什么不能按距离截取最近的 M 个；双向边是怎么在同一条插入路径里建立的；以及访问标记和并发锁怎样保证一次插入的搜索边界可控。

<figure class="wiki-viz" data-viz="weaviate-insert-greedy-machine" data-kind="step-machine" data-title="新点先搜候选再剪枝双向连边的增量建图推进过程"></figure>

## 一句话职责

`addOne` 用 `findBestEntrypointForNode` 从全局入口贪心下降到目标层，构造 `neighborFinderConnector`；`doAtLevel` 在每层调 `searchLayerByVectorWithDistancer` 搜出候选、用 `selectNeighborsHeuristic` 按「候选到查询的距离 vs 候选彼此的距离」剪枝，再经 `writeLayer` 写本层邻居表、`connectNeighborAtLevel` 给邻居补反向边，全程以 `commitLog` 的 `ReplaceLinksAtLevel` / `AddLinkAtLevel` 事件落盘，实现局部、并发安全、边数有上限的增量建图。

## 机制是什么

### 插入是「找起点 + 找邻居 + 连双向边」三段式

一次 `addOne` 的主线很清楚：第一次插入走 `insertInitialElement` 直接建单点图；此后读全局 `entryPointID` 与 `currentMaximumLayer`，`generateLevel()` 抽目标层，`GrowLayersTo` 扩邻居容器，`findBestEntrypointForNode` 找起点，然后 `newNeighborFinderConnector(...)` 执行 `nfc.Do(ctx)` 逐层连边，最后若目标层更高就晋升入口点。

`nfc.Do` 的循环从 `min(targetLevel, currentMaximumLayer)` 降到 0，逐层调 `doAtLevel`。这保证一个新点只在自己达到的层上连边——层数低的新点不会去底层以上的层里插一脚，高层稀疏性得以保持。层数高的新点则在每一层都做一次搜索与连接，相当于在每层都成为图的一部分。

### 贪心起点：`ef=1` 的逐层下降

`findBestEntrypointForNode`（`index.go`）从 `currentMaxLevel` 降到 `targetLevel`；每层把当前 `entryPointID` 塞进容量 1 的最小堆 `eps`，调 `searchLayerByVectorWithDistancer` 时传入 `ef=1`。结果堆 `res` 里若首个非 nil、非维护中的节点就更新 `entryPointID` 进入下一层。它和查询的下降循环同构，唯一区别是终点不是第 0 层，而是新点的目标层；且每层只留一个候选——插入只需要「足够近的起点」，不需要 Top-k。

`neighborFinderConnector` 还有自己的 `pickEntrypoint`：它在 `doAtLevel` 的非墓碑清理分支里先于搜索调用，处理的是「入口点恰好是被删节点或维护中的空节点」这类脏状态。`tryEpCandidate` 若发现候选不可达就打墓碑，`repairGlobalEntrypoint` 换一个；实在没有可用节点就 `bootstrapEntrypoint` 让新点自己成为入口。起点寻找因此不是「读一个 ID 就用」，而是带修复的重试。

### 邻居选择不是截取最近的 M 个

`neighborFinderConnector.doAtLevel` 拿到搜索结果后调 `selectNeighborsHeuristic(results, maxConnections-total, denyList)`。这个函数先把输入的最大堆倒进 `closestFirst` 最小堆，然后按距离从近到远逐个考虑候选：对每个候选 `curr`，遍历已选中的 `returnList`，若存在某个已选邻居 `item` 满足 `peerDist < distToQuery`（`distToQuery` 是候选到查询点的距离，`peerDist` 是候选与已选邻居的距离），就认为「这个候选被更近的已选邻居遮挡了」，跳过它；否则收下。直到收满 `max` 个或候选耗尽。

这就是 Heuristic 的核心规则：**保留彼此分散的近邻，而不是一簇挤在一起的近邻**。直观解释：如果新点和候选 A、B 都在同一侧，且 A 比 B 更靠近新点，那么连 A 已经覆盖了那个方向；B 提供的额外信息很少。启发式把 B 筛掉，把名额留给另一个方向的候选。这让图的出边指向多个方向，查询从任一方向进入都能继续靠近目标。源码里这条规则对压缩索引用 `bag.Distance`、对未压缩索引用 `h.distancerProvider.SingleDist` 算 `peerDist`，两条分支逻辑一致。

一个容易忽略的边界是 `allAtZero`：`heuristic.go` 注释专门处理「所有候选到查询距离都是 0」的质量重复点——此时 `peerDist < distToQuery` 永远不成立，O(n²) 的互距循环被跳过，避免无意义的重复计算，但结果不变。这是从 issue #670 的真实 bug 里补出来的。

### 候选中排除新点自己

`addOne` 构造 connector 时传的 `denyList` 是 `helpers.NewAllowList(id)`——新点把自己列入拒绝名单。`selectNeighborsHeuristic` 和 `connectNeighborAtLevel` 都会跳过 denyList 里的 ID。原因是并发插入下，另一个 goroutine 可能已经把新点连成自己的邻居；若这次搜索又从邻居回到新点自己，启发式会把自己当候选，形成自环或重复边。拒绝名单把这个回路堵住。

### 边数上限分两层

`maximumConnections(level)` 在第 0 层返回 `maximumConnectionsLayerZero`（构造时是 `2*MaxConnections`），其余层返回 `maximumConnections`。启发式剪枝时用的上限就是它减去 `total`（墓碑清理分支里已经保留的旧邻居数）。底层允许更多出边，因为第 0 层承载精确搜索、需要局部连通性；高层只需导航，较少的边就够跨空间跳跃。上限是「软」的——启发式可能因为候选不足而返回少于上限的邻居数，但绝不会超过。

### 双向边在 `writeLayer` 与 `connectNeighborAtLevel` 里同步建立

`writeLayer` 把选中的邻居写进新点自己的 `connections.ReplaceLayer`，并记一条 `ReplaceLinksAtLevel` 提交日志。紧接着 `doAtLevel` 对每个邻居调 `connectNeighborAtLevel`：邻居若未满，直接 `appendConnectionAtLevelNoLock` 追加并记 `AddLinkAtLevel`；邻居若已满，就把「新点 + 邻居现有的全部连接」塞进一个最大堆，再跑一次 `selectNeighborsHeuristic` 重选，清空邻居本层连接后写回。于是「新点连谁，谁也连新点」在一条插入路径内闭环。跳过的是墓碑节点和自连接（`skipNeighbor`）——给一个正在被清理的节点补边只会增加后续清理负担，甚至踩到刚被置 nil 的指针。

### 访问标记界定一次搜索的边界

`doAtLevel` 在搜索前从对象池借 `visited` 位图，`processRecursively` 用 `visited.CheckAndVisit(id)` 决定某个邻居是否已展开过。墓碑清理分支里先把新点自己和它的现存邻居标记为已访问，再递归展开被删邻居的邻居——这样搜索只覆盖「与新点邻居相邻、且尚未访问」的那一圈，不会把所有被删点重新扫一遍。`visited` 用池借还，避免每层分配。对普通插入分支，`searchLayerByVectorWithDistancer` 内部同样借还 `visited` 与 `visitedExp`，边界由堆的停止条件而非固定跳数决定：当候选距离已经大于当前最差结果距离时停止扩展。

<figure class="wiki-viz" data-viz="weaviate-insert-prune-flow" data-kind="flow-chart" data-title="邻居超出上限时按多样性剪枝保留的分叉判定流程"></figure>

### 日志落盘先于内存可见

`writeLayer` 在节点锁内先 `ReplaceLayer` 再 `ReplaceLinksAtLevel`；`connectNeighborAtLevel` 在邻居锁内先追加连接再 `AddLinkAtLevel`；`publishNode` 先 `commitLog.AddNode` 再把节点写进 `h.nodes`。这个「先日志、后内存」的顺序贯穿插入路径：崩在两者之间时，恢复以日志为准，不会留下「内存有边、日志没有」的幽灵连接。节点标 `maintenance` 的窗口则让查询跳过尚未连完边的新点——这是可见性闸门，不是逻辑删除。

## 数据结构长什么样

### `neighborFinderConnector` 是一次插入的运行态

| 字段 | 作用 |
|---|---|
| `nodeID` / `node` | 正在插入的新点 ID 与 `vertex` 指针 |
| `entryPointID` / `entryPointDist` | 本层搜索起点与到新向量的距离 |
| `distancer` | 压缩分支下由压缩器生成的距离器 |
| `targetLevel` / `currentMaxLevel` | 新点层数与当前图最高层，决定 `Do` 的循环范围 |
| `denyList` | 拒绝名单，含新点自己；墓碑清理时含整批被删点 |
| `tombstoneCleanupNodes` | 是否为墓碑清理模式，决定 `doAtLevel` 走哪条分支 |
| `processedIDs` | 墓碑清理时跨 worker 去重的 `sync.Map` |
| `connectionsBuf` / `pendingBuf` / `snapshotBuf` | 复用缓冲，避免每层分配 |

### `vertex` 的邻接容器

每个 `vertex` 的 `connections` 是 `packedconn.Connections`，按层存邻居 ID。插入时 `GrowLayersTo(targetLevel)` 扩层，写入走 `ReplaceLayer(level, links)` 与 `appendConnectionAtLevelNoLock(level, id, max)`；后者在满时按方案截断。邻居的反向连接若触发重选，则走 `resetConnectionsAtLevelNoLock` + `appendConnectionsAtLevelNoLock`。同一层的邻居数因此始终受 `maximumConnections(level)` 约束。

### 搜索结果的两个堆

`searchLayerByVectorWithDistancerWithStrategy` 从对象池借 `candidates`（最小堆，待扩展）和 `results`（最大堆，当前最好的 ef 个）。`candidates` 按距离从小到大弹出，`results.Top()` 始终是当前最差结果；`worstResultDistance` 是它的距离。启发式的输入就是 `results`——它拿到的是「当前最好的 ef 个近邻」，再由启发式在其中挑多样子集。这与查询第 0 层共用同一套堆结构，区别只在 ef 的取值：插入传 `efConstruction`，高层下降传 1。

### 提交日志的邻接事件

`commit_logger.go` 提供 `AddNode`、`ReplaceLinksAtLevel`、`AddLinkAtLevel`、`ClearLinksAtLevel`、`SetEntryPointWithMaxLayer` 等事件。一次插入至少写一条 `AddNode`（`publishNode`），每层写 `ReplaceLinksAtLevel`（新点侧）与若干 `AddLinkAtLevel`（邻居侧），若新点层数更高再写一条 `SetEntryPointWithMaxLayer`。重放这些事件即可重建图结构，这是下一页「提交日志恢复」的基础。

### 对象池里的可复用缓冲

一次插入涉及大量临时结构：`pqResults` 提供候选/结果堆，`pqHeuristic` 提供启发式的最小堆，`pqItemSlice` 提供已选项切片，`visitedLists` 提供访问位图，`tempVectors` 提供批量距离数组，`floatBatchDistancers` 提供批量距离器。它们都在 `searchLayer...`、`selectNeighborsHeuristic`、`processRecursively` 结束时归还池中。这些缓冲不参与语义，却决定了插入能不能在高并发下避免 GC 抖动——高层逐层下降每层都要借还一次，若每次新建堆，分配本身就会成为瓶颈。`connectionsBuf`、`pendingBuf`、`snapshotBuf` 则是 connector 自带的复用切片，避免每层递归时重复分配邻接数组。

### 维护标志与锁的层次

`vertex` 的 `maintenance` 布尔字段由 `markAsMaintenance` / `unmarkAsMaintenance` 在节点锁内翻转，`isUnderMaintenance` 加锁读取。它和 `h.tombstones` 墓碑表是两套完全独立的可见性机制：前者标记「在建、暂不可读」，后者标记「已删、待清理」。插入路径上，`deleteVsInsertLock` 的读锁让多个插入可并行、却与删除互斥；`shardedNodeLocks` 按 ID 分片保护 `h.nodes` 的读写；节点自身的 `sync.Mutex` 保护邻接表。三层锁加一个标志，构成增量建图的并发骨架。

<figure class="wiki-viz" data-viz="weaviate-insert-candidate-state" data-kind="collection-state" data-title="插入搜索时候选集与已访问集随推进变化的状态图"></figure>

## 怎么实现的

### 第一步：入口守卫与首次插入

`addOne` 持 `compressActionLock.RLock` 与 `deleteVsInsertLock.RLock`，用 `initialInsertOnce.Do` 处理空图：若 `isEmpty()` 则 `insertInitialElement` 写 `SetEntryPointWithMaxLayer(id, 0)` 与 `AddNode`，设 `entryPointID=id`、`currentMaximumLayer=0`，直接返回。并发导入时多个 goroutine 只有第一个走到这里，其余在 `Once` 外等待后看到非空图，进入正常插入。这解决的是「空图上多个插入互相覆盖入口点」的起点竞态。

### 第二步：读取导航状态并准备容器

从 `RLock` 下读 `entryPointID` 与 `currentMaximumLayer`；若 `id` 超出当前 `nodes` 长度，先 `growIndexToAccomodateNode` 扩容（批量插入路径可能已扩过，这里做兜底）。然后 `targetLevel := int(node.level)`（层数在 `AddBatch` 里由 `generateLevel` 抽定），`node.connections.GrowLayersTo(uint8(targetLevel))` 把邻接容器扩到目标层。这两步只准备存储，不对外可见。

### 第三步：找起点并处理坏入口

`findBestEntrypointForNode` 从最高层降到目标层、每层 `ef=1` 贪心；随后 `pickEntrypoint(ctx, min(targetLevel, currentMaximumLayer))` 再确认这个起点可用：维护中且该层无连接的节点会被跳过，`tryEpCandidate` 遇到已删节点打墓碑，`repairGlobalEntrypoint` 换候选，`bootstrapEntrypoint` 兜底到「新点自己成为入口」。若 `nfc.bootstrapped` 为真说明图里原本没有可用节点，直接返回——新点已经通过 `insertInitialElement` 类似的路径成为入口，无需连边。

### 第四步：标记维护并发布节点

`node.markAsMaintenance()` 后 `publishNode(id, node, vector)`：`commitLog.AddNode(id, node.level)` 落盘后把 `node` 写进 `h.nodes[id]`，再 `Preload` 向量到缓存或压缩器。维护标志让查询与入口选择跳过这个尚未连完边的节点；`defer node.unmarkAsMaintenance()` 保证错误路径也能清除标志。注意这里「发布」先于「连边」——图中已经有这个点，但它的邻居表还是空的，其他插入可能已经连到它，所以入口选择里专门有 `acceptUnlinked` 逻辑处理这种状态。

### 第五步：逐层搜索候选

`nfc.Do(ctx)` 从 `min(targetLevel, currentMaximumLayer)` 降到 0 逐层执行 `doAtLevel`。非墓碑清理分支：`pickEntrypoint` → 把起点塞进容量 1 的最小堆 → `searchLayerByVectorWithDistancer(ctx, nodeVec, eps, efConstruction, level, nil, distancer)`。搜索内部从 `candidates` 弹最近节点，读该层 `connections`，批量算距离，满足 `dist < worstResultDistance || results.Len() < ef` 就入堆；`visited` 位图防止重复展开。停止条件是 `dist > worstResultDistance && results.Len() >= ef`——候选已经不可能改进结果。

### 第六步：启发式剪枝

`selectNeighborsHeuristic(results, maxConnections-total, denyList)` 把 `results` 倒入最小堆 `closestFirst`，再逐个考察：若候选与任一已选邻居的距离小于候选到新向量的距离，说明它被「遮挡」，跳过；否则收下。`denyList` 排除新点自己。压缩索引走 `bag.Distance`，未压缩走 `distancerProvider.SingleDist`。`allAtZero` 特判让全零距离场景跳过 O(n²) 循环。剪枝结果被写回输入 `input`（即 `results`），供下一步连边使用。

这一步是整页的核心：**上限不是硬截断，而是多样性筛选**。截断最近的 M 个会让所有出边指向同一簇，图在某些方向上没有出口；启发式用「候选彼此也相距足够远」作为保留条件，把有限度数花在不同方向上。

### 第七步：写本层邻居表

`writeLayer(level, neighbors)` 在 `n.node.Lock()` 内完成：先把选中的邻居列表准备好，若还有空位且节点已有并发插入追加的连接，则按到达顺序补齐；然后 `connections.ReplaceLayer(level, links)` 并记 `ReplaceLinksAtLevel` 日志。锁保证「写邻居表」与「记日志」在同一临界区，重放顺序与实际连边顺序一致。注释里强调：被丢弃的多余链接所在节点仍然连着本节点，图不会单向失联。

### 第八步：给邻居补反向边

`doAtLevel` 对 `neighborsCpy` 里每个 `neighborID` 调 `connectNeighborAtLevel`。`skipNeighbor` 先排除自连接、nil 节点与墓碑节点。邻居未满时 `appendConnectionAtLevelNoLock` 追加并记 `AddLinkAtLevel`；邻居已满时构造最大堆 `candidates`（含新点与邻居现有全部连接），按距离调 `selectNeighborsHeuristic` 重选，`resetConnectionsAtLevelNoLock` 清空后 `appendConnectionsAtLevelNoLock` 写回，并逐条记 `AddLinkAtLevel`。如果邻居的层号低于当前层（删除重分配可能出现），先 `upgradeToLevelNoLock` 补齐层。

### 第九步：更新下降入口点

连边后取 `neighborsCpy[len-1]` 作为下一层的 `entryPointID`（除非它就是新点自己）。这是因为底层搜索的结果堆按距离排序，最后一个是「本层找到的最近候选」——把它作为下一层入口，让逐层下降持续贴近新向量。若 `neighbors` 为空（所有候选都被删），保留原入口不变。

### 第十步：入口点晋升

`nfc.Do` 完成后显式 `node.unmarkAsMaintenance()`，然后检查 `targetLevel > currentMaximumLayer`：在写锁内二次确认后先 `commitLog.SetEntryPointWithMaxLayer(id, targetLevel)`，再更新内存 `entryPointID` / `currentMaximumLayer`。顺序与 f25 一致：日志先于内存，崩溃恢复以日志为准。二次确认防止 `RLock` 释放到 `Lock` 获取之间被别的晋升抢先。

### 第十一步：墓碑清理复用同一条连接路径

`reconnectNeighboursOf` 构造的 connector 带 `tombstoneCleanupNodes=true`，`doAtLevel` 走另一条分支：不从头搜索，而是把待清理节点自己的现存邻居作为 `extraIDs` 保留，把它们指向的被删邻居放进 `pendingBuf`，用 `processRecursively` 递归找更远的活节点补位，最后同样经过 `selectNeighborsHeuristic` → `writeLayer`。这说明「插入连边」与「删后重连」共用一套启发式与写层代码，只是候选来源不同——这也是 f28 删除页的技术前提。

### 第十二步：插入路径的并发纪律

`deleteVsInsertLock` 让删除与插入互斥：删除打墓碑时不允许插入同时补边，避免给即将清理的节点连线。`shardedNodeLocks` 按节点 ID 分片，细粒度保护 `h.nodes[id]` 的读写；节点自身的 `sync.Mutex` 保护邻接表。`maintenance` 标志填补了「节点已发布但边未连完」的可见性窗口。三层锁加一个标志，让增量建图在并发下保持「邻居表要么完整、要么被查询跳过」。

## 一次操作里数据怎么变

拿一张已有 A、B、C、D 四个节点、入口为 A 的图，插入新点 N（目标层 0，M=3）观察状态推进。

| 步 | 入口点 | 候选集（`results`） | 已访问集 | 动作 |
|---|---|---|---|---|
| 0 | A | 空 | 空 | `addOne` 读导航状态，N 标维护并发布 |
| 1 | A | {A} | {A} | `pickEntrypoint` 确认 A 可用 |
| 2 | A | {A, B, D} | {A, B, C, D} | `searchLayer...` 从 A 展开邻居 |
| 3 | A | {A, C, D}（B 被 A 遮挡而剔除） | 不变 | `selectNeighborsHeuristic` 剪枝 |
| 4 | A | 写回 N 的层 0 邻居表 | 归还池 | `writeLayer` + `ReplaceLinksAtLevel` |
| 5 | A | 邻居 A/C/D 各补一条回 N 的边 | — | `connectNeighborAtLevel` + `AddLinkAtLevel` |
| 6 | 若 N 层更高则 N | — | — | 入口点晋升（本例目标层 0，不晋升） |

关键观察：第 2 步的 `visited` 集一旦标记就不再重复展开，一次插入搜索的边界就止于「从入口可达且未被访问」的节点；第 3 步剪掉的 B 不是因为远，而是因为它与更近的 A/D 挤在同一方向；第 5 步的反向边让 N 既可达邻居、邻居也可达 N。

### 剪枝前后的邻居表对比

假设候选到新点的距离是 A=0.2、B=0.25、C=0.4、D=0.45，而 B 与 A 的距离只有 0.05：

| 候选 | 到新点距离 | 与已选邻居最近距离 | 判定 |
|---|---|---|---|
| A | 0.2 | — | 收下 |
| B | 0.25 | 0.05 < 0.25 | 被 A 遮挡，跳过 |
| C | 0.4 | 0.3 > 0.4? 否 | 收下 |
| D | 0.45 | 与 A/C 均 > 0.45? 视实际 | 视实际收下或跳过 |

`good` 的判据是「对所有已选项，peerDist 都不小于 distToQuery」。B 因为距离 A 太近而被筛掉；名额让给了更分散的 C、D。这解释了为什么邻居上限不是「截最近的 3 个」——那样会选 A、B、C，丢掉 D 这个方向。

### 一次插入的日志事件序列

`AddNode(N)` → `ReplaceLinksAtLevel(N, 0, [A,C,D])` → `AddLinkAtLevel(A, 0, N)` → `AddLinkAtLevel(C, 0, N)` → `AddLinkAtLevel(D, 0, N)`。若 N 抽到层 2，还会按层重复中间三步，最后追加 `SetEntryPointWithMaxLayer(N, 2)`。这个序列在崩溃恢复时按顺序重放，正好重建出 N 及其全部双向边。

### 维护标志眼中的插入窗口

把时间轴拉长看，N 的可见性经历三段：`publishNode` 之前 N 不在 `h.nodes`，任何搜索都看不到它；`publishNode` 之后到 `unmarkAsMaintenance` 之前，N 在数组里但带维护标志，入口选择与搜索都会跳过它（若别的插入已经连到它，`acceptUnlinked` 分支会处理这种「有入边无出边」的状态）；`unmarkAsMaintenance` 之后 N 才真正可被查询命中。这个窗口解释了为什么源码把「清维护标志」放在 `nfc.Do` 之后、入口点晋升之前——不能让一个还没连完边的节点成为全局入口。

### 从入口点到邻居表的两条读路径

插入过程中被读取的数据分两路：起点寻找读的是全局导航标量（`entryPointID`、`currentMaximumLayer`）与入口节点在各层的打包邻居表；候选搜索读的是沿途每个节点的 `connections` 与向量（从 `cache` 或压缩器取）。前者只在 `RLock` 下读两个整数就进入下降，极轻；后者按访问到的节点逐个懒加载，成本随展开的节点数增长。把这两路分开看，就能理解为什么一次插入在高层的开销很小、而在第 0 层随 `efConstruction` 增长。

## 关键取舍

### 取舍一：启发式多样性 vs 最近邻截断

截断实现简单、计算量小，但出边会集中在一簇，降低图的导航能力。启发式多付一层 O(ef·M) 的互距计算，换来多方向出边。插入比查询低频，这笔开销可以接受；查询时每跳少走弯路节省的成本远大于插入时多算的距离。

### 取舍二：`efConstruction` 大 vs 小

更大的 `efConstruction` 让候选集覆盖更广、启发式有更多方向可选，图质量更高，但插入更慢。参数在建索引时确定，之后逐条插入都按它执行。它和查询期的 `ef` 是不同旋钮：前者管建图质量，后者管查询努力量。

### 取舍三：即时双向连边 vs 延迟批量修图

每条插入立即补反向边，让图始终保持对称可达，查询无需处理「只有单向边」的中间态。代价是高并发插入时同一热点节点可能被反复加锁、反复跑重选。源码用分片锁、对象池与维护标志缓解，但没有把连边推迟到后台——这是「图始终可查」换来的写入成本。

### 取舍四：维护标志的短暂无形窗口

新点发布后、连边完成前处于维护态，查询会跳过它。这让索引在插入高峰里有短暂的「点了写进去但搜不到」窗口。对最终一致性场景可接受；如果要求写入即可见，就得在查询里处理半建好的节点，复杂度会转移且更难验证。

## 边界与常见误解

**误解一：以为插入时把新点连到最近的 M 个邻居。** 不是。`selectNeighborsHeuristic` 用「候选彼此距离 vs 候选到查询距离」筛掉被遮挡的近邻，保留分散方向；上限是多样后的结果数，不是硬截断。

**误解二：以为起点就是全局 `entryPointID`。** 不是。`findBestEntrypointForNode` 先从入口逐层 `ef=1` 下降到目标层，`pickEntrypoint` 再处理坏入口与维护中的空节点，必要时 `bootstrapEntrypoint` 让新点自己成为入口。

**误解三：以为新点连边后邻居不需要反向连。** 不是。`connectNeighborAtLevel` 给每个选中的邻居补回新点的边；邻居满员时还会重跑启发式并重选。图因此保持对称可达。

**误解四：以为 `denyList` 只是优化。** 不是。新点把自己放进 `denyList` 是为了在并发插入下防止「邻居又指回自己」形成自环或重复边；墓碑清理时它还要排除整批被删点，避免给即将清理的节点补边。

**误解五：以为插入会重排全图。** 不会。一次 `addOne` 只写新点的邻居表和被选中邻居的反向边，已有其他节点不动。可增量性正是 HNSW 相对全局重建的优势。

**误解六：以为 `maintenance` 是删除标记。** 不是。它是「节点已发布但邻接表未连完」的可见性闸门，由 `markAsMaintenance` / `unmarkAsMaintenance` 包住连边窗口；删除走的是 `h.tombstones` 墓碑表，两套机制不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/insert.go` | `addOne` | 单条插入主流程 |
| `adapters/repos/db/vector/hnsw/insert.go` | `findBestEntrypointForNode` | 逐层 `ef=1` 贪心找起点 |
| `adapters/repos/db/vector/hnsw/insert.go` | `publishNode` | 先日志后发布节点 |
| `adapters/repos/db/vector/hnsw/insert.go` | `generateLevel` | 新点层数抽取 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `neighborFinderConnector` | 一次插入的运行态容器 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `doAtLevel` / `writeLayer` | 逐层搜索、剪枝、写邻居表 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `connectNeighborAtLevel` | 给邻居补反向边，满员时重选 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `pickEntrypoint` / `maximumConnections` | 起点修复与两层度数上限 |
| `adapters/repos/db/vector/hnsw/heuristic.go` | `selectNeighborsHeuristic` | 多样性启发式剪枝 |
| `adapters/repos/db/vector/hnsw/commit_logger.go` | `AddNode` / `ReplaceLinksAtLevel` / `AddLinkAtLevel` | 插入路径的邻接事件 |
| `adapters/repos/db/vector/hnsw/vertex.go` | `vertex` / `GrowLayersTo` / `appendConnectionAtLevelNoLock` | 邻接容器与写边原语 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/vector/hnsw/` 下插入与邻居选择启发式的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：增量建图、邻居选择启发式与层内搜索的原始算法。
- [Weaviate 文档：向量索引配置](https://docs.weaviate.io/weaviate/manage-data/vector-index)：`efConstruction`、`maxConnections` 等建图参数说明。
- [HNSW 算法图解](https://www.pinecone.io/learn/series/faiss/hnsw/)：插入时贪心搜索与启发式连边的直观示例。

## 与主核 / AI 的关系

主核 `engine/db/` 的向量索引也做图增量插入，对照这一页有五条工程启示：

1. **增量建图要守住局部性。** 一次插入只动新点与选中邻居，不重排全图。agent 的长期记忆若用图结构，增量写入比周期性重建更适合并发场景。

2. **连接选择要按多样性而非单纯相似度。** `selectNeighborsHeuristic` 用互距筛掉被遮挡的候选，把有限出边花在不同方向。agent 给记忆节点建关联时，也应该保留跨主题的「桥」，而不是只堆同一话题的近邻。

3. **关键结构变更要可重放。** 每条插入都记 `AddNode` / `ReplaceLinksAtLevel` / `AddLinkAtLevel`，崩溃后按序重放。agent 的状态机若改图或改索引，把每次变更做成可持久化事件，比定期快照更容易恢复到一致状态。

4. **并发写入要有可见性闸门。** `maintenance` 标志让查询跳过半建好的节点，`deleteVsInsertLock` 让删除与插入互斥。agent 若多线程写共享索引，需要类似的「未就绪不可读」标志，否则读者会读到中间态。

5. **删除与插入共享连边内核。** 墓碑清理复用 `neighborFinderConnector` 的启发式与写层路径，只换候选来源。把「建边」抽象成单一内核、让多种场景复用，能显著减少图维护的不一致风险。
