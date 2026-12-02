---
project: chroma
feature: python-client
title: Python 客户端分层与共享系统
page_type: feature
schema_version: 1
refs:
  - path: chromadb/api/client.py
    symbols: [Client, HttpClient, PersistentClient, create_collection, SharedSystemClient, AdminClient]
  - path: chromadb/api/async_client.py
    symbols: [AsyncClient, AsyncClientAPI]
  - path: chromadb/api/fastapi.py
    symbols: [FastAPI]
  - path: chromadb/api/segment.py
    symbols: [SegmentAPI]
---
## 一句话职责

用 `Client` / `AdminClient` 门面把租户、数据库、集合操作代理给可替换的 ServerAPI 后端，并用引用计数共享底层 System。

## 机制是什么

**Python 客户端的核心不是「发 HTTP」，而是「门面 + 可插拔后端」。** `chromadb/api/client.py` 第 45 行 `class Client(SharedSystemClient, ClientAPI)`，其 docstring 原文「A client internally stores its tenant and database and proxies calls to a Server API instance of Chroma. It treats the Server API and corresponding System as a singleton, so multiple clients connecting to the same resource will share the same API instance.」——**客户端自己不实现存储，它只是带 tenant/database 上下文的代理**。

**后端由 `chroma_api_impl` 设置决定。** `SharedSystemClient._get_identifier_from_settings`（shared_system_client.py 第 52 行）按 `settings.chroma_api_impl` 分支：`chromadb.api.segment.SegmentAPI` / `chromadb.api.rust.RustBindingsAPI` 用 persist_directory 或 `"ephemeral"` 作标识；`chromadb.api.fastapi.FastAPI` / `AsyncFastAPI` 则用 `str(uuid.uuid4())`——注释解释「FastAPI clients can all use unique system identifiers since their configurations can be independent, e.g. different auth tokens」。**本地实现共享系统、HTTP 实现各自独立**，这是资源模型上的根本区别。

**`AdminClient` 是租户/数据库管理的独立门面。** client.py 第 808 行 `class AdminClient(SharedSystemClient, AdminAPI)`，提供 `create_database` / `get_database` / `delete_database` / `list_databases` 等方法，全部转发 `self._server`。`Client.__init__` 内部会 `self._admin_client = AdminClient.from_system(self._system)` 并 `self._validate_tenant_database(...)`——**每次构造客户端都验证租户和数据库存在**。

## 怎么实现的

**共享系统用类级字典 + 引用计数管理。** `SharedSystemClient` 有 `_identifier_to_system: ClassVar[Dict[str, System]]`、`_identifier_to_refcount: ClassVar[Dict[str, int]]`、`_refcount_lock: ClassVar[threading.Lock]`。`__init__` 先由 settings 得到 identifier，再 `_create_system_if_not_exists`、再 `_increment_refcount`。新系统创建时 `new_system.instance(ProductTelemetryClient)`、`new_system.instance(ServerAPI)`、`new_system.start()`；若 identifier 已存在但 settings 不同，直接 `ValueError("An instance of Chroma already exists for {identifier} with different settings")`——**同标识的配置必须一致**。

**`close()` 的语义是引用计数递减。** client.py 第 734 行 docstring 原文「When the last client using a shared System calls close(), the System is stopped and all resources (database connections, etc.) are released. This is particularly important for PersistentClient to avoid SQLite file locking issues.」实现上先判断 `self._closed` 做幂等，再释放 admin client 的引用，最后 `_release_system(self._identifier)`。`_release_system` 在计数 ≤0 时 `_identifier_to_system.pop(identifier)` 并 `system.stop()`。`__enter__`/`__exit__` 让客户端可作上下文管理器。

**构造失败时也要释放引用。** `Client.__init__` 的 `except Exception` 分支里，若已创建 `_admin_client` 就先释放它，再释放自己的引用——注释明确「If init fails after refcount was incremented, release references to avoid a resource leak」。这类资源泄漏防护在客户端库里很关键。

**条件事务只支持 HTTP 后端。** `_require_http_conditional_transactions`（第 63 行）检查 `self._system.settings.chroma_server_http_port is None`，为 None 就抛 `NotImplementedError("Conditional transactions are only supported when connecting to a Chroma server via HttpClient.")`。**后端能力差异被显式暴露为运行时错误**。

**异步客户端是平行层次。** `chromadb/api/async_client.py` 第 43 行 `class AsyncClient(SharedSystemClient, AsyncClientAPI)`，继承同一个 `SharedSystemClient` 但用 `AsyncClientAPI`；`AsyncClientAPI` 在 `async_api.py` 第 474 行定义。这说明同步/异步共享系统生命周期，只在 API 接口层分叉。

**其它后端实现。** `chromadb/api/fastapi.py` 第 73 行 `class FastAPI(BaseHTTPClient, ServerAPI)`，`chromadb/api/segment.py` 第 127 行 `class SegmentAPI(ServerAPI)`——它们是 `ServerAPI` 的不同实现，被 `SharedSystemClient` 的 `new_system.instance(ServerAPI)` 装配进来。

## 关键取舍

**源码事实：** `chromadb/api/client.py`（875 行）第 45 行 `class Client(SharedSystemClient, ClientAPI)`，docstring 原文「proxies calls to a Server API instance」；第 63 行 `_require_http_conditional_transactions` 在 `chroma_server_http_port is None` 时抛 `NotImplementedError`；第 734 行 `close()` docstring 提到「particularly important for PersistentClient to avoid SQLite file locking issues」；第 783 行 `_validate_tenant_database` 分别调 `get_tenant` / `get_database`。`chromadb/api/shared_system_client.py`（193 行）第 15-17 行三个类级字段；第 43-47 行 settings 不一致抛 ValueError；第 114 行 `_release_system` 最后一个引用时 `system.stop()`。

**架构推论：** 「门面代理」让同一 Python API 覆盖本地 SQLite、Rust 绑定、HTTP 三种部署，后端差异集中在 `ServerAPI` 实现。

**架构推论：** 「引用计数共享 System」避免重复建连接池/缓存，但把「配置必须一致」变成硬约束。

**架构推论：** 「HTTP-only 能力显式报错」比静默降级更诚实，调用方能提前判断部署形态。

**架构推论：** 「构造失败也释放引用」体现客户端库对资源泄漏的重视，值得所有 SDK 借鉴。

**而有一处主核明显更强：连接的会话级可观测性。** PG 有 `pg_stat_activity` 显示每个连接的 user/database/state/query；Chroma 的客户端共享 System 只在 Python 进程内有引用计数，没有跨进程的连接视图。

对 agent 工程的五条启示：其一，**客户端做门面、后端可插拔**；其二，**共享资源用引用计数 + 生命周期钩子**，避免重复初始化；其三，**同标识的配置必须一致**，否则拒绝创建；其四，**后端能力差异显式报错**，不要静默降级；其五，**构造失败路径也要释放资源**，防止泄漏。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/api/client.py` | `Client` | 同步客户端门面，代理 ServerAPI |
| `chromadb/api/client.py` | `AdminClient` | 租户/数据库管理门面 |
| `chromadb/api/client.py` | `create_collection` | 集合创建代理方法 |
| `chromadb/api/client.py` | `SharedSystemClient` | 共享系统的引用计数基类 |
| `chromadb/api/client.py` | `HttpClient` / `PersistentClient` | 文档中的两类部署形态 |
| `chromadb/api/async_client.py` | `AsyncClient` / `AsyncClientAPI` | 异步客户端层次 |
| `chromadb/api/fastapi.py` | `FastAPI` | HTTP ServerAPI 实现 |
| `chromadb/api/segment.py` | `SegmentAPI` | 本地 ServerAPI 实现 |

## 参考

- [Chroma Python API 文档](https://docs.trychroma.com/docs/overview/introduction)
- [Chroma 源码：chromadb/api/client.py](https://github.com/chroma-core/chroma/blob/main/chromadb/api/client.py)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [Python 上下文管理器协议](https://docs.python.org/3/reference/datamodel.html#with-statement)

## 与主核 / AI 的关系

Python 客户端与主核（多模态数据库内核 `engine/db/`）在「**客户端/服务端边界如何划分**」上对照：主核用 SPI 与连接协议，Chroma 用 `ClientAPI`/`ServerAPI` 接口与共享 System。

**其一，门面代理 vs libpq 连接。** `Client` 持有 tenant/database 并代理 `ServerAPI`，对应 libpq 的 PGconn 持有连接参数；两者都把「会话上下文」放在客户端对象里。

**其二，引用计数 System vs 连接池。** `_identifier_to_system` + refcount 对应 PG 连接池的 shared session；不同点是 PG 用 `pg_stat_activity` 可见，Chroma 只在进程内。

**其三，后端可插拔 vs 协议后端。** `FastAPI`/`SegmentAPI`/`RustBindingsAPI` 三种 ServerAPI 对应主核的嵌入式 SDK 与网络内核两条线；都强调同一接口多实现。

**其四，能力探测 vs 服务器版本协商。** `_require_http_conditional_transactions` 检查端口判断能力，对应 PG 用 `server_version_num` 或扩展存在性判断；前者更粗糙但足够。

**其五，构造失败释放 vs 连接回滚。** `Client.__init__` 的 except 分支释放引用，对应 PG 连接失败时回滚事务——**失败路径的资源清理是同一纪律**。

**而有一处主核明显更强：会话状态可观测。** PG 的 `pg_stat_activity.state`、`pg_stat_activity.query` 让管理员看到每个会话在做什么；Chroma 客户端的共享 System 没有对等服务端的会话视图。

对 agent 工程的 4-5 条启示：其一，**SDK 做门面、后端可插拔**；其二，**共享资源要有引用计数与销毁钩子**；其三，**同标识配置不一致要拒绝**；其四，**能力差异显式报错**；其五，**失败路径也要清理资源**，尤其是 agent 长跑进程。
