# -*- coding: utf-8 -*-
"""opensearch 机制清单（Wiki 生产项目）。

盘点范围：codeload tarball 共 19533 个文件；核心聚焦
`server/src/main/java/org/opensearch/` 下 5110 个 `.java`、约 94.4 万行，按包分布：

- `index/`      1030 文件 / 221493 行（mapper 132、engine 163、query 105、store 85、
                shard 44、translog 57、codec 37、similarity 7、merge 6）
- `search/`      909 文件 / 175118 行（aggregations 540、suggest 52、fetch 48、
                query 36、profile 47、sort 19、startree 19）
- `cluster/`     341 文件 /  89373 行（routing 118、metadata 57、coordination 50、service 16）
- `indices/`     162 文件 /  32774 行（replication 51、recovery 34）
- `gateway/`      67 文件 /  19144 行（remote 36）
- `snapshots/`    30 文件 /  11119 行；`repositories/` 37 / 12532；`action/` 1056 / 148230

OpenSearch 是 Elasticsearch 7.10.2 的 Apache-2.0 分支（2021 年 fork）。本批只写读到的
OpenSearch 自有实现：`InternalEngine` / `DataFormatAwareEngine`、`IndexShard`、
`AllocationService` / `BalancedShardsAllocator`、`ClusterApplierService` / `ClusterManagerService`
（不是 `MasterService`）、`PersistedClusterStateService`、`OpenSearchTieredMergePolicy`、
`ShardsBatchGatewayAllocator`（批量分配，上游没有）、`StarTreeQueryHelper`（分析型聚合预计算，
上游没有）等。命名上 cluster-manager 已取代 master 词汇，`ClusterManagerService` 是真实类名。

源码锚点：`opensearch@codeload-tarball`（`.cache/repos/opensearch`，无 .git）。
"""

GROUP_ORDER = [
    "A-映射与查询语义",
    "B-段与写入路径",
    "C-分片分配与恢复",
    "D-集群状态与数据保护",
    "E-搜索执行与分页聚合",
]

MECHANISM_SPECS = [
    # ============ A-映射与查询语义 ============
    {
        "feature_group": "A-映射与查询语义",
        "feature": "mapping-and-analyzer",
        "title": "映射合并与分析器装配",
        "page_file": "a01-mapping-and-analyzer.md",
        "boundary": "负责把 JSON mapping 解析成 DocumentMapper/Mapping 树、按 MergeReason 区分"
                    "「更新 / 索引模板 / 恢复」三种合并语义，并把 char_filter/tokenizer/token_filter"
                    "装配成每索引的 IndexAnalyzers；不负责倒排表的物理编码，也不负责查询期打分。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/index/mapper/MapperService.java",
             "symbols": ["MapperService", "internalMerge", "MergeReason", "updateMapping",
                         "MAPPING_UPDATE_PREFLIGHT", "SINGLE_MAPPING_NAME"]},
            {"path": "server/src/main/java/org/opensearch/index/mapper/Mapping.java",
             "symbols": ["Mapping", "mergedMetadataMappers", "INDEX_TEMPLATE"]},
            {"path": "server/src/main/java/org/opensearch/index/mapper/DocumentMapper.java",
             "symbols": ["DocumentMapper", "validate", "merge"]},
            {"path": "server/src/main/java/org/opensearch/index/analysis/AnalysisRegistry.java",
             "symbols": ["AnalysisRegistry", "buildCustomAnalyzer", "DEFAULT_ANALYZER_NAME", "build"]},
            {"path": "server/src/main/java/org/opensearch/index/analysis/IndexAnalyzers.java",
             "symbols": ["IndexAnalyzers", "getDefaultSearchAnalyzer"]},
            {"path": "server/src/main/java/org/opensearch/index/mapper/TextFieldMapper.java",
             "symbols": ["TextFieldMapper", "positionIncrementGap", "searchAnalyzer"]},
            {"path": "server/src/main/java/org/opensearch/cluster/metadata/MetadataMappingService.java",
             "symbols": ["MetadataMappingService", "putMapping"]},
        ],
    },
    {
        "feature_group": "A-映射与查询语义",
        "feature": "bm25-and-query-dsl",
        "title": "BM25 相似度与查询 DSL 降级",
        "page_file": "a02-bm25-and-query-dsl.md",
        "boundary": "负责把 JSON 查询子句降级成 Lucene Query（含 match/bool/query_string 的"
                    "分词语义与 minimum_should_match 修补），以及按字段选择 BM25 相似度并在建索引期"
                    "校验打分函数的良态性；不负责收集器、分页与聚合。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/index/similarity/SimilarityProviders.java",
             "symbols": ["SimilarityProviders", "createBM25Similarity", "createLegacyBM25Similarity"]},
            {"path": "server/src/main/java/org/opensearch/index/similarity/SimilarityService.java",
             "symbols": ["SimilarityService", "PerFieldSimilarity", "DEFAULT_SIMILARITY",
                         "validateScoresArePositive"]},
            {"path": "server/src/main/java/org/opensearch/index/query/AbstractQueryBuilder.java",
             "symbols": ["AbstractQueryBuilder", "doToQuery"]},
            {"path": "server/src/main/java/org/opensearch/index/query/MatchQueryBuilder.java",
             "symbols": ["MatchQueryBuilder", "doToQuery", "DEFAULT_OPERATOR"]},
            {"path": "server/src/main/java/org/opensearch/index/query/BoolQueryBuilder.java",
             "symbols": ["BoolQueryBuilder"]},
            {"path": "server/src/main/java/org/opensearch/index/query/QueryStringQueryBuilder.java",
             "symbols": ["QueryStringQueryBuilder"]},
        ],
    },

    # ============ B-段与写入路径 ============
    {
        "feature_group": "B-段与写入路径",
        "feature": "segment-merge-and-scheduling",
        "title": "段合并预算与合并调度",
        "page_file": "b01-segment-merge-and-scheduling.md",
        "boundary": "负责选「哪些段该合并」（tiered / log-byte-size 两套策略、预算与删除回收权重）"
                    "以及「用几个线程、合并期间要不要停写」；不负责刷新与提交、不负责 translog 生命周期。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java",
             "symbols": ["TieredMergePolicyProvider", "DEFAULT_MAX_MERGE_AT_ONCE",
                         "DEFAULT_SEGMENTS_PER_TIER", "DEFAULT_MAX_MERGED_SEGMENT",
                         "DEFAULT_FLOOR_SEGMENT", "getMergePolicy"]},
            {"path": "server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java",
             "symbols": ["OpenSearchTieredMergePolicy", "findForcedMerges"]},
            {"path": "server/src/main/java/org/opensearch/index/shard/OpenSearchMergePolicy.java",
             "symbols": ["OpenSearchMergePolicy", "shouldUpgrade", "findForcedMerges"]},
            {"path": "server/src/main/java/org/opensearch/index/LogByteSizeMergePolicyProvider.java",
             "symbols": ["LogByteSizeMergePolicyProvider"]},
            {"path": "server/src/main/java/org/opensearch/index/MergePolicyProvider.java",
             "symbols": ["MergePolicyProvider", "INDEX_MERGE_ENABLED"]},
            {"path": "server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java",
             "symbols": ["MergeSchedulerConfig", "getMaxThreadCount", "isAutoThrottle",
                         "getMaxMergeCount", "MAX_FORCE_MERGE_MB_PER_SEC_SETTING"]},
            {"path": "server/src/main/java/org/opensearch/index/engine/OpenSearchConcurrentMergeScheduler.java",
             "symbols": ["OpenSearchConcurrentMergeScheduler", "maybeStall", "doMerge", "onGoingMerges"]},
            {"path": "server/src/main/java/org/opensearch/index/merge/OnGoingMerge.java",
             "symbols": ["OnGoingMerge"]},
        ],
    },
    {
        "feature_group": "B-段与写入路径",
        "feature": "refresh-flush-translog",
        "title": "刷新、flush 与 translog 代际",
        "page_file": "b02-refresh-flush-translog.md",
        "boundary": "负责「写进去的文档何时对搜索可见」（refresh + RefreshListeners）、"
                    "「何时落成 Lucene 提交点」（flush 与周期性 flush 判据）以及 translog 的追加、"
                    "fsync 与代际裁剪；不负责段合并策略的选择。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/index/engine/InternalEngine.java",
             "symbols": ["refresh", "maybeRefresh", "shouldPeriodicallyFlush", "flush",
                         "lastRefreshedCheckpointListener"]},
            {"path": "server/src/main/java/org/opensearch/index/shard/IndexShard.java",
             "symbols": ["refresh", "AsyncShardRefreshTask", "AsyncShardFlushTask"]},
            {"path": "server/src/main/java/org/opensearch/index/shard/RefreshListeners.java",
             "symbols": ["RefreshListeners", "addOrNotify"]},
            {"path": "server/src/main/java/org/opensearch/index/translog/Translog.java",
             "symbols": ["Translog", "TRANSLOG_FILE_PREFIX", "CHECKPOINT_FILE_NAME"]},
            {"path": "server/src/main/java/org/opensearch/index/translog/LocalTranslog.java",
             "symbols": ["LocalTranslog", "ensureSynced"]},
            {"path": "server/src/main/java/org/opensearch/index/translog/TranslogWriter.java",
             "symbols": ["TranslogWriter", "syncNeeded", "syncUpTo"]},
            {"path": "server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java",
             "symbols": ["InternalTranslogManager", "trimUnreferencedReaders", "shouldPeriodicallyFlush"]},
            {"path": "server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java",
             "symbols": ["CombinedDeletionPolicy", "indexOfKeptCommits", "updateRetentionPolicy"]},
        ],
    },
    # ============ C-分片分配与恢复 ============
    {
        "feature_group": "C-分片分配与恢复",
        "feature": "shard-allocation-and-rebalance",
        "title": "分片分配与均衡决策",
        "page_file": "c01-shard-allocation-and-rebalance.md",
        "boundary": "负责把「未分配分片该放到哪个节点」「已分配分片该不该搬」算成一串"
                    "RoutingNode 上的移动（decider 过滤 + 权重均衡），包含 gateway 的"
                    "现有分片批量预热；不负责集群状态的持久化与发布。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/AllocationService.java",
             "symbols": ["AllocationService", "reroute", "allocateExistingUnassignedShards",
                         "disassociateDeadNodes", "explainUnassignedShardAllocation"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/RoutingAllocation.java",
             "symbols": ["RoutingAllocation", "debugDecision", "ignoreDisable", "routingNodesChanged"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/allocator/BalancedShardsAllocator.java",
             "symbols": ["BalancedShardsAllocator", "allocate", "LocalShardsBalancer",
                         "RemoteShardsBalancer", "THRESHOLD_SETTING"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/allocator/LocalShardsBalancer.java",
             "symbols": ["LocalShardsBalancer", "allocateUnassigned", "moveShards", "balance",
                         "tryRelocateShard"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/decider/AllocationDeciders.java",
             "symbols": ["AllocationDeciders", "canAllocate", "canRemain", "canRebalance"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/allocation/decider/Decision.java",
             "symbols": ["Decision", "Type"]},
            {"path": "server/src/main/java/org/opensearch/gateway/GatewayAllocator.java",
             "symbols": ["GatewayAllocator", "allocateUnassigned", "beforeAllocation", "fetchData"]},
            {"path": "server/src/main/java/org/opensearch/gateway/PrimaryShardAllocator.java",
             "symbols": ["PrimaryShardAllocator", "buildNodesToAllocate", "makeAllocationDecision"]},
            {"path": "server/src/main/java/org/opensearch/gateway/ShardsBatchGatewayAllocator.java",
             "symbols": ["ShardsBatchGatewayAllocator"]},
            {"path": "server/src/main/java/org/opensearch/gateway/ReplicaShardAllocator.java",
             "symbols": ["ReplicaShardAllocator", "canPerformOperationBasedRecovery", "hasMatchingSyncId"]},
        ],
    },
    {
        "feature_group": "C-分片分配与恢复",
        "feature": "peer-recovery",
        "title": "主副本间的分片恢复",
        "page_file": "c02-peer-recovery.md",
        "boundary": "负责「把主分片的段文件与 translog 追平到目标副本」这一条链：文件传输、"
                    "translog 快照重放、finalize 与切换为 started；不负责快照恢复，也不负责决定"
                    "谁是主。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/indices/recovery/RecoverySourceHandler.java",
             "symbols": ["RecoverySourceHandler", "recoverToTarget", "waitForAssignmentPropagate",
                         "PEER_RECOVERY_NAME"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/LocalStorePeerRecoverySourceHandler.java",
             "symbols": ["LocalStorePeerRecoverySourceHandler", "innerRecoveryToTarget",
                         "isSequenceNumberBasedRecovery"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/PeerRecoveryTargetService.java",
             "symbols": ["PeerRecoveryTargetService", "Actions", "FILES_INFO", "PREPARE_TRANSLOG"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/RecoveryTarget.java",
             "symbols": ["RecoveryTarget"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/RecoveryState.java",
             "symbols": ["RecoveryState", "Stage", "VERIFY_INDEX"]},
            {"path": "server/src/main/java/org/opensearch/cluster/routing/RecoverySource.java",
             "symbols": ["RecoverySource", "PeerRecoverySource"]},
            {"path": "server/src/main/java/org/opensearch/index/engine/Engine.java",
             "symbols": ["acquireHistoryRetentionLock", "newChangesSnapshot", "getMinRetainedSeqNo"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/RecoverySettings.java",
             "symbols": ["RecoverySettings", "INDICES_RECOVERY_MAX_BYTES_PER_SEC_SETTING"]},
            {"path": "server/src/main/java/org/opensearch/indices/recovery/MultiChunkTransfer.java",
             "symbols": ["MultiChunkTransfer"]},
            {"path": "server/src/main/java/org/opensearch/index/engine/LuceneChangesSnapshot.java",
             "symbols": ["LuceneChangesSnapshot"]},
        ],
    },

    # ============ D-集群状态与数据保护 ============
    {
        "feature_group": "D-集群状态与数据保护",
        "feature": "cluster-state-and-election",
        "title": "带 term 的选主与两阶段状态发布",
        "page_file": "d01-cluster-state-and-election.md",
        "boundary": "负责 cluster-manager 选举（pre-vote、start-join、join、term 单调）与"
                    "集群状态的发布—提交（publish / apply-commit 两阶段），以及状态在"
                    "cluster-manager 本地的持久化；不负责分片落到哪台机器。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/Coordinator.java",
             "symbols": ["Coordinator", "startElection", "becomeLeader", "becomeCandidate",
                         "becomeFollower", "localNodeMayWinElection"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/CoordinationState.java",
             "symbols": ["CoordinationState", "handleStartJoin", "handlePublishRequest",
                         "handlePublishResponse", "isPublishQuorum"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/Publication.java",
             "symbols": ["Publication", "isPublishQuorum", "sendApplyCommit"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/PreVoteCollector.java",
             "symbols": ["PreVoteCollector"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/JoinHelper.java",
             "symbols": ["JoinHelper", "sendStartJoinRequest"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/ElectionStrategy.java",
             "symbols": ["ElectionStrategy", "isElectionQuorum"]},
            {"path": "server/src/main/java/org/opensearch/cluster/service/ClusterApplierService.java",
             "symbols": ["ClusterApplierService", "setInitialState", "runTask", "addListener"]},
            {"path": "server/src/main/java/org/opensearch/cluster/service/ClusterManagerService.java",
             "symbols": ["ClusterManagerService", "submitStateUpdateTask", "calculateTaskOutputs"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/CoordinationMetadata.java",
             "symbols": ["CoordinationMetadata", "lastCommittedConfiguration", "getLastAcceptedConfiguration"]},
            {"path": "server/src/main/java/org/opensearch/cluster/coordination/Reconfigurator.java",
             "symbols": ["Reconfigurator"]},
        ],
    },
    {
        "feature_group": "D-集群状态与数据保护",
        "feature": "cluster-state-persistence-and-snapshot",
        "title": "集群状态落盘与快照恢复",
        "page_file": "d02-cluster-state-persistence-and-snapshot.md",
        "boundary": "负责「集群状态在磁盘上长什么样」（裸 Lucene 索引 + 增量文档 + term/version）"
                    "与「索引数据怎么进快照仓库、怎么从快照恢复」（元数据校验、增量文件映射、"
                    "分片级状态机）；不负责选主与发布协议。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/gateway/PersistedClusterStateService.java",
             "symbols": ["PersistedClusterStateService", "writeFullStateAndCommit", "loadBestOnDiskState",
                         "OnDiskState", "MetadataIndexWriter"]},
            {"path": "server/src/main/java/org/opensearch/gateway/GatewayMetaState.java",
             "symbols": ["GatewayMetaState", "LucenePersistedState", "AsyncLucenePersistedState",
                         "GatewayClusterApplier"]},
            {"path": "server/src/main/java/org/opensearch/gateway/GatewayService.java",
             "symbols": ["GatewayService", "performStateRecovery", "STATE_NOT_RECOVERED_BLOCK"]},
            {"path": "server/src/main/java/org/opensearch/snapshots/SnapshotsService.java",
             "symbols": ["SnapshotsService", "createSnapshot", "endSnapshot", "ensureBelowConcurrencyLimit"]},
            {"path": "server/src/main/java/org/opensearch/snapshots/SnapshotShardsService.java",
             "symbols": ["SnapshotShardsService", "startNewShards", "currentSnapshotShards"]},
            {"path": "server/src/main/java/org/opensearch/snapshots/RestoreService.java",
             "symbols": ["RestoreService", "restoreSnapshot"]},
            {"path": "server/src/main/java/org/opensearch/repositories/blobstore/BlobStoreRepository.java",
             "symbols": ["BlobStoreRepository", "finalizeSnapshot",
                         "writeUpdatedShardMetaDataAndComputeDeletes"]},
            {"path": "server/src/main/java/org/opensearch/index/snapshots/IndexShardSnapshotStatus.java",
             "symbols": ["IndexShardSnapshotStatus", "moveToStarted", "moveToFinalize", "Stage"]},
            {"path": "server/src/main/java/org/opensearch/cluster/SnapshotsInProgress.java",
             "symbols": ["SnapshotsInProgress", "State"]},
        ],
    },

    # ============ E-搜索执行与分页聚合 ============
    {
        "feature_group": "E-搜索执行与分页聚合",
        "feature": "scroll-and-pit",
        "title": "scroll 游标与 PIT 检索上下文",
        "page_file": "e01-scroll-and-pit.md",
        "boundary": "负责「一次查询、多次取页」的两种载体：scroll（保留搜索上下文的游标）与"
                    "point-in-time（固定 reader 视图 + 搜索上下文 id 集合）；不负责打分公式，"
                    "也不负责聚合归并。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/search/internal/ScrollContext.java",
             "symbols": ["ScrollContext", "lastEmittedDoc", "totalHits"]},
            {"path": "server/src/main/java/org/opensearch/search/Scroll.java",
             "symbols": ["Scroll", "keepAlive"]},
            {"path": "server/src/main/java/org/opensearch/action/search/SearchScrollQueryThenFetchAsyncAction.java",
             "symbols": ["SearchScrollQueryThenFetchAsyncAction"]},
            {"path": "server/src/main/java/org/opensearch/search/query/QueryPhase.java",
             "symbols": ["QueryPhase", "canEarlyTerminate", "DEFAULT_QUERY_PHASE_SEARCHER"]},
            {"path": "server/src/main/java/org/opensearch/action/search/TransportCreatePitAction.java",
             "symbols": ["TransportCreatePitAction", "CreateReaderContextRequest",
                         "CreateReaderContextResponse"]},
            {"path": "server/src/main/java/org/opensearch/action/search/CreatePitController.java",
             "symbols": ["CreatePitController", "executeCreatePit"]},
            {"path": "server/src/main/java/org/opensearch/action/search/PitSearchContextIdForNode.java",
             "symbols": ["PitSearchContextIdForNode"]},
            {"path": "server/src/main/java/org/opensearch/action/search/PitService.java",
             "symbols": ["PitService", "deletePitContexts"]},
        ],
    },
    {
        "feature_group": "E-搜索执行与分页聚合",
        "feature": "aggregation-framework",
        "title": "聚合的收集—归并两段式执行",
        "page_file": "e02-aggregation-framework.md",
        "boundary": "负责聚合请求如何被拆成 Aggregator 树、逐段收集桶、再按 name 归并成"
                    "InternalAggregation；不负责 query 降级与打分，也不负责分页游标。",
        "refs": [
            {"path": "server/src/main/java/org/opensearch/search/aggregations/Aggregator.java",
             "symbols": ["Aggregator", "SubAggCollectionMode", "getPostCollectionAggregation"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/AggregatorBase.java",
             "symbols": ["AggregatorBase", "getLeafCollector", "scoreMode"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/AggregatorFactories.java",
             "symbols": ["AggregatorFactories", "Builder"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/bucket/BucketsAggregator.java",
             "symbols": ["BucketsAggregator", "collectBucket"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/bucket/BestBucketsDeferringCollector.java",
             "symbols": ["BestBucketsDeferringCollector", "Entry"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/InternalAggregation.java",
             "symbols": ["InternalAggregation", "ReduceContext", "reduce"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/InternalAggregations.java",
             "symbols": ["InternalAggregations", "topLevelReduce"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/InternalMultiBucketAggregation.java",
             "symbols": ["InternalMultiBucketAggregation"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/MultiBucketCollector.java",
             "symbols": ["MultiBucketCollector"]},
            {"path": "server/src/main/java/org/opensearch/search/aggregations/AggregationProcessor.java",
             "symbols": ["AggregationProcessor"]},
        ],
    },
]
