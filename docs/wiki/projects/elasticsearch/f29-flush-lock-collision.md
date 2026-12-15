---
project: elasticsearch
feature: flush-lock-collision
title: Flush 锁与并发（续）：碰撞跳过、锁内回调与恢复屏障
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, flushLock, flushHoldingLock, engineReadLock, getEngineResetLock, ensureCanFlush, shouldPeriodicallyFlush, preCommitSegmentGeneration, commitIndexWriter, refreshLastCommittedSegmentInfos, flushListener, afterFlush, waitForCommitDurability, isFlushLockIsHeldByCurrentThread]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, flush, flushHoldingLock, FlushResult, FlushResultListener, afterFlushWithLock, FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION, FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED]
  - path: server/src/main/java/org/elasticsearch/index/engine/FlushListeners.java
    symbols: [FlushListeners, addOrNotify, afterFlush, lastCommit, locationCommitListeners, ContextPreservingActionListener]
  - path: server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java
    symbols: [ReadOnlyEngine, flushHoldingLock, shouldPeriodicallyFlush]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, flush, waitIfOngoing]
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/flush/FlushRequest.java
    symbols: [FlushRequest, waitIfOngoing, force, validate]
---

# Flush 锁与并发（续）：碰撞跳过、锁内回调与恢复屏障

## 先讲个场景

上一页讲了 `flushLock` 如何把提交过程串行化。但真正让它成为生产级机制的，是三个更细的问题：第二路 flush 撞上来时该怎么办？等待某个 translog 位置的回调凭什么相信它看到的是正确的提交点？还有，translog 还在恢复时为什么必须禁止 flush？`flushHoldingLock` 用 `tryLock` 加 `waitIfOngoing` 回答第一个问题——撞锁要么阻塞等待，要么立刻返回 `FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION`，并把"没做"这件事如实告诉调用方。它用 `afterFlushWithLock` 回答第二个——这个回调在锁内触发，调用方拿到的 generation 保证就是这次 flush 创建的那个。它用 `ensureCanFlush` 回答第三个——恢复未完成就提交，等于把还没重放完的 translog 截断，文档会真的丢。本页还展开一个容易忽略的细节：拿 flushLock 之前必须先拿 engine 的 reset 读锁，顺序反了会和并发的 engine reset 形成死锁。理解这四点，就理解了 ES 如何用一把普通 `ReentrantLock` 加上精确的顺序与语义约束，把高写入吞吐下的提交安全边界压到最小。对使用者而言，这些细节体现在两个可观测面上：`_flush` 请求返回体里的 `_shards.skipped` 字段对应碰撞跳过，而节点日志里 "acquired flush lock immediately / after blocking / detected an in-flight flush" 三条 trace 则标出每一次争用的结果。

<figure class="wiki-viz" data-viz="es-flushcol-gantt" data-kind="timeline-gantt" data-title="写入线程、flush 线程与碰撞请求的时间轴"></figure>

## 一句话职责

Flush 锁与本页机制的职责是：让并发 flush 要么等待要么显式跳过，让锁内回调看到确定的提交代数，并在恢复未完成时拒绝提交，从而不丢任何进行中的文档。

## 机制是什么

### 锁的取得顺序防死锁

`flushHoldingLock` 第一件事不是抢 flushLock，而是 `final var engineReadLock = engineConfig.getEngineResetLock().readLock(); engineReadLock.lock();`。注释写得很直白：若不先拿读锁，并发的 engine reset 会持有写锁、随后阻塞在 flushLock 上；而当前线程会阻塞在写锁的释放上，于是永远不释放 flushLock——环就形成了。先读后锁的顺序把这条环打断。复位路径也做了对称约束：`getEngineResetLock()` 由 `EngineConfig` 暴露，reader manager 的刷新监听还有 `AssertRefreshListenerHoldsEngineReadLock` 断言读锁被持有。锁顺序是本机制最关键的并发细节，比"用不用锁"更值得记住。

### tryLock 分出两条路

拿到读锁后才 `if (flushLock.tryLock() == false)`：为 false 时看 `waitIfOngoing`，为 false 就记一条 trace 并 `listener.onResponse(FlushResult.FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION)` 立即返回；为 true 则 `flushLock.lock()` 阻塞等待，并在拿到后记 "acquired flush lock after blocking"。tryLock 成功则直接记 "acquired flush lock immediately"。三种结果在日志里可区分，运维能据此判断是否有 flush 在互相碰撞。注释还说明：若 `force=true` 而 `waitIfOngoing=false`，方法在入口就断言失败并抛 `IllegalArgumentException`——强制 flush 不允许跳过，因为它往往服务于关闭或恢复这类必须完成的流程。

### 锁内的四个条件与提交步骤

拿着 flushLock 后，代码用四个条件决定是否真的提交：Lucene 有未提交变更（`hasUncommittedChanges()`）、调用方强制（`force`）、满足周期性 flush 条件（`shouldPeriodicallyFlush()`）、或上次提交里的本地检查点信息过时。任一成立才进 `ensureCanFlush()` 与后续动作。提交段依次是 `getTranslogLastWriteLocation()` 记下 commitLocation、`translog.rollGeneration()`、`preCommitSegmentGeneration.set(lastCommittedSegmentInfos.getGeneration() + 1)`、`commitIndexWriter(indexWriter, translog)`、`refresh("version_table_flush", SearcherScope.INTERNAL, true)`、`translog.trimUnreferencedReaders()`、更新 `lastFlushTimestamp`。这段必须整体排他——任何一步与 translog 回收交错都会破坏提交点与日志的对应关系。

### preCommitSegmentGeneration 记录下一个代数

注释解释了这一行为什么要在 commit 之前设：flush 期间若有新文档被索引、随后一次 refresh 把它们的 id 挪进版本表归档，归档需要为这些 id 记下正确的段代数；否则搜索分片看到该代数后就清空归档，可那些变更并不在刚完成的提交里。提前记录"下一个代数"让归档不会误判，是 version map 与 flush 之间的一条隐式契约。这条细节把本页与 f27 的归档屏障接上了。

### 锁内回调与提交后处理

`flushListener.afterFlush(generation, commitLocation)` 在锁内、提交成功后调用，通知等待某个 translog 位置的监听者。`listener.afterFlushWithLock(generation)` 也在锁内调用，但无论是否真的创建了新提交都会触发；它的注释明确：请求被跳过、或引擎根本不用 flushLock 时不会触发。之后 `finally` 里累加 `totalFlushTimeExcludingWaitingOnLock` 并 `flushLock.unlock()`，外层 `finally` 再 `engineReadLock.unlock()`。退出锁后才 `afterFlush(generation)`、按需要 `pruneDeletedTombstones()`、最后 `waitForCommitDurability(...)`。把"提交可见"与"提交持久"拆到锁的两侧，是本机制的第二层精细之处。

### 恢复未完成时拒绝 flush

`ensureCanFlush()` 只有一个检查：`if (pendingTranslogRecovery.get()) throw new PendingTranslogRecoveryException(...)`。注释说明 translog 恢复在 engine 完全构造后才发生，此时若允许 flush，提交成功而 translog 恢复失败，就会丢掉未重放的操作。这个检查位于四个条件成立之后、任何写盘动作之前，是最后一道闸门。`shouldPeriodicallyFlush()` 本身还会看 `shouldPeriodicallyFlushAfterBigMerge`、上次提交的本地检查点与 translog 代数差、以及 flush 阈值大小和时间——它回答"要不要 flush"，而 `ensureCanFlush` 回答"现在能不能 flush"。

### 只读引擎的空实现

`ReadOnlyEngine.flushHoldingLock` 完全不碰锁：`listener.onResponse(new FlushResult(false, lastCommittedSegmentInfos.getGeneration()))`，`shouldPeriodicallyFlush()` 直接返回 false。因为只读引擎没有写入、没有 translog 轮转，也就没有需要串行化的提交。它从侧面说明 flushLock 的存在理由完全来自"写入与提交并发"这一事实——去掉写入，锁与碰撞分支都失去意义。

<figure class="wiki-viz" data-viz="es-flushcol-sequence" data-kind="sequence-diagram" data-title="两路 flush 竞争的取锁与回调时序"></figure>

## 数据结构长什么样

### InternalEngine 的锁字段

`InternalEngine` 有 `private final ReentrantLock flushLock = new ReentrantLock()`，与 `versionMap`、`localCheckpointTracker`、`lastCommittedSegmentInfos` 并列。`isFlushLockIsHeldByCurrentThread()` 只是 `flushLock.isHeldByCurrentThread()` 的包装，供 `acquireLastIndexCommit` 等路径断言当前线程确实在锁内——`acquireLastIndexCommit` 在 `flushFirst=true` 时用 `FlushResultListener.wrap` 的锁内回调取 index commit，并断言拿到的代数与 flush 代数一致，所以必须在 `afterFlushWithLock` 回调里做。这些字段共同构成"提交可见性"的状态集合。

### FlushResult 的两个哨兵值

`Engine.FlushResult` 是 record `(boolean skippedDueToCollision, long generation)`，带两个静态哨兵：`FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION = new FlushResult(true, UNKNOWN_GENERATION)` 与 `FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED = new FlushResult(false, UNKNOWN_GENERATION)`。前者表示压根没抢到锁、没做 flush；后者表示抢到锁并处理了请求，但最终没创建新提交。两者 generation 都是 -1，区别只在第一个布尔位——调用方据此判断"要不要重试"与"能不能相信 generation"。

### FlushResultListener 的锁内钩子

`FlushResultListener extends ActionListener<FlushResult>`，多一个 `default void afterFlushWithLock(long generation) {}`。静态 `NOOP` 什么都不做；`wrap(delegate)` 用 `NOOP::afterFlushWithLock` 包装普通 listener，`wrap(delegate, LongConsumer)` 让调用方传自己的回调。注释强调这个钩子只在真的拿到 flushLock 时调用，且在锁释放前完成——因此回调里取到的 generation 与 commitLocation 属于同一次提交，不会被后来的 flush 覆盖。

### FlushRequest 的 waitIfOngoing

`FlushRequest` 持有 `waitIfOngoing` 布尔，默认 true；`waitIfOngoing()` 与 `waitIfOngoing(boolean)` 是读写口，`validate()` 检查 `force && waitIfOngoing == false` 非法。`RestFlushAction` 从 URL 参数 `wait_if_ongoing` 读它，`FlushRequestBuilder.setWaitIfOngoing` 提供构建器入口。分片侧 `IndexShard.flush(FlushRequest, listener)` 把 `request.waitIfOngoing()` 与 `request.force()` 取出，透传给 `engine.get().flush(force, waitIfOngoing, ...)`——REST 参数到引擎分支之间只有这一层薄转发。

### FlushListeners 的位置等待队列

`FlushListeners` 用 `volatile Tuple<Long, Translog.Location> lastCommit` 记最近一次提交，用 `volatile List<Tuple<Translog.Location, ActionListener<Long>>> locationCommitListeners` 存等待队列。`addOrNotify(location, listener)` 先在 synchronized 外读一次 lastCommit，若位置已可见就直接回调；否则进 synchronized 二次检查后注册，并用 `ContextPreservingActionListener.wrapPreservingContext` 保留线程上下文。`afterFlush(generation, lastCommitLocation)` 把 <= 该位置的监听者挑出来触发，其余重新入队。这是"等待某个 translog 位置被提交"的实现，与 flushLock 互补：一个管互斥，一个管等待条件。

### 提交持久性的两阶段

`addFlushListener` 的注释明确：flush 不等于 commit durability，想要持久必须调用方另行处理；它唯一调用方是 PostWriteRefresh，只需要提交代数对搜索分片可见，不需要特殊持久逻辑（节点间直接通信）。`waitForCommitDurability(generation, listener)` 默认 `checkGenerationFlushed`——若 `lastCommittedSegmentInfos.getGeneration() < generation` 就报 `IllegalStateException`，否则回调成功。子类可覆写它加入真正的持久化等待。可见性与持久性在锁的两侧被分别确认。

### 异常与统计的分工

提交段捕获到 `AlreadyClosedException` 时走 `failOnTragicEvent(e)` 再抛出，其他异常统一包成 `FlushFailedEngineException`。外层 catch 里只有 `FlushFailedEngineException` 会 `maybeFailEngine("flush", ex)`——它意味着引擎遇到了致命故障，需要让分片下线与恢复；普通 Exception 只 `reportFlushFailure` 并回调 onFailure。`finally` 里的 `totalFlushTimeExcludingWaitingOnLock` 排除的是"等待其他 flush 的时间"，只统计真正拿锁后的工作耗时，因此这个指标能反映提交本身的成本，而不受锁竞争干扰。

<figure class="wiki-viz" data-viz="es-flushcol-branches" data-kind="flow-chart" data-title="锁竞争时的等待与跳过分支"></figure>

## 怎么实现的

### 第一步：入口的两次转发

REST 请求经 `RestFlushAction` 读 `wait_if_ongoing` 参数进 `FlushRequest`；`IndexShard.flush` 把 `waitIfOngoing` 与 `force` 透传给 `Engine.flush(force, waitIfOngoing, listener)`；后者用 `FlushResultListener.wrap(listener)` 包一层再调 `flushHoldingLock`。`Engine.flush` 用 `try (acquireEnsureOpenRef())` 保证调用期间引擎不关闭。这三层都是薄转发，真正的分支在 flushHoldingLock 里。

### 第二步：先读锁后 flushLock

`engineConfig.getEngineResetLock().readLock().lock()` 必须在 `flushLock` 之前，顺序不可交换。源码注释用四句话描述死锁的形成：当前线程等写锁释放、reset 线程持写锁等 flushLock、当前线程持 flushLock 不放。先读后锁让 reset 无法在那条环上等待。外层 `finally` 释放读锁，内层 `finally` 释放 flushLock，嵌套顺序正好相反。

### 第三步：tryLock 决定跳过还是等待

`flushLock.tryLock()` 失败时读 `waitIfOngoing`：false 就立即 `onResponse(SKIPPED_DUE_TO_COLLISION)` 并 return，连后面的条件判断都不做；true 就阻塞在 `flushLock.lock()`。force flush 在入口就被禁止与 waitIfOngoing=false 组合，所以"强制但跳过"这条非法组合不会走到判断处。三种日志分别标记立即拿到、等待后拿到、检测到来袭 flush 且不阻塞。

### 第四步：四条件筛选是否真的提交

`hasUncommittedChanges()`、force、`shouldPeriodicallyFlush()`、本地检查点过时四者取或。条件不成立时走 else 分支：`generation = lastCommittedSegmentInfos.getGeneration()`，不做任何写盘。条件成立才 `ensureCanFlush()`——pendingTranslogRecovery 为真就抛 `PendingTranslogRecoveryException`，由 catch 块 `maybeFailEngine("flush", ex)` 与 `reportFlushFailure(ex)` 处理。

### 第五步：锁内提交段

`translog.rollGeneration()` 先轮转到新代，`preCommitSegmentGeneration.set(gen+1)` 预告代数，`commitIndexWriter` 提交 Lucene，`refresh("version_table_flush", INTERNAL, true)` 清掉旧版本值，`trimUnreferencedReaders()` 回收不再引用的 translog reader。若 `writeLocationAfterFlush` 与 commitLocation 不同且已无未提交变更，就把 commitLocation 更新为后者——注释要求按这个顺序检查，否则可能把下一个 flush 才该清的变更算进来。

### 第六步：锁内回调与锁外收尾

提交成功后先 `refreshLastCommittedSegmentInfos()` 拿 generation，再 `flushListener.afterFlush(generation, commitLocation)` 唤醒位置等待者，最后 `listener.afterFlushWithLock(generation)`。锁释放后 `afterFlush(generation)`、按 `isEnableGcDeletes()` 决定是否 `pruneDeletedTombstones()`、`waitForCommitDurability(generation, ...)` 等待持久化。异常路径里 `FlushFailedEngineException` 走 `maybeFailEngine` 与 `reportFlushFailure`，其他 Exception 只报失败——区分"引擎级失败"与"普通失败"。

### 第七步：等待者的批次唤醒

`FlushListeners.afterFlush` 先更新 `lastCommit`，再在 synchronized 里遍历 `locationCommitListeners`，`location.compareTo(lastCommitLocation) <= 0` 的进 `listenersToFire`，其余进 `listenersToReregister`；出同步块后统一 `fireListeners` 回调。这样一次 flush 能唤醒一批等待者，又不把还没被覆盖的位置误通知。回调抛异常只记 warn，不影响其他等待者。

## 一次操作里数据怎么变

跟踪一次写入线程与两路 flush 请求的交错。

| 步 | 写入线程 / 请求 A | 请求 B |
|---|---|---|
| 0 | 写内存缓冲与 translog | — |
| 1 | A 拿 engine 读锁、tryLock 成功 | — |
| 2 | A rollGeneration、提交、refresh、trim | B 到达，tryLock 失败 |
| 3 | A 调 afterFlush 与 afterFlushWithLock | `waitIfOngoing=false` 立即跳过 |
| 4 | A 释放 flushLock 与读锁 | 或 `waitIfOngoing=true` 阻塞等待 |
| 5 | A 锁外等待 commit durability | B 拿到锁，看到已提交状态 |
| 6 | B 四条件均不成立，不写盘 | B 返回 PROCESSED_AND_NOT_PERFORMED |

### 跳过不是失败

`FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION` 是一个正常响应，不是异常。`waitIfOngoing=false` 的调用方本来就说"我不想等"，跳过正是它要的语义；强制 flush 不允许这种组合，因为关闭或恢复流程必须等到提交完成。

### 处理了但没提交

`FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED` 表示拿到了锁、检查了条件，但没有创建新提交——最后一次提交的 generation 仍是有效的，只是没变化。它与"跳过"的区别是：前者 generation 可读，后者 generation 是 -1。

### 为什么锁内回调可信

`afterFlushWithLock` 在 flushLock 释放前触发，此时不会有另一个提交改变 `lastCommittedSegmentInfos`。调用方在这个回调里拿 generation 或 index commit，能保证对应刚完成的提交；若放到锁外，下一路 flush 可能已经提交了新代。

### 恢复屏障防的是哪类丢失

translog 恢复尚未完成时，内存里的操作还没全部重放进 Lucene。若此时 flush 成功提交并把 translog 截断，未重放的操作就永远消失了。`ensureCanFlush` 在写盘之前抛异常，把这条路径彻底堵住。

### 位置等待与锁等待是两件事

`waitIfOngoing` 等的是 flushLock 这把互斥锁；`FlushListeners.addOrNotify` 等的是某个 translog 位置被提交。前者是"轮到我"，后者是"轮到我的数据"。两者独立运作：一次 flush 可以同时满足多条位置等待，而后面的 flush 仍要排队抢锁。

### 只读引擎没有这条链

`ReadOnlyEngine` 不写 translog、不提交，所以它直接回一个带当前 generation 的 FlushResult，不碰锁、不检查条件。这解释了为什么 flushLock 与碰撞分支只出现在可写引擎里。

### 一次成功的提交里代数怎么变

提交前 `lastCommittedSegmentInfos.getGeneration()` 记为 G，`preCommitSegmentGeneration` 设为 G+1 供归档使用；`commitIndexWriter` 生成新提交点，`refreshLastCommittedSegmentInfos()` 后 generation 变成 G+1；`flushListener.afterFlush(G+1, commitLocation)` 唤醒等待位置 <= commitLocation 的监听者；`afterFlushWithLock(G+1)` 让锁内回调拿到同一个代数。整个过程中 generation 只前进一次，等待者与回调看到的是同一个值——这正是"锁内回调可信"的具体含义。

## 关键取舍

### 阻塞等待 vs 显式跳过

`waitIfOngoing=true` 让调用方等到提交完成，语义简单但可能拖慢请求；false 用一次立即返回换取不阻塞，代价是调用方必须理解"跳过"响应并自行决定重试。ES 把选择交给请求方，而不是内置一个超时。

### 锁内回调 vs 锁后回调

锁内回调能给出确定的 generation，但回调代码运行在临界区里，不能做慢操作；锁后回调自由但看不到确定的提交点。ES 用两个钩子分别承载"必须一致"与"可以慢"的工作。

### 可见性 vs 持久性

`flushListener` 与 `afterFlushWithLock` 在锁内确认提交可见，`waitForCommitDurability` 在锁外确认持久。把两件事分开让默认实现可以只对可见性负责，需要真正持久的子类再覆写。

### 恢复安全 vs 提交及时

`ensureCanFlush` 在恢复期间一律拒绝，哪怕写入压力很大、translog 很长。宁可暂缓提交也不能丢数据，这是恢复屏障的价值取向。

## 边界与常见误解

**误解一：以为 `waitIfOngoing=false` 会让 flush 失败。** 不会。它返回一个 `skippedDueToCollision=true` 的正常响应，generation 为 -1。

**误解二：以为 force=true 可以搭配 waitIfOngoing=false。** 不行。`FlushRequest.validate()` 与 `flushHoldingLock` 入口都会拒绝这个组合。

**误解三：以为 `afterFlushWithLock` 每次 flush 都会触发。** 请求被跳过或引擎不使用 flushLock 时不会触发。

**误解四：以为 flush 完成就等于提交已持久。** 不等于。`waitForCommitDurability` 默认只检查可见代数，真正持久化由子类另行保证。

**误解五：以为 `ensureCanFlush` 检查的是阈值。** 不是。它只检查 `pendingTranslogRecovery`；要不要 flush 由 `shouldPeriodicallyFlush` 等四个条件决定。

**误解六：以为锁顺序可以调换。** 不可以。先读锁后 flushLock 是为了打断与 engine reset 的死锁环，反过来会形成环。

**误解七：以为 `FLUSH_REQUEST_PROCESSED_AND_NOT_PERFORMED` 等于跳过。** 不是。它表示处理了请求但没创建新提交，generation 仍可用。

**误解八：以为 `lastCommit` 的位置比较可以用相等以外的方式。** `addOrNotify` 与 `afterFlush` 都用 `compareTo(...) <= 0 / >= 0` 判断覆盖，位置相等视为已覆盖。

**误解九：以为只读引擎也走 flushLock 分支。** `ReadOnlyEngine.flushHoldingLock` 直接回调返回，不碰锁。

**误解十：以为 `totalFlushTimeExcludingWaitingOnLock` 包含抢锁等待。** 它从 `tryLock` 成功后才计时，排除的正是等待其他 flush 的时间。

**误解十一：以为位置相等不算已覆盖。** `addOrNotify` 用 `lastCommitBeforeSynchronized.v2().compareTo(location) >= 0`、`afterFlush` 用 `location.compareTo(lastCommitLocation) <= 0` 判断，相等都视为已覆盖，避免重复通知。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushHoldingLock` / `flushLock` / `engineReadLock` | 取锁顺序、tryLock 分流与提交段 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `ensureCanFlush` / `preCommitSegmentGeneration` / `waitForCommitDurability` | 恢复屏障、代数预告与持久性等待 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `FlushResult` / `FlushResultListener` / `afterFlushWithLock` | 跳过哨兵与锁内回调 |
| `server/src/main/java/org/elasticsearch/index/engine/FlushListeners.java` | `addOrNotify` / `afterFlush` / `lastCommit` | translog 位置等待队列 |
| `server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java` | `flushHoldingLock` | 无写入引擎的空实现 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `flush` / `waitIfOngoing` | REST 参数到引擎的薄转发 |
| `server/src/main/java/org/elasticsearch/action/admin/indices/flush/FlushRequest.java` | `waitIfOngoing` / `validate` | 参数默认与非法组合校验 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`InternalEngine`、`Engine`、`FlushListeners` 的源码出处。
- [Elasticsearch Flush API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/indices-flush.html)：`wait_if_ongoing` 与 `force` 参数的官方说明。

## 与主核 / AI 的关系

一把锁能不能守住一致性，取决于顺序、语义与失败路径是否都讲清楚。五条可迁移经验：

1. **锁顺序要先于锁本身设计。** 先拿 reset 读锁再拿 flushLock，打断与 engine reset 的死锁环。
2. **争用要给出显式语义。** 跳过与等待都是合法结果，用不同的结果对象告诉调用方发生了什么。
3. **一致性回调放在临界区内。** 需要确定代数的回调在锁释放前触发，慢操作放到锁外。
4. **恢复期一律拒绝提交。** 未重放的操作不能被提交截断，安全优先于及时。
5. **互斥与条件等待分开。** 一把锁管"轮到谁"，一个位置队列管"数据是否被覆盖"，两者独立组合。
