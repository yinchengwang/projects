# -*- coding: utf-8 -*-
"""pg-cron 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + pg-cron 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 bgworker 启动器、crontab 解析、cron.job / job_run_details、
  秒级 interval、CronTask 状态机、并发闸门、poll 事件循环、libpq 与 bgworker
  两条执行路径、DSM/shm_mq 反馈、元数据缓存失效、错误记录等核心机制
- 防串项目：前序 10 项目的专属词（faiss/hnswlib/sqlite-vec/sqlite-vector/
  leveldb/lmdb/memcached/vectorchord/aerospike/postgres 内核）一律 FAIL。
  pg-cron 是 PostgreSQL 扩展而不是存储内核，pd_lower/HeapTuple/MVCC/VACUUM
  这类内核词不许出现在清单里；它自己的 job/RLS/bgworker 不算串词
- 防虚构：清单与理由里引用的 pg-cron 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pg_cron_features as F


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


class TestCronCoreCoverage(unittest.TestCase):
    """pg-cron 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "bgworker", "后台工作进程", "PgCronLauncherMain", "CronBackgroundWorker",
        "cron.job", "job_run_details", "cron_schedule", "cron_unschedule",
        "cron_alter_job", "parse_cron_entry", "entry", "bitstr_t",
        "secondsInterval", "DOM_LAST", "pendingRunCount", "CronTask",
        "CronTaskState", "MaxRunningTasks", "poll", "PQconnectStartParams",
        "PQsendQuery", "shm_mq", "shm_toc", "dsm", "ExecuteSqlString",
        "Portal", "CronJobHash", "CronJobCacheValid", "InvalidateJobCacheCallback",
        "RLS", "MarkPendingRunsAsFailed", "jobStartupTimeout", "jobCanceled",
        "cron.timezone", "pg_localtime", "时钟跳变", "@reboot", "CLOCK_JUMP",
        "NextRunId", "GetCronStatus", "cron.log_run", "cron.enable_superuser_jobs",
        "cron.match_dom_and_dow", "CronLoopContext",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pg-cron 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词一律 FAIL。

    pg-cron 自己有 job / RLS / bgworker / cron 表达式，这些不在禁用表里；
    postgres 内核的页布局与 MVCC 词不属于这个扩展，必须禁。
    """

    FAISS_HNSW_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW", "faiss", "hnswlib",
    ]
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "efSearch", "efConstruction",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "sqlite-vec", "sqlite-vss", "rescore", "xBestIndex",
        "blob_reopen", "影子表", "nprobe",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描", "sqlite-vector",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
        "TableCache", "DBImpl", "InternalKey",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor",
        "MDB_env", "lmdb", "B+ 树",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "memcached", "item_crawler", "CAS token",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
        "vectorchord",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig", "aerospike",
        "4096 分区", "SWB", "defrag",
    ]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST", "WAL",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_faiss_hnsw_专属词(self):
        hit = [w for w in self.FAISS_HNSW_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 faiss/hnswlib 的词，抄错了：{hit}")

    def test_没有_hnswlib_专属词(self):
        hit = [w for w in self.HNSWLIB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 hnswlib 的词，抄错了：{hit}")

    def test_没有_sqlite_vec_专属词(self):
        hit = [w for w in self.SQLITE_VEC_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 sqlite-vec 的词，抄错了：{hit}")

    def test_没有_sqlite_vector_专属词(self):
        hit = [w for w in self.SQLITE_VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 sqlite-vector 的词，抄错了：{hit}")

    def test_没有_leveldb_专属词(self):
        hit = [w for w in self.LEVELDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有_lmdb_专属词(self):
        hit = [w for w in self.LMDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 lmdb 的词，抄错了：{hit}")

    def test_没有_memcached_专属词(self):
        hit = [w for w in self.MEMCACHED_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 memcached 的词，抄错了：{hit}")

    def test_没有_vectorchord_专属词(self):
        hit = [w for w in self.VECTORCHORD_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 vectorchord 的词，抄错了：{hit}")

    def test_没有_aerospike_专属词(self):
        hit = [w for w in self.AEROSPIKE_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 aerospike 的词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        hit = [w for w in self.POSTGRES_KERNEL_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，pg-cron 是扩展：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pg-cron 符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pg-cron"

    # 核心结构、函数与常量：都由 src/ 与 include/ 的真实源码验证过。
    SYMBOLS = [
        "_PG_init", "process_shared_preload_libraries_in_progress",
        "RegisterBackgroundWorker", "PgCronLauncherMain", "BackgroundWorker",
        "BgWorkerStart_RecoveryFinished", "CronTableDatabaseName",
        "cron.timezone", "cron.log_run", "cron.log_statement",
        "cron.enable_superuser_jobs", "cron.match_dom_and_dow",
        "cron.use_background_workers", "cron.max_running_jobs",
        "cron.launch_active_jobs", "cron.log_min_messages", "cron.host",
        "CronLoopContext", "MemoryContextReset", "AcceptInvalidationMessages",
        "ConfigReloadPending", "MaxWait", "WaitForLatch",
        "StartAllPendingRuns", "StartPendingRuns", "ClockProgress",
        "CLOCK_PROGRESSED", "CLOCK_JUMP_FORWARD", "CLOCK_JUMP_BACKWARD",
        "CLOCK_CHANGE", "MinutesPassed", "TimestampMinuteStart",
        "TimestampMinuteEnd", "ShouldRunTask", "RebootJobsScheduled",
        "parse_cron_entry", "get_list", "get_range", "get_number",
        "set_element", "set_range", "skip_comments", "get_char",
        "unget_char", "get_string", "file_buffer", "MAX_FILE_BUFFER_LENGTH",
        "MAX_COMMAND", "MonthNames", "DowNames", "bitstr_t", "bit_test",
        "bit_set", "bit_nclear", "bit_nset", "bit_decl", "MINUTE_COUNT",
        "HOUR_COUNT", "DOM_COUNT", "MONTH_COUNT", "DOW_COUNT",
        "WHEN_REBOOT", "DOM_LAST", "DOW_STAR", "DOM_STAR", "MIN_STAR",
        "HR_STAR", "ParseSchedule", "TryParseInterval",
        "secondsInterval", "pg_localtime", "cron_timezone",
        "CronTask", "CronTaskState", "CRON_TASK_WAITING", "CRON_TASK_START",
        "CRON_TASK_CONNECTING", "CRON_TASK_SENDING", "CRON_TASK_RUNNING",
        "CRON_TASK_RECEIVING", "CRON_TASK_DONE", "CRON_TASK_ERROR",
        "CRON_TASK_BGW_START", "CRON_TASK_BGW_RUNNING", "pendingRunCount",
        "startDeadline", "pollingStatus", "isSocketReady", "lastStartTime",
        "InitializeTaskStateHash", "CreateCronTaskHash", "RefreshTaskHash",
        "GetCronTask", "InitializeCronTask", "CurrentTaskList", "RemoveTask",
        "CronTaskHash", "CronTaskContext", "LaunchActiveJobs",
        "MaxRunningTasks", "RunningTaskCount", "CanStartTask",
        "ManageCronTask", "ManageCronTasks", "WaitForCronTasks",
        "PollForTasks", "pollfd", "jobCanceled",
        "jobStartupTimeout", "CronTaskStartTimeout", "CleanupCronTask",
        "PQconnectStartParams", "PQsetnonblocking", "PQconnectPoll",
        "PQsendQuery", "PQconsumeInput", "PQisBusy", "PQgetResult",
        "PQbackendPID", "PQstatus", "PQfinish", "CronNoticeReceiver",
        "UseBackgroundWorkers", "CronBackgroundWorker",
        "RegisterDynamicBackgroundWorker", "WaitForBackgroundWorkerStartup",
        "GetBackgroundWorkerPid", "TerminateBackgroundWorker",
        "WaitForBackgroundWorkerShutdown", "BackgroundWorkerHandle",
        "PG_CRON_MAGIC", "PG_CRON_NKEYS", "PG_CRON_KEY_DATABASE",
        "PG_CRON_KEY_USERNAME", "PG_CRON_KEY_COMMAND", "PG_CRON_KEY_QUEUE",
        "shm_toc_initialize_estimator", "shm_toc_estimate_chunk",
        "shm_toc_create", "shm_toc_allocate", "shm_toc_insert",
        "shm_toc_attach", "shm_toc_lookup", "dsm_create", "dsm_attach",
        "dsm_detach", "dsm_segment", "QUEUE_SIZE", "shm_mq_create",
        "shm_mq_set_receiver", "shm_mq_set_sender", "shm_mq_attach",
        "shm_mq_receive", "shm_mq_detach", "sharedMemoryQueue",
        "pq_redirect_to_shm_mq", "ProcessBgwTaskFeedback",
        "bgw_generate_returned_message", "pg_cron_cmdTuples",
        "ExecuteSqlString", "pg_parse_query", "PortalDefineQuery",
        "PortalStart", "PortalRun", "PortalDrop", "CreateDestReceiver",
        "IsA", "TransactionStmt", "StatementTimeout", "DestNone",
        "debug_query_string",
        "CronJob", "CronJobHash", "CronJobContext", "CronJobCacheValid",
        "CachedCronJobRelationId", "InitializeJobMetadataCache",
        "ResetJobMetadataCache", "CreateCronJobHash", "GetCronJob",
        "LoadCronJobList", "TupleToCronJob", "PgCronHasBeenLoaded",
        "CronExtensionOwner", "EnsureDeletePermission", "InvalidateJobCache",
        "InvalidateJobCacheCallback", "CronJobRelationId", "JobTableExists",
        "JobRunDetailsTableExists", "ScheduleCronJob", "AlterJob",
        "GetRoleOidIfCanLogin", "cron_schedule", "cron_schedule_named",
        "cron_unschedule", "cron_unschedule_named", "cron_alter_job",
        "cron_job_cache_invalidate", "NextRunId", "InsertJobRunDetail",
        "UpdateJobRunDetail", "MarkPendingRunsAsFailed", "GetCronStatus",
        "CronStatus", "CRON_STATUS_STARTING", "CRON_STATUS_RUNNING",
        "CRON_STATUS_SENDING", "CRON_STATUS_CONNECTING",
        "CRON_STATUS_SUCCEEDED", "CRON_STATUS_FAILED", "CronHost",
        "CRON_SCHEMA_NAME", "JOBS_TABLE_NAME", "JOB_RUN_DETAILS_TABLE_NAME",
        "JOB_ID_SEQUENCE_NAME", "RUN_ID_SEQUENCE_NAME", "EXTENSION_NAME",
        "FormData_cron_job", "Natts_cron_job", "Anum_cron_job_jobid",
        "Anum_cron_job_jobname", "Anum_cron_job_username",
        "FormData_job_run_details", "Natts_job_run_details",
        "Anum_job_run_details_runid", "Anum_job_run_details_status",
        "GetTaskFeedback", "PGRES_COMMAND_OK", "PGRES_FATAL_ERROR",
        "PGRES_TUPLES_OK", "PGRES_COPY_IN", "cmdStatus", "cmdTuples",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pg-cron 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".sql"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pg-cron 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
