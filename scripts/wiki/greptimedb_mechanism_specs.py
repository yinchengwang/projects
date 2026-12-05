# -*- coding: utf-8 -*-
"""GreptimeDB 机制清单（时序数据库，Rust）。

盘点范围：`src/` 下 2345 个 `.rs`、约 134.5 万行、37 个 crate。
主要体量：mito2 29.7 万、common 21.8 万、promql 13.8 万、query 11.0 万、
servers 9.6 万、meta-srv 7.0 万、operator 4.7 万、datatypes 4.4 万、
frontend 3.2 万、flow 2.8 万、log-store 2.8 万、sql 2.7 万、
datanode 2.0 万、metric-engine 1.8 万、catalog 1.7 万、partition 0.9 万、
index 1.1 万。

GreptimeDB 是「共享存储的时序数据库」，核心在五条主线：

1. **存储引擎**：`mito2` 的 `MitoEngine` 管一组 `MitoRegion`，每个 region 是
   一个分区单元的写读单位，元数据走 `RegionManifestManager`；
2. **写入路径**：`Wal` 先把请求落 log store，再进 `Memtable` 的
   `TimeSeriesMemtable`（按 series 组织的 chunk），超限由
   `WriteBufferManager` 触发 flush 成 Parquet SST；
3. **整理**：`TwcsPicker` 按时间窗口挑文件、`DefaultCompactor` 重写；
4. **查询**：DataFusion 逻辑计划被 `DistExtensionPlanner` 改写成分区级
   `MergeScanExec`，region 裁剪由 `ConstraintPruner` 做；
5. **分层与时序特化**：`frontend` 的 `Instance` 负责建计划，`datanode` 的
   `RegionServer` 负责执行；`MetricEngine` 用物理/逻辑 region 把大量窄表折叠。

源码锚点：`.cache/repos/greptimedb`（codeload tarball）。
"""

GROUP_ORDER = [
    "A-存储引擎与分区",
    "B-写入与持久化",
    "C-整理与索引",
    "D-查询与分层",
    "E-元数据与时序专用",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-存储引擎与分区",
        "feature": "mito-engine",
        "title": "mito2 存储引擎",
        "page_file": "a01-mito-engine.md",
        "boundary": "负责把 region 组织成一个可写可读的存储引擎实例；不负责查询计划、不负责跨节点调度。",
        "refs": [
            {"path": "src/mito2/src/engine.rs",
             "symbols": ["MitoEngine", "MitoEngineBuilder", "MITO_ENGINE_NAME", "EngineInner"]},
            {"path": "src/store-api/src/region_engine.rs", "symbols": ["RegionEngine"]},
            {"path": "src/mito2/src/worker.rs", "symbols": ["WorkerGroup"]},
        ],
    },
    {
        "feature_group": "A-存储引擎与分区",
        "feature": "region-partition",
        "title": "Region 与多维分区",
        "page_file": "a02-region-partition.md",
        "boundary": "负责 region 的运行时状态与「一行数据该进哪个 region」的判定；不负责落盘格式、不负责查询执行。",
        "refs": [
            {"path": "src/mito2/src/region.rs",
             "symbols": ["MitoRegion", "MitoRegionRef", "RegionLeaderState"]},
            {"path": "src/partition/src/partition.rs",
             "symbols": ["PartitionRule", "PartitionBound", "RegionMask"]},
            {"path": "src/partition/src/multi_dim.rs", "symbols": ["MultiDimPartitionRule"]},
        ],
    },
    {
        "feature_group": "B-写入与持久化",
        "feature": "wal-memtable",
        "title": "预写日志与写缓冲",
        "page_file": "b01-wal-memtable.md",
        "boundary": "负责写入请求的持久化与内存驻留；不负责把内存刷成 SST、不负责压缩。",
        "refs": [
            {"path": "src/mito2/src/wal.rs", "symbols": ["Wal", "WalWriter", "DurabilityBarrier"]},
            {"path": "src/mito2/src/memtable.rs",
             "symbols": ["Memtable", "MemtableRef", "AllocTracker"]},
            {"path": "src/mito2/src/memtable/time_series.rs",
             "symbols": ["TimeSeriesMemtable", "Series"]},
            {"path": "src/mito2/src/wal/entry_distributor.rs",
             "symbols": ["build_wal_entry_distributor_and_receivers"]},
        ],
    },
    {
        "feature_group": "B-写入与持久化",
        "feature": "sst-parquet",
        "title": "SST 与 Parquet 编码",
        "page_file": "b02-sst-parquet.md",
        "boundary": "负责把内存数据编码成不可变列式文件并登记到版本；不负责选择压缩策略、不负责查询语义。",
        "refs": [
            {"path": "src/mito2/src/sst/parquet.rs",
             "symbols": ["WriteOptions", "SstInfo", "DEFAULT_ROW_GROUP_SIZE"]},
            {"path": "src/mito2/src/sst/parquet/writer.rs", "symbols": ["ParquetWriter"]},
            {"path": "src/mito2/src/sst/file.rs", "symbols": ["FileMeta", "Level", "IndexType"]},
            {"path": "src/mito2/src/flush.rs", "symbols": ["WriteBufferManager", "FlushReason"]},
            {"path": "src/mito2/src/sst.rs",
             "symbols": ["FormatType", "DEFAULT_WRITE_BUFFER_SIZE"]},
        ],
    },
    {
        "feature_group": "C-整理与索引",
        "feature": "compaction",
        "title": "分层压缩与时间窗口",
        "page_file": "c01-compaction.md",
        "boundary": "负责挑选输入文件并重写成新文件；不负责接收写入、不负责查询侧裁剪。",
        "refs": [
            {"path": "src/mito2/src/compaction/picker.rs",
             "symbols": ["Picker", "PickerOutput", "new_picker"]},
            {"path": "src/mito2/src/compaction/twcs.rs", "symbols": ["TwcsPicker"]},
            {"path": "src/mito2/src/compaction/compactor.rs",
             "symbols": ["Compactor", "DefaultCompactor", "SstMerger"]},
        ],
    },
    {
        "feature_group": "C-整理与索引",
        "feature": "inverted-fulltext-index",
        "title": "倒排与全文索引",
        "page_file": "c02-inverted-fulltext-index.md",
        "boundary": "负责为列值构建可检索的辅助结构并回答谓词；不负责主数据扫描、不负责分区路由。",
        "refs": [
            {"path": "src/index/src/inverted_index/create.rs",
             "symbols": ["InvertedIndexCreator"]},
            {"path": "src/index/src/fulltext_index/create.rs",
             "symbols": ["FulltextIndexCreator"]},
            {"path": "src/index/src/fulltext_index/tokenizer.rs",
             "symbols": ["Analyzer", "ScriptTokenizer"]},
            {"path": "src/mito2/src/sst/index.rs",
             "symbols": ["IndexBuildScheduler", "IndexOutput"]},
            {"path": "src/index/src/bitmap.rs", "symbols": ["Bitmap"]},
        ],
    },
    {
        "feature_group": "D-查询与分层",
        "feature": "datafusion-plan",
        "title": "DataFusion 集成与分布式计划",
        "page_file": "d01-datafusion-plan.md",
        "boundary": "负责把 SQL 逻辑计划规划成跨 region 的物理计划；不负责 region 内部扫描、不负责存储格式。",
        "refs": [
            {"path": "src/query/src/datafusion/planner.rs",
             "symbols": ["DfContextProviderAdapter"]},
            {"path": "src/query/src/dist_plan/planner.rs", "symbols": ["DistExtensionPlanner"]},
            {"path": "src/query/src/dist_plan/merge_scan.rs",
             "symbols": ["MergeScanLogicalPlan", "MergeScanExec"]},
            {"path": "src/query/src/dist_plan/region_pruner.rs", "symbols": ["ConstraintPruner"]},
        ],
    },
    {
        "feature_group": "D-查询与分层",
        "feature": "frontend-datanode",
        "title": "Frontend 与 Datanode 分层",
        "page_file": "d02-frontend-datanode.md",
        "boundary": "负责把请求分发到持有 region 的节点并汇总结果；不负责存储引擎内部、不负责元数据格式。",
        "refs": [
            {"path": "src/frontend/src/instance.rs", "symbols": ["Instance"]},
            {"path": "src/datanode/src/region_server.rs", "symbols": ["RegionServer"]},
            {"path": "src/datanode/src/datanode.rs",
             "symbols": ["Datanode", "DatanodeBuilder"]},
        ],
    },
    {
        "feature_group": "E-元数据与时序专用",
        "feature": "catalog-manifest",
        "title": "Catalog 与 Region Manifest",
        "page_file": "e01-catalog-manifest.md",
        "boundary": "负责表级目录信息与 region 级文件清单的持久化；不负责数据页、不负责查询执行。",
        "refs": [
            {"path": "src/catalog/src/lib.rs",
             "symbols": ["CatalogManager", "RegisterTableRequest"]},
            {"path": "src/common/catalog/src/lib.rs", "symbols": ["format_full_table_name"]},
            {"path": "src/mito2/src/manifest/manager.rs",
             "symbols": ["RegionManifestManager"]},
            {"path": "src/mito2/src/manifest/action.rs",
             "symbols": ["RegionMetaActionList", "RegionEdit"]},
            {"path": "src/mito2/src/manifest/storage.rs", "symbols": ["ManifestObjectStore"]},
        ],
    },
    {
        "feature_group": "E-元数据与时序专用",
        "feature": "metric-engine",
        "title": "Metric Engine 逻辑表折叠",
        "page_file": "e02-metric-engine.md",
        "boundary": "负责把多张指标表的窄数据合并进共享物理 region；不负责 SQL 解析、不负责 Parquet 编码细节。",
        "refs": [
            {"path": "src/metric-engine/src/engine.rs",
             "symbols": ["MetricEngine", "METRIC_ENGINE_NAME"]},
            {"path": "src/metric-engine/src/metadata_region.rs",
             "symbols": ["MetadataRegion", "decode_batch_stream"]},
            {"path": "src/metric-engine/src/data_region.rs", "symbols": ["DataRegion"]},
        ],
    },
]
