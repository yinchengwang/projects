# -*- coding: utf-8 -*-
"""agents（含 swarm 并入）特性清单的门禁 —— Step 3 的 RED 骨架。

先只写 TestGranularity / TestFigurePlan，此时 agents_features.py 尚不存在，
运行应得到导入失败（RED）。补齐数据文件与其余门禁后再展开。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import agents_features as F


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


class TestCoreCoverage(unittest.TestCase):
    """agent / 工具 / 记忆 / 规划 / 循环 / 协作 + swarm 交接机制必须在。"""

    CORE = [
        "agent", "Agent", "工具", "function", "handoff", "交接",
        "记忆", "state", "状态", "规划", "plan", "循环", "loop", "run",
        "协作", "context_variables", "streaming", "stream", "Response",
        "instructions", "functions", "result", "Result", "turn", "TurnState",
        "message", "activity", "路由", "storage", "存储", "配置", "config",
        "swarm", "Agents SDK", "teams", "skill", "schema", "token", "trace",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 agents/swarm 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词 + 同域 openai_agents 的词一律 FAIL。

    这些词来自向量索引 / 单机 LSM / B+ 树 / 缓存 / 分布式 KV / PG 内核 /
    OpenAI Agents SDK 主包，agents+swarm 两仓都不实现这些机制。
    """

    VECTOR_ONLY = [
        "faiss", "hnswlib", "IndexHNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "SpaceInterface", "DELETE_MARK",
        "VisitedList", "LevelLogger", "nprobe", "efSearch", "prune_headroom",
        "count_below",
    ]
    SQLITE_VECTOR_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表", "TurboQuant", "BFloat16", "qtype",
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    KV_STORAGE_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "bloom",
        "MemTable", "WriteBatch", "skiplist", "COW", "mdb_page", "freelist",
        "MDB_cursor", "MDB_env", "mmap 零拷贝",
    ]
    CACHE_DIST_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "TOAST", "WAL", "B-tree", "pgpass",
    ]
    # 同域前序项目 openai-agents 的主包专属词：概念相关但代码不同套
    OPENAI_AGENTS_ONLY = [
        "Runner", "RunContextWrapper", "RunState", "AgentRunner",
        "set_default_agent_runner", "StopAtTools", "MCPConfig",
        "guardrail", "Runner.run", "tracing",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量项目专属词(self):
        hit = [w for w in self.VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_sqlite_向量专属词(self):
        hit = [w for w in self.SQLITE_VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 sqlite 向量项目的词，抄错了：{hit}")

    def test_没有单机_kv_专属词(self):
        hit = [w for w in self.KV_STORAGE_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是单机 KV 的词，抄错了：{hit}")

    def test_没有缓存与分布式_kv_专属词(self):
        hit = [w for w in self.CACHE_DIST_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是缓存/分布式 KV 的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        hit = [w for w in self.POSTGRES_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")

    def test_没有_openai_agents_主包专属词(self):
        hit = [w for w in self.OPENAI_AGENTS_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 openai-agents 主包的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单引用的符号必须真实存在；一次扫完 agents + swarm 两侧源码。

    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOTS = [
        r"D:\opensource-repos\ai-agent\agents",
        r"D:\opensource-repos\ai-agent\swarm",
    ]

    SYMBOLS = [
        # swarm core.py / types.py / util.py / repl.py
        "Swarm", "Agent", "Response", "Result", "__CTX_VARS_NAME__",
        "get_chat_completion", "handle_function_result", "handle_tool_calls",
        "run_and_stream", "context_variables", "parallel_tool_calls",
        "tool_choice", "instructions", "functions", "model_override", "max_turns",
        "execute_tools", "active_agent", "function_to_json", "merge_chunk",
        "merge_fields", "debug_print", "ChatCompletionMessageToolCall",
        "run_demo_loop", "process_and_print_streaming_response",
        "tool_call_id", "type_map", "defaultdict",
        # agents 示例：AgentApplication / TurnState / 路由 / 流式
        "AgentApplication", "TurnState", "TurnContext", "MemoryStorage",
        "CloudAdapter", "MsalConnectionManager", "Authorization",
        "send_activity", "conversation_update", "ActivityTypes", "add_route",
        "streaming_response", "queue_text_chunk", "queue_informative_update",
        "end_stream", "set_feedback_loop", "set_generated_by_ai_label",
        "set_sensitivity_label", "InvokeResponse", "continue_conversation",
        "Conversation", "load_configuration_from_env", "AgentAuthConfiguration",
        "OutboundHostValidator", "after_turn",
        # 状态 / 存储 / 阶段机
        "advance_issue_capture", "VersionedBlobStorage", "IfNotModified",
        "MatchConditions", "ReminderScheduler", "parse_reminder", "AgentState",
        "ReminderCommand", "TIME_PATTERN", "SELF_PATTERN", "componentDigests",
        "inputDigest", "outputDigest", "upstreamCommit", "validateState",
        "createState", "readState",
        # 自动化护栏
        "runMigrationSession", "ImplementationSession", "setWriteAccess",
        "permissionFor", "PermissionRequest", "planHash", "selfAudit",
        "assertOutcomeMatchesSampleChanges", "MigrationOutcome", "SyncError",
        # schema
        "connectionsMap", "authType", "outboundHostValidator",
    ]

    @unittest.skipUnless(all(os.path.isdir(root) for root in ROOTS),
                         "agents / swarm 源码不在本机")
    def test_符号能在两侧源码里找到(self):
        parts = []
        for root in self.ROOTS:
            for p in Path(root).rglob("*"):
                if p.suffix not in (".py", ".ts", ".js", ".json", ".md"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 agents/swarm 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
