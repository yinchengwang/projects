# -*- coding: utf-8 -*-
"""chroma 特性清单的门禁。

与 test_pgvector_features.py 同构的通用判据 + chroma 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 WAL3 清单/片段/游标、Segment 三段、HNSW/SPANN/量化、
  查询编排、SysDb 目录、Python 客户端与 EmbeddingFunction、合拢与 GC
- 防串项目：前序十项目专属词；chroma 自身的 WAL3、Blockfile、SPANN 不禁用，
  postgres 的 WAL 按语境放行（chroma 的 WAL3 是自研日志），其余内核词仍禁
- 防虚构：清单与理由里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import chroma_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大档目标 70–110 页；低于 70 是漏了整块能力，高于 110 是在按函数切。"""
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


class TestChromaCoreCoverage(unittest.TestCase):
    """chroma 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "WAL3", "Manifest", "Fragment", "Cursor", "游标", "日志", "位点",
        "Segment", "Blockfile", "VersionFile", "段", "HNSW", "SPANN",
        "量化", "稀疏", "全文", "SysDb", "集合", "租户", "数据库",
        "EmbeddingFunction", "客户端", "合拢", "GC", "版本图", "谱系",
        "对象存储", "S3Storage", "KnnOrchestrator", "FilterOrchestrator",
        "OperationRecord", "MetadataValue", "条件写",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 chroma 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序十项目专属词一律 FAIL（带语境，不误禁 chroma 自有通名）。

    chroma 自身是分布式系统：WAL3、Manifest、Fragment、Blockfile、SPANN、
    BloomFilter（大小写敏感，禁的是 leveldb 小写 bloom）均为自有机制。
    向量索引侧他库专属的 faiss 训练、milvus 合拢、pgvector 类型词不进清单。
    """

    FAISS_ONLY = [
        "faiss", "hnswlib", "IndexHNSW", "RaBitQ", "Panorama", "Cagra",
        "2Level", "MinimaxHeap", "VisitedTable", "IndexIVF", "DiskANN",
    ]
    SQLITE_VEC_ONLY = ["sqlite-vec", "vec0", "rescore", "xBestIndex", "sqlite-vss"]
    SQLITE_VECTOR_ONLY = ["sqlite-vector", "TurboQuant", "BFloat16", "qtype"]
    # 注：chroma 的 compaction 指段合并（LocalCompactionManager / compaction 服务真实存在），
    # 与 leveldb 的 LSM compaction 不是同一机制，故不禁该词，其余 leveldb 专属词仍禁。
    LEVELDB_ONLY = [
        "LSM", "SSTable", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "leveldb",
        "TableCache", "DBImpl", "InternalKey",
    ]
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "MDB_", "lmdb", "B+ 树"]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "CAS token", "memcached", "item_alloc",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig", "aerospike",
        "as_index", "SWB", "defrag",
    ]
    POSTGRES_ONLY = [
        "pd_upper", "pg_class", "VACUUM", "TOAST", "B-tree",
        "XID", "pgpass", "HeapTuple",
    ]
    VECTORCHORD_ONLY = [
        "vectorchord", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple",
    ]
    # 本项目要守住的边界：他库机制名不得作为 chroma 条目出现
    OTHER_VECDB_ONLY = ["milvus", "varlena", "halfvec", "sparsevec", "ivfflat"]

    GROUPS = {
        "faiss/hnswlib": FAISS_ONLY,
        "sqlite-vec": SQLITE_VEC_ONLY,
        "sqlite-vector": SQLITE_VECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres 内核": POSTGRES_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "他库向量机制": OTHER_VECDB_ONLY,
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

    一次扫完所有 .rs/.py/.proto，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\chroma"

    SYMBOLS = [
        # WAL3 与日志服务
        "LogPosition", "FragmentSeqNo", "FragmentUuid", "Manifest",
        "ManifestManager", "ManifestReader", "Snapshot", "SnapshotPointer",
        "Cursor", "CursorStore", "ExponentialBackoff", "write_quorum",
        "LogReader", "scan_from_manifest", "BatchManager",
        "FragmentManagerFactory", "S3FragmentUploader", "S3FragmentPuller",
        "ReplicatedFragmentManagerFactory", "OperationRecord",
        "PushLogsRequest", "PullLogsRequest", "PushLogsCondition",
        "SealLogRequest", "ScrubLogRequest", "ForkLogsRequest",
        # Segment 与 Blockfile
        "RecordSegmentWriter", "RecordSegmentReader", "MetadataSegmentWriter",
        "MetadataSegmentReader", "BlockfileProvider", "OrderedBlockfileWriter",
        "BloomFilterManager", "DistributedHNSWSegmentWriter", "LocalSegmentManager",
        "VersionFile", "SegmentType", "SegmentUuid", "CollectionUuid",
        "DataRecord", "MaterializedLogOperation", "LogRecord",
        # HNSW / SPANN / 量化 / 距离
        "HnswIndexConfig", "HnswIndex", "DEFAULT_MAX_ELEMENTS", "DistanceFunction",
        # 查询编排
        "KnnOrchestrator", "FilterOrchestrator", "KnnHnswInput",
        # 目录与系统服务
        "SqliteSysDb", "ServiceBasedFrontend", "QueryService",
        "HeartbeatResponse", "OccReadToken", "GetAllCollectionInfoToCompactRequest",
        # 客户端与元数据
        "EmbeddingFunction", "DefaultEmbeddingFunction", "PersistentClient",
        "AsyncCollection", "CollectionCommon", "ConditionalTransaction",
        "AttachedFunction", "MetadataValue", "Schema", "CollectionConfiguration",
        "GetRequest", "QueryRequest", "SearchRequest", "CountRequest",
        # 存储与 GC
        "ObjectStorage", "S3Storage", "LocalStorage", "GarbageCollector",
        "Tenant", "Shard",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "chroma 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".rs", ".py", ".proto"):
                    continue
                if "target" in p.parts:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 chroma 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
