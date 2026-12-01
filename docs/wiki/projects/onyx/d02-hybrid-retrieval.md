---
project: onyx
feature: hybrid-retrieval
title: 混合检索与结果归并
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/context/search/retrieval/search_runner.py
    symbols: [search_chunks, combine_retrieval_results, _embed_and_hybrid_search, _keyword_search]
---
## 一句话职责

在文档索引上并发跑多路检索（混合 / 纯关键词 / 联邦源），再按分数把多路结果去重归并成一份有序 chunk 列表。

## 机制是什么

`backend/onyx/context/search/retrieval/search_runner.py` 只有 210 行，是 d01 那层「过滤器合成」之后真正执行检索的一层。它的核心是 `search_chunks(...)`，把「本地索引检索」与「联邦源检索」放进同一个并发队列。

**第一个机制是「hybrid_alpha 决定检索类型」**。`_embed_and_hybrid_search` 里有一段硬编码的阈值判断：

```python
hybrid_alpha = query_request.hybrid_alpha or HYBRID_ALPHA
query_type = QueryType.KEYWORD if hybrid_alpha <= 0.2 else QueryType.SEMANTIC
top_chunks = document_index.hybrid_retrieval(
    query=query_request.query,
    query_embedding=query_embedding,
    final_keywords=query_request.query_keywords,
    query_type=query_type,
    filters=query_request.filters,
    num_to_retrieve=query_request.limit or NUM_RETURNED_HITS,
)
```

**`hybrid_alpha <= 0.2` 就走纯关键词类型**，否则走语义类型。这是一个**离散化**的设计：alpha 是连续的权重参数，但 `query_type` 只有两个枚举值——**索引实现内部可能用不同打分逻辑**（`HybridCapable.hybrid_retrieval` 的 docstring 写 `query_type: Semantic or keyword type query; may use different scoring logic for each.`）。0.2 这条线是「关键词为主时切到关键词打分路径」的经验阈值。

**第二个机制是「纯关键词可以完全跳过 embedding」**。`search_chunks` 里：

```python
if query_request.hybrid_alpha is not None and query_request.hybrid_alpha == 0.0:
    # Hybrid alpha explicitly set to keyword only —> do pure keyword
    # search without computing an embedding.
    run_queries.append((lambda: _keyword_search(query_request, document_index), ()))
else:
    run_queries.append((_embed_and_hybrid_search, (...)))
```

**注意这里用 `is not None and == 0.0` 而不是 `if hybrid_alpha == 0.0`**——因为 `_embed_and_hybrid_search` 里用 `hybrid_alpha or HYBRID_ALPHA`，`0.0` 会被 `or` 吞掉变成默认值。**调用方显式传 `0.0` 想走纯关键词，必须在这层被单独识别**。这是一处很细的「0 与缺省」边界处理。

**第三个机制是「联邦源与本地源的策略差异」**。联邦源（比如 Slack 的实时搜索）不能直接套本地索引的 tag 过滤：

```python
# Federated sources cannot apply tag filters.
if query_request.filters.tags:
    federated_retrieval_infos = []
```

**一旦请求带 tag 过滤，联邦源直接全部关掉**——不做「在结果里手工过滤」，因为联邦 API 未必返回足够的元数据。这是「做不到的过滤就不参与」的果断取舍：宁可少一个数据源，也不返回违反过滤条件的结果。

**第四个机制是「本地检索是否要跑」的判断**：

```python
# Don't run normal hybrid search if there are no indexed sources to
# search over
normal_search_enabled = (source_filters is None) or (
    len(set(source_filters) - federated_sources) > 0
)
```

**如果用户指定的来源全是联邦源，本地检索就不跑**——省掉一次向量计算和索引查询。用集合差 `source_filters - federated_sources` 判断「还有没有非联邦来源」，比逐源判断更简洁。

**第五个机制是「并发执行 + 分数归并」**：

```python
parallel_search_results = run_functions_tuples_in_parallel(run_queries)
top_chunks = combine_retrieval_results(parallel_search_results)
```

`run_queries` 里装的是 `(callable, args)` 二元组列表，既有联邦检索函数、也有本地检索函数。**`run_functions_tuples_in_parallel` 用线程池并发跑所有查询**，然后 `combine_retrieval_results` 归并。

## 怎么实现的

**`combine_retrieval_results` 用 `(document_id, chunk_id)` 做去重键**：

```python
unique_chunks: dict[tuple[str, int], InferenceChunk] = {}
for chunk in all_chunks:
    key = (chunk.document_id, chunk.chunk_id)
    if key not in unique_chunks:
        unique_chunks[key] = chunk
        continue
    stored_chunk_score = unique_chunks[key].score or 0
    this_chunk_score = chunk.score or 0
    if stored_chunk_score < this_chunk_score:
        unique_chunks[key] = chunk
sorted_chunks = sorted(
    unique_chunks.values(), key=lambda x: x.score or 0, reverse=True
)
```

**同一个 chunk 出现在多路结果里时保留分数最高的那份**。这是**跨检索源的分数归一化前提**：不同源打出来的分数尺度可能不同，直接取最高至少保证「同一块不会因为多路命中而被降权」。**`score or 0` 把 None 当 0**——没有分数的块排在末尾，而不是报错。

**联邦检索函数的获取支持预取**：

```python
if prefetched_federated_retrieval_infos is not None:
    federated_retrieval_infos = prefetched_federated_retrieval_infos
else:
    if db_session is None:
        raise ValueError(
            "Either db_session or prefetched_federated_retrieval_infos must be provided"
        )
    federated_retrieval_infos = get_federated_retrieval_functions(
        db_session=db_session,
        user_id=user_id,
        source_types=list(source_filters) if source_filters else None,
        document_set_names=query_request.filters.document_set,
    )
```

又是「预取或查库二选一」的模式（与 c02 的 ACL 一致）。**`source_types` 与 `document_set_names` 都下传给联邦函数**，所以「用户限定了来源/文档集」这件事对联邦源也生效——**联邦不是「绕过所有过滤的后门」**。

**联邦源转成非联邦来源名做集合运算**：

```python
federated_sources = {
    federated_retrieval_info.source.to_non_federated_source()
    for federated_retrieval_info in federated_retrieval_infos
}
```

`to_non_federated_source()` 把「federated slack」映射回 `DocumentSource.SLACK`——**让「联邦来源」与「本地来源」在同一命名空间里比对**，这样 `source_filters - federated_sources` 才能正确算出「还剩哪些来源要走本地索引」。

**`run_queries` 的构造顺序有语义**：先 append 所有联邦函数，最后才 append 本地检索。虽然并发执行不保证结果顺序，但 `combine_retrieval_results` 会重新按分数排序，所以构造顺序不影响最终排名——**「最终顺序由分数唯一决定」是这套归并的确定性保证**。

**无结果时只记一条 debug 日志**：

```python
if not top_chunks:
    logger.debug(
        "Search returned no results for query: %s with filters: %s.",
        query_request.query,
        query_request.filters,
    )
```

**空结果不是异常**——它属于正常检索结果，不值得 warn。日志带完整 filters，方便排查「为什么搜不到」（是不是 ACL 太严、文档集选错）。

**文件末尾有一段被明确标注的死代码**：

```python
# TODO: This is unused code.
def inference_sections_from_ids(...):
```

它用 `document_index.id_based_retrieval(...)` 按文档 ID 取整篇，并且注释写 `# No need for ACL here because the doc ids were validated beforehand`。**保留死代码而不是删除，是为了「按 ID 重建 section」这条未来可能复活的路径**——但 TODO 明确标了状态，避免有人以为它仍在用。

## 关键取舍

**源码事实：** `backend/onyx/context/search/retrieval/search_runner.py`（210 行）定义 `combine_retrieval_results`、`_embed_and_hybrid_search`、`_keyword_search`、`search_chunks`、`inference_sections_from_ids`（带 `# TODO: This is unused code.`）。`_embed_and_hybrid_search` 原文 `hybrid_alpha = query_request.hybrid_alpha or HYBRID_ALPHA` 与 `query_type = QueryType.KEYWORD if hybrid_alpha <= 0.2 else QueryType.SEMANTIC`；`search_chunks` 中纯关键词分支原文 `if query_request.hybrid_alpha is not None and query_request.hybrid_alpha == 0.0: # Hybrid alpha explicitly set to keyword only —> do pure keyword search without computing an embedding.`；联邦源 tag 短路原文 `# Federated sources cannot apply tag filters. if query_request.filters.tags: federated_retrieval_infos = []`；本地检索判定原文 `normal_search_enabled = (source_filters is None) or (len(set(source_filters) - federated_sources) > 0)`；联邦源名转换 `federated_retrieval_info.source.to_non_federated_source()`；并发与归并用 `run_functions_tuples_in_parallel(run_queries)` 与 `combine_retrieval_results(parallel_search_results)`。`combine_retrieval_results` 用 `(document_id, chunk_id)` 作键、保留 `score or 0` 最高者、按 `score or 0` 逆序排序。ACL/联邦预取二选一原文 `raise ValueError("Either db_session or prefetched_federated_retrieval_infos must be provided")`。

**架构推论：** `hybrid_alpha or HYBRID_ALPHA` 与「显式 `0.0` 走纯关键词」这两处代码**必须用 `is not None` 区分「缺省」与「显式零」**。这是 Python `or` 对假值的经典陷阱——`0.0`、``、空列表都会被 `or` 吞掉。两行代码相隔不到 30 行，却表达两种不同的「零」语义。

**架构推论：** 联邦源遇 tag 过滤就全部关闭，是**「做不到的约束就不参与」的诚实策略**。若改为「拉回来再手工过滤」，很可能因联邦 API 不返回 tag 而漏过——**在检索层拒绝比在结果层假装过滤更安全**。

**架构推论：** 用 `source_filters - federated_sources` 决定是否跑本地检索，是**把「来源覆盖」做集合运算**，而不是逐个 if。这也要求联邦来源名必须能映射回统一的 `DocumentSource` 命名空间（`to_non_federated_source()` 正是为此）。

**架构推论：** 归并时同键取最高分，是**在缺少跨源分数校准时的保守做法**。它不试图把 Slack 的分数和 OpenSearch 的分数归一化，只保证「同一块不因多路命中而降权」。代价是不同源的绝对分数仍不可比——**排名是近似的，不是数学上正确的**。

**架构推论：** 空结果记 debug 而非 warn，是**把「没搜到」当正常业务结果**。带上完整 filters 的日志让排查有据可依，又不制造告警噪音。

**而有一处主核明显更强：「多路结果要有可解释的分数来源」。** onyx 只按 `score` 排序，score 是哪个源打的、怎么算的、有没有归一化，都不在结果里；**主核的 `EXPLAIN ANALYZE` 会把每个节点实际返回的行数、耗时、过滤条件都列出来**，“为什么这条排前面”是可以复盘的事实。

对 agent 工程最直接的价值有五条。其一，**「显式零与缺省要分开」**：`is not None` 是识别「用户真的传了 0」的唯一可靠方式。其二，**「做不到的过滤就不要假装做」**：联邦源遇 tag 直接退出，比返回结果再手工筛更安全。其三，**「来源覆盖用集合运算」**：`set(a) - set(b)` 比逐源分支更不容易漏。其四，**「多路归并取最高分但不假装校准」**：承认排名近似，不要编造跨源归一化。其五，**「排序依据要可解释」**：agent 从多个工具聚合结果时，应保留每条结果的来源与打分理由——这是 onyx 目前缺失、主核更强的一层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/context/search/retrieval/search_runner.py` | `search_chunks` | 并发编排本地与联邦检索（210 行） |
| `backend/onyx/context/search/retrieval/search_runner.py` | `_embed_and_hybrid_search` | 算 query embedding + 按 hybrid_alpha 选检索类型 |
| `backend/onyx/context/search/retrieval/search_runner.py` | `_keyword_search` | 纯关键词检索，跳过 embedding |
| `backend/onyx/context/search/retrieval/search_runner.py` | `combine_retrieval_results` | `(doc_id, chunk_id)` 去重、取最高分、按分排序 |
| `backend/onyx/context/search/retrieval/search_runner.py` | `run_functions_tuples_in_parallel` | 线程池并发跑 `(callable, args)` 列表 |
| `backend/onyx/context/search/retrieval/search_runner.py` | `inference_sections_from_ids` | 标注 `# TODO: This is unused code.` 的按 ID 重建路径 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：retrieval/search_runner.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/context/search/retrieval/search_runner.py)
- [OpenSearch 混合查询文档](https://opensearch.org/docs/latest/search-plugins/hybrid-search/)
- [PostgreSQL EXPLAIN ANALYZE](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`search_chunks` 与主核 `engine/db/` 在「**如何并行取多路候选再归并成一个有序结果集**」上同构——而 PG 的并行查询是最完整的对照。

**多路并发与并行 Hash Join。** `run_functions_tuples_in_parallel` 同时跑本地混合检索与联邦源检索，等价于 PG 的 parallel hash join 同时扫描多个输入。差别是 PG 的执行器会把每个 worker 的行数与耗时汇总进 `EXPLAIN ANALYZE`，onyx 只按分数归并，没有「哪一路贡献了什么」的统计。

**分数排序与 `ORDER BY` + `LIMIT`。** `combine_retrieval_results` 按 `score or 0` 逆序排，等价于 SQL 的 `ORDER BY score DESC LIMIT n`。差别是 PG 的排序键语义明确（NULL 排最后可指定），onyx 用 `or 0` 把 None 当 0 混进数值排序——**没有分数的块和得 0 分的块无法区分**。

**去重键与主键。** `(document_id, chunk_id)` 是 chunk 的自然主键，等价于 PG 表的主键约束。归并时「同键取最高分」相当于 `ON CONFLICT DO UPDATE ... WHERE score > existing.score`——**用主键保证一个逻辑对象只出现一次**。

**联邦源关闭与 `search_path` 收紧。** 请求带 tag 时联邦源全部退出，等价于 PG 在特定查询里把某些 schema 移出 `search_path`——**宁可少看，也不返回违反约束的结果**。

**空结果与 `EXPLAIN` 的 0 rows。** onyx 记 debug 日志并带完整 filters，等价于 PG 在 `EXPLAIN ANALYZE` 里显示 `actual rows=0`。差别是 PG 还能告诉你「为什么是 0」（哪个节点过滤掉了），onyx 只能靠 filters 猜。

**对 agent 的启示。** 其一，显式 0 与缺省必须分开识别；其二，做不到的过滤要让该源退出，而不是假装过滤；其三，多路来源覆盖用集合运算；其四，跨源分数归并时承认排名近似、不要编造归一化；其五，保留每条结果「来自哪个源、打了多少分」——这是 onyx 相对 PG 可观测性的差距，也是 agent 聚合多工具结果时最该补的一层。
