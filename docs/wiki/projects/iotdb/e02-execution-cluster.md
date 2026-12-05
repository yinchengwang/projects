---
project: iotdb
feature: execution-cluster
title: 分片执行调度与集群分区路由
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/schedule/DriverScheduler.java
    symbols: [DriverScheduler, readyQueue, timeoutQueue, LEVEL_TIME_MULTIPLIER]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/schedule/task/DriverTask.java
    symbols: [DriverTask]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/fragment/FragmentInstanceManager.java
    symbols: [FragmentInstanceManager]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/exchange/MPPDataExchangeManager.java
    symbols: [MPPDataExchangeManager]
  - path: iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/service/ConfigNode.java
    symbols: [ConfigNode, STARTUP_RETRY_NUM, SEED_CONFIG_NODE_ID]
  - path: iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/manager/partition/PartitionManager.java
    symbols: [PartitionManager, regionMaintainer, REGION_MAINTAINER_WORK_INTERVAL]
  - path: iotdb-core/node-commons/src/main/java/org/apache/iotdb/commons/partition/DataPartitionTable.java
    symbols: [DataPartitionTable, SeriesPartitionTable]
---
## 一句话职责

这一页讲两件事：**DataNode 内怎么调度执行**（`FragmentInstanceManager` 管一次查询的分片实例，`DriverScheduler` 把 driver 排进多级优先队列，`MPPDataExchangeManager` 在节点间搬 `TsBlock`），以及 **ConfigNode 怎么回答「数据在哪」**（`PartitionManager` 维护 schema/data 分区表，`DataPartitionTable` 是「序列分区 × 时间分区 -> region」的映射）。它不负责 SQL 语义，也不碰存储引擎内部读写。

## 机制是什么

**`DriverScheduler` 是「三级配额 + 两条队列 + 一组线程」的结构。** 常量把配额讲清了：`QUERY_MAX_CAPACITY = config.getMaxAllowedConcurrentQueries()`、`WORKER_THREAD_NUM = memoryConfig.getQueryThreadCount()`、`TASK_MAX_CAPACITY = QUERY_MAX_CAPACITY * config.getDegreeOfParallelism()`、`QUERY_TIMEOUT_MS = config.getQueryTimeoutThreshold()`，以及 `LEVEL_TIME_MULTIPLIER = 2`。字段：`readyQueue`（`IndexedBlockingReserveQueue<DriverTask>`）、`timeoutQueue`（`IndexedBlockingQueue<DriverTask>`）、`Set<DriverTask> blockedTasks`、`Map<QueryId, Map<FragmentInstanceId, Set<DriverTask>>> queryMap`（三级索引：查询 → 分片实例 → 任务）、`ITaskScheduler scheduler`、`nextDriverTaskHandleId`、`MPPDataExchangeManager blockManager`。

**`start()` 用 `ThreadProducer` 造同名带序号的 worker 线程。** 循环 `WORKER_THREAD_NUM` 次，每次起一个名为 `QUERY_WORKER-<i>` 的 `DriverTaskThread`，构造参数里带上 `readyQueue` 与 `scheduler`；`ThreadProducer.produce` 里通过 `threads.set(index, newThread)` 把新线程登记回数组 —— 这是「线程自替换」（thread respawn）的写法：worker 线程异常退出后能由 producer 再起一个替补。

**`DriverTask` 是调度最小单元，字段就是它要记住的全部状态。** 类注释一句话：`DriverTaskThread` 的调度元素，包装单个 `Driver`。字段：`IDriver driver`、`DriverTaskStatus status`、`long ddl`（截止时间）、`Lock lock`、`boolean isHighestPriority`、`AtomicReference<Throwable> abortCause`、`AtomicReference<Priority> priority`、`DriverTaskHandle driverTaskHandle`、`lastEnterReadyQueueTime` / `lastEnterBlockQueueTime` / `reservedInReadyQueue` 三个时间与标志、`long estimatedMemorySize`。另有一个无参构造造 `StubFragmentInstance` 的 dummy 实例给 queryHolder 用 —— 空对象模式在这里也出现了。

**`MPPDataExchangeManager` 同时是 thrift 服务端与本地队列管理者。** 内部类 `MPPDataExchangeServiceImpl implements MPPDataExchangeService.Iface`，字段两套指标 `DataExchangeCostMetricSet` / `DataExchangeCountMetricSet`；其中一个 handler 是 `fetchDeviceEntrySegment(TFetchDeviceEntrySegmentReq)`，内部用 `DeviceEntrySpillManager` —— 即「设备条目」这种大结果会落盘再分段拉取。

**集群侧的分区表是三层嵌套 Map。** `DataPartitionTable` 的字段只有 `Map<TSeriesPartitionSlot, SeriesPartitionTable> dataPartitionMap`（`ConcurrentHashMap`），注释：线程安全地取某个 database 下的 DataPartition，参数是「序列分区槽 + 时间分区槽」，返回值写进传入的 `DataPartitionTable`。配合 `SchemaPartitionTable` 就是「元数据分区表 + 数据分区表」两张。

**`PartitionManager` 是分区表的唯一写入口。** 字段：`IManager configManager`、`PartitionInfo partitionInfo`、`SeriesPartitionExecutor executor`（由 `CONF.getSeriesPartitionExecutorClass()` 反射构造）、`Object scheduleMonitor`（注释：监视 leader 变更）、`regionMaintainer`（单线程定时池，`REGION_MAINTAINER_WORK_INTERVAL = 10` 秒一次）、`currentRegionMaintainerFuture`、`AtomicBoolean dataPartitionTableIntegrityCheckProcedureRunning`。方法名就是能力清单：`getOrCreateDataPartition`、`getOrCreateSchemaPartition`、`getDataPartition`、`getSchemaPartition`、`generateAndAllocateRegionGroups`、`autoExtendRegionGroupIfNecessary`、`proactiveExtendRegionGroupIfNecessary`、`maintainRegionReplicas`、`startRegionCleaner` / `stopRegionCleaner`、`dataPartitionTableIntegrityCheck`。

## 怎么实现的

**ConfigNode 的启动是「重试 + 排队 + 升主」三段。** `ConfigNode` 常量：`STARTUP_RETRY_NUM = 20`、`STARTUP_RETRY_INTERVAL_IN_MS = TimeUnit.SECONDS.toMillis(3)`、`SCHEDULE_WAITING_RETRY_NUM = (int)(COMMON_CONFIG.getCnConnectionTimeoutInMS() / STARTUP_RETRY_INTERVAL_IN_MS)`、`SEED_CONFIG_NODE_ID = 0`、`INIT_NON_SEED_CONFIG_NODE_ID = -1`。`active()` 的顺序是：`processPid()` → `addShutDownHook()` → `setUpInternalServices()` → `initConfigManager()`；若是重启进程则 `initConsensusManager()` → `upgrade()` → `waitForLeaderElected()` → `setUpMetricService()`，且源码注释特别说明「我们总是设置 Seed-Config」。

## 关键取舍

**源码事实：** `DriverScheduler` 的 `TASK_MAX_CAPACITY = QUERY_MAX_CAPACITY * degreeOfParallelism` 且 `LEVEL_TIME_MULTIPLIER = 2`；`DriverTask` 同时持 `ddl`、`AtomicReference<Priority>`、`estimatedMemorySize` 与三个入队时刻；`DriverScheduler.start()` 用 `ThreadProducer` 做线程自替换；`PartitionManager` 用单线程定时池每 `REGION_MAINTAINER_WORK_INTERVAL` 秒清理 region；`ConfigNode` 的启动重试是 20 次 × 3 秒；`DataPartitionTable` 的三层嵌套 Map 里 `TSeriesPartitionSlot -> SeriesPartitionTable`。

**架构推论：**
- **配额分三层（查询数 / 任务数 / 线程数），是为了让「一个慢查询」不能吃满全部 worker。** 若只限线程数，一个把并行度拉到上限的查询就能独占所有 worker；`TASK_MAX_CAPACITY` 用「查询数 × 并行度」封顶，保证每个查询都有摊分的份额。
- **`ddl` 与 `Priority` 并存，等于同时支持绝对截止与相对优先级。** 只有 priority 时无法保证「这条查询必须在 N 秒内开始」；只有 ddl 时无法在同 ddl 的任务间做公平。
- **线程自替换是为了对抗 driver 的异常。** 用户 UDF 或算子可能抛 `Error`，若 worker 线程因此死掉且不补，调度能力会逐次衰减。`ThreadProducer` 把「补一个同名线程」变成框架行为。
- **region 清理走独立定时线程而不是顺手做。** `RegionCleaner` 每 10 秒扫一遍，与请求路径解耦；若在请求路径里顺手删 region，会把延迟打到用户身上。

**而有一处主核明显更强：** 主核 `engine/db/` 的「数据在哪」是一个函数调用：给 page id 就从 buffer pool 拿到，buffer pool 就代表全库存储。IoTDB 要回答同样的问题需要跨三层：`SeriesPartitionExecutor` 算序列分区槽 → `DataPartitionTable` 查时间分区到 region → `PartitionInfo`/`getReplicaSets` 找持有该 region 的 DataNode，再经 `MPPDataExchangeManager` 把结果搬回来。更关键的是**这份路由表可能过期**：`DataPartitionTable` 由 ConfigNode 维护、经心跳同步到 DataNode，节点重启或迁移期间路由与真实归属会短暂不一致，`regionMaintainer` 与 `dataPartitionTableIntegrityCheck` 就是为修这种不一致而存在的。主核不存在这类问题，因为它没有第二个节点。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/schedule/DriverScheduler.java` —— 四个配额常量、`readyQueue` / `timeoutQueue` / `blockedTasks` / `queryMap` 四类结构、`start()` 里 `ThreadProducer` 的线程自替换、`LEVEL_TIME_MULTIPLIER = 2`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/schedule/task/DriverTask.java` —— `ddl` / `priority` / `estimatedMemorySize` / `lastEnterReadyQueueTime` / `reservedInReadyQueue` 字段组、`abortCause` 的原子引用、给 queryHolder 用的 dummy 构造。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/fragment/FragmentInstanceManager.java` —— 分片实例的生命周期管理（一次查询由多个 `FragmentInstance` 组成）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/execution/exchange/MPPDataExchangeManager.java` —— 内部 thrift 服务类 `MPPDataExchangeServiceImpl`、`fetchDeviceEntrySegment` 与 `DeviceEntrySpillManager`、两套指标。
- `iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/service/ConfigNode.java` —— `STARTUP_RETRY_NUM = 20` / `STARTUP_RETRY_INTERVAL_IN_MS = 3s` / `SCHEDULE_WAITING_RETRY_NUM` / `SEED_CONFIG_NODE_ID = 0` / `INIT_NON_SEED_CONFIG_NODE_ID = -1`、`active()` 的六步与重启分支的 `initConsensusManager` → `upgrade` → `waitForLeaderElected`。
- `iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/manager/partition/PartitionManager.java` —— `partitionInfo`、`SeriesPartitionExecutor` 的反射构造、`regionMaintainer` 单线程定时池与 `REGION_MAINTAINER_WORK_INTERVAL = 10`、`getOrCreateDataPartition` / `getOrCreateSchemaPartition` 的成对形态、`dataPartitionTableIntegrityCheckProcedureRunning`。
- `iotdb-core/node-commons/src/main/java/org/apache/iotdb/commons/partition/DataPartitionTable.java` —— `Map<TSeriesPartitionSlot, SeriesPartitionTable>` 与「线程安全地取 DataPartition」的 javadoc。

## 参考

- [Apache IoTDB 官方文档：集群架构](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Cluster-data-partitioning.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache IoTDB 官网](https://iotdb.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 是单节点、无路由层；IoTDB 的执行与元数据分处 DataNode 与 ConfigNode。对照两者，给 agent 五条启示：

1. **配额要按「层」分开设限。** 查询数、任务数、线程数三个上限让慢查询无法独占资源。主核若引入并行执行，先定这三个数再写调度器。
2. **截止时间与优先级并存，不要只留一个。** `ddl` 保证绝对时限、`Priority` 保证同类公平。主核的任何任务队列若只有 FIFO，一次大任务就会阻塞所有小任务。
3. **线程崩溃要能自愈。** `ThreadProducer` 的自替换写法值得抄进任何承载用户代码的线程池；主核若执行 UDF，必须有等价机制否则会静默降级。
4. **路由表要能被校验。** `dataPartitionTableIntegrityCheck` 与 `regionMaintainer` 说明作者不相信「路由表永远正确」。主核若将来做分片，必须同时写检查与修复。
5. **大结果要能落盘分段拉。** `DeviceEntrySpillManager` 让「设备条目」这种可能上百万条的结果不撑爆内存。主核的查询结果集若全在内存里拼装，大数据量下必然 OOM。
