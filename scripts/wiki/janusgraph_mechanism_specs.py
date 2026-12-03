# -*- coding: utf-8 -*-
"""JanusGraph 机制清单（T2 graph · 分布式图数据库）。

盘点：`.cache/repos/janusgraph` 共 1974 文件、约 27.84 万行；`janusgraph-core` 772 文件
（10.09 万行）为核心，`janusgraph-cql` 129、`janusgraph-es` 90、`janusgraph-lucene` 16、
`janusgraph-inmemory` 54、`janusgraph-berkeleyje` 33 为可插拔后端与索引实现。
`--src-prefix` = janusgraph-core,janusgraph-es,janusgraph-lucene,janusgraph-cql。

JanusGraph 的本质是「把图语义编译到宽列存储上的一层协议」：Gremlin 遍历被优化规则折叠成
后端查询；图被拆成以顶点 ID 为行键的邻接条目（adjacency list / edge cut）；一致性完全靠
consistent-key 协议（写一列→等待→读回判定谁先）在 KCVS 之上实现，而不是靠后端 MVCC。
"""

GROUP_ORDER = [
    "A-后端抽象与存储布局",
    "B-事务锁与标识分配",
    "C-图布局与模式定义",
    "D-查询执行与索引选择",
    "E-顶点中心索引与缓存指标",
]

MECHANISM_SPECS = [
    # ============ A-后端抽象与存储布局 ============
    {
        "feature_group": "A-后端抽象与存储布局",
        "feature": "backend-orchestration",
        "title": "Backend 对多后端的编排与能力探测",
        "page_file": "a01-backend-orchestration.md",
        "boundary": "负责把存储、索引、锁、日志、ID 分配装配成一台图数据库，并抽象后端能力；"
                    "不负责具体后端如何落盘、不负责图语义。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/Backend.java",
             "symbols": ["Backend", "EDGESTORE_NAME", "INDEXSTORE_NAME", "LOCK_STORE_SUFFIX",
                         "METRICS_STOREMANAGER_NAME", "METRICS_INDEX_PROVIDER_NAME"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/StoreFeatures.java",
             "symbols": ["StoreFeatures", "hasTxIsolation", "hasLocking", "hasMultiQuery",
                         "isKeyOrdered", "getScanKeyOrder", "hasTimestamps"]},
        ],
    },
    {
        "feature_group": "A-后端抽象与存储布局",
        "feature": "kcvs-contract",
        "title": "键值列存储的切片读取与锁校验写入契约",
        "page_file": "a02-kcvs-contract.md",
        "boundary": "负责定义「按行键取列切片、按列区间断言写入」的最小后端契约及 CQL 实现；"
                    "不负责图数据如何映射到行列、不负责事务语义。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/KeyColumnValueStore.java",
             "symbols": ["KeyColumnValueStore", "getSlice", "mutate", "acquireLock", "getMultiSlices"]},
            {"path": "janusgraph-cql/src/main/java/org/janusgraph/diskstorage/cql/CQLKeyColumnValueStore.java",
             "symbols": ["CQLKeyColumnValueStore", "mutate", "getSlice"]},
        ],
    },

    # ============ B-事务锁与标识分配 ============
    {
        "feature_group": "B-事务锁与标识分配",
        "feature": "transaction-tx",
        "title": "事务对象里的新增关系与分层提交",
        "page_file": "b01-transaction-tx.md",
        "boundary": "负责在图事务中暂存新增/删除的关系、读己之写、并把存储事务与索引事务分层提交；"
                    "不负责底层锁协议、不负责索引如何编码。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/StandardJanusGraphTx.java",
             "symbols": ["StandardJanusGraphTx", "addVertex", "addEdge", "makePropertyKey", "getVertices"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/BackendTransaction.java",
             "symbols": ["BackendTransaction", "getStoreTransaction", "commitIndexes", "rollback"]},
        ],
    },
    {
        "feature_group": "B-事务锁与标识分配",
        "feature": "consistent-key-protocol",
        "title": "写—等待—读回的一致键锁与 ID 申请",
        "page_file": "b02-consistent-key-protocol.md",
        "boundary": "负责在只提供行级一致性的 KCVS 上实现跨进程锁和唯一 ID 块分配；"
                    "不负责后端自身的隔离级别、不负责 ID 位的图语义解析。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/locking/consistentkey/ConsistentKeyLocker.java",
             "symbols": ["ConsistentKeyLocker", "lockWait", "lockRetryCount", "AbstractLocker"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/idmanagement/ConsistentKeyIDAuthority.java",
             "symbols": ["ConsistentKeyIDAuthority", "blockClaimLocks", "partitionBitWidth", "rollbackWaitTime"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/idmanagement/IDManager.java",
             "symbols": ["IDManager", "getPartitionId", "getVertexID", "getSchemaId"]},
        ],
    },

    # ============ C-图布局与模式定义 ============
    {
        "feature_group": "C-图布局与模式定义",
        "feature": "adjacency-layout",
        "title": "邻接条目与边切割的字节布局",
        "page_file": "c01-adjacency-layout.md",
        "boundary": "负责把顶点/边/属性编码成以顶点 ID 为行键的列条目，实现边切割与 sort key；"
                    "不负责后端存储、不负责查询条件求值。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/database/EdgeSerializer.java",
             "symbols": ["EdgeSerializer", "readRelation", "parseRelation", "DEFAULT_COLUMN_CAPACITY"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/IDHandler.java",
             "symbols": ["IDHandler", "DirectionID", "RelationTypeParse", "readRelationType"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/VariableLong.java",
             "symbols": ["VariableLong", "writePositive", "readPositive", "readPositiveBackward"]},
        ],
    },
    {
        "feature_group": "C-图布局与模式定义",
        "feature": "schema-property-key",
        "title": "属性键的模式约束与缓存",
        "page_file": "c02-schema-property-key.md",
        "boundary": "负责在 makePropertyKey 时校验数据类型、基数与 sort key，并缓存类型元数据；"
                    "不负责属性值的磁盘字节编码、不负责索引选取。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/types/StandardPropertyKeyMaker.java",
             "symbols": ["StandardPropertyKeyMaker", "dataType", "cardinality", "sortKey", "make"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/database/cache/SchemaCache.java",
             "symbols": ["SchemaCache"]},
        ],
    },

    # ============ D-查询执行与索引选择 ============
    {
        "feature_group": "D-查询执行与索引选择",
        "feature": "gremlin-query-fold",
        "title": "Gremlin 步骤折叠与图中心查询执行",
        "page_file": "d01-gremlin-query-fold.md",
        "boundary": "负责把 TinkerPop 的 GraphStep/HasStep 折叠成 JanusGraphStep 并编译成后端查询，"
                    "再归并执行结果；不负责后端如何返回切片、不负责选哪个索引。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/strategy/JanusGraphStepStrategy.java",
             "symbols": ["JanusGraphStepStrategy", "GraphStep", "foldInIds", "foldInHasContainer"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/step/JanusGraphStep.java",
             "symbols": ["JanusGraphStep", "buildGraphCentricQuery", "executeGraphCentricQuery"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/query/QueryProcessor.java",
             "symbols": ["QueryProcessor", "ResultMergeSortIterator", "MAX_SORT_ITERATION"]},
        ],
    },
    {
        "feature_group": "D-查询执行与索引选择",
        "feature": "index-selection-mixed",
        "title": "复合索引与混合索引的选择和写入",
        "page_file": "d02-index-selection-mixed.md",
        "boundary": "负责在候选索引中选出覆盖条件的组合、把索引变更序列化并分发给 ES/Lucene；"
                    "不负责顶点邻接读取、不负责后端事务提交。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/query/index/ThresholdBasedIndexSelectionStrategy.java",
             "symbols": ["ThresholdBasedIndexSelectionStrategy", "INDEX_SELECT_BRUTE_FORCE_THRESHOLD",
                         "BruteForceIndexSelectionStrategy", "ApproximateIndexSelectionStrategy"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/database/IndexSerializer.java",
             "symbols": ["IndexSerializer", "getCompositeIndexUpdate", "getMixedIndexUpdate"]},
            {"path": "janusgraph-es/src/main/java/org/janusgraph/diskstorage/es/ElasticSearchIndex.java",
             "symbols": ["ElasticSearchIndex", "ELASTICSEARCH_NS", "STRING_MAPPING_SUFFIX"]},
            {"path": "janusgraph-lucene/src/main/java/org/janusgraph/diskstorage/lucene/LuceneIndex.java",
             "symbols": ["LuceneIndex", "IndexWriter", "IndexSearcher"]},
        ],
    },

    # ============ E-顶点中心索引与缓存指标 ============
    {
        "feature_group": "E-顶点中心索引与缓存指标",
        "feature": "vertex-centric-index",
        "title": "顶点中心索引的排序键与切片构造",
        "page_file": "e01-vertex-centric-index.md",
        "boundary": "负责把顶点的边/属性查询按 sort key 收窄成少量列切片，并在多代表顶点上合并；"
                    "不负责全局图查询、不负责邻接条目的字节编码。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/BasicVertexCentricQueryBuilder.java",
             "symbols": ["BasicVertexCentricQueryBuilder", "constructSliceQueries", "getExtendedSortKey"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/VertexCentricQueryBuilder.java",
             "symbols": ["VertexCentricQueryBuilder", "execute", "allPropertiesQuery"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/relations/RelationComparator.java",
             "symbols": ["RelationComparator"]},
        ],
    },
    {
        "feature_group": "E-顶点中心索引与缓存指标",
        "feature": "cache-metrics",
        "title": "多级缓存与查询计量",
        "page_file": "e02-cache-metrics.md",
        "boundary": "负责顶点、子查询结果与 KCVS 行的缓存失效，以及把后端调用包装成指标；"
                    "不负责缓存的对象语义、不负责查询计划生成。",
        "refs": [
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/vertexcache/CaffeineVertexCache.java",
             "symbols": ["CaffeineVertexCache", "volatileVertices", "RemovalCause"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/cache/ExpirationKCVSCache.java",
             "symbols": ["ExpirationKCVSCache", "getExpirationTime", "clearExpiredCache"]},
            {"path": "janusgraph-core/src/main/java/org/janusgraph/graphdb/query/MetricsQueryExecutor.java",
             "symbols": ["MetricsQueryExecutor", "runWithMetrics"]},
        ],
    },
]
