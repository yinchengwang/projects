# -*- coding: utf-8 -*-
"""Kùzu 机制清单。

盘点范围：`src/` 下 1639 个文件、约 14.3 万行。按顶层目录：
`include/` 49,272 行（801 文件）、`processor/` 19,221（183）、`storage/` 18,898（82）、
`function/` 16,387（175）、`common/` 13,018（90）、`binder/` 7,229（83）、
`planner/` 5,492（93）、`parser/` 2,798（36）、`main/` 2,226（18）、
`optimizer/` 1,962（16）、`c_api/` 1,831（11）、`catalog/` 1,752（16）、
`expression_evaluator/` 876（12）、`transaction/` 450（4）、`graph/` 433（6）。
另有 `extension/` 654 文件、`test/` 581 文件、`tools/python_api`/`nodejs_api` 共 75 文件。
扩展与测试目录不作为 refs 来源；Python/Node 绑定单独作为 E 组一篇。

Kùzu 是嵌入式属性图数据库，核心 C++ 代码在 `src/`，单一 `src` 前缀可覆盖全部机制。
五组各两篇：
A 解析绑定（ANTLR4 Cypher → Transformer → Binder → QueryGraph；标签裁剪）；
B 逻辑/物理计划与优化（DP 连接顺序、因子分解、规则式 Optimizer；PlanMapper/算子任务）；
C 列式存储（DiskArray/PIP + BufferManager 回收；NodeGroup/ColumnChunk/CSR + 压缩）；
D 事务恢复（Transaction/UndoBuffer/WAL/shadow/checkpoint；Catalog 版本链 + HashIndex 本地覆盖）；
E 函数、扩展与绑定（FunctionCollection/FunctionCatalogEntry + ExtensionManager；pybind11/N-API 绑定）。
所有符号已用词边界正则在对应文件逐一验证。
"""

GROUP_ORDER = [
    "A-解析与绑定",
    "B-计划与优化",
    "C-列式与图存储",
    "D-事务与恢复",
    "E-函数扩展与绑定",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-解析与绑定",
        "feature": "cypher-parser",
        "title": "Cypher 解析：ANTLR4 语法树到语句对象",
        "page_file": "a01-cypher-parser.md",
        "boundary": "负责把 Cypher 文本变成 ANTLR4 语法树并转成语句对象，附带错误监听与语法扩展；不负责名称解析与类型绑定。",
        "refs": [
            {"path": "src/parser/parser.cpp",
             "symbols": ["parseQuery", "KuzuCypherParser", "Transformer", "ParserErrorListener", "ParserErrorStrategy"]},
            {"path": "src/include/parser/antlr_parser/kuzu_cypher_parser.h",
             "symbols": ["KuzuCypherParser", "notifyQueryNotConcludeWithReturn"]},
            {"path": "src/include/parser/transformer.h",
             "symbols": ["Transformer", "transform", "registerTransformExtension"]},
        ],
    },
    {
        "feature_group": "A-解析与绑定",
        "feature": "binder-query-graph",
        "title": "Binder 与查询图：作用域、标签裁剪、位集表示",
        "page_file": "a02-binder-query-graph.md",
        "boundary": "负责名称解析、表达式绑定与把 MATCH 模式规范成查询图；不负责生成逻辑算子和连接顺序搜索。",
        "refs": [
            {"path": "src/include/binder/binder.h",
             "symbols": ["Binder", "bind", "bindMatchClause", "lastExpressionId"]},
            {"path": "src/include/binder/binder_scope.h",
             "symbols": ["BinderScope", "getExpression", "addExpression", "memorizedNodeNameToEntries"]},
            {"path": "src/include/binder/query/query_graph.h",
             "symbols": ["QueryGraph", "SubqueryGraph", "MAX_NUM_QUERY_VARIABLES", "QueryGraphCollection"]},
            {"path": "src/include/binder/query/query_graph_label_analyzer.h",
             "symbols": ["QueryGraphLabelAnalyzer", "pruneLabel"]},
        ],
    },
    {
        "feature_group": "B-计划与优化",
        "feature": "join-order-dp",
        "title": "因子分解感知的连接顺序动态规划",
        "page_file": "b01-join-order-dp.md",
        "boundary": "负责用位集子图做 DP 枚举、保留不同因子分解结构的多套子计划并估算代价；不负责执行算子、不负责谓词下推。",
        "refs": [
            {"path": "src/include/planner/subplans_table.h",
             "symbols": ["SubgraphPlans", "MAX_LEVEL_TO_PLAN_EXACTLY", "encodePlan", "MAX_NUM_PLANS"]},
            {"path": "src/include/planner/join_order/cardinality_estimator.h",
             "symbols": ["CardinalityEstimator", "estimateHashJoin", "getExtensionRate"]},
            {"path": "src/include/planner/join_order/cost_model.h",
             "symbols": ["CostModel", "computeExtendCost", "computeHashJoinCost"]},
            {"path": "src/include/planner/join_order/join_plan_solver.h",
             "symbols": ["JoinPlanSolver", "solve", "solveMultiwayJoinTreeNode"]},
        ],
    },
    {
        "feature_group": "B-计划与优化",
        "feature": "optimizer-rules",
        "title": "规则式优化器、过滤下推和因子分解重排",
        "page_file": "b02-optimizer-rules.md",
        "boundary": "负责按固定顺序把逻辑计划改写为可执行形态，包括去因子化、谓词/投影/LIMIT 下推与 SIP；不负责连接顺序枚举、不负责物理算子执行。",
        "refs": [
            {"path": "src/optimizer/optimizer.cpp",
             "symbols": ["Optimizer", "optimize", "HashJoinSIPOptimizer", "FilterPushDownOptimizer", "FactorizationRewriter", "CardinalityUpdater"]},
            {"path": "src/include/optimizer/filter_push_down_optimizer.h",
             "symbols": ["FilterPushDownOptimizer", "PredicateSet", "popNodePKEqualityComparison", "visitExtendReplace"]},
            {"path": "src/include/optimizer/acc_hash_join_optimizer.h",
             "symbols": ["HashJoinSIPOptimizer", "visitHashJoin", "visitIntersect"]},
        ],
    },
    {
        "feature_group": "C-列式与图存储",
        "feature": "disk-array-buffer",
        "title": "DiskArray 分页数组与缓冲池淘汰",
        "page_file": "c01-disk-array-buffer.md",
        "boundary": "负责把数组拆成头页/PIP/数组页，并在缓冲池中按状态二次机会淘汰；不负责列块编码、不负责关系语义。",
        "refs": [
            {"path": "src/include/storage/disk_array.h",
             "symbols": ["DiskArray", "DiskArrayHeader", "PIP", "NUM_PAGE_IDXS_PER_PIP", "PIPUpdates"]},
            {"path": "src/storage/disk_array.cpp",
             "symbols": ["PageStorageInfo", "getAPIdxAndOffsetInAP", "updateLastPageOnDisk"]},
            {"path": "src/include/storage/buffer_manager/buffer_manager.h",
             "symbols": ["BufferManager", "EvictionQueue", "EvictionCandidate", "BATCH_SIZE"]},
            {"path": "src/storage/buffer_manager/buffer_manager.cpp",
             "symbols": ["EvictionQueue", "verifySizeParams"]},
        ],
    },
    {
        "feature_group": "C-列式与图存储",
        "feature": "columnar-csr",
        "title": "列块压缩与 CSR 邻接存储",
        "page_file": "c02-columnar-csr.md",
        "boundary": "负责 NodeGroup/ColumnChunk 的列式压缩存储、CSR 邻接表的 offset/length 索引及区域 checkpoint；不负责页分配与缓冲池淘汰。",
        "refs": [
            {"path": "src/include/storage/table/node_table.h",
             "symbols": ["NodeTable", "NodeTableScanState"]},
            {"path": "src/include/storage/table/column_chunk.h",
             "symbols": ["ColumnChunk", "ChunkState", "genericRangeSegments"]},
            {"path": "src/include/storage/compression/compression.h",
             "symbols": ["CompressionType", "INTEGER_BITPACKING", "ALP"]},
            {"path": "src/include/storage/compression/float_compression.h",
             "symbols": ["FloatCompression", "EncodeException", "MAX_EXCEPTION_FACTOR"]},
            {"path": "src/include/storage/table/csr_node_group.h",
             "symbols": ["CSRNodeGroup", "NodeCSRIndex", "csr_list_t", "CSRIndex"]},
        ],
    },
    {
        "feature_group": "D-事务与恢复",
        "feature": "txn-wal-checkpoint",
        "title": "事务、撤销缓冲与 WAL 检查点",
        "page_file": "d01-txn-wal-checkpoint.md",
        "boundary": "负责事务时间戳、撤销记录、本地/共享 WAL 与影子页检查点；不负责索引查找和查询计划。",
        "refs": [
            {"path": "src/include/transaction/transaction.h",
             "symbols": ["Transaction", "START_TRANSACTION_ID", "shouldLogToWAL", "shouldAppendToUndoBuffer"]},
            {"path": "src/include/transaction/transaction_manager.h",
             "symbols": ["TransactionManager", "beginTransaction", "checkpointNoLock"]},
            {"path": "src/include/storage/undo_buffer.h",
             "symbols": ["UndoBuffer", "UndoRecordType", "createCatalogEntry", "commit"]},
            {"path": "src/include/storage/wal/local_wal.h",
             "symbols": ["LocalWAL", "logTableInsertion", "logCommit"]},
            {"path": "src/include/storage/wal/wal.h",
             "symbols": ["WAL", "logCommittedWAL", "logAndFlushCheckpoint"]},
            {"path": "src/include/storage/checkpointer.h",
             "symbols": ["Checkpointer", "writeCheckpoint", "logCheckpointAndApplyShadowPages"]},
        ],
    },
    {
        "feature_group": "D-事务与恢复",
        "feature": "catalog-hash-index",
        "title": "Catalog 版本链与主键哈希索引的本地覆盖",
        "page_file": "d02-catalog-hash-index.md",
        "boundary": "负责目录条目的事务可见版本链与主键索引的本地增删改覆盖；不负责 WAL 落盘格式与缓冲池淘汰。",
        "refs": [
            {"path": "src/include/catalog/catalog_set.h",
             "symbols": ["CatalogSet", "traverseVersionChainsForTransactionNoLock", "INTERNAL_CATALOG_SET_START_OID"]},
            {"path": "src/include/catalog/catalog.h",
             "symbols": ["Catalog", "createTableEntry", "getTableCatalogEntry"]},
            {"path": "src/include/storage/index/hash_index.h",
             "symbols": ["OnDiskHashIndex", "PERSISTENT_SLOT_CAPACITY", "lookupInPersistentIndex"]},
            {"path": "src/include/storage/index/hash_index_header.h",
             "symbols": ["HashIndexHeaderOnDisk", "nextSplitSlotId"]},
        ],
    },
    {
        "feature_group": "E-函数扩展与绑定",
        "feature": "function-extension",
        "title": "函数集合注册与扩展装载",
        "page_file": "e01-function-extension.md",
        "boundary": "负责函数集合的集中注册、目录函数条目和扩展装载/自动发现；不负责函数执行时的向量计算实现。",
        "refs": [
            {"path": "src/include/function/function_collection.h",
             "symbols": ["FunctionCollection", "get_function_set_fun", "getFunctions"]},
            {"path": "src/include/catalog/catalog_entry/function_catalog_entry.h",
             "symbols": ["FunctionCatalogEntry", "getFunctionSet"]},
            {"path": "src/include/extension/extension_manager.h",
             "symbols": ["ExtensionManager", "registerStorageExtension", "autoLoadLinkedExtensions", "lookupExtensionsByFunctionName"]},
            {"path": "src/include/extension/extension_loader.h",
             "symbols": ["ExtensionLoader", "loadDependency"]},
        ],
    },
    {
        "feature_group": "E-函数扩展与绑定",
        "feature": "python-node-bindings",
        "title": "Python 与 Node.js 原生绑定",
        "page_file": "e02-python-node-bindings.md",
        "boundary": "负责把 C++ Connection/Database/QueryResult 暴露给 Python 与 Node.js，维持同步/异步两条调用路径；不负责 Cypher 解析与存储实现。",
        "refs": [
            {"path": "tools/python_api/src_cpp/kuzu_binding.cpp",
             "symbols": ["PYBIND11_MODULE", "PyDatabase", "bind"]},
            {"path": "tools/nodejs_api/src_cpp/main.cpp",
             "symbols": ["NODE_API_MODULE", "InitAll", "NodeConnection"]},
            {"path": "src/include/main/connection.h",
             "symbols": ["Connection", "query", "setMaxNumThreadForExec"]},
        ],
    },
]
