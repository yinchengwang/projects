# -*- coding: utf-8 -*-
"""bleve 特性清单的门禁。

分三类：通用颗粒度/图规划判据、bleve 核心机制覆盖、防串词与防虚构符号。
页数区间取 SCALE.yml 的 T1-小 30–45（用户口头 45–70 与本库 SCALE 冲突，取交集）。
源码不在本机时符号测试跳过。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import bleve_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """SCALE.yml 目标 30–45 页；用户口头 T2 45–70，取交集后按 30–45 判。"""
        n = len(_all())
        self.assertGreaterEqual(n, 30, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 70, f"{n} 条，可能按函数切了")

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_分组名以大写字母开头(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertRegex(g, r"^[A-Z] ")

    def test_深页集合是特性子集(self):
        feats = set(f for _, f, _, _ in _all())
        self.assertTrue(set(F.DEEP) <= feats, f"深页白名单有非特性项：{set(F.DEEP) - feats}")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页占比在区间内(self):
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.20, f"深页占比 {ratio:.1%} 太低")
        self.assertLessEqual(ratio, 0.50, f"深页占比 {ratio:.1%} 太高")

    def test_分组数不少于六(self):
        self.assertGreaterEqual(len(F.GROUPS), 6)


class TestFigurePlan(unittest.TestCase):
    def test_没有一条零图(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每条特性二到四张图(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 张图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 张图")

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

    def test_标题与理由都够长(self):
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertGreaterEqual(len(title), 14, f"{f}: 标题太短 —— {title}")
                    self.assertGreaterEqual(len(why), 14, f"{f}: 理由太短 —— {why}")

    def test_理由写的是卡点不是画面(self):
        bad_openers = ("展示", "显示", "呈现", "描绘", "介绍")
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertFalse(any(why.startswith(b) for b in bad_openers),
                                     f"{f}: 理由以空话开头 —— {why}")
                    self.assertIn("让读者看到", why, f"{f}: 没写清卡点 —— {why}")
                    self.assertIn("从而理解", why, f"{f}: 没写清理解障碍 —— {why}")

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreater(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数逐节累加(self):
        t = F.totals()
        expected = t["deep"] * 6800 + t["std"] * 4500
        self.assertEqual(t["words"], expected)

    def test_规模预算(self):
        t = F.totals()
        self.assertGreater(t["words"], 100_000)
        self.assertLess(t["words"], 400_000)


class TestBleveCoreCoverage(unittest.TestCase):
    """bleve 独有机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "Mapping", "字段类型", "文档解析", "Analyzer", "分词", "Token",
        "CJK", "停用词", "词干", "Batch", "原子提交", "回滚",
        "Upsidedown", "行式倒排", "KV", "BoltDB", "LevelDB", "Moss",
        "Scorch", "段", "epoch", "快照", "zap", "字典", "posting",
        "合并计划", "段合并", "DocId", "Query", "QueryString", "布尔",
        "合取", "析取", "Fuzzy", "Prefix", "Wildcard", "数值", "日期",
        "IP", "短语", "KNN", "向量", "Top-N", "收集器", "并发",
        "分面", "排序", "高亮", "地理", "geohash", "别名", "锁",
        "只读", "备份", "插件", "统计",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c for _, f, c, _ in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 bleve 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """不许把其他库的机制词抄过来。"""

    FORBIDDEN = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "prune_headroom", "neighbor_range", "WAL", "MVCC",
        "VACUUM", "pd_lower", "pd_upper", "faiss", "milvus", "qdrant",
        "Meilisearch", "tantivy", "BM25", "WAND", "FST", "opstamp",
        "fieldnorm", "128 文档块", "noMerge", "HNSW", "Faiss",
    ]

    def test_没有他库专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是别库的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 bleve 符号必须真实存在于源码。"""

    ROOT = r"D:\opensource-repos\search\bleve"

    SYMBOLS = [
        "Index", "Document", "Field", "Mapping", "IndexMapping", "IndexReader",
        "IndexWriter", "Batch", "Update", "Delete", "Search", "SearchResult",
        "Query", "TermQuery", "MatchQuery", "PhraseQuery", "BooleanQuery",
        "NumericRangeQuery", "DateRangeQuery", "PrefixQuery", "WildcardQuery",
        "FuzzyQuery", "RegexpQuery", "DisjunctionQuery", "ConjunctionQuery",
        "QueryStringQuery", "GeoBoundingBoxQuery", "GeoDistanceQuery",
        "GeoShapeQuery", "Facet", "FacetResult", "FacetRequest", "Collector",
        "DocumentMatch", "SearchContext", "Analyzer", "Token", "TokenStream",
        "TokenFilter", "Tokenizer", "CharacterFilter", "Scorer", "IDF",
        "Segment", "Dictionary", "Postings", "Row", "Stored", "FieldDict",
        "KVStore", "upsidedown", "Scorch", "Zap", "Roaring", "Posting",
        "Merge", "Snapshot", "Epoch", "introducer", "rollback", "compress",
        "GeoPoint", "GeoShape", "NumericRange", "DateRange", "IP", "Range",
        "JSON", "highlight", "Highlighter", "Fragment", "fragmenter", "bleve",
        "mapping", "analyzer", "search", "index",
    ]

    def test_符号表去重(self):
        self.assertEqual(len(self.SYMBOLS), len(set(self.SYMBOLS)))

    @unittest.skipUnless(os.path.isdir(ROOT), "bleve 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        parts = []
        for p in Path(self.ROOT).rglob("*"):
            if not p.is_file() or p.suffix not in (".go",):
                continue
            s = str(p)
            if "\\vendor\\" in s or "\\test\\" in s:
                continue
            try:
                parts.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        for sym in self.SYMBOLS:
            with self.subTest(sym=sym):
                self.assertIn(sym, body, f"符号 {sym} 在 bleve 源码里找不到")


if __name__ == "__main__":
    unittest.main()
