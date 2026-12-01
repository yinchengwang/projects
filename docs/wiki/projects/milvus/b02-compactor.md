---
project: milvus
feature: compactor
title: 压缩任务基类
page_type: feature
schema_version: 1
refs:
  - path: ./internal/datanode/compactor/compactor.go
    symbols: [compactor]
---
## 一句话职责

`internal/datanode/compactor/compactor.go` 用 `package compactor` 声明压缩任务的统一接口 `Compactor`：只有 `Complete`、`Compact`、`Stop` 与五个身份/资源查询方法，让 L0、mix、clustering、schema-bump 等具体任务都能被同一个执行器调度。

## 机制是什么

这一页的主体不是某个 struct，而是“压缩任务的契约面”。文件正文只有 37 行：包声明、三个 import（`datapb`、`indexpb`、`typeutil`）、一行 `//go:generate mockery`、以及 `Compactor` 接口。`package compactor` 这个包名本身就是 spec 中 `compactor` 符号的命中点，它也是 mockery 生成的 `MockCompactor` 所在的包。

接口的九个方法分成三组。生命周期组是 `Complete()`、`Compact()`、`Stop()`：`Compact` 返回 `*datapb.CompactionPlanResult` 与 `error`，说明任务执行的结果既有“计划级结果对象”也有“流程级错误”。身份组是 `GetPlanID()`、`GetCollection()`、`GetChannelName()`、`GetCompactionType()`，分别对应 `typeutil.UniqueID`、channel 字符串与 `datapb.CompactionType`。资源组是 `GetSlotUsage()` 与 `GetStorageConfig()`。

关键点在于**接口不含 `Start`**。真正启动由 `executor.Start(ctx)` 的循环从 `taskCh` 取出任务，再交给 `GetExecPool()` 执行；任务对象只需要被创建、入队、执行、完成。`Complete()` 的语义是“可以回收了”，而不是“开始”。`Stop()` 与 `Complete()` 成对出现，让 executor 在取消排队任务时既能通知任务结束，又不会悬住。

## 怎么实现的

`executor.Enqueue(task Compactor, resource taskcommon.Resource)` 是接口与调度器的接缝。它在锁内先检查 `stopped` 通道，用 `GetPlanID()` 去重，重复计划返回 `merr.WrapErrDuplicatedCompactionTask()`；随后累加 `usingSlots += getTaskSlotUsage(task)`、`usingResource = usingResource.Add(resource)`，并把 `taskState{queuedAt, compactor, state: executing, resource}` 放入 map。出锁后再投递到 `taskCh`，失败则返回 `context.Canceled`。

`getTaskSlotUsage` 展示了接口兼容策略：先取 `task.GetSlotUsage()`；若小于等于 0（旧 datacoord 或异常请求），按 `GetCompactionType()` 回落到 `ClusteringCompactionSlotUsage`、`MixCompactionSlotUsage`、`L0DeleteCompactionSlotUsage`、`BumpSchemaVersionCompactionSlotUsage`，并打印 `illegal task slot usage, change it to a default value`。这让接口保持窄，同时把兼容逻辑集中在执行器。

`completeTask` 从结果里取状态：`CompactionPlanResult.State` 为 `unknown` 时改写为 `completed`，否则保留结果状态；结果为 nil 则标 `failed`。释放资源时源码注释写着“Release exactly what enqueue booked, never a re-derived value”，随后调用 `task.compactor.Complete()`。`cancelQueued` 在取消时对每个仍带 `queuedAt` 的任务调用 `completeTask(id, nil)`，让等待中的计划以失败结束而不是永久悬挂。

`Start` 用 `context.AfterFunc(ctx, e.cancelQueued)` 兜住取消，主循环把任务提交给 `GetExecPool()`。`executeTask` 在锁内读 `queuedAt` 并清零，同时观测排队延迟指标，避免同一计划被重复执行。

## 关键取舍

**源码事实：** `internal/datanode/compactor/compactor.go`（37 行）只有 `package compactor`、`//go:generate mockery --name=Compactor --structname=MockCompactor ... --inpackage` 与 `type Compactor interface` 的九个方法；`l0_compactor.go` 用 `var _ Compactor = (*LevelZeroCompactionTask)(nil)`、`mix_compactor.go`、`clustering_compactor.go`、`bump_schema_version_compactor.go` 同样做编译期断言。`executor.go` 的 `Enqueue` 注释写“books resource — DataCoord's cpu/memory estimate for this plan”。

**架构推论：**

- 窄接口让四种压缩策略共享一个执行器与一套 slot/resource 记账，代价是任务类型只能靠 `GetCompactionType` 分派。
- 生命周期与身份分离，`Complete`/`Stop` 语义由 executors 统一解释，避免每个任务自定义回收。
- 资源在入队时记账、完成时释放，禁止重新推导，避免计费漂移。
- mock 生成放在同包内（`--inpackage`），测试可直接替换任务而不改变导入边界。

而有一处主核明显更强：`engine/db/` 的后台任务能通过 `pg_stat_activity` 与 `pg_stat_progress_vacuum` 暴露阶段与进度；这里只暴露 slot 数和排队延迟指标，任务内部阶段要靠 OTel span 追。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/compactor.go` | `compactor` | 包名与 mock 生成归属，声明压缩任务契约 |
| `internal/datanode/compactor/executor.go` | `executor.Enqueue` | 接口入队、去重与资源记账 |
| `internal/datanode/compactor/executor.go` | `getTaskSlotUsage` | 按类型回退默认 slot |
| `internal/datanode/compactor/pool.go` | `GetExecPool` | 压缩执行线程池与动态扩容 |

## 参考

- [Milvus compactor 接口源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/compactor.go)
- [Milvus compaction 设计文档目录](https://github.com/milvus-io/milvus/tree/master/docs/design-docs)
- [Milvus compaction 用户文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

`Compactor` 契约对应 `engine/db/` 的后台维护任务（VACUUM、checkpoint、页整理）：都是“长任务 + 资源预算 + 可取消”三件套。主核把这些任务的阶段写进共享内存统计，任何会话都能 `SELECT` 到进度；这里靠接口方法 `GetSlotUsage` 与执行器 map 记账。

`Enqueue` 的去重与 slot 记账类似主核的 `pg_locks`/advisory lock：同一计划不能被两个 worker 并行执行。`Start` 的 `context.AfterFunc` 取消排队任务，等价于主核在 postmaster 关闭时回滚未开始的后台 worker。

给 agent 的启示：

1. 先把“任务”定义成窄接口，再让不同策略实现同一生命周期。
2. 资源在入队时按外部估算记账，完成时按同一值释放，不做二次推导。
3. 取消路径要能把排队任务显式失败，否则恢复流程会等一个永远不来的结果。
4. 兼容旧请求的默认值集中在一处，并留下 warn 级日志便于审计。
5. 用编译期断言 `var _ T = (*Impl)(nil)` 保证实现不被重构悄悄破坏。
