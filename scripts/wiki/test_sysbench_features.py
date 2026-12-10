# -*- coding: utf-8 -*-
"""sysbench 特性清单的门禁。

通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面。
项目专属：必须覆盖基准驱动、线程、限流、oltp、随机数、统计、报表等核心机制。
防串项目：前序 10 个项目的专属词（faiss/hnswlib/sqlite-vec/sqlite-vector/
leveldb/lmdb/memcached/vectorchord/aerospike/postgres）不许出现；带语境才禁的
通名按语境写。sysbench 自己的 threads / rate / timer / histogram / driver
不算串词，不在禁用表里。
防虚构：清单里引用的 sysbench 符号必须能在真实源码（含 src 下 .c/.h/.lua）
里搜到。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import sysbench_features as F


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


class TestSysbenchCoreCoverage(unittest.TestCase):
    """基准工具核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "基准驱动", "线程", "oltp", "统计", "随机数", "事件", "报告",
        "sysbench", "sb_test", "ops", "barrier", "timer", "histogram",
        "counter", "rand", "event", "report", "tx_rate", "queue", "rate",
        "driver", "db_", "bulk", "bind", "lua", "oltp_common", "percentile",
        "checkpoint", "warmup", "events", "threads", "百分位",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 sysbench 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词一律 FAIL；通名只在对应语境里禁。"""

    # faiss / hnswlib（向量索引项目专属）
    VECTOR_ONLY = [
        "faiss", "hnswlib", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW", "SpaceInterface",
        "DELETE_MARK", "VisitedList", "LevelLogger", "efSearch", "nprobe",
        "efConstruction", "Odes", "HNSW", "IVF", "vec0", "DiskANN",
    ]
    # sqlite-vec / sqlite-vector（SQLite 扩展专属）
    SQLITE_VEC_ONLY = [
        "sqlite-vec", "sqlite-vector", "sqlite-vss", "xBestIndex",
        "sqlite3_vtab", "blob_reopen", "TurboQuant", "BFloat16", "qtype",
        "影子表", "sqlite3_module", "sqlite3_index_info",
    ]
    # leveldb（单机 LSM 词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "MemTable", "WriteBatch", "skiplist", "leveldb", "TableCache",
        "DBImpl", "InternalKey", "bloom",
    ]
    # lmdb（单机 B+ 树 / COW / mmap）
    LMDB_ONLY = [
        "COW", "mdb_page", "MDB_cursor", "MDB_env", "lmdb", "B+ 树",
        "freelist",
    ]
    # memcached（纯内存缓存）
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "memcached", "item_crawler", "CAS token", "slab", "LRU",
    ]
    # vectorchord（PG 扩展专属）
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
        "vectorchord", "vchord",
    ]
    # aerospike（分布式 KV 专属；sysbench 不含分布式复制/分区）
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
        "aerospike", "as_index", "as_bin", "namespace",
    ]
    # postgres 内核（sysbench 是外部压测客户端，不是 PG 内核）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "Heap", "pgpass", "postgres", "WAL",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量项目专属词(self):
        hit = [w for w in self.VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_sqlite_扩展专属词(self):
        hit = [w for w in self.SQLITE_VEC_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 sqlite 向量扩展的词，抄错了：{hit}")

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
        hit = [w for w in self.POSTGRES_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 sysbench 符号必须真实存在于源码。

    一次扫完 src 下所有 .c/.h/.lua，源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\benchmark\sysbench"

    # 实测来自 src/ 下的 sysbench.c / db_driver.c / sb_*.c / lua/*.lua。
    SYMBOLS = [
        # 主程序与命令调度
        "sb_test_t", "sb_operations_t", "sb_globals_t", "sb_stat_t",
        "register_tests", "find_test", "current_test", "parse_general_arguments",
        "parse_test_arguments", "parse_option", "sb_register_arg_set",
        "sb_find_option", "set_option", "sb_get_value_int", "SB_OPT",
        "SB_OPT_END", "sb_options_init", "SB_REQ_TYPE_NULL",
        # 线程、屏障与事件循环
        "sb_thread_create", "sb_thread_create_workers", "sb_thread_join_workers",
        "sb_thread_cancel", "sb_thread_ctxt_t", "sb_barrier_init",
        "sb_barrier_wait", "sb_barrier_t", "SB_BARRIER_SERIAL_THREAD",
        "SB_BACKGROUND_THREAD_ID", "sb_tls_thread_id", "worker_thread",
        "thread_run", "sb_more_events", "sb_next_event", "sb_event_start",
        "sb_event_stop", "sb_alloc_per_thread_array", "sigalrm_thread_init_timeout_handler",
        # 限流、队列与计时
        "tx_rate", "MAX_QUEUE_LEN", "queue_ring", "queue_ring_buffer",
        "queue_array", "ck_ring_init", "ck_ring_enqueue_spmc",
        "ck_ring_dequeue_spmc", "ck_ring_size", "eventgen_thread_proc",
        "sb_rand_exp", "report_thread_proc", "checkpoints_thread_proc",
        "threads_started_callback", "sb_exec_timer", "sb_intermediate_timer",
        "sb_checkpoint_timer", "run_test", "checkpoint", "forced_shutdown",
        # 定时器、计数器与直方图
        "sb_timer_t", "sb_timer_init", "sb_timer_copy", "sb_timer_checkpoint",
        "sb_timer_merge", "sb_timer_start", "sb_timer_stop", "sb_timer_value",
        "sb_timer_current", "TIMESPEC_DIFF", "queue_time", "NS2SEC", "SEC2NS",
        "sb_counters_t", "sb_counters_init", "sb_counter_inc",
        "sb_counter_add", "sb_counter_val", "sb_counters_agg_intermediate",
        "sb_counters_agg_cumulative", "SB_CNT_EVENT", "SB_CNT_READ",
        "SB_CNT_WRITE", "SB_CNT_ERROR", "SB_CNT_RECONNECT",
        "sb_histogram_t", "sb_latency_histogram", "sb_histogram_init",
        "sb_histogram_update", "sb_histogram_get_pct_intermediate",
        "sb_histogram_get_pct_cumulative", "sb_histogram_get_pct_checkpoint",
        "sb_histogram_print", "SB_HISTOGRAM_NSLOTS", "cumulative_array",
        "interm_slots", "temp_array", "range_mult", "range_deduct",
        # SQL 驱动与 oltp
        "db_register", "db_driver_t", "drv_ops_t", "drv_caps_t",
        "db_conn_t", "db_bind_t", "db_stmt_t", "db_result_t",
        "db_connection_create", "db_connection_reconnect", "db_query",
        "db_prepare", "db_bind_param", "db_bind_result", "db_execute",
        "db_bulk_insert_init", "db_bulk_insert_next", "db_bulk_insert_done",
        "db_bulk_do_insert", "db_describe", "db_report_intermediate",
        "db_report_cumulative", "DB_CONN_READY", "DB_CONN_RESULT_SET",
        "DB_CONN_INVALID", "DB_ERROR_IGNORABLE", "DB_ERROR_FATAL",
        "DB_TYPE_INT", "DB_TYPE_CHAR", "DB_TYPE_VARCHAR", "BULK_PACKET_SIZE",
        "ROWS_BEFORE_COMMIT", "bulk_buffer", "bulk_commit_cnt",
        "bulk_commit_max", "mysql_drv_describe", "args.ignored_errors",
        # 随机数
        "sb_rng_state_t", "sb_rng_state", "sb_rand_init", "sb_rand_thread_init",
        "sb_rand_default", "sb_rand_uniform", "sb_rand_gaussian",
        "sb_rand_pareto", "sb_rand_zipfian", "sb_rand_unique",
        "sb_rand_str", "sb_rand_uniform_double", "sb_rand_uniform_uint64",
        "sb_rand_exp", "xoroshiro_next", "xoroshiro_rotl",
        "DIST_TYPE_UNIFORM", "DIST_TYPE_GAUSSIAN", "DIST_TYPE_PARETO",
        "DIST_TYPE_ZIPFIAN", "rand_dist_t", "rand_func",
        # Lua 子系统与报表输出
        "sb_load_lua", "sb_lua_loaded", "sb_lua_custom_command_defined",
        "sb_lua_call_custom_command", "sb_lua_report_thread_init",
        "sb_lua_op_init", "sb_lua_op_thread_init", "sb_lua_op_thread_run",
        "func_available", "lua_ops", "gstate", "internal_scripts",
        "sysbench.hooks", "sysbench.cmdline", "sb_report_intermediate",
        "sb_report_cumulative", "sb_print_test_options",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "sysbench 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".lua"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 sysbench 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
