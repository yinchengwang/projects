---
project: chroma
feature: async-client-asyncio
title: AsyncClient 异步客户端：await 贯穿门面到会话
page_type: feature
schema_version: 2
refs:
  - path: chromadb/__init__.py
    symbols: [AsyncHttpClient, HttpClient]
  - path: chromadb/api/async_client.py
    symbols: [AsyncClient, create, from_system_async, _query, _require_http_conditional_transactions]
  - path: chromadb/api/async_fastapi.py
    symbols: [AsyncFastAPI, _get_client, _make_request, _cleanup, _clients]
  - path: chromadb/api/async_api.py
    symbols: [AsyncClientAPI, AsyncServerAPI, AsyncBaseAPI]
  - path: chromadb/api/models/AsyncCollection.py
    symbols: [AsyncCollection, query, add]
  - path: chromadb/api/shared_system_client.py
    symbols: [SharedSystemClient, _get_identifier_from_settings, _populate_data_from_system]
  - path: chromadb/utils/async_to_sync.py
    symbols: [async_to_sync, async_class_to_sync]
---

# AsyncClient 异步客户端：await 贯穿门面到会话

## 先讲个场景

一个推荐服务要在一次请求里向向量库发十几条查询——不同用户画像、不同候选集各查一次。如果用同步 `HttpClient`，这十几条查询只能排队：每条都要等前一条的 HTTP 往返结束才能发出，CPU 在等网络时基本闲着。开发者自然想到 asyncio：把每条查询做成一个协程，一次性发出去、一起等结果。Chroma 提供的 `AsyncHttpClient` 就是为此准备的——它返回一个 `AsyncClient`，其 `query`、`get`、`add` 等方法都是 `async def`，可以 `await`，也可以用 `asyncio.gather` 把多条查询并发起来。与同步版相比，业务代码只需把构造函数换成异步工厂、在调用前加 `await`，参数与返回结构完全一致。这一页要讲清楚：异步到底"异"在哪一层——从工厂、门面、后端到会话，`await` 是怎么一路贯穿的，以及"按事件循环缓存客户端"这个设计为什么能省掉线程开销又避免跨循环踩坑。

## 一句话职责

`AsyncHttpClient` 把 `chroma_api_impl` 设成 `AsyncFastAPI`，让 `AsyncClient` 门面与 `AsyncFastAPI` 后端的所有方法都是协程；后端按事件循环缓存一个 `httpx.AsyncClient`，使多条查询能在同一循环里并发等待，把网络 I/O 的空闲时间让给别的协程。

## 机制是什么

### 异步工厂与异步门面

`chromadb/__init__.py` 里的 `AsyncHttpClient` 是一个 `async def`：它把 `chroma_api_impl` 设成 `chromadb.api.async_fastapi.AsyncFastAPI`，校验并写入 host/port/ssl/headers，最后 `return await AsyncClientCreator.create(...)`。注意这里多了一个 `await`——同步版 `HttpClient` 直接返回门面，异步版必须等 `create` 这个协程跑完。为什么 `create` 要是协程？因为构造期要做身份校验（`get_user_identity`、`_validate_tenant_database`），在异步后端里这些都是网络请求，必须 `await`。`AsyncClient.create` 里先 `cls(settings=...)` 建门面，再 `self._server = self._system.instance(AsyncServerAPI)` 解析出后端，接着一连串 `await self.get_user_identity()`、`await self._validate_tenant_database(...)`，最后提交启动遥测并返回。整条构造路径没有阻塞点。

### 门面方法的因果链

`AsyncClient` 的每个方法都是 `await self._server.xxx(...)` 的一层薄封装：`heartbeat`、`list_collections`、`create_collection`、`_query`、`_add` 皆是如此。以 `AsyncClient._query` 为例，它把 query_embeddings、where、include 连同 tenant/database 转发给 `self._server._query` 并 `await` 结果。这里没有开线程、没有 `run_in_executor`——异步性完全来自后端方法本身是协程。门面与同步版 `Client` 的字段结构几乎一样（`_server`、`_admin_client`、`tenant`、`database`），差别是每个方法的返回都要等一个可等待对象。这种"同一门面形状、换一套协程方法"的做法，让同步/异步两套 API 在参数层面保持一致。

### 按事件循环缓存 AsyncClient

`AsyncFastAPI._clients` 是一个 `Dict[int, httpx.AsyncClient]`，键是事件循环的哈希。`_get_client` 先尝试 `asyncio.get_event_loop()` 取当前循环，拿不到就用 0 当键；若这个键不在字典里，就新建 `httpx.AsyncClient(timeout=None, headers=..., verify=..., limits=self.http_limits)` 存进去。源码注释解释得很直白：一个客户端只服务于一个事件循环——如果客户端在主线程构造，再被传到新线程的循环里用，httpx 会抛难懂的 asyncio 错误；按循环缓存相当于给每个循环配一份会话，既避免这类错误，又没有实际副作用。这是"省去线程开销"的关键：不用为每个并发请求开线程，只要把它们放进同一个事件循环，就能共用一份会话、并发等待。

### 等待点与汇合点

一次 `await self._make_request(...)` 就是一次等待点：协程在这里把控制权交还事件循环，循环可以去跑别的查询协程；对方响应到达后恢复执行，`BaseHTTPClient._raise_chroma_error` 检查错误、`orjson.loads` 解析，返回结果。多条查询用 `asyncio.gather` 汇合——每条查询各自走到自己的 `_make_request` 等待点，循环在它们之间轮转，最后一起收齐结果。注意 `_make_request` 本身没有锁、没有队列：并发能力来自 `httpx.AsyncClient` 与事件循环的协作，而不是客户端里的显式并发控制。汇合发生在调用方（`gather`），不是库内部——库只保证"每个方法可 await"。

### 生命周期与清理

`AsyncFastAPI` 实现 `__aenter__`/`__aexit__`：`__aenter__` 调 `_get_client()` 建好会话再返回自身，`__aexit__` 调 `_cleanup()`。`_cleanup` 用 `while len(self._clients) > 0` + `popitem()` 逐个 `await client.aclose()`，把所有循环的会话都关掉。`stop()` 则用 `async_to_sync` 装饰器把 `_cleanup` 包成同步函数——因为 System 的停止路径是同步的，需要在这座桥上把异步清理跑完。这条清理链保证事件循环退出前连接被正确关闭，避免资源泄漏。

### from_system_async：为什么没有同步入口

`Client.from_system` 是类方法，可以从既有 System 同步构造；异步版不行——`AsyncClient.from_system` 直接抛 `NotImplementedError("AsyncClient cannot be created synchronously. Use .from_system_async() instead.")`，因为构造期的身份校验是协程。替代入口 `from_system_async` 是一个 `async def`，转调 `await AsyncClient.create(tenant, database, system.settings)`。这个边界提醒读者：异步客户端的构造本身就得在事件循环里完成，不能像同步版那样随手 new 一个。

### 与同步门面的桥：async_to_sync

`chromadb.utils.async_to_sync` 提供两个工具：`async_to_sync` 把协程函数包成同步函数——若当前循环已在运行就直接返回协程本身，否则 `run_until_complete`；`async_class_to_sync` 遍历类成员，把所有协程方法（`__`-开头除外）替换成同步版本。这套工具供测试与 `AsyncFastAPI.stop` 使用，让同一套异步实现能被同步测试驱动。源码注释明确写着"不应在生产代码路径使用"——它是桥，不是常规 API。理解这一点，就不会误以为生产环境里同步调用会自动转成异步。

## 数据结构长什么样

### AsyncClient 实例字段

`AsyncClient` 继承 `SharedSystemClient` 与 `AsyncClientAPI`，字段是 `_server: AsyncServerAPI`、`_admin_client: AsyncAdminAPI`、`tenant`、`database`。与同步门面形状相同，类型换成了异步版本。`_require_http_conditional_transactions` 也保留：`self._system.settings.chroma_server_http_port is None` 时抛 `NotImplementedError`，条件事务仍要求 HTTP 前端——异步不扩展能力边界，只改变执行方式。

### AsyncFastAPI 的会话字典与字段

`AsyncFastAPI.__init__` 先 `super().__init__(system)` 让基类读 settings 构建 limits，再由 `resolve_url` 算出 `_api_url`，装入遥测客户端，但**不**在这里建会话——会话推迟到第一次 `_get_client()`。实例字段包括 `_opentelemetry_client`、`_product_telemetry_client`、`_settings`、`_api_url`，加上类变量 `_clients`。与同步 FastAPI 相比，最大的结构差异就是"会话不在构造期固定，而是按循环惰性创建"。`get_request_headers` 返回当前循环会话头的副本，`get_api_url` 返回基址，这两个方法同样服务于 `SharedSystemClient.get_chroma_cloud_api_key_from_clients` 的云 key 提取逻辑——无论同步还是异步后端，只要自己是 `BaseHTTPClient` 子类，就参与这套提取。构造期不建会话也让 `__aenter__` 有明确职责：进入上下文时调 `_get_client()` 把当前循环的会话先建好。

### 会话字典的键与并发粒度

`_clients: Dict[int, httpx.AsyncClient]` 是异步后端最特别的结构。键是事件循环哈希（拿不到循环时为 0），值是该循环专属的 `httpx.AsyncClient`。每个会话带 `Content-Type`、`User-Agent`、可选的 verify 与自建的 `http_limits`。`get_request_headers()` 返回当前循环的会话头，`get_api_url()` 返回请求基址。字典让多循环场景安全，代价是清理时要遍历关闭所有会话。理解这个键的粒度很重要：它既不是全局单例（那会跨循环踩 asyncio 错误），也不是每请求一个（那会丢掉连接池收益），而是"每循环一份"——恰好对应 asyncio 里任务调度的自然边界。

<figure class="wiki-viz" data-viz="chroma-ac-layout" data-kind="array-segments" data-title="AsyncClient 一次批量查询被切成的等待段与结果汇合段"></figure>

### AsyncCollection 与校验复用

`AsyncCollection` 继承 `CollectionCommon["AsyncServerAPI"]`，`query`、`add`、`get` 等方法仍是先调 `self._validate_and_prepare_query_request(...)` 等校验方法——这部分与同步 `Collection` 共用同一份逻辑，只有执行是 `await self._client._query(...)`。也就是说，参数校验、embedding 计算、结果反序列化这些 CPU 密集或纯逻辑的部分没有异步化，异步只覆盖 I/O 等待点。这是理解"异步版适合一次发很多条查询"的关键：省的是等待网络的时间，不是计算时间。

### AsyncAPI 三层抽象

`chromadb/api/async_api.py` 定义 `AsyncBaseAPI`（基础方法均为 `async def`）、`AsyncClientAPI`（集合级操作）、`AsyncServerAPI`（后端实现契约）。三者与同步侧的 `ServerAPI`/`ClientAPI` 一一对应，只是每个方法都带 `async`。类型系统因此能在编译期把同步与异步两条链分开：门面持有 `AsyncServerAPI`，后端实现它，用户通过 `AsyncClientAPI` 调用。这套镜像抽象是"同一套业务代码只换客户端类就能异步化"的结构基础。

<figure class="wiki-viz" data-viz="chroma-ac-layers" data-kind="layer-graph" data-title="AsyncClient 在门面、抽象、后端、会话四层各持有的异步副本"></figure>

## 怎么实现的

### 从异步工厂到启动完成的构造路径

`AsyncHttpClient(...)` 先做与同步版相同的 settings 改写，然后 `await AsyncClientCreator.create(...)`。`create` 里 `cls(settings=...)` 触发 `SharedSystemClient.__init__`：`_get_identifier_from_settings` 看到 `AsyncFastAPI` 属于 HTTP 实现，生成 `uuid4` 标识，`_create_system_if_not_exists` 建 System、装遥测、装 AsyncServerAPI、启动。`create` 接着 `_populate_data_from_system` 把 System 注册进去，取 `AsyncServerAPI` 实例到 `_server`，然后并发前的身份校验逐个 `await`：`get_user_identity()`、`maybe_set_tenant_and_database`、`AsyncAdminClient.from_system`、`await self._validate_tenant_database(...)`，最后 `_submit_client_start_event()`。整个过程没有阻塞，构造完成后得到一台随时可发请求的异步门面。

### 一次批量查询的等待与汇合

调用方写 `await asyncio.gather(*(col.query(...) for ...))` 时，每个 `col.query` 都是 `AsyncCollection.query`：先同步做 `_validate_and_prepare_query_request` 校验（无 await），再 `await self._client._query(...)`。门面 `AsyncClient._query` 继续 `await self._server._query(...)`。后端 `AsyncFastAPI._query` 调 `await self._make_request("post", ...)`，后者 `await self._get_client().request(...)`——这是真正的等待点，协程在此让出控制权。十几条查询各自走到这个点，事件循环在它们之间轮转；响应到达后各自恢复、解析、返回，`gather` 把所有结果汇成列表。整个过程中只有一个事件循环、一份按循环缓存的会话，没有为每个查询开线程。

### 会话按循环复用的细节

`_get_client` 用 `asyncio.get_event_loop()` 取循环哈希，拿不到时退化为 0（兼容 trio 等非 asyncio 环境）。若键不存在就新建会话：headers 从 settings 复制并补 `Content-Type`/`User-Agent`，`verify` 取 `chroma_server_ssl_verify or False`，`limits` 用基类的 `http_limits`。这意味着同一进程里两个线程各跑一个事件循环，会各有一份会话，互不干扰；而同一循环里的几十条查询共享一份。这种粒度的复用避免了跨循环共享 httpx 客户端的 asyncio 错误，是源码注释里反复强调的设计动机。

### 错误与序列化在恢复后执行

`_make_request` 在 `await` 返回后做的事与同步版完全一致：`BaseHTTPClient._raise_chroma_error(response)` 映射错误、`orjson.loads(response.text)` 解析。特别注意错误检查在等待点之后——响应到达、协程恢复，才检查状态码。所以条件写冲突等异常是在 `await` 之后抛出的，异常语义与同步版相同，只是发生在一个恢复的协程里。`get_pre_flight_checks`、`get_max_batch_size` 等方法也是 `async def`，`get_version` 直接 `await self._server.get_version()`——整个后端没有同步残留。

### 清理路径的同步桥

`System.stop()` 是同步方法，它调用各组件的 `stop()`；`AsyncFastAPI.stop()` 于是用 `@async_to_sync` 把内部的 `_cleanup` 协程包成同步可调用。`async_to_sync` 的实现：若当前循环正在运行就直接返回协程（让调用方自己 await），否则 `get_event_loop`/`new_event_loop` + `run_until_complete`，再把结果里的协程/对象递归转换。这条桥只在停止时走，文档明确"不应在生产代码路径使用"——它解决的是"同步生命周期钩子需要关异步资源"的适配问题，不是给业务用的并发模型。

### 能力边界没有因异步而扩大

`AsyncClient._require_http_conditional_transactions` 与同步版一样检查端口；`from_system` 同步入口抛 `NotImplementedError`。异步化只改变"怎么等"，不改变"能做什么"。条件事务仍要求 HTTP 前端，索引状态在本地通道仍不可用（f67）。把这条边界写清楚，才能避免把"异步"误当成"功能超集"——它是对执行方式的优化，不是能力扩张。

## 一次操作里数据怎么变

设应用在一个事件循环里发三条查询：`tasks = [col.query(query_embeddings=e, n_results=5) for e in (e1, e2, e3)]`，然后 `results = await asyncio.gather(*tasks)`。

构造期：`await AsyncHttpClient(host="localhost", port=8000)` 改写 settings、`create` 里建 System 并解析出 `AsyncFastAPI`、逐个 `await` 完成身份校验。此时 `_clients` 还是空的，直到第一次 `_get_client()` 才按当前循环哈希建出第一份 `httpx.AsyncClient`。

第一条 `col.query` 开始：`AsyncCollection.query` 同步校验参数与 embedding，走到 `await self._client._query(...)`；门面继续 `await self._server._query(...)`；后端 `await self._make_request(...)`；`_make_request` 里 `await self._get_client().request(...)` 发出 POST，协程在此让出。事件循环立刻切到第二条查询——它也走同样的校验链，到达同一个等待点。注意两条查询共用 `_clients[loop_hash]` 这一份会话，但各自持有独立的请求与响应对象，不会互相串数据。

三条查询都在等网络时，事件循环没有闲着：它轮转这些协程，哪个响应先到就先恢复哪个。`_make_request` 恢复后立刻跑 `_raise_chroma_error` 与 `orjson.loads`，门面与 `AsyncCollection` 层把结果组成 `QueryResult`。`gather` 等三个协程全部结束后返回结果列表——顺序与输入 tasks 一致，即使完成顺序不同（gather 保序是 asyncio 的语义，不是 chroma 的）。

再看构造期的状态跃迁如何映射到共享层。`cls(settings=...)` 触发 `SharedSystemClient.__init__`，`_get_identifier_from_settings` 看到 `chroma_api_impl` 是 `AsyncFastAPI`，落入 HTTP 分支生成 `uuid4` 标识——与同步 `HttpClient` 同属"每次唯一"策略，因为异步客户端的 auth token 等配置也各不相同，不能共享。`_create_system_if_not_exists` 建 System、装 `AsyncServerAPI`、`start()`；`create` 随后 `_populate_data_from_system` 把这个 uuid 注册进 `_identifier_to_system`。这意味着三个并发查询共用同一台 System、同一个 `_server`，而不是各自建一台——异步门面是单例门面，并发发生在方法调用层，不在客户端实例层。

两个边界情形：其一，若某条查询返回条件写冲突，异常在 `await` 之后由 `_raise_chroma_error` 抛出，`gather` 默认会把这个异常抛给调用方——若调用方用 `return_exceptions=True`，则异常作为结果元素返回。其二，若客户端被错误地跨线程/跨循环使用，按循环缓存会为新循环再建一份会话，安全但资源翻倍；这正是注释里"每循环一份客户端"想规避的问题——它把难懂的 asyncio 错误换成可接受的重复资源。

最后是关闭阶段：`await async_client` 的上下文退出或 `System.stop()` 触发 `AsyncFastAPI.stop()`，后者用 `@async_to_sync` 把 `_cleanup` 同步化，在循环里逐个 `await client.aclose()` 关闭 `_clients` 里的每份会话。若三条查询尚未全部完成就退出上下文，`gather` 的取消会传播到各协程——但这不在库的责任范围，库只保证会话能被正确关闭。

<figure class="wiki-viz" data-viz="chroma-ac-trace" data-kind="trace-path" data-title="三次并发查询沿等待点与汇合点走过的实际轨迹"></figure>

## 关键取舍

**await 贯穿全链而非线程池包装**：从工厂、门面到后端每层都是原生协程，没有 `run_in_executor` 兜底。好处是并发粒度细、无线程开销；代价是整条链必须一致异步，任何一层漏写 `await` 都会破坏语义。

**按事件循环缓存会话**：每循环一份 `httpx.AsyncClient`，避开跨循环共享的 asyncio 错误。好处是安全、无锁；代价是多循环场景资源翻倍，清理时要遍历关闭所有会话。

**校验与计算仍同步**：`CollectionCommon` 的校验、embedding 计算没有异步化，只有 I/O 等待点可并发。好处是复用同步逻辑；代价是 CPU 密集部分不能靠异步加速——它是 I/O 并发工具，不是计算并行工具。

**构造期也必须 await**：身份校验是网络请求，所以 `create` 是协程、同步 `from_system` 抛 `NotImplementedError`。好处是构造不阻塞；代价是异步客户端不能在同步上下文里随手创建。

**清理走同步桥**：`stop()` 用 `async_to_sync` 关异步会话，适配 System 的同步生命周期。好处是复用同步生命周期；代价是需要一座明确标注"勿用于生产路径"的桥。

**能力不扩张**：异步版与同步版的方法集合、错误语义一致，只换执行方式。好处是心智模型统一；代价是想要条件事务等能力仍要看部署形态，与异步无关。

## 边界与常见误解

- **误解：AsyncClient 用线程池把同步调用包成异步。** 全链是原生协程，`await` 从工厂贯穿到 `httpx.AsyncClient.request`，没有 `run_in_executor`。
- **误解：可以在同步代码里 `AsyncClient.from_system(...)` 构造。** 该入口抛 `NotImplementedError`，必须用 `await AsyncClient.from_system_async(...)` 或 `await create(...)`。
- **误解：并发查询会共用同一份 httpx 会话且线程安全。** 会话按事件循环哈希缓存，同循环共用一份、不同循环各一份；并发隔离靠的是协程与独立请求对象，不是锁。
- **误解：异步化让参数校验与 embedding 计算也并发。** 校验与 embedding 仍是同步的 `CollectionCommon` 逻辑，只有 I/O 等待点能让出控制权。
- **误解：能力比同步版更多。** 条件事务仍要 HTTP 前端（`_require_http_conditional_transactions`），索引状态在本地通道仍不可用——异步只改变执行方式。
- **误解：`async_to_sync` 是推荐的同步调用方式。** 源码注释明确"不应在生产代码路径使用"，它只服务于测试与 `AsyncFastAPI.stop()` 的清理桥。
- **误解：多条查询的汇合在库内部完成。** 库只保证每个方法可 await；`asyncio.gather` 的汇合发生在调用方，库内没有显式并发控制或队列。
- **误解：`_clients` 的键是客户端 id。** 键是事件循环哈希，拿不到循环时退化为 0；设计动机是"一个客户端只服务一个事件循环"。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 异步工厂与 settings 改写 | `chromadb/__init__.py` 的 `AsyncHttpClient` |
| 异步门面与构造协程 | `chromadb/api/async_client.py` 的 `AsyncClient` |
| 按循环缓存会话与清理 | `chromadb/api/async_fastapi.py` 的 `AsyncFastAPI` |
| 三层异步抽象 | `chromadb/api/async_api.py` 的 `AsyncClientAPI`、`AsyncServerAPI` |
| 异步集合接口 | `chromadb/api/models/AsyncCollection.py` 的 `AsyncCollection` |
| 异步到同步的桥 | `chromadb/utils/async_to_sync.py` 的 `async_to_sync` |

## 参考

- [Chroma AsyncClient 源码](https://github.com/chroma-core/chroma/blob/main/chromadb/api/async_client.py)
- [Chroma 文档：Python 异步客户端](https://docs.trychroma.com/docs/run-chroma/python)
- [httpx 异步客户端文档](https://www.python-httpx.org/async/)

## 与主核 / AI 的关系

对高并发 RAG 服务而言，AsyncClient 是把"一次请求多Query"场景从串行等 I/O 变成并发等 I/O 的关键：十几条向量查询在同一事件循环里一起发出、一起等待，网络空闲时间被充分利用，而不必为每条查询开一个线程。它与同步版共用参数校验、序列化与结果结构，迁移成本低；同时它把并发的汇合点留给调用方（`gather`），让应用能按自己的超时与取消策略组织查询。理解"按循环缓存会话、await 贯穿全链、能力不扩张"三条，就能在享受异步吞吐的同时，避开跨循环、误用同步入口与能力误判的坑。
