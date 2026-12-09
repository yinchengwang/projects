# -*- coding: utf-8 -*-
"""pgvector 特性清单的门禁。

与 test_aerospike_features.py / test_vectorchord_features.py 同构的通用判据 +
pgvector 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 vector/halfvec/sparsevec/bit 四类值、距离算子、opclass、
  KNN 排序、ivfflat 的采样与 list、hnsw 的分层图与 vacuum、量化与 SIMD 分派
- 防串项目：vectorchord 的 vchord* / RaBitQ varlena / amrescan / amgettuple；
  faiss/hnswlib 的 IndexHNSW / MinimaxHeap / VisitedTable / Panorama；
  以及前序十项目的专属词（PG 内核词按语境：pgvector 自己直接读 pd_lower 与
  多版本快照，这两个不作为禁用项，其余内核专属 catalog 名仍禁用）
- 防虚构：清单与理由里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pgvector_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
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


class TestPGCoreCoverage(unittest.TestCase):
    """pgvector 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "vector", "halfvec", "sparsevec", "bit", "距离算子", "KNN", "ORDER BY",
        "opclass", "元页", "ivfflat", "hnsw", "probes", "ef_search", "ef_construction",
        "邻居", "heaptids", "量化", "binary_quantize", "target_clones", "kmeans",
        "采样", "快照", "锁", "typmod", "varlena", "稀疏", "半精度", "代价",
        "并行构建", "insertPage", "迭代扫描", "负内积", "spherical", "norm",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pgvector 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序十项目专属词 + vectorchord / faiss-HNSW 专属词一律 FAIL。

    pgvector 自己就是 PG 扩展，直接操作页头偏移、检查多版本快照、读 opclass
    系统表，所以 pd_lower / 快照 / HeapTuple 不做禁用；其余项目专属名禁用。
    ivfflat 是小写的自有索引名，不把通名 IVF 当禁用项。
    """

    VECTORCHORD_ONLY = [
        "vectorchord", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple",
    ]
    FAISS_HNSW_ONLY = [
        "faiss", "hnswlib", "IndexHNSW", "RaBitQ", "Panorama", "Cagra",
        "2Level", "MinimaxHeap", "VisitedTable", "nprobe", "efSearch",
    ]
    SQLITE_VEC_ONLY = ["sqlite-vec", "vec0", "DiskANN", "rescore", "xBestIndex"]
    SQLITE_VECTOR_ONLY = ["sqlite-vector", "TurboQuant", "BFloat16", "qtype"]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
        "TableCache", "DBImpl", "InternalKey",
    ]
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "mmap", "MDB_", "lmdb", "B+ 树"]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "CAS token", "memcached", "item_crawler",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig", "aerospike",
        "as_index", "SWB", "defrag",
    ]
    POSTGRES_ONLY = [
        "pd_upper", "pg_class", "WAL", "VACUUM", "TOAST", "B-tree",
        "XID", "pgpass",
    ]

    GROUPS = {
        "vectorchord": VECTORCHORD_ONLY,
        "faiss/hnswlib": FAISS_HNSW_ONLY,
        "sqlite-vec": SQLITE_VEC_ONLY,
        "sqlite-vector": SQLITE_VECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres 内核": POSTGRES_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目专属词(self):
        text = self._text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pgvector"

    # 核心结构、函数与常量：都由 src/ 与 sql/ 的真实源码验证过。
    SYMBOLS = [
        # vector 类型与校验
        "VECTOR_MAX_DIM", "VECTOR_SIZE", "InitVector", "vector_in", "vector_out",
        "vector_recv", "vector_send", "vector_typmod_in", "CheckDims",
        "CheckExpectedDim", "CheckElement", "CheckDim", "stringEnd", "strtof",
        # 距离函数与 SIMD 分派
        "l2_distance", "vector_l2_squared_distance", "inner_product",
        "vector_negative_inner_product", "cosine_distance",
        "vector_spherical_distance", "l1_distance", "VectorL2SquaredDistance",
        "VectorInnerProduct", "VectorCosineSimilarity", "VectorL1Distance",
        "VECTOR_TARGET_CLONES", "target_clones", "FLOAT_SHORTEST_DECIMAL_LEN",
        # 向量运算与聚合
        "vector_add", "vector_sub", "vector_mul", "vector_concat", "vector_cmp",
        "vector_accum", "vector_combine", "vector_avg", "CheckStateArray",
        "STATE_DIMS", "float_overflow_error", "float_underflow_error",
        # halfvec / dispatch
        "halfvec", "HalfVector", "HALFVEC_MAX_DIM", "halfvec_in",
        "halfvec_binary_quantize", "HalfvecL2SquaredDistanceDefault",
        "HalfvecL2SquaredDistanceF16c", "HalfvecL2SquaredDistanceSve2",
        "HalfvecInit", "SupportsCpuFeature", "USE_TARGET_CLONES", "USE_SVE",
        "HalfToFloat4", "F16C_SUPPORT",
        # sparsevec
        "sparsevec", "SparseVector", "SPARSEVEC_MAX_DIM", "SPARSEVEC_MAX_NNZ",
        "SPARSEVEC_SIZE", "SPARSEVEC_VALUES", "sparsevec_in", "CheckIndex",
        "CheckNnz", "SparsevecL2SquaredDistance", "SparsevecInnerProduct",
        "SparsevecCosineSimilarity", "SparsevecL1Distance", "SparseInputElement",
        # bit 与量化
        "InitBitVector", "BitvecInit", "binary_quantize", "hamming_distance",
        "jaccard_distance", "BitHammingDistanceDefault", "BitJaccardDistanceDefault",
        "BitHammingDistanceAvx512Popcount", "BitHammingDistanceSve",
        "SupportsAvx512Popcount", "SupportsSve", "VARBITS",
        # SQL 接入
        "vector_l2_ops", "vector_ip_ops", "vector_cosine_ops", "vector_l1_ops",
        "FOR ORDER BY float_ops", "CREATE OPERATOR CLASS", "hnswhandler",
        "ivfflathandler", "AMPROP_DISTANCE_ORDERABLE", "check_amproc_signature",
        # hnsw 结构与常量
        "HnswElementData", "HNSW_HEAPTIDS", "HnswMetaPageData",
        "HnswElementTupleData", "HnswNeighborTupleData", "HnswGraph",
        "HnswShared", "HnswBuildState", "HnswScanOpaqueData", "HnswVacuumState",
        "HNSW_MAGIC_NUMBER", "HNSW_PAGE_ID", "HNSW_METAPAGE_BLKNO",
        "HNSW_HEAD_BLKNO", "HNSW_DEFAULT_M", "HNSW_DEFAULT_EF_CONSTRUCTION",
        "HNSW_DEFAULT_EF_SEARCH", "HNSW_MAX_DIM", "HNSW_UPDATE_LOCK",
        "HNSW_SCAN_LOCK", "HNSW_UPDATE_ENTRY_ALWAYS", "HnswGetLayerM",
        "HnswGetMl", "HnswPtrAccess", "HnswPtrStore", "relptr_store",
        # hnsw 建图 / 插入 / 搜索 / vacuum
        "hnswbuild", "hnswinsert", "hnswgettuple", "hnswbulkdelete",
        "hnswvacuumcleanup", "HnswSearchLayer", "HnswFindElementNeighbors",
        "HnswUpdateConnection", "HnswAddHeapTid", "HnswSetNeighborTuple",
        "HnswUpdateMetaPage", "HnswInitElement", "HnswParallelBuildMain",
        "FlushPages", "CreateGraphPages", "WriteNeighborTuples",
        "HnswFreeOffset", "AddDuplicateOnDisk", "FindDuplicateOnDisk",
        "RemoveHeapTids", "RepairGraph", "RepairGraphEntryPoint", "NeedsUpdated",
        "ResumeScanItems", "hnsw_ef_search", "hnsw_iterative_scan",
        "HNSW_ITERATIVE_SCAN_STRICT", "IsMVCCSnapshot", "LockPage",
        "hnswcostestimate", "HnswGetTypeInfo", "hnsw_halfvec_support",
        "hnsw_bit_support", "hnsw_sparsevec_support",
        # ivfflat 结构与常量
        "IvfflatMetaPageData", "IvfflatListData", "IvfflatBuildState",
        "IvfflatScanOpaqueData", "IVFFLAT_MAGIC_NUMBER", "IVFFLAT_PAGE_ID",
        "IVFFLAT_MAX_DIM", "IVFFLAT_DEFAULT_LISTS", "ivfflat_probes",
        "ivfflat_iterative_scan", "ivfflat_max_probes", "IVFFLAT_NPROCS",
        "VectorArray", "VectorArrayAdd", "VectorArrayGet", "ListInfo",
        # ivfflat 构建 / 扫描 / 维护
        "IvfflatInit", "IvfflatGetProbes", "ivfflatbuild", "ivfflatinsert",
        "ivfflatgettuple", "ivfflatbulkdelete", "ivfflatvacuumcleanup",
        "IvfflatKmeans", "InitCenters", "ElkanKmeans", "RandomCenters",
        "AddSample", "SampleRows", "AddTupleToSort", "InsertTuples",
        "FindInsertPage", "InsertTuple", "GetScanLists", "AddScanItem",
        "BinaryHeapBuild", "BinaryHeapRemoveFirst", "ComputeMaxHeapItems",
        "ivfflatcostestimate", "IvfflatGetTypeInfo",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pgvector 源码不在本机")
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
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pgvector 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
