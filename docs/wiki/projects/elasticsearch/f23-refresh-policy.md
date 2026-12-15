---
project: elasticsearch
feature: refresh-policy
title: RefreshPolicy：写入请求自己决定返回后能否立刻搜到
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/support/WriteRequest.java
    symbols: [WriteRequest, RefreshPolicy, NONE, IMMEDIATE, WAIT_UNTIL, parse, getValue]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java
    symbols: [PostWriteRefresh, refreshShard, refreshReplicaShard, waitUntil, immediate, refreshUnpromotables, sendUnpromotableRequests]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java
    symbols: [TransportWriteAction, AsyncAfterWriteAction, needsRefreshAction, RespondingWriteResult, runPostReplicationActions]
  - path: server/src/main/java/org/elasticsearch/action/bulk/BulkShardRequest.java
    symbols: [BulkShardRequest, getRefreshPolicy, toString, getDescription]
  - path: server/src/main/java/org/elasticsearch/action/DocWriteResponse.java
    symbols: [DocWriteResponse, forcedRefresh, setForcedRefresh, innerToXContent]
  - path: server/src/main/java/org/elasticsearch/action/bulk/TransportSingleItemBulkWriteAction.java
    symbols: [TransportSingleItemBulkWriteAction, toSingleItemBulkRequest, setRefreshPolicy]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/ReplicatedWriteRequest.java
    symbols: [ReplicatedWriteRequest, refreshPolicy, getRefreshPolicy]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, refreshListeners]
  - path: server/src/main/java/org/elasticsearch/action/bulk/BulkOperation.java
    symbols: [BulkOperation, createBulkShardRequest]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, INDEX_REFRESH_INTERVAL_SETTING]
---

# RefreshPolicy：写入请求自己决定返回后能否立刻搜到

## 先讲个场景

同一个索引，同一条文档，用户可以用三种写法写出三种完全不同的"返回后语义"。`POST /idx/_doc/1`（不带参数）写完就返回，立刻搜可能搜不到；带上 `?refresh=wait_for`，请求会挂起直到下一次 refresh 把这条文档变得可搜才返回；带上 `?refresh=true`（或空字符串 `?refresh`），ES 会为这次请求强制触发一次 refresh，返回后必可搜到。三种写法对应的是同一个枚举 `WriteRequest.RefreshPolicy` 的三个值：`NONE`、`WAIT_UNTIL`、`IMMEDIATE`。这个枚举把"写后可见性"从索引级配置降级成请求级选择——同一个索引，批量导入用 NONE 换吞吐，关键的"写完立刻查"用 IMMEDIATE 换确定性，中等流量用 WAIT_UNTIL 兼顾吞吐与延迟。策略还会随请求一路下沉到分片：单条写先转成 bulk 请求并转移策略所有权，再由 `BulkOperation` 装进每个 `BulkShardRequest`，主副分片按同一策略并行执行写后动作。理解这三个值在源码里如何分流，就理解了 ES 如何把一条写请求从 action 层一路传递到分片 engine，以及响应里的 `forcedRefresh` 字段到底在报告什么——它报告的是"系统是否因为限流或显式策略额外刷了一次"，而不是"数据是否已经可见"。

<figure class="wiki-viz" data-viz="es-refpol-three-branches" data-kind="flow-chart" data-title="三种 refresh 策略的处理分支"></figure>

## 一句话职责

RefreshPolicy 的职责是：让每条写请求在 NONE（不等）、WAIT_UNTIL（等下一次 refresh）、IMMEDIATE（强制一次 refresh）之间选择，并把选择翻译成写后动作的等待策略与响应的 forcedRefresh 标志。

## 机制是什么

### 枚举三值与字符串映射

`WriteRequest.RefreshPolicy` 是实现了 `Writeable` 的枚举，三个值各带一个字符串：`NONE("false")`、`IMMEDIATE("true")`、`WAIT_UNTIL("wait_for")`。`parse(String value)` 遍历 `values()` 按 `getValue()` 匹配；特殊地，空字符串返回 `IMMEDIATE`——源码注释说这是为了让 `POST /test/test/1?refresh` 这种只写参数名的写法"perform a refresh which reads well"。未知值抛 `IllegalArgumentException("Unknown value for refresh: [...]")`。网络传输时 `writeTo` 写 ordinal 的一个字节，`readFrom` 按字节下标还原枚举。

### 策略从请求传到分片

写请求接口 `WriteRequest` 定义 `setRefreshPolicy` 与 `getRefreshPolicy`；大多数实现继承 `ReplicatedWriteRequest`，它持有 `private RefreshPolicy refreshPolicy = RefreshPolicy.NONE`。bulk 路径把策略复制到每个 `BulkShardRequest`：`BulkOperation` 构造时传 `bulkRequest.getRefreshPolicy()`；单条写走 `TransportSingleItemBulkWriteAction.toSingleItemBulkRequest`，先把原请求的策略设给 bulkRequest，再把原请求自己重置为 NONE——避免同一策略在 wrapping 与 unwrapping 时被应用两次。这条"设置后清空"的细节说明策略在链路上只允许被消费一次。

### 写后动作按策略分流

`TransportWriteAction.AsyncAfterWriteAction` 构造时 `needsRefreshAction = request.getRefreshPolicy() != NONE`——只有非 NONE 才把 refresh 计入 `pendingOps`（另加 REQUEST durability 的 translog sync 待办，最多 3 项）。`run()` 调 `postWriteRefresh.refreshShard(policy, shard, location, listener, timeout)`；主分片走实例方法（能处理 unpromotable 分片），副本走静态方法 `refreshReplicaShard`。三个策略在这里第一次分道扬镳：NONE 立即回调 false、WAIT_UNTIL 挂监听器、IMMEDIATE 强制刷新。

### NONE：完全不管可见性

`case NONE -> listener.onResponse(false)`。写请求在 translog 落地后就能返回，不注册监听器也不触发刷新——文档要等下一次定时 refresh 才可见。这是默认策略，也是高吞吐写入的正确选择：批量导入不需要每条都刷，靠索引级 `index.refresh_interval` 统一控制节奏即可。

### WAIT_UNTIL：把等待交给 RefreshListeners

`waitUntil` 检查 `location` 非空后 `indexShard.addRefreshListener(location, listener::onResponse)`；位置为空就立即回调 false。监听器由 `RefreshListeners.addOrNotify` 判定：位置已被上次 refresh 覆盖就同步返回，否则挂起等下一次 refresh，槽位耗尽时强制刷新并回 true。这整个机制在 f22 已展开——这里只需记住：WAIT_UNTIL 的返回意味着"要等的位置已经可见"，而不是"我触发了一次刷新"。

### IMMEDIATE：主动强制一次刷新

`immediate(indexShard, listener)` 直接 `indexShard.externalRefresh(FORCED_REFRESH_AFTER_INDEX, listener)`，不等调度器。回调里再检查 `getReplicationGroup().getRoutingTable().unpromotableShards().size() > 0`，如果有不可提升分片就 `sendUnpromotableRequests` 给它们发刷新请求，否则回 true。注释明确这个策略"does not scale for high indexing or search throughput"——每次写入都刷一次，段数量会暴涨。它的价值在低流量场景与测试：写后必可搜，行为确定。

### 两种策略都返回 forcedRefresh

`AsyncAfterWriteAction` 的 refreshListener 把回调的 `Boolean forceRefresh` 记进 `refreshed`，`RespondingWriteResult.onSuccess(boolean forcedRefresh)` 沿链路把它交给 `replicationResponse.setForcedRefresh(forcedRefresh)`。`DocWriteResponse` 的 `innerToXContent` 只在 `forcedRefresh` 为真时输出 `"forced_refresh": true` 字段——用户从响应就能分辨：IMMEDIATE 一定为 true，WAIT_UNTIL 只有槽位耗尽被迫强刷时才为 true，NONE 恒为 false。这是把内部限流决策暴露给调用方的刻意设计。

### 策略传播到副本与 unpromotable 分片

主分片把同一策略透给副本：`PostWriteRefresh.refreshReplicaShard` 的 switch 与主路径一致，只是 IMMEDIATE 走 `immediate(...).map(r -> true)`、没有 unpromotable 分支。unpromotable 分片是特殊形态：主分片 WAIT_UNTIL 后若本分片不可搜索，`refreshUnpromotables` 用 `engine.addFlushListener(location, ...)` 等 flush 拿到 generation，再用 `UnpromotableShardRefreshRequest` 强刷它们。这里出现"flush 而非 refresh"的转向，是因为 unpromotable 分片没有 translog，靠 flush 位置来对齐。

<figure class="wiki-viz" data-viz="es-refpol-visible-state" data-kind="state-diff" data-title="不同策略下写入后立即查询的结果"></figure>

## 数据结构长什么样

### RefreshPolicy 枚举与它的字符串值

三个枚举实例各带一个 `value`：`NONE("false")`、`IMMEDIATE("true")`、`WAIT_UNTIL("wait_for")`。注意字符串并非枚举名——`?refresh=false` 映射到 NONE 而非报错，这是 URL 参数与内部枚举之间的兼容层。`values` 是私有静态数组缓存，`readFrom(StreamInput)` 用 `in.readByte()` 下标取枚举，`writeTo(StreamOutput)` 用 `ordinal()` 写回——枚举顺序是 wire 协议的一部分，不能随意重排。

### ReplicatedWriteRequest 的策略字段

`ReplicatedWriteRequest` 持有 `private RefreshPolicy refreshPolicy = RefreshPolicy.NONE`，`getRefreshPolicy()` 返回它，`setRefreshPolicy` 由 `WriteRequest` 接口约束。默认值 NONE 保证"不带参数就是高吞吐路径"。bulk 请求 `BulkRequest` 也自己持有一个同名字段，构造 `BulkShardRequest` 时传下去——策略在 bulk 层与分片层各有一份副本，靠显式复制保持一致。

### PostWriteRefresh 的分发器

`PostWriteRefresh` 是实例对象，持有 `TransportService` 与 `REFRESH` 线程池的 `Executor`。`refreshShard` 是五参数方法（policy、shard、location、listener、timeout），`refreshReplicaShard` 是四参数静态方法（无 timeout、无 unpromotable 处理）。两个名字相近但职责不同：前者服务主分片，后者服务副本。构造期拿到的 executor 只用于 `sendUnpromotableRequests` 时的 `ActionListener.addTimeout`——普通 refresh 不经过它。

### AsyncAfterWriteAction 的待办计数

`TransportWriteAction.AsyncAfterWriteAction` 用 `AtomicInteger pendingOps` 从 1 起算：需要 refresh 加一（`needsRefreshAction`），REQUEST durability 且 location 非空再加一（sync），上限 3。`AtomicBoolean refreshed` 保存 refresh 回调的 forced 值，两个 `AtomicReference<Exception>` 收集失败。`maybeFinish` 每次递减，减到 0 时按 syncFailure → refreshFailure → 成功的优先级回调。策略决定了这三件事里有几件要做：NONE 只做 afterWriteOperation，IMMEDIATE/WAIT_UNTIL 多做 refresh 等待。

### DocWriteResponse 的 forcedRefresh 字段

`DocWriteResponse` 有 `private boolean forcedRefresh`，`setForcedRefresh(boolean)` 由写响应调用，`forcedRefresh()` 读取；序列化时 `writeTo` 写布尔，`innerToXContent` 只在为真时输出 `"forced_refresh": true`（字段常量 `FORCED_REFRESH`）。Builder 里也有对应字段，供 xcontent 反序列化还原。这个字段是策略执行结果的唯一对外证据——用户不需要看源码就知道有没有被强制刷过。

### BulkShardRequest 的策略透传

`BulkShardRequest` 继承 `ReplicatedWriteRequest`，构造时接收 `RefreshPolicy`。它的 `toString()` 按策略追加不同说明：IMMEDIATE 追加 `" and a refresh"`、WAIT_UNTIL 追加 `" blocking until refresh"`、NONE 不加；`getDescription()` 在 IMMEDIATE 或 WAIT_UNTIL 时把策略拼进描述串。这条看似只是日志的细节说明：策略已下沉到分片请求层，诊断信息也随之下沉。

### 单条写转 bulk 的策略交接

`TransportSingleItemBulkWriteAction.toSingleItemBulkRequest` 先把原请求的策略、timeout、waitForActiveShards 复制到新建的 `BulkRequest`，再把原请求的策略重置为 NONE。这是一个"策略所有权转移"模式：wrapping 后的 bulk 请求是唯一策略持有者，unwrapping 时不会再触发一次 refresh。没有这行重置，单条写的 refresh 语义可能被应用两次。

### UnpromotableShardRefreshRequest 的字段

`PostWriteRefresh.sendUnpromotableRequests` 构造 `UnpromotableShardRefreshRequest`，填入 `getReplicationGroup().getRoutingTable()`、`getOperationPrimaryTerm()`、`generation`、`true`（强制标记）与 `postWriteRefreshTimeout`。`generation` 来自 IMMEDIATE 的 `RefreshResult.generation` 或 WAIT_UNTIL 经 `addFlushListener` 拿到的 flush 代数——unpromotable 分片没有 translog，只能用 generation 对齐可见性。这个请求发给本节点（`transportService.getLocalNode()`），由 `TransportUnpromotableShardRefreshAction.NAME` 处理，并通过 `ActionListener.addTimeout` 加超时保护。

### 写后动作的原子状态三件套

`AsyncAfterWriteAction` 除 `pendingOps` 外还有 `AtomicBoolean refreshed` 与两个 `AtomicReference<Exception>`（refreshFailure、syncFailure）。`maybeFinish` 减到 0 时按 syncFailure → refreshFailure → 成功的优先级回调——sync 失败压过 refresh 失败，因为 durability 问题更严重。用原子变量而非锁，是因为 sync 在 translogSyncProcessor 线程完成、refresh 在 REFRESH 线程完成，两条异步路径并行汇聚。策略决定了这三件套里有几件被激活：NONE 只走 afterWriteOperation，IMMEDIATE/WAIT_UNTIL 才激活 refresh 等待。

<figure class="wiki-viz" data-viz="es-refpol-wait-sequence" data-kind="sequence-diagram" data-title="等待 refresh 的请求时序"></figure>

## 怎么实现的

### 第一步：解析 URL 参数为枚举

请求解析层调 `WriteRequest.setRefreshPolicy(String)`：非空字符串交给 `RefreshPolicy.parse`，空字符串（如 `?refresh`）映射到 IMMEDIATE，未知值抛 `IllegalArgumentException`。`setRefreshPolicy(RefreshPolicy)` 把值写进 `ReplicatedWriteRequest.refreshPolicy`，默认 NONE 被覆盖。到这里，用户意图已经变成一个可序列化的枚举值。

### 第二步：策略随请求分发到分片

单条写经 `TransportSingleItemBulkWriteAction` 转成 bulk 请求，`toSingleItemBulkRequest` 复制策略后把原请求清空。bulk 路径由 `BulkOperation.createBulkShardRequest` 把 `bulkRequest.getRefreshPolicy()` 装进每个 `BulkShardRequest`；分片请求因此携带"本次写要不要 refresh"的完整意图。网络传输时枚举按 ordinal 编码，`readFrom` 还原——跨节点分发不丢策略。

### 第三步：分片写完后构造写后动作

`TransportWriteAction` 的主分片结果准备好后，`runPostReplicationActions` 构造 `AsyncAfterWriteAction`：构造期读 `request.getRefreshPolicy()` 决定 `needsRefreshAction`，结合 durability 决定 `pendingOps`。注释说明写后动作放在复制完成之后，是为了让主副分片的 refresh 等待并行——"we wait for the refresh in parallel on the primary and on the replica"。这个次序把 refresh 延迟从关键路径上挪开了一部分。

### 第四步：run() 调用 PostWriteRefresh 分流

`AsyncAfterWriteAction.run()` 先 `indexShard.afterWriteOperation()`（触发轮转/flush 检查）并 `maybeFinish()` 减一个待办。若 `needsRefreshAction`，调用 `postWriteRefresh.refreshShard(policy, shard, location, refreshListener, timeout)`：主分片用实例方法，副本用 `PostWriteRefresh.refreshReplicaShard`。回调用的 `ActionListener<Boolean>` 把 forced 值记进 `refreshed`，失败记进 `refreshFailure`。

### 第五步：NONE 路径立即完成

`refreshShard` 的 `case NONE -> listener.onResponse(false)`。没有监听器、没有强制刷新，`maybeFinish()` 递减后若 sync 也不需要做（ASYNC durability），写请求当场响应。这是默认路径——写入吞吐不受 refresh 影响。

### 第六步：WAIT_UNTIL 路径挂起或同步返回

`case WAIT_UNTIL -> waitUntil(indexShard, location, ...)`。`waitUntil` 若 location 非空调 `indexShard.addRefreshListener(location, listener::onResponse)`，后者在恢复完成后且读允许时调 `refreshListeners.addOrNotify`。位置已覆盖就同步回调 false；否则挂入队列。回调里还有 unpromotable 分支：若本分片不可搜索且 location 非空，转 `refreshUnpromotables`——`engine.addFlushListener(location, ...)` 拿到 flush generation 后发 `UnpromotableShardRefreshRequest`，用 `ActionListener.addTimeout` 加超时保护。

### 第七步：IMMEDIATE 路径强制刷新

`case IMMEDIATE -> immediate(indexShard, ...)`。`immediate` 调 `indexShard.externalRefresh(FORCED_REFRESH_AFTER_INDEX, listener)`；回调后若有 unpromotable 分片，用 `sendUnpromotableRequests` 以 `generation` 构造 `UnpromotableShardRefreshRequest` 发给本节点，成功时 `map(r -> true)`。副本侧 `refreshReplicaShard` 的 IMMEDIATE 更简单：`immediate(indexShard, listener.map(r -> true))`，不处理 unpromotable。

### 第八步：forcedRefresh 沿响应链回传

refresh 回调的 `Boolean forced` 进入 `AsyncAfterWriteAction` 的 `refreshed`；`maybeFinish` 在 syncFailure / refreshFailure 都为空时调 `respond.onSuccess(refreshed.get())`。`RespondingWriteResult` 的实现调 `replicationResponse.setForcedRefresh(forcedRefresh)`，`DocWriteResponse.innerToXContent` 在为真时输出 `"forced_refresh": true`。用户因此能从响应判断："这次 IMMEDIATE 真的刷了"或"这次 WAIT_UNTIL 因监听器满被迫刷了"。

### 第九步：失败与超时

refresh 失败由 `AsyncAfterWriteAction` 的 `refreshFailure` 收集，`maybeFinish` 优先于成功返回失败；sync 失败优先级更高。unpromotable 刷新路径用 `ActionListener.addTimeout(postWriteRefreshTimeout, threadPool, refreshExecutor, listener.safeMap(r -> wasForced))` 加超时，engine 已关闭则 `AlreadyClosedException`。三条失败路径合起来，保证写后动作不会无限挂起。

## 一次操作里数据怎么变

跟踪同一条写用三种策略时的状态差异。

| 步 | NONE | WAIT_UNTIL | IMMEDIATE |
|---|---|---|---|
| 0 | 解析为 NONE | 解析为 wait_for | 解析为 true / 空串 |
| 1 | needsRefreshAction=false | =true，pendingOps+1 | =true，pendingOps+1 |
| 2 | refreshShard 立即回调 false | waitUntil 挂监听器 | externalRefresh 强制刷 |
| 3 | 不碰 refresh listener | 位置已覆盖?同步:挂起 | 打开新 reader |
| 4 | 写响应返回 | 等 afterRefresh 唤醒 | 回调 true（含 unpromotable 强刷） |
| 5 | 搜索可能看不到 | 返回时必可搜到 | 返回时必可搜到 |
| 6 | forced_refresh 不输出 | 仅槽位耗尽时输出 | 恒输出 true |

### 为什么 parse 把空串当 IMMEDIATE

`?refresh` 这种写法用户意图显然是"刷新一下"，而不是"刷新参数取空值"。空串映射到 IMMEDIATE 让这个意图自然成立——注释直接写"reads well and is what folks are used to"。这是 API 层对用户输入习惯的适配，不是内部枚举的语义扩展。

### NONE 不是"不写 translog"

NONE 只跳过 refresh 等待，translog 写入与 durability 策略照旧执行。REQUEST durability 下 `AsyncAfterWriteAction` 仍会把 translog sync 计入 pendingOps 并在响应前等待——耐久性与可见性是两个正交的维度，这正是 refresh 与 translog 分家的意义。

### WAIT_UNTIL 的返回不保证"我刷了"

它只保证"要等的位置已可见"。如果定时 refresh 已经覆盖了位置，`addOrNotify` 同步回调 false，请求毫无阻塞地返回，`forced_refresh` 字段也不会出现。只有槽位耗尽被迫强刷时才是 forced=true。这解释了为什么响应字段叫 forced_refresh 而不是 refreshed——它报告的是"是否额外强制刷了"，不是"这个位置是否可见"。

### IMMEDIATE 的代价在段数量

每次写都 `externalRefresh` 会在 `IndexWriter` 里产生一个新段。高频写入下段数暴涨、合并压力上升，注释因此明说这个策略"does not scale for high indexing or search throughput"。它适合低流量索引与测试——测试里写一条立刻查，行为完全确定。

### unpromotable 分片为什么要走 flush

unpromotable 分片没有 translog，无法用 location 判定可见性。主分片在 WAIT_UNTIL 时若本分片不可搜索，改等 flush 事件拿 generation，再向 unpromotable 副本发 `UnpromotableShardRefreshRequest`。IMMEDIATE 时则直接从 `externalRefresh` 的 `RefreshResult.generation` 拿代数发请求。两条路径都绕开 location，改用 generation——这是数据模型差异逼出的分支。

### 策略所有权为什么要转移

`toSingleItemBulkRequest` 把策略从原请求复制到 bulk 请求后，把原请求重置为 NONE。若不清空，unwrap 回单条响应时可能再次触发 refresh——用户只写了一次 `?refresh=wait_for`，不该刷两次。"复制后清空"是策略只被消费一次的保证。

## 关键取舍

本章把请求级策略设计的三组权衡放在一起：吞吐与确定性、等待与触发、默认与显式。它们解释为什么 ES 把可见性选择交给每条请求，而不是索引级写死。

### 吞吐 vs 确定性

NONE 把 refresh 完全交给后台调度，吞吐最高但可见性不确定；IMMEDIATE 用每次强制刷新换取写后必可搜，代价是段数量与合并压力。WAIT_UNTIL 居中：不等的写不阻塞，需要可见的写只等到下一次 refresh，不额外产生段（除非槽位耗尽）。用户按业务对"写完立刻查"的需求选择，而不是由索引配置一刀切。

### 等待可见 vs 触发刷新

WAIT_UNTIL 与 IMMEDIATE 的根本差别不是"等多久"，而是"谁负责让数据可见"：前者等自然发生的 refresh，后者主动制造一次 refresh。这决定了前者可与高吞吐共存、后者不可扩展。理解这一点，就不会把 `wait_for` 当成"慢一点的 true"——它在系统层面是完全不同的路径。

### 默认 NONE vs 显式策略

默认 NONE 保证不指定参数时写入路径最快；需要可见性的场景必须显式声明。这个默认值把成本放在需要的人身上，而不是让所有用户为少数场景付费。

### 主分片与副本的策略一致性

主副分片收到同一策略，但副本侧 IMMEDIATE 不处理 unpromotable 分片——因为 unpromotable 只在主分片的复制组视图里可见。策略相同、执行细节不同，是分片角色差异而非策略语义差异。

## 边界与常见误解

**误解一：以为 `?refresh=false` 会报错。** 不会。`parse("false")` 映射到 NONE，这是 URL 参数与枚举值之间的兼容映射。

**误解二：以为 `?refresh` 等价于 `?refresh=wait_for`。** 错。空串映射到 IMMEDIATE，会强制刷新；`wait_for` 才是等待。

**误解三：以为 NONE 不写 translog。** NONE 只跳过 refresh 等待；translog 写入与 durability 照旧，REQUEST 模式仍会在响应前 fsync。

**误解四：以为 WAIT_UNTIL 返回意味着刚发生了一次 refresh。** 不是。若位置已被覆盖就同步返回；`forced_refresh` 只在槽位耗尽被迫强刷时才为 true。

**误解五：以为 IMMEDIATE 一定能立刻搜到所有分片。** 主分片强刷后还要处理 unpromotable 分片——`sendUnpromotableRequests` 失败会让写请求失败，而不是静默返回成功。

**误解六：以为策略只影响主分片。** `PostWriteRefresh.refreshReplicaShard` 让副本按同一策略执行，IMMEDIATE 下副本也会 externalRefresh。

**误解七：以为单条写转 bulk 会刷新两次。** `toSingleItemBulkRequest` 把原请求策略重置为 NONE，策略所有权只转移一次。

**误解八：以为 `forced_refresh` 字段表示"数据已可见"。** 它只表示"被强制刷新过"；NONE/普通 WAIT_UNTIL 下数据同样可能已可见，但字段不输出。

**误解九：以为 refresh 策略与 `waitForActiveShards` 是同一件事。** 前者管可见性，后者管写入需要几个活跃分片确认——两个独立旋钮。

**误解十：以为 WAIT_UNTIL 永不失败。** refresh 失败经 `refreshFailure` 回调让写失败；引擎关闭时监听器也会失败——等待不是无条件的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/action/support/WriteRequest.java` | `RefreshPolicy` / `parse` / `NONE` / `WAIT_UNTIL` / `IMMEDIATE` | 三值枚举、字符串映射与 wire 编解码 |
| `server/src/main/java/org/elasticsearch/action/support/replication/PostWriteRefresh.java` | `refreshShard` / `refreshReplicaShard` / `waitUntil` / `immediate` | 三策略的分流执行与 unpromotable 处理 |
| `server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java` | `AsyncAfterWriteAction` / `needsRefreshAction` / `RespondingWriteResult` | 待办计数、forcedRefresh 回传与失败汇聚 |
| `server/src/main/java/org/elasticsearch/action/bulk/BulkShardRequest.java` | `getRefreshPolicy` / `toString` | 策略下沉到分片请求与诊断串 |
| `server/src/main/java/org/elasticsearch/action/DocWriteResponse.java` | `forcedRefresh` / `setForcedRefresh` / `innerToXContent` | 强制刷新标志的序列化与输出 |
| `server/src/main/java/org/elasticsearch/action/bulk/TransportSingleItemBulkWriteAction.java` | `toSingleItemBulkRequest` | 策略从单条写到 bulk 的转移与清空 |
| `server/src/main/java/org/elasticsearch/action/support/replication/ReplicatedWriteRequest.java` | `refreshPolicy` / `getRefreshPolicy` | 请求侧策略字段与默认值 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`WriteRequest.RefreshPolicy`、`PostWriteRefresh`、`DocWriteResponse` 的源码出处。
- [Elasticsearch refresh 参数文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-refresh.html)：三种 refresh 参数值的官方说明。
- [Elasticsearch bulk API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-bulk.html)：bulk 请求上 refresh 参数的使用方式。

## 与主核 / AI 的关系

主核的事务提交天然同步可见，不需要请求级的可见性策略。RefreshPolicy 提供一个"把一致性强度下放给调用方"的样本，五条可迁移经验：

1. **把一致性强度做成请求参数。** 同一个系统，批量导入与关键写入可以选择不同的可见性语义，互不牺牲。
2. **等待与触发是两种动作。** `wait_for` 等自然事件、`true` 主动制造事件——不要把它们当成"快慢两档"。
3. **默认 fastest、显式才付费。** 默认 NONE 让不关心可见性的写入不付 refresh 成本。
4. **内部决策要对调用方可观测。** `forced_refresh` 字段让用户知道系统是否因为限流而额外做了工作。
5. **策略在链路上只消费一次。** 单条写转 bulk 时"复制后清空"，避免同一意图被应用两次。
