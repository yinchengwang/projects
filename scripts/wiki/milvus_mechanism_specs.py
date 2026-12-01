# -*- coding: utf-8 -*-
"""Milvus 机制清单（分布式向量数据库）。

盘点范围：`internal/` + `pkg/` 下 5699 个 go 文件、约 214 万行
（`internal/datacoord` 249325/523、`internal/proxy` 220505/372、
`internal/util` 205171/743、`internal/streamingnode` 124664/615、
`internal/querynodev2` 110932/305、`internal/datanode` 81949/154、
`internal/storage` 72127/125、`internal/rootcoord` 64712/141、
`internal/querycoordv2` 49438/129、`pkg/util` 110194/385）。
测试、mocks、`client/` 不建页。

Milvus 是「分层协调的分布式向量数据库」，核心是**五类 coordinator/worker 分工**：

- **协调层**：`rootcoord`（DDL）、`datacoord`（段元数据/压缩调度）、
  `querycoordv2`（加载与均衡）；
- **执行层**：`proxy`（请求入口）、`datanode`（写入/压缩）、`querynodev2`（加载/检索）；
- **存储层**：`internal/storage`（binlog / manifest / index codec）。

源码锚点：`milvus@9ab917e`（`.cache/repos/milvus`，由 tarball 解出的 master 快照，
部分 blob 截断但机制页引用的文件均完整）。
"""

GROUP_ORDER = [
    "A-写入与存储格式",
    "B-压缩与段管理",
    "C-检索与归并",
    "D-协调与元数据",
    "E-类型与距离",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-写入与存储格式",
        "feature": "binlog-writer",
        "title": "binlog 写入器",
        "page_file": "a01-binlog-writer.md",
        "boundary": "负责把列数据序列化成 binlog 文件（insert/delete/index 三种）；"
                    "不负责压缩调度、不负责检索。",
        "refs": [
            {"path": "./internal/storage/binlog_writer.go",
             "symbols": ["BinlogType", "baseBinlogWriter", "InsertBinlogWriter",
                         "DeleteBinlogWriter", "IndexFileBinlogWriter", "BinlogWriterOptions"]},
        ],
    },
    {
        "feature_group": "A-写入与存储格式",
        "feature": "packed-record-writer",
        "title": "打包记录写入器",
        "page_file": "a02-packed-record-writer.md",
        "boundary": "负责把完整段打包成 v3 列组与 manifest；"
                    "不负责单文件 binlog、不负责检索。",
        "refs": [
            {"path": "./internal/storage/binlog_record_writer.go",
             "symbols": ["BinlogRecordWriter", "packedBinlogRecordWriterBase",
                         "PackedBinlogRecordWriter", "PackedManifestRecordWriter",
                         "SegmentManifestBasePath"]},
        ],
    },

    # ============ B-压缩与段管理 ============
    {
        "feature_group": "B-压缩与段管理",
        "feature": "l0-compactor",
        "title": "L0 压缩任务",
        "page_file": "b01-l0-compactor.md",
        "boundary": "负责把 L0 段合并并重写删除标记；"
                    "不负责聚类压缩、不负责元数据协调。",
        "refs": [
            {"path": "./internal/datanode/compactor/l0_compactor.go",
             "symbols": ["LevelZeroCompactionTask", "BatchApplyRet",
                         "NewLevelZeroCompactionTask", "splitAndWrite"]},
        ],
    },
    {
        "feature_group": "B-压缩与段管理",
        "feature": "compactor",
        "title": "压缩任务基类",
        "page_file": "b02-compactor.md",
        "boundary": "负责定义压缩任务的生命周期与执行入口；"
                    "不负责具体 L0/聚类策略、不负责段加载。",
        "refs": [
            {"path": "./internal/datanode/compactor/compactor.go",
             "symbols": ["compactor"]},
        ],
    },

    # ============ C-检索与归并 ============
    {
        "feature_group": "C-检索与归并",
        "feature": "querynode-segment",
        "title": "查询节点段",
        "page_file": "c01-querynode-segment.md",
        "boundary": "负责已加载段的内存表示与检索/检索式读取；"
                    "不负责归并、不负责协调层。",
        "refs": [
            {"path": "./internal/querynodev2/segments/segment.go",
             "symbols": ["Segment"]},
        ],
    },
    {
        "feature_group": "C-检索与归并",
        "feature": "search-reduce",
        "title": "检索结果归并",
        "page_file": "c02-search-reduce.md",
        "boundary": "负责把多个段的检索结果归并成最终 top-k（含 group by / 去重）；"
                    "不负责单段检索、不负责加载。",
        "refs": [
            {"path": "./internal/querynodev2/segments/search_reduce.go",
             "symbols": ["SearchReduce", "SearchCommonReduce", "SearchGroupByReduce",
                         "ReduceSearchResultData", "getSearchResultDedupKey"]},
            {"path": "./internal/querynodev2/segments/reducer.go",
             "symbols": ["TimestampedRetrieveResult", "NewTimestampedRetrieveResult"]},
        ],
    },

    # ============ D-协调与元数据 ============
    {
        "feature_group": "D-协调与元数据",
        "feature": "rootcoord-broker",
        "title": "根协调 broker",
        "page_file": "d01-rootcoord-broker.md",
        "boundary": "负责 DDL 之后对外的协调查询（段信息、通道监听、索引状态）；"
                    "不负责 DDL 回调、不负责数据面。",
        "refs": [
            {"path": "./internal/rootcoord/broker.go",
             "symbols": ["Broker", "ServerBroker", "watchInfo", "GetSegmentStates",
                         "WatchChannels"]},
        ],
    },
    {
        "feature_group": "D-协调与元数据",
        "feature": "ddl-callbacks",
        "title": "DDL 回调注册",
        "page_file": "d02-ddl-callbacks.md",
        "boundary": "负责按元数据类型注册回调并广播、以及对缓存失效的协调；"
                    "不负责具体 DDL 执行、不负责存储。",
        "refs": [
            {"path": "./internal/rootcoord/ddl_callbacks.go",
             "symbols": ["DDLCallback", "RegisterDDLCallbacks",
                         "startBroadcastWithRBACLock", "startBroadcastWithDatabaseLock",
                         "waitUntilSchemaDropReady", "CacheExpirationsGetter"]},
        ],
    },

    # ============ E-类型与距离 ============
    {
        "feature_group": "E-类型与距离",
        "feature": "schema",
        "title": "Schema 与存储列解析",
        "page_file": "e01-schema.md",
        "boundary": "负责 schema 的字段解析、主键/分区键/聚类键识别与存储列映射；"
                    "不负责向量距离、不负责 I/O。",
        "refs": [
            {"path": "./pkg/util/typeutil/schema.go",
             "symbols": ["SchemaHelper", "StorageColumnResolver",
                         "storageColumnResolverConfig", "StorageColumnResolverOption", "GetPrimaryKeyField",
                         "GetPartitionKeyField", "GetClusteringKeyField",
                         "EstimateSizePerRecord"]},
        ],
    },
    {
        "feature_group": "E-类型与距离",
        "feature": "distance",
        "title": "距离计算与校验",
        "page_file": "e02-distance.md",
        "boundary": "负责 L2/IP/Cosine 的纯实现与度量校验、批量距离计算；"
                    "不负责索引结构、不负责归并。",
        "refs": [
            {"path": "./pkg/util/distance/calc_distance.go",
             "symbols": ["L2ImplPure", "IPImplPure", "CosineImplPure",
                         "ValidateMetricType", "CalcFloatDistance"]},
        ],
    },
]
