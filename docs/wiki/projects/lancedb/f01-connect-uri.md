---
project: lancedb
feature: connect-uri
title: 一行 URI 接三种库：connect 与方言分发
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/connection.rs
    symbols: [connect, ConnectBuilder, ConnectRequest, connect_namespace, Connection]
  - path: rust/lancedb/src/lib.rs
    symbols: [connect, ConnectBuilder]
  - path: rust/lancedb/src/database.rs
    symbols: [Database, CreateTableMode, CreateTableRequest, DatabaseOptions]
  - path: rust/lancedb/src/database/listing.rs
    symbols: [ListingDatabase, ListingDatabaseOptions, connect_with_options, connect_manifest_enabled_namespace_database]
  - path: rust/lancedb/src/database/namespace.rs
    symbols: [LanceNamespaceDatabase]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, RemoteDatabaseOptions, try_new, parse_from_map]
---

# 一行 URI 接三种库：connect 与方言分发

## 先讲个场景

同一个团队里三个人先后接入 lancedb，写出来的第一行代码长得几乎一样：`connect(uri)`。第一个人传的是本机目录 `./demo_db`，跑起来就在磁盘上建出一个文件夹，表是一个个以 `.lance` 结尾的子目录。第二个人传的是 `s3://my-bucket/prod_db`，什么本机目录都没建，凭据从环境变量或 `storage_options` 来，表落在对象存储桶里。第三个人传的是 `db://search-prod`，再加一个 `api_key`，连的是企业版服务——没有本地目录，也没有直接的桶路径，表由远端服务管理。

三个人用的是同一个函数、同一个 Rust crate，拿回来的都是同一个 `Connection`。疑点随之而来：一个字符串怎么就决定了后端？`api_key` 写在本机目录连接上会报错，还是悄悄没用？`storage_options` 传给 `db://` 又去了哪里？如果 URI 写错前缀，比如把 `s3:/bucket` 少写一个斜杠，是明确报错还是被当成某个本地路径？最后还有一个更隐蔽的问题：`connect()` 这一步究竟有没有真的连上服务器，还是只是把参数装进了一个 builder？

这一页只讲这一层：URI 怎么被判定、builder 收了哪些选项、分叉之后落到哪个 `Database` 实现，以及哪些选项写错位置会被静默忽略。它不讲 Lance 内核里的量化、IVF 聚类或 HNSW 建图——那些 crate 是 git 依赖，不在仓内，也不在这一层的职责范围里。

<figure class="wiki-viz" data-viz="lancedb-connect-uri-flow" data-kind="flow-chart" data-title="connect(uri) 到三种 Database 实现的判定分叉：db 前缀特判、manifest 开关、本地与对象存储的回落"></figure>
## 一句话职责

`connect(uri)` 只是 `ConnectBuilder::new(uri)` 的语法糖，返回一个持有 `ConnectRequest` 的 builder；真正建立连接发生在 `.execute().await`，它先看 URI 是否以 `db` 开头，是则走 `execute_remote` 构造 `RemoteDatabase`，否则按 `manifest_enabled` 决定走目录命名空间数据库还是 `ListingDatabase::connect_with_options`。本地路径、对象存储 URI（`s3://`、`gs://`、`az://` 等）统一由后者处理，靠 `ObjectStore::from_uri_and_params` 选择具体存储实现；`api_key`、`region`、`host_override` 只对 `db://` 生效，`storage_options` 只对原生/企业存储层生效。

## 机制是什么

### 分叉只有一个 if，藏在 execute 里

`ConnectBuilder::execute` 的分派非常短：如果 `self.request.uri.starts_with("db")`，调用 `self.execute_remote()`；否则如果 `self.request.manifest_enabled` 为真，调用 `ListingDatabase::connect_manifest_enabled_namespace_database`；剩下的所有情况调用 `ListingDatabase::connect_with_options`。这就是整层的路由表——没有按 `s3`、`gs`、`az` 各写一个分支，也没有一个 scheme 到实现的查找表。

这带来两个必须记住的后果。第一，判定条件是 `starts_with("db")`，不是「scheme 等于 `db`」。也就是说任何以这两个字母开头的字符串都会进入远端分支，然后由 `parse_db_url` 用 `url::Url::parse` 去校验是不是合法的 `db://` 地址。第二，`db://` 和本地/对象存储不是「同一接口的两种实现」这么简单：远端分支要额外检查 `session`、`manifest_enabled`、`namespace_client_properties` 是否未被设置，只要有一个被设置就直接返回 `Error::NotSupported`，话术是某个选项「is not supported for LanceDB Enterprise connections」。

### 三种地址形态，两条原生路径

`ConnectRequest` 的文档列出的接受格式是：本地文件系统路径 `/path/to/database`、`s3://bucket/path/to/database` 或 `gs://bucket/path/to/database`、`db://dbname`，以及带 host override 的 `db://`（指向存储在存储根里的企业版表）。注意 `az://` 没有出现在这份文档清单里，但它走的是和 `s3://` 完全相同的一条代码路径：URI 被交给 `ObjectStore::from_uri_and_params`，由注册表中对应 scheme 的工厂解析。

原生路径内部还有一次细分。`ListingDatabase::connect_with_options` 先调用 `url::Url::parse(uri)`：解析成功且 scheme 只有一个字符、并且运行在 Windows 上时，按本地路径处理；解析成功但没有这些特征时，从 URL 里挑出 `engine` 与 `mirrored_store` 两个查询参数，把其余 query 原样保留并传给底层 Lance；解析失败时回落到 `open_path`。所以「相对路径算本地」不是靠一个 `if path.is_relative()`，而是靠 URL 解析失败这个事实——`./demo_db`、`demo_db`、`C:\data\db` 都不构成合法 URL，自然落到本地分支。

`file://` 又多绕一层：它作为 URL 解析成功，于是进入 URL 分支，但 `ObjectStore` 发现它是本地存储后，会调用 `try_create_dir`。这个函数显式剥掉 `file://` 或 `file:/` 前缀，把剩下的部分当文件系统路径去 `create_dir_all`。所以 `file:///tmp/db` 与 `/tmp/db` 最终落到同一个目录，只是前者多走一次 scheme 解析。

### 选项写错位置真的会被忽略，但机制各不一样

简报提醒不要猜「静默忽略」，回源码看，结论是分三种情况：

**文档明写忽略**。`api_key`、`region`、`host_override` 的 doc comment 都写着 "This option is only used for `db://` URIs and will be ignored for other URIs"。它们的实现只是往 `request.options` 这个 `HashMap<String, String>` 里插一个键。原生路径上的 `ListingDatabaseOptions::parse_from_map` 会先挑出三个 `new_table_*` 键，然后「其它一律当作 storage options」收下——所以这些 `remote_database_*` 键会被当成存储选项传给 `ObjectStore`，大多数存储实现不认识它们，行为上等于无效，但不会报错。

**远端路径明确拒绝**。反过来，在 `db://` 上设置 `session`、`manifest_enabled` 或非空的 `namespace_client_properties`，`execute_remote` 会遍历一个三元组列表，只要任一项已提供就返回 `Error::NotSupported`。这不是静默忽略，是硬失败。

**服务端可见性过滤**。远端路径上的 `storage_options` 会被 `RemoteDatabaseOptions::parse_from_map` 收集，但过滤规则是丢弃所有以 `remote_database_` 开头的键。而 `api_key` 等正是以这个前缀存储的，所以两者不会串味。`storage_options` 的 doc comment 同时提醒：只有企业版用得到，且只支持其中一个子集——这句话说明「传了但不生效」在这条路径上是被允许的，具体支持哪些由服务端决定。

### 连接对象只是一层薄包装

`ConnectBuilder::execute` 的三个成功分支最后都构造同一个 `Connection { internal, embedding_registry }`。`internal` 是 `Arc<dyn Database>`，三个分支分别放进去 `RemoteDatabase`、`LanceNamespaceDatabase` 或 `ListingDatabase`。`embedding_registry` 若未显式设置，则用 `MemoryRegistry::new()` 兜底，而且源码注释特意说 embedding registry 不跨连接持久化——换一个连接，注册的 embedding 函数就没了。

这个结构解释了「换后端不改调用代码」：`Connection` 上的 `create_table`、`open_table`、`table_names` 都是转发到 `self.internal`，上层看不到底层是目录列举还是 REST 客户端。只有少数能力查询会泄漏差异，例如 `namespace_client_config()` 在 `ListingDatabase` 上给出 `"dir"` 加一组属性，在 `RemoteDatabase` 上给出远端命名空间客户端的配置。

### 建表模式是连接之后的另一件事

`connect` 这一层不决定表怎么建，但它把 `new_table_config` 带到了 `ListingDatabase`。真正建表时，调用方通过 `CreateTableBuilder::mode` 设置 `CreateTableMode`，其内部是 `CreateTableRequest.mode`。枚举有三个变体且 `Create` 带 `#[default]`：`Create` 遇到同名表报错、`ExistOk(callback)` 打开已有表并忽略传入数据、`Overwrite` 覆盖。所以「同名表是报错还是覆盖」不是 URI 的属性，而是建表请求的属性，默认值是报错。

<figure class="wiki-viz" data-viz="lancedb-connect-uri-matrix" data-kind="matrix-grid" data-title="地址形态与可用连接选项的对应矩阵：哪些选项被消费、哪些被忽略、哪些直接拒绝"></figure>

## 数据结构长什么样

### ConnectRequest 与 ConnectBuilder

`ConnectBuilder` 只有三个字段：`request: ConnectRequest`、`embedding_registry`，以及仅在 `remote` feature 下存在的 `oauth_config`。`ConnectRequest` 才是数据的容器，字段如下。

| 字段 | 类型 | 初值 | 作用 |
|---|---|---|---|
| `uri` | `String` | 传入的 URI | 唯一的分派依据 |
| `client_config` | `ClientConfig` | `Default` | 远端 HTTP 客户端的超时、重试、header provider |
| `options` | `HashMap<String, String>` | 空 | 所有 builder 选项最终都落进这张扁平表 |
| `namespace_client_properties` | `HashMap` | 空 | 传给等价 namespace 客户端的属性，与 storage options 分开 |
| `manifest_enabled` | `bool` | `false` | 切换目录命名空间后端；远端连接不允许打开 |
| `read_consistency_interval` | `Option<Duration>` | `None` | 读一致性检查间隔；`None` 表示不检查，写始终一致 |
| `session` | `Option<Arc<Session>>` | `None` | 自定义对象存储注册表与缓存会话；远端连接不支持 |

关键在 `options` 是一张扁平的 `HashMap`，没有类型、没有归属标记。`api_key` 写入的键是 `remote_database_api_key`，`region` 写入 `remote_database_region`，`storage_option("foo", "bar")` 写入 `foo`。谁来解释这些键，取决于后面走哪条分叉——这正是「写错位置被忽略」的结构性原因。

### ConnectBuilder 的方法清单

按源码逐字核对，`ConnectBuilder` 提供的方法如下（带 `#[cfg(feature = "remote")]` 的只有在启用远端 feature 时存在）：

| 方法 | 落到哪个字段 | 说明 |
|---|---|---|
| `new(uri)` | 构造整个 request | 所有字段取上表初值 |
| `api_key(&str)` | `options` 的 `remote_database_api_key` | 仅 `db://`；省略时读 `LANCEDB_API_KEY` |
| `region(&str)` | `options` 的 `remote_database_region` | 仅 `db://`；企业版不需要，Cloud 需要 |
| `host_override(&str)` | `options` 的 `remote_database_host_override` | 仅 `db://`；连本地部署企业版 |
| `sql_host_override(&str)` | `options` 的 `remote_database_sql_host_override` | 仅 `db://`；SQL 客户端首次执行时懒初始化 |
| `database_options(&dyn DatabaseOptions)` | 序列化进 `options` | 由具体数据库选项类型决定写入哪些键 |
| `client_config(ClientConfig)` | `client_config` | 仅 `db://` 的 HTTP 行为 |
| `oauth_config(OAuthConfig)` | `oauth_config` | 仅企业版；不能与 `api_key` 或另一个 header provider 同设 |
| `embedding_registry(Arc<dyn EmbeddingRegistry>)` | `embedding_registry` | 不跨连接持久化 |
| `aws_creds(AwsCredential)` | `options` 三个 AWS 键 | 已标记 deprecated，改用 storage options |
| `storage_option(k, v)` / `storage_options(pairs)` | `options` | 存储层选项，文档指向 lancedb 的 storage 页面 |
| `namespace_client_property` / `namespace_client_properties` | `namespace_client_properties` | namespace 专属设置，如 `table_version_tracking_enabled` |
| `manifest_enabled(bool)` | `manifest_enabled` | 本地原生连接切到目录命名空间后端 |
| `read_consistency_interval(Duration)` | `read_consistency_interval` | 只影响读，写始终一致 |
| `session(Arc<Session>)` | `session` | 自定义对象存储与缓存会话 |
| `execute().await` | 返回 `Result<Connection>` | 真正建立连接的地方 |

简报里提到的 `db_connect_options` 与 `expose_storage_options` 两个名字，在 `rust/lancedb/src` 里都搜不到。这一版源码里对应的能力分别叫 `database_options` 和 `namespace_client_properties` / `manifest_enabled`，不要按旧名字去找。

### 三条分叉各自产出的内部实现

`Connection.internal` 是 `Arc<dyn Database>`，`Database` trait 定义在 `database.rs`，包含 `uri`、`read_consistency`、`list_namespaces`、`create_namespace`、`table_names`、`list_tables`、`create_table`、`clone_table`、`open_table`、`namespace_client_config` 等方法。三个实现者的定位完全不同：

- **`RemoteDatabase`**：struct 字段里有 `RestfulLanceDbClient`、`table_cache`、`db_name`、`uri`、`namespace_headers`、`tls_config`、`sql_client`、`is_catalog_root`。它不是「把表当目录列举」，而是把操作翻译成 REST 调用；`create_table` 一条路径里甚至会显式拒绝本地 storage options。
- **`LanceNamespaceDatabase`**：在 `database/namespace.rs`，由 `connect_namespace` 或 `manifest_enabled` 路径构造，包一个 `LanceNamespace` 客户端。它让表元数据以目录 manifest 为真相源。
- **`ListingDatabase`**：把表当对象存储目录下的 `*.lance` 条目。字段里有 `object_store`、`base_path`、`query_string`、`storage_options`、`namespace_database`、`new_table_config`。它内部还持有一个 `namespace_database`，所以「列目录」与「命名空间」两条路径在同一进程里并存。

### 两套选项解析器的镜像结构

`ListingDatabaseOptions::parse_from_map` 与 `RemoteDatabaseOptions::parse_from_map` 是一对镜像：前者挑出三个 `OPT_NEW_TABLE_*` 键归 `new_table_config`，其余全部当 storage options；后者挑出 `remote_database_` 前缀的键归认证与 host 配置，其余全部当 storage options，并用 `filter(|key, _| !key.starts_with(OPT_REMOTE_PREFIX))` 保证不串味。

两者的 `serialize_into_map` 也是对称的：把各自的结构化字段写回同一张扁平表。所以 `database_options(&options)` 能安全地传两种实现之一——它只是序列化，不做校验，校验推迟到 `parse_from_map` 或 `execute_remote`。

<figure class="wiki-viz" data-viz="lancedb-connect-uri-layers" data-kind="arch-layers" data-title="ConnectBuilder 装配层、Database 抽象层与三种落地实现的分层：上层只认 Connection"></figure>

## 怎么实现的

### 第一步：`connect()` 不做连接，只造 builder

`pub fn connect(uri: &str) -> ConnectBuilder { ConnectBuilder::new(uri) }` 函数体只有这一行。`new` 把 URI 存进 `ConnectRequest.uri`，其余字段取默认值：`read_consistency_interval = None`、`options` 与 `namespace_client_properties` 为空、`manifest_enabled = false`、`session = None`、`embedding_registry = None`。启用 remote feature 时还把 `client_config` 设为 `Default::default()`、`oauth_config` 设为 `None`。

这意味着「连本地目录」在 `connect()` 返回时还没有发生任何文件系统操作；目录是在 `execute()` 里由 `ListingDatabase::connect_with_options` → `ObjectStore::from_uri_and_params` → `try_create_dir` 链路上创建的。同理，`db://` 的 API key 检查也发生在 `execute()` 里，不在 `connect()`。

### 第二步：builder 的每个选项只是往扁平 map 里插键

`api_key` 的实现是 `self.request.options.insert(OPT_REMOTE_API_KEY.to_string(), api_key.to_string())`，`region` 与 `host_override` 完全同形。`storage_option` 更直接：`self.request.options.insert(key.into(), value.into())`。`client_config` 是唯一写入独立字段的选项，`oauth_config` 也是。

这个设计让 builder 的方法彼此不感知——它不知道 `api_key` 只能配 `db://`，也不知道 `region` 在企业版上其实用不到。限制写在 doc comment 里，执行靠后面两条路径各自的解析器。

### 第三步：`execute()` 的三路判定

```rust
if self.request.uri.starts_with("db") {
    self.execute_remote()
} else if self.request.manifest_enabled {
    let internal = ListingDatabase::connect_manifest_enabled_namespace_database(&self.request).await?;
    ...
} else {
    let internal = ListingDatabase::connect_with_options(&self.request).await?;
    ...
}
```

注意判定顺序：URI 前缀优先于 `manifest_enabled`。一个以 `db` 开头且同时打开 `manifest_enabled` 的请求不会走进 manifest 分支，而是在 `execute_remote` 里被 `NotSupported` 拒绝——远端路径会显式检查 `manifest_enabled` 为真并报错。

### 第四步：远端分支先拒绝不支持的选项，再解析认证

`execute_remote` 的前半段是三元组循环，检查 `session`、`manifest_enabled`、`namespace_client_properties` 是否被提供。通过后，它克隆 `options`、调用 `apply_env_defaults` 把 `AZURE_STORAGE_ACCOUNT_NAME` 映射成 `azure_storage_account_name`（仅当选项里还没有这个键），再调 `RemoteDatabaseOptions::parse_from_map` 拆出认证与存储选项。

API key 的优先级是这段里最值得记的逻辑：如果设了 `oauth_config` 而没设 `api_key`，用空字符串；两者都设则报 `api_key and oauth_config cannot both be set`；没设 oauth 但设了 key，直接用；两者都没设，读环境变量 `LANCEDB_API_KEY`，读不到就报 `An api_key or oauth_config is required`。还有一个边界：`oauth_config` 与 `client_config.header_provider` 同设也会报冲突。源码测试覆盖了「环境变量缺失报错」与「显式 key 优先于环境变量」两种情形，还覆盖了空环境变量会发送无 header 的情况。

`region` 的处理更简单但同样硬：`RemoteDatabaseOptions::parse_from_map` 拿到 `Option<String>`，`execute_remote` 用 `ok_or_else` 把缺失变成 `A region is required when connecting to LanceDB Cloud`。所以企业版即使不需要 region，这一版 Rust 代码仍然要求它出现——这是读代码时容易与文档预期打架的一处。

### 第五步：`parse_db_url` 拆 `db://` 的地址

`RemoteDatabase::try_new` 调 `super::client::parse_db_url(uri)`，用 `url::Url::parse` 后断言 scheme 是 `db`。host 部分经 URL 解码与 `validate_database_name` 校验后成为 `db_name`；path 去掉前导斜杠成为可选的 `db_prefix`。规范形态是 `db://db_name`、`db://db_name/prefix`，以及 `db://` 配 host override 连接存储根。

`db://` 这个空 host 形态有一个硬约束：`try_new` 检查 `db_name.is_empty() && host_overrides.rest.is_none()` 时直接报 `A host override is required when connecting to the storage root with 'db://'`。换句话说，`db://` 单独出现不是合法连接，必须配 `host_override`。

### 第六步：原生分支把 URI 拆成 base 与 query

`ListingDatabase::connect_with_options` 对 URL 解析成功的 URI 做几件事：遍历 query pairs，挑出 `engine` 与 `mirrored_store`，其余放进 `filtered_queries`；把 URL 的 query 清掉再填回过滤后的部分；取出非空 query 字符串备用；再 `set_query(None)` 得到干净的 base URI。然后 `storage_base_uri` 把 scheme 里 `+` 后面的部分去掉——这是为了把 `s3+ddb://` 这种带 commit engine 的 URI 还原成纯存储 URI 给 `ObjectStore`。

`engine` 查询参数走的是一条不完全公开的路径：源码注释写着 "specifying engine is NOT a publicly supported feature in lancedb yet, THE API WILL CHANGE"，第一次使用会打一条 warning。它把原 scheme 改成 `old_scheme+engine` 再传给 Lance。相对地，在 `manifest_enabled` 路径上，任何带 `+` 的 scheme、或 query 里出现 `engine`、`mirrored_store`，都会直接返回 `NotSupported`。

`mirrored_store` 会构造一个 `MirroringObjectStoreWrapper`，把写同时镜像到本地目录；Windows 上直接返回 `NotSupported`。这两个参数都不属于普通用户要记的 API，但它们解释了为什么 URI 里会出现 `+` 和 query——那是 lancedb 自己的参数，不是存储层参数。

### 第七步：存储选项怎么传到建表

`ListingDatabase` 把连接级 `storage_options` 存进 struct。建表时 `prepare_write_params` 在写参数非空时才设置 accessor：若连接级选项非空，用 `inherit_storage_options` 把连接级选项填进表级选项的空洞（表级已有同名键则保留表级）；若设置了 `storage_options_provider`，用 `with_initial_and_provider` 组合动态凭据，否则用 `with_static_options`。这段注释特别区分了 `storage_options=None` 与 `Some({})`：前者用连接的 session store registry，后者会新建连接，影响对象存储连接复用。

这套继承机制说明「storage options 对对象存储生效」的准确含义：它不只是连接时可选项，还会被继承到该连接创建的每张表。

### 第八步：`CreateTableMode` 的默认值与覆盖规则

`CreateTableMode` 用 `#[derive(Default)]` 并把 `#[default]` 标在 `Create` 上。`CreateTableRequest::new` 直接写 `mode: CreateTableMode::default()`，所以不显式设置时，同名表会走 `handle_table_exists` 的 `Create` 分支，返回 `Error::TableAlreadyExists`。`ExistOk(callback)` 分支构造 `OpenTableRequest` 去打开已有表，传入的数据被忽略，callback 允许调用方改打开参数。`Overwrite` 在 `prepare_write_params` 里把 `WriteParams.mode` 设成 `WriteMode::Overwrite`，并在 `handle_table_exists` 里被标为 `unreachable!()`——因为覆盖路径不会走「表已存在」的处理。

`Connection::create_table` 与 `create_empty_table` 都返回 `CreateTableBuilder`，后者只是用空 RecordBatch 调前者。模式由 builder 的 `.mode(...)` 设置，而不是由 URI 或连接选项决定。

## 一次操作里数据怎么变

拿三种 URI 各走一次 `connect(uri).execute()`，只看 `request` 与最终 `internal` 的变化。

| 步 | 动作 | `request.uri` | `request.options` | `internal` 类型 | 副作用 |
|---|---|---|---|---|---|
| 0 | `connect("./demo")` | `./demo` | 空 | 尚未创建 | 无 |
| 1 | `.storage_option("region","us")` 后 | `./demo` | `{region: us}` | 尚未创建 | 只是插键 |
| 2 | `execute()` | `./demo` | 同上 | `ListingDatabase` | `try_create_dir` 建目录 |
| 3 | `connect("s3://b/db")` 后 `execute()` | `s3://b/db` | 空 | `ListingDatabase` | query 清理，ObjectStore 解析 scheme |
| 4 | `connect("db://x").region("r").api_key("k")` | `db://x` | 两个 `remote_database_*` 键 | 尚未创建 | 无 |
| 5 | `execute()` | `db://x` | 先补环境变量默认值再解析 | `RemoteDatabase` | 构造 REST 客户端，做认证检查 |
| 6 | `connect("db://").execute()` | `db://` | 空 | 无 | `InvalidInput`：缺 host override |

第 1 步到第 2 步之间有个容易误判的点：`region` 这个键在 `ListingDatabaseOptions::parse_from_map` 里不会被识别成远端 region，而是被收进 `storage_options`，最后交给 `ObjectStore`。大多数本地存储实现不认识它，于是看起来「什么也没发生」——这就是文档所说「ignored for other URIs」的真实路径：不是代码主动丢弃，而是被错误归类后无人消费。

第 3 步的 `s3://` 与第 2 步的 `./demo` 拿到的是同一个 struct 类型，区别只在 `object_store` 字段里装的是 S3 客户端还是本地文件系统客户端。上层 `Connection` 完全看不出差异。

第 5 步的认证检查顺序也值得记：先查不支持的选项、再补环境变量、再解析 remote options、再查 region、最后查 api key 与 oauth 冲突。如果同时缺 region 和 api key，先报的是 region——因为 `ok_or_else` 在前。排障时看到的第一个错误不一定是最根本的配置问题。

还有一个容易被略过的细节：第 1 步插进 `options` 的键在第 2 步并没有被「消费掉」，它一直留在 `ListingDatabase.storage_options` 里。随后这张连接创建的每一张表都会继承它。所以一行写错的 builder 调用，影响范围不是当前这一次连接动作，而是这张连接后续的全部表操作——只是大多数本地存储实现不认识这个键，才让影响看起来等于零。

### 目录命名空间模式的变化

同一个本地 URI，在 `.manifest_enabled(true)` 下走的是另一条路：`prepare_namespace_root` 先解析 URI、清掉 query、校验没有 `+` scheme 与 `engine`/`mirrored_store` 参数，再用 `ObjectStore` 判断是不是本地存储，是则建目录；随后 `LanceNamespaceDatabase::connect_with_new_table_config` 用 `"dir"` 实现名连上目录命名空间，并把目录列表回退与迁移开关都打开。

这条路径返回的 still 是 `Connection`，但 `internal` 是 `LanceNamespaceDatabase`。功能上仍能看到旧目录里已有的表——测试验证了 manifest 连接能列出并打开之前用普通连接建的表——但元数据真相源已经从「列目录」变成「目录里的 manifest 文件」。

## 关键取舍

### 取舍一：扁平 options map，而不是分类型的配置结构

`ConnectRequest.options` 是一张 `HashMap<String, String>`，所有 builder 方法都往里插键，两条路径各自解析。好处是 builder 方法可以任意增加，不用改 request 结构；`database_options` 还能把不同实现的选项塞进同一张表。代价是编译期没有任何归属检查——`api_key` 写在本机连接上不会报错，只会变成一条无人理解的 storage option。源码用 doc comment 承担了这部分约束，而 doc comment 编译器不管。

### 取舍二：`starts_with("db")` 而不是 scheme 精确匹配

用前缀判断让 `db://`、`db://name/prefix`、甚至 `db://` 空 host 都进同一条路径，再由 `parse_db_url` 统一校验。代价是任何以 `db` 开头的字符串都会被当成远端地址——`dbfolder` 这种本地目录名会被送进 `parse_db_url` 然后因 scheme 不是 `db` 而失败。换来的是分派逻辑极短，且不需要维护 scheme 表。

### 取舍三：原生路径不区分 `s3`/`gs`/`az`，全部交给 ObjectStore

lancedb 自己不实现 S3/GCS/Azure 客户端，而是把 URI 交给 `ObjectStore::from_uri_and_params`。好处是新增存储后端只需在对象存储注册表里加实现，连接层一行不改；代价是「哪些 scheme 可用」这件事不在 lancedb 仓内，报错文案也来自下层。这也是为什么 `ConnectRequest` 的文档只列了 `s3://` 与 `gs://`，而 `az://` 虽然能走通却没写进清单。

### 取舍四：把 manifest 模式做成连接选项，而不是另一类 URI

`manifest_enabled(true)` 切换的是内部数据库实现，URI 本身不变。好处是同一个地址可以在「目录列举」与「manifest 真相源」之间迁移，测试也验证了旧表能被新实现读到；代价是「同一个 URI 连出来的是什么」不能只看 URI，还要看 builder 上有没有这个开关。它也是远端连接明确拒绝的选项之一——两种后端不能混配。

### 取舍五：连接层只负责装配，连接状态留在实现里

`Connection` 持有 `Arc<dyn Database>` 与 embedding registry，没有自己的连接状态字段。好处是三种实现的差异被 trait 完全吸收，上层 API 稳定；代价是某些能力查询会泄漏底层差异，例如 `namespace_client_config` 在不同实现上返回不同内容，调用方若依赖这些细节就违背了抽象的本意。

## 边界与常见误解

**误解一：以为 `connect(uri)` 已经连上了库。** 它只返回 `ConnectBuilder`，目录创建、认证检查、ObjectStore 解析都在 `execute().await` 里。忘记 `.execute().await` 时，什么连接都不会发生。

**误解二：以为 URI 前缀有一张 scheme 到实现的映射表。** 实际上只有一个 `starts_with("db")` 判断；`s3://`、`gs://`、`az://`、本地路径、相对路径全走 `ListingDatabase`，由下层 `ObjectStore` 按 scheme 分流。

**误解三：以为 `api_key` 写错位置会报错。** 文档明确说其他 URI 下被忽略；实现上它是插进 options map 的一个键，原生路径会把它当 storage option 收下，大多数实现不认识这个键，于是静默无效。反过来，`session`/`manifest_enabled`/`namespace_client_properties` 写在 `db://` 上才会报 `NotSupported`。

**误解四：以为 `db://` 单独就能连接。** 空 host 形态必须配 `host_override`，否则 `try_new` 报 `A host override is required when connecting to the storage root with 'db://'`。另外这一版 Rust 实现还要求 `region`，即使连的是企业版。

**误解五：以为 `lancedb+...` 是这一层的 URI 方言。** `rust/lancedb/src` 里没有 `lancedb+` 的分派逻辑；带 `+` 的 scheme 在原生路径会被 `storage_base_uri` 剥掉加号后面的部分，在 manifest 路径会被直接拒绝。Python 测试里出现的 `lancedb+http://` 是绑定层自己的入口写法，不是 Rust 连接层的 URI 方言。

**误解六：以为 `storage_options` 只在连接时使用。** `ListingDatabase` 会把连接级选项存起来，建表时由 `prepare_write_params` 继承到写参数，表级已有同名键时保留表级值。它跨连接生命周期影响每张表。

**误解七：以为同名表默认会覆盖。** `CreateTableMode` 的默认值是 `Create`，遇到同名表报 `TableAlreadyExists`。要覆盖必须显式传 `CreateTableMode::Overwrite`，要打开已有表要用 `exist_ok`。

**误解八：以为 `manifest_enabled(true)` 只是加了个开关。** 它把 `internal` 从 `ListingDatabase` 换成 `LanceNamespaceDatabase`，元数据真相源随之改变；同时 URI 里不能带 `+` scheme、`engine` 或 `mirrored_store` 参数。

**误解九：以为 `db_connect_options` / `expose_storage_options` 是这一版的 builder 方法。** 在 `rust/lancedb/src` 里搜不到这两个名字。对应的能力是 `database_options`、`namespace_client_properties` 与 `manifest_enabled`。

**误解十：以为 `read_consistency_interval` 影响读写两侧。** 文档明确说只影响读；写操作始终一致。`None` 是不检查，不是「立即检查」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/connection.rs` | `connect` | 返回 `ConnectBuilder::new(uri)` 的语法糖 |
| `rust/lancedb/src/connection.rs` | `ConnectBuilder` | 全部 builder 方法与 `execute` 三路分派 |
| `rust/lancedb/src/connection.rs` | `ConnectRequest` | URI、扁平 options、manifest 开关、session 等字段容器 |
| `rust/lancedb/src/connection.rs` | `Connection` | 持有 `Arc<dyn Database>` 与 embedding registry 的薄包装 |
| `rust/lancedb/src/connection.rs` | `connect_namespace` | 直接按实现名与属性连 namespace 客户端的入口 |
| `rust/lancedb/src/lib.rs` | `connect` | crate 根导出的连接入口 |
| `rust/lancedb/src/database.rs` | `Database` | 三种实现共同遵守的 trait |
| `rust/lancedb/src/database.rs` | `CreateTableMode` | `Create`/`ExistOk`/`Overwrite`，默认 `Create` |
| `rust/lancedb/src/database.rs` | `CreateTableRequest` | 建表请求，`mode` 字段默认 `Create` |
| `rust/lancedb/src/database.rs` | `DatabaseOptions` | 可序列化进扁平 options map 的选项 trait |
| `rust/lancedb/src/database/listing.rs` | `ListingDatabase` | 本地与对象存储的统一实现，持有 `object_store` 与 `storage_options` |
| `rust/lancedb/src/database/listing.rs` | `ListingDatabaseOptions` | 解析三个 `new_table_*` 键，其余当 storage options |
| `rust/lancedb/src/database/listing.rs` | `connect_with_options` | URL 解析、`engine`/`mirrored_store` 提取、本地回落 |
| `rust/lancedb/src/database/listing.rs` | `connect_manifest_enabled_namespace_database` | manifest 模式入口 |
| `rust/lancedb/src/database/namespace.rs` | `LanceNamespaceDatabase` | 目录命名空间后端实现 |
| `rust/lancedb/src/remote/db.rs` | `RemoteDatabase` | 企业版/Cloud 的 REST 实现 |
| `rust/lancedb/src/remote/db.rs` | `RemoteDatabaseOptions` | 解析 `remote_database_*` 认证键，其余当 storage options |
| `rust/lancedb/src/remote/db.rs` | `try_new` | 校验空 host + host override，构造 REST 客户端 |
| `rust/lancedb/src/remote/client.rs` | `parse_db_url` | 把 `db://db_name/prefix` 拆成名称与前缀 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/connection.rs`、`database.rs`、`database/listing.rs`、`remote/db.rs`，本页所有符号的出处。
- [LanceDB 连接文档](https://docs.lancedb.com/guides/saved-secrets/cloud)：`db://`、API key、region 与 host override 的用户侧说明。
- [LanceDB 存储配置文档](https://docs.lancedb.com/storage/)：`storage_options` 支持的键与对象存储凭据来源，builder 文档中的链接指向这里。
- [LanceDB Rust API 文档](https://docs.rs/lancedb/latest/lancedb/struct.ConnectBuilder.html)：`ConnectBuilder` 的公开方法列表与参数说明。

## 与主核 / AI 的关系

主核的连接入口也把「地址语义」与「实际存储」分开，但把 scheme 解析集中在一处显式表驱动的分派里。对照这一页，五条工程启示：

1. **扁平配置表把校验推迟到了运行时。** `options` 让 builder 极易扩展，但编译期无法表达「这个键只能配这类 URI」。给 agent 生成配置结构时，若字段有归属约束，应该用带标签的枚举或分组结构，而不是一张字符串 map 加 doc comment。
2. **分派条件要写成可测的判定，而不是隐含约定。** `starts_with("db")` 很短，但边界（空 host、以 db 开头的目录名）要靠 `parse_db_url` 兜住。让 agent 写路由时，应要求同时列出合法输入与「看起来合法但走错分支」的输入。
3. **「忽略」与「拒绝」要在文档里分清。** 这一页三种忽略机制各不相同：文档明写忽略、错误归类后无人消费、显式 NotSupported。混为一谈会让排障方向完全错误。
4. **换实现不改调用代码的前提是 trait 足够窄。** `Connection` 只包一个 `Arc<dyn Database>`，所以上层稳定；但 `namespace_client_config` 这类泄漏底层差异的方法提醒我们：抽象缝隙一旦暴露，调用方就开始依赖具体类型。
5. **默认值是最容易被忽略的契约。** `Create` 是默认建表模式、`None` 是默认一致性间隔、`false` 是默认 manifest 开关。给 agent 写接口时，默认值应当写进测试断言，而不只是文档。
