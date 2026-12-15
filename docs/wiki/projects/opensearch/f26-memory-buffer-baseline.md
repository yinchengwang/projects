---
project: opensearch
feature: memory-buffer-baseline
title: Memory buffer 与基准：文档先进内存缓冲，refresh 翻成 segment 并清空
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/indices/IndexingMemoryController.java
    symbols: [IndexingMemoryController, INDEX_BUFFER_SIZE_SETTING, MIN_INDEX_BUFFER_SIZE_SETTING, MAX_INDEX_BUFFER_SIZE_SETTING, computeBufferSize, indexingBufferSize, ShardsIndicesStatusChecker, runUnlocked, heapOverBudget, doThrottle]
  - path: server/src/main/java/org/opensearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, indexingBufferSize, getIndexingBufferSize]
  - path: server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java
    symbols: [NativeLuceneIndexWriterFactory, setRAMBufferSizeMB]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, documentIndexWriter, writeIndexingBuffer, getWritingBytes, refresh]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, getIndexBufferRAMBytesUsed, getWritingBytes, writeIndexingBuffer, activateThrottling, deactivateThrottling]
---

# Memory buffer 与基准：文档先进内存缓冲，refresh 翻成 segment 并清空

## 先讲个场景

索引服务在持续接收写入。一条文档到达分片后，并没有立刻变成磁盘上一个可搜索的段文件；它被解析成 Lucene 文档，追加进 `InternalEngine` 持有的 `documentIndexWriter` 的累加索引里，同时 translog 记一条操作。此刻搜索请求看不到它——因为可见性由 reader 决定，而新文档还只在内存 buffer 里。过一会儿，一次 refresh 发生：累加索引里积攒的文档被刷成一个新 segment，`InternalEngine.refresh` 换一个新的搜索器，buffer 随之清空，再写就进入下一批。这个"写内存 → refresh 翻段 → 清空"的循环是近实时搜索的物理基础。

但"内存 buffer"不是一个无限增长的口袋。一个节点上可能有几十上百个分片同时写，每个分片都在攒自己的 buffer，加起来会吃掉大量堆内存。OpenSearch 的做法是：先给整个节点算一个总预算（默认堆的 10%，带 48MB 下限），再让所有活跃分片共享这个预算；`IndexingMemoryController` 每 5 秒清点一次各分片用了多少，谁超了就让谁 refresh 把 buffer 倒出去；如果连"正在倒"的字节都算上已经超过预算的 1.5 倍，就对最大的分片限流，把背压传回写入方。

这一页讲的正是这套机制：**buffer 的预算怎么算、文档在 buffer 里处于什么状态、refresh 如何把它变成 segment 并清空、以及预算超了之后系统怎么自我调节**。标题里的"基准"有两层含义：一是这段缓冲是可见性与持久性两条链的起点（translog 兜持久、buffer 兜可见），二是它有一组可度量的基准值——10% 堆、48MB 下限、5 秒检查、1.5 倍限流线——这些数字共同定义了"内存够不够用"的判定基线。读懂这一页，才能解释为什么写入很快但搜索查不到、为什么节点会突然拒写、以及为什么调大 `indices.memory.index_buffer_size` 有时反而更糟。

<figure class="wiki-viz" data-viz="os-membuf-segment-array" data-kind="array-segments" data-title="内存 buffer 里待索引文档的分段"></figure>

## 一句话职责

给所有活跃分片分配一份共享的内存索引预算，让文档先积在 buffer 里、由 refresh 翻成 segment 并清空，同时在预算吃紧时通过提前 refresh 与限流把堆内存维持在可控范围。

## 机制是什么

### 两级缓冲与两条持久化路径

从文档进入分片到搜索可见，中间隔着两条独立的状态转移。第一条是**内存 buffer → segment**：`InternalEngine.indexIntoLucene` 把文档交给 `documentIndexWriter`，它内部持有一个 Lucene `IndexWriter` 的累加器，文档先进内存中的倒排与存储结构，此时没有任何 segment 文件对搜索可见。直到 `refresh` 发生——`InternalEngine.refresh` 把累加索引刷成一个新段、打开新 reader——这批文档才进入 `SearcherScope.INTERNAL` 的可见范围。第二条是**操作 → translog**：同一条写操作在进 buffer 的同时被 `translogManager` 追加一条记录，translog 先落盘（按 fsync 策略决定时机），负责崩溃恢复。两条路径的触发条件完全不同：buffer 由 refresh 决定可见，translog 由 durability 决定持久。这正是"近实时"的由来——写完立刻可读需要 refresh，写完绝不丢需要 translog，二者互不替代。

### 节点级预算的计算

`IndexingMemoryController` 在构造期就算好了两个预算：`indexingBuffer`（堆内）与 `nativeBuffer`（堆外）。堆内预算来自 `INDEX_BUFFER_SIZE_SETTING`（`indices.memory.index_buffer_size`，默认 `"10%"`），经 `computeBufferSize` 解析：如果配置项是百分比或没显式配置（取默认值），就套 `MIN_INDEX_BUFFER_SIZE_SETTING`（48MB）下限与 `MAX_INDEX_BUFFER_SIZE_SETTING`（默认 -1，即不设上限）；如果用户写的是绝对字节值，则原样采用，不套上下限。堆外预算同样处理，默认 `"7%"`，是"物理内存减 JVM 堆"的 7%，下限也是 48MB。两个预算会在运行时由内存池再平衡器通过 `setNativeBufferBytes` 更新堆外值——这是 OpenSearch 比上游多出来的一条路径，让堆外索引缓冲区随内存组有效限额动态调整。

### 共享预算的记账

预算是节点级的，分片各自记账后汇总。`IndexingMemoryController` 实现 `IndexingOperationListener`，每次索引或删除操作的 `postIndex` / `postDelete` 都调 `recordOperationBytes`，把 `operation.estimatedSizeInBytes()` 累加到 `bytesWrittenSinceCheck`。这个计数有两个用途：一是定期触发检查——当累计写入超过 `indexingBuffer / 30` 时，主动跑一次 `runUnlocked`，防止检查间隔太长导致内存失控；二是作为"写入进度"的近似值。源码注释特别说明：这里记的是写进 translog 的字节，而真正的索引内存缓冲通常更小，极端情况（大量唯一词项）可能更大——所以它只是防止线程饥饿与检查过疏的安全阀，不是精确计量。

### 检查器的两遍扫描

`ShardsIndicesStatusChecker.runUnlocked` 是核心。第一遍汇总：对每个处于 `CAN_WRITE_INDEX_BUFFER_STATES`（RECOVERING / POST_RECOVERY / STARTED）的分片，先 `checkIdle` 给它一次转 inactive 的机会，然后读 `getIndexBufferRAMBytesUsed`（堆内用量）与 `getWritingBytes`（正在异步倒出缓冲的字节），把后者从前者的统计里扣掉，避免把"已经在写盘路上"的内存重复计数。第二遍在超预算时执行：把各分片按用量塞进优先队列（选超的是堆内、堆外还是两者之和做排序键），从最大的开始调 `writeIndexingBufferAsync` 让它 refresh 倒出 buffer，直到用量回落到预算内。这套"先汇总、再按大小排序逐个释放"的做法，用最少的 refresh 次数换回最多的可用内存。

### 限流：1.5 倍线

`doThrottle` 的判定是：`(totalBytesWriting + totalHeapBytesUsed) > 1.5 * indexingBuffer`，堆外同理。它比"超预算"更宽松——超预算只触发 refresh，超过 1.5 倍才限流。触发后对队列里被选中刷新且尚未限流的分片调 `activateThrottling`（最终落到 `InternalEngine.activateThrottling`：用 `throttleRequestCount` 计数，第一个进入者激活 `throttle`），把写入压到单线程；等 `doThrottle` 变假，`deactivateThrottling` 再逐个解除。这个梯度的意义在于：轻超预算时只加快刷新，不影响写入吞吐；真到写盘跟不上时，才把背压传回写入方——因为此时再多的 refresh 也追不上文档进 buffer 的速度。

### refresh 如何清空 buffer

`InternalEngine.writeIndexingBuffer()` 的实现很薄：`refresh("write indexing buffer", SearcherScope.INTERNAL, false)`。也就是说，控制器所谓的"让分片倒出 buffer"，实质就是一次内部作用域的 refresh——把累加索引刷成段、换 reader、清空累加器。这里刻意用 `INTERNAL` 而非 `EXTERNAL`：倒 buffer 是为了释放内存，顺带产生的段对内部搜索可见即可，不需要把新的提交点暴露给外部 reader。refresh 结束后，`getIndexBufferRAMBytesUsed` 回落到低位，下一次检查就不会再选中这个分片。于是"buffer 涨 → 检查 → refresh → buffer 清空"形成一个闭环，而 `bytesWrittenSinceCheck` 的 `/30` 安全阀保证检查周期再长也不会让这个环断裂。

## 数据结构长什么样

### 预算设置与默认值

`INDEX_BUFFER_SIZE_SETTING` 是 `Setting.memorySizeSetting`，键 `indices.memory.index_buffer_size`，默认 `"10%"`，节点级（NodeScope）。`MIN_INDEX_BUFFER_SIZE_SETTING` 键 `indices.memory.min_index_buffer_size`，默认 48MB；`MAX_INDEX_BUFFER_SIZE_SETTING` 键 `indices.memory.max_index_buffer_size`，默认 `ByteSizeValue(-1)`（不设上限）。堆外三个对应设置的键分别是 `indices.memory.native_index_buffer_size`（默认 `"7%"`）、`indices.memory.min_native_index_buffer_size`（48MB）、`indices.memory.max_native_index_buffer_size`（-1）。`SHARD_INACTIVE_TIME_SETTING` 默认 5 分钟，`SHARD_MEMORY_INTERVAL_TIME_SETTING` 默认 5 秒——后者注释写得很直白："需要这个值相对小，以便足够快地释放堆内存"。

### computeBufferSize 的百分比判定

`computeBufferSize` 读设置值后，还要看原始字符串 `raw = settings.get(sizeSetting.getKey())`：若 `raw == null`（说明用了默认百分比）或 `raw.endsWith("%")`，才套 min/max 边界；否则原样返回。这个细节容易被忽略：用户显式写 `indices.memory.index_buffer_size: 4gb` 时，48MB 下限与 max 上限都不生效——即使配得比 48MB 小也不会被抬上去。源码用"是否百分比"来区分"用户想要精确值"与"用户想要按比例算并兜底"，这是对配置意图的尊重。

### 检查周期与安全阀常量

`SHARD_MEMORY_INTERVAL_TIME_SETTING`（`indices.memory.interval`，默认 5 秒）与 `SHARD_INACTIVE_TIME_SETTING`（`indices.memory.shard_inactive_time`，默认 5 分钟）一起构成控制器的时间维度基准。前者决定常规清点的频率，注释强调它要相对小，才能足够快地释放堆；后者决定分片多久没写就算 inactive。两者都是节点级动态设置，注册在 `ClusterSettings` 里，改完即生效。`bytesWrittenSinceCheck` 的 `/30` 安全阀与这两个时间值配合：即使检查间隔被调大，写入字节累积也会提前唤醒检查器，保证"攒内存 → 刷段 → 清空"的闭环不会因配置不当而断裂。

### 累加索引里的文档状态

`documentIndexWriter` 是 `InternalEngine` 的成员，它包装 Lucene `IndexWriter`，暴露 `addDocument` / `addDocuments` / `softUpdateDocument(s)` / `deleteDocument` 等写入口，以及 `getAccumulatingIndexWriter()`。文档进入后先待在累加器的内存结构里，形成一个个尚未提交的"待索引分段"——倒排词项、存储字段、DocValues 都在内存里搭起来，但还没有 `segments_N` 提交点引用它们。此时它们的状态是"已写 translog、未 refresh、不可搜索"。refresh 时累加器把这些待索引文档刷成新段文件，`documentIndexWriter.getFlushingBytes()` 反映正在刷盘的字节，`getWritingBytes()` 则汇总给控制器用于去重统计。

### ShardAndBytesUsed 排序项

`ShardAndBytesUsed` 是一个 `Comparable` 内部类，持有 `bytesUsed`（排序键）、`heapUsed`、`nativeUsed` 与 `shard` 引用。`compareTo` 返回 `Long.compare(other.bytesUsed, bytesUsed)`——即按降序排，用量最大的分片排在队首。`bytesUsed` 这个排序键的选择是动态的：若堆内与堆外同时超预算，用 `shardBytesUsed + shardNativeUsed`；只堆内超用堆内字节；只堆外超用堆外字节。这样"谁最该被 refresh"总是与"哪种资源吃紧"对齐，而不是固定按堆内存排序。

### 限流计数与引擎侧开关

`throttled` 是控制器维护的 `Set<IndexShard>`，记录当前被限流的分片，避免重复 `activateThrottling`。引擎侧 `InternalEngine.activateThrottling()` 用 `throttleRequestCount.incrementAndGet()`，仅当计数从 0 变 1 时才 `throttle.activate()`；`deactivateThrottling()` 反过来递减，到 0 才解除。`IndexShard.activateThrottling` / `deactivateThrottling` 只是把调用转发给 `getIndexer()`。这套引用计数保证：即使限流请求来自多个路径（控制器、恢复流程等），也只在第一个进入和最后一个离开时真正切换状态。

<figure class="wiki-viz" data-viz="os-membuf-refresh-state-diff" data-kind="state-diff" data-title="refresh 前后 buffer 与 segment 的变化"></figure>

## 怎么实现的

### 从一条索引请求看文档进 buffer 的完整路径

`IndexShard.applyIndexOperationOnPrimary` 判定操作有效后调 `InternalEngine.index`。引擎先用 `versionMap.acquireLock(index.uid().bytes())` 拿住这个 id 的键锁，再走 `indexingStrategyForOperation` 决定新增、更新还是忽略。真正落到 Lucene 时，`addDocs` / `updateDocs` / `addStaleDocs` 最终调 `DocumentIndexWriter.addDocument` 或 `softUpdateDocument`，把解析好的文档追加进累加索引。整个过程在 `documentIndexWriter.obtainWriteLockOnAllMap()` 的保护下进行，同一时刻只有一个写者能改累加器。写完之后，`postIndex` 回调把 `estimatedSizeInBytes` 记进控制器的 `bytesWrittenSinceCheck`。这一步很关键：它让内存记账与写入操作同步推进，而不是等到 5 秒检查时才事后统计。

### 预算检查的两条触发线

`runUnlocked` 有两条进入路径。第一条是周期调度：`scheduleTask` 在构造期把 `statusChecker` 以 `scheduleWithFixedDelay` 挂到 `SAME` 线程池，间隔 `interval`（默认 5 秒）。第二条是写入进度触发：`bytesWritten(int bytes)` 累加后，若 `totalBytes > indexingBuffer / 30`，就尝试 `runLock.tryLock()`，拿到锁后重新读计数（防止并发变化），再次确认超阈值就清零计数并 `runUnlocked()`。两条线共用 `runLock`（`ReentrantLock`）串行化，保证同一时刻只有一遍检查在跑。注释明确：这条基于写入字节的触发是近似检查，目的是防止线程饥饿或检查太稀疏，不是精确的内存计量。

### 第一遍扫描：汇总与去重

`runUnlocked` 先遍历 `availableShards()`。对每个分片：`checkIdle(shard, inactiveTime.nanos())` 给它机会进入 inactive（最终调 `flushOnIdle`）；然后读 `shardWritingBytes = getShardWritingBytes(shard)` 与 `shardBytesUsed = getIndexBufferRAMBytesUsed(shard)`，用 `shardBytesUsed -= shardWritingBytes` 扣掉"正在异步刷新"的部分——那部分内存已经在写盘路上，很快会释放，不该触发新一轮刷新。若相减为负（说明刷新恰好在两次读取之间完成），就把这个分片的堆内用量当 0。汇总得到 `totalHeapBytesUsed`、`totalNativeUsed`、`totalBytesWriting` 三个数，并算出 `heapOverBudget`、`nativeOverBudget`、`doThrottle` 三个布尔判定。

### 超预算时的第二遍扫描与释放

只要 `heapOverBudget || nativeOverBudget` 成立，控制器就重新遍历所有可用分片，按当前超的是哪种资源选排序键，把 `sortKey > 0` 的分片塞进优先队列。然后在 `totalHeapBytesUsed > budget || totalNativeUsed > nativeBudget` 且队列非空时循环：poll 出用量最大的分片，调 `writeIndexingBufferAsync(largest.shard)`——它把 `shard.writeIndexingBuffer()` 包成 `AbstractRunnable` 扔进 `REFRESH` 线程池，失败只记 warn 不中断检查；再从汇总里减去这个分片的 heap/native 用量，让循环判断逐步逼近预算线。若 `doThrottle` 为真且这个分片尚未被限流，就把它加进 `throttled` 并 `activateThrottling`。循环结束后，若 `doThrottle` 已变假，就对所有 `throttled` 分片 `deactivateThrottling` 并清空集合。

### refresh 内部如何翻段并清空

`InternalEngine.writeIndexingBuffer` 触发的 `refresh` 是一次 `SearcherScope.INTERNAL` 的刷新：它把 `documentIndexWriter` 累加的文档刷成新段，通过 reader manager 打开新 reader 并替换，旧的累加器被清空。与此同时，`versionMap` 作为 reader manager 的 `RefreshListener`，在 `beforeRefresh` 里调 `buildTransitionMap()` 把当前版本表冻结成 old、建一个空的新 current，`afterRefresh` 里 `invalidateOldMap()` 丢掉 old——这一步与 buffer 清空协同，保证 refresh 期间的版本查询仍能从 old 表读到刚写但还没进新 reader 的文档。换句话说，"清空 buffer"不只是清 `documentIndexWriter`，版本表也跟着做了一次交接。

### 堆外预算的动态再平衡

`nativeBuffer` 是 `volatile ByteSizeValue`，可由 `setNativeBufferBytes(long bytes)` 在运行时更新。注释写明它由"内存池再平衡器"在索引组有效限额变化时调用——这是 OpenSearch 新增的堆外索引内存管理能力。控制器每 5 秒把 `totalNativeUsed` 与这个动态预算比较，`nativeOverBudget` 与 `heapOverBudget` 平级参与 refresh 与限流决策。排序键也会随"哪个超了"切换：两者都超时按堆内+堆外之和排，只堆外超时按堆外字节排。这让堆外索引结构（例如某些向量或 doc-values 的堆外分配）与堆内 buffer 共享同一套调节机制，而不是各管各的。

### 空闲检查与 buffer 释放的交织

`checkIdle` 在每遍扫描的开始对每个分片调一次 `shard.flushOnIdle(inactiveTimeNS)`。这条路径与 buffer 预算调节是互补的：前者处理"分片安静下来了，顺手把状态固化"，后者处理"分片还在猛写，但内存快撑不住了"。两者最终都可能导致 refresh/flush，但触发理由不同。源码让 `checkIdle` 排在汇总之前，是为了给分片一个先转 inactive 的机会——一旦 inactive，它的 buffer 可能在汇总前就被释放，`getIndexBufferRAMBytesUsed` 读到的是低位，避免一次不必要的强制刷新。

## 一次操作里数据怎么变

跟踪一次典型的写入与内存调节循环。假设节点堆 30GB，`indices.memory.index_buffer_size` 默认 10%，`computeBufferSize` 算出 `indexingBuffer = 3GB`（远大于 48MB 下限，未触 max）。节点上有 20 个活跃分片在写，堆外预算按物理内存减堆的 7% 算得 2GB。

第一秒，业务批量写入订单。主分片收到一条文档，`InternalEngine.index` 拿 id 键锁，`addDocs` 把解析后的 Lucene 文档追加进 `documentIndexWriter` 的累加器，`translogManager` 同步追加一条操作。`postIndex` 把这条操作的估算字节数记进 `bytesWrittenSinceCheck`。此刻 buffer 里有这条文档，但搜索不到——reader 还没换。版本表里多了这个 id 的 `IndexVersionValue`（含 version / seqno / primaryTerm 与 translog location），实时 get 能靠它读到。

第五秒，`scheduleWithFixedDelay` 把 `statusChecker` 唤醒。`runUnlocked` 第一遍扫描：20 个分片各报自己的 `getIndexBufferRAMBytesUsed`，扣掉正在刷盘的 `getWritingBytes`，汇总 `totalHeapBytesUsed = 1.2GB`。小于 3GB，`heapOverBudget = false`；`totalBytesWriting = 0`，`doThrottle = false`。什么也不做，等下一个 5 秒。

继续写入。累计写入字节很快超过 `indexingBuffer / 30 = 100MB`，`bytesWritten` 触发第二次检查（这次不等 5 秒）。汇总发现 `totalHeapBytesUsed = 3.4GB`，超了 3GB 预算，`heapOverBudget = true`；`totalBytesWriting = 0`，所以 `doThrottle = (0 + 3.4GB) > 4.5GB` 为假。控制器进入第二遍扫描，按堆内用量降序排列，poll 出用量最大的分片 A（假设 600MB），调 `writeIndexingBufferAsync(A)`。REFRESH 线程池里 `A.writeIndexingBuffer()` 执行 `refresh("write indexing buffer", INTERNAL, false)`：累加器里那批文档被刷成新段，新 reader 打开，buffer 清空，`getIndexBufferRAMBytesUsed(A)` 回落到接近 0。循环把 `totalHeapBytesUsed` 减去 600MB 得 2.8GB，低于 3GB，退出。分片 A 的这批文档现在能被内部搜索查到，但还没 flush 到提交点——那要等 translog 阈值或空闲触发。

写入继续提速，多个分片的 buffer 同时涨。`totalBytesWriting` 因为异步 refresh 排队的缘故涨到 800MB，`totalHeapBytesUsed = 3.2GB`，`doThrottle = (0.8 + 3.2)GB > 4.5GB` 为假；再涨到 `totalBytesWriting = 1.5GB`、`totalHeapBytesUsed = 3.3GB`，`1.5 + 3.3 = 4.8GB > 4.5GB`，`doThrottle = true`。控制器在释放 buffer 的同时，对队首尚未限流的分片调 `activateThrottling`——引擎侧 `throttleRequestCount` 从 0 变 1，`throttle.activate()` 生效，写入被压到单线程。写入方感受到延迟，产生背压，buffer 增长放缓。几轮 refresh 后，`totalBytesWriting + totalHeapBytesUsed` 回到 4GB，`doThrottle` 变假，控制器对 `throttled` 集合里的每个分片 `deactivateThrottling`，写入恢复并发。

最后看堆外分支。假设某分片用堆外结构存向量字段，`getNativeBytesUsed` 报 500MB，而其他分片合计 1.8GB，`totalNativeUsed` 达 2.3GB，超过 `nativeBuffer` 的 2GB 预算，`nativeOverBudget` 为真而堆内没超。排序键切到 `shardNativeUsed`，那个用堆外最多的分片被选中 refresh，释放堆外内存。若在检查间隙，内存池再平衡器通过 `setNativeBufferBytes` 把 `nativeBuffer` 调到 2.5GB，下一次检查就用新预算判定——不再超，循环提前退出。

<figure class="wiki-viz" data-viz="os-membuf-heap-scale" data-kind="space-scale" data-title="内存 buffer 占用与堆内存的关系"></figure>

## 关键取舍

第一组取舍是**共享预算 vs 每分片独立预算**。OpenSearch 把预算设在节点级，所有活跃分片共享一份，而不是给每分片固定一块。好处是资源随分片实际负载流动——冷分片少占、热分片多用；代价是必须有一个中央控制器周期清点、排序、逐个释放，算法复杂度与分片数成正比。这也是为什么 `IndexingMemoryController` 要维护优先队列与 `throttled` 集合：共享意味着必须有仲裁者。

第二组取舍是**refresh 释放 vs 限流背压**。buffer 超预算时优先 refresh（把内存倒成段），只有总量超过 1.5 倍才限流。refresh 不伤写入吞吐，但产生更多小段、增加后续合并压力；限流直接压低写入速率，但能把内存稳住。先 refresh 后限流的梯度，是在"段数量"与"写入吞吐"之间取的平衡：轻度过量时用段数量换吞吐，真失控时用吞吐换内存安全。

第三组取舍是**精确计量 vs 近似安全阀**。buffer 的真实占用来自 Lucene 累加器的内存结构，但控制器用 `getIndexBufferRAMBytesUsed`（引擎侧汇总）与 `bytesWrittenSinceCheck`（translog 字节近似）两套数。源码注释坦承后者"只是近似，写的是 translog 而非索引缓冲"，但足以防止线程饥饿与检查过疏。用一点计量误差换来的是无需在每个文档写入路径上做精确 RAM 记账的高昂开销。

第四组取舍是**堆内与堆外分账 vs 合并计算**。两个预算各自独立判定，但排序键会随"哪个超了"切换，两者都超时才合并排序。这让堆外索引结构（OpenSearch 新增能力）能复用同一套调节机制，又不至于在只有堆内紧张时误伤堆外分片。代价是 `ShardAndBytesUsed` 要同时携带三种字节数，判定分支多几个。

第五组取舍是**默认百分比 vs 绝对值**。默认 `"10%"` 让预算随堆大小自动伸缩，适合大多数部署；但显式绝对值不套 min/max，允许专家用户精确控制。这个设计承认"比例"与"精确值"是两种不同的配置意图，不用一套边界规则硬套所有场景。

## 边界与常见误解

- **以为文档写进 buffer 就能搜到**：不能。buffer 里的文档要等 refresh 翻成 segment 并换 reader 才可见。写完立刻搜索需要用 `refresh=wait_for`（等下次 refresh）或 `refresh=true`（强刷），否则默认 `NONE` 下大概率查不到。

- **以为 `index_buffer_size` 是每个分片的配额**：不是。它是节点级共享预算，所有活跃分片（RECOVERING / POST_RECOVERY / STARTED）一起分。分片多时单分片分到的更少，控制器按用量排序逐个释放。

- **以为显式写绝对值也会套 48MB 下限**：不会。`computeBufferSize` 只在值是百分比或没配置时套 min/max；显式 `4gb` / `20mb` 原样采用，写小了也不抬升。

- **以为 buffer 超预算就立刻限流**：不是。超预算先触发 refresh 释放；只有 `totalBytesWriting + totalHeapBytesUsed` 超过 1.5 倍预算才限流。轻度过量不影响写入吞吐。

- **以为 `writeIndexingBuffer` 是 flush**：不是。它内部就是一次 `refresh("write indexing buffer", INTERNAL, false)`——翻段、换 reader、清 buffer，但不写提交点、不清 translog。持久化交给 flush 链。

- **以为控制器统计的是精确内存**：不是。`bytesWrittenSinceCheck` 记的是写进 translog 的估算字节，注释明确说它只是"防止线程饥饿或检查过疏"的安全阀，真实 buffer 占用看 `getIndexBufferRAMBytesUsed`。

- **以为堆外预算固定不变**：不是。`nativeBuffer` 是 volatile，可由内存池再平衡器通过 `setNativeBufferBytes` 在运行时更新，用于反映索引组有效限额的变化。

- **以为 refresh 清 buffer 时版本表不受影响**：会受影响。`versionMap` 作为 reader manager 的 listener，在 `beforeRefresh` / `afterRefresh` 里做 current↔old 交接，与 buffer 清空协同，保证 refresh 期间实时读仍能命中刚写的文档。

## 源码落点

- `server/src/main/java/org/opensearch/indices/IndexingMemoryController.java`：预算设置与 `computeBufferSize`、`ShardsIndicesStatusChecker.runUnlocked` 的两遍扫描、`doThrottle` 与限流开关、`checkIdle`。
- `server/src/main/java/org/opensearch/index/engine/EngineConfig.java`：`indexingBufferSize` 字段与 `getIndexingBufferSize()`，把节点预算传给引擎。
- `server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java`：`iwc.setRAMBufferSizeMB(engineConfig.getIndexingBufferSize().getMbFrac())`，预算落地到 Lucene IndexWriter。
- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`documentIndexWriter` 累加索引、`writeIndexingBuffer()`、`getWritingBytes()`、`activateThrottling()` / `deactivateThrottling()`。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`getIndexBufferRAMBytesUsed()`、`getWritingBytes()`、`writeIndexingBuffer()` 与限流转发。

## 参考

- [OpenSearch 官方文档：索引与近实时搜索](https://docs.opensearch.org/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：IndexWriter 的 RAM buffer 与近实时搜索](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

Memory buffer 与基准这一页，把"写入先攒内存、refresh 决定可见"这件事摆在最物理的层面，与主核 `engine/db/` 的写入路径形成清晰对照。主核走 WAL 先行 + 页缓存，脏页由检查点回写，可见性由 MVCC 快照决定——写入与可见之间隔的是事务边界；OpenSearch 走 translog 先行 + 内存累加索引，可见性由 refresh 换 reader 决定——写入与可见之间隔的是一次 reader 替换。前者是"提交即一致"，后者是"刷新即可见"，因此才有近实时这个词。

对 AI 向量检索尤其关键：向量写入后积在 buffer 里，kNN 查询只搜已 refresh 的 segment，所以刚灌进去的向量立刻查会漏。`WAIT_UNTIL` 能等你那条写可见，但代价是要等下一次 refresh；高吞吐灌库时若每批都 `refresh=true`，会产生大量小 segment 并抬高合并压力，反而拖慢整体吞吐。理解节点级共享预算、1.5 倍限流线与 refresh 清 buffer 的闭环，才能回答"为什么我的向量灌到一半写入突然变慢"——多半是 buffer 总量越过限流线，控制器把写入压到了单线程。这也提示 agent 工程的一条通用原则：**任何"先攒后刷"的系统都要回答三件事——攒多少（预算）、何时刷（refresh 触发）、刷不动怎么办（限流背压）**，OpenSearch 的这套答案是这三问的一个完整样本。
