# -*- coding: utf-8 -*-
"""browsergym 特性清单的门禁。

与 test_aerospike_features.py / test_pgvector_features.py 同构的通用判据 +
browsergym 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 环境/动作/观察/奖励/任务/评测循环 六大机制
- 防串词：前序十项目专属词（带语境），本项目与向量/DB 项目不同域，不额外加
- 防虚构：清单与理由里引用的 browsergym 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import browsergym_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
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


class TestBrowsergymCoreCoverage(unittest.TestCase):
    """browsergym 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "BrowserEnv", "reset", "step", "close", "Playwright", "gym",
        "动作", "观察", "奖励", "任务", "评测循环", "action", "观察", "obs",
        "HighLevelActionSet", "ACTION_SUBSETS", "execute_python_code",
        "bid", "iframe", "shadow", "CDP", "DOMSnapshot", "AXTree", "axtree",
        "Chat", "infeasible", "validate", "goal_object", "seed",
        "ExpArgs", "StepInfo", "obs_preprocessor", "callback", "Benchmark",
        "evaluator", "summary_info", "agent", "page_history", "set-of-marks",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 browsergym 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序十项目专属词（带语境，不误禁 browsergym 自己的通名）。

    browsergym 自己有「树」「层」「集合状态」「seed」「parsing」，这些是
    DOM/AXTree / Playwright 层级 / page_history / 随机种子 / 动作语法的通名，
    不属于任何前序项目，不在禁用表里。只对明确带项目语境的词 FAIL。
    """

    # 前序项目专属名（本身唯一，不需要语境）
    ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "sqlite-vector", "leveldb", "lmdb",
        "memcached", "vectorchord", "aerospike", "postgres", "pgvector",
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "SpaceInterface", "DELETE_MARK", "LevelLogger",
        "mdb_page", "MDB_cursor", "MDB_env", "vec0", "xBestIndex", "sqlite-vss",
        "TurboQuant", "BFloat16", "qtype", "MANIFEST", "VersionEdit",
        "WriteBatch", "MemTable", "skiplist", "as_partition", "as_record",
        "as_index", "XDR", "sprig", "SWB", "defrag", "pd_lower", "pd_upper",
        "HeapTuple", "pg_class", "XID", "VACUUM", "TOAST", "pgpass",
        "slab class", "LRU crawler", "item_alloc", "item_crawler",
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    # 通名必须带语境才禁：DiskANN(sqlite)、freelist(lmdb)、MVCC(PG)、
    # SIMD 全扫描(sqlite-vector)、LSM/compaction/SSTable/bloom(leveldb)、
    # COW/mmap(lmdb)、CAS token(memcached)、HNSW/IVF(向量项目)
    CONTEXT_ONLY = [
        "sqlite-vec 的 DiskANN", "sqlite 的 DiskANN",
        "lmdb 的 freelist", "freelist(lmdb", "freelist（lmdb",
        "PG 的 MVCC", "postgres 的 MVCC", "MVCC(PG", "MVCC（PG",
        "sqlite-vector 的 SIMD 全扫描", "SIMD 全扫描(sqlite-vector",
        "leveldb 的 LSM", "LSM 树", "leveldb 的 SSTable",
        "leveldb 的 compaction", "leveldb 的 bloom",
        "lmdb 的 COW", "lmdb 的 mmap", "B+ 树",
        "memcached 的 CAS token", "CAS token(memcached",
        "faiss 的 HNSW", "hnswlib 的 HNSW", "sqlite-vec 的 HNSW",
        "faiss 的 IVF", "sqlite-vec 的 IVF", "nprobe", "efSearch",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目专属词(self):
        text = self._text()
        hit = [w for w in self.ONLY if w in text]
        self.assertEqual(hit, [], f"这些是前序项目的专属词，抄错了：{hit}")

    def test_没有带语境才禁的通名(self):
        text = self._text()
        hit = [w for w in self.CONTEXT_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是带前序项目语境的通名，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 browsergym 符号必须真实存在于源码。

    一次扫完所有 .py/.js，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-agent\browsergym"

    # 核心类、函数与常量：都由 core / experiments / benchmark 的真实源码验证过。
    SYMBOLS = [
        # 环境与注册
        "BrowserEnv", "AbstractBrowserTask", "OpenEndedTask", "register_task",
        "frozen_partial", "gym", "reset", "step", "post_step", "pre_step",
        "close", "teardown", "setup", "validate", "cheat",
        "override_property", "_wait_dom_loaded", "_wait_for_user_message",
        "_try_to_extract_legacy_goal", "page_history", "_activate_page_from_js",
        "_active_page_check", "_get_global_playwright",
        "BROWSERGYM_ID_ATTRIBUTE", "EXTRACT_OBS_MAX_TRIES",
        "BROWSERGYM_VISIBILITY_ATTRIBUTE", "BROWSERGYM_SETOFMARKS_ATTRIBUTE",
        # 动作空间
        "HighLevelActionSet", "HighLevelAction", "AbstractActionSet",
        "PythonActionSet", "ACTION_SUBSETS", "action_docstring_parser",
        "highlevel_action_parser", "_build_highlevel_action_parser",
        "NamedArgument", "to_python_code", "execute_python_code", "noop",
        "fill", "click", "hover", "press", "scroll", "new_tab", "tab_close",
        "tab_focus", "report_infeasible", "send_msg_to_user",
        "get_elem_by_bid", "map_coordinates", "demo_mode", "retry_with_force",
        # 观察与标注
        "_pre_extract", "_post_extract", "extract_screenshot",
        "extract_dom_snapshot", "extract_dom_extra_properties",
        "extract_all_frame_axtrees", "extract_merged_axtree",
        "extract_focused_element_bid", "extract_data_items_from_aria",
        "pop_bids_from_attribute", "MarkingError",
        "browsergym_page_activated", "browsergym_elem_counter",
        "IFrameIdGenerator", "flatten_dom_to_str", "flatten_axtree_to_str",
        "prune_html", "Unicode", "AnyBox", "AnyDict", "Float", "Anything",
        # 聊天与任务
        "Chat", "USER_MESSAGE_RECEIVED", "goal_object", "infeasible",
        "ui_login", "geolocation", "start_url", "evaluator_router",
        "Evaluator", "EvaluatorComb", "StringEvaluator", "URLEvaluator",
        "HTMLContentEvaluator", "WOB_TASK_READY", "seedrandom",
        # 实验循环与结果
        "ExpArgs", "EnvArgs", "StepInfo", "StepTimestamps", "ExpResult",
        "AbstractAgentArgs", "Agent", "obs_preprocessor",
        "default_obs_preprocessor", "from_reset", "from_step", "from_action",
        "is_done", "make_stats", "save_step_info", "save_summary_info",
        "_aggregate_episode_stats", "_get_env_name", "get_exp_result",
        "yield_all_exp_results", "SEED_MAX", "tape", "summary_info",
        # 回调与基准
        "AbstractCallback", "CallbackList", "EpisodeAbortedError",
        "BudgetLimitCallback", "on_exp_start", "on_step_start",
        "on_action_selected", "on_step_end", "on_exp_end",
        "Benchmark", "HighLevelActionSetArgs", "subset_from_split",
        "subset_from_regexp", "subset_from_task_ratio", "dependency_graph_over_tasks",
        "build_env_args_dependency_graphs", "browsergym_split", "depends_on",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "browsergym 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".py", ".js"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 browsergym 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
