---
project: iotdb
feature: wal-checkpoint
title: WAL 双缓冲与检查点
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/WALManager.java
    symbols: [WALManager, applyForWALNode, deleteWALNode]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/node/WALNode.java
    symbols: [WALNode, safelyDeletedSearchIndex, walFilesByVersion]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/buffer/WALBuffer.java
    symbols: [WALBuffer, workingBuffer, syncingBuffer, ONE_THIRD_WAL_BUFFER_SIZE]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/buffer/WALEntryType.java
    symbols: [WALEntryType, INSERT_TABLET_NODE, MEMORY_TABLE_SNAPSHOT]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/checkpoint/CheckpointManager.java
    symbols: [CheckpointManager, Checkpoint, MemTableInfo]
---
## 一句话职责

WAL 子系统负责「写入数据在落成 TsFile 之前不被丢」这一件事。`WALManager` 是进程级门面（决定 region 申请哪个 WAL node、什么时候删 node），`WALNode` 是磁盘上的一个日志目录（含若干 `.wal` 与一个 `.checkpoint`），`WALBuffer` 是它前面的内存双缓冲与异步落盘，`CheckpointManager` 记录「哪些 memtable 还有未落盘数据」。它不决定 memtable 长什么样，也不负责把数据编码成列式文件。

## 机制是什么

**`WALManager` 的分配策略是三选一，且由共识协议决定。** 私有构造里的分支是完整的策略表：`IOT_CONSENSUS` 或 `IOT_CONSENSUS_V2` → `FirstCreateStrategy`；`maxWalNodesNum == 0` → `ElasticStrategy`；其余 → `RoundRobinStrategy(config.getMaxWalNodesNum())`。`applyForWALNode(applicantUniqueId)` 先 `checkRecoveryFailure`，再判断 `config.getWalMode() == WALMode.DISABLE` 时返回 `WALFakeNode.getSuccessInstance()` —— 即「关掉 WAL」不是一个 `if`，而是一个空实现的 node，调用方代码完全一致。

两种策略的注释把差异讲清了：`RoundRobinStrategy` 建 n 个 node 轮转分配，多个 identifier（like data regions）可以共用一个 node；`ElasticStrategy` 按 memtable 数量建 node，每个 node 管固定数量的 memtable，常量 `APPLICATION_NODE_RATIO = 4`。

**`WALNode` 的字段是一份「日志节点该记住什么」的清单。** `identifier`、`logDirectory`、`WALBuffer buffer`、`CheckpointManager checkpointManager`、`Map<Long, Integer> memTableSnapshotCount`（注释：用来避免频繁 snapshot 造成的写放大）、`volatile long safelyDeletedSearchIndex`（默认 `DEFAULT_SAFELY_DELETED_SEARCH_INDEX = Long.MAX_VALUE`，注释：非 iot consensus 时所有 insert node 都可安全删除）、`subscriptionRetainedMinVersionId`（订阅消费者需要保留的最小版本）、以及一组 `walFilesByVersion`（`TreeMap<Long, File>`）+ `sortedWalFilesCacheDirty` + `sortedWalFilesCache` 的缓存三件套。缓存注释写得很具体：按 version 增量维护，所有变更都在 cache lock 下；文件变化只把缓存标脏，下次访问时才发布快照；替换成「永不被修改的快照」是为了让读者观察不到半更新状态。

**`WALBuffer` 是三缓冲状态机。** 类注释：保证并发安全，用双缓冲机制加速写入并避免等待 buffer 同步到磁盘。字段是 `volatile ByteBuffer workingBuffer` / `idleBuffer` / `syncingBuffer` 三个引用，注释补充「总有一个 buffer 在 working 状态」「syncingBuffer 由 serializeThread 保证不再被写」。配套的锁是一个 `ReentrantLock buffersLock` 与两个 `Condition`：`idleBufferReadyCondition`（等空闲 buffer）与 `rollLogWriterCondition`（等日志 writer 换文件）。`ONE_THIRD_WAL_BUFFER_SIZE = config.getWalBufferSize() / 3` 说明总预算被三等分，`FSYNC_BUFFER_RATIO = 0.95` 是触发 fsync 的水位。两个单线程执行器 `serializeThread` 与 `syncBufferThread` 分别负责「序列化进 workingBuffer」与「把 syncingBuffer 刷盘」。

**载荷类型由 `WALEntryType` 枚举钉死。** 除了 0-3 四个 `@Deprecated` 的老类型，现行类型有 `INSERT_ROW_NODE(4)`、`INSERT_TABLET_NODE(5)`、`DELETE_DATA_NODE(6)`、`MEMORY_TABLE_CHECKPOINT(7)`、`INSERT_ROWS_NODE(8)`、`CONTINUOUS_SAME_SEARCH_INDEX_SEPARATOR_NODE(9)`、`MEMORY_TABLE_SNAPSHOT(10)`、`RELATIONAL_DELETE_DATA_NODE(11)`、`OBJECT_FILE_NODE(12)`。`WALEntry` 的构造函数用一串 `instanceof` 把 value 映射到 type，其中 `MEMORY_TABLE_SNAPSHOT` 对应 `IMemTable` 本身 —— 即**整张内存表可以作为一条日志被快照下来**。

## 怎么实现的

**日志条目的内存也受控。** `MemoryControlledWALEntryQueue` 不是裸的 `LinkedBlockingQueue`：`put` 先算出 `elementSize`，在 `nonFullCondition` 上循环尝试 `SystemInfo.getInstance().getWalBufferQueueMemoryBlock().allocate(elementSize)`，分配不到就 `wait()`；若单条日志本身超过总预算，直接抛 `WAL_ENTRY_TOO_LARGE`。`poll` 在取出后 `release(entry.bytes)` 并 `notifyAll()`。这样「WAL 队列」也被纳入统一内存账本。

**检查点文件是「memtable 台账」。** `CheckpointManager` 的类注释一句话：管理一个 wal node 的 checkpoint。字段包括 `memTableId2Info`（`Map<Long, MemTableInfo>`）、`cachedByteBuffer`（缓存最大的序列化 buffer）、`maxMemTableId`、`currentCheckPointFileVersion`、`currentLogWriter`；后两者注释写明「只由 fsyncAndDeleteThread 更新」。构造时就写出 header（先 `putLong(maxMemTableId)`）。`Checkpoint` 本体是 `WALEntryValue`，注释说明它是 `.checkpoint` 文件的基本元素，含类型、memtable 数与每个 memtable 的简要信息；`FIXED_SERIALIZED_SIZE = Byte.BYTES + Integer.BYTES`（1 字节类型 + 4 字节数量），而 `serializeToWAL` 直接抛 `UnsupportedOperationException` —— 检查点只走自己的 `serialize(ByteBuffer)`，不混进 WAL 流。

**删日志靠 search index 而不是时间。** `WALNode` 的 `safelyDeletedSearchIndex` 语义是「search index 早于该值的 insert node 可以安全删除」，配 `walRetentionLock` 与 `safeDeletedSearchIndexListener`（值推进时通知）。这让 WAL 截断与共识进度对齐，而不是靠定时器拍脑袋。

## 关键取舍

**源码事实：** `WALManager` 的分配策略在构造函数里按共识协议与 `maxWalNodesNum` 三选一；`WALMode.DISABLE` 时返回 `WALFakeNode` 空实现；`WALBuffer` 用三个 `volatile ByteBuffer` + 一把 `ReentrantLock` + 两个 `Condition`，并把总预算除以 3；`Checkpoint.serializeToWAL` 抛 `UnsupportedOperationException`；`MemoryControlledWALEntryQueue` 对单条超预算日志直接抛 `WAL_ENTRY_TOO_LARGE`；`safelyDeletedSearchIndex` 默认 `Long.MAX_VALUE`。

**架构推论：**
- **双缓冲是为了把 fsync 的延迟藏在写入路径之外。** 单缓冲时每次刷盘都要阻塞新写入；三态（working / idle / syncing）让写入线程只在 working 上追加，同步线程独占 syncing，切换只在 `buffersLock` 内交换引用。
- **WAL 总量一律三等分**，等于承认「三大块（工作/空闲/同步中）」同时存在是常态，预算必须一次给足，而不是动态伸缩。
- **删日志必须与一致性进度挂钩。** 用 search index 而不是时间戳，意味着 WAL 的正确性依赖共识层给出准确的下界；一旦这个下界算错，删除就会导致不可恢复。
- **检查点自己一套序列化格式。** `serializeToWAL` 抛异常是一道显式的护栏：检查点不是普通的 WAL entry，混进流里会让恢复逻辑难以区分「数据」与「台账」。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是「一段连续追加 + 显式 LSN」，恢复时顺序重放，日志与数据页共用同一套页号与事务 id，读一个文件就能推出所有状态。IoTDB 的 WAL 是**多节点 + 双层日志**：数据变更在 `.wal`，memtable 台账在 `.checkpoint`，还有 schema 自己的 `mlog`；恢复要先把 checkpoint 读出来、再定位每个 memtable 的 wal 起点。要在 IoTDB 里回答「这个点是否已持久化」，需要同时看 WAL search index、checkpoint 台账与 TsFile resource 三处；主核只需比对 LSN。这是 WAL 分片换吞吐的直接代价。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/WALManager.java` —— `walNodesManager` 的三策略构造分支、`getApplicantUniqueId` 在 iot consensus 下只用 region 名而其它协议拼 `sequence`/`unsequence`、`applyForWALNode` 的 `WALFakeNode` 短路、`deleteWALNode`、`shouldThrottle` 与 `getThrottleThreshold`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/node/WALNode.java` —— `DEFAULT_SAFELY_DELETED_SEARCH_INDEX`、`WAIT_FOR_NEXT_WAL_ENTRY_TIMEOUT_IN_SEC = 30`、`memTableSnapshotCount` 的写放大注释、`walFilesByVersion` 的三件套缓存（合成 `File[]` 快照发布）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/buffer/WALBuffer.java` —— 三缓冲字段与它们的 `volatile` 注释、`buffersLock` + `idleBufferReadyCondition` + `rollLogWriterCondition`、`ONE_THIRD_WAL_BUFFER_SIZE`、`FSYNC_BUFFER_RATIO`、`syncFailure` 与 `retryAfterFailedBatch` 的注释（一条 entry 可能跨多个 sync 任务，前一段失败就不能确认后一段）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/buffer/WALEntryType.java` —— 0-12 号类型与四个 `@Deprecated` 老类型。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/checkpoint/CheckpointManager.java` —— `infoLock` 保护的四类变量、`maxMemTableId` 的 header 写法、「只由 fsyncAndDeleteThread 更新」的两个字段。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/allocation/ElasticStrategy.java` 与 `RoundRobinStrategy.java` —— `APPLICATION_NODE_RATIO = 4` 与轮转游标 `nodeCursor`。

## 参考

- [Apache IoTDB 官方文档：WAL](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/WAL.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache IoTDB 官网](https://iotdb.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 是单文件顺序重放，IoTDB 的 WAL 是多节点 + 检查点台账。对照两者，给 agent 五条启示：

1. **「关掉日志」要做成空实现而不是分支。** `WALFakeNode.getSuccessInstance()` 让 `walMode=DISABLE` 与正常模式走同一条代码路径。主核里凡是 `if (wal_enabled)` 的判断，都可以改成一个 no-op 实现。
2. **日志队列必须计入统一内存账本。** `MemoryControlledWALEntryQueue` 在 `put` 时申请、`poll` 时释放，并对超大单条直接拒绝。主核 `wal/` 若用无界队列，一次突发写入就能把进程撑爆。
3. **双缓冲的预算要显式切分。** `ONE_THIRD_WAL_BUFFER_SIZE` 把总预算三等分，比「每块取一半」更能防互相挤占。主核若实现双写缓冲，应同样把三块（work/idle/sync）全部计入容量。
4. **刷盘失败要有「不能确认」的中间结论。** `syncFailure` 与 `retryAfterFailedBatch` 的注释说明：一段日志的中间块失败时，即使后续块写成功也不能确认整条。主核 WAL 追加若只按「最终是否 fsync 成功」判断，会漏掉这类半写状态。
5. **截断下界必须来自一致性层，不要来自时间。** `safelyDeletedSearchIndex` 与 `subscriptionRetainedMinVersionId` 是两条不同用途的下界（一个给共识、一个给订阅）。主核若要加逻辑复制槽，需要同样把「消费者需要的最小位点」单独记一份。
