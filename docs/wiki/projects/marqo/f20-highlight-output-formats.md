---
project: marqo
feature: highlight-output-formats
title: 高亮输出：simple 与 preserving 两种格式
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [_vector_text_search, format_ordered_docs_simple, format_ordered_docs_preserving, _clean_doc]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl, truncate_dict_vectors]
  - path: src/marqo/index.py
    symbols: [Index, search]
---

# 高亮输出：simple 与 preserving 两种格式

## 先讲个场景

你调用 `client.index("demo").search("noise cancelling")`，拿回来的每条结果是这样一个扁平字典：客户字段、`_id`、`_highlights`（一个 `{字段名: 文本}` 的单键字典）、`_score`。你翻源码时却发现同一个 `_vector_text_search` 里还藏着一个 `format_ordered_docs_preserving`，它会给出 `{"doc": {...}, "highlights": [ {...}, {...} ]}` 的嵌套结构——不止一个高亮。你自然想问：既然写了两种格式，用户能不能选？答案是不能：`search` 入口不传 `simplified_format` 开关，默认值 `True` 把输出永远钉死在简化格式上。更微妙的是，你在结果里看到的 `_highlights` 与 `_score` 并非来自同一份数据——它俩都取自排序后每个文档的首块 `chunks[0]`，所以永远一致，但也永远只暴露一个块的证据。

这一页就把"从 OpenSearch 返回的块命中，到调用方看到的扁平命中"这段格式化链路拆开：两种格式各自拼出什么字段、为什么 `_highlights` 只有一条、`_clean_doc` 删了哪些内部字段、`_score` 为什么和 `_highlights` 同源，以及那个保留格式为什么写好了却走不到。理解这些，才能解释"我明明搜了三个字段，结果只给我一个高亮"这类最常见的困惑。

## 一句话职责

把排序后的文档列表按两种格式之一渲染：`format_ordered_docs_simple` 给每个父文档拼出单键 `_highlights` 与取自首块的 `_score`，`format_ordered_docs_preserving` 则保留原文档与多个高亮块；`_clean_doc` 负责在两种格式里清掉 `__chunks` 等内部字段，默认路径只走前者。

## 机制是什么

### 两种格式在整条链的位置

`_vector_text_search` 的前半段把查询向量化、为每个向量字段构造 nested knn 查询、发 `_msearch`，中段把多份响应按 `_id` 归并、过滤空块、块内降序、文档间按首块分数降序。到了函数末尾，格式化才登场：源码里 `if simplified_format: return format_ordered_docs_simple(...) else: return format_ordered_docs_preserving(...)`。这是整个检索链最后一步，也是结果从"内部记录"变成"调用方命中"的转折点。换句话说，这一页讲的是数据怎么被"包装"，不涉及任何打分——分数早在 OpenSearch 侧算完并挂在块命中项上了。

### simple 格式：一条高亮加一个分数

`format_ordered_docs_simple(ordered_docs_w_chunks)` 对每篇文档做三件事。第一件，`cleaned = _clean_doc(d['doc']["_source"], doc_id=d['_id'])`——清洗父文档并把 `_id` 补回去。第二件，`cleaned["_highlights"] = {d["chunks"][0]["_source"][NeuralField.field_name]: d["chunks"][0]["_source"][NeuralField.field_content]}`——从最好块的 `_source` 里取 `NeuralField.field_name`（值是 `__field_name`）作为字典键、取 `NeuralField.field_content`（值是 `__field_content`）作为字典值，拼成一个只有一个键的字典。第三件，`cleaned["_score"] = d["chunks"][0]["_score"]`——把最好块的分数放在顶层。最后收集成 `simple_results`，`return {"hits": simple_results[:result_count]}` 截断到条数上限。

注意 `_highlights` 是一个字典，不是列表。字典只有一个键，意味着它表达的是"这篇文档最相关的那一个块属于哪个字段、文本是什么"，而不是"这篇文档在哪些字段命中"。这是简化格式的核心语义：把多字段命中压缩成一条证据。

### preserving 格式：原文档加高亮列表

`format_ordered_docs_preserving(ordered_docs_w_chunks, num_highlights)` 给每条包成一个两键字典：`('doc', _clean_doc(doc['doc']["_source"], doc_id=doc['_id'] if return_doc_ids else None))` 与 `('highlights', [{块字段名: 块文本} for 块 in doc['chunks']][:num_highlights])`。它保留多个高亮块——每个块一个 `{字段名: 文本}` 字典，按排序后的块顺序排列，再截到 `num_highlights` 个。`_id` 是否补回受 `return_doc_ids` 控制：为真才补，这与 simple 格式固定 `doc_id=d['_id']` 不同。

两个细节值得记：`num_highlights` 为 `None` 时切片 `[:None]` 等价取全部块；`highlights` 是列表，`doc` 是嵌套字典，调用方要自己拆包。测试 `test_vector_search_all_highlights` 与 `test_vector_search_n_highlights` 正是直接调 `_vector_text_search(..., simplified_format=False)` 来验证这两种切片行为的——它们绕过公开 `search` 入口，才能走到保留格式。

### 默认路径为什么永远走 simple

`_vector_text_search` 的签名里 `simplified_format=True` 是默认值；公开的 `search` 入口在调用它时只传 `config/index_name/text/result_count/return_doc_ids/searchable_attributes/number_of_highlights`，没有传 `simplified_format`。于是公开路径永远命中 `if simplified_format` 的 True 分支。这里藏着一个容易混淆的点：`search` 入口的 `num_highlights` 会被转发成 `_vector_text_search` 的 `number_of_highlights`，只在保留格式里被用到；simple 格式完全无视这个参数——它永远只给一条高亮。所以用户在 `search()` 里传 `num_highlights=5` 是不起作用的，除非直接调底层函数并关掉 `simplified_format`。

### _clean_doc 的三删一补

`_clean_doc(doc, doc_id=None)` 先 `copied = doc.copy()` 做浅拷贝，再按顺序删三个键：`NeuralField.doc_chunk_relation`（`__doc_chunk_relation`）、`NeuralField.chunk_ids`（`__chunk_ids`）、`NeuralField.chunks`（`__chunks`），每个都用 `if ... in copied` 包着，缺键不报错。删完若 `doc_id is not None`，补 `copied['_id'] = doc_id`。这个函数是格式化阶段的"清洗闸门"：不管 simple 还是 preserving，父文档里的 `chunks` 数组都被抹掉，调用方看不到块结构。前两个字段在本仓写入端其实没有写入点（`add_documents` 只写 `__chunks`），删除是防御性的；只有 `__chunks` 是真会被删的字段。

### _highlights 与 _score 同源于首块

`format_ordered_docs_simple` 里三行都下标 `d["chunks"][0]`：高亮的字段名、高亮的文本、分数。因为前一步 `sort_chunks` 已把每篇文档的块按 `_score` 降序，`chunks[0]` 就是最好块。这意味着两件事：其一，高亮文本与分数永远对应同一个块，不会出现"高亮来自 A 块、分数来自 B 块"的错配；其二，多字段命中的其它块与其它字段全部被丢弃——`format_ordered_docs_simple` 根本不遍历 `chunks[1:]`。这是"检索粒度与展示粒度分离"的最后一环：检索在块级，展示只取一块。

<figure class="wiki-viz" data-viz="marqo-hl-format-matrix" data-kind="matrix-grid" data-title="simple 与 preserving 两种格式字段对应矩阵"></figure>

## 数据结构长什么样

### simple 输出的一条命中

公开 `search` 固定 `return_doc_ids=True`（经 `Index.search`），所以 `_clean_doc(..., doc_id=d['_id'])` 一定补 `_id`。一条命中形如：

```python
{
    "title": "wireless noise cancelling",       # 客户字段，原样保留
    "description": "...",                        # 其它客户字段
    "_id": "d1",                                 # _clean_doc 补回
    "_highlights": {"title": "wireless noise cancelling"},  # 单键，来自 chunks[0]
    "_score": 0.87,                              # chunks[0]["_score"]
}
```

这里 `_highlights` 的键是 `NeuralField.field_name` 的值 `__field_name` 在块 `_source` 里对应的实际字段名（`title`），值是 `__field_content` 对应的块文本。字典键会随命中块所属字段变化——若首块来自 `description`，键就是 `description`。测试 `test_vector_search_searchable_attributes` 断言 `list(res["_highlights"].keys()) == ["other field"]`，正是对"键等于命中字段名"的验证。

### preserving 输出的一条命中

```python
{
    "doc": {"title": "...", "description": "...", "_id": "d1"},
    "highlights": [
        {"title": "wireless noise cancelling"},
        {"description": "block text from another field"},
    ][:num_highlights],
}
```

`highlights` 的每个元素结构与 simple 的 `_highlights` 相同，但保留多个；`doc` 是清洗后的父文档，是否含 `_id` 取决于 `return_doc_ids`。测试里 `len(res["highlights"]) == 3`（`num_highlights=None`）与 `== 2`（`num_highlights=2`）验证了切片语义。

### 内部记录与输出字段的对照

| 维度 | 内部记录（`completely_sorted` 的元素） | simple 输出 | preserving 输出 |
|---|---|---|---|
| 父文档 | `doc["_source"]`（含 `__chunks`） | `_clean_doc` 后扁平 | `doc` 键下嵌套 |
| 块证据 | `chunks` 列表（多块） | `_highlights` 单键字典 | `highlights` 列表 |
| 分数 | 每块 `_score` | 顶层 `_score`（首块） | 不输出独立分数 |
| `_id` | 记录里的 `_id` 字段 | 固定补回 | 受 `return_doc_ids` 控制 |
| 字段来源 | `NeuralField.field_name/field_content` | 同左，仅首块 | 同左，每块 |

注意 preserving **不输出 `_score`**：它只拼 `doc` 与 `highlights` 两个键，分数信息隐含在块的排列顺序里（按降序）。这也是两种格式不只是"高亮数量不同"的又一个差异。

### NeuralField 的三个键

`enums.py` 里 `class NeuralField` 定义了输出相关的常量：`output_highlights = "_highlights"`、`output_score = "_score"`，以及块文本来源 `field_name = "__field_name"`、`field_content = "__field_content"`、`chunks = "__chunks"`、`doc_chunk_relation = "__doc_chunk_relation"`、`chunk_ids = "__chunk_ids"`、`vector_prefix = "__vector_"`。有意思的是，格式化代码并没有用 `NeuralField.output_highlights` / `output_score` 这两个常量，而是直接写字符串字面量 `"_highlights"` / `"_score"`；常量只是在枚举里被定义出来。读源码时别以为改常量能改输出字段名——真正决定字段名的是那两行字面量。

### 三种对象贯穿格式化前后

从 OpenSearch 响应到最终返回体，数据换了三次形态，名字相近却不可混用。第一是"块命中项"，即 `inner_hits[NeuralField.chunks]["hits"]["hits"]` 里的元素，每个带 `_score` 与 `_source`，`_source` 里含 `__field_name` / `__field_content`，是 `_highlights` 与 `_score` 的真正数据来源。第二是"内部文档记录"，即归并后 `gathered_docs` 的值，形如 `{"_id": ..., "doc": <命中项>, "chunks": [块命中项...]}`，它只在 `_vector_text_search` 函数内部存在，排序阶段直接操作它。第三是"输出命中"，即简单格式的扁平字典或保留格式的 `{"doc", "highlights"}` 嵌套字典，它才交给调用方。三者里只有第一种带块的分数，第二种把块聚成列表，第三种把块压成一个高亮或一组高亮——理解这层分工，才不会把 `doc["_source"]` 与 `chunks[0]["_source"]` 搞混。

### _clean_doc 删与不删的边界

`_clean_doc` 的入参是命中项的 `_source`，不是整个命中项。它只删三个双下划线保护字段，其它客户字段一律原样保留——包括那些名字里含 `vector` 的字段如果被写入端留下，它也不会动。`hide_vectors=True`（默认值）是在构造查询体时用 `_source.exclude = ["*__vector*"]` 让集群别返回向量字段，与 `_clean_doc` 是两道独立的机制：前者控制传输体积，后者控制返回体结构。三个删除键里，`__chunks` 是真正装块数据的字段，`__doc_chunk_relation` 与 `__chunk_ids` 在本仓写入端没有生产点，删它们属于防御。删完之后若 `doc_id` 非空补 `_id`，这个 `_id` 覆盖任何同名客户字段——因为 `validate_field_name` 早已禁止客户用 `_id` 之外的保留名，正常路径下不会冲突。

<figure class="wiki-viz" data-viz="marqo-hl-clean-doc-diff" data-kind="state-diff" data-title="_clean_doc 前后受保护字段的删减"></figure>

## 怎么实现的

### 入口转发链路

`Index.search`（`index.py`）把用户参数转给 `neural_search.search`：`return_doc_ids=True` 是它写死的，`searchable_attributes=searchable_attributes`、`search_method=search_method`、`result_count=limit` 等照传。`neural_search.search` 再调 `_vector_text_search`，传 `number_of_highlights=num_highlights`。整条链里 `simplified_format` 从未被赋值，始终是函数签名里的 `True`。所以"用户选格式"这件事在公开 API 里根本不存在。

### 简化格式的三行实现

`format_ordered_docs_simple` 的核心是三行连续赋值：`cleaned = _clean_doc(d['doc']["_source"], doc_id=d['_id'])`、`cleaned["_highlights"] = {d["chunks"][0]["_source"][NeuralField.field_name]: d["chunks"][0]["_source"][NeuralField.field_content]}`、`cleaned["_score"] = d["chunks"][0]["_score"]`。三行之后 `cleaned` 就是一条完整命中。这个实现极简，没有任何循环、没有类型检查、没有空块防护——它依赖前置步骤已经过滤掉空块、已经排好序，否则 `chunks[0]` 会抛 `IndexError`。

### 保留格式的列表推导

`format_ordered_docs_preserving` 用一个嵌套列表推导一次成型：`[dict([('doc', ...), ('highlights', [{...} for the_chunk in doc['chunks']][:num_highlights])]) for doc in ordered_docs_w_chunks][:result_count]`。外层遍历文档、内层遍历块，每个块拼一个单键字典，`[:num_highlights]` 在每篇文档内切片，最外层 `[:result_count]` 再截文档数。`_clean_doc` 的 `doc_id` 参数写成 `doc['_id'] if return_doc_ids else None`，是两种格式里唯一对 `_id` 做条件判断的地方。

### _clean_doc 的浅拷贝与防御删除

`_clean_doc` 用 `doc.copy()` 而不是 `copy.deepcopy`，所以嵌套对象（如没被删的字段值）仍与原文档共享引用。三个删除都包在 `if ... in copied` 里：哪怕某个字段不存在，也不会 `KeyError`。删 `__chunks` 是实质动作；删 `__doc_chunk_relation` 与 `__chunk_ids` 在本仓是防御——`add_documents` 的写入路径只往父文档写 `__chunks`，这两个键没有生产写入点。补 `_id` 用 `copied['_id'] = doc_id`，直接覆盖任何已有的 `_id` 值。

### 高亮开关的最后一刀

`search` 拿到 `{"hits": [...]}` 后加 `processingTimeMs`/`query`/`limit`，然后 `if not highlights: for hit in search_result["hits"]: del hit["_highlights"]`。简化格式的每条 hit 都带 `_highlights`，删除安全；保留格式没有这个键，但保留格式走不到公开路径。这意味着用户关高亮时，归并排序照做、块文本早从集群侧取回，删的只是返回体里的一个字典字段。测试 `test_highlights_neural` / `test_highlights_lexical` 验证了开/关两态：开时每条有 `_highlights`，关时没有。

### 为什么只给一条高亮

从数据流看，`chunks` 列表在进入格式化前是完整的（多字段命中会归并出多块，`sort_chunks` 排好序），但 `format_ordered_docs_simple` 只访问 `chunks[0]`。这是设计选择，不是 bug：简化格式的目标是"一条结果配一条高亮与一个分数"，调用方拿到的是稳定形状。代价是证据被压缩——一篇在三个字段命中的文档，其它两个字段的命中块都被丢掉，用户无法从结果里看出来。保留格式补上了这个缺口，却因为没有公开开关而对普通用户不可达。

### verbose 不参与格式化

`_vector_text_search` 里两处 `if verbose:` 打印（请求体与排序结果）发生在格式化之前，用 `pprint.pprint` 与 `utils.truncate_dict_vectors` 把向量截到前 5 维展示。它们是观察口，既不改数据也不改输出格式。读源码时别把 verbose 分支当成格式化路径的一部分。

<figure class="wiki-viz" data-viz="marqo-hl-field-layout" data-kind="struct-layout" data-title="simple 输出里 _highlights 与 _score 的字段位置"></figure>

## 一次操作里数据怎么变

假设 `_msearch` 返回一份响应，文档 `d1` 有两个块：块 b1 来自 `title` 字段、分数 0.9、文本 "wireless noise cancelling"；块 b2 来自 `description` 字段、分数 0.75、文本 "great sound"。`inner_hits` 把它们带回来，`_source` 里 `__field_name` / `__field_content` 分别是 `title` / 文本与 `description` / 文本。

格式化前，内部记录是 `{"_id": "d1", "doc": <命中项含 __chunks>, "chunks": [b1(0.9), b2(0.75)]}`，父文档 `_source` 里还带着 `__chunks` 数组。

`sort_chunks` 先把块按分数降序排，b1 已在首位。`format_ordered_docs_simple` 第一步调用 `_clean_doc(..., doc_id="d1")`：浅拷贝父文档，删 `__doc_chunk_relation`、`__chunk_ids`、`__chunks`，补 `_id`，得到干净的字段字典。此时 `cleaned` 有 `title`、`description`、`_id`。

第二步拼高亮：从 `chunks[0]`（b1）的 `_source` 取 `__field_name` = `title`、取 `__field_content` = "wireless noise cancelling"，写成 `cleaned["_highlights"] = {"title": "wireless noise cancelling"}`。第三步写分数：`cleaned["_score"] = chunks[0]["_score"] = 0.9`。b2 的 0.75 分与它的文本 "great sound" 就此被丢弃。

若换成保留格式（直接调底层函数、`simplified_format=False`、`num_highlights=2`），输出会变成 `{"doc": {"title": ..., "description": ..., "_id": "d1"}, "highlights": [{"title": "wireless noise cancelling"}, {"description": "great sound"}]}`——两块都保留，但没有顶层 `_score`。这就是同一个内部记录在两种格式化下的分岔。

再看关高亮的例子：`search(..., highlights=False)` 拿到 simple 结果后，`del hit["_highlights"]` 把那条单键字典删掉，`d1` 只剩 `title`、`description`、`_id`、`_score`。分数还在，因为 `_score` 是独立字段，不在删除清单里——这解释了"关了高亮还能排序"的现象。

最后看 `num_highlights` 无效的例子：公开 `search(..., num_highlights=5)` 转发成 `number_of_highlights=5`，但 simple 分支根本不读这个参数，结果仍是一条高亮。想拿多条高亮只有一条路：直接调 `_vector_text_search` 并传 `simplified_format=False`。这也解释了为什么测试里验证多高亮的函数都绕开了 `search`。

为了把"一次操作里数据怎么变"看得更连贯，再把三种典型输入并排对照。若文档只在 `title` 一个字段命中，`chunks` 里只有 b1，简单格式给出 `{"title": ..., "_id": ..., "_highlights": {"title": "..."}, "_score": 0.9}`；保留格式给出 `{"doc": {...}, "highlights": [{"title": "..."}]}`，两者证据相同。若同一文档在 `title` 与 `description` 各命中一块，内部 `chunks` 有两块，简单格式仍只输出首块那一条高亮与它的分数，另一块完全消失；保留格式则给出两条高亮字典，顺序按分数降序。若用户传 `highlights=False`，入口在 simple 结果上删掉 `_highlights`，文档只剩字段、`_id` 与 `_score`——这个删除发生在所有归并排序格式化完成之后，不影响任何中间计算。三个例子共同说明：块级证据在归并排序阶段一直是完整的，压缩只发生在最后的输出格式化这一步。

再看一个容易被忽略的顺序细节：`search` 先加 `processingTimeMs`/`query`/`limit` 三个顶层键，再删每条命里的 `_highlights`；所以关高亮时返回体仍有完整的元信息，只是每条 hit 少一个字典。若要验证"关高亮不影响排序"，只需比较开/关两次的 `_score` 序列——它必然相同，因为 `_score` 取自 `chunks[0]`，与 `_highlights` 的删除无关。

## 关键取舍

**一条高亮换稳定形状。** simple 格式给每条命中固定的 `_highlights` 字典与 `_score`，调用方不必处理列表与嵌套；代价是多字段命中的证据被压成一个块。对需要解释"为什么命中"的场景，这个形状过于单薄。

**_highlights 与 _score 同源。** 两者都取自 `chunks[0]`，保证文本与分数对应同一块——这是正确性保证，不是巧合。实现上靠 `sort_chunks` 先排序、`format_ordered_docs_simple` 后取首块这两步的顺序依赖。

**保留格式实现了却不开放。** `format_ordered_docs_preserving` 支持多高亮，但 `simplified_format=True` 默认值与 `search` 不传该开关，让公开用户永远走不到。代码写好了，能力却没接出来——这是读源码时最容易误判的地方。

**_clean_doc 用浅拷贝加防御删除。** 删三个内部键、按条件补 `_id`，实现很短；但浅拷贝意味着未被删的嵌套值仍与原文档共享，若调用方改动返回体里的嵌套对象，可能波及内部数据——只是内部记录在格式化后不再使用，这个风险没有暴露。

**num_highlights 在 simple 路径上是空参数。** 转发了却不被读取，用户传了也无效。这是"参数存在但语义不成立"的典型——接口表面支持，实际路径无视。

## 边界与常见误解

1. **两种格式用户选不了**。`simplified_format=True` 是默认值，`search` 不传该参数，公开路径永远走 simple；保留格式只能靠直接调 `_vector_text_search` 触达。

2. **`_highlights` 是字典不是列表**。它只有一个键，键是命中块的字段名，值是块文本；与 preserving 的 `highlights` 列表不是一回事。

3. **`_score` 与 `_highlights` 永远同源**。都取自 `chunks[0]`，高亮文本和分数对应同一个块；这是排序后取首块的实现保证。

4. **`num_highlights` 在公开 search 里无效**。它转发成 `number_of_highlights`，只被保留格式读取；simple 格式永远只给一条高亮。

5. **preserving 不输出 `_score`**。它只拼 `doc` 与 `highlights` 两键，分数隐含在块顺序里——两种格式的差异不止高亮数量。

6. **`_clean_doc` 删的是父文档的 `__chunks`**。`__doc_chunk_relation` 与 `__chunk_ids` 在本仓没有写入点，删除是防御性的；三键都用 `if ... in copied` 包着，缺键不报错。

7. **`_id` 补回策略不同**。simple 固定 `doc_id=d['_id']`；preserving 用 `doc['_id'] if return_doc_ids else None`，为真才补。

8. **关高亮只删键不影响分数**。`del hit["_highlights"]` 不改 `_score`，结果仍能按分数排序；块文本早已从集群侧取回，省的是返回体体积。

9. **输出字段名不是常量驱动**。代码直接写 `"_highlights"` / `"_score"` 字面量，`NeuralField.output_highlights` / `output_score` 只是定义了同名值，改常量不会改输出。

10. **格式化依赖前置步骤**。若跳过"过滤空块"或块内排序，`chunks[0]` 可能抛 `IndexError` 或取到错误块——格式化本身不做任何防护。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：`_vector_text_search`（两种格式化的定义与分派）、`format_ordered_docs_simple`（单键高亮与首块分数）、`format_ordered_docs_preserving`（多高亮与嵌套文档）、`_clean_doc`（三删一补的清洗）、`search`（高亮删除开关）。
- `src/marqo/neural_search/enums.py`：`NeuralField`（`field_name`、`field_content`、`chunks`、`output_highlights`、`output_score`）。
- `src/marqo/neural_search/models/index_info.py`：`IndexInfo`、`get_vector_properties`（向量字段来源，决定有哪些块可命中）。
- `src/marqo/neural_search/utils.py`：`dicts_to_jsonl`（请求侧 JSONL）、`truncate_dict_vectors`（verbose 截断）。
- `src/marqo/index.py`：`Index`、`search`（固定 `return_doc_ids=True` 的门面转发）。

## 参考

- [OpenSearch inner_hits 文档](https://opensearch.org/docs/latest/query-dsl/joining/nested/)
- [OpenSearch multi-search 响应结构](https://opensearch.org/docs/latest/search-plugins/multi-search/)

## 与主核 / AI 的关系

这段格式化把"检索证据"与"展示结果"的分离推到极致：检索在块级完成，归并排序保留了多块证据，最后一步却只取首块输出。主核里"父行 + 派生项 + 检索后归并"是同构的，但主核通常能让调用方选择返回粒度（行、项、带分数的匹配片段）；marqo 的公开 API 把这个选择权收掉了——保留格式写了却没接开关，用户只能看到一个高亮和一个分数。这提醒我们：**输出形状的单一化是一种产品决策，它会在事后限制调用方的解释能力**。

对 AI 工程而言，最值得警惕的是"证据压缩"。agent 拿到一条搜索结果时，往往需要判断"为什么命中"来决定引用、改写查询还是放弃。simple 格式只给一个块的文本与分数，多字段命中的其它证据被压掉，模型无法区分"一个字段强命中"与"三个字段各有一个中等命中"——这两者对后续决策的意义完全不同。`num_highlights` 这个"存在却无效"的参数更放大了误解：调用方以为调了就能拿多条高亮，实际什么都没变。工具设计若面向 agent，最好让命中证据可展开、让每个参数都真实生效，否则模型只能基于残缺的分数做决策。
