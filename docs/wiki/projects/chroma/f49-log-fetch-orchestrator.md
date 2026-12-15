---
project: chroma
feature: log-fetch-orchestrator
title: LogFetchOrchestrator 日志拉取补齐：按集合位点批量拉齐未合拢日志，查询结果才含最新写入
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs
    symbols: [LogFetchOrchestrator, LogFetchOrchestratorResponse, initial_tasks, partition, materialize_log, pulled_log_offset]
  - path: rust/worker/src/execution/operators/fetch_log.rs
    symbols: [FetchLogOperator, start_log_offset_id, maximum_fetch_count, run_grpc_pull, run_pointer_fetch]
  - path: rust/worker/src/execution/operators/fragment_fetch.rs
    symbols: [FragmentFetcher, FragmentPointer, fetch_records, buffer_unordered]
  - path: rust/worker/src/execution/orchestration/compact.rs
    symbols: [CompactionContext, run_get_logs, max_compaction_size, fetch_log_batch_size, fetch_log_concurrency]
  - path: rust/worker/src/execution/orchestration/async_function_boundary.rs
    symbols: [AsyncFnBoundaryPlan, target_log_position, historical_record_segment, record_segment_for_reader]
  - path: rust/worker/src/execution/operators/materialize_logs.rs
    symbols: [MaterializeLogOperator, MaterializeLogInput, MaterializeLogOutput]
---

# LogFetchOrchestrator 日志拉取补齐：按集合位点批量拉齐未合拢日志，查询结果才含最新写入

## 先讲个场景

一个持续写入的集合，compactor 每隔一段时间才把日志合拢成新的段版本。两次合拢之间，最新写入的记录只存在于 WAL 日志里——它们不在任何 HNSW 图或记录段中。如果查询只读段，这批「刚写进去还没合拢」的数据就消失了；如果等 compactor 合拢完再查，延迟又不可接受。

Chroma 的处理方式是「按位点把日志拉齐」：`LogFetchOrchestrator` 在 compaction 与函数消费的数据获取阶段，先从 sysdb 拿到集合当前位点 `collection.log_position`，再从 `log_position + 1` 开始批量拉取尚未合拢的日志，切成分区、并发物化，最后以三态响应（`Success` / `RequireCompactionOffsetRepair` / `RequireFunctionBackfill`）交回调用方。查询侧能「看到最新写入」，靠的正是这条拉取进度——不是靠段更新。这一页沿 `log_fetch_orchestrator.rs`、`fetch_log.rs`、`fragment_fetch.rs` 讲清楚它怎么定位位点、怎么拉、怎么切、怎么收敛到三态。

把这件事和查询侧连起来看：f47 的 `KnnFilterOrchestrator` 之所以能看到「日志域」的最新记录，f48 的日志近邻路之所以能搜到刚写入还没合拢的向量，前提都是这条拉取链已经把日志从对象存储搬到了内存、并按位点标记了进度。位点驱动的数据获取是「写入即可查」这一整条叙事的底座——没有它，前两页讲的过滤与两路搜索就拿不到新鲜数据。

## 一句话职责

`LogFetchOrchestrator` 以集合位点为基础构造 `FetchLogOperator`（起点 = 位点+1、上限 = `max_compaction_size`），经 `GetCollectionAndSegments → FetchLog → FilterLogsForShard/Partition → MaterializeLog ×N` 的算子链把未合拢日志拉齐并物化，用 `pulled_log_offset` 记录拉到哪，最后按是否有空洞或回填需求返回三态响应。

## 机制是什么

### 位点驱动而非段驱动

这条链的核心变量是位点：`collection.log_position`（sysdb 里记录的已合拢位置）决定从哪开始拉，`collection_info.pulled_log_offset` 记录实际拉到哪。compactor 把日志应用到段之后会推进 `log_position`，因此每次新的 compaction 都从上次合拢的边界往后拉，不会重复处理已合拢的记录。位点驱动让「哪些日志还没进段」变成一个明确的区间，而不是靠扫描段内容去猜。

### 三态响应不是两种结果

`LogFetchOrchestratorResponse` 有三个变体，这不是设计冗余：

- `Success(Success)`：正常路径，带 `materialized`、`collection_info`、`resolved_attached_functions`。
- `RequireCompactionOffsetRepair`：拉到的日志为空，但按位点应该有日志——说明 sysdb 的 compaction offset 落后或错位，需要上游修复位点。
- `RequireFunctionBackfill`：物化过程中产生了附加函数回填需求，交给上游调度补算。

把「数据获取成功」「位点需要修」「需要回填」分成立即可见的三态，让调用方不必从空列表里反推到底是「真的没数据」还是「状态不一致」。

### 两种拉取策略

`FetchLogOperator` 按 `fragment_fetcher` 是否为 None 选两条路。None 时走 gRPC：先 `scout_logs` 拿到本集合可拉的上界位点，按 `batch_size` 把 `[start, limit)` 切成连续 range，用 `Semaphore(fetch_log_concurrency)` 控制并发 `read`，最后按 `log_offset` 排序合并。Some 时走 pointer：`ScoutLogFragments` 返回 `FragmentPointer` 列表，`FragmentFetcher::fetch_records` 用 `buffer_unordered` 从对象存储直读 parquet。两条路返回同一个 `Chunk<LogRecord>`，下游完全不感知差异。

### 拉取窗口的三个旋钮

`start_log_offset_id` 是窗口起点，默认 `collection.log_position + 1`；`log_upper_bound_offset` 是可选上界（函数消费边界会显式提供，此时跳过 scout）；`maximum_fetch_count` 封顶本次最多拉多少条，取值 `max_compaction_size`。三者合起来是一个半开区间 `[start, min(scout上界, start+上限))`。上限存在的意义是把单次 compaction 的规模钉住——日志增量再大，也只拉一个窗口，剩下的留给下一轮。

### 为何拉取进度决定时效性

查询侧能否看到最新写入，取决于日志被拉到哪个位点，而非段何时更新。`pulled_log_offset` 在 `Handler<TaskResult<FetchLogOutput, FetchLogError>>` 里被写成最后一条记录的 `log_offset`，之后 register 等编排用它推进集合位点。位点越靠前，查询能覆盖的写入越新；compaction 滞后时，正是这个拉取链把「日志里的新数据」搬到可被查询消费的位置。

### 分段与并发物化

拉到的日志先经 `PartitionOperator` 按 `max_partition_size` 切成多个 `Chunk<LogRecord>`，再由 `materialize_log` 为每个分区发一个 `MaterializeLogOperator`。`num_uncompleted_materialization_tasks` 记录未完成任务数，每完成一个减一，归零才收敛到最终响应。这些物化任务在 dispatcher 上并行推进——拉取的 IO 与物化的 CPU 在时间轴上重叠，是整条链吞吐的关键。

### 函数消费的边界特例

当 `context.is_fn_consumer && attached_function_id_filter.is_some()` 时，`initial_tasks` 先发 `GetAttachedFunctionOperator` 解析附加函数的 `completion_offset`。若 `should_resolve_async_fn_boundary` 为真（函数消费且非 rebuild），还会调 `get_async_fn_fetch_boundaries` 解析 `AsyncFnBoundaryPlan`：从版本文件里找 completion offset 之后最近的合拢边界 `target_log_position`，把拉取范围锁在 `[completion_offset, target_log_position)`，并用 `historical_record_segment` 作为 reader 的历史段。这是「按位点拉日志」在函数消费场景下的精确化——边界必须对齐版本文件里的合拢点，否则拒绝。

<figure class="wiki-viz" data-viz="chroma-lfo-timeline" data-kind="timeline-gantt" data-title="LogFetchOrchestrator 从定位位点到三态回传的工作线时间轴"></figure>

## 数据结构长什么样

### LogFetchOrchestrator 的九个字段

`LogFetchOrchestrator` 持有 `collection_id`、`database_name`、`context: CompactionContext`、`dispatcher`、`result_channel`、`state: ExecutionState`、`num_uncompleted_materialization_tasks`、`materialized_outputs: Vec<MaterializeLogOutput>`、`has_backfill`、`resolved_attached_functions`、`attached_function_id_filter`。前五个是身份与调度，后几个是收敛状态：任务计数决定何时结束，输出列表聚合物化结果，has_backfill 决定走哪个终态。

### Success 与两个 Repair/Backfill 结构

`Success` 装 `materialized: Vec<MaterializeLogOutput>`、`collection_info: CollectionCompactInfo`、`resolved_attached_functions`。`RequireCompactionOffsetRepair` 装 `job_id`、`database_name`、`witnessed_offset_in_sysdb`（观察到的位点）。`RequireFunctionBackfill` 装 `materialized` 与 `collection_info`。三者都实现 `From<T>` 转成 `LogFetchOrchestratorResponse`，让各 handler 的返回写法统一。

### CompactionContext 的参数容器

`CompactionContext` 是 orchestrator 依赖的大容器：`log`、`sysdb`、`blockfile_provider`、`hnsw_provider`、`spann_provider`、`dispatcher`、`fetch_log_batch_size`、`fetch_log_concurrency`、`max_compaction_size`、`max_partition_size`、`fragment_fetcher`、`bloom_filter_manager`、`log_start_offset` 等。拉取窗口的三个旋钮（批大小、并发、上限）都在这里，由 `run_get_logs` 统一传给 `LogFetchOrchestrator::new`。

### FetchLogOperator 的字段语义

`FetchLogOperator` 有 `log_client`、`batch_size`、`start_log_offset_id`、`maximum_fetch_count`、`collection_uuid`、`tenant`、`database_name`、`fetch_log_concurrency`、`fragment_fetcher`、`log_upper_bound_offset`。输出类型 `FetchLogOutput = Chunk<LogRecord>`，输入是空元组 `()`——所有参数在构造时就定好，run 时无额外输入。这是典型的「配置即输入」算子形态。

### FragmentFetcher 的专用缓存

`FragmentFetcher` 只有 `storage: Storage` 与 `cache: Box<dyn Cache<FragmentCacheKey, CachedFragmentBytes>>` 两个字段。源码注释明确：按 ADR 它拥有独立 cache 实例，与 block/sparse/HNSW 缓存强隔离。`fetch_records` 把 pointers 映射成 future，用 `buffer_unordered(max_concurrency)` 限制在飞数；若 pointers 为空但 `[start, limit)` 非空，返回 `HoleInLog` 错误——日志空洞不被静默吞掉。

### MaterializeLogOutput 与位点推进

`MaterializeLogOutput` 装 `result: PartitionedMaterializeLogsResult` 与 `collection_logical_size_delta: i64`。物化结果按分区聚合进 `materialized_outputs`，逻辑大小增量用于更新集合统计。`pulled_log_offset` 单独存在 `CollectionCompactInfo` 里，与物化结果分开——位点描述「拉到哪」，物化描述「拉到了什么」，两者正交。

### AsyncFnBoundaryPlan 的两字段

`AsyncFnBoundaryPlan` 只有 `historical_record_segment: Option<Segment>` 与 `target_log_position: i64`。`record_segment_for_reader` 在有历史段时返回它，否则返回 `live_record_segment.empty_segment()`。`resolve_boundary_plan_from_version_file` 从版本历史里筛选未标记删除的版本，倒序找到 completion offset 对应的历史版本与下一个合拢边界；若窗口超过 `max_compaction_size` 或边界不对齐，直接报错。

### ExecutionState 的阶段标记

orchestrator 用 `state: ExecutionState` 标记当前阶段：`Pending` 是初始状态，`Partition` 在 `partition` 里设置，`MaterializeApplyCommitFlush` 在 `materialize_log` 里设置。状态字段本身不驱动任务流转——真正决定收敛的是 `num_uncompleted_materialization_tasks` 计数与 result_channel——但它让 handler 在运行期能知道「日志拉取已经走到哪一步」，是调试与 tracing 的抓手。

### 位点的三种来源

`start_log_offset_id` 有三种取法：普通路径用 `collection.log_position + 1`（sysdb 记录的合拢位点之后）；`log_start_offset` 显式设置时用 `log_start_offset + 1`（函数消费从指定起点）；函数边界解析后用 `boundary_plan.target_log_position` 反推的 `log_upper_bound_offset = target + 1` 作为上界。三种来源对应「常规增量 / 指定起点 / 对齐版本边界」三类场景，handler 在同一个分支树里依次判断，不会混用。

### 空结果与空洞的类型区分

源码对「没有日志」有两种截然不同的表示：`FetchLogOutput` 是空 `Chunk`，触发 `RequireCompactionOffsetRepair`；`FragmentFetcher::fetch_records` 在 pointers 为空但 `[start, limit)` 非空时返回 `HoleInLog` 错误，直接让任务失败。前者是「状态不一致需要上游修」，后者是「对象存储里缺了应该存在的片段」——一个是可恢复的三态分支，一个是硬错误。把两者分开，避免了空洞数据被当成正常空结果悄悄跳过。

<figure class="wiki-viz" data-viz="chroma-lfo-scale" data-kind="space-scale" data-title="不同日志增量规模下拉取条目与字节的对比"></figure>

## 怎么实现的

### run_get_logs：统一装配入口

`CompactionContext::run_get_logs` 是 orchestrator 的装配点：它先重置 `collection_info = OnceCell::new()`，按 `is_getting_compacted_logs` 决定 rebuild_info，然后从 context 取出十几个参数构造 `LogFetchOrchestrator::new`，最后 `run(system).await`。返回的 `LogFetchOrchestratorResponse` 按三态分发：`Success` 把 collection_info 回填进 context 再返回，两个特殊态直接透传。这层装配让 orchestrator 本身不必知道 context 的字段布局。

### initial_tasks：两种起点

`initial_tasks` 分两条路。普通路径直接发 `make_get_collection_and_segments_task`，让 `GetCollectionAndSegmentsOperator` 从 sysdb 取集合与三段。函数消费且带 `attached_function_id_filter` 时先发 `GetAttachedFunctionOperator`，解析出附加函数状态后再发取集合任务——顺序不能反，因为后续边界解析依赖 `completion_offset`。

### GetCollectionAndSegments handler：定起点与建 reader

这个 handler 是整条链的枢纽。它先拿到 `collection`、`record_segment` 等输出，`pulled_log_offset` 初始化为 `collection.log_position`。若需解析函数边界，走 `should_resolve_async_fn_boundary` 分支：取 `completion_offset`（来自附加函数或 `log_start_offset`），调 `get_async_fn_fetch_boundaries` 得到 plan，改写 `record_segment_for_reader`、`pulled_log_offset = target_log_position`、`log_upper_bound_offset = target_log_position + 1`。随后用选中的段建 `RecordSegmentReader`，为普通路径构造 `FetchLogOperator`，其中起点是 `log_start_offset+1`（若设置）或 `collection.log_position+1`（默认），上限 `max_compaction_size`，上界可选。

### 三种分段的处理

handler 里同时处理 rebuild、fn-consumer、普通三种形态。rebuild 走 `SourceRecordSegmentV2Operator` 直接从记录段源数据重建，不走日志；fn-consumer 只读 record segment 避免预热无关段；普通路径才构造 `FetchLogOperator`。三者都需要 `CollectionCompactInfo`，其中 `original_segment_flush_infos` 保存清空前的 file paths，供选择性 rebuild 写版本文件。schema 与 file_path 不匹配时：普通增量 compaction 直接报 `SchemaMismatch` 阻断，rebuild 下允许迁移但多 shard 不支持。

### FetchLogOperator 的 gRPC 路径

`run_grpc_pull` 先定 `limit_offset`：有 `log_upper_bound_offset` 就直接用它（跳过 scout），否则 `scout_logs(tenant, database, collection, start)` 拿上界。再用 `maximum_fetch_count` 取 `min(上界, start+上限)`。按 `batch_size` 把区间 `step_by` 切成 range，每个 range 起一个 async read，`Semaphore(fetch_log_concurrency)` 限流；所有 future 用 `join_all` 并发执行，任一批失败即 `PullLog` 错误。合并后按 `log_offset` 排序，返回 `Chunk<LogRecord>`。

### FetchLogOperator 的 pointer 路径

`run_pointer_fetch` 调 `scout_log_fragments` 拿 `fragments` 与 `first_uninserted_record_offset`，上界取 `log_upper_bound_offset` 或该 offset，同样用 `maximum_fetch_count` 截窗。fragments 转成 `FragmentPointer` 列表后交给 `FragmentFetcher::fetch_records(pointers, start, limit, concurrency)`。这条路径绕开 log service 的逐条 read，直接从对象存储读 parquet 片段，适合日志量大、对象存储带宽充足的环境。

### FetchLog handler：位点更新与空洞修复

拉回日志后，handler 取最后一条的 `log_offset` 写入 `collection_info.pulled_log_offset`，再进入 `partition`。若结果为空，说明按位点该有日志却没有——返回 `RequireCompactionOffsetRepair`，带上当前位点让上游修复。这个判断把「空结果」从正常成功里分离出来：真正的空日志（位点本来就在末尾）不会走到这条链，因为起点是 `log_position+1`，scout 上界若等于起点，拉到空结果确实意味着状态不一致。

### partition 与 group_chunk_siblings

`partition` 把日志交给 `PartitionOperator`，按 `max_partition_size` 切块。`group_chunk_siblings` 是逐集合的可选开关：从 collection metadata 读 `GROUP_CHUNK_SIBLINGS_METADATA_KEY`，为真时把 `{base}-{idx}` 形式的分块折叠到共同 base，让同一文档的 WAL 顺序在分区后仍保持。默认 false（集合无该标记时），不会改变既有行为。

### materialize_log：并发任务与计数收敛

`materialize_log` 先从 record reader 取 `get_max_offset_ids()`，给每个分片创建一个 `AtomicU32(id+1)` 作为新 offset 起点；再计算 `total_log_count` 决定是否开启 bloom filter。然后为每个 partition 发一个 `MaterializeLogOperator`，把 `num_uncompleted_materialization_tasks` 设为分区数。每个完成的 handler 检查 `output.result.has_backfill()` 累积 `has_backfill`，把非空结果压进 `materialized_outputs`，计数减一；归零时按 has_backfill 返回 `RequireFunctionBackfill` 或 `Success`。

### rebuild 与 source 路径的收敛

rebuild 下 `initial_tasks` 可能走 `SourceRecordSegmentV2Operator`，其 handler 已经输出分好区的 `partitions`，直接复用 materialize 阶段：设好计数、逐分区检查 backfill、聚合输出。空分区则立即返回 `Success(materialized=[], ...)`。这条路径的收敛逻辑与普通路径共用同一套 `num_uncompleted_materialization_tasks` 机制，差异只在分区从哪来。

### 三态何时触发的边界

`Success` 是绝大多数路径的终态；`RequireCompactionOffsetRepair` 只在「拉日志得到空结果」时触发；`RequireFunctionBackfill` 只在任一物化结果 `has_backfill()` 为真时触发。三者互斥，由 handler 直接 `terminate_with_result` 送进 result_channel。上游 `CompactionContext::run_get_logs` 与 `function_execution.rs` 分别消费这些状态，决定是继续 compaction、修位点还是调度函数补算。

<figure class="wiki-viz" data-viz="chroma-lfo-cache" data-kind="cache-hierarchy" data-title="日志从对象存储到内存 Chunk 的搬运层级"></figure>

## 一次操作里数据怎么变

以「collection.log_position = 1000，日志已写到 1800，max_compaction_size = 500，batch_size = 100，concurrency = 10」为例。先看清规模关系：未合拢日志总量是 800 条（1001–1800），但单次 compaction 的窗口只有 500 条——这不是 bug，而是把单次工作量钉住的刻意设计。假如日志洪峰把增量堆到几十万条，同样的窗口机制保证每轮只处理 500 条，延迟与内存都有界，代价是要跑更多轮才能追平。

1. `GetCollectionAndSegments` 从 sysdb 取回集合与三段，`pulled_log_offset` 初始化为 1000。
2. 构造 `FetchLogOperator`：起点 1001，上限 500，scout 上界 1800，于是窗口是 `[1001, 1501)`——只拉 500 条，1501 之后的留给下一轮。
3. gRPC 路径把窗口切成 5 个 range（1001-1101、1101-1201、…），10 路并发 read 实际只用到 5 路，合并后按 log_offset 排序得到 500 条 `LogRecord`。
4. handler 把 `pulled_log_offset` 写成 1500；`PartitionOperator` 按 `max_partition_size` 切成若干块。
5. 每块发一个 `MaterializeLogOperator`，并发物化；全部完成后聚合 `materialized_outputs`。
6. 若无 backfill、无空洞，返回 `Success`，compactor 把这些日志应用到段并把 `log_position` 推进到 1500。下一次 compaction 从 1501 开始，最终追平 1800。

这个例子还说明了三个旋钮各自的作用：`batch_size=100` 决定 scout 之后把 500 条切成 5 个 range；`concurrency=10` 理论上可同时发 10 个 read，但这里只有 5 个 range，所以实际并发是 5；`max_compaction_size=500` 决定窗口终点 1501。若把 batch_size 调到 500，则只有一个 range、并发优势消失但请求数减少——批大小与并发是一对需要配合调的旋钮，不是越大越好。

数据形态的演化：位点（一个整数）→ 半开区间 → 有序 `Chunk<LogRecord>` → 多个 partition → 物化结果列表 → 推进后的位点。位点始终是整个链条的锚：起点由它定，终点由它记，时效性也由它衡量。

再看工作线的时间重叠：`GetCollectionAndSegments` 在查 sysdb 的同时，三个 segment 的 prefetch 任务已经发出（在 `GetCollectionAndSegments` handler 后半段，按 rebuild/fn-consumer/普通路径分别预热相应段）。`FetchLogOperator` 的多个 read 在 `Semaphore` 下并发，返回的日志立刻进入 `Partition`，分区一旦切好就发物化任务——不必等所有批次都拉完才切分（实际实现是拉完整批后统一 partition，但物化阶段内部各分区并发）。整条链的关键是让 IO 等待（sysdb 查询、对象存储 GET）与 CPU 工作（日志解码、记录物化）尽量错开，这也是为什么位点、批大小、并发度这三个参数需要一起调。

## 关键取舍

**位点驱动 vs 扫描段。** 位点把「未合拢日志」变成一个明确区间，拉取无需读段内容；代价是依赖 sysdb 位点正确——位点落后就会拉到空结果，于是需要 `RequireCompactionOffsetRepair` 三态兜底。

**封顶窗口 vs 一次拉全。** `max_compaction_size` 把单次规模钉住，保证延迟可控、内存有界；代价是要多轮 compaction 才能追平大增量。函数边界还要求窗口必须对齐版本文件的合拢点，不对齐就拒绝。

**两种取法并存。** gRPC 逐条 read 兼容性好；pointer 直读 parquet 带宽高但需要 `fragment_fetcher` 配置与专用缓存。按部署环境选择，下游接口统一。

**专用缓存 vs 共享缓存。** FragmentFetcher 独立 cache 与索引缓存隔离，避免日志读取抖动挤掉热索引；代价是多一份缓存内存。

**并发物化 vs 串行。** 分区并发让 IO 与 CPU 重叠，代价是 `num_uncompleted_materialization_tasks` 计数与结果聚合的状态管理——空分区、backfill、错误都要正确处理，收敛逻辑比串行复杂。

## 边界与常见误解

**误解一：以为空日志结果就是成功。** 不是。起点是 `log_position+1`，若 scout 上界显示该有日志却拉到空，返回 `RequireCompactionOffsetRepair` 让上游修位点。只有分区本身为空（rebuild/source 路径）才直接返回 `Success`。

**误解二：以为拉取总量等于日志增量。** 不是。`maximum_fetch_count = max_compaction_size` 封顶窗口，增量超过上限时只拉前一段，剩下的留给下一轮 compaction。

**误解三：以为 `pulled_log_offset` 是应用段后的位点。** 不是。它是「拉到的最后一条日志的位点」，记录获取进度；真正推进 `log_position` 是后续把日志应用到段并 flush 时才发生。

**误解四：以为所有路径都走 FetchLog。** 不是。rebuild 走 `SourceRecordSegmentV2Operator` 从记录段源数据重建；fn-consumer 只读 record segment。只有普通增量 compaction 才构造 `FetchLogOperator`。

**误解五：以为函数消费的拉取范围可以任意截断。** 不是。`AsyncFnBoundaryPlan` 要求 completion offset 对齐版本文件里的合拢边界，窗口超过 `max_compaction_size` 或边界不存在都报错；无历史段时用空段作 reader，从 pre-compaction 状态读日志。

**误解六：以为 pointer 路径与 gRPC 路径返回不同结果。** 不是。两者都返回 `Chunk<LogRecord>`，下游的 partition/materialize 完全不感知差异——差异只在获取手段与缓存层级。

**误解七：以为 `log_start_offset` 与 `collection.log_position` 可以随意混用。** 不是。普通增量路径用 `collection.log_position + 1`，显式 `log_start_offset` 存在时优先用它 +1；函数边界路径则用 `AsyncFnBoundaryPlan.target_log_position` 派生的上界。三种来源各有场景，handler 里按条件分支依次判断，不能把位点当参数随便替换。

**误解八：以为物化任务数等于分区数就一定能收敛。** 不完全。rebuild 的 `SourceRecordSegmentV2Operator` 路径直接给出已分区的结果，handler 把计数重设为分区长度；普通路径按分区数设计数。任一路径若分区为空，都会立即返回 `Success(materialized=[])` 而不是等待计数归零——空分区是显式短路，不是靠计数自然到零。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs` | `LogFetchOrchestrator` / `initial_tasks` | 两种起点（普通 / 函数消费）、三态响应结构 |
| `rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs` | `Handler<GetCollectionAndSegmentsOutput>` / `partition` / `materialize_log` | 定位点、构造 FetchLog、切分并发物化、位点更新 |
| `rust/worker/src/execution/operators/fetch_log.rs` | `FetchLogOperator` / `run_grpc_pull` / `run_pointer_fetch` | 两种拉取策略、批大小并发与窗口封顶 |
| `rust/worker/src/execution/operators/fragment_fetch.rs` | `FragmentFetcher` / `fetch_records` | 专用缓存直读 parquet、HoleInLog 空洞检测 |
| `rust/worker/src/execution/orchestration/compact.rs` | `run_get_logs` / `CompactionContext` | 参数装配与三态分发 |
| `rust/worker/src/execution/orchestration/async_function_boundary.rs` | `AsyncFnBoundaryPlan` | 函数消费的边界对齐与历史段选择 |
| `rust/worker/src/execution/operators/materialize_logs.rs` | `MaterializeLogOperator` / `MaterializeLogOutput` | 分区物化任务与逻辑大小增量 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`log_fetch_orchestrator.rs` 的状态机与 `fetch_log.rs` 的两种拉取策略是本页出处。
- [Tokio Semaphore 文档](https://docs.rs/tokio/latest/tokio/sync/struct.Semaphore.html)：gRPC 路径用信号量控制并发 read 的机制说明。
- [Chroma 官方文档](https://docs.trychroma.com/)：集合位点与 compaction 语义的用户侧背景。

## 与主核 / AI 的关系

主核若要实现「写入即可查」，这一页最值得借鉴的是**用位点把「哪些数据还没进索引」显式化**：起点、终点、上限都是整数，拉取进度可度量、可恢复、可诊断。三态响应也值得照搬——把「数据拿成功了」「位点坏了」「需要补算」分开返回，上游不必从空结果里猜状态。函数消费的边界对齐则展示了另一种纪律：当数据获取要与外部函数的完成位点对齐时，用版本文件里的合拢点做硬边界，不对齐就拒绝，而不是勉强拉一个近似范围。

对 AI 应用而言，要点有三：一是查询能看到多新的写入，取决于日志拉取与 compaction 的进度，而不是段文件何时更新——刚写入的记录通常在日志里就能被查到，但极端写入洪峰下 `max_compaction_size` 封顶意味着要等多轮；二是位点落后会触发修复态，agent 侧若观察到查询结果缺最新数据，应检查位点而非盲目重试；三是函数消费场景的边界对齐意味着附加函数结果不会读到「半个合拢周期」的数据，语义更干净但也可能因边界不存在而失败。最后，`pulled_log_offset` 是一个可观测的进度量——运维与 agent 都可以用它回答「这条查询到底看得多新」。
