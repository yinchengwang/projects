---
project: orientdb
feature: rid-record-cache
title: RID 编址与会话级记录缓存
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/id/ORID.java
    symbols: [ORID, CLUSTER_MAX, CLUSTER_ID_INVALID, CLUSTER_POS_INVALID, getClusterId, getClusterPosition, isValid, PREFIX, SEPARATOR]
  - path: core/src/main/java/com/orientechnologies/orient/core/id/ORecordId.java
    symbols: [ORecordId, clusterId, clusterPosition, fromString, generateString, PERSISTENT_SIZE, isA]
  - path: core/src/main/java/com/orientechnologies/orient/core/cache/OLocalRecordCache.java
    symbols: [OLocalRecordCache, updateRecord, findRecord, excludedCluster, cacheHit, cacheMiss, underlying, ORecordCache, cache.level1]
---
## 一句话职责

用 cluster id + position 组成全局稳定的 RID 来定位记录，并在会话内用一级记录缓存复用同一份 `ORecord` 对象，避免同一数据库实例里重复加载同一条记录；不负责页分配、索引与 WAL。

## 机制是什么

`ORID` 接口的类注释给出核心承诺：RID 由 cluster number 与 cluster position 两个数字组成，「Loading a record by its RecordID allows O(1) performance, no matter the database size」。常量定义了文本格式：`PREFIX = '#'`、`SEPARATOR = ':'`、`CLUSTER_MAX = 32767`、`CLUSTER_ID_INVALID = -1`、`CLUSTER_POS_INVALID = -1`。所以一个 RID 形如 `#12:345`，前半是 cluster，后半是位置。

`ORecordId` 是具体实现。它把 clusterId 存成 int（注释解释「INT TO AVOID JVM PENALTY, BUT IT'S STORED AS SHORT」），clusterPosition 存成 long；`PERSISTENT_SIZE = SIZE_SHORT + SIZE_LONG` 说明落盘时 clusterId 只占 short。`generateString` 负责把 `#` + clusterId + `:` + position 拼成文本，`fromString` 反向解析，`isA` 用 `OPatternConst.PATTERN_RID` 判断字符串是否是合法 RID。静态 `isValid(long pos)`、`isPersistent`、`isNew`、`isTemporary` 用正数/负数/负一区分记录状态：新记录 position 为负，临时记录小于 `CLUSTER_POS_INVALID`，持久记录大于它。

`OLocalRecordCache` 是会话级缓存，类注释说它「one to one with record database instances」，目的是避免「several instances of the same record will be loaded by user from the same database」。它持有一个 `ORecordCache underlying`（具体实现由 `OConfiguration.global().cacheLocalImpl()` 决定，如 WeakRef/SoftRef），并注册以 `db.<name>.cache.level1.` 为前缀的 profiler hook：`cacheHit`、`cacheMiss` 分别对应 `cache.found` 与 `cache.notFound`，`current` 对应条目数。

## 怎么实现的

`updateRecord` 的准入条件写得很细：记录的 `getClusterId() != excludedCluster`、`getIdentity().isValid()`、且 `!record.isDirty()` 才写缓存；若 underlying 里还不是同一个对象才 put。脏记录不进缓存，避免把未提交状态扩散给同一会话的其它读取路径；`excludedCluster` 让某些集群（如临时集群）被排除。

`findRecord` 先查 underlying，命中即返回；注释说明它「Optionally look up in secondary cache and update primary with found record」——一级缓存 miss 时可由上层触发二级缓存查询并回填。profiler 前缀 `db.*.cache.level1.` 用于跨库聚合指标，把命中率变成可观测数据。

RID 的 `reset()` 把两个字段恢复为 INVALID；`copy()`/`next()` 支持迭代；`toString(StringBuilder)` 避免频繁创建字符串。这些细节说明 RID 不是简单的值对象，而是承担了「持久身份 + 临时身份 + 文本表示」三重职责。

一级缓存与二级缓存的边界值得注意：`OLocalRecordCache` 只保证同一数据库实例内的对象身份，跨实例共享交给二级缓存；RID 本身是跨实例稳定的，因为 cluster id 与 position 与具体存储页解耦。

## 关键取舍

**源码事实：** `ORID` 定义 `PREFIX='#'`、`SEPARATOR=':'`、`CLUSTER_MAX=32767`、`CLUSTER_ID_INVALID=-1`、`CLUSTER_POS_INVALID=-1`，注释承诺按 RID 加载是 O(1)。`ORecordId` 用 int 存 clusterId、long 存 clusterPosition，`PERSISTENT_SIZE = SIZE_SHORT + SIZE_LONG`，`fromString`/`generateString`/`isA` 负责文本互转。`OLocalRecordCache.updateRecord` 要求 `!record.isDirty()`、`isValid()` 且不在 `excludedCluster`，并注册 `cache.level1` 的 hit/miss/current profiler hook。

**架构推论：** 逻辑 RID 与物理位置解耦，让记录搬页不影响外部引用，是集群/迁移能力的地基。

**架构推论：** 脏记录不进一级缓存，用牺牲一点复用率换取会话内视图一致性。

**架构推论：** RID 文本格式固定为 `#cluster:position`，使跨进程传递与调试都简单，但也把 cluster 数限制在 32767。

**而有一处主核明显更强：** 主核 `engine/db/` 把公开 API 的前缀与错误码映射写进纪律，RID/缓存这类身份对象的生命周期有明确契约；OrientDB 的 RID 状态依赖负数区间的隐含约定，`isNew`/`isTemporary` 的语义靠方法约定而非类型区分。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/id/ORID.java` | `ORID` | RID 接口与 O(1) 定位承诺 |
| `core/src/main/java/com/orientechnologies/orient/core/id/ORID.java` | `PREFIX` / `SEPARATOR` / `CLUSTER_MAX` | 文本格式与 cluster 上限 |
| `core/src/main/java/com/orientechnologies/orient/core/id/ORID.java` | `CLUSTER_ID_INVALID` / `CLUSTER_POS_INVALID` / `isValid` | 无效值与状态判断 |
| `core/src/main/java/com/orientechnologies/orient/core/id/ORecordId.java` | `ORecordId` | RID 具体实现 |
| `core/src/main/java/com/orientechnologies/orient/core/id/ORecordId.java` | `fromString` / `generateString` / `isA` | 文本互转与格式校验 |
| `core/src/main/java/com/orientechnologies/orient/core/id/ORecordId.java` | `PERSISTENT_SIZE` | 落盘尺寸 |
| `core/src/main/java/com/orientechnologies/orient/core/cache/OLocalRecordCache.java` | `OLocalRecordCache` | 会话级一级缓存 |
| `core/src/main/java/com/orientechnologies/orient/core/cache/OLocalRecordCache.java` | `updateRecord` / `findRecord` / `excludedCluster` | 准入、命中与排除 |

## 参考

- [OrientDB RID 概念文档](https://orientdb.com/docs/3.2/internals/RecordID)
- [OrientDB 缓存文档](https://orientdb.com/docs/3.2/internals/Cache)
- [PostgreSQL tuple identifier 文档](https://www.postgresql.org/docs/current/storage-page-layout.html)
- [SQLite ROWID 文档](https://www.sqlite.org/rowidtable.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 record/cluster 与 buffer pool，本机制给出五条 agent 工程启示。

**其一，稳定 ID 与物理位置必须分离。** RID 不随页移动而改变；agent 的记忆与任务条目也应有稳定 ID，底层存储重组不应破坏引用。

**其二，缓存准入要排除未提交状态。** 脏记录不进一级缓存；agent 的中间结果也应与已确认结果分池存放。

**其三，状态编码要可读。** `#cluster:position` 文本格式让 RID 可传递、可调试；agent 的引用也应设计成可打印的规范格式。

**其四，命中率要可观测。** `cache.level1` 的 hit/miss/current hook 让缓存效果可测量；agent 的检索缓存同样需要指标而非猜测。

**其五，一级缓存不代替二级缓存。** 会话内对象身份与跨实例共享是两件事；agent 的工作记忆与长期记忆也应分层。

**而有一处主核明显更强：** 主核的公开 API 前缀与错误映射有明确分层纪律，OrientDB 的 RID 合法性靠负数区间与静态方法约定——agent 系统应让状态语义进入类型或显式字段，而不是藏在数值区间里。
