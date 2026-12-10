# -*- coding: utf-8 -*-
"""Redpanda 特性清单的门禁测试。

十类门禁齐全：
1. T4-巨档按 T3 放宽，条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；
4. 同特性不重复骨架；5. 每图标题 + 理由（「让读者看到……从而理解……」，
≥14 字）；6. 平均图数 2–6；7. ≥10 种骨架；8. 防串词（前序 10 项目 +
pulsar/artemis/kafka 专属词，全部带语境，不误禁 topic/partition/producer/
consumer/offset/log 等 Kafka 与 redpanda 共用的通用术语）；9. SYMBOLS 一次扫
源码（源码不在本机跳过，逐字核对过英文标识符）；10. CORE 关键词表覆盖本项目
真实机制（日志段、raft、复制、seastar、压缩、消费者组等）。

防串分寸：redpanda 自己就是 Kafka 兼容实现，partition / broker / consumer /
producer / offset / log / segment / compression / high_watermark 都是自己的实体，
不能误进禁用表；只禁 rabbitmq/artemis/pulsar 的专有名词和 Kafka 的
ZooKeeper 时代术语（zookeeper / __consumer_offsets 只在 redpanda 兼容层里出现，
写正文时要用 native 的 group_stm / __redpanda__ 语境，不照搬 Kafka 实现词）。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import redpanda_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T4-巨档按 T3 放宽目标 70–110 页；低于 70 漏机制，高于 110 按函数切。"""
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


class TestRedpandaCoreCoverage(unittest.TestCase):
    """Kafka 兼容、日志段、raft、复制、seastar、压缩、消费者组必须在。"""

    CORE = [
        "Kafka", "kafka", "ntp", "partition", "partition", "topic", "produce", "fetch",
        "acks", "high_watermark", "last_stable_offset", "log_start_offset",
        "日志段", "segment", "segment_appender", "index_state", "offset_tracker",
        "offset_to_filepos", "batch_cache",
        "raft", "consensus", "replicate_batcher", "consistency_level",
        "quorum_ack", "replicate_entries_stm", "replication_monitor", "commit_index",
        "vote_stm", "recovery_stm", "group_configuration", "persisted_stm",
        "seastar", "shard", "smp::submit_to", "invoke_on",
        "thread_worker", "ssx", "compaction", "key_offset_map", "compress",
        "compression", "recompress", "snappy", "lz4", "zstd", "gzip",
        "group_state", "group_manager", "group_stm", "rebalance",
        "join_group", "heartbeat", "generation", "group_recovery_consumer",
        "offset_translator", "cloud_storage", "archiver", "retention",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 redpanda 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目 + pulsar/artemis/kafka 专属词一律 FAIL，带语境。"""

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger",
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
    # 本任务附加：pulsar / artemis / kafka 的专属词。redpanda 与它们同域，
    # 但底层是 seastar + raft + 本地日志段，不是 BookKeeper/ledger/地址队列。
    PULSAR_ONLY = [
        "pulsar", "Pulsar", "BookKeeper", "bookkeeper", "ManagedLedger",
        "ManagedCursor", "NamespaceBundle", "bundle", "ledger",
        "OffloadIndexBlock", "PersistentReplicator",
    ]
    ARTEMIS_ONLY = [
        "artemis", "Artemis", "ActiveMQ", "address-settings", "divert", "core bridge",
    ]
    RABBITMQ_ONLY = [
        "rabbitmq", "RabbitMQ", "AMQP", "direct exchange", "topic exchange",
        "binding key", "镜像队列", "basic.ack",
    ]
    KAFKA_ONLY = [
        "__consumer_offsets", "zookeeper", "ZooKeeper", "ISR", "in-sync",
        "broker rebalance", "kafka storage",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, PULSAR_ONLY, ARTEMIS_ONLY,
        RABBITMQ_ONLY, KAFKA_ONLY,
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
    """清单与理由里引用的 redpanda 符号必须真实存在于源码。

    一次扫完 .cc/.h（src/v 全树），源码不在本机时跳过，不让无源码环境红掉。
    列表里的每个英文标识符都已逐字回源码核对：Kafka handler、日志段、raft、
    seastar/ssx、压缩、消费者组、云存储、控制器均覆盖。
    """

    ROOT = r"D:\opensource-repos\stream\redpanda"

    SYMBOLS = [
        # Kafka 协议入口
        "parse_header", "request_context", "dispatch_method_once",
        "process_one_request", "process_request", "handle_response",
        "record_tp_and_calculate_throttle", "throttle_request",
        "reserve_request_units", "get_scheduling_group_override",
        "client_protocol_state", "virtual_connection_state",
        "maybe_process_responses", "handler_for_key", "api_key_table",
        # produce 链
        "do_produce_topic_partition", "batch_exceeds_max_bytes",
        "maybe_recompress_batch", "validate_batch", "effective_compression_type",
        "produce_topic_partition", "partition_append", "acks_to_replicate_options",
        "map_produce_error_code", "finalize_request_with_error_code",
        "schema_id_validator", "batch_identity", "topic_produce_stages",
        "ntp_produce_request", "produce_ctx",
        # fetch 链
        "fetch_planner", "create_plan", "fetch_plan_executor", "execute_plan",
        "replica_selector", "fetch_session_cache", "maybe_get_session",
        "gc_sessions", "fetch_session_id", "fetch_read_coalescer",
        "coalesce_key", "coalesce_entry", "begin_read", "finish_read",
        "fail_read", "shared_read", "fetch_memory_units", "fetch_pid_controller",
        "make_errored_read_result", "get_leader_id_and_epoch", "read_result",
        # 消费者组状态机
        "group_state", "preparing_rebalance", "completing_rebalance",
        "join_timer", "new_member_added", "set_state", "valid_previous_state",
        "add_member", "update_member", "select_protocol", "advance_generation",
        "finish_syncing_members", "complete_join", "try_prepare_rebalance",
        "heartbeat_expire", "remove_member", "handle_heartbeat",
        "member_leave_group", "generate_member_id", "add_group_tombstone_record",
        "group_stm", "logged_metadata", "ongoing_tx", "try_set_fence",
        "update_tx_offset", "group_manager", "recover_partition", "do_recover_group",
        "reload_groups", "write_version_fence", "handle_offset_expiration",
        "delete_expired_offsets", "attach_partition", "detach_partition",
        "handle_leader_change", "group_recovery_consumer",
        # 日志段与索引
        "offset_tracker", "committed_offset_t", "stable_offset_t",
        "dirty_offset_t", "set_offsets", "segment_appender", "file_byte_offset",
        "fallocation_offset", "segment_appender_chunk", "index_columns",
        "offset_time_index", "index_state", "find_nearest",
        "offset_to_file_pos_result", "convert_begin_offset_to_file_pos",
        "is_offset_in_batch", "disk_log_impl", "new_segment",
        "maybe_roll_unlocked", "force_roll", "apply_segment_ms", "do_gc",
        "remove_full_segments", "do_truncate_prefix", "do_truncate",
        "housekeeping", "segment_self_compact", "sliding_window_compact",
        "chunked_sliding_window_compact", "do_compact_adjacent_segments",
        "compacted_index", "spill_key_index", "batch_cache", "batch_cache_index",
        "has_contiguous_coverage", "contiguous_end", "mark_clean", "evict",
        "log_manager", "make_log_segment", "trigger_gc", "disk_usage",
        "offset_translator", "filtered_types", "sync_with_log",
        "maybe_checkpoint", "prefix_truncate", "default_checkpoint_threshold",
        # raft 复制
        "consensus", "replicate", "dispatch_replicate", "replicate_batcher",
        "replicate_options", "consistency_level", "quorum_ack", "leader_ack",
        "no_ack", "flush_pending", "do_flush", "replicate_entries_stm",
        "wait_for_majority", "append_to_self", "dispatch_remote_append_entries",
        "replication_monitor", "wait_until_majority_replicated",
        "wait_until_committed", "notify_replicated", "notify_committed",
        "do_wait_until", "append_entries_buffer", "enqueue", "propagate_results",
        "vote_stm", "dispatch_vote", "do_vote", "self_vote", "process_replies",
        "fail_election", "recovery_stm", "do_recover", "install_snapshot",
        "take_on_demand_snapshot", "group_configuration", "configuration_manager",
        "update_confirmed_term", "maybe_update_majority_replicated_index",
        "maybe_update_leader_commit_idx", "refresh_commit_index",
        "maybe_update_last_visible_index", "commit_index", "last_visible_index",
        "disk_append", "write_snapshot", "finish_snapshot", "hydrate_snapshot",
        "persist_local_snapshot", "transfer_leadership", "prepare_transfer_leadership",
        "transfer_and_stepdown", "do_step_down", "maybe_step_down",
        "voter_priority_tracker", "timeout_now", "full_heartbeat",
        "heartbeat_manager",
        # seastar / ssx 调度
        "thread_worker", "work_queue", "checkpoint_mutex", "sharded_ptr",
        "single_fiber_executor", "semaphore", "abort_source", "ssx",
        # 压缩
        "compressor", "stream_compressor", "compress", "uncompress",
        "async_stream_zstd_instance", "gzip_compressor", "lz4_frame_compressor",
        "snappy_java_compressor", "zstd_compressor", "recompress_batch",
        "decompress_payload", "key_offset_map", "simple_key_offset_map",
        "hash_key_offset_map", "max_load_factor", "compaction_key_reducer",
        "copy_data_segment_reducer", "index_filtered_copy_reducer",
        "compacted_offset_list_reducer", "compaction_key", "compaction_result",
        "need_compaction",
        # 云存储 / 控制器 / 事务
        "ntp_archiver", "sync_manifest", "apply_retention", "garbage_collect",
        "apply_spillover", "remote", "upload_segment", "upload_index",
        "download_manifest", "partition_manifest", "cloud_storage_api",
        "partition", "replicate_in_stages", "high_watermark", "last_stable_offset",
        "committed_offset", "leader_high_watermark", "dirty_offset",
        "topic_table", "controller_backend", "partition_balancer_planner",
        "members_backend", "rm_stm", "parse_tx_control_batch",
        "make_replicate_options", "tx_gateway_frontend", "id_allocator_stm",
        "producer_state", "producer_state_manager",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "redpanda 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".cc", ".h") or not p.is_file():
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 redpanda 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
