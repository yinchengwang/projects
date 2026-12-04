# -*- coding: utf-8 -*-
"""bleve 机制清单（Go 全文检索库）。

盘点范围：`.cache/repos/bleve` 共 804 个文件，其中 Go 源码 693 个文件、
159196 行（含 `_test.go`，测试文件占绝大多数）。按目录分布：

| 目录 | 文件 | 行数 | 内容 |
|---|---|---|---|
| `analysis/` | 280 | 37021 | 分词器、token 过滤器、各语言分析器、日期解析器 |
| `search/` | 158 | 40143 | Searcher 树、scorer、collector、sort、facet、highlight |
| `index/` | 102 | 31030 | `scorch/`（新代段式索引）与 `upsidedown/`（旧代行式索引）+ 5 个 KV 后端 |
| 仓根 | 35 | 29112 | `Index` 接口、`indexImpl`、`SearchRequest`、`Batch`、alias、rescorer |
| `cmd/` | 23 | 1565 | CLI 子命令 |
| `document/` | 19 | 2555 | 文档与字段抽象 |
| `mapping/` | 13 | 5324 | 索引映射与字段映射 |
| 其余（`geo/`、`geov2/`、`registry/`、`fusion/`、`numeric/`、`util/`、`test/`、`config/`、`size/`） | 63 | 12466 | 地理查询、注册表、打分融合、数值编码 |

源码锚点：`bleve@本地 codeload tarball`（`.cache/repos/bleve`，无 .git 元数据，
`go.mod` 声明 `github.com/blevesearch/bleve/v2`、`go 1.25.0`）。

项目定位：Bleve 是「纯 Go 的索引库而非服务」——它把 Lucene 的全套概念
（倒排索引、段、合并、打分、分析链）搬进一个可 `import` 的包里，并把
「怎么存」「怎么查」「怎么打分」三件事分别做成可替换的插件面。

三个独有机制面：
1. **两代索引实现共存**：`upside_down`（行式 KV 编码，写穿到 boltdb/moss/gtreap）
   与 `scorch`（不可变段 + bolt 元数据 + 后台 persister/merger 三协程），
   由 `index_meta.json` 里的 `index_type` 决定开哪个，旧索引可原地打开。
2. **段生命周期由两个 epochWatcher 通道串起来**：introducer 换根快照、
   persister 落盘、merger 合并，三者靠「通知 + 纪元比较」而非锁串行化。
3. **打分模型可在映射层选**：`scoring_model` 为 bm25 时走 BM25
   （`BM25_k1`/`BM25_b`），否则走经典 tf-idf；同一条 `TermQueryScorer`
   里两条公式并存，靠 `avgDocLength > 0` 分流。

GROUP_ORDER = ["A-索引接口与文档模型", "B-Scorch 段引擎", "C-持久化与倒排行存储",
               "D-KV 后端与分析链", "E-查询、打分与排序"]。
每组恰好 2 篇，共 10 篇。
"""

GROUP_ORDER = [
    "A-索引接口与文档模型",
    "B-Scorch 段引擎",
    "C-持久化与倒排行存储",
    "D-KV 后端与分析链",
    "E-查询、打分与排序",
]

MECHANISM_SPECS = [
    # ============ A-索引接口与文档模型 ============
    {
        "feature_group": "A-索引接口与文档模型",
        "feature": "index-interface",
        "title": "索引接口与实现装配",
        "page_file": "a01-index-interface.md",
        "boundary": "负责 Index 接口契约、indexImpl 的打开/写入/读快照转发，"
                    "以及 index_meta.json 记录的索引类型与存储类型；"
                    "不负责段合并（B 组）、不负责打分与排序（E 组）。",
        "refs": [
            {"path": "./index.go",
             "symbols": ["Index", "New", "Open", "NewUsing", "Batch", "NewMemOnly"]},
            {"path": "./index_impl.go",
             "symbols": ["indexImpl", "newIndexUsing", "openIndexUsing", "storePath", "Index", "Delete"]},
            {"path": "./index_meta.go",
             "symbols": ["indexMeta", "metaFilename", "newIndexMeta", "openIndexMeta", "indexMetaPath"]},
        ],
    },
    {
        "feature_group": "A-索引接口与文档模型",
        "feature": "document-mapping",
        "title": "文档字段与映射遍历",
        "page_file": "a02-document-mapping.md",
        "boundary": "负责把任意 Go 值按映射遍历成 document.Document 的字段列表，"
                    "并为每个字段决定存储/索引/词向量/列存选项；"
                    "不负责分词本身（D 组）、不负责字段落盘编码（C 组）。",
        "refs": [
            {"path": "document/document.go",
             "symbols": ["Document", "NewDocument", "AddField", "VisitFields", "AddIDField"]},
            {"path": "document/field.go", "symbols": ["Field"]},
            {"path": "mapping/index.go",
             "symbols": ["IndexMappingImpl", "MapDocument", "determineType", "FieldAnalyzer", "AnalyzerNamed"]},
            {"path": "mapping/field.go",
             "symbols": ["FieldMapping", "Options", "processString", "analyzerForField"]},
        ],
    },

    # ============ B-Scorch 段引擎 ============
    {
        "feature_group": "B-Scorch 段引擎",
        "feature": "scorch-segment",
        "title": "Scorch 段与快照引入",
        "page_file": "b01-scorch-segment.md",
        "boundary": "负责把一次批写入变成不可变段并原子换根快照，维护删除位图与段引用计数；"
                    "不负责落盘时机（C 组）、不负责合并计划（B02）。",
        "refs": [
            {"path": "index/scorch/scorch.go",
             "symbols": ["Scorch", "NewScorch", "Update", "Batch", "Reader", "currentSnapshot",
                         "AddEligibleForRemoval", "ErrClosed"]},
            {"path": "index/scorch/introducer.go",
             "symbols": ["introducerLoop", "introduceSegment", "segmentIntroduction", "epochWatcher"]},
            {"path": "index/scorch/snapshot_segment.go",
             "symbols": ["SegmentSnapshot", "LiveSize", "DocNumbersLive", "VisitDocument"]},
            {"path": "index/scorch/segment_plugin.go",
             "symbols": ["SegmentPlugin", "RegisterSegmentPlugin", "chooseSegmentPlugin",
                         "supportedSegmentPlugins"]},
        ],
    },
    {
        "feature_group": "B-Scorch 段引擎",
        "feature": "scorch-merge",
        "title": "段合并计划与执行",
        "page_file": "b02-scorch-merge.md",
        "boundary": "负责按分层策略挑出该合并的段批次、执行合并并生成新段文件；"
                    "不负责内存段落盘（C01）、不负责查询期段内检索（E 组）。",
        "refs": [
            {"path": "index/scorch/mergeplan/merge_plan.go",
             "symbols": ["Plan", "MergePlanOptions", "DefaultMergePlanOptions", "MaxSegmentsPerTier",
                         "TierGrowth", "SegmentsPerMergeTask", "ScoreSegments", "CalcBudget"]},
            {"path": "index/scorch/merge.go",
             "symbols": ["mergerLoop", "ForceMerge", "planMergeAtSnapshot", "mergeBatch",
                         "parseMergePlannerOptions"]},
        ],
    },

    # ============ C-持久化与倒排行存储 ============
    {
        "feature_group": "C-持久化与倒排行存储",
        "feature": "scorch-persist",
        "title": "快照持久化与回滚点",
        "page_file": "c01-scorch-persist.md",
        "boundary": "负责把内存段写成段文件、把根快照写进 bolt、按时间采样保留可回滚快照并清理孤儿文件；"
                    "不负责段合并决策（B02）、不负责旧代 KV 编码（C02）。",
        "refs": [
            {"path": "index/scorch/persister.go",
             "symbols": ["persisterLoop", "persistSnapshot", "persistSnapshotMaybeMerge", "loadFromBolt",
                         "removeOldBoltSnapshots", "purgeOldData", "zapFileName", "prepareBoltSnapshot"]},
            {"path": "index/scorch/rollback.go",
             "symbols": ["RollbackPoint", "RollbackPoints", "Rollback"]},
        ],
    },
    {
        "feature_group": "C-持久化与倒排行存储",
        "feature": "upsidedown-index",
        "title": "倒排索引行式存储",
        "page_file": "c02-upsidedown-index.md",
        "boundary": "负责旧代 upside_down 的行键设计（词频行/词典行/反向索引行/存储行）"
                    "与增量更新时的行级差量计算；不负责 KV 后端实现（D01）、不负责段合并。",
        "refs": [
            {"path": "index/upsidedown/upsidedown.go",
             "symbols": ["UpsideDownCouch", "NewUpsideDownCouch", "batchRows", "indexField",
                         "UpdateWithAnalysis", "mergeOldAndNew"]},
            {"path": "index/upsidedown/row.go",
             "symbols": ["UpsideDownCouchRow", "ParseFromKeyValue", "ByteSeparator",
                         "TermFrequencyRow", "DictionaryRow", "BackIndexRow", "StoredRow"]},
            {"path": "index/upsidedown/reader.go",
             "symbols": ["UpsideDownCouchTermFieldReader", "Next", "Advance", "Count"]},
        ],
    },

    # ============ D-KV 后端与分析链 ============
    {
        "feature_group": "D-KV 后端与分析链",
        "feature": "kvstore",
        "title": "KV 后端与批写语义",
        "page_file": "d01-kvstore.md",
        "boundary": "负责 boltdb/moss/gtreap 三种 KV 后端对同一 KVStore 契约的实现差异，"
                    "重点是批写的 set/delete/merge 三动作与迭代器语义；"
                    "不负责键的编码格式（C02）、不负责索引类型选择（A01）。",
        "refs": [
            {"path": "index/upsidedown/store/boltdb/store.go",
             "symbols": ["Store", "New", "Compact", "CompactWithBatchSize"]},
            {"path": "index/upsidedown/store/boltdb/writer.go",
             "symbols": ["Writer", "NewBatchEx", "ExecuteBatch"]},
            {"path": "index/upsidedown/store/moss/store.go",
             "symbols": ["Store", "New", "LowerLevelStore", "Collection"]},
            {"path": "index/upsidedown/store/gtreap/store.go",
             "symbols": ["Store", "New", "itemCompare"]},
            {"path": "index/upsidedown/store/gtreap/iterator.go",
             "symbols": ["Iterator", "Seek", "Next"]},
        ],
    },
    {
        "feature_group": "D-KV 后端与分析链",
        "feature": "analysis-chain",
        "title": "分析器与分词链",
        "page_file": "d02-analysis-chain.md",
        "boundary": "负责 Analyzer 三段式（字符过滤 → 分词 → token 过滤）的接口与标准实现，"
                    "以及注册表驱动的按名装配；不负责映射层的字段→分析器绑定（A02）。",
        "refs": [
            {"path": "analysis/type.go",
             "symbols": ["Analyzer", "DefaultAnalyzer", "Tokenizer", "TokenFilter", "TokenStream",
                         "Token", "Analyze"]},
            {"path": "analysis/tokenizer/unicode/unicode.go",
             "symbols": ["UnicodeTokenizer", "Tokenize", "UnicodeTokenizerConstructor"]},
            {"path": "analysis/analyzer/standard/standard.go",
             "symbols": ["AnalyzerConstructor", "Name"]},
            {"path": "analysis/analyzer/custom/custom.go",
             "symbols": ["AnalyzerConstructor", "getCharFilters", "getTokenFilters"]},
            {"path": "analysis/token/lowercase/lowercase.go",
             "symbols": ["LowerCaseFilter", "Filter", "toLowerDeferredCopy"]},
        ],
    },

    # ============ E-查询、打分与排序 ============
    {
        "feature_group": "E-查询、打分与排序",
        "feature": "query-searcher",
        "title": "查询类型与 Searcher 执行",
        "page_file": "e01-query-searcher.md",
        "boundary": "负责 Query 契约、JSON 反序列化、以及每个查询把自己编译成 Searcher 树"
                    "并做文档号驱动推进；不负责打分公式（E02）、不负责 top-N 收集。",
        "refs": [
            {"path": "search/query/query.go",
             "symbols": ["Query", "ParseQuery", "ExtractFields", "BoostableQuery", "FieldableQuery"]},
            {"path": "search/query/boolean.go",
             "symbols": ["BooleanQuery", "Searcher", "Validate", "AddMust", "AddShould", "AddMustNot"]},
            {"path": "search/query/match.go",
             "symbols": ["MatchQuery", "MatchQueryOperator", "Searcher", "SetOperator", "SetFuzziness"]},
            {"path": "search/searcher/search_term.go",
             "symbols": ["TermSearcher", "NewTermSearcher", "Next", "Advance", "Optimize"]},
            {"path": "search/searcher/search_conjunction.go",
             "symbols": ["ConjunctionSearcher", "NewConjunctionSearcher", "Next", "Advance",
                         "computeQueryNorm"]},
        ],
    },
    {
        "feature_group": "E-查询、打分与排序",
        "feature": "scoring-ranking",
        "title": "打分、排序与分页",
        "page_file": "e02-scoring-ranking.md",
        "boundary": "负责 BM25 与 tf-idf 两条打分路径、排序键的编码比较，"
                    "以及 top-N 收集器与 search_after 游标分页；"
                    "不负责 Searcher 推进逻辑（E01）、不负责段内词项读取（C02）。",
        "refs": [
            {"path": "search/scorer/scorer_term.go",
             "symbols": ["TermQueryScorer", "computeIDF", "docScore", "Score", "SetQueryNorm"]},
            {"path": "search/util.go",
             "symbols": ["BM25_k1", "BM25_b", "BM25Stats", "RecordSearchCost"]},
            {"path": "search/sort.go",
             "symbols": ["SortOrder", "ParseSortOrderStrings", "SortField", "SortScore",
                         "CompareScoreDescending", "RequiresScore"]},
            {"path": "search/collector/topn.go",
             "symbols": ["TopNCollector", "Collect", "NewTopNCollectorAfter", "SetEarlyStop",
                         "FilterHitsBySearchAfter"]},
            {"path": "./search.go",
             "symbols": ["SearchRequest", "Validate", "SetSearchAfter", "IsScoreFusionRequested",
                         "NewSearchRequestOptions", "validatePagination"]},
        ],
    },
]
