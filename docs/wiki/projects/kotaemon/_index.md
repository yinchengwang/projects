---
project: kotaemon
page_type: overview
display_name: kotaemon
repo: https://github.com/Cinnamon/kotaemon
license: Apache-2.0
language: Python
stars: 25924
stars_as_of: 2026-11-22
refs:
  - path: libs/kotaemon/kotaemon/indices/base.py
    symbols: [BaseIndexing, BaseRetrieval]
  - path: libs/kotaemon/kotaemon/indices/qa/citation.py
    symbols: [CitationPipeline]
  - path: libs/ktem/ktem/reasoning/base.py
    symbols: [BaseReasoning]
---
## 一句话职责

开源可自托管的 RAG 知识平台：把 RAG 每段流水线做成可替换组件，并在应用层装配成完整问答。

## 机制是什么

**kotaemon 的价值在于「把 RAG 的每一段流水线都做成一个可替换的组件」**，**并且区分两个层次**：

- **`libs/kotaemon/`（库层）**：**可复用的 RAG 构件**——Reader / Transformer / Splitter / Embedding / Reranking / LLM / Retrieval / QA；
- **`libs/ktem/`（应用层）**：**把构件装配成完整应用的编排层**——Index / Reasoning / LLM Manager / MCP Manager / 页面。

**核心抽象是 `BaseComponent`**——**所有流水线节点都继承它**，**都有 `run()` / `invoke()`**。**索引、检索、QA、引用各自是一条 pipeline**，**可以互相转换**（`BaseIndexing.to_retrieval_pipeline()` / `to_qa_pipeline()`）。

**第二个独有面是「引用溯源（CitationPipeline）」**——**用 LLM function calling 强制模型「用原文的词」给出引用**（`tool_choice="required"`）——**让引用成为结构化输出而非自由文本**。

**第三个独有面是「句子窗口切分」**——**检索用小句子、生成返回上下文窗口**，**检索粒度与生成粒度分离**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 组件与文档处理（2 篇）**、**B 索引与检索（2 篇）**、**C 模型抽象（2 篇）**、**D 问答与引用（2 篇）**、**E 应用编排（2 篇）**。

**A 组讲「文档进入」。** 文档读取器那一篇讲 **`AutoReader` 两级查找**（*直接 import 优先、download_loader 兜底*），*通过 dict 中转把第三方 Document 转成自己的类型*，*Reader 抽象屏蔽格式差异*。切分器那一篇讲 **`TokenSplitter`（定长+overlap）与 `SentenceWindowSplitter`（句子窗口）**，*`window`/`original_text` 两个 metadata 支撑「检索粒度与生成粒度分离」*，*复用 LlamaIndex 实现做薄封装*。

**B 组讲「索引与检索」。** 索引管线那一篇讲 **`DocTransformer` / `BaseIndexing` / `BaseRetrieval` 三个接口**，*索引管线能转成检索/QA 管线*，*`LlamaIndexDocTransformerMixin` 必须放第一个父类（MRO 有语义）*，*应用层 `BaseIndex` 含 UI 与设置*。证据准备那一篇讲 **裁剪到 32000 + 标注来源 `(Page N)` + 识别四种证据形态**，*用 TokenSplitter 做截断*，*表格限量 5 个*，*partial 绑定 tokenizer 配置*。

**C 组讲「模型抽象」。** 嵌入与重排那一篇讲 **两个极小基类**（*`invoke`/`ainvoke` 同步异步双接口、输入归一化幂等*），*过滤也算重排*。LLM 那一篇讲 **`BaseLLM` 四种调用形态（invoke/ainvoke/stream/astream）+ LangChain 互操作桥**，*LLMManager 把「配置当种子、数据库当真相」*，*只在不存在时插入保证启动幂等*。

**D 组讲「问答与引用」。** 引用抽取那一篇讲 **pydantic schema 转 function tool + `tool_choice="required"` 强制引用**，*tools_pydantic 自定义字段*，*协议约束 + 提示词配合两层*。带上下文问答那一篇讲 **`AnswerWithContextPipeline` 用 Node + default_callback 做懒依赖注入**，*三套模板对应三种证据形态*，*可选能力前置声明*。

**E 组讲「应用编排」。** 推理管线那一篇讲 **`BaseReasoning` 持有五种上下文**（*retrievers/settings/message/conversation id/history*），*类级 get_info() 让管线可枚举*，*应用层有状态、库层无状态*。MCP 那一篇讲 **MCPManager 配置 CRUD + 数据库持久化**，*变更后全量重载缓存*，*管理与执行分离（88 行小类）*，*工具名前缀隔离命名空间*。

**盘点范围**：`libs/` 下 242 个 py 文件、约 3.34 万行（*`ktem/ktem/` 1.66 万/90 文件、`kotaemon/kotaemon/` 1.54 万/137 文件*）。*`ktem_tests/` 与 `templates/` 不建页。*

## 关键取舍

**kotaemon 最重要的取舍是「组件化而非单体」。** 每段 RAG 流水线都是可替换的 `BaseComponent`，**换实现不改主流程**。

**第二个取舍是「库层纯算法、应用层管生命周期」。** `kotaemon/` 只做构件，`ktem/` 管数据库、UI、设置与会话——**分层清晰**。

**第三个取舍是「引用强制结构化」。** `tool_choice="required"` 让「跳过引用」在协议层不可能，**把正确性从提示词提升到协议**。

**第四个取舍是「配置即数据」。** LLMManager 与 MCPManager 都把配置存进数据库，**用户修改能持久、启动幂等**。

**与主核（多模态数据库内核）的关系**：**两者在「检索视图与使用视图分离」「结构化关系强制」「配置种子 vs 运行时真相」「命名空间隔离」「状态视图」五个问题上同构**，*但成熟度差距明显*。**PG 有 `pg_index.indisvalid` 的索引状态、`pg_settings.source` 的配置来源、`EXPLAIN ANALYZE` 的执行路径，kotaemon 都没有**——**「生命周期、配置来源、执行路径要能查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：**kotaemon 的六个机制对 agent 系统直接有用**。*其一，**「应用层有状态、库层组件无状态」**——*agent 编排层持有会话上下文*。*其二，**「结构化输出强制格式」**——*agent 关键输出用 function calling*。*其三，**「引用有效性要能被验证」**——*agent 引用要校验真实存在*。*其四，**「溯源信息在正确环节注入」**——*agent 证据要带来源*。*其五，**「策略要可被发现」**——*agent 的推理模式要能枚举*。*其六，**「外部工具可用性要能被探测」**——*agent 工具健康状态要可查*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/loaders/base.py` | `AutoReader` | 文档读取器 |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `SentenceWindowSplitter` | 句子窗口切分 |
| `libs/kotaemon/kotaemon/indices/base.py` | `BaseIndexing` / `BaseRetrieval` | 索引与检索接口 |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `PrepareEvidencePipeline` | 证据准备 |
| `libs/kotaemon/kotaemon/embeddings/base.py` | `BaseEmbeddings` | 嵌入抽象 |
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `CitationPipeline` | 引用抽取 |
| `libs/kotaemon/kotaemon/indices/qa/citation_qa.py` | `AnswerWithContextPipeline` | 带上下文问答 |
| `libs/ktem/ktem/reasoning/base.py` | `BaseReasoning` | 推理管线 |
| `libs/ktem/ktem/mcp/manager.py` | `MCPManager` | MCP 配置管理 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 文档](https://cinnamon.github.io/kotaemon/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [MCP 协议规范](https://modelcontextprotocol.io/introduction)

## 与主核 / AI 的关系

kotaemon 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，检索视图与使用视图分离。** `SentenceWindowSplitter` 的 `original_text`（检索用小句子）对应 PG 索引的键，`window`（生成用大上下文）对应堆表行——**「索引用于找、堆表用于用」**。

**其二，结构化关系强制。** `CitationPipeline` 用 `tool_choice="required"` 强制引用字段，与 PG 的外键约束同构——**「引用关系在约束层强制」**，**但 kotaemon 只强制格式、不校验引用是否真的存在**。

**其三，配置种子 vs 运行时真相。** LLMManager / MCPManager 把配置存数据库、只在不存在时插入，与 PG 的 `postgresql.conf` + `ALTER SYSTEM` + `pg_settings.source` 同构——**「用户修改要能持久且不被覆盖」**。

**其四，命名空间隔离。** `MCP_TOOL_PREFIX = "[MCP] "` 与 PG 的 schema / `search_path` 同构——**「不同来源的对象要可区分」**。

**其五，状态视图。** `BaseReasoning` 声明「能访问历史」、`BaseIndex` 有 `on_create/on_delete/on_start`，与 PG 的会话状态与索引生命周期同构。

**但有一处成熟度差距值得主核与 agent 特别警惕：「生命周期、配置来源、执行路径要能查询」。** **PG 有 `pg_index.indisvalid`（索引构建状态）、`pg_settings.source`（配置来源）、`EXPLAIN ANALYZE`（执行路径与耗时），kotaemon 三者都没有**——**「系统当前处于什么状态、为什么这样、跑了什么」必须能回答**。

**对 AI 工程，kotaemon 的六个机制直接可用。** 其一，**「应用层有状态、库层组件无状态」**：agent 编排层持有会话上下文。其二，**「结构化输出强制格式」**：agent 关键输出用 function calling。其三，**「引用有效性要能被验证」**：agent 引用要校验真实存在。其四，**「溯源信息在正确环节注入」**：agent 证据要带来源。其五，**「策略要可被发现」**：agent 的推理模式要能枚举。其六，**「外部工具可用性要能被探测」**：agent 工具健康状态要可查。**
