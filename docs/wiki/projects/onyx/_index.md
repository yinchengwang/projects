---
project: onyx
page_type: overview
display_name: Onyx
repo: https://github.com/onyx-dot-app/onyx
license: NOASSERTION
language: Python
stars: 33502
stars_as_of: 2026-11-22
refs:
  - path: backend/onyx/connectors/interfaces.py
    symbols: [BaseConnector, LoadConnector, PollConnector, CheckpointedConnector]
  - path: backend/onyx/indexing/indexing_pipeline.py
    symbols: [index_doc_batch, run_indexing_pipeline]
  - path: backend/onyx/document_index/interfaces.py
    symbols: [DocumentIndex, HybridCapable]
  - path: backend/onyx/context/search/pipeline.py
    symbols: [search_pipeline, _build_index_filters]
  - path: backend/onyx/chat/execution.py
    symbols: [ChatTurnExecution, start_chat_turn]
  - path: backend/onyx/chat/citation_processor.py
    symbols: [DynamicCitationProcessor, CodeFenceTracker]
---
## 一句话职责

把公司里的每个知识源接进来、切成块并建索引，再用关键词加向量的混合检索找回来，最后让 LLM 带着可点击的引用回答。

## 机制是什么

**onyx 的价值在于「把 RAG 的四段流水线各自做成可插拔抽象，再在聊天层收束成一次可停止、可续跑的执行」。** 源码锚点 `onyx@2ef7da5`，盘点范围 `backend/` 下 2117 个 Python 文件、约 48.05 万行。

主体骨架是四段：

- **`connectors/`（393 文件 / 11.58 万行）**：拉文档。基类 `BaseConnector` 之下按拉取形态拆成 `LoadConnector`（全量）、`PollConnector`（按时间增量）、`SlimConnector`（只拉 ID）、`SlimConnectorWithPermSync`（ID + 权限）、`CheckpointedConnector`（可续跑），再由 `ConnectorRunner` 抹平成统一的「批次 + 检查点 + 失败」流。
- **`indexing/`（25 / 7.25 千）+ `document_index/`（23 / 1.02 万）**：切块 + 嵌入 + 写索引。`Chunker` 按句子切块并合并大块，`DocumentIndex` 由八个 `abc.ABC`（`SchemaVerifiable` / `Indexable` / `Updatable` / `Deletable` / `HybridCapable` / `IdRetrievalCapable` / `RandomCapable` / `ContentMatchCapable`）组合而成，实现方按真实能力继承，而不是继承一个臃肿大类。
- **`context/search/` + `document_index/`**：检索。`search_pipeline` 把用户身份编译成索引侧 ACL 与 cc-pair 过滤器，`search_runner.search_chunks` 并发跑混合/纯关键词检索并按分数归并，`merge_individual_chunks` 再把 chunk 合成能喂给 LLM 的 section。
- **`chat/`（32 / 1.70 万）**：回答。`ChatTurnExecution` 拥有执行、停止与交付，`DynamicCitationProcessor` 在 token 流里识别 `[1]` / `[1,2]` / `【1】` 并按 `CitationMode` 三态改写。

**第一个独有面是「连接器能力分层」**：拉取形态抽象成能力接口，`ConnectorRunner` 统一批处理与检查点，新增数据源只要实现对应形态。

**第二个独有面是「能力混入组成的索引接口」**：八个 mixin 各管一种能力，OpenSearch 实现按能力挑选继承；这与「一个巨大基类 + 一堆 `if` 分支」是两种完全不同的演化路径。

**第三个独有面是「流式引用改写」**：`DynamicCitationProcessor` 用 `possible_citation_pattern` 暂缓可能未完成的片段、用 `CodeFenceTracker` 跳过代码块，`_process_segment` 的 docstring 写死 `The output does not depend on how the stream splits into tokens.`

**第四个独有面是「对话轮次与浏览器连接解耦」**：`start_chat_turn` 的 docstring 是 `"""Publish response identity and launch work that outlives its stream reader."""`。一次 turn 拆成准备、执行、交付三段，各有独立失败语义；单会话互斥靠缓存租约 `ChatTurnAdmission`，停止、截止时间、续跑都有显式通道。

## 怎么实现的

下面按 **5 个机制域、共 10 篇机制页**组织，每组两篇。

**A 组讲「连接与接入」。** `a01-connector-interface.md` 讲 `BaseConnector` 之下五种拉取形态（全量/增量/只 ID/ID + 权限/可续跑）与 `parse_metadata`、`normalize_url` 等注入钩子。`a02-connector-runner.md` 讲 `ConnectorRunner` 如何把多种形态抹平成一条「批次 + 检查点 + 失败」消费流，`batched_doc_ids` 与 `_separate_batch` 承担去重分批。

**B 组讲「索引与切块」。** `b01-indexing-pipeline.md` 讲 `index_doc_batch` 的端到端流水线：过滤 → 准备 → 切块 → 嵌入 → 写索引，每篇文档要么进索引要么留下失败记录。`b02-chunker.md` 讲 `Chunker` 的句子切块与大块合并、`get_metadata_suffix_for_document_index` 注入标题与元数据前后缀，以及 `MAX_METADATA_PERCENTAGE` 这类边界常量。

**C 组讲「索引抽象与访问控制」。** `c01-document-index.md` 讲 `DocumentIndex` 的八个能力混入与 `get_default_document_index` 默认工厂，`TenantState` 承担多租户隔离。`c02-access-filters.md` 讲 `build_access_filters_for_user` 把身份编译成 ACL 与 cc-pair 过滤器，`censor_chunks_for_user` 在读路径上做二次审查。

**D 组讲「检索管线」。** `d01-search-pipeline.md` 讲 `search_pipeline` 与 `_build_index_filters` 如何合成最终过滤器、把 chunk 合并成 section。`d02-hybrid-retrieval.md` 讲 `search_chunks` 并发跑混合/纯关键词检索，`combine_retrieval_results` 按分数去重归并。

**E 组讲「对话与引用」。** `e01-citation-processor.md` 讲 `DynamicCitationProcessor` 的三态改写、`CodeFenceTracker` 的行级代码块识别，以及正则里嵌套量词的指数回溯陷阱。`e02-chat-turn-execution.md` 讲 `prepare_chat_turn` 如何把请求固化成不可变快照并预留响应身份、`ChatTurnExecution` 如何在独立线程上守住停止与截止时间、`ChatDelivery` 如何同时服务实时读者与可重放缓存，以及 `host_agent_work` 这个「没有 root 的 turn」。

**与主核（多模态数据库内核 `engine/db/`）的关系**：两者在「索引视图与使用视图分离」「能力接口与实现分离」「读时权限审查」「执行所有权与租约」四个问题上同构，但成熟度差距明显。**主核有 `pg_index.indisvalid`（索引状态）、`pg_settings.source`（配置来源）、`pg_locks` 与 `pg_stat_activity.wait_event_type`（等待关系）、`EXPLAIN ANALYZE`（执行路径与耗时），onyx 都没有**——执行状态散在缓存键里，出问题只能靠日志推。

**与 AI 工程的关系**：onyx 的十个机制对 agent 系统直接有用。其一，能力分层让新增数据源不改主流程。其二，索引能力混入让实现方只继承真实能力。其三，读时二次审查让权限变更立即生效。其四，检索与生成粒度分离（chunk vs section）。其五，流式改写必须「输出与 token 切分无关」。其六，元数据包先于文本包。其七，准备/执行/交付三段分离，每段独立定义失败语义。其八，把「执行比连接活得久」当成第一性原则。其九，互斥用租约并显式交接。其十，引用号与停止状态都要按执行单元记账。
## 关键取舍

**onyx 最重要的取舍是「流水线分段 + 能力分层」，而不是一个包办一切的大类。** 连接器按拉取形态拆、索引按能力拆、聊天按准备/执行/交付拆——**换实现不改主流程**。

**第二个取舍是「读时权限二次审查」。** `build_access_filters_for_user` 在检索入口编译 ACL，`censor_chunks_for_user` 在读路径再过一遍——**权限变更不必等重新索引**。

**第三个取舍是「流式输出与 token 切分无关」。** `DynamicCitationProcessor` 用暂缓窗口与 `final=True` 收尾，把「网络/模型怎么切 token」这个不可控变量完全隔离掉。

**第四个取舍是「执行比连接活得久」。** `ChatTurnExecution` 用非 daemon 控制线程 + 缓存流缓冲，让断线重连只重放不重算，代价是内存与缓存 IO 翻倍。

**第五个取舍是「先预留身份再执行、先放会话再关流」。** 停止请求因而总能定位到目标，客户端看到结束就能立刻再发——**可观测性排在使用之前**。

**而有一处主核明显更强：「系统的当前状态与历史要能被直接查询」。** 主核有 `pg_stat_activity`、`pg_locks`、`EXPLAIN ANALYZE`、`pg_settings.source`；onyx 的执行状态散在缓存键（租约、停止标记、流缓冲）里，没有统一视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/connectors/interfaces.py` | `BaseConnector` / `LoadConnector` / `PollConnector` | 连接器能力分层 |
| `backend/onyx/connectors/connector_runner.py` | `ConnectorRunner` | 批次与检查点编排 |
| `backend/onyx/indexing/indexing_pipeline.py` | `index_doc_batch` | 单批次端到端索引 |
| `backend/onyx/indexing/chunker.py` | `Chunker` | 句子切块与大块合并 |
| `backend/onyx/document_index/interfaces.py` | `DocumentIndex` / `HybridCapable` | 索引能力混入 |
| `backend/onyx/context/search/preprocessing/access_filters.py` | `build_access_filters_for_user` | 身份到 ACL 的编译 |
| `backend/onyx/context/search/pipeline.py` | `search_pipeline` | 过滤器合成与 chunk 合并 |
| `backend/onyx/context/search/retrieval/search_runner.py` | `search_chunks` | 混合检索与结果归并 |
| `backend/onyx/chat/process_message.py` | `prepare_chat_turn` / `run_chat_turn` | 轮次准备与非流式入口 |
| `backend/onyx/chat/execution.py` | `ChatTurnExecution` / `start_chat_turn` | 执行、停止与交付 |
| `backend/onyx/chat/citation_processor.py` | `DynamicCitationProcessor` | 流式引用改写 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 官方文档](https://docs.onyx.app/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)

## 与主核 / AI 的关系

**检索视图与使用视图分离。** `Chunker` 产出的 chunk 用于检索，`search_pipeline.merge_individual_chunks` 合成的 section 用于生成——对应主核「索引用于找、堆表用于用」。

**能力接口与实现分离。** `DocumentIndex` 的八个 mixin 对应主核的 SPI / spi 层：接口声明能力，实现方按能力注册。差别是 onyx 靠 Python 多继承，主核靠显式函数表与分层门禁。

**读时审查与 MVCC 可见性。** `censor_chunks_for_user` 在读路径二次过滤，对应主核用 `xmin`/`xmax` 判断某行在某时刻是否可见——都是「读的时候再决定能不能给你」。

**执行所有权与租约。** `ChatTurnAdmission` 用缓存租约与显式 `release(hand_off=...)` 实现单会话互斥，对应主核的锁表与 buffer pool pin。差距是主核的锁关系可查（`pg_locks` / `wait_event_type`），onyx 的租约状态只存在缓存键里。

**但有一处成熟度差距值得主核与 agent 特别警惕：「生命周期、配置来源、执行路径要能查询」。** 主核有 `pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE`，onyx 三者都没有。**系统当前处于什么状态、为什么这样、跑了什么，必须能回答。**

**对 AI 工程，onyx 的十个机制可直接转化为工程纪律**：能力分层、能力混入、读时审查、检索/生成粒度分离、流式改写与 token 切分无关、元数据先于数据、执行与连接解耦、三段失败语义分离、租约互斥与交接、停止与引用按单元记账。
