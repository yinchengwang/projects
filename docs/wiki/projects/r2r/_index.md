---
project: r2r
page_type: overview
display_name: R2R
repo: https://github.com/SciPhi-AI/R2R
license: MIT
language: Python
stars: 8106
stars_as_of: 2026-11-23
refs:
  - path: py/core/main/assembly/factory.py
    symbols: [R2RProviderFactory]
  - path: py/core/providers/database/chunks.py
    symbols: [PostgresChunksHandler]
  - path: py/core/main/services/retrieval_service.py
    symbols: [RetrievalService]
---
## 一句话职责

生产级 RAG 平台：把每层能力做成可替换 Provider，统一装配后提供混合检索、工作流摄取、图谱构建与带引用的生成。

## 机制是什么

**R2R 的架构核心是「一切皆 Provider」**——数据库、认证、加密、邮件、嵌入、LLM、OCR、摄取、编排、调度十类 provider，各有多实现，由 `R2RProviderFactory` 统一实例化，`R2RBuilder` 装配成六类 Service 与十个 Router。

**第一个独有面是「摄取与检索双栈」**：摄取端是 `R2RIngestionProvider` 的 36 种默认解析器 + 可选增强解析器（PDF 的 ocr/unstructured/zerox），配递归/字符切分；检索端是 `PostgresChunksHandler` 的 pgvector 语义检索 + tsvector 全文检索 + RRF 融合，INT1 量化走「二值粗排 20 倍候选 → 原始向量精排」两阶段。

**第二个独有面是「Hatchet durable workflow」**：摄取、图谱抽取、聚类、社区摘要、实体去重都用 `@workflow` / `@step` / `@failure` 声明，按用户或集合 id 做 GROUP_ROUND_ROBIN 限流；文档状态落数据库、失败统一收敛到 FAILED。

**第三个独有面是「图谱 + agent 工具」**：图构建把集合级任务 fan-out 成文档级子工作流，社区摘要按 100 个一批派生；agent 侧用 `ToolRegistry` 自动发现内置/用户工具（用户覆盖内置），`CitationTracker` 在 SSE 流上做引用 span 的「检查即标记」去重。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 装配与配置（2 篇）**、**B 摄取与切分（2 篇）**、**C 编排与存储检索（2 篇）**、**D 检索策略与生成（2 篇）**、**E 图与智能体（2 篇）**。

**A 组讲「配置如何变成对象」。** 工厂那一篇讲 **`create_providers` 的 override 优先装配**、*两套嵌入维度的启动期一致性检查*、*`extra_fields` 展开进子类 Config*、*`R2RBuilder` 用 `globals()` 反射构造服务*。配置那一篇讲 **`InnerConfig.create` 的已知/未知字段分流**、*`Provider.__init__` 构造即校验*、*`AsyncSyncMeta` 元类自动生成同步方法*、*流式调用不能关 event loop*。

**B 组讲「文件如何变成 chunk」。** 解析器那一篇讲 **`DEFAULT_PARSERS` 36 项与 `EXTRA_PARSERS` 增强项**、*覆盖式解析的一页一 chunk*、*空内容仅 warning*、*所有解析器吃同一组依赖的 FIXME*。切分那一篇讲 **1024/512 递归切分默认值**、*override 用 `is not None` 判断*、*两种实现两种抛错桩*、*单次覆盖不动全局*。

**C 组讲「任务如何编排、向量如何检索」。** 编排那一篇讲 **`@step(retries=0)` 的大单体 parse**、*状态机落数据库*、*限流 key 兜底随机 UUID*、*失败统一标记*。混合检索那一篇讲 **生成列 `fts tsvector`**、*RRF 名次融合与惩罚名次*、*二值粗排 20 倍候选*、*维度冲突拒绝启动*。

**D 组讲「查询如何选择、回答如何带引用」。** 策略那一篇讲 **basic/hyde/rag_fusion 三路分派**、*未知策略兜底 basic*、*一次嵌入喂两路*、*k=60 的 RRF 累加*。生成那一篇讲 **`Source ID [短ID]` 提示词**、*提示词从数据库取*、*`CitationTracker` 检查即标记*、*首次带 payload 重复带 span*。

**E 组讲「图与 agent 扩展」。** 图那一篇讲 **四个工作流与双向序列化转换器**、*集合级 fan-out 到文档级*、*已构建拒绝要求 reset*、*社区摘要按 100 分批*。工具那一篇讲 **用户工具覆盖内置**、*上下文强制注入*、*set 去重工具名*、*按 token 比例截断结果*。

**盘点范围**：全仓 307 个源码文件、88,642 行（*`py/` 273 文件/79,692 行、`js/` 32 文件/8,806 行*）；主要分区 `core/main/` 20,136 行、`core/providers/` 18,393 行、`tests/` 15,481 行、`sdk/` 约 7,600 行。*migrations / docs / js / tests 不建页*。

## 关键取舍

**R2R 最重要的取舍是「Provider 化 + 装配根集中」。** 所有外部能力通过 factory 注入，**override 优先让测试与生产共用装配路径**。

**第二个取舍是「状态落数据库、编排靠外部引擎」。** 文档状态机在 PG 里，工作流在 Hatchet 里——**UI 好查状态，但两个状态源可能不一致**。

**第三个取舍是「检索多路融合用 RRF」。** 语义与全文量纲不同，**用名次而非分数融合**；量化检索用粗排扩候选再精排。

**第四个取舍是「引用与工具扩展靠注册表 + 短 ID」。** 工具用户覆盖内置，**引用用 UUID 前 7 位降低 token，但幻觉引用不会被约束层拒绝**。

**与主核（多模态数据库内核）的关系**：**两者在「配置来源、索引状态、执行路径、并发锁、引用有效性」五个问题上同构，但成熟度差距明显**。**PG 有 `pg_settings.source`、`pg_index.indisvalid`、`EXPLAIN ANALYZE`、`pg_locks`、外键约束，R2R 都没有对应视图**——**「系统当前处于什么状态、为什么这样、跑了什么」必须能回答**。

**与 AI 工程的关系**：**R2R 的十个机制对 agent 系统直接有用**。*其一，**「装配根集中化」**；*其二，**「配置字段分流」**；*其三，**「单次覆盖隔离」**；*其四，**「工作流状态落盘」**；*其五，**「多召回用 RRF」**；*其六，**「引用检查即标记」**；*其七，**「工具用户覆盖内置」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/assembly/factory.py` | `R2RProviderFactory` | 十类 provider 统一工厂 |
| `py/core/main/assembly/builder.py` | `R2RBuilder` | provider → service → router 装配 |
| `py/core/base/providers/base.py` | `ProviderConfig` | 配置字段分流与校验 |
| `py/core/providers/ingestion/r2r/base.py` | `R2RIngestionProvider` | 解析器注册与切分 |
| `py/core/main/orchestration/hatchet/ingestion_workflow.py` | `HatchetIngestFilesWorkflow` | 文件摄取工作流 |
| `py/core/providers/database/chunks.py` | `PostgresChunksHandler` | 混合检索与索引 |
| `py/core/main/services/retrieval_service.py` | `RetrievalService` | 检索策略与 RAG 生成 |
| `py/core/utils/__init__.py` | `CitationTracker` | 流式引用去重 |
| `py/core/base/agent/tools/registry.py` | `ToolRegistry` | 工具发现与注入 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 官方文档](https://r2r-docs.sciphi.ai/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [GraphRAG 论文（arXiv:2404.16130）](https://arxiv.org/abs/2404.16130)

## 与主核 / AI 的关系

R2R 的十个机制与主核在五个核心问题上给出同构答案，但成熟度差距明显——**这五个同构点恰好是本项目机制页的骨架**。

**其一，配置来源。** `create_providers` 的 override 分支对应 PG 的 `pg_settings.source`——**「值从哪来」要能回答**，但 R2R 没有运行时视图。

**其二，索引状态。** `create_index` 直接拼 SQL 执行，对应 PG 的 `pg_index.indisvalid` / `indisready`——**索引构建状态要可查询**。

**其三，执行路径。** `search()` 的字符串分派对应 PG 的 `EXPLAIN ANALYZE`——**「为什么走这条路、代价多少」要可解释**。

**其四，并发锁。** `graph_cluster_status` 状态枚举对应 PG 的 `pg_locks` / `wait_event_type`——**「谁在构建、等什么」要可观测**。

**其五，引用有效性。** `CitationTracker` 的短 ID 前缀匹配对应 PG 的外键 `REFERENCES` 检查——**「引用是否真实存在」要在约束层强制**。

对 AI 工程最直接的价值有七条。其一，**「装配根集中化」**：依赖在一个 factory 创建。其二，**「配置字段分流」**：配置容忍未知字段。其三，**「单次覆盖隔离」**：请求级参数不改全局。其四，**「工作流状态落盘」**：长任务进度持久化。其五，**「多召回用 RRF」**：名次融合多路径。其六，**「引用检查即标记」**：流式事件去重。其七，**「工具用户覆盖内置」**：扩展用命名空间优先级。
