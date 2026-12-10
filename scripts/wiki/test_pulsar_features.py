# -*- coding: utf-8 -*-
"""Pulsar 特性清单的门禁测试。

十类门禁齐全：
1. T3-大档条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；4. 同特性不重复骨架；
5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；6. 平均图数 2–6；
7. ≥10 种骨架；8. 防串词（前序 10 项目 + rabbitmq/artemis/redpanda/kafka
   专属词，全部带语境，不误禁 topic/partition/producer/consumer 等通用消息术语）；
9. SYMBOLS 一次扫源码（源码不在本机跳过）；10. CORE 关键词表覆盖本项目真实机制。

防串分寸：topic、partition、producer、consumer、broker、ack、message、queue、
subscription、offset 这类通用消息/存储术语在 Pulsar 里也有对应实体，一律不进
禁用表；只禁 rabbitmq 的 exchange/binding、artemis 的 ActiveMQ address-settings、
redpanda 的 seastar/raft group、kafka 的 consumer group/ISR/log segment 等专属名。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pulsar_features as F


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


class TestPulsarCoreCoverage(unittest.TestCase):
    """消息系统的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "topic", "partition", "BookKeeper", "ledger", "ManagedLedger", "ManagedCursor",
        "游标", "确认", "ack", "markDelete", "individualDeletedMessages", "PositionRangeSet",
        "分层存储", "offload", "去重", "dedup", "bundle", "namespace", "订阅", "subscription", "dispatcher",
        "producer", "consumer", "事务", "transaction", "compaction",
        "producer", "consumer", "事务", "transaction", "compaction",
        "entry", "fence", "缓存", "Cache", "retention", "trim", "send", "receive",
        "topicEpoch", "subscriptionName", "messageId", "sequenceId", "snapshot",
        "markDeletePosition", "readPosition", "metadata", "ownership",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 Pulsar 消息系统核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目 + 消息中间件邻居专属词一律 FAIL，带语境，不误禁通用消息术语。"""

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
        "LSM", "SSTable", "compaction filter", "MANIFEST", "VersionEdit",
        "bloom filter", "MemTable", "WriteBatch", "skiplist",
    ]
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc"]
    VECTORCHORD_ONLY = ["vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "fabric", "as_record", "XDR", "sprig"]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "XID", "VACUUM", "MVCC", "TOAST", "B-tree",
    ]
    # 本任务附加：消息中间件邻居的专属词。Pulsar 用 bundle/ledger/subscription，
    # 不实现 exchange/binding、ActiveMQ address-settings、seastar/raft、consumer group。
    RABBITMQ_ONLY = [
        "rabbitmq", "RabbitMQ", "AMQP", "direct exchange", "topic exchange",
        "binding key", "镜像队列", "basic.ack",
    ]
    ARTEMIS_ONLY = [
        "artemis", "Artemis", "ActiveMQ", "address-settings", "divert", "core bridge",
    ]
    REDPANDA_ONLY = [
        "redpanda", "Redpanda", "seastar", "Seastar", "raft group", "raft leader",
    ]
    KAFKA_ONLY = [
        "kafka", "Kafka", "consumer group", "__consumer_offsets", "log segment",
        "ISR", "high watermark", "broker rebalance",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, RABBITMQ_ONLY, ARTEMIS_ONLY,
        REDPANDA_ONLY, KAFKA_ONLY,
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
    """清单与理由里引用的 Pulsar 符号必须真实存在于源码。

    一次扫完 .java（pulsar-broker / managed-ledger / tiered-storage / pulsar-client
    / pulsar-common / pulsar-transaction），源码不在本机时跳过，不让无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\stream\pulsar"

    # 核心函数、结构、字段与异常名：都由上面实读过的文件验证过。
    SYMBOLS = [
        # broker 协议入口
        "handleLookup", "handleProducer", "handleSubscribe", "handleSend",
        "handleAck", "handleFlow", "buildProducerAndAddTopic", "PulsarCommandSenderImpl",
        "producerAccessMode", "recentlyClosedProducers", "ConcurrentLongHashMap",
        "messageAcked", "flowPermits", "isTransferring", "publishTxnMessage",
        # topic 加载与归属
        "getBrokerServiceUrlAsync", "getBundleAsync", "findBrokerServiceUrl",
        "searchForCandidateBroker", "selectLeastLoadedBroker", "acquireOwnershipOrRedirect",
        "tryAcquiringOwnership", "NamespaceBundles", "findBundle", "splitAndOwnBundle",
        "getSplitBoundary", "NamespaceBundleFactory", "handleOwnershipTakenOver",
        "createPersistentTopic0", "TopicLoadingContext", "topicLoadRequestSemaphore",
        "lookupRequestSemaphore", "multiLayerTopicsMap", "newTopicOwnershipChecker",
        "loadTopicsInBundle", "unloadServiceUnit", "getTopicPoliciesBypassSystemTopic",
        # producer / topic
        "addProducer", "incrementTopicEpoch", "topicEpoch", "hasExclusiveProducer",
        "waitingExclusiveProducers", "isProducersExceeded", "PublishContext",
        "publishMessage", "pendingWriteOps", "isExceedMaximumMessageSize",
        "isExceedMaximumDeliveryDelay", "addEntryInPublishOrder", "addComplete",
        "syncMaxReadPositionForNormalPublish", "observeReplicationBacklog",
        "checkMessageDeduplicationInfo", "replicatedSubscriptionsController",
        "readyToCreateNewLedger", "unfence", "checkBacklogQuotaExceeded",
        # managed ledger 写入
        "asyncAddEntry", "AddEntryHandover", "addEntryBatchingExecutor",
        "internalAsyncAddEntry", "pendingAddEntries", "OpAddEntry", "beforeAddEntry",
        "currentLedgerEntries", "currentLedgerSize", "currentLedgerIsFull",
        "setCloseWhenDone", "createNewOpAddEntryForNewLedger", "createComplete",
        "newLedgerCreationCallback", "asyncCreateLedger", "metadataMutex",
        "createNoRetainBuffer", "initiate", "initiateShadowWrite", "timeoutTriggered",
        "duplicateAndClose", "ManagedLedgerFencedException",
        "ManagedLedgerTerminatedException", "metadataSessionLost", "lastConfirmedEntry",
        "asyncDeleteLedger", "trimLedger", "MetaStoreImpl", "asyncUpdateLedgerIds",
        # entry cache / read
        "RangeEntryCacheImpl", "RangeCache", "newInserter", "copyEntry", "insert",
        "InflightReadsLimiter", "PendingReadsManager", "readAhead",
        "isCompleteRangeAnswer", "asyncReadEntriesByPosition", "expectedReadCount",
        "PageKey", "SLOT_MASK", "PAGE_SHIFT", "RangeCacheEntryWrapper", "getOrCreatePage",
        "getRange", "releaseUndeliveredEntry", "isOverlappingReadPending",
        "readEntriesIfNotPending", "invalidateLedger", "entryAdded",
        # cursor / ack
        "ManagedCursorImpl", "markDeletePosition", "individualDeletedMessages",
        "PositionRangeSet", "cursorLedger", "cursorLedgerStat", "managedCursorInfo",
        "pendingMarkDeleteOps", "lastActive", "cursorPropertiesLock", "markIdle",
        "duplicateNonDurableCursor", "asyncMarkDelete", "asyncDelete",
        "asyncReadEntriesWithSkip", "asyncReadEntriesOrWait", "asyncGetNthEntry",
        "asyncResetCursor", "recoverIndividualDeletedMessages", "getRollbackPosition",
        "recoveredCursor", "persistPositionMetaStore", "persistPositionToLedger",
        "asyncClearBacklog", "asyncSkipEntries", "MarkDeleteEntry",
        "IndividualDeletedEntries", "addOpenClosed", "removeAtMost", "cardinality",
        "forEachRawRange", "rangeBitmapMap", "dirtyLedgers", "maxRanges",
        "serializeToLongArray", "deserializeFromLongArray", "acknowledgeMessageAsync",
        "AckType", "AckCallback", "acknowledgeReplicatedSubscriptionMessage",
        "markDeletePositionMoveForward", "PersistentMessageExpiryMonitor",
        # dispatcher / consumer
        "PersistentDispatcherMultipleConsumers", "consumerList", "consumerSet",
        "totalAvailablePermits", "redeliveryMessages", "MessageRedeliveryController",
        "redeliveryTracker", "readMoreEntriesAsync", "readMoreEntries",
        "sendMessagesToConsumers", "dispatchMessagesThread", "assignor",
        "batchIndexesAcks", "getMessagesToReplayNow", "ReadType", "notifyChannelWritable",
        "PersistentDispatcherSingleActiveConsumer", "activeConsumer",
        "scheduleReadOnActiveConsumer", "notifyActiveConsumerChanged",
        "activeConsumerFailoverDelayTimeMillis", "reuseOrCreateDispatcher",
        "ConsumerImpl", "incomingMessages", "unAckedMessageTracker", "availablePermits",
        "messageReceived", "doProcessMessageChunk", "increaseAvailablePermits",
        "redeliverUnacknowledgedMessages", "BatchMessageIdImpl", "newAckSet",
        "batchReceivePolicy",
        # dedup / txn / delayed / compaction
        "MessageDeduplication", "MessageDupStatus", "isDuplicate", "isDuplicateNormal",
        "isDuplicateReplV1", "isDuplicateReplV2", "highestSequencedPushed",
        "highestSequencedPersisted", "ManagedLedgerReplayTask", "replayTask",
        "takeSnapshot", "snapshotInterval", "resetHighestSequenceIdPushed",
        "TopicTransactionBuffer", "PendingAckHandleImpl", "MLPendingAckStore",
        "MLTransactionMetadataStore", "MLTransactionLogImpl", "TxnLogBufferedWriter",
        "BucketDelayedDeliveryTracker", "ImmutableBucket", "SnapshotSegment",
        "DelayedIndex", "sharedBucketPriorityQueue", "immutableBucketMap",
        "recoverBucketSnapshotAsync", "asyncMergeBucketSnapshot", "bucketKey",
        "AbstractTwoPhaseCompactor", "phaseOne", "phaseTwo", "latestForKey",
        "PhaseOneResult", "rebatchMessage", "addToCompactedLedger", "extractKeyAndSize",
        # tiered storage
        "BlobStoreManagedLedgerOffloader", "streamingOffload", "OffloadSegmentInfoImpl",
        "offloadBuffer", "streamingBlockSize", "streamingOffloadLoop", "buildBlockAndUpload",
        "initiateMultipartUpload", "uploadMultipartPart", "completeMultipartUpload",
        "abortMultipartUpload", "OffloadIndexBlockV2Builder", "closeSegment",
        "asyncOffloadPrefix", "ownsLedgerData", "isAppendable", "ledgersToOffload",
        "firstUnoffloaded", "offloadMutex", "pendingTermination", "offloadContext",
        "BlobStoreBackedReadHandleImpl", "ReadTask", "indexedEntryIds",
        "getIndexedEntryIdCeiling", "seekToEntryOffset", "entryOffsetsCache",
        "handleUnexpectedEntryId", "maxTryTimes", "seekedAndTryTimes",
        "skipPreviousEntry", "getIndexEntryForEntry", "OffloadIndexEntry",
        # geo replication
        "PersistentReplicator", "InFlightTask", "replicateEntries", "readEntriesComplete",
        "producerQueueThreshold", "inFlightTasks", "requestReadProcessing",
        "rewindRequested", "GeoReplicationProducerImpl", "MSG_PROP_IS_REPL_MARKER",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "Pulsar 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".java",):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 Pulsar 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
