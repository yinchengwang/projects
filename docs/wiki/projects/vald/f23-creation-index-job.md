---
project: vald
feature: creation-index-job
title: creation 索引创建作业：K8s Job 一次性全量建索引，逐 agent 推送并汇总失败
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/creation/service/indexer.go
    symbols: [Indexer, StartClient, Start, doCreateIndex, creationPoolSize]
  - path: pkg/index/job/creation/service/options.go
    symbols: [defaultOpts, WithDiscoverer, WithIndexingConcurrency, WithCreationPoolSize, WithTargetAddrs]
  - path: pkg/index/job/creation/usecase/creation.go
    symbols: [New, run, Start, WithOnDiscoverFunc, SIGTERM]
  - path: pkg/index/job/internal/targets/targets.go
    symbols: [Outcomes, New, Record, Err, pending, errs]
  - path: internal/net/grpc/client.go
    symbols: [OrderedRangeConcurrent, execOrderedTarget, snapshot]
  - path: internal/net/net.go
    symbols: [DistinctAddrs]
---

# creation 索引创建作业：K8s Job 一次性全量建索引，逐 agent 推送并汇总失败

## 先讲个场景

运维发现一批新向量已经写进集群，但索引图还是旧的，搜索召回明显变差。值班的人不会登录每台 agent 一个个敲 `CreateIndex`——集群里可能有几十个 agent，地址还在随时变化。他做的是把一个独立的 K8s Job 拉起来：这个 Job 启动后从 discoverer 拿到当前所有 agent 地址，对每个地址发一次 `CreateIndex`，带上一个 `PoolSize`（默认一千），然后把所有失败地址汇总成一条错误返回。Job 退出，运维看退出码就知道这次全量建索引是不是干净完成。

这和 index-manager 的周期性建索引完全不是一回事。周期建索引是常驻进程里四个 ticker 的节奏，靠 `minUncommitted` 低水位跳过、靠 `shouldSaveList` 衔接存索引；creation job 是**一次性、全量、没有水位判断**的批处理：它不读未提交计数、不碰待存队列、不看 agent 当前是不是正在建图，拿到地址就打。它的价值在"我就是要现在把这一代全部重建一遍"——无论是发布前的强制刷新，还是事故后的补救。

这个 Job 有两个特别容易被误读的地方。第一，它**不 fail-fast**：某个 agent 建索引失败，只是把错误记进逐地址的账本，其余 agent 照打不误；只有连接层整体拿不到客户端（例如所有连接都没有）才会直接退出。第二，它把"前置条件不满足"当成**跳过**而不是失败：agent 说自己当前状态不允许建索引，Job 打一条 Warn 就把这次算成功，不进汇总错误。这一页就把这条从 usecase 启动、到 discoverer 拿地址、到 `OrderedRangeConcurrent` 扇出、再到 `targets.Outcomes` 汇总失败的链路拆开讲清楚。

## 一句话职责

`creation` job 的 `Start` 用 `doCreateIndex` 把带 `PoolSize` 的 `CreateIndex` 通过 `OrderedRangeConcurrent` 推送给每个目标 agent，逐地址回调用 `outcomes.Record` 记最新结果，收尾用 `outcomes.Err` 把客户端整体错误与逐地址失败合成一条返回；`FailedPrecondition` 被当成"跳过"吞掉，连接层失败则由 usecase 直接退出并向自己发 `SIGTERM` 结束 Job。

## 机制是什么

### 它解决什么

**第一，把"全量重建"从常驻调度里剥离出来。** index-manager 的周期 ticker 有水位、有节奏、有互斥锁，它负责日常的小步快跑；creation job 是一个独立的 K8s Job，带自己的配置、自己的 discoverer 客户端、自己的生命周期。两者共用 agent 的 `CreateIndex` RPC，但触发方式和语义完全不同：一个按阈值跳过，一个按地址全打。剥离出来的好处是"强制全量"不再需要改 manager 的节奏参数——拉一个 Job 就行。

**第二，把"连接层失败"与"单点失败"分开处理。** 作业能跑的前提是 discoverer 客户端已经 `Start` 成功、连接池里至少有目标。如果 `StartClient` 返回错误，usecase 直接关掉错误通道返回错误，连建索引都不会开始；这是 fail-fast 的。而一旦进入 `doCreateIndex`，单个 agent 的 `CreateIndex` 失败只是被 `outcomes.Record(target, err)` 记进账本，扇出继续。收尾时 `outcomes.Err(err)` 把客户端整体错误、每个 agent 的最后一次失败、以及那些"回调根本没跑"的地址合成一条错误。这两层错误语义不同：前者让 Job 根本启动不了，后者让 Job 跑完但回报部分失败。

**第三，用账本修正客户端的"吞错误"行为。** `OrderedRangeConcurrent` 在并发度高时走 `errgroup`，`eg.Wait()` 的错误并不直接返回（它记录 span 错误后返回 nil）；而且对于没有连接池、连接查找失败、熔断打开或 ctx 已结束的目标，客户端会跳过回调并吞掉那个错误。如果 Job 只看 `OrderedRangeConcurrent` 的返回值，这些目标会被当成成功。`targets.Outcomes` 就是为了堵住这个洞：`New(targetAddrs)` 把所有目标先标成 pending，回调开头 `defer outcomes.Record(target, err)` 在每次回调后清除 pending；收尾 `Err` 在客户端声称成功时，把所有仍未处理的目标逐个补成 `ErrGRPCClientConnNotFound`。

### 它不解决什么

- **不判断 agent 当前状态**。它不读 `minUncommitted`、不看 `indexInfos`、不查 `IsIndexing`/`IsSaving`，拿到地址就打 `CreateIndex`。是否跳过由 agent 侧自己用 `FailedPrecondition` 回答。
- **不负责存盘**。`CreateIndex` 只是把未提交向量并进图，落盘是 `SaveIndex` 或 sidecar 的事。Job 跑完不代表新图已经持久化。
- **不重试单点失败**。client 层的 backoff 可能对同一目标重跑回调（账本因此只保留最后一次结果），但 Job 自身不额外发起第二轮。
- **不按代次记账**。它只记录"这一轮对每个目标的结果"，没有 `shouldSaveList` 那种跨轮次的待办状态；`targetAddrs` 用 `DistinctAddrs` 去重，但每次 Job 启动都是一张新账本。

### 上下游是谁

- **上游**：K8s Job 拉起二进制，`config.Data` 提供 discoverer 配置、agent 名/命名空间/端口、并发度、`CreationPoolSize` 与可选的 `TargetAddrs`。
- **下游**：agent 的 `CreateIndex` RPC；discoverer 的客户端池负责地址发现与连接管理，`OrderedRangeConcurrent` 负责按序并发扇出。
- **邻居**：`save` job 与本 Job 结构几乎对称（只是 RPC 换成 `SaveIndex`、没有 `PoolSize`），`deletion` job 与 `correction` job 复用同一个 `targets.Outcomes` 账本。

<figure class="wiki-viz" data-viz="vald-creation-seq" data-kind="sequence-diagram" data-title="creation job 从 discoverer 拿地址到逐 agent 建索引的时序"></figure>

## 数据结构长什么样

### `index` 结构体的五个字段

`pkg/index/job/creation/service/indexer.go` 里 `index` 结构体只有五个字段：`client discoverer.Client` 是发现客户端，`targetAddrs []string` 是可选的目标地址覆盖，`creationPoolSize uint32` 是传给 `CreateIndex` 的池大小，`concurrency int` 是扇出并发度。没有状态机、没有计数器、没有锁——作业是一次性的，所有状态都在 `Start` 的一次调用里流转。

`Indexer` 接口只有两个方法：`StartClient(ctx)` 返回错误通道与初始化错误，`Start(ctx)` 执行建索引并返回一条汇总错误。usecase 把 `Start` 放进 `errgroup` 的 goroutine 里跑，`StartClient` 的错误通道则汇进总错误通道。这种拆分让"客户端起不来"与"建索引跑失败"走两条不同的上报路径。

### functional option 与默认值

`defaultOpts` 给两个默认值：`WithIndexingConcurrency(1)` 与 `WithCreationPoolSize(1000)`。并发度默认一，意味着默认走 `OrderedRangeConcurrent` 的 `OrderedRange` 顺序路径——按地址列表一个接一个打；调到大于一才走并发扇出。`WithDiscoverer` 是必需的，传 nil 会返回 `ErrCriticalOption`，`New` 遇到 critical option 直接返回错误；其他 option 失败只记 Warn 继续。`WithTargetAddrs` 是可选的覆盖：给了就只打这些地址，不给就用 `GetAddrs(ctx)` 的发现结果。`New` 最后对 `targetAddrs` 做 `net.DistinctAddrs` 去重，避免同一个地址被打两次。

### discoverer 的 `WithOnDiscoverFunc`：地址反转

usecase 的 `New` 在构造 discoverer 时挂了一个 `WithOnDiscoverFunc` 回调，它把发现的 `addrs` 切片原地前后反转。这是一个很小但会影响时序的细节：遍历顺序不再与 discoverer 返回的原始顺序一致， queue 头的地址变成原始列表的尾。反转本身不改变"全量覆盖"的语义，但排障看日志里的地址顺序时要知道有这一步。

### `targets.Outcomes`：逐地址账本

`Outcomes` 有两个映射：`errs map[string]error` 只存每个目标**最后一次**结果（client backoff 重跑同一目标时，成功要覆盖之前的失败），`pending map[string]struct{}` 存回调还没跑过的目标。`mu` 是保护两个映射的互斥锁。`New(addrs)` 把每个地址放进 pending；`Record(target, err)` 在锁内删除 pending，并按 err 是否为 nil 决定写入还是删除 `errs[target]`；`Err(clientErr)` 在锁内先用 `errors.JoinMap(o.errs)` 按目标顺序合并逐地址错误，再在 `clientErr == nil` 时把仍未处理的 pending 地址逐个补成 `ErrGRPCClientConnNotFound`，最后 `errors.Join(clientErr, errs)`。

这个账本的态度很明确：**客户端说失败时，只报告客户端错误与已记录的目标错误；客户端说成功时，才替那些"没跑回调"的地址补一条连接找不到。** 前者避免重复报告同一批失败，后者堵住"吞掉跳过目标"的漏洞。`Err` 合并错误时用 `errors.JoinMap(o.errs)` 按 map 的键排序拼接，因此汇总错误的文本顺序是稳定的——日志里总是按地址字典序列出失败，排障时不会因 map 遍历顺序随机而变化。这也是为什么账本宁可用两个 map 加一把锁，也不直接累加一个 error 字符串：它要保留"哪个地址、什么结果"的结构，才能做覆盖与补缺。

### 配置从哪里来

`config.Data` 里的 `Creation` 段提供 discoverer 客户端选项、agent 名/命名空间/端口、DNS 记录名、发现周期、节点名、并发度、`CreationPoolSize` 与 `TargetAddrs`。usecase `New` 把 discoverer 客户端与 agent 客户端都接上同一个 errgroup，保证任一 goroutine 的错误能把整体拉下来；`starter.New` 则挂上 recover 拦截器，让 panic 不会无声地杀死 Job。这些配置决定了"从哪发现 agent、用多少并发、给多大池"，但都不影响"每个地址只打一次 CreateIndex"这个核心语义。

<figure class="wiki-viz" data-viz="vald-creation-target-matrix" data-kind="matrix-grid" data-title="agent 返回码与 creation job 动作的对应矩阵"></figure>

## 怎么实现的

### 第一步：usecase 启动与客户端起不来时的 fail-fast

`run.Start` 先建一个缓冲四个槽的错误通道，依次启动 observability 与 server，然后调 `r.indexer.StartClient(ctx)`。这一步若返回错误，函数 `close(ech)` 后 `return nil, err`——建索引根本不会开始，Job 以初始化失败退出。成功后才把 `r.indexer.Start(ctx)` 包进 `safety.RecoverFunc` 交给 errgroup，并在 goroutine 的 defer 里 `os.FindProcess(os.Getpid())` 然后 `p.Signal(syscall.SIGTERM)`：不管建索引成功还是失败，作业干完活就给自己发终止信号退出。另一个 goroutine 把 observability、server、client 三个错误通道汇进总通道。

### 第二步：选择目标地址

`doCreateIndex` 先 `targetAddrs := idx.client.GetAddrs(ctx)` 拿发现地址。若配置了 `idx.targetAddrs`（非空），则对每个地址显式 `Connect`，随后把目标覆盖成配置地址。这段"显式连接"很重要：覆盖地址可能不在当前发现快照里，先 `Connect` 才能让后续的 `OrderedRangeConcurrent` 找到连接。若 `Connect` 失败，`return err` 直接结束整个 Job——这是覆盖模式特有的 fail-fast 点。地址选好后 `log.Infof("target agent addrs: %v", ...)` 打一条日志， then `outcomes := targets.New(targetAddrs)` 建账本。

### 第三步：一次扇出，回调里调 RPC

`idx.client.GetClient().OrderedRangeConcurrent(ctx, targetAddrs, idx.concurrency, callback)` 是唯一的扇出调用。回调签名带 `conn *grpc.ClientConn`，里面 `agent.NewAgentClient(conn)` 造客户端，调用 `fn(ctx, agentClient, copts...)`。`fn` 就是 `Start` 传进来的闭包：构造 `payload.Control_CreateIndexRequest{PoolSize: idx.creationPoolSize}`，调 `ac.CreateIndex`。注意 `PoolSize` 是每次 RPC 都带的同一个值，作业不会根据 agent 状态调整它。

### 第四步：回调内的错误分类

回调用 `defer func() { outcomes.Record(target, err) }()` 记账，注意这里捕获的是命名返回值 `err`，所以 `return nil` 会让账本记成功。RPC 报错时分四类：`context.Canceled` 包成 Canceled、`context.DeadlineExceeded` 包成 Canceled（源码如此，虽然 attrs 标的是 DeadlineExceeded）、`ErrGRPCClientConnNotFound("*")` 包成 Internal、`ErrTargetNotFound` 包成 InvalidArgument。剩下走 `status.ParseError`，若解析出的状态码是 `FailedPrecondition`，打一条 `CreateIndex of %s skipped` 的 Warn 后 `return nil`——账本记成功，错误不上报。这是唯一的"跳过"分支。其他错误经 `status.ParseError` 定型、记 span 错误，再 `return err` 让账本记失败。

### 第五步：收尾汇总

`OrderedRangeConcurrent` 返回后，`doCreateIndex` 调 `return outcomes.Err(err)`。账本把客户端整体错误、每个目标的最后一次失败、客户端说成功却没跑回调的目标拼成一条错误。`Start` 拿到这条错误后按三类包装：连接找不到全部（`ErrGRPCClientConnNotFound("*")`）与目标地址找不到（`ErrGRPCTargetAddrNotFound`）包成 Internal，其余交给 `status.ParseError` 定型，记日志与 span 后返回。usecase 的 goroutine 收到错误后照旧发 SIGTERM 退出。

### 第六步：为什么不做 fail-fast

如果第一个 agent 失败就 `return err`，后面的 agent 不会被建索引，集群会留下一半旧图——这对"全量重建"来说比部分失败更糟。当前设计让每个地址独立推进，失败只影响它自己，账本在收尾统一汇总。配合 Job 的退出码（意识上是 `Start` 返回的错误经 usecase 上报），运维看到非零退出就知道"有几个 agent 没建成"，而不是"从第一个失败开始全没建"。

<figure class="wiki-viz" data-viz="vald-creation-fail-flow" data-kind="flow-chart" data-title="StartClient 失败与单 agent 失败的两条处置路径"></figure>

## 一次操作里数据怎么变

设集群里三个 agent：A、B、C，配置 `CreationPoolSize=1000`、`Concurrency=1`、无 `TargetAddrs`。

1. **启动**：K8s Job 拉起进程，`run.Start` 启动 server 与 observability，`StartClient` 让 discoverer 客户端连上 discoverer 服务，错误通道建立。
2. **发现**：discoverer 按 agent 名与命名空间查到三个 pod IP，`WithOnDiscoverFunc` 把地址列表反转，客户端池按反转后的顺序建连接。`GetAddrs(ctx)` 返回三个地址。
3. **建账**：`targets.New([A,B,C])` 让三地址都进 pending，`errs` 为空。
4. **逐地址打 RPC**：并发度一，走 `OrderedRange`。A 的 `CreateIndex(PoolSize=1000)` 成功，`Record(A, nil)` 删 pending、不写 errs。B 的 `CreateIndex` 返回 `FailedPrecondition`（agent 正在存盘，拒绝建图），回调打 Warn、`return nil`，`Record(B, nil)` 把 B 当成功。C 的 `CreateIndex` 超时，`status.ParseError` 包成 DeadlineExceeded，`Record(C, err)` 写 `errs[C]`。
5. **汇总**：`OrderedRangeConcurrent` 返回 nil（客户端层没有整体错误），`outcomes.Err(nil)` 把 `errs[C]` 作为结果返回；A、B 不在 errs、也不在 pending，不补错误。
6. **退出**：`Start` 把这条错误包装后返回，usecase 的 goroutine 记日志、给自己发 SIGTERM，Job 以非零状态结束。运维看到日志里"C DeadlineExceeded"、B 的"skipped" Warn，就知道只需重跑 C 或等下一个周期。

再看一个变体：如果 discoverer 客户端 `Start` 就失败，第 1 步直接 `return nil, err`，第 2 步之后全部不发生，Job 快速失败。如果 C 没有连接池、客户端跳过它的回调，`Record` 不会为 C 调用，pending 里还留着 C；`Err(nil)` 会补一条 `ErrGRPCClientConnNotFound(C)`——这正是账本存在的意义。

这两种变体说明 Job 的错误出口只有一条汇总通道：不管是"启动时连接层失败"还是"跑完发现某个目标没处理"，最终都汇进 usecase 的错误通道，由同一套日志与指标处理。运维不需要区分是哪一层报的错——错误文案里带着 RPC 名、地址与状态码，足够定位。唯一的区别在于时机：前者在几毫秒内退出，后者要等所有 agent 都打完才收尾，这段时间里在线查询已经被重建的图影响，所以 Job 一般安排在业务低峰期。

如果运维显式给了 `TargetAddrs=[C]`，流程会从第 2 步分叉：不查 discoverer，先对 C `Connect`，连不上就直接 `return err`；连得上则账本只装 C 一个地址，后续只有 C 被打。这个模式适合"我只想重建某一个分片"的场景，代价是绕过了发现机制——若 C 的地址已经漂移，Job 会失败而不是自动找到新地址。

## 关键取舍

**顺序优先于并发，默认并发度一。** `defaultOpts` 把并发度设成一，`OrderedRangeConcurrent` 在 `concurrency == 1` 时走 `OrderedRange` 顺序路径。全量建索引是重 CPU 操作，同时打多个 agent 会让整个集群图重建叠在一起，拖慢在线查询。把并发调大是显式的性能优化，不是默认行为。

**跳过前置条件，而非重试。** agent 报 `FailedPrecondition` 说明它自己判断"此刻不该建"，重试只会重复被拒。Job 把它当成功跳过，既避免无意义重试，也让汇总错误只反映真正没建成的地址。代价是运维可能忽略这条 Warn，误以为该 agent 也建了——日志里那句 `skipped` 是唯一提示。

**账本保留最后一次结果，而不是第一次。** client backoff 可能重跑同一目标，第一次超时、第二次成功时，`Record` 用 nil 覆盖之前的失败，收尾不再报错。这符合"看最终状态"的直觉：重试成功就是成功。反过来，如果只想看第一次失败，就不需要 `errs` 映射了。

**覆盖地址显式连接，但只连接一次失败就退出。** `WithTargetAddrs` 让运维可以绕过 discoverer 直接指定地址，代价是这些地址可能不在当前快照里，必须先 `Connect`。任何一次 `Connect` 失败都直接 `return err`——目标列表是运维给的，连不上说明配置有问题，继续跑只会得到一堆连接错误。

## 边界与常见误解

- **误以为 Job 也做存盘**。它只调 `CreateIndex`，图还在内存里；持久化靠 `SaveIndex` job、index-manager 的存索引 tick 或 sidecar。Job 成功退出不等于数据安全落盘。
- **误以为第一个 agent 失败就中断**。恰恰相反，单点失败只进账本，其余地址照打；只有 `StartClient` 失败或覆盖地址 `Connect` 失败才会整体退出。
- **误以为 `FailedPrecondition` 算失败**。它在回调里打 Warn 后 `return nil`，账本记成功；`NotFound` 在 deletion job 里也是跳过，但在 creation job 里会走 `status.ParseError` 成为失败——两种 job 的跳过码不同，不要混。
- **误以为 `OrderedRangeConcurrent` 的返回值就是全部真相**。并发模式下它返回 nil，跳过回调的目标、被 backoff 重试的目标都靠 `targets.Outcomes` 补全；只读这个返回值会漏报。
- **误以为 `DeadlineExceeded` 被包成 DeadlineExceeded 状态**。源码里它走的是 `status.WrapWithCanceled`，只有 attrs 标成 `StatusCodeDeadlineExceeded`。这是历史实现的措辞，排障时要看 attrs 而不是错误文案。
- **边界：地址列表被反转过**。`WithOnDiscoverFunc` 原地反转发现地址，日志里的顺序与 discoverer 原始顺序相反；按日志定位某个 agent 时要留意。
- **边界：`PoolSize` 为零会被 option 拒绝**。`WithCreationPoolSize` 对 `size <= 0` 返回 `ErrInvalidOption`；默认值一千在非 critical option 失败时只记 Warn，但 `discoverer` 缺失是 critical，会直接让 `New` 失败。
- **边界：作业跑完就自杀**。`run.Start` 的 goroutine defer 里给自己发 `SIGTERM`，所以这是 K8s Job 语义的一次性进程，不会常驻等下一个周期。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/creation/service/indexer.go` | `Start` / `doCreateIndex` | 构造 RPC 闭包、选目标、扇出与分类 |
| `pkg/index/job/creation/service/options.go` | `defaultOpts` / `WithCreationPoolSize` | 并发度与池大小默认值、参数校验 |
| `pkg/index/job/creation/usecase/creation.go` | `run.Start` / `WithOnDiscoverFunc` | 启动客户端、反转地址、跑完发 SIGTERM |
| `pkg/index/job/internal/targets/targets.go` | `Outcomes` / `Err` | 逐地址账本与收尾汇总 |
| `internal/net/grpc/client.go` | `OrderedRangeConcurrent` | 按序/并发扇出原语 |
| `internal/net/net.go` | `DistinctAddrs` | 目标地址去重 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Index Job](https://vald.vdaas.org/docs/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"一次性批处理与常驻调度分离"。** 主核的后台维护任务常驻在进程里，强制全量操作往往要临时改配置或加开关；vald 用独立 Job 承接一次性全量重建，常驻调度保持简单。给 agent 设计维护面时，"日常按阈值"与"强制全量"应当由两个入口承担，前者可观测、后者可审计。

**第二个借鉴是"别信扇出原语的返回值"。** `OrderedRangeConcurrent` 会吞掉跳过目标的错误，Job 用一张逐地址账本补上真相。任何"并发打 N 个目标、汇总结果"的框架调用，都应有一个独立的、按目标记账的收尾层，而不是只看聚合返回值。

**对 AI 工程的映射**：向量索引的强制重建在 RAG 系统里是高风险操作，一次失败就中断会让一半分片继续用旧图。vald 的取舍——每目标独立推进、失败只记账、前置条件跳过、跑完统一汇总并自杀退出——可以直接做成"批量重建任务"的骨架：Job 粒度的隔离、逐目标的账本、明确的跳过语义，三者缺一不可。
