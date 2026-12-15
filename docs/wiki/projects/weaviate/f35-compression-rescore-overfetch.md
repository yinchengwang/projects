---
project: weaviate
feature: compression-rescore-overfetch
title: 压缩助手：重排、重缩放与过量搜索
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [rescore, rescorePolicy, resolveRescorePolicy, shouldRescore, distanceFromBytesToFloatNodeWithView, knnSearchByVector]
  - path: adapters/repos/db/vector/hnsw/flat_search.go
    symbols: [flatSearch, scoreCandidates]
  - path: entities/vectorindex/common/rescore.go
    symbols: [RescorePolicy, Candidates, ResolveRescoreFactor, RescoreFactorAuto]
  - path: entities/vectorindex/hnsw/rescore_limit.go
    symbols: [parseRescoreLimit, resolveRescoreLimit, EffectiveRescoreLimit, RescoreLimitAuto, RescoreLimitDisabled]
  - path: adapters/repos/db/vector/compressionhelpers/compression.go
    symbols: [quantizedCompressorDistancer, DistanceToNode, DistancesToNodes, NewDistancer]
  - path: entities/vectorindex/hnsw/pq_config.go
    symbols: [DefaultPQRescoreLimit, DefaultPQRescoreFactor, PQConfig]
---

# 压缩助手：重排、重缩放与过量搜索

## 先讲个场景

你把一个 HNSW 索引切成 PQ、BQ、SQ 或 RQ 压缩码，内存占用降了一个量级，但查询返回的邻居顺序开始漂移：压缩距离只是原距离的近似，粗码会让原本排第 11 的文档挤进前 10。Weaviate 的做法不是放弃压缩，而是**两阶段搜索**：先用压缩码在整个候选池里粗搜，多取一些候选（`ef` 或放大的 `limit`），再对最有希望的一小批候选读回未压缩的原始向量，用精确距离重新排序，只留下真正的 Top-k。

这就是清单里说的「量化后查询先粗搜出多倍候选再精确重排，并可开重缩放把压缩距离还原到原量尺」。源码里这两件事分别落在两个地方：`hnsw.rescore` 负责重排（读回 float32 向量、归一化、用查询的原始 distancer 重算距离），`RescorePolicy.Candidates` 负责决定「多取多少」——公式是 `max(k, Limit, ceil(k*Factor))`，再被候选池上限 `ef` 截断。所谓「重缩放」，在查询侧就是把压缩距离量尺换成未压缩距离量尺（`shouldRescore` 关闭时结果直接带压缩距离，两批分数不可混比）；在编码侧，RQ4 还把最小二乘重缩放因子 `t` 折进 `lower`/`step`，查询期零成本。

<figure class="wiki-viz" data-viz="weaviate-compress-rescore-step-machine" data-kind="step-machine" data-title="压缩粗搜多候选、读回原始向量重排并截到 Top-k 的推进过程"></figure>

## 一句话职责

`shouldRescore` 判断压缩索引是否需要精确重排；`RescorePolicy.Candidates(k)` 给出重排候选数 `min(ef, max(k, Limit, ceil(k*Factor)))`；`hnsw.rescore` 把候选按压缩距离截断后并发读回未压缩向量、原地归一化、用查询 distancer 重算精确距离并只保留 Top-k。

## 机制是什么

### 它解决什么

**第一，用候选数换精度。** 压缩码的距离计算很快，但有量化误差；原始向量精确却要一次随机读对象桶。`rescore` 的注释把账算得很清楚：每个候选就是一次对 objects bucket 的随机读，所以重排预算必须随 `k` 而不是随 `ef` 缩放——否则一个大的 `ef` 会把整个候选列表变成磁盘读。`Candidates` 公式里 `Limit` 是小 k 的保底深度，`Factor` 是大 k 的余量，`max` 两者再与候选池取最小。

**第二，把「过量搜索」做成可配置策略。** 查询侧先搜出比 k 多得多的候选（`SearchByVector` 内部 `ef` 决定候选池，Flat 搜索用 `limit` 参数），重排时只碰前 `Candidates(k)` 条。过搜倍数越大，压缩阶段越不容易把真 Top-k 漏在候选窗外，代价是重排读回的原始向量条数线性增加。

**第三，自动值跟随量化器而不是冻结在 schema 里。** `RescoreLimitAuto = -1` 与 `RescoreFactorAuto = -1.0` 是存储的默认值：`EffectiveRescoreLimit` 与 `ResolveRescoreFactor` 把它们解析成当前量化器的默认深度与倍数（PQ 256/2.0、BQ 512/4.0、SQ 20/2.0、RQ 20 或 1 位时 512、factor 2.0 或 4.0）。索引创建时不写死数字，日后调量化器默认值能自动生效——这是源码注释明确的设计意图。

### 它不解决什么

- **不重排被压缩阶段漏掉的文档。** 重排只在已返回的候选池里进行；候选窗外的高分文档不会回来。
- **不重排多向量与 MUVERA 路径。** `flatSearch` 与 `knnSearchByVector` 都把重排关掉（`shouldRescore` 且 `!multivector.Load()` 才走），多向量有自己的打分语义。
- **重排不是持久化动作。** 精确距离只用于本次查询排序，不写回压缩码或缓存。
- **`rescoreLimit = 0` 直接关掉重排。** 结果带压缩距离，`shouldRescore` 返回 false；这类分数不能和重排过的分数放在同一量尺上比较。
- **不在查询侧做 RQ4 的最小二乘重缩放。** RQ4 的 `t` 在编码期就折进 `putHeader(code, t*lower, t*step, ...)`，查询侧只读仿射参数。

### 上下游是谁

- **上游**：`compress.go` 的压缩器构造给各量化器接上 `RescorePolicy()`；schema 配置经 `parseRescoreLimit` / `ParseRescoreFactor` 校验写入。
- **搜索入口**：`knnSearchByVector` 用压缩 distancer 跑图搜索，`flatSearch` 在候选全扫描后调用重排；两者都在返回前调 `rescore`。
- **下游**：`rescore` 通过 `distanceFromBytesToFloatNodeWithView` 拿未压缩向量，经 `TempVectorForIDWithViewThunk` 读桶、池化 `tempVectors` 缓冲，最后把结果写回 `priorityqueue.Queue`。

<figure class="wiki-viz" data-viz="weaviate-compress-rescore-flow" data-kind="flow-chart" data-title="重排开启与关闭时结果携带压缩距离或精确距离的分叉"></figure>

## 数据结构长什么样

### `RescorePolicy` 与 `Candidates`

`entities/vectorindex/common/rescore.go` 定义 `RescorePolicy{Limit int, Factor float64}`。方法 `Candidates(k)` 先算 `scaled = min(ceil(k*Factor), MaxInt32)`，再返回 `max(k, Limit, int(scaled))`；用 `MaxInt32` 截断是为了防止巨大 factor 让 int 溢出。`hnsw/rescore_limit.go` 把它 alias 成本包类型，并提供各量化器的 `RescorePolicy()`：`resolveRescoreLimit(configured, auto)` 在配置小于 0 时取 auto，`ResolveRescoreFactor` 在配置小于 1 时取 auto（所以 0 也表示自动）。

### `quantizedCompressorDistancer` 的双通道

`compression.go` 的 `quantizedCompressorDistancer[T]` 包住一个 `quantizerDistancer[T]` 和一个 scratch 缓冲 `vecs`。`DistanceToNode(id)` 从缓存取压缩码再算近似距离；`DistancesToNodes(ids, dists)` 批量版先对前 `prefetchAhead` 条发 `PrefetchGet` 提示，之后每消费一条就提前预取下一条——注释解释：一次性提示整批会超过核心的未完成缺失数，前面的提示会被丢掉，滚动预取才让指针追逐与当前距离计算重叠。它明确标注「不可并发使用」，调用方搜索层保证单 goroutine。

### `rescore` 的队列与读回路径

`hnsw.rescore` 先看 `limit := h.rescorePolicy().Candidates(k)`，把队列从队尾 Pop 到只剩 limit 条，倒序抽出 id（队列是最小堆，Pop 从最差开始），`Reset()` 清空队列，然后拿一次一致的 bucket view（`GetViewThunk`）供所有向量读回共享，避免每读一条都争锁。worker 数取 `max(1, min(BudgetFromCtx(ctx, rescoreConcurrency), rescoreConcurrency, len(ids)))`，按条纹分工；`addID` 用 mutex 保护队列插入并始终只留 k 条。

`distanceFromBytesToFloatNodeWithView` 从池里取 `tempVectors` 缓冲，单向量走 `TempVectorForIDWithViewThunk`、多向量走 `GetKeys(docID, relativeID)` 再取第 relativeID 条，读出的 vec 原地归一化（`normalizeVecInPlace`）后交给 `concreteDistancer.DistanceToFloat(vec)`——这里用的是**查询的原始向量 distancer**，不是压缩码 distancer，所以算出的就是原量尺距离。

### 编码期重缩放：RQ4 的 `t`

`rq4.go` 的 `rq4Interval` 在候选区间上试算后，用最小二乘因子 `t = s1/s2` 把重建缩放折算进仿射参数，`putHeader(code, t*lower, t*step, codeSum, norm2Slot(x,dmu))` 把它写进码头。查询侧读到的 `lower`/`step` 已经是缩放后的值，热力路径不再乘因子。这是「重缩放」在码层的另一层含义，与查询侧重排互补。

### `prefetchAhead` 与批距离的计算节奏

`DistancesToNodes(ids, dists)` 的 scratch 缓冲 `vecs [][]T` 在容量不足时一次性扩容到 `len(ids)`，之后每次调用只切片复用，不重复分配。预取节奏是「先填前 `min(prefetchAhead, len(ids))` 条，循环里每消费一条就再提前 `prefetchAhead` 条填一条」。源码注释把理由讲得很细：8 位 d1536 的码约 25 条缓存行，若一开始就把整批几十条码都发预取提示，核心的未完成缺失槽位会很快占满，后面的提示会被硬件直接丢掉，等于白做；滚动预取让指针追逐（从缓存拿到码所在内存）与当前这条码的距离计算重叠起来，才是真正省时间的部分。缓存未命中的 id 走 `DistanceToNode` 回退，错误语义与逐条调用完全一致，只是慢一些。

### 默认深度与倍数按量化器分档

各量化器的 `RescorePolicy()` 把自动值解析成不同档位，反映了码本身的信息损失：PQ 用 256/2.0，BQ 单比特损失最大用 512/4.0，SQ 用 20/2.0，RQ 4/8 位用 20/2.0、1 位用 512/4.0。也就是说，码越粗、默认重排越深。这个分档写在各量化器的配置常量里，`resolveRescoreLimit` 只负责把 -1（自动）映射过去，用户给的正数原样保留，负数小于 -1 会被 `parseRescoreLimit` 拒绝。配置解析发生在 schema 恢复期，查询期只读解析后的 `RescorePolicy`，不在热路径做字符串或 map 查找。

### 队列与并发的原语

重排用的是 `priorityqueue.Queue[any]`：一个按距离排序的最小堆，`Pop` 取走最差项、`Insert` 插入并上浮、`Reset` 清空复用。`addID` 的闭包用 `sync.Mutex` 保护插入——worker 并发算出精确距离，但队列本身只能串行写。`enterrors.NewErrorGroupWrapper` 负责收集 worker 错误，任一 worker 出错整次重排失败；上下文取消在循环顶部检查，避免查询已超时还在读桶。一致视图 `common.BucketView` 由 `GetViewThunk()` 取一次、所有 worker 共享、`defer ReleaseView()` 统一释放，这样多条候选的随机读不会各自争桶的生命周期锁。

## 怎么实现的

### 第 1 步：决定要不要重排

`shouldRescore()` 的条件是 `compressed.Load() && !doNotRescore && rescorePolicy().Limit != RescoreLimitDisabled`。`rescorePolicy()` 先拿 `compressActionLock` 的读锁（搜索入口都持锁，`UpdateUserConfig` 持写锁换配置），再调 `resolveRescorePolicy`：优先级是「RQ 且 centering → PQ → SQ → BQ → RQ → 全保留」，与 `compress()` 选压缩器的顺序一致。压缩索引但配置不再指名任何量化器时返回 `Limit=MaxInt, Factor=1`，即保留全部候选，行为与历史上未配重排的索引一致。

### 第 2 步：压缩粗搜拿到候选池

`knnSearchByVector` 在高层用 ef=1 贪心下降，零层用 `ef` 做动态候选搜索；若索引已压缩，`NewDistancer(searchVec)` 造压缩 distancer 供整个图搜索用。`flatSearch` 则先从 allowList 抽出候选，再按 `limit` 用 `scoreCandidates` 并发算压缩距离；不开重排时 `limit` 直接等于 k，开了才用放大的 `limit`。

### 第 3 步：算重排预算并截断

`rescore` 用 `Candidates(k)` 得预算，Pop 掉多余的候选，把留下的 id 倒序填进数组。注意截断方向：队列是最小堆，堆顶最差，Pop 出去的正是距离最大的，所以留下的是压缩距离最好的那批。

### 第 4 步：读回未压缩向量

单次 `GetViewThunk()` 固定 bucket view，worker 按 `workerID, idPos += workers` 条纹分工。每条候选经 `distanceFromBytesToFloatNodeWithView` 读原始 float32 向量（来自对象桶或分片缓存）、原地归一化，再调查询 distancer 的 `DistanceToFloat`。读失败的对象被记 Warn 日志并跳过，不阻断整次查询。

### 第 5 步：用精确距离重建队列

成功的 `(id, dist)` 经 `addID` 加锁插入同一个队列，插入后 `Len() > k` 就 Pop 最差项。队列返回时只剩按精确距离排序的 Top-k，上层把它翻转成正序输出。慢查询日志在 `knnSearchByVector` / `flatSearch` 里分别记 `knn_search_rescore_took` / `flat_search_rescore_took`，把重排耗时单独暴露。

### 第 6 步：关掉重排的分支

`shouldRescore()` 为 false 时，两条搜索入口都不调 `rescore`，结果距离就是压缩码距离。多向量与 MUVERA 查询也走这条分支——它们用各自的 overfetch 与打分逻辑（例如 MUVERA 用 `overfetch*k` 再单独 rescoring），不走本页的通用重排。`rescoreLimit=0` 的用户显式关掉重排，结果仍可用但分数与开重排的查询不在同一量尺。

### 第 7 步：配置解析与默认值

`parseRescoreLimit` 只接受 ≥ -1 的整数：-1 自动、0 关闭、正数按用户给定。`ParseRescoreFactor` 接受 -1（自动）、0（零值，也按自动处理，避免老 schema 加载失败）或 ≥1 的有限数。各量化器默认在配置常量里：PQ 256/2.0、BQ 512/4.0、SQ 20/2.0、RQ 20（1 位 512）/2.0（1 位 4.0）。

### 第 8 步：为什么预算随 k 而不是 ef

重排每条候选是一次随机读。`Candidates(k)` 用 `max(k, Limit, ceil(k*Factor))` 让 k 大时预算跟着涨、k 小时保留量化器调好的固定深度，同时被候选池 `ef` 上限截断。这样既不让大 ef 把整池变成磁盘读，也不让大 k 只重排 k 条而失去余量。

<figure class="wiki-viz" data-viz="weaviate-compress-rescore-curve" data-kind="curve-plot" data-title="过搜倍数增加时召回趋平、重排随机读线性上升的曲线"></figure>

## 一次操作里数据怎么变

以 PQ 压缩、k=10、ef=64、默认策略（Limit=256, Factor=2.0）为例：

| 步 | 数据形态 | 关键点 |
|---|---|---|
| 查询入口 | query float32 + 压缩 distancer | `NewDistancer` 只造一次，复用给整次搜索 |
| 图搜索 | 64 条候选，按压缩距离排序 | 压缩距离是近似量尺 |
| 预算 | `Candidates(10) = max(10,256,20) = 256` | 被 ef=64 截断为 64 |
| 截断 | 队列 Pop 到 64 条 | 丢掉压缩距离最差的 |
| 读回 | 64 条原始向量 | 一次 view，多个 worker，每条一次随机读 |
| 重排 | 64 个精确距离入队，保留 10 条 | 结果换成原量尺距离 |
| 输出 | Top-10 按精确距离正序 | 压缩阶段漏掉的不会回来 |

若 k=100、ef=512：`Candidates(100)=max(100,256,200)=256`，重排 256 条；k=200 时 `ceil(200*2)=400` 超过 Limit，重排 400 条。这展示了 Factor 在大 k 时接管、Limit 在小 k 时保底的分工。

### 每条候选的字节流是怎么走的

压缩阶段一条候选项是 LSM 压缩桶里的一行码：`quantizedCompressorDistancer.DistanceToNode` 按 docID 向缓存要这段码，命中就直接交给量化器的 `Distance` 算近似距离；未命中才回落到 `getCompressedVectorForID` 从段里读字节并按 codec 解码。重排阶段则完全换了一条流：`TempVectorForIDWithViewThunk` 从对象桶或分片缓存取原始 float32 向量，填进池化的 `tempVectors`，`normalizeVecInPlace` 原地规范化后交给查询的原始 distancer。两条流只在「同一个 docID」上对齐，距离数值并不通用。

### 为什么预算会被 ef 截断

图搜索阶段候选池最多只有 ef 条结果（Flat 阶段则由 `limit` 决定）。`rescore` 只能在这批结果里重排，所以 `Candidates(k)` 再大也至多等于 `res.Len()`。这解释了一个常见现象：把 `rescoreLimit` 从 256 调到 512 却看不到召回变化——如果 ef 只有 64，截断后仍是 64。想让更多候选进入重排窗口，必须同时抬高图搜索的 ef 或 Flat 的 limit。

### 重排失败的降级

`distanceFromBytesToFloatNodeWithView` 遇到 `storobj.ErrNotFound` 会调 `handleDeletedNode` 把节点当删除处理并返回错误；其他错误包装后返回。`rescore` 的 worker 遇到错误只记一条 Warn 日志（带 action/id/class/shard 字段）并跳过该候选，不阻断整次查询。结果是并发读回丢失个别候选时，Top-k 会略少于 k 或由当时已算出的距离补齐——这是「宁可少几条也不要整查询失败」的取舍，与墓碑对象在图搜索里被跳过一脉相承。

### 两批分数为什么不能混比

压缩距离是量化码空间里的近似值，精确距离是原向量空间里的真实度量。`rescoreLimit=0` 的查询返回前者，开重排的查询返回后者。它们数值可能落在完全不同的区间（PQ 的码距、BQ 的汉明距离尤其明显），把两批结果按分数直接排序就会错乱——这是图 2 分叉要表达的卡点。

### 与 RQ4 编码期重缩放的关系

RQ4 的 `rq4Interval` 在编码时算最小二乘因子 `t`，把重建从 `[lower, lower+255*step]` 缩放回原向量量尺，结果折进码头；查询期读到的 `lower`/`step` 已含 `t`。这与查询期的「读回原始向量重排」是两层不同机制：前者让压缩距离本身更准、零查询成本，后者用精确距离兜底、付出随机读成本。

## 关键取舍

**读回条数换召回。** 重排候选越多，压缩阶段漏掉真 Top-k 的概率越低，但每条都是一次对象桶随机读。`Limit` 与 `Factor` 就是这个权衡的两个旋钮：小 k 靠 Limit 守住调好的深度，大 k 靠 Factor 线性放大。

**自动值跟随量化器。** schema 里存 -1 而不是具体数字，日后量化器默认深度调优能自动生效；代价是老索引升级后的行为可能随版本变化，需要测试固化（`rescore_limit_test.go` / `search_test.go` 里大量用例就是干这个）。

**重排与预取分离。** `quantizedCompressorDistancer.DistancesToNodes` 的滚动预取优化的是压缩粗搜的缓存命中；`rescore` 的并发条纹优化的是未压缩读回的吞吐。两条路径各自优化，不混在一起。

**不重排多向量。** MUVERA 与多向量索引有自己 overfetch 语义，硬套单向量 rescore 会读错 token 向量，所以显式关掉——这是功能边界的取舍，不是遗漏。

## 边界与常见误解

**误解一：以为重排会补回候选窗外的文档。** 它只在已返回的候选池里重排；窗外的文档即使真实距离更小也回不来。

**误解二：以为 `RescoreLimitAuto` 是一个固定数字。** 它是 -1，解析成当前量化器的默认（PQ 256 / BQ 512 / SQ 20 / RQ 20 或 1 位 512）。

**误解三：以为 `rescoreFactor=0` 会关闭重排。** `ResolveRescoreFactor` 把 <1 都当自动，0 是零值兼容老 schema；关闭重排的是 `rescoreLimit=0`。

**误解四：以为重排预算等于 ef。** 预算是 `min(ef, max(k, Limit, ceil(k*Factor)))`，ef 只是上限；小 k 时通常远小于 ef。

**误解五：以为压缩码距离与重排后的距离可以直接比较。** 两者量尺不同；`shouldRescore` 关闭时结果直接带压缩距离，混排会错乱。

**误解六：以为重排发生在多向量查询上。** `flatSearch` 与 `knnSearchByVector` 都在 `multivector.Load()` 时跳过通用 rescore；MUVERA 用自己的 overfetch 逻辑。

**误解七：以为 RQ4 的重缩放在查询期做。** `t` 在编码期折进 `putHeader(code, t*lower, t*step, ...)`，查询只读仿射参数。

**误解八：以为调大 `rescoreLimit` 一定会增加重排条数。** 还要看 ef（或 Flat 的 limit）：预算 = `min(ef, max(k, Limit, ceil(k*Factor)))`，候选池不够大时调 Limit 无效。

**误解九：以为某条候选重排读失败会让整次查询失败。** `rescore` 的 worker 只记 Warn 日志并跳过该候选，其余结果照常返回。

**误解十：以为 BQ 与 PQ 的重排默认深度相同。** BQ 单比特损失大，默认是 512/4.0，PQ 是 256/2.0；码越粗，默认重排越深。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/search.go` | `rescore` / `shouldRescore` | 重排执行、开关判定与策略选择 |
| `adapters/repos/db/vector/hnsw/flat_search.go` | `flatSearch` / `scoreCandidates` | Flat 扫描后的重排入口 |
| `entities/vectorindex/common/rescore.go` | `RescorePolicy` / `Candidates` | 候选预算公式与 factor 解析 |
| `entities/vectorindex/hnsw/rescore_limit.go` | `parseRescoreLimit` / `EffectiveRescoreLimit` | 配置校验与各量化器默认值 |
| `adapters/repos/db/vector/compressionhelpers/compression.go` | `quantizedCompressorDistancer` / `DistancesToNodes` | 压缩距离计算与滚动预取 |
| `entities/vectorindex/hnsw/pq_config.go` | `DefaultPQRescoreLimit` / `DefaultPQRescoreFactor` | PQ 重排默认深度与倍数 |

## 参考

- [Weaviate 文档：HNSW 压缩与重排配置](https://docs.weaviate.io/weaviate/config-refs/schema/vector-index)
- [Product Quantization 论文（Jégou 等）](https://hal.inria.fr/inria-00514462v1/document)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)

## 与主核 / AI 的关系

压缩助手给 AI 检索工程的第一条经验是：**近似召回与精确排序可以解耦**。粗码负责广覆盖、原始向量负责精排序，中间用可配置的候选预算连接——这套「两阶段」结构可以直接搬到 agent 的记忆检索：先用廉价表示扫全库，再把少量候选交给高精度打分器。

其次，`Candidates(k) = max(k, Limit, ceil(k*Factor))` 展示了如何把「小 k 保底、大 k 放大」写进一个公式，而不是散落在调用点的魔数。第三，自动值用 -1 存储、解析时才落到量化器默认，让历史索引能跟随调优——这是可演进配置的好范式。第四，重排预算按 k 而非 ef 缩放，提醒我们在有随机 IO 的阶段要显式控制扇出。第五，压缩距离与精确距离不可混比的边界，说明排序分数必须带「量尺标签」，否则合并多路结果时会静默出错。
