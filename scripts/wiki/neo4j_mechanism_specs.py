# -*- coding: utf-8 -*-
"""neo4j 机制清单（Wiki 生产项目）。

盘点范围：默认分支 2026.10 的 codeload tarball，共 13738 文件，其中
9185 个 .java 与 3335 个 .scala。仅 community/ 顶层存在（该快照未包含
enterprise/ 与 causal-clustering），故 --src-prefix 选 community/ 单前缀。

10 条机制按 5 组 × 2 篇：Cypher 前端与计划、Bolt 协议与会话、记录存储与
页缓存、B+tree 索引与 token scan、事务锁与 WAL/checkpoint。所有符号均经
词边界正则 re.search(r"\\b"+re.escape(s)+r"\\b", text) 逐条验证。
"""

GROUP_ORDER = [
    "A-Cypher 前端与计划",
    "B-Bolt 协议与会话",
    "C-记录存储与页缓存",
    "D-索引与标签扫描",
    "E-事务锁与 WAL",
]

MECHANISM_SPECS = [
    # ============ A-Cypher 前端与计划 ============
    {
        "feature_group": "A-Cypher 前端与计划",
        "feature": "cypher-preparser",
        "title": "Cypher 预解析与 Unicode 转义替换",
        "page_file": "a01-cypher-preparser.md",
        "boundary": "负责在正式语法解析前把 Unicode 转义序列还原，并维护输入偏移表；不承担 AST 构造、语义检查与执行计划生成。",
        "refs": [
            {"path": "community/cypher/front-end/parser/preparser/src/main/java/org/neo4j/cypher/internal/preparser/PreparserCypherLexer.java",
             "symbols": ["PreparserCypherLexer", "CypherPreparserLexer", "fromString", "offsetTable", "UnicodeEscapeReplacementReader"]},
        ],
    },
    {
        "feature_group": "A-Cypher 前端与计划",
        "feature": "cypher-ast-semantic",
        "title": "Cypher 语法树到语义检查的编译链",
        "page_file": "a02-cypher-ast-semantic.md",
        "boundary": "负责把 ANTLR 解析产生的 AST 经语义检查与改写变成可规划的逻辑查询；不负责物理执行、存储访问与网络协议。",
        "refs": [
            {"path": "community/cypher/front-end/parser/common/parser-ast-common/src/main/java/org/neo4j/cypher/internal/parser/ast/AstParser.java",
             "symbols": ["AstParser", "statements", "singleStatement", "syntaxException"]},
            {"path": "community/cypher/front-end/parser/v25/parser/src/main/java/org/neo4j/cypher/internal/parser/v25/Cypher25Parser.java",
             "symbols": ["Cypher25Parser", "statement", "singleQuery", "match"]},
            {"path": "community/cypher/front-end/ast/src/main/scala/org/neo4j/cypher/internal/ast/semantics/SemanticCheck.scala",
             "symbols": ["SemanticCheck", "SemanticState", "SemanticError"]},
            {"path": "community/cypher/cypher-logical-plans/src/main/scala/org/neo4j/cypher/internal/logical/plans/LogicalPlan.scala",
             "symbols": ["LogicalPlan", "NodeByLabelScan", "AllNodesScan", "Apply"]},
            {"path": "community/cypher/cypher-planner/src/main/scala/org/neo4j/cypher/internal/compiler/planner/logical/LogicalPlanningContext.scala",
             "symbols": ["LogicalPlanningContext", "metrics", "semanticTable", "planContext"]},
        ],
    },

    # ============ B-Bolt 协议与会话 ============
    {
        "feature_group": "B-Bolt 协议与会话",
        "feature": "bolt-protocol-negotiation",
        "title": "Bolt 协议版本协商与处理器注册",
        "page_file": "b01-bolt-protocol-negotiation.md",
        "boundary": "负责把握手得到的协议版本映射到具体 BoltProtocol 实现；不负责字节编码、连接生命周期与事务执行。",
        "refs": [
            {"path": "community/bolt/src/main/java/org/neo4j/bolt/protocol/BoltProtocolRegistry.java",
             "symbols": ["BoltProtocolRegistry", "ProtocolVersion", "versionsAvailable", "getLatest"]},
            {"path": "community/bolt/src/main/java/org/neo4j/bolt/protocol/DefaultBoltProtocolRegistry.java",
             "symbols": ["DefaultBoltProtocolRegistry", "register", "builder"]},
            {"path": "community/bolt/src/main/java/org/neo4j/bolt/protocol/v43/BoltProtocolV43.java",
             "symbols": ["BoltProtocolV43", "VERSION", "getInstance", "features"]},
            {"path": "community/bolt/src/main/java/org/neo4j/bolt/protocol/common/connector/netty/SocketNettyConnector.java",
             "symbols": ["SocketNettyConnector", "channelType", "configureServer", "ConnectorOption"]},
        ],
    },
    {
        "feature_group": "B-Bolt 协议与会话",
        "feature": "bolt-packstream-framing",
        "title": "Bolt PackStream 编码与分块帧",
        "page_file": "b02-bolt-packstream-framing.md",
        "boundary": "负责把类型化值编码为 PackStream 字节并按 chunk 切成 Netty 帧；不承担消息语义、事务状态与鉴权。",
        "refs": [
            {"path": "community/bolt/src/main/java/org/neo4j/packstream/io/TypeMarker.java",
             "symbols": ["TypeMarker", "TINY_STRING", "INT16", "STRING8"]},
            {"path": "community/bolt/src/main/java/org/neo4j/packstream/io/PackstreamBuf.java",
             "symbols": ["PackstreamBuf", "writeInt", "readInt", "TypeMarker"]},
            {"path": "community/bolt/src/main/java/org/neo4j/packstream/codec/transport/ChunkFrameEncoder.java",
             "symbols": ["ChunkFrameEncoder", "MAX_CHUNK_LENGTH", "encode", "writeShort"]},
            {"path": "community/bolt/src/main/java/org/neo4j/packstream/signal/FrameSignal.java",
             "symbols": ["FrameSignal", "MESSAGE_END"]},
        ],
    },

    # ============ C-记录存储与页缓存 ============
    {
        "feature_group": "C-记录存储与页缓存",
        "feature": "record-store-layout",
        "title": "RecordStore 记录页布局与游标复用",
        "page_file": "c01-record-store-layout.md",
        "boundary": "负责把节点、关系、属性记录映射到定长页槽并通过游标读写；不负责事务可见性、索引维护与日志落盘。",
        "refs": [
            {"path": "community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/RecordStore.java",
             "symbols": ["RecordStore", "getRecordByCursor", "newRecord", "openPageCursorForReading"]},
            {"path": "community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/NodeStore.java",
             "symbols": ["NodeStore", "NodeRecord", "dynamicLabelStore", "readOwnerFromDynamicLabelsRecord"]},
            {"path": "community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/PropertyStore.java",
             "symbols": ["PropertyStore", "PropertyRecord", "PropertyBlock", "RecordPropertyCursor"]},
        ],
    },
    {
        "feature_group": "C-记录存储与页缓存",
        "feature": "page-cache-buffer",
        "title": "PageCache 与 PagedFile 缓冲池接口",
        "page_file": "c02-page-cache-buffer.md",
        "boundary": "负责文件页到内存帧的映射、固定与撤离，给上层提供 PageCursor 原语；不解释页内记录格式、不做事务与 WAL。",
        "refs": [
            {"path": "community/io/src/main/java/org/neo4j/io/pagecache/PageCache.java",
             "symbols": ["PageCache", "mapping", "PagedFile"]},
            {"path": "community/io/src/main/java/org/neo4j/io/pagecache/PagedFile.java",
             "symbols": ["PagedFile", "io", "PageCursor"]},
            {"path": "community/io/src/main/java/org/neo4j/io/pagecache/PageCursor.java",
             "symbols": ["PageCursor", "next", "getInt", "putInt"]},
        ],
    },

    # ============ D-索引与标签扫描 ============
    {
        "feature_group": "D-索引与标签扫描",
        "feature": "gbptree-index",
        "title": "GBPTree 与 crab latching 并发控制",
        "page_file": "d01-gbptree-index.md",
        "boundary": "负责 B+tree 的页内搜索、分裂合并与乐观/悲观锁闩协作；不负责 Cypher 语义与事务 ID 分配。",
        "refs": [
            {"path": "community/index/src/main/java/org/neo4j/index/internal/gbptree/GBPTree.java",
             "symbols": ["GBPTree", "MultiRootGBPTree", "seek", "writer"]},
            {"path": "community/index/src/main/java/org/neo4j/index/internal/gbptree/InternalTreeLogic.java",
             "symbols": ["InternalTreeLogic", "insert", "remove", "search"]},
            {"path": "community/index/src/main/java/org/neo4j/index/internal/gbptree/LatchCrabbingCoordination.java",
             "symbols": ["LatchCrabbingCoordination", "pessimistic", "acquireRead", "acquireWrite"]},
        ],
    },
    {
        "feature_group": "D-索引与标签扫描",
        "feature": "token-scan-store",
        "title": "Token 扫描存储的位图分桶",
        "page_file": "d02-token-scan-store.md",
        "boundary": "负责把标签/关系类型(token)到实体 ID 的映射压成 64 位位图桶；不承担属性索引的键值编码与查询优化。",
        "refs": [
            {"path": "community/kernel/src/main/java/org/neo4j/kernel/impl/index/schema/TokenScanKey.java",
             "symbols": ["TokenScanKey", "tokenId", "idRange", "TokenScanLayout"]},
            {"path": "community/kernel/src/main/java/org/neo4j/kernel/impl/index/schema/TokenScanValue.java",
             "symbols": ["TokenScanValue", "RANGE_SIZE", "TokenIndexValue", "set"]},
        ],
    },

    # ============ E-事务锁与 WAL ============
    {
        "feature_group": "E-事务锁与 WAL",
        "feature": "txstate-locks",
        "title": "TxState 事务本地状态与锁客户端",
        "page_file": "e01-txstate-locks.md",
        "boundary": "负责缓存事务内的实体/关系/属性增量并按资源粒度加锁；不负责日志刷盘、页缓存脏页与网络会话。",
        "refs": [
            {"path": "community/kernel/src/main/java/org/neo4j/kernel/impl/api/state/TxState.java",
             "symbols": ["TxState", "nodeState", "relationshipState", "TransactionState"]},
            {"path": "community/kernel-api/src/main/java/org/neo4j/internal/kernel/api/Locks.java",
             "symbols": ["Locks", "acquireExclusiveNodeLock", "acquireSharedLabelLock", "acquireSharedSchemaLock"]},
            {"path": "community/lock/src/main/java/org/neo4j/kernel/impl/locking/LockManager.java",
             "symbols": ["LockManager", "ResourceLocker", "leaseClient", "INVALID_TRANSACTION_ID"]},
        ],
    },
    {
        "feature_group": "E-事务锁与 WAL",
        "feature": "wal-checkpoint",
        "title": "WAL 日志写入与 checkpoint 触发",
        "page_file": "e02-wal-checkpoint.md",
        "boundary": "负责把事务表示追加到日志文件并在阈值满足时写检查点；不负责记录页布局、锁管理与查询编译。",
        "refs": [
            {"path": "community/wal/src/main/java/org/neo4j/wal/entry/LogEntry.java",
             "symbols": ["LogEntry"]},
            {"path": "community/wal/src/main/java/org/neo4j/wal/LogFile.java",
             "symbols": ["LogFile", "getTransactionLogWriter", "LogPosition", "LogWriter"]},
            {"path": "community/kernel/src/main/java/org/neo4j/wal/checkpoint/CheckPointer.java",
             "symbols": ["CheckPointer", "checkPointIfNeeded", "forceCheckPoint", "TriggerInfo"]},
        ],
    },
]
