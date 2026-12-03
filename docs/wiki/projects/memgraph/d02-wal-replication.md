---
project: memgraph
feature: wal-replication
title: WAL 事务边界与复制流
page_type: feature
schema_version: 1
refs:
  - path: src/storage/v2/durability/wal.hpp
    symbols: [WalFile, WalDeltaData, WalHeader, WalSummary, FinalizeWal, AppendTransactionStart]
  - path: src/storage/v2/replication/replication_client.hpp
    symbols: [ReplicaStream, ReplicationStorageClient, ReplicaStreamExecutor]
---
## 一句话职责

把每个事务的 delta 按「开始—若干 delta—结束」的边界顺序写入 WAL，并把同样的流通过 RPC 推给副本，让本地恢复与远程复制共享同一套编码格式。

## 机制是什么

`src/storage/v2/durability/wal.hpp` 的 `WalFile` 是 WAL 写入器。它有一组严格配对的方法：`AppendTransactionStart(timestamp, commit, access_type)` 返回位置、`AppendDelta(delta, vertex / edge, timestamp, storage, ...)` 追加具体变更、`UpdateCommitStatus(wal_positions)` 回填提交标志、`AppendTransactionEnd(timestamp)` 收尾，最后 `FinalizeWal()` 回填文件摘要。注释说明 `AppendTransactionStart` 的 bool 返回值决定存储层「用这个事务的 deltas，还是跳到下一个事务」——WAL 文件里可能混有未提交事务的 delta。

文件格式由 `WalHeader` 与 `WalSummary` 描述。`WalHeader` 含 `offset_metadata`、`offset_deltas`、`uuid`、`epoch_id`、`seq_num` 与可选的 `summary`。`WalSummary` 记录 `from_timestamp`、`to_timestamp`、`num_deltas`；注释说它由 `FinalizeWal` 回填到头部的预留区，让只读摘要的读者不必解析每条 delta。`WalFile` 私有成员里 `kSummaryBytes = 4 * (sizeof(Marker) + sizeof(uint64_t))`，`WriteSummary()` 专门填这块区域，而 `offset_summary_` 刻意放在 CRC 保护的 metadata 区之外——这样回填 summary 不会破坏已有 CRC。

`WalDeltaData` 是一个巨大的 `std::variant`，覆盖顶点/边创建删除、标签属性变更、索引与约束的创建删除、枚举、TTL、描述、向量索引等四十余种操作。默认构造是 `WalTransactionEnd{}`。`IsWalDeltaDataTransactionEnd(delta, version)` 处理版本兼容：早于 `kMetaDataDeltasHaveExplicitTransactionEnd` 的 WAL 用 `IsWalDeltaDataImplicitTransactionEndVersion15`，新版本统一检查 `std::holds_alternative<WalTransactionEnd>`。

## 怎么实现的

读取侧分三档：`ReadWalHeader` 只读头；`ReadWalInfo` 解析每条 delta 并验证每个事务的 CRC；`ReadWalContents` 取最便宜路径——若文件已 finalize 就信 summary，否则退化到逐条解析。注释明确「summary is trusted rather than checked against the deltas」，这是恢复速度与校验强度之间的取舍。`LoadWal` 则把 WAL 真正应用到内存中的 `SkipListDb<Vertex>` / `<Edge>`。

复制侧在 `src/storage/v2/replication/replication_client.hpp`。`ReplicaStream` 包装 `rpc::Client::StreamHandler<replication::PrepareCommitRpc>`，提供与 WalFile 同名的 `AppendDelta` / `AppendTransactionStart` / `AppendTransactionEnd` / `Finalize()`——注释说「创建 ReplicaStream 前必须持有 RPC 锁」。`ReplicationStorageClient` 是更高层的客户端，持有 `ReplicationClient` 引用与 main UUID；`ReplicaStreamExecutor` 用 `std::optional<ReplicaStream>` 把流生命周期绑到执行器。

两条路径共享 delta 编码格式，但目的不同：WAL 面向崩溃恢复，有 CRC、摘要与版本兼容；复制流面向在线同步，有 RPC 流与 epoch/uuid 校验。`AppendOperation` 还负责把索引创建等元数据操作也写进 WAL，确保恢复后索引定义不丢。

## 关键取舍

**源码事实：** summary 区刻意放在 CRC 保护的 metadata 之外，且 `ReadWalContents` 明确信任 summary；`ReplicaStream` 要求调用方先持有 RPC 锁。

**架构推论：**

- 事务边界作为 WAL 一等公民，使恢复能跳过未提交事务；与 MVCC 的提交时间戳语义对齐。
- 摘要可回填、可被信任，换来了快速恢复路径，但牺牲了「summary 与 delta 自洽」的强校验。
- 复制与 WAL 共用编码，减少两套格式漂移；但复制锁由调用方持有，属于契约而非类型强制。
- 版本化 delta 读取让旧 WAL 仍可升级读取，`VersionDependantUpgradable` 模板把升级逻辑组合化。
- 元数据操作也进 WAL，保证图结构与索引/约束定义在恢复后一致。

**而有一处主核明显更强：** `engine/db/` 的 WAL 层只依赖 `common`，记录格式与事务日志边界通过分层门禁固定；Memgraph 的 WAL 头文件同时引用索引、schema、TTL 等大量子系统，格式演进的耦合面更大——agent 改 WAL 字段时要同时检查恢复、复制与所有版本的读取分支。

## 源码落点

- `src/storage/v2/durability/wal.hpp`：`WalFile` 全部方法、`WalHeader` / `WalSummary` / `WalDeltaData`、`ReadWalContents` 与版本兼容函数。
- `src/storage/v2/durability/wal.cpp`：编码/解码与 `FinalizeWal` 的回填实现。
- `src/storage/v2/replication/replication_client.hpp` / `.cpp`：`ReplicaStream`、`ReplicationStorageClient` 与 RPC 流生命周期。
- `src/storage/v2/durability/durability.hpp`：快照与 WAL 的协调入口。

## 参考

- [Write-ahead logging 原理](https://en.wikipedia.org/wiki/Write-ahead_logging)
- [Memgraph 复制文档](https://memgraph.com/docs/ha)

## 与主核 / AI 的关系

1. **事务边界要显式落盘**：`AppendTransactionStart/End` 让恢复能识别未完成事务；agent 写事件日志时也应为多步操作打 begin/end，而非只记零散事件。
2. **快速路径要标明信任边界**：`ReadWalContents` 信任 summary 的注释提醒 agent，任何缓存摘要都要注明「是否校验过」，避免下游误当强一致数据。
3. **本地持久化与远程复制共用编码**：WAL 与 ReplicaStream 方法名一致；agent 设计同步协议时应复用序列化格式，减少两套实现的行为漂移。
4. **锁的契约要写进注释**：`ReplicaStream` 要求调用方持 RPC 锁；agent 写并发工具时，前置条件要么类型强制、要么文档显著标明，不能靠口口相传。
5. **对照 `engine/db/`**：主核的 `wal/` 只依赖 `common`，格式改动影响面可控；Memgraph 的 WAL 头直接包含大量索引/TTL 类型，agent 改格式前要盘点所有依赖方。
