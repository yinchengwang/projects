---
project: anythingllm
feature: vector-db-interface
title: 向量库提供者接口
page_type: feature
schema_version: 1
refs:
  - path: server/utils/vectorDbProviders/base.js
    symbols: [VectorDatabase, connect, heartbeat, totalVectors, namespaceCount, addDocumentToNamespace, performSimilaritySearch, similarityResponse, curateSources]
---
## 一句话职责

定义所有向量库后端必须实现的统一契约，让聊天与摄取代码不依赖任何具体数据库。

## 机制是什么

AnythingLLM 支持 PGVector、LanceDB、Weaviate、Chroma、Astra、Milvus、Qdrant、Pinecone 等十余种向量库。支撑这种可插拔性的核心是一个**纯抽象类** `VectorDatabase`（202 行）：

- 构造函数里 `if (this.constructor === VectorDatabase) throw new Error("VectorDatabase cannot be instantiated directly")`——显式禁止直接实例化；
- 每个方法体都是 `throw new Error("Must be implemented by provider")`，唯独 `logger` 有实现；
- 契约覆盖连接（`connect`/`heartbeat`）、统计（`totalVectors`/`namespaceCount`）、命名空间（`namespace`/`hasNamespace`/`namespaceExists`）、写入删除（`addDocumentToNamespace`/`deleteDocumentFromNamespace`/`deleteVectorsInNamespace`）、检索（`performSimilaritySearch`/`similarityResponse`）、管理（`reset`/`namespace-stats`/`delete-namespace`）、结果整理（`curateSources`）。

这个契约的关键不是「方法多」，而是**输入输出形状统一**：`performSimilaritySearch` 约定返回 `{ contextTexts: string[], sources: any[], message: string|boolean }`，`similarityResponse` 约定返回 `{ contextTexts, sourceDocuments, scores }`。聊天主流程只认这两个形状，所以换后端不用改编排代码。

## 怎么实现的

`VectorDatabase` 用 JS 的 class 语法实现「接口」语义：没有 `interface` 关键字，就靠构造函数抛错 + 每个方法抛错来强制子类覆盖。`get name()` 返回基类名 `"VectorDatabase"`，子类（如 `PGVector`）各自 override 为自己的名字，供日志前缀 `[VectorDB::${this.name}]` 使用。

两个检索方法的分工值得注意：

- `performSimilaritySearch({ namespace, input, LLMConnector, similarityThreshold = 0.25, topN = 4, filterIdentifiers = [] })` 是**高层入口**：provider 在这里做输入文本的向量化、调用底层 `similarityResponse`、整理成统一形状；
- `similarityResponse({ client, namespace, queryVector, similarityThreshold, topN, filterIdentifiers })` 是**低层原语**：接收已经算好的 queryVector，只负责数据库查询与阈值过滤。

参数默认值是契约的一部分：`similarityThreshold = 0.25`、`topN = 4` 在所有 provider 间保持一致。`filterIdentifiers` 是字符串数组，用于排除已固定的文档（pinned docs）——这是跨 provider 的统一语义。

`curateSources(sources)` 把检索结果整理成前端可展示的来源格式。基类没有实现它，说明各后端返回的 metadata 形状差异被允许存在，但必须在 provider 内归一。

## 关键取舍

**源码事实：** `server/utils/vectorDbProviders/base.js`（202 行）定义 `class VectorDatabase`，构造函数原文「VectorDatabase cannot be instantiated directly」；每个方法抛 `"Must be implemented by provider"`；`performSimilaritySearch` 的默认参数 `similarityThreshold = 0.25, topN = 4, filterIdentifiers = []`，JSDoc 约定返回 `{contextTexts: string[], sources: any[], message: string|boolean}`；`similarityResponse` 约定返回 `{contextTexts: string[], sourceDocuments: any[], scores: number[]}`；`logger` 用 `[VectorDB::${this.name}]` 前缀。

**架构推论：** 「抛错式接口」比 TypeScript `interface` 更松——子类可以漏实现某个方法而不被发现，只在运行时调用时才炸；这是 JS 动态类型的代价。

**架构推论：** 「高低层检索分离」把向量化成本与查询成本切开，provider 可以复用 `similarityResponse` 做不同输入源的检索。

**架构推论：** 「统一默认阈值 0.25 / topN 4」让工作区配置在各后端语义一致，但不同后端的距离度量不同（余弦/L2），阈值含义其实不完全可比。

**架构推论：** 「curateSources 各自定义」承认 metadata 形状无法统一，把归一化成本留在 provider 边界，避免上层被污染。

**而有一处主核明显更强：「接口要有运行时合规检查」。** 这里没有测试或机制保证每个 provider 真的实现了全部方法；PG 的 `pg_catalog.pg_proc` 与 `information_schema` 能查询函数签名与参数类型，**接口合规性可查**。

对 agent 工程最直接的价值有五条。其一，**「抽象基类统一工具接口」**：agent 的工具后端要有统一契约。其二，**「禁止直接实例化」**：抽象层不能被误用。其三，**「输入输出形状是契约」**：agent 的工具返回要结构化。其四，**「高低层分离」**：agent 的检索与排序要可替换。其五，**「接口合规要可验证」**：agent 的工具注册要有运行时校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/vectorDbProviders/base.js` | `VectorDatabase` | 向量库抽象基类（202 行） |
| `server/utils/vectorDbProviders/base.js` | `connect` / `heartbeat` | 连接与探活契约 |
| `server/utils/vectorDbProviders/base.js` | `addDocumentToNamespace` | 写入契约 |
| `server/utils/vectorDbProviders/base.js` | `performSimilaritySearch` | 高层检索契约 |
| `server/utils/vectorDbProviders/base.js` | `similarityResponse` / `curateSources` | 低层检索与来源归一 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [VectorDatabase 基类源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/vectorDbProviders/base.js)
- [pgvector 项目](https://github.com/pgvector/pgvector)
- [PostgreSQL information_schema 文档](https://www.postgresql.org/docs/current/information-schema.html)

## 与主核 / AI 的关系

`VectorDatabase` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**如何给多种后端定义统一的可替换契约**」这个问题上同构。

**「抽象基类」对应 PG 的 SPI 与 `TableAmRoutine`。** `VectorDatabase` 用抛错方法定义 provider 必须实现的函数集；PG 用 `TableAmRoutine` 函数指针表定义表访问方法的契约，两者都是**「接口即函数集合」**。

**「禁止直接实例化」对应 PG 的抽象类型与 `NO INHERIT`。** 构造函数抛错保证不会有人把基类当实现用；PG 用类型系统与继承约束保证类似纪律。

**「高低层检索分离」对应 PG 的 `ExecutorRun` 与 `seqfetch`。** 高层负责计划与上下文准备，低层负责实际扫描；`performSimilaritySearch` 做向量化与整理，`similarityResponse` 做数据库查询——同一分层思路。

**「统一默认阈值」对应 `pg_settings` 的默认值。** `similarityThreshold = 0.25` / `topN = 4` 是全局默认，与 PG 的 GUC 默认值同构，但 PG 提供 `pg_settings.source` 追溯来源，这里没有。

**「curateSources 各自定义」对应 PG 的输出函数（output function）。** 每种类型自定义文本表示，但必须能被统一消费。

**「接口合规不可查」是差距。** PG 有 `pg_proc` / `pg_attribute` 可查询完整签名，这里只能靠代码审查。

对 agent 工程的价值：其一，**「抽象基类统一接口」**：工具后端可插拔。其二，**「禁止直接实例化」**：抽象层不被误用。其三，**「返回形状是契约」**：agent 工具输出结构化。其四，**「高低层分离」**：检索与排序可替换。其五，**「接口合规可验证」**：注册时校验方法齐全。
