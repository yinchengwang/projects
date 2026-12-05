# -*- coding: utf-8 -*-
"""Apache IoTDB 机制清单（时序数据库，Java）。

盘点范围（`.cache/repos/iotdb`，codeload tarball，9628 文件、8851 个 `.java`）：
主源目录四个心跳包，全部按 main/java 计：

- `iotdb-core/datanode/src/main/java`：3042 个 `.java`、约 65.2 万行；
- `iotdb-core/node-commons/src/main/java`：1154 个、约 17.4 万行；
- `iotdb-core/confignode/src/main/java`：625 个、约 12.2 万行；
- `iotdb-core/consensus/src/main/java`：91 个、约 1.8 万行。

datanode 内部按职责分成 `storageengine/`（storage engine、memtable、flush、compaction、
wal、buffer、load）、`queryengine/`（plan / execution / transformation）、`schemaengine/`、
`pipe/`、`subscription/`、`consensus/`、`protocol/`、`service/`。

IoTDB 是「树模型 + 表模型」双语义的时序数据库，五条主线：

1. **存储引擎**：`StorageEngine` 是单例，用 `ConcurrentHashMap<DataRegionId, DataRegion>`
   持有全部 region；`DataRegion` 管一批 `TsFileProcessor` 与一个 `TsFileManager`；
2. **schema/metadata**：`SchemaEngine` 管 schema region，实现分内存态
   `SchemaRegionMemoryImpl` 与持久化 PBTree 态 `SchemaRegionPBTreeImpl`，变更走
   `SchemaLogWriter` 日志；
3. **写入**：`InsertTabletNode` 是列式批写载体，落盘前先按设备切分、再进 memtable；
4. **WAL/flush/compaction**：`WALNode` + `WALBuffer` 双缓冲；`FlushManager` 与
   `MemTableFlushTask` 把内存表刷成 TsFile；`CompactionScheduler` 与
   `SizeTieredCompactionSelector` 做合并；
5. **查询与集群**：SQL 走 `SqlParser` → `AstBuilder` → `StatementAnalyzer` →
   `TableLogicalPlanner` → `TableDistributedPlanGenerator` → `DriverScheduler`；
   集群元数据由 `ConfigNode`/`PartitionManager`/`DataPartitionTable` 提供。

源码锚点：`.cache/repos/iotdb`（只读盘点，未克隆）。
"""

GROUP_ORDER = [
    "A-存储引擎与元数据",
    "B-写入与 WAL",
    "C-内存表与刷盘",
    "D-文件格式与整理",
    "E-查询与集群",
]

_D = "iotdb-core/datanode/src/main/java/org/apache/iotdb/db"

MECHANISM_SPECS = [
    {
        "feature_group": "A-存储引擎与元数据",
        "feature": "storage-engine",
        "title": "存储引擎与 DataRegion 容器",
        "page_file": "a01-storage-engine.md",
        "boundary": "负责把一个 DataNode 上的全部 DataRegion 收成单例、给出 region 的建/删/恢复与查询入口；不负责查询计划、不负责文件格式编码。",
        "refs": [
            {"path": _D + "/storageengine/StorageEngine.java",
             "symbols": ["StorageEngine", "createDataRegion", "getDataRegion", "asyncRecover"]},
            {"path": _D + "/storageengine/dataregion/DataRegion.java",
             "symbols": ["DataRegion", "TsFileManager", "workSequenceTsFileProcessors", "insertLock"]},
            {"path": _D + "/storageengine/dataregion/VirtualDataRegion.java",
             "symbols": ["VirtualDataRegion", "IDataRegionForQuery", "EMPTY_QUERY_DATA_SOURCE"]},
        ],
    },
    {
        "feature_group": "A-存储引擎与元数据",
        "feature": "schema-mtree",
        "title": "Schema 树与元数据日志",
        "page_file": "a02-schema-mtree.md",
        "boundary": "负责时间序列/表的元数据建模、内存树与磁盘 B 树两种实现、以及元数据变更日志的重放；不负责数据点存储、不负责 SQL 语义。",
        "refs": [
            {"path": _D + "/schemaengine/SchemaEngine.java", "symbols": ["SchemaEngine"]},
            {"path": _D + "/schemaengine/schemaregion/impl/SchemaRegionPBTreeImpl.java",
             "symbols": ["SchemaRegionPBTreeImpl"]},
            {"path": _D + "/schemaengine/schemaregion/impl/SchemaRegionMemoryImpl.java",
             "symbols": ["SchemaRegionMemoryImpl"]},
            {"path": _D + "/schemaengine/schemaregion/mtree/IMTreeStore.java", "symbols": ["IMTreeStore"]},
            {"path": _D + "/schemaengine/schemaregion/logfile/SchemaLogWriter.java",
             "symbols": ["SchemaLogWriter"]},
        ],
    },
    {
        "feature_group": "B-写入与 WAL",
        "feature": "insert-tablet",
        "title": "Tablet 批写与写入计划节点",
        "page_file": "b01-insert-tablet.md",
        "boundary": "负责一次批写（行列对齐的 tablet）在计划层的表示、切分与序列化；不负责 memtable 结构、不负责刷盘时机。",
        "refs": [
            {"path": _D + "/queryengine/plan/planner/plan/node/write/InsertTabletNode.java",
             "symbols": ["InsertTabletNode", "splitByDevice", "serializeToWAL", "rowCount"]},
            {"path": _D + "/queryengine/plan/planner/plan/node/write/InsertNode.java",
             "symbols": ["InsertNode", "getDeviceID"]},
            {"path": _D + "/queryengine/plan/planner/plan/node/write/InsertRowsNode.java",
             "symbols": ["InsertRowsNode"]},
            {"path": _D + "/storageengine/dataregion/DataRegion.java",
             "symbols": ["insertTablet", "doInsert", "splitUnprocessedTabletRows"]},
        ],
    },
    {
        "feature_group": "B-写入与 WAL",
        "feature": "wal-checkpoint",
        "title": "WAL 双缓冲与检查点",
        "page_file": "b02-wal-checkpoint.md",
        "boundary": "负责写入日志的落盘、按 search index 截断与检查点记录；不负责 memtable 建表、不负责 TsFile 编码。",
        "refs": [
            {"path": _D + "/storageengine/dataregion/wal/WALManager.java",
             "symbols": ["WALManager", "applyForWALNode", "deleteWALNode"]},
            {"path": _D + "/storageengine/dataregion/wal/node/WALNode.java",
             "symbols": ["WALNode", "safelyDeletedSearchIndex", "walFilesByVersion"]},
            {"path": _D + "/storageengine/dataregion/wal/buffer/WALBuffer.java",
             "symbols": ["WALBuffer", "workingBuffer", "syncingBuffer", "ONE_THIRD_WAL_BUFFER_SIZE"]},
            {"path": _D + "/storageengine/dataregion/wal/buffer/WALEntryType.java",
             "symbols": ["WALEntryType", "INSERT_TABLET_NODE", "MEMORY_TABLE_SNAPSHOT"]},
            {"path": _D + "/storageengine/dataregion/wal/checkpoint/CheckpointManager.java",
             "symbols": ["CheckpointManager", "Checkpoint", "MemTableInfo"]},
        ],
    },
    {
        "feature_group": "C-内存表与刷盘",
        "feature": "memtable",
        "title": "内存表与 TsFileProcessor",
        "page_file": "c01-memtable.md",
        "boundary": "负责写入数据的驻留结构与「什么时候该刷」的本地判定；不负责把内存写成文件、不负责文件合并。",
        "refs": [
            {"path": _D + "/storageengine/dataregion/memtable/TsFileProcessor.java",
             "symbols": ["TsFileProcessor", "shouldFlush", "flushOneMemTable"]},
            {"path": _D + "/storageengine/dataregion/memtable/AbstractMemTable.java",
             "symbols": ["AbstractMemTable", "IMemTable"]},
            {"path": _D + "/storageengine/dataregion/memtable/PrimitiveMemTable.java",
             "symbols": ["PrimitiveMemTable"]},
            {"path": _D + "/storageengine/dataregion/memtable/WritableMemChunk.java",
             "symbols": ["WritableMemChunk"]},
            {"path": _D + "/storageengine/dataregion/memtable/AlignedWritableMemChunk.java",
             "symbols": ["AlignedWritableMemChunk"]},
        ],
    },
    {
        "feature_group": "C-内存表与刷盘",
        "feature": "flush-pipeline",
        "title": "刷盘任务与三级流水线",
        "page_file": "c02-flush-pipeline.md",
        "boundary": "负责把一个内存表写成 TsFile 并回填资源状态；不负责决定内存表里存什么、不负责合并已有文件。",
        "refs": [
            {"path": _D + "/storageengine/dataregion/flush/FlushManager.java",
             "symbols": ["FlushManager", "registerTsFileProcessor", "FlushThread"]},
            {"path": _D + "/storageengine/dataregion/flush/MemTableFlushTask.java",
             "symbols": ["MemTableFlushTask", "CHUNK_BUFFER_HEADROOM_NUMERATOR"]},
            {"path": _D + "/storageengine/dataregion/flush/pool/FlushTaskPoolManager.java",
             "symbols": ["FlushTaskPoolManager"]},
            {"path": _D + "/storageengine/dataregion/flush/pool/FlushSubTaskPoolManager.java",
             "symbols": ["FlushSubTaskPoolManager"]},
            {"path": _D + "/storageengine/dataregion/flush/TsFileFlushPolicy.java",
             "symbols": ["TsFileFlushPolicy", "DirectFlushPolicy"]},
        ],
    },
    {
        "feature_group": "D-文件格式与整理",
        "feature": "tsfile-resource",
        "title": "TsFile 资源与文件级时间索引",
        "page_file": "d01-tsfile-resource.md",
        "boundary": "负责一个 TsFile 的元数据（设备时间范围、版本、状态机、文件清单）与列式块写入的原语；不负责内存表结构、不负责合并策略。",
        "refs": [
            {"path": _D + "/storageengine/dataregion/tsfile/TsFileResource.java",
             "symbols": ["TsFileResource", "getTimeIndex", "TsFileResourceStatus"]},
            {"path": _D + "/storageengine/dataregion/tsfile/timeindex/ITimeIndex.java",
             "symbols": ["ITimeIndex", "getStartTime", "putEndTime"]},
            {"path": _D + "/storageengine/dataregion/tsfile/timeindex/ArrayDeviceTimeIndex.java",
             "symbols": ["ArrayDeviceTimeIndex"]},
            {"path": _D + "/storageengine/dataregion/tsfile/TsFileManager.java",
             "symbols": ["TsFileManager", "sequenceFiles", "unsequenceFiles", "TsFileResourceList"]},
            {"path": _D + "/storageengine/dataregion/tsfile/generator/TsFileNameGenerator.java",
             "symbols": ["TsFileNameGenerator", "generateNewTsFilePath"]},
            {"path": "iotdb-core/datanode/src/main/java/org/apache/tsfile/write/TsFilePrecalculatedChunkWriter.java",
             "symbols": ["TsFilePrecalculatedChunkWriter", "writeChunk", "ZERO_BUFFER_CAPACITY"]},
        ],
    },
    {
        "feature_group": "D-文件格式与整理",
        "feature": "compaction",
        "title": "分层合并与内外空间整理",
        "page_file": "d02-compaction.md",
        "boundary": "负责挑选待合并文件、估算内存、调度执行并记账；不负责接收写入、不负责查询侧裁剪。",
        "refs": [
            {"path": _D + "/storageengine/dataregion/compaction/schedule/CompactionScheduler.java",
             "symbols": ["CompactionScheduler"]},
            {"path": _D + "/storageengine/dataregion/compaction/schedule/CompactionTaskManager.java",
             "symbols": ["CompactionTaskManager", "MAX_WAITING_TIME", "candidateCompactionTaskQueue"]},
            {"path": _D + "/storageengine/dataregion/compaction/selector/impl/SizeTieredCompactionSelector.java",
             "symbols": ["SizeTieredCompactionSelector"]},
            {"path": _D + "/storageengine/dataregion/compaction/execute/task/CrossSpaceCompactionTask.java",
             "symbols": ["CrossSpaceCompactionTask"]},
            {"path": _D + "/storageengine/dataregion/compaction/schedule/constant/CompactionPriority.java",
             "symbols": ["CompactionPriority", "INNER_CROSS", "CROSS_INNER", "BALANCE"]},
            {"path": _D + "/storageengine/dataregion/compaction/schedule/constant/CompactionType.java",
             "symbols": ["CompactionType", "INNER_SEQ_COMPACTION", "CROSS_COMPACTION"]},
        ],
    },
    {
        "feature_group": "E-查询与集群",
        "feature": "sql-plan",
        "title": "SQL 解析到分布式计划",
        "page_file": "e01-sql-plan.md",
        "boundary": "负责把 SQL 文本变成带下推信息的分布式执行计划；不负责算子执行、不负责节点路由表的维护。",
        "refs": [
            {"path": _D + "/queryengine/plan/relational/sql/parser/SqlParser.java",
             "symbols": ["SqlParser"]},
            {"path": _D + "/queryengine/plan/relational/sql/parser/AstBuilder.java",
             "symbols": ["AstBuilder"]},
            {"path": _D + "/queryengine/plan/relational/analyzer/StatementAnalyzer.java",
             "symbols": ["StatementAnalyzer"]},
            {"path": _D + "/queryengine/plan/relational/planner/TableLogicalPlanner.java",
             "symbols": ["TableLogicalPlanner", "planOptimizers"]},
            {"path": _D + "/queryengine/plan/relational/planner/optimizations/LogicalOptimizeFactory.java",
             "symbols": ["LogicalOptimizeFactory"]},
            {"path": _D + "/queryengine/plan/relational/planner/optimizations/PushPredicateIntoTableScan.java",
             "symbols": ["PushPredicateIntoTableScan"]},
            {"path": _D + "/queryengine/plan/relational/planner/distribute/TableDistributedPlanGenerator.java",
             "symbols": ["TableDistributedPlanGenerator"]},
        ],
    },
    {
        "feature_group": "E-查询与集群",
        "feature": "execution-cluster",
        "title": "分片执行调度与集群分区路由",
        "page_file": "e02-execution-cluster.md",
        "boundary": "负责把计划分片成可调度的执行单元、按配额调度、并在节点间搬运数据块；同时负责集群侧的分区路由表。不负责 SQL 语义、不负责存储引擎内部读写。",
        "refs": [
            {"path": _D + "/queryengine/execution/schedule/DriverScheduler.java",
             "symbols": ["DriverScheduler", "readyQueue", "timeoutQueue", "LEVEL_TIME_MULTIPLIER"]},
            {"path": _D + "/queryengine/execution/schedule/task/DriverTask.java",
             "symbols": ["DriverTask"]},
            {"path": _D + "/queryengine/execution/fragment/FragmentInstanceManager.java",
             "symbols": ["FragmentInstanceManager"]},
            {"path": _D + "/queryengine/execution/exchange/MPPDataExchangeManager.java",
             "symbols": ["MPPDataExchangeManager"]},
            {"path": "iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/service/ConfigNode.java",
             "symbols": ["ConfigNode", "STARTUP_RETRY_NUM", "SEED_CONFIG_NODE_ID"]},
            {"path": "iotdb-core/confignode/src/main/java/org/apache/iotdb/confignode/manager/partition/PartitionManager.java",
             "symbols": ["PartitionManager", "regionMaintainer", "REGION_MAINTAINER_WORK_INTERVAL"]},
            {"path": "iotdb-core/node-commons/src/main/java/org/apache/iotdb/commons/partition/DataPartitionTable.java",
             "symbols": ["DataPartitionTable", "SeriesPartitionTable"]},
        ],
    },
]
