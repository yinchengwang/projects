# -*- coding: utf-8 -*-
"""weaviate 特性清单的门禁。

与 test_faiss_features.py 同构的通用判据 + weaviate 专属检查：
- 通用判据：特性条数（T4-巨放宽区间 70-110）、无 0 图、骨架合法且同条不重复、理由写卡点
- 项目专属：必须覆盖 Collection/Bucket/Memtable/WAL/Segment/HNSW/量化/BM25/
  Hybrid/多租户/分片/Raft/副本/队列/备份/GraphQL/向量化
- 防串项目：他库专有机制（faiss 工厂字符串、hnswlib SpaceInterface、leveldb
  LSM 家族、lmdb、memcached、Milvus 段合并、pgvector varlena、DiskANN Vamana、
  sqlite-vec vec0、vectorchord、aerospike、postgres 内核词）带语境禁用；
  weaviate 自有概念（LSMKV/Bucket/RaftTenant 等出现在 weaviate 源码里）
  是本库实现，不列入禁用，避免误伤。
- 防虚构：SYMBOLS 必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import weaviate_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T4-巨档清单放宽 70-110 页；低于 70 是漏整块，高于 110 是在按函数切。"""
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

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")

    def test_深页约占三分之一(self):
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.22, f"深页比 {ratio:.2f} 太低")
        self.assertLessEqual(ratio, 0.45, f"深页比 {ratio:.2f} 太高")


class TestFigurePlan(unittest.TestCase):
    def test_零图特性不存在(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每条图数二到四(self):
        bad = [(f, len(figs)) for _, f, _, figs in _all() if not (2 <= len(figs) <= 4)]
        self.assertEqual(bad, [], f"每特性应配 2-4 图：{bad}")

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


class TestWeaviateCoreCoverage(unittest.TestCase):
    """weaviate 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "Bucket", "Memtable", "WAL", "Segment", "Collection",
        "HNSW", "Flat", "Dynamic", "BM25", "Hybrid",
        "Tenant", "Shard", "Raft", "副本", "队列",
        "备份", "GraphQL", "向量化", "乘积量化", "旋转量化",
        "二值量化", "倒排", "墓碑", "一致性", "引用",
        "分片", "近向量", "nearVector", "nearText", "TTL",
        "Scheduler", "Finder", "Repairer",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 weaviate 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境）。

    weaviate 自有实现（LSMKV/Bucket/Raft 等出现在 weaviate 源码里）不列禁用；
    faiss 工厂字符串、hnswlib、leveldb 家族等他库专名按语境禁用。
    本清单文本里不应出现下列任何词。
    """

    FAISS_ONLY = ["index_factory", "IndexFlat", "IVFFlat", "IVFPQ", "ProductQuantizer",
                  "index_factory字符串"]
    HNSWLIB_ONLY = ["SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger", "hnswlib"]
    LEVELDB_ONLY = [
        "SSTable", "MANIFEST", "VersionEdit", "MemTable",
        "WriteBatch", "leveldb", "TableCache", "DBImpl", "Compaction",
    ]
    LMDB_ONLY = ["mdb_page", "MDB_env", "MDB_cursor", "lmdb"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "memcached", "item_alloc"]
    MILVUS_ONLY = ["Milvus"]
    PGVECTOR_ONLY = ["varlena", "pgvector", "heaptids", "opclass", "ivfflat.probes"]
    DISKANN_ONLY = ["Vamana", "DiskANN", "磁盘图索引"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector", "TurboQuant"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "as_record", "aerospike", "sprig"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "TOAST"]
    CHROMA_ONLY = ["chroma", "ChromaDB", "Hnswlib"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "milvus": MILVUS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "diskann": DISKANN_ONLY,
        "sqlite": SQLITE_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres内核": POSTGRES_ONLY,
        "chroma": CHROMA_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有他库专属词(self):
        text = self._text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 weaviate 源码。

    一次扫完关键 Go 目录文件，别每个符号都重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\weaviate"

    SYMBOLS = [
        # 存储与倒排
        "Bucket", "Memtable", "CommitLogger", "SegmentGroup", "WAL",
        "Cursor", "CycleCallback", "RoaringSet", "PropLengthTracker",
        "Searcher", "Analyzer", "Tokenization", "DocID",
        "invertedIndex", "indexcheckpoint",
        # 向量索引与量化
        "HNSW", "hnswConfig", "VectorIndex", "CompressionBQ",
        "ProductQuantizer", "RotationalQuantization", "RQ4",
        # 集合、分片与查询
        "Collection", "Shard", "shardState", "Traverser", "Explorer",
        "nearVector", "nearText", "hybrid", "rerank", "generative",
        # 集群、副本与队列
        "Raft", "ClusterState", "Replica", "Finder", "Queue",
        "Scheduler", "Tenant", "Backup",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "weaviate 源码不在本机")
    def test_符号能在源码里找到(self):
        root = Path(self.ROOT)
        parts = []
        for base in ("adapters/repos/db", "entities", "usecases", "cluster"):
            d = root / base
            for p in d.rglob("*.go"):
                if "_test" in p.name:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 500_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 weaviate 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
