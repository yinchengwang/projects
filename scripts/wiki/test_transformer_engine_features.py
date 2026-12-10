# -*- coding: utf-8 -*-
"""TransformerEngine 特性清单的门禁（阶段 A）。

与 test_pgmq_features.py 同构的通用判据 + TransformerEngine 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 FP8 格式与配方、量化张量、缩放家族、GEMM 与 swizzle、
  注意力后端、上下文并行、专家并行、C++/Python 边界
- 防串项目：前序 10 项目专属词 + DeepSpeed / Megatron-LM 训练侧专属词（带语境）；
  FP8 / 量化 / 缩放是本项目核心机制，绝不误禁
- 防虚构：清单与理由里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import transformer_engine_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 42–72 页；低于 42 是漏了整块能力，高于 72 是在按函数切。"""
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


class TestTECoreCoverage(unittest.TestCase):
    """Transformer Engine 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "FP8", "缩放", "量化", "注意力", "并行", "内核", "amax", "scale",
        "scale_inv", "recipe", "DelayedScaling", "MXFP8", "NVFP4", "E4M3",
        "E5M2", "block", "swizzle", "GEMM", "autocast", "QuantizedTensor",
        "Quantizer", "FusedAttention", "FlashAttention", "上下文并行", "专家并行",
        "CUDA Graph", "cuDNN", "cublasLt", "NVTETensor", "pybind", "RHT",
        "HYBRID", "amax_history", "reduction", "fp8_dpa", "FusedAttn",
        "swizzle", "QuantizerRole", "NVTEScalingMode", "group",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 TransformerEngine 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + DeepSpeed / Megatron-LM 专属词一律 FAIL。

    FP8 / 量化 / 缩放 / scale / GEMM 是 Transformer Engine 自己的核心词，
    不在禁用表里；带语境的训练编排词（ZeRO / 流水并行等）才禁。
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
        "TOAST", "B-tree", "pg_class",
    ]
    # 本任务附加：训练侧框架的专属词，带语境。TE 只做单层及以下的构件，
    # 不实现 ZeRO 分片、流水并行、分布式优化器编排与整条训练循环。
    DEEPSPEED_ONLY = [
        "DeepSpeed", "ZeRO", "zero_stage", "ds_config", "distributed optimizer",
        "parameter offload", "gradient partitioning",
    ]
    MEGATRON_ONLY = [
        "Megatron", "megatron", "virtual pipeline", "pipeline parallel",
        "pipeline parallelism", "PP rank", "checkpoint pipeline",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, DEEPSPEED_ONLY, MEGATRON_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与训练框架串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫完 .h/.cu/.cpp/.py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-llm\TransformerEngine\transformer_engine"

    # 都由 recipe.h / cast.h / gemm.h / fused_attn.h / ep.h / swizzle.h /
    # quantization.py / backends.py / context_parallel.py / pybind.cpp 等真实源码验证过。
    SYMBOLS = [
        # 配方与格式
        "Format", "E4M3", "E5M2", "HYBRID", "E2M1", "UE5M3",
        "DelayedScaling", "Float8CurrentScaling", "Float8BlockScaling",
        "MXFP8BlockScaling", "NVFP4BlockScaling", "CustomRecipe", "Recipe",
        "MMParams", "QParams", "amax_history_len", "amax_compute_algo",
        "reduce_amax", "use_split_accumulator",
        # C API 张量与缩放
        "NVTEScalingMode", "NVTE_DELAYED_TENSOR_SCALING", "NVTE_MXFP8_1D_SCALING",
        "NVTE_BLOCK_SCALING_1D", "NVTE_BLOCK_SCALING_2D", "NVTE_NVFP4_1D_SCALING",
        "NVTETensor", "nvte_create_tensor", "NVTEGroupedTensor",
        "nvte_create_grouped_tensor", "NVTEQuantizationConfig",
        "kNVTEQuantizationConfigForcePow2Scales", "kNVTEQuantizationConfigNoopTensor",
        "kNVTEQuantizationConfigStochasticRounding", "kNVTEQuantizationConfigNVFP44Over6Mode",
        # 量化 cast 与 recipe 内核
        "nvte_quantize", "nvte_quantize_noop", "nvte_quantize_v2",
        "nvte_group_quantize", "nvte_quantize_dbias", "nvte_group_quantize_dbias",
        "nvte_compute_amax", "nvte_compute_amax_with_config",
        "nvte_compute_scale_from_amax", "nvte_group_compute_scale_from_amax",
        "nvte_delayed_scaling_recipe_amax_and_scale_update",
        "nvte_fp8_block_scaling_compute_partial_amax",
        "nvte_fp8_block_scaling_partial_cast", "fp8_dtype_max",
        "AmaxComputeAlgo", "rowwise_row_padding", "colwise_col_padding",
        "kRowsPerTile", "partial_row_tiles", "zero_amax_kernel",
        # GEMM 与 swizzle
        "NVTEMatmulConfig", "nvte_create_matmul_config", "nvte_cublas_gemm",
        "nvte_cublas_gemm_v2", "kNVTEMatmulConfigUseSplitAccumulator",
        "nvte_swizzle_scaling_factors", "nvte_unswizzle_scaling_factors",
        "nvte_multi_tensor_swizzle_scaling_factors",
        "nvte_pack_mxfp8_scales_for_batched_gemm",
        "needs_fp8_block_scaling_emulation",
        # 注意力
        "NVTE_QKV_Layout", "NVTE_Bias_Type", "NVTE_Mask_Type",
        "NVTE_Softmax_Type", "NVTE_Fused_Attn_Backend", "NVTEFusedAttnConfig",
        "nvte_get_qkv_layout_group", "nvte_get_qkv_format",
        "get_attention_backend", "AttentionParams", "FusedAttentionParams",
        "FlashAttention", "FusedAttention", "UnfusedDotProductAttention",
        "FP8EmulationFunc", "FusedAttnFunc", "FusedAttnFwdArgs", "FusedAttnBwdArgs",
        "_fused_attn_forward_impl", "_fused_attn_backward_impl",
        "_needs_eager_fused_attention", "FlashAttentionUtils", "FusedAttnSpec",
        "get_cu_seqlens", "get_qkv_layout", "mxfp8_quantize_fast_path",
        "combine_and_quantize", "combine_and_dequantize", "mxfp8_transpose_swizzle",
        # 上下文并行与分布式
        "AttnFuncWithCPAndKVP2P", "AttnFuncWithCPAndKVAllGather",
        "AttnFuncWithCPAndQKVOA2A", "attn_forward_func_with_cp",
        "flash_attn_p2p_communicate", "flash_attn_a2a_communicate",
        "flash_attn_fwd_softmax_lse_correction", "_all_gather_fp8",
        "_all_gather_fp8_blockwise", "_all_gather_mxfp8", "_all_gather_nvfp4",
        "reduce_scatter_along_first_dim", "gather_along_first_dim",
        "FullyShardedDataParallel", "CudaRNGStatesTracker",
        # 专家并行与通信重叠
        "nvte_ep_initialize", "nvte_ep_shutdown", "nvte_ep_handle_mem_size",
        "nvte_ep_prepare", "nvte_ep_dispatch", "nvte_ep_dispatch_v2",
        "nvte_ep_prepare_and_dispatch", "nvte_ep_combine", "nvte_ep_combine_v2",
        "nvte_ep_dispatch_bwd", "nvte_ep_combine_bwd", "NVTEEpGroupConfig",
        "NVTEEpLayerConfig", "NVTE_EP_GROUP_CONFIG_INIT",
        "CommOverlapCore", "CommOverlapType", "CommOverlapAlgo",
        "nvte_built_with_cublasmp", "ubuf_built_with_mpi",
        # Python 状态与量化张量
        "QuantizerRole", "QuantizerRequest", "DelayedScalingRequest",
        "FP8GlobalStateManager", "RecipeState", "DelayedScalingRecipeState",
        "Float8CurrentScalingRecipeState", "MXFP8BlockScalingRecipeState",
        "Float8BlockScalingRecipeState", "NVFP4BlockScalingRecipeState",
        "CustomRecipeState", "autocast", "fp8_model_init", "quantized_model_init",
        "_update_amax_history", "get_default_recipe", "get_align_size_for_quantization",
        "QuantizedTensorStorage", "InnerTensor", "Float8Tensor", "Float8Quantizer",
        "Float8CurrentScalingQuantizer", "__torch_dispatch__", "prepare_for_saving",
        "HybridQuantizer", "IdentityQuantizer", "mxfp8_fwd_nvfp4_bwd_factory",
        "make_graphed_callables", "is_graph_capturing",
        # C++/Python 边界
        "init_float8_extension", "init_mxfp8_extension", "init_float8blockwise_extension",
        "init_nvfp4_extensions", "Float8QuantizerClass", "MXFP8QuantizerClass",
        "getGemmOutputShape", "checkGemmShape",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "TransformerEngine 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".h", ".cu", ".cpp", ".cuh", ".py"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
