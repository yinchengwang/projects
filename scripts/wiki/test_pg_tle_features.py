# -*- coding: utf-8 -*-
"""pg_tle 特性清单的门禁。

十类判据照设计文档 §6 与 test_aerospike_features.py / test_pg_ivm_features.py：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面、
  平均图数、骨架种类、字数逐页型累加
- 项目专属：可信语言桥接 / ProcessUtility 分流 / 版本图 / 制品依赖 / 类型系统 /
  全局钩子 / 共享内存 等机制必须覆盖
- 防串词表：前序 10 项目专属词（含语境）一律 FAIL；pg_tle 是 PG 扩展，
  但没有实现内核的页布局 / 多版本存储，pd_lower / HeapTuple / XID / VACUUM /
  MVCC 等内核词禁用；它自己的 pg_extension / pg_depend / search_path 不算串词
- 防虚构：清单暗引的符号必须能在真实源码里搜到（.c/.h/.sql 一次扫完）
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pg_tle_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–30 页；低于 20 漏了整块能力，高于 32 是按函数切。"""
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


class TestTleCoreCoverage(unittest.TestCase):
    """pg_tle 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "可信语言", "ProcessUtility", "版本图", "Dijkstra", "control",
        "后台", "共享内存", "feature_info", "pgtle", "钩子", "注入",
        "扩展", "类型", "pg_depend", "pg_extension", "魔数", "触发器",
        "worker", "条件变量", "升级", "安装", "schema", "依赖", "SPI",
        "默认版本", "卸载", "枚举", "命名空间", "限制", "引导超级用户",
        "平局", "前驱", "命令计数", "搜索路径", "同步收缩", "定长",
        "字典序", "模块路径", "变长头",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pg_tle 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + postgres 内核词一律 FAIL。

    pg_tle 是 PostgreSQL 扩展，但不实现内核的页布局与多版本存储，
    pd_lower / HeapTuple / pg_class / XID / VACUUM / MVCC 属于内核词，禁。
    它自己的 pg_extension / pg_depend / search_path / feature_info 不算串词。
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

    ROOT = r"D:\opensource-repos\extension\pg_tle"

    # 真实符号：都由 src/*.c 与 include/*.h 的实际内容验证过。
    SYMBOLS = [
        # 入口、钩子与全局状态
        "_PG_init", "_PG_fini", "PG_MODULE_MAGIC", "pg_tle_init", "pg_tle_fini",
        "PU_hook", "prev_hook", "pg_tle_xact_callback", "SET_TLEART",
        "UNSET_TLEART", "SET_TLEEXT", "UNSET_TLEEXT", "tleart", "tleext",
        "cb_registered", "creating_extension", "CurrentExtensionObject",
        "PG_TLE_MAGIC", "PG_TLE_NSPNAME", "PG_TLE_EXTNAME", "PG_TLE_ADMIN",
        "PG_TLE_OUTER_STR", "PG_TLE_INNER_STR", "PG_TLE_QUOTING_RELEVANT_CHARS",
        # 控制串与版本图
        "ExtensionControlFile", "ExtensionVersionInfo", "TLE_CTL_DEF_VER",
        "TLE_CTL_REQUIRES", "TLE_CTL_SCHEMA", "TLE_REQUIRES_LIMIT",
        "filestat", "funcstat", "exec_scalar_text_sql_func",
        "parse_extension_control_file", "read_extension_control_file",
        "read_extension_aux_control_file", "build_default_extension_control_file",
        "build_extension_control_file_string", "get_extension_control_filename",
        "get_extension_script_filename", "get_ext_ver_info",
        "get_nearest_unprocessed_vertex", "get_ext_ver_list", "find_update_path",
        "find_install_path", "find_versions_to_apply", "identify_update_path",
        "is_extension_script_filename", "pg_tle_is_extension_control_filename",
        "validate_tle_sql", "check_requires_list", "check_valid_extension_name",
        "check_valid_version_name", "check_generated_function_name",
        "textarray_to_stringlist", "convert_requires_to_datum",
        # 安装、更新、目录维护
        "CreateExtensionInternal", "get_required_extension",
        "get_tlefunc_oid_if_exists", "tleCreateExtension", "tleRemoveExtensionById",
        "tleExecAlterExtensionStmt", "ApplyExtensionUpdates",
        "tleAlterExtensionNamespace", "tleExecAlterExtensionContentsStmt",
        "execute_sql_string", "execute_extension_script", "read_extension_script_file",
        "read_whole_file", "extension_is_trusted", "record_sql_function_dependencies",
        "pg_extension_config_dump", "extension_config_remove",
        "InitMaterializedSRF", "pg_tle_available_extensions",
        "available_extensions_before_1_5_0", "available_extensions_on_or_after_1_5_0",
        "pg_tle_available_extension_versions", "get_available_versions_for_extension",
        "pg_tle_extension_update_paths",
        # 制品 API 与函数保护
        "pg_tle_install_extension", "pg_tle_install_extension_version_sql",
        "pg_tle_install_update_path", "pg_tle_set_default_version",
        "pg_tle_set_extension_schema", "check_pgtle_used_func",
        "is_pgtle_defined_c_func", "is_pgtle_used_user_func",
        "TLE_OPERATOR_FUNC", "TLE_BASE_TYPE_IN", "TLE_BASE_TYPE_OUT",
        # 类型系统
        "check_is_pgtle_admin", "create_shell_type", "pg_tle_create_shell_type",
        "pg_tle_create_shell_type_if_not_exists", "pg_tle_create_base_type",
        "pg_tle_create_base_type_with_storage", "pg_tle_create_base_type_internal",
        "pg_tle_base_type_in", "pg_tle_base_type_out", "create_c_func_internal",
        "get_probin", "get_qualified_funcname", "pg_tle_create_operator_func",
        "check_user_operator_func", "check_pgtle_base_type", "is_pgtle_io_func",
        "pg_tle_operator_func", "get_type_alignment", "get_type_storage",
        "check_user_defined_func", "find_user_defined_func",
        "TLE_BASE_TYPE_SIZE_LIMIT", "TLE_INPUT_FUNC_STR", "TLE_OUTPUT_FUNC_STR",
        # 特性注册与钩子
        "feature_proc", "check_string_in_guc_list", "check_valid_name",
        "FEATURE_TABLE", "feature_mode_options",
        "passcheck_init", "passcheck_check_password_hook", "passcheck_worker_main",
        "passcheck_run_user_functions", "passcheck_shmem_startup",
        "passcheck_shmem_request", "passcheck_shared_memsize",
        "PasswordCheckHookData", "PasscheckBgwShmemSharedState", "pass_types",
        "clientauth_init", "clientauth_hook", "clientauth_launcher_main",
        "clientauth_launcher_run_user_functions", "clientauth_shmem_startup",
        "clientauth_shmem_request", "clientauth_shared_memsize",
        "can_allow_without_executing", "can_reject_without_executing",
        "create_port_subset_str", "PortSubset", "ClientAuthStatusEntry",
        "ClientAuthBgwShmemSharedState", "CLIENT_AUTH_MAX_PENDING_ENTRIES",
        "CLIENT_AUTH_PORT_SUBSET_MAX_STRLEN", "CLIENT_AUTH_USER_ERROR_MAX_STRLEN",
        "TLE_CLIENTAUTH_PORT_SUBSET_TYPE",
        # SQL 对象
        "pg_tle_features", "password_types", "feature_info",
        "pg_tle_feature_info_sql_drop", "pg_tle_event_trigger_for_drop_function",
        "register_feature", "unregister_feature", "install_extension",
        "install_update_path", "set_default_version", "uninstall_extension",
        "extension_update_paths", "available_extensions", "available_extension_versions",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pg_tle 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 pg_tle 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
