---
project: opensearch
feature: aggregation-framework
title: 聚合的收集—归并两段式执行
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/search/aggregations/Aggregator.java
    symbols: [Aggregator, SubAggCollectionMode, getPostCollectionAggregation]
  - path: server/src/main/java/org/opensearch/search/aggregations/AggregatorBase.java
    symbols: [AggregatorBase, getLeafCollector, scoreMode]
  - path: server/src/main/java/org/opensearch/search/aggregations/AggregatorFactories.java
    symbols: [AggregatorFactories, Builder]
  - path: server/src/main/java/org/opensearch/search/aggregations/bucket/BucketsAggregator.java
    symbols: [BucketsAggregator, collectBucket]
  - path: server/src/main/java/org/opensearch/search/aggregations/bucket/BestBucketsDeferringCollector.java
    symbols: [BestBucketsDeferringCollector, Entry]
  - path: server/src/main/java/org/opensearch/search/aggregations/InternalAggregation.java
    symbols: [InternalAggregation, ReduceContext, reduce]
  - path: server/src/main/java/org/opensearch/search/aggregations/InternalAggregations.java
    symbols: [InternalAggregations, topLevelReduce]
  - path: server/src/main/java/org/opensearch/search/aggregations/InternalMultiBucketAggregation.java
    symbols: [InternalMultiBucketAggregation]
  - path: server/src/main/java/org/opensearch/search/aggregations/MultiBucketCollector.java
    symbols: [MultiBucketCollector]
  - path: server/src/main/java/org/opensearch/search/aggregations/AggregationProcessor.java
    symbols: [AggregationProcessor]
---
## 一句话职责

把一份 aggregation 请求拆成一棵 `Aggregator` 树，在每段上逐文档收集桶，再把各分片的中间结果按名字归并成最终结果。

## 机制是什么

**聚合是「收集器树」，不是「查询」。** `Aggregator` 继承 `BucketCollector` 并实现 `Releasable`，注释特意警告「Be careful when adding methods to this class. If possible make sure they have sensible default implementations」。它内部只有一个 `SetOnce<InternalAggregation> internalAggregation`，由 `getPostCollectionAggregation()` 取出。**聚合结果在收集期只生成一次，之后只做归并。**

**两种收集模式，语义差别是「几趟扫」。** `SubAggCollectionMode` 只有两个值，注释写得极清楚：`DEPTH_FIRST`「Creates buckets and delegates to child aggregators in a single pass over the matching documents」；`BREADTH_FIRST`「Creates buckets for all matching docs and then prunes to top-scoring buckets before a second pass over the data when child aggregators are called but only for docs from the top-scoring buckets」。JSON 里的键是 `collect_mode`。

**桶是「序号」，不是对象。** `BucketsAggregator.collectBucket(subCollector, doc, bucketOrd)` 先 `grow(bucketOrd + 1)` 扩 `docCounts` 长数组，再 `collectExistingBucket` 把 doc 计数累加进 `bucketOrd` 位置。`docCounts` 是 `bigArrays.newLongArray(1, true)` 起家、按需增长的**堆外长数组**。**桶的实体在最后 build 时才生成。**

**归并按「同名聚合」聚合，不是按树。** `InternalAggregations.reduce(List<InternalAggregations>, ReduceContext)` 先把所有分片结果按 `aggregation.getName()` 分桶成 `Map<String, List<InternalAggregation>>`，再对每组取第一个当「代表」调 `first.reduce(aggregations, context)`。所以归并是「每类聚合自己实现 reduce」，框架只负责分类。

**归并有两级，且 pipeline 聚合只在最终归并时跑。** `InternalAggregations` 里既有 `reduce(...)` 也有 `topLevelReduce(List, ReduceContext)`；`reduce` 的注释明确「Note that pipeline aggregations _are not_ reduced by this method. Pipelines are handled separately by topLevelReduce」。`topLevelReduce` 里 `context.isFinalReduce()` 为真才跑 `reducePipelines` 与 `SiblingPipelineAggregator.doReduce`。

**global 与非 global 聚合分开管理。** `AggregationProcessor` 接口只有 `preProcess` / `postProcess` 两个方法；`DefaultAggregationProcessor` 在 `preProcess` 里检查 `factories().hasNonGlobalAggregator()` 与 `hasGlobalAggregator()`，分别注册 `NonGlobalAggCollectorManagerWithSingleCollector` 与 `GlobalAggCollectorManagerWithSingleCollector`。

## 怎么实现的

`BucketsAggregator.collectExistingBucket` 里有一处注释值得记住：`docCounts.increment(bucketOrd, docCount) == docCount` 为真表示「这个桶第一次被创建」，此时 `multiBucketConsumer.accept(0)` —— 传 0 而不是真实桶数，注释解释「We calculate the final number of buckets only during the reduce phase. But we still need to trigger bucket consumer from time to time in order to give it a chance to check available memory and break the execution if we are running out」。**内存保护是「按事件触发」而不是「按数量计算」。**

`collectStarTreeBucket` 是 OpenSearch 为 star-tree 加的分支：`bucketOrd < 0` 时用 `-1 - bucketOrd` 还原（负序号编码），否则 `grow`。`StarTreeBucketCollector` 让「预计算的聚合」也能走进同一套桶机制，这是上游没有的。

`BestBucketsDeferringCollector` 是 `BREADTH_FIRST` 的实现。它的 `Entry` 只有三个字段：`LeafReaderContext context`、`PackedLongValues docDeltas`、`PackedLongValues buckets`。也就是「本轮要重放的文档」被编码成「段 + 差分文档号 + 桶序号」两个压缩长数组；`prepareSelectedBuckets` 时只重放被 `LongHash selectedBuckets` 选中的桶对应的文档。**两趟扫的收益来自「第二趟只扫幸存桶的文档」。**

`BestBucketsDeferringCollector` 的方法序列就是一个完整的收集生命周期：`preCollection` → `getLeafCollector`（每段一个）→ `collect(doc, bucket)`（把 doc 与 bucket 记进 builder）→ `postCollection`（收尾）→ `prepareSelectedBuckets`（重放）→ `buildAggregations`。`wrap(...)` 把真正的子聚合包进延迟层，所以子聚合只看到幸存文档。

`DefaultAggregationProcessor.postProcess` 有一段幂等保护：`if (context.queryResult().hasAggs()) return;`，注释「no need to compute the aggs twice, they should be computed on a per context basis」。因为 DFS 阶段可能已经算过，postProcess 不能再算一遍。

`MultiBucketCollector` 负责把多个收集器合成一个：`MultiBucketCollector.wrap(...)` 让一次 `collect` 分发给所有子收集器，避免为每个聚合各扫一遍文档。这是「多聚合共享一次扫描」的关键。

`AggregatorFactories` 是树形结构的描述：`Builder` 里存 `List<AggregationBuilder> aggregationBuilders` 与子工厂列表，构建期实例化成 `Aggregator[]`。`AggregatorBase` 作为基类，`getLeafCollector(ctx)` 返回 `LeafBucketCollector`，`scoreMode()` 决定「要不要算分」（聚合若不需要分数就返回 `ScoreMode.COMPLETE_NO_SCORES`，可以跳过打分）。

`InternalMultiBucketAggregation` 是「有桶的中间结果」的通用基类，`reduce` 的通用逻辑是「把同 key 的桶合并、按桶排序截断」。它的存在让 terms / histogram / range 等不必各写一遍「合并同 key 桶」的循环。

## 关键取舍

**源码事实：** `Aggregator` 的注释「Be careful when adding methods to this class」与 `SetOnce<InternalAggregation> internalAggregation`；`SubAggCollectionMode` 两个枚举值各自的注释（一趟 vs 两趟）；`BucketsAggregator.collectExistingBucket` 的 `multiBucketConsumer.accept(0)` 与那段「trigger bucket consumer from time to time」的解释；`InternalAggregations.reduce` 的注释「pipeline aggregations _are not_ reduced by this method」；`DefaultAggregationProcessor.postProcess` 的 `hasAggs()` 幂等保护；`BestBucketsDeferringCollector.Entry` 的三个字段；`collectStarTreeBucket` 的负序号编码。

**架构推论：** 「桶 = 序号 + 计数数组」是把聚合从「对象模型」压成「数组下标」的经典手法：避免每个文档都创建桶对象，代价是「桶的属性（key、子聚合值）要另存一处」。这也解释了为什么 `docsPerBucket` 之类的数组都是 `bigArrays` 管的堆外内存 —— 桶数可能上百万。

**架构推论：** 归并按「聚合名」分类而不是按树递归，让每类聚合可以独立实现归并（terms 用 LongHash 合并、avg 用 sum/count 合并），但要求「同名聚合的中间结果可交换可结合」。任何不满足结合律的聚合（比如 `cardinality` 的 HLL sketch）只能靠「传递 sketch 而非结果」来实现，这就是它序列化体积大的原因。

**架构推论：** `BREADTH_FIRST` 的两趟扫是「用一次额外扫描换子聚合的计算量」。它只在「父桶远多于最终需要」时划算；若每个文档都进不同的桶，第二趟的开销和第一趟一样大，反而更慢。所以默认仍是 `DEPTH_FIRST`。

**而有一处主核明显更强：** 主核 `engine/db/` 的聚合走执行器算子（`src/query/` 下的计划节点），可以按「算子 + 批次」的方式流水化，且每个算子有确定的输入输出与代价可估；OpenSearch 的聚合是「一次性建全树 + 逐文档喂」，没有代价模型，也没有「选择哪个聚合实现更便宜」的优化器。主核还能把聚合下推到 B-tree / 图遍历，OpenSearch 只能靠 `filter` 聚合改写与 star-tree 预计算。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `search/aggregations/Aggregator.java` | `SubAggCollectionMode` | 一趟 / 两趟收集模式 |
| `search/aggregations/AggregatorBase.java` | `getLeafCollector` | 每段一个叶子收集器 |
| `search/aggregations/AggregatorFactories.java` | `Builder` | 聚合树的构建期描述 |
| `search/aggregations/bucket/BucketsAggregator.java` | `collectBucket` | 桶 = 序号 + 长数组计数 |
| `search/aggregations/bucket/BucketsAggregator.java` | `collectStarTreeBucket` | star-tree 预计算分支 |
| `search/aggregations/bucket/BestBucketsDeferringCollector.java` | `Entry` | 两趟扫的重放编码 |
| `search/aggregations/InternalAggregations.java` | `reduce` | 按名字分组归并 |
| `search/aggregations/InternalAggregations.java` | `topLevelReduce` | pipeline 聚合的最终归并 |
| `search/aggregations/InternalMultiBucketAggregation.java` | `InternalMultiBucketAggregation` | 多桶中间结果的通用基类 |
| `search/aggregations/MultiBucketCollector.java` | `MultiBucketCollector` | 多聚合共享一次扫描 |
| `search/aggregations/AggregationProcessor.java` | `AggregationProcessor` | 收集前后的两钩子 |

## 参考

- [OpenSearch 官方文档：Aggregations](https://docs.opensearch.org/latest/aggregations/)
- [OpenSearch 官方文档：Bucket aggregations 的 collect_mode](https://docs.opensearch.org/latest/aggregations/bucket/terms/)
- [Lucene 的 Collector 接口](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/Collector.html)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的聚合是执行计划里的算子（`src/query/`），可以做下推、可以按批次流水、可以 `EXPLAIN` 看代价；OpenSearch 的聚合是把整棵树建好再逐文档喂，框架只负责「分类归并」，没有代价模型也没有算子替换。主核的聚合结果是行流，OpenSearch 的聚合结果是「中间态对象 + 归并协议」。

对 agent 工程的启示：其一，**把「收集」与「归并」用不同的数据结构表达**（收集期只需序号与计数，归并期才建对象，agent 读代码时能立刻判断「哪个阶段贵」）；其二，**两趟扫要用可压缩的重放编码**（`docDeltas` / `buckets` 两个 `PackedLongValues`，而不是存对象数组）；其三，**幂等保护要写在代码里**（`postProcess` 的 `hasAggs()` 检查，避免 DFS 与 query 阶段各算一遍）；其四，**中间结果必须可交换可结合**（这是分布式归并的前提，agent 设计自定义聚合时要先自问「我的 reduce 满足结合律吗」）；其五，**内存保护按事件触发而不是按数量算**（`multiBucketConsumer.accept(0)` 的思路：在「创建新桶」这个事件上报一次，让上游有机会检查内存，比每文档算一次便宜得多）。
