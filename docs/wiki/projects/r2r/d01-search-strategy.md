---
project: r2r
feature: search-strategy
title: 三路检索策略与 RRF 融合
page_type: feature
schema_version: 1
refs:
  - path: py/core/main/services/retrieval_service.py
    symbols: [RetrievalService, _basic_search, _rag_fusion_search, _reciprocal_rank_fusion_chunks]
  - path: py/shared/abstractions/search.py
    symbols: [AggregateSearchResult, ChunkSearchResult]
---
## 一句话职责

按 `search_strategy` 把一次查询分派到 basic / hyde / rag_fusion 三条路径，并把 chunk 与 graph 结果融成 `AggregateSearchResult`。

## 机制是什么

**`RetrievalService.search()` 是检索策略的分派开关**（2091 行文件）：

```python
strategy = search_settings.search_strategy.lower()
if strategy == "hyde":
    return await self._hyde_search(query, search_settings)
elif strategy == "rag_fusion":
    return await self._rag_fusion_search(query, search_settings)
else:
    return await self._basic_search(query, search_settings)
```

**「任何未知策略都落到 basic」**——**宽容兜底，不抛错**。

**三条路径共享同一个底层四步**：`_basic_search()` 的 docstring 写着「1) Possibly embed query 2) Chunk search 3) Graph search 4) Combine」——**查询向量只在语义/混合检索时计算，chunk 与 graph 复用同一个向量**。

**`AggregateSearchResult` 是统一返回容器**，含 `chunk_search_results` 与 `graph_search_results`（以及 web 结果字段）——**上层不关心用了哪条策略**。

## 怎么实现的

`_basic_search()` 的关键分支：

```python
if search_settings.use_semantic_search or search_settings.use_hybrid_search:
    query_vector = await self.providers.completion_embedding.async_get_embedding(text=query)
if search_settings.chunk_settings.enabled:
    chunk_results = await self._vector_search_logic(query_text=query, ..., precomputed_vector=query_vector)
if search_settings.graph_settings.enabled:
    graph_results = await self._graph_search_logic(query_text=query, ..., precomputed_vector=query_vector)
```

**`precomputed_vector` 避免重复嵌入**——**一次嵌入喂两路检索**。

`_rag_fusion_search()` 的步骤：原始 query 保留为第一个子查询（`sub_queries = [query]`），再用 LLM 生成 `num_sub_queries - 1` 个改写；每个子查询跑一遍 `_basic_search`；对 chunk 与 graph 分别做 RRF；最后**对融合后的 chunk 用原 query 做一次 `arerank`**。

**`_generate_similar_queries()` 用 `app.fast_llm`、`max_tokens=128`、`temperature=0.8`**，提示词要求「每行一个改写」，按 `\n` 切分——**轻量改写，不追求完美**。

`_reciprocal_rank_fusion_chunks()` 的 `k=60.0`（经典 RRF 常数）：

```python
existing_score = score_map.get(str(c_id), 0.0)
new_score = existing_score + 1.0 / (k + rank)
score_map[str(c_id)] = new_score
```

**同一 chunk 在多个子查询里出现就累加分数**，保留「第一次/best 实例」的 chunk 对象，最后把 `score` 覆写成累加值。图结果融合更复杂：**没有 `id` 时用 `hash(g_result.content.json())` 兜底**——**哈希内容当身份**。

`_hyde_search()` 先让 LLM 生成 N 篇「假设文档」，**用 `asyncio.create_task` + `asyncio.gather` 并行跑每篇文档的 chunk+graph 检索**，最后用**原始 query** 对合并结果 `arerank`，limit 是 `search_settings.limit * num_sub_queries`——**注意 limit 放大的意图是不在融合阶段过早截断**。

## 关键取舍

**源码事实：** `py/core/main/services/retrieval_service.py`（2091 行）`search()` 把未知策略兜底到 `_basic_search`；`_basic_search` 仅在 `use_semantic_search` 或 `use_hybrid_search` 时算向量，并用 `precomputed_vector` 同时喂 chunk/graph 两路；`_rag_fusion_search` 保留原 query 为首个子查询，LLM 改写用 `app.fast_llm` / `max_tokens=128` / `temperature=0.8`，融合后 `arerank`；`_reciprocal_rank_fusion_chunks` 用 `k=60.0` 且累加 `1/(k+rank)`；`_reciprocal_rank_fusion_graphs` 无 id 时用 `f"graph_{hash(g_result.content.json())}"`；`_hyde_search` 用 `asyncio.gather` 并行，最终 limit 为 `limit * num_sub_queries`。`py/shared/abstractions/search.py` 定义 `AggregateSearchResult` / `ChunkSearchResult`。

**架构推论：** 「未知策略兜底 basic」保证向后兼容——**新增策略名不会让旧客户端崩**。

**架构推论：** 「一次嵌入喂两路」是明显的效率优化——**向量计算是检索里最贵的一步之一**。

**架构推论：** 「LLM 改写用 fast_llm + 高温」让子查询有多样性，**但改写质量无校验**——**坏改写会污染融合结果**。

**架构推论：** 「图结果用内容哈希当身份」是无奈兜底——**哈希碰撞或内容漂移会导致错误合并**。

**而有一处主核明显更强：「策略选择要可解释」。** R2R 的策略是字符串比较后静默走分支，**没有 PG 的 `EXPLAIN ANALYZE` 那种「为什么选这个 plan、每路代价多少」的输出**——**「为什么走这条检索路径」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「策略分派宽容兜底」**：未知策略走默认路径。其二，**「昂贵计算复用」**：一次嵌入喂多路。其三，**「RRF 名次融合」**：多子查询结果合并。其四，**「并行 fanout」**：`asyncio.gather` 降低延迟。其五，**「策略选择要可解释」**：agent 检索要暴露选路依据。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/services/retrieval_service.py` | `RetrievalService` | 检索服务主体（2091 行） |
| `py/core/main/services/retrieval_service.py` | `_basic_search` | 嵌入→chunk/graph→聚合四步 |
| `py/core/main/services/retrieval_service.py` | `_rag_fusion_search` | LLM 改写 + 并行检索 + RRF |
| `py/core/main/services/retrieval_service.py` | `_reciprocal_rank_fusion_chunks` | k=60 的 chunk RRF |
| `py/shared/abstractions/search.py` | `AggregateSearchResult` | 统一检索结果容器 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/main/services/retrieval_service.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/services/retrieval_service.py)
- [RAG Fusion 论文（arXiv:2305.14283）](https://arxiv.org/abs/2305.14283)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

R2R 的检索策略层与主核在「**查询如何被规划与执行**」这个问题上同构。

**「策略分派」对应 PG 的 planner 选择 Seq Scan / Index Scan**——**按输入条件选执行路径**。

**「一次嵌入喂两路」对应 PG 的 CTE 物化复用**——**昂贵子结果只算一次**。

**「RRF 融合多路排名」对应 PG 的 BitmapAnd / BitmapOr**——**多路候选合并**。

**「LLM 高温改写」对应 PG 的 `enable_*` 启发式**——**用启发式扩大候选集，但结果质量取决于启发式好坏**。

**「策略选择要可解释」在主核里有教科书级对应：`EXPLAIN ANALYZE` 输出的 plan node 与 costs**——**「为什么走这条路、代价多少」可查询**。R2R 的字符串分派没有任何解释输出。

对 agent 工程最直接的价值有五条。其一，**「策略分派宽容兜底」**：未知策略走默认。其二，**「昂贵计算复用」**：一次嵌入喂多路。其三，**「RRF 名次融合」**：多子查询合并。其四，**「并行 fanout」**：降低延迟。其五，**「策略选择要可解释」**：暴露选路依据。
