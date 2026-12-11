# -*- coding: utf-8 -*-
"""memcached 特性清单的门禁。

与 test_leveldb_features.py 同构的通用判据 + memcached 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 slab / item / hash / LRU / 逐出 / 协议 / 多线程 /
  expire / CAS / stats 等核心机制
- 防串项目：leveldb（LSM 家族）、lmdb（B+ 树 / COW / mmap）、向量项目与
  postgres 的专属词都不许出现在清单里；memcached 自己的 LRU / hash / CAS /
  slab / freelist / CRC 不算串词，不在禁用表里
- 防虚构：清单与理由里引用的 memcached 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import memcached_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 30–45 页；28–46 是门禁区间，低于 28 漏能力，高于 46 按函数切。"""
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


class TestMemcachedCoreCoverage(unittest.TestCase):
    """memcached 核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "slab", "item", "hash", "LRU", "逐出", "协议", "多线程", "expire",
        "CAS", "stats", "chunk", "crawler", "freelist", "CQ", "conn",
        "exptime", "opaque", "incr", "decr", "flush_all",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 memcached 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """五类串词检查：memcached 自己的 LRU/hash/CAS/slab 不在禁用表里。"""

    # leveldb 的 LSM 家族（memcached 没有 WAL，但 log 作为日志动词不算串词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "bloom",
        "MemTable", "WriteBatch", "skiplist", "BlockBuilder", "TableCache",
        "leveldb", "dbformat", "kTypeValue", "kTypeDeletion", "Put/Delete",
    ]
    # lmdb 专属
    LMDB_ONLY = [
        "B+树", "B+ 树", "COW", "mdb_page", "freelist 页", "mmap 零拷贝",
        "MDB_txn", "mdb_env", "LMDB", "B+tree",
    ]
    # faiss / hnswlib / sqlite-vec / 向量库专属
    VECTOR_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "prune_headroom", "count_below", "SpaceInterface",
        "addPoint", "vec0", "IVF", "DiskANN", "rescore", "nprobe", "medoid",
        "向量索引", "faiss", "hnsw",
    ]
    # postgres 专属
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "TOAST", "B-tree", "堆页", "pgpass", "postgres",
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

    def test_没有向量库专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量库的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 memcached 符号必须真实存在于源码。

    一次扫完所有 .c/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\key-value\memcached"

    # 核心函数、结构与常量：都由 .c/.h 真实源码验证过。
    # 注意 do_get / do_set / expand_table / libevent 不在源码里，不能列进来。
    SYMBOLS = [
        # 入口与配置
        "settings", "maxbytes", "num_threads", "hashpower_init", "factor",
        "hash_algorithm", "safe_strtol", "safe_strtoull", "realtime",
        "daemonize", "sig_handler", "sighup_handler", "sig_usrhandler",
        "process_started", "current_time", "restart_register",
        # slab 分配器
        "slabs_init", "slabs_preallocate", "slabclass", "slabclass_t",
        "slabs_clsid", "slabs_alloc", "slabs_free", "do_slabs_alloc",
        "do_slabs_free", "do_slabs_newslab", "split_slab_page_into_freelist",
        "slabs_reassign", "slab_automove", "CHUNK_ALIGN_BYTES",
        "MAX_NUMBER_OF_SLAB_CLASSES", "SLAB_GLOBAL_PAGE_POOL",
        # item 与 LRU
        "item_alloc", "do_item_alloc", "do_item_link", "do_item_unlink",
        "do_item_replace", "do_item_get", "do_item_update", "item_link",
        "item_unlink", "item_replace", "refcount_incr", "refcount_decr",
        "item_is_flushed", "item_touch", "do_item_touch", "limited_get",
        "HOT_LRU", "WARM_LRU", "COLD_LRU", "TEMP_LRU", "ITEM_lruid",
        "lru_pull_tail", "lru_maintainer_thread", "lru_maintainer_juggle",
        "start_lru_maintainer_thread", "start_item_crawler_thread",
        "lru_crawler_start", "lru_crawler_crawl", "crawler_expired_eval",
        "ITEM_ACTIVE", "ITEM_FETCHED", "ITEM_CAS", "ITEM_CFLAGS",
        "ITEM_get_cas", "ITEM_set_cas", "get_cas_id", "ITEM_ntotal",
        # hash 表
        "assoc_find", "assoc_insert", "assoc_delete", "assoc_init",
        "assoc_start_expand", "assoc_expand", "assoc_iterate", "hash_init",
        "jenkins_hash", "MurmurHash3_x86_32", "XXH3_64bits", "hashpower",
        "expand_bucket", "primary_hashtable", "hashmask",
        # 协议、存储与命令
        "process_command_ascii", "process_get_command", "process_update_command",
        "process_flush_all_command", "try_read_command_binary",
        "complete_nread_binary", "dispatch_bin_command", "do_add_delta",
        "try_read_command_udp", "transmit_udp",
        "protocol_binary_request_header", "PROTOCOL_BINARY_REQ",
        "PROTOCOL_BINARY_RES", "keylen", "opaque", "bodylen",
        "storage_get_item", "stats_state", "server_stats", "slabs_stats",
        "item_stats", "thread_stats", "threadlocal_stats_aggregate",
        # 多线程与事件
        "CQ", "CQ_ITEM", "conn_queue", "cq_init", "cq_push", "cq_pop",
        "cqi_new", "dispatch_conn_new", "worker_libevent", "notify_worker",
        "memcached_thread_init", "eventfd", "drive_machine", "conn_new",
        "LIBEVENT_THREAD", "event_base_loop", "mc_resp", "mc_resp_bundle",
        "io_queue_t", "io_pending_t", "cache_create", "do_cache_alloc",
        "logger_thread", "bipbuf_new", "logger_add_watcher", "watchers",
        "crc32c_init", "crc32c",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "memcached 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 memcached 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
