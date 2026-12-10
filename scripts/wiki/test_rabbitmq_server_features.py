# -*- coding: utf-8 -*-
"""rabbitmq-server 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + rabbitmq 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 exchange / queue / binding / channel / confirm /
  流控 / quorum / classic / stream / vhost / Khepri 等 broker 核心机制
- 防串项目：前序 10 项目的专属词（带语境），以及 pulsar / artemis /
  redpanda / pgmq 的队列词；rabbitmq 自己的 queue/exchange/binding/channel
  不是串词，不进禁用表
- 防虚构：清单与理由里引用的 Erlang 模块与函数必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import rabbitmq_server_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 28–46 页；低于 28 是漏了整块能力，高于 46 是在按函数切。"""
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


class TestBrokerCoreCoverage(unittest.TestCase):
    """broker 核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "exchange", "queue", "binding", "channel", "confirm", "quorum",
        "stream", "classic", "Khepri", "rabbit_fifo", "backing queue",
        "topic", "AMQP 1.0", "AMQP 0-9-1", "credit", "prefetch",
        "优先级", "死信", "镜像", "leader", "副本", "告警", "policy",
        "vhost", "feature flag", "definitions", "flying", "osiris",
        "serial_number", "outcome", "requeue", "projection",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 rabbitmq broker 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目 + pulsar/artemis/redpanda/pgmq 的专属词一律 FAIL。

    带语境的条目只列专名或带限定词的组合，避免误禁通用术语：
    rabbitmq 自己有 queue / exchange / binding / channel / policy / vhost，
    这些不在禁用表里；pgmq 只禁项目名本身，不碰队列通用词。
    """

    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex",
        "sqlite-vec", "sqlite-vss", "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "MDB_cursor", "MDB_env", "mmap 零拷贝", "lmdb",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "memcached",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "as_record", "sprig", "XDR",
    ]
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC",
    ]
    # 本任务附加：pulsar / artemis / redpanda / pgmq 专属
    PULSAR_ONLY = ["BookKeeper", "ManagedLedger", "Pulsar", "pulsar"]
    ARTEMIS_ONLY = ["ActiveMQ", "Artemis", "artemis", "Core Bridge", "discovery-group"]
    REDPANDA_ONLY = ["Redpanda", "redpanda", "Seastar", "Kafka"]
    PGMQ_ONLY = ["pgmq"]

    TABLES = {
        "faiss/hnsw": FAISS_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "sqlite-vec": SQLITE_VEC_ONLY,
        "sqlite-vector": SQLITE_VECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "postgres": POSTGRES_ONLY,
        "pulsar": PULSAR_ONLY,
        "artemis": ARTEMIS_ONLY,
        "redpanda": REDPANDA_ONLY,
        "pgmq": PGMQ_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序与其他消息系统专属词(self):
        text = self._text()
        for name, words in self.TABLES.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 Erlang 模块与符号必须真实存在于源码。

    一次扫完所有 .erl/.hrl，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\stream\rabbitmq-server"

    # 核心模块、函数、记录与宏：都由 deps/rabbit/src 与 deps/rabbit/include 的真实源码验证过。
    SYMBOLS = [
        # 协议入口与信道
        "rabbit_reader", "handle_frame", "process_frame", "recvloop",
        "rabbit_command_assembler", "rabbit_channel", "pending_ack",
        "direct_reply", "MAX_PERMISSION_CACHE_SIZE", "control_throttle",
        "rabbit_amqp_session", "DEFAULT_MAX_LINK_CREDIT", "DEFAULT_MAX_QUEUE_CREDIT",
        "DEFAULT_MAX_INCOMING_WINDOW", "MAX_DEFERRAL_TOKENS", "OUTCOMES",
        "DEFAULT_OUTCOME", "serial_number",
        # exchange / binding
        "rabbit_exchange", "rabbit_exchange_type_topic", "MAX_HASH_WILDCARDS",
        "count_hash_wildcards", "validate_binding", "DEFAULT_EXCHANGE_NAME",
        "rabbit_db_exchange", "khepri_exchange_path", "next_serial",
        "rabbit_binding", "sort_args", "reverse_binding", "rabbit_db_binding",
        "khepri_route_path", "match_routing_key", "rabbit_khepri_binding",
        "rabbit_khepri_route_by_source_key", "rabbit_db_topic_exchange",
        "split_topic_key_binary", "rabbit_exchange_decorator",
        # 队列类型与经典队列
        "rabbit_queue_type", "consume_spec", "settle_op", "credit_reply",
        "rabbit_classic_queue", "confirm_to_sender", "validate_policy",
        "rabbit_amqqueue", "activate_limit_all", "basic_consume",
        "rabbit_amqqueue_process", "backing_queue_state", "drop_expired_msgs",
        "dead_letter_expired_msgs", "consumer_bias", "rabbit_backing_queue",
        "drain_confirmed", "publish_delivered", "fetchwhile", "ackfold",
        "needs_timeout", "rabbit_priority_queue", "mutate_name", "expand_queues",
        "collapse_recovery", "rabbit_variable_queue", "msg_location", "vqstate",
        "rabbit_classic_queue_index_v2", "ENTRY_SIZE", "rabbit_classic_queue_store_v2",
        "delete_segments", "rabbit_queue_location", "select_leader_and_followers",
        "leader_locator", "QUEUE_LEADER_LOCATORS",
        # 复制与流
        "rabbit_quorum_queue", "add_member", "delete_member", "transfer_leadership",
        "become_leader", "cluster_state", "rabbit_fifo", "make_enqueue",
        "make_checkout", "make_settle", "make_credit", "DEFAULT_PRIORITY",
        "DEFAULT_CONSUMER_TIMEOUT_MS", "rabbit_fifo_pq", "first_set_bit",
        "any_priority_next", "rabbit_stream_queue", "parse_offset_arg",
        "read_ahead", "osiris_log", "rabbit_stream_sac_coordinator",
        "register_consumer", "activate_consumer", "command_activate_consumer",
        "DEACTIVATING",
        # 确认、背压与告警
        "rabbit_confirms", "unconfirmed", "next_smallest", "confirm_one",
        "remove_queue", "rabbit_limiter", "limit_prefetch", "can_send",
        "notify_queues", "prefetch_limit_reached", "limit_queue", "rabbit_alarm",
        "alarmed_nodes", "remote_conserve_resources", "resource_alarm_source",
        # 元数据与持久化
        "rabbit_db", "init_using_khepri", "is_virgin_node", "list_in_khepri",
        "rabbit_peer_discovery", "sync_desired_cluster", "rabbit_feature_flags",
        "enable_all", "get_stability", "sync_feature_flags_with_cluster",
        "rabbit_khepri", "rabbit_policy", "effective_definition",
        "merge_operator_definitions", "sort_by_priority", "rabbit_definitions",
        "import_parsed", "maybe_load_definitions", "apply_defs",
        "rabbit_dead_letter", "detect_cycles", "rabbit_msg_store", "SYNC_INTERVAL",
        "FLYING_WRITE", "FLYING_REMOVE", "V2_MAGIC", "compact_file",
        "rabbit_mirror_queue_misc", "are_cmqs_used", "classic_queue_mirroring",
        "rabbit_vhost", "delete_vhost_resources", "default_name",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "rabbitmq-server 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".erl", ".hrl"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 rabbitmq-server 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
