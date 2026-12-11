# -*- coding: utf-8 -*-
"""sqlite-vec 特性清单的门禁。

与 test_hnswlib_features.py 同构的通用判据 + sqlite-vec 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 vec0 虚拟表 / 影子表 / IVF / DiskANN / rescore 等核心机制
- 防串项目：sqlite-vector 的 TurboQuant / BFloat16 / qtype / SIMD 全扫描一律不许出现；
  faiss / hnswlib / postgres 的专属词也不许出现在清单里
- 防虚构：清单和理由里引用的 sqlite-vec 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import sqlite_vec_features as F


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


class TestSqliteVecCoverage(unittest.TestCase):
    """sqlite-vec 独有的能力必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "sqlite3_vec_init", "vec0", "vec_each", "影子表", "chunk",
        "validity", "partition", "metadata", "auxiliary", "subtype",
        "float32", "int8", "bit", "hamming", "cosine", "l2", "l1",
        "idxStr", "xBestIndex", "xFilter", "MATCH", "rowid",
        "IVF", "nlist", "nprobe", "k-means", "质心", "oversample",
        "DiskANN", "medoid", "RobustPrune", "alpha", "LM-Search",
        "rescore", "量化", "WASM", "sqlite-vss", "AVX", "NEON",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 sqlite-vec 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """四类串词检查：sqlite-vector 是上次的直接教训，另三类是通用防串。"""

    # sqlite-vector（sqliteai）专属：普通表 BLOB + SIMD 全扫描 + TurboQuant 低比特
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "bfloat16", "qtype", "SIMD 全扫描",
        "零索引", "sqlite-vector",
    ]
    # faiss HNSW 专属
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW", "prune_headroom", "count_below",
        "neighbor_range", "num_panorama_levels", "flip_to_ivf",
    ]
    # hnswlib 专属
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "addPoint", "getNeighborsByHeuristic2",
        "searchBaseLayer", "updatePoint", "maxM0_", "linkLists_",
    ]
    # postgres 专属
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "WAL", "MVCC", "pg_class",
        "XID", "VACUUM", "TOAST", "B-tree", "堆页",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_sqlite_vector_专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite-vector 的词，抄错了：{hit}")

    def test_没有_faiss_专属词(self):
        text = self._text()
        hit = [w for w in self.FAISS_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 faiss 的词，抄错了：{hit}")

    def test_没有_hnswlib_专属词(self):
        text = self._text()
        hit = [w for w in self.HNSWLIB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 hnswlib 的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 sqlite-vec 符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\sqlite-vec"

    # 虚拟表与影子表
    SYMBOLS = [
        "sqlite3_vec_init", "vec0", "vec_each", "vec0Module", "vec_eachModule",
        "vec0Create", "vec0Connect", "vec0BestIndex", "vec0Filter", "vec0Next",
        "vec0Eof", "vec0Column", "vec0Rowid", "vec0Update", "vec0Rename",
        "vec0ShadowName", "vec0_init", "vec0_vtab", "vec0_cursor",
        "vec0_user_column_kind", "SQLITE_VEC0_USER_COLUMN_KIND_VECTOR",
        "SQLITE_VEC0_USER_COLUMN_KIND_PARTITION",
        "SQLITE_VEC0_USER_COLUMN_KIND_AUXILIARY",
        "SQLITE_VEC0_USER_COLUMN_KIND_METADATA",
        "VEC0_QUERY_PLAN_FULLSCAN", "VEC0_QUERY_PLAN_POINT", "VEC0_QUERY_PLAN_KNN",
        "VEC0_IDXSTR_KIND_KNN_MATCH", "VEC0_IDXSTR_KIND_KNN_K",
        "VEC0_IDXSTR_KIND_KNN_ROWID_IN",
        "VEC0_IDXSTR_KIND_KNN_PARTITON_CONSTRAINT",
        "VEC0_IDXSTR_KIND_KNN_DISTANCE_CONSTRAINT",
        "VEC0_IDXSTR_KIND_POINT_ID", "VEC0_IDXSTR_KIND_METADATA_CONSTRAINT",
        "VEC0_PARTITION_OPERATOR_EQ", "VEC0_METADATA_OPERATOR_IN",
        "VEC0_DISTANCE_CONSTRAINT_GT",
        "vec0_parse_vector_column", "vec0_parse_table_option",
        "vec0_parse_partition_key_definition", "vec0_parse_auxiliary_column_definition",
        "vec0_parse_metadata_column_definition", "vec0_parse_primary_key_definition",
        "VEC0_SHADOW_CHUNKS_CREATE", "VEC0_SHADOW_ROWIDS_CREATE_BASIC",
        "VEC0_SHADOW_ROWIDS_CREATE_PK_TEXT", "VEC0_SHADOW_VECTOR_N_CREATE",
        "VEC0_SHADOW_AUXILIARY_NAME", "VEC0_SHADOW_METADATA_N_NAME",
        "VEC0_SHADOW_METADATA_TEXT_DATA_NAME", "VEC0_SHADOW_INFO_NAME",
        "VEC0_MAX_VECTOR_COLUMNS", "SQLITE_VEC_VEC0_MAX_DIMENSIONS",
        "SQLITE_VEC_CHUNK_SIZE_MAX", "SQLITE_VEC_VEC0_K_MAX",
        "vec0_new_chunk", "vec0_get_chunk_position", "vec0_rowid_from_id",
        "vec0_get_vector_data", "vec0_get_auxiliary_value_for_rowid",
        "vec0_get_partition_value_for_rowid", "vec0_result_id",
        "vec0_result_metadata_value_for_rowid", "vec0_write_metadata_value",
        "vec0_write_vector_to_vector_blob",
        "vec0Update_Delete", "vec0Update_Delete_ClearValidity",
        "vec0Update_Delete_ClearRowid", "vec0Update_Delete_ClearVectors",
        "vec0Update_Delete_DeleteChunkIfEmpty", "vec0Update_Update",
        "vec0Update_UpdateVectorColumn", "vec0Filter_knn", "vec0Filter_point",
        "vec0Filter_fullscan", "vec0Filter_knn_chunks_iter", "vec0_chunks_iter",
        "vec0_set_metadata_filter_bitmap", "vec0_distance_full",
        "merge_sorted_lists", "min_idx", "bitmap_and_inplace", "bitmap_clear",
        "bitmap_get", "bitmap_set", "_cmp",
        # 向量类型、距离与标量函数
        "SQLITE_VEC_ELEMENT_TYPE_FLOAT32", "SQLITE_VEC_ELEMENT_TYPE_INT8",
        "SQLITE_VEC_ELEMENT_TYPE_BIT", "vector_from_value", "ensure_vector_match",
        "vector_cleanup_noop", "vector_byte_size", "vector_column_byte_size",
        "fvec_from_value", "bitvec_from_value", "int8_vec_from_value",
        "distance_l2_sqr_float", "distance_l2_sqr_int8", "distance_l1_f32",
        "distance_l1_int8", "distance_cosine_float", "distance_cosine_int8",
        "distance_hamming", "l2_sqr_float_avx", "l2_sqr_float_neon",
        "cosine_float_neon", "l2_sqr_int8_neon",
        "vec_distance_l2", "vec_distance_l1", "vec_distance_cosine",
        "vec_distance_hamming", "vec_f32", "vec_bit", "vec_int8",
        "vec_length", "vec_type", "vec_to_json", "vec_add", "vec_sub",
        "vec_slice", "vec_normalize", "vec_quantize_binary", "vec_quantize_int8",
        "SQLITE_VEC_DEBUG_STRING", "SQLITE_SUBTYPE", "SQLITE_RESULT_SUBTYPE",
        # IVF
        "VEC0_SHADOW_IVF_CENTROIDS_NAME", "VEC0_SHADOW_IVF_CELLS_NAME",
        "VEC0_SHADOW_IVF_ROWID_MAP_NAME", "VEC0_SHADOW_IVF_VECTORS_NAME",
        "VEC0_IVF_DEFAULT_NLIST", "VEC0_IVF_DEFAULT_NPROBE",
        "VEC0_IVF_CELL_MAX_VECTORS", "VEC0_IVF_UNASSIGNED_CENTROID_ID",
        "VEC0_IVF_QUANTIZER_NONE", "VEC0_IVF_QUANTIZER_INT8",
        "VEC0_IVF_QUANTIZER_BINARY", "vec0_parse_ivf_options",
        "ivf_create_shadow_tables", "ivf_cell_insert", "ivf_quantize",
        "ivf_quantize_int8", "ivf_quantize_binary", "ivf_is_trained",
        "ivf_query_knn", "ivf_handle_command", "ivf_cmd_compute_centroids",
        "ivf_cmd_set_centroid", "ivf_cmd_assign_vectors", "ivf_cmd_clear_centroids",
        "ivf_kmeans", "ivf_kmeans_init_plusplus", "ivf_xorshift32",
        "VEC0_IVF_KMEANS_MAX_ITER", "VEC0_IVF_KMEANS_DEFAULT_SEED",
        # DiskANN
        "VEC0_DISKANN_DEFAULT_N_NEIGHBORS", "VEC0_DISKANN_MAX_N_NEIGHBORS",
        "VEC0_DISKANN_DEFAULT_SEARCH_LIST_SIZE", "VEC0_DISKANN_DEFAULT_ALPHA",
        "VEC0_DISKANN_QUANTIZER_BINARY", "VEC0_DISKANN_QUANTIZER_INT8",
        "vec0_parse_diskann_options", "diskann_node_init",
        "diskann_node_read", "diskann_node_write", "diskann_medoid_get",
        "diskann_medoid_set", "diskann_search", "diskann_prune_select",
        "diskann_robust_prune", "diskann_add_reverse_edge",
        "diskann_candidate_list_init", "diskann_candidate_list_insert",
        "diskann_visited_set_init", "diskann_visited_set_insert",
        "diskann_quantized_vector_byte_size", "diskann_quantize_vector",
        "diskann_distance_quantized", "diskann_insert", "diskann_insert_graph",
        "diskann_buffer_write", "diskann_flush_buffer", "diskann_delete",
        "diskann_repair_reverse_edges", "diskann_scrub_deleted_rowid",
        "diskann_handle_command", "VEC0_SHADOW_DISKANN_NODES_N_NAME",
        "VEC0_SHADOW_DISKANN_BUFFER_N_NAME",
        # Rescore
        "VEC0_INDEX_TYPE_RESCORE", "VEC0_RESCORE_QUANTIZER_BIT",
        "VEC0_RESCORE_QUANTIZER_INT8", "vec0_parse_rescore_options",
        "rescore_create_tables", "rescore_on_insert", "rescore_on_delete",
        "rescore_knn", "rescore_handle_command", "rescore_quantize_float_to_bit",
        "rescore_quantize_float_to_int8", "rescore_quantized_byte_size",
        # 条件编译与入口
        "SQLITE_VEC_ENABLE_AVX", "SQLITE_VEC_ENABLE_NEON",
        "SQLITE_VEC_ENABLE_DISKANN", "SQLITE_VEC_ENABLE_RESCORE",
        "SQLITE_VEC_EXPERIMENTAL_IVF_ENABLE", "SQLITE_VERSION_NUMBER",
        "COMPILER_SUPPORTS_VTAB_IN", "sqlite3_wasm_extra_init",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "sqlite-vec 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".sql"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 sqlite-vec 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
