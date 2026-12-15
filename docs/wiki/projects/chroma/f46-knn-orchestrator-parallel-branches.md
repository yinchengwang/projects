---
project: chroma
feature: knn-orchestrator-parallel-branches
title: KnnOrchestrator 多查询并行分支：一次 query 拆成 N 条独立搜索再汇合
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator, new, initial_tasks, try_start_knn_merge_operator, batch_distances, result_channel]
  - path: rust/worker/src/server.rs
    symbols: [knn_queries, knn_futures, buffered, try_collect, RankOrchestrator]
  - path: rust/worker/src/execution/orchestration/knn_filter.rs
    symbols: [KnnFilterOutput, KnnFilterOrchestrator, distance_function, hnsw_reader]
  - path: rust/worker/src/execution/operators/knn_merge.rs
    symbols: [KnnMergeInput, KnnMergeOutput, KnnMergeError]
  - path: rust/types/src/execution/operator.rs
    symbols: [Knn, KnnBatch, Merge, RecordMeasure]
---

# KnnOrchestrator 多查询并行分支：一次 query 拆成 N 条独立搜索再汇合

## 先讲个场景

用户在集合上发起一次带多个目标向量的查询：比如「给我这三张图片各自的近邻」。对服务端来说，`<collection>.query(...)` 天生是多条共享同一个过滤条件的搜索——where 条件只算一次，但每个目标向量都要各自跑一遍近邻搜索。如果串行处理，N 个向量就要等 N 倍延迟；用户体会到的就是「传的图片越多越慢」，而且慢得线性。

Chroma 的答复是把这件事拆成两段：先用一个 `KnnFilterOrchestrator` 把共同的过滤条件算完，得到一份《合格日志 + 合格段内偏移 + 距离函数 + HNSW reader》的结果；然后把这份结果 clone 成 N 份，给每个目标向量起一条独立的 `KnnOrchestrator`，让它们在同一个调度器上并行跑，最后汇合。关键点是：**并行不是发生在一条 orchestrator 内部，而是发生在「每个向量一条 orchestrator」这一层**——`knn.rs` 的文档注释直接写「One branch per embedding」。批量查询的总延迟因此接近单条查询，而不是单条乘以 N。

这一页沿 `knn.rs`、`server.rs` 的查询路径讲清楚四个问题：过滤结果怎么共享给各分支、每个分支内部的两路搜索与归并、N 条分支在哪里真正并行、以及结果如何汇合给 `RankOrchestrator` 做最终排序。

## 一句话职责

`KnnOrchestrator` 为单个目标向量跑一次近邻搜索：从 `KnnFilterOutput` 拿过滤后的日志与段 reader，并行起 `KnnLogOperator` 与可选的 `KnnHnswOperator`，两路结果进 `batch_distances`，凑齐两条后用 `Merge{k:fetch}` 归并成一条升序 `RecordMeasure` 列表，经结果通道交回调用方；多个目标向量则由 `server.rs` 各起一个 orchestrator、用 `buffered(32)` 并发执行。

## 机制是什么

### 为什么拆成 Filter 与 Knn 两段

一次 `<collection>.query(...)` 里所有目标向量共用同一个 where 条件与同一个 read level。若每个向量各自重算过滤，N 条分支就要重复读同一批 blockfile 元数据、重复应用同一个 mask。`KnnFilterOrchestrator` 把这段公共工作提到前面只做一次，产出 `KnnFilterOutput`；后面的每条 `KnnOrchestrator` 拿到的都是它的 clone。

这种拆分的收益随 N 增长：N=1 时多了一次编排开销，N 很大时过滤只算一次省下 N-1 次。这正是 Multi-KNN 场景的典型形态——过滤是共享前缀，搜索是独立后缀。源码注释把它写得很直白：「we first evaluate the filter criteria with FilterOrchestrator. Then we spawn a KnnOrchestrator for each of the embedding together with a copy of the result from FilterOrchestrator, run these orchestrators in parallel, and join them in the end」。

### KnnFilterOutput 装了什么

`KnnFilterOutput` 有五个字段：`logs: FetchLogOutput` 是过滤后仍可见的日志片段；`fetch_log_bytes: u64` 记录为取日志付出的字节数；`filter_output: FilterOutput` 藏着段内合格偏移 `compact_offset_ids` 与日志偏移 `log_offset_ids`；`dimension: usize` 是向量维度；`distance_function: DistanceFunction` 是从集合空间映射来的距离函数；`hnsw_reader: Option<Box<DistributedHNSWSegmentReader>>` 是可选的段 reader。

最后两个字段决定了分支形状：距离函数透传给每个算子和归并；`hnsw_reader` 是否为空决定分支要不要起段搜索——集合还没有成索引段时它为空，分支只有日志一路。这个 Option 是「索引滞后于日志」这一事实在类型层的显式建模。

### 单条分支的内部结构

`KnnOrchestrator` 持有 `context`、`blockfile_provider`、`queue`、`collection_and_segments`、`knn_filter_output`、`knn: Knn`、`batch_distances`、`merge: Merge`、`bloom_filter_manager`、`shard_index`、`result_channel`。其中 `knn.embedding` 是这条分支专属的目标向量，`fetch` 是取多少邻居；`merge.k = fetch`，保证归并后仍是 k 条。每条 orchestrator 只关心自己的 embedding，彼此不共享运行期状态——共享的是 clone 出来的 `knn_filter_output` 与各 provider 的句柄。

### 两路搜索：日志与段

`initial_tasks` 起两类任务。第一类永远是 `KnnLogOperator`：输入是过滤后的 `logs`、`log_offset_ids`、`distance_function`、record segment、bloom filter manager 与 shard index——对还没进索引的最新日志直接算距离。第二类仅在 `hnsw_reader` 存在时起 `KnnHnswOperator`：输入是段 reader、`compact_offset_ids` 与同一个距离函数——在已建好的 HNSW 图上搜。两条路覆盖数据的最新与历史两部分，缺一就会漏结果。

### 归并的触发条件

两个 handler 各收到结果后都把 `output.distances` push 进 `batch_distances`，然后调 `try_start_knn_merge_operator`。归并只在 `batch_distances.len() == 2` 时启动。为了让只有日志一路的分支也能满足这个条件，`new` 里做了手脚：`hnsw_reader` 为 None 时把 `batch_distances` 初始化成 `vec![Vec::new()]`（已有一条空结果），否则初始化成空 Vec。这样「日志 + 空段结果」也能凑成两条触发归并。

<figure class="wiki-viz" data-viz="chroma-knn-flow" data-kind="flow-chart" data-title="一次多向量 query 从过滤到 N 条 KnnOrchestrator 分支再到归并的分叉"></figure>

### 并行真正发生在哪里

文档注释说「run these orchestrators in parallel」，具体落点在 `server.rs`。`knn_queries = search_payload.rank.knn_queries()` 把 rank 里的多个 knn 查询拆出来，`for knn_query in knn_queries` 为每个 clone 一份 `knn_filter_output`、`collection_and_segments`、dispatcher、各 provider 与 bloom filter manager，构造一个 async 块并推进 `knn_futures`。最后 `stream::iter(knn_futures).buffered(32).try_collect()` 并发执行——`buffered(32)` 是并发上限，不是「一次最多 32 个向量」的硬限制；超过 32 个时前面的完成后面的才补位。

这是「总延迟接近单条」的真相：N 条分支不是在同一条 orchestrator 里排队，而是在外层以最多 32 路并发跑。每条分支内部还有自己的两路搜索并行，所以一条分支的耗时约等于「日志搜索与段搜索中较慢的那个 + 归并」，与向量数无关。

### 按段类型再分路

`server.rs` 的循环里，Dense 查询还要按 `vector_segment.type` 决定具体 orchestrator：`QuantizedSpann → QuantizedSpannKnnOrchestrator`、`Spann → SpannKnnOrchestrator`、其余落到默认 `KnnOrchestrator`（HNSW 路径）；Sparse 查询走 `SparseKnnOrchestrator`。所以「每个向量一条 KnnOrchestrator」严格说是「每个向量一条近邻编排分支」，HNSW 分支才是 `KnnOrchestrator` 本类；但所有分支共享同一套「过滤先行 + 结果汇合」骨架。这一页聚焦默认 HNSW 分支。

### 结果与最终排序

每条分支的 `KnnMergeOperator` 完成后，`terminate_with_result(Ok(output.measures), ctx)` 把结果送进该分支的 `result_channel`。外层 `try_collect` 收齐所有分支的 `Vec<RecordMeasure>`，交给 `RankOrchestrator`。Rank 阶段才做跨分支的最终排序、去重与截断——每条分支只给出自己的 top-k，全局 top-k 由 Rank 决定。这种分层让多向量查询的语义清晰：分支内部按距离归并，分支之间按 rank 规则合并。

<figure class="wiki-viz" data-viz="chroma-knn-seq" data-kind="sequence-diagram" data-title="KnnFilterOrchestrator 到 N 条 KnnOrchestrator 再到 RankOrchestrator 的往返时序"></figure>

## 数据结构长什么样

### Knn 与 KnnBatch

`Knn` 只有两个字段：`embedding: Vec<f32>` 与 `fetch: u32`。`KnnBatch` 则是 `embeddings: Vec<Vec<f32>>` 加一个共享 `fetch: u32`，`impl From<KnnBatch> for Vec<Knn>` 把 batch 摊成一堆独立 `Knn`——每个向量拿到自己的 embedding 与相同的 fetch。这个转换正是「一次 query 拆成 N 条分支」在数据层的形态：批量对象到单个对象的摊平。它是前端传给 worker 的批量算子，worker 侧再把它变成 N 条编排。

### RecordMeasure 的排序语义

`RecordMeasure` 有 `offset_id: u32` 与 `measure: f32`。它实现了 `Ord`：`measure.total_cmp(...)` 为主键、`offset_id.cmp(...)` 为次键。`PartialEq`/`Eq`/`Hash` 只看 `offset_id`——距离相同的两条记录按 offset_id 打破平局，去重也按 offset_id。这套实现让 `Merge` 能在归并时既按距离取最近、又对同一文档去重：堆比较用 Ord，seen 集合用 Hash。

### Merge 算子的归并

`Merge` 只持有 `k: u32`。`merge` 方法把每批向量变成迭代器，用 `BinaryHeap` 做 k 路归并，用 `HashSet` 去重，遇到重复 offset_id 就跳过。输入要求每批已按距离降序；`knn_merge.rs` 的 `Operator` 实现先把每批 `RecordMeasure` 包成 `Reverse(*m)`（因为距离是升序而 Merge 要降序），归并后再解包回升序输出。包一层 `Reverse` 就把「升序输入」适配成「降序归并」，不用改 Merge 本身。

### KnnOrchestrator 的 batch_distances 与 result_channel

`batch_distances: Vec<Vec<RecordMeasure>>` 是分支内的两路结果暂存区，长度达到 2 才触发归并。`result_channel: Option<Sender<Result<Vec<RecordMeasure>, KnnError>>>` 是 oneshot 通道，分支结束后把归并结果送回外层。`set_result_channel` / `take_result_channel` 管理它的所有权——take 之后分支就不再持有 sender。这个通道把「编排内部状态机」与「外层 future 的 await 结果」解耦：外层只需 await 通道，不必轮询 orchestrator 状态。

### 分支 clone 的代价

每个 future 里 clone 的都是句柄与轻量结构：`knn_filter_output` 含日志与位图，clone 有成本但不重算；`collection_and_segments` 是集合元数据；`blockfile_provider`、`spann_provider`、`bloom_filter_manager` 是共享后端的句柄 clone。真正的重活——日志解码与 HNSW 游走——发生在各分支的任务里，彼此独立。这就是为什么「clone 过滤结果」比「重算过滤」便宜得多。

### result_channel 的类型为什么是 Result

`result_channel: Option<Sender<Result<Vec<RecordMeasure>, KnnError>>>` 送出的不是裸列表，而是 `Result`。这是为了让错误能穿过 oneshot 通道：分支内 `ok_or_terminate` 遇到任务失败时，把 `Err(KnnError)` 直接送进通道，外层 await 后立即看到失败。若通道只传裸 `Vec<RecordMeasure>`，错误就得另开一路信号，外层还要处理「通道关闭但没结果」的歧义。把成功与失败折叠进同一个类型，是这里最省事的做法。

### 归并依赖的两个排序约定

`Merge::merge` 的契约是「每批已按降序排、同一记录只留一份」，而两路搜索给的是升序 `RecordMeasure`。`knn_merge.rs` 用 `Reverse` 包一层适配方向，用 `RecordMeasure` 的 Hash/Eq（只看 offset_id）去重。这两条约定缺一不可：若不反转，归并会取到最远的记录；若去重键换成 `(offset_id, measure)`，同一文档在不同距离下会被当成两条。数据结构层把「排序键」与「身份键」分开实现，正是为了同时满足这两件事。

### queue 字段与队列容量

`queue: usize` 在 `new` 里由 server.rs 传入固定值 1000，`queue_size()` 原样返回。它是 orchestrator 在 dispatcher 里的任务队列容量——决定这个状态机能同时挂多少在途任务，而不是查询向量的并发数（后者由 `buffered(32)` 控制）。源码里带 TODO 说要改成可配置，说明 1000 是当前硬编码的经验值。理解这两个「数字」的区别很重要：1000 是单分支内部容量，32 是跨分支并发上限，作用域完全不同。

<figure class="wiki-viz" data-viz="chroma-knn-curve" data-kind="curve-plot" data-title="查询向量数 N 与并发路数 32 对总延迟和归并开销的取舍"></figure>

## 怎么实现的

### new：为归并预置结果槽

`KnnOrchestrator::new` 先取 `fetch = knn.fetch`，再按 `knn_filter_output.hnsw_reader.is_none()` 决定 `batch_distances` 初值：为 None 时是 `vec![Vec::new()]`，否则是空 Vec。`merge` 固定构造成 `Merge { k: fetch }`，`result_channel` 置 None 等待外层注入。这个初值技巧很关键：它让「只有日志一路」的分支也有两条槽位，归并条件 `len() == 2` 在日志结果到达时就能满足，不需要为单路分支写另一套终止逻辑。

### initial_tasks：两路算子一起发

`initial_tasks` 构造 `KnnLogInput`，把 `logs.clone()`、`blockfile_provider.clone()`、`record_segment.clone()`、`log_offset_ids.clone()`、`distance_function.clone()`、`bloom_filter_manager.clone()` 与 `shard_index` 装进去，用 `wrap` 包成 `TaskMessage` 推入 tasks。若 `hnsw_reader` 存在，再构造 `KnnHnswInput`，装 `hnsw_reader`、`compact_offset_ids.clone()` 与同一份距离函数，同样 wrap 后推入。两路任务一次返回，交给 dispatcher 并发执行——这是分支内部的第一层并行。

### queue_size 与调度

`queue_size()` 返回构造时传入的 `queue`（server.rs 里硬编码 1000）。它是这个 orchestrator 在 dispatcher 里的任务队列容量，1000 意味着单个分支可以排队很多任务而不会被背压卡住。注释里写着 TODO 要做成可配置——当前是硬编码值，改动需要回到 server.rs。

### Handler：日志结果到达

`impl Handler<TaskResult<KnnOutput, KnnLogError>>` 的 `handle` 先用 `ok_or_terminate(message.into_inner(), ctx)` 处理错误：若任务失败，orchestrator 直接终止并把错误送出，不再等另一路。成功则把 `output.distances` push 进 `batch_distances`，再调 `try_start_knn_merge_operator`。`RecordMeasure` 列表在这里还是升序——`KnnLogOperator` 自己保证有序。

### Handler：段结果到达

`impl Handler<TaskResult<KnnOutput, KnnHnswError>>` 与日志 handler 几乎逐字相同，只是错误类型换成 `KnnHnswError`。两路 handler 都做同一件事：push 结果、尝试归并。这种对称性是 `len() == 2` 条件成立的关键——不管哪一路先返回，第二次 push 都会触发归并，与到达顺序无关。

### try_start_knn_merge_operator：第二次 push 触发

`try_start_knn_merge_operator` 检查 `self.batch_distances.len() == 2`，成立时用 `std::mem::take(&mut self.batch_distances)` 把两批结果所有权搬出来，构造成 `KnnMergeInput { batch_measures }`，和 `self.merge.clone()` 一起 wrap 成任务发出。`mem::take` 把原 Vec 换成空 Vec，避免重复归并——即使 handler 之后再被调用一次，len 也不会再是 2。任务携带 `ctx.receiver()` 与 `task_cancellation_token.clone()`，与两路搜索任务走同一个取消令牌。

### KnnMergeOperator：Reverse 适配与去重

`Merge::run` 把每批 `Vec<RecordMeasure>` 映射成 `Vec<Reverse<RecordMeasure>>`，再调 `self.merge(reversed_distances)`。`Merge::merge` 内部用 `BinaryHeap` 取各批当前最大的 `Reverse`（对应原始最小的距离），用 `HashSet<RecordMeasure>` 按 offset_id 去重，凑够 k 条就停。输出再 map 回 `RecordMeasure`，得到按距离升序的 top-k。这一层不读向量、不算距离，只做有序归并——距离早已在两路搜索里算完。

### Handler：归并结果交回

`impl Handler<TaskResult<KnnMergeOutput, KnnMergeError>>` 收到归并结果后调 `terminate_with_result(Ok(output.measures), ctx)`，把 `Vec<RecordMeasure>` 通过 result_channel 送回外层 future，同时终止 orchestrator。从外层看，await 这个 future 得到的就是这条分支的 top-k 列表。若任何一步出错，`ok_or_terminate` 会把 Err 提前送出——外层 `try_collect` 遇到任一 Err 就整体失败，不会返回半结果。

### server.rs：分支的创建与并发

`search` 路径里先跑 `KnnFilterOrchestrator::run(system.clone()).await`，拿 `knn_filter_output`。然后 `knn_queries = search_payload.rank.knn_queries()` 拆出所有 knn 查询，`Vec::with_capacity(knn_queries.len())` 预留 future 空间。循环里每次 clone 一份过滤结果与各 provider，构造 async 块：Dense 查询按段类型分派到三种近邻 orchestrator，Sparse 查询走 SparseKnnOrchestrator，每个都 `.run(system_clone).await` 并把错误映射成 gRPC `Status`。所有 future 推进 `knn_futures`。

### buffered(32) 的并发语义

`stream::iter(knn_futures).buffered(32).try_collect::<Vec<_>>().await?` 是关键一行。`buffered(32)` 保持最多 32 个 future 同时 in-flight：第 1–32 个一起跑，某个完成后第 33 个才补位。因此 N ≤ 32 时所有分支真正同时启动，总耗时约等于最慢的一条；N > 32 时分批，总耗时约等于 `ceil(N/32)` 批乘以单条耗时。这个上限防止一次恶意的千向量查询把 dispatcher 打满——它是系统保护阀，不是功能限制。

### 共享过滤结果与只读 clone

每个 future 里 `knn_filter_output_clone = knn_filter_output.clone()` 拿到的是不可变快照：过滤出的日志和偏移在这时已经固定，后续各分支不会互相污染。这也是为什么过滤必须在分叉前完成——一旦某分支开始改 `batch_distances` 或 `result_channel`，共享同一个 `KnnFilterOutput` 的可变引用就不安全。clone 出 N 份只读视图，是 Rust 所有权模型下并行的最自然写法。

### 从分支结果到 RankOrchestrator

`try_collect` 得到 `Vec<Vec<RecordMeasure>>`——每条分支一组 top-k。它们与原始 `knn_filter_output`、`search_payload.rank`、`group_by`、`limit`、`select` 一起喂给 `RankOrchestrator::new`。Rank 阶段才处理「多向量结果如何合成一个答案」：按 rank 配置融合、去重、截断。这意味着分支层只负责「每个向量各自的近邻」，不负责「哪个近邻最终胜出」——职责切得非常干净。

### 失败路径的终止语义

分支内任一任务失败，`ok_or_terminate` 立即 `terminate_with_result(Err(...))`，不等另一路。外层 `try_collect` 遇到第一个 Err 就返回，其余分支可能被取消（共享的 `task_cancellation_token` 会被触发）。这保证失败低延迟暴露，而不是等最慢的一路超时。代价是已投入的部分计算被浪费——在查询场景下这是可接受的，因为失败请求本就不该返回部分结果。

### 与其他近邻编排的分工

`KnnOrchestrator` 只覆盖默认（HNSW）分支。集合若是 QuantizedSpann 或 Spann，`server.rs` 会改用 `QuantizedSpannKnnOrchestrator` 或 `SpannKnnOrchestrator`；稀疏查询用 `SparseKnnOrchestrator`。它们各有自己的两路搜索与归并节奏，但共享同一个 `KnnFilterOutput` 与同一个 result_channel 约定。理解这一点很重要：不要以为所有近邻搜索都走 `knn.rs` 的归并逻辑——它只是分支家族里的一员。

## 一次操作里数据怎么变

设一次 query 带 2 个目标向量 `q1`、`q2`，k=3，集合已有 HNSW 段且有未合入日志。

1. `KnnFilterOrchestrator` 产出 `KnnFilterOutput`：`logs` 含日志片段 L，`filter_output.compact_offset_ids`={10,11,12,20,21}，`log_offset_ids`={30,31}，`distance_function`=Cosine，`hnsw_reader`=Some。
2. `knn_queries` 拆出两个查询，`knn1.fetch=3`、`knn2.fetch=3`。循环构造两个 future，各 clone 一份过滤结果、各建一个 dispatcher 句柄与 provider  clone。
3. `buffered(32)` 同时启动两条分支（N=2 ≤ 32）。分支 1 的 `KnnOrchestrator::new` 见 `hnsw_reader` 非空，`batch_distances=[]`、`merge=Merge{k:3}`。分支 2 同样。
4. 分支 1 的 `initial_tasks` 发出 KnnLog 与 KnnHnsw 两个任务。KnnLog 在日志 {30,31} 上算 Cosine，得升序 [(0.1@30),(0.2@31)]；KnnHnsw 在段内 {10,11,12,20,21} 上游走，得 [(0.05@10),(0.15@11),(0.3@20)]。
5. 假设段任务先回：`batch_distances=[[(0.05@10),(0.15@11),(0.3@20)]]`，len=1，不归并。日志任务后回：push 后 len=2，触发 `try_start_knn_merge_operator`，`mem::take` 搬出两批。
6. `Merge::run` 把两批包成 Reverse、k 路归并去重：取 0.05@10、0.1@30、0.15@11 三条（0.2@31 与 0.3@20 被 k=3 截断）。经 `terminate_with_result` 送回通道，分支 1 结束。
7. 分支 2 并行走同样流程，得自己的三条 top-k，比如 [(0.08@12),(0.12@21),(0.25@30)]。
8. `try_collect` 收齐两组的 `Vec<Vec<RecordMeasure>>` 交给 `RankOrchestrator`，由它按 rank 配置融合成一个最终列表、去重、按 limit 截断。分支层到此结束。

三个不变式：**每条分支只处理自己的 embedding**；**归并只在 `batch_distances.len()==2` 时触发一次**（`mem::take` 保证不重复）；**跨分支的最终排序属于 Rank，不属于 KnnOrchestrator**。

再看失败与缺段两种边界。若集合还没有 HNSW 段，`hnsw_reader=None`，`new` 把 `batch_distances` 预置成 `[[]]`；`initial_tasks` 只发 KnnLog 一路；日志结果 push 后 len=2 触发归并，`Merge` 对「一批真实 + 一批空」照常归并，结果与单路搜索一致——不需要为无段分支写特例。若 KnnHnsw 任务失败，`ok_or_terminate` 立即把 Err 送进 result_channel 并终止，外层 `try_collect` 收到第一个 Err 就整体失败，分支 2 的结果即使算完也不会返回。

最后看并发上限的实际影响。N=64 个目标向量时，前 32 条同时启动，第 33 条要等前 32 条中某条完成才补位。若单条分支耗时 20ms，理想并行下 64 条约 40ms（两批），而串行需要 1280ms。这就是「总延迟接近单条」在 N ≤ 32 时成立、N > 32 时按批线性增长的含义。归并开销本身与向量数无关，只与每分支的两路结果长度有关。

把这条时间线反过来看，还能读出「为什么过滤必须只做一次」。假设 N=32 个向量各算一遍 where 条件，就得重复读 32 次相同的 blockfile 元数据、重复构造 32 份 mask；而共享过滤只算一次，clone 32 份只读视图的成本远低于 32 次 IO。这个差距随 N 线性放大——这正是 `<collection>.query(...)` 拆成 Filter 与 Knn 两段的收益来源。反过来说，若 N=1 的查询也必须走两段编排，就多付了一次编排往返，这是批量设计的固定成本。

还要提醒一个顺序陷阱：buffered(32) 的「并发」不等于「结果按输入顺序返回」快。try_collect 保持输入顺序收集结果——第 33 个 future 即使先完成，也要排在前面 32 个之后被 collect。各分支独立跑，但结果顺序由 future 列表顺序决定，与完成先后无关。对最终 Rank 来说这没问题（Rank 自己按距离重排），但调试延迟时不要因为「某个慢分支排在前面」就误以为整个 collect 被它拖住——真正的关键路径是最慢的那一批，而不是最慢的单条。

## 关键取舍

**过滤先行换重复计算。** Filter 段只跑一次，N 条分支共享 clone 出来的只读结果。N=1 时多一次编排开销，N 大时收益明显；代价是过滤结果必须一次性算全，不能按分支需要懒加载。

**每个向量一条 orchestrator 换并行。** 分支之间无共享可变状态，天然可并发；代价是 N 份 provider 句柄 clone 与 N 个 orchestrator 状态机。实测收益远大于成本，因为重活（日志解码、图游走）本来就得做 N 次。

**buffered(32) 换系统保护。** 并发上限防止恶意多向量请求打满 dispatcher，代价是 N>32 时延迟按批增长。上限 32 是当前常量，没有暴露为配置。

**归并交给独立算子换职责清晰。** `KnnOrchestrator` 只做「凑齐两路 → 发出归并任务 → 送结果」，不自己写排序循环；`Merge` 算子可复用于其他需要 k 路归并的场景。代价是一次额外的任务调度往返。

**跨分支排序留给 Rank。** 分支只给自己的 top-k，全局融合由 Rank 决定。这让多向量查询的语义能随 rank 配置变化，而不必改近邻编排；代价是结果要多走一段编排。

## 边界与常见误解

**误解一：以为并行发生在一条 KnnOrchestrator 内部。** 不是。单条分支内部的两路搜索确实并行，但「批量总延迟接近单条」来自 `server.rs` 的 `buffered(32)` 让 N 条 orchestrator 并发。`knn.rs` 注释里的「one branch per embedding」说的正是这种外层分叉。

**误解二：以为所有近邻查询都走 KnnOrchestrator。** 不是。它只覆盖默认 HNSW 分支；QuantizedSpann、Spann、Sparse 各有自己的 orchestrator。它们共享过滤结果与汇合方式，但内部搜索与归并不同。

**误解三：以为 `batch_distances.len() == 2` 意味着一定有段搜索结果。** 不是。无 HNSW 段时 `new` 预置一条空结果，凑成两条触发归并。这个技巧让单路分支复用同一套归并逻辑，别把空槽误读成「段搜索返回了空列表」。

**误解四：以为 buffered(32) 是把向量维度截断到 32。** 不是。它是 stream 的并发上限，与向量长度、k 值都无关；超过 32 个 future 时会等前面的完成再补位。向量维度来自 `KnnFilterOutput.dimension`，k 来自 `knn.fetch`。

**误解五：以为分支层决定最终全局 top-k。** 不是。每条分支只给出自己的 top-k，`RankOrchestrator` 才做跨分支融合、去重与截断。把 rank 逻辑放进分支会导致多向量结果无法统一排序。

**误解六：以为 `Merge` 直接接受升序的 RecordMeasure。** 不是。`knn_merge.rs` 先把每批包成 `Reverse(*m)` 再调 `Merge::merge`（它要求降序输入），输出再解包回升序。少这层适配，归并顺序就反了。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/knn.rs` | `KnnOrchestrator::new` / `initial_tasks` | 分支构造、预置结果与两路任务发出 |
| `rust/worker/src/execution/orchestration/knn.rs` | `try_start_knn_merge_operator` / Handler 实现 | 第二次 push 触发归并、结果交回 |
| `rust/worker/src/server.rs` | `knn_queries` / `buffered(32)` / `RankOrchestrator` | 分支创建、并发上限与最终汇合 |
| `rust/worker/src/execution/orchestration/knn_filter.rs` | `KnnFilterOutput` | 共享的过滤结果结构与段 reader |
| `rust/worker/src/execution/operators/knn_merge.rs` | `KnnMergeInput` / `Merge::run` | Reverse 适配与 k 路去重归并 |
| `rust/types/src/execution/operator.rs` | `Knn` / `KnnBatch` / `Merge` / `RecordMeasure` | 单向量与批量算子的摊平及排序语义 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/worker/src/execution/orchestration/knn.rs` 的文档注释与 `server.rs` 的 search 路径是本页分叉与汇合的出处。
- [Tokio Stream buffered 文档](https://docs.rs/tokio-stream/latest/tokio_stream/struct.StreamExt.html#method.buffered)：`buffered(32)` 的并发上限语义说明。
- [Chroma 查询 API 文档](https://docs.trychroma.com/docs/query/query)：一次 query 传多目标向量的用户侧语义。

## 与主核 / AI 的关系

主核若要支持批量近邻查询，这一页最值得借鉴的是**「共享前缀算一次、独立后缀并发跑」的编排范式**：过滤是共享前缀，近邻搜索是独立后缀，clone 只读结果给各分支，避免重复 IO。其次是**用 oneshot 通道把状态机与 future 解耦**：调用方只 await 通道，不必理解 orchestrator 内部有几路任务。`buffered(32)` 这类并发上限也值得照搬——它把「用户能传多少向量」与「系统能承受多少并发」分开，前者可以很大，后者由服务端常量控制。

对 AI 应用而言，多向量查询常见于批量检索、多样性召回与重排序前取候选。要点有三：一是并发上限 32 意味着超过 32 个目标向量时延会按批增长，调 batch size 时要考虑这个拐点；二是每条分支给的是自己的 top-k，最终顺序由 rank 配置决定，别假设「第一个向量的结果优先」；三是失败是整体失败——任一分支出错 `try_collect` 就返回 Err，不会返回部分结果，agent 侧要做重试而不是解析半结果。最后，`hnsw_reader` 为空时分支退化成单路日志搜索，结果仍正确但延迟特性不同——刚写入还没合拢的集合上，批量查询的表现会和已成索引的集合不一样。
