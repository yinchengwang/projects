---
project: chroma
feature: service-frontend
title: ServiceBasedFrontend 的服务发现与转发
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [ServiceBasedFrontend, retryable_push_logs, get_read_plan, fan_out_get, validate_collection_scope, try_from_config]
  - path: rust/frontend/src/executor/mod.rs
    symbols: [Executor, count, get, knn, search]
  - path: rust/log/src/log.rs
    symbols: [Log, implementation_name, supports_conditional_transactions, scout_logs, push_logs]
  - path: rust/sysdb/src/sysdb.rs
    symbols: [SysDb, GrpcSysDb]
  - path: rust/frontend/src/impls/mod.rs
    symbols: [Frontend]
  - path: rust/frontend/src/config.rs
    symbols: [FrontendConfig]
---

# ServiceBasedFrontend 的服务发现与转发

## 先讲个场景

你在本地用 `chroma` 的 Python 客户端建了一个集合，然后往里 `add` 十条记录。从客户端看，这只是一次 HTTP POST；但如果你把 rust frontend 的日志级别调到 debug，会看到这条请求在进程里换了三次"收件人"：先是 axum handler 把它解成一个 `AddCollectionRecordsRequest`，然后 `ServiceBasedFrontend::add` 把 ids、embeddings、documents、metadatas 逐列拆开、校验维度、转成 `OperationRecord`，最后把它交给 `log_client.push_logs` 发往下游。集合的元数据呢？不在这一条路上：它走的是 `sysdb_client`。查询呢？`get` / `query` / `search` 既不读本地 SQLite，也不碰日志本身，而是把整张算子树交给 `executor`，由 worker 上的 `QueryExecutor` 执行。

于是你面对三个问题。

**第一，frontend 到底存不存数据。** 答案是"看装配"：`rust/frontend/src/impls/mod.rs` 里 `pub type Frontend = ServiceBasedFrontend`，而 `ServiceBasedFrontend` 只是一个持有五个客户端句柄的编排器。它自己不写磁盘、不建 HNSW 图、也不解析 parquet fragment。唯一的本地状态是 `collections_with_segments_provider` 里的缓存和几个 `Arc<Metrics>` 计数器。换句话说，"前端层可以换成内存实现而不改接口契约"这件事是成立的——只要有人提供另一组 `Executor` / `SysDb` / `Log` 的实现，上层 handler 一行都不用改。

**第二，为什么一次 add 会重试。** `add` 外面套了一层 `backon` 的 `retry`，`when` 条件只认 `PushLogsError::Backoff`。这个错误不是网络超时，而是下游日志服务告诉调用方"我在 compaction，稍后再来"。重试最多五次，因子 2.0，最小 100 毫秒、最大 5 秒，带 jitter。也就是说 frontend 不自己决定"什么时候该重试"，它只认下游给出的那一个枚举变体。

**第三，读请求为什么会被拆成多份。** `get` 在真正执行前先问 `record_segment.num_shards()`。如果大于一，它会给每个 shard 复制一份计划，把 `shard_index` 改成不同值，用 `futures::future::try_join_all` 并发发出去，再把结果按顺序拼回来。客户端只发了一次读，frontend 却在内部做了扇出。这一页要把这条"handler → 门面 → 三个下游 → 具体后端"的转发链、扇出与重规划的细节、以及哪些能力只有特定后端组合才有，一次讲清楚。

## 一句话职责

`ServiceBasedFrontend` 是 rust frontend 的业务门面：它把 v2 HTTP handler 交来的请求翻译成三类下游调用——读路径交给 `Executor`（本地执行器或到 worker 的 gRPC 执行器）、集合与租户元数据交给 `SysDb`、日志追加与位点侦察交给 `Log`——自己只负责校验、扇出、重试、重规划与计量，不持有任何持久化数据。

## 机制是什么

### 它解决什么

**一、给上层一张稳定的接口，把后端差异关在门面后面。** `ServiceBasedFrontend` 的字段里，`executor: Executor`、`log_client: Log`、`sysdb_client: SysDb` 三个都是枚举而不是具体类型。`Executor` 只有 `Distributed` 与 `Local` 两个变体；`Log` 有 `Sqlite`、`Grpc`、`InMemory` 三个变体，`SysDb` 同样有 gRPC 与本地实现。handler 面对的始终是同一个 `Frontend` 类型（也就是 `ServiceBasedFrontend` 的别名），至于 `get` 最终是走本机的 `LocalExecutor` 还是走 worker 的 `QueryExecutorClient`，由 `Executor` 枚举在 `count` / `get` / `knn` / `search` 四个方法里各做一次 `match` 决定。这个 `match` 就是"服务发现"的全部：它不查注册中心，而是配置在进程启动时把枚举变体定死。

**二、把失败语义翻译成调用方能处理的错误码。** 下游返回的不是一个笼统的 `Err`。`grpc_log::push_logs` 会把 tonic status 里的 backoff reason 解析成 `GrpcPushLogsError::BackoffCompaction` 或 `GrpcPushLogsError::Backoff`，frontend 的 `add` 只对后者重试；`get` 侧则把 `tonic::Code::NotFound` 与 `FailedPrecondition` 映射成 `StaleReadError::version_purged`，把普通的 executor 错误原样透传。这样上层能区分"再试一次"和"你手里的读令牌已经过期"两种完全不同的处置。

**三、把跨分片的一致性收敛到一处。** `fan_out_get` 的注释写得很直白：每个 shard 只看到一部分记录，所以不能把原始的 `offset` 直接推给单个 shard——某个 shard 上满足条件的记录可能比 offset 还少。做法是给每个 shard 发 `offset = 0`、`limit = offset + limit` 的请求，等所有结果回来后再在本地 `skip(offset).take(limit)`。`fan_out_knn` 类似：先把 `proj.distance` 临时改成 `true` 以便跨 shard 排序，每个 shard 返回各自 Top-k 后合并、排序、`truncate(fetch)`，最后如果调用方没要距离，再把 `distance` 抹成 `None`。这些"先将就下游、再还原语义"的动作，全在 frontend 一层完成。

### 它不解决什么

**不做鉴权、不做配额、不做计量决策。** 这些横切关注点在 HTTP handler 层完成；`ServiceBasedFrontend` 只往 `chroma_metering::with_current` 的上下文里塞数字——`log_size_bytes`、`pulled_log_bytes`、`query_embedding_count`、`return_bytes` 等——再在请求末尾 `close::<CollectionWriteContext>()` 或 `close::<CollectionReadContext>()` 并提交 `MeterEvent`。也就是说它负责"生产数据"，不负责"判断是否放行"。

**不保存数据副本。** 它持有的 `collections_with_segments_provider` 只是缓存集合与 segment 的元数据，`collections_with_segments_cache.remove(&collection_id)` 是它的失效动作。真正的记录在日志和 segment 里，真正的索引在 HNSW/SPANN provider 里，真正的元数据在 sysdb 里。

**不实现本地日志后端的 compaction 调度。** `try_from_config` 里只有当 `Log` 是 `Log::Sqlite` 时，才会构造 `LocalCompactionManager`、用 `system.start_component` 启动、再把 handle 交给 `sqlite_log.init_compactor_handle`。gRPC 日志的压缩由日志服务自己负责，frontend 只通过 `scout_logs` 观察位点。

### 上下游是谁

- **上游**：`FrontendServer` 的 axum handler 把请求解成 `AddCollectionRecordsRequest`、`GetRequest`、`QueryRequest`、`SearchRequest` 等类型，直接调用门面上的同名方法。
- **下游**：`Executor` 枚举（`Distributed` 走 worker gRPC，`Local` 在本进程执行）、`SysDb` 枚举（元数据与租户/数据库/集合 CRUD）、`Log` 枚举（追加、侦察位点、读取片段指针）。
- **旁支**：`CollectionsWithSegmentsProvider` 提供集合与 segment 的缓存视图；`chroma_metering` 提供按请求上下文的计量；`backon::ExponentialBuilder` 提供重试策略；`opentelemetry::global::meter("chroma")` 提供 `add_retries_counter` 等计数器。

## 数据结构长什么样

### ServiceBasedFrontend：十八个字段，五个句柄

结构体定义在 `service_based_frontend.rs` 开头附近，字段可以分成四组：

| 组 | 字段 | 类型 / 作用 |
|---|---|---|
| 下游句柄 | `executor` | `Executor`，读算子入口 |
| 下游句柄 | `log_client` | `Log`，日志追加与位点侦察 |
| 下游句柄 | `sysdb_client` | `SysDb`，元数据与 CRUD |
| 下游句柄 | `collections_with_segments_provider` | 集合与 segment 的缓存视图 |
| 策略 | `allow_reset`、`max_batch_size`、`default_knn_index`、`enable_schema` | 决定能力是否开放 |
| 策略 | `enable_log_scouting`、`enable_transactions` | 决定读路径是否侦察位点、是否允许条件事务 |
| 租户白名单 | `tenants_with_quantization_enabled`、`tenants_with_maxscore_enabled`、`tenants_with_token_bitmap_fts_enabled`、`tenants_with_transactions_enabled` | 按租户名或 `*` 打开特性 |
| 观测 | `metrics`、`retries_builder`、`min_records_for_invocation` | 计数器、重试策略、调用阈值 |

`tenant_list_contains` 是白名单判断的全部实现：`tenants.iter().any(|t| t == "*" || t == tenant_id)`。一个 `*` 就代表所有租户，这是 chroma 里反复出现的小约定。

### GetReadPlan：三个字段编码三种 OCC 读姿态

`GetReadPlan` 是私有结构，只有三个字段：

```rust
struct GetReadPlan {
    log_upper_bound_offset: i64,
    response_read_token: Option<OccReadToken>,
    stale_read_token: Option<OccReadToken>,
}
```

第一个字段是传给 executor 的排他上界；第二个是"这次读要回给调用方的新令牌"；第三个是"这次读必须保证可重放的旧令牌"。把两个令牌分开是关键：`Capture` 模式两个都设为同一个新令牌，`AtToken` 模式只设置 `stale_read_token`、不返回新令牌，`None` 模式两个都是 `None`。注释明确写着"读一个 token 不应该铸造或返回替代 token"。

<figure class="wiki-viz" data-viz="chroma-sbf-array-segments" data-kind="array-segments" data-title="service_based_frontend.rs 里的连续方法分段：按职责切成八段，每段标出它主要打到哪个下游"></figure>

### 扇出计划的改写规则

一次 `get` 如果被拆成多个 shard，每个 shard 拿到的 `Scan` 都会带 `shard_index` 与 `num_shards`；`Limit` 被改写成 `{ offset: 0, limit: original.limit.map(|l| l.saturating_add(original.offset)) }`。`search` 的改写更复杂：除了改 limit，还会往每个 payload 的 `select.keys` 里临时插入 `Key::Score`，以及 group-by 用到的 metadata key；等所有 shard 的结果合并完，`finalize_merged_payloads` 再做 group-by、排序、`skip/take`，最后把不是调用方要求的字段一个个抹掉。这一"注入—合并—抹除"的三段式，是 frontend 能在不改动 worker 算子的前提下支持跨 shard group-by 的原因。

### 扇出结果容器：合并发生在门面这一层

四种读各自有一个结果结构：`CountResult` 只有 `count` 与 `pulled_log_bytes` 两个数字，所以扇出后逐项相加即可；`GetResult` 里是 `ProjectionOutput { records }`，需要先按 shard 顺序把每份 `records` 拼起来，再在合并后的大向量上做真正的分页；`KnnBatchResult` 是二维结构，`results[i]` 对应第 i 个查询向量，合并时要按这个下标把各 shard 的候选并回同一个桶；`SearchResult` 则是 payload 列表，每个 payload 一个 `SearchPayloadResult`，收尾时还要重跑一次 group-by。这些容器都不是 frontend 定义的，而是 `chroma_types::operator` 里与 worker 共享的类型——正因为共享，frontend 才能直接把 worker 返回的结果拼起来而不做二次编解码。

### 重试计数器与条件事务开关

`Metrics` 里的计数器与 `GetReadPlan` 一样属于"小而关键"的结构：九个计数器按用途分成重试与计量两组，全部是 `Counter<u64>`，构造时通过 `opentelemetry::global::meter("chroma")` 拿到 meter 再逐个 build。条件事务的三个开关——全局的 `enable_transactions`、租户白名单 `tenants_with_transactions_enabled`、日志能力 `supports_conditional_transactions()`——本身不是结构体，而是散落在 `ServiceBasedFrontend` 字段与 `Log` 枚举方法上的布尔值；`ensure_conditional_*` 系列函数把三者拼成一个判定。这种"开关散落、判定集中"的布局，使得能力检查只有四个入口，但每个入口都同时受配置与后端实现约束。

## 怎么实现的

### 装配：try_from_config 把三个下游一次性定死

`ServiceBasedFrontend` 实现 `Configurable<(FrontendConfig, System)>`。入口 `try_from_config` 的顺序是：先按配置创建 `SqliteDb` 与 `LocalSegmentManager`（如果配置了）；然后 `SysDb::try_from_config`、`Log::try_from_config`；再从 log 取 `get_max_batch_size().await`；当日志是 `Log::Sqlite` 时额外启动 `LocalCompactionManager` 并把 handle 注入进去；接着构造 `CollectionsWithSegmentsProvider` 与 `Executor`；最后把所有东西交给 `ServiceBasedFrontend::new`。`retries_builder` 不是在配置里读的，而是在 `new` 里硬编码一套 `ExponentialBuilder::default().with_max_times(5).with_factor(2.0).with_max_delay(Duration::from_millis(5000)).with_min_delay(Duration::from_millis(100)).with_jitter()`。所以"重试几次"这件事在当前版本不是运维可调项。

### 三个下游门面各自的 match

`Executor` 定义在 `rust/frontend/src/executor/mod.rs`，是一个 `#[derive(Clone, Debug)]` 的枚举，两个变体 `Distributed(DistributedExecutor)` 与 `Local(LocalExecutor)`。它的四个方法 `count`、`get`、`knn`、`search` 签名相同：接收一个 plan 和一个 `replan_closure`，在 `match self` 里把调用转给对应变体。闭包的类型是 `Fn(tonic::Code) -> Fut`，`Fut` 产出 `Result<Plan, Box<dyn ChromaError>>`——也就是说，重规划的能力是 executor 契约的一部分，不只是 frontend 的本地逻辑。

`Log::implementation_name()` 返回静态字符串 `"sqlite"` / `"grpc"` / `"in-memory"`，`supports_conditional_transactions()` 只在 `Log::Grpc` 时返回真。这两个方法被 `ensure_conditional_transactions_supported` 系列函数用来做能力检查。

### 写路径：add 的四步与 backon 重试

`add` 的第一步是 `DatabaseName::new(database_name)`，数据库名不合法直接返回 `AddCollectionRecordsError::InvalidDatabaseName`。第二步是 `validate_embedding`，它从缓存拿集合，检查所有 embedding 长度是否一致；不一致返回 `ValidationError::DimensionInconsistent`；集合还没有维度且 `update_if_not_present` 为真时，会通过 `sysdb_client.update_collection` 把维度写回去，并把缓存条目移除。第三步 `to_records(ids, embeddings, documents, uris, metadatas, Operation::Add)` 把列式请求转成 `Vec<OperationRecord>` 并顺带算出 `log_size_bytes`。第四步是最关键的：构造一个闭包调用 `retryable_push_logs`，外面套 `.retry(self.retries_builder).when(|e| matches!(e, PushLogsError::Backoff))`，成功后再提交计量事件。整个写路径自己不碰磁盘。

### retryable_push_logs 的本地分支

`retryable_push_logs` 里有一段只在本地执行器下走的代码：`if matches!(self.executor, Executor::Local(_))`。它先从 provider 拿集合，若 `collection.schema` 为空就用 `Schema::try_from(&collection.collection.config)` 补一个，再调 `get_internal_hnsw_config_with_legacy_fallback(&collection.vector_segment)`，缺配置就返回 `MissingHnswConfiguration`；然后 `self.executor.validate_index(&collection)`，目的是"在提交更多日志之前拒绝一个读不懂的持久化索引"。gRPC 执行器下这段代码整段跳过，直接 `self.log_client.push_logs(tenant_id, database_name, collection_id, records, cmek, None)`。这就是"本地模式与分布式模式共用一条写路径，但本地多做一道校验"的真实形态。

### 读路径：get 里的 OCC 姿态判定

`get` 先取 `request.occ_read_mode()`，再把请求解构。`OccReadMode` 有三个变体：`None`、`Capture`、`AtToken(read_token)`。拿集合时调用 `get_collection_with_segments_for_tenant`，它在 provider 返回后额外做一次 `validate_collection_scope`：比对 `collection.tenant == tenant_id`，以及数据库名（如果请求带了）是否匹配。不匹配时打一条 warn 并返回 `GetCollectionWithSegmentsError::NotFound`，所以"其他租户的集合"与"不存在的集合"对外是同一个错误，不会泄漏存在性。

接着是 schema 检查、计量字段采集，然后判断是否需要侦察位点：`if self.enable_log_scouting && !matches!(occ_read_mode, OccReadMode::AtToken(_))` 才调 `log_client.scout_logs(..., 0)`。已有令牌的读不再侦察——因为它必须钉在令牌指定的位置上，不能前滚到最新位点。

### get_read_plan 的三个分支

`get_read_plan` 是一个纯函数，接收 `enable_log_scouting`、`occ_read_mode`、`scouted_log_upper_bound_offset`。`None`：开侦察时用侦察值，否则用 0，两个令牌都是 `None`。`Capture`：没开侦察直接返回 `StaleReadError::ReadTokenGenerationDisabled`；开了就用侦察值构造 `OccReadToken::try_new`，把同一个令牌放进 `response_read_token` 与 `stale_read_token`。`AtToken`：用令牌自己的 `log_upper_bound_offset()`，`response_read_token` 留空，`stale_read_token` 设为该令牌。`log_upper_bound_offset_to_i64` 还负责把 u64 转成 i64，超范围就报 `ValidationError::InvalidArgument`。

拿到计划后，如果有 `stale_read_token`，会先调 `validate_occ_read_snapshot(collection.log_position, read_token)`：集合的 compaction 位点已经追上或超过令牌位点时，返回 `StaleReadError::version_too_old`。执行失败再经 `map_occ_read_executor_error`：只有 gRPC 的 `NotFound` 与 `FailedPrecondition` 会被翻译成 `version_purged`，其他错误原样返回。

### fan_out_*：按 num_shards 展开的四种写法

四个 `fan_out_*` 函数结构相同、细节不同。`fan_out_count` 最简单：每个 shard 跑一个 `Count`，结果求和，连 `pulled_log_bytes` 也求和。`fan_out_get` 要改写 limit 并在合并后做 `skip/take`。`fan_out_knn` 要先强制 `distance = true`，每个 shard 返回后按 `KnnProjectionOutput` 的下标合并、按距离排序、`truncate(fetch)`，最后按原始请求决定是否抹掉距离。`fan_out_search` 最复杂：先把 payload 的 `select` 和 `limit` 保存下来，注入排序与分组需要的键，再并发执行，最后由 `finalize_merged_payloads` 统一收尾。四条路径都用 `futures::future::try_join_all` 等待所有 shard，任意一个失败整批失败。

### 重规划闭包：NotFound 时换一份 CAS 再试

每个 executor 调用都带一个闭包。以 `fan_out_count` 为例：闭包收到 `tonic::Code`，如果是 `NotFound`，先把 `collection_id` 从 `collections_with_segments_cache` 移除，再用 `get_collection_with_segments_for_tenant` 重新取一份 `CollectionAndSegments`，填入新的 `Scan`，返回给 executor 重跑。这个动作让 worker 在 segment 文件被挪走后，frontend 能自动刷新缓存而非把错误抛给客户端。`fan_out_get` 的闭包多一个分支：如果带着 `stale_read_token` 且收到 `NotFound`，直接返回 `StaleReadError::version_purged`，不再重规划——因为重规划会换到新快照，违背了令牌钉住旧位点的语义。

### knn 与 search 的模式分派

`orchestrate_knn` 在 worker 侧先跑 `KnnFilterOrchestrator` 得到 `matching_records`，然后看 `vector_segment.type`：`SegmentType::Spann` / `QuantizedSpann` 走 `SpannKnnOrchestrator` / `QuantizedSpannKnnOrchestrator`，其余走 `KnnOrchestrator`；每个查询向量都串一个 `ProjectionOrchestrator`，用 `stream::iter(...).buffered(32).try_collect()` 并发。全流程里 `ReadLevel::IndexAndWal` 是写死的，注释标注"Full consistency for KNN queries"。`orchestrate_search` 更进一步：根据 `QueryVector::Dense` / `Sparse` 和 segment 类型选四种 orchestrator 之一，再交给 `RankOrchestrator` 做排序与 group-by。frontend 这一侧只需要构造并发送 `KnnPlan` / `SearchPlan`，这些编排细节都属于 worker。

### 元数据操作：租户、数据库、集合全交给 sysdb

`create_tenant`、`get_tenant`、`update_tenant`、`create_database`、`count_databases`、`list_databases`、`get_database`、`get_databases_by_ids`、`get_database_by_id`、`list_collections`、`count_collections`、`get_collection`、`get_collection_by_crn`、`get_collection_by_id` 几乎都是一行转发：`self.sysdb_client.xxx(...).await`。`create_collection` 稍重：先调 `frontend_core::collection_ops::plan_create_collection` 把配置、schema、执行器类型、支持的 segment 类型、租户特性开关和默认 knn 索引算成计划，再交给 sysdb。`list_collections` 与 `get_collection` 在 `enable_schema` 打开时会对返回的每个集合做 `reconcile_schema_for_read()`，把持久化 schema 与运行时配置对齐。

### 条件事务支持检测

`ensure_conditional_transactions_supported` 与 `ensure_conditional_commit_supported` 各有"全局"和"按租户"两个版本。逻辑都是三段：先看 `enable_transactions` 或白名单是否允许，不允许返回 `TransactionsDisabled`；再问 `log_client.supports_conditional_transactions()`，为假则返回 `UnsupportedLogImplementation` 或 `TransactionsNotSupported`，并把 `implementation_name()` 放进错误里；否则通过。`should_enable_transactions_for_tenant` 里的判断是 `self.enable_transactions || tenant_list_contains(...)`，也就是全局开关与白名单是"或"的关系。

### reset 与 delete_database 的例外

`reset` 先检查 `allow_reset`，然后依次清缓存、`executor.reset()`、`sysdb_client.reset()`、`log_client.reset()`——四个下游状态一起清。`delete_database` 则分叉：如果 `executor` 不是 `Local`，直接 `sysdb_client.delete_database` 返回；本地模式下要多做一段：先列出该数据库的所有集合与 segment，删数据库，逐个移除缓存条目，再调 `executor.delete_segments(&segments)`；即使索引清理失败也只打 warn，返回成功，并把后续清理交给后台事务。注释明确说这是为了避免"这次请求顺带处理其他数据库的待办工作"。

### fork：先复制日志，再复制元数据

`retryable_fork` 是 frontend 里少数同时调用两个下游的方法。它先用 `get_cached_collection_for_tenant` 拿源集合并从 schema 里取出 `cmek`，然后调 `self.log_client.fork_logs(...)` 得到 `log_offsets`，把其中的 `compaction_offset` 与 `enumeration_offset` 一起交给 `self.sysdb_client.fork_collection(...)`，让目标集合从这两个位点开始自己的日志与索引生命周期。返回后还会做一次 `reconcile_schema_for_read()` 并用 `set_collection_with_segments` 把新集合写进缓存。顺序不能反：元数据的 fork 需要日志已经复制完成，否则目标集合会指向一个不存在的位点区间。

`fork_collection` 在它外面又套了一层 backon，但策略和 `add` 不同：它用 `self.collections_with_segments_provider.get_retry_backoff()` 作为退避器，`when` 条件是 `e.code()` 属于 `ErrorCodes::FailedPrecondition` 或 `ErrorCodes::Unknown`。注释说明"传输层错误会表现为 unknown，也应该重试"。也就是说，frontend 里至少有两种重试策略——写日志用 `retries_builder`，fork 用 provider 提供的退避器——差别来自失败原因是 compaction 争用还是成员变更。

### 条件提交：把 OCC 读令牌翻译成写条件

`conditional_commit_append` 展示了读与写在门面里如何接合。它先调 `validate_conditional_commit_scope` 校验租户、数据库和集合范围，再逐条对 `request.buffered_writes` 调 `validate_buffered_write_for_commit`，然后把每条写转成 `OperationRecord`，按 `WriteAction` 把日志字节数累加进 `ConditionalCommitWriteMetering`。真正的关键在 `conditional_commit_observed_offset(...)`：它把请求里调用方带来的预期位点与当前日志状态核对后，产出一个 `observed_log_offset`，构造出 `PushLogsCondition { observed_log_offset, read_ids: request.read_ids }`。随后 `push_logs_with_result(...)` 带着这个 condition 发给日志服务，日志服务在提交时再比对一次——frontend 只负责翻译，不亲自裁决冲突。

成功后它还会比对 `push_result.record_count` 与 `expected_record_count`，不一致只打 warn，不回滚；如果有读 metering，则手动构造 `CollectionReadContext` 并把开始时间存进去。这条路径把 `GetReadPlan` 里那个 `OccReadToken` 的语义接到了写侧：读的时候铸造令牌，写的时候把令牌里的位点变成 condition，冲突检测的责任落在日志服务。

### indexing_status：用侦察位点算索引进度

`indexing_status` 是 frontend 直接拿日志位点做运营指标的例子。它先取集合的 `num_indexed_ops`，再调 `self.log_client.scout_logs(&collection.tenant, database_name, collection_id, 0)`，把返回值 `saturating_sub(1)` 当作枚举位点 `total_ops`；未索引条数是 `total_ops.saturating_sub(num_indexed_ops)`，进度是两者相除；`total_ops == 0` 时进度直接记 1.0。这条路径不查 worker、不读 segment，只靠日志服务暴露的位点就回答了"还有多少记录没进索引"。

它同时说明 `scout_logs` 在 frontend 里有三种用法：给普通读定上界、给 `Capture` 模式铸造 OCC 令牌、给运维接口算索引滞后。同一个下游方法，三种语义——这也是为什么 `enable_log_scouting` 这个名字取的是"侦察"而不是"读位点"。

### delete：带 where 时先侦察再写删除记录

`delete` 在三种写操作里最复杂：`retryable_delete` 当 `r#where` 存在时会先走一遍读路径——拿集合、做 schema 的 `is_metadata_where_indexing_enabled` 检查、在 `enable_log_scouting` 为真时 `scout_logs` 拿位点、构造 `Get` 计划并通过 `executor.get` 找出要删的 id。换句话说，"按条件删除"在 frontend 里被拆成一次读加一次写：读负责把 where 谓词变成具体 id 集合，写负责把这些 id 包装成 `Operation::Delete` 的 `OperationRecord` 推给日志。若 `where` 为空，这段读整个跳过。写完之后同样套 backon 重试，只看 `PushLogsError::Backoff`，最后提交 `CollectionWrite` 计量事件。这也是 `healthcheck` 之外 frontend 唯一同时碰 executor 与 log 的写路径。

### healthcheck：门面自己回答就绪状态

`healthcheck` 只有三行：构造 `HealthCheckResponse`，两个字段分别取 `self.executor.is_ready().await` 与 `self.log_client.is_ready()`。它把"执行器可用吗"和"日志可用吗"两个问题各问一次，结果原样交给 f01 讲过的 system 路由。这里的 `is_ready` 不是 frontend 自己定义的 trait 方法，而是 `Executor` 与 `Log` 各自实现的同名方法——frontend 只是把两个下游的就绪状态拼成一个 HTTP 响应体。这也是为什么 f01 里说"心跳绕过鉴权、健康检查要问后端"：后者问的正是这两个枚举句柄。

### 计数器的生命周期

九个计数器都在 `new` 里一次性 build，之后不再重建；`add` 每次从 `retries: Arc<AtomicUsize>` 读取本请求的真实重试次数再上报，而不是把重试次数塞进返回值。这样即使一次请求最终失败，已经发生的重试也会留痕。计量事件则走另一条通道：`chroma_metering::with_current` 在请求上下文里累加字节数与计数，`close::<...Context>()` 后构造 `MeterEvent` 异步提交。两条通道彼此独立——OTel 计数器回答"发生了多少次"，meter 事件回答"谁在什么租户下写了多少字节"。把这两类数据分开，是 frontend 在可观测性上做的一个明确切分。

### 计量与计数器

`Metrics` 结构体里有九个 `Counter<u64>`：五个重试计数（`fork_retries`、`delete_retries`、`add_retries`、`update_retries`、`upsert_retries`）和四个计量事件计数（`metering_events_sent.fork` / `.read` / `.write` / `.external_read`）。`add` 里用 `AtomicUsize` 统计实际重试次数，再 `add(retries.load(Ordering::Relaxed), &[])` 上报。这些计数器是 frontend 唯一自己持有的"数据"——不是业务数据，而是观测数据。

## 一次操作里数据怎么变

以一次跨两个 shard 的 `get(ids=[a,b], where=None, offset=5, limit=10)` 为例：

1. handler 解出 `GetRequest`，`occ_read_mode()` 返回 `None`；`DatabaseName::new` 校验通过。
2. provider 返回一份 `CollectionAndSegments`；`validate_collection_scope` 确认 tenant 与 database 匹配。`num_shards()` 返回 2。
3. `enable_log_scouting` 为真且不是 `AtToken`，于是 `scout_logs(..., 0)` 返回上界 42。`get_read_plan` 产出 `{42, None, None}`，没有令牌校验。
4. 构造 `Get { scan: Scan { ..., shard_index: 0, num_shards: 1, log_upper_bound_offset: 42 }, filter, limit: {5, 10}, proj }`。注意第一次构造用的是 `num_shards: 1`。
5. `fan_out_get` 看到 `num_shards = 2`，把计划复制两份，`shard_index` 分别设为 0、1，`num_shards` 设为 2；每份的 limit 改写为 `{offset: 0, limit: 15}`。
6. 两个 executor 调用并发发出。worker 侧 `orchestrate_get` 把 protobuf 转成 `Scan`，构造 `GetOrchestrator` 并 `run(system)`，返回各自的前 15 条记录与 `pulled_log_bytes`。
7. 若某个 shard 返回 `NotFound`，闭包把集合从缓存移除、重新取一份 CAS、把 `shard_index` / `num_shards` 填回去再让 executor 重试；其余 shard 的结果先等着。
8. 两份结果按 shard 顺序拼接成 `merged_records`，累加 `pulled_log_bytes`，再 `skip(5).take(10)` 得到客户端要的那 10 条。投影按 `include` 裁剪，转成 `GetResponse`。
9. 计量上下文写入 `fts_query_length = 0`、`metadata_predicate_count = 0`、`query_embedding_count = 0`、`pulled_log_bytes`、`return_bytes`，提交 `MeterEvent::CollectionRead`。

整个过程里 frontend 没有读过一条日志、没有打开一个 blockfile——它只发计划、收结果、做合并。

把这条轨迹和写路径对比，差异很清楚：读请求会先侦察位点、构造 OCC 计划、按 shard 展开、最后在门面里合并分页；写请求只校验维度、转记录、推日志、按 Backoff 重试。读的复杂度集中在"如何把一份请求拆成多份再拼回去"，写的复杂度集中在"如何把下游的拒绝语义分类"。两者共用的只有一件事：所有下游调用都通过枚举句柄发出，frontend 自己没有可持久化的业务状态。

还有一处容易忽略的细节：第 4 步构造的 `Scan` 里 `num_shards` 先写成 1，第 5 步 fan_out 才改成真实的 2。这不是笔误，而是让"单 shard 快路径"与"多 shard 扇出路径"共用同一份计划模板——`if num_shards <= 1` 成立时直接走一次 executor 调用，跳过后面所有复制与合并逻辑。

如果这次读带着 `OccReadMode::Capture`，第 3 步还会多出两件事：`get_read_plan` 用侦察到的位点 42 构造一个新的 `OccReadToken`，既放进 `response_read_token` 回给调用方，也放进 `stale_read_token` 钉住本次读；紧接着 `validate_occ_read_snapshot` 会比对集合的 `log_position`，一旦 compaction 已经追到或越过 42，整次读以 `version_too_old` 失败，连 executor 都不会被调用。换句话说，OCC 的"乐观"体现在它不加锁，但它对快照可重放性的检查是严格的——frontend 宁可拒绝，也不会悄悄前滚到更新的数据上。

<figure class="wiki-viz" data-viz="chroma-sbf-layer-graph" data-kind="layer-graph" data-title="同一次 get 在 handler、门面、下游门面、具体后端四层各有一份副本"></figure>

<figure class="wiki-viz" data-viz="chroma-sbf-trace-path" data-kind="trace-path" data-title="一次 add 的真实轨迹：走过的校验与重试点，以及被跳过的本地校验"></figure>

## 关键取舍

**把"服务发现"做成编译期枚举，而不是运行期注册中心。** `Executor` / `SysDb` / `Log` 三个枚举在 `try_from_config` 里一次性定死，之后每个请求只是 `match`。好处是没有额外的网络跳转与租约过期问题，坏处是改后端必须重启进程、改配置。对 chroma 这种" frontend 与 worker 成对部署"的形态，这个取舍是合理的。

**把跨 shard 的 offset/limit 合并放在 frontend，而不是 worker。** worker 的 `GetOrchestrator` 只需要知道"我这一个 shard 扫哪段"，不需要知道全局分页语义。代价是 frontend 必须完整重建一次投影与排序逻辑（`fan_out_search` 的注入—抹除尤其绕）。

**只认下游的 `Backoff` 错误做重试。**  网络抖动、 tonic 的 `Unavailable` 都不重试，避免把不可恢复的错误放大成五次请求。但这也意味着重试策略完全依赖日志服务能正确地把 compaction 标成 backoff reason。

**本地模式多一道 `validate_index`。** 本地单机部署时索引与日志在同一进程，一个损坏的持久化索引会让后续日志全部白写；分布式模式下索引在 worker，frontend 无从校验，干脆跳过。这是"同一门面、不同前置条件"的典型例子。

## 边界与常见误解

- **`Frontend` 不是 `ServiceBasedFrontend` 的 trait。** `impls/mod.rs` 里只有 `pub type Frontend = ServiceBasedFrontend`，是一个类型别名，不是可替换的动态接口。要替换实现必须改这个别名或重新装配枚举变体，不能靠运行时注入另一个 `impl Frontend` 的对象。
- **`enable_log_scouting` 不是 OCC 的开关。** 它只控制"读之前要不要去日志侦察上界"；`Capture` 模式在它为假时会直接报 `ReadTokenGenerationDisabled`，`AtToken` 模式在它为假时仍然可以用令牌里的位点读——只是拿不到新令牌。
- **`Supports conditional transactions` 只跟日志实现有关。** `supports_conditional_transactions()` 对 `Log::Grpc` 返回真，对 `Log::Sqlite` 和 `Log::InMemory` 返回假，即使 `enable_transactions` 全局开着也一样；错误里还会带上 `implementation_name()`。
- **`replan` 不等于"无限重试"。** 闭包只在 executor 契约里被调用，而且 `fan_out_get` 在带 stale token 时明确拒绝重规划；不要把它理解成任意错误都会重新拉一次集合。
- **`search` 的 pulled_log_bytes 取所有 payload 的最大值。** `orchestrate_search_batch` 里是 `pulled_log_bytes.into_iter().max()`，不是求和；而 `fan_out_count` / `fan_out_get` 里是求和。这两处口径不同，做容量估算时别混用。
- **读单个集合不等于绕过门面。** 即使 `num_shards() == 1`，`get` 仍然会构造 `Get` 计划、走 `Executor` 枚举、带一个重规划闭包；快路径只是跳过复制与合并，不跳过校验与位点侦察。
- **`allow_reset` 只管 reset，不管 delete_database。** `reset` 在 `allow_reset` 为假时返回 `ResetError::NotAllowed`，但 `delete_database` 没有这道检查；它的分支依据是 `executor` 是否为 `Local`，两者不能混为一谈。

<figure class="wiki-viz" data-viz="chroma-sbf-matrix-grid" data-kind="matrix-grid" data-title="执行器×日志实现的条件矩阵：哪些格子有本地索引校验、哪些格子支持条件事务"></figure>

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `rust/frontend/src/impls/service_based_frontend.rs` | `ServiceBasedFrontend`、`add`、`get`、`try_from_config` | 门面本体与全部转发方法 |
| `rust/frontend/src/executor/mod.rs` | `Executor` | 本地 / 分布式执行器的二选一 |
| `rust/log/src/log.rs` | `Log`、`supports_conditional_transactions` | 日志实现枚举与能力探测 |
| `rust/sysdb/src/sysdb.rs` | `SysDb`、`GrpcSysDb` | 元数据服务枚举与 gRPC 实现 |
| `rust/frontend/src/impls/mod.rs` | `Frontend` | 类型别名 |
| `rust/frontend/src/config.rs` | `FrontendConfig` | 装配参数 |

## 参考

- [Chroma 官方仓库（Rust frontend）](https://github.com/chroma-core/chroma/tree/main/rust/frontend)
- [Chroma 官方文档：架构与部署](https://docs.trychroma.com/docs/overview/introduction)

## 与主核 / AI 的关系

**对 agent 工程的一条启示：把"能力探测"做成显式枚举方法，而不是靠调用方猜。** `Log::supports_conditional_transactions()` 与 `implementation_name()` 让 frontend 能在发请求之前就拒绝不支持的操作，并把"是谁不支持"写进错误里。agent 在编排下游工具时同样需要这种自描述：工具能否做条件写、能否返回位点，应该在注册时就可见，而不是等一次失败再推断。

**对主核的对照：这一层相当于 PG 的 parts 之外的执行器调度面，但没有 `EXPLAIN`。** PG 能用 `EXPLAIN` 看到一次查询走了哪个节点、扫描了多少行；chroma 的 frontend 把 plan 发出去之后，调用方只能从 `pulled_log_bytes` 与 OTel 计数器反推执行情况。要把这套转发链做成可诊断的系统，缺的正是一张"这次请求用了哪个 executor 变体、侦察到哪个位点、扇出几个 shard"的运行期视图。
