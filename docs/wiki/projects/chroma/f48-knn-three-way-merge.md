---
project: chroma
feature: knn-three-way-merge
title: KnnHnsw、KnnLog、KnnMerge 三路合并：段内与未合拢日志各搜一路，按距离归并截断
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator, initial_tasks, batch_distances, try_start_knn_merge_operator]
  - path: rust/worker/src/execution/operators/knn_log.rs
    symbols: [KnnLogInput, KnnOutput, max_heap, into_sorted_vec]
  - path: rust/worker/src/execution/operators/knn_hnsw.rs
    symbols: [KnnHnswInput, KnnOutput, allowed, disallowed, hnsw_reader]
  - path: rust/worker/src/execution/operators/knn_merge.rs
    symbols: [KnnMergeInput, KnnMergeOutput, KnnMergeError, Reverse]
  - path: rust/types/src/execution/operator.rs
    symbols: [Merge, RecordMeasure, BinaryHeap, HashSet]
---

# KnnHnsw、KnnLog、KnnMerge 三路合并：段内与未合拢日志各搜一路，按距离归并截断

## 先讲个场景

一批向量刚写进集合，compactor 还没来得及把它们合拢成 HNSW 索引段。这时用户发起查询：如果只搜已成索引的段，最新写入的那批向量根本不在图上，结果会「缺一块」；如果只搜日志，历史的大批稳定数据又不在日志里，结果会严重不完整。

Chroma 的答案是两路都搜、再合并：`KnnLogOperator` 在未合拢的日志上直接算距离，`KnnHnswOperator` 在已成索引的段图上近邻游走，两路各给出自己的 top-k，然后 `KnnMerge`（底层是 `Merge` 算子）按距离把两批候选归并、去重、截断到 k。三路的名字容易让人以为是三个并列搜索，其实准确说法是「两路搜索 + 一路归并」——这一页沿 `knn.rs`、`knn_log.rs`、`knn_hnsw.rs`、`knn_merge.rs` 与类型层的 `Merge::merge` 把这个闭环讲清楚，重点回答：刚写入未合拢的数据为什么能立刻被查到。

换个角度想，这是一道「数据在哪就在哪搜」的题：向量同时存在于两个物理位置，查询就无法只靠一个索引。日志路负责新鲜度，段路负责规模与速度，归并负责把两者的答案合成一个排序列表。三者缺一——少日志路丢新写入，少段路丢历史数据，少归并则结果分成两截无法交给上层排序。

## 一句话职责

`KnnOrchestrator` 为单条目标向量同时发出日志与 HNSW 两路近邻任务，两个 handler 各把升序 `distances` push 进 `batch_distances`，长度到 2 时由 `try_start_knn_merge_operator` 发出归并任务；`knn_merge.rs` 把两批 `RecordMeasure` 用 `Reverse` 包成降序交给 `Merge::merge`，按 k 截断并按 offset_id 去重，输出升序结果经 result_channel 回到外层。

## 机制是什么

### 为什么必须分两路

Chroma 的数据处于两种驻留状态：已合拢进 HNSW 段的稳定向量，以及还在 WAL/日志里、尚未应用到段的最新向量。这两部分互不包含——日志里的新记录不在图上，段里的老记录不在日志流里。只搜一路必然漏结果，所以 `initial_tasks` 把两条路一起发出，让它们并行工作，最后统一归并。这正是「索引滞后于日志」这一事实在查询侧的镜像：写入路径上日志先行、索引滞后，查询路径上就必须两路都覆盖。

### 两路的输入完全不同

`KnnLogInput` 带 `logs: FetchLogOutput`、`blockfile_provider`、`record_segment`、`log_offset_ids`、`distance_function`、`bloom_filter_manager`、`shard_index`——它要物化日志、可能回填 record segment 的字段，所以对 provider 和 shard 有依赖。`KnnHnswInput` 只带 `hnsw_reader`、`compact_offset_ids`、`distance_function` 三个字段——段图已经把向量和 offset 都存在索引里，不需要再碰 blockfile。输入结构的差异直接反映两路的成本模型：日志路是「读日志 + 逐条算距离」，段路是「图上游走 + 少量距离计算」。

### 归并触发的精确条件

两个 handler 在收到各自 `KnnOutput` 后都做同一件事：`self.batch_distances.push(output.distances)`，然后调 `try_start_knn_merge_operator`。后者只在 `batch_distances.len() == 2` 时才 `std::mem::take` 出两批结果、构造 `KnnMergeInput { batch_measures }` 发出归并任务。这个「第二次 push 才归并」的设计，让两条路谁先返回都无所谓——慢的那一路决定何时开始归并，快的那一路结果先暂存着。

### 单路分支的空槽技巧

没有 HNSW 段（reader 为 None）时，初始任务里只有日志一路，永远不会第二次 push。`KnnOrchestrator::new` 用一个小技巧解决：`hnsw_reader.is_none()` 时把 `batch_distances` 初始化为 `vec![Vec::new()]`，否则初始化为空 Vec。于是单路分支的日志结果 push 后长度正好是 2，归并照常触发——只不过第二批是空列表。这个设计避免了为单路分支写另一套终止逻辑，也意味着 `len()==2` 不能读作「两路都返回了非空结果」。

### 方向反转与去重键

`knn_merge.rs` 的 `run` 先把每批 `RecordMeasure` 包成 `Reverse(*m)`，再调 `Merge::merge`，输出再解包回升序。原因有两层：一是两路给的都是升序距离，而 `Merge::merge` 契约要求输入降序（内部用 `BinaryHeap` 当最大堆，弹的是「最大」元素，包 Reverse 后最大堆就变成最小堆，弹最近记录）；二是 `RecordMeasure` 的 `Ord` 以 `measure.total_cmp` 为主键、`offset_id` 为次键，而 `Hash`/`Eq` 只看 offset_id——归并堆用距离比较，`seen` 集合用 offset_id 去重。排序键与身份键分开实现，才能让「同一文档只留最近的一条」。

<figure class="wiki-viz" data-viz="chroma-km-sequence" data-kind="sequence-diagram" data-title="从 server 发起两路搜索到 KnnMerge 归并再到结果回传的跨组件时序"></figure>

## 数据结构长什么样

### KnnMergeInput 与 KnnMergeOutput

`KnnMergeInput` 只有一个字段 `batch_measures: Vec<Vec<RecordMeasure>>`——一组批，每批内部已按距离升序。`KnnMergeOutput` 只有一个 `measures: Vec<RecordMeasure>`，升序。`KnnMergeError` 是一个永不该触发的 unreachable 错误（归并算子本身不失败），映射为 `ErrorCodes::Internal`。输入输出的极简形态说明这一层只做「合并与截断」，不含任何 IO 或配置。

### RecordMeasure 的双键实现

`RecordMeasure { offset_id: u32, measure: f32 }` 的 `Ord` 用 `measure.total_cmp` 打主序、`offset_id.cmp` 打破平局；`PartialEq`/`Eq`/`Hash` 只看 offset_id。这个组合很讲究：归并时按距离决定谁更近（Ord），去重时按文档 id 判断是不是同一条（Eq/Hash）。若去重键带上 measure，同一文档在不同距离下会被当成两条；若排序键不带距离，归并就退化成按 id 排序。

### Merge 算子的 k 路归并

`Merge { k: u32 }` 的 `merge` 用 `BinaryHeap` 存 `(元素, 批次下标)`，初始把每批的第一个元素推入堆；每次弹出堆顶（距离最近的），从该元素所属批次补入下一个，检查 `seen` 去重后放进结果；结果长度到 k 就 break。这是典型的 k 路归并：复杂度 O(总候选数 × log 批数)，空间 O(批数 + k)。批数在这里是 2，所以堆操作接近 O(1)。

### KnnLogOutput 的最大堆

日志路内部用 `BinaryHeap::with_capacity(fetch)` 维护 top-k：遍历 materialized logs，对每条非 DeleteExisting 且 `log_offset_ids.contains` 为真的记录算距离；堆未满就 push，满了且新距离比堆顶更近就 pop 再 push。最后 `into_sorted_vec()` 把堆转成升序 `KnnOutput`。注意 `RecordMeasure` 的 Ord 让这个最大堆的堆顶是「当前最远的候选」，替换堆顶就是丢弃最远的——这正是 top-k 维护的标准手法。

### KnnHnswInput 的掩码拆分

段路在 `run` 开头把 `compact_offset_ids` 拆成 `allowed: Vec<usize>` 与 `disallowed: Vec<usize>`：Include 变体的位图内容进 allowed，Exclude 变体的进 disallowed；Include 且为空时直接返回默认空 `KnnOutput`，连图都不游走。Cosine 距离时目标向量先 `normalize`，再调 `hnsw_reader.query(embedding, fetch, &allowed, &disallowed)`，返回的 `(offset_ids, distances)` 被 zip 成 `RecordMeasure` 列表。

### KnnOrchestrator 的状态容器

`batch_distances: Vec<Vec<RecordMeasure>>`、`merge: Merge`、`result_channel: Option<Sender<Result<Vec<RecordMeasure>, KnnError>>>` 是归并相关的三个字段。前者暂存两路结果，中者持有 k 值，后者把归并结果送回外层。`result_channel` 传的是 `Result` 而非裸列表——任一路失败时 `ok_or_terminate` 把 `Err(KnnError)` 直接送进通道，外层 await 立刻看到失败，不会把它误读成空结果。

### 两路输出的同构性

日志路与段路虽然算法完全不同，但输出类型都是 `KnnOutput { distances: Vec<RecordMeasure> }`。这个同构是归并能统一处理的前提：归并层不需要知道一批结果来自日志还是图，只看 `RecordMeasure` 的升序列表。类型层把两路的差异收敛在一个共同输出上，是「两路搜索 + 一路归并」能成立的关键抽象——若两路各返回自己的结果类型，归并就得写两套分支。

### 批次数的语义

`KnnMergeInput.batch_measures` 是 `Vec<Vec<RecordMeasure>>`，不限制批数。`knn.rs` 实际只发两批，但 `knn_merge.rs` 的单测故意喂了三批（offset%3==1、%5==2、%7==3 三组序列），验证 `Merge::merge` 的 k 路归并不假设批数为 2。这种「实现支持通用批数、调用方只用两批」的设计，让算子可以服务未来更多分路（比如混合多种索引）而无需改写。

### 归并结果的规模边界

`Merge { k }` 在结果长度达到 k 时就 break，不会继续归并剩余候选。这意味着 `Merge::merge` 的输出最多 k 条，且已经是全局（这两批内）最近的 k 条。结合 `RecordMeasure` 的 Hash/Eq 只看 offset_id，同一文档在两路都命中时只保留距离更近的那条——去重发生在归并循环内，不占结果额度。

<figure class="wiki-viz" data-viz="chroma-km-segments" data-kind="array-segments" data-title="两路候选数组的分段布局与归并时的偏移关系"></figure>

## 怎么实现的

### initial_tasks：两路一起发

`KnnOrchestrator::initial_tasks` 先构造日志任务：`wrap(Box::new(self.knn.clone()), KnnLogInput{...}, ctx.receiver(), token)`，其中 `logs`、`record_segment`、`log_offset_ids`、`distance_function` 都来自 `knn_filter_output` 的 clone。然后若 `hnsw_reader` 为 Some，再构造段任务：`KnnHnswInput { hnsw_reader, compact_offset_ids, distance_function }`。两个任务在同一个 `Vec<(TaskMessage, Option<Span>)>` 里返回，由 dispatcher 并发执行——谁先完成由调度器决定，orchestrator 不假设顺序。

### 日志路：物化 + 最大堆

`KnnLogOperator::run` 先用 `SegmentShard::try_from` 定位分片，`RecordSegmentReaderShard::from_segment` 建 reader（Uninitialized 变 None 是允许的）。`RecordSegmentReaderOptions.use_bloom_filter` 按日志条数与 bloom manager 阈值决定是否开启。接着 `materialize_logs` 把日志与 record 字段合并成可查询的记录。遍历时逐条 `hydrate` 拿 embedding，Cosine 距离先归一化，算出 `RecordMeasure` 后按上文的最大堆规则取舍，最后 `into_sorted_vec()` 输出。

### 段路：约束游走

`KnnHnswOperator::run`（`impl Operator<KnnHnswInput, KnnOutput> for Knn`）不做物化——HNSW 索引里已经存了向量与 offset。它只做三件事：拆掩码成 allowed/disallowed、按距离函数归一化目标向量、调 `hnsw_reader.query`。`DistributedHNSWSegmentReader::query` 持有 index 的读锁，把参数透传给底层 `HnswIndex::query`，后者 `validate_vector` 后交给 hnswlib 内核。段路的成本主要在游走，掩码把游走限制在合格 offset 子集里。

### 归并任务：Reverse 适配

`try_start_knn_merge_operator` 在 `len()==2` 时发出 `KnnMergeInput`，交给 `impl Operator<KnnMergeInput, KnnMergeOutput> for Merge`。`run` 里 `input.batch_measures.iter().map(|batch| batch.iter().map(|m| Reverse(*m)).collect())` 把每批升序列表转成降序视角（Reverse 反转 Ord），`self.merge(reversed)` 执行 k 路归并，再把结果里的 Reverse 解包。整段代码只有十几行——方向适配与去重的最小实现，没有多余状态。

### 结果的最终去向

归并 handler 收到 `KnnMergeOutput` 后调 `terminate_with_result(Ok(output.measures), ctx)`，把升序结果送进 result_channel。外层 `server.rs` 用 `try_collect` 收齐 N 条分支的 `Vec<RecordMeasure>`，交给 `RankOrchestrator` 做跨分支融合、去重与最终截断。分支层只保证「这一路两路合并后的 top-k」，全局顺序由 rank 配置决定——这与多向量查询的分层语义一致。

### 为什么刚写入能立刻查到

关键在于日志路不依赖合拢：`KnnLogInput.logs` 来自 `KnnFilterOutput`，是 `FetchLogOperator` 按 ReadLevel 拉到的未合拢日志（默认 IndexAndWal 拉全量）。一条向量刚 append 进 WAL、还没进 compactor 的 segment，它在日志里、不在图上；日志路用最大堆算它的距离，段路搜已有图，归并把两者合在一起。于是「写入即可查」不需要等索引更新——这是三路合并最重要的用户可见价值。

### 空段时的退化路径

集合刚创建、HNSW 段未初始化时，`KnnFilterOrchestrator` 把 reader 置为 None；`KnnOrchestrator::new` 预置一条空结果；`initial_tasks` 只发日志路；日志结果 push 后 `len()==2` 触发归并，第二批为空列表，`Merge::merge` 处理含空批的输入完全正常。结果等价于「只搜日志」，但代码路径与有两路时一致——退化被吸收进同一个状态机，不需要分支特判。

<figure class="wiki-viz" data-viz="chroma-km-layers" data-kind="arch-layers" data-title="三路合并在 server、编排、算子、类型与工具五层的分层位置"></figure>

## 一次操作里数据怎么变

以「段里有 100 万条稳定向量、日志里有 5000 条新写入、fetch=k=10」为例：

先看两条路各自面对的规模差异。段路面对 100 万条向量，但 HNSW 图把搜索限制在少数跳数内，只算几十到几百次距离；日志路面对 5000 条未合拢记录，需要逐条物化与算距离，成本与日志长度线性相关。两路并行时，总耗时由较慢的日志路主导——这解释了为什么刚写入后马上查询会比查纯稳定数据略慢：多出来的成本全在日志路的线性扫描上，而不是在索引图上。

1. `KnnFilterOrchestrator` 算出两张掩码与距离函数，`KnnOrchestrator` 拿到 clone 结果后 `initial_tasks` 同时发出日志与段两路任务。
2. 日志路物化 5000 条日志，对每条通过掩码的记录算距离，用容量 10 的最大堆保留最近的 10 条，`into_sorted_vec()` 得到升序 `[r1..r10]`。
3. 段路把 compact 掩码拆成 allowed/disallowed，在 HNSW 图上搜出 10 条升序结果 `[s1..s10]`。
4. 两个 handler 先后把这两批 push 进 `batch_distances`。第二批到达时 `len()==2`，`try_start_knn_merge_operator` take 出两批发归并任务。
5. `Merge::run` 把两批包成 Reverse，用 `BinaryHeap` 做 2 路归并：每次弹最近的一条、从该批补下一条，按 offset_id 去重，取满 10 条停。结果解包回升序。
6. `terminate_with_result` 把 10 条送进 result_channel，外层收齐所有目标向量的结果交 Rank 融合。那 5000 条新写入里最近的部分如果进入 top-10，就出现在最终结果里——无需等待 compactor。

整个过程的数据形态是：两批各自升序的 `Vec<RecordMeasure>` → Reverse 包成两批降序视角 → `BinaryHeap` 统一弹最近 → 解包回升序的一批 k 条。归并前后记录的身份不变（还是 offset_id 与 measure），变的只是顺序与数量：从两批共 20 条候选变成一批 10 条全局最近。这也是为什么上层 Rank 能直接消费分支结果——它拿到的是干净的、已去重的升序 top-k，不必知道底下走过几条路。

还有一个容易忽略的点：`fetch` 既是每路各自取多少候选，也是归并后保留多少条（`Merge { k: fetch }` 把两者绑成同一个值）。把 fetch 调大，两路的 top-k 都变宽、归并的候选池也变大，召回更高但成本上升；调小则相反。由于两路各取 fetch，归并前的候选总数是 2×fetch，去重与截断就在这个池子里完成——理解这个数量关系，才能在召回率与延迟之间做出有依据的取舍。

## 关键取舍

**两路并行 vs 串行。** 两路同时发，总延迟约等于较慢的一路加归并；代价是两个任务同时在飞，峰值内存与 CPU 更高。对「写入即可查」的语义而言这个代价无法避免。

**先暂存再归并 vs 边收边并。** 两路结果先 push 进 `batch_distances`，第二批到达才归并，逻辑简单且对到达顺序不敏感；代价是第一批结果要等第二批，不能提前开始归并。由于只有两路，这个等待对总延迟影响很小。

**Reverse 适配 vs 改 Merge。** 归并算子契约是降序输入，两路给的是升序。用 `Reverse` 包一层就适配了，不必为 KNN 另写一个升序归并。代价是一层包装的内存与两次 map，换来 `Merge` 算子在 Range 等其他场景的复用性。

**排序键与身份键分离。** `Ord` 看距离、`Eq/Hash` 看 offset_id，让归并同时实现「取最近」与「同文档去重」。代价是理解成本——不能把 Hash 当成排序依据，也不能把 Ord 当成身份判断。

**空槽技巧 vs 双终止分支。** 预置空结果让单路分支复用同一套归并，代价是 `len()==2` 的语义变得隐晦（可能是「日志+空段」）。这个技巧在源码注释与 f46 里都有说明，是理解状态机时的第一个坑。

## 边界与常见误解

**误解一：以为是三个并列搜索。** 不是。实际是两路搜索（日志、段）加一路归并（KnnMerge）。`KnnMerge` 不算距离，只做排序与去重。

**误解二：以为两路都非空才会归并。** 不是。无段 reader 时 `new` 预置 `vec![Vec::new()]`，单路结果到达后 `len()==2` 就触发归并，第二批是空列表。

**误解三：以为 `batch_distances.len()==2` 表示两路都成功了。** 不是。它只表示「有两个槽位被填了」，其中可能是空槽；任一路任务失败时走的是 `ok_or_terminate` 错误路径，不会 push 结果。

**误解四：以为 Merge 直接吃升序的 RecordMeasure。** 不是。`knn_merge.rs` 先用 `Reverse` 把升序包成降序视角（Reverse 反转 Ord，最大堆因此弹出最近记录），`Merge::merge` 输出后再解包回升序。少这层适配顺序就反了。

**误解五：以为日志路搜的是原始日志文本。** 不是。它先 `materialize_logs` 把日志与 record segment 字段合并、必要时 `hydrate` 出 embedding，再算向量距离。日志里存的是操作记录，不是可直接打分的向量。

**误解六：以为分支决定最终全局顺序。** 不是。每条分支给出自己两路合并后的 top-k，`RankOrchestrator` 才做跨分支融合与最终截断；多目标向量查询里，分支顺序不等于结果顺序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/knn.rs` | `initial_tasks` / `batch_distances` / `try_start_knn_merge_operator` | 两路任务发出、结果暂存、第二次 push 触发归并 |
| `rust/worker/src/execution/operators/knn_log.rs` | `KnnLogInput` / `max_heap` / `into_sorted_vec` | 日志物化、容量 fetch 最大堆 top-k |
| `rust/worker/src/execution/operators/knn_hnsw.rs` | `KnnHnswInput` / `allowed` / `disallowed` | 掩码拆分与 HNSW 约束游走 |
| `rust/worker/src/execution/operators/knn_merge.rs` | `KnnMergeInput` / `Reverse` / `KnnMergeOutput` | 方向适配与归并任务壳 |
| `rust/types/src/execution/operator.rs` | `Merge` / `RecordMeasure` / `BinaryHeap` / `HashSet` | k 路归并算法与双键排序语义 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`knn.rs` 的 pipeline 注释与 `knn_merge.rs` 的算子文档是本页两路搜索加归并的出处。
- [Rust BinaryHeap 文档](https://doc.rust-lang.org/std/collections/struct.BinaryHeap.html)：最大堆与 `into_sorted_vec` 的语义说明。
- [Chroma 官方文档：查询](https://docs.trychroma.com/docs/query/query)：用户侧查询与近邻结果的使用方式。

## 与主核 / AI 的关系

主核若要支持「写入即可查」的向量检索，这一页最值得借鉴的是**把数据按驻留状态分路搜索、再用统一归并算子收口**。日志路与段路各自只懂自己的存储介质，归并算子只懂有序列表，三者通过 `RecordMeasure` 这个共同类型连接。新增一种索引（比如 SPANN）时，只要它能输出同类型的 top-k，就能接进同一套归并骨架——Chroma 的 QuantizedSpann、Spann、Sparse 分支正是这么做的。

对 AI 应用而言，要点有三：一是默认查询同时覆盖日志与段，因此刚写入的文档能立刻被召回，agent 不需要手动 flush 或等合拢；二是每条分支的 top-k 会被 Rank 层再次融合与截断，别把某一条分支的排序当成最终顺序；三是任一路失败整体失败——错误经 result_channel 传回，外层 `try_collect` 返回 Err，不会返回半结果。最后，`fetch`（也就是每条路线各取多少候选）与最终的 k 由 `Merge { k: fetch }` 绑定，理解这个参数关系有助于在召回率与延迟之间调参。
