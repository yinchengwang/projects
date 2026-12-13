# -*- coding: utf-8 -*-
"""milvus 特性清单的门禁。

与 test_pgvector_features.py 同构的通用判据 + milvus 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 Binlog、Compaction(L0/Mix/聚类)、Segcore 段、Knowhere
  索引、协调副本、消息流水位
- 防串项目：pgvector 的 varlena/opclass/heaptids、faiss 的 IndexIVF/RaBitQ、
  qdrant 的 segment payload 等他库机制一律不许出现（带语境，不误禁通名）
- 防虚构：清单暗引的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import milvus_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T5-超巨按 T4/T5 放宽区间 70-110 页；低于 70 是漏了整块能力，高于 110 是按函数切。"""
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
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestMilvusCoreCoverage(unittest.TestCase):
    """milvus 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "Schema", "BinlogWriter", "EventHeader", "BinlogReader", "DataCodec",
        "DeltaData", "PartialUpdate", "Upsert", "Compaction", "L0", "Mix",
        "Clustering", "MergeSort", "Segment", "growing", "Sealed",
        "Knowhere", "KmeansClustering", "BuildSession", "IndexLoader",
        "SkipIndex", "PQ", "BM25", "RootCoord", "MetaTable", "TimetickSync",
        "DataCoord", "QueryCoord", "Replica", "Proxy", "MsgStream",
        "TimeTick", "Flush", "DeletedRecord", "FieldData", "PackedWriter",
        "DataSorter", "MemoryPlanner", "ConfigKnowhere", "ResourceGroup",
        "TargetManager", "DistManager", "Broker", "RecordMaterializer",
        "水位", "位图", "etcd", "向量", "稀疏", "动态字段", "分区键",
        "IVF", "HNSW", "Flat", "对象存储", "时间戳",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 milvus 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专属机制词一律 FAIL，带语境不误禁通名。

    milvus 自己用 IVF/HNSW/Flat 指 Knowhere 索引类型、自己有 compaction
    机制，故不把这些通名当禁用项；禁的是他库的专有类型名与实现细节。
    """

    PGVECTOR_ONLY = [
        "varlena", "opclass", "heaptids", "ivfflat", "hnswbuild", "TOAST",
        "pgvector", "halfvec", "sparsevec",
    ]
    FAISS_ONLY = [
        "IndexIVF", "IndexHNSW", "IndexFlat", "RaBitQ", "Panorama", "Cagra",
        "2Level", "MinimaxHeap", "VisitedTable", "hnswlib", "faiss",
    ]
    QDRANT_ONLY = [
        "segment payload", "qdrant", "payload index",
    ]
    SQLITE_VEC_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector"]
    LEVELDB_ONLY = [
        "SSTable", "VersionEdit", "MemTable", "WriteBatch", "MANIFEST",
    ]
    LMDB_ONLY = ["mdb_page", "MDB_cursor", "MDB_env"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "item_alloc"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "VACUUM"]
    VECTORCHORD_ONLY = ["vchordg", "vchordrq", "rabitq varlena", "amrescan"]

    GROUPS = {
        "pgvector": PGVECTOR_ONLY,
        "faiss/hnswlib": FAISS_ONLY,
        "qdrant": QDRANT_ONLY,
        "sqlite-vec/vector": SQLITE_VEC_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "postgres 内核": POSTGRES_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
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
    """清单里暗引的符号必须真实存在于源码。

    一次扫完所有 .go/.h/.cpp/.cc，别每个符号都重扫。源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\vector\milvus"

    # 核心类型、函数与机制名：都由 Go 侧与 C++ segcore/index 源码验证过。
    SYMBOLS = [
        # 存储与 Binlog
        "BinlogWriter", "BinlogRecordWriter", "BinlogReader", "EventWriter",
        "EventHeader", "EventReader", "FieldData", "DataCodec", "DeltaData",
        "DataSorter", "PackedWriter",
        # Schema 与协调
        "CollectionSchema", "FieldSchema", "RootCoord", "MetaTable",
        "Broker", "TimetickSync", "Proxy", "MetaCache", "PartialUpdate",
        # Compaction 与段生命周期
        "LevelZeroCompactionTask", "clusteringCompactionTask",
        "MixCompactor", "RecordMaterializer", "MergeSort", "SegmentWriter",
        "DataNode",
        # Segcore
        "SegmentInterface", "SegmentGrowingImpl", "ChunkedSegmentSealedImpl",
        "Collection", "DeletedRecord", "InsertRecord", "ConcurrentVector",
        "SegmentChunkReader", "Tokenizer", "PhraseMatch", "SearchResult",
        "TimestampIndex", "MemoryPlanner",
        # Knowhere 与构建
        "KnowhereEngine", "KnowhereGrowingVectorIndex", "BuildSession",
        "KmeansClustering", "IndexLoader", "SkipIndex", "PackedIndexLoad",
        "ConfigKnowhere",
        # QueryCoord / DataCoord
        "ReplicaManager", "TargetManager", "CollectionManager",
        "CoordinatorBroker", "DistManager", "SegmentDistManager",
        "ChannelDistManager", "ResourceGroup", "IndexService",
        # 消息流
        "InsertMsg", "DeleteMsg", "UpsertMsg", "TimeTickMsg", "FlushMsg",
        "Delegator", "SegcoreConfig",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "milvus 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".go", ".h", ".cpp", ".cc"):
                    continue
                s = str(p)
                if "thirdparty" in s or ".git" in s:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 milvus 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
