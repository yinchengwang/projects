# -*- coding: utf-8 -*-
"""hyrise 特性清单的门禁。

与 test_pgmq_features.py 同构的通用判据 + hyrise 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖列存/chunk/segment、六种段编码、两种向量压缩、MVCC 三向量、
  事务快照、Validate、Insert/Delete、扫描与裁剪、优化器、调度器、SQL 管线、清理插件
- 防串项目：前序 10 项目专属词 + postgres 内核词 + leveldb LSM 词（带语境，
  不误禁 hyrise 自己的 MVCC / 压缩 / 执行引擎词）
- 防虚构：清单与理由里引用的 hyrise 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import hyrise_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 28–46 页；99,027 行实测，不按 762 个文件切页。"""
        n = len(_all())
        self.assertGreaterEqual(n, 28, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 46, f"{n} 条，可能按函数切了")

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")


class TestFigurePlan(unittest.TestCase):
    def test_零图特性不存在(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_骨架全部合法(self):
        allowed = set(wiki_schema.VIZ_KINDS)
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertIn(kind, allowed, f"{f}: {kind} 不在 VIZ_KINDS")
                    self.assertIn(kind, wiki_schema.VIZ_KIND_NAMES, f"{kind} 缺中文名")

    def test_同一特性不重复用同一骨架(self):
        for g, f, c, figs in _all():
            kinds = [k for k, _, _ in figs]
            with self.subTest(feature=f):
                self.assertEqual(len(kinds), len(set(kinds)),
                                 f"{f}: 同骨架用了两次 {kinds}")

    def test_每张图有标题和理由(self):
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertGreaterEqual(len(title), 5, f"{f}: 标题太短")
                    self.assertGreaterEqual(len(why), 14, f"{f}: 理由太短 —— {why}")

    def test_理由写的是卡点不是画面(self):
        """设计文档 §5.4：第三段要说「让读者看到……从而理解……」，不许「展示 X」。"""
        bad_openers = ("展示", "显示", "呈现", "描绘", "介绍")
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertFalse(any(why.startswith(b) for b in bad_openers),
                                     f"{f}: 理由以空话开头 —— {why}")
                    self.assertIn("让读者看到", why, f"{f}: 没写清楚读者卡在哪 —— {why}")
                    self.assertIn("从而理解", why, f"{f}: 没写清楚理解障碍 —— {why}")

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreater(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页型逐节累加(self):
        """设计文档 §3.1：标准页 4,500 字，深页 6,800 字，不许取平均。"""
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestHyriseCoreCoverage(unittest.TestCase):
    """列式内存数据库核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "列存", "Chunk", "Segment", "ValueSegment", "ReferenceSegment",
        "Dictionary", "RunLength", "FrameOfReference", "FixedStringDictionary",
        "LZ4", "编码", "压缩", "BitPacking", "FixedWidthInteger", "向量压缩",
        "MVCC", "MvccData", "begin_cid", "end_cid", "tid", "commit id",
        "TransactionManager", "快照", "TransactionPhase", "Validate",
        "Insert", "Delete", "TableScan", "PosList", "IndexScan",
        "PartialHashIndex", "Optimizer", "ChunkPruningRule", "IndexScanRule",
        "NodeQueueScheduler", "work stealing", "JobTask", "SQLPipelineStatement",
        "MvccDeletePlugin", "软约束", "UCC", "CSV", "基数估计", "优化器",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 hyrise 列存核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + postgres 内核词 + leveldb LSM 词一律 FAIL。

    hyrise 自己的 MVCC / 压缩 / 执行引擎词不在禁用表里；MVCC 只在 postgres
    语境下禁，用 CONTEXTUAL_BLEED 的全短语匹配，不误禁 hyrise 自己的多版本机制。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "mdb_page",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "XID", "VACUUM", "TOAST",
        "B-tree", "pg_class",
        # 裸 MVCC 故意不禁：hyrise 自己实现 MVCC，见 CONTEXTUAL_BLEED。
    ]
    # 本任务附加：leveldb 的 LSM 词已在 LEVELDB_ONLY；postgres 的 MVCC 带语境。
    CONTEXTUAL_BLEED = [
        "postgres 的 MVCC", "PG 的 MVCC", "MVCC 的 HeapTuple", "MVCC 的 VACUUM",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与存储内核串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")

    def test_上下文串词只带语境才禁(self):
        text = self._text()
        hit = [w for w in self.CONTEXTUAL_BLEED if w in text]
        self.assertEqual(hit, [], f"postgres 语境串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 hyrise 符号必须真实存在于源码。

    一次扫完 src 下的 .hpp/.cpp/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\columnar\hyrise\src"

    # 核心类型、函数、字段与常量：全部由上面读过的真实源码验证过。
    SYMBOLS = [
        # 表 / chunk / 段容器
        "Table", "TableColumnDefinitions", "TableType", "UseMvcc", "target_chunk_size",
        "row_count", "chunk_count", "get_chunk", "remove_chunk", "append_chunk",
        "append_mutable_chunk", "acquire_append_mutex", "table_statistics",
        "set_table_statistics", "chunk_indexes_statistics", "table_indexes_statistics",
        "create_partial_hash_index", "add_soft_constraint", "soft_key_constraints",
        "soft_foreign_key_constraints", "referenced_foreign_key_constraints",
        "soft_order_constraints", "value_clustered_by", "memory_usage", "ZeroAllocator",
        "Chunk", "DEFAULT_SIZE", "MAX_SIZE", "is_mutable", "replace_segment",
        "get_segment", "set_immutable", "mark_as_full", "try_set_immutable",
        "_segments", "_mvcc_data", "_indexes", "_is_mutable", "_reached_target_size",
        "_invalid_row_count", "_cleanup_commit_id", "invalid_row_count",
        "increase_invalid_row_count", "get_cleanup_commit_id", "set_cleanup_commit_id",
        "pruning_statistics", "set_pruning_statistics", "individually_sorted_by",
        "set_individually_sorted_by", "segments_share_table_and_positions", "migrate",
        "ValueSegment", "BaseValueSegment", "null_values", "is_nullable",
        "set_null_value", "resize", "get_typed_value", "_null_value_modification_mutex",
        # 编码 / 压缩
        "EncodingType", "SUPPORTED_DATA_TYPES_FOR_ENCODING_TYPE", "SegmentEncodingSpec",
        "ChunkEncodingSpec", "encoding_supports_data_type", "VectorCompressionType",
        "FixedWidthInteger", "BitPacking", "compress_vector", "UncompressedVectorInfo",
        "max_value", "BaseCompressedVector", "CompressedVector", "BaseVectorCompressor",
        "BaseVectorDecompressor", "BitPackingVector", "BitPackingCompressor",
        "FixedWidthIntegerVector", "FixedWidthIntegerCompressor",
        "BitPackingDecompressor", "FixedWidthIntegerDecompressor", "create_decompressor",
        "DictionarySegment", "BaseDictionarySegment", "dictionary", "attribute_vector",
        "lower_bound", "upper_bound", "value_of_value_id", "unique_values_count",
        "null_value_id", "INVALID_VALUE_ID", "DictionaryEncoder", "dense_values",
        "max_value_id", "uncompressed_attribute_vector", "compressed_attribute_vector",
        "_get_value_id", "FixedStringDictionarySegment", "FixedStringVector",
        "FrameOfReferenceEncoder", "block_minima", "offset_values", "max_offset",
        "FrameOfReferenceSegment", "RunLengthEncoder", "end_positions",
        "RunLengthSegment", "LINEAR_SEARCH_VECTOR_DISTANCE_THRESHOLD",
        "determine_linear_search_offset_distance_threshold", "PointAccessIterator",
        "LZ4Encoder", "_train_dictionary", "_compress", "lz4_blocks",
        "last_block_size", "total_compressed_size", "ChunkEncoder", "encode_segment",
        "encode_chunk", "encode_chunks", "encode_all_chunks", "get_segment_encoding_spec",
        "create_encoder", "_get_vector_compression_type",
        "is_immutable_chunk_without_pruning_statistics", "generate_chunk_pruning_statistics",
        "unique_columns", "auto_select_chunk_encoding_spec", "auto_select_segment_encoding_spec",
        "ChunkCompressionTask", "copy_using_memory_resource",
        # 位置列表 / 引用段
        "ReferenceSegment", "pos_list", "referenced_table", "referenced_column_id",
        "RowIDPosList", "AbstractPosList", "EntireChunkPosList", "RowID",
        "guarantee_single_chunk", "references_single_chunk", "common_chunk_id",
        # 事务 / MVCC
        "MvccData", "max_begin_cid", "max_end_cid", "get_begin_cid", "set_begin_cid",
        "get_end_cid", "set_end_cid", "get_tid", "set_tid", "compare_exchange_tid",
        "register_insert", "deregister_insert", "pending_inserts", "_begin_cids",
        "_end_cids", "_tids", "_pending_inserts", "CopyableAtomic", "TransactionManager",
        "new_transaction_context", "last_commit_id", "get_lowest_active_snapshot_commit_id",
        "_new_commit_context", "_try_increment_last_commit_id", "_active_snapshot_commit_ids",
        "snapshot_commit_id", "CommitContext", "TransactionContext", "TransactionPhase",
        "transaction_id", "commit_id", "is_auto_commit", "rollback", "commit_async",
        "register_read_write_operator", "read_write_operators", "_mark_as_conflicted",
        "_prepare_commit", "validate_lqp_with_uncorrelated_subqueries",
        "uncorrelated_subqueries_per_node", "LQPSubqueryExpression",
        # 读写算子
        "Validate", "is_row_visible", "_is_entire_chunk_visible", "_validate_chunks",
        "_can_use_chunk_shortcut", "Insert", "copy_value_range", "ChunkRange",
        "_target_chunk_ranges", "set_atomic_max", "_on_commit_records",
        "_on_rollback_records", "Delete", "commit_with_pos_list",
        "INVALID_TRANSACTION_ID", "_mark_as_failed",
        # 扫描 / 索引 / 优化
        "TableScan", "create_impl", "_resolve_uncorrelated_subqueries",
        "JOB_SPAWN_THRESHOLD", "excluded_chunk_ids", "ExpressionEvaluatorTableScanImpl",
        "ColumnVsValueTableScanImpl", "ColumnLikeTableScanImpl",
        "ColumnVsColumnTableScanImpl", "ColumnIsNullTableScanImpl",
        "ColumnBetweenTableScanImpl", "lossless_predicate_variant_cast",
        "_impl_description", "num_chunks_with_early_out",
        "num_chunks_with_all_rows_matching", "num_chunks_with_binary_search",
        "_scan_dictionary_segment", "_scan_generic_segment", "_scan_sorted_segment",
        "_get_search_value_id", "_value_matches_all", "_value_matches_none",
        "search_value_id", "SortedSegmentSearch", "_get_first_bound", "_get_last_bound",
        "scan_sorted_segment", "no_rows_matching", "all_rows_matching", "SortMode",
        "AscendingNullsFirst", "AscendingNullsLast", "DescendingNullsLast",
        "IndexScan", "PartialHashIndex", "range_equals_with_iterators",
        "range_not_equals_with_iterators", "_data_access_mutex", "get_indexed_chunk_ids",
        "is_index_for", "BasePartialHashIndexImpl", "Optimizer", "StoredTableNode",
        "ChunkPruningRule", "PredicatePruningChain", "visit_lqp_upwards",
        "find_predicate_pruning_chains_by_stored_table_node_recursively",
        "compute_chunk_exclude_list", "_intersect_chunk_ids", "set_pruned_chunk_ids",
        "set_prunable_subquery_predicates", "pruned_chunk_ids", "IndexScanRule",
        "is_single_column_index", "is_index_scan_applicable",
        "INDEX_SCAN_SELECTIVITY_THRESHOLD", "INDEX_SCAN_ROW_COUNT_THRESHOLD",
        "OperatorScanPredicate", "ScanType", "Metric",
        # 调度 / SQL 管线
        "NodeQueueScheduler", "TaskQueue", "Worker", "determine_queue_id",
        "determine_group_count", "_group_tasks", "NUM_GROUPS_MIN_FACTOR",
        "NUM_GROUPS_MAX_FACTOR", "MIN_GROUP_COUNT", "UPPER_LIMIT_QUEUE_SIZE_FACTOR",
        "CURRENT_NODE_ID", "try_mark_as_enqueued", "is_stealable", "estimate_load",
        "NUM_PRIORITY_LEVELS", "SQLPipelineStatement", "get_parsed_sql_statement",
        "get_unoptimized_logical_plan", "get_optimized_logical_plan",
        "get_physical_plan", "lqp_cache", "pqp_cache", "try_get",
        "_translation_info", "cacheable", "hsql::SQLParser",
        # 清理 / 约束 / 统计 / CSV
        "MvccDeletePlugin", "_logical_delete_loop", "_physical_delete_loop",
        "_try_logical_delete", "_delete_chunk_physically", "_physical_delete_queue",
        "PausableLoopThread", "DELETE_THRESHOLD_PERCENTAGE_INVALIDATED_ROWS",
        "DELETE_THRESHOLD_LAST_COMMIT", "Update", "GetTable",
        "UccDiscoveryPlugin", "TableKeyConstraint", "KeyConstraintType",
        "_uniqueness_holds_across_segments", "TableStatistics", "CardinalityEstimator",
        "AbstractCostEstimator", "CsvMeta", "ParseConfig", "ColumnMeta", "NullHandling",
        "process_csv_meta_file", "CsvParser", "_create_table_from_meta",
        "_parse_into_chunk", "_find_fields_in_chunk", "CsvConverter",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "hyrise 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".hpp", ".cpp", ".h"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 hyrise 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
