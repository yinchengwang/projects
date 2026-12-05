---
project: influxdb
feature: token-authz
title: token 哈希鉴权与权限位图
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_authz/src/lib.rs
    symbols: [AuthProvider, TokenAuthenticator, AccessRequest, Subject, AuthenticatorError]
  - path: influxdb3_authz/src/authorizer.rs
    symbols: [TokenAuthenticatorAndAuthorizer, TokenPermissionProvider, CatalogProvider]
  - path: influxdb3_authz/src/permissions.rs
    symbols: [TokenPermissions, PermissionKey, ActionsBitmap, AUTHZ_READ_DB_ACTION, AUTHZ_WRITE_DB_ACTION]
  - path: influxdb3_authz/src/role/role_permissions.rs
    symbols: [Permissions, RolePermission]
  - path: influxdb3_authz/src/role/role_defaults.rs
    symbols: [ACCOUNT_ADMIN_ROLE_NAME, DefaultRoleDefinition]
---
## 一句话职责

把一次 HTTP 请求上的 token 变成一个可判定的主体，再把「资源 + 动作」翻译成一次位图与运算——InfluxDB 3 的鉴权只有这两步，所有权限都在目录里被预先压成 16 位整数。

## 机制是什么

`influxdb3_authz` 把「认证」与「授权」拆成两个 trait 方法，都在 `AuthProvider` 上：`authenticate(unhashed_token: Option<Vec<u8>>) -> Result<TokenId, AuthenticatorError>` 与 `authorize_action(subject: Option<&Subject>, access_request: AccessRequest) -> Result<(), ResourceAuthorizationError>`。doc comment 把关闭鉴权时的行为也写死了：「When auth is disabled, implementations should return `Ok(())`. When auth is enabled and `subject` is `None`, implementations should return `Unauthorized`.」——**没有主体就是未授权，不是「跳过」**。

`TokenAuthenticator` 的 `authenticate` 只有四步：取 token（没有就 `AuthenticatorError::MissingToken`）、`Sha512::digest(provided)`、`self.token_provider.get_token(hashed_token.to_vec())`、比对过期时间。最后一步的写法值得看：`let is_active = expiry_ms > current_timestamp_ms;`，注释与 `debug!(?expiry_ms, ?current_timestamp_ms, "time comparison")` 一起留在代码里——**边界是严格大于**，恰好等于过期时刻即视为过期。失败时它不返回裸错误，而是先 `Time::from_timestamp_millis(expiry_ms).map(|time| time.to_rfc3339()).unwrap_or("CannotBuildTime".to_owned())` 拼一个可读时间，再包进 `AuthenticatorError::ExpiredToken(formatted)`，注释承认「this should be an error but we're within an error already」。

`AuthenticatorError` 有五个值：`InvalidToken`（「token provided is not present in catalog」）、`ExpiredToken`、`MissingToken`（注释「this should really be handled at the HTTP/Grpc API layer itself」）、`InvalidJwt`、`ExpiredJwt`。它实现了 `From<AuthenticatorError> for IoxError`，把五种错误压缩成三种 gRPC 错误，其中 `ExpiredToken` 的映射带一句坦白：「there is no mapping to let the caller know about expired token in iox so we just log it for now」。

`Subject` 只有两种：`Token(TokenId)` 与 `User { user_id, permissions: role::Permissions }`。**Token 路径只带 id，权限要靠查；User 路径直接把权限带在身上**——这是「老 token 模型」与「新角色模型」共存的表现。

`AccessRequest` 是请求侧的完整词汇表：`MaybeDatabase(Option<DbId>, DatabaseActions)`、`Database(DbId, DatabaseActions)`、`AnyDatabase(DatabaseActions)`、`Token(TokenId, CrudActions)`、`System(SystemResourceIdentifier, SystemActions)`、`User(role::UserAction)`、`Role(role::RoleAction)`、`AdminToken(role::AdminTokenAction)`、`ResourceToken(role::TokenAction)`、`Admin`。十档覆盖了「不确定库是否存在」「指定库」「任意库」「管理 token 自身」「系统资源」「用户/角色/管理员 token」这些真实场景。

**权限压成位图。** `ActionsBitmap` 就是 `u16`，注释写「This type generically represents the bitmap for actions on all resources」。`DatabaseActions` 的常量把七种动作固定在位上：`CREATE = 1 << 0`、`DESCRIBE = 1 << 1`、`UPDATE = 1 << 2`、`DROP = 1 << 3`、`READ = 1 << 4`、`WRITE = 1 << 5`、`DELETE = 1 << 6`，还有一个 `ALL_BITS` 数组把七个按序列出。注释还留了一句「NB: Only CREATE/DESCRIBE/READ/WRITE/DELETE are supported at the moment. All others are just ignored」——**UPDATE 与 DROP 位存在但当前被忽略**，位图预留了空间而实现没收。

`SystemResourceIdentifier` 同理：`HEALTH = 0`、`METRICS = 1`、`PING = 2`、`READY = 3`。它的 `Display` 实现在映射不到名字时 `error!` 之后 `panic!("unrecognized system resource identifier")`——**这是刻意的崩溃**，因为「枚举值超出已知范围」意味着一处本该编译期检查的疏漏。

**字符串到位的映射。** `permissions.rs` 里有一组常量把外部语法接到位图上：`AUTHZ_DB_RESOURCE_TYPE = "db"`、`AUTHZ_SYSTEM_RESOURCE_TYPE = "system"`、`AUTHZ_TOKEN_RESOURCE_TYPE = "token"`；动作侧是 `AUTHZ_CREATE_DB_ACTION = "create"`、`AUTHZ_DESCRIBE_DB_ACTION = "describe"`、`AUTHZ_WRITE_DB_ACTION = "write"`、`AUTHZ_READ_DB_ACTION = "read"`、`AUTHZ_DELETE_ROW_ACTION = "delete"`；CRUD 侧是 `AUTHZ_CREATE_CRUD_ACTION` / `READ` / `UPDATE` / `DELETE`；通配是 `AUTHZ_WILDCARD = "*"`。`ResourceMappingError` 的六个变体把映射失败的原因分类：`ResourceTypeNotSupported`、`InvalidResourceName`、`MixedWildcardAndRegularResourceName`（**通配符与具体名混用是显式错误**）、`MissingResourceName`、`ActionNotSupported`、`MissingResourceId`。

**权限表结构。** `TokenPermissions` 的定义只有一行：`map: hashbrown::HashMap<TokenId, hashbrown::HashMap<PermissionKey, PermissionAttributes>>`。`PermissionKey` 是 `(resource_type: ResourceType, resource_identifier: TokenPermissionResourceIdentifier)`，而 `TokenPermissionResourceIdentifier` 的关键设计在注释里：「This is equivalent to ResourceIdentifier but the difference is this represents how this token permission maps to a resource, and at this level we just hold a "single" identifier not multiple ones.」注释举了例子：`db:db1,db2:read` 在语法层是 `ResourceIdentifier::Database(vec![db1_id, db2_id])`，但在存储层被拆成两条 `Database(db1_id)` 与 `Database(db2_id)`，因此「we don't require vec![] of db ids」。**拆成单值让 key 可以直接哈希，也让「加一个库」变成一次插入而不是一次数组合并。**

`PermissionAttributes` 只包一个 `ActionsBitmap`，`add_action` 的实现是 `self.actions |= new_allowed_actions;`——**同一条权限的多次授予是或运算，天然幂等**。

**角色模型。** `role_permissions.rs` 里 `Permission` 是七元枚举：`AccountAdminAll`、`Database(DatabasePermission)`、`Token(TokenPermission)`、`User(UserPermission)`、`Role(RolePermission)`、`AdminToken(AdminTokenPermission)`、`System(SystemPermission)`，并带一个泛型方法 `covers<P: PermissionType>(&self, required: &P) -> bool` 把「够不够」委托给 `P::covers`。`DatabasePermission` 是 `{ action: DatabaseAction, resource: ResourceIdentifier<DbId> }` 的紧凑二元组。`role_defaults.rs` 定义了不可删的账户管理员：`ACCOUNT_ADMIN_ROLE_NAME`、`DefaultRoleDefinition { name, description, permissions, is_required_role }`，`account_admin_role_definition()` 返回 `permissions: Permissions::new(vec![Permission::AccountAdminAll]), is_required_role: true`，描述是「Full access to all resources. Cannot be deleted.」。

## 怎么实现的

`TokenAuthenticatorAndAuthorizer` 是组合根，两个字段 `authenticator: Arc<dyn AuthProvider>` 与 `catalog_provider: Arc<dyn CatalogProvider>`。`CatalogProvider` 是个空 trait，但它有超 trait 约束：`Send + Sync + Debug + 'static + TokenPermissionProvider + IdProvider`——**「能当权限来源」这件事用 trait 组合表达**，而不是把方法摊在一个巨型 trait 上。

`authorize_action` 的实现里有一段前置特判：

```rust
if let AccessRequest::Role(RoleAction::Create | RoleAction::Update | RoleAction::Delete) =
    access_request
{
    return self.authorize_action(Some(subject), AccessRequest::Admin).await;
}
```

注释是「Role authoring and deletion are temporarily gated to admins only」——**「暂时」这个词直接写在注释里**，说明这是一条已知的临时策略而不是永久设计。这种写法让后来者能分辨「这是有意为之」与「这是历史包袱」。

然后是 `match subject`：`Subject::Token(token_id)` 走 `trace!(?token_id, ?access_request, "checking token access")` 再查 `TokenPermissions`；`Subject::User { .. }` 走角色权限的 `covers`。前者的判定入口是 `TokenPermissions::is_allowed_access`，它对每个 `AccessRequest` 变体做一次查表：

- `MaybeDatabase(Some(db_id), actions)` → 查 `(Database, Database(db_id))`；
- `MaybeDatabase(None, actions)` → 查 `get_permission_without_resource_identifier(ResourceType::Database, token_id)`，即「有没有针对整个资源类型的授权」；
- 其余变体同构。

`is_allowed_access` 的返回类型是 `Option<bool>` 而不是 `bool`——**`None` 表示「这个 token 没有关于这个资源的任何权限记录」**，与 `Some(false)`（有记录但不含该动作）区分开。这个区分让调用方能打印不同的错误信息，也让「通配授权」与「显式拒绝」在语义上不混淆。

权限从哪来？`TokenPermissions::add_permission(resource_type, resource_id, token_id, actions_bitmap)` 做一次两级 `or_default()` 插入：`self.map.entry(token_id).or_default()` 拿 token 的权限表，`perm_map.entry(PermissionKey::new(resource_type, resource_id)).or_default()` 拿该资源的属性，然后 `allowed_permissions.add_action(&actions_bitmap)` 或上去。**同一条 `GRANT` 执行两次不会产生重复项，只会把位再或一次。**

## 关键取舍

**源码事实：** `AuthProvider::authorize_action` 的「When auth is enabled and `subject` is `None`, implementations should return `Unauthorized`」；`TokenAuthenticator::authenticate` 的 `Sha512::digest`、`is_active = expiry_ms > current_timestamp_ms`、`ExpiredToken(formatted)` 与「this should be an error but we're within an error already」；`AuthenticatorError::MissingToken` 的「this should really be handled at the HTTP/Grpc API layer itself」；`From<AuthenticatorError> for IoxError` 里「there is no mapping to let the caller know about expired token in iox so we just log it for now」；`AccessRequest` 的十档变体；`ActionsBitmap = u16` 与 `DatabaseActions` 的 7 个位常量、`ALL_BITS`、以及「Only CREATE/DESCRIBE/READ/WRITE/DELETE are supported at the moment. All others are just ignored」；`SystemResourceIdentifier::Display` 里映射不到就 `panic!`；`AUTHZ_*` 一组字符串常量与 `ResourceMappingError` 的六个变体（含 `MixedWildcardAndRegularResourceName`）；`TokenPermissionResourceIdentifier` 的「we don't require vec![] of db ids」；`PermissionAttributes::add_action` 的 `|=`；`Permission` 的七元枚举与 `covers<P: PermissionType>`；`role_defaults.rs` 的 `AccountAdminAll` 与 `is_required_role: true`；`TokenAuthenticatorAndAuthorizer` 里「temporarily gated to admins only」的特判；`CatalogProvider` 的超 trait 组合。

**架构推论：**

- **位图 + 哈希 key 让「判权」变成 O(1) 的两级查表**：先按 token 找到它的权限表，再按 (资源类型, 资源标识) 找到位图，最后一与。没有树、没有继承、没有通配展开——`Wildcard` 是 `TokenPermissionResourceIdentifier` 的一个变体而不是字符串匹配。
- **`Option<bool>` 而不是 `bool`** 是为了保留「无记录」这个第三态，错误信息因此可以精确到「你这个 token 从来没被授予过这个库的任何权限」。
- **`Tokens` 与 `Roles` 两套模型并存**：老 token 直接带权限位，新角色把权限打包成 `Permission` 枚举。这种共存是渐进迁移的常态，代价是 `authorize_action` 里必须同时处理两种 `Subject`。
- **不可删的管理员角色**（`is_required_role: true`）防止「把自己锁在门外」，这是权限系统里最常见的自伤，用数据而不是代码来防。

**而有一处主核明显更强：** 主核 `engine/db/` 的权限模型是**基于角色的对象级 GRANT 表**，权限存在系统表里、与事务一起提交、可以用 `SELECT` 查出来；它的判定要经过「当前用户 → 角色集 → 对象的 ACL 链」，能表达「schema 级授权被表级授权覆盖」这类继承关系。InfluxDB 3 的判定是**平面位图**：没有继承、没有 deny 规则、没有「以某个角色身份执行」的切换。前者能表达复杂授权策略，代价是判定要做多表查询；后者只能表达「这个 token 对这个库能不能写」，但判定是一次哈希加一次与运算。在时序库的实际使用场景里（少量 token、少量库、粗粒度权限），平面位图够用且更快——这是一个用表达力换常数因子的选择。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_authz/src/lib.rs` | `AuthProvider` | 认证 + 授权两个方法，关闭鉴权时的返回值也被写进契约 |
| `influxdb3_authz/src/lib.rs` | `TokenAuthenticator` | SHA-512 哈希查表 + 过期比对的默认实现 |
| `influxdb3_authz/src/lib.rs` | `AccessRequest` | 十档请求词汇：库、token、系统、用户、角色、管理员 |
| `influxdb3_authz/src/lib.rs` | `Subject` | `Token(id)` 与 `User { user_id, permissions }` 两态 |
| `influxdb3_authz/src/lib.rs` | `AuthenticatorError` | 五类认证失败，映射到 gRPC 错误时被压缩 |
| `influxdb3_authz/src/authorizer.rs` | `TokenAuthenticatorAndAuthorizer` | 认证与授权的组合根，含临时管理员特判 |
| `influxdb3_authz/src/authorizer.rs` | `TokenPermissionProvider` | 权限来源接口 |
| `influxdb3_authz/src/authorizer.rs` | `CatalogProvider` | 用超 trait 组合表达「能当权限来源」 |
| `influxdb3_authz/src/permissions.rs` | `TokenPermissions` | token → (资源类型, 资源标识) → 位图 的两级表 |
| `influxdb3_authz/src/permissions.rs` | `PermissionKey` | 资源类型与单值资源标识组成的哈希键 |
| `influxdb3_authz/src/permissions.rs` | `ActionsBitmap` | `u16`，所有资源共用的动作位图 |
| `influxdb3_authz/src/permissions.rs` | `AUTHZ_READ_DB_ACTION` | 字符串 `read`，外部语法到内部位的桥 |
| `influxdb3_authz/src/permissions.rs` | `AUTHZ_WRITE_DB_ACTION` | 字符串 `write`，同上 |
| `influxdb3_authz/src/role/role_permissions.rs` | `Permissions` | 角色权限集合，判定入口 |
| `influxdb3_authz/src/role/role_permissions.rs` | `RolePermission` | 角色维度的权限载体 |
| `influxdb3_authz/src/role/role_defaults.rs` | `ACCOUNT_ADMIN_ROLE_NAME` | 账户管理员角色名常量 |
| `influxdb3_authz/src/role/role_defaults.rs` | `DefaultRoleDefinition` | 角色定义：名、描述、权限、是否必需 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的 token 与权限文档](https://docs.influxdata.com/influxdb3/core/admin/tokens/)
- [SHA-512 的 NIST 标准说明](https://csrc.nist.gov/projects/hash-functions)
- [OWASP 的访问控制速查表](https://cheatsheetseries.owasp.org/cheatsheets/Access_Control_Cheat_Sheet.html)
- [InfluxDB 3 Core 的认证机制说明](https://docs.influxdata.com/influxdb3/core/reference/internals/)

## 与主核 / AI 的关系

主核 `engine/db/` 的权限是**对象级 ACL + 角色继承 + 系统表可查**；InfluxDB 3 的权限是**平面位图 + token 哈希**。两者在「表达力 vs 判定成本」上取了不同的点。

**其一，权限存在哪里。** 主核的 GRANT 是系统表里的行，随事务提交、可被 `SELECT` 审计、可以用 MVCC 保证一致性；InfluxDB 3 的 `TokenPermissions` 是内存里的两级哈希表，持久形态是目录里的 token 记录。前者的优势是可查询可回滚，后者是启动即就绪、判定零 IO。

**其二，能不能表达冲突。** 主核的 ACL 链需要定义「多路径授权如何合并」，通常有 deny 优先或最近优先的规则；InfluxDB 3 的位图只会「或」上去，**没有 deny 语义**。这消除了冲突，也消除了「为什么我明明有权却被拒」这类排查难点。

**其三，通配怎么实现。** InfluxDB 3 把通配做成 `TokenPermissionResourceIdentifier::Wildcard` 这个具体变体，判定时按变体匹配；主核的通配通常是模式匹配或角色展开。前者是编译期可枚举的，后者是运行期可组合的。

**其四，临时策略怎么表达。** `authorize_action` 里那段「Role authoring and deletion are temporarily gated to admins only」用代码而不是配置表达临时性，并在注释里写「暂时」。主核的等价做法通常是加一个 `pg_authid` 标志位。代码内特判更容易被读到，也更难被忘记清理。

对 agent 工程的启示：**一，把「无记录」与「无权限」分开**，`Option<bool>` 这种三态返回比 `bool` 多一份信息，错误消息因此能精确。**二，动作位图要预留但也要标注**，`ALL_BITS` 与「Only ... are supported at the moment」并存，让位置语义可查而新增位不破坏老读者。**三，让「权限来源」成为一个接口**，`CatalogProvider` 用超 trait 组合而不是把方法塞进 `AuthProvider`，容器里可以自由替换权限存储。**四，不可删的兜底角色必须有**，`is_required_role: true` 是防自锁的最后一层。**五，临时性要写进注释**，那段「temporarily gated」的注释是这份代码里最有维护价值的一句话。
