---
project: chroma
feature: tenant-database-identity
title: 租户与数据库身份校验：从路径参数到集合范围
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend-core/src/auth.rs
    symbols: [AuthzAction, AuthzResource, AuthError, AuthenticateAndAuthorize, default_identity]
  - path: rust/types/src/validators.rs
    symbols: [validate_name, ALNUM_RE, DP_RE]
  - path: rust/types/src/database_name.rs
    symbols: [DatabaseName, new, topology]
  - path: rust/types/src/api_types.rs
    symbols: [CreateTenantRequest, CreateDatabaseRequest, try_new]
  - path: rust/types/src/collection.rs
    symbols: [Collection, tenant, database]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [validate_collection_scope, get_cached_collection_for_tenant]
  - path: rust/frontend/src/server.rs
    symbols: [create_database, collection_add, authenticate_and_authorize_collection]
  - path: rust/api-types/src/user_identity.rs
    symbols: [GetUserIdentityResponse, user_id, tenant, databases]
---

# 租户与数据库身份校验：从路径参数到集合范围

## 先讲个场景

客户端 A 属于租户 `tenant-a`，它记得某个集合的 UUID 是 `9f3c...`，于是发请求 `/api/v2/tenants/tenant-a/databases/default_database/collections/9f3c.../get`。客户端 B 属于租户 `tenant-b`，手里也拿到了同一个 UUID，把路径里租户换成 `tenant-b` 发同样的请求。如果这个 UUID 属于 `tenant-a`，B 能不能读到数据？答案必须是否定的——而且这个否定不能只靠"API key 属于 B"，因为一个配置错误的 auth 服务或一次缓存命中都可能让集合对象落到 B 的请求里。

Chroma 的处理不是在路由层写一句 `if tenant != expected`，而是把身份拆成几层、每层校验不同的东西。URL 路径里的 tenant 与 database 是**裸字符串**，先由各 handler 用 newtype 构造做基本形状校验（`DatabaseName::new` 只查长度 ≥ 3，`CollectionUuid::from_str` 查 UUID 格式）；随后 `AuthzResource` 把 tenant/database/collection 三个 `Option<String>` 交给注入的 `AuthenticateAndAuthorize` 实现做真正的权限判定，返回 `GetUserIdentityResponse`（含 `user_id`、`tenant`、`databases`）；最后，集合对象从缓存里取出来后，`validate_collection_scope` 再比一次 `collection.tenant == tenant_id && collection.database == database`，不一致就报 `NotFound`。

这里有一个必须先纠正的常见误读：`validate_name` 的正则校验**并不在每个请求上跑**。它只在 `create_database` handler 里被调用，用来约束"新建数据库的名字长什么样"（3–512 位、字母数字开头结尾、允许 `._-`、禁用双点、禁用 IP、允许一个 `+` 分隔 topology）。正常的读写请求只走 `DatabaseName::new` 的长度检查。因此"跨租户读写在入口处被拒绝"的真正把关点是 auth 与 `validate_collection_scope`，不是 `validate_name`。这一页就把这条链按源码顺序讲清楚。

## 一句话职责

每个请求都带 Tenant 与 Database 名，前端把它们从路径字符串逐层升级为 `AuthzResource`、`DatabaseName`、`CollectionUuid` 与 `GetUserIdentityResponse`，由注入的鉴权实现判定权限、由 `validate_collection_scope` 判定集合归属；命名正则 `validate_name` 只在建库时生效。

## 机制是什么

### 身份的三种形态：字符串、newtype、身份响应

同一份"租户身份"在链上以三种形态出现。第一种是**路径字符串**：`Path((tenant, database, collection_id)): Path<(String, String, String)>`，axum 从 URL 里解出来，不带任何语义。第二种是**强类型 newtype**：`DatabaseName(String)` 与 `CollectionUuid(Uuid)`，前者只保证长度 ≥ 3，后者只保证是合法 UUID；`Tenant` 是另一个结构体（`rust/types/src/tenant.rs`），有 `id`、`last_compaction_time`、`resource_name` 三个字段，但它出现在 sysdb 的租户模型里，不是每次 HTTP 请求都构造的对象——请求路径上传的是 `tenant_id: &str`。第三种是**鉴权结果** `GetUserIdentityResponse`，含 `user_id: String`、`tenant: String`、`databases: HashSet<String>`，代表"这个 key 是谁、属于哪个租户、能访问哪些库"。

把三者分开的意义在于：形状校验（字符串能不能当 UUID/库名）与身份判定（这个 key 有没有权访问这个租户）是两个独立问题。前者可以在 handler 里本地做，后者必须交给外部 auth 服务，所以 trait `AuthenticateAndAuthorize` 的方法返回 `Pin<Box<dyn Future<Output = Result<GetUserIdentityResponse, AuthError>> + Send>>`——它是异步的，会跨进程调用。

### 鉴权的两条入口

`AuthenticateAndAuthorize` trait 有两个关键方法。`authenticate_and_authorize(headers, action, resource)` 用于不带集合的操作（建租户、建库、列库等）；`authenticate_and_authorize_collection(headers, action, resource, collection)` 用于集合相关操作，多带一个 `Collection` 参数，因为"这个集合属于谁"只有拿到集合对象才知道。

`FrontendServer` 对这两个方法各包了一层。`authenticate_and_authorize` 直接转发给 `self.auth`。`authenticate_and_authorize_collection` 先用 `resource.tenant` 取出租户名，调 `get_cached_collection_for_tenant(database_name, collection_id, tenant)` 把集合对象取出来（取的时候已经做了范围校验），再把它连同 resource 一起交给 auth。**如果 `resource.tenant` 是 `None`，它打一条 warn 并返回 `AuthError(StatusCode::UNAUTHORIZED)`**——这行是"没有 tenant 就没有身份"的硬约束。

`AuthzResource` 只有三个 `Option<String>` 字段：`tenant`、`database`、`collection`。`Option` 表达的是"这个操作涉及哪一级资源"：重置操作三个全 `None`，建租户只填 tenant，建库填 tenant+database，集合操作三个全填。`AuthzAction` 有三十多个值，`Display` 把它们写成 `tenant:create_tenant`、`db:list_collections`、`collection:add` 这样的层级前缀串，auth 服务按这个串做权限决策。

### 默认 auth 是全放行的 `()`

和 quota 的 `()`、metering 的空白上下文一样，`impl AuthenticateAndAuthorize for ()` 是零成本的 no-op：两个方法都直接返回 `default_identity()`——`user_id` 空串、`tenant = "default_tenant"`、`databases = {"default_database"}`。这是本地开发/单机嵌入形态的实现，不能当成生产环境的安全保证。把"默认实现存在"误读成"默认就鉴权"是这一节最容易踩的坑。

### 命名校验的真实位置

`validate_name(name: impl AsRef<str>)` 在 `rust/types/src/validators.rs`，规则按优先级排列：

1. 若含 `+`，先查总长 ≤ 512、右侧无第二个 `+`，然后**递归**校验 `+` 两侧（topology + 库名），这也是 `region1+database` 合法而 `a+b+c` 被拒的原因。
2. `ALNUM_RE` 正则 `^[a-zA-Z0-9][a-zA-Z0-9._-]{1, 510}[a-zA-Z0-9]$`：3–512 位，首尾必须是字母数字，中间可含 `._-`。
3. `DP_RE`（`\.\.` 正则）拒绝连续两个点。
4. `IpAddr::from_str` 拒绝形如 `192.168.0.1` 的纯 IP 名。

它只有一个生产调用点：`create_database` handler 的第一行 `if let Err(err) = validate_name(&name)`，失败转成 `InvalidDatabaseError`。同一 handler 随后再用 `DatabaseName::new(name)` 构造 newtype（长度 ≥ 3，这里几乎必然成功，因为正则已经保证 ≥ 3）。`create_tenant` 走了另一条路：它不调 `validate_name`，而是靠 `CreateTenantRequest` 的 `#[validate(length(min = 3))]` 属性在 `try_new` 里做长度校验。所以租户名与数据库名的约束并不相同——前者只管长度，后者管字符集与 topology。

<figure class="wiki-viz" data-viz="chroma-ident-layers" data-kind="layer-graph" data-title="同一份身份在请求链各层的表示：路径 String、AuthzResource、newtype、身份响应、集合字段"></figure>

## 数据结构长什么样

### AuthzResource：三个 Option 表达资源层级

```rust
#[derive(Clone, Debug, Serialize)]
pub struct AuthzResource {
    pub tenant: Option<String>,
    pub database: Option<String>,
    pub collection: Option<String>,
}
```

它派生 `Serialize`，测试 `test_serialize_authz_resource_with_all_fields` 与 `test_serialize_authz_resource_with_none_fields` 分别验证三字段齐全与全 `None` 时的 JSON 形态（后者是 `{"tenant":null,"database":null,"collection":null}`）。这个结构被序列化后发给 auth 服务，所以字段名是跨进程契约的一部分——改名会让 auth 侧解析失败。`AuthError(pub StatusCode)` 是唯一错误类型，`ChromaError::code()` 把 `UNAUTHORIZED` 映射成 `Unauthenticated`、`FORBIDDEN` 映射成 `PermissionDenied`、其余映射成 `Internal`。

### GetUserIdentityResponse：鉴权的产出

`rust/api-types/src/user_identity.rs` 里的定义很短：`user_id`、`tenant`、`databases: HashSet<String>`。`default_identity()` 给它填了 `default_tenant` 与 `{default_database}`。这个结构在 handler 里叫 `requester_identity`，它的 `tenant` 字段有两个用途：一是与路径里的目标 tenant 比较，决定是否走 `ExternalCollectionReadContext`（跨租户读）；二是在 `validate_collection_scope` 之外提供"请求方身份"的维度。注意 `databases` 字段是一个集合，天然支持"一个 key 能访问多个库"，但仓内的 `default_identity` 只给了一个。

### DatabaseName 与 Tenant

`DatabaseName(String)` 是私有字段的 newtype，`new(dbname) -> Option<Self>` 只检查 `dbname.len() >= 3`；`into_string()` 消费自身取出字符串；`topology()` 用 `split_once('+')` 返回 `+` 左侧部分。它还实现了对 `str`/`String` 的双向 `PartialEq`，以及自定义 `Deserialize`——反序列化时走 `DatabaseName::new`，长度不足报 `"database name must be at least 3 characters"`。这意味着即使绕过 handler，直接从 JSON 反序列化一个 `DatabaseName` 也会过长度检查。

`Tenant { id, last_compaction_time, resource_name }` 则是 sysdb 侧的持久模型，`TryFrom<TenantLastCompactionTime>` 从 proto 转来，`From<Tenant>` 转回 proto。它不参与每次请求的路径校验——请求里出现的是 `tenant: String`，只有 `GetTenantResponse` 才把 `name` 与 `resource_name` 回给客户端。

### Collection 上的归属字段

`Collection`（`rust/types/src/collection.rs`）有 `name: String`、`tenant: String`、`database: String` 等字段，`tenant` 与 `database` 是集合的永久归属，写进 sysdb。正是这两个字段让 `validate_collection_scope` 能在拿到集合对象后做最终裁决：

```rust
let database_matches = match database_name {
    Some(database_name) => collection.database == database_name.as_ref(),
    None => true,
};
if collection.tenant == tenant_id && database_matches { return Ok(()); }
```

不匹配时打一条 warn（含 `requested_tenant`、`actual_tenant`、`requested_database`、`actual_database`），返回 `GetCollectionWithSegmentsError::NotFound`。**对外表现为"集合不存在"而不是"禁止访问"**——这是有意的信息隐藏：不告诉调用方"这个 UUID 存在但属于别人"。

### 请求类型里的身份字段

`CreateTenantRequest { name }` 带 `#[validate(length(min = 3))]`，`CreateDatabaseRequest { database_id: Uuid, tenant_id: String, database_name: DatabaseName }` 的 `try_new` 现场 `Uuid::new_v4()` 生成库 ID。注意 `CreateDatabaseRequest::try_new` 接受的是已经构造好的 `DatabaseName`，所以正则校验必须在更早的 handler 里完成——这正是 `create_database` 先 `validate_name` 再 `DatabaseName::new` 再 `CreateDatabaseRequest::try_new` 三步顺序的原因。

### 强类型为什么用 newtype 而不是裸 String

`DatabaseName` 与 `CollectionUuid` 都把内部字段设成私有，并提供受控的构造器。这让"未校验的字符串"与"已校验的标识"在类型系统上就不同：`DatabaseName::new` 返回 `Option<Self>`，调用方必须处理 `None` 才能拿到 `DatabaseName`；一旦拿到，后续函数签名 `fn foo(name: DatabaseName)` 就保证它已经过长度检查。`CollectionUuid` 同理——`Uuid::parse_str` 的失败被映射成 `ValidationError::CollectionId`，所以任何持有 `CollectionUuid` 的函数不需要再验格式。

这与 `AuthzResource` 用裸 `Option<String>` 形成有趣对照：后者是要跨进程序列化给 auth 服务的"描述性数据"，不需要在前端本地做类型提升；前者是要参与业务逻辑与存储的标识，必须在入口处一次性验完。一个判断标准是：这个值会不会被多次使用、并且每次使用都假设它合法——如果是，就该做 newtype。

### Topology：库名里的第二层身份

`validate_name` 允许一个 `+` 把名字拆成 `topo+name` 两段，`DatabaseName::topology()` 用 `split_once('+')` 把左侧取出来。这不是普通的命名自由，而是给多 topology 部署准备的：库名自带 topology 前缀，LogService 用它解析存储前缀与日志拓扑（`topology_name.is_none()` 决定条件写是否走 fragment pin）。因此库名校验必须禁止两个加号——`a+b+c` 会让 topology 解析产生歧义，源码里有一条专门的递归分支拦它。

同一个 `validate_name` 还禁止纯 IP（`IpAddr::from_str` 成功就拒）与连续双点，前者避免名字看起来像地址、后者避免与 topology 或路径分隔产生歧义。测试文件里逐条列了这些边界：`ab`/`a`/空串被拒，`abc`/`my_collection`/`topo+name` 放行。把库名约束看成"仅仅是长度限制"会漏掉这一整层与存储拓扑的耦合。

<figure class="wiki-viz" data-viz="chroma-ident-struct" data-kind="struct-layout" data-title="AuthzResource、GetUserIdentityResponse、DatabaseName 的字段顺序与校验约束"></figure>

## 怎么实现的

### 第一步：handler 从路径取出裸字符串

`collection_add` 的签名是 `Path((tenant, database, collection_id)): Path<(String, String, String)>`。三个值此时都是未校验字符串。metrics 计数器先加一，随后进入鉴权。这条顺序在所有集合级 handler 里一致。

### 第二步：构造 AuthzResource 与 newtype

handler 调 `authenticate_and_authorize_collection`，传入 `AuthzAction::Add` 与 `AuthzResource { tenant: Some(tenant.clone()), database: Some(database.clone()), collection: Some(collection_id.clone()) }`，同时用 `DatabaseName::new(&database)`（失败报 "database name must be at least 3 characters"）与 `CollectionUuid::from_str(&collection_id)`（失败报 `ValidationError::CollectionId`）构造两个 newtype 作为额外参数。`DatabaseName::new` 与 `CollectionUuid::from_str` 在这里是鉴权调用的参数，不是鉴权本身——它们只保证"名字形状合法"。

### 第三步：取集合并做范围校验

`authenticate_and_authorize_collection` 的包装先用 `get_cached_collection_for_tenant`：它内部先 `get_cached_collection(database_name, collection_id)` 从缓存或 sysdb 拿集合，再调 `validate_collection_scope(&collection, Some(&database_name), tenant_id)`。范围校验失败映射成 `GetCollectionError::NotFound(collection_id)`。因此一次"拿错租户的集合"在走到 auth 服务之前就被拦下，auth 服务拿到的 `Collection` 已经是当前 tenant 名下的。

### 第四步：auth 服务判定权限

包装方法最后调 `self.auth.authenticate_and_authorize_collection(headers, action, resource, collection)`。真实实现（由上层注入）会读 `x-chroma-token` 等 header，结合 action 与 resource 做决策，返回 `GetUserIdentityResponse`。失败是 `AuthError(StatusCode)`，转成 `ServerError` 后客户端看到 401/403。默认 `()` 实现直接返回 `default_identity()`，不做任何检查。

### 第五步：鉴权之后才做业务解析

`collection_add` 在 `.await?` 之后才用 `Uuid::parse_str(&collection_id)` 再构造一次 `CollectionUuid`，然后 `scorecard_request(&["op:write", "tenant:<id>", "collection:<id>"])` 限速，取 `x-chroma-token` 字符串给 quota，最后 `get_cached_collection_for_tenant` 再取一次集合供业务使用。也就是说同一次请求里集合可能被取两次——第一次为鉴权，第二次为业务——两次都过范围校验。缓存让这个重复成本可控。

### 第六步：建库路径单独走 validate_name

`create_database` 的顺序是：`validate_name(&name)`（命名正则）→ metrics → `authenticate_and_authorize(CreateDatabase, AuthzResource{tenant: Some, database: Some(name), collection: None})` → scorecard → quota → `DatabaseName::new(name)` → `CreateDatabaseRequest::try_new(tenant, database_name)` → `frontend.create_database`。命名校验在鉴权**之前**：一个非法名字连 auth 服务都不会被打到。这是"便宜的本地校验先做"的编排。

### 第七步：建租户只查长度

`create_tenant` 不调 `validate_name`：`authenticate_and_authorize(CreateTenant, AuthzResource{tenant: Some(request.name.clone()), ...})` 之后直接 `CreateTenantRequest::try_new(request.name)`，靠结构体的 `#[validate(length(min = 3))]` 属性。因此租户名允许 `._-+` 等任意字符，只受最小长度约束——与数据库名严格得多。这不是遗漏，而是两条不同的命名策略：租户名常是 UUID 或组织名，库名要能安全拼进 topology 与存储前缀，所以更严。

### 第八步：跨租户读的分叉与记账

`get`/`query`/`search` 等读 handler 在鉴权后拿到 `requester_identity`，随后用 `if requester_identity.tenant == tenant` 分叉：相等创建 `CollectionReadContext`，不等创建 `ExternalCollectionReadContext`。两者都用 `requester_identity.tenant.clone()` 作为账本里的 tenant 字段，而不是路径里的目标 tenant。这意味着"谁在付费"记的是请求方，不是资源所属方——和跨租户读的语义一致。

### 第九步：测试守卫覆盖跨租户路径

`service_based_frontend.rs` 的测试模块里有 `read_paths_reject_collection_from_other_tenant`、`write_paths_reject_collection_from_other_tenant`、`collection_metadata_paths_reject_collection_from_other_tenant`、`attached_function_paths_reject_collection_from_other_tenant`，常量 `TENANT = "default_tenant"`、`OTHER_TENANT = "other_tenant"`。这些测试证明范围校验不是只在一处调用，而是覆盖读、写、元数据、附加函数四条路径。

<figure class="wiki-viz" data-viz="chroma-ident-flow" data-kind="flow-chart" data-title="身份校验的分叉流程：命名校验、鉴权、范围校验与外部读分叉分别在哪一步"></figure>

## 一次操作里数据怎么变

以客户端 B（tenant-b）用属于 tenant-a 的 UUID 发 `get` 为例，只看六个量：路径 tenant、AuthzResource、DatabaseName、collection.tenant、requester_identity.tenant、结果。

| 步 | 动作 | 关键值 | 结果 |
|---|---|---|---|
| 1 | 路径解析 | tenant="tenant-b", collection_id=9f3c... | 三个裸字符串 |
| 2 | 构造 newtype | DatabaseName("default_database") 长度 14 ✓ | UUID 格式 ✓ |
| 3 | 构造 AuthzResource | tenant=Some("tenant-b"), collection=Some("9f3c...") | 交给 auth |
| 4 | 取集合并范围校验 | collection.tenant="tenant-a" ≠ "tenant-b" | `validate_collection_scope` 返回 `NotFound`，**流程结束** |
| 5 | （假设范围通过）auth 判定 | 返回 `GetUserIdentityResponse{tenant:"tenant-b", ...}` | 进入下一步 |
| 6 | 外部读分叉 | requester_tenant("tenant-b") == path tenant("tenant-b") | 选 `CollectionReadContext` |

第 4 步是实际的拒绝点：B 的请求在 `get_cached_collection_for_tenant` 里就被挡下，auth 服务甚至不会被调用。对外错误是 `NotFound`，而不是 `Forbidden`——调用方无法从错误里区分"UUID 不存在"与"UUID 属于别人"。

### 为什么第 5、6 步在真实拒绝路径上不会发生

表里把它们列出来是为了展示完整链路，但 B 的请求到第 4 步就短路了。这一点纠正了清单简报里的说法："跨租户读写会在入口处被拒绝"更准确的表述是"跨租户读写在取集合后的范围校验处被拒绝"，入口处发生的是形状校验与鉴权，二者职责不同。

### 同名不同库的情况

如果 tenant 相同但 database 不同（请求 `tenant-a/default_database`，集合属于 `tenant-a/other_db`），`validate_collection_scope` 的 `database_matches` 为 false，同样返回 `NotFound`。`database_name` 传 `None` 时 `database_matches` 恒为 true——某些内部路径（如按 ID 直接取集合）会利用这一点跳过库名比对，只校验 tenant。

### 建库路径的数据变化

建库时 `validate_name("my..db")` 命中 `DP_RE`，返回 `ValidationError`，handler 在 metrics 计数之后、鉴权之前就返回错误，auth 服务不被调用。`validate_name("topo+my_db")` 递归校验两侧后放行，`DatabaseName::new` 构造成功，`CreateDatabaseRequest::try_new` 现场生成 `database_id = Uuid::new_v4()`，最终交给 `frontend.create_database`。`DatabaseName::topology()` 之后可以从名字里取出 `"topo"` 用于存储前缀解析。

### 建租户路径的差异

`create_tenant` 走的是完全不同的校验：路径里没有 tenant（它是 body 里的 `CreateTenantPayload { name }`），handler 先 `authenticate_and_authorize(CreateTenant, AuthzResource{tenant: Some(name), database: None, collection: None})`，然后才 `CreateTenantRequest::try_new(name)`。与建库相比有两个顺序差异：**鉴权在形状校验之前**，且形状校验只有长度 ≥ 3。原因是租户名常是 UUID 或组织标识，没有 topology 语义，不需要正则约束。一个合法租户名可以含 `+`、`_` 甚至点号开头，只要长度够——这与库名严格的首尾字母数字规则形成鲜明对比。

### 缓存命中的复核

第 4 步取集合时可能命中 `collections_with_segments_cache`（一个按 `CollectionUuid` 键控的 moka 缓存）。命中后 `validate_collection_scope` 仍然要跑——缓存只解决"去不去 sysdb 取"，不解决"这个对象该不该给当前租户"。这是很重要的一层防御：即使某个 bug 把 tenant-a 的集合塞进缓存键 `9f3c...`，tenant-b 的请求命中后也会被范围校验拦住。换句话说，缓存不承载信任边界，信任边界在 `validate_collection_scope` 里对每个请求重算。

### 从错误形态反推流程深度

调用方最终看到的错误只有三种：`NotFound`（集合 UUID 不存在，或存在但不属于当前 tenant/database）、`Unauthenticated`/`PermissionDenied`（auth 服务拒绝）、`InvalidArgument`（形状校验失败，如库名太短、UUID 格式错）。三种错误对应三段不同的校验，但 `NotFound` 同时覆盖"真不存在"与"跨租户"两种原因——这是有意的信息隐藏。排障时必须看 warn 日志里的 `requested_tenant`/`actual_tenant` 对，才能区分是 UUID 写错还是真的越权尝试。

## 关键取舍

### 形状校验与身份判定分离

`DatabaseName::new`/`CollectionUuid::from_str` 是本地、同步、廉价的；auth 是跨进程、异步、可能失败的。把两者分开让"明显非法"的请求在本地就被拒，不浪费一次 auth RPC。代价是开发者要记住"经过 newtype 构造 ≠ 已鉴权"。

### 范围校验用 NotFound 而不是 Forbidden

`validate_collection_scope` 不匹配时返回 `NotFound`，隐藏了集合的存在性。好处是不泄露"某个 UUID 属于哪个租户"，坏处是排障时"集合不存在"可能有两种原因，只能靠 warn 日志里的 `requested_tenant`/`actual_tenant` 区分。

### 命名规则只在建库时严格

`validate_name` 的正则很严（首尾字母数字、禁双点、禁 IP、一个加号），但只在 `create_database` 跑；租户名只查长度。这是"写入时严格、读取时宽松"的取舍——存进去的名字保证干净，读请求只做形状匹配，避免每次查询都跑正则。

### 默认实现全放行

auth/quota/metering 的默认实现都是 no-op，让单机部署零配置。代价是安全完全依赖注入实现，忘记注入就等于没有鉴权——这类"默认不安全"的设计要求部署侧有明确断言。

## 边界与常见误解

- **`validate_name` 不是每个请求的把关点。** 它只在 `create_database` 里调用；正常读写只走 `DatabaseName::new` 的长度检查。
- **跨租户拒绝点是 `validate_collection_scope`。** 它在 `get_cached_collection_for_tenant` 里被调用，在 auth 服务之前；错误形态是 `NotFound`，不是 `Forbidden`。
- **`Tenant` 结构体不参与 HTTP 请求校验。** 请求路径上是 `tenant: String`；`Tenant { id, last_compaction_time, resource_name }` 是 sysdb 侧的持久模型。
- **`AuthzResource` 的三个字段都是 `Option<String>`。** 全 `None` 用于 reset，只填 tenant 用于建租户/建库，三个全填用于集合操作。
- **默认 auth `()` 返回 `default_identity()`。** `tenant = "default_tenant"`、`databases = {"default_database"}`，不做真实鉴权；不能当生产安全保证。
- **`DatabaseName::new` 只查长度 ≥ 3。** 字符集、双点、IP、topology 规则全部来自 `validate_name`，两者不可混用。
- **租户名比库名宽松。** `CreateTenantRequest` 只有 `#[validate(length(min = 3))]`，不跑 `validate_name`。
- **`database_name` 为 `None` 时跳过库名比对。** `validate_collection_scope` 里 `database_matches` 恒为 true，只校验 tenant。
- **跨租户读的账本记请求方。** `requester_identity.tenant != tenant` 时用 `ExternalCollectionReadContext`，tenant 字段填的是请求方租户。
- **`AuthError` 的状态码映射有限。** 只有 `UNAUTHORIZED`→`Unauthenticated`、`FORBIDDEN`→`PermissionDenied`，其余状态码一律 `Internal`。
- **`GetCollectionByCrnRequest` 是另一种身份表达。** 它解析 `tenant1:db1:coll1` 这种 CRN 串，与路径参数体系并存；测试覆盖三段、两段、四段、空段等形态。
- **缓存不承载信任边界。** `collections_with_segments_cache` 命中后仍要跑 `validate_collection_scope`；缓存只省 sysdb 访问，不替代归属校验。
- **`CreateTenantRequest` 的校验在鉴权之后。** 与建库相反——建库先 `validate_name` 再鉴权，建租户先鉴权再 `try_new`。不要把一个 handler 的顺序套到另一个上。
- **`AuthzResource` 可序列化是跨进程契约。** 测试验证三字段齐全与全 `None` 两种 JSON 形态；字段名是给 auth 服务看的，改名会破坏对接。
- **范围校验失败一律 `NotFound`。** "UUID 不存在"与"UUID 属于别人"对外完全相同，只能靠 warn 日志区分；`Forbidden` 不会出现在这条路径上。
- **`GetUserIdentityResponse.databases` 是集合。** 语义上一个 key 可访问多库，但 `default_identity()` 只给了 `{"default_database"}`；真实权限范围由注入的 auth 实现决定。

## 源码落点

| 文件 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend-core/src/auth.rs` | `AuthzAction`、`AuthzResource`、`AuthError` | 层级动作串、资源三元组与错误码映射 |
| `rust/frontend-core/src/auth.rs` | `AuthenticateAndAuthorize`、`default_identity` | 鉴权 trait 与全放行默认实现 |
| `rust/types/src/validators.rs` | `validate_name`、`ALNUM_RE`、`DP_RE` | 建库命名正则、双点与 IP 检查 |
| `rust/types/src/database_name.rs` | `DatabaseName` | 长度 newtype、topology 解析与反序列化校验 |
| `rust/types/src/api_types.rs` | `CreateTenantRequest`、`CreateDatabaseRequest` | 租户名长度属性与建库请求构造 |
| `rust/types/src/collection.rs` | `Collection` | 集合上的 tenant/database 归属字段 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `validate_collection_scope`、`get_cached_collection_for_tenant` | 跨租户/跨库范围校验的实际拒绝点 |
| `rust/api-types/src/user_identity.rs` | `GetUserIdentityResponse` | 鉴权产出的 user_id/tenant/databases |

## 参考

- [Chroma 官方仓库：frontend-core auth](https://github.com/chroma-core/chroma/tree/main/rust/frontend-core/src)：`AuthzAction`、`AuthzResource` 与鉴权 trait 的定义。
- [Chroma 官方仓库：types validators](https://github.com/chroma-core/chroma/blob/main/rust/types/src/validators.rs)：`validate_name` 的正则与 topology 递归规则。
- [Chroma 官方文档：认证与多租户](https://docs.trychroma.com/docs/cloud/security)：API key、租户与数据库的安全模型。
- [OWASP: Access Control](https://owasp.org/www-project-top-ten/)：对象级授权与"用 NotFound 隐藏存在性"的一般原则。

## 与主核 / AI 的关系

**其一，形状校验与授权要分开。** 主核在解析层查名字长度与格式，在权限层查角色；Chroma 用 newtype 与 auth trait 表达同样的分工。agent 处理用户提供的标识时，也应先做廉价形状校验，再调用昂贵的授权服务。

**其二，范围校验要在拿到对象之后。** `validate_collection_scope` 比路由层的 tenant 字符串更可靠，因为它比的是对象上持久化的归属字段。给 agent 设计工具时，不要只信请求参数里的租户名，要在取回资源后再比一次。

**其三，用 NotFound 隐藏存在性但要留可观测日志。** 安全上不泄露资源归属是对的，但排障需要 warn 日志里的 requested/actual 对比。agent 系统同样要在"对外最小披露"与"内部可诊断"之间留一条日志通道。

**其四，默认全放行是部署责任。** auth/quota 的默认 no-op 让本地开发简单，但也意味着忘记注入就没有防护。生产编排应有启动期断言，确认注入的是真实实现。

**其五，身份要贯穿到计费。** `requester_identity.tenant` 决定用哪种 metering 上下文，账本记请求方而非资源方。agent 多租户系统里，"谁发起"和"资源属于谁"必须分别记录，否则账单会错配。
