---
project: chroma
feature: get-orchestrator
title: GetOrchestrator 点查与投影：按 id 取记录、只投影请求的字段
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/get.rs
    symbols: [GetOrchestrator, GetError, initial_tasks, fetched_logs, pulled_log_bytes]
  - path: rust/worker/src/execution/operators/projection.rs
    symbols: [ProjectionInput, ProjectionOutput, ProjectionError, needs_data]
  - path: rust/types/src/execution/operator.rs
    symbols: [Projection, ProjectionRecord, GetResult]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentReaderShard, RecordSegmentReaderOptions, load_id_to_data, load_id_to_user_id, get_data_for_offset_id]
  - path: rust/worker/src/execution/operators/prefetch_segment.rs
    symbols: [PrefetchSegmentOperator, PrefetchSegmentInput, PrefetchSegmentOutput]
---

# GetOrchestrator 点查与投影：按 id 取记录、只投影请求的字段

## 先讲个场景

你在一个集合上调用 `get(ids=[...])`，想按用户 id 取回一批记录的 document、metadata 或 embedding。这件事看起来简单——按 id 查表返回——但在 chroma 的分布式架构里，一条记录可能同时存在于两个地方：已经合拢进段（segment）的旧数据，和还在日志里没合拢的新写入。你刚 upsert 的记录八成还在日志里，而三个月前写入的记录早已进段。一次点查必须同时看这两处，还要把结果按调用方请求的字段裁剪后返回。

更微妙的是「只返回请求的字段」。如果调用方只要 id 和 document，就绝不该把 embedding 和 metadata 也序列化回去——那可能是几百维的浮点数组和一大段元数据，白白吃掉网络带宽与反序列化时间。反过来，如果调用方明确要 embedding，而某条记录的日志里只有 document 没带 embedding，就要走段 reader 把缺失的字段补齐；补不齐时也不能把整条记录都判为不存在，而是让那个字段留空。这就是「缺失字段返回空而不是整条」的真实含义：投影是按字段逐个装配的，不是把整条记录整体搬过来。

`GetOrchestrator` 就是把这条点查链串起来的编排器。它在启动阶段同时派出两个段的预取任务和一个拉日志任务，等日志回来后依次经过分片过滤、条件过滤、limit 截断，最后交给 `Projection` 算子逐字段装配。这一页讲清楚三件事：这条链如何并行起步、投影算子如何决定「全量装配」还是「只取 id」两条路径、以及字段缺失时为什么返回空字段而不是丢记录。

## 一句话职责

`GetOrchestrator` 把一次按 id 的 `get` 请求拆成「预取两个段 + 拉日志 → 分片过滤 → 条件过滤 → limit → 投影」的算子链，`Projection` 算子按 `document`/`embedding`/`metadata` 三个布尔标志决定是全量装配还是只取 id，日志命中的记录走 `hydrate`、段命中的走 `get_data_for_offset_id`，未请求或缺失的字段留 `None`。

## 机制是什么

### 点查是一条编排链，不是一次查表

`GetOrchestrator` 在 `rust/worker/src/execution/orchestration/get.rs` 里定义，实现了 `Orchestrator` trait。它持有十二个字段：编排上下文 `context`、任务队列长度 `queue`、blockfile provider、集合与段的描述 `collection_and_segments`、拉日志算子 `fetch_log`、已拉回日志的缓存 `fetched_logs: Option<FetchLogOutput>`、三个流水算子 `filter`/`limit`/`projection`、全文暴力验证上限 `bruteforce_candidate_limit`、布隆过滤器管理器、分片号 `shard_index` 与分片总数 `num_shards`、以及结果回送通道 `result_channel`。

源码 docstring 用一张 ASCII 图画出流水线：on_start → FetchLogOperator → FilterOperator → LimitOperator → ProjectionOperator → result_channel。值得注意的是 docstring 里的图只画了四个算子，但实际的 `initial_tasks` 还额外派了两个预取任务，而且分片过滤算子 `FilterLogsForShardOperator` 也没画进图里——图是早期版本，代码已经演进。读页时要以代码为准：真实链条比图长。

每个算子的产物通过 `Handler<TaskResult<...>>` 回传给编排器，编排器再派发下一个算子。这种「算子算完、编排器接线」的模式与前面几页的 Search、Count 编排完全一致，区别只在这条链的算子集合：没有 Knn、没有 Rank，因为点查不需要距离与排序。

### 起步阶段：两个预取任务与一个拉日志任务并行

`initial_tasks` 返回三个任务。第一个是预取记录段：`PrefetchSegmentOperator::new()` 配 `PrefetchSegmentInput::new_with_shard(record_segment, provider, Some(shard_index))`。第二个是预取元数据段，结构相同只是换成 `metadata_segment`。第三个才是 `FetchLogOperator`。

两个预取任务都有一个刻意的设计：它们的 tracing span 用 `tracing::info_span!(parent: None, ...)` 创建，注释写明「Prefetch task is detached from the orchestrator」——预取的耗时不计入主查询的 span 父子关系，只是通过 `add_link` 关联。这个细节说明预取在可观测性上被当作「后台铺垫」，不是查询主链路的一环。它呼应了选题里那句「避免搜索中途等远程拉取」：预取在日志拉取的同时就把段的 blockfile 装进缓存，等 `Projection` 真正要读段时，数据已经在本地了。

`queue_size()` 返回构造时传入的 `queue`（server.rs 里硬编码为 1000），编排框架用它控制任务并发上限。三个初始任务同时投出去，谁先完成谁先触发对应的 handler。

### 三段 handler 接力把 offset id 送到投影

`Handle<TaskResult<FetchLogOutput, FetchLogError>>` 收到日志后，先 `ok_or_terminate` 检查成功，然后把日志交给 `FilterLogsForShardOperator`——它按 `shard_index`/`num_shards` 把日志切成当前分片该处理的子集。`Handle<TaskResult<FilterLogsForShardOutput, ...>>` 收到分片日志后做两件事：把结果存进 `self.fetched_logs`，再派发 `Filter` 算子做条件过滤。

`FilterOutput` 里有两组 offset id：`log_offset_ids`（日志命中的）和 `compact_offset_ids`（段命中的）。`Handle<TaskResult<FilterOutput, ...>>` 把它们连同存好的 `fetched_logs` 一起交给 `Limit` 算子做截断。`Handle<TaskResult<LimitOutput, ...>>` 拿到 `output.offset_ids` 后构造 `ProjectionInput`，其中 `offset_ids: output.offset_ids.iter().collect()` 把截断后的 offset id 收集成 `Vec<u32>`。最后 `Handle<TaskResult<ProjectionOutput, ...>>` 把投影结果连同一段字节统计打包成 `GetResult` 发回结果通道。

贯穿这几步的 `fetched_logs` 是一个 `Option`，用 `expect("FetchLogOperator should have finished already")` 取出——这是编排器里典型的「用 Option 表达阶段不变量」写法：到 Limit/Projection 阶段时日志必然已经拉回，否则就是代码 bug。

### 投影是逐字段装配，不是整条搬运

`Projection` 算子定义在 `rust/worker/src/execution/operators/projection.rs`，但它的参数结构 `Projection` 定义在 `rust/types/src/execution/operator.rs`，只有三个布尔字段：`document`、`embedding`、`metadata`。这三个布尔正是「按请求字段投影」的开关来源——它们从 gRPC 请求里的 `ProjectionOperator` 转换而来。

算子的 `run` 第一步处理空输入：`offset_ids` 为空时直接返回 `ProjectionOutput { records: vec![] }`，连 reader 都不建。接着算 `needs_data = self.document || self.embedding || self.metadata`——只要请求了三类内容中的任意一类，就走全量装配路径；三类全 false 时走轻量 id-only 路径。这个布尔是整条投影逻辑的分水岭。

### 两条装配路径与字段缺失的处理

全量路径用 `try_join_all` 并发处理每个 offset id。对每一个 id，先查 `offset_id_to_log_record`（由 `materialize_logs` 的结果按 offset id 建成的 HashMap）：命中就 `log.hydrate(...)` 得到合并后的记录，未命中就走段 reader 的 `get_data_for_offset_id(*offset_id)`。然后在装配 `ProjectionRecord` 时，每个字段都套一层请求开关：`document.filter(|_| self.document)`、`self.embedding.then_some(...)`、`self.metadata.then_some(...).filter(|m| !m.is_empty())`。

这里有两个关键点。第一，即使从日志或段里读到了 document 值，只要 `self.document` 是 false，`.filter(|_| self.document)` 就把它变成 `None`——字段值存在不等于要返回。第二，日志命中分支的 metadata 额外加了 `!is_empty()` 过滤：空元数据也返回 `None`（段命中分支只按开关过滤，不做空判断）。这正是「缺失字段返回空」的实现：不是把整条记录丢弃，而是让未被请求或为空的字段以 `None` 出现在结果里，id 字段始终保留。

轻量路径（三类全 false，例如 delete-where 场景）顺序遍历 offset id，只取 user id（`log.get_user_id(...)` 或 `reader.get_user_id_for_offset_id(...)`），其余三个字段一律填 `None`。源码注释说明这条路径不并发，因为 blockfile 已在上面预取进缓存，每次查询都是内存命中，无需为每个 id 起一个 future。

<figure class="wiki-viz" data-viz="chroma-go-array-segments" data-kind="array-segments" data-title="offset_ids 数组如何切成日志命中段与段命中段，投影字段按请求开关逐位装配"></figure>

### 布隆预检与未初始化段的降级

`Projection` 建 reader 时，如果记录段尚未初始化（`UninitializedSegment`），把 reader 置为 `None` 而不是报错——这与 f52 的 count 降级策略一致。构造 `RecordSegmentReaderOptions` 时，`use_bloom_filter` 的开关条件是「布隆管理器存在且 `input.logs.len() >= mgr.storage_fetch_threshold()`」——日志量大到值得预检才开布隆，这条规则与前面几页完全一致。

reader 建好后还有一次预取：全量路径调 `reader.load_id_to_data(offset_id_set)`，轻量路径调 `reader.load_id_to_user_id(offset_id_set)`。这是段内部的 blockfile 预热，与 `initial_tasks` 里的 `PrefetchSegmentOperator` 是两级不同的预取——前者预热整个段的 blockfile，后者按具体 offset id 预热数据。两级叠加后才真正执行 `materialize_logs` 与字段装配。

## 数据结构长什么样

### 输入 ProjectionInput 的六个字段

```rust
pub struct ProjectionInput {
    pub logs: Chunk<LogRecord>,
    pub blockfile_provider: BlockfileProvider,
    pub record_segment: Segment,
    pub offset_ids: Vec<u32>,
    pub bloom_filter_manager: Option<BloomFilterManager>,
    pub shard_index: u32,
}
```

`logs` 是 `FilterLogsForShardOutput` 传下来的分片日志块；`offset_ids` 是 Limit 截断后要投影的 offset id 列表，类型是 `Vec<u32>`——投影全程在内部 id 空间工作，用户可见的字符串 id 要通过 `get_user_id_for_offset_id` 或日志记录的 `get_user_id` 转换出来。`shard_index` 决定读段的哪个分片。

### 输出 ProjectionRecord 的四个字段

```rust
pub struct ProjectionRecord {
    pub id: String,
    pub document: Option<String>,
    pub embedding: Option<Vec<f32>>,
    pub metadata: Option<Metadata>,
}
```

`id` 是必有字段，三个内容字段都是 `Option`——这就是「缺失字段返回空」在类型层面的表达。`ProjectionOutput` 只包一个 `records: Vec<ProjectionRecord>`，顺序与输入的 `offset_ids` 一致。

### GetResult 把结果与计费绑在一起

```rust
pub struct GetResult {
    pub pulled_log_bytes: u64,
    pub result: ProjectionOutput,
}
```

`GetOrchestrator` 在最后的 handler 里算 `pulled_log_bytes`：`self.fetched_logs.iter().map(|(l, _)| l.size_bytes()).sum()`——对本分片实际拉取的每条日志求字节数再求和。这个口径和 f52 的 count 一样是「本分片实际处理的日志量」，不是网关拉回的总量。server.rs 把 `GetResult` 转成 proto 响应时，records 逐个 `TryInto`，`pulled_log_bytes` 原样透传。

### 三个布尔标志的四层传递

`document`/`embedding`/`metadata` 这三个布尔是整条投影链的灵魂，它们在四层里各存一份：gRPC 的 `chroma_proto::ProjectionOperator` → `chroma_types::operator::Projection`（参数）→ workers 里的 `ProjectionInput`/`Projection` 算子实例 → 返回的 `chroma_proto::ProjectionRecord`。`Projection` 实现了与 proto 的双向 `From` 转换，字段逐字对应，没有语义变化。

<figure class="wiki-viz" data-viz="chroma-go-layer-graph" data-kind="layer-graph" data-title="同一份投影字段开关在 proto、types、operators、segment 四层的副本与传递方向"></figure>

### 错误类型分两类

`ProjectionError` 的错误来源分成两段：日志物化阶段的 `LogMaterializer`、`RecordSegment`（box 的动态错误）；段访问阶段的 `RecordReader`（建 reader 失败）、`RecordSegmentUninitialized`、`RecordSegmentPhantomRecord(u32)`、`SegmentShard`。其中 `RecordSegmentPhantomRecord` 是投影特有的：日志里没有、段里也查不到的 offset id——段被删过却又被引用，属于数据不一致，源码把它归为 `Internal` 错误码。`GetError` 则把 FetchLog、Filter、Limit、Projection、Channel、Panic、Result、Aborted 全部汇总，与 Count 编排的纪律一致。

这里值得补一处细节：`MaterializedLogRecord` 在 `rust/segment/src/types.rs` 里定义，`hydrate` 方法把日志里的增量字段与段里的基线字段合并成一条完整记录——日志里只改了 document 时，embedding 与 metadata 从段基线继承，所以返回的字段可能来自两个不同的物理位置。这也是为什么投影必须先建 `offset_id_to_log_record` 索引再做装配：只有先判定「这条 id 在日志里有没有新版本」，才知道该走 `hydrate` 还是直接读段。

### 预取在两级上各做一次

第一级是编排器的 `PrefetchSegmentOperator`：它把整个段的 blockfile 按 `filepaths_to_prefetch` 列出的路径预热进 `BlockfileProvider` 缓存，不关心具体查哪些 offset id。第二级是 `Projection::run` 里的 `load_id_to_data` / `load_id_to_user_id`：它按本次请求的具体 offset id 集合预热记录段内部的数据块。两级的目标不同——第一级加载段文件的所有 blockfile，第二级把具体 id 所在的数据块提前展开。源码把第二级放在 `materialize_logs` 之前，正是为了让后面每一次 `get_data_for_offset_id` 都是缓存命中。

## 怎么实现的

### 第一步：server 装配编排器

`WorkerServer` 的 `get` 入口先从请求里取出 `get_inner`：filter、limit、projection 三个算子描述各自 `ok_or(...)` 校验，缺失就报 `Invalid Filter/Scan/Projection Operator`。然后 `GetOrchestrator::new(...)` 传入 blockfile provider、dispatcher、硬编码队列长度 1000、集合与段、`fetch_log`、`filter.try_into()`、`limit.into()`、`projection.into()`、全文暴力验证上限、布隆管理器、分片号与分片数。projection 从 proto 转换而来，三个布尔标志就此进入编排器。

### 第二步：并行起步三个任务

`initial_tasks` 造两个 `PrefetchSegmentOperator` 任务分别预热记录段与元数据段，span 用 `parent: None` 脱离主链路；再造一个 `FetchLogOperator` 任务拉日志。三个任务同时通过 `wrap` 包装（附带 receiver 与取消令牌）返回。这一步的并行性是点查低延迟的关键铺垫：段 blockfile 预热与日志拉取同时进行，互不等待。

### 第三步：日志回来后按分片过滤并缓存

`FetchLogOutput` handler 把日志交给 `FilterLogsForShardOperator`。它按 offset id 的哈希把日志分配到当前分片。返回的 `FilterLogsForShardOutput` 被存进 `self.fetched_logs`，同时作为 `FilterInput.logs` 派发条件过滤算子。

### 第四步：过滤与 limit 收窄 offset id

`Filter` 算子按 where 条件算出合格记录的 offset id，输出 `log_offset_ids` 与 `compact_offset_ids` 两组。`Limit` 算子拿这两组 id 加上 `fetched_logs` 做截断，产出最终的 `offset_ids: Vec<u32>`。到这一步，候选集合已经从「整段加整段日志」收窄到「符合条件的、截断后的、当前分片的 offset id 列表」。

### 第五步：构造投影输入并派发

`LimitOutput` handler 用 `output.offset_ids.iter().collect()` 收集 offset id，连同 `fetched_logs`、`blockfile_provider`、`record_segment`、布隆管理器、分片号构造 `ProjectionInput`，派发 `Projection` 算子。注意传入的是截断后的 id，所以投影只装配真正要返回的那批记录——这是「不必读整个记录段」的直接原因。

### 第六步：建 reader 与两级预取

`run` 先判断 `offset_ids.is_empty()`，空则直接返回空结果。否则 `SegmentShard::try_from` 得到分片，`Box::pin(RecordSegmentReaderShard::from_segment(...))` 建 reader（未初始化则为 None）。接着按 `needs_data` 选择 `load_id_to_data` 或 `load_id_to_user_id` 预热 blockfile——这是段内部按 offset id 的预热。

### 第七步：物化日志并建 offset id 索引

`materialize_logs(&record_segment_reader, input.logs.clone(), None, &plan)` 把日志物化成 `MaterializeLogsResult`，再按 offset id 建 `offset_id_to_log_record: HashMap<u32, &MaterializedLogRecord>`。这张表是「日志里最新状态的记录」索引：同一 id 在日志里改了多次，物化后只留最终状态。查某条记录时先看它在不在日志里，在就是用最新的。

### 第八步：全量路径并发装配字段

`needs_data` 为真时，为每个 offset id 起一个 async future，用 `try_join_all` 并发。每个 future 里：命中日志就 `log.hydrate(...)` 合并出完整字段，未命中就 `reader.get_data_for_offset_id(*offset_id)`（reader 为 None 时返回 `RecordSegmentUninitialized` 错误，查不到返回 `RecordSegmentPhantomRecord`）。然后逐字段套请求开关装配 `ProjectionRecord`。并发度由结果集大小界定，源码注释说明「query result sets are typically bounded」。

### 第九步：轻量路径顺序取 id

`needs_data` 为假时顺序遍历，只调 `get_user_id` 或 `get_user_id_for_offset_id` 取用户 id，三个内容字段填 `None`。源码注释明确说这里不并发：blockfile 已在第六步预热，每次查询都是缓存命中，起 future 反而增加调度开销。

### 第十步：打包结果并计费

最后一个 handler 把 `ProjectionOutput` 与 `pulled_log_bytes` 打包成 `GetResult`，`terminate_with_result(Ok(...))` 发回结果通道。`pulled_log_bytes` 从 `fetched_logs` 里对每条日志调 `size_bytes()` 求和——即使某些日志里的记录最终没被投影返回，只要拉了就计费。这是「按实际拉取量」而非「按返回结果量」的计费口径。

<figure class="wiki-viz" data-viz="chroma-go-trace-path" data-kind="trace-path" data-title="一次 get 调用沿预取、拉日志、过滤、limit、投影走过的点与跳过的点"></figure>

## 一次操作里数据怎么变

用一个具体例子看投影如何装配。假设集合已合拢的段里有三条记录：offset 1 = (id:"a", doc:"old", emb:[1,2,3], meta:{k:v})，offset 2 = (id:"b", doc:"hello", emb:[4,5,6], meta:{})，offset 3 = (id:"c", doc:"world", emb:[7,8,9], meta:{x:y})。未合拢日志里有两条新写入：offset 4 = (id:"d", doc:"new", emb:[10,11,12])，以及一条对 offset 2 的 Upsert 把 doc 改成 "updated"。

调用方执行 `get(ids=["a","b","d"], include=["document"])`——只要 document，不要 embedding 与 metadata。过滤与 limit 后 `offset_ids = [1, 2, 4]`，`needs_data = true`（因为 document 为 true）。

| offset | 来源 | hydrate/读段结果 | document 开关 | embedding 开关 | metadata 开关 | 最终 ProjectionRecord |
|---|---|---|---|---|---|---|
| 1 | 段命中 | doc:"old", emb:[1,2,3], meta:{k:v} | true → "old" | false → None | false → None | id:"a", doc:"old", emb:None, meta:None |
| 2 | 日志命中（Upsert 覆盖） | doc:"updated", emb:[4,5,6] | true → "updated" | false → None | false → None | id:"b", doc:"updated", emb:None, meta:None |
| 4 | 日志命中（新增） | doc:"new", emb:[10,11,12] | true → "new" | false → None | false → None | id:"d", doc:"new", emb:None, meta:None |

注意 offset 2 的 embedding 虽然存在于段里、也被 hydrate 合并出来了，但因为请求没要 embedding，`.then_some` 直接变成 `None`。这就是「按字段投影」——读到了不等于返回。

再看一个字段缺失的例子：调用 `include=["document","embedding"]`，offset 4 在日志里只有 doc 没有 emb。hydrate 时 `merged_embeddings_ref()` 返回空切片，`self.embedding.then_some(empty_vec)` 会产出一个空 vector 而不是 `None`——严格说这里返回的是空 embedding 而非缺失。真正返回 `None` 的是未被请求的字段，以及日志命中分支里的空 metadata。这一点容易被误读：投影的「空」对三个字段的统一含义是「该字段不在结果里」，但对 embedding 可能是空 vector、对 metadata 是 `None`、对未请求字段一律 `None`。

换成轻量路径：`get(ids=[...], include=[])` 三个开关全 false，`needs_data = false`。上面的 offset 1/2/4 全部只返回 `ProjectionRecord { id, document: None, embedding: None, metadata: None }`——只拿用户 id，不做 hydrate、不读 document/embedding/metadata。这正是 delete-where 这类只需要 id 的场景走的路径。

再看「缺失字段」与「整条不存在」的分野。假设调用方请求三个字段，但段里的 offset 2 的 metadata 是空 map，日志里也没有覆盖它的 metadata：`hydrate` 合并后 `merged_metadata_ref()` 指向空 map，装配时 `.filter(|m| !m.is_empty())` 把它变成 `None`。调用方拿到的是一条完整的记录：id 与 document、embedding 都有值，只有 metadata 是空。反过来，如果请求里给了一个从未存在的 id（比如 offset 7），日志的 `offset_id_to_log_record` 里没有它，段 reader 的 `get_data_for_offset_id(7)` 也返回 `None`，这才触发 `RecordSegmentPhantomRecord` 错误——整条查询失败，而不是返回一条字段全空的记录。两种情况的区分对调用方解释查询结果很重要：前者是「这条记录的这个维度没有数据」，后者是「数据不一致，这条 id 不该出现在这里」。

最后看并发装配的顺序稳定性。`try_join_all(futures).await?` 并发执行所有 offset id 的装配，但返回的 `Vec<ProjectionRecord>` 顺序与输入的 `offset_ids` 严格一致——因为 futures 是按 `input.offset_ids.iter().map(...)` 的顺序收集的，`try_join_all` 按输入顺序返回结果。这意味着即使 offset 4 的日志 hydrate 比 offset 1 的段读取先完成，最终记录顺序仍是 `[1, 2, 4]`，与调用方传入的 id 顺序对齐。并发只加速了 I/O，没有打乱语义顺序。

## 关键取舍

**用两级预取把读延迟挪出关键路径。** `initial_tasks` 里的 `PrefetchSegmentOperator` 预热整个段的 blockfile，`Projection::run` 里的 `load_id_to_data`/`load_id_to_user_id` 按 offset id 再预热一次。代价是重复预热与更复杂的可观测性（预取 span 脱离主链路），收益是真正读字段时数据已在缓存。这与选题里「避免搜索中途等远程拉取」的诉求一致。

**全量路径并发、轻量路径顺序。** `needs_data` 为真时用 `try_join_all` 为每个 offset id 起 future，为假时顺序遍历。这不是随意选择：全量路径每条记录要 hydrate 或读段，是 I/O 密集；轻量路径的 blockfile 已预热，是内存命中，起 future 只是徒增调度。按数据访问形态选择并发策略，是这条链的核心优化。

**字段逐位装配而不是整条拷贝。** 三个布尔标志决定每个字段是否出现在结果里，未请求字段一律 `None`。代价是每个字段都要套一层 `.filter`/`.then_some`，逻辑分散；收益是网络与序列化成本按请求字段线性缩放，而不是按记录全量大小。

**缺失时不丢记录而是留空字段。** 日志命中走 hydrate、段命中走 `get_data_for_offset_id`，只有两者都查不到才报 `RecordSegmentPhantomRecord`。这样一条记录即使某些字段缺失，id 与已有字段仍照常返回——对调用方比「整条消失」友好得多。

**计费按拉取量而非返回量。** `pulled_log_bytes` 对所有拉回的日志求和，不区分是否最终被投影。这简化了计费口径，但意味着 limit 截断掉的、过滤掉的日志也计入字节数——调用方看到的是「这次查询实际从日志服务搬了多少数据」。

## 边界与常见误解

**误解一：以为一点查只读段、不读日志。** 恰恰相反，`initial_tasks` 必定派 `FetchLogOperator` 拉日志。刚写入未合拢的记录只在日志里，不拉日志就会漏掉最新数据。点查与 Search 一样依赖「日志补齐」来保证时效性。

**误解二：以为 `document=false` 时字段会被省掉不读。** 全量路径里只要 `needs_data` 为真（任一开关为 true），就会 `load_id_to_data` 把完整记录读进来，再在装配时用 `.filter(|_| self.document)` 把未请求字段变成 `None`。字段值读到了但没返回，不是没读。

**误解三：以为轻量路径是「更快的多字段投影」。** 轻量路径只在三个开关全 false 时走，只返回 id，三个内容字段一律 `None`。它不是全量路径的优化版，而是「只要 id」的专用路径。

**误解四：以为 `RecordSegmentPhantomRecord` 是「字段缺失」。** 它是「offset id 在日志和段里都查不到」的数据不一致错误，归 `Internal` 错误码。字段缺失是返回 `None`，两者完全不同。

**误解五：以为 `pulled_log_bytes` 统计的是返回记录的字节数。** 它统计的是 `fetched_logs` 里每条日志的 `size_bytes()` 之和——按拉取量计费，与投影返回了几条、多大无关。

**误解六：以为预取 span 的 `parent: None` 是 bug。** 这是刻意的：预取被当作脱离主查询的后台铺垫，用 `add_link` 关联而非父子关系，让主链路的耗时统计不被预热时间污染。

**误解七：以为 docstring 的流水线图就是完整链条。** 图里只画了 FetchLog → Filter → Limit → Projection 四个算子，漏了两个预取任务和 `FilterLogsForShardOperator`。图已过时，真实链条以 `initial_tasks` 与 handler 实现为准。

**误解八：以为 `fetched_logs` 在每个 handler 里重新拉。** 它只在 `FilterLogsForShard` handler 里被赋值一次，后续 Limit/Projection handler 通过 `expect` 复用缓存，不重复拉取。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/get.rs` | `GetOrchestrator` / `initial_tasks` | 十二字段编排器与三个并行起步任务 |
| `rust/worker/src/execution/orchestration/get.rs` | `fetched_logs` / `pulled_log_bytes` | 日志缓存的阶段不变量与按拉取量计费 |
| `rust/worker/src/execution/operators/projection.rs` | `ProjectionInput` / `needs_data` | 投影输入结构与全量/轻量路径的分水岭 |
| `rust/worker/src/execution/operators/projection.rs` | `ProjectionError` | 段未初始化、幽灵记录与日志物化错误 |
| `rust/types/src/execution/operator.rs` | `Projection` / `ProjectionRecord` / `GetResult` | 三布尔参数、四字段记录与结果计费结构 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentReaderShard` / `get_data_for_offset_id` | 段命中记录的读取与两级预取入口 |
| `rust/worker/src/execution/operators/prefetch_segment.rs` | `PrefetchSegmentOperator` / `PrefetchSegmentInput` | 起步阶段预热段 blockfile 的算子 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`get.rs` 与 `projection.rs` 是本页所有符号的出处，docstring 里保留了早期流水线图。
- [Chroma 官方文档：Get records](https://docs.trychroma.com/docs/collections/get)：用户侧 `get(ids, include)` 接口与字段投影语义。
- [Chroma 官方文档：Collections](https://docs.trychroma.com/docs/collections/overview)：集合、记录与 id 的基本概念。

## 与主核 / AI 的关系

主核的按主键点查走 B+ 树索引定位后整行读出，列投影是 SQL 层的事；Chroma 把点查做成一条算子编排链，投影与取数在 worker 侧一体完成，且要同时合并段与日志两处状态。两者都遵循「只返回请求列」的原则，但 Chroma 的字段装配分散在三个 `Option` 字段的 `.filter`/`.then_some` 里，而不是统一的列裁剪器。

对 agent 工程有三条启示。其一，**并行铺垫能显著压缩尾延迟**：两个段预热与日志拉取同时起步，真正读字段时数据已在缓存——agent 的检索链也可以把「预加载索引/模型」与「取用户请求」并行。其二，**字段级裁剪要下沉到装配处**：三个布尔标志在装配 `ProjectionRecord` 时逐字段生效，而不是读完整条再在出口裁剪，省掉了中间的序列化成本。其三，**缺失要显式表达而不是静默丢弃**：未请求或为空的字段以 `None` 出现在结果里，id 始终保留，调用方能区分「没这条记录」和「这条记录没这个字段」——这种显式性对 agent 解释自己的查询结果至关重要。
