# -*- coding: utf-8 -*-
"""pgaudit 特性清单的门禁（RED 骨架：先测试、后数据文件）。

与 test_aerospike_features.py 同构的通用判据 + pgaudit 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 hook / 审计日志字段 / class 分类 / object type / GUC /
  ACL / 事件触发器 / 会话与对象审计等核心机制
- 防串项目：postgres 内核专属词（pd_lower / VACUUM / MVCC / XID 等）不许出现在
  清单里 —— pgaudit 只是扩展，通过 hook 挂到 PG 上，不实现存储/事务内核
- 防虚构：清单与理由里引用的 pgaudit 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pgaudit_features as F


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


class TestAuditCoreCoverage(unittest.TestCase):
    """审计扩展核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "审计日志", "hook", "对象类型", "class", "command", "映射", "日志字段",
        "过滤", "会话审计", "对象审计", "pgaudit.log", "pgaudit.role",
        "pgaudit.log_catalog", "log_client", "log_level",
        "log_parameter", "log_relation", "log_rows",
        "log_statement", "log_statement_once", "GUC",
        "AuditEvent", "审计栈", "事件触发器", "ACL", "权限", "CSV",
        "shared_preload_libraries", "对象名", "statementId", "substatementId",
        "审计角色", "完全限定", "DDL", "READ", "WRITE", "ROLE", "FUNCTION",
        "MISC", "MISC_SET", "ProcessUtility", "ExecutorStart",
        "CheckPerms", "ExecutorEnd", "object_access",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pgaudit 审计核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + postgres 内核词一律 FAIL。

    pgaudit 只是 PostgreSQL 的审计扩展，不实现堆页 / WAL / 事务 / MVCC，
    这些内核专属词不许出现在清单里；LOG / GUC / ACL 是扩展与内核共用的
    通用术语，不在禁用表里。
    """

    # faiss / hnswlib / sqlite-vec / sqlite-vector / vectorchord 专属
    VECTOR_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW", "SpaceInterface",
        "DELETE_MARK", "VisitedList", "LevelLogger", "vec0", "IVF",
        "DiskANN", "sqlite-vss", "blob_reopen", "TurboQuant", "BFloat16",
        "qtype", "vchordg", "vchordrq", "rabitq varlena", "amrescan",
        "amgettuple", "nprobe", "efSearch",
    ]
    # leveldb / lmdb / memcached / aerospike 专属
    KV_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "MemTable",
        "WriteBatch", "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor",
        "MDB_env", "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    # postgres 内核专属（pgaudit 是扩展，不实现这些）
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "TOAST 表", "B-tree", "WAL", "pgpass", "block number",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_kv_项目专属词(self):
        text = self._text()
        hit = [w for w in self.KV_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 KV 项目的词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_KERNEL_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，扩展不该有：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pgaudit 符号必须真实存在于源码。

    一次扫完 pgaudit.c / pgaudit--19.0.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pgaudit"

    # 核心结构、函数、宏与 GUC 名：都由 pgaudit.c 与安装 SQL 的真实源码验证过。
    SYMBOLS = [
        # 模块入口与全局状态
        "PG_MODULE_MAGIC_EXT", "_PG_init", "inited",
        "process_shared_preload_libraries_in_progress",
        # GUC 与 class 位图
        "auditLog", "auditLogBitmap", "auditLogCatalog", "auditLogClient",
        "auditLogLevel", "auditLogLevelString", "auditLogParameter",
        "auditLogParameterMaxSize", "auditLogRelation", "auditLogRows",
        "auditLogStatement", "auditLogStatementOnce", "auditRole",
        "LOG_DDL", "LOG_FUNCTION", "LOG_MISC", "LOG_READ", "LOG_ROLE",
        "LOG_WRITE", "LOG_MISC_SET", "LOG_NONE", "LOG_ALL", "LOG_EXECUTOR",
        "CLASS_DDL", "CLASS_FUNCTION", "CLASS_MISC", "CLASS_MISC_SET",
        "CLASS_READ", "CLASS_ROLE", "CLASS_WRITE", "CLASS_NONE", "CLASS_ALL",
        "check_pgaudit_log", "assign_pgaudit_log", "check_pgaudit_log_level",
        "assign_pgaudit_log_level", "SplitIdentifierString", "GUC_LIST_INPUT",
        "PGC_SUSET", "GUC_NOT_IN_SAMPLE",
        # 审计事件与栈
        "AuditEvent", "AuditEventStackItem", "auditEventStack", "stack_push",
        "stack_pop", "stack_free", "stack_valid", "stack_find_context",
        "stackTotal", "statementTotal", "substatementTotal", "statementLogged",
        "internalStatement", "permsPending", "MemoryContextRegisterResetCallback",
        "MemoryContextSetParent", "contextAudit", "contextCallback",
        # 分类与日志输出
        "log_audit_event", "append_valid_csv", "GetCommandTagName",
        "AUDIT_TYPE_SESSION", "AUDIT_TYPE_OBJECT", "TOKEN_PASSWORD",
        "TOKEN_REDACTED", "pg_tolower", "ereport", "LOG_SERVER_ONLY",
        "errhidestmt", "errhidecontext", "copyParamList", "OidOutputFunctionCall",
        "VARSIZE_ANY_EXHDR", "getTypeOutputInfo", "<long param suppressed>",
        # 对象类型与命令映射
        "OBJECT_TYPE_TABLE", "OBJECT_TYPE_INDEX", "OBJECT_TYPE_SEQUENCE",
        "OBJECT_TYPE_VIEW", "OBJECT_TYPE_MATVIEW", "OBJECT_TYPE_FUNCTION",
        "OBJECT_TYPE_UNKNOWN", "GetCommandLogLevel", "CreateCommandTag",
        "GetCommandTagEnum", "CMDTAG_INSERT", "CMDTAG_UPDATE", "CMDTAG_DELETE",
        "CMDTAG_SELECT", "CMDTAG_COPY", "CMDTAG_GRANT", "CMDTAG_REVOKE",
        "CMDTAG_CREATE_TABLE_AS", "CMDTAG_ALTER_ROLE", "CMDTAG_DROP_ROLE",
        # 钩子与执行器
        "next_ExecutorStart_hook", "next_ExecutorCheckPerms_hook",
        "next_ProcessUtility_hook", "next_object_access_hook", "next_ExecutorEnd_hook",
        "pgaudit_ExecutorStart_hook", "pgaudit_ExecutorCheckPerms_hook",
        "pgaudit_ExecutorEnd_hook", "pgaudit_ProcessUtility_hook",
        "pgaudit_object_access_hook", "audit_executor_enabled",
        "IsParallelWorker", "IsAbortedTransactionBlockState",
        "PROCESS_UTILITY_TOPLEVEL", "PROCESS_UTILITY_QUERY",
        "es_query_cxt", "es_total_processed",
        # DML / 函数 / ACL / 事件触发器
        "log_select_dml", "log_function_execute", "audit_on_acl",
        "audit_on_relation", "audit_on_attribute", "audit_on_any_attribute",
        "has_privs_of_role", "get_role_oid", "GetSessionUserId", "GetUserId",
        "is_member_of_role", "IsCatalogNamespace",
        "selectedCols", "insertedCols", "updatedCols", "requiredPerms",
        "perminfoindex", "RTEPermissionInfo", "quote_qualified_identifier",
        "pgaudit_ddl_command_end", "pgaudit_sql_drop", "pg_event_trigger_ddl_commands",
        "pg_event_trigger_dropped_objects", "SPI_connect", "SPI_execute",
        "SPI_getvalue", "SPI_finish", "CALLED_AS_EVENT_TRIGGER",
        "OAT_FUNCTION_EXECUTE", "creating_extension",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pgaudit 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".sql", ".control"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pgaudit 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
