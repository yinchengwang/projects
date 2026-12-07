---
project: bookkeeper
feature: journal-write-ahead
title: Journal 预写与 LastLogMark 检查点
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/Journal.java
    symbols: [Journal, logAddEntry, ForceWriteRequest, LastLogMark]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/storage/EntryLogger.java
    symbols: [EntryLogger, addEntry]
---
## 一句话职责

Journal 是 bookie 的预写日志：条目在写入正式的 EntryLog 之前先顺序追加到 Journal，保证「bookie 崩溃后不丢已确认的写入」。`LastLogMark` 记录「哪些 Journal 内容已经安全落到 EntryLog」，是回放时的起点。它不负责条目最终存放（EntryLog），也不负责元数据。

## 机制是什么

**Journal 与 EntryLog 是「两级写入」。** 写入先 `logAddEntry` 进 Journal（顺序追加、快），再由后台线程把条目搬进 EntryLog（可能有随机 IO、慢）。**Journal 是「崩溃保险」，EntryLog 是「最终归宿」**。

**`ackBeforeSync` 是「确认时机」的开关。** `logAddEntry(ByteBuf entry, boolean ackBeforeSync, WriteCallback cb, Object ctx)` —— **`ackBeforeSync=true` 表示「写进 Journal 缓冲就回 ack」，`false` 表示「fsync 后才 ack」**。**这个参数是「吞吐 vs 持久性」的直接旋钮**。

**`LastLogMark` 只存两个数字：`logId` 与 `logPosition`。** 结构里 `LastLogMark(long logId, long logPosition)` 与 `private final LogMark curMark` —— **「Journal 文件 id + 文件内偏移」就足以定位「处理到哪」**。**两个 long，没有更多状态**。

**`markLog()` 返回「当前 mark 的副本」。** 实现是 `return new LastLogMark(curMark.getLogFileId(), curMark.getLogFileOffset())` —— **返回新实例而非引用，避免后续推进污染已取出的检查点**。**这个细节保证「取检查点」与「推进检查点」不互相干扰**。

**`rollLog(lastMark)` 是「Journal 文件轮转 + 落盘检查点」。** 代码里 `byte[] buff = new byte[16]; ByteBuffer bb = ByteBuffer.wrap(buff); // we should record <logId, logPosition> marked in markLog` —— **16 字节 = 2 个 long，正好存 `logId` 与 `logPosition`**。**检查点文件就是这 16 字节**。

**检查点文件名是 `lastMark`。** 常量 `LAST_MARK_DEFAULT_NAME = "lastMark"`。**固定的单文件名，每次覆盖写**（16 字节的原子性足够）。

**`ForceWriteRequest` 是「显式刷盘」的请求对象。** 它的作用是把「需要 fsync 的批次」排队，由后台线程执行。**请求被复用（`forceWriteRequestsRecycler`），避免每次分配**。

**`ForceWriteRequest` 用 Recycler 池化，说明它是高频对象。** `private static final Recycler<ForceWriteRequest> forceWriteRequestsRecycler` —— **高频路径的对象池化是 Netty 系项目的标准做法**。

**`QueueEntry` 也有 Recycler，且带 `entryListRecycler`。** 三处 Recycler（`entryListRecycler`、`RECYCLER`、`forceWriteRequestsRecycler`）—— **说明 Journal 全路径都在「避免 GC 压力」**。

**`PADDING_MASK = -0x100` 是对齐用的掩码。** `-0x100` 的二进制是「低 8 位全 0」，**用于「向下对齐到 256 字节边界」**。**Journal 记录按固定边界对齐，为了让「从任意位置恢复时能快速找到记录头」**。

**`MB = 1024 * 1024L` 与 `KB = 1024` 是便于写大小的常量。** 它们的存在说明配置项（如 Journal 文件大小、批量大小）都以 MB/KB 表达。

**Journal 线程名固定为 `BookieJournal`。** 常量 `journalThreadName = "BookieJournal"` —— **线程命名让「jstack 时能一眼看出哪个线程在做什么」**，是排障友好性的体现。

**`LastLogMark.rollLog` 抛 `NoWritableLedgerDirException`。** **说明「轮转需要可写目录」**，磁盘全满或无权限时无法轮转，此时写入应失败。**这个异常是「磁盘故障」的第一道信号**。

**`LogMark` 是更小的「文件 id + 偏移」组合。** `LastLogMark` 包一层 `LogMark`，**分离「可变当前值」与「不可变快照」**。

## 怎么实现的

**写入路径**：`logAddEntry(ledgerId, entryId, entry, ackBeforeSync, cb, ctx)` → 构造 `QueueEntry`（从 Recycler 取）→ 放入队列 → Journal 线程取出 → 追加到当前 Journal 文件缓冲 → 若 `ackBeforeSync=false` 则等 fsync 后回调，否则直接回调 → 条目稍后由 `EntryLog` 的路径写入正式文件。

**Journal 是「单线程顺序追加」。** `journalThreadName = "BookieJournal"` 说明有一个专用线程。**单线程保证「顺序写」且「不需要锁」**，代价是「写入吞吐受单线程限制」。

**刷盘由 `ForceWriteRequest` 驱动。** 一批条目写完缓冲后，生成一个 `ForceWriteRequest` 排队；后台线程执行 `fsync` 后回调所有等待者。**批量 fsync 让「多次写入一次刷盘」，显著提高吞吐**。

**检查点推进的时机是「EntryLog 写完后」。** 当后台线程把 Journal 里的条目搬进 EntryLog 并确认落盘，才推进 `LastLogMark`。**这个顺序保证「检查点之前的 Journal 内容已经从 EntryLog 安全存在」**。

**崩溃恢复时从 `LastLogMark` 开始重放。** 读 `lastMark` 文件的 16 字节拿到 `(logId, logPosition)` → 从那个位置之后的 Journal 内容重放 → 把丢失的条目补写进 EntryLog。**这保证「崩溃后不丢已确认的写入」**。

**Journal 文件有大小上限，达到即轮转。** 轮转时「开新文件 + 写检查点」。**为什么要轮转：** 若永不轮转，一个无限增长的文件会让「重放」变得极慢（要从头扫）。

**旧 Journal 文件在检查点推进后删除。** 删除条件：该文件的全部内容都已在 `LastLogMark` 之前。**这让磁盘占用可控**。

**`MB` / `KB` 常量被用于配置默认值。** 如 Journal 文件大小、`journalSyncData` 的批量阈值。**这些默认值直接影响吞吐与恢复时间**。

## 关键取舍

**源码事实：** `logAddEntry(entry, ackBeforeSync, cb, ctx)` 的 `ackBeforeSync` 控制「缓冲后 ack」还是「fsync 后 ack」；`LastLogMark(long logId, long logPosition)` 只有两个 long；`markLog()` 返回新实例 `new LastLogMark(curMark.getLogFileId(), curMark.getLogFileOffset())`；`rollLog` 用 `byte[] buff = new byte[16]` 存 `<logId, logPosition>`；`LAST_MARK_DEFAULT_NAME = "lastMark"`；`PADDING_MASK = -0x100`（256 字节对齐）；`journalThreadName = "BookieJournal"`；三处 Recycler 池化（`entryListRecycler` / `RECYCLER` / `forceWriteRequestsRecycler`）；`rollLog` 抛 `NoWritableLedgerDirException`。

**架构推论：**

- **Journal 是「顺序写」的极致利用。** 所有写入先追加到单个文件，避免随机 IO。**代价是「最终写入 EntryLog 时要随机 IO」**，但那是后台的、可以批量。
- **`ackBeforeSync` 把「持久性选择权」交给调用方。** Pulsar 的 `ackQuorum` 语义可以在「多副本已确认」时用 `ackBeforeSync=true`（因为别的副本有备份），在「单副本」时用 `false`。**这是「按场景选持久性」的显式接口**。
- **检查点只有 16 字节，是「最小状态」的典范。** 两个 long 足以表达「处理到哪」。**状态越小，写入越简单，恢复越可靠**。
- **`markLog()` 返回副本而非引用，避免「取检查点后继续推进」污染快照。** 这是「不可变快照」的经典实现。**主核的 checkpoint 记录也应是快照语义**。
- **256 字节对齐是为了「崩溃后快速定位记录头」。** 从任意位置恢复时，只需扫到下一个对齐边界就能找到记录头，不必逐字节解析。**这是「日志格式为恢复优化」的体现**。
- **单线程 Journal 是「简单性优先」的选择。** 若多线程并发写，需要复杂的顺序保证。**单线程 + 顺序追加 + 批量 fsync 已经能跑满磁盘**，多线程收益有限。
- **三处 Recycler 池化说明 GC 压力是真实瓶颈。** 每条写入涉及至少三个对象（`QueueEntry`、列表、`ForceWriteRequest`），百万 QPS 下 GC 会成为瓶颈。**池化是 Netty 系项目的标准应对**。
- **`NoWritableLedgerDirException` 是「磁盘故障」的第一信号。** 它在轮转时抛出，此时写入应快速失败而非静默丢弃。**主核的 `ENOSPC` 处理同样是「快速失败 + 明确错误」**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是**单文件、单进程、有明确 LSN**：`wal_append_xid` 追加一条记录，LSN 单调递增，「已刷盘到哪个 LSN」由 `flush_lsn` 精确表达。BookKeeper 的 Journal 要额外维护：`LastLogMark`（检查点）、两级写入（Journal → EntryLog）、轮转与旧文件删除、`ackBeforeSync` 的语义分支。**同一个「预写日志」的需求，在主核里是「追加 + flush_lsn」，在 BookKeeper 里是「追加 + 检查点 + 搬运 + 轮转 + 四种 ack 时机」。** 主核之所以简单，是因为它「日志即最终存储的一部分」（数据页可以随时从 WAL 重放得到）；BookKeeper 之所以复杂，是因为它的最终存储（EntryLog）结构不同（按 ledger 组织），**日志与最终存储是两套格式，必须有「搬运 + 检查点」这一层**。这是「日志结构存储」与「页式存储」的根本差异。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/Journal.java` —— 预写日志。`Journal`（类）、`logAddEntry`（两个重载，含 `ackBeforeSync`）、`ForceWriteRequest`（刷盘请求）、`LastLogMark`（检查点，含 `markLog` / `rollLog` / `setCurLogMark`）、`LogMark`（文件 id + 偏移）、`PADDING_MASK = -0x100`、`MB` / `KB`、`LAST_MARK_DEFAULT_NAME = "lastMark"`、`journalThreadName = "BookieJournal"`、三处 Recycler。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/storage/EntryLogger.java` —— 最终存储的抽象。`EntryLogger`、`long addEntry(long ledgerId, ByteBuf buf)`。
- 存储管理：`bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/EntryLogManager.java` / `EntryLogManagerBase.java` / `EntryLogManagerForSingleEntryLog.java` / `EntryLogManagerForEntryLogPerLedger.java`（单文件 vs 每 ledger 一文件的两种策略）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 存储：Journal 与 EntryLog](https://bookkeeper.apache.org/docs/getting-started/concepts)
- [BookKeeper 配置：journalSyncData 与 ackBeforeSync](https://bookkeeper.apache.org/docs/reference/config)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的 Journal 代表两种「预写日志」形态。对照两者，给 agent 五条工程启示：

1. **先问「日志是最终存储的一部分，还是需要搬运」。** 主核的 WAL 可以不搬运（数据页从 WAL 重放）；BookKeeper 的 Journal 必须搬进 EntryLog（格式不同）。**需要搬运就必须有「检查点 + 轮转 + 删除」三件套**。
2. **`ackBeforeSync` 把持久性选择权交给调用方。** 主核的 `synchronous_commit` 是同一性质的旋钮。**不要硬编码一种持久性策略**。
3. **检查点状态越小越好。** 16 字节（两个 long）足够表达「处理到哪」。**主核的 checkpoint 记录也应尽量精简**。
4. **`markLog()` 返回副本，避免快照被后续推进污染。** 主核取 checkpoint 位置时同样应先快照再推进。
5. **高频路径的对象池化是真实需求，不是过早优化。** 三处 Recycler 说明 GC 在高吞吐下确实是瓶颈。**主核若做高 QPS 路径（如协议解析），对象复用同样必要**。
