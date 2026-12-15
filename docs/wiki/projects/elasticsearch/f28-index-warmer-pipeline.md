---
project: elasticsearch
feature: index-warmer-pipeline
title: Segment 的 warmer（续）：reader 缓存键与双层预热开关
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/IndexService.java
    symbols: [IndexService, warmer, createShard]
  - path: server/src/main/java/org/elasticsearch/index/IndexWarmer.java
    symbols: [IndexWarmer, warm, Listener, TerminationHandle, FieldDataWarmer, shouldWarmGlobalOrdinals, warmReader, NO_WAIT]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [RefreshWarmerListener, accept, getMergedSegmentWarmer, setReaderPooling, BiConsumer]
  - path: server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java
    symbols: [BitsetFilterCache, createListener, BitSetProducerWarmer, getAndLoadIfNotPresent, loadedFilters, INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING, onClose, onRemoval, buildFiltersCache]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, INDEX_WARMER_ENABLED_SETTING, isWarmerEnabled, setEnableWarmer]
  - path: server/src/main/java/org/elasticsearch/index/mapper/MapperService.java
    symbols: [MapperService, getEagerGlobalOrdinalsFields]
  - path: server/src/main/java/org/elasticsearch/index/warmer/ShardIndexWarmerService.java
    symbols: [ShardIndexWarmerService, onPreWarm, onPostWarm, stats]
---

# Segment 的 warmer（续）：reader 缓存键与双层预热开关

## 先讲个场景

上一页讲了 warmer 在 refresh 拿到新 reader 时把全局序数和 bitset 提前算好，但有个细节没展开：这些预热出来的结构到底挂在哪个键上，为什么换一个 reader 就得重算一遍，以及为什么有些索引明明打开了 warmer 却什么都没热。答案藏在两层开关与两级缓存键里。`IndexService` 建分片时把一个 `Engine.Warmer` lambda 塞进 engine 配置，lambda 里先取分片再调 `IndexWarmer.warm`；这是 warmer 与分片生命周期绑定的起点。`IndexWarmer.warm` 里两道返回检查——分片 CLOSED、`index.warmer.enabled` 为 false——把大多数"看起来开了其实没跑"的情况解释清楚。而 bitset 那条线还多一道 `index.load_fixed_bitset_filters_eagerly`：关闭它，`BitSetProducerWarmer` 直接返回 `NO_WAIT`，连任务都不派。再往下，`BitsetFilterCache` 用 `IndexReader.CacheKey` 作外层键、`Query` 作内层键，reader 关闭时 `onClose` 失效整个外层条目。理解这条链，就理解了 warmer 为什么是"每代 reader 一次"的成本，而不是"一次配置永久有效"的优化。对使用者来说，最直观的现象是同一个聚合查询在 refresh 后的第一秒偏慢、随后变快——这正是 warmer 把一次性构建挪到后台的痕迹。

<figure class="wiki-viz" data-viz="es-warpipe-position" data-kind="flow-chart" data-title="warmer 在 reader 交付搜索前的挂载与执行位置"></figure>

## 一句话职责

warmer 管线的职责是：在 reader 交付搜索之前，通过可切换的监听器列表把全局序数与 bitset 结构预建到缓存里，用 reader 缓存键保证它们不跨代泄漏。

## 机制是什么

### 挂载点在建分片时完成

`IndexService.createShard` 里造 `final Engine.Warmer engineWarmer = (reader) -> {...}`：先 `getShardOrNull(shardId.getId())`，非空才 `warmer.warm(reader, shard, IndexService.this.indexSettings)`。分片还没建好时拿到 null，lambda 直接跳过——这是创建过程中的时序防护。`IndexService` 构造期根据配置决定 `warmer` 字段：能建时是 `new IndexWarmer(threadPool, indexFieldData, indexSettings, bitsetFilterCache.createListener(threadPool))`，不能建时置 null。字段为 null 意味着连监听器列表都不存在，后续所有 warm 调用都为空转。

### RefreshWarmerListener 是窄适配器

`InternalEngine.RefreshWarmerListener` 实现 `BiConsumer<ElasticsearchDirectoryReader, ElasticsearchDirectoryReader>`，构造时从 `engineConfig.getWarmer()` 取 warmer。`accept(reader, previousReader)` 只在 warmer 非空时调 `warmer.warm(reader)`；抛异常时若引擎未关闭就记一条 "failed to prepare/warm" 的 warn，关闭期间的失败被静默吞掉，避免关闭流程被 warmer 拖住。这个监听器挂在 reader 管理器的刷新回调上，于是每次 refresh 产出新 reader 都会自动走一遍预热——warmer 不需要查询侧任何配合。

### 三层开关的层级关系

第一层是 `index.warmer.enabled`（`INDEX_WARMER_ENABLED_SETTING`），索引级、动态、默认 true，`isWarmerEnabled()` 读它，`setEnableWarmer` 支持运行时改。第二层是 `shouldWarmGlobalOrdinals(indexSettings)`：无状态模式要求节点有 SEARCH_ROLE，有状态模式恒 true。第三层是 `INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING`（`index.load_fixed_bitset_filters_eagerly`，默认 true），无状态模式同样要求 SEARCH_ROLE。三层叠加后，只有真正承担搜索角色的节点才会为跨字段与嵌套过滤付预热成本。

### Listener 列表决定预热内容

`IndexWarmer` 构造时先 `shouldWarmGlobalOrdinals(indexSettings)`，为真就把 `FieldDataWarmer` 放在列表首位，再 `Collections.addAll(list, listeners)` 把外部 Listener（bitset 的那个）追加进来，最后 `Collections.unmodifiableList`。列表顺序即预热顺序，但两者互不依赖：每个 Listener 各自派异步任务并返回一个 `TerminationHandle`，`warm` 集中 await 所有 handle。这种"派发与等待解耦"是整条管线的节奏，也是它能在 reader 交付前形成一个明确完成点的原因。

### 全局序数预热的真实动作

`FieldDataWarmer.warmReader` 从 `mapperService.getEagerGlobalOrdinalsFields()` 拿字段清单，收进 `Map<String, MappedFieldType>`，按数量建 `CountDownLatch`。每个字段在 WARMER 线程池里做三件事：`indexFieldDataService.getForField(fieldType, FieldDataContext.noRuntimeFields(...))` 拿 IndexFieldData、`ifd.loadGlobal(reader)` 构建全局序数、若 `reader.leaves()` 非空再 `global.load(reader.leaves().get(0))` 真正加载第一个叶子。捕获的异常只记 warn，`finally` 里 countDown，返回 `() -> latch.await()`。

### bitset 预热按段与查询的乘积派活

`BitSetProducerWarmer.warmReader` 先检查 reader 是否属于本索引、开关是否打开，任一不满足返回 `NO_WAIT`。然后收待热查询集合：只有 `nestedLookup != NestedLookup.EMPTY` 时才加入 `Queries.newNonNestedFilter(...)` 与所有 nested parent filters——没有嵌套字段的索引压根没有需要热的东西。`CountDownLatch` 的数量是 `reader.leaves().size() * warmUp.size()`，双重循环对每个叶子、每个查询派一个任务调 `getAndLoadIfNotPresent`。这解释了为什么嵌套索引的预热耗时随段数线性增长。

### 两级缓存键决定生命周期

`BitsetFilterCache.loadedFilters` 是 `Cache<IndexReader.CacheKey, Cache<Query, Value>>`。外层键来自 `context.reader().getCoreCacheHelper().getKey()`，与 core reader 的生命周期绑定；内层按 Query 索引 BitSet。首次取某个 core key 时 `computeIfAbsent` 建内层缓存并给 core reader 挂 `addClosedListener(BitsetFilterCache.this)`，reader 关闭触发 `onClose` 把外层条目失效；`onRemoval` 再对每个 Value 调 `listener.onRemoval(shardId, bitset)` 通知内存记账。`loadedFilters` 用懒初始化 `buildFiltersCache()` 创建，因为空 Cache 本身就很重，不用这个缓存的索引不该付这份堆内存。

<figure class="wiki-viz" data-viz="es-warpipe-timeline" data-kind="timeline-gantt" data-title="预热任务与首个查询在时间轴上的关系"></figure>

## 数据结构长什么样

### IndexWarmer 的最小接口

`IndexWarmer` 只有一个字段 `List<Listener> listeners`。`Listener` 接口单方法 `TerminationHandle warmReader(IndexShard, ElasticsearchDirectoryReader)`；`TerminationHandle` 单方法 `awaitTermination() throws InterruptedException`，并有静态 `NO_WAIT = () -> {}`。两个接口都极窄，让派活与等待解耦。构造期 `shouldWarmGlobalOrdinals` 决定 FieldDataWarmer 是否入列，外部 Listener 由调用方在构造时传入——`IndexService` 传的是 `bitsetFilterCache.createListener(threadPool)`，它返回一个新的 `BitSetProducerWarmer`。

### 分片统计的三件套

`ShardIndexWarmerService` 用 `CounterMetric current` 记当前在跑的 warmer 数、`MeanMetric warmerMetric` 记耗时与次数。`onPreWarm()` 做 `current.inc()`，`onPostWarm(tookInNanos)` 做 `current.dec()` 并 `warmerMetric.update(took)`，`stats()` 产出 `WarmerStats(current.count(), warmerMetric.count(), NANOSECONDS.toMillis(warmerMetric.sum()))`。这三项暴露成 `warmer.current`、`warmer.total`、`warmer.total_time`，让运维能分辨"当前有 warmer 在跑"与"warmer 从未跑过"。

### bitset 开关与角色判定

`INDEX_LOAD_RANDOM_ACCESS_FILTERS_EAGERLY_SETTING` 是索引级布尔设置，默认 true。`shouldLoadRandomAccessFiltersEagerly(settings)` 先读该设置，无状态模式再叠加 `DiscoveryNode.hasRole(nodeSettings, SEARCH_ROLE)`，有状态模式直接返回设置值。这个开关在 `BitsetFilterCache` 构造期就固定下来，不在每次 warm 时重读——它决定 Listener 是否会派活，而不是决定某个查询能否用 bitset。

### 待热查询的来源

嵌套查询来自 `MapperService.mappingLookup().nestedLookup()`。`Queries.newNonNestedFilter(indexVersionCreated)` 生成"非嵌套文档"过滤，加上 `nestedLookup.getNestedParentFilters().values()` 里的每个父过滤，构成 `warmUp` 集合。没有嵌套字段时集合为空，latch 计数为零，虽然仍会构造 Listener 但不会产生任何异步任务，成本接近零。

### Value 与内存记账

`BitsetFilterCache.Value` 只包两个字段：`BitSet bitset` 与 `ShardId shardId`。首次加载时 `listener.onCache(shardId, value.bitset)` 通知缓存监听器增加字节统计；移除时 `onRemoval` 对每个 Value 调 `listener.onRemoval(shardId, value.bitset)`。字节统计挂在分片级，所以同一个 core reader 被多个分片共享时（例如全局序数场景）也不会把账算到错误分片上。

### merged-segment warmer 的 reader pooling

`InternalEngine` 建 IndexWriter 时取 `engineConfig.getMergedSegmentWarmer()`，非空就先 `iwc.setReaderPooling(true)` 再 `iwc.setMergedSegmentWarmer(mergedSegmentWarmer)`。注释明确：Lucene 在 reader pooling 关闭时会静默跳过 merged segment warmer，虽然默认开启且第一次 `DirectoryReader.open(writer)` 也会打开它，但这里显式设 true 是为了"让 warmer 在上述默认或设置变化时仍能工作"。这是对底层默认值的主动防守。

### 线程池与并发单位

`FieldDataWarmer` 与 `BitSetProducerWarmer` 都从 `threadPool.executor(ThreadPool.Names.WARMER)` 取执行器。全局序数的并发单位是字段，bitset 的并发单位是（叶子 × 查询）。两个 Listener 共用同一个池，所以一个有很多 eager_global_ordinals 字段又有嵌套过滤的索引，在 refresh 时会往 WARMER 池里塞两类任务，彼此竞争线程——这是预热总耗时不低时的常见来源。

### WarmerStats 的读出口径

`ShardIndexWarmerService.stats()` 把三个内部量转成 `WarmerStats`：`current` 取自 `CounterMetric.count()`，是瞬时并发数；`total` 取自 `MeanMetric.count()`，是累计 warmer 次数；`totalTimeInMillis` 把 `MeanMetric.sum()` 从纳秒转成毫秒。REST 层再按主分片与副本分别汇总成 `warmer.*` 与 `pri.warmer.*` 两组列，所以同一个索引看到两组数字时不要相加——它们是同一批分片的两个视角。

<figure class="wiki-viz" data-viz="es-warpipe-cache-state" data-kind="state-diff" data-title="预热前后首次查询读取路径的差异"></figure>

## 怎么实现的

### 第一步：建分片时构造 warmer

`IndexService` 构造期建 `IndexWarmer`：`new IndexWarmer(threadPool, indexFieldData, indexSettings, bitsetFilterCache.createListener(threadPool))`。`createListener` 返回一个 `BitSetProducerWarmer`，它用 WARMER 线程池执行器。构造期就决定列表内容，运行时不再改变——`index.warmer.enabled` 的开关作用在 warm 调用时，而不是构造时。

### 第二步：挂 Engine.Warmer lambda

`createShard` 里把 lambda 传给 engine 配置。refresh 拿到新 reader 时 `RefreshWarmerListener.accept` 调 `warmer.warm(reader)`，lambda 再 `getShardOrNull` 取分片并调 `IndexWarmer.warm(reader, shard, settings)`。分片不存在（正在创建或已移除）时跳过，这条判空是生命周期防护，不是错误处理。

### 第三步：两道前置检查

`IndexWarmer.warm` 先看 `shard.state() == IndexShardState.CLOSED` 返回，再看 `settings.isWarmerEnabled() == false` 返回。两道检查都在 `onPreWarm()` 之前，因此关掉 warmer 不会让 current 计数增加——统计里"current=0 且 total 不涨"就是开关关闭的明确信号。

### 第四步：收集 handle 并派活

`warm` 遍历 listeners，把每个 `listener.warmReader(shard, reader)` 返回的 handle 收进 `terminationHandles`。此时异步任务已在线程池排队或运行，但 warm 还没返回。不做预热时 Listener 返回 `NO_WAIT`，handle 是空操作，集中 await 阶段直接跳过。

### 第五步：集中等待

`for (TerminationHandle handle : terminationHandles) handle.awaitTermination()`。捕获 `InterruptedException` 时设回中断标志、记 warn 并 break——剩余 handle 不再等，但已派出的任务不会取消，它们会在 finally 里 countDown。这个"等待可中断、任务不可取消"的语义在关闭路径上尤其重要。

### 第六步：统计与断言

`warm` 用 `System.nanoTime()` 量出 took，调 `onPostWarm(took)` 减 current 并累加耗时。reader 交给搜索前，`assertSearcherIsWarmedUp` 用 `isWarmedUp` 标志断言外部 reader 已过 warmer——这条断言让"warmer 不可跳过"成为运行期保证，而不是文档约定。

### 第七步：core reader 关闭时回收缓存

reader 关闭回调 `onClose(ownerCoreCacheKey)` 对 `loadedFilters` 调 `invalidate(key)`，触发 `onRemoval` 遍历内层缓存的每个 Value，通知监听器减掉对应字节数。warmer 提前塞进来的 Query 因此不会跨 reader 泄漏——这是"预热不改持久状态"在缓存层的落实，也是为什么每次新 reader 都要重算一遍。

## 一次操作里数据怎么变

跟踪一次 refresh 后 warmer 与首个查询的状态变化。

| 步 | warmer 侧 | 查询侧 |
|---|---|---|
| 0 | refresh 产出新 reader | 查询还没到 |
| 1 | `onPreWarm()` current+1 | — |
| 2 | FieldDataWarmer 按字段派任务 | — |
| 3 | BitSetProducerWarmer 按叶子×查询派任务 | — |
| 4 | 集中 awaitTermination | 若此时查询到，可能撞上正在构建的结构 |
| 5 | `onPostWarm(took)` 记耗时 | — |
| 6 | reader 标记 isWarmedUp | 首查询命中已加载缓存 |
| 7 | core reader 关闭触发 onClose | 缓存失效、字节统计回退 |

### 预热不改段文件

全局序数与 bitset 都是 reader 生命周期内的内存结构，不写回 Lucene 段文件。refresh 之外没有额外磁盘 IO，代价是每次新 reader 都要重建——这正是它挂在 refresh 回调而不是建索引时做一次的原因。

### 首查询的快与慢

没有 warmer 时，第一个查询触发 `loadGlobal` 与 bitset 构建，延迟包含一次性成本；有 warmer 时，这些在 reader 交付前完成，查询命中已有缓存。warmer 没有减少总工作量，只是把成本从用户请求路径移到后台。若查询恰好在 await 阶段到达，它可能撞上仍在构建的结构，所以"完全无抖动"只在 warm 完成之后成立。

### 中断时的半成品

`awaitTermination` 被中断只停止等待，已派出的任务继续跑完并 countDown。`isEngineClosed` 标志压掉关闭期间的 warn，避免噪音。这意味着关闭中可能仍有任务在跑，但它们访问的是即将关闭的 reader，不会污染新 reader 的缓存。

### 三层开关的实际效果

`index.warmer.enabled=false` 让整个 warm 在两道前置检查处返回，统计完全不动；`index.load_fixed_bitset_filters_eagerly=false` 让 bitset Listener 直接 `NO_WAIT`，全局序数仍热；`eager_global_ordinals` 未开的字段不会进预热清单。三层分别控制"整条管线"、"bitset 一支"、"具体字段"，互不覆盖。

### 无状态节点的角色裁剪

无状态模式下，`shouldWarmGlobalOrdinals` 与 `shouldLoadRandomAccessFiltersEagerly` 都要求 SEARCH_ROLE。只有搜索节点会预热，索引节点省下 CPU 与内存——这与无状态架构里读写角色分离的分工一致。

### 统计数字反映成本

`warmer.total` 高而 `warmer.total_time` 低，说明预热任务轻、每次很快；`total_time / total` 偏高则说明全局序数或 bitset 构建昂贵，此时应确认 `eager_global_ordinals` 只开在真正需要的字段、嵌套过滤是否真的必要。这些数字是判断"预热是否划算"的直接依据。

## 关键取舍

### 首查询延迟 vs 后台开销

warmer 把一次性构建成本挪到 refresh 路径，用后台 CPU 换查询延迟稳定。对全局序数这类昂贵结构通常划算；对几乎不聚合的索引，用户可以用开关关掉。

### 全量预热 vs 按需

只有显式开启 `eager_global_ordinals` 的字段和有嵌套过滤的索引才预热，其余走懒加载。配置换取"预热范围可控"，避免对所有字段无差别构建。

### reader 缓存键 vs 持久状态

缓存绑在 core reader 的键上，关闭即失效。好处是预热不会引入磁盘 IO 与一致性问题；代价是每代 reader 都要重算，刷新越频繁预热越频繁。

### 专用线程池 vs 搜索池

warmer 用独立 WARMER 池，不抢查询线程；但两类任务共用同一池，彼此竞争。这是隔离度与内部资源竞争之间的权衡。

### 底层默认值 vs 显式防守

merged-segment warmer 依赖 reader pooling，ES 显式设 true 防止底层默认变化悄悄关掉功能。宁可多写一行配置，也不让不可见的默认改变破坏预热。

## 边界与常见误解

**误解一：以为 warmer 预热的是稀疏字段。** 实仓里预热的是 `eager_global_ordinals` 字段与嵌套 bitset，与稀疏字段无关；本页按源码纠正了选题措辞。

**误解二：以为 warmer 会写段文件。** 不会。全局序数与 bitset 都是 reader 生命周期内的内存结构。

**误解三：以为 `index.warmer.enabled=false` 后统计仍在涨。** 不会。两道前置检查在 `onPreWarm()` 之前，关掉后 current 与 total 都不动。

**误解四：以为关掉 `index.load_fixed_bitset_filters_eagerly` 会关掉全部预热。** 不会。它只让 bitset Listener 返回 `NO_WAIT`，全局序数仍按字段预热。

**误解五：以为 `NO_WAIT` 表示出错。** 它表示该 Listener 无需预热，handle 是空操作。

**误解六：以为 `awaitTermination` 被中断会取消任务。** 不会。它只停止等待，已派出的任务继续跑完。

**误解七：以为 bitset 缓存按分片隔离。** 不是。外层键是 `IndexReader.CacheKey`，随 core reader 生命周期；分片信息记在 Value 里用于统计。

**误解八：以为合并段 warmer 与 top warming 是同一处。** 不是。前者作用于 Lucene 合并产出的段，走 `IndexWriter` 配置；后者作用于 refresh reader，走 `IndexWarmer`。

**误解九：以为 `loadedFilters` 在构造时就分配。** 它懒初始化，因为空 Cache 本身很重，不用 bitset 缓存的索引不该付这份内存。

**误解十：以为 `warmer.total` 随查询次数增长。** 它由 `onPostWarm` 累加，反映的只是 warm 调用的次数（通常等于 refresh 中产出新 reader 的次数），与查询量无关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/IndexService.java` | `createShard` / `warmer` | 建分片挂 Engine.Warmer 与构造监听器列表 |
| `server/src/main/java/org/elasticsearch/index/IndexWarmer.java` | `warm` / `Listener` / `TerminationHandle` | 前置检查、派发与集中等待 |
| `server/src/main/java/org/elasticsearch/index/IndexWarmer.java` | `FieldDataWarmer` / `shouldWarmGlobalOrdinals` | 全局序数预热与角色裁剪 |
| `server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java` | `BitSetProducerWarmer` / `getAndLoadIfNotPresent` | bitset 按段与查询预热 |
| `server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java` | `loadedFilters` / `onClose` / `onRemoval` | 两级缓存键与回收 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `INDEX_WARMER_ENABLED_SETTING` | 总开关默认值与动态更新 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `RefreshWarmerListener` / `setReaderPooling` | refresh 触发与合并段预热防守 |
| `server/src/main/java/org/elasticsearch/index/warmer/ShardIndexWarmerService.java` | `onPreWarm` / `onPostWarm` | 当前数与耗时统计 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`IndexWarmer`、`BitsetFilterCache`、`IndexService` 的源码出处。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.warmer.enabled` 与 `index.load_fixed_bitset_filters_eagerly` 的官方说明。

## 与主核 / AI 的关系

warmer 管线的本质是"在就绪阶段把懒加载成本付掉，并用缓存键约束生命周期"。五条可迁移经验：

1. **就绪阶段做预热。** reader 交付前构建好已知会被用的结构，让首查询延迟稳定。
2. **开关分层。** 整条管线、某一支 Listener、具体字段三层独立控制，互不覆盖。
3. **派发与等待解耦。** Listener 返回 handle、调用方集中 await，让异步预热有明确的完成点。
4. **缓存键绑定生命周期。** 预热结果挂在 reader 的 core key 上，关闭即失效，避免跨代泄漏。
5. **底层默认值显式防守。** 依赖 reader pooling 的 warmer 显式设 true，防止底层默认变化悄悄关掉功能。
