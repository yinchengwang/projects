---
project: vald
feature: shortage-replica-correction
title: correctShortage 补齐缺失副本：按差额往缺它的 agent 搬运向量，时间戳单独设
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [correctShortage, correct, indexReplica, deferFailure, errReplicaCorrectionFailed]
  - path: pkg/index/job/correction/service/options.go
    symbols: [WithIndexReplica, ErrIndexReplicaOne, WithDiscoverer]
  - path: internal/net/grpc/client.go
    symbols: [Do, Client]
  - path: internal/net/grpc/context.go
    symbols: [WithGRPCMethod]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [IndexDetail, Uncommitted]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [InsertWithTime, UpdateWithTime, InsertVQueueBufferLen]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Insert_Request, Insert_Config, Object_Vector]
---

# correctShortage 补齐缺失副本：按差额往缺它的 agent 搬运向量，时间戳单独设

## 先讲个场景

运维把集群副本数从 2 调到 3，跑完一轮 correction job 后发现：老数据只躺在两台 agent 上，第三台空空如也。sidecar 备份和在线读的 quorum 都按 3 算，缺的那一份既拉低召回上限，又让"法定人数"永远差一票。correction 作业扫到这些 id 时，差额 `diff = indexReplica - (len(found)+1)` 为正，就会走到 `correctShortage`——它从发现的全部 agent 里挑出那些没有这个 id 的，把向量一份份补上去。这不是在线写路径的"打到 replica 个 agent 就收手"（那是 f09 的 DoMulti）：纠偏要补到配置副本数，不是补到法定人数。

补副本不是简单复制粘贴。源 agent 流式读出来的 `Object_Vector` 自带时间戳，但 `correctShortage` 构造的 `Insert_Request` 里向量直接搬运，时间戳放在单独的 `Insert_Config.Timestamp` 字段；遇到目标 agent 上已经有旧版本（返回 `AlreadyExists`）时，还要读回来比时间戳、必要时走 `Update` 并把时间戳减一，绕开 agent 侧 vqueue 的递增约定。补完还要经过 index-manager 下一轮建索引，向量才真正进图可被搜索——这一页就把"缺几个补几个、补完才记账"的判定与搬运时序拆开讲。

## 一句话职责

`correctShortage` 先拿 `GetAddrs` 的当前地址表，构造带 `Vector` 与 `Config.Timestamp` 的 `Insert_Request`，按 `diff>0 && daddr!=selfAddr && !found[daddr]` 逐个 `Do(Insert)`；`AlreadyExists` 时读回旧向量、更旧则 `Update(Timestamp-1)`，每条成功都把 `diff--` 并 `correctedReplicationCount.Add(1)`；差额仍为正且有插入错误才返回 `errReplicaCorrectionFailed`。

## 机制是什么

### 它解决什么

**第一，把"副本不足"转成精确的目标地址集。** shortage 不猜测目标，而是用 `discoverer.GetAddrs(ctx)` 拿当前所有 agent，再用参数里的 `found`（其余 agent 上有该 id 的时间戳映射）排除已有副本：条件是 `diff > 0 && daddr != selfAddr && !found[daddr]`。三个条件分别保证"还缺"、"不补源自己"、"不重复补已存在的副本"。地址表是即时快照——补充发生在纠偏运行的那一刻，中途新加入的 agent 要等下一轮。

**第二，把向量搬运与时间戳写入分开。** `Insert_Request` 的 `Vector` 字段直接放源 agent 流出的 `*payload.Object_Vector`（含 id、向量值、原时间戳），但 vald 的写入路径还会看 `Insert_Config.Timestamp`。源码在这里留了 TODO：`Config.Timestamp` 是遗留字段，待废弃后只靠向量自带的时间戳。当前版本两者都设，确保 agent 侧 vqueue 拿到正确的时间戳而不被"当前时间"覆盖。

**第三，让"补不上"与"集群就没那么多 agent"区分开。** 循环结束后只有 `diff > 0 && ierrs != nil` 才返回 `errReplicaCorrectionFailed`：如果 agent 总数本就少于 `indexReplica`（例如配置三副本但集群只剩两台），`diff` 会大于零但没有插入错误，函数返回 nil——这是"环境限制"不是"纠正失败"，不该让 Job 非零退出；只有真的发出 Insert 且失败了才上报。

### 它不解决什么

- **不删除多余副本**。那是 `correctOversupply` 的职责（f28）。
- **不重算向量内容**。它搬运的是源 agent 流出的原向量；向量本身是否"正确"不在纠偏范围内。
- **不等待副本建图生效**。Insert 只是把向量放进 agent 的 vqueue，`uncommitted` 计数增加；真正可被搜索要等 index-manager 下一轮 `CreateIndex` 把队列合并进图（f20/f21）。
- **不在源 agent 上写**。条件 `daddr != selfAddr` 把源排除；源已经有这个 id，补它毫无意义。

### 上下游是谁

- **上游**：`correct.Start` 的主循环在 `diff > 0` 时调用，源 agent 是 `addr`，`found` 来自 `loadReplicaInfo`，`vec` 是当前 id 的向量（可能已被 `getLatestObject` 更新为全集群最新）。
- **下游**：通过 `discoverer.GetClient().Do(WithGRPCMethod(InsertRPC), daddr, callback)` 打到目标 agent 的 `Insert` RPC；`AlreadyExists` 分支再调 `GetObject` 与 `Update`。
- **邻居**：`correctOversupply` 是镜像操作（裁多），`correctTimestamp` 处理时间戳不一致；三者共享 `found` 与 `diff` 的语义。

<figure class="wiki-viz" data-viz="vald-shortage-flow" data-kind="flow-chart" data-title="diff 大于零才补写：按 replica-1 算差额的判定分叉"></figure>

## 数据结构长什么样

### `correctShortage` 的参数面

函数签名是 `correctShortage(ctx, id, selfAddr, debugMsg string, latestObject *payload.Object_Vector, found map[string]*payload.Object_Timestamp, diff int) (err error)`。`id` 与 `selfAddr` 来自当前流记录，`debugMsg` 是一串预格式化的诊断信息（agent 地址、stored/uncommitted、indexing/saving、并发度、进度、replicas 列表），日志里反复带上它方便排障。`latestObject` 是最新向量——注意它不一定是源 agent 那份：主循环在 `ts < latest` 时用 `getLatestObject` 从最新 agent 取回；所以补出去的是"全集群最新的一份"，不是"源 agent 那份"。

`found` 的键是有这个 id 的 agent 地址，值是该 agent 上的时间戳对象；源 agent 不在其中。`diff` 是调用方算好的差额，正数表示还缺几份。函数自己不再校验 `diff` 的正负——它信任调用方；循环条件 `diff > 0` 保证差额归零或负时自然停止。

### `Insert_Request`：向量直搬，时间戳单设

构造出的请求是 `&payload.Insert_Request{Vector: latestObject, Config: &payload.Insert_Config{Timestamp: latestObject.GetTimestamp()}}`。这里有个容易误读的细节：`latestObject` 本身带 `Timestamp` 字段，但 `Insert_Config.Timestamp` 又显式设成同一个值。源码旁写着 TODO——`Config.Timestamp` 是待废弃的遗留配置，保留是为了兼容 agent 侧 vqueue 当前"从 config 取时间戳"的实现。等配置废弃后，向量自带的时间戳就是唯一来源。读者若只看到"向量直接搬运"就以为时间戳也自动跟着走，会漏掉这个双写。

`Objec_Vector` 里的字段（id、vector、timestamp）在补副本时全部原样传递；`Insert_Config` 只承载时间戳与可选的过滤配置。补副本不带任何"必须不存在"的严格检查——目标 agent 若已有同 id，`Insert` 会返回 `AlreadyExists`，由下面的分支处理。

### `ierrs`、`diff` 与计数的协作

`ierrs error` 用 `errors.Join` 累积每一次目标 agent 拒绝的插入错误；它不是立即返回，而是让循环继续尝试其他 agent——一个 agent 拒绝不该阻止补其他缺副本。`diff` 是循环内的可变游标：每成功补一份（含 `AlreadyExists` 分支里确认已存在）就 `diff--`，循环条件随之收紧。`correctedReplicationCount.Add(1)` 是 metrics 计数，每次成功补一份加一，与 `diff--` 成对出现——"差额递减"与"对外计数"是同一件事的两个视角。`debugMsg` 则把 indexReplica、当前份数、差额、id 与目标地址列表串成一条日志，运维排障时靠它定位"差几份、往哪补"。

`found` 在这个函数里只用作"排除集合"：键命中就跳过该地址，值（时间戳对象）完全不被读取。这与 `correctTimestamp` 读取 found 的值形成对照——补齐关心"有没有"，时间戳纠偏关心"多旧"。同一个 map 在两条路径上各取所需，是 `loadReplicaInfo` 返回结构复用的结果。

`errors.Join(errReplicaCorrectionFailed, ierrs)` 把哨兵错误与具体失败绑在一起：上层 `deferFailure` 用 `errors.Is(err, errReplicaCorrectionFailed)` 识别这类"可延迟上报"的失败，把它收进截断列表而不取消整个 errgroup。这样某个 id 补不上不会让剩余 id 停止纠偏。`errReplicaCorrectionFailed` 定义在 corrector.go 顶部，注释写明它专门标记"因 agent 拒绝 Insert/Remove 而仍处于副本不足或过多"的 id——补与裁两条路径共用这一个哨兵。

<figure class="wiki-viz" data-viz="vald-shortage-seq" data-kind="sequence-diagram" data-title="从源 agent 读向量到目标 agent 插入的时序"></figure>

## 怎么实现的

### 第一步：取地址表，失败即退出

`addrs := c.discoverer.GetAddrs(ctx)` 拿当前所有 agent 地址；若 `len(addrs)==0` 直接返回 `errors.ErrNoAvailableAgentToInsert`。这个 fail-fast 与 creation job 的"没有可用 agent 就报错"一致——没有目标就谈不上补副本。日志里打出 `configured: indexReplica, stored: len(found)+1, diff, id, debugMsg, addrs`，把"配了几副本、查到几份、差几份、往哪补"一次说清。

### 第二步：过滤目标并构造请求

`req := &payload.Insert_Request{Vector: latestObject, Config: &payload.Insert_Config{Timestamp: latestObject.GetTimestamp()}}` 构造完成后进入 `for _, daddr := range addrs`。三个条件逐层过滤：`diff > 0`（差额还没补完）、`daddr != selfAddr`（不补源）、`_, ok := found[daddr]; !ok`（目标确实没有这个 id）。三者都满足才发 RPC；否则静默跳过下一个地址。注意 `found` 里的地址即使索引为空（`skipped`）也不会被跳过——但 `skipped` 的 agent 本来就不在 `found` 里（它没返回时间戳），所以会被当成"缺副本"补一份，这正是前面变体里看到的行为。

### 第三步：Do(Insert) 与回调内错误分类

`c.discoverer.GetClient().Do(grpc.WithGRPCMethod(ctx, vald.PackageName+"."+vald.InsertRPCServiceName+"/"+vald.InsertRPCName), daddr, callback)` 用 discoverer 客户端的连接池打到指定地址。回调用 `c.connCache.Get(conn).Insert(ctx, req, copts...)` 真正发请求。错误分类：`st.Code()==codes.AlreadyExists` 走特殊分支；`codes.Canceled` 直接 `return nil, nil`（取消不算失败，但也`diff--`吗？不——它 return 在递增之前，所以差额不减）；非 gRPC 错误记日志后返回；其他状态码原样返回。

成功路径 `diff--`、`correctedReplicationCount.Add(1)`、`return nil, nil`。注意 `Do` 的回调返回 `(any, error)`，`(nil, nil)` 是"跳过此副本"的约定；这里的 nil 错误让 `Do` 认为这次调用成功。

### 第四步：AlreadyExists 分支——读回、比时间、必要时 Update

目标已有同 id 时：`client.GetObject(ctx, &payload.Object_VectorRequest{Id: ...})` 读回现有对象；若 `GetObject` 返回 `NotFound`/`Canceled` 视为跳过，`obj != nil` 且 `obj.GetTimestamp() < latestObject.GetTimestamp()` 时才调 `client.Update(ctx, &payload.Update_Request{Vector: latestObject, Config: &payload.Update_Config{Timestamp: latestObject.GetTimestamp()-1}})`。时间戳减一是源码注释点明的"权宜之计"：agent 侧 vqueue 在入队前会递增时间戳，减一让最终落库的时间戳正好等于 `latestObject` 的时间戳，否则会多一。若现有对象时间戳不比最新旧，什么都不做。

分支末尾 `diff--; correctedReplicationCount.Add(1)`——只要确认目标已经有这个 id（无论原本就有还是 Update 过），都算"这份副本到位"。这样即使 Insert 因已存在被拒，差额也能收敛。

### 第五步：差额归零后的判定

循环结束，`if diff > 0 && ierrs != nil` 才 `return errors.Join(errReplicaCorrectionFailed, ierrs)`；否则返回 nil。`diff>0` 说明集群里确实没凑够副本、`ierrs!=nil` 说明是插入失败导致的——两个条件缺一不可。若 `diff==0`（补齐了）即使中间某次失败也返回 nil？不会——若某次失败，`diff` 不会减，最终 `diff>0` 成立；除非失败后又在其他 agent 成功把差额补到零，此时 `ierrs` 非空但 `diff==0`，返回 nil——"最终凑齐了"覆盖"中间失败"，与账本"看最终状态"的哲学一致。

### 第六步：上层如何处理这个错误

返回的错误经 `deferFailure` 判断：带 `errReplicaCorrectionFailed` 就收进 `failures`（前 100 条），返回 nil 让 errgroup 继续；否则作为 worker 错误冒出。收尾 `errors.Join(errs...)` 把 failures 与 dropped 计数带上，Job 非零退出。`correctedReplicationCount` 的指标则让运维看到"这一轮补了多少份副本"。

<figure class="wiki-viz" data-viz="vald-shortage-state" data-kind="state-diff" data-title="补写前后目标 agent 的 stored 与 uncommitted 对比"></figure>

## 一次操作里数据怎么变

设 `indexReplica=3`，ID `k` 在 A（源，ts=500）、B（ts=500）上，C 上没有；`found={B:500}`，`diff=3-(1+1)=1`。`GetAddrs` 返回 `[A,B,C]`。

1. **构造请求**：`latestObject` 是 A 流出的 `{id:k, vector:[...], timestamp:500}`；`req.Vector` 直接放它，`req.Config.Timestamp=500`。
2. **遍历 A**：`daddr==selfAddr`，跳过——源不补。
3. **遍历 B**：`found[B]` 存在，跳过——B 已有副本。
4. **遍历 C**：`diff=1>0`、C≠A、`found[C]` 不存在，三个条件都满足。发 `Insert(req)`。C 的 agent 把向量放进 vqueue，`InsertVQueueBufferLen()` 加一，RPC 回 nil。`diff--` 得 0，`correctedReplicationCount+1`。
5. **循环结束**：`diff=0`，条件 `diff>0` 不成立，返回 nil。C 的 `IndexDetail` 此刻 `stored` 不变、`uncommitted` 加一——向量在队列里还没进图。
6. **后续**：index-manager 下一轮 `CreateIndex` 把 C 的 vqueue 合并进图，`stored` 加一、`uncommitted` 归零，补副本真正可被搜索。

再看三个变体：

**变体一：C 没有可用连接池。** `Do` 的回调可能根本没跑（客户端跳过无连接 agent 并吞错），`ierrs` 为空但 `diff` 仍为 1。循环结束后 `diff>0 && ierrs==nil` 成立？不成立（ierrs 为空）——返回 nil，Job 误以为补齐了。但这是 `Do` 的吞错契约：无连接 agent 的失败不体现在 `ierrs` 里。上一轮 `loadReplicaInfo` 的预置 errs 会把 C 算作"副本信息不全"让整个 id 被放弃，所以正常情况下 C 不会以这种状态进入 `correctShortage`；只有 `found` 来源不含这种检查的路径（如最后一台短路传空 found）才可能——那条路径的 `diff=indexReplica-1`，会把所有其他地址当目标，无连接的地址静默跳过，差额不减，`ierrs` 为空，最终返回 nil，Job 报成功但副本没补齐。这是"客户端吞错"的已知缝隙。

**变体二：C 上已有旧版本。** `Insert` 返回 `AlreadyExists`。回调读回 C 的对象，若时间戳 400 < 500，发 `Update(Timestamp=499)`（减一），agent vqueue 入队前加一变成 500。`diff--`、计数加一。若 C 的对象时间戳已是 500，什么都不做，仍 `diff--`——因为"有同 id 且不低于最新"等价于副本到位。

**变体三：C 拒绝 Insert（Internal）。** 回调返回错误，`ierrs` 记一条，`diff` 不减。若这是唯一缺副本的 agent，循环结束 `diff=1>0 && ierrs!=nil`，返回 `errReplicaCorrectionFailed`；上层 `deferFailure` 收进 failures，Job 最终非零退出，下一轮再试。若集群还有 D 也是缺副本且 D 插入成功，`diff` 归零，`ierrs` 非空但返回 nil——"最终凑齐"覆盖"中间失败"。

关键观察：`diff` 是唯一的进度游标，它只在"确认某 agent 副本到位"时递减；`ierrs` 只记录"尝试了但没到位"的失败。两者分开让"补不上"与"环境里就没那么多 agent"可区分——后者 `diff>0` 但 `ierrs` 为空，返回 nil。

## 关键取舍

**差额定量，补完才记账。** `diff--` 与 `correctedReplicationCount.Add(1)` 严格成对，只有确认副本到位才推进游标。这让"补了几次"与"还差几份"始终对齐，避免重复补同一 agent。

**向量直搬，时间戳双写。** `req.Vector` 用原向量，`req.Config.Timestamp` 单独设成同一值——遗留字段与向量字段并存，源码用 TODO 标注待废弃。读者若只看字段名会以为时间戳从向量自动读取，实际上当前版本两条路都要设。

**AlreadyExists 时用 Update 而非忽略。** 目标已有旧版本时不是跳过，而是读回比时间、必要时 `Update(Timestamp-1)`。减一是为了抵消 vqueue 入队前递增，让最终时间戳精确等于最新值——这个"不优雅的 workaround"源码注释里坦承，是"当前 vqueue 实现的产物"。

**失败明细用哨兵 + Join。** `errReplicaCorrectionFailed` 让上层能识别"可延迟上报"，`errors.Join` 保留具体失败地址与原因。单 id 失败不取消整轮，但会进 failures 列表影响退出码。

**地址表是即时快照。** `GetAddrs` 在补副本开始时取一次，循环中不再刷新。中途新加入的 agent 要等下一轮；这与"离线批处理"的定位一致——一轮 job 是对某个时刻集群状态的对齐。

## 边界与常见误解

- **误以为补副本会立刻可被搜索**。Insert 只把向量放进 agent 的 vqueue，`uncommitted` 加一；真正进图要等下一轮 `CreateIndex`。补写经过一次建索引才生效。
- **误以为 `Insert_Request` 只有向量**。源码还显式设 `Config.Timestamp`，带 TODO 说明是待废弃的遗留字段；当前 agent 写路径仍读它。
- **误以为 `AlreadyExists` 就算失败**。它触发读回比对：目标已有同 id 但不比最新旧就 `diff--` 算到位；比最新旧则 `Update(Timestamp-1)` 再算到位。
- **误以为时间戳减一是笔误**。agent 的 vqueue 在入队前会递增时间戳，减一让最终落库值等于最新值。源码注释写得很清楚。
- **误以为 `diff>0` 就一定报错**。只有 `diff>0 && ierrs!=nil` 才返回 `errReplicaCorrectionFailed`；集群 agent 数本就少于 `indexReplica` 时 `diff>0` 但无插入错误，返回 nil——环境限制不算纠正失败。
- **误以为源 agent 也会被补**。条件 `daddr != selfAddr` 排除源；源已经有这个 id，补它无意义。
- **边界：`GetAddrs` 为空直接失败**。返回 `ErrNoAvailableAgentToInsert`，与 creation job 的 fail-fast 一致。
- **边界：补写按地址而非按副本角色**。`GetAddrs` 返回所有 agent（含 discoverer 发现的只读副本等），补写不区分角色；若某个地址拒绝写，`ierrs` 记录失败但差额不减。
- **边界：`WithIndexReplica(1)` 让整个 job 起不来**。correction job 的选项把副本数为一视为 critical option 错误 `ErrIndexReplicaOne`——一副本下没有纠偏对象，补写路径自然无从触发。
- **边界：`Canceled` 不减差额**。回调里 `codes.Canceled` 直接 `return nil, nil`，在 `diff--` 之前；取消不算副本到位，也不算错误——差额保留到下一轮。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/correction/service/corrector.go` | `correctShortage` | 按差额过滤目标、构造 Insert、处理 AlreadyExists、记账与判定 |
| `pkg/index/job/correction/service/corrector.go` | `deferFailure` / `errReplicaCorrectionFailed` | 把 id 级失败收进截断列表而不取消 errgroup |
| `pkg/index/job/correction/service/options.go` | `WithIndexReplica` | 副本数校验（<=1 报 ErrIndexReplicaOne） |
| `internal/net/grpc/client.go` | `Do` / `WithGRPCMethod` | 按地址单选目标的 gRPC 调用原语 |
| `pkg/agent/core/ngt/handler/grpc/index.go` | `Index` / `Uncommitted` | agent 侧索引计数：stored 与 uncommitted 的来源 |
| `pkg/agent/core/ngt/service/ngt.go` | `InsertWithTime` / `InsertVQueueBufferLen` | 向量入 vqueue 与未提交计数 |
| `apis/grpc/v1/payload/payload.pb.go` | `Insert_Request` / `Insert_Config` / `Object_Vector` | 补写请求的字段结构 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Insert](https://vald.vdaas.org/docs/)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"补副本要带版本比对"。** correctShortage 不是无条件覆盖，而是在 `AlreadyExists` 时读回比时间戳、旧才更新。主核做多副本修复时也该这样：目标已有数据时先比对版本，只有目标更旧才写，避免把新副本用旧数据覆盖——这是幂等修复的基本要求。

**第二个借鉴是"进度游标与失败明细分离"。** `diff` 只在确认到位时递减，`ierrs` 只记尝试失败；"环境里没那么多 agent"（diff>0 但无错误）与"补不上"（diff>0 且有错误）因此可区分。把"目标状态"与"操作结果"分开记账，是收敛型作业能给出有意义退出码的前提。

**对 AI 工程的映射**：向量服务的"副本补齐"可以直接照搬这个骨架：按差额定量、向量直搬、时间戳单设、已存在则读回比对、成功才减差额。把"补写"与"建图生效"分开（Insert 进队列、CreateIndex 才进图），让补副本既有即时可观测的计数，又不假装它立刻可被搜索——这对需要 SLA 承诺的在线服务尤其重要。
