---
project: lancedb
feature: catalog-namespace
title: Catalog 与命名空间
page_type: feature
schema_version: 1
refs:
  - path: rust/lancedb/src/catalog.rs
    symbols: [Catalog, CatalogConnection, CreateDatabaseRequest, DropDatabaseRequest]
  - path: rust/lancedb/src/database/namespace.rs
    symbols: [LanceNamespaceDatabase, NamespaceClientPushdownOperation, table_freshness, from_namespace_client]
---
## 一句话职责

把数据库/表的编目从表内数据里分离出来，并通过能力协商把部分列举、时间旅行与新鲜度判断下推给命名空间服务。

## 机制是什么

`rust/lancedb/src/catalog.rs` 定义一个两层编目：`Catalog` 管理数据库（database），`Database` 管理表/视图/函数等对象。`Catalog` trait 只有五个方法：

```rust
fn authz(&self) -> Result<Arc<dyn Authorization>>; // 默认 NotSupported
fn uri(&self) -> &str;
async fn create_database(&self, request: CreateDatabaseRequest) -> Result<Arc<dyn Database>>;
async fn drop_database(&self, request: DropDatabaseRequest) -> Result<()>;
async fn list_databases(&self, request: ListDatabasesRequest) -> Result<ListDatabasesResponse>;
async fn connect_database(&self, name: &str) -> Result<Arc<dyn Database>>;
```

`CatalogConnection` 把 catalog 后端与 `EmbeddingRegistry` 绑在一起：`new(catalog)` 默认用 `MemoryRegistry`，`with_embedding_registry` 可替换；`create_database` 返回普通 `Connection`，并把 registry 克隆下去——**embedding 注册表随编目连接传播，保证打开的表能看到同样的注册函数**。

`CreateDatabaseRequest` 有 `exist_ok`（存在则打开）；`DropDatabaseRequest` 有 `ignore_missing` 与 `cascade`（源码注释「Drop every table, view, function, secret and namespace in the database first」）；`ListDatabasesRequest` 有 `limit` / `page_token`，`DatabaseNames` 实现 `Stream` 做分页遍历。

Enterprise 侧 `ConnectCatalogBuilder` 提供 `api_key`、`client_config`、`storage_options`、`sql_host_override`、`oauth_config`、`read_consistency_interval` 等配置——**编目连接本身携带凭证与存储继承策略**。

`rust/lancedb/src/database/namespace.rs` 的 `LanceNamespaceDatabase` 是另一种数据库实现：它把表管理委托给 `lance_namespace` 服务。关键字段 `pushdown_operations: HashSet<NamespaceClientPushdownOperation>` 表示哪些操作下推给服务端；`from_namespace_client` 用 namespace client、实现类型（如 `"dir"` / `"rest"`）、属性与下推集合构造实例，URI 形如 `namespace://{impl}`。

## 怎么实现的

`LanceNamespaceDatabase` 的 `Database` trait 实现展示了一组下推边界：

- `list_namespaces` / `create_namespace` / `drop_namespace` / `describe_namespace` 直接委托给 namespace client；
- `list_tables` 要处理分页：`table_names` 收集 namespace 分页结果，检查重复 `page_token`（「Namespace table listing response repeated a page_token」）并在空 token 时停止——**防止服务端分页 bug 导致死循环**；
- `create_table` 先 `declare_table`（向 namespace 声明表），处理 `TableAlreadyExists` 与 schema 冲突，再设置 `LayeredStorageOptionsProvider`（调用方选项 + namespace 提供的存储选项），用 `LanceNamespaceExternalManifestStore` 把 manifest 的外部存储交给 namespace 管理；
- `table_freshness(namespace_path, name)` 把 namespace path 与表名拼成 freshness 标识，供查询路由判断数据新鲜度；
- 测试 `test_namespace_branch_query_under_pushdown_stays_local` 表明：**分支句柄的查询必须留在本地执行，即使 namespace 支持 QueryTable 下推**——分支语义不是所有服务端都能处理。

`NamespaceClientPushdownOperation` 是显式的能力集合，调用方通过 `connect_namespace(...).pushdown_operation(...)` 配置——**下推是协商出来的，不是假设服务端支持**。

`Catalog::authz()` 默认返回 `NotSupported`（「Authorization administration is not supported by this catalog」）——**能力未实现时以明确错误回应，而不是空实现**。

## 关键取舍

**源码事实：** `rust/lancedb/src/catalog.rs`（388 行）的 `Catalog` trait 五方法，`authz()` 默认报「Authorization administration is not supported by this catalog」；`CatalogConnection { catalog, embedding_registry }` 默认 `MemoryRegistry::new()`，`create_database` 把 registry 克隆到新 `Connection`；`DropDatabaseRequest::cascade` 注释「Drop every table, view, function, secret and namespace in the database first」；`DatabaseNames` 实现 `Stream`。`rust/lancedb/src/database/namespace.rs`（2232 行）的 `LanceNamespaceDatabase { namespace, pushdown_operations, … }`，`from_namespace_client` 构造 `namespace://{impl}` URI；`table_names` 检查「Namespace table listing response repeated a page_token」；`test_namespace_branch_query_under_pushdown_stays_local` 强制分支查询留本地；`NamespaceClientPushdownOperation` 显式配置下推能力。

**架构推论：** 「catalog 管数据库、database 管表」是经典两层编目，把跨库管理与库内对象分离。

**架构推论：** 「registry 随连接传播」让注册函数的作用域与连接生命周期一致——**能力发现跟着作用域走**。

**架构推论：** 「下推能力显式协商」避免客户端假设服务端能力，新增下推不会破坏旧服务端。

**架构推论：** 「分页 token 循环检测与分支查询留本地」说明编目服务不完全可信/不完全兼容——**客户端要做防御性校验并保留本地回退**。

**而有一处主核明显更强：编目与统计要能系统表化查询。** PG 有 `pg_class` / `pg_namespace` / `pg_settings.source`，能回答「对象是什么、属于哪个命名空间、配置来自哪里」；主核 `engine/db/src/catalog/catalog_stats.c` 提供统计视图。LanceDB 的 `Catalog` trait 只有命令式方法，没有统一的编目查询视图。

对 agent 工程最直接的价值有五条。其一，**「两层编目」**：agent 的资源管理分全局与局部。其二，**「能力随连接传播」**：注册函数作用域要跟随连接。其三，**「下推显式协商」**：不要假设服务方能力。其四，**「分页防御与本地回退」**：外部服务不可全信。其五，**「编目可查询」**：agent 要能回答「有哪些资源、来自哪里」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/catalog.rs` | `Catalog` | 数据库编目 trait（增删改查连接） |
| `rust/lancedb/src/catalog.rs` | `CatalogConnection` | 编目连接 + embedding registry |
| `rust/lancedb/src/catalog.rs` | `CreateDatabaseRequest` / `DropDatabaseRequest` | exist_ok / ignore_missing / cascade |
| `rust/lancedb/src/database/namespace.rs` | `LanceNamespaceDatabase` | 委托 lance-namespace 的数据库实现 |
| `rust/lancedb/src/database/namespace.rs` | `NamespaceClientPushdownOperation` | 下推能力集合 |
| `rust/lancedb/src/database/namespace.rs` | `table_freshness` / `from_namespace_client` | 新鲜度标识与客户端构造 |

## 参考

- [LanceDB Catalog 文档](https://docs.lancedb.com/guides/catalogs)
- [LanceDB 源码：catalog.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/catalog.rs)
- [Lance Namespace 项目](https://github.com/lancedb/lance-namespace)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

LanceDB 的 catalog/namespace 与主核（多模态数据库内核 `engine/db/`）在「**对象编目与外部服务如何分层**」这个问题上同构。

**「Catalog → Database → Table 两层编目」在主核里有精确对应：catalog 与 schema 分层。** `engine/db/src/catalog/catalog.c` 管理数据库对象，`engine/db/src/catalog/catalog_write.c` 写对象定义——**PG 的 `pg_namespace` / `pg_class` 是同一分层的系统表表达**。

**「`NamespaceClientPushdownOperation` 显式协商」在主核里有对应：SPI 注册表与能力探测。** `engine/db/src/spi/registry.c` 注册可用能力，调用方按能力使用——**不假设对方支持**。

**「`table_freshness` 判断新鲜度」在主核里有对应：MVCC 可见性与 checkpoint。** `engine/db/src/txn/mvcc.c` 决定哪些版本可见，`engine/db/src/db_ckpt.c` 推进检查点——**新鲜度是并发读的基础设施**。

**「buffer pool 页 vs 外部 manifest 存储」**：主核 `engine/db/src/storage/page.c` 的页由本地 buffer pool 管理；LanceDB 的 `LanceNamespaceExternalManifestStore` 把 manifest 存储委托给 namespace 服务——**本地页与外部编目是不同层的持久化单元**。

**「编目可查询」是主核/ PG 更强的一处。** PG 的 `pg_class` / `pg_namespace` / `pg_settings.source` 与 `engine/db/src/catalog/catalog_stats.c` 让对象定义与来源可查；LanceDB 的 catalog 只有命令式 API，缺少统一查询视图。

对 agent 工程最直接的价值有五条。其一，**「两层编目」**：资源分全局与局部管理。其二，**「能力随连接传播」**：注册作用域跟随连接。其三，**「下推显式协商」**：不假设服务方能力。其四，**「分页防御与本地回退」**：外部服务不可全信。其五，**「编目可查询」**：agent 要能列出资源与来源。**
