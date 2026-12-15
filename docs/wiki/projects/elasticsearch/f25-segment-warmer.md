---
project: elasticsearch
feature: segment-warmer
title: Segment 的 warmer：reader 上线前预热全局序数与 bitset 过滤
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/IndexWarmer.java
    symbols: [IndexWarmer, warm, Listener, TerminationHandle, FieldDataWarmer, shouldWarmGlobalOrdinals, warmReader]
  - path: server/src/main/java/org/elasticsearch/index/IndexService.java
    symbols: [IndexService, warmer]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [RefreshWarmerListener, accept, getMergedSegmentWarmer, setReaderPooling]
  - path: server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, mergedSegmentWarmer, getMergedSegmentWarmer]
  - path: server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java
    symbols: [BitsetFilterCache, createListener, BitSetProducerWarmer, warmReader]
  - path: server/src/main/java/org/elasticsearch/index/warmer/ShardIndexWarmerService.java
    symbols: [ShardIndexWarmerService, onPreWarm, onPostWarm, stats]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, INDEX_WARMER_ENABLED_SETTING, isWarmerEnabled]
  - path: server/src/main/java/org/elasticsearch/index/mapper/MapperService.java
    symbols: [MapperService, getEagerGlobalOrdinalsFields]
---

# Segment 的 warmer：reader 上线前预热全局序数与 bitset 过滤

## 先讲个场景

一个索引刚做完 refresh，新的段对搜索可见了。第一个查询打进来，却发现它比后续同样的查询慢得多——慢在第一次要现场构建全局序数、第一次要现场加载 bitset 过滤位图。这些结构不写在段文件里，是 reader 打开后按字段和查询懒加载出来的；谁第一个用到，谁付这笔一次性成本。 warmer 就是在 reader 交给搜索之前，先把这些已知会被用到的结构算好，把抖动从"用户的第一个查询"挪到"reader 上线的那一刻"。源码里这条路径叫 top warming：`IndexService` 建分片时把一个 `Engine.Warmer` 塞进 engine 配置，refresh 拿到新 reader 时 `RefreshWarmerListener` 调它，它再把活派给 `IndexWarmer` 的各个 Listener。理解这条链，就理解了为什么 warmer 不在段文件里留下痕迹，却能显著改变首次查询的延迟分布——它预热的是 reader 生命周期内的内存缓存，而不是把结构固化进索引。值得注意的是，这条链路对查询是透明的：用户既不需要在查询里指定是否用 warmer，也不会在结果里看到它的痕迹，唯一的观测入口是 `_cat/indices` 里的 warmer 统计列。

<figure class="wiki-viz" data-viz="es-warmer-position" data-kind="flow-chart" data-title="warmer 在 reader 上线前的执行位置"></figure>

## 一句话职责

warmer 的职责是：在新 reader 交给搜索之前，按配置预热全局序数字段与 bitset 过滤等懒加载结构，让第一个查询不必付一次性构建成本，并把耗时记入分片统计。

## 机制是什么

### 两条相遇的 warmer 路径

源码里有两条容易混淆的预热路径。第一条是 top warming：`IndexService.createShard` 里造一个 `Engine.Warmer` lambda，调 `IndexWarmer.warm(reader, shard, settings)`；它挂在 `InternalEngine.RefreshWarmerListener` 上，每次 refresh 拿到新 reader 就触发。第二条是 merged-segment warmer：Lucene 的 `IndexWriter.IndexReaderWarmer`，由 `EngineConfig.getMergedSegmentWarmer()` 提供，`InternalEngine` 建 IndexWriter 时用 `iwc.setMergedSegmentWarmer` 装上。本章主轴是第一条——它才是"按字段预热"。两条路径共用同一个 `Engine.Warmer` 类型，但触发时机与加载内容不同。

### warmer 挂在 refresh 监听链上

`InternalEngine.RefreshWarmerListener` 是一个 `BiConsumer<ElasticsearchDirectoryReader, ElasticsearchDirectoryReader>`，`accept` 里若 `warmer != null` 就调 `warmer.warm(reader)`，异常只在引擎未关闭时记 warn。它挂在 reader 管理器刷新时调用——`InternalEngine` 里 `assertSearcherIsWarmedUp` 用 `isWarmedUp` 标志断言外部 reader 在交给搜索前已经过 warmer。这段断言是重要线索：warmer 不是可选的旁路优化，而是 reader 可见前的必经步骤。

### Listener 组合模式

`IndexWarmer` 持有一个不可变 `List<Listener>`。构造时先看 `shouldWarmGlobalOrdinals(indexSettings)`：为真就把 `FieldDataWarmer` 放进列表，再 `Collections.addAll` 追加外部传入的 Listener（其中就有 bitset 的 `BitSetProducerWarmer`）。`warm` 方法先检查分片是否 CLOSED、`settings.isWarmerEnabled()` 是否为真，任一不满足直接返回；否则 `onPreWarm()`、逐个 `listener.warmReader(shard, reader)` 收 `TerminationHandle`，再逐个 `awaitTermination()` 等待完成，最后 `onPostWarm(took)`。异步派发、集中等待是这套接口的核心节奏。

### 全局序数预热按字段遍历

`FieldDataWarmer.warmReader` 从 `indexShard.mapperService().getEagerGlobalOrdinalsFields()` 拿到所有开启 `eager_global_ordinals` 的字段类型，为每个字段建一个 WARMER 线程池任务：取 `IndexFieldData`（用 `FieldDataContext.noRuntimeFields` 排除运行时字段）、`loadGlobal(reader)`，若 reader 有叶子再 `global.load(reader.leaves().get(0))`。`CountDownLatch` 在 finally 里 countDown，返回的 handle 就是 `() -> latch.await()`。这段 loadGlobal 加 load 一个叶子是"真正构建"而非"仅创建对象"的证据。

### bitset 预热按段与查询的笛卡尔积

`BitsetFilterCache.BitSetProducerWarmer` 遍历 `reader.leaves()`，对每个叶子与每个待热查询调 `getAndLoadIfNotPresent(filter, ctx)`。待热查询来自嵌套字段过滤：`nestedLookup != EMPTY` 时加入 `Queries.newNonNestedFilter(...)` 与所有 nested parent filters，锁存数量是 `leaves.size() * warmUp.size()`。若索引不匹配或 `loadRandomAccessFiltersEagerly == false`，直接返回 `TerminationHandle.NO_WAIT`——这是又一层按需开关。

### merged-segment warmer 的特殊处理

`InternalEngine` 在装 mergedSegmentWarmer 时调 `iwc.setReaderPooling(true)`，注释解释：Lucene 在 reader pooling 关闭时会静默跳过 merged segment warmer，虽然默认开启且第一次 `DirectoryReader.open(writer)` 也会打开它，但这里显式设置只为"让 warmer 在上述默认改变时仍能工作"。这段注释说明 warmer 依赖 Lucene 的 reader 池，属于对底层行为的显式防守。

<figure class="wiki-viz" data-viz="es-warmer-timeline" data-kind="timeline-gantt" data-title="预热与首次查询的时间关系"></figure>

## 数据结构长什么样

### IndexWarmer 的监听器列表

`IndexWarmer` 的字段只有 `listeners` 一个 `List<Listener>`，构造完就 `Collections.unmodifiableList`。`Listener` 接口只有一个方法 `TerminationHandle warmReader(IndexShard indexShard, ElasticsearchDirectoryReader reader)`。`TerminationHandle` 也只有一个方法 `awaitTermination() throws InterruptedException`，并有静态 `NO_WAIT = () -> {}`。两个接口都极窄，让"派活"与"等待"解耦——这正是 timeline 图里两段分离的来源。构造期根据 `shouldWarmGlobalOrdinals` 决定是否把 FieldDataWarmer 排在列表首位，然后追加外部传入的 bitset listener；列表顺序即预热顺序，但互不依赖，因此可以并行执行。

### 分片侧统计的三件套

`ShardIndexWarmerService` 用 `CounterMetric current` 记当前在跑的 warmer 数、`MeanMetric warmerMetric` 记耗时与次数。`onPreWarm()` inc、`onPostWarm(tookInNanos)` dec 并累加耗时，`stats()` 产出 `WarmerStats(current.count(), warmerMetric.count(), NANOSECONDS.toMillis(sum))`。这三项分别对应 `_cat/indices` 的 `warmer.current`、`warmer.total`、`warmer.total_time` 列，用户能直接看到预热的频率与开销。

### 开关字段与内存记账

`IndexSettings.INDEX_WARMER_ENABLED_SETTING` 是 `index.warmer.enabled`，默认 true、动态、索引级；`isWarmerEnabled()` 读它。`warmerEnabled` 字段可变，`setEnableWarmer` 允许动态改。`shouldWarmGlobalOrdinals(settings)` 在无状态模式下要求节点有 SEARCH_ROLE 才预热，有状态模式恒 true——这是按节点角色裁剪预热范围。

### 全局序数字段的来源

`MapperService.getEagerGlobalOrdinalsFields()` 用 `mappingLookup.getMatchingFieldNames("*")` 过一遍所有字段，再 `filter(MappedFieldType::eagerGlobalOrdinals)` 留下开启的字段。`eager_global_ordinals` 是 keyword、flattened、text 等字段类型上的 `Parameter.boolParam`，默认 false。也就是说只有显式声明的字段才进预热清单，避免把所有字段的序数都算一遍。

### bitset 缓存的键与加载

`BitsetFilterCache` 用两层缓存：外层按 `IndexReader.CacheKey`（core cache key）索引一个 `Cache<Query, Value>`，内层按 Query 索引 Bitset。`getAndLoadIfNotPresent` 用 `computeIfAbsent` 懒加载并给 core reader 挂 `addClosedListener`。warmer 提前把 Query 塞进内层缓存，第一个查询就能命中 `computeIfAbsent` 的已有值，不再走构建路径。Value 里包着实际 BitSet 与 shardId，移除时 `onRemoval` 把字节数通知给 `ShardBitsetFilterCache` 做内存记账。

### 线程池与执行体

`FieldDataWarmer` 与 `BitSetProducerWarmer` 都用 `threadPool.executor(ThreadPool.Names.WARMER)`，即名为 warmer 的专用线程池。用专用池而非搜索池，是为了让预热不抢查询线程；代价是预热与查询并行时会争抢底层段数据结构的构建锁。

### 统计如何暴露给运维

`WarmerStats` 把分片侧的三件套转成可观测字段：`current` 是当前正在跑的 warmer 数、`total` 是累计执行次数、`totalTimeInMillis` 是累计耗时。REST 层 `RestIndicesAction` 与 `RestShardsAction` 分别把它们暴露成 `warmer.current`、`warmer.total`、`warmer.total_time` 以及主分片专属的 `pri.warmer.*` 列。用户由此能区分"当前没有 warmer 在跑"与"warmer 从未跑过"——前者 current=0 但 total 可能很大，后者 total 一直是 0。

### IndexReader 的缓存键层级

Bitset 缓存的外层键是 `IndexReader.CacheKey`，来自 `context.reader().getCoreCacheHelper().getKey()`；这个键与 core reader 的生命周期绑定。`getAndLoadIfNotPresent` 在 `computeIfAbsent` 首次创建内层缓存时给 core reader 挂 `addClosedListener(BitsetFilterCache.this)`，reader 关闭时触发 `onClose` 把对应条目从 `loadedFilters` 移除。warmer 提前填入的 Query 因此不会跨 reader 泄漏——这是"预热不改持久状态"在缓存层的具体落实。

<figure class="wiki-viz" data-viz="es-warmer-state" data-kind="state-diff" data-title="预热前后首次查询的读取路径"></figure>

## 怎么实现的

### 第一步：建分片时挂上 warmer

`IndexService.createShard` 造 `Engine.Warmer` lambda：`getShardOrNull(shardId.getId())` 拿到分片，非空就 `warmer.warm(reader, shard, indexSettings)`。分片还没建好时 reader 拿不到 warmer，lambda 用判空跳过——这是建分片过程中的时序防护。

### 第二步：refresh 拿到 reader 触发预热

`RefreshWarmerListener.accept(reader, previousReader)` 在 `warmer != null` 时调 `warmer.warm(reader)`。它挂在 reader 管理器的刷新回调上，所以每次 refresh  producing 新 reader 都会走一次。异常只在引擎没关闭时记 warn——分片关闭期间的预热失败被静默吞掉，避免关闭流程被 warmer 拖住。

### 第三步：两道前置检查

`IndexWarmer.warm` 先看 `shard.state() == IndexShardState.CLOSED` 返回，再看 `settings.isWarmerEnabled() == false` 返回。两个检查把"分片已关"与"用户关掉 warmer"两种情况挡在统计之外——`onPreWarm` 在这两步之后，因此关掉 warmer 不会让 current 计数增加。

### 第四步：收集所有 Listener 的 handle

`terminationHandles` 列表逐个收 `listener.warmReader(shard, reader)`。每个 Listener 自己决定要不要做工作：不做就返 `NO_WAIT`，做就派异步任务并返一个等待 handle。此时预热任务已经在线程池里跑，但 `warm` 还没返回。

### 第五步：集中等待完成

`for (TerminationHandle terminationHandle : terminationHandles) terminationHandle.awaitTermination()`。若被中断，设回中断标志、记 warn 并 break——中断时不再等剩余 handle，但已派出去的任务不会取消。这个"集中等待"让 `warm` 返回时所有预热已完成，随后的查询才能确定结构已就绪。

### 第六步：统计与关闭

`onPostWarm(took)` 把 current 减一、累加耗时到 warmerMetric。`assertSearcherIsWarmedUp` 用 `isWarmedUp` 标志验证外部 reader 已经过 warmer；这个断言在 `InternalEngine` 的 reader 获取路径里，是"warmer 不可跳过"的运行期保证。

### 第七步：merged-segment 的独立预热

`InternalEngine` 建 IndexWriter 时，若 `engineConfig.getMergedSegmentWarmer()` 非空，就 `iwc.setReaderPooling(true)` 再 `iwc.setMergedSegmentWarmer(...)`。这条路径作用于合并产生的新段，与 refresh 时的 top warming 并行存在，但同样遵循"段上线前先热"的原则。

## 一次操作里数据怎么变

跟踪一次 refresh 后 warmer 与首个查询的状态变化。

| 步 | warmer 侧 | 查询侧 |
|---|---|---|
| 0 | refresh 产出新 reader | 查询还没到 |
| 1 | `onPreWarm` current+1 | — |
| 2 | 派全局序数任务、bitset 任务 | — |
| 3 | 集中 awaitTermination | 若此时查询到，共享构建中的结构 |
| 4 | `onPostWarm` 记耗时 | — |
| 5 | reader 标记 isWarmedUp | 首个查询命中已加载缓存 |
| 6 | 无段文件改动 | 查询不再付一次性构建成本 |

### 预热不改段文件

warmer 构建的全局序数与 bitset 是 reader 生命周期内的内存结构，不写回 Lucene 段文件。因此 refresh 之外没有额外磁盘 IO，代价是每次新 reader 都要重建——这也是为什么它挂在 refresh 回调上，而不是建索引时做一次。

### 首次查询的快与慢

没有 warmer 时，第一个查询触发 `loadGlobal` 与 bitset 构建，延迟包含一次性成本；有 warmer 时，这些在 reader 交付前完成，查询命中已有缓存。warmer 没有减少总工作量，只是把成本从用户请求路径移到后台。

### 中断时的半成品

`awaitTermination` 被中断会 break，剩余 handle 不再等；已派出的任务继续跑完并 countDown。这意味着 warmer 返回时可能仍有任务在跑，但关闭路径用 `isEngineClosed` 标志压掉后续 warn，避免噪音。

### 开关的两层

`index.warmer.enabled` 是第一层总开关；`loadRandomAccessFiltersEagerly` 与 `shouldWarmGlobalOrdinals` 是第二层，按索引设置与节点角色裁剪具体预热项。两层叠加让无状态搜索节点之外的角色几乎不做无用预热。

### 关掉 warmer 后的查询路径

把 `index.warmer.enabled` 设为 false 并不会让查询失败，只是回到懒加载：第一次用到某字段全局序数或某嵌套 bitset 时由查询线程现场构建。延迟分布会重新出现首查询尖峰，但功能完全正确。这个性质让 warmer 成为一个纯性能优化开关——可以在延迟敏感时打开、在写入密集时关掉，而不需要担心数据正确性。

### 统计数字反映成本

一次预热的耗时记进 `warmer.total_time`，次数记进 `warmer.total`。若某索引 total 高但 total_time 低，说明预热任务轻、每次很快；若 total_time / total 偏高，则说明全局序数构建昂贵，此时更应确认 `eager_global_ordinals` 只开在真正需要的字段上。这些数字是判断"预热是否划算"的直接依据。

## 关键取舍

### 首查询延迟 vs 后台开销

warmer 把一次性构建成本挪到 refresh 路径，牺牲后台 CPU 换取查询延迟的稳定。对全局序数这类构建昂贵的结构，这笔交换通常划算；对几乎不聚合的索引，用户可以用开关关掉。

### 全量预热 vs 按需

只有显式开启 `eager_global_ordinals` 的字段和有嵌套过滤的索引才预热，其余走懒加载。这是用配置换取"预热范围可控"，避免对所有字段无差别构建。

### 专用线程池 vs 搜索池

warmer 用独立 WARMER 池，不抢查询线程；但预热与查询会争抢段结构的构建状态。这是隔离度与资源竞争之间的权衡。

### reader 池依赖 vs 显式防守

merged-segment warmer 依赖 Lucene 的 `setReaderPooling`，ES 显式设 true 防守 Lucene 默认值变化。宁可多写一行配置，也不让底层默认改变悄悄关掉预热。

## 边界与常见误解

**误解一：以为 warmer 预热的是稀疏字段。** 实仓里预热的是开启 `eager_global_ordinals` 的字段与嵌套过滤的 bitset，与稀疏字段无关；写这页时按源码纠正了选题措辞。

**误解二：以为 warmer 会写段文件。** 不会。全局序数与 bitset 都是 reader 生命周期内的内存结构。

**误解三：以为 warmer 只在建索引时跑一次。** 不。它挂在 refresh 回调上，每次新 reader 都跑一遍。

**误解四：以为 `index.warmer.enabled=false` 后统计仍有记录。** 不会。`onPreWarm` 在开关检查之后，关掉后 current 不增加。

**误解五：以为 `NO_WAIT` 表示出错。** 不是。它表示该 Listener 无需预热，handle 是空操作。

**误解六：以为 `awaitTermination` 被中断会取消任务。** 不会。它只停止等待，已派出的任务继续跑。

**误解七：以为 merged-segment warmer 与 top warming 是同一处。** 不是。前者作用于 Lucene 合并产出的段，走 `IndexWriter` 配置；后者作用于 refresh reader，走 `IndexWarmer`。

**误解八：以为所有节点都会预热全局序数。** 无状态模式下要求节点有 SEARCH_ROLE，其他角色跳过。

**误解九：以为 warmer 能减少总计算量。** 不能。它只是把一次性构建从用户请求挪到后台，总工作量不变，甚至多一次调度开销。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/IndexWarmer.java` | `warm` / `Listener` / `TerminationHandle` | 派发与集中等待的执行骨架 |
| `server/src/main/java/org/elasticsearch/index/IndexWarmer.java` | `FieldDataWarmer` / `shouldWarmGlobalOrdinals` | 全局序数字段预热与角色裁剪 |
| `server/src/main/java/org/elasticsearch/index/IndexService.java` | `warmer` | 建分片时挂上 Engine.Warmer |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `RefreshWarmerListener` / `getMergedSegmentWarmer` | refresh 触发与合并段预热 |
| `server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java` | `BitSetProducerWarmer` / `warmReader` | bitset 过滤的按段预热 |
| `server/src/main/java/org/elasticsearch/index/warmer/ShardIndexWarmerService.java` | `onPreWarm` / `onPostWarm` | 当前数与耗时统计 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `INDEX_WARMER_ENABLED_SETTING` | 总开关默认值与读取 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`IndexWarmer`、`BitsetFilterCache`、`InternalEngine` 的源码出处。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.warmer.enabled` 与 `eager_global_ordinals` 的官方说明。
- [Lucene 官方文档](https://lucene.apache.org/core/10_0_0/index.html)：IndexReaderWarmer 与 reader pooling 的说明。

## 与主核 / AI 的关系

warmer 的本质是"把懒加载成本从请求路径挪到就绪阶段"，这在任何带缓存的检索系统里都成立。五条可迁移经验：

1. **就绪阶段做预热。** reader 交付前构建好已知会被用的结构，让首查询延迟稳定。
2. **预热范围靠配置裁剪。** 只有显式开启的字段与有嵌套过滤的索引才预热，不做无差别构建。
3. **派发与等待解耦。** Listener 返回 handle、调用方集中 await，让异步预热有明确的完成点。
4. **预热不改持久状态。** 内存结构随 reader 生命周期重建，避免引入磁盘 IO 与一致性问题。
5. **底层默认值要做显式防守。** 依赖 reader pooling 的 warmer 显式设 true，防止底层默认变化悄悄关掉功能。
