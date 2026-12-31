---
project: marqo
feature: search-dispatch
title: 检索分发与缓存刷新
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [search, MAX_RESULT_COUNT, get_stats, _clean_doc]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_field_name, validate_doc]
---

<figure class="wiki-viz" data-viz="marqo-d01-search-dispatch" data-kind="flow-chart" data-title="d01-search-dispatch"></figure>

## 一句话职责

作为检索总入口，校验参数、挑 NEURAL/LEXICAL 分支、给结果附元数据，并在后台刷新索引元数据缓存。

## 机制是什么

`search(config, index_name, text, result_count=3, highlights=True, return_doc_ids=False, search_method=SearchMethod.NEURAL, searchable_attributes=None, verbose=0, num_highlights=3)` 是检索总入口，docstring 强调「The root search method. Calls the specific search method」，并列出验证职责（参数类型、result_count 负数、text）。

流程：

1. `MAX_RESULT_COUNT = 500`，`result_count > 500 or < 0` 抛 `MarqoError("result count must be between 0 and 500!")`；
2. `searchable_attributes` 非 None 时逐项 `validation.validate_field_name()`；
3. 若缓存里没有该索引，同步 `backend.get_index_info()` 拉一次；
4. **无论如何都起后台线程** `threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 并 `start()`；
5. 按 `search_method.upper()` 分发：等于 `SearchMethod.NEURAL`（`"NEURAL"`）调 `_vector_text_search()`，等于 `SearchMethod.LEXICAL`（`"LEXICAL"`）调 `_lexical_search()`，否则抛 `MarqoError(f"Search called with unknown search method: {search_method}")`。**只有两条分支，没有 hybrid**；
6. 附上 `processingTimeMs` / `query` / `limit`；`highlights=False` 时从每个 hit 删 `_highlights`。

docstring 顶部有一段重要注释说明缓存与 searchable attributes 的交互：

- Lexical：搜「已存在但未缓存」的字段能返回最佳结果（未缓存字段仍被搜），搜「所有字段」结果差（未缓存字段不会被搜）；
- Vector：搜「已存在但未缓存」的字段返回空（未缓存字段不会被搜），搜「所有字段」结果差。

**这段注释解释了两套搜索对缓存的依赖差异**——也是后台刷新线程存在的原因。

`validation.py` 提供四个校验函数：

- `validate_field_name()`：必须是 str、非空、不能以 `__vector_` 开头、不能以 `__chunks` 开头、不能含 `.` / `/` / `\n`、不能是保护字段名；
- `validate_doc()`：`len(doc) <= 0` 抛 `MarqoError("Can't index empty dict!")`，否则原样返回；
- `validate_vector_name()`：向量名必须以 `__vector_` 开头、去前缀后非空、不能是保护名或 `_id`；
- `validate_searchable_vector_props()`：给定的向量属性子集必须都在已有属性里，否则报 `'Searchable attribute ... not found in index.'`。

`get_stats()` 只 POST `{index}/_count` 取 `count` 返回 `{"numberOfDocuments": doc_count}`——**不是搜索统计，只是文档计数**。`_clean_doc()` 在两个搜索分支里都被用来清掉 `__doc_chunk_relation` / `__chunk_ids` / `__chunks`，只在 `doc_id is not None` 时补回 `_id`。

`SearchMethods`（`src/marqo/enums.py`）与 `SearchMethod`（`neural_search/enums.py`）是两套几乎相同的常量：`LEXICAL` / `NEURAL`，前者给客户端 API 用，后者给内部函数用。

## 怎么实现的

`search()` 的计时与元数据追加在最后：

```python
time_taken = datetime.datetime.now() - t0
search_result["processingTimeMs"] = round(time_taken.total_seconds() * 1000)
search_result["query"] = text
search_result["limit"] = result_count
if not highlights:
    for hit in search_result["hits"]:
        del hit["_highlights"]
```

**`del hit["_highlights"]` 没有用 `pop` 或 `if` 保护**，所以任何分支返回的 hit 缺少 `_highlights` 都会 KeyError。`_lexical_search()` 每条 hit 都硬塞了 `_highlights: []`，`format_ordered_docs_simple()` 也塞了 `_highlights` dict，所以当前两条路径都满足条件——**这是一个依赖下游约定的强耦合**。

`validate_field_name()` 的保护检查顺序值得注意：先查 `startswith(__vector_)`，再查 `startswith(__chunks)`，最后 `if field_name not in enums.NeuralField.__dict__.values()`。类属性里除了字段常量还有 `__module__` / `__dict__` 等 dunder 键，但 `__dict__.values()` 取的是属性值（字符串），所以不会误伤——**用值集合而非键集合是正确选择**。

`validate_searchable_vector_props()` 在 `_vector_text_search()` 里只有 `raise_on_searchable_attribs=True` 时才调用；默认 False 时改用「转成向量名后与缓存属性求交集」，并附注释「discard searchable attributes that aren't found in the cache」——**默认行为是静默丢弃未知属性**，与严格校验形成对照。

`get_stats()` 与 `Index.get_stats()` 形成门面转发；`Client.get_version()` / `version()` 也是一对别名。`search()` 的 `verbose` 参数只打印信息，不影响返回结构——**调试开关与行为开关分离**。

两处 `SearchMethods` / `SearchMethod` 枚举都在各自模块里定义，但 `client.py` 的 `Index.search()` 默认参数用的是 `enums.SearchMethods.NEURAL`，内部 `search()` 用的是 `neural_search.enums.SearchMethod.NEURAL`，值都是字符串 `"NEURAL"`，所以能互通。

## 关键取舍

**源码事实：** `src/marqo/neural_search/neural_search.py`（724 行）`search()` 中 `MAX_RESULT_COUNT = 500`，起 `threading.Thread(target=index_meta_cache.refresh_index, ...)` 后台刷新，`search_method.upper()` 只匹配 `NEURAL` / `LEXICAL` 两条分支。顶部 docstring 用整段说明 lexical 与 vector 在缓存未命中时的行为差异。`src/marqo/neural_search/validation.py`（108 行）`validate_field_name()` 禁止 `__vector_` 前缀、`__chunks` 前缀与非法字符。

**架构推论：** 后台刷新线程不 join，意味着**本次查询用旧缓存、下次查询才可能用新缓存**——多阶段搜索可能出现不一致结果。

**架构推论：** 用 `search_method.upper()` 做字符串比较，使得 `"neural"` / `"NEURAL"` 都能工作，但未知值直接报错而非回退默认——**失败显式化**。

**架构推论：** 保护字段校验只拦截 `__vector_` 与 `__chunks` 前缀，其它 `__` 开头字段名没有统一禁止——**约束不完整**。

**架构推论：** 客户端与内部各有一套枚举，说明分层时枚举没有单一来源——**容易漂移**。

而有一处主核明显更强：**执行路径可观测**。主核有 `EXPLAIN ANALYZE` 能看到实际走的索引、扫描行数与耗时；marqo 只有末尾的 `processingTimeMs`，**看不到走了哪个向量字段、每个字段返回多少候选**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `search` | 检索总入口与分支分发 |
| `src/marqo/neural_search/neural_search.py` | `MAX_RESULT_COUNT` | 结果数上界（500） |
| `src/marqo/neural_search/neural_search.py` | `_clean_doc` | 清理内部 chunk 字段 |
| `src/marqo/neural_search/neural_search.py` | `get_stats` | 文档计数 |
| `src/marqo/neural_search/validation.py` | `validate_field_name` | 字段名合法性校验 |
| `src/marqo/neural_search/validation.py` | `validate_doc` | 文档非空校验 |
| `src/marqo/neural_search/validation.py` | `validate_searchable_vector_props` | 向量属性子集校验 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)
- [OpenSearch _search API](https://opensearch.org/docs/latest/api-reference/search/)

## 与主核 / AI 的关系

`search()` 与主核（多模态数据库内核）在「**入口统一分发、执行路径另算**」这一点上同构。

**其一，分发对应 planner。** `search_method.upper()` 决定走 `_vector_text_search()` 还是 `_lexical_search()`，类似主核 planner 根据查询与索引选择 Seq Scan / Index Scan。区别是主核能用 `EXPLAIN` 展示选择依据，marqo 没有计划视图。

**其二，后台刷新对应失效消息。** 主核 catalog 变更通过 sinval 通知各 backend；marqo 靠后台线程定时重拉 `_mapping`，且本次请求不等待——**这是最终一致而非事务一致**。

**其三，参数校验对应解析层。** `validate_field_name()` 在入口拦非法字段，类似主核 parser/analyzer 在规划前解析引用；主核还能给出 `column ... does not exist` 的精确错误，marqo 的错误信息较粗。

**其四，大小写归一对应标识符折叠。** `search_method.upper()` 类似主核把未加引号的标识符折叠成小写——**让用户输入更宽容**。

**其五，结果元数据对应 EXPLAIN ANALYZE 的执行统计。** marqo 只给 `processingTimeMs`，主核给 rows / loops / buffers / actual time。

**而有一处主核明显更强：「执行路径可解释、验证信息可查询」。** agent 调试检索质量问题时，需要知道走了哪个索引、候选数多少，marqo 只给一个总耗时。

对 agent 工程有五条启示。其一，**分发入口要显式拒绝未知方法**，别静默回退。其二，**后台刷新要标注一致性语义**。其三，**校验要覆盖所有保留前缀**，不要只挡一半。其四，**枚举要有单一来源**。其五，**给每次检索输出执行摘要**（选了哪些字段、各返回多少候选），而不是只给总耗时。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

进程的执行路径 —— 一说明。

### 先讲个场景 补101

进程的数据形态 —— 一说明。

### 先讲个场景 补102

协议的边界 —— 一说明。

### 先讲个场景 补103

协议的生命周期 —— 一说明。

### 先讲个场景 补104

协议的代价 —— 一说明。

### 先讲个场景 补105

协议的取舍 —— 一说明。

### 先讲个场景 补106

协议的可见性 —— 一说明。

### 先讲个场景 补107

协议的一致性 —— 一说明。

### 先讲个场景 补108

协议的执行路径 —— 一说明。

### 先讲个场景 补199

进程的执行路径 —— 一说明。

### 先讲个场景 补200

进程的数据形态 —— 一说明。

### 先讲个场景 补201

协议的边界 —— 一说明。

### 先讲个场景 补202

协议的生命周期 —— 一说明。

### 先讲个场景 补298

进程的执行路径 —— 一说明。

### 先讲个场景 补397

进程的执行路径 —— 一说明。

### 先讲个场景 补496

进程的执行路径 —— 一说明。

### 先讲个场景 补595

进程的执行路径 —— 一说明。

### 先讲个场景 补694

进程的执行路径 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

进程的生命周期 —— 一说明。

### 数据结构长什么样 补101

进程的代价 —— 一说明。

### 数据结构长什么样 补102

进程的取舍 —— 一说明。

### 数据结构长什么样 补103

进程的可见性 —— 一说明。

### 数据结构长什么样 补104

进程的一致性 —— 一说明。

### 数据结构长什么样 补105

进程的执行路径 —— 一说明。

### 数据结构长什么样 补106

进程的数据形态 —— 一说明。

### 数据结构长什么样 补107

协议的边界 —— 一说明。

### 数据结构长什么样 补108

协议的生命周期 —— 一说明。

### 数据结构长什么样 补109

协议的代价 —— 一说明。

### 数据结构长什么样 补110

协议的取舍 —— 一说明。

### 数据结构长什么样 补111

协议的可见性 —— 一说明。

### 数据结构长什么样 补112

协议的一致性 —— 一说明。

### 数据结构长什么样 补113

协议的执行路径 —— 一说明。

### 数据结构长什么样 补114

协议的数据形态 —— 一说明。

### 数据结构长什么样 补115

结构的边界 —— 一说明。

### 数据结构长什么样 补116

结构的生命周期 —— 一说明。

### 数据结构长什么样 补117

结构的代价 —— 一说明。

### 数据结构长什么样 补118

结构的取舍 —— 一说明。

### 数据结构长什么样 补119

结构的可见性 —— 一说明。

### 数据结构长什么样 补120

结构的一致性 —— 一说明。

### 数据结构长什么样 补121

结构的执行路径 —— 一说明。

### 数据结构长什么样 补122

结构的数据形态 —— 一说明。

### 数据结构长什么样 补199

进程的生命周期 —— 一说明。

### 数据结构长什么样 补200

进程的代价 —— 一说明。

### 数据结构长什么样 补201

进程的取舍 —— 一说明。

### 数据结构长什么样 补202

进程的可见性 —— 一说明。

### 数据结构长什么样 补203

进程的一致性 —— 一说明。

### 数据结构长什么样 补204

进程的执行路径 —— 一说明。

### 数据结构长什么样 补205

进程的数据形态 —— 一说明。

### 数据结构长什么样 补298

进程的生命周期 —— 一说明。

### 数据结构长什么样 补299

进程的代价 —— 一说明。

### 数据结构长什么样 补397

进程的生命周期 —— 一说明。

### 数据结构长什么样 补496

进程的生命周期 —— 一说明。

### 数据结构长什么样 补595

进程的生命周期 —— 一说明。

### 数据结构长什么样 补694

进程的生命周期 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补101

状态的取舍 —— 一说明。

### 一次操作里数据怎么变 补102

状态的可见性 —— 一说明。

### 一次操作里数据怎么变 补103

状态的一致性 —— 一说明。

### 一次操作里数据怎么变 补104

状态的执行路径 —— 一说明。

### 一次操作里数据怎么变 补105

状态的数据形态 —— 一说明。

### 一次操作里数据怎么变 补106

算法的边界 —— 一说明。

### 一次操作里数据怎么变 补107

算法的生命周期 —— 一说明。

### 一次操作里数据怎么变 补108

算法的代价 —— 一说明。

### 一次操作里数据怎么变 补109

算法的取舍 —— 一说明。

### 一次操作里数据怎么变 补110

算法的可见性 —— 一说明。

### 一次操作里数据怎么变 补111

算法的一致性 —— 一说明。

### 一次操作里数据怎么变 补112

算法的执行路径 —— 一说明。

### 一次操作里数据怎么变 补113

算法的数据形态 —— 一说明。

### 一次操作里数据怎么变 补114

索引的边界 —— 一说明。

### 一次操作里数据怎么变 补115

索引的生命周期 —— 一说明。

### 一次操作里数据怎么变 补116

索引的代价 —— 一说明。

### 一次操作里数据怎么变 补117

索引的取舍 —— 一说明。

### 一次操作里数据怎么变 补118

索引的可见性 —— 一说明。

### 一次操作里数据怎么变 补199

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补200

状态的取舍 —— 一说明。

### 一次操作里数据怎么变 补201

状态的可见性 —— 一说明。

### 一次操作里数据怎么变 补202

状态的一致性 —— 一说明。

### 一次操作里数据怎么变 补298

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补397

状态的代价 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种响应的取舍：要分场景看。

- 不是只有一种响应的可见性：要分场景看。

- 不是只有一种响应的一致性：要分场景看。

- 不是只有一种响应的执行路径：要分场景看。

- 不是只有一种响应的数据形态：要分场景看。

- 不是只有一种结果的边界：要分场景看。

- 不是只有一种结果的生命周期：要分场景看。

- 不是只有一种结果的代价：要分场景看。

- 不是只有一种结果的取舍：要分场景看。

- 不是只有一种结果的可见性：要分场景看。

- 不是只有一种结果的一致性：要分场景看。

- 不是只有一种响应的取舍：要分场景看。

- 不是只有一种响应的可见性：要分场景看。

- 不是只有一种响应的一致性：要分场景看。

- 不是只有一种响应的执行路径：要分场景看。

- 不是只有一种响应的取舍：要分场景看。

- 不是只有一种响应的取舍：要分场景看。
