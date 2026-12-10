# -*- coding: utf-8 -*-
"""agentlite 特性清单的门禁。

通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面、
平均图数、骨架种数、字数按页型累加。
项目专属判据在 Step 6 补齐：CORE 覆盖、前序 10 项目防串词、真实符号扫描。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import agentlite_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；低于 20 是把机制合并过头，高于 32 是按函数切。"""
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


class TestAgentLiteCoreCoverage(unittest.TestCase):
    """极简 Agent 框架核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "agent", "action", "chain", "planner", "memory", "task",
        "parse_action", "reasoning_type", "Think", "Plan", "Finish",
        "observation", "prompt", "TaskPackage", "AgentAct", "BaseAction",
        "ManagerAgent", "BasePromptGen", "DictAgentSTMemory", "LLMConfig",
        "get_llm_backend", "short_term_memory", "completion", "answer",
        "max_exec_steps", "action_prompt", "PROMPT_TOKENS", "create_TP",
        "AGENT_CALL_ARG_KEY", "add_example",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 agentlite 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目 + 同域 agents/swarm 的专属词一律 FAIL。

    agentlite 自己的 agent / action / chain / memory / task 不是串词，不在禁用表里。
    带语境的通名（DiskANN / RaBitQ / freelist / MVCC）只在对应项目语境里禁；
    这里按设计文档原文列出，agentlite 清单不使用这些词。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "pickle", "DELETE_MARK",
        "VisitedList", "LevelLogger",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "leveldb",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor",
        "MDB_env", "lmdb",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "memcached",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
        "vectorchord",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
        "aerospike",
    ]
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC",
    ]
    # 同域项目：agentlite 与 agents / swarm 同属 ai-agent 仓，必须防串。
    # agentlite 实现的是 action chain + 短期记忆，不是 handoff / 上下文变量。
    SWARM_ONLY = [
        "context_variables", "__CTX_VARS_NAME__", "handoff",
        "active_agent", "run_and_stream", "Swarm",
    ]
    AGENTS_ONLY = [
        "ActivityHandler", "CopilotStudio", "AgentErrorCodes",
        "m365agents", "teams-toolkit",
    ]

    ALL_GROUPS = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_ONLY, SWARM_ONLY, AGENTS_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序与同域项目专属词(self):
        text = self._text()
        for group in self.ALL_GROUPS:
            hit = [w for w in group if w in text]
            self.assertEqual(hit, [], f"这些是别的项目专属词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 agentlite 符号必须真实存在于源码。

    一次扫完所有 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-agent\agentlite"

    # 全部由 agentlite/ 的真实源码验证过；拼写照抄源码（含 ACION/MEMEBER 原样）。
    SYMBOLS = [
        # agent 身份与主循环
        "ABCAgent", "name_checking", "join_time", "BaseAgent", "max_exec_steps",
        "task_pool", "assign", "execute", "respond", "llm_layer", "__call__",
        # 动作与解析
        "BaseAction", "action_name", "action_desc", "params_doc", "__get_kwargs__",
        "ThinkAction", "FinishAction", "PlanAction", "ThinkAct", "FinishAct",
        "PlanAct", "INNER_ACTIONS", "INNER_ACT_KEY", "DEF_INNER_ACT_OBS",
        "REASONING_TYPES", "parse_action", "act_match", "PARSE_FLAG",
        "AGENT_CALL_ARG_KEY", "ACION_NOT_FOUND_MESS", "NO_TEAM_MEMEBER_MESS",
        "act_found_flag", "forward", "__next_act__", "__action_parser__",
        "__add_inner_actions__", "__st_memorize__",
        # 记忆与数据模型
        "AgentSTMemory", "DictAgentSTMemory", "MEMORY_TASK_KEY",
        "MEMORY_ACT_OBS_KEY", "get_action_chain", "add_act_obs", "add_new_task",
        "AgentAct", "ActObsChainType", "TaskPackage", "task_id", "completion",
        # prompt 与协议
        "PromptGen", "BasePromptGen", "ManagerPromptGen", "PROMPT_TOKENS",
        "DEFAULT_PROMPT", "action_prompt", "action_format", "action_chain_format",
        "task_chain_format", "format_act_params_example", "format_agent_call_example",
        "add_example", "prompt_gen",
        # 多智能体
        "ManagerAgent", "agent_match", "add_member", "create_TP", "team",
        "TeamAgents", "labor_agents_doc",
        # LLM 与日志
        "LLMConfig", "BaseLLM", "OpenAIChatLLM", "LangchainLLM",
        "LangchainChatModel", "get_llm_backend", "OPENAI_CHAT_MODELS",
        "OPENAI_LLM_MODELS", "BaseAgentLogger", "AgentLogger", "UILogger",
        "DefaultLogger", "str_color_remove", "OBS_OFFSET", "PROMPT_DEBUG_FLAG",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "agentlite 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            from pathlib import Path
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".py":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "真实符号不足 30 个")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 agentlite 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
