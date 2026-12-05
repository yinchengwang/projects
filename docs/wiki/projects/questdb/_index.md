---
project: questdb
page_type: overview
display_name: QuestDB
repo: https://github.com/questdb/questdb
license: Apache-2.0
language: Java
stars: 17546
stars_as_of: 2026-11-23
refs:
  - path: core/src/main/java/io/questdb/cairo/TableUtils.java
    symbols: [TableUtils, TXN_FILE_NAME, META_OFFSET_PARTITION_BY]
  - path: core/src/main/java/io/questdb/griffin/SqlCompilerImpl.java
    symbols: [SqlCompilerImpl, compile, optimise]
  - path: core/src/main/java/io/questdb/cairo/TableWriter.java
    symbols: [TableWriter, o3Commit, commit00]
---
## 一句话职责

QuestDB 是一个**面向时序的列式数据库**：表落成文件系统目录、分区落成子目录、列落成一对 `.d`/`.i` 文件，全部通过 `mmap` 映射进进程地址空间，用 `Unsafe` 直接寻址；写入走「追加 + commit 发布 `_txn`」，WAL 表另有一条「段 + sequencer 定序 + 异步应用」的路径；查询走「解析 → 模型改写 → 生成 `RecordCursorFactory` 树」，并为时序特化出 ASOF JOIN 的十余种游标。它的设计原则在仓库 `AGENTS.md` 里被写成四条：数据路径零 GC、不引第三方 Java 依赖、性能关键路径下沉 C/C++、列式存储。

## 机制是什么

这套系统可以按「数据长什么样 → 怎么写 → 怎么索引 → 怎么查 → 怎么接网络」切成 10 个机制页、5 个组。

**A 列式存储与原生布局。** 一张表就是一个目录：表级元数据是 `_meta`（固定偏移的二进制结构）、`_txn`（事务与分区表）、`_cv`（列版本），每个时间分区一个以边界命名的子目录，目录内每列一对 `.d` / `.i` 文件；分区粒度由 `PartitionBy` 的 11 个枚举整数决定（`MINUTE_5` 到 `YEAR`）。往下一层，所有列文件都通过 `Files.mmap` → JNI `mmap0` 以 `MAP_SHARED` 映射，读写一律 `Unsafe`；变长列的 aux 结构在 `column_type.h` 里逐字段复述，靠 `#pragma pack(1)` 保证跨语言对齐。

**B 写入与持久化。** `TableWriter` 是唯一写者，`commit0` 依次处理半行回滚、O3 合并、行数统计、`commit00` 五步发布（更新索引 → 刷列 → 提交 `_cv` → 挂列版本 → 提交 `_txn`），最后由 `TxnScoreboard` 的读者登记决定旧分区能否删。WAL 表则把写入拆成三段：`WalWriter` 追加段与事件、`TableSequencer` 分配 `seqTxn`、`ApplyWal2TableJob` 按序重放进列文件，失败则 `suspendTable` 熔断。

**C 索引与去重。** symbol 列是两级结构：`SymbolMapWriter` 把字符串折叠成 `int` key（`.c` 字符 + `.o` 偏移），`BitmapIndexWriter` 为每个 key 维护分块行号链（`.k` 64 字节头 + 每 key 32 字节条目，`.v` 值块）；索引类型是 `IndexType` 的枚举字节（`BITMAP` / `POSTING` / `POSTING_DELTA` / `POSTING_EF`）。去重做在提交路径上：`Vect` 的 native 方法按 `isSkipMode` 决定「留组尾（UPSERT）」还是「留组首（SKIP）」，比较器按列类型特化到 `dedup_comparers.h`。

**D 查询编译与优化。** `SqlParser.parse` 产出 `IQueryModel` 模型树，`SqlOptimiser.optimise` 做模型改写（并把「ORDER BY 是否被消掉」暴露成 `isOrderByCleared()`），`SqlCodeGenerator.generateSelect` 按 `SELECT_MODEL_*` 九分支生成工厂树。区间下推由 `WhereClauseParser.extract` 抽成 `IntrinsicModel`，它带 `TRUE`/`FALSE`/`UNDEFINED` 三值状态，空集能直接短路整条计划。

**E 时序 JOIN 与协议。** ASOF JOIN 有十余个游标工厂，由 `generateJoinAsof` 按「从表是否支持 `TimeFrameCursor`、是否单 symbol、有没有 `asof_dense`/`asof_index`/`asof_linear` hint」分级选择，抽象基类 `AbstractAsOfJoinFastRecordCursor` 用 `lookaheadTimestamp` 做盲扫 + 双向切帧。网络层有 pgwire（`PGConnectionContext` + `PGPipelineEntry` 的可中断状态机 + `TypesAndSelect` 编译缓存）与 HTTP/JSON（`HttpConnectionContext.handleClientOperation` 的读/写/心跳分派 + `JsonQueryProcessor` 的结果类型函数表）。

## 怎么实现的

**盘点范围。** `.cache/repos/questdb`（codeload tarball，8390 个文件）：`core/src/main/java` 下 7173 个 `.java`、约 328.7 万行；`core/src/main/c` 下 `share/*.cpp` 约 1.65 万行、`share/*.h` 约 6.0 万行、平台 `*.c` 约 0.77 万行。单文件体量前几名是 `cairo/TableWriter`（约 2.5 万行）、`cairo/lv/LiveViewRefreshJob`（约 2.1 万）、`griffin/SqlOptimiser`（约 1.86 万）、`griffin/SqlCodeGenerator`（约 1.72 万）、`griffin/SqlParser`（约 1.1 万），以及字节数惊人的 `cairo/idx/PostingIndexWriter`（约 43.7 万字节）。

**10 页的编排与阅读顺序。** 先读 A 组建立「表在磁盘上长什么样、列在内存里长什么样」的地基；再读 B 组看写入如何从内存走到 `_txn`（直写）或从段走到应用（WAL）；C 组解释「为什么按 symbol 过滤很快」与「UPSERT 到底改了哪一行」；D 组回答「一段 SQL 怎么变成算子」与「为什么只扫了几个分区」；E 组收在时序特有的两处：ASOF 的游标梯度与协议的字节流形态。

**为什么是这 10 个。** 每一页的 refs 都能落到具体文件里的具体符号：`TableUtils.TXN_FILE_NAME`、`MemoryCMARWImpl.extend` 的 `mremap`、`TxWriter` 的 `TX_OFFSET_TXN_64`、`WalWriter.commitPrepared` 的行数校验、`BitmapIndexUtils.KEY_ENTRY_SIZE = 32`、`dedup.h` 的 `get_null_value`、`SqlCodeGenerator.generateSelect` 的九分支、`IntrinsicModel.FALSE`、`AsOfJoinFastRecordCursorFactory.getSqlAsOfJoinLookAhead`、`PGPipelineEntry` 的 `SYNC_DATA_SUSPENDED`。**没有一条 refs 是猜的**：每条都用词边界正则对着源码核过，manifest 生成器 `--verify` 报「失败 0 条」。

**本目录的结构。** `_manifest.yml` 是生成器产物（10 条 pages，5 组各 2 篇）；10 个机制页按 `a01`…`e02` 命名，文件名尾段与 `feature` 严格一致；每页恰好 7 个 `## ` 章节，顺序固定。

## 关键取舍

**源码事实：** 仓库 `AGENTS.md` 的「Key Design Principles」把四条原则写成硬约束——数据路径零 GC、不引第三方 Java 依赖、性能关键路径用 C/C++ 经 JNI、列式存储。落地形态是：`_meta` 用固定偏移（`META_OFFSET_PARTITION_BY` 在偏移 4），列文件只有 `.d`/`.i` 两种后缀，`Files.mmap` 固定 `MAP_SHARED` 且走 `mmapCache` 复用，`CommitMode` 有 `SYNC`/`ASYNC`/`NOSYNC`/`ADAPTIVE` 四档且 `DEFAULT = NOSYNC`，ASOF 有十余个游标工厂，pgwire 有 `TypesAndSelect` 编译缓存与可中断的 `SYNC_DATA_SUSPENDED` 状态。

**架构推论：**
- **「文件布局即数据模型」把元数据成本压到接近零。** 目录名就是分区键，`_txn` 里的分区表就是权威清单，读结构是按偏移取整数。代价是所有结构演进都要写版本分支（`META_OFFSET_METADATA_VERSION`）并维护旧表可读。
- **数据路径零 GC 换来了可预测延迟。** 代价是生命周期全手写：`Misc.free` 列表在 `SqlCodeGenerator.generateSelect` 的 catch 里能数出八项，漏一个就是原生内存泄漏（`Unsafe.recordMemAlloc` 是按 `MemoryTag` 记账的，泄漏能在指标上看见）。
- **把持久性做成四档枚举并落到 syscall。** `appliesColumnSync` 一个布尔函数决定「这次 commit 刷不刷」，`ADAPTIVE` 明确不刷已应用文件，理由是「WAL 持久 + durable epoch 重放」。这是把「耐久性」从隐含假设变成显式旋钮。
- **规则化优化器优于代价搜索。** `SqlOptimiser` 只做模型改写，不做成本比较；这换来了计划可预测与改写规则可单测，代价是「更优计划」只能靠新增规则或 hint 获得。
- **协议层自带可中断状态机。** 一次游标输出要能跨多次事件循环续写，且每次续写要重装「取消标志 / 内存跟踪器 / 执行资源」三个上下文组件。

**而有一处主核明显更强：** 主核 `engine/db/` 有真正的 catalog 层（`catalog/catalog.c` + `catalog_load.c` + `catalog_lock.c` + `catalog_stats.c`）：表、列、索引、统计是可查询的元数据行并配统一锁协议；有显式 MVCC（`txn/mvcc.c` + `txn/txn.c` + `txn/vacuum.c`）能给出「哪个事务写了这一行」；有显式缓冲池（`storage/pager.c` + `pager_frame.c` + `page.c`）带 pin 与替换策略；有通用 B+Tree 访问方法（`index/btree*.c` + `spi/index_am.h`）支持范围扫描与有序遍历；有带 CRC 的 WAL 与显式恢复截断（`wal/wal.c` + `wal_hdr.c` + `wal/recovery.c`）；还有独立的代价模块与 EXPLAIN（`query/exec_cost.c` + `query/exec_explain.c`）。QuestDB 在这些维度上分别是：三个按固定偏移布局的二进制元数据文件、文件指针快照式的可见性、交给内核的 mmap 页管理、只能回答等值的 bitmap 索引、无逐记录 CRC 的 WAL、规则化优化器。

## 源码落点

- **A-列式存储与原生布局**：`core/src/main/java/io/questdb/cairo/TableUtils.java`、`PartitionBy.java`、`TableReader.java`、`TableReaderMetadata.java`、`ColumnVersionWriter.java`；`core/src/main/java/io/questdb/cairo/vm/MemoryCMRImpl.java`、`MemoryCMARWImpl.java`、`core/src/main/java/io/questdb/std/Files.java`、`core/src/main/c/share/files.c`、`core/src/main/c/share/column_type.h`、`VarcharTypeDriver.java`。
- **B-写入与持久化**：`core/src/main/java/io/questdb/cairo/TableWriter.java`、`TxWriter.java`、`CommitMode.java`、`TxnScoreboard.java`、`O3PartitionJob.java`；`core/src/main/java/io/questdb/cairo/wal/WalWriter.java`、`WalEventWriter.java`、`WalTxnType.java`、`ApplyWal2TableJob.java`、`WalPurgeJob.java`、`wal/seq/TableSequencer.java`。
- **C-索引与去重**：`core/src/main/java/io/questdb/cairo/IndexType.java`、`idx/BitmapIndexWriter.java`、`idx/BitmapIndexUtils.java`、`SymbolColumnIndexer.java`、`SymbolMapWriter.java`、`core/src/main/java/io/questdb/std/BitmapIndexUtilsNative.java`、`core/src/main/c/share/bitmap_index_utils.cpp`；`core/src/main/java/io/questdb/std/Vect.java`、`core/src/main/c/share/dedup.cpp`、`dedup.h`、`dedup_comparers.h`、`ooo.cpp`、`DedupColumnCommitAddresses.java`。
- **D-查询编译与优化**：`core/src/main/java/io/questdb/griffin/SqlParser.java`、`SqlCompilerImpl.java`、`SqlOptimiser.java`、`SqlCodeGenerator.java`；`griffin/WhereClauseParser.java`、`griffin/model/IntrinsicModel.java`、`griffin/model/IntervalUtils.java`、`cairo/IntervalFwdPartitionFrameCursor.java`、`cairo/TimestampFinder.java`。
- **E-时序 JOIN 与协议**：`core/src/main/java/io/questdb/griffin/SqlHints.java`、`griffin/engine/join/AbstractAsOfJoinFastRecordCursor.java`、`AsOfJoinFastRecordCursorFactory.java`、`AsOfJoinRecordCursorFactory.java`、`AsOfJoinLightRecordCursorFactory.java`、`SymbolShortCircuit.java`；`cutlass/pgwire/PGConnectionContext.java`、`PGPipelineEntry.java`、`PGServer.java`、`cutlass/http/HttpConnectionContext.java`、`HttpServer.java`、`cutlass/http/processors/JsonQueryProcessor.java`。
- **项目级文档**：`AGENTS.md`（四条设计原则与入口点清单）、`core/src/main/java/io/questdb/cairo/CLAUDE.md`（O3 落在 parquet 分区上的行为、`_txn` / `_cv` 的交互）。

## 参考

- [QuestDB 官方文档：架构总览](https://questdb.com/docs/concept/architecture/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：存储模型与分区](https://questdb.com/docs/concept/partitions/)
- [QuestDB 官方文档：WAL 与持久性](https://questdb.com/docs/concept/wal/)

## 与主核 / AI 的关系

这套 wiki 的存在意义之一是给 agent 一个「可核对的骨架」。对照主核 `engine/db/`，给 agent 六条工程启示：

1. **先判断「这个知识属于哪一层」，再动手。** QuestDB 的同一件事会分散在三处：表结构在 `_meta`、可见性在 `_txn`、列版本在 `_cv`。主核把三者都收进 `catalog/`。agent 改代码前先问「我要改的这个事实由谁权威定义」，改错层会让一致性靠运气。
2. **优化必须有兜底分支。** `generateJoinAsof` 第一档是「不支持随机访问 → full fat join」，`HttpConnectionContext` 默认处理器是「拒绝」。主核的 `query/exec_cost.c` 选路径时同样要有一条「拿不准就走通用实现」的路，否则新数据形状直接失败。
3. **凡是「不报错但打折」的行为都要留带原因的常量。** `MADV_WILLNEED_REQUEST_SIZE = 128 KiB` 是被内核静默截断倒逼出来的；`WAL_DEDUP_MODE_NO_DEDUP` 注释写着「供将来使用」。这类知识不写下来就等于没有。
4. **零 GC / 手写生命周期意味着每处分配都要登记。** `SqlCodeGenerator.generateSelect` 的 catch 里八项 `Misc.free` 就是「分配点清单」。主核是 C 实现，同样的问题以 `free` 漏调的形式出现，且没有 `MemoryTag` 记账兜底——更需要集中的清理段。
5. **跨语言结构要互指注释。** `dedup.h` 说「Should match DedupColumnCommitAddresses.java」，Java 侧说「has to match `dedup_column` struct in dedup.cpp」。主核与 SDK 之间的共享结构（若有）同样应当两侧互指。
6. **「能不能被证伪」是选择设计的标准。** `IntrinsicModel` 的三值状态、`isOrderByCleared()`、`lastCommitDiverged` 默认 true——这些都是把「隐含判断」提升为可查询状态。agent 在做改写/优化/缓存时，优先选那种「错了能被断言抓到」的形态。
