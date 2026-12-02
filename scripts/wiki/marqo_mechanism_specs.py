# -*- coding: utf-8 -*-
"""marqo 机制清单（codeload tarball 快照，仓库较小，按真实机制写 10 篇）。

盘点范围：`.cache/repos/marqo` 共 83 个文件；`src/marqo/` 下 38 个 py 文件、
约 7.6k 行（`neural_search/` 12 文件、`s2_inference/` 10 文件、`processing/` 4 文件、
其余 12 个顶层文件），`tests/` 下 33 个 py 文件；无 `.rs` 文件，Rust 侧向量索引
不在此快照内，不编造。

项目定位：Marqo 是「neural search for humans」——以 Python 客户端把
文本/图像切块 → 模型向量化 → OpenSearch k-NN 索引 → 查询向量化 → nested k-NN 检索
封装成一条可调用链。本快照是**客户端库**，真正在服务端执行的是 OpenSearch
（`knn`、`nmslib`、`hnsw`）与模型推理（`clip` / `sbert` / `sbert_onnx` / `hf`）。

三个独有机制面：
- **文档/查询双路径的 chunk 级向量化**：`add_documents()` 把每个字段切成 text_chunks
  与 content_chunks，逐块 `vectorise()` 后塞进 `__chunks` nested 字段；
  `_vector_text_search()` 对每个向量字段发一条 nested knn 查询再按块分数合并。
- **客户端 IndexInfo 缓存**：`index_meta_cache` 把 `{index_name: IndexInfo}` 放在
  Python 进程里，注释自称「band-aid solution」，`search()` 会起后台线程刷新。
- **模型注册表 + 多后端加载器**：`model_registry.load_model_properties()` 把 CLIP /
  SBERT / ONNX / HF / random 模型属性与 loader 类汇成一张表，
  `s2_inference.vectorise()` 以 `(model_name, device)` 为键缓存已加载模型。

边界说明：manifest 不承诺 hybrid / score modifier / filter / Rust k-NN —— 本快照
只有 `SearchMethod.LEXICAL` 与 `SearchMethod.NEURAL` 两种分支，`query.py` 仅一行
docstring，`filter_boxes()` 是图像框过滤而非查询过滤。

源码锚点：`marqo@967d8fa`（codeload tarball，`.cache/repos/marqo`）。
"""

GROUP_ORDER = [
    "A-客户端与配置",
    "B-索引与元数据",
    "C-文档写入",
    "D-检索路径",
    "E-模型与并行",
]

MECHANISM_SPECS = [
    # ============ A-客户端与配置 ============
    {
        "feature_group": "A-客户端与配置",
        "feature": "client-entry",
        "title": "客户端入口与索引门面",
        "page_file": "a01-client-entry.md",
        "boundary": "负责构造 Client / Config / HttpRequests 并把 API 调用转成 HTTP；"
                    "不负责向量化、不负责 OpenSearch 查询构造。",
        "refs": [
            {"path": "src/marqo/client.py",
             "symbols": ["Client", "create_index", "_turn_off_auto_create_index", "_ensure_nltk_setup"]},
            {"path": "src/marqo/index.py",
             "symbols": ["Index", "refresh", "get_document", "get_stats"]},
        ],
    },
    {
        "feature_group": "A-客户端与配置",
        "feature": "http-requests",
        "title": "HTTP 请求与错误归一",
        "page_file": "a02-http-requests.md",
        "boundary": "负责统一 get/post/put/delete、TLS 校验与异常翻译；"
                    "不负责业务逻辑、不负责内容序列化。",
        "refs": [
            {"path": "src/marqo/_httprequests.py",
             "symbols": ["HttpRequests", "send_request", "ALLOWED_OPERATIONS", "OPERATION_MAPPING"]},
            {"path": "src/marqo/config.py",
             "symbols": ["Config", "set_url", "cluster_is_s2search"]},
        ],
    },

    # ============ B-索引与元数据 ============
    {
        "feature_group": "B-索引与元数据",
        "feature": "index-creation",
        "title": "向量索引创建与设置补全",
        "page_file": "b01-index-creation.md",
        "boundary": "负责构造 OpenSearch knn 映射与 neural_settings 默认值；"
                    "不负责写入文档、不负责检索。",
        "refs": [
            {"path": "src/marqo/neural_search/neural_search.py",
             "symbols": ["create_vector_index", "_autofill_neural_settings"]},
            {"path": "src/marqo/neural_search/configs.py",
             "symbols": ["get_default_neural_index_settings"]},
        ],
    },
    {
        "feature_group": "B-索引与元数据",
        "feature": "index-meta-cache",
        "title": "索引元数据缓存与字段映射",
        "page_file": "b02-index-meta-cache.md",
        "boundary": "负责用 IndexInfo 缓存索引模型名、属性与设置，并维护向量字段名；"
                    "不负责建索引、不负责发查询。",
        "refs": [
            {"path": "src/marqo/neural_search/index_meta_cache.py",
             "symbols": ["index_info_cache", "refresh_index", "populate_cache"]},
            {"path": "src/marqo/neural_search/models/index_info.py",
             "symbols": ["IndexInfo", "get_vector_properties", "get_text_properties"]},
            {"path": "src/marqo/neural_search/backend.py",
             "symbols": ["add_customer_field_properties", "get_cluster_indices"]},
        ],
    },

    # ============ C-文档写入 ============
    {
        "feature_group": "C-文档写入",
        "feature": "document-add",
        "title": "文档写入与 chunk 向量化",
        "page_file": "c01-document-add.md",
        "boundary": "负责把文档字段切块、向量化、写入 __chunks 并翻译 bulk 响应；"
                    "不负责检索、不负责模型加载实现。",
        "refs": [
            {"path": "src/marqo/neural_search/neural_search.py",
             "symbols": ["add_documents", "translate_add_doc_response", "_clean_doc"]},
            {"path": "src/marqo/neural_search/utils.py",
             "symbols": ["dicts_to_jsonl", "generate_vector_name"]},
        ],
    },
    {
        "feature_group": "C-文档写入",
        "feature": "input-processing",
        "title": "文本切分与图像 patch",
        "page_file": "c02-input-processing.md",
        "boundary": "负责把文本/图像变成可向量化的块；"
                    "不负责调用模型、不负责写 OpenSearch。",
        "refs": [
            {"path": "src/marqo/processing/text.py",
             "symbols": ["split_text", "_splitting_functions", "_reconstruct_multi_list"]},
            {"path": "src/marqo/processing/image.py",
             "symbols": ["chunk_image", "PatchifySimple", "PatchifyPytorch", "filter_boxes"]},
        ],
    },

    # ============ D-检索路径 ============
    {
        "feature_group": "D-检索路径",
        "feature": "search-dispatch",
        "title": "检索分发与缓存刷新",
        "page_file": "d01-search-dispatch.md",
        "boundary": "负责校验 search 参数、分发 NEURAL/LEXICAL 并后台刷新缓存；"
                    "不负责构造具体查询体、不负责向量化。",
        "refs": [
            {"path": "src/marqo/neural_search/neural_search.py",
             "symbols": ["search", "MAX_RESULT_COUNT", "get_stats", "_clean_doc"]},
            {"path": "src/marqo/neural_search/validation.py",
             "symbols": ["validate_field_name", "validate_doc"]},
        ],
    },
    {
        "feature_group": "D-检索路径",
        "feature": "vector-search",
        "title": "nested k-NN 向量检索",
        "page_file": "d02-vector-search.md",
        "boundary": "负责构造 nested knn 查询、多字段合并与高亮排序；"
                    "不负责词法检索、不负责索引创建。",
        "refs": [
            {"path": "src/marqo/neural_search/neural_search.py",
             "symbols": ["_vector_text_search", "sort_chunks", "format_ordered_docs_simple"]},
            {"path": "src/marqo/neural_search/enums.py",
             "symbols": ["NeuralField", "SearchMethod"]},
        ],
    },

    # ============ E-模型与并行 ============
    {
        "feature_group": "E-模型与并行",
        "feature": "model-registry",
        "title": "模型注册表与推理后端",
        "page_file": "e01-model-registry.md",
        "boundary": "负责按模型名解析 loader、缓存已加载模型并归一化向量输出；"
                    "不负责索引设置、不负责检索。",
        "refs": [
            {"path": "src/marqo/s2_inference/model_registry.py",
             "symbols": ["load_model_properties", "_get_model_load_mappings", "_get_clip_properties"]},
            {"path": "src/marqo/s2_inference/s2_inference.py",
             "symbols": ["vectorise", "_load_model", "_create_model_cache_key", "available_models"]},
        ],
    },
    {
        "feature_group": "E-模型与并行",
        "feature": "onnx-and-parallel",
        "title": "ONNX 推理与并行写入",
        "page_file": "e02-onnx-and-parallel.md",
        "boundary": "负责 ONNX 导出/会话与多进程分片写入；"
                    "不负责模型注册、不负责查询构造。",
        "refs": [
            {"path": "src/marqo/s2_inference/sbert_onnx_utils.py",
             "symbols": ["SBERT_ONNX", "ModelCache", "_get_onnx_provider", "_convert_to_onnx"]},
            {"path": "src/marqo/parallel.py",
             "symbols": ["add_documents_mp", "IndexChunk", "get_processes", "get_device_ids"]},
        ],
    },
]
