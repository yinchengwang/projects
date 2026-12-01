# -*- coding: utf-8 -*-
"""ClickHouse 机制清单（T1 columnar · 列式分析数据库）。

盘点范围：`src/` 下 10061 个 C/C++ 源文件、约 286.4 万行
（`Storages/` 1749 文件、`Processors/` 1210、`Functions/` 1206、`Common/` 1177、
`Interpreters/` 905、`Parsers/` 637、`IO/` 469、`DataTypes/` 283、`AggregateFunctions/` 242、
`Compression/` 100、`Planner/` 49、`QueryPipeline/` 45）。`tests/`、`contrib/`、`libs/` 不建页。

ClickHouse 是一个**列式（columnar）分析型数据库**，它的价值在于把「分析型查询该有的三个物理前提」
一次性做进存储层：**按列组织 + 按 granule 索引 + 后台持续合并**。三件事互相咬合，缺一件另外两件都不成立：

- **列式存储（MergeTree）**：一张表是一棵 LSM 式的「part 森林」，每个 part 一台「列文件 + 标记文件
  + 校验和文件」的三件套；**列与列之间独立压缩、独立读取**；
- **流式执行（Processor pipeline）**：执行不是「运算符递归求值」，而是**一张由端口连接的 processor 图**，
  由 `ExecutingGraph` 在多个线程上按 `prepare/ work/ schedule` 推进——这是**向量化（按 65536 行一个 Block）
  的 MPP 式执行器**，而不是 PG 的 tuple-at-a-time 火山模型；
- **后台合并（MergeTreeBackgroundExecutor）**：INSERT 只写新 part（**从不就地改**），后台线程池持续做
  「选一批相邻 part → 合成一个更大 level 的 part → 原子换名」，**等级（level）保证合并不会无限堆叠**。

**第二个独有面是「跳数索引（skip index）与主键索引是两套东西」**：主键索引（`primary.idx`）是稀疏的
「每 N 行一个值」，用于二分定位 granule；**跳数索引（`skp_idx_*`）是每 granule 一份独立结构
（minmax / bloom_filter / text），只在 `mayBeTrueOnGranule` 里被查询**——它**不减少读取精度，只减少读取量**。

**第三个独有面是「压缩是一等公民、不是可选项」**：每个列文件由**压缩块链**组成，一个块头 9 字节
（method byte + 压缩长 + 原始长）+ 16 字节 CityHash128 校验和；`ICompressionCodec` 是可组合的
（`CODEC(LZ4, ZSTD(3))` 是链而不是单选），**压缩在写路径上永久生效、在读路径上带校验**。

源码锚点：`ClickHouse@b4c1bf1`（`.cache/repos/clickhouse`）。
"""

GROUP_ORDER = [
    "A-列式存储与后台合并",
    "B-流水线执行与聚合",
    "C-类型系统与压缩",
    "D-解析与规划",
    "E-分布式与索引",
]

MECHANISM_SPECS = [
    # ============ A-列式存储与后台合并 ============
    {
        "feature_group": "A-列式存储与后台合并",
        "feature": "merge-tree-parts",
        "title": "MergeTree 的 part 森林与分区块区间",
        "page_file": "a01-merge-tree-parts.md",
        "boundary": "负责定义「一张表由哪些不可变 part 组成」以及 part 的命名、分区、块区间与元数据校验；"
                    "不负责合并选批、不负责列文件格式编解码、不负责执行期读取。",
        "refs": [
            {"path": "src/Storages/MergeTree/MergeTreeData.h",
             "symbols": ["MergeTreeData", "MutableDataPartsVector", "tryLoadPartsToAttach",
                         "getDataPartsForInternalUsage"]},
            {"path": "src/Storages/MergeTree/MergeTreePartInfo.h",
             "symbols": ["MergeTreePartInfo", "min_block", "max_block", "level", "mutation", "getKind"]},
            {"path": "src/Storages/MergeTree/IMergeTreeDataPart.h",
             "symbols": ["IMergeTreeDataPart", "isZeroLevel", "index_granularity_info",
                         "hasTrustworthyChecksums"]},
        ],
    },
    {
        "feature_group": "A-列式存储与后台合并",
        "feature": "background-merge",
        "title": "后台合并的选批、合成与原子换名",
        "page_file": "a02-background-merge.md",
        "boundary": "负责「从候选 part 里选出可合并的一组、合成临时 part、校验后原子替换成正式 part」"
                    "以及这些任务如何在后台线程池里被调度；不负责 INSERT 建 part、不负责读路径。",
        "refs": [
            {"path": "src/Storages/MergeTree/MergeTreeDataMergerMutator.h",
             "symbols": ["MergeTreeDataMergerMutator", "selectPartsToMerge", "mergePartsToTemporaryPart",
                         "mutatePartToTemporaryPart", "renameMergedTemporaryPart", "merges_blocker"]},
            {"path": "src/Storages/MergeTree/MergeTreeBackgroundExecutor.h",
             "symbols": ["MergeTreeBackgroundExecutor", "TaskRuntimeData", "executeStep", "CurrentMetrics"]},
        ],
    },

    # ============ B-流水线执行与聚合 ============
    {
        "feature_group": "B-流水线执行与聚合",
        "feature": "processor-pipeline",
        "title": "processor 图与流水线执行器",
        "page_file": "b01-processor-pipeline.md",
        "boundary": "负责把一个查询的执行表示成「带端口连接的 processor 图」并在多线程上按状态机推进；"
                    "不负责把 SQL 变成这个图（那是规划器）、不负责具体算子的算法。",
        "refs": [
            {"path": "src/Processors/IProcessor.h",
             "symbols": ["IProcessor", "Status", "prepare", "work", "UpdatePipeline", "CancelReason"]},
            {"path": "src/Processors/Executors/Runtime/V1/ExecutingGraph.h",
             "symbols": ["ExecutingGraph", "ExecStatus", "direct_edges", "back_edges"]},
            {"path": "src/QueryPipeline/QueryPipeline.h",
             "symbols": ["QueryPipeline", "complete", "pulling", "pushing", "setStepProfiler"]},
        ],
    },
    {
        "feature_group": "B-流水线执行与聚合",
        "feature": "aggregation",
        "title": "分组聚合的哈希表、两级与落盘",
        "page_file": "b02-aggregation.md",
        "boundary": "负责把多路 Block 流按分组键累积成聚合状态并在必要时落盘、再合并；"
                    "不负责聚合函数的算法本身、不负责内存配额策略的上层决策。",
        "refs": [
            {"path": "src/Interpreters/Aggregator.h",
             "symbols": ["Aggregator", "executeOnBlock", "mergeOnBlockSmall", "writeToTemporaryFile",
                         "max_rows_to_group_by"]},
            {"path": "src/AggregateFunctions/AggregateFunctionSum.cpp",
             "symbols": ["AggregateFunctionSum", "registerAggregateFunctionSum", "AggregateFunctionFactory"]},
        ],
    },

    # ============ C-类型系统与压缩 ============
    {
        "feature_group": "C-类型系统与压缩",
        "feature": "type-system",
        "title": "不可变 DataType 与类型工厂",
        "page_file": "c01-type-system.md",
        "boundary": "负责「SQL 里的类型是什么、怎么按名字造出类型对象、怎么把类型写进哈希」；"
                    "不负责序列化到磁盘的字节布局、不负责列的实现。",
        "refs": [
            {"path": "src/DataTypes/IDataType.h",
             "symbols": ["IDataType", "is_parametric", "getFamilyName", "getTypeId", "updateHashImpl"]},
            {"path": "src/DataTypes/DataTypeFactory.h",
             "symbols": ["DataTypeFactory", "registerDataType", "tryGet", "registerSimpleDataType"]},
        ],
    },
    {
        "feature_group": "C-类型系统与压缩",
        "feature": "compression-codec",
        "title": "压缩块格式与可组合编解码",
        "page_file": "c02-compression-codec.md",
        "boundary": "负责把一列数据切块、逐块编解码并在读路径校验完整性；"
                    "不负责列文件组织、不负责合并。",
        "refs": [
            {"path": "src/Compression/ICompressionCodec.h",
             "symbols": ["ICompressionCodec", "getMethodByte", "getCompressedReserveSize",
                         "readCompressedBlockSize"]},
            {"path": "src/Compression/CompressionCodecLZ4.cpp",
             "symbols": ["CompressionCodecLZ4", "CompressionCodecLZ4HC", "doCompressData",
                         "doDecompressData", "registerCodecLZ4"]},
            {"path": "src/Compression/CompressedReadBufferBase.cpp",
             "symbols": ["validateChecksum", "CHECKSUM_DOESNT_MATCH"]},
        ],
    },

    # ============ D-解析与规划 ============
    {
        "feature_group": "D-解析与规划",
        "feature": "sql-parser",
        "title": "手写递归下降 SQL 解析器",
        "page_file": "d01-sql-parser.md",
        "boundary": "负责把 SQL 文本变成一个 AST（`ParserQuery` 是顶层分流点），并处理方言开关与隐式 SELECT；"
                    "不负责语义分析、不负责执行。",
        "refs": [
            {"path": "src/Parsers/ParserQuery.cpp",
             "symbols": ["ParserQuery", "parseImpl", "parseSetRoleQuery", "CLICKHOUSE_PARSER_NO_DCL",
                         "implicit_select"]},
        ],
    },
    {
        "feature_group": "D-解析与规划",
        "feature": "query-planner",
        "title": "从查询树到 QueryPlan 的规划",
        "page_file": "d02-query-planner.md",
        "boundary": "负责把语义分析后的查询树变成「带步骤的 QueryPlan」，规划阶段包含 WHERE/聚合/排序/上限的落点决策；"
                    "不负责把 AST 变成查询树（那是 analyzer）、不负责执行计划。",
        "refs": [
            {"path": "src/Planner/Planner.h",
             "symbols": ["Planner", "buildQueryPlanIfNeeded", "buildPlanForQueryNode",
                         "buildPlanForUnionNode", "getQueryPlan"]},
            {"path": "src/Planner/Planner.cpp",
             "symbols": ["buildQueryPlanIfNeeded", "extendQueryContextAndStoragesLifetime",
                         "query_plan_build_depth"]},
            {"path": "src/Planner/PlannerSteps.h",
             "symbols": ["addAggregationStep", "addMergingAggregatedStep", "addFilterStep"]},
        ],
    },

    # ============ E-分布式与索引 ============
    {
        "feature_group": "E-分布式与索引",
        "feature": "distributed-insert",
        "title": "分布式写入的分片选择与异步目录队列",
        "page_file": "e01-distributed-insert.md",
        "boundary": "负责把写入块按分片键切成多份、同步或异步送到远端分片；"
                    "不负责远端如何合并、不负责查询期分布式读取。",
        "refs": [
            {"path": "src/Storages/Distributed/DistributedSink.h",
             "symbols": ["DistributedSink", "splitBlock", "writeSync", "writeAsync"]},
            {"path": "src/Storages/Distributed/DistributedSink.cpp",
             "symbols": ["consume", "writeSplitAsync", "createSelector", "insert_shard_id"]},
        ],
    },
    {
        "feature_group": "E-分布式与索引",
        "feature": "skip-index",
        "title": "跳数索引的粒度、聚合器与条件判定",
        "page_file": "e02-skip-index.md",
        "boundary": "负责「每个 granule 一份索引结构」的构建、序列化与读路径裁剪判定；"
                    "不负责主键稀疏索引、不负责 part 合并选批。",
        "refs": [
            {"path": "src/Storages/MergeTree/MergeTreeIndices.h",
             "symbols": ["IMergeTreeIndex", "IMergeTreeIndexGranule", "IMergeTreeIndexAggregator",
                         "IMergeTreeIndexCondition", "alwaysUnknownOrTrue", "getPossibleGranules"]},
            {"path": "src/Storages/MergeTree/MergeTreeIndexMinMax.h",
             "symbols": ["MergeTreeIndexMinMax", "MergeTreeIndexGranuleMinMax",
                         "MergeTreeIndexConditionMinMax"]},
        ],
    },
]
