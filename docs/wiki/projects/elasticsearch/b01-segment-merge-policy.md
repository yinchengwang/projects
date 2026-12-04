---
project: elasticsearch
feature: segment-merge-policy
title: 段合并策略与合并调度
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java
    symbols: [MergePolicyConfig, DEFAULT_MERGE_FACTOR, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_MAX_MERGE_AT_ONCE, tieredMergePolicy, timeBasedMergePolicy]
  - path: server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java
    symbols: [MergeSchedulerConfig, AUTO_THROTTLE_SETTING, MAX_THREAD_COUNT_SETTING, getMaxThreadCount]
  - path: server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java
    symbols: [ElasticsearchConcurrentMergeScheduler, maybeStall, doMerge, beforeMerge]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [maybeFlushAfterMerge, wrapMergePolicy, forceMerge]
  - path: server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java
    symbols: [SizeTrackingOneMerge]
---
## 一句话职责

`MergePolicyConfig` 决定「哪些段该并成一段」，`MergeSchedulerConfig` 与合并调度器决定「用几个线程并、并的时候要不要卡住写入」。

## 机制是什么

一个分片是一个 Lucene 索引，一个 Lucene 索引是一堆段。`MergePolicyConfig` 的类注释把这件事讲成一句：「Segments are immutable up to delete markers. Segments are, periodically, merged into larger segments to keep the index size at bay and expunge deletes.」

这里有两个**互相独立**的策略对象，而不是一个可配置的策略：`tieredMergePolicy`（`TieredMergePolicy`，默认）与 `timeBasedMergePolicy`（`LogByteSizeMergePolicy`，时间序列索引用）。选择逻辑在 `Type` 枚举里：`UNSET` 看 `isTimeBasedIndex` 分流，`TIERED` 恒定走 tiered，`TIME_BASED` 恒定走 time-based。`UNSET` 分支留了一大段注释解释为什么时间序列必须只并相邻段：「it's important that the merge policy only merges adjacent segments, so that segments end up with non-overlapping time ranges if data gets indexed in order」，好处是时间戳范围过滤要么整段命中要么整段不命中，Lucene 处理这种比处理部分命中更高效；代价注释也承认了——flush 大小方差大时合并效率略降，且「允许非相邻合并能更有效地回收删除」。结论是「for time-based data, the benefits of only doing adjacent merging exceed the downsides」。

**两者互不兼容的参数被显式对齐过**。`setSegmentsPerTier` 只对 tiered 生效，注释写「LogByteSizeMergePolicy ignores this parameter, it always tries to have between 1 and merge_factor - 1 segments per tier」；`setMergeFactor` 只对 time-based 生效，注释写「TieredMergePolicy ignores this setting, it configures a number of segments per tier instead, which has different semantics」。也就是说同一个 `index.merge.policy` 设置集被投射到两套语义不同的策略上，**框架选择在赋值点逐个注明谁忽略谁**，而不是抽象出一个统一模型。

默认值都不是 Lucene 默认。`DEFAULT_FLOOR_SEGMENT` 是 16MB、`DEFAULT_MAX_MERGE_AT_ONCE` 是 16、`DEFAULT_MAX_MERGED_SEGMENT` 是 5GB、`DEFAULT_SEGMENTS_PER_TIER` 是 8.0、`DEFAULT_DELETES_PCT_ALLOWED` 是 20.0、`DEFAULT_EXPUNGE_DELETES_ALLOWED` 是 10.0。最值得单列的是 `DEFAULT_MERGE_FACTOR = 32`，注释明说要与 Lucene 的 8 不同：「This default value differs from the Lucene default of 8 in order to account for the fact that Elasticsearch uses LogByteSizeMergePolicy for time-based data」。时间序列场景下段数多一点没关系，因为范围查询能整段跳过。

调度这一侧 `MergeSchedulerConfig` 的类注释说明了职责边界：「The merge scheduler (ConcurrentMergeScheduler) controls the execution of merge operations once they are needed (according to the merge policy).」它的三个设置都是**动态**的：`index.merge.scheduler.max_thread_count`（默认 `Math.max(1, availableProcessors() / 2)`，注释说「works well for a good NVMe SSD」，机械盘应降到 1）、`index.merge.scheduler.max_merge_count`（默认 `max_thread_count + 5`）、`index.merge.scheduler.auto_throttle`（默认 true）。

`auto_throttle` 的注释是这套机制的精华：「An application with a low indexing rate that unluckily suddenly requires a large merge will see that merge aggressively throttled, while an application doing heavy indexing will see the throttle move higher to allow merges to keep up with ongoing indexing.」——**限流速率按最近的合并请求量自适应**，低写入时压得狠、高写入时放开。

## 怎么实现的

配置下发是一串 setter，都在 `MergePolicyConfig` 构造末尾按固定顺序调：`setMergePolicyType` → `setCompoundFormatThreshold` → `setExpungeDeletesAllowed` → `setFloorSegmentSetting` → `setMaxMergesAtOnce` → `setMaxMergedSegment` → `setSegmentsPerTier` → `setMergeFactor` → `setDeletesPctAllowed`，最后打一条 trace 日志把九个参数全列出来。顺序本身不重要，重要的是**每个 setter 内部各自处理「两套策略里谁认这个参数」**。

`setMaxMergedSegment` 有一个专门处理「未设置」的约定：`ByteSizeValue.ZERO` 当占位符，此时 tiered 用 `defaultMaxMergedSegment`（5GB）、time-based 用 `defaultMaxTimeBasedMergedSegment`。后者是 100GB，注释解释为什么放这么高：「Time-based data generally gets rolled over, so there is not much value in enforcing a maximum segment size, which has the side effect of merging fewer segments together than the merge factor, which in-turn increases write amplification. So we set an arbitrarily high roof that serves as a protection that we expect to never hit.」——**同一个「不设上限」在两套策略里要落到两个不同的数**，因为它们对上限的反应不同。

执行侧有两个调度器实现，默认的那个不在本页的 refs 里却在代码里更关键：`ThreadPoolMergeScheduler` 的注释写「This is the default merge scheduler in Elasticsearch」，它把合并任务交给节点级的 `ThreadPoolMergeExecutorService`，由那一个执行器统一限并发；`ElasticsearchConcurrentMergeScheduler` 的注释则写「implementation should only be used to get around unexpected issues with the ThreadPoolMergeScheduler, which is the default one.」——**默认实现与应急实现被明确标注**，后者仍保留完整的追踪能力（「provides tracking on merge times, total and current merges」）。

`ElasticsearchConcurrentMergeScheduler.maybeStall` 是最反直觉的一处：

```java
protected boolean maybeStall(MergeSource mergeSource) {
    // Don't stall here, because we do our own index throttling (in InternalEngine.IndexThrottle) when merges can't keep up
    return true;
}
```

Lucene 的语义是「返回 false 就阻塞写入线程，等合并追上来」。这里恒返回 true 即**永不在调度器层停写**，停写责任被搬到 `InternalEngine` 自己的 `IndexThrottle`（`activateThrottling` / `deactivateThrottling` / `isThrottled`）。搬家的原因不难推：停写决策需要知道「合并积压到了什么程度」，而只有引擎层看得见段数与内存。

合并结束后的善后由 `InternalEngine.maybeFlushAfterMerge` 负责，两条路径：没有 pending merge 且距上次写入超过 `getFlushMergesAfter()`，就在 FLUSH 线程池上跑一次 `flush()` 把大段提交掉；否则若这次合并的字节数超过 `getFlushAfterMergeThresholdSize()`，只置 `shouldPeriodicallyFlushAfterBigMerge = true`，「we could fork a thread and do it right away but we try to minimize forking and piggyback on outside events」——**不新开线程，搭下一次外部事件的便车**。注释还特别警告不能在合并线程上直接 flush，否则会和 `engine#close` 死锁。

`InternalEngine.wrapMergePolicy` 只做一件事：`new OneMergeWrappingMergePolicy(mergePolicy, SizeTrackingOneMerge::new)`。把所有 `OneMerge` 包成 `SizeTrackingOneMerge`，为的是拿到每个合并的真实字节数——`maybeFlushAfterMerge` 里那个阈值比较就靠它。

## 关键取舍

**源码事实：** `MergePolicyConfig` 里 `DEFAULT_MERGE_FACTOR = 32`（注释明说与 Lucene 的 8 不同）、`DEFAULT_SEGMENTS_PER_TIER = 8.0d`、`DEFAULT_MAX_MERGE_AT_ONCE = 16`、`DEFAULT_MAX_MERGED_SEGMENT = ByteSizeValue.of(5, ByteSizeUnit.GB)`、`DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT = ByteSizeValue.of(100, ByteSizeUnit.GB)`。`setSegmentsPerTier` 与 `setMergeFactor` 的注释各自声明对方策略忽略本参数。`MergeSchedulerConfig.MAX_THREAD_COUNT_SETTING` 的默认值是 `Math.max(1, Runtime.getRuntime().availableProcessors() / 2)`，`MAX_MERGE_COUNT_SETTING` 默认 `max_thread_count + 5`，三者全带 `Property.Dynamic` 与 `Property.IndexScope`。`ElasticsearchConcurrentMergeScheduler.maybeStall` 直接 `return true` 并注释指向 `InternalEngine.IndexThrottle`。`InternalEngine.maybeFlushAfterMerge` 有 `shouldPeriodicallyFlushAfterBigMerge.set(true)` 分支并注释「we try to minimize forking and piggyback on outside events」。

**架构推论：** 一个设置集投射到两套语义不同的策略上，是**接受不可统一的现实**：tiered 的 `segments_per_tier` 与 LogByteSize 的 `merge_factor` 不是同一个概念的两个名字，硬抽象只会制造假等价。

**架构推论：** `maybeStall` 恒 true 是把「停写」从调度器层上移到引擎层。理由很实在：调度器只知道「有多少合并排队」，引擎才知道「段数、堆占用、flush 压力」。**决策权要放在信息最全的那一层**。

**架构推论：** 时间序列用相邻合并换「段范围不重叠」，是用**略低的合并效率**换**范围查询的段级跳过**。注释把权衡写在代码里而不是文档里，读代码的人一定会看到。

**架构推论：** `shouldPeriodicallyFlushAfterBigMerge` 这个布尔标记是「把工作推迟到下一次外部事件」的显式表达。**避免新开线程的代价是延迟不确定**，但 flush 本来就不紧急。

**而有一处主核明显更强：** 主核 `engine/db/src/modalities/ft/ft_merge.c` 的合并是 k 路流式游标归并——「内存占用 = O(k) 页 + O(k) 个 posting 缓冲，与段的大小无关」，且对重复 doc_id 直接报 `E_CORRUPT` 而不是挑一条留下。Elasticsearch 这边的合并策略只回答「并谁」，真正的归并由 Lucene 完成、**内存上界不是它自己保证的**；`indices.merge.thread_pool.max_size_factor` 那条注释也承认调它就是为了「lowers peak merge heap usage」，即堆峰值是外部旋钮而非结构保证。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `MergePolicyConfig` | 合并策略的持有与参数下发 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `tieredMergePolicy` / `timeBasedMergePolicy` | 两套并存策略实例 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `DEFAULT_MERGE_FACTOR` / `DEFAULT_SEGMENTS_PER_TIER` / `DEFAULT_MAX_MERGE_AT_ONCE` | 非 Lucene 默认的参数值 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `MergeSchedulerConfig` | 合并并发与自动限流 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `MAX_THREAD_COUNT_SETTING` / `AUTO_THROTTLE_SETTING` / `getMaxThreadCount` | 三个动态设置与读取入口 |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java` | `ElasticsearchConcurrentMergeScheduler` | 应急调度器（默认是 ThreadPoolMergeScheduler） |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java` | `maybeStall` / `beforeMerge` / `doMerge` | 不停写声明与合并前后钩子 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `wrapMergePolicy` / `maybeFlushAfterMerge` / `forceMerge` | 包装 OneMerge 与合并后提交 |
| `server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java` | `SizeTrackingOneMerge` | 记录单次合并字节数 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [合并相关的索引设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-merge.html)
- [Lucene TieredMergePolicy](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/TieredMergePolicy.html)
- [Lucene LogByteSizeMergePolicy](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/LogByteSizeMergePolicy.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的段合并是 `src/modalities/ft/ft_merge.c` 里手写的 k 路归并，Elasticsearch 把「选谁合并」留给策略对象、把「怎么合并」交给 Lucene。两边对同一问题的分工不同，但都有可迁移的纪律。

**其一，策略与执行要分开。** `MergePolicyConfig` 只算「该并哪几个」，`MergeSchedulerConfig` 只算「用几个线程」，`maybeFlushAfterMerge` 只算「什么时候提交」。**agent 的批处理也该拆成「选批次」「定并发」「善后」三段**，混在一起后每个旋钮都调不动。

**其二，参数语义不能硬统一。** `segments_per_tier` 与 `merge_factor` 名字像、语义不同，源码选择在赋值点注明。**agent 的配置合并遇到同名字段时要显式报冲突**，而不是悄悄取一个。

**其三，停写决策放在信息最全处。** `maybeStall` 恒 true，真正的限流在 `InternalEngine.IndexThrottle`。**agent 的节流不该放在网关层**，网关看不见下游 backlog。

**其四，把「大活」挂到外部事件上。** `shouldPeriodicallyFlushAfterBigMerge` 用一个布尔让下一次索引/刷新顺手完成 flush。**agent 的维护任务也可以挂靠**：不必起独立定时器，搭下一次请求的便车。

**而有一处主核明显更强：** 主核合并的内存上界是**结构性的**（流式游标、只 pin 一页），Elasticsearch 的堆峰值靠 `indices.merge.thread_pool.max_size_factor` 这类外部旋钮压。**agent 的长任务处理要优先选「内存上界由结构保证」的写法**，旋钮是兜底不是设计。
