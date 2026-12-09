# -*- coding: utf-8 -*-
"""pgmq 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + pgmq 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖队列表、send/read/delete/archive、可见性超时、ack、
  并发读取、FIFO 分组、分区归档、通知节流、topic 路由、Rust 客户端与迁移
- 防串项目：前序 10 项目的专属词，以及 rabbitmq / pulsar 的 queue/exchange
  专属词（带语境，不误禁 pgmq 自己的 topic / binding / routing_key）
- 防虚构：清单与理由里引用的 pgmq 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pgmq_features as F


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


class TestQueueCoreCoverage(unittest.TestCase):
    """PG 队列核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "队列", "消息", "可见性超时", "vt", "read_ct", "ack", "分区", "归档",
        "并发读取", "meta", "send", "read", "delete", "archive", "headers",
        "JSONB", "SKIP LOCKED", "set_vt", "pop", "send_batch", "read_grouped",
        "read_grouped_rr", "x-pgmq-group", "pg_partman", "partition_interval",
        "retention_interval", "premake", "topic", "bind_topic", "send_topic",
        "routing_key", "notify", "节流", "迁移", "Queue", "impl_queue",
        "Duration", "QueueName", "metrics", "list_queues", "drop_queue",
        "create_unlogged",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pgmq 队列核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + rabbitmq/pulsar 专属词一律 FAIL。

    pgmq 自己有 topic / binding / routing_key / 队列，这些不在禁用表里；
    带语境的词（quorum queue / managed ledger 等）只在那些语境下禁。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "mdb_page",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "XID", "VACUUM", "MVCC",
        "TOAST", "B-tree",
        # pg_class 与 WAL 故意不禁：metrics 真的读 reltuples（在 pg_class 上），
        # create_unlogged 的文档真的解释 WAL；这两处是源码事实而非串词。
    ]
    # 本任务附加：rabbitmq / pulsar 的 queue/exchange 专属词，带语境。
    RABBITMQ_ONLY = [
        "rabbitmq", "AMQP", "amqp", "vhost", "exchange", "mirrored queue",
        "quorum queue", "classic queue", "queue declare", "rabbit",
    ]
    PULSAR_ONLY = [
        "pulsar", "bookkeeper", "managed ledger", "ledger", "broker",
        "producer", "consumer", "cursor", "subscription", "backlog",
        "dispatcher", "tiered storage", "zookeeper",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, RABBITMQ_ONLY, PULSAR_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与消息中间件串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pgmq 符号必须真实存在于源码。

    一次扫完 .sql/.rs，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pgmq"

    # 核心函数、表、列、Rust 类型与常量：都由 pgmq.sql 与 pgmq-rs/src 真实源码验证过。
    SYMBOLS = [
        # 表 / 类型 / 元数据
        "pgmq.meta", "notify_insert_throttle", "topic_bindings",
        "message_record", "queue_record", "metrics_result",
        "is_partitioned", "is_unlogged", "msg_id", "read_ct",
        "enqueued_at", "last_read_at", "archived_at", "vt", "headers",
        "compiled_regex", "throttle_interval_ms", "last_notified_at",
        # 建队与命名
        "acquire_queue_lock", "pg_advisory_xact_lock", "hashtext",
        "format_table_name", "validate_queue_name", "create_non_partitioned",
        "create_unlogged", "create_partitioned", "_create_partitioned",
        "create_fifo_index", "_create_fifo_index_if_not_exists",
        "create_fifo_indexes_all", "to_regclass", "archived_at_idx_",
        "drop_queue", "purge_queue", "detach_archive", "list_queues",
        "MAX_PGMQ_QUEUE_LEN", "check_queue_name", "QueueName",
        # 入队
        "send_batch", "_validate_batch_params", "_send_batch", "unnest",
        "make_interval", "clock_timestamp",
        # 出队与可见性
        "read_with_poll", "set_vt", "pop", "read_grouped",
        "read_grouped_head", "read_grouped_rr", "read_grouped_with_poll",
        "read_grouped_head_with_poll", "read_grouped_rr_with_poll",
        "pg_try_advisory_xact_lock", "x-pgmq-group", "_default_fifo_group",
        "GIN", "metrics", "metrics_all", "queue_visible_length",
        "default_partition_length", "reltuples",
        # 分区与归档
        "_get_partition_col", "_get_pg_partman_schema", "_extension_exists",
        "_ensure_pg_partman_installed", "_get_pg_partman_major_version",
        "create_parent", "part_config", "retention_keep_table",
        "automatic_maintenance", "convert_archive_partitioned",
        "_convert_archive_partitioned", "including all", "archive", "delete",
        # 通知与路由
        "notify_queue_listeners", "enable_notify_insert", "disable_notify_insert",
        "update_notify_insert", "list_notify_insert_throttles", "PG_NOTIFY",
        "TG_ARGV", "validate_routing_key", "validate_topic_pattern",
        "bind_topic", "unbind_topic", "test_routing", "list_topic_bindings",
        "send_topic", "send_batch_topic",
        # Rust 客户端与类型
        "Queue", "QueueTransaction", "PGMQueueExt", "impl_queue",
        "identity_macro", "transform_result_async", "new_with_pool",
        "Message", "PGMQueueMeta", "QueueMetrics", "SendBatchTopicRow",
        "ListTopicBindingsRow", "ListNotifyInsertThrottlesRow",
        "VisibilityTimeoutOffset", "InsertNotificationThrottleInterval",
        "PollTimeout", "PollInterval", "EMPTY_HEADERS", "VT_DEFAULT",
        "READ_LIMIT_DEFAULT", "POLL_TIMEOUT_DEFAULT", "POLL_INTERVAL_DEFAULT",
        "QUEUE_PREFIX", "ARCHIVE_PREFIX", "PGMQ_SCHEMA", "Duration",
        "PhantomData", "Milliseconds", "Seconds", "Unit", "serialize_list",
        "serialize_optional_list", "queue_name_to_insert_notification_channel_name",
        # 安装 / 迁移
        "__pgmq_migrations", "AppliedMigration", "init_lock",
        "ADVISORY_LOCK_KEY", "Version", "ParsedScriptName", "MigrationScript",
        "ScriptFetcher", "INIT_SCRIPT_NAME", "install_sql",
        "install_sql_from_embedded", "get_version_from_extension_config",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pgmq 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".sql", ".rs"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pgmq 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
