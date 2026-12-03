# -*- coding: utf-8 -*-
"""ArangoDB 机制清单：5 组 x 2 篇，refs 符号均经词边界正则验证。"""

GROUP_ORDER = [
    'A-AQL解析与执行',
    'B-文档与索引',
    'C-图遍历',
    'D-事务与WAL',
    'E-集群与扩展',
]

MECHANISM_SPECS = [
    {
        "feature_group": 'A-AQL解析与执行',
        "feature": 'aql-parse-plan',
        "title": 'AQL 语法树到执行计划',
        "page_file": 'a01-aql-parse-plan.md',
        "boundary": 'Parser/Ast 语法树与 ExecutionPlan 节点树构建；不含优化规则细节与执行器调度',
        "refs": [
            {"path": 'arangod/Aql/Parser/Parser.cpp', "symbols": ['Parser', 'parseWithDetails', 'configureWriteQuery']},
            {"path": 'arangod/Aql/ExecutionPlan.cpp', "symbols": ['instantiateFromAst', 'fromNode']},
            {"path": 'arangod/Aql/Ast.cpp', "symbols": ['createNodeFunctionCall', 'addWriteCollection']},
        ],
    },
    {
        "feature_group": 'A-AQL解析与执行',
        "feature": 'aql-execution-pipeline',
        "title": 'AQL 执行引擎与拉式块流水线',
        "page_file": 'a02-aql-execution-pipeline.md',
        "boundary": 'ExecutionEngine 实例化、ExecutionBlockImpl 拉式执行、AqlItemBlock 寄存器块；不含解析与优化',
        "refs": [
            {"path": 'arangod/Aql/ExecutionEngine.cpp', "symbols": ['ExecutionEngine', 'instantiateFromPlan', 'createBlocks']},
            {"path": 'arangod/Aql/ExecutionBlockImpl.h', "symbols": ['ExecutionBlockImpl']},
            {"path": 'arangod/Aql/AqlItemBlock.cpp', "symbols": ['AqlItemBlock']},
        ],
    },
    {
        "feature_group": 'B-文档与索引',
        "feature": 'rocksdb-collection',
        "title": 'RocksDB 文档集合与列族映射',
        "page_file": 'b01-rocksdb-collection.md',
        "boundary": 'RocksDBCollection 文档读写与 ColumnFamilyManager 列族分离；不含二级索引键编码细节',
        "refs": [
            {"path": 'arangod/RocksDBEngine/RocksDBCollection.cpp', "symbols": ['RocksDBCollection', 'insertDocument', 'lookupDocumentVPack']},
            {"path": 'arangod/RocksDBEngine/RocksDBColumnFamilyManager.cpp', "symbols": ['RocksDBColumnFamilyManager', 'get']},
        ],
    },
    {
        "feature_group": 'B-文档与索引',
        "feature": 'edge-index',
        "title": '边索引与邻接查询缓存',
        "page_file": 'b02-edge-index.md',
        "boundary": 'RocksDBEdgeIndex 的 _from/_to 邻接索引、边缓存与 LZ4 压缩；不含图遍历算法层',
        "refs": [
            {"path": 'arangod/RocksDBEngine/RocksDBEdgeIndex.cpp', "symbols": ['RocksDBEdgeIndex', 'tryCompress']},
            {"path": 'arangod/RocksDBEngine/RocksDBEdgeIndex.h', "symbols": ['RocksDBEdgeIndexLookupIterator']},
            {"path": 'arangod/Indexes/EdgeIndexDefinition.cpp', "symbols": ['EdgeIndexDefinition']},
        ],
    },
    {
        "feature_group": 'C-图遍历',
        "feature": 'graph-traversal',
        "title": '图遍历双向枚举器与路径校验',
        "page_file": 'c01-graph-traversal.md',
        "boundary": 'TwoSidedEnumerator、PathValidator、TraverserOptions 的遍历与路径状态机；不含边索引存储层',
        "refs": [
            {"path": 'arangod/Graph/Enumerators/TwoSidedEnumerator.cpp', "symbols": ['TwoSidedEnumerator']},
            {"path": 'arangod/Graph/PathManagement/PathValidator.cpp', "symbols": ['PathValidator']},
            {"path": 'arangod/Graph/TraverserOptions.cpp', "symbols": ['TraverserOptions']},
        ],
    },
    {
        "feature_group": 'C-图遍历',
        "feature": 'graph-queues',
        "title": '图遍历队列族与权重堆',
        "page_file": 'c02-graph-queues.md',
        "boundary": 'FifoQueue/LifoQueue/WeightedQueue 及 Cursor 变体的内存记账与弹出策略；不含枚举器主体',
        "refs": [
            {"path": 'arangod/Graph/Queues/WeightedQueue.h', "symbols": ['WeightedQueue', 'RequiresWeight']},
            {"path": 'arangod/Graph/Queues/FifoQueue.h', "symbols": ['FifoQueue']},
            {"path": 'arangod/Graph/Queues/LifoQueue.h', "symbols": ['LifoQueue']},
        ],
    },
    {
        "feature_group": 'D-事务与WAL',
        "feature": 'rocksdb-transaction',
        "title": 'RocksDB 事务状态与提交回滚',
        "page_file": 'd01-rocksdb-transaction.md',
        "boundary": 'RocksDBTransactionState 的 begin/commit/abort 与缓存事务绑定；不含 WAL 回放与复制日志',
        "refs": [
            {"path": 'arangod/RocksDBEngine/RocksDBTransactionState.cpp', "symbols": ['RocksDBTransactionState', 'beginTransaction', 'commitTransaction', 'abortTransaction']},
            {"path": 'arangod/StorageEngine/TransactionState.cpp', "symbols": ['TransactionState', 'useCollections']},
        ],
    },
    {
        "feature_group": 'D-事务与WAL',
        "feature": 'wal-tail-recovery',
        "title": 'WAL 尾部读取与恢复重放',
        "page_file": 'd02-wal-tail-recovery.md',
        "boundary": 'RocksDBWalAccess::tail 的 WAL 分片扫描与 RocksDBBuilderIndex 恢复重放；不含事务提交路径',
        "refs": [
            {"path": 'arangod/RocksDBEngine/RocksDBWalAccess.cpp', "symbols": ['RocksDBWalAccess', 'tail', 'tickRange']},
            {"path": 'arangod/RocksDBEngine/RocksDBRecoveryManager.cpp', "symbols": ['RocksDBRecoveryManager']},
            {"path": 'arangod/RocksDBEngine/RocksDBBuilderIndex.cpp', "symbols": ['ReplayHandler']},
        ],
    },
    {
        "feature_group": 'E-集群与扩展',
        "feature": 'agency-raft',
        "title": 'Agency RAFT 日志与提交',
        "page_file": 'e01-agency-raft.md',
        "boundary": 'Agent 的 AppendEntriesRPC、State 日志与 Store 状态机；不含 Replication2 复制日志实现',
        "refs": [
            {"path": 'arangod/Agency/Agent.cpp', "symbols": ['Agent', 'recvAppendEntriesRPC', 'sendAppendEntriesRPC']},
            {"path": 'arangod/Agency/State.cpp', "symbols": ['logLeaderSingle', 'buildAppendEntriesPayload']},
            {"path": 'arangod/Agency/Store.cpp', "symbols": ['Store']},
        ],
    },
    {
        "feature_group": 'E-集群与扩展',
        "feature": 'replication2-log',
        "title": 'Replication2 复制日志与提交索引',
        "page_file": 'e02-replication2-log.md',
        "boundary": 'AppendEntriesManager、calculateCommitIndex 与 DocumentFollowerState 的状态机应用；不含 Agency RAFT',
        "refs": [
            {"path": 'arangod/Replication2/ReplicatedLog/Components/AppendEntriesManager.cpp', "symbols": ['AppendEntriesManager', 'appendEntries']},
            {"path": 'arangod/Replication2/ReplicatedLog/Algorithms.cpp', "symbols": ['calculateCommitIndex', 'ParticipantState']},
            {"path": 'arangod/Replication2/StateMachines/Document/DocumentFollowerState.cpp', "symbols": ['DocumentFollowerState']},
        ],
    },
]
