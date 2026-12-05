# -*- coding: utf-8 -*-
"""VictoriaMetrics 机制清单（时序数据库）。

盘点范围：`lib/` 与 `app/` 共 1037 个 go 文件、269492 行
（`lib/storage` 40067、`lib/promscrape` 34090、`app/vmselect/promql` 27481、
`app/vmalert` 20961、`lib/protoparser` 18005、`app/vmselect/graphite` 14155、
`lib/mergeset` 6002、`lib/encoding` 4080）。含 `vendor/` 的全仓是 1095 个 go 文件、
285679 行。

VictoriaMetrics 是「Prometheus 兼容的时序数据库」，核心在三条主线：

1. **存储侧（LSM）**：`lib/storage` 按月切成 `partition`，写入先落 `rawRowsShards`
   再转成 `inmemoryPart`，最后按 small/big 两级 part 做后台合并；索引走
   `lib/mergeset` 这个通用 LSM 表（前缀命名的有序键值对），倒排索引 `indexDB`
   就是它的一个消费者；
2. **检索侧**：`TagFilters` 过滤标签 → `indexDB` 用倒排索引把标签组合映射成
   `TSID` → `partSearch` 用 metaindex / blockHeader 两级索引定位数据块；
3. **集群侧**：`vminsert` 只解析与转发、`vmstorage` 只存与检索、`vmselect` 只算
   MetricsQL，三者之间走 `vminsertapi` / `vmselectapi` 的 RPC。

**与 prometheus 的对照是全篇主线**：prometheus 用 XOR chunk + 单机 TSDB
（`Head` + WAL + 不可变 `Block`），样本按 series 串成 chunk 链，索引是
`index.MemPostings` 的内存倒排；VictoriaMetrics 则把所有「有序键值对」统一交给
`mergeset`，样本块按 `TSID` 排序落盘、靠 metaindex 跳过，倒排索引也只是 mergeset
里的一类前缀。同一份 PromQL 生态，两家选了完全不同的存储骨架。

**对主核的价值**：主核 `engine/db/` 是 PostgreSQL 风格的 OLTP 内核（catalog / WAL /
MVCC / buffer pool / B-tree），VictoriaMetrics 是「LSM 化的时序特例」——
「倒排索引 + LSM 合并」与「B+ 树 + WAL 原地更新」的对照能揭示写放大与读放大的
取舍边界。

源码锚点：VictoriaMetrics（`.cache/repos/victoriametrics`，codeload tarball）。
"""

GROUP_ORDER = [
    "A-分区表与保留",
    "B-LSM 与后台合并",
    "C-倒排索引与检索",
    "D-写入与去重",
    "E-查询与集群分工",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-分区表与保留",
        "feature": "partition-layout",
        "title": "月度分区与三层 part 结构",
        "page_file": "a01-partition-layout.md",
        "boundary": "负责按时间把数据切进分区、并管理分区内 inmemory/small/big 三类 part；不负责保留期丢弃、不负责索引语义。",
        "refs": [
            {"path": "lib/storage/partition.go",
             "symbols": ["partition", "rawRowsShards", "AddRows",
                         "flushRowssToInmemoryParts", "inmemoryParts",
                         "smallParts", "bigParts", "maxInmemoryParts",
                         "defaultPartsToMerge"]},
            {"path": "lib/storage/raw_row.go",
             "symbols": ["rawRow", "rawRowsShards", "pendingRowsFlushInterval"]},
            {"path": "lib/storage/table.go",
             "symbols": ["table", "mustOpenTable", "MustAddRows"]},
        ],
    },
    {
        "feature_group": "A-分区表与保留",
        "feature": "retention-drop",
        "title": "保留期水位与分区丢弃",
        "page_file": "a02-retention-drop.md",
        "boundary": "负责保留期与未来保留期的水位计算、以及过期分区的引用计数式丢弃；不负责分区内的合并与索引。",
        "refs": [
            {"path": "lib/storage/table.go",
             "symbols": ["retentionWatcher", "startRetentionWatcher",
                         "getMinMaxRetentionTimestamps",
                         "getMinMaxIngestionTimestamps", "partitionWrapper",
                         "scheduleToDrop"]},
            {"path": "lib/storage/storage.go",
             "symbols": ["retentionMsecs", "futureRetentionMsecs",
                         "maxBackfillAgeMsecs"]},
        ],
    },
    {
        "feature_group": "B-LSM 与后台合并",
        "feature": "mergeset-table",
        "title": "mergeset 前缀有序 LSM 表",
        "page_file": "b01-mergeset-table.md",
        "boundary": "负责把有序键值对缓冲成内存块、落成 part 并合并；不负责解释键的语义，也不负责倒排索引逻辑。",
        "refs": [
            {"path": "lib/mergeset/table.go",
             "symbols": ["Table", "MustOpenTable", "AddItems",
                         "maxInmemoryParts", "maxPartSize",
                         "pendingItemsFlushInterval",
                         "flushInmemoryPartsToFiles"]},
            {"path": "lib/mergeset/encoding.go",
             "symbols": ["inmemoryBlock", "commonPrefixLen"]},
            {"path": "lib/mergeset/merge.go",
             "symbols": ["mergeBlockStreams", "blockStreamMerger"]},
        ],
    },
    {
        "feature_group": "B-LSM 与后台合并",
        "feature": "partition-merge",
        "title": "分区内的三段式后台合并",
        "page_file": "b02-partition-merge.md",
        "boundary": "负责选出一组 part 做合并、控制写放大与合并并发度；不负责保留期丢弃、不负责索引合并。",
        "refs": [
            {"path": "lib/storage/partition.go",
             "symbols": ["smallPartsMerger", "bigPartsMerger",
                         "inmemoryPartsMerger", "appendPartsToMerge",
                         "minMergeMultiplier", "mergeParts",
                         "getPartsToMerge", "mustCreateInmemoryPart"]},
            {"path": "lib/storage/merge.go",
             "symbols": ["mergeBlockStreams", "appendRows"]},
        ],
    },
    {
        "feature_group": "C-倒排索引与检索",
        "feature": "inverted-index",
        "title": "倒排索引的命名空间布局",
        "page_file": "c01-inverted-index.md",
        "boundary": "负责把标签组合映射成 TSID 并维护每天/全局两套索引前缀；不负责读取样本块、不负责合并调度。",
        "refs": [
            {"path": "lib/storage/index_db.go",
             "symbols": ["indexDB", "nsPrefixMetricNameToTSID",
                         "nsPrefixTagToMetricIDs", "nsPrefixDateTagToMetricIDs",
                         "getMetricIDsForDateAndFilters",
                         "searchMetricIDsByDateAndFilters",
                         "mergeTagToMetricIDsRows", "mustOpenIndexDB"]},
            {"path": "lib/storage/tsid.go",
             "symbols": ["TSID", "MetricGroupID", "MetricID"]},
        ],
    },
    {
        "feature_group": "C-倒排索引与检索",
        "feature": "series-search",
        "title": "从标签过滤到数据块的两级定位",
        "page_file": "c02-series-search.md",
        "boundary": "负责把标签过滤与时间范围变成可读的块引用流；不负责索引写入、不负责指标计算。",
        "refs": [
            {"path": "lib/storage/search.go",
             "symbols": ["Search", "SearchQuery", "NextMetricBlock",
                         "BlockRef", "MustReadBlock"]},
            {"path": "lib/storage/tag_filters.go",
             "symbols": ["TagFilters", "NewTagFilters", "match",
                         "getCommonPrefix"]},
            {"path": "lib/storage/part_search.go",
             "symbols": ["partSearch", "nextTSID", "nextBHS",
                         "readIndexBlock"]},
            {"path": "lib/storage/metaindex_row.go",
             "symbols": ["metaindexRow", "RegisterBlockHeader"]},
        ],
    },
    {
        "feature_group": "D-写入与去重",
        "feature": "dedup",
        "title": "去重区间与合并期去重",
        "page_file": "d01-dedup.md",
        "boundary": "负责按时间区间折叠重复样本并决定何时触发最终去重；不负责索引与查询求值。",
        "refs": [
            {"path": "lib/storage/dedup.go",
             "symbols": ["globalDedupInterval", "SetDedupInterval",
                         "DeduplicateSamples", "deduplicateSamplesDuringMerge",
                         "needsDedup"]},
            {"path": "lib/storage/partition.go",
             "symbols": ["isFinalDedupNeeded", "getMinDedupInterval"]},
        ],
    },
    {
        "feature_group": "D-写入与去重",
        "feature": "ingest-path",
        "title": "接入侧的插入上下文与行批",
        "page_file": "d02-ingest-path.md",
        "boundary": "负责把各种协议的写入转成 MetricRow 并交给存储层；不负责落盘、不负责索引与查询。",
        "refs": [
            {"path": "app/vminsert/common/insert_ctx.go",
             "symbols": ["InsertCtx", "TryPrepareLabels", "WriteDataPoint",
                         "addRow", "FlushBufs"]},
            {"path": "lib/storage/metric_name.go",
             "symbols": ["MetricName", "MarshalMetricNameRaw", "UnmarshalRaw"]},
            {"path": "lib/storage/storage.go",
             "symbols": ["Storage", "AddRows", "maxMetricRowsPerBlock"]},
        ],
    },
    {
        "feature_group": "E-查询与集群分工",
        "feature": "promql-rollup",
        "title": "MetricsQL 滚动函数与窗口配置",
        "page_file": "e01-promql-rollup.md",
        "boundary": "负责把范围向量按窗口折叠成瞬时向量并组织求值配置；不负责标签过滤解析、不负责存储检索。",
        "refs": [
            {"path": "app/vmselect/promql/rollup.go",
             "symbols": ["rollupFuncs", "getRollupConfigs", "rollupConfig",
                         "newRollupConfig", "rollupFuncsRemoveCounterResets"]},
            {"path": "app/vmselect/promql/eval.go",
             "symbols": ["EvalConfig", "evalRollupFunc", "evalExpr",
                         "evalRollupFuncWithoutAt"]},
        ],
    },
    {
        "feature_group": "E-查询与集群分工",
        "feature": "cluster-roles",
        "title": "vminsert vmselect vmstorage 的三段分工",
        "page_file": "e02-cluster-roles.md",
        "boundary": "负责三个组件的职责切分与 RPC 边界；不负责单机存储内部结构与指标计算细节。",
        "refs": [
            {"path": "app/vmstorage/vmstorage.go",
             "symbols": ["VMStorage", "InitSearch", "NextBlock",
                         "WriteRows"]},
            {"path": "lib/vmselectapi/server.go",
             "symbols": ["Server", "NewServer", "processSearch",
                         "processRPC"]},
            {"path": "app/vmselect/netstorage/netstorage.go",
             "symbols": ["ProcessSearchQuery", "Results",
                         "packedTimeseries", "tmpBlocksFile"]},
        ],
    },
]
