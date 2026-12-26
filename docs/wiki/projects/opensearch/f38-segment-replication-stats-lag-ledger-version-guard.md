---
project: opensearch
feature: segment-replication-stats-lag-ledger-version-guard
title: "段复制的滞后账本：只统计主分片、拒绝数用并发映射累加、时间字段被格式化成可读串，而版本号决定字段写不写"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/SegmentReplicationStatsTracker.java
    symbols: [indicesService, rejectionCount, SegmentReplicationStatsTracker, getTotalRejectionStats, getRejectionCount, getStats, incrementRejectionCount, getStatsForShard]
  - path: server/src/main/java/org/opensearch/index/SegmentReplicationStats.java
    symbols: [shardStats, SegmentReplicationStats, getShardStats, toXContent, writeTo]
  - path: server/src/main/java/org/opensearch/index/SegmentReplicationPerGroupStats.java
    symbols: [shardId, replicaStats, rejectedRequestCount, SegmentReplicationPerGroupStats, getReplicaStats, getRejectedRequestCount, getShardId, toXContent]
  - path: server/src/main/java/org/opensearch/index/SegmentReplicationShardStats.java
    symbols: [allocationId, checkpointsBehindCount, bytesBehindCount, currentReplicationTimeMillis, lastCompletedReplicationTimeMillis, currentReplicationLagMillis, currentReplicationState, getAllocationId, getCheckpointsBehindCount, getBytesBehindCount, getCurrentReplicationTimeMillis, getCurrentReplicationLagMillis, getLastCompletedReplicationTimeMillis, setCurrentReplicationState, getCurrentReplicationState, toXContent, writeTo, toString]
  - path: server/src/main/java/org/opensearch/index/SegmentReplicationRejectionStats.java
    symbols: [totalRejectionCount, SegmentReplicationRejectionStats, getTotalRejectionCount, toXContent, writeTo, toString]
---

# 段复制的滞后账本：只统计主分片、拒绝数用并发映射累加、时间字段被格式化成可读串，而版本号决定字段写不写

## 先讲个场景

段复制（segment replication）里，主分片写完一段就把它复制给副本。运维最关心两个数：**副本落后多少个提交点、落后多少字节**，以及**因为背压被拒绝了多少次复制请求**。这些数要能在 API 上看到，也要能在节点之间传输。

这件事听起来只是「攒几个计数器」，实际有四个必须回答的问题：统计范围是什么（所有分片还是只有主分片）、累加要不要并发安全（多个副本线程同时推进）、输出时数字长什么样（裸字节数还是 `12.4mb`）、以及**新旧版本节点通信时字段写不写**。这份代码对四个问题各给了一个明确答案。


还有一个不易察觉的约束：这些数要在**混合版本**的节点之间传。新节点加了一个字段、老节点不认识，若不加保护，一次滚动升级就会让统计接口整体失败。于是序列化层必须回答「这条消息按哪个版本编」。
## 一句话职责

`SegmentReplicationStatsTracker` 遍历所有索引与分片、只挑「启用了段复制且是主分片」的那些，为每个这样的分片算出一份 `SegmentReplicationPerGroupStats`（含该分片的副本集合与拒绝数）；`SegmentReplicationStats` 是「分片 id → 每分片统计」的映射及其序列化；`SegmentReplicationShardStats` 是单个副本的六个滞后指标；`SegmentReplicationRejectionStats` 是全局拒绝总数，且**其序列化受版本号保护**。

## 机制是什么

### 统计范围写在一条 `if` 里

`getStats()` 的双层循环里，唯一决定「统计谁」的条件是：

```
if (indexShard.indexSettings().isSegRepEnabledOrRemoteNode() && indexShard.routingEntry().primary()) {
    stats.putIfAbsent(indexShard.shardId(), getStatsForShard(indexShard));
}
```

两个条件同时成立才算：**启用了段复制（或远端节点模式）**、**是主分片**。第二个条件不是优化而是语义——副本的「滞后」对它自己没有意义，滞后是「我从主分片落后多少」，只有主分片有副本可数。

`isSegRepEnabledOrRemoteNode()` 这个名字把两种情况合在一起：段复制开启，或者这个分片的主数据在远端存储里。**「或远端节点」这一支**意味着即使本地没开段复制，只要主数据在远端，这个分片也要统计——因为远端模式下副本仍需追主分片。

`putIfAbsent` 而不是 `put`：分片 id 在同一轮遍历里理论上不重复，但用 `putIfAbsent` 让「重复也不会覆盖已有统计」这条不变式显式写在代码里。

<figure class="wiki-viz" data-viz="os-f38-segrep-scope-gate" data-kind="flow-chart" data-title="从所有分片里筛出「段复制的主分片」"></figure>

### 拒绝数是「并发映射 + 原子整数」，并且允许缺失

`incrementRejectionCount(shardId)` 用 `rejectionCount.compute(shardId, (k, v) -> { if (v == null) return new AtomicInteger(1); else { v.incrementAndGet(); return v; } })`。

这里有两层并发设施：外层是 `ConcurrentCollections.newConcurrentMap()`（并发映射，`compute` 本身是原子的），内层是每个分片一个 `AtomicInteger`。**外层保证「建条目」这件事只发生一次，内层保证「加一」不需要再回外层**。若只用映射而不加原子整数，每次加一都要走一次 `compute`，代价明显更高。

`getStatsForShard` 读这个数时用的是 `Optional.ofNullable(rejectionCount.get(shardId)).map(AtomicInteger::get).orElse(0)`——**从来没被拒绝过的分片读出来是 0，而不是「缺失」**。这个 `orElse(0)` 让「没拒绝」与「拒绝 0 次」在输出上不可区分，也避免了在输出里塞一个 `null`。

`getTotalRejectionStats()` 则是把整张映射的所有 `AtomicInteger` 求和，包成一个全局对象。注意它**没有经过同样的 `Optional` 保护**——空映射求和为 0，是自然结果。

<figure class="wiki-viz" data-viz="os-f38-segrep-rejection-fold" data-kind="layer-graph" data-title="两层并发设施与求和出口"></figure>


四个问题里最不显眼但最容易出错的是最后那个：**版本号决定字段写不写**。它不像前三个那样有直观的语义，却决定了滚动升级期间统计接口会不会整体报错。

三个统计类的 `toXContent` 都遵循同一条写法：**先给一个具名外层对象，再按结构逐层展开**。于是 API 的响应形状与内存里的四层结构一一对应，不需要额外的扁平化或键名映射逻辑。
## 数据结构长什么样

### 四层结构，从上到下越来越细

| 层次 | 类型 | 内容 |
|---|---|---|
| 全局 | `SegmentReplicationRejectionStats` | 一个 `long` 总数 |
| 全部索引 | `SegmentReplicationStats` | `Map<ShardId, SegmentReplicationPerGroupStats>` |
| 单个分片 | `SegmentReplicationPerGroupStats` | `shardId`、副本集合、拒绝数 |
| 单个副本 | `SegmentReplicationShardStats` | 分配 id、六个滞后数值、一个可选状态 |

`SegmentReplicationShardStats` 的六个数值是：`checkpointsBehindCount`（落后提交点数）、`bytesBehindCount`（落后字节数）、`currentReplicationTimeMillis`（当前这次复制的耗时）、`lastCompletedReplicationTimeMillis`（上一次完成复制的耗时）、`currentReplicationLagMillis`（当前滞后）、以及一个 `allocationId` 字符串。

其中三个时间是毫秒长整数，但在 `toXContent` 里全部被包成 `new TimeValue(...)`——**输出的是可读时长，不是裸数字**。而 `bytesBehindCount` 被包成 `new ByteSizeValue(...).toString()`——输出的是 `"12.4mb"` 这类字符串，不是字节数。

**输入用数值、输出用字符串，这是同一份数据的两副面孔。** `writeTo` 写的是 `writeVLong` 的六个数值——节点之间传输用紧凑形式。

`currentReplicationState` 是**唯一可变的字段**（有 `setCurrentReplicationState`），其余六个都是构造时定的。它被标 `@Nullable`，且 `toXContent` 里用 `if (currentReplicationState != null)` 保护——不存在的状态不会输出一个空对象。

<figure class="wiki-viz" data-viz="os-f38-segrep-four-levels" data-kind="matrix-grid" data-title="四层结构与六个数值的三个时间一个字节数"></figure>


### 为什么单分片统计要再拆一层

`SegmentReplicationPerGroupStats` 与 `SegmentReplicationShardStats` 只差一层，但职责不同：前者是**一个分片的账本封面**（谁、多少副本、拒绝了多少），后者是**一个副本的账本内页**（落后多少、上次复制多久）。把拒绝数放在分片层而不是副本层，是因为拒绝发生在「主分片推给副本」这个动作上，粒度天然是分片级。

`SegmentReplicationStats` 又包一层，是因为 API 的输出以分片为键——它需要把「分片 id → 分片账本」的映射作为一个整体序列化。三层的键分别是：分片 id、副本分配 id，以及最外层没有键。

`SegmentReplicationStats` 的 `toXContent` 有个细节：它先 `startObject("segment_replication")`，然后**为每个分片再开一个对象，键是 `entry.getKey().toString()`**——即分片 id 的文本形式。于是输出的形状是「一个外层对象 + 若干以分片 id 为名的内层对象」。这条写法让「一个统计接口同时覆盖多个分片」成为可能，代价是分片 id 的字符串形式成了 API 的一部分。

`SegmentReplicationPerGroupStats` 的构造有两个入口：一个接受三个字段（分片 id、副本集合、拒绝数），一个接受 `StreamInput` 并从中读出同样的三项。**两个入口必须读出同一组字段**，否则节点间传输与本地构造会不一致——`readSet(SegmentReplicationShardStats::new)` 与 `readVLong()` 的顺序就是构造参数顺序。

`SegmentReplicationShardStats.toString()` 把七个字段全部写出来，包括那个可空的 `currentReplicationState`——它在日志里会打印成 `null`。**日志不省略空值、API 省略空值**，这是两处输出形态的又一处差别。
## 怎么实现的

### 版本号决定字段写不写

`SegmentReplicationRejectionStats` 的读写两端各有一个版本判断：

- `read`：`if (in.getVersion().onOrAfter(Version.V_2_12_0)) this.totalRejectionCount = in.readVLong();`
- `write`：`if (out.getVersion().onOrAfter(Version.V_2_12_0)) out.writeVLong(totalRejectionCount);`

于是与 2.12.0 之前的节点通信时，**这个字段既不写也不读**，`totalRejectionCount` 保持字段默认值（`long` 的 0）。

这条保护的必要性在于：如果只有读端有版本判断而写端没有，老节点会收到一个它不认识的字段并因此反序列化失败；如果只有写端有而读端没有，新节点读老消息会越界。**两端成对出现才成立**。

同一个文件里 `toString()` 输出的是 `"SegmentReplicationRejectionStats{ totalRejectedRequestCount=" + totalRejectionCount + '}'`——**键名与 `toXContent` 里的 `total_rejected_requests` 不同**。日志与 API 用的是两套名字，这是排查时容易对不上的地方。

<figure class="wiki-viz" data-viz="os-f38-segrep-version-guard" data-kind="state-diff" data-title="版本判断在读端与写端成对出现"></figure>

### 三个统计类的序列化都不带版本判断

对比之下，`SegmentReplicationStats`、`SegmentReplicationPerGroupStats`、`SegmentReplicationShardStats` 的 `writeTo` 都**直接写**，没有任何版本判断：分片 id、副本集合、六个 `VLong`、拒绝数。

这条差别说明**只有后加的那个全局计数器需要兼容保护**，其余字段在引入时就已存在。`SegmentReplicationPerGroupStats` 里 `rejectedRequestCount` 读的是 `readVLong()`、`SegmentReplicationStats` 里写的是 `writeInt(shardStats.size())` 然后逐条写——**集合长度用 `writeInt`，计数值用 `writeVLong`**，这是 OpenSearch 序列化的常规选择（长度是有界的小整数、计数可能很大）。

## 一次操作里数据怎么变

设集群里有两个索引、各一个主分片与一个副本，两个主分片都启用了段复制。

第一次刷新统计：`getStats()` 遍历 `indicesService`，两个索引里各有主分片与副本各一个。对主分片，`isSegRepEnabledOrRemoteNode()` 为真且 `primary()` 为真，进入 `getStatsForShard`：`new SegmentReplicationPerGroupStats(shardId, indexShard.getReplicationStatsForTrackedReplicas(), Optional...orElse(0))`。副本分片被两个条件的第二个挡掉。结果是映射里两条记录。

若某个主分片从未被拒绝：`rejectionCount.get(shardId)` 为 `null`，`orElse(0)` 给出 0，输出里 `rejected_requests` 是 0，而不是缺字段。**这与「拒绝过一次后又恢复」的分片在输出上只差数值**。

一次拒绝发生：`incrementRejectionCount(shardId)` 走到 `compute`，条目不存在就建一个 `AtomicInteger(1)`；第二次拒绝时条目存在，走 `v.incrementAndGet()` 并返回同一个实例。**第二次之后不再有对象分配**。

再刷新一次统计：同一个分片读出 `AtomicInteger` 的当前值 2，`toXContent` 输出 `rejected_requests: 2`。

再看时间字段的输出：`currentReplicationLagMillis = 1500` 在 `toXContent` 里变成 `new TimeValue(1500)` 的字符串形式（比如 `"1.5s"`）；而 `writeTo` 里仍是 `writeVLong(1500)`。**运维看到的与节点间传的不是同一个形态**。

最后看在集群里存在 2.11.0 节点时的情形：新节点向它发的统计消息里，`writeTo` 因为 `out.getVersion()` 是 2.11.0 而跳过 `totalRejectionCount`；2.11.0 节点读这条消息时 `onOrAfter(V_2_12_0)` 为假，也跳过读取。两边对消息长度的理解一致，通信正常，**只是老节点看不到这个数**。


第七个场景是总拒绝数的求和：`getTotalRejectionStats()` 把映射里所有 `AtomicInteger` 的 `get()` 求和再包成一个对象。它**不遍历分片**，只遍历被拒绝过的分片——于是「从未拒绝」的那些分片根本不参与这个求和，结果仍是正确的（加 0 等于不加）。

第八个场景是「副本集合为空」：主分片刚创建、副本还没分配时，`getReplicationStatsForTrackedReplicas()` 返回空集合，`SegmentReplicationPerGroupStats` 里 `replicaStats` 为空，`toXContent` 输出的 `replicas` 是一个空数组。**这与「没有副本」是一致的表达**，而不是输出 `null`。

第九个场景是「落后清零」：副本追上主分片后，`checkpointsBehindCount` 与 `bytesBehindCount` 归零，但 `lastCompletedReplicationTimeMillis` 保留上一次复制的耗时——**它是历史值而不是当前值**。注释对此说得很明确：「类似复制滞后，但不包含主分片把数据传到远端存储的时间」。
## 关键取舍

- **只统计主分片。** 「滞后」对副本自身无意义；代价是副本侧的复制进度只能从主分片角度观察。
- **两层并发设施（映射 + 原子整数）。** 建条目只发生一次、加一不回外层；代价是每个分片多持有一个小对象。
- **拒绝数缺失读作 0。** 输出里不出现 `null`；代价是无法区分「从未拒绝」与「拒绝 0 次」。
- **输出用可读字符串、传输用裸数值。** 两处各取所需；代价是同一字段在两种形态间没有共同的名字（`current_replication_lag` 与传输里的位置对应关系靠字段顺序）。
- **版本判断成对出现在读写两端。** 与老节点兼容；代价是这段逻辑必须在两个地方同步演进。


这五条取舍合起来说明一件事：这份代码的复杂度不在「算」，而在「范围」与「兼容」。滞后数本身只是几个减法，真正需要判断的是统计谁、怎么累加、输出什么形态、以及在不同版本间说同一句话。
## 边界与常见误解

- **副本分片不进统计。** 条件里的 `primary()` 是语义要求，不是优化。
- **`isSegRepEnabledOrRemoteNode()` 的名字包含两种情况。** 段复制开启，或主数据在远端。
- **拒绝数的 `toString` 与 `toXContent` 用不同键名。** 日志里是 `totalRejectedRequestCount`，API 里是 `total_rejected_requests`。
- **只有全局计数器带版本保护。** 其余统计字段的 `writeTo` 没有版本判断。
- **`currentReplicationState` 是唯一可用 setter 改的字段，且可为 `null`。** 其余六个数值构造后不变。

- **总拒绝数只遍历被拒绝过的分片。** 未被拒绝的分片不进这个求和，结果不变但代价更低。
- **三层共四个键：分片 id、副本分配 id、以及各层自己的字段名。** 最外层没有键，因为它本身就是一个映射。
- **分片 id 的文本形式是 API 的一部分。** `toXContent` 用它作内层对象的键。
- **构造与读取必须同序。** 三个字段的构造入口与 `StreamInput` 入口要读出同一组东西，顺序由 `readSet`/`readVLong` 落地。
- **`replicas` 为空数组而不是 `null`。** 副本尚未分配时就输出空数组。
- **`toString` 会打印 `null` 状态，`toXContent` 不会。** 两处对空值的处理不同。
- **上一次复制的耗时是历史值。** 副本追上后它不清零，与当前滞后不是一回事。
## 源码落点

- [轨迹器与筛选条件](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/SegmentReplicationStatsTracker.java#L25-L76)：`indicesService` 与 `rejectionCount` 两个字段、`getStats` 的双层循环与那一条 `if`、`incrementRejectionCount` 的 `compute`、`getStatsForShard` 的 `orElse(0)`。
- [全局拒绝统计与版本保护](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/SegmentReplicationRejectionStats.java#L20-L60)：两个版本判断成对、`toXContent` 的 `total_rejected_requests` 与 `toString` 的不同键名。
- [全部索引的映射与其序列化](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/SegmentReplicationStats.java#L25-L65)：`writeInt(shardStats.size())` 后逐条写、`toXContent` 每分片一个对象。
- [单分片统计的读端](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/SegmentReplicationPerGroupStats.java#L30-L60)：`readSet` 与 `readVLong`、`toXContent` 的 `rejected_requests` 与 `replicas` 数组。
- [单副本统计的六个数值与输出形态](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/SegmentReplicationShardStats.java#L60-L160)：六个 `readVLong`、`TimeValue` 与 `ByteSizeValue` 的格式化、`currentReplicationState` 的 `@Nullable` 与条件输出。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/index/` 下的五个统计类，本页所有符号的出处。
- [OpenSearch 段复制文档](https://opensearch.org/docs/latest/tuning-your-cluster/replication-plugin/)：本页只用它确认「段复制下副本追上主分片的方式与滞后这一概念」的背景。

## 与主核 / AI 的关系

这是「把一个运维指标从采集到输出走通」的完整链条：范围由一条 `if` 决定、累加由两层并发设施承担、输出在两种形态间切换、兼容性由成对的版本判断保证。需要记住的三条边界是——只有主分片进统计、拒绝数缺失读作 0（因而「没拒绝」与「拒绝 0 次」不可区分）、以及 `toString` 与 `toXContent` 的键名不同。把最后这条忽略，会在核对日志与 API 时误以为两个数是不同的东西。
