# -*- coding: utf-8 -*-
"""Flink 特性清单的门禁测试。

十类门禁齐全：
1. T5-超巨档条目 70–110（按 T3 放宽）；2. 无 0 图；3. 骨架全在 VIZ_KINDS；
4. 同特性不重复骨架；5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；
6. 平均图数 2–6；7. ≥10 种骨架；8. 防串词（前序 10 项目 + risingwave/materialize
   专属词，全部带语境，不误禁 checkpoint/barrier/watermark/state 等通用流处理术语）；
9. SYMBOLS 一次扫源码（源码不在本机跳过）；10. CORE 关键词表覆盖本项目真实机制。

防串分寸：checkpoint、barrier、watermark、state、operator、source、sink、window、
timer、key、partition、network、schedule 这些词在 Flink 里都有对应实体，一律不进
禁用表；只禁 risingwave 的 Hummock/GlobalBarrierManager/BarrierInner 与 materialize
的 mz_now/durable catalog/timely dataflow 等专属名，它们不是 Flink 的机制。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import flink_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T5-超巨按 T3 放宽目标 70–110 页；低于 70 漏机制，高于 110 按函数切。"""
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


class TestFlinkCoreCoverage(unittest.TestCase):
    """流批一体、checkpoint、状态、watermark、网络、调度的核心机制必须在。"""

    CORE = [
        "流", "批", "checkpoint", "CheckpointCoordinator", "CheckpointBarrier",
        "CheckpointOptions", "PendingCheckpoint", "CompletedCheckpoint",
        "barrier", "对齐", "状态", "状态后端", "StateBackend", "键组", "KeyGroup",
        "RocksDB", "Changelog", "watermark", "Watermark", "定时器", "窗口",
        "CreditBased", "InputGate", "ResultPartition",
        "ChannelStateWriter", "operatorChain", "mailbox", "调度", "Scheduler",
        "ExecutionGraph", "ExecutionFailureHandler", "slot", "恢复", "savepoint",
        "超时", "背压", "TaskManager", "JobManager", "StreamTask", "OperatorChain",
        "mail", "ack", "偏移",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_核心机制都被覆盖(self):
        text = self._text()
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 Flink 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目 + risingwave/materialize 专属词一律 FAIL，带语境，不误禁通用流处理术语。"""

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
    # 本任务附加：同域的 risingwave / materialize 专属词。Flink 自己实现 checkpoint
    # barrier、状态后端与 watermark，不实现 Hummock 存储、GlobalBarrierManager
    # 调度、timely/differential dataflow 与 durable catalog。
    RISINGWAVE_ONLY = [
        "risingwave", "RisingWave", "Hummock", "HummockStateStore",
        "HummockSnapshot", "GlobalBarrierManager", "LocalBarrierManager",
        "BarrierInner", "StreamFragmenter", "StreamGraphFormatter",
        "HummockSnapshotManager", "MetaStoreConfig",
    ]
    MATERIALIZE_ONLY = [
        "Materialize", "mz_now", "mz_catalog", "mz_timestamp",
        "durable catalog", "timely dataflow", "differential dataflow",
        "TimelyWorker", "ComputeInstance", "CatalogInstantiationContext",
        "ClusterReplica", "DataflowCommand", "MzNow",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, RISINGWAVE_ONLY, MATERIALIZE_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与流处理邻居串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 Flink 符号必须真实存在于源码。

    一次扫完 .java（flink-runtime / flink-core / flink-core-api / flink-streaming-java
    / flink-state-backends），源码不在本机时跳过，不让无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\stream\flink"

    # 核心函数、结构、字段与枚举名：都由上面实读过的文件验证过。
    SYMBOLS = [
        # 协调器：触发与提交
        "triggerCheckpoint", "startTriggeringCheckpoint", "preCheckGlobalState",
        "checkpointPlanCalculator", "checkpointIdCounter", "createPendingCheckpoint",
        "initializeCheckpointLocation", "snapshotMasterState", "receiveAcknowledgeMessage",
        "completePendingCheckpoint", "PendingCheckpoint", "pendingCheckpoints",
        "abortPendingCheckpoints", "CheckpointCanceller", "CHECKPOINT_EXPIRED",
        "sendAcknowledgeMessages", "dropSubsumedCheckpoints", "scheduleTriggerRequest",
        "CheckpointTriggerRequest", "isFullyAcknowledged", "CheckpointFailureManager",
        "handleCheckpointSuccess", "handleCheckpointException", "checkFailureAgainstCounter",
        "finalizeCheckpoint", "sharedStateRegistry",
        # pending 与计划
        "acknowledgeTask", "notYetAcknowledgedTasks", "acknowledgedTasks",
        "TaskAcknowledgeResult", "numAcknowledgedTasks", "getTasksToTrigger",
        "getTasksToWaitFor", "getTasksToCommitTo", "CheckpointPlan",
        # checkpoint 选项与 barrier
        "CheckpointOptions", "AlignmentType", "AT_LEAST_ONCE", "UNALIGNED",
        "FORCED_ALIGNED", "needsChannelState", "withUnalignedSupported", "toUnaligned",
        "getAlignedCheckpointTimeout", "CheckpointBarrier", "withOptions", "asUnaligned",
        "isCheckpoint", "getCheckpointOptions", "CHECKPOINT_BARRIER_EVENT",
        "serializeCheckpointBarrier", "deserializeCheckpointBarrier", "encodeSavepointType",
        "decodeSavepointType", "RecoveryCheckpointBarrier", "CANCEL_CHECKPOINT_MARKER_EVENT",
        # 对齐处理器
        "CheckpointBarrierHandler", "SingleCheckpointBarrierHandler",
        "WaitingForFirstBarrier", "CollectingBarriers", "AlternatingCollectingBarriers",
        "AlternatingWaitingForFirstBarrier", "processBarrier", "alignedChannels",
        "allBarriersReceivedFuture", "markCheckpointAlignedAndTransformState",
        "currentCheckpointId", "targetChannelCount", "checkNewCheckpoint", "notifyCheckpoint",
        "markAlignmentStart", "markAlignmentEnd", "addProcessedBytes",
        "startAlignmentCheckpointId", "OUTSIDE_OF_ALIGNMENT", "CheckpointedInputGate",
        "processPriorityEvents", "handleEvent", "hasPriorityEvent", "UpstreamRecoveryTracker",
        # task 侧快照
        "triggerCheckpointAsync", "triggerCheckpointAsyncInMailbox",
        "triggerUnfinishedChannelsCheckpoint", "performCheckpoint", "declineCheckpoint",
        "notifyCheckpointCompleteAsync", "checkForcedFullSnapshotSupport", "isSynchronous",
        "checkpointState", "takeSnapshotSync", "CachingCheckpointStorageWorkerView",
        "initInputsCheckpoint", "checkAndClearAbortedStatus", "prepareSnapshotPreBarrier",
        "registerAlignmentTimer", "finishAndReportAsync", "fileMergingSnapshotManager",
        "lastCheckpointId", "notifyCheckpointSubsumed", "waitForPendingCheckpoints",
        "ChannelStateWriter", "OperatorChain", "StreamTask",
        # 状态后端与键组
        "StateBackend", "createKeyedStateBackend", "createOperatorStateBackend",
        "supportsNoClaimRestoreMode", "supportsSavepointFormat", "useManagedMemory",
        "HashMapStateBackend", "HeapKeyedStateBackend", "DefaultOperatorStateBackend",
        "KeyGroupRangeAssignment", "computeKeyGroupForKeyHash", "assignToKeyGroup",
        "computeKeyGroupRangeForOperatorIndex", "computeOperatorIndexForKeyGroup",
        "UPPER_BOUND_MAX_PARALLELISM", "KeyGroupRangeOffsets", "getKeyGroupOffset",
        "setKeyGroupOffset", "KeyGroupsStateHandle", "groupRangeOffsets", "SnapshotResult",
        "StateTable", "InternalKeyContext",
        # RocksDB / changelog / 批后端
        "RocksDBSnapshotStrategyBase", "syncPrepareResources", "takeDBNativeCheckpoint",
        "PreviousSnapshot", "prepareLocalSnapshotDirectory", "NativeRocksDBSnapshotResources",
        "materializeMetaData", "IncrementalRemoteKeyedStateHandle",
        "ChangelogKeyedStateBackend", "ChangelogSnapshotState", "ChangelogTruncateHelper",
        "ChangelogStateBackendHandle", "materializationID", "lastConfirmedMaterializationId",
        "BatchExecutionKeyedStateBackend", "BatchExecutionStateBackend",
        "NonCheckpointingStorageAccess", "BatchExecutionInternalTimeService",
        "BatchExecutionInternalPriorityQueueSet",
        # watermark / 事件时间
        "BoundedOutOfOrdernessWatermarks", "maxTimestamp", "outOfOrdernessMillis",
        "onPeriodicEmit", "WatermarkStrategy", "forBoundedOutOfOrderness",
        "WatermarkOutputMultiplexer", "CombinedWatermarkStatus", "ImmediateOutput",
        "DeferredOutput", "updateCombinedWatermark", "StatusWatermarkValve",
        "alignedSubpartitionStatuses", "inputWatermark", "inputWatermarkStatus",
        "findAndOutputNewMinWatermarkAcrossAlignedSubpartitions", "lastOutputWatermark",
        "lastOutputWatermarkStatus", "markWatermarkUnaligned",
        "findAndOutputMaxWatermarkAcrossAllSubpartitions", "SubpartitionStatus",
        "InternalWatermark", "InternalTimerServiceImpl", "processingTimeTimersQueue",
        "eventTimeTimersQueue", "advanceWatermark", "TimerHeapInternalTimer",
        "onProcessingTime", "WatermarkGauge", "WatermarkAlignmentParams",
        # 网络栈与 credit
        "CreditBasedPartitionRequestClientHandler", "writeAndFlushNextMessageIfPossible",
        "RemoteInputChannel", "initialCredit", "unannouncedCredit", "notifyCreditAvailable",
        "notifyBufferAvailable", "onBuffer", "checkpointStarted", "checkpointStopped",
        "resumeConsumption", "insertRecoveryCheckpointBarrierIfInRecovery", "receivedBuffers",
        "SingleInputGate", "inputChannelsWithData", "enqueuedInputChannelsWithData",
        "channelsWithEndOfPartitionEvents", "PrioritizedDeque", "BufferManager",
        "requestFloatingBuffers", "releaseFloatingBuffers", "ResultPartitionType",
        "PIPELINED", "BLOCKING", "PIPELINED_BOUNDED", "HYBRID_FULL", "HYBRID_SELECTIVE",
        "mustBePipelinedConsumed", "canBePipelinedConsumed",
        "isBlockingOrBlockingPersistentResultPartition", "ResultPartition",
        "createSubpartitionView", "notifyEndOfData", "NettyShuffleEnvironment",
        "NetworkBufferPool", "ConnectionManager", "createInputGates",
        "createResultPartitionWriters",
        # 调度与故障转移
        "DefaultScheduler", "startSchedulingInternal", "onTaskFailed", "handleTaskFailure",
        "recordTaskFailure", "maybeRestartTasks", "restartTasksWithDelay",
        "stopReserveAllocation", "cancelAllPendingSlotRequestsForVertex", "onTaskFinished",
        "ExecutionFailureHandler", "getFailureHandlingResult", "getGlobalFailureHandlingResult",
        "failoverStrategy", "restartBackoffTimeStrategy", "isUnrecoverableError",
        "FailureHandlingResult", "restartable", "unrecoverable",
        "ExecutionVertexVersioner", "recordVertexModifications", "AdaptiveScheduler",
        "transitionToState", "goToRestarting", "goToWaitingForResources",
        "goToCreatingExecutionGraph", "CreatingExecutionGraph", "determineParallelism",
        "tryToAssignSlots", "DefaultExecutionGraphFactory",
        "tryRestoreExecutionGraphFromSavepoint", "Task", "transitionState", "doRun",
        "ExecutionState", "DEPLOYING", "INITIALIZING", "RUNNING", "taskStateManager",
        "FailureEnricherUtils", "StandaloneCompletedCheckpointStore",
        "StreamOneInputProcessor", "StreamInputProcessor", "InputProcessorUtil",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "Flink 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 Flink 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
