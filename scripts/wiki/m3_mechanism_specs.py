# -*- coding: utf-8 -*-
"""Uber M3 / M3DB 机制清单（Go 分布式时序数据库）。

盘点范围：`.cache/repos/m3`（codeload tarball，3702 文件）。Go 源码全部在 `src/` 下，
排除 `_test.go` 后共 1712 个文件、约 47.7 万行；含测试共 2789 个 `.go`、1077 个测试文件。
按目录的非测试文件数 / 行数分布：

- `src/dbnode` 479 文件 / 16.5 万行 —— 单节点核心（`storage` 171、`persist` 62、
  `client` 57、`encoding` 39、`namespace` 27、`network` 20、`sharding` 3）；
- `src/query` 316 文件 / 7.2 万行 —— 查询层（`promql` 解析器、`executor`、`block`、
  `functions`、`storage`、`parser/m3ql`）；
- `src/cluster` 99 文件 / 2.8 万行 —— `placement`（28 文件：algo / planner / selector /
  storage / service）、`shard`、`kv/etcd`、`services/leader`；
- `src/metrics` 113 文件 / 2.9 万行 —— `aggregation`（聚合类型与 64 位压缩 ID）、
  `matcher`、`rules`；
- `src/aggregator` 123 文件 / 2.8 万行 —— 独立聚合服务（`aggregation/counter|gauge|timer`）；
- `src/m3ninx` 118 文件 / 2.0 万行 —— 倒排索引库（`index/segment/mem|fst`、`search/query`、
  `postings`），被 dbnode 的 `storage/index` 复用；
- 其它：`cmd` 112、`m3em` 41、`msg` 55、`x` 208。

项目定位：M3DB 是**分片复制 + 本地 commitlog/WAL + 时间块文件集**的时序库。它不做全局
排序合并的 LSM，而是把「一个时间块（block）内的一段 series 数据」编码成一条不可变的
压缩流，落到 **fileset**（每块一组 data/index/summary/bloom/info/checkpoint 文件）里；
内存里只有当前块的写缓冲与倒排索引的可变段。集群侧靠 **placement** 把 shard 分给
instance，靠 **repair** 对齐副本，靠 **一致性级别** 在读写路径上决定等几个副本。

五个机制域（每组 2 篇，共 10 篇）：

1. **A-分片与写路径**：murmur3 分片集合（`ShardSet` / `HashFn`）与 shard 内的 series
   写路径（异步插入队列、Entry 引用计数）；写批到 commitlog 与读写一致性级别
   （one/majority/all 及 unstrict 变体）。
2. **B-提交日志与轮转**：commitlog 的写等待/写后端策略、chunk 头校验与队列上限；
   flush 管理器的 warm flush → commitlog 轮转 → snapshot → index flush 四段顺序，
   以及 `retention.FlushTimeStart/End` 划定的可刷块区间。
3. **C-索引与编码**：倒排索引 block 的 open/sealed/closed 状态机与可变段合并（含冷写
   段）；M3TSZ 的 delta-of-delta 时间戳与 int 优化（multiplier + 有效位跟踪）。
4. **D-集群分配与修复**：placement 的不可变快照 + `CheckAndSet` 版本化存储、sharded
   algorithm 的加节点/搬迁/均衡；repair 的元数据比对与两种策略（默认短路 vs 全扫）。
5. **E-查询与聚合**：查询引擎的 compile→plan→execute 三段与 PromQL/M3QL 两条解析路径、
   block 迭代器契约；聚合类型（counter/gauge/timer 三套累加器）与 64 位聚合 ID 压缩。
"""

GROUP_ORDER = [
    "A-分片与写路径",
    "B-提交日志与轮转",
    "C-索引与编码",
    "D-集群分配与修复",
    "E-查询与聚合",
]

MECHANISM_SPECS = [
    # ============ A-分片与写路径 ============
    {
        "feature_group": "A-分片与写路径",
        "feature": "shard-series",
        "title": "murmur3 分片集合与 shard 内 series 存储",
        "page_file": "a01-shard-series.md",
        "boundary": "负责把 series ID 哈希成一个 shard 号（ShardSet + HashFn），"
                    "以及在单个 shard 内维护 series 表的并发访问、异步插入队列与 Entry 引用计数；"
                    "不负责跨节点的 shard 归属（那是 placement）也不负责数据落盘（那是 persist/fs）。",
        "refs": [
            {"path": "src/dbnode/sharding/shardset.go",
             "symbols": ["NewShardSet", "Lookup", "NewHashFn", "validateShards",
                         "DefaultHashFn", "NewShards"]},
            {"path": "src/dbnode/sharding/types.go",
             "symbols": ["ShardSet", "HashFn", "HashGen"]},
            {"path": "src/dbnode/storage/shard.go",
             "symbols": ["dbShard", "writeAndIndex", "writableSeries",
                         "TryRetrieveSeriesAndIncrementReaderWriterCount"]},
            {"path": "src/dbnode/storage/shard_insert_queue.go",
             "symbols": ["dbShardInsertQueue", "insertLoop", "Insert",
                         "dbShardInsertBatch", "Rotate"]},
            {"path": "src/dbnode/storage/entry.go",
             "symbols": ["Entry", "NewEntry", "NeedsIndexUpdate", "SeriesRef"]},
            {"path": "src/cluster/shard/types.go",
             "symbols": ["State", "Shard", "Initializing", "Available", "Leaving"]},
        ],
    },
    {
        "feature_group": "A-分片与写路径",
        "feature": "write-path-consistency",
        "title": "写批路径与读写一致性级别",
        "page_file": "a02-write-path-consistency.md",
        "boundary": "负责一次写批从 db.WriteBatch 到 shard 写、索引插入、commitlog 提交的编排，"
                    "以及一次写/读操作要等多少个副本才算成功的判定函数；"
                    "不负责 commitlog 的磁盘帧格式，也不负责副本之间事后如何对齐（repair）。",
        "refs": [
            {"path": "src/dbnode/storage/database.go",
             "symbols": ["writeBatch", "WriteBatch", "commitLog", "SetSkipWrite"]},
            {"path": "src/dbnode/topology/consistency_level.go",
             "symbols": ["ConsistencyLevel", "ReadConsistencyLevel", "WriteConsistencyAchieved",
                         "ReadConsistencyAchieved", "ReadConsistencyTermination"]},
            {"path": "src/dbnode/client/session.go",
             "symbols": ["WriteConsistencyAchieved", "ReadConsistencyTermination",
                         "NumDesiredForReadConsistency"]},
            {"path": "src/dbnode/storage/series/series.go",
             "symbols": ["NewDatabaseSeries", "Write", "ReadEncoded", "bootstrapWrite"]},
        ],
    },

    # ============ B-提交日志与轮转 ============
    {
        "feature_group": "B-提交日志与轮转",
        "feature": "commitlog",
        "title": "提交日志的写等待策略与 chunk 校验",
        "page_file": "b01-commitlog.md",
        "boundary": "负责单节点 commitlog 的写入语义（写等待 / 写后端）、队列上限与失败策略、"
                    "chunk 头的长度与校验和布局、以及日志文件的轮转与重放读取；"
                    "不负责何时触发轮转（那是 flush manager 的编排）。",
        "refs": [
            {"path": "src/dbnode/persist/fs/commitlog/types.go",
             "symbols": ["CommitLog", "Strategy", "FailureStrategy", "LogEntry"]},
            {"path": "src/dbnode/persist/fs/commitlog/commit_log.go",
             "symbols": ["commitLog", "NewCommitLog", "WriteBatch", "RotateLogs",
                         "flushEvery", "ErrCommitLogQueueFull"]},
            {"path": "src/dbnode/persist/fs/commitlog/writer.go",
             "symbols": ["writer", "chunkHeaderLen", "fsChunkWriter", "Write", "Flush"]},
            {"path": "src/dbnode/persist/fs/commitlog/options.go",
             "symbols": ["defaultStrategy", "defaultFlushSize", "defaultBlockSize",
                         "MaximumQueueSizeQueueChannelSizeRatio"]},
            {"path": "src/dbnode/persist/fs/commitlog/reader.go",
             "symbols": ["NewReader", "readLogEntry", "readInfo"]},
        ],
    },
    {
        "feature_group": "B-提交日志与轮转",
        "feature": "flush-rotation",
        "title": "flush 管理器的四段顺序与 block 轮转",
        "page_file": "b02-flush-rotation.md",
        "boundary": "负责一次 tick 内 warm flush、commitlog 轮转、snapshot、index flush 的固定顺序与"
                    "互斥状态机，以及由保留期算出「哪些 block 该刷」的时间区间；"
                    "不负责单个 series 缓冲如何合并（那在 series/buffer.go）。",
        "refs": [
            {"path": "src/dbnode/storage/flush.go",
             "symbols": ["flushManager", "Flush", "dataWarmFlush", "dataSnapshot",
                         "indexFlush", "namespaceFlushTimes"]},
            {"path": "src/dbnode/retention/times.go",
             "symbols": ["FlushTimeStart", "FlushTimeEnd"]},
            {"path": "src/dbnode/persist/fs/files.go",
             "symbols": ["FileSetFile", "ReadInfoFiles", "DataFiles",
                         "FilesetPathFromTimeAndIndex"]},
            {"path": "src/dbnode/persist/fs/write.go",
             "symbols": ["NewWriter", "WriteAll", "writeIndex", "writeInfoFileContents",
                         "writeCheckpointFile"]},
            {"path": "src/dbnode/storage/series/buffer.go",
             "symbols": ["dbBuffer", "BufferBucketVersions", "WarmFlush",
                         "writableBucketVersion", "bucketVersionsAtCreate"]},
        ],
    },

    # ============ C-索引与编码 ============
    {
        "feature_group": "C-索引与编码",
        "feature": "inverted-index",
        "title": "倒排索引 block 状态机与可变段合并",
        "page_file": "c01-inverted-index.md",
        "boundary": "负责 namespace 级倒排索引的 block 生命周期（open/sealed/closed）、"
                    "可变段的写入与前后台合并、冷写段的路由，以及索引落盘前的段构建；"
                    "不负责 FST 文件格式本身（那在 m3ninx/index/segment/fst）。",
        "refs": [
            {"path": "src/dbnode/storage/index.go",
             "symbols": ["nsIndex", "newNamespaceIndex", "WriteBatch",
                         "BackgroundCompact", "flushBlock"]},
            {"path": "src/dbnode/storage/index/block.go",
             "symbols": ["NewBlock", "Seal", "EvictMutableSegments", "QueryWithIter",
                         "NeedsMutableSegmentsEvicted"]},
            {"path": "src/dbnode/storage/index/mutable_segments.go",
             "symbols": ["mutableSegments", "backgroundCompactWithLock",
                         "foregroundCompactWithBuilder", "NeedsEviction"]},
        ],
    },
    {
        "feature_group": "C-索引与编码",
        "feature": "m3tsz-encoding",
        "title": "M3TSZ 的 delta-of-delta 时间戳与 int 优化",
        "page_file": "c02-m3tsz-encoding.md",
        "boundary": "负责一个 block 内 series 数据点的二进制压缩格式：时间戳的 delta-of-delta 编码、"
                    "值的 int 优化（10 的幂乘子）与重复值/有效位数复用、以及对应的解码迭代器；"
                    "不负责按哪个 block 边界切分（那由 retention 与 flush 决定）。",
        "refs": [
            {"path": "src/dbnode/encoding/m3tsz/encoder.go",
             "symbols": ["NewEncoder", "Encode", "writeFirstValue", "writeNextValue",
                         "writeIntVal", "writeIntSigMult"]},
            {"path": "src/dbnode/encoding/m3tsz/timestamp_encoder.go",
             "symbols": ["TimestampEncoder", "WriteTime",
                         "writeDeltaOfDeltaTimeUnitUnchanged"]},
            {"path": "src/dbnode/encoding/m3tsz/m3tsz.go",
             "symbols": ["convertToIntFloat", "createMultipliers", "maxMult", "numMultBits"]},
            {"path": "src/dbnode/encoding/m3tsz/int_sig_bits_tracker.go",
             "symbols": ["IntSigBitsTracker", "TrackNewSig"]},
            {"path": "src/dbnode/encoding/m3tsz/iterator.go",
             "symbols": ["NewReaderIterator", "Next", "Current"]},
        ],
    },

    # ============ D-集群分配与修复 ============
    {
        "feature_group": "D-集群分配与修复",
        "feature": "placement-allocation",
        "title": "placement 版本化存储与 shard 搬迁算法",
        "page_file": "d01-placement-allocation.md",
        "boundary": "负责集群分片归属的唯一事实来源（placement 快照 + etcd 里的版本化"
                    " CheckAndSet 写入）、以及加实例/减实例/换实例时的 shard 搬迁与均衡决策；"
                    "不负责节点本地如何执行搬迁（那是 bootstrap 与 shard 状态机）。",
        "refs": [
            {"path": "src/cluster/placement/placement.go",
             "symbols": ["Placement", "NewPlacement", "InstancesForShard", "Validate"]},
            {"path": "src/cluster/placement/storage/storage.go",
             "symbols": ["NewPlacementStorage", "CheckAndSet", "Placement", "Watch"]},
            {"path": "src/cluster/placement/algo/sharded.go",
             "symbols": ["shardedPlacementAlgorithm", "InitialPlacement", "BalanceShards",
                         "MarkAllShardsAvailable"]},
            {"path": "src/cluster/kv/etcd/store.go",
             "symbols": ["NewStore", "CheckAndSet", "Watch", "Commit"]},
        ],
    },
    {
        "feature_group": "D-集群分配与修复",
        "feature": "repair",
        "title": "副本元数据比对与 repair 两种策略",
        "page_file": "d02-repair.md",
        "boundary": "负责按 block 反向扫描副本元数据、比对校验和与数据量、"
                    "把差异块从对端拉回来并写进本地 shard，以及「默认短路」与「全扫」两种策略的取舍；"
                    "不负责 bootstrap 首次装载数据（那是 storage/bootstrap）。",
        "refs": [
            {"path": "src/dbnode/storage/repair.go",
             "symbols": ["dbRepairer", "shardRepairer", "repairNamespaceWithTimeRange",
                         "repairNamespaceBlockstart"]},
            {"path": "src/dbnode/storage/repair/types.go",
             "symbols": ["DefaultRepair", "OnlyCompareRepair", "DefaultStrategy",
                         "FullSweepStrategy", "ReplicaMetadataComparer"]},
            {"path": "src/dbnode/storage/repair/metadata.go",
             "symbols": ["NewReplicaMetadataComparer", "AddLocalMetadata",
                         "AddPeerMetadata", "Compare"]},
        ],
    },

    # ============ E-查询与聚合 ============
    {
        "feature_group": "E-查询与聚合",
        "feature": "query-engine",
        "title": "查询引擎三段式与 PromQL、M3QL 两条解析路径",
        "page_file": "e01-query-engine.md",
        "boundary": "负责把一段查询文本编译成节点图（PromQL 走 AST 遍历，M3QL 走 PEG 文法）、"
                    "规划成执行计划、再按执行状态逐个节点求值成一串 block；"
                    "不负责底层如何从 fileset 读数据（那在 storage/block 与 query/storage）。",
        "refs": [
            {"path": "src/query/executor/engine.go",
             "symbols": ["NewEngine", "ExecuteProm", "ExecuteExpr"]},
            {"path": "src/query/executor/state.go",
             "symbols": ["ExecutionState", "GenerateExecutionState", "CreateSource",
                         "CreateTransform"]},
            {"path": "src/query/parser/promql/parse.go",
             "symbols": ["Parse", "promParser", "parseState", "adjustOffset"]},
            {"path": "src/query/parser/m3ql/grammar.peg.go",
             "symbols": ["rulePipeline", "ruleExpression", "ruleFunctionCall", "pegRule"]},
            {"path": "src/query/parser/m3ql/types.go",
             "symbols": ["scriptBuilder", "newPipeline", "newExpression"]},
            {"path": "src/query/block/types.go",
             "symbols": ["SeriesMeta", "StepIter", "Result"]},
        ],
    },
    {
        "feature_group": "E-查询与聚合",
        "feature": "aggregation",
        "title": "聚合类型矩阵与 64 位聚合 ID 压缩",
        "page_file": "e02-aggregation.md",
        "boundary": "负责聚合算子本身的定义与合法性矩阵（哪些类型可用于 gauge/counter/timer）、"
                    "每类指标的增量累加器、以及把一组聚合类型压成定长 ID 用于存储与传输；"
                    "不负责查询侧的降采样规划（那在 query/functions/aggregation）。",
        "refs": [
            {"path": "src/metrics/aggregation/type.go",
             "symbols": ["Type", "ValidTypes", "IsValidForGauge", "Quantile", "ParseType"]},
            {"path": "src/metrics/aggregation/id.go",
             "symbols": ["ID", "IDLen", "CompressTypes", "ToProto"]},
            {"path": "src/aggregator/aggregation/counter.go",
             "symbols": ["Counter", "NewCounter", "ValueOf"]},
            {"path": "src/aggregator/aggregation/timer.go",
             "symbols": ["Timer", "NewTimer", "Quantile", "AddBatch"]},
        ],
    },
]
