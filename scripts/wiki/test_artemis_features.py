# -*- coding: utf-8 -*-
"""Artemis 特性清单的门禁（wiki v2）。

十类门禁齐全：
1. T3-大档条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；4. 同特性不重复骨架；
5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；6. 平均图数 2–6；
7. ≥10 种骨架；8. 防串词（前序 10 项目 + pulsar/rabbitmq/redpanda 专属词，带语境）；
9. SYMBOLS 一次扫源码（源码不在本机跳过）；10. CORE 关键词表覆盖 Artemis 核心机制。

防串分寸：address / queue / binding / divert / broker 是 Artemis 自己的核心词，
不进禁用表；AMQP / MQTT / STOMP / OpenWire 是 Artemis 真实支持的协议，也不禁。
只禁 pulsar 的 ledger/bookkeeper/ManagedCursor、rabbitmq 的 exchange/binding key、
redpanda 的 seastar/raft group 这种不属于 Artemis 的专属名。leveldb 的 bloom
改为带语境的「bloom filter」，避免误禁通用词。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import artemis_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大档目标 70–110 页；低于 70 是漏了整块机制，高于 110 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 110, f"{n} 条，可能按函数切了")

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


class TestArtemisCoreCoverage(unittest.TestCase):
    """Artemis 消息代理的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "address", "AddressInfo", "AddressManager", "queue", "QueueImpl", "QueueConfiguration",
        "binding", "BindingsImpl", "PostOffice", "route", "RoutingType", "ANYCAST", "MULTICAST",
        "MessageReference", "addTail", "deliver", "acknowledge", "AckReason", "持久化",
        "journal", "JournalImpl", "appendAddRecord", "compact", "StorageManager", "storeMessage",
        "storeReference", "storeAcknowledge", "paging", "PagingStore", "depage", "AddressSettings",
        "addressFullMessagePolicy", "Page", "transaction", "commit", "rollback", "集群",
        "ClusterManager", "ClusterConnection", "Bridge", "topology", "nodeUP", "replication",
        "ReplicationManager", "backup", "divert", "DivertImpl", "filter", "FilterImpl",
        "消费者", "ServerConsumerImpl", "ClientConsumerImpl", "credits", "flow control", "flowControl",
        "协议", "AMQP", "Proton", "MQTT", "STOMP", "OpenWire", "ProtocolManager",
        "ActiveMQServer", "ServerSession", "scheduled", "ScheduledDeliveryHandler",
        "redistribution", "GroupingHandler", "last value", "exclusive", "DLQ", "DLA", "expiry",
        "large message", "duplicate detection", "wildcard", "FQQN", "management",
        "decDelivering", "JournalCompactor", "copiedSubscriptionMap", "callActivateCallbacks",
        "eventUID", "stripTrailingUUID", "queuePrefetch",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 Artemis 消息代理核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目专属词 + 消息邻居专属词一律 FAIL，带语境，不误禁通用代理术语。"""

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
    SQLITE_VECTOR_ONLY = ["TurboQuant", "BFloat16", "qtype", "SIMD 全扫描"]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom filter", "MemTable", "WriteBatch", "skiplist",
    ]
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc"]
    VECTORCHORD_ONLY = ["vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "fabric", "as_record", "XDR", "sprig"]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "XID", "VACUUM", "MVCC", "TOAST", "B-tree",
    ]
    # 本任务附加：消息中间件邻居的专属词。Artemis 用 address/queue/binding，
    # 不实现 Pulsar 的 ledger/bookkeeper、RabbitMQ 的 exchange/binding key、
    # Redpanda 的 seastar/raft group，串进来就是串词。
    PULSAR_ONLY = [
        "pulsar", "Pulsar", "BookKeeper", "bookkeeper", "ledger", "ManagedCursor",
        "markDeletePosition", "offloadPrefix", "namespace bundle",
    ]
    RABBITMQ_ONLY = [
        "rabbitmq", "RabbitMQ", "direct exchange", "topic exchange",
        "binding key", "镜像队列", "basic.ack",
    ]
    REDPANDA_ONLY = ["redpanda", "Redpanda", "seastar", "Seastar", "raft group", "raft leader"]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, PULSAR_ONLY, RABBITMQ_ONLY, REDPANDA_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与消息邻居串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 Artemis 符号必须真实存在于源码。

    一次扫完 .java（artemis-server / artemis-journal / artemis-core-client /
    artemis-protocols / artemis-commons），源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\stream\artemis"

    SYMBOLS = [
        # 地址、队列、绑定与路由
        "ActiveMQServerImpl", "createQueue", "createSharedQueue", "addAddressInfo",
        "updateAddressInfo", "AddressInfo", "AddressManager", "BindingsImpl", "addBinding",
        "removeBindingByUniqueName", "simpleRouting", "getNextBinding", "routeToExclusiveBindings",
        "routeUsingStrictOrdering", "redistribute", "CopyOnWriteBindings", "QueueConfiguration",
        "SimpleString", "RoutingType", "MessageLoadBalancingType", "DivertImpl", "DivertBinding",
        "FilterImpl", "createFilter", "AddressSettings", "MessageReferenceImpl",
        # PostOffice 路由/入队
        "PostOfficeImpl", "processRoute", "processReference", "processRouteToDurableQueues",
        "storeDurableReference", "checkDuplicateID", "maybeSendToDLA", "RoutingContextImpl",
        "DuplicateIDCache", "AddOperation", "RefsOperation", "AckReason", "groupingHandler",
        # 队列内状态机
        "QueueImpl", "addTail", "addHead", "reload", "acknowledge", "deliverAsync",
        "flushIntermediateReferences", "checkRedelivery", "internalAddRedistributor",
        "checkExpired", "getGroupConsumer", "ScheduledDeliveryHandlerImpl", "HandleStatus",
        "SlowConsumerReaperRunnable", "DelayedAddRedistributor", "intermediateMessageReferences",
        "messageReferences", "queueMemorySize", "exclusiveConsumer",
        # 消费者与会话
        "ServerConsumerImpl", "individualAcknowledge", "promptDelivery", "ServerSessionImpl",
        "ClientConsumerImpl", "receive", "flowControl", "sendCredits", "ClientProducerImpl",
        "ClientSessionFactoryInternal", "ServerLocatorImpl",
        # 分页
        "PagingStoreImpl", "PagingManagerImpl", "startPaging", "stopPaging", "checkMemory",
        "depage", "usePage", "PageCache", "Page", "PageTimedWriter", "PageSubscriptionImpl",
        "PageSubscriptionCounterImpl", "PageCounterRebuildManager", "AddressFullMessagePolicy",
        # 日志与持久化
        "JournalImpl", "JournalBase", "appendAddRecord", "appendUpdateRecord",
        "appendDeleteRecord", "compact", "JournalCompactor", "JournalStorageManager",
        "AbstractJournalStorageManager", "addToPage", "storeMessage", "storeReference",
        "storeAcknowledge", "updateScheduledDeliveryTime", "afterCompleteOperations",
        "LargeServerMessageImpl", "TransactionImpl", "IOCallback",
        # 集群、桥接与 HA
        "ClusterManager", "deployClusterConnection", "ClusterConnectionImpl", "nodeAnnounced",
        "nodeUP", "Topology", "TopologyMemberImpl", "TopologyScanner", "BridgeImpl",
        "ClusterConnectionBridge", "ReplicationManager", "sendReplicatePacket", "syncJournalFile",
        "syncPages", "BackupManager", "ScaleDownHandler", "FederationManager", "NodeManager",
        # 协议桥接
        "ProtonProtocolManager", "AMQPMessage", "ProtonServerReceiverContext", "actualDelivery",
        "deduceRoutingType", "MQTTProtocolHandler", "handlePublish", "handleSubscribe",
        "StompProtocolManager", "StompConnection", "AMQPSessionCallback", "AbstractProtocolManager",
        # 运维与配置
        "ManagementServiceImpl", "AddressQueueReaper", "ExpiryReaper", "WildcardConfiguration",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "Artemis 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".java":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 Artemis 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
