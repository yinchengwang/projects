# -*- coding: utf-8 -*-
"""meilisearch 机制清单（Rust 搜索引擎，milli + index-scheduler 两核）。

盘点范围：仓内 1755 个文件、约 52.67 万行（含测试、assets 与 Cargo.lock）。
主线分布：`crates/meilisearch` 517 文件 13.26 万行（其中 tests 435 文件 9.69 万行、
src 80 文件 3.54 万行）、`crates/milli` 476 文件 10.29 万行（src 463 文件 10.04 万行：
search 212 文件 3.57 万行、update 147 文件 3.62 万行、vector 20 文件 1.07 万行）、
`crates/index-scheduler` 280 文件 3.72 万行（scheduler 216 文件 2.43 万行、
queue 38 文件 0.53 万行）、`crates/dump` 110 文件 4.29 万行、
`crates/meilisearch-types` 37 文件 1.05 万行、`crates/filter-parser` 54 文件 0.32 万行。
源码锚点：meilisearch@本地 codeload tarball（`.cache/repos/meilisearch`，无 .git 元数据）。

项目定位：Meilisearch 是「开箱即用的全文搜索」——它把检索拆成
**LMDB 上的一组倒排库**（milli）、**一条以任务队列驱动的增量索引流水线**
（index-scheduler）、以及**一层可按 ranking rules 重排的打分模型**。
三个独有机制面：

1. **倒排库族即索引**：`Index` 结构体里 27 个（外加 cellulite 的 N 个）LMDB 数据库
   各自承担一种倒排关系，posting 一律是压缩后的 RoaringBitmap；
   `NUMBER_OF_DBS = 27 + Cellulite::nb_dbs()` 是打开环境时的硬上限。
2. **查询词派生集**：一个查询词先按字数切成 0/1/2 typo 三档，再用 Levenshtein DFA
   在前缀 FST 上扫出候选词，最后收敛成 `NTypoTermSubset`（All / Subset / Nothing）。
3. **排序规则链 + 桶递归**：`RankingRule::next_bucket` 把候选集切成有序桶，
   父规则把桶交给子规则继续切，`bucket_sort` 用显式栈做深度优先下钻；
   每条规则给出 `Rank`，`Rank::merge` 把它折算成 0..1 的 ranking score。

GROUP_ORDER 五组，每组恰好 2 篇，共 10 篇。
"""

GROUP_ORDER = [
    "A-倒排索引与 id 映射",
    "B-分词与查询词派生",
    "C-排序规则与打分",
    "D-过滤与 facet 计数",
    "E-任务调度与增量索引",
]

MECHANISM_SPECS = [
    # ============ A-倒排索引与 id 映射 ============
    {
        "feature_group": "A-倒排索引与 id 映射",
        "feature": "inverted-index-databases",
        "title": "LMDB 倒排库族与压缩位图",
        "page_file": "a01-inverted-index-databases.md",
        "boundary": "负责一个索引的 LMDB 环境里每组倒排关系的库划分、键编码与 posting 位图压缩；"
                    "不负责文档解析、不负责排序规则、不负责任务调度。",
        "refs": [
            {"path": "crates/milli/src/index.rs",
             "symbols": ["Index", "db_name", "NUMBER_OF_DBS", "word_docids",
                         "word_prefix_docids", "word_pair_proximity_docids",
                         "word_position_docids", "documents"]},
            {"path": "crates/milli/src/heed_codec/mod.rs",
             "symbols": ["CboRoaringBitmapCodec", "RoaringBitmapCodec"]},
            {"path": "crates/milli/src/lib.rs",
             "symbols": ["DocumentId", "FieldId", "MAX_WORD_LENGTH"]},
        ],
    },
    {
        "feature_group": "A-倒排索引与 id 映射",
        "feature": "fid-docid-mapping",
        "title": "字段号与文档号三级映射",
        "page_file": "a02-fid-docid-mapping.md",
        "boundary": "负责字段名到 u16 字段号的映射、外部主键到 u32 内部文档号的映射，"
                    "以及文档批次内部的双向映射；不负责倒排表内容、不负责分词。",
        "refs": [
            {"path": "crates/milli/src/fields_ids_map.rs",
             "symbols": ["FieldsIdsMap", "next_id", "nested_ids", "MutFieldIdMapper"]},
            {"path": "crates/milli/src/external_documents_ids.rs",
             "symbols": ["ExternalDocumentsIds", "DocumentOperation", "DocumentOperationKind"]},
            {"path": "crates/milli/src/documents/mod.rs",
             "symbols": ["DocumentsBatchIndex", "obkv_to_object", "DOCUMENTS_BATCH_INDEX_KEY"]},
        ],
    },

    # ============ B-分词与查询词派生 ============
    {
        "feature_group": "B-分词与查询词派生",
        "feature": "tokenization-languages",
        "title": "文档分词与语言规则",
        "page_file": "b01-tokenization-languages.md",
        "boundary": "负责把文档字段切成带位置的词、按硬分隔符拉开邻近度、并按 locale 规则选分词语言；"
                    "不负责查询侧的 typo 派生、不负责倒排写入。",
        "refs": [
            {"path": "crates/milli/src/update/new/extract/searchable/tokenize_document.rs",
             "symbols": ["DocumentTokenizer", "process_tokens", "tokenizer_builder", "MAX_DISTANCE"]},
            {"path": "crates/milli/src/localized_attributes_rules.rs",
             "symbols": ["LocalizedAttributesRule", "LocalizedFieldIds"]},
            {"path": "crates/milli/src/index.rs",
             "symbols": ["STOP_WORDS_KEY", "NON_SEPARATOR_TOKENS_KEY",
                         "SEPARATOR_TOKENS_KEY", "DICTIONARY_KEY",
                         "LOCALIZED_ATTRIBUTES_RULES"]},
        ],
    },
    {
        "feature_group": "B-分词与查询词派生",
        "feature": "typo-prefix-derivations",
        "title": "查询词的 typo 与前缀派生",
        "page_file": "b02-typo-prefix-derivations.md",
        "boundary": "负责按词长决定允许的 typo 数、用 Levenshtein DFA 在前缀 FST 上派生候选词，"
                    "并把结果收敛成可求交的子集；不负责候选词命中后的排序打分。",
        "refs": [
            {"path": "crates/milli/src/search/new/query_term/parse_query.rs",
             "symbols": ["number_of_typos_allowed", "located_query_terms_from_tokens"]},
            {"path": "crates/milli/src/search/new/query_term/compute_derivations.rs",
             "symbols": ["find_zero_typo_prefix_derivations", "find_one_typo_derivations",
                         "compute_fully_if_needed"]},
            {"path": "crates/milli/src/search/mod.rs",
             "symbols": ["build_dfa", "LEVDIST0", "get_first"]},
            {"path": "crates/milli/src/search/new/limits.rs",
             "symbols": ["MAX_TOKEN_COUNT", "MAX_PREFIX_COUNT",
                         "MAX_ONE_TYPO_COUNT", "MAX_TWO_TYPOS_COUNT"]},
        ],
    },

    # ============ C-排序规则与打分 ============
    {
        "feature_group": "C-排序规则与打分",
        "feature": "ranking-rules",
        "title": "排序规则链与桶排序",
        "page_file": "c01-ranking-rules.md",
        "boundary": "负责把排序规则编译成规则链、驱动 next_bucket 的桶切分与深度下钻，"
                    "并从桶里取出分页结果；不负责单条规则的打分公式、不负责过滤表达式求值。",
        "refs": [
            {"path": "crates/milli/src/criterion.rs",
             "symbols": ["Criterion", "default_criteria", "AttributeState"]},
            {"path": "crates/milli/src/search/new/ranking_rules.rs",
             "symbols": ["RankingRule", "start_iteration", "next_bucket",
                         "RankingRuleOutput", "RankingRuleId"]},
            {"path": "crates/milli/src/search/new/bucket_sort.rs",
             "symbols": ["bucket_sort", "BucketSortOutput"]},
            {"path": "crates/milli/src/search/new/mod.rs",
             "symbols": ["execute_search", "get_ranking_rules_for_placeholder_search"]},
        ],
    },
    {
        "feature_group": "C-排序规则与打分",
        "feature": "ranking-score",
        "title": "排序分与 ranking score 归一",
        "page_file": "c02-ranking-score.md",
        "boundary": "负责把每条规则的排名折算成 Rank、把多个 Rank 合成 0..1 的全局分，"
                    "并支持按阈值截断与混合检索的比分；不负责规则如何切桶。",
        "refs": [
            {"path": "crates/milli/src/score_details.rs",
             "symbols": ["ScoreDetails", "Rank", "merge", "local_score", "global_score",
                         "ScoringStrategy", "WeightedScoreValue"]},
            {"path": "crates/milli/src/index.rs",
             "symbols": ["RankingScoreThreshold"]},
            {"path": "crates/meilisearch/src/search/mod.rs",
             "symbols": ["ranking_score"]},
            {"path": "crates/milli/src/search/hybrid.rs",
             "symbols": ["compare_scores", "ScoreWithRatio"]},
        ],
    },

    # ============ D-过滤与 facet 计数 ============
    {
        "feature_group": "D-过滤与 facet 计数",
        "feature": "filter-expression",
        "title": "过滤表达式解析与位图求值",
        "page_file": "d01-filter-expression.md",
        "boundary": "负责把过滤字符串解析成条件树、校验字段可过滤性、按条件树求出文档位图；"
                    "不负责 facet 值的计数展示、不负责排序打分。",
        "refs": [
            {"path": "crates/filter-parser/src/lib.rs",
             "symbols": ["parse_filter", "FilterCondition", "Token", "OwnedSpan"]},
            {"path": "crates/milli/src/search/facet/filter/mod.rs",
             "symbols": ["Filter", "MAX_FILTER_DEPTH"]},
            {"path": "crates/milli/src/search/facet/filter/index_filter.rs",
             "symbols": ["IndexFilter", "evaluate", "serialize_index_filter_to_filter_string"]},
        ],
    },
    {
        "feature_group": "D-过滤与 facet 计数",
        "feature": "facet-distribution",
        "title": "facet 计数与分级桶",
        "page_file": "d02-facet-distribution.md",
        "boundary": "负责按候选集统计 facet 值分布、按字典序或计数排序、并给出取值区间检索；"
                    "不负责过滤表达式语法、不负责文档取回。",
        "refs": [
            {"path": "crates/milli/src/search/facet/facet_distribution.rs",
             "symbols": ["FacetDistribution", "OrderBy", "DEFAULT_VALUES_PER_FACET",
                         "LINEAR_SCAN_CANDIDATES_THRESHOLD"]},
            {"path": "crates/milli/src/heed_codec/facet/mod.rs",
             "symbols": ["FacetGroupKey", "FacetGroupValue", "FacetGroupKeyCodec"]},
            {"path": "crates/milli/src/search/facet/facet_range_search.rs",
             "symbols": ["FacetRangeSearch", "find_docids_of_facet_within_bounds"]},
        ],
    },

    # ============ E-任务调度与增量索引 ============
    {
        "feature_group": "E-任务调度与增量索引",
        "feature": "index-scheduler-tasks",
        "title": "任务队列与调度 tick",
        "page_file": "e01-index-scheduler-tasks.md",
        "boundary": "负责把写请求登记成任务、把任务合成批次、驱动一次 tick 的完整状态迁移；"
                    "不负责批次内部的建索引细节、不负责 HTTP 路由。",
        "refs": [
            {"path": "crates/index-scheduler/src/lib.rs",
             "symbols": ["IndexScheduler", "TickOutcome", "register"]},
            {"path": "crates/index-scheduler/src/scheduler/mod.rs",
             "symbols": ["Scheduler", "tick"]},
            {"path": "crates/index-scheduler/src/scheduler/create_batch.rs",
             "symbols": ["Batch", "IndexOperation"]},
        ],
    },
    {
        "feature_group": "E-任务调度与增量索引",
        "feature": "incremental-indexing-pipeline",
        "title": "增量索引流水线与段合并",
        "page_file": "e02-incremental-indexing-pipeline.md",
        "boundary": "负责一次文档写入从并发抽取、外部排序归并到分块落库的全过程；"
                    "不负责任务队列状态机、不负责查询侧打分。",
        "refs": [
            {"path": "crates/milli/src/update/index_documents/mod.rs",
             "symbols": ["IndexDocuments", "execute", "IndexDocumentsMethod", "execute_raw"]},
            {"path": "crates/milli/src/update/index_documents/helpers/grenad_helpers.rs",
             "symbols": ["create_sorter", "sorter_into_reader", "GrenadParameters"]},
            {"path": "crates/milli/src/update/index_documents/typed_chunk.rs",
             "symbols": ["TypedChunk", "write_typed_chunk_into_index", "ChunkAccumulator"]},
            {"path": "crates/milli/src/update/new/merger.rs",
             "symbols": ["merge_cbo_bitmaps", "merge_and_send_docids"]},
        ],
    },
]
