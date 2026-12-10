# -*- coding: utf-8 -*-
"""RisingWave 特性清单的门禁测试。

十类门禁齐全：
1. T4-巨档按 T3 放宽，条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；
4. 同特性不重复骨架；5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；
6. 平均图数 2–6；7. ≥10 种骨架；8. 防串词（前序 10 项目 + materialize/flink
   流处理专属词，带语境，不误禁 streaming 通用术语）；
9. SYMBOLS 一次扫源码（源码不在本机跳过）；10. CORE 关键词表覆盖本项目真实机制。

防串分寸：Actor、Fragment、barrier、epoch、vnode、StateTable、Hummock、
mem_table、sstable、compaction、watermark、stream、chunk 这些在 RisingWave
里都有真实对应实体，一律不进禁用表；LSM/MemTable/SSTable/CompactionFilter 是
Hummock 自己的机制（state store 就是 LSM 形态），所以 leveldb 那组只禁它
真正没有的 MANIFEST/VersionEdit/WriteBatch/skiplist，带语境不误禁。
materialize 的 timely/differential dataflow、flink 的 JobManager/TaskManager
在本项目没有，才进附加禁用表。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import risingwave_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T4-巨档按 T3 放宽 70–110；低于 70 是漏了整块机制，高于 110 是在按函数切。"""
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


class TestRisingWaveCoreCoverage(unittest.TestCase):
    """流式数据库的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "流", "状态", "watermark", "并行", "执行", "存储",
        "Actor", "Fragment", "barrier", "epoch", "vnode",
        "StateTable", "Hummock", "shared buffer", "mem_table", "sstable",
        "compact", "SharedBuffer", "LocalHummockStorage", "flush",
        "commit", "post_yield_barrier", "Dispatch", "permit",
        "backpressure", "watermark", "Message", "StreamChunk", "Op",
        "物化", "Materialize", "change buffer", "conflict", "staging",
        "Join", "Agg", "Sink", "Source", "backfill", "recover",
        "PinnedVersion", "read_version", "Evict", "cache",
        "checkpoint", "PartialGraph", "collect", "issue",
        "VirtualNode", "chunk", "TTL",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 RisingWave 流处理核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目 + 同域 materialize/flink 专属词一律 FAIL，带语境，不误禁流处理通用术语。"""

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
    LEVELDB_ONLY = ["leveldb", "MANIFEST", "VersionEdit", "WriteBatch", "skiplist"]
    LMDB_ONLY = ["COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc"]
    VECTORCHORD_ONLY = ["vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["as_partition", "fabric", "as_record", "XDR", "sprig"]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "VACUUM", "MVCC", "TOAST", "pd_upper",
    ]
    # 本任务附加：同域流处理项目的专属词。RisingWave 自己实现 actor/barrier/state
    # table/hummock，不实现 timely/differential dataflow，也没有 JobManager/TaskManager。
    MATERIALIZE_ONLY = [
        "timely dataflow", "differential dataflow", "MaterializeInc",
        "mz_catalog", "DataflowBuilder",
    ]
    FLINK_ONLY = [
        "JobManager", "TaskManager", "RocksDBStateBackend", "KeyedStateBackend",
        "DataStream API", "CheckpointCoordinator", "operator state backend",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, MATERIALIZE_ONLY, FLINK_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与同域流处理串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 RisingWave 符号必须真实存在于源码。

    一次扫完 .rs（src/ 全量），源码不在本机时跳过，不让无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\stream\risingwave\src"

    # 核心函数、结构、字段与枚举：都由上面实读过的文件验证过。
    SYMBOLS = [
        # actor / 执行单元
        "ActorContext", "ActorContextRef", "initial_dispatch_num", "initial_upstream_actors",
        "vnode_count", "store_mem_usage", "on_compute_error", "Actor", "run_consumer",
        "is_stop", "spawn_blocking_drop_stream", "SubtaskHandle", "StreamConsumer",
        # barrier 对齐与合并
        "barrier_align", "AlignedMessage", "WatermarkLeft", "WatermarkRight",
        "barrier_align_duration", "DynamicReceivers", "blocked", "active",
        "buffered_watermarks", "handle_watermark", "check_watermark_heap",
        "remove_buffer", "add_upstreams_from", "remove_upstreams", "extend_active",
        "BufferedWatermarks", "StagedWatermarks", "first_buffered_watermarks",
        "other_buffered_watermarks", "MAX_STAGED_WATERMARKS_PER_INPUT", "push_with_cap",
        "align_barrier", "merge_barrier_align_duration", "expect_first_barrier_from_aligned_stream",
        # 消息与分发
        "MessageInner", "MessageBatchInner", "StreamChunk", "Op", "VirtualNode",
        "DispatchExecutor", "DispatcherImpl", "BroadcastDispatcher", "SimpleDispatcher",
        "RoundRobinDataDispatcher", "HashDataDispatcher", "hash_mapping",
        "ExpandedActorMapping", "dispatch_data", "dispatch_barriers", "dispatch_watermark",
        "compute_chunk", "DispatchOutputMapping", "apply_watermark", "broadcast_concurrent",
        "DispatcherBarriers", "DispatcherMessageBatch", "DispatcherId",
        # 背压
        "Permits", "MessageWithPermits", "add_permits", "acquire_permits", "close",
        "max_chunk_permits", "channel_with_metrics", "Sender", "Receiver", "try_recv",
        "LocalInput", "RemoteInput",
        # state table
        "StateTableInner", "StateTablePostCommit", "StateTable", "init_epoch",
        "get_row", "insert", "delete", "update", "update_watermark", "commit_inner",
        "commit_may_switch_consistent_op", "post_yield_barrier", "pending_watermark",
        "committed_watermark", "clean_watermark_index", "VnodeStatistics",
        "can_prune_range", "pruned_key_range", "iter_with_prefix_respecting_watermark",
        "flushed_snapshot_reader", "StateTableOpConsistencyLevel", "on_post_commit",
        "update_vnode_bitmap", "keyed_cache_may_stale", "get_pending_watermark",
        "get_committed_watermark", "write_chunk", "try_flush",
        # hummock 状态后端
        "StateStoreImpl", "HummockStateStore", "MemoryStateStore", "SledStateStore",
        "as_hummock", "HummockStorage", "LocalHummockStorage", "HummockEvent",
        "InitEpoch", "ImmToUploader", "SharedBufferValue", "SharedBufferBatch",
        "SharedBufferBatchOldValues", "into_forward_iter", "into_backward_iter",
        "PinnedVersion", "RecentVersions", "buffer_tracker", "write_limiter",
        "HummockReadEpoch", "HummockVersion", "SstableInfo", "flush", "seal_current_epoch",
        "mem_table_spill_threshold", "spill_offset", "is_replicated", "read_version",
        "ReadVersionTuple", "hummock_version_reader", "version_update_notifier_tx",
        "MemoryLimiter", "ChangeLogIterator", "TableChangeLogs", "TableWatermarksIndex",
        "CompactionFilter", "TtlCompactionFilter", "MultiCompactionFilter", "Compactor",
        "Xor8FilterBuilder", "TaskProgress", "ObjectIdManager", "SyncResult",
        # 物化视图 / 变更缓冲
        "MaterializeExecutor", "MaterializeStreamState", "NormalIngestion", "MergingData",
        "CleanUp", "CommitAndYieldBarrier", "RefreshEnd", "RefreshableMaterializeArgs",
        "staging_table", "progress_table", "refresh_start_prev_epoch", "is_refreshing",
        "init_refresh_progress", "MaterializeCache", "ManagedLruCache",
        "row_below_watermark", "handle_new", "ConflictBehavior", "Overwrite", "NoCheck",
        "ChangeBuffer", "InconsistencyBehavior", "apply_record", "apply_upsert_op_row",
        "into_records", "into_chunks", "checked_conflict_behaviors",
        "placeholder_column_indices", "version_column_indices",
        "may_update_depended_subscriptions", "has_more_downstream_fragments",
        "as_update_vnode_bitmap", "RefreshProgressTable", "RefreshProgressEntry",
        "current_pos", "is_completed", "processed_rows",
        # barrier worker / 恢复
        "LocalBarrierManager", "LocalBarrierEvent", "ReportActorCollected", "notify_failure",
        "subscribe_barrier", "PartialGraphState", "PartialGraphManagedBarrierState",
        "InflightActorState", "InflightActorStatus", "Issued", "AllCollected",
        "IssuedState", "ManagedBarrierStateInner", "epoch_barrier_state_map",
        "transform_to_issued", "issue_barrier", "pop_barrier_to_complete",
        "BarrierCompleteResult", "BarrierCompleteResponse", "InjectBarrierRequest",
        "streaming_control_stream", "StreamActorManager", "spawn_actor",
        "SuspendedPartialGraphState", "start_reset", "reset_partial_graphs",
        "CreateMviewProgressReporter", "BackfillState",
        # 算子
        "HashAggExecutor", "group_change_set", "intermediate_state_table",
        "distinct_dedup_tables", "AggStateStorage", "extreme_cache_size",
        "max_dirty_groups_heap_size", "emit_on_window_close", "SortBuffer",
        "watermark_sequence", "HashJoinExecutor", "JoinType", "AsOfJoinType",
        "TemporalJoinExecutor", "AppendOnlyDedupExecutor", "WatermarkFilterExecutor",
        "DynamicFilterExecutor", "HopWindowExecutor", "ChangeLogExecutor",
        "ChangeLogMode", "changelog_row_id_generator", "StreamChunkCompactor",
        "SinkExecutor", "SinkWriter", "LogStoreFactory", "should_compact_in_log_reader",
        "should_reorder_records", "drop_deletes_of_reinserted_keys", "force_append_only",
        "SourceBackfillExecutor", "BackfillStateTableHandler", "compare_kafka_offset",
        "SourceCachingUp", "Backfilling", "PauseControl", "backfill_pause",
        "backfill_resume", "SourceStateTableHandler", "StreamSourceCore",
        "SourceReaderEvent", "SplitProgress", "barrier_to_message_stream",
        "StateCache", "StateCacheFiller", "begin_syncing", "insert_unchecked",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "RisingWave 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".rs",):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 RisingWave 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
