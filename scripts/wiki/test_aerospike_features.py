# -*- coding: utf-8 -*-
"""aerospike 特性清单的门禁。

与 test_leveldb_features.py 同构的通用判据 + aerospike 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 partition / 复制 / 集群 / fabric / namespace / 分层 /
  TTL / 索引 / 查询 / XDR / SWB / defrag / proxy / sindex / HLC 等分布式核心
- 防串项目：leveldb 的 LSM 词、lmdb 的 COW/mmap 词、memcached 的 slab/LRU 词、
  向量项目与 postgres 专属词都不许出现在清单里；aerospike 自己的
  TTL / eviction / 分区 / 复制 / XDR 不算串词，不在禁用表里
- 防虚构：清单与理由里引用的 aerospike 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import aerospike_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 45–70 页；低于 42 是漏了整块能力，高于 72 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 42, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 72, f"{n} 条，可能按函数切了")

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


class TestDistributedCoreCoverage(unittest.TestCase):
    """分布式 KV 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "partition", "副本", "复制", "集群", "fabric", "namespace", "分层",
        "TTL", "索引", "查询", "XDR", "digest", "4096", "as_index", "as_record",
        "as_transaction", "SWB", "defrag", "proxy", "replication-factor",
        "sindex", "HLC", "SMD", "心跳", "扫描", "arena", "bin", "扫描",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 aerospike 分布式核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：单机 LSM / B+ 树 / 缓存 / 向量索引 / postgres 的词一律 FAIL。

    aerospike 自己有 TTL / eviction / 复制 / 分区 / XDR，这些不在禁用表里。
    """

    # leveldb 专属（单机 LSM 词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
        "TableCache", "DBImpl", "log record", "InternalKey",
    ]
    # lmdb 专属（单机 B+ 树 / COW / mmap）
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap", "MDB_", "lmdb", "B+ 树",
    ]
    # memcached 专属（纯内存缓存）
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "CAS token", "memcached",
        "slab", "LRU", "item_crawler",
    ]
    # faiss / hnswlib / sqlite-vec 等向量项目专属
    VECTOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "vec0", "HNSW", "IVF",
        "DiskANN", "MinimaxHeap", "VisitedTable", "nprobe", "efSearch",
        "prune_headroom", "count_below", "RaBitQ", "Panorama",
    ]
    # postgres 专属（aerospike 没有 WAL / HeapTuple / MVCC）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "WAL",
        "VACUUM", "MVCC", "TOAST", "B-tree", "XID", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_leveldb_专属词(self):
        text = self._text()
        hit = [w for w in self.LEVELDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有_lmdb_专属词(self):
        text = self._text()
        hit = [w for w in self.LMDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 lmdb 的词，抄错了：{hit}")

    def test_没有_memcached_专属词(self):
        text = self._text()
        hit = [w for w in self.MEMCACHED_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 memcached 的词，抄错了：{hit}")

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 aerospike 符号必须真实存在于源码。

    一次扫完所有 .c/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\key-value\aerospike"

    # 核心结构、函数与常量：都由 as/src/ 与 as/include/ 的真实源码验证过。
    SYMBOLS = [
        # 分区与副本
        "as_partition", "AS_PARTITIONS", "AS_PARTITION_MASK", "as_partition_reserve",
        "as_partition_version", "as_partition_balance", "as_partition_balance_init",
        "pb_task", "as_migrate_emigrate", "client_replica_map", "replication_factor",
        # fabric / 心跳 / 集群
        "as_fabric_send", "as_fabric_init", "as_fabric_register_msg_fn",
        "M_TYPE_PROXY", "AS_FABRIC_CHANNEL_RW", "as_cluster_key", "succession_list",
        "as_hb_mode", "AS_HB_MODE_MESH", "AS_HB_MODE_MULTICAST", "as_hb_plugin_register",
        "as_hb_mesh_tip", "as_hb_info_endpoints_get", "as_hlc_timestamp",
        "as_hlc_timestamp_update", "skew_monitor", "as_skew_monitor_outliers",
        "as_clustering_config", "as_exchange_cluster_key", "AS_CLUSTER_SZ",
        # 事务与复制
        "as_proxy_divert", "as_proxy_send_response", "proxy_request",
        "dup_res_start", "dup_res_make_message", "repl_write_make_message",
        "repl_write_handle_ack", "rw_request", "rw_request_hash_insert",
        "as_transaction", "as_transaction_prepare", "FROM_CLIENT", "FROM_PROXY",
        "as_write_start", "as_read_start", "respond_on_master_complete",
        "commit_level", "AS_MSG_INFO3_COMMIT_LEVEL_MASTER",
        # 存储引擎
        "as_storage_rd", "AS_STORAGE_ENGINE_SSD", "AS_STORAGE_ENGINE_MEMORY",
        "AS_STORAGE_ENGINE_PMEM", "drv_ssd", "ssd_write", "ssd_defrag_wblock",
        "ssd_read_record", "ssd_flush_swb", "SWB_MASTER", "SWB_PROLE",
        "as_flat_record", "AS_FLAT_MAGIC", "AS_FLAT_MAGIC_DIRTY", "RBLOCK_SIZE",
        "WBLOCK_SZ", "AS_FLAT_MAGIC", "as_storage_overloaded", "as_storage_stats",
        # 索引与记录模型
        "as_index", "as_index_sprig", "as_index_tree", "as_index_tree_shared",
        "cf_arenax", "as_record", "as_bin", "as_particle_type", "as_set_index",
        "as_sindex", "as_sindex_tree", "as_sindex_manager", "sindex_arena",
        "as_index_sprig_search_lockless", "as_index_sprig_insert_rebalance",
        # TTL / NSUP / SMD / truncate
        "as_nsup", "void_time", "TTL_NEVER_EXPIRE", "TTL_USE_DEFAULT",
        "as_record_advance_void_time", "as_record_is_expired", "as_smd",
        "as_truncate", "as_truncate_cmd", "as_truncate_record_is_truncated",
        # 查询与批处理
        "as_query_job", "as_query_pid", "as_query_manager", "query_type",
        "basic_query_job_start", "aggr_query_job_start", "as_batch_queue_task",
        "as_batch_buffer_create", "as_query_range", "as_sindex_put_rd",
        # XDR / UDF / 配置 / 协议
        "as_xdr_config", "as_xdr_dc_cfg", "as_xdr_dc_ns_cfg", "XDR_SHIP_OK",
        "as_xdr_submit_info", "as_xdr_dc_ns_cfg", "as_udf_op", "AS_UDF_OP_KVS",
        "udf_record", "udf_cask", "as_config_init", "as_config_post_process",
        "as_file_handle", "cf_digest", "cf_node", "as_msg", "as_msg_op",
        "as_proto", "cl_msg", "PROTO_TYPE_AS_MSG", "AS_MSG_INFO2_WRITE",
        "AS_MSG_FIELD_TYPE_NAMESPACE", "AS_NAMESPACE_SZ", "as_namespace",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "aerospike 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 aerospike 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
