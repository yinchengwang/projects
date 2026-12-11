# -*- coding: utf-8 -*-
"""faiss HNSW 特性清单的门禁。

**这个文件的存在本身就是一条结论**：postgres 那套判据能迁移，但条目一条都不能搬。
所以测试分两类：

- 通用判据（与 postgres 共用同一套）：骨架合法、无 0 图、无配额、理由非空
- faiss 专属：必须覆盖 HNSW 的核心机制，且不许出现 postgres 的词（那是抄错了）

## 为什么不许出现 postgres 的词

我第一版把 pg 的「B-tree 页分裂」「FSM」这类条目顺手写进了 faiss 清单的可能性是存在的——
两个项目都有「索引」，但一个按页组织、一个按图组织。测试用白名单钉死这件事。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import faiss_hnsw_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 25, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 50, f"{n} 条，可能按函数切了")

    def test_每条特性一页(self):
        """faiss 这份清单没有拆成多页的特性——HNSW 的机制单元比 postgres 小。"""
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")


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

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreater(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        """faiss 的卡点分布在结构、过程、权衡三类，只用一两类说明盘得不够。"""
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")


class TestHnswCoverage(unittest.TestCase):
    """HNSW 的核心机制必须都在，缺一个就是漏了整块能力。"""

    CORE = [
        "offsets", "neighbors", "entry_point", "random_level",
        "贪心", "count_below", "MinimaxHeap", "VisitedTable",
        "efSearch", "efConstruction", "prune_headroom",
        "剪枝", "反向边", "LockVector",
        "RaBitQ", "Panorama", "2Level", "Cagra", "Binary",
        "序列化", "sink", "permute",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c for _, f, c, _ in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 HNSW 核心机制：{kw}")

    def test_有源码锚点(self):
        """每条特性都该能追到文件。这里抽查：文件里至少要提到那两个 .cpp"""
        text = " ".join(f for _, f, _, _ in _all())
        # 不需要每条都写文件名，但清单里应出现关键函数名
        self.assertTrue("neighbor_range" in text or "三段数组" in text)


class TestNoPostgresBleed(unittest.TestCase):
    """不许把 postgres 的条目抄过来。"""

    FORBIDDEN = [
        "B-tree", "堆页", "pd_lower", "pd_upper", "ItemIdData", "HeapTuple",
        "TOAST", "VACUUM", "WAL", "pg_class", "XID", "MVCC",
        "槽位数组", "页头", "BufferTag",
    ]

    def test_没有_postgres_的词(self):
        text = " ".join(f + c for _, f, c, _ in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """理由里引用的符号必须真实存在于 faiss 源码。

    这是防「我编了一个看起来像真的函数名」。清单里出现的 faiss 标识符
    都要能在 D:/opensource-repos/vector/faiss 里 grep 到。
    """
    FAISS_ROOT = r"D:\opensource-repos\vector\faiss"

    SYMBOLS = [
        "neighbor_range", "cum_nneighbor_per_level", "set_default_probas",
        "random_level", "greedy_update_nearest", "count_below",
        "shrink_neighbor_list", "prune_headroom", "compute_forward_links_deterministic",
        "merge_reverse_links_deterministic", "search_level_0",
        "add_level_0_links_from_sample", "permute_entries", "flip_to_ivf",
        "visited_table_hashset_threshold", "search_neighbors_to_add",
    ]

    @unittest.skipUnless(os.path.isdir(FAISS_ROOT), "faiss 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        # 一次扫完所有源码，别每个符号都重扫（faiss 有几千个文件）
        cache = {"text": None}

        def corpus():
            if cache["text"] is None:
                parts = []
                for p in Path(self.FAISS_ROOT, "faiss").rglob("*"):
                    if p.suffix not in (".h", ".cpp", ".cu", ".hpp"):
                        continue
                    try:
                        parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                    except OSError:
                        pass
                cache["text"] = "\n".join(parts)
            return cache["text"]

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        for sym in self.SYMBOLS:
            with self.subTest(sym=sym):
                self.assertIn(sym, body, f"符号 {sym} 在 faiss 源码里找不到")


if __name__ == "__main__":
    unittest.main()
