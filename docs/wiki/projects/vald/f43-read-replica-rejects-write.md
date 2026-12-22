---
project: vald
feature: read-replica-rejects-write
title: read replica 只读拒绝：CreateIndex / SaveIndex / Flush 在服务层拒绝，其余写路径没有这道守卫
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [ngt, RegenerateIndexes, CreateIndex, saveIndex, Insert, insert, update, delete, UpdateTimestamp, Close]
  - path: pkg/agent/core/ngt/service/option.go
    symbols: [WithIsReadReplica]
  - path: pkg/agent/core/ngt/handler/grpc/flush.go
    symbols: [Flush]
  - path: pkg/agent/core/ngt/usecase/agentd.go
    symbols: [New]
  - path: internal/config/ngt.go
    symbols: [NGT]
---
# read replica 只读拒绝：CreateIndex / SaveIndex / Flush 在服务层拒绝，其余写路径没有这道守卫

## 先讲个场景

一个读多写少的 vald 集群中，有些 agent 被配置为 read replica，只希望它们提供查询、不承担写入。运维把节点标识设成 `is_readreplica: true`，于是 `usecase/agentd.go` 的 `New` 把配置里的 `IsReadReplica` 通过 `service.WithIsReadReplica` 传给 NGT 服务。读代码时直觉上的预期是：这个节点上任何“写”的 RPC 都会被拒绝。按当前源码逐个入口核对后发现，结论要细得多：只有 `CreateIndex`、`SaveIndex`、`RegenerateIndexes`（由 `Flush` 调用）这三个控制类入口在 service 层检查 `isReadReplica` 并返回 `ErrWriteOperationToReadReplica`，`Insert`、`Update`、`Upsert`、`Remove` 等写入路径没有这道检查。因此，在写码、测试和排查错误码时，“只读副本拒绝写”必须拆成三个问题来回答：service 有没有拒绝；gRPC handler 包成了什么状态；网关会不会把单个副本上的失败汇总成整个请求失败。对运维来说，这一区分直接关系到能否把只读副本当作安全的责任边界：它们仍能启动、仍能加载旧索引并提供查询，却在某些写控制请求上被拒绝，而在其它写路径上不会主动拒绝，需要从调用方式入手梳理。

## 一句话职责

NGT 服务的 `isReadReplica` 标志在 `RegenerateIndexes`、`CreateIndex`、私有 `saveIndex` 的开头被检查，命中就返回 `ErrWriteOperationToReadReplica` 而不做任何状态变更；另外 `Start` 与 `Close` 也因它跳过自动建索引与收尾保存。其余写入方法不检查该标志。错误到 gRPC 状态的映射由各 handler 自己决定：仅 Flush 把只读错误包装成 Aborted。

## 机制是什么

### 守卫落在 service，而不是请求入口

对只读判断的阅读要从 `service/ngt.go` 的 `ngt` 结构体字段 `isReadReplica` 出发。它由 `newNGT` 构造时的选项设置，`WithIsReadReplica(true)` 把它置为真，`agentd.New` 会把配置里的 `NGT.IsReadReplica` 原样传进来。`Start` 在 `n.isReadReplica` 为真时直接 `return nil`，因此不会启动自动建索引/自动保存的定时循环；`Close` 在 `n.path` 非空时如果 `isReadReplica` 为真则跳过收尾的 `CreateIndex`/`SaveIndex`。真正的拒绝出现在三个方法的开头：

- `RegenerateIndexes(ctx)`：第一行 `if n.isReadReplica { return errors.ErrWriteOperationToReadReplica }`。
- `CreateIndex(ctx, poolSize)`：`switch` 的第一个 case 是 `n.isReadReplica`，返回同一个 sentinel。
- `saveIndex(ctx)`（由 `SaveIndex` 在非内存模式下调用）：首行同样是 `if n.isReadReplica { return errors.ErrWriteOperationToReadReplica }`，在代次去重之前。

### 写入方法没有这个守卫

写路径的入口，如 `Insert`、`Update`、`Delete` 的各个变体，都没有检查 `isReadReplica`；它们只看 `IsFlushing()`，随后进入入队或映射更新的代码，所以读到这里时不能把“配置为只读副本”误认为每个写方法都会主动拒绝。

`Insert`/`InsertWithTime`/`InsertWithConfig` 检查的是 `n.IsFlushing()`；它们的私有 `insert` 仅做 UUID 长度校验、可选的 `Exists` 检查，再 `n.vq.PushInsert`。`Update` 与批量变体检查 `IsFlushing()` 后调用 `update`，后者先 `readyForUpdate` 再删再插。`Delete` 与批量变体同样只查 `IsFlushing`，`delete` 校验存在性后 `n.vq.PushDelete`。`UpdateTimestamp` 只检查 `IsFlushing` 后调 `memstore.UpdateTimestamp`。`Upsert` 在 handler 里先 `Exists` 判断走向 update 还是 insert。整个文件里 `isReadReplica` 字段的读取只有 `Start`、`RegenerateIndexes`、`CreateIndex`、`saveIndex` 与 `Close` 几处，没有任何一处位于写入队列的路径上。因此不要把“被配置为只读副本”理解为服务会对写入队列入队本身返回错误。

### 错误到 gRPC 状态：Aborted 只来自 Flush

`ErrWriteOperationToReadReplica` 是普通的 sentinel 错误，不是自动带有 gRPC 状态码的类型。`handler/grpc/flush.go` 的 `Flush` 在 `RegenerateIndexes` 返回该错误时显式转成 `status.WrapWithAborted("Flush API aborted due to agent is read only", ...)`，并且对 `ErrFlushingIsInProgress` 也转成 Aborted；其余错误转 Internal。而 `CreateIndex` 的 handler 在 `switch` 里识别的是 `ErrUncommittedIndexNotFound`、`ErrFlushingIsInProgress`、`context.Canceled`、`context.DeadlineExceeded`，不列 `ErrWriteOperationToReadReplica`，于是落入 `default` 分支 `WrapWithInternal`。`SaveIndex` 的 handler 不分类，拿到 err 就 `WrapWithInternal`。`CreateAndSaveIndex` 的 handler 也不特判只读，落到 default 或是从 `SaveIndex` 的 Internal 出来。`Upsert` 在 handler 层经 `status.ParseError` 解析被包装的错误码。`errhandler.HandleError` 只记录 span 并返回原错误，不做二次分类（其注释明确说分类由调用方负责）。要特别说清的一点是：在只读副本上，`CreateIndex` 与 `SaveIndex` 返回给调用方的仍是标准 gRPC `Internal`，消息里包含专门写出的 “read only” 只出现在 `Flush` 的包装里；而上层的 `Upsert` 通过 `Exists` 判断是 update 还是 insert，两个底层服务方法都不检查 `isReadReplica`，所以它不会得到这个 sentinel。`StatusCode` 的差异属于 handler 设计，不是 `ErrWriteOperationToReadReplica` 自身会自动变成某种错误码。

<figure class="wiki-viz" data-viz="vald-readreplica-matrix" data-kind="matrix-grid" data-title="写类 RPC 在只读副本上的行为矩阵：只有三个控制动作被拒"></figure>

## 数据结构长什么样

### 只读标志与检查点表

`ngt` 结构体有布尔字段 `isReadReplica`，由 `WithIsReadReplica(isReadReplica bool)` 选项设置；`newNGT` 初始化时字段为零值，随后在构造末尾的 `defaultOptions` 与传入 `opts` 中应用选项。`usecase/agentd.go` 的 `New` 把 `cfg.NGT.IsReadReplica` 传给这个选项。在 `internal/config/ngt.go`，JSON/YAML 键是 `is_readreplica`，YAML 标签写作 `yaml:"is_readreplica"`，JSON 则是 `json:"is_readreplica"`。它只在这一个服务对象内部生效，不写回配置，也没有运行时切换开关，构造时定下来后整个生命周期不变。

```text
service/ngt.go 中对 isReadReplica 的全部判断：
  Start(ctx)                  true → 不启动自动索引 ticker，直接 return nil
  RegenerateIndexes(ctx)      首行 true → ErrWriteOperationToReadReplica
  CreateIndex(ctx, pool)      switch 第一项 true → ErrWriteOperationToReadReplica
  saveIndex(ctx)              首行 true → ErrWriteOperationToReadReplica（早于代次去重）
  Close(ctx)                  有 path 时若 true，跳过收尾 CreateIndex/SaveIndex

没有该检查的方法（节选）：
  Insert / InsertMultiple / Update / UpdateMultiple / Upsert(handler) / Delete / DeleteMultiple
  UpdateTimestamp、searchWithCore、linearSearchWithCore、Exists、GetObject、UUIDs

gRPC 包装（handler 自己负责）：
  Flush → WrapWithAborted("agent is read only")
  CreateIndex / CreateAndSaveIndex → default → WrapWithInternal
  SaveIndex → WrapWithInternal
  Upsert → ParseError(Update/Insert 已包装的错误)
```

### Start 与 Close 同样有只读判断

`saveIndex` 的检查是 `if n.isReadReplica { return errors.ErrWriteOperationToReadReplica }`，它优先于 `nocie` 与 `lastNocie` 的比较，因此只读副本即使没有新代次也会报错而非 nil。`Start` 与 `Close` 则不是在报错，而是在只读副本上跳过本应由它们兑现的后台索引与收尾保存；这三类行为合在一起说明只读标志在服务对象边界上覆盖的是控制类路径，不是每个写请求。并且所有检查都直接读这个布尔字段，没有专门的接口或装饰器集中审查，新增写入方法时容易漏掉一处。

`isReadReplica` 与三个原子布尔标志 `flushing`、`indexing`、`saving` 是不同概念。`IsFlushing()` 在清场期间为真，检查它的写入入口（如 `Insert`、`Update`、`Delete`）会返回 `ErrFlushingIsInProgress`；而只读副本既不进入清场，也不会在 `RegenerateIndexes` 里碰到 `IsFlushing` 分支（只读检查在前）。`indexing` 为真时搜索返回 `ErrCreateIndexingIsInProgress`。另外 `enableCopyOnWrite` 只影响保存的目录切换。读只读副本的状态时不要把“只读”与“正在清场”混成一个拒写来源；它们走不同错误，且包装也不同。

### 网关侧的错因汇总结构

要理解为什么“某个只读副本返回错误”不一定让客户端看到错误，须看网关的三种扇出方式。`gateway.DoMulti` 依据 `num` 选出至多 `num` 个目标地址（`limitInt := min(max(num, 0), len(addrs))`），按轮转偏移并发调用回调；如果调用数不足，会对剩余地址按顺序补调。`gRPC` 的 LB handler 在回调里把每个 target 的错误写入本地的 `errByTarget`/`ferr` map，或把回调返回 nil、把错误记到 slice。`Insert` 的 handler 用 `DoMulti(ctx, s.replica, ...)`，成功后汇成 `ce`；`Update` 的 `broadcastUpdate` 用 `BroadCast(WRITE)` 对全部目标广播并收集 `ferr`；`RemoveByTimestamp` 也用 `BroadCast(WRITE)` 广播，但把除 NotFound 之外的错误直接 `errors.Join` 进 `errs`。Multi 系列经 `multiWrite` 对每项调用单项 handler，用 `eg` 并发收集每项的错误再 `Join` 在一起。这些各自独立的错误容器决定了最后返回值：同一只读副本的错误在一个容器里可能被忽略，在另一个里却会让整个请求失败。读结构时还要记住，`GetAgentCount(ctx)` 返回已注册地址数，`replica` 与它不总相等，因此 `Insert` 判断不足副本时的告警条件也会用这两个值比较。

<figure class="wiki-viz" data-viz="vald-readreplica-guard-map" data-kind="flow-chart" data-title="守卫位置：service 入口还是 handler"></figure>

## 怎么实现的

### 配置从 usecase 传到 service

`ngt/usecase/agentd.go` 的 `New(cfg *config.Data)` 收集 `service.Option` 列表：`WithErrGroup`、`WithEnableInMemoryMode`、`WithIndexPath`、各类时长与阈值选项，以及 `WithCopyOnWrite(cfg.NGT.EnableCopyOnWrite)` 和 `WithIsReadReplica(cfg.NGT.IsReadReplica)`。这些选项传入 `service.New(cfg.NGT, serviceOpts...)`，最终到 `newNGT` 里逐项执行。`internal/config/ngt.go` 的 `NGT` 结构体声明 `IsReadReplica bool` 的 JSON/YAML 标签，默认零值 false。因此只读副本是启动期配置，不支持通过 RPC 翻转；改它需要重新构造服务或进程重启。

### Start 与 Close 的只读特判

`Start(ctx)` 开头若 `n.dcd`（自动索引关闭的等价状态）为真就返回 nil；接着若 `n.isReadReplica` 也返回 nil。所以只读副本不会启动定时 `CreateIndex`、`CreateAndSaveIndex`、`SaveIndex` 的后台循环。`Close(ctx)` 有两个 defer 用来关闭对应资源：先尝试 `n.core.Close()`，再 `n.kvs.Close()` 并把 kvs 关闭错误并入返回值。若 `len(n.path) != 0` 且 `isReadReplica` 为真，它跳过 `waitForInflightIndexing`、`CreateIndex` 与 `SaveIndex` 这三步，直接返回。也就是说，只读副本退出时不做收尾保存；它不会主动创建新索引文件。内存模式下的关闭路径同样只走关闭资源，不进行只读判断。

### CreateIndex 的入口拒绝

`CreateIndex(ctx, poolSize)` 的 `switch` 里第一项 `case n.isReadReplica` 直接返回 `ErrWriteOperationToReadReplica`，在 `IsFlushing()`、检查队列是否为空之前。因此即使没有待索引的向量，只读副本也报只读错误，而不是 `ErrUncommittedIndexNotFound`；即使正在清场也会先报只读错误。它的 handler 在 `pkg/agent/core/ngt/handler/grpc/index.go`：错误分类里的 `switch` 判断是否有 `ErrUncommittedIndexNotFound`、`ErrFlushingIsInProgress`、`context.Canceled`、`context.DeadlineExceeded`，都不匹配时 `default` 分支用 `status.WrapWithInternal` 构造错误并记日志，返回 `errhandler.HandleError(span, codes.Internal, err)`。所以客户端用 `status.FromError` 读到的是 Internal，而不是 Aborted。`CreateAndSaveIndex` 的 handler 同样只有 default 来承接，其底层先调 `CreateIndex` 收到只读错误后直接交给它。

### SaveIndex 的入口拒绝与 handler

导出的 `SaveIndex(ctx)` 如果 `inMem` 为真直接返回 nil；否则转调私有 `saveIndex`。私有函数首行即检查只读副本，在 `nocie`、`lastNocie` 比较之前。这一点很重要：只读副本上即使队列为空且 `lastNocie` 与 `nocie` 相等，也会得到只读错误而不是 nil，因为检查在去重之前。handler `SaveIndex` 于 `handler/grpc/index.go`：调用 `s.ngt.SaveIndex(ctx)`，err 非空则记日志，并无条件 `status.WrapWithInternal("SaveIndex API failed to save indices", ...)`，最后 `HandleError(..., codes.Internal, err)`。这里没有把只读错误转成 Aborted 的分支。

### RegenerateIndexes 与 Flush handler

`RegenerateIndexes(ctx)` 第一行即判断 `isReadReplica` 并返回 `ErrWriteOperationToReadReplica`，早于 `IsFlushing()` 检查一步。`handler/grpc/flush.go` 的 `Flush` 里错误分类有两层：先看是否 `ErrFlushingIsInProgress`，再看是否 `ErrWriteOperationToReadReplica`，两个分支各自 `status.WrapWithAborted`，同时记录 span 状态 `trace.StatusCodeAborted`。这让 Flush 是专门的一个：只有它把只读错误映射为 Aborted。

### 写入路径：只检查 IsFlushing

`Insert` 在 `service/ngt.go` 的入口检查 `n.IsFlushing()`；`InsertWithTime` 走 `InsertWithConfig`，同样先看 `IsFlushing`，再补默认时间戳并 `insert`；`insert` 自己不做只读检查。`InsertMultipleWithConfig` 也检查 `IsFlushing` 后批量 `insertMultiple`，后者对每个 uuid 调 `insert`。`Update` 与 `UpdateWithTime` 检查 `IsFlushing`，`update` 内先 `readyForUpdate`（量维度、判断现有向量是否变化），再 `delete(uuid, t, true)` 然后 `insert`。`UpdateMultiple` 同理。`Delete`、`DeleteWithTime`、`DeleteMultiple`、`DeleteMultipleWithTime` 走 `delete`/`deleteMultiple`，同样只看 `IsFlushing` 和存在性。`UpdateTimestamp` 检查 `IsFlushing` 后调 `memstore.UpdateTimestamp`。`Upsert` 是 handler 层的组合：`Exists` 后选择 `updateValidated` 或 `insertValidated`，两条都只调上述服务方法。结论是：handler 层的这些方法不会因为 `isReadReplica` 而提前报错；它们会继续走校验、入队，和在可写副本上一样。

### handler 对只读 sentinel 的包装各自为政

`Insert` 的 `insertValidated` 判断 `ErrFlushingIsInProgress`（转 Aborted）、`ErrUUIDAlreadyExists`（转 AlreadyExists）、`ErrUUIDNotFound`（InvalidArgument），其它错误走 `WrapWithInternal`；它没有只读专属分支。`Update` 的 `updateValidated` 判断 Flushing、NotFound、InvalidArgument、AlreadyExists，其余 `WrapWithInternal`。`Remove` 的 `removeValidated` 类似。`Upsert` 用 `status.ParseError(err, codes.Internal, ...)`，把下层已包装好的错误的状态码再解析出来。因为只读副本在写入路径本来就到不了只读错误，这些分支的 absence 是当前版本的现状；从源码看，若只读服务出错也只会进入它们的 default/ParseError 逻辑，仍有 internal 状态。这条观察用于理解错误的传播，不是承诺未来行为。

### SaveIndex 与 datastore 服务之间的具体路径

在只读副本上调用私有 `saveIndex` 时，早退发生在 `WithIsReadReplica` 的同一对象上。`copyNGT` 与 `WithCopyOnWrite` 不会改变 `isReadReplica` 字段。`RegenerateIndexes` 清场成功后会 `newNGT(n.cfg, n.opts...)` 并 `copyNGT(nn)`，路径等字段被拷回；只读副本根本不会被清场成功，所以无需担心清场后该字段被覆盖。`SaveIndex` 的只读拒绝对 `CreateAndSaveIndex` 也有效：后者先 `CreateIndex`，如果只读错误被 `errors.IsNot(..., ErrUncommittedIndexNotFound, context.Canceled, context.DeadlineExceeded)` 判定为“不是这些豁免错误”，它直接返回该错误，不会再调用 `SaveIndex`。

### 网关 Insert：DoMulti 满足副本数便成功

网关 LB 的 `Insert` handler：校验 uuid 与向量维度、需要时做存在性检查；随后构造带时间戳的新请求（`SkipStrictExistCheck: true`），调用 `s.gateway.DoMulti(ctx, s.replica, 回调)`。回调中，agent 返回的错误除 `AlreadyExists` 外（包括 `Internal`）都被 `status.ParseError` 解析，`ins.errByTarget[target] = err`，然后返回 err；`AlreadyExists` 的 target 被记入位置并从 `errByTarget` 删除。`DoMulti` 把 `s.replica` 当作要满足的副本数：成功调用达到该数就不再继续；失败的调用重新参加第二阶段的顺序补调。调用返回后，`errs := errors.JoinMap(ins.errByTarget)`；如果 `len(ins.locs) == 0` 且有错误则返回 `errs`；如果有成功的位置，则只通过 `warnPartialWrite` 记录部分写警告，返回成功位置（`ce`）。因此只读副本若是被选中的目标且报错，只要其它可写副本达到 `s.replica`，客户端不会看到该错误；`warnPartialWrite` 会记警告与指标。

### 网关 Update：broadcastUpdate 与 partialBroadCastResult

`broadcastUpdate` 用 `s.gateway.BroadCast(ctx, service.WRITE, ...)` 广播给所有 agent。回调里 `callErr` 解析出 gRPC status：如果状态码不在 `{AlreadyExists, Canceled, DeadlineExceeded, InvalidArgument, NotFound, OK, Unimplemented}` 之中，则把它记到 `ferr[target]` 并返回 error；`AlreadyExists` 单独计入位置并清掉该 target 的 ferr。回调返回后调用 `s.partialBroadCastResult(ctx, rpcName, uuid, err, updated+aeCount, ferr)`：若 `err` 是 `errGRPCClientConnNotFoundStar` 或 `ctx.Err() != nil` 则返回 `err`（致命）；否则 `ferrs := errors.JoinMap(ferr)`，如果 `succeeded == 0` 则返回该 `ferrs`（若 `ferr` 无错而 Broadcast 有错则返回 Broadcast 的错误）；如果 `succeeded > 0` 则只 `warnPartialWrite` 并返回 nil。因此只读副本返回的某个错误码是否导致 Update 失败，取决于其状态码被包成什么、其它 agent 是否成功，以及是否触发致命错误。

### Multi 系列与 RemoveByTimestamp

`Update` 与 `Insert` 的 Multi 变体都走 `handler/grpc/handler.go` 中的 `multiWrite` 辅助：它用有界并发的 errgroup 对每个请求调用 `fn`（单项 handler），每个 `rerr` 都 `errList = append(errList, rerr)`，全部完成后 `errs = errors.Join(errList...)`。只读副本的拒绝若被包含，会作为一项错误进入整个 Join，导致 Multi 调用错误。`RemoveByTimestamp` 走 `BroadCast(WRITE)`，回调里除了 `NotFound` 外的错误都被 `errors.Join` 到 `errs`，最后 `if errs != nil` 返回汇总错误；因此只读副本的拒绝会让该 Broadcast 类请求失败。`Remove`、`MultiRemove` 的实现与此类似需按各自文件核对。`partialBroadCastResult` 与 Multi 的 `Join` 方式不同，是两种聚合哲学：单项广播可以容忍部分成功，多请求批处理会把每个失败项都回报。

<figure class="wiki-viz" data-viz="vald-readreplica-return-diff" data-kind="state-diff" data-title="同一写请求在可写与只读副本上的返回差异"></figure>

## 一次操作里数据怎么变

假设集群有两个 agent：A 是普通副本，B 配置为 `isReadReplica=true`。对 B 调 `CreateIndex`：请求经 gRPC 进入 LB 的 handler，先对参数校验再调用服务 `CreateIndex`；服务检查 `isReadReplica` 直接返回 `ErrWriteOperationToReadReplica`，没有入队、没有建图、没有改代次计数。handler 分类到 `default` 后 `WrapWithInternal`，客户端收到 `codes.Internal`。`SaveIndex` 的情形一致：服务在代次去重前返回 sentinel，handler 转成 Internal。`RegenerateIndexes` 与 `Flush` 情形不同：服务首行返回相同 sentinel，但 `Flush` handler 把它包装成 `codes.Aborted` 且 message 含 “agent is read only”。`CreateAndSaveIndex` 到达只读 B 时，在服务 `CreateIndex` 就已失败，经它自己的 handler 也变成 Internal，不会进入保存。`Close` 关闭 B 时因只读跳过收尾建索引/保存；`Start` 不启动自动循环。

再对 B 调 `Insert`：handler 校验通过后调用服务 `Insert`，服务只查 `IsFlushing()` 为 false，接着做 `Exists` 与维度校验，把向量推进 `n.vq.PushInsert`，返回成功。没有任何地方因只读拦住它；之后若在 B 上触发或等待自动索引，队列会被消费，`nocie` 增长。`Update`、`Delete`、`UpdateTimestamp` 顺着各自验证、`n.vq` 入队、`memstore` 更新路径同样不会报 `ErrWriteOperationToReadReplica`。`Upsert` 由 handler 判断是 update 还是 insert，两者都没有只读守卫。因此读源码后分出状态：三个控制入口（`CreateIndex`、`SaveIndex`、`RegenerateIndexes`）在 service 被拒，写入类（`Insert`/`Update`/`Upsert`/`Remove`）没有被拒。

网关世界更复杂：对 B 和新副本组成的集群调用 LB 的 `Insert`，若 `s.replica` 为 1 且第一次选到 A 成功，`DoMulti` 已满足，B 根本不会被调用或即使被调用失败也只记日志，客户端成功。若首次选到 B，B 其实成功。若 B 因其原因报 Internal，`errByTarget[B]` 记录错误，`DoMulti` 可能转向 A 补调；只要 `ins.locs` 非空，返回值仍是成功，只是 `warnPartialWrite` 打日志。对 `RemoveByTimestamp` 的广播，若 A 与 B 都收到请求，B 的 `Internal` 会被 Join 进 `errs`，最终使整个调用返回错误。`broadcastUpdate` 则看 B 错误被解析成哪个码：如果属于 `AlreadyExists`、`NotFound` 等豁免列表就不记入 `ferr`，否则记入；若 A 成功（`succeeded > 0`）则仍返回成功，否则返回 `ferrs`。

<figure class="wiki-viz" data-viz="vald-readreplica-return" data-kind="flow-chart" data-title="网关汇总：成功数满足 replica 时失败只记告警"></figure>
客户端最终看到什么，取决于网关如何汇总各个副本的返回。先看 `Insert`：`s.gateway.DoMulti(ctx, s.replica, cb)` 返回后，`ins.errByTarget` 只用于告警和日志；只要 `ins.locs` 非空，`Insert` 就把位置排序拼接成 `ce.Name` 返回成功。再看 `RemoveByTimestamp`：`BroadCast(WRITE)` 对每个目标调一次回调，回调遇到非 NotFound 的错误就 `errs = errors.Join(errs, err)` 并返回 nil；最后只要 `errs` 非空就返回汇总错误，因此错误保留在最终响应里。再看 `broadcastUpdate`：只对状态码不在豁免集合里的错误记入 `ferr`，然后由 `partialBroadCastResult` 判断，如果 `ferr` 里有错误且没有任何目标成功，返回这些错误；只要有一个成功，就记一条告警并返回 nil。对 `Update` 来说，B 的拒绝若被包成 `Internal`，不在豁免集合，会被计入 `ferr`；若 A 成功，客户端看不到失败。Multi 系列用 `multiWrite` 把每个失败项都 Join 进 `errList`，因而会失败。把这几组对比着看，同一只读副本的错误最终是成功还是失败，不只取决于有没有检查，还取决于客户端调用的是哪个网关方法。

## 关键取舍

- **只守卫控制入口，而非每个写方法**：三个控制入口（`CreateIndex`、`SaveIndex`、`RegenerateIndexes`）在 service 检查只读；写入队列的 `Insert`、`Update`、`Upsert`、`Remove` 没有这层检查。如果部署上依赖只读副本保障数据一致，不能仅靠打开配置项；需要在网关层限制写入目标或在更上层拒写。
- **Aborted 不是统一约定**：Flush 单独把 `ErrWriteOperationToReadReplica` 转成 Aborted，其他控制调用的 handler 把它当普通错误包成 Internal。客户端对同一只读节点做不同控制调用会收到不同状态码。
- **服务层早退优先于其它校验**：`CreateIndex`、`RegenerateIndexes` 把只读检查放在清场与队列检查前；因此只读副本的报错不会与空队列、正在清场混淆。`saveIndex` 的检查也在代次去重前。
- **网关汇总按 RPC 类型各自处理**：`Insert`/`Update` 预处理部分失败、`RemoveByTimestamp` 致命汇总、Multi 每项收集后 `errors.Join`。同一个只读节点上的错误会因不同网关路径而对客户端产生不同结果。

## 边界与常见误解

1. **“所有写操作在只读副本上都直接返回错误”不成立**：按当前源码，被拒的只有 `CreateIndex`、`SaveIndex`、`RegenerateIndexes`（`Flush`）。`Insert`、`InsertMultiple`、`Update`、`UpdateMultiple`、`UpdateTimestamp`、`Delete`、`DeleteMultiple` 及 `Upsert` 组合均没有任何只读检查；它们会正常走校验并入队/更新。
2. **“只读副本上写请求都返回 Aborted”不成立**：只有 `handler/grpc/flush.go` 把 `ErrWriteOperationToReadReplica` 包成 Aborted。`CreateIndex` 与 `SaveIndex` 的 handler 将其包成 Internal；`CreateAndSaveIndex` 同样走 Internal。此时按状态做重试或统计要考虑方法。
3. **“read replica 是运行时开关”不成立**：`isReadReplica` 在构造时由 `WithIsReadReplica(cfg.NGT.IsReadReplica)` 设定，没有 RPC 修改它。它还影响 `Start`（不启动自动索引 ticker）与 `Close`（跳过收尾保存），不只是一个写入口判断。
4. **“网关会把只读节点的失败汇总到结果里”依方法而异**：`Insert` 经 `DoMulti` 只要 `ins.locs` 非空就返回成功，只整理 `warnPartialWrite` 告警；`Update` 经 `broadcastUpdate` 在 `succeeded>0` 时也只告警；`RemoveByTimestamp` 会把错误 Join 进 errs 并返回；Multi 系列用 errgroup 收集每个失败后 Join。
5. **只读拒绝早于 Flushing 判断**：只读副本调 `CreateIndex` 时即使没有队列、或另一个 Flush 在运行，也先得到 `ErrWriteOperationToReadReplica`，这不代表它进入了清场保护。读错误信息时要分清是哪种拒绝，不要把只读错误误当作正在重建索引的暂时性错误重试。
6. **`Start` 跳过启动不意味着整个服务只读**：当 `isReadReplica` 为真时 `Start` 直接返回 nil，自动建索引循环不会运行；`Close` 也跳过收尾保存。但手动调用的方法并不都检查这个字段，handler 层也没有统一拦截，所以不能把启动阶段跳过自动循环理解为所有写入方法都不可调用。同样，配置项在运行时不会自动翻转，需要重新构造服务才能改变。

## 源码落点

- `pkg/agent/core/ngt/service/ngt.go`：`ngt` 字段 `isReadReplica`，`Start` 的只读早退，`RegenerateIndexes` 首行检查，`CreateIndex` 的 `switch` 首项，`saveIndex` 首行检查，`Close` 的只读特判；以及 `Insert`/`insert`、`Update`/`update`、`Delete`/`delete`、`UpdateTimestamp` 等未包含只读检查的路径。
- `pkg/agent/core/ngt/service/option.go`：`WithIsReadReplica`。
- `pkg/agent/core/ngt/handler/grpc/flush.go`：`Flush` 对 `ErrWriteOperationToReadReplica` 与 `ErrFlushingIsInProgress` 转 Aborted 的分类分支。
- `pkg/agent/core/ngt/handler/grpc/index.go`：`CreateIndex` / `SaveIndex` / `CreateAndSaveIndex` handler 的 error `switch` 与 Internal 包装。
- `pkg/agent/core/ngt/usecase/agentd.go`：`New` 把 `cfg.NGT.IsReadReplica` 传给 `service.WithIsReadReplica`。
- `pkg/gateway/lb/handler/grpc/insert.go`、`update.go`、`handler.go`、`remove.go` 与 `pkg/gateway/lb/service/gateway.go`：`DoMulti`/`BroadCast` 与 `warnPartialWrite`、`partialBroadCastResult`、`multiWrite` 的汇总逻辑。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`pkg/agent/core/ngt/service/ngt.go`、`pkg/agent/core/ngt/handler/grpc/flush.go` 与 `pkg/gateway/lb/handler/grpc/insert.go`。
- [Vald 官方文档](https://vald.vdaas.org/docs/)：read replica 配置与运维文档。
- [gRPC Go 状态码文档](https://grpc.io/docs/guides/status-codes/)：理解 Aborted 与 Internal 的不同。
- 同项目组件页：[Flush 与索引重建](f42-flush-and-regenerate.md)、[Copy-on-Write 切换与目录交换](f41-copy-on-write-switch.md)。

## 与主核 / AI 的关系

read replica 标志是 vald agent 服务层对请求是否承载某些写控制动作的开关，而不是向量检索引擎内部的一致性模型。它不改变 NGT 主核自身的检索算法，也不提供只读快照隔离。对于同时承担查询与写入的节点，同一份向量队列会接收写请求，而只读标志不会为它提供的查询路径做额外加速或一致性保证；因此部署上把它当作“运维可控的只读角色”是有局限的。
