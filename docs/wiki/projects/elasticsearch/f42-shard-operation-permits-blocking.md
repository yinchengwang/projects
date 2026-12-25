---
project: elasticsearch
feature: shard-operation-permits-blocking
title: "分片操作许可：先排队再收满全部许可，阻塞期间请求不拒绝而是延迟"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java
    symbols: [IndexShardOperationPermits, TOTAL_PERMITS, semaphore, delayedOperations, queuedBlockOperations, blockOperations, waitUntilBlocked, delayOperations, acquireAll, releaseDelayedOperations, acquire, innerAcquire, wrapContextPreservingActionListener, getActiveOperationsCount, isBlocked]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [OPERATIONS_BLOCKED, getActiveOperationsCount]
---

# 分片操作许可：先排队再收满全部许可，阻塞期间请求不拒绝而是延迟

## 先讲个场景

某个分片需要从主分片切到副本、或需要重建引擎时，必须保证「此刻没有任何写操作正在跑」，否则新旧状态会打架。直觉做法是加一把读写锁：阻塞方拿写锁，普通操作拿读锁。可是分片操作的持有时长跨越了异步回调——一次索引请求拿到许可后要去写 translog、调 Lucene、再回包，持锁时间远超一次方法调用。如果用读写锁，阻塞方可能要等一个网络级的回调周期，而且读锁不区分「正在执行」与「排队等待」。

Elasticsearch 的做法是把「许可」做成一个有 `Integer.MAX_VALUE` 张票的公平信号量，正常操作拿一张就走；需要阻塞时先**立即**把新来的操作塞进延迟队列，再尝试一次性收满全部票。收满意味着所有在途操作都已归还，阻塞方才被通知；阻塞结束后把延迟队列里的请求放出来重新拿票。排队期间请求既不失败也不被丢弃，只是被推迟。

## 一句话职责

`IndexShardOperationPermits` 持有公平信号量、延迟操作列表与阻塞计数。`blockOperations` 先 `delayOperations` 再把新操作挂起，然后在给定执行器上调 `waitUntilBlocked`，由 `acquireAll` 一次性拿光全部许可；拿到后通过 `onAcquired` 交给调用方，其释放动作会连带释放延迟队列。普通写路径走 `acquire`，若当时有阻塞在排队就只入队，否则立刻取票并在调用线程上回调。

## 机制是什么

### 阻塞由「延迟开关」与「收满票」两段组成

只收票是不够的：在收票的瞬间到收满之间，新来的操作若还能拿票，收满就永远等不到。所以 `blockOperations` 第一步是 `delayOperations`，它把 `queuedBlockOperations` 加一——之后 `innerAcquire` 看到这个计数大于零，就把请求塞进 `delayedOperations` 而不去碰信号量。只有在这个开关打开之后，`acquireAll` 的 `tryAcquire(TOTAL_PERMITS, timeout, unit)` 才有意义：它等的是已经在途的那批操作归还，而不是与新操作赛跑。

`queuedBlockOperations` 允许大于一：两个并发的阻塞请求会各自打开开关；`releaseDelayedOperations` 只有在计数减到零时才真正放行延迟队列，因此嵌套或并发的阻塞不会提前把请求放出来。

计数与队列之间还有一条同步约束：入队与清空都必须发生在 `synchronized (this)` 内，因为 `delayedOperations` 不是并发容器，而 `queuedBlockOperations` 也不是 `volatile`。读取方（`innerAcquire`、`releaseDelayedOperations`、`isBlocked`）一律在同一把锁内取值，可见性靠锁的释放-获取语义而不是字段标记。这解释了为什么类里同时存在「加锁读计数」与「无锁读信号量」两种读法：前者管开关，后者管票。

<figure class="wiki-viz" data-viz="elasticsearch-f42-permit-block" data-kind="flow-chart" data-title="延迟开关先打开，再收满全部许可；收满后才交付给阻塞方"></figure>

### 放行顺序与通知线程都是设计的一部分

`releaseDelayedOperations` 在同步块里取出整批延迟操作并清空列表，然后在 `ThreadPool.Names.GENERIC` 上逐个 `acquire(queuedAction, null, false)` 重新取票。源码注释给了两条理由：阻塞可能发生在恢复线程上，而恢复被取消时该线程会被中断，`acquire` 抛出中断异常后可能被线程池拒绝策略吞掉；另外，若线程池队列已满，`onFailure` 会在调用线程上执行，而那个线程不该是恢复线程，否则会拖慢恢复。

延迟请求的上下文被 `wrapContextPreservingActionListener` 保存并恢复，可选地在指定执行器上回调；若回调被拒绝，监听器会先关闭刚拿到的 `Releasable` 再报错。也就是说「延迟」只延后执行，不改变请求的线程上下文与资源归属。

## 数据结构长什么样

### 三类状态分别负责票数、队列与开关

| 状态 | 形态 | 读法 |
|---|---|---|
| `semaphore` | `Semaphore(TOTAL_PERMITS, true)`，公平模式 | 空闲时可用票数等于 `TOTAL_PERMITS`；每张票由 `acquire()` 的 `releaseOnce` 归还一次。 |
| `delayedOperations` | `List<ActionListener<Releasable>>` | 只在 `queuedBlockOperations > 0` 时增长；取值与清空都在同步块内完成。 |
| `queuedBlockOperations` | 非 volatile 的 `int` | 注释写明「所有访问都在锁内」，因此断言与读取都在 `synchronized` 中，靠锁提供可见性。 |
| `closed` | `volatile boolean` | `close()` 只置位；之后 `delayOperations` 抛 `IndexShardClosedException`，`innerAcquire` 直接失败。 |

| `TOTAL_PERMITS = Integer.MAX_VALUE` 不是容量上限，而是「足够大以至于正常并发永远取不尽」；真正占满票的只有 `acquireAll`。因此 `getActiveOperationsCount()` 用 `TOTAL_PERMITS - availablePermits` 反推活跃操作数，并在 `availablePermits == 0` 时返回 `IndexShard.OPERATIONS_BLOCKED`（常量值为 `-1`）——这个数字不是活跃数，而是「已被阻塞方收光」的标记。

### 释放器把「还票」与「放行队列」绑成一次动作

`acquireAll` 成功后返回的 `Releasable` 与延迟队列的释放器被 `Releasables.wrap` 合并，因此阻塞方只需要持有**一个**可关闭对象：关闭它，既 `semaphore.release(TOTAL_PERMITS)` 让票回到满额，也让 `releaseDelayedOperations` 把计数递减并可能清空队列。这两件事在同一次 `close()` 里完成，职责划分用「一次释放覆盖两项资源」的形式写死，而不是让调用方记得先后自调用。若只还票不放行，延迟请求会一直停在列表上；若只放行不还票，后续取票会失败——两种偏差都由合并对象消除。

`Releasables.releaseOnce` 又保证这次释放只生效一次：即便调用方在普通路径和异常路径上都调用 `close()`，票不会被归还两次，队列也不会被清空两次。这个「一次性」对 `combined` 同样成立，所以阻塞成功后被外部异常提前触发的释放不会打乱计数。

`IndexShard` 的同名方法只是转调：它把 `-1` 的约定写到公开常量的注释里，并注明「即使确有在途操作也会返回该值」。因此从上层读到的 `-1` 有两种成因：一是阻塞方已收满，二是收满之前的短暂窗口里恰好没有可用票。代码依靠阻塞计数而非票数来判断「是否正处于阻塞」，二者不能互相代替。

### 关闭位与断言在异常路径上补足语义

`closed` 是 `volatile`，`close()` 只做置位，不排空延迟队列、不归还票。此后 `delayOperations` 抛 `IndexShardClosedException`，`innerAcquire` 在入口就以关闭异常失败；已入队的监听器留在列表中，只有阻塞方的 `released.close()` 或 `onFailure` 才会把它们投回执行器，届时重新走 `acquire` 也会看到关闭位而失败。

若干 `assert` 刻画了不变量：`delayOperations` 断言「计数大于零或队列为空」，`acquireAll` 断言「计数大于零」，`releaseDelayedOperations` 断言「计数大于零」，`acquire` 断言「当前线程持锁」。这些只在开启断言时检查，但它们的写法说明「延迟队列非空」必须由计数为正来承载——清空队列与减计数因此被放在同一个同步块里完成。

## 怎么实现的

### 拿票失败不是错误，而是不该发生

单张票的 `acquire()` 用 `semaphore.tryAcquire(1, 0, TimeUnit.SECONDS)`，源码注释特意点出「非计时的 tryAcquire 不遵守公平设置」，所以这里用带超时参数的重载来保留公平性。它在 `queuedBlockOperations == 0` 的前提下被调用，只要票没被收满就必然成功；取不到说明状态已矛盾，直接抛 `IllegalStateException("failed to obtain permit but operations are not delayed")`。这不是可重试的失败分支，而是「不该走到这里」的断言式处理。

`acquireAll` 则相反，它是会等待的：`tryAcquire(TOTAL_PERMITS, timeout, unit)` 超时后抛 `ElasticsearchTimeoutException`。返回的 `Releasable` 用 `releaseOnce` 包住 `semaphore.release(TOTAL_PERMITS)`，断言此刻可用票为零。`waitUntilBlocked` 把它与「延迟队列释放器」用 `Releasables.wrap` 合并成一个 `combined`：阻塞方 `close()` 一次，既归还全部票，又放行延迟操作。

### 同步块边界决定回调在哪运行

`innerAcquire` 的结构很讲究：在 `synchronized` 块内要么入队并 `return`，要么调 `acquire()` 得到 `releasable`；**回调 `onAcquired.onResponse` 被放在同步块之外**，源码注释写着「execute this outside the synchronized block!」。这避免在持有锁时执行用户回调而阻塞其他入队者。相反，`onFailure` 分支可以在锁内直接调用（入队失败、关闭状态、中断），因为那些回调被要求轻量。

`waitUntilBlocked` 里 `onAcquired.onResponse` 若抛出，日志记「should not throw」并断言失败，随后 `combined.close()` 释放资源——注释说明这正是 `@param onAcquired` 上「This listener should not throw」的由来：它抛了没有纠正手段，只能释放并把异常留成断言失败。

<figure class="wiki-viz" data-viz="elasticsearch-f42-permit-states" data-kind="state-diff" data-title="空闲、延迟中与阻塞生效三个阶段：谁在等、谁持有全部票"></figure>

## 一次操作里数据怎么变

设分片上有两个写操作正在执行，各自持一张票。此时恢复线程发起阻塞。第一步 `delayOperations` 让 `queuedBlockOperations` 从 0 变 1；第三步新来的写操作调 `innerAcquire`，看到计数为 1，就把自己的监听器放进 `delayedOperations` 并返回，不再尝试取票。随后 `acquireAll` 尝试收满全部票：此刻可用票是 `MAX - 2`，于是它在超时范围内等待；两个在途操作完成后各归还一张，可用票涨到 `MAX`，收满成功。

阻塞方拿到 `combined`，在其监视下做引擎重建或主副切换，期间新来的写操作继续入队。结束时调用 `combined.close()`：先归还全部票（可用票回到 `MAX`），再走 `releaseDelayedOperations`——计数减到 0，取出整批延迟监听器，投到 `GENERIC` 线程池上逐个重新取票并回调。每个延迟请求在恢复线程上完成 `onResponse` 时拿到的 `Releasable` 仍然是「一张票」的归还器，与常规请求一致。

如果阻塞在超时内没等到在途操作归还，`acquireAll` 抛超时，`waitUntilBlocked` 的 `onFailure` 先调 `released.close()`（放行延迟队列，避免请求无限卡住），再把失败交给调用方。这里顺序同样重要：先让延迟请求重新流动，再报「这次阻塞失败」；否则调用方若在失败回调里重试，新请求会继续堆在无人放行的队列上。

再设两个阻塞请求并发到达：第一个开闸并收票，第二个也开闸，计数为 2。第一个结束释放时计数减到 1，延迟队列**不**放行；直到第二个也结束、计数归零，队列才整批投出。这解释了为什么用计数而不是布尔——并发的阻塞不能互相提前放行。

若分片在此刻被 `close()`，正在阻塞的调用方会在下一次 `delayOperations` 或 `innerAcquire` 入口失败；已经挂起的请求本身不会立即收到异常，它们要等到阻塞方释放时才重新取票，届时因关闭位而失败。因此「关闭」既不是一次广播取消，也不是等待队列排空的同步点。

## 关键取舍

- **用延迟而不是拒绝。** 阻塞期间新请求不返回「此刻不可写」，而是排队等待，恢复结束后自动继续。这让主副切换与引擎重建对客户端几乎透明，代价是队列可能在阻塞期间积累；代码没有给队列长度上限，压力由阻塞时长决定。
- **把阻塞实现成「收满票」而不是加锁。** 票的粒度天然对应「一个在途操作」，收满即无人执行，语义比读写锁清晰；代价是收满的操作必须在 `acquireAll` 的超时窗口内完成，长尾操作会直接导致超时。
- **延迟放行另起线程。** 由 `GENERIC` 池负责重新取票与回调，避开恢复线程被中断或线程池拒绝时在恢复线程上跑失败回调；代价是多一次线程切换，且回调执行器与请求原始执行器可能不同。

## 边界与常见误解

- **`availablePermits == 0` 不代表「没有操作在跑」。** 它被 `blockOperations` 收满后同样为零，`getActiveOperationsCount` 因此在那种情况下返回 `OPERATIONS_BLOCKED` 而不是零。把哨兵值当成计数会得出「无操作」的错误结论。
- **延迟队列没有长度上限，也没有过期。** 阻塞期间涌入的请求全部留在 `delayedOperations` 里，只在计数归零时才被取出；期间若阻塞方一直不释放，队列只增不减。把「排队」当成「背压」会误以为系统会在某处拒收，实际上拒绝发生在别处（例如线程池队列或上层超时）。
- **超时失败仍会放行延迟队列。** `waitUntilBlocked` 的 `onFailure` 先 `released.close()` 再回调失败，所以阻塞超时并不意味着排队请求被丢弃；它们会重新取票继续执行，可能与「切换未完成」的旧状态交互。调用方必须在失败后自行判断分片是否已进入目标状态。
- **延迟的请求不是被取消，也不是立即重试。** 它们保存在 `delayedOperations` 里并在阻塞结束后一次性放出；期间若分片被 `close()`，`innerAcquire` 与 `delayOperations` 都会以 `IndexShardClosedException` 失败，但已经入队的监听器不会自动收到该异常，需靠阻塞方的释放路径带回。
- **`queuedBlockOperations` 大于一意味着「多层阻塞」。** 只有最后一层释放时才会真正放行延迟队列，因此并发阻塞之间不是各自放行各自的请求；把它当成布尔开关会误判放行时机。

## 源码落点

- [许可类与状态字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java#L43-L70)：公平信号量、延迟列表、阻塞计数与关闭位。
- [阻塞入口与收满票](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java#L83-L154)：`blockOperations`、`waitUntilBlocked`、`delayOperations`、`acquireAll` 与超时。
- [延迟放行](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java#L156-L184)：计数归零、整批取出与 `GENERIC` 线程上的重新取票。
- [单次许可的获取与释放](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java#L198-L274)：入队与取票的同步边界、`tryAcquire` 的公平性说明。

## 参考

- [Elasticsearch 分片许可实现](https://github.com/elastic/elasticsearch/blob/main/server/src/main/java/org/elasticsearch/index/shard/IndexShardOperationPermits.java)：本页依据的源码位置；未在本机构建 Elasticsearch、未运行相关单测。
- [Java Semaphore 的公平性说明](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/Semaphore.html)：解释公平模式与被阻塞线程的排队，用于理解为何使用带超时的 `tryAcquire`；不代替对 ES 代码路径的核对。

## 与主核 / AI 的关系

一次检索或写入在「有人正在切换主副本」时可能被延迟而不是失败，这对上层的超时设置与重试策略都是有效信息：延迟不代表写入丢失，也不代表索引结构已变。把许可计数当作「当前有多少操作」会错判；把延迟队列当作「被拒绝的请求」会误触发补偿。对依赖检索结果的模型流程而言，阻塞窗口内提交的查询可能在其后才执行，时间戳与结果的新旧需要按实际回调时间衡量。
