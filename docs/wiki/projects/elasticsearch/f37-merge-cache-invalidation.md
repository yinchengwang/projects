---
project: elasticsearch
feature: merge-cache-invalidation
title: Merge 后的缓存失效：段核心键、关闭监听与两级缓存清理
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/common/lucene/ShardCoreKeyMap.java
    symbols: [ShardCoreKeyMap, add, doAdd, getCoreKeysForIndex, coreKeyToShard, indexToCoreKey, ClosedListener]
  - path: server/src/main/java/org/elasticsearch/indices/IndicesRequestCache.java
    symbols: [getOrCompute, Key, CleanupKey, cleanCache, onClose, invalidate, readerCacheKey, mappingCacheKey]
  - path: server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java
    symbols: [onClose, getAndLoadIfNotPresent, onRemoval, loadedFilters, QueryWrapperBitSetProducer, addClosedListener]
  - path: server/src/main/java/org/elasticsearch/indices/IndicesQueryCache.java
    symbols: [clearIndex, shardKeyMap, clearCoreCacheKey, getCacheSize, onRemoval]
---

# Merge 后的缓存失效：段核心键、关闭监听与两级缓存清理

## 先讲个场景

一次合并把十个旧段重写成一个新段。合并前，查询命中的缓存条目可能藏着"段 s3 的第 42 号文档匹配这个 filter"这样的结论；合并后 s3 已经不存在，文档搬进了新段 s11，它们的文档号也全变了。如果这些缓存条目继续被使用，查询会拿着旧段的位置去读新段，轻则漏结果，重则返回完全不相干的文档。Elasticsearch 的做法是让缓存条目的身份由"段的核心缓存键"决定：段是不可变的，所以一个 core cache key 唯一标识一批文档；段一旦被合并掉、reader 关闭，键随之失效，注册在段上的关闭监听器就会把相关缓存条目清掉。这里没有"显式通知每个缓存'某段被合并了'"这种耦合——合并只管产出新段、关闭旧段，缓存自己挂在段的生命周期上。理解这一页的关键是看清 core cache key 如何把段、分片与三级缓存串成一条失效链。

<figure class="wiki-viz" data-viz="es-mergebase-cache-path" data-kind="graph-relate" data-title="段变更到缓存失效的传递路径"></figure>

## 一句话职责

Merge 后缓存失效的职责是：用不可变段的核心缓存键作为缓存条目身份的一部分，在段 reader 关闭时由关闭监听器从映射表与各级缓存中摘除对应条目，保证新段上的查询不会读到旧段的位置结论。

## 机制是什么

### 核心缓存键是段的身份

Lucene 的 `IndexReader.CacheHelper.getKey()` 返回 `IndexReader.CacheKey`。段一旦不可变，这个键就能稳定标识"这一批文档及它们的编号"，不会因为 reader 被重新打开而变化。Elasticsearch 在多处借这个键做缓存身份：`ShardCoreKeyMap` 用它把段映射到 `ShardId`，`IndicesRequestCache.Key` 把它记作 `readerCacheKey`，`BitsetFilterCache` 用它作为外层 Map 的键。合并产出新段时，旧段 reader 最终被关闭，core key 随之失效——这就是失效信号的来源。

### 关闭监听器是失效的传送带

各缓存不互相通知，而是各自在段 reader 上注册 `ClosedListener`。`ShardCoreKeyMap.doAdd` 在把 coreKey 写进 `coreKeyToShard` 之前先 `cacheHelper.addClosedListener(listener)`，确保"任何看到映射已存在的线程，都能确信监听器已注册好"。`IndicesRequestCache.getOrCompute` 在首次见到某个 reader 时以 `CleanupKey` 注册 `cacheHelper.addClosedListener(cleanupKey)`。`BitsetFilterCache.getAndLoadIfNotPresent` 在 `filters.computeIfAbsent(coreCacheReader, ...)` 里注册 `cacheHelper.addClosedListener(BitsetFilterCache.this)`。三条监听链彼此独立，段关闭时一起被触发。

### 请求缓存的四要素身份

`IndicesRequestCache.Key` 由四个字段构成：`entity`（缓存实体，按 `getCacheIdentity()` 做相等比较）、`mappingCacheKey`（映射版本键）、`readerCacheKey`（段 core key）、`value`（请求 cache key 的字节）。四者都参与 `equals` / `hashCode`。因此段一换（readerCacheKey 变）或映射一变（mappingCacheKey 变），旧条目自然 miss——不需要显式删除也能保证正确性；显式清理只是为了及时回收内存。

### 映射变化靠"老化"而非关闭监听

`IndicesRequestCache.getOrCompute` 的注释解释了为什么 mapping 不用关闭监听器：映射 `MappingLookup` 没有引用计数，无法判断何时不再被使用；映射更新比 reader 关闭少得多，所以让旧映射的缓存条目自然老化即可。注释也承认只读索引上映射仍可能变化而 reader 永不关闭——这是一个已知的工程折衷，而不是疏漏。

### bitset 缓存的两级 Map

`BitsetFilterCache.loadedFilters` 是 `Cache<IndexReader.CacheKey, Cache<Query, Value>>`：外层按段 core key 分桶，内层按 `Query` 存 bitset。`getAndLoadIfNotPresent` 先取 `context.reader().getCoreCacheHelper()`，拿不到就抛 `IllegalArgumentException("Reader … does not support caching")`；再 `ShardUtils.extractShardId` 取分片，并检查 `index.equals(shardId.getIndex())`，不匹配抛"Trying to load bit set for index X with cache of index Y"。这些断言保证缓存桶不会被错索引的段污染。

### 查询缓存按索引批量清理

`IndicesQueryCache.clearIndex(index)` 走的是另一条路：它先 `shardKeyMap.getCoreKeysForIndex(index)` 拿到该索引所有活跃段的 core key，逐个 `cache.clearCoreCacheKey(coreKey)` 清掉文档号集合。然后检查 `cache.getCacheSize() == 0`——若连一个 DocIdSet 都不剩，再 `cache.clear()` 把"最近使用过的查询"也一起清掉。注释说明这个缓存同时存 filters 与 doc id sets，只按 core key 清只能清后者，索引级清空必须两步。

### 失效是"段生命周期事件"的副产品

把上述路径合起来看：合并提交新段集合 → 旧段 reader 不再被引用 → reader 关闭 → 三个 `ClosedListener` 同时触发 → `ShardCoreKeyMap` 摘除映射、`IndicesRequestCache.CleanupKey` 把清理任务入队、`BitsetFilterCache.onClose` 直接 invalidate 桶。这条链的启动者是 Lucene 的 reader 关闭，不是 ES 的合并模块。合并模块只需要让旧段成为垃圾，剩下交给引用计数与监听器。

<figure class="wiki-viz" data-viz="es-mergebase-cache-flow" data-kind="flow-chart" data-title="失效触发的判定"></figure>

## 数据结构长什么样

### ShardCoreKeyMap 的双表结构

`ShardCoreKeyMap` 持有两张表：`coreKeyToShard` 是 `ConcurrentHashMap<IndexReader.CacheKey, ShardId>`，`indexToCoreKey` 是 `HashMap<String, Set<IndexReader.CacheKey>>`。前者回答"这个段属于哪个分片"，后者回答"这个索引有哪些活跃段"。`add(LeafReader)` 先用 `reader.getCoreCacheHelper()` 取 coreKey，若 `coreKeyToShard.containsKey(coreKey)` 就直接返回——这个检查刻意放在 `synchronized` 块之前，避免绝大多数情况下拿锁。`doAdd` 在同步块里再次检查后，把 coreKey 加进索引对应的 HashSet，注册关闭监听器，最后才 `coreKeyToShard.put(coreKey, shardId)`。这个"最后写入映射"的顺序是正确性关键：别的线程只有看到映射存在才会跳过，而映射存在就代表监听器已经装好。

### 关闭监听器的清理闭包

`ShardCoreKeyMap.doAdd` 注册的 `IndexReader.ClosedListener` 是一个闭包，捕获了 `coreKey`、`shardId` 与 `index`。触发时它断言回调参数与捕获的 coreKey 相同，然后在 `synchronized (ShardCoreKeyMap.this)` 里从两张表同时摘除：`coreKeyToShard.remove(ownerCoreCacheKey)` 与 `coreKeys.remove(coreKey)`；若该索引的 set 空了，连 `indexToCoreKey` 的条目一起移除。`doAdd` 的 `finally` 还有补偿：若 `addClosedListener` 抛异常导致监听器没装上，就手动调一次 `listener.onClose(coreKey)` 回滚两张表——用一条路径处理"注册一半失败"的边界。

### IndicesRequestCache 的 Key 与 CleanupKey

`Key` 实现 `Accountable`，`ramBytesUsed()` 返回 `BASE_RAM_BYTES_USED + entity.ramBytesUsed() + value.length()`，让 `Cache` 能按字节做权重淘汰。`equals` 依次比 `mappingCacheKey`、`readerCacheKey`、`entity.getCacheIdentity()`、`value`，`hashCode` 用 31 递进组合这四项。`CleanupKey` 实现 `ESCacheHelper.ClosedListener`，只持 `entity` 与 `readerCacheKey`；它的 `equals` / `hashCode` 刻意**不包含** value，因此能作为"同一段上的所有请求"的通配匹配器——`cleanCache` 正是用它去扫全表。

### 待清理队列与两级清理标志

`IndicesRequestCache` 的 `keysToClean` 收集待处理项，`cleanCache()` 用两个局部集合分流：`currentKeysToClean` 放精确清理键，`currentFullClean` 放全量清理的实体身份。分流判据是 `cleanupKey.readerCacheKey == null || cleanupKey.entity.isOpen() == false`——`null` 表示 `clear(entity)` 发起的整体清理，分片已关闭同样按整体处理。然后遍历 `cache.keys()`：命中全量集合的直接 `iterator.remove()`，否则用 `currentKeysToClean.contains(new CleanupKey(...))` 精确匹配。最后 `cache.refresh()` 让淘汰权重重新计算。

### BitsetFilterCache 的桶与 Value

`loadedFilters` 是 `volatile Cache<IndexReader.CacheKey, Cache<Query, Value>>`，由 `buildFiltersCache()` 在 `synchronized` 方法里惰性构造，带 `RemovalListener<IndexReader.CacheKey, Cache<Query, Value>>`（即它自己）。`Value` 是静态内部类，持有 `BitSet bitset` 与 `ShardId shardId`——后者只为 `onRemoval` 上报统计用。`QueryWrapperBitSetProducer` 包住一个 `Query`，`getBitSet` 调 `getAndLoadIfNotPresent`，`equals` 只比内部 query、`hashCode` 用 `31 * getClass().hashCode() + query.hashCode()`，使相同查询跨段共享 producer。

### 取消传播相关的 Loader 状态

`IndicesRequestCache.compute` 的秘密在于区分"这次请求的加载失败"与"继承别人的取消"：`Loader` 有 `loaded` 与 `loadAttempted` 两个布尔，`isLoadAttempted()` 即使加载抛异常也为真，用来判断失败是否属于自己。`compute` 在捕获 `TaskCancelledException` 且自己没尝试加载过时，用 `watchForCancellation` 注册取消观察器并重试，最多 `MAX_INHERITED_CANCELLATION_RELOADS` 次，超限则 `cacheLoader.loadWithoutCaching()` 在缓存外加载。这段逻辑虽不直接处理段变更，却解释了"为什么清理期间并发请求不会拿到半个条目"。

## 怎么实现的

### 第一步：段登记时建立映射

`ShardCoreKeyMap.add(reader)` 是入口。`IndicesQueryCache` 的过滤包装里 `scorerSupplier(LeafReaderContext context)` 每次都调 `shardKeyMap.add(context.reader())`——也就是说映射表是靠查询路径 lazily 建立的，不依赖合并模块主动登记。取 coreKey 失败（`getCoreCacheHelper() == null`）抛 `IllegalArgumentException("Reader … does not support caching")`；`ShardUtils.extractShardId(reader)` 拿不到分片也抛异常。这种"在查询路径上登记"的设计让映射表只包含真正被查询过的段，避免为从未被访问的段维护状态。

### 第二步：注册关闭监听器的顺序

`doAdd` 的顺序是整个机制里最讲究的一段：先在同步块里把 coreKey 加进 `indexToCoreKey`，再注册 `ClosedListener`，最后才 put 进 `coreKeyToShard`。注释明确：把 core key 放进映射作为最后一步，是为了让"其他线程在同步块外看到映射已存在"这个事实蕴含"监听器已经注册"。如果顺序反过来，另一个线程可能在监听器尚未装好时就跳过登记，段关闭后映射就永远留在表里。`finally` 的补偿路径在注册失败时手动触发监听器，把刚加进 `indexToCoreKey` 的条目撤回。

### 第三步：段关闭触发映射摘除

段被合并掉后，旧 reader 的引用计数归零，Lucene 调用所有 `ClosedListener.onClose(ownerCoreCacheKey)`。`ShardCoreKeyMap` 的监听器从两张表同时删除；`getCoreKeysForIndex(index)` 用 `Set.copyOf(objects)` 返回快照，注释说明必须复制以免 `ConcurrentModificationException`——清理过程中表可能正被关闭监听器修改。`size()` 在断言开启时还会用 `assertSize()` 核对两张表数量一致，这是对"两张表始终同步"这条不变量的自检。

### 第四步：请求缓存命中判定

`getOrCompute` 用 `ESCacheHelper cacheHelper = ElasticsearchDirectoryReader.getESReaderCacheHelper(reader)` 取助手，构造 `Key(entity, mappingCacheKey, cacheHelper.getKey(), cacheKey)`，再 `cache.computeIfAbsent(key, cacheLoader, cancellationRegistrar)`。若 `cacheLoader.isLoaded()` 为真说明这次真的加载了 → `onMiss()`；否则 → `onHit()`。因为 Key 含 readerCacheKey 与 mappingCacheKey，合并产生的新段或映射更新都会自然 miss，不会读到旧段结论。这里命中判定完全由 Key 的相等性承担，没有额外的"是否过期"分支。

### 第五步：首次见到 reader 时挂钩子

`cacheLoader.isLoaded()` 分支里还有一段：`CleanupKey cleanupKey = new CleanupKey(cacheEntity, cacheHelper.getKey())`，若 `registeredClosedListeners.containsKey(cleanupKey)` 为假，就 `putIfAbsent` 并 `cacheHelper.addClosedListener(cleanupKey)`。这个"首次"判定按 (entity, reader) 去重：同一段的多个请求不会重复注册监听器。`registeredClosedListeners` 与 `keysToClean` 配合，让清理任务只入队一次。

### 第六步：段关闭触发请求缓存清理

`CleanupKey.onClose(cacheKey)` 只做两件事：从 `registeredClosedListeners` 移除自己，若移除成功就把自己加进 `keysToClean`。真正干活的是 `cleanCache()`：它把待清理项分成精确清理与全量清理两组，遍历 `cache.keys()` 摘除匹配项。`clear(CacheEntity entity)` 是另一入口，直接 `keysToClean.add(new CleanupKey(entity, null))` 再 `cleanCache()`——`null` 的 readerCacheKey 在全量集合判据里被识别为"清这个实体的所有条目"。`close()` 则 `cache.invalidateAll()` 一次清空。

### 第七步：bitset 缓存的按段失效

`BitsetFilterCache.getAndLoadIfNotPresent` 在 `filters.computeIfAbsent(coreCacheReader, key -> { cacheHelper.addClosedListener(this); return CacheBuilder...build(); })` 里装监听器。`onClose(ownerCoreCacheKey)` 直接 `loadedFilters.invalidate(ownerCoreCacheKey)` 把整个桶扔掉——桶里所有 Query → BitSet 条目一并失效。失效时 `RemovalListener.onRemoval(notification)` 遍历桶里每个 `Value`，调 `listener.onRemoval(value.shardId, value.bitset)` 让分片统计扣掉相应内存。通知里的 key 或 value 为 `null` 时直接返回，注释说是分片已被移除、统计本来就是 0。

### 第八步：bitset 的主动清空与预热

`clear(reason)` 打一条 debug 日志后 `loadedFilters.invalidateAll()`；`close()` 调 `clear("close")`。另有 `BitSetProducerWarmer` 实现 `IndexWarmer.Listener`，`warmReader(indexShard, reader)` 在索引属于本缓存时才干活，且 `loadRandomAccessFiltersEagerly == false` 时直接返回 `TerminationHandle.NO_WAIT`。这说明 bitset 缓存既支持段关闭的被动失效，也支持 warm 阶段的主动填充，两者围绕同一个 `loadedFilters` 表。

### 第九步：索引级清理的两段式

`IndicesQueryCache.clearIndex(index)` 先按索引拿活跃 core key 集合并逐个 `clearCoreCacheKey`，再在 `cache.getCacheSize() == 0` 时 `cache.clear()`。注释说明这两种数据（filters 与 doc id sets）必须用不同方式清：按 core key 清只影响 doc id sets；只有确认 DocIdSet 全没了，才意味着用户真想清空一切，这时才把最近使用的查询记录也清掉。`close()` 同样先断言 `shardKeyMap.size() == 0`、`shardStats.isEmpty()`、`stats2.isEmpty()`、`cache.inFlightPopulations.isEmpty()`，再 `cache.clear()`——用断言把"所有段都已关闭、所有监听器都已触发"这条前置条件钉死。

### 第十步：失效与映射更新的分工

三处缓存在映射变更上的处理并不一致：请求缓存把 mappingCacheKey 放进 Key，靠相等性让旧条目自然 miss，并用注释说明不做关闭监听是因为 `MappingLookup` 没有引用计数；bitset 缓存与查询缓存的 bitset 部分只按段 core key 失效，映射字段是否被删除要通过查询本身的 `Query` 变化体现。这种差异不是遗漏，而是各类缓存条目"身份粒度"不同：请求结果绑在"段 + 映射 + 请求字节"四元组上，bitset 只绑在"段 + Query"二元组上。

<figure class="wiki-viz" data-viz="es-mergebase-cache-state-diff" data-kind="state-diff" data-title="失效前后缓存命中情况"></figure>

## 一次操作里数据怎么变

跟踪一个段从被查询缓存、到被合并淘汰、再到缓存条目清除的全过程。

| 步 | 对象 | 状态变化 |
|---|---|---|
| 0 | 段 s3 | 文档 d 位于 s3，coreKey=k3 有效 |
| 1 | `ShardCoreKeyMap.add` | `coreKeyToShard[k3]=shard`，`indexToCoreKey[index]` 加入 k3 |
| 2 | `CleanupKey` | 首次查询 s3 时在 reader 上注册关闭监听器 |
| 3 | `BitsetFilterCache` | `loadedFilters[k3]` 桶建立，缓存若干 Query→BitSet |
| 4 | 请求缓存 | Key(entity, mappingKey, k3, bytes) 命中，返回缓存结果 |
| 5 | 合并 | 新段 s11 产出，s3 不再被引用 |
| 6 | reader 关闭 | 三个 `ClosedListener` 同时触发 |
| 7 | `ShardCoreKeyMap` | 从两张表移除 k3，索引的 core key 集合缩小 |
| 8 | `CleanupKey.onClose` | k3 对应的清理任务进入 `keysToClean` |
| 9 | `cleanCache()` | 扫描并移除所有 readerCacheKey==k3 的 Key |
| 10 | `BitsetFilterCache.onClose` | `loadedFilters.invalidate(k3)`，桶内 BitSet 全失效 |
| 11 | 后续查询 | 新段 coreKey=k11，四要素不同 → miss → 重新计算 |

### 失效是异步收尾，不是同步阻塞

`CleanupKey.onClose` 只把任务放进 `keysToClean`，真正扫描由 `cleanCache()` 完成。段关闭路径不会被全表扫描拖住——清理可以稍后做，但因为新段的 readerCacheKey 不同，即使清理尚未执行，后续查询也不会命中旧条目。正确性由 Key 的相等性保证，清理只负责内存回收。

### 全量清理与精确清理共用一套机制

`clear(entity)` 用 `new CleanupKey(entity, null)` 表示"这个实体的所有段都清"，`CleanupKey.onClose` 用具体 readerCacheKey 表示"只清这个段"。`cleanCache()` 用同一个分流判据处理两种意图，不需要两套代码。分片关闭时 `entity.isOpen() == false` 也会走全量路径，避免给已关闭分片逐段清理。

### 映射老化是有意的折衷

`IndicesRequestCache.getOrCompute` 的注释承认"只读索引上映射可能变化而 reader 永不关闭"，因此旧映射条目只能靠容量淘汰慢慢老化。这是用"映射变更罕见"换取"不必给 MappingLookup 加引用计数"的取舍——代价是短窗口内可能保留无用条目，收益是缓存结构不必感知映射对象的生命周期。

### 索引级清空的触发源

`clearIndex` 不是段关闭路径的一部分，而是运维显式请求或索引删除时调用。它借助 `ShardCoreKeyMap.getCoreKeysForIndex` 从索引名找到所有活跃段，再借 `clearCoreCacheKey` 清掉 Lucene 查询缓存中的文档号集合。这里的"两级"含义是：先按段清 DocIdSet，确认全空后再清 filters——两步缺一都会留下冗余。

### 断言把不变量写成代码

`IndicesQueryCache.close()` 的四条断言（shardKeyMap 空、shardStats 空、stats2 空、inFlightPopulations 空）与 `ShardCoreKeyMap.doAdd` 的"监听器先注册、映射后写入"顺序，都是在用结构保证替代运行时检查。如果所有监听器都正确触发，关闭时这些集合理应为空；断言为空等于在测试期验证整条失效链没有漏网。

### 关闭监听器的补偿路径

`doAdd` 的 `finally` 里，若 `addClosedListener` 失败，`addedListener` 仍为 false，代码手动调用 `listener.onClose(coreKey)` 并捕获 `IOException` 包装成运行时异常。这保证"监听器没装上"不会留下一个永远不被清理的映射条目——失败路径与正常路径走同一个清理闭包。

### 去掉重复监听器

`IndicesRequestCache` 用 `registeredClosedListeners.containsKey(cleanupKey)` 与 `putIfAbsent` 双重判定，确保同一 (entity, reader) 只注册一次。`CleanupKey` 的 `equals` 不含 value 字段，所以按实体身份与 readerCacheKey 就能精确去重；`onClose` 里 `registeredClosedListeners.remove(this)` 返回值非 null 才入队，同样防止重复清理任务。

### 查询缓存没有引用计数也会错

`ShardCoreKeyMap` 的类注释直接写"This is heavy. Avoid using this class unless absolutely required."——它维护两张表并给每段挂监听器，成本高。正因为昂贵，只有 `IndicesQueryCache.clearIndex` 这种"必须按索引找全部段"的场景才用它；`IndicesRequestCache` 与 `BitsetFilterCache` 都直接用 reader 上的 core key，不建全局映射。

<figure class="wiki-viz" data-viz="es-mergebase-cache-path" data-kind="graph-relate" data-title="段变更到缓存失效的传递路径"></figure>

## 关键取舍

### 靠键相等性保证正确 vs 靠显式失效

请求缓存把 readerCacheKey 放进 Key，段一换自然 miss；显式清理只负责内存。好处是即使清理延迟或漏掉，查询也不会返回旧段结果；代价是 Key 更宽、条目重复概率上升。bitset 缓存则显式 invalidate 整桶，换取更快的回收。

### 挂监听器 vs 让合并模块通知

监听器让缓存自己订阅段生命周期，合并模块无需知道有哪些缓存存在。好处是解耦；代价是每个段要挂多个监听器、关闭时要逐个触发，且 `ShardCoreKeyMap` 这种全局映射会变"重"。

### 精确清理 vs 全量清理

`CleanupKey` 按段精确清理，保留同实体其他段的条目；分片关闭或实体清除时按 `entity.isOpen()==false` / `readerCacheKey==null` 走全量。两种粒度共用一套 `cleanCache`，避免写两遍扫描逻辑。

### 映射老化 vs 引用计数

`MappingLookup` 没有引用计数，映射变化无法触发关闭监听，条目只能自然老化。这是拿"少量无用条目"换"更简单的映射生命周期"——在映射更新远少于段关闭的前提下是合理的。

## 边界与常见误解

**误解一：以为合并会主动通知缓存"我合并了"。** 不会。合并只产出新段、让旧段 reader 被回收；缓存通过挂在 reader 上的 `ClosedListener` 自己感知关闭。

**误解二：以为段关了缓存条目立刻从内存消失。** 不完全。`CleanupKey.onClose` 只是把清理任务入队，真正扫描由 `cleanCache()` 完成；但正确性不依赖即时清理，因为新段的 readerCacheKey 不同，旧条目不会被命中。

**误解三：以为映射更新会触发关闭监听。** 不会。`MappingLookup` 没有引用计数，`IndicesRequestCache` 靠 mappingCacheKey 进入 Key 让旧条目自然 miss，并注明只能靠老化回收。

**误解四：以为 `coreCacheHelper` 一定存在。** 不一定。`BitsetFilterCache.getAndLoadIfNotPresent` 与 `ShardCoreKeyMap.add` 都在它为 null 时抛 `IllegalArgumentException("Reader … does not support caching")`。

**误解五：以为 bitset 缓存按单个 Query 失效。** 不是。`onClose` 直接 `loadedFilters.invalidate(ownerCoreCacheKey)` 扔掉整个段桶，桶内所有 Query→BitSet 一起失效。

**误解六：以为 `clearIndex` 一次 `cache.clear()` 就够。** 不够。缓存同时存 DocIdSet 与 filters，先要按 core key 清 DocIdSet，只有 `getCacheSize() == 0` 时才 `cache.clear()` 清 filters。

**误解七：以为 `ShardCoreKeyMap` 可以随便用。** 类注释明写"This is heavy. Avoid using this class unless absolutely required."——它维护双表并为每段挂监听器，只在必须按索引枚举段的场景使用。

**误解八：以为同一个段会注册多个 `CleanupKey` 监听器。** 不会。`registeredClosedListeners.containsKey` + `putIfAbsent` 保证按 (entity, reader) 去重；`onClose` 里 `remove` 返回非 null 才入队。

**误解九：以为清理任务入队就一定会清对实体。** 还要看 `entity.isOpen()`。分片已关闭的任务会被分流到 `currentFullClean`，按实体身份整体清理，而不是逐段匹配。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/common/lucene/ShardCoreKeyMap.java` | `add` / `doAdd` / `getCoreKeysForIndex` | 段 core key 到分片的双表映射与关闭监听 |
| `server/src/main/java/org/elasticsearch/indices/IndicesRequestCache.java` | `getOrCompute` / `Key` / `CleanupKey` / `cleanCache` | 四要素身份与段关闭后的精确清理 |
| `server/src/main/java/org/elasticsearch/index/cache/bitset/BitsetFilterCache.java` | `onClose` / `getAndLoadIfNotPresent` / `onRemoval` | bitset 按段桶失效与统计回收 |
| `server/src/main/java/org/elasticsearch/indices/IndicesQueryCache.java` | `clearIndex` / `shardKeyMap` / `getCacheSize` | 索引级两级清空 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ShardCoreKeyMap`、`IndicesRequestCache`、`BitsetFilterCache` 的源码出处。
- [Lucene IndexReader.CacheHelper 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexReader.CacheHelper.html)：核心缓存键与关闭监听器的原始契约（本仓未包含实现源码）。
- [Elasticsearch 请求缓存文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/shard-request-cache.html)：请求缓存语义与失效行为的官方说明。

## 与主核 / AI 的关系

这一页给出的核心经验是：**缓存失效不要靠上游通知，要靠把下游状态挂在数据的身份上。** 五点具体经验：

1. **身份里带生命周期。** 缓存 Key 含 readerCacheKey，数据换了身份就自然 miss，正确性不依赖清理及时性。
2. **失效走事件订阅。** 各缓存自己挂 `ClosedListener`，合并模块无需知道缓存存在——解耦的代价是多个监听器，收益是新增缓存不用改合并代码。
3. **注册顺序即不变量。** "监听器先装、映射后写"让"看到映射"蕴含"监听器已就位"，比加锁复查更便宜。
4. **清理分两级粒度。** 按段精确清理与按实体全量清理共用一套分流逻辑，既保留有效条目又不会漏掉已关闭分片。
5. **重结构只在必要处用。** `ShardCoreKeyMap` 注释自称 heavy，只给"按索引枚举段"这一种场景用——全局索引不是默认选择。
