# -*- coding: utf-8 -*-
"""DiskANN 特性清单的门禁。

与 test_faiss_features.py 同构的通用判据 + DiskANN 专属检查：
- 通用判据：特性条数（T3-大 70-110）、无 0 图、骨架合法且同条不重复、理由写卡点
- 项目专属：必须覆盖 Vamana 建图与剪枝、PQ/SQ/球形/MinMax 量化、Knn/Range/分页、
  磁盘扇区布局与对齐读、就地删除、epoch 回收、Bf-Tree、标签过滤、基准工具
- 防串项目：他库专有机制（faiss 的 index_factory/nprobe、hnswlib 的
  SpaceInterface、milvus 的段合并、pgvector 的 varlena、weaviate/qdrant 的
  命名空间与分片、sqlite-vec 的 vec0 等）带语境禁用；DiskANN 自有名词
  （Vamana/PQ/Sector/BFTree/Garnet/Roaring）是本仓实现或本仓依赖，不列入禁用，
  避免误伤。
- 防虚构：SYMBOLS 必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import diskann_features as F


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

    def test_特性名不重复(self):
        names = [f for _, f, _, _ in _all()]
        dup = {n for n in names if names.count(n) > 1}
        self.assertEqual(dup, set(), f"同一特性出现了两次：{dup}")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")

    def test_深页约占三分之一(self):
        """设计文档 §3.2：深页是少数跨文件机制链，不该过半也不该是点缀。"""
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.2, f"深页只占 {ratio:.0%}，判据太松")
        self.assertLessEqual(ratio, 0.45, f"深页占 {ratio:.0%}，判据太泛")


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

    def test_每特性图数在区间(self):
        """每条特性 2-4 图：1 图讲不清机制，5 图是把正文搬进图里。"""
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f}: 只有 {len(figs)} 张图")
                self.assertLessEqual(len(figs), 4, f"{f}: 有 {len(figs)} 张图")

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


class TestDiskannCoreCoverage(unittest.TestCase):
    """DiskANN 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        # 建图与剪枝
        "Vamana", "RobustPrune", "alpha", "l_build", "max_degree", "反向边",
        "multi_insert", "邻接表", "工作集", "起点", "PiPNN", "遮挡",
        # 量化
        "PQ", "SQ", "球形量化", "MinMax", "二值", "BitSlice", "码本",
        "距离表", "哈达玛", "MaxSim", "k-means",
        # 搜索
        "Knn", "beam", "优先队列", "scratch", "范围搜索", "分页", "多样性",
        "多跳", "内联过滤", "自适应L",
        # 磁盘
        "扇区", "GraphHeader", "对齐", "IO", "缓存", "重排", "布局",
        # 过滤与并发
        "标签", "倒排", "posting list", "beta", "就地删除", "软删除",
        "epoch", "槽位", "minibatch",
        # 后端与工具
        "BfTree", "内部ID", "Garnet", "空闲空间图", "侧车", "基准",
        "真实近邻", "SIMD", "距离函数", "元素类型", "对象池", "平坦",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 DiskANN 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境）。

    DiskANN 自有名词（Vamana/PQ/Sector/BFTree/Garnet/Roaring/BitSlice）是本仓实现
    或本仓依赖的组件名，不列禁用；faiss 的工厂字符串语法、hnswlib 的内部类名、
    milvus 的段合并模型、pgvector 的 varlena、weaviate/qdrant 的分片命名等按语境禁用。
    """

    FAISS_ONLY = ["index_factory", "nprobe", "efConstruction", "IVFPQ", "IndexFlat",
                  "ProductQuantizer", "Clustering k-means 训练", "GPU索引"]
    HNSWLIB_ONLY = ["SpaceInterface", "VisitedList", "DELETE_MARK", "hnswlib",
                    "ef_search", "多层跳表"]
    MILVUS_ONLY = ["Milvus", "Compaction", "段合并", "segment合并", "querynode", "dataloader"]
    PGVECTOR_ONLY = ["varlena", "pgvector", "heaptids", "opclass", "ivfflat.probes"]
    WEAVIATE_ONLY = ["weaviate", "HNSW分片", "shard replica", "向量化模块"]
    QDRANT_ONLY = ["qdrant", "segment优化", "WAL段", "payload索引"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "TurboQuant"]
    LEVELDB_ONLY = ["LSM", "SSTable", "MANIFEST", "VersionEdit", "MemTable", "WriteBatch"]
    CHROMA_ONLY = ["collection元数据", "chroma", "hnswlib后端"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "milvus": MILVUS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "weaviate": WEAVIATE_ONLY,
        "qdrant": QDRANT_ONLY,
        "sqlite": SQLITE_ONLY,
        "leveldb": LEVELDB_ONLY,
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
    """清单里暗引的符号必须真实存在于 DiskANN 源码。

    一次扫完仓库里全部 .rs，别每个符号都重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\diskann"

    SYMBOLS = [
        # 图算法与配置
        "DiskANNIndex", "AdjacencyList", "PruneKind", "robust_prune",
        "IntraBatchCandidates", "StartPointStrategy", "InplaceDeleteMethod",
        "ConsolidateKind", "SearchStats", "DegreeStats",
        "MAX_OCCLUSION_SIZE", "GRAPH_SLACK_FACTOR", "ALPHA",
        "InsertStrategy", "PruneStrategy", "SearchStrategy", "SearchAccessor",
        "PruneAccessor", "DataProvider", "SetElement", "to_internal_id",
        "BackedgeBuffer", "SortedNeighbors", "pipnn",
        # 搜索
        "Knn", "Range", "FilteredRange", "MultihopFilterSearch",
        "DiverseSearchParams", "AdaptiveL", "PagedSearch", "SearchScratch",
        "SearchRecord", "SearchOutputBuffer", "NeighborPriorityQueue",
        "DiverseNeighborQueue", "QueryLabelProvider", "BetaFilter",
        "DeterminantDiversityParams",
        # 量化
        "ScalarQuantizer", "SphericalQuantizer", "MinMax", "BinaryQuantizer",
        "BitSlice", "TransposedTable", "BasicTable", "DoubleHadamard",
        "PaddingHadamard", "RandomRotation", "MaxSim", "Lloyds", "Poly",
        # 磁盘与内存
        "GraphHeader", "GraphMetadata", "DiskSectorGraph", "DiskIndexWriter",
        "DiskIndexReader", "SearchMode", "QuantizationType", "SphericalBits",
        "PQScratch", "AlignedFileReader", "max_n_batch_sector_read",
        "search_io_limit", "num_nodes_to_cache", "Freelist", "AtomicTag",
        "Intrusive", "Prefetch", "FullPrecision", "Quantized",
        # 后端、过滤与基础
        "BfTreeProvider", "BfTreeId", "StripedLocks", "GarnetProvider",
        "FreeSpaceMap", "RoaringTreemap", "VectorId", "VectorRepr",
        "ANNError", "ANNResult", "SIMDVector", "Architecture", "dispatch2",
        "Target2", "DistanceFunction", "PreprocessedDistanceFunction",
        "Reborrow", "Metric", "Half",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "DiskANN 源码不在本机")
    def test_符号能在源码里找到(self):
        parts = []
        for p in Path(self.ROOT).rglob("*.rs"):
            if "target" in p.parts:
                continue
            try:
                parts.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 2_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 DiskANN 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
