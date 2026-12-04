# -*- coding: utf-8 -*-
"""tantivy 机制清单（Rust 全文检索库，Lucene 的 Rust 对应物）。

盘点范围：`.cache/repos/tantivy`（codeload tarball，630 文件）。Rust 源码主线在
`src/`（295 个 .rs，约 11.5 万行），辅以 8 个 workspace 子 crate：`columnar`
（78 文件，列存）、`jitexpr`（58 文件）、`sstable`（21）、`common`（14）、
`bitpacker`（9）、`stacker`（10）、`query-grammar`（5）、`tokenizer-api`（1）。
`src/` 内部分布：aggregation 52 文件/3.32 万行、query 62/2.03 万行、indexer 23/1.05 万行、
schema 26/0.93 万行、tokenizer 19/0.88 万行、collector 19/0.71 万行、postings 17/0.45 万行、
index 10/0.40 万行、fastfield 7/0.31 万行、store 14/0.25 万行、directory 12/0.28 万行。
本清单只以 `src/` 为源码前缀（`--src-prefix src`）。

项目定位：tantivy 不是 Lucene 的移植，而是**按 Lucene 的词汇重写的一套「不可变段 + 段合并」
架构**：索引是一组独立不可变 segment 的集合，每个 segment 自带一套数据结构（词典、倒排、
位置、fieldnorm、列存、行存），提交时原子替换 `meta.json`；段由后台合并线程按对数分级
策略归并，删除靠 alive bitset 而非行内标记；打分固定为 BM25、不可配置。

五个机制域（每组 2 篇，共 10 篇）：

1. **A-Segment 与合并**：索引即段集合与 `meta.json` 原子提交；LogMergePolicy 的对数分级
   与 `IndexMerger` 的段重写。
2. **B-倒排索引**：FST 词典（Term → TermOrdinal）+ TermInfoStore（TermOrdinal → TermInfo）
   两级寻址；128 文档块位打包、跳表与 block max score。
3. **C-索引写入与文档存储**：IndexWriter 的多 worker 队列、opstamp、删除队列；Doc Store
   的块压缩与 LRU 解压缓存。
4. **D-查询与打分**：BM25 权重与 fieldnorm 单字节编码；Query 解析成 AST 再落到
   Weight/Scorer，由 Executor 按 segment 扇出。
5. **E-文本分析与列存**：TextAnalyzer 的 builder 链与 TokenizerManager 注册表；fast field
   直接建立在 `columnar` 列存之上。
"""

GROUP_ORDER = [
    "A-Segment 与合并",
    "B-倒排索引",
    "C-索引写入与文档存储",
    "D-查询与打分",
    "E-文本分析与列存",
]

MECHANISM_SPECS = [
    # ============ A-Segment 与合并 ============
    {
        "feature_group": "A-Segment 与合并",
        "feature": "segment-layout",
        "title": "索引即不可变 Segment 集合",
        "page_file": "a01-segment-layout.md",
        "boundary": "负责 segment 的身份、组件文件布局与 meta.json 的原子提交；"
                    "不负责段内数据结构的编码、不负责合并调度。",
        "refs": [
            {"path": "src/index/segment_component.rs",
             "symbols": ["SegmentComponent", "Postings", "Positions", "FastFields", "FieldNorms", "Delete"]},
            {"path": "src/index/index_meta.rs",
             "symbols": ["SegmentMeta", "IndexMeta", "IndexSettings", "DeleteMeta", "SegmentMetaInventory"]},
            {"path": "src/indexer/segment_updater.rs", "symbols": ["save_metas", "SegmentUpdater"]},
        ],
    },
    {
        "feature_group": "A-Segment 与合并",
        "feature": "merge-policy",
        "title": "对数分级合并策略与段重写",
        "page_file": "a02-merge-policy.md",
        "boundary": "负责挑选可合并的段集合、按 opstamp 推进删除并重写新段；"
                    "不负责段内编码、不负责索引写入队列。",
        "refs": [
            {"path": "src/indexer/log_merge_policy.rs",
             "symbols": ["LogMergePolicy", "compute_merge_candidates",
                         "DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE", "DEFAULT_LEVEL_LOG_SIZE", "deletes_ratio"]},
            {"path": "src/indexer/merger.rs", "symbols": ["IndexMerger", "write", "MAX_DOC_LIMIT"]},
            {"path": "src/indexer/segment_manager.rs", "symbols": ["SegmentManager"]},
        ],
    },

    # ============ B-倒排索引 ============
    {
        "feature_group": "B-倒排索引",
        "feature": "term-dictionary-fst",
        "title": "FST 词典与 TermInfo 块存储",
        "page_file": "b01-term-dictionary-fst.md",
        "boundary": "负责 Term 到 TermInfo 的两级寻址与词典序列化格式；"
                    "不负责倒排表解码、不负责查询解析。",
        "refs": [
            {"path": "src/termdict/mod.rs",
             "symbols": ["TermDictionary", "TermDictionaryBuilder", "TermOrdinal", "DictionaryType", "TermMerger"]},
            {"path": "src/termdict/fst_termdict/termdict.rs",
             "symbols": ["TermDictionary", "TermDictionaryBuilder", "ord_to_term", "term_ord",
                         "FST_VERSION", "term_info_from_ord"]},
            {"path": "src/termdict/fst_termdict/term_info_store.rs",
             "symbols": ["TermInfoStore", "TermInfoStoreWriter", "BLOCK_LEN", "bitpack_serialize", "write_term_info"]},
            {"path": "src/postings/term_info.rs",
             "symbols": ["TermInfo", "postings_range", "positions_range"]},
        ],
    },
    {
        "feature_group": "B-倒排索引",
        "feature": "postings-block-compression",
        "title": "128 文档块位打包与跳表",
        "page_file": "b02-postings-block-compression.md",
        "boundary": "负责倒排表按块编解码、跳表定位与 block max 上界；"
                    "不负责词典寻址、不负责打分公式。",
        "refs": [
            {"path": "src/postings/compression/mod.rs",
             "symbols": ["COMPRESSION_BLOCK_SIZE", "BlockEncoder", "BlockDecoder",
                         "compress_block_sorted", "compress_block_unsorted", "compressed_block_size"]},
            {"path": "src/postings/block_segment_postings.rs",
             "symbols": ["BlockSegmentPostings", "decode_bitpacked_block",
                         "split_into_skips_and_postings", "block_max_score"]},
            {"path": "src/postings/skip.rs",
             "symbols": ["SkipReader", "BlockInfo", "decode_bitwidth", "SkipSerializer"]},
            {"path": "src/index/inverted_index_reader.rs",
             "symbols": ["InvertedIndexReader", "read_postings_from_terminfo",
                         "read_block_postings_from_terminfo", "total_num_tokens"]},
        ],
    },

    # ============ C-索引写入与文档存储 ============
    {
        "feature_group": "C-索引写入与文档存储",
        "feature": "index-writer-opstamp",
        "title": "IndexWriter 的多线程队列与 Opstamp 定序",
        "page_file": "c01-index-writer-opstamp.md",
        "boundary": "负责文档入队、worker 段刷写、提交切面与删除队列的 opstamp 定序；"
                    "不负责段合并策略、不负责查询执行。",
        "refs": [
            {"path": "src/indexer/index_writer.rs",
             "symbols": ["IndexWriter", "IndexWriterOptions", "prepare_commit", "delete_term",
                         "advance_deletes", "MEMORY_BUDGET_NUM_BYTES_MIN", "MAX_NUM_THREAD"]},
            {"path": "src/indexer/stamper.rs", "symbols": ["Stamper", "stamp", "stamps", "revert"]},
            {"path": "src/indexer/delete_queue.rs", "symbols": ["DeleteQueue", "DeleteCursor", "push", "skip_to"]},
        ],
    },
    {
        "feature_group": "C-索引写入与文档存储",
        "feature": "doc-store",
        "title": "行存文档的块压缩与解压缓存",
        "page_file": "c02-doc-store.md",
        "boundary": "负责把标记为 stored 的字段序列化成块并压缩、按 DocId 定位解压；"
                    "不负责列存取值、不负责倒排检索。",
        "refs": [
            {"path": "src/store/writer.rs",
             "symbols": ["StoreWriter", "store_bytes", "close", "stack", "check_flush_block"]},
            {"path": "src/store/reader.rs",
             "symbols": ["StoreReader", "get_document_bytes", "DocStoreVersion", "BlockCache", "CacheStats"]},
            {"path": "src/store/compressors.rs", "symbols": ["Compressor", "ZstdCompressor"]},
            {"path": "src/store/index/skip_index.rs", "symbols": ["SkipIndex", "seek", "LayerCursor"]},
        ],
    },

    # ============ D-查询与打分 ============
    {
        "feature_group": "D-查询与打分",
        "feature": "bm25-fieldnorm",
        "title": "BM25 打分与单字节 fieldnorm",
        "page_file": "d01-bm25-fieldnorm.md",
        "boundary": "负责 BM25 权重/打分的常量与统计口径、fieldnorm 的编码解码；"
                    "不负责倒排解码、不负责查询语法。",
        "refs": [
            {"path": "src/query/bm25.rs",
             "symbols": ["Bm25Weight", "Bm25StatisticsProvider", "idf", "compute_tf_cache", "cached_tf_component"]},
            {"path": "src/fieldnorm/code.rs",
             "symbols": ["id_to_fieldnorm", "fieldnorm_to_id", "FIELD_NORMS_TABLE"]},
            {"path": "src/fieldnorm/reader.rs", "symbols": ["FieldNormReader", "fieldnorm_id"]},
            {"path": "src/query/term_query/term_scorer.rs",
             "symbols": ["TermScorer", "block_max_score", "fieldnorm_id", "term_freq"]},
        ],
    },
    {
        "feature_group": "D-查询与打分",
        "feature": "query-parse-execute",
        "title": "查询解析到 Weight 与 Scorer 的执行链",
        "page_file": "d02-query-parse-execute.md",
        "boundary": "负责查询语法到逻辑 AST、再到 Weight/Scorer 的降级与逐段扇出执行；"
                    "不负责 BM25 公式细节、不负责段内倒排编码。",
        "refs": [
            {"path": "src/query/query_parser/query_parser.rs",
             "symbols": ["QueryParser", "parse_query", "build_query_from_user_input_ast",
                         "set_conjunction_by_default"]},
            {"path": "src/query/query_parser/logical_ast.rs",
             "symbols": ["LogicalAst", "LogicalLiteral", "simplify"]},
            {"path": "src/query/weight.rs", "symbols": ["Weight", "for_each_pruning", "scorer_danger"]},
            {"path": "src/query/query.rs", "symbols": ["Query", "EnableScoring", "weight"]},
            {"path": "src/core/searcher.rs",
             "symbols": ["Searcher", "SearcherGeneration", "search_with_executor", "doc_freq"]},
            {"path": "src/core/executor.rs",
             "symbols": ["Executor", "multi_thread", "single_thread", "spawn_blocking"]},
        ],
    },

    # ============ E-文本分析与列存 ============
    {
        "feature_group": "E-文本分析与列存",
        "feature": "analyzer-chain",
        "title": "分析器链与 TokenizerManager 注册表",
        "page_file": "e01-analyzer-chain.md",
        "boundary": "负责文本切分与 token filter 的静态组合、按名字注册与查找分析器；"
                    "不负责字段级选项校验、不负责倒排写入。",
        "refs": [
            {"path": "src/tokenizer/tokenizer.rs",
             "symbols": ["TextAnalyzer", "TextAnalyzerBuilder", "filter", "BoxableTokenizer"]},
            {"path": "src/tokenizer/tokenizer_manager.rs",
             "symbols": ["TokenizerManager", "register", "get"]},
            {"path": "src/tokenizer/simple_tokenizer.rs", "symbols": ["SimpleTokenizer", "search_token_end"]},
            {"path": "src/tokenizer/lower_caser.rs", "symbols": ["LowerCaser", "LowerCaserFilter"]},
            {"path": "src/tokenizer/remove_long.rs", "symbols": ["RemoveLongFilter", "limit"]},
            {"path": "src/tokenizer/stemmer.rs", "symbols": ["Stemmer", "Language"]},
        ],
    },
    {
        "feature_group": "E-文本分析与列存",
        "feature": "fastfield-columnar",
        "title": "Fast Field 列存与存活位图",
        "page_file": "e02-fastfield-columnar.md",
        "boundary": "负责按 DocId 随机取列值、字段名到列名的解析与 alive bitset 的表达；"
                    "不负责行存解码、不负责列存压缩算法实现（在 columnar crate）。",
        "refs": [
            {"path": "src/fastfield/writer.rs",
             "symbols": ["FastFieldsWriter", "from_schema_and_tokenizer_manager", "add_document", "serialize"]},
            {"path": "src/fastfield/readers.rs", "symbols": ["FastFieldReaders", "column_opt", "u64"]},
            {"path": "src/fastfield/alive_bitset.rs",
             "symbols": ["AliveBitSet", "is_alive", "write_alive_bitset"]},
        ],
    },
]
