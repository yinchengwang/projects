# -*- coding: utf-8 -*-
"""pglogical 特性清单的门禁（骨架阶段：先 TestGranularity / TestFigurePlan）。

与 test_aerospike_features.py 同构的通用判据 + pglogical 专属检查。
Step 3 先写骨架，此时 pglogical_features.py 不存在，期望导入失败（RED）；
Step 6 再补齐防串词、源码符号真实性、CORE 覆盖三类。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pglogical_features as F
import repo_index


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页。"""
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
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestPGCoreCoverage(unittest.TestCase):
    """PG 逻辑复制核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "发布", "订阅", "复制槽", "逻辑解码", "冲突", "DDL", "slot",
        "replication", "origin", "lsn", "LSN", "复制集", "行过滤", "快照",
        "worker", "apply", "同步", "槽名", "副本标识", "协议", "队列",
        "共享内存", "generation", "flush", "反馈", "copy", "TRUNCATE",
        "序列", "消息", "replication_set",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pglogical 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：设计文档 §6 的前序 10 项目专属词，带语境，不误禁通用术语。

    pglogical 是 PostgreSQL 扩展，与 pg 内核同域，因此内核词
    pd_lower / pd_upper / HeapTuple / pg_class / XID / VACUUM / MVCC 一律禁；
    aerospike 的 fabric / XDR / as_partition 也禁。
    `WAL` 故意不禁：pglogical 清单用 walsender 描述逻辑解码，是源码事实。
    """

    # faiss：HNSW 量化与图搜索类名
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW",
    ]
    # hnswlib：C++ 模板与标记词
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList", "LevelLogger",
    ]
    # sqlite-vec：扩展虚拟表与向量索引专属
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表",
    ]
    # sqlite-vector：量化类型与扫描方式
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    # leveldb：单机 LSM 引擎词
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch",
    ]
    # lmdb：单机 B+ 树 / COW / mmap 词
    LMDB_ONLY = [
        "COW", "mdb_page", "MDB_cursor", "MDB_env", "mmap 零拷贝",
    ]
    # memcached：纯内存缓存词
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    # vectorchord：pgvector 扩展专属
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    # aerospike：分布式 KV 专属（同域对照项目，额外禁）
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    # postgres 内核专属：pglogical 是扩展，不自己管页布局与可见性
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST", "B-tree",
        # WAL 故意不禁：walsender / 逻辑解码是本项目的真实机制。
    ]

    ALL = [
        FAISS_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY,
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目专属词(self):
        text = self._text()
        for group in self.ALL:
            hit = [w for w in group if w in text]
            self.assertEqual(hit, [], f"抄了前序项目的词：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫完 pglogical 源码目录，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    _ROOT_PATH = repo_index.path_for("pglogical")
    ROOT = str(_ROOT_PATH) if _ROOT_PATH else ""

    # 核心函数、结构、枚举与常量：都由 pglogical 源码实际验证过。
    SYMBOLS = [
        # 节点、接口与订阅
        "pglogical_create_node", "pglogical_create_subscription",
        "pglogical_remote_node_info", "pglogical_gen_slot_name",
        "pglogical_alter_subscription_disable",
        "pglogical_show_subscription_status", "PGLogicalNode",
        "PGLogicalSubscription",
        # 复制集、列裁剪与行过滤
        "pglogical_create_replication_set", "pglogical_replication_set_add_table",
        "PGLogicalRepSet", "replicate_insert", "replicate_update",
        "pglogical_prepare_row_filter", "parse_row_filter",
        "pglogical_table_data_filtered", "pglogical_change_filter",
        # 输出插件与逻辑解码
        "pg_decode_startup", "pg_decode_begin_txn", "pg_decode_commit_txn",
        "pg_decode_change", "pg_decode_shutdown", "walsender",
        "pglogical_output_plugin",
        # 原生与 JSON 协议消息族
        "pglogical_write_rel", "pglogical_write_insert", "pglogical_write_begin",
        "pglogical_write_commit", "pglogical_read_rel",
        "pglogical_json_write_change",
        # worker 共享内存与守护
        "pglogical_worker_register", "pglogical_worker_attach",
        "pglogical_manager_main", "PGLogicalWorker",
        "find_empty_worker_slot",
        # apply 消息分派与事务边界
        "handle_begin", "handle_commit", "handle_insert", "handle_relation",
        "ensure_transaction", "pglogical_apply_heap_begin",
        "pglogical_apply_spi_begin",
        # LSN 反馈、复制槽与受控停止
        "pglogical_wait_slot_confirm_lsn", "flush_position", "replay_location",
        "send_feedback", "stop_lsn",
        # 快照、状态机与表同步
        "ensure_replication_slot_snapshot", "copy_tables_data",
        "pglogical_sync_subscription", "SYNC_STATUS_INIT",
        "SYNC_STATUS_READY", "SYNC_STATUS_CATCHUP", "SYNC_KIND_FULL",
        # 副本标识与冲突裁决
        "pglogical_tuple_find_conflict", "pglogical_tuple_find_replidx",
        "pglogical_report_conflict", "PGLOGICAL_RESOLVE_APPLY_REMOTE",
        "PGLOGICAL_RESOLVE_KEEP_LOCAL", "PGLOGICAL_RESOLVE_LAST_UPDATE_WINS",
        "CONFLICT_INSERT_INSERT",
        # DDL / TRUNCATE 队列表与序列
        "pglogical_queue_truncate", "pglogical_replicate_ddl_command",
        "pglogical_start_truncate", "pglogical_create_sequence_state_record",
        "pglogical_synchronize_sequence",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pglogical 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 pglogical 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
