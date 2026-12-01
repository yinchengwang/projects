# -*- coding: utf-8 -*-
"""QAnything 机制清单（网易有道开源本地知识库问答系统）。

盘点范围：整仓 364 个文本文件、约 5.52 万行；其中核心 Python 后端
`qanything_kernel/` 222 个 py 文件、约 2.85 万行（其余为 front_end/ 121 文件
2.27 万行、docs/ 1547 行、scripts/ 1146 行）。机制页只建后端，前端不建页。
后端分区：`core/`（问答、检索、解析）、`connector/`（ embedding / rerank /
llm / mysql / milvus / faiss）、`dependent_server/`（ embedding / rerank /
ocr / pdf / insert 五个独立服务）、`utils/`（解析、切分、通用工具）、
`qanything_server/`（Sanic API）。

QAnything 的定位是「可私有化部署的本地知识库问答（RAG）系统」：把文档
解析、向量化、检索、重排、LLM 生成拆成一组可独立启动的服务，由一条
异步入库流水线和一条同步问答流水线串起来。

**三个独有机制面**：

- **多层分块（parse_pdf.py）**：PDF 版面解析产出 block→para，短段落反复
  合并；入库时再生成 `real_text` / `enriched_text` / `VIRT-` 虚拟块 /
  `SUB-` 句级子块 —— **「检索粒度」与「生成粒度」彻底分离**。
- **父子块检索（parent_retriever.py）**：子块进 Milvus 做向量检索，命中后
  用 id 回 MySQL docstore 取父块全文；并叠加 ES 关键词检索去重合流 ——
  **「小块召回、大块喂给 LLM」的经典 RAG 优化**。
- **异步批处理队列（embedding/rerank_async_backend.py）**：mini_batch=1
  入队、按 0.01s 超时凑批、线程池跑 ONNX 推理、Future 精准回填 ——
  **把高并发小请求合并成大批次的工程实现**。

源码锚点：`qanything@0698b62`（`.cache/repos/qanything`）。
"""

GROUP_ORDER = [
    "A-文档摄入与切分",
    "B-索引与检索",
    "C-模型服务",
    "D-问答编排",
    "E-服务与工程化",
]

MECHANISM_SPECS = [
    # ============ A-文档摄入与切分 ============
    {
        "feature_group": "A-文档摄入与切分",
        "feature": "pdf-parse",
        "title": "PDF 版面解析与多层分块",
        "page_file": "a01-pdf-parse.md",
        "boundary": "负责把 PDF 解析服务的层级 JSON 变成 para/chunk，并在入库时生成虚拟块与句级子块；"
                    "不负责向量化、不负责检索。",
        "refs": [
            {"path": "qanything_kernel/utils/parse_pdf.py",
             "symbols": ["pdf2paras", "process_1_block", "merge_conj_short_paras",
                         "paras2chunks", "save_chunks_to_db"]},
        ],
    },
    {
        "feature_group": "A-文档摄入与切分",
        "feature": "file-ingest",
        "title": "多格式文件接入与元数据注入",
        "page_file": "a02-file-ingest.md",
        "boundary": "负责按扩展名把文件路由到不同 loader，处理表格切片与元数据注入；"
                    "不负责 PDF 版面解析、不负责向量化。",
        "refs": [
            {"path": "qanything_kernel/core/retriever/general_document.py",
             "symbols": ["LocalFileForInsert", "split_file_to_docs", "table_process", "inject_metadata"]},
            {"path": "qanything_kernel/utils/splitter/chinese_text_splitter.py",
             "symbols": ["ChineseTextSplitter", "split_text"]},
        ],
    },

    # ============ B-索引与检索 ============
    {
        "feature_group": "B-索引与检索",
        "feature": "parent-retriever",
        "title": "父子块混合检索",
        "page_file": "b01-parent-retriever.md",
        "boundary": "负责用子块召回、回查父块全文，并合流 ES 关键词结果；"
                    "不负责向量生成、不负责 LLM 生成。",
        "refs": [
            {"path": "qanything_kernel/core/retriever/parent_retriever.py",
             "symbols": ["SelfParentRetriever", "_aget_relevant_documents", "aadd_documents",
                         "ParentRetriever", "get_retrieved_documents"]},
        ],
    },
    {
        "feature_group": "B-索引与检索",
        "feature": "vector-store",
        "title": "Milvus 向量存储与集合缓存",
        "page_file": "b02-vector-store.md",
        "boundary": "负责 Milvus 集合的建表、批量写入与按 kb_id 分区检索，以及在线集合的 LRU 缓存；"
                    "不负责切分、不负责重排。",
        "refs": [
            {"path": "qanything_kernel/core/retriever/vectorstore.py",
             "symbols": ["SelfMilvus", "_should_flush", "aadd_texts", "VectorStoreMilvusClient"]},
            {"path": "qanything_kernel/connector/database/milvus/milvus_cache.py",
             "symbols": ["MilvusLRUCache", "evict", "get", "put"]},
        ],
    },

    # ============ C-模型服务 ============
    {
        "feature_group": "C-模型服务",
        "feature": "embedding-rerank",
        "title": "嵌入与重排的异步批处理",
        "page_file": "c01-embedding-rerank.md",
        "boundary": "负责 embedding/rerank 的客户端批处理与服务端 ONNX 异步队列推理；"
                    "不负责索引、不负责检索决策。",
        "refs": [
            {"path": "qanything_kernel/dependent_server/embedding_server/embedding_async_backend.py",
             "symbols": ["EmbeddingAsyncBackend", "process_queue", "embed_documents"]},
            {"path": "qanything_kernel/dependent_server/rerank_server/rerank_async_backend.py",
             "symbols": ["RerankAsyncBackend", "tokenize_preproc", "sigmoid", "get_rerank_async"]},
            {"path": "qanything_kernel/connector/embedding/embedding_for_online_client.py",
             "symbols": ["YouDaoEmbeddings", "aembed_documents"]},
            {"path": "qanything_kernel/connector/rerank/rerank_for_online_client.py",
             "symbols": ["YouDaoRerank", "arerank_documents"]},
        ],
    },
    {
        "feature_group": "C-模型服务",
        "feature": "llm-chain",
        "title": "LLM 抽象与多轮问题改写",
        "page_file": "c02-llm-chain.md",
        "boundary": "负责定义 LLM 统一生成接口并把带历史的追问改写成独立问题；"
                    "不负责检索、不负责 prompt 组装。",
        "refs": [
            {"path": "qanything_kernel/connector/llm/base/base.py",
             "symbols": ["AnswerResult", "BaseAnswer", "generatorAnswer"]},
            {"path": "qanything_kernel/connector/llm/llm_for_openai_api.py",
             "symbols": ["OpenAILLM", "generatorAnswer"]},
            {"path": "qanything_kernel/core/chains/condense_q_chain.py",
             "symbols": ["RewriteQuestionChain", "condense_q_chain"]},
        ],
    },

    # ============ D-问答编排 ============
    {
        "feature_group": "D-问答编排",
        "feature": "qa-pipeline",
        "title": "端到端问答编排",
        "page_file": "d01-qa-pipeline.md",
        "boundary": "负责串联问题改写、检索、重排、FAQ 短路与流式生成；"
                    "不负责单条检索实现、不负责模型推理。",
        "refs": [
            {"path": "qanything_kernel/core/local_doc_qa.py",
             "symbols": ["LocalDocQA", "get_knowledge_based_answer", "get_source_documents",
                         "generate_response"]},
        ],
    },
    {
        "feature_group": "D-问答编排",
        "feature": "context-budget",
        "title": "上下文预算与证据重组",
        "page_file": "d02-context-budget.md",
        "boundary": "负责按 token 预算裁剪证据、把 chunk 聚合成整篇文档并用 KD 树定位图文引用；"
                    "不负责检索、不负责生成。",
        "refs": [
            {"path": "qanything_kernel/core/local_doc_qa.py",
             "symbols": ["reprocess_source_documents", "generate_prompt", "aggregate_documents",
                         "incomplete_table", "calculate_relevance_optimized"]},
            {"path": "qanything_kernel/utils/general_utils.py",
             "symbols": ["deduplicate_documents", "cosine_similarity"]},
        ],
    },

    # ============ E-服务与工程化 ============
    {
        "feature_group": "E-服务与工程化",
        "feature": "insert-worker",
        "title": "异步入库状态机与任务分片",
        "page_file": "e01-insert-worker.md",
        "boundary": "负责用 gray/yellow/green/red 状态机驱动文件入库并按 worker 分片领取任务；"
                    "不负责文件解析细节、不负责问答。",
        "refs": [
            {"path": "qanything_kernel/dependent_server/insert_files_serve/insert_files_server.py",
             "symbols": ["process_data", "check_and_process", "setup_workers"]},
            {"path": "qanything_kernel/core/retriever/docstrore.py",
             "symbols": ["MysqlStore", "mset", "mget"]},
        ],
    },
    {
        "feature_group": "E-服务与工程化",
        "feature": "api-security",
        "title": "Sanic API 路由与路径安全",
        "page_file": "e02-api-security.md",
        "boundary": "负责注册问答 API 路由、启动时初始化核心对象，并阻止用户文件名越出上传根目录；"
                    "不负责业务逻辑、不负责模型推理。",
        "refs": [
            {"path": "qanything_kernel/qanything_server/sanic_api.py",
             "symbols": ["init_local_doc_qa", "start_server_and_open_browser"]},
            {"path": "qanything_kernel/utils/path_security.py",
             "symbols": ["validate_filename", "safe_join"]},
        ],
    },
]
