# -*- coding: utf-8 -*-
"""Megatron-LM 特性清单的门禁。

十类门禁齐全：
1. T3-大档条目 70–110；2. 无 0 图；3. 骨架全在 VIZ_KINDS；4. 同特性不重复骨架；
5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；6. 平均图数 2–6；
7. ≥10 种骨架；8. 防串词（前序 10 项目 + DeepSpeed 专属词，带语境）；
9. SYMBOLS 一次扫源码（源码不在本机跳过）；10. CORE 关键词表覆盖本项目核心机制。

防串分寸：张量并行 / 流水并行 / 数据并行 / 上下文并行 / 注意力 / 检查点 /
混合精度 / 通信域都是 Megatron-LM 自己的核心机制，一律不进禁用表；
DeepSpeed 只禁其训练框架专属名（ZeRO / ds_config 等），
不因为同属大模型训练框架就禁通用并行术语。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import megatron_lm_features as F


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


class TestMegatronCoreCoverage(unittest.TestCase):
    """张量/流水/数据并行、注意力、检查点、通信域、混合精度必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "张量并行", "流水并行", "数据并行", "上下文并行", "序列并行", "专家并行",
        "并行", "注意力", "检查点", "通信域", "混合精度", "TP", "PP", "DP", "CP", "EP",
        "all-reduce", "all-gather", "reduce-scatter", "all-to-all", "NCCL",
        "ColumnParallelLinear", "RowParallelLinear", "VocabParallelEmbedding",
        "1F1B", "microbatch", "warmup", "cooldown", "P2PCommunicator", "虚拟流水",
        "FlashAttention", "DotProductAttention", "RoPE", "YaRN", "GQA", "MLA",
        "MoE", "TopKRouter", "ShardedTensor", "分布式优化器", "梯度桶",
        "激活重计算", "FP8", "BF16", "loss scale", "RNG", "KV cache",
        "动态批处理", "prefill", "decode", "并行状态", "SHARP", "保存", "加载",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 Megatron-LM 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目专属词 + DeepSpeed 专属词一律 FAIL，带语境，不误禁通用并行术语。"""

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
    # 本任务附加：DeepSpeed 训练框架专属词。Megatron-LM 自带 TP/PP/DP/CP/EP
    # 与分布式优化器，不用 ZeRO 的分片方案，也不读 ds_config，串进来就是串词。
    DEEPSPEED_ONLY = [
        "DeepSpeed", "deepspeed", "ZeRO", "ZeroRedundancyOptimizer",
        "ds_config", "DeepSpeedInference", "zero_optimization",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, DEEPSPEED_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与DeepSpeed串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 Megatron-LM 符号必须真实存在于源码。

    一次扫完全部 .py（core / training / inference / datasets / ops），
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-llm\Megatron-LM"

    SYMBOLS = [
        # 并行状态与通信域（core/parallel_state.py）
        "initialize_model_parallel", "generate_masked_orthogonal_rank_groups",
        "create_group", "get_tensor_model_parallel_group",
        "get_pipeline_model_parallel_group", "get_data_parallel_group",
        "get_context_parallel_group", "get_expert_model_parallel_group",
        "get_embedding_group", "get_global_memory_buffer", "destroy_model_parallel",
        "get_virtual_pipeline_model_parallel_world_size", "get_amax_reduction_group",
        "get_tensor_and_data_parallel_group", "get_pipeline_model_parallel_first_rank",
        # 张量/序列并行的通信原语（mappings.py）
        "copy_to_tensor_model_parallel_region", "reduce_from_tensor_model_parallel_region",
        "scatter_to_tensor_model_parallel_region", "gather_from_tensor_model_parallel_region",
        "scatter_to_sequence_parallel_region", "gather_from_sequence_parallel_region",
        "reduce_scatter_to_sequence_parallel_region", "all_to_all",
        "_CopyToModelParallelRegion", "_ReduceFromModelParallelRegion", "_AllToAll",
        "split_tensor_along_last_dim", "ordered_all_reduce", "ordered_reduce_scatter",
        # 张量并行层（layers.py）
        "ColumnParallelLinear", "RowParallelLinear", "VocabParallelEmbedding",
        "LinearWithGradAccumulationAndAsyncCommunication", "output_size_per_partition",
        "gather_output", "allreduce_dgrad", "gradient_accumulation_fusion",
        "_initialize_affine_weight_gpu", "sharded_state_dict",
        "set_tensor_model_parallel_attributes",
        # 流水并行调度（schedules.py / p2p_communication.py）
        "forward_backward_pipelining_without_interleaving",
        "forward_backward_pipelining_with_interleaving", "forward_backward_no_pipelining",
        "num_warmup_microbatches", "num_microbatches_remaining",
        "input_tensors", "output_tensors", "get_tensor_shapes",
        "deallocate_output_tensor", "backward_step", "forward_step",
        "num_microbatches_with_partial_activation_checkpoints", "get_schedule_table",
        "P2PCommunicator", "_communicate", "_batched_p2p_ops", "_p2p_ops",
        "recv_forward", "send_forward_recv_backward", "send_backward_recv_forward",
        "pipeline_dtype", "batch_p2p_comm", "use_ring_exchange_p2p",
        # 数据并行、桶与分布式优化器
        "DistributedDataParallel", "_ParamAndGradBucket", "_ParamAndGradBuffer",
        "shard_buffer", "gradient_scaling_factor", "bucket_size", "overlap_grad_reduce",
        "DistributedOptimizer", "start_param_sync",
        # 检查点（training/checkpointing.py / dist_checkpointing/）
        "save_checkpoint", "load_checkpoint", "get_checkpoint_name",
        "get_checkpoint_tracker_filename", "read_metadata", "generate_state_dict",
        "get_rng_state", "cleanup_old_non_persistent_checkpoint",
        "find_checkpoint_rank_0", "_load_base_checkpoint", "ShardedTensor",
        "ShardedObject", "FullyParallelSaveStrategyWrapper", "TorchDistSaveShardedStrategy",
        "save_preprocess", "load_preprocess", "save_config", "save_integrity_manifest",
        "global_offset", "replica_id", "axis_fragmentations",
        # 注意力内核与位置编码
        "Attention", "SelfAttention", "DotProductAttention",
        "flash_decode_and_prefill", "_resolve_flash_version", "_allocate_memory",
        "num_query_groups_per_partition", "get_query_key_value_tensors",
        "apply_rotary_pos_emb_with_cos_sin", "flash_attn4_varlen_func",
        "flash_attn_with_kvcache", "cu_seqlens_q", "block_table", "softmax_offset",
        "attn_logit_softcapping", "_yarn_concentration_factor", "RotaryEmbedding",
        "YarnRotaryEmbedding", "apply_rotary_pos_emb", "_rotate_half",
        "get_pos_emb_on_this_cp_rank", "_yarn_get_concentration_factor",
        # 上下文并行
        "get_batches_on_this_cp_rank", "_get_batch_on_this_cp_rank_padded_zigzag",
        "roll_contiguous", "ContextParallelLayoutManager", "build_thd_cp_layout_plan",
        "contiguous_to_zigzag", "zigzag_to_contiguous",
        # MoE 与专家并行
        "TopKRouter", "MoEAlltoAllTokenDispatcher", "MoEAllGatherTokenDispatcher",
        "TEGroupedMLP", "SequentialMLP", "input_splits", "output_splits",
        "routing_map", "expert_bias", "qb_beta",
        # 激活重计算
        "CheckpointFunction", "precision_aware_checkpoint",
        "distribute_saved_activations", "CheckpointWithoutOutput",
        # 混合精度参数
        "_add_mixed_precision_args", "loss_scale_window", "fp8_param_gather",
        "apply_query_key_layer_scaling", "use_distributed_optimizer",
        "ddp_bucket_size", "pipeline_model_parallel_layout",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "Megatron-LM 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".py":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 Megatron-LM 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
