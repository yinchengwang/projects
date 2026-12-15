---
project: elasticsearch
feature: merge-policy-role
title: MergePolicy 的作用：段选择、写放大与软删除回收的中枢
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java
    symbols: [MergePolicyConfig, TieredMergePolicy, LogByteSizeMergePolicy, NoMergePolicy, Type, getMergePolicy, setSegmentsPerTier, setMergeFactor, setMaxMergesAtOnce, setMaxMergedSegment, setFloorSegmentSetting, setDeletesPctAllowed, setExpungeDeletesAllowed, setCompoundFormatThreshold, DEFAULT_MERGE_FACTOR, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_MAX_MERGE_AT_ONCE, DEFAULT_MAX_MERGED_SEGMENT, DEFAULT_FLOOR_SEGMENT, DEFAULT_DELETES_PCT_ALLOWED, DEFAULT_EXPUNGE_DELETES_ALLOWED, INDEX_MERGE_ENABLED, CompoundFileThreshold]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, getIndexWriterConfig, config, mergeScheduler, maybeMerge, wrapMergePolicy, OneMergeWrappingMergePolicy, SizeTrackingOneMerge, ShuffleForcedMergePolicy, PruningMergePolicy, SoftDeletesRetentionMergePolicy, PrunePostingsMergePolicy, getMergedSegmentWarmer, setReaderPooling]
  - path: server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, getMergePolicy]
  - path: server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java
    symbols: [MergeSchedulerConfig]
  - path: server/src/main/java/org/elasticsearch/index/engine/ElasticsearchMergeScheduler.java
    symbols: [ElasticsearchMergeScheduler]
---

# MergePolicy 的作用：段选择、写放大与软删除回收的中枢

## 先讲个场景

一次 bulk 写进一批文档，refresh 之后它们在内存里变成一个个很小的 segment。这些段各自带一份词典、倒排表与 doc values，文件句柄与查询时要打开的 reader 数量随段数线性增长。如果不加干预，几分钟的高频写入就能堆出成百上千个段，搜索一个词要依次在每段词典里查一遍，延迟肉眼可见地上升。另一方面，文档更新在 ES 里不是原地改写，而是给旧文档打删除标记再写一条新版本；这些"软删除"占着的空间不回收，索引会只增不减。MergePolicy 就是站在 IndexWriter 背后的那个决策者：它决定在这次后台合并里挑哪几个段凑成一组，合成更大、更干净的新段，同时把段数量、单段大小上限与软删除回收率都压在可控范围。它不亲自搬运文档——那是 MergeScheduler 与合并线程的事——它只回答"要不要并、并哪些"。理解这一页，就理解了 ES 如何在查询性能（段少）与写放大（反复重写文档）这两个相互拉扯的目标之间，把取舍固化成一组可配置的策略与阈值。对使用者而言，这些决策间接体现在 `_cat/segments` 的段数量、`_stats` 里的合并统计，以及 `index.merge.policy.*` 那一组索引设置上。

<figure class="wiki-viz" data-viz="es-mergepolicy-tree" data-kind="tree-ops" data-title="多个小段被选中合并的过程"></figure>

## 一句话职责

MergePolicy 的职责是：在后台合并时按大小与删除比例挑出一组段合成更大段，用段数上限与单段大小上限把查询性能与写放大约束在可控范围内，并顺带回收软删除与过期字段留下的空间。

## 机制是什么

### 两层结构：配置层与实例层

ES 并没有自己实现合并算法，而是把 Lucene 的三种 MergePolicy 包装进一层可配置的 `MergePolicyConfig`。`tieredMergePolicy` 是 `new TieredMergePolicy()` 的常驻实例，`timeBasedMergePolicy` 是 `new LogByteSizeMergePolicy()` 的常驻实例，二者在配置对象构造时就创建好，随后由一组 setter 把索引设置投射进去。真正的策略选择发生在 `getMergePolicy(boolean isTimeBasedIndex)`：`mergesEnabled==false` 时返回 `NoMergePolicy.INSTANCE`，否则交给 `mergePolicyType.getMergePolicy(...)`。这层间接让"配置"与"执行"分离——运维改的是设置，策略对象由配置层统一装配，引擎拿到的永远是一个已经调好参数的 `MergePolicy` 实例。选择路径共有三路：总开关关闭、按时间序列自动分流、或由显式策略类型覆盖，下方流程图给出完整分支。

### 三种枚举策略

`MergePolicyConfig.Type` 有三个值。`UNSET` 是默认：按 `isTimeBasedIndex` 分流——时间序列索引用 `timeBasedMergePolicy`，其余用 `tieredMergePolicy`。`TIERED` 无论是不是时间序列都用分层策略，`TIME_BASED` 反之。时间序列分流的理由写在 `UNSET` 的长注释里：`LogByteSizeMergePolicy` 只合并相邻段，在按时间戳顺序写入时能让各段的 `@timestamp` 范围互不重叠，于是时间范围查询要么整段命中要么整段不命中，都比部分命中高效；代价是相邻合并偶尔不如跨段合并省空间，但"相邻合并的好处超过坏处"。这段注释是理解 ES 为什么保留两套策略的钥匙——它不是历史包袱，而是为时间序列查询模式做的定向优化。

<figure class="wiki-viz" data-viz="es-mergepolicy-branch" data-kind="flow-chart" data-title="合并策略选择伙伴的分支"></figure>

### 两套策略的参数互不通用

`MergePolicyConfig` 的一组 setter 把同一份设置分别投给两个策略，且常常只有其中一个真正生效。`setSegmentsPerTier` 只调 `tieredMergePolicy.setSegmentsPerTier`，注释说 `LogByteSizeMergePolicy` 忽略它、总是维持每层 1 到 merge_factor-1 个段；`setMergeFactor` 只调 `timeBasedMergePolicy.setMergeFactor`，注释说 Tiered 忽略它、改用每层段数；`setMaxMergesAtOnce` 只调 Tiered 的 `setMaxMergeAtOnce`，注释说 LogByteSize 永远按 merge_factor 个一组并；`setExpungeDeletesAllowed` 与 `setDeletesPctAllowed` 也只有 Tiered 有对应选项。这种"一个设置只喂一家"的不对称，说明两套策略的调参维度本质不同，配置层把它们并列暴露但明确标注哪一家会忽略。

### 段大小的两条下界与上界

`DEFAULT_MAX_MERGED_SEGMENT = 5GB` 是普通索引单段合并上限，`DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT = 100GB` 是时间序列的"实际上碰不到"的天花板——注释说时间序列一般会被 rollover，强制单段上限意义不大，设 100GB 只是防御性保护。`DEFAULT_FLOOR_SEGMENT = 16MB` 是分层策略的"地板"：小于它的段也被当作这个大小来算层，防止极小段把层数撑爆。`setMaxMergedSegment` 里用 0 作"未设置"的占位，为两家分别灌入不同的默认值：tiered 用 5GB，time-based 用 100GB；若显式配置则两家都用同一个值。上界决定写放大的天花板，下界决定段数膨胀的地板，两者共同框定合并的目标形状。

### 写放大与段数量的拉扯

合并越激进（每层段数少、一次并更多段），段数越少、查询越快，但同一份文档在生命周期里被反复重写，写放大越高、磁盘与 IO 越吃紧；合并越保守，写放大低但段数膨胀、查询变慢。`DEFAULT_SEGMENTS_PER_TIER = 8.0` 与 `DEFAULT_MAX_MERGE_AT_ONCE = 16` 是普通索引的平衡点：允许每层积累 8 个段再触发合并，一次最多并 16 个。`DEFAULT_MERGE_FACTOR = 32` 的注释专门强调它"与 Lucene 默认 8 不同"，因为时间序列的相邻合并让范围查询受益，可以容忍更高的合并因子。这组数字不是随意挑的，而是 ES 在两种负载模式上分别校准的结果。

### 软删除与字段裁剪的包装链

引擎拿到的策略并不总是裸的 `TieredMergePolicy`。`InternalEngine.getIndexWriterConfig()` 里，`config().getMergePolicy()` 取回基础策略后，会依次套上 `PruningMergePolicy`、`SoftDeletesRetentionMergePolicy`、`PrunePostingsMergePolicy`，再按 `SHUFFLE_FORCE_MERGE` 套上 `ShuffleForcedMergePolicy`，最后用 `wrapMergePolicy` 包一层 `OneMergeWrappingMergePolicy`。`PruningMergePolicy` 在合并时按软删除保留查询裁掉过期文档与 `_recovery_source`，`SoftDeletesRetentionMergePolicy` 保证仍被保留查询命中的软删除不被提前回收，`PrunePostingsMergePolicy` 针对 `_id` 字段裁掉不再需要的 postings，时间序列场景还可以用合成的 id 省掉这一步。`ShuffleForcedMergePolicy` 对强制合并做 shuffle，让相邻写入时间接近的文档在合并后打散。这条包装链说明：基础策略只回答"并哪些段"，而"并的时候丢掉什么"由围绕它的几层装饰器回答。

### 复合文件阈值也挂在策略上

`setCompoundFormatThreshold` 把同一个 `CompoundFileThreshold` 同时配给两家策略；`parseCompoundFormat` 接受布尔、非负字节大小或 `[0,1]` 的比率，分别转成 `noCFSRatio` 或 `noCFSSize`。`CompoundFileThreshold.configure` 在两种语义间切换：按比率时用 `setNoCFSRatio` 并把 max CFS size 设为无穷；按字节大小时用 `setNoCFSRatio(1.0)` 配一个具体上限。复合文件把小段的多个逻辑文件打进一个物理文件以减少句柄，阈值决定"多大以下值得打包"。这一设置与合并相互配合——合并产生的新段越大，越可能超过 CFS 阈值而保持裸文件。

<figure class="wiki-viz" data-viz="es-mergepolicy-curve" data-kind="curve-plot" data-title="段数量与写放大随合并强度的变化"></figure>

## 数据结构长什么样

### MergePolicyConfig 的字段集合

它持有两个常驻策略实例 `tieredMergePolicy`、`timeBasedMergePolicy`，一个 `volatile Type mergePolicyType`，以及 `logger`、`mergesEnabled`、两个默认最大段大小 `defaultMaxMergedSegment` / `defaultMaxTimeBasedMergedSegment`。策略类型用 volatile 是因为它可以动态更新（`Property.Dynamic`），而读它的 `getMergePolicy` 发生在建 writer 或刷配置时——volatile 保证多线程下读到最新值，却不必加锁。字段布局本身说明了它的角色：这是一个"策略装配台"，不是执行器。

### 默认常量一览

`DEFAULT_EXPUNGE_DELETES_ALLOWED = 10d`（强删时允许多少软删除比例）、`DEFAULT_FLOOR_SEGMENT = 16MB`、`DEFAULT_MAX_MERGE_AT_ONCE = 16`、`DEFAULT_MAX_MERGED_SEGMENT = 5GB`、`DEFAULT_SEGMENTS_PER_TIER = 8.0`、`DEFAULT_MERGE_FACTOR = 32`、`DEFAULT_DELETES_PCT_ALLOWED = 20.0`。每个常量都配一个 `Setting` 对象，把 setting 名、默认值、校验下界与属性（`Dynamic`、`IndexScope`、`ServerlessPublic`）绑在一起。比如 `INDEX_MERGE_POLICY_DELETES_PCT_ALLOWED_SETTING` 的下界是 5.0、上界 50.0，防止把阈值配到让合并永不触发或永远触发的极端值。

### Type 枚举的多态分派

`Type` 的每个值覆写 `getMergePolicy(MergePolicyConfig, boolean isTimeBasedIndex)`。`UNSET` 做二维判断（类型 × 是否时间序列），`TIERED` 与 `TIME_BASED` 各自忽略时间序列标记直接返回对应实例。抽象基类方法签名里参数名叫 `isTimeSeries`，与覆写里的 `isTimeBasedIndex` 只是命名差异。用枚举覆写而不是 switch-if，让"新增一种策略选择"只需加一个枚举值及其方法，不必改调用方——这是把分支收敛到数据里的典型做法。

### CompoundFileThreshold 的二选一

`CompoundFileThreshold` 内部是 `Double noCFSRatio` 与 `ByteSizeValue noCFSSize` 二选一：比率构造子校验 `[0,1]`，字节构造子校验非负，非法值都抛带 setting 名的 `IllegalArgumentException`。`parseCompoundFormat` 对以 `b` 结尾的字符串直接跳过比率解析（注释说这样更快），否则先试比率、再试字节大小，并把比率解析的 `NumberFormatException` 作为 suppressed 异常挂到最终异常上。这个细节体现了配置解析对"快速路径"的在意——用异常做控制流在这里被刻意规避。

### Setting 的双重属性

`INDEX_MERGE_POLICY_TYPE_SETTING` 带 `Dynamic`、`IndexScope`、`ServerlessPublic` 三个属性，意味着它可动态改、作用域是索引、在无服务器公共 API 也可见；`INDEX_MERGE_POLICY_MAX_MERGED_SEGMENT_SETTING` 故意不写默认值常量而用 `ByteSizeValue.ZERO`（注释说因为要区分时间序列与普通索引的不同默认）。设置对象同时承担文档（名字、默认值）与校验（下界、属性）两种角色，配置层只需 `indexSettings.getValue(setting)` 就能拿到已校验的值。

### 引擎侧的包装器层次

`InternalEngine` 里的包装顺序是有语义的：最内层是基础策略（Tiered 或 LogByteSize），往外依次是 `PrunePostingsMergePolicy`（裁 `_id` postings）、`SoftDeletesRetentionMergePolicy`（保留软删除）、`PruningMergePolicy`（按保留查询裁剪），再是 `ShuffleForcedMergePolicy`（强制合并打散），最外层 `OneMergeWrappingMergePolicy` 把每次合并包成 `SizeTrackingOneMerge` 跟踪大小。每一层都实现同一个 `MergePolicy` 接口，IndexWriter 只看到最外层——这是装饰器模式在 Lucene 合并路径上的完整应用。

### 调度器与策略的分工

`EngineConfig.getMergePolicy()` 返回策略，`InternalEngine` 另有 `mergeScheduler` 字段（由 `createMergeScheduler` 构造）。策略回答"并哪些"，调度器回答"何时跑、并发几个、要不要限流"。`MergeSchedulerConfig` 管线程数与自动限流，`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒返回 true 把停写责任上移到 `InternalEngine.IndexThrottle`。把决策与执行拆开的收益是：调策略不影响并发上限，调并发不改变段选择逻辑，两者可以独立压测与调参。

## 怎么实现的

### 第一步：配置对象在索引创建时装配

`MergePolicyConfig` 的构造函数接收 `Logger` 与 `IndexSettings`，逐条 `indexSettings.getValue(...)` 取出已校验的设置：`forceMergeDeletesPctAllowed`、`floorSegment`、`maxMergeAtOnce`、`maxMergedSegment`、`segmentsPerTier`、`mergeFactor`、`deletesPctAllowed`，以及 `mergesEnabled`（从原始 settings 读 `INDEX_MERGE_ENABLED`，默认 true）。若 `mergesEnabled=false`，构造函数打一条 warn，明确说这"只应用于测试、在生产环境会造成严重问题"。随后依次调用七个 setter 把值投射到两个策略实例上，最后 trace 一行汇总所有参数。构造完成意味着两个策略都已处于"可调参数已就位"状态。

### 第二步：setter 的不对称投射

七个 setter 各自决定把值给谁。给两家的：`setMaxMergedSegment`（分别灌默认 5GB/100GB 或显式值）、`setFloorSegmentSetting`（tiered 叫 `setFloorSegmentMB`，time-based 叫 `setMinMergeMB`）、`setCompoundFormatThreshold`（都调 `configure`）。只给 Tiered 的：`setSegmentsPerTier`、`setMaxMergesAtOnce`、`setExpungeDeletesAllowed`、`setDeletesPctAllowed`。只给 TimeBased 的：`setMergeFactor`。每个"只给一家"的 setter 都带一句注释说明另一家为什么忽略——这不是遗漏，而是对两套算法差异的显式记录。读代码时若发现某个配置改了没效果，第一步就该查这个 setter 是否被忽略。

### 第三步：UNSET 的二维分派

`Type.UNSET.getMergePolicy` 先看 `isTimeBasedIndex`。为真时注释用一大段解释为什么时间序列要相邻合并：按时间顺序写入让相邻段的 `@timestamp` 范围不重叠，范围查询因此能整段命中或整段跳过，Lucene 处理这两种情况都比部分命中快；加上近期数据被查得更多，老段常常整个落在查询范围之外。为假时返回 `tieredMergePolicy`。`TIERED` 与 `TIME_BASED` 两个枚举值则无条件返回各自实例，覆写用户默认分流。`getMergePolicy(boolean)` 最外层还有 `mergesEnabled==false → NoMergePolicy.INSTANCE` 的短路——这是合并的总开关，优先级高于策略选择。

### 第四步：从配置到引擎的传递

`EngineConfig` 持有配置好的 `MergePolicy`，通过 `getMergePolicy()` 暴露。`InternalEngine.getIndexWriterConfig()` 调 `config().getMergePolicy()` 取回它。这条传递链跨越"配置层 → 引擎配置 → 写入器配置"三跳，每一跳都不改策略本身，只负责搬运。把策略构造放在索引层而非引擎层，让多个分片共享同一份策略装配逻辑，而每个引擎只拿到一个已配置好的实例——避免每个分片重复解析设置。

### 第五步：包装链的逐层叠加

拿到基础策略后，引擎开始叠加装饰器。先看 `getMergePolicy(boolean)` 的分派结果——总开关、`UNSET` 的二维分流与显式覆盖三路已在前面讲清，下方流程图把这条分支单独画出。接着 `iwc.setSoftDeletesField(Lucene.SOFT_DELETES_FIELD)` 统一软删除字段，确保即使引擎建在带软删除的旧索引上也能正确打开。然后 `new PruningMergePolicy(...)`，构造参数里带着 recovery source 字段名、保留查询 supplier、是否 TSDB、是否裁剪 seqno 等——它决定合并时哪些文档与字段可以被丢掉。`SoftDeletesRetentionMergePolicy` 作为 `PruningMergePolicy` 的一个参数传入，套在 `PrunePostingsMergePolicy` 外面，保证保留查询命中的软删除不会被裁。`SHUFFLE_FORCE_MERGE`（系统属性 `es.shuffle_forced_merge`，默认 true）为真时再套 `ShuffleForcedMergePolicy`，注释说虽然主要对时间序列有用，但其他索引没有开销，所以不加开关。最后 `iwc.setMergePolicy(wrapMergePolicy(mergePolicy))` 把整条链交给 IndexWriter。

### 第六步：最外层的大小跟踪

`wrapMergePolicy` 返回 `new OneMergeWrappingMergePolicy(mergePolicy, SizeTrackingOneMerge::new)`。它不改变选择哪些段，只把每次合并包成 `SizeTrackingOneMerge`，在合并过程中跟踪写入大小。这层包装服务于合并限流与统计——调度器需要知道每次合并的规模才能决定是否暂停。把它放在最外层意味着所有内层装饰器产生的合并都被跟踪，无一遗漏。

### 第七步：合并后的善后与触发

合并完成时引擎还有后续动作。`indexWriter.maybeMerge()` 在需要时主动触发合并检查；`mergeScheduler.onGoingMerges()` 暴露正在进行的合并集合；`shouldPeriodicallyFlushAfterBigMerge` 用一个布尔把大合并之后需要 flush 的事件挂到下一次外部触发点，避免大合并产生的提交点变化被遗漏。`onSettingsChanged()` 调 `mergeScheduler.refreshConfig()` 让并发上限的动态修改生效。这些善后说明 MergePolicy 的选择只是合并生命周期的一段——触发、执行、限流、善后各有归属，策略与它们通过 IndexWriter 的回调衔接。

### 第八步：复合文件与合并的耦合

`CompoundFileThreshold.configure` 按两种语义配置策略：比率模式调 `setNoCFSRatio(ratio)` 并把 `setMaxCFSSegmentSizeMB(POSITIVE_INFINITY)`，字节模式调 `setNoCFSRatio(1.0)` 配具体上限。合并产生的新段若小于阈值，会被打成复合文件——这一步由 Lucene 在合并完成后决定，但阈值是 ES 通过 MergePolicy 传入的。`parseCompoundFormat` 的"先试比率、再试字节"顺序与 suppressed 异常技巧，让一个 setting 同时接受 `"true"`、`"0.5"`、`"512mb"` 三种写法而不牺牲解析性能。

## 一次操作里数据怎么变

跟踪一批文档从 refresh 到合并完成的段集合变化。

| 步 | 段集合 | 决策 / 动作 |
|---|---|---|
| 0 | 一次 bulk → 1 个新段 S1（未合并） | refresh 生成段，文件句柄 +1 |
| 1 | S1、S2、…、S8 共 8 个小段 | `segments_per_tier=8` 达到触发线 |
| 2 | 策略选出 S1–S8 作为一次合并 | Tiered 按大小相近挑伙伴，上限 `max_merge_at_once=16` |
| 3 | 合并线程写新段 S9，旧段标记待删 | 模板里的 `SizeTrackingOneMerge` 跟踪写入量 |
| 4 | S9 的软删除按保留查询裁剪 | `PruningMergePolicy` / `SoftDeletesRetentionMergePolicy` 生效 |
| 5 | 提交点切换到 S9，旧段文件删除 | 段数 8 → 1，查询要打开的 reader 随之减少 |

### 段数为什么影响查询

每段有独立词典、postings 与 doc values。查询一个词要在每段的词典里各查一次再合并结果；段数从 8 降到 1，词典查找从 8 次降到 1 次。合并的直接收益就是查询路径变短——这正是"段少查询快"的物理来源，不是抽象原则。

### 写放大从哪里来

S1–S8 里的文档在合并时被重新读一遍、重写进 S9。若之后 S9 又和别的段合并，这些文档会被再次重写。一份文档在生命周期里被重写多少次，就是写放大的度量。合并越频繁（每层段数阈值越低、一次并的段越多），写放大越高——这是段少的代价。

### 单段大小上限的作用

`max_merged_segment=5GB` 阻止合并无限把段并成巨型段。巨型段虽然查询快，但一次合并要重写太多数据、耗时太长，而且小的更新也要重写整段，写放大爆炸。100GB 的时间序列上限则反映另一套权衡：时间序列数据通常按时间 rollover，段不会再长，防一个远不可达的上限只是为了安全。

### 地板大小的必要性

`floor_segment=16MB` 让小于 16MB 的段在分层计算里按 16MB 对待。没有这个地板，一批极小段会各自落在很低的层，层数被撑得很深、合并计划碎片化。地板把极小段"抬"到同一层，让它们能被一起并掉。

### 软删除回收的时机

软删除的文档在标记删除后仍占空间，直到包含它的段参与合并才被物理移除。`deletes_pct_allowed=20` 意味着当段里删除比例超过 20% 时，它成为合并候选；`expunge_deletes_allowed=10` 用于强制删除场景。回收不是即时的，而是搭合并的便车——这解释了为什么大量更新后索引体积不会立刻下降。

### 相邻合并与时间范围

时间序列索引用 LogByteSizeMergePolicy 只并相邻段。按时间写入时，相邻段的时间范围天然接近，合并后新段范围仍不重叠。范围查询因此能整段跳过不相关的段。若用 Tiered 并了不相邻段，新段的时间范围会跨越很大区间，部分命中的概率上升，查询效率下降——这就是 UNSET 要为时间序列分流的根本原因。

### 配置动态生效的边界

策略参数多是 `Property.Dynamic`，改设置后配置层的值会更新；但引擎侧的 `EngineConfig.getMergePolicy()` 返回的是构造时就装配好的实例。动态修改要真正影响行为，通常需要配合 `onSettingsChanged()` 里 `mergeScheduler.refreshConfig()` 一类的刷新路径——策略参数的动态性并不等于所有层都立刻重配。这是使用索引设置时容易被忽略的一点。

## 关键取舍

### 段少 vs 写放大

这是合并策略的核心张力。Tiered 用"每层 8 段、一次最多 16 段"取一个中间值；时间序列用"相邻合并 + merge_factor 32"换取范围查询效率，接受略高的写放大。没有唯一正确答案，只有针对负载模式的校准。

### 通用合并 vs 时间序列定向

保留两套策略让 ES 同时服务两种负载：通用索引要最小化总写放大，时间序列要让时间范围查询高效。UNSET 的默认分流把这个选择自动化，TIERED/TIME_BASED 则允许显式覆盖——把默认值与逃生舱都留好。

### 配置统一 vs 参数异构

配置层用同一组 setting 名暴露参数，但两套策略对同一参数的响应不同（有的忽略）。这牺牲了"配置即效果"的直觉，换来单一配置面；源码用逐条注释把差异写明，把认知成本转移到读代码的人身上。

### 策略决策 vs 执行调度

策略只选段，调度器管并发与限流。拆开让两者独立调参，代价是合并的完整行为要跨两个配置对象才能读懂——`MergePolicyConfig` 与 `MergeSchedulerConfig` 必须合起来看。

### 立即回收 vs 搭合并便车

软删除不在标记时立刻回收，而在段参与合并时清理。这降低了更新的即时成本，代价是索引体积滞后下降。用户若需要立刻回收，只能走 `_forcemerge`——那是另一条带强制语义的路径。

## 边界与常见误解

**误解一：以为 ES 自己实现了合并算法。** 没有。ES 包装 Lucene 的 `TieredMergePolicy` 与 `LogByteSizeMergePolicy`，策略算法在 Lucene 里；ES 贡献的是配置投射、封装链与调度集成。

**误解二：以为 `merge_factor` 对 Tiered 也生效。** 不生效。`setMergeFactor` 只调 `timeBasedMergePolicy.setMergeFactor`，源码注释明确说 Tiered 忽略它、用 `segments_per_tier`。

**误解三：以为 `segments_per_tier` 对时间序列生效。** 不生效。`setSegmentsPerTier` 只调 tiered 策略，LogByteSize 忽略它、总维持每层 1 到 merge_factor-1 个段。

**误解四：以为 `max_merged_segment` 默认值对两种策略相同。** 不同。未显式配置时 tiered 用 5GB、time-based 用 100GB，注释说时间序列的上限是"期望永远碰不到"的保护。

**误解五：以为 `mergesEnabled=false` 只是关掉自动合并。** 它让 `getMergePolicy` 直接返回 `NoMergePolicy.INSTANCE`，彻底禁用策略；构造函数还打 warn 说只应用于测试。

**误解六：以为 MergePolicy 决定并发合并数。** 不决定。并发上限由 `MergeSchedulerConfig` 与调度器管，策略只决定并哪些段。

**误解七：以为软删除标记后立即释放空间。** 不是。要等包含它的段参与合并，由 `PruningMergePolicy` / `SoftDeletesRetentionMergePolicy` 在合并时裁剪。

**误解八：以为 `floor_segment` 是合并的下限大小。** 它是分层计算里的"地板"，把小于它的段按它计算，防止层数被极小段撑深；不是"小于它就不合并"的开关。

**误解九：以为引擎拿到的就是裸 TieredMergePolicy。** 不是。`getIndexWriterConfig` 会套上 `PruningMergePolicy`、`SoftDeletesRetentionMergePolicy`、`PrunePostingsMergePolicy`、`ShuffleForcedMergePolicy` 与 `SizeTrackingOneMerge` 多层包装。

**误解十：以为 `index.compound_format` 只是布尔开关。** 它同时接受布尔、非负字节大小与 `[0,1]` 比率，分别走 `CompoundFileThreshold` 的两种构造路径，语义是"多大的段以下打包成 CFS"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `MergePolicyConfig` / `Type` / `getMergePolicy` | 策略装配、默认分流与总开关 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `TieredMergePolicy` / `LogByteSizeMergePolicy` / `DEFAULT_MERGE_FACTOR` | 两套策略实例与时间序列合并因子 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `setSegmentsPerTier` / `setMergeFactor` / `setMaxMergesAtOnce` | 参数向两套策略的不对称投射 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `CompoundFileThreshold` / `parseCompoundFormat` | 复合文件阈值与多形态解析 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `getIndexWriterConfig` / `wrapMergePolicy` | 策略包装链与大小跟踪 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `PruningMergePolicy` / `SoftDeletesRetentionMergePolicy` / `PrunePostingsMergePolicy` | 合并时的软删除与字段裁剪 |
| `server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java` | `getMergePolicy` | 配置到引擎的策略传递 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `MergeSchedulerConfig` | 并发上限与限流配置 |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchMergeScheduler.java` | `ElasticsearchMergeScheduler` | 合并调度器的接入点 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`MergePolicyConfig`、`InternalEngine` 的源码出处。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.merge.policy.*` 各设置的官方说明。
- [Lucene TieredMergePolicy 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/TieredMergePolicy.html)：分层合并算法的原始定义。

## 与主核 / AI 的关系

MergePolicy 给出一条普适经验：**当一个机制存在两种互斥目标时，把取舍参数化并显式标注各目标的适用条件，比选一个"通用最优"更可靠。** 五点具体经验：

1. **配置与执行分离。** `MergePolicyConfig` 只装配策略，`MergeScheduler` 只管执行，二者独立调参——让"选什么"与"怎么跑"互不牵连。
2. **默认值要带适用场景。** `DEFAULT_MERGE_FACTOR=32` 与 8 的差异不是随手写，而是为时间序列相邻合并定向校准；记住"为什么"比记住"是多少"更重要。
3. **异构参数要显式标注忽略关系。** 每个 setter 旁的"另一家忽略"注释，是防止配置误用最便宜的文档。
4. **装饰器比继承更适合叠加横切关注点。** 软删除裁剪、字段裁剪、大小跟踪各自一层，IndexWriter 只看到最外层，改动互不干扰。
5. **延迟回收要可预期。** 软删除搭合并便车回收，用户需要立刻回收时有 `_forcemerge` 作为显式逃生舱——异步清理必须配一个同步入口。
