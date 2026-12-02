---
project: chroma
feature: frontend-api
title: Frontend HTTP API 服务
page_type: feature
schema_version: 1
refs:
  - path: rust/frontend/src/lib.rs
    symbols: [FrontendServer, Frontend, FrontendConfig, ScorecardRule]
  - path: rust/frontend/src/server.rs
    symbols: [FrontendServer, Frontend, service, create_collection, collection_add]
---
## 一句话职责

以 axum 暴露 `/api/v2` REST 接口，在转发到执行层之前完成鉴权、准入、计量与配额检查。

## 机制是什么

**Frontend 是 Chroma 的 HTTP 门面，它把「用户可见的对象层级」映射成路由。** `rust/frontend/src/lib.rs` 第 29 行 `pub use impls::Frontend`，第 26 行 `use server::FrontendServer`，第 28 行 `pub use config::{FrontendConfig, ScorecardRule}`；入口 `frontend_service_entrypoint` 从 `CONFIG_PATH` 加载 `FrontendServerConfig`，并注入 `auth: Arc<dyn AuthenticateAndAuthorize>` 与 `quota_enforcer: Arc<dyn QuotaEnforcer>`。

**对象层级直接写在 URL 里。** `FrontendServer::run` 用 axum `Router::new()` 挂出 `/api/v2/tenants`、`/api/v2/tenants/{tenant}/databases`、`.../collections`、`.../collections/{collection_id}/add|get|query|upsert|update|delete|count` 等路由。v1 路由统一由 `v1_deprecation_notice` 处理——**这不是兼容实现，而是一个显式的弃用通知**。另有 `/api/v2/reset`、`/api/v2/tenants/{tenant}/databases_count`、`/api/v2/.../fork` 等管理端点，以及 OpenAPI/Swagger（`/docs`、`/openapi.json`）。

**`FrontendServer` 是「策略层」而非「业务层」。** 它持有 `config`、`frontend: Frontend`、`scorecard_enabled: Arc<AtomicBool>`、`scorecard: Arc<Scorecard<'static>>`、`metrics`、`auth`、`quota_enforcer`、`system`。`Frontend`（`impls` 里的实现）才真正与后端打交道；Server 只负责横切关注点。

## 怎么实现的

**路由注册里嵌入了多级权限校验。** 以 `collection_add` 为例：handler 签名带 `Path((tenant, database, collection_id))` 与 `TracedJson(payload)`；先 `server.metrics.collection_add.add(1, &[])`；再 `server.authenticate_and_authorize_collection(&headers, AuthzAction::Add, AuthzResource { tenant, database, collection }, DatabaseName::new(&database), collection_id)`。这个函数先从缓存取集合对象（`get_cached_collection_for_tenant`），再调 `auth.authenticate_and_authorize_collection(...)`——**鉴权需要集合实体本身，而不是只有 ID**，这是它和普通资源鉴权的区别。

**Utoipa 注解把 API 契约写进源码。** `collection_add` 上方 `#[utoipa::path(post, path = ".../add", summary = "Add records", security(("ApiKeyAuth" = [])), request_body = AddCollectionRecordsPayload, responses(...201/400...))]`，并且 `x-codeSamples` 内嵌 TypeScript/Python/Rust 三段示例。注释明确说明为什么单独 `#[tracing::instrument(name = "collection_add", skip_all)]`：add/upsert/update 的 payload 可能很大，整体 handler span 包含 body 缓冲，所以要单独埋点。

**准入与限流是两层。** `scorecard_request(&self, tags)` 检查 `scorecard_enabled`，开启时 `scorecard.track(tags)` 拿 ticket 并构造 `ScorecardGuard`，失败返回 `RateLimitError`；关闭时构造一个无 ticket 的 guard。熔断层则是 `AdmissionControlledService::new(circuit_breaker, app)`——只有 `circuit_breaker.enabled()` 时才包一层。

**配额在 handler 内按动作计数。** 源码中 `QuotaPayload::new(Action::Add, tenant.clone(), api_token)` 出现在 add，`Action::Query` 出现在 query，`Action::Search` 出现在 search，create/update/upsert/delete/get/list 各有对应动作。也就是说，**配额粒度是「租户 + 动作」**，不是简单的请求数。

**优雅关闭交给 System。** `axum::serve(listener, ...).with_graceful_shutdown(graceful_shutdown(system))`；绑定端口后通过 `ready_tx.send(bound_port)` 通知测试框架实际端口，便于端口 0 的动态绑定测试。

## 关键取舍

**源码事实：** `rust/frontend/src/server.rs`（4475 行）第 231 行 `pub(crate) struct FrontendServer` 持有 `scorecard: Arc<Scorecard<'static>>` 与 `quota_enforcer`；第 450 行 `if circuit_breaker.enabled()` 才包 `AdmissionControlledService`；第 464 行 `fn scorecard_request` 用 `ScorecardGuard::new`；第 494 行 `authenticate_and_authorize_collection` 先 `get_cached_collection_for_tenant`；第 1973 行 `async fn collection_add` 带 `#[tracing::instrument(name = "collection_add", skip_all)]` 且注释原文「can have large payloads, so we trace the individual method」；第 1930 行 utoipa 注解声明 `security(("ApiKeyAuth" = []))`。

**架构推论：** 「路由即对象层级」让 URL 自描述，但 tenant/database 嵌套也意味着深层路径参数校验分散在每个 handler。

**架构推论：** 「鉴权要拿集合实体」保证策略能基于集合属性判断，却引入缓存一致性依赖；缓存过期时可能误判。

**架构推论：** 「准入/限流/配额三层」把不同故障域分开：熔断看服务健康、scorecard 看突发、quota 看租户额度。

**架构推论：** 「OpenAPI 与实现同一源码」减少文档漂移，但注解体积已经超过 handler 本身（1930-1968 行注解对应 1973 行开始的 handler）。

**而有一处主核明显更强：权限模型的可查询性。** PG 的 `pg_roles`、`pg_policies`、`information_schema.role_table_grants` 能用 SQL 直接回答「谁对哪张表有什么权限」；Chroma 的权限散落在 `authenticate_and_authorize_collection` 的调用点，没有统一的策略目录。

对 agent 工程的五条启示：其一，**把横切关注点（鉴权/限流/配额）集中在服务层**，业务 handler 只做转发；其二，**细粒度鉴权要基于资源实体而非仅 ID**；其三，**熔断、限流、配额要分三层**，避免单一机制过载；其四，**API 契约与实现同源代码**，防止文档漂移；其五，**权限规则要可枚举可查询**，才能被 agent 自动审计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/frontend/src/lib.rs` | `frontend_service_entrypoint` | 从 `CONFIG_PATH` 加载配置并启动服务 |
| `rust/frontend/src/lib.rs` | `Frontend` | 真正与后端交互的执行门面 |
| `rust/frontend/src/lib.rs` | `FrontendConfig` / `ScorecardRule` | 配置与限流规则类型 |
| `rust/frontend/src/server.rs` | `FrontendServer` | axum 路由 + 策略层容器 |
| `rust/frontend/src/server.rs` | `collection_add` | 带 utoipa 注解的写入 handler |
| `rust/frontend/src/server.rs` | `service` | 优雅关闭日志中的服务生命周期 |
| `rust/frontend/src/server.rs` | `create_collection` | 集合创建 handler |

## 参考

- [Chroma 源码：rust/frontend/src/server.rs](https://github.com/chroma-core/chroma/blob/main/rust/frontend/src/server.rs)
- [axum Router 文档](https://docs.rs/axum/latest/axum/struct.Router.html)
- [OpenAPI 规范](https://spec.openapis.org/oas/latest.html)
- [PostgreSQL 权限文档](https://www.postgresql.org/docs/current/ddl-priv.html)

## 与主核 / AI 的关系

Frontend 与主核（多模态数据库内核 `engine/db/`）在「**策略检查放在哪一层**」上给出不同答案：主核用 SPI 层统一处理权限与 hook，Chroma 把鉴权/限流/配额嵌在 axum handler 里。

**其一，路由层级 vs SQL 对象层级。** `/api/v2/tenants/{tenant}/databases/{database}/collections/{id}` 对应 PG 的 database→schema→table 层级；两者都用路径参数表达命名空间，但 PG 有 `pg_namespace` 系统表可查，Chroma 的层级只在路由字符串里。

**其二，鉴权粒度。** `authenticate_and_authorize_collection` 需要集合实体，对应 PG 的 `ROW LEVEL SECURITY` 策略需要行内容——**都是「基于数据的授权」而非仅基于对象名**。

**其三，限流与资源组。** `Scorecard` + `QuotaPayload(Action::Add, tenant)` 对应 PG 的 `pg_resource_group`（Greenplum）或 `statement_timeout`——按主体限制资源 Consumption。

**其四，执行路径可见性。** utoipa 注解把路由契约写进源码，对应 PG 的 `pg_proc` / `pg_get_functiondef()`——**接口定义应在系统目录里可查**。

**其五，优雅关闭。** `graceful_shutdown(system)` 对应主核的 `Vacuum Full` 之类维护操作的排他锁等待——**关闭/维护都要有明确的在途请求处理策略**。

**而有一处主核明显更强：`pg_settings.source` 的配置来源可追溯。** Chroma 的 scorecard_enabled / circuit_breaker 是否开启只能看配置结构，运行时缺少「这个限制来自默认还是管理员覆盖」的统一视图；主核用 `pg_settings.source` 解决了这个问题。

对 agent 工程的 4-5 条启示：其一，**用 URL 层级表达资源命名空间**，让 agent 易构造请求；其二，**基于实体的细粒度授权**比仅 ID 判断更安全；其三，**熔断/限流/配额分层**，分别对应服务健康、突发流量、租户额度；其四，**API 契约与实现同源**，便于 agent 自动生成调用代码；其五，**策略状态要可查询**，否则 agent 无法解释「为什么这个请求被拒」。
