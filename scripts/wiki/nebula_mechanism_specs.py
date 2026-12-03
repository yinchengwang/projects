# -*- coding: utf-8 -*-
"""nebula 机制清单（Wiki 生产项目）。

盘点范围：`.cache/repos/nebula` codeload tarball，共 2287 文件；`src/` 下 1771 文件，
其中 C++ 源文件（.cpp/.h/.cc/.c）约 1562 个、约 11.4 MB。主要分区：
graph/（632 文件，含 executor / planner / optimizer / session / validator）、
common/（425 文件，含 datatypes / meta / utils / thrift / plugin）、
meta/（232 文件）、storage/（228 文件，含 query / mutate / index / transaction / kv）、
kvstore/（91 文件，含 raftex / wal）、parser/（41 文件，bison/flex 生成的 GQL 语法）。

NebulaGraph 是 vesoft 维护的分布式图数据库，C++ 编写，采用存算分离架构：
graphd（查询层，无状态）→ storaged（存储层，Raft 副本 + RocksDB KV）→ metad（元数据与 schema）。
协议用 Thrift（src/interface/*.thrift），不是 gRPC；全文检索旁路到 Elasticsearch。

十个最可验证机制按五组组织：
A 查询入口与执行（GQL 解析、QueryInstance 执行与 session）、
B 计划与优化（注册式 planner、Group 式优化器）、
C 键编码与存储执行（NebulaKeyUtils 前缀键、storage processor 与行编码）、
D WAL 与复制（FileBasedWal、RaftPart 多副本）、
E 元数据与检索（metad schema、全文索引旁路 ES）。
"""

GROUP_ORDER = [
    "A-查询入口与执行",
    "B-计划与优化",
    "C-键编码与存储执行",
    "D-WAL 与复制",
    "E-元数据与检索",
]

MECHANISM_SPECS = [
    # ============ A-查询入口与执行 ============
    {
        "feature_group": "A-查询入口与执行",
        "feature": "gql-parser",
        "title": "nGQL 语法解析与语句树构造",
        "page_file": "a01-gql-parser.md",
        "boundary": "负责把 nGQL 查询文本切成 token、按语法规则归约成 Sentence 语句树；"
                    "不负责语义校验、不负责生成执行计划。",
        "refs": [
            {"path": "src/parser/GQLParser.h",
             "symbols": ["GQLParser", "parse", "Sentence", "GraphScanner"]},
            {"path": "src/parser/parser.yy",
             "symbols": ["GraphParser", "yylex", "checkExprDepth", "GoSentence"]},
        ],
    },
    {
        "feature_group": "A-查询入口与执行",
        "feature": "query-execution",
        "title": "查询引擎的实例执行与会话管理",
        "page_file": "a02-query-execution.md",
        "boundary": "负责从请求上下文构造 QueryContext、校验优化后驱动执行器并把结果回填响应；"
                    "不负责语法解析、不负责底层 KV 读写。",
        "refs": [
            {"path": "src/graph/service/QueryEngine.cpp",
             "symbols": ["QueryEngine", "execute", "PlannersRegister", "ServerBasedSchemaManager"]},
            {"path": "src/graph/service/QueryInstance.cpp",
             "symbols": ["QueryInstance", "execute", "validateAndOptimize", "findBestPlan"]},
            {"path": "src/graph/session/GraphSessionManager.cpp",
             "symbols": ["GraphSessionManager", "createSession", "findSession", "reclaimExpiredSessions"]},
            {"path": "src/interface/graph.thrift",
             "symbols": ["AuthResponse", "ExecutionResponse", "GraphService"]},
        ],
    },

    # ============ B-计划与优化 ============
    {
        "feature_group": "B-计划与优化",
        "feature": "planner-registry",
        "title": "语句到计划节点的注册式翻译",
        "page_file": "b01-planner-registry.md",
        "boundary": "负责按语句种类分派 planner，把语句树翻译成 PlanNode 算子 DAG；"
                    "不负责规则改写、不负责执行算子。",
        "refs": [
            {"path": "src/graph/planner/PlannersRegister.cpp",
             "symbols": ["PlannersRegister", "registerPlanners", "plannersMap", "registerSequential", "registerMatch"]},
            {"path": "src/graph/planner/SequentialPlanner.cpp",
             "symbols": ["SequentialPlanner", "match", "transform", "appendPlan"]},
            {"path": "src/graph/planner/match/MatchClausePlanner.cpp",
             "symbols": ["MatchClausePlanner", "transform", "connectPathPlan", "cartesianProduct", "innerJoin"]},
        ],
    },
    {
        "feature_group": "B-计划与优化",
        "feature": "optimizer-group",
        "title": "基于等价组的计划探索与成本选择",
        "page_file": "b02-optimizer-group.md",
        "boundary": "负责把计划树转成等价组、迭代应用规则并按成本选最低计划；"
                    "不负责生成初始计划、不负责执行。",
        "refs": [
            {"path": "src/graph/optimizer/Optimizer.cpp",
             "symbols": ["Optimizer", "findBestPlan", "doExploration", "checkPlanDepth", "convertToGroup"]},
            {"path": "src/graph/optimizer/OptGroup.cpp",
             "symbols": ["OptGroup", "explore", "makeGroupNode", "findMinCostGroupNode", "getCost"]},
            {"path": "src/graph/optimizer/OptRule.cpp",
             "symbols": ["OptRule", "DefaultRules", "QueryRules", "RuleSet", "checkDataFlow"]},
        ],
    },

    # ============ C-键编码与存储执行 ============
    {
        "feature_group": "C-键编码与存储执行",
        "feature": "key-encoding",
        "title": "点边与索引的 KV 键布局",
        "page_file": "c01-key-encoding.md",
        "boundary": "负责把图元素编码成带分区前缀的定长/变长 KV 键；"
                    "不负责值编码、不负责 WAL 与副本复制。",
        "refs": [
            {"path": "src/common/utils/NebulaKeyUtils.cpp",
             "symbols": ["NebulaKeyUtils", "tagKey", "edgeKey", "isValidVidLen", "firstKey", "lastKey"]},
            {"path": "src/common/utils/OperationKeyUtils.cpp",
             "symbols": ["OperationKeyUtils", "modifyOperationKey", "deleteOperationKey", "isModifyOperation", "getOperationKey"]},
            {"path": "src/common/utils/IndexKeyUtils.cpp",
             "symbols": ["IndexKeyUtils", "encodeValues"]},
        ],
    },
    {
        "feature_group": "C-键编码与存储执行",
        "feature": "storage-processor",
        "title": "存储侧图查询与写入处理器",
        "page_file": "c02-storage-processor.md",
        "boundary": "负责在 storaged 上执行邻边扫描与带索引写入等 processor；"
                    "不负责生成计划、不负责 metad 的 schema 定义。",
        "refs": [
            {"path": "src/storage/query/GetNeighborsProcessor.cpp",
             "symbols": ["GetNeighborsProcessor", "process", "doProcess", "buildPlan", "buildTagContext", "buildEdgeContext"]},
            {"path": "src/storage/mutate/AddEdgesProcessor.cpp",
             "symbols": ["AddEdgesProcessor", "process", "doProcessWithIndex", "edgeIndexKeys", "deleteDupEdge", "indexVal"]},
            {"path": "src/storage/BaseProcessor.h",
             "symbols": ["BaseProcessor", "doPut", "doRemove", "pushResultCode", "onFinished"]},
            {"path": "src/interface/storage.thrift",
             "symbols": ["GetNeighborsRequest", "AddEdgesRequest", "ExecResponse"]},
            {"path": "src/codec/RowWriterV2.cpp",
             "symbols": ["RowWriterV2", "write", "finish", "setNullBit"]},
        ],
    },

    # ============ D-WAL 与复制 ============
    {
        "feature_group": "D-WAL 与复制",
        "feature": "wal",
        "title": "分片级文件 WAL 与日志回放",
        "page_file": "d01-wal.md",
        "boundary": "负责每个分区的日志文件滚动、追加与回滚；"
                    "不负责 Raft 选主、不负责 RocksDB 的落盘格式。",
        "refs": [
            {"path": "src/kvstore/wal/FileBasedWal.cpp",
             "symbols": ["FileBasedWal", "getWal", "appendLog", "appendLogs", "rollbackToLog", "cleanWAL"]},
            {"path": "src/kvstore/wal/Wal.h",
             "symbols": ["Wal", "firstLogId", "lastLogId", "lastLogTerm", "getLogTerm", "appendLog"]},
        ],
    },
    {
        "feature_group": "D-WAL 与复制",
        "feature": "raft-replication",
        "title": "Raft 副本组与日志复制",
        "page_file": "d02-raft-replication.md",
        "boundary": "负责分区成员管理、Leader 选举与 AppendLog 复制；"
                    "不负责图语义解析、不负责 RocksDB 的 compaction。",
        "refs": [
            {"path": "src/kvstore/raftex/RaftPart.cpp",
             "symbols": ["RaftPart", "appendLogAsync", "appendLogsInternal", "processAppendLogResponses", "needToStartElection", "leaderElection", "updateQuorum"]},
            {"path": "src/kvstore/raftex/Host.cpp",
             "symbols": ["Host", "canAppendLog", "sendAppendLogRequest", "askForVote", "sendHeartbeatRequest"]},
            {"path": "src/kvstore/Part.cpp",
             "symbols": ["Part", "asyncAppendBatch", "asyncMultiPut", "commitLogs", "onElected"]},
            {"path": "src/interface/raftex.thrift",
             "symbols": ["AppendLogRequest", "AppendLogResponse", "AskForVoteRequest", "HeartbeatRequest"]},
        ],
    },

    # ============ E-元数据与检索 ============
    {
        "feature_group": "E-元数据与检索",
        "feature": "meta-schema",
        "title": "元服务中的空间与 Schema 管理",
        "page_file": "e01-meta-schema.md",
        "boundary": "负责在 metad 上注册 space/tag/edge/index 与用户并下发 schema；"
                    "不负责图数据读写、不负责查询计划生成。",
        "refs": [
            {"path": "src/meta/MetaServiceHandler.cpp",
             "symbols": ["MetaServiceHandler", "future_createSpace", "future_createTag", "future_createEdge", "future_createUser", "future_heartBeat"]},
            {"path": "src/common/meta/SchemaManager.h",
             "symbols": ["SchemaManager", "getTagSchema", "getSpaceVidLen", "getPartsNum", "NebulaSchemaProvider"]},
            {"path": "src/common/meta/NebulaSchemaProvider.cpp",
             "symbols": ["NebulaSchemaProvider", "getNumFields", "getFieldName", "getFieldType", "getTTLInfo"]},
            {"path": "src/common/utils/MetaKeyUtils.h",
             "symbols": ["MetaKeyUtils", "kDefaultPartId", "kDefaultSpaceId", "EntryType"]},
        ],
    },
    {
        "feature_group": "E-元数据与检索",
        "feature": "fulltext-index",
        "title": "全文索引的 Elasticsearch 旁路",
        "page_file": "e02-fulltext-index.md",
        "boundary": "负责把文本谓词路由到 Elasticsearch 并把命中 VID 回填图查询；"
                    "不负责普通属性索引、不负责 Raft 日志复制。",
        "refs": [
            {"path": "src/graph/executor/query/FulltextIndexScanExecutor.cpp",
             "symbols": ["FulltextIndexScanExecutor", "execute", "getESAdapter", "accessFulltextIndex", "ESQueryResult"]},
            {"path": "src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp",
             "symbols": ["ESAdapter", "ESQueryResult", "ESBulk", "createIndex"]},
            {"path": "src/storage/index/LookupProcessor.cpp",
             "symbols": ["LookupProcessor", "process", "doProcess", "buildPlan", "printPlan"]},
        ],
    },
]
