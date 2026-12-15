---
project: elasticsearch
feature: refresh-listeners
title: RefreshListeners：等待 refresh 的请求挂起、唤醒与退出
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify, beforeRefresh, afterRefresh, fireListeners, fireCheckpointListeners, failCheckpointListeners, roomForListener, refreshNeeded, pendingCount, forceRefreshes]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, addRefreshListener, refreshListeners, ensureShardSearchActive]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, MAX_REFRESH_LISTENERS_PER_SHARD, getMaxRefreshListeners]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java
    symbols: [PostWriteRefresh, waitUntil, refreshShard]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java
    symbols: [TransportWriteAction, AsyncAfterWriteAction, RespondingWriteResult, runPostReplicationActions]
  - path: server/src/main/java/org/elasticsearch/action/support/WriteResponse.java
    symbols: [WriteResponse, setForcedRefresh]
---

# RefreshListeners：等待 refresh 的请求挂起、唤醒与退出

## 先讲个场景

用户发一条带 `refresh=wait_for` 的写请求，希望返回后立刻能搜到刚写的文档。写入本身很快完成，但搜索可见要等下一次 refresh。ES 没有让这个请求"睡一秒再轮询"，也没有让它占用刷新线程——而是把它作为一个监听器挂到分片上，记下"我要等到哪个 translog 位置可见"，然后释放线程。下一次 refresh 完成时，所有等待位置已被覆盖的请求一起被唤醒，写请求这才返回。如果等待的请求太多（默认超过 1000 个），队列就不可能无限涨——location 等待者会被强制刷新后立刻返回并在响应里带上 `forcedRefresh=true`，checkpoint 等待者则当场收到拒绝异常。这一页讲的就是这套"挂起—唤醒—退出"的状态机：它如何保证请求既不永久挂起、又不把 JVM 的线程池拖垮，以及为什么两类等待的失败策略截然不同。还要注意一个容易被忽略的细节：回调发生在刷新线程上，如果不在挂起时保存调用方的线程上下文，请求恢复时会丢失认证与追踪信息——这也是 `StoredContext` 与 `ContextPreservingActionListener` 在这段代码里出现的原因。

<figure class="wiki-viz" data-viz="es-reflisten-queue-state" data-kind="collection-state" data-title="等待队列里挂起的请求状态"></figure>

## 一句话职责

RefreshListeners 的职责是：登记"等某个 translog 位置或 checkpoint 变可见"的监听器，在 refresh 完成后按水位统一唤醒，在槽位耗尽或分片关闭时按策略强制刷新或失败，保证没有请求被永久挂起。

## 机制是什么

### 两类等待：按位置与按 checkpoint

`RefreshListeners` 维护两个互不干扰的等待列表。`locationRefreshListeners` 是 `List<Tuple<Translog.Location, Consumer<Boolean>>>`，写入路径用它——写请求记下自己操作的 translog 位置，等该位置可见。`checkpointRefreshListeners` 是 `List<Tuple<Long, ActionListener<Void>>>`，一致性路径用它——调用方记下一个 seqno checkpoint，等全组处理进度追上。前者回调带一个 `forced` 布尔表示"是否因槽位耗尽被强制唤醒"，后者只回 `Void`。两条列表共用一个容量上限，但语义与失败策略不同。

### 快路径：已经可见就同步回调

`addOrNotify(Translog.Location location, ...)` 一进来先比较 `lastRefreshedLocation != null && lastRefreshedLocation.compareTo(location) >= 0`：已经刷过就直接 `listener.accept(false)` 并返回 true，不进 synchronized、不挂列表。checkpoint 版本同理：`checkpoint <= lastRefreshedCheckpoint` 就 `onResponse(null)` 返回 true。这个快路径让高频的"写完立刻查"在绝大多数情况下零等待——因为上一次定时 refresh 可能已经覆盖了要等的位置。

### 挂起：保存调用上下文再入列

没过水位才进入 synchronized：先检查 `closed`，再调 `roomForListener` 看两类列表合计是否小于 `maxRefreshes`。有空位就用 `threadContext.newStoredContextPreservingResponseHeaders()` 存下调用方上下文，包一层 `contextPreservingListener`，把 `(location, listener)` 装进 `Tuple` 追加到列表。保存上下文是关键——refresh 完成回调发生在刷新线程上，不恢复上下文会让请求丢失 header、认证信息与追踪上下文。checkpoint 版本用 `ContextPreservingActionListener.wrapPreservingContext` 做同样的事。

### 唤醒：refresh 事件驱动的分段处理

类实现 `ReferenceManager.RefreshListener`，`beforeRefresh` 采样当前写位置与已处理 checkpoint 并记开始时间；`afterRefresh` 先更新两个水位，再在 synchronized 里把两个列表取走置 null，然后按位置/checkpoint 分成"该唤醒"与"还要保留"两组。没到水位的请求不能丢——在 synchronized 块里把它们放回列表（若此时已关闭则改为失败）。最后才在锁外 `fireListeners` / `fireCheckpointListeners` 逐个回调。分段与回调分离，避免用户回调在持锁期间执行造成死锁或长时间阻塞。

### 退出：三种不等同的失败语义

等待请求有三条退出路径。其一，**location 槽位耗尽**：`addOrNotify` 在 synchronized 外调 `forceRefresh.run()` 并 `listener.accept(true)`——请求在当前线程被强制刷新后同步返回，forced=true 会被 `TransportWriteAction` 写进响应。其二，**checkpoint 槽位耗尽**：直接 `listener.onFailure(new IllegalStateException("Too many listeners waiting on refresh, wait listener rejected."))`——因为这个版本明确"不强制刷新"。其三，**分片关闭**：`close()` 把 location 列表全部 fire（按已满足处理），把 checkpoint 列表以 `AlreadyClosedException("shard is closed")` 失败。

### 未签发 checkpoint 要拒绝

checkpoint 版 `addOrNotify` 有个额外校验：当 `allowUnIssuedSequenceNumber == false` 且要等的 checkpoint 大于 `maxIssuedSeqNoSupplier.getAsLong()` 时，直接 `onFailure(new IllegalArgumentException("Cannot wait for unissued seqNo checkpoint ..."))`。等待一个从未签发过的序号没有意义——它永远不会追上。这个前置校验把"等不存在的东西"变成显式错误，而不是挂到队列里等超时。

### forceRefreshes 让搬迁不被卡住

`forceRefreshes()` 用 `refreshForcers` 计数：进入时加一，返回 `Releasable` 减一；若 `refreshNeeded()` 为真就立刻 `forceRefresh.run()`。注释说明用途——分片搬迁期间，新加入的等待请求会被强制刷新而不是挂起，防止请求阻塞在等待上。计数而非布尔，是因为多个搬迁操作可能并发。

<figure class="wiki-viz" data-viz="es-reflisten-wake-sequence" data-kind="sequence-diagram" data-title="refresh 完成唤醒监听器的时序"></figure>

## 数据结构长什么样

### 两个 Tuple 列表与懒创建

两个列表都是 `volatile` 且默认 null——注释说"大多数 refresh 周期根本不需要它"，所以用懒创建：第一次挂监听器才 `new ArrayList<>()`。列表元素从不逐个删除：每次 refresh 整体取走并置 null，未到水位的元素整体放回新列表。"引用与内容都在 synchronized(this) 下修改"这一条注释把并发约束写死，volatile 只服务于快路径的无锁读。

### 两个水位：lastRefreshedLocation 与 lastRefreshedCheckpoint

`lastRefreshedLocation` 是 `Translog.Location`，用 `compareTo` 判断覆盖；`lastRefreshedCheckpoint` 是 `long`，用 `<=` 判断。两者都在 `afterRefresh` 里被更新为本次 refresh 开始前采样的值（`currentRefreshLocation` / `currentRefreshCheckpoint`）——注意是"刷新前"的快照，而非刷新后新写入的位置。这样 refresh 期间新到的写入不会被误判为已可见。

### currentRefreshLocation / currentRefreshCheckpoint 快照

`beforeRefresh` 里 `currentRefreshLocation = currentRefreshLocationSupplier.get()`、`currentRefreshCheckpoint = processedCheckpointSupplier.getAsLong()`。这两个字段非 volatile，注释说"只由刷新线程使用"。它们把"这次 refresh 覆盖到哪"钉在刷新开始的瞬间，后续分段与唤醒都基于这个快照，不受写入线程继续推进的影响。

### refreshForcers 与 Releasable

`refreshForcers` 是 int，受 synchronized 保护，进入 `forceRefreshes()` 加一、关闭 Releasable 时减一，断言始终非负。`Releasables.releaseOnce` 包装保证只减一次。这个计数器让"搬迁期间强制刷新"有明确的生命周期，而不是靠一个布尔标志被提前清掉。

### pendingCount 与 RefreshStats

`pendingCount()` 是 synchronized 方法，把两类列表的 size 相加返回。`IndexShard.refreshStats()` 把它与两个 `MeanMetric`（refreshMetric、externalRefreshMetric）一起组装成 `org.elasticsearch.index.refresh.RefreshStats`，对外暴露五个字段：`total`、`totalTime`、`externalTotal`、`externalTotalTime` 与 `listeners`。运维从 `_stats/refresh` 就能看到分片当前挂了多少等待者——这是判断"WAIT_UNTIL 是否造成堆积"的直接指标。

### forceRefreshes 与 Releasable

`refreshForcers` 是 int，受 synchronized 保护，进入 `forceRefreshes()` 加一、关闭 Releasable 时减一，断言始终非负。`Releasables.releaseOnce` 包装保证只减一次。这个计数器让"搬迁期间强制刷新"有明确的生命周期——多个搬迁操作可以并发嵌套，布尔标志做不到这一点。注释说明用途：分片搬迁期间，新加入的等待请求会被强制刷新而不是挂起，防止请求阻塞在正在移动的分片上。

### 上下文保存器

location 路径用 `ThreadContext.StoredContext`（`newStoredContextPreservingResponseHeaders`），回调时 `try (var ignore = threadContext.restoreExistingContext(storedContext)) { listener.accept(forced); }`；checkpoint 路径用 `ContextPreservingActionListener.wrapPreservingContext`。两者都把"请求发起时的上下文"带到"refresh 线程上的回调"——这是异步监听器最容易漏掉的一环。不恢复上下文，WAIT_UNTIL 请求恢复执行时可能丢失认证 header 与 trace id。

### 未签发 checkpoint 的判定输入

checkpoint 版还依赖 `maxIssuedSeqNoSupplier`（`LongSupplier`，由 engine 注入）与 `processedCheckpointSupplier`。前者判断要等的 checkpoint 是否从未签发（`checkpoint > maxIssuedSeqNo` 就拒），后者供 `beforeRefresh` 采样当前处理进度。两个 supplier 把 RefreshListeners 与 engine 的序号状态解耦——它自己不持有 sequence number 表，只问 engine 要当前值。

### 上限与计数

`getMaxRefreshListeners` 是 `IntSupplier`，构造时由 `IndexShard` 传入 `indexSettings::getMaxRefreshListeners`（对应 `MAX_REFRESH_LISTENERS_PER_SHARD`，默认 1000）。`roomForListener` 把两类列表 size 相加后与上限比较。两类等待共用一个上限，让分片侧待处理监听器总量有硬上界——代价是 checkpoint 等待可能挤掉 location 等待（反之亦然），换来的是 `pendingCount()` 一个数字就能反映整体压力。

<figure class="wiki-viz" data-viz="es-reflisten-exit-branches" data-kind="flow-chart" data-title="等待请求无法挂起时的退出分支"></figure>

## 怎么实现的

### 第一步：写后动作决定要不要等待

`TransportWriteAction.AsyncAfterWriteAction` 构造时 `needsRefreshAction = request.getRefreshPolicy() != NONE`，为真就把 `pendingOps` 加一。`run()` 里 `PostWriteRefresh.refreshShard(policy, shard, location, listener, timeout)`：NONE 直接回调 false；IMMEDIATE 强制外部刷新；WAIT_UNTIL 走 `waitUntil`。这条分流把"是否使用 RefreshListeners"交给刷新策略决定。

### 第二步：waitUntil 注册监听器

`PostWriteRefresh.waitUntil` 检查 location 非空，`indexShard.addRefreshListener(location, listener::onResponse)`；location 为空就回调 false。`IndexShard.addRefreshListener` 先挂到 `postRecoveryComplete` 上，等恢复完成后若 `isReadAllowed()` 才调 `refreshListeners.addOrNotify(location, listener)`；读不允许就回调 false。这两层守卫保证不会对未恢复或未就绪的分片挂监听器。

### 第三步：addOrNotify 做快路径判定

进入 `RefreshListeners.addOrNotify`，先用 `lastRefreshedLocation.compareTo(location) >= 0` 判断可见性。已可见就同步 `listener.accept(false)` 返回 true——`AsyncAfterWriteAction` 的 refreshListener 收到 false（`forceRefresh=false`），`refreshed.set(false)`，`maybeFinish()` 递减 pending，写完立刻响应。这是 WAIT_UNTIL 最常见路径，用户几乎感觉不到等待。

### 第四步：有空位就保存上下文并挂入

未可见时进入 synchronized：检查 closed，算 `maxRefreshes`，`roomForListener` 通过就保存 `StoredContext`、包装 listener、追加 `Tuple` 到 `locationRefreshListeners`、返回 false 表示"已挂起"。此处返回 false 语义是"没有当场调用监听器"，调用方据此知道请求会异步完成。

### 第五步：槽位耗尽走强制刷新

若 `refreshForcers != 0` 或 `roomForListener` 不通过，退出 synchronized 后 `forceRefresh.run()`；`IndexShard` 构造 RefreshListeners 时传入的 forceRefresh 是 `() -> refresh("too_many_listeners")`，即一次显式外部刷新。完成后 `listener.accept(true)`——forced=true 一路传到 `RespondingWriteResult.onSuccess(boolean forcedRefresh)`，最终 `replicationResponse.setForcedRefresh(forcedRefresh)`。用户从响应里能读到"这次写触发了强制刷新"，而不是无感知地被阻塞。

### 第六步：refresh 事件到来，beforeRefresh 采样

Lucene 的 `ReferenceManager` 在刷新前后调用监听器。`beforeRefresh` 取 `currentRefreshLocationSupplier` 与 `processedCheckpointSupplier` 的当前值，记 `currentRefreshStartTime`。这两个 supplier 由 engine 注入，拿到的正是"本次刷新开始时写到了哪"。

### 第七步：afterRefresh 分段并唤醒

`afterRefresh` 先 `refreshMetric.inc(now - start)`，更新 `lastRefreshedLocation` / `lastRefreshedCheckpoint`，再在 synchronized 里把两个列表取走置 null。对 location 候选：`location.compareTo(currentRefreshLocation) <= 0` 进 `locationListenersToFire`，否则进 `preservedLocationListeners`；checkpoint 候选同理用 `<= currentRefreshCheckpoint` 分。未到水位的在 synchronized 里放回列表（关闭状态则 location 也 fire、checkpoint 进 fail 列表），最后在锁外逐个 fire。

### 第八步：关闭与搬迁的收尾

`close()` 把两个列表取走置 null、设 `closed = true`，然后 fire 所有 location 监听器（视为已满足）、用 `AlreadyClosedException` fail 所有 checkpoint 监听器。`forceRefreshes()` 在搬迁期间让新监听器不挂起：计数加一、必要时 `forceRefresh.run()`、返回 Releasable 供调用方释放。两条收尾路径合起来保证"没有请求会永远等下去"。

## 一次操作里数据怎么变

跟踪一条 `WAIT_UNTIL` 写请求从到达 to 响应，以及队列本身的状态变化。

| 步 | 请求状态 | 队列状态 | 关键不变量 |
|---|---|---|---|
| 0 | 写完成，位置 loc=42 | 列表为 null | needsRefreshAction=true |
| 1 | 快路径比水位 | lastRefreshed=40 | 42>40 不能同步返回 |
| 2 | 挂入 location 列表 | 列表 [loc42] | 上下文已保存 |
| 3 | refresh 前采样 currentRefreshLocation=43 | 列表仍 [loc42] | 快照钉住水位 |
| 4 | afterRefresh 更新水位=43 | 候选取出置 null | 42<=43 进 fire 组 |
| 5 | fireListeners 回调 forced=false | 列表回到 null | 回调在锁外执行 |
| 6 | 响应返回（forced=false） | pendingCount=0 | 搜索已可见 |

### 为什么回调必须带 forced 标志

`forced=true` 意味着监听器不是等定时 refresh 而是因为槽位耗尽被强制唤醒。用户能从 `WriteResponse.setForcedRefresh` 读到这个事实——对运维而言，"为什么这次写触发了 refresh"有了可观测答案。这是把内部限流决策暴露给调用方的刻意设计。

### 为什么 location 与 checkpoint 的失败策略不同

location 监听器对应写请求，强制刷一次就能让它满足，所以槽位耗尽时 `forceRefresh` + `accept(true)`。checkpoint 监听器多来自一致性等待，强刷未必让 checkpoint 追上（可能其他分片没确认），所以直接 `onFailure`。两类等待的"可满足性"不同，决定了不同的退出策略。

### 为什么分段要在 synchronized 内、回调在锁外

取列表、分组、放回未到水位的元素必须在锁内，否则会漏掉并发挂入的监听器或误判 closed 状态；但用户回调可能很慢甚至重入 engine，持锁执行会阻塞其他挂起者。代码把"状态变更"与"通知"严格分离——这是并发监听器的通用骨架。

### 关闭时为什么 location 直接 fire 而非 fail

分片关闭意味着索引不再服务，等待位置可见的请求即使没真刷到也被放行——它们本来只是要"写后可见"的确认，放行不会造成数据误判；而 checkpoint 等待者要的是"全组处理进度"的证明，关闭后这个证明再也拿不到，只能失败。

### 未到水位的请求为什么不会丢

`afterRefresh` 把它们放回列表：`locationRefreshListeners == null` 就赋值为 preserved 列表，否则 `addAll`。放回操作在 synchronized 内，与并发的 `addOrNotify`、`close` 互斥。下一次 refresh 再检查——请求可能跨多个 refresh 周期才被满足。

### 上下文保存为什么必要

refresh 回调发生在刷新线程，线程上下文（header、认证、trace）不会自动带过去。不保存的话，`WAIT_UNTIL` 请求恢复执行时可能丢失身份或追踪信息。`StoredContext` 与 `ContextPreservingActionListener` 是 ES 异步回调的标准防线。

## 关键取舍

本章把等待队列设计中的三组权衡放在一起：快路径与一致性、容量与重试、统一与分流。它们解释为什么一个看似简单的"等 refresh"要走这么复杂的状态机。

### 快路径 vs 统一加锁

`lastRefreshedLocation` 用 volatile 读，让已满足的等待零同步开销；代价是注释承认的竞态——位置检查与挂监听器之间不是原子的。代码选择不做提前中止优化，把竞态交给 `afterRefresh` 的统一分段处理：宁可多挂一次、下次 refresh 再唤醒，也不在快路径上加琐。

### 槽位耗尽：强制刷新 vs 直接拒绝

location 路径选择强制刷新，保证写请求最终成功（只是触发了一次额外 refresh）；checkpoint 路径选择拒绝，因为强刷未必能满足 checkpoint 语义。这是按"等待是否可满足"分流，而非一刀切。

### 两类等待共容量 vs 各自容量

共用一个 `maxRefreshes`（默认 1000）让分片侧待处理监听器总量有硬上界；代价是 checkpoint 等待可能挤掉 location 等待（反之亦然）。换来的是 `pendingCount()` 一个数字就能反映整体压力，便于 `refreshStats()` 对外暴露。

### 搬迁期强刷 vs 挂起

`forceRefreshes()` 让搬迁期间的新请求立刻被强制刷新唤醒，避免它们挂在正在搬迁的分片上。代价是搬迁期可能产生额外 refresh；收益是请求不会被搬家的分片拖住——可用性与 IO 成本之间选择了可用性。

## 边界与常见误解

**误解一：以为 WAIT_UNTIL 会让请求睡满一个刷新周期。** 不是。若 `lastRefreshedLocation` 已覆盖要等的位置，`addOrNotify` 同步返回，请求当场完成。

**误解二：以为槽位耗尽只会返回错误。** location 路径会 `forceRefresh.run()` 并 `accept(true)`，请求成功且响应里的 `forcedRefresh` 为 true；只有 checkpoint 路径才是拒绝。

**误解三：以为 checkpoint 等待可以等任意序号。** `allowUnIssuedSequenceNumber=false` 时，大于 `maxIssuedSeqNo` 的 checkpoint 会被 `IllegalArgumentException` 当场拒绝。

**误解四：以为 refresh 后所有等待者都被唤醒。** 只有 `location.compareTo(currentRefreshLocation) <= 0`（或 checkpoint 小于等于采样值）的才进 fire 组；没到水位的被保留到下一次。

**误解五：以为回调在 synchronized 里执行。** 取列表与分组在锁内，`fireListeners` / `fireCheckpointListeners` 在锁外——用户回调不会阻塞其他挂起者。

**误解六：以为列表元素会被逐个删除。** 从不逐个删：refresh 时整个列表取走置 null，未到水位的整体放回新列表，平时列表为 null 以省内存。

**误解七：以为分片关闭会失败所有等待者。** location 监听器被 fire（视为满足），只有 checkpoint 监听器以 `AlreadyClosedException` 失败。

**误解八：以为两类等待的上下文恢复方式相同。** location 用 `StoredContext` + `restoreExistingContext`，checkpoint 用 `ContextPreservingActionListener.wrapPreservingContext`——目标一致但实现不同。

**误解九：以为 forceRefreshes 是个布尔开关。** 它是带 Releasable 的计数器 `refreshForcers`，支持并发搬迁作用域嵌套。

**误解十：以为 refresh 线程会等待监听器回调完成。** 不会。`afterRefresh` 逐个 fire 并捕获异常记 warn，一个监听器抛异常不影响其他监听器。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java` | `addOrNotify` / `beforeRefresh` / `afterRefresh` / `fireListeners` | 挂起、水位采样、分段唤醒的核心状态机 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `addRefreshListener` / `ensureShardSearchActive` / `refreshListeners` | 恢复守卫与搬迁期补刷入口 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `MAX_REFRESH_LISTENERS_PER_SHARD` / `getMaxRefreshListeners` | 槽位上限与动态设置 |
| `server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java` | `waitUntil` / `refreshShard` | WAIT_UNTIL 策略到监听器的桥接 |
| `server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java` | `AsyncAfterWriteAction` / `RespondingWriteResult` | 写后待办计数与 forcedRefresh 回传 |
| `server/src/main/java/org/elasticsearch/action/support/WriteResponse.java` | `setForcedRefresh` | 强制刷新标志的对外出口 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`RefreshListeners`、`IndexShard.addRefreshListener`、`PostWriteRefresh.waitUntil` 的源码出处。
- [Elasticsearch refresh 参数文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-refresh.html)：`wait_for` 与 `true` 两种策略的官方说明。
- [Elasticsearch 线程上下文文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/modules-threadpool.html)：异步回调中恢复上下文的背景说明。

## 与主核 / AI 的关系

主核的事务提交是同步可见的，不需要"等待某个后台事件再回调"这类状态机。RefreshListeners 给出一个高并发等待队列的完整样本，五条可迁移经验：

1. **等待要记水位而不是记时间。** 用 translog location / checkpoint 判定满足，避免时钟与轮询。
2. **快路径与慢路径显式分流。** 已满足就同步回调，未满足才加锁挂起，并用统一分段处理消除竞态。
3. **状态变更与通知分离。** 在锁内改列表、在锁外执行用户回调，避免重入与长时间阻塞。
4. **退出分支要按可满足性设计。** 能靠强刷满足的就强刷并标记 forced，不能满足的当场失败，不留悬挂请求。
5. **异步回调必须恢复上下文。** 上下文保存器让身份、header 与追踪信息跨越线程边界。
