# -*- coding: utf-8 -*-
"""sqlite-vector 特性清单的门禁。

与 test_sqlite_vec_features.py 同构的通用判据 + sqlite-vector 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖普通表 BLOB / SIMD / 量化 / TurboQuant / qtype / WASM 等核心机制
- 防串项目：sqlite-vec 的 vec0 / IVF / DiskANN / rescore 等词一律不许出现；
  faiss / hnswlib / leveldb / postgres 的专属词也不许出现在清单里
- 防虚构：清单引用的符号必须能在真实源码 src/ 的 .c/.h 里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import sqlite_vector_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–30 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 20, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 32, f"{n} 条，可能按函数切了")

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

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页型逐节累加(self):
        """设计文档 §3.1：标准页 4,500 字，深页 6,800 字，不许取平均。"""
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestSqliteVectorCoverage(unittest.TestCase):
    """sqlite-vector 独有的能力必须在，缺一个就是漏了整块机制。

    反向覆盖检查：确认盘的是 sqlite-vector 而不是把它写成 sqlite-vec。
    """

    CORE = [
        # 存储与入口
        "blob", "vector_as_f32", "rowid", "vector_init", "qtype",
        # 距离与分派
        "distance", "COSINE", "L2", "HAMMING", "dispatch_distance_table",
        "SIMD", "AVX2", "NEON", "RVV", "SSE2", "AVX512",
        # 量化
        "quantization", "vector_quantize", "UINT8", "INT8", "1BIT",
        "scale", "max_memory", "preload", "vector0_",
        # TurboQuant 核心
        "TurboQuant", "qbits", "turbo_plan", "centroids", "query_lut",
        "norm_lut", "packed", "splitmix64",
        # 类型
        "FLOAT32", "float16", "bfloat16", "int8", "uint8",
        # 扫描与平台
        "vector_full_scan", "vector_quantize_scan", "streaming", "Top-K",
        "WASM", "SQLite Cloud", "sqlite-sync", "sqlite-columnar",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 sqlite-vector 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串项目：sqlite-vec 是上次的直接教训，另四类来自设计文档 §5.5。"""

    # sqlite-vec（asg017）专属：vec0 虚拟表 + 影子表 + 可建索引
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex",
        "sqlite-vss", "blob_reopen", "影子表", "nprobe", "nlist",
        "medoid", "RobustPrune", "LM-Search", "oversample",
        "shadow", "DiskANN 节点", "量化粗排表",
    ]
    # faiss 专属
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "MinimaxHeap", "IndexHNSW",
        "VisitedTable", "prune_headroom", "count_below", "neighbor_range",
    ]
    # hnswlib 专属
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "addPoint", "getNeighborsByHeuristic2", "searchBaseLayer",
    ]
    # leveldb 专属
    LEVELDB_ONLY = ["LSM", "SSTable", "compaction", "MANIFEST"]
    # postgres 专属
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "WAL", "MVCC", "pg_class",
        "XID", "VACUUM", "TOAST", "B-tree", "堆页",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_sqlite_vec_专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VEC_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite-vec 的词，抄错了：{hit}")

    def test_没有_faiss_专属词(self):
        text = self._text()
        hit = [w for w in self.FAISS_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 faiss 的词，抄错了：{hit}")

    def test_没有_hnswlib_专属词(self):
        text = self._text()
        hit = [w for w in self.HNSWLIB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 hnswlib 的词，抄错了：{hit}")

    def test_没有_leveldb_专属词(self):
        text = self._text()
        hit = [w for w in self.LEVELDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 sqlite-vector 符号必须真实存在于源码 src/ 的 .c/.h。

    一次扫完所有自写源码，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\sqlite-vector"

    # 扩展入口与列声明
    SYMBOLS = [
        "sqlite3_vector_init", "SQLITE_VECTOR_VERSION", "vector_version",
        "vector_backend", "vector_turboquant_backend", "VECTOR_INTERNAL_TABLE",
        "vector_init", "sqlite_sanity_check", "sqlite_table_exists",
        "sqlite_column_exists", "sqlite_column_is_blob", "vector_options_init",
        "vector_options_create", "parse_keyvalue_string", "vector_keyvalue_callback",
        "human_to_number", "MAX_VECTOR_DIMENSION", "DEFAULT_MAX_MEMORY",
        "vector_context_create", "vector_context_add", "vector_context_lookup",
        "vector_context_free", "sqlite_unserialize", "sqlite_serialize",
        # 普通表、BLOB 编码与类型
        "vector_as_f32", "vector_as_f16", "vector_as_bf16", "vector_as_i8",
        "vector_as_u8", "vector_as_bit", "vector_as_type", "vector_from_json",
        "vector_type_to_size", "vector_bytes_for_dim", "vector_name_to_type",
        "vector_type_to_name", "VECTOR_TYPE_F32", "VECTOR_TYPE_F16",
        "VECTOR_TYPE_BF16", "VECTOR_TYPE_U8", "VECTOR_TYPE_I8", "VECTOR_TYPE_BIT",
        "float32_to_bfloat16", "bfloat16_to_float32", "float32_to_float16",
        "float16_to_float32", "sqlite_table_is_without_rowid",
        "sqlite_get_int_prikey_column", "pk_name", "q_round_u8", "q_round_s8",
        "quantize_binary", "quantize_float32_to_unsigned8bit",
        "quantize_float32_to_signed8bit",
        # 距离契约与分派
        "vector_distance", "distance_name_to_type", "vector_distance_to_name",
        "vector_distance_is_supported", "vector_lookup_distance_function",
        "dispatch_distance_table", "distance_backend_name", "init_distance_functions",
        "init_cpu_functions", "cpu_supports_avx2", "cpu_supports_avx512",
        "cpu_supports_sse2", "cpu_supports_neon", "cpu_supports_rvv",
        "init_distance_functions_avx2", "init_distance_functions_avx512",
        "init_distance_functions_sse2", "init_distance_functions_neon",
        "init_distance_functions_rvv", "cosine_normalized_f32",
        "vector_use_normalized_cosine", "VECTOR_COLUMN_DISTANCE",
        # 量化与内存
        "vector_quantize", "vector_quantize2", "vector_quantize3",
        "vector_quantize_memory", "vector_quantize_preload",
        "vector_quantize_cleanup", "vector_rebuild_quantization",
        "vector_serialize_quantization", "quant_name_to_type",
        "quantized_row_bytes", "generate_quant_table_name",
        "generate_create_quant_table", "generate_insert_quant_table",
        "generate_select_quant_table", "preload_index_new", "preload_index_release",
        "preload_index_acquire", "preload_index_install", "qmutex",
        "VECTOR_QUANT_AUTO", "VECTOR_QUANT_U8BIT", "VECTOR_QUANT_S8BIT",
        "VECTOR_QUANT_1BIT", "VECTOR_QUANT_TURBO",
        # TurboQuant
        "turbo_splitmix64", "turbo_rotation_plan_init", "turbo_normalize_inplace",
        "turbo_rotate_with_plan", "turbo_make_codebook", "turbo_quantize_rotated",
        "turbo_distance_from_rotated_query", "turbo_build_query_lut",
        "turbo_build_norm_lut", "turbo_dot_from_lut", "turbo_bytes_for_dim",
        "turbo_copy_float", "turbo_lut_dot_function", "turbo_lut_backend_name",
        "table_context_ensure_turbo_plan", "table_context_ensure_turbo_codebook",
        "table_context_require_turbo_cache", "turbo_boundaries", "turbo_centroids",
        # 表值函数与扫描
        "vFullScanModule", "vQuantScanModule", "vFullScanConnect",
        "vFullScanBestIndex", "vFullScanCursorFilter", "vQuantCursorFilter",
        "vCursorFilterCommon", "vFullScanRun", "vQuantRun", "vTurboRun",
        "vTurboPrepareQuery", "vTurboRunPackedRows", "vQuantRunMemory",
        "vStreamScanCursorRun", "vStreamQuantCursorRun", "vStreamTurboCursorRun",
        "vTopKSiftDown", "vTopKReplaceWorst", "vFullScanSortSlots",
        "vector_full_scan", "vector_quantize_scan", "orderByConsumed",
        # 条件编译与平台
        "SQLITE_WASM_EXTRA_INIT", "strcasestr", "sqlite3_mutex_alloc",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "sqlite-vector 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).glob("src/*"):
                if p.suffix not in (".c", ".h"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 sqlite-vector/src 里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
