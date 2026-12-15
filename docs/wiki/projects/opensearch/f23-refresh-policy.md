---
project: opensearch
feature: refresh-policy
title: RefreshPolicy：写入返回前到底要不要等数据可搜索
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/action/support/WriteRequest.java
    symbols: [WriteRequest, RefreshPolicy, setRefreshPolicy, parse, getValue, readFrom, writeTo, NONE, IMMEDIATE, WAIT_UNTIL]
  - path: server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java
    symbols: [AsyncAfterWriteAction, waitUntilRefresh, maybeFinish, run, RespondingWriteResult, WritePrimaryResult, runPostReplicationActions]
  - path: server/src/main/java/org/opensearch/index/shard/RefreshListeners.java
    symbols: [RefreshListeners, addOrNotify, afterRefresh, beforeRefresh, lastRefreshedLocation, refreshNeeded]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [MAX_REFRESH_LISTENERS_PER_SHARD, getMaxRefreshListeners]
  - path: server/src/main/java/org/opensearch/action/support/WriteResponse.java
    symbols: [WriteResponse, setForcedRefresh]
  - path: server/src/main/java/org/opensearch/action/DocWriteResponse.java
    symbols: [DocWriteResponse, forcedRefresh, setForcedRefresh]
  - path: server/src/main/java/org/opensearch/action/bulk/BulkShardRequest.java
    symbols: [BulkShardRequest, getDescription, toString]
---

# RefreshPolicy：写入返回前到底要不要等数据可搜索

## 先讲个场景

一个业务系统把订单写进 OpenSearch，紧接着发起搜索想确认刚写的订单能被查到。它发现有时查得到、有时查不到——因为写入的 `refresh` 参数没设置，默认策略 `NONE` 只把操作放进内存 buffer 与 translog，并不立刻让数据对搜索可见。要等后台的定时 refresh 周期把 buffer 翻成一个新 segment，查询才看得到。于是开发者有三种选择：干脆不管，接受近实时的延迟；写请求里带 `refresh=true`，强制这次写之后立刻 refresh；或者带 `refresh=wait_for`，让这次写挂起，等到有一次 refresh 把这次写覆盖的数据变可见了再返回。这三种选择对应 `RefreshPolicy` 的三个枚举值 `NONE`、`IMMEDIATE`、`WAIT_UNTIL`。表面看只是个 URL 参数，实际它决定了写请求在什么时机、用什么方式、等多久，还牵扯到主副分片的并行等待、translog fsync 的耦合、等待队列满时的兜底强刷。这一页顺着源码把这三种策略的处理分支、可见性结果和等待时序完整走一遍，让读者明白"写完立刻能不能搜到"这件事在代码里到底是怎么保证的。

<figure class="wiki-viz" data-viz="os-refresh-policy-branches" data-kind="flow-chart" data-title="三种 refresh 策略的处理分支"></figure>

## 一句话职责

在写请求返回之前，按 `NONE` / `IMMEDIATE` / `WAIT_UNTIL` 三种策略决定是立即返回、强制 refresh 后返回，还是挂起等待到这次写对搜索可见再返回。

## 机制是什么

`RefreshPolicy` 是定义在 `WriteRequest` 接口里的一个枚举，实现了 `Writeable`，用 `@PublicApi(since = "1.0.0")` 标注，说明它是外部可以依赖的公共契约。三个枚举值各自绑定一个字符串：`NONE("false")` 是默认，写完之后不触发任何 refresh；`IMMEDIATE("true")` 强制在本次写里做一次 refresh；`WAIT_UNTIL("wait_for")` 只是等待，不主动触发，等任意一次 refresh（后台周期的或别的请求强制的）把这次写变可见。字符串绑定很关键——REST 层把 `?refresh=` 参数原样交给 `setRefreshPolicy(String)`，后者调用 `parse`。

`parse` 遍历 `values()` 逐个比对 `getValue()`，命中就返回；特别地，空串被当成 `IMMEDIATE`，注释写明这是为了 `POST /test/test/1?refresh` 这种不带值的写法能符合用户的直觉——"写了 refresh 就是要刷"；其他任何值都抛 `IllegalArgumentException("Unknown value for refresh: [...]")`。网络传输上，`readFrom` 从 `StreamInput` 读一个 byte 当 ordinal，`writeTo` 把 `ordinal()` 写成一个 byte——枚举的持久化只是序号，所以枚举顺序是稳定的 wire 契约，不能随意重排。

真正把策略变成动作的地方在 `TransportWriteAction.AsyncAfterWriteAction`。这是一个封装"写完之后的异步动作"的内部类：要么等 translog fsync，要么等 refresh 让写可见，两者可能同时发生。它在构造时读 `request.getRefreshPolicy()` 做一次 `switch`：`IMMEDIATE` 分支直接调 `indexShard.refresh("refresh_flag_index")` 并把 `refreshed` 原子布尔置 true；`WAIT_UNTIL` 分支在 `location != null` 时把 `waitUntilRefresh` 置 true 并给 `pendingOps` 加一；`NONE` 什么都不做；`default` 抛 `IllegalArgumentException("unknown refresh policy: ...")`。注意 `WAIT_UNTIL` 只在拿到 translog `location` 时才挂等待——没有 location 就无从判断"这次写到哪了"，自然没法精确等待。

三种策略的核心差异是"谁来做 refresh"：`IMMEDIATE` 自己在写线程里同步做一次，`WAIT_UNTIL` 借用任何一次即将发生的 refresh，`NONE` 把可见性完全交给后台周期。这也是文档注释里的取舍——`IMMEDIATE` "does not scale for high indexing or search throughput" 但适合低流量索引和测试，`WAIT_UNTIL` 与高吞吐兼容但请求要等到 refresh 才回。

## 数据结构长什么样

### 枚举的三个值与字符串

`RefreshPolicy` 只有三个实例，值域封闭。`NONE` 的字符串是 `"false"`，`IMMEDIATE` 是 `"true"`，`WAIT_UNTIL` 是 `"wait_for"`。这里有个容易踩的现象：REST 参数 `refresh=false` 会解析成 `NONE`，`refresh=true`（或不带值的 `refresh`）解析成 `IMMEDIATE`，`refresh=wait_for` 才是 `WAIT_UNTIL`。字符串与枚举名并不一一对应，开发者按枚举名猜参数值会猜错。

### AsyncAfterWriteAction 的状态字段

这个内部类持有一组用来协调"何时可以回响应"的字段：`location` 是这次写对应的 translog 位置；`waitUntilRefresh` 表示是否需要挂 refresh 等待；`sync` 表示是否需要等 translog fsync；`pendingOps` 是一个从 1 开始的 `AtomicInteger`，每多挂一个异步动作就加一；`refreshed` 是 `AtomicBoolean`，记录这次响应是否真的触发过 refresh；`syncFailure` 用 `AtomicReference<Exception>` 保存 fsync 失败；还有 `respond` 回调、`indexShard`、`request`、`logger`。构造末尾有一条断言 `pendingOps` 在 0 到 3 之间——基准 1，加上可能的 WAIT_UNTIL 和 fsync 各一，最多 3。

### 为什么 pendingOps 从 1 开始

基准的 1 代表"写操作本身"：在 `run()` 里先调 `indexShard.afterWriteOperation()`，然后 `maybeFinish()` 减一。如果策略是 `NONE` 且 durability 不是 `REQUEST`，减完就是 0，响应立刻返回。如果还挂了 refresh 等待或 fsync，`pendingOps` 大于 1，减一不会归零，响应要等剩下的回调各自 `maybeFinish()` 把计数减到 0 才发出。这是一个典型的"多路汇聚到一次回调"的计数器模式。

### RefreshListeners 的等待队列

`WAIT_UNTIL` 最终落到 `RefreshListeners.addOrNotify(location, listener)`。它内部维护一个 `refreshListeners` 列表，元素是 `Tuple<Translog.Location, Consumer<Boolean>>`——每项记着"等到哪个位置"和"到点后调谁"。列表默认是 null，因为多数 refresh 周期不需要它；只在有等待者时才按需建。还有一个 `volatile` 的 `lastRefreshedLocation`，记着最近一次 refresh 已经让哪个位置可见。这两个字段的读写大多在 `synchronized(this)` 之外，用 volatile 保证可见性，注释里专门解释了为什么不做提前 abort——为了不让"已可见"的快路径退化成一次加锁。

### 响应侧的 forcedRefresh 标志

`WriteResponse.setForcedRefresh(boolean)` 是响应接口的方法，`DocWriteResponse` 用一个 `boolean forcedRefresh` 字段实现它，并在序列化时 `writeBoolean` / `readBoolean`。它的语义在 `WriteResponse` 的注释里写得清楚：`IMMEDIATE` 一定返回 true；`WAIT_UNTIL` 只有在"监听器槽位耗尽、被迫强刷"时才返回 true。`BulkShardResponse` / `IndexResponse` / `DeleteResponse` / `UpdateResponse` 各自把这个标志透传给内部每一条结果。也就是说，用户能从响应里看到"这次到底有没有替你强制刷过"。

### 请求侧字段的默认位置

三种写请求都把策略作为实例字段，默认值写死在声明处：`IndexRequest`、`DeleteRequest`、`UpdateRequest`、`BulkRequest` 里都是 `private RefreshPolicy refreshPolicy = RefreshPolicy.NONE`。这意味着"不传 refresh 参数"不是靠某个全局开关决定，而是每个请求对象自己带着一个默认 `NONE`。`WriteRequestBuilder` 的 `setRefreshPolicy` 只是把这个字段换掉，`getRefreshPolicy` 把它读出来。`BulkRequest` 还有一条额外约束：单个 item 请求不允许设置 refresh 策略，否则 `validate` 抛 "RefreshPolicy is not supported on an item request. Set it on the BulkRequest instead."——策略属于整批，不属于批内某一条。这样设计避免了"一批里有的等可见有的不等"造成的语义混乱。

### 位置比较为什么用 compareTo

`lastRefreshedLocation.compareTo(location) >= 0` 和 `location.compareTo(currentRefreshLocation) <= 0` 都是 `Translog.Location` 的实例方法。Location 同时编码了 generation 与 offset，compareTo 先比 generation 再比 offset，形成一个全序。正因为有全序，"这次 refresh 是否覆盖到某条写"才能化简成一次比较，而不需要分别判断两个维度。`RefreshListeners` 用这个全序把"可见性"变成了一个可比较的位置水位线——这是它能在不追踪每条操作的前提下精确唤醒等待者的关键。

<figure class="wiki-viz" data-viz="os-refresh-policy-visibility" data-kind="state-diff" data-title="不同策略下写入后立即查询的结果"></figure>

## 怎么实现的

### 从 REST 参数到枚举的解析入口

写请求的入口都是 `WriteRequest` 接口的实现：`IndexRequest`、`DeleteRequest`、`UpdateRequest`、`BulkRequest` 各自持有一个 `RefreshPolicy` 字段，默认 `NONE`。REST 层——`RestIndexAction`、`RestDeleteAction`、`RestUpdateAction`、`RestBulkAction`——从请求里取 `param("refresh")` 传给 `setRefreshPolicy(String)`。这个默认方法只在字符串非 null 时才调用 `setRefreshPolicy(RefreshPolicy.parse(...))`，所以没带参数时保持默认 `NONE`。解析在请求构建阶段完成，坏值（比如 `refresh=maybe`）当场抛 `IllegalArgumentException`，不会拖到写执行时才失败。`UpdateRequest` 等还实现了 `readFrom` / `writeTo`，通过枚举 ordinal 在网络间传播策略——协调节点把带策略的请求序列化后转发到数据节点，数据节点反序列化得到的还是同一个枚举值。

### NONE：什么都不等的最短路径

`NONE` 分支在 `AsyncAfterWriteAction` 的构造 `switch` 里是空操作：`waitUntilRefresh` 保持 false，`refreshed` 保持 false，`pendingOps` 不加。如果 translog durability 也不是 `REQUEST`，`sync` 同样是 false，`pendingOps` 还是基准 1。于是 `run()` 里 `afterWriteOperation()` 之后那次 `maybeFinish()` 就把计数减到 0，响应立即发出。这是默认路径，也是吞吐最高的路径——写请求不为可见性付出任何等待。代价是新写的数据要等后台 `IndexService.AsyncRefreshTask` 按 `INDEX_REFRESH_INTERVAL_SETTING` 触发的下一次 refresh 才对搜索可见，这个窗口就是 OpenSearch"近实时"（near real-time）而非"实时"的由来。

### IMMEDIATE：在写线程里同步做一次 refresh

`IMMEDIATE` 分支在构造期就直接调 `indexShard.refresh("refresh_flag_index")`，随后把 `refreshed` 置 true。"refresh_flag_index" 这个字符串是 refresh 的原因标记，会出现在监控与日志里。关键点是这次 refresh 发生在构造 `AsyncAfterWriteAction` 的时候，也就是写已经落完之后、进入 post-write 阶段——它是一次同步调用，refresh 完成才往下走。所以带 `refresh=true` 的写请求返回时，数据一定已经进了一个新 segment、对搜索可见。代价是每次这样的写都强制翻一次 reader：如果同一索引有大量写都带这个参数，就会反复产生小 segment 并让后台合并疲于奔命，这正是枚举注释里说它 "does not scale for high indexing or search throughput" 的原因。它适合两种场景：低流量索引需要一个"写完即可见"的强保证，以及测试里需要确定性地读到刚写的数据。

### WAIT_UNTIL：借用一次即将发生的 refresh

`WAIT_UNTIL` 不做主动 refresh。构造期只在 `location != null` 时把 `waitUntilRefresh` 置 true 并给 `pendingOps` 加一，然后什么也不做，把等待推迟到 `run()`。真正挂监听是在 `run()` 里：`indexShard.addRefreshListener(location, forcedRefresh -> {...})`。回调做的三件事是——如果 `forcedRefresh` 为 true 就记一条 warn 日志（"block until refresh ran out of slots and forced a refresh"），把 `refreshed` 设成那个值，然后 `maybeFinish()` 减计数。这样写请求会一直挂到某次 refresh 的 `afterRefresh` 判定"这个 location 已经可见"才回调。因为不主动触发 refresh，它能和高写入/查询吞吐共存：一次 refresh 可以同时唤醒所有挂在它之前的等待者。

### 为什么两者一个用 refresh 一个用 listener

`IMMEDIATE` 与 `WAIT_UNTIL` 的实现分道扬镳不是随意的。`IMMEDIATE` 的语义是"我要求这次写之后立刻可见"，如果只挂一个 listener，那就得等下一次 refresh——可能是几百毫秒后的周期 refresh——显然不满足"立刻"，所以它必须自己同步触发一次。`WAIT_UNTIL` 的语义是"我可以等到可见，但不必自己制造可见"，挂 listener 让它搭上最近的班车，既省下强制 refresh 的开销，又让多个等待者合并到同一次 refresh。换句话说，一个是"我要现在发车"，一个是"我等下一班车"，前者只能自己叫车，后者只需在站台排队。

### pendingOps 的三路汇聚

`run()` 的执行顺序保证了所有异步动作都被记账。先 `indexShard.afterWriteOperation()`（基准动作完成），紧接着一次 `maybeFinish()` 把 `pendingOps` 从基准值减一。然后看 `waitUntilRefresh`：为真就挂 refresh listener，其回调里再 `maybeFinish()`。再看 `sync`：为真就调 `indexShard.sync(location, ex -> {...})`，回调里先把异常写进 `syncFailure` 再 `maybeFinish()`。`maybeFinish()` 自己先把计数减一，只有减到 0 才检查 `syncFailure`——有失败就 `respond.onFailure`，没有就 `respond.onSuccess(refreshed.get())`。这就是三路（写完基准、refresh 等待、fsync 等待）汇聚到一次响应的完整机制：谁最后到谁触发回包，而且 fsync 失败会压过 refresh 成功，让请求以失败告终。

### 复制维度的并行等待

`RefreshPolicy` 的等待同时发生在主分片和每个副本上。`WritePrimaryResult.runPostReplicationActions` 在复制完成之后才创建 `AsyncAfterWriteAction`——注释解释得很清楚：故意放在复制之后，因为 refresh 等待可能很久，这样主分片和副本可以并行地等，而不是串行累加。`WriteReplicaResult.runPostReplicaActions` 在副本侧也创建同样的 `AsyncAfterWriteAction`，用同一个 `request`（里面带着同一个策略）。两边各自持有自己的 `indexShard` 和自己的 translog `location`，各自跑自己的等待。所以一个带 `refresh=wait_for` 的写请求，实际是在等所有分片的 `pendingOps` 都归零——协调节点收齐所有分片的 post 动作结果后才回给客户端。

### location：精确等待到"我这一条"

挂 listener 时传的 `location` 是这次写在 translog 里的位置，它让等待精确到"我这一条操作"，而不是"等下一次 refresh 就行"这么粗糙。`RefreshListeners.addOrNotify` 第一步就查快路径：若 `lastRefreshedLocation != null && lastRefreshedLocation.compareTo(location) >= 0`，说明这个位置已经被某次 refresh 覆盖，直接 `listener.accept(false)` 立即返回 true，不排队。`afterRefresh` 里遍历候选 listener 时，用 `location.compareTo(currentRefreshLocation) <= 0` 判定"这次 refresh 已经覆盖到它"，符合条件的才 fire，不符合的（位置更靠后的）被放进 `preservedListeners` 留到下次。这样即使两次 refresh 之间有新写插进来，每个等待者也只会被自己那条已经可见的 refresh 唤醒，不会早一步也不会漏掉。

### beforeRefresh / afterRefresh 的位置快照

`RefreshListeners` 实现了 Lucene `ReferenceManager.RefreshListener`。`beforeRefresh()` 在 refresh 开始前通过 `currentRefreshLocationSupplier.get()` 快照当前 translog 位置，同时记下开始时间用于 refresh 指标。`afterRefresh(boolean didRefresh)` 里有一个耐人寻味的决定：它故意忽略 `didRefresh` 参数，注释解释是因为"快照位置在 refresh 之前，可能有操作趁 refresh 混进来"，所以无法精确知道到底哪些进了这次 refresh。它信任的是位置比较而非 didRefresh 标志。接着把 `lastRefreshedLocation` 设成快照位置，然后在同步块里把 `refreshListeners` 整个取走并置 null——取走之后新来的 listener 会进新列表，且大概率因为 `lastRefreshedLocation` 已推进而走快路径。这套"换出列表再慢慢遍历"的手法避免在持锁状态下执行用户回调。

### 队列满时的强制刷新兜底

`addOrNotify` 的同步块检查是否可以排队：`refreshForcers == 0 && maxRefreshes > 0 && (listeners == null || listeners.size() < maxRefreshes)`。`maxRefreshes` 来自 `getMaxRefreshListeners.getAsInt()`，即 `IndexSettings.getMaxRefreshListeners()`，对应 `MAX_REFRESH_LISTENERS_PER_SHARD` 设置。有空位就建 `ThreadContext.StoredContext` 保存调用方的上下文，把 listener 包成 contextPreserving 版本（回调时先 `stashContext` 再 `restore`，保证回调在原来的线程上下文里跑，比如安全令牌、header），加入列表。没有空位——或者 `refreshForcers != 0`（分片重定位期间禁止挂起）时，走到同步块外：`forceRefresh.run()` 立即强制一次 refresh，然后 `listener.accept(true)` 就地回调。这个 `true` 就是强制刷新的标志，最终通过 `refreshed` 传到响应里。这就是 `WAIT_UNTIL` 明明主打"不主动刷"，却仍可能在响应里报 `forcedRefresh=true` 的原因——队列满了只能兜底强刷。

### forcedRefresh 标志如何回写响应

`AsyncAfterWriteAction` 的 `respond` 是 `RespondingWriteResult`，它的 `onSuccess(boolean forcedRefresh)` 拿到的是 `refreshed.get()`。`WritePrimaryResult` 的实现把这个值写进 `finalResponseIfSuccessful.setForcedRefresh(forcedRefresh)`，也就是响应对象。`DocWriteResponse` 存下这个字段并序列化给客户端。`IMMEDIATE` 分支构造期就把 `refreshed` 置 true，所以它必定回 true；`WAIT_UNTIL` 只在强刷兜底时回 true；`NONE` 永远是 false。`BulkShardResponse.setForcedRefresh` 还会把这个标志透传给内部每一条 `BulkItemResponse`——即使策略设在整批 `BulkRequest` 上，每条结果也能反映是否发生了强刷。

### translog durability 与 refresh 等待的耦合

`WAIT_UNTIL` 的等待与 translog fsync 是两条独立的异步线，但共用 `pendingOps`。构造末尾判断 `sync = indexShard.getTranslogDurability() == Translog.Durability.REQUEST && location != null`，为真就再加一。 durability 为 `REQUEST` 时每次写要等 fsync，加上 `WAIT_UNTIL` 的 refresh 等待，`pendingOps` 可达 3；`ASYNC` 时只有 refresh 等待那一路。两条路互不干扰地并行跑，最后汇聚。这个设计让"持久性"和"可见性"两件事解耦——一个保证断电不丢，一个保证搜索能查到，用户可以各取所需：既等 fsync 又等 refresh、只等其一、或都不等。理解这个耦合，才能解释为什么同样带 `refresh=wait_for` 的写在不同 durability 配置下返回时机不同。

<figure class="wiki-viz" data-viz="os-refresh-policy-wait-sequence" data-kind="sequence-diagram" data-title="WAIT_UNTIL 写请求的等待时序"></figure>

## 一次操作里数据怎么变

跟踪一条带 `refresh=wait_for` 的索引请求。客户端 `POST /orders/_doc/1?refresh=wait_for`，REST 层 `RestIndexAction` 取参数 `wait_for`，`IndexRequest.setRefreshPolicy(String)` 调用 `parse` 得到 `WAIT_UNTIL`。请求被序列化发到主分片，协调节点带着同一个枚举值。

主分片执行写：`InternalEngine.indexIntoLucene` 把文档放进内存 buffer，translogManager 追加一条操作，拿到 `Location(generation=5, offset=1200)`。写完成后进入复制，主分片把操作发给副本，副本各自写自己的 translog 拿到自己的 location。`WritePrimaryResult.runPostReplicationActions` 在复制完成后创建 `AsyncAfterWriteAction`，构造期 `switch` 命中 `WAIT_UNTIL`：location 非空，于是 `waitUntilRefresh=true`，`pendingOps` 从 1 加到 2。durability 假设是 `ASYNC`，`sync=false`，计数停在 2。

`run()` 开始：`afterWriteOperation()` 完成基准动作，`maybeFinish()` 把计数减到 1（不为 0，不回包）。`waitUntilRefresh` 为真，调 `addRefreshListener(location, cb)`。假设此刻 `lastRefreshedLocation` 还在 1180，比 1200 小，走不了快路径；队列有空位，于是把 `(location=1200, cb)` 包装好存进 `refreshListeners`，返回 false，请求挂起。

几十毫秒后，后台 `AsyncRefreshTask` 触发 refresh。`beforeRefresh()` 快照 `currentRefreshLocation=1200+`（含这条写）。Lucene 翻出新的 SearcherManager，内存 buffer 变成一个可搜索 segment。`afterRefresh` 把 `lastRefreshedLocation` 设成快照位置，取走 listener 列表，遍历时发现 location=1200 ≤ 快照位置，把它放进 `listenersToFire` 并 fire。回调 `cb(false)`（没强刷）：`refreshed=false`，`maybeFinish()` 把计数减到 0，触发 `respond.onSuccess(false)`，`finalResponse.setForcedRefresh(false)`。副本侧几乎同时走同样的流程。协调节点收齐所有分片的 post 结果，把响应回给客户端。此时客户端再发搜索，一定能查到这条订单——因为所有分片的对应 location 都已可见。

若换一种情况：等待队列恰好满了，`addOrNotify` 进不了队，走 `forceRefresh.run()` 就地强刷，`listener.accept(true)`，`refreshed=true`，响应回 `forcedRefresh=true`。数据同样可见，只是这次是请求自己逼出来的 refresh。

再看 durability 的影响。若 durability 是 `REQUEST` 而非 `ASYNC`，构造末尾 `sync = true`，`pendingOps` 会加到 3。`run()` 里除了挂 refresh listener，还会 `indexShard.sync(location, cb)` 等 translog fsync。假设 fsync 回调先返回，它把计数减到 2（还不归零）；refresh 回调后到，减到 0 才触发 `respond.onSuccess`。反过来假设 fsync 失败，`syncFailure` 被设置，即使 refresh 回调最后到，`maybeFinish()` 归零时看到失败，走 `respond.onFailure`——请求以异常告终，尽管数据其实已经可见。这说明"可见"和"持久"是两个独立门槛，响应只在两者都过（或明确失败）时才发出。

最后看 `NONE` 作为对照：同一条写若带默认的 `refresh=false`，构造期 switch 走空分支，`waitUntilRefresh=false`、`sync=false`（假设 ASYNC），`pendingOps` 停在 1，`run()` 里一次 `maybeFinish()` 就归零回包。整个过程没有任何 refresh，`lastRefreshedLocation` 纹丝不动。客户端此时立刻搜索，大概率查不到——要等下一次周期 refresh 把 location=1200 覆盖掉才行。这就是三种策略在"同一个时刻"给出的三种不同答案：没等到、强刷到、等到。

## 关键取舍

第一组取舍是"立即可见 vs 吞吐"。`IMMEDIATE` 用一次同步 refresh 换来确定的可见性，代价是每次写都翻 reader、产生小 segment、拖累写入与查询吞吐；`NONE` 把可见性完全交给周期 refresh，吞吐最高但有几毫秒到一秒的不可见窗口；`WAIT_UNTIL` 居中，不制造 refresh 但等最近的班车，多个等待者合并到一次 refresh，是高吞吐场景下需要"写完可读"时的首选。

第二组取舍是"主动强刷 vs 搭便车"。枚举注释把这两种取向写得很直白：`IMMEDIATE` "does not scale ... but is useful ... for tests"，`WAIT_UNTIL` "compatible with high indexing and search throughput but ... wait to reply until a refresh occurs"。选哪个取决于业务能不能接受"等一小会儿"——能接受就用 `WAIT_UNTIL` 换吞吐，不能接受就 `IMMEDIATE` 换确定性。

第三组取舍是"排队等待 vs 队列满强刷"。`RefreshListeners` 用 `MAX_REFRESH_LISTENERS_PER_SHARD` 给等待队列设上限，避免大量挂起请求耗尽内存；但代价是一旦超过上限，就得 `forceRefresh.run()` 就地强刷来"放行"。这是在"内存可控"和"不让等待者饿死"之间取的平衡——宁可偶发一次强刷，也不让写请求无限挂起。分片重定位期间 `refreshForcers != 0` 也走强刷，理由注释写明是防止 relocation 期间卡在等待上。

第四组取舍是"精确等待 vs 简单等待"。用 translog `location` 做位置比较，让每个请求只等"自己那条"可见，比"等下一次 refresh"精确得多，代价是要维护 `lastRefreshedLocation`、位置快照、候选/保留两组列表这一套略复杂的状态机。源码用大量注释解释为什么不做某些"看起来更简单"的优化（比如提前 abort），说明这套复杂度是权衡后的结果，不是过度设计。

## 边界与常见误解

- **以为 `refresh=false` 是 IMMEDIATE**：正好相反。`parse` 把 `"false"` 绑到 `NONE`，`"true"` 绑到 `IMMEDIATE`。参数值跟枚举名不一样，按枚举名猜会翻车。

- **以为 `refresh=wait_for` 会立刻刷一次**：不会。它只是挂 listener 等下一次 refresh，自己不触发。除非等待队列满或分片在重定位，才会走 `forceRefresh` 兜底。

- **以为 `WAIT_UNTIL` 的响应 `forcedRefresh` 恒为 false**：不一定。队列满兜底强刷时 `listener.accept(true)`，`refreshed` 变 true，响应就是 true。`WriteResponse` 注释专门说明了这一点。

- **以为 refresh 等于 flush**：完全两回事。refresh 只换 reader 让数据可见，不落盘、不清 translog；flush 才把段提交到磁盘并清理 translog。`RefreshPolicy` 只管可见性，管不了持久化。

- **以为 location 为空也能等待**：`WAIT_UNTIL` 分支要求 `location != null` 才挂等待。没有 location（比如某些恢复路径）就没有位置可比，不会进入 refresh 等待。

- **以为队列满会无限等下去**：不会。`addOrNotify` 发现没有空槽（`listeners.size() >= maxRefreshes`）或 `refreshForcers != 0` 时，走 `forceRefresh.run()` 就地强刷并立即回调，避免写请求无限挂起。

- **以为 refresh 参数能写在 bulk 的单个 item 上**：不能。`BulkRequest.validate` 明确拒绝 item 级 `RefreshPolicy`，要求设在整批 `BulkRequest` 上——策略是批级的，不是条目级的。

- **以为主分片等 refresh 副本就不用等**：两边都等。`WritePrimaryResult` 和 `WriteReplicaResult` 各自创建 `AsyncAfterWriteAction`，协调节点收齐所有分片结果才回包。

- **以为 fsync 失败也会被 refresh 成功盖过去**：不会。`maybeFinish()` 归零时先看 `syncFailure`，有失败就 `respond.onFailure`，fsync 失败压过 refresh 成功。

## 源码落点

- `server/src/main/java/org/opensearch/action/support/WriteRequest.java`：`RefreshPolicy` 枚举三值、`parse` / `readFrom` / `writeTo` 与 `setRefreshPolicy(String)`。
- `server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java`：`AsyncAfterWriteAction` 的 `switch`、`maybeFinish` / `run`、主副两侧 `runPost...Actions`。
- `server/src/main/java/org/opensearch/index/shard/RefreshListeners.java`：`addOrNotify` 快路径与排队、`beforeRefresh` / `afterRefresh`、队列满强刷。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：`MAX_REFRESH_LISTENERS_PER_SHARD` 与 `getMaxRefreshListeners`。
- `server/src/main/java/org/opensearch/action/DocWriteResponse.java`：`forcedRefresh` 字段与序列化。
- `server/src/main/java/org/opensearch/action/bulk/BulkShardRequest.java`：`getDescription` / `toString` 里对策略的呈现。

## 参考

- [OpenSearch 官方文档：Refresh 与近实时搜索](https://docs.opensearch.org/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：SearcherManager 与近实时搜索](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

RefreshPolicy 是"可见性时机"这个抽象在分布式搜索里的具体落地，和主核 `engine/db/` 的 MVCC 快照读形成有趣对照。主核的读总能看到一个一致的快照，"写后能否立刻读到"取决于事务是否已提交，是二值且由事务边界决定；OpenSearch 把这件事做成一个可选的连续谱——`NONE` 交给后台周期、`WAIT_UNTIL` 精确等到本条可见、`IMMEDIATE` 强制立刻可见，让用户按业务对"读己之写"的强弱要求自选。对 AI 检索场景尤其重要：向量写入后如果不带 `refresh=wait_for` 就立刻做 kNN 查询，很可能查不到刚写进去的向量，RAG 答案会莫名少一块；而盲目每次都 `refresh=true` 又会把高吞吐的向量灌库拖垮。`WAIT_UNTIL` 正是为这种"既要写完能查、又不能每次强刷"的场景设计的。理解 `location` 精确等待与队列满兜底的取舍，才能在设计 agent 的"写入后校验"流程时选对参数——什么时候该等、什么时候接受近实时、以及为什么响应里的 `forcedRefresh` 能告诉你这次是不是被迫刷了盘。
