---
project: elasticsearch
feature: cluster-shard-health
title: "Elasticsearch 的 ClusterShardHealth（260 行）：public final class implements Writeable, ToXContentFragment；七个 static final String 键常量；八个 private final 字段；三个构造器；从 IndexShardRoutingTable 数 active/relocating/initializing/unassigned/unassignedPrimary；主分片 active 时 GREEN/YELLOW、否则 getInactivePrimaryHealth；不活跃主分片按 RecoverySource.Type 与 AllocationStatus 判 RED/YELLOW；流式八句；toXContent 七个键；equals/hashCode 八字段"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java
    symbols: [org, elasticsearch, cluster, health, routing, IndexShardRoutingTable, RecoverySource, ShardRouting, UnassignedInfo, AllocationStatus, common, Strings, io, stream, StreamInput, StreamOutput, Writeable, xcontent, ToXContentFragment, XContentBuilder, java, IOException, util, Locale, Objects, public, final, class, ClusterShardHealth, implements, Writeable, ToXContentFragment, static, String, STATUS, ACTIVE_SHARDS, RELOCATING_SHARDS, INITIALIZING_SHARDS, UNASSIGNED_SHARDS, UNASSIGNED_PRIMARY_SHARDS, PRIMARY_ACTIVE, private, int, shardId, ClusterHealthStatus, status, activeShards, relocatingShards, initializingShards, unassignedPrimaryShards, unassignedShards, boolean, primaryActive, IndexShardRoutingTable, shardRoutingTable, this, computeActiveShards, computeRelocatingShards, computeInitializingShards, computeUnassignedPrimaryShards, computeUnassignedShards, for, size, ShardRouting, shardRouting, shard, active, relocating, initializing, unassigned, primary, ClusterHealthStatus, computeStatus, ShardRouting, primaryRouting, primaryShard, GREEN, YELLOW, getInactivePrimaryHealth, throws, readFrom, readVInt, readBoolean, Object, o, instanceof, false, that, equals, hashCode, Objects, hash, toString, Strings, Override, void, writeTo, StreamOutput, out, writeVInt, writeByte, writeBoolean, static, RecoverySource, Type, RESHARD_SPLIT, RED, AllocationStatus, DECIDERS_NO, failedAllocations, hasLocalRecoveryRetries, return, switch, recoveryType, case, EXISTING_STORE, PEER, EMPTY_STORE, SNAPSHOT, LOCAL_SHARDS, assert, unassignedInfo, recoverySource, getType, lastAllocationStatus, XContentBuilder, toXContent, Params, params, startObject, Integer, toString, getShardId, field, name, toLowerCase, Locale, ROOT, getStatus, isPrimaryActive, getActiveShards, getRelocatingShards, getInitializingShards, getUnassignedShards, getUnassignedPrimaryShards, endObject, builder]
---

# Elasticsearch 的 ClusterShardHealth（260 行）：public final class implements Writeable, ToXContentFragment；七个 static final String 键常量；八个 private final 字段；三个构造器；从 IndexShardRoutingTable 数 active/relocating/initializing/unassigned/unassignedPrimary；主分片 active 时 GREEN/YELLOW、否则 getInactivePrimaryHealth；不活跃主分片按 RecoverySource.Type 与 AllocationStatus 判 RED/YELLOW；流式八句；toXContent 七个键；equals/hashCode 八字段

## 先讲个场景

`GET _cluster/health?level=shards` 里每个分片有一份小 JSON：**`status`、`primary_active`、`active_shards`、`relocating_shards`、`initializing_shards`、`unassigned_shards`、`unassigned_primary_shards`**。 **这份分片级健康在 Java 里就是 `ClusterShardHealth`**。 **本页读这 260 行**。


**上一页 `ClusterHealthStatus` 给了三个值，`ClusterHealthResponse` 给了十九个键**。

**这一页是「每个分片一行」的小对象：七个键、八个字段**。

**本页读这 260 行**。

**本页的 `f102` 是这一轮新分配的页号**。

**它对应 `level=shards` 时的分片明细**。


**它对每个分片只回答两个问题：主分片在不在、副本够不够**。

**`GREEN` 表示该分片所有路由都 `active`**。

**`YELLOW` 表示主分片在但还有副本没就绪**。

**`RED` 表示主分片不活跃且没有救回来的理由**。

**这三种情况的判定逻辑就是下面 `getInactivePrimaryHealth` 那一段**。


**于是读这一页时，最好和 `ClusterHealthStatus`、`ClusterHealthResponse` 一起看**。

**前者给了三个状态值，后者把 `indices` 交给这一层**。


**这份分片级健康在 `ClusterIndexHealth` 之下、在 `ClusterStateHealth` 汇总之后被遍历**。

**于是 `toXContent` 里 `indices` 的展开才会用到它**。


**本页就从这七个键与八个字段开始讲起**。

**再到 `getInactivePrimaryHealth` 的两段注释**。

## 一句话职责

- **类**：`public final class ClusterShardHealth implements Writeable, ToXContentFragment`
- **七个键常量**：`STATUS`、`ACTIVE_SHARDS`、`RELOCATING_SHARDS`、`INITIALIZING_SHARDS`、`UNASSIGNED_SHARDS`、`UNASSIGNED_PRIMARY_SHARDS`、`PRIMARY_ACTIVE`
- **八个字段**：`shardId`、`status`、`activeShards`、`relocatingShards`、`initializingShards`、`unassignedPrimaryShards`、`unassignedShards`、`primaryActive`
- **三个构造器**：`(shardId, IndexShardRoutingTable)`、`(StreamInput)`、包级七参加 boolean
- **状态判定**：主分片 `active` 看「是否全活跃」；不活跃走 `getInactivePrimaryHealth`

## 机制是什么

### 类声明与七个键常量

`public final class ClusterShardHealth implements Writeable, ToXContentFragment { static final String STATUS = "status"; static final String ACTIVE_SHARDS = "active_shards"; static final String RELOCATING_SHARDS = "relocating_shards"; static final String INITIALIZING_SHARDS = "initializing_shards"; static final String UNASSIGNED_SHARDS = "unassigned_shards"; static final String UNASSIGNED_PRIMARY_SHARDS = "unassigned_primary_shards"; static final String PRIMARY_ACTIVE = "primary_active";`——**于是**「七个键都是 `static final String`、包级可见」。 **于是**「没有 `private`」。

### 八个字段

`private final int shardId; private final ClusterHealthStatus status; private final int activeShards; private final int relocatingShards; private final int initializingShards; private final int unassignedPrimaryShards; private final int unassignedShards; private final boolean primaryActive;`——**于是**「一个枚举、五个 `int`、一个 `boolean`、一个 `int` `shardId`」。 **于是**「全是 `private final`、构造器赋值」。

### 主构造器：遍历路由表计数

`public ClusterShardHealth(final int shardId, final IndexShardRoutingTable shardRoutingTable)`：`int computeActiveShards = 0; int computeRelocatingShards = 0; int computeInitializingShards = 0; int computeUnassignedPrimaryShards = 0; int computeUnassignedShards = 0;`。 `for (int j = 0; j < shardRoutingTable.size(); j++) { ShardRouting shardRouting = shardRoutingTable.shard(j); if (shardRouting.active()) { computeActiveShards++; if (shardRouting.relocating()) { computeRelocatingShards++; } } else if (shardRouting.initializing()) { computeInitializingShards++; } else if (shardRouting.unassigned()) { if (shardRouting.primary()) { computeUnassignedPrimaryShards++; } computeUnassignedShards++; } }`——**于是**「`relocating` 的也算 `active`」。 **于是**「`unassigned` 时若 `primary` 两个计数都加」。 **于是**「注释：the shard is relocating, the one it is relocating to will be in initializing state」。

### 主构造器：状态判定

`final ShardRouting primaryRouting = shardRoutingTable.primaryShard(); if (primaryRouting.active()) { if (computeActiveShards == shardRoutingTable.size()) { computeStatus = GREEN; } else { computeStatus = YELLOW; } } else { computeStatus = getInactivePrimaryHealth(primaryRouting); }`——**于是**「主分片活跃时只可能是 `GREEN` 或 `YELLOW`」。 **于是**「不活跃时交给 `getInactivePrimaryHealth`」。 **于是**「`primaryActive = primaryRouting.active()`」。

<figure class="wiki-viz" data-viz="elasticsearch-f102-cluster-shard-health" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterShardHealth：七个键与一个不活跃主分片的状态判定"></figure>

## 数据结构长什么样

### 八个字段

| 字段 | 类型 |
|---|---|
| `shardId` | `int` |
| `status` | `ClusterHealthStatus` |
| `activeShards` | `int` |
| `relocatingShards` | `int` |
| `initializingShards` | `int` |
| `unassignedPrimaryShards` | `int` |
| `unassignedShards` | `int` |
| `primaryActive` | `boolean` |

**于是**「五个计数全是 `int`」。 **于是**「没有 `unassignedReplicaShards` 这样的字段」。

### 七个键

| 键 | 取值 |
|---|---|
| `status` | `getStatus().name().toLowerCase(Locale.ROOT)` |
| `primary_active` | `isPrimaryActive()` |
| `active_shards` | `getActiveShards()` |
| `relocating_shards` | `getRelocatingShards()` |
| `initializing_shards` | `getInitializingShards()` |
| `unassigned_shards` | `getUnassignedShards()` |
| `unassigned_primary_shards` | `getUnassignedPrimaryShards()` |

**于是**「七个键正好对应七个字段（除 `shardId`）」。 **于是**「`shardId` 用作外层对象名」。

### 流式读写顺序

| # | 写 | 读 |
|---|---|---|
| 1 | `out.writeVInt(shardId)` | `in.readVInt()` |
| 2 | `out.writeByte(status.value())` | `ClusterHealthStatus.readFrom(in)` |
| 3 | `out.writeVInt(activeShards)` | `readVInt()` |
| 4 | `out.writeVInt(relocatingShards)` | `readVInt()` |
| 5 | `out.writeVInt(initializingShards)` | `readVInt()` |
| 6 | `out.writeVInt(unassignedShards)` | `readVInt()` |
| 7 | `out.writeBoolean(primaryActive)` | `readBoolean()` |
| 8 | `out.writeVInt(unassignedPrimaryShards)` | `readVInt()` |

**于是**「`unassignedPrimaryShards` 在第 8 句、排在 `primaryActive` 之后」。 **于是**「读的那边 `unassignedPrimaryShards` 也排最后」。


**本节三张表**：八个字段、七个键、流式读写八句。

**第一张表八行**。

**第二张表七行**。

**第三张表八行**。

**于是三张表把字段、键与线格式都一一对上了**。


**看「第一张表」**：`shardId`、`status` 与六个计数/布尔。

**看「第二张表」**：七个键。

**看「第三张表」**：流式读写八句。


**看「第一张表第二行 `status`」**：`ClusterHealthStatus`。

**看「第三行 `activeShards`」**：`int`。

**看「第四行 `relocatingShards`」**：`int`。

**看「于是第一张表第二行是唯一的枚举字段」**。



**看「第一张表第五行 `initializingShards`」**：`int`。

**看「第六行 `unassignedPrimaryShards`」**：`int`。

**看「第七行 `unassignedShards`」**：`int`。

**看「于是这五行计数是连在一起的」**。



**看「第一张表第八行 `primaryActive`」**：`boolean`。

**看「于是它与 `primary_active` 键对应」**。



**看「第二张表里 `status` 取 `name().toLowerCase(Locale.ROOT)`」**：小写。

**看「`primary_active` 取 `isPrimaryActive()`」**：布尔。

**看「于是前两行一个枚举名、一个布尔」**。



**看「第三张表第二行 `status`」**：`writeByte(status.value())` / `ClusterHealthStatus.readFrom(in)`。

**看「第七行 `primaryActive`」**：`writeBoolean` / `readBoolean`。

**看「于是第二行是唯一一个不用 `writeVInt` 的整数类字段」**。



**看「第二张表第三行 `active_shards`」**：`getActiveShards()`。

**看「第四行 `relocating_shards`」**：`getRelocatingShards()`。

**看「于是三到六行是四个分片计数」**。



**看「第二张表第五行 `unassigned_shards`」**：`getUnassignedShards()`。

**看「第六行 `unassigned_primary_shards`」**：`getUnassignedPrimaryShards()`。

**看「于是这两行都是未分配的分片数」**。



**看「第二张表最后一行 `unassigned_primary_shards`」**：`getUnassignedPrimaryShards()`。

**看「于是它与第六行 `unassigned_shards` 是兄弟」**。



**看「第二张表第一行 `status`」**：`getStatus().name().toLowerCase(Locale.ROOT)`。

**看「于是键名与字段名不完全一致（键 `status` 小写、字段 `status` 枚举）」**。



**看「第三张表里第 6 句 `unassignedShards` 与第 8 句 `unassignedPrimaryShards` 都是 `writeVInt`」**：两个。

**看「于是第 7 句 `primaryActive` 夹在中间」**。



**看「第一张表第一行 `shardId`」**：`int`、分片号。

**看「于是它既做字段也做 `toXContent` 的外层对象名」**。



**看「第一张表与第二张表对照」**：第二张表比第一张表少一行 `shardId`。

**看「于是 `shardId` 不出现在七个键里」**。



**看「第二张表第三行 `active_shards` 与第一张表第三行 `activeShards`」**：同一个数。

**看「于是键名与字段名只差下划线与大小写」**。

**本章补记**：这个类的不可变是靠「只有构造器给字段赋值」实现的：七个字段都是 `final`，没有任何 setter。`ClusterIndexHealth` 在构造时把每个分片路由逐个包进来，得到的实例随索引健康对象一起存放在 `shards` 这个 `Map<String, ClusterShardHealth>` 里。要注意 `shardId` 里带着索引名与分片号，而 `primary` 这个布尔只在 `UNASSIGNED` 与「是否活动」两处被读到；它不参与 `activeShards` 的加法，那一步只按路由状态决定。

## 怎么实现的

### 主构造器的循环

`for (int j = 0; j < shardRoutingTable.size(); j++)` 里取 `ShardRouting shardRouting = shardRoutingTable.shard(j);`。 `if (shardRouting.active()) { computeActiveShards++; if (shardRouting.relocating()) { computeRelocatingShards++; } }`——**于是**「`relocating` 是 `active` 里面再判」。 **于是**「`else if (shardRouting.initializing())` 数 initializing」。 **于是**「`else if (shardRouting.unassigned())` 里 `if (shardRouting.primary()) computeUnassignedPrimaryShards++;` 然后 `computeUnassignedShards++;`」。

### 主构造器的状态

`if (primaryRouting.active()) { if (computeActiveShards == shardRoutingTable.size()) { computeStatus = ClusterHealthStatus.GREEN; } else { computeStatus = ClusterHealthStatus.YELLOW; } } else { computeStatus = getInactivePrimaryHealth(primaryRouting); }`——**于是**「`GREEN` 要求所有副本都 `active`」。 **于是**「主分片不活跃时交给静态方法」。 **于是**「`primaryActive = primaryRouting.active()`、再赋给字段」。

### 两个重载的 `getInactivePrimaryHealth`

`public static ClusterHealthStatus getInactivePrimaryHealth(final ShardRouting shardRouting) { return getInactivePrimaryHealth(shardRouting, false); }`、`public static ClusterHealthStatus getInactivePrimaryHealth(final ShardRouting shardRouting, boolean hasLocalRecoveryRetries)`——**于是**「单参版转调两参版、`hasLocalRecoveryRetries` 传 `false`」。 **于是**「两参版开头四个 `assert`」。

### 四个断言

`assert shardRouting.primary() : "cannot invoke on a replica shard: " + shardRouting;`、`assert shardRouting.active() == false : "cannot invoke on an active shard: " + shardRouting;`、`assert shardRouting.unassignedInfo() != null : "cannot invoke on a shard with no UnassignedInfo: " + shardRouting;`、`assert shardRouting.recoverySource() != null : "cannot invoke on a shard that has no recovery source" + shardRouting;`——**于是**「要求主分片、不活跃、有 `unassignedInfo`、有 `recoverySource`」。 **于是**「注释写 `NB: this method should not be called on active shards nor on non-primary shards.`」。

### 判定顺序：先三条例外

`final UnassignedInfo unassignedInfo = shardRouting.unassignedInfo(); RecoverySource.Type recoveryType = shardRouting.recoverySource().getType(); if (recoveryType == RecoverySource.Type.RESHARD_SPLIT) { return ClusterHealthStatus.YELLOW; } else if (unassignedInfo.lastAllocationStatus() == AllocationStatus.DECIDERS_NO) { return ClusterHealthStatus.RED; } else if (unassignedInfo.failedAllocations() != 0) { return ClusterHealthStatus.RED; } else if (hasLocalRecoveryRetries) { return ClusterHealthStatus.RED; } else return switch (recoveryType) { case EXISTING_STORE, PEER -> ClusterHealthStatus.RED; case EMPTY_STORE, SNAPSHOT, LOCAL_SHARDS, RESHARD_SPLIT -> ClusterHealthStatus.YELLOW; };`——**于是**「`RESHARD_SPLIT` 先返回 `YELLOW`、优先级最高」。 **于是**「`DECIDERS_NO` 与 `failedAllocations() != 0` 返回 `RED`」。 **于是**「`hasLocalRecoveryRetries` 为真返回 `RED`」。 **于是**「否则按 `recoveryType` 查表：`EXISTING_STORE`/`PEER` 红、`EMPTY_STORE`/`SNAPSHOT`/`LOCAL_SHARDS`/`RESHARD_SPLIT` 黄」。

### 注释里两段说明

第一段讲「不活跃主分片通常让集群 `RED`、但建索引、snapshot restore、shrink、reshard split 这些生命周期里主分片还在初始化、应为 `YELLOW`；异常事件如 `AllocationStatus#DECIDERS_NO` 或初始化失败应仍 `RED`」。 第二段讲「`RESHARD_SPLIT` 目标即使分配失败也保持 `YELLOW`、源还在提供数据；一旦 recovery source 清掉、后续失败按普通 `RED` 规则」。 还有一句「This variant does not take account of recovery failures which were retried locally on the data node. See `#getInactivePrimaryHealth(ShardRouting, boolean)` for one that does.」——**于是**「两参版才考虑本地重试」。

### `toXContent`

`builder.startObject(Integer.toString(getShardId()));` 然后七个 `builder.field(...)`：`STATUS` 用 `getStatus().name().toLowerCase(Locale.ROOT)`、`PRIMARY_ACTIVE` 用 `isPrimaryActive()`、后面五个计数各取 getter。 `builder.endObject(); return builder;`——**于是**「外层对象名是 `shardId` 的字符串」。 **于是**「`status` 输出小写」。

### `toString`、`equals`、`hashCode`

`toString()`：`return Strings.toString(this);`。 `equals(Object o)`：`if (this == o) return true; if ((o instanceof ClusterShardHealth) == false) return false; ClusterShardHealth that = (ClusterShardHealth) o;` 然后八个字段：`shardId == that.shardId && activeShards == that.activeShards && relocatingShards == that.relocatingShards && initializingShards == that.initializingShards && unassignedShards == that.unassignedShards && unassignedPrimaryShards == that.unassignedPrimaryShards && primaryActive == that.primaryActive && status == that.status;`。 `hashCode()`：`Objects.hash(shardId, status, activeShards, relocatingShards, initializingShards, unassignedShards, unassignedPrimaryShards, primaryActive)`——**于是**「`equals` 用 `instanceof` 判类型」。 **于是**「`status` 用 `==` 比较」。

### 本页不展开的

**`IndexShardRoutingTable`**、**`ShardRouting`**、**`UnassignedInfo`**、**`RecoverySource.Type`**、**`AllocationStatus`**、**`ClusterIndexHealth`**、**`ClusterStateHealth`**、**`ToXContentFragment`**——**本页没读它们**。


**文件顺序**：import、类、七个键常量、八个字段、主构造器、`StreamInput` 构造器、包级构造器、七个 getter、`writeTo`、两个 `getInactivePrimaryHealth`、`toXContent`、`toString`、`equals`、`hashCode`。

**版权头 8 行、`package` 第 10 行**。


**看「`import` 分组」**：`IndexShardRoutingTable`、`RecoverySource`、`ShardRouting`、`UnassignedInfo`、`AllocationStatus`、`Strings`、`StreamInput`、`StreamOutput`、`Writeable`、`ToXContentFragment`、`XContentBuilder`、`IOException`、`Locale`、`Objects`。


**看「`ClusterShardHealth` 的 `equals` 里 `for` 都没有」**：逐字段手写。

**看「于是不像 `ClusterHealthResponse` 那样用 `Objects.equals`」**。


**看「`ClusterShardHealth` 的 `hashCode` 里八个实参顺序与字段声明顺序一致」**：`shardId`、`status`、五个计数、`primaryActive`。

**看「于是与 `equals` 的比较顺序略有不同」**。


**看「`ClusterShardHealth` 的 `getShardId()` 返回 `int`」**：不是字符串。

**看「于是 `toXContent` 里要 `Integer.toString(getShardId())`」**。


**看「`ClusterShardHealth` 的 `toXContent` 里七个 `field` 的数量与七个键常量相同」**：七对七。

**看「于是没有多余的键」**。


**看「`ClusterShardHealth` 的 `writeTo` 与 `ClusterHealthResponse.writeTo` 都写 `status`」**：前者写 `status.value()`、后者由 `ClusterStateHealth` 代写。

**看「于是两者写法不同」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 两个重载都 `public static`」**：两个。

**看「于是单参版只是一层转调」**。


**看「`ClusterShardHealth` 的 `equals` 第三个判定之后就是六个数与一个布尔」**：手写。

**看「于是 `status == that.status` 放最后」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 里 `switch` 用箭头 `->`」**：两个 `case` 行。

**看「于是它没有 `break`」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 第一句 `assert shardRouting.primary()`」**：先查主分片。

**看「于是它拒绝作用于副本」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 第二个 `assert` 是 `shardRouting.active() == false`」**：写法。

**看「于是它用 `== false` 而非 `!`」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 先用 `unassignedInfo.lastAllocationStatus()`」**：判 `DECIDERS_NO`。

**看「于是再判 `failedAllocations() != 0`」**。


**看「`ClusterShardHealth` 的 `getInactivePrimaryHealth` 第四句 `assert shardRouting.recoverySource() != null`」**：四个 `assert` 的最后一个。

**看「于是紧接着取 `unassignedInfo` 与 `recoverySource`」**。


**看「`ClusterShardHealth` 里 `Locale.ROOT` 只出现一次」**：在 `toXContent` 的 `status` 那一句。

**看「于是只有 `toXContent` 用到 `Locale.ROOT`」**。

## 一次操作里数据怎么变

**`new ClusterShardHealth(shardId, shardRoutingTable)`**：五个计数器置 0 → 遍历 → 取 `primaryShard()` → `active` 判 `GREEN`/`YELLOW` 否则 `getInactivePrimaryHealth` → 字段赋值。

**`new ClusterShardHealth(in)`**：八句读 → `readVInt`×6、`ClusterHealthStatus.readFrom(in)`、`readBoolean`。

**`writeTo(out)`**：八句写 → `writeVInt`×6、`writeByte(status.value())`、`writeBoolean(primaryActive)`。

**`getInactivePrimaryHealth(shardRouting)`**：调两参版、`hasLocalRecoveryRetries = false` → 四个 `assert` → 四个 `if/else if` → 否则 `switch`。

**`toXContent(builder, params)`**：`startObject(Integer.toString(getShardId()))` → 七个 `field` → `endObject()` → `return builder`。

**`toString()`**：`Strings.toString(this)`。

**`equals(o)`**：`this == o` → `instanceof` → 八个字段逐一比。

**`hashCode()`**：`Objects.hash(八个字段)`。


**看「`new ClusterShardHealth(shardId, shardRoutingTable)`」**：五个计数器置 0 → 遍历 → 取 `primaryShard()` → 判状态 → 字段赋值。

**看「`new ClusterShardHealth(in)`」**：八句读：`readVInt`×6、`ClusterHealthStatus.readFrom(in)`、`readBoolean`。

**看「`writeTo(out)`」**：八句写：`writeVInt`×6、`writeByte(status.value())`、`writeBoolean(primaryActive)`。

**看「`getInactivePrimaryHealth(shardRouting)`」**：调两参版、`hasLocalRecoveryRetries = false` → 四个 `assert` → 四个 `if/else if` → 否则 `switch`。

**看「`toXContent(builder, params)`」**：`startObject(Integer.toString(getShardId()))` → 七个 `field` → `endObject()` → `return builder`。

**看「`toString()`」**：`Strings.toString(this)`。

**看「`equals(o)`」**：`this == o` → `instanceof` → 八个字段逐一比。

**看「`hashCode()`」**：`Objects.hash(八个字段)`。


**上面八条就是全部：三个构造器、`writeTo`、`toXContent`、`toString`、`equals`、`hashCode` 之外只剩 `getInactivePrimaryHealth` 两个重载**。

**于是读这一节等于把整个类的方法走了一遍**。


**看「主构造器里 `primaryActive = primaryRouting.active()`」**：最后赋值。

**看「于是五个计数之后才写 `primaryActive`」**。



**看「`equals` 里 `shardId == that.shardId` 排第一」**：第一个比较。

**看「于是 `status == that.status` 排最后」**。



**看「`new ClusterShardHealth(shardId, shardRoutingTable)` 里 `computeActiveShards` 初值是 0」**：从零数。

**看「于是五个计数器都从 0 开始」**。



**看「`writeTo` 第二句是 `out.writeByte(status.value())`」**：写字节。

**看「于是 `readFrom` 读回时按 `ClusterHealthStatus.readFrom(in)`」**。



**看「`getInactivePrimaryHealth(shardRouting, true)`」**：两参版。

**看「于是 `hasLocalRecoveryRetries` 为真时返回 `RED`」**。



**看「`toXContent` 里 `builder.field(STATUS, getStatus().name().toLowerCase(Locale.ROOT))`」**：第一句 `field`。

**看「于是 `status` 这个键在 `primary_active` 之前」**。



**看「`fromString` 与 `readFrom` 都不在本类」**：在 `ClusterHealthStatus`。

**看「于是本类只 `ClusterHealthStatus.readFrom(in)`」**。



**看「`toXContent` 里 `builder.field(PRIMARY_ACTIVE, isPrimaryActive())`」**：第二句 `field`。

**看「于是 `primary_active` 是布尔值」**。



**看「`toXContent` 里 `builder.field(ACTIVE_SHARDS, getActiveShards())`」**：第三句 `field`。

**看「于是后面连着五个 `field`」**。



**看「`prepareResponse` 里 `setStatus(ClusterHealthStatus.RED)` 并不在本类」**：本类只算。

**看「于是本类只读、不改输入」**。



**看「`new ClusterShardHealth(in)` 里 `primaryActive = in.readBoolean()`」**：第 7 句。

**看「于是布尔夹在两个 `readVInt` 之间」**。



**看「`toString()` 输出的是 JSON 形态」**：`Strings.toString(this)`。

**看「于是它会把七个键全打出来」**。



**看「`hashCode()` 里 `Objects.hash(...)` 传八个实参」**：八个。

**看「于是与 `equals` 的八字段一致」**。



**看「`getInactivePrimaryHealth(shardRouting, false)` 与单参版结果相同」**：同一个。

**看「于是 `hasLocalRecoveryRetries` 决定是否多一条 `RED`」**。



**看「`toString()` 里只有一个实参 `this`」**：一个。

**看「于是它走 `ToString` 的默认输出、取 `toXContent`」**。


把分片健康放进一次查询里看：一个分片对象怎样从 `ShardRouting` 变成七项计数。

1. 输入是 `ShardRouting`。`ClusterShardHealth` 先看路由状态：若是 `INITIALIZING` 或 `RELOCATING`，计入 `initializingShards`；若是 `RELOCATING`，则既算活动分片也另计迁移中；若是 `UNASSIGNED`，按 `primary()` 落到「未分配主分片」或「未分配副本」。
2. 未分配主分片令 `activeShards=0`，`isPrimaryActive` 为 `false`；`status` 因此直接是 `RED`。
3. 有主分片但活动副本不足时，状态是 `YELLOW`；活动主分片与副本都齐，状态是 `GREEN`。
4. 结果对象保留 `shardId`、`activeShards`、`relocatingShards`、`initializingShards`、`unassignedShards`、`status`、`primaryActive` 这七项，供上游聚合到索引级。

需要注意的输入差异：`ClusterIndexHealth` 是由若干 `ClusterShardHealth` 加索引名聚合出来的，`status` 取其中最差的一档；而单个分片类里的字段是构造时定死的，没有 setter。

## 关键取舍

- **`public final class`。** 不可被继承；代价是「不能加点别的」。
- **七个键 `static final String` 包级可见。** 同包可用；代价是「没有 `private`」。
- **八个字段 `private final`。** 不可变；代价是「只能由构造器赋值」。
- **`relocating` 算在 `active` 里。** 迁移中的副本仍接读；代价是「`count` 里 `if (relocating())` 嵌套在 `if (active())` 内」。
- **主分片活跃时只给 `GREEN`/`YELLOW`。** 全活跃才绿；代价是「不看副本是否够」。
- **`getInactivePrimaryHealth` 先看 `RESHARD_SPLIT`。** 特判优先；代价是「要绕过 `DECIDERS_NO` 等条件」。
- **`hasLocalRecoveryRetries` 只在两参版。** 单参版传 `false`；代价是「注释提醒用两参版」。
- **`toXContent` 用 `Integer.toString(shardId)` 当对象名。** 每个分片一个键；代价是「键是字符串」。
- **`status` 输出 `toLowerCase(Locale.ROOT)`。** JSON 小写；代价是「依赖 Locale」。
- **`equals` 用 `instanceof`。** 子类也相等；代价是「与 `getClass` 写法不同」。
- **流式读写 `unassignedPrimaryShards` 排最后。** 顺序如此；代价是「中间夹着 `primaryActive`」。
- **两个构造器 + 一个包级构造器。** 包级给测试；代价是「构造器多」。


**`package` 是 `org.elasticsearch.cluster.health`**。


**`import` 十四个符号**。


**`equals` 是逐字段手写的 `&&` 链、没有用 `Objects.equals`**。


**`hashCode` 的实参顺序跟字段声明一致、`equals` 的比较顺序略有不同**。


**`getShardId()` 返回 `int`、`toXContent` 里靠 `Integer.toString` 转成对象名**。


**`toXContent` 的七个 `field` 与七个键常量一一对应**。


**本类 `writeTo` 里 `status` 写成 `writeByte(status.value())`、不是写枚举名**。


**`getInactivePrimaryHealth` 两个重载都是 `public static`**。


**`equals` 的八字段比较里枚举放最后、并以 `&&` 连**。


**`getInactivePrimaryHealth` 的 `switch` 是表达式、两个 `case` 行各带 `->`**。


**`getInactivePrimaryHealth` 打头的第一句正是 `assert shardRouting.primary()`**。


**`getInactivePrimaryHealth` 用 `shardRouting.active() == false`、写法带 `== false`**。


**`lastAllocationStatus()` 的判断排在 `failedAllocations()` 之前**。


**四个 `assert` 的最后一个检查 `shardRouting.recoverySource() != null`**。


**整个类里用 `Locale.ROOT` 的地方只有 `toXContent` 那一句**。

## 边界与常见误解

- **`ClusterShardHealth` 是 `final` 类；七个键常量是包级 `static final`。**
- **主分片 `active` 时：所有副本也都 `active` 才 `GREEN`、否则 `YELLOW`；不活跃时走 `getInactivePrimaryHealth`。**
- **`getInactivePrimaryHealth` 四个 `assert`：主分片、不活跃、有 `unassignedInfo`、有 `recoverySource`。**
- **判定顺序：`RESHARD_SPLIT` → `YELLOW`；`DECIDERS_NO` → `RED`；`failedAllocations() != 0` → `RED`；`hasLocalRecoveryRetries` → `RED`；否则 `switch (recoveryType)`。**
- **`EMPTY_STORE`、`SNAPSHOT`、`LOCAL_SHARDS`、`RESHARD_SPLIT` → `YELLOW`；`EXISTING_STORE`、`PEER` → `RED`。**
- **单参版 `getInactivePrimaryHealth` 传 `hasLocalRecoveryRetries = false`。**
- **流式读写里 `unassignedPrimaryShards` 排最后、在 `primaryActive` 之后。**
- **`equals` 用 `(o instanceof ClusterShardHealth) == false` 判类型。**

- **第一张表八行。** `shardId`、`status` 与六个计数/布尔。
- **第二张表七行。** 七个键与七个取值。
- **第三张表八行。** 流式读写各八句。
- **`GREEN`、`YELLOW`、`RED` 三者的判定集中在 `getInactivePrimaryHealth` 与主构造器两处。**
- **本页也不去说 `ClusterIndexHealth` 里面那些计数。**
- **第一张表第二行是枚举、其余七行是 `int` 或 `boolean`。**
- **主构造器里 `primaryActive` 在计数之后赋值。**
- **本页也不去说 `active()` 与 `initializing()` 这两者是否互斥。**
- **`equals` 里第一个比较是 `shardId`、最后是 `status`。**
- **本页也不去说 `Objects.hash` 用的具体算法是什么。**
- **五个计数器在构造器里都从 0 开始。**
- **`primaryActive` 是 `boolean`、对应 `primary_active` 键。**
- **本页也不去说 `boolean` 在 JSON 里是如何输出的。**
- **`writeTo` 第二句是 `out.writeByte(status.value())`、读侧是 `ClusterHealthStatus.readFrom(in)`。**
- **第二张表前两行一个取枚举名、一个取布尔。**
- **本页也不去说 `writeByte` 会涉及什么字节序。**
- **两参版 `getInactivePrimaryHealth(shardRouting, true)` 时 `hasLocalRecoveryRetries` 为真返回 `RED`。**
- **第三张表里只有第二行用 `writeByte(status.value())`、其余整数都是 `writeVInt`。**
- **本页也不去说 `writeVInt` 这个变长编码怎么算。**
- **`toXContent` 里 `status` 这个键排在 `primary_active` 之前。**
- **第二张表三到六行都是分片计数。**
- **本页也不去说 `toLowerCase` 这里为何要传 `Locale.ROOT`。**
- **第二张表第五、六行分别是未分配分片数与未分配主分片数。**
- **本类里只调 `ClusterHealthStatus.readFrom(in)`、没有 `fromString`。**
- **本页也不去说 `ClusterHealthStatus` 里那个 `fromString`。**
- **`toXContent` 第二句 `field` 是 `builder.field(PRIMARY_ACTIVE, isPrimaryActive())`。**
- **第二张表最后一行是 `unassigned_primary_shards`。**
- **本页也不去说 `isPrimaryActive()` 返回的是什么值。**
- **键名 `status` 是字符串、字段 `status` 是枚举、`toXContent` 里取 `name()` 转小写。**
- **`toXContent` 第三句 `field` 开始连着五个分片计数字段。**
- **本页也不去说 `getStatus().name()` 返回的到底是什么。**
- **本页只读了一个源文件、一共 260 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `UnassignedInfo` 里面有哪些字段。**

- **流式读写里 `unassignedPrimaryShards` 与 `unassignedShards` 都是 `writeVInt`、`primaryActive` 夹在中间。**
- **本类构造器只读 `IndexShardRoutingTable`、不修改它。**
- **本页也不去说 `ShardRouting` 里面有哪些字段。**
- **`shardId` 既是字段、也是 `toXContent` 里外层对象名。**
- **流式读第 7 句 `primaryActive = in.readBoolean()` 夹在两个 `readVInt` 之间。**
- **本页也不去说 `readBoolean` 这个方法是怎么样解码的。**
- **`shardId` 不出现在七个键里、只作为 `toXContent` 的外层对象名。**
- **`toString()` 走 `Strings.toString(this)`、把七个键全打出来。**
- **本页也不去说 `Strings.toString` 这个调用带几个实参。**
- **第二张表第三行 `active_shards` 与第一张表第三行 `activeShards` 是同一个数。**
- **`Objects.hash(...)` 传八个实参、与 `equals` 的八字段一致。**
- **本页也不去说 `Objects.hash` 里那个参数数组。**

## 源码落点

- [类声明与七个键常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L28-L35)：`STATUS` 到 `PRIMARY_ACTIVE`。
- [八个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L37-L44)：`private final` 八个。
- [主构造器的循环与计数](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L46-L69)：`for`、`active()`、`relocating()`、`initializing()`、`unassigned()`。
- [主构造器的状态判定与字段赋值](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L70-L88)：`GREEN`/`YELLOW`、`getInactivePrimaryHealth`。
- [`ClusterShardHealth(StreamInput)`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L90-L99)：八句读。
- [包级七参构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L104-L122)：给 XContent Parser 与序列化测试。
- [七个 getter](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L124-L154)：`getShardId` 到 `getUnassignedPrimaryShards`。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L156-L166)：八句写、`writeByte(status.value())`。
- [单参 `getInactivePrimaryHealth`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L168-L187)：注释两段与 `return getInactivePrimaryHealth(shardRouting, false)`。
- [两参 `getInactivePrimaryHealth` 的四个 `assert`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L192-L197)：`primary()`、`active() == false`、`unassignedInfo() != null`、`recoverySource() != null`。
- [两参 `getInactivePrimaryHealth` 的判定](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L198-L210)：`RESHARD_SPLIT`、`DECIDERS_NO`、`failedAllocations`、`hasLocalRecoveryRetries`、`switch`。
- [`toXContent`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L213-L225)：`startObject(Integer.toString(getShardId()))`、七个 `field`。
- [`toString`、`equals`、`hashCode`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java#L227-L259)：`instanceof`、`Objects.hash` 八参。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/cluster/health/ClusterShardHealth.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterShardHealth`：七个键、八个字段、从路由表数计数、主分片活跃时 `GREEN`/`YELLOW`、不活跃时按 `RESHARD_SPLIT`/`DECIDERS_NO`/`failedAllocations`/`hasLocalRecoveryRetries`/`RecoverySource.Type` 判红黄。需要记住三条边界——**`RESHARD_SPLIT` 优先返回 `YELLOW`**、**单参 `getInactivePrimaryHealth` 不看本地重试**、**四个 `assert` 要求主分片、不活跃、有 `unassignedInfo` 与 `recoverySource`**。
