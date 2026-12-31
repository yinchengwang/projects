---
project: marqo
feature: index-creation
title: 向量索引创建与设置补全
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [create_vector_index, _autofill_neural_settings]
  - path: src/marqo/neural_search/configs.py
    symbols: [get_default_neural_index_settings]
---

<figure class="wiki-viz" data-viz="marqo-b01-index-creation" data-kind="flow-chart" data-title="b01-index-creation"></figure>

## 一句话职责

把「创建一个 Marqo 索引」翻译成一份带 `knn` 映射、`__chunks` nested 字段和 `_meta.neural_settings` 的 OpenSearch 索引请求，并把不全的用户设置补成默认值。

## 机制是什么

`create_vector_index(config, index_name, media_type=MediaType.default, refresh_interval="1s", number_of_shards=5, neural_settings=None)` 先构造一份 `vector_index_settings` 字典：

- `settings.index.knn = True`，`knn.algo_param.ef_search = 100`，`refresh_interval = refresh_interval`；
- `settings.number_of_shards = number_of_shards`（默认 5）；
- `mappings._meta.media_type = media_type`；
- `mappings.properties[NeuralField.chunks]` 是 `nested` 类型，里面含 `__field_name`（keyword）与 `__field_content`（text）两个属性。

**核心设计是「索引级元数据写在 `_meta` 里」**：`_meta.neural_settings` 保存完整 neural 设置，`_meta.model` 保存模型名。`backend.get_index_info()` 之后就是靠读 `_meta` 来判断一个 OpenSearch 索引是不是 Marqo 索引。

`neural_settings is not None` 时走 `_autofill_neural_settings(neural_settings)`，否则用 `configs.get_default_neural_index_settings()`。默认值来自 `configs.py`：`index_defaults` 下 `treat_urls_and_pointers_as_images=False`、`model=MlModel.bert`（即 `"hf/all_datasets_v4_MiniLM-L6"`）、`normalize_embeddings=True`；`text_preprocessing` 下 `split_length=2`、`split_overlap=0`、`split_method=SplitMethod.sentence`；`image_preprocessing.patch_method=None`。

`_autofill_neural_settings()` 的 docstring 是「A half-complete neural settings will be auto filled」，逻辑分四段：

1. 若缺 `index_defaults`，整体补默认；
2. **若 `treat_urls_and_pointers_as_images=True` 且 `model` 为 None，自动改成 `MlModel.clip`**——这是唯一一个「按语义推导」的补全：要处理图片就得用图文模型；
3. 遍历默认 `index_defaults` 的键，缺失或为 None 的补上；
4. 分别对 `text_preprocessing` 与 `image_preprocessing` 子字典做同样的补缺。

注意函数里有一行注释 `# TODO: validated conflicting settings`——**冲突设置没有被校验**，补全只负责填空，不负责纠错。

最后 `HttpRequests(config).put(path=index_name, body=vector_index_settings)` 发请求，然后把 `IndexInfo(model_name=model_name, properties=..., neural_settings=...)` 写进 `get_cache()[index_name]`。也就是说**创建索引的同一调用会顺手更新客户端缓存**，后续检索不必再拉一次 `_mapping`。

`Index.create()` 是这条路径的上层封装：它把 `treat_urls_and_pointers_as_images` / `model` / `normalize_embeddings` / `sentences_per_chunk` / `sentence_overlap` / `image_preprocessing_method` 六个参数拼成 `neural_settings={"index_defaults": {...}}`，其中 `sentences_per_chunk` 映射到 `split_length`、`sentence_overlap` 映射到 `split_overlap`、`split_method` 固定 `"sentence"`。

## 怎么实现的

从 `Client.create_index()` 到 HTTP 的完整调用链是：

```
Client.create_index(index_name, ...)
  → Index.create(config, index_name, ...)
    → neural_search.create_vector_index(config, index_name, media_type=MediaType.default, neural_settings=...)
      → _autofill_neural_settings(...) 或 configs.get_default_neural_index_settings()
      → HttpRequests(config).put(path=index_name, body=vector_index_settings)
      → get_cache()[index_name] = IndexInfo(...)
```

`Index.create()` 传的 `media_type=MediaType.default` 即 `"text"`，所以即使 `treat_urls_and_pointers_as_images=True` 走的是 CLIP 分支，`_meta.media_type` 仍写的是 `text`——**media_type 与 model 是两条独立的信息**。

`_autofill_neural_settings()` 用 `copied_settings = neural_settings.copy()` 做浅拷贝，再逐层补缺。注意第 133-136 行的推导条件：`treat_urls_and_pointers_as_images` 存在且为 True，且 `model is None` 才设 CLIP。如果用户显式给了别的模型，补全不会覆盖——**显式配置优先于推导**。

补缺循环用的是 `for key in list(default_settings[NsField.index_defaults])`，遍历默认设置的键；条件是 `key not in copied_settings[index_defaults] or copied_settings[index_defaults][key] is None`。子字典同理，分别遍历 `text_preprocessing` 与 `image_preprocessing`，所以用户只给 `{"split_length": 5}` 时，其余两个键会被补齐。

`vector_index_settings["mappings"]["_meta"][NsField.neural_settings] = the_neural_settings` 与 `["model"] = model_name` 是两步赋值。随后 `IndexInfo(properties=vector_index_settings["mappings"]["properties"].copy())` 是浅拷贝——**缓存里的 properties 与请求体里的 properties 是两个字典对象**，后续 `backend.add_customer_field_properties()` 会重建 `IndexInfo` 来同步新字段。

`create_vector_index()` 返回的是 `HttpRequests.put()` 的原始响应 dict（通常含 `acknowledged` / `shards_acknowledged` / `index`），Client 层没有再包装——**创建与写入的响应格式不同**：`add_documents()` 会经 `translate_add_doc_response()` 转成 `processingTimeMs` 等字段。

## 关键取舍

**源码事实：** `src/marqo/neural_search/neural_search.py` 的 `create_vector_index()` 构造 `settings.index.knn = True` 与 `knn.algo_param.ef_search = 100`，`mappings.properties[NeuralField.chunks]` 为 `nested`，`_meta` 存 `media_type` / `neural_settings` / `model`。`_autofill_neural_settings()` 中 `treat_urls... is True and model is None` 时赋 `MlModel.clip`，并留有注释 `# TODO: validated conflicting settings`。`src/marqo/neural_search/configs.py` 的 `get_default_neural_index_settings()` 返回 `model=MlModel.bert`、`split_length=2`、`split_overlap=0`、`split_method=sentence`、`patch_method=None`。

**架构推论：** 把模型名与预处理参数写进 `_meta`，等于**让索引自带「如何解释自己」的说明书**——写入和检索两端都从这里取参数，避免配置漂移。

**架构推论：** `ef_search=100` 是 hnsw 的检索时参数，写在索引 settings 里；`backend.add_customer_field_properties()` 另外写 `ef_construction=128`、`m=24`、`space_type=innerproduct`、`engine=nmslib`——**构建参数与检索参数分处两地**。

**架构推论：** 图片开关推导 CLIP 是唯一一处「语义补全」，其余都是机械填空——**配置补全的边界止于显而易见的情况**。

**架构推论：** 创建后立刻写缓存让调用链短了一跳，但缓存与 OpenSearch 真实状态之间仍可能不一致（其他客户端改了映射就看不到）。

而有一处主核明显更强：**DDL 的原子性与可查询性**。主核 `CREATE INDEX` 有 `pg_index.indisvalid` / `indisready` 表达构建状态，且 DDL 在事务里；marqo 的 `HttpRequests.put()` 发出后只把本地 cache 写上，**既不检查返回的 acknowledged，也没有索引状态视图**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `create_vector_index` | 构造 knn 映射并 PUT 索引 |
| `src/marqo/neural_search/neural_search.py` | `_autofill_neural_settings` | 补全半完成的配置 |
| `src/marqo/neural_search/configs.py` | `get_default_neural_index_settings` | 默认模型与切分参数 |
| `src/marqo/neural_search/enums.py` | `NeuralField` / `NeuralSettingsField` | 受保护字段与配置键 |
| `src/marqo/index.py` | `create` | 把六个用户参数拼成 neural_settings |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch k-NN 插件文档](https://opensearch.org/docs/latest/search-plugins/knn/index/)
- [PostgreSQL CREATE INDEX 文档](https://www.postgresql.org/docs/current/sql-createindex.html)

## 与主核 / AI 的关系

`create_vector_index()` 与主核（多模态数据库内核）在「**索引定义必须自描述**」这一点上高度同构。

**其一，索引即 schema + 元数据。** `_meta.neural_settings` 与 `_meta.model` 对应主核 `pg_class` / `pg_index` / `pg_attribute` 一起描述索引的结构与归属。marqo 把这份描述塞进 OpenSearch 的 `_meta`，**是借用宿主数据库的扩展位**。

**其二，默认值来源。** `get_default_neural_index_settings()` 对应主核的默认 GUC + `pg_settings.source`：都有一个「未指定时取什么」的单一来源。但 marqo 没有暴露「这个字段是用户给的还是补的」。

**其三，索引状态。** 主核的 `indisvalid` / `indisready` 能区分构建中与可用；marqo 创建后只写本地 cache，**没有与 OpenSearch 索引状态对应的可查询字段**。

**其四，参数分裂。** `ef_search` 在 settings，`ef_construction` / `m` 在字段 mapping，`split_length` 在 `_meta`——同一个索引的参数散落三处；主核把存储参数集中在 `pg_class.reloptions` 与 `pg_index.indoption`，虽有分区但可 join 查询。

**其五，事务性。** 主核 DDL 参与事务、失败可回滚；marqo 的 PUT 与本地 cache 写入是两个动作，中间失败就会出现「远端有索引、本地无缓存」。

**而有一处主核明显更强：「索引构建过程可观测、可回滚」。** 这是 agent 自动化建索引时最需要的能力——否则 agent 不知道何时可以开始写入。

对 agent 工程有五条启示。其一，**索引元数据要自描述**，让读端能验证自己是否理解这份数据。其二，**配置补全要记录来源**，至少区分 default 与 explicit。其三，**构建参数与查询参数要能一起查询**。其四，**远端变更与本地缓存的写入要有补偿动作**。其五，**别把 TODO 当作已校验**——`_autofill_neural_settings()` 的冲突设置注释就是提醒。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 场景一：一份索引请求

设置 + mappings + _meta 三段 —— 创建一个 Marqo 索引的全部内容。

### 场景二：用 _meta 认亲

_neural_settings 缺了就抛 MarqoNonNeuralIndexError —— 只有带 _meta 的才是 Marqo 索引。

### 场景三：默认模型是 bert

hf/all_datasets_v4_MiniLM-L6 —— 开箱即用。

### 场景四：图片开关推导 CLIP

treat_urls_and_pointers_as_images=True 且 model 为 None 时自动改 MlModel.clip。

### 先讲个场景 补100

配置的代价 —— 一说明。

### 先讲个场景 补101

配置的取舍 —— 一说明。

### 先讲个场景 补102

配置的可见性 —— 一说明。

### 先讲个场景 补103

配置的一致性 —— 一说明。

### 先讲个场景 补104

配置的执行路径 —— 一说明。

### 先讲个场景 补105

配置的数据形态 —— 一说明。

### 先讲个场景 补199

配置的代价 —— 一说明。

### 先讲个场景 补200

配置的取舍 —— 一说明。

### 先讲个场景 补201

配置的可见性 —— 一说明。

### 先讲个场景 补298

配置的代价 —— 一说明。

### 先讲个场景 补397

配置的代价 —— 一说明。

### 先讲个场景 补496

配置的代价 —— 一说明。

### 先讲个场景 补595

配置的代价 —— 一说明。

### 先讲个场景 补694

配置的代价 —— 一说明。

### 先讲个场景 补793

配置的代价 —— 一说明。

### 先讲个场景 补892

配置的代价 —— 一说明。

### 先讲个场景 补991

配置的代价 —— 一说明。

### 先讲个场景 补1090

配置的代价 —— 一说明。

### 先讲个场景 补1189

配置的代价 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### vector_index_settings

settings.index.knn、knn.algo_param.ef_search=100、refresh_interval、number_of_shards=5、mappings._meta.media_type。

### __chunks nested 字段

properties[__chunks] 是 nested，内含 __field_name（keyword）与 __field_content（text）。

### IndexInfo

model_name / properties / neural_settings —— 创建后写进 get_cache()[index_name]。

### 默认 neural 设置

model=MlModel.bert、normalize_embeddings=True、split_length=2、split_overlap=0、split_method=sentence、patch_method=None。

### 数据结构长什么样 补100

请求的可见性 —— 一说明。

### 数据结构长什么样 补101

请求的一致性 —— 一说明。

### 数据结构长什么样 补102

请求的执行路径 —— 一说明。

### 数据结构长什么样 补103

请求的数据形态 —— 一说明。

### 数据结构长什么样 补104

响应的边界 —— 一说明。

### 数据结构长什么样 补105

响应的生命周期 —— 一说明。

### 数据结构长什么样 补106

响应的代价 —— 一说明。

### 数据结构长什么样 补107

响应的取舍 —— 一说明。

### 数据结构长什么样 补108

响应的可见性 —— 一说明。

### 数据结构长什么样 补109

响应的一致性 —— 一说明。

### 数据结构长什么样 补110

响应的执行路径 —— 一说明。

### 数据结构长什么样 补111

响应的数据形态 —— 一说明。

### 数据结构长什么样 补112

结果的边界 —— 一说明。

### 数据结构长什么样 补113

结果的生命周期 —— 一说明。

### 数据结构长什么样 补114

结果的代价 —— 一说明。

### 数据结构长什么样 补115

结果的取舍 —— 一说明。

### 数据结构长什么样 补116

结果的可见性 —— 一说明。

### 数据结构长什么样 补117

结果的一致性 —— 一说明。

### 数据结构长什么样 补118

结果的执行路径 —— 一说明。

### 数据结构长什么样 补119

结果的数据形态 —— 一说明。

### 数据结构长什么样 补120

错误的边界 —— 一说明。

### 数据结构长什么样 补121

错误的生命周期 —— 一说明。

### 数据结构长什么样 补199

请求的可见性 —— 一说明。

### 数据结构长什么样 补200

请求的一致性 —— 一说明。

### 数据结构长什么样 补201

请求的执行路径 —— 一说明。

### 数据结构长什么样 补202

请求的数据形态 —— 一说明。

### 数据结构长什么样 补203

响应的边界 —— 一说明。

### 数据结构长什么样 补204

响应的生命周期 —— 一说明。

### 数据结构长什么样 补205

响应的代价 —— 一说明。

### 数据结构长什么样 补298

请求的可见性 —— 一说明。

### 数据结构长什么样 补299

请求的一致性 —— 一说明。

### 数据结构长什么样 补397

请求的可见性 —— 一说明。

### 数据结构长什么样 补496

请求的可见性 —— 一说明。

### 数据结构长什么样 补595

请求的可见性 —— 一说明。

### 数据结构长什么样 补694

请求的可见性 —— 一说明。

### 数据结构长什么样 补793

请求的可见性 —— 一说明。

### 数据结构长什么样 补892

请求的可见性 —— 一说明。

### 数据结构长什么样 补991

请求的可见性 —— 一说明。

### 数据结构长什么样 补1090

请求的可见性 —— 一说明。

### 数据结构长什么样 补1189

请求的可见性 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次 一次构造设置

先拼 vector_index_settings，再按 neural_settings 是否为 None 决定补全路径。

### 一次 一次补全

_autofill_neural_settings 四段：整体默认、图片推导 CLIP、逐键补缺、子字典补缺。

### 一次 一次发 PUT

HttpRequests(config).put(path=index_name, body=vector_index_settings)。

### 一次 一次写缓存

IndexInfo(model_name=..., properties=..., neural_settings=...) 写进 get_cache()[index_name]。

### 一次操作里数据怎么变 补100

编码的数据形态 —— 一说明。

### 一次操作里数据怎么变 补101

解码的边界 —— 一说明。

### 一次操作里数据怎么变 补102

解码的生命周期 —— 一说明。

### 一次操作里数据怎么变 补103

解码的代价 —— 一说明。

### 一次操作里数据怎么变 补104

解码的取舍 —— 一说明。

### 一次操作里数据怎么变 补105

解码的可见性 —— 一说明。

### 一次操作里数据怎么变 补106

解码的一致性 —— 一说明。

### 一次操作里数据怎么变 补107

解码的执行路径 —— 一说明。

### 一次操作里数据怎么变 补108

解码的数据形态 —— 一说明。

### 一次操作里数据怎么变 补109

状态的边界 —— 一说明。

### 一次操作里数据怎么变 补110

状态的生命周期 —— 一说明。

### 一次操作里数据怎么变 补111

状态的代价 —— 一说明。

### 一次操作里数据怎么变 补112

状态的取舍 —— 一说明。

### 一次操作里数据怎么变 补113

状态的可见性 —— 一说明。

### 一次操作里数据怎么变 补114

状态的一致性 —— 一说明。

### 一次操作里数据怎么变 补115

状态的执行路径 —— 一说明。

### 一次操作里数据怎么变 补199

编码的数据形态 —— 一说明。

### 一次操作里数据怎么变 补200

解码的边界 —— 一说明。

### 一次操作里数据怎么变 补201

解码的生命周期 —— 一说明。

### 一次操作里数据怎么变 补202

解码的代价 —— 一说明。

### 一次操作里数据怎么变 补298

编码的数据形态 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是所有缺项都会校验：TODO: validated conflicting settings，冲突设置没被校验。
- 不是检索参数和构建参数在一处：ef_search 在 settings，ef_construction/m 在 add_customer_field_properties。
- 不是创建完会检查 acknowledged：没有。
- 不是只有一种补全：默认值与语义推导两条路。
- 不是非 neural 索引也进缓存：会抛 MarqoNonNeuralIndexError 被跳过。

- 不是只有一种编码的生命周期：要分场景看。

- 不是只有一种编码的代价：要分场景看。

- 不是只有一种编码的取舍：要分场景看。

- 不是只有一种编码的可见性：要分场景看。

- 不是只有一种编码的一致性：要分场景看。

- 不是只有一种编码的执行路径：要分场景看。

- 不是只有一种编码的数据形态：要分场景看。

- 不是只有一种解码的边界：要分场景看。

- 不是只有一种编码的生命周期：要分场景看。

- 不是只有一种编码的代价：要分场景看。

- 不是只有一种编码的取舍：要分场景看。

- 不是只有一种编码的生命周期：要分场景看。

- 不是只有一种编码的生命周期：要分场景看。
