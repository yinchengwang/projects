---
project: iotdb
page_type: overview
display_name: Apache IoTDB
repo: https://github.com/apache/iotdb
license: Apache-2.0
language: Java
stars: 6438
stars_as_of: 2026-11-23
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/StorageEngine.java
    symbols: [StorageEngine, createDataRegion]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/DataRegion.java
    symbols: [DataRegion, TsFileManager]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/WALManager.java
    symbols: [WALManager]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/CompactionScheduler.java
    symbols: [CompactionScheduler]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/TableLogicalPlanner.java
    symbols: [TableLogicalPlanner]
  - path: iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/manager/partition/PartitionManager.java
    symbols: [PartitionManager]
---
## 一句话职责

Apache IoTDB 是用 Java 写的、面向工业物联网场景的时序数据库：它自己定义了一套列式文件格式 TsFile，用「存储组 + 设备 + 测点」的三级路径组织时间序列，DataNode 负责数据读写与查询执行、ConfigNode 负责分区与元数据，单机与分布式共用同一套数据面代码。

## 机制是什么

IoTDB 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 存储引擎与元数据。** `StorageEngine` 是 DataNode 进程里唯一的存储引擎门面，把「本节点的全部分区」收成一张 `ConcurrentHashMap<DataRegionId, DataRegion>`；`DataRegion` 才是真正的读写工作单元，内部持有 `TsFileManager`（管序文件与乱序文件两张链表）、工作中与待关闭的 `TsFileProcessor` 集合。元数据侧是另一棵树：`SchemaEngine` 之下按 `SchemaRegion` 切分，`SchemaRegionPBTreeImpl` 用 protobuf 序列化的树存 schema，`SchemaRegionMemoryImpl` 则是内存版，两者共用 `IMTreeStore` 接口，改动通过 `SchemaLogWriter` 落日志。

**B 写入与 WAL。** 写入计划被规划成 `InsertTabletNode` / `InsertRowsNode` / `InsertNode` 三类节点，`InsertTabletNode` 的 `splitByDevice` 把一次批写按设备拆开、`serializeToWAL` 负责落日志；`DataRegion.insertTablet` 拿到拆分结果后按时间分区再拆一次（`splitUnprocessedTabletRows`）。WAL 侧 `WALManager` 按 region 申请 `WALNode`，`WALBuffer` 用「工作缓冲 + 同步缓冲」的双缓冲结构（常量 `ONE_THIRD_WAL_BUFFER_SIZE` 决定切分点），`WALEntryType` 枚举了可重放的条目类型，`CheckpointManager` 用 `MemTableInfo` 记录检查点。

**C 内存表与刷盘。** `TsFileProcessor` 是「一个时间分区、一个文件」的处理者，`shouldFlush` 决定何时该刷，`flushOneMemTable` 执行单次刷盘；内存表实现分 `PrimitiveMemTable` 与对齐版，`WritableMemChunk` / `AlignedWritableMemChunk` 是列块级容器。刷盘流水线由 `FlushManager` 统一登记、`MemTableFlushTask` 做两级 pool 拆分（`FlushTaskPoolManager` 与 `FlushSubTaskPoolManager`），`TsFileFlushPolicy` 的 `DirectFlushPolicy` 是单机默认策略。

**D 文件格式与整理。** `TsFileResource` 是「一个 TsFile 的元数据侧代表」，持有 `ITimeIndex`（`ArrayDeviceTimeIndex` 是数组实现），因此查询不必先读文件内容就能裁掉不可能命中的文件；`TsFileManager` 维护有序 / 乱序两张 `TsFileResourceList`，`TsFileNameGenerator` 负责生成带版本号的路径。合并由 `CompactionScheduler` 调度、`CompactionTaskManager` 执行（有 `MAX_WAITING_TIME` 与候选队列），选择器以 `SizeTieredCompactionSelector` 为代表，跨空间合并用 `CrossSpaceCompactionTask`，`CompactionPriority` 与 `CompactionType` 两个枚举把「先做哪一种」写成了类型。

**E 查询与集群。** SQL 侧 `SqlParser` 解析出 AST、`AstBuilder` 构建、`StatementAnalyzer` 做语义分析、`TableLogicalPlanner` 生成逻辑计划，`LogicalOptimizeFactory` 装配优化规则（其中 `PushPredicateIntoTableScan` 是谓词下推），最后 `TableDistributedPlanGenerator` 切成分布式计划。执行侧 `DriverScheduler` 用 `readyQueue` / `timeoutQueue` 两个队列调度 `DriverTask`，`FragmentInstanceManager` 管分片实例，`MPPDataExchangeManager` 做节点间数据交换；集群侧 `ConfigNode` 启动、`PartitionManager` 维护分区（`regionMaintainer` 定时循环），`DataPartitionTable` 与 `SeriesPartitionTable` 两张表决定 region 归属。

**盘点范围**：仓库 9628 个文件，Java 源码集中在 `iotdb-core/` 下十余个模块（`datanode`、`confignode`、`node-commons`、`tsfile` 等）。本目录 10 篇只覆盖 `iotdb-core/datanode`、`iotdb-core/confignode`、`iotdb-core/node-commons` 三个模块的核心路径；`iotdb-client`（客户端协议）、`iotdb-core/metrics`（指标）不单独建页，只在相关页面里作为上下文出现。

## 怎么实现的

`iotdb-core/` 下 10 篇机制页按 5 组组织，每组 2 篇：

- **A-存储引擎与元数据**：`a01-storage-engine`（存储引擎与 DataRegion 容器）、`a02-schema-mtree`（Schema 树与元数据日志）
- **B-写入与 WAL**：`b01-insert-tablet`（Tablet 批写与写入计划节点）、`b02-wal-checkpoint`（WAL 双缓冲与检查点）
- **C-内存表与刷盘**：`c01-memtable`（内存表与 TsFileProcessor）、`c02-flush-pipeline`（刷盘任务与三级流水线）
- **D-文件格式与整理**：`d01-tsfile-resource`（TsFile 资源与文件级时间索引）、`d02-compaction`（分层合并与内外空间整理）
- **E-查询与集群**：`e01-sql-plan`（SQL 解析到分布式计划）、`e02-execution-cluster`（分片执行调度与集群分区路由）

**读的顺序建议**：先读 A 组建立「region 是工作单元、schema 是另一棵树」的双树直觉，再读 B 组看一次批写怎么从计划节点落到 WAL，C 组解释「内存表为什么要拆成三级流水线刷盘」；D 组是 IoTDB 最独特的部分 —— 文件级时间索引让查询不必打开文件；E 组把前面的存储概念串成一条端到端查询链。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确类名与方法的 Java 文件，且符号在正文里被真实解释。例如 `WALBuffer` 的 `workingBuffer` / `syncingBuffer` 两个字段与 `ONE_THIRD_WAL_BUFFER_SIZE` 常量可直接在源码里对照；`CompactionPriority` 的 `INNER_CROSS` / `CROSS_INNER` / `BALANCE` 与 `CompactionType` 的 `INNER_SEQ_COMPACTION` / `CROSS_COMPACTION` 都是可数的枚举值；`DriverScheduler` 的 `LEVEL_TIME_MULTIPLIER` 与 `ConfigNode` 的 `STARTUP_RETRY_NUM` / `SEED_CONFIG_NODE_ID` 都是命名常量。

## 关键取舍

**源码事实：** `StorageEngine` 用私有构造加 `InstanceHolder` 做单例，`createDataRegion` 的第一句是 `makeSureNoOldRegion`，且异常先存进 `AtomicReference` 再抛（因为在 `computeIfAbsent` 的函数体里抛会破坏并发映射语义）；`DataRegion` 有一把 `insertLock` 保护 schema、文件列表、工作中的 processor 与每设备的最后时间；`TsFileFlushPolicy` 的 javadoc 明写单机版刷盘与关文件不受约束，但分布式版关文件必须由 leader 决定；`VirtualDataRegion` 的 `tryReadLock` 永远返回 `true`、`readUnlock` 直接空转，因为对象本身无状态；`WALBuffer` 用工作缓冲 + 同步缓冲双结构；`TableDistributedPlanGenerator` 是逻辑计划到分布式计划的唯一出口。

**架构推论：**
- **IoTDB 把「设备 + 测点」的层级建模直接写进了存储布局，而不是事后叠一层索引。** 树形 schema（`SchemaRegion` 里的 `MTree`）与 TsFile 内部的 device-chunk 布局是对齐的，因此「按设备查询」是一次顺序读而不是一次索引查找。这个选择让写入路径极简，代价是「跨设备按测点聚合」这类查询需要更多合并工作。
- **文件级时间索引是 TsFile 最值钱的设计。** `TsFileResource` 持有 `ITimeIndex`，每个文件记录自己覆盖的时间范围（按设备），所以查询规划期就能把不可能命中的文件整个跳过。这把「读多少字节」的决策从「打开文件后」提前到了「打开文件前」，在时间序列这种强时间局部性的场景里收益极大。
- **有序 / 乱序两张文件表是把乱序写入问题显式化。** 实时数据走 seq 表，迟到数据走 unseq 表，两者不混；跨空间合并（`CrossSpaceCompactionTask`）专门负责把 unseq 并入 seq。相比「一律 LSM、靠 compaction 消化」，这个拆法让「迟到数据有多少」变成可观测的量，但代价是合并策略从一套变成两套。
- **元数据与数据是两套独立的树和两套独立的 region。** schema 走 `SchemaRegion`、数据走 `DataRegion`，二者分区规则不同、日志不同、恢复路径不同。这让 schema 变更与数据写入互不阻塞，但跨两棵树的原子性只能靠上层协调。
- **刷盘被拆成三级流水线（整理 → 排序 → 编码写），每级独立线程池。** 这是「用更多线程换写入吞吐」的典型取舍，代价是关文件时机与内存占用估算变复杂（`CHUNK_BUFFER_HEADROOM_NUMERIC` 这类常量就是在为估算留余量）。
- **每一处「不可以」都有对应类型或断言，而不是靠文档约定。** `makeSureNoOldRegion`、`TsFileResourceStatus`、`CompactionPriority`、`SchemaRegionPBTreeImpl` 的锁、`DirectFlushPolicy` 的 leader 约束 —— 都是把规则编码进结构。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套 latch、单套 WAL、单套 MVCC 事务**的内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、可见性判断集中在 `txn/` 一处，一条写入从拿到 latch 到返回可以在一个函数栈里读完。IoTDB 把这条路径拆成了：`InsertTabletNode` 拆分 → `DataRegion.insertTablet` 再按时间分区拆 → 写 memtable → 序列化进 `WALBuffer` 的工作缓冲 → 后台同步到磁盘 → `FlushManager` 登记 → 三级 pool 异步刷盘 → `TsFileResource` 更新索引；元数据更新又是另一条 `SchemaLogWriter` 的路径。**同一个「这次写入是否持久、是否可见」的问题，在主核里读 `wal/` 与 `txn/` 两个目录，在 IoTDB 里要读 `InsertTabletNode`、`DataRegion`、`WALManager`、`WALNode`、`WALBuffer`、`CheckpointManager`、`FlushManager`、`MemTableFlushTask` 八处。** 这是「为工业写入吞吐做极致流水线化」的必然代价：链路上每一段都能独立调参，但也意味着任何一致性问题都要跨八个文件取证。

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/iotdb` 下）：

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/` —— 存储引擎主体。入口 `StorageEngine.java`（单例门面、`createDataRegion` / `deleteDataRegion` / `asyncRecover`）、`dataregion/DataRegion.java`（读写工作单元、`insertLock`、两张 `TsFileProcessor` 表）、`dataregion/VirtualDataRegion.java`（查询专用空壳）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/schemaengine/` —— 元数据树。`SchemaEngine.java`、`schemaregion/impl/SchemaRegionPBTreeImpl.java`、`schemaregion/impl/SchemaRegionMemoryImpl.java`、`schemaregion/mtree/IMTreeStore.java`、`schemaregion/logfile/SchemaLogWriter.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/wal/` —— WAL 全链路。`WALManager.java`、`node/WALNode.java`、`buffer/WALBuffer.java`、`buffer/WALEntryType.java`、`checkpoint/CheckpointManager.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/` —— `TsFileProcessor.java`、`AbstractMemTable.java`、`PrimitiveMemTable.java`、`WritableMemChunk.java`、`AlignedWritableMemChunk.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/` —— `FlushManager.java`、`MemTableFlushTask.java`、`pool/FlushTaskPoolManager.java`、`pool/FlushSubTaskPoolManager.java`、`TsFileFlushPolicy.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/` —— `TsFileResource.java`、`timeindex/ITimeIndex.java`、`timeindex/ArrayDeviceTimeIndex.java`、`TsFileManager.java`、`generator/TsFileNameGenerator.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/` —— `schedule/CompactionScheduler.java`、`schedule/CompactionTaskManager.java`、`selector/impl/SizeTieredCompactionSelector.java`、`execute/task/CrossSpaceCompactionTask.java`、`schedule/constant/CompactionPriority.java`、`schedule/constant/CompactionType.java`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/` —— `plan/planner/plan/node/write/`（`InsertTabletNode.java` / `InsertNode.java` / `InsertRowsNode.java`）、`plan/relational/sql/parser/SqlParser.java`、`plan/relational/sql/parser/AstBuilder.java`、`plan/relational/analyzer/StatementAnalyzer.java`、`plan/relational/planner/TableLogicalPlanner.java`、`plan/relational/planner/optimizations/LogicalOptimizeFactory.java`、`plan/relational/planner/optimizations/PushPredicateIntoTableScan.java`、`plan/relational/planner/distribute/TableDistributedPlanGenerator.java`、`execution/schedule/DriverScheduler.java`、`execution/fragment/FragmentInstanceManager.java`、`execution/exchange/MPPDataExchangeManager.java`。
- `iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/` —— `service/ConfigNode.java`、`manager/partition/PartitionManager.java`。
- `iotdb-core/node-commons/src/main/java/org/apache/iotdb/commons/partition/DataPartitionTable.java` —— 含 `SeriesPartitionTable`。

未建页但作为上下文引用的模块：`iotdb-client/`（客户端协议与连接池）、`iotdb-core/metrics/`（指标暴露）、`iotdb-core/tsfile/` 的写入器部分（`TsFilePrecalculatedChunkWriter` 在 d01 里作为写出侧引用）。

## 参考

- [Apache IoTDB 官网](https://iotdb.apache.org/)
- [Apache IoTDB 官方文档](https://iotdb.apache.org/UserGuide/latest/QuickStart/QuickStart.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [TsFile 文件格式说明](https://iotdb.apache.org/UserGuide/latest/Basic-Concept/Data-Model-and-Terminology.html)
- [Apache TsFile 独立仓库](https://github.com/apache/tsfile)

## 与主核 / AI 的关系

主核 `engine/db/` 与 IoTDB 代表两种不同的数据库组织方式：**单进程事务内核**与**面向工业写入吞吐的流水线式时序引擎**。对照两者，给 agent 五条工程启示：

1. **先确定「工作单元」和「元数据树」，再谈其它一切。** 主核的工作单元是「页 + 事务」，IoTDB 的工作单元是「DataRegion」，且元数据是另一棵独立的树（`SchemaRegion`）。定了这两样，分区、日志、文件归属、查询裁剪、恢复路径全都跟着定。agent 接手陌生代码库时，第一步该问的是「这里的工作单元是什么、元数据存在哪」，而不是先读入口函数。
2. **把「读多少字节」的决策尽可能提前。** `TsFileResource` 持有 `ITimeIndex`，让查询规划期就能跳过整文件。主核若要做时序或列存模态，同样需要在「页 / 段 / 文件」每一级都留下区间摘要，否则每次查询都要先打开才知道有没有数据。
3. **把「乱序」当成一等问题而不是异常。** IoTDB 用 seq / unseq 两张文件表显式区分准时与迟到数据，再用跨空间合并消化。主核若要支持乱序到达，也应该把这个状态显式建模，而不是靠「反正 compaction 会收拾」蒙混过去。
4. **每一级流水线都要能独立观测与限流。** `FlushManager` 的登记、`FlushTaskPoolManager` / `FlushSubTaskPoolManager` 的两级池、`CompactionTaskManager` 的候选队列 —— 都是为了让「哪一级堵了」可观测。主核里若有异步阶段，必须同样给每级留计数与超时。
5. **常量的理由比常量的值更重要。** `ONE_THIRD_WAL_BUFFER_SIZE` 的三分之一是同步缓冲水位、`CHUNK_BUFFER_HEADROOM_NUMERIC` 是内存估算余量、`MAX_WAITING_TIME` 是合并任务排队上限、`LEVEL_TIME_MULTIPLIER` 是调度队列的时间倍率 —— 每一个都能追到具体的压力来源。主核的 `#define` 若有调优来源，注释里必须留证据，否则下一个人（或下一个 agent）会随手改掉。
