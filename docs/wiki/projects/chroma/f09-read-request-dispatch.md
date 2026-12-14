---
project: chroma
feature: read-request-dispatch
title: 三种读请求的分派：Search、Get、Count 各自走向不同编排器
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/server.rs
    symbols: [collection_count, collection_get, collection_search, CountParams]
  - path: rust/types/src/api_types.rs
    symbols: [CountRequest, CountResponse, GetRequest, GetRequestPayload, SearchRequest, SearchRequestPayload]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [count, get, search, fan_out_count, fan_out_get, fan_out_search]
  - path: rust/frontend/src/executor/mod.rs
    symbols: [Executor, count, get, search, knn]
  - path: rust/worker/src/server.rs
    symbols: [orchestrate_count, orchestrate_get, orchestrate_search_batch, orchestrate_knn]
  - path: rust/types/src/execution/plan.rs
    symbols: [ReadLevel, IndexAndWal, IndexOnly, IndexAndBoundedWal]
---

# 三种读请求的分派：Search、Get、Count 各自走向不同编排器

## 先讲个场景

你在 Python 客户端里连着调三个方法：`collection.count()`、`collection.get(ids=["a", "b"])`、`collection.search(...)`。三个方法都不写数据，看上去都是「读」，于是很容易把它们当成同一条链上的三个参数变体——都是一个集合、一个租户、一个请求体，frontend 收到后应该走同一段逻辑，只是最后一步不同。

如果你打开 frontend 的 tracing，会看到一个完全不同的画面。这三个请求在 HTTP 层就已经被拆成三个独立的 handler：`collection_count`、`collection_get`、`collection_search`。它们各自构造出三种不同的请求结构体 `CountRequest`、`GetRequest`、`SearchRequest`，再被送进前端门面上三个不同的方法。往下走，三条路分别构造出 `Count`、`Get`、`Search` 三种 plan，经 `Executor` 发往 worker 后，又分别落到 `orchestrate_count`、`orchestrate_get`、`orchestrate_search_batch` 三个入口。

三个困惑随之而来。第一，为什么 `count()` 连一个查询条件都不能带，而 `search()` 能带一堆排序表达式？第二，为什么 `get()` 需要过配额闸门和 OCC 快照检查，`count()` 却连配额都不查？第三，也是最容易被误判的一点：既然都是读，为什么计数查询不需要把向量搜索的整条链（过滤、近邻、排序）都跑一遍？

这页要回答的就是这套分派：三种请求在结构体层面差在哪、handler 各做了什么、分派点落在哪里、以及每条路最终落到哪个编排器。这里要先纠正一句选题清单里的说法——三张图都写成「从而理解为什么计数查询不必走向量搜索的整条链」，这个结论本身没错，但它把三条图的「为什么」写成了同一句，无法指导分镜。真正该回答的是三个不同问题：三条路各自碰到哪些数据层、一次调用越过哪些组件、三种请求在不同数据规模下各占多少字节与条目。

## 一句话职责

`server.rs` 把按操作类型分出的 `CountRequest`、`GetRequest`、`SearchRequest` 三条读路径，分别交给前端门面的 `count`、`get`、`search`，各自构造成 `Count`、`Get`、`Search` plan 经 `Executor` 发往 worker，最终落到 `CountOrchestrator`、`GetOrchestrator` 与搜索专用的过滤加排序编排器。

## 机制是什么

### 三种请求是三种结构体，不是一种请求的三种参数

`rust/types/src/api_types.rs` 里，三种读请求各有自己的类型。`CountRequest` 只有四个字段：`tenant_id`、`database_name`、`collection_id` 与 `read_level`，它的 `try_new` 只做校验；响应 `CountResponse` 干脆是一个 `u32` 类型别名。它连「查什么条件」的位置都没有——计数就是数集合里有多少条记录。

`GetRequest` 则带着 `ids`、`where`、`limit`、`offset`、`include`，还有一个不写进序列化 JSON 的 `occ_read_mode`。`GetRequestPayload` 是它的 HTTP 形态，用 `#[serde(flatten)]` 把 `where_fields` 摊平进请求体。查询语义是「按 ID 或元数据条件取记录」，所以字段都是围绕过滤与投影组织的。

`SearchRequest` 的核心是 `searches: Vec<SearchPayload>`，每个 payload 里带 rank 表达式、过滤条件与 select 键，外加一个 `read_level`。一条 `SearchRequest` 可以装多个搜索载荷，它们在 worker 侧被并发处理。三种结构体的字段差异直接决定了后续每条路能做什么：`CountRequest` 没有任何可排序或可过滤的东西，它天然不可能走进近邻搜索。

### 三条 handler 在 server.rs 里彼此独立

frontend 的 axum 路由把三种读操作映射到三个 handler。`collection_count` 对应 `GET .../collections/{collection_id}/count`，`collection_get` 对应带请求体的 `POST .../get`，`collection_search` 对应带请求体的 `POST .../search`。三者各自从路径解析出租户、库、集合，各自调用 `authenticate_and_authorize_collection` 做鉴权，各自记一个 scorecard 与 metering 上下文。

差异从 handler 内部开始显现。`collection_count` 解析一个 `Query<CountParams>`，其中 `read_level` 缺省；它只记 metrics、鉴权、scorecard、metering，然后构造 `CountRequest` 调 `frontend.count`。它**没有**配额检查这一步。`collection_get` 则解析 `GetRequestPayload`，先 `payload.where_fields.parse()` 把原始 where 变成结构化条件，再构造 `QuotaPayload::new(Action::Get, ...)` 并用 `with_ids`、`with_where`、`with_limit` 填充后交给 `quota_enforcer.enforce`，用返回的覆盖值改写 limit。`collection_search` 用 `Action::Search` 做配额，还调 `with_search_payloads` 把载荷整体交给配额器，拿到覆盖后逐个改写每个 payload 的 limit。

### 分派点是门面上的三个方法，不是一处 switch

一个常见的误判是以为 frontend 有一个统一的「读请求分派器」，按请求类型 switch 到不同分支。源码里没有这样的东西。分派是**靠类型系统静态完成的**：handler 在编译期就调用 `frontend.count(...)`、`frontend.get(...)` 或 `frontend.search(...)`，门面 `ServiceBasedFrontend` 上对应三个同名方法，各自把请求翻译成一种 plan。

`ServiceBasedFrontend::count` 取集合与段、算位点、调 `fan_out_count`；`get` 先算 `occ_read_mode`、按 schema 校验 where 是否可索引、解析 OCC 读计划、再调 `fan_out_get`；`search` 遍历所有 payload 校验 rank 表达式里的 KNN 键是否可索引、统计嵌入数量、构造单个 `Search` plan 后调 `fan_out_search`。三个方法彼此不共享控制流，只在「取集合与段」「记 metering」这些辅助动作上重复出现。

### 三条路落到三种 plan 与不同编排器

三种 plan 定义在 `rust/types/src/execution/plan.rs`：`Count` 只含一个 `Scan` 与 `read_level`；`Get` 在 `Scan` 之外还有 `Filter`、`Limit`、`Projection`；`Search` 则带一组 payload 与 `read_level`。它们经 `Executor` 的 `count`、`get`、`search` 三个方法发往 worker。

worker 的 `QueryExecutor` 实现把四条 gRPC 入口分别绑定到 `orchestrate_count`、`orchestrate_get`、`orchestrate_knn`、`orchestrate_search_batch`。`orchestrate_count` 构造 `CountOrchestrator`，`orchestrate_get` 构造 `GetOrchestrator`；`orchestrate_search_batch` 把每个 payload 映射成 `orchestrate_search`，用 `stream::iter(...).buffered(32)` 并发跑完，内部再用 `KnnFilterOrchestrator` 找匹配记录、用 `RankOrchestrator` 合并排序。计数路径从头到尾没有近邻与排序编排器——这就是「不必走向量搜索整条链」在代码里的落点。

### 它不解决什么

它不做查询重写。`where`、`rank`、`limit` 都由客户端给定，frontend 只做校验与配额裁剪，不改写谓词。它不负责结果合并的业务语义——跨分片的排序与 group-by 由 worker 侧处理，frontend 只把分片结果汇总。它也不统一错误语义：三条路都可能因集合缓存失效触发重计划，但各自的 `replan_closure` 分别构造 `Count`、`Get`、`Search`，错误码映射也各写各的。

### 上下游是谁

上游是 Python `chromadb` 客户端与任何直接发 v2 REST 请求的调用方；frontend 的 axum 路由把它们接到三条 handler。下游是 `Executor`（`Distributed` 或 `Local` 两种实现）与 worker 的编排器。横向邻居是 quota、metering、schema 校验与 OCC 快照检查——它们是三条路共用的横切关注点，但接入方式并不一致：配额只在 Get 与 Search 上出现，OCC 只在 Get 上出现。

<figure class="wiki-viz" data-viz="chroma-rd-cache-hierarchy" data-kind="cache-hierarchy" data-title="三条读路径触及的数据层级：集合段缓存、块缓存、WAL 日志与对象存储片段"></figure>

## 数据结构长什么样

### CountRequest：最小读请求

```rust
pub struct CountRequest {
    pub tenant_id: String,
    pub database_name: String,
    pub collection_id: CollectionUuid,
    #[serde(default)]
    pub read_level: ReadLevel,
}
pub type CountResponse = u32;
```

四个字段加一个响应别名，就是计数读的全部数据面。`read_level` 上有 `#[serde(default)]`，所以 URL 查询参数缺省时得到 `ReadLevel::default()`。`try_new` 只跑 `validate`，不做任何业务判断——计数没有可校验的过滤条件。这也解释了为什么 `collection_count` 能从一条 GET 请求直接构造它，不需要解析请求体。

### GetRequest 与它的 HTTP 形态

`GetRequestPayload` 的 `ids`、`where_fields`、`limit`、`offset`、`include` 是客户端可见的；`GetRequest` 多了租户、库、集合与隐藏的 `occ_read_mode`。`occ_read_mode` 带 `#[doc(hidden)]` 与 `#[serde(skip)]`，意味着它不来自请求体，而是由条件读流程在内部设置。`with_occ_read_token_generation` 与 `with_occ_read_token` 两个方法分别把它设成 `Capture` 与 `AtToken`，`occ_read_mode()` 供门面读取。

`GetRequestPayload.include` 用 `#[serde(default = "IncludeList::default_get")]`，客户端不传 include 时有一套默认返回字段。`where_fields.parse()` 是把原始 JSON 条件变成结构化 `Where` 的那一步，解析失败会直接在 handler 里报错，根本到不了门面。

### SearchRequest：一批搜索载荷

```rust
pub struct SearchRequest {
    pub tenant_id: String,
    pub database_name: String,
    pub collection_id: CollectionUuid,
    #[validate(nested)]
    pub searches: Vec<SearchPayload>,
    pub read_level: ReadLevel,
}
```

`#[validate(nested)]` 让校验递归进入每个 `SearchPayload`。`searches` 是向量而不是单个载荷，这是 Search 与 Get 的一个关键区别：一次 Search 请求可以携带多个排序表达式，worker 侧用 `buffered(32)` 并发处理它们。`SearchRequestPayload` 是 HTTP 形态，只有 `searches` 与 `read_level` 两个字段。响应 `SearchResponse` 是一组 `Vec<Vec<...>>`，外层按载荷下标对齐。

`try_new` 在构造后统一跑 `request.validate()`，把校验错误包成 `ChromaValidationError`。三种请求都遵循这个模式，但校验的实际内容不同：`CountRequest` 没有嵌套字段，验证几乎是空跑；`GetRequest` 校验租户名、库名与集合 ID 的基本约束；`SearchRequest` 因为 `#[validate(nested)]` 会把每个 payload 的 limit 与 rank 表达式都跑一遍。所以一条带非法 limit 的 Search 在 `try_new` 阶段就会被拒，根本不会构造出 plan。这也意味着校验职责在 handler 与门面之间被切成了两段：结构合法性由 `try_new` 保证，语义合法性（where 是否可索引、KNN 键是否启用）留到门面按集合 schema 判断。

### 三种 plan 的形状

`Count` 只含 `scan: Scan` 与 `read_level`。`Get` 含 `scan`、`filter: Filter`、`limit: Limit`、`proj: Projection`。`Search` 含 `scan`、`payloads`、`read_level`。三者的共同点是都嵌一个 `Scan`，而 `Scan` 里装着 `collection_and_segments`、`shard_index`、`num_shards`、`log_upper_bound_offset`。这条公共字段正是三条路共享「读到哪个日志位点」这一不变式的地方。

`Get` 的 `Filter` 由 `query_ids` 与 `where_clause` 组成，`Projection` 由 `document`、`embedding`、`metadata` 三个布尔组成——它们是从 `include` 翻译过来的：`Uri` 被折进 `metadata`，因为取 URI 需要先取元数据。

### ReadLevel：三档读一致性

`rust/types/src/execution/plan.rs` 的 `ReadLevel` 有三个变体，且带 `#[default]` 标在 `IndexAndWal` 上：

| 变体 | 读什么 | 一致性含义 |
|---|---|---|
| `IndexAndWal` | 索引加全部未索引日志（默认） | 所有已提交写入都可见 |
| `IndexOnly` | 只读索引，跳过 WAL | 最终一致，最近未提交写入可能不可见 |
| `IndexAndBoundedWal` | 索引加服务端配置上限的 WAL | 日志有界前缀一致，延迟有上限 |

三者经 `From<chroma_proto::ReadLevel>` 与反向转换在 frontend 与 worker 之间传递。Count 与 Search 把 `read_level` 从请求一路带到 plan；`orchestrate_knn` 则把 KNN 写死成 `IndexAndWal` 以换取完全一致性。

### 三种结果容器

`CountResult` 只有 `count` 与 `pulled_log_bytes`；`GetResult` 是 `result: ProjectionOutput` 加 `pulled_log_bytes`；`SearchResult` 是一组结果与 pulled 字节。三者都被用来计算 `size_bytes()` 并填进 metering 上下文的 `return_bytes`，也都被 `Executor` 用 `TryInto` 转成 protobuf 响应。

<figure class="wiki-viz" data-viz="chroma-rd-space-scale" data-kind="space-scale" data-title="三种读请求的结构体字段数与典型条目规模：count 最小、get 随命中数增长、search 随载荷数增长"></figure>

## 怎么实现的

### 第一步：handler 解析各自的请求体

`collection_count` 的签名是 `Query(CountParams { read_level }): Query<CountParams>`，计数没有请求体，只有一个可选的查询参数。`collection_get` 是 `Json(payload): Json<GetRequestPayload>`，解析完立刻 `payload.where_fields.parse()`。`collection_search` 用 `TracedJson(payload): TracedJson<SearchRequestPayload>`，带 tracing 的 JSON 提取器。三种提取器形态不同，是因为三种请求的数据面本身不同。

### 第二步：三条路各自鉴权与记分

三者都调 `authenticate_and_authorize_collection`，传入各自的 `AuthzAction`——Count 用 `AuthzAction::Count`，Get 用 `AuthzAction::Get`，Search 用 `AuthzAction::Search`。三者都建 metering 上下文：同租户用 `CollectionReadContext`，跨租户用 `ExternalCollectionReadContext`，`ReadAction` 分别填 `Count`、`Get`、`Search`。scorecard 标签也各写各的：Count 与 Get 用 `op:read`，Search 用 `op:search`，并留有 TODO 说等稳定后改成 read。

### 第三步：Count 跳过配额，直接构造请求

`collection_count` 在鉴权与 metering 之后直接 `CountRequest::try_new(tenant, database, collection_id, read_level)`，然后 `frontend.count(request).meter(...)`。整条 handler 里没有 `quota_enforcer.enforce`。这不是遗漏——计数返回的是一个 `u32`，没有可裁剪的 limit，也没有成批的 embedding，配额模型里没有它的位置。这是三条路里最短的一条。

### 第四步：Get 过配额、校验 schema、钉 OCC 位点

`collection_get` 先构造 `QuotaPayload::new(Action::Get, tenant, api_token)`，按需 `with_ids`、`with_where`、`with_limit`，`enforce` 返回的覆盖值改写 limit。门面 `get` 里再做两件事：若 `enable_schema` 且集合有 schema，用 `is_metadata_where_indexing_enabled` 校验 where 是否可索引；再按 `occ_read_mode` 与 `enable_log_scouting` 算 `get_read_plan`，若得到 `stale_read_token` 就用 `validate_occ_read_snapshot` 检查集合位点是否还钉得住。最后才 `fan_out_get` 构造 `Get` plan。

### 第五步：Search 校验全部载荷并按配额裁剪每个 limit

门面 `search` 先遍历 `request.searches`，对每个 payload 的 where 做 schema 校验，再对 rank 表达式里的每个 `knn_queries()` 检查 `is_knn_key_indexing_enabled`。它统计三个量：`total_metadata_predicate_count`、`total_fts_query_length`、`total_search_embedding_count`，供 metering 汇总。`collection_search` 的配额覆盖会逐个 payload 改写 `payload.limit.limit`——已有的 limit 取 `min`，没有就设成覆盖值。之后构造一个 `Search` plan，把全部 payload 一起送进 `fan_out_search`。

### 第六步：三个 fan_out_* 决定分片与重计划

三个 `fan_out_*` 都先读 `record_segment.num_shards()`。若分片数不超过 1，直接走一次 `executor.count/get/search`，并传一个 `replan_closure`：当 gRPC 返回 `NotFound` 时，从 `collections_with_segments_cache` 里移除旧集合，重新取集合与段，构造同类 plan 重试。若多分片，`fan_out_count` 为每个分片构造一个 `Count` plan 用 `try_join_all` 并发跑，最后把各分片的 `count` 与 `pulled_log_bytes` 求和；`fan_out_get` 与 `fan_out_search` 还要处理跨分片的 offset/limit 与排序键注入——后者会临时把 `Score` 与 group-by 的元数据键插进 select，合并后再去掉。

### 第七步：Executor 把 plan 变成 gRPC

`Executor` 是 `Distributed(DistributedExecutor)` 与 `Local(LocalExecutor)` 的枚举。`count`、`get`、`search` 三个方法各自 match 到对应实现。`DistributedExecutor` 对每个 plan 做 `try_into()` 转成 protobuf，用 `resolve_clients` 找 worker，经 `choose_query_client_weighted` 选客户端，套一层 `.retry(backoff).when(is_retryable_error)`；重试时调 `replan_closure` 拿新 plan 再转一次 protobuf。三条路的重试逻辑是同一套骨架，只是 plan 类型不同。

### 第八步：worker 把不同 plan 交给不同编排器

`QueryExecutor` 实现的四个入口直接转发：`count` → `orchestrate_count`，`get` → `orchestrate_get`，`knn` → `orchestrate_knn`，`search` → `orchestrate_search_batch`。`orchestrate_count` 从 `CountPlan` 读 `read_level` 与 `scan`，构造 `FetchLogOperator` 后建 `CountOrchestrator`。`orchestrate_get` 还要从 `GetPlan` 里取 `filter`、`limit`、`projection` 三个算子。搜索路径最重：每个 payload 走一次 `orchestrate_search`，内部用 `KnnFilterOrchestrator` 找匹配记录、串起近邻与投影任务，再用 `RankOrchestrator` 合并。计数路径里自始至终没有这几个编排器。

### 第九步：位点与 ReadLevel 在每条路上都要落定

`fetch_log` 以 `collection.log_position + 1` 为起点，上界来自 frontend 传来的 `log_upper_bound_offset`，并先跑 `validate_scan_log_upper_bound` 拒绝负数上界与已经追上上界的陈旧快照。`read_level` 决定 `FetchLogOperator` 拉多少日志：`IndexOnly` 不拉，`IndexAndWal` 全拉，`IndexAndBoundedWal` 有界拉。三条路都带 `read_level`，所以位点检查是共享的——差别只在于 Search 的 payload 更多、拉日志后被展开的任务更多。

<figure class="wiki-viz" data-viz="chroma-rd-sequence-diagram" data-kind="sequence-diagram" data-title="Count、Get、Search 三条读路径的跨组件时序：从 handler 到三种编排器的往返顺序"></figure>

## 一次操作里数据怎么变

把三种请求并排放，只看每一步「手里拿着什么类型」，分派是如何逐步发生的一目了然。

| 步 | Count | Get | Search |
|---|---|---|---|
| HTTP 提取 | `Query<CountParams>` | `Json<GetRequestPayload>` | `TracedJson<SearchRequestPayload>` |
| 解析条件 | 无 | `where_fields.parse()` | 逐 payload 校验 rank |
| 配额 | 不做 | `Action::Get` 改 limit | `Action::Search` 改每个 limit |
| 请求结构 | `CountRequest` | `GetRequest` | `SearchRequest` |
| plan | `Count { scan, read_level }` | `Get { scan, filter, limit, proj }` | `Search { scan, payloads }` |
| 分片扇出 | 各分片 count 求和 | 各分片取回后合并 | 注入 Score、合并后裁剪 |
| worker 入口 | `orchestrate_count` | `orchestrate_get` | `orchestrate_search_batch` |
| 核心编排器 | `CountOrchestrator` | `GetOrchestrator` | `KnnFilterOrchestrator` + `RankOrchestrator` |
| 响应 | `CountResponse = u32` | `GetResponse` | `SearchResponse` |

### 为什么 count 的响应只有一个整数

计数路径不取记录、不取 embedding、不做投影，它只数满足 `Scan` 位点与 `read_level` 的记录条数。`CountOrchestrator` 返回的二元组 `(count, pulled_log_bytes)` 恰好对应 metering 关心的两件事：结果大小与拉取字节数。正因为没有记录体，它才能在三条路里最短——没有 where、没有 rank、没有跨分片 group-by。

### 位点不变式是三条路共享的

三条路的 plan 都嵌 `Scan`，`Scan.log_upper_bound_offset` 来自 frontend 的 `scout_logs` 或 OCC 位点。worker 的 `validate_scan_log_upper_bound` 用同一个函数检查这条上界。所以「钉在哪个快照上读」这件事在三条路上是一致的；分派发生在「读到什么、怎么组织结果」这一层，而不是「从哪个位点读」这一层。

三条路在构造 `Scan` 时还共享另一个字段：`shard_index` 与 `num_shards`。单分片时 `fan_out_*` 直接把 `shard_index = 0`、`num_shards = 1` 写死；多分片时为每个分片克隆同一份 `collection_and_segments`，只改这两个下标。计数的分片结果用求和合并，取记录用合并后的 projection，搜索则在合并前临时注入 Score 与 group-by 键。位点与分片这两个维度是三条路共用的骨架，真正让它们分道扬镳的只有「过滤、投影、排序」这三件事。

### 搜索路径的字节为何增长最快

Search 一次带多个 payload，每个 payload 可能含多个 KNN 查询，worker 侧用 `buffered(32)` 并发展开；跨分片时还要把 Score 与 group-by 键临时注入 select。`pulled_log_bytes` 在搜索路径上取各 payload 的最大值而不是求和，这与 Count 的求和语义不同——它反映了同一段日志被多个 payload 复用读取的事实。相应地，Count 的分片求和把每个分片的独立拉取字节累加起来，因为每个分片只读自己的那段日志，彼此不重叠。两种合并策略不是随手选的：一个对应「共享扫描、多路排序」，一个对应「独立扫描、结果相加」。

## 关键取舍

### 取舍一：按类型静态分派，不做运行时 switch

三条路径在编译期就分开，handler 直接调不同门面方法。好处是每条路的结构体、配额、编排器都能独立演进，Count 可以完全不长出过滤能力。代价是大量横切逻辑被复制三份——鉴权、metering、scorecard、重计划 closure 在三处各写一遍，任何一处策略调整都要同步改三处。源码里搜索的 scorecard 还留着「等稳定后改成 op:read」的 TODO，正是这种复制带来的漂移。

### 取舍二：Count 不接配额

计数是纯读且返回定长整数，接入配额既没有可裁剪的 limit 也没有 embedding 可计量。把它排除在配额之外让这条热路径更短。代价是配额模型对「读」的覆盖不完整——一个高频轮询 count 的调用方不消耗任何读配额。

### 取舍三：Get 独占 OCC 快照检查

只有 Get 路径有 `occ_read_mode` 与 `validate_occ_read_snapshot`，因为条件写场景需要「读到哪个位点」能被钉住并复用到后续写入的前置条件里。Count 与 Search 没有这个字段。这让 Get 承担了额外的快照校验开销，换来了可复用的读位点凭证。

### 取舍四：Search 用批量载荷换吞吐

`SearchRequest` 一次装多个 payload，worker 用 `buffered(32)` 并发。好处是多个排序表达式共享一次集合与段解析、共享一次日志拉取。代价是跨分片合并开销——需要注入 Score 与 group-by 键，合并后再去掉，还要取 pulled 字节的最大值而非求和。

## 边界与常见误解

- **`CountRequest` 不带任何过滤条件。** 它只有租户、库、集合、`read_level` 四个字段，没有 where 的位置；想按条件计数得走别的路径。
- **Count 不查配额。** `collection_count` 里没有 `quota_enforcer.enforce`，这是三条路里唯一跳过配额的一条。
- **`CountResponse` 是 `u32` 别名，不是结构体。** 计数响应没有记录体与 pulled 字节字段。
- **`GetRequest.occ_read_mode` 不来自请求体。** 它带 `#[serde(skip)]` 与 `#[doc(hidden)]`，由条件读流程内部设置。
- **Get 的 `include` 里 `Uri` 被折进 `metadata`。** `Projection.metadata` 由 `Metadata` 或 `Uri` 任一触发，因为取 URI 要先取元数据。
- **`SearchRequest.searches` 是向量。** 一次搜索可以带多个 payload，worker 用 `buffered(32)` 并发处理，不是单条查询。
- **三条路共用位点检查但不用同一套配额。** `validate_scan_log_upper_bound` 是共享的；配额只在 Get 与 Search 上出现。
- **搜索的 pulled 字节取最大值，计数的取和。** 前者多个 payload 复用同一段日志，后者各分片字节独立累加。
- **没有运行时「读请求分派器」。** 分派是 handler 在编译期调用不同门面方法，靠类型系统静态完成。
- **Search 的 scorecard 标签目前是 `op:search`。** 源码留有 TODO，稳定后才改成 `op:read`，与 Count/Get 不一致。
- **`read_level` 缺省是 `IndexAndWal`。** `ReadLevel` 的 `#[default]` 标在这个变体上，所以 Count 不传查询参数时也读索引加全部未索引日志。
- **`get` 的 include 决定投影字段。** `document`、`embedding`、`metadata` 三个布尔分别来自 `Include::Document`、`Include::Embedding`、`Include::Metadata` 或 `Include::Uri`。
- **三条路的请求校验分两段。** `try_new` 只查结构合法性，`where` 能否索引、KNN 键是否启用由门面按集合 schema 判断。
- **搜索的响应外层按载荷下标对齐。** `SearchResponse` 的 `ids`、`documents`、`scores` 等字段都是 `Vec<Vec<...>>`，与 `searches` 一一对应。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/server.rs` | `collection_count`、`collection_get`、`collection_search` | 三条 HTTP handler 与各自的鉴权、配额、metering |
| `rust/types/src/api_types.rs` | `CountRequest`、`GetRequest`、`SearchRequest` | 三种读请求结构体与响应类型 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `count`、`get`、`search`、`fan_out_*` | 门面三方法、分片扇出与重计划 |
| `rust/frontend/src/executor/mod.rs` | `Executor` | Distributed/Local 二分与三/四个 plan 方法 |
| `rust/worker/src/server.rs` | `orchestrate_count`、`orchestrate_get`、`orchestrate_search_batch` | worker 侧三个编排入口 |
| `rust/types/src/execution/plan.rs` | `ReadLevel`、`Scan` | 三档读一致性与共享位点 |

## 参考

- [Chroma 官方仓库：frontend 服务实现](https://github.com/chroma-core/chroma/tree/main/rust/frontend/src)：三条读 handler、门面方法与分片扇出的出处。
- [Chroma 官方仓库：worker 编排器](https://github.com/chroma-core/chroma/tree/main/rust/worker/src/execution/orchestration)：CountOrchestrator、GetOrchestrator 与搜索过滤排序编排。
- [Chroma 官方文档：集合读操作](https://docs.trychroma.com/)：count、get、search 面向用户的语义说明。
- [Chroma 官方仓库：查询计划定义](https://github.com/chroma-core/chroma/tree/main/rust/types/src/execution)：Count/Get/Search plan 与 ReadLevel 的类型定义。

## 与主核 / AI 的关系

**其一，按操作类型静态分派，让热路径保持最短。** 主核的读入口通常收敛到一个执行器再按语句类型分派；Chroma 把分派前移到 HTTP handler 与门面方法，Count 得以完全不长出过滤与排序能力。对 agent 工具设计而言，把「计数」「取记录」「语义搜索」做成三个独立工具，比做一个带 mode 参数的万能工具更不容易串味。

**其二，横切策略要集中，否则必然漂移。** 鉴权、metering、scorecard 在三条路上各写一遍，结果搜索的 scorecard 标签还没统一。给 agent 设计多工具接口时，配额、鉴权、审计应放进不可绕过的中间件，而不是让每个工具自己记得调用。

**其三，读位点是共享不变式，结果组织才是分派维度。** 三条路都钉在同一个 `log_upper_bound_offset` 上，差别只在「读到什么」。这提示 agent 系统在多读模式下应共享一致性位点，而不是为每个模式各造一套快照语义。

**其四，返回类型应当表达能力边界。** `CountResponse = u32` 用类型告诉调用方「这里没有记录体」，比返回一个空壳结构体更诚实。接口设计应让「这个工具能返回什么」在类型层面可见。

**其五，批量载荷换吞吐要算清合并代价。** Search 一次带多个 payload、并发展开，但跨分片的 Score 注入与字节取最大值都是实打实的复杂度。agent 批量工具同理：批得越大，合并阶段越需要明确的不变式，否则结果会悄悄错位。
