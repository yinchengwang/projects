---
project: questdb
feature: symbol-bitmap-index
title: Symbol 与 bitmap 倒排索引
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cairo/IndexType.java
    symbols: [IndexType, BITMAP, POSTING, POSTING_DELTA, POSTING_EF]
  - path: core/src/main/java/io/questdb/cairo/idx/BitmapIndexWriter.java
    symbols: [BitmapIndexWriter, add, commit, zeroSkippedKeys]
  - path: core/src/main/java/io/questdb/cairo/idx/BitmapIndexUtils.java
    symbols: [BitmapIndexUtils, KEY_ENTRY_SIZE, KEY_ENTRY_OFFSET_VALUE_COUNT, getKeyEntryOffset]
  - path: core/src/main/java/io/questdb/cairo/SymbolColumnIndexer.java
    symbols: [SymbolColumnIndexer, index, rollback]
  - path: core/src/main/java/io/questdb/cairo/SymbolMapWriter.java
    symbols: [SymbolMapWriter, keyToOffset, getSymbolCount]
  - path: core/src/main/java/io/questdb/std/BitmapIndexUtilsNative.java
    symbols: [BitmapIndexUtilsNative, latestScanBackward0, findFirstLastInFrame0]
  - path: core/src/main/c/share/bitmap_index_utils.cpp
    symbols: [Java_io_questdb_std_BitmapIndexUtilsNative_latestScanBackward0, Java_io_questdb_std_BitmapIndexUtilsNative_findFirstLastInFrame0]
---
## 一句话职责

symbol 列在 QuestDB 里是**两级结构**：第一级把字符串折叠成 `int` key（`SymbolMapWriter` 维护 `.c` 字符文件与 `.o` 偏移文件），第二级为每个 key 维护一条递增的行号链（`BitmapIndexWriter` 维护 `.k` 键文件与 `.v` 值文件）。`SymbolColumnIndexer` 把这两级串在写入路径上：一行写进 symbol 列时先取/建 key，再把行号追加到该 key 的链尾。它不负责 SQL 侧「该不该用索引」，也不负责去重。它回答的问题是：**「某列的某个字符串值，出现在哪些行上」。**

## 机制是什么

**索引类型是一个枚举字节，不是布尔开关。** `IndexType` 里 `NONE = 0`、`BITMAP = 1`、`POSTING = 2`、`POSTING_DELTA = 3`、`POSTING_EF = 4`；`POSTING` 会「按 key 试探性编码 Elias-Fano 与 delta-FoR 两种行号编码，选更小的那个」。这个类型被打包进列元数据 long 的离散标志位（`META_FLAG_BIT_INDEXED`、`META_FLAG_BIT_IS_POSTING`、`META_FLAG_POSTING_VARIANT_MASK`），并且特意保留了 bit 2 / bit 3 给 `SYMBOL_CACHE` 与 `DEDUP_KEY`，好让 index 之前的老表不需要迁移。

**key 文件是「64 字节头 + 每 key 32 字节」。** `BitmapIndexUtils.KEY_FILE_RESERVED = 64`，`KEY_ENTRY_SIZE = 32`，`getKeyEntryOffset(key) = key * KEY_ENTRY_SIZE + KEY_FILE_RESERVED`。每个 key 条目里四个偏移是固定契约：`KEY_ENTRY_OFFSET_VALUE_COUNT = 0`（值个数，低位还兼作块内位置）、`KEY_ENTRY_OFFSET_FIRST_VALUE_BLOCK_OFFSET = 8`、`KEY_ENTRY_OFFSET_LAST_VALUE_BLOCK_OFFSET = 16`、`KEY_ENTRY_OFFSET_COUNT_CHECK = 24`（写入时的校验值，读者用它判断这条链是否被半写）。文件头里另有 `SIGNATURE = 0xfa`、`KEY_RESERVED_OFFSET_SEQUENCE`（1）、`VALUE_MEM_SIZE`（9）、`BLOCK_VALUE_COUNT`（17）、`KEY_COUNT`（21）、`SEQUENCE_CHECK`（29）、`MAX_VALUE`（37）。

**值文件是分块的。** 每个 key 的行号链不连续存，而是若干定长块串起来，块容量是 2 的幂（`blockValueCount`，`blockValueCountMod` 是其掩码）。`add` 的注释列了三种情形：最后一块还有空位、块已满要新开一块、`valueCount == 0` 表示这个 key 只是「稀疏添加」的副产品。

**symbol 侧是「字符文件 + 偏移文件」的经典字符串池。** `SymbolMapWriter` 的 `.o` 偏移文件头 64 字节（`HEADER_CAPACITY` 0、`HEADER_CACHE_ENABLED` 4、`HEADER_NULL_FLAG` 8），第 k 个 key 的偏移在 `keyToOffset(k) = HEADER_SIZE + k * 8`；`getSymbolCount = offsetToKey(offsetMem.getAppendOffset() - Long.BYTES)`。`SymbolMapWriter` 内部还持有一个 `BitmapIndexWriter`，注释说得很直白：「index writer 用来识别重复 symbol 值的尝试」。

**三个文件名的分工由 `IndexFactory` 统一。** `keyFileName` / `valueFileName` 按 `indexType` 分派到 `BitmapIndexUtils`（`.k` / `.v`）或 `PostingIndexUtils`；`keyFileName` 在 `columnNameTxn` 有值时会追加 `.` + 事务号，于是「改列时索引文件也是新文件名」这条规则与列文件一致。

## 怎么实现的

**写一个 key-行号对就是两条游标操作。** `BitmapIndexWriter.add(int key, long value)`：`assert key > -1`，算出 `getKeyEntryOffset(key)`，若 `key < keyCount` 则读 `LAST_VALUE_BLOCK_OFFSET` 与 `VALUE_COUNT`，用 `valueCount & blockValueCountMod` 算出块内位置；位置 > 0 直接写该块；否则要开新块。稀疏 key（例如先写 key=1000 而 0..999 都不存在）会把中间条目的值个数留 0，后面读到时必须按「空链」处理——这是 `zeroSkippedKeys` 存在的理由。

**提交是「发布 + 按 commit mode 刷」，不是一次 fsync。** `BitmapIndexWriter.commit()` 只做一件事：`if (CommitMode.appliesColumnSync(commitMode)) sync(commitMode == CommitMode.ASYNC)`。`IndexWriter.setCommitMode` 的注释解释了这个设计：「把属主的 commit mode 传进来，让 `commit()` 按属主提交的档位刷——尚未进入 adaptive 的表在 SYNC 档跑，而实例整体是 ADAPTIVE」。也就是说索引刷盘的强度永远与数据文件同步，不会出现「索引持久、数据不持久」。

**写入的原子性靠 sequence + storeFence，而不是锁。** 初始化时 `keyMem.putLong(SEQUENCE, 1)`、`Unsafe.storeFence()`、写 `VALUE_MEM_SIZE`、再写 `SEQUENCE_CHECK`；每次改完值文件 `updateValueMemSize` 会自增 `SEQUENCE`、fence、再写新的 `VALUE_MEM_SIZE`。读者读两侧的 `SEQUENCE` 与 `SEQUENCE_CHECK` 是否一致来判断「我看到的是一致的快照吗」。`add` 的注释对外承诺：「就并发读而言，索引是原子更新的」。

**建索引可以重来。** `IndexWriter` 接口里给了明确的调用范式：`discardForRebuild()` → 循环 `add(key, rowId)` → `commit()` 当「全新的 gen 0」→ `seal()` 轮转值文件；另有 `closeNoTruncate()` 供「不想清空已有文件」的场景。

**读取侧把重活交给 JNI。** `BitmapIndexUtilsNative.latestScanBackward0` 的签名有 11 个参数：键内存与大小、值内存与大小、args 内存、`unIndexedNullCount`、`maxValue`、`minValue`、`frameIndex`、`blockValueCountMod`——即把「整块映射的直接地址」交给 C++ 去走链，从而不在 Java 侧逐条解引用。`findFirstLastInFrame0` 是区间扫描版本，它带一个 `symbolIndexAddress` 参数：地址为 0 时说明该列没有索引，退化成全帧扫描。C++ 侧 `find_first_last_in_frame` 里有个值得记的启发式：`const int64_t step = std::max<int64_t>(32LL, indexLength / estimatedCount)`，注释解释「时序数据在时间上通常均匀分布，若 20 分钟内约 200 个索引元素、按 1 分钟采样，下一个值大约每 10 个元素出现一次；为了不退化成全扫描，最小步长取 32」。

**建索引是后台作业，不是写路径的一部分。** `ColumnIndexer` / `SymbolColumnIndexer` 的 `index(ff, dataColumnFd, loRow, hiRow)` 按行区间补索引，`rollback()` 用于放弃；`TableWriter.commit00` 里的 `updateIndexes()` 就是把本事务新增的行补进索引。`SymbolColumnIndexer` 的构造还有 `indexType` 重载，意味着同一套建索引框架可以建 bitmap 也可以建 posting。

**索引文件与数据文件同事务发布，但可以独立重建。** `SymbolMapWriter` 打开时会做一次「信任 `_txn` 而不是文件里的 key 数」的校正：`indexWriter.rollbackValues(keyToOffset(symbolCount - 1))`；catch 分支注释写明「若 `.o` 文件因磁盘卸载而损坏，不应截断 `.c` 及其他文件，否则会数据丢失」，所以走 `closeNoTruncate()` 再抛。

## 关键取舍

**源码事实：** `KEY_ENTRY_SIZE = 32` 且四个条目内偏移是硬契约，`KEY_ENTRY_OFFSET_COUNT_CHECK` 是写者留下给读者的校验值；`BitmapIndexWriter.commit()` 只按 `CommitMode.appliesColumnSync` 决定是否 `sync`，`ADAPTIVE` 下「发布不刷盘」；`latestScanBackward0` 把键/值内存地址与 `blockValueCountMod` 一起传进 C++；`findFirstLastInFrame0` 在 `symbolIndexAddress == 0` 时退化为全帧扫描；`SymbolMapWriter` 打开时用 `rollbackValues` 以 `_txn` 为准校正索引值文件。

**架构推论：**
- **把「键文件头 + 定长条目」做成硬契约，换来的是零解析的随机访问。** 查 key k 的条目就是一次乘法加一次加法，不需要任何索引结构。代价是每条目只有 32 字节，字段一多就得挤（`VALUE_COUNT` 的低位被迫兼作块内位置）。
- **写者不做锁，靠 sequence/check 让读者自校验。** 这避免了读写互斥的代价，但把「发现不一致」的责任推给读者，且无法防止读者读到「合法但不一致」的中间态——只能靠重试。
- **索引刷盘强度跟随数据文件的 commit mode。** 这是一个正确性优先于性能的选择：单独给索引提速会造成「索引说有、数据没有」的持久化错位。
- **把链遍历放进 C++ 是必要的。** Java 侧逐条解引用会产生大量边界检查与调用开销；JNI 只需一次调用就能走完整条链。代价是每个索引查询都要跨越 JNI 边界，参数表因此长到 11 个。
- **建索引能重来（`discardForRebuild` / `closeNoTruncate`）是运维必需。** 索引是派生数据，损坏时应该重建而不是让整张表不可读。`SymbolMapWriter` 那条「不要截断 `.c`」的注释正是这条判断的具体落地。

**而有一处主核明显更强：** 主核 `engine/db/src/index/` 是一套**通用的 B+Tree 索引访问方法**（`btree.c`、`btree_insert.c`、`btree_delete.c`、`btree_search.c`、`btree_page.c`、`btree_cursor.c`），通过 `spi/index_am.h` 定义访问方法接口，任何列（不只是 symbol）都能挂，且支持范围扫描、有序遍历、删除与页分裂。QuestDB 的 bitmap 索引只能回答「等于某个 key 的行号集合」，**不支持范围谓词与有序返回**（要范围就得靠时间分区裁剪 + 全扫），而且删除行时索引项的清理靠 `zeroSkippedKeys` 之类的补丁式逻辑而不是索引自身的事务化删除。主核 `index/index_key.c` 还统一定义了索引键的编码，而 QuestDB 的键编码散在 `BitmapIndexUtils` 与 `PostingIndexUtils` 两套里。

## 源码落点

- `core/src/main/java/io/questdb/cairo/IndexType.java` —— `NONE = 0` / `BITMAP = 1` / `POSTING = 2` / `POSTING_DELTA = 3` / `POSTING_EF = 4`，以及「索引类型被打包进列元数据 long 的离散标志位、保留 bit 2/3 给 `SYMBOL_CACHE` 与 `DEDUP_KEY`」的注释。
- `core/src/main/java/io/questdb/cairo/idx/BitmapIndexUtils.java` —— `KEY_FILE_RESERVED = 64`、`KEY_ENTRY_SIZE = 32`、四个 `KEY_ENTRY_OFFSET_*`、`KEY_RESERVED_OFFSET_*` 头偏移族、`SIGNATURE = 0xfa`、`getKeyEntryOffset`、`keyFileName` / `valueFileName`（`.k` / `.v` 加可选的事务号后缀）、`BLOCK_HOP_BUDGET_EXHAUSTED`。
- `core/src/main/java/io/questdb/cairo/idx/BitmapIndexWriter.java` —— `add` 的三种情形注释、`commit` 只做 `appliesColumnSync` 判断、`updateValueMemSize` 的 sequence + storeFence 序列、`zeroSkippedKeys` 与 `SKIPPED_KEYS_MAX_DATA_RUNS` / `SKIPPED_KEYS_SEEK_MIN_BYTES` 两个阈值。
- `core/src/main/java/io/questdb/cairo/SymbolColumnIndexer.java` —— `index(FilesFacade, long, long, long)` 的行区间补建、`rollback`、`indexType` 重载构造。
- `core/src/main/java/io/questdb/cairo/SymbolMapWriter.java` —— `HEADER_CACHE_ENABLED` / `HEADER_CAPACITY` / `HEADER_NULL_FLAG` / `HEADER_SIZE`、`keyToOffset`、`getSymbolCount`、打开时的 `rollbackValues` 校正与「不要截断 `.c`」的注释、`mergeSymbols`、内部持有一个 `BitmapIndexWriter`。
- `core/src/main/java/io/questdb/std/BitmapIndexUtilsNative.java` 与 `core/src/main/c/share/bitmap_index_utils.cpp` —— `latestScanBackward0` 的 11 参数签名、`findFirstLastInFrame0` 的 `symbolIndexAddress` 退化分支、`step = max(32, indexLength / estimatedCount)` 的启发式。

## 参考

- [QuestDB 官方文档：索引类型与 INDEX 子句](https://questdb.com/docs/concept/indexes/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：SYMBOL 类型](https://questdb.com/docs/concept/symbol/)

## 与主核 / AI 的关系

主核 `engine/db/src/index/` 是通用的 B+Tree 访问方法，QuestDB 的 bitmap 只做「等值 → 行号集」。这个对照给 agent 五条工程启示：

1. **索引该通过访问方法接口挂，而不是每种列一套。** 主核 `spi/index_am.h` 让 B+Tree 能被任意列使用；QuestDB 的 `IndexFactory` 虽也做类型分派，但 bitmap 与 posting 两条实现各自定义键文件格式，语义无法统一（一个只有等值，一个能编行号）。给主核加新索引类型时，应把「能回答哪些谓词」写进接口契约，而不是让调用方按类型分支。
2. **定长条目 + 固定头是随机访问的极致，但要接受字段挤位。** `KEY_ENTRY_SIZE = 32` 逼得 `VALUE_COUNT` 的低位兼作块内位置。主核 `index/btree_page.c` 用页内 slot 数组解决同类问题，优点是可扩展，缺点是单次访问多一层间接。
3. **读者自校验（sequence/check）能免锁，但不能免重试。** `COUNT_CHECK` 与 `SEQUENCE_CHECK` 让读者发现半写状态，代价是每个读路径都要写「不一致就重来」。主核 `common/latch.c` 选择显式读写锁，语义更简单但争用更贵。做 agent 侧并发改动时要能说清选的是哪一侧。
4. **派生数据必须能重建。** `discardForRebuild` / `closeNoTruncate` / `index(ff, fd, loRow, hiRow)` 三者构成「索引坏了就重建」的闭环。主核的索引若要支持在线重建，同样需要「按行区间补建」这一粒度，而不是只能整表重建。
5. **把热路径下沉到 C/C++ 时，参数表就是接口契约。** `latestScanBackward0` 的 11 个参数把「键区、值区、块掩码、帧号、未索引 null 数、最大/最小值」一次性交代清楚，避免多次 JNI 往返。主核若要给索引扫描加速，同样应把「一次调用走完整条链」作为目标，而不是逐行跨界。
