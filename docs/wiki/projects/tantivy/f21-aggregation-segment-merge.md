---
project: tantivy
feature: aggregation-segment-merge
title: 聚合的分段-合并两阶段：每段先出中间结果，再把中间结果归并
page_type: feature
schema_version: 2
refs:
  - path: src/aggregation/collector.rs
    symbols: [AggregationCollector, DistributedAggregationCollector, AggregationSegmentCollector, merge_fruits]
  - path: src/aggregation/intermediate_agg_result.rs
    symbols: [IntermediateAggregationResults, IntermediateHistogramBucketEntry, IntermediateBucketResult, into_final_result]
  - path: src/aggregation/bucket/histogram/histogram.rs
    symbols: [SegmentHistogramCollector, HistogramAggregation, HistogramBounds]
  - path: src/aggregation/metric/percentiles.rs
    symbols: [PercentilesCollector, SegmentPercentilesCollector, merge_fruits]
  - path: src/aggregation/metric/cardinality/mod.rs
    symbols: [CardinalityCollector, build_segment_cardinality_collector]
  - path: src/aggregation/metric/stats.rs
    symbols: [IntermediateStats, merge_fruits]
---

# 聚合的分段-合并两阶段：每段先出中间结果，再把中间结果归并

## 先讲个场景

一个电商搜索页要回答“搜索『蓝牙耳机』的命中里，各价格带的商品数分别是多少、平均售价多少、95 分位延迟多少、有多少个不重复的品牌”。这些统计横跨所有命中文档，而索引不是一个整体：它由若干**不可变段**组成，`Searcher` 一次查询把命中扇出到每个段并行收集。于是聚合不能像单机数组那样从头扫到尾，必须回答一个结构性问题：**每段各扫各的，最后怎么拼成全局结果？**

最简单也最错的做法是每段算完 sum 再相加、每段算完 avg 再求平均——后者显然不对，段大小不同。tantivy 的答案是两阶段协议，写在 `Collector` 接口里：段内阶段 `SegmentCollector::collect` 逐文档累积一份**中间态**，`harvest` 产出一份 `IntermediateAggregationResults`；全局阶段 `Collector::merge_fruits` 把各段的中间态合并，再 `into_final_result` 转成面向调用方的 `AggregationResults`。直方图每段各持一份桶计数、百分位每段各持一份 sketch、基数每段各持一份 HLL 寄存器，合并器只做“同键相加”或“同态并集”，而不是重新扫文档。

本页讲这条两阶段协议：`AggregationCollector` 与 `DistributedAggregationCollector` 的关系、直方图的桶在段间怎么对齐相加、百分位 sketch 怎么合并、基数聚合为什么字符串和数值走两条不同的段内路径，以及平均值这种不能直接相加的量靠什么避免错误。

<figure class="wiki-viz" data-viz="tantivy-agg-two-stage" data-kind="arch-layers" data-title="AggregationCollector → 分段 Intermediate → 合并 → into_final_result"></figure>

## 一句话职责

聚合收集器把一次聚合请求编译成树上每个节点的段级收集器，每段独立跑出一条 `IntermediateAggregationResults`，再由 `merge_fruits` 递归地把同名聚合、同键桶、同型指标态合并，最后由 `into_final_result` 依据请求做过滤、排序与格式化。

## 机制是什么

### 协议层：Collector 的两个方法

`Collector` trait 规定两件事：`for_segment` 为每个段造一个 `SegmentCollector`；`merge_fruits` 接收所有段的 `Fruit` 合并成一个 `Fruit`。`AggregationCollector` 的 `Fruit` 是 `AggregationResults`，而 `DistributedAggregationCollector` 的 `Fruit` 是 `IntermediateAggregationResults`——后者专门服务于分布式场景：它不转终态，只把各索引（以及其下各段）的中间态都归并好，等调用方在其他地方继续 `merge_fruits`，最后自己调 `into_final_result()` 转成 `AggregationResults`。两者共用同一个段收集器 `AggregationSegmentCollector`。

### 为什么不能一段段直接出终态

终态 `AggregationResults` 是给用户看的：直方图桶按 `min_doc_count` 过滤、空桶由 `extended_bounds` 补齐、terms 桶有 `size` 上限要按计数排序、metric 只留一个 `SingleMetricResult`。这些操作有的是不可逆的（截断 `size` 之后看不到被砍掉的桶），有的是要看全局才准（全局 95 分位无法由每段 95 分位得到）。所以段内只能产出保留足够信息量的中间态：完整桶向量、完整 sketch、完整统计量；重排、截断、取分位这些事全部推迟到全局只剩一份中间态时再做。

### 两类节点

聚合请求是一棵树：桶聚合（histogram、date_histogram、terms、range、composite、filter、multi_terms）产生多个子桶并可以挂子聚合；指标聚合（sum、avg、min、max、stats、percentiles、cardinality、top_hits、extended_stats）只产一个值。段内的 `AggregationsSegmentCtx` 持有各列访问器与块缓冲，每个节点是一个 `SegmentAggregationCollector` 的实现；桶节点还有一个 `HighCardBufferedSubAggs` 子收集器，按桶 id 分槽。

### 谁负责预算

`AggregationLimitsGuard` 里有一份请求级共享的 `Arc<AtomicU64>`，跟踪所有段收集器累计占用的字节；每次段内分配超出 `memory_limit`（默认 500MB）就返回 `MemoryExceeded`。`bucket_limit`（默认 65000）则只约束**最终返回**的桶数：`into_final_result` 得到 `AggregationResults` 后检查 `get_bucket_count()` 是否超限，超了才报 `BucketLimitExceeded`——中间桶数本身不受这个上限约束。默认值来自 `collector.rs` 的 `DEFAULT_BUCKET_LIMIT` 与 `DEFAULT_MEMORY_LIMIT`。

## 数据结构长什么样

**中间结果的外层。** `IntermediateAggregationResults` 只有一个字段 `aggs_res: FxHashMap<String, IntermediateAggregationResult>`——聚合名到中间结果。源码注释写明它“针对与其它中间结果合并而优化”，并且“不应经 JSON 序列化”。每个 `IntermediateAggregationResult` 是 `Bucket(IntermediateBucketResult)` 或 `Metric(IntermediateMetricResult)` 之一。

**桶的中间态。** `IntermediateBucketResult` 是枚举：`Terms { buckets }`、`Range`、`Histogram { buckets, is_date_agg }`、`Filter { doc_count, sub_aggregations }`、`Composite`、`MultiTerms`。直方图的桶条目 `IntermediateHistogramBucketEntry` 三个字段：`key: f64`、`doc_count: u64`、`sub_aggregation: IntermediateAggregationResults`——桶键是 `f64` 而不是段内 ordinal，这正是跨段可按值对齐的前提。`IntermediateRangeBucketEntry` 和 `IntermediateTermBucketEntry` 结构同型，前者多带 `from/to`。

**段内桶存储。** `SegmentHistogramCollector` 里 `parent_buckets: Vec<HistogramBuckets<B>>`，`HistogramBuckets` 是一个小枚举：`Sparse(FxHashMap<i64, SegmentHistogramBucketEntry<B>>)` 起步，当 `dense_range` 存在且稠密 `Vec` 的字节数不大于当前哈希表时切换为 `Dense { base_pos, buckets: Vec<SegmentHistogramBucketEntry<B>> }`。`SegmentHistogramBucketEntry` 的字段是 `key`、`doc_count`、`bucket_id: B`，其中 `B` 由 `BucketIdSlot` 决定：有子聚合时是 `BucketId`，没有时是零大小的 `()`。段内桶键是整数 `bucket_pos`，`key = interval × pos + offset`。

**指标中间态。** `IntermediateStats` 五个字段：`count: u64`、`sum: f64`、`delta: f64`（Kahan/TwoSum 补偿项）、`min: f64`、`max: f64`。`IntermediateAverage` 与 `IntermediateSum` 都是 `IntermediateStats` 的包装，前者只在 `finalize` 时取 `avg`。`PercentilesCollector` 只有一个字段 `sketch: sketches_ddsketch::DDSketch`。`CardinalityCollector` 是 `sketch: HllSketch` 加一个不入画的 `salt: u8`（按列类型区分同值不同型，例如 `false` 与 `0`）。

**这些结构在内存里怎么长。** 中间结果的顶层是一个按聚合名索引的标识符表，每加一个聚合就是一次哈希插入；桶聚合在这一层下展开成有序的桶向量，桶条目又各自携带一份子聚合中间结果表，于是嵌套聚合的表现形式就是树套树。段内收集器的字段与中间态并不相同：`SegmentHistogramCollector` 有父桶到桶存储的向量、请求数据、列类型、桶号分配器、稠密范围等字段，段内的“桶存储”可能是哈希表也可能是连续数组，交给中间态时才统一成按键排好序的向量。这种“段内用便于累加的结构、段间用便于归并的结构”的分工，是两阶段协议在数据结构层面最直接的体现。

**同一个名字在不同阶段的含义。** `doc_count` 在段内桶条目和中间桶条目里都叫这个名字，含义都是落进这个桶的文档数；子聚合在段内以桶号索引，在中间态里则变成独立的一张结果表。指标一侧，`IntermediateStats` 的 `count` 是抽到的值个数而不是文档数，`sum` 是这些值的和，`delta` 是补偿项，只有两者结合才足以在合并时保住精度。`IntermediateMetricResult` 按指标类型分出 `Average`、`Sum`、`Percentiles`、`Cardinality` 等分支，每个分支就是一个可合并的累加器快照。此外，`IntermediateHistogramBucketEntry` 的三个字段直接对应段内 `SegmentHistogramBucketEntry` 的前两项加一份子聚合结果：段内版本的第三项是桶号，只在同一段内部用于给子聚合分槽，跨段以后桶号没有意义，于是被替换成子聚合的中间结果本身。

<figure class="wiki-viz" data-viz="tantivy-agg-histogram-merge" data-kind="collection-state" data-title="三段的桶计数中间态：同键相加、对不上为 0"></figure>

## 怎么实现的

### AggregationCollector 的收集过程

`AggregationCollector::for_segment` 调 `AggregationSegmentCollector::from_agg_req_and_reader`：先用 `build_aggregations_data_from_req` 把请求树按段 reader 构造成 `AggTree`，再建 `AggregationsSegmentCtx`，再 `build_segment_agg_collectors` 得到一棵段收集器，外面包上 `LowCardBufferedSubAggs`，最后 `prepare_max_bucket(0, &agg_data)` 为顶层桶号 0 预留槽位。收集时每个命中 `push(0, doc)` 进低基数缓冲，再 `check_flush_local` 决定是否刷出；不想逐条走的执行器会调 `collect_block(docs)` 直接整块送进来。`requires_scoring()` 返回 `false`——聚合不需要 BM25 分数，执行器走不评分的路径。任何段收集器出错都会被记进 `self.error`，后续 `collect` 见到 `error.is_some()` 直接返回；`harvest` 时先把这个错误原样抛回。

### harvest：每段把自己搬空，产出一份中间态

`AggregationSegmentCollector::harvest(mut self)` 先 `agg_collector.flush(...)` 把缓冲里的文档全部推进，再新建一个空的 `IntermediateAggregationResults`，调根收集器的 `add_intermediate_aggregation_result(..., 0, ...)` 把桶 0 的中间态塞进去。每个收集器在那一刻用 `std::mem::take` 把自己的状态换走（比如 `PercentilesCollector` 的 `buckets[parent_bucket_id]`、`SegmentHistogramCollector` 的 `parent_buckets[parent_bucket_id]`、`SegmentNumericCardinalityCollector` 的 `buckets[..].take()`），所以 harvest 之后段收集器已经被抽空，数据所有权交给了中间结果。

### 直方图：桶键先排序，再归并连接

段内 `SegmentHistogramCollector::collect` 先 `maybe_densify`，再用块访问器 `fetch_block_with_missing_unique_per_doc` 一次取出一批文档的字段值；对每个值先转 `f64`、用 `bounds.contains(val)` 过滤、按 `get_bucket_pos_f64(val, interval, offset)` 算出桶位置，再 `store.get_or_create(bucket_pos, ...)` 拿到桶条目并把 `doc_count += 1`。若是多值列，块访问器保证同一文档的等桶命中相邻，代码用 `previous == Some((doc, bucket_pos))` 去重，一篇文档在同一桶只计一次。结束后按 `memory_consumption` 的增量更新共享内存计数——稠密化可能让占用变小，所以用 `checked_sub` 只记增长。

段末 `add_intermediate_bucket_result` 把 `HistogramBuckets` 转成 `into_filled_entries()`（稠密 `Vec` 里 `doc_count == 0` 的槽被滤掉），每条调 `into_intermediate_bucket_entry`（把子聚合的中间态一并带上），然后 `buckets.sort_unstable_by(|b1, b2| b1.key.total_cmp(&b2.key))`——**按浮点桶键排序**。这一步是给全局归并铺路：`merge_fruits` 用 `merge_join_by` 同时走左右两段的有序桶向量，`EitherOrBoth::Both` 时调 `left.merge_fruits(right)` 把 `doc_count += other.doc_count` 与子聚合归并，`Left`/`Right` 时单边桶直接保留。两个段各有的桶一旦键相等就合并累加，不会重复出现。

### 百分位：合并 sketch，不是在合并后的样本上重算

`PercentilesCollector` 内部是 DDSketch（`sketches_ddsketch::DDSketch::new(Config::defaults())`）。段内 `collect` 用 `f64_from_fastfield_u64` 把字段值转成 `f64`，逐个 `self.sketch.add(val)`；`harvest` 的 `add_intermediate_aggregation_result` 把整份 sketch 作为 `IntermediateMetricResult::Percentiles(percentiles_collector)` 交出去。全局合并 `PercentilesCollector::merge_fruits(&mut self, right)` 调 `self.sketch.merge(&right.sketch)`——把另一份 sketch 的桶映射并进来，误差由 sketch 自身的相对精度参数限定，因此段合并的误差不会因段数增加而线性放大到不可控。最终 `into_final_result` 才按请求的 `percents`（默认 `[1,5,25,50,75,95,99]`）逐个 `quantile(percentile / 100.0)`，按 `keyed` 决定输出 `HashMap` 还是 `Vec`；`quantile` 作用在半开区间 `[0,1]`，而请求里的百分比是 `0..=100`，所以先除以 100。空 sketch 时 `unwrap_or(f64::NAN)`，整份空索引则得到 `0.0..=100.0` 校验后的 `Null` 系列。

### stats：平均值靠可合并的充分统计量

`AverageAggregation` 的中间态是 `IntermediateAverage { stats: IntermediateStats }`，与 `Sum` 共用同一份 `IntermediateStats`。段内收集时累计 `count`、`sum`、`delta`（补偿）、`min`、`max`，而不是直接算平均值。合并 `IntermediateStats::merge_fruits` 时 `count += other.count`、`min = min.min(other.min)`、`max = max.max(other.max)`；求和则用两次 `two_sum` 把主和和两边的补偿项一起考虑，再把余项存进 `delta`，并在 `sum` 非有限时丢弃补偿避免 NaN 污染。最终 `finalize()` 在 `count == 0` 时给 `avg=None`，否则 `avg=Some(sum / count)`——**加权**平均值自然由 `总 sum / 总 count` 得出，这就是“每段 avg 不能直接平均”的正确解法。`SumAggregation::finalize` 在 `count==0` 时返回 `None`，而 `into_final_metric_result` 默认把 `None` 强制成 `Some(0.0)`（兼容 Elasticsearch），`none_if_no_match: Some(true)` 才保持 `null`。

<figure class="wiki-viz" data-viz="tantivy-agg-sketch-merge" data-kind="step-machine" data-title="percentile：段内积累 sketch → 合并 sketch → 取分位"></figure>

### 基数聚合：字符串走序号集合，非字符串直接进 HLL

`build_segment_cardinality_collector` 按列类型分派。**字符串列**（`ColumnType::Str`）进 `SegmentStrCardinalityCollector<S>`：列里存的是字典序号（term ordinal），把它解析成字节是昂贵操作，所以段内收集只累计“每桶遇到了哪些序号”，用 `TermOrdAccumulator`（物理列按 `column.max_value()` 选 `BitSet` 或 `TermOrdSet`，非物理列一律 `TermOrdSet`）。段末 `build_coupon_cache` 把所有桶的序号并集排序、一次 `sorted_ords_to_term_cb` 批量取词、把每个词转成 `Coupon::from_value(term_bytes)`，并挂上缺失值；随后每个桶只遍历自己的序号，把对应 coupon `insert_coupon` 进 `CardinalityCollector`。**非字符串列**（数值、布尔、日期、IP）进 `SegmentNumericCardinalityCollector`，段内收集时直接 `cardinality.insert(val)` 进 HLL——IP 列要先用 `CompactSpaceU64Accessor::compact_to_u128` 展开回 128 位地址再插。两条路径最终都产出同一个 `CardinalityCollector`，所以全局合并只有一份 `merge_fruits`：新建 `HllUnion::new(LG_K)`，`update(&self.sketch)` 与 `update(&right.sketch)` 后 `to_sketch(HllType::Hll8)` 得到并集 sketch。`LG_K = 11` 即 2048 个寄存器，注释给出约 2.3% 相对误差、每 sketch 约 1KB。`finalize` 取 `sketch.estimate().trunc()` 并包成 `Some(f64)`。

**反直觉之处**：HLL 并非“只服务数值”。它服务的是所有列，只是字符串列的段内收集不直接喂 HLL，而是先在 finalization 时把序号解析成 coupon 再喂——因为同一个词在多个桶、多个段出现时反复解析字典代价高，缓存 coupon 比反复插 HLL 划算。

### 最终化：过滤、排序与空结果

`IntermediateAggregationResults::into_final_result(req, limits)` 先 `into_final_result_internal`，再对 `get_bucket_count()` 检查 `bucket_limit`。内部遍历每个聚合名，到请求里找同名定义，调对应 `into_final_result` 转终态；若某些请求的聚合在结果里缺失（空段），用 `empty_from_req(req)` 补一个空中间态再定稿，保证响应结构稳定。terms 的 `into_final_result` 先按 `doc_count >= min_doc_count` 过滤，再按 `OrderTarget::Count`/`Key`/`SubAggregation` 排序，计数相同时按键升序保证确定性。直方图终态由 `intermediate_histogram_buckets_to_final_buckets` 处理：缺的桶按 `extended_bounds`/数据范围补齐，受 `hard_bounds` 限制，然后转 `BucketEntry`。

### 合并顺序与分布式

`collector.rs` 的 `merge_fruits` 是折叠：`if let Some(fruit) = segment_fruits.pop()` 取最后一个，再把剩余逐个 `fruit.merge_fruits(next)` 并进去；空向量时返回 `IntermediateAggregationResults::default()`（各聚合缺席）。`IntermediateAggregationResults::merge_fruits` 按聚合名配对：左边已有则 `left.merge_fruits(key)` 递归，右边多出来的名字直接插入——源码注释说明正常情况下不会发生，因为中间结果由 `empty_from_req` 预铺了空位。`DistributedAggregationCollector` 把这套折叠出的中间态直接当 `Fruit` 返回给调用方，由其序列化到另一个节点/reduce 端，再继续 `merge_fruits`；最后的 `into_final_result` 各处都能做，因为中间态是自洽的。聚合预算与内存控制也在段内生效，合并阶段再对最终桶数校验一次。

## 一次操作里数据怎么变

假设两个段，直方图 interval=10，只看顶层桶（无子聚合）。段 A 有两篇命中：值为 3 与 17；段 B 有一篇命中：值为 25。

| 步 | 动作 | 段 A 桶 | 段 B 桶 | 备注 |
|---|---|---|---|---|
| 1 | 段 A `for_segment` | `Sparse {}` | 尚未创建 | `prepare_max_bucket(0)` 建空槽 |
| 2 | A 收文档值 3 | `{0: 1}`（key 0.0） | — | `bucket_pos = floor((3-0)/10) = 0`，`doc_count += 1` |
| 3 | A 收文档值 17 | `{0: 1, 10: 1}` | — | 新桶首次创建时 `BucketIdSlot::assign` 只做计数无需 id |
| 4 | A `harvest` | 桶向量 `[(0.0,1),(10.0,1)]` 按键排序 | — | `into_filled_entries` + `sort_unstable_by(total_cmp)` |
| 5 | B 段同理 | `[(0.0,1),(10.0,1)]` | `[(20.0,1)]` | B 只有一个值 25 → `bucket_pos=2`，key 20.0 |
| 6 | 全局 `merge_fruits` | `[(0.0,1),(10.0,1)]` 与 `[(20.0,1)]` 归并连接 | — | 无同键，直接拼接成 `[(0.0,1),(10.0,1),(20.0,1)]` |
| 7 | `into_final_result` | — | — | 过滤 `min_doc_count`、按请求排序、转 `BucketEntry` |

若段 B 的值是 12（`bucket_pos=1`），第 6 步的 `EitherOrBoth::Both` 分支命中 `key 10.0`，`left.doc_count += right.doc_count` 得 2，桶向量最终只有 `[(0.0,1),(10.0,2)]`。桶内子聚合同理：外层 `doc_count` 相加，内层同名子聚合再走一遍 `merge_fruits`。

再看一个指标聚合的数值变化。两段各命中若干文档，`sum` 与 `avg` 都基于同一份 `IntermediateStats`：段 A 抽到三个值，段内累计 `count=3`、`sum=6`；段 B 抽到一个值，`count=1`、`sum=10`。合并时 `count` 相加得 4，`sum` 经两次 `two_sum` 相加得 16，`min` 取两边较小值、`max` 取两边较大值。此时若请求的是 `avg`，终态才做 `16 / 4 = 4.0`；若请求的是 `sum`，终态取 `16`。如果直接拿两段的平均值（2 与 10）再平均，会得到 6，与正确结果 4 相差一半——差别正来自两个段的 `count` 不等，充分统计量把这份权重保留了下来。

基数聚合的段内状态变化则是另一种形状。段 A 有两个桶，字符串列上桶 0 遇到序号 3 与 5，桶 1 遇到序号 5；段内收集结束时桶 0 的集合是 {3,5}、桶 1 是 {5}。`harvest` 时先对两桶的序号取并集 {3,5}，一次字典回调把两个序号映射成两个 coupon，并建一张 `CouponCache`；再按桶遍历，桶 0 插入 3 和 5 对应的 coupon，桶 1 插入 5 对应的 coupon。两桶的 HLL 各是一份独立 sketch，序号 5 出现在两个桶里不影响任何东西，因为每个桶的中间态分别回答“这个桶里有几个不同值”。

百分位的段内状态最简：每段只有一个 sketch，每个值只是把对应桶的计数加一，既不保留原值也不保留排序结果。合并不是排序合并，而是把两段 sketch 的桶计数按同样的桶映射叠在一起，计数器值变成两边之和；这个过程与样本从哪里来无关，所以三段、十段甚至一百段的 sketch 都可以按同一方式折叠。

## 关键取舍

**一是中间态的“完备性”换内存。** 中间结果保留了完整桶向量和完整 sketch，而不是压缩后的终态；这使得任何段子集都能继续归并、支持分布式，也使得 `min_doc_count`、`size` 这类终态裁剪只能最后做。代价是段多时中间态数量与桶数成正比，所以有共享内存计数器 `AggregationLimitsGuard` 在段内每批更新后检查 `memory_limit`。

**二是桶键统一成 `f64`。** 段内直方图桶位置是整数 `bucket_pos` 避免浮点哈希问题，但交给中间结果时键是 `key: f64`，排序用 `total_cmp`、合并用 `partial_cmp`；这依赖同一个 `interval × pos + offset` 公式在两段算出精确相同的浮点值。`hard_bounds` 太宽且数据稀疏时，稠密化逻辑（`maybe_densify` 要求稠密 `Vec` 不明显更贵）保证不会为整段三亿三千桶分配大数组。

**三是平均与百分位策略不同。** 平均值用 `IntermediateStats` 的精确充分统计量，跨段可精确合并（补偿项 `delta` 让总和不因小数吞并丢精度）；百分位与基数用 sketch，换来可合并性与有界内存，但结果本身是估计值，且误差范围取决于 sketch 的参数（DDSketch 的默认配置、HLL 的 `LG_K=11`）而非段数。

**这些结构在内存里怎么长。** 中间结果的顶层是一个按聚合名索引的标识符表，每加一个聚合就是一次哈希插入；桶聚合在这一层下展开成有序的桶向量，桶条目又各自携带一份子聚合中间结果表，于是嵌套聚合的表现形式就是树套树。段内收集器的字段与中间态并不相同：`SegmentHistogramCollector` 有父桶到桶存储的向量、请求数据、列类型、桶号分配器、稠密范围等字段，段内的“桶存储”可能是哈希表也可能是连续数组，交给中间态时才统一成按键排好序的向量。这种“段内用便于累加的结构、段间用便于归并的结构”的分工，是两阶段协议在数据结构层面最直接的体现。

**同一个名字在不同阶段的含义。** `doc_count` 在段内桶条目和中间桶条目里都叫这个名字，含义都是落进这个桶的文档数；子聚合在段内以桶号索引，在中间态里则变成独立的一张结果表。指标一侧，`IntermediateStats` 的 `count` 是抽到的值个数而不是文档数，`sum` 是这些值的和，`delta` 是补偿项，只有两者结合才足以在合并时保住精度。`IntermediateMetricResult` 按指标类型分出 `Average`、`Sum`、`Percentiles`、`Cardinality` 等分支，每个分支就是一个可合并的累加器快照。

**四是 count 语义。** `doc_count` 是命中桶的文档数；当字段是多值时，同一文档在同一个桶里的多个相同值只算一次（段内 `previous == Some((doc, bucket_pos))` 去重），但同一文档落在不同桶会被各算一次。metric 的 `count` 统计的是抽到的字段值个数，与桶 `doc_count` 不是同一个量。

<figure class="wiki-viz" data-viz="tantivy-agg-cardinality-paths" data-kind="flow-chart" data-title="基数聚合的两条段内收集路径：序号集合与直接 HLL"></figure>

## 边界与常见误解

**误解一：“聚合是每段各自算完结果再拼”。** 段内算的是中间态，不是终态；终态由 `into_final_result` 拿到合并后的唯一中间态才生成。想做跨机聚合必须用 `DistributedAggregationCollector` 或直接拿 `IntermediateAggregationResults`，普通收集器的 `Fruit` 已经是不可再合并的终态。

**误解二：“平均值跨段直接取平均就行”。** `IntermediateAverage` 内部是 `IntermediateStats`（count/sum/delta/min/max），合并后再 `sum / count`；直接对各段 avg 求平均只有当各段 count 相同才碰巧相等。

**误解三：“percentile 是精确的，合并只是求和”。** `PercentilesCollector` 内部是 DDSketch，段内 `add`、跨段 `sketch.merge`、终态 `quantile`，结果是有界相对误差的近似值。另外请求里的百分比是 `0..=100`，传入 `quantile` 前要除以 100，`keyed` 默认是 `true` 输出成哈希表。

**误解四：“基数聚合的 HLL 不能用于字符串”。** 两条路径都存在：字符串列先在段内收集 term ordinal 集合、段末 `build_coupon_cache` 后 `insert_coupon` 进 `CardinalityCollector`；数值列在段内直接 `insert` 进 HLL。最终都合并同一个 `HllSketch`，`LG_K = 11`（2048 寄存器，约 2.3% 相对误差），且插入时带列类型 `salt` 区分同值不同型。

**误解五：“`bucket_limit` 限的是内存里的桶”。** 源码注释明确：它是最大**返回**桶数，不计中间桶；内存由 `memory_limit` 约束，两者都在 `AggregationLimitsGuard` 里。超 `bucket_limit` 是在 `into_final_result` 时对桶数检查后报 `BucketLimitExceeded`。

**边界：多值字段与缺失值。** 直方图段内对多值字段用 `fetch_block_with_missing_unique_per_doc`，同文档同桶命中去重；`missing` 参数可以把缺失字段的值替换成指定值纳入聚合，否则默认忽略；各指标聚合（sum/avg/percentiles/cardinality）各自都有 `missing` 选项。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| [collector.rs](D:/opensource-repos/search/tantivy/src/aggregation/collector.rs) | `AggregationCollector` / `DistributedAggregationCollector` / `AggregationSegmentCollector` | 两阶段协议的两端、段收集器、`merge_fruits` |
| [intermediate_agg_result.rs](D:/opensource-repos/search/tantivy/src/aggregation/intermediate_agg_result.rs) | `IntermediateAggregationResults` / `IntermediateHistogramBucketEntry` / `IntermediateBucketResult` / `into_final_result` | 中间态数据模型、递归合并、终态转换 |
| [histogram.rs](D:/opensource-repos/search/tantivy/src/aggregation/bucket/histogram/histogram.rs) | `SegmentHistogramCollector` / `HistogramAggregation` / `HistogramBounds` | 稀疏→稠密桶存储、按桶键排序中间态 |
| [percentiles.rs](D:/opensource-repos/search/tantivy/src/aggregation/metric/percentiles.rs) | `PercentilesCollector` / `SegmentPercentilesCollector` | DDSketch 收集、合并、取分位 |
| [cardinality/mod.rs](D:/opensource-repos/search/tantivy/src/aggregation/metric/cardinality/mod.rs) | `CardinalityCollector` / `build_segment_cardinality_collector` | HLL sketch、字符串与数值两条路径分派 |
| [stats.rs](D:/opensource-repos/search/tantivy/src/aggregation/metric/stats.rs) | `IntermediateStats` | count/sum/delta/min/max，补偿求和 |

## 参考

- [Tantivy 聚合收集器源码（AggregationCollector 与 merge_fruits）](https://github.com/quickwit-oss/tantivy/blob/main/src/aggregation/collector.rs)
- [Tantivy 聚合中间结果（IntermediateAggregationResults 与各桶类型合并）](https://github.com/quickwit-oss/tantivy/blob/main/src/aggregation/intermediate_agg_result.rs)
- [Tantivy 百分位与基数指标（DDSketch 与 HLL）](https://github.com/quickwit-oss/tantivy/tree/main/src/aggregation/metric)

## 与主核 / AI 的关系

聚合两阶段协议是“不可变段 + 跨段并行”架构的直接产物：搜索把命中扇出到各段，聚合必须找到一种可合并的中间态，这与分布式 SQL 的 MapReduce 型聚合（局部聚合 + 全局归并）、流计算里的两级聚合是同一思路。对 AI 检索与 RAG 流水线，聚合用于在检索结果上做统计摘要——按来源、时间、语言分桶计数，算分数的均值分位，估算去重后的实体数——这些都能在一次搜索里与 TopDocs 并排收集。选择 sketch 而非精确算法的权衡（内存有界、可合并、有误差上界）也贯穿向量检索的近似最近邻：用近似换取可扩展性与固定内存足迹。
