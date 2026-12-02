---
project: qdrant
feature: api-layer
title: REST 与 gRPC 服务入口
page_type: feature
schema_version: 1
refs:
  - path: src/actix/api/query_api.rs
    symbols: [query_points]
  - path: src/tonic/api/points_api.rs
    symbols: [Points, query]
  - path: lib/api/src/grpc/validate.rs
    symbols: [validate, ValidationErrors]
---
## 一句话职责

用 actix-web 的 REST handler 与 tonic 的 gRPC service 两条入口接收请求，校验后统一转发到 `Dispatcher` 上的 `TableOfContent` 执行。

## 机制是什么

`src/actix/api/` 是 REST 层（24 个文件）：`query_api.rs` / `search_api.rs` / `update_api.rs` / `collections_api.rs` / `cluster_api.rs` 等；`src/tonic/api/` 是 gRPC 层（15 个文件）：`points_api.rs` / `collections_api.rs` / `raft_api.rs` 等。两条路径最终都落到 `storage::dispatcher::Dispatcher`，再进入 `TableOfContent`（`lib/storage/src/content_manager/toc/`）。

**REST 入口**（`query_api.rs`，289 行）函数名 `query_points`，带 `#[post("/collections/{collection_name}/points/query")]`。参数注入很丰富：`Dispatcher`、`CollectionPath`、`Json<QueryRequest>`、`Query<ReadParams>`、`ServiceConfig`、`ActixAuth`、`ActixRoutingToken`、`InferenceApiKeys`。这说明一个请求要同时过**鉴权、路由 token、推理 key、超时、硬件计数**五道横切关注点。

**gRPC 入口**（`points_api.rs`，826 行）实现 `api::grpc::qdrant::points_server::Points` trait，`query` 在 656 行，`upsert` 在 67 行，`search` 在 387 行。`lib/api/src/grpc/validate.rs`（1108 行）提供 `validate()` 与 `ValidationErrors`，用 `validator` crate 的 `Validate` trait 做请求校验。

**第二个独有面是「推理内联」**：REST 请求在进入集合前先 `convert_query_request_from_rest(query_request, &inference_params).await?`，把需要在线推理的查询（如用文本/图片生成向量）转换成内部请求，并累计 `InferenceUsage`。这是「API 层承担多模态输入预处理」的设计。

## 怎么实现的

**`query_points` 的执行序列**值得逐行看：

1. 解构 `QueryRequest { internal, shard_key }`，`shard_key` 决定 `ShardSelectorInternal::All` 还是特定 shard key；
2. `get_request_hardware_counter` 建立硬件计量，`Instant::now()` 计时；
3. `convert_query_request_from_rest(...)` 做推理转换，`inference_usage.merge_opt(usage)` 累计用量；
4. `check_strict_mode(...)` 检查 strict mode（配置/鉴权组合的约束）；
5. `dispatcher.toc(&auth, &pass).query_batch(...)` 传入集合名、请求批次、consistency、routing token、auth、timeout；
6. `.pop()` 取出唯一响应（注释「Expected at least one response for one query」），`ScoredPoint::from` 转 REST 模型；
7. `process_response_with_inference_usage` 把用量附在响应头里。

**`.measured(request_hw_counter.get_counter()).await`** 是 `AmbientFutureExt` 提供的包装，把整个异步执行纳入硬件计数上下文——**横切指标通过 Future 包装注入，而不是在业务代码里到处打点**。

**`check_strict_mode` / `check_strict_mode_batch`** 来自 `storage::content_manager::collection_verification`，在 `lib/storage` 层统一判断；`toc(&auth, &pass)` 返回一个受鉴权约束的 TableOfContent 视图——**权限检查发生在取 TOC 句柄时，而不是每个操作里**。

**gRPC 的校验**（`validate.rs`）用 `validator::Validate` 派生，`fn validate(&self) -> Result<(), ValidationErrors>` 是 trait 方法的实现。1108 行的体量说明校验覆盖了 proto 生成的众多消息类型——API 契约的复杂度集中在编译生成的类型与校验里。

**`ActixRoutingToken`** 把 shard 路由 token 从请求中提取，`shard_key` 与之配合决定读哪些 shard。

## 关键取舍

**源码事实：** `src/actix/api/query_api.rs`（289 行）的 `query_points` 注入八类参数，执行链为 `convert_query_request_from_rest` → `check_strict_mode` → `dispatcher.toc(&auth, &pass).query_batch(...)` → `process_response_with_inference_usage`，并用 `.measured(request_hw_counter.get_counter())` 包裹异步执行。`src/tonic/api/points_api.rs`（826 行）实现 `Points` trait，`query` 在 656 行、`upsert` 在 67 行。`lib/api/src/grpc/validate.rs`（1108 行）实现 `validate()` 返回 `ValidationErrors`，依赖 `validator::{Validate, ValidationError, ValidationErrors}`。

**架构推论：** 「REST 与 gRPC 两条入口汇合到 Dispatcher」是**协议适配与业务逻辑分离**：新增协议只需写适配层，不必复制查询逻辑。

**架构推论：** 「鉴权在取 TOC 句柄时完成」把**权限检查变成类型/句柄获取的前置条件**，降低遗漏风险。

**架构推论：** 「推理转换在 API 层」让**多模态输入在进入内核前已变成向量**：内核只处理统一的向量查询类型，不必理解图片/文本。

**架构推论：** 「Future 包装注入硬件计数」是**横切关注点的函数式注入**：业务代码不需要手动打点，但要求所有路径都经过包装器。

**而有一处主核明显更强：「请求的来源与状态要能被审计」。** PG 有 `pg_stat_activity`（含 `query` / `state` / `wait_event_type` / `usename`）与 `pg_stat_statements`，能实时看到谁在跑什么；qdrant 的 `ActixAuth` / `InferenceUsage` 只在单次请求里流动，没有对等的全局活动视图——**「当前有哪些请求、在等什么」在主核里可查，在 qdrant 里靠访问日志。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/actix/api/query_api.rs` | `query_points` | REST query 入口（289 行） |
| `src/actix/api/search_api.rs` | `search` | REST search 入口（348 行） |
| `src/tonic/api/points_api.rs` | `Points` / `query` | gRPC 服务实现（826 行） |
| `lib/api/src/grpc/validate.rs` | `validate` / `ValidationErrors` | 请求校验（1108 行） |
| `lib/storage/src/dispatcher.rs` | `Dispatcher` | 业务逻辑汇合点 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant REST API 文档](https://api.qdrant.tech/)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

API 入口对应主核的**协议层与请求执行上下文**。

**REST/gRPC 双入口汇合到 Dispatcher** 对应 PG 的 `libpq` 协议与 SPI：不同前端协议最终落到同一种执行器。

**鉴权在取 TOC 句柄时完成** 对应 PG 的 `ACL` 检查在 `RangeVarGetRelid` 阶段完成——**权限检查前置到对象获取点**。

**推理转换在 API 层** 对应 PG 的 `COPY ... FROM` 在协议层做格式转换——**输入归一化在最外层完成，内核只认标准类型**。

**Future 包装注入硬件计数** 对应 PG 的 `EXPLAIN ANALYZE` 的 instrumentation 与 `pg_stat_statements`——**横切指标通过统一包装收集**。

**「活动视图缺失」的差距** 对应 PG 的 `pg_stat_activity`（query/state/wait_event_type）——**运行中请求的可观测性是主核强项**。

对 agent 工程最直接的价值有五条。其一，**「多协议汇合一处」**——agent 的 HTTP/CLI/MCP 入口要共享执行核心。其二，**「权限检查前置」**——agent 的工具调用鉴权在获取资源句柄时完成。其三，**「输入在最外层归一化」**——agent 的多模态输入在入口转成统一类型。其四，**「横切指标用包装器注入」**——agent 的计时/计量不要散落在业务代码里。其五，**「运行中请求要可观测」**——agent 的活跃任务要有状态查询接口。
