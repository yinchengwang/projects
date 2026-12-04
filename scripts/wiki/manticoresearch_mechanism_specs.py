# -*- coding: utf-8 -*-
"""manticoresearch 机制清单（C++ 搜索引擎，Sphinx 分支，T3 search 类）。

盘点范围：`.cache/repos/manticoresearch`（codeload tarball，无 .git），共 4069 个文件。
代码分布（只统计 `.cpp/.h/.y/.l`）：

| 目录 | 文件 | 行数 | 内容 |
|---|---|---|---|
| `src/`（顶层 + 子目录） | 733 | 285200 | 全部引擎与 daemon 实现 |
| `src/std/` | 142 | 13260 | 自研容器/字符串/协程基座（`CSphVector`、`StringBuilder_c`、`Coro::`） |
| `src/replication/` | 53 | 8446 | wsrep/Galera 集群接入、SST、节点发现 |
| `src/daemon/` | 24 | 8742 | 服务生命周期、日志、config reloader |
| `src/dict/` | 28 | 5844 | CRC/FNV 词典、keywords 词典、词干与 AOT 词形 |
| `src/sphinxquery/` | 22 | 5619 | 扩展查询语法（XQ 树）解析与布尔重写 |
| `src/tokenizer/` | 21 | 3906 | UTF-8/bigram/multiform 分词器与 lowercaser |
| `src/auth/` | 18 | 4472 | MySQL/HTTP/API 三种认证协议 |
| `src/indexing_sources/` | 16 | 5487 | 外部数据源（mysql/pgsql/odbc/xmlpipe2/csv） |
| `src/gtests/` + `gtests_*.cpp` | 22 | 13815 | GoogleTest 单测（tokenizer 1649 行、functions 2206 行） |
| `test/`（testcontainers 用例） | 1972 | 268859 | 端到端测试，非 C++ 实现 |
| `manual/` | 622 | — | 文档（Markdown），不是代码 |

顶层单文件体量本身就是架构说明书：`searchd.cpp` 14795 行（daemon 主控 + SQL 语句分派）、
`sphinx.cpp` 11643 行（磁盘索引构建/读取）、`sphinxrt.cpp` 11211 行（RT 索引与 chunk 合并）、
`sphinxexpr.cpp` 9326 行（表达式 VM）、`searchnode.cpp` 5905 行（分布式 agent 聚合）、
`sphinxpq.cpp` 3146 行（percolate 反向搜索）。

**十个可验证的机制面**（全部读源码确认，不靠推测）：
1. **索引文件族**：`g_dIndexFilesExts` 19 项表驱动，`.sph` 是 JSON 头，
   `INDEX_FORMAT_VERSION = 74`；`IndexFiles_c` 的 `TryRename` 逐扩展名 rename 并在失败时反向回滚。
2. **doclist 变长编码**：`CSphHitBuilder::DoclistEndEntry` 里无注释以外歧义的字节格式
   （docid delta / 命中数 / 内联单命中 / field mask + hitlist delta），每 128 个文档一个 skiplist 块。
3. **RT 段与累加器**：`RtSegment_t` 持 `m_dWords/m_dDocs/m_dHits/m_dRows/m_dBlobs` 五块紧凑向量，
   `MAX_SEGMENTS=32` 触发 RAM 段合并；binlog 用 `Binlog::Commit` 包住 `FnWriteCommit`。
4. **percolate**：存查询、喂文档，`DoMatchDocuments` 按存储查询数起协程并发，
   `SegmentReject_t` 用 bloom + 词 ID 双数组做整段剪枝。
5. **分词与形态学**：`CSphLowercaser` 分块映射表（`CHARS_COUNT = 0x30000`），
   `CSphDict` 抽象出 `GetWordID`，AOT 词形走 `sphAotLemmatize`。
6. **查询树**：`XQNode_t` 带 magic/fuzzy 双 hash 与字段掩码，`sphOptimizeBoolean` 做布尔重写，
   SQL 入口是 bison 文法 `sphinxql.y`，HTTP 入口是 `HttpRequestParser_c`。
7. **属性行**：`CSphAttrLocator` 以「bit 偏移 + bit 数」定位，`CSphMatch` 分静态/动态两半，
   blob 属性集中在 pool 里按行偏移寻址。
8. **二级索引**：`SIContainer_c` 管每属性一个 `SI::Index_i`，查询期产 `RowidIterator_i` 交集/并集。
9. **chunk 合并**：`MergeNChunks` 先构建新 chunk 再 `RenameOptimizedChunk` 发布，
   `ClassicOptimize` 与 `ProgressiveOptimize` 两种策略。
10. **复制**：`GlobalTid_t`（UUID + seqno）标识集群事务，`ClusterJoin`/`ClusterCreate` 管成员，
    SST 走 `ReplicateIndexToNodes`。

GROUP_ORDER = ["A-索引格式与倒排", "B-实时索引与反查", "C-分词与解析",
               "D-属性与索引维护", "E-合并与分布式"]，每组 2 篇。

refs 前缀：`src`（C++ 实现与头文件都在 `src/` 之下，含朴素子目录 `src/tokenizer/`、
`src/dict/`、`src/sphinxquery/`、`src/replication/`）。`test/` 与 `manual/` 不是源码，不入 refs。
"""

GROUP_ORDER = [
    "A-索引格式与倒排",
    "B-实时索引与反查",
    "C-分词与解析",
    "D-属性与索引维护",
    "E-合并与分布式",
]

MECHANISM_SPECS = [
    # ============ A-索引格式与倒排 ============
    {
        "feature_group": "A-索引格式与倒排",
        "feature": "index-file-family",
        "title": "索引文件族与格式版本契约",
        "page_file": "a01-index-file-family.md",
        "boundary": "负责一张表落在磁盘上的 19 种扩展名、每种扩展名的最低版本与可选性、"
                    "JSON 头（.sph）的字段构成，以及整族文件的改名/回滚/清理顺序；"
                    "不负责文档列表与命中位置的具体字节编码（A02），也不负责 RT 段在内存里的形态（B01）。",
        "refs": [
            {"path": "src/indexfiles.h",
             "symbols": ["IndexFileExt_t", "ESphExt", "IndexFiles_c", "HasAllFiles", "TryRename"]},
            {"path": "src/indexfiles.cpp",
             "symbols": ["g_dIndexFilesExts", "sphGetExts", "HasAllFiles", "UnlinkExisted",
                         "RemoveOutdatedFiles"]},
            {"path": "src/indexformat.h",
             "symbols": ["BuildHeader_t", "DictHeader_t", "WriteHeader_t", "CWordlist",
                         "CSphWordlistCheckpoint"]},
            {"path": "src/indexformat.cpp",
             "symbols": ["IndexWriteHeader", "CheckpointReader_c"]},
            {"path": "src/sphinxint.h",
             "symbols": ["INDEX_FORMAT_VERSION"]},
        ],
    },
    {
        "feature_group": "A-索引格式与倒排",
        "feature": "doclist-hitlist-encoding",
        "title": "文档列表的变长编码与跳表加速",
        "page_file": "a02-doclist-hitlist-encoding.md",
        "boundary": "负责一个词项的 doclist 条目字节布局（docid 增量、命中数、内联单命中、"
                    "field mask 与 hitlist 增量）、skiplist 的采样与差分编码，以及查询期两种读取策略"
                    "（块缓冲 vs mmap 裸指针）；不负责词典本身的分块与 checkpoint（A01），"
                    "也不负责 RT 段内的 doclist 副本（B01）。",
        "refs": [
            {"path": "src/sphinx.cpp",
             "symbols": ["CSphHitBuilder", "DoclistBeginEntry", "DoclistEndEntry", "DoclistEndList",
                         "SkiplistEntry_t", "sphDoclistHintPack"]},
            {"path": "src/indexformat.h",
             "symbols": ["DiskIndexQwordTraits_c", "DoclistHintUnpack", "DOCLIST_HINT_THRESH",
                         "HITLESS_DOC_FLAG"]},
            {"path": "src/diskqword.h",
             "symbols": ["DiskIndexQword_c", "DiskIndexQwordSetup_c", "RawReader_t", "BlockReader_t",
                         "PrefetchGate_t", "DiskPayloadQword_c"]},
            {"path": "src/diskqword.cpp",
             "symbols": ["QwordSpawn", "PrefetchDoclist", "PrefetchPayload"]},
        ],
    },
    # ============ B-实时索引与反查 ============
    {
        "feature_group": "B-实时索引与反查",
        "feature": "rt-segment-accumulator",
        "title": "RT 段的五块紧凑数组与事务累加器",
        "page_file": "b01-rt-segment-accumulator.md",
        "boundary": "负责 RT 索引内存侧的 RtSegment_t 布局（词、文档、命中、行、blob 五块分开）、"
                    "rowid 与 docid 的双向映射、提交期由 RtAccum_t 生成新段、以及 binlog 的提交与重放顺序；"
                    "不负责落盘后 disk chunk 的合并策略（E01），也不负责 percolate 的文档反查（B02）。",
        "refs": [
            {"path": "src/sphinxrt.h",
             "symbols": ["RtSegment_t", "RtWord_t", "RtDoc_t", "RtWordReader_c", "RtDocReader_c",
                         "RtHitReader_c", "RtIndex_i", "BuildBloom"]},
            {"path": "src/sphinxrt.cpp",
             "symbols": ["MAX_SEGMENTS", "MAX_PROGRESSION_SEGMENT", "CreateSegmentHits", "CopyWord",
                         "MergeSegmentsStep"]},
            {"path": "src/accumulator.h",
             "symbols": ["RtAccum_t", "ReplicationCommand_t", "ReplCmd_e", "AddDocument"]},
            {"path": "src/binlog.h",
             "symbols": ["Commit", "Replay", "NotifyIndexFlush", "REPLAY_IGNORE_TRX_ERROR"]},
            {"path": "src/binlog.cpp",
             "symbols": ["BinlogWriter_c", "StartTransaction", "EndTransaction", "BinlogCommit",
                         "BinlogReader_c"]},
        ],
    },
    {
        "feature_group": "B-实时索引与反查",
        "feature": "percolate-reverse-search",
        "title": "percolate 的查询池与段级剪枝",
        "page_file": "b02-percolate-reverse-search.md",
        "boundary": "负责把「存查询、喂文档」这套反向检索做出来：存储查询的解析与元数据快照、"
                    "匹配时按查询并行、以及用词 ID 数组加 bloom 过滤器在整段层面否掉不可能命中的查询；"
                    "不负责普通正向检索的查询树构建（C02），也不负责 RT 段的写入路径（B01）。",
        "refs": [
            {"path": "src/sphinxpq.h",
             "symbols": ["PercolateIndex_i", "PercolateMatchContext_t", "PercolateQwordSetup_c",
                         "SegmentReject_t", "StoredQueryDesc_t", "PercolateQueryArgs_t"]},
            {"path": "src/sphinxpq.cpp",
             "symbols": ["PercolateIndex_c", "DoMatchDocuments", "QueryGetTerms", "QueryGetRejects",
                         "MatchingWork", "EarlyReject"]},
        ],
    },
    # ============ C-分词与解析 ============
    {
        "feature_group": "C-分词与解析",
        "feature": "tokenizer-morphology",
        "title": "分词器、映射表与词形归并",
        "page_file": "c01-tokenizer-morphology.md",
        "boundary": "负责从字节流切出词元、用分块映射表做大小写折叠、再由词典把词元变成词 ID，"
                    "以及词干与 AOT 词形把屈折形式折回原形；不负责词 ID 之上如何组织倒排（A02），"
                    "也不负责查询语法如何把词元变成树（C02）。",
        "refs": [
            {"path": "src/tokenizer/tokenizer.h",
             "symbols": ["ISphTokenizer", "ESphTokenizerClone", "GetToken", "SetCaseFolding",
                         "SPH_CLONE_QUERY"]},
            {"path": "src/tokenizer/lowercaser.h",
             "symbols": ["CSphLowercaser", "CHARS_COUNT", "CHUNK_BITS", "ToLower", "AddRemaps"]},
            {"path": "src/dict/dict_base.h",
             "symbols": ["CSphDict", "GetWordID", "HasMorphology", "ApplyStemmers",
                         "sphCreateDictionaryCRC"]},
            {"path": "src/dict/stem/sphinxstem.h",
             "symbols": ["stem_en", "AotMorphologyId_e", "sphParseAotMorphology", "sphAotLemmatize",
                         "sphAotTransformFilter"]},
            {"path": "src/dict/word_forms.h",
             "symbols": ["CSphWordforms", "CSphStoredNF", "m_dNormalForms"]},
        ],
    },
    {
        "feature_group": "C-分词与解析",
        "feature": "query-tree-and-protocol",
        "title": "查询树、布尔重写与两种协议入口",
        "page_file": "c02-query-tree-and-protocol.md",
        "boundary": "负责把扩展查询语法解析成 XQNode_t 树、按字段与 zone 限制子树、再做布尔重写与"
                    "公共子树标记，以及 SphinxQL 文法与 HTTP 请求如何走到同一个执行入口；"
                    "不负责词元怎么切出来（C01），也不负责命中后如何打分排序。",
        "refs": [
            {"path": "src/sphinxquery/sphinxquery.h",
             "symbols": ["XQKeyword_t", "XQOperator_e", "XQNode_t", "QueryParser_i",
                         "sphOptimizeBoolean", "sphMarkCommonSubtrees", "TransformPhraseBased"]},
            {"path": "src/sphinxquery/xqparser.cpp",
             "symbols": ["XQParser_t", "sphParseExtendedQuery"]},
            {"path": "src/sphinxquery/transformation.cpp",
             "symbols": ["sphOptimizeBoolean"]},
            {"path": "src/sphinxql.y",
             "symbols": ["SqlParser_c", "TOK_IDENT", "TOK_CONST_INT"]},
            {"path": "src/searchdsql.h",
             "symbols": ["SqlNode_t", "SqlStmt_e", "STMT_SELECT", "StrList_e"]},
            {"path": "src/searchdhttp.cpp",
             "symbols": ["HttpRequestParser_c", "HttpHandler_c", "HttpBuildReply", "EHTTP_STATUS"]},
        ],
    },
    # ============ D-属性与索引维护 ============
    {
        "feature_group": "D-属性与索引维护",
        "feature": "attribute-row-locator",
        "title": "属性定位器与行式属性存储",
        "page_file": "d01-attribute-row-locator.md",
        "boundary": "负责「一个属性在行里占哪几个 bit」这套 locator 机制、CSphMatch 的静态/动态两半、"
                    "变长属性（字符串/MVA/JSON/向量）的行内偏移与 blob pool，以及 stored fields 的独立存储；"
                    "不负责二级索引如何按属性值反查 rowid（D02），也不负责 RT 段里行的增长策略（B01）。",
        "refs": [
            {"path": "src/schema/locator.h",
             "symbols": ["SmallAttrLocator_t", "CSphAttrLocator", "IsBitfield", "sphGetRowAttr",
                         "sphSetRowAttr"]},
            {"path": "src/attribute.h",
             "symbols": ["BlobAttrInput_e", "BlobRowBuilder_i", "sphGetBlobAttr", "sphGetBlobRow",
                         "sphIsBlobAttr", "sphGetDocidName"]},
            {"path": "src/match.h",
             "symbols": ["CSphMatch", "m_pStatic", "m_pDynamic", "m_iWeight", "SetAttr"]},
            {"path": "src/schema/schema.h",
             "symbols": ["CSphSchema", "RebuildLocators", "HasBlobAttrs", "GetRowSize"]},
            {"path": "src/docstore.h",
             "symbols": ["Docstore_i", "DocstoreBuilder_i", "DocstoreRT_i", "CollectDocstoreFields"]},
        ],
    },
    {
        "feature_group": "D-属性与索引维护",
        "feature": "secondary-index-daemon",
        "title": "二级索引容器与 daemon 的表登记",
        "page_file": "d02-secondary-index-daemon.md",
        "boundary": "负责按属性建外部二级索引、查询期把过滤条件翻译成 rowid 迭代器并做交集/并集，"
                    "以及 daemon 侧用 ServedDesc_t 登记一张表的身份、可写性与加载状态；"
                    "不负责属性值在行内的布局（D01），也不负责集群层的事务序号（E02）。",
        "refs": [
            {"path": "src/secondaryindex.h",
             "symbols": ["SIContainer_c", "RowidIterator_i", "CreateSecondaryIndexIterator",
                         "SelectIterators", "CreateIteratorIntersect", "CreateIndexBuilder"]},
            {"path": "src/secondarylib.h",
             "symbols": ["InitSecondary", "CreateSecondaryIndex", "SIDefault_e",
                         "GetSecondaryVersionStr"]},
            {"path": "src/searchdaemon.h",
             "symbols": ["ServedDesc_t", "ServedIndex_c", "SearchdCommandV_e", "SPHINXQL_PORT"]},
            {"path": "src/searchdaemon.cpp",
             "symbols": ["ServedDesc_t"]},
        ],
    },
    # ============ E-合并与分布式 ============
    {
        "feature_group": "E-合并与分布式",
        "feature": "chunk-merge-optimize",
        "title": "磁盘 chunk 合并与 optimize 策略",
        "page_file": "e01-chunk-merge-optimize.md",
        "boundary": "负责把多个 disk chunk 归并成一个、合并期的 kill-list 归属、新 chunk 的发布顺序"
                    "与失败回滚，以及 classic / progressive 两种 optimize 的选块逻辑；"
                    "不负责 RAM 段什么时候落盘成 chunk（B01），也不负责跨节点同步（E02）。",
        "refs": [
            {"path": "src/sphinxrt.h",
             "symbols": ["OptimizeTask_t", "StartOptimize", "ForceDiskChunk", "ProcessDiskChunk"]},
            {"path": "src/sphinxrt.cpp",
             "symbols": ["CheckValidateOptimizeParams", "MergeTwoChunks", "MergeNChunks",
                         "MergeCanRun", "PublishMergedChunks"]},
            {"path": "src/index_rotator.h",
             "symbols": ["CheckIndexRotate_c", "StepAction_c", "ActionSequence_c", "RunDefers",
                         "UnRunDefers"]},
        ],
    },
    {
        "feature_group": "E-合并与分布式",
        "feature": "replication-cluster",
        "title": "集群复制与事务序号",
        "page_file": "e02-replication-cluster.md",
        "boundary": "负责把写操作变成带全局序号的集群事务、成员与视图状态、以及新节点如何靠 SST 追平；"
                    "不负责本地 binlog 的落盘细节（B01），也不负责 chunk 合并（E01）。",
        "refs": [
            {"path": "src/replication/wsrep_cxx.h",
             "symbols": ["ViewStatus_e", "UUID_t", "WRONG_SEQNO", "GlobalTid_t", "MemberInfo_t"]},
            {"path": "src/searchdreplication.h",
             "symbols": ["RplBootstrap_e", "ClusterCreate", "ClusterJoin", "HandleCmdReplicate",
                         "ReplicateBulkImportChunk", "WaitClusterReady",
                         "ValidateClusterStatement"]},
            {"path": "src/replication/replicate_index.h",
             "symbols": ["ReplicateIndexToNodes", "ReplicateDistIndexToNodes"]},
            {"path": "src/replication/cluster_binlog.h",
             "symbols": ["ClusterBinlog_i"]},
            {"path": "src/replication/grastate.h",
             "symbols": ["NewClusterForce", "CheckClusterNew"]},
            {"path": "src/replication/wsrep_v31.cpp",
             "symbols": ["wsrep"]},
        ],
    },
]
