---
project: vald
feature: update-delete-then-insert
title: Update 的删后插入与副本补齐：同一时间戳删旧、加一插新、缺口补到其余 agent
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/update.go
    symbols: [Update, broadcastUpdate, topUpUpdateReplicas, UpdateTimestamp]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Update_Config, GetDisableBalancedUpdate, GetSkipStrictExistCheck]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [Update, UpdateWithTime, update, readyForUpdate]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [vqueue, getVector, newer]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCast, DoMulti, NextRotateOffset, BroadCastKind]
  - path: pkg/gateway/lb/handler/grpc/handler.go
    symbols: [partialBroadCastResult, warnPartialWrite]
---

# Update 的删后插入与副本补齐：同一时间戳删旧、加一插新、缺口补到其余 agent

## 先讲个场景

客户端要把 uuid X 的向量换成新版本。它调 `Update`，以为网关会"原地改一下"——事实远不是这样。vald 的 agent 侧索引是增量提交的：写请求先进内存队列，真正建图由后台慢慢消费。内存队列里同一个 uuid 可能同时躺着一条待删记录和一条待插记录，谁生效取决于时间戳，新者胜。如果网关简单地把新向量 `Insert` 一遍，旧向量还留在索引里，搜索就可能返回两份 X；如果只 `Remove` 再 `Insert` 却用同一个时间戳，删除和插入在队列里平分秋色，谁先消费完靠运气。

网关这边的做法是编排一次**删后插入**：按同一个时间戳 `t` 广播 `Remove` 删掉旧值，再把 `t + 1` 作为新向量的时间戳广播 `Insert`。这一纳秒的差值不是随手写的——agent 侧的 `vqueue` 用 `newer` 比较时间戳，插入时间戳必须严格大于删除时间戳才能在队列里压住删除，否则新向量会被当作"迟到的旧插入"丢掉。更微妙的是网关还要管副本数：三副本集群里若只有两个 agent 更新成功，第三个副本仍是旧向量，网关必须用一次 `DoMulti` 把新向量补插到没更新的那个 agent 上。这一页就把"取旧值比对、删旧、加一插新、补副本"四步推进讲透，并解释为什么 `t` 不能取 `math.MaxInt64`、为什么平衡模式和不平衡模式走两条完全不同的路。

## 一句话职责

`Update` 先在 `SkipStrictExistCheck` 未开时 `GetObject` 比对新旧向量、必要时先转正时间戳，然后构造 `Remove_Request{Config:{Timestamp: t}}` 广播删旧，成功后用 `t + 1` 构造 `Insert_Request` 调 `Insert` 插新；`DisableBalancedUpdate` 关闭时由 `broadcastUpdate` 统计 `updated + aeCount`，副本不足再 `topUpUpdateReplicas` 用 `DoMulti` 补插到未访问的 agent。

## 机制是什么

### 更新不是原地改，而是一次有时间序的重写

`agent` 侧的 `ngt.update` 把"更新"拆成三步：`readyForUpdate` 先校验 uuid 存在、向量合法且不是完全相同的向量，`delete(uuid, t, true)` 在时间戳 `t` 入删除队列，然后 `t++`，`insert(uuid, vec, t, false)` 在 `t + 1` 入插入队列。两条记录都进 `vqueue`，`vqueue` 的 `getVector` 在同时看到插入与删除时用 `newer(its, dts)` 判定：`its > dts` 才算存活。这正是网关"删旧用 `t`、插新用 `t + 1`"的根源——不是网关随意选了加一，而是 agent 侧的胜负判定要求插入时间戳严格更新。

### 为什么 `t` 不能是 `math.MaxInt64`

`update.go` 在入口和 agent 侧 `ngt.update` 各挡了一道：`req.GetConfig().GetTimestamp()` 若等于 `math.MaxInt64` 直接返回 `ErrInvalidTimestamp`。原因就藏在 `t++` 里——最大整数加一会回绕成负数，插入时间戳反而比删除时间戳更旧，队列会把新向量丢掉，而调用方却收到"成功"。与其留下一个静默错误，不如在删除还没发生时就把这种输入挡在门外。这是"顺序操作里边界值必须前置校验"的典型例子：一旦先删后插已经开始，就没有回头路了。

<figure class="wiki-viz" data-viz="vald-update-step-machine" data-kind="step-machine" data-title="取旧值、删旧、加一插新、补副本四步推进"></figure>

### 它不解决什么

- **不保证旧副本一定删干净**。删旧广播里单个 agent 失败不会中断更新——`t + 1` 的插入会压住删除队列里的旧值，残留的旧 oid 留给后台的索引纠偏作业清理。只有连接找不到或请求上下文结束才是致命错误。
- **不在 `DisableBalancedUpdate` 关闭时做补丁**。关闭平衡更新后走 `broadcastUpdate` 的路径虽然也会统计副本缺口并 `DoMulti` 补插，但语义与平衡模式不同：平衡模式把"同一向量已存在"当作新写入的证据，关闭模式则经过 `broadcastRemove` 再 `Insert` 的完整删插流程。两条路不能在代码里混为一谈。
- **不把 `AlreadyExists` 当失败**。平衡模式里 `aeCount` 单独记数，表示 agent 上已经有这份向量；若 `updated == 0 && aeCount > 0`，网关返回 `ErrSameVectorAlreadyExists`——这是"向量没变"的信号，不是写入失败。
- **不替调用方决定时间戳**。客户端给了非零时间戳就用它，否则取 `time.Now().UnixNano()`；向量自带的时间戳优先于配置时间戳，这是 agent 侧 `readyForUpdate` 的规则。

### 上下游是谁

- **上游**：gRPC handler 的 `Update`、`MultiUpdate`、`UpdateTimestamp`、`StreamUpdate`。
- **下游**：`broadcastUpdate` 用 `BroadCast(WRITE)` 把 `vc.Update` 打到全部 agent；补副本用 `DoMulti` 打 `vc.Insert`；平衡模式的删插路径用 `broadcastRemove` 和 `Insert`。
- **邻居**：`GetObject` 取旧向量比对，`validateVectorValue` 检查 NaN/Inf，`errGRPCClientConnNotFoundStar` 判连接全丢，`partialBroadCastResult` / `warnPartialWrite` 统一记部分写指标。

## 数据结构长什么样

### 时间戳贯穿三份请求体

`Update_Request` 带 `Vector{Id, Vector, Timestamp}` 与 `Update_Config{Timestamp, SkipStrictExistCheck, DisableBalancedUpdate, Filters}`。`Remove_Request` 带 `Object_ID{Id}` 与 `Remove_Config{Timestamp: t, SkipStrictExistCheck: true}`——跳严格存在检查是因为网关已在入口做过比对。`Insert_Request` 带新向量与 `Insert_Config{Timestamp: t+1, SkipStrictExistCheck: true, Filters}`。三份请求共享同一个 uuid，唯独时间戳从 `t` 抬到 `t + 1`，这条数值链就是"删旧插新"的形式化表达。

### `broadcastUpdate` 的五个返回值

`broadcastUpdate` 在一次广播里维护五个返回值：`locs` 汇总成功地址，`ls` 放地址名字，`visited` 记哪些 target 已经成功处理，`updated` 是真正改写的 agent 数，`aeCount` 是"向量已存在"的 agent 数。它用一把 `sync.Mutex` 保护这些共享状态，用 `atomic.Bool hasErr` 标记是否出现过需要记入 `ferr` 的错误。回调里 `AlreadyExists`、`Canceled`、`DeadlineExceeded`、`InvalidArgument`、`NotFound`、`OK`、`Unimplemented` 都不进 `ferr`——前两类分别计入 `aeCount` 与"忽略"，其余认为无需上报。其余状态码才写进 `ferr[target]`，留待 `partialBroadCastResult` 定型。

### 补副本请求为什么不复用原请求

`topUpUpdateReplicas` 用 `DoMulti(ctx, shortage, ...)` 只补 `s.replica - (updated + aeCount)` 个 agent。它自己造一份 `Insert_Request`：向量的 `Timestamp` 设为 `its`（配置时间戳非零时 `its++`），`Config.SkipStrictExistCheck = true`，Filters 沿用原请求。`visited` 映射在这里起关键作用——已成功更新的 agent 会被跳过，避免同一 uuid 被补插两次。补插成功后把返回的地址追加进 `locs` 与 `ls`，于是最终位置清单包含"更新的 + 补齐的"全部副本。

### `broadcastUpdate` 的错误分流细节

回调里对错误的分类比表面看起来细。`status.FromError` 解析成功后，只有不在 `AlreadyExists`、`Canceled`、`DeadlineExceeded`、`InvalidArgument`、`NotFound`、`OK`、`Unimplemented` 这份白名单里的状态码才会写进 `ferr` 并把 `hasErr` 置真，同时把错误返回给广播层。白名单内的错误大多被吞掉：已存在计入 `aeCount` 并记地址，取消/超时/参数问题/找不到都被视为"这次没写但不算失败"。若 `hasErr` 已经为真，后续任何错误分支在返回前都会顺手把该 target 从 `ferr` 里删掉——这个"后来成功覆盖早先失败"的动作保证了同一地址只记最后一次结果，与 `Insert` 里 `errByTarget` 的语义一致。一把 `mu` 包住所有共享状态变更，`atomic.Bool` 让"是否曾出错"能在锁外快速读。

### 命令式的配置语义

`Update_Config` 的 `SkipStrictExistCheck` 与 `DisableBalancedUpdate` 是生成代码里带 `Get` 前缀的读取方法，分别由 `GetSkipStrictExistCheck()` 与 `GetDisableBalancedUpdate()` 访问。前者决定网关要不要先 `GetObject` 比对，后者决定走 `broadcastUpdate` 还是显式删插。两个开关都在 update.go 的入口被读取，是理解两条分叉的钥匙——它们不是运行时推断出来的，而是客户端显式给的。

<figure class="wiki-viz" data-viz="vald-update-balance-flow" data-kind="flow-chart" data-title="balanced 与 disableBalancedUpdate 两条分叉"></figure>

### agent 侧的队列状态

`vqueue` 有插入队列 `il` 与删除队列 `dl` 两个 `sync.Map`。`getVector` 先查插入队列，再查删除队列：只有插入记录时返回向量与插入时间戳；只有删除记录时返回"不存在"与删除时间戳；两者都有时用 `newer(its, dts)` 判定——插入时间更新才认为对象存在。`newer` 就是 `ts1 > ts2`，没有相等时"插入胜出"的宽容规则。网关的 `t + 1` 正是为了让 `newer` 明确成立：同一纳秒的删插会判成"删除更新"，插入被丢弃。

## 怎么实现的

### 第一步：入口三道校验

`Update` 先验 uuid 非空、向量维度不小于 `algorithm.MinimumVectorDimensionSize`、向量值不含 NaN/Inf，最后挡住 `math.MaxInt64` 时间戳。任何一道不过都返回 `InvalidArgument`，不会动索引。这些校验与 `Insert` 对称，时间值的边界检查是 `Update` 独有的——因为只有它会做 `t + 1`。

### 第二步：判平衡模式分叉

`req.GetConfig().GetDisableBalancedUpdate()` 为 true 走 `broadcastUpdate` 路径，否则走平衡模式的"先比对再删插"。两条路都在同一个 `Update` 函数里，但语义完全不同：前者把 agent 的 `Update` 当作原子写，后者在网关侧显式编排 `Remove` + `Insert`。理解这两条分支是读懂这一页的前提。

### 第三步：`DisableBalancedUpdate = true` 的原子写路径

`broadcastUpdate` 调 `BroadCast(WRITE)` 把 `vc.Update` 打到全部 agent。回调里：成功就增加 `updated`、记 `visited[target]`、把地址写进 `locs`/`ls`；`AlreadyExists` 则增加 `aeCount`、同样记地址；其他可容忍错误直接忽略；不可容忍错误写进 `ferr`。广播收尾经 `partialBroadCastResult` 定型：连接全丢或上下文结束保持致命；否则若一个 agent 都没成功就返回错误，有成功则把失败记成部分写并放行。

### 第四步：原子写路径的副本补齐

广播后若 `updated + aeCount < replica` 且 agent 数大于这个数（或为零），进入补副本分支。配置时间戳非零时 `its = ts + 1`，为零则保留零让每个 agent 用自己的时钟；补插请求的向量时间戳与配置时间戳都填 `its`，这样 agent 侧偏好向量时间戳时也能拿到正确的值。`topUpUpdateReplicas` 用 `DoMulti` 只打差额个 agent，跳过 `visited` 中的地址。若 `updated == 0 && aeCount > 0`，说明没有任何新写入、只是向量已存在，返回 `AlreadyExists`。

### 第五步：平衡模式的取旧值比对

`DisableBalancedUpdate` 为假且未开 `SkipStrictExistCheck` 时，`Update` 先 `GetObject` 取旧向量，用 `conv.F32stos` 转成字符串比对。相同向量时：旧时间戳小于新时间戳就调 `UpdateTimestamp` 只抬时间戳；否则返回 `ErrSameVectorAlreadyExists`。这一步把"重复提交同一份向量"变成幂等操作，避免白白重建图。开了 `SkipStrictExistCheck` 就跳过比对，直接进删插。

### 第六步：平衡模式的删旧

`now` 取配置时间戳（非零）或 `time.Now().UnixNano()`，构造 `Remove_Request{Timestamp: now, SkipStrictExistCheck: true}`，调 `broadcastRemove` 打 `WRITE` 广播。若某 agent 没有该对象，返回 `NotFound` 被容忍；若删旧失败但至少有一个 agent 删成功，只记 Warn 并把错误清零——插入时间戳 `now + 1` 会压住删除时间戳，索引纠偏作业稍后清理残留。只有 `errGRPCClientConnNotFoundStar` 仍保持致命，因为没有连接意味着后面的插入也无处可去。

### 第七步：平衡模式的加一插新

`now++` 之后构造 `Insert_Request`：向量的 `Timestamp` 填 `now`，配置的 `Timestamp` 也填 `now`，`SkipStrictExistCheck = true`，Filters 沿用原请求。源码特别说明不能让客户端向量自带的旧时间戳到达 agent——agent 偏好向量时间戳，若它比刚入队的删除时间戳更旧，插入会被 `vqueue` 丢弃，而网关却以为更新成功。把 `now + 1` 同时写进向量和配置，是这一步的关键。然后调 `Insert(ctx, ireq)`，由 `Insert` 自己的 `DoMulti` 处理副本覆盖与部分写汇总。

### 第八步：`UpdateTimestamp` 的同类处理

`UpdateTimestamp` 不换向量，只抬时间戳，但结构对称：它调 `broadcastUpdate` 用 `vc.UpdateTimestamp` 打全部 agent，副本不足时用 `GetObject` 取回旧向量，造一份 `Timestamp = ts` 的 `Insert_Request` 走 `topUpUpdateReplicas`。因为不换向量，补副本时不存在"删后加一"的问题——目标时间戳就是客户端给的 `ts`。这解释了为什么补副本逻辑能被 `Update` 与 `UpdateTimestamp` 共用：它补的是"带指定时间戳的向量"，不关心这次更新是否换过向量。

<figure class="wiki-viz" data-viz="vald-update-agent-state" data-kind="state-diff" data-title="更新前后同一 uuid 在 agent 侧的时间戳与 oid 变化"></figure>

## 一次操作里数据怎么变

一次五 agent、三副本的 `Update`，uuid X 旧向量 v1 时间戳 `t = 1000`，新向量 v2：

1. **入口**：`Update_Request{Vector: {Id: X, Vector: v2}, Config: {Timestamp: 1000, DisableBalancedUpdate: false}}`。三道校验通过，`1000 != math.MaxInt64`。
2. **取旧值**：`GetObject(X)` 用 `broadcastFirst` 拿回 `{Id: X, Vector: v1, Timestamp: 1000}`。`conv.F32stos(v1) != conv.F32stos(v2)`，不是重复提交，继续。
3. **删旧**：`now = 1000`，构造 `Remove_Request{Timestamp: 1000, SkipStrictExistCheck: true}`，`broadcastRemove` 打到五个 agent。其中 a1、a2、a3 成功删掉 v1，a4 没有该对象（`NotFound` 被容忍），a5 熔断没执行回调——删旧只记一条 Warn，不中断流程。
4. **加一插新**：`now++` 变成 `1001`。构造 `Insert_Request{Vector: {Id: X, Vector: v2, Timestamp: 1001}, Config: {Timestamp: 1001, SkipStrictExistCheck: true}}`，调 `Insert`。`Insert` 自己的 `DoMulti` 打到三副本：a1、a2、a4 成功写入 v2，a5 仍熔断。此时 `vqueue` 里 X 的删除时间戳是 `1000`、插入时间戳是 `1001`，`newer(1001, 1000)` 为真，v2 生效。
5. **副本计数**：`Insert` 的 `len(locs)` 是三，达到 `replica = 3`，不触发额外补齐。a5 上的旧 v1 由索引纠偏作业按时间戳发现并清理——网关不在这里等它。
6. **返回**：客户端拿到 `Object_Location{Uuid: X, Ips: [a1,a2,a4], Name: "a1,a2,a4"}`，三个地址已排序。网关内部经历了"删旧三次成功、插新三次成功、一次容忍缺失、一次熔断跳过"，调用方只看见一次成功的更新。

若换走 `DisableBalancedUpdate = true` 路径，第 2–3 步省略：直接 `broadcastUpdate` 把 `vc.Update` 打到全部 agent，agent 侧 `ngt.update` 自己做 `delete(t)` + `insert(t+1)`；若只有两个 agent `updated`，第 5 步变成 `topUpUpdateReplicas` 用 `DoMulti` 补第三个，补插请求的 `Timestamp = 1001`。两条路径最终都让 `newer(1001, 1000)` 成立，差别只在"删插发生在 agent 内部还是由网关编排"。

### 部分失败时的状态演进

把第 3 步的 a5 熔断单独拎出来看：删旧广播时 a5 的回调根本没执行，所以它既没记进 `removed`，也没进 `failed` 映射——`partialBroadCastResult` 拿 `len(failed)` 记一条 Warn 就把错误清零，因为至少 a1/a2/a3 删成功了。插新时 `Insert` 的 `DoMulti` 同样跳过熔断的 a5，`errByTarget` 里没有它，但 `locs` 已满三副本（`a1,a2,a4`），不触发补齐。于是最终状态是"三副本持有 v2，a5 上的旧 v1 无人问津"——这份残留不会被本次 Update 清理，而是等索引纠偏作业按时间戳发现四个副本里有一个过时，再把它裁掉。这就是"可用性优先、一致性事后收敛"的具体形状：本次更新不因一个坏节点失败，代价是一个短暂的多余副本窗口。

### 时间戳数值链的完整追踪

整次操作里时间戳一共出现四次形态：入口配置里的 `1000`、删旧请求的 `1000`、插新请求向量与配置里的 `1001`、补副本请求里的 `1001`。这四个值不是四处独立写的，而是从同一个 `now` 派生：`now = config.Timestamp`（非零）或 `time.Now().UnixNano()`，`Remove` 用 `now`，`now++` 后 `Insert` 与补副本都用新值。把它们串起来看，"删旧"与"插新"的时间差恰好是一纳秒，既满足 `vqueue.newer` 的严格大于，又不会因为差距过大而让这段时间里到达的其他写入插队。一个数值、两处写入、一条裁决规则——这是这一页最应该记住的因果链。

## 关键取舍

**时间戳加一 vs 原地覆盖。** agent 的队列用时间戳裁决、不做原地改，所以更新必须表达成"删旧 + 更晚的插新"。这换来了乱序到达下的确定性——迟到的旧插入因时间戳更旧被丢弃；代价是网关要编排两次写入并处理删旧失败的窗口。

**容忍部分删旧失败 vs 严格原子。** 删旧广播里某个 agent 失败不会中断更新，因为 `t + 1` 的插入会压住删除，残留旧值由纠偏作业清理。这是可用性优先的选择：不让一个坏节点把整次更新卡死，代价是短时间内副本间不一致。

**平衡模式 vs 非平衡模式。** 平衡模式在网关侧显式做 `Remove` + `Insert`，语义可控但多两跳；`DisableBalancedUpdate` 让 agent 自己原子更新，网关只统计与补齐，少一跳但要处理 `AlreadyExists` 计数与"已访问"去重。两个开关并存，是为了让不同一致性要求的场景自己选。

**前置校验 vs 事后补救。** `math.MaxInt64` 时间戳与客户端向量自带旧时间戳都会在更新前被处理：前者直接拒绝，后者被 `t + 1` 覆盖。若放到事后，前者会静默丢数据，后者会让调用方误以为更新成功——这类"顺序操作的边界"必须在动手前堵住。

## 边界与常见误解

- **以为更新是原地改向量，其实是删旧 + 加一插新**：agent 侧 `vqueue` 用 `newer` 比较时间戳，插入必须严格晚于删除才能生效。
- **以为删插用同一时间戳就行，其实同一纳秒判成"删除更新"**：`newer(its, dts)` 是严格大于，相等时插入被丢弃；`t + 1` 不是随意加的。
- **以为 `math.MaxInt64` 时间戳也能更新，其实被两处挡下**：网关入口与 agent 的 `ngt.update` 都返回 `ErrInvalidTimestamp`，因为 `t++` 会回绕成负数。
- **以为删旧失败会让更新失败，其实只有连接全丢或上下文结束才致命**：单个 agent 失败只记 Warn，新插入会压住旧删除，残留由纠偏清理。
- **以为 `DisableBalancedUpdate` 只是关掉补副本，其实它换了整条路径**：关闭时走 `broadcastUpdate` 的原子写与 `topUpUpdateReplicas`，开启时走 `broadcastRemove` + `Insert` 的显式删插。
- **以为 `AlreadyExists` 意味着失败，其实它计入 `aeCount`**：`updated == 0 && aeCount > 0` 表示向量本来就一样，返回 `AlreadyExists` 而不是写入错误。
- **以为补副本会重打已更新的 agent，其实靠 `visited` 跳过**：`topUpUpdateReplicas` 用 `DoMulti` 只补差额个未访问地址，避免同一 uuid 被重复插入。
- **以为客户端向量自带时间戳会被保留，其实被 `t + 1` 覆盖**：agent 偏好向量时间戳，若它比删除时间戳旧，插入会被队列丢弃；网关显式把新时间戳写进向量与配置两处。
- **以为 `UpdateTimestamp` 会换向量，其实只抬时间戳**：它用 `broadcastUpdate` 与 `topUpUpdateReplicas` 补副本，补插时沿用旧向量、时间戳设成客户端给的 `ts`。

## 源码落点

网关编排在 `pkg/gateway/lb/handler/grpc/update.go` 的 `Update`、`broadcastUpdate`、`topUpUpdateReplicas`、`UpdateTimestamp`，时间边界与跳过开关分别对应 `math.MaxInt64` 与 `DisableBalancedUpdate`、`SkipStrictExistCheck`。agent 侧在 `pkg/agent/core/ngt/service/ngt.go` 的 `Update`、`UpdateWithTime`、`update`、`readyForUpdate`，队列判定在 `pkg/agent/internal/vqueue/queue.go` 的 `vqueue`、`getVector`、`newer`。广播原语在 `pkg/gateway/lb/service/gateway.go` 的 `BroadCast`、`DoMulti`、`NextRotateOffset`、`BroadCastKind`；部分写汇总在 `pkg/gateway/lb/handler/grpc/handler.go` 的 `partialBroadCastResult`、`warnPartialWrite`。

## 参考

- [Vald 官方文档：Update API](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go math 包：MaxInt64 与整数回绕](https://pkg.go.dev/math#MaxInt)

## 与主核 / AI 的关系

这一页讲的是"没有原地更新能力时，如何用时间序重写表达更新"。对主核而言，同构问题是"LSM 或 MVCC 体系里更新必须以新版本追加、旧版本异步回收"——答案是给新版本一个严格更晚的时间戳，让裁决规则天然选出新值，并把旧值清理交给后台。对 AI 工程，向量索引一旦建成就很难原地改单条，vald 的方案提示我们：更新 API 的设计要承认底层是"删旧 + 插新"，用单调递增的版本号保证顺序，用副本补齐与事后纠偏而不是写时共识来收尾。可迁移的三条经验是：用严格递增的时间戳而非相等值表达先后、把边界值（如最大整数）在操作开始前拒绝、让部分失败可恢复而不是让单个坏节点卡死整次更新。前提是业务能接受短暂的不一致窗口；若要求读己之写，还需在这套机制外加版本读取或写入后的确认读。
