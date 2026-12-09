# -*- coding: utf-8 -*-
"""pg-partman 特性清单的门禁。

与 test_pg_cron_features.py / test_aerospike_features.py 同构的通用判据 +
pg-partman 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 part_config / 分区创建 / 时间 ID 两类 / premake /
  保留策略 / 约束排除 / run_maintenance / 后台工作进程 / 子分区 / 数据回填 /
  undo / default 分区 / 模板继承 / uuid7 等核心机制
- 防串项目：前序十项目专属词一律 FAIL；pg-partman 是 PostgreSQL 扩展而非
  存储内核，pd_lower / HeapTuple / XID / VACUUM / MVCC 这类内核词不许出现在
  清单里；它自己的 part_config / constraint / attach / detach 不算串词
- 防虚构：清单与理由里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pg_partman_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；项目虽小但不能按函数切到 20 条以下。"""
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


class TestPartmanCoreCoverage(unittest.TestCase):
    """pg-partman 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "分区管理", "分区创建", "保留策略", "约束排除", "维护任务",
        "part_config", "part_config_sub", "premake", "retention",
        "create_partition", "create_partition_time", "create_partition_id",
        "run_maintenance", "drop_partition_time", "drop_partition_id",
        "partition_data", "partition_data_async", "undo_partition",
        "show_partitions", "show_partition_info", "check_name_length",
        "apply_constraints", "constraint_cols", "datetime_string", "epoch",
        "default", "子分区", "inherit_template_properties", "advisory",
        "时间分区", "ID 分区", "后台工作进程", "partition_gap_fill",
        "check_default", "template_table", "attach", "detach",
        "autovacuum", "uuid7", "maintenance_order",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pg-partman 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序十项目专属词 + postgres 内核词一律 FAIL。

    pg-partman 自己有 part_config / constraints / attach / detach / default，
    这些不在禁用表里；postgres 页布局与元组可见性词不属于这个扩展，必须禁。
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
        "VACUUM", "MVCC", "TOAST", "WAL", "B-tree", "pgpass",
    ]

    GROUPS = {
        "faiss/hnswlib": FAISS_HNSW_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "sqlite-vec": SQLITE_VEC_ONLY,
        "sqlite-vector": SQLITE_VECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres 内核": POSTGRES_KERNEL_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目专属词(self):
        text = self._text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pg-partman 符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql/.py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pg-partman"

    # 核心函数、配置字段与常量：都由 sql/ 与 src/ 的真实源码验证过。
    SYMBOLS = [
        # 配置表与配置校验
        "part_config", "part_config_sub", "table_privs", "check_name_length",
        "check_control_type", "check_partition_type", "check_epoch_type",
        "check_automatic_maintenance_value", "premake", "automatic_maintenance",
        "partition_interval", "partition_type", "datetime_string", "epoch",
        "time_encoder", "time_decoder", "template_table", "jobmon",
        "constraint_cols", "constraint_valid", "optimize_constraint",
        "infinite_time_partitions", "maintenance_order", "maintenance_last_run",
        "retention", "retention_schema", "retention_keep_table",
        "retention_keep_index", "retention_keep_publication", "ignore_default_data",
        "detach_before_drop", "undo_in_progress", "async_partitioning_in_progress",
        "sub_partition_set_full", "inherit_privileges", "date_trunc_interval",
        "maintenance_role", "pg_extension_config_dump", "aclexplode",
        # 分区创建与命名
        "create_parent", "create_partition", "create_partition_time",
        "create_partition_id", "calculate_time_partition_info", "base_timestamp",
        "v_partition_time_array", "v_partition_id_array", "v_starting_partition_id",
        "v_id_interval", "check_subpartition_limits", "offset_id",
        "datetime_field_overflow", "inherit_parent_properties",
        # 数据回填与撤销
        "partition_data_time", "partition_data_id", "partition_data_proc",
        "partition_data_async", "partition_gap_fill", "undo_partition",
        "undo_partition_proc", "p_batch_count", "p_lock_wait", "p_order",
        "partman_temp_data_storage", "partman_tmp_storage_", "p_ignored_columns",
        "p_override_system_value", "p_ignore_infinity", "v_rowcount",
        "partitions_undone", "rows_undone", "p_loop_count", "p_wait",
        # 保留与删除
        "drop_partition_time", "drop_partition_id", "p_reference_timestamp",
        "p_retention", "p_keep_table", "p_keep_index", "ATTACH PARTITION",
        "DETACH PARTITION", "SET SCHEMA", "ALTER PUBLICATION",
        "v_sql", "v_adv_lock", "pg_try_advisory_xact_lock", "pg_try_advisory_lock",
        # 约束与维护
        "apply_constraints", "drop_constraints", "reapply_constraints_proc",
        "check_default", "check_default_table", "run_maintenance",
        "run_maintenance_proc", "pg_is_in_recovery", "pg_advisory_unlock",
        "pg_sleep", "clock_timestamp", "analyze", "pg_get_expr",
        "pg_partitioned_table", "pg_inherits", "relpartbound", "regclass",
        "partmanconstr_", "show_partitions", "show_partition_info",
        "show_partition_name", "partman_safe_obj_name",
        # 子分区与模板
        "create_sub_parent", "create_sub_partition", "stop_sub_partition",
        "check_subpart_sameconfig", "sub_control", "sub_partition_interval",
        "sub_premake", "sub_default_table", "sub_retention_schema",
        "inherit_template_properties", "inherit_replica_identity",
        "apply_privileges", "reapply_privileges", "apply_cluster",
        "relowner", "relreplident", "relkind", "config_cleanup",
        # 辅助函数与工具
        "uuid7_time_encoder", "uuid7_time_decoder", "dump_partitioned_table_definition",
        "relfrozenxid", "vacuum_freeze_min_age", "enable_bitmapscan",
        "NamedTemporaryFile", "pg_partman_bgw_main", "pg_partman_bgw_run_maint", "_PG_init",
        "RegisterBackgroundWorker", "RegisterDynamicBackgroundWorker",
        "pg_partman_bgw_interval", "pg_partman_bgw_maintenance_wait",
        "pg_partman_bgw_dbname", "pg_partman_bgw_role", "pg_partman_bgw_analyze",
        "pg_partman_bgw_jobmon", "split_function_ptr", "SplitGUCList",
        "SPI_execute_extended", "SPI_connect_ext", "CreateNewPortal",
        "PortalStart", "ProcessConfigFile", "WaitLatch",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pg-partman 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".sql", ".py"):
                    continue
                if "updates" in p.parts or "test" in p.parts:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pg-partman 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
