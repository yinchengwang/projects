# -*- coding: utf-8 -*-
"""vespa 特性清单的门禁。

与 test_faiss_features.py 同构的通用判据 + vespa 专属检查：
- 通用判据：特性条数（T5-超巨按 T3 放宽 70-110）、无 0 图、骨架合法且同条不重复、
  理由写卡点、平均图数、骨架种类、字数按页型累加
- 项目专属：必须覆盖 schema 声明、派生索引、HNSW 图与查询项、排序配置、
  张量类型与表达式、索引脚本、proton 段管理、分布与集群状态
- 防串项目：他库专有机制（faiss 工厂与量化管线、hnswlib 插槽与删除标记、
  Milvus 段合并、pgvector/sqlite 接入、leveldb/lmdb/memcached 存储词、
  vectorchord、aerospike、postgres 内核词）带语境禁用；vespa 自有类名
  （HnswIndex/HnswGraph/TensorAttribute/IndexManager 等）是本库实现，不列入禁用。
- 防虚构：SYMBOLS 必须能在真实源码里搜到（本机无源码时跳过）
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import vespa_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T5-超巨按 T3 放宽到 70-110 页；低于 70 是漏整块，高于 110 是在按类切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 110, f"{n} 条，可能按类切了")

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_分组数在区间内(self):
        """按用户能力分组：太少会让单组几十页，太多会出现 1-2 页的碎片组。"""
        self.assertGreaterEqual(len(F.GROUPS), 4)
        self.assertLessEqual(len(F.GROUPS), 8, f"{len(F.GROUPS)} 组太碎")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页占比约三分之一(self):
        """T5 项目深页目标约 1/3；全浅是没读源码，全深是判据失效。"""
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreater(ratio, 0.22, f"深页只占 {ratio:.0%}，深页判据没生效")
        self.assertLess(ratio, 0.45, f"深页占 {ratio:.0%}，判据写宽了")

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")

    def test_特性标题不重复(self):
        names = [f for _, f in [(x[0], x[1]) for x in _all()]]
        self.assertEqual(len(names), len(set(names)), "有两页用同一个标题")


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

    def test_每页都写了用户能做什么(self):
        """「用户能做什么」是分组的依据，不许空着或只写一句名词短语。"""
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(c), 20, f"{f}: 用户能力写太短 —— {c}")


class TestVespaCoreCoverage(unittest.TestCase):
    """vespa 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        # schema 与派生
        "Schema", "SDField", "DocumentType", "派生", "IndexSchema", "AttributeFields",
        "StringFieldValue", "DocumentUpdate", "字段路径", "文法", "FieldSets",
        # 图索引与向量查询
        "HNSW", "HnswIndex", "HnswGraph", "nearestNeighbor", "张量", "属性",
        "targetHits", "totalTargetHits", "探索", "剪枝", "距离", "插入建图",
        # 查询与排序
        "查询项", "weakAnd", "targetHits", "RankProfile", "RankFeatures", "排序",
        "分页", "归并", "搜索器链",
        # 张量表达式
        "TensorType", "indexed", "mapped", "Join", "Concat", "Reduce", "Map",
        "Rename", "地址",
        # 索引语言
        "脚本", "to_tensor", "embed", "ngram", "tokenize", "索引语言",
        # proton
        "DocumentDB", "IndexManager", "内存段", "磁盘段", "flush", "属性头",
        # 分布
        "Distribution", "ClusterState", "BucketId", "命名空间", "副本", "迁移",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 vespa 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL。

    vespa 自有实现类名（HnswIndex/HnswGraph/TensorAttribute/IndexManager/
    BucketId/ClusterState 等出现在 vespa 源码里）不列禁用；只禁前序项目
    的专名与本项目不存在的存储形态，避免误伤「搜索」「属性」这类通用词。
    """

    FAISS_ONLY = ["IndexHNSW", "RaBitQ", "Panorama", "Cagra", "MinimaxHeap",
                  "VisitedTable", "index_factory", "ProductQuantizer",
                  "nprobe", "efConstruction", "IndexIVF"]
    HNSWLIB_ONLY = ["SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger",
                    "hnswlib", "pickle"]
    MILVUS_ONLY = ["Milvus", "段合并", "segment合并", "Compaction"]
    PGVECTOR_ONLY = ["varlena", "pgvector", "heaptids", "opclass", "ivfflat"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vss",
                   "TurboQuant", "blob_reopen", "影子表"]
    LEVELDB_ONLY = ["LSM", "SSTable", "MANIFEST", "VersionEdit", "MemTable",
                    "WriteBatch", "leveldb", "TableCache"]
    LMDB_ONLY = ["mdb_page", "MDB_env", "MDB_cursor", "lmdb", "COW"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "memcached", "item_alloc"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "as_record", "aerospike", "sprig", "fabric"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "TOAST",
                     "VACUUM", "MVCC"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "milvus": MILVUS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "sqlite": SQLITE_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres内核": POSTGRES_ONLY,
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

    def test_没有纯运维清单词(self):
        """本项目只盘能落到具体文件与机制的特性，部署与监控术语不算机制。"""
        ops = ["Kubernetes", "Helm", "kubectl", "Prometheus", "Grafana"]
        text = self._text()
        hit = [w for w in ops if w in text]
        self.assertEqual(hit, [], f"清单里混进了纯运维词：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 vespa 源码。

    只扫十个源码根的 main 源码（跳过 src/test 与 tests 目录），一次读完复用。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\vespa"

    # 只扫这些子树的 main 源码：覆盖 document/config-model/容器/张量/C++ 核/分布。
    SUBTREES = (
        "document/src/main",
        "document/src/vespa/document/bucket",
        "config-model/src/main",
        "container-search/src/main",
        "vespajlib/src/main",
        "documentapi/src/main",
        "indexinglanguage/src/main",
        "searchlib/src/vespa",
        "searchcore/src/vespa",
        "vdslib/src/vespa",
        "storage/src/vespa",
    )
    SUFFIXES = (".java", ".h", ".cpp", ".hpp", ".jj")

    SYMBOLS = [
        # 文档模型与 schema 声明
        "DocumentType", "SDDocumentType", "SDField", "DocumentUpdate",
        "DocumentId", "TensorFieldValue", "StringFieldValue", "FieldValue",
        "DocumentTypeRepo", "FieldSets", "ImportedFields",
        # 派生与排序配置
        "IndexSchema", "AttributeFields", "DerivedConfiguration", "RankProfile",
        "RankProfileRegistry", "HnswIndexParams", "SchemaParser",
        # 查询与排序
        "NearestNeighborItem", "DotProductItem", "WeakAndItem", "PhraseItem",
        "PrefixItem", "QueryCanonicalizer", "Ranking", "RankFeatures",
        "QueryProfile", "SearchChain", "Searcher",
        # 张量类型与表达式
        "TensorType", "TensorTypeParser", "TensorAddress", "IndexedTensor",
        "Join", "Concat", "Reduce", "Rename",
        # 索引语言
        "ToTensorExpression", "NGramExpression", "EmbedExpression",
        "JoinExpression", "LowerCaseExpression", "NormalizeExpression",
        "SummaryExpression", "ExecutionContext", "IndexExpression",
        "AttributeExpression", "TokenizeExpression",
        # C++ 核：图索引与属性
        "HnswIndex", "HnswGraph", "HnswIndexType", "NearestNeighborIndex",
        "DefaultNearestNeighborIndexFactory", "TensorAttribute",
        "DenseTensorAttribute", "DirectTensorAttribute", "DistanceCalculator",
        "EuclideanDistanceFunctionFactory", "AngularDistanceFunctionFactory",
        "HammingDistanceFunctionFactory", "MultiValueAttribute",
        "AttributeHeader", "AttributeVector",
        # proton 与分布
        "DocumentDB", "DocumentDBReconfig", "IndexManager", "DiskIndexWrapper",
        "MemoryIndexWrapper", "Distribution", "ClusterState", "ContentCluster",
        "SearchCluster", "BucketId", "BucketSpace", "DocumentProtocol",
    ]

    @classmethod
    def setUpClass(cls):
        root = Path(cls.ROOT)
        if not root.is_dir():
            return
        parts, total = [], 0
        for rel in cls.SUBTREES:
            base = root / rel
            if not base.is_dir():
                continue
            for p in base.rglob("*"):
                if not p.is_file() or p.suffix not in cls.SUFFIXES:
                    continue
                text_path = str(p).replace("\\", "/")
                if "/src/test" in text_path or "/tests/" in text_path:
                    continue
                try:
                    body = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                parts.append(body)
                total += len(body)
                if total > 40_000_000:   # 防御：路径指错时不至于读穿整盘
                    break
        cls._body = "\n".join(parts)

    def test_符号能在源码里找到(self):
        if not Path(self.ROOT).is_dir():
            self.skipTest("vespa 源码不在本机")
        self.assertGreater(len(self._body), 5_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in self._body]
        self.assertEqual(missing, [], f"这些符号在 vespa 源码里找不到：{missing}")

    def test_符号数量够(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "SYMBOLS 太少，覆盖不住核心机制")


if __name__ == "__main__":
    unittest.main()
