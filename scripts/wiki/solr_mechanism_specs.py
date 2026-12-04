# -*- coding: utf-8 -*-
"""solr 机制清单（Wiki 生产项目）。

盘点范围：codeload tarball 共 9067 文件，其中 Java 4753 文件 / 943561 行。
核心子树聚焦 `solr/core/src/java/org/apache/solr/`：

- `search/`   331 文件 / 62845 行（facet 65、join 41、grouping 34、function 18、
               similarities 12、stats 11、vector 9、mlt 6、numericrange 2）
- `handler/`  305 文件 / 66811 行（admin 140、component 62、export 30、designer 12、
               configsets 8、loader 10、tagger 10）
- `cloud/`    105 文件 / 29595 行（api 45、overseer 9）
- `update/`   104 文件 / 24670 行（processor 73）
- `core/`      83 文件 / 20921 行（backup 16、snapshots 4）
- `schema/`    80 文件 / 20281 行
- `request/`   22 文件 / 5729 行、`parser/` 8 文件 / 4404 行

集群状态的两个数据类不在 core 里：`ClusterState` 在 `solr/solrj/src/java`，
`ZkStateReader` 在 `solr/solrj-zookeeper/src/java`，所以 `--src-prefix` 用三前缀。

四个独有机制面：
1. **配置集（ConfigSet）是可以被多个 core 共享的不可变对象**，`ConfigSet` 里
   `solrConfig` 是 final、`schema` 是 volatile 且带 `SchemaSupplier` 懒加载，
   注释明说「Immutable」，重载走 `SolrCore.reload` 克隆一个新 core 再换指针。
2. **searcher 是可引用计数的可替换快照**：`SolrCore` 持 `_searcher` 与
   `_searchers`/`_realtimeSearchers` 两个双端队列，`getSearcher` 用 `searcherLock`
   加 `openSearcherLock` 两把锁、`maxWarmingSearchers` 限流，预热在单线程
   `searcherExecutor` 上跑。
3. **托管 schema 用 ZooKeeper 版本号做乐观并发**：`persistManagedSchemaToZooKeeper`
   用 `zkClient.setData(path, data, schemaZkVersion)`，版本不匹配就抛
   `SchemaChangedInZkException`（HTTP 409），`SchemaManager` 在超时窗口内重试。
4. **分片选主是 ZooKeeper 顺序节点 + 前驱监听**：`LeaderElector.joinElection` 建
   `EPHEMERAL_SEQUENTIAL` 节点，`checkIfIamLeader` 只认 `seqs.get(0)`，否则
   watch 前一个节点；能否当 leader 还要过 `ShardTerms.canBecomeLeader` 这道 term 闸。

源码锚点：`solr@codeload-tarball`（`.cache/repos/solr`，无 .git）。
"""

GROUP_ORDER = [
    "A-核心容器与配置",
    "B-schema 与写入路径",
    "C-查询解析与组件链",
    "D-缓存与分面聚合",
    "E-SolrCloud 集群",
]

MECHANISM_SPECS = [
    # ============ A-核心容器与配置 ============
    {
        "feature_group": "A-核心容器与配置",
        "feature": "config-set-and-core-boot",
        "title": "配置集装配与核心装载",
        "page_file": "a01-config-set-and-core-boot.md",
        "boundary": "负责把一份 solrconfig.xml / managed-schema.xml 装配成可复用的 ConfigSet，"
                    "再据此创建 SolrCore 并初始化 IndexWriter 参数与目录工厂；"
                    "不负责 searcher 的打开与预热、不负责 schema 的在线变更。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/core/ConfigSet.java",
             "symbols": ["ConfigSet", "getSolrConfig", "getIndexSchema", "SchemaSupplier"]},
            {"path": "solr/core/src/java/org/apache/solr/core/ConfigSetService.java",
             "symbols": ["ConfigSetService", "loadConfigSet", "createCoreResourceLoader"]},
            {"path": "solr/core/src/java/org/apache/solr/core/SolrResourceLoader.java",
             "symbols": ["SolrResourceLoader", "newInstance"]},
            {"path": "solr/core/src/java/org/apache/solr/core/SolrCore.java",
             "symbols": ["SolrCore", "getLatestSchema", "setLatestSchema", "reload"]},
            {"path": "solr/core/src/java/org/apache/solr/core/SolrConfig.java",
             "symbols": ["SolrConfig", "DEFAULT_CONF_FILE", "luceneMatchVersion",
                         "queryResultWindowSize", "filterCacheConfig"]},
            {"path": "solr/core/src/java/org/apache/solr/update/SolrIndexConfig.java",
             "symbols": ["SolrIndexConfig", "DEFAULT_MERGE_SCHEDULER_CLASSNAME", "ramBufferSizeMB",
                         "mergePolicyFactoryInfo", "mergeSchedulerInfo", "buildMergePolicy",
                         "buildMergeScheduler"]},
            {"path": "solr/core/src/java/org/apache/solr/core/CachingDirectoryFactory.java",
             "symbols": ["CachingDirectoryFactory"]},
            {"path": "solr/core/src/java/org/apache/solr/schema/IndexSchema.java",
             "symbols": ["LUCENE_MATCH_VERSION_PARAM"]},
        ],
    },
    {
        "feature_group": "A-核心容器与配置",
        "feature": "searcher-refcount-and-warming",
        "title": "Searcher 引用计数与自动预热",
        "page_file": "a02-searcher-refcount-and-warming.md",
        "boundary": "负责 SolrIndexSearcher 的按需打开、引用计数、注册替换与打开后的自动预热，"
                    "并处理并发打开时的限流与等待；"
                    "不负责段合并、不负责缓存内容本身的淘汰策略。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/core/SolrCore.java",
             "symbols": ["SolrCore", "getSearcher", "openNewSearcher", "registerSearcher",
                         "searcherLock"]},
            {"path": "solr/core/src/java/org/apache/solr/core/SolrConfig.java",
             "symbols": ["SolrConfig", "useColdSearcher", "maxWarmingSearchers"]},
            {"path": "solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java",
             "symbols": ["SolrIndexSearcher", "warm", "getProcessedFilter"]},
            {"path": "solr/core/src/java/org/apache/solr/update/CommitTracker.java",
             "symbols": ["CommitTracker", "addedDocument", "scheduleCommitWithin", "didCommit"]},
            {"path": "solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java",
             "symbols": ["CommitUpdateCommand", "openSearcher", "waitSearcher", "softCommit"]},
        ],
    },

    # ============ B-schema 与写入路径 ============
    {
        "feature_group": "B-schema 与写入路径",
        "feature": "managed-schema-zk-versioning",
        "title": "托管 Schema 的版本协商",
        "page_file": "b01-managed-schema-zk-versioning.md",
        "boundary": "负责把不可变的 IndexSchema 升级成可持久化的 ManagedIndexSchema，"
                    "并在 ZooKeeper 上用 schemaZkVersion 做乐观并发的写-重试；"
                    "不负责分析器链的逐字段装配、不负责文档写入。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/schema/IndexSchema.java",
             "symbols": ["IndexSchema", "getUniqueKeyField", "getFieldOrNull", "isMutable",
                         "getCopyFieldsList", "loadFields"]},
            {"path": "solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java",
             "symbols": ["ManagedIndexSchema", "persistManagedSchema",
                         "persistManagedSchemaToZooKeeper", "addFields", "getSchemaZkVersion",
                         "SchemaChangedInZkException"]},
            {"path": "solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java",
             "symbols": ["ManagedIndexSchemaFactory", "DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME",
                         "upgradeToManagedSchema", "create"]},
            {"path": "solr/core/src/java/org/apache/solr/schema/SchemaManager.java",
             "symbols": ["SchemaManager", "performOperations"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/SchemaHandler.java",
             "symbols": ["SchemaHandler", "handleRequestBody", "registerV2"]},
            {"path": "solr/core/src/java/org/apache/solr/schema/FieldType.java",
             "symbols": ["FieldType", "isPointField"]},
        ],
    },
    {
        "feature_group": "B-schema 与写入路径",
        "feature": "commit-and-tlog-ordering",
        "title": "提交语义与 tlog 写入顺序",
        "page_file": "b02-commit-and-tlog-ordering.md",
        "boundary": "负责把 add/delete 命令落到 IndexWriter、按硬提交/软提交/自动提交三档控制可见性，"
                    "并保证事务日志与索引的写入先后顺序；"
                    "不负责副本间的版本去重、不负责段合并策略。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java",
             "symbols": ["DirectUpdateHandler2", "addDoc", "addDoc0", "doNormalUpdate", "commit",
                         "shouldCommit", "rollback"]},
            {"path": "solr/core/src/java/org/apache/solr/update/UpdateHandler.java",
             "symbols": ["UpdateHandler", "addDoc", "commit"]},
            {"path": "solr/core/src/java/org/apache/solr/update/CommitTracker.java",
             "symbols": ["CommitTracker", "DOC_COMMIT_DELAY_MS", "addedDocument"]},
            {"path": "solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java",
             "symbols": ["CommitUpdateCommand", "prepareCommit", "openSearcher"]},
            {"path": "solr/core/src/java/org/apache/solr/update/UpdateLog.java",
             "symbols": ["UpdateLog", "bufferUpdates", "applyBufferedUpdates", "getRecentUpdates",
                         "getDBQNewer"]},
            {"path": "solr/core/src/java/org/apache/solr/update/TransactionLog.java",
             "symbols": ["TransactionLog", "write", "lookup", "getLogSize"]},
        ],
    },

    # ============ C-查询解析与组件链 ============
    {
        "feature_group": "C-查询解析与组件链",
        "feature": "qparser-and-local-params",
        "title": "查询解析器的本地参数分派",
        "page_file": "c01-qparser-and-local-params.md",
        "boundary": "负责按 `{!type=...}` 本地参数选定 QParserPlugin、把查询串解析成 Lucene Query，"
                    "并实现 lucene/dismax/edismax 三档的字段加权与短语提升；"
                    "不负责打分公式、不负责分片合并。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/search/QParser.java",
             "symbols": ["QParser", "getParser", "getLocalParams", "getParam"]},
            {"path": "solr/core/src/java/org/apache/solr/search/QParserPlugin.java",
             "symbols": ["QParserPlugin", "DEFAULT_QTYPE", "createParser"]},
            {"path": "solr/core/src/java/org/apache/solr/search/LuceneQParser.java",
             "symbols": ["LuceneQParser", "parse"]},
            {"path": "solr/core/src/java/org/apache/solr/search/SolrQueryParser.java",
             "symbols": ["SolrQueryParser"]},
            {"path": "solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java",
             "symbols": ["SolrQueryParserBase", "setDefaultOperator", "getFieldQuery"]},
            {"path": "solr/core/src/java/org/apache/solr/search/DisMaxQParser.java",
             "symbols": ["DisMaxQParser", "parseQueryFields", "addMainQuery", "getParser"]},
            {"path": "solr/core/src/java/org/apache/solr/search/ExtendedDismaxQParser.java",
             "symbols": ["ExtendedDismaxQParser", "splitIntoClauses", "parseOriginalQuery",
                         "addShingledPhraseQueries", "Clause"]},
        ],
    },
    {
        "feature_group": "C-查询解析与组件链",
        "feature": "search-component-chain",
        "title": "搜索组件链与分片两阶段执行",
        "page_file": "c02-search-component-chain.md",
        "boundary": "负责把 SearchComponent 列表按 stage 推进、收集组件产生的 ShardRequest 并发往分片、"
                    "再合并响应；"
                    "不负责单个组件的业务算法（分面/高亮各有自己的页）。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java",
             "symbols": ["SearchComponent", "prepare", "process", "distributedProcess",
                         "finishStage", "standard_components"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/SearchHandler.java",
             "symbols": ["SearchHandler", "handleRequestBody", "processComponents",
                         "processComponentsDistrib"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/ResponseBuilder.java",
             "symbols": ["ResponseBuilder", "STAGE_EXECUTE_QUERY", "addRequest", "getResults"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/QueryComponent.java",
             "symbols": ["QueryComponent", "prepare", "process", "createMainQuery", "mergeIds"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/HttpShardHandler.java",
             "symbols": ["HttpShardHandler", "submit", "takeCompletedIncludingErrors",
                         "prepDistributed"]},
        ],
    },

    # ============ D-缓存与分面聚合 ============
    {
        "feature_group": "D-缓存与分面聚合",
        "feature": "filter-cache-and-result-cache",
        "title": "过滤器缓存与结果缓存分档",
        "page_file": "d01-filter-cache-and-result-cache.md",
        "boundary": "负责 filterCache 与 queryResultCache 的键设计、装载时机、"
                    "命中判定与重新打开 searcher 时的预热迁移；"
                    "不负责分面计数、不负责文档缓存与 fieldValue 缓存。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java",
             "symbols": ["SolrIndexSearcher", "filterCache", "queryResultCache",
                         "getAndCacheDocSet"]},
            {"path": "solr/core/src/java/org/apache/solr/search/SolrCache.java",
             "symbols": ["SolrCache", "State", "computeIfAbsent", "SIZE_PARAM"]},
            {"path": "solr/core/src/java/org/apache/solr/search/CaffeineCache.java",
             "symbols": ["CaffeineCache", "init", "computeIfAbsent", "warm"]},
            {"path": "solr/core/src/java/org/apache/solr/search/CacheConfig.java",
             "symbols": ["CacheConfig", "getConfig", "newInstance"]},
            {"path": "solr/core/src/java/org/apache/solr/search/QueryResultKey.java",
             "symbols": ["QueryResultKey", "hashCode", "equals"]},
            {"path": "solr/core/src/java/org/apache/solr/search/SolrCacheBase.java",
             "symbols": ["SolrCacheBase"]},
        ],
    },
    {
        "feature_group": "D-缓存与分面聚合",
        "feature": "facet-shard-aggregation",
        "title": "分面计数的分片聚合与补偿",
        "page_file": "d02-facet-shard-aggregation.md",
        "boundary": "负责 facet.field/facet.range/facet.pivot 的计数方法选择（enum/fcs/fc/uif）、"
                    "分片侧的 overrequest 与 refine 补偿、以及协调节点的合并；"
                    "不负责 JSON Facet 的流式管道、不负责缓存实现。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java",
             "symbols": ["FacetComponent", "process", "getFacetCounts",
                         "modifyRequestForFieldFacets", "finishStage"]},
            {"path": "solr/core/src/java/org/apache/solr/request/SimpleFacets.java",
             "symbols": ["SimpleFacets", "getTermCounts", "selectFacetMethod", "FacetMethod",
                         "getFacetFieldCounts"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/RangeFacetProcessor.java",
             "symbols": ["RangeFacetProcessor", "getFacetRangeCounts"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/component/PivotFacetProcessor.java",
             "symbols": ["PivotFacetProcessor", "process"]},
            {"path": "solr/core/src/java/org/apache/solr/search/facet/FacetModule.java",
             "symbols": ["FacetModule", "COMPONENT_NAME"]},
        ],
    },

    # ============ E-SolrCloud 集群 ============
    {
        "feature_group": "E-SolrCloud 集群",
        "feature": "cluster-state-publish-watch",
        "title": "集群状态的发布与监听",
        "page_file": "e01-cluster-state-publish-watch.md",
        "boundary": "负责把副本状态写进 ZooKeeper、经 Overseer 队列或分布式状态更新落成 ClusterState，"
                    "以及客户端侧 watcher 的读取与刷新；"
                    "不负责选主投票、不负责索引数据复制。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/cloud/ZkController.java",
             "symbols": ["ZkController", "register", "publish", "publishAndWaitForDownStates",
                         "publishNodeAsDown", "joinElection"]},
            {"path": "solr/solrj-zookeeper/src/java/org/apache/solr/common/cloud/ZkStateReader.java",
             "symbols": ["ZkStateReader", "getClusterState", "createClusterStateWatchersAndUpdate",
                         "getLeaderRetry"]},
            {"path": "solr/solrj/src/java/org/apache/solr/common/cloud/ClusterState.java",
             "symbols": ["ClusterState", "getCollectionOrNull", "getLiveNodes", "copyWith"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/Overseer.java",
             "symbols": ["Overseer", "getStateUpdateQueue", "processMessage"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/DistributedClusterStateUpdater.java",
             "symbols": ["DistributedClusterStateUpdater", "doSingleStateUpdate",
                         "isDistributedStateUpdate", "MutatingCommand"]},
        ],
    },
    {
        "feature_group": "E-SolrCloud 集群",
        "feature": "shard-leader-election-and-recovery",
        "title": "分片选主与副本恢复",
        "page_file": "e02-shard-leader-election-and-recovery.md",
        "boundary": "负责分片级 leader 的 ZooKeeper 顺序节点选举、term 值对当主资格的限制，"
                    "以及副本启动时的 peer-sync / 全量拷贝两条恢复路径；"
                    "不负责集群状态的字段格式、不负责查询路由。",
        "refs": [
            {"path": "solr/core/src/java/org/apache/solr/cloud/LeaderElector.java",
             "symbols": ["LeaderElector", "joinElection", "checkIfIamLeader",
                         "runIamLeaderProcess", "getSeq"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/ElectionContext.java",
             "symbols": ["ElectionContext", "runLeaderProcess", "cancelElection", "electionPath",
                         "leaderSeqPath"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/ShardLeaderElectionContext.java",
             "symbols": ["ShardLeaderElectionContext", "runLeaderProcess", "cancelElection"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/ShardTerms.java",
             "symbols": ["ShardTerms", "canBecomeLeader", "increaseTerms", "setHighestTerms"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/ZkShardTerms.java",
             "symbols": ["ZkShardTerms", "canBecomeLeader", "registered",
                         "ensureTermsIsHigher"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/RecoveryStrategy.java",
             "symbols": ["RecoveryStrategy", "doRecovery", "doSyncOrReplicateRecovery",
                         "doReplicateOnlyRecovery", "replay"]},
            {"path": "solr/core/src/java/org/apache/solr/update/PeerSync.java",
             "symbols": ["PeerSync", "sync", "PeerSyncResult"]},
            {"path": "solr/core/src/java/org/apache/solr/update/PeerSyncWithLeader.java",
             "symbols": ["PeerSyncWithLeader", "sync"]},
            {"path": "solr/core/src/java/org/apache/solr/handler/ReplicationHandler.java",
             "symbols": ["ReplicationHandler", "handleRequestBody", "fetchIndex", "doFetch",
                         "CMD_FETCH_INDEX"]},
            {"path": "solr/core/src/java/org/apache/solr/cloud/ReplicateFromLeader.java",
             "symbols": ["ReplicateFromLeader", "startReplication", "stopReplication"]},
        ],
    },
]
