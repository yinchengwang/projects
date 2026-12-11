# -*- coding: utf-8 -*-
"""hnswlib 特性清单的门禁。

**这个文件的存在本身就是一条结论**：faiss HNSW 的三条颗粒度判据与 17 类骨架能迁移，
但条目一条都不能搬。测试分三类：

- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖头文件库 / SpaceInterface / 持久化 / 绑定等 hnswlib 核心机制
- 防串词与防虚构：faiss 专属词不许出现；清单里的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import hnswlib_features as F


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


class TestHnswlibCoverage(unittest.TestCase):
    """hnswlib 独有的能力必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "SpaceInterface", "头文件即库", "Space", "SIMD", "linkLists_", "maxM0_",
        "getRandomLevel", "入口点", "getNeighborsByHeuristic2", "双向连边",
        "updatePoint", "searchBaseLayer", "VisitedList", "searchKnn",
        "searchKnnCloserFirst", "停止条件", "多向量", "删除标记", "resizeIndex",
        "二进制存盘", "StatusOr", "Python", "pickle", "过滤",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c for _, f, c, _ in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 hnswlib 核心机制：{kw}")


class TestNoFaissBleed(unittest.TestCase):
    """不许把 faiss HNSW 的条目或符号抄过来：两个项目都叫 HNSW，但机制不同。"""

    FORBIDDEN = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "prune_headroom", "count_below", "neighbor_range",
        "num_panorama_levels", "flip_to_ivf", "PQ / SQ", "B-tree", "堆页",
        "pd_lower", "pd_upper", "WAL", "MVCC", "VACUUM",
    ]

    def test_没有_faiss_专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是 faiss/postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 hnswlib 符号必须真实存在于源码。

    这是防「我编了一个看起来像真的函数名」。一次扫完所有 .h/.hpp/.cpp，
    别每个符号都重扫。源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """
    HNSWLIB_ROOT = r"D:\opensource-repos\extension\hnswlib"

    SYMBOLS = [
        "SpaceInterface", "DISTFUNC", "get_data_size", "get_dist_func",
        "get_dist_func_param", "L2Space", "InnerProductSpace", "L2Sqr",
        "InnerProductDistance", "L2SqrSIMD16ExtResiduals", "HierarchicalNSW",
        "getRandomLevel", "searchBaseLayer", "searchBaseLayerST",
        "getNeighborsByHeuristic2", "mutuallyConnectNewElement",
        "addPointWithLevel", "addPoint", "searchKnn", "searchKnnCloserFirst",
        "searchKnnNoExceptions", "searchStopConditionClosest", "updatePoint",
        "repairConnectionsForUpdate", "BaseFilterFunctor",
        "BaseSearchStopCondition", "BaseMultiVectorSpace",
        "MultiVectorL2Space", "MultiVectorSearchStopCondition",
        "EpsilonSearchStopCondition", "BruteforceSearch", "VisitedList",
        "VisitedListPool", "getFreeVisitedList", "releaseVisitedList",
        "label_lookup_", "getExternalLabel", "getInternalIdByLabel",
        "kInvalidInternalId", "DELETE_MARK", "markDeleteNoExceptions",
        "unmarkDeletedInternal", "deleted_elements", "allow_replace_deleted_",
        "element_levels_", "linkLists_", "data_level0_memory_",
        "size_data_per_element_", "label_offset_", "size_links_level0_",
        "size_links_per_element_", "maxM0_", "enterpoint_node_",
        "resizeIndex", "saveIndexNoExceptions", "loadIndexNoExceptions",
        "indexFileSize", "Status", "StatusOr", "HNSWLIB_THROW_RUNTIME_ERROR",
        "StreamExceptionsOff", "ParallelFor", "CustomFilterFunctor",
        "getIndexParams", "createFromParams", "getAnnData", "setAnnData",
        "normalize_vector",
    ]

    @unittest.skipUnless(os.path.isdir(HNSWLIB_ROOT), "hnswlib 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        cache = {"text": None}

        def corpus():
            if cache["text"] is None:
                parts = []
                for p in Path(self.HNSWLIB_ROOT).rglob("*"):
                    if p.suffix not in (".h", ".hpp", ".cpp"):
                        continue
                    try:
                        parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                    except OSError:
                        pass
                cache["text"] = "\n".join(parts)
            return cache["text"]

        body = corpus()
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        for sym in self.SYMBOLS:
            with self.subTest(sym=sym):
                self.assertIn(sym, body, f"符号 {sym} 在 hnswlib 源码里找不到")


if __name__ == "__main__":
    unittest.main()
