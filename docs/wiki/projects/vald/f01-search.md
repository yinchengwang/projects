---
project: vald
feature: search
title: Search 广播聚合：一次请求扇出到全部 agent 再合成全局 Top-k
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [Search, searchVector, doSearch, prepareSearch, selectAggregator, calculateNum]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [Aggregator, aggregationSearch, executeSearchBroadcast, searchSubsetCount, searchQuorum, finalizeAggregationResponse, forwardSearchConfig, valdStdAggr, valdPairingHeapAggr, valdSliceAggr, valdPoolSliceAggr, dedupSortByID]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [Gateway, BroadCast, BroadCastSlice, DoMulti, NextRotateOffset, BroadCastKind, broadCastWith]
  - path: pkg/gateway/lb/handler/grpc/option.go
    symbols: [WithSearchQuorumGrace, WithReplicationCount, defaultOptions]
  - path: internal/circuitbreaker/breaker.go
    symbols: [breaker, isReady, do]
  - path: internal/circuitbreaker/counter.go
    symbols: [count, Total]
---

# Search 广播聚合：一次请求扇出到全部 agent 再合成全局 Top-k

## 先讲个场景

你在做一个以图搜图的接口，客户端只发一次 `Search`：`vector` 是 768 维语义向量，`num` 要 10 条最相似的 ID。集群里有五个 agent，每个 agent 只持有全量数据的一个分片，同一个向量按三副本分散在三个不同 agent 上。客户端完全不知道分片规则，它眼里只有 lb 网关这一个入口。

如果网关把请求轮流发给五个 agent 中的一个，结果只对那一个分片成立——另外四个分片里可能躺着距离更近的向量，全局 Top-10 就无从谈起。如果网关把请求串行发给五个 agent，延迟就是五倍，而且某个慢节点会把整条请求拖死。vald 的做法是**一次请求拆成 N 次并发 RPC，边收边合并**：网关先把客户端的 `num` 换算成转发用的 `fnum`，把同一份配置广播给全部 agent，每个 agent 回自己的局部 Top-fnum，网关用一个聚合器把回包逐个吞进去，最后吐出全局 Top-10。

这里有三个容易被低估的问题。第一，`num` 不是原样转发的：配了 `ratio` 时网关会按副本覆盖率把 `fnum` 调小，否则每个 agent 都回 10 条、聚合器要处理 50 条候选，纯属浪费。第二，广播不是"要么全部成功要么失败"——某个 agent 熔断、断连、超时都只是局部缺失，三副本下另一份还在，请求仍应成功；但失败数达到副本数就可能真的漏召回。第三，"收齐全部"和"够用就返回"是两种模式：grace 定时器打开时，凑够法定人数后再等一小段就取消剩余调用；没打开时走两波子集广播，第一波不够才补第二波。这一页就把这条链路从 gRPC handler 一路拆到 `finalizeAggregationResponse`，把每一步的判定条件和数据结构讲清楚。

## 一句话职责

`doSearch` 用 `prepareSearch` 校验配置并选出聚合器，用 `forwardSearchConfig` 把 `k` 换算成转发值 `fnum` 后构造一次请求，交给 `aggregationSearch` 把同一份请求广播给全部 agent；广播回调把每个局部结果喂进同一个 `Aggregator`，收尾时由 `finalizeAggregationResponse` 按 `num`、`minNum`、超时与失败数决定是返回全局 Top-k 还是返回具体错误码。

## 机制是什么

### 它解决什么

**第一，把"分片可见性"变成"全集群可见性"。** agent 各自建索引、各自只查自己的分片，网关不持有任何向量。广播让客户端那一次调用在网关内部变成 N 次并发 RPC，聚合器把 N 份局部候选压成一份按距离升序的全局列表。网关因此是无状态扇出层：它不存储、不建索引，扩容时加 agent 即可，不需要迁移网关状态。

<figure class="wiki-viz" data-viz="vald-search-layers" data-kind="arch-layers" data-title="lb 网关在客户端与 agent 之间的分层位置"></figure>

**第二，把局部失败转成可控的部分成功。** 广播回调里每个 agent 的错误都被分类：`handleSearchBroadCastError` 只对 `Internal`、`Unavailable`、`ResourceExhausted`、`InvalidArgument`、`Aborted` 返回非 nil，`Canceled`、`DeadlineExceeded`、`NotFound` 被视为可容忍的局部缺失。收尾时若聚合器已有结果，广播错误只降级成 `bcErr` 记日志，请求本身仍返回成功；`failures` 达到副本数才用 `RecordPartialSuccess` 打上召回受损标记。

**第三，在延迟与召回之间给一个旋钮。** `WithSearchQuorumGrace` 设置一个正时长后，`searchQuorum` 返回 `agents - replica + 1`：凑够这么多 agent 的结果，就启动一个 `time.AfterFunc` grace 定时器，时间到就取消剩余 agent 调用。没有 grace 时，则走 `searchSubsetCount` 计算的首波子集，不够再补一波。两种模式互斥，避免了"既超时又补广播"的重复等待。

### 它不解决什么

- **不保证查询一定命中全部副本**。grace 与子集广播都是用副本覆盖换延迟：`agents - replica + 1` 个 agent 的结果必然包含每个副本组里至少一份，但同一副本组内另一份的候选可能更好，只是被跳过了。
- **不重试同一个慢 agent**。广播错误里的 `ResourceExhausted` 被当作失败而不是重试信号；副本已经覆盖了它，请求截止时间里再重试只会放大尾延迟。写路径才保留退避重试。
- **不做跨请求的去重缓存**。`seen` / `visited` 映射是单次请求内的，请求结束就归还池子。两个请求各自独立合并。
- **不替 `SearchByID` 决定语义**。`SearchByID` 先 `getObject` 拿向量，拿不到才退化到 agent 侧 `SearchByID` 广播；这条回退路径与向量 `Search` 共用 `doSearch`，但召回质量不同，源码注释明确标了它是 emergency fallback。

### 上下游是谁

- **上游**：gRPC handler 的 `Search` / `SearchByID` / `MultiSearch`。前两者进 `searchVector` / `searchByID`，后者用有界 `errgroup` 并发跑多次 `Search`。
- **下游**：`service.Gateway` 接口的 `BroadCast` 与 `BroadCastSlice`，它们把回调交给 discoverer 客户端的 `RangeConcurrent` / `RangeSliceConcurrent`；熔断判定在 `internal/circuitbreaker` 的 `breaker.isReady` 里，Client 层直接拒绝被熔断的目标，回调根本不会被执行。
- **邻居**：`option.go` 的 `defaultOptions` 决定副本数、超时与 grace；`payload.Search_Config` 决定 `num`、`minNum`、`ratio`、`timeout`、`aggregation_algorithm` 与 `request_id`。

## 数据结构长什么样

### Aggregator 是六个方法的契约

`Aggregator` 接口只有六个方法：`Send` 吞一个局部回包，`Result` 吐最终回包，`GetNum` 返回客户端要的 Top-k，`GetFnum` 返回转发给每个 agent 的 Top-k，`hasResults` 判断是否已有结果，`uniqueCount` 判断去重后是否够 `minNum`。`hasResults` 与 `uniqueCount` 是给两波广播的回退判定用的：第一波结束时要知道"有没有结果"和"去重后够不够"，才能决定要不要补第二波。

四种实现共用一套距离包装：`DistPayload` 把 `Object_Distance` 的原始指针和 `float64` 化的距离绑在一起。`float32` 转 `float64` 是精确的，所以按 `float64` 比较与按原始 `float32` 比较完全同序；`cmpDist` 就是升序比较器。`rankable` 是统一入口：距离为 `NaN` 的结果直接丢弃，既不参与排序也不计入 `visited`，因为 `NaN` 没有次序，混进有序结构会破坏不变式。

### 转发配置：k 到底怎么变

`forwardSearchConfig` 先 `CloneVT` 复制配置，再把 `Num` 写成 `max(fnum, 0)`，把 `MinNum` 清零。**清零 `MinNum` 是必要的**：`minNum` 是网关层对最终结果的约束，每个 agent 都拿它去卡自己的局部结果只会误伤——某个分片可能本来就没那么多候选。

`fnum` 由 `prepareSearch` 算出：先拿 `replica = s.gateway.GetAgentCount(ctx)`，再算 `minRatio = replica / agents`。用户没给 `ratio` 时，`fnum = ceil(num * minRatio)`；给了 `ratio`（取值零到一）时，`fnum = ceil(num * (minRatio + (1 - minRatio) * ratio))`，再减去一，并保证不低于 `ceil(num * minRatio)`。最后 `fnum <= 0` 时回退到 `num`。也就是说，**转发值在 `num` 与 `ceil(num × 副本覆盖率)` 之间**：副本越多、agent 越多，`minRatio` 越大，每个 agent 需要回的候选就越接近 `num`；ratio 越低越往覆盖率下界压。网关不是把 `k` 乘一个大 factor 发出去，而是按覆盖率缩放后再广播。

### 四种聚合器的内部状态

| 实现 | 数据结构 | 去重时机 | 排序时机 |
|---|---|---|---|
| `valdStdAggr` | 有序切片 + `seen` 映射 + `maxDist` 上界 | `Send` 时按 ID 去重 | `Send` 时二分插入，始终保持升序 |
| `valdPairingHeapAggr` | 配对堆 `nodes` + `visited` + `maxDist` | `Send` 时按 ID 去重 | `Result` 时从堆里依次弹出 |
| `valdSliceAggr` | 裸切片 `result` | `Result` 时由 `dedupSortByID` 去重 | `Result` 时稳定排序 |
| `valdPoolSliceAggr` | 嵌入 `valdSliceAggr`，切片来自 `poolDist` 池 | 同上 | 同上 |

`newStd` 把结果切片预分配到 `num + 1`（`num` 非正时按 `num * replica`），但预分配上限被 `maxAggrPrealloc` 钳在四千零九十六：`num` 完全由客户端给，不钳住的话一个小请求就能在 agent 回包之前骗出吉字节分配。配对堆的 `nodes` 用 `pairingArenaPool` 复用，节点索引是 `int32`，`pairingNull` 是负一。

### 广播状态追踪器

`searchTargetTracker` 是单次请求的账本：`fastReached` 记快速路径答复数，`reached` / `failed` 两个映射记慢路径的目标与错误码，`hasSlow` 标记是否出现过慢路径，`answered` 记已完整送进聚合器的 agent 数，`qtimer` 指向 grace 定时器，`wave1Incomplete` 标记第一波子集是否有不可容忍的失败。它和 `broadcastCarrier` 一样从 `sync.Pool` 里取，请求结束清空后归还。池化在这里不是微优化：每次 Search 都要为 N 个 agent 建映射和回调闭包，高 QPS 下分配压力很可观。

## 怎么实现的

### 第一步：gRPC handler 进来先做维度校验

`Search` 只有一行，转调 `searchVector` 并把 `vald.Client.Search` 作为实际 RPC 函数传下去。`searchVector` 先开 trace span，然后检查 `len(req.GetVector())` 是否小于 `algorithm.MinimumVectorDimensionSize`；不够就包成 `InvalidArgument` 错误直接返回，连配置都不解析。`SearchByID` 走 `searchByID`，先校验 ID 非空，再 `getObject` 取向量；取不到时若 `skipSearchByIDFallback` 判定请求已取消或已耗尽超时就直接返回，否则退化成 agent 侧广播。

### 第二步：prepareSearch 定副本数、算 fnum、选聚合器

`doSearch` 是泛型函数，接收一个 `buildReq` 闭包，因此向量 Search 与按 ID Search 共用同一条扇出逻辑。它第一件事是调 `prepareSearch`：配置为空直接返回 `errors.ErrInvalidSearchConfig("search config is nil in doSearch")` 包成的错误；否则 `num = int(cfg.GetNum())`，`replica = s.gateway.GetAgentCount(ctx)`，按上一节的公式算 `fnum`，最后 `selectAggregator(cfg.GetAggregationAlgorithm(), num, fnum, replica)` 选出聚合器。

`selectAggregator` 的映射是：`Unknown` 与 `ConcurrentQueue` 落到 `newStd`，`SortSlice` 落到 `newSlice`，`SortPoolSlice` 落到 `newPoolSlice`，`PairingHeap` 落到 `newPairingHeap`，未知枚举值也落到 `newStd`。名字里的 `ConcurrentQueue` 是历史遗留——现在的实现是带二分插入的有序切片，不是队列。

### 第三步：只构造一次转发请求

`doSearch` 紧接着用 `forwardSearchConfig(cfg, aggr.GetFnum())` 得到转发配置，交给 `buildReq` 构造 `sreq`，然后调 `aggregationSearch`。**`sreq` 在循环外只构造一次**，所有 agent 收到的是同一份指针；`forwardSearchConfig` 里的 `CloneVT` 保证这份配置与客户端原配置不共享内存，后续任何改动都不会回流到调用方。`call` 闭包把 `sreq` 塞进每个 agent 的 RPC。

### 第四步：算超时、选广播模式

`aggregationSearch` 先取 `num := aggr.GetNum()` 与 `minNum := int(bcfg.GetMinNum())`；`timeout` 取配置里的 `GetTimeout()`，为零则用 `s.timeout`（`defaultOptions` 里通过 `WithTimeout("5s")` 设成五秒）。如果父 context 没有 deadline 或剩余时间大于 `timeout`，就用 `context.WithTimeout` 派生 `bctx`。

接着分叉：当副本数大于一、没有 `ratio`、且（grace 未开启或是线性搜索）时，先取全部地址 `addrs = s.gateway.Addrs(bctx)`，再算 `subsetCount = s.searchSubsetCount(rpc, len(addrs), bcfg)`；只有 `subsetCount == 0` 才去算 `quorum = s.searchQuorum(agents)`。也就是说，**子集广播与法定人数是两条互斥路径**：前者靠补广播兜底，后者靠 grace 定时器提前收工。

### 第五步：两波 BroadCastSlice 与回退判定

`searchSubsetCount` 的常量 `searchExtraReplicaCover = 1` 决定首波只覆盖 `agents - replica + 1` 个 agent。五个 agent、三副本、grace 关闭时首波是三个；线性搜索即便 grace 打开也走首波。带 `ratio` 的请求直接返回零，因为按比例缩放后每个 agent 的候选已经足够，不需要两波兜底。

`executeSearchBroadcast` 在 `subsetCount > 0` 时先拿 `offset = s.gateway.NextRotateOffset(len(addrs))` 做轮转起点，调 `BroadCastSlice(bctxPolicy, READ, addrs, offset, subsetCount, cb)`。这个轮转很重要：如果每次都从同一个 agent 开始，首波就总是同一批热节点，尾部节点长期只走第二波。若 `sliced == false`（读的是 ReadReplica 客户端，DNS 名与 pod IP 对不上），`BroadCastSlice` 内部直接退化成全量 `RangeConcurrent`，这里就把 `expectedAgents` 改成实际答复数返回，不再补波。

首波结束后，只要 context 还活着、且不是"连一个连接都找不到"的错误，就做回退判定。快速路径下 `needFallback = err != nil || wave1Incomplete || fastReached < subsetCount`；慢路径下把 `failed` 映射与 `reached` 计数也纳入；再补一条内容判定：`num` 非零但聚合器没结果，或 `minNum` 大于零但 `uniqueCount()` 不够，也要补波。补波用 `remOffset = (offset + subsetCount) % len(addrs)`，以 `READ_PRIMARY` 类型广播剩下的 `len(addrs) - subsetCount` 个 agent——**第二波必须走主客户端**，因为它是首波覆盖缺口的兜底，不能再落到同一个 ReadReplica 上。两波错误用 `errors.Join` 合并。

### 第六步：全量广播与法定人数定时器

没有子集时走 `s.gateway.BroadCast(bctxPolicy, READ, cb)`。`Gateway.BroadCast` 用 `clientForKind` 选读客户端，调 `broadCastWith`，后者从池里取 `broadcastCarrier`，把回调挂到 `RangeConcurrent` 上；`broadcastCarrier.callback` 在每次调用后把错误码记进 `ferr`，`broadCastWith` 最后用 `errors.JoinMap` 聚合成一个错误返回。

法定人数在回调里生效：`cb` 里 `aggr.Send` 成功、`recordSearchTarget` 记账之后，`answered.Add(1)` 恰好等于 `quorum` 时，用 `time.AfterFunc(s.searchQuorumGrace, ...)` 挂一个定时器，到点执行 `bcancel(errSearchQuorumReached)`。这里的计数放在结果全部送进聚合器**之后**，避免提前终止丢掉某个已计入法定人数的 agent 的结果。`bcastCtx` 是用 `context.WithCancelCause` 派生的，只包住广播本身；取消它不会动聚合器已经吞下的结果。全量广播返回后先 `t.Stop()`，再用 `errors.Is(context.Cause(bcastCtx), errSearchQuorumReached)` 判断是否提前收工；若是且错误只是 `context.Canceled`，就把错误清空——那些还在跑的 agent 是被主动取消的，不是失败。

grace 的时长来自 `WithSearchQuorumGrace`：空串、解析失败、非正数都不设置，等于关掉提前终止；`searchQuorum` 在 grace 非正、副本数不大于一或 agent 数不大于副本数时返回零，表示等全部。

<figure class="wiki-viz" data-viz="vald-search-flow" data-kind="flow-chart" data-title="prepareSearch 到 finalizeAggregationResponse 的分叉流程"></figure>

### 第七步：四种聚合器逐个怎么合并

**标准聚合器 `valdStdAggr`。** `Send` 先做两道剪枝：结果超过 `fnum` 只取前 `fnum` 条；若第一条距离已经不小于当前 `maxDist`，整包跳过。`maxDist` 用 `atomic.Uint64` 存 `Float64bits`，可以在锁外读。进锁后遍历每条候选，`distance >= fmax` 就直接 `break`——因为局部回包按距离升序，后面的只会更差。`seen` 映射按 ID 去重，重复 ID 保留先到的那条。插入位置用 `slices.BinarySearchFunc` 找，定位后整体右移腾位；结果满 `num` 时只保留前 `num` 条，并把新的末位距离回写成 `maxDist`。`Result` 置 `closed`、归还 `seen`、切片截到 `num` 返回。

**配对堆聚合器 `valdPairingHeapAggr`。** 它把候选放进一个数组化的配对堆。`num > 0` 时堆按距离维护**最大堆**：节点不足 `num` 时逐个 `mergeMaxNodes` 插进去，正好填满时 `filled` 置真、`fmax` 置为根（当前最差候选）的距离；之后来的候选若距离不小于 `fmax` 直接剪掉，否则用候选替换根，把根原来的孩子先 `mergePairsMaxNodes` 合并，再 `mergeMaxNodes` 把新根并回去。`num == 0` 时没有淘汰上限，走 `mergeMinNodes` 建最小堆。`Result` 的弹出顺序很讲究：`num > 0` 时从下标 `k-1` 往零写，每次取当前最大堆根写到后段，于是最终下标零是最优候选；`num == 0` 时从零开始取最小堆根，同样是升序。堆节点归还 `pairingArenaPool`。

**排序切片聚合器 `valdSliceAggr`。** `Send` 完全不排名、不去重，只把每条 `rankable` 的候选包成 `DistPayload` 追加进切片。所有工作推迟到 `Result` 的 `buildResultLocked`：先 `dedupSortByID`，它用 `seen` 映射保留每个 ID 第一次出现的条目，清空腾出的尾部以避免长期持有引用，再 `slices.SortStableFunc` 按距离稳定升序排，最后截到 `num`。稳定排序保证同距离候选的到达顺序不变。它的 `uniqueCount` 现场建 `seen` 数一遍，因此每轮回退判定都要遍历一次切片。

**池化切片聚合器 `valdPoolSliceAggr`。** 它嵌入 `valdSliceAggr`，差别只在底层切片的来源：`newPoolSlice` 从 `poolDist` 取一个 `[]DistPayload` 并截断到零长度，`Result` 在 `buildResultLocked` 之后 `clear` 切片再放回池子，且容量超过 `maxAggrPrealloc` 的干脆不放回。`poolLen` 用原子值记录见过的最大预分配长度，让池里新造的切片一开始就有合适容量。它和 `valdSliceAggr` 的语义完全一致，只是把分配成本摊薄到请求之间。

### 第八步：失败怎么记账、怎么定性

每个 agent 的结果或错误都会进 `recordSearchTarget`。没有错误且 `hasSlow` 为假时走快速路径，只给 `fastReached` 加一；一旦出现过错误，就置 `hasSlow`，之后所有目标都记进 `reached` 映射，有错误的还要用 `searchAgentFailure` 分类写进 `failed`。`searchAgentFailure` 把 `Canceled`、`DeadlineExceeded`、`NotFound`、`InvalidArgument` 排除在 agent 失败之外：前两者是截止时间切掉的，后两者是请求本身的问题或 agent 没有邻居。

广播返回后，`aggregationSearch` 算 `unreached` 与 `failures`。快速路径下 `unreached = max(expectedAgents - fastReached, 0)`，`failures = unreached`；慢路径下 `unreached = max(expectedAgents - (fastReached + len(reached)), 0)`，`failures = len(failed) + unreached`，并逐个 `RecordAgentFailure`。熔断打开或无连接的 agent 根本不会执行回调，既不进 `failed` 也不进 `reached`，于是被算作 `Unavailable` 的未触达者。这里有一个短路：`err` 非空、聚合器没结果、且错误是 `errGRPCClientConnNotFoundStar` 时，直接包成 Internal 返回，不走收尾。

### 第九步：finalizeAggregationResponse 定型

`finalizeAggregationResponse` 是所有分支的汇合点。先把结果截到 `num`；然后判 `bctxErr`：若是 `DeadlineExceeded` 且零结果，返回带 `ErrEmptySearchResult` 的 DeadlineExceeded；若结果数小于 `minNum`，返回带 `ErrInsuffcientSearchResult` 的 DeadlineExceeded。接着处理广播错误：错误能解析，但已有结果时只把它留作 `bcErr`，请求仍可成功；零结果才把解析后的错误返回。再判内容：`num` 非零而零结果返回 NotFound，`minNum` 不满足也返回 NotFound。`failures > 0` 时记 `RecordPartialSuccess`，判据是 `searchRecallAtRisk(failures, replica)`，即失败数不小于副本数才算召回受损——小于副本数时每个向量仍有活着的副本。最后写回 `res.RequestId = bcfg.GetRequestId()` 并返回。

`logPartialSearch` 用同一组输入决定日志级别：请求失败且有 agent 失败时打一条 Warn 汇总，成功但召回受损或广播出错也打 Warn，副本覆盖住的失败只打 Debug。这样每个请求最多一条汇总日志，不会让五个 agent 的失败刷五条告警。

还有一个贯穿四种实现的细节：`num == 0` 不是「要零条结果」，而是「不限制条数」。`valdStdAggr.Send` 在 `num` 为零时跳过满额淘汰分支，`Result` 也跳过截断；配对堆改走 `mergeMinNodes` 建最小堆，收尾时从零开始弹根；排序切片则在 `buildResultLocked` 里跳过 `top[:num]` 那一步。反过来，`num > 0` 时标准聚合器与配对堆都维护一个 `maxDist` 上界：前者的上界是结果切片末位候选的距离，后者的上界是最大堆的堆根距离；两者都只在结果攒满 `num` 之后才真正生效，而且只在候选严格更优时才替换。`rankable` 统一在四个实现的入口挡掉 `NaN`，标准聚合器甚至会在加锁之前先看第一条是否已达到上界，能整包跳过就不进锁。这套剪枝在高 QPS 下很关键：一次广播可能带回数百条候选，真正需要进锁排序的只是其中优于当前上界的少数，其余在锁外就被丢弃。预分配又被 `maxAggrPrealloc` 钳住，于是单个恶意请求既不能靠巨大的 `num` 骗出吉字节内存，也不能靠海量候选把聚合器拖进长临界区。

### 熔断半开为什么按 Total 的奇偶拒一半

`breaker.do` 进来先 `isReady`。状态是 `StateOpen` 直接返回 `ErrCircuitBreakerOpenState`；状态是 `StateHalfOpen` 时判断 `b.count.Total() % 2 == 0`，命中就返回 `ErrCircuitBreakerHalfOpenFlowLimitation`。源码注释写得很直白：这是半开状态的流控，限制到百分之五十，用这个取模会让一半请求报错。

关键在于被拒请求怎么记账：`do` 在 `isReady` 返回错误时调 `b.count.onIgnore()`，把这次拒绝记进 `ignores`。而 `count.Total()` 是 `Successes + Fails + Ignores` 三者之和，所以**每次拒绝都会让 Total 加一、奇偶翻转**；放行探针的成功或失败同样会让 Total 加一，因此它是围绕 50% 波动的闸门，而不是严格一人一次交替。源码注释写的是「用这个取模会让一半请求报错」，描述的是比例而非精确调度。好处是：不需要额外的半开配额计数器，也不需要定时器，请求自身的记账就把状态推到下一个允许的位置。把拒绝记成 ignore 而不是 fail 也有讲究——它不进 `failures`，因此不会抬高 `halfOpenErrShouldTrip` 的错误率，半开判定只看真正放行的探针请求的成功失败比；放行样本超过 `minSamples` 且错误率低于阈值时，`success()` 把状态复位到 `Closed`。`manager.wrapStateError` 会把这个错误与 `ErrCircuitBreakerHalfOpenFlowLimitation` 合并，调用方据此识别"这是限流不是后端故障"。

## 一次操作里数据怎么变

一次五 agent、三副本、客户端 `num = 10`、未配 `ratio`、grace 关闭的 Search，数据形态大致这样演变：

1. **入口**：`Search_Request` 带 768 维向量和 `config`，`searchVector` 只验维度，配置原样往下传。这里的 `config` 里装着 `num=10`、空的 `ratio`、可能设置的 `min_num` 与 `request_id`，网关此时还没碰这些内容。
2. **准备**：`GetAgentCount` 返回五，`minRatio = 3/5 = 0.6`，未给 `ratio` 时 `fnum = ceil(10 × 0.6) = 6`。`forwardSearchConfig` 克隆配置，把 `Num` 改成六、`MinNum` 清零。每个 agent 只需回六条候选，而不是十条——十是网关最终要给出的数量，六是网关向每个分片索取的数量，这两个数字不相等正是两波广播能省下网络流量的原因。
3. **选路**：grace 关闭且无 `ratio`，`searchSubsetCount` 给出 `5 - 3 + 1 = 3`，`quorum` 为零。首波用 `NextRotateOffset` 给出的轮转起点广播到三个 agent，另两个留给第二波。这三个地址在 `addrs` 切片里是环形的，起点加三越过末尾时会自动绕回开头。
4. **回流**：三个回调各自拿到局部结果，`aggr.Send` 按 ID 去重、二分插入有序切片，`maxDist` 一路收紧到当前第十条的距离；`fastReached` 到三。同一向量按三副本存着，三个 agent 很可能回同一个 ID，去重会把后到的重复项丢掉，这既省结果槽位也避免同一条在最终列表里出现两次。若三条里有失败或候选不够 `minNum`，补波广播剩余两个，继续吞结果；补波传的是 `READ_PRIMARY`，与第一波的读客户端选择分开。
5. **定型**：聚合器结果截到十条；若某 agent 熔断未触达，`failures` 记一，但小于副本数三，`RecordPartialSuccess` 记为召回未受损——每个向量仍有两份额外的活副本可以兜住。若失败数达到三，则日志升级为 Warn，提示这次结果可能真的漏了候选。`res.RequestId` 写回原请求 ID，让客户端能把回包和请求对上。
6. **返回**：客户端拿到一个 `Search_Response`，十条距离升序，完全不知道背后拆过两次波、合并过五份回包、跳过过哪些重复 ID。对调用方而言，这与"查询一个全量索引"没有区别——这正是无状态扇出层想提供的错觉。

整个过程中最值得记住的不是任何单个字段，而是**数量语义的四次变换**：客户端的 `num=10` 变成转发的 `fnum=6`，五个 agent 的局部回包变成一份去重后的候选池，候选池再截成十条全局 Top-k，最后附上原始 `request_id` 回到客户端。每一步都有明确的 owning 函数，出问题可以逐段定位。

<figure class="wiki-viz" data-viz="vald-search-sequence" data-kind="sequence-diagram" data-title="网关到多 agent 的广播与结果回流时序"></figure>

## 关键取舍

**准确 vs 延迟。** `ratio` 越小，转发候选越少，聚合器负担越轻，但远端分片的冷门候选更容易在 agent 侧就被截掉；`ratio = 1` 时每个 agent 都回满 `num`，召回最好，代价是 N 倍候选的合并成本。`num` 没有服务端上限，所以 `maxAggrPrealloc` 这道钳位必不可少。

**等齐 vs 提前收工。** 有 grace 时走法定人数加定时器，尾延迟被 grace 卡住；没 grace 时走两波子集，第一波够就不打扰第二波。两条路都把 `agents - replica + 1` 当作"足够覆盖每个副本组"的数学下界，但前者是取消慢节点，后者是根本不先问慢节点。

**去重时机。** `valdStdAggr` 与配对堆在 `Send` 时就建映射，内存换实时；`valdSliceAggr` 推迟到 `Result` 一次性 `dedupSortByID`，省掉每轮插入映射的开销，代价是回退判定时 `uniqueCount` 要现数一遍。四种实现并存不是为了炫技，而是给不同 `num`、不同 QPS 的负载一个可切换的旋钮。

**失败定性。** 把 `InvalidArgument` 当成会让整体广播失败的错误，看似不宽容，实则必要：维度不匹配时若吞掉这个错误，客户端拿到的会是"空结果"而不是"你的向量维度错了"。相反 `NotFound` 被容忍，因为某个 agent 没有邻居是常态。

## 边界与常见误解

- **以为网关会把 `k` 乘个放大系数再广播，其实它会把 `k` 按副本覆盖率缩小**：`fnum` 落在 `ceil(num × replica / agents)` 与 `num` 之间，未配 `ratio` 时按覆盖率下界，配了 `ratio` 时向上插值。
- **以为 `ConcurrentQueue` 这个名字意味着有个并发队列，其实 `selectAggregator` 把它映射到 `newStd`**，底层是二分插入的有序切片加 `maxDist` 剪枝。这个名字来自早期版本，源码里已经没有队列结构。
- **以为熔断半开会维护"放行一半配额"的计数器，其实靠 `Total() % 2` 和每次拒绝 `onIgnore` 翻转奇偶**：拒绝被记成 ignore，不进失败率统计。这是很容易误读的一处，因为流控目标写的是"限制到百分之五十"，但实现里找不到任何百分数阈值。
- **以为 `minNum` 也会转发给每个 agent，其实 `forwardSearchConfig` 明确把它清零**，它是网关层的最终约束。把 `MinNum` 留在转发配置里会让只有少量候选的分片直接报错，而不是把候选交给网关统一判定。
- **以为第二波子集也走 ReadReplica，其实它用 `READ_PRIMARY`**：补波是用来兜首波缺口的，必须走主客户端。首波为了读扩展可以用只读副本，但缺口的补足需要看到主分片的最新状态。
- **以为任意 agent 失败都会让请求失败，其实只有零结果或 `minNum` 不满足才失败**；有结果时广播错误降级为日志里的 `bcErr`。请求成功但失败数达到副本数时，日志会升到 Warn 提示召回可能受损，这是"成功但有代价"的第三种语义。

## 源码落点

扇出主链在 `pkg/gateway/lb/handler/grpc/search.go` 的 `Search`、`searchVector`、`doSearch`、`prepareSearch`、`selectAggregator`、`calculateNum`；聚合与回退在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `aggregationSearch`、`executeSearchBroadcast`、`searchSubsetCount`、`searchQuorum`、`finalizeAggregationResponse` 与四个聚合器实现。广播原语在 `pkg/gateway/lb/service/gateway.go` 的 `Gateway`、`BroadCast`、`BroadCastSlice`、`DoMulti`；配置旋钮在 `pkg/gateway/lb/handler/grpc/option.go` 的 `WithSearchQuorumGrace`、`WithReplicationCount`。熔断证据在 `internal/circuitbreaker/breaker.go` 的 `isReady` 与 `internal/circuitbreaker/counter.go` 的 `Total`。

## 参考

- [Vald 官方文档：Search 与 gateway](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

这一页讲的是检索请求的网关扇出面，不涉及向量索引算法本身：真正算距离的是 agent 侧的 NGT / Faiss 索引。对 AI 应用来说，`Search` 是 RAG 召回阶段的入口，`num`、`ratio`、grace 三者共同决定"召回多少、等多久"，是检索质量与首字节延迟之间可以直接调的三个旋钮。
