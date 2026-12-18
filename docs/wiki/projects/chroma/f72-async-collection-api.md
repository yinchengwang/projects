---
project: chroma
feature: async-collection-api
title: AsyncCollection 异步集合 API：校验仍同步，只把后端调用换成 await
page_type: feature
schema_version: 2
refs:
  - path: chromadb/api/models/AsyncCollection.py
    symbols: [AsyncCollection, add, get, query, update, upsert, delete, search, count, modify, fork, conditional]
  - path: chromadb/api/models/CollectionCommon.py
    symbols: [CollectionCommon, _validate_and_prepare_add_request, _validate_and_prepare_get_request, _validate_and_prepare_query_request, _validate_and_prepare_upsert_request, _validate_and_prepare_delete_request, _embed_record_set, _embed, _transform_get_response]
  - path: chromadb/api/async_client.py
    symbols: [AsyncClient, create_collection, get_collection, _add, _get, _query]
  - path: chromadb/api/async_fastapi.py
    symbols: [AsyncFastAPI, _add, _get, _query, _delete]
---

# AsyncCollection 异步集合 API：校验仍同步，只把后端调用换成 await

## 先讲个场景

一个在线检索服务要在一次请求里对同一个集合发五条查询：主召回、同义改写、标题检索、相似图、兜底查询。用同步 `Collection` 时这五条只能排队，每条都等上一次 HTTP 往返结束才发出；用 asyncio 的开发者想要的是「五个协程一起发出去，谁先回谁先处理」。Chroma 提供的 `AsyncCollection` 就是同步 `Collection` 的异步镜像：方法名、参数、返回结构完全一致，只是每个方法都是 `async def`，在调后端时 `await`。

但「异步化」并不是把整个方法体都改成协程——`_validate_and_prepare_add_request`、`_embed_record_set`、`_transform_get_response` 这些逻辑仍然是同步函数，与同步版共用同一份代码；真正被 `await` 的只有 `self._client._xxx(...)` 这一处后端调用。这一页要讲清：哪些环节同步、哪些环节异步、为什么这样切分能保证同步/异步两个门面的校验规则不漂移、以及多条查询并发时事件循环上到底重叠了什么。

## 一句话职责

`AsyncCollection` 继承 `CollectionCommon["AsyncServerAPI"]`，每个集合方法以 `async def` 暴露，方法体里先同步调父类的 `_validate_and_prepare_*_request` 做规范化/校验/嵌入，再 `await self._client._xxx(...)` 交给异步后端，最后用同步的 `_transform_*_response` 转换返回；它不改变校验规则、不并发调度多个调用、也不自己创建事件循环。

## 机制是什么

### 它解决什么

**第一，让同一套集合 API 能被 asyncio 并发调用。** `add`、`get`、`query`、`update`、`upsert`、`delete` 都是 `async def`，调用方可以 `await asyncio.gather(col.query(...), col.get(...), ...)` 让多条请求同时在途。同步版里每个 `_client._xxx` 是阻塞调用，无法在等待网络时让出线程。

**第二，复用同步版全部校验与请求组装逻辑。** `AsyncCollection` 与 `Collection` 都继承 `CollectionCommon`，`_validate_and_prepare_add_request` 等六个准备方法、`_embed_record_set` / `_embed` 的嵌入分派、`_transform_*_response` 的响应转换都只有一份实现。`@validation_context("add")` 给异常补的 ` in add.` 后缀在两边完全一致，错误消息不会因为用了异步客户端就变样。

**第三，把「异步」限定在后端边界。** 同步版 `Collection.add` 调 `self._client._add(...)`；异步版写 `await self._client._add(...)`，其余代码逐行对应。这样异步后端（`AsyncFastAPI` 用 `httpx.AsyncClient`）可以自己决定连接池、超时、重试，而集合层不需要知道这些细节。

### 它不解决什么

**其一，不把嵌入函数变成异步。** `_embed_record_set` 与 `_embed` 是同步函数，`AsyncCollection` 直接调它们；用户传入的嵌入函数若做网络请求或重推理，会阻塞当前事件循环。需要异步嵌入时得自己在调用侧用 `asyncio.to_thread` 包装，或在嵌入函数内部处理。

**其二，不自动并发多个方法调用。** `AsyncCollection.query` 一次只发一条 `_client._query`；批量查询是把多条查询放在同一个 `query_embeddings` 列表里由后端一次处理，而不是集合层拆成多个协程。

**其三，不管理事件循环生命周期。** `AsyncCollection` 不创建、不关闭 event loop；它假设调用方已在 asyncio 上下文中运行（`async def` 里 `await`）。在同步代码里直接调 `async def` 方法只会拿到未 await 的协程对象，什么也不会发生。

**其四，不保证方法之间共享事务。** 每个方法独立发请求；需要跨操作一致性时要显式 `await collection.conditional()` 拿 `AsyncConditionalCollectionTransaction`（它内部先 `await self._client._begin_conditional_transaction()`）。

### 上下游是谁

上游是 `AsyncClient`（实现 `AsyncClientAPI`）：`create_collection` / `get_collection` / `get_or_create_collection` 等方法在 `await` 完客户端调用后返回 `AsyncCollection(client=self._server, model=model)`；注意传给集合的 `client` 是 `self._server`（`AsyncServerAPI` 实现，如 `AsyncFastAPI`），不是 `AsyncClient` 本身。下游是 `_client._add` / `_get` / `_query` / `_upsert` / `_update` / `_delete` / `_count` / `_peek` / `_search` 等协程方法：`AsyncFastAPI` 在这些方法里把请求序列化、通过 `httpx.AsyncClient` 发出、`await` 响应并还原异常。

<figure class="wiki-viz" data-viz="chroma-async-collection-matrix" data-kind="matrix-grid" data-title="AsyncCollection 的方法与异步落点矩阵"></figure>

## 数据结构长什么样

### 继承关系与四个实例字段

`AsyncCollection` 的类声明是 `class AsyncCollection(CollectionCommon["AsyncServerAPI"])`，与 `Collection(CollectionCommon["ServerAPI"])` 是同一个泛型基类的两个实例化。四个字段全部来自 `CollectionCommon.__init__`：`_model`（`CollectionModel`）、`_client`（此处类型为 `AsyncServerAPI`）、`_embedding_function`、`_data_loader`。`AsyncCollection` 自己不新增任何实例字段，所有属性（`id`、`name`、`metadata`、`configuration`、`schema`、`dimension`、`tenant`、`database`）都是父类从 `_model` 读出的只读视图。

### 方法的签名对照

同步与异步两版的方法名、参数列表、返回类型注解完全相同，唯一差别是 `async def` 与 `await`：`add(ids, embeddings=None, metadatas=None, documents=None, images=None, uris=None) -> None`、`get(...) -> GetResult`、`query(...) -> QueryResult`、`update(...) -> None`、`upsert(...) -> None`、`delete(...) -> DeleteResult`、`count(read_level=...) -> int`、`peek(limit=10) -> GetResult`、`modify(...)`、`fork(...)`、`search(searches, read_level=...) -> SearchResult`、`conditional() -> AsyncConditionalCollectionTransaction`。因为返回的是协程，调用方拿到的不是 `GetResult` 而是 `Coroutine[..., GetResult]`，必须 `await` 才得到结果。

### 请求与响应结构不变

准备方法返回的仍是同步版的 `AddRequest` / `QueryRequest` / `GetRequest` / `DeleteRequest` 字典（键名与同步版相同）；`_transform_get_response` / `_transform_query_response` / `_transform_peek_response` 也是同步函数，接收后端返回的 `GetResult` / `QueryResult` 并按 `include` 组装 `data` 字段。也就是说数据在集合层内部从头到尾都是同步结构，异步只体现在「后端调用返回一个可等待对象」上。

### 协程对象与返回类型

因为方法是 `async def`，调用 `col.add(...)` 并不会立刻执行方法体，而是返回一个 `Coroutine` 对象；只有 `await` 它（或把它交给 `asyncio.gather` / `asyncio.create_task` / `asyncio.run`）方法体才开始跑。协程一旦开始，会一直同步执行到第一个 `await self._client._xxx`，把控制权交还事件循环并挂起；后端响应到达后由事件循环恢复，继续执行 `await` 之后的代码直到 `return`。所以一个 `AsyncCollection` 方法的执行被切成「准备段」与「收尾段」两截，中间是可能持续数十毫秒的网络等待。

### 方法表：哪些方法有准备、哪些纯转发

按方法体形态可以分成四类。第一类是「准备 + await + 可选转换」：`add` / `upsert` / `update`（准备后 await，无响应转换）、`get` / `query`（准备 + await + `_transform_*_response`）、`delete`（准备 + await，直接返回 `DeleteResult`）。第二类是「只 await 转发」：`count`、`get_indexing_status`、`peek`（`await` 写在 `_transform_peek_response` 的参数位置）。第三类是「先同步预处理再 await」：`search` 先 `maybe_cast_one_to_many` 与 `_embed_search_string_queries`，`conditional` 先 `await _begin_conditional_transaction` 再包装成 `AsyncConditionalCollectionTransaction`。第四类是集合管理方法：`modify` / `fork` / `fork_count`，它们 await 客户端对应方法后返回结果或新的 `AsyncCollection`。

### 后端实现的接口契约

`_client` 的类型参数是 `AsyncServerAPI`：它声明了 `async def _add`、`_get`、`_query`、`_update`、`_upsert`、`_delete`、`_count`、`_peek`、`_search`、`_get_indexing_status` 等方法。`AsyncFastAPI` 是主要实现：构造时持有 `httpx.AsyncClient` 与连接配置，各 `_xxx` 方法把参数编码成请求、`await` HTTP 响应、按状态码还原异常。`AsyncClient` 本身也实现 `AsyncClientAPI`，但它的 `_add` 等只是 `return await self._server._add(...)` 的转发壳——集合拿到的是 `self._server` 而不是 `AsyncClient`，少一层间接。任何实现 `AsyncServerAPI` 的测试替身都可以注入给 `AsyncCollection`，只要方法是可 await 的协程。集合层的属性访问（`id`、`tenant`、`database` 等）全部来自 `_model`，在异步版与同步版里完全一致。

<figure class="wiki-viz" data-viz="chroma-async-collection-await-flow" data-kind="flow-chart" data-title="AsyncCollection 到 AsyncFastAPI 的 await 链路"></figure>

## 怎么实现的

### 第一步：AsyncClient 创建 AsyncCollection

`AsyncClient.create_collection(...)` 是 `async def`：先 `await` 客户端与后端交互拿到 `CollectionModel`，再返回 `AsyncCollection(client=self._server, model=model)`。`get_collection`、`get_or_create_collection`、`get_collection_by_id`、`list_collections` 同理——`list_collections` 用列表推导 `[AsyncCollection(client=self._server, model=model) for model in models]` 批量构造。构造时 `CollectionCommon.__init__` 同步跑 `validate_embedding_function`，签名不合法会立刻抛错。

### 第二步：add 同步准备请求

`AsyncCollection.add` 的第一段与 `Collection.add` 逐字相同：调 `self._validate_and_prepare_add_request(ids=..., embeddings=..., metadatas=..., documents=..., images=..., uris=...)`。这一步同步完成 `normalize_insert_record_set`、`validate_insert_record_set`、`validate_record_set_contains_any({"ids"})`，若 `embeddings` 为空再同步调 `_embed_record_set` 算向量。所有校验失败都在这一行同步抛出，不产生协程切换。

### 第三步：add 只 await 后端调用

准备完成后 `await self._client._add(collection_id=self.id, ids=add_request["ids"], embeddings=add_request["embeddings"], metadatas=add_request["metadatas"], documents=add_request["documents"], uris=add_request["uris"], tenant=self.tenant, database=self.database)`。这是整个方法里唯一的 `await`：控制权交给事件循环，等 `_client._add` 协程完成后再返回 `None`。

### 第四步：get 与 query 的同步校验 + 异步调用

`AsyncCollection.get` 先同步调 `_validate_and_prepare_get_request`（`validate_include` 禁止 `distances`、含 `data` 时自动补 `uris`），再 `await self._client._get(...)`，最后同步 `return self._transform_get_response(response=get_results, include=get_request["include"])`。`query` 同理：同步 `_validate_and_prepare_query_request`（多输入互斥、`validate_n_results`、缺 embeddings 时 `is_query=True` 嵌入），`await self._client._query(...)`，同步 `_transform_query_response`。注意 `await` 返回后转换逻辑不涉及 IO，仍同步执行。

### 第五步：count / peek / indexing_status 的直接转发

`count(read_level)` 直接 `return await self._client._count(collection_id=self.id, tenant=self.tenant, database=self.database, read_level=read_level)`，没有准备方法可调；`peek(limit)` 是 `return self._transform_peek_response(await self._client._peek(...))`——`await` 写在参数位置，先拿到后端结果再同步转换；`get_indexing_status()` 同理 `await self._client._get_indexing_status(...)`。这些方法是「纯转发」，异步点就是后端调用本身。

### 第六步：update / upsert / delete 的异步版

`update` 同步 `_validate_and_prepare_update_request` 后 `await self._client._update(...)`；`upsert` 同步 `_validate_and_prepare_upsert_request` 后 `await self._client._upsert(...)`；`delete` 同步 `_validate_and_prepare_delete_request`（至少一个条件、limit 只能配过滤条件）后 `await self._client._delete(...)` 并直接返回 `DeleteResult`。三者的校验分支与同步版完全一致，因为调的是同一批函数。

### 第七步：search 的字符串查询嵌入与 await

`AsyncCollection.search(searches, read_level=...)` 先把单个 `Search` 或列表经 `maybe_cast_one_to_many` 统一成列表，再对每条调 `self._embed_search_string_queries(search)`（同步）把 `Knn` 里的字符串查询嵌入成向量，最后 `await self._client._search(collection_id=self.id, searches=embedded_searches, tenant=..., database=..., read_level=read_level)`。这是异步版独有的实验性 API（`Collection.search` 也有同步版），嵌入仍是同步完成。

### 第八步：AsyncFastAPI 里真正发生 IO 的位置

`AsyncFastAPI` 继承 `BaseHTTPClient` 与 `AsyncServerAPI`，其 `_add` / `_get` / `_query` / `_delete` 等方法是 `async def`，内部用 `httpx.AsyncClient` 发请求并 `await` 响应。`AsyncClient._add` 只是再包一层 `return await self._server._add(...)`，把 `tenant` / `database` 等坐标传下去。这样从集合到网络只有一条 await 链：`AsyncCollection.add` → `await AsyncClient._add` → `await AsyncFastAPI._add` → `await httpx.AsyncClient.request`。

<figure class="wiki-viz" data-viz="chroma-async-collection-gantt" data-kind="timeline-gantt" data-title="AsyncCollection 的时间重叠"></figure>

## 一次操作里数据怎么变

设事件循环里同时发起三个调用：`q = asyncio.gather(col.query(query_texts=["a"]), col.query(query_texts=["b"]), col.get(ids=["x"]))`。

| 步 | 协程 | 动作 | 事件循环状态 |
|---|---|---|---|
| 1 | query#1 | 同步准备 `QueryRequest`（嵌入文本 a），执行到 `await _client._query` | 让出，开始 query#2 |
| 2 | query#2 | 同步准备 `QueryRequest`（嵌入文本 b），执行到 `await _client._query` | 让出，开始 get |
| 3 | get | 同步准备 `GetRequest`，执行到 `await _client._get` | 三条请求都在途，等待 IO |
| 4 | query#1 | HTTP 响应到达，恢复执行 `_transform_query_response` | 返回结果给 gather |
| 5 | get | 响应到达，恢复执行 `_transform_get_response` | 返回结果给 gather |
| 6 | query#2 | 响应到达，完成 | gather 收齐三个结果 |

关键观察：每个协程在 `await _client._xxx` 之前的所有步骤（参数规范化、校验、嵌入）都是同步执行的，不会被其它协程打断；让出点只在后端调用处。因此三条请求的「准备阶段」串行、真正的网络等待重叠。若把嵌入函数换成阻塞的网络调用，第 1、2 步的准备阶段会各自卡住整个事件循环，三条请求退化成串行。

把 `query_texts` 换成 `query_embeddings` 并传入预计算向量：准备阶段只做校验与组装，耗时更短；`await` 之后的行为完全相同。若调用方在同步函数里直接写 `col.add(...)` 而不 `await`，得到的是一个协程对象，请求根本不会发出——`async def` 函数体要到被 await 或交给 `asyncio.run` / `create_task` 才执行。

再对比「单条 vs 并发」的耗时结构：单条 `await col.query(...)` 的墙钟时间是「准备 + 网络等待 + 转换」，约 8 + 47 + 5 = 60ms；三条用 `asyncio.gather` 并发时，准备段仍然依次占用事件循环（8 + 8 + 4 = 20ms），但三条网络等待重叠在 20–70ms 之间，转换在各自响应到达后插空执行，总墙钟约 74ms 而不是 60 × 3 = 180ms。如果后端响应都很慢（每条 200ms），并发收益更明显：串行 600ms，并发约 220ms。反之若准备段的嵌入很重（比如每条 100ms 的本地模型推理），并发几乎帮不上忙——因为准备段是同步的，会串行占满事件循环，此时应把嵌入移到 `asyncio.to_thread` 或改用批量 `query_embeddings` 一次嵌入。批量传入多个 `query_texts` 时，嵌入在准备阶段一次算完，`await` 只发一次 `_client._query`，既减少往返也避免同步准备反复占用事件循环。

<figure class="wiki-viz" data-viz="chroma-async-collection-gantt" data-kind="timeline-gantt" data-title="AsyncCollection 的时间重叠"></figure>

## 关键取舍

### 取舍一：校验同步、后端异步，换逻辑复用与零漂移

把 `_validate_and_prepare_*` 保持为同步纯函数，`AsyncCollection` 与 `Collection` 共用同一份；代价是嵌入计算若很重会阻塞事件循环（因为 `_embed_record_set` 也是同步的）。若把校验也改成异步，两个门面就要各写一套 `async def` 准备函数，规则容易漂移；若把嵌入也异步化，则要改 `EmbeddingFunction` 协议，牵连所有第三方嵌入实现。

### 取舍二：只 await 后端调用，换最小差异与可读性

异步版与同步版的代码差异只有 `async def` 与 `await` 两处，方法体结构逐行对应；好处是读同步版就能懂异步版，新增方法时照抄同步版加 await 即可。代价是两文件有大量重复的方法壳（签名、docstring、准备/转发代码各一份），改签名要同步改两处；不过校验逻辑本身不在壳里，重复的主要是声明与转发。

### 取舍三：不内置并发调度，换调用方控制并发度

`AsyncCollection` 不在内部自动把批量操作拆成并发请求，也不提供信号量限流；并发由调用方用 `asyncio.gather` / `TaskGroup` 组织。好处是集合层简单、不引入隐藏的并发度与重试策略；代价是调用方要自己控制同时在途的请求数，否则大量 `gather` 可能压垮后端或耗尽连接池。

### 取舍四：search 的字符串嵌入保持同步

`AsyncCollection.search` 对 `Knn` 里的字符串查询调同步的 `_embed_search_string_queries`，与 `query` 的 `_embed_record_set` 一致；好处是嵌入函数协议不变、同步异步行为一致。代价同样是重嵌入会阻塞事件循环，需要调用方自行权衡。

## 边界与常见误解

**误解一：以为 `AsyncCollection` 有独立的校验规则。** 它继承同一个 `CollectionCommon`，校验与请求组装完全复用同步版的 `_validate_and_prepare_*`；异步只改变后端调用是否 `await`。

**误解二：以为 `AsyncCollection` 自己持有事件循环。** 它不创建也不关闭 loop；必须在已运行的 asyncio 上下文里 `await` 它的方法。同步代码里直接调只会得到未 await 的协程对象，什么也不会发生。

**误解三：以为嵌入函数在异步版里会自动异步执行。** `_embed_record_set` / `_embed` 是同步函数，`AsyncCollection` 直接调用；阻塞的嵌入函数会卡住事件循环，需要调用方用线程池包装或换异步实现。

**误解四：以为 `AsyncClient.create_collection` 返回的是 `AsyncClient`。** 它 `await` 后返回 `AsyncCollection(client=self._server, model=model)`；集合持有的 `_client` 是 `AsyncServerAPI`（如 `AsyncFastAPI`），不是 `AsyncClient` 本身。

**误解五：以为一次 `query` 里多条 `query_texts` 会被拆成并发请求。** 多条查询被放进同一个 `QueryRequest.embeddings` 列表由一次 `_client._query` 处理；要并发多个独立请求需调用方用 `asyncio.gather` 调多次方法。

**误解六：以为 `conditional()` 是同步方法。** 异步版 `async def conditional` 会先 `await self._client._begin_conditional_transaction()` 再返回 `AsyncConditionalCollectionTransaction`。

**误解七：以为 `await` 之后返回结构变了。** 返回的 `GetResult` / `QueryResult` / `DeleteResult` 与同步版完全同形；`_transform_*_response` 也是同一个同步函数，`data` 字段的填充逻辑一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `chromadb/api/models/AsyncCollection.py` | `AsyncCollection` / `add` / `get` / `query` / `update` / `upsert` / `delete` | 异步门面：同步准备请求 + `await` 后端调用 |
| `chromadb/api/models/AsyncCollection.py` | `count` / `peek` / `search` / `conditional` / `modify` / `fork` | 直接转发或嵌入后转发的异步辅助方法 |
| `chromadb/api/models/CollectionCommon.py` | `CollectionCommon` / `_validate_and_prepare_*` / `_embed_record_set` / `_transform_get_response` | 与同步版共用的校验、嵌入与响应转换 |
| `chromadb/api/async_client.py` | `AsyncClient` / `create_collection` / `get_collection` / `_add` / `_get` / `_query` | 创建 AsyncCollection 并包一层 `await self._server._xxx` |
| `chromadb/api/async_fastapi.py` | `AsyncFastAPI` / `_add` / `_get` / `_query` / `_delete` | 真正发异步 HTTP 请求的后端 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/api/models/AsyncCollection.py` 与 `chromadb/api/async_client.py`。
- [Chroma 官方文档：异步客户端](https://docs.trychroma.com/docs/run-chroma/client-server)：`AsyncHttpClient` 与 `AsyncClient` 的使用方式。
- [Python asyncio 官方文档](https://docs.python.org/3/library/asyncio.html)：协程、事件循环与 `asyncio.gather` 的语义。
- [httpx 异步客户端文档](https://www.python-httpx.org/async/)：`AsyncFastAPI` 底层使用的异步 HTTP 客户端。

## 与主核 / AI 的关系

主核（`engine/db/`）的对外接口若同时提供同步与异步封装，Chroma 的分层方式值得参考：把参数规范化、校验、嵌入与响应转换做成与调用方式无关的纯同步逻辑，只在「发往后端」这一个边界分叉（阻塞调用 vs `await`）。好处是两份门面不会各自演化出不同的校验规则，测试也只需覆盖一份准备逻辑。

对 AI 工程有三条启示。其一，**异步化的边界要明确**：Chroma 把异步限定在 `_client._xxx`，而不是让每个辅助函数都变成协程；读代码时能一眼看出「哪里会让出事件循环」。其二，**阻塞操作是事件循环的隐形杀手**：嵌入函数、文件加载、同步 HTTP 如果留在协程里会串行化所有并发；设计异步 API 时要把这些点显式列出，或提供 `to_thread` 包装。其三，**并发由调用方组织**：库不内置 `gather` 与限流，调用方用 `TaskGroup` 控制并发度，避免隐藏的重试与在途请求数。
