---
project: vald
feature: save-index-job
title: save 索引保存作业：Job 逐 agent 触发 SaveIndex，agent 侧代数去重决定是否真写盘
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/save/service/indexer.go
    symbols: [Indexer, StartClient, Start, doSaveIndex]
  - path: pkg/index/job/save/service/options.go
    symbols: [defaultOpts, WithDiscoverer, WithSaveIndexingConcurrency, WithTargetAddrs]
  - path: pkg/index/job/save/usecase/save.go
    symbols: [New, run, Start, WithOnDiscoverFunc]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [SaveIndex, saveIndex, nocie, lastNocie, inMem, isReadReplica, IsIndexing, IsSaving, IsFlushing, moveAndSwitchSavedData]
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [SaveIndex, saveIndex, nocie, lastNocie, isTrained]
  - path: pkg/index/job/internal/targets/targets.go
    symbols: [Outcomes, New, Record, Err]
---

# save 索引保存作业：Job 逐 agent 触发 SaveIndex，agent 侧代数去重决定是否真写盘

## 先讲个场景

集群要停机维护，或者要发一个新版本。上线前运维想做一件事：把所有 agent 内存里已经建好的图，强制写进持久存储并上传一遍，确保重启后不用重新建图。他拉起一个 save job——一个独立的 K8s Job。Job 启动后从 discoverer 拿到所有 agent 地址，逐个发 `SaveIndex`，收尾汇总失败，退出。

这里有个反直觉的地方：Job 本身**不是搬运者**。它不读内存索引、不写文件、不碰对象存储。它只是对每个 agent 发一条"请你保存"的 RPC；真正判断"要不要写盘、写哪些文件、要不要上传"的是 agent 自己的 `saveIndex`。所以一次 save job 跑完，有些 agent 真的写了磁盘，有些 agent 几乎什么都没做——后者不是 Job 漏了，而是 agent 发现代数没变，把这次保存当成空转跳过了。

这个分工带来两个需要讲清楚的问题。第一，agent 侧凭什么判断"没新东西"？答案是 `nocie`（图重建的代数计数）与 `lastNocie`（上次已保存的代数）两个原子值：相等就直接返回，不等才写。第二，既然 agent 会去重，为什么停机前还要特意跑一次 save job 而不等 index-manager 的常规存索引 tick？因为常规 tick 只处理 `shouldSaveList` 里排过队的地址，而"保一手"要求全量覆盖——哪怕某个 agent 的队列状态因为并发被改动过，也要发一次。这一页把 Job 的扇出链路与 agent 的代数去重串起来讲。

## 一句话职责

`save` job 的 `Start` 用 `doSaveIndex` 把空 payload 的 `SaveIndex` 通过 `OrderedRangeConcurrent` 推给每个目标 agent，用 `targets.Outcomes` 汇总失败；agent 侧的 `saveIndex` 用 `lastNocie == nocie` 跳过空转、用 `Swap` 提前占位并在失败时回滚，只在代数变化时并发写 kvsdb/时间戳/无效键三份文件、保存索引与元数据、按需做 copy-on-write 切换。

## 机制是什么

### 它解决什么

**第一，把"全量落盘"从常驻调度里剥离出来。** index-manager 的存索引 tick 有普通档与强制档、有互斥锁、有 `shouldSaveList` 队列；save job 是独立的一次性进程，没有这些状态，拿到地址就对每个 agent 发一次 `SaveIndex`。它和 creation job 结构对称，只是 RPC 从 `CreateIndex` 换成 `SaveIndex`、没有 `PoolSize` 参数。剥离出来让"停机前保一手"不需要改 manager 的节奏参数。

**第二，把"发指令"与"执行"分开。** Job 的 RPC payload 是 `payload.Empty`——不带任何参数，特别是**没有 force 字段**。网上的一些说法把这页讲成"force 与非 force 两条 RPC 路径"，但源码里 agent 的 `SaveIndex` 就是无参数的。真正的"强制"来自 manager 侧 ticker 的 `force=true`：它让 manager 跳过队列、对所有地址发 RPC；一旦 RPC 到了 agent，agent 只按自己的代数状态决定是否真写。所以这个 Job 的"全量覆盖"是"对全量地址都发指令"，不是"对每个 agent 强制写盘"。

**第三，用账本修正客户端的吞错误行为。** 和 creation job 一样，`OrderedRangeConcurrent` 在并发模式下会吞掉跳过目标的错误，save job 同样用 `targets.Outcomes` 的 pending 映射在收尾补 `ErrGRPCClientConnNotFound`。没有这张账本，一个连接断开的 agent 会被错误地算作保存成功——停机前最怕的就是这种"以为存了其实没存"。

### 它不解决什么

- **不判断 agent 有没有新索引**。它不读代数、不查状态；`SaveIndex` 是否空转由 agent 决定。
- **不做重试**。单点失败进账本，收尾汇总；client backoff 可能对同一目标重跑回调，账本只留最后一次结果。
- **不上传备份**。sidecar 负责把索引目录打包上传到对象存储；save job 只让 agent 把图写到本地持久目录。
- **不保证跨 agent 的一致性快照**。三个 agent 的 `SaveIndex` 是逐地址推进的，彼此之间没有屏障；停机前要保持全局一致需要靠上层协议，不是这个 Job 提供的。

### 上下游是谁

- **上游**：K8s Job 拉起的独立二进制，`config.Data.Save` 段提供 discoverer 配置、并发度与可选 `TargetAddrs`。
- **下游**：agent 的 `SaveIndex` RPC；agent 侧 `saveIndex` 内部再调 `core.SaveIndexWithPath` 与各文件写入。
- **邻居**：creation job 与之结构对称；index-manager 的普通/强制存索引 tick 也走 agent 的 `SaveIndex`，但由 `shouldSaveList` 队列决定发给谁。

<figure class="wiki-viz" data-viz="vald-savejob-seq" data-kind="sequence-diagram" data-title="save job 逐个 agent 触发 SaveIndex，agent 内部决定要不要写盘"></figure>

## 数据结构长什么样

### `index` 与 functional option

save job 的 `index` 结构体只有四个字段：`client discoverer.Client`、`targetAddrs []string`、`concurrency int`——比 creation job 少了 `creationPoolSize`，因为保存不需要池大小。`Indexer` 接口同样是 `StartClient` 与 `Start` 两个方法。`defaultOpts` 只设一个默认值：`WithSaveIndexingConcurrency(1)`，并发度默认一。`WithDiscoverer` 是 critical option，缺失直接让 `New` 失败；`WithTargetAddrs` 可选覆盖。`New` 最后对 `targetAddrs` 做 `DistinctAddrs` 去重。

### usecase 的连接与地址反转

`run.New` 把 discoverer 客户端与 agent 客户端都接上同一个 errgroup，`starter.New` 挂 recover 拦截器。`WithOnDiscoverFunc` 回调把发现的地址原地反转，与 creation job 完全一致——日志里的地址顺序与 discoverer 原始顺序相反，这是排障时要知道的小细节。`Start` 建错误通道，启动 server 与 observability，`StartClient` 失败则 fail-fast；成功后把 `indexer.Start(ctx)` 交给 errgroup，并在 goroutine 的 defer 里给自身发 `SIGTERM` 退出。

### agent 侧的代数状态：`nocie` 与 `lastNocie`

NGT agent 的 `ngt` 结构体里有 `nocie atomic.Uint64` 与 `lastNocie atomic.Uint64`。`nocie` 是图每次重建后累加的代数，`lastNocie` 是上次成功保存的代数。`saveIndex` 开头 `nocie := n.nocie.Load()`，若 `n.lastNocie.Load() == nocie` 就直接返回 nil——这就是空转保存几乎免费的原因：一次原子加载加一次比较，没有锁、没有分配、没有文件 IO。Faiss agent 的 `faiss` 结构体也有同名两字段，判定里还多一个 `!f.isTrained.Load()`：没训练过的索引即使代数不同也跳过。

代数只在图真正重建时推进：NGT 的 `createIndexLocked` 在合并删除与插入Phase之后累加 `nocie`，所以一次 SaveIndex 是否值得写，完全取决于"上次保存之后有没有再建过图"。这个设计把"脏标记"压缩成了一个单调计数器：不需要逐向量跟踪哪些变了，只要比较一个数就知道整代索引是否需要落盘。它的代价是粒度很粗——只要建过一次图，哪怕只多了一条向量，也要整份重写；但换来的是判断成本恒定，且并发保存可以用一次 `Swap` 去重。

### 三份文件与元数据

真正写盘时，`saveIndex` 并发写三份东西：kvsdb 文件（uuid→id 的 gob 映射）、kvs 时间戳文件（uuid→ts 的 gob 映射，可选）、invalid-kvsdb 文件（无效键映射，非空才写）；再调 `core.SaveIndexWithPath(path)` 让 NGT/Faiss 核心写自己的索引文件；最后用 `metadata.Store` 写元数据文件，其中 `IndexCount` 取自快照出的 `kvsLen` 而不是 `kvs.Len()`——注释写得很清楚，这是为了保证元数据里的数量与实际写进 kvsdb 的映射条数一致。copy-on-write 开启时，路径取 `tmpPath`，写完再 `moveAndSwitchSavedData` 原子切换。

这三份文件各有用途：kvsdb 映射回答"这个 uuid 对应图里的哪个 id"，时间戳映射记录每个 id 的最新写入时间以支持增量删除的最新者胜，invalid-kvsdb 则保存被标记无效但还没清理的键。写元数据之所以放在最后，是因为它是"这一代已经完整落盘"的声明——如果前面任一步失败，元数据不会更新，重启后 agent 会按旧代次重新建图，而不是相信一份半成品。`nopvq` 计数也在成功后才扣减，语义与元数据一致：只有完整保存完成，未保存的队列计数才清零。

<figure class="wiki-viz" data-viz="vald-savejob-diff" data-kind="state-diff" data-title="保存前后 agent 侧 lastNocie 与磁盘文件的差异"></figure>

## 怎么实现的

### 第一步：Job 启动与地址选择

`run.Start` 先启动 observability 与 server，调 `indexer.StartClient(ctx)`；失败则 `close(ech)` 返回错误，不进入保存。成功后 goroutine 跑 `indexer.Start`。`doSaveIndex` 先 `targetAddrs := idx.client.GetAddrs(ctx)`，若配置了 `idx.targetAddrs` 则对每个地址显式 `Connect`（连不上直接 `return err`），再把目标覆盖成配置地址；打一条 `target agent addrs` 日志后 `outcomes := targets.New(targetAddrs)` 建账本。

### 第二步：扇出与 RPC

`OrderedRangeConcurrent(ctx, targetAddrs, idx.concurrency, callback)` 是唯一的扇出调用。回调里 `agent.NewAgentClient(conn)` 造客户端，调 `fn`，而 `fn` 就是 `Start` 传入的闭包：`ac.SaveIndex(ctx, &payload.Empty{}, copts...)`。**payload 是空的**，没有任何 force 标志——这是理解整页的关键事实。并发度默认一时走 `OrderedRange` 顺序路径。

### 第三步：回调内的错误分类

回调用 `defer func() { outcomes.Record(target, err) }()` 记账。`context.Canceled` 与 `context.DeadlineExceeded` 都包成 Canceled（attrs 分别标 Cancelled/DeadlineExceeded），`ErrGRPCClientConnNotFound("*")` 包成 Internal，`ErrTargetNotFound` 包成 InvalidArgument。与 creation job 不同的是，**save job 没有 `FailedPrecondition` 跳过分支**：任何 gRPC 错误走到 `status.ParseError` 定型后都 `return err`，进账本。唯一"算成功"的情况是 RPC 本身返回 nil，包括 agent 侧因代数相同而空转的那次。

### 第四步：收尾汇总

`OrderedRangeConcurrent` 返回后 `return outcomes.Err(err)`：客户端整体错误、每个目标的最后一次失败、客户端说成功却没跑回调的目标（补 `ErrGRPCClientConnNotFound`）合成一条。`Start` 按 `ErrGRPCClientConnNotFound("*")`、`ErrGRPCTargetAddrNotFound`、其他三类包装错误并记日志与 span。usecase 的 goroutine 收到错误后发 SIGTERM 退出。

### 第五步：agent 侧的空转判定与占位

agent 的 `SaveIndex` 先看 `inMem`：为真直接 return nil——纯内存模式不落盘。否则进 `saveIndex`：先查 `isReadReplica`，只读副本拒绝写操作；再比 `lastNocie == nocie`，相等直接返回。不相等时 `prev := n.lastNocie.Swap(nocie)` 先把当前代数标记为"已保存"，让并发的保存请求去重；同时挂一个 defer，若最终 `err != nil` 则 `CompareAndSwap(nocie, prev)` 回滚——注释写明，不回滚的话这次失败会让之后所有 SaveIndex 一直跳过，直到下次 CreateIndex，那代索引就永远存不上。这个"先占位、失败回滚"的细节是 agent 侧最值得学的部分。

### 第六步：等状态、写三份文件、切目录

占位后先等 `IsIndexing() || IsSaving() || IsFlushing()` 全部为假：flushing 期间直接返回 `ErrFlushingIsInProgress`，其余情况每秒 `Gosched` 让出并检查 ctx。然后 `saving.Store(true)`（defer 复位）、`removeInvalidIndex` 清理无效键。取 kvsdb 快照时用 `context.WithoutCancel(ectx)`——注释解释 `kvs.Range` 遇取消会静默提前停，而后面的文件是按这份快照截断重写的，部分快照会把截断的映射持久化。随后并发写 kvsdb 映射、时间戳映射、invalid-kvsdb 三个 gob 文件并 `f.Sync()`，再 `core.SaveIndexWithPath(path)` 保存索引本体，`metadata.Store` 写元数据，最后 `moveAndSwitchSavedData` 做 copy-on-write 切换。成功后 `nopvq.Add(-beforeNopvq)` 扣减保存前记下的未保存队列计数，可选导出指标。

<figure class="wiki-viz" data-viz="vald-savejob-force-flow" data-kind="flow-chart" data-title="manager 全量覆盖与 agent 代数去重两条路径的分叉"></figure>

## 一次操作里数据怎么变

设三个 agent：A 的 `nocie=7`、`lastNocie=6`（建过新图没存），B 的 `nocie=6`、`lastNocie=6`（没新东西），C 的 `nocie=7`、`lastNocie=7`（最近已存过）。运维拉起 save job，`Concurrency=1`、无 `TargetAddrs`。

1. **启动**：`StartClient` 建好 discoverer 连接池，错误通道建立；`Start` 被交给 errgroup。
2. **发现**：`GetAddrs` 返回三个地址，`WithOnDiscoverFunc` 反转顺序，`DistinctAddrs` 去重，`targets.New` 把三地址标 pending。
3. **保存 A**：Job 发 `SaveIndex(&payload.Empty{})`。A 的 `inMem=false`，`nocie=7` 与 `lastNocie=6` 不等，`Swap(7)` 返回 6 并占位，等 indexing/saving/flushing 结束后写三份 gob 文件、保存索引、写元数据、切换目录，`lastNocie` 落在 7，回 nil。账本 `Record(A,nil)`。
4. **保存 B**：Job 发同样的空 RPC。B 的 `nocie=6` 与 `lastNocie=6` 相等，`saveIndex` 直接 return nil——一次原子加载加比较，零文件 IO。账本 `Record(B,nil)`，B 被算成功，但它什么都没写。
5. **保存 C**：`nocie=7`、`lastNocie=7` 也相等，同样空转；或者 C 恰好在保存前又建了一次图使 `nocie=8`，那它会真写一次并把 `lastNocie` 推到 8。
6. **收尾**：三个 RPC 都成功，`outcomes.Err(nil)` 返回 nil，Job 以成功状态退出并给自己发 SIGTERM。运维看到 Job 成功，但只有 A 真正写了盘——这正是"agent 内部再决定"的含义。

再看失败变体：若 A 的 `core.SaveIndexWithPath` 失败，`eg.Wait()` 返回错误，`saveIndex` 的 defer 把 `lastNocie` 从 7 回滚到 6，RPC 返回错误，账本 `Record(A,err)`；Job 收尾汇总这条错误，非零退出。下一次 save job 再来时，A 的代数仍不等，会重写一遍——回滚保证了失败的保存不会被误记为已完成。若 C 没有连接池、回调没跑，pending 里留着 C，`Err(nil)` 补 `ErrGRPCClientConnNotFound(C)`。

若 A 在保存过程中正好被一次 `CreateIndex` 撞上，`saveIndex` 的等待循环会发现 `IsIndexing()` 为真，每秒让出一次直到建图结束；若代数在等待期间又涨到 8，这次保存写的是请求进来时快照的 `nocie=7` 那一代，下一轮 job 会看到 `lastNocie=7`、`nocie=8` 再把第 8 代写走。代数在这里是"这次保存负责哪一代"的边界，而不是"写当前最新代数"的承诺。

每个 gob 文件写完都 `f.Sync()`，确保数据真正落到存储而不是停在页缓存里。`kvs.Range` 在快照阶段用 `context.WithoutCancel(ectx)`，注释解释道：`kvs.Range` 遇到取消会静默提前停，而后面的文件是按这份快照截断重写的，部分快照会把一份截断的 uuid→id 映射持久化——所以快照必须完整跑完，哪怕 ctx 已经取消。`kvsLen` 取自这份快照的映射长度，元数据里的 `IndexCount` 因此与实际写进 kvsdb 的条数一致。

若最后一次 `core.SaveIndexWithPath` 失败，`eg.Wait()` 返回错误，`lastNocie` 的 defer 回滚，元数据不会被写入（它在 `eg.Wait()` 之后才执行），copy-on-write 切换也不会发生。这个顺序保证了失败时不会留下"元数据说成功、索引文件却没写完"的混合状态。

## 关键取舍

**全量发指令，而非强制写盘。** Job 对所有地址发 `SaveIndex`，但 agent 用代数去重把空转挡在写盘之前。这个分层让"全量覆盖"与"避免重复 IO"同时成立：管理层不需要知道哪些 agent 有新索引，执行层用一次原子比较就能决定。代价是 Job 的成功退出不代表每个 agent 都写了盘——运维若把"Job 成功"当成"全部落盘"就误读了。

**先占位再回滚，而不是成功后才置位。** 若等保存成功才写 `lastNocie`，两个并发 SaveIndex 会同时通过代数检查、同时写盘。提前 `Swap` 把这次代数占住，后到的请求看到相等就跳过；失败时 `CompareAndSwap` 回滚，让后续请求还能重试。这是用原子操作实现"恰好一次写入"的经典手法，注释也把不回滚的后果写得很清楚。

**默认顺序执行。** `WithSaveIndexingConcurrency(1)` 让保存逐个 agent 推进，避免几十个 agent 同时 fsync 打爆磁盘。要提速可以调大并发，但那时写盘 IO 会叠在一起。

**覆盖地址显式连接，失败即退出。** `TargetAddrs` 让运维只保存指定分片，但绕过了发现机制；连不上就 `return err`，而不是继续跑一堆连接错误。

## 边界与常见误解

- **误以为 RPC 带 force 参数**。agent 的 `SaveIndex` 请求是 `payload.Empty`，没有任何 force 字段。"强制"来自 manager 侧 ticker 的 `force=true`（见 f20），它决定"给谁发"，不决定"agent 怎么写"。
- **误以为 Job 成功等于每个 agent 都写了盘**。代数相等的 agent 会空转返回 nil，Job 照样记成功。要看谁真写了，得看 agent 日志里的 `save index operation started`。
- **误以为保存失败会保留 `lastNocie` 的新值**。源码在 `err != nil` 时 `CompareAndSwap(nocie, prev)` 回滚，否则后续保存会一直跳过，那代索引永远存不上。
- **误以为 save job 也做备份上传**。上传是 sidecar 的事；save job 只让 agent 写本地持久目录。
- **误以为只读副本也能保存**。NGT 的 `saveIndex` 开头查 `isReadReplica`，命中返回 `ErrWriteOperationToReadReplica`。
- **边界：`inMem` 模式直接返回**。纯内存 agent 的 `SaveIndex` 什么都不做，Job 仍记成功。
- **边界：Faiss 多一道训练判定**。Faiss 的 `saveIndex` 在代数相等之外还查 `isTrained`，没训练过的索引跳过保存。
- **边界：flushing 期间不等待**。NGT 在等状态时若发现 `IsFlushing()` 为真，直接返回 `ErrFlushingIsInProgress`，而不是继续等——flushing 正在搬数据，此时保存会拿到不一致快照。Faiss 没有这道检查，它只等 `IsIndexing()` 与 `IsSaving()`。
- **边界：kvs.Range 用 WithoutCancel**。快照必须完整跑完，否则按快照截断重写的 kvsdb 文件会持久化一份截断的映射；这是"宁可无视取消也要写完"的特殊处理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/save/service/indexer.go` | `Start` / `doSaveIndex` | 构造空 payload 的 RPC 闭包、选目标、扇出与分类 |
| `pkg/index/job/save/service/options.go` | `defaultOpts` / `WithSaveIndexingConcurrency` | 默认并发度一与参数校验 |
| `pkg/index/job/save/usecase/save.go` | `run.Start` / `WithOnDiscoverFunc` | 启动客户端、反转地址、跑完发 SIGTERM |
| `pkg/agent/core/ngt/service/ngt.go` | `saveIndex` / `nocie` / `lastNocie` | 代数去重、占位回滚、写三份文件与元数据 |
| `pkg/agent/core/faiss/service/faiss.go` | `saveIndex` / `isTrained` | Faiss 侧多一道训练判定的保存路径 |
| `pkg/index/job/internal/targets/targets.go` | `Outcomes` / `Err` | 逐地址账本与收尾汇总 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Agent SaveIndex](https://vald.vdaas.org/docs/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
- [Go sync/atomic 文档](https://pkg.go.dev/sync/atomic)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"发指令与做决策分层"。** save job 只说"请你保存"，agent 用代数比较决定要不要真写。主核的后台刷盘任务也可以照这个形状设计：调度层按地址/分片发触发，存储层用自己的脏标记或 LSN 决定是否真刷，用一次原子比较把空转挡在执行之前。这样调度层不必持有存储层的内部状态，两边通过一个简单的版本号耦合。

**第二个借鉴是"先占位、失败回滚"。** `lastNocie.Swap` 加 defer 里的 `CompareAndSwap` 回滚，用两个原子操作实现并发去重且失败可重试。凡是"标记任务已完成"的场景，都要考虑"标记之后执行失败怎么办"——vald 的答案是把标记推到执行前，再为失败路径留一条回滚。

**对 AI 工程的映射**：向量服务的"停机前保一手"可以直接照搬这个骨架：一个全量触发的 Job、一个 agent 侧的版本号去重、一个失败回滚。把"全量触发"与"实际写盘"分开，既保住了覆盖性，又避免几十个节点同时 fsync 造成的停机前 IO 风暴。
