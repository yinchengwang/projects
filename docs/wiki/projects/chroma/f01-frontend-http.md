---
project: chroma
feature: frontend-http
title: Frontend HTTP 路由与心跳接口
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend-core/src/routes.rs
    symbols: [SystemState, SystemMetrics, system_router, heartbeat, healthcheck, pre_flight_checks, version]
  - path: rust/api-types/src/heartbeat.rs
    symbols: [HeartbeatResponse, nanosecond_heartbeat]
  - path: rust/frontend/src/server.rs
    symbols: [FrontendServer, v1_deprecation_notice, authenticate_and_authorize, scorecard_request, SystemState]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [ServiceBasedFrontend, heartbeat, healthcheck, nanosecond_heartbeat]
  - path: rust/frontend-core/src/middleware.rs
    symbols: [default_json_content_type_middleware, always_json_errors_middleware]
  - path: rust/types/src/api_types.rs
    symbols: [HealthCheckResponse, ChecklistResponse, HeartbeatError, get_status_code]
---

# Frontend HTTP 路由与心跳接口

## 先讲个场景

你把 chroma 的 rust frontend 部到一台机器上，用 `docker run` 起容器，healthcheck 写的是 `curl -f http://localhost:8000/api/v2/heartbeat`。第一次 `curl` 回来一个 JSON：

```json
{"nanosecond heartbeat": 1765789912345678901}
```

一个十九位的整数，没有字段名能直接点出来、没有节点 ID、没有版本号。于是你在三件事上卡住了。

**第一，探针到底该打哪个路径。** 文档里写 `/api/v2/heartbeat`，可你手滑打成 `/api/v2`，居然也是 200，回来一模一样的 JSON。你以为是重定向或者兼容层，翻源码才发现这两条路由在路由表里是分别注册的，指向同一个处理函数。那为什么注册两遍？两遍之后哪一个才是"官方"的？

**第二，一个乱写的 token 也能探活。** 你把 `x-chroma-token: garbage` 塞进请求头，还是 200；反过来，你把同样的头塞进 `GET /api/v2/tenants/default_tenant/databases`，立刻 401。同一台进程、同一套 axum 栈，为什么一个要鉴权、一个不要？更奇怪的是：你在网上看到的说法普遍是"Chroma 用中间件做鉴权"，可这台服务的中间件栈里根本找不到鉴权那一层。

**第三，纳秒数末位永远是 000。** 你在浏览器控制台里 `fetch('/api/v2/heartbeat').then(r=>r.json())`，打印出来的末位一串零。你以为服务端只精确到微秒，其实服务端给的确实是纳秒——丢精度的是 JSON 到 `number` 那一步。

这三个问题指向同一个东西：**这个服务的 HTTP 面不是一个"网关"，而是一张路由表加一组"各自负责自己的横切关注点"的处理函数**。鉴权、限流、配额没有做成中间件，而是写在每一个业务 handler 的第一行；system 路由那一组 handler 干脆一行都没写。所以"心跳绕过鉴权"不是某个配置开关的结果，是"根本没人在这一层拦"。这一页要把这张路由表、这个 16 字节的响应体、这套"横切关注点写进 handler"的写法，以及它们带来的真实边界一次讲清。

## 一句话职责

`FrontendServer` 是 chroma rust 前端的 HTTP 门面：它把 `frontend_core` 提供的 6 条 system 路由（`/api/v2`、`/api/v2/heartbeat`、`/api/v2/healthcheck`、`/api/v2/pre-flight-checks`、`/api/v2/version`、`/api/v2/auth/identity`）、30 条 `/api/v2/...` 业务路由、一份 Swagger 文档和一条 `/api/v1/{*any}` 弃用兜底拼进同一个 `axum::Router`，用 `with_state` 把自身交给 handler 共享；`HeartbeatResponse` 是其中最小的响应体——只有一个 `u128` 字段，序列化成 JSON 时键名被 `serde` 改写成带空格的 `"nanosecond heartbeat"`，值是 `SystemTime::now()` 距 UNIX 纪元的纳秒数。

## 机制是什么

### 它解决什么

**一、把"服务活着"和"后端可用"分成两个接口。** 心跳只回答"这个 HTTP 进程还在处理请求"，它的实现是 `SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()`，一次系统调用，不碰 executor、不碰 log、不碰 sysdb。健康检查回答的是另一个问题：`healthcheck` 会去问 `self.executor.is_ready().await` 和 `self.log_client.is_ready()`，两个布尔都真才返回 200，否则 503。两个接口分开，探针就能分级：liveness 用心跳（后端全挂也不重启容器），readiness 用健康检查（后端没起来就从负载均衡摘掉）。如果只有一个接口，任何一次后端抖动都会触发容器重启，而重启对"后端还没起完"这件事毫无帮助。

**二、让同一组 system 路由被两个二进制共用。** 这个仓库里不止一个 HTTP 服务：`chroma-frontend` 和 `foundation-api` 都要暴露心跳、健康检查、预检、版本、身份五件事，而 `foundation-api` 根本没有 executor 和 log client。`frontend_core::routes::system_router` 用一个泛型参数 `S: SystemState` 把 handler 与后端解耦：handler 只调用 trait 上的 `heartbeat()`、`healthcheck()`、`max_batch_size()`、`version()`、`auth()`、`system_metrics()` 六个方法，谁实现 trait 谁就能挂这组路由。`foundation-api` 的实现里 `max_batch_size` 直接返回常量 `STUB_MAX_BATCH_SIZE`，`healthcheck` 直接返回两个 `true`，注释写着"没有后端可探测，报 ready 让存活与就绪行为跟以前的硬编码一致"。同一份路由代码，两种后端，零分叉。

**三、让退役的 v1 显式返回"没了"，而不是"找不到"。** `/api/v1/{*any}` 这一条把 GET、PUT、PATCH、DELETE、HEAD、OPTIONS 六个方法全挂到 `v1_deprecation_notice` 上，后者返回 `StatusCode::GONE`（410）和 `ErrorResponse { error: "Unimplemented", message: "The v1 API is deprecated. Please use /v2 apis" }`。410 和 404 的区别是运维可读性：404 意味着"你打错了"，410 意味着"这个接口曾经存在、被我们拿掉了"。对迁移期的老客户端，这个区别省掉一整轮排查。

### 它不解决什么

**不做鉴权、不做限流、不做配额。** 这三件事在本服务里确实存在——`FrontendServer` 持有 `auth: Arc<dyn AuthenticateAndAuthorize>`、`scorecard: Arc<Scorecard<'static>>`、`quota_enforcer: Arc<dyn QuotaEnforcer>` 三个字段——但它们全部由业务 handler 显式调用。system 路由的 handler 一个都没调用。所以心跳的 HTTP 200 只证明"进程能读时钟"，不证明"这个 token 有效"，也不证明"这个租户还有配额"。

**不携带任何节点身份。** 响应体只有时间戳。没有节点 ID、没有实例名、没有版本号。所谓"前端据此发现节点"，指的是探针侧的拓扑（哪个地址回了 200），不是这个接口带出来的信息。想拿版本要打 `/api/v2/version`，想拿租户身份要打 `/api/v2/auth/identity`。

**不反映真实构建版本。** `SystemState::version` 在 `FrontendServer` 上的实现是 `"1.0.0".to_string()`，上方留着一句 TODO，说"暂时硬编码"。`/api/v2/version` 因此永远返回 `"1.0.0"`，与 `Cargo.toml` 里的版本无关。想确认部署的是哪个 commit，这个接口帮不上。

**不管请求体。** 心跳是 GET，没有 body；但整张路由表上挂了一层 `DefaultBodyLimit::max(max_payload_size_bytes)`，默认 40 MB（`default_max_payload_size_bytes` 返回 `40 * 1024 * 1024`）。这层是给 `add`/`upsert`/`search` 那些 POST 用的，对心跳只是一层无害的旁路。

### 上下游是谁

- **上游**：`frontend_service_entrypoint` 从 `CONFIG_PATH` 环境变量（或默认的 `sample_configs/distributed.yaml`）读 `FrontendServerConfig`，构造 `System` 与 `Registry`，装配出 `Frontend`（即 `ServiceBasedFrontend`）再交给 `FrontendServer::run`。`auth` 与 `quota_enforcer` 是函数参数注入的，`main` 里传的是 `Arc::new(())` 的两个空实现。
- **下游**：`heartbeat` handler 调到 `FrontendServer::heartbeat`，再调到 `ServiceBasedFrontend::heartbeat`，最后落到 `std::time::SystemTime`。`healthcheck` 往下会打 executor 与 log client 两个后端。
- **邻居**：`frontend_core::middleware` 提供两层 JSON 相关中间件；`chroma_tracing::add_tracing_middleware` 提供 trace id 与 span 两层；`frontend_core::ac::AdmissionControlledService` 在配置打开时套在最外层做准入控制。

## 数据结构长什么样

### HeartbeatResponse：16 字节和一个带空格的键

整个结构体的定义只有九行：

```rust
pub struct HeartbeatResponse {
    #[serde(rename = "nanosecond heartbeat")]
    #[cfg_attr(feature = "utoipa", schema(rename = "nanosecond heartbeat"))]
    pub nanosecond_heartbeat: u128,
}
```

三件事值得单独记：

第一，字段类型是 `u128`，内存宽度 16 字节，没有对齐填充——一个字段的结构体不存在字段间 padding。选 `u128` 而不是 `u64` 的理由很直接：`u64` 的纳秒只能表示到 2554 年，而 `u128` 表示的纳秒上限远超任何工程需要；同时纳秒数在 2026 年前后已经是 1.79×10^18 量级，`u64` 虽然装得下（上限 1.8×10^19），但再过一个数量级就会溢出，用 `u128` 把这个隐患一次性消掉。

第二，JSON 键名不是字段名。`#[serde(rename = "nanosecond heartbeat")]` 让序列化输出的键变成带空格的 `"nanosecond heartbeat"`。这个改写有历史原因——Python 版 chroma 的接口一直这么拼——代价是所有客户端都不能用点号取值：TypeScript 里必须写 `resp["nanosecond heartbeat"]`，Python 里必须写 `resp["nanosecond heartbeat"]`，`resp.nanosecond_heartbeat` 永远拿到 `undefined`。两个官方客户端的生成代码里也都是带空格的键（`clients/new-js/packages/chromadb/src/api/types.gen.ts` 的 `HeartbeatResponse` 与 `clients/js/packages/chromadb-core/src/generated/models.ts` 同名类型，字段声明都是 `'nanosecond heartbeat': number`）。

第三，`utoipa` 那一行是给 OpenAPI schema 用的。没有 `feature = "utoipa"` 时整行被裁掉，所以这个结构体在不需要文档的构建里是纯粹的 serde 类型。两份 rename 必须同时写，否则 OpenAPI 里字段名与真实 JSON 名会不一致。

### 三个 System 响应体的字段对照

system 那 6 条路由里，有 4 条返回结构化 JSON，字段规模都极小：

| 响应类型 | 字段 | Rust 类型 | 内存宽度 | JSON 键名 |
|---|---|---|---|---|
| `HeartbeatResponse` | `nanosecond_heartbeat` | `u128` | 16 | `nanosecond heartbeat`（被 rename） |
| `HealthCheckResponse` | `is_executor_ready` | `bool` | 1 | 同字段名 |
| `HealthCheckResponse` | `is_log_client_ready` | `bool` | 1 | 同字段名 |
| `ChecklistResponse` | `max_batch_size` | `u32` | 4 | 同字段名 |
| `ChecklistResponse` | `supports_base64_encoding` | `bool` | 1 | 同字段名 |

`version` 返回的是裸的 `Json<String>`，不是结构体；`get_user_identity` 返回 `GetUserIdentityResponse`（`user_id`、`tenant`、`databases` 三个字段），它是 system 路由里**唯一**一条会真正走鉴权的。

`HealthCheckResponse` 还带一个方法 `get_status_code()`：两个布尔都真返回 `tonic::Code::Ok`，否则 `tonic::Code::Unavailable`。handler 再把它映射成 HTTP 状态码——`Code::Ok` → 200，其余 → 503。这里用 gRPC 的状态枚举做中间层看起来绕，但它让 `frontend` 与 `worker` 两侧可以共用同一套"就绪"语义。

<figure class="wiki-viz" data-viz="chroma-heartbeat-response-layout" data-kind="struct-layout" data-title="三个 System 响应体的字段构成：u128 的 16 字节、两个 bool 的 2 字节，以及被 serde 改写成带空格键名的那个字段"></figure>

### FrontendServer：with_state 交出去的那一份

`Router` 的共享状态就是 `FrontendServer` 本身，`#[derive(Clone)]`，八个字段：

| 字段 | 类型 | 作用 |
|---|---|---|
| `config` | `FrontendServerConfig` | 端口、监听地址、body 上限、熔断配置、CORS 白名单 |
| `frontend` | `Frontend`（即 `ServiceBasedFrontend`） | 真正与后端打交道的执行门面 |
| `scorecard_enabled` | `Arc<AtomicBool>` | 运行期可翻转的限流开关 |
| `scorecard` | `Arc<Scorecard<'static>>` | 按 tag 计数的限流器，容量 128 |
| `metrics` | `Arc<Metrics>` | 每个路由一个 OTel 计数器，外加 `SystemMetrics` |
| `auth` | `Arc<dyn AuthenticateAndAuthorize>` | 鉴权与授权的 trait 对象 |
| `quota_enforcer` | `Arc<dyn QuotaEnforcer>` | 配额执行器 |
| `system` | `System` | 关闭时用来 `stop()` 并 `join()` 的执行器集合 |

`with_state(self)` 意味着每个 handler 的第一个参数都是 `State<FrontendServer>`——注意签名里写的是 `State(mut server)`，`mut` 是因为 handler 内部会往 `server.metrics` 里那批 `Counter<u64>` 加一，并对 `server.frontend` 做可变调用。这也是为什么 `Frontend` 的所有方法签名里都带 `&mut self`：状态是按请求克隆一份进来的，`Clone` 的成本主要是那几个 `Arc` 的引用计数加一。

`Scorecard::new(&(), rules, 128.try_into().unwrap())` 里的 128 有一条注释解释：假设静态上不会部署超过 128 线程的前端机器。容量是线程数上限，不是请求数上限——每线程一个 ticket 池。

### 泛型 SystemState：handler 与后端之间的窄接口

`system_router` 的签名是 `pub fn system_router<S: SystemState>() -> Router<S>`，六个 handler 全是泛型函数 `heartbeat<S: SystemState>` 之类。trait 只有六个方法，且都是"取一个值"或"取一个引用"：

```rust
pub trait SystemState: Clone + Send + Sync + 'static {
    async fn healthcheck(&self) -> HealthCheckResponse;
    async fn heartbeat(&self) -> Result<HeartbeatResponse, ServerError>;
    fn max_batch_size(&self) -> u32;
    fn version(&self) -> String;
    fn auth(&self) -> &dyn AuthenticateAndAuthorize;
    fn system_metrics(&self) -> &SystemMetrics;
}
```

这个形状的关键是**没有把 `FrontendServer` 写进 trait**。`frontend_core` 因此不需要知道 `Frontend`、`QuotaEnforcer`、`SysDb` 这些具体类型的存在，`foundation-api` 才能拿自己的 `FoundationApiServer` 去填这个坑。代价是 handler 拿不到 `State` 之外的东西——比如 `heartbeat` 拿不到 `headers`，因为它压根不需要。

## 怎么实现的

### 第一步：入口不是 main，是 frontend_service_entrypoint

`rust/frontend/src/bin/frontend_service.rs` 的 `main` 只做一件事：建一个多线程 tokio runtime，线程名 `chroma-frontend`，栈大小取 `thread_stack_size_bytes()`，然后 `block_on(frontend_service_entrypoint(...))`。两个 `Arc::new(())` 分别是 auth 与 quota 的填充实现，第三个参数 `true` 表示初始化 OpenTelemetry。

`frontend_service_entrypoint` 读 `CONFIG_PATH_ENV_VAR`，读不到就用 `FrontendServerConfig::load()`（默认 `sample_configs/distributed.yaml`）。再往下 `frontend_service_entrypoint_with_config` 建 `System::new()` 与 `Registry::new()`，最后到 `frontend_service_entrypoint_with_config_system_registry`——那里会把 `persist_path` 与 `sqlite_filename` 拼成 sqlite 路径塞进配置，构造 `ServiceBasedFrontend`，然后调 `FrontendServer::run(None)`。

### 第二步：先挂 v1 兜底，再 merge system_router

`FrontendServer::run` 里的路由拼装顺序是有含义的：

```rust
let app = Router::new()
    .route("/api/v1/{*any}", get(v1_deprecation_notice).put(...).patch(...).delete(...).head(...).options(...))
    .merge(frontend_core::routes::system_router::<FrontendServer>())
    .route("/api/v2/reset", post(reset))
    // ... 30 条业务路由
    .merge(docs_router)
    .with_state(self)
```

先写 v1 通配，再 merge `system_router`，再一条条 `route` 业务路径，最后 merge Swagger。整条链上 `.route(...)` 出现 31 次：1 条 v1 通配加 30 条 `/api/v2/...` 业务路径；`system_router` 再贡献 6 条，Swagger 贡献 `/docs` 与 `/openapi.json`。业务路由里方法分布很不均衡：`post` 占绝对多数（写入类端点全是 POST），`get` 次之，`put` 只有 `update_collection` 一条，`patch` 只有 `update_tenant` 一条，`delete` 有 `delete_database` 与 `delete_collection` 两条。

`/api/v1/{*any}` 用的是 axum 的通配语法：花括号里带 `*` 表示"吃掉剩余全部路径段"。它和 `/api/v2/...` 在匹配上不冲突，因为前缀在第一个路径段就分开了。

### 第三步：system_router 用泛型参数接后端

```rust
pub fn system_router<S: SystemState>() -> Router<S> {
    Router::new()
        .route("/api/v2", get(heartbeat::<S>))
        .route("/api/v2/healthcheck", get(healthcheck::<S>))
        .route("/api/v2/heartbeat", get(heartbeat::<S>))
        .route("/api/v2/pre-flight-checks", get(pre_flight_checks::<S>))
        .route("/api/v2/version", get(version::<S>))
        .route("/api/v2/auth/identity", get(get_user_identity::<S>))
}
```

第一条与第三条指向同一个 `heartbeat::<S>`，这就是"打 `/api/v2` 也能探活"的全部原因——不是重定向，是两条独立注册的路由指向同一个处理函数。源码没有注释解释为什么留两条，一个合理的推断是老客户端曾经打根路径，后来规范到 `/api/v2/heartbeat`，为了不破坏存量探针就两条都留着。**要判断哪个是官方入口，看 OpenAPI**：`ApiDoc` 的 `paths(...)` 里列的是 `frontend_core::routes::heartbeat`，而它的 `utoipa::path` 标注写的是 `path = "/api/v2/heartbeat"`，所以文档里只有这一条。

### 第四步：heartbeat handler 只做三件事

```rust
pub async fn heartbeat<S: SystemState>(
    State(server): State<S>,
) -> Result<Json<HeartbeatResponse>, ServerError> {
    server.system_metrics().heartbeat.add(1, &[]);
    Ok(Json(server.heartbeat().await?))
}
```

数一数：**计数器加一、取时间戳、包成 JSON 返回**。没有 `HeaderMap` 参数，所以从类型上就拿不到请求头——这不是"忘了鉴权"，是编译器层面就没有给你 headers。对比同文件的 `get_user_identity`，它第一个参数就是 `headers: HeaderMap`，然后调 `server.auth().get_user_identity(&headers)`。

`server.heartbeat()` 落到 `ServiceBasedFrontend::heartbeat`：

```rust
pub async fn heartbeat(&self) -> Result<HeartbeatResponse, HeartbeatError> {
    Ok(HeartbeatResponse {
        nanosecond_heartbeat: SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos(),
    })
}
```

`duration_since(UNIX_EPOCH)` 在系统时钟早于 1970 年时返回 `Err(SystemTimeError)`，`?` 把它转成 `HeartbeatError::CouldNotGetTime(String)`（`From<SystemTimeError>` 是手写的），错误码 `ErrorCodes::Internal`，最后由 `ServerError` 的 `IntoResponse` 渲染成 500 加 `ErrorResponse`。也就是说**心跳唯一可能的失败原因是系统时钟被拨到 1970 年之前**——容器里时钟一跳，探针就开始报 500。

`in_memory_frontend` 那份实现直接返回 `nanosecond_heartbeat: 0`，用于测试。

### 第五步：四层 layer 里没有一层是鉴权

`with_state` 之后连续叠了四层：

```rust
.layer(DefaultBodyLimit::max(max_payload_size_bytes))
.layer(axum::middleware::from_fn(default_json_content_type_middleware))
.layer(axum::middleware::from_fn(always_json_errors_middleware))

let mut app = add_tracing_middleware(app);
```

`add_tracing_middleware` 里再叠两层：`SetTraceIdLayer` 与 `TraceLayer::new_for_http()`（后者用 `RequestTracing` 同时做 `MakeSpan` 与 `OnResponse`）。配置了 `cors_allow_origins` 时再加一层 `CorsLayer`。

有一处顺序容易读反：axum 的 `Router::layer` 是套在**匹配结果**外面的——请求先被路由决定交给哪个 service，再进入这串 layer，最后才到 handler（这也是未匹配请求仍会走 layer 的原因）。所以 `RequestTracing::make_span` 能从 `request.extensions()` 里读到 `MatchedPath`；如果 layer 跑在匹配之前，那里永远是 `(unknown route)`。**先匹配、后中间件、再 handler**，这是读完这段代码最该记住的一句。

**这五到六层里没有任何一层是鉴权、限流或配额。** 这是本页最值得记的一条，因为网上关于 chroma 的中文材料常写"通过中间件完成鉴权"。真实情况是：`axum::middleware::from_fn` 只出现了两次，两次都是 JSON 相关；鉴权在 `server.rs` 里是以 `AuthenticateAndAuthorize` trait 对象的形式存在于 `FrontendServer.auth` 字段，由每个业务 handler 的第一行显式调用。

`always_json_errors_middleware` 的行为也值得记清楚：它只在响应状态是 4xx/5xx **且** `content-type` 恰好是 `text/plain; charset=utf-8` 时才改写，把纯文本包成 `{"error": <ErrorCodes 名字>, "message": <原文>}`。axum 自家产生的 405、404、413 是纯文本，所以会被这层接住变成 JSON；handler 自己返回的 `ServerError` 本来就是 JSON，这层原样放过。

### 第六步：鉴权、限流、配额都写在 handler 里

三个关注点，三处显式调用，都在业务 handler 内：

```rust
server.authenticate_and_authorize(&headers, AuthzAction::CreateCollection, AuthzResource { ... }).await?;
let _guard = server.scorecard_request(&["op:create_collection", format!("tenant:{}", tenant).as_str()])?;
let _ = server.quota_enforcer.enforce(&quota_payload).await?;
```

三者顺序不完全一致：多数 handler 是"鉴权 → scorecard → 配额"，`get_database_by_id` 是"scorecard → 先查库拿名字 → 鉴权"（因为它的 `AuthzResource` 需要 database 的真实名字，而路径里只有 UUID），`get_databases_by_ids` 是"鉴权 → scorecard → 计数"。**顺序不统一意味着"未鉴权请求会不会消耗限流槽位"这件事在不同端点上答案不同**——这是个真实存在的、只能靠逐 handler 读出来的差异。

`scorecard_request` 返回一个 `ScorecardGuard`，必须绑定到 `_guard` 变量而不是 `_`——绑给 `_` 会立刻 drop，槽位当场释放，限流形同虚设。源码里所有调用点都绑成 `let _guard = ...`，说明这个坑已经被踩过。

对比之下，system 路由的六个 handler 里，`heartbeat`、`healthcheck`、`pre_flight_checks`、`version` 四个完全不做这三件事；`get_user_identity` 只做鉴权（调 `auth().get_user_identity`），不做 scorecard 与配额。

### 第七步：bind 之后把真实端口送回去

```rust
let addr = format!("{}:{}", listen_address, port);
let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
let bound_port = listener.local_addr()?.port();
if let Some(ready_tx) = ready_tx { ready_tx.send(bound_port).expect(...); }
```

`port` 与 `listen_address` 的默认值来自配置：`default_port` 返回 8000，`default_listen_address` 返回 `"0.0.0.0"`。`bind` 用 `.unwrap()`——端口被占用时进程直接 panic，不会优雅降级。`ready_tx` 的作用是让测试框架拿到真实端口：配置里写 `port: 0` 时操作系统分配临时端口，测试靠这个 channel 把端口读回来。生产路径传 `None`。

最后挂优雅关闭：

```rust
axum::serve(listener, app).with_graceful_shutdown(graceful_shutdown(system)).await.unwrap();
```

`graceful_shutdown` 在 unix 上同时等 SIGTERM 与 SIGINT，在 windows 上等 Ctrl+C，收到后 `system.stop().await` 再 `system.join().await`——先通知各组件停，再等它们真的停完，然后才让 `serve` 返回。

配置了 `circuit_breaker` 且 `enabled()` 为真时，`app` 会被包进 `AdmissionControlledService` 再交给 `axum::serve`。这个包装在**最外层**：它在 `call` 里 `admit_one()` 拿一张票，拿不到就直接返回 429 与纯文本 `"You have been rate limited."`（这行纯文本随后会被 `always_json_errors_middleware` 包成 JSON）。所以**心跳也会被准入控制拦住**——只是这一层默认关闭。

### 第八步：v1 兜底漏了 POST

`/api/v1/{*any}` 挂的方法只有 `get`、`put`、`patch`、`delete`、`head`、`options` 六个，**没有 `post`**。意味着 `POST /api/v1/collections` 不会返回 410，而是 405 Method Not Allowed。这个疏漏能从路由表直接读出来：`get(v1_deprecation_notice).put(...).patch(...).delete(...).head(...).options(...)`，六个方法里就是没有 post。

影响面不大（v1 的写入端点本来就是 POST 居多，但客户端迁移期更可能用 GET 做探测），但它说明"一条通配路由兜住整个版本前缀"这件事需要把方法列全，而 axum 没有"任意方法"的简写。

<figure class="wiki-viz" data-viz="chroma-heartbeat-request-path" data-kind="flow-chart" data-title="一次 GET /api/v2/heartbeat 从 socket 到响应的分支：几层中间件、路由匹配、handler 三行，以及那条不存在的鉴权分支"></figure>

## 一次操作里数据怎么变

拿一次 `GET /api/v2/heartbeat` 走完整条路，只看每一步产生的状态变化。起点：进程已 `bind` 在 8000 端口，`circuit_breaker` 未启用，`scorecard_enabled` 为真（但没人调它），OTel 已初始化。

| 步 | 经过什么 | 产生的状态变化 | 请求/响应形态 |
|---|---|---|---|
| 1 | TCP 连接建立，hyper 解析出 `GET /api/v2/heartbeat` | 无业务状态 | 请求行 + 头 |
| 2 | 路由匹配（先于 layer 栈） | 命中 `system_router` 的 `/api/v2/heartbeat`，`MatchedPath` 被写进 request extensions | — |
| 3 | `CorsLayer`（未配置则不存在，配了就在最外层） | 无 | — |
| 4 | `TraceLayer` + `SetTraceIdLayer` | 新建一个 span；`http.route` 从 `MatchedPath` 读得到真实路由，无 `traceparent` 头则生成新 trace id | span 上下文 |
| 5 | `always_json_errors_middleware` | 无（只改响应） | 原样放行 |
| 6 | `default_json_content_type_middleware` | 请求头若无 `content-type` 则补 `application/json` | 头被改写 |
| 7 | `DefaultBodyLimit` | 无（GET 无 body） | 原样放行 |
| 8 | `heartbeat::<FrontendServer>` | `SystemMetrics.heartbeat` 计数器 +1 | — |
| 9 | `ServiceBasedFrontend::heartbeat` | `SystemTime::now().duration_since(UNIX_EPOCH)` 取纳秒 | `u128` |
| 10 | `Json(HeartbeatResponse)` | 序列化成 `{"nanosecond heartbeat": <数字>}` | 200 + `application/json` |

三点值得留意。

**第一，只有第 8 步改了服务自身的状态，而且是单调累加。** 心跳是纯读接口：不改 sysdb、不写 log、不动 segment。第 9 步读的时钟不是服务状态，是操作系统的。所以重放同一个请求一万次，除了计数器，服务内部一个字节都没变。

**第二，第 6 步的改写方向容易搞反。** `default_json_content_type_middleware` 补的是**请求**的 `content-type`，不是响应的。它解决的是"客户端发 POST 但没写 content-type，axum 的 `Json` 提取器直接 415"这个问题。心跳是 GET，用不上这层，但它照样在栈上。

**第三，第 3 步到第 7 步都没有"拒绝"这个出口。** 这段栈里唯一可能拦住请求的是 `DefaultBodyLimit`（body 超限返回 413）和 CORS（跨域预检不通过时不放行实际请求）。注意路由匹配排在它们**前面**：匹配不上的请求不会是"401 或者 404 先判",而是先 404，layer 只在这个已命中（或明确未命中）的结果外面跑。鉴权那一步根本不在栈上，所以整条路上不存在"401 分支"。

### 同一时刻 healthcheck 走的是另一条流

把路径换成 `/api/v2/healthcheck`，第 1 到第 7 步完全一样，第 8 步换计数器，第 9 步之后就分岔了：

```rust
HealthCheckResponse {
    is_executor_ready: self.executor.is_ready().await,
    is_log_client_ready: self.log_client.is_ready(),
}
```

这里出现了真正的 `await` 等待点——`executor.is_ready()` 是个异步调用，可能要跨进程问一次。然后 `get_status_code()` 把两个布尔折成 `tonic::Code`，handler 再映射成 200 或 503。所以**心跳是恒 200 的（除非时钟坏了），健康检查是会 503 的**。探针配错这两个接口，后果完全不同：拿 healthcheck 当 liveness，后端一抖容器就被杀。

`foundation-api` 那一侧的 `healthcheck` 是 `is_executor_ready: true, is_log_client_ready: true` 两个硬编码常量，因为它没有 executor 与 log client。这也说明"健康检查"的语义由实现者定义，`SystemState` 只规定形状。

<figure class="wiki-viz" data-viz="chroma-heartbeat-bypass-sequence" data-kind="sequence-diagram" data-title="心跳请求的七个参与者，以及 auth / scorecard / quota 三条被跳过的生命线"></figure>

## 关键取舍

### 取舍一：鉴权写在 handler 里，不是中间件

**拿到的是**：每个端点的鉴权粒度可以完全不同。`create_collection` 的 `AuthzResource` 只需要路径参数；`collection_add` 需要先按 collection id 去缓存查集合实体，再拿实体属性做鉴权；`get_database_by_id` 甚至要先把数据库查出来、拿到名字、才能构造鉴权资源。这些差异用中间件表达会变成"中间件里 if 路径前缀"的地狱。

**付出的是**：① "哪些路由要鉴权"没有统一清单，只能逐个 handler 读；② 新加端点时忘了写鉴权，编译期一切正常，运行期直接开放——没有任何机制会提醒你；③ system 路由正好落在这个漏洞里，心跳天然无鉴权；④ 顺序不统一导致限流槽位的消耗时机在不同端点上不同。**用"每端点可定制的鉴权"换掉了"一张可审计的鉴权表"**。

### 取舍二：system 路由抽到 frontend-core，用泛型 trait 而不是具体类型

**拿到的是**：`chroma-frontend` 与 `foundation-api` 共用同一份 handler 代码。想改心跳的响应格式、加一个字段、改状态码，只改一处，两个二进制同时生效。

**付出的是**：`SystemState` 这个 trait 必须保持"最小公倍数"——只有六个方法，任何一方特有的能力都进不来。`foundation-api` 因此只能给 `max_batch_size` 返回一个常量和一句注释"这里没有日志后端，值是个桩"。**用"handler 能力被 trait 限死"换掉了"每个二进制写自己的一份 handler"**。当第三个二进制要挂这组路由、且需要心跳返回额外信息时，改 trait 就会同时影响已有的两个实现。

### 取舍三：心跳用 `u128` 纳秒，不是 RFC3339 字符串

**拿到的是**：响应体极小（JSON 里 19 到 20 个字符），客户端解析成整数没有时区歧义，比较两个响应的大小就是比大小。单调性检查（"这个值比上次大"）不需要解析日期。

**付出的是**：① 人类不可读，排障时要自己把 1.7e18 换算成年月日；② 越过 JSON 与 JavaScript 的 `number` 边界——`Number.MAX_SAFE_INTEGER` 是 9007199254740991（约 9.0×10^15），而 2026 年的纳秒数是 1.79×10^18，**大两个数量级**，浏览器把它读成 float64 时低位会被舍入。这就是"末位一串零"的全部原因，服务端没有丢精度，是 JS 侧丢了；③ 用了 `u128` 这个类型，而不是 `u64`，避免了 2554 年的溢出但让跨语言绑定稍微麻烦一点（有些语言的 JSON 库对超过 64 位的整数支持不完整）。**用"机器友好 + 无溢出"换掉了"人类可读 + JS 安全整数"**。

### 取舍四：v1 返回 410 而不是 404

**拿到的是**：老客户端一眼看懂"接口被拿掉了"，日志里能区分"迁移遗留调用"和"路径拼错"。而且这是一条通配路由，不用为每个 v1 端点单独写兜底。

**付出的是**：通配路由必须把方法列全，漏一个就退化成 405（POST 就这么漏了）；同时它让 `/api/v1/` 下任何不存在的路径也返回 410 而不是 404，掩盖了真实拼写错误。**用"整个版本前缀的统一话术"换掉了"逐路径的精确诊断"**。

## 边界与常见误解

**误解一：以为心跳经过鉴权，只是鉴权实现比较宽松。** 心跳的 handler 签名里没有 `HeaderMap` 参数，从类型上就拿不到请求头；`SystemState` 这条 trait 上也没有任何鉴权方法。`x-chroma-token` 写什么都返回 200，因为这个头根本没被读过。

**误解二：以为鉴权是靠中间件做的。** 全服务只有两层 `axum::middleware::from_fn`，都是 JSON 相关的（补 content-type、把纯文本错误包成 JSON）。鉴权是以 `AuthenticateAndAuthorize` trait 对象存在 `FrontendServer.auth` 里，由业务 handler 显式调用。想审计"哪条路由要鉴权"，只能逐个 handler 看有没有调 `authenticate_and_authorize`。

**误解三：以为 `/api/v2` 与 `/api/v2/heartbeat` 是重定向关系。** 两条是独立注册的路由，指向同一个 `heartbeat::<S>` 函数。没有 301，没有 Location 头。OpenAPI 里只声明了 `/api/v2/heartbeat`，所以规范入口是后者。

**误解四：以为心跳能发现集群节点。** 响应体只有一个时间戳，没有任何节点标识。所谓"发现节点"是探针侧的地址清单在起作用，不是这个接口带出来的。要拿版本得打 `/api/v2/version`（它永远返回硬编码的 `"1.0.0"`）。

**误解五：以为心跳 200 就代表能读写。** 心跳只看时钟。executor 挂了、log client 挂了、sysdb 连不上，心跳照样 200。判断"能不能干活"要用 `/api/v2/healthcheck`，它才去问 executor 与 log client。

**误解六：以为心跳不受任何限流。** `circuit_breaker.enabled()` 为真时，整个 app 会被 `AdmissionControlledService` 包一层，心跳也在里面，被拒时返回 429。不受影响的是 `scorecard` 那层限流和配额——因为 `scorecard_request` 与 `quota_enforcer.enforce` 只在业务 handler 里被调用。

**误解七：以为 v1 的所有请求都返回 410。** `/api/v1/{*any}` 只挂了 GET、PUT、PATCH、DELETE、HEAD、OPTIONS 六个方法，漏了 POST。`POST /api/v1/collections` 走的是 405，不是 410。

**误解八：以为 JSON 字段名是 `nanosecond_heartbeat`。** 被 `#[serde(rename = "nanosecond heartbeat")]` 改成了带空格的形式。`resp.nanosecond_heartbeat` 是 `undefined`，必须 `resp["nanosecond heartbeat"]`。

**误解九：以为浏览器拿到的纳秒是精确的。** 服务端给的是完整的 `u128` 纳秒，但 1.79×10^18 远超 `Number.MAX_SAFE_INTEGER`（约 9.0×10^15），float64 装不下这么多有效位，末几位会被舍入成零。要精确值只能按字符串读原始响应文本。

**误解十：以为 `/api/v2/version` 反映真实版本。** `SystemState::version` 的实现是硬编码 `"1.0.0".to_string()`，上方有 TODO 说明暂未接 Cargo 版本。

**误解十一：以为 `ScorecardGuard` 可以丢弃。** 它必须绑到具名变量（源码里统一写 `let _guard = ...`）。绑成 `_` 会立刻 drop，槽位当场归还，限流完全失效。

**误解十二：以为 `bind` 失败会优雅退出。** 端口占用时 `TcpListener::bind(addr).await.unwrap()` 直接 panic。想让进程在端口冲突时给出可读错误，得靠外层容器或 supervisor。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/bin/frontend_service.rs` | `main` | 建 tokio runtime 并调入口，注入空的 auth 与 quota 实现 |
| `rust/frontend/src/lib.rs` | `frontend_service_entrypoint` | 读 `CONFIG_PATH`，装配 `System`/`Registry`/`Frontend` |
| `rust/frontend/src/server.rs` | `FrontendServer` | 八字段共享状态，`with_state` 交出去的那一份 |
| `rust/frontend/src/server.rs` | `FrontendServer::run` | 路由表拼装、四层 layer、bind、优雅关闭 |
| `rust/frontend/src/server.rs` | `v1_deprecation_notice` | 返回 410 与 `ErrorResponse`；未挂 POST |
| `rust/frontend/src/server.rs` | `authenticate_and_authorize` | 业务 handler 里鉴权的唯一入口（非中间件） |
| `rust/frontend/src/server.rs` | `scorecard_request` | 限流入口，返回必须具名绑定的 guard |
| `rust/frontend/src/server.rs` | `SystemState` | 把 `frontend.heartbeat()` 等转发给 `system_router` |
| `rust/frontend-core/src/routes.rs` | `system_router` | 6 条 system 路由；`/api/v2` 与 `/api/v2/heartbeat` 同函数 |
| `rust/frontend-core/src/routes.rs` | `heartbeat` | 三行 handler：计数、取时间、返回 JSON |
| `rust/frontend-core/src/routes.rs` | `healthcheck` | 把 `tonic::Code` 映射成 200/503 |
| `rust/frontend-core/src/routes.rs` | `SystemState` | 六方法窄接口，两个二进制共用 |
| `rust/frontend-core/src/routes.rs` | `SystemMetrics` | 五个 OTel 计数器：healthcheck/heartbeat/pre_flight_checks/version/get_user_identity |
| `rust/api-types/src/heartbeat.rs` | `HeartbeatResponse` | 单字段 `u128`，键名被 serde 改写成带空格形式 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `heartbeat` | `SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()` |
| `rust/frontend/src/impls/service_based_frontend.rs` | `healthcheck` | 探 executor 与 log client 两个后端 |
| `rust/frontend-core/src/middleware.rs` | `always_json_errors_middleware` | 只改写 `text/plain` 的 4xx/5xx |
| `rust/frontend-core/src/middleware.rs` | `default_json_content_type_middleware` | 只补缺失的**请求** content-type |
| `rust/types/src/api_types.rs` | `HealthCheckResponse` | 两个 bool 与 `get_status_code` |
| `rust/types/src/api_types.rs` | `ChecklistResponse` | `max_batch_size` 与 `supports_base64_encoding` |
| `rust/types/src/api_types.rs` | `HeartbeatError` | `CouldNotGetTime`，错误码 `Internal` |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/frontend/src/server.rs` 的路由表与 layer 栈、`rust/frontend-core/src/routes.rs` 的 `system_router`、`rust/api-types/src/heartbeat.rs` 的响应体定义，本页所有符号的出处。
- [axum Router 文档](https://docs.rs/axum/latest/axum/struct.Router.html)：`route`、`merge`、`with_state`、`layer` 的语义，尤其是"后加的 layer 更外层"这条决定了栈顺序的规则。
- [serde 容器属性](https://serde.rs/container-attrs.html)：`#[serde(rename = "...")]` 为什么能改出带空格的 JSON 键，以及它与 `utoipa` schema rename 必须成对出现的原因。
- [Rust 标准库 SystemTime](https://doc.rust-lang.org/std/time/struct.SystemTime.html)：`duration_since` 在早于纪元的时钟上返回 `Err`，这是心跳唯一可能的失败路径。
- [MDN Number.MAX_SAFE_INTEGER](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER)：9.007199254740991×10^15 这条边界解释了为什么浏览器读到的纳秒末位会变成零。

## 与主核 / AI 的关系

主核的 HTTP/SPI 层把"策略检查"放在统一入口，chroma 把它摊在每个 handler 里。对照这一页，五条工程启示：

1. **"哪些接口要鉴权"必须是一张可审计的表，不能是"读 handler 才知道"。** chroma 的选择让每个端点能定制鉴权资源，代价是新增端点时漏写鉴权没有任何编译期或运行期提示。给 agent 生成这类服务时，应该要求它同时产出一张"路由 × 横切关注点"的矩阵，或者用一个强制的参数类型（handler 必须显式消费一个已鉴权的请求上下文）把"忘了鉴权"变成编译错误。
2. **探活接口的语义要写死：是 liveness 还是 readiness。** 心跳恒 200、健康检查会 503，两者混用会直接把"后端抖动"放大成"容器被杀"。这类语义应该在 OpenAPI 描述里明写，而不是只靠 handler 实现区分。
3. **跨语言数字契约要想清楚边界。** `u128` 纳秒在 Rust 侧没问题，过 JSON 到 JavaScript 就丢精度。凡是超过 2^53 的整数，要么序列化成字符串，要么在文档里写清"这个值不可在 JS 里精确表示"。agent 生成 API 类型时应该主动检查这条。
4. **中间件的顺序是行为的一部分。** `always_json_errors_middleware` 只认 `text/plain; charset=utf-8`，`TraceLayer` 从 `MatchedPath` 取路由名——这两个前提都依赖它们在栈里的相对位置。把层序当实现细节随意调整，会得到"错误不是 JSON"或"span 里路由名是 unknown"这类难查的病。
5. **共享路由用"窄 trait"抽出来是划算的，但要留好扩展口。** `SystemState` 六个方法让两个二进制共用一份 handler，代价是任何一方特有的能力都进不来，只能用常量桩顶着。抽 trait 时应该同时想清楚"第三次复用时会缺什么"。
