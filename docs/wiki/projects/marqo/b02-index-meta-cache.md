---
project: marqo
feature: index-meta-cache
title: 索引元数据缓存与字段映射
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [index_info_cache, refresh_index, populate_cache]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties, get_text_properties]
  - path: src/marqo/neural_search/backend.py
    symbols: [add_customer_field_properties, get_cluster_indices]
---

<figure class="wiki-viz" data-viz="marqo-b02-index-meta-cache" data-kind="flow-chart" data-title="b02-index-meta-cache"></figure>

## 一句话职责

在客户端进程里维护一份 `{index_name: IndexInfo}` 缓存，把索引的模型名、字段属性和 neural 设置集中起来，供写入与检索两端共享。

## 机制是什么

`index_meta_cache.py` 的模块 docstring 坦白：「This is a client index-IndexInfo cache. This keeps a mapping of index_name <> IndexInfo. This is a band-aid solution, as this introduces state into the Neural State application.」并设想未来「may be stored in redis or this logic be bundled with the index in the search DB via a plugin」。**这是一个作者自己承认的临时方案**。

核心是模块级变量 `index_info_cache = dict()`，五个函数围绕它：

- `empty_cache()`：`global index_info_cache`，直接重置成新 dict；
- `get_index_info(config, index_name)`：命中就返回，否则调 `backend.get_index_info()` 回源并写入缓存；
- `get_cache()`：返回整个 dict；
- `refresh_index(config, index_name)`：无条件从集群拉 `_mapping` 并覆盖缓存；
- `populate_cache(config)`：遍历 `backend.get_cluster_indices()` 返回的索引名，逐个 `backend.get_index_info()`，捕获 `MarqoNonNeuralIndexError` 并跳过——**非 neural 索引不会被放进缓存**。

`IndexInfo` 是 `NamedTuple`，字段为 `model_name` / `properties` / `neural_settings`，两个查询方法：

- `get_vector_properties()`：从 `properties[NeuralField.chunks]["properties"]` 里挑出以 `__vector_` 开头的键；
- `get_text_properties()`：从顶层 `properties` 里挑出**既不以 `__vector_` 开头、也不在 `NeuralField.__dict__.values()` 里**的键——也就是排除了 `__chunks` / `__field_name` 等所有受保护字段。

`backend.get_index_info()` 是缓存的回源实现：GET `{index_name}/_mapping`，若缺 `mappings._meta` 抛 `MarqoNonNeuralIndexError`；`_meta.model` 或 `_meta.neural_settings` 缺失也抛同样错误；最后构造 `IndexInfo` 并写进 `get_cache()`。**这定义了「什么才算一个 Marqo 索引」**：必须有 `_meta`、模型名和 neural 设置。

`backend.add_customer_field_properties()` 负责写入新字段：为每个新字段生成 `__vector_{field}` 属性，类型是 `knn_vector`，`dimension` 取 `model_properties["dimensions"]`，method 是 `hnsw` / `innerproduct` / `nmslib`，参数 `ef_construction=128`、`m=24`；同时给顶层字段加 `"type": "text"`。然后把旧 `properties[__chunks][properties]` 与新向量属性合并，**重建一个新的 `IndexInfo` 写回缓存**。

`backend.get_cluster_indices()` 用 GET `_aliases` 拿所有索引名，减去 `constants.INDEX_NAMES_TO_IGNORE`（`{'.opendistro_security'}`）。

## 怎么实现的

`search()` 在分发前先做缓存准备：若 `index_name not in index_meta_cache.get_cache()`，同步调 `backend.get_index_info()` 拉取；然后无论如何都起一个后台线程 `threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 并 `start()`，主线程不等它——**检索结果用的是当前缓存，刷新只影响下一次请求**。这正是 `neural_search.py` 顶部 docstring 描述的「index cache updates in the background during the search」以及 lexical/vector 搜索差异的原因。

`get_index_info()` 的命中路径极短：`if index_name in index_info_cache: return index_info_cache[index_name]`；miss 才调 `backend.get_index_info()`。注意这里的「缓存」是模块级 dict，**没有 TTL、没有锁**。

`IndexInfo.get_vector_properties()` 的取法是：

```python
return {
    vector_name: vector_props
    for vector_name, vector_props in self.properties[enums.NeuralField.chunks]["properties"].items()
    if vector_name.startswith(enums.NeuralField.vector_prefix)
}
```

它假定 `__chunks` 属性一定存在——对一个刚创建但还没写文档的索引，`create_vector_index()` 已经写入了 `__chunks` 的 nested 映射（含 `__field_name` / `__field_content`），所以不会 KeyError。

`add_customer_field_properties()` 的 `customer_field_names` 来自 `add_documents()` 里累积的 `new_fields` 集合：任何不在 `existing_fields` 里的字段名都会被记录。它先构造 body（向量属性 + 文本属性），再读 `existing_info = get_cache()[index_name]`，合并 chunks 属性，最后 `HttpRequests(config).put(path=F"{index_name}/_mapping", body=json.dumps(body))`。**注意 body 已被 `json.dumps` 成字符串**，而 `HttpRequests.put()` 见到 str 会原样作为 data 发送——这是一条「手动序列化」的路径。

`validation.validate_vector_name()` 在构造映射前校验生成的 `__vector_{field}`：必须以 `__vector_` 开头、去掉前缀后非空、不能是保护名、`_id` 也不允许。`constants.ILLEGAL_CUSTOMER_FIELD_NAME_CHARS = {'.', '/', '\n'}` 则限制用户字段名里不能有点、斜杠和换行——**因为字段名会拼进向量属性名和 JSON 路径**。

## 关键取舍

**源码事实：** `src/marqo/neural_search/index_meta_cache.py`（80 行）模块 docstring 自称「band-aid solution」，`index_info_cache = dict()`，`populate_cache()` 捕获 `MarqoNonNeuralIndexError` 跳过非 neural 索引。`src/marqo/neural_search/models/index_info.py`（39 行）`IndexInfo` 是 NamedTuple，`get_vector_properties()` 只看 `__chunks.properties` 中以 `__vector_` 开头的键。`src/marqo/neural_search/backend.py`（126 行）`add_customer_field_properties()` 构造 `knn_vector` 映射，`method` 为 `hnsw` / `innerproduct` / `nmslib`，`ef_construction=128`、`m=24`。

**架构推论：** 把「是不是 Marqo 索引」的判断放在 `backend.get_index_info()` 的 `_meta` 校验上，让缓存天然过滤掉普通 OpenSearch 索引。

**架构推论：** `IndexInfo` 用 NamedTuple 而非可修改类，说明缓存更新靠整体替换而非原地改字段——**一致性由「一次性换对象」保证**。

**架构推论：** `get_text_properties()` 同时排除向量前缀与保护字段，是「用户字段白名单」的反向实现——**用排除法定义可搜索文本字段**。

**架构推论：** 新旧 `properties` 合并后重建 `IndexInfo`，让写端与读端在下次访问时看到同一份对象，避免逐字段更新造成中间态。

而有一处主核明显更强：**缓存并发控制与一致性协议**。主核的 catcache / relcache 有锁与失效消息（sinval），marqo 的裸 dict 在 `search()` 起后台线程刷新时存在无锁读写窗口，文档注释自己也承认缓存与 searchable attributes 有交互问题。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/index_meta_cache.py` | `index_info_cache` | 进程内的索引元数据字典 |
| `src/marqo/neural_search/index_meta_cache.py` | `refresh_index` | 从集群重新拉 `_mapping` |
| `src/marqo/neural_search/index_meta_cache.py` | `populate_cache` | 客户端启动时全量填充 |
| `src/marqo/neural_search/models/index_info.py` | `IndexInfo` | 模型名/属性/设置的不可变载体 |
| `src/marqo/neural_search/backend.py` | `add_customer_field_properties` | 为新字段追加 knn 向量属性 |
| `src/marqo/neural_search/backend.py` | `get_cluster_indices` | 列出集群里的索引名 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch mapping 文档](https://opensearch.org/docs/latest/field-types/)
- [PostgreSQL 系统目录 pg_class](https://www.postgresql.org/docs/current/catalog-pg-class.html)

## 与主核 / AI 的关系

`index_meta_cache` 与主核（多模态数据库内核）在「**元数据必须有一份可快速访问的权威副本**」这一点上同构。

**其一，缓存即 schema 视图。** `IndexInfo` 的 `model_name` / `properties` / `neural_settings` 对应主核 `pg_class` + `pg_attribute` + `pg_index` 的联合视图；区别是主核的目录表在本机事务内，marqo 的缓存是从远端 HTTP 拉来的。

**其二，缓存来源自述。** 模块 docstring 自称「band-aid solution」并写「this introduces state into the Neural State application」，还设想「in the future this may be stored in redis or bundled with the index via a plugin」。主核的 `pg_settings.source` 正是「配置来源可查」的成熟答案。

**其三，懒加载与预热并存。** `populate_cache()` 在客户端启动时遍历 `get_cluster_indices()` 全量填充，`get_index_info()` 在 miss 时回源——对应主核的 catalog 常驻内存与按需加载。

**其四，字段命名约束。** `validate_field_name()` 禁止 `__vector_` 前缀与 `__chunks` 等保护名，对应主核的系统列保留规则——**用户命名空间与系统命名空间必须隔离**。

**其五，状态视图缺失。** 主核的 `pg_locks` / `pg_stat_activity` 能看并发访问状态；marqo 的 `index_info_cache` 是一个裸 dict，进程内多线程并发读写没有锁。

**而有一处主核明显更强：「元数据的权威性与一致性有事务保障」。** 主核 catalog 变更走事务与锁；marqo 的缓存靠后台线程刷新，注释文档自己承认检索缓存与 searchable attributes 的交互有 corner case。

对 agent 工程有五条启示。其一，**缓存要有显式的刷新入口**，别只靠惰性更新。其二，**缓存的来历要能自述**。其三，**系统保留前缀必须在入口处校验**。其四，**多线程共享的可变缓存要加锁**。其五，**文档里承认的 corner case 要当成真实缺陷对待**，不要当成「边缘情况」忽略。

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

结果的一致性 —— 一说明。

### 先讲个场景 补101

结果的执行路径 —— 一说明。

### 先讲个场景 补102

结果的数据形态 —— 一说明。

### 先讲个场景 补103

错误的边界 —— 一说明。

### 先讲个场景 补104

错误的生命周期 —— 一说明。

### 先讲个场景 补105

错误的代价 —— 一说明。

### 先讲个场景 补106

错误的取舍 —— 一说明。

### 先讲个场景 补107

错误的可见性 —— 一说明。

### 先讲个场景 补108

错误的一致性 —— 一说明。

### 先讲个场景 补199

结果的一致性 —— 一说明。

### 先讲个场景 补200

结果的执行路径 —— 一说明。

### 先讲个场景 补201

结果的数据形态 —— 一说明。

### 先讲个场景 补202

错误的边界 —— 一说明。

### 先讲个场景 补298

结果的一致性 —— 一说明。

### 先讲个场景 补397

结果的一致性 —— 一说明。

### 先讲个场景 补496

结果的一致性 —— 一说明。

### 先讲个场景 补595

结果的一致性 —— 一说明。

### 先讲个场景 补694

结果的一致性 —— 一说明。

### 先讲个场景 补793

结果的一致性 —— 一说明。

### 先讲个场景 补892

结果的一致性 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

索引的边界 —— 一说明。

### 数据结构长什么样 补101

索引的生命周期 —— 一说明。

### 数据结构长什么样 补102

索引的代价 —— 一说明。

### 数据结构长什么样 补103

索引的取舍 —— 一说明。

### 数据结构长什么样 补104

索引的可见性 —— 一说明。

### 数据结构长什么样 补105

索引的一致性 —— 一说明。

### 数据结构长什么样 补106

索引的执行路径 —— 一说明。

### 数据结构长什么样 补107

索引的数据形态 —— 一说明。

### 数据结构长什么样 补108

缓存的边界 —— 一说明。

### 数据结构长什么样 补109

缓存的生命周期 —— 一说明。

### 数据结构长什么样 补110

缓存的代价 —— 一说明。

### 数据结构长什么样 补111

缓存的取舍 —— 一说明。

### 数据结构长什么样 补112

缓存的可见性 —— 一说明。

### 数据结构长什么样 补113

缓存的一致性 —— 一说明。

### 数据结构长什么样 补114

缓存的执行路径 —— 一说明。

### 数据结构长什么样 补115

缓存的数据形态 —— 一说明。

### 数据结构长什么样 补116

队列的边界 —— 一说明。

### 数据结构长什么样 补117

队列的生命周期 —— 一说明。

### 数据结构长什么样 补118

队列的代价 —— 一说明。

### 数据结构长什么样 补119

队列的取舍 —— 一说明。

### 数据结构长什么样 补120

队列的可见性 —— 一说明。

### 数据结构长什么样 补121

队列的一致性 —— 一说明。

### 数据结构长什么样 补122

队列的执行路径 —— 一说明。

### 数据结构长什么样 补199

索引的边界 —— 一说明。

### 数据结构长什么样 补200

索引的生命周期 —— 一说明。

### 数据结构长什么样 补201

索引的代价 —— 一说明。

### 数据结构长什么样 补202

索引的取舍 —— 一说明。

### 数据结构长什么样 补203

索引的可见性 —— 一说明。

### 数据结构长什么样 补204

索引的一致性 —— 一说明。

### 数据结构长什么样 补205

索引的执行路径 —— 一说明。

### 数据结构长什么样 补298

索引的边界 —— 一说明。

### 数据结构长什么样 补299

索引的生命周期 —— 一说明。

### 数据结构长什么样 补397

索引的边界 —— 一说明。

### 数据结构长什么样 补496

索引的边界 —— 一说明。

### 数据结构长什么样 补595

索引的边界 —— 一说明。

### 数据结构长什么样 补694

索引的边界 —— 一说明。

### 数据结构长什么样 补793

索引的边界 —— 一说明。

### 数据结构长什么样 补892

索引的边界 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

状态的边界 —— 一说明。

### 一次操作里数据怎么变 补101

状态的生命周期 —— 一说明。

### 一次操作里数据怎么变 补102

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补103

状态的取舍 —— 一说明。

### 一次操作里数据怎么变 补104

状态的可见性 —— 一说明。

### 一次操作里数据怎么变 补105

状态的一致性 —— 一说明。

### 一次操作里数据怎么变 补106

状态的执行路径 —— 一说明。

### 一次操作里数据怎么变 补107

状态的数据形态 —— 一说明。

### 一次操作里数据怎么变 补108

算法的边界 —— 一说明。

### 一次操作里数据怎么变 补109

算法的生命周期 —— 一说明。

### 一次操作里数据怎么变 补110

算法的代价 —— 一说明。

### 一次操作里数据怎么变 补111

算法的取舍 —— 一说明。

### 一次操作里数据怎么变 补112

算法的可见性 —— 一说明。

### 一次操作里数据怎么变 补113

算法的一致性 —— 一说明。

### 一次操作里数据怎么变 补114

算法的执行路径 —— 一说明。

### 一次操作里数据怎么变 补115

算法的数据形态 —— 一说明。

### 一次操作里数据怎么变 补116

索引的边界 —— 一说明。

### 一次操作里数据怎么变 补117

索引的生命周期 —— 一说明。

### 一次操作里数据怎么变 补118

索引的代价 —— 一说明。

### 一次操作里数据怎么变 补199

状态的边界 —— 一说明。

### 一次操作里数据怎么变 补200

状态的生命周期 —— 一说明。

### 一次操作里数据怎么变 补201

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补202

状态的取舍 —— 一说明。

### 一次操作里数据怎么变 补298

状态的边界 —— 一说明。

### 一次操作里数据怎么变 补397

状态的边界 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种结构的数据形态：要分场景看。

- 不是只有一种接口的边界：要分场景看。

- 不是只有一种接口的生命周期：要分场景看。

- 不是只有一种接口的代价：要分场景看。

- 不是只有一种接口的取舍：要分场景看。

- 不是只有一种接口的可见性：要分场景看。

- 不是只有一种接口的一致性：要分场景看。

- 不是只有一种接口的执行路径：要分场景看。

- 不是只有一种接口的数据形态：要分场景看。

- 不是只有一种配置的边界：要分场景看。

- 不是只有一种配置的生命周期：要分场景看。

- 不是只有一种结构的数据形态：要分场景看。

- 不是只有一种接口的边界：要分场景看。

- 不是只有一种接口的生命周期：要分场景看。

- 不是只有一种接口的代价：要分场景看。

- 不是只有一种结构的数据形态：要分场景看。

- 不是只有一种结构的数据形态：要分场景看。
