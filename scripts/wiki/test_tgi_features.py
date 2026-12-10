# -*- coding: utf-8 -*-
"""TGI（text-generation-inference）特性清单的门禁。

十类门禁齐全：
1. T2-中档条目 42–72；2. 无 0 图；3. 骨架全在 VIZ_KINDS；4. 同特性不重复骨架；
5. 每图标题 + 理由（「让读者看到……从而理解……」，≥14 字）；6. 平均图数 2–6；
7. ≥10 种骨架；8. 防串词（前序 10 项目 + DeepSpeed/Megatron/TransformerEngine
   训练侧专属词，全部带语境）；9. SYMBOLS 一次扫源码（源码不在本机跳过）；
10. CORE 关键词表覆盖本项目推理服务的真实机制。

防串分寸：KV cache / 批处理 / 量化 / 路由 / 张量并行 / best_of / fp8 都是 TGI 核心，
一律不进禁用表；DeepSpeed/Megatron/TransformerEngine 只禁其训练侧专属名，
不因同属 LLM 领域就禁通用推理术语。leveldb 的 bloom 改为带语境的
「bloom filter」，因为 TGI 自带 BLOOM 模型实现，裸词会误禁。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import tgi_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 42–72 页；低于 42 是漏了整块机制，高于 72 是在按函数切。"""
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


class TestTgiCoreCoverage(unittest.TestCase):
    """TGI 推理服务的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "路由", "推理服务", "批处理", "调度", "KV cache", "前缀缓存", "量化", "后端",
        "axum", "Infer", "Backend", "Validation", "分词", "generate", "stream",
        "best_of", "SSE", "Queue", "next_batch", "prefill", "decode", "token_budget",
        "min_size", "max_size", "chunking", "RadixTrie", "prefix_len", "ref_count",
        "evict", "BlockAllocation", "KVCache", "paged", "flashinfer", "warmup",
        "Cache", "FilterBatch", "ClearCache", "quantize", "GPTQ", "Marlin", "AWQ",
        "FP8", "logits", "watermark", "speculate", "adapter", "LoRA", "metrics",
        "health", "tokenize", "chat", "tool", "grammar", "stop", "truncate",
        "image", "launcher", "shard", "gRPC", "ShardedClient",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 TGI 推理服务核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目专属词 + 训练侧框架专属词一律 FAIL，带语境，不误禁通用推理术语。"""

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
    # 本任务附加：训练侧框架的专属词。TGI 只用推理侧的量化/张量并行，
    # 不实现 ZeRO / 训练引擎 / FP8 autocast 编译器，故这些词串进来就是串词。
    DEEPSPEED_ONLY = [
        "DeepSpeed", "deepspeed", "ZeRO", "ZeroRedundancyOptimizer",
        "ds_config", "DeepSpeedInference",
    ]
    MEGATRON_ONLY = [
        "Megatron-LM", "megatron", "megatron_core", "pipeline parallel",
        "num_layers_per_pipeline",
    ]
    TRANSFORMER_ENGINE_ONLY = [
        "TransformerEngine", "transformer_engine", "fp8_autocast",
        "FP8GlobalStateManager", "recipe",  # 训练侧 recipe，不是 TGI 的量化配置
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, DEEPSPEED_ONLY, MEGATRON_ONLY,
        TRANSFORMER_ENGINE_ONLY,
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
    """清单与理由里引用的 TGI 符号必须真实存在于源码。

    一次扫完 .rs/.py（router / server / backends / launcher / proto），
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-llm\text-generation-inference"

    # 核心函数、结构、字段、指标与类名：都由 router/src、backends/v3/src、
    # server/text_generation_server 的真实源码验证过。
    SYMBOLS = [
        # router 门面与校验
        "limit_concurrent_requests", "try_acquire_owned", "backend_health",
        "InferStreamResponse", "IncompleteGeneration", "generate_best_of",
        "Validation", "validate_best_of", "round_robin_task",
        "tokenizer_worker", "DEFAULT_GENERATION_LENGTH", "ValidGenerateRequest",
        "ValidStoppingParameters", "ValidParameters", "json_schema_to_regex",
        "GrammarType", "image_tokens_fixup", "format_from_mimetype",
        # router HTTP 路由与可观测
        "base_routes", "info_routes", "generate_stream_internal", "KeepAlive",
        "DefaultBodyLimit", "payload_limit", "trace_context_middleware",
        "shutdown_signal", "TELEMETRY_URL", "UsageStatsLevel", "UserAgent",
        "tgi_request_count", "x-queue-time", "x-inference-time",
        # Backend trait 与 v3 批处理
        "BackendV3", "batching_task", "batching_task_notifier",
        "waiting_served_ratio", "max_waiting_tokens", "max_batch_prefill_tokens",
        "max_batch_total_tokens", "next_batch", "QueueCommand", "VecDeque",
        "prefill_token_budget", "token_budget", "min_size", "max_size",
        "support_chunking", "postfix_len", "tgi_batch_concat", "tgi_queue_size",
        "tgi_batch_next_size", "filter_send_generations", "send_errors",
        "filter_batch", "clear_cache",
        # 块分配与前缀缓存
        "RadixTrie", "RadixAllocator", "SimpleAllocator", "BlockAllocation",
        "alloc_or_reclaim", "incref", "decref", "evict", "split_node",
        "shared_prefix", "ref_count", "last_accessed", "free_blocks",
        "cache_blocks", "prefix_len", "slots", "allocation_id",
        # 多分片 gRPC 客户端
        "ShardedClient", "service_discovery", "connect_uds", "device_health",
        "model_health", "PrefillTimings", "DecodeTimings", "V3Error",
        # Python 分片服务
        "TextGenerationService", "SignalHandler", "KEEP_PROCESSING",
        "ServiceDiscovery", "FilterBatch", "Warmup", "Prefill", "Decode",
        "unix_socket_template", "set_adapter_to_index",
        "get_model_with_lora_adapters", "ExceptionInterceptor",
        # Python batch / KV cache
        "FlashCausalLMBatch", "FlashCausalLM", "generate_token",
        "prepare_for_prefill", "from_pb", "concatenate", "to_pb",
        "block_tables", "slot_indices", "cu_seqlen_prefill", "cache_lengths",
        "KVCache", "KVScales", "fp8_quantize", "paged_attention",
        "reshape_and_cache", "get_kv_scales", "BLOCK_SIZE", "ATTENTION",
        "PREFIX_CACHING", "PREFILL_CHUNKING", "cuda_graph_warmup",
        # 采样、量化、适配器
        "HeterogeneousNextTokenChooser", "GrammarLogitProcessor",
        "WatermarkLogitsProcessor", "StaticWarper", "get_loader",
        "_QuantizerConfig", "_FP8QuantizerConfig", "HybridFP8UnquantLoader",
        "GPTQWeightsLoader", "GPTQMarlinWeightsLoader", "can_use_gptq_marlin",
        "CompressedTensorsLoader", "Exl2WeightsLoader", "adapter_segments",
        "set_max_prefill_tokens", "get_max_prefill_tokens",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "TGI 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".rs", ".py"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 TGI 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
