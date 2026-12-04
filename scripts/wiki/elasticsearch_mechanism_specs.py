# -*- coding: utf-8 -*-
"""elasticsearch 机制清单（Wiki 生产项目）。

盘点范围：codeload tarball 共 38894 个文件，其中 Java 26160 个。核心模块聚焦
`server/src/main/java/org/elasticsearch/` 下四棵子树：

- `index/`        1142 文件 / 286767 行（codec 312、mapper 285、query 101、engine 58、
                  shard 49、analysis 40、store 23、translog 21、similarity 7）
- `search/`        867 文件 / 156067 行（aggregations 458、fetch 61、internal 34、
                  query 10、sort 16、searchafter 1）
- `cluster/`       408 文件 / 115985 行（routing 155、metadata 83、coordination 62、
                  routing/allocation 106、service 10）
- `gateway/`        18 文件 /   6298 行（集群状态持久化与分片分配器）
- 另参考 `indices/` 114 / 28301（recovery 在 `indices/recovery/`）

`server/src/main/java` 之外的 x-pack、modules、plugins 不纳入本批机制。

三个独有机制面：
1. **可插拔的按字段格式分派**：`CodecService` 把 Lucene 的 codec 名字映射到
   `PerFieldMapperCodec`，后者把 postings / doc values / knn vectors 三件事
   交给 `PerFieldFormatSupplier` 按字段决定，其余八个格式由 codec 名字选定。
2. **段合并是策略 + 调度器两层**：`MergePolicyConfig` 用 `TieredMergePolicy`
   （普通）或 `LogByteSizeMergePolicy`（时间序列，只并相邻段）算「该并谁」，
   `MergeSchedulerConfig` 与 `ElasticsearchConcurrentMergeScheduler` 决定「用几个线程、
   并的时候要不要停写」；`maybeStall` 直接返回 true —— 停写责任被搬到
   `InternalEngine` 自己的索引限流。
3. **协调层是带 term 的选主 + 两阶段发布**：`Coordinator` 走 PRE_VOTE → 收集
   `PreVoteResponse` → `startElection` → `becomeLeader` → `publish`，每个状态更新
   都要先拿到 `CoordinationState` 的 quorum 才提交；持久化落在
   `PersistedClusterStateService` 的一个裸 Lucene 索引里，按 global/index/mapping
   三类文档增量写。

源码锚点：`elasticsearch@codeload-tarball`（`.cache/repos/elasticsearch`，无 .git）。
"""

GROUP_ORDER = [
    "A-映射与索引格式",
    "B-段与写入路径",
    "C-分片与恢复",
    "D-集群状态与选举",
    "E-查询与分页",
]

MECHANISM_SPECS = [
    # ============ A-映射与索引格式 ============
    {
        "feature_group": "A-映射与索引格式",
        "feature": "mapping-and-analyzer",
        "title": "映射合并与分析器链",
        "page_file": "a01-mapping-and-analyzer.md",
        "boundary": "负责把 JSON mapping 解析成 Mapper 树、判断动态更新是否为 no-op、"
                    "并把 analyzer/tokenizer/filter 装配成每索引的 IndexAnalyzers；"
                    "不负责倒排表的物理格式、不负责查询期打分。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/index/mapper/MapperService.java",
             "symbols": ["MapperService", "updateMapping", "isNoOpUpdate", "mappingLookup", "parseMapping"]},
            {"path": "server/src/main/java/org/elasticsearch/index/mapper/DocumentMapper.java",
             "symbols": ["DocumentMapper", "DocumentParser"]},
            {"path": "server/src/main/java/org/elasticsearch/index/analysis/AnalysisRegistry.java",
             "symbols": ["AnalysisRegistry", "buildCustomAnalyzer", "buildAnalyzerFactories"]},
            {"path": "server/src/main/java/org/elasticsearch/index/analysis/IndexAnalyzers.java",
             "symbols": ["IndexAnalyzers"]},
            {"path": "server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java",
             "symbols": ["TextFieldMapper", "positionIncrementGap", "searchAnalyzer"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/metadata/MetadataMappingService.java",
             "symbols": ["MetadataMappingService", "putMapping"]},
        ],
    },
    {
        "feature_group": "A-映射与索引格式",
        "feature": "lucene-codec-integration",
        "title": "按字段分派的编解码格式",
        "page_file": "a02-lucene-codec-integration.md",
        "boundary": "负责把 Lucene 的 codec 名字映射到 Elasticsearch 自己的 codec 实现，"
                    "并按字段选择 postings / doc values / knn vectors 格式；"
                    "不负责段合并、不负责 mapping 语义。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/index/codec/CodecService.java",
             "symbols": ["CodecService", "DEFAULT_CODEC", "BEST_COMPRESSION_CODEC", "createESDefaultCodec"]},
            {"path": "server/src/main/java/org/elasticsearch/index/codec/ElasticsearchCodec.java",
             "symbols": ["ElasticsearchCodec", "fieldInfosFormat", "storedFieldsFormat", "pointsFormat", "perField"]},
            {"path": "server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java",
             "symbols": ["PerFieldMapperCodec", "getPostingsFormatForField", "getDocValuesFormatForField",
                         "getKnnVectorsFormatForField"]},
            {"path": "server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java",
             "symbols": ["PerFieldFormatSupplier", "internalGetPostingsFormatForField",
                         "DEFAULT_POSTINGS_FORMAT", "useTSDBSyntheticId", "ES812PostingsFormat"]},
            {"path": "server/src/main/java/org/elasticsearch/index/IndexModule.java",
             "symbols": ["IndexModule", "newIndexService"]},
        ],
    },

    # ============ B-段与写入路径 ============
    {
        "feature_group": "B-段与写入路径",
        "feature": "segment-merge-policy",
        "title": "段合并策略与合并调度",
        "page_file": "b01-segment-merge-policy.md",
        "boundary": "负责选哪些段该合并（tiered / time-based 两套策略与预算）以及用几个线程执行、"
                    "合并期间是否停写；不负责刷新与提交（commit）、不负责 translog 生命周期。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java",
             "symbols": ["MergePolicyConfig", "DEFAULT_MERGE_FACTOR", "DEFAULT_SEGMENTS_PER_TIER",
                         "DEFAULT_MAX_MERGE_AT_ONCE", "tieredMergePolicy", "timeBasedMergePolicy"]},
            {"path": "server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java",
             "symbols": ["MergeSchedulerConfig", "AUTO_THROTTLE_SETTING", "MAX_THREAD_COUNT_SETTING",
                         "getMaxThreadCount"]},
            {"path": "server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java",
             "symbols": ["ElasticsearchConcurrentMergeScheduler", "maybeStall", "doMerge", "beforeMerge"]},
            {"path": "server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java",
             "symbols": ["maybeFlushAfterMerge", "wrapMergePolicy", "forceMerge"]},
            {"path": "server/src/main/java/org/elasticsearch/index/engine/SizeTrackingOneMerge.java",
             "symbols": ["SizeTrackingOneMerge"]},
        ],
    },
    {
        "feature_group": "B-段与写入路径",
        "feature": "refresh-flush-translog",
        "title": "刷新、提交与事务日志",
        "page_file": "b02-refresh-flush-translog.md",
        "boundary": "负责让写入变成可搜索（refresh）、把段与 translog 落到一个安全提交点"
                    "（flush/commit + CombinedDeletionPolicy）、以及 translog 的分代与同步；"
                    "不负责合并选段、不负责副本传输。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java",
             "symbols": ["refresh", "flushHoldingLock", "shouldPeriodicallyFlush", "rollTranslogGeneration",
                         "trimUnreferencedTranslogFiles"]},
            {"path": "server/src/main/java/org/elasticsearch/index/shard/RefreshListeners.java",
             "symbols": ["RefreshListeners", "addOrNotify", "beforeRefresh", "afterRefresh", "fireListeners"]},
            {"path": "server/src/main/java/org/elasticsearch/index/shard/IndexShard.java",
             "symbols": ["IndexShard", "refresh", "refreshListeners"]},
            {"path": "server/src/main/java/org/elasticsearch/index/translog/Translog.java",
             "symbols": ["Translog", "shouldRollGeneration", "syncNeeded", "acquireRetentionLock", "newSnapshot"]},
            {"path": "server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java",
             "symbols": ["TranslogWriter", "sync", "syncUpTo"]},
            {"path": "server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java",
             "symbols": ["CombinedDeletionPolicy", "findSafeCommitPoint", "getSafeCommitInfo"]},
        ],
    },

    # ============ C-分片与恢复 ============
    {
        "feature_group": "C-分片与恢复",
        "feature": "shard-routing-allocation",
        "title": "分片路由与分配决策",
        "page_file": "c01-shard-routing-allocation.md",
        "boundary": "负责把 (id, routing) 哈希成一个分片号、并按 preference 选出可读副本，"
                    "以及在集群状态变更后决定未分配分片落到哪些节点；"
                    "不负责数据复制本身、不负责副本数据恢复。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/cluster/routing/OperationRouting.java",
             "symbols": ["OperationRouting", "getShards", "searchShards", "shardId"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java",
             "symbols": ["IndexRouting", "getShard", "effectiveRoutingToHash", "shouldUseShardCountModRouting"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/routing/Murmur3HashFunction.java",
             "symbols": ["Murmur3HashFunction", "hash"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/routing/allocation/AllocationService.java",
             "symbols": ["AllocationService", "reroute", "allocateUnassigned", "applyStartedShards",
                         "applyFailedShards"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/GatewayAllocator.java",
             "symbols": ["GatewayAllocator"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/PrimaryShardAllocator.java",
             "symbols": ["PrimaryShardAllocator"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/ReplicaShardAllocator.java",
             "symbols": ["ReplicaShardAllocator"]},
        ],
    },
    {
        "feature_group": "C-分片与恢复",
        "feature": "peer-recovery",
        "title": "副本恢复的三段式",
        "page_file": "c02-peer-recovery.md",
        "boundary": "负责把主分片的段文件与 translog 操作同步到副本分片并使其可搜索；"
                    "不负责决定副本该落在哪个节点（那是分配决策）、不负责日常写入复制。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java",
             "symbols": ["RecoverySourceHandler", "recoverToTarget", "acquireSafeCommit",
                         "sendShardRecoveryPlanFileInfo"]},
            {"path": "server/src/main/java/org/elasticsearch/indices/recovery/RecoveryTarget.java",
             "symbols": ["RecoveryTarget"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/routing/RecoverySource.java",
             "symbols": ["RecoverySource", "PeerRecoverySource", "ExistingStoreRecoverySource"]},
            {"path": "server/src/main/java/org/elasticsearch/index/shard/StoreRecovery.java",
             "symbols": ["StoreRecovery"]},
            {"path": "server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java",
             "symbols": ["ReplicationTracker", "RetentionLease"]},
        ],
    },

    # ============ D-集群状态与选举 ============
    {
        "feature_group": "D-集群状态与选举",
        "feature": "cluster-state-publish",
        "title": "集群状态与两阶段发布",
        "page_file": "d01-cluster-state-publish.md",
        "boundary": "负责集群状态这份不可变快照的结构、版本/term 单调性与 diff 序列化，"
                    "以及主节点把新状态广播出去、拿到 quorum 后再 commit；"
                    "不负责选举、不负责状态落盘格式。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/cluster/ClusterState.java",
             "symbols": ["ClusterState", "stateUUID", "supersedes", "diff", "routingTable"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java",
             "symbols": ["Coordinator", "publish", "getClusterFormationState", "handleApplyCommit"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationState.java",
             "symbols": ["CoordinationState", "handlePublishRequest", "handleCommit", "handleClientValue"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/service/MasterService.java",
             "symbols": ["MasterService"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/ClusterStateTaskExecutor.java",
             "symbols": ["ClusterStateTaskExecutor"]},
        ],
    },
    {
        "feature_group": "D-集群状态与选举",
        "feature": "master-election",
        "title": "主节点选举与状态持久化",
        "page_file": "d02-master-election.md",
        "boundary": "负责预备投票（pre-vote）、按 term 递增的选主与加入握手，"
                    "以及把最后一次接受的状态持久化到本地；不负责状态广播的 quorum 收集。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java",
             "symbols": ["startElection", "becomeLeader", "joinLeaderInTerm", "getPreVoteResponse"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/coordination/PreVoteCollector.java",
             "symbols": ["PreVoteCollector", "start", "update"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/coordination/ElectionStrategy.java",
             "symbols": ["ElectionStrategy"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/GatewayMetaState.java",
             "symbols": ["GatewayMetaState"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/MetaStateService.java",
             "symbols": ["MetaStateService"]},
            {"path": "server/src/main/java/org/elasticsearch/gateway/PersistedClusterStateService.java",
             "symbols": ["PersistedClusterStateService"]},
            {"path": "server/src/main/java/org/elasticsearch/cluster/metadata/Metadata.java",
             "symbols": ["Metadata"]},
        ],
    },

    # ============ E-查询与分页 ============
    {
        "feature_group": "E-查询与分页",
        "feature": "bm25-query-dsl",
        "title": "BM25 打分与查询改写",
        "page_file": "e01-bm25-query-dsl.md",
        "boundary": "负责默认相似度的选择与 BM25 公式的 Elasticsearch 口径、"
                    "以及 QueryBuilder 到 Lucene Query 的构造与多轮改写；"
                    "不负责把命中结果取回（fetch）、不负责聚合。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java",
             "symbols": ["SimilarityService", "DEFAULT_SIMILARITY", "getDefaultSimilarity"]},
            {"path": "server/src/main/java/org/elasticsearch/index/similarity/SimilarityProviders.java",
             "symbols": ["SimilarityProviders", "createBM25Similarity", "DISCOUNT_OVERLAPS"]},
            {"path": "server/src/main/java/org/elasticsearch/lucene/similarity/LegacyBM25Similarity.java",
             "symbols": ["LegacyBM25Similarity", "scorer", "getK1", "computeNorm"]},
            {"path": "server/src/main/java/org/elasticsearch/index/query/AbstractQueryBuilder.java",
             "symbols": ["AbstractQueryBuilder", "doToQuery", "doRewrite", "rewrite"]},
            {"path": "server/src/main/java/org/elasticsearch/index/query/QueryRewriteContext.java",
             "symbols": ["QueryRewriteContext", "getIndexAnalyzers"]},
            {"path": "server/src/main/java/org/elasticsearch/search/query/QueryPhase.java",
             "symbols": ["QueryPhase", "execute", "canEarlyTerminate"]},
        ],
    },
    {
        "feature_group": "E-查询与分页",
        "feature": "scroll-search-after",
        "title": "游标与 search_after 分页",
        "page_file": "e02-scroll-search-after.md",
        "boundary": "负责保持分片搜索上下文存活（scroll/PIT + keepAlive）、"
                    "以及用上一页最后一条的排序值做游标式翻页；"
                    "不负责打分、不负责 from/size 深翻页的代价控制。",
        "refs": [
            {"path": "server/src/main/java/org/elasticsearch/search/internal/ScrollContext.java",
             "symbols": ["ScrollContext", "lastEmittedDoc", "totalHits"]},
            {"path": "server/src/main/java/org/elasticsearch/search/searchafter/SearchAfterBuilder.java",
             "symbols": ["SearchAfterBuilder", "buildFieldDoc", "setSortValues", "SEARCH_AFTER"]},
            {"path": "server/src/main/java/org/elasticsearch/search/internal/ShardSearchContextId.java",
             "symbols": ["ShardSearchContextId"]},
            {"path": "server/src/main/java/org/elasticsearch/search/SearchService.java",
             "symbols": ["SearchService", "openReaderContext", "createContext"]},
            {"path": "server/src/main/java/org/elasticsearch/search/fetch/FetchPhase.java",
             "symbols": ["FetchPhase", "execute"]},
        ],
    },
]
