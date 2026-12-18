---
project: chroma
feature: collection-sync-api
title: Collection 同步集合 API：门面只攒请求，参数校验与嵌入都收在 CollectionCommon
page_type: feature
schema_version: 2
refs:
  - path: chromadb/api/models/Collection.py
    symbols: [Collection, add, get, query, update, upsert, delete, peek, count, modify, fork]
  - path: chromadb/api/models/CollectionCommon.py
    symbols: [CollectionCommon, validation_context, _validate_and_prepare_add_request, _validate_and_prepare_get_request, _validate_and_prepare_query_request, _validate_and_prepare_update_request, _validate_and_prepare_upsert_request, _validate_and_prepare_delete_request, _embed_record_set, _embed]
  - path: chromadb/api/types.py
    symbols: [AddRequest, QueryRequest, GetRequest, DeleteRequest, normalize_insert_record_set, validate_insert_record_set, validate_record_set_contains_any, validate_record_set_for_embedding]
---

# Collection 同步集合 API：门面只攒请求，参数校验与嵌入都收在 CollectionCommon

## 先讲个场景

用户拿到一个 `Collection` 对象后，真正天天调的就那几个方法：`add` 写一批、`upsert` 写或改、`query` 查最近邻、`get` 按条件取、`delete` 删。直觉上这些方法应该直接发请求给后端，但实际用起来会碰到一连串「在发请求之前就该拦住」的错误：`add` 只给了 `documents` 没给 `ids`、`embeddings` 与 `documents` 同时传了、`include=["distances"]` 传给 `get`、`delete` 什么条件都没给、`limit` 单独传却没有任何 `where`。这些错误如果发到服务端再返回，既浪费一次网络往返，也拿不到清晰的「哪个参数错了」提示。

Chroma 的解法是把 `Collection` 做成一层很薄的同步门面：每个方法只做三件事——把参数交给 `CollectionCommon` 的 `_validate_and_prepare_*_request` 做规范化与校验、必要时调嵌入函数把文档算成向量、然后调 `self._client._xxx(...)` 发出去并转换返回结构。所有校验规则、记录集展开、嵌入函数分派都集中在父类 `CollectionCommon` 里，`Collection` 只负责对外签名与转发。这一页讲清这套分层：为什么 `Collection` 与 `CollectionCommon` 要拆开、五个方法各自在什么条件下报错、`add` 与 `upsert` 差在哪、以及嵌入函数是在客户端这一侧被调用的。

## 一句话职责

`Collection` 继承 `CollectionCommon[ServerAPI]`，把 `add` / `upsert` / `update` / `query` / `get` / `delete` 的原始参数交给父类对应的 `_validate_and_prepare_*_request` 做规范化（`OneOrMany` 展开、记录集组装、校验）与按需嵌入，再以 `self._client._xxx(...)` 发给后端并转换响应；它不直接拼 HTTP、不直接读写存储，也不做后端能力探测。

## 机制是什么

### 它解决什么

**第一，把「参数错误」挡在网络之前。** `_validate_and_prepare_add_request` 依次调 `normalize_insert_record_set`、`validate_insert_record_set`、`validate_record_set_contains_any(contains_any={"ids"})`；`_validate_and_prepare_query_request` 调 `validate_base_record_set`、`validate_filter_set`、`validate_include`、`validate_n_results`；`_validate_and_prepare_delete_request` 直接检查「至少给一个条件」「limit 只能配合 where」。这些检查都在本地同步完成，失败抛 `ValueError` / `TypeError`，不产生任何请求。

**第二，统一处理「传文本还是传向量」。** 五个写/查方法都接受 `embeddings`、`documents`、`images`、`uris` 等多种输入。`normalize_insert_record_set` 与 `normalize_base_record_set` 把它们整理成统一的记录集字典；若 `embeddings` 为空，就调 `validate_record_set_for_embedding` 确认至少有一个可嵌入字段，再走 `_embed_record_set` 用集合的嵌入函数算向量。业务代码因此不必自己管理「有向量就用、没向量就现算」的分支。

**第三，把错误上下文补到异常里。** `validation_context("add")` 是一个装饰器，包住每个校验方法：捕获异常后把方法名追加到错误消息末尾（`... in add.`）。同一个 `validate_ids` 报错在 `add` 与 `delete` 里抛出的消息能区分是哪个入口触发的。

**第四，为同步与异步两套门面共用一份逻辑。** `CollectionCommon` 是泛型 `Generic[ClientT]`，`Collection` 用 `ServerAPI` 实例化，`AsyncCollection` 用 `AsyncServerAPI` 实例化。校验与请求组装逻辑只写一份，差别只在 `_client` 的方法是不是 `async`。

### 它不解决什么

**其一，不做业务级唯一性检查。** `add` 的 docstring 说「如果 ID 已存在抛 `ValueError`」，但客户端校验只保证 `ids` 存在且合法，真正的「已存在」判定在后端存储侧；客户端不预读集合去查重。

**其二，不校验嵌入向量的维度与集合现有维度是否一致。** 维度匹配由后端/索引层判定，客户端只校验嵌入函数返回数量与输入条数一致（`_embed_record_set` 里对 sparse 嵌入的条数检查是少数例外）。

**其三，不重试也不缓存。** 每个方法一次调用只发一次 `_client._xxx`，重试、连接池、序列化都在客户端后端实现里（`HttpClient` 或 `RustBindingsAPI`），`Collection` 不参与。

**其四，不负责事务。** 需要条件事务时用户要显式调 `collection.conditional()` 拿到 `ConditionalCollectionTransaction`，普通的 `add` / `upsert` 每次都是独立请求。

### 上下游是谁

上游是用户代码与 `Client.create_collection` / `get_collection` 返回的 `Collection` 实例；实例上持有 `_client`（实现 `ServerAPI` 的客户端后端）、`_model`（`CollectionModel`，含 id / name / metadata / configuration / schema / dimension 等）与 `_embedding_function`。下游是 `_client._add` / `_get` / `_query` / `_upsert` / `_update` / `_delete`：同步实现可能是 `HttpClient`（发 HTTP）、`RustBindingsAPI`（本地嵌入式）或测试替身。返回结果再经 `_transform_get_response` / `_transform_query_response` / `_transform_peek_response` 补齐 `data` 字段（按 `uris` 用 `_data_loader` 加载图片等）。

<figure class="wiki-viz" data-viz="chroma-collection-arch-layers" data-kind="arch-layers" data-title="Collection 所在的架构层次"></figure>

## 数据结构长什么样

### CollectionCommon 持有的四个实例字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `_model` | `CollectionModel` | 集合身份与配置：id、name、metadata、configuration、schema、dimension 等 |
| `_client` | `ClientT`（`ServerAPI` 或 `AsyncServerAPI`） | 真正发请求的后端；`Collection` 全部 `self._client._xxx(...)` 调它 |
| `_embedding_function` | `Optional[EmbeddingFunction[Embeddable]]` | 构造时可传，默认 `DefaultEmbeddingFunction()`；`None` 表示不提供默认嵌入 |
| `_data_loader` | `Optional[DataLoader[Loadable]]` | `include=["data"]` 或 `uris` 输入时用来把 URI 加载成可嵌入对象 |

`CollectionCommon.__init__` 在存完这四个字段后立刻调 `validate_embedding_function(embedding_function)` 检查嵌入函数的签名是否符合协议；不合法在构造集合对象时就抛错，而不是等第一次 `add` 才炸。

### 记录集与请求体的形状

写路径的中间结构是记录集字典，键为 `ids` / `embeddings` / `metadatas` / `documents` / `images` / `uris`，每个值都被规范成等长的列表（`normalize_insert_record_set` 把 `OneOrMany` 展开）。校验后组装成请求字典/对象：`AddRequest`、`UpsertRequest`、`UpdateRequest`、`QueryRequest`、`GetRequest`、`DeleteRequest`。这些请求结构只带本次调用需要的字段，例如 `GetRequest` 有 `ids` / `where` / `where_document` / `include`，`DeleteRequest` 有 `ids` / `where` / `where_document` / `limit`，`QueryRequest` 有 `embeddings` / `ids` / `where` / `where_document` / `include` / `n_results`。

### 属性访问器如何映射到 _model

`Collection.id` / `name` / `metadata` / `configuration` / `schema` / `dimension` 等属性都从 `self._model` 读；`Collection.count` 与 `get_indexing_status` 则直接转发 `self._client._count` / `_get_indexing_status`。`Collection` 自身几乎不存额外状态，所有方法最终都以 `collection_id=self.id, tenant=self.tenant, database=self.database` 三个坐标定位集合——这三个值同样来自 `_model`，保证跨租户/多库时不会串集合。

### CollectionCommon 的方法族：一类准备、一类嵌入、一类转换

把 `CollectionCommon` 的方法按职责分，能看清它的三个簇。**准备簇**是六个 `_validate_and_prepare_*_request`：add / get / query / update / upsert / delete，每个都接收原始 kwargs，先调 `normalize_insert_record_set` 或 `normalize_base_record_set` 或 `maybe_cast_one_to_many` 做展开，再调若干 `validate_*`，最后返回对应的 `*Request` 字典。**嵌入簇**是 `_embed_record_set`、`_embed`、`_sparse_embed` 与 `_apply_sparse_embeddings_to_metadatas`：前者选第一个非空的 embeddable 字段，`_embed` 按五级顺序挑嵌入函数，`_sparse_embed` 对称处理稀疏向量，`_apply_sparse_embeddings_to_metadatas` 把稀疏向量写进 metadata 副本并重新 `validate_metadatas`。**转换簇**是 `_transform_get_response` / `_transform_query_response` / `_transform_peek_response`：按 `include` 是否含 `"data"` 用 `_data_loader` 加载 URI 并填回 `data` 字段。

### 请求结构字典的键

每个准备方法返回的请求结构是一个 `TypedDict`（运行期就是 dict）：`AddRequest` 的键是 `ids` / `embeddings` / `metadatas` / `documents` / `uris`；`QueryRequest` 的键是 `embeddings` / `ids` / `where` / `where_document` / `include` / `n_results`；`GetRequest` 的键是 `ids` / `where` / `where_document` / `include`；`DeleteRequest` 的键是 `ids` / `where` / `where_document` / `limit`。`Collection` 的方法随后用 `request["ids"]` 这样按名取值传给 `_client._xxx`，所以键名就是门面与后端之间的契约——改名要同时改准备函数、门面转发与后端签名三处。`include` 是 `List[str]`，`get` 与 `query` 都会在含 `"data"` 时把 `"uris"` 追加进去（若尚未包含），这个追加发生在准备阶段，所以 `_client` 收到的是已经补过 `uris` 的列表。

### _model 与属性

`_model` 是 `chromadb.types.Collection`，包含 `id`、`name`、`metadata`、`configuration`、`schema`、`dimension`、`tenant`、`database` 等字段。`Collection` 把 `id` 等暴露成属性，方便调用方读取；`CollectionCommon` 内部则直接用 `self._model` 或 `self.configuration` / `self.schema` 判断嵌入函数来源。集合对象的生命周期由客户端管理（`create_collection` 返回新实例，`get_collection` 返回已有实例），`Collection` 本身不缓存查询结果也不持有后端连接。

<figure class="wiki-viz" data-viz="chroma-collection-add-sequence" data-kind="sequence-diagram" data-title="Collection.add 的跨组件时序"></figure>

## 怎么实现的

### 第一步：add 把参数交给校验器

`Collection.add(ids, embeddings, metadatas, documents, images, uris)` 方法体只有两段：先调 `self._validate_and_prepare_add_request(...)` 得到 `add_request`，再调 `self._client._add(collection_id=self.id, ids=..., embeddings=..., metadatas=..., documents=..., uris=..., tenant=..., database=...)`。注意 `_add` 调用里没有传 `images`——`images` 在准备阶段被当作可嵌入输入处理，最终以向量或文档形式进入请求，而不是原样发给后端。`add` 返回 `None`，不返回写入条数或 ID 列表。

### 第二步：normalize_insert_record_set 与三项校验

`_validate_and_prepare_add_request` 先 `normalize_insert_record_set` 把六个输入整理成等长列表的记录集；接着 `validate_insert_record_set` 检查字段类型与长度一致（比如 `metadatas` 条数必须等于 `ids` 条数）；然后 `validate_record_set_contains_any(record_set=add_records, contains_any={"ids"})` 确保 `ids` 非空——`add` 必须带 ID，这与 `query` 可以只带文本不同。整个方法被 `@validation_context("add")` 包住，任何异常消息末尾都会加 ` in add.`。

### 第三步：没有 embeddings 就现算

若 `add_records["embeddings"] is None`，先 `validate_record_set_for_embedding(record_set=add_records)` 确认记录集里至少有一个可嵌入字段（`documents` / `images` / `uris`），再调 `self._embed_record_set(record_set=add_records)` 算出向量；否则直接用传入的 `add_records["embeddings"]`。随后 `_apply_sparse_embeddings_to_metadatas` 处理稀疏嵌入（若有），把稀疏向量按约定键写进 metadata 副本。最终返回 `AddRequest`，注意 `images` 不出现在返回结构里。

### 第四步：_embed 的分派顺序

`_embed_record_set` 按 `embeddable_fields` 顺序找第一个非空字段：遇到 `uris` 先要求 `_data_loader` 非空，再用 `_data_loader(uris=...)` 加载后交给 `_embed`；其它字段直接 `_embed(input=字段值, is_query=...)`。`_embed` 的分派顺序是：用户显式传入的 `_embedding_function`（且不是 `DefaultEmbeddingFunction`）优先 → 集合 `configuration["embedding_function"]` → `schema` 里 `EMBEDDING_KEY` 覆盖的向量索引配置 → schema 默认值里的嵌入函数 → 最后回退到 `_embedding_function`（默认模型）或抛错。写路径 `is_query=False` 调 `__call__`，查询路径 `is_query=True` 优先调 `embed_query`（若实现提供）。

### 第五步：get 的校验与 include 补 uris

`Collection.get` 先调 `_validate_and_prepare_get_request`：`ids` 经 `maybe_cast_one_to_many` 展开，构造 `FilterSet(where=..., where_document=...)`，`validate_ids`、`validate_filter_set`、`validate_include(include=include, dissalowed=["distances"])`——`get` 不允许请求 `distances`，因为没有查询向量可算距离。若 `include` 含 `"data"` 且 `_data_loader is None` 直接抛 `ValueError`；若含 `"data"` 但没含 `"uris"`，准备阶段会把 `"uris"` 追加进 `request_include`，因为拿到结果后要按 URI 加载数据。随后 `_client._get(..., limit=limit, offset=offset)`，再用 `_transform_get_response` 按 `include` 组装返回。

### 第六步：query 的多输入归一与 n_results 校验

`Collection.query` 调 `_validate_and_prepare_query_request`：`normalize_base_record_set` 把 `query_embeddings` / `query_texts` / `query_images` / `query_uris` 归一成查询记录集，`ids` 展开成 `filter_ids` 用于限定候选 ID 子集。校验包括 `validate_base_record_set`（多种输入不能同时给）、`validate_filter_set`、`validate_include`、`validate_n_results(n_results)`。没有 `embeddings` 时同样走 `validate_record_set_for_embedding` + `_embed_record_set(is_query=True)`。之后 `_client._query(...)` 拿到结果，`_transform_query_response` 转换。

### 第七步：upsert 与 update 的差异

`upsert` 与 `add` 的准备流程几乎一样：`normalize_insert_record_set` → `validate_insert_record_set` → 缺 embeddings 就嵌入 → `_apply_sparse_embeddings_to_metadatas` → `UpsertRequest`。差别在语义：`add` 对已存在 ID 由后端报错，`upsert` 存在则覆盖、不存在则插入。`update` 则允许只更新部分字段：`_validate_and_prepare_update_request` 里若没有 embeddings，只有在给了 `documents` 或 `images` 时才重新算嵌入（且只对 `{"documents","images"}` 这两个字段可嵌入），否则 `update_embeddings` 为 `None` 发给后端，由后端保留原向量只改 metadata 等字段。

### 第八步：delete 的条件组合与 limit 约束

`Collection.delete` 调 `_validate_and_prepare_delete_request`。它先做三条本地规则：三者全空抛「至少给一个条件」；`limit` 不是非负整数（含 `bool`）抛 `TypeError`/`ValueError`；给了 `limit` 但没给 `where` 或 `where_document` 抛「limit 只能配合过滤条件」。之后把 `ids` 展开成列表、构造 `FilterSet`、`validate_ids` 与 `validate_filter_set`，返回 `DeleteRequest`，调 `_client._delete(...)` 并把后端的删除计数结果直接返回（`DeleteResult`）。

### 第九步：结果转换与 peek / count

`_transform_get_response` / `_transform_query_response` 根据 `include` 是否含 `"data"`，用 `_data_loader` 把 `uris` 加载成 `data` 字段填回结果；`peek(limit=10)` 走 `_client._peek(collection_id, n=limit)` 再 `_transform_peek_response`，不经过 `_validate_and_prepare_get_request`（它没有过滤参数）；`count(read_level=...)` 透传 `read_level` 给 `_client._count`，默认 `ReadLevel.INDEX_AND_WAL` 表示连 WAL 一起算。这三个方法与五个主方法共享同一个 `self._client` 坐标。

<figure class="wiki-viz" data-viz="chroma-collection-validate-branch" data-kind="flow-chart" data-title="Collection 五个方法的参数校验在 CollectionCommon 里的落点"></figure>

## 一次操作里数据怎么变

设集合配置了默认嵌入函数，调用 `collection.add(ids=["a","b"], documents=["hello","world"])`。请求里没有 `embeddings`。

| 步 | 动作 | 数据变化 |
|---|---|---|
| 1 | `normalize_insert_record_set` | `ids=["a","b"]`、`documents=["hello","world"]`，其余字段为 `None` |
| 2 | `validate_insert_record_set` | 长度与类型检查通过，记录集不变 |
| 3 | `validate_record_set_contains_any({"ids"})` | `ids` 非空，通过 |
| 4 | `embeddings is None` 分支 | `validate_record_set_for_embedding` 确认 `documents` 可嵌入 |
| 5 | `_embed_record_set` → `_embed(is_query=False)` | 调用嵌入函数，得到两条向量，`embeddings` 填入记录集 |
| 6 | `_apply_sparse_embeddings_to_metadatas` | 无稀疏嵌入，metadatas 保持 `None` |
| 7 | `AddRequest` → `_client._add(...)` | 后端收到 ids、embeddings、metadatas、documents、uris 与集合坐标 |

把输入改成 `add(ids=["a"], documents=["hi"], embeddings=[[0.1,0.2]])`：第 4、5 步被跳过，直接用传入向量；若同时传 `embeddings` 与 `documents`，当前实现并不报错——`documents` 仍会随请求发给后端用于全文索引，`embeddings` 直接采用，不会再次嵌入。再改成 `add(ids=[], documents=["hi"])`：第 3 步失败，抛 `ValueError`，消息末尾带 `in add.`，`_client._add` 不会被调用。

对比 `query(query_texts=["hello"], n_results=3, include=["documents","distances"])`：`normalize_base_record_set` 把 `query_texts` 放进记录集的 `documents` 字段，`validate_base_record_set` 通过；`embeddings is None` 时走 `_embed_record_set(is_query=True)` 调 `embed_query` 得到查询向量；`validate_include` 允许 `distances`（与 `get` 不同）；`validate_n_results(3)` 通过；请求带着 `embeddings`、`n_results=3`、`include` 发给 `_client._query`，返回结果经 `_transform_query_response` 补齐 `data`（若请求了）。

再对比 `delete(ids=None, where=None, where_document=None)`：第一条本地规则直接抛 `ValueError("At least one of ids, where, or where_document must be provided")`；`delete(ids=None, where={"k":"v"}, limit=5)` 合法；`delete(ids=["a"], limit=5)` 因给了 ids 没给 where 被拒——limit 只能配合过滤条件使用。

把这些分支连起来看，一次调用在客户端经历四个阶段：**展开**（`maybe_cast_one_to_many` 把单个值变成列表，`normalize_*_record_set` 补齐等长字段）、**校验**（长度一致、必填非空、互斥输入、include 合法性、n_results 合法）、**准备**（缺 embeddings 时按需嵌入、补 uris、稀疏嵌入写入 metadata）、**转发**（把请求字段与 id/tenant/database 传给 `_client._xxx`）。任一阶段失败都在本地抛异常，异常消息由 `@validation_context(方法名)` 追加 ` in add.` / ` in query.` 等后缀；只有四个阶段全通过才会产生一次后端调用，返回结果再按 `include` 做一次响应转换（`_transform_*_response`）。这也解释了为什么非法参数「在发请求前就被拦下」：校验与转发被显式拆成前后两段，准备函数没有副作用（除了调嵌入函数这一处显式计算），失败时不会留下半截请求。

最后看批量与单条的统一：传入单个 `"a"` 或 `["a","b"]` 都会经 `maybe_cast_one_to_many` 变成列表，后续校验与请求组装只处理列表形态，因此门面方法不必为「单条还是批量」写两套分支；批量查询同样把多条 `query_texts` 归一到同一个 `QueryRequest.embeddings` 二维列表里，一次 `_client._query` 返回每个查询各自的结果列表。

## 关键取舍

### 取舍一：门面薄、逻辑进 CollectionCommon，换同步/异步复用

`Collection` 的每个方法只是「准备请求 → 调 `_client._xxx` → 转换响应」，校验、嵌入、请求组装全在 `CollectionCommon`，因此 `AsyncCollection` 可以复用同一套 `_validate_and_prepare_*`（它们都是同步纯函数），只把 `_client._xxx` 换成 `await`。代价是读代码要在 `Collection` 与 `CollectionCommon` 之间来回跳，方法签名的参数与 `_validate_and_prepare_*` 的参数要手工保持同步；若把逻辑全写在 `Collection`，同步与异步两份会迅速漂移。

### 取舍二：校验在客户端做，换即时反馈与后端精简

在本地拦下明显非法参数，用户立刻拿到带方法名的错误，后端也不必为每种客户端重复写参数检查。代价是校验规则与后端契约要在两处维护——客户端放宽或收紧后，后端仍需保留权威校验，不能只信客户端。

### 取舍三：嵌入函数在客户端调用，换后端无状态

`_embed` 在发请求前把 `documents` / `images` / `uris` 算成向量，后端只收向量与原始文本，不需要知道模型细节；代价是每条新文档的嵌入计算发生在客户端进程，批量写入的耗时包含模型推理，且客户端与后端的「嵌入维度」要在集合创建时就对齐。

### 取舍四：add 不预查重，换一次往返

`add` 不先 `get` 查 ID 是否存在，直接发请求让后端在写入时判冲突；好处是常见的新增路径只有一次网络往返，代价是重复 ID 的错误要等后端返回，且批量里部分冲突时的行为取决于后端实现。`upsert` 作为对照提供「存在即覆盖」的语义，调用方按需选择。

## 边界与常见误解

**误解一：以为 `add` 可以只传 `documents` 不传 `ids`。** `validate_record_set_contains_any(record_set, contains_any={"ids"})` 明确要求 `ids` 非空；缺 `ids` 在本地就抛错，不会发请求。

**误解二：以为 `get` 也能 `include=["distances"]`。** `_validate_and_prepare_get_request` 把 `distances` 列为 disallowed；距离只在 `query` 里有意义，`get` 请求它会被 `validate_include` 拒绝。

**误解三：以为 `update` 一定要传新向量。** 不传 `embeddings` 时，只有给了 `documents` 或 `images` 才重新嵌入；只改 `metadatas` 时 `update_embeddings` 为 `None`，后端保留原向量。

**误解四：以为 `delete(limit=...)` 可以只给 `ids`。** `limit` 必须配合 `where` 或 `where_document`；只给 `ids` 再带 `limit` 会抛 `ValueError`。`limit` 传 `bool` 也会被 `isinstance(limit, bool)` 拦下，因为 Python 里 `bool` 是 `int` 子类。

**误解五：以为 `query` 可以同时传 `query_embeddings` 与 `query_texts`。** `normalize_base_record_set` 与 `validate_base_record_set` 要求多种查询输入互斥，同时给会报错。

**误解六：以为 `images` 会原样发给后端。** `_add` 的调用参数里没有 `images`；它是在准备阶段作为可嵌入字段经 `_embed_record_set` 变成向量（或与 `documents` 一起处理），后端收到的是请求结构里的 ids / embeddings / metadatas / documents / uris。

**误解七：以为 `peek` 与 `get` 走同一套校验。** `peek` 直接调 `_client._peek` 再 `_transform_peek_response`，没有过滤与 include 参数，也不经过 `_validate_and_prepare_get_request`。

**误解八：以为 `CollectionCommon` 里 `_embedding_function` 永远优先。** `_embed` 先看用户显式传入的 `_embedding_function`（且不是 `DefaultEmbeddingFunction`），再依次看 `configuration["embedding_function"]`、schema 的 `EMBEDDING_KEY` 覆盖与默认值，最后才回退到默认函数；顺序错位会导致集合配置的嵌入函数被默认模型盖掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `chromadb/api/models/Collection.py` | `Collection` / `add` / `get` / `query` / `update` / `upsert` / `delete` | 同步门面：准备请求、调客户端、转换响应 |
| `chromadb/api/models/Collection.py` | `peek` / `count` / `modify` / `fork` | 直通客户端或模型操作的辅助方法 |
| `chromadb/api/models/CollectionCommon.py` | `CollectionCommon` / `validation_context` | 四个实例字段、异常上下文装饰器 |
| `chromadb/api/models/CollectionCommon.py` | `_validate_and_prepare_*_request` | 五个方法的规范化、校验与请求组装 |
| `chromadb/api/models/CollectionCommon.py` | `_embed_record_set` / `_embed` | 嵌入字段选择与嵌入函数分派顺序 |
| `chromadb/api/types.py` | `AddRequest` / `QueryRequest` / `GetRequest` / `DeleteRequest` | 请求结构与记录集校验函数 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/api/models/Collection.py` 与 `CollectionCommon.py` 的实现出处。
- [Chroma 官方文档：Collections](https://docs.trychroma.com/docs/collections/manage-collections)：集合创建与增删改查 API 说明。
- [Chroma 官方文档：Querying](https://docs.trychroma.com/docs/querying-collections/query-and-get)：`query` 与 `get` 的参数语义与返回结构。
- [Pydantic / Python 类型校验背景](https://docs.pydantic.dev/latest/)：客户端参数校验与类型约束的通用背景。

## 与主核 / AI 的关系

主核（`engine/db/`）的对外 API 同样需要一层「门面 + 校验」：把参数规范化、合法性检查与执行分派拆开，执行层只接收已经合法的请求结构。Chroma 的 `Collection` 展示了这种分层的收益：同步与异步门面共享同一套校验（`CollectionCommon`），后端只负责执行，错误消息还能带上入口名。工程上可直接借鉴三点：其一，**请求对象是契约**——`AddRequest` / `QueryRequest` 等明确字段，比在函数里传递松散的 kwargs 更易测试；其二，**校验要按操作区分**——`get` 不允许 `distances`、`delete` 的 `limit` 必须配过滤条件，这些规则只有贴近入口才好表达；其三，**嵌入/推理等重计算放在客户端边界**，让服务端保持无状态与可替换。

对 AI 工程而言，这一页对应「工具/客户端层的参数纪律」：agent 调向量库时最常见的失败不是后端挂了，而是参数组合非法（缺 ids、include 冲突、limit 用错）。把校验做在发请求之前、把错误消息带上入口名，能让 agent 的失败可诊断、重试有方向。
