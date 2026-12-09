# -*- coding: utf-8 -*-
"""pg_ivm 特性清单的门禁。

与 test_aerospike_features.py / test_pg_cron_features.py 同构的通用判据 +
pg_ivm 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 IMMV 元数据、触发器成对采集、前态/后态查询改写、
  delta 计算与应用、隐藏列与聚合公式、外连接 term、EXISTS/DISTINCT/CTE、
  全量刷新与并发冲突检测等核心机制
- 防串项目：前序 10 项目的专属词一律 FAIL。pg_ivm 是 PostgreSQL 扩展，
  不碰内核页布局与多版本可见性实现，pd_lower / HeapTuple / pg_class /
  XID / VACUUM / MVCC 这类内核词不许出现在清单里；它自己的
  IMMV / delta / transition table / lastivmupdate 不算串词
- 防虚构：清单与理由里引用的 pg_ivm 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pg_ivm_features as F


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


class TestIvmCoreCoverage(unittest.TestCase):
    """pg_ivm 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "IVM", "IMMV", "create_immv", "refresh_immv", "restore_immv",
        "get_immv_def", "增量", "物化视图", "触发器", "转换表", "delta",
        "calc_delta", "apply_delta", "__ivm_count__", "__ivm_", "GROUP BY",
        "DISTINCT", "EXISTS", "LATERAL", "聚合", "外连接", "CTE", "快照",
        "前态", "自连接", "pg_ivm_immv", "唯一索引", "AccessExclusiveLock",
        "RowExclusiveLock", "lastivmupdate", "SPI", "tuplestore", "ENR",
        "子事务", "search_path", "REFRESH", "dangling",
        "check_ivm_restriction", "StoreImmvQuery", "count", "sum", "avg",
        "min", "max",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pg_ivm 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + leveldb 的 LSM 词一律 FAIL。

    pg_ivm 是 PostgreSQL 扩展，但它不实现内核的页布局与多版本存储，
    pd_lower / HeapTuple / pg_class / XID / VACUUM / MVCC 属于内核词，禁。
    它自己的 IMMV / delta / 触发器 / 快照 / 锁不算串词。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "hnswlib", "IndexHNSW", "RaBitQ", "Panorama", "Cagra",
        "2Level", "MinimaxHeap", "VisitedTable",
    ]
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "efSearch", "efConstruction",
    ]
    SQLITE_VEC_ONLY = [
        "sqlite-vec", "vec0", "IVF", "DiskANN", "rescore", "xBestIndex",
        "sqlite-vss", "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "sqlite-vector", "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    # leveldb 是本项目 brief 指定的附加防串对象：LSM 那套词不能混进来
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
    """清单里暗引的符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pg_ivm"

    # 核心函数、结构与隐藏列名：都由 pg_ivm.c / createas.c / matview.c /
    # subselect.c / ruleutils.c / 版本化 SQL 的真实源码验证过。
    SYMBOLS = [
        # 用户接口与目录
        "create_immv", "restore_immv", "refresh_immv", "get_immv_def",
        "IVM_prevent_immv_change", "PgIvmImmvRelationId",
        "PgIvmImmvPrimaryKeyIndexId", "RemoveImmvEntry", "isImmv",
        "PgIvmFuncName", "IvmXactCallback", "IvmSubXactCallback",
        "PgIvmObjectAccessHook", "parseNameAndColumns",
        "Anum_pg_ivm_immv_immvrelid", "Anum_pg_ivm_immv_viewdef",
        "Anum_pg_ivm_immv_ispopulated", "Anum_pg_ivm_immv_lastivmupdate",
        "Natts_pg_ivm_immv", "_PG_init", "PG_MODULE_MAGIC",
        # 创建与限制检查
        "ExecCreateImmv", "create_immv_internal", "create_immv_nodata",
        "check_immv_compatibility", "rewriteQueryForIMMV", "makeIvmAggColumn",
        "CreateIvmTriggersOnBaseTables", "CreateIvmTriggersOnBaseTablesRecurse",
        "CreateIvmTrigger", "check_ivm_restriction",
        "check_ivm_restriction_walker", "is_equijoin_condition",
        "check_aggregate_supports_ivm", "CreateIndexOnIMMV",
        "get_primary_key_attnos_from_query", "StoreImmvQuery",
        "CreateTableAsRelExists", "CreateChangePreventTrigger",
        "check_stack_depth", "GetDefaultOpClass",
        # 刷新路径
        "ExecRefreshImmv", "RefreshImmvByOid", "refresh_immv_datafill",
        "refresh_by_heap_swap", "finish_heap_swap", "make_new_heap",
        "CreateTransientRelDestReceiver", "CheckTableNotInUse",
        "GetUserIdAndSecContext", "SetUserIdAndSecContext", "NewGUCNestLevel",
        "RestrictSearchPath", "CheckIndexCompatible",
        # 触发器与状态
        "IVM_immediate_before", "IVM_immediate_maintenance",
        "ImmvIncrementalMaintenanceIsEnabled", "OpenImmvIncrementalMaintenance",
        "CloseImmvIncrementalMaintenance", "immv_maintenance_depth",
        "MV_TriggerHashEntry", "MV_TriggerTable", "MV_QueryKey",
        "MV_QueryHashEntry", "mv_trigger_info", "mv_query_cache",
        "before_trig_count", "after_trig_count", "subxids", "has_old", "has_new",
        "tuplestore_copy", "register_delta_ENRs", "make_delta_enr_name",
        # delta 计算与应用
        "calc_delta", "apply_delta", "get_prestate_rte",
        "rewrite_query_for_preupdate_state", "rewrite_query_for_postupdate_state",
        "make_subquery_targetlist_from_table", "makeDeltaTable",
        "ivm_visible_in_prestate", "in_delta_calculation", "has_type_without_default_eqop",
        "rewrite_query_for_distinct_and_aggregates",
        "rewrite_query_for_outerjoin", "get_normalized_form", "multiply_terms",
        "rewrite_exists_subquery_walker", "rewrite_query_for_exists_subquery",
        "getRteListCell", "apply_old_delta", "apply_new_delta",
        "apply_old_delta_with_count", "apply_new_delta_with_count",
        "append_set_clause_for_count", "append_set_clause_for_sum",
        "append_set_clause_for_avg", "append_set_clause_for_minmax",
        "get_operation_string", "get_matching_condition_string",
        "get_minmax_recalc_condition_string", "get_select_for_recalc_string",
        "recalc_and_set_values", "get_plan_for_recalc", "get_plan_for_set_values",
        "insert_dangling_tuples", "delete_dangling_tuples", "generate_equal",
        "IVM_ADD", "IVM_SUB", "OLD_DELTA_ENRNAME", "NEW_DELTA_ENRNAME",
        "MV_PLAN_RECALC", "MV_PLAN_SET_VALUE", "IVM_colname",
        # 事务回调与缓存
        "mv_InitHashTables", "mv_FetchPreparedPlan", "mv_HashPreparedPlan",
        "mv_BuildQueryKey", "clean_up_IVM_hash_entry", "AtAbort_IVM",
        "AtPreCommit_IVM", "setLastUpdateXid", "getLastUpdateXid",
        "getColumnNameStartWith", "isIvmName",
        # 隐藏列与 ENR 名
        "__ivm_count__", "__ivm_newtable", "__ivm_oldtable",
        "__ivm_exists", "__ivm_sum", "__ivm_count",
        # 反解与脚本
        "pg_ivm_get_viewdef", "get_immv_query", "GET_PRETTY_FLAGS",
        "get_create_immv_commands", "get_restore_immv_commands",
        # CTE 内联
        "inline_cte", "inline_cte_walker", "inline_cte_walker_context",
        "QTW_EXAMINE_RTES_AFTER", "IncrementVarSublevelsUp",
        # 触发器事件常量
        "TRIGGER_TYPE_INSERT", "TRIGGER_TYPE_DELETE", "TRIGGER_TYPE_UPDATE",
        "TRIGGER_TYPE_TRUNCATE", "TRIGGER_TYPE_BEFORE", "TRIGGER_TYPE_AFTER",
        "TRIGGER_FIRED_BY_TRUNCATE", "ENR_NAMED_TUPLESTORE",
        "ExecuteTruncateGuts", "SPI_register_relation", "SPI_connect",
        "table_tuple_fetch_row_version", "lookup_type_cache", "json_build_object",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pg_ivm 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 pg_ivm 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
