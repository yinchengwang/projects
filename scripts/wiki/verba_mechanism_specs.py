# -*- coding: utf-8 -*-
"""Verba 机制清单（阶段 2D 第二个项目）。

盘点范围：`goldenverba/` 下 54 个 py 文件、约 8294 行
（`components/` 约 6500 行、`server/` 1248 行、`verba_manager.py` 827 行）。

Verba 是 Weaviate 官方的「用户友好 RAG UI」，它的价值在于**把 RAG 的五种组件做成
可枚举、可选择、可配置的能力目录**，并显式暴露「这个组件现在能不能用」。

核心抽象在 `components/interfaces.py`：

- **`VerbaComponent`**：**所有组件的基类**，**带 `get_meta()` / `check_available()`**；
- **五种组件接口**：`Reader` / `Embedding` / `Chunker` / `Retriever` / `Generator`；
- **每种组件有若干实现**（**Reader 7 种、Chunker 8 种、Embedder 8 种、Retriever 1 种、Generator 9 种**）。

**这个设计的独特点在于「能力元数据是一等公民」**：

`VerbaComponent.get_meta()` 返回 `name` / `variables`（需要的环境变量）/
`library`（需要的库）/ `description` / `type` / `config`（配置 schema）/
`available`（**当前环境是否满足依赖**）。**前端直接根据 `available` 决定组件是否可选**。

**第二个独有面是 `VerbaManager`**——**「管理所有组件」的总控**（**827 行**），
配套 `components/managers.py`（1289 行）里的 `WeaviateManager` 与五个 `XxxManager`
（ReaderManager / ChunkerManager / EmbeddingManager / RetrieverManager / GeneratorManager）。

**第三个独有面是 `WindowRetriever`**——**检索 chunk 后按「窗口」把相邻 chunk
加入上下文**，**并用 `Threshold` 只对高分 chunk 应用窗口**——**这是 kotaemon
SentenceWindowSplitter 的另一种实现形态**。

源码锚点：`verba@70b6cfb`（`.cache/repos/verba`）。
"""

GROUP_ORDER = [
    "A-组件接口与元数据",
    "B-读取与切分",
    "C-嵌入与检索",
    "D-生成与编排",
    "E-存储与服务",
]

MECHANISM_SPECS = [
    # ============ A-组件接口与元数据 ============
    {
        "feature_group": "A-组件接口与元数据",
        "feature": "interfaces",
        "title": "组件接口与能力探测",
        "page_file": "a01-interfaces.md",
        "boundary": "负责定义五种组件的基类与能力元数据；"
                    "不负责具体实现、不负责存储。",
        "refs": [
            {"path": "goldenverba/components/interfaces.py",
             "symbols": ["VerbaComponent", "Reader", "Embedding", "Chunker",
                         "Retriever", "Generator"]},
        ],
    },
    {
        "feature_group": "A-组件接口与元数据",
        "feature": "document",
        "title": "文档与块模型",
        "page_file": "a02-document.md",
        "boundary": "负责定义 Document 与 Chunk 两种核心数据结构；"
                    "不负责存储、不负责切分算法。",
        "refs": [
            {"path": "goldenverba/components/document.py", "symbols": ["Document"]},
            {"path": "goldenverba/components/chunk.py", "symbols": ["Chunk"]},
        ],
    },

    # ============ B-读取与切分 ============
    {
        "feature_group": "B-读取与切分",
        "feature": "reader",
        "title": "文档读取器",
        "page_file": "b01-reader.md",
        "boundary": "负责把文件/URL/代码仓库转成 Document；"
                    "不负责切分、不负责嵌入。",
        "refs": [
            {"path": "goldenverba/components/reader/BasicReader.py",
             "symbols": ["BasicReader"]},
            {"path": "goldenverba/components/reader/GitReader.py",
             "symbols": ["GitReader"]},
        ],
    },
    {
        "feature_group": "B-读取与切分",
        "feature": "chunker",
        "title": "切分器",
        "page_file": "b02-chunker.md",
        "boundary": "负责把 Document 切成 Chunk（含语义切分）；"
                    "不负责读取、不负责检索。",
        "refs": [
            {"path": "goldenverba/components/chunking/SemanticChunker.py",
             "symbols": ["SemanticChunker"]},
            {"path": "goldenverba/components/chunking/RecursiveChunker.py",
             "symbols": ["RecursiveChunker"]},
        ],
    },

    # ============ C-嵌入与检索 ============
    {
        "feature_group": "C-嵌入与检索",
        "feature": "embedding",
        "title": "嵌入器",
        "page_file": "c01-embedding.md",
        "boundary": "负责把文档与查询转成向量；"
                    "不负责切分、不负责存储。",
        "refs": [
            {"path": "goldenverba/components/embedding/OpenAIEmbedder.py",
             "symbols": ["OpenAIEmbedder"]},
            {"path": "goldenverba/components/embedding/WeaviateEmbedder.py",
             "symbols": ["WeaviateEmbedder"]},
        ],
    },
    {
        "feature_group": "C-嵌入与检索",
        "feature": "window-retriever",
        "title": "窗口检索器",
        "page_file": "c02-window-retriever.md",
        "boundary": "负责混合检索并按窗口扩展上下文；"
                    "不负责嵌入、不负责生成。",
        "refs": [
            {"path": "goldenverba/components/retriever/WindowRetriever.py",
             "symbols": ["WindowRetriever"]},
        ],
    },

    # ============ D-生成与编排 ============
    {
        "feature_group": "D-生成与编排",
        "feature": "generator",
        "title": "生成器",
        "page_file": "d01-generator.md",
        "boundary": "负责把检索到的上下文与问题转成回答；"
                    "不负责检索、不负责存储。",
        "refs": [
            {"path": "goldenverba/components/generation/OpenAIGenerator.py",
             "symbols": ["OpenAIGenerator"]},
            {"path": "goldenverba/components/generation/OllamaGenerator.py",
             "symbols": ["OllamaGenerator"]},
        ],
    },
    {
        "feature_group": "D-生成与编排",
        "feature": "verba-manager",
        "title": "组件总控",
        "page_file": "d02-verba-manager.md",
        "boundary": "负责注册、枚举并调度所有组件；"
                    "不负责具体组件实现、不负责底层存储。",
        "refs": [
            {"path": "goldenverba/verba_manager.py",
             "symbols": ["VerbaManager", "ClientManager"]},
        ],
    },

    # ============ E-存储与服务 ============
    {
        "feature_group": "E-存储与服务",
        "feature": "managers",
        "title": "组件管理器",
        "page_file": "e01-managers.md",
        "boundary": "负责五类组件的注册管理与 Weaviate 连接；"
                    "不负责组件实现、不负责 API 路由。",
        "refs": [
            {"path": "goldenverba/components/managers.py",
             "symbols": ["WeaviateManager", "ReaderManager", "ChunkerManager",
                         "EmbeddingManager", "RetrieverManager", "GeneratorManager"]},
        ],
    },
    {
        "feature_group": "E-存储与服务",
        "feature": "server-types",
        "title": "服务与数据契约",
        "page_file": "e02-server-types.md",
        "boundary": "负责 HTTP 层的数据结构与日志/批处理辅助；"
                    "不负责 RAG 逻辑、不负责存储。",
        "refs": [
            {"path": "goldenverba/server/types.py",
             "symbols": ["Credentials", "ConversationItem", "ChunksPayload"]},
            {"path": "goldenverba/server/helpers.py",
             "symbols": ["LoggerManager", "BatchManager"]},
        ],
    },
]
