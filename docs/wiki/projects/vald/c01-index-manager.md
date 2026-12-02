---
project: vald
feature: index-manager
title: 索引管理器的周期调度
page_type: feature
schema_version: 1
refs:
  - path: pkg/manager/index/service/indexer.go
    symbols: [Indexer, createIndex, saveIndex, saveOnTick, loadInfos, IsIndexing]
  - path: pkg/manager/index/usecase/indexer.go
    symbols: [run, Start]
---
## 一句话职责

用四条独立 ticker 驱动所有 agent 的建图与落盘，按未提交量跳过空闲 agent，并保证 SaveIndex 紧随 CreateIndex。

## 机制是什么

**`Indexer` 是「谁在什么时候让 agent 建图/保存」的决策者**。它不执行 ANN 算法，只通过 gRPC 对每个 agent 调 `CreateIndex`/`SaveIndex`，并从 `IndexInfo` 读取 `stored`/`uncommitted` 计数形成 `indexInfos` 快照。

**第一个独有机制是「四 ticker 双阈值」**。`Start` 建立 `indexDuration`（普通建图）、`indexDurationLimit`（强制建图）、`saveIndexDuration`（普通保存）、`saveIndexDurationLimit`（强制保存）四个 ticker；非正数一律设为 `math.MaxInt64` 表示禁用。普通建图传 `enableLowIndexSkip=true`，跳过 `uncommitted == 0` 或 `< minUncommitted` 的 agent；强制建图传 `false`，无条件执行。普通保存只处理 `shouldSaveList` 中排队的 agent，强制保存处理全部。

**第二个独有机制是「建图失败也排队保存」**。`createIndex` 的回调里，即使 `CreateIndex` 返回错误（除 `FailedPrecondition` 被跳过外），仍 `shouldSaveList.Store(addr, true)`——注释写明「agent 可能在失败前已经建好新一代索引（删除阶段后取消、统计或 K8s 导出失败、回复丢失）」，SaveIndex 在无新内容时是 no-op。成功时同样用 `LoadOrStore` 排队，避免重复记录。

**第三个独有机制是「保存 tick 的 TryLock 快重试」**。`saveOnTick` 用 `mu.TryLock` 串行化普通/强制保存；普通保存持锁时强制保存不阻塞等待，而是把 ticker 重置为 `min(saveIndexDuration, saveIndexDurationLimit)` 以便很快重试。保存 goroutine 通过 `saves.WaitGroup` 汇集，保证 `ech` 关闭前所有保存结果都已发出。

## 怎么实现的

`Start` 在第一次循环前 `loadInfos(ctx)` 拉取快照；每次建图前也会重新 `loadInfos`，失败时沿用旧快照并记录警告。`createIndex`/`saveIndex` 都用 `saving.CompareAndSwap(false, true)` / `indexing.CompareAndSwap` 防重入，用 `OrderedRangeConcurrent` 按并发上限打所有 agent；`FailedPrecondition` 视为 agent 侧已拒绝（正在建图/保存）并吞掉错误。

`loadInfos` 用 `RangeConcurrent` 对每个 agent 调 `IndexInfo`，把每个地址的信息存进 `infoMap`，并原子累加全集群的 `uuidsCount`/`uncommittedUUIDsCount`；然后清理已不在地址集合里的旧 `indexInfos` 项。

usecase 层 `run.Start` 把 server、`observability` 与 indexer 的错误流汇总到一个 4 槽缓冲的 `ech`，建图 goroutine 结束时会向自身发 `SIGTERM`——**job 型进程以一次性任务完成后自动退出**。

## 关键取舍

**源码事实：** `pkg/manager/index/service/indexer.go`（411 行）的 `Start`（第 97 行）四个 ticker 非正时设为 `math.MaxInt64`（第 112–123 行）；`createIndex`（第 226 行）第 264 行注释原文「The agent may have built a new index generation before failing ... so queue it for the next save tick anyway」。`saveOnTick`（第 191 行）用 `mu.TryLock` 且强制保存冲突时 `t.Reset(min(saveIndexDuration, saveIndexDurationLimit))`（第 204 行）。

**架构推论：** 「四阈值」把建图频率与保存频率解耦，**避免每次建图都立刻落盘造成 IO 风暴**。

**架构推论：** 「失败也排队保存」以 no-op 保存换取不丢索引代次，**用幂等性换可靠性**。

**架构推论：** 「TryLock 快重试」避免 tick 堆积 goroutine，**是有界并发的另一种表达**。

**架构推论：** 「跳过低未提交量 agent」省掉空转 RPC，**让建图资源集中在真正有变更的节点**。

**而有一处主核明显更强：「后台任务的状态与调度依据要可查询」。** manager 的四 ticker 与 shouldSaveList 只存活在内存里；PG 有 `pg_stat_activity`、`pg_settings.source`、`pg_locks` 可查后台任务与参数来源。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/manager/index/service/indexer.go` | `Indexer` / `Start` | 四 ticker 调度入口 |
| `pkg/manager/index/service/indexer.go` | `createIndex` / `loadInfos` | 建图触发与未提交快照 |
| `pkg/manager/index/service/indexer.go` | `saveIndex` / `saveOnTick` | 保存队列与 TryLock |
| `pkg/manager/index/usecase/indexer.go` | `run` / `Start` | 错误流汇总与进程退出 |

## 参考

- [Vald 源码：索引管理器服务](https://github.com/vdaas/vald/blob/main/pkg/manager/index/service/indexer.go)
- [Vald 源码：索引管理器用例](https://github.com/vdaas/vald/blob/main/pkg/manager/index/usecase/indexer.go)
- [PostgreSQL 后台任务监控文档](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [Go sync.Map 文档](https://pkg.go.dev/sync#Map)

## 与主核 / AI 的关系

索引管理器与主核（多模态数据库内核）在「**后台维护任务何时触发、失败后如何补偿**」这个问题上同构——而 PG 的 autovacuum 与统计视图是成熟答案。

**「四 ticker 双阈值」在主核里有精确对应：autovacuum 的阈值与 scaleshift 因子。** 两者都按变更量而非固定时间触发维护，**vald 用 `uncommitted < minUncommitted` 跳过，PG 用死元组比例决定 vacuum**。

**「失败也排队保存」在主核里有对照：WAL 的幂等重放与 `CHECKPOINT`。** 维护动作失败不丢，下次重试且重复执行无害，**是可靠性设计的通用形态**。

**「TryLock 快重试」在主核里有对照：锁超时与 `pg_locks`。** 冲突时不阻塞、稍后重试，**但 PG 把锁等待暴露为可查询状态**。

**「跳过低未提交量」在主核里有教科书级对应：`pg_stat_user_tables` 的 n_dead_tup。** 维护决策基于统计快照，**vald 的快照只在内存，PG 的可查询**。

**「job 完成自动退出」在主核里有对照：`VACUUM FULL` 的会话级执行。** 一次性维护任务有明确生命周期。

**对 agent 的启示极其重要**：**agent 的后台维护（记忆压缩、索引重建）要有双阈值与失败排队**。**vald 的「失败也排队 + 幂等 no-op」是现成模板**；**但「调度依据与任务状态要可查询」**——PG 的 `pg_stat_activity` 是现成参考。

对 agent 工程最直接的价值有五条。其一，**「双阈值触发」**：周期与变更量双条件。其二，**「失败排队 + 幂等补偿」**：不丢维护代次。其三，**「非阻塞重试」**：冲突任务不堆积。其四，**「统计快照决策」**：基于实际未提交量触发。其五，**「任务状态可查询」**：后台调度要有统一观测面。
