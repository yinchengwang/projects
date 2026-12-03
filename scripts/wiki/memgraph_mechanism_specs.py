# -*- coding: utf-8 -*-
"""memgraph 机制清单（codeload tarball 源码快照）。

盘点：`.cache/repos/memgraph` 共 6984 文件；`src/` 下 C++ 源码约 21.5 万行，
其中 query/ 241 文件（约 9.6 万行）、storage/ 253 文件（约 6.7 万行）、
planner/ 159 文件、communication/ 61 文件、mage/ 432 文件。
源码统一位于 `src/`，--src-prefix 用单前缀 `src` 即可。

选页原则：只写能在头文件的声明、注释与分支里逐字核验的机制——
解析两阶段 SLL/LL、解释器与双 LRU 缓存、e-graph 重写/Pareto 代价抽取、
80 字节顶点布局与 delta 链、MVCC 可见性判定、ActiveIndices 不可变快照、
WAL 事务边界与复制流、Bolt 状态机与分块编解码、Kafka 消费包装。
"""
from __future__ import annotations

GROUP_ORDER = [
    "A-查询前端与执行",
    "B-优化与计划",
    "C-存储与事务",
    "D-持久化与索引",
    "E-协议与集成",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-查询前端与执行",
        "feature": "cypher-parser",
        "title": "openCypher 两阶段语法解析",
        "page_file": "a01-cypher-parser.md",
        "boundary": "负责把 openCypher 文本变成 ANTLR 语法树并生成可读语法错误；"
                    "不负责语义分析、不负责计划生成。",
        "refs": [
            {"path": "src/query/frontend/opencypher/parser.hpp",
             "symbols": ["Parser", "ParseSLL", "ParseLL", "FullContextPredictions", "BailErrorStrategy"]},
            {"path": "src/query/frontend/opencypher/parser.hpp",
             "symbols": ["FirstMessageErrorListener", "FullContextCounter"]},
        ],
    },
    {
        "feature_group": "A-查询前端与执行",
        "feature": "interpreter-cache",
        "title": "查询解释器与双层缓存",
        "page_file": "a02-interpreter-cache.md",
        "boundary": "负责编排解析、计划缓存、符号表与事务上下文；"
                    "不负责具体语法规则、不负责存储层可见性判定。",
        "refs": [
            {"path": "src/query/cypher_query_interpreter.hpp",
             "symbols": ["ParseQuery", "AstCache", "PlanCache_t", "PlanWrapper", "LogicalPlanResult"]},
            {"path": "src/query/interpreter.hpp",
             "symbols": ["Interpreter", "InterpreterContext", "QueryAllocator", "PreparedQuery"]},
        ],
    },
    {
        "feature_group": "B-优化与计划",
        "feature": "egraph-rewrite",
        "title": "e-graph 等价类与规则重写",
        "page_file": "b01-egraph-rewrite.md",
        "boundary": "负责把表达式与算子建成等价图并跑到重写不动点；"
                    "不负责物理代价估算、不负责最终抽取。",
        "refs": [
            {"path": "src/query/plan_v2/egraph/egraph.hpp",
             "symbols": ["egraph", "eclass", "MakeBind", "MakeNamedOutput", "MakeSubquery"]},
            {"path": "src/query/plan_v2/rewrite/rewrites.hpp",
             "symbols": ["ApplyInlineRewrite", "ApplyAllRewrites", "RewriteConfig", "RewriteResult"]},
        ],
    },
    {
        "feature_group": "B-优化与计划",
        "feature": "cost-extraction",
        "title": "Pareto 前沿代价抽取",
        "page_file": "b02-cost-extraction.md",
        "boundary": "负责给等价类打分并沿多维前沿抽取最低代价计划；"
                    "不负责生成等价类、不负责执行算子。",
        "refs": [
            {"path": "src/query/plan_v2/cost/cost_model.hpp",
             "symbols": ["CostFrontier", "CostCtx", "kDefaultListSize", "ExtractOutputOwnSyms"]},
            {"path": "src/query/plan_v2/cost/cost_model.cpp",
             "symbols": ["kArithmetic", "kUnwindPerRowOverhead", "kOnceLeaf"]},
        ],
    },
    {
        "feature_group": "C-存储与事务",
        "feature": "inmemory-layout",
        "title": "顶点边属性的内存布局",
        "page_file": "c01-inmemory-layout.md",
        "boundary": "负责顶点/边/属性在内存中的字段排布与指针打包；"
                    "不负责磁盘页格式、不负责可见性规则。",
        "refs": [
            {"path": "src/storage/v2/vertex.hpp",
             "symbols": ["Vertex", "EdgeTriple", "PointerPack", "kDeletedBit", "kNonSeqDeltasBit"]},
            {"path": "src/storage/v2/property_store.hpp",
             "symbols": ["PropertyStore", "PropertyId", "PropertyValue"]},
        ],
    },
    {
        "feature_group": "C-存储与事务",
        "feature": "mvcc-snapshot",
        "title": "MVCC 可见性与事务快照",
        "page_file": "c02-mvcc-snapshot.md",
        "boundary": "负责按隔离级别沿 delta 链判定可见性并阻止写冲突；"
                    "不负责索引维护、不负责 WAL 落盘。",
        "refs": [
            {"path": "src/storage/v2/mvcc.hpp",
             "symbols": ["ApplyDeltasForRead", "PrepareForWrite", "PrepareForNonSequentialWrite",
                         "WriteResult", "IsolationLevel"]},
            {"path": "src/storage/v2/transaction.hpp",
             "symbols": ["Transaction", "CommitCallbacks", "AbortCallbacks", "AsyncIndexHelper"]},
        ],
    },
    {
        "feature_group": "D-持久化与索引",
        "feature": "index-snapshot",
        "title": "索引快照与异步发布",
        "page_file": "d01-index-snapshot.md",
        "boundary": "负责 label/属性/文本/向量索引的创建、更新与事务后发布；"
                    "不负责图遍历算子、不负责 WAL 持久化。",
        "refs": [
            {"path": "src/storage/v2/indices/indices.hpp",
             "symbols": ["Indices", "UpdateOnAddLabel", "UpdateOnSetProperty", "MakeUpdater",
                         "RemoveObsoleteVertexEntries"]},
            {"path": "src/storage/v2/indices/text_index.hpp",
             "symbols": ["TextIndex", "TextIndexData", "TextIndexActiveIndices", "deferred_drop"]},
            {"path": "src/storage/v2/inmemory/label_property_index.hpp",
             "symbols": ["InMemoryLabelPropertyIndex", "CreateIndexOnePass", "PopulateIndex", "PublishIndex"]},
        ],
    },
    {
        "feature_group": "D-持久化与索引",
        "feature": "wal-replication",
        "title": "WAL 事务边界与复制流",
        "page_file": "d02-wal-replication.md",
        "boundary": "负责把 delta 按事务边界写入 WAL 并流式复制到副本；"
                    "不负责查询解析、不负责索引快照发布。",
        "refs": [
            {"path": "src/storage/v2/durability/wal.hpp",
             "symbols": ["WalFile", "WalDeltaData", "WalHeader", "WalSummary", "FinalizeWal",
                         "AppendTransactionStart"]},
            {"path": "src/storage/v2/replication/replication_client.hpp",
             "symbols": ["ReplicaStream", "ReplicationStorageClient", "ReplicaStreamExecutor"]},
        ],
    },
    {
        "feature_group": "E-协议与集成",
        "feature": "bolt-session",
        "title": "Bolt 会话状态机与分块编解码",
        "page_file": "e01-bolt-session.md",
        "boundary": "负责 Bolt 握手、鉴权与请求响应分块编解码；"
                    "不负责 Cypher 语义、不负责事务可见性。",
        "refs": [
            {"path": "src/communication/bolt/v1/session.hpp",
             "symbols": ["Session", "SessionException", "Execute_"]},
            {"path": "src/communication/bolt/v1/state.hpp", "symbols": ["State"]},
            {"path": "src/communication/bolt/v1/encoder/encoder.hpp",
             "symbols": ["Encoder", "MessageRecord", "MessageSuccess", "MessageFailure"]},
        ],
    },
    {
        "feature_group": "E-协议与集成",
        "feature": "kafka-streaming",
        "title": "Kafka 流消费与查询注册",
        "page_file": "e02-kafka-streaming.md",
        "boundary": "负责把 librdkafka 消息包装成安全视图并让 Cypher 查询消费流；"
                    "不负责图存储写入、不负责 Bolt 协议。",
        "refs": [
            {"path": "src/integrations/kafka/consumer.hpp",
             "symbols": ["Message", "Consumer", "ConsumerInfo", "ConsumerRebalanceCb"]},
            {"path": "src/query/stream/streams.hpp",
             "symbols": ["Streams", "StreamInfo", "StreamStatus", "CommonStreamInfo"]},
        ],
    },
]
