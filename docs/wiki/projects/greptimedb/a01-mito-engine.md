---
project: greptimedb
feature: mito-engine
title: mito2 存储引擎
page_type: feature
schema_version: 1
refs:
  - path: src/mito2/src/engine.rs
    symbols: [MitoEngine, MitoEngineBuilder, MITO_ENGINE_NAME, EngineInner]
  - path: src/store-api/src/region_engine.rs
    symbols: [RegionEngine]
  - path: src/mito2/src/worker.rs
    symbols: [WorkerGroup]
---
## 一句话职责

`MitoEngine` 是 GreptimeDB 的时间序列存储引擎（注册名就是常量 `MITO_ENGINE_NAME` 的字符串 `"mito"`），它把「一堆 region」收成一个实现 `RegionEngine` trait 的引擎对象：所有针对 region 的写入、flush、压缩、扫描、角色变更请求都从它进，再由它转交给后台的 `WorkerGroup`。源码注释对它的定位是 `Region engine implementation for timeseries data.` —— 它是**时序数据的 region 级实现**，不是表级、也不是 SQL 级。它不解析 SQL（那是 query crate 与 DataFusion 的事），不决定一行数据该进哪个 region（那是 partition crate 的 `PartitionRule` 的事），也不负责跨节点调度（那是 frontend 与 datanode 的事）。它只回答一个问题：**「这个 region 上的一次请求，应该由哪个 worker 线程、按什么顺序、在什么内存预算下完成」。**

## 机制是什么

`MitoEngine` 本体只有一行字段：`inner: Arc<EngineInner>`。真正的重型状态全在 `EngineInner` 里，而 `EngineInner` 的字段恰好把引擎的五个关注点摊开：

- `workers: WorkerGroup` —— 请求执行与全部后台作业池；
- `config: Arc<MitoConfig>` —— 不可变的运行期参数快照；
- `wal_raw_entry_reader: RwLock<Option<Arc<dyn RawEntryReader>>>` —— 注释写得很明确：引擎停止后置 `None`，这样它不再持有 log store，log store 的属主才能把它关掉；
- `scan_memory_tracker: QueryMemoryTracker` —— 扫描侧的内存配额；
- `region_hook: Option<RegionHookRef>` 与 `heartbeat_request: Arc<Notify>` —— 外部插件挂钩与「立即发一次心跳」的唤醒信号。

`WorkerGroup` 则是「一个引擎 = 一组 worker + 四个作业池」的结构：`workers: Vec<RegionWorker>`（每个 worker 绑定一批 region，请求走各自的 channel 进 `RequestBuffer`）、`flush_job_pool`、`compact_job_pool: Arc<CompactionCoordinator>`、`index_build_job_pool`、`purge_scheduler`，外加 `cache_manager`、`file_ref_manager`、`gc_limiter`、`node_lease` / `granted_leases`、`object_store_manager`、`puffin_manager_factory`、`intermediate_manager`、`schema_metadata_manager`。也就是说，「引擎」这个词在 mito2 里落成了**线程模型 + 资源管理器**，而不是一堆算法。

`MitoConfig` 把可调项按同样的五个域分组：worker（`num_workers` 默认半个 CPU、`worker_channel_size` 默认 128、`worker_request_batch_size` 默认 64）、manifest（`manifest_checkpoint_distance` 默认 10 条 action 触发一次 checkpoint、`compress_manifest`）、后台作业（`max_background_index_builds` 默认八分之一 CPU）等。`WorkerGroup::start` 的注释还有一句硬约束：worker 数量应当是 2 的幂。

## 怎么实现的

**构建期是显式的两段式。** `MitoEngineBuilder` 收敛了 8 个依赖（`data_home`、`config`、`log_store`、`object_store_manager`、`schema_metadata_manager`、`file_ref_manager`、`partition_expr_fetcher`、`plugins`），`try_build` 依次做四件事：先 `config.sanitize(self.data_home)` 校验并归一化配置；再从 plugins 里取出 `RegionHookRef`（注释说明必须在 `plugins` 被移交给 `WorkerGroup` 之前取，否则 GC worker 就发不出 `on_region_gc`）；然后 `WorkerGroup::start(...)` 把全部后台线程拉起来；最后组装 `EngineInner` 并包成 `MitoEngine`。

**扫描内存是独立一层的配额。** 构建期用 `config.scan_memory_limit.resolve(total_memory)` 算出上限，再 `QueryMemoryTracker::builder(limit).on_update(...).on_exhausted(...).on_reject(...)` 建出三个回调分别打点：用量、耗尽次数、被拒请求数。这三个回调对应的指标名是 `SCAN_MEMORY_USAGE_BYTES`、`SCAN_MEMORY_EXHAUSTED_TOTAL`、`SCAN_REQUESTS_REJECTED_TOTAL`——即**内存不足时宁可拒绝查询也不 OOM**。

**请求按 trait 归一化。** `RegionEngine` 在 `store-api` 里定义，`MitoEngine` 用 `#[async_trait] impl RegionEngine` 实现，`name()` 直接返回 `MITO_ENGINE_NAME`。trait 提供的默认实现已经替各引擎想好并发模型：`handle_batch_open_requests(parallelism, requests)` 建一个 `Arc<Semaphore>`，为每个 region 起一个 async 任务去 `acquire` 许可再调 `handle_request`，最后 `join_all`；`handle_batch_put_requests` 则默认把一个 put 当一个响应返回，注释明确允许「一次写多个 put 的引擎用一个响应回答」，因为 `BatchPutResponse` 携带了它替哪些 region 作答。

**批量 open 还会按 WAL topic 归组。** `prepare_batch_open_requests` 把请求分成 `topic_to_regions: HashMap<String, Vec<(RegionId, RegionOpenRequest)>>` 与 `remaining_regions` 两部分——Kafka WAL 下同一 topic 的 region 能共享一次 WAL 侧准备，这是把「远程 WAL」的物理拓扑透传到打开路径上的结果。

**region edit 有独立校验。** `is_valid_region_edit` 要求一次 edit 必须真的有文件增删（`edit.has_file_changes()`），且 `compaction_time_window`、`flushed_entry_id`、`flushed_sequence` 全为 `None`、`wal_recovery` 为默认值——即「只允许纯粹的文件增删走这条快路径」，其余语义必须走各自的专门请求。

## 关键取舍

**源码事实：** `MitoEngine` 只有一个 `Arc<EngineInner>` 字段，全部重型状态都在 `EngineInner`；`WorkerGroup` 内部并列了 4 个独立作业池（`flush_job_pool`、`compact_job_pool`、`index_build_job_pool`、`purge_scheduler`）与 3 个资源管理器（`cache_manager`、`file_ref_manager`、`gc_limiter`）；`MitoConfig` 的 `num_workers` 默认是 CPU 的一半、`worker_request_batch_size` 默认 64；扫描内存用 `QueryMemoryTracker` 先限额再拒绝（`SCAN_REQUESTS_REJECTED_TOTAL`），而不是先分配再失败。

**架构推论：**
- **「引擎」在 mito2 里被实现成线程与资源模型，而不是算法集合。** 算法（memtable、SST、压缩策略）各自独立成模块，引擎只负责把请求路由到正确的线程、给每次 I/O 分配正确的预算、并把失败翻译成指标。这种切法让「存储格式变了」和「线程模型变了」互不牵连。
- **flush / compaction / index / purge 分成四条独立队列，而不是一个通用后台池。** 四条队列的阻塞特性完全不同：flush 挡写入路径的尾巴，compaction 是纯后台，index build 可以极慢，purge 需要限流。分开才能各自定并发度（`max_background_index_builds` 与 `num_workers` 是两个旋钮）。
- **扫描内存独立配额、宁可拒绝。** 写入内存有 `WriteBufferManager` 兜底（超限触发 flush），扫描没有「落盘」这条退路，所以只能用配额 + 拒绝。这暗示了一个设计判断：**读放大是可以对用户说「不」的，写放大不行。**
- **批量 open 按 WAL topic 归组**，等于把「远程 WAL 的物理拓扑」泄漏进了引擎的打开路径——为了少建一次 Kafka 侧准备，牺牲了打开路径的纯粹性。

**而有一处主核明显更强：** 主核 `engine/db/` 的执行单元是**显式的事务与算子**——`latch_lock()/latch_unlock()` 成对加锁、xid 显式传参、buffer pool 有独立的替换策略与脏页回写时机，读者能在一个文件里看清「一次读写从锁到你手里」的完整路径。mito2 把这条路径拆到了 `WorkerGroup` 的 channel、`RegionWorkerLoop`、`RequestBuffer` 与四个作业池上，单看 `engine.rs` 只能知道「请求交给谁」，不知道「请求被怎么处理」——这一步要靠读 `worker.rs` 的 8000 多行才能补全。主核的锁语义也是显式的（`db_read_xxx` 拿读锁、`db_write_xxx` 拿写锁），而 mito2 的「单写多读」约束写在 `MitoRegion` 的文档注释里（只有属主 worker 线程能改元数据），是一种**靠线程归属保证的隐式锁**，编译期与运行期都不会替你检查。

## 源码落点

- `src/mito2/src/engine.rs` —— `MITO_ENGINE_NAME` 常量、`MitoEngine` 定义、`MitoEngineBuilder::try_build` 的四段构建、`EngineInner` 字段、`prepare_batch_open_requests` 的 topic 归组、`is_valid_region_edit` 的快路径校验、`impl RegionEngine for MitoEngine`。
- `src/mito2/src/worker.rs` —— `WorkerGroup` 的字段与 `start()`，四个作业池与三个资源管理器的组装，`RegionWorkerLoop` 与 `RegionMap`。
- `src/store-api/src/region_engine.rs` —— `RegionEngine` trait 的默认批量实现（`handle_batch_open_requests` 的信号量并行、`handle_batch_put_requests` 的一请求一响应）、`RemapManifestsRequest` / `MitoCopyRegionFromRequest` 等 region 级请求类型。
- `src/mito2/src/config.rs` —— `MitoConfig` 的分组注释与默认值，`sanitize()`。

## 参考

- [GreptimeDB 官方文档：架构概览](https://docs.greptime.com/developer-guide/architecture/overview)
- [GreptimeDB GitHub 仓库](https://github.com/GreptimeTeam/greptimedb)
- [Apache DataFusion 官网](https://datafusion.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的执行路径是「一个函数里从加锁到返回」，mito2 的执行路径是「一个 trait 调用 + 若干 channel 跳转」。两者的对照给 agent 四条工程启示：

1. **请求入口要做成 trait，而不是一组函数。** `RegionEngine` 让 `MitoEngine` 与 `MetricEngine` 能被同一套上层代码驱动（datanode 的 `RegionServer` 只认 trait），新增引擎不用改调用方。主核若要在 `engine/db/` 上挂第二种存储后端，同样需要一个 `db_engine_*` 形状的 trait，而不是在 `db_*` 函数里 `switch`。
2. **后台作业按阻塞特性分池，不要共用线程池。** mito2 把 flush、compact、index、purge 分成四池，正是因为它们的尾延迟不可互换。主核的 `wal/` 与 `storage/` 若共用线程池，一次 checkpoint 抖动会直接打到用户写入上。
3. **内存配额要配「拒绝」而不是只配「告警」。** `QueryMemoryTracker` 的 `on_reject` 是这条机制的落点。主核的 buffer pool 目前只有容量与替换策略，缺少「超限时对调用方说不行」的显式返回路径——这正是 agent 容易写出「无限增长直到 OOM」的地方。
4. **构建期要做依赖的最小化与顺序校验。** `try_build` 先取插件再移交 plugins、先 `sanitize` 再起线程，这个顺序是硬约束。主核 `db_open()` 里若把「初始化 catalog」与「起后台线程」的顺序写反，就会得到一个永远看不到元数据的引擎。
5. **停止路径要能主动解除引用。** `wal_raw_entry_reader` 在停止后置 `None` 才能让 log store 的属主关掉它；主核的 `db_close()` 若只置一个 `closed` 标志而不释放对 pager 的引用，文件句柄就漏了。
