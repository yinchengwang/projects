---
project: anythingllm
feature: pgvector
title: PGVector 提供者
page_type: feature
schema_version: 1
refs:
  - path: server/utils/vectorDbProviders/pgvector/index.js
    symbols: [PGVector, validateExistingEmbeddingTableSchema, sanitizeForJsonb, createTableSql, validateConnection, performSimilaritySearch, sanitizedMetadata, operator, tableName]
---
## 一句话职责

把 PGVector 作为向量库后端接入：校验连接与表结构、清洗 JSONB 元数据、用余弦距离做相似度检索，并在事务中批量写入向量。

## 机制是什么

`PGVector extends VectorDatabase`（859 行）是抽象接口最完整的实现之一。它解决了三件具体问题：

1. **表结构校验**：`validateExistingEmbeddingTableSchema(pgClient, tableName)` 查 `information_schema.columns`，逐列检查 `id`/`namespace`/`embedding`/`metadata`/`created_at` 的存在与类型，缺列或类型不符直接抛错；
2. **JSONB 清洗**：`sanitizeForJsonb(value)` 递归剔除字符串里的 NUL 与 C0 控制字符（保留 tab/LF/CR），避免 Postgres 报「unsupported Unicode escape sequence」；
3. **相似度检索**：`operator` 表把 l2/innerProduct/cosine/l1/hamming/jaccard 映射到 pgvector 的 `<->`/`<#>` /`<=>` /`<+>` /`<~>` /`<%>`，`similarityResponse` 用 `embedding <=> $1 AS _distance` 排序。

表名默认是 `anythingllm_vectors`（`PGVector.tableName()` 读 `PGVECTOR_TABLE_NAME`），连接串读 `PGVECTOR_CONNECTION_STRING`。`createTableSql(dimensions)` 建的表结构固定为 `id UUID PRIMARY KEY, namespace TEXT, embedding vector(N), metadata JSONB, created_at TIMESTAMP`。

## 怎么实现的

**连接校验** `validateConnection({ connectionString, tableName })` 用 `Promise.race([connectionPromise, timeoutPromise])` 实现 30 秒超时（`connectionTimeout = 30_000`）。timeoutPromise 在 30 秒后 resolve 一个带错误信息的对象；connectionPromise 连上后查 `pg_catalog.pg_tables`，若目标表已存在就调用 `validateExistingEmbeddingTableSchema`。注意它用 `finally { await pgClient.end() }` 保证连接释放。

**结构校验**的 `expectedSchema` 数组里，每列有 `validation(dataType)` 函数：`id` 要求 `uuid`、`namespace` 要求 `text`、`embedding` 只检查存在（`!!dataType`）、`metadata` 要求 `jsonb`、`created_at` 用 `includes("timestamp")` 宽松匹配。注释原话「Extra columns are allowed but the minimum exact columns are required to be present」——允许扩展列。

**相似度检索** `similarityResponse` 拼 SQL：`SELECT embedding <=> $1 AS _distance, metadata FROM "table" WHERE namespace = $2 ORDER BY _distance ASC LIMIT $3`。拿到行后：`distanceToSimilarity` 把 cosine distance 转成 [0,1] 相似度（distance >= 1 归零，负数用 `1 - Math.abs(distance)`）；低于 `similarityThreshold` 的跳过；`filterIdentifiers` 包含 `sourceIdentifier(item.metadata)` 的跳过（日志「A source was filtered from context as it's parent document is pinned.」）；其余进 `contextTexts` / `sourceDocuments` / `scores`。

**批量写入** `updateOrCreateCollection` 先 `BEGIN`，逐条 `INSERT`，`COMMIT`；异常时 `ROLLBACK` 并抛错。每条插入前都调 `sanitizeForJsonb(submission.metadata)` 得到 `sanitizedMetadata`。`createTableIfNotExists` 先执行 `CREATE EXTENSION IF NOT EXISTS vector` 再建表。

## 关键取舍

**源码事实：** `server/utils/vectorDbProviders/pgvector/index.js`（859 行）定义 `class PGVector extends VectorDatabase`；`connectionTimeout = 30_000`；`operator` 把 cosine 映射为 `<=>`；`getTablesSql` 查 `pg_catalog.pg_tables`，`getEmbeddingTableSchemaSql` 查 `information_schema.columns`；`sanitizeForJsonb` 注释说明剔除 NUL/控制字符「to prevent Postgres errors like 'unsupported Unicode escape sequence'」；`validateExistingEmbeddingTableSchema` 的注释「Extra columns are allowed but the minimum exact columns are required」；`similarityResponse` 用 `ORDER BY _distance ASC LIMIT $3`，`distanceToSimilarity` 注释「Distances at or past orthogonal floor at 0 so unrelated chunks can never clear a similarity threshold」；`updateOrCreateCollection` 用 BEGIN/COMMIT/ROLLBACK。

**架构推论：** 「校验已有表结构」让用户自带表也能接入，但只检查最小列集，允许更多列——灵活性与严格性折中。

**架构推论：** 「JSONB 清洗」是写入前的防御性归一化，把脏数据挡在数据库错误之外；递归处理数组/对象，代价是每次写入都要遍历 metadata。

**架构推论：** 「cosine distance 归零」把正交及反向距离截断为 0 相似度，保证无关块不会误过阈值——领域知识固化在代码里。

**架构推论：** 「手工 BEGIN/COMMIT」让一批向量原子写入，但逐条 `INSERT` 而非批量 `unnest`，大批量时网络往返多。

**而有一处主核明显更强：「相似度检索的执行路径要可观测」。** 这里拼接 SQL 后直接执行，没有 `EXPLAIN ANALYZE` 级别的计划与耗时视图；PG 自身提供 `EXPLAIN (ANALYZE, BUFFERS)` 与 `pg_stat_statements`，能看到索引是否被使用、实际扫描行数——这个 provider 只是 PG 的客户端，没利用这些能力。

对 agent 工程最直接的价值有五条。其一，**「接入外部存储前校验 schema」**：agent 的工具后端要先验结构。其二，**「写入前清洗」**：agent 传给外部系统的参数要归一化。其三，**「领域知识固化」**：相似度阈值语义要写进代码。其四，**「批量写入要事务化」**：agent 的批量操作要原子。其五，**「执行路径可观测」**：agent 的检索要能看计划与耗时。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/vectorDbProviders/pgvector/index.js` | `PGVector` | PGVector 后端（859 行） |
| `server/utils/vectorDbProviders/pgvector/index.js` | `validateConnection` | 30 秒超时连接校验 |
| `server/utils/vectorDbProviders/pgvector/index.js` | `validateExistingEmbeddingTableSchema` | 最小列集校验 |
| `server/utils/vectorDbProviders/pgvector/index.js` | `sanitizeForJsonb` / `sanitizedMetadata` | JSONB 控制字符清洗 |
| `server/utils/vectorDbProviders/pgvector/index.js` | `performSimilaritySearch` / `operator` / `tableName` | 相似度检索与表名 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [PGVector 提供者源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/vectorDbProviders/pgvector/index.js)
- [pgvector 距离操作符文档](https://github.com/pgvector/pgvector#querying)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`PGVector` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）的关系最直接——它本身就是 PG 的一个客户端，但**只用了 PG 的存储与查询能力，没有用它的可观测性与约束体系**。

**「表结构校验」对应 `information_schema` 与 `pg_catalog`。** `validateExistingEmbeddingTableSchema` 查 `information_schema.columns` 逐列比对，正是 PG 系统目录的用法；不同的是 PG 自己用这些目录做 planning，这里只做一次性接入校验。

**「JSONB 清洗」对应 TOAST 与输入函数。** JSONB 在入库时会做规范化，这里的 `sanitizeForJsonb` 是应用层的预处理——**「数据库会拒绝的脏数据提前清洗」**，但 PG 的类型系统本来就能拒绝部分非法输入。

**「相似度排序」对应 `ORDER BY ... LIMIT` 与索引扫描。** `embedding <=> $1` 如果没有 HNSW/IVFFlat 索引会退化为全表扫描；PG 提供 `EXPLAIN (ANALYZE, BUFFERS)` 查看是否命中索引，这里没有对应观测。

**「手工事务」对应 PG 的 `BEGIN/COMMIT` 与 WAL。** 逐条 `INSERT` 都在一个事务里，原子性有保证；PG 的 WAL 与 `pg_stat_activity.wait_event_type` 能看到事务等待，这个 provider 看不到。

**「距离归零」对应域约束的语义固化。** `distanceToSimilarity` 把正交及以上归零，类似 `CHECK (score >= 0)` 的语义内置。

对 agent 工程的价值：其一，**「接入前校验 schema」**：工具后端先验结构。其二，**「写入前清洗」**：参数归一化。其三，**「领域知识固化」**：阈值语义写进代码。其四，**「批量事务化」**：批量操作原子。其五，**「执行路径可观测」**：用 `EXPLAIN ANALYZE` 级别的视图看检索。
