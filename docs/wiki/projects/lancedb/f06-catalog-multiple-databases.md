---
project: lancedb
feature: catalog-multiple-databases
title: Catalog 连接与多数据库：一个入口管理多座库
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/catalog.rs
    symbols: [Catalog, CatalogConnection, CreateDatabaseRequest, DropDatabaseRequest, ListDatabasesRequest, ListDatabasesResponse, DatabaseNames, ConnectCatalogBuilder]
  - path: rust/lancedb/src/remote/catalog.rs
    symbols: [RemoteCatalog, ScopedHeaderProvider, try_new, database, create_database, drop_database, list_databases, connect_database]
  - path: rust/lancedb/src/connection.rs
    symbols: [Connection, ConnectBuilder, execute]
---

# Catalog 连接与多数据库：一个入口管理多座库

## 先讲个场景

一个数据平台上有几十个团队，每个团队有自己的数据库：`team_search`、`team_recs`、`team_fraud`。应用不想为每个库分别保存一份连接字符串和一套凭证——它只想先连到「编目服务」，列出有哪些库，按名字切进去，再在库里开表。于是代码写成：`let catalog = connect_catalog(endpoint).api_key(key).execute().await?;`，然后 `catalog.list_databases(None, None)` 拿到可迭代的名字流，`catalog.connect_database("team_search").await?` 拿到一个普通的 `Connection`，最后在这张连接上 `create_table` / `open_table`。

几个问题随之而来：这个「编目连接」和普通的库连接是什么关系？列出的库名是怎么分页的，中途出错怎么办？`create_database` 遇到同名库是报错还是打开已有的？`drop_database` 为什么要求库是空的，级联删除又做了什么？为什么切库不需要重新做一遍认证？这一页就讲这一层：`Catalog` / `CatalogConnection` 的两层结构、请求类型各自携带的字段、以及远端实现怎样把「数据库」翻译成服务端的命名空间。

旧版本的 v1 页面已经提过 `Catalog` 五方法和 `DropDatabaseRequest::cascade` 的存在，但只列了结论，没有展开「请求字段与失败模式的对应」以及「切库为什么不需要重连」。这一页按 v2 的要求把这些机制写透：从字段布局到分页流的推进，再到远端实现把库映射成根命名空间下 namespace 的全过程。读完之后应当能回答：一个字段漏写会在哪一层报错、一次 `connect_database` 到底向服务端发了什么请求、以及为什么 `x-lancedb-database` 这个请求头是理解多库隔离的关键。

<figure class="wiki-viz" data-viz="lancedb-catalog-multidb-relate" data-kind="graph-relate" data-title="CatalogConnection 只持有 catalog 引用与 embedding 注册表，数据库句柄按需派生"></figure>

## 一句话职责

`CatalogConnection` 是 `Arc<dyn Catalog>` 与 `EmbeddingRegistry` 的一层薄包装：它自己不保存任何数据库状态，所有数据库句柄都通过 `create_database` / `connect_database` / `list_databases` 从后端按需派生；远端后端 `RemoteCatalog` 把「库」实现成服务端根命名空间下的一个 namespace，用 `ScopedHeaderProvider` 给打开后的库连接注入数据库选择头，从而让一次编目连接的凭证与存储继承策略传给每座库，但切库本身不需要重新认证。

## 机制是什么

### 两层编目：Catalog 管库，Database 管表

`Catalog` trait 定义在 `rust/lancedb/src/catalog.rs`，只有五个核心方法：`uri()`、`authz()`、`create_database(request)`、`drop_database(request)`、`list_databases(request)`、`connect_database(name)`。它不碰表——表是 `Database` trait 的职责。这个分层把「跨库管理」和「库内对象管理」分开：编目连接负责发现、创建、删除、切换数据库，一旦拿到 `Arc<dyn Database>`，后续的表操作就走和本地连接完全相同的 `Connection` API。

`CatalogConnection` 只有两个字段：`catalog: Arc<dyn Catalog>` 与 `embedding_registry: Arc<dyn EmbeddingRegistry>`。它没有 `current_database` 之类的状态字段——这一点是理解「为什么切库不需要重连」的关键：编目连接持有的是**后端引用**，不是某个库的连接。每次 `connect_database(name)` 都从同一个 catalog 后端派生一个新的 `Arc<dyn Database>`，再把 registry 克隆进去包成 `Connection`。换库只是换个名字再派生一次，认证与客户端配置都由后端共享。

`authz()` 是 trait 的默认方法，返回 `NotSupported` 而不是空实现——编目后端若不支持授权管理，明确报错，而不是假装成功。这一细节和 lancedb 其他能力协商的写法一致。

### 三种请求类型，字段各管一件事

`CreateDatabaseRequest` 只有两个字段：`name`（逻辑库名，允许包含字面斜杠）与 `exist_ok`（存在时打开而不是报错）。默认 `exist_ok = false`，`From<T: Into<String>>` 让调用方可以直接传一个字符串。`DropDatabaseRequest` 有三个字段：`name`、`ignore_missing`（库不存在时算成功）、`cascade`（先删库里所有表、视图、函数、密钥与命名空间，再删库本身）。`ListDatabasesRequest` 有 `limit`（单页最大数量，约束 1..=2147483647）与 `page_token`（服务端返回的不透明续页令牌）。

这三个结构把「创建/删除/列举」的失败模式都显式化：重复建库走 `exist_ok` 决定是报错还是打开；删库走 `ignore_missing` 决定缺库是报错还是静默；分页走 `page_token` 续接。漏字段时，错误发生在请求构造或服务端校验层，而不是落到表操作里才暴露。

### 远端实现：库就是根命名空间下的一个 namespace

`RemoteCatalog` 是 `Catalog` 的远端实现，持有 `endpoint`、`root: RemoteDatabase`、`options: RemoteCatalogOptions`。`try_new` 校验 endpoint 必须是无凭据、无 query、无 fragment 的 HTTP(S) URL，校验 `id_delimiter` 非空，处理 OAuth 与 api_key / header_provider 的互斥，然后用 `RemoteDatabase::for_catalog` 构造一个不带数据库选择头的根连接。

create/drop/list/connect 四个操作都翻译成对根命名空间的请求：

- `create_database` 调 `root.create_namespace(...)`，`mode` 由 `exist_ok` 决定为 `ExistOk` 或 `Create`；HTTP 409 冲突被映射成 `DatabaseAlreadyExists`。成功后用 `database(name)` 派生库连接。
- `drop_database` 调 `root.drop_namespace(...)`，`mode` 由 `ignore_missing` 决定为 `Skip` 或 `Fail`，`behavior` 由 `cascade` 决定为 `Cascade` 或 `Restrict`。404 且 `ignore_missing` 时算成功，其余错误经 `map_missing` 映射成 `DatabaseNotFound`。
- `list_databases` 调 `root.list_namespaces(...)`，把 `limit` 转成 `i32` 并校验正值，把响应的 `namespaces` 变成库名、`page_token` 原样透传。
- `connect_database` 先 `root.describe_namespace(...)` 确认库存在（404 映射成 `DatabaseNotFound`），再派生库连接；它不会创建不存在的库。

`database(name)` 用 `RemoteDatabase::for_catalog(endpoint, Some(name), options)`。这里的 `Some(name)` 会装进 `ScopedHeaderProvider`，它的 `apply()` 先删掉旧的 `x-lancedb-database` 与 `x-lancedb-database-prefix` 头，再写入新的数据库名。所以每个派生出来的库连接都自带「我是哪个库」的请求头，而编目连接本身（root）不带这个头——库级操作时服务端靠头识别作用域。

### 分页列表：DatabaseNames 是一个惰性 Stream

`CatalogConnection::list_databases(page_token, page_limit)` 不立即发请求，而是返回一个 `DatabaseNames` 流。它内部缓存当前页的名字、`page_token`、`page_limit`、`done` 标志和一个 pending future。实现 `Stream::poll_next`：先吐缓存里的名字，缓存空了才发下一页 `list_databases` 请求；响应的 `page_token` 为空字符串会被过滤成 None 表示结束；出错则终止流并把错误作为一项返回，token 保留以便用新流续接。

源码注释特别提醒：`page_token` 在拉到新页时就前进了，若流里还有缓存的名字，直接保存 token 会跳过它们——要先排空缓存。`page_limit` 限制的是每次 REST 响应的大小，不是整个流的总数。还有一个校验：page limit 必须是 1..=2147483647，0 或负数会在 `list_databases` 里被转成 `InvalidInput`。

<figure class="wiki-viz" data-viz="lancedb-catalog-multidb-machine" data-kind="step-machine" data-title="从 create_database 到 connect_database 的状态推进：exist_ok 与 ignore_missing/cascade 的失败模式"></figure>

## 数据结构长什么样

看懂多库管理，关键是分清「谁是长期持有的、谁是按需派生的」。编目连接长期持有的只有后端引用与注册表，库连接和表句柄都是临时派生出来的对象。把它们画成持有关系图就能看出，为什么切换库不会牵动认证状态，也不会让注册表复制出多份。本节按这个层次从外到内列出各结构的字段与约束。

### CatalogConnection 与它的两层状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `catalog` | `Arc<dyn Catalog>` | 后端引用；所有库句柄从这里派生，连接本身不持有库状态 |
| `embedding_registry` | `Arc<dyn EmbeddingRegistry>` | 随每个派生库连接克隆下去，保证注册函数作用域一致 |

`CatalogConnection` 用 `new(catalog)` 构造时默认 `MemoryRegistry::new()`，`with_embedding_registry` 可替换。`create_database` 与 `connect_database` 都把 `self.embedding_registry.clone()` 传给新 `Connection`，所以从同一编目连接打开的所有库共享同一份注册函数——这是「能力发现跟着作用域走」的具体含义。反过来，库连接之间并不共享可变状态：它们各自持有自己的 `Arc<dyn Database>` 与作用域头，互不干扰。这也意味着一个库连接上的配置变更不会串到另一个库，除非变更来自共享的后端 options 本身。

### 四个请求/响应结构的字段对应

| 结构 | 字段 | 默认值/约束 | 决定的失败模式 |
|---|---|---|---|
| `CreateDatabaseRequest` | `name`, `exist_ok` | `exist_ok=false` | 同名库：报错 vs 打开已有 |
| `DropDatabaseRequest` | `name`, `ignore_missing`, `cascade` | 两者皆 `false` | 缺库报错 vs 静默；非空库拒绝 vs 级联删除 |
| `ListDatabasesRequest` | `limit`, `page_token` | `None`/`None`；limit 1..=2147483647 | 非法 limit 在构造/请求层被拒 |
| `ListDatabasesResponse` | `databases`, `page_token` | 空向量 / None | `page_token=None` 表示列表结束 |
| `ConnectCatalogBuilder` | `endpoint`, `options` | `RemoteCatalogOptions::default()` | endpoint 非法、凭据互斥、delimiter 空 |

四个操作的字段没有交叉：`create` 不看分页、`list` 不看 exist_ok、`drop` 的两个开关分别管「缺库」与「非空库」两种不同失败。把字段分开而不是塞进一个大配置，是为了让每种失败模式都能在对应的请求层被精确表达。

### DatabaseNames 的可检查分页状态

`DatabaseNames` 暴露 `num_page_results()`（无需新请求即可拿到的名字数）与 `page_token()`（下一次 REST 请求的令牌）。它实现了 `Stream<Item = Result<String>>`：名字来自 `Vec<String>` 的 `IntoIter`，每次把缓存吐完才拉下一页，错误终止流。这个结构让「断线续传」有了明确语义——保存 token 时要注意先排空缓存，否则会漏掉已缓存的名字。

对比普通的同步迭代器，`DatabaseNames` 的特别之处在于分页状态是可 inspect 的：调用方随时能看当前缓存了多少个名字、下一次请求会从哪个 token 开始。这在需要把「列库」进度持久化下来的场景里很有用，但也要求调用方理解「token 前进得比缓存吐出更快」这个细节——源码注释把它当作常见陷阱专门写了出来。

<figure class="wiki-viz" data-viz="lancedb-catalog-multidb-matrix" data-kind="matrix-grid" data-title="catalog 请求类型与携带字段的对应矩阵：创建、删除、列举、连接各自必填什么"></figure>

## 怎么实现的

### 第一步：编目连接的构造不连任何库

`ConnectCatalogBuilder::new(endpoint)` 只存 endpoint 与 `RemoteCatalogOptions::default()`。`api_key`、`client_config`、`storage_options`、`sql_host_override`、`read_consistency_interval`、`oauth_config` 都是往 options 里写字段。`execute()` 调 `RemoteCatalog::try_new(&self.endpoint, self.options)` 包成 `CatalogConnection::new(...)`。这一步只建立对编目服务的连接，不打开任何具体数据库。

`try_new` 的校验值得记：endpoint 必须是 HTTP(S) URL 且不带 credentials/query/fragment；`id_delimiter` 为空直接报 `Catalog identifier delimiter cannot be empty`；`oauth_config` 与 `api_key` / `header_provider` 同时出现报冲突，否则装一个 `OAuthHeaderProvider`；endpoint 末尾斜杠被 trim，`RemoteDatabase::for_catalog(&endpoint, None, &options)` 构造 root。

### 第二步：创建库 = 在根命名空间下建一个 namespace

`create_database(request)` 先 `validate_database_name(&request.name)`，然后调 root 的 `create_namespace`，`id = Some(vec![name])`，`mode` 按 exist_ok 选 `ExistOk`/`Create`。成功后 `self.database(name)` 派生库连接。映射规则是： HTTP 409 → `DatabaseAlreadyExists`，其余错误透传。

### 第三步：删除库的两种开关分别映射成两种请求字段

`drop_database` 同样先校验名字，然后把 `ignore_missing` 映射成 `mode`（`Skip`/`Fail`），把 `cascade` 映射成 `behavior`（`Cascade`/`Restrict`）。删除后若返回 404 且 `ignore_missing` 为真，则算成功；否则经 `map_missing` 把 404 转成 `DatabaseNotFound`。这里有个细微但重要的行为：`cascade` 删除库里的所有对象后，服务端在后台清理它们的存储，库名在清理完成前仍被占用——源码注释明确写了这一点。

### 第四步：列举库是惰性分页流

`list_databases` 把 `limit` 转成 `i32` 并校验正值（0 或负数报 `Database list limit must be between 1 and 2147483647`），然后调 root 的 `list_namespaces`，`id = Some(vec![])` 表示根，返回响应里 `namespaces` 改成 `databases`，空 token 过滤成 None。`CatalogConnection::list_databases` 把这个后端方法包进 `DatabaseNames` 流，调用方用 `futures::TryStreamExt` 逐项取名字。

### 第五步：连接库 = 确认存在 + 派生带作用域头的连接

`connect_database(name)` 先 `validate_database_name`，再 `describe_namespace(id=[name])` 确认存在（404 → `DatabaseNotFound`），最后 `database(name)` 派生。`database()` 构造的 `RemoteDatabase` 带 `ScopedHeaderProvider(name)`：每次请求前 `get_headers()` 调底层 provider 拿头，再 `apply()` 清掉旧的作用域头并写入 `x-lancedb-database`。这样同一份认证配置下，不同库连接发出的请求头不同，服务端据此识别库作用域。

### 第六步：切库不需要重连

回到 `CatalogConnection` 的结构：它只有一个 `Arc<dyn Catalog>`。`connect_database("a")` 与 `connect_database("b")` 用的是同一个后端、同一份 options、同一个 embedding registry，只是 `ScopedHeaderProvider` 里的数据库名不同。所以切换库的成本是一次 `describe_namespace` + 构造一个新的 `RemoteDatabase`，不需要重新走 api_key/OAuth 认证，也不需要重新建 HTTP 客户端——除非 options 里带了动态 header provider，那由 provider 自己决定。

## 一次操作里数据怎么变

从编目连接建立到库被删除，状态变化集中在「派生了几个库句柄」和「服务端命名空间发生了什么」两条线上。下面的表把每一步的客户端状态与服务端状态并排列出，读者可以据此判断哪些操作是纯本地对象构造、哪些会真正打到服务端。值得注意的是返回 `Connection` 的步骤都只是在客户端包一层对象，真正的服务端动作发生在这一步之前。

| 步 | 动作 | 编目连接状态 | 服务端状态 | 返回 |
|---|---|---|---|---|
| 0 | `connect_catalog(endpoint).api_key(k).execute()` | 持有 `RemoteCatalog`，root 无作用域头 | 尚未创建/打开任何库 | `CatalogConnection` |
| 1 | `list_databases(None, None)` | 返回惰性 `DatabaseNames` 流 | 尚未发请求 | 流对象 |
| 2 | 流迭代第一页 | pending future 发出 list_namespaces | 返回第一页名字与 token | 逐项吐出库名 |
| 3 | `create_database("team_search")` | 派生一个库连接 | 根命名空间下新增一个 namespace | `Connection`（带作用域头） |
| 4 | 再次 `create_database("team_search")`，`exist_ok=false` | 无变化 | HTTP 409 | `DatabaseAlreadyExists` |
| 5 | `connect_database("team_recs")` | 派生另一个库连接 | describe_namespace 确认存在 | `Connection`（另一个作用域头） |
| 6 | `drop_database(DropDatabaseRequest::new("x").cascade(true))` | 无变化 | 级联删除所有对象，后台清理存储 | `Ok(())` |

第 1 步到第 2 步之间可以看出列表的惰性：`list_databases` 返回时不发请求，第一次 `poll_next` 才把 pending future 填进去。第 3 步与第 4 步说明 `exist_ok` 的作用点——同名库默认报 409，只有显式打开 `exist_ok` 才走 `ExistOk` 模式。第 5 步的库连接和第 3 步的库连接来自同一编目连接，只有作用域头里的名字不同，这解释了「切库不用重连」。

第 6 步的级联删除有一个容易被忽略的后效应：`cascade` 只是让服务端先删掉库内所有对象，存储清理在后台进行，库名在清理完成前仍被占用。所以「删完马上用同名重建」在这套实现里不保证成功——这不是 lancedb 客户端的 bug，而是服务端清理时序的语义。

把六步串起来看，编目连接自身的状态始终没变：它还是那个持有 `RemoteCatalog` 与 registry 的对象。变化全在「派生出的库连接」和「服务端的命名空间」上。这正是两层编目的价值：管理动作集中在编目连接，资源状态留在派生出的库连接里，两者通过后端引用关联，而不是靠一份共享的可变状态。

## 关键取舍

### 取舍一：编目连接不持有库状态

`CatalogConnection` 只包后端引用和 registry，不保存「当前库」。好处是切库不需要重连、不会有多份连接状态要同步；代价是每次 `connect_database` 都要重新派生一个 `Arc<dyn Database>` 并做一次存在性确认。

### 取舍二：把库实现成根命名空间下的 namespace

远端实现不引入新的「数据库」协议，而是复用 namespace API：`create` 映射成 `create_namespace`，`drop` 映射成 `drop_namespace`，`list` 映射成 `list_namespaces`。好处是服务端只需实现一套命名空间接口；代价是数据库名必须符合 namespace 的命名校验，且 `cascade` 的后台清理语义要由服务端保证。

### 取舍三：用请求头注入作用域，而不是在 URL 里拼库名

`ScopedHeaderProvider` 在每次请求前写 `x-lancedb-database`，而不是让每个数据库句柄持有一个不同的 endpoint。好处是 endpoint 保持一个，TLS/超时/认证配置完全共享；代价是作用域藏在请求头里，排查时要知道「库连接和服务端之间靠头识别库」。

### 取舍四：分页用不透明 token + 惰性流

`DatabaseNames` 把分页细节封进 `Stream`，调用方只管迭代；续接靠服务端返回的 token，客户端不猜测下一页偏移。好处是服务端可以任意改变分页策略；代价是保存 token 时要先排空缓存，否则会漏名字——源码注释专门提醒了这一点。

### 取舍五：失败模式用独立字段表达

`exist_ok` / `ignore_missing` / `cascade` 分别管「重复建库」「缺库」「非空库」三种失败，互不合并。好处是每种失败都能精确表达；代价是调用方要理解三个开关的组合，尤其是 `ignore_missing` 与 404 映射的关系。

## 边界与常见误解

**误解一：以为编目连接就是某个库的连接。** 它只持有 `Arc<dyn Catalog>`，没有当前库状态；所有库句柄按需派生，切库不需要重连。

**误解二：以为 `create_database` 同名一定报错。** 默认 `exist_ok=false` 才报错（HTTP 409 → `DatabaseAlreadyExists`）；打开 `exist_ok=true` 会走 `ExistOk` 模式打开已有库。

**误解三：以为 `drop_database` 删库就是删一条元数据。** 库必须为空，除非 `cascade=true`；级联会先删所有表、视图、函数、密钥、命名空间，且存储清理在后台进行，库名在清理完成前仍被占用。

**误解四：以为 `connect_database` 会顺手建库。** 它先 `describe_namespace` 确认存在，404 会转成 `DatabaseNotFound`；它不创建库。

**误解五：以为 `list_databases` 返回时就发了请求。** 它返回惰性 `DatabaseNames` 流，第一次 `poll_next` 才发 `list_namespaces`；保存 `page_token` 前要先排空缓存，否则跳过未吐出的名字。

**误解六：以为 `limit` 可以传 0 或负数表示不限。** 0/负数会被转成 `InvalidInput`，约束是 1..=2147483647。

**误解七：以为不同库的请求走不同 endpoint。** endpoint 是一个，`ScopedHeaderProvider` 在请求头里注入 `x-lancedb-database`；同一份认证与 TLS 配置被所有库连接共享。

**误解八：以为 `authz()` 一定有实现。** `Catalog::authz()` 默认返回 `NotSupported`；不支持授权管理的后端要明确报错，而不是静默返回空权限。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/catalog.rs` | `Catalog` | 五方法 trait：管库不管表 |
| `rust/lancedb/src/catalog.rs` | `CatalogConnection` | 持有 catalog 引用与 registry，按需派生库连接 |
| `rust/lancedb/src/catalog.rs` | `CreateDatabaseRequest` | `name` + `exist_ok`，默认报错 |
| `rust/lancedb/src/catalog.rs` | `DropDatabaseRequest` | `ignore_missing` 与 `cascade` 两种失败模式 |
| `rust/lancedb/src/catalog.rs` | `ListDatabasesRequest` / `ListDatabasesResponse` | 分页请求与响应结构 |
| `rust/lancedb/src/catalog.rs` | `DatabaseNames` | 惰性分页 Stream，暴露 token 与缓存状态 |
| `rust/lancedb/src/catalog.rs` | `ConnectCatalogBuilder` | 远端编目连接的 builder 与选项 |
| `rust/lancedb/src/remote/catalog.rs` | `RemoteCatalog` | 远端 Catalog 实现：库映射到根命名空间 |
| `rust/lancedb/src/remote/catalog.rs` | `ScopedHeaderProvider` | 在请求头注入数据库作用域 |
| `rust/lancedb/src/remote/catalog.rs` | `try_new` | 校验 endpoint/delimiter/凭据互斥，构造 root |
| `rust/lancedb/src/remote/catalog.rs` | `create_database` | exist_ok → mode，409 → DatabaseAlreadyExists |
| `rust/lancedb/src/remote/catalog.rs` | `drop_database` | ignore_missing/cascade → mode/behavior，404 处理 |
| `rust/lancedb/src/remote/catalog.rs` | `connect_database` | describe 确认存在后派生库连接 |
| `rust/lancedb/src/connection.rs` | `Connection` | 派生库连接后返回给调用方的普通连接 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/catalog.rs`、`remote/catalog.rs`、`connection.rs`，本页所有符号的出处。
- [LanceDB Catalog 文档](https://docs.lancedb.com/)：编目连接、多数据库管理与权限说明的用户侧入口。
- [Rust futures Stream 文档](https://docs.rs/futures/latest/futures/stream/trait.Stream.html)：`DatabaseNames` 实现的惰性流 trait 定义。
- [HTTP 状态码 409/404 语义](https://developer.mozilla.org/zh-CN/docs/Web/HTTP/Status)：`DatabaseAlreadyExists` 与 `DatabaseNotFound` 的映射依据。

## 与主核 / AI 的关系

主核的多租户/多库管理常把「当前库」做成连接状态，lancedb 这里选择了另一条路，给 agent 系统设计三条启示：

1. **入口连接不持有资源状态，切资源才不需要重连。** `CatalogConnection` 只包后端引用，库句柄按需派生。给 agent 设计多租户工具时，把「选租户」做成每次调用的派生参数，而不是连接的可变状态，能避免状态漂移。
2. **失败模式要拆成独立开关，不要合并成一个 mode。** `exist_ok`、`ignore_missing`、`cascade` 各管一种失败，调用方能精确表达意图；让 agent 生成删除类操作时，应显式区分「缺库算成功」与「非空库级联」两种语义。
3. **作用域藏在请求头里时，文档要写明。** 同一 endpoint 靠 `x-lancedb-database` 区分库，排查问题必须先知道这件事；给 agent 写调用说明时，凡是不在 URL/参数里出现的状态，都要在可观测性说明里点出来。
