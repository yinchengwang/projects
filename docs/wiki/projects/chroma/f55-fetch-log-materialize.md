---
project: chroma
feature: fetch-log-materialize
title: FetchLog 与 MaterializeLogs：从原始日志到可查询的段内记录
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/operators/fetch_log.rs
    symbols: [FetchLogOperator, FetchLogOutput, FetchLogError, run_grpc_pull, run_pointer_fetch]
  - path: rust/worker/src/execution/operators/materialize_logs.rs
    symbols: [MaterializeLogOperator, MaterializeLogInput, MaterializeLogOutput, MaterializeLogOperatorError]
  - path: rust/segment/src/types.rs
    symbols: [materialize_logs, MaterializeLogsResult, MaterializedLogRecord, hydrate]
  - path: rust/types/src/operation.rs
    symbols: [Operation, MaterializedLogOperation]
  - path: rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs
    symbols: [LogFetchOrchestrator, num_uncompleted_materialization_tasks]
---

# FetchLog 与 MaterializeLogs：从原始日志到可查询的段内记录

## 先讲个场景

往 chroma 写一条记录时，数据先以日志的形式落进日志服务，还没有进入段（segment）。日志里躺着的是一串按位点排序的操作记录：`Add id_1`、`Update id_2`、`Delete id_1`、`Upsert id_3`……每条只是「对某个 id 做了什么动作」，带着动作里的字段值。但如果这时候来一次查询，算子没法直接拿这串日志做向量搜索——它没有 offset id、没有合并同一 id 的多次修改、不知道哪条记录最终是删除状态。

于是有两步必须发生。第一步 `FetchLogOperator` 按集合位点把未合拢的日志从日志服务拉回来——可以走 gRPC 的 `ScoutLogs + PullLogs`，也可以走 parquet fragment 的直接读取。第二步 `MaterializeLogs`（核心是 `materialize_logs` 函数）把这串原始操作「物化」成段内记录的形态：给每条记录分配 offset id、把同一 id 的多次操作合并成最终状态、区分是新增还是覆盖还是删除、把元数据增量折叠成最终结果。

这两步的产物是 `MaterializeLogsResult`，一种带 `MaterializedLogOperation` 状态的记录视图——它既不是原始日志，也不是已经写进段的 DataRecord，而是介于两者之间、可供 Filter、Limit、Projection 等算子直接消费的形态。这一页就讲清楚日志怎么拉回、怎么合并、为什么原始日志不能直接拿去做向量搜索。

## 一句话职责

`FetchLogOperator` 按集合位点用 gRPC 或 parquet fragment 两条路径拉回一段连续日志（`Chunk<LogRecord>`）；`MaterializeLogOperator` 先把日志按段分片，再对每个分片调 `materialize_logs` 把同一 id 的多次操作折叠成带 `MaterializedLogOperation` 状态的 `MaterializedLogRecord`，并累加逻辑大小变化，产出可查询的段内记录形态。

## 机制是什么

### 拉日志有两条路径，由 fragment_fetcher 决定

`FetchLogOperator` 的 docstring 明确列出两种策略，由 `fragment_fetcher: Option<Arc<FragmentFetcher>>` 是否为 `Some` 选择。`run` 里就一个判断：`if self.fragment_fetcher.is_some()` 走 `run_pointer_fetch`，否则走 `run_grpc_pull`。

gRPC 路径是默认路径：先 `scout_logs` 拿到日志的末尾位点（如果构造时传了 `log_upper_bound_offset` 就跳过这次 scout，直接用它作上界），再按 `batch_size` 把 `[start, limit)` 切成若干区间，用 `tokio::sync::Semaphore` 控制并发（上限 `fetch_log_concurrency`），对每个区间并发调 `log_client.read(...)`，最后 `sort_by_key(|f| f.log_offset)` 排成有序块。

fragment 路径面向新架构：先 `scout_log_fragments` 拿到一组 `FragmentPointer` 与 `first_uninserted_record_offset`，再把指针交给 `FragmentFetcher::fetch_records`，由它直接从对象存储读 parquet。两条路径最终都返回 `Chunk<LogRecord>`——这个统一的类型别名让下游的物化算子完全不关心日志是怎么拉回来的。

### 位点上界与最大条数双重裁剪

两个路径都做同样的双重裁剪。上界：`log_upper_bound_offset` 优先（调用方传的显式上界），否则用 scout 返回的末尾位点。条数上限：`maximum_fetch_count` 存在时，`limit_offset = min(limit_offset, start_log_offset_id + maximum_fetch_count as u64)`。这就是 f52 里 `IndexAndBoundedWal` 档的实现基础——设一个 `maximum_fetch_count = K`，日志最多只拉 K 条，查询延迟就有了上界。

gRPC 路径还用一个系统时间戳（`SystemTime::now().duration_since(UNIX_EPOCH).as_nanos() as i64`）作为读请求的 `timestamp` 参数传下去——这是读取的一致性快照标记，保证一批并发读看到同一时点的日志视图。

### 原始日志为什么不能直接搜索

`LogRecord` 里带的是 `OperationRecord`：一个 `operation` 字段（Add/Update/Upsert/Delete/BackfillFn）加上 document、embedding、metadata 等可选字段。它相对于可查询记录缺三样东西：

第一，没有 offset id。向量索引与段内部都用 `u32` offset id 寻址，日志里只有用户可见的字符串 id。搜索近邻返回的是 offset id，必须能反查到记录内容——这要靠物化时分配 offset id 并建立映射。

第二，同一 id 可能有多条日志。日志是 append-only 的操作序列，`Add id_1 → Update id_1 → Delete id_1` 三条记录描述的是「这个 id 最终被删除了」。直接搜索会把三条都当成独立记录，结果重复且错误。

第三，增量语义没折叠。`Update` 的 metadata 可能是 `{"a": None, "b": Some(v)}`——一部分要改、一部分要删；`Upsert` 在段里存在与否又是不同语义。物化要把这些增量合并成「最终 document」「最终 embedding」「要合并的 metadata」「要删除的 metadata key」四份确定结果。

### materialize_logs 的四步合并

`rust/segment/src/types.rs` 里的 `materialize_logs` 函数接受四个参数：可选的段 reader、日志块、可选的 `next_offset_id`（分片场景下避免 offset id 冲突）、`RecordSegmentReaderOptions`（布隆开关）。它做四件事：

**分配 offset id 起点。** 若传了 `next_offset_id` 就用它（分片场景每个分片带自己的原子计数器）；否则从段 reader 的 `get_max_offset_id()+1` 开始，段未初始化则从 1 开始。

**准备段里已有的记录。** 把日志里提到的 user id 排序去重后，批量 `load_user_id_to_id` 与 `load_id_to_data`，对每个在段里存在的 id 建一个 `MaterializedLogRecord::from_segment_offset_id`，初始状态 `Initial`。

**逐条应用日志操作。** 遍历日志，按 `Operation` 分派：`Add` 只在「段里存在但之前被删过」时覆盖（`DeleteExisting → OverwriteExisting`），其他状态跳过；`Delete` 把记录标记成 `DeleteExisting`；`Update`/`Upsert` 改 document/embedding/metadata 的最终值并设 `UpdateExisting`；`BackfillFn` 单独标记。

**折叠元数据增量。** `materialize_update_metadata` 把每次操作的 metadata 拆成「要合并的」与「要删除的 key」两张表，最终分别存进 `metadata_to_be_merged` 与 `metadata_to_be_deleted`——源码注释举例 `[Insert(a:h), Update(a:b,c:d), Update(a:e,f:g)]` 折叠成 `(a:e, c:d, f:g)`，后一次覆盖前一次。

### MaterializedLogRecord 用索引而非引用保存状态

`MaterializedLogRecord` 的每个字段都刻意设计成「可 Send」：例如 `final_document_at_log_index: Option<usize>` 而不是 `Option<&str>`——它只保存日志块里的索引，不持有对数据的引用。这样整个结构体可以跨线程传递（编排器的任务要在 dispatcher 间流动），代价是读取最终值时要用索引回查日志块。

字段分工很细：`offset_id_exists_in_segment` 标记记录是否来自段；`offset_id: AtomicU32` 是段里的偏移或待插入位置；`final_operation: MaterializedLogOperation` 是最终状态；`metadata_to_be_merged` 与 `metadata_to_be_deleted` 是折叠后的元数据两表；`final_document_at_log_index` 与 `final_embedding_at_log_index` 分别指向最后一次非空 document/embedding 的日志索引。`hydrate` 方法把这些索引回查、合并段基线后，产出一个 `HydratedMaterializedLogRecord`——这才是下游算子真正消费的完整记录。

<figure class="wiki-viz" data-viz="chroma-flm-matrix-grid" data-kind="matrix-grid" data-title="Operation 与段内存在性组合下的 MaterializedLogOperation 判定矩阵"></figure>

## 数据结构长什么样

### FetchLogOperator 的九个字段

```rust
pub struct FetchLogOperator {
    pub log_client: Log,
    pub batch_size: u32,
    pub start_log_offset_id: u64,
    pub maximum_fetch_count: Option<u32>,
    pub collection_uuid: CollectionUuid,
    pub tenant: String,
    pub database_name: DatabaseName,
    pub fetch_log_concurrency: usize,
    pub fragment_fetcher: Option<Arc<FragmentFetcher>>,
    pub log_upper_bound_offset: Option<u64>,
}
```

前八个是拉日志的全部参数，第九个 `fragment_fetcher` 选择读取策略，第十个 `log_upper_bound_offset` 是可选的显式上界。输入是单元类型 `()`——算子构造时就带齐了所有参数，`run` 不需要额外输入。输出 `FetchLogOutput = Chunk<LogRecord>`，一个类型别名。

### MaterializeLogInput 与 Output

```rust
pub struct MaterializeLogInput {
    logs: Chunk<LogRecord>,
    record_reader: Option<RecordSegmentReader<'static>>,
    offset_ids: Vec<Arc<AtomicU32>>,
    plan: RecordSegmentReaderOptions,
}
pub struct MaterializeLogOutput {
    pub result: PartitionedMaterializeLogsResult,
    pub collection_logical_size_delta: i64,
}
```

输入四个字段：日志块、可选段 reader、每个分片的 offset id 计数器向量、读取选项。输出除了分片后的物化结果，还有一个 `collection_logical_size_delta: i64`——这是本次物化带来的集合逻辑大小变化，用于计量。

`MaterializeLogOperator` 是零字段结构体，`new()` 返回 `Box<Self>`。它实现了 `Operator<MaterializeLogInput, MaterializeLogOutput>`，覆写 `run` 完成物化。

### MaterializedLogOperation 五个变体

| 变体 | 含义 | 对应场景 |
|---|---|---|
| `Initial` | 从段读出、尚未被日志改写 | 段里的基线记录 |
| `AddNew` | 段里不存在、日志里首次出现 | 新增记录 |
| `OverwriteExisting` | 段里有、日志里先删后加 | 删了又加回来 |
| `UpdateExisting` | 段里有、日志里更新 | 更新已有记录 |
| `DeleteExisting` | 段里有、日志里删除 | 删除已有记录 |

这五个变体是物化的「状态机输出」——原始日志的五种 `Operation` 经过段内存在性判定后，落进这五个状态之一。下游算子（Filter、Limit、Projection）只看这个状态就知道记录该不该出现、该读哪份数据。

### MaterializeLogsResult 与 Partitioned

`materialize_logs` 返回单个 `MaterializeLogsResult`，内部是三个字段：

```rust
pub struct MaterializeLogsResult {
    pub logs: Chunk<LogRecord>,
    pub materialized: Chunk<MaterializedLogRecord>,
    pub has_backfill: bool,
}
```

`logs` 是原始日志块，`materialized` 是物化后的记录块，两者按下标一一对应——迭代器 `MaterializeLogsResultIter` 同时拿着两个 Chunk 的游标，所以每条物化记录都能回查到产生它的原始日志。`has_backfill` 标记这批日志里有没有 `BackfillFn`——有回填时下游要走额外的回填路径，这是从物化阶段就传递出去的信号。

`MaterializeLogOperator` 返回的是 `PartitionedMaterializeLogsResult`，内部是 `Vec<MaterializeLogsResult>`，每个分片一份。分片化是为了让多个物化任务并行——`LogFetchOrchestrator` 把日志切成多个 partition，对每个 partition 起一个 `MaterializeLogOperator` 任务，用 `num_uncompleted_materialization_tasks` 计数，全部完成后再汇总。

### 元数据增量的两张表

`materialize_update_metadata`（types.rs 里的私有函数）把一次 `Update` 的 metadata 拆成两半：值为 `Some` 的 key 进「要合并的表」，值为 `None` 的 key 进「要删除的 key 集合」。多次操作逐次折叠后存进 `MaterializedLogRecord` 的 `metadata_to_be_merged` 与 `metadata_to_be_deleted`。源码注释特意强调两张表「guaranteed to be disjoint」——同一个 key 不会同时出现在两张表里，后一次操作会把它从前一张表移到后一张。这个不变量让 hydrate 时可以直接分别 apply，不必担心冲突顺序。

### Chunk 是两处共用的容器

原始日志与物化结果都用 `Chunk<T>` 承载——`FetchLogOutput` 是 `Chunk<LogRecord>`，`MaterializeLogsResult` 里的 `materialized` 是 `Chunk<MaterializedLogRecord>`。`MaterializeLogsResultIter` 同时拿着两个 Chunk 的游标，按下标把物化记录与产生它的原始日志配对。这个共用容器的设计让「回查日志索引取最终字段值」变得直接：索引就是 Chunk 的下标，不需要额外维护映射表。

<figure class="wiki-viz" data-viz="chroma-flm-cache-hierarchy" data-kind="cache-hierarchy" data-title="日志从 gRPC/对象存储到内存、物化结果、段写回的层级搬运"></figure>

## 怎么实现的

### 第一步：算子按 fragment_fetcher 分派

`FetchLogOperator::run` 判断 `fragment_fetcher.is_some()`，分别调 `run_grpc_pull` 或 `run_pointer_fetch`。两条路径共享位点上界与条数上限的裁剪逻辑，只是数据来源不同。

### 第二步 gRPC 路径：scout 后并发拉取

`run_grpc_pull` 先用 `log_upper_bound_offset` 或 `scout_logs` 得到上界，再用 `maximum_fetch_count` 收窄。然后按 `batch_size` 切窗口，每个窗口一个 async reader，用 `Semaphore(fetch_log_concurrency)` 限流。`futures::future::join_all` 等所有批次完成，把结果 extend 进一个 Vec，最后按 `log_offset` 排序返回 `Chunk`。排序这一步保证物化时日志按位点顺序应用——这是「后一次操作覆盖前一次」正确性的前提。

### 第二步 fragment 路径：scout fragment 后直读对象存储

`run_pointer_fetch` 调 `scout_log_fragments` 拿到 `FragmentPointer` 列表与 `first_uninserted_record_offset`（作为默认上界），再调 `fragment_fetcher.fetch_records(&pointers, start, limit, concurrency)` 直接从对象存储读 parquet。这条路径省去了 gRPC 逐批拉取的往返，适合日志量大、fragment 已落盘的场景。

### 第三步：物化前按段分片

`MaterializeLogOperator::run` 先按 `record_reader.partition_logs(&logs, &plan)` 把日志切成每个分片一组；段 reader 不存在时退化成 `vec![logs.clone()]`（单个分片）。`partition_logs` 按 offset id 或 user id 的哈希把日志分配到分片，与写入侧的分片纪律一致。

### 第四步：每个分片独立物化

对每片日志，`run` 取对应的 shard reader 与 `offset_ids[shard_idx]`，调 `materialize_logs(shard_reader, logs, offset_id, plan)`。分片独立意味着每片有自己的 offset id 原子计数器，不会跨片冲突——这正是 `next_offset_id` 参数存在的理由。

### 第五步：物化后计算逻辑大小变化

每个分片的物化结果遍历每条记录，`hydrate` 后调 `compute_logical_size_delta_bytes()`：新大小（user id + embedding + metadata + document）减去旧大小（段里原记录的对应字段），求和得到 `shard_delta`。所有分片的 delta 累加成 `collection_logical_size_delta`。这是「这次写入让集合长大了多少」的精确度量。

### 第六步：打包成分片结果

所有分片物化完，装进 `PartitionedMaterializeLogsResult { shards }`，与 `collection_logical_size_delta` 一起返回 `MaterializeLogOutput`。编排器的 handler 收到后更新未完成任务计数，全部完成才继续下一步（如 apply logs 写段）。

<figure class="wiki-viz" data-viz="chroma-flm-timeline-gantt" data-kind="timeline-gantt" data-title="拉日志、分片、物化与写段几条工作线在时间轴上的重叠关系"></figure>

## 一次操作里数据怎么变

用一条具体的日志序列看物化如何折叠。假设段里已有记录 `id_1`（offset 5，doc:"old", emb:[1,2,3], meta:{a:old}），日志里有五条未合拢记录：

| 位点 | 操作 | 内容 |
|---|---|---|
| 101 | Add | id_2, doc:"new2", emb:[4,5,6] |
| 102 | Update | id_1, meta:{a:new, b:v} |
| 103 | Delete | id_2 |
| 104 | Upsert | id_1, doc:"new1" |
| 105 | BackfillFn | id_3 |

`FetchLogOperator` 拉回这五条，`FetchLogOutput` 是按位点排序的 `Chunk`。

物化开始：段里存在的 id 集合是 `{id_1, id_2, id_3}`（日志里提到的），批量读段后 `id_1` 拿到 offset 5、状态 `Initial`。`id_2` 与 `id_3` 段里不存在，不建基线。

逐条应用：

- 位点 101 `Add id_2`：段里没有 → `AddNew`，offset 从 max+1 分配（比如 6），doc/emb 记进日志索引。
- 位点 102 `Update id_1`：段里有 → `UpdateExisting`，meta 折叠成 `{a:new, b:v}`（原 `{a:old}` 的 a 被覆盖）。
- 位点 103 `Delete id_2`：`id_2` 当前是 `AddNew`，删除把它从结果里移除（新增后删除等于没新增）。
- 位点 104 `Upsert id_1`：段里有且已是 `UpdateExisting`，Upsert 转成 Update，doc 改成 "new1"，meta 保持不变。
- 位点 105 `BackfillFn id_3`：标记回填，不直接产生记录。

最终 `MaterializeLogsResult` 里只有一条有效记录：`id_1`，offset 5，`UpdateExisting`，doc:"new1"（位点 104 覆盖），emb 沿用段里的 [1,2,3]（日志没改 embedding），meta `{a:new, b:v}`。`id_2` 因为「新增后删除」消失，`id_3` 是回填不算普通记录。

看逻辑大小变化：`id_1` 的旧大小是 `id.len + emb + meta({a:old}) + doc("old")`，新大小是 `id.len + emb + meta({a:new,b:v}) + doc("new1")`，delta 是 metadata 增加一个 key 与 document 长度变化。这一条记录的 delta 加进 `collection_logical_size_delta`。

再看分片场景：假设 `num_shards=2`，上面五条日志按哈希分到两个 partition。每片带自己的 `next_offset_id` 原子计数器，比如分片 0 从 6 开始、分片 1 从 100 开始。这样两片并行物化时，新增记录的 offset id 不会撞车——这就是 `offset_ids: Vec<Arc<AtomicU32>>` 必须按分片传的原因。

最后看一条 `Update` 的 metadata 折叠细节。假设位点是 `Update id_1, metadata={a:"new", b:None, c:"v"}`：值非 None 的 `a` 与 `c` 进 `metadata_to_be_merged`，值为 None 的 `b` 进 `metadata_to_be_deleted`。hydrate 时先从段基线拿到 `{a:old, b:old, d:old}`，应用合并表覆盖 a、c，应用删除表移除 b，最终得到 `{a:new, c:v, d:old}`——d 没被日志提到所以保留。如果后来又有一条 `Update id_1, metadata={a:None}`，a 会从合并表移到删除表（两表不重叠的不变量保证它不会同时出现在两边），最终 a 也被移除。这个「设置 / 删除」两路分流正是局部元数据更新的语义核心：把 key 设为 None 与完全不提这个 key 是两件不同的事。

再补一个 embedding 缺失的边界：`from_log_record` 里如果一条日志记录的 `embedding` 是 None 且它是新增记录（`offset_id_exists_in_segment=false`），会直接返回 `LogMaterializerError::EmbeddingMaterialization` 错误——chroma 不允许一条新记录没有 embedding。但 `Update` 的 embedding 为 None 是合法的（表示「这次不改 embedding」），此时 `final_embedding_at_log_index` 保持指向更早的非空值。这个不对称说明物化对「新增必须有向量、更新可以省略向量」做了显式区分。

## 关键取舍

**两条拉日志路径并存而不是统一。** gRPC 路径通用、fragment 路径适合大日志直读对象存储。代价是两套代码要维护同样的位点裁剪逻辑；收益是不同规模与架构的部署能选最合适的路径，且下游物化只看 `Chunk<LogRecord>`，完全解耦。

**物化按分片并行而不是串行。** `partition_logs` 把日志切分后每片独立物化，`num_uncompleted_materialization_tasks` 计数等全部完成。代价是 offset id 要用原子计数器按分片隔离；收益是物化时间随分片数摊薄，大集合的日志补齐不会成为查询瓶颈。

**用日志索引而非引用保存字段。** `final_document_at_log_index` 存 `usize` 索引而不是 `&str` 引用，让 `MaterializedLogRecord` 可 Send。代价是每次取最终值要回查日志块；收益是物化结果能跨线程在 dispatcher 间流动——这是编排架构的硬约束。

**元数据增量拆成合并表与删除表。** `metadata_to_be_merged` 与 `metadata_to_be_deleted` 保证不重叠，语义清晰。代价是 hydrate 时要合并两张表；收益是「删除某个 key」与「设置某个 key」不会互相覆盖——这是 metadata 局部更新的正确性基础。

**逻辑大小变化随物化一起算。** `compute_logical_size_delta_bytes` 在每片物化后立刻算，打包进 `MaterializeLogOutput`。代价是每条记录要 hydrate 一次；收益是计量与实际物化的记录严格对应，不会因后续步骤改变而失真。

## 边界与常见误解

**误解一：以为 FetchLog 只有 gRPC 一条路。** 它还有 fragment 路径——`fragment_fetcher` 为 Some 时走 `scout_log_fragments` 加对象存储直读，适合新架构的大日志场景。

**误解二：以为 `maximum_fetch_count` 只是性能优化。** 它同时是一致性工具——f52 的 `IndexAndBoundedWal` 档正是用它把日志拉取限制在 K 条内，给出「最多落后 K 条」的一致性上界。

**误解三：以为物化就是把日志原样转成记录。** 它要折叠同一 id 的多次操作、分配 offset id、合并元数据增量、判定最终状态——原始日志根本不能直接搜索，这是物化存在的全部理由。

**误解四：以为 `Add` 总是产生一条新记录。** 段里已存在且之前没被删过时，`Add` 会被跳过（源码注释「Invalid add so skip」）；只有 `DeleteExisting → Add` 才转成 `OverwriteExisting`。

**误解五：以为 `Upsert` 是一个独立的物化状态。** 不是。所有 Upsert 都被转成 `UpdateExisting` 或 `AddNew`——`MaterializedLogOperation` 五个变体里没有 Upsert。

**误解六：以为 `MaterializedLogRecord` 直接存最终字符串。** 它存的是日志索引（`final_document_at_log_index`），通过索引回查日志块取最终值。这是为了可 Send，不是疏忽。

**误解七：以为 `collection_logical_size_delta` 是物理字节数。** 它是逻辑大小变化——按 id、embedding、metadata、document 的内容长度算，不含 blockfile 的物理开销或对齐。

**误解八：以为日志拉取与物化是一个算子。** 它们是两个独立算子：`FetchLogOperator` 只拉日志返回 `Chunk<LogRecord>`，`MaterializeLogOperator` 才做折叠。编排器把两者串成链。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/operators/fetch_log.rs` | `FetchLogOperator` / `run_grpc_pull` | 按位点并发拉取 gRPC 日志并排序 |
| `rust/worker/src/execution/operators/fetch_log.rs` | `run_pointer_fetch` | fragment 指针直读对象存储路径 |
| `rust/worker/src/execution/operators/fetch_log.rs` | `FetchLogOutput` | `Chunk<LogRecord>` 类型别名 |
| `rust/worker/src/execution/operators/materialize_logs.rs` | `MaterializeLogOperator` / `run` | 按分片物化并计算逻辑大小变化 |
| `rust/worker/src/execution/operators/materialize_logs.rs` | `MaterializeLogInput` / `MaterializeLogOutput` | 输入输出结构与分片结果 |
| `rust/segment/src/types.rs` | `materialize_logs` | 四步折叠：分配 offset、读段基线、应用操作、合并元数据 |
| `rust/segment/src/types.rs` | `MaterializedLogRecord` / `hydrate` | 用日志索引保存状态、回查段基线产出完整记录 |
| `rust/types/src/operation.rs` | `Operation` / `MaterializedLogOperation` | 五种原始操作到五种物化状态的映射 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`fetch_log.rs` 与 `materialize_logs.rs` 是本页所有符号的出处，`types.rs` 里的 `materialize_logs` 是物化核心。
- [Chroma 官方文档：Collections](https://docs.trychroma.com/docs/collections/overview)：集合与写入的基本概念，理解日志未合拢状态的来源。

## 与主核 / AI 的关系

主核的 WAL 在恢复时按顺序重放事务日志到数据页，chroma 的 `materialize_logs` 做的是类似的事——把 append-only 的操作序列折叠成可查询的记录状态。区别在于主核在崩溃恢复时才重放，chroma 在每次查询前都要物化未合拢日志，因为查询必须看到最新写入。

对 agent 工程有三条启示。其一，**原始事件流不是可查询状态**：agent 收集到的日志、对话、操作序列要先折叠成「当前状态视图」才能支撑查询——这正是物化的本质。其二，**增量要拆成合并与删除两路**：metadata 的 `to_be_merged` 与 `to_be_deleted` 两张表保证局部更新不互相覆盖，这是处理「部分字段更新」的通用模式。其三，**并发要求会倒逼数据布局**：为了让物化结果跨线程流动，字段用索引而非引用——架构约束（Send）直接塑造了数据结构的选择，这类决策要在设计初期就考虑。
