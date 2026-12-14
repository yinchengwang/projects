---
project: vald
feature: search-quorum-early-stop
title: SearchQuorum 法定人数提前终止：凑够应答就取消剩下的慢 agent
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [Aggregator, aggregationSearch, executeSearchBroadcast, searchQuorum, searchTargetTracker, recordSearchTarget, handleSearchBroadCastError, errSearchQuorumReached, quorumError, finalizeAggregationResponse, searchRecallAtRisk]
  - path: pkg/gateway/lb/handler/grpc/option.go
    symbols: [WithSearchQuorumGrace, defaultOptions]
  - path: pkg/gateway/lb/handler/grpc/handler.go
    symbols: [searchQuorumGrace]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCast, broadCastWith, BroadCastKind]
---

# SearchQuorum 法定人数提前终止：凑够应答就取消剩下的慢 agent

## 先讲个场景

一次 `Search` 广播给 12 个 agent，其中两个正好赶上节点 GC，RPC 要拖到 5 秒超时才回。其余十个都在几十毫秒内返回了结果。如果网关老老实实等全部 12 个，客户端的 P99 就被那两个慢节点钉死在 5 秒——即使它们的结果对全局 Top-10 毫无贡献，因为其余 10 个已经覆盖了每个副本组。

vald 的回答是**法定人数加宽限期**：副本数是 3 时，`searchQuorum` 算出 `12 - 3 + 1 = 10`。第 10 个 agent 把结果完整送进聚合器之后，网关挂一个 grace 定时器；这段宽限期内，其他 agent 的结果照常进来。定时器一到点，网关取消广播 context——还在跑的慢 agent 被主动 cancel，请求立刻收工返回。关键是这个取消走的是**只包住广播本身**的子 context：聚合器已经吞下的结果一个都不会丢，被取消的慢 agent 也不会被记成失败，因为代码会把 "被主动取消" 与 "RPC 失败" 区分开。

这一页要讲清楚三件事：quorum 阈值为什么按副本数推、`answered` 计数为什么放在 `aggr.Send` 之后、取消之后为什么要把 `context.Canceled` 错误清掉。这三处顺序上的细节，任何一处挪动都会让"提前终止"退化成"丢结果"或"误报失败"。

## 一句话职责

`searchQuorum` 在 grace 打开、副本数大于一且 agent 数多于副本数时返回 `agents - replica + 1`；`executeSearchBroadcast` 在全量广播的回调里等 `answered` 恰好等于 quorum 才挂 `time.AfterFunc(searchQuorumGrace, bcancel(errSearchQuorumReached))`，广播返回后停掉定时器、用 `context.Cause` 判定是否提前收工，并把因取消而生的 `context.Canceled` 错误清空，再交给 `finalizeAggregationResponse` 定型。

## 机制是什么

### 它解决什么

**第一，把尾延迟与最慢节点解耦。** 没有 quorum 时，广播要等全量 agent 回来或等超时；有 quorum 时，只要满足副本覆盖下界的那一批回来，再等一个很短的 grace，就可以收工。两个慢 agent 不再决定客户端的等待时间——它们的 RPC 被 cancel 掉，请求在 grace 到点时返回。副本数越大，`agents - replica + 1` 越小，能提前收工得越早。

**第二，让"提前终止"不破坏聚合正确性。** 网关没有在"第 10 个结果到达"的瞬间就返回，而是先等一个 grace 期。这段窗口的意义是：第 10 个之外可能还有几个 agent 已经在回包路上了，它们的候选可能更优；grace 给它们一个到达的机会。只有窗口关闭时才真正切断广播。而且计数放在 `aggr.Send` **完成之后**——被计入 quorum 的那个 agent 的结果必定已经进了聚合器，不存在"算数了但结果没吞下"的竞态。

**第三，把取消从失败里摘出去。** 广播 context 被 cancel 后，`BroadCast` 会返回 `context.Canceled`。如果直接把这个错误交给收尾，客户端会收到一个"搜索失败"，明明结果已经够用。代码用 `context.Cause(bcastCtx)` 判断取消原因是不是 `errSearchQuorumReached`，是且错误只是 `context.Canceled` 时把错误清空。同样，记账时 `quorumReached` 为真会让 `unreached` 不计算——那些还在跑的 agent 是被计划内取消的，不是没答。

<figure class="wiki-viz" data-viz="vald-quorum-flow" data-kind="flow-chart" data-title="answered 达到 quorum 后挂 grace 定时器、到点取消广播上下文的分叉"></figure>

### 它不解决什么

- **不保证全局 Top-k 一定最优。** quorum 只保证"每个副本组至少一问"，同一副本组里另一份更优的候选可能被 grace 切断。这是用少量召回精度换尾延迟，副本数越大、grace 越短，损失越可能显现。
- **不在副本数为一或 agent 数不大于副本数时启用。** `searchQuorum` 在这两种情况下返回零，表示等全部——没有冗余可跳，提前终止没有数学依据。
- **不取消已经吞进聚合器的结果。** 取消只作用于广播 context（`bcastCtx`），不作用于聚合器，也不作用于父 context。已经 `Send` 的候选在 `Result` 里照常出现。
- **不与子集路由同时生效。** `quorum` 只在 `subsetCount == 0` 时计算；线性搜索即便 grace 打开也会算出非零 `subsetCount`，走两波子集而不是 quorum。

### 上下游是谁

- **上游**：`option.go` 的 `WithSearchQuorumGrace` 把配置字符串解析成 `time.Duration` 写进 server 的 `searchQuorumGrace` 字段；空串、解析失败、非正数都不设置，等于关掉提前终止。`WithReplicationCount` 决定副本数 `s.replica`。
- **下游**：`aggregationSearch` 把 `quorum` 传给 `executeSearchBroadcast`；后者在回调里操作 `searchTargetTracker.answered` 与 `qtimer`，在广播返回后读 `context.Cause(bcastCtx)` 判定提前收工；最终 `finalizeAggregationResponse` 按结果数与 `failures` 定型。
- **邻居**：`BroadCast` 落到 `gateway.broadCastWith`，它把回调挂到 discoverer 客户端的 `RangeConcurrent`；context 取消后，尚未执行的回调不再触发，这正是"取消不算失败"的实现基础。

## 数据结构长什么样

### searchQuorumGrace：一个字符串旋钮

`WithSearchQuorumGrace(dur string)` 是 functional option：空串直接返回不设置；否则 `timeutil.Parse(dur)` 解析，解析失败或 `d <= 0` 同样返回；只有解析出正时长才写 `s.searchQuorumGrace = d`。这里没有默认值——`defaultOptions` 里没有给 grace 设正时长，因此**不配置就是关掉提前终止**。这一点很重要：quorum 是 opt-in 的能力，不是默认行为。

字段本身是 `time.Duration`，挂在 gRPC handler 的 `server` 结构上。它同时被两处读：`searchQuorum` 用它判断要不要返回阈值，`executeSearchBroadcast` 用它作为 `time.AfterFunc` 的延时。同一个字段既是开关又是时长，所以"非正即关闭"的逻辑必须在两处都写一遍——`searchQuorum` 里是 `s.searchQuorumGrace <= 0` 返回零，`executeSearchBroadcast` 里则依赖 `quorum > 0` 才创建 `bcancel`，不会走到 `AfterFunc`。

### quorum 阈值：一个整数

`searchQuorum(agents int) int` 的返回值只有两种：零（等全部）或 `agents - s.replica + 1`。守卫是 `s.searchQuorumGrace <= 0 || s.replica <= 1 || agents <= s.replica`。三条分别对应"开关没开""没有副本冗余""agent 还没副本多"，任一成立就返回零。返回零的语义在源码注释里写得很清楚：早停被禁用，或复制留下的可跳空间为零。

阈值的推导与子集路由共用同一个数学下界：`agents - replica + 1` 个 agent 必然包含每个副本组至少一份。区别只在用法——子集路由用它决定"先问几个"，quorum 用它决定"答几个就够"。12 agent / 3 副本时是 10，5 agent / 3 副本时是 3。

### searchTargetTracker 里的三个 quorum 成员

| 成员 | 类型 | 写入点 | 在 quorum 流程里的作用 |
|---|---|---|---|
| `answered` | `atomic.Int64` | 回调里 `aggr.Send` 与 `recordSearchTarget` 之后 `Add(1)` | 恰好等于 quorum 时挂定时器；只加不减 |
| `qtimer` | `atomic.Pointer[time.Timer]` | `tr.qtimer.Store(time.AfterFunc(...))` | 广播返回后 `Load()` 出来 `Stop()`，防止定时器在请求结束后误触发 |
| `hasSlow` / `reached` / `failed` | `atomic.Bool` / 两个 map | `recordSearchTarget` | 与 `quorumReached` 一起决定收尾时 `unreached` 怎么算 |

这三个成员从 `searchTrackerPool` 取出的 tracker 上来，请求结束由 `releaseSearchTargetTracker` 清零并归还。`answered` 用原子加法是因为广播回调并发执行；`qtimer` 用原子指针是因为"挂定时器"在回调里，"停定时器"在主 goroutine 的广播返回后，两者可能同时发生。

### errSearchQuorumReached：一个自定义错误类型

`quorumError` 是定义为 `string` 的类型，实现了 `Error() string` 返回自身字符串；`errSearchQuorumReached` 是它的一个常量值 `"search quorum reached"`。它不是 `errors.New` 出来的错误，也不是 gRPC status——它是一个**取消原因**，通过 `context.WithCancelCause` 的 `bcancel(cause)` 挂到 context 上，之后用 `errors.Is(context.Cause(bcastCtx), errSearchQuorumReached)` 判定。用具体类型而不是字符串比较的好处是：即使将来有别的取消原因也同为字符串，类型不同的错误不会被 `errors.Is` 误判为同一个。

### quorumReached：把取消原因变成记账开关

`executeSearchBroadcast` 的返回值里有一个 `quorumReached bool`，它由 `bcancel != nil && errors.Is(context.Cause(bcastCtx), errSearchQuorumReached)` 算出，随后一路传到 `aggregationSearch` 的失败记账段。它是连接"取消动作"与"失败语义"的桥梁：为真时，收尾段跳过 `unreached` 的计算，因为那些被掐断的 agent 是计划内取消，不是没答。若只清了 `err` 却不算 `quorumReached`，客户端虽收到成功回包，监控仍会多出一批虚假的 `Unavailable` 失败——这正是 `quorumReached` 必须单独作为一个返回布尔值存在的原因。

### bcastCtx 与 bctx：两层 context 的分工

理解这一页最容易漏掉的结构，是两层 context 各有各的 lifetime。父 `bctx` 由 `aggregationSearch` 用 `context.WithTimeout(parentCtx, timeout)` 派生，管的是"这次搜索最多能等多久"；子 `bcastCtx` 由 `executeSearchBroadcast` 用 `context.WithCancelCause(bctx)` 派生，管的是"广播还在不在向 agent 打"。quorum 定时器只取消后者，于是 `bctx.Err()` 仍是 nil，`finalizeAggregationResponse` 不会把一次正常的提前收工当成超时失败。反过来，若客户端自己取消了父 context，`bctx.Err()` 变非零，`bcastCtx` 也随之结束，但 `context.Cause(bcastCtx)` 不会是 `errSearchQuorumReached`，`quorumReached` 为假——两种取消被干净地区分开。

<figure class="wiki-viz" data-viz="vald-quorum-machine" data-kind="step-machine" data-title="grace 定时器从启动到 bcancel 触发的状态推进：期间结果继续入聚合器"></figure>

## 怎么实现的

### 第一步：把配置字符串变成开关与时长

`WithSearchQuorumGrace` 是全链路的第一现场。它接收字符串而不是 `time.Duration`，因为配置来自 YAML / Helm values，必须先解析。空串、`timeutil.Parse` 报错、解析结果非正——三种情况都直接返回，server 的 `searchQuorumGrace` 保持零值。源码注释明确写了：空、无效、非正的时长都会禁用提前终止。因此运维若把 `searchQuorumGrace: 0s` 写进配置，得到的不是"零宽限立即取消"，而是"彻底关掉 quorum"——这是个很容易踩的语义坑。

`WithReplicationCount` 同样只在 `rep > 0` 时写 `s.replica`，所以副本数缺失时默认走 f01 里 `defaultOptions` 设定的值。两个 option 组合起来决定 quorum 的两个输入：时长开关与副本数。

### 第二步：searchQuorum 算阈值或返回零

`searchQuorum(agents int)` 只有四行有效代码。先看三道守卫：grace 非正、副本数不大于一、agent 数不大于副本数，任一命中就返回零。过了守卫，返回 `agents - s.replica + 1`。这个函数是纯函数——它不碰 context、不碰聚合器、不记账，只把拓扑参数换成一个整数。这种纯粹性让它可以被单独测试：改变 grace、副本数或 agent 数，阈值变化完全可预测。

返回零的调用方语义是"等全部"：`executeSearchBroadcast` 里 `subsetCount == 0 && quorum > 0` 才创建 `bcastCtx` 与 `bcancel`；quorum 为零时 `bcancel` 是 nil，回调里的计数分支根本不会进入。所以关掉 quorum 不只是"定时器不触发"，而是连 `answered` 计数、原子指针存储都不会发生——热路径上几乎零开销。

### 第三步：与子集路由互斥的分叉

`aggregationSearch` 里有一段先决条件：`s.replica > 1 && bcfg.GetRatio() == nil && (s.searchQuorumGrace <= 0 || rpc 是线性搜索)` 成立时才取 `addrs` 并算 `subsetCount`。也就是说，普通 `Search` 在 grace 打开时**根本不会进入子集路径**，`addrs` 为空、`subsetCount` 为零，接着 `quorum = s.searchQuorum(agents)` 才会被调用。反过来，线性搜索即便 grace 打开也会算出非零 `subsetCount`，此时 `quorum` 保持零——两套机制互斥，一次请求只会挂一种提前收工策略。

这个互斥让 `executeSearchBroadcast` 的实现大幅简化：子集路径只处理 `wave1Incomplete` 与补波，quorum 路径只处理 `answered` 与 `bcancel`。主广播返回后的定时器清理与 Cause 判定只在全量路径上执行，因为 `subsetCount > 0` 的分支在补波判定后就 `return` 了，根本走不到那里。

### 第四步：用 WithCancelCause 包住广播

`executeSearchBroadcast` 开头把 `bcastCtx` 初始化为父 `bctx`，`bcancel` 为 nil。只有 `subsetCount == 0 && quorum > 0` 时才执行 `bcastCtx, bcancel = context.WithCancelCause(bctx)`。源码注释点出了关键设计：`bcastCtx` **只包住广播**，所以提前终止停掉的是剩余的 agent 调用，而聚合器保留它已经收到的每一项结果。

`bctxPolicy := grpc.WithSearchBroadcastPolicy(bcastCtx)` 把这个子 context 变成广播策略传给 `BroadCast`。而 `aggregationSearch` 里的 `bctx` 是另一层——它由 `context.WithTimeout(parentCtx, timeout)` 派生，用来控制整次搜索的截止时间。两层 context 的分离是整页最需要记住的结构：`bctx` 管"这次搜索最多等多久"，`bcastCtx` 管"广播还在不在打"；quorum 取消只动后者，所以 `bctx.Err()` 在提前收工时仍然是 nil，收尾不会把它误判成超时。

### 第五步：回调里先 Send 再计数

广播回调 `cb` 的顺序是整页的核心不变量。`r, rerr := call(sctx, vc, copts...)` 拿到局部结果后，先分类错误；若 `r` 为 nil 或无结果，只 `recordSearchTarget(tr, target, nil)` 就返回，**不增加 answered**。只有 `aggr.Send(sctx, r)` 成功之后，才 `recordSearchTarget(tr, target, nil)`，然后再 `if bcancel != nil && int(tr.answered.Add(1)) == quorum` 挂定时器。

"没有结果不算 answered" 是有意的：一个 agent 回空结果，说明它没有可贡献的候选，把它计入法定人数会让网关在一个"虚假的满足"上提前收工。`Send` 在计数之前则保证了：被计入 quorum 的那一次应答，它的结果已经完整进了聚合器——提前终止永远不会丢掉某个"算数"的 agent 的结果。源码注释写得很直接：计数放在结果全部送进聚合器之后，避免提前终止丢掉某个计入法定人数的 agent 的结果。

### 第六步：恰好等于 quorum 才挂定时器

条件用的是 `int(tr.answered.Add(1)) == quorum`，不是 `>= quorum`。为什么用等号？因为定时器只需要挂一次：第 quorum 个应答触发后，`answered` 继续增长，若用 `>=` 就会在每个后续应答上重复挂定时器，前一个还没触发就被后一个覆盖，`qtimer` 指向的旧定时器再也不会被 `Stop`，请求结束后它会悄悄触发一次 `bcancel`——虽然 context 已经结束，但这是一次无谓的定时器泄漏。`==` 保证只有第 quorum 次调用进入分支。

`tr.qtimer.Store(time.AfterFunc(s.searchQuorumGrace, func() { bcancel(errSearchQuorumReached) }))` 把定时器句柄存进原子指针。定时器在新 goroutine 上运行，到点调用 `bcancel` 并传入 `errSearchQuorumReached` 作为取消原因。这里 `bcancel` 是 `context.CancelCauseFunc`，不只是 `CancelFunc`——它让取消"有理由"，收尾时才能区分"法定人数达成而主动取消"与"父 context 被外部取消"。

### 第七步：宽限期内结果继续进来

定时器挂上之后，广播并没有停。`BroadCast` 继续把回调派给剩余的 agent，它们的 `call` 照常执行、`aggr.Send` 照常吞结果。宽限期的意义就在这里：它给"已经在路上"的回包一个到达窗口。假设 quorum=10、第 10 个在 20ms 到达、grace=5ms，那么 20–25ms 之间回来的第 11、12 个结果也会被合并——它们若含有更优候选，最终 Top-k 会据此更新。只有 grace 到点，`bcancel` 才把还没执行的回调掐断。

这段并发也解释了 `qtimer` 为什么用原子指针：`AfterFunc` 的 goroutine 与广播主 goroutine 之间没有 happens-before 保证，主 goroutine 在广播返回时可能正在 `Load` 定时器，而第 quorum 个回调刚 `Store`。用原子操作避免数据竞争，代价只是每次 `Load` / `Store` 一次原子读写。

### 第八步：广播返回后停定时器、判原因

`err = s.gateway.BroadCast(bctxPolicy, service.READ, cb)` 返回后，第一件事是 `if t := tr.qtimer.Load(); t != nil { t.Stop() }`。这个 `Stop` 是必要的：如果 quorum 从未达成（例如只回来 5 个 agent 就到超时），定时器根本不该触发；若已达成但广播因其他原因提前返回，也不该让定时器在请求结束后往一个已结束的 context 上再 cancel 一次。

接着 `quorumReached = bcancel != nil && errors.Is(context.Cause(bcastCtx), errSearchQuorumReached)`。注意这里判的是 `context.Cause` 而不是 `bcastCtx.Err()`——后者只会告诉你"被取消了"，前者才告诉你"为什么被取消"。如果父 context 被外部取消，Cause 是 `context.Canceled` 而不是 `errSearchQuorumReached`，`quorumReached` 为假，这次不算提前收工。判定完立刻 `bcancel(nil)`：源码用 nil 作为原因调用一次，是为了释放 context 绑定的资源（cancelCtx 的 children / cause 字段），即使提前收工分支已经用过Cause，这里也要收尾一次。

### 第九步：取消不算失败

`if quorumReached && errors.Is(err, context.Canceled) { err = nil }` 是"提前终止不报错"的关键一行。广播被 `bcancel` 取消时，`RangeConcurrent` 会让尚未执行的回调收到取消信号，`BroadCast` 最终把 `context.Canceled` 聚合成错误返回。若不清理，收尾的 `finalizeAggregationResponse` 会把它解析成一个失败并返回给客户端。代码只在两个条件同时成立时清理：确实是 quorum 触发的取消、且错误只是 `context.Canceled`。若错误里还掺着 `Internal` 之类的真实失败，`errors.Is(err, context.Canceled)` 可能仍为真但其他错误也在——这里用的是 `errors.Is` 而不是等值比较，所以混合错误的处理值得留意：只要错误链里含 `Canceled` 且 quorum 达成，整个 err 就被清空。这是源码当前的行为，读这段时不要以为它会保留混合错误里的其他部分。

还有一个配套分类：`handleSearchBroadCastError` 对 `context.Canceled` 直接返回 nil，对 `DeadlineExceeded` 也返回 nil。因此被 cancel 的 agent 回调即便执行了，也不会因为取消而被记为让广播失败的错误；`searchAgentFailure` 同样把 `Canceled` / `DeadlineExceeded` 排除在 agent 失败之外。三处配合使用，才让"主动取消"在整条链上都不产生失败信号。

### 第十步：quorumReached 改写失败记账

回到 `aggregationSearch` 的收尾段，失败计数的核心是 `unreached = max(expectedAgents - reachedCount, 0)`，但外面包了一层 `if bctxErr == nil && !quorumReached`。`quorumReached` 为真时，`unreached` 保持零——那几个还在跑、被计划内取消的 agent 不算未触达。这一步与第九步的 `err = nil` 是互补的：前者让请求不报错，后者让指标不虚报失败。

`expectedAgents` 在全量路径下等于 `agents`，所以没有 quorum 时若只回来 8/12，`unreached` 是 4，`failures` 至少为 4；有 quorum 且达成时同样是 8/12，但 `unreached` 为零，`failures` 只算真实报错的 agent。这就是为什么监控里"quorum 提前收工"的请求不会显示大量 `Unavailable` 失败——不是那些 agent 没失败被藏起来了，而是它们被主动取消，本来就不该算失败。

### 第十一步：定时器未触发时的收尾

quorum 达成但 grace 期还没到广播就返回了（例如剩余 agent 全部快速回完），`qtimer.Stop()` 让定时器作废，但 `context.Cause(bcastCtx)` 此时是什么？`bcancel(nil)` 在 `Stop` 之后才调用，所以 Cause 仍是 nil——`quorumReached` 为假，这次不算提前终止，正常等全量结果。这是正确的：既然所有人都回来了，就不需要"提前"收工，全部结果都在聚合器里。若 grace 到点先触发了 `bcancel(errSearchQuorumReached)`，则 Cause 带上原因，`quorumReached` 为真，走提前收工分支。两者之间的时序由 `Stop` 与 `AfterFunc` 的竞争决定，原子指针保证读取安全。

### 第十二步：交给 finalizeAggregationResponse 定型

前面所有分支最终汇入 `finalizeAggregationResponse`。它拿到的是 `aggr.Result()`、被清理过的 `err`、以及由 `quorumReached` 修正过的 `failures`。若结果非空且 `err` 已清空，请求成功返回；`failures > 0` 时记 `RecordPartialSuccess`，判据仍是 `searchRecallAtRisk(failures, replica)`——失败数达到副本数才算召回受损。提前终止本身不增加 `failures`，所以 quorum 达成不会被误记为召回风险。

`bctxErr` 在这条路径上通常是 nil（quorum 只取消了 `bcastCtx`），因此收尾不会误报超时。这也从另一个角度说明为什么 context 要分两层：若 quorum 直接取消父 context，`bctxErr` 会变成 `context.Canceled` 甚至被误判为 `DeadlineExceeded`，收尾逻辑就会把一次正常的提前收工当成超时失败。

### 第十三步：提前收工不会影响 RequestId 回写

`finalizeAggregationResponse` 的最后一行是 `res.RequestId = bcfg.GetRequestId()`。提前终止路径下 `bcfg` 仍是客户端原始配置（网关只把它 `CloneVT` 成转发配置，没有覆盖原对象），所以 `RequestId` 原样写回。客户端拿到的回包与"等齐全部 agent"的回包在字段形态上完全一致——它无法从响应本身看出这次搜索是 40ms 提前收工还是 5 秒等齐，只能从 metrics 里的 `RecordPartialSuccess` 或日志里看到端倪。这种"语义透明"正是提前终止能作为纯性能优化上线的前提：调用方不需要改代码，也不需要理解 quorum。

### 第十四步：关闭 quorum 时的零成本路径

把配置旋钮拧回默认值，整条 quorum 路径几乎不留开销。`searchQuorum` 见 grace 非正直接返回零；`executeSearchBroadcast` 里 `subsetCount == 0 && quorum > 0` 不成立，`bcastCtx` 保持等于 `bctx`、`bcancel` 为 nil；回调里 `if bcancel != nil && ...` 短路，不做原子加法也不挂定时器；广播返回后 `tr.qtimer.Load()` 拿到 nil，`quorumReached = bcancel != nil && ...` 为假。唯一多出来的成本是回调里那次 nil 检查。这是一个值得记住的设计模式：opt-in 功能关闭时，热路径上应当退化成一次分支判断而不是一堆空对象分配——vald 这里用 `bcancel == nil` 同时表达"不计数、不定时器、不判 Cause"三种关闭语义。

## 一次操作里数据怎么变

12 agent、3 副本、`searchQuorumGrace=5ms`、配置里 `ratio` 为空的一次普通 `Search`：

1. **配置**：`WithSearchQuorumGrace("5ms")` 解析出 `searchQuorumGrace = 5ms`，`WithReplicationCount(3)` 设 `s.replica = 3`。grace 打开，普通 `Search` 不满足子集路由条件，`addrs` 为空、`subsetCount = 0`。
2. **阈值**：`searchQuorum(12)` 过三道守卫（grace 正、副本 3>1、agent 12>3），返回 `12 - 3 + 1 = 10`。
3. **包 context**：`subsetCount == 0 && quorum == 10 > 0` 成立，`bcastCtx, bcancel = context.WithCancelCause(bctx)`。父 `bctx` 仍带 5 秒超时，子 `bcastCtx` 只管广播。
4. **回流**：前 9 个 agent 在 30ms 内回包，`aggr.Send` 逐个吞结果，`answered` 到 9，`recordSearchTarget` 全部走快速路径 `fastReached=9`。没有定时器。
5. **第 10 个**：第 10 个 agent 在 35ms 回包，`aggr.Send` 完成后 `answered.Add(1)` 返回 10，恰好等于 quorum。`tr.qtimer.Store(time.AfterFunc(5ms, bcancel(errSearchQuorumReached)))` 挂上定时器。
6. **宽限期**：35–40ms 之间第 11 个 agent 回包，结果继续进聚合器，`answered` 到 11（但不再挂定时器，因为不等 quorum）。第 12 个仍在 GC 中。
7. **取消**：40ms 定时器触发，`bcancel(errSearchQuorumReached)` 取消 `bcastCtx`，第 12 个 agent 的回调被掐断，它没有进 `reached` 也没有进 `failed`。
8. **收尾**：`BroadCast` 返回 `context.Canceled`；`qtimer.Stop()`（已触发的 Stop 返回 false，无妨）；`context.Cause(bcastCtx)` 是 `errSearchQuorumReached`，`quorumReached=true`；`bcancel(nil)` 收尾；`err` 被清空。`bctxErr` 仍是 nil，`quorumReached` 为真所以 `unreached=0`，`failures=0`。
9. **返回**：聚合器结果截到 `num`，写回 `RequestId`，客户端在约 40ms 拿到 Top-10——而不是等第 12 个 agent 到 5 秒超时。

### 同一组参数的另一条时序：定时器没到点

把上面第 7 步换一个条件：假设第 12 个 agent 在 38ms 回包，早于 40ms 的 grace 到点。那么第 11、12 个结果都在宽限期内进了聚合器，`answered` 到 12。主 goroutine 在广播自然返回后先 `qtimer.Load()` 拿到定时器、调 `Stop()` 把它作废；此时 `AfterFunc` 的 goroutine 还没触发，`context.Cause(bcastCtx)` 仍是 nil。紧接着 `bcancel(nil)` 收尾，`quorumReached` 为假——这次不算提前终止，12 份结果全在聚合器里，`unreached=0` 是因为所有人都答了，不是因为 quorum 把分母抹掉。这个分支说明 quorum 的价值来自"有人没答时提前收工"，而不是"定时器本身"；当所有 agent 都够快时，定时器只是个被停掉的多余句柄。

### 三组数字在这一页里的角色

回过头看，真正驱动状态变化的只有三个数：`quorum=10` 决定"第几个应答挂定时器"，`grace=5ms` 决定"定时器多久后切断广播"，`answered` 这个不断增长的计数器决定"当前到了哪一步"。前两个来自配置与拓扑，是静态的；第三个在并发回调里累加，是动态的。`== quorum` 的比较把静态阈值与动态计数接起来，`time.AfterFunc` 把静态时长接到取消动作上，`context.Cause` 再把取消动作翻译成收尾语义。理解这三个数的分工，就能解释为什么改副本数会影响延迟、改 grace 会影响召回、而改 `answered` 的计数时机（比如挪到 `Send` 之前）会直接破坏正确性——它们虽然都只是个整数，却分别站在配置、时序、结果三条链的交点上。

<figure class="wiki-viz" data-viz="vald-quorum-curve" data-kind="curve-plot" data-title="quorum 阈值变化时延迟与召回覆盖的取舍曲线：阈值越低越快但覆盖越窄"></figure>

## 关键取舍

**阈值越低越快，但覆盖越窄。** quorum 由 `agents - replica + 1` 推出，副本数越大阈值越低、提前收工越早。但这个下界只保证"每个副本组至少一份"，不保证"每份都被看过"。阈值压到最低时，同一副本组里更好的那份候选很可能被宽限期切断。曲线上体现为：延迟随阈值下降而降低，召回覆盖也随之收窄——两条线在阈值接近 agent 数时交汇于"全量等待"，在阈值接近副本数时拉开差距。

**grace 时长决定"给在路上的人多久"。** grace 太短，已经在网络里的好结果会被切断；grace 太长，又退化成等慢节点。它不是"等多久才取消"的独立旋钮，而是与 quorum 配合：quorum 决定"什么时候开始计时"，grace 决定"计时多久"。源码把两者放进同一个 option 族正是这个原因——分开调会得到互相打架的行为。

**只取消广播，不动聚合器与父 context。** 这是整页最重要的结构取舍。若取消父 context，收尾会把提前收工误判成超时，聚合器里已吞的结果也可能因 `ctx.Err()` 被 `Send` 拒绝。分层之后，取消的爆炸半径被限制在"剩余 agent 调用"上，结果合并与超时判定完全不受影响。

**用等号挂一次定时器。** `== quorum` 而不是 `>= quorum` 让定时器只挂一次，避免后续应答覆盖定时器句柄造成泄漏。这是实现细节，但它直接决定 `qtimer.Stop()` 是否总能停到正确的定时器——用 `>=` 会让最后挂的那个定时器之外全都泄漏。

## 边界与常见误解

- **以为 grace 配 `0s` 是"立刻取消"，其实是"彻底关掉"**：`WithSearchQuorumGrace` 对空串、解析失败、非正时长都不设置，`searchQuorum` 见 grace 非正直接返回零。想立刻收工没有这个旋钮，只能靠缩短超时。
- **以为第 quorum 个 agent 一到就取消，其实先挂定时器等 grace**：`answered == quorum` 只是启动 `time.AfterFunc`，宽限期内剩余 agent 的结果继续进门。第 quorum 个本身的结果必定已 `Send`——计数在 `Send` 之后，不是之前。
- **以为取消会让客户端收到错误，其实会被清空**：`quorumReached` 且错误只是 `context.Canceled` 时，`err = nil`。被取消的 agent 既不算失败也不算未触达——`quorumReached` 为真时 `unreached` 不计算。
- **以为 quorum 取消会传播到整次搜索的超时 context，其实只动广播子 context**：`bcastCtx` 由 `context.WithCancelCause(bctx)` 派生，只包住 `BroadCast`；`bctx` 的 deadline 不受影响，`bctxErr` 在提前收工时仍是 nil。
- **以为 `answered >= quorum` 就该挂定时器，其实用的是 `==`**：后续应答会让计数继续增长，用 `>=` 会重复挂定时器，旧定时器脱离 `qtimer` 后再也不会被 `Stop`，成为请求结束后仍会触发的泄漏。
- **以为线性搜索也走 quorum，其实线性搜索走两波子集**：`aggregationSearch` 的前置条件里，线性搜索即便 grace 打开也会算出非零 `subsetCount`，此时 `quorum` 保持零——两套提前收工机制互斥。
- **以为 `errSearchQuorumReached` 是普通错误字符串，其实它是自定义 `quorumError` 类型**：通过 `context.WithCancelCause` 挂到 context 上，收尾用 `errors.Is(context.Cause(...), errSearchQuorumReached)` 判定。用类型而非裸字符串是为了避免与其他取消原因误判。

## 源码落点

阈值计算在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `searchQuorum`，取消原因定义在同文件的 `quorumError` 与 `errSearchQuorumReached`；全量广播的 context 分离、回调计数、定时器挂停与 Cause 判定都在 `executeSearchBroadcast`，调度入口在 `aggregationSearch`，收尾在 `finalizeAggregationResponse` 与 `searchRecallAtRisk`。配置旋钮在 `pkg/gateway/lb/handler/grpc/option.go` 的 `WithSearchQuorumGrace` 与 `defaultOptions`；字段声明在 `pkg/gateway/lb/handler/grpc/handler.go` 的 `searchQuorumGrace`；广播执行层在 `pkg/gateway/lb/service/gateway.go` 的 `BroadCast`、`broadCastWith` 与 `BroadCastKind`。

## 参考

- [Vald 官方文档：Search quorum grace 配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go context.WithCancelCause 文档](https://pkg.go.dev/context#WithCancelCause)

## 与主核 / AI 的关系

这一页讲的是"多数派响应即可收工"的工程化：比分布式系统的 quorum 读写更轻，它只用于缩短一次查询的等待，不需要跨节点一致性。对 AI 应用来说，多检索器 / 多模型投票天然会遇到慢节点拖尾；vald 的模式给出三条可迁移的经验：阈值按副本覆盖的数学下界推，而不是拍脑袋设百分比；取消只作用于"还在跑的调用"，不污染已收结果和超时语义；被主动取消的节点不能记成失败，否则监控会持续误报。对照到 agent 编排，这三项分别对应"投票门槛怎么算""取消的爆炸半径""取消与失败的语义分离"——少任何一条，提前终止都会以某种形式反噬结果正确性或可观测性。
