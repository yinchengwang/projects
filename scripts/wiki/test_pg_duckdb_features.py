# -*- coding: utf-8 -*-
"""pg_duckdb 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + pg_duckdb 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖嵌入执行 / 查询下推 / 类型映射 / 扫描 / 事务边界 /
  扩展注册 / 元数据缓存 / 主线程调度 / COPY / GUC / 脱敏等核心机制
- 防串项目：前序 10 项目专属词 + postgres 内核专属词 + hyrise 列存词一律 FAIL；
  pg_duckdb 是 Postgres 扩展，本身使用 pg 内核 API，所以只禁「内核自己实现」的
  专属词（pd_lower/pd_upper/HeapTuple/XID/VACUUM/MVCC），不误禁通用术语
- 防虚构：清单与理由里引用的 pg_duckdb 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pg_duckdb_features as F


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


class TestEmbeddedCoreCoverage(unittest.TestCase):
    """嵌入执行核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "下推", "CustomScan", "DuckDB", "Postgres", "逻辑类型", "扫描",
        "事务", "注册", "元数据缓存", "duckdb_only_functions", "主线程",
        "谓词", "TOAST", "DDL", "COPY", "物化视图", "扩展", "GUC",
        "脱敏", "后台", "并行", "命令号", "流式", "角色", "令牌",
        "范围表", "行级安全", "数值", "符号", "临时表",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pg_duckdb 嵌入执行核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序项目专属词、postgres 内核词、hyrise 列存词一律 FAIL。

    语境分寸：pg_duckdb 是 Postgres 扩展，本来就用 Postgres API，
    但 pd_lower/pd_upper/HeapTuple/XID/VACUUM/MVCC 是内核自己实现的存储词，
    扩展不实现，所以禁；通用词（数据块、数值、范围表等）不禁，避免误伤。
    """

    # faiss / hnswlib（向量索引库专属）
    FAISS_HNSWLIB_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW", "SpaceInterface", "pickle",
        "DELETE_MARK", "VisitedList", "LevelLogger",
    ]
    # sqlite-vec / sqlite-vector / vectorchord（SQLite 与 pg 向量扩展专属）
    # 带语境的通名（DiskANN / RaBitQ / SIMD 全扫描 / freelist）按设计文档要求带语境禁。
    SQLITE_VECTOR_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表", "TurboQuant", "BFloat16", "qtype",
        "SIMD 全扫描", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple",
    ]
    # leveldb / lmdb / memcached（单机 KV 专属）
    KV_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "COW", "mdb_page",
        "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env",
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    # aerospike（分布式 KV 专属）
    AEROSPIKE_ONLY = ["as_partition", "as_record", "XDR", "sprig", "fabric"]
    # postgres 内核专属：这些是存储与可见性内核词，pg_duckdb 不自己实现
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM", "MVCC",
    ]
    # hyrise 列存专属（本任务不涉及，附加防串）
    HYRISE_ONLY = [
        "Hyrise", "ValueSegment", "DictionarySegment", "ReferenceSegment",
        "CompressedSegment",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量索引库专属词(self):
        text = self._text()
        hit = [w for w in self.FAISS_HNSWLIB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 faiss/hnswlib 的词，抄错了：{hit}")

    def test_没有_sqlite_向量扩展专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite 向量/vectorchord 的词，抄错了：{hit}")

    def test_没有单机_kv_专属词(self):
        text = self._text()
        hit = [w for w in self.KV_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb/lmdb/memcached 的词，抄错了：{hit}")

    def test_没有_aerospike_专属词(self):
        text = self._text()
        hit = [w for w in self.AEROSPIKE_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 aerospike 的词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_KERNEL_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，扩展不实现：{hit}")

    def test_没有_hyrise_列存专属词(self):
        text = self._text()
        hit = [w for w in self.HYRISE_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 hyrise 列存的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pg_duckdb 符号必须真实存在于源码。

    一次扫完所有 .c/.h/.cc/.cpp/.hpp/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pg_duckdb"

    # 核心入口、钩子、计划、执行、扫描、类型、DDL、事务、配置：都由实际读过的源码验证。
    SYMBOLS = [
        # 加载与钩子
        "_PG_init", "DuckdbInitHooks", "DuckdbInitNode", "DuckdbInitUtilityHook",
        "RegisterDuckdbXactCallback", "InitBackgroundWorkersShmem",
        "InitGUC", "InitGUCHooks", "prev_planner_hook", "DuckdbPlannerHook",
        "DuckdbExecutorStartHook", "DuckdbEmitLogHook", "DuckdbPostParseAnalyzeHook",
        # DuckDB 实例与注册
        "DuckDBManager", "InitializeDatabase", "RefreshConnectionState",
        "PostgresStorageExtension", "UnsupportedTypeOptimizer",
        "DuckDBQueryOrThrow", "IsExtensionRegistered", "BuildDuckdbOnlyFunctions",
        "IsDuckdbOnlyFunction", "IsDuckdbTable", "IsMotherDuckTable",
        "InvalidateCaches", "RequireDuckdbExecution",
        "GetSysCacheHashValue1", "CacheRegisterSyscacheCallback",
        # 下推决策与规划
        "ShouldTryToUseDuckdbExecution", "NeedsDuckdbExecution",
        "ContainsDuckdbItems", "ContainsCatalogTable", "ContainsPostgresTable",
        "ContainsFromClause", "IsAllowedStatement", "IsAllowedPostgresInsert",
        "TriggerActivity", "MarkStatementNotTopLevel", "DuckdbPlanNode",
        "DuckdbPrepare", "CreatePlan", "ReconstructTargetListForInsert",
        "SetCustomScanVarno", "DuckdbRangeTableEntry", "duckdb_scan_scan_methods",
        "custom_scan_tlist", "IsMissingCatalogTableFunctionError",
        # 执行与资源释放
        "DuckdbScanState", "ReleaseDuckdbResources", "ExecuteQuery", "FetchChunk",
        "CancelInterruptsHoldoffGuard", "InterruptIfOpen", "QueryInterruptPending",
        # 主线程调度器
        "MainThreadDispatcher", "ProcessPending", "Dispatch", "FailQueuedWork",
        "StopAccepting", "AddCleanup", "MarkQueryFailed", "QueryIsAborting",
        "PostgresFunctionGuard", "PostgresMemberGuard", "GlobalProcessLock",
        # Postgres 表扫描
        "PostgresScanTableFunction", "PostgresScanGlobalState", "ConstructTableScanQuery",
        "ExtractQueryFilters", "ExpressionToString", "PostgresScanPushdownExpression",
        "PostgresTableReader", "InitRunWithParallelScan", "ParallelWorkerNumber",
        "CanTableScanRunInParallel", "CleanupFailedUnsafe", "GetNextMinimalWorkerTuple",
        # 类型与转换
        "ConvertPostgresToDuckColumnType", "GetPostgresDuckDBType",
        "GetPostgresDuckDBTypemod", "ConvertDuckToPostgresValue",
        "ConvertPostgresParameterToDuckValue", "ConvertNumeric", "NumericAsDouble",
        "ValidTimestampOrTimestampTz", "ToastFetchDatum", "PglzDecompressDatum",
        # DDL 与事务
        "DuckdbHandleDDLPre", "DuckdbHandleDDLPost", "ClaimCurrentCommandId",
        "MixedWritesAllowed", "DidDisallowedMixedWrites", "RegisterDuckdbTempTable",
        "TruncateOnCommitDeleteRowsTables", "DuckdbXactCallback",
        # 外部数据与配置
        "MatchesURIScheme", "CheckQueryPermissions", "CheckRewritten",
        "InstallExtensionQuery", "LoadExtensionQuery", "ReadDuckdbExtensions",
        "DisabledFileSystems", "FindMotherDuckToken", "Redact",
        "RedactSecretsInLogMessage", "GucCheckDuckDBNotInitdHook", "DuckAssignTimezone",
        "BgwMainLoop", "SyncMotherDuckCatalogsWithPg",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pg_duckdb 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".cc", ".cpp", ".hpp", ".sql"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pg_duckdb 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
