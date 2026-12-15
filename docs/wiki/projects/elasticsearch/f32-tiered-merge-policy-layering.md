---
project: elasticsearch
feature: tiered-merge-policy-layering
title: TieredMergePolicy 分层：按段大小分层的参数投射与包装链
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java
    symbols: [MergePolicyConfig, TieredMergePolicy, Type, UNSET, TIERED, getMergePolicy, setSegmentsPerTier, setFloorSegmentSetting, setMaxMergedSegment, setMaxMergesAtOnce, setDeletesPctAllowed, setExpungeDeletesAllowed, setCompoundFormatThreshold, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_FLOOR_SEGMENT, DEFAULT_MAX_MERGED_SEGMENT, DEFAULT_MAX_MERGE_AT_ONCE, DEFAULT_DELETES_PCT_ALLOWED, DEFAULT_EXPUNGE_DELETES_ALLOWED, INDEX_MERGE_POLICY_SEGMENTS_PER_TIER_SETTING, INDEX_MERGE_POLICY_FLOOR_SEGMENT_SETTING]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, getIndexWriterConfig, wrapMergePolicy, OneMergeWrappingMergePolicy, ShuffleForcedMergePolicy, PruningMergePolicy, SHUFFLE_FORCE_MERGE]
  - path: server/src/main/java/org/elasticsearch/index/engine/ShuffleForcedMergePolicy.java
    symbols: [ShuffleForcedMergePolicy, findForcedMerges, findForcedDeletesMerges, interleaveList, isInterleavedSegment, SHUFFLE_MERGE_KEY, wrapForMerge, setMergeInfo]
  - path: server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java
    symbols: [SizeTrackingOneMerge]
  - path: server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java
    symbols: [ThreadPoolMergeScheduler, SizeTrackingOneMerge]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, addSettingsUpdateConsumer, setFloorSegmentSetting, setSegmentsPerTier, setMaxMergesAtOnce, setMaxMergedSegment]
---

# TieredMergePolicy 分层：按段大小分层的参数投射与包装链

## 先讲个场景

开一个不停写入的索引，几分钟后 `_cat/segments` 里会看到几十个大小不一的小段；再过一阵，段数量不会无限增长，而是围绕某个数量级上下波动，大段的体积也停在一个上限附近。这种"段不会太多也不会太大"的稳定形态不是自然发生的，而是 `TieredMergePolicy` 加一组阈值共同约束出来的结果。ES 这一侧所做的事情很具体：把一个 `TieredMergePolicy` 实例作为常驻对象持有，把 `segments_per_tier`、`floor_segment`、`max_merged_segment`、`max_merge_at_once` 这些索引设置逐条投射进去，再在引擎把它交给 IndexWriter 之前套上软删除裁剪、强制合并打散与大小跟踪几层包装。理解这一页，关键是认清一条边界：段的"分层选择算法"实现在 Lucene 依赖里，本仓的子树只包含 ES 如何配置它、如何在它外面加装饰器、以及这些参数各自意味着什么——把这些 ES 侧事实讲透，比臆测依赖库内部的打分公式更有价值。对使用者，这套机制的可见面是 `_cat/segments` 的段大小分布、`_stats` 的合并计数，以及 `index.merge.policy.*` 那组动态可改的设置。

<figure class="wiki-viz" data-viz="es-tmp-tier-tree" data-kind="tree-ops" data-title="段按大小分层的结构"></figure>

## 一句话职责

TieredMergePolicy 分层的职责是：用每层段数、地板大小、单段上限与单次合并上限四个旋钮，把索引的段集合约束在"数量可控、大小有界"的形态，并在 ES 侧叠加软删除裁剪与强制合并打散，使分层合并同时承担空间回收与时间局部性打散。

## 机制是什么

### 一个常驻实例与四个主旋钮

`MergePolicyConfig` 在字段声明处就创建 `private final TieredMergePolicy tieredMergePolicy = new TieredMergePolicy()`。它不是每次建引擎新建的临时对象，而是随配置对象存活的常驻实例。四个主旋钮各有专属 setter：`setSegmentsPerTier(double)` 调 `tieredMergePolicy.setSegmentsPerTier`，`setFloorSegmentSetting(ByteSizeValue)` 调 `setFloorSegmentMB`，`setMaxMergedSegment(ByteSizeValue)` 调 `setMaxMergedSegmentMB`，`setMaxMergesAtOnce(int)` 调 `setMaxMergeAtOnce`。加上 `setDeletesPctAllowed` 与 `setExpungeDeletesAllowed`，一共六个 setter 把设置值投射到同一个实例。这条投射链很短——从 `IndexSettings.getValue(setting)` 到 setter 再到 Lucene 对象的字段——没有任何中间计算，说明 ES 有意把"分层怎么算"完全留给 Lucene，自己只负责参数装配。

### 每层段数：8.0 的平衡点

`DEFAULT_SEGMENTS_PER_TIER = 8.0d` 是普通索引每层允许的段数，`INDEX_MERGE_POLICY_SEGMENTS_PER_TIER_SETTING` 的下界是 2.0，低于此值会被 setting 校验拒绝。注释在 `setSegmentsPerTier` 旁专门补了一句：`LogByteSizeMergePolicy` 忽略这个参数，它总维持每层 1 到 merge_factor-1 个段。这句话是理解"分层"与"相邻合并"两种策略差异的关键——分层策略用每层段数直接控制合并触发密度，相邻策略用 merge_factor 间接控制。把阈值调低会让合并更频繁、段数更少、查询更快，但写放大上升；调高则相反。这个旋钮因此是"段少 vs 写放大"最直接的调节杆。

### 地板大小：16MB

`DEFAULT_FLOOR_SEGMENT = ByteSizeValue.of(16, ByteSizeUnit.MB)`，`setFloorSegmentSetting` 把它转成 MB 分数传给 `tieredMergePolicy.setFloorSegmentMB`。地板的作用是给分层计算一个最小尺度：小于 16MB 的段在分层比较时按 16MB 对待。没有这个地板，一批刚 refresh 出来的极小段会各自落在很低的层，层数被撑得很深、合并计划碎片化。地板把极小段"抬"到同一层，让它们能被成组并掉。注意 `LogByteSizeMergePolicy` 对同一设置走的是 `setMinMergeMB`——同一个 setting，两家策略用不同名字的入口接收，这是配置层刻意保留的语义差异。

### 单段上限：5GB 与 100GB 的分野

`DEFAULT_MAX_MERGED_SEGMENT = 5GB`，`DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT = 100GB`。`setMaxMergedSegment` 里用 0 字节作"未设置"的占位：为 0 时给 tiered 灌 5GB、给 time-based 灌 100GB；非 0 时两家都用显式值。注释解释了 100GB 的理由：时间序列索引一般会 rollover，强制单段上限意义不大，设一个"期望永远碰不到"的高屋顶只是防御性保护。上限控制的是写放大的天花板——段越大，合并一次要重写的数据越多，更新任意一条文档都要重写整个大段。5GB 把这条成本曲线截在可接受的范围内。

### 单次合并上限：16 段

`DEFAULT_MAX_MERGE_AT_ONCE = 16`，下界 2。`setMaxMergesAtOnce` 只传给 tiered；注释说 `LogByteSizeMergePolicy` 忽略它、永远按 merge_factor 个一组并。这个旋钮控制单次合并最多挑多少段：调高会让一次合并吞掉更多段、段数下降更快，但单次写入量更大、对磁盘与堆内存冲击更集中；调低则把每次合并的规模压小，代价是段数下降慢。它与每层段数是两个独立维度——一个管"何时触发"，一个管"一次吃多少"。

### 删除比例：20% 与 10% 两档

`DEFAULT_DELETES_PCT_ALLOWED = 20.0` 经 `setDeletesPctAllowed` 传给 `tieredMergePolicy.setDeletesPctAllowed`，`DEFAULT_EXPUNGE_DELETES_ALLOWED = 10d` 经 `setExpungeDeletesAllowed` 传给 `setForceMergeDeletesPctAllowed`。前者是普通后台合并判断"删除够多值得回收"的门槛，后者服务于强删（`_forcemerge` 一类）场景。注释明确 `LogByteSizeMergePolicy` 没有对应选项。软删除文档在标记后仍占空间，只有包含它的段参与合并才被物理移除——删除比例门槛决定"什么时候值得为回收付出重写成本"。这与 `PruningMergePolicy` 的裁剪动作形成配合：一个决定是否并，一个在并的时候丢什么。

### 动态更新：设置如何流到策略

`IndexSettings` 用一组 `scopedSettings.addSettingsUpdateConsumer(...)` 把设置绑定到配置对象的 setter：`INDEX_MERGE_POLICY_FLOOR_SEGMENT_SETTING → setFloorSegmentSetting`、`MAX_MERGE_AT_ONCE → setMaxMergesAtOnce`、`MAX_MERGED_SEGMENT → setMaxMergedSegment`、`SEGMENTS_PER_TIER → setSegmentsPerTier`、`MERGE_FACTOR → setMergeFactor` 等。这些设置都带 `Property.Dynamic`，意味着可在索引运行时修改并立即调用 setter 更新策略实例。注意一个边界：策略实例本身被更新，但已经交给 IndexWriter 的配置不会自动重设——动态性体现在策略对象上，是否影响正在运行的写入器取决于 Lucene 何时重新读取策略。这是使用动态设置时容易被忽略的一点。

### 分层之外的两层装饰

基础策略决定"并哪些段"，ES 在外面叠加的两层装饰决定"并的时候发生什么"。`ShuffleForcedMergePolicy` 只覆写 `findForcedMerges` 与 `findForcedDeletesMerges`——即只作用于强制合并，不碰普通后台合并；它的 `interleaveList` 先把段按名字排序（老段在前），再用双指针从两端交替取段，且每对里把较小的放前面。`SizeTrackingOneMerge` 把每次合并包成带大小跟踪的 `OneMerge`，`ThreadPoolMergeScheduler` 在合并提交时（持有 IndexWriter 锁）读取跟踪到的大小。前者为时间序列强制合并打散时间局部性，后者为合并规模统计与限流提供数据——两者都不改变分层选择逻辑，却让分层合并的输出带上 ES 需要的附加属性。

## 数据结构长什么样

### TieredMergePolicy 实例与它的邻居

`MergePolicyConfig` 的字段表里，`tieredMergePolicy` 与 `timeBasedMergePolicy` 并列，前者服务通用索引、后者服务时间序列。两者都带 `volatile Type mergePolicyType` 与 `mergesEnabled` 总开关。这种"两实例 + 一个选择器"的布局让策略切换只是换一个引用，不必重建配置对象；也让动态更新 setter 时两份实例各自保留自己的参数状态——同一个 setting 改一次，只有对该策略生效的 setter 会改变它的行为。

### 四个数字的维度

`8.0`（每层段数）、`16MB`（地板）、`5GB`（上限）、`16`（单次上限）分别对应四个不同维度：触发密度、最小尺度、最大尺度、单次批量。把它们想象成一个二维网格的两个轴更贴切——"层"由大小决定（地板与上限界定范围），"每层多少段"由 segments_per_tier 决定（单次上限界定批量）。下方矩阵图把每个设置、默认常量、作用策略与忽略方并列，便于对照。

<figure class="wiki-viz" data-viz="es-tmp-tier-matrix" data-kind="matrix-grid" data-title="段大小与所属层的映射"></figure>

### CompoundFileThreshold 的两种模式

`setCompoundFormatThreshold` 同时配给 tiered 与 time-based 两家。`CompoundFileThreshold` 内部二选一：`noCFSRatio`（比率）或 `noCFSSize`（字节大小）。比率模式调 `setNoCFSRatio(ratio)` 并把 max CFS size 设为无穷；字节模式调 `setNoCFSRatio(1.0)` 配具体上限。`parseCompoundFormat` 接受布尔、`[0,1]` 比率与非负字节大小三种写法。当合并产生的新段小于阈值时，Lucene 会把它打包成复合文件——阈值与分层合并相互耦合：段被合并得越大，越可能超过阈值而保持裸文件，文件句柄数随之变化。

### 包装链的嵌套顺序

`InternalEngine.getIndexWriterConfig()` 里的顺序是：基础策略 → `PruningMergePolicy`（参数含 recovery source 字段、保留查询 supplier、是否 TSDB、是否裁 seqno）→ 内层 `SoftDeletesRetentionMergePolicy`（套在 `PrunePostingsMergePolicy` 外）→ 若 `SHUFFLE_FORCE_MERGE` 为真再套 `ShuffleForcedMergePolicy` → 最后 `wrapMergePolicy` 套 `OneMergeWrappingMergePolicy(mergePolicy, SizeTrackingOneMerge::new)`。每层实现同一个 `MergePolicy` 接口，IndexWriter 只见最外层。这个顺序保证了：任何一次合并——无论由基础策略的普通合并还是强制合并触发——都会经过软删除裁剪与大小跟踪，而强制合并额外获得打散处理。

### ShuffleForcedMergePolicy 的诊断标记

`SHUFFLE_MERGE_KEY = "es.shuffle_merge"` 是一个 diagnostics key。`wrap` 生成的每个 `OneMerge` 覆写 `setMergeInfo`，在 `info.info.addDiagnostics(Map.of(SHUFFLE_MERGE_KEY, ""))` 里打标；`isInterleavedSegment(LeafReader)` 通过检查段诊断里是否含这个 key 来判断一个段是否曾被打散合并。这个标记让"这个段是被 shuffle 过的"成为可查询的元数据，而不是只活在日志里。

### SizeTrackingOneMerge 的捕获时机

`SizeTrackingOneMerge extends MergePolicy.OneMerge`，构造时接收被包装的 `OneMerge`。`ThreadPoolMergeScheduler` 的注释写明：合并段的大小在合并提交时、持有 IndexWriter 锁的情况下被 `SizeTrackingOneMerge` 捕获；若当前合并不是 `SizeTrackingOneMerge` 实例，它会断言失败并提示 "merges must be wrapped in a SizeTrackingOneMerge (see InternalEngine#wrapMergePolicy)"。这条断言把"所有合并都必须经过 ES 包装"从约定升级为运行时不变量。

<figure class="wiki-viz" data-viz="es-tmp-tier-curve" data-kind="curve-plot" data-title="层数、段大小与写放大的关系"></figure>

## 怎么实现的

### 第一步：实例创建与默认值

`MergePolicyConfig` 的字段初始化器创建 `new TieredMergePolicy()`；构造函数里 `DEFAULT_MAX_MERGED_SEGMENT_SETTING.get(nodeSettings)` 与 `DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT_SETTING.get(nodeSettings)` 分别读出两家默认最大段大小存进字段。其余默认值以常量形式定义在类里，经各自 `Setting` 对象注册。`new TieredMergePolicy()` 不带参数——所有调参都发生在后续的 setter 调用里，这保证了策略实例只有一个构造入口，配置状态可被完整追踪。

### 第二步：设置读取与投射

构造函数依次 `indexSettings.getValue(...)` 取出 `floorSegment`、`maxMergeAtOnce`、`maxMergedSegment`、`segmentsPerTier`、`mergeFactor`、`deletesPctAllowed`、`forceMergeDeletesPctAllowed`，再依次调七个 setter。每个 setter 都是一行式投射，例如 `setSegmentsPerTier` 只做 `tieredMergePolicy.setSegmentsPerTier(segmentsPerTier)`，`setFloorSegmentSetting` 只做 `tieredMergePolicy.setFloorSegmentMB(...)`。这种"一行一策略"的写法让"哪个设置影响哪家策略"一眼可读，也把 ES 的职责严格限定在搬运参数上。

### 第三步：策略选择与总开关

`Type.UNSET` 是默认策略类型：它按 `isTimeBasedIndex` 分流，时间序列选 `timeBasedMergePolicy`、其余选 `tieredMergePolicy`；`TIERED` 与 `TIME_BASED` 则无条件返回各自实例。`getMergePolicy(boolean isTimeBasedIndex)` 先检查 `mergesEnabled`，为 false 返回 `NoMergePolicy.INSTANCE`。这个短路让"彻底关闭合并"成为独立于策略选择的开关——即使是调试用的禁用合并，也不必新建一个策略对象。

### 第四步：动态更新的消费链

`IndexSettings` 里每个相关 setting 都注册了 `addSettingsUpdateConsumer`，把 setter 方法引用直接传进去。当设置被动态修改，消费链直接调用 `MergePolicyConfig.setSegmentsPerTier(...)` 等，更新常驻实例上的参数。这里没有重建策略实例，也没有通知引擎——是否生效取决于 Lucene 何时重读策略字段。把 setter 方法引用注册为回调，比写一个分发 switch 更少出错，也让"新增一个合并设置"的改动局限在设置声明与 consumer 注册两处。

### 第五步：引擎侧的包装顺序

`getIndexWriterConfig()` 先 `config().getMergePolicy()` 拿到基础策略，设好软删除字段，再套 `PruningMergePolicy`（带保留查询 supplier 与 TSDB 判断），内层 `SoftDeletesRetentionMergePolicy` 包着 `PrunePostingsMergePolicy`，根据 `SHUFFLE_FORCE_MERGE`（系统属性 `es.shuffle_forced_merge`，默认 true）决定是否套 `ShuffleForcedMergePolicy`，最后 `iwc.setMergePolicy(wrapMergePolicy(mergePolicy))` 套最外层大小跟踪。注释说明 shuffle 虽然主要对时间序列有用，但其他索引几乎没有开销，所以不加索引级开关——这是"默认开启、逃生舱用系统属性"的取舍。

### 第六步：强制合并的打散算法

`ShuffleForcedMergePolicy` 继承 `FilterMergePolicy`，只覆写 `findForcedMerges` 与 `findForcedDeletesMerges`，两者都把内层返回的 `MergeSpecification` 交给 `wrap`。`wrap` 遍历每个 `OneMerge`，用 `interleaveList` 处理它的 segments：先 `Collections.sort(infos, Comparator.comparing(a -> a.info.name))` 按段名排序（老段在前），再用 `left`/`right` 双指针从两端交替取，每对里把 `sizeInBytes` 较小的放前面。这样新老段被交织在同一批合并里，时间序列索引强制合并后仍能高效找到最近文档。`wrapForMerge` 被覆写为透传原始 reader 包装，保证打散不改变 Lucene 的合并读取语义。

### 第七步：大小跟踪与提交断言

最外层 `OneMergeWrappingMergePolicy` 把每次合并包成 `SizeTrackingOneMerge`。`ThreadPoolMergeScheduler` 在 `maybeStall` 相关的提交路径上检查 `currentMerge instanceof SizeTrackingOneMerge`，若不是就断言失败并提示包装链缺失；是则读取合并段大小，用于限流决策与合并统计。把断言放在调度器里，等于给"所有合并都经过 ES 包装"这条不变量加了一道运行时校验——任何绕过 `wrapMergePolicy` 的新路径都会在测试或开发环境立刻暴露。

### 第八步：复合文件与分层的耦合

`CompoundFileThreshold.configure` 在两家策略上设置 CFS 参数。合并完成产生新段后，Lucene 依据这些参数判断要不要把小段打包成复合文件。对分层策略而言，段大小直接决定 CFS 决策——地板之下的极小段几乎总会进复合文件，超过上限的大段则以裸文件存在。ES 通过同一份 `index.compound_format` 设置同时控制两家策略，不需要为每个策略单独配置——这是配置层统一暴露异构参数的又一例。

## 一次操作里数据怎么变

跟踪一批小段从生成到分层合并后的形态。

| 步 | 段集合 | 参数 / 动作 |
|---|---|---|
| 0 | s1–s7 各 10–14MB，s8 = 2GB | refresh 产生，全部低于 floor×N |
| 1 | 七个小段按 16MB 地板归为同一层 | `floor_segment=16MB` 抬升小段尺度 |
| 2 | 层内段数达到 8 → 触发合并检查 | `segments_per_tier=8.0` |
| 3 | 最多挑 16 段，本轮取 7 个 | `max_merge_at_once=16` 限制批量 |
| 4 | 合并时裁掉超阈值的软删除 | `deletes_pct_allowed=20` + `PruningMergePolicy` |
| 5 | 产出 s9 ≈ 90MB，段数减少 | 若强制执行，shuffle 会交织新老段 |
| 6 | s9 若小于 CFS 阈值则打包 | `CompoundFileThreshold` 决定 CFS |

### 层的边界由谁定

地板 16MB 与上限 5GB 框定分层计算的大小范围：小于地板的按地板算，大于上限的不参与继续合并。中间的段按大小量级分层，每层允许的段数由 `segments_per_tier` 控制。这是"按段大小分层"的具体含义——层不是配置文件里写死的数组，而是由两个尺度参数衍生出的动态分组。

### 谁触发合并

每层段数累积到阈值时，Lucene 的合并选择方法（findMerges，实现在依赖库而非本仓）会选出一组候选提交合并计划。ES 的 `getIndexWriterConfig()` 把这个配置好的策略交给 IndexWriter，由后者在后台线程调用。`indexWriter.maybeMerge()` 是显式触发检查的入口，`mergeScheduler.onGoingMerges()` 暴露正在运行的合并集合——ES 侧负责触发与观测，选择算法仍在 Lucene 内。

### 软删除如何搭车回收

段里被标记删除的文档超过 `deletes_pct_allowed=20` 后，该段更可能成为合并候选。合并过程中 `PruningMergePolicy` 按 `SoftDeletesRetentionMergePolicy` 提供的保留查询判断哪些软删除还能丢、必须保留哪些，`PrunePostingsMergePolicy` 裁掉 `_id` 字段不再需要的 postings。回收不是独立任务，而是合并路径的一部分——这让空间回收与段数控制共用一次 IO。

### 强制合并为何要打散

时间序列索引里老段在前、新段在后。若强制合并把相邻老段并成大段，最近文档仍散在许多小段里，查询最近数据要打开更多 reader。`ShuffleForcedMergePolicy` 把老段与新段交织进同一批合并，让合并后的段同时包含新旧数据，兼顾历史压缩与近期查询效率。注意它只作用于 `findForcedMerges` / `findForcedDeletesMerges`，普通后台合并不受影响。

### 大小跟踪为何必要

合并是异步的，调度器需要知道每次合并的规模才能决定是否暂停（限流）。`SizeTrackingOneMerge` 在合并提交时、持 IndexWriter 锁的窗口内捕获大小，让统计与限流读到一致的值。没有这层包装，调度器只能估算，无法精确控制合并对磁盘的冲击。

### 参数动态改的边界

`IndexSettings` 的 update consumer 会立刻更新策略实例上的参数，但未来的合并计划才会用到新值——正在运行的合并不会被打断。加上策略对象与 IndexWriter 配置之间的传递是"交给"而非"引用共享"，某些动态改动要配合 `onSettingsChanged()` 中的 `mergeScheduler.refreshConfig()` 才完整生效。把"设置已更新"与"行为已改变"分开看，是理解动态配置的关键。

## 关键取舍

### 每层段数 vs 单次批量

`segments_per_tier=8` 决定合并触发密度，`max_merge_at_once=16` 决定单次吞多少段。前者控制"何时动手"，后者控制"一次动多大"。把两者分开让运维可以独立调节段数量与单次 IO 冲击，代价是要同时理解两个旋钮才能预测段集合的演化。

### 地板 vs 上限

`floor_segment=16MB` 防止极小段撑深层数，`max_merged_segment=5GB` 防止段无限变大。地板管"太小怎么办"，上限管"太大怎么办"，中间区间才交给分层算法自由组合——两端护栏把中间算法约束在可预期范围。

### 分层策略 vs 相邻策略

TIERED 按大小分层、允许跨段合并，适合通用索引；TIME_BASED 只并相邻段，靠时间范围不重叠优化范围查询。UNSET 默认按是否时间序列自动选，显式类型留给特殊负载——默认猜测加逃生舱的组合避免了"一种策略打天下"。

### 打散的收益与代价

`ShuffleForcedMergePolicy` 让强制合并后的段同时含新旧文档，改善近期查询；代价是合并顺序被打乱，时间局部性被牺牲。它只对强制合并启用、对普通合并关闭，正是把代价限制在用户显式请求的路径上。

### 统一配置面 vs 异构语义

同一个 setting 对不同策略意义不同（有的直接忽略），配置层用注释标明而非拆分接口。收益是运维只记一套设置名，代价是调参时必须确认目标策略是否真的消费该设置。

## 边界与常见误解

**误解一：以为 TieredMergePolicy 的分层算法实现在本仓。** 不在。本仓子树只有 `MergePolicyConfig` 的参数投射与引擎包装链，真正的分层打分方法在 Lucene 依赖里；不要在本仓找它的源码。

**误解二：以为 `floor_segment` 是"小于它就不合并"。** 不是。它是分层计算的最小尺度，把小于它的段按它对待，避免层数被极小段撑深。

**误解三：以为 `segments_per_tier` 对所有策略生效。** 不生效。`LogByteSizeMergePolicy` 忽略它、总维持每层 1 到 merge_factor-1 个段，源码注释明确写出。

**误解四：以为 `max_merged_segment` 默认两种策略都是 5GB。** 不是。未显式配置时 tiered 用 5GB、time-based 用 100GB，后者是"期望碰不到"的防御上限。

**误解五：以为 `ShuffleForcedMergePolicy` 打散普通合并。** 不。它只覆写 `findForcedMerges` 与 `findForcedDeletesMerges`，后台普通合并走内层策略原样返回。

**误解六：以为打散只是随机洗牌。** 不是。`interleaveList` 先按段名排序（老在前），再双指针从两端交替取，且每对把较小段放前——是确定性的 oldest/newest 交织。

**误解七：以为 `SizeTrackingOneMerge` 改变合并选择。** 不改变。它只包装合并以跟踪大小；`ThreadPoolMergeScheduler` 用断言确保包装链完整，不参与选段。

**误解八：以为动态改设置会立刻影响正在进行的合并。** 不会。update consumer 更新的是策略实例参数，正在运行的合并按原计划完成，新参数作用于后续合并计划。

**误解九：以为 `es.shuffle_forced_merge` 是索引级设置。** 它是系统属性（`System.getProperty`），默认 true；源码注释说所有索引都包一层以保持实现简单，不为它单开索引开关。

**误解十：以为段被合并后立刻变成复合文件。** 不一定。是否打包由 `CompoundFileThreshold` 决定，比率或字节大小阈值决定"多大以下值得打包"，大于阈值的段保持裸文件。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `TieredMergePolicy` / `setSegmentsPerTier` / `setFloorSegmentSetting` | 分层实例与两个尺度参数投射 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `setMaxMergedSegment` / `setMaxMergesAtOnce` / `setDeletesPctAllowed` | 上限、批量与删除比例旋钮 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `DEFAULT_FLOOR_SEGMENT` / `DEFAULT_MAX_MERGED_SEGMENT` / `DEFAULT_SEGMENTS_PER_TIER` | 默认值与两家策略的分野 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `getIndexWriterConfig` / `wrapMergePolicy` | 策略包装链与大小跟踪入口 |
| `server/src/main/java/org/elasticsearch/index/engine/ShuffleForcedMergePolicy.java` | `interleaveList` / `SHUFFLE_MERGE_KEY` | 强制合并的新老段交织与诊断标记 |
| `server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java` | `SizeTrackingOneMerge` | 合并大小捕获 |
| `server/src/main/java/org/elasticsearch/index/engine/ThreadPoolMergeScheduler.java` | `SizeTrackingOneMerge` 断言 | 包装链的运行时不变量 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `addSettingsUpdateConsumer` | 合并设置的动态更新链 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`MergePolicyConfig`、`ShuffleForcedMergePolicy` 的源码出处。
- [Lucene TieredMergePolicy 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/TieredMergePolicy.html)：分层合并算法的原始定义（本仓未包含实现源码）。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.merge.policy.*` 各设置的官方说明。

## 与主核 / AI 的关系

这一页给出一条边界感很强的经验：**当核心算法来自外部依赖时，把"我们配置了什么、包装了什么、断言了什么"讲清楚，比隔空描述依赖内部更有价值。** 五点具体经验：

1. **常驻实例 + Setter 投射。** 策略实例随配置存活，参数经一行式 setter 投射，状态可追踪、切换只换引用。
2. **两端护栏界定中间算法。** `floor_segment` 与 `max_merged_segment` 把分层算法约束在可预期范围，不必理解算法内部也能控制形态。
3. **横切关注点用装饰器。** 软删除裁剪、强制合并打散、大小跟踪各自一层，IndexWriter 只见最外层，改动互不干扰。
4. **不变量用断言固化。** `ThreadPoolMergeScheduler` 断言每次合并都是 `SizeTrackingOneMerge`，把"必须包装"从约定升级为可失败检查。
5. **区分"设置已更新"与"行为已改变"。** 动态 consumer 更新策略实例，但运行中的合并不被打断——异步系统里，参数生效时机是独立的一维。
