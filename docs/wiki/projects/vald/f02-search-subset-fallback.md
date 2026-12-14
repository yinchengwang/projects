---
project: vald
feature: search-subset-fallback
title: SearchSubsetCount 子集路由：首波只打部分 agent，缺结果再补第二波
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [Aggregator, aggregationSearch, executeSearchBroadcast, searchSubsetCount, isTolerableSearchMiss, recordSearchTarget, searchAgentFailure, finalizeAggregationResponse, errGRPCClientConnNotFoundStar]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCastSlice, NextRotateOffset, BroadCastKind, READ, READ_PRIMARY, broadCastWith, clientForKind]
  - path: pkg/gateway/lb/handler/grpc/option.go
    symbols: [WithReplicationCount, WithSearchQuorumGrace, defaultOptions]
---

# SearchSubsetCount 子集路由：首波只打部分 agent，缺结果再补第二波

## 先讲个场景

你把索引副本数从默认的 3 调到 5，集群里有 12 个 agent，每个向量在 5 个不同 agent 上都有一份。客户端发来一次 `Search`，`num=10`。直觉告诉网关："12 个 agent 都得问一遍，才能凑出全局 Top-10。" 但运维手里的监控告诉你另一件事：每次搜索都有几个 agent 的 RPC 因为排队、GC 或网络抖动慢到接近 5 秒超时，尾延迟一直压不下去。

vald 的答案是：**先别问所有人。** 副本数是 5，意味着任意一个 agent 的结果集合里都包含了每个向量的至少一份拷贝；要覆盖"每个副本组至少一份"，理论上只需要问 `12 - 5 + 1 = 8` 个 agent——无论漏掉的是哪 4 个，某个向量的 5 份拷贝里总有一份落在这 8 个里。于是网关第一波只广播给 8 个 agent，剩下 4 个先不打。如果这 8 份回包合并后结果够用、没有不可容忍的失败，就直接收工；只有在结果缺失、数量不够或有 agent 明确报错时，才补打剩下那 4 个。

这里藏着三个容易被低估的问题。第一，"够用"不只是"有结果"，还要看 `minNum` 去重后够不够、首波有没有踩到不可容忍的错误。第二，补波必须走 `READ_PRIMARY` 主客户端，不能复用首波的只读副本客户端，否则读副本的 DNS 名与 pod IP 对不上，补波会退化成全量广播。第三，`ratio` 一旦配置，这套两波机制就整个关掉——按比例缩放后每个 agent 回的候选已经变少，再玩子集只会雪上加霜。这一页就把 `searchSubsetCount` 的触发条件、两波广播的先后、回退的判定和记账拆开讲清楚。

## 一句话职责

`searchSubsetCount` 在副本数大于一、未配 `ratio` 且未开 grace 提前终止时，算出 `agents - replica + 1` 作为首波目标数；`executeSearchBroadcast` 用 `NextRotateOffset` 选轮转起点做第一波 `READ` 广播，结果不够或有不可容忍失败时，用 `READ_PRIMARY` 从 `(offset + subsetCount) % len(addrs)` 补打剩余地址，两波错误用 `errors.Join` 合并，最终由 `expectedAgents` 与失败计数决定这次搜索是成功、部分成功还是失败。

## 机制是什么

### 它解决什么

**第一，用副本冗余换尾延迟。** 全量广播要等最慢的那个 agent 回包（或等到超时），而子集广播只等 `agents - replica + 1` 个。副本数越大，能跳过的 agent 越多：12 agent / 5 副本时跳过 4 个，理论上尾延迟从"等最慢的 12 个"降到"等较快的 8 个"。这不是拍脑袋的比例，而是副本覆盖的数学下界——`agents - replica + 1` 个 agent 必然命中每个副本组至少一份，所以单看召回覆盖它是完整的。

**第二，把"缺结果"变成可判定的回退条件。** 首波不一定够用：某个 agent 熔断、无连接、`ResourceExhausted`，或其局部 Top-fnum 里没有足够多的新 ID。代码用两个维度判定回退——**记账维度**（`wave1Incomplete`、`fastReached`、`failed`、`reached`）和**内容维度**（`aggr.hasResults()`、`aggr.uniqueCount()`）。任一维度不达标就补第二波，两个维度都达标就提前收工。这样既不会因为"有个 agent 刚好没邻居"（`NotFound`，可容忍）就白补一波，也不会因为"回包都在但去重后不够 `minNum`"而漏召回。

**第三，让补波不与首波重复计权。** 首波从 `NextRotateOffset` 给出的环形起点取 `subsetCount` 个连续地址，补波从 `(offset + subsetCount) % len(addrs)` 接着取剩下的 `len(addrs) - subsetCount` 个。两段在环形地址上首尾相接、互不重叠，因此同一个 agent 不会被两波各问一次——它的候选不会被合并两次，去重映射也不会因为重复 ID 误删别的候选。`NextRotateOffset` 每次调用让起点向前挪一格，避免首波总落在同一批热节点上。

<figure class="wiki-viz" data-viz="vald-subset-waves" data-kind="timeline-gantt" data-title="两波广播在时间轴上的先后：第二波从 off+count 处接上轮转偏移、不与第一波重复"></figure>

### 它不解决什么

- **不去重两波之间相同 ID 的候选。** 两波地址不重叠，但不同 agent 可能持有同一向量的不同副本，同一 ID 仍会从两个 agent 回来。去重是聚合器的职责（`seen` 映射），不是子集路由的职责。
- **不重试单个慢 agent。** 首波若某 agent 只是慢（没回包、没报错），它的缺失会体现在 `fastReached < subsetCount` 上，触发的是"补打剩余地址"，而不是"重打这一个"。整条搜索的截止时间里不会针对单个目标重试。
- **不在配了 `ratio` 时启用。** 有 `ratio` 时 `searchSubsetCount` 直接返回零，`aggregationSearch` 走全量广播——按比例缩放后的 `fnum` 本来就比 `num` 小，再砍掉一半 agent 会让召回雪崩。
- **不在开 grace 的普通 Search 上启用。** `searchQuorumGrace` 打开时，普通 Search 走的是法定人数加定时器的提前终止路径，子集路由与之互斥；只有 `LinearSearch` / `LinearSearchByID` 即便开了 grace 也仍走首波。

### 上下游是谁

- **上游**：`aggregationSearch` 先判 `s.replica > 1 && bcfg.GetRatio() == nil && (grace <= 0 || 线性搜索)`，才去 `s.gateway.Addrs(bctx)` 取全部地址并调用 `searchSubsetCount`；`subsetCount` 为零时才去算 `quorum`。两条路互斥。
- **下游**：`executeSearchBroadcast` 的 `BroadCastSlice` 落到 `gateway` 服务的 `broadCastWith`，后者从 `sync.Pool` 取 `broadcastCarrier`，把回调挂到 discoverer 客户端的 `RangeConcurrent` 上；熔断打开或无连接的 agent 根本不会执行回调，因此不会进 `failed` 也不会进 `reached`。
- **邻居**：`NextRotateOffset`、`clientForKind`、`broadCastWith` 在 `gateway.go`；`wave1Incomplete`、`fastReached`、`reached`、`failed` 记账在 `searchTargetTracker`；回退结果最终汇入 `finalizeAggregationResponse`。配置旋钮在 `option.go` 的 `WithReplicationCount` 与 `WithSearchQuorumGrace`。

## 数据结构长什么样

### 子集判定用到的三个输入

`searchSubsetCount(rpc string, agents int, bcfg *payload.Search_Config) int` 的名字里有 Subset，但它其实只读三样东西：`s.replica`（server 上的副本数字段）、`agents`（当前地址数）、`bcfg.GetRatio()`（是否配了比例）。它不看 `num`、不看 `minNum`、不看 `timeout`——那些是回退判定和收尾时才用的。这一点很重要：**子集数只由拓扑与副本数决定，与这次搜索要几条结果无关**。

`agents` 来自 `s.gateway.Addrs(bctx)`，不是 `aggregationSearch` 入参里的那个 `agents`。后者是上层根据副本数算出的广播目标数，前者是网关此刻真实可见的地址切片；两者在健康集群里相等，但在滚动发布、节点上下线时可能不同。子集广播用的是 `len(addrs)` 这个真实长度，`expectedAgents` 也因此以它为准。

### searchTargetTracker：一次请求的记账本

回退判定依赖一个从 `sync.Pool` 取出的 `searchTargetTracker`。它的字段分工如下：

| 字段 | 类型 | 谁写它 | 回退判定里怎么用 |
|---|---|---|---|
| `fastReached` | `atomic.Int64` | `recordSearchTarget` 的"无错且无慢路径"分支 | 快速路径下与 `subsetCount` 比较，不够就补波 |
| `reached` | `map[string]struct{}` | 出现过错误后的所有成功目标 | 慢路径下与 `fastReached` 相加得覆盖数 |
| `failed` | `map[string]codes.Code` | `searchAgentFailure` 判定为失败的目标 | 慢路径下 `len(failed) > 0` 直接触发补波 |
| `hasSlow` | `atomic.Bool` | 第一次出现错误时置真 | 决定走快速还是慢速判定分支 |
| `wave1Incomplete` | `atomic.Bool` | 首波出现不可容忍错误时置真 | 两个判定分支都直接触发补波 |
| `answered` | `atomic.Int64` | `aggr.Send` 成功后自增 | 给 quorum 定时器用，本页不涉及 |

池化的意义在高 QPS 下才显现：每次 Search 都要为 N 个 agent 建 `reached` / `failed` 映射和回调闭包，请求结束清空后归还 `searchTrackerPool`。释放时若 `failed` 或 `reached` 的容量超过 `maxAggrPrealloc`（4096），干脆丢弃重建，避免把巨大的映射长期挂在池里。

### 三种广播目标集

理解"子集 vs 全量"，关键是分清代码里三种目标集：

- **`addrs`**：`gateway.Addrs(bctx)` 返回的完整地址切片，环形，长度 `len(addrs)`。子集路由在这个切片上取窗口。
- **首波子集**：从 `offset` 起、`subsetCount` 个连续地址。`offset = NextRotateOffset(len(addrs))`，每次调用让起点前进一格。
- **补波子集**：从 `remOffset = (offset + subsetCount) % len(addrs)` 起、`len(addrs) - subsetCount` 个连续地址。两段拼起来正好覆盖整个环形地址一次。

<figure class="wiki-viz" data-viz="vald-subset-modes" data-kind="state-diff" data-title="子集路由与全量广播两种模式的请求量差异：agents-replica+1 与 agents 两种目标集"></figure>

### 为什么 `ratio` 一给就退回全量

`bcfg.GetRatio() != nil` 在 `searchSubsetCount` 的第一道守卫里直接返回零。`ratio` 是用户对转发候选数的插值参数：`fnum` 会在 `ceil(num × replica / agents)` 与 `num` 之间按 `ratio` 上调。配了 `ratio` 意味着用户明确想要"每个 agent 多回一些候选"——此时若还只问一部分 agent，丢失的召回无法靠剩余 agent 的更多候选补回来，因为那些 agent 根本没被问。源码把这两条路设计成互斥：要么用副本覆盖换延迟（子集 + 回退），要么用更多候选换召回（`ratio` + 全量），不让用户把两个方向的旋钮拧到互相打架的位置。

`ratio` 为零值指针与"给了具体值"在协议层是可区分的：`GetRatio() != nil` 为真才算配了，`ratio=0` 这个显式值同样会关掉子集。也就是说，用户想关掉两波机制，不需要给一个大于零的数，只要让字段出现即可。这一点在配置文件里很容易踩坑——写 `ratio: 0` 看起来像"没配比例"，实际语义是"我要按比例插值、走全量"。理解这一点，才能解释为什么监控里有些看起来"什么都没调"的搜索却没有走首波子集。

## 怎么实现的

### 入口：把一次 Search 拆成判定与执行两段

从 `Search` gRPC handler 到子集回退结束，这条链可以拆成"判定要不要走子集"和"执行两波并判定回退"两段。前一段在 `aggregationSearch` 里组合三个前置条件并算出 `subsetCount`，后一段把 `subsetCount` 交给 `executeSearchBroadcast`，由它完成窗口广播、记账判定和补波。这样分层的好处是：`subsetCount` 一旦算出来，后面的 `BroadCastSlice` 与回退逻辑对"这个数是怎么来的"完全不关心——它只知道"首波打几个、补波打剩下的"。下面按九步把这两段拆开。

### 入口判定：三种情况才进子集路由

`aggregationSearch` 在进入广播前先算出一个布尔条件：`s.replica > 1 && bcfg.GetRatio() == nil && (s.searchQuorumGrace <= 0 || rpc == vald.LinearSearchRPCName || rpc == vald.LinearSearchByIDRPCName)`。三个条件缺一不可：副本数必须大于一（否则没有冗余可换），`ratio` 必须没配（否则走全量插值），grace 必须没开或这是线性搜索（否则走法定人数提前终止）。只有条件成立，才会调 `s.gateway.Addrs(bctx)` 取地址并进入 `searchSubsetCount`；否则 `addrs` 为空切片、`subsetCount` 为零，直接落到全量 `BroadCast`。

这里有个顺序上的讲究：`quorum` 只在 `subsetCount == 0` 时才计算。也就是说，即使 grace 开了、副本数够，只要这是线性搜索导致 `subsetCount` 非零，就不会再算 quorum——两条提前收工机制不会同时挂在一次请求上。这让后面的记账逻辑简单很多：`bcancel` 只在全量路径上创建，`wave1Incomplete` 只在子集路径上被读。

`aggregationSearch` 在进入广播前先算出一个布尔条件：`s.replica > 1 && bcfg.GetRatio() == nil && (s.searchQuorumGrace <= 0 || rpc == vald.LinearSearchRPCName || rpc == vald.LinearSearchByIDRPCName)`。三个条件缺一不可：副本数必须大于一（否则没有冗余可换），`ratio` 必须没配（否则走全量插值），grace 必须没开或这是线性搜索（否则走法定人数提前终止）。只有条件成立，才会调 `s.gateway.Addrs(bctx)` 取地址并进入 `searchSubsetCount`；否则 `addrs` 为空切片、`subsetCount` 为零，直接落到全量 `BroadCast`。

这里有个顺序上的讲究：`quorum` 只在 `subsetCount == 0` 时才计算。也就是说，即使 grace 开了、副本数够，只要这是线性搜索导致 `subsetCount` 非零，就不会再算 quorum——两条提前收工机制不会同时挂在一次请求上。这让后面的记账逻辑简单很多：`bcancel` 只在全量路径上创建，`wave1Incomplete` 只在子集路径上被读。

### searchSubsetCount 的三条分支

函数体第一句是 `const searchExtraReplicaCover = 1`，它给"额外覆盖一份"的语义起了名字。紧接着是守卫：`s.replica <= 1 || agents <= s.replica || bcfg.GetRatio() != nil` 任一成立就返回零。这三条分别对应"没有冗余""agent 还没副本多""用户要走 ratio 插值"。

过了守卫，`switch rpc` 分两支。`vald.LinearSearchRPCName` 与 `vald.LinearSearchByIDRPCName` 无条件返回 `agents - s.replica + 1`——线性搜索要扫全量向量，代价高，所以即便开了 grace 也优先用子集省时间。`vald.SearchRPCName` 与 `vald.SearchByIDRPCName` 多一个条件：`s.searchQuorumGrace <= 0 && agents - s.replica + searchExtraReplicaCover < agents`，也就是"grace 没开"且"子集确实比全量小"，才返回 `agents - s.replica + 1`。其余 RPC 名落到函数末尾的 `return 0`。注意 `SearchByID` 与 `Search` 共用这条判定，它们走的是同一个 `doSearch` 扇出逻辑。

### 为什么公式是 agents 减 replica 加一

要覆盖"每个副本组至少一份"，最坏情况下你要问多少个 agent？假设一个向量存在 R 个 agent 上，集群有 A 个 agent。如果只问 A-R 个，最坏情况恰好把这 R 个全漏掉——这个向量一份都没问到。多问一个（A-R+1），无论漏掉的是哪 R-1 个，剩下的那一份必然被问到。这就是 `agents - s.replica + 1` 的由来，`searchExtraReplicaCover` 这个常量名点出了那个"+1"是"额外多覆盖一份"。12 agent / 5 副本时是 8，5 agent / 3 副本时是 3——f01 那页举的五 agent 三副本例子，首波正是 3 个。

### 首波：轮转起点与环形窗口

`executeSearchBroadcast` 收到 `subsetCount > 0`，先把 `expectedAgents` 设成 `subsetCount`，再调 `offset = s.gateway.NextRotateOffset(len(addrs))`。`NextRotateOffset` 用原子加法 `g.rrIdx.Add(1) - 1` 对 `total` 取模，total 不大于一时返回零。这个起点不是随机的，而是每次调用向前挪一格——上一轮搜索首波落在下标 0、1、2、3，下一轮就落在 1、2、3、4，长期看每个 agent 都有机会进首波，不会被固定甩到补波里。

接着调 `s.gateway.BroadCastSlice(bctxPolicy, service.READ, addrs, offset, subsetCount, cb)`。`bctxPolicy` 是用 `grpc.WithSearchBroadcastPolicy(bcastCtx)` 包过的 context，携带广播策略；首波用 `READ` 类型，优先走只读副本客户端做读扩展。

### BroadCastSlice 的四道护栏

`BroadCastSlice` 先处理三种边界：`n == 0` 返回 `false, ErrGRPCClientConnNotFound("*")`，`count <= 0` 返回 `true, nil`，`count > n` 钳到 `n`。然后 `offset %= n`，负数再加 `n` 归一到 `[0, n)`。这些归一化让上层可以放心传 `remOffset` ——它就是 `(offset + subsetCount) % len(addrs)`，天然非负且小于 n。

真正关键的是第四道护栏：`client := g.clientForKind(kind)` 之后，若 `kind == READ && client != g.client.GetClient()`，说明选中的是 ReadReplica 客户端，它的 `snapByAddr` 按 service DNS 名索引，而 `addrs` 里是 pod IP，两边对不上。此时 `BroadCastSlice` **不按切片广播**，而是退化成 `g.broadCastWith(fctx, client, kind, nil, 0, 0, false, f)` 的全量 `RangeConcurrent`，并返回 `sliced = false`。这个布尔就是上层判断"子集有没有真的按切片执行"的信号。

### sliced=false 时直接收工，不补波

`executeSearchBroadcast` 在首波返回后先检查 `sliced`。若它是 false，说明实际发生的是只读副本的全量广播，`expectedAgents` 被改写成实际答复数：快速路径取 `tr.fastReached.Load()`，慢路径再加上 `len(tr.reached) + len(tr.failed)`。然后直接 `return expectedAgents, false, err`——**不做回退判定，不补第二波**。道理很直白：所有地址已经被问过一遍了，再补波只是把同样的 agent 问第二次，既不会增加召回，还会让同一 ID 重复计入聚合器。这一步是"子集模式被降级成全量"后的正确止损。

### 回退判定：快路径与慢路径

只有 `sliced == true` 且 context 都还活着、且首波错误不是 `errGRPCClientConnNotFoundStar`（连接全部找不到，短路到收尾）时，才做回退判定。代码先按 `tr.hasSlow` 分两支：

- **快路径**（`!hasSlow`，所有目标都无错）：`needFallback = err != nil || tr.wave1Incomplete.Load() || int(tr.fastReached.Load()) < subsetCount`。只要广播返回了错误、首波被标记不完整、或成功答复数没到子集数，就补波。
- **慢路径**（出现过错误）：`reachedCount = fastReached + len(reached)`，`needFallback = err != nil || wave1Incomplete || len(failed) > 0 || reachedCount < subsetCount`。比快路径多两个条件——有明确失败目标，或覆盖数不够。慢路径不能用 `fastReached` 单独比较，因为一旦出现过错误，后续成功目标都记进 `reached` 映射而不再进 `fastReached`。

两支共用的 `wave1Incomplete` 来自回调：首波里 `rerr != nil && !isTolerableSearchMiss(rerr)` 时置真。`isTolerableSearchMiss` 把 `Canceled`、`DeadlineExceeded` 判为**不可容忍**，只把 `NotFound`、`InvalidArgument` 判为可容忍。这意味着一个被截止时间切掉的 agent 会触发补波，而一个"没有邻居"（`NotFound`）的 agent 不会——前者是集群问题，后者是数据分布的常态。

### 内容判定：hasResults 与 uniqueCount

若前面两个判定都没触发补波，代码还会补一条内容判定：当 `!needFallback` 时，再检查 `(num != 0 && !aggr.hasResults()) || (0 < minNum && aggr.uniqueCount() < minNum)`，命中就把 `needFallback` 置真。这条是为了兜住"回包都成功、记账都满，但内容不达标"的情况：比如 8 个 agent 都回了结果，但全是同一个热向量（去重后只有 1 条），客户端要 `minNum=10`，这时必须补打剩余 4 个才有机会凑够。

`hasResults` 与 `uniqueCount` 是 `Aggregator` 接口的两个方法，四种实现各有各的算法：`valdStdAggr` 与配对堆维护 `seen`/`visited` 映射，直接查映射；`valdSliceAggr` 则在 `uniqueCount` 里现场建 `seen` 数一遍。这条判定因此不是免费的——每次回退判断都可能遍历一次聚合器切片，但相比补一波 RPC 的代价，这点 CPU 可以忽略。

### 第二波：READ_PRIMARY 与 remOffset

补波用 `remOffset = (offset + subsetCount) % len(addrs)` 做起点，广播剩下的 `len(addrs) - subsetCount` 个地址。关键在类型：第二波传的是 `service.READ_PRIMARY`，不是首波的 `service.READ`。`clientForKind` 对 `READ_PRIMARY` 返回主客户端，因此 `BroadCastSlice` 里那道 `kind == READ && client != 主客户端` 的降级不会命中，补波一定按切片精确执行。源码注释点明了原因：补波是首波缺口的兜底，必须看到主分片的最新状态，不能再落到可能与 pod IP 对不上的只读副本上。

补波前 `expectedAgents` 被改成 `len(addrs)`——因为两波加起来覆盖了全部地址，收尾的失败计数要以全量为分母，而不是只算首波的 `subsetCount`。补波的回调 `cb` 与首波是同一个闭包，所以 `aggr.Send`、记账、`wave1Incomplete` 标记的逻辑对两波完全一致；区别只在广播类型与地址窗口。

### 两波错误如何合并

两波各自返回 `err` 与 `err2`。合并规则是：首波 `err == nil` 时直接取 `err2`；否则若 `err2 != nil`，用 `errors.Join(err, err2)` 把两个错误链在一起。这样收尾时 `status.ParseError` 仍能解析出主错误码，而两个波的失败信息都不会丢。`errors.Join` 的错误在 `errors.Is` 判定里对链上每个错误都成立，因此 `errGRPCClientConnNotFoundStar` 这类哨兵错误即使出现在第二波，也能被 `aggregationSearch` 的短路分支识别到。

### 失败记账：wave1Incomplete 与 isTolerableSearchMiss 的分工

这里有个容易读错的分工。`handleSearchBroadCastError` 决定"这个错误是否让整次 BroadCast 失败"：它只对 `Internal`、`Unavailable`、`ResourceExhausted`、`InvalidArgument`、`Aborted` 返回非 nil，`Canceled`、`DeadlineExceeded`、`NotFound` 返回 nil。而 `isTolerableSearchMiss` 是**另一套分类**，只服务于回退判定：只容忍 `NotFound` 和 `InvalidArgument`。

两者不一致的地方恰恰是关键：`Canceled` / `DeadlineExceeded` 在 `handleSearchBroadCastError` 里被当作可容忍（返回 nil，不让 BroadCast 失败），但在 `isTolerableSearchMiss` 里被判为**不可容忍**，于是 `wave1Incomplete` 被置真、触发补波。换句话说，一个超时的 agent 不会让请求报错，但会触发"再问一遍剩下的人"——这正是"超时用副本兜底"的意图。`recordSearchTarget` 则先判 `agentErr == nil && !hasSlow` 走快速路径加 `fastReached`，否则置 `hasSlow`、把目标写进 `reached`，并用 `searchAgentFailure` 把需要计失败的错误写进 `failed`；`searchAgentFailure` 又把 `Canceled`、`DeadlineExceeded`、`NotFound`、`InvalidArgument` 排除在 agent 失败之外。三套分类各管各的维度，不能混为一谈。

### hasSlow 一旦置真就回不到快路径

`recordSearchTarget` 的分流是单向的：只要出现过一次错误，`tr.hasSlow.Store(true)` 就再也不会翻回 false（同一请求内）。此后即便某个 agent 正常回包，它的目标名也写进 `reached` 映射而不进 `fastReached`。这解释了回退判定为什么要分快/慢两支——慢路径里 `fastReached` 不再等于成功答复数，必须加上 `len(reached)` 才是真实覆盖数。若用快路径公式去算慢请求，会把已成功但被记进 `reached` 的 agent 误判成未触达，白白触发补波。

`hasSlow` 的复位发生在 `releaseSearchTargetTracker`：请求结束时 `tr.hasSlow.Store(false)`，再把 tracker 归还 `searchTrackerPool`。因此池化复用不会把上一个请求的慢路径状态带进下一个请求——这一点看着不起眼，却是"池对象必须完全清空才能复用"的具体落实。若漏掉这行，第二个请求一进 `recordSearchTarget` 就直接走慢路径，首波本来全成功也会被 `len(failed) > 0` 的残留触发补波——那是一种极难定位的跨请求污染。

### expectedAgents 的四次改写

`expectedAgents` 是收尾算 `unreached` 的分母，它在一次子集搜索里可能被改写四次。初值是 `subsetCount`（首波目标数）；`sliced == false` 时改成实际答复数并直接返回；需要补波时改成 `len(addrs)`（两波总数）；全量路径下则直接赋 `agents`。收尾时 `unreached = max(expectedAgents - reachedCount, 0)`，只有 `bctxErr == nil && !quorumReached` 才算——即请求还在正常等待、没有提前终止时，没答的才算"未触达"。把分母搞错会让一次正常的部分成功被误记成大量失败，或反过来漏记真实的召回损失。

<figure class="wiki-viz" data-viz="vald-subset-fallback-flow" data-kind="flow-chart" data-title="subsetCount 判定与第二波 READ_PRIMARY 回退的分叉：首波缺结果才补打、够用就提前收工"></figure>

## 一次操作里数据怎么变

拿 12 agent、5 副本、`num=10`、未配 `ratio`、grace 关闭的一次 Search 走一遍：

1. **入口**：`aggregationSearch` 判 `replica=5 > 1`、`ratio == nil`、grace 为零，条件成立。`addrs = gateway.Addrs(bctx)` 拿到 12 个地址，`subsetCount = searchSubsetCount(Search, 12, bcfg) = 12 - 5 + 1 = 8`，`quorum` 保持零。
2. **首波**：`NextRotateOffset(12)` 给出起点 3（假设），`BroadCastSlice(READ, addrs, 3, 8, cb)` 向地址 3..10 广播 8 次 RPC。这 8 个地址在环形切片上连续，地址 11、0、1、2 留给补波。
3. **回流**：8 个回调各自把局部 Top-fnum 送进 `aggr.Send`，`fastReached` 累加到 8。假设其中一个 agent 回 `ResourceExhausted`：`handleSearchBroadCastError` 返回非 nil（让 BroadCast 带错），`isTolerableSearchMiss` 判不可容忍置 `wave1Incomplete=true`，`recordSearchTarget` 把它写进 `failed`。`hasSlow` 变真。
4. **回退判定**：慢路径下 `reachedCount = 7`（7 个成功），`len(failed)=1`，`needFallback` 因 `wave1Incomplete` 与 `failed` 非空而为真。`expectedAgents` 改成 12。
5. **补波**：`remOffset = (3 + 8) % 12 = 11`，`BroadCastSlice(READ_PRIMARY, addrs, 11, 4, cb)` 问地址 11、0、1、2。这四个 agent 与首波不重叠，它们的候选继续进同一个聚合器。`errors.Join` 把首波的错误与补波结果（假设无错）合并。
6. **定型**：聚合器结果截到 10 条，`failures = len(failed) + unreached = 1 + 0 = 1`，小于副本数 5，`searchRecallAtRisk` 判假，`RecordPartialSuccess` 记为召回未受损——那个报错的 agent 的向量还有 4 份额外副本在别的 agent 上。`finalizeAggregationResponse` 写回 `RequestId` 返回成功。

反过来，若首波 8 个全部成功且去重后结果达到 `minNum`，第 4 步的两个维度都判定为"够用"，`needFallback` 为假，补波根本不发生——这次搜索只打了 8 个 agent，尾延迟随首波收工，剩下 4 个完全没被打扰。这就是副本数能换延迟的直观样子。

### 另一条分支：sliced=false 时数据怎么变

把同一组参数换一个条件：假设网关配了 ReadReplica 客户端，首波的 `READ` 落到了它上面。此时 `BroadCastSlice` 内部算出的 `client` 与主客户端不同，`snapByAddr` 按 service DNS 名索引，`addrs` 里却是 pod IP——两边对不上，于是它不走窗口广播，而是退化成 `broadCastWith(..., nil, 0, 0, false, f)` 的全量 `RangeConcurrent`。返回给 `executeSearchBroadcast` 的是 `sliced=false` 加一个 nil 错误。

上层的反应不是"再补一波"，而是把 `expectedAgents` 改写成实际答复数：快速路径读 `tr.fastReached.Load()`，慢路径再加上 `len(tr.reached) + len(tr.failed)`，然后直接返回。这一步很关键：12 个地址已经被全量问过了，若还按 `subsetCount=8` 做回退判定、再补 4 个，就会把同一批 agent 各问两次，聚合器会把同一 ID 塞进来两遍。改成实际答复数后，收尾的 `unreached` 分母与真实触达数一致，既不会虚报失败，也不会重复计权。对调用方来说，这次搜索的延迟与全量广播一样——子集优化静默失效，但结果语义不变。

### 三次数量语义的变换

回头看这一页，数据形态的变换集中在三个数上：`agents=12` 与 `replica=5` 经公式变成 `subsetCount=8`，决定首波窗口；`offset=3` 与 `subsetCount=8` 经取模变成 `remOffset=11`，决定补波窗口；`expectedAgents` 从 8 改成 12，决定收尾的失败分母。三处都是"同一份拓扑在不同阶段换一种表达"，而不是三个独立的数字。把它们串起来看，就能解释为什么补波不会重复计权、为什么 `sliced=false` 必须改写分母——它们都是同一个环形地址集合在不同阶段的投影。

## 关键取舍

**覆盖下界 vs 首波延迟。** `agents - replica + 1` 是"每个副本组至少一问"的最小代理数，再少就可能整份漏掉；再多则首波变慢，失去子集的意义。副本数越大，这个下界越小，延迟收益越大——但副本本身要占更多存储与索引内存。运维调副本数时，实际上是在"存储成本"与"搜索尾延迟"之间选点。

**提前收工 vs 补波代价。** 回退判定宁可谨慎：只要有一个不可容忍错误、或覆盖数不够、或内容不达标就补波。补一波 RPC 的代价是额外的延迟和 QPS，但漏召回的代价更高。反过来，可容忍错误（`NotFound`、`InvalidArgument`）不触发补波——这些是请求本身或数据分布的问题，补问另一批 agent 也解决不了。

**只读副本 vs 主客户端。** 首波用 `READ` 可以把查询压力摊到只读副本，但代价是 DNS 名与 pod IP 可能对不上，一旦对不上就退化成全量广播（子集失效）。补波用 `READ_PRIMARY` 保证精确补齐缺口，代价是主分片承担补波压力。这个分工反映了"读扩展优先，兜底优先正确性"的取舍。

**轮转 vs 固定起点。** `NextRotateOffset` 让首波起点每次前进一格，避免热节点长期全在首波、冷节点长期全在补波。代价是路由不可预测——同一个请求重试时首波可能落在不同 agent 上，调试时不能假定固定的目标集合。

## 边界与常见误解

- **以为首波数等于 `agents - replica`，其实公式是 `agents - replica + 1`**：那个 "+1" 由常量 `searchExtraReplicaCover` 提供，是"最坏情况下再多问一个才能覆盖每个副本组"的下界；少这一个就可能把某个向量的全部副本都漏掉。
- **以为 `Canceled` / `DeadlineExceeded` 是可容忍错误、不会触发补波，其实恰恰相反**：`isTolerableSearchMiss` 只容忍 `NotFound` 与 `InvalidArgument`，把前两者判为不可容忍并置 `wave1Incomplete=true`。它们虽然在 `handleSearchBroadCastError` 里不让整次广播失败，但会触发补波。三套错误分类各管各的维度，混用就会读错这段逻辑。
- **以为补波和首波用同一种读客户端，其实补波用 `READ_PRIMARY`**：首波为读扩展走 `READ`（可能是只读副本），补波必须走主客户端；若首波的 `READ` 落到 ReadReplica 客户端导致 `sliced=false`，代码直接收工不补波，因为那时已经全量问过了。
- **以为配了 `ratio` 会同时启用子集与比例缩放，其实两者互斥**：`bcfg.GetRatio() != nil` 直接让 `searchSubsetCount` 返回零，走全量广播；源码不允许把"少问 agent"和"每个 agent 多回候选"两个方向拧在一起。
- **以为 grace 打开就一定走 quorum 提前终止，其实线性搜索是例外**：`LinearSearch` / `LinearSearchByID` 即便 grace 打开仍会算出非零 `subsetCount` 走两波，且此时 `quorum` 不计算——两套提前收工机制互斥。
- **以为回退只看"有没有结果"，其实还要看去重后够不够 `minNum`**：`needFallback` 在记账维度之外还有内容维度——`num != 0` 但聚合器无结果，或 `minNum > 0` 但 `uniqueCount()` 不够，都会触发补波。8 个 agent 都回同一个热 ID 时，这条判定是唯一能救召回的关卡。

## 源码落点

子集判定在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `searchSubsetCount`（含常量 `searchExtraReplicaCover`）与 `aggregationSearch` 入口的条件组合；两波执行与回退在同一文件的 `executeSearchBroadcast`，回调里的分类在 `isTolerableSearchMiss`、`handleSearchBroadCastError`、`searchAgentFailure`，记账在 `recordSearchTarget` 与 `searchTargetTracker`。广播原语在 `pkg/gateway/lb/service/gateway.go` 的 `BroadCastSlice`、`NextRotateOffset`、`clientForKind`、`broadCastWith` 与 `BroadCastKind` 常量 `READ` / `READ_PRIMARY`。配置旋钮在 `pkg/gateway/lb/handler/grpc/option.go` 的 `WithReplicationCount`、`WithSearchQuorumGrace` 与 `defaultOptions`。

## 参考

- [Vald 官方文档：Gateway 与搜索配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

这一页讲的是分布式检索的"用冗余换延迟"：副本数不只是可用性手段，更是子集路由缩小查询面的依据。对 AI 应用来说，RAG 召回阶段往往要同时满足低延迟与高覆盖，vald 的两波广播给出了一个可复用的模式——先用理论下界算出"最少问几个"，再用内容判定兜住"问了但不够"的情况，最后用轮转避免热点固定。对应到多检索器 / 多模型投票系统，同样是"先问一个法定子集、不够再补"的思路；但要记住三套错误分类不能混用，一个"超时"在无错判定里是可容忍的，在回退判定里却是必须补波的信号——这种语义分裂正是从源码搬到设计时最容易丢的细节。
