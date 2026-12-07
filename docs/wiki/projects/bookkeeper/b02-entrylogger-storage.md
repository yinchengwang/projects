---
project: bookkeeper
feature: entrylogger-storage
title: EntryLog 分文件存储与位置索引
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/storage/EntryLogger.java
    symbols: [EntryLogger, addEntry]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/FileInfo.java
    symbols: [FileInfo]
---
## 一句话职责

EntryLog 是 bookie 的最终存储：条目按「日志文件」组织，每个文件有固定大小上限，写满换新文件。要读一个条目，必须先知道「它在哪个文件的什么偏移」——这个映射由 `LedgerCache` 维护。它不负责 Journal（预写日志），也不负责 ledger 元数据。

## 机制是什么

**EntryLog 是「物理文件 + 逻辑位置」的分离。** 条目写入时得到一个 `long entryLocation` —— 这个数字编码了「文件 id + 文件内偏移」。**读取时 `readEntry(long entryLocation)` 只需这一个 long**（另有重载 `readEntry(ledgerId, entryId, entryLocation)` 用于校验）。**一个 long 表达全部位置信息，是紧凑设计的关键**。

**`entryLocation` 的编码是「高位文件 id + 低位偏移」。** 这样「文件 id」与「偏移」合成一个 long，既省内存又便于比较。**具体位数分配取决于「最大文件数」与「最大文件大小」**。

**`LedgerCache` 是「ledger + entryId → entryLocation」的索引。** `putEntryOffset(long ledger, long entry, long offset)` 与 `getEntryOffset(long ledger, long entry)` 是它的两个核心方法。**本质是一张巨大的稀疏映射表**。

**索引不放在内存里全量维护 —— 它落盘在 `.idx` 文件里。** `LedgerCacheImpl` 是默认实现，用「分页的索引文件 + 内存中的页缓存」。**这样「百万 ledger × 每 ledger 千条」也能索引，不必全放内存**。

**索引缺失时可以重建。** 因为 EntryLog 文件是「自描述」的：每条记录有 `ledgerId`、`entryId`、长度。**扫一遍文件就能重建索引**（`scanEntryLog(entryLogId, scanner)` 就是干这个的）。**这是「索引是派生的、可重建」的设计**，比「索引是权威」健壮得多。

**`FileInfo` 是「每个 EntryLog 文件」的元数据对象。** 它有 `SIGNATURE = ByteBuffer.wrap("BKLE".getBytes(UTF_8)).getInt()` —— **文件头 4 字节是魔数 `BKLE`**（BookKeeper Ledger Entry？）。

**文件头版本 `V0 = 0` 与 `V1 = 1`，当前是 `CURRENT_HEADER_VERSION = V1`。** 说明格式演进过一次。**`START_OF_DATA = 1024` 意味着「数据从 1KB 偏移开始」** —— 头部预留 1KB 放元信息（文件 id、版本、创建时间等）。

**`NO_MASTER_KEY = -1` 是「未加密」的哨兵值。** EntryLog 支持加密，`masterKey` 是加密密钥的 id；`-1` 表示「没加密」。**用 -1 而非 0，因为 0 可能是合法的 key id**。

**`STATE_FENCED_BIT = 0x1` 是位标志，表示「该文件已被 fence」。** **这是「文件级 fencing」** —— 与 a02 篇的「ledger 级 fencing」不同层级。**文件被 fence 后不应再写入**（比如发生了 ledger 恢复）。

**`EntryLogManager` 有两个策略实现。** `EntryLogManagerForSingleEntryLog`（所有 ledger 写同一个/同一批文件）与 `EntryLogManagerForEntryLogPerLedger`（每个 ledger 独立文件）。**这是一个重要的架构选择**。

**单文件策略的优劣**：优点是「文件数少、顺序写效率高」；缺点是「删一个 ledger 的数据要扫描+重写整个文件」（因为数据混杂在一起）。

**每 ledger 一文件的优劣**：优点是「删一个 ledger 直接删文件」；缺点是「文件数爆炸」（百万 ledger = 百万文件），且小文件多导致 IO 效率低。

**`EntryLogManagerForEntryLogPerLedger` 里有 `maximumNumberOfActiveEntryLogs` 与 `entrylogMapAccessExpiryTimeInSeconds`。** 说明它用 LRU（`.expireAfterAccess(...)` 与 `.maximumSize(...)`）限制「同时活跃的文件句柄数」。**这是为了「文件数很多但打开的句柄数有限」**。

**`ENTRYLOGS_PER_LEDGER` 是一个 stats 指标。** `EntryLogsPerLedgerCounter` 统计「每个 ledger 平均用了多少文件」。**这个指标用于「判断策略是否合适」—— 若平均值很大，说明每 ledger 一文件策略产生了碎片**。

**写入路径的核心是「先追加数据，再更新索引」。** 顺序不能反 —— 若先更新索引，崩溃时会「索引指向不存在的数据」。**先写数据后写索引，崩溃时最坏情况是「数据存在但索引缺失」，可以重建**。

**`addEntry(long ledgerId, ByteBuf buf)` 返回 `long`（即 entryLocation）。** **返回的正是索引要存的值** —— 调用方拿到后写进 `LedgerCache`。

**旧文件的回收靠「检查索引是否还指向它」。** 删除一个 ledger 时，遍历它的索引条目，标记对应的 EntryLog 文件「有空洞」；文件全部条目都失效时才能删。**这就是为什么「单文件策略」删除困难** —— 文件里混杂多个 ledger 的数据，只要还有一个 ledger 要用就不能删。

## 怎么实现的

**写入路径**：`addEntry(ledgerId, buf)` → 取当前写入的 `EntryLogger`/`BufferedLogChannel` → 检查剩余空间（不足则切换新文件）→ 追加记录（头部含 ledgerId、entryId、长度 + 数据 + 校验）→ 返回 `entryLocation` → 调用方 `LedgerCache.putEntryOffset(ledgerId, entryId, entryLocation)` → Journal 路径确认后推进检查点。

**写入是「缓冲 + 批量刷盘」。** `BufferedLogChannel` 包一层缓冲，避免每条一次系统调用。**批量刷盘与 Journal 的 `ForceWriteRequest` 配合**。

**读取路径**：`getEntryOffset(ledger, entry)` 拿 `entryLocation` → `readEntry(entryLocation)` 解出「文件 id + 偏移」→ 打开该文件读到偏移 → 校验记录头（ledgerId/entryId 是否匹配）→ 返回数据。

**读取要「校验记录头」是因为索引可能过期。** 若某文件被重写（GC 后），索引可能指向旧位置。**校验失败说明需要重建或换副本**。

**`scanEntryLog` 是「全文件顺序扫」。** 它逐条解析记录头，把 `(ledgerId, entryId, location)` 交给 scanner。**用途有两个：重建索引、垃圾回收时判断「哪些条目还有效」**。

**垃圾回收（GC）的流程**：选定一个「最旧的文件」→ 扫描它 → 对每条记录查索引「这个位置还是它的当前位置吗」→ 不是则说明已过时，丢弃；是则搬进新文件并更新索引 → 全部处理完后删除旧文件。**这就是 EntryLog 的 compaction**。

**`EntryLogManagerForEntryLogPerLedger` 的「活跃文件 LRU」是必需的。** 若同时打开十万个文件句柄，会耗尽 fd 限制。**LRU 让「只有最近用到的文件保持打开」**。

**`maximumNumberOfActiveEntryLogs` 的默认值通常在几百到几千量级。** **它需要在「fd 限制」与「重复打开开销」之间平衡**。

## 关键取舍

**源码事实：** `FileInfo.SIGNATURE = ByteBuffer.wrap("BKLE".getBytes(UTF_8)).getInt()`（魔数 `BKLE`）；`CURRENT_HEADER_VERSION = V1`（`V0 = 0`、`V1 = 1`）；`START_OF_DATA = 1024`（头部 1KB）；`NO_MASTER_KEY = -1`；`STATE_FENCED_BIT = 0x1`；`LedgerCache` 接口有 `putEntryOffset(ledger, entry, offset)` 与 `getEntryOffset(ledger, entry)`；`EntryLogger` 有 `readEntry(long entryLocation)`、`readEntry(ledgerId, entryId, entryLocation)`、`scanEntryLog(entryLogId, scanner)`、`long addEntry(long ledgerId, ByteBuf buf)`；两个策略实现 `EntryLogManagerForSingleEntryLog` 与 `EntryLogManagerForEntryLogPerLedger`；后者用 `.expireAfterAccess(...)` 与 `.maximumSize(...)` 做 LRU。

**架构推论：**

- **「位置编码成一个 long」是内存效率的关键。** 若用 (fileId, offset) 两个 long，索引占用翻倍。**代价是「位数分配固定」，最大文件数与文件大小互相制约**。
- **索引是派生的、可重建 —— 这是健壮性的核心。** 若索引损坏，扫一遍文件就恢复。**对比「索引是权威」的设计，这种更抗故障**，代价是「重建耗时与数据量成正比」。
- **「先写数据后写索引」的顺序不可反。** 反了会产生「索引指向不存在数据」的悬空引用，读者会读到垃圾。**这是所有「数据+索引」结构的通病，顺序必须固定**。
- **单文件 vs 每 ledger 一文件，是「写效率」与「删效率」的直接对立。** 单文件写快删慢，每 ledger 一文件删快写慢（小文件多）。**没有两全的选择，只能按「删除频率」决定**。
- **每 ledger 一文件的「活跃文件 LRU」暴露了 fd 限制这个硬约束。** 十万 ledger 不可能同时打开十万文件。**这是「逻辑对象数」与「操作系统资源」之间的必然冲突**。
- **`STATE_FENCED_BIT` 的「文件级 fencing」比「ledger 级」更细。** 一个文件可能含多个 ledger 的数据，fence 某个文件意味着「这个文件不再接受写入」。**用于「该文件正在被 GC 或迁移」的场景**。
- **`START_OF_DATA = 1024` 的 1KB 头部预留是「为未来扩展留空间」。** 头部当前可能只用几十字节，剩下的是「后续版本可以加字段」的余地。**这种「预留 vs 紧凑」的选择，长期维护时预留更省事**。
- **`ENTRYLOGS_PER_LEDGER` 指标是「策略是否合适」的观察窗口。** 若平均一个 ledger 用了 50 个文件，说明碎片严重，应调整「文件大小」或「切换策略」。**没有这个指标，运维只能靠猜**。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储是**页 + B+ 树**：一个元组的位置由「页号 + 槽号」确定，页号由 B+ 树查到，**索引与数据在同一套 pager 下，不存在「索引文件与数据文件分离」**。BookKeeper 要维护：`entryLocation` 编码、`LedgerCache` 的 `.idx` 文件、索引可重建、文件级 fencing、GC 搬运。**同一个「按 id 找数据」的需求，在主核里是「B+ 树下降 + 页内定位」，在 BookKeeper 里是「查 .idx 找 location + 打开 EntryLog 文件 + 校验记录头」。** 主核之所以简单，是因为它的索引与数据「同一个事务、同一份文件集」；BookKeeper 之所以分离，是因为「追加写」让「数据位置随时在变」（GC 会搬），**索引必须独立于数据且可重建**。这是「只追加 + 后台重写」模型的必然产物。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/storage/EntryLogger.java` —— 最终存储。`EntryLogger`、`addEntry(long ledgerId, ByteBuf buf)`（返回 entryLocation）、`readEntry(long entryLocation)`、`readEntry(ledgerId, entryId, entryLocation)`（带校验）、`scanEntryLog(entryLogId, scanner)`（全扫，用于重建与 GC）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/FileInfo.java` —— 单个 EntryLog 文件的元数据。`FileInfo`、`SIGNATURE`（`BKLE`）、`V0` / `V1` / `CURRENT_HEADER_VERSION`、`START_OF_DATA = 1024`、`NO_MASTER_KEY = -1`、`STATE_FENCED_BIT = 0x1`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/LedgerCache.java` / `LedgerCacheImpl.java` —— 索引。`LedgerCache`（接口）、`putEntryOffset` / `getEntryOffset`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/EntryLogManager.java` / `EntryLogManagerBase.java` / `EntryLogManagerForSingleEntryLog.java` / `EntryLogManagerForEntryLogPerLedger.java` —— 两种文件组织策略。后者含 `maximumNumberOfActiveEntryLogs`、`entrylogMapAccessExpiryTimeInSeconds`、`EntryLogsPerLedgerCounter`。
- 上游：`bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/Journal.java`（见 b01 篇）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 存储：EntryLog 与索引](https://bookkeeper.apache.org/docs/getting-started/concepts)
- [BookKeeper 垃圾回收](https://bookkeeper.apache.org/docs/reference/config)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的 EntryLog 代表两种「数据定位」设计。对照两者，给 agent 五条工程启示：

1. **先问「索引是权威还是派生的」。** 主核的 B+ 树是权威（没有它无法定位）；BookKeeper 的 `.idx` 是派生的（可从数据重建）。**派生索引更抗损坏，代价是重建耗时**。
2. **「位置编码成一个整数」能大幅省内存。** BookKeeper 用 long 编码 (fileId, offset)。**主核的 `ItemPointerData`（页号 + 槽号）也是同一个思路**。
3. **「先写数据后写索引」的顺序必须固定。** 反了会产生悬空引用。**这是所有「数据 + 索引」结构的第一原则**。
4. **文件组织策略要按「删除模式」选。** 单文件写快删慢，每 ledger 一文件相反。**主核的表空间/文件组选择也应按「生命周期」而非「写入模式」决定**。
5. **要给「策略是否合适」留观测指标。** `ENTRYLOGS_PER_LEDGER` 让「碎片是否严重」可观测。**主核的 `pg_stat_user_tables.n_dead_tup` 是同类指标**。
