# -*- coding: utf-8 -*-
"""DeepSpeed 特性清单的门禁（T2-中档 42–72 页）。

与 pgmq / aerospike 同构的通用判据 + DeepSpeed 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 ZeRO 三阶段、参数状态机、预取/释放、梯度分桶、
  混合精度、动态 loss scaling、量化、通信优化、推理引擎、训练引擎
- 防串词：前序 10 项目专属词 + Megatron-LM 张量/流水并行专属词（带语境）
- 防虚构：清单与理由里引用的 DeepSpeed 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import deepspeed_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 42–72 页；低于 42 漏整块能力，高于 72 按函数切了。"""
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


class TestDeepSpeedCoreCoverage(unittest.TestCase):
    """DeepSpeed 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "ZeRO", "分片", "混合精度", "通信", "推理", "训练引擎",
        "ZeRO-1", "ZeRO-2", "ZeRO-3", "ZeroParamStatus", "ds_tensor", "ds_status",
        "AVAILABLE", "NOT_AVAILABLE", "INFLIGHT", "GatheredParameters",
        "allgather", "allgather_bucket_size", "ipg_buckets", "reduce_bucket_size",
        "reduce_scatter", "overlap_comm", "partition_grads", "fp16_groups",
        "fp32_groups_flat", "unscale_and_clip_grads", "DynamicLossScaler",
        "cur_scale", "scale_window", "cur_hysteresis", "延迟缩放",
        "FP_Quantize", "group_size", "q_bits", "q_mantisa_bits", "量化",
        "int8", "int4", "all_to_all_quant_reduce", "coalesced",
        "partition_activations", "activation_checkpointing", "offload",
        "InferenceEngine", "cuda_graph", "can_schedule", "BlockedAllocator",
        "kv_cache", "DeepSpeedEngine", "is_gradient_accumulation_boundary",
        "save_checkpoint", "load_checkpoint", "TiledLinear", "prefetch",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 DeepSpeed 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + Megatron-LM 专属词一律 FAIL。

    DeepSpeed 自己有 ZeRO / 分片 / allgather / reduce_scatter / 通信 / 量化，
    这些是本项目核心，不在禁用表里；Megatron 的张量/流水并行是另一个项目的
    专属实现，DeepSpeed 不实现那一套切分，故带语境禁用。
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
    ]
    # 本任务附加：Megatron-LM 的张量/流水并行专属词（带语境）。
    MEGATRON_ONLY = [
        "Megatron", "megatron", "tensor_model_parallel", "pipeline_model_parallel",
        "TensorParallel", "PipelineParallel", "get_tensor_model_parallel_rank",
        "get_pipeline_model_parallel_rank", "tp_group", "pp_group",
        "vocab_parallel", "sequence parallel", "3D parallel", "3D 并行",
        "GPTModelConfig", "TransformerConfig",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, MEGATRON_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与并行框架串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 DeepSpeed 符号必须真实存在于源码。

    一次扫完 deepspeed/ 下的 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-llm\DeepSpeed\deepspeed"

    # 由 ZeRO / 混合精度 / 通信 / 推理 / 训练引擎源码逐文件核对过的真实符号。
    SYMBOLS = [
        # ZeRO-3 参数状态机与分片
        "ZeroParamType", "ZeroParamStatus", "AVAILABLE", "NOT_AVAILABLE",
        "INFLIGHT", "NoGatherHandle", "AllGatherCoalescedHandle", "ds_tensor",
        "ds_status", "ds_numel", "ds_id", "ds_quant_scale", "_aligned_size",
        "_padding_size", "_partition_param", "free_param", "_all_gather",
        "GatheredParameters", "register_external_parameter", "ds_external_parameters",
        "ds_active_sub_modules", "get_comm_dtype", "view_as_uint8",
        # 预取 / 释放 / 追踪
        "PartitionedParameterCoordinator", "ZeRoTraceMode", "InflightParamRegistry",
        "fetch_sub_module", "release_sub_module", "reset_step", "trace_prologue",
        "record_module", "record_parameters", "prefetch_bucket_sz",
        "max_ongoing_fetch_events", "__max_ongoing_fetch_events",
        "z3_leaf_module", "ds_z3_leaf_module", "set_z3_leaf_modules_by_threshold",
        # ZeRO-3 引擎与 offload
        "DeepSpeedZeRoOffload", "setup_zero_stage3_hooks", "mark_persistent_parameters",
        "ds_persist", "FWD_MODULE_STACK", "invalidate_trace",
        "AsyncPartitionedParameterSwapper", "PartitionedParamStatus",
        "offload_optimizer_states", "offload_adam_states", "exp_avg", "exp_avg_sq",
        # ZeRO-1/2 与 ZeRO-3 梯度归约
        "DeepSpeedZeroOptimizer", "ipg_buckets", "reduce_bucket_size",
        "allgather_bucket_size", "single_partition_of_fp32_groups",
        "use_multi_rank_bucket_allreduce", "_partition_base_optimizer_state",
        "DeepSpeedZeroOptimizer_Stage3", "partition_grads",
        "reduce_independent_p_g_buckets_and_remove_grads",
        "grad_partitions_flat_buffers", "_partitioned_buffers_all_gather",
        "contiguous_gradients",
        # 混合精度与动态缩放
        "FP16_Optimizer", "fp16_groups", "fp32_groups_flat", "overflow_checker",
        "unscale_and_clip_grads", "combined_scale", "DynamicLossScaler",
        "cur_scale", "scale_window", "cur_hysteresis", "delayed_shift",
        "min_scale", "has_overflow_serial", "CreateLossScaler",
        # 通信优化
        "all_to_all_quant_reduce", "reduce_scatter_coalesced",
        "_torch_reduce_scatter_fn", "swizzle_quant", "quantized_reduction",
        "all_to_all_single", "local_world_size", "global_world_size",
        # 量化：推理 INT8/INT4 与训练 FP8
        "FP_Quantize", "group_size", "q_bits", "q_mantisa_bits", "stochastic_mode",
        "selective_dequantize", "FPQuantizerBuilder", "DeQuantizer",
        "_compress_uint8_to_uint4", "_decompress_uint4_to_uint8", "_quantize_int8",
        "GroupQuantizer", "tensor_clamp", "tensor_round",
        # 训练引擎与激活检查点
        "DeepSpeedEngine", "is_gradient_accumulation_boundary", "save_checkpoint",
        "load_checkpoint", "partition_activations", "contiguous_data_buffers",
        "data_offsets", "get_partitioned_activations_for_backward",
        "TiledLinear", "in_splits", "out_splits", "in_parts", "out_parts",
        # 推理引擎（v1 与 v2）
        "InferenceEngine", "generic_injection", "ReplaceWithTensorSlicing",
        "strided_copy", "_create_cuda_graph", "_graph_replay", "static_inputs",
        "cuda_graph_created", "load_model_with_checkpoint", "InferenceEngineV2",
        "can_schedule", "SchedulingResult", "SchedulingError", "BlockedAllocator",
        "_blocks", "_head", "_free_blocks", "BlockedKVCache", "_caches",
        "_allocators", "cache_shape", "block_size", "DSSequenceDescriptor",
        "seen_tokens", "cur_allocated_blocks", "kv_blocks_ptr",
        "KVCacheLimitExceeded", "PlaceholderSequenceDescriptor",
        # 配置体系
        "DeepSpeedZeroConfig", "ZeroStageEnum", "contiguous_gradients",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "DeepSpeed 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*.py"):
                if "third_party" in str(p):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 DeepSpeed 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
