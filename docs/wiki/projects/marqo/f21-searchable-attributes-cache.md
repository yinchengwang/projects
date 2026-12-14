---
project: marqo
feature: searchable-attributes-cache
title: searchable_attributes 与缓存不一致的已知行为
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [search, _lexical_search, _vector_text_search]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_searchable_vector_props, validate_field_name]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_index_info, get_cache, refresh_index]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_text_properties, get_vector_properties]
  - path: src/marqo/neural_search/utils.py
    symbols: [generate_vector_name]
---

# searchable_attributes 与缓存不一致的已知行为

## 先讲个场景

一个用户往索引里加了新字段 `brand new field`，另一个用户的客户端还持有旧缓存——缓存里没有这个字段。两个客户端连的是同一个集群。旧客户端发起一次搜索，指定 `searchable_attributes=["brand new field"]`：词法检索（LEXICAL）能搜到刚写进去的文档，向量检索（NEURAL）却返回空。等半秒再搜一次，向量检索突然又能搜到了。同一份数据、同一组参数，两条检索路径的结果截然不同，而且向量路径的结果还会随时间"自愈"。

这不是 bug 被隐藏了，而是被写进了源码注释。`neural_search.py` 的模块 docstring 专门有一段"Notes on search behaviour with caching and searchable attributes"，明说这个问题只在"第一次搜索"时出现——因为 `search()` 会在后台刷新索引缓存。注释把词法与向量各自在"搜未缓存字段"和"搜全部字段"两种情形下的行为列成四条：词法搜单个未缓存字段能拿最佳结果，搜全部字段结果变差；向量搜单个未缓存字段返回空，搜全部字段也变差。这一页就把这四条行为还原到代码：两条路径如何对待 `searchable_attributes`，后台刷新线程何时跑，严格开关 `raise_on_searchable_attribs` / `raise_for_searchable_attributes` 又在哪一步分叉。

## 一句话职责

描述 `searchable_attributes` 在客户端 `IndexInfo` 缓存尚未刷新时的已知不一致：词法检索直接用用户给的字段集（未缓存字段照样搜），向量检索把字段集与缓存的向量属性取交集（未缓存字段被剔除，导致 `body` 为空返回空结果）；缓存由 `search()` 起的后台线程刷新，因此这种不一致是暂时的。

## 机制是什么

### 缓存是客户端进程内的全局字典

`index_meta_cache.py` 顶部 `index_info_cache = dict()` 是一个模块级全局字典，把 `index_name` 映射到 `IndexInfo`。模块 docstring 自称 "band-aid solution，因为它在 Neural State 应用里引入了状态"。`get_index_info(config, index_name)` 先看缓存在不在：命中直接返回，未命中就调 `backend.get_index_info` 从集群拉一次并写回缓存；`refresh_index` 则从集群重新拉并覆盖缓存；`get_cache()` 返回这个字典本身。这个字典是进程内的，不同客户端进程各持一份——这就是"别人加字段、我还不知道"的根源。

### 搜索入口的同步补拉与后台刷新

`search()` 里有两步与缓存相关。第一步：`if index_name not in index_meta_cache.get_cache(): backend.get_index_info(config=config, index_name=index_name)`——索引名完全不在缓存时才同步拉一次，保证至少有个 `IndexInfo`。第二步：`cache_update_thread = threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name)); cache_update_thread.start()`——每次搜索都起一个后台线程刷新缓存，但**不 join**。这意味着刷新与本次检索并发进行：本次搜索用的是发起时缓存里的字段集，刷新结果要到下一次搜索才稳定可见。模块 docstring 说的"只在第一次搜索出现"正是这个时序：第一次搜索用旧缓存，后台线程在搜索期间把新字段补进缓存，第二次搜索就正常了。

### 两条检索路径的字段集处理

`search()` 按 `search_method.upper()` 分派：`NEURAL` 走 `_vector_text_search`，`LEXICAL` 走 `_lexical_search`，两者都收到同一个 `searchable_attributes`。但两者处理它的方式完全不同：

- `_lexical_search` 在 `searchable_attributes is not None` 时先算 `cached_fields_to_search = [field for field in ...get_text_properties() if field in searchable_attributes]`——这是缓存文本字段与用户字段的交集，但它**只用于严格开关的判断**。随后 `else: fields_to_search = searchable_attributes`——把用户给的字段集原样用。也就是说，未缓存字段照样进 bool 查询的 `should` 子句。
- `_vector_text_search` 在 `searchable_attributes is not None` 时，若非严格模式，先把字段名转成向量名 `{utils.generate_vector_name(field_name=attribute) for attribute in searchable_attributes}`，再 `vector_properties_to_search = searchable_attributes_as_vectors.intersection(index_info.get_vector_properties().keys())`——与缓存的向量属性取交集。未缓存字段被交集剔除。

这就是两条路径行为差异的全部原因：一个用原集合，一个用交集。

### 严格开关的两处分叉

两条路径各有一个严格开关，但参数名不同、默认值都是 `False`。词法路径是 `_lexical_search` 的 `raise_for_searchable_attributes`：当它为 `True` 且 `len(cached_fields_to_search) < len(searchable_attributes)`（交集比用户给的少），抛 `MarqoError("Detected unknown searchable_attributes:\n Known attributes: ... Searchable attributes: ...")`；为 `False` 时走 else，用原字段集。向量路径是 `_vector_text_search` 的 `raise_on_searchable_attribs`：为 `True` 时调 `validation.validate_searchable_vector_props(existing_vector_properties=index_info.get_vector_properties().keys(), subset_vector_properties=searchable_attributes)`，后者对每个 `subset_vec` 不在 `existing_vector_properties` 时抛 `MarqoError("Searchable attribute '...' not found in index.")`；为 `False` 时取交集。

注意：这两个严格开关都不是公开 `search()` 的参数——`search()` 调两条路径时没有传它们。所以默认公开路径下，词法走宽松（用原集合），向量走宽松（取交集）。严格开关只能通过直接调 `_lexical_search` / `_vector_text_search` 触发，测试 `test_lexical_search_non_existent_searchable_attrib` 就是绕过 `search()` 传 `raise_for_searchable_attributes=True` 来验证抛错。

### 为什么向量路径返回空而不是报错

向量路径取交集后，若交集为空，`for vector_field in vector_properties_to_search` 循环体一次都不执行，`body` 保持空列表。紧接着 `if not body: return {"hits": []}`——返回空结果，不抛错。这就是"搜未缓存字段返回空"的实现：不是检索失败，而是根本没构造查询体。模块注释说的"搜全部字段结果变差"则是另一面：当 `searchable_attributes=None` 时用 `index_info.get_vector_properties().keys()`——全部字段来自缓存，未缓存的新字段不在其中，所以搜全部字段也漏掉它，结果自然比预期差。

<figure class="wiki-viz" data-viz="marqo-sa-cache-behavior-matrix" data-kind="matrix-grid" data-title="词法与向量检索在未缓存字段上的行为矩阵"></figure>

## 数据结构长什么样

### 四种情形的行为矩阵

模块 docstring 列出的四条行为可整理成一张矩阵（行=检索方法，列=用户动作）：

| 检索方法 | 搜单个未缓存字段 | 搜全部字段（`searchable_attributes=None`） |
|---|---|---|
| LEXICAL（词法） | 返回最佳结果（该字段照样被搜） | 结果变差（未缓存字段不搜） |
| NEURAL（向量） | 返回空（交集为空，body 空） | 结果变差（字段集来自缓存，漏掉新字段） |

这张矩阵的每一格都能在代码里找到对应行：词法"搜单个未缓存字段"对应 `fields_to_search = searchable_attributes`；词法"搜全部字段"对应 `fields_to_search = ...get_text_properties()`；向量"搜单个未缓存字段"对应交集为空返回空；向量"搜全部字段"对应 `get_vector_properties().keys()` 来自缓存。矩阵对角之外没有对称关系——两条路径的差异来自数据模型，不是同一规则的两种写法。

### IndexInfo 的字段来源

`IndexInfo` 是 `NamedTuple`，三个字段：`model_name`（编码用的 ML 模型名）、`properties`（索引字段属性字典）、`neural_settings`。两个方法从 `properties` 里切出字段集：`get_text_properties()` 返回所有不以 `__vector_` 开头、且不在 `NeuralField.__dict__.values()` 里的字段（即客户文本字段）；`get_vector_properties()` 下钻 `properties[NeuralField.chunks]["properties"]`，返回其中名字以 `__vector_` 开头的字段（即块向量字段）。两条检索路径的"字段清单"都来自这两个方法，而它们读的是缓存里的 `IndexInfo`——不是集群的实时 mapping。

### 字段名到向量名的转换

`utils.generate_vector_name(field_name)` 返回 `F"{enums.NeuralField.vector_prefix}{field_name}"`，即 `__vector_` 加字段名。用户传的 `searchable_attributes=["brand new field"]` 在向量路径里先转成 `{"__vector_brand new field"}`，再与缓存的 `get_vector_properties().keys()` 取交集。缓存里若只有 `__vector_some field`，交集为空。词法路径不转名字——它直接拿用户字段名拼 `{"match": {field: text}}` 查询。

### 严格开关的错误信息差异

词法严格模式抛的是汇总式错误：`"Detected unknown searchable_attributes:\n Known attributes: <缓存文本字段 keys>,\n Searchable attributes: <用户字段>"`——一次性列出所有已知字段与用户字段，方便对照。向量严格模式抛的是逐字段错误：`"Searchable attribute '<去掉前缀的字段名>' not found in index."`——`validate_searchable_vector_props` 循环里第一个不在集合中的字段就抛。两者风格不同：一个适合排查"我该用哪些字段"，一个适合定位"哪个字段错了"。

### 后台刷新时序

`search()` 起线程时只传 `target=index_meta_cache.refresh_index, args=(config, index_name)`，线程体 `refresh_index` 调 `backend.get_index_info` 从集群拉最新 mapping 并覆盖 `index_info_cache[index_name]`。关键点：线程启动后 `search()` 立即继续往下走分派检索，不等待线程完成。所以一次搜索内部的字段集是"发起时的快照"，刷新发生在与之并发的另一个线程里。测试 `test_search_vectors_externally_created_field_attributes_cache_update` 用 `time.sleep(0.5)`（远程集群再 `sleep(3)`）等待后台线程完成后再搜，第二次才命中。

<figure class="wiki-viz" data-viz="marqo-sa-raise-branch-flow" data-kind="flow-chart" data-title="raise_on_searchable_attribs 为真时校验失败的分叉"></figure>

## 怎么实现的

### search 入口的准备动作

`search(config, index_name, text, result_count=3, highlights=True, return_doc_ids=False, search_method=NEURAL, searchable_attributes=None, verbose=0, num_highlights=3)` 先校验 `result_count` 在 0..500，再对 `searchable_attributes` 每个元素调 `validation.validate_field_name`（只检查字段名合法性，不检查是否存在）。然后处理缓存：索引名不在缓存就 `backend.get_index_info` 同步补拉；无论是否命中都起后台刷新线程。这两步之后才按 `search_method` 分派。

### 词法路径的宽松与严格

`_lexical_search` 的字段处理分三小步：若 `searchable_attributes is not None`，算 `cached_fields_to_search`（缓存文本字段 ∩ 用户字段）；若严格开关为真且交集更短，抛错；否则 `fields_to_search = searchable_attributes`（原集合）。若 `searchable_attributes is None`，`fields_to_search = ...get_text_properties()`（缓存全部文本字段）。随后把 `fields_to_search` 塞进 `{"bool": {"should": [{"match": {field: text}} for field in fields_to_search], "must_not": [{"exists": {"field": NeuralField.field_name}}]}}`。未缓存字段即使不在缓存里，也会出现在 `should` 里——OpenSearch 对不存在的字段做 match 不报错，只是不匹配，但字段真存在时就能命中。测试 `test_search_lexical_externally_created_field_attributes` 验证了这一点：未缓存新字段的词法检索直接返回 `_id=1234`。

### 向量路径的宽松与严格

`_vector_text_search` 的字段处理：若 `searchable_attributes is None`，用全部缓存向量属性；否则若严格开关为真，调 `validate_searchable_vector_props`（发现缺失即抛）；否则把用户字段转成向量名后与缓存向量属性取交集。交集用于构造 nested knn 查询体——每个向量字段一个查询。若交集为空，`body` 空，直接 `return {"hits": []}`。测试 `test_search_vectors_externally_created_field_attributes` 验证了首次返回空，`test_vector_search_searchable_attributes_non_existent` 是留空的 TODO。

### 缓存刷新的实际路径

`refresh_index` 的实现只有三行：`found_index_info = backend.get_index_info(config=config, index_name=index_name)`、`index_info_cache[index_name] = found_index_info`、`return found_index_info`。`backend.get_index_info` 从集群的 `_mapping` 反解出 `IndexInfo`（这条路径在 f09 已详述）。线程把它写回全局字典，下一次搜索的 `get_index_info` 就能读到新字段。这就是"暂时的不一致"的收尾动作——不是重试、不是回滚，只是等缓存追上集群。

### 严格开关为何不进公开 API

公开 `search()` 调 `_vector_text_search` 时传 `config/index_name/text/result_count/return_doc_ids/searchable_attributes/number_of_highlights`，没传 `raise_on_searchable_attribs`；调 `_lexical_search` 时也没传 `raise_for_searchable_attributes`。所以两个开关都保持默认 `False`，公开路径永远是宽松模式。这解释了一个反直觉现象：向量检索"搜不到新字段"时是静默返回空，而不是报错——因为它用的宽松分支把字段悄悄剔除了。想让缺失字段显式报错，只能直接调底层函数并打开开关。

### 模块注释的四条行为如何落地

注释行的用词很精确："Searching an existing but uncached field will return the best result (the uncached field will be searched)"——词法路径用原集合，字段确实进了查询；"Searching all fields will return a poor result (the uncached field won't be searched)"——`None` 分支用缓存字段集；"Vector search: searching an existing but uncached field will return no results"——交集为空返回空；"Searching all fields will return a poor result"——缓存字段集漏字段。四句话分别对应上面几节的代码分支，是理解这页的地图。

### 为什么词法与向量对缓存依赖不同

根源在数据模型：词法字段是父文档 `_source` 的普通文本字段，OpenSearch 的 match 查询按字段名直接查，客户端无需知道字段类型；向量字段是 `__chunks` 下的 `__vector_*` 数值字段，必须知道确切的向量字段名才能构造 nested knn（因为查询体要写 `__chunks.__vector_<字段>` 的路径）。所以词法可以"盲搜"用户给的字段，向量必须先从缓存反解出向量字段清单——这是两条路径对缓存依赖程度不同的结构性原因，不是随意的实现差异。

### 缓存条目何时算"存在"

`if index_name not in index_meta_cache.get_cache()` 判的是索引名这个键在不在，不是字段全不全。所以"索引在缓存里"只保证有一个 `IndexInfo` 对象，不保证它的 `properties` 是最新的。缓存命中后 `get_index_info` 直接返回，不会因字段陈旧而失效——这正是未缓存字段能造成差异的前提。理解这一点，才不会误以为"缓存里有这个索引"就等于"所有字段都能搜"。

<figure class="wiki-viz" data-viz="marqo-sa-cache-diff-state" data-kind="state-diff" data-title="缓存未命中前后查询字段集合的差异"></figure>

## 一次操作里数据怎么变

假设索引里已有字段 `some field`（向量名 `__vector_some field`），另一个进程写入了新字段 `brand new field`（集群里已有 `__vector_brand new field`），但旧客户端缓存里只有前者。用户调 `search(text="a line of text", searchable_attributes=["brand new field"], search_method=NEURAL)`。

`search()` 先确认索引名在缓存里（在），起后台刷新线程（线程尚未完成）。向量路径 `get_index_info` 拿到旧 `IndexInfo`，`get_vector_properties().keys()` 只有 `__vector_some field`。用户字段转成 `{"__vector_brand new field"}`，与缓存键取交集得到空集。循环不执行，`body=[]`，`if not body` 命中，返回 `{"hits": []}`。用户看到空结果。

后台线程此时完成：`refresh_index` 从集群拉回含新字段的 `IndexInfo`，覆盖 `index_info_cache[index]`。半秒后用户再搜同样参数，`get_vector_properties().keys()` 现在含 `__vector_brand new field`，交集非空，构造 nested knn 查询，返回命中文档 `d1`（`_id=1234`）。测试 `test_search_vectors_externally_created_field_attributes_cache_update` 记录了这个从空到命中的转变。

换成词法检索 `search_method=LEXICAL`，同样旧缓存、同样参数：`_lexical_search` 算 `cached_fields_to_search = []`（交集为空），但严格开关为 `False`，走 else `fields_to_search = ["brand new field"]`（原集合）。bool 查询的 `should` 里放 `{"match": {"brand new field": "a line of text"}}`，OpenSearch 在集群侧找到这个字段并命中，返回 `_id=1234`。缓存没刷新也照样搜到——测试 `test_search_lexical_externally_created_field_attributes` 连续两次搜索都命中，验证了词法路径对缓存刷新不敏感。

再看严格模式的例子。直接调 `_vector_text_search(..., raise_on_searchable_attribs=True, searchable_attributes=["brand new field"])`：`validate_searchable_vector_props` 遍历到 `__vector_brand new field` 不在缓存键里，抛 `MarqoError("Searchable attribute 'brand new field' not found in index.")`——不再静默返回空。直接调 `_lexical_search(..., raise_for_searchable_attributes=True, searchable_attributes=["never existed field hehehehe"])`：交集为空且严格开关为真，抛 `MarqoError("Detected unknown searchable_attributes: ...")`，测试 `test_lexical_search_non_existent_searchable_attrib` 断言错误里含 "unknown searchable_attributes"。两个开关把"暂时不一致"变成"立即报错"，但都不在公开 API 上。

最后看"搜全部字段"的退化：`searchable_attributes=None` 时，词法用 `get_text_properties()`、向量用 `get_vector_properties().keys()`，两者都来自旧缓存，新字段都不在清单里。词法 `should` 里没有新字段的 match，向量没有新字段的 knn——结果都比集群真实状态差。注释说"Searching all fields will return a poor result"就是这个意思：不是报错，也不是空，而是"少了本该命中的文档"。这种退化最难察觉，因为结果看起来完全正常。

为了把时序看得更完整，再补两个边界组合。其一，若用户完全不传 `searchable_attributes`（默认 `None`），`search()` 的逐字段 `validate_field_name` 循环直接跳过，缓存里有什么字段就搜什么字段——这是"搜全部"的常态，也是新字段最容易悄悄漏掉的场景。其二，若用户传的 `searchable_attributes` 里混入一个拼错的字段和一个正确但未缓存的字段，词法路径宽松模式下两者都进 `should`（ OpenSearch 对拼错字段不报错、不匹配），向量路径宽松模式下两者都被交集剔除、交集为空返回空；严格模式下词法汇总报错列出全部已知字段，向量逐字段报第一个缺失项。两个例子共同说明：差异的根因始终是"两条路径用不用缓存交集"，与字段数量、缓存陈旧程度无关。

## 关键取舍

**宽松默认优先可用性。** 公开路径不传严格开关，词法照搜、向量静默取交集。好处是不会因为缓存陈旧而抛异常打断用户；代价是向量路径的缺失字段被静默丢弃，用户看到空结果却不知道原因。

**两条路径能力不对等。** 词法能盲搜任意字段名，向量必须先从缓存反解向量字段。这是数据模型决定的——nested knn 需要确切字段名，match 不需要。代价是同一组参数在两条路径上行为不一致，且不一致只在缓存陈旧时暴露。

**后台刷新不 join。** `search()` 起线程后立刻继续，本次用旧快照，下次才用新缓存。好处是搜索不被刷新阻塞；代价是"第一次搜索结果不准"这个窗口客观存在——源码用注释承认它，而不是消除它。

**严格开关只给底层。** `raise_on_searchable_attribs` / `raise_for_searchable_attributes` 都在底层函数签名里，公开 API 不暴露。好处是公开接口简单；代价是想显式校验字段的用户无法从 `search()` 做到，必须绕过门面。

**错误信息风格不统一。** 词法给汇总列表，向量给逐字段提示。两者都指向同一个根因（缓存里没这个字段），但排障体验不同。

## 边界与常见误解

1. **不一致是暂时的，不是永久丢字段**。`search()` 每次都起后台刷新线程，缓存追上后第二次搜索就正常——测试用 `sleep(0.5)` 等待验证。

2. **向量返回空不是检索失败**。`if not body: return {"hits": []}`，交集为空时根本没构造查询体；不是 OpenSearch 返回空，而是客户端没发查询。

3. **词法用原集合、向量用交集**。同一个 `searchable_attributes`，两条路径处理方式不同：词法 `fields_to_search = searchable_attributes`，向量取与缓存向量属性的交集。

4. **严格开关不在公开 API**。`search()` 不传 `raise_on_searchable_attribs` / `raise_for_searchable_attributes`，默认宽松；想显式报错只能直接调底层函数。

5. **搜全部字段也会退化**。`searchable_attributes=None` 时字段集来自缓存，未缓存字段被漏掉，结果"变差"但不报错也不空——最隐蔽的一种不一致。

6. **两个严格开关名字不同**。词法叫 `raise_for_searchable_attributes`，向量叫 `raise_on_searchable_attribs`，都在底层函数签名里；写错名字不会报错（Python 会当未知参数抛 `TypeError`），但容易混淆。

7. **后台线程不 join**。刷新与检索并发，本次搜索用的是发起时的缓存快照，刷新结果下次才可见。

8. **validate_field_name 只验合法性不验存在**。`search()` 对每个 `searchable_attributes` 调它，只挡保留前缀与非法字符，不检查字段在不在索引里——存在性检查交给缓存交集或严格开关。

9. **缓存是进程内全局字典**。不同客户端进程各持一份，所以"别人加字段"才会造成某一个客户端的缓存陈旧——这是分布式场景下的一致性问题，被客户端缓存放大。

10. **错误信息风格不同**。词法严格模式列全部已知字段与用户字段，向量严格模式逐字段提示第一个缺失项；两者根因相同但输出形态不同。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：模块 docstring（四条已知行为）、`search`（同步补拉与后台刷新线程、方法分派）、`_lexical_search`（原集合与严格开关）、`_vector_text_search`（交集与 `if not body`）。
- `src/marqo/neural_search/validation.py`：`validate_searchable_vector_props`（逐字段存在性校验）、`validate_field_name`（字段名合法性）。
- `src/marqo/neural_search/index_meta_cache.py`：`get_index_info`（缓存命中/补拉）、`get_cache`、`refresh_index`（后台刷新写回）。
- `src/marqo/neural_search/models/index_info.py`：`IndexInfo`、`get_text_properties`、`get_vector_properties`（两条路径的字段集来源）。
- `src/marqo/neural_search/utils.py`：`generate_vector_name`（字段名到 `__vector_` 名的转换）。

## 参考

- [OpenSearch nested query 与 inner_hits](https://opensearch.org/docs/latest/query-dsl/joining/nested/)
- [OpenSearch mapping 动态字段更新](https://opensearch.org/docs/latest/field-types/dynamic-mapping/)

## 与主核 / AI 的关系

这段行为是"客户端缓存一致性"的经典样本：主核用目录（`pg_class` / `pg_attribute`）作为单一事实源，DDL 与查询在同一事务视图下，不存在"别人加了列我还不知道"的窗口；marqo 把 `IndexInfo` 缓存在 Python 进程里，后台刷新不 join，于是同一集群、同一参数在不同客户端、不同时刻给出不同结果。源码用注释承认这是 "band-aid solution" 并把四条不一致行为写清楚——**声明一致性语义比假装没有更重要**，这一点值得主核借鉴：缓存的失效与刷新时机必须可解释。

对 AI 工程而言，这里有两个直接教训。其一，**"暂时不一致"必须有可观测的收尾信号**：agent 第一次搜到空结果时，如果不知道"后台正在刷新缓存"，可能错误地判定"这个字段不存在"并改写查询。marqo 只靠 `sleep` 和测试注释提示，公开 API 不给"缓存是否新鲜"的状态。其二，**静默降级比报错更危险**：向量路径取交集后返回空而不抛错，调用方很难区分"字段不存在"与"缓存未刷新"——而这两者的应对完全不同（前者要改参数，后者只要重试）。工具设计若面向 agent，最好把这类降级显式化（返回一条 reason 或抛可区分的异常），让模型知道"为什么空"，而不是只能猜。
