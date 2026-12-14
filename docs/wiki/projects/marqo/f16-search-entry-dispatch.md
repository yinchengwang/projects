---
project: marqo
feature: search-entry-dispatch
title: search 入口分发：校验、刷新线程与两条检索分支
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [search, _vector_text_search, _lexical_search, _clean_doc]
  - path: src/marqo/neural_search/enums.py
    symbols: [SearchMethod, NeuralField]
  - path: src/marqo/neural_search/constants.py
    symbols: [MAX_VECTOR_SEARCH_RESULT_COUNT]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_cache, get_index_info, refresh_index]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_field_name]
  - path: src/marqo/errors.py
    symbols: [MarqoError]
  - path: src/marqo/index.py
    symbols: [Index, search]
---

# search 分发：校验、刷新线程与两条检索分支

## 先讲个场景

你写下一行 `index.search("wireless headphones", limit=10)`，看起来只是一次普通查询。但在这行代码背后，marqo 的 `neural_search.search` 先要拦住非法的结果条数，再逐项校验你给的 `searchable_attributes` 字段名；如果发现索引元数据不在进程内缓存里，它得同步拉一次；接着它起一个后台线程去刷新缓存，同时主线程按 `search_method` 分到向量检索或词法检索；最后把耗时、查询串和 limit 拼回结果，按 `highlights` 开关决定是否删掉命中项里的 `_highlights`。

这些动作里藏着几处反直觉的地方。比如 `limit=200` 会通过外层 500 的上限校验，却在 NEURAL 分支的内层被 100 上限拒掉；再比如后台刷新线程从不 `join()`，本次查询很可能读的是刷新前的旧缓存；还有 `highlights=False` 只删返回字典里的 `_highlights` 键，集群侧该取的高亮块一个都没少取。这一页讲的不是某一种检索算法怎么算分，而是"一次 search 调用在进入具体算法之前和返回之后做了什么"：三道校验、一个不等待的刷新线程、两条互斥的分支、四个结果字段的回填，以及那处最容易踩坑的条数上限错配。

## 一句话职责

`search` 是检索入口的分发器：校验 `result_count` 与字段名，必要时同步补拉索引信息，起后台线程刷新缓存，按归一后的 `NEURAL`/`LEXICAL` 分派到对应函数，回填 `processingTimeMs`/`query`/`limit`，并按 `highlights` 删除高亮字段。

## 机制是什么

### 入口是一层薄薄的转发

用户实际调用的是 `Index.search(q, searchable_attributes=None, limit=10, search_method=SearchMethods.NEURAL, highlights=True)`。它不改任何参数语义，只是把 `q` 改名为 `text`、`limit` 改名为 `result_count`，并固定传 `return_doc_ids=True`，然后转给 `neural_search.search`。所以客户端拿到的 hit 里默认带 `_id`——即便用户没要求，这条路径也已经打开了。真正的所有分发逻辑都在 `neural_search.py` 的 `search` 函数里，它自己有一套默认值：`result_count=3`、`highlights=True`、`return_doc_ids=False`、`search_method=SearchMethod.NEURAL`、`num_highlights=3`。直接调底层函数与走 `Index.search` 的默认值并不完全一致，这是读源码时要留意的一处差异。

### 两道校验在计时之后、分发之前

`search` 开头先设 `MAX_RESULT_COUNT = 500`，紧接着判 `if result_count > 500 or result_count < 0: raise MarqoError("result count must be between 0 and 500!")`。注意 `t0 = datetime.datetime.now()` 放在这条校验**之后**——非法参数根本不会计时，也不会碰缓存。接下来 `if searchable_attributes is not None:` 对每个字段调 `validation.validate_field_name`。这个校验要求字段名是非空字符串、不以 `__vector_` 或 `__chunks` 开头、不含 `.` `/` 换行等非法字符，也不能撞上 protected 名。若字段不合法，异常在分发之前就抛出去，不会发出任何 HTTP 请求。

### 缓存未命中时同步补拉

`if index_name not in index_meta_cache.get_cache(): backend.get_index_info(config=config, index_name=index_name)`。这个分支是**同步**的：调用会一直等到集群返回索引映射并写进缓存。它保证后续 `_vector_text_search` 或 `_lexical_search` 调 `get_index_info` 时能拿到 IndexInfo。若索引不存在，`backend.get_index_info` 抛出的错误会直接冒泡——`search` 这里没有像 `add_documents` 那样的兜底建索引逻辑。

### 后台刷新线程不与主查询会合

补拉之后，函数构造 `cache_update_thread = threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 并 `start()`。它不 `join()`，也不设 daemon，因此主线程继续往下走检索，后台线程并行去 `backend.get_index_info` 并覆盖 `index_info_cache[index_name]`。这意味着：本次查询读到的是**刷新前**的 IndexInfo；如果另一个用户刚加了新字段，本次查询很可能还没看见它。模块顶部的注释也承认这一点——首次检索可能用到旧缓存，这是"缓存后台更新"设计固有的窗口。

### 两条分支与未知方法的拒绝

`search_method.upper()` 先把字符串归一成大写，再与 `SearchMethod.NEURAL`（值是 `"NEURAL"`）和 `SearchMethod.LEXICAL`（值是 `"LEXICAL"`）比较。命中 NEURAL 走 `_vector_text_search(..., number_of_highlights=num_highlights)`，命中 LEXICAL 走 `_lexical_search(...)`，两者都不传 num_highlights 之外的额外参数；剩下的任何取值都 `raise MarqoError(f"Search called with unknown search method: {search_method}")`。这里没有"未知方法当默认检索"的回退——写错枚举值会显式失败。

### 结果回填四件事

拿到 `search_result` 后，`time_taken = datetime.datetime.now() - t0` 算出整个分发加检索的耗时，`search_result["processingTimeMs"] = round(time_taken.total_seconds() * 1000)` 写回整数毫秒；`search_result["query"] = text` 回填原始查询串；`search_result["limit"] = result_count` 回填请求上限。这三件事对两条分支一视同仁——它们发生在分支合并之后、高亮处理之前。

### highlights 开关只做删除

`if not highlights: for hit in search_result["hits"]: del hit["_highlights"]`。这个循环只从返回结构里删键，不改查询、不省检索计算——向量检索依旧取回高亮块，词法检索也照样给每个命中项塞 `_highlights: []`。它省的是传输给调用方的字段，而不是集群侧的计算量。用 `del` 而不是 `pop` 也意味着如果某条 hit 没有这个键，会直接 `KeyError`。

### 内层还有一道更严的条数闸门

`_vector_text_search` 第一行校验 `if result_count < 0 or result_count > constants.MAX_VECTOR_SEARCH_RESULT_COUNT: raise ValueError(...)`，而 `constants.MAX_VECTOR_SEARCH_RESULT_COUNT = 100`。外层 `search` 的上限是 500，内层向量检索的上限是 100。因此 `index.search("x", limit=200)` 会通过外层校验，却在 NEURAL 分支的内层被 `ValueError` 拒绝。`_lexical_search` 没有这道内层检查，同样的 limit 在 LEXICAL 分支能正常走到 `_search` 请求（`size=result_count`）。这道错配是本页最值得记住的坑。

## 数据结构长什么样

### 一套参数、十个去向

`search(config, index_name, text, result_count=3, highlights=True, return_doc_ids=False, search_method=SearchMethod.NEURAL, searchable_attributes=None, verbose=0, num_highlights=3)` 这十个参数并非都参与检索本身：`config` 与 `index_name` 决定连哪个集群、查哪个索引；`text` 是查询串；`result_count` 既过外层闸门又传给内层；`highlights` 只在返回前用；`return_doc_ids` 决定 hit 里带不带 `_id`；`search_method` 决定走哪条分支；`searchable_attributes` 被两条分支按不同方式解释；`verbose` 只影响打印；`num_highlights` 只喂给 NEURAL 分支。理解每个参数的去向，是读懂后面每一步的前提。

### SearchMethod 的两个常量与归一比较

`src/marqo/neural_search/enums.py` 里的 `SearchMethod` 只有两个属性：`LEXICAL = "LEXICAL"`（注释写着 BM25/TF-IDF）和 `NEURAL = "NEURAL"`（注释写着 chunk_embeddings）。它们不是枚举类，只是装着类属性的普通类。`search` 用 `search_method.upper()` 把字符串归一成大写再与它们比较，因此小写 `"neural"` 能命中，`None` 会在 `.upper()` 处抛 `AttributeError`。分发顺序是 `if ... == SearchMethod.NEURAL` → `elif ... == SearchMethod.LEXICAL` → `else raise MarqoError(f"Search called with unknown search method: {search_method}")`。这里没有"未知方法当默认检索"的回退。

### 缓存字典与 IndexInfo

`index_meta_cache.index_info_cache` 是一个模块级字典，键是索引名，值是 `IndexInfo`。`get_cache()` 直接返回这个字典的引用；`get_index_info(config, index_name)` 命中即返回、未命中就调 `backend.get_index_info` 并写入；`refresh_index(config, index_name)` 无条件重新拉取并覆盖。后台线程用的就是 `refresh_index`。`IndexInfo` 携带 `model_name`、`properties` 与 `neural_settings`，并暴露 `get_text_properties()`（词法检索用）与 `get_vector_properties()`（向量检索用）。这三类方法决定了两条分支各自能查哪些字段。

### searchable_attributes 的两套解释

`_lexical_search` 拿到 `searchable_attributes` 后，先用 `get_index_info(...).get_text_properties()` 与用户列表求交集，得到 `cached_fields_to_search`；若 `raise_for_searchable_attributes` 为 True 且交集长度小于用户列表长度就抛错，否则直接用用户原始列表当 `fields_to_search`。默认 `False`，所以未缓存的字段会被静默忽略。`_vector_text_search` 则把字段名经 `utils.generate_vector_name` 变成 `__vector_<字段>`，再与 `get_vector_properties().keys()` 求交集；同样会丢弃缓存里没有的字段。两条分支都不把未知字段当错误——除非调用方显式打开各自内部的 raise 开关，而这不在 `search` 的公开参数里。

### NEURAL 分支的请求体

`_vector_text_search` 先用 `s2_inference.vectorise` 把查询文本向量化（`model_name=index_info.model_name`、`device=config.search_device`、`normalize_embeddings` 来自 `index_info.neural_settings['index_defaults']['normalize_embeddings']`）。然后对每个向量字段构造一条 nested 查询：`path=__chunks`，`inner_hits` 排除 `*__vector*`，`knn` 的向量字段名是 `__chunks.__vector_<字段>`，`k=500`（默认参数），`score_mode="max"`。多条查询拼成 `_msearch` 的 JSONL body。结果按 `inner_hits` 聚合，按 chunk 分数降序排；最终 `format_ordered_docs_simple` 只取每个 doc 的最高分 chunk，塞进 `_highlights` 字典和 `_score`，并按 `result_count` 截断。

### LEXICAL 分支的请求体

`_lexical_search` 构造的是 `_search` 请求：`query.bool.should` 是每个待查字段的 `{"match": {field: text}}`，`must_not` 用 `{"exists": {"field": "__field_name"}}` 排除块文档，`size=result_count`。命中项经 `_clean_doc` 清掉内部字段；`return_doc_ids=True` 时补上 `_id` 与 `_score`；最后每条都追加 `"_highlights": []`——这就是 `highlights=False` 时 `search` 要删的那个键。

### 返回字典的形状

两条分支都返回 `{"hits": [...]}` 形态的字典，`search` 再往上加 `processingTimeMs`、`query`、`limit`。NEURAL 的 hit 是清洗后的文档，带 `_highlights` 字典（字段名→块文本）与 `_score`；LEXICAL 的 hit 同样带 `_highlights`，但值是空列表。二者在 `search` 这一层被统一对待——`highlights=False` 的删除循环不区分分支，只要 hit 有 `_highlights` 键就删。

<figure class="wiki-viz" data-viz="marqo-search-method-flow" data-kind="flow-chart" data-title="NEURAL、LEXICAL 与未知方法的三条分叉"></figure>

## 怎么实现的

### 参数签名的完整清单

`search(config, index_name, text, result_count=3, highlights=True, return_doc_ids=False, search_method=SearchMethod.NEURAL, searchable_attributes=None, verbose=0, num_highlights=3)`。`verbose` 只影响两处打印：函数开头打印 `determined_search_method` 与查询串，以及两条分支内部对请求体和响应的 `pprint`。`num_highlights` 只在 NEURAL 分支用，通过 `number_of_highlights=num_highlights` 传给 `_vector_text_search`；LEXICAL 分支不接受这个参数。理解这十个参数各自的去向，是读懂后面每一步的前提。

### 第一道闸门：result_count 的取值区间

`MAX_RESULT_COUNT = 500` 是函数内的局部常量，不是模块常量。判定用 `result_count > MAX_RESULT_COUNT or result_count < 0`，因此 0 和 500 都合法，负数与大于 500 的数被拒。异常类型是 `MarqoError`，消息固定为 `"result count must be between 0 and 500!"`。这道判定发生在 `t0` 之前——非法 limit 不会留下任何计时副作用。注意它只检查上界，不做类型校验：传入非数字会在比较处抛 `TypeError`。

### 第二道闸门：字段名逐个校验

`if searchable_attributes is not None:` 后跟一个列表推导式 `[validation.validate_field_name(attribute) for attribute in searchable_attributes]`，结果被丢弃，只取其校验副作用。`validate_field_name` 会拒绝非字符串、空串、以 `__vector_` 或 `__chunks` 开头的字段、`ILLEGAL_CUSTOMER_FIELD_NAME_CHARS`（`.` `/` 换行）以及 protected 名。这道校验只看名字合法性，不看字段是否存在于索引——"查了不存在的字段"要到具体分支里才会被交集逻辑静默丢弃。

### verbose 的旁路输出

`if verbose: print(f"determined_search_method: {search_method}, text query: {text}")`。这行在缓存处理之前，所以即使后续因为索引不存在而抛错，也可能已经打印过一行。它不改变任何逻辑，只是给用户一个"分发器看到了什么"的观察口。`verbose` 还会一路传到 `_vector_text_search`，在那里控制请求体与响应的两种打印深度（1 截断向量到前 5 维，2 完整 pprint）。

### 缓存未命中的同步补拉

`if index_name not in index_meta_cache.get_cache(): backend.get_index_info(config=config, index_name=index_name)`。这里调的是 `backend.get_index_info` 而不是 `index_meta_cache.get_index_info`——前者直接打集群并写缓存，后者先查缓存。两者最终都会把 IndexInfo 放进同一个 `index_info_cache` 字典。因为 `backend.get_index_info` 会反解 `_mapping`、校验三处结构、拒绝非神经索引，这一步可能抛多种错误。`search` 没有捕获它们，所以"查一个不存在的索引"会在这里失败，而不是走到检索分支。

### 后台刷新线程的创建与不等待

`threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 带两个参数：Config 与索引名。`start()` 之后没有任何 `join()`，也没有 `daemon=True` 设置。这意味着两件事：其一，主查询不等它完成，用的是此刻缓存里的旧 IndexInfo；其二，主线程退出前 Python 会等非 daemon 线程跑完，但那已经发生在本函数调用返回之后。后台线程内部 `found_index_info = backend.get_index_info(...)` 再 `index_info_cache[index_name] = found_index_info`，是一次"拉全量再覆盖"的更新，不是增量合并。

### 分发的归一与比较

`if search_method.upper() == SearchMethod.NEURAL:` 是三分支的第一条。由于 `SearchMethod.NEURAL` 的值恰好是 `"NEURAL"`，`.upper()` 后的字符串能直接相等。第二条 `elif search_method.upper() == SearchMethod.LEXICAL:` 同理。第三条 `else: raise MarqoError(f"Search called with unknown search method: {search_method}")`。两次 `.upper()` 意味着如果 `search_method` 是 `None` 或其他非字符串对象，会在第一条判定处抛 `AttributeError`，错误不会落到"未知方法"的友好提示里。

### NEURAL 分支的调用参数

命中后调 `_vector_text_search(config=config, index_name=index_name, text=text, result_count=result_count, return_doc_ids=return_doc_ids, searchable_attributes=searchable_attributes, number_of_highlights=num_highlights)`。注意没有传 `k`、`hide_vectors`、`simplified_format` 等内部参数——它们用函数默认值（`k=500`、`hide_vectors=True`、`simplified_format=True`）。因此客户端走的是"每个向量字段取 500 个候选、排除向量字段、只返回一个高亮"的简化格式；`format_ordered_docs_preserving` 那条支持多高亮的路径虽然存在，但 `search` 分发时不会走到。

### LEXICAL 分支的调用参数

`_lexical_search(config=config, index_name=index_name, text=text, result_count=result_count, return_doc_ids=return_doc_ids, searchable_attributes=searchable_attributes)`。它没传 `raise_for_searchable_attributes`（默认 False），也没传 `number_of_highlights`——后者的 docstring 里甚至残留着这个参数说明，但函数签名里已经没有。LEXICAL 分支的高亮恒为空列表，这与 NEURAL 分支返回真实块文本形成对比。

### 未知方法没有兜底

`else` 分支只抛异常，不回退到默认检索。这一点在选题图里被专门强调：写错枚举值不会被当成默认检索。比如传 `"hybrid"` 或 `"NEURAL "`（尾部带空格，`.upper()` 不会去掉空格）都会抛 `MarqoError`；只有精确的 `"neural"`、`"NEURAL"` 这类大小写变体能命中。

### 分支之后的三个回填字段

`time_taken = datetime.datetime.now() - t0` 得到的是 `timedelta`；`round(time_taken.total_seconds() * 1000)` 转成整数毫秒，写进 `processingTimeMs`。`query` 回填原始 `text`——不是向量、不是清洗后的串。`limit` 回填 `result_count`。这三个字段加在 `search_result` 字典的顶层，与 `hits` 平级。因为 `t0` 在缓存补拉之后取，后台刷新线程的耗时不计入 `processingTimeMs`，但主查询若触发了同步补拉，那段耗时会计入。

### highlights 删除循环的执行条件

`if not highlights:` 只在显式传 `False` 时进入。循环遍历 `search_result["hits"]`，对每条执行 `del hit["_highlights"]`。这个操作作用在已经拿到的结果字典上，不触碰 `query`、不触碰检索过程、不减少集群返回的数据量。它属于"返回前裁剪"，是纯粹的传输层整理。

### 内层 100 上限的错配

`_vector_text_search` 的 `if result_count < 0 or result_count > constants.MAX_VECTOR_SEARCH_RESULT_COUNT: raise ValueError("neural_search: vector_text_search: illegal result_count: {}".format(result_count))`。`MAX_VECTOR_SEARCH_RESULT_COUNT` 在 `constants.py` 里写死为 100。外层 500、内层 100 的差异常常让人困惑：`limit=200` 在 `Index.search` 层完全合法，但 NEURAL 分支会在内层 `ValueError` 处失败；把 `search_method` 改成 LEXICAL 则能通过，因为 `_lexical_search` 没有这道检查，直接把 200 当 `size` 发给 `_search`。

### 两条分支的字段交集策略

向量分支把 `searchable_attributes` 里的字段名转成 `__vector_` 前缀后与 `index_info.get_vector_properties()` 求交；词法分支把它们与 `get_text_properties()` 求交。两者都丢弃缓存里没有的字段，且默认不报错。这解释了模块顶部注释里提到的现象：另一个用户刚加的新字段还没进缓存时，搜单个新字段可能返回空（向量）或走不到（词法），搜全部字段也不会包含它——直到后台刷新线程把缓存更新。

### 一次调用里后台线程与主线程的关系

时间线是这样的：`t0` 记录 → 校验 → 缓存未命中则同步补拉 → 启动刷新线程 → 主线程立即进入分支检索 → 分支返回 → 回填字段 → 删高亮 → 函数返回。刷新线程在"启动"与"覆盖缓存"之间的任意时刻都可能完成；若它赶在主线程读取 IndexInfo 之前完成，本次查询反而会用到新缓存——这是竞态，不是确定性行为。源码没有锁，也没有用线程返回值参与本次结果。

<figure class="wiki-viz" data-viz="marqo-search-refresh-seq" data-kind="sequence-diagram" data-title="后台刷新线程与主查询并发，结果回填耗时与 query 字段"></figure>

## 一次操作里数据怎么变

用户调用 `index.search("headphones", limit=10, search_method="neural", highlights=False)`。`Index.search` 把 `q` 改名 `text`、`limit` 改名 `result_count`，固定 `return_doc_ids=True`，转给 `neural_search.search`。

`search` 先判 10 在 0–500 之间，通过；`t0` 记下当前时间；`searchable_attributes` 为 None，跳过字段校验；`verbose=0` 不打印。假设 `products` 不在 `index_info_cache` 里，同步调 `backend.get_index_info` 拉回并写入——这一步会阻塞到集群返回 _mapping 校验完毕。接着启动后台线程 `refresh_index(config, "products")`，不等它完成。

`"neural".upper()` 得 `"NEURAL"`，命中第一条分支，进 `_vector_text_search`。内层先判 10 ≤ 100，通过；`get_index_info` 从缓存拿 IndexInfo；把查询向量化，为每个向量字段构一条 nested knn 查询（`k=500`），发 `_msearch`；按 chunk 分数聚合排序，取每 doc 最高分块，形成含 `_highlights` 与 `_score` 的 hits。

回到 `search`：`processingTimeMs` 写回整数毫秒，`query="headphones"`，`limit=10`。因为 `highlights=False`，遍历每条 hit 执行 `del hit["_highlights"]`。最终返回 `{"hits": [{"title": "...", "_id": "...", "_score": 0.87}, ...], "processingTimeMs": 42, "query": "headphones", "limit": 10}`。高亮块被丢掉，但集群侧已经把它们传回来了——省的是返回给调用方的体积。

再看两个反例。若把 limit 改成 200：外层 200 ≤ 500 通过，内层 200 > 100 抛 `ValueError`，本次查询失败。若同时把 `search_method` 改成 `"LEXICAL"`：走 `_lexical_search`，没有内层检查，请求体 `size=200` 正常发出，返回 200 条（实际不足则更少）。这就是那条上限错配的完整路径——同一个 limit 在不同分支下一个通过、一个失败，而用户能看到的只有一条异常栈。

再补一层细节，看 `searchable_attributes` 怎么影响两条分支。假设用户传 `["title", "tag"]`，而缓存里的 IndexInfo 只有 `title` 的向量列、没有 `tag`（可能因为 `tag` 是刚加的字段、后台刷新还没跑完）。NEURAL 分支把两个名字转成 `__vector_title` 与 `__vector_tag`，再与 `get_vector_properties().keys()` 求交，只剩 `__vector_title`——查询体里只有一条 nested knn，`tag` 被静默丢弃。LEXICAL 分支则把两个名字与 `get_text_properties()` 求交，同样只剩 `title`。两条分支都不会告诉用户"你查的字段有一个不存在"，这正是模块顶部注释把"首次搜索新字段结果不好"列为已知现象的原因。

最后看高亮的去向。NEURAL 分支的 `format_ordered_docs_simple` 把最高分 chunk 的 `__field_name` 与 `__field_content` 拼成 `{"title": "wireless headphones"}` 塞进 `_highlights`；LEXICAL 分支给每条 hit 塞空列表 `_highlights: []`。`search` 的删除循环不关心值是什么，只 `del hit["_highlights"]`——所以关高亮之后，两种分支的 hit 都只剩清洗过的文档字段、可能还有 `_id` 与 `_score`，形状反而更接近了。

<figure class="wiki-viz" data-viz="marqo-search-limit-matrix" data-kind="matrix-grid" data-title="NEURAL 与 LEXICAL 在结果条数上限上的对应矩阵"></figure>

## 关键取舍

**外层宽、内层严**。外层 500 给了调用方较大的自由度，内层 100 守住了向量检索的实际能力边界。代价是错配：同一个 limit 在不同分支下一个通过、一个失败。如果用户不看源码，很难解释为什么换个检索方法就能查更多。

**缓存刷新用后台线程而非同步等待**。好处是查询不等网络往返，延迟不被缓存更新拖慢；代价是本次查询可能用旧元数据，且线程与主线程之间无锁、无 join，行为带竞态。源码注释明确把"首次搜索新字段查不到"列为已知现象。

**未知方法显式抛错**。不做"未知当默认"的宽容回退，好处是拼写错误立刻暴露，坏处是传入非字符串对象时错误类型变成 `AttributeError`，提示不如 `MarqoError` 友好。

**highlights 只删不拦**。实现极简，一行循环；代价是集群侧照样取回高亮块，传输到客户端之后才丢掉。它优化的是客户端拿到的字典体积，不是端到端成本。

**字段交集静默丢弃**。两条分支都把缓存里没有的字段丢掉而非报错，好处是"搜全部字段"不会因某个未缓存字段崩掉，坏处是用户搜单个新字段时可能得到空结果却没有任何提示。

**结果三字段统一回填**。无论走哪条分支，`processingTimeMs`/`query`/`limit` 都在同一处加，保证返回值形状一致。代价是这三个字段与 hits 平级，若底层分支返回了同名键会被覆盖。

## 边界与常见误解

1. **`limit=200` 在 NEURAL 下会失败**。外层 500 放行，内层 `MAX_VECTOR_SEARCH_RESULT_COUNT=100` 抛出 `ValueError`。LEXICAL 分支没有这道检查，同样的 limit 能过。

2. **后台刷新线程不 join**。本次查询用的是刷新前的缓存，可能看不到刚加的字段；线程完成时机不确定，甚至可能赶在主线程读缓存前完成。不是确定性行为。

3. **`highlights=False` 只删传输字段**。查询照发、高亮照取，`del hit["_highlights"]` 发生在返回前。若某条 hit 没这个键会抛 `KeyError`。

4. **`search_method=None` 不会走到友好错误**。`.upper()` 先抛 `AttributeError`；只有字符串能在归一后进入三分支判定。

5. **未知字段被静默忽略**。`searchable_attributes` 里缓存没有的字段会在两条分支的交集步骤被丢弃，默认不报错。校验只管名字合法性，不管字段是否存在。

6. **大小写可以归一，空格不可以**。`"neural"` 能命中 NEURAL，`"NEURAL "`（尾部空格）不能——`.upper()` 不去掉空白，会落到未知方法分支。

7. **`return_doc_ids` 在 Index.search 里被固定为 True**。底层 `search` 默认 False，但客户端入口强制打开，所以通过 `Index.search` 拿到的 hit 一定带 `_id`。

8. **`num_highlights` 只影响 NEURAL**。LEXICAL 分支不接受这个参数，它的 `_highlights` 恒为空列表，与用户传的 `num_highlights` 无关。

9. **`result_count=0` 是合法的**。外层判定只在负数和大于 500 时抛错，0 放行；NEURAL 分支内层也允许 0，只是返回空 hits。别把它当成"取默认条数"的哨兵。

10. **回填字段可能覆盖分支返回值**。`processingTimeMs`、`query`、`limit` 是加在 `search_result` 顶层的。若某条分支恰好返回了同名键，会被无条件覆盖——源码没有保护性判断。

## 源码落点

- `src/marqo/neural_search/neural_search.py`：`search`、`_vector_text_search`、`_lexical_search`、`_clean_doc`。
- `src/marqo/neural_search/enums.py`：`SearchMethod`（`NEURAL`/`LEXICAL`）、`NeuralField`（`_highlights` 等输出键）。
- `src/marqo/neural_search/constants.py`：`MAX_VECTOR_SEARCH_RESULT_COUNT = 100`。
- `src/marqo/neural_search/index_meta_cache.py`：`get_cache`、`get_index_info`、`refresh_index`。
- `src/marqo/neural_search/validation.py`：`validate_field_name`。
- `src/marqo/errors.py`：`MarqoError`。
- `src/marqo/index.py`：`Index.search`（转发起点）。

## 参考

- [Python threading.Thread 文档](https://docs.python.org/3/library/threading.html#threading.Thread)
- [Marqo 搜索 API 参考](https://docs.marqo.com/reference/api/search.html)

## 与主核 / AI 的关系

`search` 是 marqo 客户端里的分发层，它本身不实现任何 ANN 或 BM25——真正的 knn 查询体发给外部 OpenSearch 集群，词法 `match` 也由集群执行。它承担的是 AI 应用入口处的"协议适配"：把用户的 limit、字段名、检索方法翻译成两条分支能接受的调用参数，把后台缓存刷新与前台查询解耦，把耗时和查询串回填进响应。从 AI 视角看，NEURAL 与 LEXICAL 分别对应"语义最近"与"词面匹配"，而 `search` 用一次 `.upper()` 就在两者之间切换——没有混合检索、没有重排，也没有未知方法的默认回退。缓存刷新线程则体现了检索系统的典型取舍：元数据新鲜度与查询延迟不可兼得，这里选择把新鲜度放到后台，让单次查询用旧快照去换低延迟。
