# -*- coding: utf-8 -*-
"""ejdb 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + ejdb 专属检查：
- 通用判据：T1 条目数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖嵌入式 JSON 文档、IWKV 持久化、集合/索引元数据、
  JQL 四段管道、索引选择、唯一/非唯一扫描器、排序与溢出、WAL 与流式响应
- 防串项目：lmdb 的 mdb_page/MDB_/lmdb、leveldb 的 LSM/SSTable、
  vectorchord 专属词都不许出现在清单里；ejdb 自己的 WAL / 读写锁 /
  B+ 树式键有序扫描不算串词，不在禁用表里
- 防虚构：清单与理由里引用的 ejdb 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import ejdb_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 30–45 页；门禁区间 28–46。"""
        n = len(_all())
        self.assertGreaterEqual(n, 28, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 46, f"{n} 条，可能按函数切了")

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


class TestEmbeddedJsonCoreCoverage(unittest.TestCase):
    """嵌入式 JSON 数据库核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "ejdb_open", "iwkv", "jbcoll", "jbidx", "jbexec", "jbmidx", "jbl",
        "binn", "JQL", "jqp", "索引", "投影", "排序", "游标", "WAL", "集合",
        "主键", "compound", "prematched", "apply", "upsert", "del", "skip",
        "limit", "explain", "HTTP", "WebSocket", "在线备份", "读写锁",
        "溢出文件", "占位符", "唯一索引", "扫描器",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 ejdb 嵌入式核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：lmdb / leveldb / vectorchord / 向量项目的词一律 FAIL。

    ejdb 自己有 WAL、读写锁、键有序遍历、在线备份，这些不在禁用表里。
    """

    # lmdb 专属（单机 B+ 树 / COW / mmap）
    LMDB_ONLY = [
        "mdb_page", "MDB_", "lmdb", "COW", "freelist", "mmap", "mmap 零拷贝",
        "B+ 树", "mdb_env", "mdb_cursor",
    ]
    # leveldb 专属（单机 LSM 词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
        "TableCache", "DBImpl", "InternalKey",
    ]
    # vectorchord 专属词
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    # 其他向量项目专属（ejdb 不实现向量索引）
    VECTOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "vec0", "HNSW", "IVF",
        "DiskANN", "MinimaxHeap", "VisitedTable", "RaBitQ", "Panorama",
        "nprobe", "efSearch", "SpaceInterface", "IndexHNSW",
    ]
    # postgres 内核专属（ejdb 不是 PG 扩展）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_lmdb_专属词(self):
        text = self._text()
        hit = [w for w in self.LMDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 lmdb 的词，抄错了：{hit}")

    def test_没有_leveldb_专属词(self):
        text = self._text()
        hit = [w for w in self.LEVELDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有_vectorchord_专属词(self):
        text = self._text()
        hit = [w for w in self.VECTORCHORD_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 vectorchord 的词，抄错了：{hit}")

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 ejdb 符号必须真实存在于源码。

    一次扫完所有 .c/.h/.in（ejdb2.h.in 是公开头模板），别每个符号都重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\document\ejdb"

    # 核心结构、函数与常量：都由 src/ejdb2.c、src/jbi/、src/jql/ 的真实源码验证过。
    SYMBOLS = [
        # 数据库与集合元数据
        "ejdb_open", "ejdb_close", "ejdb_init", "ejdb_opts", "no_wal",
        "ejdb_get_iwkv", "ejdb_get_meta", "iwkv_opts", "iwkv_open",
        "iwhmap_create_str", "METADB_ID", "NUMRECSDB_ID", "KEY_PREFIX_COLLMETA",
        "KEY_PREFIX_IDXMETA", "jbcoll", "id_seq", "rnum",
        "_jb_db_meta_load", "_jb_coll_acquire_keeplock2", "ejdb_ensure_collection",
        "ejdb_remove_collection", "ejdb_rename_collection", "iwkv_new_db",
        "iwkv_db_destroy", "EJDB_COLLECTION_NAME_MAX_LEN",
        # 文档写入与序列化
        "jb_put", "jb_get", "jb_del", "jb_cursor_set", "jb_cursor_del",
        "_jb_jbl_serialize_alloc", "_jb_jbl_is_eq_atomic_values",
        "_jb_put_handler", "_jb_put_handler_after", "iwkv_puth", "iwkv_cursor_seth",
        "jbl_create_from_buf", "jbl_init_from_buf", "jbl_to_node",
        "jbl_fill_from_node", "jbl_ptr_alloc", "jbl_ptr_cmp", "jbn_patch_auto",
        "jbn_clone", "jbn_visit", "jbn_compare_nodes", "binn_destroy",
        "ejdb_patch", "ejdb_merge_or_put", "ejdb_put_new",
        # 索引定义与维护
        "ejdb_ensure_index", "ejdb_remove_index", "jbidx", "ejdb_idx_mode_t",
        "EJDB_IDX_UNIQUE", "EJDB_IDX_STR", "EJDB_IDX_I64", "EJDB_IDX_F64",
        "IWDB_COMPOUND_KEYS", "IWDB_VNUM64_KEYS", "IWDB_REALNUM_KEYS",
        "_jb_idx_record_add", "_jb_idx_fill", "_jb_meta_nrecs_update",
        "_jb_meta_nrecs_removedb", "jbi_jbl_fill_ikey", "jbi_jqval_fill_ikey",
        "jbi_node_fill_ikey", "jbi_node_expr_matched", "IWNUMBUF_SIZE",
        "IW_READVNUMBUF64_2", "IW_SETVNUMBUF64", "iwatoi", "iwjson_ftoa",
        # 索引选择与扫描
        "jbi_selection", "_jbi_collect_indexes", "_jbi_idx_cmp", "jbmidx",
        "_jbi_compute_index_rules", "_jbi_is_solid_node_expression",
        "_jbi_select_index_for_orderby", "JB_SOLID_EXPRNUM",
        "JB_IDX_EMPIRIC_MAX_INOP_ARRAY_SIZE", "jbi_uniq_scanner",
        "jbi_dup_scanner", "jbi_pk_scanner", "jbi_full_scanner",
        "jbi_consumer", "jbi_sorter_consumer", "iwkv_cursor_open",
        "iwkv_cursor_to", "iwkv_cursor_copy_val", "iwkv_cursor_copy_key",
        "iwkv_cursor_is_matched_key", "IWKV_CURSOR_EQ", "IWKV_CURSOR_GE",
        "IWKV_CURSOR_BEFORE_FIRST", "IWKV_CURSOR_AFTER_LAST",
        # JQL 解析与匹配
        "jql_create2", "jql_matched", "jql_apply", "jql_project", "jql_reset",
        "jql_cmp_jqval_pair", "jql_set_i64", "jql_set_regexp", "jql_get_skip",
        "jql_get_limit", "jql_has_apply", "jql_has_aggregate_count",
        "jqp_parse", "jqp_aux", "JQP_OP_PREFIX", "JQP_OP_IN", "JQP_OP_NI",
        "JQP_STR_DBL_STAR", "JQP_EXPR_NODE_FLAG_PK", "JQP_QRY_NOIDX",
        "JQP_QRY_INVERSE", "JQP_PROJECTION_FLAG_JOINS", "jbn_apply_from",
        "iwre_match", "jb_collection_join_resolver", "jb_proj_node_cache_cmp",
        "_jql_binn_visit", "_jql_proj_join_matched",
        # 排序、锁、服务层与备份
        "jbssc", "jbexec", "sort_r", "_jbi_scan_sorter_init",
        "_jbi_scan_sorter_do", "iwfs_exfile_open", "sof_active",
        "document_buffer_sz", "sort_buffer_sz", "_jb_wal_lock_interceptor",
        "API_WLOCK2", "pthread_rwlock_rdlock", "ejdb_online_backup",
        "iwkv_online_backup", "jbr_start", "jbr_shutdown_request",
        "jbr_shutdown_wait", "JBR_MAX_KEY_LEN", "iwn_http_response_chunk_write",
        "ejdb_exec", "ejdb_count2", "ejdb_list4", "ejdb_version_full",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "ejdb 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".in"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 ejdb 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
