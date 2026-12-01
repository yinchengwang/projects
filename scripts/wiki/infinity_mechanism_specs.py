# -*- coding: utf-8 -*-
"""infinity 机制清单（高性能 embedding/rerank 推理服务）。

盘点范围：codeload tarball 717 文件，无 .git 元数据（锚点用快照标识 4b43d88）。
核心 Python 包 `libs/infinity_emb/infinity_emb/` 51 个 py 文件、8147 行；
另有 Rust v3 工程 `libs/infinity-v3/`（core/router/backends 约 4.2 万行 Rust）。
`client_infinity/`（生成的客户端）、`embed_package/`（薄包装）、tests/、infra/、docs/ 不建页。

项目定位：把 SentenceTransformers / HF Optimum ONNX / CTranslate2 / Neuron 等异构
embedding 后端统一到一个异步引擎后面，提供 OpenAI 兼容 REST API。核心卖点是
**动态 batching + 按 token 数优先级的队列**、**多模型多副本部署**、
**磁盘向量缓存与推理竞速**、**量化与设备自动选择**。

三个独有机制面：
1. **动态 batching 三段流水线**：`CustomFIFOQueue.pop_optimal_batches` 按长度排序取批，
   `ModelWorker` 的 pre/core/post 三段线程各司其职，`batch_delay` 让 GPU 与 CPU 重叠；
2. **cache 与推理竞速**：`Cache.aget_complete` 用 diskcache 与 future 赛跑，命中直接
   `item.complete()`，未命中异步回填；
3. **similarity 为 V3 Rust 侧独立端点**：`similarity_inner` 把 source + candidates 合成
   一次 embed 请求，用 `f32::cosine` 算 1 - cosine 距离（V2 Python 侧无此端点）。

源码锚点：`infinity@tarball-snapshot`（`.cache/repos/infinity`，无 .git）。
"""

GROUP_ORDER = [
    "A-引擎与调度",
    "B-模型适配器",
    "C-批处理与队列",
    "D-API与多模态",
    "E-配置与优化",
]

MECHANISM_SPECS = [
    # ============ A-引擎与调度 ============
    {
        "feature_group": "A-引擎与调度",
        "feature": "async-engine",
        "title": "异步引擎与模型数组",
        "page_file": "a01-async-engine.md",
        "boundary": "负责引擎生命周期与多模型按名路由；"
                    "不负责具体模型实现、不负责 HTTP 协议。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/engine.py",
             "symbols": ["AsyncEmbeddingEngine", "AsyncEngineArray", "from_args", "astart",
                         "astop", "embed", "rerank", "classify", "image_embed",
                         "audio_embed", "overload_status", "_assert_running"]},
        ],
    },
    {
        "feature_group": "A-引擎与调度",
        "feature": "model-selection",
        "title": "模型类型判定与副本选择",
        "page_file": "a02-model-selection.md",
        "boundary": "负责从 config.json 判定任务类型并实例化副本；"
                    "不负责请求调度、不负责 HTTP。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/inference/select_model.py",
             "symbols": ["get_engine_type_from_config", "select_model"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/utils.py",
             "symbols": ["EmbedderEngine", "RerankEngine", "PredictEngine",
                         "ImageEmbedEngine", "AudioEmbedEngine"]},
        ],
    },

    # ============ B-模型适配器 ============
    {
        "feature_group": "B-模型适配器",
        "feature": "transformer-adapters",
        "title": "Transformer 统一适配器接口",
        "page_file": "b01-transformer-adapters.md",
        "boundary": "负责定义 pre/core/post 三段接口与能力声明；"
                    "不负责具体后端实现、不负责调度。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/transformer/abstract.py",
             "symbols": ["BaseTransformer", "BaseEmbedder", "BaseCrossEncoder",
                         "encode_pre", "encode_core", "encode_post", "run_warmup"]},
        ],
    },
    {
        "feature_group": "B-模型适配器",
        "feature": "embedding-backends",
        "title": "Embedding 多后端实现",
        "page_file": "b02-embedding-backends.md",
        "boundary": "负责 ST / ONNX / CTranslate2 三种 embedding 后端；"
                    "不负责 rerank、不负责设备策略。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py",
             "symbols": ["SentenceTransformerPatched", "_infinity_tokenizer",
                         "tokenize_lengths", "mode_colbert", "encode_core", "encode_post"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/embedder/optimum.py",
             "symbols": ["OptimumEmbedder", "encode_pre", "encode_post"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/utils_optimum.py",
             "symbols": ["mean_pooling", "cls_token_pooling", "normalize",
                         "optimize_model", "get_onnx_files"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/embedder/ct2.py",
             "symbols": ["CT2SentenceTransformer", "CT2Transformer", "compute_type"]},
        ],
    },
    # ============ C-批处理与队列 ============
    {
        "feature_group": "C-批处理与队列",
        "feature": "dynamic-batching",
        "title": "动态批处理与三段流水线",
        "page_file": "c01-dynamic-batching.md",
        "boundary": "负责批次组装与 pre/core/post 三段流水线；"
                    "不负责模型实现、不负责 tokenize 算法本身。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/inference/batch_handler.py",
             "symbols": ["BatchHandler", "ModelWorker", "_schedule",
                         "_publish_towards_model", "_preprocess_batch", "_core_batch",
                         "_postprocess_batch", "spawn", "shutdown", "is_overloaded"]},
        ],
    },
    {
        "feature_group": "C-批处理与队列",
        "feature": "priority-queue",
        "title": "按 token 长度的优先队列",
        "page_file": "c02-priority-queue.md",
        "boundary": "负责按输入长度排序与 future 结果归并；"
                    "不负责模型推理、不负责缓存内容。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/inference/queue.py",
             "symbols": ["CustomFIFOQueue", "pop_optimal_batches",
                         "ResultKVStoreFuture", "wait_for_response"]},
            {"path": "libs/infinity_emb/infinity_emb/primitives.py",
             "symbols": ["get_inner_item", "EmbeddingInner", "ReRankInner"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/utils.py",
             "symbols": ["get_lengths_with_tokenize", "length_tokenizer"]},
        ],
    },
    # ============ D-API与多模态 ============
    {
        "feature_group": "D-API与多模态",
        "feature": "rest-api",
        "title": "FastAPI 服务与 OpenAI 兼容层",
        "page_file": "d01-rest-api.md",
        "boundary": "负责 REST 端点、鉴权、限流与错误映射；"
                    "不负责模型推理、不负责批处理。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/infinity_server.py",
             "symbols": ["create_server", "lifespan", "_resolve_engine", "_models",
                         "_embeddings", "_rerank", "validate_token", "Instrumentator"]},
            {"path": "libs/infinity_emb/infinity_emb/fastapi_schemas/pymodels.py",
             "symbols": ["MultiModalOpenAIEmbedding", "OpenAIEmbeddingResult",
                         "to_embeddings_response", "get_modality"]},
        ],
    },
    {
        "feature_group": "D-API与多模态",
        "feature": "rerank-similarity",
        "title": "重排与相似度计算",
        "page_file": "d02-rerank-similarity.md",
        "boundary": "负责 rerank 分数后处理与 V3 相似度端点；"
                    "不负责分类训练、不负责向量检索索引。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/inference/batch_handler.py",
             "symbols": ["rerank", "RerankReturnType"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/crossencoder/torch.py",
             "symbols": ["CrossEncoderPatched", "encode_pre", "encode_core", "truncation"]},
            {"path": "libs/infinity-v3/router/src/http/server.rs",
             "symbols": ["similarity_inner", "SimilarityRequest", "f32::cosine"]},
        ],
    },
    # ============ E-配置与优化 ============
    {
        "feature_group": "E-配置与优化",
        "feature": "device-quantization",
        "title": "设备选择与量化配置",
        "page_file": "e01-device-quantization.md",
        "boundary": "负责设备自动探测与量化策略；"
                    "不负责具体模型算子、不负责 HTTP 配置。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/args.py",
             "symbols": ["EngineArgs", "update_loading_strategy", "from_env"]},
            {"path": "libs/infinity_emb/infinity_emb/inference/loading_strategy.py",
             "symbols": ["get_loading_strategy", "get_loading_strategy_torch",
                         "_validate_availale_device_ids"]},
            {"path": "libs/infinity_emb/infinity_emb/transformer/quantization/interface.py",
             "symbols": ["quant_interface", "quant_embedding_decorator",
                         "_create_statistics_embedding"]},
        ],
    },
    {
        "feature_group": "E-配置与优化",
        "feature": "vector-cache",
        "title": "磁盘向量缓存与竞速",
        "page_file": "e02-vector-cache.md",
        "boundary": "负责 diskcache 与推理 future 竞速回填；"
                    "不负责批处理调度、不负责 API 层。",
        "refs": [
            {"path": "libs/infinity_emb/infinity_emb/inference/caching_layer.py",
             "symbols": ["Cache", "aget_complete", "_pre_hash", "_consume_queue"]},
            {"path": "libs/infinity_emb/infinity_emb/inference/queue.py",
             "symbols": ["ResultKVStoreFuture", "wait_for_response"]},
        ],
    },
]
