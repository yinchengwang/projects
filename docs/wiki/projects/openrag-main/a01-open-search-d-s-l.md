---
project: openrag_main
feature: open-search-d-s-l
title: 过滤子句到 OpenSearch DSL 的翻译
page_type: feature
schema_version: 2
refs:
  - path: src/services/search_service.py
    symbols: [_SEARCH_FILTER_FIELDS, _MAPPING_COMPATIBLE_FILTER_FIELDS, _build_search_filter_clauses, _filters_to_clauses, _add_result_mode_filter, _SAMPLE_DATA_EXCLUSION]
  - path: src/utils/opensearch_queries.py
    symbols: [build_filter_clauses, FILTER_FIELD_MAPPING, build_date_range_query, normalize_date_bound, supports_inner_knn_filter, build_exact_filtered_knn_query]
  - path: src/config/settings.py
    symbols: [INDEX_BODY]
  - path: src/api/v1/_filter_resolution.py
    symbols: [_FILTER_DIMENSIONS, _strip_wildcards]
  - path: frontend/lib/filter-normalization.ts
    symbols: [buildSearchPayloadFilters, normalizeFilterDimension]
  - path: src/services/native_nudges.py
    symbols: [_without_empty_lists]
---

# 过滤子句到 OpenSearch DSL 的翻译

## 先讲个场景

你在知识库搜索框里点了三下：先在文件类型里勾了「PDF」，又在连接器里勾了「URL 网页」，最后把日期范围拉到最近一周。每点一下，前端发一次请求，结果列表就窄一圈。整个过程很顺，顺到你不会去想中间发生了什么。

但把请求体打印出来，会看到一件很别扭的事。前端发出去的字段名是 `document_types`、`connector_types`、`data_sources`、`created_after`；而索引里根本没有叫这些名字的字段，索引里叫 `mimetype`、`connector_type`、`filename`、`indexed_time`。也就是说，**用户在界面上勾的那套命名，和 OpenSearch 里那套命名，是两套互不相干的词表**。中间有一次翻译，而且这次翻译不是字符串替换那么轻——它要处理至少四种输入形态：

1. 传了一个列表，里面有两个值（勾了两个文件类型）；
2. 传了一个列表，里面只有一个值（勾了一个）；
3. 传了一个空列表（勾过又取消，或者前端把「全部」编码成空数组）；
4. 传了一个不是列表的东西（`null`、字符串、数字）。

前三种形态在 OpenSearch 里对应三种完全不同的查询子句：`terms`、`term`、以及一个「什么都匹配不到」的兜底。第四种必须被安静地丢掉。再叠上日期范围、连接器类型、Web 站点来源这些特殊字段，以及「老索引的 mapping 和新索引不一样」这个历史包袱，翻译函数就从三行 `ts.get(key, key)` 变成了一段必须逐条读懂的逻辑。

最容易踩的坑是第三种。产品语义上，「没有勾任何文件类型」当然等于「不限制文件类型」，应该放开全库。可是这套代码在这一步做了相反的选择：**空列表被翻译成「一个不可能存在的值」**，于是结果恰好是零条，而不是全部。第一次读到这段的人几乎都会把它当成 bug 改掉，改完之后搜索页会安静地泄漏出用户以为自己已经筛掉的内容。

这一页要讲的就是这次翻译的全部规则：谁翻译、翻成什么、为什么空列表必须翻成「不可能」、`web_source_id` 为什么要写成两个分支、以及同一份过滤字典为什么在实际系统里会走进两个不同的翻译函数并得到两种略有差异的结果。

## 一句话职责

`_build_search_filter_clauses` 是搜索侧唯一的过滤翻译入口：它把前端风格的白名单键（`data_sources`、`document_types`、`owners`、`connector_types`、`document_ids`、`web_source_ids`）与日期边界，逐条翻译成 OpenSearch 的 `term`、`terms`、`bool.should` 与 `range` 子句，返回一个**扁平子句列表**；调用方再把这个列表整体塞进 `bool.filter`、kNN 子句的 `filter`、或聚合查询的 `query`，因此同一个列表必须在三种位置上都成立。

## 机制是什么

### 它解决什么

三个具体问题，每一个都能在代码里指到对应的一段：

1. **让界面词表和索引词表解耦**。前端如果直接发 `mimetype`，那么索引里任何一个字段改名都会立刻打穿前端。现在前端只认 `document_types` 这种面向用户的概念，改名的事发生在 `_SEARCH_FILTER_FIELDS` 这一张六行的表里。反过来，索引里 `owner` 这种命名也不必迁就界面的复数习惯。
2. **把「四种输入形态」收敛成「三种子句」**。上层的 API、聊天、suggest、nudges 都在往这里塞过滤字典，谁也没义务保证列表非空。翻译函数是唯一必须同时接受四种形态的地方，收敛完下游只见 `term`/`terms`/`range`，不必再判空。
3. **让「筛选后的语料」这件事有单一表达**。这个子句列表不只是查询条件，它还是 embedding 空间发现聚合的过滤条件、是 kNN 选邻居之前的过滤条件、也是 `raw_search_tool` 包住调用方 DSL 的那层 `filter`。三处共用同一个列表，才能保证「空间发现看到的语料」和「实际检索的语料」是同一批。

### 它不解决什么

四条边界，读代码时最容易高估它：

- **不做字段名校验**。`_SEARCH_FILTER_FIELDS.get(filter_key, filter_key)` 用的是带默认值的 `get`：表里没有的键会**原样当成索引字段名**用。传 `{"labels": ["collection:x"]}` 会直接生成 `term` 打在 `labels` 上，这恰好是集合成员过滤依赖的行为；但传 `{"text": ["x"]}` 也会照做。真正的白名单只在 suggest 那条路径上（`_filters_to_clauses`），搜索主路径没有。
- **不校验值的类型是否与字段匹配**。`page` 是 `integer`，往 `document_ids` 里塞一个整数也不会在这里报错，只会让 OpenSearch 在查询解析阶段拒绝或返回零条。
- **不判断空列表的产品语义**。它只负责执行「空列表 = 匹配不到」这条规则，至于这条规则对不对，是调用方的事：聊天链路用的是另一个函数，那个函数默认**忽略**空列表。
- **不保证子句顺序稳定**。子句顺序等于过滤字典的迭代顺序，也就是请求 JSON 里键的书写顺序。语义上无影响，但 `fingerprint(filter_clauses)` 会把顺序算进缓存键，于是同一组过滤条件换个键序就是一次缓存未命中。

### 上下游是谁

- **上游**是 `SearchService.search()`：它把 `filters`、`limit`、`score_threshold`、`result_mode` 写进 `auth_context` 的上下文变量，然后 `search_tool()` 从上下文里取回来。`search()` 每次调用都先 `set_search_filters(filters or {})` 重置，注释写得很直白——上下文变量在同一 task 内会存活，不重置就会让一次「不带过滤」的请求继承上一次请求的过滤范围。
- **下游**有三个消费者：`_discover_embedding_spaces` 把子句放进 `bool.filter` 做聚合；kNN 子句把它们放在 `knn_clause["filter"]` 里（引擎不支持内过滤时改走 `build_exact_filtered_knn_query`）；`bool.filter` 最后再兜一次。
- **邻居**是 `utils/opensearch_queries.py` 里的 `build_filter_clauses`。两者共用一张语义相同但物理上重复的映射表（`FILTER_FIELD_MAPPING`），却有一套不同的空列表语义和一个只有它才有的 `empty_list_matches_nothing` 开关。聊天链路（`chat_service`）走的是它，搜索链路走的是 `search_service` 里那份。

<figure class="wiki-viz" data-viz="openrag-filter-field-map" data-kind="flow-chart" data-title="过滤键到索引字段的映射分叉：六个白名单键走表、其余键原样透传、日期边界走独立分支"></figure>

## 数据结构长什么样

### 两张表：公开键与索引字段

`_SEARCH_FILTER_FIELDS` 是一张六行的字典，键是面向用户的维度名，值是索引里的真实字段：

| 公开键 | 索引字段 | mapping 类型 | 单值子句 | 多值子句 |
|---|---|---|---|---|
| `data_sources` | `filename` | `keyword` | `term` | `terms` |
| `document_types` | `mimetype` | `keyword` | `term` | `terms` |
| `owners` | `owner` | `keyword` | `term` | `terms` |
| `connector_types` | `connector_type` | `keyword` | `term` | `terms` |
| `document_ids` | `document_id` | `keyword` | `term` | `terms` |
| `web_source_ids` | `web_source_id` | `keyword`（新索引） | `bool.should` | `bool.should` |

这张表有三个不那么显然的性质。

**第一，它同时是映射表和白名单来源。** `_SUGGEST_LIST_FILTER_KEYS = tuple(_SEARCH_FILTER_FIELDS)` 直接从字典的键推出来。于是「suggest 允许哪些过滤键」和「映射表覆盖哪些键」永远不会漂移：加一行映射，suggest 自动放行；删一行，suggest 自动拒绝。这比维护两份平行清单可靠得多。

**第二，`labels` 不在表里，却依然能过滤。** 集合成员用的是 `labels: ["collection:<filter id>"]`，它靠的正是那个「表里没有就原样透传」的默认分支。所以「白名单」在这份代码里不是硬约束，而是一个「已知键改名、未知键直通」的约定。

**第三，日期不在表里。** `created_after` / `created_before` 不是列表维度，它们不参与 `term`/`terms` 分派，而是在循环结束后单独拼成一个 `range` 子句追加到列表尾部。这解释了为什么最终子句列表的最后一项总是日期（如果有日期的话）。

### 三种子句形态与一个「不可能值」

翻译的输出只有三种形状，加上一个哨兵值：

| 输入 | 输出子句 | 语义 |
|---|---|---|
| 空列表 `[]` | `{"term": {field: "__IMPOSSIBLE_VALUE__"}}` | 匹配不到任何文档 |
| 列表长度 1 | `{"term": {field: value}}` | 精确等于该值 |
| 列表长度大于 1 | `{"terms": {field: [v1, v2, …]}}` | 属于该集合 |
| 非列表（含 `None`） | 不产出子句 | 该维度视为未提供 |
| 日期边界 | `{"range": {"indexed_time": {"gte": …, "lte": …}}}` | 闭区间 |

`__IMPOSSIBLE_VALUE__` 这个哨兵值本身没有任何魔法：它只是一串不可能出现在 `filename`、`owner` 这些字段里的字面量。之所以选它而不是 `{"match_none": {}}`，一是 `match_none` 在某些位置（例如作为 `should` 的一个分支）语义不好读，二是 `term` 让日志里的子句形状和别的维度完全一致，排查时一眼能认出来这是「空列表」而不是「写错了的查询」。代价是这个值一旦被某个真实文档写成文件名，过滤就会被误打开——这属于可接受的命名约定风险，不是安全边界。

同一套规则在 `utils/opensearch_queries.py` 里有一份独立实现，差别只有一处：它多一个关键字参数 `empty_list_matches_nothing`，默认 `False`，此时空列表被**跳过**而不是变成哨兵。搜索链路调不到这个默认值，聊天链路拿到的正是这个默认值。

### `web_source_id` 的双分支

`_MAPPING_COMPATIBLE_FILTER_FIELDS` 只有一个成员：`web_source_id`。它走的不是普通的 `term`/`terms`，而是一个 `bool.should`：

```json
{
  "bool": {
    "should": [
      {"term": {"web_source_id": "w-9"}},
      {"term": {"web_source_id.keyword": "w-9"}}
    ],
    "minimum_should_match": 1
  }
}
```

多值时两个分支各自变成 `terms`，单值时各自是 `term`，形状对称。原因在索引的两个世代里：`web_source_id` 在新索引上由 `INDEX_BODY` 明确声明成 `keyword`，`term` 直接命中；而在更早的索引上，这个字段没有出现在建索引的映射里，写入时走动态映射，字符串字段被推断成 `text` 并自动长出一个 `.keyword` 子域——此时 `term` 打在 `web_source_id` 上会因为分词而匹配不到，打在 `web_source_id.keyword` 上才能精确命中。变量名 `_MAPPING_COMPATIBLE_FILTER_FIELDS`（mapping 兼容）说的正是这件事：这个维度的过滤要同时兼容两种 mapping，配套测试的名字就叫「同时匹配当前与旧版 keyword mapping」。

关键在于**两个分支同时发出去不会互相干扰**。在 `keyword` 映射的新索引上，`web_source_id.keyword` 这个子域并不存在，OpenSearch 对一个未映射字段的 `term` 查询不报错，只是匹配零条；`minimum_should_match: 1` 让整个 `bool` 由第一个分支决定。在老索引上反过来：第一个分支零条，第二个分支命中。一个子句同时兼容两种 mapping，代价是每次过滤多一个恒为零的分支。

值得注意的是，索引初始化里的 `_ensure_keyword_mappings` 回头补 keyword 的字段清单是 `allowed_users`、`allowed_groups`、`allowed_principals`、`ingest_run_id`、`connector_file_id`、`labels`——**没有 `web_source_id`**。也就是说，这条历史包袱不是靠「启动时把老索引改成新 mapping」解决的，而是靠查询侧的双分支绕过去的。这是一个有意的选择：改 mapping 需要 reindex，而查询侧多一个分支只是几十字节的 DSL。

<figure class="wiki-viz" data-viz="openrag-web-source-id-keyword" data-kind="struct-layout" data-title="同一份过滤条件在新老两种 mapping 上的命中路径：keyword 直命中与 text 加 .keyword 子域的分叉"></figure>

### 子句列表的最终装配位置

翻译函数只产出一个扁平列表，它被塞进三个不同深度：

| 消费点 | 装配形态 | 约束的是谁 |
|---|---|---|
| 空间发现聚合 | `{"query": {"bool": {"filter": clauses}}}` | 参与聚合的语料 |
| kNN 内过滤 | `{"knn": {field: {…, "filter": {"bool": {"filter": clauses}}}}}` | 选邻居之前的候选集 |
| 外层布尔查询 | `{"bool": {…, "filter": clauses}}` | 最终命中的文档 |

三处用同一个列表，是为了让「发现到的 embedding 空间」「kNN 邻居」「最终结果」看到同一批文档。只要有一处漏了，就会出现「空间是从全库发现的、邻居是从全库选的、结果又被过滤掉」这种组合，表现为分页深度不够或结果数量莫名其妙地少。

## 怎么实现的

### 第一步：遍历过滤字典，先按类型分流

翻译函数的第一件事不是查表，而是判类型：

```python
for filter_key, values in (filters or {}).items():
    if not isinstance(values, list):
        continue
    field_name = _SEARCH_FILTER_FIELDS.get(filter_key, filter_key)
```

这一步决定了「非列表」被安静丢掉。`{"owners": None}`、`{"owners": "alice"}` 都不会产生任何子句，也不会报错。这个宽容是有意的：上层的过滤字典来自 JSON 请求体，类型完全由调用方决定，一个 `null` 不该让整个搜索 500。

但宽容也有代价，而且这个代价在 nudges 里被显式处理过：`native_nudges` 在调搜索之前先跑一遍 `_without_empty_lists`，把这些空列表键删掉；它给出的理由是「流程会忽略它们，但搜索会把它们当成匹配不到」。换句话说，同一份过滤字典，聊天流程和搜索流程对空列表的理解不同，所以 nudges 干脆在边界上把它们清掉，避免两套语义打架。

### 第二步：空列表变成哨兵，而不是被跳过

```python
if not values:
    clauses.append({"term": {field_name: "__IMPOSSIBLE_VALUE__"}})
```

这一步是整页最反直觉的一行。产品上「没有选中任何文件类型」通常被读成「不限文件类型」，可这里的实现是「一条都别要」。为什么？

因为真正决定语义的地方不在后端，而在前端：`buildSearchPayloadFilters` 只在某个维度的数组长度大于 0 时才把该键写进请求体。也就是说，界面上「没有选」这个状态**根本不会发出这个键**，请求体里压根没有 `data_sources`。一旦某个键真的出现在请求体里并且是空数组，那它表达的就不是「不限」，而是「我明确筛了一个空集」——比如 API 调用方显式传了 `{"data_sources": []}`，或者保存的过滤器里藏着一个已经失效的空列表。

把这两种情况分开处理，是这套设计里最重要的一条语义分界：**键不存在 = 不限；键存在但为空 = 全不匹配**。哨兵值就是这条分界的实现。

前端还有一个细节和它配合：`normalizeFilterDimension` 会把含 `*` 的数组整个变成 `[]`，而 `buildSearchPayloadFilters` 随后又因为长度为 0 把这个键丢掉。于是「全选」在线上表达成「键缺席」，一次都没有走到哨兵分支上。后端的 `_strip_wildcards` 做的是同一件事的另一半：解析保存的过滤器时，含 `*` 的维度和空维度一律跳过，日期边界则原样保留。

### 第三步：单值走 term，多值走 terms

```python
elif len(values) == 1:
    clauses.append({"term": {field_name: values[0]}})
else:
    clauses.append({"terms": {field_name: values}})
```

分成两支而不是一律用 `terms`，纯粹是为了 DSL 可读性与命中路径：单元素的 `terms` 在 OpenSearch 里会走一遍集合展开，而 `term` 是直接的倒排查表；更重要的是日志和调试时，`{"term": {"filename": "q3.pdf"}}` 比 `{"terms": {"filename": ["q3.pdf"]}}` 更能表达「这是一个精确查找」。

注意 `term` 与 `terms` 都要求字段是 `keyword`（或未分词）。映射表里这六个字段在 `INDEX_BODY` 中全部是 `keyword`，所以精确匹配成立。唯一的例外就是上节讲的 `web_source_id` 的老索引。

### 第四步：mapping 兼容字段展开成 should

`web_source_id` 的分支插在空列表之后、单值多值之前，用 `if field_name in _MAPPING_COMPATIBLE_FILTER_FIELDS` 判定。它的实现里有一个值得学的细节：**先算 `terms_query`，再算 `keyword_query`，两支用完全相同的单值/多值判据**：

```python
terms_query = ({"term": {field_name: values[0]}}
               if len(values) == 1
               else {"terms": {field_name: values}})
keyword_field = f"{field_name}.keyword"
keyword_query = ({"term": {keyword_field: values[0]}}
                 if len(values) == 1
                 else {"terms": {keyword_field: values}})
```

如果把 `keyword_field` 那一支偷懒写成永远 `terms`，单值场景下生成的 DSL 仍然能用（`terms` 单元素等价于 `term`），但两份子句形状就不对称了，排查时容易误判「为什么这里多一层」。这种「宁可多写四行也要保持对称」的写法，在读日志时回报很高。

### 第五步：日期边界单独追加，并且要先把时间补全

循环结束后才处理日期：

```python
date_clause = build_date_range_query(
    "indexed_time",
    gte=(filters or {}).get("created_after") or None,
    lte=(filters or {}).get("created_before") or None,
)
if date_clause is not None:
    clauses.append(date_clause)
```

两个 `or None` 把空字符串和 `None` 都折成「没有这个边界」，于是只有一个边界时 `range` 里就只有 `gte` 或只有 `lte`，两个都没有时 `build_date_range_query` 返回 `None`，一个子句都不追加。

`build_date_range_query` 里真正的活是 `normalize_date_bound`：它把 `2026-10-10` 这种省略了时分秒的写法补成 `2026-10-10T00:00:00.000000Z`。理由写在函数注释里——API 校验把 `2026-10-10` 读成当天零点，而 OpenSearch 对 `lte` 上缺失的部分会**向后展开到当天、当分、当秒的末尾**。两边对同一个字符串的理解不一致，就会让「截止到 10 月 10 日」这个筛选悄悄多包含或少包含一段时间。把省略的部分显式补成零，是让两边对齐的最省事办法；调用方自己写了小数秒的则原样保留，不覆盖。

这条链上游还有一道校验：`validate_date_filter_bounds` 要求边界必须是字符串，并且 `created_after` 不能晚于 `created_before`，违反直接 422。校验发生在 API 层，翻译层假定进来的已经是合法字符串——所以 `normalize_date_bound` 遇到不匹配正则的值只是原样返回，不做二次报错。

### 第六步：按 result_mode 追加记录类型排除

翻译完用户条件，`_add_result_mode_filter` 还会按结果面追加一条：

```python
if result_mode != "chunks":
    return filter_clauses
return [*filter_clauses, {"bool": {"must_not": [
    {"terms": {"record_kind": sorted(_CHUNK_SEARCH_EXCLUDED_RECORD_KINDS)}}]}}]
```

被排除的是 `web_source` 与 `web_page_manifest`——网站来源的清单记录。它们与可检索的网页分块共用同一个文档索引，但不含正文、也不含向量，一旦被普通搜索命中就只会给出空上下文。`sorted()` 让 `{"web_source", "web_page_manifest"}` 这个集合每次序列化成同一个数组顺序，缓存键才稳定。

注意它只在 `result_mode == "chunks"` 时追加。知识库视图有自己的结果模式和投影路径，不该被这条排除规则连带影响——这也是为什么它必须知道「这次查询是谁发起的」，而不是无条件排除。

### 第七步：样本数据排除是最后一道，也是唯一不走映射的

如果本次搜索要求排除样本数据，`_search` 会在拿到子句列表后再追加一条常量：

```python
_SAMPLE_DATA_EXCLUSION = {"bool": {"must_not": [{"term": {"is_sample_data": "true"}}]}}
```

它和别的子句有三点不同：不在映射表里、不经过 `term`/`terms` 分派、值是字符串 `"true"`。`is_sample_data` 不在 `INDEX_BODY` 声明的字段里，而 `document_index_writer` 写入时写的就是字符串 `"true"`（`doc["is_sample_data"] = "true"`），所以这里必须用字符串而不是布尔，否则精确匹配不上。这条常量被定义成模块级字典，于是所有查询体共享同一个对象——前提是没有任何调用方去改它，这一点在代码里靠「只追加不改写」的约定维持。

### 第八步：suggest 路径换一个入口，但落到同一个翻译函数

搜索框边打字边出建议走的是另一条函数：

```python
def _filters_to_clauses(filters: dict[str, Any]) -> list[dict[str, Any]]:
    supported: dict[str, Any] = {}
    for key in _SUGGEST_LIST_FILTER_KEYS:
        values = filters.get(key)
        if isinstance(values, list):
            supported[key] = [v for v in values if isinstance(v, str)]
    for key in _SUGGEST_DATE_FILTER_KEYS:
        value = filters.get(key)
        if isinstance(value, str):
            supported[key] = value
    return _build_search_filter_clauses(supported)
```

它先做两件事：**只保留白名单键**，**只保留字符串值**。然后原样交给同一个翻译函数。所以 suggest 与主搜索的 DSL 形状完全一致，差别只在入口处收窄了面：suggest 是每敲一个键就要打一次的接口，任何能让调用方指定任意索引字段的能力都该在这里被砍掉。副作用是 `labels` 过滤在 suggest 上不可用——集合成员筛选只能等主搜索那一次。

这里也解释了为什么两个函数名字那么像（`_filters_to_clauses` 与 `_build_search_filter_clauses`）：前者是「收窄输入」，后者是「生成子句」，职责不重叠，合起来才是一条完整链路。

<figure class="wiki-viz" data-viz="openrag-filter-clause-matrix" data-kind="matrix-grid" data-title="空列表、单值、多值在六个维度与日期上的子句生成格：同一张表决定 DSL 形状"></figure>

## 一次操作里数据怎么变

拿一次真实形状的请求走完。用户在知识库页勾了一个文件、把「所有者」勾了又取消、勾了「URL 网页」连接器、点进某个网站来源、并把起始日期设成 2026-10-07；结果面是分块，且这次要求排除样本数据。

请求体里的过滤字典（键顺序即子句顺序）：

```json
{
  "data_sources": ["q3.pdf"],
  "owners": [],
  "connector_types": ["url"],
  "web_source_ids": ["w-9"],
  "created_after": "2026-10-07"
}
```

逐步看子句列表长成什么样。

| 步 | 动作 | 子句列表长度 | 新增子句 |
|---|---|---|---|
| 0 | 起点：`filters` 进上下文，`search()` 重置过滤 | 0 | 无 |
| 1 | `data_sources` 单值 → `term` | 1 | `term` 打 `filename` |
| 2 | `owners` 空列表 → 哨兵 | 2 | `term` 打 `owner`，值 `__IMPOSSIBLE_VALUE__` |
| 3 | `connector_types` 单值 → `term` | 3 | `term` 打 `connector_type` |
| 4 | `web_source_ids` 走兼容分支 → `should` 两支 | 4 | `bool.should` 打 `web_source_id` 与 `.keyword` |
| 5 | `created_after` 补全成显式时刻 → `range` | 5 | `range` 打 `indexed_time`，只有 `gte` |
| 6 | `result_mode == chunks` → 排除清单记录 | 6 | `bool.must_not` 打 `record_kind` |
| 7 | `exclude_sample_data` → 追加常量 | 7 | `bool.must_not` 打 `is_sample_data` |
| 8 | 子句列表进入三个消费点 | 7 | 无新增，只是复用 |

第 5 步之后，子句列表的形状是这样的（省略了前后两条 `must_not`）：

```json
[
  {"term": {"filename": "q3.pdf"}},
  {"term": {"owner": "__IMPOSSIBLE_VALUE__"}},
  {"term": {"connector_type": "url"}},
  {"bool": {"should": [
    {"term": {"web_source_id": "w-9"}},
    {"term": {"web_source_id.keyword": "w-9"}}
  ], "minimum_should_match": 1}},
  {"range": {"indexed_time": {"gte": "2026-10-07T00:00:00.000000Z"}}}
]
```

四个点值得留意。

**第一，第 2 步之后这次查询的结局已经定了。** 那个哨兵 `term` 会匹配不到任何文档，后面所有的 kNN 与关键词打分都是在空集上做的。也就是说，用户「勾了又取消」这个动作，在请求体里留下的不是「不限」，而是「一条都不要」。前端之所以没出问题，是因为它在组请求体时把这个空数组整个丢掉了——后端这段代码在正常 UI 路径上根本不会被执行。

**第二，第 4 步的两个分支里必定有一个恒为零。** 在新索引上 `.keyword` 子域不存在，在老索引上主字段是分词字段。`minimum_should_match: 1` 让整个 `bool` 的成立条件退化成「至少一支命中」，因此两种 mapping 下都恰好有一支有效。这不是「两个条件都要满足」，而是「两个写法里总有一个是对的」。

**第三，第 6 步和第 7 步都是 `must_not`，但它们的作用域不同。** 第 6 步排除的是**记录类型**，它保证网站来源的清单记录不混进分块结果；第 7 步排除的是**数据来源标记**，它保证内置样本不污染用户的检索。两条都是 `bool.must_not` 包一层，而不是直接写 `must_not` 在顶层 `bool` 里——因为它们要作为独立子句被追加进 `filter` 数组，而 `filter` 数组的元素必须是完整查询。

**第四，第 8 步不是「再翻译一次」。** 子句列表被原样复用三次：一次进聚合查询、一次进 kNN 的 `filter`、一次进外层 `bool.filter`。三处引用的是同一批字典对象，所以排错时打印任意一处都能看到全貌；反过来说，任何一处被就地修改都会污染另外两处，这也是为什么追加一律用 `[*clauses, new]` 新建列表，而不是 `append`。

### 空列表那条路再走一遍

把上面请求里的 `owners` 从 `[]` 换成缺席，其余不动，差异只有一处：子句列表长度从 7 变成 6，`owner` 上的哨兵消失，结果从「零条」变成「所有满足其余条件的分块」。这两个请求的 JSON 只差一个键值对，语义却从「全不匹配」跳到「不限所有者」。

这就是为什么这页反复强调「键缺席」与「键为空」必须分开。如果翻译函数对空列表选择跳过（也就是 `build_filter_clauses` 的默认行为），这两个请求会得到完全相同的结果，那么「用户明确筛了一个空集」这个意图就永久丢失，界面上也无法区分「我筛了但没结果」和「我没筛所以有结果」。

## 关键取舍

### 取舍一：空列表翻译成「不可能」，而不是被忽略

代价是翻译函数与聊天链路那个同名函数行为不一致：同一个 `{"owners": []}`，搜索返回零条，聊天流程把它当成没写。这份不一致必须靠 `native_nudges` 这种边界处的预处理来抹平，多了一个需要人记住的隐式约定。

换成两边统一「忽略」会怎样：搜索页上「勾了又取消」的维度会静默变成不限，用户以为自己还在筛选，实际已经放开全库。在知识库这种以「缩小范围」为核心价值的界面上，这个方向的错比「多筛掉几条」严重得多。**用一个可诊断的零结果换掉一个不可见的范围放大**，这笔交易在这里是明确的。

### 取舍二：`web_source_id` 写两个分支，而不是启动时统一 mapping

代价是每次带这个维度的查询都多发一个恒为零的子句，而且读代码的人必须先知道「这是为了兼容动态映射的老索引」才能理解它，否则会以为写重复了。

换成启动时 `_ensure_keyword_mappings` 把老索引补成 `keyword` 会怎样：`keyword` 与 `text` 之间不能就地转换，必须 reindex 整个文档索引。对一个可能有几十万分块的部署来说，这是一次带停机风险的重活，而它要修的只是「一个维度的精确过滤在老库上失效」。**用查询侧几十字节的冗余换掉一次全量重建索引**，在兼容性问题上几乎是标准答案。

### 取舍三：未知键原样透传，而不是硬拒

代价是搜索主路径没有字段白名单：调用方可以指定任意字段名，包括 `text`、`page` 这种明显不该当过滤维度的字段，最坏情况是一次查询报错或扫全表。真正的防线放在了 suggest 那条入口上。

换成硬白名单会怎样：`labels` 立刻就废了——集合成员过滤靠的正是透传，而 `labels` 有意不在 `_SEARCH_FILTER_FIELDS` 里（它不是面向用户的维度，是内部标记）。要么把 `labels` 塞进映射表污染公开词表，要么为它开一个例外分支，两种都比「未知键直通」更绕。**用一个需要调用方自律的开放面，换掉映射表的纯洁性**，这是内部 API 常见的选择。

### 取舍四：日期在循环外单独追加，而不是当成第七个维度

代价是子句列表的尾部永远有一个形状不同的元素，写测试时必须记得它排在最后；而且 `created_after`/`created_before` 这两个键在映射表里查不到，读代码的人会短暂困惑「它们是怎么进来的」。

换成把日期做成映射表里的两个条目会怎样：映射表的每个值都要参与 `term`/`terms` 分派，而日期需要的是 `range` 加两个不同的边界语义（`gte` 与 `lte`），一个键一个值表达不了。要让表驱动成立，就得把值从「字段名」升级成「字段名加子句构造器」，那才是真正的过度设计。**用一个循环外的特例换掉一张只会有一个特例的表**，这是这里最省事的选择。

## 边界与常见误解

**误解一：以为空列表等于「不限」。** 实际是「全不匹配」。空列表被翻译成打在映射字段上的 `__IMPOSSIBLE_VALUE__` 哨兵，匹配零条文档。「不限」在协议里的表达是**键缺席**，前端 `buildSearchPayloadFilters` 只在数组非空时才写入该键，所以正常 UI 路径永远发不出空数组。这个区别是 API 层的语义边界，不是实现细节。

**误解二：以为 `web_source_id` 的两个分支是「或」关系的两个可选写法。** 实际是同一份语义在两种 mapping 下的两个物理路径，而且必定有一支恒为零：新索引上没有 `.keyword` 子域，老索引上主字段被分词。它们不是「满足任一即可」的两个条件，而是「总有一个是对的」的两个候选地址。

**误解三：以为 `_SEARCH_FILTER_FIELDS` 是白名单。** 它只是映射表。`get(filter_key, filter_key)` 的默认值让未知键原样变成索引字段名，`labels` 正是靠这条通道工作的。真正的白名单在 `_filters_to_clauses` 里，而且只覆盖 suggest 入口。

**误解四：以为搜索与聊天共用同一个翻译函数。** 实际有两份实现、两张语义相同但物理重复的映射表。差别不止名字：`build_filter_clauses` 多一个 `empty_list_matches_nothing` 开关且默认关闭，也**没有** `web_source_id` 的双分支。所以同一条 `web_source_ids` 过滤，走聊天流程时是在主字段上直接 `term`，走搜索流程时才享受 mapping 兼容——两者在老索引上的行为可能不同。

**误解五：以为过滤只作用在最终结果上。** 实际上它同时进三个位置，其中 kNN 那一处最要紧：`knn_clause["filter"]` 让过滤发生在**选邻居之前**。如果只在最外层 `bool.filter` 上过滤，语义就退化成「先取全局 top-k 再筛」，被筛掉的文档会白白占掉 k 个名额，结果数量随过滤严格程度骤降。引擎不支持内过滤时改走 `build_exact_filtered_knn_query`，就是同一个目的的另一条实现路径。

**误解六：以为日期边界原样透传给 OpenSearch 最省事。** 实际必须先把省略的时分秒补成显式时刻。API 校验把 `2026-10-10` 读成当天零点，而 OpenSearch 对 `lte` 上缺失的部分会向后展开到当天末尾；两边理解不一致，筛选区间就会悄悄偏移。`normalize_date_bound` 只补零、不覆盖调用方已写的小数秒，是让两边对齐的最小改动。

**误解七：以为子句顺序是固定的、可以拿来当缓存键。** 实际顺序等于请求 JSON 里键的书写顺序，再加上固定的尾部（日期、记录类型排除、样本排除）。`fingerprint` 对子句列表做的是保序序列化，所以同一组过滤条件换个键序就是一次缓存未命中——只影响空间发现缓存的命中率，不影响正确性。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/services/search_service.py` | `_SEARCH_FILTER_FIELDS` | 六行公开键到索引字段的映射表，同时是 suggest 白名单的来源 |
| `src/services/search_service.py` | `_MAPPING_COMPATIBLE_FILTER_FIELDS` | 只有一个成员 `web_source_id`，决定谁走双分支 |
| `src/services/search_service.py` | `_build_search_filter_clauses` | 全文主角：类型分流、空列表哨兵、单值多值、双分支、日期追加 |
| `src/services/search_service.py` | `_filters_to_clauses` | suggest 入口：先收窄到白名单键与字符串值，再交给主角 |
| `src/services/search_service.py` | `_add_result_mode_filter` | 按结果面追加 `record_kind` 排除，只在分块模式下生效 |
| `src/services/search_service.py` | `_SAMPLE_DATA_EXCLUSION` | 排除内置样本的常量子句，不走映射表、值用字符串 |
| `src/utils/opensearch_queries.py` | `build_filter_clauses` | 另一份翻译实现，带 `empty_list_matches_nothing` 开关 |
| `src/utils/opensearch_queries.py` | `FILTER_FIELD_MAPPING` | 与搜索侧语义相同、物理重复的第二张映射表 |
| `src/utils/opensearch_queries.py` | `build_date_range_query` | 只在有边界时产出 `range`，两个都没有则返回 `None` |
| `src/utils/opensearch_queries.py` | `normalize_date_bound` | 把省略的时分秒补成显式时刻，与 OpenSearch 的展开规则对齐 |
| `src/utils/opensearch_queries.py` | `supports_inner_knn_filter` | 判定向量字段引擎是否支持 kNN 子句内过滤 |
| `src/utils/opensearch_queries.py` | `build_exact_filtered_knn_query` | 不支持内过滤时的替代：过滤先于打分 |
| `src/config/settings.py` | `INDEX_BODY` | 六个映射字段的权威类型声明，全是 `keyword` |
| `src/api/v1/_filter_resolution.py` | `_FILTER_DIMENSIONS` | 保存过滤器解析时的维度清单，含 `labels` |
| `src/api/v1/_filter_resolution.py` | `_strip_wildcards` | 把含 `*` 与空的维度在进入翻译前就摘掉 |
| `frontend/lib/filter-normalization.ts` | `buildSearchPayloadFilters` | 只在数组非空时写键，保证「不限」表达为键缺席 |
| `frontend/lib/filter-normalization.ts` | `normalizeFilterDimension` | 把含 `*` 的维度折成空数组 |
| `src/services/native_nudges.py` | `_without_empty_lists` | 边界处清掉空列表键，避开两套空列表语义的冲突 |

## 参考

- [OpenSearch: Term query](https://docs.opensearch.org/latest/query-dsl/term/term/)：`term` 只对 `keyword` 或未分词字段做精确匹配，这是映射表里六个字段必须是 `keyword` 的原因。
- [OpenSearch: Terms query](https://docs.opensearch.org/latest/query-dsl/term/terms/)：多值过滤的等价写法，以及它与单值 `term` 在命中路径上的差别。
- [OpenSearch: Boolean query](https://docs.opensearch.org/latest/query-dsl/compound/bool/)：`filter` 不参与打分、`minimum_should_match` 对 `should` 分支的收敛作用，也是双分支兼容方案成立的前提。
- [OpenSearch: Range query](https://docs.opensearch.org/latest/query-dsl/term/range/)：日期上缺失的时分秒如何被展开，解释了为什么必须先补成显式时刻。
- [OpenSearch: Dynamic mapping](https://docs.opensearch.org/latest/mapping/dynamic-mapping/)：字符串字段被推断成 `text` 并自动生成 `.keyword` 子域，这是 `web_source_id` 历史包袱的来源。

## 与主核 / AI 的关系

主核的过滤也是「请求层词表」到「存储层条件」的一次翻译，但没有独立成函数：条件在查询编译阶段就地拼出来，空集合的处理散落在各个算子里。对照这一页，四条工程启示：

1. **验收「空集」的语义，比验收「非空」重要。** 空列表、缺席、通配符三者在产品上都可以读成「不限」，代码里却是三种不同结果。这类语义必须在协议层写死（键缺席即不限、空数组即空集），并且让前后端各写一条规则去守它，而不是靠某个函数里的 `if`。
2. **兼容性优先放在查询侧，而不是数据侧。** 老 mapping 的问题用一个双分支查询绕过去，代价是几十字节的 DSL；放在数据侧就要 reindex。凡是「改数据」与「改查询」都能解决的问题，先算一遍改数据的停机成本。
3. **同一个概念只允许一张权威表。** 这里有两张语义相同的映射表，它们的差异（双分支、空列表开关）已经造成了行为分歧。可以让两张表存在，但必须有一条测试把它们的差异显式钉住，否则下一次改一张表的人不会知道另一张也在用。
4. **过滤要作用在「选候选」之前。** kNN 内过滤与外层过滤的区别不是性能优化，而是语义：先选后筛会丢掉本该出现的结果。任何「先取 top-k 再过滤」的实现都该被当成 bug 而不是近似。
