# -*- coding: utf-8 -*-
"""lmdb 特性清单的门禁。

与 test_leveldb_features.py 同构的通用判据 + lmdb 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 mmap / B+ 树 / COW / 读事务 / 写事务 / freelist / 游标 /
  页 / 溢出页 / meta page / 溢出 / sub-database / duplicate 等 lmdb 核心机制
- 防串项目：faiss / hnswlib / sqlite-vec / leveldb / postgres 的专属词不许出现；
  lmdb 自己的 B+ 树 / 事务 / MVCC / mmap / freelist / overflow page 不算串词
- 防虚构：清单与理由里引用的 lmdb 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import lmdb_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–30 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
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

    def test_特性名不重复(self):
        names = [f for _, f, _, _ in _all()]
        self.assertEqual(len(names), len(set(names)), "特性名重复，可能复制粘贴了")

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


class TestBplusTxnCoreCoverage(unittest.TestCase):
    """B+ 树 / 事务核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "mmap", "B+ 树", "COW", "读事务", "写事务", "freelist", "游标", "页",
        "溢出页", "meta page", "溢出", "sub-database", "duplicate",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 lmdb 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词：lmdb 自己的 B+ 树 / 事务 / MVCC / mmap / freelist 不在禁用表。"""

    # faiss HNSW 专属
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW", "prune_headroom", "count_below",
    ]
    # hnswlib 专属
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "addPoint", "getNeighborsByHeuristic2",
        "searchBaseLayer", "updatePoint", "maxM0_", "linkLists_",
    ]
    # sqlite-vec 专属
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "oversample", "nprobe", "nlist", "medoid",
        "RobustPrune", "LM-Search", "shadow", "影子表", "chunk",
    ]
    # 另一套 LSM 引擎专属（lmdb 自己的 mmap / 事务 / B+ 树不算）
    LSM_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "bloom",
        "MemTable", "WriteBatch", "log record", "skiplist", "InternalKey",
    ]
    # postgres 专属（lmdb 自有 mvcc / 页 不在表里）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "TOAST", "B-tree", "堆页", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_faiss_专属词(self):
        text = self._text()
        hit = [w for w in self.FAISS_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 faiss 的词，抄错了：{hit}")

    def test_没有_hnswlib_专属词(self):
        text = self._text()
        hit = [w for w in self.HNSWLIB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 hnswlib 的词，抄错了：{hit}")

    def test_没有_sqlite_vec_专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VEC_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite-vec 的词，抄错了：{hit}")

    def test_没有_lsm_引擎专属词(self):
        text = self._text()
        hit = [w for w in self.LSM_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 LSM 引擎的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 lmdb 符号必须真实存在于源码。

    一次扫完所有 .c/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\embedded\lmdb"

    # 核心结构、函数与常量：都由 libraries/liblmdb 的真实源码验证过。
    SYMBOLS = [
        # 环境与公共 API 结构
        "MDB_env", "MDB_txn", "MDB_cursor", "MDB_page", "MDB_page_header",
        "MDB_node", "MDB_meta", "MDB_db", "MDB_dbx", "MDB_reader",
        "MDB_txninfo", "MDB_val", "MDB_IDL", "MDB_xcursor", "MDB_ovpage",
        "MDB_rxbody", "MDB_pgstate", "MDB_stat", "MDB_envinfo",
        "mdb_env_create", "mdb_env_open", "mdb_env_open2", "mdb_env_stat",
        "mdb_env_info", "mdb_env_sync", "mdb_env_copy", "mdb_env_copyfd2",
        "mdb_env_set_mapsize", "mdb_env_set_flags", "mdb_env_get_flags",
        "mdb_env_set_maxreaders", "mdb_env_set_maxdbs", "mdb_env_set_pagesize",
        "mdb_env_rollback", "mdb_env_incr_dumpfd",
        # 事务
        "mdb_txn_begin", "mdb_txn_renew", "mdb_txn_commit", "mdb_txn_abort",
        "mdb_txn_reset", "mdb_txn_flags", "mdb_txn_renew0",
        "mdb_dbi_open", "mdb_dbi_close", "mdb_dbi_flags", "mdb_drop",
        "mdb_set_compare", "mdb_set_dupsort", "mdb_set_relfunc",
        # 读写与游标
        "mdb_get", "mdb_put", "mdb_del", "mdb_stat", "mdb_cursor_open",
        "mdb_cursor_get", "mdb_cursor_close", "mdb_cursor_count",
        "mdb_cursor_txn", "mdb_cursor_dbi", "mdb_reader_check",
        "mdb_reader_list", "mdb_strerror", "mdb_env_pick_meta",
        # 页与 B+ 树内部
        "mdb_page_touch", "mdb_page_alloc", "mdb_page_new", "mdb_page_get",
        "mdb_page_flush", "mdb_page_split", "mdb_page_merge",
        "mdb_page_search", "mdb_page_search_root", "mdb_page_spill",
        "mdb_page_unspill", "mdb_page_dirty", "mdb_page_loose",
        "mdb_node_add", "mdb_node_del", "mdb_node_read", "mdb_node_search",
        "mdb_node_move", "mdb_node_shrink", "mdb_cursor_set",
        "mdb_cursor_next", "mdb_cursor_prev", "mdb_cursor_sibling",
        "mdb_cursor_push", "mdb_cursor_pop", "mdb_cursor_del0",
        "mdb_cursor_copy", "mdb_rebalance", "mdb_freelist_save",
        "mdb_find_oldest", "mdb_env_write_meta", "mdb_env_read_header",
        "mdb_env_map", "mdb_default_cmp", "mdb_stat0", "mdb_drop0",
        "mdb_xcursor_init1", "mdb_xcursor_init2", "mdb_ovpage_free",
        "mdb_cursors_close", "mdb_pages_xkeep", "mdb_workid_rewind",
        # IDL 容器
        "mdb_midl_search", "mdb_midl_sort", "mdb_midl_xmerge",
        "mdb_midl_insert", "mdb_midl_alloc", "mdb_midl_need",
        "mdb_mid2l_search", "mdb_mid2l_insert", "mdb_mid3l_insert",
        # 常量与字段
        "FREE_DBI", "MAIN_DBI", "NUM_METAS", "CORE_DBS", "CURSOR_STACK",
        "P_BRANCH", "P_LEAF", "P_OVERFLOW", "P_META", "P_LEAF2", "P_SUBP",
        "F_BIGDATA", "F_DUPDATA", "F_SUBDATA", "MDB_DUPSORT", "MDB_DUPFIXED",
        "MDB_INTEGERKEY", "MDB_NOTLS", "MDB_NOLOCK", "MDB_RDONLY",
        "MDB_WRITEMAP", "MDB_RESERVE", "MDB_APPEND", "MDB_MULTIPLE",
        "MDB_MAP_FULL", "MDB_TXN_FULL", "MDB_READERS_FULL", "MDB_BAD_RSLOT",
        "MDB_PREVSNAPSHOT", "MDB_NOSYNC", "MDB_NOMETASYNC", "MDB_MAPASYNC",
        "MDB_NOMEMINIT", "MDB_NOOVERWRITE", "MDB_CURRENT", "MDB_APPENDDUP",
        "MDB_GET_BOTH", "MDB_SET_RANGE", "MDB_NEXT_NODUP", "NUMKEYS",
        "MP_LOWER", "MP_UPPER", "NODEPTR", "SETPGNO", "PAGEHDRSZ",
        "IS_MUTABLE", "IS_WRITABLE", "IS_DIRTY_NW", "mt_workid",
        "mt_free_pgs", "mt_spill_pgs", "mt_dirty_room", "mm_txnid",
        "mr_txnid", "mti_txnid", "me_map", "me_mapsize", "me_pghead",
        "me_pgoldest", "mp_txnid", "mp_flags", "mp_lower", "mp_upper",
        "mp_pages", "ms_psize", "ms_depth", "me_last_txnid", "me_numreaders",
        "MDB_IDL_UM_MAX", "MDB_PGTXNID_STEP", "FILL_THRESHOLD",
        "MDB_LOCK_FORMAT", "MDB_MAGIC", "MDB_VERSION_STRING",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "lmdb 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 lmdb 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
