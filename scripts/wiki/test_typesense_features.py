# -*- coding: utf-8 -*-
"""typesense 特性清单的门禁。

测试分五类：
- 通用判据：页数、分组、图数、骨架、理由格式、深页占比、字数预算
- 项目专属：ART/posting/评分/查询编排/REST/Raft 等核心机制必须在
- 防串词：不属于 typesense 的 faiss/milvus/qdrant/pgvector/leveldb 词不许出现
- 防虚构：清单里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import typesense_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在目标区间内(self):
        """T1-小档目标 30–45 页。"""
        n = len(_all())
        self.assertGreaterEqual(n, 30, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 45, f"{n} 条，可能按函数切了")

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_分组数不少于六(self):
        self.assertGreaterEqual(len(F.GROUPS), 6)

    def test_组名以大写字母加空格开头(self):
        import re
        for g, _ in F.GROUPS:
            with self.subTest(group=g):
                self.assertRegex(g, r"^[A-Z] ")

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_深页是特性子集(self):
        names = {f for _, f, _, _ in _all()}
        self.assertTrue(set(F.DEEP) <= names, f"深页白名单有非特性项：{set(F.DEEP) - names}")

    def test_深页占比在两到五成(self):
        t = F.totals()
        self.assertGreaterEqual(t["deep"] / t["pages"], 0.20)
        self.assertLessEqual(t["deep"] / t["pages"], 0.50)

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])


class TestFigurePlan(unittest.TestCase):
    def test_没有一条零图(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每条特性二到四张图(self):
        for _, f, _, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 图，超过上限")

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

    def test_图标题与理由都不少于十四字(self):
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
                    self.assertIn("让读者看到", why, f"{f}: 没写清楚读者卡在哪 —— {why}")
                    self.assertIn("从而理解", why, f"{f}: 没写清楚理解障碍 —— {why}")

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreater(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类至少十种(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数逐节累加(self):
        deep = sum(1 for f in F.DEEP for _g, items in F.GROUPS for feat, _, _ in items if feat == f)
        std = len(_all()) - deep
        self.assertEqual(F.totals()["words"], deep * 6800 + std * 4500)

    def test_规模预算与总图数(self):
        t = F.totals()
        self.assertEqual(t["figs"], sum(len(figs) for _, _, _, figs in _all()))
        self.assertEqual(t["deep"], deep_count())


def deep_count():
    return sum(1 for _, f, _, _ in _all() if f in F.DEEP)


class TestTypesenseCoreCoverage(unittest.TestCase):
    """typesense 独有的能力必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "自适应基数树", "NODE4", "NODE16", "art_fuzzy_search", "编辑距离", "token_leaf",
        "posting_list", "compact_posting_list", "block_intersector", "or_iterator",
        "id_list", "Topster", "Tokenizer", "locale", "symbols_to_index", "token_separators",
        "field", "dirty_values", "seq_id", "run_search", "next_suggestion",
        "score_results", "get_match_score", "邻近度", "filter", "facet", "geopoint",
        "geo_array", "exclude_radius", "SynonymIndex", "override", "pinned_hits",
        "highlight", "REST", "BatchedIndexer", "req_res_t", "queued_writes", "skip_index",
        "RocksDB", "Store", "get_updates_since", "create_check_point", "Raft", "on_apply",
        "snapshot", "AuthManager", "api_key", "symlink", "preset", "Config",
        "metrics", "slow", "search_cutoff_ms",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 typesense 核心机制：{kw}")

    def test_核心关键词去重(self):
        self.assertEqual(len(self.CORE), len(set(self.CORE)))


class TestNoBleed(unittest.TestCase):
    """他库专有词不许出现在清单文本里。"""

    FORBIDDEN = [
        "RaBitQ", "Panorama", "Cagra", "IndexHNSW", "VisitedTable", "MinimaxHeap",
        "prune_headroom", "count_below", "neighbor_range", "num_panorama_levels",
        "Milvus", "Weaviate", "Qdrant", "pgvector", "LevelDB", "MVCC", "VACUUM",
        "WAL", "pd_lower", "pd_upper", "LSM-tree 的 SST 合并", "Faiss", "hnswlib",
    ]

    def test_没有他库专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是别的项目/机制的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里引用的 typesense 符号必须真实存在于源码。"""

    ROOT = r"D:\opensource-repos\search\typesense"

    SYMBOLS = [
        "art_node4", "art_node16", "art_node48", "art_node256", "art_leaf",
        "art_fuzzy_search", "art_search", "art_int64_search", "art_minimum",
        "longest_common_prefix", "add_child4", "add_child16", "check_prefix",
        "fuzzy_search_state", "NODE4", "NODE256", "token_leaf", "token_ordering",
        "FREQUENCY", "posting_list_t", "compact_posting_list_t", "block_intersector_t",
        "split_lists", "iterator_t", "skip_to", "upsert", "erase", "id_list_t",
        "compact_id_list_t", "advance_non_largest", "or_iterator_t", "take_id",
        "Topster", "getDistinctKeyAt", "is_greater", "Tokenizer", "get_stream_mode",
        "is_cyrillic", "japanese_localizer", "field", "is_auto", "is_geopoint",
        "coerce_geopoint", "DIRTY_VALUES", "scrub_reindex_doc", "seq_id", "Index",
        "run_search", "fuzzy_search_fields", "search_wildcard", "search_infix",
        "do_filtering", "do_facets", "compute_facet_stats", "get_bounded_typo_cost",
        "score_results", "get_match_score", "token_positions_t", "geopoint_index",
        "geo_array_index", "geo_sentinel_value", "exclude_radius", "geo_precision",
        "SynonymIndex", "synonym_reduction_internal", "override_t", "check_for_overrides",
        "parse_pinned_hits", "highlight_text", "CollectionManager", "do_search",
        "parse_sort_by_str", "upsert_symlink", "resolve_symlink", "get_preset", "Store",
        "UInt64AddOperator", "get_updates_since", "create_check_point", "reload",
        "BatchedIndexer", "enqueue", "req_res_t", "queued_writes", "skip_index",
        "get_req_prefix_key", "ReplicationState", "on_apply", "on_snapshot_save",
        "on_snapshot_load", "is_leader", "HttpServer", "defer_processing",
        "handle_authentication", "AuthManager", "auth_against_key",
        "authenticate_parse_params", "Config", "healthy_read_lag",
        "log_slow_requests_time_ms", "search_cutoff_ms", "post_multi_search",
        "post_import_documents", "post_snapshot", "post_vote", "adi_tree_t",
        "rank_aggregate", "art_document", "max_score", "NUM_COMPARATOR",
        "range_inclusive_search", "num_tree_t",
    ]

    def test_符号列表去重(self):
        self.assertEqual(len(self.SYMBOLS), len(set(self.SYMBOLS)))

    @unittest.skipUnless(os.path.isdir(ROOT), "typesense 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        cache = {"text": None}

        def corpus():
            if cache["text"] is None:
                parts = []
                for p in Path(self.ROOT).rglob("*"):
                    if p.suffix not in (".h", ".hpp", ".cpp"):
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
                self.assertIn(sym, body, f"符号 {sym} 在 typesense 源码里找不到")


if __name__ == "__main__":
    unittest.main()
