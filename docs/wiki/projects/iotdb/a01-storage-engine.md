---
project: iotdb
feature: storage-engine
title: 存储引擎与 DataRegion 容器
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/StorageEngine.java
    symbols: [StorageEngine, createDataRegion, getDataRegion, asyncRecover]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/DataRegion.java
    symbols: [DataRegion, TsFileManager, workSequenceTsFileProcessors, insertLock]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/VirtualDataRegion.java
    symbols: [VirtualDataRegion, IDataRegionForQuery, EMPTY_QUERY_DATA_SOURCE]
---
## 一句话职责

`StorageEngine` 是 DataNode 进程里**唯一的存储引擎门面**，它把「一个节点上的全部数据分区」收成一张 `ConcurrentHashMap<DataRegionId, DataRegion>`，对外只回答三件事：这个 region 现在归我管吗、把这次写入交给哪个 `DataRegion`、什么时候可以开始对外提供读写。它不解析 SQL、不决定一行数据属于哪个时间分区、也不碰 TsFile 的字节编码 —— 那些分别属于 `queryengine` 与 `dataregion` 内部。

## 机制是什么

`StorageEngine` 实现 `IService`，用私有构造 + `InstanceHolder` 做单例。它的字段几乎就是「引擎要操心的事」的清单：

- `dataRegionMap` 与 `deletingDataRegionMap` 两张表，后者承接「已经不可见但文件还没删完」的 region；
- `readyDataRegionNum` 计数与 `isReadyForReadAndWrite`、`isReadyForNonReadWriteFunctions` 两个 `AtomicBoolean`，把「恢复中」拆成「能读写」与「能跑非读写功能」两档；
- `seqMemtableTimedFlushCheckThread` / `unseqMemtableTimedFlushCheckThread` 两个定时线程，注释说明它们只对有序 / 无序内存表做超时 flush 检查；
- `fileFlushPolicy = new DirectFlushPolicy()`，`TsFileFlushPolicy` 的 javadoc 写着：单机 IoTDB 刷盘与关文件不受约束，但分布式版本里关文件必须由 leader 决定，follower 不能自己关；
- `customCloseFileListeners` / `customFlushListeners` 两个可挂载的监听表，以及 `ActiveLoadAgent`（导入 TsFile 的主动加载器）与 `objectFileId`。

`DataRegion` 则是真正的「工作单元」，它实现 `IDataRegionForQuery`。核心字段包括一把 `insertLock`（`ReentrantReadWriteLock`，注释明确它保护 schema、读写文件列表、工作中的 `TsFileProcessor`、以及每设备的最后时间）、两张 `TreeMap<Long, TsFileProcessor>`（键是时间分区号，分有序与无序两套）、两个正在关闭的 processor 集合、一个 `TsFileManager`（管 seq/unseq 文件链表）、以及按分区记录的最大文件版本号 `partitionMaxFileVersions`。

另有一个不常被提到的类：`VirtualDataRegion`。它是查询专用的空壳，`VIRTUAL_DB_NAME` 是 `root.__virtual`，两个常量 `EMPTY_QUERY_DATA_SOURCE` 与 `UNFINISHED_QUERY_DATA_SOURCE` 表达「这条路径不属于任何真实 region」，`tryReadLock` 永远返回 `true`、`readUnlock` 直接空转，因为对象本身无状态。

## 怎么实现的

**建 region 之前先查旧账。** `createDataRegion(regionId, databaseName)` 的第一句是 `makeSureNoOldRegion(regionId)`，随后用 `dataRegionMap.computeIfAbsent` 把 `buildNewDataRegion` 的结果塞进表；异常不直接抛，而是先存进 `AtomicReference<DataRegionException>`，等 `computeIfAbsent` 返回后再抛出 —— 因为 `computeIfAbsent` 的函数体里抛异常会破坏并发映射的语义。方法上方的注释把顺序讲得很直白：注册新 region 时，协调者必须在把对应 consensus group 加进共识层**之前**，先在本地存储里把 region 注册好。

**删 region 是「先摘表、再拆家」。** `deleteDataRegion` 用 `deletingDataRegionMap.computeIfAbsent(regionId, k -> dataRegionMap.remove(regionId))` 一步完成「移出主表 + 标记删除中」，然后依次 `markDeleted()`、`DeletionResourceManager.markRegionDeleted`、释放 Pipe 侧 receiver 资源与 `PipeInsertionDataNodeListener` 占用的 region、`abortCompaction()`、`syncDeleteDataFiles()`、删目录、`deleteDALFolderAndClose()`。最后按共识协议分支：在 `IOT_CONSENSUS` / `IOT_CONSENSUS_V2` 下再删对应的 WAL node 与每个数据目录下的 snapshot。注释里还留了一句工程约束：安装 creation barrier 要在排空任务之前，且不要持着 DAL 锁去等 receiver/assigner，因为它们的在途工作还会回访该管理器。

**恢复是「先关闸、再并行、最后开闸」。** `asyncRecoverDataRegion` 先把两个 ready 标志置 `false`，起一个 `STORAGE_ENGINE_CACHED_POOL` 线程池，然后 `asyncRecover(futures)`：`checkObjectFiles()`、`getLocalDataRegionInfo()` 得到「database -> region 列表」、给 `WALRecoverManager` 装一个 `ExceptionalCountDownLatch`（数量等于要恢复的 region 数），再逐 region 建 `DataRegion` 并把失败交给 `handleDataRegionRecoverFailure`。共识协议不是 RATIS 时，同步调一次 `WALRecoverManager.getInstance().recover()`，且只有 `WALFormatException.isFatal(e)` 才升级为启动失败。最后起 `recoverEndTrigger` 线程做 `checkResults` 并把 `isReadyForReadAndWrite` 置 `true` —— 开闸与恢复完成在**不同线程**上，避免恢复线程自己把闸开了。

**写入被拒时按周期等待而不是立刻失败。** `blockInsertionIfReject` 是一个忙等循环：只要 `SystemInfo.getInstance().isRejected()` 为真就 `sleep(checkPeriodWhenInsertBlocked)`，累计超过 `maxWaitingTimeWhenInsertBlocked` 才抛 `WriteProcessRejectException`，异常消息里带上了实际等待毫秒数。这把「内存不够」从硬失败变成了有上限的排队。

**region 内部的并发是单写多读。** `DataRegion.insertTablet` 开头就是 `StorageEngine.blockInsertionIfReject()` + `writeLock("insertTablet")`，后者会记录 `recordScheduleLockCost` 打点；释放锁用 `finally`。方法体里先 `checkIoTConsensusWriteAllowed()`、再判 `deleted`、再更新 `DelayAnalyzer`，然后 `executeInsertTablet` 拿到逐行结果数组 `results`（初始全填 `RpcUtils.SUCCESS_STATUS`），失败则 `throw new BatchProcessException(results)`，成功则在**锁内**追加一个 WAL 分隔符 `logSeparatorToWAL`。查询侧走 `tryReadLock` / `readUnlock`，与写入的写锁互斥。

**虚拟 region 把「不存在」也做成对象。** `VirtualDataRegion` 的 `query` 直接返回 `EMPTY_QUERY_DATA_SOURCE` 或 `UNFINISHED_QUERY_DATA_SOURCE`，让上层不必为「路径不属于任何 region」写特判分支。

## 关键取舍

**源码事实：** `StorageEngine` 用 `computeIfAbsent` + `AtomicReference` 捕获建 region 异常；`blockInsertionIfReject` 是有上限的忙等；`DataRegion` 用一把 `insertLock` 同时保护 schema、文件列表与每个设备的最后时间三样东西；`VirtualDataRegion.tryReadLock` 恒返回 `true` 且 `readUnlock` 是空实现；`TsFileFlushPolicy` 的 javadoc 明说分布式下 follower 不得自行关文件。

**架构推论：**
- **Region 是贯穿全系统的唯一工作单元。** 写、flush、compaction、WAL node、分区、副本、迁移都以 region 为粒度，所以引擎门面只需要一张 region 表就是完整的。这也解释了为什么 `VirtualDataRegion` 必须存在：一旦上层 API 的参数类型是 region，就必须为「没有 region」提供一个对象。
- **把「恢复中」拆成两档门禁**，等于承认「能读能写」与「能跑运维功能」是两种能力。合并成一个 ready 标志会导致恢复期无法执行某些管理命令。
- **删 region 走「先移出主表」而不是「标记后延迟移除」**，让并发读写立刻看不到该 region，代价是删除流程必须自己保证幂等与资源回收顺序。
- **一把大锁换正确性。** `insertLock` 同时覆盖 schema 与文件列表，读写路径简单，但任何一条写入都会与 compaction 的元数据变更竞争同一把锁。

**而有一处主核明显更强：** 主核 `engine/db/` 的入口是显式事务与显式锁序 —— `latch_lock()`/`latch_unlock()` 成对出现，xid 显式传参，buffer pool 的替换与脏页回写各有时机常量。IoTDB 这边「一次写入从入口到 memtable」要跨 `StorageEngine.blockInsertionIfReject` → `DataRegion.writeLock` → `TsFileProcessor.insertTablet` → `workMemTable` 四层，锁的持有者与释放点不在同一个类里，靠 `writeLock`/`writeUnlock` 成对调用维持；`VirtualDataRegion` 那种「永远返回 true 的锁」更是把锁语义变成了可被绕过的约定。主核把「谁持锁、持到什么范围」写在一个函数栈内，读码与改错的成本都低一个量级。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/StorageEngine.java` —— `systemDir` 常量（`system/databases/` 下的 `databases`）、`dataRegionMap` 与 `deletingDataRegionMap`、`readyDataRegionNum`、`blockInsertionIfReject` 的有上限忙等、`asyncRecoverDataRegion` 的两档闸门与 `recoverEndTrigger` 线程、`createDataRegion` 的 `makeSureNoOldRegion` + `computeIfAbsent`、`deleteDataRegion` 的资源拆除顺序（含按共识协议分支删 WAL node 与 snapshot）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/DataRegion.java` —— `insertLock` 的 javadoc 列出的四类受保护字段、两张 `workSequenceTsFileProcessors` / `workUnsequenceTsFileProcessors`、`partitionMaxFileVersions` 的跨实例可比性注释、`TABLE_SCHEMA_CACHE` 的 Caffeine `maximumWeight` 装法、`insertTablet` 的锁序与 `BatchProcessException`、`executeInsertTablet` 里 `shouldCheckTTL` → `splitByDevice` → `splitAndInsert` → `tryToUpdateInsertTabletLastCache` 的顺序。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/VirtualDataRegion.java` —— `VIRTUAL_DB_NAME`、`EMPTY_QUERY_DATA_SOURCE`、`UNFINISHED_QUERY_DATA_SOURCE`、恒真的 `tryReadLock` 与空实现的 `readUnlock`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/TsFileFlushPolicy.java` —— 单机与分布式刷盘策略差异的那段 javadoc，以及 `DirectFlushPolicy` 直接把活交给 `asyncCloseOneTsFileProcessor`。

## 参考

- [Apache IoTDB 官网](https://iotdb.apache.org/)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache IoTDB 官方文档：架构](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Architecture.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的存储单元是「页 + 事务」，IoTDB 的是「region + 文件链表」。对照两者，给 agent 五条工程启示：

1. **先把工作单元定下来，再设计门面。** `StorageEngine` 只有一个 `dataRegionMap` 字段就能覆盖全部入口，是因为 region 是全系统唯一粒度。主核若新增一种存储模态，先问「它的工作单元和 page 是不是同一个粒度」，否则会得到两套并行的锁。
2. **`computeIfAbsent` 里不要抛异常。** IoTDB 用 `AtomicReference` 把异常搬出闭包，这个写法值得抄进主核 `catalog/` 的任何惰性建表路径 —— 否则并发映射可能进入中间态。
3. **恢复期门禁要分档。** 主核 `db_open()` 只有一个 `opened` 标志，恢复期间所有请求一起被挡；IoTDB 的 `isReadyForReadAndWrite` 与 `isReadyForNonReadWriteFunctions` 说明至少应把「前台读写」与「后台/运维」分开。
4. **「不存在」也要有对象。** `VirtualDataRegion` 让上层不必写 `if (region == null)`。主核里凡是用裸指针表示「没有」的接口（例如 `catalog_lookup` 返回 NULL），都可以考虑换成空对象，减少调用方的分支。
5. **删除路径要写成清单而不是靠 GC。** `deleteDataRegion` 九步资源拆除是有序的硬约束；主核 `db_close()` 若只置标志不按顺序释放 pager/WAL/后台线程，文件句柄与 mmap 都会漏。
