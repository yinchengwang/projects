---
project: elasticsearch
feature: translog-replication
title: Translog 与复制：主分片先落日志再转发，副本各自写自己的日志
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java
    symbols: [TransportWriteAction, WritePrimaryResult, WriteReplicaResult, syncOperationResultOrThrow, locationToSync, AsyncAfterWriteAction]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/ReplicationOperation.java
    symbols: [ReplicationOperation, handlePrimaryResult, onPrimaryOperationComplete, updateCheckPoints, ReplicaResponse]
  - path: server/src/main/java/org/elasticsearch/action/support/replication/TransportReplicationAction.java
    symbols: [TransportReplicationAction, PrimaryShardReference, AsyncReplicaAction, shardOperationOnReplica, ReplicaResponse]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, applyIndexOperationOnReplica, syncAfterWrite, getTranslogDurability]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, asyncEnsureTranslogSynced, syncTranslog, Origin]
---

# Translog 与复制：主分片先落日志再转发，副本各自写自己的日志

## 先讲个场景

用户向一个有三副本的索引写一条文档。协调节点把请求路由到主分片，主分片写入成功后，用户就收到"成功"的响应——但此时另外两个副本可能还没写。过一会儿其中一台副本机器宕机，重启后它要靠自己的 translog 追上主分片；再过一会儿主分片也挂了，某个副本被提升为新主，它同样靠自己的 translog 恢复未固化的操作。这里有个关键问题：副本到底从哪里拿到数据、又靠什么保证崩溃后能恢复到一致状态？

答案在 translog 与复制的配合里：主分片写完自己的 translog 后，把操作转发给每个副本；副本不是直接复制主分片的文件，而是**把操作当作一次独立的写，各自写进自己的 translog**。于是每个分片都持有一份完整的日志，恢复时各自重放各自的，互不依赖。这套设计把"分布式一致性"与"本地持久化"解耦：复制协议负责让每个副本都收到同样的操作序列，translog 负责让每个副本在本地 Crash 后能重放。理解这条链路，就理解了 ES 为什么能在部分副本失败时仍然不丢数据，也理解了"写入成功"这个响应到底保证到了哪一步。

这一页把主副分片写日志的时序、两侧写入的时间差、以及副本确认状态与写入结果的关系逐一拆开。

<figure class="wiki-viz" data-viz="es-repl-write-sequence" data-kind="sequence-diagram" data-title="主副分片写 translog 的时序"></figure>

## 一句话职责

Translog 与复制的配合是：主分片先在自己的 translog 记下操作，再把同一操作转发给副本，副本各自写自己的 translog 并按 durability 设置落地，主分片只在收到足够副本确认后返回响应。

## 机制是什么

### 复制的单位是操作，不是日志文件

ES 的复制不是把主分片的 translog 文件字节复制到副本，而是把逻辑操作（index/delete）发给副本，副本在自己的分片上重新执行一次。`TransportReplicationAction.shardOperationOnReplica` 是副本侧入口，它调用 `IndexShard.applyIndexOperationOnReplica`，后者以 `Engine.Operation.Origin.REPLICA` 调 `applyIndexOperation`——与主分片写入走的是同一个 engine 路径。因此副本的 translog 是"自己写出来的"，不是"拷过来的"。好处是副本能独立做版本检查、seqno 去重、映射解析；代价是同一个操作要在每个分片上各写一次日志，写放大随副本数线性增长。

### 主分片先完成才发副本

`ReplicationOperation.handlePrimaryResult` 的顺序有严格语义：主分片 `primary.perform` 完成后才进入这个方法。它先取 `primary.computedGlobalCheckpoint()`，注释解释必须在取 replication group 之前采样 global checkpoint——否则 global checkpoint 可能基于副本组的子集，推进得比这组副本允许的水平更高，导致某些分片学到高于自己 local checkpoint 的 global checkpoint。然后取 `primary.getReplicationGroup()`，注释说必须在主分片写成功后取，以兑现恢复语义：恢复开始后写到主分片的操作也要被复制到恢复目标，用旧组会漏掉。这两条顺序约束说明"主分片先落日志"不是性能选择，而是正确性前提。

### 每个 location 是一条可同步的日志位置

主分片写入结果 `Engine.Result` 带 `getTranslogLocation()`，`syncOperationResultOrThrow` 把它转成要同步的 `Translog.Location`：若结果有失败（断言是 `MapperParsingException`）就抛出，否则 `locationToSync(currentLocation, next, false)` 推进位置。`locationToSync` 的注释把 translog 比作磁带——用户视角只有最高 location 需要 fsync，就能同步之前所有位置，即使它们跨了不同文件；跨文件轮转时旧文件在关闭时已按需 fsync。`assertLocation` 断言位置单调递增（batch 允许相等），把"日志只前进"变成运行时检查。

### durability 决定响应前等到哪一步

`AsyncAfterWriteAction` 封装写后动作：refresh 等待与 translog sync 等待。构造时 `sync = indexShard.getTranslogDurability() == Translog.Durability.REQUEST && location != null`——只有 REQUEST 模式才把 sync 计入 `pendingOps`。`run()` 先调 `indexShard.afterWriteOperation()`（触发轮转/flush 检查），再 `maybeFinish()`；若要 sync，`indexShard.syncAfterWrite(location, listener)` 经 `getEngine().asyncEnsureTranslogSynced(location, listener)` 把位置放进 `translogSyncProcessor` 异步等待。所有 pending 完成后才回调响应。这就是 durability 的关键：REQUEST 模式响应前必须等到该 location 落盘，ASYNC 模式不等待——吞吐更高但崩溃窗口更大。

### 副本响应携带两个检查点

`TransportReplicationAction` 的副本侧在 `shardOperationOnReplica` 完成后构造 `ReplicaResponse(replica.getLocalCheckpoint(), replica.getLastSyncedGlobalCheckpoint())`。这两个数字是副本"写到哪"与"全组已确认到哪"的证明。主分片收到后，`ReplicationOperation.updateCheckPoints` 用响应的 localCheckpoint 与 globalCheckpoint 更新复制跟踪器——副本确认不只是"成功了"的布尔值，而是带着进度坐标。`ReplicaResponse` 构造器还断言 `localCheckpoint != UNASSIGNED_SEQ_NO`，保证响应里的检查点是有效值。

### 副本失败要让分片退出或标记陈旧

`WriteActionReplicasProxy` 处理副本失败：`failShardIfNeeded` 对非"分片不可用"的异常记警告并调 `shardStateAction.remoteShardFailed`，`markShardCopyAsStaleIfNeeded` 把副本标记为 stale。这是复制协议对"副本写的日志不可信"的处理——与其留下一个写失败的副本继续服务，不如让它退出，由集群重新分配并从主分片恢复。`ReplicationOperation` 的 `replicationListener.onFailure` 把副本失败记入 `shardReplicaFailures` 并触发这些代理动作。

### waitForActiveShards 决定至少要几个副本确认

`ReplicationRequest.waitForActiveShards` 默认 `ActiveShardCount.DEFAULT`（只需主分片一个），可设 `ALL` 或具体数字。`ReplicationOperation.checkActiveShardCount` 在发操作前检查活跃分片数是否够，不够就抛 `UnavailableShardsException`。这个设置决定"写入成功"要求的确认范围：默认只要主分片写好自己的 translog 就算成功，副本是异步追赶的；设成 ALL 则必须所有副本都活跃。这是可用性与耐久性之间由用户显式选择的旋钮。

<figure class="wiki-viz" data-viz="es-repl-write-gantt" data-kind="timeline-gantt" data-title="主副分片日志写入的时间差"></figure>

## 数据结构长什么样

这一节把参与复制的各个数据载体摊开：主分片结果、日志位置、副本请求与响应、以及写后动作的待办计数。它们共同回答"哪条操作写到了哪个分片的哪个位置、谁在等谁"。

### 主分片结果 WritePrimaryResult

`TransportWriteAction.WritePrimaryResult` 继承 `PrimaryResult<ReplicaRequest, Response>`，除 `replicaRequest` 与 `finalResponse` 外，还带 `location`（`Translog.Location`）、`primary`（`IndexShard`）、`logger` 与 `postWriteRefresh`。`replicaRequest` 就是要转发给副本的操作——主分片写完后把它交给复制框架。`location` 是主分片 translog 中的落点，供后续 sync 等待与 refresh 定位。构造器断言 `finalResponse` 非空（"response is required"），保证主分片结果总是带一个可返回的响应。`runPostReplicationActions` 在复制完成后才跑，把可能耗时的 refresh 等待与复制并行起来——注释明确说"we wait for the refresh in parallel on the primary and on the replica"。

### 副本结果 WriteReplicaResult

`WriteReplicaResult` 继承 `ReplicaResult`，带 `location`、`request`、`replica`（`IndexShard`）与 `logger`。构造时把操作失败 `operationFailure` 交给父类。它与主结果对称：都持有 location 与 shard，但副本结果不需要再转发操作。`runPostReplicaActions` 处理副本侧写后动作（如 refresh），完成后由 `AsyncReplicaAction` 用副本的 local checkpoint 与 global checkpoint 组装 `ReplicaResponse`。主副两条路径共用同一套写后抽象，是"副本即独立写"这一设计在代码结构上的体现。

### Translog.Location 的三元组

`Translog.Location` 包含代号、位置与大小，实现 `Comparable`，`compareTo` 按代号与位置排序（注释指出 `compareTo` 不看 size 而 `equals` 看）。`getLastWriteLocation()` 用 `position = current - 1, size = Integer.MAX_VALUE` 构造一个"排在上次写之后、下次写之前"的位置。跨文件轮转后代号递增，location 的大小关系仍成立——这正是 `locationToSync` 能把 translog 当"一条磁带"处理的基础：只需同步最高 location，之前的（哪怕在旧文件里）自然被覆盖。`AsyncAfterWriteAction` 用 `Translog.Location.EMPTY` 表示"不需要同步具体位置"的场景（如只同步 global checkpoint）。

### ReplicaResponse 的双检查点

`TransportReplicationAction.ReplicaResponse` 继承 `ActionResponse` 并实现 `ReplicationOperation.ReplicaResponse`，字段是 `localCheckpoint` 与 `globalCheckpoint`，用 `writeZLong` 序列化。构造器断言 localCheckpoint 非 `UNASSIGNED_SEQ_NO`。`ReplicationOperation` 侧通过 `response::localCheckpoint` 与 `response::globalCheckpoint` 取这两个值交给 `updateCheckPoints`。前者告诉主分片"这个副本已经处理到哪条操作"，后者告诉"这个副本知道全组已确认到哪条"。两者一起让主分片能精确维护每个副本的进度，而不是只知道"成功/失败"。

### AsyncAfterWriteAction 的待办计数

`AsyncAfterWriteAction` 用 `AtomicInteger pendingOps` 从 1 起算：需要 refresh 加一，需要 sync 加一（最多 3）。`AtomicBoolean refreshed` 与两个 `AtomicReference<Exception>`（refreshFailure、syncFailure）收集异步结果。`maybeFinish` 每次递减，减到 0 时若有 syncFailure 就失败回调，否则若有 refreshFailure 就失败回调，否则成功。用原子计数而非锁，是因为 refresh 与 sync 在不同线程池上完成——这与轮转用 `AtomicBoolean` 是同一类"跨线程生命周期"问题。断言 `pendingOps` 在 0..3 之间，把并发状态机收在小范围内。

### 复制组与活跃分片计数

`ReplicationGroup` 由 `primary.getReplicationGroup()` 在主分片写后取得，包含路由表。`ActiveShardCount` 是请求字段，`DEFAULT` = 1、`ALL` = 全部、`from(int)` = 自定义；`checkActiveShardCount` 用 `enoughShardsActive(shardRoutingTable)` 判断。这两个结构一个描述"发给谁"，一个描述"至少要几个活着"，合起来决定了写操作的复制范围。注意 `ReplicationGroup` 必须在主分片写后采样，否则恢复目标可能漏掉操作——这是数据结构采样时机的正确性约束。

<figure class="wiki-viz" data-viz="es-repl-ack-matrix" data-kind="matrix-grid" data-title="副本确认状态与写入结果的矩阵"></figure>

## 怎么实现的

### 第一步：主分片执行写并生成结果

`PrimaryShardReference.perform` 在持有 permit 的前提下调 `shardOperationOnPrimary(request, indexShard, listener)`。以写操作为例，`TransportWriteAction` 的实现让主分片把操作写进 engine——`InternalEngine` 先 `translog.add` 记下操作（带 seqno 与 primary term），再写 Lucene。`syncOperationResultOrThrow` 检查结果：失败（mapper 解析异常）就抛，成功就取 translog location 并 `locationToSync` 推进。主分片结果 `WritePrimaryResult` 带上 `replicaRequest` 与 `location`，交给复制框架。

### 第二步：主分片完成后采样检查点与复制组

`ReplicationOperation.handlePrimaryResult` 收到主结果后，先取 `computedGlobalCheckpoint()`，再取 `getReplicationGroup()`——两个顺序都带注释说明是正确性需要（避免 global checkpoint 越过副本组、避免漏掉恢复目标）。然后调 `replicasProxy.onPrimaryOperationComplete(replicaRequest, replicationGroup.getRoutingTable(), listener)`，把操作连同路由表交给副本代理分发。这一步把"主分片先写"与"再发副本"的先后钉死。

### 第三步：每个副本独立执行写

副本侧 `AsyncReplicaAction.onResponse` 在拿到分片操作 permit 后调 `shardOperationOnReplica`，最终到 `IndexShard.applyIndexOperationOnReplica`，以 `Origin.REPLICA` 走 engine 写路径。这意味着副本走的是与主分片相同的 translog.add → Lucene 流程，只是 origin 不同——副本不做冲突版本分配（seqno 与 primary term 由主分片指定），但仍做去重、映射解析与本地日志写入。副本写完后 `runPostReplicaActions`，再用 `replica.getLocalCheckpoint()` 与 `replica.getLastSyncedGlobalCheckpoint()` 组装 `ReplicaResponse` 返回。

### 第四步：按 durability 决定同步等待

写后动作由 `AsyncAfterWriteAction.run()` 协调：先 `indexShard.afterWriteOperation()`（触发 flush/轮转检查）并 `maybeFinish()` 递减一个 pending；若 REQUEST durability 且 location 非空，`syncAfterWrite(location, listener)` 把位置交给 `translogSyncProcessor` 异步 fsync，完成后再 `maybeFinish()`；若需要 refresh，`postWriteRefresh.refreshShard` 或 `refreshReplicaShard` 完成后也 `maybeFinish()`。三个 pending 全清才回调响应。REQUEST 模式下响应意味着数据已在本分片 translog 落盘；ASYNC 模式下不等 sync，响应更快但崩溃窗口更大。

### 第五步：主分片汇聚副本确认

`ReplicationOperation` 的 `replicationListener.onResponse` 收到每个副本的 `ReplicaResponse`，`successfulShards` 加一，然后 `updateCheckPoints(shard, response::localCheckpoint, response::globalCheckpoint, ...)` 把副本进度喂给复制跟踪器。副本失败则走 `onFailure`，记入 `shardReplicaFailures` 并调 `replicasProxy.failShardIfNeeded` / `markShardCopyAsStaleIfNeeded`。主分片在所有 pending 完成后，用 `ReplicationResponse.ShardInfo.of(total, successful, failures)` 组装最终响应——用户看到的是"几个分片成功、几个失败"，而不是每个副本的详细日志位置。

### 第六步：活跃分片数不足时提前拒绝

发操作前 `checkActiveShardCount` 检查 `waitForActiveShards`：默认 DEFAULT 只需主分片；设成 ALL 或某数字则要求更多活跃副本，不够就抛 `UnavailableShardsException`（消息含 timeout 与 request）。这个检查让"写入成功"的含义可配置：默认偏向可用性（主分片写好就返回），严格设置偏向耐久性（必须足够副本确认）。副本失败导致活跃数下降后，后续写入可能因这个检查被拒，而不是静默地少写几份。

## 一次操作里数据怎么变

跟踪一条写操作在主副分片两侧的状态变化。

| 步 | 主分片 | 副本 | 关键不变量 |
|---|---|---|---|
| 0 | 接收请求，检查活跃分片数 | — | 不够就抛 UnavailableShards |
| 1 | engine 写 translog + Lucene，得 location | — | location 单调前进 |
| 2 | 组装 WritePrimaryResult(replicaRequest, location) | — | 主分片先完成 |
| 3 | 采样 global checkpoint 与 replication group | 收到 replicaRequest | 顺序是正确性前提 |
| 4 | 发起 syncAfterWrite（REQUEST 模式） | 各自 translog.add + Lucene | 两侧各写各的日志 |
| 5 | 汇副本响应，更新检查点 | 返回 local/global checkpoint | 确认带进度坐标 |
| 6 | REQUEST 模式等 sync 完成后响应 | 完成写后动作 | 响应前本分片已落盘 |

### 为什么副本各自写日志而不是拷文件

拷文件看似更省事，但副本需要在本地做映射解析、版本检查与 seqno 去重——这些只有在"把操作当写来执行"时才能做。`applyIndexOperationOnReplica` 用 `Origin.REPLICA` 走同一条 engine 路径，正是为了让副本享受与主分片相同的校验与日志语义。代价是写放大：N 个副本就把 translog 写 N 遍。ES 接受这个代价，换来的是每个分片独立可恢复——任一副本崩溃后靠自己的日志追平，不必依赖主分片的文件系统状态。

### "写入成功"到底保证到哪一步

默认 `waitForActiveShards=DEFAULT` 且 durability=REQUEST 时，响应意味着：主分片的操作已写进 translog 并 fsync 到 location；副本是否已收到并写入不在响应保证范围内（它们异步追赶）。这是 ES 默认偏向可用性的一致性选择。若用户要求更强保证，可把 `waitForActiveShards` 设为 ALL 并配合 REQUEST durability——此时所有活跃副本都确认写成功才返回。理解这一点，才能正确解读"写入成功"与"立刻读到最新值"之间的差距（后者还受 refresh 影响）。

### 时间差从哪来

主分片写完后才发副本，副本收到后才写，天然存在先后差。此外两侧的 sync 时机不同：主分片在 `AsyncAfterWriteAction` 里等 sync 完成后响应，但主分片并不等副本的 sync——`ReplicationOperation` 只看副本 `ReplicaResponse` 里的检查点，不看副本是否 fsync。因此"主分片已落盘"与"副本已落盘"之间存在一个由网络与各自 IO 决定的窗口。这个窗口正是 ASYNC durability 下数据丢失风险的主要来源，也是 REQUEST durability 下副本侧仍需自己保证落地的原因。

### location 跨文件为何还能单调

轮转会换文件，但 `Translog.Location.compareTo` 先比代号再比位置，新代的位置永远大于旧代。`locationToSync` 因此可以把整个 translog 当一条磁带：只需同步最高 location，之前的（哪怕已轮转到旧文件）自然被覆盖；旧文件在 `closeIntoReader()` 时已按需 fsync。`assertLocation` 断言单调，把"位置不能倒退"变成运行时检查。这套设计让复制层无需感知轮转——它只传递 location，不关心落在哪个文件。

### 副本失败为何要让分片退出

副本写失败意味着它的 translog 可能只写了一半。若让它继续服务，它的日志与其他副本不一致，恢复时会重放出错误状态。`WriteActionReplicasProxy` 选择 `remoteShardFailed` 让它退出，由集群重新分配并从主分片做 peer recovery——用一次完整重建换"绝不带着不一致日志继续"。这与损坏处理里"显式失败优于猜测恢复"是同一原则在复制层的体现。

## 关键取舍

### 操作复制 vs 文件复制

复制逻辑操作而非 translog 文件，让副本能独立做校验与去重；代价是写放大随副本数增长。对检索系统而言，写通常远少于读，这个代价可接受。

### 主分片先完成 vs 并行发副本

选择主分片写完再发副本，是为了正确采样 global checkpoint 与复制组——否则会漏掉恢复目标或让检查点越界。代价是复制链多一段串行延迟，换来的是恢复语义正确。

### REQUEST vs ASYNC durability

REQUEST 在响应前等每分片 fsync， durability 强但延迟高；ASYNC 不等待，吞吐高但有崩溃丢数据窗口。用户按业务对数据安全的容忍度选择。

### 默认一个确认 vs 全部确认

`waitForActiveShards` 默认只需主分片，偏向可用性；设 ALL 偏向一致性。ES 把这个决定交给用户而不是写死，因为不同业务对"写入成功"的要求不同。

## 边界与常见误解

**误解一：以为副本直接复制主分片的 translog 文件。** 不是。副本收到逻辑操作后以 `Origin.REPLICA` 走自己的 engine 路径，各自写自己的 translog。

**误解二：以为"写入成功"意味着所有副本都落盘。** 默认 `waitForActiveShards=DEFAULT` 只需主分片；副本异步追赶，除非显式设 ALL。

**误解三：以为主分片和副本同时收到操作。** 主分片 `perform` 完成后才在 `handlePrimaryResult` 里发副本，顺序由恢复语义决定。

**误解四：以为 ASYNC 模式完全不写 translog。** 操作仍写进 translog，只是响应前不等待 fsync——崩溃窗口更大，不是不写。

**误解五：以为副本响应只是成功/失败布尔值。** `ReplicaResponse` 带 localCheckpoint 与 globalCheckpoint，是带进度坐标的确认。

**误解六：以为 location 跨文件轮转后失效。** `compareTo` 先比代号，location 仍单调；只需同步最高位置，旧文件在轮转关闭时已 fsync。

**误解七：以为副本失败只是记录一下继续。** `WriteActionReplicasProxy` 会 `remoteShardFailed` 或标记 stale，让不一致的副本退出重建。

**误解八：以为 refresh 与 sync 是同一件事。** refresh 管搜索可见性、sync 管 translog 落盘；`AsyncAfterWriteAction` 分别等待两者，任一失败都让写失败。

**误解九：以为主分片等副本 fsync 后才响应。** 主分片只等自己的 sync（REQUEST 模式），副本确认看的是检查点而非 fsync 状态。

**误解十：以为 global checkpoint 可以随时采样。** 必须在取 replication group 之前、主分片写之后采样，否则可能越过副本组允许的水平或漏掉恢复目标。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/action/support/replication/TransportWriteAction.java` | `WritePrimaryResult` / `locationToSync` / `AsyncAfterWriteAction` | 主副结果、location 推进与写后等待 |
| `server/src/main/java/org/elasticsearch/action/support/replication/ReplicationOperation.java` | `handlePrimaryResult` / `updateCheckPoints` | 主分片先完成后转发与确认汇聚 |
| `server/src/main/java/org/elasticsearch/action/support/replication/TransportReplicationAction.java` | `applyIndexOperationOnReplica` / `ReplicaResponse` | 副本独立写与双检查点响应 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `applyIndexOperationOnReplica` / `syncAfterWrite` | 副本以 REPLICA origin 写、按 location 同步 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `asyncEnsureTranslogSynced` / `Origin` | 异步 fsync 与写入来源区分 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TransportWriteAction`、`ReplicationOperation` 与 `IndexShard.applyIndexOperationOnReplica` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：durability 与 fsync 语义的官方说明。
- [Elasticsearch 复制与容错文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/replication.html)：主副本写入与确认的官方说明。

## 与主核 / AI 的关系

主核 WAL 是单节点写前日志，ES 把同样的日志复制到每个分片，形成分布式 durability。五条可迁移经验：

1. **复制操作而非状态文件。** 让每个副本重放同一操作序列、各自落日志，换取独立可恢复性。
2. **先本地持久化再转发。** 主分片写完 translog 才发副本，采样检查点与复制组的顺序是正确性前提。
3. **确认要带进度坐标。** `ReplicaResponse` 的 local/global checkpoint 比布尔成功信息量大得多，让主分片精确跟踪复制进度。
4. **durability 是响应前的等待策略。** REQUEST 等 fsync、ASYNC 不等——把安全与吞吐的选择显式交给用户。
5. **失败副本要退出而非带病服务。** 不一致的日志靠重建解决，与损坏处理同一原则。
