---
project: arangodb
feature: wal-tail-recovery
title: WAL 尾部读取与恢复重放
page_type: feature
schema_version: 1
refs:
  - path: arangod/RocksDBEngine/RocksDBWalAccess.cpp
    symbols: [RocksDBWalAccess, tail, tickRange]
  - path: arangod/RocksDBEngine/RocksDBRecoveryManager.cpp
    symbols: [RocksDBRecoveryManager]
  - path: arangod/RocksDBEngine/RocksDBBuilderIndex.cpp
    symbols: [ReplayHandler]
---
## 一句话职责

把 RocksDB 的 WAL 字节流变成两样东西：给复制 follower 的增量变更流（`tail`），以及给本机重启的恢复重放（`parseRocksWAL`），两者共用 WriteBatch 遍历但目标不同。

## 机制是什么

**WAL 是 ArangoDB 复制与恢复的唯一物理日志。** `RocksDBWalAccess::tail(filter, chunkSize, func)`（`arangod/RocksDBEngine/RocksDBWalAccess.cpp`）从 `db->GetUpdatesSince(since, &iterator, ro)` 拿事务日志迭代器，逐个 `iterator->GetBatch()` 得到 `rocksdb::BatchResult`，每个 batch 有 `sequence` 与 `writeBatchPtr`。`MyWALDumper` 作为 `WriteBatch::Handler` 被 `batch.writeBatchPtr->Iterate(&dumper)` 调用，把每条记录翻译成 ArangoDB 的 marker 回调。**「先按 batch 分段、再按记录解析」让复制流保持事务边界**。

**tail 的 chunk 边界不切割 batch。** 源码注释：chunkSize 最小 16384，`maxTrxChunkSize` 只在 `tickLastScanned > 0` 时才设为 chunkSize（否则 SIZE_MAX）；「we need to check if the builder is bigger than the chunksize, only after we printed a full WriteBatch. Otherwise a client might never read the full writebatch」。循环里 `dumper.startNewBatch(batch.sequence)` → `Iterate` → `endBatch()` → 检查 responseSize。**「宁可超出 chunk 也不切断事务」是复制协议的正确性底线**。

**恢复走另一条 WriteBatch handler。** `RocksDBRecoveryManager::runRecovery()`（`arangod/RocksDBEngine/RocksDBRecoveryManager.cpp`）调 `parseRocksWAL()`；后者用 `GetUpdatesSince(recoveryStartSequence, ReadOptions(true))` 扫描 WAL，`WBReader` 作为 handler 处理 `PutCF`/`DeleteCF`/`SingleDeleteCF` 等回调。`startNewBatch` 记录 `_batchStartSequence`、`_currentSequence`，并把 `_recoveryTick.store(...)`。**「WAL 中的 sequence 直接成为恢复 tick」让复制与恢复用同一个时间轴**。

**恢复状态有可观测进度。** `WBReader::ProgressState` 记录 `recoveryStartSequence`、`latestSequence`、`sequenceRange`、`rangeBegin`、`reportTicker`、`progressValue`；每 100 个 batch 计算一次进度，只有跨过 5% 才打日志「Recovering from sequence number N (X% of WAL)...」。结束时 `shutdownWBReader()` 打总结：扫描条数、起始/最新 sequence、WAL 中最大 tick 与 HLC。**「长时间恢复必须可观测」——这是运维与 agent 诊断的共同需求**。

**索引重建走独立的 ReplayHandler。** `arangod/RocksDBEngine/RocksDBBuilderIndex.cpp` 里的 `ReplayHandler` 在索引构建期间重放 WAL：先找 `Documents` 与 `Definitions` CF，用 `startNewBatch(batch.sequence)` 标记批次，再由 `batch.writeBatchPtr->Iterate(&replay)` 把文档重新灌进正在构建的索引。**「恢复扫描与索引重建是两个 handler」让同一份 WAL 服务不同消费者**。

**`tickRange`/`lastTick` 提供复制坐标。** `RocksDBWalAccess::tickRange` 用 `GetSortedWalFiles` 取最早文件的 `StartSequence` 与 `GetLatestSequenceNumber()` 作为范围；`tail` 的 `Filter` 携带 `tickStart`/`tickEnd`/`tickLastScanned`。复制 follower 通过 `/_api/wal` 拉增量（`TailingSyncer::WalAccessUrl`）。**「sequence 既是 WAL 坐标也是复制游标」是整个增量同步的基础**。

## 怎么实现的

**tail 的防清除保护。** 扫描前构造 `RocksDBFilePurgePreventer purgePreventer(_engine.disallowPurging())`，防止扫描期间 WAL 文件被 RocksDB 后台清理；`ReadOptions ro(false)` 表示不校验 WAL 内容（信任本地日志）。**「慢消费者不会导致日志被删」是复制可用性的关键保护**。

**batch 内最后写入 tick 的处理。** `dumper.endBatch()` 返回 batch 结束序号，`dumper.lastWrittenSequence()` 给出最后写出 marker 的 tick；空 batch 在 maintainer 模式下调 `disableTickCheck()`（注释说存在完全空的 write batch）。`lastScannedTick = batchEndSeq` 明确注释「do not remove, tailing take forever」。**「空 batch 也要推进游标」避免复制卡死**。

**恢复的失败处理。** `parseRocksWAL` 把扫描结果 `rv` 与 `handler.shutdownWBReader()` 的结果合并：若两者都失败，错误消息拼接；`runRecovery()` 失败则 `FATAL_ERROR_EXIT_CODE(TRI_EXIT_RECOVERY)`。**「恢复失败即终止启动」——不允许带着不完整数据对外服务**。

**log value 的语义扩展。** RocksDB 原生 WAL 只记录 key/value；ArangoDB 用 `rocksdb::WriteBatch` 的 log value（如 `RocksDBLogValue::DocumentInsert`/`TrackedDocumentInsert`）携带集合 ID、revision、文档 token。`WBReader` 的回调根据 log value 判断这是文档写入、索引写入还是事务标记。**「在 WAL 里嵌入自定义元数据」让重放能重建逻辑语义，而不只是物理字节**。

**跨组件一致性。** 恢复期间 IResearch、索引缓存等通过 `registerRecoveryHelper` 注册 helper，在 WAL 重放时同步更新；`recoveryTickLow/High` 用来判断哪些链接需要做增量同步。**「主 WAL 重放 + 辅助组件回放」由 recovery helper 机制串联**。

## 关键取舍

**源码事实：** `RocksDBWalAccess::tail` 用 `GetUpdatesSince`、`MyWALDumper`、`startNewBatch`/`endBatch`，chunkSize ≥ 16384 且不切断 batch；`RocksDBRecoveryManager.cpp` 的 `WBReader::startNewBatch` 写 `_recoveryTick`，`parseRocksWAL` 用 `GetUpdatesSince(..., ReadOptions(true))` + `Iterate(&handler)`，结束打进度总结；`RocksDBBuilderIndex.cpp` 有独立 `ReplayHandler`。

**架构推论：** 「同一 WAL、两种 handler」让复制与恢复共享日志但各自演进。

**架构推论：** 「batch 边界优先于 chunk 大小」保证 follower 永远看到完整事务。

**架构推论：** 「sequence 即 tick」让复制游标与恢复时间轴统一。

**架构推论：** 「恢复失败即退出」把数据一致性放在可用性之前。

**而有一处主核明显更强：「WAL 资源管理器与按类型重放的清晰分层」。** 主核 `engine/db/` 的 `wal/wal.c` + `wal/wal_group.c` 把追加与组提交分开，`wal/recovery.c` 按 `WAL_BEGIN`/`WAL_COMMIT`/`WAL_ABORT_DONE` 等显式记录类型重放，`db_stmt.c` 通过 `wal_append_xid` 写 xid；恢复时按 checkpoint + LSN 决定起点。**ArangoDB 把逻辑语义塞进 RocksDB log value，解析逻辑分散在 WBReader/ReplayHandler/MyWALDumper 三个 handler 里；主核「记录类型显式、重放路径单一」更利于审计与测试**——agent 的事件日志也应有显式类型与单一 consumers 链。

对 agent 工程的直接价值有五条：**其一，「日志即复制与恢复的共同底座」**——agent 的事件流应同时服务回放与远程同步；**其二，「批次不切断」**——多步工具调用的事件不能跨消息边界拆分；**其三，「进度可观测」**——长任务要周期性报告进度而不是静默；**其四，「恢复失败即停服」**——不要带着不一致状态继续对外服务；**其五，「慢消费者保护」**——防止慢 follower 导致日志被清理，对应 agent 的记忆队列要有保留策略。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/RocksDBEngine/RocksDBWalAccess.cpp` | `RocksDBWalAccess / tail / tickRange` | WAL 尾部读取与复制坐标 |
| `arangod/RocksDBEngine/RocksDBRecoveryManager.cpp` | `RocksDBRecoveryManager / WBReader` | WAL 恢复重放 |
| `arangod/RocksDBEngine/RocksDBBuilderIndex.cpp` | `ReplayHandler` | 索引重建重放 |
| `arangod/RocksDBEngine/RocksDBLogValue.cpp` | `RocksDBLogValue` | WAL 逻辑元数据 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB WAL 文档](https://docs.arangodb.com/stable/components/arangodb-server/write-ahead-log/)
- [RocksDB WAL](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log)

## 与主核 / AI 的关系

WAL 双消费者与主核 `engine/db/` 的单一 WAL 对照。

**其一，单一日志。** 主核只有 `wal/wal.c` + `wal/wal_group.c`，ArangoDB 的 WAL 同时服务复制与恢复。

**其二，记录类型。** 主核用显式 WAL_BEGIN/WAL_COMMIT 类型，ArangoDB 用 RocksDB log value 编码语义。

**其三，重放路径。** 主核 `wal/recovery.c` 单一路径，ArangoDB 有 WBReader/ReplayHandler/MyWALDumper 三个 handler。

**其四，进度与失败。** 主核按 checkpoint + LSN，ArangoDB 按 sequence 并打印百分比。

**其五，可观测性。** 主核 WAL 可按记录类型查询，ArangoDB 的语义需解析 log value。

**对 agent 的启示：** 事件流应同时服务回放与同步，批次不可拆分，长任务要有进度，恢复失败即停服。
