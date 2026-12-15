---
project: chroma
feature: filter-orchestrator
title: FilterOrchestrator 过滤先行：一次 where 算出两张掩码，两路搜索只在子集里游走
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/orchestration/knn_filter.rs
    symbols: [KnnFilterOrchestrator, KnnFilterOutput, initial_tasks, read_level, bounded_wal_limit]
  - path: rust/worker/src/execution/operators/filter.rs
    symbols: [FilterInput, FilterOutput, MetadataProvider, MetadataLogReader, RoaringMetadataFilter]
  - path: rust/worker/src/execution/operators/knn_hnsw.rs
    symbols: [KnnHnswInput, KnnHnswError, allowed, disallowed, hnsw_reader]
  - path: rust/worker/src/execution/operators/knn_log.rs
    symbols: [KnnLogInput, KnnLogError, log_offset_ids, max_heap]
  - path: rust/types/src/execution/plan.rs
    symbols: [ReadLevel, IndexAndWal, IndexOnly, IndexAndBoundedWal]
  - path: rust/types/src/signed_rbm.rs
    symbols: [SignedRoaringBitmap, Include, Exclude, contains]
---

# FilterOrchestrator 过滤先行：一次 where 算出两张掩码，两路搜索只在子集里游走

## 先讲个场景

用户在一个装满商品向量的集合上查询，附带条件「类目是书、评分大于 4」。集合里可能有一千万条记录，满足条件的只有几万条。如果先对一千万条做近邻搜索、再把不满足 where 的结果丢掉，大部分算力和内存带宽都花在注定被丢弃的记录上——这就是「搜完再丢」的浪费。

Chroma 的做法是把过滤提到搜索之前：`KnnFilterOrchestrator` 先把 where 条件在「已压缩段」与「未合拢日志」两个域上各算一遍，得到两张 offset 位图。后面的日志近邻与 HNSW 段近邻各自拿着自己那张位图，从候选生成阶段就只碰合格记录，不合格的 offset 根本不会进堆、不会成为图游走的候选。这一页沿 `knn_filter.rs`、`filter.rs` 与两个 knn 算子讲清楚这件事是怎么落地的：掩码是什么、怎么算、如何传给两路搜索、以及为什么「索引还没建好」时过滤依然正确。

## 一句话职责

`KnnFilterOrchestrator` 在查询的过滤阶段串行跑 `PrefetchSegmentOperator` → `FetchLogOperator`（按 `ReadLevel` 决定范围）→ `FilterLogsForShardOperator` → `Filter`，把 where 条件求值成 `FilterOutput { log_offset_ids, compact_offset_ids }`，再包进 `KnnFilterOutput` 连同距离函数与可选的段 reader 一起交给每条 `KnnOrchestrator`，让日志与段两路搜索都在合格子集里进行。

## 机制是什么

### 先过滤后搜索的两段式

一次 `<collection>.query(...)` 里，所有目标向量共享同一个 where 条件。若每个向量各自重算过滤，N 条分支就要重复读同一批元数据 blockfile、重复求值同一个表达式。`knn.rs` 的文档注释把分工写得很清楚：先跑 FilterOrchestrator 算过滤，再为每个 embedding 起一条 KnnOrchestrator，各拿一份过滤结果的 copy，并行跑完再 join。

这里的「过滤先行」不是优化技巧，而是编排结构：`KnnFilterOrchestrator` 的输出 `KnnFilterOutput` 是后续所有分支的唯一输入源。过滤只算一次，搜索按向量数 N 次——这就是总延迟不随 N 线性增长的另一半原因（另一半是外层 `buffered(32)` 并发）。

### 两张掩码与两个数据域

`FilterOutput` 只有两个字段：`log_offset_ids: SignedRoaringBitmap` 与 `compact_offset_ids: SignedRoaringBitmap`。它们分别回答同一个 where 在两个域里的答案：

- 日志域：还没合拢进段的最新写入，记录在 `Chunk<LogRecord>` 里。
- 已压缩段域：已经写进 blockfile 的稳定数据，记录以 `offset_id` 索引。

两张位图不能合成一张，因为同一条记录可能同时存在于两处：日志里对某 offset 做了更新，段里还留着旧值。`filter.rs` 的 `run` 在算 compact 侧时永远再 `& SignedRoaringBitmap::Exclude(metadata_log_reader.updated_offset_ids)`，把被日志改写的旧 offset 从段域结果中剔除——否则一次更新会同时返回新旧两条。

### 有符号位图如何表达「排除」

`SignedRoaringBitmap` 是 `Include(RoaringBitmap)` 与 `Exclude(RoaringBitmap)` 两变体。`Include` 是白名单（只有集合里的 offset 合格），`Exclude` 是黑名单（除集合里的之外都合格）。`full()` 返回 `Exclude(空)`，`empty()` 返回 `Include(空)`；`contains()` 对 Include 查是否命中、对 Exclude 查是否不命中。

这个二态设计让 `where` 的取反几乎免费：`PrimitiveOperator::NotEqual` 被改写成「先按 Equal 求值，再把结果 `Exclude` 掉」；`NotIn` 把每个子值的结果取 Exclude 后按位与；`$not_contains` 同理。表达式层只需要组合这两种变体，不必到处维护「当前是肯定还是否定」的上下文。

位图之间的 `BitAnd` 实现有四条规则：Include∩Include 取交集，Include∩Exclude 做差集（左减右），Exclude∩Include 也是差集（右减左），Exclude∩Exclude 则把两个黑名单取并集后用 Exclude 包住。`BitOr` 与之对称：Include∪Include 取并集，Include∪Exclude 返回 `Exclude(rhs - lhs)`，Exclude∪Include 返回 `Exclude(lhs - rhs)`，Exclude∪Exclude 取交集后包成 Exclude。这些规则让 And/Or 组合不需要先把 Exclude 展开成全集差——只要两操作数是同构的位图，组合结果仍然是正确的有符号位图。`flip()` 则在两变体间直接互换，用于 Document 的 `$not_regex` 等否定操作。这也是为什么源码注释强调「Exclude 依赖全集域」：只有在需要 `contains` 判断、或要把结果转成绝对集合时，才需要知道当前域里到底有哪些 offset。

### 掩码如何约束两路搜索

`knn_hnsw.rs` 把 `compact_offset_ids` 拆成两组 `Vec<usize>`：Include 的内容成为 `allowed`，Exclude 的内容成为 `disallowed`，然后调用 `hnsw_reader.query(embedding, fetch, &allowed, &disallowed)`。Include 为空时直接返回默认空结果——连图都不游走。

`knn_log.rs` 则逐条遍历 materialized logs，用 `log_offset_ids.contains(log.get_offset_id())` 判断这条日志是否进入 `BinaryHeap`。`DeleteExisting` 操作一律跳过。堆容量是 `fetch`，只在候选距离比堆顶更近时才 pop/push。于是「不合格的记录」在两路里分别以「不进 allowed」和「不进堆」的形式被挡在搜索之外。

### 索引滞后时的退化

`KnnFilterOrchestrator` 在 Filter handler 里才尝试建 `DistributedHNSWSegmentReader`：只有集合的 vector segment 类型是 `HnswDistributed`、schema 能解析出内部 HNSW 配置、且 reader 创建不是 `Uninitialized` 时才是 `Some`。未初始化被显式吞成 `None`，不报错。于是刚创建、还没合拢出索引段的集合依然可查——只是退化成日志单路搜索。这个 `Option` 是「日志先行、索引滞后」这一事实在类型层的建模。

<figure class="wiki-viz" data-viz="chroma-fo-trace" data-kind="trace-path" data-title="FilterOrchestrator 从预取到两路 Knn 的一次真实轨迹"></figure>

## 数据结构长什么样

### FilterInput 的七个字段

`FilterInput` 带 `logs: Chunk<LogRecord>`、`blockfile_provider`、`metadata_segment`、`record_segment`、`bloom_filter_manager`、`bruteforce_candidate_limit`、`shard_index`。前四个决定「在哪个段、哪批日志上算」，后三个是分片与全文检索的调优参数。`Filter` 算子本身只持有 `query_ids` 与 `where_clause` 两个字段，是纯表达式，不含运行期状态。

### MetadataLogReader 的内存镜像

`filter.rs` 里的 `MetadataLogReader` 把日志物化结果镜像成类似元数据段的结构：`compact_metadata: HashMap<String, BTreeMap<MetadataValue, RoaringBitmap>>` 按「键→值→offset 集合」建索引，`document` 按 offset 存文档，`updated_offset_ids` 记录被日志碰过的 offset，`user_id_to_offset_id` 把用户 id 映射到 offset。数组值被 explode 成标量项，让 contains 查询在内存索引上也能用等值查找。

### MetadataProvider 的双实现

`MetadataProvider` 有两个变体：`CompactData` 包住 `MetadataSegmentReaderShard`，走磁盘上的元数据索引；`Log` 包住 `MetadataLogReader`，走内存镜像。`filter_by_metadata`、`filter_by_document_contains`、`filter_by_document_regex` 三个方法对两个变体各有实现。`Where::eval` 递归地把 Metadata / Document / Composite 三种表达式求值到 `SignedRoaringBitmap`，`CompositeExpression` 的 And/Or 用 `BitAnd`/`BitOr` 折叠子结果。

### 全文 contains 的两级放大

`filter_by_document_contains` 在 compact 侧先走 trigram 或 token bitmap 索引拿到候选位图，再对前 `bruteforce_candidate_limit` 个候选做 `str::contains` 真值校验；超出预算的候选不校验、直接并入结果——宁可多召回也不漏召回。TokenBitmap 对过短的查询词（`NoSelectiveToken`）直接返回空位图，与旧 trigram 行为一致，这是一个已知的假阴性取舍。

### KnnFilterOutput 的六个字段

`KnnFilterOutput` 依次是 `logs: FetchLogOutput`、`fetch_log_bytes: u64`、`filter_output: FilterOutput`、`dimension: usize`、`distance_function: DistanceFunction`、`hnsw_reader: Option<Box<DistributedHNSWSegmentReader>>`。它把「过滤结果 + 距离语义 + 段可读性」打包成一个可 clone 的单元：每条 Knn 分支拿到的都是同一份只读快照，互不干扰。

### ReadLevel 的三态

`ReadLevel` 是 `IndexAndWal`（默认，完全一致）、`IndexOnly`（只读索引，最终一致）、`IndexAndBoundedWal`（索引 + 最多 bounded_wal_limit 条日志）。三态直接决定 `KnnFilterOrchestrator::initial_tasks` 发什么任务：IndexOnly 喂空日志并立即调度 Filter，IndexAndWal 发完整 FetchLog，BoundedWal 则 clone 一个 fetch_log 并把 `maximum_fetch_count` 设为上限。用户可以在一致性与延迟之间选档。

### 两个 reader 的并行创建

Filter 算子跑在完整的 `SegmentShard` 上，`shard_index` 决定读哪个分片。`RecordSegmentReaderShard::from_segment` 除了常规 reader 外还带一个 `bloom_filter_manager`；当 `input.logs.len() >= mgr.storage_fetch_threshold()` 时 `RecordSegmentReaderOptions.use_bloom_filter` 打开，让「这个 offset 是不是被日志改过」的判断走布隆过滤器，省掉一次 blockfile 查询。`MetadataSegmentReaderShard` 则从 metadata_segment 的 file_path 建三类标量索引 reader（bool/u32/f32/string）与全文 reader（Trigram 或 TokenBitmap）。两个 reader 用 `tokio::try_join!` 并行建，谁慢都不阻塞另一个——这是过滤阶段最显著的一处 IO 并行。

### 算子的纯函数性质

`Filter` 本身只有 `query_ids` 与 `where_clause`，没有可变字段；`FilterInput` / `FilterOutput` 也是纯值对象。这让同一个 `Filter` 算子能被 clone 进不同 orchestrator 的任务，又在 Filter handler 里反复复用；运行期状态全部留在 orchestrator（fetched_logs、result_channel）与 provider 里。理解这一点很重要：`where` 表达式是「编译好的查询计划」，不是「正在执行的游标」，所以它才能安全地被塞进 `wrap(Box::new(self.filter.clone()), ...)` 并发发出去。

<figure class="wiki-viz" data-viz="chroma-fo-layout" data-kind="struct-layout" data-title="FilterOutput 与 KnnFilterOutput 的字段顺序及它们流向的 Knn 输入"></figure>

## 怎么实现的

### initial_tasks：三条预取加一条取日志

`KnnFilterOrchestrator::initial_tasks` 先发三条 `PrefetchSegmentOperator`：分别预热 vector、record、metadata 三个 segment 的指定 shard。这三条是 detached span（父 Span 为 None），只为后续 reader 创建省 IO，结果 handler 里什么都不做。随后按 `read_level` 分叉：IndexOnly 直接构造空 `FetchLogOutput` 并调度 Filter；另两态发 `FetchLogOperator`。三条预取与取日志在同一批任务里并发发出。

### FetchLogOperator 的两种取法

`FetchLogOperator` 有两条路径。`fragment_fetcher` 为 None 时走 gRPC：先 `scout_logs` 拿到上界，用 `maximum_fetch_count` 截窗，把 `[start, limit)` 按 `batch_size` 切成多个 range，用 `Semaphore(fetch_log_concurrency)` 控制并发 `read`，最后按 `log_offset` 排序。为 Some 时走 `ScoutLogFragments` + `FragmentFetcher::fetch_records`，后者用 `buffer_unordered` 限制同时在飞的 fragment 数，并从对象存储直读 parquet。两条路径都返回同一个 `Chunk<LogRecord>`。

### 分片：FilterLogsForShardOperator

取回的日志先进 `Handler<TaskResult<FetchLogOutput, FetchLogError>>`，在这里被包成 `FilterLogsForShardOperator { shard_index, num_shards, record_segment, blockfile_provider, bloom_filter_manager }` 任务。它把全局日志切成当前 shard 的子集并存回 `fetched_logs`，再发 Filter 任务。这样多 shard 查询时每个分片只算自己那部分，不会重复过滤。

### Filter::run：并行建 reader 再求值

`Filter::run` 用 `tokio::try_join!` 并行创建 `RecordSegmentReaderShard` 与 `MetadataSegmentReaderShard`。record reader 未初始化被吞成 None（允许空日志场景），metadata reader 失败则报错。接着 `materialize_logs` 把日志按 record reader 物化，构造 `MetadataLogReader`。

如果 `query_ids` 与 `where_clause` 都为 None，直接短路：日志侧返回 `full()`，段侧返回 `full() & Exclude(updated_offset_ids)`——只做更新排除，不读任何索引。否则把 compact 与 log 两个 provider 备好，先按 query_ids 收窄 user id 对应的 offset，再分别在两个 provider 上执行 where，最后把 `& user_allowed_*_offset_ids` 和（compact 侧的）`& Exclude(updated_offset_ids)` 折叠进结果。

### 表达式求值的递归结构

`RoaringMetadataFilter` trait 为 `Where`、`MetadataExpression`、`DocumentExpression`、`CompositeExpression` 各实现 `eval`。Metadata 比较把 NotEqual 转成 Equal+Exclude；Set 的 In/NotIn 把子值逐个求值再按位或/与；数组 contains 因索引已 explode，直接按标量等值查。`CompositeExpression` 递归时 `Box::pin` 避免 async 无限大小 future。所有分支最终都落到 `SignedRoaringBitmap` 的 Include/Exclude 组合上。

### Filter handler：建 reader 与组装输出

`Handler<TaskResult<FilterOutput, FilterError>>` 拿到 FilterOutput 后：从 collection 取 dimension（缺失则 `NoCollectionDimension` 终止）；若段类型是 HNSW，则从 schema 取内部 HNSW 配置并尝试 `DistributedHNSWSegmentReader::from_segment`，Uninitialized 变 None，其他错误直接终止；非 HNSW 段则只取 SPANN 配置的 space 作为距离函数，reader 置 None。最后从 `fetched_logs.take()` 累加 `size_bytes()` 得到 `fetch_log_bytes`，组装 `KnnFilterOutput` 并 `terminate_with_result`。

### 结果如何进入两路搜索

`server.rs` 拿到 `KnnFilterOutput` 后，为每个目标向量 clone 一份构造 `KnnOrchestrator`。`initial_tasks` 里日志任务拿 `knn_filter_output.logs` 与 `filter_output.log_offset_ids`，段任务在 `hnsw_reader` 为 Some 时才发、拿 `compact_offset_ids`。两条路用同一个 `distance_function`、同一个 `knn`（embedding + fetch）。至此「过滤先行」闭环：where 只算一次，两路搜索都在子集里工作。

### 为什么先过滤能避免浪费

搜完再丢的代价有两层：日志侧要为不合格记录做物化与距离计算，段侧要在 HNSW 图上为不合格 offset 做游走与距离比较。`FilterOutput` 把不合格 offset 挡在候选生成之前——日志侧不进 `BinaryHeap`，段侧不进 `allowed`。当选择性很高（合格记录只占 1%）时，省下的计算接近 99%；这也是为什么过滤结果值得 clone 给 N 条分支而不是各算各的。

### 与 Range 查询共用同一套算子

`Filter` 与 `FilterOutput` 不只服务 KNN。同一套 where 求值也被 Range 扫描使用——`filter.rs` 的输出文档明确说它用来「derive the mask of offset ids that should be included or excluded by the next operator」。把过滤抽象成独立的位图算子，是 KNN 与 Range 能共享过滤语义的关键。

<figure class="wiki-viz" data-viz="chroma-fo-copies" data-kind="layer-graph" data-title="过滤结果在 server、分支与两路 Knn 输入各层的副本关系"></figure>

## 一次操作里数据怎么变

以「一千万条记录、where 命中 2 万条、2 个目标向量」为例：

1. `initial_tasks` 发出三条 segment 预取与一条 `FetchLogOperator`。日志侧按 ReadLevel=IndexAndWal 全量拉取未合拢日志，按 shard 切分。

2. `Filter::run` 并行建 record/metadata reader，物化日志为 `MetadataLogReader`。where 在 compact 与 log 两个 provider 上各求值一次；Composite 表达式的 And/Or 把子结果按位折叠，NotEqual 转成 Equal+Exclude，compact 侧再排除被日志改写的 offset，得到两张位图。

3. `Filter handler` 建 HNSW reader（未初始化则 None），从日志片段累加字节数，打包成六字段的 `KnnFilterOutput`，经 oneshot 结果通道交回 server。这个快照对所有目标向量一致——查询期间的并发写入不会让不同分支看到不同的过滤结果。

4. server 为每个目标向量 clone 一份结果。第一份的 `log_offset_ids` 进 `KnnLogInput`，`compact_offset_ids` 进 `KnnHnswInput`，`distance_function` 与 `hnsw_reader` 同时透传。

5. 日志侧只物化命中的 2 万条（对数百万条不合格日志直接 `contains` 判假跳过），Cosine 距离先归一化目标与候选向量，维护一个容量 fetch 的最大堆；段侧把 2 万个 offset 拆成 allowed/disallowed 传给图游走，Include 为空时连图都不进。

6. 两路结果 push 进 `batch_distances`，`len()==2` 时由 `Merge{k:fetch}` 归并（先 `Reverse` 适配方向、按 offset_id 去重）成每条分支的 top-k，经 result_channel 回到外层，最终由 `RankOrchestrator` 跨分支融合。

整个过程里，where 表达式只求值一次；变化的只是「同一份位图被复制到几条分支、被两路搜索各读一次」。

从数据形态看，值经历了四次转换：最初是一条条带 metadata/document/embedding 的 `LogRecord`（流式、按位点有序）；`FetchLogOperator` 把它们聚成 `Chunk<LogRecord>`；`Filter` 把「哪条记录合格」压成两张 offset 位图（从 O(记录数) 降到 O(命中数)）；`KnnFilterOutput` 再把位图与日志片段、距离函数、reader 句柄打成一个可 clone 的包。搜索阶段消费的是最后这个包，而不是原始日志——这正是「过滤先行」在数据形态上的意义：把选择与计算分开，让昂贵的向量距离计算只发生在已经选中的记录上。

字节计量也沿这条链一路传递：`fetch_log_bytes` 在 handler 里对每条日志调 `size_bytes()` 求和，跟着 `KnnFilterOutput` 一起 clone 给每条分支；server 把 `matching_records.fetch_log_bytes` 读出来放进响应 `pulled_log_bytes`。查询侧因此知道这次查询为「看到最新写入」付出了多少对象存储/日志读取成本。

## 关键取舍

**过滤一次 vs 过滤 N 次。** clone 只读位图很便宜，重算 where 要重复读 blockfile。N 大时收益线性放大；代价是过滤结果必须一次性算全，无法按分支需要懒加载，而且所有分支共享同一个一致性快照——这正是查询语义需要的。

**两张位图 vs 一张全局位图。** 日志域与段域分开，能正确处理「同一 offset 在两边状态不同」的情况。代价是要维护 `updated_offset_ids` 做交叉排除，语义更绕，但避免了更新记录的新旧版本同时出现在结果里。

**有符号位图 vs 布尔掩码。** `Include`/`Exclude` 让 NotEqual/NotIn/$not_contains 变成免费的变体翻转，不必扫描全集。代价是 `contains` 要多一次分支判断，且在 `Exclude` 语义下必须知道全集域——源码注释明说 Exclude 依赖域，只在必要时才展开。

**全文候选预算。** `bruteforce_candidate_limit` 之后的候选不校验真值直接并入，优先保召回。代价是精度下降，但在全文+$contains 场景下漏召回比多召回更不可接受。

**索引未就绪时退化。** reader 为 None 就让分支只跑日志一路，而不是阻塞等索引。代价是未合拢集合上的搜索延迟与结果分布不同，收益是新写入立刻可查。

## 边界与常见误解

**误解一：以为过滤是在搜索结果上做的后处理。** 不是。`FilterOutput` 在两路搜索之前就算好，位图直接约束候选生成——日志侧不进堆、段侧不进 allowed。后处理只会浪费已花的搜索算力。

**误解二：以为 `compact_offset_ids` 可以直接当白名单用。** 要看变体。它是 `SignedRoaringBitmap`：Include 才是白名单，Exclude 是黑名单。`knn_hnsw.rs` 特意拆成 allowed/disallowed 两个 Vec 分别传给 `hnsw_reader.query`。

**误解三：以为一个 offset 只在一个域里。** 不是。日志里更新过的 offset 在段里还有旧值。`filter.rs` 用 `Exclude(updated_offset_ids)` 把旧值从 compact 侧剔除，否则一次更新会返回两条记录。

**误解四：以为 `where_clause` 为 None 就不算过滤。** 不是。短路分支仍返回段侧的 `Exclude(updated_offset_ids)`——日志改写过的旧 offset 必须排除。这个动作与有没有 where 无关。

**误解五：以为 IndexOnly 不拉日志就不一致。** 它是显式的一致性档位：跳过 WAL 意味着最近未合拢的写入不可见，文档注释写得很直白。需要强一致就用默认的 IndexAndWal。

**误解六：以为段 reader 创建失败就是查询失败。** 只有 `Uninitialized` 被吞成 None 属于正常退化；其他错误（schema 解析失败等）会 `terminate_with_result(Err)`。区分「还没建索引」与「索引坏了」是这里的关键边界。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/orchestration/knn_filter.rs` | `KnnFilterOrchestrator` / `initial_tasks` | 预取、按 ReadLevel 取日志、建段 reader、组装输出 |
| `rust/worker/src/execution/orchestration/knn_filter.rs` | `KnnFilterOutput` / `Handler<FilterOutput>` | 六字段过滤结果、Uninitialized 退化 |
| `rust/worker/src/execution/operators/filter.rs` | `Filter::run` / `MetadataProvider` | 双域 where 求值、updated_offset_ids 排除 |
| `rust/worker/src/execution/operators/filter.rs` | `MetadataLogReader` / `RoaringMetadataFilter` | 日志内存镜像、表达式递归组合 |
| `rust/worker/src/execution/operators/knn_hnsw.rs` | `KnnHnswInput` / allowed / disallowed | 段侧掩码拆成游走约束 |
| `rust/worker/src/execution/operators/knn_log.rs` | `KnnLogInput` / `max_heap` | 日志侧掩码过滤 + fetch 容量最大堆 |
| `rust/types/src/execution/plan.rs` | `ReadLevel` | 三档一致性/延迟取舍 |
| `rust/types/src/signed_rbm.rs` | `SignedRoaringBitmap` | Include/Exclude 的位图代数 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`knn_filter.rs` 的 pipeline 注释与 `filter.rs` 的算子文档是本页过滤先行机制的出处。
- [RoaringBitmap 官方文档](https://docs.rs/roaring/latest/roaring/struct.RoaringBitmap.html)：位图交并差与 `contains` 的语义说明。
- [Chroma 查询 API 文档](https://docs.trychroma.com/docs/query/query)：用户侧 where 条件与一致性档位的使用方式。

## 与主核 / AI 的关系

主核若要支持「带条件向量检索」，这一页最值得借鉴的是**把过滤抽象成独立位图算子，并让两路搜索都消费同一份掩码**。过滤与近邻解耦后，条件语义可以独立演进（新增 Where 算子只改 filter.rs），近邻侧只认 allowed/disallowed 两组 offset。有符号位图表达取反也是一个小但实用的设计：NotEqual/NotIn 不需要扫全集。

对 AI 应用而言，要点有三：一是 where 选择性越高，先过滤的收益越大，批量检索时应尽量把可结构化的条件放进 where 而不是事后重排；二是默认的 `ReadLevel::IndexAndWal` 保证刚写入就能查到，但要付出拉日志的代价，高吞吐低延迟场景可评估 BoundedWal；三是段 reader 为 None 时查询仍正确但走单路，刚写入还没合拢的集合上延迟特性会变，agent 侧不要把它当成「索引坏了」。最后，全文 `$contains` 超出候选预算时优先保召回——如果应用依赖精确文本匹配，要自己加一层校验。
