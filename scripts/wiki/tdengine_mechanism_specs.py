# -*- coding: utf-8 -*-
"""TDengine 机制清单（时序数据库，C）。

盘点范围：`.cache/repos/tdengine`（codeload tarball，9710 个文件）。
C/H 源码 1645 个文件、约 143.3 万行。体量分布（按行）：
`source/libs` 61.4 万（executor 13.6 万、new-stream 8.4 万、parser 8.1 万、
planner 6.5 万、nodes 5.2 万、function 3.6 万、catalog 2.5 万、wal 与 tdb 在千行级
但被 vnode 直接依赖）、`source/dnode` 25.6 万（vnode 11.5 万、mnode 11.0 万）、
`source/common` 8.2 万、`source/client` 7.0 万、`source/util` 3.4 万。

TDengine 3.0 是「mnode 管元数据、vnode 管数据分片」的两级架构。本目录的 10 篇机制页
按五条主线切分：

1. **节点与分片**：`SVnode` 是一个 vgroup 在某台 dnode 上的运行时实例，靠
   `vnodeOpen`/`vnodeCreate` 装配 buffer pool、meta、tsdb、wal 四层；
   `mndAllocVgroup` 按 dnode 负载与 hash 区间给库切分 vgroup。
2. **写入与持久化**：`SMemTable` 用「哈希桶 + 跳表」存表数据，`STsdb` 把内存表
   与不可变文件集（`STFileSet`）拼成一个可读视图；`SWal` 用「.log + .idx + .txn」
   三件套做预写日志，`vnodeCommitImpl` 串起 meta/tsdb/缓存/快照四步。
3. **查询**：lemon 生成的 `sql.y` 语法器 + `parAstCreater`/`parTranslater` 出
   `SQuery` AST；`planner` 做逻辑计划、`scanPathOptimize` 等改写、物理计划，
   `executor` 用算子树流式拉取 `SSDataBlock`。
4. **超级表与缓存**：子表标签写进 `STagIdxKey` 索引；`tsdbCache` 按 uid/colId
   维护 `LFLAG_LAST`/`LFLAG_LAST_ROW` 两套 last 值，`cachescanoperator` 直读。
5. **订阅与整理**：`tq` 从 WAL 派生消费数据、`new-stream` 在 vnode 内跑流任务并落
   checkpoint；`tsdbMerge` 在 L0 的 STT 文件数超阈值时合并成数据文件。

源码锚点：`.cache/repos/tdengine`，`--src-prefix` 为
`source/dnode,source/libs`。
"""

GROUP_ORDER = [
    "A-节点与分片",
    "B-存储与持久化",
    "C-查询",
    "D-超级表与缓存",
    "E-订阅与整理",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-节点与分片",
        "feature": "vnode-lifecycle",
        "title": "vnode 生命周期与目录装配",
        "page_file": "a01-vnode-lifecycle.md",
        "boundary": "负责把一个 vgroup 在某台 dnode 上的磁盘目录装配成可读写的 SVnode 实例；不负责决定数据落在哪个 vgroup、不负责文件格式与提交语义。",
        "refs": [
            {"path": "source/dnode/vnode/src/vnd/vnodeOpen.c",
             "symbols": ["vnodeOpen", "vnodeCreate", "vnodeStart", "vnodeGetPrimaryDir"]},
            {"path": "source/dnode/vnode/src/vnd/vnodeCfg.c",
             "symbols": ["vnodeCfgDefault", "vnodeCheckCfg", "vnodeValidateTableHash"]},
            {"path": "source/dnode/vnode/src/vnd/vnodeBufPool.c",
             "symbols": ["vnodeOpenBufPool", "vnodeBufPoolRef", "vnodeBufPoolUnRef"]},
            {"path": "source/dnode/vnode/src/vnd/vnodeTxn.c",
             "symbols": ["vnodeTxnInit", "vnodeTxnRebuildFromMeta", "vnodeTxnCheckConflict"]},
            {"path": "source/dnode/mnode/impl/src/mndVgroup.c",
             "symbols": ["mndAllocVgroup", "mndGetAvailableDnode", "mndBuildCreateVnodeReq"]},
            {"path": "source/dnode/mnode/impl/src/mndDb.c",
             "symbols": ["mndCreateDb", "mndSetCreateDbRedoLogs"]},
        ],
    },
    {
        "feature_group": "A-节点与分片",
        "feature": "mnode-transaction",
        "title": "mnode 元数据事务与 sdb 落盘",
        "page_file": "a02-mnode-transaction.md",
        "boundary": "负责把一条 DDL 拆成可重放/可回滚的多阶段事务并写进 mnode 的 sdb；不负责 vnode 内部的数据提交、不负责查询执行。",
        "refs": [
            {"path": "source/dnode/mnode/impl/src/mndTrans.c",
             "symbols": ["mndTransAppendAction", "mndTransExecuteRedoLogs",
                         "mndTransExecuteUndoLogs", "mndTransPerformCommitStage"]},
            {"path": "source/dnode/mnode/impl/inc/mndDef.h",
             "symbols": ["ETrnStage", "TRN_STAGE_PREPARE", "TRN_STAGE_COMMIT_ACTION"]},
            {"path": "source/dnode/mnode/sdb/src/sdb.c",
             "symbols": ["sdbInit", "sdbSetApplyInfo", "sdbGetCommitInfo"]},
            {"path": "source/dnode/mnode/impl/src/mndVgroup.c",
             "symbols": ["mndProcessBalanceVgroupMsg", "mndGetVgroupEpset", "mndReleaseVgroup"]},
            {"path": "source/dnode/mnode/impl/src/mndCluster.c",
             "symbols": ["mndCreateDefaultCluster", "mndGetClusterUpTime", "mndRestoreClusterId"]},
        ],
    },
    {
        "feature_group": "B-存储与持久化",
        "feature": "tsdb-memfile",
        "title": "TSDB 内存表与文件集",
        "page_file": "b01-tsdb-memfile.md",
        "boundary": "负责一个 vnode 内的数据组织：内存表接收写入、文件集保存已落盘数据、两者拼成读视图；不负责 WAL 顺序号、不负责跨副本一致性。",
        "refs": [
            {"path": "source/dnode/vnode/src/tsdb/tsdbMemTable.c",
             "symbols": ["tsdbMemTableCreate", "tsdbGetOrCreateTbData",
                         "tsdbMemSkipListRandLevel", "tsdbInsertTableData"]},
            {"path": "source/dnode/vnode/src/inc/tsdb.h",
             "symbols": ["STsdb", "SMemTable", "STbData", "SMemSkipList"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbFS2.c",
             "symbols": ["tsdbOpenFS", "tsdbFSEditBegin", "tsdbFSEditCommit",
                         "tsdbFSCreateRefSnapshot"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbFSet2.c",
             "symbols": ["tsdbTFileSetInit", "tsdbTFileSetGetSttLvl", "tsdbTFileSetApplyEdit"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbDataFileRW.c",
             "symbols": ["tsdbDataFileReaderOpen", "tsdbDataFileReadBlockData",
                         "tsdbDataFileWriteHeadFooter"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbSttFileRW.c",
             "symbols": ["tsdbSttFileWriterOpen", "tsdbSttFileWriteRow"]},
        ],
    },
    {
        "feature_group": "B-存储与持久化",
        "feature": "wal-commit",
        "title": "WAL 顺序号与提交阶段",
        "page_file": "b02-wal-commit.md",
        "boundary": "负责写入的持久化顺序：先落 WAL 再推进版本号，并把一次提交在 meta/tsdb/缓存间串起来；不负责副本选举、不负责文件合并。",
        "refs": [
            {"path": "source/libs/wal/src/walWrite.c",
             "symbols": ["walAppendLog", "walWriteImpl", "walFsync", "walCommit",
                         "walRollback"]},
            {"path": "source/libs/wal/src/walMeta.c",
             "symbols": ["walGetLastVer", "walGetCommittedVer", "walGetAppliedVer",
                         "walSaveMeta", "walCheckAndRepairMeta"]},
            {"path": "source/libs/wal/src/walTxn.c",
             "symbols": ["walTxnWriteEntry", "walTxnPreFsync", "walTxnFilesRotate"]},
            {"path": "source/libs/wal/inc/walInt.h",
             "symbols": ["SWalFileInfo", "STxnPendingFile", "SWalIdxEntry"]},
            {"path": "source/dnode/vnode/src/vnd/vnodeCommit.c",
             "symbols": ["vnodePrepareCommit", "vnodeCommitImpl", "vnodeSyncCommit",
                         "vnodeAsyncCommit"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbCommit2.c",
             "symbols": ["tsdbPreCommit", "tsdbCommitBegin", "tsdbCommitCommit",
                         "tsdbCommitAbort"]},
            {"path": "source/dnode/vnode/src/meta/metaCommit.c",
             "symbols": ["metaBegin", "metaCommit", "metaFinishCommit", "metaAbort"]},
        ],
    },
    {
        "feature_group": "C-查询",
        "feature": "sql-parsing",
        "title": "SQL 词法、语法与语义翻译",
        "page_file": "c01-sql-parsing.md",
        "boundary": "负责把 SQL 文本变成带元信息的 SQuery 抽象语法树；不负责选执行路径、不负责算子调度。",
        "refs": [
            {"path": "source/libs/parser/src/parser.c",
             "symbols": ["qParseSql", "qParseSqlSyntax", "qAnalyseSqlSemantic",
                         "qIsInsertValuesSql"]},
            {"path": "source/libs/parser/src/parTokenizer.c",
             "symbols": ["tGetToken", "taosInitKeywordsTable", "taosIsKeyWordToken"]},
            {"path": "source/libs/parser/src/parAstCreater.c",
             "symbols": ["createRawExprNode", "createColumnNode", "createValueNode"]},
            {"path": "source/libs/parser/src/parTranslater.c",
             "symbols": ["translateQuery", "translateExprList", "translateValue"]},
        ],
    },
    {
        "feature_group": "C-查询",
        "feature": "plan-execute",
        "title": "逻辑计划、代价改写与算子执行",
        "page_file": "c02-plan-execute.md",
        "boundary": "负责把 AST 变成可执行的算子树并流式拉数据块；不负责语法解析、不负责时间线文件格式。",
        "refs": [
            {"path": "source/libs/planner/src/planner.c",
             "symbols": ["planCreateAllLogicPlans", "planOptimizeAllLogicPlans",
                         "planCollectTaskDependency"]},
            {"path": "source/libs/planner/src/planLogicCreater.c",
             "symbols": ["createQueryLogicNode", "createRootLogicNode", "makeScanLogicNode"]},
            {"path": "source/libs/planner/src/planPhysiCreater.c",
             "symbols": ["makePhysiNode", "createDataBlockDesc", "createScanPhysiNodeFinalize"]},
            {"path": "source/libs/planner/src/planOptimizer.c",
             "symbols": ["scanPathOptimize", "pushDownCondOptCalcTimeRange"]},
            {"path": "source/libs/executor/src/executor.c",
             "symbols": ["qCreateExecTask", "qExecTask", "qDestroyTask"]},
            {"path": "source/libs/executor/src/operator.c",
             "symbols": ["createOperator", "getNextBlockFromDownstream"]},
        ],
    },
    {
        "feature_group": "D-超级表与缓存",
        "feature": "supertable-tagindex",
        "title": "超级表、子表与标签索引",
        "page_file": "d01-supertable-tagindex.md",
        "boundary": "负责超级表/子表两级元模型的登记与按标签检索；不负责时序数据块编码、不负责查询计划选择。",
        "refs": [
            {"path": "source/dnode/mnode/impl/src/mndStb.c",
             "symbols": ["mndProcessCreateStbReq", "mndCheckCreateStbReq", "mndBuildStbTxnView"]},
            {"path": "source/dnode/vnode/src/meta/metaTable.c",
             "symbols": ["metaAddTableTag", "metaCreateTagIdxKey",
                         "metaUpdateTableChildTableTagValue"]},
            {"path": "source/dnode/vnode/src/inc/meta.h",
             "symbols": ["STagIdxKey", "SCtbIdxKey", "SUidIdxVal", "STbDbKey"]},
            {"path": "source/dnode/vnode/src/meta/metaQuery.c",
             "symbols": ["metaGetTableEntryByName", "metaReaderGetTableEntryByUid",
                         "metaOpenStbCursor"]},
            {"path": "source/libs/index/src/index.c",
             "symbols": ["indexPut", "indexSearch", "idxTermSearch", "idxSerialCacheKey"]},
        ],
    },
    {
        "feature_group": "D-超级表与缓存",
        "feature": "last-cache",
        "title": "last 与 last_row 缓存",
        "page_file": "d02-last-cache.md",
        "boundary": "负责为每张表的指定列维持「最新一行」的旁路副本，供扫描算子在特定查询形态下直读；不负责数据完整性、不负责主存储读取。",
        "refs": [
            {"path": "source/dnode/vnode/src/tsdb/tsdbCache.c",
             "symbols": ["tsdbOpenCache", "tsdbCacheUpdate", "tsdbCacheGetBatch",
                         "tsdbCacheNewTableColumn"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbCacheRead.c",
             "symbols": ["tsdbRetrieveCacheRows", "tsdbCacherowsReaderOpen"]},
            {"path": "source/libs/executor/src/cachescanoperator.c",
             "symbols": ["createCacherowsScanOperator", "doScanCacheNext"]},
            {"path": "source/dnode/vnode/src/vnd/vnodeCfg.c",
             "symbols": ["cacheLast", "cacheLastSize", "cacheLastShardBits"]},
        ],
    },
    {
        "feature_group": "E-订阅与整理",
        "feature": "stream-tmq",
        "title": "主题订阅与流任务",
        "page_file": "e01-stream-tmq.md",
        "boundary": "负责把 WAL 里的写入按主题/流任务重新派发给消费者，并保存消费位点与流任务状态；不负责主数据落盘、不负责查询计划。",
        "refs": [
            {"path": "source/libs/new-stream/src/streamRunner.c",
             "symbols": ["stRunnerTaskDeploy", "stRunnerOutputBlock", "streamDoNotification"]},
            {"path": "source/libs/new-stream/src/streamCheckpoint.c",
             "symbols": ["streamWriteCheckPoint", "streamReadCheckPoint",
                         "streamSyncAllCheckpoints"]},
            {"path": "source/dnode/vnode/src/tq/tqScan.c",
             "symbols": ["tqScanData", "tqReaderOpen", "tqNextBlockInWal"]},
            {"path": "source/dnode/vnode/src/tq/tqMeta.c",
             "symbols": ["tqMetaSaveOffset", "tqMetaGetOffset", "tqMetaSaveHandle"]},
        ],
    },
    {
        "feature_group": "E-订阅与整理",
        "feature": "stt-merge",
        "title": "STT 文件分级合并",
        "page_file": "e02-stt-merge.md",
        "boundary": "负责把 L0 层小文件按阈值合并成更高层或数据文件，并维护多路归并游标；不负责接收写入、不负责提交版本推进。",
        "refs": [
            {"path": "source/dnode/vnode/src/tsdb/tsdbMerge.c",
             "symbols": ["tsdbMerge", "tsdbDoMerge", "tsdbMergeFileSet", "tsdbMergerOpen"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbMergeTree.c",
             "symbols": ["tMergeTreeOpen2", "tMergeTreeNext", "tMergeTreeAddIter",
                         "tLDataIterNextBlock"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbCommit2.c",
             "symbols": ["tsdbCommitFileSet", "tsdbCommitOpenReader", "tsdbCommitFileSetEnd"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbFSet2.c",
             "symbols": ["tsdbTFileSetEdit", "tsdbTFileSetApplyEdit", "tsdbSttLvlRemoveFObj"]},
            {"path": "source/dnode/vnode/src/tsdb/tsdbSttFileRW.c",
             "symbols": ["tsdbSttFileReaderOpen", "tsdbSttFileWriteBlockData"]},
        ],
    },
]
