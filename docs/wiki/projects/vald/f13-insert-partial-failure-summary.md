---
project: vald
feature: insert-partial-failure-summary
title: 网关写路径的部分失败汇总：成功与已存在分开记账，按目标集决定返回码
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/insert.go
    symbols: [Insert, insertState, freq, DoMulti, errByTarget, locs]
  - path: pkg/gateway/lb/handler/grpc/handler.go
    symbols: [warnPartialWrite, partialBroadCastResult, errGRPCClientConnNotFoundStar]
  - path: pkg/gateway/lb/handler/grpc/object.go
    symbols: [existsCheck, existsWithID, broadcastFirst]
  - path: pkg/gateway/lb/handler/grpc/validate.go
    symbols: [handleExistsCheckError]
  - path: internal/errors/errors.go
    symbols: [JoinMap]
  - path: internal/errors/corrector.go
    symbols: [ErrNoAvailableAgentToInsert]
---

# 网关写路径的部分失败汇总：成功与已存在分开记账，按目标集决定返回码

## 先讲个场景

客户端往三副本集群发一次 `Insert`，网关把请求打给三个 agent。现实往往不是"三个都成功"这么整齐：a1 写入成功，a2 报告"这个 uuid 已经有了"，a3 因为熔断连回调都没跑。网关该给客户端返回什么？如果按"有一个失败就整体失败"处理，a1 其实已经写进去了，调用方重试会撞上 `AlreadyExists`；如果只看"有没有成功"，a3 的缺失又会被静默吞掉，副本数悄悄从三掉到二。

vald 的做法是把三类目标分开统计：真正写入成功的地址、回 `AlreadyExists` 但已经有该向量的地址、以及其他错误。前两类都算"这个 uuid 在这里有落点"，统一进 `locs`；第三类按 target 记进 `errByTarget`，最后用 `errors.JoinMap` 合成一个错误。返回码不是看"有没有任意一个错误"，而是按目标集算：一个落点都没有且没有错误时报 `Unavailable`，连不上任何 agent 时报 `Internal`，有落点但副本不足或有失败时**仍返回成功并记一条部分写指标**。这一页就把这套"分开记账、按目标集定型"的逻辑讲清楚，并解释为什么转发请求必须另造一份、绝不改调用方对象。

## 一句话职责

`Insert` 先用 `existsCheck` 挡住重复写入，再造一份跳过严格存在检查并带时间戳的转发请求 `freq`，用 `DoMulti` 打到 `replica` 个 agent：成功与 `AlreadyExists` 都记进 `locs`，其余错误按 target 写进 `errByTarget`；收尾用 `errors.JoinMap` 汇总错误，按"连接全丢 / 零落点 / 部分成功"三种目标集状态决定返回 `Internal`、`Unavailable` 还是带部分写告警的成功。

## 机制是什么

### 它解决什么

**第一，把"部分成功"变成一等公民。** 三副本下允许一部分 agent 写失败，只要还有落点，请求就算成功——可用性优先。但失败不能悄悄消失：`warnPartialWrite` 会记一条 `RecordWritePartialSuccess` 和每个失败码的 `RecordWriteAgentFailure`，并在日志里写清"applied to N agent(s), failed on M agent(s)"。成功与可观测性两头都不丢。

**第二，把 `AlreadyExists` 折算成已有落点。** agent 回 `AlreadyExists` 时，网关从 target 里拆出 host、写进 `locs`，同时把该 target 从 `errByTarget` 删掉。这一步很关键：已经持有该向量的 agent 和刚写入的 agent 在"这个 uuid 有几处落点"这个问题上是等价的，都算副本覆盖。注意这与直觉不同——选题规划里曾写"全已存在才返回 AlreadyExists"，但源码里 `Insert` 不会因此报错，而是把它当成一次成功的定位返回。这是回源码核出来的事实修正，写页时以源码为准。

**第三，绝不改写调用方的请求。** `freq := req` 起步，但若配置为 nil、未开 `SkipStrictExistCheck` 或时间戳为零，就另造一份 `payload.Insert_Request`：Vector 沿用原对象，Config 里 `SkipStrictExistCheck = true`、`Filters` 沿用、`Timestamp` 取原值（为零则 `time.Now().UnixNano()`）。源码注释写得很明白：别的 goroutine 正在读调用方的请求（`MultiInsert` 在一次批量里并发跑多个 `Insert`），原地改配置会制造数据竞争。

<figure class="wiki-viz" data-viz="vald-insert-result-matrix" data-kind="matrix-grid" data-title="成功、已存在、其他错误三类目标与返回码的对应矩阵"></figure>

### 它不解决什么

- **不保证写满 `replica` 个副本**。`DoMulti` 只要求打到 `replica` 个 agent，熔断打开的会被静默跳过、根本不执行回调；副本不足时只记部分写告警，不重试补齐——补副本是 `Update` 与纠偏作业的事。
- **不把 `AlreadyExists` 当错误上报**。`errByTarget` 里会先删掉这个 target，因此它既不进错误汇总，也不触发失败指标。
- **不替调用方决定重试**。部分写只在 metrics 与日志里留下痕迹，返回的是成功；是否补写由调用方或上层策略决定。
- **不在 `SkipStrictExistCheck` 打开时做存在性检查**。开关由调用方给，打开后直接跳过 `existsCheck`，重复写入由 agent 侧用 `AlreadyExists` 回答。

### 上下游是谁

- **上游**：`Insert`、`MultiInsert`、`StreamInsert` 与网关内部 `Update` 的插新阶段——后者复用 `Insert` 来享受同一套部分失败汇总。
- **下游**：`gateway.DoMulti` 负责多播与轮转，`vc.Insert` 打 agent；`handleExistsCheckError` 把预检查的连接丢失、取消、超时包成 gRPC 状态。
- **邻居**：`warnPartialWrite` 与 `partialBroadCastResult` 是写路径的统一汇总点，前者记指标与日志，后者给 `broadcastUpdate` / `broadcastRemove` 用。

## 数据结构长什么样

### `insertState`：一个请求内的账本

`Insert` 在函数体里定义局部类型 `insertState`，四个字段：`ce *payload.Object_Location` 是最终返回的位置，`errByTarget map[string]error` 是按目标记的失败，`locs []string` 是落点名字列表，`mu sync.Mutex` 保护并发写。这个状态只在本次 `Insert` 调用里存在，不跨请求共享——和 `broadcastFirst` 的局部状态一样轻，不需要池化。每个 `DoMulti` 回调在拿到结果后都先进 `mu` 临界区，做"删失败 + 加落点"两步，出锁就返回。

### 转发请求 `freq` 的构造条件

`freq := req` 是默认值。若配置 `cfg == nil`、或 `!cfg.GetSkipStrictExistCheck()`、或 `cfg.GetTimestamp() == 0`，就另造一份：Vector 用 `req.GetVector()`（只读共享没问题），Config 新建 `Insert_Config`，三个字段分别填 true、`cfg.GetFilters()`、`ts`。`ts` 来自 `cfg.GetTimestamp()`，零值时取当前纳秒。这个分支保证：无论调用方给的请求长什么样，发到 agent 的都是"跳过存在检查 + 带时间戳"的形态——存在检查已在网关做，时间戳必须明确，避免 agent 用零值自行解释。

### 错误的三种归宿

回调里的错误分三条路。`context.Canceled` 与 `context.DeadlineExceeded` 先被 `errors.Is` 认出，包成带码状态、记 span、`errByTarget[target] = err`，并把错误返回给 `DoMulti`——注释点明：取消或超时的 agent 什么都没存，必须返回错误让它不算副本。`status.ParseError` 解析后，若状态码不是 `AlreadyExists` 就记进 `errByTarget` 并返回。解析成功且是 `AlreadyExists` 时走落点分支：拆 host、从 `errByTarget` 删除、追加到 `ce.Ips` 与 `locs`，返回 nil。成功路径同样先删 `errByTarget` 再追加落点——**"后来成功覆盖早先失败"**是这里不变的语义，因为客户端退避和 `DoMulti` 第二波会对同一 target 再调一次回调。

<figure class="wiki-viz" data-viz="vald-insert-state-collection" data-kind="collection-state" data-title="insertState 里 locs 与 errByTarget 此刻装了什么"></figure>

### `JoinMap` 与四道收尾判定

`errs := errors.JoinMap(ins.errByTarget)` 把失败映射合成一个错误（按 target 排序，确定性输出）。随后四道判定依次生效：其一，`DoMulti` 返回的错误是 `errGRPCClientConnNotFoundStar`（一个连接都找不到）时包成 `Internal` 直接返回；其二，`err != nil` 时把 `errs` 与 `err` 用 `errors.Join` 合并返回；其三，`len(ins.locs) == 0` 时若有 `errs` 就返回它，否则用 `ErrNoAvailableAgentToInsert` 包成 `Unavailable`——熔断跳过 agent 时 `DoMulti` 不报错，这一道专门兜住"没人存却也没人报错"的空洞；其四，有落点但 `errs != nil` 或落点数小于 `replica` 且小于 agent 总数时调 `warnPartialWrite`。最后给 `locs` 排序、用逗号拼进 `ce.Name` 返回。

### 与 `partialBroadCastResult` 的分工

`partialBroadCastResult` 是 `warnPartialWrite` 的上游封装，给 `broadcastUpdate`、`broadcastRemove` 这类写广播用：它先判连接全丢与上下文结束是否致命，再按 `succeeded == 0` 决定返回 `ferrs` 还是调 `warnPartialWrite`。`Insert` 没直接复用它，而是自己写了四道判定——原因是 `Insert` 的 `DoMulti` 路径还要区分"熔断静默跳过导致的零落点"，这与 `BroadCast` 回调返回错误造成的零成功不是一回事。两者最终都汇到同一个 `warnPartialWrite`，因此指标口径一致：部分成功一条、`failed` 映射里每个 target 一条按码的失败指标。读懂这层分工，才能明白为什么写路径有两个定型入口却只有一套汇总输出。

## 怎么实现的

### 第一步：入口校验与可选存在性检查

`Insert` 先验 uuid 非空、向量维度不小于 `algorithm.MinimumVectorDimensionSize`。若 `SkipStrictExistCheck` 未开，调 `existsCheck(ctx, uuid)`——它经 `existsWithID` 用 `broadcastFirst` 首个命中即取消地查一遍。`existsCheck` 返回错误时由 `handleExistsCheckError` 分流：连接找不到包成 `Internal`，取消包成 `Canceled`，超时包成 `DeadlineExceeded`，其余返回 nil 表示"检查失败但不挡路"。查到已存在则直接返回 `AlreadyExists`，连 `DoMulti` 都不进。

### 第二步：建账本、造转发请求

定义 `insertState` 局部变量并初始化 `ce`、`locs`，`errByTarget` 留到第一次出错时再建——绝大多数请求没有失败，省一次 map 分配。`freq` 按上一节规则决定是否另造。这里没有任何锁跨调用，`mu` 随账本一起生命周期结束。

### 第三步：`DoMulti` 多播与回调

`DoMulti(ctx, s.replica, cb)` 只要求打到 `replica` 个 agent，起点由 `NextRotateOffset` 轮转。回调先开 trace span，再 `vc.Insert(ctx, freq, copts...)`。任何结果都在 `mu` 里更新账本，然后返回——返回给 `DoMulti` 的错误决定是否计入副本数，这与记进 `errByTarget` 的错误不完全是一回事：取消/超时必须返回错误，而 `AlreadyExists` 返回 nil。

### 第四步：取消与超时为什么必须返回错误

源码注释点明这两类错误不进 `errByTarget` 就返回，是因为 agent 没存任何东西；若返回 nil，`DoMulti` 会把它当成一份成功副本，副本数虚高，网关误以为写满。返回错误让 `DoMulti` 继续找别的 agent，同时记进 map 让收尾能汇总。这是"写路径错误分类"里最容易漏掉的一处：错误既要上报，又要影响副本计数，两者靠同一个 return 完成。

### 第五步：其他错误的解析与记账

`status.ParseError` 把任意错误翻成带码状态并附 `RequestInfo`、`ResourceInfo`；解析出的状态码不是 `AlreadyExists` 就记进 `errByTarget` 并返回错误。注意这里 `ParseError` 的兜底码是 `codes.Internal`——无法识别的后端错误按内部错误处理。可重试与否不在这一层判断，由调用方或 `DoMulti` 的行为决定。

### 第六步：已存在与成功都进落点

`AlreadyExists` 分支用 `net.SplitHostPort(target)` 拆出 host（失败就退回整个 target），从 `errByTarget` 删掉该 target，把 host 追加到 `ce.Ips` 与 `locs`。成功分支同样先删 target，再把 `loc.GetIps()` 追加到 `ce.Ips`、`loc.GetName()` 追加到 `locs`。两条分支的区别只在地址来源：已存在时只有 target 的 host，成功时是 agent 返回的完整位置信息。对调用方而言两者都是"这里有这份向量"。

### 第七步：汇总定型

`errors.JoinMap` 之后按四道判定依次执行，见上一节。特别地，`Unavailable` 不是"有 agent 报错"，而是"没有任何落点且没有报错"——熔断跳过时不触发回调，也就没有错误可汇总，只有这道判定能发现空洞。`warnPartialWrite` 在有落点且（有错误或副本不足）时调用，记一条 `RecordWritePartialSuccess`、每个失败码一条 `RecordWriteAgentFailure`，并写一条 Warn 日志。

### 第八步：返回位置清单

`locs` 排序后拼成逗号串写进 `ce.Name`，`ce.Ips` 保持各回调追加的顺序。客户端拿到的位置清单包含成功与已存在两类，不包含失败或熔断跳过的 agent。这份清单既是"写到了哪里"的答案，也是后续 `Update` 副本补齐判断 `visited` 的素材来源。

<figure class="wiki-viz" data-viz="vald-insert-freq-flow" data-kind="flow-chart" data-title="跳过严格存在性检查后的转发请求构造分叉"></figure>

## 一次操作里数据怎么变

一次 `Insert`，uuid 为 X，五 agent、三副本，a1/a2/a4 收到请求：

1. **入口**：`Insert_Request{Vector:{Id:X, Vector:v}, Config:{Timestamp:0}}`。uuid 与维度校验通过，`SkipStrictExistCheck` 为 false，先走 `existsCheck`；`broadcastFirst` 全集群没找到 X，允许写入。
2. **造请求**：`cfg.GetTimestamp() == 0`，另造 `freq`：Vector 沿用原对象，Config 为 `{SkipStrictExistCheck:true, Filters:nil, Timestamp:<now>}`。原请求对象一个字节都没改，`MultiInsert` 的兄弟 goroutine 仍可以安全读它。
3. **多播**：`DoMulti(ctx, 3, cb)` 用轮转起点选中 a1、a2、a4。a1 写入成功，回 `Object_Location{Ips:[10.0.0.1], Name:"a1"}`；a2 回 `AlreadyExists`（X 已经在它的未提交队列里）；a4 熔断打开，回调根本没执行。
4. **回调记账**：a1 把 target 从 `errByTarget`（此时是 nil）跳过，追加 `locs=["a1"]`、`ce.Ips=["10.0.0.1"]`，返回 nil；a2 拆出 host `10.0.0.2`，追加 `locs=["a1","a2"]`、`ce.Ips` 加一项，返回 nil；a4 没有回调，`DoMulti` 的 `visit` 把它算进未达目标。
5. **汇总**：`DoMulti` 返回 nil（已打到两个，少于 replica 但没出错），`errs = JoinMap(nil) = nil`。`len(locs)=2 > 0`，不报 `Unavailable`。因为 `2 < replica=3` 且 `2 < agentCount=5`，调 `warnPartialWrite`：记一条部分成功指标、零条代理失败指标，日志写 "applied to 2 agent(s), failed on 0 agent(s)"。
6. **返回**：`locs` 排序成 `["a1","a2"]`，`ce.Name="a1,a2"`，返回成功。客户端知道 X 有两个落点；a4 的缺失只体现在指标里。

### 若三类结果都出现

把 a2 改成返回 `ResourceExhausted`：回调把 `errByTarget["a2"]` 设成解析后的错误并返回它；`DoMulti` 继续补打别的 agent，最终 `errs = JoinMap({"a2": err})` 非空。`len(locs)` 仍是 2（a1 成功、另一个补打 agent 成功），于是走 `warnPartialWrite` 记一条 `RecordWriteAgentFailure(ResourceExhausted)`，仍返回成功。若所有 agent 都返回 `ResourceExhausted`、`locs` 为空，则 `errs` 非空，走第三道判定直接返回汇总错误——不是 `Unavailable`，因为这次有明确错误可报。

### 若一个连接都找不到

`DoMulti` 返回 `errGRPCClientConnNotFoundStar` 时，第一道判定就把它包成 `Internal` 返回，不再看 `locs` 与 `errs`。这是最高优先级的失败：连不上任何 agent 属于基础设施故障，不能伪装成"部分写"或"没找到"。同理，入口 `existsCheck` 遇到连接找不到也经 `handleExistsCheckError` 转成 `Internal`，两处对同一类错误的定性一致。

### 位置清单的下游用途

`ce.Name` 与 `ce.Ips` 不只是给调用方看的回执。`Update` 在平衡模式的删插路径里会消费 `(updated + aeCount)` 与 `visited`，而 `Insert` 返回的位置清单正是"哪些 agent 已经持有这个 uuid"的事实来源；副本补齐时要跳过的位置，就应该来自这份清单。把这层串起来看，`Insert` 的汇总不只是"本次写成功了吗"，还是后续一致性动作的账本——它把"成功 + 已存在 + 失败"三类结果压成一份可消费的位置视图，供副本维护与纠偏使用。

## 关键取舍

**可用性优先 vs 副本完整。** 有落点就返回成功，副本不足只记指标——这让写入在部分 agent 故障时仍可用。代价是客户端拿到成功但副本数可能不足，若紧接着有 agent 宕机，数据可能丢失。vald 把补偿交给索引纠偏作业而不是写时共识。

**已存在折算为落点 vs 报错。** 把 `AlreadyExists` 当成"这里已经有数据"并把 host 写进位置，让重试幂等：调用方重复提交不会收到错误，还能拿到完整位置。代价是"这次到底写没写"在返回值里看不出来——只有 metrics 能区分 `updated` 与 `aeCount`。

**按 target 记最后结果 vs 累计所有错误。** `errByTarget` 是映射不是切片，同一 target 的后来成功会删掉早先失败。这让客户端退避重试与 `DoMulti` 第二波的结果收敛到最终状态，而不是被历史失败污染。代价是中途失败只在日志/span 里留下痕迹，不进最终汇总。

**另造请求 vs 原地改配置。** 构造 `freq` 多一次小对象分配，换来并发安全——`MultiInsert` 的兄弟 goroutine 正在读原请求，原地改 `SkipStrictExistCheck` 或 `Timestamp` 就是数据竞争。这是"共享输入只读"纪律的具体体现。

## 边界与常见误解

- **以为全已存在会返回 `AlreadyExists`，其实网关把已存在折算成落点并返回成功**：源码在 `AlreadyExists` 分支里把 host 追加进 `locs`、从 `errByTarget` 删除，没有把它当错误抛出。这是选题规划与实仓不一致之处，以源码为准。
- **以为任何错误都会让请求失败，其实只有零落点或连接全丢才失败**：有落点时错误只进 `warnPartialWrite` 的指标与日志，返回仍是成功。
- **以为熔断跳过的 agent 会报错，其实 `DoMulti` 根本不执行回调**：没有错误可汇总，只有 `len(locs)==0` 这道判定能发现"一个都没写"的空洞并报 `Unavailable`。
- **以为取消/超时只是记日志，其实必须返回错误给 `DoMulti`**：agent 没存任何东西，返回 nil 会被算成一份成功副本，导致副本数虚高。
- **以为 `errByTarget` 累计所有失败，其实同一 target 只留最后一次结果**：后来成功会 `delete(errByTarget, target)`，这由退避重试与第二波调用同一 target 的现实决定。
- **以为转发请求就是原请求，其实配置条件不满足时另造一份**：Vector 共享只读，Config 新建并强制 `SkipStrictExistCheck=true`、带明确时间戳，避免并发改写调用方对象。
- **以为 `Unavailable` 表示"有 agent 报错"，其实表示"没落点也没错误"**：有明确错误时返回的是 `errors.JoinMap` 的结果，不是 `Unavailable`。
- **以为 `warnPartialWrite` 只在有错误时调用，其实副本不足也调**：`len(locs) < replica && len(locs) < agentCount` 同样触发，熔断跳过没有错误的情况也在其中。
- **以为 `AlreadyExists` 的落点带 agent 返回的完整位置，其实只有 target 拆出的 host**：成功分支才用 `loc.GetIps()` 与 `loc.GetName()`。

## 源码落点

主逻辑在 `pkg/gateway/lb/handler/grpc/insert.go` 的 `Insert`，其中局部类型 `insertState`、`freq` 构造、`DoMulti` 回调三分支与 `errors.JoinMap` 收尾依次展开。存在性检查在 `pkg/gateway/lb/handler/grpc/object.go` 的 `existsCheck`，错误分流在 `pkg/gateway/lb/handler/grpc/validate.go` 的 `handleExistsCheckError`。统一汇总点在 `pkg/gateway/lb/handler/grpc/handler.go` 的 `warnPartialWrite`、`partialBroadCastResult` 与内部错误常量 `errGRPCClientConnNotFoundStar`；错误合并工具在 `internal/errors/errors.go` 的 `JoinMap`，"无可用 agent"错误在 `internal/errors/corrector.go` 的 `ErrNoAvailableAgentToInsert`。

## 参考

- [Vald 官方文档：Insert API](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

这一页讲的是"多目标写入的部分失败该怎样汇总成一个返回码"。对主核而言，同构问题是"分布式写在副本子集上成功时，如何既回报成功又不丢失败信息"——答案是按目标集定型（有落点则成功、零落点才失败、连接全丢单独定性），并把每个失败按目标记账、用指标与日志保留细节。对 AI 工程，向量写入天然是多副本的，vald 的方案提示我们：幂等要靠把"已存在"折算成位置而不是报错，重试要靠"同一目标只留最后结果"的映射而不是错误列表，而调用方对象的并发只读是改写转发请求的硬边界。可迁移的三条经验是：把错误分类与"是否算一份副本"绑定在同一个返回值上、用按目标的映射收敛重试结果、让部分成功成为一等返回状态并配可观测指标。前提是业务接受"成功但副本不足"的语义；若要求写后即满副本，需要在这套汇总之上加显式补齐或读己之写校验。
