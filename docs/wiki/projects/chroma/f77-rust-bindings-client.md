---
project: chroma
feature: rust-bindings-client
title: Rust 绑定客户端：RustBindingsAPI 把同一套 ServerAPI 直接落到进程内 Rust 内核
page_type: feature
schema_version: 2
refs:
  - path: chromadb/api/rust.py
    symbols: [RustBindingsAPI, __init__, start, stop, create_collection, get_collection, delete_collection, _get, _add, _update, _upsert, _query, _delete, _get_indexing_status, _search, _fork, _begin_conditional_transaction, get_max_batch_size, reset, get_version]
  - path: chromadb/chromadb_rust_bindings.pyi
    symbols: [Bindings, GetResponse, QueryResponse, SqliteDBConfig, MigrationHash, MigrationMode, GetTenantResponse, DatabaseFromBindings]
  - path: chromadb/config.py
    symbols: [Settings, chroma_api_impl]
  - path: chromadb/__init__.py
    symbols: [RustClient]
  - path: chromadb/api/fastapi.py
    symbols: [FastAPI]
---

# Rust 绑定客户端：RustBindingsAPI 把同一套 ServerAPI 直接落到进程内 Rust 内核

## 先讲个场景

一个本地知识库工具想把一万条笔记和它们的向量放进 Chroma，但不想先起 HTTP 服务：在桌面应用里起一个后台进程对最终用户是个负担，关程序时还要记得收尾。`chromadb.api.rust.RustBindingsAPI` 就是给这种「同进程」用法准备的：它实现 `ServerAPI` 的全部接口，把每个请求翻译成对 `chromadb_rust_bindings.Bindings` 的方法调用，而后者是 PyO3 暴露出来的 Rust 内核对象，直接运行在调用进程里。选它只需在 `Settings` 里写 `chroma_api_impl="chromadb.api.rust.RustBindingsAPI"`——正好是 `Settings` 的默认值；`RustClient(path=...)` 还会帮你显式设置它。本页讲清楚：这一层到底做了什么（几乎只做参数换形和类型翻译），为什么它省掉了开销（没有 HTTP 序列化、没有跨进程边界，调用是进程内函数调用），以及它**没有**实现哪些能力（fork、indexing status、search 表达式、附加函数、条件事务都在本地模式里抛 `NotImplementedError`）。任务清单里提到的「Rust 方法映射表」在源码中并不存在独立表结构，映射写在 `RustBindingsAPI` 的各个方法体内；任务清单关于「本地模式更快」的因果，也应在读完下面证据后视为一种合理推断，而非本文件给出的测量结论。

## 一句话职责

`RustBindingsAPI` 是 `ServerAPI` 的 Rust 绑定实现：初始化时根据文件句柄上限计算 `hnsw_cache_size`，`start()` 构造 `SqliteDBConfig` 与 `Bindings`，此后每个 admin/collection 操作把 Python 参数变换成绑定能接收的形态（JSON 字符串、`str(id)`、枚举值）后直调 `self.bindings.<method>`，再把返回的绑定类型重包成 Chroma 的旧式 Python 模型类型。

## 机制是什么

### 它处理的不是「客户端」而是「后端」

Chroma 的用户面对象有 `Client`、`Collection`、`AsyncClient` 等，而 `RustBindingsAPI` 不在那一层：它继承的是 `ServerAPI`（`chromadb/api/__init__.py`），与 `chromadb.api.fastapi.FastAPI`、`chromadb.api.segment.SegmentAPI` 并列，都是 System 里的一个 Component。用户调用 `client.create_collection(...)` 时，上层 `ClientAPI` 的实现把请求交给它的 `ServerAPI`，而这里的 `ServerAPI` 正是 `RustBindingsAPI`。上层看到的返回是 `chromadb.types.Collection` 与 `QueryResult`/`GetResult` 等 Python 类型——文件头注释说得很直白：绑定类型不应扩散进 Python API，所以在这里做一层 shim 转换。因此「客户端」这个名字容易误解：它是一个后端适配器，不是网络客户端。

### 初始化与生命周期

`__init__` 调父类注册组件，取 `ProductTelemetryClient`；随后用平台相关的接口读文件句柄上限：非 Windows 用 `resource.getrlimit(resource.RLIMIT_NOFILE)[0]`，Windows 用 `ctypes.windll.msvcrt._getmaxstdio()`；把它整除 5 得到 `self.hnsw_cache_size`，注释说明每个 HNSW 索引占 4 个数据文件加 1 个元数据文件。`start()` 才真正建库：若 `is_persistent` 为真，`persist_path` 取 `settings.require("persist_directory")`，`sqlite_persist_path = persist_path + "/chroma.sqlite3"`，否则两者都为 `None`。接着把 `migrations_hash_algorithm` 映射为 `MigrationHash.MD5` 或 `SHA256`，把 `migrations` 映射为 `MigrationMode.Apply` 或 `Validate`，构造 `SqliteDBConfig(hash_type=..., migration_mode=..., url=sqlite_persist_path)`。最后 `self.bindings = chromadb_rust_bindings.Bindings(allow_reset=..., sqlite_db_config=sqlite_config, persist_path=persist_path, hnsw_cache_size=self.hnsw_cache_size)`。`stop()` 若 `bindings` 存在则尝试调 `bindings.close()`（用 `getattr` 防御旧绑定没有 `close`），再 `del self.bindings` 并调父类。

### 为什么少一层开销

走 HTTP 的 `FastAPI` 后端每个操作要将请求编码成 JSON、写 socket、服务端反序列化、计算后再序列化响应并回传。`RustBindingsAPI` 的每个方法体简短到三五句：把 `UUID` 变成 `str(id)`，把 `where`/`where_document` 用 `json.dumps` 变成字符串（绑定的签名要求 `Optional[str]`），调用 `self.bindings.<method>(...)`，再把返回值包成 `CollectionModel` 或 `GetResult`/`QueryResult`/`DeleteResult`。没有 socket、没有 HTTP 服务端、没有额外进程；Python 与 Rust 之间经过的是 PyO3 的 FFI 边界。这一层仍然存在 Python 对象与 Rust 对象之间的转换成本，向量、元数据等大对象也要跨 FFI 传一遍，所以「快一截」是与 HTTP 路径相对而言的合理推断，并非绝对开销为零，也未必对每个小请求都成立。

### 写操作与读操作的参数形状

`_get` 接收 `collection_id`、`ids`、`where`、`limit`、`offset`、`where_document`、`include`，发遥测后调 `self.bindings.get(str(collection_id), ids, json.dumps(where) if where else None, limit, offset or 0, json.dumps(where_document) if where_document else None, include, tenant, database)`，返回 `GetResult(ids=rust_response.ids, embeddings=rust_response.embeddings, documents=rust_response.documents, uris=rust_response.uris, included=include, data=None, metadatas=rust_response.metadatas)`。注意 `offset or 0` 会把 `None` 变成零、把传给绑定的偏移固定成整数；而 `include` 原样传下去，绑定的 `.pyi` 显示 `include` 是字符串列表。`_add` 首参是 `ids`、次参是 `collection_id`，与 `_update`、`_upsert` 的「先 `collection_id` 再 `ids`」顺序恰好相反——两个顺序分别由 `self.bindings.add` 与 `self.bindings.update`/`upsert` 的签名决定，改代码时最容易在这里错位。`_add`/`_update`/`_upsert` 返回 `bool`，而其后 `.pyi` 里 `Bindings.delete` 标注返回 `None`、`_delete` 却接收 `deleted = self.bindings.delete(...)` 并包成 `DeleteResult(deleted=deleted)`，类型标注与消费方式之间的这一差异只能以运行时 PyO3 实际返回为准。`_query` 与 `_get` 同理，把绑定返回的 `QueryResponse` 包成 `QueryResult`，`distances=rust_response.distances`；遥测在 `_query` 里按 `include` 分别统计元数据、文档、URI、距离项数。

### 集合的创建、读取与修改

`create_collection` 先发 `ClientCreateCollectionEvent`（其中 `collection_uuid=str(id)` 的写法值得注意，与常规用法不同）；若传了 `configuration`，用 `create_collection_configuration_to_json_str(configuration, metadata)` 生成 JSON 串，否则为 `None`；若传了 `schema`，用 `json.dumps(schema.serialize_to_json())` 生成串，否则为 `None`。随后调 `self.bindings.create_collection(name, configuration_json_str, schema_str, metadata, get_or_create, tenant, database)`，返回的绑定对象转为 `CollectionModel`，字段逐项抄过去：`id`、`name`、`configuration_json=collection.configuration`、`serialized_schema=collection.schema`、`metadata`、`dimension`、`tenant`、`database`。`get_collection` 与 `get_collection_by_id` 同理，只是绑定调用分别以 `(name, tenant, database)` 和 `(str(collection_id), tenant, database)` 为参数。`get_or_create_collection` 复用 `create_collection(..., get_or_create=True, ...)`。`_modify` 把 `new_configuration` 转成 JSON 串后调 `self.bindings.update_collection(str(id), new_name, new_metadata, new_configuration_json_str)`——注意 `tenant` 与 `database` 没有被传给绑定，与同名方法 `get_collection` 的传法不同。`delete_collection` 直接透传名称、租户与数据库。

### 明确未实现的面

`_fork`、`_fork_count`、`_get_indexing_status`、`_search` 都抛 `NotImplementedError`，消息分别含 `"Collection forking is not implemented for Local Chroma"`、`"Fork count is not implemented for Local Chroma"`、`"Indexing status is not implemented for Local Chroma"`、`"Search is not implemented for Local Chroma"`。条件事务七个方法（`_begin_conditional_transaction` 与六个 `_conditional_*`）都走 `_unsupported_conditional_transactions`，消息说明条件事务只在 `HttpClient` 连 Chroma server 时支持，嵌入式绑定不支持。四个附加函数方法（`attach_function`、`get_attached_function`、`add_attached_function_input`、`detach_function`）同样抛 `NotImplementedError`，指明只支持 `HttpClient`。`get_user_identity` 返回固定的 `UserIdentity(user_id="", tenant=DEFAULT_TENANT, databases=[DEFAULT_DATABASE])`。`reset` 与 `get_version` 直接委托绑定；`get_max_batch_size` 也委托绑定；`get_settings` 返回 `self._system.settings`。`_peek` 不直接调绑定，而是转调 `_get(..., limit=n, include=IncludeMetadataDocumentsEmbeddings)`。

## 数据结构长什么样

这一层的结构分三类：配置与初始化对象、绑定侧的调用与返回类型、Python 侧的返回模型。

**配置与初始化对象。** 第一，`Settings.chroma_api_impl`：注释列表是三种 `ServerAPI` 实现的类路径，默认值就是 `"chromadb.api.rust.RustBindingsAPI"`。第二，`SqliteDBConfig`：由 `chromadb_rust_bindings.pyi` 声明，字段为 `hash_type`（`MigrationHash.MD5`/`SHA256`）、`migration_mode`（`MigrationMode.Apply`/`Validate`）、`url`（持久化目录存在时为 `<persist_path>/chroma.sqlite3`，否则为 `None`）。注意这里的路径是字符串拼接 `persist_path + "/chroma.sqlite3"` 而非 `os.path.join`。第三，`Bindings` 的构造参数：`allow_reset`、`sqlite_db_config`、`persist_path`、`hnsw_cache_size`。第四，`RustBindingsAPI` 的类级注解：`bindings: chromadb_rust_bindings.Bindings`、`hnsw_cache_size: int`、`product_telemetry_client: ProductTelemetryClient`；这三项加上从父类继承的 `_system`，就是实例的全部状态。**特别注意：任务清单提到的「Python 集合方法到 Rust 方法的映射表」在源码里并不存在——没有字典或表结构，只有方法体里逐个 `self.bindings.<x>` 调用。**

**绑定侧的返回类型**（来自 `.pyi`）：`GetResponse` 有 `ids`、`embeddings`、`documents`、`uris`、`metadatas`、`include` 六个属性；`QueryResponse` 有 `ids`、`embeddings`、`documents`、`uris`、`metadatas`、`distances`、`include`，其中除 `ids` 外都是「按查询分组的列表」形态（`distances: Optional[List[List[float]]]`）。`Bindings.create_collection`、`get_collection`、`get_collection_by_id`、`list_collections` 等返回的对象带有 `id`、`name`、`configuration`、`schema`、`metadata`、`dimension`、`tenant`、`database` 字段，`RustBindingsAPI` 用它们的 `.configuration`、`.schema` 等属性去填 `CollectionModel` 的 `configuration_json`、`serialized_schema` 等字段。**Python 侧的返回模型**是 `chromadb.types.Collection` 的具名构造，以及 `GetResult`、`QueryResult`、`DeleteResult`，全部带 `data=None` 与 `included=include` 一类旧式字段，供上层 `CollectionCommon` 与用户代码消费。

把这三类结构放在一起看，可以按「名字里带什么、由谁定义」来区分归属：`chromadb_rust_bindings` 前缀下的类（`Bindings`、`SqliteDBConfig`、`GetResponse`、`QueryResponse`、`GetTenantResponse`、`DatabaseFromBindings` 等）是 Rust 侧暴露的 PyO3 类型，仅在 `rust.py` 内部使用，绝不作为 `ClientAPI` 的返回值流出；`chromadb.types` 与 `chromadb.api.types` 里的 `Collection`、`GetResult`、`QueryResult`、`DeleteResult`、`ConditionalCommitResult`、`SearchResult` 才是对外契约；`Settings` 是 pydantic 风格的配置对象，`chroma_api_impl` 只是其中一个字符串字段。数据在 `rust.py` 中的每一次进出都要在这两套命名空间之间搬运：例如绑定返回的具名 Rust 对象被逐属性拆成 `CollectionModel(id=collection.id, name=collection.name, configuration_json=collection.configuration, serialized_schema=collection.schema, metadata=collection.metadata, dimension=collection.dimension, tenant=collection.tenant, database=collection.database)` 八个具名参数，其中两个字段名发生改写。这种「同名不一致」正是这份 `.pyi` 能当作对照表用的地方——它不是映射表，却是校验字段名是否真实存在的依据。再举一个读路径的对照：绑定返回 `GetResponse` 的六个属性与 `GetResult` 的具名字段并非一一对应——`GetResult` 多出 `included=include`（回显请求的包含项）与 `data=None`（旧式占位），少掉 `include` 本身；`QueryResult` 同理多出 `included`、`data`。这说明搬运不是机械的 `asdict`，而是「绑定字段 + 两个由 wrapper 补上的固定值」。而 wrapper 自身的字段只有三个（`bindings`、`hnsw_cache_size`、`product_telemetry_client`）加父类继承的 `_system`，没有别的缓冲；一旦 `stop()` 执行 `del self.bindings`，这个实例就回到「已停止」状态，再次调用任意集合方法会在 `self.bindings` 处报属性缺失。`product_telemetry_client` 来自 `self.require(ProductTelemetryClient)`，是 System 依赖注入的组件，因此每次调用收集事件都不需要 wrapper 自己维护任何计数器；`_system` 上的 `settings` 只在 `start()`、`get_settings()` 里被读，调用期从不回看配置。换言之，运行期的 `RustBindingsAPI` 不是一个有内部状态的「状态机」，而是一个把参数转给 `bindings` 的薄壳——状态全在 Rust 内核与绑定对象里。

## 怎么实现的

### 如何被选中

`Settings` 的默认值让 `chromadb.Client()`、`RustClient()` 都会走 `RustBindingsAPI`，而 `HttpClient()` 会显式设为另一个实现。也就是说，这条路径并不属于「可选优化」：在当前源码里它是嵌入式客户端的主路径；想要旧 Segment 实现，需要在 Settings 里显式指定 `SegmentAPI`。阅读时若看到文档写「默认是 SegmentAPI」，以源码为准。

### 从 Python 参数到 Rust 参数

每个方法体几乎只用几种转换手法：一，主键与对象标识用 `str(...)` 变成字符串（`str(collection_id)`、`str(id)`）；二，结构化过滤条件 `where`/`where_document` 在非空时用 `json.dumps(...)` 变成字符串，空则传 `None`；三，配置与 schema 用专用序列化函数变成 JSON 字符串（`create_collection_configuration_to_json_str`、`update_collection_configuration_to_json_str`、`dumps(schema.serialize_to_json())`）；四，枚举用三元表达式映射（`MigrationHash`、`MigrationMode`）；五，列表参数（`ids`、`embeddings`、`include`、`tenant`、`database`）原样透传。由此可见这一层并不做数据重排，`Where` 的 Python 结构在这里直接以 JSON 文本越过 FFI 边界，含义由 Rust 侧解析。

### 结果的翻译

读操作的结果对象是逐一字段摘取的：`GetResult` 与 `QueryResult` 从 `rust_response` 同名属性取值并补上 `included=include`、`data=None`；集合元数据对象则把绑定的 `configuration` 字符串改名成 `configuration_json`、把 `schema` 改名成 `serialized_schema` 放进 `CollectionModel`。这一层没有把绑定对象直接返回给上层，所以任何字段增删都只影响 `rust.py` 里的这几处构造与 `.pyi` 的声明。

### 遥测的位置与口径

`create_collection`、`_get`、`_add`、`_update`、`_query`、`_delete` 在调用绑定**之前**捕获事件（`ClientCreateCollectionEvent`、`CollectionGetEvent`、`CollectionAddEvent`、`CollectionUpdateEvent`、`CollectionQueryEvent`、`CollectionDeleteEvent`），参数里有 `collection_uuid=str(collection_id)`、`ids_count`、`limit`、`with_metadata`、`add_amount` 等，按 `include` 是否包含 `"metadatas"` 等字段做三元计数。`_delete` 是唯一的例外：它在调完绑定之后才发 `CollectionDeleteEvent(collection_uuid=str(collection_id), delete_amount=deleted)`，所以它能把删除数量写进事件，而其他事件只能记录请求规模。`_delete` 返回的 `DeleteResult(deleted=deleted)` 因此也建立在绑定 `delete` 当真返回可转数字的值这一运行前提上。

### `start()` 里的条件分支

`is_persistent` 为假（内存模式）时 `persist_path=None`，`sqlite_persist_path=None`，`SqliteDBConfig.url=None`，虽然仍会构造 `SqliteDBConfig` 并传给 `Bindings`；为真时 `persist_path` 是 `persist_directory` 的原始字符串，`url` 是拼接的 `chroma.sqlite3` 路径。两种情况都传 `hnsw_cache_size=self.hnsw_cache_size`。也就是说「内存模式」不是另一个类，只是 `sqlite_config.url` 与 `persist_path` 取 `None` 的分支。

### `stop()` 的防御写法

`stop()` 用 `hasattr(self, "bindings")` 判断是否真正启动过——若 `start()` 在构造 `Bindings` 之前就抛了异常，实例没有 `bindings` 属性，`stop()` 不应因此再报错。`close = getattr(self.bindings, "close", None)` 兼容没有 `close` 的旧绑定。`del self.bindings` 之后父类 `stop()` 继续做组件清理。这一小段是典型的「生命周期方法要幂等」的写法。

### 与 `HttpClient`/`FastAPI` 的关系

`chromadb.api.fastapi.FastAPI` 继承 `BaseHTTPClient` 与 `ServerAPI`，`__init__` 里会 `require("chroma_server_host")` 与 `require("chroma_server_http_port")`，还取 `OpenTelemetryClient`。`RustBindingsAPI` 不继承 `BaseHTTPClient`，`shared_system_client.py` 的注释也把 `RustBindingsAPI` 和 `SegmentAPI` 归为「不含 HTTP 头」的一类，跳过 API key 拉取逻辑。这是判断「它不会发网络请求」的直接源码证据：没有 host、没有 port、没有 HTTP 客户端组件。

### 处理文件句柄上限的取舍

`hnsw_cache_size` 取「每个索引 5 个文件」的除数 5，说明缓存的大小被文件句柄预算直接约束。非 Windows 用 `RLIMIT_NOFILE`，Windows 用 `_getmaxstdio()`，返回值都是「当前进程可同时打开的文件数」。把 `max_file_handles` 换算成索引缓存容量，意味着默认配置下每个索引在 HNSW 缓存中最多驻留一份，若把缓存设得更大就要接受更多的文件句柄消耗。这是一个把 OS 资源限制直接映射成引擎缓存参数的例子。

### 对类型定义的依赖

`rust.py` 从 `chromadb` 根包导入 `CollectionMetadata`、`Embeddings`、`GetResult`、`IDs`、`Where`、`WhereDocument`、`Include`、`Documents`、`Metadatas`、`QueryResult`、`URIs` 等类型，从 `chromadb.api.types` 导入 `ConditionalCommitResult`、`DeleteResult`、`IncludeMetadataDocuments`、`IncludeMetadataDocumentsDistances`、`IncludeMetadataDocumentsEmbeddings`、`ReadLevel`、`Schema`、`SearchResult`；它依赖的 `chromadb_rust_bindings` 是编译好的扩展模块，不是纯 Python。所以这层代码能在没有 Rust 工具链的机器上运行的前提，是安装时已经把扩展编好并随包分发。

## 一次操作里数据怎么变

以 `collection.add(ids=[...], embeddings=[...], documents=[...], metadatas=[...])` 为例，上层 `Collection` 门面先合并默认参数、由 `CollectionCommon` 完成校验与嵌入，稍后调用后端 `_add`：

1. **进入 `_add`**：收到 `ids`、`collection_id`（`UUID`）、`embeddings`、`metadatas`、`documents`、`uris`，以及默认的 `tenant`、`database`。
2. **发遥测**：`self.product_telemetry_client.capture(CollectionAddEvent(collection_uuid=str(collection_id), add_amount=len(ids), with_metadata=len(ids) if metadatas is not None else 0, with_documents=..., with_uris=...))`。注意 `_add` 的参数顺序里 `collection_id` 在前，而调用绑定 `self.bindings.add` 时 `ids` 在前——wrapper 按绑定签名重排。
3. **过 FFI**：`self.bindings.add(ids, str(collection_id), embeddings, metadatas, documents, uris, tenant, database)`。列表与 `UUID` 转字符串都由 wrapper 完成；`embeddings` 在此处已是 Python 列表。
4. **Rust 侧写入**：绑定方法在进程内把数据写入底层存储（持久化模式下由 `SqliteDBConfig` 指向的 sqlite 元数据库与所在目录承载），返回 `bool`。这一步的细节不在 `rust.py`。
5. **返回**：`_add` 把布尔值原样返回，上层据此继续。

对 `_query`：收到 `collection_id`、`query_embeddings`、`ids`、`n_results`、`where`、`where_document`、`include`；发 `CollectionQueryEvent` 后调 `self.bindings.query(str(collection_id), ids, query_embeddings, n_results, json.dumps(where) if where else None, json.dumps(where_document) if where_document else None, include, tenant, database)`；绑定返回 `QueryResponse`，wrapper 用它的 `ids`、`embeddings`、`documents`、`uris`、`metadatas`、`distances` 逐个字段构造 `QueryResult`，`included=include`、`data=None`。中间没有 `json.loads`——响应里的列表和元数据是绑定直接转换出的 Python 对象。对照一次 `_delete`：wrapper 先调 `self.bindings.delete(str(collection_id), ids, json.dumps(where) if where else None, json.dumps(where_document) if where_document else None, limit, tenant, database)`，把返回值赋给 `deleted`，再发遥测、返回 `DeleteResult(deleted=deleted)`。

把三次操作的路径并排看，数据变化的共同点有三：其一，**任何 Python 侧对象都不会在 `_add`/`_query`/`_delete` 里被原地修改**——`ids`、`embeddings`、`metadatas` 都只是被读取后传入绑定，遥测事件里只记录长度与是否非空，不改写请求；其二，**跨越 FFI 的数据大都不做形状变换**，大列表原样过边界，只有标量标识（`UUID` → `str`）、过滤结构（`where`/`where_document` → `json.dumps` 文本）与少量默认值（`offset or 0`）在边界前被改写；其三，**响应只经过一次「装配」**——把绑定返回对象的属性搬到旧式 Python 结果对象里，`included=include`、`data=None` 是恒填字段。若是 `get_collection` 这类元数据类调用，变化路径更短：`name`、`tenant`、`database` 三参数直入 `self.bindings.get_collection`，返回的绑定集合对象被逐字段抄进 `CollectionModel` 后返回。对比 `fastapi.py` 的同名方法，后者要把参数拼进 URL 路径、以 HTTP 动词发出并解析 JSON 响应体；本文件没有 URL、没有动词、没有响应体解析，这正是「少一次网络往返」在数据流上的具体位置。若把面再放宽到集合生命周期：`create_collection` 的输入是 `name`、`schema`、`configuration`、`metadata`、`get_or_create`、`tenant`、`database`，变化是 schema 与配置各自变成 JSON 文本后连同 `metadata` 一起传给 `self.bindings.create_collection`，回来的绑定集合对象被展开成八个字段的 `CollectionModel`，其中 `configuration` 改名为 `configuration_json`、`schema` 改名为 `serialized_schema`。这一路同样没有网络，且相比 `_add`/`_query` 少了一次遥测前的参数转换。

## 关键取舍

### 在一层里做类型翻译还是把绑定类型往下放

文件头注释说得很清楚：为避免绑定类型扩散进 Python API，所以选择在 `RustBindingsAPI` 里做 shim，把绑定对象转成旧式 Python 模型，并用 TODO 记着「将来可能把绑定类型一路往下推并移除 Python 层类型」。这一选择让上层的 `CollectionCommon`、门面与用户代码不需要知道绑定存在；代价是多一次构造、多一份与 `.pyi` 的同步责任（字段名不一致时在构造 `CollectionModel` 时才暴露）。

### 默认实现的选择

`Settings.chroma_api_impl` 默认为 `RustBindingsAPI`，`RustClient` 显式设置它。这向读者传递一个信号：嵌入式场景以 Rust 实现为主路径，旧 Segment 实现需要显式 opt-in。`RustClient` 的文档字符串也提醒它适合测试与开发、不推荐生产。

### 不支持的功能直接失败

不支持的 fork、indexing status、search 表达式、条件事务、附加函数都抛 `NotImplementedError` 并在消息里写明「仅 HttpClient 支持」。这比静默降级或半实现更好诊断：用户一看就知道是本地模式的能力边界。代价是同一套高层代码切换后端与否会得到不同的能力集，需要按 `backend` 区分处理。

## 边界与常见误解

**误解一：`api/rust.py` 里有一张「Python 方法到 Rust 方法的映射表」。** 没有。文件里没有任何字典、`getattr` 路由或注册表；每个方法自己调 `self.bindings.<name>`。如果写图或写文档时画出「映射表」，那是把阅读者脑中的对应关系错画成了源码结构。

**误解二：本地模式省掉了全部拷贝与转换。** 没有。每个调用仍要经过 Python 与 PyO3 的类型转换，大列表（`embeddings`、`metadatas`）要跨 FFI 传递一次，`where` 要 `json.dumps` 成字符串；省掉的是 HTTP 往返与序列化/反序列化，不是 Python 包装层本身。

**误解三：`RustBindingsAPI` 是面向用户的高层客户端。** 不是。它是 `ServerAPI` 实现，用户的 `Client` 与 `Collection` 是另一层；`RustClient` 只是工厂函数，返回 `ClientAPI`，把它装进 `Client` 时把 `Settings` 指明了实现类。

**误解四：它只有全集功能中的一部分才可用，其余会静默忽略。** 恰好相反：不支持的方法抛 `NotImplementedError`，消息写明该功能仅 `HttpClient` 支持。可以据此在客户端代码里预判本地模式的能力边界。

**误解五：`include` 也会被包装成 JSON 字符串。** 不会。`_get`、`_query` 里的 `include` 原样传下去，`.pyi` 里它的类型是字符串列表；只有 `where` 与 `where_document` 被 `json.dumps`。

**误解六：`chroma_api_impl` 默认是 Segment。** 源码 `Settings.chroma_api_impl` 默认为 `"chromadb.api.rust.RustBindingsAPI"`。与旧文档冲突时以此为准。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/api/rust.py` | `RustBindingsAPI` | 全部方法：`__init__`、`start`、`stop`、集合生命周期、`_get`/`_add`/`_update`/`_upsert`/`_query`/`_delete`、`reset`、`get_max_batch_size`、`get_version` |
| `chromadb/api/rust.py` | `_get_indexing_status` / `_search` / `_fork` / `_begin_conditional_transaction` | 明确抛 `NotImplementedError` 的能力边界 |
| `chromadb/chromadb_rust_bindings.pyi` | `Bindings` / `GetResponse` / `QueryResponse` / `SqliteDBConfig` / `MigrationHash` / `MigrationMode` | 绑定侧的类型与签名 |
| `chromadb/api/rust.py` | `create_collection_configuration_to_json_str` / `update_collection_configuration_to_json_str`（导入） | 集合配置→JSON 文本 |
| `chromadb/config.py` | `Settings.chroma_api_impl` | 默认实现类选择 |
| `chromadb/__init__.py` | `RustClient` | 设置 `chroma_api_impl`、`is_persistent`、`persist_directory` 的工厂 |
| `chromadb/api/fastapi.py` | `FastAPI` | 对照的 HTTP 后端，继承 `BaseHTTPClient` |

图一（缓存与资源分层）：<figure class="wiki-viz" data-viz="chroma-rustbind-cache" data-kind="cache-hierarchy" data-title="Rust 绑定客户端在进程内的层级：设置 → Bindings → 文件句柄与 HNSW 缓存"></figure>

图二（调用时序）：<figure class="wiki-viz" data-viz="chroma-rustbind-seq" data-kind="sequence-diagram" data-title="Rust 绑定下一次 add / query 的跨组件时序"></figure>

图三（参数与返回的尺度对照）：<figure class="wiki-viz" data-viz="chroma-rustbind-scale" data-kind="space-scale" data-title="Rust 绑定各调用参数的相对条目尺度"></figure>

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/api/rust.py` 与 `chromadb/chromadb_rust_bindings.pyi`。
- [PyO3 用户指南](https://pyo3.rs/)：从 Python 调用 Rust 扩展模块的 FFI 边界与开销说明。
- [Python `resource` 模块](https://docs.python.org/3/library/resource.html)：`RLIMIT_NOFILE` 语义。
- [Microsoft `_getmaxstdio`](https://learn.microsoft.com/cpp/c-runtime-library/reference/getmaxstdio)：Windows CRT 同时打开文件数。
- [Chroma 文档](https://docs.trychroma.com/)：嵌入式与客户端-服务端两种部署方式。

## 与主核 / AI 的关系

对主核（`engine/db/`）而言，这里的启发是「后端适配器只做翻译、不做策略」：`RustBindingsAPI` 不自己缓存、不自己重试、不自己组织事务，只是把同一套 `ServerAPI` 的调用转成绑定调用。若主核要提供嵌入式与进程外两种运行模式，用同一接口加两个实现、把能力差异显式暴露为错误，比让两套 API 各自演化更可维护。对 AI 工程而言，这页说明「嵌入式」并不等于「没有边界」：FFI 仍在传数据，真正被省掉的是网络往返与序列化；对批大小与数据类型的选择，仍应按吞吐、内存和文件句柄预算做实测。
