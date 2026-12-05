---
project: iotdb
feature: schema-mtree
title: Schema 树与元数据日志
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/SchemaEngine.java
    symbols: [SchemaEngine]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/impl/SchemaRegionPBTreeImpl.java
    symbols: [SchemaRegionPBTreeImpl]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/impl/SchemaRegionMemoryImpl.java
    symbols: [SchemaRegionMemoryImpl]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/mtree/IMTreeStore.java
    symbols: [IMTreeStore]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/logfile/SchemaLogWriter.java
    symbols: [SchemaLogWriter]
---
## 一句话职责

`SchemaEngine` 是 DataNode 上**全部 schema region 的容器**，类前的注释一句话就是 `manage all the schemaRegion in this dataNode`。它管的是「时间序列/表叫什么、属于哪个设备、列的类型是什么」这类元数据，不含任何数据点；一个 schema region 内部用一棵 `MTree` 存层级路径，树可以整体放内存（`SchemaRegionMemoryImpl`），也可以落到磁盘 B 树（`SchemaRegionPBTreeImpl`），每次变更都会先写一条元数据日志。

## 机制是什么

`SchemaEngine` 的字段把「一个元数据引擎要操心的事」摊开：`schemaRegionLoader`（按当前 schema engine mode 决定用哪种 region 实现）、`ConcurrentHashMap<SchemaRegionId, ISchemaRegion> schemaRegionMap`、`timedForceMLogThread`（定时强制刷元数据日志的单线程调度器）、`schemaEngineStatistics`、`schemaMetricManager`、`schemaQuotaManager`，以及一个 `volatile boolean clearing`；后者的注释写得具体：发布它是为了让写入 handler 能在 region 锁被摘掉**之前**识别出拆除中的状态。

`init()` 的注释还藏着一条顺序约束：`CachedSchemaEngineMetric` 依赖 `CacheMemoryManager`，所以 `schemaMetricManager` 必须在缓存内存管理器之后创建。同一个方法里按共识协议分支：只要不是 RATIS，且 `syncMlogPeriodInMs != 0`，就起一个名为 `SCHEMA_FORCE_MLOG` 的定时任务周期性调 `forceMlog`。

`@SchemaRegion(mode = "...")` 是一个只有一个 `String mode()` 的注解，`SchemaRegionMemoryImpl` 与 `SchemaRegionPBTreeImpl` 各带一个 mode 值，`SchemaRegionLoader` 靠它把配置里的字符串映射到实现类 —— 即「选哪种元数据存储」是运行期决策，不是编译期分支。

`IMTreeStore<N extends IMNode<N>>` 是树的抽象：`generatePrefix` 造出 database 节点以上的祖先、`hasChild`/`getChild` 按名字或别名找、`getChildrenIterator` 与 `getTraverserIterator` 两种遍历（后者带 `templateMap` 与 `skipPreDeletedSchema`）、`addChild`/`deleteChild`/`updateMNode`/`setToEntity`/`setToInternal`/`setAlias`。注释强调 `updateMNode` 必须在 latch 保护下调用。

## 怎么实现的

**本地 schema region 靠扫目录找出来。** `getLocalSchemaRegionInfo()` 直接 `new File(config.getSchemaDir()).listFiles()`，逐个子目录当 database、再逐层列出 schema region 目录，拼成 `Map<String, List<SchemaRegionId>>` —— 与 `StorageEngine.getLocalDataRegionInfo()` 同构，即**恢复时不需要外部元数据服务**，磁盘目录结构本身就是权威清单。

**元数据落盘是「日志 + 快照」两件套。** `SchemaLogWriter<T>` 是泛型日志写入器：持有 `File logFile`、`FileChannel fileChannel`、`OutputStream fileOutputStream`、一个 `ISerializer<T> serializer`，以及 `boolean forceEachWrite` 开关与 `boolean hasSynced` 标志。也就是说，每次写日志可以选择是否立即 `force`（对应 durability 强弱），构造时若目录不存在会 `mkdirs()` 并打日志。

**两种 region 实现共享同一份行为契约。** `SchemaRegionPBTreeImpl` 与 `SchemaRegionMemoryImpl` 的类注释开头是逐字相同的：负责某一个 schema region 全部元数据的序列化与持久化，并包含为 delta 系统修改元数据的接口，「所有操作都会临时写进日志以防 delta 系统宕机」。两者的差别只在 `IMTreeStore` 的实现：内存态用 `MemMTreeStore`（内部 `MemMNodeContainer` 持有子节点），持久态用 `MTreeBelowSGCachedImpl`（带 page 管理的 PBTree，配 `CachedMTreeStore` 缓存页）。`SchemaRegionPBTreeImpl` 里还留着 `isRecovering`、`initialized`、`isClearing`、`ratisLogAppenderBufferReserved` 四个状态位，把「恢复中 / 初始化中 / 清理中 / 日志追加器已预留」四种生命周期讲清楚了。

## 关键取舍

**源码事实：** `SchemaEngine` 的 `schemaRegionMap` 是 `ConcurrentHashMap`，而 region 的恢复清单来自 `config.getSchemaDir()` 的目录结构；`SchemaRegion` 只是一个带 `String mode()` 的注解；`IMTreeStore` 的 `updateMNode` 注释要求「在 latch 保证下」调用；`SchemaLogWriter` 有 `forceEachWrite` 与 `hasSynced` 两个持久化强度开关；两种 region 实现的类注释逐字相同，差异落在 `IMTreeStore` 的实现上。

**架构推论：**
- **「元数据也是分区的」是与多数单机数据库最大的差别。** 主核的 catalog 是一棵全局树，IoTDB 把它切成 schema region，随数据一起被共识协议复制；代价是元数据的恢复与迁移也得走 region 生命周期。
- **用注解选实现，是把「部署形态」从代码里赶出去。** `SchemaRegion(mode=...)` + loader 的组合让同一份构建产物能跑内存态与磁盘态，代价是任何依赖具体实现的行为差异（例如内存态重启后要全量重放日志）都会变成运行期才发现。
- **元数据日志的 `forceEachWrite` 是显式的性能旋钮。** 默认不每条 force，靠 `timedForceMLogThread` 周期性刷；这等于承认元数据可以承受「宕机丢最近若干毫秒的 schema 变更」。
- **目录结构即权威清单。** 没有独立的元数据注册表，schema region 与 data region 的本地存在性都靠扫目录得出，简单但有代价：目录被手工改过，系统不会察觉。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 变更与数据页变更处在**同一个事务边界**内 —— `xid` 显式贯穿，catalog 的写入与 heap 的写入要么都可见要么都不可见。IoTDB 把 schema 变更（schema region + mlog）与数据写入（data region + WAL）拆成两条独立日志链路，一个 `INSERT` 若隐式建表，两条链路都要落，任何一条失败都需要额外的补偿逻辑；`SchemaRegionPBTreeImpl` 那四个状态位正是这类补偿留下的痕迹。主核里「schema 与数据一致」是事务的副产品，IoTDB 里则要靠 region 生命周期的纪律来保证。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/SchemaEngine.java` —— `schemaRegionMap`、`clearing` 的那段「让写入 handler 在锁被摘掉之前识别拆除」注释、`init()` 里 `CachedSchemaEngineMetric` 依赖 `CacheMemoryManager` 的顺序约束与 `SCHEMA_FORCE_MLOG` 定时器、`getLocalSchemaRegionInfo()` 的扫目录恢复。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/impl/SchemaRegionPBTreeImpl.java` —— `isRecovering` / `initialized` / `isClearing` / `ratisLogAppenderBufferReserved` 四个状态位、与内存实现逐字相同的类注释。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/impl/SchemaRegionMemoryImpl.java` —— 同一份契约的内存态实现。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/mtree/IMTreeStore.java` —— `generatePrefix`、`getTraverserIterator` 的 `templateMap` 与 `skipPreDeletedSchema`、`updateMNode` 的 latch 要求、`setToEntity` / `setToInternal` 的节点身份转换。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/schemaregion/logfile/SchemaLogWriter.java` —— `forceEachWrite`、`hasSynced`、`ISerializer<T>` 的注入点。

## 参考

- [Apache IoTDB 官方文档：元数据管理](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Cluster-data-partitioning.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache IoTDB 官网](https://iotdb.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 catalog 与事务同源，IoTDB 的 schema 独立成 region。对照两者，给 agent 五条启示：

1. **问「元数据和数据是不是同一个事务域」。** 这是架构分叉点。主核若哪天要把 catalog 拆成独立服务，必须同时决定「隐式建表失败时已写入的点怎么办」——IoTDB 用 mlog + region 生命周期回答，成本可见。
2. **实现选择用注解 + loader，不要用 `if-else`。** `@SchemaRegion(mode="PBTree")` 的模式值得搬进主核的模态注册（`modalities/`），新增一种存储实现只需加一个带注解的类。
3. **树的抽象接口要一次抽到底。** `IMTreeStore` 覆盖了遍历、别名、节点身份转换、latch 内更新，内存态与磁盘态才能真正互换。主核若只抽 `get`/`put` 两个方法，第二种实现一定塞不进去。
4. **持久化强度要显式成参数。** `SchemaLogWriter` 的 `forceEachWrite` 让「快」和「不丢」变成调用方选择，而不是全局写死。主核 `wal/` 的 fsync 策略也应暴露到 API 层。
5. **状态位要成组出现。** `isRecovering` / `initialized` / `isClearing` 三个布尔把生命周期说清楚；主核 `db_*` 若只有 `closed` 一个标志，恢复期与拆除期就无法区分，容易出现「拆到一半还有请求进来」。
