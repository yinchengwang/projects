---
project: r2r
feature: hybrid-search
title: 混合检索与量化索引
page_type: feature
schema_version: 1
refs:
  - path: py/core/providers/database/chunks.py
    symbols: [PostgresChunksHandler, hybrid_search, HybridSearchIntermediateResult, quantize_vector_to_binary, create_index]
  - path: py/core/providers/database/base.py
    symbols: [SemaphoreConnectionPool, PostgresConnectionManager]
---
## 一句话职责

在 PostgreSQL 上把 pgvector 语义检索与 tsvector 全文检索用 RRF 融合，并支持 INT1 量化的两阶段检索。

## 机制是什么

**`PostgresChunksHandler` 是 R2R 检索的存储底座**（1309 行），核心表 `chunks` 同时有 `vec vector`、`vec_binary bit`（INT1 量化时）、`text`、`metadata JSONB`、以及**生成列 `fts tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED`**。

**混合检索 = 语义检索 + 全文检索 + RRF 融合**。`hybrid_search()` 分别调 `semantic_search()` 与 `full_text_search()`，用 `HybridSearchIntermediateResult`（TypedDict，含 `semantic_rank` / `full_text_rank` / `rrf_score`）做归并。

**INT1 量化走两阶段检索**：第一阶段用二值向量 + hamming/jaccard 距离取 `limit * 20` 个候选，**第二阶段用原始 `vec` 向量精排**——**「粗排扩候选、精排保质量」**。

**索引创建支持 IVFFlat / HNSW / auto**：`create_index()` 的 `auto` 实际解析成 `hnsw`，并且**禁止 auto 配 index_arguments**——**参数与方法必须匹配**。

## 怎么实现的

`create_tables()` 里有**启动期的维度一致性守卫**：查 `pg_attribute.atttypmod` 找 `vec` 列维度，若与配置维度冲突就抛 `ValueError("Dimension mismatch ... You must use the same dimension for existing tables.")`——**不允许改维度复用旧表**。还会检查旧表名并提示运行 `r2r db upgrade`。

`hybrid_search()` 的 RRF 公式：

```python
semantic_score = 1 / (rrf_k + hyb_result["semantic_rank"])
full_text_score = 1 / (rrf_k + hyb_result["full_text_rank"])
hyb_result["rrf_score"] = (
    semantic_score * semantic_weight + full_text_score * full_text_weight
) / (semantic_weight + full_text_weight)
```

**缺失的一侧用 `semantic_limit` / `full_text_limit` 作为「惩罚名次」**——**不在结果里就给一个靠后的名次，而不是直接丢弃**。还会过滤 `semantic_rank <= limit*2` 且 `full_text_rank <= limit*2` 的结果，**只保留两路都还不错的候选**。

**两个前置校验**：`hybrid_settings` 不能是 None；`full_text_limit >= limit`，否则抛错。

`semantic_search()` 的二值分支构造 CTE 两阶段 SQL：

```sql
WITH candidates AS (
    SELECT ..., (vec_binary <~> $1::bit) as binary_distance
    FROM chunks ORDER BY binary_distance LIMIT $n OFFSET $m
)
SELECT ..., (vec <=> $4::vector) as distance
FROM candidates ORDER BY distance LIMIT $k
```

**`score = 1 - distance`**（把距离翻成相似度），**不返回 distance 时 score = -1**。

`full_text_search()` 用 `websearch_to_tsquery('english', $1)` 与 `ts_rank(..., 32)`——**32 是归一化掩码，让不同长度文档可比**。

`semaphore` 连接池：`SemaphoreConnectionPool.initialize()` 用 `max_connections * 0.9` 建 `asyncio.Semaphore`，`get_connection()` 先过 semaphore 再 `pool.acquire()`——**双重限流保护**。`fetch_query()` 捕获 `DuplicatePreparedStatementError`，给出 PgBouncer/Supabase 场景的 `statement_cache_size=0` 修复提示。

## 关键取舍

**源码事实：** `py/core/providers/database/chunks.py`（1309 行）`create_tables` 查 `pg_attribute.atttypmod` 做维度校验并提示 `r2r db upgrade`；表含生成列 `fts tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED`；`hybrid_search` 用 `1/(rrf_k + rank)` 加权融合，缺失侧用 limit 作惩罚名次，过滤 `<= limit*2`；`semantic_search` 的 INT1 分支用 `limit*20` 候选二阶段精排，score 为 `1 - distance`；`full_text_search` 用 `ts_rank(fts, websearch_to_tsquery('english', $1), 32)`；`create_index` 的 `auto` 解析为 `hnsw` 且禁止配 index_arguments。`py/core/providers/database/base.py`（248 行）`SemaphoreConnectionPool` 用 `max_connections*0.9` 做 semaphore。

**架构推论：** 「RRF 融合而非分数归一化」让两路不同量纲的分数可比——**用名次而非绝对值**。

**架构推论：** 「二值粗排 20 倍候选」是**精度换召回再换精度**——**先快后准**，但 20 是硬编码，注释里写着 TODO「Put depth multiplier in config」。

**架构推论：** 「生成列 fts」把全文索引维护交给 PG——**写入时自动更新，无需应用层同步**。

**架构推论：** 「维度冲突拒绝启动」保护数据一致性——**但迁移需要人工执行 alembic**。

**而有一处主核明显更强：「查询计划与索引状态要可查询」。** R2R 的 `create_index()` 直接拼 SQL，**没有 PG 的 `pg_index.indisvalid` / `pg_index.indisready` 那种索引构建状态视图**，也没有 `EXPLAIN ANALYZE` 的执行路径输出——**「用了哪个索引、为什么没用」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「多召回融合用 RRF」**：agent 多路检索用名次融合。其二，**「粗排+精排两阶段」**：量化/廉价方法扩候选。其三，**「索引参数与方法要匹配」**：显式拒绝非法组合。其四，**「维度不变量启动校验」**：存储格式错配提前拒绝。其五，**「查询计划要可查询」**：agent 检索要暴露用了哪路索引。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/providers/database/chunks.py` | `PostgresChunksHandler` | chunk 表与检索实现（1309 行） |
| `py/core/providers/database/chunks.py` | `hybrid_search` | 语义+全文 RRF 融合 |
| `py/core/providers/database/chunks.py` | `HybridSearchIntermediateResult` | 融合中间态 TypedDict |
| `py/core/providers/database/chunks.py` | `quantize_vector_to_binary` | 浮点向量二值化 |
| `py/core/providers/database/chunks.py` | `create_index` | IVFFlat/HNSW 索引创建 |
| `py/core/providers/database/base.py` | `SemaphoreConnectionPool` | 双重限流连接池 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/providers/database/chunks.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/providers/database/chunks.py)
- [pgvector 扩展文档](https://github.com/pgvector/pgvector)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

R2R 的混合检索与主核（PostgreSQL 风格多模态内核）在「**多路召回如何融合、索引如何维护**」上直接同构。

**「RRF 名次融合」对应 PG 的 bitmap heap scan 合并多个 bitmap**——**不同来源的候选按位图合并，不依赖原始分数**。

**「生成列 fts」对应 PG 的生成列与表达式索引**——**数据库自动维护派生数据**。

**「两阶段二值粗排」对应 PG 的 `enable_bitmapscan` + 精确 recheck**——**先廉价筛选、再精确验证**。

**「维度冲突拒绝」对应 PG 的 `typmod` 检查**——**类型定义不容忍静默错配**。

**「查询计划要可查询」在主核里有教科书级对应：`EXPLAIN ANALYZE` + `pg_index.indisvalid`**——**「用了哪个索引、索引是否可用、实际耗时多少」可查询**。R2R 拼完 SQL 直接执行，**没有执行路径的结构化输出**。

对 agent 工程最直接的价值有五条。其一，**「多召回融合用 RRF」**：名次融合。其二，**「粗排+精排两阶段」**：廉价方法扩候选。其三，**「索引参数与方法要匹配」**：拒绝非法组合。其四，**「维度不变量启动校验」**：格式错配提前拒绝。其五，**「查询计划要可查询」**：暴露用了哪路索引。
