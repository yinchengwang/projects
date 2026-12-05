---
project: greptimedb
feature: frontend-datanode
title: Frontend 与 Datanode 分层
page_type: feature
schema_version: 1
refs:
  - path: src/frontend/src/instance.rs
    symbols: [Instance]
  - path: src/datanode/src/region_server.rs
    symbols: [RegionServer]
  - path: src/datanode/src/datanode.rs
    symbols: [Datanode, DatanodeBuilder]
---
## 一句话职责

Frontend 是**无状态的入口层**：它接 SQL / gRPC / PromQL / OTLP / InfluxDB 写请求，做限流、慢查询记录、鉴权、把语句转成计划，然后把 region 级请求分发给持有该 region 的 datanode。Datanode 是**有状态的执行层**：它持有一批 region，用 `RegionServer` 把「region 级请求」路由给对应的引擎（mito2、metric、file、relational），并在本地完成扫描。分层的本质是：**frontend 知道「数据和计划怎么对应」，datanode 知道「数据怎么读」**。谁也不越界。

## 机制是什么

**`Instance` 是 frontend 的组件容器。** 字段几乎是一张「frontend 职责清单」：`server_memory_limiter`（协议准入与表批转换共享的内存池）、`frontend_peer_addr`、`catalog_manager`、`pipeline_operator`（写入管道）、`statement_executor`（DDL/DML 语句）、`query_engine`（查询引擎）、`plugins`、`inserter`、`logical_batcher`（`Arc<OnceLock<Option<Arc<LogicalTablePendingRowsBatcher>>>>` —— 惰性安装的逻辑表行批合并器）、`deleter`、`table_metadata_manager`、`event_recorder`、`slow_query_recorder`、`process_manager`、`slow_query_options`、`influxdb_default_merge_mode`、`trace_ingest_chunk_size`、`trace_aux_cache`、`trace_aux_limiter`、`otlp_resource_info`、`suspend: Arc<AtomicBool>`、`promql_rollup_cache`。

`promql_rollup_cache` 的注释是一段完整的设计说明：它是 frontend 本地的 PromQL 范围查询 rollup 缓存，**默认关闭**，由 `FrontendOptions::promql_rollup_cache` 安装，**「未命中的请求会自己填充，所以不需要任何后台任务就能工作」**。这种「惰性自填充缓存」是 frontend 层能保持无状态的关键。

**`Instance` 的价值在于「一个对象实现很多协议 trait」。** 类注释原话：`The frontend instance contains necessary components, and implements many traits, like GrpcQueryHandler, SqlQueryHandler, etc.` —— **协议接入层只认 trait，不认具体类型**，所以同一份 `Instance` 能同时服务 MySQL 协议、PostgreSQL 协议、gRPC、HTTP。

**`RegionServer` 是 datanode 的路由器。** 它本体只有三个字段：`inner: Arc<RegionServerInner>`、`flight_compression`、`suspend: Arc<AtomicBool>`。真正的状态在 `RegionServerInner`：`engines: RwLock<HashMap<String, RegionEngineRef>>`（引擎注册表，按名字索引）、`region_map: DashMap<RegionId, RegionEngineWithStatus>`（region 到引擎的映射，带状态）、`initializing_regions: Arc<DashSet<RegionId>>`（注释：「只在后台初始化期间排队或打开的 region」）、`query_engine`、`runtime`、`event_listener`、`table_provider_factory`、`parallelism: Option<RegionServerParallelism>`（注释：「同时允许执行的查询数，作为 datanode 上防止查询过载的最后一道防线」）、`topic_stats_reporter`、`mito_engine`（带一条 `HACK` 注释：「直接持有 MitoEngine 句柄用于诊断，这耦合了 server 与具体引擎；暂时可接受，为了拿 Mito 特有的信息（例如列出 SST）。以后考虑抽一个 diagnostics trait」）、`initial_remote_dyn_filter_registrations`。

**`RegionEngineWithStatus` 是三态枚举**：`Registering`、`Deregistering`、`Ready`，都实现 `Deref` 到引擎。**这让「引擎正在注册/注销」这件事在类型层面显式化**——查询路径上会 `ensure!(matches!(status, Ready(_)))`，非 Ready 直接返回 `RegionNotReady`。

**`Datanode` 是 datanode 服务本体。** 字段包括 `services: ServerHandlers`、`heartbeat_task`、`region_event_receiver`、`region_server: RegionServer`、`greptimedb_telemetry_task`、`leases_notifier`、`plugins`、`object_store_log_store`、`raft_engine_log_store`（注释：「raft-engine WAL，如果有；在 region server 之后停止，见 Datanode::shutdown」）。`start()` 的顺序是 `start_heartbeat()` → `wait_coordinated()` → `start_telemetry()` → `services.start_all()`——**先心跳、再等协调、再遥测、最后才对外服务**。

## 怎么实现的

**写入与查询在 datanode 上走不同的运行时。** `RegionServer::handle_request` 先判断 `RegionServerInner::is_ingest_request(&request)`，是则把整件事丢进 `common_runtime::spawn_ingest(...)` 再 `join_ingest_task(task, request_type)`，否则就在当前上下文直接 `inner.handle_request(...)`。**写入被隔离到独立的 ingest 运行时**，这样大批量写入不会挤占查询的 CPU。

**查询并发用「许可跟着流走」的方式限制。** `RegionServerParallelism` 只有 `semaphore: Arc<Semaphore>` 与 `timeout: Duration`，`from_opts(0, _)` 返回 `None`（即「0 表示不限」），`acquire()` 用 `timeout(self.timeout, semaphore.acquire_owned())` 并在超时/关闭时分别映射成 `ConcurrentQueryLimiterTimeout` 与 `ConcurrentQueryLimiterClosed`。更关键的是注释：「包装一个 record batch 流并持有并发许可直到流被完全消费（被 drop），所以 `max_concurrent_queries` 的边界是**流的生命周期**而不是调用的生命周期」——即**慢客户端占着流不放，就真的占着配额**。

**初始化中的 region 有显式清理守卫。** `RegionInitializationGuard(Arc<DashSet<RegionId>>)` 带 `#[must_use = "the guard clears tracked initialization on drop"]`，`Drop` 里 `self.0.clear()`。注释：「在启动完成、失败或取消时清除未完成的初始化请求」——保证 `initializing_regions` 不会因为异常路径泄漏条目。

**`DatanodeBuilder` 的字段注释是一份「失败时怎么收尾」的清单。** `raft_engine_log_store` 注释：「raft-engine log store 一存在就设置，这样失败的 build 能关掉它」；`object_store_log_store` 同上；`region_server` 注释：「region server 一存在就设置，这样失败的 build 能停掉它的引擎，而引擎持有 log store」。**三个字段的注释连起来，就是一条从外到内的逆序关闭链**。

**frontend 的权限目标会去重。** `deduplicate_permission_targets` 对 `PermissionTableTargets::Resolved` 且长度 > 1 的情况用 `HashSet` 去重；`Unresolved` 原样返回。**这暗示了一条真实存在的膨胀路径**：一次语句可能解析出大量重复的表目标，鉴权前必须收敛，否则每条都要过一次权限检查。

**frontend 的 rollup 缓存填自己，不依赖后台。** 请求未命中就自己填，所以 `promql_rollup_cache` 可以是 `Option`，关闭时零成本。

## 关键取舍

**源码事实：** `Instance` 有 25 个字段，从 `server_memory_limiter` 到 `promql_rollup_cache`，其中 `logical_batcher` 是 `Arc<OnceLock<Option<...>>>` 的惰性安装；`RegionServerInner::mito_engine` 字段带一条 `HACK` 注释，承认「耦合 server 与具体引擎」；`RegionEngineWithStatus` 是三态 `Registering | Deregistering | Ready`；`RegionServerParallelism::from_opts(0, _)` 返回 `None` 表示不限；并发许可「持有到流被 drop」；`DatanodeBuilder` 有三个字段的注释说明「一存在就设置，以便失败时能关掉」；`Datanode::start()` 的顺序是心跳 → 协调 → 遥测 → 服务；`deduplicate_permission_targets` 在长度 > 1 时才去重。

**架构推论：**
- **frontend 无状态、datanode 有状态，这个切分让「扩容 frontend」变成纯加机器。** 代价是 frontend 必须持有 catalog 与元数据的缓存副本（`catalog_manager`、`table_metadata_manager`），并靠心跳与 meta 保持同步。`promql_rollup_cache` 的「自填充、默认关闭」就是为了不破坏这条无状态纪律：**缓存只能是加速器，不能是正确性依赖**。
- **协议接入只认 trait。** `Instance` 同时实现 MySQL / PostgreSQL / gRPC / HTTP 的 handler trait，所以「加一个协议」等于「加一个 adapter」，不需要动 `Instance`。这是把「协议差异」关在 entry 层的做法。
- **写入走独立运行时，是「读写隔离」最便宜的形态。** 不进程隔离、不线程池参数调优，只是换一个 tokio runtime。它的效果是把「大批量写入的 CPU 峰值」从查询延迟里摘出去。
- **并发配额跟流生命周期走，而不是跟调用走。** 这条决定了慢客户端会不会拖垮 datanode：许可持有到流被消费完，意味着**返回流不等于释放配额**。这是分布式系统里容易被忽略的一处：`async fn` 返回不代表资源释放。
- **`RegionEngineWithStatus` 的三态是「注册期可见性」问题的解。** 不做三态，就需要在 `region_map` 上加锁或加标志位；做成枚举后，类型系统强制调用方处理非 Ready 情况。
- **失败的构建要能逆序关闭已经建好的部分。** `DatanodeBuilder` 三个字段的注释就是这条纪律的清单，而 `Datanode::shutdown` 的注释指出 raft-engine log store「在 region server 之后停止」——因为引擎持有它。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程内一套锁与一条路径**：`db_open` 之后所有请求都在同一套 `latch_lock()/latch_unlock()` 下跑，没有「谁是 frontend、谁是 datanode」的区分，也没有跨节点序列化。这让主核的任何一次读写都能在一个函数栈里看清全貌。GreptimeDB 的分层把「一条 SQL 的执行」拆到至少三个进程边界（frontend 建计划 → 网络 Arrow Flight → datanode 的 `RegionServer` → 引擎），因此**`Instance` 里那 25 个字段中的每一个都可能成为「请求在中途消失」的原因**：限流超时、`suspend` 标志、`initializing_regions` 里的条目、`RegionEngineWithStatus::Registering`、`RegionNotReady`。主核没有这类失败模式，因为它不需要在“对端是否就绪”上做判断。另一处差距是关闭顺序：主核 `db_close()` 是一个函数，而 GreptimeDB 的关闭顺序跨 `Datanode::shutdown` 与 `DatanodeBuilder` 的字段注释两处，agent 改一处很容易把「先关引擎还是先关 log store」写反。

## 源码落点

- `src/frontend/src/instance.rs` —— `Instance` 全部字段与类注释、`promql_rollup_cache` 的自填充注释、`deduplicate_permission_targets`、`check_permission` / `attach_timer`、`suspend` 标志的用法。
- `src/frontend/src/frontend.rs` —— `Frontend` 服务的组装与 `FrontendOptions`。
- `src/frontend/src/promql_query_cache.rs` —— `PromqlRollupCache` 的惰性填充。
- `src/datanode/src/region_server.rs` —— `RegionServer` 与 `RegionServerInner` 全字段、`RegionEngineWithStatus` 三态、`RegionInitializationGuard` 的 `Drop`、`RegionServerParallelism` 与「许可持有到流消费完」、`handle_request` 的 `spawn_ingest` 分叉、`table_provider` 的 `RegionNotReady` 校验。
- `src/datanode/src/datanode.rs` —— `Datanode` 全字段与 `start()` 的四步顺序、`DatanodeBuilder` 三个「失败可关」字段的注释、`Datanode::shutdown` 的逆序关闭。

## 参考

- [GreptimeDB 官方文档：架构概览](https://docs.greptime.com/developer-guide/architecture/overview)
- [GreptimeDB 官方文档：部署模式](https://docs.greptime.com/user-guide/deployments-administration/deploy-on-kubernetes/overview)
- [Apache Arrow Flight SQL](https://arrow.apache.org/docs/format/FlightSql.html)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的单进程单路径，这一页给出五条 agent 启示：

1. **把「对端是否就绪」做成显式类型。** `RegionEngineWithStatus` 的三态 + `ensure!(Ready)` 让「引擎正在注册」不会变成一次超时。主核若要加后台重建索引之类的异步准备阶段，同样需要一个 `Ready/NotReady` 的显式判定点，而不是靠 `closed` 布尔。
2. **并发配额要绑到资源生命周期，不绑到调用生命周期。** 「许可持有到流被 drop」是这条的范本。主核若有流式返回（游标/迭代器），把配额或锁绑到调用返回就会立刻泄漏。
3. **缓存只能是加速器。** `promql_rollup_cache` 的「未命中自己填、默认关闭」保证「关掉缓存只有性能损失、没有正确性损失」。主核任何缓存都要有这条性质，否则就是「必须预热才能正确」。
4. **失败构建要逆序关闭已建部分，并把顺序写进字段注释。** `DatanodeBuilder` 三个字段的注释是最省事也最可靠的记账方式。主核的 `db_open` 中途失败同样要有逆序关闭清单。
5. **写入与查询要隔离到不同运行时。** `spawn_ingest` 的成本很低，收益是查询 P99 不被写入峰值污染。主核 `db/` 若只有一个事件循环，写入批一大会直接把查询延迟拉起来。
