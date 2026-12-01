---
project: onyx
feature: search-pipeline
title: 检索入口与过滤器合成
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/context/search/pipeline.py
    symbols: [search_pipeline, _build_index_filters, merge_individual_chunks, apply_search_start_floor]
  - path: backend/onyx/context/search/models.py
    symbols: [IndexFilters, BaseFilters, ChunkSearchRequest, ChunkIndexRequest, InferenceChunk]
---
## 一句话职责

把一次检索请求合成最终的索引过滤器（ACL、来源、文档集、时间窗），再把命中的 chunk 按相邻关系合并成可喂给 LLM 的 section。

## 机制是什么

`backend/onyx/context/search/pipeline.py` 只有 324 行，是 onyx 检索路径的**入口层**：它不负责打分，只负责「把调用方的意图翻译成 `IndexFilters`」和「把检索结果整理成 section」。

**`search_pipeline(...)` 的签名本身就说明了它要协调多少种上下文**：

```python
def search_pipeline(
    chunk_search_request: ChunkSearchRequest,
    document_index: DocumentIndex,
    user: User,
    persona_search_info: PersonaSearchInfo | None,
    db_session: Session | None = None,
    project_id_filter: int | None = None,
    persona_id_filter: int | None = None,
    acl_filters: UserAccessFilters | None = None,
    embedding_model: EmbeddingModel | None = None,
    prefetched_federated_retrieval_infos: list[FederatedRetrievalInfo] | None = None,
    force_configured_document_scope: bool = False,
) -> list[InferenceChunk]:
```

十二个参数里有五个是「预取数据」（`acl_filters` / `embedding_model` / `prefetched_federated_retrieval_infos` 等），注释统一写 `# Pre-fetched data — when provided, avoids DB queries (no session needed)`。**这是为了让同一轮对话里多次检索共享预取结果**，省掉重复 DB 往返。

**第一个机制是「过滤器合成的优先级」**。`_build_index_filters` 把三类来源按固定优先级合并：

- **用户传入的过滤器**（`user_provided_filters`）：来源类型、文档集、时间窗、标签；
- **persona 的配置**（`persona_document_sets` / `persona_time_cutoff`）：用户没传时兜底；
- **ACL 与租户**（`user_access_filters` / `tenant_id`）：永远合成，不可覆盖。

关键处是这句：

```python
document_set_filter = (
    base_filters.document_set
    if base_filters.document_set is not None
    else persona_document_sets
)
```

**用户显式传了文档集就用用户的，否则退回 persona 的配置**。紧接着在前面有一道访问校验：

```python
# When the caller supplies document set names, enforce that the user has view
# access to each one. This closes the API-layer bypass where a user could
# override the persona's configured document sets with arbitrary names.
if db_session is not None:
    require_document_set_access(db_session, base_filters.document_set, user)
```

**「用户能覆盖配置，但不能越权」——这两句话是同一段代码的两面。**

**第二个机制是「时间下限只能收紧」**。`apply_search_start_floor` 把 persona 的 `search_start_date` 当作地板：

```python
"""The persona's search_start_date is a floor on the updated-at range that a
request can raise but never loosen."""
floor_starts = [
    bound
    for bound in (updated_at_range.start if updated_at_range else None,
                  search_start_date)
    if bound is not None
]
...
return TimeRange(start=max(floor_starts), ...)
```

**`max()` 一个函数就把「可抬高、不可降低」表达完**——请求传的时间起点若是 `2024-01`，persona 地板是 `2024-06`，结果取 `2024-06`。

**第三个机制是「stopword 剥离后另存一份关键词」**：

```python
query_keywords = strip_stopwords(chunk_search_request.query)
query_request = ChunkIndexRequest(
    query=chunk_search_request.query,
    hybrid_alpha=chunk_search_request.hybrid_alpha,
    recency_bias_multiplier=chunk_search_request.recency_bias_multiplier,
    query_keywords=query_keywords,
    filters=filters,
    limit=chunk_search_request.limit,
)
```

**原始 query 与去停用词的 `query_keywords` 同时下传**：前者给语义检索，后者给关键词检索。`ChunkIndexRequest` 与 `ChunkSearchRequest` 的差别正好是「前者带已经算好的 filters，后者带用户原始选择」——**两个模型表达检索流程的两个阶段**。

**第四个机制是「chunk 合并成 section」**。`merge_individual_chunks` 的 docstring 写：

```
Merge adjacent chunks from the same document into sections.

Chunks are considered adjacent if their chunk_ids differ by 1 and they
are from the same document. The section maintains the position of the
first chunk in the original list.
```

**相邻的定义严格是「同一文档 + chunk_id 差 1」**。合并时用 `chunk_to_original_index` 找「在原检索结果里出现最早」的那块当 `center_chunk`：

```python
center_chunk = min(
    current_section_chunks,
    key=lambda c: chunk_to_original_index.get(
        (c.document_id, c.chunk_id), float("inf")
    ),
)
```

**为什么按「原列表出现最早」而不是 chunk_id 最小？** 因为检索结果按相关度排序——**section 的位置应该反映「最相关的那一块」排在哪**，而不是文档里的物理顺序。这是「检索排序」与「文档结构」的一次融合。

**第五个机制是「最终审查」**：

```python
return censor_chunks_for_user(retrieved_chunks, user)
```

**检索完不是直接返回，而是再过一遍读时审查**（见 c02 那篇）。这条调用让"索引 ACL 放行、但按读时权限需裁剪"的源不会漏给用户。

## 怎么实现的

**`_build_index_filters` 是一条线性合成流水线**，没有分支嵌套。它依次处理：文档集访问校验 → 文档集选择 → 时间下限 → 来源 → ACL（预取或查库） → 强制文档集 → 组装 `IndexFilters`。**顺序有意义**：文档集校验必须在 ACL 之前，因为「用户传了没权限的文档集」应该立刻被拒，而不是等索引查完再返回空。

**`acl_filters` 预取路径是显式分支**：

```python
if acl_filters is not None:
    user_access_filters = acl_filters
else:
    if db_session is None:
        raise ValueError("Either db_session or acl_filters must be provided")
    user_access_filters = build_access_filters_for_user(user, db_session)
```

**「要么给 session，要么给预取的 ACL」二选一，缺失就报错**——不允许「两个都没有 → 拿空 ACL 去查」，那样会静默地查不到任何东西或（更糟）查到不该查的。

**`force_configured_document_set_scope` 只在 Search UI 打开**：

```python
# Search UI only: apply the operator-forced document-set scope
# (FORCED_DOCUMENT_SET_NAMES) as a hard AND restriction. Left False for chat and
# every other caller, so they are unaffected.
force_configured_document_set: bool = False,
...
forced_document_set = (
    get_forced_document_set_names(db_session)
    if force_configured_document_set_scope
    else None
)
```

注释两次强调「只有 Search UI，其它调用方 false」——**这是一条刻意限域的安全/合规开关**，用默认值而不是调用方纪律来保证不扩散。

**`merge_individual_chunks` 用三张映射表保持顺序**：

1. `chunk_to_original_index`：记录每块在原列表的位置；
2. `doc_chunks`：按文档分组后按 `chunk_id` 排序，识别连续段；
3. `chunk_to_section`：记录每块属于哪个 section。

最后遍历原列表重建结果，用 `seen_section_ids` 去重：

```python
for chunk in chunks:
    section = chunk_to_section.get((chunk.document_id, chunk.chunk_id))
    if section:
        section_id = (section.center_chunk.document_id, section.center_chunk.chunk_id)
        if section_id not in seen_section_ids:
            seen_section_ids.add(section_id)
            result.append(section)
```

**「先按文档分组排序找连续段、再按原检索顺序输出」是「结构化去重」的经典写法**：既不改变相关度排序，又能把同一文档的相邻块合成一个 section。`inference_section_from_chunks` 为 `None` 时（模块另有逻辑判定）该块退化为单块 section——**合并失败也不丢数据**。

**整段 `search_pipeline` 带 `@log_function_time(debug_only=True)`**：只在 debug 模式记时。**这是「热路径计时但不污染生产日志」的取舍**——检索每次对话都走，全量计时会产生海量指标。

## 关键取舍

**源码事实：** `backend/onyx/context/search/pipeline.py`（324 行）定义 `search_pipeline`、`_build_index_filters`（带 `@log_function_time()`）、`merge_individual_chunks`、`apply_search_start_floor`；`search_pipeline` 带 `@log_function_time(debug_only=True)`。`apply_search_start_floor` docstring 原文 `The persona's search_start_date is a floor on the updated-at range that a request can raise but never loosen.` 并用 `start=max(floor_starts)`；`_build_index_filters` 中文档集覆盖逻辑原文 `base_filters.document_set if base_filters.document_set is not None else persona_document_sets`，前置校验注释 `# This closes the API-layer bypass where a user could override the persona's configured document sets with arbitrary names.`；ACL 二选一原文 `raise ValueError("Either db_session or acl_filters must be provided")`；`force_configured_document_set_scope` 注释两次强调 `# Search UI only... Left False for chat and every other caller, so they are unaffected.`。`merge_individual_chunks` docstring 原文 `Chunks are considered adjacent if their chunk_ids differ by 1 and they are from the same document. The section maintains the position of the first chunk in the original list.`，用 `chunk_to_original_index` / `chunk_to_section` / `seen_section_ids` 三张映射，按 `min(...)` 取原列表最早块为 `center_chunk`。`search_pipeline` 末尾 `return censor_chunks_for_user(retrieved_chunks, user)`。`backend/onyx/context/search/models.py`（590 行）定义 `BaseFilters`（`source_type` / `document_set` / 时间范围 / `tags`）、`ChunkSearchRequest`（带 `user_selected_filters`）、`ChunkIndexRequest`（带已算好的 `filters` 与 `query_keywords`）、`IndexFilters`（多继承 `BaseFilters, UserFileFilters, AssistantKnowledgeFilters`，含 `forced_document_set`）。

**架构推论：** 「用户选择与 persona 配置用 `None` 判定覆盖」是一种**显式缺省语义**：传 `None` 表示「没选」，传 `[]` 表示「选了空的」——两者不同。代价是调用方必须清楚地区分「未传」与「传空列表」，否则语义会反。

**架构推论：** `apply_search_start_floor` 用 `max` 把「只能收紧不能放宽」做成单调函数，**没有 if/else 分支**。这是把业务规则表达成数学约束的范本，也天然可测——任意组合的两个时间值，结果只取决于 max。

**架构推论：** ACL 「二选一」的 `ValueError` 是**拒绝歧义输入**。若允许「两个都没有 → 空 ACL」，会出现「查不到任何东西」或「权限失效」两种难查的故障；直接报错把问题推到调用方。

**架构推论：** section 的位置取「原检索结果里最早出现的块」，是**把相关度排序注入结构化合并**。若按 chunk_id 取最小，section 会按文档物理顺序排，最相关的段反而可能被压后——这是对「检索语义优先于文档结构」的一次明确表态。

**架构推论：** 三张映射表虽然让函数变长，但把「分组—排序—重建顺序」三步完全分离，**任何一步都不需要回头看原列表之外的状态**。`seen_section_ids` 则处理了「多个块属于同一 section」时的去重。

**而有一处主核明显更强：「过滤器的来源与优先级要能被解释」。** onyx 的过滤器是运行时合成的对象，出了错只能靠读代码判断「这个文档集是用户传的还是 persona 的」；**PG 的 `pg_settings.source` + `EXPLAIN` 会把每个生效参数来自哪里、走了哪条过滤路径直接列出来**。

对 agent 工程最直接的价值有五条。其一，**「覆盖语义用 None 区分缺省」**：不要拿空列表当「未设置」。其二，**「单向约束用数学函数表达」**：`max` 比 if 链更难写错。其三，**「歧义输入直接报错」**：不要让权限相关的缺省值悄悄变成空。其四，**「结构化合并要保留相关度顺序」**：agent 合并多段上下文时，section 的位置应由最相关片段决定。其五，**「过滤来源要可解释」**：agent 的多来源配置合并后，应能回答「这条约束是谁加的」——这是 onyx 目前缺失、主核做得更好的一层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/context/search/pipeline.py` | `search_pipeline` | 检索入口：合成过滤器、调检索、审查结果（324 行） |
| `backend/onyx/context/search/pipeline.py` | `_build_index_filters` | 用户/persona/ACL/租户四类来源合成 `IndexFilters` |
| `backend/onyx/context/search/pipeline.py` | `apply_search_start_floor` | `max()` 实现「时间下限只能收紧」 |
| `backend/onyx/context/search/pipeline.py` | `merge_individual_chunks` | 相邻 chunk 合并 section，保持相关度顺序 |
| `backend/onyx/context/search/models.py` | `BaseFilters` | 用户可选过滤：来源、文档集、时间、标签 |
| `backend/onyx/context/search/models.py` | `ChunkSearchRequest` | 用户层请求，带 `user_selected_filters` |
| `backend/onyx/context/search/models.py` | `ChunkIndexRequest` | 索引层请求，带已算好的 filters 与 query_keywords |
| `backend/onyx/context/search/models.py` | `IndexFilters` | 多继承合成的最终过滤器，含 forced_document_set |
| `backend/onyx/context/search/models.py` | `InferenceChunk` | 带 boost / score / hidden / match_highlights 的命中块 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：context/search/pipeline.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/context/search/pipeline.py)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)
- [RAG 中句子窗口检索](https://docs.llamaindex.ai/en/stable/examples/node_postprocessor/SentenceWindowNodePostprocessor/)

## 与主核 / AI 的关系

`search_pipeline` 与主核 `engine/db/` 在「**如何把多层配置合成一次查询的谓词**」上同构。

**过滤器合成与 planner 的参数绑定。** `_build_index_filters` 把用户选择、persona 配置、ACL、租户合成一个 `IndexFilters`，等价于 PG planner 把用户谓词、视图定义、RLS policy、默认搜索路径合成一棵计划树。差别是 PG 会把最终谓词打到 `EXPLAIN`，onyx 只留下代码里的合成顺序。

**时间下限与 `pg_settings` 的作用域。** `apply_search_start_floor` 用 `max` 实现「请求可抬高、不可降低」，等价于 PG 的 `ALTER ROLE ... SET` 与 `ALTER SYSTEM` 之间的优先级关系——更具体的来源可以覆盖，但不能突破系统底线。

**section 合并与 `COPY` / TOAST 的重组。** 相邻 chunk 合成 section、并保留原检索顺序，等价于主核把多行读出来后重组为一个逻辑记录。PG 的 TOAST 会把被切碎的大字段拼回去，onyx 把切碎的 chunk 拼回 section——**两者都要处理「碎片位置」与「逻辑顺序」的对应**。

**读时审查与 RLS 兜底。** `search_pipeline` 末尾必调 `censor_chunks_for_user`，相当于 PG 在所有查询路径上自动套 RLS policy。onyx 的做法依赖调用方都走 `search_pipeline`，绕过它就失去审查。

**过滤器限域与 `search_path`。** `force_configured_document_set_scope` 只在 Search UI 打开，等价于 PG 在特定会话设置 `search_path` 收紧可见对象。差别是 PG 的当前设置可用 `SHOW search_path` 查看，onyx 的开关只在请求参数里。

**对 agent 的启示。** 其一，配置覆盖用 `None` 区分缺省、传空列表表示显式清空；其二，单向规则用数学函数表达，减少分支；其三，权限相关输入缺失直接抛错，不用空值兜底；其四，合并多段上下文时让最相关片段决定 section 位置；其五，合成后的过滤来源要可解释——这是 onyx 相比主核缺失的一层，agent 系统应当能回答「这条约束是谁加的、优先级多少」。
