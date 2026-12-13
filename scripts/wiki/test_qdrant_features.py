# -*- coding: utf-8 -*-
"""qdrant 特性清单的门禁。

与 test_faiss_features.py 同构的通用判据 + qdrant 专属检查：
- 通用判据：特性条数（T3-大 70-110）、无 0 图、骨架合法且同条不重复、
  标题与理由 ≥14 字且写清卡点、平均图数 2-6、至少 10 种骨架
- 项目专属：必须覆盖 Collection/VectorParams、Segment、HNSW、量化、重打分、
  payload 索引与过滤、稀疏与 BM25、分片副本、优化器与 WAL、查询语言、API 层
- 防串项目：他库专有机制（faiss 的 IndexIVF 训练与 index_factory、Milvus 的
  段合并、pgvector 的 varlena、leveldb 的 LSM、lmdb 的 MDB_ 等）带语境禁用；
  Qdrant 自有机制名（TurboQuant、Segment、MergeOptimizer 的并段优化、
  ProxySegment）是本库实现，不列入禁用，避免误伤
- 防虚构：SYMBOLS 必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import qdrant_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大档目标 70-110 页；低于 70 是漏整块，高于 110 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 110, f"{n} 条，可能按函数切了")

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

    def test_深页占比约三分之一(self):
        """设计文档：深页按「怎么实现的」是否真需要 ≥2,500 字判定，实际落在三分之一左右。"""
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreater(ratio, 0.2, f"深页只有 {ratio:.0%}，跨多文件的机制漏标了")
        self.assertLess(ratio, 0.5, f"深页占 {ratio:.0%}，标准页也被标成深页了")

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")


class TestFigurePlan(unittest.TestCase):
    def test_零图特性不存在(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每特性二到四张图(self):
        bad = [(f, len(figs)) for _, f, _, figs in _all() if not 2 <= len(figs) <= 4]
        self.assertEqual(bad, [], f"图数不在 2-4：{bad}")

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
                    self.assertGreaterEqual(len(title), 14, f"{f}: 标题太短 —— {title}")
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

    def test_清单规模落在T3字数预算内(self):
        """T3 档 70-110 页，按页型累加后正文总量应落在 31 万到 75 万字之间。"""
        t = F.totals()
        self.assertGreater(t["words"], 310_000)
        self.assertLess(t["words"], 750_000)


class TestQdrantCoreCoverage(unittest.TestCase):
    """qdrant 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "Collection", "VectorParams", "Distance", "Segment", "SegmentHolder",
        "SegmentEntry", "ProxySegment", "HnswConfig", "GraphLayers", "FilteredScorer",
        "PlainVectorIndex", "QuantizationConfig", "ScalarQuantization",
        "ProductQuantization", "BinaryQuantization", "TurboQuant", "oversampling",
        "rescore", "QuantizedVectors", "PayloadIndex", "estimate_cardinality",
        "CardinalityEstimation", "Filter", "SparseVector", "PostingList", "BM25",
        "rrf_scoring", "Prefetch", "MultiVector", "ShardTransfer", "Resharding",
        "HashRing", "Replica", "IndexingOptimizer", "VacuumOptimizer",
        "MergeOptimizer", "WAL", "SegmentCreator", "Snapshot", "GroupBy", "Facet",
        "Scroll", "Formula", "MMR", "id_tracker",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, items in F.GROUPS for f, c, figs in items)
        missing = [kw for kw in self.CORE if kw not in text]
        self.assertEqual(missing, [], f"缺 qdrant 核心机制：{missing}")

    def test_按用户能力分组(self):
        """分组名要以字母编号开头，便于读者按能力找页。"""
        names = [g for g, _ in F.GROUPS]
        self.assertGreaterEqual(len(names), 6, f"只有 {len(names)} 组")
        for n in names:
            with self.subTest(group=n):
                self.assertRegex(n, r"^[A-Z] ", f"分组名缺编号：{n}")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境）。

    qdrant 自有实现名（TurboQuant、Segment、MergeOptimizer/ProxySegment 的换段
    机制、SegmentHolder）不列禁用；faiss/pgvector/Milvus/leveldb/lmdb 等他库
    专名按语境禁用。本清单文本里不应出现下列任何词。
    """

    FAISS_ONLY = ["IndexIVF", "index_factory", "IndexFlat", "IndexHNSW", "IVFPQ",
                  "ProductQuantizer", "ScalarQuantizer", "Clustering", "nprobe",
                  "efConstruction", "InvertedLists", "IDMap", "RaBitQ", "Cagra"]
    MILVUS_ONLY = ["Milvus", "Compaction", "compaction", "段合并", "segment合并"]
    PGVECTOR_ONLY = ["varlena", "pgvector", "heaptids", "opclass", "ivfflat.probes"]
    LEVELDB_ONLY = ["LSM", "SSTable", "MANIFEST", "VersionEdit", "MemTable",
                    "WriteBatch", "leveldb", "TableCache"]
    LMDB_ONLY = ["mdb_page", "MDB_env", "MDB_cursor", "lmdb"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector"]
    HNSWLIB_ONLY = ["SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "memcached", "item_alloc"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "as_record", "aerospike", "sprig"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "TOAST"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "milvus": MILVUS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "sqlite": SQLITE_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres内核": POSTGRES_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, items in F.GROUPS for f, c, figs in items)

    def test_没有他库专属词(self):
        text = self._text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")

    def test_自有机制名不算串词(self):
        """TurboQuant 与 Segment 系列是 qdrant 源码里的自有实现，不许被误判成他库词。"""
        text = self._text()
        for own in ("TurboQuant", "SegmentHolder", "ProxySegment", "MergeOptimizer"):
            with self.subTest(symbol=own):
                self.assertIn(own, text, f"{own} 是 qdrant 自有机制，清单里应当出现")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 qdrant 源码。

    一次扫完 lib/ 与 src/ 下的 .rs，别每个符号都重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\qdrant"

    SYMBOLS = [
        # 集合与点操作
        "VectorParams", "VectorParamsDiff", "Distance", "Segment", "SegmentEntry",
        "NonAppendableSegmentEntry", "id_tracker", "ShardingKey",
        # 段与文件
        "SegmentHolder", "ProxySegment", "ChunkedVectors", "Snapshot",
        # 向量存储
        "VectorStorageRead", "VectorStorage", "VectorStorageEnum", "RawScorer",
        "MetricQueryScorer", "QuantizedQueryScorer", "QuantizedVectors",
        # 图索引与搜索
        "PlainVectorIndex", "GraphLayers", "GraphLayersBuilder", "GraphLayersHealer",
        "GraphLayersBatched", "HnswConfig", "EntryPoints", "VisitedPool",
        # 量化
        "QuantizationConfig", "ScalarQuantization", "ProductQuantization",
        "BinaryQuantization", "TurboQuant", "EncodedVectorsU8", "EncodedVectorsPQ",
        "EncodedVectorsBin",
        # payload 与过滤
        "PayloadIndex", "FullTextIndex", "Bm25", "Facet", "OrderBy",
        # 稀疏
        "SparseVector", "PostingList", "SearchContext",
        # 分片与副本
        "ShardTransfer", "Resharding", "HashRing", "HnswConfigDiff",
        # 优化器与 WAL
        "IndexingOptimizer", "VacuumOptimizer", "MergeOptimizer",
        "ConfigMismatchOptimizer", "SegmentOptimizer", "Wal", "SegmentCreator",
        # 查询语言
        "QueryEnum", "PlannedQuery", "Scroll", "PrefetchQuery", "RecommendQuery",
        "DiscoverQuery", "FormulaQuery", "Mmr", "ScoreFusion",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "qdrant 源码不在本机")
    def test_符号能在源码里找到(self):
        parts = []
        for base in ("lib", "src"):
            root = Path(self.ROOT) / base
            if not root.is_dir():
                continue
            for p in root.rglob("*.rs"):
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 5_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 qdrant 源码里找不到：{missing}")

    def test_符号表够大且去重(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30)
        self.assertEqual(len(self.SYMBOLS), len(set(self.SYMBOLS)))

    def test_core词表够大(self):
        self.assertGreaterEqual(len(TestQdrantCoreCoverage.CORE), 20)
        self.assertEqual(len(TestQdrantCoreCoverage.CORE),
                         len(set(TestQdrantCoreCoverage.CORE)))


if __name__ == "__main__":
    unittest.main()
