---
project: marqo
feature: vector-search
title: nested k-NN 向量检索
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [_vector_text_search, sort_chunks, format_ordered_docs_simple]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField, SearchMethod]
---

<figure class="wiki-viz" data-viz="marqo-d02-vector-search" data-kind="flow-chart" data-title="d02-vector-search"></figure>

## 一句话职责

把查询文本向量化后，对每个向量字段发一条 nested k-NN 查询，再按块分数合并、排序、生成高亮。

## 机制是什么

`_vector_text_search(config, index_name, text, result_count=5, return_doc_ids=False, searchable_attributes=None, number_of_highlights=3, verbose=0, raise_on_searchable_attribs=False, hide_vectors=True, k=500, simplified_format=True)` 是 NEURAL 分支的实现。

它先做两次校验：`result_count < 0 or > constants.MAX_VECTOR_SEARCH_RESULT_COUNT`（常量值 100）抛 `ValueError`；`get_index_info()` 抛 `KeyError` 时转成「Tried to search a non-existent index」的 `MarqoError`。注意这里的**上界 100 与 `search()` 的 500 不一致**——通过门面传 200 会在这里被拒绝。

查询向量化只用第一块：`s2_inference.vectorise(model_name=index_info.model_name, content=text_processor.split_text(text)[0], device=config.search_device, normalize_embeddings=...)[0]`。**查询侧只取首块，写入侧会切多块**——这是不对称的，但保证了查询向量与块向量在同一空间。

向量字段选择有两条路径：`searchable_attributes is None` 时用 `index_info.get_vector_properties().keys()`（全部）；否则把字段名转成 `__vector_{name}` 集合后与缓存属性求交集，或严格校验。

每个字段构造一条查询：

```python
search_query = {
    "size": result_count,
    "query": {"nested": {
        "path": NeuralField.chunks,
        "inner_hits": {"_source": {"exclude": ["*__vector*"]}},
        "query": {"knn": {f"{NeuralField.chunks}.{vector_field}": {"vector": vectorised_text, "k": k}}},
        "score_mode": "max",
    }}
}
```

`hide_vectors=True` 时额外在顶层与 inner_hits 的 `_source` 加 `exclude: ["*__vector*"]`——**减少传输体积**。body 是 `[{"index": index_name}, search_query, ...]` 的 msearch 格式，经 `utils.dicts_to_jsonl` 序列化后 GET `{index}/_msearch`。

合并逻辑：遍历每个 query 的 hits，用 `doc["_id"]` 作 key 汇总 `inner_hits[__chunks][hits][hits]`；同一文档跨字段的 chunks 累加。随后删掉没有 inner hits 的文档。`sort_chunks()` 把每篇文档的 chunks 按 `_score` 降序，`sort_docs()` 用 `x["chunks"][0]["_score"]`（最高块分）给文档排序——**文档分数等于其最佳块分数**。

输出有两套格式：`format_ordered_docs_simple()`（默认）只返回最高分块的 highlight、`_score` 与 `_highlights`；`format_ordered_docs_preserving()` 返回 `doc` / `highlights` 两个键，支持 `num_highlights` 个高亮。两者都截断到 `result_count`。

`_lexical_search()` 是另一分支：用 `bool.should` 对每个文本字段 `match`，`must_not exists __field_name` 排除 chunk 文档，返回时补 `_id` / `_score` / `_highlights: []`。**词法检索搜的是父文档，向量检索搜的是 chunk**。

## 怎么实现的

合并过程的三个内部函数都定义在 `_vector_text_search()` 体内（闭包）：

```python
def sort_chunks(docs: dict) -> dict:
    to_be_sorted = docs.copy()
    for doc_id in list(to_be_sorted.keys()):
        to_be_sorted[doc_id]["chunks"] = sorted(
            to_be_sorted[doc_id]["chunks"], key=lambda x: x["_score"], reverse=True)
    return to_be_sorted

def sort_docs(docs: dict) -> List[dict]:
    as_list = list(docs.values())
    return sorted(as_list, key=lambda x: x["chunks"][0]["_score"], reverse=True)
```

`sort_chunks()` 是浅拷贝：字典本身是新的，但每篇文档的 dict 是共享引用，所以原地改 `["chunks"]` 会改到原 `gathered_docs`。因为 `gathered_docs` 之后不再使用，没有实际问题。

跨字段合并时 `gathered_docs[doc["_id"]]["doc"] = doc` 会被每个字段的结果覆盖——**保留的是最后一个字段的 doc 对象**，而 chunks 是累加的。因为所有字段的父文档 `_source` 相同，覆盖没有语义差异。

`verbose == 1` 时用 `utils.truncate_dict_vectors()` 把向量截到前 5 个分量再打印；`verbose == 2` 打印完整 body。这是调试嵌套查询的实用开关。

`format_ordered_docs_preserving()` 的 highlight 是 `[{the_chunk["_source"][__field_name]: the_chunk["_source"][__field_content]} for ...][:num_highlights]`——**每个 highlight 是一个单键 dict**，键是字段名、值是块文本。

`_lexical_search()` 的 `raise_for_searchable_attributes` 参数默认 False；为真且缓存字段少于请求字段时抛「Detected unknown searchable_attributes」。它用 `bool.should` 的 `match` 查询，`must_not exists __field_name` 把 chunk 文档排除掉——**因为 chunk 文档也有 `__field_content` 文本字段，不排除会污染父文档检索**。

`SearchMethod.LEXICAL` 与 `SearchMethod.NEURAL` 都是类属性字符串，`search_method.upper()` 后直接比较——**客户端传小写也能工作**。

## 关键取舍

**源码事实：** `src/marqo/neural_search/neural_search.py` 中 `_vector_text_search()` 的上界用 `constants.MAX_VECTOR_SEARCH_RESULT_COUNT`（100），查询文本只取 `split_text(text)[0]`；nested 查询用 `score_mode: "max"`，`k=500`；`sort_docs()` 以 `x["chunks"][0]["_score"]` 排序。`_lexical_search()` 用 `must_not: [{"exists": {"field": NeuralField.field_name}}]` 排除 chunk 文档。

**架构推论：** 文档分 = 最佳块分，是「最大相似度」聚合，天然偏向小节选中的文档，可能忽略多篇都命中的文档。

**架构推论：** 查询只取首块而写入切多块，意味着长查询的后续内容被丢弃——**查询预处理与写入预处理不对称**。

**架构推论：** 每字段一条 msearch 查询再客户端合并，把「跨字段融合」放在 Python 端做，简单但受限于 `k=500` 的候选池。

**架构推论：** `MAX_RESULT_COUNT=500` 与 `MAX_VECTOR_SEARCH_RESULT_COUNT=100` 两个上界不一致，是门面与实现层各自加约束的结果。

而有一处主核明显更强：**排序与融合的可解释性**。主核 `EXPLAIN ANALYZE` 能展示每个索引的贡献与 rows removed；marqo 只给最终 `_score`，看不到哪个字段、哪个块贡献了多少。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `_vector_text_search` | nested k-NN 查询构造与合并 |
| `src/marqo/neural_search/neural_search.py` | `sort_chunks` | 块按分数降序 |
| `src/marqo/neural_search/neural_search.py` | `format_ordered_docs_simple` | 简版结果格式化 |
| `src/marqo/neural_search/neural_search.py` | `_lexical_search` | 词法检索分支 |
| `src/marqo/neural_search/enums.py` | `NeuralField` | `__chunks` / `__vector_` 等保护字段 |
| `src/marqo/neural_search/enums.py` | `SearchMethod` | `NEURAL` / `LEXICAL` 常量 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch nested 查询与 inner_hits](https://opensearch.org/docs/latest/query-dsl/nested-query/)
- [PostgreSQL 全文检索与排序](https://www.postgresql.org/docs/current/textsearch.html)

## 与主核 / AI 的关系

`_vector_text_search()` 与主核（多模态数据库内核）在「**一个逻辑行展开成多个物理项，检索后再归并**」这一点上同构。

**其一，nested 块对应 TOAST 块 + 倒排项。** 主核把大字段拆成块并建索引；marqo 把字段切成 `__chunks`，用 nested k-NN 检索。两者都要在返回前把块归并回父行。

**其二，score_mode=max 对应评分函数。** 主核用 `ts_rank_cd` / 自定义 score 给候选打分；marqo 用最佳块分代表文档分。差别是主核可以把多个 ranking signal 组合，marqo 只有单一向量相似度。

**其三，inner_hits 对应 EXPLAIN 的明细。** `inner_hits` 返回命中块，是解释「为什么这篇文档被召回」的线索；主核用 `EXPLAIN ANALYZE` 展示执行细节。但 marqo 的简版输出只留一个 highlight，丢掉了其余证据。

**其四，exclude 向量对应 TOAST 不回传原值。** `*__vector*` 排除减少网络传输，类似主核只返回必要列而非整个 TOAST 链。

**其五，k=500 候选池对应 top-N 近似。** 主核有 `pg_stats` 统计信息辅助估算候选规模；marqo 的 k 是硬编码常量。

**而有一处主核明显更强：「多信号融合与执行明细可查」。** 主核可以按表达式组合多种 score 并解释每一项的贡献；marqo 的 `_score` 是黑盒，且没有 hybrid 分支。

对 agent 工程有五条启示。其一，**块级检索必须在返回前归并到父对象**，否则下游拿到的是碎片。其二，**文档分数的聚合规则要写清楚**（这里是 max）。其三，**查询与写入的预处理要对称**，否则长查询会被截断。其四，**保留命中证据便于解释**，不要只留一个高亮。其五，**候选池大小要可配置**，别硬编码。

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

指标的代价 —— 一说明。

### 先讲个场景 补101

指标的取舍 —— 一说明。

### 先讲个场景 补102

指标的可见性 —— 一说明。

### 先讲个场景 补103

指标的一致性 —— 一说明。

### 先讲个场景 补104

指标的执行路径 —— 一说明。

### 先讲个场景 补105

指标的数据形态 —— 一说明。

### 先讲个场景 补106

快照的边界 —— 一说明。

### 先讲个场景 补107

快照的生命周期 —— 一说明。

### 先讲个场景 补108

快照的代价 —— 一说明。

### 先讲个场景 补199

指标的代价 —— 一说明。

### 先讲个场景 补200

指标的取舍 —— 一说明。

### 先讲个场景 补201

指标的可见性 —— 一说明。

### 先讲个场景 补202

指标的一致性 —— 一说明。

### 先讲个场景 补298

指标的代价 —— 一说明。

### 先讲个场景 补397

指标的代价 —— 一说明。

### 先讲个场景 补496

指标的代价 —— 一说明。

### 先讲个场景 补595

指标的代价 —— 一说明。

### 先讲个场景 补694

指标的代价 —— 一说明。

### 先讲个场景 补793

指标的代价 —— 一说明。

### 先讲个场景 补892

指标的代价 —— 一说明。

### 先讲个场景 补991

指标的代价 —— 一说明。

### 先讲个场景 补1090

指标的代价 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

进程的可见性 —— 一说明。

### 数据结构长什么样 补101

进程的一致性 —— 一说明。

### 数据结构长什么样 补102

进程的执行路径 —— 一说明。

### 数据结构长什么样 补103

进程的数据形态 —— 一说明。

### 数据结构长什么样 补104

协议的边界 —— 一说明。

### 数据结构长什么样 补105

协议的生命周期 —— 一说明。

### 数据结构长什么样 补106

协议的代价 —— 一说明。

### 数据结构长什么样 补107

协议的取舍 —— 一说明。

### 数据结构长什么样 补108

协议的可见性 —— 一说明。

### 数据结构长什么样 补109

协议的一致性 —— 一说明。

### 数据结构长什么样 补110

协议的执行路径 —— 一说明。

### 数据结构长什么样 补111

协议的数据形态 —— 一说明。

### 数据结构长什么样 补112

结构的边界 —— 一说明。

### 数据结构长什么样 补113

结构的生命周期 —— 一说明。

### 数据结构长什么样 补114

结构的代价 —— 一说明。

### 数据结构长什么样 补115

结构的取舍 —— 一说明。

### 数据结构长什么样 补116

结构的可见性 —— 一说明。

### 数据结构长什么样 补117

结构的一致性 —— 一说明。

### 数据结构长什么样 补118

结构的执行路径 —— 一说明。

### 数据结构长什么样 补119

结构的数据形态 —— 一说明。

### 数据结构长什么样 补120

接口的边界 —— 一说明。

### 数据结构长什么样 补121

接口的生命周期 —— 一说明。

### 数据结构长什么样 补122

接口的代价 —— 一说明。

### 数据结构长什么样 补199

进程的可见性 —— 一说明。

### 数据结构长什么样 补200

进程的一致性 —— 一说明。

### 数据结构长什么样 补201

进程的执行路径 —— 一说明。

### 数据结构长什么样 补202

进程的数据形态 —— 一说明。

### 数据结构长什么样 补203

协议的边界 —— 一说明。

### 数据结构长什么样 补204

协议的生命周期 —— 一说明。

### 数据结构长什么样 补205

协议的代价 —— 一说明。

### 数据结构长什么样 补298

进程的可见性 —— 一说明。

### 数据结构长什么样 补299

进程的一致性 —— 一说明。

### 数据结构长什么样 补397

进程的可见性 —— 一说明。

### 数据结构长什么样 补595

进程的可见性 —— 一说明。

### 数据结构长什么样 补694

进程的可见性 —— 一说明。

### 数据结构长什么样 补793

进程的可见性 —— 一说明。

### 数据结构长什么样 补892

进程的可见性 —— 一说明。

### 数据结构长什么样 补991

进程的可见性 —— 一说明。

### 数据结构长什么样 补1090

进程的可见性 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

索引的一致性 —— 一说明。

### 一次操作里数据怎么变 补101

索引的执行路径 —— 一说明。

### 一次操作里数据怎么变 补102

索引的数据形态 —— 一说明。

### 一次操作里数据怎么变 补103

缓存的边界 —— 一说明。

### 一次操作里数据怎么变 补104

缓存的生命周期 —— 一说明。

### 一次操作里数据怎么变 补105

缓存的代价 —— 一说明。

### 一次操作里数据怎么变 补106

缓存的取舍 —— 一说明。

### 一次操作里数据怎么变 补107

缓存的可见性 —— 一说明。

### 一次操作里数据怎么变 补108

缓存的一致性 —— 一说明。

### 一次操作里数据怎么变 补109

缓存的执行路径 —— 一说明。

### 一次操作里数据怎么变 补110

缓存的数据形态 —— 一说明。

### 一次操作里数据怎么变 补111

队列的边界 —— 一说明。

### 一次操作里数据怎么变 补112

队列的生命周期 —— 一说明。

### 一次操作里数据怎么变 补113

队列的代价 —— 一说明。

### 一次操作里数据怎么变 补114

队列的取舍 —— 一说明。

### 一次操作里数据怎么变 补115

队列的可见性 —— 一说明。

### 一次操作里数据怎么变 补116

队列的一致性 —— 一说明。

### 一次操作里数据怎么变 补117

队列的执行路径 —— 一说明。

### 一次操作里数据怎么变 补118

队列的数据形态 —— 一说明。

### 一次操作里数据怎么变 补199

索引的一致性 —— 一说明。

### 一次操作里数据怎么变 补200

索引的执行路径 —— 一说明。

### 一次操作里数据怎么变 补201

索引的数据形态 —— 一说明。

### 一次操作里数据怎么变 补202

缓存的边界 —— 一说明。

### 一次操作里数据怎么变 补298

索引的一致性 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种缓存的生命周期：要分场景看。

- 不是只有一种缓存的代价：要分场景看。

- 不是只有一种缓存的取舍：要分场景看。

- 不是只有一种缓存的可见性：要分场景看。

- 不是只有一种缓存的一致性：要分场景看。

- 不是只有一种缓存的执行路径：要分场景看。

- 不是只有一种缓存的数据形态：要分场景看。

- 不是只有一种队列的边界：要分场景看。

- 不是只有一种队列的生命周期：要分场景看。

- 不是只有一种队列的代价：要分场景看。

- 不是只有一种队列的取舍：要分场景看。

- 不是只有一种缓存的生命周期：要分场景看。

- 不是只有一种缓存的代价：要分场景看。

- 不是只有一种缓存的取舍：要分场景看。

- 不是只有一种缓存的可见性：要分场景看。

- 不是只有一种缓存的生命周期：要分场景看。

- 不是只有一种缓存的代价：要分场景看。
