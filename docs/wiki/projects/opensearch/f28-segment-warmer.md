---
project: opensearch
feature: segment-warmer
title: Segment 的 warmer：新段上线前预热全局序数与 bitset，减少首查抖动
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/IndexWarmer.java
    symbols: [IndexWarmer, warm, Listener, TerminationHandle, FieldDataWarmer, loadGlobal]
  - path: server/src/main/java/org/opensearch/index/warmer/ShardIndexWarmerService.java
    symbols: [ShardIndexWarmerService, onPreWarm, onPostWarm, stats, current, warmerMetric]
  - path: server/src/main/java/org/opensearch/indices/IndicesBitsetFilterCache.java
    symbols: [IndicesBitsetFilterCache, BitSetProducerWarmer, warmReader, INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING, getAndLoadIfNotPresent]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, RefreshWarmerListener, accept, warmer]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [Engine, Warmer]
  - path: server/src/main/java/org/opensearch/index/IndexService.java
    symbols: [IndexService, engineWarmer, warmer]
  - path: server/src/main/java/org/opensearch/index/engine/MergedSegmentWarmer.java
    symbols: [MergedSegmentWarmer, warm, shouldWarm, publishMergedSegment]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [IndexSettings, INDEX_WARMER_ENABLED_SETTING, isWarmerEnabled]
---

# Segment 的 warmer：新段上线前预热全局序数与 bitset，减少首查抖动

## 先讲个场景

一个新 segment 刚被 refresh 翻出来、对搜索可见。第一条命中它的聚合查询到来时，可能需要现场构建 keyword 字段的全局序数（global ordinals），或者为 nested 过滤加载 bitset——这些结构是惰性构建的，第一次查询付得起，但延迟会明显比后续查询高。如果一批新段同时上线（比如一次大批量导入后的多个 refresh），每个分片的第一次查询都会各自付这笔构建费，用户看到的就是一阵不规律的查询抖动：同样的查询，刚 refresh 完的那几秒特别慢。

warmer 就是为抹平这段抖动而存在的。它的思路很直接：既然知道哪些结构第一次访问贵，就在 segment 刚上线、还没接客之前，先把这些结构加载进缓存。OpenSearch 把这件事做成一条挂在 refresh 上的回调链——每次 refresh 打开新 reader 后，`InternalEngine` 的 `RefreshWarmerListener` 调 `warmer.warm(reader)`，最终落到 `IndexWarmer.warm`，它遍历一组 listener 分别是谁预热全局序数、谁预热 bitset，用线程池并行做，最后等全部完成再放行。分片侧的 `ShardIndexWarmerService` 记录当前有几个预热在跑、总共跑了多久。除了 refresh 这条主线，段复制场景还有一条独立的 `MergedSegmentWarmer`：在合并段复制给副本之前预热，让副本上线时缓存已是热的。这一页把这两条路径拆开，看 warmer 在 segment 上线前的哪个位置执行、它与查询的时间关系、以及预热前后首次查询的读取路径差在哪。

<figure class="wiki-viz" data-viz="os-warmer-exec-position" data-kind="flow-chart" data-title="warmer 在 segment 上线前的执行位置"></figure>

## 一句话职责

在新 reader 打开后、查询真正用到之前预热全局序数与 bitset 等惰性结构，用可控的后台开销换掉首次查询的冷启动抖动。

## 机制是什么

warmer 不是一个独立调度器，而是一条挂在 refresh 上的回调。`Engine.Warmer` 是一个函数接口，只有一个方法 `warm(OpenSearchDirectoryReader reader)`。`InternalEngine` 内部有一个 `RefreshWarmerListener`，它实现 reader 管理器的 refresh 回调 `accept(reader, previousReader)`：若 `warmer != null`，就调 `warmer.warm(reader)`，抛异常时只要引擎没关就记一条 warn。这层 listener 在 `IndexService` 创建分片时接好：`engineWarmer` 是一个 lambda，拿到 reader 后按 shardId 找到分片，调 `IndexWarmer.warm(reader, shard, indexSettings)`。于是 refresh 与新 reader 的可见性交接一完成，warm 回调就紧接着跑——这正是"segment 上线前"的精确位置：段已经对内部 reader 可见，但 warmer 会尽力在查询涌入前把惰性结构填好。

`IndexWarmer.warm` 是预热总控。它先看分片是否 CLOSED、设置 `isWarmerEnabled()` 是否为 false，任一成立直接返回——这是 warner 的总开关。然后 `shard.warmerService().onPreWarm()` 记开始，遍历 `listeners` 逐个调 `warmReader(shard, reader)`，每个 listener 返回一个 `TerminationHandle`。它不逐个等，而是先把所有 handle 收集起来，再统一 `awaitTermination()`——让各预热任务并行推进，总耗时接近最慢的那个而非总和。全部完成后 `onPostWarm(took)` 记耗时，并可按 trace 级别记录 top warming 用时。中断时设置线程中断标志并 break，避免吞掉中断。

listener 有两类。构造 `IndexWarmer` 时，第一类 `FieldDataWarmer` 被固定加进列表：它遍历 `mapperService.fieldTypes()`，挑出 `eagerGlobalOrdinals()` 为 true 的字段（典型是配了 `eager_global_ordinals: true` 的 keyword），对每个字段在 WARMER 线程池里 `indexFieldDataService.getForField(...).loadGlobal(reader)`，并在首片 leaf 上 `global.load(...)` 触发实际加载。第二类 listener 由外部注入，最典型的是 `IndicesBitsetFilterCache` 的 `BitSetProducerWarmer`：它检查 `INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING`（常量名沿用旧词，但设置键实为 `index.load_fixed_bitset_filters_eagerly`，默认 **true**），开启后从 documentMapper 收集 nested 父类型过滤与非 nested 过滤，对 `reader.leaves()` 的每个 leaf × 每个 query 在 WARMER 线程池里 `getAndLoadIfNotPresent`，用 CountDownLatch 等全部完成。这就是"稀疏字段与索引结构预热"的实质——把 lazy 结构的构建从查询线程挪到后台线程。

分片侧的 `ShardIndexWarmerService` 只做统计：一个 `CounterMetric current` 在 `onPreWarm` / `onPostWarm` 加减，一个 `MeanMetric warmerMetric` 累加耗时纳秒；`stats()` 组装成 `WarmerStats`（current / total / totalTimeInMillis）。节点侧 `NodeIndicesStats.getWarmer()` 把它汇总进节点统计。这组指标让运维能看出"预热是不是太频繁、耗时是不是过高"——如果 warmer 耗时占比异常，说明预热的配置过宽，反而在制造负载。

## 数据结构长什么样

### Warmer 接口与回调位置

`Engine.Warmer` 是单方法接口 `void warm(OpenSearchDirectoryReader reader)`。`InternalEngine.RefreshWarmerListener` 持有这个接口的实例（来自 `EngineConfig.getWarmer()`），在 reader manager 的 refresh 回调 `accept(reader, previousReader)` 里调用它。`previousReader` 参数不用——warmer 只关心新打开的 reader。这层设计把"refresh 换 reader"与"预热新段"解耦：引擎只负责在正确时机触发，不关心预热什么。

### TerminationHandle 与并发等待

`IndexWarmer.TerminationHandle` 是一个函数接口，`awaitTermination() throws InterruptedException`，并有一个 `NO_WAIT = () -> {}` 常量——不需要等待的 listener 直接返回它。FieldDataWarmer 与 BitSetProducerWarmer 都返回一个包装 `CountDownLatch.await()` 的 lambda。`IndexWarmer.warm` 先把所有 handle 收进列表，再逐个等待；这种"先全启动、后统一等"的结构让多个 listener 的预热真正并行，而不是串行叠加耗时。

### FieldDataWarmer 的字段筛选

`FieldDataWarmer`（`IndexWarmer` 的私有静态类）遍历 `mapperService.fieldTypes()`，对每个 `MappedFieldType` 检查 `eagerGlobalOrdinals()`：为 false 就跳过。命中的字段收集进 `Map<String, MappedFieldType>`，然后每个字段起一个 WARMER 线程池任务：`getForField` 拿 `IndexFieldData.Global`，`loadGlobal(reader)` 在 whole index 上构建全局序数，再 `global.load(reader.leaves().get(0))` 触发第一个 leaf 的实际加载。筛选条件来自映射配置——`KeywordFieldMapper` 有 `eagerGlobalOrdinals` 参数，`MappedFieldType` 持有该布尔。也就是说，用户通过在 mapping 里声明哪些字段需要 eager 全局序数，来指定 warmer 的工作清单。

### BitSetProducerWarmer 的 nested 过滤

`IndicesBitsetFilterCache.BitSetProducerWarmer` 的开关是 `INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING`：常量名带 `RANDOM_ACCESS`，但注册的设置键是 `index.load_fixed_bitset_filters_eagerly`，默认值为 **true**（`Property.IndexScope`）。也就是说，fixed bitset 过滤默认就会预热，只有显式设为 false 才关闭。，它从 `documentMapper` 判断 `hasNestedObjects()`，对每个 nested 的 `ObjectMapper` 找其父对象映射，把父的 `nestedTypeFilter()` 加进 warmUp 集合；若有 nested，再加 `Queries.newNonNestedFilter()`。latch 大小是 `reader.leaves().size() * warmUp.size()`，每个组合一个任务。缓存命中回调 `onCache` / `onRemoval` 把内存记账路由到对应分片的 `shardBitsetFilterCache`。

### 统计结构

`ShardIndexWarmerService` 的 `current`（`CounterMetric`）在预热开始 / 结束加减，`warmerMetric`（`MeanMetric`）用 `inc(tookInNanos)` 累加耗时；`stats()` 返回 `WarmerStats.Builder().current(...).total(...).totalTimeInMillis(...)`。这是分片级统计，节点级由 `NodeIndicesStats.getWarmer()` 汇总。指标设计刻意简单——只记次数与耗时，不记具体预热了哪些字段；因为 warmer 的价值判断只需要"它跑了多少、花了多久"，具体字段配置从 mapping 就能查到。

### warmUp 集合的去重与计数

两处 listener 都不约而同用了"集合 + latch"的组合：`BitSetProducerWarmer` 用 `Set<Query> warmUp` 而非 List，因为多个 nested 字段可能共享同一个父类型过滤，Set 天然去重，避免为同一个 query 重复建 bitset；它随后用 `reader.leaves().size() * warmUp.size()` 精确算出 latch 计数，保证每个 (leaf, query) 组合恰好一个任务、一个 `countDown`。`FieldDataWarmer` 则用 `Map<String, MappedFieldType> warmUpGlobalOrdinals` 按字段名去重并定位字段类型，latch 大小就是 map 的 size。这种"先去重收集、再按笛卡尔积定 latch"的写法，让任务数与工作量严格对齐——少一个 countDown 会永久卡住 `awaitTermination`，多一个会提前放行，两者都是 bug。源码没有用更复杂的调度器，而是用最原始的 CountDownLatch 换取确定的完成语义。

### MergedSegmentWarmer 的独立路径

`MergedSegmentWarmer` 走的是另一条线：它实现 `Engine.Warmer` 吗？不——它实现的是 Lucene `IndexWriter.IndexReaderWarmer` 语义，在 `mergeMiddle` 合并段写完时被调用，`warm(LeafReader)` 收到的是刚合并出的 `SegmentReader`。`shouldWarm` 有三道门：集群最小节点版本 ≥ `V_3_4_0`（保证所有节点都认识段复制）、`indexShard.getRecoverySettings().isMergedSegmentReplicationWarmerEnabled()` 为真、`segmentCommitInfo.sizeInBytes() >= 阈值`。满足后 `indexShard.publishMergedSegment(segmentCommitInfo)` 把合并段复制到副本，并用 `mergedSegmentTransferTracker` 记 invocations / ongoing / 失败 / 耗时。注意：这条 warmer 的目的是"段复制预热"而非"缓存预热"，但它同样发生在段上线前，所以归在同一页讨论。

<figure class="wiki-viz" data-viz="os-warmer-timeline" data-kind="timeline-gantt" data-title="预热与查询的时间关系"></figure>

## 怎么实现的

### refresh 回调到 warmer 的接线

`InternalEngine` 在构造 reader manager 时把 `versionMap` 与内部的 warmer listener 都注册进去。每次 refresh，`SearcherManager` 打开新 reader 触发 `afterRefresh`，回调链里 `RefreshWarmerListener.accept(reader, previousReader)` 被调到。它检查 `warmer != null`，套 try-catch 调 `warmer.warm(reader)`；若抛异常且引擎没关，记一条 "failed to prepare/warm" warn 但不让 refresh 失败——预热是尽力而为的优化，不能因为它出错就阻断可见性。这个"预热失败不影响主流程"的原则贯穿整条链：FieldDataWarmer 与 BitSetProducerWarmer 的任务里都 catch 异常、记 warn、照常 `latch.countDown()`。

### 总开关与尽早返回

`IndexWarmer.warm(reader, shard, settings)` 开头三行判断：`shard.state() == IndexShardState.CLOSED` 返回、`settings.isWarmerEnabled() == false` 返回、trace 日志。总开关 `INDEX_WARMER_ENABLED_SETTING`（`index.warmer.enabled`，默认 true，Dynamic + IndexScope）可以动态关闭整条预热链——对 warmer 造成明显负载的集群，运维可以关掉它立即止血，无需重启。`IndexSettings` 在设置更新时通过 `setEnableWarmer` 改这个值。

### 两类 listener 的并行执行

`warm` 把 `onPreWarm()` 与 `System.nanoTime()` 打点后，遍历 listeners 收集各自的 `TerminationHandle`，然后统一 `awaitTermination()`。因为每个 listener 内部已经把活派到 WARMER 线程池并立即返回 handle，收集阶段几乎不耗时，真正的工作并行跑着。所有 handle 等完后 `onPostWarm(took)` 记总耗时。这个结构的关键收益是：全局序数预热和 bitset 预热互不等待，总耗时是 max 而非 sum。

### 字段级预热的落点

FieldDataWarmer 对每个 `eagerGlobalOrdinals` 字段调 `loadGlobal(reader)`——全局序数是"跨整个索引给每个唯一词项分配序号"的结构，构建一次后所有 segment 共享。它再 `global.load(reader.leaves().get(0))` 是为了触发延迟到 leaf 的实际加载。`getForField` 传的 lookup 函数在 search lookup 不可用场景下抛 `UnsupportedOperationException("search lookup not available when warming an index")`——说明预热刻意不依赖查询上下文，只用 reader 本身能拿到的信息。

### bitset 预热的 nested 处理

BitSetProducerWarmer 只对 nested 字段感兴趣：遍历 `objectMappers()`，对每个 nested 映射找其父对象映射，若父也 nested 就把父的 `nestedTypeFilter()` 加进 warmUp；有 nested 时再补一个 `Queries.newNonNestedFilter()`。为什么要预热这些？因为 nested 查询依赖父文档位图，这些位图惰性构建且首次访问贵。任务里 `getAndLoadIfNotPresent(filterToWarm, ctx, listener)` 把 query 与 leaf 的组合加载进 bitset 缓存，缓存的内存变化通过 listener 路由到分片记账。

### 合并段预热的门槛与复制

`MergedSegmentWarmer.warm(LeafReader)` 在合并段写出后被调用。它先 `segmentCommitInfo(leafReader)` 从 `SegmentReader` 拿段信息，再 `shouldWarm(segmentCommitInfo)` 过三道门（最小节点版本、开关、段大小阈值），不满足直接返回；满足则 `publishMergedSegment` 把段复制到副本。整个过程包在 try-catch-finally 里：catch 记 `Failed to warm segment. Continuing.` 并 `incrementTotalWarmFailureCount()`；finally 里无论成功失败都累计耗时、减少 ongoing 计数。这段代码的健壮性取向很明确——段复制失败不能让合并失败，所以异常一路吞掉只记日志。

## 一次操作里数据怎么变

跟踪一次 refresh 后的完整预热。索引 `products` 有一个 keyword 字段 `category` 配了 `eager_global_ordinals: true`，还有 nested 字段 `variants`；bitset 预热走默认开启的 `index.load_fixed_bitset_filters_eagerly`（无需额外打开）。

批量写入完成后一次 refresh 打开新 reader R。reader manager 的 refresh 回调触发 `RefreshWarmerListener.accept(R, previous)`，它调 `engineWarmer(R)`，后者找到分片调 `IndexWarmer.warm(R, shard, settings)`。分片是 STARTED，`index.warmer.enabled` 为 true，继续。`shard.warmerService().onPreWarm()` 把 current 从 0 加到 1。

listeners 有两个。第一个 `FieldDataWarmer.warmReader` 遍历字段类型，`category.eagerGlobalOrdinals()` 为 true，收进 warmUpGlobalOrdinals；其它字段跳过。为 `category` 起一个 WARMER 线程池任务：`getForField` 拿 Global，`loadGlobal(R)` 在 R 的整个索引上构建全局序数——假设有 5000 个唯一 category 值，序号表就此建好；再 `global.load(R.leaves().get(0))` 触发首片加载。任务结束 `latch.countDown()`，返回一个等这个 latch 的 handle。

第二个 `BitSetProducerWarmer.warmReader` 检查开关为真，`documentMapper.hasNestedObjects()` 为真，为 nested 的 `variants` 找到父映射，把 `nestedTypeFilter` 加进 warmUp，再加 `Queries.newNonNestedFilter()`。latch 大小 = leaves 数（假设 3）× warmUp 数（2）= 6。6 个任务被派到 WARMER 线程池，每个对 (leaf, query) 做 `getAndLoadIfNotPresent`，把 bitset 加载进缓存，`onCache` 回调把内存计入分片的 bitset cache 统计。全部完成后返回等 latch 的 handle。

`IndexWarmer.warm` 收集到两个 handle，逐个 `awaitTermination()`。两个任务的活并行跑，总耗时接近较慢的那个。全部完成后 `onPostWarm(took)` 把 current 减回 0、warmerMetric 累加耗时，假设这次花了 80ms。trace 日志记 "top warming took 80ms"。此刻 R 里新段的全局序数与 nested bitset 都已是热的。

紧接着第一条 `terms` 聚合查询命中这个新段：它要按 `category` 做 terms 聚合，直接用已建好的全局序数，不需要现场构建；nested 查询直接用已缓存的 bitset。首查延迟与后续查询基本持平——这就是 warmer 想抹平的那段抖动。若没有预热，这条查询要现场构建 5000 项的序数表，可能多花几十毫秒。

<figure class="wiki-viz" data-viz="os-warmer-prewarm-diff" data-kind="state-diff" data-title="预热前后首次查询的读取路径"></figure>

再看关闭开关的情形。若运维把 `index.warmer.enabled` 动态设为 false，下一次 refresh 的 `IndexWarmer.warm` 在开头就返回，current 不变、没有任何任务派发。首查又变冷——但省下了后台预热的开销。这是运维在"查询延迟稳定"与"后台负载"之间的旋钮。

最后看合并段预热。一次大合并产生一个 2GB 段，`MergedSegmentWarmer.warm` 被 Lucene 在 `mergeMiddle` 调用。`shouldWarm` 检查：集群最小节点版本 3.5.0 ≥ 3.4.0 通过；`isMergedSegmentReplicationWarmerEnabled()` 为真通过；2GB ≥ 阈值（假设 1GB）通过。于是 `publishMergedSegment` 把段复制到副本，`mergedSegmentTransferTracker` 记一次 invocations、ongoing 加 1、记录耗时。副本上线时这个段已在本地，不必再从主拉——这是另一类"预热"，预的是数据位置而非缓存。若段只有 500MB，`shouldWarm` 因大小不足返回 false，跳过复制。

## 关键取舍

第一组取舍是**后台预热开销 vs 首查抖动**。warmer 用后台线程与内存提前构建结构，换来首查延迟稳定；代价是 refresh 后多一段后台负载与额外内存。FieldDataWarmer 固定注册，但只处理显式配了 `eager_global_ordinals` 的字段；bitset 预热则默认开启（`index.load_fixed_bitset_filters_eagerly` 默认 true）。这个组合说明 OpenSearch 的默认取向是"按需声明字段、bitset 默认补齐"。

第二组取舍是**并行等待 vs 串行简单**。两类 listener 并行跑、统一等待，总耗时更短，代价是要维护 handle 列表与 latch。如果串行执行，实现更单纯但延迟翻倍——在 refresh 频繁、每次都要预热的集群里，这个翻倍会直接叠加到后台负载上。

第三组取舍是**预热失败不阻断 vs 严格一致**。warmer 全程 catch 异常只记 warn，`onPostWarm` 照常调用；合并段 warmer 甚至用 `catch (Throwable)`。这牺牲了"预热一定成功"的保证，换来"预热出错不影响 refresh / 合并主流程"。对优化型机制，这个取向是对的：宁可偶尔冷一次查询，也不能让数据安全路径被优化拖垮。

第四组取舍是**按 mapping 声明 vs 全字段预热**。FieldDataWarmer 只预热 `eagerGlobalOrdinals` 为 true 的字段，把工作清单交给用户通过 mapping 声明；这避免了"预热所有字段"的浪费，代价是用户必须知道哪些字段值得预热——这是把判断权交给更懂业务的一方。

## 边界与常见误解

- **以为 warmer 等于 flush**：不是。warmer 只预热缓存结构，不写段、不写提交点、不清 translog；它挂在 refresh 之后，做的是纯读侧预热。

- **以为 warmer 默认预热所有字段**：不是。FieldDataWarmer 只处理 `eager_global_ordinals: true` 的字段（需用户在 mapping 里声明）；bitset 预热则由 `index.load_fixed_bitset_filters_eagerly` 控制，默认是开启的。

- **以为 warmer 失败会让 refresh 失败**：不会。`RefreshWarmerListener.accept` 与各任务都 catch 异常只记 warn，预热是尽力而为，不影响可见性交接。

- **以为 `MergedSegmentWarmer` 与 `IndexWarmer` 是同一条链**：不是。前者走 Lucene 合并回调、目的在段复制；后者挂在 reader refresh 上、目的在缓存预热。二者都发生在段上线前，但触发点与目标不同。

- **以为合并段 warmer 总是开**：不是。`shouldWarm` 要同时满足最小节点版本 ≥ 3.4.0、`isMergedSegmentReplicationWarmerEnabled()` 为真、段大小 ≥ 阈值三道门，缺一跳过。

- **以为全局序数预热会阻塞查询**：warmer 任务跑在 WARMER 线程池，与查询线程分离；`awaitTermination` 等的是 warmer 自己的任务，不是查询。只有在 warmer 还没跑完时来了查询，查询仍可能自己构建——warmer 是尽力提前，不是强制排队。

- **以为统计里的 current 是在查询数**：不是。`ShardIndexWarmerService.current` 是当前正在跑的预热轮次计数，`total` / `totalTimeInMillis` 才是累计次数与耗时。

- **以为 `eager_global_ordinals` 和 bitset 预热由同一个开关控制**：不是。前者走 mapping 字段参数 `eager_global_ordinals`，受 `index.warmer.enabled` 总开关约束；后者由 `index.load_fixed_bitset_filters_eagerly` 单独控制（默认 true，常量名沿用旧词 `INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING`）。

- **以为 `awaitTermination` 卡住会影响 refresh 成功**：不会。它只让 `IndexWarmer.warm` 这一方法等待，refresh 换 reader 已在此之前完成；即便等待被中断，`warm` 也只是记录 warn 并 break，不回滚可见性。

- **以为 trace 日志级别会影响是否预热**：不会。日志级别只决定打不打印 "top warming took" 这类记录，`warm` 的执行由分片状态与 `isWarmerEnabled()` 决定，与日志级别无关。

## 源码落点

- `server/src/main/java/org/opensearch/index/IndexWarmer.java`：`warm` 总控、`TerminationHandle`、`FieldDataWarmer` 的 eager 字段筛选与 `loadGlobal`。
- `server/src/main/java/org/opensearch/index/warmer/ShardIndexWarmerService.java`：`onPreWarm` / `onPostWarm` / `stats` 的计数与耗时。
- `server/src/main/java/org/opensearch/indices/IndicesBitsetFilterCache.java`：`BitSetProducerWarmer` 的 nested 过滤与 bitset 加载。
- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`RefreshWarmerListener.accept` 的 refresh 回调接线。
- `server/src/main/java/org/opensearch/index/engine/Engine.java`：`Warmer` 函数接口。
- `server/src/main/java/org/opensearch/index/IndexService.java`：`engineWarmer` lambda 的接线位置。
- `server/src/main/java/org/opensearch/index/engine/MergedSegmentWarmer.java`：`warm` / `shouldWarm` / `publishMergedSegment` 的段复制预热。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：`INDEX_WARMER_ENABLED_SETTING` 总开关。

## 参考

- [OpenSearch 官方文档：warmer 与 eager global ordinals](https://docs.opensearch.org/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：IndexReaderWarmer 与合并回调](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

Segment warmer 体现的是"把惰性结构的构建成本从请求路径挪到后台"这一通用优化范式，与主核 `engine/db/` 的预取与缓存预热思路同构，但落点不同：主核在页加载时预读相邻页、在检查点时预热索引页；OpenSearch 在 refresh 后预热全局序数与 bitset——两者都在"可预见的贵操作发生前"提前付账，只是主核预的是 IO 页，warmer 预的是查询索引结构。

对 AI 向量检索有一条直接启示：向量字段的 HNSW 图或 IVF 质心若也是惰性加载，首次 kNN 查询会有类似冷启动抖动——这正是 warmer 模式可复用的地方。理解 warmer 的两条关键设计——"挂在可见性交接之后而非之前"与"预热失败不阻断主流程"——才能在设计检索服务的缓存预热时避开两个常见坑：一是在数据还没可见时就预热，预热了旧 reader；二是把预热做成强依赖，失败反而拖垮写入或合并。对 agent 系统而言，这条原则可以推广为：**任何"可预见的贵计算"都该有一个尽力而为的后台预热位，但绝不能让它成为正确性路径上的强依赖**。
