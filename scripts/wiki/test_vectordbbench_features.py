# -*- coding: utf-8 -*-
"""vectordbbench 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + vectordbbench 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖基准生命周期 / 数据集 / 索引适配 / 召回 / QPS / 结果汇总
- 防串项目：前序 10 项目的专属词（带语境）；faiss/hnswlib 的 IndexHNSW、
  SpaceInterface 等只在作为被测对象时带语境处理，不误禁 HNSW/IVF/DiskANN/
  RaBitQ 这类通用向量术语
- 防虚构：清单与理由里引用的 vectordbbench 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import vectordbbench_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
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


class TestBenchmarkCoreCoverage(unittest.TestCase):
    """评测框架核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "基准", "run_id", "TaskConfig", "CaseConfig", "CaseType", "CaseLabel",
        "Assembler", "数据集", "DatasetManager", "DatasetSource", "groundtruth",
        "真值", "索引适配", "IndexType", "MetricType", "VectorDB", "DBCaseConfig",
        "召回", "recall", "QPS", "qps", "延迟", "p99", "并发", "loader",
        "结果汇总", "ResultCollector", "JSON", "脱敏", "过滤", "FTS", "多租户",
        "load_duration", "optimize", "insert", "search", "线程池", "超时",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 vectordbbench 基准核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词不许出现在清单里。

    vectordbbench 自己把 HNSW/IVF/DiskANN/RaBitQ 当被测对象，这些通用向量
    术语不在禁用表；IndexHNSW/SpaceInterface 这类「被测库内部符号」按语境处理：
    只有它们被说成 vectordbbench 自己实现的机制时才算串词。
    """

    # faiss HNSW 专属（被测库内部符号）
    FAISS_ONLY = [
        "IndexHNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexIVF", "IndexFlat",
        "SearchParametersHNSW", "prune_headroom", "count_below",
    ]
    # hnswlib 专属（被测库内部符号）
    HNSWLIB_ONLY = [
        "SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger",
        "HierarchicalNSW", "DISTFUNC", "L2Space", "hnswalg",
    ]
    # sqlite-vec / sqlite-vector 专属
    SQLITE_VEC_ONLY = [
        "vec0", "sqlite-vss", "xBestIndex", "blob_reopen", "影子表",
        "TurboQuant", "BFloat16", "qtype",
    ]
    # leveldb 专属（单机 LSM 词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "MemTable", "WriteBatch", "skiplist", "TableCache", "DBImpl",
        "InternalKey", "leveldb",
    ]
    # lmdb 专属（单机 B+ 树 / COW / mmap）
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "MDB_", "lmdb", "B+ 树"]
    # memcached 专属（纯内存缓存）
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "CAS token", "item_alloc", "item_crawler",
        "memcached",
    ]
    # vectorchord 专属
    VECTORCHORD_ONLY = ["vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple"]
    # aerospike 专属（分布式 KV）
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
        "as_index", "SWB", "defrag", "namespace", "4096 分区",
    ]
    # postgres 内核专属
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "VACUUM",
        "MVCC", "TOAST", "XID", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_faiss_内部符号(self):
        hit = [w for w in self.FAISS_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 faiss 内部符号，不是本框架机制：{hit}")

    def test_没有_hnswlib_内部符号(self):
        hit = [w for w in self.HNSWLIB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 hnswlib 内部符号，不是本框架机制：{hit}")

    def test_没有_sqlite_向量扩展专属词(self):
        hit = [w for w in self.SQLITE_VEC_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 sqlite 向量扩展专属词：{hit}")

    def test_没有_leveldb_专属词(self):
        hit = [w for w in self.LEVELDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有_lmdb_专属词(self):
        hit = [w for w in self.LMDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 lmdb 的词，抄错了：{hit}")

    def test_没有_memcached_专属词(self):
        hit = [w for w in self.MEMCACHED_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 memcached 的词，抄错了：{hit}")

    def test_没有_vectorchord_专属词(self):
        hit = [w for w in self.VECTORCHORD_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 vectorchord 的词，抄错了：{hit}")

    def test_没有_aerospike_专属词(self):
        hit = [w for w in self.AEROSPIKE_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 aerospike 的词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        hit = [w for w in self.POSTGRES_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 postgres 内核专属词：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 vectordbbench 符号必须真实存在于源码。

    一次扫完所有 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\benchmark\vectordbbench"

    # 核心结构、函数与常量：都由 interface.py / models.py / task_runner.py /
    # dataset.py / metric.py / clients/ / runner/ 的真实源码验证过。
    SYMBOLS = [
        # 生命周期与任务装配
        "BenchMarkRunner", "SIGNAL", "global_result_future", "run_id", "load_reuse_key",
        "TaskConfig", "CaseConfig", "CaseConfigParamType", "ConcurrencySearchConfig",
        "TaskStage", "ALL_TASK_STAGES", "parse_task_stages", "validate_k",
        "validate_case_k", "validate_streaming_insert_rate", "validate_payload_profile",
        "CaseType", "CaseLabel", "type2case", "case_cls", "CaseResult", "TestResult",
        "Assembler", "assemble_all", "FilterNotSupportedError", "RunningStatus",
        # 数据集与来源
        "DatasetManager", "BaseDataset", "SizeLabel", "LAION", "Cohere", "SIFT",
        "OpenAI", "Bioasq", "CustomDataset", "ParquetDataset", "ParquetDatasetManager",
        "ParquetDatasetIterator", "ParquetGroundTruth", "SearchDatasetFiles",
        "from_file", "resolve_search_files", "max_search_k", "prepare", "iter_batches",
        "scalar_labels_file", "train_id_field", "with_gt", "query_count",
        "DatasetSource", "AwsS3Reader", "AliyunOSSReader", "IRDatasetsReader",
        "HuggingFaceReader", "reader", "validate_file", "filter_stats",
        # 过滤与 payload
        "FilterOp", "Filter", "NonFilter", "IntFilter", "NewIntFilter", "LabelFilter",
        "ExplicitLabelFilter", "IntRangeFilter", "groundtruth_file",
        "allows_short_groundtruth", "PayloadProfile", "estimated_bytes_per_query",
        "FLOAT32_BYTES_PER_DIM", "IDS_ONLY", "SCALAR_LABEL",
        # 索引适配与被测后端
        "MetricType", "IndexType", "DB", "DBConfig", "DBCaseConfig", "EmptyDBCaseConfig",
        "VectorDB", "init_cls", "config_cls", "case_config_cls", "supported_filter_types",
        "thread_safe", "copy_for_thread", "need_normalize_cosine", "supports_payload_profile",
        "supports_batch_search", "supports_multitenant", "supports_full_text_search",
        "insert_embeddings", "search_embedding", "search_embeddings", "optimize",
        "poll_insert_readiness", "prepare_filter", "index_param", "search_param",
        # 指标与结果
        "Metric", "RECALL_CUTOFFS", "calc_recall", "calc_vector_metrics", "calc_ndcg",
        "calc_recall_fts", "calc_ndcg_fts", "calc_mrr_fts", "recall_at", "ndcg", "mrr",
        "conc_qps_list", "conc_latency_p99_list", "st_recall_list", "metric_order",
        "lower_is_better_metrics", "model_dump_for_output", "_redact_sensitive_fields",
        "get_db_results", "write_db_file", "flush", "ResultCollector", "merge_by_db",
        "_group_key", "read_file",
        # 执行器
        "SerialInsertRunner", "run_endlessness", "SerialSearchRunner", "_scored_k",
        "_validate_ground_truth", "MultiProcessingSearchRunner", "HdrHistogram",
        "ConcurrencySlotTimeoutError", "ConcurrentInsertRunner", "ExecutorBackend",
        "ThreadExecutor", "AsyncExecutor", "TaskExecutor", "TaskResult", "wait_all",
        "_insert_batch_with_retry", "NonRetryableInsertError", "PartialInsertError",
        "ReadWriteRunner", "run_search_by_sig", "RatedMultiThreadingInsertRunner",
        "run_with_rate", "ColdWarmSearchRunner", "cold_warm_ratio",
        "LoadTimeoutError", "PerformanceTimeoutError", "kill_proc_tree", "time_it", "timeout",
        # 夹具生成
        "FilteredDatasetSpec", "generate_dataset", "build_cases", "exact_topk", "TopK",
        "boundary_ties", "verify_dataset", "_latent_order", "_exact_counts",
        "FORMAT_VERSION", "MANIFEST_FILE",
        # 用例与 UI 配置
        "CapacityCase", "PerformanceCase", "FtsPerformanceCase", "FTSBm25Performance",
        "CloudInsertCase", "CloudColdLatencyCase", "CloudMultiTenantSearchCase",
        "tenant_for_id", "tenant_labels", "UICaseItem", "CASE_CONFIG_MAP",
        "click_parameter_decorators_from_typed_dict", "select_cli_db_case_config",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "vectordbbench 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".py":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 vectordbbench 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
