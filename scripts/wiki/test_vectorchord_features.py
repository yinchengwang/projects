# -*- coding: utf-8 -*-
"""vectorchord 特性清单的门禁。

复用 sqlite_vec_features 的通用判据 + vectorchord 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 DiskANN/Vamana 图、稀疏向量、RaBitQ 量化、层次树、
  PG 扩展入口、Rust FFI、查询与构建链路等核心机制
- 防串项目：sqlite-vec（vec0/IVF/rescore/xBestIndex/影子表）、sqlite-vector、
  faiss（RaBitQ 的 faiss 变体名/Panorama/Cagra）、hnswlib、leveldb、postgres
  主核专属词一律不许出现；vectorchord 自己的 DiskANN / sparse 不在此列
- 防虚构：清单和理由里引用的符号必须能在真实源码里搜到
"""
import os
import re
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import vectorchord_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


def _text():
    return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                    for _, f, c, figs in _all())


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 30–45 页；28–46 容错区间。"""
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

    def test_没有行号式引用(self):
        self.assertIsNone(re.search(r"[\\/][A-Za-z0-9_.-]+\.(rs|sql):\d+", _text()),
                          "特性清单里不该写源码行号")


class TestFigurePlan(unittest.TestCase):
    def test_没有一条零图(self):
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

    def test_每条特性图数不超过六(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertLessEqual(len(figs), 6, f"{f}: 图数超过 6")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页型逐节累加(self):
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestVectorchordCoverage(unittest.TestCase):
    """vectorchord 独有的能力必须在，缺一个就是漏了整块机制。"""

    CORE = [
        # PG 扩展与 Rust FFI
        "PG", "Rust FFI", "shared_preload_libraries", "CREATE EXTENSION",
        "IndexAmRoutine", "GUC", "_pg_init", "CREATE TYPE", "opclass", "opfamily",
        # DiskANN / Vamana 图
        "DiskANN", "Vamana", "vchordg", "MetaTuple", "VertexTuple", "payload",
        "alpha", "ef_search", "robust_prune", "Candidates", "Visited", "insert",
        "删除", "维护",
        # 稀疏向量
        "稀疏", "SVect", "indexes", "values", "reduce_sum_of_xy_sparse",
        "reduce_sum_of_d2_sparse",
        # 量化与压缩
        "RaBitQ", "rabitq4", "rabitq8", "量化", "packed_code", "quantize_to_rabitq",
        "dequantize", "SIMD", "residual",
        # 索引、查询、构建
        "vchordrq", "tape", "MetaTuple", "H1", "probes", "epsilon", "Frozen",
        "Appendable", "Directory", "Jump", "层次 K-means", "sampling_factor",
        "kmeans_dimension", "prewarm", "rerank", "prefilter", "MaxSim", "recall",
        "worker", "并行", "外部构建",
        # 页与 IO
        "PostgresPage", "prefetch", "read_stream", "opaque", "页",
    ]

    def test_核心机制都被覆盖(self):
        text = _text()
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 vectorchord 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词：vectorchord 自己的 DiskANN 与稀疏不在禁用表，别的项目专属词才禁。"""

    # sqlite-vec（asg017）专属：vec0 虚拟表、影子表、IVF/rescore 命令列
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "rescore", "xBestIndex", "xFilter", "影子表",
        "LM-Search", "diskann_node", "VEC0_DISKANN", "sqlite-vec",
        "vec_each", "TurboQuant",
    ]
    # sqlite-vector（sqliteai）专属：普通表 BLOB + SIMD 全扫描 + TurboQuant 低比特
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "bfloat16", "qtype", "SIMD 全扫描",
        "零索引", "sqlite-vector",
    ]
    # faiss RaBitQ 是独立实现；vectorchord 自己的 RaBitQ 由 CORE 覆盖，这里只禁 faiss 专属变体
    FAISS_ONLY = [
        "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "prune_headroom", "count_below", "neighbor_range",
        "num_panorama_levels", "flip_to_ivf", "faiss",
    ]
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "addPoint", "getNeighborsByHeuristic2",
        "searchBaseLayer", "updatePoint", "maxM0_", "linkLists_", "hnswlib",
    ]
    LEVELDB_ONLY = ["LSM", "SSTable", "memtable", "compaction", "leveldb"]
    # postgres 主核专属；vectorchord 是扩展，只按自己的索引页/opaque 讲
    POSTGRES_CORE_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "WAL", "MVCC", "pg_class",
        "XID", "VACUUM", "TOAST", "B-tree", "堆页",
    ]

    def _check(self, words, hint):
        text = _text()
        hit = [w for w in words if w in text]
        self.assertEqual(hit, [], f"这些是{hint}的词，抄错了：{hit}")

    def test_没有_sqlite_vec_专属词(self):
        self._check(self.SQLITE_VEC_ONLY, "sqlite-vec")

    def test_没有_sqlite_vector_专属词(self):
        self._check(self.SQLITE_VECTOR_ONLY, "sqlite-vector")

    def test_没有_faiss_专属词(self):
        self._check(self.FAISS_ONLY, "faiss")

    def test_没有_hnswlib_专属词(self):
        self._check(self.HNSWLIB_ONLY, "hnswlib")

    def test_没有_leveldb_专属词(self):
        self._check(self.LEVELDB_ONLY, "leveldb")

    def test_没有_postgres_主核专属词(self):
        self._check(self.POSTGRES_CORE_ONLY, "postgres 主核")

    def test_vectorchord_自己的_diskann_与稀疏没被误禁(self):
        text = _text()
        self.assertIn("DiskANN", text, "DiskANN 是 vectorchord 自己的图索引，必须保留")
        self.assertIn("稀疏", text, "稀疏向量是 vectorchord 的内核能力，必须保留")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 vectorchord 符号必须真实存在于源码。

    扫所有 .rs/.sql/.h/.c，别每个符号都重扫。源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\extension\vectorchord"

    # PG 扩展入口、GUC、FFI
    SYMBOLS = [
        "pg_module_magic", "_pg_init", "process_shared_preload_libraries_in_progress",
        "IS_MAIN", "pg_guard", "C-unwind", "mimalloc", "extension_sql_file",
        "GucRegistry", "GucSetting", "PostgresIo", "read_buffer", "prefetch_buffer",
        "read_stream", "vchordrq.enable_scan", "vchordrq.probes", "vchordrq.epsilon",
        "vchordg.ef_search", "vchordg.beam_search", "vchordrq.maxsim_refine",
        "vchordrq.prefilter", "vchordrq.query_sampling_enable",
        "vchordrq.query_sampling_max_records", "vchordrq.query_sampling_rate",
        # SQL DDL 与 opclass
        "CREATE TYPE rabitq8", "CREATE TYPE rabitq4", "CREATE TYPE sphere_vector",
        "CREATE TYPE sphere_halfvec", "CREATE TYPE sphere_rabitq8",
        "CREATE TYPE sphere_rabitq4", "CREATE ACCESS METHOD vchordrq",
        "CREATE ACCESS METHOD vchordg", "CREATE OPERATOR FAMILY vector_l2_ops",
        "CREATE OPERATOR FAMILY halfvec_l2_ops", "CREATE OPERATOR FAMILY rabitq8_maxsim_ops",
        "CREATE OPERATOR FAMILY rabitq4_maxsim_ops", "_vchordrq_support_vector_l2_ops",
        "_vchordg_support_vector_l2_ops", "_vchord_rabitq8_in", "_vchord_rabitq8_out",
        "_vchord_rabitq4_in", "_vchord_rabitq4_out", "_vchord_vector_sphere_l2_in",
        "_vchord_rabitq4_sphere_cosine_in", "quantize_to_rabitq8",
        "quantize_to_rabitq4", "dequantize_to_vector", "dequantize_to_halfvec",
        "vchordrq_amhandler", "vchordg_amhandler", "vchordrq_prewarm", "vchordg_prewarm",
        "vchordrq_sampled_values", "vchordrq_sampled_queries",
        "vchordrq_evaluate_query_recall",
        # 两种索引访问方法
        "IndexAmRoutine", "ambuild", "ambuildphasename", "ambuildempty", "aminsert",
        "ambulkdelete", "amvacuumcleanup", "ambeginscan", "amrescan", "amgettuple",
        "amendscan", "amcostestimate", "amvalidate", "amoptions", "BuildPhaseCode",
        "VchordgLeader", "VchordgShared", "vchordg_parallel_build_main", "PostgresReporter",
        "MakeH0PlainPrefetcher", "SearchBuilder", "DefaultBuilder", "MaxsimBuilder",
        "HeapFetcher", "HeapSampler", "HeapTraverser", "pgstat_progress_update_param",
        "plan_create_index_workers", "table_beginscan_sampling",
        "table_scan_sample_next_block", "ConditionVariableSleep", "SpinLockAcquire",
        # vchordg 的图与元组
        "VchordgIndexOptions", "MetaTuple", "MetaTupleHeader", "VertexTuple",
        "VertexTupleHeader", "OptionPointer", "VectorTuple", "Candidates", "Visited",
        "Results", "robust_prune", "prune", "insert", "search", "maintain", "bulkdelete",
        "prewarm", "OptionNeighbour", "Pointer", "ef_construction", "beam_construction",
        "alpha", "bits", "m", "skip", "start", "pack_code", "split",
        # vchordrq 的层次树与 tape
        "VchordrqIndexOptions", "VchordrqInternalBuildOptions", "KMeansAlgorithm",
        "hierarchical_k_means", "lloyd_k_means", "Hierarchical", "COARSE_SAMPLING_FACTOR",
        "COARSE_ITERATIONS", "sampling_factor", "kmeans_dimension", "degree_of_parallelism",
        "residual_quantization", "rerank_in_table", "tape", "TapeWriter", "tape_move",
        "read_directory_tape", "read_h1_tape", "read_frozen_tape", "read_appendable_tape",
        "H1Tuple", "JumpTuple", "DirectoryTuple", "FrozenTuple", "AppendableTuple",
        "FreepagesTuple", "CentroidTuple", "VectorTuple", "MetaTuple", "Opaque",
        "default_search", "maxsim_search", "rerank_index", "rerank_heap", "Reranker",
        "InsertChooser", "MaintainChooser", "probes", "epsilon", "height_of_root",
        "is_residual", "rerank_in_heap", "centroid_prefetch", "centroid_head",
        "vectors_first", "freepages_first", "prefetch", "filter",
        "freepages", "consume", "cost", "linked_vec", "FastHeap",
        # 向量类型与量化
        "SVectOwned", "SVectBorrowed", "reduce_sum_of_xy_sparse", "reduce_sum_of_d2_sparse",
        "Rabitq4Owned", "Rabitq8Owned", "Rabitq4Borrowed", "Rabitq8Borrowed",
        "packed_code", "sum_of_x2", "norm_of_lattice", "sum_of_code", "sum_of_abs_x",
        "VectorOwned", "VectorBorrowed", "quantize", "mul_add_round", "rotate",
        "target_cpu", "is_cpu_detected", "reduce_sum_of_d2", "reduce_sum_of_xy",
        # 页、预取、采样
        "PostgresPage", "PageHeaderData", "pd_special", "BLCKSZ", "PageAddItemExtended",
        "RelationRead", "RelationWrite", "RelationPrefetch", "RelationReadStream",
        "Prefetcher", "PrefetcherHeapFamily", "PrefetcherSequenceFamily", "WINDOW_SIZE",
        "Hints", "Io", "Plain", "Simple", "Stream", "DefaultRecorder", "Recorder",
        "PgRefCell", "RECORDER_DIR", "dump", "push", "ObjectAccessType",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "vectorchord 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".rs", ".sql", ".h", ".c"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 vectorchord 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
