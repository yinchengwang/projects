---
project: chroma
feature: worker-query
title: Worker QueryService 查询服务入口
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/server.rs
    symbols: [WorkerServer, is_ready, orchestrate_count, orchestrate_get, orchestrate_knn, orchestrate_search_batch, fetch_log, clone_dispatcher]
  - path: rust/worker/src/lib.rs
    symbols: [query_service_entrypoint, CONFIG_PATH_ENV_VAR, WorkerServer, set_dispatcher]
  - path: rust/worker/src/execution/orchestration/get.rs
    symbols: [GetOrchestrator]
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator]
  - path: rust/worker/src/execution/orchestration/knn_filter.rs
    symbols: [KnnFilterOrchestrator]
  - path: rust/worker/src/execution/orchestration/rank.rs
    symbols: [RankOrchestrator, RankOrchestratorOutput]
---

# Worker QueryService 查询服务入口

## 先讲个场景

你在 chroma 里调一次 `collection.query(query_embeddings=[v1, v2, v3], n_results=10)`，客户端发的是一个 HTTP 请求，frontend 把它翻译成一个 `KnnPlan` 用 gRPC 发往 worker。如果你在 worker 上打开 tracing，会看到这个请求并没有被"一次函数调用"处理掉：它先跑了一个 `KnnFilterOrchestrator` 找出满足 where 条件的记录，然后针对三个查询向量各起一条任务，每条任务内部串着 `KnnOrchestrator` 与 `ProjectionOrchestrator`，最后三条结果交给 `RankOrchestrator` 排序。一个请求，在这台机器上变成了至少六组编排任务。

这里有三个让人困惑的地方。

**第一，为什么是 worker 而不是 frontend 算。** frontend 那边明明也有 `Executor` 枚举、也能调 `get` / `knn`，但真正打开 blockfile、读 HNSW 图、拉日志片段的是 worker。`core/executor/mod.rs` 里的 `DistributedExecutor` 做的事是把 plan 序列化成 protobuf 发过来，仅此而已。

**第二，为什么一次 query 会展开成多条任务。** worker 的 `orchestrate_knn` 用 `stream::iter(...).buffered(32).try_collect()` 并发跑每条查询；`orchestrate_search` 也是同样模式，而且 payload 与 knn query 两层都会展开。这个 32 是硬编码的，不随配置变。

**第三，读的"位点上界"在哪里生效。** frontend 传过来一个 `log_upper_bound_offset`，worker 在 `fetch_log` 里先做 `validate_scan_log_upper_bound`：如果上界是负数报 `InvalidArgument`，如果集合的 `log_position` 已经追上或超过这个上界报 `FailedPrecondition`。这道检查保证读钉在旧快照上，不会因为 compaction 而前滚。

这一页要把 worker 的 gRPC 入口、四个 `orchestrate_*` 的分派、编排任务如何展开、以及就绪状态怎么驱动健康检查，一次讲清楚。

## 一句话职责

`WorkerServer` 是 chroma 的查询执行服务：它用 tonic 注册 `QueryExecutorServer`，把收到的 `CountPlan` / `GetPlan` / `KnnPlan` / `SearchPlan` 转成 `chroma_system::Orchestrator` 并投到 `Dispatcher` 上运行，再把结果序列化回 protobuf；自己只持有依赖装配与生命周期，不做具体算子。

## 机制是什么

### 它解决什么

**一、让查询执行与前端 API 彻底分离。** frontend 不需要知道 HNSW 图放在哪个对象存储路径、blockfile 缓存怎么预热、SPANN 和 HNSW 的分派条件是什么；它只发一个 plan。worker 的 `WorkerServer` 持有 `hnsw_index_provider`、`blockfile_provider`、`spann_provider`、`log`、`sysdb`、`fragment_fetcher`、`bloom_filter_manager` 这些真正的执行依赖，并按 plan 类型组合它们。这个边界让 frontend 与 worker 可以独立部署、独立扩缩。

**二、把"一次读"建模成可并行的任务图。** `CountOrchestrator`、`GetOrchestrator`、`KnnFilterOrchestrator`、`KnnOrchestrator`、`SpannKnnOrchestrator`、`QuantizedSpannKnnOrchestrator`、`SparseKnnOrchestrator`、`ProjectionOrchestrator`、`RankOrchestrator` 九个编排器在 `server.rs` 的 import 列表里被一次性引入，每个负责一段可独立调度的计算。`orchestrate_knn` 先跑过滤编排器拿到 `matching_records`，再为每个查询向量串起 KNN 与投影两条编排；`orchestrate_search` 再多一层：knn query 并发跑完后再跑 `RankOrchestrator` 做合并排序与 group-by。这套结构天然支持"一个请求展开成几十条并发任务"。

**三、把就绪状态与 gRPC 服务绑定。** `run` 里起一个每毫秒 tick 的循环，反复调用 `worker.is_ready()`，为真后调用 `health_reporter.set_serving::<QueryExecutorServer<WorkerServer>>()`。`is_ready()` 只有一行：`self.log.is_ready()`。也就是说，worker 对外的健康状态只取决于日志后端是否就绪；dispatcher、provider 没就绪不会反映在这个探针上。

### 它不解决什么

**不做鉴权、不做租户隔离决策。** `WorkerServer` 没有 `auth` 字段，也不检查 token。租户与数据库的合法性由 frontend 在构造 plan 时用 `validate_collection_scope` 校验；worker 只信任传进来的 `ScanOperator`。

**不做查询优化。** frontend 发来的 `GetPlan` / `KnnPlan` 已经是一棵定好的算子树；worker 不重写谓词、不改 fetch 数量、不选索引类型之外的执行策略。唯一的"分派"是看 `vector_segment.type` 决定用 HNSW 还是 SPANN 编排器。

**不负责 compaction。** 压缩由独立的 `compaction_service_entrypoint` 与 `CompactionManager` 处理，和查询服务共用同一个 `QueryServiceConfig` 配置文件但跑在不同的二进制入口里。worker 只读日志，不回收日志。

### 上下游是谁

- **上游**：frontend 的 `DistributedExecutor` 通过 `QueryExecutorClient` 发 gRPC；`QueryExecutor` trait 由 `chroma_types::chroma_proto::query_executor_server` 生成。
- **下游**：`Log`（读日志片段）、`SysDb`（元数据兜底，字段名为 `_sysdb`）、`BlockfileProvider`（元数据/记录 segment）、`HnswIndexProvider`、`SpannProvider`、`FragmentFetcher`（直接读对象存储 fragment）、`BloomFilterManager`（布隆过滤加速）。
- **调度**：`System` 与 `ComponentHandle<Dispatcher>` 来自 `chroma_system`；每个编排器 `run(system)` 把任务投递到 dispatcher。

## 数据结构长什么样

### WorkerServer：装配好就不再改的字段集合

`WorkerServer` 结构体在 `server.rs` 开头，字段可以分成四组：

| 组 | 字段 | 作用 |
|---|---|---|
| 系统 | `system: System`、`dispatcher: Option<ComponentHandle<Dispatcher>>` | 任务调度与生命周期 |
| 服务 | `log: Log`、`_sysdb: SysDb` | 日志读取；sysdb 目前只保留不用 |
| Provider | `hnsw_index_provider`、`blockfile_provider`、`spann_provider` | 三类索引与 segment 的访问入口 |
| 配置 | `port`、`grpc`、`fetch_log_batch_size`、`fetch_log_concurrency`、`bounded_wal_limit`、`bruteforce_candidate_limit`、`use_fragment_fetch`、`fragment_fetcher`、`collections_for_fragment_fetch`、`bloom_filter_manager`、`shutdown_grace_period` | 决定每次读怎么展开 |

`fetch_log_batch_size` 与 `fetch_log_concurrency` 一起决定 `FetchLogOperator` 一次拉多少日志、用几个并发；`bounded_wal_limit` 控制 `ReadLevel::IndexAndBoundedWal` 下最多扫多少条未索引日志；`bruteforce_candidate_limit` 是过滤阶段暴力扫描的上限。这些值都从 `QueryServiceConfig` 读取，没有硬编码默认值（除了测试里手写的 100 / 10 / 250 / 50000）。

### FetchLogOperator：位点上界的落点

`fetch_log` 方法构造的 `FetchLogOperator` 有八个字段，最值得注意的是三个：

```rust
start_log_offset_id: u64::try_from(collection.log_position + 1).unwrap_or_default(),
log_upper_bound_offset: (log_upper_bound_offset > 0).then_some(log_upper_bound_offset as u64),
fragment_fetcher: self.fragment_fetcher_for_collection(collection_id),
```

起点是集合已 compaction 位置的下一条，上界来自 frontend 传来的 OCC 位点。注释强调"用传入的 log position 查询对正确性至关重要"——因为 compaction 是异步的，集合的 `log_position` 会往后走，而读必须钉在请求带来的那个位置上。`validate_scan_log_upper_bound` 则拒绝两类非法输入：负数上界，以及集合位点已经追上或超过上界的陈旧读。

<figure class="wiki-viz" data-viz="chroma-wq-space-scale" data-kind="space-scale" data-title="一次 query 的规模展开：查询向量数、payload 数与 buffered(32) 并发上限如何叠加"></figure>

### 编排器的共同形状

九个编排器都实现 `chroma_system::Orchestrator` trait，构造时接收自身需要的 provider、一个 `ComponentHandle<Dispatcher>`、一个数字 1000（源码里统一标注 `// TODO: Make this configurable`，语义是任务队列上限之类），再加若干业务参数；调用 `run(self.system.clone())` 后异步返回 `Result<Output, Box<dyn ChromaError>>`。这个统一形状让 `server.rs` 的四个 `orchestrate_*` 方法可以只用"构造 + run + 转换错误"三步写完。

### GrpcConfig：消息大小的守护者

`WorkerServer` 持有的 `grpc: GrpcConfig` 在 `run` 里被用两处：`max_concurrent_streams` 限制 tonic 的并发流数量，`max_decoding_message_size` 与 `max_encoding_message_size` 限制单条 gRPC 消息的大小。这两项对向量搜索很关键——一次 knn 请求可能携带几十个高维 embedding，`KnnPlan` 序列化后的体积远超普通 REST 请求；如果把解码上限设得太小，大批量查询会在 tonic 层就被拒，根本到不了编排器。debug 构建下的 `DebugServer` 也套了同样的两个上限。

### ReadLevel：读哪部分数据的四档

`CountPlan` 与 `SearchPlan` 都带一个 `read_level` 字段，从 protobuf 转成内部的 `chroma_types::plan::ReadLevel`。测试里能看到四档：`IndexOnly`（只读已建索引）、`IndexAndWal`（索引加全部未索引日志）、`IndexAndBoundedWal`（索引加有上限的日志）。`orchestrate_knn` 把 `ReadLevel::IndexAndWal` 写死，注释说这是为了 "Full consistency for KNN queries"；`orchestrate_search` 则用请求里传来的 read_level。这个枚举决定了 `FetchLogOperator` 到底会拉多少日志，是"读得多但快"与"读得全但慢"之间的开关。

### 编排输出容器

`CountResult` 只有 `count` 与 `pulled_log_bytes`；`GetResult` 是 `pulled_log_bytes` 加 `ProjectionOutput { records }`；`KnnBatchResult` 是 `pulled_log_bytes` 加 `results: Vec<KnnProjectionOutput>`，下标对应查询向量；`RankOrchestratorOutput` 则是 `result` 与 `pulled_log_bytes` 的组合。这些容器都在 `chroma_types::operator` 里定义，frontend 与 worker 共享——正因为共享，`orchestrate_*` 末尾的 `TryInto` 才能直接把它们转回 protobuf，不需要手工逐字段搬运。

## 怎么实现的

### 启动：query_service_entrypoint 把 dispatcher 交给 server

入口在 `rust/worker/src/lib.rs`。`query_service_entrypoint` 先从环境变量 `CONFIG_PATH` 读配置路径，失败则退回 `RootConfig::load()`；取 `config.query_service` 后初始化 OTel tracing；创建 `System` 与 `Dispatcher::try_from_config`，用 `system.start_component(dispatcher)` 拿到 handle；再用 `WorkerServer::try_from_config(&(config, system.clone()), &registry)` 装配服务；`worker_server.set_dispatcher(dispatcher_handle.clone())` 把 handle 塞进去。最后 `tokio::spawn` 起 `WorkerServer::run`，等它结束后依次停 dispatcher、停 system。这条生命周期链很短，但顺序不能乱：dispatcher 必须先于 server 存在，否则 `clone_dispatcher()` 会返回 `Status::internal("Dispatcher is not initialized")`。

### try_from_config：九个依赖的一次性装配

`WorkerServer` 的 `Configurable` 实现按顺序创建：sysdb、log、storage，再由 storage 派生 blockfile provider、hnsw provider、usearch cache 与 provider、spann provider；然后把配置里的 `collections_for_fragment_fetch` 字符串逐个解析成 `CollectionUuid`，非法 UUID 用 `InvalidCollectionUuidError` 报出去。是否需要 `FragmentFetcher` 由 `use_fragment_fetch || !collections_for_fragment_fetch.is_empty()` 决定；开了却没配 `fragment_storage` 时只打一条 warn 并禁用，不报错。`BloomFilterManager` 的构造用 `.ok()` 吞掉错误，也就是说 bloom 过滤是可选增强，失败不影响查询服务启动。

### run：tonic 服务栈与优雅退出

`run` 把监听地址写成 `[::]:{port}`，用 `Server::builder()` 依次加 `tonic_health` 的 health service、`QueryExecutorServer::new(worker.clone())`，并给后者设置 `max_decoding_message_size` / `max_encoding_message_size`。debug 构建下额外加一个 `DebugServer`，提供 `get_info` 与 `trigger_panic` 两个诊断接口。`serve_with_shutdown` 的 future 监听 SIGTERM，收到后等 `shutdown_grace_period`，期间注释明确说 gRPC 调用仍然可以成功，靠 memberlist 更新让客户端停止发新请求。服务结束后关闭 blockfile provider 的缓存，并给 pprof server 发关闭信号。

### QueryExecutor 的四个入口

`impl QueryExecutor for WorkerServer` 只有四个方法，每个都是一行：`count` → `orchestrate_count`，`get` → `orchestrate_get`，`knn` → `orchestrate_knn`，`search` → `orchestrate_search_batch`。真正的工作在 `orchestrate_*` 里。这层薄实现说明 gRPC trait 与内部编排器之间是有意解耦的——换一个协议层（比如以后加 HTTP）不必改编排逻辑。

### count 与 get：单编排器的直通路径

`orchestrate_count` 把 protobuf `CountPlan` 转成 `ReadLevel` 与 `Scan`，调 `fetch_log` 得到 `FetchLogOperator`，构造 `CountOrchestrator` 并 `run`，返回 `{ count, pulled_log_bytes }`。`orchestrate_get` 多两步：把 `FilterOperator` 与 `LimitOperator` / `ProjectionOperator` 转成内部类型，构造 `GetOrchestrator`，把返回的 `records` 逐条 `TryInto` 回 protobuf。两条路径都只起一个编排器，没有并发展开；它们的复杂度在编排器内部（日志拉取与 segment 扫描），不在 server 这一层。

### knn：两阶段与 segment 类型分派

`orchestrate_knn` 先跑 `KnnFilterOrchestrator`，用 `ReadLevel::IndexAndWal` 拿全一致性的 `matching_records`。`pulled_log_bytes` 从这里取。随后按 `vector_segment.type` 分两路：`Spann` / `QuantizedSpann` 分别走对应编排器，其余走 `KnnOrchestrator`。每个查询向量都串一个 `ProjectionOrchestrator`，把距离对应的记录投影成最终输出。两条分支都用 `stream::iter(futures).buffered(32).try_collect::<Vec<_>>()` 并发。空 embeddings 与未初始化集合都提前返回默认值，避免下游因缺维度报错。

### search：两层展开加排序编排

`orchestrate_search` 对单个 payload 工作：先过滤，再根据 `QueryVector::Dense` / `Sparse` 与 segment 类型选四种 KNN 编排器之一，所有 knn query 用 `buffered(32)` 并发；结果交给 `RankOrchestrator`，它同时接收 filter 输出、knn 结果、rank 规则、group_by、limit、select 和集合信息。`orchestrate_search_batch` 再把多个 payload 也用 `buffered(32)` 并发，最后 `pulled_log_bytes` 取所有 payload 的最大值而不是求和。这两层展开就是"一次 query 变成多条任务"的源头。

### 错误转换与就绪探针

所有编排错误都走 `Status::new(err.code().into(), err.to_string())`，把 chrome error 的码映射成 gRPC 码。`clone_dispatcher` 在 dispatcher 未初始化时返回 internal。`is_ready` 只看 `log.is_ready()`；`run` 里的毫秒级轮询在它为真后设置 serving 状态。这三者合起来，构成了 worker 对外的全部"自我报告"。

## 一次操作里数据怎么变

以一次 `knn` 请求（三个查询向量、集合的 vector segment 是 HNSW）为例：

1. frontend 的 `DistributedExecutor` 把 `KnnPlan` 序列化，通过 `QueryExecutorClient::knn` 发过来；tonic 解码成 `Request<KnnPlan>`。
2. `WorkerServer::knn` 一行转发到 `orchestrate_knn`；`clone_dispatcher()` 拿到 dispatcher handle，`system` clone 一份。
3. protobuf 的 `ScanOperator` 经 `Scan::try_from` 变成内部 `Scan`，`log_upper_bound_offset` 取出来；`fetch_log` 先跑 `validate_scan_log_upper_bound`。
4. `FetchLogOperator` 以 `collection.log_position + 1` 为起点、以上界为终点构造，附带 `fragment_fetcher` 与并发度 10（测试值）。
5. `KnnFilterOrchestrator::new(...)` 接收 blockfile provider、dispatcher、hnsw provider、batch size 1000、集合、fetch_log、filter、`ReadLevel::IndexAndWal`、bounded WAL 上限等，`run(system)` 后返回 `matching_records`。
6. 检查 `knn.embeddings` 非空且集合已初始化；对三个向量各生成一条 future，内部依次 `KnnOrchestrator::run` 与 `ProjectionOrchestrator::run`。
7. `buffered(32)` 并发执行三条 future，`try_collect` 收齐；任一失败整批返回 gRPC 错误。
8. 组装 `KnnBatchResult { pulled_log_bytes, results }`，经 `TryInto` 转成 protobuf `KnnBatchResult` 返回。

从头到尾，`WorkerServer` 自己没有打开一个文件；它只是把 plan 拆成编排器、投到 dispatcher、收结果。

换成 `search` 请求，轨迹多出两层：每个 payload 都跑一遍"过滤 → knn query 并发 → RankOrchestrator"，而多个 payload 之间又是一层 `buffered(32)`。假如有 4 个 payload、每个 3 个 knn query，编排任务总数就是 4 次过滤 + 12 条 KNN + 12 条投影 + 4 次排序 = 32 条，正好填满一个并发窗口；再多就要排队。返回的 `pulled_log_bytes` 取四个 payload 的最大值，而不是把四次的日志字节累加。

错误路径同样值得走一遍：如果 `fetch_log` 发现集合的 `log_position` 已经等于请求带来的上界，`validate_scan_log_upper_bound` 返回 `FailedPrecondition`，tonic 直接把状态码传给 frontend，编排器根本不会被构造。如果 `clone_dispatcher()` 拿不到 handle（server 还没 `set_dispatcher`），返回 `Status::internal`。两种失败都在请求进入任务图之前被挡住，不会产生半途的孤儿任务。

`fetch_log` 里还有两个可选分支。其一，`fragment_fetcher_for_collection` 只在 `use_fragment_fetch` 为真或集合 UUID 出现在 `collections_for_fragment_fetch` 白名单里时返回 fetcher；开了却没配 `fragment_storage` 时，`try_from_config` 只打一条 warn 并把它设为 `None`，查询降级为普通日志读。其二，`bloom_filter_manager_for_collection` 会问 `is_enabled_for_collection(collection_id)`，只对打开布隆过滤的集合返回 manager。这两个对象都被塞进 `FetchLogOperator` 与下游编排器，但它们的缺席不会让请求失败——这是 worker 对"增强组件可降级"的明确设计。

四个 `orchestrate_*` 的错误转换完全一致：`Err(err) => Err(Status::new(err.code().into(), err.to_string()))`。也就是说，编排器内部的 chroma error 码被原样映射成 gRPC 状态码，frontend 侧 `map_occ_read_executor_error` 再按 `NotFound` / `FailedPrecondition` 做 OCC 语义的二次翻译。worker 不参与这层翻译，它只负责把错误码与消息如实带回去。

<figure class="wiki-viz" data-viz="chroma-wq-arch-layers" data-kind="arch-layers" data-title="worker 查询服务的分层位置：gRPC 入口、编排层、算子层与存储层"></figure>

<figure class="wiki-viz" data-viz="chroma-wq-sequence-diagram" data-kind="sequence-diagram" data-title="一次 knn 在 frontend、WorkerServer、编排器与存储之间的往返时序"></figure>

## 关键取舍

**把 1000 与 32 硬编码在 server 里。** 每个编排器的构造都传 1000，并发都写 `buffered(32)`，源码里统一留着 `// TODO: Make this configurable`。这让当前实现简单可预测，但大集合上的并发度不可调；要改必须改代码重编译。

**只以日志就绪作为健康判据。** `is_ready()` 不查 dispatcher、不查 provider。好处是探针极轻，坏处是 provider 缓存出问题时 worker 仍会被标记为 serving，请求进来才失败。

**search 的 pulled_log_bytes 取最大值。** `orchestrate_search_batch` 对多个 payload 只报最大的那份日志字节数，而不是总和。这与 count/get 的逐项求和不同，做容量估算时要注意口径。

**bloom filter 与 fragment fetch 都是可选增强。** 两者的构造失败都被降级（`.ok()` 或 warn + None），查询降级为全扫或走普通日志读，不会因为增强组件不可用而拒绝服务。

## 边界与常见误解

- **`WorkerServer` 不是"查询引擎"本体。** 它只做 gRPC 入口与编排器装配；真正的扫描、过滤、投影在 `execution/orchestration/` 目录的编排器里。
- **`_sysdb` 字段以下划线开头。** 它在 `try_from_config` 里被创建并保存，但当前查询路径不用它；不要以为每次 query 都会回查 sysdb。
- **`is_ready()` 只看日志。** dispatcher 没 set、provider 缓存打不开时，健康探针仍可能返回 serving。
- **`buffered(32)` 不是配置。** 它是 `orchestrate_knn` / `orchestrate_search` 里写死的并发上限，调整要改源码。
- **debug 构建才有 DebugServer。** `trigger_panic` 与 `get_info` 只在 `cfg(debug_assertions)` 下注册，release 二进制里打这些接口会 404/UNIMPLEMENTED。
- **`ReadLevel` 不是所有入口都能选。** `orchestrate_knn` 写死 `IndexAndWal`，只有 count/search 从请求里读 `read_level`；想让 knn 只读索引不能靠请求参数做到。
- **`GrpcConfig` 的消息上限会挡住大批量查询。** 几十个高维 embedding 的 `KnnPlan` 若超过 `max_decoding_message_size`，请求在 tonic 解码阶段就被拒，不会进入任何编排器。
- **`fragment_fetcher` 与 bloom filter 都可以缺席。** 前者只在白名单/开关命中且配了 `fragment_storage` 时存在，后者构造失败被 `.ok()` 吞掉；两者缺席只让查询走全量日志读，不会报错。
- **`orchestrate_count` 的批处理大小是 1000。** 构造 `CountOrchestrator` 时那个 1000 带 `// TODO: Make this configurable`，不是从 `fetch_log_batch_size`（默认配置另有一套值）读来的；两者别混为一谈。
- **`pulled_log_bytes` 在 knn 与 search 里口径不同。** knn 从 `KnnFilterOrchestrator` 的 `fetch_log_bytes` 取，search 从 `RankOrchestratorOutput` 取并在多 payload 间取最大值；比较日志读取量时要先确认是哪条入口。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `rust/worker/src/server.rs` | `WorkerServer`、`orchestrate_knn`、`fetch_log` | gRPC 入口与编排器装配 |
| `rust/worker/src/lib.rs` | `query_service_entrypoint` | 进程入口与 dispatcher 生命周期 |
| `rust/worker/src/execution/orchestration/get.rs` | `GetOrchestrator` | 元数据扫描编排 |
| `rust/worker/src/execution/orchestration/knn.rs` | `KnnOrchestrator` | 近邻搜索编排 |
| `rust/worker/src/execution/orchestration/rank.rs` | `RankOrchestrator` | 排序与 group-by 编排 |

## 参考

- [Chroma 官方仓库（Rust worker）](https://github.com/chroma-core/chroma/tree/main/rust/worker)
- [Chroma 官方文档：查询与检索](https://docs.trychroma.com/docs/retrieval/query)

## 与主核 / AI 的关系

**编排器模式对 agent 工程的启示：把一次请求显式建模成任务图。** worker 把一次 search 拆成"过滤 → 多个 KNN → 排序"的编排流水线，每个节点独立可测、可并发。agent 编排多步工具调用时同样应该把每一步做成独立节点，而不是塞进一个大函数——这样才能像 chroma 一样用 `buffered(N)` 控制并发、用统一错误码处理局部失败。

**与主核对照：这里缺的是"执行计划可观测"。** PG 有 `EXPLAIN ANALYZE` 能看到每个节点的实际行数与耗时；worker 把 plan 投到 dispatcher 之后，调用方只能从 `pulled_log_bytes` 与 OTel span 反推。要让 agent 自主诊断一次慢查询，缺的正是"这次请求起了几个编排器、各自耗时多少、并发度用了几"的运行期视图。
