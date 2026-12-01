# -*- coding: utf-8 -*-
"""kotaemon 机制清单（阶段 2D 第一个项目）。

盘点范围：`libs/` 下 242 个 py 文件、约 3.34 万行
（`ktem/ktem/` 1.66 万/90 文件、`kotaemon/kotaemon/` 1.54 万/137 文件）。

kotaemon 是一个「开源、可自托管的 RAG 知识平台」，它的价值在于**把 RAG 的每一段
流水线都做成一个可替换的组件**，并且区分了两个层次：

- **`libs/kotaemon/`（库层）**：**可复用的 RAG 构件**——Reader / Transformer /
  Splitter / Embedding / Reranking / LLM / Retrieval / QA；
- **`libs/ktem/`（应用层）**：**把这个构件装配成完整应用的编排层**——
  Index / Reasoning / LLM Manager / MCP Manager / 页面。

**核心抽象是 `BaseComponent`**——**所有流水线节点都继承它**，**都有 `run()` /
`invoke()`**。**索引、检索、QA、引用各自是一条 pipeline**，**可以互相转换**
（`BaseIndexing.to_retrieval_pipeline()` / `to_qa_pipeline()`）。

**第二个独有面是「引用溯源（CitationPipeline）」**：**它用 LLM 的 function calling
强制模型「用原文的词」给出引用**（`tool_choice="required"` + `CiteEvidence` pydantic
schema）——**这是「让引用成为结构化输出而非自由文本」的典型实现**。

**第三个独有面是「Splitter 家族」**：**TokenSplitter / SentenceWindowSplitter**——
**句子窗口切分是「检索句子、返回上下文窗口」这一经典 RAG 优化的实现**。

源码锚点：`kotaemon@9ad3e4e`（`.cache/repos/kotaemon`）。
"""

GROUP_ORDER = [
    "A-组件与文档处理",
    "B-索引与检索",
    "C-模型抽象",
    "D-问答与引用",
    "E-应用编排",
]

MECHANISM_SPECS = [
    # ============ A-组件与文档处理 ============
    {
        "feature_group": "A-组件与文档处理",
        "feature": "reader",
        "title": "文档读取器",
        "page_file": "a01-reader.md",
        "boundary": "负责把多种格式的文件读成统一的文档对象；"
                    "不负责切分、不负责索引。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/loaders/base.py",
             "symbols": ["BaseReader", "AutoReader", "LIReaderMixin"]},
        ],
    },
    {
        "feature_group": "A-组件与文档处理",
        "feature": "splitter",
        "title": "文本切分器",
        "page_file": "a02-splitter.md",
        "boundary": "负责把文档切成检索单元（token 或句子窗口）；"
                    "不负责读取、不负责索引。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/indices/splitters/__init__.py",
             "symbols": ["BaseSplitter", "TokenSplitter", "SentenceWindowSplitter"]},
        ],
    },

    # ============ B-索引与检索 ============
    {
        "feature_group": "B-索引与检索",
        "feature": "indexing",
        "title": "索引与检索管线",
        "page_file": "b01-indexing.md",
        "boundary": "负责定义索引/检索的接口与互相转换；"
                    "不负责具体切分、不负责模型调用。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/indices/base.py",
             "symbols": ["DocTransformer", "LlamaIndexDocTransformerMixin",
                         "BaseIndexing", "BaseRetrieval"]},
            {"path": "libs/ktem/ktem/index/base.py", "symbols": ["BaseIndex"]},
        ],
    },
    {
        "feature_group": "B-索引与检索",
        "feature": "retrieval-pipeline",
        "title": "证据准备管线",
        "page_file": "b02-retrieval-pipeline.md",
        "boundary": "负责把检索到的文档整理成可喂给 LLM 的证据上下文；"
                    "不负责向量索引、不负责生成。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/indices/qa/format_context.py",
             "symbols": ["PrepareEvidencePipeline"]},
        ],
    },

    # ============ C-模型抽象 ============
    {
        "feature_group": "C-模型抽象",
        "feature": "embeddings-reranking",
        "title": "嵌入与重排抽象",
        "page_file": "c01-embeddings-reranking.md",
        "boundary": "负责定义嵌入与重排模型的最小接口；"
                    "不负责具体实现、不负责索引。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/embeddings/base.py",
             "symbols": ["BaseEmbeddings"]},
            {"path": "libs/kotaemon/kotaemon/rerankings/base.py",
             "symbols": ["BaseReranking"]},
        ],
    },
    {
        "feature_group": "C-模型抽象",
        "feature": "llm",
        "title": "LLM 抽象与管理",
        "page_file": "c02-llm.md",
        "boundary": "负责定义 LLM 最小接口并在应用层管理多模型配置；"
                    "不负责生成逻辑、不负责检索。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/llms/base.py", "symbols": ["BaseLLM"]},
            {"path": "libs/ktem/ktem/llms/manager.py", "symbols": ["LLMManager"]},
        ],
    },

    # ============ D-问答与引用 ============
    {
        "feature_group": "D-问答与引用",
        "feature": "citation",
        "title": "引用抽取管线",
        "page_file": "d01-citation.md",
        "boundary": "负责用结构化输出从上下文抽取带原文引用的证据；"
                    "不负责检索、不负责最终回答。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/indices/qa/citation.py",
             "symbols": ["CiteEvidence", "CitationPipeline"]},
        ],
    },
    {
        "feature_group": "D-问答与引用",
        "feature": "qa-pipeline",
        "title": "带上下文问答",
        "page_file": "d02-qa-pipeline.md",
        "boundary": "负责把证据与问题组合成带引用的回答；"
                    "不负责证据准备、不负责索引。",
        "refs": [
            {"path": "libs/kotaemon/kotaemon/indices/qa/citation_qa.py",
             "symbols": ["AnswerWithContextPipeline"]},
        ],
    },

    # ============ E-应用编排 ============
    {
        "feature_group": "E-应用编排",
        "feature": "reasoning",
        "title": "推理管线",
        "page_file": "e01-reasoning.md",
        "boundary": "负责编排单条用户消息的完整处理流程；"
                    "不负责具体检索器实现、不负责 UI。",
        "refs": [
            {"path": "libs/ktem/ktem/reasoning/base.py", "symbols": ["BaseReasoning"]},
        ],
    },
    {
        "feature_group": "E-应用编排",
        "feature": "mcp",
        "title": "MCP 工具管理",
        "page_file": "e02-mcp.md",
        "boundary": "负责管理 MCP 工具的注册与调用；"
                    "不负责推理编排、不负责数据索引。",
        "refs": [
            {"path": "libs/ktem/ktem/mcp/manager.py", "symbols": ["MCPManager"]},
            {"path": "libs/ktem/ktem/mcp/db.py", "symbols": ["BaseMCPTable", "MCPTable"]},
        ],
    },
]
