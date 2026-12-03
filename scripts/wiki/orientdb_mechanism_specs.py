# -*- coding: utf-8 -*-
"""orientdb 机制清单（Wiki 生产项目）。

盘点范围：默认分支 develop 的 codeload tarball，共 5116 文件。Java 源码
分布：core/src 435734/2213、distributed/src 50656/388、server/src 36761/270、
lucene/src 30060/246、client/src 23898/221（行数/文件数）。真实包根是
`<module>/src/main/java/com/orientechnologies/...`，故 --src-prefix 取
`core/src,distributed/src,lucene/src` 三前缀，refs.path 均落在这些前缀下。

10 条机制按 5 组 × 2 篇：SQL 解析与计划、cluster 页与 rid 缓存、B-tree/SBTree
与 Lucene fulltext、乐观事务与 WAL/原子操作、图遍历与分布式复制。所有符号均
经词边界正则 re.search(r"\b"+re.escape(s)+r"\b", text) 逐条验证，237 个符号
0 失败（验证脚本留在 %TEMP%/wikaudit/orientdb/verify_final.py）。
"""

GROUP_ORDER = [
    "A-SQL 解析与查询计划",
    "B-Cluster 页与记录定位",
    "C-索引：SBTree 与全文",
    "D-事务与 WAL",
    "E-图遍历与分布式",
]

MECHANISM_SPECS = [
    # ============ A-SQL 解析与查询计划 ============
    {
        "feature_group": "A-SQL 解析与查询计划",
        "feature": "sql-parser-statement-cache",
        "title": "SQL 语句解析与 LRU 语句缓存",
        "page_file": "a01-sql-parser-statement-cache.md",
        "boundary": "负责把 SQL 文本解析成 OStatement 语法树并用 LRU 缓存已解析语句；不承担执行计划生成、索引选择与存储访问。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/parser/OStatementCache.java",
             "symbols": ["OStatementCache", "LinkedHashMap", "removeEldestEntry", "getStatement", "parse", "mapSize", "originalStatement"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/parser/OrientSql.java",
             "symbols": ["OrientSql", "SelectStatement", "MatchStatement", "WhereClause", "parse", "parseScript", "OStatement", "OSelectStatement"]},
        ],
    },
    {
        "feature_group": "A-SQL 解析与查询计划",
        "feature": "query-planner-index-step",
        "title": "SELECT 查询计划与索引读取步骤",
        "page_file": "a02-query-planner-index-step.md",
        "boundary": "负责把 OSelectStatement 变成 OInternalExecutionPlan 并挑选索引候选、拼装 FetchFromIndexStep；不负责 SQL 词法解析、WAL 落盘与分布式提交。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java",
             "symbols": ["OSelectExecutionPlanner", "QueryPlanningInfo", "createExecutionPlan", "optimizeQuery", "handleIndexAsTarget", "handleClassAsTarget", "handleFetchFromTarger", "calculateShardingStrategy", "OIndexCandidate", "OClassIndexFinder"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/executor/FetchFromIndexStep.java",
             "symbols": ["FetchFromIndexStep", "updateIndexStats", "getIndexName", "canBeCached", "OIndexStream", "internalStart", "OExecutionStream"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/parser/OExecutionPlanCache.java",
             "symbols": ["OExecutionPlanCache", "onSchemaUpdate", "onIndexManagerUpdate", "getLastInvalidation", "getInternal", "putInternal"]},
        ],
    },

    # ============ B-Cluster 页与记录定位 ============
    {
        "feature_group": "B-Cluster 页与记录定位",
        "feature": "cluster-page-layout",
        "title": "Cluster 页内布局与位置映射",
        "page_file": "b01-cluster-page-layout.md",
        "boundary": "负责记录槽在页内的追加、删除、碎片整理与 cluster position 到物理页的映射；不负责事务可见性、WAL 记录与索引维护。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java",
             "symbols": ["OClusterPage", "PAGE_SIZE", "MAX_RECORD_SIZE", "INDEX_ITEM_SIZE", "MARKED_AS_DELETED_FLAG", "POSITION_MASK", "appendRecord", "deleteRecord", "getFreePosition", "findHole", "doDefragmentation", "ENTRY_KIND_HOLE"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OPaginatedClusterV2.java",
             "symbols": ["OPaginatedClusterV2", "allocatePosition", "createRecord", "findNewPageToWrite", "readRecord", "getPhysicalPosition"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OClusterPositionMapV2.java",
             "symbols": ["OClusterPositionMapV2", "allocate", "get", "remove", "update", "getLastPosition"]},
        ],
    },
    {
        "feature_group": "B-Cluster 页与记录定位",
        "feature": "rid-record-cache",
        "title": "RID 编址与会话级记录缓存",
        "page_file": "b02-rid-record-cache.md",
        "boundary": "负责 cluster id + position 组成的 RID 编址与会话内 ORecord 复用；不负责磁盘页分配、索引查询与事务日志。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/id/ORID.java",
             "symbols": ["ORID", "CLUSTER_MAX", "CLUSTER_ID_INVALID", "CLUSTER_POS_INVALID", "getClusterId", "getClusterPosition", "isValid", "PREFIX", "SEPARATOR"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/id/ORecordId.java",
             "symbols": ["ORecordId", "clusterId", "clusterPosition", "fromString", "generateString", "PERSISTENT_SIZE", "isA"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/cache/OLocalRecordCache.java",
             "symbols": ["OLocalRecordCache", "updateRecord", "findRecord", "excludedCluster", "cacheHit", "cacheMiss", "underlying", "ORecordCache", "cache.level1"]},
        ],
    },

    # ============ C-索引：SBTree 与全文 ============
    {
        "feature_group": "C-索引：SBTree 与全文",
        "feature": "sbtree-index-engine",
        "title": "SBTree 桶分裂与索引引擎",
        "page_file": "c01-sbtree-index-engine.md",
        "boundary": "负责按键有序存储 RID、桶分裂与范围迭代；不承担文本分词、SQL 解析与事务提交协调。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java",
             "symbols": ["OSBTreeV2", "validatedPut", "iterateEntriesBetween", "firstKey", "lastKey", "keyStream", "acquireAtomicExclusiveLock", "fetchNextCachePortion", "isNullPointerSupport"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeBucketV2.java",
             "symbols": ["OSBTreeBucketV2", "switchBucketType", "addLeafEntry", "addNonLeafEntry", "find", "getLeftSibling", "getRightSibling", "shrink", "isLeaf", "SBTreeEntry"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/index/engine/OSBTreeIndexEngine.java",
             "symbols": ["OSBTreeIndexEngine", "VERSION", "DATA_FILE_EXTENSION", "updateUniqueIndexVersion", "remove", "get", "put", "load", "clear"]},
        ],
    },
    {
        "feature_group": "C-索引：SBTree 与全文",
        "feature": "lucene-fulltext-index",
        "title": "Lucene 全文索引与事务增量",
        "page_file": "c02-lucene-fulltext-index.md",
        "boundary": "负责把文档字段交给 Lucene 建索引并维护事务内增量变更；不负责通用 B-tree 键序、SQL 解析与 WAL 格式。",
        "refs": [
            {"path": "lucene/src/main/java/com/orientechnologies/lucene/engine/OLuceneFullTextIndexEngine.java",
             "symbols": ["OLuceneFullTextIndexEngine", "createIndexWriter", "buildDocument", "getResults", "hasRangeQuerySupport", "validatedPut", "put", "get", "remove"]},
            {"path": "lucene/src/main/java/com/orientechnologies/lucene/tx/OLuceneTxChanges.java",
             "symbols": ["OLuceneTxChanges", "numDocs", "getDeletedDocs", "isDeleted", "isUpdated", "deletedDocs", "searcher"]},
            {"path": "lucene/src/main/java/com/orientechnologies/lucene/builder/OLuceneQueryBuilder.java",
             "symbols": ["OLuceneQueryBuilder", "constructQueryString", "buildQuery", "prepareParseError", "query"]},
        ],
    },

    # ============ D-事务与 WAL ============
    {
        "feature_group": "D-事务与 WAL",
        "feature": "optimistic-tx-index-changes",
        "title": "乐观事务记录集与索引变更累积",
        "page_file": "d01-optimistic-tx-index-changes.md",
        "boundary": "负责会话层记录操作与索引变更的暂存、提交时身份修正；不负责页级原子性、WAL 落盘与网络投票。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionOptimistic.java",
             "symbols": ["OTransactionOptimistic", "allEntries", "indexEntries", "updatedRids", "txSerial", "commit", "rollback", "addIndexEntry", "getChangesForIndex", "changedDocuments"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/tx/OTransactionIndexChanges.java",
             "symbols": ["OTransactionIndexChanges", "OPERATION", "getChangesPerKey", "isClearIndex", "getNullChanges", "getChanges", "getAssociatedIndex"]},
        ],
    },
    {
        "feature_group": "D-事务与 WAL",
        "feature": "atomic-operation-wal",
        "title": "原子操作与写前日志 LSN",
        "page_file": "d02-atomic-operation-wal.md",
        "boundary": "负责把页修改包进原子单元、写 WAL 记录并以 LSN 追踪刷盘点；不解释 SQL 语义、不做事务投票与索引选择。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperationsManager.java",
             "symbols": ["OAtomicOperationsManager", "executeInsideAtomicOperation", "startAtomicOperation", "endAtomicOperation", "getCurrentOperation", "acquireReadLock", "releaseReadLock"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/atomicoperations/OAtomicOperation.java",
             "symbols": ["OAtomicOperation", "getOperationUnitId", "loadPageForWrite", "loadPageForRead", "addDeletedRidBag", "commitChanges", "rollbackInProgress"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OWriteAheadLog.java",
             "symbols": ["OWriteAheadLog", "MASTER_RECORD_EXTENSION", "WAL_SEGMENT_EXTENSION", "logAtomicOperationStartRecord", "logAtomicOperationEndRecord", "cutTill", "addCutTillLimit", "getFlushedLsn", "begin", "end"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OLogSequenceNumber.java",
             "symbols": ["OLogSequenceNumber", "getSegment", "getPosition", "compareTo"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/storage/impl/local/paginated/wal/OAtomicUnitStartRecord.java",
             "symbols": ["OAtomicUnitStartRecord", "isRollbackSupported", "serializedSize", "getId"]},
        ],
    },

    # ============ E-图遍历与分布式 ============
    {
        "feature_group": "E-图遍历与分布式",
        "feature": "graph-match-traversal",
        "title": "图模式匹配与广度优先遍历",
        "page_file": "e01-graph-match-traversal.md",
        "boundary": "负责把 MATCH 模式拆成边遍历并逐层推进 BFS 结果；不承担顶点持久化、索引构建与分布式提交。",
        "refs": [
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/executor/MatchEdgeTraverser.java",
             "symbols": ["MatchEdgeTraverser", "EdgeTraversal", "executeTraversal", "getEndpointAlias", "getStartingPointAlias", "depth", "path", "matchPath", "OMatchPathItem"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/executor/OMatchExecutionPlanner.java",
             "symbols": ["OMatchExecutionPlanner", "createExecutionPlan", "splitDisjointPatterns", "buildPatterns", "addPrefetchSteps", "PatternNode", "PatternEdge", "assignDefaultAliases"]},
            {"path": "core/src/main/java/com/orientechnologies/orient/core/sql/executor/BreadthFirstTraverseStep.java",
             "symbols": ["BreadthFirstTraverseStep", "fetchNextEntryPoints", "fetchNextResults", "addNextEntryPoints", "tryAddEntryPoint", "prettyPrint"]},
        ],
    },
    {
        "feature_group": "E-图遍历与分布式",
        "feature": "distributed-tx-quorum",
        "title": "分布式事务协调与法定人数",
        "page_file": "e02-distributed-tx-quorum.md",
        "boundary": "负责两阶段事务协调、请求响应匹配与写法定人数节点筛选；不负责本地页布局、WAL 编码与 SQL 计划生成。",
        "refs": [
            {"path": "distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedTxCoordinator.java",
             "symbols": ["ODistributedTxCoordinator", "LOCAL_RESULT_SUCCESS", "tryCommit", "sendPhase2Task", "createTxPhase1Task", "createTxPhase2Task", "ODistributedRequestId", "OTransactionIdPromise", "commit"]},
            {"path": "distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedDatabaseImpl.java",
             "symbols": ["ODistributedDatabaseImpl", "getLocalNodeName", "registerTxContext", "popTxContext", "getTxContext", "internalPocessRequest", "execute", "getActiveTxContexts"]},
            {"path": "distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODistributedMessageServiceImpl.java",
             "symbols": ["ODistributedMessageServiceImpl", "registerRequest", "responsesByRequestIds", "purgePendingMessages", "handleUnreachableNode", "getAverageResponseTime", "updateLatency"]},
            {"path": "distributed/src/main/java/com/orientechnologies/orient/server/distributed/impl/ODefaultDistributedStrategy.java",
             "symbols": ["ODefaultDistributedStrategy", "validateConfiguration", "getNodesConcurInQuorum", "QUORUM_LOCAL_DC", "QUORUM_TYPE"]},
        ],
    },
]
