# -*- coding: utf-8 -*-
"""QuestDB 机制清单（时序数据库，Java + C++）。

盘点范围（`.cache/repos/questdb`，codeload tarball，8390 个文件）：
`core/src/main/java` 下 7173 个 `.java`、约 328.7 万行；`core/src/main/c` 下
`share/*.cpp` 约 1.65 万行、`share/*.h` 约 6.0 万行、平台 `*.c` 约 0.77 万行。

主要体量（按单文件行数）：`cairo/TableWriter` 约 2.5 万、`cairo/lv/LiveViewRefreshJob`
约 2.1 万、`griffin/SqlOptimiser` 约 1.86 万、`griffin/SqlCodeGenerator` 约 1.72 万、
`griffin/engine/functions/window/*Decimal*` 各 1.2-1.5 万、`griffin/SqlParser` 约 1.1 万、
`griffin/SqlCompilerImpl` 约 0.93 万、`PropServerConfiguration` 约 0.9 万、
`cairo/O3PartitionJob` 约 0.81 万、`cairo/idx/PostingIndexWriter` 约 43.7 万字节（巨型单体）。

QuestDB 的机制可归成五条主线：

1. **列式存储与分区目录**：一张表 = 一个目录，表级元数据在 `_meta` / `_txn` / `_cv`，
   每个分区一个以时间戳命名的子目录，目录内每列一对 `.d`（数据）+ `.i`（索引）文件；
   分区粒度由 `PartitionBy` 决定（`MINUTE_5` 到 `YEAR`）；
2. **原生内存布局与 mmap**：所有列文件通过 `Files.mmap` → JNI `mmap0` 映射进进程地址
   空间，Java 侧用 `MemoryCMRImpl` / `MemoryCMARWImpl` 包成「地址 + 长度」的游标，
   读写一律走 `Unsafe`，VARCHAR/ARRAY 的 aux 结构在 C 头文件里与 Java 侧逐字段对齐；
3. **写入与持久化**：`TableWriter` 管内存段与 commit，`TxWriter` 写 `_txn` 的 A/B 双槽，
   `O3PartitionJob` 用 `Vect` 的 C++ 例程做乱序合并；WAL 表则走 `WalWriter` → sequencer →
   `ApplyWal2TableJob` 异步应用；
4. **索引与去重**：`SymbolMapWriter` + `BitmapIndexWriter` 构成 symbol 到行号的倒排，
   查询侧用 `BitmapIndexFwdReader` / `BwdReader` 与 JNI 的 `latestScanBackward0`；
   DEDUP 的 UPSERT/SKIP 由 `Vect.dedupSortedTimestampIndex` 等 C++ 例程在 commit 路径上做；
5. **查询与协议**：`SqlParser` → `SqlOptimiser`（含 `WhereClauseParser` 的 intrinsic
   interval 下推）→ `SqlCodeGenerator`（生成 `RecordCursorFactory` 树），
   ASOF JOIN 有 linear / indexed / light / dense 等十余种游标工厂；
   对外暴露 pgwire、HTTP/JSON、ILP 三套协议。
"""

GROUP_ORDER = [
    "A-列式存储与原生布局",
    "B-写入与持久化",
    "C-索引与去重",
    "D-查询编译与优化",
    "E-时序 JOIN 与协议",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-列式存储与原生布局",
        "feature": "partition-directory-columnar",
        "title": "列式存储与分区目录",
        "page_file": "a01-partition-directory-columnar.md",
        "boundary": "负责把一张表落成「表目录 + 时间分区子目录 + 每列一对列文件」的物理布局；不负责列文件如何映射进内存、不负责 commit 何时发布新分区。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cairo/TableUtils.java",
             "symbols": ["setSinkForNativePartition", "TXN_FILE_NAME", "COLUMN_VERSION_FILE_NAME",
                         "META_OFFSET_PARTITION_BY", "FILE_SUFFIX_D", "FILE_SUFFIX_I",
                         "PARTITION_LAST_SQUASH_TIMESTAMP_FILE"]},
            {"path": "core/src/main/java/io/questdb/cairo/PartitionBy.java",
             "symbols": ["setSinkForPartition", "getMinutes", "MINUTE_5", "parsePartitionDirName"]},
            {"path": "core/src/main/java/io/questdb/cairo/TableReader.java",
             "symbols": ["TableReader", "openPartition", "getPartitionRowCount",
                         "PARTITIONS_SLOT_OFFSET_SIZE", "PARTITIONS_SLOT_OFFSET_NAME_TXN"]},
            {"path": "core/src/main/java/io/questdb/cairo/TableReaderMetadata.java",
             "symbols": ["TableReaderMetadata", "META_OFFSET_VERSION", "applyTransition"]},
            {"path": "core/src/main/java/io/questdb/cairo/ColumnVersionWriter.java",
             "symbols": ["ColumnVersionWriter", "commit"]},
        ],
    },
    {
        "feature_group": "A-列式存储与原生布局",
        "feature": "native-mmap-layout",
        "title": "原生内存布局与 mmap",
        "page_file": "a02-native-mmap-layout.md",
        "boundary": "负责把列文件映射成「地址 + 长度」的原生内存并定义跨语言的结构对齐；不负责分区路由、不负责 commit 语义。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cairo/vm/MemoryCMRImpl.java",
             "symbols": ["MemoryCMRImpl", "ofWithSizeFromHeader", "munmap", "madviseOpts"]},
            {"path": "core/src/main/java/io/questdb/cairo/vm/MemoryCMARWImpl.java",
             "symbols": ["MemoryCMARWImpl", "extend", "mremap", "appendAddress"]},
            {"path": "core/src/main/java/io/questdb/std/Files.java",
             "symbols": ["mmap", "mmapNoCache", "mmap0", "mremap0", "munmap0", "MAP_RW",
                         "MADV_WILLNEED_REQUEST_SIZE"]},
            {"path": "core/src/main/c/share/files.c",
             "symbols": ["Java_io_questdb_std_Files_mmap0", "Java_io_questdb_std_Files_munmap0",
                         "Java_io_questdb_std_Files_msync"]},
            {"path": "core/src/main/c/share/column_type.h",
             "symbols": ["VarcharAuxEntryInlined", "VarcharAuxEntrySplit", "ArrayAuxEntry"]},
            {"path": "core/src/main/java/io/questdb/cairo/VarcharTypeDriver.java",
             "symbols": ["VarcharTypeDriver", "getAuxVectorOffset", "appendNull"]},
        ],
    },
{
        "feature_group": "B-写入与持久化",
        "feature": "table-writer-commit",
        "title": "TableWriter 与 commit 协议",
        "page_file": "b01-table-writer-commit.md",
        "boundary": "负责一次写入事务从内存段落到 `_txn` 发布的完整路径；不负责 WAL 表的分段与 sequencer 排序、不负责分区目录如何命名。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cairo/TableWriter.java",
             "symbols": ["TableWriter", "o3Commit", "commit00", "enforceTtl",
                         "reconcileOptimisticPartitions"]},
            {"path": "core/src/main/java/io/questdb/cairo/TxWriter.java",
             "symbols": ["TxWriter", "TX_OFFSET_TXN_64", "setPartitionParquet",
                         "commitPartitionRange"]},
            {"path": "core/src/main/java/io/questdb/cairo/CommitMode.java",
             "symbols": ["CommitMode", "ASYNC", "SYNC", "NOSYNC", "ADAPTIVE",
                         "appliesColumnSync"]},
            {"path": "core/src/main/java/io/questdb/cairo/TxnScoreboard.java",
             "symbols": ["TxnScoreboard", "acquireTxn", "getMinSeqTxn", "releaseTxn"]},
            {"path": "core/src/main/java/io/questdb/cairo/O3PartitionJob.java",
             "symbols": ["O3PartitionJob", "processPartition", "partitionUpdateSinkAddr"]},
        ],
    },
    {
        "feature_group": "B-写入与持久化",
        "feature": "wal-apply-pipeline",
        "title": "WAL 与异步应用",
        "page_file": "b02-wal-apply-pipeline.md",
        "boundary": "负责把写入先落 WAL 段、再由 sequencer 定序、最后异步应用进表；不负责直写表的 commit 路径、不负责索引文件的字节布局。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cairo/wal/WalWriter.java",
             "symbols": ["WalWriter", "commit", "rollSegment", "commitPrepared",
                         "openNewSegment"]},
            {"path": "core/src/main/java/io/questdb/cairo/wal/WalEventWriter.java",
             "symbols": ["WalEventWriter", "appendCustomEvent", "hasUnflushedRecords",
                         "eventMem"]},
            {"path": "core/src/main/java/io/questdb/cairo/wal/WalTxnType.java",
             "symbols": ["WalTxnType", "DATA", "SQL", "MAT_VIEW_DATA"]},
            {"path": "core/src/main/java/io/questdb/cairo/wal/ApplyWal2TableJob.java",
             "symbols": ["ApplyWal2TableJob", "applyOutstandingWalTransactions",
                         "processWalCommit", "processWalSql"]},
            {"path": "core/src/main/java/io/questdb/cairo/wal/WalPurgeJob.java",
             "symbols": ["WalPurgeJob", "purge", "SynchronizedJob"]},
        ],
    },
    {
        "feature_group": "C-索引与去重",
        "feature": "symbol-bitmap-index",
        "title": "Symbol 与 bitmap 倒排索引",
        "page_file": "c01-symbol-bitmap-index.md",
        "boundary": "负责把 symbol 列的字符串折叠成整型 key，并为每个 key 维护有序行号链；不负责 SQL 侧如何选索引、不负责去重。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cairo/IndexType.java",
             "symbols": ["IndexType", "BITMAP", "POSTING", "POSTING_DELTA", "POSTING_EF"]},
            {"path": "core/src/main/java/io/questdb/cairo/idx/BitmapIndexWriter.java",
             "symbols": ["BitmapIndexWriter", "add", "commit", "zeroSkippedKeys"]},
            {"path": "core/src/main/java/io/questdb/cairo/idx/BitmapIndexUtils.java",
             "symbols": ["BitmapIndexUtils", "KEY_ENTRY_SIZE", "KEY_ENTRY_OFFSET_VALUE_COUNT",
                         "getKeyEntryOffset"]},
            {"path": "core/src/main/java/io/questdb/cairo/SymbolColumnIndexer.java",
             "symbols": ["SymbolColumnIndexer", "index", "rollback"]},
            {"path": "core/src/main/java/io/questdb/cairo/SymbolMapWriter.java",
             "symbols": ["SymbolMapWriter", "keyToOffset", "getSymbolCount"]},
            {"path": "core/src/main/java/io/questdb/std/BitmapIndexUtilsNative.java",
             "symbols": ["BitmapIndexUtilsNative", "latestScanBackward0",
                         "findFirstLastInFrame0"]},
            {"path": "core/src/main/c/share/bitmap_index_utils.cpp",
             "symbols": ["Java_io_questdb_std_BitmapIndexUtilsNative_latestScanBackward0",
                         "Java_io_questdb_std_BitmapIndexUtilsNative_findFirstLastInFrame0"]},
        ],
    },
    {
        "feature_group": "C-索引与去重",
        "feature": "dedup-upsert-skip",
        "title": "Dedup 的 UPSERT 与 SKIP",
        "page_file": "c02-dedup-upsert-skip.md",
        "boundary": "负责在 commit 前按「时间戳 + 去重键」折叠重复行并选保留哪一条；不负责 WAL 分段、不负责普通非去重写入。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/std/Vect.java",
             "symbols": ["dedupSortedTimestampIndex", "mergeDedupTimestampWithLongIndexAsc",
                         "dedupMergeStrBinColumnSize"]},
            {"path": "core/src/main/c/share/dedup.cpp",
             "symbols": ["Java_io_questdb_std_Vect_dedupSortedTimestampIndex",
                         "Java_io_questdb_std_Vect_mergeDedupTimestampWithLongIndexAsc",
                         "merge_dedup_long_index_int_keys"]},
            {"path": "core/src/main/c/share/dedup.h",
             "symbols": ["dedup_column", "column_pointer", "get_null_value"]},
            {"path": "core/src/main/c/share/dedup_comparers.h",
             "symbols": ["compare_dedup_symbol_column", "compare_str_bin_dedup_column"]},
            {"path": "core/src/main/java/io/questdb/cairo/DedupColumnCommitAddresses.java",
             "symbols": ["DedupColumnCommitAddresses", "setDedupColumnCount", "getAddress"]},
            {"path": "core/src/main/c/share/ooo.cpp",
             "symbols": ["Java_io_questdb_std_Vect_mergeShuffle8BitWithTop",
                         "Java_io_questdb_std_Vect_oooMergeCopyStrColumn",
                         "Java_io_questdb_std_Vect_radixSortLongIndexAscInPlace"]},
        ],
    },
    {
        "feature_group": "D-查询编译与优化",
        "feature": "sql-parse-optimise-codegen",
        "title": "SQL 解析、优化与代码生成",
        "page_file": "d01-sql-parse-optimise-codegen.md",
        "boundary": "负责把 SQL 文本变成可执行的 `RecordCursorFactory` 树；不负责运行期如何扫描分区、不负责 ASOF JOIN 的具体游标实现。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/griffin/SqlParser.java",
             "symbols": ["SqlParser", "parse"]},
            {"path": "core/src/main/java/io/questdb/griffin/SqlCompilerImpl.java",
             "symbols": ["SqlCompilerImpl", "compile", "optimise"]},
            {"path": "core/src/main/java/io/questdb/griffin/SqlOptimiser.java",
             "symbols": ["SqlOptimiser", "optimise", "optimiseJoins", "rewriteSelectClause"]},
            {"path": "core/src/main/java/io/questdb/griffin/SqlCodeGenerator.java",
             "symbols": ["SqlCodeGenerator", "generateSelect", "generateQuery",
                         "generateJoinAsof", "generateFilter"]},
        ],
    },
    {
        "feature_group": "D-查询编译与优化",
        "feature": "intrinsic-interval-pruning",
        "title": "Intrinsic 区间剪枝",
        "page_file": "d02-intrinsic-interval-pruning.md",
        "boundary": "负责把 WHERE 中关于指定时间戳的谓词抽成区间集合，并据此裁剪要扫的分区与帧；不负责表达式求值、不负责 join 顺序。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/griffin/WhereClauseParser.java",
             "symbols": ["WhereClauseParser", "extract", "IntrinsicModel"]},
            {"path": "core/src/main/java/io/questdb/griffin/model/IntrinsicModel.java",
             "symbols": ["IntrinsicModel", "buildIntervalModel", "keyColumn",
                         "keyExcludedValueFuncs"]},
            {"path": "core/src/main/java/io/questdb/griffin/model/IntervalUtils.java",
             "symbols": ["IntervalUtils", "parseTickExpr", "unionInPlace",
                         "intersectInPlace"]},
            {"path": "core/src/main/java/io/questdb/cairo/IntervalFwdPartitionFrameCursor.java",
             "symbols": ["IntervalFwdPartitionFrameCursor", "next", "intervalsLo"]},
            {"path": "core/src/main/java/io/questdb/cairo/TimestampFinder.java",
             "symbols": ["TimestampFinder", "maxTimestampUpperBound",
                         "minTimestampLowerBound"]},
        ],
    },
    {
        "feature_group": "E-时序 JOIN 与协议",
        "feature": "asof-join-cursors",
        "title": "ASOF JOIN 的多种游标",
        "page_file": "e01-asof-join-cursors.md",
        "boundary": "负责为 ASOF JOIN 选一种游标实现并执行「主表每行找从表时间戳不大于它的最后一行」；不负责 join 顺序优化、不负责 SQL 解析。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/griffin/SqlHints.java",
             "symbols": ["SqlHints", "hasAsOfDenseHint", "hasAsOfLinearHint",
                         "hasAsOfIndexHint", "ASOF_DENSE_HINT"]},
            {"path": "core/src/main/java/io/questdb/griffin/engine/join/AbstractAsOfJoinFastRecordCursor.java",
             "symbols": ["AbstractAsOfJoinFastRecordCursor", "lookaheadTimestamp",
                         "nextSlave", "scaleTimestamp", "linearScan"]},
            {"path": "core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinFastRecordCursorFactory.java",
             "symbols": ["AsOfJoinFastRecordCursorFactory", "AsOfJoinKeyedFastRecordCursor",
                         "toleranceInterval"]},
            {"path": "core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinRecordCursorFactory.java",
             "symbols": ["AsOfJoinRecordCursorFactory", "mapEvacuationThreshold",
                         "slaveValueTimestampIndex"]},
            {"path": "core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinLightRecordCursorFactory.java",
             "symbols": ["AsOfJoinLightRecordCursorFactory", "MapFactory"]},
        ],
    },
    {
        "feature_group": "E-时序 JOIN 与协议",
        "feature": "pgwire-http-protocol",
        "title": "pgwire 与 HTTP 协议接入",
        "page_file": "e02-pgwire-http-protocol.md",
        "boundary": "负责把网络上的 SQL 文本接进执行层并把游标写回 socket；不负责 SQL 编译、不负责存储层读写。",
        "refs": [
            {"path": "core/src/main/java/io/questdb/cutlass/pgwire/PGConnectionContext.java",
             "symbols": ["PGConnectionContext", "PGPipelineEntry", "tasCache",
                         "namedPortals"]},
            {"path": "core/src/main/java/io/questdb/cutlass/pgwire/PGPipelineEntry.java",
             "symbols": ["PGPipelineEntry", "outCursor"]},
            {"path": "core/src/main/java/io/questdb/cutlass/pgwire/PGServer.java",
             "symbols": ["PGServer", "PGConnectionContextFactory", "dispatchers"]},
            {"path": "core/src/main/java/io/questdb/cutlass/http/HttpConnectionContext.java",
             "symbols": ["HttpConnectionContext", "handleClientOperation"]},
            {"path": "core/src/main/java/io/questdb/cutlass/http/HttpServer.java",
             "symbols": ["HttpServer", "selectCache"]},
            {"path": "core/src/main/java/io/questdb/cutlass/http/processors/JsonQueryProcessor.java",
             "symbols": ["JsonQueryProcessor", "execute0", "queryExecutors"]},
        ],
    },
]
