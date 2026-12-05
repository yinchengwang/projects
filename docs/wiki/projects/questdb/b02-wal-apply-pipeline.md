---
project: questdb
feature: wal-apply-pipeline
title: WAL 与异步应用
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cairo/wal/WalWriter.java
    symbols: [WalWriter, commit, rollSegment, commitPrepared, openNewSegment]
  - path: core/src/main/java/io/questdb/cairo/wal/WalEventWriter.java
    symbols: [WalEventWriter, appendCustomEvent, hasUnflushedRecords, eventMem]
  - path: core/src/main/java/io/questdb/cairo/wal/WalTxnType.java
    symbols: [WalTxnType, DATA, SQL, MAT_VIEW_DATA]
  - path: core/src/main/java/io/questdb/cairo/wal/ApplyWal2TableJob.java
    symbols: [ApplyWal2TableJob, applyOutstandingWalTransactions, processWalCommit, processWalSql]
  - path: core/src/main/java/io/questdb/cairo/wal/WalPurgeJob.java
    symbols: [WalPurgeJob, purge, SynchronizedJob]
---
## 一句话职责

WAL 表把「写入」和「可见」彻底拆开：`WalWriter` 只往 WAL 段里追加列数据与事件记录，`TableSequencer` 给每次提交分配一个全局递增的 `seqTxn`，`ApplyWal2TableJob` 在后台按 `seqTxn` 顺序把段里的内容重放进真实的列文件，`WalPurgeJob` 负责删掉已经没人需要的旧段。它不负责表本身的 commit 协议（那是 `TableWriter`），也不负责去重语义（去重信息以 `WalTxnType` + dedup mode 的形式编码在事务里，由应用端执行）。它回答的问题是：**「写入如何在不碰表文件的情况下被持久化，并且最终严格按序地变成表的一部分」。**

## 机制是什么

**写入先落段（segment），再落序。** `WalWriter.commit()` 走 `commit0(WalTxnType.DATA, ...)`，把本次追加的列数据与一个事件记录写进当前 WAL 段；`rollSegment()` 在段满时开新段（`openNewSegment`）。段的目录与命名由 `WalUtils` 的常量族定义，`WalWriterMetadata` 单独保存这份 WAL 的表结构快照——因为 WAL 里的数据可能是用旧结构写的。

**事件（event）是 WAL 的第二类内容。** `WalEventWriter` 负责写事件区：`appendCustomEvent(txnType, payload)` 写自定义事件，`eventMem` 是事件区的映射内存，`hasUnflushedRecords` 标记「有未刷记录」。事件区让 WAL 不只能装行数据，还能装 DDL、视图定义、物化视图刷新等控制信息——`WalTxnType` 里的 `DATA = 0`、`SQL = 1`、`MAT_VIEW_DATA = 3`、`LIVE_VIEW_DATA = 6` 就是这个分类。

**sequencer 是唯一的定序点。** `TableSequencer` 接口暴露 `nextTxn` / `nextStructureTxn` / `getStructureVersion` / `lastTxn`，还有两个哨兵常量 `NO_TXN`（-1）与 `FENCE_REJECTED`。写者在提交时向 sequencer 申请 `seqTxn`，sequencer 同时给它一个「当时的表结构版本」；应用端拿到的每个事务都带着这两个号，于是「结构变更」与「数据追加」的相对顺序是全局确定的，不依赖文件时间戳。

**`prepareCommit` / `commitPrepared` 是两段式提交。** `commit()` 开头就检查 `isCommitPrepared`：若已 prepare，直接走 `commitPrepared()`。`commitPrepared` 会先校验 `txnRowCount == preparedRowCount`，不等就抛 `CairoException.critical` 并把写者置为 distressed，理由是「准备记录覆盖的是 preparedRowCount 行，把它定序会丢掉此后追加的行，或者点名已经不在的行」。注释还说明：sequencer 本身不做法外 I/O，因为 prepare 阶段已经把 `nextSeqTxn` 需要的东西都刷了；若期间有并发结构变更，会用 `applyMetadataChangeLog` 在 `NO_TXN` 应答上重放，可能改写准备记录。

**应用端是队列消费者。** `ApplyWal2TableJob` 继承 `AbstractQueueConsumerJob<WalTxnNotificationTask>`，消费 `MessageBus` 的 `getWalTxnNotificationQueue`。`applyOutstandingWalTransactions` 是主循环，对每个事务调 `processWalCommit`；后者先读 `WalTxnDetails.getWalTxnType(seqTxn)`，再多路分支：`DATA` / `MAT_VIEW_DATA` 走数据应用，其余走 `processWalSql`。

**清理看「最小被需要的段」。** `WalPurgeJob` 继承 `SynchronizedJob`，`purge` 的注释写明了并发协议：有写者活跃时持共享锁拿到 `minSegmentId` 边界，低于它的段可删；有新下载者时 purge 持锁、下载者阻塞。

## 怎么实现的

**「组提交窗口」是延迟与吞吐的旋钮。** `CommitMode.ADAPTIVE` 的注释描述了 WAL 表的持久化方式：WAL commit 在事务被定序之前先 `fdatasync` 段文件；sequencer 记录在组提交窗口为 0 时立即 fsync，否则在窗口内批量刷——「崩溃最多丢窗口内的已确认提交，且持久前沿只在那次 flush 之后推进」。

**事件与数据共用一次提交。** `WalEventWriter.appendIndex` 的注释提到「每条记录都以自己的索引条目收尾，所以这一句标记了所有记录类型，包括将来才有的」——`hasUnflushedRecords` 因此是一个不依赖具体类型的通用脏标记。

**结构变更走 `applyMetadataChangeLog` 而不是拒绝。** `commitPrepared` 的注释说得很具体：并发结构变更会让 sequencer 回 `NO_TXN`，写者据此重放元数据变更日志，「可能 roll 或 rewrite 已准备的记录」。这比「持锁到提交完成」宽松，代价是准备记录可能被改写，所以必须重新校验行数。

**应用失败会把表整体 suspend，而不是部分应用。** `ApplyWal2TableJob` 的失败处理分支：记 `TelemetryEvent.WAL_APPLY_SUSPEND`、打 critical 日志、`engine.getTableSequencerAPI().suspendTable(tableToken, errorTag, errorMessage)`。错误标签来自 `ErrorTag`（`OUT_OF_MEMORY` 或按 errno 解析）。suspend 之后再有人写入会被 fence 掉——这就是 `FENCE_REJECTED` 的用途。

**应用端还要维护「dedup 基准是否分歧」。** `processWalCommit` 里 `lastCommitDiverged = true` 是默认值，注释解释：非 DATA 操作（TRUNCATE / DROP PARTITION / TTL via SQL、视图维护）会删掉或替换已应用的行，而原始 WAL 追加会保留它们，所以默认视为分歧；DATA 分支再把它细化为精确的 skip/dedup 结果。

**每段的表结构可能不同。** `WalWriterMetadata` 与 `metadata` 字段配合 `getStructureVersion()`，让应用端能判断「这个段写入时的列布局」与当前布局是否一致，不一致就先做结构迁移再应用数据。

## 关键取舍

**源码事实：** `WalWriter.commit()` 用 `isCommitPrepared` 分流到 `commitPrepared()`，后者校验 `txnRowCount != preparedRowCount` 就抛 critical 异常并置 distressed；`WalTxnType` 把事务分成 `DATA` / `SQL` / `MAT_VIEW_DATA` / `LIVE_VIEW_DATA` 四类；`ApplyWal2TableJob` 消费 `getWalTxnNotificationQueue`，失败时 `suspendTable`；`WalPurgeJob` 是有共享锁协议的 `SynchronizedJob`；`CommitMode.ADAPTIVE` 的注释明确「WAL commit 先 fdatasync 段文件，sequencer 记录在组提交窗口内批量刷」。

**架构推论：**
- **把定序权收给 sequencer，换来了「写入不碰表文件」。** 写者只需要「追加段 + 申请号」，不需要打开分区、不需要抢表锁；代价是所有写入都多一次跨进程/跨线程的定序往返，且应用端成为唯一写者——一旦它卡住，表就停在旧事务上。
- **两段式提交是为了让「准备」与「定序」之间可以插入结构变更。** 若不允许插入，prepare 就没意义；既然允许，就必须在定序时重新校验行数。这个设计的成本是状态机多了一个 `isCommitPrepared` 分支和一条 distressed 路径。
- **apply 失败直接 suspend 表，而不是跳过坏事务。** 这保住了「应用是按序且不丢的」这一不变量，代价是一次坏数据会让整张表停写，需要人工介入。
- **分组提交窗口把「持久」与「立即持久」解耦。** 窗口 > 0 时确认的提交可能还没落盘，崩溃会丢窗口内的尾部队列——这是用可量化的丢失窗口换吞吐，且窗口大小是显式配置。
- **purge 用「最小段 ID」而不是逐段引用计数。** 因为应用是严格按序的，任何低于应用进度的段都不再需要；只有「下载者/复制者」这一维度需要额外保护，所以协议是「purge 拿共享锁取边界」。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `wal/wal.c` + `wal/wal_group.c` + `wal/wal_hdr.c` + `wal/recovery.c` 把 WAL 做成**有显式头部与 CRC 的日志格式**：每条记录有类型、长度、CRC，`wal_hdr.c` 单独管头，`recovery.c` 负责「从最后一个完整记录往后截断」。QuestDB 的 WAL 段是「列文件 + 事件文件」两套映射内存，完整性靠 sequencer 的事务号与段切换协议保证，**没有逐记录的 CRC**——坏字节的检测依赖下游读列时的结构自洽。主核的 `recovery.c` 还能做「部分写」的恢复判定，QuestDB 的等价问题是「段写了但 sequencer 没记」，靠 `commitPrepared` 的行数校验来发现，粒度更粗。

## 源码落点

- `core/src/main/java/io/questdb/cairo/wal/WalWriter.java` —— `commit()` / `commit0(...)` 的七参数形状、`commitPrepared()` 的行数校验与 distressed 置位、`rollSegment()` / `openNewSegment()`、`prepareCommit`、`applyMetadataChangeLog` 在 `NO_TXN` 上的重放、`REBASE_SEED_TXN_COUNT` 与 `seqTxnTracker` 字段。
- `core/src/main/java/io/questdb/cairo/wal/WalEventWriter.java` —— `appendCustomEvent`、`appendIndex`（每条记录以索引条目收尾）、`eventMem` / `eventIndexMem`、`hasUnflushedRecords`、`appendBindVariableValuesByIndex` / `appendBindVariableValuesByName`。
- `core/src/main/java/io/questdb/cairo/wal/WalTxnType.java` —— `DATA = 0` / `SQL = 1` / `MAT_VIEW_DATA = 3` / `LIVE_VIEW_DATA = 6` 与 `isDataType`。
- `core/src/main/java/io/questdb/cairo/wal/ApplyWal2TableJob.java` —— `applyOutstandingWalTransactions`、`processWalCommit`（`txnDetails.getWalTxnType(seqTxn)` 的分支与 `lastCommitDiverged` 默认值）、`processWalSql`、失败时的 `suspendTable` 与 `TelemetryEvent.WAL_APPLY_SUSPEND`。
- `core/src/main/java/io/questdb/cairo/wal/WalPurgeJob.java` —— `purge` 的共享锁边界说明、`SynchronizedJob` 基类、idle save point 请求上限。
- `core/src/main/java/io/questdb/cairo/wal/seq/TableSequencer.java` —— `nextTxn` / `nextStructureTxn` / `getStructureVersion` / `lastTxn`、`NO_TXN` 与 `FENCE_REJECTED` 哨兵。

## 参考

- [QuestDB 官方文档：WAL 与表类型](https://questdb.com/docs/concept/wal/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：数据持久性配置](https://questdb.com/docs/concept/durability/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 是带 CRC 的日志流 + 显式恢复截断，QuestDB 的 WAL 是「列文件 + 事件文件」两套映射加一个 sequencer。这个对照给 agent 四条工程启示：

1. **定序点必须唯一，否则「按序应用」无从谈起。** QuestDB 把所有定序权收给 `TableSequencer`，写者只是申请人。主核 `wal/wal.c` 的 LSN 分配函数同样必须唯一，任何绕过它自己写 LSN 的路径都会让 `recovery.c` 的截断判定失效。
2. **两段式提交的前置校验是它的全部价值。** `commitPrepared` 校验 `preparedRowCount`，不等就熔断；没有这条校验，prepare 只会让状态机更复杂。给主核加类似「先准备后定序」的路径时，准备阶段的**可验证快照**（这里就是行数）是必须交付物。
3. **失败时选择「整表停写」还是「跳过坏记录」，是产品决策不是技术细节。** QuestDB 选前者（`suspendTable` + `FENCE_REJECTED`），保住了不丢不乱的语义；主核的恢复路径若选择跳过，就必须同时定义「跳过的记录如何报告」。agent 改这类逻辑时最危险的是「静默跳过」。
4. **清理边界要能从「应用进度」推导，而不是靠引用计数。** `WalPurgeJob` 的 `minSegmentId` 边界就是应用进度：严格按序应用意味着低于进度的一律可删，只有外部下载者需要额外保护。主核 `txn/vacuum.c` 的清理边界同理，应从最老活跃快照推导。
5. **「分歧」要作为一等状态显式传递。** `lastCommitDiverged` 的默认值是 `true`，只在 DATA 分支才被细化为精确结果——这是「不确定时保守」的写法。主核里若有「物化视图增量维护」之类的下游，同样应当把「基准是否分歧」显式建模，而不是让下游猜。
