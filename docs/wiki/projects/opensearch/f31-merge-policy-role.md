---
project: opensearch
feature: merge-policy-role
title: MergePolicy 的作用：挑选合并伙伴、控制段数量与写放大，并被层层包装
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java
    symbols: [TieredMergePolicyProvider, OpenSearchTieredMergePolicy, getMergePolicy, DEFAULT_FLOOR_SEGMENT, DEFAULT_MAX_MERGE_AT_ONCE, DEFAULT_MAX_MERGED_SEGMENT, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_DELETES_PCT_ALLOWED]
  - path: server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java
    symbols: [OpenSearchTieredMergePolicy, regularMergePolicy, forcedMergePolicy, findForcedMerges, findForcedDeletesMerges, setMaxMergedSegmentMB]
  - path: server/src/main/java/org/opensearch/index/LogByteSizeMergePolicyProvider.java
    symbols: [LogByteSizeMergePolicyProvider, getMergePolicy, DEFAULT_MERGE_FACTOR, DEFAULT_MIN_MERGE]
  - path: server/src/main/java/org/opensearch/index/MergePolicyProvider.java
    symbols: [MergePolicyProvider, getMergePolicy, INDEX_MERGE_ENABLED]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [IndexSettings, getMergePolicy, IndexMergePolicy, INDEX_MERGE_POLICY, defaultMergePolicyProvider, isPluggableDataFormatEnabled]
  - path: server/src/main/java/org/opensearch/index/shard/OpenSearchMergePolicy.java
    symbols: [OpenSearchMergePolicy, shouldUpgrade, findForcedMerges, setUpgradeInProgress, MAX_CONCURRENT_UPGRADE_MERGES]
  - path: server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java
    symbols: [NativeLuceneIndexWriterFactory, setMergePolicy, RecoverySourcePruneMergePolicy, SoftDeletesRetentionMergePolicy, PrunePostingsMergePolicy]
  - path: server/src/main/java/org/opensearch/index/engine/ShuffleForcedMergePolicy.java
    symbols: [ShuffleForcedMergePolicy, interleaveList, findForcedMerges, SHUFFLE_MERGE_KEY]
  - path: server/src/main/java/org/opensearch/index/CriteriaBasedMergePolicy.java
    symbols: [CriteriaBasedMergePolicy, findMergesInternal, BUCKET_NAME]
  - path: server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java
    symbols: [MergeSchedulerConfig, MAX_THREAD_COUNT_SETTING, MAX_MERGE_COUNT_SETTING, AUTO_THROTTLE_SETTING]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, forceMerge, optimizeLock, shouldPeriodicallyFlushAfterBigMerge, handleMergeException]
---

# MergePolicy 的作用：挑选合并伙伴、控制段数量与写放大，并被层层包装

## 先讲个场景

你向一个索引持续写入文档，refresh 每隔一秒翻出一批新 segment。写一天之后，分片目录里躺着几千个 segment：每个都很小，搜索一个查询要打开几千个 reader、访问几千个倒排表。你查 `index.merge.policy.*` 的设置，看到 `segments_per_tier=10`、`max_merge_at_once=30`、`floor_segment=16mb`、`max_merged_segment=5gb` 这几个数字，文档说它们控制「合并」——但合并到底由谁决定、什么时机触发、挑哪几个段、为什么默认一次最多合 30 个却产出不超过 5gb，这些都不是设置项本身能回答的。

更让人困惑的是，你在源码里搜 `MergePolicy`，找到的不是一个类，而是一长串：`TieredMergePolicyProvider`、`OpenSearchTieredMergePolicy`、`OpenSearchMergePolicy`、`RecoverySourcePruneMergePolicy`、`SoftDeletesRetentionMergePolicy`、`PrunePostingsMergePolicy`、`ShuffleForcedMergePolicy`、`CriteriaBasedMergePolicy`。它们都叫「MergePolicy」，彼此还互相包着。到底哪一个是「挑伙伴」的那个，其余的在干什么？这一页就把它拆开：核心的挑选逻辑交给 Lucene 的 `TieredMergePolicy`，OpenSearch 这一侧负责**配置它、包装它、在特定场景替换它**——「MergePolicy 的作用」在 OpenSearch 里是一组分层协作，而不是单个算法。理解这一点，前面那四个设置项与各色同名类之间的困惑才会真正解开。

## 一句话职责

`MergePolicy` 决定「哪些段该合在一起」以控制段数量与写放大；OpenSearch 通过 `MergePolicyProvider` 选出底层策略（默认 `TieredMergePolicy`），用一批 `FilterMergePolicy` 包装它叠加段升级、软删除保留、postings 裁剪、强制合并洗牌等职责，最终交给 Lucene 的 `IndexWriter` 执行。

## 机制是什么

### 它解决什么：段数量与写放大的两难

段是不可变的，写入产生新段，删除只打标记。若不合并，段数线性增长，查询要扫的 reader 越来越多；若合并太激进，同一个文档被反复重写，写放大飙升、磁盘 IO 被打满。`MergePolicy` 就是这两难之间的决策器：它看当前段集合，按「每层允许多少段」「一次最多合几段」「产出段的最大尺寸」「容忍多少删除比例」算出一个 `MergeSpecification`，告诉 `IndexWriter` 合哪些段。选得少，段数多但写放大低；选得多，段数少但反复重写。默认 `segments_per_tier=10`、`max_merge_at_once=30` 意味着「每层允许十个段，超了就从最接近的十来个里挑一组合并」。

### 挑伙伴的代价函数

`TieredMergePolicyProvider` 的类注释写清了挑选逻辑：先算一个「预算」（index 允许有多少段），超预算时按段大小降序排（按删除比例折算），再找**代价最低**的合并。代价由三件事组合：合并的「偏斜度」（最大段除以最小段）、总合并大小、回收的删除比例——偏斜越小、体积越小、回收删除越多的合并越受青睐。若合并产出的段超过 `max_merged_segment`（默认 5gb），策略就少合几个（最低到一个有删除的段），把尺寸压在预算内。这段逻辑来自 Lucene，`TieredMergePolicyProvider` 只是把 OpenSearch 的设置翻译给它。

### 它不解决什么

**不执行合并**。挑出 `MergeSpecification` 后，真正读旧段写新段的是 Lucene 的 `IndexWriter` 与合并线程；并发上限由 `MergeSchedulerConfig` 管（`max_thread_count`、`max_merge_count`、`auto_throttle`），不是 MergePolicy 的职责。**不决定删除语义**。哪些文档算删除由软删除策略与 `SoftDeletesRetentionMergePolicy` 决定，MergePolicy 只看每段现有多少删除标记。**不做 force merge 的触发**：那由 `InternalEngine.forceMerge` 在 `optimizeLock` 下调用。**不保证段一定合并**：`INDEX_MERGE_ENABLED=false` 时 `getMergePolicy()` 直接返回 `NoMergePolicy.INSTANCE`，策略被整个关掉。

### 上下游是谁

上游是 `IndexSettings.getMergePolicy(boolean isTimeSeriesIndex)`：它读索引级 `INDEX_MERGE_POLICY` 设置（`tiered` / `log_byte_size` / `default`），时序索引还要看节点级 `TIME_SERIES_INDEX_MERGE_POLICY`，最终落到某个 `MergePolicyProvider`。下游是 `NativeLuceneIndexWriterFactory`：它拿到 provider 给的裸策略，套上层层 wrapper，最后 `iwc.setMergePolicy(new OpenSearchMergePolicy(mergePolicy))`。执行侧 `InternalEngine` 通过 `MergeSchedulerConfig` 配的 scheduler 跑合并，完成时用 `handleMergeException` 或 flush 回调处理后果。

<figure class="wiki-viz" data-viz="os-merge-policy-tree" data-kind="tree-ops" data-title="多个小段被 TieredMergePolicy 选中组成一次合并的过程"></figure>

## 数据结构长什么样

### MergePolicyProvider：一个方法的选择器

`MergePolicyProvider` 接口只有一个方法 `MergePolicy getMergePolicy()`，另有一个常量 `INDEX_MERGE_ENABLED = "index.merge.enabled"`。两个实现：`TieredMergePolicyProvider` 与 `LogByteSizeMergePolicyProvider`。前者持有一个 `OpenSearchTieredMergePolicy`，后者持有 `LogByteSizeMergePolicy`。接口存在意义是把「选哪种策略」与「策略怎么用」解耦——`IndexSettings` 只面向接口编程。

### TieredMergePolicyProvider 的默认旋钮

| 常量 | 默认值 | 设置键 | 作用 |
|---|---|---|---|
| `DEFAULT_FLOOR_SEGMENT` | 16MB | `index.merge.policy.floor_segment` | 小于它的段按 floor 大小看待，防止小段长尾 |
| `DEFAULT_MAX_MERGE_AT_ONCE` | 30 | `index.merge.policy.max_merge_at_once` | 普通合并一次最多合几段 |
| `DEFAULT_MAX_MERGED_SEGMENT` | 5GB | `index.merge.policy.max_merged_segment` | 产出段的目标上限（近似） |
| `DEFAULT_SEGMENTS_PER_TIER` | 10.0 | `index.merge.policy.segments_per_tier` | 每层允许段数，越小合得越勤 |
| `DEFAULT_DELETES_PCT_ALLOWED` | 20.0 | `index.merge.policy.deletes_pct_allowed` | 容忍的最大删除比例，范围 5–50 |
| `DEFAULT_EXPUNGE_DELETES_ALLOWED` | 10.0 | `index.merge.policy.expunge_deletes_allowed` | expungeDeletes 时回收阈值 |

这些设置全部是 `Property.Dynamic`（动态可改），`IndexSettings` 构造时把它们注册成 setting updater，例如 `tieredMergePolicyProvider::setSegmentsPerTier`、`::setMaxMergedSegment`。改设置在运行期就生效，不需要重启分片。

### OpenSearchTieredMergePolicy：两套 Tiered 策略

它不是自己实现挑选算法，而是 `extends FilterMergePolicy`，内部持有两个 Lucene `TieredMergePolicy`：`regularMergePolicy`（来自 `in`，正常合并用）与 `forcedMergePolicy`（构造时新建，且 `setMaxMergedSegmentMB(Double.POSITIVE_INFINITY)` 设成无限）。差别在 `findForcedMerges`：强制合并委托给 `forcedMergePolicy`，因此不受 5gb 上限约束；`findForcedDeletesMerges` 委托给 `regularMergePolicy`。setter 大多同时转发给两者，唯独 `setMaxMergedSegmentMB` 只作用于 regular——注释写明「only setter that must NOT delegate to the forced merge policy」。这就是「force merge 能把所有段合成一个巨大段」的实现根源。

### 包装链：一摞 FilterMergePolicy

`NativeLuceneIndexWriterFactory` 的 `setMergePolicy` 前，策略被依次包成：

1. `RecoverySourcePruneMergePolicy`（回收 `_recovery_source`）
2. `SoftDeletesRetentionMergePolicy`（软删除保留查询）
3. `PrunePostingsMergePolicy`（裁剪 `_id` postings）
4. `ShuffleForcedMergePolicy`（可选，强制合并时交错老段与新段）
5. 若开启 merge-on-flush 且有自定义 policy，再套一层
6. 最外层 `new OpenSearchMergePolicy(mergePolicy)`（段版本升级）

每一层都是 `FilterMergePolicy`，只改写自己关心的那一两个 `findMerges` 方法，其余透传。这一摞结构是本页最容易被误读的地方——「MergePolicy」在 OpenSearch 里是一个责任链。

### MergeSchedulerConfig：执行侧的旋钮

`MergeSchedulerConfig` 与 MergePolicy 分工明确：策略决定「合哪些」，调度器决定「几个线程合、IO 多快」。`MAX_THREAD_COUNT_SETTING` 默认 `max(1, min(4, allocatedProcessors/2))`（SSD 友好，机械盘建议降到 1）；`MAX_MERGE_COUNT_SETTING` 默认比线程数多 5；`AUTO_THROTTLE_SETTING` 默认 true，按积压的合并请求数自适应限速；`MAX_FORCE_MERGE_MB_PER_SEC_SETTING` 与集群级对应项控制强制合并速率，默认无限。这些是「写放大如何影响在线查询」的直接旋钮，但不在 MergePolicy 上。

### OpenSearchTieredMergePolicy 为什么用 FilterMergePolicy

`FilterMergePolicy` 是 Lucene 提供的装饰器基类：它持有一个内部策略 `in`，把所有 `findMerges` / `findForcedMerges` / `findForcedDeletesMerges` / `findFullFlushMerges` 默认透传给 `in`，子类只重写自己要改的那几个。`OpenSearchTieredMergePolicy` 正是靠这一点只改 `findForcedMerges`（指向 forced 实例）与 `findForcedDeletesMerges`（指回 regular），其余全部透传——这就是它能「只在强制合并上放开尺寸上限」而不用复制整个挑选算法的原因。理解这个基类，才能理解为什么后面那一摞 wrapper 每个都只写十几行却能改变整体行为。

### 设置项的动态更新路径

`IndexSettings` 构造时把 `TieredMergePolicyProvider` 的七项设置注册成 `SettingUpdater`：`INDEX_MERGE_POLICY_SEGMENTS_PER_TIER_SETTING` 变化时调 `setSegmentsPerTier`，`INDEX_MERGE_POLICY_MAX_MERGED_SEGMENT_SETTING` 变化时调 `setMaxMergedSegment`，依此类推。集群层还有 `ClusterMergeSchedulerConfig` 管理线程数与强制合并速率的默认值，当索引级设置不存在时，`setMaxMergesAtOnceToDefault()` 把 `max_merge_at_once` 恢复成集群传入的 `defaultMaxMergeAtOnce`。这条「索引级覆盖 → 集群默认」的回退链说明同一个设置值可能有两个来源，排查「为什么实际合并参数和我设的不一样」时要先看索引级是否存在覆盖。

<figure class="wiki-viz" data-viz="os-merge-policy-curve" data-kind="curve-plot" data-title="写放大与段数量随 segments_per_tier 变化的关系曲线"></figure>

## 怎么实现的

### 第一步：IndexSettings 选出裸策略

`IndexSettings.getMergePolicy(boolean isTimeSeriesIndex)` 先读索引级 `INDEX_MERGE_POLICY`（`Setting.simpleString`，校验 `IndexMergePolicy::fromString`），按枚举分派：`TIERED` 取 `tieredMergePolicyProvider`，`LOG_BYTE_SIZE` 取 `logByteSizeMergePolicyProvider`；`DEFAULT_POLICY` 分支里，若是时序索引还要读节点级 `TIME_SERIES_INDEX_MERGE_POLICY` 再分派一次，非时序索引直接走 `defaultMergePolicyProvider()`。后者看 `isPluggableDataFormatEnabled()`：可插拔数据格式开启时用 `LogByteSizeMergePolicyProvider`，否则用 `TieredMergePolicyProvider`。所以「默认策略」并非固定——它随索引类型与集群配置变化，这是排障时首先要确认的一点。

### 第二步：NoMergePolicy 一键关闭

`TieredMergePolicyProvider.getMergePolicy()` 返回 `mergesEnabled ? tieredMergePolicy : NoMergePolicy.INSTANCE`。`mergesEnabled` 来自 `INDEX_MERGE_ENABLED`（默认 true），构造时若为 false 会打一条 warn，明说「只应在测试中用，生产会造成严重问题」。这个开关让测试能构造「段永不合并」的场景，但生产误配会导致段数失控、查询变慢。

### 第三步：把设置翻译成 Lucene 参数

构造 `TieredMergePolicyProvider` 时，它把索引设置逐项读出来喂给内部的 `OpenSearchTieredMergePolicy`：`setNoCFSRatio`、`setForceMergeDeletesPctAllowed`（来自 `expunge_deletes_allowed`）、`setFloorSegmentMB`、`setMaxMergeAtOnce`、`setMaxMergedSegmentMB`、`setSegmentsPerTier`、`setDeletesPctAllowed`。注册的动态 setter 让运行期改设置即时生效：`setSegmentsPerTier`、`setMaxMergedSegment`、`setMaxMergesAtOnce`、`setFloorSegmentSetting`、`setExpungeDeletesAllowed`、`setNoCFSRatio`、`setDeletesPctAllowed` 都是直接转发到 wrapper。注意 `defaultMaxMergeAtOnce` 这个字段——当索引级覆盖被移除时，`setMaxMergesAtOnceToDefault()` 把它恢复成集群默认值，实现「索引覆盖 → 集群默认」的回退。

### 第四步：regular 与 forced 的分裂

`OpenSearchTieredMergePolicy` 的两个 `TieredMergePolicy` 实例是理解 force merge 的关键。普通合并 `findMerges` 由 `FilterMergePolicy` 透传给 `in`（即 regular）；强制合并 `findForcedMerges` 被重写为委托 `forcedMergePolicy`；only-expunge-deletes 的 `findForcedDeletesMerges` 委托回 regular。`forcedMergePolicy` 的 `maxMergedSegmentMB` 被设成正无穷，所以 force merge 能产出任意大的段；而 `setMaxMergedSegmentMB` 这个 setter 刻意只改 regular——这与类注释「doesn't respect setMaxMergedSegmentMB on forced merges, but DOES respect it on only_expunge_deletes」完全对应（注释引用 LUCENE-7976）。一个看似重复的字段，把「日常合并限尺寸、强制合并不限」的语义钉死。

### 第五步：包装链逐层叠加

`NativeLuceneIndexWriterFactory` 的 `IndexWriterConfig` 构造段里，`mergePolicy` 从 `engineConfig.getMergePolicy()` 起步，依次被 `RecoverySourcePruneMergePolicy`、`SoftDeletesRetentionMergePolicy`、`PrunePostingsMergePolicy` 包起来。这三者共用 `softDeletesPolicy::getRetentionQuery`，把「保留哪些软删除文档」的查询传进去，让合并时按保留策略决定哪些删除可以真正物理清除。随后若 `opensearch.shuffle_forced_merge` 为真（默认真），再包 `ShuffleForcedMergePolicy`；若开启 merge-on-flush 且有自定义 policy，再叠加一层。最后无条件 `iwc.setMergePolicy(new OpenSearchMergePolicy(mergePolicy))`。这摞 wrapper 的顺序有意义：越靠近 `IndexWriter` 的越先看到 `findMerges` 调用。

### 第六步：段升级包装器

`OpenSearchMergePolicy` 的 `findForcedMerges` 在 `upgradeInProgress` 为真时先做「升级合并」：遍历段，`shouldUpgrade(info)` 判断——若段 Lucene 主版本落后当前就升级，次版本落后且不是「只升级古老段」模式也升级。符合条件的段被包成单段 `OneMerge` 加入 spec（注释指出这是把旧的 payload 版本迁到 numeric docvalues），凑够 `MAX_CONCURRENT_UPGRADE_MERGES`（5）就返回让 IndexWriter 级联调用。升级完成后 `upgradeInProgress=false`，再 fall through 给 delegate 处理剩余段数。触发点在 `InternalEngine.forceMerge`：拿 `optimizeLock` 后调 `mp.setUpgradeInProgress(true, upgradeOnlyAncientSegments)`，并在 finally 里 reset——注释说明这是唯一调 forceMerge 的地方、单线程、且 `ConcurrentMergeScheduler` 会同步 `findForcedMerges`，所以用一个实例变量传递升级意图是安全的。

### 第七步：强制合并的洗牌

`ShuffleForcedMergePolicy` 只重写 `findForcedMerges` 与 `findForcedDeletesMerges`，拿到 delegate 的 spec 后用 `wrap` 处理每个 `OneMerge`：`interleaveList` 先把段按名字排序（老段在前），再用双指针从两端往中间取，小的放前面，把最老与最新的段交错在一起。这让时序索引（老文档在前）强制合并后，最新文档也能被高效检索。`setMergeInfo` 时给新段加 `SHUFFLE_MERGE_KEY` 诊断标记，便于识别交错段。注意它只影响强制合并，普通合并完全不受影响。

### 第八步：上下文感知索引按桶分组

`CriteriaBasedMergePolicy.findMergesInternal` 面向 context-aware 索引：它按段的 `CriteriaBasedCodec.BUCKET_NAME` 属性把段分组，只对每组内 `segments.size() > 1` 的组调用 delegate 的 `mergeFinderFunction`，把各组 spec 合并起来。这保证「不同桶的段永不互相合并」——合并只在同桶内进行。它同样重写了 `findMerges`、`findForcedMerges`、`findForcedDeletesMerges`、`findFullFlushMerges`，全部走同一套分组逻辑。这是 MergePolicy 与 codec 属性协作的例子：策略本身不知道桶是什么，只读段上的一个 attribute。

### 第九步：LogByteSize 分支

`LogByteSizeMergePolicyProvider` 是另一条路，用 Lucene `LogByteSizeMergePolicy`。默认 `DEFAULT_MERGE_FACTOR=10`、`DEFAULT_MIN_MERGE=16MB`、`DEFAULT_MAX_MERGED_SEGMENT=5GB`，还有 force merge 专用上限。`LogByteSizeMergePolicyProvider` 的类注释指出它在时序索引上的优势：与 Tiered 相邻段时间戳范围重叠相比，按大小分层的合并能让同时间段文档更集中。它的存在解释了为什么 `IndexMergePolicy` 枚举里有 `log_byte_size` 选项，以及为什么可插拔数据格式默认走这条。

### 第十步：合并的后果如何回流到引擎

合并完成或失败会回到 `InternalEngine` 的 merge callback。`handleMergeException` 把异常交给 `failEngine(MERGE_FAILED, new MergePolicy.MergeException(exc))`——合并失败被视为引擎级故障，且刻意切到另一个线程执行，避免异常被 merge 线程调用栈里的 catch 吞掉。成功合并若 `merge.getTotalBytesSize()` 超过 `getFlushAfterMergeThresholdSize()`，就置 `shouldPeriodicallyFlushAfterBigMerge=true`，下一次变更触发一次 flush 回收合并临时占用的磁盘；若没有 pending merge 且需要合并后 flush，则直接在 FLUSH 线程池里 `flush()`。这说明 MergePolicy 的选择会通过「合并产出的字节数」影响 flush 时机——策略与持久化路径在这里交汇。

<figure class="wiki-viz" data-viz="os-merge-policy-select-flow" data-kind="flow-chart" data-title="合并策略从选 provider 到挑伙伴再到包装的分支"></figure>

## 一次操作里数据怎么变

看一次「默认 tiered 索引、段数越过预算触发普通合并」的演变：

| 步 | 动作 | 段集合 | 谁在决策 |
|---|---|---|---|
| 0 | 持续 refresh | 12 个段，每层预算 10 | `IndexWriter` 记录段 |
| 1 | `findMerges` 被调用 | 12 个段 | 包装链最外层 `OpenSearchMergePolicy` 透传 |
| 2 | 逐层包装处理 | 软删除保留、postings 裁剪应用于候选段 | `PrunePostingsMergePolicy` 等 |
| 3 | regular 策略挑伙伴 | 选出约 10 个相近段 | Lucene `TieredMergePolicy` 代价函数 |
| 4 | 生成 `MergeSpecification` | 待合段被标记 merging | `OpenSearchTieredMergePolicy` |
| 5 | 合并线程执行 | 旧段被读，新段写入 | `IndexWriter` + `MergeSchedulerConfig` 线程 |
| 6 | 完成提交 | 段数降到预算内、删除文档被回收 | atomic 切换段集合 |
| 7 | 若合并字节数超阈值 | `shouldPeriodicallyFlushAfterBigMerge=true` | `InternalEngine` merge callback |

关键在于第 1–3 步是**责任链而非单点**：`findMerges` 从最外层 wrapper 进入，每层改写一点，最后落到 Lucene 的代价函数。第 6 步的段集合切换是原子的——搜索看到的要么是合并前要么是合并后，不会出现半合并状态。第 7 步把「合并了多少字节」变成下一次 flush 的触发信号，这是写放大与持久化之间的隐性耦合。

### 一次 force merge 与普通合并的分叉

同样 12 个段，若调用 force merge 到 1 段：走 `InternalEngine.forceMerge`，拿 `optimizeLock`、可能置 `setUpgradeInProgress`、`documentIndexWriter.forceMerge(1, true)`。`findForcedMerges` 被 `OpenSearchTieredMergePolicy` 委托给 `forcedMergePolicy`（无 5gb 上限），又被 `ShuffleForcedMergePolicy` 交错老新段，又被 `OpenSearchMergePolicy` 先做段升级。产出的是一个可能远超 5gb 的大段，这正是普通合并永远不会做的事——两条路径共用一套 wrapper 骨架，但委托目标与参数完全不同。

### 一次只扩容段的分层选择

再看一次「段大小差异很大」的挑选。假设当前段是 2mb、3mb、16mb、100mb、4gb 五档，每层预算 10。小于 `floor_segment`（16mb）的段被按 floor 大小看待，所以 2mb、3mb、16mb 三档被视作同层、可互相合；100mb 与 4gb 各自成层。策略不会把 4gb 段和 2mb 段撮合——那样偏斜度极高、代价函数不划算。它倾向在同层内挑大小接近的段合并：三个「floor 档」小段合成一个大段，既减少段数又不制造巨段。这就是「按大小分层」的实践含义——`segments_per_tier` 管的是每层的段数预算，而不是全索引段数。

### 一次改设置的连锁反应

运维把 `segments_per_tier` 从 10 调到 5：`SettingUpdater` 即时调 `setSegmentsPerTier(5)`，wrapper 内的 regular 策略预算收紧。下一次 `findMerges` 时，原本 12 段尚在预算内的索引现在超了（每层只容 5），策略会挑更多合并——段数下降更快，但同一批文档被重写得更频繁，写放大上升。若同时开着 `auto_throttle`，`MergeSchedulerConfig` 会感知合并请求积压、自动抬高 IO 限速，避免这批突发合并把在线查询拖慢。三个设置分属策略与调度器，但一次调参会通过「超预算 → 挑更多 → 积压 → 限速」的链条贯穿整个写入路径——这是调参时容易忽略的连带效应。

## 关键取舍

**Tiered 而非单一策略。** 默认选 tiered 是因为它在段数量与写放大之间平衡得好，且能合非相邻段、不级联过度合并。代价是时序索引上相邻段时间戳重叠，范围查询可能扫更多段——这正是保留 `log_byte_size` 分支的原因。

**包装而非重写。** OpenSearch 不重写 Lucene 的挑选算法，而是用一串 `FilterMergePolicy` 叠加职责。好处是跟随 Lucene 升级、改动局部；代价是「一次 findMerges 调用穿过五六个类」，读代码必须顺链才能知道最终行为。

**forced 与 regular 分裂。** 用两个 `TieredMergePolicy` 实例区分日常与强制合并，换来「force merge 不受 5gb 限制」的明确语义；代价是两个实例的配置必须同步（`setMaxMergedSegmentMB` 除外），漏同步某个 setter 就会埋下不一致。

**升级靠实例变量传递。** `setUpgradeInProgress` 用一个 volatile 布尔影响「下一次」force merge，而非参数传入。注释承认这有点 hackish，但因为有唯一调用点、单线程 optimize、`ConcurrentMergeScheduler` 同步三重保障而可接受——这是用约束换接口简洁。

## 边界与常见误解

- **以为 MergePolicy 负责执行合并，其实它只挑 `MergeSpecification`**：真正读旧段写新段的是 Lucene `IndexWriter`，并发与限速在 `MergeSchedulerConfig`，两者职责分离。
- **以为默认只有一个 MergePolicy 类，其实是一摞 `FilterMergePolicy`**：`OpenSearchTieredMergePolicy`、`PrunePostingsMergePolicy`、`ShuffleForcedMergePolicy`、`OpenSearchMergePolicy` 等层层包装，「挑伙伴」只是其中 Lucene tiered 那一环。
- **以为 force merge 也受 `max_merged_segment=5gb` 限制，其实不受**：`findForcedMerges` 委托给 `forcedMergePolicy`，它的 `maxMergedSegmentMB` 是正无穷；5gb 只约束普通合并。
- **以为 `segments_per_tier` 越小越好，其实它直接放大写放大**：越小合得越勤，段少但文档被反复重写；这是查询性能与写入成本之间的旋钮，不是「越优越好」。
- **以为 `INDEX_MERGE_ENABLED=false` 只是放慢合并，其实完全关闭**：`getMergePolicy()` 返回 `NoMergePolicy.INSTANCE`，段永不合并，源码 warn 明说生产误配会造成严重问题。
- **以为 `setMaxMergedSegmentMB` 会同步到 forced 策略，其实刻意不会**：注释标明它是唯一不转发的 setter，否则 force merge 就合不出大段了。
- **以为合并失败只影响这一组合并，其实会 failEngine**：`handleMergeException` 把 `MergePolicy.MergeException` 交给 `failEngine(MERGE_FAILED, ...)`，合并故障被视为分片级故障。
- **以为 `findMerges` 只调用一次策略方法，其实穿过整条包装链**：从最外层 `OpenSearchMergePolicy` 进入，经 shuffle、prune 等多层 `FilterMergePolicy` 逐层改写，最后才落到 Lucene tiered 的代价函数；任一层都可能改变候选段或 spec。
- **以为普通合并与 force merge 只是目标段数不同，其实委托目标也不同**：前者走 regular（5gb 上限、不洗牌），后者走 forced（无上限、洗牌、先做版本升级），共用骨架但行为分叉在 `findForcedMerges` 这一层。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java` | `TieredMergePolicyProvider` | 默认策略与全部设置默认值、动态 setter |
| `server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java` | `regularMergePolicy` / `forcedMergePolicy` | 普通与强制合并两套策略的分裂 |
| `server/src/main/java/org/opensearch/index/MergePolicyProvider.java` | `MergePolicyProvider` | 选择策略的单方法接口与 `INDEX_MERGE_ENABLED` |
| `server/src/main/java/org/opensearch/index/IndexSettings.java` | `getMergePolicy` / `IndexMergePolicy` | 按索引/节点设置选 provider 的分派 |
| `server/src/main/java/org/opensearch/index/LogByteSizeMergePolicyProvider.java` | `LogByteSizeMergePolicyProvider` | 时序索引的按大小合并分支 |
| `server/src/main/java/org/opensearch/index/shard/OpenSearchMergePolicy.java` | `shouldUpgrade` / `setUpgradeInProgress` | force merge 时的段版本升级 |
| `server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java` | `setMergePolicy` | 包装链组装并交给 IndexWriter |
| `server/src/main/java/org/opensearch/index/engine/ShuffleForcedMergePolicy.java` | `interleaveList` | 强制合并时交错老新段 |
| `server/src/main/java/org/opensearch/index/CriteriaBasedMergePolicy.java` | `findMergesInternal` | context-aware 索引按桶分组 |
| `server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java` | `MAX_THREAD_COUNT_SETTING` | 合并并发与限速旋钮（执行侧） |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `forceMerge` / `handleMergeException` | 强制合并触发与合并失败判引擎故障 |

## 参考

- [OpenSearch 官方仓库：TieredMergePolicyProvider](https://github.com/opensearch-project/OpenSearch)：默认合并策略与全部可调设置的原始定义。
- [Apache Lucene：TieredMergePolicy](https://lucene.apache.org/core/current/core/org/apache/lucene/index/TieredMergePolicy.html)：挑选合并伙伴的代价函数与分层算法。
- [OpenSearch 文档：Index merge settings](https://opensearch.org/docs/latest/index-settings/)：`segments_per_tier`、`max_merged_segment` 等设置的调优说明。
- [OpenSearch 文档：Force Merge API](https://opensearch.org/docs/latest/indices/apis/forcemerge/)：强制合并的用途与只读索引优化场景。

## 与主核 / AI 的关系

主核的 LSM 式存储同样要在「段数量」与「写放大」之间调参，但常把 compaction 策略做成单一可替换组件。这一页的启示是：当一个机制被多重职责叠加时，用责任链式的 `FilterMergePolicy` 比写一个大而全的策略更易维护——每层只改自己关心的一两个方法，跟随上游（Lucene）升级。代价是行为分散在多个类里，理解一次 `findMerges` 必须顺链读完。给 agent 设计这类「可叠加策略」时，要明确每层的边界与顺序，并为「普通路径 vs 强制路径」这类分叉留出明确的分派点（这里用两个策略实例），否则包装越多越难推断最终行为。
