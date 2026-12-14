---
project: marqo
feature: multi-field-merge-sort
title: 多字段结果合并与两级排序
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [_vector_text_search, sort_chunks, sort_docs, format_ordered_docs_simple, format_ordered_docs_preserving, _clean_doc]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl, truncate_dict_vectors]
  - path: src/marqo/neural_search/constants.py
    symbols: [MAX_VECTOR_SEARCH_RESULT_COUNT]
---

# 多字段结果合并与两级排序

## 先讲个场景

一次查询发出去之后，OpenSearch 的 `_msearch` 会按 body 里的查询体数量返回好几份响应——每个向量字段一份。假如一篇文档同时在 `title` 和 `description` 两个字段上命中，它就会出现在这两份响应里；每份响应里还各自带着命中的块，块的分数也各不相同。调用方最后看到的却只有一条干净的结果，一个 `_score`，一个高亮。中间发生了什么？

marqo 的做法是先把所有响应的命中摊平，按 `_id` 归到一个字典里：第一次见到这个 `_id` 就建一条记录，把它的父文档与块列表存进去；再见到就把新块追加进去。归并完成后，先剔掉那些没有块的文档，再做两级排序——块内按 `_score` 降序，文档间按各自最好块的分数降序。最后格式化时只取每篇文档的第一个块，把它的字段名与文本塞进 `_highlights`，把它的分数塞进 `_score`。于是"多字段命中"变成一条结果的过程，实际上是一次分组、两次排序、一次截取。这一页就把这段从响应到结果的代码逐行拆开。

## 一句话职责

把 `_msearch` 的多份响应按 `_id` 归并成 `gathered_docs`，剔除没有块的命中，块内按分数降序、文档间按首块分数降序，再按简化或保留格式输出成调用方看到的一条条结果。

## 机制是什么

### 这段代码在整条检索链的位置

`_vector_text_search` 前半段把查询向量化、为每个向量字段构造 nested knn 查询、拼成 JSONL 发 `_msearch`。从 `responses = [r['hits']['hits'] for r in response["responses"]]` 这一行开始，就进入了本页的主题：响应归并。它一直延伸到函数末尾的 `format_ordered_docs_simple` 或 `format_ordered_docs_preserving` 返回。换句话说，本页讲的是"集群已经把候选返回之后，客户端怎么把它整理成结果"，不涉及任何向量距离计算——真正的打分早在 OpenSearch 那边做完了。

`verbose` 在这里有第二处打印：`if verbose: print("search responses:")` 后跟一次 `pprint.pprint(responses)`，把抽出来的命中列表原样打出来。它只是观察口，不改变任何数据。

### 响应要先抽一层再归并

`response["responses"]` 是 `_msearch` 的顶层列表，每个元素是一份独立的搜索响应。代码用列表推导把它压成 `responses = [r['hits']['hits'] for r in response["responses"]]`——只要每份响应的命中数组。这一步之后，`responses` 是一个"列表的列表"：外层是查询体（字段），内层是该查询的命中文档。

每份命中里的 `_source` 是父文档，真正的近邻证据在 `doc["inner_hits"][NeuralField.chunks]["hits"]["hits"]`——即块命中列表。归并时用的是后者。这也解释了为什么 `_vector_text_search` 要在查询体里配 `inner_hits`：没有它，块信息就不会随响应回来，客户端也就无从按块排序。

### gathered_docs 的三字段结构

每个字典项形如：

```python
gathered_docs[doc["_id"]] = {
    "_id": doc["_id"],
    "doc": doc,
    "chunks": doc_chunks,
}
```

`_id` 是键，同时也是值里的一个字段；`doc` 存的是整条命中项（含 `_source`、`_score`、`inner_hits` 等）；`chunks` 是从 `inner_hits` 里抽出来的块命中列表。这个结构把"同一个文档在不同字段的多份命中"收拢成一条，块则是可增长的列表。注意 `doc` 存的是 OpenSearch 的原始命中项，不是清洗后的文档——清洗发生在最终格式化阶段。

### 两级排序的方向

第一级是块内排序：`sort_chunks` 对每篇文档的 `chunks` 按 `_score` 降序（`reverse=True`）。第二级是文档间排序：`sort_docs` 取 `list(docs.values())`，按 `x["chunks"][0]["_score"]` 降序——也就是每篇文档最好块的分数。两级都是降序，因此排序后每篇文档的 `chunks[0]` 就是它分数最高的块，`completely_sorted[0]` 就是所有文档里"最好块最好"的那篇。这个"首块分数即文档分数"的约定贯穿到格式化：`_score` 与 `_highlights` 都取自 `chunks[0]`。

### 剔除空块命中

归并后有一步过滤：`for doc_id in list(gathered_docs.keys()): if not gathered_docs[doc_id]["chunks"]: del gathered_docs[doc_id]`。它把块列表为空的文档整个删掉。这一步是"为什么有些命中最后消失了"的直接原因——外层 `hits` 里有这个文档，但它的 `inner_hits.__chunks.hits.hits` 是空列表，归并后成了空壳，被这一步清掉。用 `list(gathered_docs.keys())` 包一层是为了在遍历时安全地删除字典键。

### 两种输出格式

`format_ordered_docs_simple`（默认）对每篇文档调 `_clean_doc(d['doc']["_source"], doc_id=d['_id'])`，`_clean_doc` 删掉 `__doc_chunk_relation`、`__chunk_ids`、`__chunks` 三个内部字段并补回 `_id`。然后从 `chunks[0]["_source"]` 取 `NeuralField.field_name` 与 `NeuralField.field_content`，拼成单键字典塞进 `_highlights`，再把 `chunks[0]["_score"]` 塞进 `_score`。最后 `simple_results[:result_count]` 截断。

`format_ordered_docs_preserving` 是另一种形态：每条包成 `{"doc": 清洗后的文档, "highlights": [每个块一个 {字段名: 文本} 字典][:num_highlights]}`。它保留多个高亮块，且 `_id` 只在 `return_doc_ids` 为真时才补。函数末尾 `if simplified_format:` 决定走哪条——`search` 入口不传这个开关，默认 True，所以客户端永远拿到简化格式。

<figure class="wiki-viz" data-viz="marqo-merge-gathered-docs-graph" data-kind="graph-relate" data-title="同一个 _id 的父文档与它多个块 chunk 的聚合关系"></figure>

## 数据结构长什么样

### 归并前后的形状对照

`responses` 是列表的列表，形状大致是：

```python
[
    [  # 字段 title 的命中
        {"_id": "d1", "_source": {...}, "inner_hits": {"__chunks": {"hits": {"hits": [块1, 块2]}}}},
    ],
    [  # 字段 description 的命中
        {"_id": "d1", "_source": {...}, "inner_hits": {"__chunks": {"hits": {"hits": [块3]}}}},
        {"_id": "d2", "_source": {...}, "inner_hits": {"__chunks": {"hits": {"hits": [块4]}}}},
    ],
]
```

归并后 `gathered_docs` 变成以 `_id` 为键的字典：

```python
{
    "d1": {"_id": "d1", "doc": <最后一版命中项>, "chunks": [块1, 块2, 块3]},
    "d2": {"_id": "d2", "doc": <d2 的命中项>, "chunks": [块4]},
}
```

`d1` 在两个字段里都命中，块列表被 `extend` 成三块；`doc` 字段在第二次见到 `d1` 时被覆盖成 description 那份响应里的命中项。这个覆盖细节很重要：最终 `_clean_doc` 清洗的 `_source` 来自最后一份命中，而不是第一份。由于同一篇文档的 `_source` 在各份响应里内容相同（都是同一个父文档），覆盖通常无感；但严格说"doc 只留一份"留的是最后一份。

### 块命中项的内部形状

每个块命中项带 `_score` 与 `_source`。`_source` 里有关心的三个键：`NeuralField.field_name`（这个块来自哪个客户字段，如 `title`）、`NeuralField.field_content`（块文本）、以及被 `hide_vectors` 排除掉的 `*__vector*` 字段（默认不在响应里）。格式化时只用前两个拼高亮，用块自己的 `_score` 当文档分数。`NeuralField` 常量定义在 `enums.py`：`field_name = "__field_name"`、`field_content = "__field_content"`、`chunks = "__chunks"`。归并代码用 `NeuralField.chunks` 作为 `inner_hits` 的键，格式化代码用 `NeuralField.field_name`/`field_content` 作为高亮字典的键值来源。

### 排序键的指向

| 排序 | 对象 | 键 | 方向 |
|---|---|---|---|
| `sort_chunks` | 每篇文档的 `chunks` | 块的 `_score` | 降序 |
| `sort_docs` | `gathered_docs` 的值列表 | `x["chunks"][0]["_score"]` | 降序 |
| 格式化截断 | 排序后的文档列表 | `[:result_count]` | 取前 N |

两级排序的键都落在块分数上，没有用 `_source` 里的任何业务字段，也没有用父文档命中项的 `_score`。这是"检索粒度与展示粒度分离"的直接体现：块负责打分与排序，父文档负责展示。

### 输出字典的最终形状

简化格式的一条命中是 `_clean_doc` 的结果加两个键：`_highlights` 是 `{字段名: 块文本}`，`_score` 是块分数。因为 `_clean_doc` 在 `doc_id=d['_id']` 时会补 `_id`，且 `search` 入口固定 `return_doc_ids=True`（经 `Index.search`），客户端拿到的命中通常长这样：

```python
{
    "title": "...", "description": "...",  # 客户字段
    "_id": "d1",                            # _clean_doc 补回
    "_highlights": {"title": "wireless noise cancelling"},  # 首块
    "_score": 0.87,                         # 首块分数
}
```

保留格式则是 `{"doc": {...}, "highlights": [{...}, {...}]}` 的嵌套形态，但公开路径走不到。

### _clean_doc 删掉的三类内部字段

格式化阶段对每个 `d['doc']["_source"]` 调 `_clean_doc`，它用浅拷贝后删三个键：`NeuralField.doc_chunk_relation`（`__doc_chunk_relation`）。这个字段的语义在模块 docstring 里被列为内部用途，但本仓源码里除了 `_clean_doc` 删除它之外没有任何写入点——写入端 `add_documents` 实际只写 `__chunks`，所以这个删除是防御性的。`NeuralField.chunk_ids`（`__chunk_ids`）：同样是保留字段，写入端也没写，删除也是防御。`NeuralField.chunks`（`__chunks`）：这是真正会被删的字段——每个父文档的 `_source` 里都有它，装着块数组；清洗后调用方看不到块结构。删完之后若 `doc_id` 非空（入口固定 `return_doc_ids=True`），再补回 `_id`。这三个键的删除顺序写死在函数里，不检查存在性——用 `if ... in copied` 包着，所以缺键不会报错。

### 归并字典与最终列表的字段对照

从 `gathered_docs` 到 `completely_sorted`，承载数据的对象换了好几次形态，容易混淆：

| 阶段 | 对象 | 结构 |
|---|---|---|
| 响应抽取 | `responses` | `List[List[命中项]]`，外层字段、内层命中 |
| 归并 | `gathered_docs` | `dict[_id, {_id, doc, chunks}]` |
| 块排序 | `docs_chunks_sorted` | 同形状的新字典，chunks 已按分数降序 |
| 文档排序 | `completely_sorted` | `List[记录]`，按首块分数降序 |
| 输出 | `simple_results` | `List[清洗后文档 + _highlights + _score]` |

`sort_chunks` 用 `docs.copy()` 浅拷贝出一个新字典，但里面的记录对象仍与 `gathered_docs` 共享——给某条记录的 `chunks` 赋新列表，实际上也改到了原字典里的记录。因为 `gathered_docs` 在排序后不再使用，这个副作用没有可见后果，但它说明这段代码依赖"后续不用旧对象"这个隐含前提。`sort_docs` 则把字典值转成列表，排序键只认 `chunks[0]["_score"]`，与 `_id`、客户字段、命中次数都无关。

<figure class="wiki-viz" data-viz="marqo-merge-gather-step" data-kind="step-machine" data-title="gathered_docs 按 _id 合并 chunks 的推进"></figure>

## 怎么实现的

### 抽取命中列表

`responses = [r['hits']['hits'] for r in response["responses"]]` 一行搞定。它假设每份响应的结构都是 `hits.hits`，不做防御式检查——若某份响应缺少这个键，会直接 `KeyError`。`response["responses"]` 的顺序与 body 里查询体的顺序一致，但归并逻辑不依赖这个顺序，只按 `_id` 归组。

### 归并循环的两条分支

外层遍历 `responses`，内层遍历每份响应的命中。对每个 `doc`，先从 `doc["inner_hits"][NeuralField.chunks]["hits"]["hits"]` 取块列表 `doc_chunks`。然后判 `if doc["_id"] in gathered_docs`：

- 在：执行两行赋值——`gathered_docs[doc["_id"]]["doc"] = doc` 覆盖父文档命中项，`gathered_docs[doc["_id"]]["chunks"].extend(doc_chunks)` 把新块追加进列表。
- 不在：新建一条三字段记录，`chunks` 指向 `doc_chunks`（注意是直接引用，不是拷贝）。

`extend` 不查重。如果同一个块被两个字段的查询都返回（块的 `_source` 里同时有 `__vector_title` 和 `__vector_description`，理论上可能同时命中两次），它会在 `chunks` 里出现两遍——源码没有去重逻辑。

### 过滤空块

`for doc_id in list(gathered_docs.keys()): if not gathered_docs[doc_id]["chunks"]: del gathered_docs[doc_id]`。用 `list(...)` 复制键列表，避免遍历中改字典触发 `RuntimeError`。这一步发生在排序之前，因此后面的 `sort_docs` 访问 `chunks[0]` 是安全的——空块文档已经被清掉。若跳过这一步，`chunks[0]` 会抛 `IndexError`。

### sort_chunks：块内降序

```python
def sort_chunks(docs: dict) -> dict:
    to_be_sorted = docs.copy()
    for doc_id in list(to_be_sorted.keys()):
        to_be_sorted[doc_id]["chunks"] = sorted(
            to_be_sorted[doc_id]["chunks"], key=lambda x: x["_score"], reverse=True)
    return to_be_sorted
```

`to_be_sorted = docs.copy()` 是浅拷贝：字典本身是新的，但里面的值（每条文档记录）仍是同一批对象。给 `to_be_sorted[doc_id]["chunks"]` 赋新列表，实际上也改到了原对象——不过 `gathered_docs` 在这之后不再被使用，所以这个副作用不影响结果。排序键 `x["_score"]` 取块命中项自带的分数，`reverse=True` 让最高分块排到 `chunks[0]`。注意它返回的是新字典，调用方用 `docs_chunks_sorted = sort_chunks(gathered_docs)` 接住。

### sort_docs：文档间按首块降序

```python
def sort_docs(docs: dict) -> List[dict]:
    as_list = list(docs.values())
    return sorted(as_list, key=lambda x: x["chunks"][0]["_score"], reverse=True)
```

它把字典值转成列表，按每篇文档 `chunks[0]` 的 `_score` 降序排。因为上一步已经把每篇文档的块排好，`chunks[0]` 就是最好块，所以文档顺序由"各自最好块"决定。返回值是列表而非字典——`completely_sorted` 是 `List[dict]`，后续格式化都按列表遍历。

### verbose 的第二处打印

排序之后、`if verbose:` 里按 `verbose == 1` 与 `verbose == 2` 分两种打印：前者用 `utils.truncate_dict_vectors(completely_sorted)` 把向量字段截断到前 5 维再 `pprint.pprint`，后者完整 `pprint.pprint(completely_sorted, ...)`。这是把"最终排序结果"暴露给观察者的窗口，不改数据。`utils.truncate_dict_vectors` 递归遍历字典与列表，遇到键名含 `vector` 且值是序列的就截成前 `new_length`（默认 5）个元素。

### 简化格式化的每一步

`format_ordered_docs_simple(ordered_docs_w_chunks)` 对每篇文档：

1. `cleaned = _clean_doc(d['doc']["_source"], doc_id=d['_id'])`——清洗父文档，删内部字段、补 `_id`。
2. `cleaned["_highlights"] = {d["chunks"][0]["_source"][NeuralField.field_name]: d["chunks"][0]["_source"][NeuralField.field_content]}`——从最好块取字段名与文本，拼单键字典。
3. `cleaned["_score"] = d["chunks"][0]["_score"]`——取最好块分数。
4. 收集到 `simple_results` 后 `return {"hits": simple_results[:result_count]}`。

`_highlights` 与 `_score` 都指向 `chunks[0]`，所以两处永远不会不一致——这是"高亮和分数必须对应同一块"的实现保证。

### 保留格式化与它的不可达性

`format_ordered_docs_preserving(ordered_docs_w_chunks, num_highlights)` 给每条包成 `dict([('doc', _clean_doc(...doc_id=doc['_id'] if return_doc_ids else None)), ('highlights', [ {块字段名: 块文本} for 块 in doc['chunks'] ][:num_highlights])])`。它保留多个高亮块，且 `_id` 是否补回受 `return_doc_ids` 控制。函数末尾 `if simplified_format: return format_ordered_docs_simple(...) else: return format_ordered_docs_preserving(..., num_highlights=number_of_highlights)`。`search` 入口用默认的 `simplified_format=True`，不传这个开关，因此保留格式虽然写好了，公开调用路径永远走不到——这是读源码时容易误解的一点：看到两种格式就以为用户能选，其实客户端没有这个选项。

### 与入口高亮开关的配合

`search` 拿到 `{"hits": [...]}` 后加 `processingTimeMs`/`query`/`limit`，`highlights=False` 时对每条 hit `del hit["_highlights"]`。简化格式的每条 hit 都有这个键，删除安全。也就是说，模块内部精心拼出的 `_highlights` 字典，在用户关高亮时会被入口原样删掉——归并和排序照做，只是传输给调用方之前裁掉一个字段。

<figure class="wiki-viz" data-viz="marqo-merge-sorted-collection" data-kind="collection-state" data-title="排序后每个文档的 chunks 列表与首块分数"></figure>

## 一次操作里数据怎么变

假设 `_msearch` 返回两份响应。字段 `title` 的响应里有文档 `d1`（块 b1 分数 0.9、块 b2 分数 0.6），字段 `description` 的响应里有 `d1`（块 b3 分数 0.75）和 `d2`（块 b4 分数 0.5）。

第一步抽取：`responses = [[d1-title], [d1-desc, d2-desc]]`。`gathered_docs` 初始为空。

第二步归并。处理 `title` 响应时，`d1` 不在字典里，建档：`{"_id": "d1", "doc": <title命中>, "chunks": [b1(0.9), b2(0.6)]}`。处理 `description` 响应时，先见到 `d1` 已在字典里——覆盖 `doc` 为 description 那份命中项，`chunks` 追加 b3，变成 `[b1(0.9), b2(0.6), b3(0.75)]`；再见到 `d2` 不在字典里，建档 `chunks=[b4(0.5)]`。

第三步过滤：两篇文档的 `chunks` 都非空，都保留。假如 `d2` 的 `inner_hits` 是空列表，它会在这一步被删掉——这就是"有些命中最后消失了"。

第四步块内排序：`d1` 的块按分数降序变成 `[b1(0.9), b3(0.75), b2(0.6)]`；`d2` 保持 `[b4(0.5)]`。此刻每篇文档的 `chunks[0]` 是它分数最高的块。

第五步文档间排序：`d1` 的首块 0.9，`d2` 的首块 0.5，降序后 `completely_sorted = [d1, d2]`。假如 `d2` 有一个块分数 0.95，而 `d1` 最好块只有 0.9，`d2` 会排到前面——文档顺序只看各自最好块，与命中数量无关。

第六步格式化：简化格式对 `d1` 调 `_clean_doc` 得到干净字段加 `_id`，`_highlights = {"title": "<b1文本>"}`（b1 是首块，来自 title 字段），`_score = 0.9`；对 `d2` 同理得到 `_highlights = {"description": "<b4文本>"}`、`_score = 0.5`。最后 `[:result_count]` 截断。

最后看"doc 被覆盖"的后果。因为 `d1` 在 description 响应里再次出现时 `doc` 被换成那份命中项，最终 `_clean_doc` 清洗的是 description 响应里的 `_source`。同一篇父文档在两份响应里 `_source` 通常一致，所以调用方看不出差别；但若集群因某种原因让两份响应里的 `_source` 不同，保留的是最后一份——这是"doc 只留一份"这句描述的精确含义，值得记住。

再看两个常见的边界组合。若用户传 `limit=1`，前五步完全一样，只有第六步的截断把排序靠后的 `d2` 砍掉——截断发生在排序之后，不改变留下的文档之间的相对顺序。若 `highlights=False`，入口在拿到结果后删掉每条的 `_highlights`，`d1` 只剩字段、`_id` 与 `_score`，但 b1 的文本早在集群侧被取回来了，删的只是返回体里的一个字典——归并、排序、格式化一步没少做。这两个例子说明：`result_count` 与 `highlights` 都作用在检索完成之后的收尾阶段，不是检索过程里的参数。

<figure class="wiki-viz" data-viz="marqo-merge-response-trace" data-kind="trace-path" data-title="一次查询结果从多份 responses 到有序文档的轨迹"></figure>

## 关键取舍

**按 _id 归并而非按块。** 好处是调用方看到的是写入时的文档粒度，块结构被藏在内部；代价是同一个块若被多字段命中会重复出现在 `chunks` 里，`extend` 不去重，虽然排序与取首块不受影响，但块列表可能含重复项。

**文档分数等于最好块分数。** `score_mode=max` 让集群在 nested 查询里取最大块分，客户端再用 `chunks[0]["_score"]` 复核同一个口径。好处是"这篇文档有多相关"有一个直观定义；代价是一篇文档在九个字段里都只是勉强命中，只要其中一块特别相关，它就能排到前面——命中广度完全不参与排序。

**过滤空块在排序之前。** 好处是 `sort_docs` 访问 `chunks[0]` 永远安全；代价是外层有命中但内层无块的文档被静默丢弃，调用方不知道自己"少了几条"。

**简化格式只保留一个高亮。** 好处是返回形状稳定、`_highlights` 与 `_score` 永远对应同一块；代价是多字段命中的证据被压缩——除了首块，其它命中字段与块都看不到。保留格式虽然实现了，却不在公开路径上。

**浅拷贝的副作用被"后续不用"兜住。** `sort_chunks` 用 `docs.copy()` 却对每个值对象的 `chunks` 重新赋值，等于改了原对象。因为 `gathered_docs` 之后不再使用，这个不严谨的写法没有造成可见错误——但它是脆弱的，若将来有人重用 `gathered_docs`，就会读到被改过的块顺序。

## 边界与常见误解

1. **"doc 只留一份"留的是最后一份**。重复 `_id` 时 `gathered_docs[id]["doc"] = doc` 覆盖成后出现的那份响应里的命中项，不是第一份。

2. **chunks 不去重**。`extend` 直接追加；同一块若被两个字段都返回，会在列表里出现两遍。排序与取首块不受影响，但块数会偏多。

3. **过滤空块导致命中"消失"**。`if not gathered_docs[id]["chunks"]: del ...` 把外层有命中但 `inner_hits` 为空的文档整条删掉，这是"有些命中最后不见了"的直接原因。

4. **文档排序只看最好块**。`sort_docs` 用 `chunks[0]["_score"]`，与命中字段数、块的平均分数无关。一篇只命中一次的文档可能排在命中五次的文档前面。

5. **_score 与 _highlights 同源**。两者都取自 `chunks[0]`，所以高亮文本与分数永远对应同一个块——这是简化格式的实现保证，不是巧合。

6. **保留格式走不到**。`format_ordered_docs_preserving` 支持多高亮，但 `simplified_format=True` 是默认且入口不传，客户端永远只能拿一条高亮。

7. **_clean_doc 删的是父文档的块字段**。`__doc_chunk_relation`、`__chunk_ids`、`__chunks` 三个内部键被删，`_id` 在 `doc_id` 非空时补回。调用方看不到块结构，但高亮信息已经从块里提取出来了。

8. **verbose 不改结果**。两处打印（响应与排序结果）只做观察，`verbose=1` 时还会用 `truncate_dict_vectors` 把向量截断到前 5 维展示，但真实数据不受影响。

9. **截断发生在排序之后**。`[:result_count]` 是最后一步，不参与排序；`limit` 变小只会砍掉排序靠后的文档，不会改变前面文档的相对顺序。

10. **入口的高亮开关只删键**。`highlights=False` 时 `del hit["_highlights"]` 发生在归并排序全部完成之后，集群侧该取的块文本一个没少取，省的是传给调用方的字典体积。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：`_vector_text_search`（响应抽取、归并、过滤、两级排序、两种格式化）、`_clean_doc`（父文档清洗）。
- `src/marqo/neural_search/enums.py`：`NeuralField`（`chunks`、`field_name`、`field_content`）。
- `src/marqo/neural_search/models/index_info.py`：`IndexInfo`、`get_vector_properties`（向量字段来源）。
- `src/marqo/neural_search/utils.py`：`dicts_to_jsonl`（请求侧 JSONL）、`truncate_dict_vectors`（verbose 截断）。
- `src/marqo/neural_search/constants.py`：`MAX_VECTOR_SEARCH_RESULT_COUNT`（条数上限，与排序无关但在同一函数里校验）。

## 参考

- [OpenSearch multi-search 响应结构](https://opensearch.org/docs/latest/search-plugins/multi-search/)
- [OpenSearch inner_hits 文档](https://opensearch.org/docs/latest/query-dsl/joining/nested/)

## 与主核 / AI 的关系

这段归并排序把"检索粒度与展示粒度分离"落到了代码里：OpenSearch 在块一级打分，客户端按 `_id` 把块收拢回父文档，再用最好块分数代表整篇。主核里"父行 + 派生块 + 检索后归并"是同构的，但主核在事务内保证派生项与父行一致，marqo 的归并靠的是几行 Python 字典操作——`extend` 不去重、浅拷贝改原对象、空块静默删除，都是这种轻量化实现的直接代价。这提醒我们：当系统把"物理命中"折叠成"逻辑结果"时，折叠规则必须写清楚——哪些命中会被合并、分数怎么取、丢了什么证据。

对 AI 工程而言，最值得记住的是"结果只保留一条高亮"这个取舍。agent 拿到一条搜索结果时，往往需要知道"为什么命中"才能决定下一步——是引用它、还是换关键词重搜。marqo 的简化格式只给一个块的文本与分数，多字段命中的其它证据被压掉；调用方无法判断这篇文档还在别的字段上也命中了。工具设计若面向 agent，最好让命中证据可展开（哪怕只是把 `chunks` 列表长度暴露出来），否则模型只能看到一个分数，无法区分"一个字段强命中"与"多个字段弱命中"——这两者对后续决策的意义完全不同。
