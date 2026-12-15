---
project: vald
feature: deletion-index-job
title: deletion 索引删除作业：Job 按 ID 全集群移除，前置条件与不存在都算跳过
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/deletion/service/deleter.go
    symbols: [Deleter, StartClient, Start, doDeleteIndex, targetIndexID]
  - path: pkg/index/job/deletion/service/options.go
    symbols: [defaultOpts, WithDiscoverer, WithIndexingConcurrency, WithTargetAddrs, WithTargetIndexID]
  - path: pkg/index/job/deletion/usecase/deletion.go
    symbols: [New, run, Start, WithOnDiscoverFunc]
  - path: pkg/index/job/internal/targets/targets.go
    symbols: [Outcomes, New, Record, Err, pending]
  - path: internal/net/grpc/client.go
    symbols: [OrderedRangeConcurrent, snapshot]
  - path: internal/net/grpc/codes/codes.go
    symbols: [FailedPrecondition, NotFound]
---

# deletion 索引删除作业：Job 按 ID 全集群移除，前置条件与不存在都算跳过

## 先讲个场景

运维收到需求：某个向量 ID 已经被误写进集群，需要立刻从所有副本上抹掉。他不会登录每台 agent 一个个删——几十个 agent、三副本分散、地址随时变。他拉起一个 deletion job，给它一个 `indexID`，Job 启动后从 discoverer 拿到当前所有 agent 地址，对每个地址发一次 `Remove`，把这个 ID 移除，然后把真正没删掉的地址汇总成一条错误返回。

这里有个和 creation job 很不一样的语义：deletion job 把两种"看起来是错误"的返回当成**跳过**。`FailedPrecondition` 表示 agent 当前状态不允许删（比如正在建索引或存盘），`NotFound` 表示这个 agent 上根本没有这个 ID——两者都只打一条 Warn 就 `return nil`，账本记成功，退出码不受影响。之所以能这么宽容，是因为删除是幂等的：目标状态是"这个 ID 不在了"，agent 报告"本来就不在"或"现在没法删但下轮会删"都不改变"最终收敛"的目标。真正需要报警的是"其他错误"——连接断了、超时了、内部错误——那些才意味着这个 agent 上 ID 可能还在。

这一页就把这条从 usecase 启动、到按 ID 构造 `Remove` 请求、到两类跳过码分叉、再到 `targets.Outcomes` 汇总失败的链路拆开讲清楚，并说明为什么删除作业能在副本状态不一致时仍然收敛。

## 一句话职责

`deletion` job 的 `Start` 用 `doDeleteIndex` 把带 `targetIndexID` 的 `Remove` 请求通过 `OrderedRangeConcurrent` 推给每个目标 agent；回调里 `FailedPrecondition` 与 `NotFound` 打 Warn 后 `return nil` 算跳过，其他错误经分类后进账本；收尾 `outcomes.Err` 把客户端整体错误、逐地址真实失败与未处理目标合成一条返回，退出码只反映真正没删掉的地址。

## 机制是什么

### 它解决什么

**第一，把"按 ID 全集群删除"做成一次性 Job。** 普通写路径的 `Remove` 走 gateway 广播聚合，服务于在线请求的语义；deletion job 是运维触发的离线批处理，带自己的 discoverer 客户端、自己的配置、自己的退出码。它不读网关、不查拓扑之外的状态，拿到地址就打。剥离出来让"紧急抹除某个 ID"成为可审计的一次性操作。

**第二，在状态不一致时仍然收敛。** 三副本下，同一 ID 可能在某些 agent 上已经删了、在另一些 agent 上还没提交、还有的 agent 正在存盘不能删。如果把这些差异都当失败，Job 会回报一堆错误，运维无法判断哪些是真问题。vald 的选择是把"本来就不在"（NotFound）与"此刻不能删"（FailedPrecondition）都算跳过：前者目标已达成，后者交给 agent 自己的重试或下一轮。这让 Job 的退出码只反映真正的异常。

**第三，用账本修正客户端的吞错误行为。** 和 creation/save job 一样，`OrderedRangeConcurrent` 在并发模式下会吞掉跳过目标的错误。deletion job 同样用 `targets.Outcomes` 的 pending 映射在收尾补 `ErrGRPCClientConnNotFound`，避免"没删到"被误报成"删成功"。

### 它不解决什么

- **不校验 ID 是否存在**。它不先查再删；ID 存不存在由 agent 用 `NotFound` 回答，而 `NotFound` 是跳过不是失败。
- **不重试跳过目标**。FailedPrecondition 的 agent 只被记一条 Warn，Job 不会回头重删。
- **不保证跨副本的原子删除**。逐地址推进，没有屏障；某个 agent 删成功、另一个返回 FailedPrecondition 时，集群在那一刻是不一致的，收敛靠后续操作。
- **不碰索引图本身**。它调的是 `vald.Remove` RPC（删除向量对象），不是 `CreateIndex`/`SaveIndex`；删除后的图更新由 agent 内部的删除队列承担。

### 上下游是谁

- **上游**：K8s Job 拉起的二进制，`config.Data.Deletion` 段提供 discoverer 配置、并发度、`TargetAddrs` 与必需的 `IndexID`。
- **下游**：agent 侧的 `vald.Remove` RPC；请求体是 `payload.Remove_Request{Id: &payload.Object_ID{Id: idx.targetIndexID}}`。
- **邻居**：creation、save、correction job 与它共用同一套 `outcomes.Err` 汇总骨架；四者的差别只在 RPC 与跳过码集合。

<figure class="wiki-viz" data-viz="vald-deljob-flow" data-kind="flow-chart" data-title="删除作业的三条返回码分叉：两种跳过与真实失败"></figure>

## 数据结构长什么样

### `index` 结构体与 functional option

`deletion` job 的 `index` 结构体有五个字段：`client discoverer.Client`、`targetIndexID string`、`targetAddrs []string`、`concurrency int`。比 creation job 少了 `creationPoolSize`，多了 `targetIndexID`。`Deleter` 接口只有 `StartClient` 与 `Start` 两个方法。

`defaultOpts` 只设一个默认值 `WithIndexingConcurrency(1)`。`WithDiscoverer` 是 critical option，缺失让 `New` 失败；`WithIndexingConcurrency` 对非正数返回 `ErrInvalidOption`；`WithTargetAddrs` 可选覆盖；`WithTargetIndexID` 设置要删的 ID——它不校验空字符串，空 ID 会照原样发给 agent，由 agent 侧决定是否报 `InvalidArgument`。`New` 最后对 `targetAddrs` 做 `DistinctAddrs` 去重。并发度默认一意味着 `OrderedRangeConcurrent` 走 `OrderedRange` 顺序路径：按反转后的地址列表逐个删除，避免几十个 agent 同时改图带来抖动；调到大于一才走并发扇出，这时删除请求会叠在在线查询上。四个 option 里只有 discoverer 是 critical——没有它连地址从哪来都不知道，其余参数用默认值或空值都能跑，这种分层让 Job 在配置缺项时尽量启动而不是立刻失败。

### usecase 的连接与地址反转

`run.New` 把 discoverer 客户端与 agent 客户端接上同一个 errgroup，`starter.New` 挂 recover 拦截器。`WithOnDiscoverFunc` 回调把发现的地址原地反转，与 creation/save job 完全一致——`usecase.New` 通过 `service.WithTargetIndexID(cfg.Deletion.IndexID)` 把 ID 传进 service。这些配置决定了"从哪发现、删哪个 ID、用多少并发"，但都不影响"每个地址只发一次 Remove"的核心语义。

### `targets.Outcomes`：逐地址账本

和另外两个 job 一样，`Outcomes` 有 `errs map[string]error`（每个目标最后一次结果，backoff 重跑成功会覆盖旧失败）与 `pending map[string]struct{}`（回调还没跑的目标）。`New(addrs)` 把全部地址标 pending；`Record(target, err)` 在锁内删 pending、按 err 写或删 `errs[target]`；`Err(clientErr)` 用 `errors.JoinMap(o.errs)` 按目标顺序合并，在客户端说成功时为未处理目标补 `ErrGRPCClientConnNotFound`，最后 `errors.Join(clientErr, errs)`。跳过目标因为回调 `return nil`，在账本里和真正成功长得一模一样——这正是"跳过算成功"的落点。

`Err` 里有个容易忽略的顺序：先 `errors.JoinMap(o.errs)` 收集已记录的目标错误，再在 `clientErr == nil` 时按 `slices.Sorted(maps.Keys(o.pending))` 的字典序把未处理目标补成连接错误。也就是说，客户端整体失败时不再补 pending——因为整体失败已经说明这一轮扇出不完整，再逐个补会重复报告同一批目标；只有客户端声称成功时，那些"被悄悄跳过"的目标才需要账本替它们发声。这个设计让汇总错误既不重复也不遗漏。

账本与 RPC 之间的契约只有一条：每个回调必须用 `defer outcomes.Record(target, err)` 捕获命名返回值。三个 job 都在回调开头写下这一行，且都把它放在 trace span 创建之前——这样即使后面建 span 或调 RPC 出错，记账也一定发生。少写这一行，那个目标就会在收尾被当成"没跑回调"补一条连接错误，即便它其实跑了。这是三个 job 共用骨架里最脆弱的一处约定。

<figure class="wiki-viz" data-viz="vald-deljob-matrix" data-kind="matrix-grid" data-title="agent 返回码与删除作业动作的对应矩阵"></figure>

## 怎么实现的

### 第一步：usecase 启动与客户端 fail-fast

`run.Start` 建错误通道，启动 observability 与 server，调 `r.indexer.StartClient(ctx)`；返回错误则 `close(ech)` 并 `return nil, err`，删除根本不开始。成功后把 `r.indexer.Start(ctx)` 交给 errgroup，并在 goroutine 的 defer 里 `p.Signal(syscall.SIGTERM)` 给自身发终止信号。`Start` 的闭包构造 `payload.Remove_Request{Id: &payload.Object_ID{Id: idx.targetIndexID}}`，调 `rc.Remove`。

### 第二步：选目标地址

`doDeleteIndex` 先 `targetAddrs := idx.client.GetAddrs(ctx)`，若配置了 `idx.targetAddrs` 则对每个地址显式 `Connect`（连不上直接 `return err`），再把目标覆盖成配置地址；打一条 `target agent addrs` 日志后 `outcomes := targets.New(targetAddrs)` 建账本。覆盖地址模式让运维可以绕过 discoverer 只删指定分片，代价是地址漂移时不会自动发现新地址。

### 第三步：扇出与回调错误分类

`OrderedRangeConcurrent(ctx, targetAddrs, idx.concurrency, callback)` 是唯一的扇出调用，并发度默认一时走 `OrderedRange` 顺序路径。回调用 `defer func() { outcomes.Record(target, err) }()` 记账。`context.Canceled` 与 `context.DeadlineExceeded` 都包成 Canceled（attrs 分别标 Cancelled/DeadlineExceeded），`ErrGRPCClientConnNotFound("*")` 包成 Internal，`ErrTargetNotFound` 包成 InvalidArgument。剩下走 `status.ParseError`，这里比创建/保存 job 多两个跳过分支：若状态码是 `FailedPrecondition` 或 `NotFound`，打一条 `DeleteIndex of %s skipped, indexID:%s` 的 Warn 后 `return nil`——账本记成功，错误不上报。其他错误定型、记 span 错误后 `return err`。

### 第四步：收尾汇总

`OrderedRangeConcurrent` 返回后 `return outcomes.Err(err)`。`Start` 按 `ErrGRPCClientConnNotFound("*")`、`ErrGRPCTargetAddrNotFound`、其他三类包装错误并记日志与 span。usecase 的 goroutine 收到错误后发 SIGTERM 退出。退出码只反映"真正没删掉"的地址——跳过目标不进账本的错误映射，不影响退出。

### 第五步：为什么删除可以跳过而创建不行

创建作业只把 `FailedPrecondition` 当跳过，`NotFound` 会走 `status.ParseError` 成为失败；删除作业把 `FailedPrecondition` 与 `NotFound` 都当跳过。差别来自目标语义：创建要求"每个 agent 都真的建出新图"，找不到目标或状态不允许都是异常；删除要求"这个 ID 最终不在了"，agent 报告"本来就不在"已经满足目标，"此刻不能删"可以等下一轮。把两类跳过区分开，让删除作业在状态不一致的集群里仍然收敛，而创建作业保持严格。

<figure class="wiki-viz" data-viz="vald-deljob-outcomes" data-kind="collection-state" data-title="outcomes 账本此刻装了哪些地址与处置结果"></figure>

## 一次操作里数据怎么变

设三个 agent：A 上 ID 存在且可删，B 上 ID 已经不存在，C 正在存盘不能删。运维拉起 deletion job，`Concurrency=1`、无 `TargetAddrs`、`IndexID="bad-id"`。

1. **启动**：`StartClient` 建好 discoverer 连接池，错误通道建立；`Start` 被交给 errgroup。
2. **发现**：`GetAddrs` 返回三个地址，`WithOnDiscoverFunc` 反转顺序，`targets.New` 把三地址标 pending。
3. **删除 A**：Job 发 `Remove(Id="bad-id")`。A 找到并删掉对象，回 nil，账本 `Record(A,nil)`——删 pending，不写 errs。
4. **删除 B**：B 上没有这个 ID，返回 `NotFound`。回调打 `skipped` Warn 后 `return nil`，账本 `Record(B,nil)`。B 被算成功——目标状态"ID 不在了"已经成立。
5. **删除 C**：C 正在存盘，返回 `FailedPrecondition`。同样打 Warn、`return nil`，账本 `Record(C,nil)`。C 被算成功，但此刻 ID 可能还在 C 上；收敛依赖后续操作。
6. **收尾**：三个 RPC 都"成功"，`outcomes.Err(nil)` 返回 nil，Job 零退出。运维看到两条 skipped 日志：B 是正常（本来就没有），C 需要留意（状态不允许，可能需要再跑一次）。

再看失败变体：若 C 返回的是 `Internal` 而不是 `FailedPrecondition`，回调走 `status.ParseError` 定型、`return err`，账本 `Record(C,err)`；收尾 `Err(nil)` 把 `errs[C]` 作为结果返回，Job 非零退出。若 C 没有连接池、回调没跑，pending 里留着 C，`Err(nil)` 补 `ErrGRPCClientConnNotFound(C)`——账本堵住"没删到却算成功"的漏洞。

值得单独看的是 B 与 C 在账本里的区别：两者回调都 `return nil`，`Record(B,nil)` 与 `Record(C,nil)` 对账本的影响完全相同——pending 移除、errs 不写。区别只存在于日志里：B 的 Warn 说"本来就不在"，C 的 Warn 说"状态不允许"。也就是说，"跳过算成功"不只是返回值上的成功，它在账本层面与真正删除成功完全不可区分；运维唯一能识别哪些 agent 只是"看起来删了"的线索就是那两条 skipped 日志。这是这套语义的代价——用日志的可观测性换来了退出码的简洁。

若运维对 C 的跳过不放心，最简单的补救是再跑一次 deletion job：第二次 C 可能已经过了存盘阶段，那时 `Remove` 会真正执行并删掉 ID；如果 C 上本来就没有，那第二次会返回 `NotFound` 再次跳过。两种结果都让运维更接近真相——要么删掉，要么确认不存在。这个"重跑收敛"的特性正是跳过语义成立的前提。

## 关键取舍

**两类跳过都算成功，而非重试。** `NotFound` 表示目标已达成，`FailedPrecondition` 表示暂时不能做但下轮有机会；重试前者毫无意义，重试后者只会重复被拒。代价是运维可能忽略 Warn，误以为 C 也删了——日志里那句 `skipped, indexID` 是唯一提示，这也是为什么跳过必须打 Warn 而不是 Debug。

**账本保留最后一次结果。** client backoff 可能重跑同一目标，第一次超时、第二次成功时，`Record` 用 nil 覆盖旧失败，收尾不再报错。删除作业因此"看最终状态"：即使中间失败，只要最后一次成功就算收敛。

**默认顺序执行。** `WithIndexingConcurrency(1)` 让删除逐 agent 推进，避免几十个 agent 同时改图带来的抖动；要提速可以调大并发，但那时删除请求会叠在在线查询上。

**覆盖地址显式连接，失败即退出。** `TargetAddrs` 让运维只删指定分片，但连不上就 `return err`，而不是继续跑一堆连接错误。

## 边界与常见误解

- **误以为 `NotFound` 算失败**。删除作业里它是跳过（打 Warn 后 `return nil`），因为"ID 本来就不在"已经满足目标；创建作业里 `NotFound` 会走 `status.ParseError` 成为失败——两种作业的跳过码不同，不要混。
- **误以为 `FailedPrecondition` 会重试**。它只打 Warn 算跳过，Job 不回头重删；收敛依赖 agent 后续操作或运维再跑一次。
- **误以为跳过目标影响退出码**。回调 `return nil` 让账本记成功，跳过不进 `errs`，退出码只反映真正没删掉的地址。
- **误以为 `OrderedRangeConcurrent` 的返回值就是全部真相**。并发模式下它返回 nil，没跑回调的目标靠 `targets.Outcomes` 的 pending 补足；只读返回值会漏报。
- **误以为 `DeadlineExceeded` 被包成 DeadlineExceeded 状态**。源码里走 `status.WrapWithCanceled`，只有 attrs 标 `StatusCodeDeadlineExceeded`——与创建/保存作业同样的历史措辞。
- **边界：空 ID 不被 service 校验**。`WithTargetIndexID` 不检查空字符串，空 ID 会照原样发给 agent，由 agent 侧决定是否报 `InvalidArgument`。
- **边界：地址列表被反转过**。`WithOnDiscoverFunc` 原地反转发现地址，日志里的顺序与 discoverer 原始顺序相反。
- **边界：作业跑完就自杀**。`run.Start` 的 goroutine defer 里给自己发 `SIGTERM`，这是 K8s Job 语义的一次性进程。
- **边界：覆盖地址模式绕过发现**。`TargetAddrs` 非空时直接用配置地址并逐个 `Connect`，不查 discoverer；地址漂移时不会自动找到新地址，连不上就 `return err`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/deletion/service/deleter.go` | `Start` / `doDeleteIndex` | 构造 Remove 闭包、选目标、扇出与两类跳过分叉 |
| `pkg/index/job/deletion/service/options.go` | `WithTargetIndexID` / `defaultOpts` | 目标 ID 与默认并发度、参数校验 |
| `pkg/index/job/deletion/usecase/deletion.go` | `run.Start` / `WithOnDiscoverFunc` | 启动客户端、传 ID、反转地址、跑完发 SIGTERM |
| `pkg/index/job/internal/targets/targets.go` | `Outcomes` / `Err` | 逐地址账本与收尾汇总 |
| `internal/net/grpc/client.go` | `OrderedRangeConcurrent` | 按序/并发扇出原语 |
| `internal/net/grpc/codes/codes.go` | `FailedPrecondition` / `NotFound` | 两类"跳过"状态码 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Remove](https://vald.vdaas.org/docs/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"幂等操作的跳过语义"。** 删除的目标状态是"对象不在了"，所以"本来就不在"（NotFound）与"暂时不能删"（FailedPrecondition）都不该算失败。主核设计后台清理任务时也该区分：目标已达成 vs 暂时做不了 vs 真失败——前两者不该进错误计数，否则状态不一致的副本会让汇总告警失去意义。

**第二个借鉴是"跳过必须留痕"。** 算成功不等于无声：两类跳过都打 Warn，带 indexID 与地址。运维靠这条日志识别"哪些 agent 只是看起来删了"。任何把异常当跳过的逻辑，都必须留下可检索的痕迹，否则成功退出会掩盖未收敛的事实。

**对 AI 工程的映射**：向量服务的"紧急抹除某个 ID"可以直接照搬这个骨架：按 ID 全量发指令、把"不存在"与"状态不允许"算跳过、其他错误才汇总、逐地址账本兜底未处理目标。这套语义让删除作业在副本状态参差不齐的生产集群里仍能给出有意义的退出码——这对需要审计与可观测的运维操作至关重要。
