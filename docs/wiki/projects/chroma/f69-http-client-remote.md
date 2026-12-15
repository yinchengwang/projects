---
project: chroma
feature: http-client-remote
title: HttpClient 远程客户端：把门面调用翻译成 HTTP 请求
page_type: feature
schema_version: 2
refs:
  - path: chromadb/__init__.py
    symbols: [HttpClient, AsyncHttpClient]
  - path: chromadb/api/client.py
    symbols: [Client, _add, _require_http_conditional_transactions]
  - path: chromadb/api/base_http_client.py
    symbols: [BaseHTTPClient, resolve_url, _build_limits, _raise_chroma_error, _clean_params]
  - path: chromadb/api/fastapi.py
    symbols: [FastAPI, _make_request, _query, get_api_url, get_request_headers]
  - path: chromadb/config.py
    symbols: [System, Settings, instance]
  - path: chromadb/errors.py
    symbols: [error_types, ConditionalWriteConflictError]
---

# HttpClient 远程客户端：把门面调用翻译成 HTTP 请求

## 先讲个场景

你的应用跑在一台机器上，Chroma 服务跑在另一台机器上，中间隔着网络。你不想关心 HTTP 方法、URL 拼装、JSON 序列化、连接池保活这些细节，只想拿到一个和本地版一模一样的 `Collection` 对象，然后照常 `add`、`query`、`get`。`chromadb.HttpClient(host="10.0.0.5", port=8000)` 给你的就是这样的对象：它返回的仍然是 `Client`，仍然是同一份 `Collection` 类，方法签名一字不差。差别全在背后——这个 `Client` 的后端不再是本地 Rust 绑定，而是 `FastAPI`，一个把每个操作翻译成 HTTP 请求发给服务端的 `ServerAPI` 实现。这一页要讲清楚这次"翻译"具体做了什么：URL 怎么拼、请求体怎么序列化、连接怎么复用、错误怎么还原成 Python 异常，以及为什么换服务端实现时客户端代码一行都不用改。

为了把抽象讲实，可以先想一个具体可观察的现象：同一个 `col.query(...)` 调用，在本地模式下耗时主要是向量计算，在远程模式下却会额外包含一次 JSON 序列化与网络往返；当服务端返回条件写冲突时，本地模式根本不会遇到这个错误，而远程模式会抛出一个带 `chroma-trace-id` 的 `ConditionalWriteConflictError`。这些差异不是 `Collection` 层能感知的——它只看见参数被接收、结果被返回，或者异常从调用栈里冒出来。这正是分层设计想要的效果：把网络独有的复杂度封在一个可替换的后端里，让业务代码在两种部署形态下保持同一副面孔。

## 一句话职责

`HttpClient` 把 `chroma_api_impl` 设成 `FastAPI`，让 `Client` 门面把每个集合操作转发给这个 HTTP 后端；后端用 `BaseHTTPClient` 拼 URL、建连接池、发请求、把响应与错误还原成 Python 对象，从而让网络细节不外泄到 `Collection` 层。

## 机制是什么

### 工厂只做配置，装配交给门面

`HttpClient` 定义在 `chromadb/__init__.py`，和 PersistentClient 一样是返回 `ClientAPI` 的工厂函数。它把 `settings.chroma_api_impl` 设成 `chromadb.api.fastapi.FastAPI`，把 host、port、ssl、headers 逐个写进 settings；若 settings 里已有的 host/port 与参数冲突，抛 `ValueError` 阻止两处配置打架。它同样把 tenant、database 转成字符串，最后 `return ClientCreator(...)`。注意它没有实例化任何 HTTP 对象——真正的 `FastAPI` 是在 `Client.__init__` 里通过 `self._system.instance(ServerAPI)` 解析出来的。工厂的职责到此为止：改 settings、把选择权交给抽象的 `instance()`。

### BaseHTTPClient 与 FastAPI 的分工

HTTP 后端被拆成两层。`BaseHTTPClient` 是与具体 API 无关的传输基座：它持有 settings、算 `keepalive_secs`、用 `_build_limits` 生成 `httpx.Limits`、提供静态的 `resolve_url` 与 `_clean_params`、定义 `_raise_chroma_error` 把错误响应映射成异常。`FastAPI` 继承 `BaseHTTPClient` 与 `ServerAPI`，负责具体端点：它用 `resolve_url` 算出 `_api_url`，建一个 `httpx.Client` 会话，设置请求头与鉴权，然后每个方法（如 `_query`、`_add`、`heartbeat`）调用 `_make_request` 发请求并把 JSON 响应组装成 `QueryResult` 等类型。一层管"怎么发"，一层管"发什么、收什么"，这就是清单说的"分工"。

### URL 解析是纯字符串运算

`resolve_url` 先调 `_validate_host` 检查 host 是否误传了 URL 却没写协议；若 host 以 `http` 开头就跳过端口拼接，否则用解析出的 scheme 或 ssl 开关决定 `http`/`https`，把 `chroma_server_http_port` 拼到 netloc 后，再把 `default_api_path`（默认 `APIVersion.V2`）接到路径末尾，最后用 `urlunparse` 拼成完整 URL，并对路径做 `quote` 防重复斜杠。这段代码不碰网络，纯粹是把 host、port、ssl、path 四个配置折叠成一个基址。理解它是纯函数，就不会奇怪为什么建客户端时还没联网就已经能拿到 `_api_url`。

### 请求与错误都收敛到一个方法

`FastAPI._make_request` 是所有请求的唯一出口：若 kwargs 里有 `json`，就用 `orjson.dumps` 加 `OPT_SERIALIZE_NUMPY` 序列化成 `content`（因为 httpx 自带的序列化更慢）；用 `urllib.parse.quote` 转义路径；拼出完整 URL 后 `self._session.request`；把响应交给 `BaseHTTPClient._raise_chroma_error`；最后 `orjson.loads` 返回字典。`_raise_chroma_error` 先试 `raise_for_status`，失败时解析响应体的 `error` 与 `message` 字段，查 `error_types` 字典还原成对应异常——条件写冲突会被映射成 `ConditionalWriteConflictError`，并把响应头里的 `chroma-trace-id` 挂到异常上。所有端点共享这条出口，因此错误语义在几十个方法里完全一致。

<figure class="wiki-viz" data-viz="chroma-hc-struct" data-kind="struct-layout" data-title="HttpClient 的字段布局：门面、基座与 FastAPI 三层各持有哪些字段"></figure>

### 连接池与保活由设置驱动

`BaseHTTPClient.__init__` 从 settings 读 `chroma_http_keepalive_secs`（默认 40 秒）与两个连接上限，交给 `_build_limits` 生成 `httpx.Limits`，作为 `http_limits` 属性暴露。`FastAPI.__init__` 建 `httpx.Client` 时把 `limits=self.http_limits`、`timeout=None` 传进去；若 `chroma_server_ssl_verify` 有值，还把它作为 verify 参数。连接池因此不是硬编码，而是 settings 的派生结果——不同部署可以调保活时长与最大连接数，而无需改客户端代码。这也解释了为什么 `BaseHTTPClient` 要继承 `Component`：它需要访问 `system.settings` 才能构建 limits。

### 门面层与传输层的边界

`Client` 门面对所有部署形态是同一份代码：`_add` 只是把 ids、embeddings、tenant、database 等参数转发给 `self._server._add`。当 `_server` 是 `FastAPI` 时，这次转发才进入 HTTP 世界。门面还持有一个 `AdminClient` 用来在构造时校验租户与数据库存在，`get_user_identity`、`maybe_set_tenant_and_database` 处理身份。换句话说，身份校验、参数转发、结果包装都在门面；URL、序列化、连接池、错误映射都在传输层。这道边界是"换服务端实现不改客户端代码"的直接原因。

### 条件事务的 HTTP 专属守卫

`Client._require_http_conditional_transactions` 检查 `chroma_server_http_port is None`，为空就抛 `NotImplementedError`，说明条件事务只支持通过 HttpClient 连接服务端。这里的判断依据是端口是否配置——本地嵌入式实现根本没有端口。这个守卫把"哪些能力依赖服务端"显式化：普通 add/query 在两种模式下都可用，条件事务则需要真正的 HTTP 前端。它也是理解"接口签名一致、能力分层"这一规律的又一个落点。

### 与本地模式的同构与差异

把 `HttpClient` 和 f68 的 `PersistentClient` 并排：两者都返回 `Client`、都经 `System.instance(ServerAPI)` 解析后端、都用 `CollectionCommon` 校验参数。差异只在解析结果——本地是 `RustBindingsAPI` 直接调绑定，远程是 `FastAPI` 发 HTTP。这一同构让"从本地迁到集群"在应用层几乎零改动：换构造函数，其余代码不动。代价是远程多了一层网络——延迟、超时、限流、错误映射都成了必须考虑的因素。

## 数据结构长什么样

### FastAPI 实例字段

`FastAPI.__init__` 依次设置 `_opentelemetry_client`、`_product_telemetry_client`、`_settings`、`_api_url`、`_session`、`_header`，若配置了 `chroma_client_auth_provider` 还设 `_auth_provider`。`_api_url` 由 `resolve_url` 算出，是后续所有请求的基址；`_session` 是 `httpx.Client`，承载连接池与请求头；`_header` 默认带 `Content-Type: application/json` 与带版本号的 `User-Agent`。这些字段构造完就不再变，实例本身是无状态的请求转发器。它同时继承 `BaseHTTPClient` 与 `ServerAPI`：前者送来连接基座与 URL/错误工具，后者规定它必须实现的一整套方法名。两份继承拼在一起，才让这个对象既能被门面当成后端调用，又能真的把请求发到网络上。

### 基类的字段：连接策略的派生链

`BaseHTTPClient` 持有 `_settings`、`pre_flight_checks`、`DEFAULT_KEEPALIVE_SECS = 40.0`，以及派生的 `keepalive_secs` 与 `_http_limits`。`_build_limits` 根据 `keepalive_secs`、`max_connections`、`max_keepalive_connections` 三个可选设置生成 `httpx.Limits`；未设置时用默认值或不传。`http_limits` 属性只读返回这份 limits。把连接策略做成"settings 的派生值"，让测试能用不同 settings 注入不同连接池行为，而不改传输代码。值得注意的是 `pre_flight_checks` 在基类里只声明为 `None`，`get_pre_flight_checks` 在 FastAPI 里另有实现——这说明预检能力是可选钩子，不是每次请求都走的必经之路。

### 三类端点的请求体形状

`FastAPI` 的方法虽然多，请求体就三种形状。第一类是命名空间管理，如 `list_collections` 发 GET 并用 `_clean_params` 把 `limit`/`offset` 里的 None 值剔掉后再作为查询参数——注释指出 httpx 会保留 None 为空值，与 requests 行为不同，所以必须清洗。第二类是集合写入，如 `create_collection` 发 POST，body 由 `name`、`metadata`、`configuration`、`schema`、`get_or_create` 五个键组成，其中 configuration 经 `create_collection_configuration_to_json`、schema 经 `serialize_to_json` 转成传输格式。第三类是记录级操作，`_submit_batch` 用 `_batch_payload` 组装 ids/embeddings/metadatas/documents/uris，`_query` 则组装 ids/query_embeddings/n_results/where/where_document/include。三类之外还有一个查询参数变体：`_count` 把 `read_level.value` 放进 params。把它们归成几类，就不会被几十个方法的表面数量吓住——它们都在复用同一套请求体构造习惯。

### 请求负载的形状

`_batch_payload` 把一批 ids、embeddings、metadatas、documents、uris 组装成字典：metadatas 先经 `serialize_metadata` 转成传输格式，embeddings 在 `supports_base64_encoding()` 为真时经 `optional_embeddings_to_base64_strings` 编码成 base64 字符串，否则原样传。`_query` 的请求体则是 `ids`、`query_embeddings`、`n_results`、`where`、`where_document`、`include` 六个键。响应侧 `QueryResult` 从 JSON 的 `ids`/`distances`/`embeddings`/`metadatas`/`documents`/`uris`/`included` 组装，metadatas 再经 `deserialize_metadata` 还原。序列化与反序列化集中在 `_make_request` 与几个 `_get_result_from_json` 之类的辅助方法里。

### 错误表与追踪头

`chromadb/errors.py` 的 `error_types` 是一张从错误名字符串到异常类的字典，`_raise_chroma_error` 用它把服务端返回的 `error` 字段还原成 Python 异常；`ConditionalWriteConflictError` 是其中一种，对应 409 状态码与固定消息。每个异常还可能挂一个 `trace_id`，来自响应头 `chroma-trace-id`，方便跨服务排障。这张表让"服务端错误"与"客户端异常"一一对应，是 HTTP 边界上最重要的语义还原结构。

<figure class="wiki-viz" data-viz="chroma-hc-tree" data-kind="tree-ops" data-title="一次 HttpClient 请求沿门面、基座、会话三层逐层推进时访问过的节点"></figure>

## 怎么实现的

### 从工厂到会话的构造路径

调用 `HttpClient(host=..., port=...)` 后，工厂把 host/port/ssl/headers 写进 settings 并设 `chroma_api_impl` 为 FastAPI。`Client.__init__` 经 `SharedSystemClient` 拿到一个以 uuid4 为标识的 System——因为 HTTP 客户端的配置各不相同，不能像本地模式那样按目录共享。`System.instance(ServerAPI)` 看到抽象类型，按 `chroma_api_impl` 解析出 `FastAPI` 类并实例化：`FastAPI.__init__` 先 `super().__init__(system)` 让基类读 settings 构建 limits，再解析 `_api_url`、建 `httpx.Client`、填请求头、装鉴权提供者。构造结束，`Client._server` 就是这台可发请求的 FastAPI 实例。

### 一次 add 的完整翻译

`collection.add(...)` 先经 `CollectionCommon` 校验 ids、embeddings、documents 等，再调门面的 `_add`。门面 `_add` 把参数连同 tenant、database 转发给 `FastAPI._add`。后者调 `_submit_batch`，`_submit_batch` 再调 `_make_request("post", url, json=self._batch_payload(batch))`。`_make_request` 用 orjson 把 payload 序列化成 `content`，转义路径，拼上 `_api_url`，通过 `_session.request` 发出，把响应交给 `_raise_chroma_error` 检查，最后 `orjson.loads` 返回。整条链上，业务参数从 Python 对象变成 JSON 字节，再变成服务端能理解的集合写入请求。

### 路径转义与 URL 拼接的顺序

`_make_request` 里有一个容易忽略的细节：`urllib.parse.quote(path, safe="/")` 只转义路径段里的特殊字符、保留斜杠，然后才与 `_api_url` 拼接。顺序很重要——先拼后转义会把基址里的 `http://` 也转义掉。`resolve_url` 里也对路径做过一次 `quote(path.replace("//", "/"))`，两处配合保证带集合 UUID 的路径既唯一又合法。理解这两次转义的位置，就不会在自定义 tenant/database 名含特殊字符时踩坑。

### 状态码到异常的还原

`_raise_chroma_error` 的逻辑分三段。第一段 `resp.raise_for_status()` 成功就直接返回。第二段捕获 `HTTPStatusError` 后解析响应体：`error` 字段是 `ChromaError` 且状态码 409、消息是 `conditional write conflict` 时构造 `ConditionalWriteConflictError`；否则若 `error` 在 `error_types` 里就用对应类构造异常。构造时若响应头有 `chroma-trace-id`，挂到异常的 `trace_id` 上。第三段若没能映射成 Chroma 异常，就再次 `raise_for_status`，或直接抛带响应文本的普通 `Exception`。三段保证"能还原就还原、不能就保留原始信息"，不会静默吞错。

<figure class="wiki-viz" data-viz="chroma-hc-flow" data-kind="flow-chart" data-title="HttpClient 请求在 URL 解析、错误映射与能力守卫三个条件处分出的路径"></figure>

### 保活与上限如何生效

连接策略的字符串路径是：`HttpClient` 不设置 keepalive，沿用 `Settings` 的 `chroma_http_keepalive_secs = 40.0`；`BaseHTTPClient.__init__` 读到它赋给 `keepalive_secs`，再读两个连接上限一起交给 `_build_limits`；`_build_limits` 把这些非空值放进 `httpx.Limits` 的 `keepalive_expiry`、`max_connections`、`max_keepalive_connections`；`FastAPI.__init__` 把 `http_limits` 传给 `httpx.Client`。于是同一份 Python 客户端在不同部署里可通过设置调整连接复用强度，代码不变。

### 返回值如何还原成领域对象

`_query` 拿到 JSON 后要做两件事：把 `metadatas` 里每个 metadata 经 `deserialize_metadata` 还原（因为服务端把 SparseVector 转成了传输格式），然后组装成 `QueryResult`，其中 `data` 恒为 None——注释写明数据由客户端的 loadable 机制水合，服务端不返回。`_get` 与 `_peek` 也走类似的 `_get_result_from_json` 路径。响应侧的反序列化与请求侧的序列化对称，共同构成 HTTP 边界上的类型转换层。

### 鉴权头与自定义头

`FastAPI.__init__` 把 `chroma_server_headers` 放进 `_header`，补上 `Content-Type` 与 `User-Agent`，再 `self._session.headers.update(self._header)`。若配置了 `chroma_client_auth_provider`，则 `require` 出提供者，调 `authenticate()` 拿一组秘密值，逐个写进会话头。`get_request_headers` 返回会话头的字典副本，`get_api_url` 返回基址——这两个方法也被 `SharedSystemClient` 用来从现有客户端提取云 API key。鉴权因此是"构造期写进会话头"的一次性动作，不在每次请求里重复计算。

### 为什么网络细节不外泄

把上面几段合起来看：`Collection` 只看到校验过的参数与 `QueryResult`/`GetResult` 等领域对象；门面只看到转发；URL、JSON、连接池、状态码这些网络概念全部封在 `BaseHTTPClient` 与 `FastAPI` 里。任何一层想把后端换成别的传输（比如 gRPC），只需替换 `chroma_api_impl` 的解析结果，上层代码不受影响。这就是"网络细节不外泄"的实质——不是隐藏，而是把网络概念隔离在一个可替换的实现边界内。

## 一次操作里数据怎么变

设 `client = chromadb.HttpClient(host="10.0.0.5", port=8000)`，随后 `col = client.get_collection("docs")`，再 `col.query(query_embeddings=..., n_results=5)`。

构造期：工厂把 settings 的 `chroma_api_impl` 改成 `chromadb.api.fastapi.FastAPI`，host/port 写入 settings。`SharedSystemClient` 用 uuid4 生成标识，建 System、装遥测与 ServerAPI、启动。`FastAPI` 实例化：`resolve_url("10.0.0.5", port=8000, ssl=False, default_api_path=V2)` 得到 `http://10.0.0.5:8000/api/v2`；`_build_limits` 用默认 40 秒保活生成 limits；建 `httpx.Client(timeout=None, limits=...)`，填上请求头。门面再校验默认租户与库存在——这一步也是 HTTP 请求，走 `get_tenant`/`get_database`。

`get_collection`：`Client.get_collection` 先查身份，再把 name、tenant、database 转发给 `FastAPI.get_collection`，后者 `_make_request("get", "/tenants/.../databases/.../collections/...")`，会话发出 GET，响应经 orjson 解析成集合模型，门面包装成 `Collection` 返回。此时没有任何向量数据被传输，只有集合元数据。

`query`：参数先在 `CollectionCommon._validate_and_prepare_query_request` 里校验 include 与 n_results，经门面 `_query` 转发到 `FastAPI._query`。请求体六个键经 orjson 序列化，`query_embeddings` 由 `convert_np_embeddings_to_list` 转成列表；`include` 里的 `data` 被过滤掉。POST 发到 `/tenants/{tenant}/databases/{database}/collections/{id}/query`。服务端返回 JSON 后，`deserialize_metadata` 还原元数据，`QueryResult` 组装完成，`data` 置 None。用户拿到的对象与本地模式完全同型。

两个失败分支：若服务端返回 409 且消息为 `conditional write conflict`，`_raise_chroma_error` 抛 `ConditionalWriteConflictError` 并挂上 `chroma-trace-id`；若用户试图在这个客户端上开条件事务但端口未配置，`Client._require_http_conditional_transactions` 先抛 `NotImplementedError`，请求根本不会发出。前者是服务端语义的还原，后者是客户端能力的本地守卫，两者发生在 HTTP 边界的不同侧。

再看一次带过滤条件的查询如何走完整条链。用户传 `where={"category": "news"}`、`include=["metadatas", "documents", "distances"]` 给 `col.query`。`CollectionCommon._validate_and_prepare_query_request` 先校验 where 结构与 include 的合法性、检查 n_results 为正数、必要时触发 embedding 计算；门面 `_query` 把 where 连同 tenant/database/collection_id 一起转发。`FastAPI._query` 过滤掉 include 里的 `data`，把剩余参数序列化成六个键的请求体，POST 到 query 端点。服务端按 where 过滤后再做近邻搜索，返回每条命中的 id、距离、元数据与文档；客户端 `deserialize_metadata` 把传输格式的元数据还原，`QueryResult` 按用户请求的 include 顺序组装——未请求的字段留空而不是丢掉记录。整个过程里 where 条件、embeddings 与结果集都经过了一次 JSON 往返，这正是远程模式相对本地模式额外付出的序列化成本。

连接层的状态也在构造后固定下来：`httpx.Client` 的会话复用 `_api_url` 与连接池，`keepalive_expiry=40` 让空闲连接保活 40 秒。若应用连续发几百次 query，这些请求会复用同一批 TCP 连接，避免每次握手；若两个请求并发发出，`max_connections` 决定是否排队。这些都是构造期就写入会话、请求期自动生效的行为，业务代码无需干预——这也是"网络细节不外泄"在性能层面的体现。

## 关键取舍

**门面与传输分层**：`Client` 只转发、`FastAPI` 只翻译、`BaseHTTPClient` 只管传输。职责清晰让实现可替换，代价是一次 add 要跨多层方法调用才落到网络。

**错误还原靠字典**：`error_types` 把服务端错误名映射成 Python 异常，语义一致、易于扩展；代价是新增错误类必须两端同步维护映射表，否则会退化成普通异常。

**orjson 而非标准库**：`_make_request` 用 `orjson` 并对 numpy 数组特殊处理，序列化更快；代价是多一个依赖，且序列化逻辑集中在传输层而非数据模型里。

**连接池配置驱动**：keepalive 与连接上限来自 settings，部署可调；代价是行为不直观——同一段代码在不同 settings 下连接复用强度不同，排障要看配置。

**一次鉴权写头**：认证在构造期写进会话头，请求期零开销；代价是 token 轮换要重建客户端或手动改会话头。

**uuid4 标识不共享**：HTTP 客户端各自一台 System，隔离好、配置可不同；代价是多个客户端不能像本地模式那样共享连接池资源。

## 边界与常见误解

- **误解：HttpClient 返回的是专门的 HTTP 客户端类。** 它返回的是同一个 `Client` 门面，`Collection` 类与本地模式共用，差异只在 `_server` 指向 `FastAPI`。
- **误解：工厂会立刻发请求验证连通性。** 工厂只改 settings；`FastAPI` 在 `instance()` 里实例化，真正的请求发生在构造期校验租户/库与后续业务调用时。
- **误解：resolve_url 会访问服务端发现 API 版本。** 它是纯字符串运算，路径前缀来自 `chroma_server_api_default_path` 设置，不经过网络。
- **误解：keepalive 与最大连接数是硬编码的。** 它们由 `chroma_http_keepalive_secs` 等设置经 `_build_limits` 派生，可通过 settings 调整。
- **误解：所有错误都会变成 Chroma 异常。** `_raise_chroma_error` 只映射 `error_types` 里的错误名；无法映射时抛带响应文本的普通 `Exception`。
- **误解：HttpClient 和 PersistentClient 的 System 标识一样。** HTTP 用 `uuid4` 各自独立，本地用 `persist_directory` 路径共享；后者 settings 必须完全一致。
- **误解：条件事务在 HttpClient 上一定可用。** 门面用 `chroma_server_http_port is None` 守卫，端口没配置时抛 `NotImplementedError`。
- **误解：`query` 响应里的 `data` 字段是服务端算好的。** 注释明确 `data` 由客户端 loadable 机制水合，`FastAPI._query` 把它置 None。
- **误解：请求路径里的特殊字符会由 httpx 自动转义。** 源码特意先做 `urllib.parse.quote(path, safe="/")` 再拼 URL；先拼后转义会把 `http://` 的斜杠也转义掉，所以顺序是硬约束。
- **误解：`list_collections` 里的 `limit=None` 会作为空查询参数发送。** `_clean_params` 把 None 值剔掉——注释指出 httpx 不像 requests 那样自动移除 None，不清洗会发出 `limit=` 这种空值。
- **误解：鉴权 token 在每次请求时重新计算。** `chroma_client_auth_provider` 只在构造期调一次 `authenticate()`，结果写进会话头；token 轮换需要重建客户端。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| HttpClient 工厂与 settings 改写 | `chromadb/__init__.py` 的 `HttpClient` |
| 门面转发与条件事务守卫 | `chromadb/api/client.py` 的 `Client` |
| 传输基座、URL 与错误映射 | `chromadb/api/base_http_client.py` 的 `BaseHTTPClient` |
| 端点翻译与会话构造 | `chromadb/api/fastapi.py` 的 `FastAPI` |
| 后端解析 | `chromadb/config.py` 的 `System` |
| 错误名到异常的映射表 | `chromadb/errors.py` 的 `error_types` |

## 参考

- [Chroma FastAPI 客户端源码](https://github.com/chroma-core/chroma/blob/main/chromadb/api/fastapi.py)
- [Chroma 文档：Python HTTP 客户端](https://docs.trychroma.com/docs/run-chroma/python)
- [Chroma GitHub 仓库](https://github.com/chroma-core/chroma)

## 与主核 / AI 的关系

对 RAG 应用而言，HttpClient 是把本地原型推向生产的分界线：多个进程、多台机器共享同一个向量库，靠的就是这层 HTTP 翻译。它与 PersistentClient 共用 `Collection` 接口，让迁移几乎零成本；同时它引入了网络特有的失败模式——超时、限流、条件写冲突——并通过 `error_types` 与 `chroma-trace-id` 把这些失败以可诊断的形式交回应用层。理解门面与传输的分层，就能在出现“本地能跑、远程报错”的问题时，快速定位是配置、URL、鉴权还是错误映射环节出了偏差。
