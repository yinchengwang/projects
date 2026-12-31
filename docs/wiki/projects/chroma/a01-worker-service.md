---
project: chroma
feature: worker-service
title: Rust Worker 查询服务
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/lib.rs
    symbols: [query_service_entrypoint, WorkerServer, compaction_service_entrypoint, CONFIG_PATH_ENV_VAR]
  - path: rust/worker/src/server.rs
    symbols: [WorkerServer, run, try_from_config]
---

<figure class="wiki-viz" data-viz="chroma-a01-worker-service" data-kind="flow-chart" data-title="a01-worker-service"></figure>

## 一句话职责

把查询与写入暴露成 gRPC 服务，并把 dispatcher、日志与三类 provider 装配成一个可生命周期管理的 worker 进程。

## 机制是什么

**Worker 是 Chroma 的执行层，它不做 HTTP，也不做索引算法，而是「装配 + 调度」。** `rust/worker/src/lib.rs` 定义两个入口：`query_service_entrypoint` 与 `compaction_service_entrypoint`。两者都先读环境变量 `CONFIG_PATH`（常量 `CONFIG_PATH_ENV_VAR`，值为 `"CONFIG_PATH"`）：读到了就 `RootConfig::load_from_path(&config_path)`，读不到就 `RootConfig::load()`，并把「load from default path because …」打到 stderr。

两个入口的装配方式不同。**查询入口**取 `config.query_service`，新建 `Registry`，初始化 OTel tracing，创建 `chroma_system::System` 与 `Dispatcher`，再 `WorkerServer::try_from_config(&(config, system.clone()), &registry)`；随后 `worker_server.set_dispatcher(dispatcher_handle.clone())`，spawn `WorkerServer::run`；收到退出信号后依次 `dispatcher_handle.stop()`、`join()`、`system.stop()`、`system.join()`。**压缩入口**则额外创建 `CustomResourceMemberlistProvider`，说明 compact 服务需要成员列表参与调度。

**`WorkerServer` 是一个「依赖持有者」。** 它持有 `system`、`dispatcher: Option<ComponentHandle<Dispatcher>>`、`log: Log`、`_sysdb: SysDb`、`hnsw_index_provider`、`blockfile_provider`、`spann_provider`、`port`、`grpc`、`fetch_log_batch_size`、`fetch_log_concurrency`、`bounded_wal_limit`、`bruteforce_candidate_limit`、`use_fragment_fetch`、`fragment_fetcher`、`collections_for_fragment_fetch`、`bloom_filter_manager`、`shutdown_grace_period`。这张字段表基本就是整个执行层的依赖图。

## 怎么实现的

**`try_from_config` 是一条自上而下的装配链。** 它先构造 `SysDb::try_from_config(&(config.sysdb.clone(), config.mcmr_sysdb.clone()), registry)`——注意 sysdb 有两个配置源（普通与多区域）；再构造 `Log` 与 `Storage`；然后 `BlockfileProvider::try_from_config(&(blockfile_provider_config, storage.clone()), registry)` 和 `HnswIndexProvider::try_from_config(&(hnsw_provider, storage.clone()), registry)`，二者共享同一个 `Storage`。

**SPANN 依赖前两者。** `USearchIndexProvider::new(storage.clone(), usearch_cache)` 先建好，再 `SpannProvider::try_from_config(&(hnsw_index_provider.clone(), blockfile_provider.clone(), config.spann_provider.clone(), usearch_provider), registry)`——把 HNSW provider、blockfile provider、SPANN 配置、USearch provider 四元组一起传进去。这解释了为什么 SPANN 不是独立索引：它复用 HNSW 做质心检索、复用 blockfile 做 posting list。

**fragment fetch 是按集合白名单开启的。** 配置里的 `collections_for_fragment_fetch` 是字符串 UUID 列表，逐个 `uuid::Uuid::parse_str` 转成 `CollectionUuid`，解析失败返回 `InvalidCollectionUuidError`；`needs_fragment_fetcher = config.use_fragment_fetch || !collections_for_fragment_fetch.is_empty()`。若开关打开却没有 `fragment_storage` 配置，代码只打一条 warning 并禁用，而不是启动失败——这是一个「配置宽松降级」的取舍。

**`run` 用 tonic 起服务。** 它在 `[::]:{port}` 监听，`Server::builder().max_concurrent_streams(...).layer(GrpcServerTraceLayer).add_service(health_service).add_service(QueryExecutorServer::new(worker.clone())...)`，消息大小上限来自 `grpc.max_decoding_message_size` / `max_encoding_message_size`；debug 构建额外挂 `DebugServer`。

**就绪与健康检查是解耦的。** 一个 tokio 任务每 1 毫秒 tick，轮询 `worker.is_ready()`——其实现只有 `self.log.is_ready()`；就绪后才 `health_reporter.set_serving::<QueryExecutorServer<WorkerServer>>()`。注释明确说「不设超时，因为假设上游 daemon 会在合理时间内杀掉/重启」。

**优雅关闭有宽限期。** `serve_with_shutdown` 收到 SIGTERM 后 `tracing::info!("Received SIGTERM, waiting for grace period...")`，`sleep(shutdown_grace_period)` 再真正关；注释坦白这段时间里 gRPC 调用仍可能成功，理想方案是加 Tower 层用 `UNAVAILABLE` 拒绝新请求。最后 `blockfile_provider.close()` 清缓存。

## 关键取舍

**源码事实：** `rust/worker/src/lib.rs`（195 行）第 27 行定义 `pub async fn query_service_entrypoint()`，第 25 行 `const CONFIG_PATH_ENV_VAR: &str = "CONFIG_PATH"`，第 60 行 `server::WorkerServer::try_from_config`，第 76 行 `WorkerServer::run` 被 spawn；第 87 行另定义 `compaction_service_entrypoint`。`rust/worker/src/server.rs`（1490 行）第 61 行 `pub struct WorkerServer`，第 89 行 `async fn try_from_config`，第 177 行 `pub(crate) async fn run`，第 258 行 `fn is_ready(&self) -> bool { self.log.is_ready() }`，第 222 行注释原文「gRPC calls can still be successfully made during this period」。

**架构推论：** 「worker 只装配不执行」让算子可独立测试——执行逻辑在 `execution/operators` 与 `orchestration`，服务壳只管生命周期。

**架构推论：** 「就绪等于日志就绪」把可用性收敛到一个依赖；好处是简单，代价是 sysdb 或 provider 异常时 health 仍可能报就绪。

**架构推论：** 「缺 fragment_storage 只警告」让本地开发配置轻，但生产环境可能静默退化成 brute force 路径。

**架构推论：** 「宽限期靠 memberlist 阻止新请求」是分布式系统中典型的优雅关闭折中：进程无法自己拒绝已经进来的连接。

**而有一处主核明显更强：状态可观测性。** PostgreSQL 有 `pg_stat_activity.wait_event_type`、`pg_locks`、`pg_postmaster_start_time()`，能回答「服务现在在等什么」；Chroma worker 的 health 只有 `log.is_ready()` 一个布尔值，没有等待事件、没有活跃算子数。

对 agent 工程的五条启示：其一，**把「装配」与「执行」分层**，agent 的编排器与工具实现也应分离；其二，**就绪探针要收敛到真正的瓶颈依赖**，不要拼凑多个布尔；其三，**优雅关闭要有宽限期并显式文档化残余风险**；其四，**可选依赖缺失时明确降级并打日志**，别静默改变行为；其五，**为运行时状态提供可查询视图**，而不只是健康探针。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/worker/src/lib.rs` | `query_service_entrypoint` | 查询服务入口，读 `CONFIG_PATH` 并装配系统 |
| `rust/worker/src/lib.rs` | `WorkerServer` | 被入口构造并 spawn 的服务对象 |
| `rust/worker/src/lib.rs` | `compaction_service_entrypoint` | 压缩服务入口，额外建 memberlist |
| `rust/worker/src/lib.rs` | `CONFIG_PATH_ENV_VAR` | 配置文件路径环境变量名 |
| `rust/worker/src/server.rs` | `WorkerServer` | 持有 dispatcher/log/provider 的依赖容器 |
| `rust/worker/src/server.rs` | `try_from_config` | 从配置装配 sysdb/log/blockfile/hnsw/spann |
| `rust/worker/src/server.rs` | `run` | tonic gRPC 服务与优雅关闭 |
| `rust/worker/src/execution/orchestration/knn.rs` | `KnnOrchestrator` | 并行执行 log/hnsw/merge 三路检索 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 开发者文档](https://docs.trychroma.com/)
- [tonic gRPC 框架文档](https://docs.rs/tonic/latest/tonic/)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)

## 与主核 / AI 的关系

Worker 服务与主核（多模态数据库内核 `engine/db/`）在「**服务壳该持有多少状态**」这个问题上对照鲜明。Postgres 风格主核把 buffer pool、catalog、wal、index 都做成可查询子系统；Chroma worker 把这些做成一个 `WorkerServer` 结构体的字段，**装配简单但可观测面窄**。

**其一，依赖容器 vs 子系统注册。** `WorkerServer` 的 `hnsw_index_provider` / `blockfile_provider` / `spann_provider` 对应主核的 index/catalog 子系统；区别在于主核用 `pg_settings.source` 这类视图暴露配置来源，而这里只有结构体字段。

**其二，就绪探针 vs 状态视图。** `is_ready()` 只查 `log.is_ready()`，类似只看 WAL 是否可写；主核的 `pg_stat_activity.wait_event_type` 能区分等 I/O、等锁、等客户端，信息粒度高一个数量级。

**其三，优雅关闭 vs 连接治理。** worker 靠 `shutdown_grace_period` + memberlist 让客户端停止发新请求，主核靠 `pg_locks` 与连接限制做同样的治理，但后者对管理员可见。

**其四，分层执行 vs 单体循环。** worker 的 `Dispatcher` + `ComponentHandle` 让算子异步调度；主核的 query/spi 分层也强调依赖方向（L2 禁依赖 query/spi），两者都避免执行逻辑污染存储层。

**其五，配置降级 vs 严格校验。** `fragment_storage` 缺失只 warning，对应主核 `pg_settings.source` 能清楚显示「默认值 / 配置文件 / ALTER SYSTEM」——**配置来源必须可追溯**。

**而有一处主核明显更强：`EXPLAIN ANALYZE` 的执行路径可见性。** Chroma 的算子图在 `KnnOrchestrator` 的 docstring 里画得很清楚，但运行期没有等价的「看这次查询走了哪些算子、各花多久」的接口；主核的 `EXPLAIN ANALYZE` 是现成模板。

对 agent 工程的 4-5 条启示：其一，**agent 服务要把编排器与工具实现拆开**，像 worker 把算子放在 `execution/`；其二，**健康探针要绑定真实瓶颈**，别用拼凑指标；其三，**优雅关闭要预留宽限期并显式记录残余风险**；其四，**可选依赖缺失要降级并打日志**，便于诊断；其五，**为运行期状态提供结构化可查询视图**，支撑自动运维 agent 决策。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
