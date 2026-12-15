---
project: elasticsearch
feature: flush-lock-concurrency
title: Flush 锁与并发：封锁提交避免进行中的文档丢失
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, flushLock, flushHoldingLock, shouldPeriodicallyFlush, ensureCanFlush, waitForCommitDurability, isFlushLockIsHeldByCurrentThread]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, flush, flushHoldingLock, FlushResult, FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION, FlushResultListener, afterFlushWithLock]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, flush, waitIfOngoing]
  - path: server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java
    symbols: [ReadOnlyEngine, flushHoldingLock]
---

# Flush 锁与并发：封锁提交避免进行中的文档丢失

## 先讲个场景

一个分片正在 flush：Lucene 要把内存里的段提交成一个新的提交点，translog 要轮转到新代，旧 translog 要等提交安全后才回收。就在这个间隙，另一路写入照常进入 engine——它写内存缓冲、写 translog、推进本地检查点。如果 flush 不设防，提交点可能只包含一半写入，而 translog 又因为"提交完成"被提前截断，那些没进提交点的文档就真的丢了。Elasticsearch 的做法是用一把 `flushLock` 把整个提交过程串起来：flush 期间写入可以并行继续，但"轮转 translog + 提交 IndexWriter + 刷新提交点 + 清理旧 translog"这一段是排他的；另一路 flush 若撞上来，要么按 `waitIfOngoing` 等待，要么立刻返回 `FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION`。理解这把锁的取得顺序、锁外锁内的分工与并发写入的协作方式，就理解了 ES 如何在高写入吞吐下仍保证"提交不丢文档"——它把一致性边界压到最小，却用精确的锁顺序与显式的跳过语义守住了边界。

<figure class="wiki-viz" data-viz="es-flushlock-gantt" data-kind="timeline-gantt" data-title="写入线程与 flush 线程的锁持有时间轴"></figure>

## 一句话职责

Flush 锁的职责是：用一把可重入锁把提交过程串行化，保证 translog 轮转与 IndexWriter 提交在同一临界区内完成，且并发 flush 要么等待要么显式跳过，避免提交与 translog 回收交错导致文档丢失。

## 机制是什么

### 一把 ReentrantLock 守整个提交

`InternalEngine` 持有 `private final ReentrantLock flushLock = new ReentrantLock()`。`flushHoldingLock` 拿到它之后，依次做：`translog.rollGeneration()`、`commitIndexWriter(indexWriter, translog)`、`refresh("version_table_flush", ...)`、`translog.trimUnreferencedReaders()`、记录 `lastFlushTimestamp`、`refreshLastCommittedSegmentInfos()`、`flushListener.afterFlush(...)`。这段必须整体排他——任何一步与 translog 回收交错都会破坏提交点与日志的对应关系。

### 获取顺序防死锁

拿 flushLock 之前，代码先拿 engine 的 reset 读锁：`final var engineReadLock = engineConfig.getEngineResetLock().readLock(); engineReadLock.lock();`。注释解释：若不先拿读锁，并发的 engine reset 会持有写锁再等 flushLock，而当前线程会等写锁释放、永远不释放 flushLock——形成死锁。先读后锁的顺序把这条环打断。这是全篇最关键的并发细节。

### tryLock 的分流

拿到 reset 读锁后，`flushLock.tryLock()`：成功就直接进入提交；失败时看 `waitIfOngoing`——false 则打 trace 日志并 `listener.onResponse(FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION)` 立即返回，true 则阻塞在 `flushLock.lock()` 直到前一次 flush 完成。常量 `FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION` 是 `new FlushResult(true, UNKNOWN_GENERATION)`，generation 为 -1，明确告诉调用方"这次没有 flush"。

### 锁外写入与锁内提交如何协作

写入线程不需要 flushLock：它拿的是 `versionMap` 的按 id 锁与 indexWriter 的内部锁，正常写内存缓冲与 translog。flush 的 `commitIndexWriter` 会等 Lucene 把当前缓冲刷成段并 fsync，期间新写入落到新的内存缓冲与新的 translog 代——提交点对应的是"临界区开始那一刻"的写入集合，之后的写入由新 translog 保护。`getTranslogLastWriteLocation()` 在临界区内记录提交位置，正是为了划出这条线。

### 锁内的位置校正

提交后代码再取 `writeLocationAfterFlush = translog.getLastWriteLocation()`，只有在位置已变且 `hasUncommittedChanges() == false` 时才把 commitLocation 更新到新位置，并断言新位置大于旧位置。注释解释检查顺序：若 indexWriter 还有未提交改动，就留给下一次 flush 处理。这个校正让 flush listener 拿到的 location 尽量贴近真实的最新写入。

### 锁内回调 afterFlushWithLock

`FlushResultListener.afterFlushWithLock(generation)` 在 flushLock 仍持有时调用，注释说它让调用方能获取"保证就是这次 flush 创建的"索引提交。`acquireLastIndexCommit` 正是靠它：`flush(false, true, FlushResultListener.wrap(future, generation -> ...))`，回调里 `acquireIndexCommitRef` 并断言拿到的 commit generation 与 flush generation 一致。若把这一步挪到锁外，另一路 flush 可能已产生新提交点，拿到的就不是这次 flush 的快照。

### 锁失败时的异常分级

提交阶段 `AlreadyClosedException` 走 `failOnTragicEvent(e)` 后重抛；其他异常包成 `FlushFailedEngineException`。catch 到 `FlushFailedEngineException` 调 `maybeFailEngine("flush", ex)` 并 `reportFlushFailure(ex)`；其他 Exception 只 report。finally 里 `totalFlushTimeExcludingWaitingOnLock` 记耗时、`flushLock.unlock()`、打 trace。锁外的 `afterFlush(generation)` 在 engineReadLock 释放后才调用。

<figure class="wiki-viz" data-viz="es-flushlock-sequence" data-kind="sequence-diagram" data-title="获取 flush 锁的时序"></figure>

## 数据结构长什么样

### ReentrantLock 与两把相邻锁

flushLock 是 `ReentrantLock`，支持 `tryLock()` 与 `isHeldByCurrentThread()`。与它配对的是 engine 的 `getEngineResetLock().readLock()`——一个读写锁，flush 拿读锁允许多个 flush 进入但串行在 flushLock 上，engine reset 拿写锁则独占。`isFlushLockIsHeldByCurrentThread()` 把 flushLock 的持有状态暴露给子类断言。

### FlushResult 的三种形态

`Engine.FlushResult` 是一个 record，持有 `skippedDueToCollision` 与 `generation`。三个静态实例：`UNKNOWN_GENERATION = -1L`、`FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION = new FlushResult(true, UNKNOWN_GENERATION)`、`FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED = new FlushResult(false, UNKNOWN_GENERATION)`。前者表示"撞锁跳过"，后者表示"没撞锁但没实际提交"（四条件都不满足时），正常路径才带真实 generation。

### FlushResultListener 的双回调

`FlushResultListener extends ActionListener<FlushResult>`，除标准 `onResponse`/`onFailure` 外多一个 `afterFlushWithLock(long generation)` 默认空实现。`wrap(ActionListener)` 与 `wrap(ActionListener, LongConsumer)` 两个静态工厂把普通监听器升级。`NOOP` 单例用于不关心结果的内部调用。注释明确这个回调"只在真正拿到 flushLock 时调用，跳过或未使用 flushLock 的引擎不调用"。

### waitIfOngoing 从请求传到 engine

`FlushRequest` 带 `waitIfOngoing` 与 `force` 两个布尔。`IndexShard.flush(request, ...)` 读它们并调 `engine.get().flush(force, waitIfOngoing, listener)`。`Engine.flush` 用 `acquireEnsureOpenRef()` 包住 `flushHoldingLock`，保证 engine 在调用期间不会被关闭。恢复路径用 `new FlushRequest().waitIfOngoing(false).force(false)` 显式不等待，关闭路径用 `waitIfOngoing(true)` 显式等待。

### 强制 flush 的约束

`flushHoldingLock` 开头检查：`force && waitIfOngoing == false` 是非法组合——断言加 `IllegalArgumentException`，消息是 "wait_if_ongoing must be true for a force flush"。注释层 `Engine.flush` 的 javadoc 也写明：waitIfOngoing=false 且检测到进行中的 flush 时，listener 会收到跳过标记且没有 generation。这个约束保证"强刷"不会因为撞锁被悄悄跳过。

### 提交四条件

真正提交只在四个条件之一成立时发生：Lucene 有未提交改动、`force=true`、`shouldPeriodicallyFlush()` 为真、上次提交里的本地检查点落后于当前 `getProcessedLocalCheckpoint()`。第四条是为了避免未来恢复变慢——提交点里的检查点越新，恢复时重放越少。`shouldPeriodicallyFlush()` 又按 translog 大小阈值、时间与代数变化判断，注释详述了避免"无限 flush 循环"的代数比较逻辑：比较上次提交的 translog 代与新提交将指向的代，或本地检查点已追上 maxSeqNo，才开启周期性 flush 条件。

### 统计字段与恢复期守卫

`totalFlushTimeExcludingWaitingOnLock` 是一个 `MeanMetric`，只在拿到锁之后开始计时，名字直译就是"不含等锁的 flush 时间"——它把撞锁等待与真正提交分开统计。`flushMetric` 在 `IndexShard.flush` 层记请求耗时，两者口径不同：前者看 engine 内部提交成本，后者看从请求到 durability 完成的全链路。`pendingTranslogRecovery` 是另一个 AtomicBoolean，恢复未完成时 `ensureCanFlush` 拒绝所有提交——注释明确若 flush 成功而 translog 恢复随后失败，就会丢文档。`preCommitSegmentGeneration` 是 `AtomicLong`，flush 在提交前把它设为 `lastCommittedSegmentInfos.getGeneration() + 1`，让 live version map 的 archive 知道"正在提交的这一段"对应的代，避免新写入在提交后立即被归档时错配。

<figure class="wiki-viz" data-viz="es-flushlock-branches" data-kind="flow-chart" data-title="锁竞争时的等待分支"></figure>

## 怎么实现的

### 第一步：请求层读参数并转发

`IndexShard.flush(FlushRequest, listener)` 取 `request.waitIfOngoing()` 与 `request.force()`，在 `ActionListener.run` 里 `verifyNotClosed()` 后调 `engine.get().flush(force, waitIfOngoing, ...)`，并用 `flushMetric.inc` 记耗时。恢复期间的 flush 被显式允许——注释说恢复时也允许写入，所以要用 flush 控制 translog 大小，但清理删除走 `Engine#writeIndexingBuffer` 而不是这里的提交。

### 第二步：Engine 层加 ensureOpen 引用

`Engine.flush(force, waitIfOngoing, FlushResultListener)` 用 `try (var ignored = acquireEnsureOpenRef())` 包住 `flushHoldingLock`。这个引用确保调用期间 engine 不会关闭；`flush(force, waitIfOngoing, ActionListener)` 是它的包装，用 `FlushResultListener.wrap(listener)` 把普通监听器升级。

### 第三步：先 reset 读锁再 flushLock

`flushHoldingLock` 先 `ensureOpen()`（best-effort，注释承认并发 failEngine 仍可能发生），再校验 force/waitIfOngoing 组合，然后按"engineResetLock 读锁 → flushLock"的顺序拿锁。顺序本身就是防死锁协议。

### 第四步：撞锁时按策略分流

`flushLock.tryLock()` 失败：若 `waitIfOngoing == false`，`listener.onResponse(FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION)` 并返回，调用方从 generation=-1 就知道没刷；若 true，阻塞等 `flushLock.lock()`。两条路径都在 engineReadLock 的 try-finally 里，异常时一定释放读锁。

### 第五步：锁内判定是否需要提交

`hasUncommittedChanges()` 问 Lucene 是否有未提交改动；再与 `force`、`shouldPeriodicallyFlush()`、本地检查点是否落后一起做或判断。任一成立进入 `ensureCanFlush()`——它在 `pendingTranslogRecovery.get()` 为真时抛 `PendingTranslogRecoveryException`，注释说明 translog 恢复未完成时提交会丢文档（#相关见 ensureCanFlush 注释）。

### 第六步：轮转、提交、刷新、清理四连

锁内依次：`commitLocation = getTranslogLastWriteLocation()`、`translog.rollGeneration()`、`preCommitSegmentGeneration.set(lastCommittedSegmentInfos.getGeneration() + 1)`（给 live version map 的 archive 预埋代数）、`commitIndexWriter(indexWriter, translog)`、`refresh("version_table_flush", ...)`、`translog.trimUnreferencedReaders()`。每一步都有注释说明为什么必须在这个顺序里。

### 第七步：更新位置与统计

`writeLocationAfterFlush` 校正 commitLocation；`lastFlushTimestamp` 只在成功时更新——注释明确若前面抛异常，不能让 engine 误以为最近刷过。`refreshLastCommittedSegmentInfos()` 重读提交点，`generation = lastCommittedSegmentInfos.getGeneration()`，`flushListener.afterFlush(generation, commitLocation)`。finally 里记 `totalFlushTimeExcludingWaitingOnLock` 并解锁。

### 第八步：锁外收尾与 durability 等待

`afterFlush(generation)` 与墓碑剪枝锁外做；最后 `waitForCommitDurability(generation, listener.map(v -> new FlushResult(false, generation)))`——flush 完成与完全耐久是两件事，listener 只在耐久性满足后收到成功。`afterFlushWithLock` 则在锁内提前给需要快照的调用方一个精确 generation。

## 一次操作里数据怎么变

跟踪一次并发场景：写入线程持续写，flush 线程 A 正在提交，flush 线程 B 撞锁。

| 步 | 写入线程 | flush A | flush B |
|---|---|---|---|
| 0 | 写内存缓冲 + translog | 拿 reset 读锁 + flushLock | 拿 reset 读锁 |
| 1 | 继续写新缓冲 | rollGeneration | tryLock 失败 |
| 2 | 文档落进新 translog 代 | commitIndexWriter | waitIfOngoing=false → 跳过 |
| 3 | 本地检查点推进 | refresh + trim 旧 translog | 或 true → 阻塞等待 |
| 4 | 不受 flushLock 阻塞 | 记录 generation + afterFlush | 等 A 释放后进入 |
| 5 | — | 解锁、锁外 durability 等待 | 拿到锁后执行自己的提交 |

### 为什么写入不需要 flushLock

flushLock 保护的是"提交点与 translog 代的对应关系"，不是内存缓冲本身。写入用 Lucene 内部的锁与 translog 自己的并发控制；flush 在临界区内提交的是临界区开始时已落盘的集合，之后的写入由轮转后的新 translog 代保护。

### 跳过时的 generation 是 -1

`FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION` 用 `UNKNOWN_GENERATION = -1`。调用方不能拿它当真实提交代使用，也不能据此认为数据没被保护——前一次 flush 仍在进行，数据由它负责。

### force flush 为什么必须等待

`force=true` 意味着调用方要求"这次一定要刷"，撞锁跳过就违背了语义。所以 `force && !waitIfOngoing` 直接抛 IllegalArgumentException，而不是静默跳过。

### afterFlushWithLock 为什么必须在锁内

它给调用方一个"保证就是这次 flush 创建的"提交点。若挪到锁外，另一路 flush 可能已经产生新提交，拿到的 generation 与回调参数不一致——`acquireLastIndexCommit` 里那句断言会失败。

### 提交点里的检查点为什么要新

`shouldPeriodicallyFlush` 的第四条条件看的是上次提交的本地检查点是否落后。提交点里检查点越新，恢复时重放越少；这也是"flush 虽不写新文档，却影响恢复速度"的原因。

### 两种跳过结果的区别

`FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION` 与 `FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED` 的 generation 都是 -1，但语义不同：前者是"撞到进行中的 flush，这次没尝试提交"，后者是"拿到锁了，但四条件都不满足，没必要提交"。调用方若只关心"数据是否已被某次 flush 保护"，两者都能接受；若关心"是否真的新建了提交点"，则必须检查 generation 是否为真实值。

### 恢复路径为何显式不等待

`IndexShard` 的恢复段用 `new FlushRequest().waitIfOngoing(false).force(false)` 发 flush，注释说明恢复期间允许写入，所以要控制 translog 大小，但不希望被进行中的 flush 卡住。这是 `waitIfOngoing=false` 的典型用例：flush 是"尽力而为的清理"，不必成为恢复的关键路径。

### 关闭路径为何显式等待

分片关闭路径用 `flush(new FlushRequest().waitIfOngoing(true))`，与恢复路径相反。关闭时必须让所有进行中的 flush 完成并拿到真实提交点，否则关闭后可能留下未提交的内存缓冲与不完整的 translog 对应关系。`waitIfOngoing=true` 在这里不是性能让步，而是正确性要求。

## 关键取舍

### 排他提交 vs 写入吞吐

flushLock 只罩提交阶段，不罩写入，因此高频写入几乎不受影响；但 flush 本身串行，多次并发 flush 必须排队或跳过。这是 durability 正确性与后台操作并发度之间的取舍。

### 跳过 vs 等待

`waitIfOngoing=false` 让恢复等场景不被 flush 阻塞，代价是这次 flush 没发生；`true` 保证调用方拿到一次真实 flush，代价是可能阻塞。两种策略由调用方按语义选择。

### 锁内回调 vs 锁外收尾

`afterFlushWithLock` 必须在锁内保证快照精确；`afterFlush` 与 durability 等待放锁外减少临界区长度。这个拆分体现了"只把必须排他的部分留在锁里"的原则。

### 跳过标记 vs 异常

撞锁不是错误，是正常的并发结果。用带 UNKNOWN_GENERATION 的 FlushResult 而不是抛异常，让调用方能分支处理而不触发引擎失败。

## 边界与常见误解

**误解一：以为 flushLock 阻塞所有写入。** 不。它只串行 flush 提交；写入走自己的锁，照常继续。

**误解二：以为撞锁的 flush 一定会等待。** 不。`waitIfOngoing=false` 时立即返回 SKIPPED_DUE_TO_COLLISION，generation 为 -1。

**误解三：以为 force flush 可以撞锁跳过。** 不行。`force && !waitIfOngoing` 直接抛 IllegalArgumentException。

**误解四：以为 flush 完成就是完全耐久。** 不。`waitForCommitDurability` 在锁外继续等，listener 只在耐久性满足后收到成功。

**误解五：以为锁的顺序无关。** 有关。必须先拿 engine reset 读锁再拿 flushLock，反序会与 engine reset 形成死锁。

**误解六：以为 `afterFlushWithLock` 可以放到锁外。** 不行。放到锁外拿到的可能不是这次 flush 创建的提交点。

**误解七：以为每次 flush 都会真正提交。** 不。四条件都不满足时走 `FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED` 分支，generation 仍是上次提交的。

**误解八：以为 translog 恢复期间可以 flush。** 不行。`ensureCanFlush` 在 pendingTranslogRecovery 为真时抛异常，否则可能丢文档。

**误解九：以为两种 -1 generation 的 FlushResult 含义相同。** 不同。SKIPPED_DUE_TO_COLLISION 是撞锁跳过，PROCESSED_AND_NOT_PERFORMED 是拿到锁但四条件都不满足。

**误解十：以为 flush 期间写入必须停。** 不必。flushLock 只保护提交点与 translog 代的对应关系，写入继续走自己的锁；新写入落进轮转后的新 translog 代，由它保证不丢。

**误解十一：以为锁内回调 afterFlushWithLock 可以并发调用。** 不行。它在 flushLock 持有时同步调用，多个 flush 被锁串行，因此快照 generation 与回调参数严格一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushLock` / `flushHoldingLock` | 锁的持有、撞锁分流与提交四连 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `waitForCommitDurability` / `ensureCanFlush` | 锁外耐久等待与恢复期拦截 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `flush` / `FlushResult` / `FlushResultListener` | 参数转发、跳过标记与锁内回调 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `flush` / `waitIfOngoing` | 请求层读参数并转发到 engine |
| `server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java` | `flushHoldingLock` | 只读引擎的空实现 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`InternalEngine`、`Engine`、`IndexShard` 的源码出处。
- [Elasticsearch Flush API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/indices-flush.html)：force 与 wait_if_ongoing 参数的官方说明。
- [Lucene 官方文档](https://lucene.apache.org/core/10_0_0/index.html)：IndexWriter.commit 与 translog 配合的基础。

## 与主核 / AI 的关系

flushLock 的本质是"用最小临界区保护跨组件的一致性边界"。五条可迁移经验：

1. **锁只罩必须排他的部分。** 提交串行、写入并行，临界区越短吞吐越高。
2. **锁顺序是协议。** reset 读锁先于 flushLock，反序就是死锁。
3. **并发冲突要显式表达。** 撞锁返回带 UNKNOWN_GENERATION 的标记，调用方分支处理而非抛异常。
4. **快照回调留在锁内。** 需要"保证就是这次的"结果的回调必须在锁内完成。
5. **完成与耐久分开。** flush 逻辑完成不等于 durability 满足，listener 在最后一步才收到成功。
