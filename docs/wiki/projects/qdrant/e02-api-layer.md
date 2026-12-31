---
project: qdrant
feature: api-layer
title: REST 与 gRPC 服务入口
page_type: feature
schema_version: 2
refs:
  - path: src/actix/api/query_api.rs
    symbols: [query_points]
  - path: src/tonic/api/points_api.rs
    symbols: [Points, query]
  - path: lib/api/src/grpc/validate.rs
    symbols: [validate, ValidationErrors]
---

<figure class="wiki-viz" data-viz="qdrant-e02-api-layer" data-kind="flow-chart" data-title="Qdrant REST 与 gRPC 服务入口：query_points、横切与 Dispatcher"></figure>

## 一句话职责

用 actix-web 的 REST handler 与 tonic 的 gRPC service 两条入口接收请求，校验后统一转发到 `Dispatcher` 上的 `TableOfContent` 执行。

## 机制是什么

`src/actix/api/` 是 REST 层（24 个文件）：`query_api.rs` / `search_api.rs` / `update_api.rs` / `collections_api.rs` / `cluster_api.rs` 等；`src/tonic/api/` 是 gRPC 层（15 个文件）：`points_api.rs` / `collections_api.rs` / `raft_api.rs` 等。两条路径最终都落到 `storage::dispatcher::Dispatcher`，再进入 `TableOfContent`（`lib/storage/src/content_manager/toc/`）。

**REST 入口**（`query_api.rs`，289 行）函数名 `query_points`，带 `#[post("/collections/{collection_name}/points/query")]`。参数注入很丰富：`Dispatcher`、`CollectionPath`、`Json<QueryRequest>`、`Query<ReadParams>`、`ServiceConfig`、`ActixAuth`、`ActixRoutingToken`、`InferenceApiKeys`。这说明一个请求要同时过**鉴权、路由 token、推理 key、超时、硬件计数**五道横切关注点。

**gRPC 入口**（`points_api.rs`，826 行）实现 `api::grpc::qdrant::points_server::Points` trait，`query` 在 656 行，`upsert` 在 67 行，`search` 在 387 行。`lib/api/src/grpc/validate.rs`（1108 行）提供 `validate()` 与 `ValidationErrors`，用 `validator` crate 的 `Validate` trait 做请求校验。

**第二个独有面是「推理内联」**：REST 请求在进入集合前先 `convert_query_request_from_rest(query_request, &inference_params).await?`，把需要在线推理的查询（如用文本/图片生成向量）转换成内部请求，并累计 `InferenceUsage`。这是「API 层承担多模态输入预处理」的设计。

### 为什么入口要薄

两个协议共享同一个业务实现 —— 入口只做校验与转换。

### 为什么鉴权在 toc 取句柄时

权限约束一次到位 —— 不用每个操作重查。

### 为什么用 Ambient

AmbientFutureExt 让 Future 在特定的上下文里跑 —— 计量与超时不用手工传参。

### 为什么用量要随响应头

调用方按用量计费 —— 响应里带最直接。

### 为什么 Future 包装

计量、日志、超时随 Future 走 —— 不在业务代码里手工 begin/end。

### 为什么一次取句柄做鉴权

TOC 的句柄本身就带权限 —— 操作里不用再查。

### 为什么用 trait 对象包装 TOC

两种协议看到的 TOC 是同一个视图 —— 按 auth 限制。

### 为什么 Future 包装能覆盖横切

从 handler 到 dispatcher 的整个链在同一个 Future 里 —— 包一层就全包住。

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

### 为什么校验放 validate.rs

用 validator crate 对全部请求类型统一做 —— 契约随类型生成。

### 为什么 API 层做推理转换

多模态输入需要先转成向量查询 —— 这一步在入口做，业务层只见内部请求。

### 为什么用动态 trait 对象

Dispatcher 与 TOC 用 trait 对象 —— 协议实现不必知道具体类型。

### 为什么 measured 返回 Future

入链——链式包装后 await，上下文随 Future 传递。

### 为什么 validate 在加载时

很多校验能在进入集合前做完 —— 早失败。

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

## 先讲个场景

### 场景一：两种协议一个落点

REST 走 actix-web 的 handler，gRPC 走 tonic 的 service —— 两条路径最终都落到 storage::dispatcher::Dispatcher，再进入 TableOfContent。

### 场景二：一个请求五道横切

鉴权、路由 token、推理 key、超时、硬件计数 —— query_points 的参数注入就是这么丰富。

### 场景三：推理内联在 API 层

convert_query_request_from_rest 把需要在线推理的查询（文本或图片生成向量）转成内部请求，并累计 InferenceUsage。

### 场景四：硬件计量包住整个异步执行

.measured(request_hw_counter.get_counter()).await 是 AmbientFutureExt 的包装 —— 异步执行纳入硬件计数上下文。

### 场景五：REST 的 post 路由

#[post("/collections/{collection_name}/points/query")] —— 集合名在路径里，请求体是 Json。

### 场景六：gRPC 的 trait

points_api.rs 实现 Points trait —— gRPC 一侧的入口是 trait 方法。

### 场景七：推理 key 也在注入里

InferenceApiKeys 是第八个参数 —— 服务端可选的推理 API 密钥。

### 场景八：一个依赖注入八类参数

Dispatcher、CollectionPath、Json<QueryRequest>、Query<ReadParams>、ServiceConfig、ActixAuth、ActixRoutingToken、InferenceApiKeys —— 一屏的参数。

### 场景九：两个服务端的文件数

REST 层 24 个文件、gRPC 层 15 个文件 —— 文件数不代表逻辑量。

### 场景十：失败在哪里发生

鉴权失败在 toc 取句柄时；strict mode 在 dispatcher 之前；校验错误在 validate —— 各层各自报错。

## 数据结构长什么样

### 两条入口的文件数

src/actix/api/ 是 REST 层（24 个文件）；src/tonic/api/ 是 gRPC 层（15 个文件）—— 数量不同但结构同构。

### QueryRequest

{ internal, shard_key } 两个字段 —— shard_key 决定 ShardSelectorInternal::All 还是特定 shard key。

### ActixRoutingToken

从请求里提取的路由 token —— 与 shard_key 配合决定读哪些 shard。

### 校验类型

ValidationErrors —— validator crate 的错误收集容器；validate() 返回 Result<(), ValidationErrors>。

### Points trait

gRPC 的 points_server::Points trait —— points_api.rs 实现它，query、upsert、search 等方法各有自己的行号。

### InferenceUsage

inference_usage.merge_opt(usage) 累计用量 —— 最后经 process_response_with_inference_usage 附在响应头。

### 各种参数对象

Dispatcher、CollectionPath、Json<QueryRequest>、Query<ReadParams>、ServiceConfig、ActixAuth、ActixRoutingToken、InferenceApiKeys —— 八个参数。

### ServiceConfig

配置与约束（超时等）—— 从容器注入。

### ActixAuth

Actix 的认证信息 —— 传给 dispatcher.toc(&auth, &pass)。

### ReadParams

查询参数（consistency 等）—— 来自 query string。

### HardwareCounter

get_request_hardware_counter 建立的计量器 —— 由 .measured 包住。

### 三种 shard 选择

ShardSelectorInternal::All 与特定 shard key —— 由 shard_key 决定。

### 三个与配置有关的注入

ServiceConfig、InferenceApiKeys 与 Dispatcher —— 从容器注入。

### ReadParams 的形状

consistency 与 timeout 之类的读参数 —— 来自 query string。

### 校验错误收集

ValidationErrors 收集各字段错误 —— validator 的结果类型。

### 两种 wire 模型

REST 的 QueryRequest 与 gRPC 的 proto 消息 —— 转换后进内部模型。

### strict mode 的来源

来自配置与鉴权组合的约束 —— check_strict_mode 的参数。

### 校验的规模

validate.rs 有 1108 行 —— 覆盖 proto 生成的很多消息类型。

### QueryRequest 的来源

来自 Json<QueryRequest> 的反序列化 —— REST 的请求体。

### ShardSelectorInternal 的两个分支

All 与 Keys —— 由 shard_key 决定。

### 响应的模型

ScoredPoint 与 REST 响应类型 —— 由转换函数 bridging。

### ValidationErrors 的用法

validator crate 的 Validate trait 之后返回它 —— API 把校验错误映射成错误响应。

### 痕迹：硬件计数器的类型

get_request_hardware_counter 返回的计数器 —— 由 AmbientFutureExt::measured 接收。

### 四类横切在参数里的位置

ActixAuth（鉴权）、ActixRoutingToken（路由）、InferenceApiKeys（推理 key）与 ServiceConfig（超时、硬件计数）—— 各自有对应参数。

### HardwareCounter 计数器

get_request_hardware_counter 给出计数器 —— measured 用它收尾。

### 为什么有两个 trait

actix 的 handler 是函数；tonic 的服务是 Points trait —— 两种错误处理与提取器模型。

### 模型转换的几点

REST 模型与内部模型不同 —— ScoredPoint::from 做转换。

### CollectionPath 的作用

从 URL 路径提取的集合名 —— 集合操作的第一参数。

### Query<ReadParams> 的位置

从 query string 反序列化 —— 读参数。

### 集合名的来源

CollectionPath 解析 URL 里的 {collection_name} —— 与请求体无关。

### ServiceConfig 的用法

提供超时等配置 —— 由容器注入。

### 校验的形态

每个请求类型实现 Validate —— 返回 ValidationErrors。

### 结构小结

两套入口参数、一套 Dispatcher/TOC 视图、两类模型 —— HTTP 与 gRPC 的差异都停在边界。

### 为什么每个会话都有 auth

auth 是每请求的鉴权信息 —— 不是全局的。

### token 与 shard key 的关系

ActixRoutingToken 是路由 token，shard_key 决定读哪些 shard —— 两者配合。


### 结构收尾

入口层的结构是参数注入、请求模型与校验类型 —— 真正的数据都在 TOC 里。


### 为什么参数多

一个请求要过五道横切 —— 每道一个参数。


### 结构最后一句

这些参数对象都很轻 —— 只是配搭与句柄。

## 一次操作里数据怎么变

### 一次 query_points 的执行序列

解构 QueryRequest → get_request_hardware_counter 与 Instant::now() → convert_query_request_from_rest 与 merge_opt → check_strict_mode → dispatcher.toc(&auth, &pass).query_batch(...) → .pop() 取唯一响应 → ScoredPoint::from 转 REST 模型 → process_response_with_inference_usage。

### 一次 pop 的注释

Expected at least one response for one query —— 这行说明一个查询返回恰好一条。

### 一次 measured 的包裹

.measured(request_hw_counter.get_counter()).await 把整个异步执行纳入硬件计数上下文 —— 横切指标通过 Future 包装注入。

### 一次 check_strict_mode

来自 storage::content_manager::collection_verification —— 在 lib/storage 层统一判断，不在 API 层各自写。

### 一次 toc(&auth, &pass)

返回受鉴权约束的 TableOfContent 视图 —— 权限检查发生在取句柄时，不在每个操作里。

### 一次 Instant::now()

计时起点 —— 响应时间从服务端角度量。

### 一次 merge_opt

inference_usage.merge_opt(usage) 累计用量 —— 可空结果合并。

### 一次 query_batch 的参数

集合名、请求批次、consistency、routing token、auth、timeout —— 六个。

### 一次 ScoredPoint::from

把内部 ScoredPoint 转成 REST 模型 —— 协议转换在出口。

### 一次 一张请求的路径

HTTP 请求 → actix handler → dispatcher → TOC → 响应 —— 一条直线。

### 一次 硬件计数器的建立

get_request_hardware_counter 在计时前建好 —— measured 用它。

### 一次 check_strict_mode 的时机

在推理转换之后 —— 用量已合并。

### 一次 timeout 的传递

dispatcher.toc(...) 的 query_batch 收到 timeout 参数 —— 请求级超时。

### 一次 gRPC 的 validate

validate() 返回 Result<(), ValidationErrors> —— trait 方法实现。

### 一次 upsert / search

在 Points trait 里各占一行位置 —— 与 query 同样结构。

### 一次 check_strict_mode 失败

错误直接从 handler 返回 —— 不进 dispatcher。

### 一次 响应的 pop

query_batch 返回的批次 .pop() —— 一个查询唯一响应。

### 一次 inference 的计费

merge_opt 累计 —— 最终在响应头里呈现。

### 一次 鉴权代入

toc(&auth, &pass) 把 auth 与 pass 传进 TOC 的视图。

### 一次 HTTP 的模型

read params 来自 Query，请求体来自 Json —— 两个提取器。

### 一次 query_points 的调用顺序

handler → 推理转换 → strict mode → dispatcher → toc → query_batch → 响应。

### 一次 计数的注入点

measured 在 dispatch 调用外面 —— 整个异步执行都计数。

### 一次 应答头里的用量

process_response_with_inference_usage 改头 —— 把用量放进去。

### 一次 gRPC 一侧

Points trait 的方法由 tonic 生成的服务调用 —— 数据面一致。

### 一次 路由 token 的来源

ActixRoutingToken 从请求中提取 —— 不是请求体字段。

### 一次 URL 到集合名

CollectionPath 提取集合名后传给 dispatcher.toc —— 一次解析。

### 一次 请求体到 QueryRequest

Json<QueryRequest> 反序列化 —— 内部再拆成 internal 与 shard_key。

### 一次 取消信号

Future 被 drop 时 —— 取消沿 await 链传播。

### 一次 两个提取器的顺序

参数注入顺序由 actix 决定 —— 与业务无关。

## 边界与常见误解

- 「REST 与 gRPC 各有业务逻辑」：两条入口都转发到同一个 Dispatcher —— 业务逻辑只有一份。
- 「鉴权在操作里做」：权限检查发生在 toc(&auth, &pass) 取句柄时 —— 不是每个操作里。
- 「横切指标在业务代码里打点」：通过 Future 包装注入 —— .measured(...).await 一行搞定。
- 「strict mode 判断散落各处」：统一在 lib/storage 的 collection_verification 里。
- 「推理在集合层做」：转换发生在 API 层 —— convert_query_request_from_rest。
- 「validate 是手写的」：validator crate 派生，1108 行的体量覆盖了大量 proto 生成的类型。
- 「shard_key 不影响路由」：它决定 ShardSelectorInternal::All 还是特定 shard key —— 与 ActixRoutingToken 配合。
- 「响应头可以不带用量」：process_response_with_inference_usage 把 InferenceUsage 附在响应头里 —— 计费用。
- 「gRPC 的 query 只有一个入口」：它是 Points trait 的一个方法 —— 同 trait 还有 upsert、search 等。

- 为什么用 pop：一个查询只有一个响应 —— 取唯一的那条。
- 为什么把用量放响应头：调用方要计费 —— 放在头里最方便。

- 为什么有两条入口：外部客户端有 REST 与 gRPC 两种生态 —— 都要支持。
- 为什么 REST 行数少：gRPC 的 points_api.rs 826 行、REST 的 query_points 289 行 —— 但都转 Dispatcher。

- 严格模式在 dispatcher 之前：check_strict_mode 不过就不进 dispatcher。
- 两套错误类型：REST 有 HTTP 状态码，gRPC 有自己的状态 —— 由各自入口转换。

- 为什么不让 handler 做业务：业务在 TOC，handler 只做转换 —— 两条入口才能共享。
- 为什么是 JSON 提取器：REST 请求体是 JSON —— actix 的 Json 提取器。

- 为什么一个查询一个响应：query_batch 是批次，但一次 REST 查询只取唯一的那条。
- 为什么用 ScoredPoint::from：REST 模型与内部模型不同 —— 出口统一转换。
