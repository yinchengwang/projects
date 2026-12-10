# -*- coding: utf-8 -*-
"""Materialize 特性清单的门禁测试。

十类门禁齐全：
1. T4-巨档按 T3 放宽，条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；
4. 同特性不重复骨架；5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；
6. 平均图数 2–6；7. ≥10 种骨架；8. 防串词（前序 10 项目 + risingwave/flink
   流处理专属词，带语境，不误禁 collection/timestamp/compaction/watermark
   这些 Materialize 自己也有的通用词）；9. SYMBOLS 一次扫源码（源码不在本机跳过）；
10. CORE 关键词表覆盖增量视图维护的真实机制。

防串分寸：collection、timestamp、frontier、upper、since、compaction、barrier、
watermark 这类词在 Materialize 源码里都有对应实体，一律不进禁用表；只禁
risingwave 的 hummock/StateTable 与 flink 的 JobManager/DataStream 等专属名，
以及前序十个项目的类名/结构名。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import materialize_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T4 按 T3 放宽 70–110；低于 70 是漏了整块机制，高于 110 是在按函数切。"""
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


class TestMaterializeCoreCoverage(unittest.TestCase):
    """增量计算 / 时间 / 持久化 / 集群的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "增量视图", "materialized view", "dataflow", "timely", "differential",
        "collection", "timestamp", "Antichain", "upper", "since", "Diff",
        "arrangement", "reduce", "join", "MFP", "reclock", "persist", "shard",
        "batch", "HollowBatch", "SeqNo", "compare_and_append", "rollup",
        "compaction", "WriterId", "IdempotencyToken", "peek", "frontier",
        "StartSignal", "CollectionBundle", "clusterd", "replica", "REFRESH",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 Materialize 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目 + risingwave/flink/pulsar 专属词一律 FAIL，带语境，不误禁通用术语。"""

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
    # 本任务附加：同域邻居的流处理专属名。Materialize 的 collection/timestamp/
    # compaction 是自己的实体，不实现 hummock/StateTable/JobManager/DataStream。
    RISINGWAVE_ONLY = [
        "risingwave", "RisingWave", "hummock", "Hummock", "StateTable",
        "state table", "barrier snapshot",
    ]
    FLINK_ONLY = [
        "flink", "Flink", "JobManager", "TaskManager", "KeyedProcessFunction",
        "DataStream", "exactly-once", "checkpoint barrier", "flink-conf",
    ]
    PULSAR_ONLY = [
        "pulsar", "Pulsar", "BookKeeper", "ManagedLedger", "ManagedCursor",
        "bundle ownership",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, RISINGWAVE_ONLY, FLINK_ONLY,
        PULSAR_ONLY,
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
    """清单与理由里引用的 Materialize 符号必须真实存在于源码。

    一次扫完 .rs（compute / storage / persist* / timely-util / adapter /
    controller / cluster-controller / clusterd / expr / repr / row-spine /
    timestamp-oracle），源码不在本机时跳过，不让无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\stream\materialize"

    # 核心函数、结构、字段与配置名：都由上面实读过的文件验证过。
    SYMBOLS = [
        # compute dataflow 渲染
        "build_compute_dataflow", "render_plan", "render_letfree_plan",
        "render_plan_expr", "LetFreePlan", "BindStage", "LetBind",
        "BindingInfo", "distinct_binding_errs", "CollectionBundle",
        "from_edge", "as_collection_core", "ensure_collections",
        "mz_reduce_abelian", "columnar_negate", "columnar_consolidate",
        "columnar_leave_dynamic", "ConsolidatingColumnBuilder",
        "flat_map_batches", "TEMPORAL_BUCKETING_SUMMARY",
        "ENABLE_ERROR_DISTINCT", "StartSignal", "has_fired",
        "drop_on_fire", "into_send_future", "Pairer", "RenderTimestamp",
        "MaybeBucketByTime", "LirMetadata", "topological_order",
        # compute 命令与前沿
        "ActiveComputeState", "handle_compute_command", "command_history",
        "handle_create_dataflow", "next_dataflow_index",
        "determine_dataflow_expiration", "subscribe_ids", "copy_to_ids",
        "starts_immediately", "suspended_collections", "handle_schedule",
        "handle_allow_compaction", "handle_peek", "PeekTarget",
        "PendingPeek", "queued_peeks", "pending_peeks", "handle_cancel_peek",
        "handle_allow_writes", "drop_collection", "drop_dataflow",
        "FrontiersResponse", "ReportedFrontier", "CollectionState",
        "CollectionLogging", "set_hydration_start", "process_peeks",
        "report_frontiers", "PeekRowIterationConfig", "PeekResponse",
        # 增量算子与纠错
        "render_reduce", "ReducePlan", "HierarchicalPlan", "get_monoid",
        "ReductionMonoid", "ReduceHierarchical", "render_topk",
        "render_delta_join", "render_flat_map", "render_threshold",
        "Correction", "CorrectionV1", "CorrectionV2", "insert_negated",
        "consolidate_before", "consolidated_updates_before",
        "advance_since", "consolidate_at_since",
        # MV sink
        "persist_sink", "maybe_mint_batch_description", "WriteCommand",
        "BatchDescription", "advance_desired_ok_frontier",
        "advance_desired_err_frontier", "drain_persist_rx",
        "wait_for_upper_past",
        # storage 入口
        "StorageState", "RunIngestion", "RunSink", "CreateIngestionDataflow",
        "RunSinkDataflow", "SuspendAndRestart", "RunOneshotIngestion",
        "CancelOneshotIngestion", "mint_batch_descriptions", "write_batches",
        "append_batches", "sole_capability", "UpperMismatch",
        "BatchBuilderAndMetadata",
        # persist 状态机
        "Machine", "compare_and_append", "compare_and_append_idempotent",
        "CompareAndAppendRes", "IdempotencyToken", "AlreadyCommitted",
        "InlineBackpressure", "fetch_and_update_state", "apply_unbatched_cmd",
        "downgrade_since", "compare_and_downgrade_since", "spine_exert",
        "add_rollup", "remove_rollups", "become_tombstone", "is_finalized",
        "register_leased_reader", "register_critical_reader", "expire_writer",
        "wait_for_upper_past", "HollowBatch", "HollowBatchPart", "HollowRollup",
        "Since", "CompareAndAppendBreak", "StateCollections",
        # persist trace / 压缩 / 回收
        "Trace", "push_batch", "claim_compaction", "exert",
        "apply_merge_res_checked", "apply_merge_res_unchecked",
        "FueledMergeReq", "FueledMergeRes", "SpineId", "CompactReq",
        "Compactor", "compact_and_apply", "compact_runs", "GcReq",
        "GarbageCollector", "gc_and_truncate", "StateVersions",
        "try_compare_and_set_current", "fetch_all_live_diffs",
        "truncate_diffs", "write_rollup_for_state", "EncodedRollup",
        # persist 编解码与读写句柄
        "StateDiff", "StateFieldDiff", "apply_encoded_diffs",
        "ProtoStateFieldDiffs", "Schemas", "Codec64", "SeqNo", "Consensus",
        "compare_and_set", "Blob", "S3Blob", "MultipartConfig",
        "ReadHandle", "WriteHandle", "Listen", "Subscribe", "fetch_next",
        "fetch_batch_part", "LeasedReaderId", "WriterId", "advance_upper",
        # 时间与列存
        "reclock", "ReclockedStream", "remap_trace", "reclocked_source_frontier",
        "Chunker", "ColumnChunker", "ColumnMerger", "MergeChunk",
        "BatchingTimestampOracle", "write_ts", "read_ts", "apply_write",
        # 集群与 SQL 前端
        "ClusterController", "reconcile", "reconcile_replicas", "Strategy",
        "signal_request", "desired_replicas", "SignalRequest",
        "BaselineStrategy", "GracefulReconfigurationStrategy",
        "OnRefreshStrategy", "DesiredReplica", "ReplicaAllocation",
        "create_replica", "drop_replica", "process_ordinal_from_hostname",
        "explain_materialized_view", "create_materialized_view_validate",
        "select_timestamps", "RefreshSchedule", "storage_as_of",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "Materialize 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*.rs"):
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 Materialize 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
