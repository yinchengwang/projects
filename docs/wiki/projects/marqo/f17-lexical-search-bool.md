---
project: marqo
feature: lexical-search-bool
title: _lexical_search 的 bool 查询与块文档排除
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [_lexical_search, _clean_doc, search]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField, SearchMethod]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_text_properties]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_index_info, get_cache]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_field_name]
  - path: src/marqo/neural_search/constants.py
    symbols: [ILLEGAL_CUSTOMER_FIELD_NAME_CHARS]
---

# _lexical_search 的 bool 查询与块文档排除

## 先讲个场景

你在一个已经写好文档的索引上切换检索方式：`index.search("wireless headphones", search_method="LEXICAL", limit=5)`。你预期的是五篇标题或正文里真的出现这几个词的父文档，可如果不加任何约束，OpenSearch 返回的可能是一堆看起来眼熟、却没有完整字段的"碎片"——它们其实是写入阶段被切出来的块，而不是你当初丢进去的那篇文档。marqo 把父文档和这些块放在同一个索引里，靠的正是一个只有一条 `must_not` 的 bool 查询：凡是把 `__field_name` 这个字段名带在身上的，统统排除。

一个真实开发场景是这样的：先用默认的 NEURAL 搜一遍，觉得语义结果太"发散"，于是把 `search_method` 切成 LEXICAL，想按关键词精确捞回几篇文档。表面只换了一个参数，实际上整条检索路径都变了——不再有查询向量化，不再有 nested knn，不再按块分数排序；取而代之的是对文本字段逐条 `match`，再用一条 `must_not exists` 把写入阶段生成的块全部剔除。如果不知道这条路径的存在，看到返回体里既没有 `_highlights` 内容、又只有父文档没有块，很容易怀疑结果被截断了。

更让人意外的是字段选择。`searchable_attributes` 不传时，系统会拿缓存里登记的全部文本字段去 `match`；传了某个字段名时，它先与缓存里的文本字段求一次交集，但真正发给集群的 `should` 数组用的还是你传进来的原始列表——交集只用来判断"有没有未知字段"，而不是用来裁剪查询。默认宽松模式下，一个拼错的字段名不会抛错，它只是出现在一条永远匹配不到东西的 `match` 里。这一页就把这条词法检索路径从参数校验、字段选择、bool  body 拼装，一直讲到命中项怎么被清理成调用方看到的样子。

## 一句话职责

`_lexical_search` 是 NEURAL 之外的另一条检索分支：校验查询文本、决定要对哪些文本字段做 `match`、拼出一条带 `must_not exists __field_name` 的 bool 查询走 `_search` 接口，再把每条命中清理掉内部字段、按需补 `_id` 和 `_score`、挂上空的高亮列表返回。它把"搜什么字段"与"返回什么形态"两件事分开处理：前者由缓存里的文本字段与用户列表共同决定，后者由 `return_doc_ids` 与固定的空高亮决定。整条路径不碰向量、不算距离、不取高亮块，只做词面上的存在性匹配，然后把父文档的干净副本交还给调用方，是一条完全独立于向量分支的轻量检索通道。

## 机制是什么

### 它处在分发链的末端

`search` 入口把 `search_method.upper()` 归一后，命中 `SearchMethod.LEXICAL` 就调用 `_lexical_search`，并把 `config`、`index_name`、查询文本 `text`、结果条数 `result_count`、`return_doc_ids` 与 `searchable_attributes` 原样传进来。这个函数不接受 `num_highlights`，也不接受向量检索那套 `k` / `hide_vectors` / `simplified_format` 参数；它的 docstring 里残留着 `number_of_highlights` 的说明，但函数签名里早就没有这个形参。换句话说，词法分支的高亮输出是写死的空列表，用户传多少 `num_highlights` 都影响不到它。它也不做条数上界检查——向量分支那条 100 的上限只属于 `_vector_text_search`，词法分支把 `result_count` 直接当成请求体的 `size`。

`_lexical_search` 的签名是 `(config, index_name, text, result_count=3, return_doc_ids=False, searchable_attributes=None, raise_for_searchable_attributes=False)`。最后一个参数是内部开关，`search` 入口并不暴露它，所以从客户端走过来时它恒为默认值 `False`。docstring 明确写着：这个函数不该被客户端直接调用，`search` 才负责缓存同步——但代码本身并不阻止直接调用。

### 第一道校验只看文本类型

函数开头 `if not isinstance(text, str)` 抛 `MarqoError`，错误消息里带上实际类型与文本值。这是这一层唯一的入参校验：字段名合法性已经在 `search` 入口由 `validate_field_name` 逐个查过，条数上界也在入口过了 500 的闸门。这里不检查 `result_count`、不检查 `searchable_attributes` 的元素类型——如果绕过入口直接调用，这两个参数可以带着脏值走到请求体里。

### 字段选择：一条交集、两个用途

`searchable_attributes is not None` 时分两件事做。第一件是算交集：`cached_fields_to_search = [field for field in get_index_info(...).get_text_properties() if field in searchable_attributes]`。这里迭代的是缓存里的文本字段名，只保留同时出现在用户列表里的那些。`get_text_properties()` 来自 `IndexInfo`，它把 `properties` 里不以 `__vector_` 开头、且不撞 `NeuralField` 保护名的顶层字段挑出来——也就是客户写入时的那些普通文本字段。

第二件是拿交集长度做校验：`if raise_for_searchable_attributes and len(cached_fields_to_search) < len(searchable_attributes)` 时抛错，错误消息把已知的缓存字段键和用户给的列表都列出来。注意这条只在内部开关打开时生效；默认关闭时直接进入 `else` 分支，把 `fields_to_search` 设成用户传进来的原始列表。所以"字段未知"在默认路径下不会变成错误，也不会因为交集变小而少发 `match`——它只是发了一条对不存在的字段做匹配的条件，自然没有命中。`searchable_attributes is None` 时则完全不需要交集，`fields_to_search` 直接取 `get_text_properties()` 返回的整个字典，迭代它的键就是全部文本字段。

### bool 查询的两段结构

请求体是一个 `_search`：

```python
{
    "query": {
        "bool": {
            "should": [
                {"match": {field: text}}
                for field in fields_to_search
            ],
            "must_not": [
                {"exists": {"field": NeuralField.field_name}}
            ]
        }
    },
    "size": result_count,
}
```

`should` 是"任一字段命中即可"的或关系：每个待查字段生成一条 `{"match": {字段名: 查询文本}}`。`must_not` 只有一条存在性判断，针对 `NeuralField.field_name`（常量值 `__field_name`）。`size` 直接取 `result_count`，没有 100 的内层上限。请求通过 `HttpRequests(config).get(path=f"{index_name}/_search", body=...)` 发出——这是 GET 带 body 的用法，与 `_vector_text_search` 的 `_msearch` 走同一个 `send_request` 传输层。

### 命中项怎么变成结果

遍历 `search_res['hits']['hits']`，每条先 `_clean_doc(doc["_source"].copy())`：这个函数删掉 `__doc_chunk_relation`、`__chunk_ids`、`__chunks` 三个内部字段，客户字段原样保留。`return_doc_ids` 为真时再补 `_id` 与 `_score`（都取集群命中项的值），最后每条都拼上 `"_highlights": []`，并按 `res_list[:result_count]` 截断。这个空高亮列表正是 `search` 入口在 `highlights=False` 时 `del hit["_highlights"]` 要删的东西——词法检索的高亮永远是空列表，关不关高亮对它的内容没有影响。

<figure class="wiki-viz" data-viz="marqo-lexical-bool-struct" data-kind="struct-layout" data-title="bool 查询里 should 数组与 must_not 存在性条件"></figure>

## 数据结构长什么样

### 一张 bool 查询体的字段清单

把 `_lexical_search` 拼出来的 body 摊开看，它不是一条扁平的条件树，而是三层嵌套：最外层是请求信封（`query` 与 `size`），中间层是 `bool` 的两个数组键，最内层是每条具体的叶子条件。下表按层级列出每个键的来源与取值：

| 层级 | 键 | 值 | 谁决定 |
|---|---|---|---|
| 外层 | `query` | 内层 bool 对象 | 固定写法 |
| 外层 | `size` | `result_count` | 调用方传入 |
| bool | `should` | `match` 字典的数组 | `fields_to_search` 的长度与内容 |
| bool | `must_not` | 单条 `exists` | 固定针对 `__field_name` |
| 叶子 | `match` | `{字段: text}` | 字段名来自字段选择，text 原样 |
| 叶子 | `exists.field` | `__field_name` | `NeuralField.field_name` 常量 |

`should` 数组的长度等于字段选择的结果长度：不指定 `searchable_attributes` 时是缓存里全部文本字段，指定时是你传进来的列表长度（哪怕里面有缓存里没有的名字）。这与向量分支每个字段占两行 JSONL 的排布完全不同——词法分支只有一条普通查询体，没有 `index` 指令行。

### 两类文档的区分标记

`NeuralField` 是 `enums.py` 里的一组类属性常量，值与含义如下：

- `field_name = "__field_name"`——写块时挂在每个块上的来源字段名，也是 `must_not exists` 针对的目标。
- `field_content = "__field_content"`——块里的文本片段。
- `vector_prefix = "__vector_"`——向量字段名的前缀，词法检索不用。
- `chunks = "__chunks"`——父文档里装块数组的字段。
- `doc_chunk_relation = "__doc_chunk_relation"` 与 `chunk_ids = "__chunk_ids"`——内部关联字段，命中后被 `_clean_doc` 删掉。
- `output_highlights = "_highlights"` 与 `output_score = "_score"`——输出键，词法分支给前者塞空列表。

写文档时，`add_documents` 为每个字段切出的每块构造一个字典，里面带着 `utils.generate_vector_name(field)` 的向量、`NeuralField.field_content` 的文本和 `NeuralField.field_name` 的来源字段名，然后把整个块数组挂到父文档的 `__chunks` 上。父文档本身的顶层键是客户字段与 `_id`，并没有 `__field_name`。这就是 `must_not exists __field_name` 能把两类文档分开的依据：有这个标记的是块，没有的是父文档。

<figure class="wiki-viz" data-viz="marqo-lexical-field-branch" data-kind="flow-chart" data-title="searchable_attributes 为空与给定时选字段的分叉"></figure>

### 字段名的合法性与常量表

入口 `search` 对每个 `searchable_attributes` 调 `validation.validate_field_name`：字段名必须是非空字符串，不能以 `__vector_` 或 `__chunks` 开头，不能含 `ILLEGAL_CUSTOMER_FIELD_NAME_CHARS`（`.`、`/`、换行），也不能等于 `NeuralField` 的任一属性常量值。`__field_name` 正在这张保护名单里，因此用户没法直接指定它当检索字段。这道校验只保名字合法，不保字段存在——"存在不存在"要靠后面与缓存文本字段的交集（严格模式下）或干脆不查（宽松模式下）来体现。

### 缓存侧的形状

`get_index_info(config, index_name)` 从 `index_meta_cache` 的进程内字典里取 `IndexInfo`，未命中时由 `backend.get_index_info` 拉集群映射写回。它是 `NamedTuple`，三个字段：`model_name`、`properties`、`neural_settings`。`get_text_properties()` 只从顶层 `properties` 里筛，条件是键不以 `__vector_` 开头且不是 `NeuralField` 的保护值；`get_vector_properties()` 则往下钻到 `__chunks.properties` 里筛 `__vector_` 前缀。词法检索用前者，所以它面对的是顶层客户字段，与块里的向量列不在一个层级。

## 怎么实现的

### 从入口到函数体的完整调用

`Index.search` 把 `q` 改名 `text`、`limit` 改名 `result_count`、固定 `return_doc_ids=True`，转给 `neural_search.search`。后者起后台刷新线程后按方法分发，LEXICAL 分支调用 `_lexical_search`，传六个参数：`config`、`index_name`、`text`、`result_count`、`return_doc_ids`、`searchable_attributes`。它没传 `raise_for_searchable_attributes`，所以内部开关恒为 `False`；没传 `num_highlights`，因为函数根本没有这个参数。这两点决定了客户端实际走的是宽松字段模式和空高亮模式。

### 文本类型校验的实现

`if not isinstance(text, str): raise MarqoError(...)`。异常串用 f-string 拼出类型与文本本身，例如传入整数时会显示 `text arg is of type <class 'int'>`。注意 `str` 的子类能通过校验；`None` 会在这里被拒，不会等到拼 `match` 时才出错。这是函数体内唯一的显式校验，其余参数都以"进了函数就认为合法"的方式使用。

### 交集计算的推导方向

`cached_fields_to_search` 的列表推导以 `get_text_properties()` 的结果为迭代对象，写 `if field in searchable_attributes`。这里隐含一个小细节：`searchable_attributes` 若是生成器，`in` 判断会消耗它，后面的 `fields_to_search = searchable_attributes` 就拿到一个已耗尽的迭代器。入口并没有把用户列表转成集合，所以正确用法是传列表或元组。严格模式下，交集长度小于用户列表长度就抛错，错误消息里的 `Known attributes` 取的是 `get_text_properties().keys()`，而 `Searchable attributes` 是原始列表。

### 严格模式与宽松模式的两条路

`raise_for_searchable_attributes` 为 `True` 且交集变短时抛 `MarqoError`；否则进入 `else`，`fields_to_search = searchable_attributes`。这意味着严格模式只用来"发现未知字段"，并不把已知的合法字段挑出来发给集群——它要么全盘接受用户列表，要么直接报错。宽松模式下即使一个字段都不在缓存里，`should` 数组照样按用户列表长度生成，只是每条都匹配不到文档，最终返回空 hits。这与模块顶部注释里"词法检索搜单个未缓存字段仍能命中、搜全部字段结果差"的描述一致：搜单个字段时直接把那个字段名发出去，集群里真有这个字段就能命中，不依赖缓存。

### 不指定字段时的全量路径

`fields_to_search = get_text_properties()` 得到一个字典，`for field in fields_to_search` 迭代的是键。这些键来自缓存映射的顶层客户字段，不包括 `__chunks`、`__vector_*` 和保护名。因此"搜全部字段"实际上只搜缓存已知的文本字段——刚加进集群但缓存还没刷新的字段不在这个集合里，这就是模块 docstring 把"首次搜索新字段结果差"列为已知现象的原因。后台刷新线程不 join，本次查询用的是刷新前的快照。

### 请求体的拼装与传输

`should` 用列表推导逐字段生成 `{"match": {field: text}}`，`must_not` 固定一条 `{"exists": {"field": NeuralField.field_name}}`。整个 body 交给 `HttpRequests(config).get(path=f"{index_name}/_search", body=...)`。`send_request` 对 dict 类型的 body 做 `json.dumps` 并补 `application/json`；GET 带 body 在这里是正常用法（向量分支的 `_msearch` 也一样）。`size` 放在 body 顶层而不是 `query` 里，与 OpenSearch 的搜索请求格式对齐。

### 命中清理的两步

第一步 `_clean_doc(doc["_source"].copy())` 用浅拷贝，删三个内部键后返回。第二步按 `return_doc_ids` 补 `_id` 与 `_score`，然后 `res_list.append({**just_doc, "_highlights": []})` 把文档字段与空高亮合成一条命中。这里的 `{**just_doc, ...}` 是新字典，不改动 `_clean_doc` 的返回值。截断用 `res_list[:result_count]`，而请求体里已经发了 `size=result_count`，所以正常情况下截断不会真的砍掉东西——它是防御性的二次保险。

### 与入口高亮开关的配合

`search` 在分支返回后执行 `if not highlights: for hit in search_result["hits"]: del hit["_highlights"]`。词法分支每条命中都有这个键，所以删除不会抛 `KeyError`；向量分支的简化格式同样有这个键。两条分支在返回给入口时的形状因此是对齐的：都是 `{"hits": [文档字段 + _highlights + 可选 _id/_score]}`。入口再往上加 `processingTimeMs`、`query`、`limit`，调用方看到的结构与检索方式无关。

## 一次操作里数据怎么变

假设索引 `products` 里已经写入过一批文档，每篇有 `title` 与 `description` 两个文本字段，缓存 `index_info_cache["products"]` 里登记着它们。用户调用 `index.search("wireless headphones", search_method="LEXICAL", limit=5, searchable_attributes=["title"])`，`Index.search` 固定 `return_doc_ids=True` 转给 `search`。

`search` 判 `limit=5` 在 0–500 之间，起后台刷新线程，分到 LEXICAL 分支。`_lexical_search` 先确认 `text` 是字符串；`searchable_attributes` 不为 None，于是用 `get_text_properties()` 的键 `["title", "description"]` 与用户列表 `["title"]` 求交，得到 `["title"]`。因为 `raise_for_searchable_attributes` 默认为 False，跳过严格模式的长度比较，`fields_to_search` 被设成原始列表 `["title"]`。

请求体变成一条 `bool`：`should` 里只有 `{"match": {"title": "wireless headphones"}}`，`must_not` 里是 `{"exists": {"field": "__field_name"}}`，`size=5`。集群返回若干命中项，其中既有父文档也有误入结果集的块。循环逐条 `_clean_doc`：父文档的 `_source` 里是客户字段加 `__chunks`，`__chunks` 被删掉，剩下的标题与描述原样保留；因为 `return_doc_ids=True`，再补上 `_id` 与 `_score`；最后挂 `_highlights: []`。

再看两个变化。若用户传的是未缓存字段 `["tag"]`，交集为空，但宽松模式下 `fields_to_search` 仍是 `["tag"]`，请求体会对 `tag` 做 `match`——集群里若真有这个字段就能命中，这就是"搜单个未缓存字段仍有效"。若把 `searchable_attributes` 整个省略，`fields_to_search` 变成 `get_text_properties()` 的字典，请求体对 `title` 和 `description` 各发一条 `match`，任一命中即可；但刚加的 `tag` 不在缓存里，这次搜全部字段就漏掉它。

最后看高亮。`highlights=True`（默认）时，入口不删 `_highlights`，调用方拿到的是一条空列表；`highlights=False` 时入口把键删掉，两种情况下检索过程完全一样——词法分支从来不取高亮块，省下的只是返回体里的一个空键。

把这条路径和 NEURAL 分支并排看，差异会更清楚。NEURAL 把查询文本先切块再向量化，对每个向量字段发一条 nested knn，按最高块分数排序，最后用最好块组装 `_highlights`；LEXICAL 则把查询文本原样塞进每个字段的 `match`，只发一条 bool 查询，按集群的 `_score` 排序，`_highlights` 恒为空。两条分支返回给入口的字典形状刻意保持一致，但"一条命中为什么命中"这件事，词法分支几乎不提供证据：没有高亮片段，也没有哪个字段命中的标记，只有一个 `_score`。这决定了词法检索更适合"我知道要找什么词、只要把那几篇文档捞回来"的场景，而不适合需要向用户解释命中理由的排序界面。

<figure class="wiki-viz" data-viz="marqo-lexical-parent-exclude-trace" data-kind="trace-path" data-title="一条命中文档从块到被排除的轨迹"></figure>

## 关键取舍

**用存在性条件区分父文档与块，而不是分两个索引。** 好处是写入只需一个 bulk 流、映射只需一套；代价是每次词法查询都得挂一条 `must_not exists __field_name`，而且这条条件依赖写入端始终按约定给块打标记——标记规则写在 `add_documents` 里，查询规则写在 `_lexical_search` 里，两处靠一个字符串常量对齐，没有编译期或运行时的强制校验。

**字段交集只用于校验，不用于裁剪。** 严格模式发现未知字段就抛错，宽松模式干脆把用户列表原样发出去。好处是搜单个未缓存字段仍能命中集群真实数据；代价是搜"全部字段"时完全依赖缓存快照，新字段在后台刷新跑完之前会漏掉，而用户得不到任何提示。

**高亮恒为空列表。** 词法分支不构造高亮内容，只给每条命中塞一个空键，让返回形状与向量分支对齐。好处是入口的 `del hit["_highlights"]` 可以无差别处理两条分支；代价是词法检索结果里没有任何"为什么命中"的证据，只有 `_score`。

**条数不做内层约束。** `result_count` 直接当 `size` 发出，没有向量分支那道 100 上限。同一个 `limit=200` 在 NEURAL 下被拒、在 LEXICAL 下正常返回，这个错配是两条分支各自演进的结果，不是有意设计。

## 边界与常见误解

1. **`searchable_attributes` 的"交集"不是最终查询字段**。`cached_fields_to_search` 只用于严格模式的长度比较；宽松模式下 `fields_to_search` 用的是用户原始列表，未知字段照样进 `should`。

2. **未缓存字段在词法检索下不一定搜不到**。模块注释明确区分：搜单个未缓存字段能命中（字段名直接发给集群），搜全部字段才会漏掉（因为全部字段来自缓存）。这与向量分支"搜单个未缓存字段直接返回空"不同。

3. **`must_not exists __field_name` 针对的是写入时的块标记**。父文档顶层没有这个字段，块里有。若写入端改了标记常量而查询端没改，这条条件会静默失效——两边靠 `NeuralField.field_name` 这一个字符串对齐。

4. **`num_highlights` 对词法分支无效**。函数签名里没有这个参数（docstring 里还留着旧说明），高亮恒为空列表，入口传多少都不会变。

5. **`searchable_attributes` 传生成器有隐患**。交集推导的 `in` 判断会消耗生成器，随后 `fields_to_search = searchable_attributes` 拿到的是耗尽的对象，可能导致空 `should`。传列表或元组才安全。

6. **`result_count` 只被入口管**。函数本身不检查条数，绕过 `search` 直接调用时负数或超大值会原样进 `size`，由集群决定怎么回应。

7. **`_highlights` 一定是空列表而不是缺失**。入口 `highlights=False` 用 `del` 删除它，若某条命中被手工构造得没有这个键会抛 `KeyError`。

8. **`_lexical_search` 没有兜底建索引逻辑**。缓存未命中时 `get_index_info` 会拉集群映射，索引不存在就抛错；这与写入路径在 404 时自动建索引的兜底不同。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：`_lexical_search`、`_clean_doc`、`search`（分发与入口校验）。
- `src/marqo/neural_search/enums.py`：`NeuralField`（`field_name`、`chunks`、保护名与输出键）、`SearchMethod`。
- `src/marqo/neural_search/models/index_info.py`：`IndexInfo`、`get_text_properties`（词法分支的字段来源）。
- `src/marqo/neural_search/index_meta_cache.py`：`get_index_info`、`get_cache`（缓存命中与补拉）。
- `src/marqo/neural_search/validation.py`：`validate_field_name`（字段名合法性，含保护名表）。
- `src/marqo/neural_search/constants.py`：`ILLEGAL_CUSTOMER_FIELD_NAME_CHARS`（非法字符集合）。

## 参考

- [OpenSearch bool query 文档](https://opensearch.org/docs/latest/query-dsl/compound/bool/)
- [Marqo 搜索 API 参考](https://docs.marqo.com/reference/api/search.html)

## 与主核 / AI 的关系

词法检索这条分支把一个检索系统里最容易含糊的两件事写得很直白：**结果粒度由查询条件决定，字段来源由元数据缓存决定**。`must_not exists __field_name` 用一条存在性判断把"父文档"和"派生块"分开，等价于主核里"可见行"与"内部存储项"的区分——但主核靠事务与目录约束保证派生项不会泄漏，marqo 靠的是两个函数之间一个字符串常量的约定。对 AI 应用而言，这里给了一个可借鉴的提醒：当同一份存储里混着面向用户的实体和面向检索的派生块时，必须在查询侧显式过滤，而且这个过滤条件要有单一来源，否则写入端改一处、查询端忘了改，结果就是静默的错误命中。

字段选择的"交集只校验、不裁剪"则给出了另一种取舍视角：让查询直接相信用户给的字段名，可以把缓存新鲜度问题局部化到"搜全部字段"这个场景；代价是调用方得不到未知字段的诊断。agent 系统里做检索工具时，这类默认值要写进工具描述——否则模型会以为"指定字段"等于"只在已知字段里搜"，遇到空结果时无法判断是数据没有还是字段没缓存。
