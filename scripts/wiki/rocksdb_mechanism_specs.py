# -*- coding: utf-8 -*-
"""rocksdb 机制清单（Wiki 生产项目）。

盘点范围：排除 third-party/java/tools 等目录后，*.cc/*.h/*.cpp/*.c 共 1242 个文件、
约 82.6 万行 LOC。主要分区：db/（332 文件、39.9 万行，WAL/memtable/compaction/
version_set 全在这里）、utilities/（256 文件、13.2 万行，事务与备份）、
table/（142 文件、7.85 万行，SST 块格式与 filter）、util/（133 文件、5.29 万行）、
include/（127 文件、5.14 万行，公共 API）、cache/（33 文件、1.93 万行）、
memtable/（17 文件、1.05 万行，skiplist 实现）。

RocksDB 是 Meta（Facebook）维护的嵌入式 LSM-tree key-value 存储引擎，LevelDB 的后继。
它不是独立服务，而是以库形式链入进程，单进程内用 ColumnFamily 组织多棵 LSM 树。

三个独有机制面：
1. **写入路径的「WAL → memtable → immutable → L0 SST」流水线**：`WriteBatch` 一次原子
   写入先落 WAL，再并发插入 `MemTable`（底层 `InlineSkipList`），memtable 封存后由
   `FlushJob` 刷成 L0 文件；整条路径用 sequence number 串联快照语义。
2. **后台 LSM 压缩**：`CompactionPicker` 按 size amplification 选层与输入文件，
   `CompactionIterator` 在归并时处理快照、删除与 merge operator，`CompactionJob`
   执行真正的读写与文件替换；`VersionSet::LogAndApply` 用 MANIFEST 记录文件集合变迁。
3. **读放大优化的三件套**：block-based table 的重启点块格式、Bloom/Ribbon filter
   （`FullFilterBlockReader::KeyMayMatch` 在块级跳过 SST）、分片的 LRU/Clock block cache。

源码锚点：`rocksdb@a7f294d`（`.cache/repos/rocksdb`）。
"""

GROUP_ORDER = [
    "A-写入与内存",
    "B-WAL 与恢复",
    "C-LSM 压缩",
    "D-SSTable 与读放大",
    "E-缓存与事务",
]

MECHANISM_SPECS = [
    # ============ A-写入与内存 ============
    {
        "feature_group": "A-写入与内存",
        "feature": "write-batch",
        "title": "写批处理与原子序号分配",
        "page_file": "a01-write-batch.md",
        "boundary": "负责把一组 Put/Delete 操作打包为一次原子写入并分配连续序列号；"
                    "不负责持久化到 WAL、不负责插入 memtable。",
        "refs": [
            {"path": "db/write_batch.cc",
             "symbols": ["WriteBatch", "Iterate", "InsertInto", "Put", "Delete", "SetSequence"]},
        ],
    },
    {
        "feature_group": "A-写入与内存",
        "feature": "memtable-skiplist",
        "title": "MemTable 与并发跳表",
        "page_file": "a02-memtable-skiplist.md",
        "boundary": "负责内存中的有序 KV 索引与封存后的不可变memtable管理；"
                    "不负责 WAL 格式、不负责刷盘。",
        "refs": [
            {"path": "db/memtable.h", "symbols": ["MemTable", "MemTableList", "MemTableListVersion"]},
            {"path": "memtable/skiplist.h",
             "symbols": ["SkipList", "Insert", "FindGreaterOrEqual", "FindLessThan", "FindLast"]},
        ],
    },

    # ============ B-WAL 与恢复 ============
    {
        "feature_group": "B-WAL 与恢复",
        "feature": "wal-format-writer",
        "title": "WAL 分块记录格式与写入",
        "page_file": "b01-wal-format-writer.md",
        "boundary": "负责把记录切成物理块、计算 CRC 并写入 WAL 文件；"
                    "不负责崩溃恢复、不负责 memtable 插入。",
        "refs": [
            {"path": "db/log_writer.cc",
             "symbols": ["Writer", "AddRecord", "EmitPhysicalRecord", "kHeaderSize"]},
            {"path": "db/log_format.h",
             "symbols": ["kHeaderSize", "kBlockSize", "RecordType"]},
        ],
    },
    {
        "feature_group": "B-WAL 与恢复",
        "feature": "wal-reader-recovery",
        "title": "WAL 读取与崩溃恢复",
        "page_file": "b02-wal-reader-recovery.md",
        "boundary": "负责从 WAL 物理记录重组逻辑记录、跳过损坏尾部并重放；"
                    "不负责写入、不负责压缩。",
        "refs": [
            {"path": "db/log_reader.cc",
             "symbols": ["Reader", "ReadRecord", "ReportCorruption"]},
            {"path": "db/wal_manager.cc",
             "symbols": ["WalManager", "GetSortedWalFiles"]},
        ],
    },

    # ============ C-LSM 压缩 ============
    {
        "feature_group": "C-LSM 压缩",
        "feature": "compaction-picker",
        "title": "压缩选层与归并迭代器",
        "page_file": "c01-compaction-picker.md",
        "boundary": "负责决定哪些层哪些文件参与压缩以及归并时的 key 语义；"
                    "不负责执行实际读写、不负责块格式。",
        "refs": [
            {"path": "db/compaction/compaction_picker.h",
             "symbols": ["CompactionPicker", "PickCompaction", "LevelCompactionPicker"]},
            {"path": "db/compaction/compaction_iterator.cc",
             "symbols": ["CompactionIterator", "NextFromInput"]},
        ],
    },
    {
        "feature_group": "C-LSM 压缩",
        "feature": "compaction-job",
        "title": "压缩执行与刷盘",
        "page_file": "c02-compaction-job.md",
        "boundary": "负责把归并结果写成新 SST、维护输出文件与统计；"
                    "不负责选层决策、不负责 WAL。",
        "refs": [
            {"path": "db/compaction/compaction_job.cc",
             "symbols": ["CompactionJob", "Run", "ProcessKeyValueCompaction", "OpenCompactionOutputFile"]},
            {"path": "db/flush_job.cc",
             "symbols": ["FlushJob", "Run", "WriteLevel0Table", "PickMemtablesToFlush"]},
        ],
    },

    # ============ D-SSTable 与读放大 ============
    {
        "feature_group": "D-SSTable 与读放大",
        "feature": "block-table-format",
        "title": "块式 SSTable 格式与迭代器",
        "page_file": "d01-block-table-format.md",
        "boundary": "负责 SST 内数据块的重启点编码、footer 定位与迭代访问；"
                    "不负责过滤器、不负责压缩选层。",
        "refs": [
            {"path": "table/block_based/block_builder.cc",
             "symbols": ["BlockBuilder", "Add", "Finish"]},
            {"path": "table/block_based/block_based_table_builder.cc",
             "symbols": ["BlockBasedTableBuilder", "WriteBlock", "Add", "Flush"]},
            {"path": "table/format.cc", "symbols": ["Footer", "BlockHandle"]},
        ],
    },
    {
        "feature_group": "D-SSTable 与读放大",
        "feature": "bloom-filter",
        "title": "Bloom/Ribbon 过滤器与块级剪枝",
        "page_file": "d02-bloom-filter.md",
        "boundary": "负责为每个 SST 生成过滤器并在查询时剪枝整块读取；"
                    "不负责缓存、不负责块编码。",
        "refs": [
            {"path": "include/rocksdb/filter_policy.h",
             "symbols": ["FilterPolicy", "GetBuilderWithContext", "CreateFromString"]},
            {"path": "table/block_based/filter_policy.cc",
             "symbols": ["BloomFilterPolicy", "NewBloomFilterPolicy", "GetBuilderWithContext"]},
            {"path": "table/block_based/full_filter_block.cc",
             "symbols": ["FullFilterBlockReader", "KeyMayMatch", "PrefixMayMatch"]},
        ],
    },

    # ============ E-缓存与事务 ============
    {
        "feature_group": "E-缓存与事务",
        "feature": "cache",
        "title": "分片 Block Cache 与淘汰",
        "page_file": "e01-cache.md",
        "boundary": "负责索引块和数据块的内存缓存与并发淘汰；"
                    "不负责 SST 生成、不负责过滤器生成。",
        "refs": [
            {"path": "cache/lru_cache.cc",
             "symbols": ["LRUCache", "Insert", "Lookup", "Erase"]},
            {"path": "cache/clock_cache.h",
             "symbols": ["ClockCache", "GetTable", "ShardedCache"]},
        ],
    },
    {
        "feature_group": "E-缓存与事务",
        "feature": "transaction",
        "title": "悲观事务与锁管理",
        "page_file": "e02-transaction.md",
        "boundary": "负责快照隔离、读写锁跟踪与提交校验；"
                    "不负责底层 KV 存储、不负责 WAL 格式。",
        "refs": [
            {"path": "utilities/transactions/transaction_base.cc",
             "symbols": ["TransactionBaseImpl", "TryLock", "GetForUpdate", "Put"]},
            {"path": "utilities/transactions/pessimistic_transaction.cc",
             "symbols": ["PessimisticTransaction", "PessimisticTransactionDB", "TryLock"]},
        ],
    },
]
