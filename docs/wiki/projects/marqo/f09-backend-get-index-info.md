---
project: marqo
feature: backend-get-index-info
title: backend.get_index_info：从 _mapping 反解与非神经索引拒绝
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info, get_cache, add_customer_field_properties, get_cluster_indices]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo]
  - path: src/marqo/errors.py
    symbols: [MarqoNonNeuralIndexError, MarqoApiError, MarqoError]
  - path: src/marqo/_httprequests.py
    symbols: [HttpRequests, get]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_index_info, get_cache, refresh_index]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, search, create_vector_index]
---

# backend.get_index_info：从 _mapping 反解与非神经索引拒绝

## 先讲个场景

你在一个 marqo 客户端里敲下 `backend.get_index_info(config, "products")`，心想这只是"读一下索引信息"。但这个函数做的事比你以为的多：它先发一次 `GET products/_mapping`，然后像验关一样逐层检查返回体——索引名在不在、`mappings` 在不在、`_meta` 在不在、`model` 在不在、`neural_settings` 在不在——任何一层缺了就抛 `MarqoNonNeuralIndexError`，而不是返回一个空壳。检查通过后它才把 `_meta.model` 提成 `model_name`、`_meta.neural_settings` 提成平坦字段、`mappings.properties` 原样带走，拼成一条 `IndexInfo`，顺手写进进程内缓存再返回。

为什么这么严？因为 marqo 的神经索引和普通 OpenSearch 索引住在同一个集群里，索引名本身不携带类型信息。客户端无法从一个名字判断它是不是神经索引，只能去读它的 `_mapping`，看有没有 `_meta.model` 与 `_meta.neural_settings` 这两个自描述字段。`create_vector_index` 建索引时把它们写进去，`backend.get_index_info` 读的时候把它们认出来——这一写一读构成"神经索引"的判定协议。少一个键就说明这不是 marqo 建的神经索引，后续按神经索引去查只会得到错误结果，所以宁可在入口就拒绝。

排障时有个细节很实用：三个校验点分别抛出不同文案的同类异常。结构层级缺失那条说 "Error retrieving index info for index X"，缺 model 那条说 "couldn't identify embedding model name"，缺 neural_settings 那条说 "couldn't identify neural_settings"——异常文案直接告诉你断在哪一层。这一页把这条反解路径的每一步、三种拒绝分支、以及成功后写回缓存的字段形状讲清楚。

## 一句话职责

`backend.get_index_info` 是"索引已存在的神经索引元数据读取口"：发 `GET {index}/_mapping`，依次校验 `index_name → mappings → _meta` 三层结构与 `_meta.model`、`_meta.neural_settings` 两个必填键，把响应拆成 `IndexInfo(model_name, properties, neural_settings)` 写回 `index_info_cache` 并返回；任一校验失败抛 `MarqoNonNeuralIndexError`。

## 机制是什么

### 它是"读已知索引"的函数，不是"发现索引"的函数

`backend.py` 里有两个读索引的函数，职责不同。`get_cluster_indices` 发 `GET _aliases`，列出集群里所有索引名并减去忽略名单——它回答"有哪些索引"。`get_index_info` 要调用方给一个具体的 `index_name`，然后发 `GET {index}/_mapping`——它回答"这个索引的元数据是什么"。`populate_cache` 把两者串起来：先 `get_cluster_indices` 拿名字，再对每个名字调 `get_index_info` 拉详情。

这个分工解释了为什么"索引不存在"和"索引不是神经索引"会走不同错误通道。索引不存在时，HTTP 404 被 `HttpRequests.get` 内部的 `__validate` 转成 `MarqoApiError`，根本走不到反解逻辑；索引存在但不是神经索引时，HTTP 200 正常返回，反解逻辑在结构校验处抛 `MarqoNonNeuralIndexError`。`add_documents` 正是靠这个区别做兜底建索引：它捕获 `MarqoApiError`、检查状态码 404 且消息含 `index_not_found_exception`，才调 `create_vector_index`。

### 三层结构校验是一条短路与表达式

第一道关卡写在一次 `if not (...)` 里，三个条件用 `and` 串在一起：

```python
if not (index_name in res and "mappings" in res[index_name]
        and "_meta" in res[index_name]["mappings"]):
    raise errors.MarqoNonNeuralIndexError(
        f"Error retrieving index info for index {index_name}")
```

Python 的 `and` 短路保证不会在 `res[index_name]` 不存在时去访问它的 `mappings`——先确认索引名键在，再进一层，再进一层。三个条件全过才往下走，否则抛异常。这条表达式把"索引名 → mappings → _meta"三级路径压成一行，读起来像一次校验，其实涵盖三种缺失形态：`res` 里没有这个名字、`res[index]` 里没有 `mappings`、`mappings` 里没有 `_meta`。

### 两个必填键各自有独立的错误文案

结构关卡之后，函数分别检查 `_meta` 里的两个键：

```python
if "model" in res[index_name]["mappings"]["_meta"]:
    model_name = res[index_name]["mappings"]["_meta"]["model"]
else:
    raise errors.MarqoNonNeuralIndexError(
        "get_index_info: couldn't identify embedding model name "
        F"in index mappings! Mapping: {res}")
```

`neural_settings` 的写法完全对称，只把键名与文案换掉。两个分支都在异常消息里拼上完整的 `Mapping: {res}`——排障时能直接看到集群返回了什么。这里有个值得记的细节：代码只检查键存在，不检查值非空。`_meta.model` 的值是空字符串也会通过，`model_name` 就是空串；`neural_settings` 的值是空字典也照样通过。清单里说"都非空"，指的是键必须存在；源码实际只做 `in` 判定。

### 提示：异常文案把响应体也带上了

两条缺键分支的消息都带 `Mapping: {res}`，而 `res` 是 `HttpRequests.__to_json` 解出来的完整响应字典。这意味着异常字符串可能很长，但排障时很省事——不用再去集群手动查一次映射。相比之下，第一道结构关卡的文案只带索引名，不带响应体；如果它是因为你打错了索引名而触发，你看到的只有 "Error retrieving index info for index X"。

<figure class="wiki-viz" data-viz="marqo-backend-info-struct" data-kind="struct-layout" data-title="_mapping 响应里 index 名到 _meta 两个必填键的路径"></figure>

## 数据结构长什么样

### 输入：_mapping 响应的嵌套形状

`backend.get_index_info` 吃的是 `HttpRequests(config).get(path=f"{index_name}/_mapping")` 的返回。它被 `__to_json` 解析成字典，形状大致是：

```python
{
  "products": {
    "mappings": {
      "_meta": {
        "model": "hf/all_datasets_v4_MiniLM-L6",
        "neural_settings": { ... }
      },
      "properties": {
        "title": {"type": "text"},
        "__chunks": {
          "type": "nested",
          "properties": {
            "__field_name": {"type": "keyword"},
            "__field_content": {"type": "text"},
            "__vector_title": {"type": "knn_vector", "dimension": 384, ...}
          }
        }
      }
    }
  }
}
```

顶层键就是索引名，这一点很关键：`_mapping` 响应不是裸映射，而是"索引名 → 索引详情"的字典。所以第一条校验是 `index_name in res`，而不是直接看 `res["mappings"]`。`create_vector_index` 写进 `_meta` 的 `model` 与 `neural_settings` 就在这里被读回来，形成闭环。

### 输出：IndexInfo 的字段映射

成功路径构造 `IndexInfo(model_name=..., properties=..., neural_settings=...)`，三个参数分别来自响应的不同位置：

| `IndexInfo` 字段 | 来源路径 | 是否加工 | 后续消费者 |
|---|---|---|---|
| `model_name` | `res[index]["mappings"]["_meta"]["model"]` | 原值取出，改名 | `vectorise` 选模型、`get_model_properties` 取维度 |
| `properties` | `res[index]["mappings"]["properties"]` | **原样引用**，不复制 | `get_vector_properties` / `get_text_properties` 切分 |
| `neural_settings` | `res[index]["mappings"]["_meta"]["neural_settings"]` | 原值取出 | `get_neural_settings` 浅拷贝后读 |

注意 `properties` 没有 `.copy()`——它直接引用响应字典里的那层映射。而 `create_vector_index` 构造 `IndexInfo` 时用的是 `vector_index_settings["mappings"]["properties"].copy()`。两条出厂路径一个复制一个不复制，但调用方一般只读不写，实际差别不大；若有人拿到 `IndexInfo` 后改 `properties` 的内容，改到的是 `get_index_info` 那条路径上响应字典里的对象——不过响应字典是局部变量，函数返回后就没人持有它了，所以影响范围止于这条 `IndexInfo`。

### 三个校验点与异常文案对照

| 校验点 | 判定条件 | 失败时异常文案要点 | 是否带完整响应体 |
|---|---|---|---|
| 结构层 | `index_name in res` 且 `mappings` 在 且 `_meta` 在 | `Error retrieving index info for index {index_name}` | 否 |
| model 键 | `"model" in ...["_meta"]` | `couldn't identify embedding model name` | 是 |
| neural_settings 键 | `"neural_settings" in ...["_meta"]` | `couldn't identify neural_settings` | 是 |

三条分支抛的都是 `MarqoNonNeuralIndexError`，所以调用方可以用一个 `except` 兜住全部"不是神经索引"的情况，再靠文案区分缺哪一层。这个设计把"分类"做得粗、把"定位"留给了消息文本。

### 一个容易踩的文案坑

`MarqoNonNeuralIndexError` 在 `errors.py` 里继承了 `MarqoError` 的 `__init__`，只重写了 `__str__`，而这重写看起来是复制粘贴的：它返回 `"MarqoCommunicationError, {self.message}"`，也就是说把非神经索引异常打印出来时，前缀写的是另一个错误类的名字。这是源码里真实存在的小瑕疵——排障时不要因为看到 "MarqoCommunicationError" 前缀就以为连不上集群，真正决定类型的是异常类名本身和 `from` 抛出处，不是 `__str__` 的前缀。

<figure class="wiki-viz" data-viz="marqo-backend-info-flow" data-kind="flow-chart" data-title="三个校验点失败时的三种拒绝分支"></figure>

### 输入与输出不是同一种形状

把输入和输出并排看，差异就清楚了：输入是"索引名 → 详情 → mappings → 三层字段"的深层嵌套，输出是"三字段平坦记录 + 一个仍保持嵌套的 properties 字典"。`backend.get_index_info` 做的加工只有两件事：把 `_meta` 下的两个键提到顶层并改名，把 `mappings.properties` 原样搬过来。它不展开 `__chunks`、不筛向量列、不改字段名——这些工作留给 `IndexInfo` 上的 `get_vector_properties` 与 `get_text_properties`。因此这一层可以保持极薄：一次 HTTP、三条校验、两次取值、一次构造。

### 一条记录里各字段的可变性

`IndexInfo` 是 `NamedTuple`，三个字段的绑定不可改，但 `properties` 与 `neural_settings` 两个字典本身可变。`get_index_info` 返回的记录里，`properties` 引用的是响应字典里的对象——不过响应是局部变量，函数返回后没有其他持有者，所以外部改 `info.properties` 只影响这条记录自己。`neural_settings` 同理。这与 `get_neural_settings` 返回 `.copy()` 的约定配合：调用方想临时改设置时改拷贝，不污染源记录。

## 怎么实现的

### 第一步：发一次 GET 并交给 HttpRequests 处理错误

函数第一行是 `res = HttpRequests(config).get(path=F"{index_name}/_mapping")`。它每次都新建一个 `HttpRequests` 对象，没有复用客户端持有的 `self.http`。`get` 方法在 `_httprequests.py` 里把 `content_type` 设为 `None`（无 body），再调 `send_request(requests.get, ...)`。`send_request` 用 `self.config.url + '/' + path` 拼完整 URL，用 `config.cluster_is_remote` 决定 TLS 校验开关，超时用 `config.timeout`。HTTP 状态码错由 `__validate` 里的 `raise_for_status()` 抛出并转成 `MarqoApiError`；连接失败转 `MarqoCommunicationError`，超时转 `MarqoTimeoutError`。这些都不在 `get_index_info` 里处理，它只负责"HTTP 成功后"的反解。

### 第二步：一条短路表达式验三层结构

`if not (index_name in res and "mappings" in res[index_name] and "_meta" in res[index_name]["mappings"])` 用 `and` 从左到右短路。索引名不在就停在第一项，不会去索引 `res[index_name]`；`mappings` 不在就停在第二项，不会去索引 `res[index_name]["mappings"]`。这让一条表达式既能覆盖三种缺失，又不会自己抛出 `KeyError` 把真实原因藏掉。失败时抛 `MarqoNonNeuralIndexError`，消息只带索引名。

### 第三步：用两个独立的 if-else 拆出两个必填键

结构关卡之后代码没有合并检查，而是分别判定 `model` 与 `neural_settings`。每个分支都用 `"key" in res[index_name]["mappings"]["_meta"]` 做存在性判定，通过就取值赋给局部变量，不通过就抛异常。分开写的直接好处是错误文案能精确指出缺哪个键；代价是同一个深层路径写了好几遍（`res[index_name]["mappings"]["_meta"]` 在四个地方重复出现），读代码时要确认每一处路径一致。

### 第四步：properties 直接从 mappings 层取

`index_properties = res[index_name]["mappings"]["properties"]`。这里没有校验——既不确认 `properties` 键存在，也不确认它是字典。为什么敢这么写？因为前面那条结构关卡已经确认了 `mappings` 层存在，而 marqo 建的索引一定有 `properties`（建索引请求体里写了 `__chunks`）。普通索引通常也有 `properties`，所以即使混进一个普通索引，这里也不会因缺键抛 `KeyError`——它早就在 `_meta` 判定处被拒了。

### 第五步：构造 IndexInfo 并写缓存

```python
index_info = IndexInfo(model_name=model_name, properties=index_properties,
                       neural_settings=neural_settings)
get_cache()[index_name] = index_info
return index_info
```

`IndexInfo` 是三字段 `NamedTuple`，构造就这三行参数。写缓存这一步是 `backend.get_index_info` 与纯读函数最大的区别：它不只返回值，还有副作用。这解释了一个看似重复的现象——`index_meta_cache.get_index_info` 在自己未命中时也写一次 `index_info_cache[index_name] = found_index_info`，而它调用的 `backend.get_index_info` 已经写过一次。两条写的是同一个键、同一个值，属于无害的重复。

### 第六步：和 index_meta_cache.get_index_info 的分工

两个函数同名但层级不同。`index_meta_cache.get_index_info` 是带缓存的读封装：命中就直接返回，未命中才下探 `backend.get_index_info`。`backend.get_index_info` 是真正的"下探"：不查缓存、总是发 HTTP、反解后写缓存。调用方要的是"尽快拿到信息"时用前者，要的是"去集群取最新"时用后者。`refresh_index` 用后者，因为刷新就是要最新值；`populate_cache` 也用后者，因为预热时缓存本来是空的。

### 第七步：search 与 add_documents 为什么直接调 backend 版

`search` 里的写法是先 `if index_name not in index_meta_cache.get_cache(): backend.get_index_info(...)`，然后无条件起后台线程 `refresh_index`。它绕过带缓存版是为了把"同步补拉"与"后台刷新"拆成两条独立路径：如果调 `index_meta_cache.get_index_info`，缓存未命中时它也会补拉一次，语义相同，但 `search` 想明确表达"这次补拉是为了让本轮查询可用，刷新是另一条异步路径"。`add_documents` 直接调 `backend.get_index_info` 则更实际：它需要拿到 `index_info` 后检查 `new_fields`，每次写入都要基于最新的字段映射，不能拿缓存里可能陈旧的副本。

### 第八步：404 兜底建索引的判定链

`add_documents` 把 `backend.get_index_info` 包在 `try` 里，捕获 `MarqoApiError`，检查 `s.status_code == 404 and "index_not_found_exception" in str(s)`，成立就 `create_vector_index` 再重拉一次；否则原样抛。这里能区分"索引不存在"与"索引不是神经索引"，正是因为两条路径抛的异常类型不同：404 走 `MarqoApiError`（由 `HttpRequests` 翻译），结构/键缺失走 `MarqoNonNeuralIndexError`（由本函数抛出）。如果两者都抛同一个异常，兜底建索引就没法精确触发。

### 第九步：MarqoNonNeuralIndexError 的类型位置

`MarqoNonNeuralIndexError` 定义在 `errors.py`，继承 `MarqoError`。它只重写 `__str__`，没有额外字段。`populate_cache` 的 `except errors.MarqoNonNeuralIndexError as e: pass` 精确捕获它，跳过普通索引；其它 `MarqoError` 子类不匹配，照常向上抛。`backend.get_index_info` 是这个函数的主要抛出点——三处 `raise` 全在这里——所以"预热时遇到普通索引不炸"这条性质，依赖的就是这两个文件之间的异常类型约定。

<figure class="wiki-viz" data-viz="marqo-backend-info-state" data-kind="state-diff" data-title="反解成功后写回缓存的字段对照"></figure>

## 一次操作里数据怎么变

以 `products` 索引为例，走一次 `backend.get_index_info`，只看四个量：HTTP 响应体、两个局部变量、`index_info_cache` 里的记录。

| 步 | 动作 | `model_name` | `properties` | 缓存 |
|---|---|---|---|---|
| 0 | 调用前 | 未定义 | 未定义 | 可能为空或旧记录 |
| 1 | `GET products/_mapping` 回来 | 未定义 | 未定义 | 不变 |
| 2 | 三层结构校验通过 | 未定义 | 未定义 | 不变 |
| 3 | `model` / `neural_settings` 两键通过 | 从 `_meta.model` 取出 | 未定义 | 不变 |
| 4 | `index_properties` 赋值 | 已取好 | 引用 `mappings.properties` | 不变 |
| 5 | 构造 `IndexInfo` 并写缓存 | 已写入记录 | 已写入记录 | 覆盖为整条新记录 |
| 6 | 返回 | — | — | 新记录可被后续读命中 |

第 2 步到第 4 步之间没有任何缓存写入：即使 HTTP 已经成功、字段已经拆出，缓存里仍是旧值。只有走到第 5 步那一次字典赋值，状态才整体切换。这与 `IndexInfo` 是 `NamedTuple` 相配——更新就是"整条替换"，没有中间态。

### 三种失败分别停在哪一步

| 集群返回 | 停在哪一步 | 抛出的异常 | 缓存变化 |
|---|---|---|---|
| 404 索引不存在 | 第 1 步（`HttpRequests.__validate`） | `MarqoApiError` | 无 |
| 200 但缺 `mappings` 或 `_meta` | 第 2 步 | `MarqoNonNeuralIndexError`（文案带索引名） | 无 |
| 200 有 `_meta` 但缺 `model` | 第 3 步 | `MarqoNonNeuralIndexError`（文案带完整响应） | 无 |
| 200 有 `_meta` 但缺 `neural_settings` | 第 3 步 | `MarqoNonNeuralIndexError`（文案带完整响应） | 无 |

四种情况都没有缓存写入——`get_cache()[index_name] = index_info` 只在全部校验成功的最后一步执行。这个顺序保证缓存里不会出现"半反解"的记录。

### 写缓存之后的下游读数

缓存被覆盖后，下一次 `get_vector_properties` 会从新记录的 `properties["__chunks"]["properties"]` 里筛 `__vector_` 前缀的向量列，`get_text_properties` 会在顶层排除保护名后返回客户字段。这两个方法读到的形状完全由第 4 步"原样引用 mappings.properties"决定——`backend.get_index_info` 没有对字段做任何重命名或归一化，所以 OpenSearch 映射长什么样，切分方法就看到什么样。`search` 拼 nested knn 查询体时也依赖这条形状：它拿 `__vector_` 名去拼 `{__chunks}.{vector_field}` 路径，如果这里被改过名，查询就会打错字段。

### 三种请求方式的耗时差

`backend.get_index_info` 每次都发一次真实 HTTP，所以它的成本主要体现在网络往返上：命中缓存的 `index_meta_cache.get_index_info` 不发请求，未命中时多一次 `GET _mapping`，而直接调 `backend.get_index_info` 的 `add_documents` 每次写入都要付这次往返。写缓存的副作用让"下一次读"变便宜，但当前这次调用并不省。把这条链路和 `populate_cache` 连起来看：构造期预热把成本集中付一次，之后绝大多数检索命中缓存，只有后台刷新线程持续付出小额成本。

## 关键取舍

### 取舍一：用 _meta 自描述来判定索引类型

marqo 没有给神经索引加独立的类型字段或命名前缀，而是在建索引时把 `model` 与 `neural_settings` 写进 `_meta`，读取时靠这两个键是否存在来判定。好处是判定逻辑不需要查额外的注册表或目录，一次 `_mapping` 请求就够了。代价是判定规则完全寄生在 OpenSearch 映射结构上——换个不支持 `_meta` 的后端，这套机制就得重写。

### 取舍二：抛异常而不是返回空 IndexInfo

三个校验点失败都抛 `MarqoNonNeuralIndexError`，没有设计"未知类型索引"的返回值。这让调用方不必处理 `None` 或半空的 `IndexInfo`，任何拿到返回值的代码都可以放心读 `model_name`、`properties`、`neural_settings`。代价是"集群里混着普通索引"成为需要显式处理的场景——`populate_cache` 用 `pass` 跳过，`add_documents` 则让它继续抛。

### 取舍三：三种失败共用一种异常类，靠文案区分

结构缺失、缺 model、缺 neural_settings 都抛 `MarqoNonNeuralIndexError`，调用方一个 `except` 就能兜住。这让 `populate_cache` 的吞异常分支只需要一条 `except`。代价是调用方若想细粒度分派（比如"缺 model 要重建索引，缺 neural_settings 只是老版本"），只能去匹配异常字符串——类型系统在这里帮不上忙。

### 取舍四：读函数带写缓存的副作用

`get_index_info` 名字像纯读，实际会写 `index_info_cache`。这让任何调用它的人自动完成回填，不必记得再写一次缓存。代价是这个函数不是纯函数——测试里要清缓存（调 `empty_cache`）才能隔离，而且"读一次就改变后续行为"会让调试时不那么直观。

## 边界与常见误解

**误解一：以为 `_mapping` 响应直接就是映射字典。** 不是。顶层键是索引名，所以第一步要 `index_name in res`，然后才 `res[index_name]["mappings"]`。

**误解二：以为三个校验点抛三种不同异常类。** 它们抛的都是 `MarqoNonNeuralIndexError`，只是消息不同。想按"缺哪一层"分派只能匹配文案。

**误解三：以为 `model` 与 `neural_settings` 会检查值非空。** 源码只做 `"key" in ...` 的存在性判定，空字符串或空字典都能通过。

**误解四：以为 `backend.get_index_info` 会先查缓存。** 它不查，每次都发 HTTP。带缓存的是 `index_meta_cache.get_index_info`，那是另一个函数。

**误解五：以为索引不存在会抛 `MarqoNonNeuralIndexError`。** 404 在 `HttpRequests.__validate` 里就转成 `MarqoApiError` 了，根本走不到本函数的反解逻辑。`add_documents` 的兜底建索引正是靠这个区别。

**误解六：以为看到 "MarqoCommunicationError" 前缀就是连接失败。** `MarqoNonNeuralIndexError.__str__` 误写了这个前缀。真正的类型要看异常类名，不是字符串前缀。

**误解七：以为缺键检查会拒绝空值。** 代码只写 `"model" in _meta`，空字符串或空字典都算"存在"而通过校验。真正把空 model 挡住的是下游——`s2_inference` 加载模型时会因未知模型名报错，而不是在反解这一步。

**误解八：以为反解会保留响应字典的引用。** `properties` 确实直接引用了响应里的映射对象，但响应只是函数内的局部变量，返回后无人再持有，所以外部改 `info.properties` 不会改动集群返回给别的调用方的数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/neural_search/backend.py` | `get_index_info` | 反解 `_mapping`、三层校验、写缓存 |
| `src/marqo/neural_search/backend.py` | `get_cluster_indices` | 列索引名，与 `get_index_info` 分工 |
| `src/marqo/neural_search/models/index_info.py` | `IndexInfo` | 三字段 `NamedTuple` 的构造形状 |
| `src/marqo/errors.py` | `MarqoNonNeuralIndexError` | 三个校验点的异常类型 |
| `src/marqo/_httprequests.py` | `HttpRequests` | 发 GET、翻译 HTTP 错误 |
| `src/marqo/neural_search/index_meta_cache.py` | `get_index_info` | 带缓存的读封装，未命中才下探 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 404 兜底建索引的调用方 |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`backend.py` 与 `errors.py` 的源码出处，本页所有符号的来源。
- [OpenSearch 映射文档](https://opensearch.org/docs/latest/field-types/mappings/)：`_mapping` 响应结构，说明索引名顶层键与 `mappings` 层的位置。
- [Python 官方文档：and 短路](https://docs.python.org/3/reference/expressions.html#boolean-operations)：三层结构校验为什么不会因缺键抛 `KeyError`。

## 与主核 / AI 的关系

主核把索引类型与元信息放进系统目录，读取时用明确的类型字段而不是靠"某个键在不在"。对照这一页，四条工程启示值得记下：

1. **类型判定要有显式字段，而不是靠可选键的存在。** marqo 靠 `_meta.model` 在不在判断"是不是神经索引"，普通索引只要恰好也带同名键就会被误认。给 agent 设计对象分类时，应当有不可伪造的类型字段。

2. **异常分类应该是类型而不是文案。** 三个校验点共用一种异常类、只靠消息区分，让自动分派只能去解析自然语言。稳定的机器可读错误码能省掉一整类脆弱逻辑。

3. **读函数不要偷偷写状态。** `get_index_info` 名字像纯读，实际改写缓存。这类副作用应当在接口名或文档里写明，否则调用方很难推理"我这次读取改变了什么"。

4. **先校验、后写入。** 本函数所有校验通过后才写缓存，保证缓存里没有半反解记录。凡是"解析后写入共享状态"的路径，都要把校验放在写入之前。
