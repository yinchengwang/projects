---
project: qdrant
feature: auth-and-audit
title: 鉴权与审计：API key 与 JWT 定权限，Auth 结构顺路记一笔审计
page_type: feature
schema_version: 2
refs:
  - path: src/actix/auth.rs
    symbols: [AuthTransform, AuthMiddleware, ActixAuth, ActixAccessManage]
  - path: src/common/auth/mod.rs
    symbols: [AuthKeys, AuthError, log_denied_auth]
  - path: src/common/auth/jwt_parser.rs
    symbols: [JwtParser]
  - path: src/common/auth/claims.rs
    symbols: [Claims]
  - path: lib/storage/src/rbac/mod.rs
    symbols: [Access, AccessRequirements, AuthType, GlobalAccessMode, CollectionAccessMode]
  - path: lib/storage/src/rbac/auth.rs
    symbols: [Auth]
  - path: lib/storage/src/rbac/ops_checks.rs
    symbols: [check_collection_meta_operation]
  - path: lib/storage/src/audit.rs
    symbols: [AuditConfig, AuditEvent, AuditResult, init_audit_logger]
  - path: src/actix/api/audit_api.rs
    symbols: [get_audit_logs]
---

# 鉴权与审计：先证明你是谁，再判断你被允许做什么

## 先讲个场景

生产集群里通常有三类调用者：一个只跑报表的只读面板、一个负责写入向量的采集流水线、一个管集合与副本的运维脚本。最省事的方案是给它们同一个 root key，但那样任何一台被攻破的面板都能删掉集合；于是 Qdrant 的做法是让服务端配置里同时存在只读 key、读写 key、备用读写 key，再加上可选的 JWT 模式，每个请求先由鉴权中间件判断“这个凭据是什么级别”，再由操作本身判断“做这件事需要什么级别”。同一时刻安全团队还想知道谁在什么时候被拒过——这就需要审计日志记录每一次权限判定的结果。

这个场景里有两个容易混在一起的问题：**认证**（这个请求带来了什么凭据、凭据对应什么权限）与**授权**（这次操作要求的权限是否被满足）。在 Qdrant 里它们分处不同代码，`AuthMiddleware` 管前者，各处理器与 `ops_checks` 管后者；审计不是独立中间件，而是 `Auth` 的 `check_*` 方法在判定结果出来后顺带追加一条事件。下面沿着源码把这条链拆开。

## 一句话职责

鉴权层回答两个问题：请求有没有携带有效凭据（API key 或 JWT），以及这个凭据授予了哪种级别的 `Access`；它做到只放行认证通过、并把 `Auth` 上下文写进请求扩展。授权层由各处理器在真正执行操作前调用 `auth.check_global_access` / `auth.check_collection_access` 完成，超出权限就返回 403，而每次判定会按 `AuditConfig` 记录一条 `AuditEvent`（成功或拒绝）。

## 机制是什么

### 中间件在最外层决定放不放行

`src/actix/auth.rs` 的 `AuthTransform` 是中间件工厂，`new` 时只接收 `AuthKeys` 与一个白名单；`new_transform` 把它变成 `AuthMiddleware`，把下游服务包起来。`call` 先做白名单判断：`is_path_whitelisted` 用 `req.match_pattern()` 取出已匹配的路由模式，与白名单条目按 `PathMode::Exact` 或 `Prefix` 匹配；命中就直接调 `service.call(req)`，连取凭据都不做。这类白名单包括健康检查与指标接口。

### 凭据从哪来

`AuthKeys::extract_key` 先读 `api-key` 头，取不到再用 `authorization` 头里的 `Bearer ` 前缀。两个都没有就直接 `Unauthorized`，错误文本是 “Must provide an API key or an Authorization bearer token”。之后依次尝试：`can_write`（常量时间比较 `read_write` 与 `alt_read_write`）→ 返回 `Access::full(...)`、`AuthType::ApiKey`；`can_read`（比较 `read_only`）→ 返回 `Access::full_ro(...)`；都不是则当 JWT 解析。

### JWT 解析器由密钥派生

`AuthKeys::get_jwt_parser` 只在 `service_config.jwt_rbac` 为真时才创建，密钥取非空的 `api_key` 与 `alt_api_key` 各造一个 `JwtParser`。`JwtParser::new` 固定算法 `HS256`、`validate_aud = false`、`leeway = 30` 秒、`required_spec_claims` 置空（所以 `exp` 可不带）。`decode` 把 `ExpiredSignature` 与 `InvalidSignature` 映射为 `AuthError::Forbidden`，其他解析错误返回 `None` 继续试另一个解析器；成功后还会 `claims.validate()`，失败给出 `Unauthorized`。

### 权限模型的核心是 Access 枚举

在 `lib/storage/src/rbac/mod.rs` 里，`Access` 要么是全局的 `GlobalAccessMode::Read`（`r`）或 `GlobalAccessMode::Manage`（`m`），要么是集合级列表 `CollectionAccessList`，每项包含集合名与 `CollectionAccessMode`（`r` 只读、`rw` 读写、`prw` 点读写）。`AccessRequirements` 是三个布尔位：`write`、`manage`、`extras`，处理器按操作要求组合它们。全局 `Read` 遇到 `write` 或 `manage` 直接 `forbidden`；全局 `Manage` 则全过（这时 `extras` 被忽略）。

### 每个处理器自己声明需要什么

`actix/api/collections_api.rs` 的写处理器没有显式权限判断，但 `submit_collection_meta_op` 开头调用 `auth.check_collection_meta_operation(&operation)`，而 `ops_checks.rs` 中建集、改集、删集、改别名、分片与副本操作一律要求 `AccessRequirements::new().manage()`——也就是全局 Manage；payload 索引与命名向量的增删则只要对指定集合 `write().extras()`。读接口如 `get_collection` 不写任何权限检查，只要求有一个 `Auth` 可供 `toc(&auth, &pass)` 使用。快照路径在 `do_create_full_snapshot` 里先 `check_global_access(AccessRequirements::new().manage())`，`do_delete_full_snapshot` 同样用 `manage()`。

### Auth 上下文与票据

一旦认证成功，`AuthMiddleware` 用 `Auth::new(access, subject, remote, auth_type, tracing_id).with_api(req.path())` 构造每个请求的 `Auth`，并把 `inference_token` 放进扩展。`Auth` 不只是权限枚举的包装，它携带 `auth_type`（`ApiKey / Jwt / None / Internal`）、`tracing_id`（来自请求头）与 `api`（路径或 gRPC 方法名），这些字段正是审计事件的内容来源。`auth.rs` 的 `ActixAuth` 提取器从请求扩展里取它；没有鉴权中间件时回落为一个 full Access 的默认 `Auth`（注释写明“未配置 API key 时所有请求默认全权”）。

### 审计是权限检查的副产物

`lib/storage/src/rbac/auth.rs` 的 `check_global_access` 与 `check_collection_access` 都包了一层：先调底层 `self.access.check_*`，再调 `emit_audit(method, Option<collection>, &result)`。如果审计未启用或 `auth_type == Internal`（集群内部请求不记审计），直接返回；否则按 `Ok` 记 `AuditResult::Ok`、`Err` 记 `Denied`，把错误文本写明，`api` 是否写入由 `audit_log_api()` 决定。这就是本页标题里“审计”的来源——它跟着权限判定走，不是独立的采样管道。

### 被拒在鉴权阶段也记审计

`log_denied_auth` 在中间件里处理 `Err` 时调用：审计开启时写一条 `AuditResult::Denied`、`auth_type: None` 的事件，带 `api` 路径、`remote` 地址、`tracing_id` 与错误文本。也就是说认证失败与授权失败都会留下痕迹，只是前者没有 subject。

### 审计配置的形态

`AuditConfig` 有 `enabled`、`dir`（默认 `./storage/audit`）、`rotation`（`Daily` / `Hourly`）、`max_log_files`（默认 7）、`trust_forwarded_headers`（是否用 `X-Forwarded-For` 记录客户端地址，默认关闭）、`log_api`（默认真）、`output`（`File / Stdout / Stderr / FileAndStdout / FileAndStderr`）。`init_audit_logger` 返回 `Option<AuditGuard>`，由它管理全局 logger 生命周期。审计事件可以查询：REST 的 `POST /audit/logs` 处理器在 `audit_api.rs` 里先 `check_global_access(AccessRequirements::new().manage(), "get_audit_logs")`，再要求审计配置存在且 `enabled`，最后经 `fetch_cluster_audit_logs` 汇总各节点条目。

## 数据结构长什么样

`Access` 是磁盘无状态、每请求重建的：`Global(GlobalAccessMode)` 或 `Collection(CollectionAccessList)`。`GlobalAccessMode` 只有两个值，序列化成 `r` 与 `m`；`CollectionAccessMode` 有三个，序列化成 `r`、`rw`、`prw`。`CollectionAccess` 含 `collection: String` 与 `access`，`payload` 字段自 1.15 起废弃并在校验中拒绝非空值。`AccessRequirements { write, manage, extras: bool }` 是判定要求的载体，`new().write().extras()` 这样的链式构造在源码里到处可见。

`Auth` 是请求级上下文：`access`、`subject`、`remote`、`auth_type`、`tracing_id`、`api`。`AuthType` 四值 `Jwt / ApiKey / None / Internal`。`AuthKeys` 保存 `read_write`、`alt_read_write`、`read_only` 三个可选字符串与两个 `JwtParser`，外加一个 `Arc<TableOfContent>` 用于 JWT 的 `value_exists` 有状态校验。`Claims` 含 `sub`、`exp`、`access`（缺省时 `default_access()` 给 `Access::full`）、`value_exists`、`subject`。`AuditEvent` 含 `timestamp`、`method`、`api`、`auth_type`、`subject`、`remote`、`collection`、`tracing_id`、`result`（`Ok` 或 `Denied`）与 `error`；这些字段各自可为空，按 `skip_serializing_if` 省略。

把这些结构按生命周期排一遍：`AuthKeys` 与两个 `JwtParser` 在启动时由 `ServiceConfig` 构造一次，是长期存在的只读配置，被中间件以 `Arc` 克隆给每个请求；`Access`、`Auth`、`Claims` 是每个请求临时生成的，`Auth` 随请求进入处理器、随请求结束丢弃；`AuditEvent` 是一次判定产出的记录，被 `audit_log` 交给全局 logger 追加到输出。`AccessRequirements` 不随请求存活，它写在每个处理器的调用点里，作为“这个操作用什么权限矩阵判定”的静态声明。`CollectionMultipass` 与 `CollectionPass` 是判定成功后的凭证：前者是单元结构体，表示全局通行；后者携带一个借用的集合名 `Cow<str>`；它们由 `check_*_access` 返回，被 `dispatcher.toc(&auth, &pass)` 这样的调用消费，正是这两张票据把“认证结果”和“后续查询/写入”串起来。这也解释了为什么 `Dispatcher::toc` 签名要求同时给出 `&Auth` 与 `&VerificationPass`：没有经过鉴权的调用方拿不到可用的上下文。

还要留意 `Access` 的序列化形态可以直接出现在 JWT 的 `access` 字段里：`GlobalAccessMode` 写成 `r` 或 `m`，集合级写成 `r`/`rw`/`prw` 的列表，这与 REST 与 gRPC 的配置文本一致。`Admin` 并不是一个独立的枚举值：全局 `Manage` 就是管理档，集合级 `rw` 只是“对该集合读写”，两者不能互换。`AuditResult` 只有两种取值，`Ok` 与 `Denied`，序列化为小写字符串；`AuditEvent` 的 `error` 只在拒绝时出现，因为成功路径传的是 `None`。

再看 `AuthKeys` 的字段布局：`read_write`、`alt_read_write`、`read_only` 三个 `Option<String>` 与两个 `Option<JwtParser>`，最后是 `Arc<TableOfContent>`。配置里某些 key 为空字符串时按“未设置”处理（`try_create` 先做 `filter(|k| !k.is_empty())`），三者全空则 `AuthKeys::try_create` 返回 `None`，中间件根本不会被安装。`AuthError` 的三个变体与 HTTP 响应的对应关系也定型在这套结构里：`Unauthorized` 对应 401、`Forbidden` 对应 403、`StorageError` 沿用统一错误响应。`AuditOutput` 是枚举，五个取值决定 `writes_file()` 是否为真，进而决定是否需要对文件输出做轮转与保留上限的维护；`AuditRotation` 仅有 `Daily` 与 `Hourly` 两种。把这些放在一起看，本模块的数据结构其实只有两类：一类是启动时读一次、此后只读的配置结构（`ServiceConfig`、`AuthKeys`、`AuditConfig`），另一类是每个请求临时生成、随请求销毁的判定结构（`Auth`、`Claims`、`AccessRequirements` 的实例、审计事件）。二者之间靠 `Arc<TableOfContent>` 与全局审计 logger 两个共享句柄相连，没有额外的中间状态层。

## 怎么实现的

### 一条请求从入口到 Auth

`src/actix/mod.rs` 装配 `App` 时，把 `AuthTransform::new(auth_keys.clone(), api_key_whitelist.clone())` 用 `ConditionEx` 包起来，只有 `auth_keys` 是 `Some` 才装上——也就是配置里 `api_key`、`alt_api_key`、`read_only_api_key` 任一非空时。中间件 `call` 里还计算 `remote`：`audit_trust_forwarded_headers()` 为真且带转发头时取 `X-Forwarded-For`，否则取 `req.peer_addr()` 的 IP。

### 鉴权失败时如何应答

`validate_request` 返回 `Err(e)` 时，中间件先 `log_denied_auth(req.path(), remote, tracing_id, &e)`，再按变体匹配应答：`AuthError::Unauthorized` → `HttpResponse::Unauthorized`（401），`AuthError::Forbidden` → 403，`AuthError::StorageError` → 转成标准错误响应。函数直接返回这个响应，下游处理器没有被调用。

### 成功之后为什么还要业务检查

认证只说明“你有某个 Access”。真正决定能不能做某件事的是处理器自己：`do_create_snapshot` 要求集合级 `write().extras()`，`do_update_collection_cluster` 要求 `write().manage().extras()` 且分布式模式，`get_audit_logs` 与 `do_create_full_snapshot` 要求全局 `manage()`。所以“读写 key 能覆盖所有事”是错的：快照删除、集群改写、审计读取都需要管理级，JWT 的集合级 `rw` 只能管自己那一个集合的写。

### 授权失败后的审计写什么

`Auth::emit_audit` 里 `Ok` → `(AuditResult::Ok, None)`，`Err` → `(AuditResult::Denied, Some(e.to_string()))`。审计条目还带入 `method`（调用方传入的内部操作名，如 `create_snapshot`）、`collection`、`auth_type`、`subject`、`remote`、`tracing_id` 与时间戳。因此审计日志回答的不仅是“谁调了接口”，还有“这次权限判定本身是否通过”。

### 常量时间比较与两个 key 的分类

`can_read` 与 `can_write` 都调用 `ct_eq`（`src/common/strings.rs`），避免按字节比较的时序侧信道。`alt_read_write` 是备用读写 key，两者等价都授予 `Access::full`；`read_only` 只进 `can_read`。JWT 的两个解析器分别用主、备用读写 key 作密钥，所以用备用 key 签发的 JWT 也能被接受。

### 有状态校验 value_exists

`Claims.value_exists` 若存在，中间件会在签发 `Auth` 前用调用方的 routing token 做一次 `scroll` 查询，限 1 条、不带 payload 与向量；查不到点返回 `Unauthorized`，集合不存在返回 `Forbidden`。这一步也是以内部 `Auth::new_internal(Access::full(...))` 身份调用 ToC 的，注释特意说明“访问检查不计入请求归因”。

### 为什么 gRPC 拒绝内网 key

`src/common/auth/mod.rs` 的 `validate_internal_request` 只接受 `can_write` 的 key，明确拒绝只读 key 与任何 JWT——理由写在注释里：内部 P2P API 承载共识与分片流量，`Raft` 等服务不逐请求检查 `Access`，所以只能靠凭据本身把关。这是一个容易被忽略的安全边界：即使 JWT 有全局 manage，也不能访问内部接口。

### 白名单按路由模式而不是原始路径匹配

`is_path_whitelisted` 若 `match_pattern()` 返回 `None`（未匹配任何路由）直接返回 `false`，不会白名单。匹配对象是路由模板而非 `req.path()`，所以白名单条目必须写模式串。`PathMode::Prefix` 以 `starts_with` 判断，`Exact` 则要求完全相等。

### ActixAccessManage 把判定提前到提取阶段

`ActixAccessManage` 的 `FromRequest` 同步执行 `check_global_access(manage)`，失败立即返回 `HttpError`。它的注释解释：把它放在 handler 签名的第一个参数位置，Actix 按声明顺序轮询提取器，在读取任何可能落磁盘的 multipart 请求体之前就完成拒绝，避免只读 key 通过上传快照耗尽磁盘（GHSA-3v92-w72v-j994）。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-auth-middleware-flow" data-kind="flow-chart" data-title="请求过鉴权中间件：放行与拦截的分叉"></figure>

同一次权限判定在中间件与业务层各发生一次：请求先被赋予一个 `Auth`（它的 `access` 来自 key 或 JWT claim），然后处理器拿这个 `Auth` 调 `auth.check_global_access(AccessRequirements::new().manage(), ...)`。通过后 `Auth` 被消费进 `toc` 查询或 `submit_collection_meta_op`，返回结果；拒绝时 `Auth` 不会进入任何写入路径，点或集合都不变，只多一条审计事件。换言之，权限判定的“结果”是一条 `AuditEvent`（成功或拒绝），它的数据变化是追加到内存队列、由审计 logger 交给预设输出（文件按日或按小时轮转，或 stdout/stderr）；它不会改变被拒绝操作本来要写入的集合。同一个 JWT 在 `exp` 到期前后对同一请求的结果不同：认证成功时 `Auth` 被注入、处理器继续；过期后 `decode` 失败得到 403，`Auth` 不会生成，请求在中间件处结束。如果过期是发生在 JWT 的 `exp` 上，它不会“降级为只读继续执行”，这一点可从 `JwtParser::decode` 把 `ExpiredSignature` 直接映射为 `Forbidden` 看出。

把成功路径完整写一遍：请求带到中间件时还没有 `Auth`，扩展里也没有 `inference_token`。凭据校验通过后，中间件构造 `Auth` 写进扩展，同时写入 `InferenceToken`；处理器调用 `ActixAuth` 提取器取回它，用 `auth.check_global_access(required, method)` 做判定；若通过，`AccessRequirements` 被满足、返回通行证，处理器继续执行真正的读或写；若失败，错误向上返回变成 403 响应，操作的核心逻辑不执行。每一次这样的判定调用都会向审计 logger 投递一个 `AuditEvent`：成功记 `Ok`、拒绝记 `Denied` 并带上错误文本。审计本身不改写集合、点或配置，它只是把“谁、何时、用何种认证方式、对哪个集合、做什么、结果如何”追加到输出；开启 `log_api` 时还附带 REST 路径或 gRPC 方法名，开启 `trust_forwarded_headers` 时远程地址取请求头而不是连接对端。被拒绝的认证在中间件里走的是另一条记录路径 `log_denied_auth`，同样写成 `Denied`，但认证类型记 `None`、没有主体，因为没有凭据被确认。若某个权限判定发生在 `value_exists` 校验里，它以内部身份执行、不计入本次请求归因，也不会污染用户的审计记录。

## 关键取舍

把认证放在中间件、授权放在处理器，是让每个操作能精确表述自己需要的权限（集合快照要 `write().extras()`，集合创建要全局 `manage()`），代价是权限逻辑分散在每个处理器里，新增操作若忘了调用检查就可能缺一道闸。源码用 `check_collection_meta_operation` 这类集中入口缓和了这一问题，但读路径确实没有统一权限声明。

JWT 采用 HS256 + 服务端 key 作密钥，不需要额外公钥分发；代价是签发方必须拿到 read_write key，且 `Validation` 不校验 audience、`exp` 可选，等于把有效期控制交给签发方。`leeway = 30` 秒是时钟偏差折中。

审计耦合在 `Auth` 的判定方法里，好处是不会漏记“判定”本身、无需在每个操作里再写一次；代价是只记录权限判定点，不记录业务执行结果（写入成功或失败），且集群内部请求（`Internal`）明确不记。

## 边界与常见误解

<figure class="wiki-viz" data-viz="qdrant-auth-permission-matrix" data-kind="matrix-grid" data-title="权限档位与可执行操作的对照矩阵"></figure>

- 没有配置任何 API key 时中间件不装上，`ActixAuth` 返回默认的 full Access——鉴权是显式开启的，不是默认收紧。
- 读写 key 不等于管理员：它拿到的是 `Access::full`（全局 Manage），但 JWT 里集合级 `rw` 对 payload 索引、命名向量、集合快照还需要 `extras`，对集群与全量快照更是直接不够。
- 过期 JWT 得到的是 403（`Forbidden`），不是降级只读；`exp` 是可选 claim，缺失就不做到期检查。
- 令牌被启用的时机取决于 `jwt_rbac` 配置；未开启时 token 只走 API key 比较，不会当 JWT 解析。
- `value_exists` 存在时每次请求都会额外查一次点，属于有状态校验，失败返回 401 或 403。
- 被拒的认证也会写审计（`log_denied_auth`），但 `auth_type` 记为 `None`、没有 subject；而权限判定失败则由 `Auth::emit_audit` 带完整上下文记录。
- 白名单按匹配到的路由模式比较而非原始路径字符串；`is_path_whitelisted` 在 `match_pattern()` 无法取得时返回 false，不会默认放行。
- “审计”只覆盖权限判定这一次判断，不是操作结果审计：写入成功后的业务结果、被拒请求的后续执行都不会单独记事件；要确认某次写入是否生效，应查集合状态而非只看审计里有没有 `Ok`。

<figure class="wiki-viz" data-viz="qdrant-auth-jwt-expiry-state" data-kind="state-diff" data-title="令牌有效期前后同一请求的结果"></figure>

## 源码落点

中间件在 `src/actix/auth.rs`（`AuthTransform`、`AuthMiddleware`、`ActixAuth`、`ActixAccessManage`）；凭据与 JWT 在 `src/common/auth/mod.rs`（`AuthKeys`、`validate_request`、`log_denied_auth`）与 `jwt_parser.rs`（`JwtParser`）、`claims.rs`（`Claims`）；权限模型在 `lib/storage/src/rbac/mod.rs`（`Access`、`AccessRequirements`、`GlobalAccessMode`、`CollectionAccessMode`）与 `rbac/auth.rs`（`Auth`、`emit_audit`）、`rbac/ops_checks.rs`（`check_collection_meta_operation`）；审计配置与事件在 `lib/storage/src/audit.rs`，查询入口在 `src/actix/api/audit_api.rs` 的 `get_audit_logs`；中间件装配在 `src/actix/mod.rs`。

## 参考

- [Qdrant 安全文档](https://qdrant.tech/documentation/guides/security/)：API key 等级与 JWT RBAC 的公开配置说明。
- [Qdrant 审计日志文档](https://qdrant.tech/documentation/guides/audit-log/)：`AuditConfig` 各字段与输出格式。
- [Qdrant RBAC 与受限令牌](https://qdrant.tech/documentation/guides/security/#granular-access-control-with-jwt)：全局与集合级 access 的语义。
- 本页三个图均为示意；权限判定以 `AccessRequirements` 与各处理器源码为准。

## 与主核 / AI 的关系

鉴权与审计的分层给检索主核一个可借鉴的边界：认证（凭据→权限）与授权（操作→所需权限）分开声明，前者统一拦在入口，后者随操作走，审计则挂钩在判定函数上自动产出。对 AI 代理与工具链，推论很直接：不同工具（读、写点、管集合、删快照）应绑定不同等级的凭据，而不是共用一个 root key；代理遇到 401/403 时不能简单重试，应由签发方换更合适的令牌，并注意过期 JWT 不会降级为只读；审计日志可用于复核代理工具调用是否越权。本页源码还提醒：内部接口只认读写 key，即使某个 JWT 自认全局管理员也进不去。
