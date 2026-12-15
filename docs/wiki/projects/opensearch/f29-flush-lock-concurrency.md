---
project: opensearch
feature: flush-lock-concurrency
title: Flush 锁与并发：读锁放行写入、flushLock 串行提交、drain 关闭丢文档窗口
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, flush, flushLock, flushActiveTranslogBatches, activeBatches, activeBatch, shouldPeriodicallyFlush, commitIndexWriter, pruneDeletedTombstones]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [Engine, flush, rwl, readLock, writeLock, ReleasableLock]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, ensureCanFlush, rollTranslogGeneration, trimUnreferencedReaders]
  - path: server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java
    symbols: [FlushFailedEngineException]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Translog, rollGeneration, syncBeforeRollGeneration]
---

# Flush 锁与并发：读锁放行写入、flushLock 串行提交、drain 关闭丢文档窗口

## 先讲个场景

一个批量导入任务正把几百万篇文档灌进单个分片，八个写入线程并发调用 `index`。与此同时 translog 的大小越过了刷新阈值，后台触发一次 flush。你最担心的画面出现了：flush 正在把一个提交点写到磁盘，而某个写入线程刚把文档加进 Lucene、还没来得及把对应操作追加进 translog——如果提交点此时落盘，这篇文档就处于「索引里有、日志里没有」的中间态，一旦紧接着崩溃，恢复时既不会从提交点看到它，也无法从 translog 重放它，文档静默丢失。

真正让人困惑的是，OpenSearch 的 flush 并没有「锁住所有写入」。它拿的是引擎的**读锁**，与同样持读锁的 `index`、`delete` 并发运行。也就是说，提交期间写入线程照样在往里灌文档。那么，是什么机制保证了「提交点落盘的那一刻，不存在尚未记入日志的在途文档」？答案藏在两把锁的分工，以及提交前那一步不起眼的 `flushActiveTranslogBatches()` 里。这一页就把 flush 的锁结构拆开看：为什么是两把而不是一把，为什么外层是读锁，`tryLock` 失败时何时返回、何时阻塞，以及那个危险的中间窗口究竟怎么被关掉。

## 一句话职责

`flush` 用引擎级 `readLock` 允许写入并发，用独立的 `flushLock` 把并发的 flush 串行化，并在提交前先 drain 掉在途的 translog 批次，确保提交点不遗漏任何已进 Lucene、未进日志的操作。

## 机制是什么

### 两把锁，两种粒度

`InternalEngine` 里有两把职责完全不同的锁。一把是从 `Engine` 继承的 `rwl`（`ReentrantReadWriteLock`），它派生出 `readLock` 与 `writeLock`，保护的是**引擎生命周期**：关闭、强制刷写关闭这类操作拿写锁，独占一切；而 `index`、`delete`、`get`、`flush` 这些日常操作拿读锁，彼此可以并发。另一把是 `InternalEngine` 自己声明的 `flushLock`，一个 `ReentrantLock`，它只保护**flush 本身**——保证同一时刻只有一个 flush 真正走到提交。

这两把锁是嵌套关系而非并列：`flush` 先 `readLock.acquire()`，再在这个读锁的保护区间内去抢 `flushLock`。读锁负责「flush 与 close 不能同时发生」，flushLock 负责「两个 flush 不能同时提交」。少了任何一把都会出问题：只靠读锁的话，多个读线程可以同时进入 flush，出现两个并发提交；只靠 flushLock 的话，close 可能在 flush 提交到一半时关闭存储。

### 为什么外层是读锁，而不是写锁

如果把 flush 放在 `writeLock` 下，它就会独占引擎——提交期间所有 `index`、`delete` 全部阻塞。一次 flush 包含 translog 轮转、Lucene 提交、可能的 fsync，耗时可能是几十毫秒到数秒；在这段时间里挡住全部写入，吞吐会断崖式下跌。用读锁则让 flush 与写入并行，写入线程照常往内存 buffer 和 translog 追加，代价是必须用别的手段处理「写入与提交交叉」的一致性问题。这个手段就是 drain 在途批次，见下文。

### 丢文档窗口在哪、怎么关

每个写入操作在 `InternalEngine` 里走的是「先加进 Lucene，再追加 translog」的顺序。这两步之间有一个短暂窗口：文档已在索引里，但日志里还没有它的记录。`InternalEngine` 用一个 `ThreadLocal<TranslogBatchScope>`（字段 `activeBatch`）和一个并发集合 `activeBatches` 追踪所有处于这个窗口的批次。

flush 在拿到 `flushLock` 之后、建立提交点之前，第一件事就是调 `flushActiveTranslogBatches()`：遍历 `activeBatches`，逐个 `batch.flush()`，强制把这些在途批次里的 translog 追加落定。这样一来，当提交点真正写入时，所有「已进 Lucene」的操作都已经在日志里有对应记录——窗口被关闭了。drain 过程中若遇到 `AlreadyClosedException`，或 `translogManager.getTragicExceptionIfClosed()` 非空，说明引擎已因悲剧事件关闭，异常被重抛；其他普通失败只记一条 debug 日志，继续处理剩余批次。

<figure class="wiki-viz" data-viz="os-flush-lock-timeline" data-kind="timeline-gantt" data-title="写入线程与 flush 线程的两把锁持有时间轴"></figure>

## 数据结构长什么样

### 两把锁的声明位置

`Engine` 里声明读写的根锁：`protected final ReentrantReadWriteLock rwl = new ReentrantReadWriteLock();`，紧跟着 `protected final ReleasableLock readLock = new ReleasableLock(rwl.readLock());` 与 `writeLock`。`ReleasableLock` 是可 `try-with-resources` 的包装，`.acquire()` 返回一个 `Releasable`，离开作用域自动解锁——这正是 flush 里 `try (ReleasableLock lock = readLock.acquire())` 的写法来源。`InternalEngine` 里另有一行 `private final Lock flushLock = new ReentrantLock();`，它不参与 `rwl`，是纯粹的 flush 互斥量；旁边还有一个 `optimizeLock`，专门用于 force merge，与 flush 无关。

| 锁 | 类型 | 声明处 | 保护对象 | 谁拿它 |
|---|---|---|---|---|
| `rwl` / `readLock` | `ReentrantReadWriteLock` 读锁 | `Engine` | 引擎生命周期 | `index`、`delete`、`get`、`flush` 等 |
| `rwl` / `writeLock` | 同一把锁的写锁 | `Engine` | 引擎生命周期（独占） | `close`、`flushAndClose` |
| `flushLock` | `ReentrantLock` | `InternalEngine` | flush 提交互斥 | 仅 `flush` |
| `optimizeLock` | `ReentrantLock` | `InternalEngine` | force merge 互斥 | `forceMerge` |

### 在途批次追踪器

`activeBatch` 是一个 `ThreadLocal<TranslogBatchScope>`，让每个写入线程拿到自己在当前批次的作用域；`activeBatches` 是一个 `ConcurrentHashMap.newKeySet()` 生成的并发集合，登记所有尚未结束的批次。写入开始时创建 `TranslogBatchScope` 并 `activeBatches.add(batch)`，结束时 `onTranslogBatchFinished` 把它移除。flush 的 `flushActiveTranslogBatches()` 遍历的正是这个集合——它把「哪些写入正卡在日志追加之前」变成了一个可枚举的清单，而不是靠锁把所有写入挡住。

### 提交点里的 local checkpoint

flush 判断「这次要不要真的提交」时，会读 `lastCommittedSegmentInfos.userData` 里的 `SequenceNumbers.LOCAL_CHECKPOINT_KEY`，与当前已处理的 local checkpoint 比较。提交点不只是一个文件指针，它的 `userData` 里带着 translog UUID 和处理进度。这解释了为什么 drains 和 translog 轮转必须在提交之前完成：提交点一旦写入，它记录的 local checkpoint 就成了恢复的起点，与 translog 的 generation 必须严格对齐。

### ReleasableLock 为什么值得包一层

`readLock` 与 `writeLock` 的类型不是裸 `Lock`，而是 `ReleasableLock`——它持有原生锁的引用，`.acquire()` 返回一个 `Releasable`，配合 `try (ReleasableLock lock = readLock.acquire())` 的写法，离开代码块时由编译器保证解锁。这一点对 flush 尤为关键：flush 的临界区里有提交、刷新、日志回收等多个可能抛异常的调用，任何一条异常路径若漏掉 `unlock()`，都会让后续所有需要读锁的操作永久挂住。用 `try-with-resources` 把解锁绑定到作用域，等于把「不会漏解锁」变成语法层面的保证，而不是靠每个 catch 分支手写。`flushLock` 没有这样包装，所以它必须自己在 `finally` 里 `unlock()`——这正是两把锁在代码形态上的明显差别。

### 一个调用栈里的三层职责

把三样东西叠起来看更清楚：`ReleasableLock readLock` 管的是「flush 期间不能被 close」，`flushLock` 管的是「同一时刻只有一个 flush 提交」，`activeBatches` 管的是「提交点不能漏掉在途写入」。三者互相独立，分别对应生命周期、操作互斥、数据一致性三个维度。很多人只读到 `flushLock` 就以为它是全局写入锁，实际上它既不管写入、也不管 close，只管 flush 之间别撞车；数据一致性是第三样东西（drain）承诺的，与锁无关。把这三件事分开记，才不会在排障时把「写入慢」「flush 排队」「丢文档」三类现象混为一谈。

## 怎么实现的

### 第一步：先把入参契约钉死

`flush(boolean force, boolean waitIfOngoing)` 开篇两次 `ensureOpen()`（一次在方法入口，一次在拿到读锁之后），随后校验一对互斥参数：`force == true && waitIfOngoing == false` 是非法的——先 `assert`，再抛 `IllegalArgumentException`，文案是 `wait_if_ongoing must be true for a force flush`。含义是：强制 flush 必须有始有终地等到底，不允许「强推但半途而废」。

### 第二步：拿引擎读锁，进入生命周期保护区

整个 flush 体包在 `try (ReleasableLock lock = readLock.acquire())` 里。这把读锁保证 flush 期间 `close`、`flushAndClose` 这类持写锁的操作不会与其交叉——一旦有 close 想进来，它必须等所有读锁（含正在 flush 的这个）释放。进入后再次 `ensureOpen()`，防止在等读锁期间引擎已被关闭。

### 第三步：tryLock 与 waitIfOngoing 的分叉

关键代码是 `if (flushLock.tryLock() == false)`。抢不到时：若 `waitIfOngoing == false`，直接 `return`——这次 flush 作废，不排队；若为真，则记 `logger.trace("waiting for in-flight flush to finish")`，调 `flushLock.lock()` 阻塞等待，拿到后记 `acquired flush lock after blocking`。抢到时记为 `acquired flush lock immediately`。`Engine.flush()` 这个无参 final 方法固定调用 `flush(false, false)`，也就是「非强制、不等待」—— periodic flush 走这条路，遇到正在进行的 flush 就跳过；而恢复后的 flush 调 `flush(false, true)`，宁愿等也要完成。

### 第四步：drain 在途 translog 批次

拿到 `flushLock` 后第一句就是 `flushActiveTranslogBatches()`。它遍历 `activeBatches`，对每个 `batch.flush()`。这是关闭「Lucene 已加、translog 未记」窗口的动作——提交点必须建立在这些批次全部落定之后，否则可能固化一个不含最新操作的提交点。

### 第五步：四项提交判据

drain 之后才判断这次是否真要提交，四个条件是「或」关系：Lucene 有未提交改动（`documentIndexWriter.hasUncommittedChanges()`）；调用方强制（`force`）；周期性条件成立（`shouldPeriodicallyFlush()`）；或当前已处理 local checkpoint 大于上次提交点里记录的那个。任一条成立才进入提交，否则什么都不写——这让「空 flush」几乎零成本。

### 第六步：提交事务与 finally 解锁

提交序列为：`translogManager.ensureCanFlush()` 确认没有挂起的恢复；`rollTranslogGeneration()` 轮转日志代；按 segment replication 场景决定是否先 `acquireLastIndexCommit(false)` 保住旧提交点；`commitIndexWriter(documentIndexWriter, translogManager.getTranslogUUID())` 写新提交点；`refresh("version_table_flush", INTERNAL, true)` 清掉旧版本值；`translogManager.trimUnreferencedReaders()` 回收不再引用的旧日志。无论成功失败，`finally` 里必调 `flushLock.unlock()`。出了读锁作用域后，若 `isEnableGcDeletes()` 为真再 `pruneDeletedTombstones()`——这步刻意放在锁外，避免拖长临界区。

### 第七步：失败定性

提交段 catch 两类异常：`AlreadyClosedException` 走 `failOnTragicEvent(e)` 原样抛出；其他异常统一包成 `FlushFailedEngineException(shardId, e)`。外层再 catch 这个异常，调 `maybeFailEngine("flush", ex)` 决定是否把引擎判失败，然后重抛。也就是说，一次 flush 失败不只是返回错误——它可能是引擎级别悲剧事件的入口。

### 第八步：谁在调用这条路径

除 periodic flush 的 `flush(false, false)`，恢复完成后的 `onAfterTranslogRecovery` 调 `flush(false, true)`（等到底，见下一页）；`flushAndCloseInternal` 在持写锁后调无参 `flush()`；force merge 在 `maxNumSegments` 合并且 `flush` 参数为真时调 `flush(false, true)`。同一份实现被不同调用方用不同的等待语义复用，这正是 `waitIfOngoing` 参数存在的理由。

<figure class="wiki-viz" data-viz="os-flush-lock-sequence" data-kind="sequence-diagram" data-title="两个写入线程与 flush 线程获取 readLock、flushLock 的时序"></figure>

## 一次操作里数据怎么变

看一次「写入线程 A 正在提交批次、后台 periodic flush 到来、随后第二个强制 flush 到来」的交错：

<figure class="wiki-viz" data-viz="os-flush-lock-wait-flow" data-kind="flow-chart" data-title="tryLock 抢锁失败后按 waitIfOngoing 返回或阻塞的分支"></figure>

| 时刻 | 写入线程 A | flush-1（periodic） | flush-2（force） | 锁状态 |
|---|---|---|---|---|
| T0 | `index` 拿 `readLock`，创建批次并加入 `activeBatches` | — | — | readLock 共享持有 |
| T1 | 文档已进 Lucene，translog 追加未落定 | `readLock.acquire()` 成功 | — | 两个读锁持有者 |
| T2 | — | `flushLock.tryLock()` 成功 | — | flushLock 被 flush-1 持有 |
| T3 | — | `flushActiveTranslogBatches()` 把 A 的批次 flush 掉 | — | 丢文档窗口关闭 |
| T4 | A 完成批次，移出 `activeBatches` | 轮转 translog、写提交点、清版本表 | `flushLock.tryLock()` **失败** | flush-2 进入分支 |
| T5 | — | 仍在提交 | `waitIfOngoing=true` → `flushLock.lock()` 阻塞 | flush-2 等待 |
| T6 | — | `flushLock.unlock()` | 拿到锁，drain + 判据 → 空 flush 直接返回 | 锁交接 |

T2 到 T4 这段是本页的核心：flush-1 在提交前主动 drain 了线程 A 的在途批次，所以提交点里不会漏掉 A 的文档。T5 展示的是另一个维度：flush-2 因为 `waitIfOngoing=true` 而排队，若它是 periodic 的 `flush(false, false)`，则在 T4 那一步就会直接返回，把提交机会让给正在进行的 flush-1。注意即使 flush-2 在 T6 拿到锁，由于 drain 之后已无未提交改动、也不是强制，四项判据全不成立，它什么也不写——这是一次「空转」的 flush，代价只是抢了一次锁。

再看一次恢复触发的 flush 与 periodic flush 的差异。恢复完成后 `onAfterTranslogRecovery` 调的是 `flush(false, true)`：重放已经把历史操作写回内存和索引，这时必须有一次提交把这些重放结果固化，所以哪怕有另一个 flush 正在跑也要等到底。反观 periodic 路径调用的是无参 `Engine.flush()`，内部固定 `flush(false, false)`：此时 translog 只是越过了大小阈值，晚一个周期提交不会丢数据，遇到在途 flush 就干脆跳过。同一个方法、同一个 `flushLock`，靠 `waitIfOngoing` 一个布尔把「必须成」和「可放弃」两种语义分开，这是这段代码最简练的设计点。

最后看失败时的走向。假设 T4 提交阶段 `commitIndexWriter` 抛出 IOException：它会被包成 `FlushFailedEngineException`，外层 `maybeFailEngine("flush", ex)` 判定后重抛；但 `finally` 里的 `flushLock.unlock()` 已经执行，所以等待中的 flush-2 不会被永久卡住。提交点仍是旧的、translog 已经轮转过一次，恢复时会多重放一段日志，但不会丢任何已确认的文档——这正是「先 drain、再轮转、后提交」顺序带来的安全余量。

## 关键取舍

**读锁换吞吐，drain 换一致性。** flush 与写入都持 `readLock`，换来提交期间不阻塞写入的吞吐；代价是必须显式追踪在途批次并在提交前 drain，用一段额外逻辑替代「粗暴锁住写入」。这是典型的以复杂度换并发度。

**`tryLock` + 立即返回，而不是排队。** periodic flush 用 `flush(false, false)`，抢不到锁就跳过，避免 flush 在负载高时堆积成一长串排队提交、把尾延迟越拖越长。代价是这次不提交，translog 继续增长，靠下一次周期重试。

**`flushLock` 独立于 `rwl`。** 不复用 `writeLock` 来串行 flush，是因为写锁会把所有写入挡在门外；单独一把只管提交的锁，让「flush 之间互斥」与「flush 与写入并发」两个需求同时成立。

**drain 失败只记日志，不中断提交。** `flushActiveTranslogBatches` 对普通异常只记 debug，因为那批操作的失败由拥有它的请求自己上报；只有引擎已关闭这类悲剧信号才重抛。这让一次批次失败不会连累整次 flush。

## 边界与常见误解

- **以为 flush 拿写锁、会挡住写入，其实它拿的是读锁**：`index`、`delete` 也持读锁，三者在引擎生命周期层面并发；真正独占的写锁只留给 `close`、`flushAndClose`。
- **以为两把锁是一把，其实分工不同**：`readLock` 防的是 close 与 flush 交叉，`flushLock` 防的是两个 flush 同时提交；flush 先拿读锁再抢 flushLock，是嵌套而非并列。
- **以为 flush 靠锁住写入来防止丢文档，其实靠的是提交前 drain**：窗口「Lucene 已加、translog 未记」由 `activeBatches` 追踪，`flushActiveTranslogBatches()` 在提交点之前把它关闭，写入本身从不被暂停。
- **以为所有 flush 都会等锁，其实取决于 `waitIfOngoing`**：`flush(false, false)` 抢不到就 `return`（periodic 路径），`flush(false, true)` 才 `flushLock.lock()` 阻塞等待；强制 flush 则被强制要求 `waitIfOngoing=true`。
- **以为 `flushLock` 在读完提交判据后才释放，其实在 `finally` 里无条件释放**：无论提交成功、抛 `FlushFailedEngineException` 还是悲剧事件，锁都会解开，不会把后续 flush 永久卡死。
- **以为 `pruneDeletedTombstones` 也在锁内，其实它在读锁作用域之外**：这个清理动作被刻意放到最后、锁外执行，避免延长持有读锁的时间。
- **以为读锁要靠手写 `unlock()` 释放，其实它由 `try-with-resources` 自动完成**：`readLock.acquire()` 返回 `Releasable`，离开 `try` 块即解锁；只有没被包装的 `flushLock` 才需要在 `finally` 里显式 `unlock()`。漏掉后者会让后续所有 flush 永久挂住，这也是两者代码形态最值得留意的区别。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `flush` | 双锁协同的主实现，`tryLock` 分叉与四项提交判据 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `flushLock` | 独立的 flush 互斥锁，保证同一时刻只有一个提交 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `flushActiveTranslogBatches` | 提交前 drain 在途批次，关闭丢文档窗口 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `activeBatches` / `activeBatch` | 在途批次的并发集合与线程本地作用域 |
| `server/src/main/java/org/opensearch/index/engine/Engine.java` | `rwl` / `readLock` / `writeLock` | 引擎生命周期读写锁，`ReleasableLock` 包装 |
| `server/src/main/java/org/opensearch/index/engine/Engine.java` | `flush` | 无参 final 方法，固定 `flush(false, false)` |
| `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java` | `ensureCanFlush` / `rollTranslogGeneration` | 提交前置校验与日志代轮转 |
| `server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java` | `FlushFailedEngineException` | flush 失败的统一包装与引擎判失败入口 |
| `server/src/main/java/org/opensearch/index/translog/Translog.java` | `rollGeneration` / `syncBeforeRollGeneration` | generation 轮转前的同步 |

## 参考

- [OpenSearch 官方仓库：InternalEngine](https://github.com/opensearch-project/OpenSearch)：`flush`、`flushLock` 与 translog 批次 drain 的原始实现。
- [OpenSearch 文档：Flush API](https://opensearch.org/docs/latest/indices/apis/flush/)：flush 的用户语义、强制 flush 与等待行为。
- [Apache Lucene：IndexWriter commit](https://lucene.apache.org/core/current/core/org/apache/lucene/index/IndexWriter.html#commit--)：提交点如何固化段集合与 userData。
- [OpenSearch 博客：近实时搜索与 translog](https://opensearch.org/blog/)：refresh、flush 与 translog 三者关系的背景说明。

## 与主核 / AI 的关系

主核的提交路径同样要处理「写入与落盘交叉」的一致性，但常用的是单一排他锁或写前日志的顺序保证。这一页给 agent 的启示是：并发正确性不总靠「加大锁的粒度」，把生命周期保护（读写锁）与操作互斥（独立锁）拆开、再配一个显式的在途操作追踪器，往往能在不牺牲吞吐的前提下关闭一致性窗口——代价是这套协作必须靠代码顺序维系，读代码时要逐段确认，无法从单一把锁推断全貌。
