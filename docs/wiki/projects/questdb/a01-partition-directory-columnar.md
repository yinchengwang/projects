---
project: questdb
feature: partition-directory-columnar
title: 列式存储与分区目录
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cairo/TableUtils.java
    symbols: [setSinkForNativePartition, TXN_FILE_NAME, COLUMN_VERSION_FILE_NAME, META_OFFSET_PARTITION_BY, FILE_SUFFIX_D, FILE_SUFFIX_I, PARTITION_LAST_SQUASH_TIMESTAMP_FILE]
  - path: core/src/main/java/io/questdb/cairo/PartitionBy.java
    symbols: [setSinkForPartition, getMinutes, MINUTE_5, parsePartitionDirName]
  - path: core/src/main/java/io/questdb/cairo/TableReader.java
    symbols: [TableReader, openPartition, getPartitionRowCount, PARTITIONS_SLOT_OFFSET_SIZE, PARTITIONS_SLOT_OFFSET_NAME_TXN]
  - path: core/src/main/java/io/questdb/cairo/TableReaderMetadata.java
    symbols: [TableReaderMetadata, META_OFFSET_VERSION, applyTransition]
  - path: core/src/main/java/io/questdb/cairo/ColumnVersionWriter.java
    symbols: [ColumnVersionWriter, commit]
---
## 一句话职责

QuestDB 把一张表落成**文件系统上的一个目录**：目录根放表级元数据，每个时间分区一个以分区边界命名的子目录，子目录里每列一对列文件。`TableUtils` 定义这套名字与偏移，`PartitionBy` 决定「一个时间戳属于哪个分区」，`TableReader` 在打开表时把这套目录重新读成内存里的槽位表。它不决定列文件怎么映射进内存（那是 `MemoryCMRImpl` 的活），也不决定什么时候发布新分区（那是 `TableWriter.commit` 的活）——它只回答「这张表在磁盘上长什么样、某个时间戳的数据应该去哪个目录里找」。

## 机制是什么

**表根目录的文件清单是硬编码常量。** `TableUtils` 里逐个声明：`_meta`（表结构）、`_meta.prev` 与 `_meta.swp`（改表结构时的原子替换件）、`_txn`（`TXN_FILE_NAME`，事务与分区表）、`_cv`（`COLUMN_VERSION_FILE_NAME`，列版本）、`_name`（表名兜底）、`_txn_scoreboard`（读者登记簿）、`.checkpoint`（checkpoint 目录）、`_pm` 与 `data.parquet`（Parquet 分区）。命名上有个细节：`_meta` 是不可变文件，「更新」靠写 `_meta.swp` 再原子 rename，所以读者总能 mmap 到一个完整版本。

**`_meta` 是一段带固定偏移的结构体，不是文本。** `META_OFFSET_PARTITION_BY` 在偏移 4，`META_OFFSET_TIMESTAMP_INDEX` 在 8，`META_OFFSET_VERSION` 在 12，`META_OFFSET_TABLE_ID` 在 16，`META_OFFSET_MAX_UNCOMMITTED_ROWS` 在 20，`META_OFFSET_O3_MAX_LAG` 在 24，`META_OFFSET_METADATA_VERSION` 在 32，`META_OFFSET_WAL_ENABLED` 在 40，之后依次是 TTL、表格式、去重模式，列类型区从 `META_OFFSET_COLUMN_TYPES`（128）开始，每列固定 `META_COLUMN_DATA_SIZE`（32）字节。于是「读一张表的结构」只是一串按偏移取整数，没有解析成本。

**分区粒度是枚举整数，共 11 种。** `PartitionBy` 里 `DAY = 0`、`MONTH = 1`、`YEAR = 2`、`NONE = 3`、`HOUR = 4`、`WEEK = 5`、`NOT_APPLICABLE = 6`，以及六个亚小时档 `MINUTE_5`（7）到 `MINUTE_30`（11）。`getMinutes` 只对亚小时档返回 5/10/15/20/30，其余返回 0——因为只有亚小时档的目录名需要写分钟。

**列文件的扩展名只有两种。** `FILE_SUFFIX_D` 是 `.d`（数据），`FILE_SUFFIX_I` 是 `.i`（索引）。固定长度列一对文件就够；VARCHAR/ARRAY 等变长类型另有 aux 文件，由 `ColumnTypeDriver` 的 `getAuxVectorOffset` 计算行偏移。

## 怎么实现的

**分区目录名由一层格式化委托生成。** `TableUtils.setSinkForNativePartition` 先调 `PartitionBy.setSinkForPartition`，后者查 `getPartitionDirFormatMethod` 拿到该时间精度 + 该分区粒度的 `DateFormat`，把时间戳格式化进 sink；非分区表则直接写常量 `DEFAULT_PARTITION_NAME`（字符串 `default`）。回到 `setSinkForNativePartition` 后，若 `nameTxn > -1` 再补一个 `.` 加事务号——这就是目录名可能形如 `2024-01-01.5` 的来源，`.5` 表示这个分区当前有效的是第 5 次重命名。反向解析由 `parsePartitionDirName` 负责，它把目录名还原成时间戳。

**读者侧把分区读成一张 LongList 槽位表。** `TableReader` 的 `openPartitionInfo` 是一块按 `PARTITIONS_SLOT_SIZE` 切槽的长整型数组，每槽记录分区时间戳、行数、格式（native / parquet）、`PARTITIONS_SLOT_OFFSET_NAME_TXN`（目录名后缀）、活跃列是否已打开、以及两个校验位（`_cv` 版本与 parquet 文件大小）。`getPartitionRowCount` 直接查表，`openPartition` 按需打开该分区的列文件并按 `keepOpen` 上限淘汰最老的——**打开是惰性的，且可淘汰**，这让一张有几千个分区的表不会同时占几千份 fd。

**列版本单独记账。** `_cv` 由 `ColumnVersionWriter` 维护：新加列、删列、列顶（column top，即某分区在该列上还没写数据的那一段）都记在里面。`ColumnVersionWriter.commit` 与 `_txn` 的提交是两个文件两次落盘，读者靠槽位里的 `indexCheckCv` 判断「我读到的列版本是否还是最新」，不一致就重开。`TableReaderMetadata.applyTransition` 则是「表结构在读者眼皮底下被改了」时的过渡索引，让一次查询可以继续用旧结构读完。

**Parquet 分区是同一套目录的第二形态。** `data.parquet` 与 `_pm`（元数据）、`_pm.staging`、`data.parquet.staging` 都在分区目录里；`.squash_ts`（`PARTITION_LAST_SQUASH_TIMESTAMP_FILE`）记录上一次 squash 的时间。也就是说「分区目录」这个抽象同时容纳了原生的 `.d` + `.i` 与单个 Parquet 文件，读者只看槽位里的 format 位。

## 关键取舍

**源码事实：** 表结构用固定偏移的二进制 `_meta`（列类型区从偏移 128 开始，每列 32 字节），分区粒度是 11 个枚举整数，列文件只有 `.d` / `.i` 两种后缀，分区目录名靠 `DateFormat` 格式化再加可选的 `.nameTxn` 后缀，读者的分区表是 `openPartitionInfo` 这个按 `PARTITIONS_SLOT_SIZE` 切槽的 `LongList`，并且 `openPartition` 受 `keepOpen` 上限约束会淘汰。

**架构推论：**
- **「表 = 目录、分区 = 子目录、列 = 文件」把元数据成本压到了零。** 没有额外的 catalog 服务或索引文件来描述「有哪些分区」：目录名就是分区键，`_txn` 里的分区表就是权威清单。代价是改分区边界只能靠重命名目录（`.nameTxn`），而不能改一行元数据。
- **`_meta` 用固定偏移而不是自描述格式。** 这让读结构变成按偏移取整数，可以零分配地反复读；代价是每加一个字段都要在 `META_OFFSET_*` 里追加常量并处理旧版本兼容（`META_OFFSET_METADATA_VERSION` 就是为此存在）。
- **`.d` / `.i` 分离，索引不是可选插件而是并列文件。** 索引文件的 commit 与数据文件同事务，避免了「数据落了、索引没落」这种需要单独修复的状态。
- **惰性打开 + 淘汰。** 一张几千分区的表若全打开会耗尽 fd；`keepOpen` 上限把「打开的分区数」变成可调旋钮，代价是跨分区扫描时可能反复开关。
- **Parquet 与原生格式共用目录抽象。** 这避免了「两套表」的复杂度，但也让每个读路径都要看 format 位分支。

**而有一处主核明显更强：** 主核 `engine/db/` 有真正的 catalog 层（`catalog/catalog.c`、`catalog_load.c`、`catalog_lock.c`、`catalog_stats.c`），表、列、索引、统计信息是**可查询的元数据行**，由统一的加锁协议保护，`catalog_lock.c` 里能看清一把锁覆盖哪些元数据操作；QuestDB 的元数据散在 `_meta` / `_cv` / `_txn` 三个文件里，跨文件一致性靠读者侧的校验位（`indexCheckCv`）事后发现，而不是靠一把锁事先保证。主核的 `storage/pager.c` 与 `storage/page.c` 也把「一页属于哪个文件」抽象成统一的 pager 接口，而 QuestDB 的「分区目录」语义只存在于几条路径拼接函数里，没有单一权威。

## 源码落点

- `core/src/main/java/io/questdb/cairo/TableUtils.java` —— 全部表级与分区级文件名常量（`TXN_FILE_NAME`、`COLUMN_VERSION_FILE_NAME`、`FILE_SUFFIX_D`、`FILE_SUFFIX_I`、`PARTITION_LAST_SQUASH_TIMESTAMP_FILE`、`PARQUET_PARTITION_NAME` 等）、`_meta` 的偏移常量族（`META_OFFSET_PARTITION_BY` / `META_OFFSET_VERSION` / `META_OFFSET_COLUMN_TYPES` / `META_COLUMN_DATA_SIZE`）、`setSinkForNativePartition`、`createTable` 的多层重载、`setTxReaderPath`。
- `core/src/main/java/io/questdb/cairo/PartitionBy.java` —— 11 个分区粒度常量、`getMinutes`、`getPartitionDirFormatMethod`、`setSinkForPartition`、`parsePartitionDirName`、`isPartitioned`、`validateTtlGranularity`。
- `core/src/main/java/io/questdb/cairo/TableReader.java` —— `openPartitionInfo` 槽位表与 `PARTITIONS_SLOT_OFFSET_*` 常量、`openPartition` / `openPartition0`、`getPartitionRowCount`、`keepOpen` 淘汰逻辑、`openColumnFiles`。
- `core/src/main/java/io/questdb/cairo/TableReaderMetadata.java` —— `_meta` 的 mmap 与私有拷贝注释、`META_OFFSET_METADATA_VERSION` 版本比较、`applyTransition` / `applyTransitionFrom`。
- `core/src/main/java/io/questdb/cairo/ColumnVersionWriter.java` —— `_cv` 的 `commit`、commit-mode 传递、`fsync` 强化路径。
- `core/src/main/java/io/questdb/cairo/ColumnTypeDriver.java` 与 `VarcharTypeDriver.java` —— 变长列的 `getAuxVectorOffset` / `appendNull` 契约。

## 参考

- [QuestDB 官方文档：存储模型与分区](https://questdb.com/docs/concept/partitions/)
- [QuestDB GitHub 仓库](https://github.com/questdb/questdb)
- [QuestDB 官方文档：CREATE TABLE 的 PARTITION BY 子句](https://questdb.com/docs/reference/sql/create-table/)

## 与主核 / AI 的关系

主核 `engine/db/` 把元数据做成可查询的 catalog 行并配统一锁协议，QuestDB 把元数据做成三个按固定偏移布局的二进制文件。这个对照给 agent 五条工程启示：

1. **固定偏移的二进制元数据是「读放大为零」的极端做法，但要付兼容性预算。** `_meta` 每加一个字段就得追加 `META_OFFSET_*` 常量、抬 `META_OFFSET_METADATA_VERSION`、并在读取处写旧版本分支。主核 `engine/db/src/catalog/catalog_load.c` 用可扩展的行格式换来了免迁移，代价是要解析。做 agent 侧改动时，先判断这个结构属于哪一类，别在固定偏移结构上顺手插字段。
2. **「目录名即分区键」要求重命名是原子语义。** QuestDB 用 `.nameTxn` 后缀表达「这个分区当前是第几次重命名」，任何改写都写新目录再发布新事务号。主核 `engine/db/src/storage/heap.c` 若要做分区，同样必须先把「新版本写完整、再原子切换」写成不变量，否则崩溃会留下半个分区。
3. **惰性打开 + 上限淘汰是把 fd 用量变成可调旋钮的关键。** `TableReader` 的 `keepOpen` 就是这个旋钮。主核的 `storage/pager.c` 有页面缓存但没有「按分区整体打开/关闭」这一级，跨分区扫描时容易把 fd 打满——这是 agent 实现分区扫描时最容易漏的一层。
4. **跨文件一致性要有显式的校验位，而不是只靠「按顺序写」。** `_cv` 与 `_txn` 是两个文件，读者靠槽位里的版本校验位发现不同步。主核的 `txn/mvcc.c` 用 xid 做可见性判断，本质上也是「先读一个版本号再决定信不信」，思路一致，但主核把版本号放在一个地方，QuestDB 放在两处并靠读者比对。
5. **一个目录抽象容纳两种物理格式，省掉了「两套表」的复杂度，但每个读路径都要看 format 位。** 主核若要接 Parquet 之类的第二格式，建议学这一手：让 format 成为分区级属性而不是表级属性，这样同一张表可以逐分区迁移（QuestDB 的 `_pm` / `data.parquet` 与 `.d` / `.i` 并存就是证据）。
