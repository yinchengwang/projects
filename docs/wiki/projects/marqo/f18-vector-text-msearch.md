---
project: marqo
feature: vector-text-msearch
title: _vector_text_search 的 nested knn 与多字段 msearch
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [_vector_text_search, search, _clean_doc]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl, generate_vector_name]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField, SearchMethod]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_searchable_vector_props]
  - path: src/marqo/neural_search/constants.py
    symbols: [MAX_VECTOR_SEARCH_RESULT_COUNT]
  - path: src/marqo/processing/text.py
    symbols: [split_text]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise]
---

# _vector_text_search 的 nested knn 与多字段 msearch

## 先讲个场景

你在客户端写下 `index.search("wireless noise cancelling headphones", limit=10)`，默认走的就是 NEURAL 分支。这句话在 marqo 这边要走一段并不短的路：先把查询文本当成一段普通文本做一次默认切块，只取切出来的第一段，送进与建索引时同一个模型做向量化；然后查进程内缓存，取出这个索引有哪些向量字段；每一个向量字段都生成一条 nested knn 查询，查询体里带着刚才那一个查询向量；这些查询按"一条 index 指令 + 一条查询体"的 JSONL 格式首尾相接，拼成一条 `_msearch` 请求一次发出去。集群返回的每一份响应里，真正的近邻藏在 `inner_hits.__chunks.hits.hits` 里，客户端再按 `_id` 归并块、排序、取每个文档最好的那块作为高亮和分数。

这条链上有几处特别反直觉。第一，查询文本也要走 `split_text`，而且只取 `[0]`——建索引时长文本被切成多块，查询却只向量化第一块，两者是不对称的。第二，每个字段各自发一条查询、各自取 `k=500` 个候选，而不是把所有字段并成一条查询；这意味着同一个文档可能在不同字段的响应里各出现一次。第三，`_msearch` 的请求体用的是和 bulk 写入完全相同的 JSONL 排布，每行一个 JSON 对象，奇数行是指令、偶数行是查询体。第四，如果索引一个向量字段都没有，`body` 为空，函数直接返回 `{"hits": []}`，连一次 HTTP 都不发——空索引查询得到的是空结果，不是错误。这一页就沿这条路逐段拆开。

## 一句话职责

`_vector_text_search` 把一句自然语言查询向量化，为每个向量字段构造一条 nested knn 查询，按 JSONL 拼成一条 `_msearch` 发给 OpenSearch，并把多份响应按 `_id` 归并成文档列表；它是 marqo 里"查询文本 → 向量 → 集群检索请求"这一段唯一的组装者，本身不实现任何近邻搜索算法。

## 机制是什么

### 它是分发器选中的其中一条分支

`search` 入口把 `search_method.upper()` 归一后，命中 `SearchMethod.NEURAL` 就调 `_vector_text_search`，只传 `config`、`index_name`、`text`、`result_count`、`return_doc_ids`、`searchable_attributes` 与 `number_of_highlights=num_highlights`。函数自己的签名还有六个默认参数没被入口使用：`verbose=0`、`raise_on_searchable_attribs=False`、`hide_vectors=True`、`k=500`、`simplified_format=True`，以及默认值 `result_count=5`。入口之所以不传它们，是因为它们属于内部旋钮——客户端走的是"每字段 500 候选、隐藏向量、简化输出"这套默认组合。

docstring 明确写着这个函数不该被客户端直接调用，`search` 才负责缓存同步。函数内部确实假设缓存里已经有这个索引：它用 `get_index_info` 取元数据，找不到就抛异常，而不是像 `add_documents` 那样在 404 时兜底建索引。换句话说，检索路径不会替你创建索引。

### 三个提前失败的分叉

进函数后第一件事是条数闸门：`if result_count < 0 or result_count > constants.MAX_VECTOR_SEARCH_RESULT_COUNT: raise ValueError(...)`。这个常量在 `constants.py` 里写死为 100。由于 `search` 入口的上限是 500，就会出现"外层放行、内层拒绝"的错配——`limit=200` 走 NEURAL 会在这里抛 `ValueError`，改成 LEXICAL 却能正常发出 `size=200` 的请求。

第二件事是取索引信息，包在 `try/except KeyError` 里：缓存查不到时捕获 `KeyError`，抛 `MarqoError(message="Tried to search a non-existent index: ...")`。第三件事发生在函数尾部拼完 body 之后：若 `body` 为空，直接 `return {"hits": []}`。这三条分别对应"参数不合法""索引不存在""索引没有可搜字段"三种失败，第一种是异常、第二种换成专用异常、第三种静默返回空。

### 查询文本也切块，但只用第一块

向量化那一行是全函数最容易被略过的一句：

```python
vectorised_text = s2_inference.vectorise(
    model_name=index_info.model_name, content=text_processor.split_text(text)[0],
    device=config.search_device,
    normalize_embeddings=index_info.neural_settings['index_defaults']['normalize_embeddings'])[0]
```

`text_processor.split_text(text)` 用默认参数 `split_by='sentence'`、`split_length=2`、`split_overlap=1` 把查询串切成若干块，`[0]` 只取第一个；`vectorise` 返回的是二维列表，`[0]` 再把第一行的向量取出来，于是 `vectorised_text` 是一个一维的浮点列表。建索引用的是同一套切块函数，但配置来自 `neural_settings` 的 `text_preprocessing`，而查询这里用的是函数默认值——这是一处真实的口径差异，不是有意对齐的设计。模型名来自索引元数据，设备来自 `config.search_device`（与写入用的 `config.indexing_device` 是两个字段），归一化开关来自 `index_info.neural_settings['index_defaults']['normalize_embeddings']`。三处都从缓存或配置里取，调用方无法在 `search` 参数里覆盖。

### 字段选择：从客户名到向量名

`searchable_attributes` 为 `None` 时，待搜字段就是 `index_info.get_vector_properties().keys()`——这是索引元数据缓存里所有以 `__vector_` 开头的字段，它们藏在 `__chunks.properties` 下面。指定时，函数先把每个客户字段名经 `utils.generate_vector_name(field_name=attribute)` 变成 `__vector_<字段>`，再与缓存里的向量字段集合求交。严格模式开关 `raise_on_searchable_attribs` 打开时改用 `validation.validate_searchable_vector_props`，未命中的字段直接抛 `MarqoError`；默认关闭时交集静默丢弃未知字段，不报错。入口不暴露这个开关，所以客户端走的是静默丢弃路径。

### 一条查询体里有三段 nested 配置

对每个 `vector_field`，函数构造一条 `search_query`：`size` 取 `result_count`；`query.nested.path` 是 `NeuralField.chunks`（常量值 `__chunks`）；`query.nested.inner_hits._source.exclude` 是 `["*__vector*"]`；`query.nested.query.knn` 的键是 `f"{NeuralField.chunks}.{vector_field}"`，值是 `{"vector": vectorised_text, "k": k}`；`score_mode` 是 `"max"`。`hide_vectors` 为真时，再给外层 `_source` 和 `inner_hits._source` 都补上 `exclude: ["*__vector*"]`——其实 `inner_hits` 里已经写了一次，这里等于再覆盖一次，写得更明确。这段结构决定了"父文档分数等于最好块分数"：nested 查询在块一级算分，`score_mode=max` 取最大块分作为父文档分。

### body 用 JSONL 排布，一次 msearch 发出

每个字段往 `body` 里追加两个对象：`{"index": index_name}` 和 `search_query`。`utils.dicts_to_jsonl` 用 `functools.reduce` 把字典列表拼成以换行分隔的 JSON 字符串，末尾再补一个换行。`HttpRequests(config).get(path=f"{index_name}/_msearch", body=utils.dicts_to_jsonl(body))` 把这一整串作为 GET 的 body 发出——与写入路径的 `_bulk` 用的是同一种"指令行 + 数据行"的排布，只是这里的指令是 `index`，数据是查询体。多个字段共用一次 HTTP 往返，集群按 JSONL 的顺序返回多个响应。

### 响应的归并交给后半段

`responses = [r['hits']['hits'] for r in response["responses"]]` 把每份响应的命中列表抽出来。后面的循环按 `_id` 归并：第一次见到某个 `_id` 就建档，把 `doc` 与 `doc["inner_hits"][NeuralField.chunks]["hits"]["hits"]` 存进去；再次见到就覆盖 `doc` 并把新块追加到 `chunks`。归并后先剔掉没有块的文档，再 `sort_chunks` 按块 `_score` 降序、`sort_docs` 按每篇文档第一块的分数降序，最后由 `format_ordered_docs_simple`（默认）或 `format_ordered_docs_preserving` 组装输出。这部分是"多字段结果合并与两级排序"的主题，本页只交代到请求与响应交接处。

<figure class="wiki-viz" data-viz="marqo-vector-vectorize-msearch-seq" data-kind="sequence-diagram" data-title="查询文本切块、向量化到 msearch 往返的时序"></figure>

## 数据结构长什么样

### 一条 nested knn 查询体的字段路径

把 `search_query` 摊开，它的嵌套层级如下：

| 层级 | 键 | 值 | 来源 |
|---|---|---|---|
| 请求体 | `size` | `result_count` | 调用方传入，经 100 上限校验 |
| 请求体 | `query` | nested 对象 | 固定写法 |
| query | `nested.path` | `__chunks` | `NeuralField.chunks` |
| query | `nested.inner_hits._source.exclude` | `["*__vector*"]` | 固定写法，`hide_vectors` 时再覆盖一次 |
| query | `nested.query.knn` | `{字段路径: {vector, k}}` | 键形如 `__chunks.__vector_title` |
| knn | `vector` | 一维浮点列表 | `vectorise(...)[0]` 的结果 |
| knn | `k` | `500`（默认） | 函数内部参数，入口不传 |
| query | `nested.score_mode` | `"max"` | 固定写法 |
| 请求体 | `_source.exclude` | `["*__vector*"]` | `hide_vectors=True` 时追加 |

`should`/`must_not` 那套 bool 结构属于词法分支，这里完全没有——向量分支只发 nested 查询，块文档的区分不靠 `exists`，而是靠"只在 `__chunks` 里面搜"。父文档本身不带向量字段，所以不会作为近邻命中；返回给上层的父文档是从命中项的 `_source`（外层 doc）清理出来的，真正的近邻证据在 `inner_hits` 里。

### body 数组的"两行一组"排布

假设索引有三个向量字段 `__vector_title`、`__vector_description`、`__vector_tag`，那么 `body` 是六个字典：

```python
[
    {"index": "products"},
    {"size": 10, "query": {"nested": {... knn: {"__chunks.__vector_title": ...}}}},
    {"index": "products"},
    {"size": 10, "query": {"nested": {... knn: {"__chunks.__vector_description": ...}}}},
    {"index": "products"},
    {"size": 10, "query": {"nested": {... knn: {"__chunks.__vector_tag": ...}}}},
]
```

`dicts_to_jsonl` 把每一行独立 `json.dumps`，所以一行是一段自包含的 JSON 对象，行与行之间靠换行分隔。奇数行是 index 指令（指定查哪个索引），偶数行是查询体；每份查询体都带同一个 `vectorised_text`。这与 `add_documents` 里"一行 index 指令 + 一行文档体"的 bulk 布局同构——两者都由 `utils.dicts_to_jsonl` 序列化，区别只在指令行的键与数据行的内容。

### IndexInfo 与向量字段的来源

`IndexInfo` 是 `NamedTuple`，字段为 `model_name`、`properties`、`neural_settings`。`get_vector_properties()` 的实现是：从 `self.properties[NeuralField.chunks]["properties"]` 里筛出键以 `NeuralField.vector_prefix`（`__vector_`）开头的项。注意它往下钻了一层——向量字段并不在顶层 `properties`，而在 `__chunks` 这个 nested 字段的 `properties` 里。这也解释了为什么 knn 的字段名要写成 `__chunks.__vector_title`：向量列属于块，不属于父文档。

### 输出字典的形状

简化格式下，最终 `{"hits": [...]}` 里的每条 hit 是清理后的父文档字段，额外挂两个键：`_highlights` 是一个只含一项的字典 `{字段名: 块文本}`，取自 `d["chunks"][0]["_source"]`；`_score` 是同一块的 `_score`。两者都来自排序后的第一个块，所以"高亮"和"分数"总是指向同一个块。保留格式（`simplified_format=False`）则给每条包成 `{"doc": ..., "highlights": [...]}`，高亮取前 `num_highlights` 个块——但 `search` 入口不传这个开关，客户端走不到这条路径。

### 集群响应的嵌套形状

`_msearch` 的顶层响应是 `{"responses": [...]}`，每个元素对应 body 里的一条查询体。客户端只取 `r['hits']['hits']`，每个命中项的 `_source` 是被清洗前的父文档（其中 `__chunks` 是块数组），真正的近邻证据在 `doc["inner_hits"][NeuralField.chunks]["hits"]["hits"]`。每个块命中项带 `_score` 与 `_source`，`_source` 里有 `NeuralField.field_name`（来源字段名，例如 `title`）和 `NeuralField.field_content`（块文本），向量字段已被 `hide_vectors` 从 `_source` 中排除。块里的这两个键正是后面拼 `_highlights` 字典的材料——字段名做 key、块文本做 value，一条命中只取第一个块。客户端用的是块自己的 `_score`，而不是 nested 查询返回的外层 `_score`。

### 三个命名层次不要混

读这条路径时要分清三个以 `__` 开头的名字，它们处在不同层次：`__chunks` 是父文档里的 nested 字段，也是查询体 `path` 的值；`__vector_title` 是 `__chunks.properties` 下的一个向量列，由 `utils.generate_vector_name` 给客户字段名加前缀得到；`__field_name` 是块字典里的一个关键字字段，记录这个块来自哪个客户字段，词法检索用它排除块，向量检索虽然不直接用它过滤，却在拼高亮时拿它当 key。三者一个指字段容器、一个指向量列、一个指来源标签，互相不能替换。

<figure class="wiki-viz" data-viz="marqo-vector-nested-knn-struct" data-kind="struct-layout" data-title="nested 查询里 path、inner_hits 与 score_mode 三段"></figure>

## 怎么实现的

### 参数签名与默认值分工

`_vector_text_search(config, index_name, text, result_count=5, return_doc_ids=False, searchable_attributes=None, number_of_highlights=3, verbose=0, raise_on_searchable_attribs=False, hide_vectors=True, k=500, simplified_format=True)` 一共十二个参数。入口只覆盖前七个中的六个（`result_count` 由入口传入），后五个全部用默认值。理解这十二个参数的去向是读懂整条链的前提：`k` 控制每个向量字段向集群要多少候选，`hide_vectors` 控制响应里要不要带向量，`simplified_format` 控制输出形状，`verbose` 只影响两处打印，`raise_on_searchable_attribs` 控制未知字段是报错还是丢弃。

### 第一道闸门：条数上界 100

`if result_count < 0 or result_count > constants.MAX_VECTOR_SEARCH_RESULT_COUNT: raise ValueError("neural_search: vector_text_search: illegal result_count: {}".format(result_count))`。`MAX_VECTOR_SEARCH_RESULT_COUNT` 在 `constants.py` 里写死为 100。0 是合法的，返回空 hits；负数与大于 100 都抛 `ValueError`，异常类型是 `ValueError` 而不是 `MarqoError`，这一点与入口的 `MarqoError("result count must be between 0 and 500!")` 不同。调用方若想统一捕获，得同时处理两种异常类型。

### 取索引信息的异常翻译

`try: index_info = get_index_info(config=config, index_name=index_name) except KeyError as e: raise MarqoError(message="Tried to search a non-existent index: {}".format(index_name))`。`get_index_info` 来自 `index_meta_cache`，命中缓存直接返回，未命中则调 `backend.get_index_info` 拉集群映射。缓存字典用索引名做键，没有这个键时抛 `KeyError`，函数在这里把它翻译成面向用户的 `MarqoError`。注意异常串用的是 `index_name` 而不是原异常 `e`，所以调用方看不到底层是哪一层缺了键。

### 查询向量化：三处参数都来自外部

`vectorise` 的第一个参数 `model_name=index_info.model_name` 来自索引元数据——这保证查询与写入用同一个模型。第二个参数 `content=text_processor.split_text(text)[0]` 是默认切块后的第一段；`split_text` 内部会先按 `split_by` 选分词函数（默认是 `sentence`，会顺手确保 NLTK punkt 已下载），再用 `more_itertools.windowed` 按 `split_length - split_overlap` 的步长滑窗，最后拼回字符串。第三个参数 `device=config.search_device` 是配置里的检索设备。第四个参数 `normalize_embeddings` 从 `index_info.neural_settings['index_defaults']['normalize_embeddings']` 取，与建索引时的归一化开关同源——若两处不一致，内积检索的分数口径就乱了。返回值是二维列表，`[0]` 取第一行得到一维向量。

### 字段集合的三种来源

第一，`searchable_attributes is None` 时取 `index_info.get_vector_properties().keys()`——缓存里全部向量字段名。第二，指定字段且 `raise_on_searchable_attribs=True` 时调 `validation.validate_searchable_vector_props(existing_vector_properties=..., subset_vector_properties=...)`，它逐项检查子集是否都在现有向量属性里，不在就抛 `MarqoError("Searchable attribute '...' not found in index.")`。第三，默认严格开关关闭时，先把客户字段名经 `utils.generate_vector_name` 加 `__vector_` 前缀做成集合，再与缓存字段集合求交——未知字段静默消失。三条路最终都得到一个字段名可迭代对象，供下一步逐字段构查询。

### nested 查询体的逐段构造

`search_query` 先放 `size` 与 `query.nested`。`path` 用 `NeuralField.chunks`，也就是 `__chunks`——向量列挂在这个 nested 字段下面。knn 的键用 f-string 拼成 `f"{NeuralField.chunks}.{vector_field}"`，例如 `__chunks.__vector_title`；值是一个字典，含 `vector`（刚算出的查询向量）与 `k`（默认 500）。`inner_hits` 让集群把命中的块一并返回，`_source.exclude=["*__vector*"]` 把块里的向量字段剔掉，只留文本。`score_mode="max"` 告诉集群用最大块分作为父文档分数——这是"父文档分数等于最好块分数"的来源。

### hide_vectors 的两次覆盖

`if hide_vectors:` 分支里写两行：给外层 `search_query["_source"]` 赋 `{"exclude": ["*__vector*"]}`，再把 `search_query["query"]["nested"]["inner_hits"]["_source"]` 也赋成同样的字典。第一行让父文档的 `_source` 不带向量（父文档本来也没有向量列，这行主要是防御）；第二行覆盖前面已经写过的 `inner_hits._source`，把块里的向量字段剔除。代码里写了两次同样的 exclude，是有意重复而不是漏写——注释强调这是为了减少数据传输。默认 `hide_vectors=True`，入口不传，所以客户端总是走这条路。

### 每条字段两行追加进 body

循环末尾 `body += [{"index": index_name}, search_query]`。这里用的是列表拼接而不是 `append`，每次追加两个对象。`index` 指令只带一个键，值是索引名；`search_query` 是完整查询体。`body` 的长度因此恒为字段数的两倍，永远是偶数——这与 bulk 写入要求偶数行是同一个原因：读取端按"两行一组"解释。

### verbose 的两种打印深度

`if verbose:` 下先 `print("vector search body:")`。`verbose == 1` 时深拷贝 `body`，遍历每行，遇到含 `"index"` 的行跳过，其余行把 knn 里的 `vector` 截成前 5 维再 `pprint.pprint`；`verbose == 2` 时用 `pprint.pprint(body, compact=True)` 打印完整对象。这个开关在响应返回后还有第二处打印：verbose 为 1 时用 `utils.truncate_dict_vectors` 截断向量后打印，为 2 时完整打印排序结果。它不改变任何检索逻辑，只提供观察口。

### 空 body 的提前返回

`if not body: return {"hits": []}`。注释写明空 body 意味着索引没有关联任何向量字段，多半是空索引。这条分支在发请求之前，所以连 `_msearch` 都不会发出——调用方拿到的是空结果而不是集群的 404 或空响应。它掩盖了"索引存在但没有向量列"与"索引真的空"两种情况，二者在返回值上无法区分。

### msearch 请求的一次往返

`response = HttpRequests(config).get(path=F"{index_name}/_msearch", body=utils.dicts_to_jsonl(body))`。`dicts_to_jsonl` 用 `functools.reduce(lambda x, y: "{}\n{}".format(x, json.dumps(y)), dicts, "")` 拼出 JSONL 字符串，末尾再补换行。`HttpRequests.send_request` 对 `dict` 类型的 body 会先 `json.dumps`，但这里传的是已经序列化好的字符串，走的是 `str` 分支——不会被二次序列化。多字段因此共用一次 HTTP 往返，集群按行顺序返回多个响应。

### 响应的抽取与块来源

`responses = [r['hits']['hits'] for r in response["responses"]]` 把每个子响应里的命中数组抽出来。每个命中项的 `_source` 是父文档，近邻证据在 `doc["inner_hits"][NeuralField.chunks]["hits"]["hits"]`——这是一个块命中列表，每项带 `_score` 与 `_source`。`_source` 里有 `NeuralField.field_name`（来源字段名）与 `NeuralField.field_content`（块文本），向量列已被 `hide_vectors` 剔掉。这正是后面拼 `_highlights` 用的材料。

### 归并、过滤与排序的交接点

循环里按 `doc["_id"]` 分组：第一次建档，之后覆盖 `doc` 并 `extend` 新块。同一个文档在多个字段的响应里都出现时，它的 `chunks` 会不断变长。归并后先 `for doc_id in list(gathered_docs.keys()): if not gathered_docs[doc_id]["chunks"]: del ...` 剔掉没有块的文档——这一步解释了"为什么有些命中最后消失了"：外层命中项可能没有 inner hits，聚合后就成了空壳。接着 `sort_chunks` 按块 `_score` 降序排，`sort_docs` 按 `chunks[0]["_score"]` 降序排。这两步的完整语义留给下一篇，这里只交代它们紧接在请求返回之后。

### 两种输出格式与客户端实际走的那条

`format_ordered_docs_simple` 对每个文档调 `_clean_doc(d['doc']["_source"], doc_id=d['_id'])`，然后挂 `_highlights`（首块的字段名→文本字典）与 `_score`（首块分数），最后按 `result_count` 截断。`format_ordered_docs_preserving` 则包成 `{"doc": ..., "highlights": [...]}` 的形态，高亮取前 `number_of_highlights` 个块。函数末尾 `if simplified_format: return simple(...) else: return preserving(...)`。入口不传 `simplified_format`，默认 True，所以客户端永远拿到"一条高亮 + 一个分数"的简化格式；保留格式虽然存在，却不在公开调用路径上。

<figure class="wiki-viz" data-viz="marqo-vector-msearch-body-segments" data-kind="array-segments" data-title="body 数组里每个向量字段占两行的 JSONL 排布"></figure>

## 一次操作里数据怎么变

用户调用 `index.search("wireless noise cancelling headphones", limit=10)`。`Index.search` 把 `q` 改名 `text`、`limit` 改名 `result_count`、固定 `return_doc_ids=True`，转给 `search`。后者起后台刷新线程，命中 NEURAL 分支，把七个参数传给 `_vector_text_search`；`hide_vectors`、`k=500`、`simplified_format=True` 等都用默认值。

函数先判 10 在 0–100 之间，通过；`get_index_info` 从缓存拿到 `IndexInfo`，假设缓存里有 `products` 这个索引，取出 `model_name` 与 `neural_settings`。接着 `text_processor.split_text("wireless noise cancelling headphones")` 用默认句子切块，得到一块，`[0]` 取出来送进 `vectorise`，配合 `config.search_device` 与 `normalize_embeddings` 拿到一维向量 `vectorised_text`。

`searchable_attributes` 为 None，于是待搜字段是 `get_vector_properties().keys()`，假设是 `__vector_title` 与 `__vector_description`。循环两次，各生成一条 nested 查询：`path=__chunks`，knn 键分别是 `__chunks.__vector_title` 与 `__chunks.__vector_description`，两条都带同一个 `vectorised_text` 与 `k=500`，`score_mode=max`，`inner_hits` 排除 `*__vector*`。`body` 变成四个字典：`index`、`查询体`、`index`、`查询体`。`dicts_to_jsonl` 把它们拼成四行 JSONL，`HttpRequests(config).get` 一次发到 `products/_msearch`。

集群返回两个响应。每个响应的命中项里，`_source` 是父文档，`inner_hits.__chunks.hits.hits` 是命中的块。归并循环按 `_id` 把两个响应里的块合到一起：某篇文档若在 title 与 description 上都有命中，它的 `chunks` 就有两组。剔掉没有块的文档后，`sort_chunks` 把每篇文档的块按 `_score` 降序排，`sort_docs` 按第一块分数把文档降序排。`format_ordered_docs_simple` 取每篇文档的第一块，把 `__field_name`→`__field_content` 塞进 `_highlights`，把该块 `_score` 塞进 `_score`，`_clean_doc` 去掉 `__chunks` 等内部字段，`return_doc_ids=True` 补上 `_id`。最后按 10 截断。

再走两个反例。若 `searchable_attributes=["tag"]` 而缓存里只有 title 与 description 的向量列，客户名 `tag` 变成 `__vector_tag`，与缓存集合求交后为空，`body` 为空，函数直接返回 `{"hits": []}`——没有 HTTP 请求，也没有异常。若把 `limit` 改成 200，第一道闸门的 `MAX_VECTOR_SEARCH_RESULT_COUNT=100` 会抛 `ValueError`，请求根本不会拼。若传的是不存在的索引，`get_index_info` 抛 `KeyError`，被翻译成 `MarqoError("Tried to search a non-existent index: products2")`。

最后看"查一个字段、搜全部字段"的差别。若用户传 `searchable_attributes=['title']` 而 title 的向量列还没进缓存，交集为空，返回空结果；不传 `searchable_attributes` 时，待搜字段是缓存里现有的全部向量列，只是没有刚加的那个字段。这正是模块顶部注释里"向量检索下搜未缓存字段返回空、搜全部字段结果差"的成因——两条路都依赖缓存快照，但表现不同。

把这次操作与词法分支并排看，收尾的差异也很清楚。两条分支都向调用方返回 `{"hits": [...]}` 加 `processingTimeMs`/`query`/`limit` 的统一形状，但 hits 的来源完全不同：词法分支的 `_highlights` 恒为空列表、`_score` 来自集群对父文档的打分；向量分支的 `_highlights` 是最好块的字段名到文本映射、`_score` 是那个块自己的分数。入口 `highlights=False` 的删除循环对两者一视同仁——只删键、不改检索。因此调用方如果想解释"为什么命中"，词法分支几乎没有证据可给，向量分支至少能指出是哪个字段的哪一块贡献了最高分，而这个信息来自 `inner_hits` 里被一并取回的块结构。

<figure class="wiki-viz" data-viz="marqo-vector-empty-body-branch" data-kind="flow-chart" data-title="没有向量字段时提前返回空 hits 的分叉"></figure>

## 关键取舍

**查询只向量化第一块，写入却切多块。** 这是最明显的不对称。好处是查询成本固定、查询向量只有一条，多字段可以共用；代价是长查询里后半段的语义完全不参与检索，用户在查询串末尾补充的限定词可能被忽略。源码没有提供"查询也切多块、逐块检索再合并"的路径。

**每字段一条 nested knn，而不是合并成一条查询。** 好处是字段级的候选数独立（`k=500` 各取各的），排序前能知道每个候选来自哪个字段；代价是字段多时请求体线性增长，且同一个文档会在多个响应里重复出现，必须靠后面的 `_id` 归并去重。

**多字段共用一次 msearch。** 好处是网络往返只有一次；代价是所有字段共用一个查询向量，且 JSONL 里任何一行格式不对都会让整批请求失败——没有"逐字段重试"的机制。

**空 body 静默返回空 hits。** 好处是空索引检索不会报错，调用方可以统一按 `hits` 处理；代价是"索引不存在""没有向量字段""真的没有命中"三种情况在返回值上不完全可区分——前两种一个抛异常、一个返回空，第三种也返回空。

**隐藏向量，只留文本块。** `hide_vectors=True` 让响应不带向量，省传输；代价是调用方拿不到命中块的向量，无法在客户端做二次打分或可解释性分析，只能信任集群的 `_score`。

**简化格式是唯一公开路径。** `format_ordered_docs_preserving` 支持多高亮，但 `search` 不传 `simplified_format`，客户端永远只有一条高亮。好处是返回形状稳定；代价是"一个文档在多个字段命中"的证据被压缩成最好块一条，用户看不到其它命中字段。

## 边界与常见误解

1. **`limit=200` 在 NEURAL 下抛 `ValueError`**。入口 500 放行，内层 `MAX_VECTOR_SEARCH_RESULT_COUNT=100` 拒绝；LEXICAL 分支没有这道闸门，同样的 limit 能正常发出。两种异常类型也不同（入口 `MarqoError`、内层 `ValueError`）。

2. **查询文本也切块，但只用第一段**。`text_processor.split_text(text)[0]` 用默认切块参数，与建索引时从 `neural_settings` 读的配置不同——这不是对齐的两条路径。

3. **knn 字段名带 `__chunks.` 前缀**。向量列在 `__chunks.properties` 下，所以键是 `__chunks.__vector_title`，而不是裸的 `__vector_title`。`get_vector_properties()` 也要先下钻一层才能筛出来。

4. **空 body 不发请求**。`if not body: return {"hits": []}` 在 `_msearch` 之前。索引有元数据但没有任何向量字段时，调用方拿到空结果而不是集群错误。

5. **每个字段各自取 500 个候选**。`k=500` 是函数内部默认参数，`search` 不传；它控制每个向量字段向集群要多少候选，与最终 `result_count` 是两回事。

6. **`__field_name` 不参与向量分支的过滤**。词法检索用 `must_not exists __field_name` 排除块，向量分支靠"只在 `__chunks` 里做 nested 检索"达到同样目的。两种机制不要混用。

7. **`_highlights` 与 `_score` 永远来自同一个块**。简化格式取 `d["chunks"][0]` 的 `_source` 与 `_score`，排序已保证它是分数最高的块；想看别的命中块，公开路径拿不到。

8. **`simplified_format=False` 走不到**。函数支持保留格式，`search` 入口不传这个开关，所以客户端永远走简化格式。直接调底层函数才能切换到多高亮输出。

9. **严格字段校验不在公开路径上**。`raise_on_searchable_attribs` 默认 False 且入口不暴露，未知字段被交集静默丢弃，不会抛 `MarqoError("Searchable attribute ... not found in index.")`。

10. **`verbose` 只打印不改结果**。两处打印分别作用于请求体（截断向量到前 5 维）与排序结果，不影响发给集群的内容，也不影响返回给调用方的字典。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：`_vector_text_search`（查询向量化、查询体组装、归并排序与输出）、`search`（入口分发与参数传递）。
- `src/marqo/neural_search/utils.py`：`dicts_to_jsonl`（JSONL 序列化）、`generate_vector_name`（客户字段名→向量名）。
- `src/marqo/neural_search/enums.py`：`NeuralField`（`chunks`、`field_name`、`field_content`、`vector_prefix`）、`SearchMethod`。
- `src/marqo/neural_search/models/index_info.py`：`IndexInfo`、`get_vector_properties`（从 `__chunks.properties` 筛向量字段）。
- `src/marqo/neural_search/validation.py`：`validate_searchable_vector_props`（严格模式下的字段子集校验）。
- `src/marqo/neural_search/constants.py`：`MAX_VECTOR_SEARCH_RESULT_COUNT = 100`。
- `src/marqo/processing/text.py`：`split_text`（查询文本的默认切块）。
- `src/marqo/s2_inference/s2_inference.py`：`vectorise`（模型加载与编码）。

## 参考

- [OpenSearch k-NN 插件文档](https://opensearch.org/docs/latest/search-plugins/knn/index/)
- [OpenSearch nested query 文档](https://opensearch.org/docs/latest/query-dsl/joining/nested/)
- [OpenSearch msearch 接口文档](https://opensearch.org/docs/latest/search-plugins/multi-search/)

## 与主核 / AI 的关系

这条链把"检索代理"这个角色写得非常具体：客户端进程里没有倒排表、没有 HNSW 图、没有打分器，它只负责把用户的自然语言翻译成一段结构化的集群请求，再把集群的多份响应整理成一个统一形状。真正的近邻计算发生在 OpenSearch 的 knn/nmslib 引擎里，真正的模型推理发生在 `s2_inference` 里——marqo 站在两者之间，靠 `__vector_` 命名约定把三处（映射、查询、结果）对齐。对 AI 工程而言，这里有两条值得记住的经验。

其一，命令协议与数据协议可以共用一种序列化格式。`_msearch` 与 `_bulk` 都用 `dicts_to_jsonl` 的"两行一组"布局，读写两端各写一次解释逻辑，代码量小且容易核对。代价是格式错误会让整批失败，没有局部重试——这是简单协议换来的脆弱点。

其二，请求侧的参数大多来自元数据而不是用户。`model_name`、`normalize_embeddings`、向量字段集合都取自 `IndexInfo`，用户只能在有限范围内指定字段名与条数。好处是不会出现"查询用 A 模型、索引用 B 模型"的静默错误；代价是缓存一旦陈旧，查询就会漏字段，而源码把这种行为明写成已知现象。agent 系统做检索工具时，这类"元数据驱动"的设计值得借鉴，但必须同时给出缓存新鲜度的可观测信号，否则模型无法判断空结果是数据问题还是元数据问题。
