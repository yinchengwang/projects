# -*- coding: utf-8 -*-
"""sonic 机制清单（Rust 轻量搜索后端，自定义 TCP 文本协议 + RocksDB/KV 倒排 + FST）。

盘点范围：仓内 309 个文件、约 4.54 万行文本（`.rs` 208 个文件、约 4.11 万行）。
主线分布：`core` 126 文件 3.13 万行（其中 `core/src` 106 文件 2.97 万行，
`core/src/stopwords` 独占 71 文件 2.23 万行、`core/src/store` 12 文件 0.36 万行、
`core/src/lexer` 5 文件 0.19 万行、`core/src/executor` 12 文件 0.13 万行，
`core/tests` 20 文件 0.16 万行）、`server` 55 文件 0.66 万行（`server/src` 16 文件 0.28 万行、
`server/tests` 22 文件 0.11 万行、`server/benches` 17 文件 0.27 万行）、
`client` 27 文件 0.32 万行（`client/src` 12 文件 0.24 万行）。
源码锚点：sonic@本地 codeload tarball（`.cache/repos/sonic`，无 .git 元数据）。
源码前缀不是单一的 `src/`，而是三个 crate 目录 `core` / `server` / `client`。

项目定位：Sonic 是「只存 id 的轻量搜索索引」——它把检索拆成
**一条自定义 TCP 文本协议上的三种通道模式**（search / ingest / control）、
**一份 9 字节二进制键的 KV 倒排表**（RocksDB 的五个 idx 命名空间）、
以及**每桶一个 FST 图**（前缀补全 + Levenshtein 纠错）。
五个独有的机制面：

1. **协议即字符串拼装**：`QUERY` / `PUSH` 等命令由空格分词 + `"` 边界解析，
   回复是 `EVENT` / `RESULT` / `ERR` 等固定头，一条连接一种模式、同步处理。
2. **键即索引**：`[idx<1B> | bucket<4B> | route<4B>]` 共 9 字节，
   idx 只有 0..4 五种，词与对象 id 都用 xxHash32 压成 u32。
3. **写入走 merge operator**：`IIDIncr` 取最大值、`ObjectCount` 是 i32 计数器、
   `TermToIIDs` / `IIDToTerms` 是去重前插列表，全部由 RocksDB 在压缩时归并。
4. **打分是 IDF 加权的词面相似度**：精确 = `1.0 × bm25_lite_idf`，
   前缀 = `20/(20+距离比)`，纠错 = `1-距离比`，最后按「覆盖词数」求平均。
5. **FST 是不可变的**：新增词只进内存 pending 集合，由 tasker 每 10 秒
   触发一次 consolidate，整图重写成 `.fst.tmp` 再 rename 覆盖。

GROUP_ORDER 五组，每组恰好 2 篇，共 10 篇。
"""

GROUP_ORDER = [
    "A-协议与命令通道",
    "B-倒排键与写入",
    "C-检索打分与词形扩展",
    "D-分词归一与语言",
    "E-删除与后台整理",
]

MECHANISM_SPECS = [
    # ============ A-协议与命令通道 ============
    {
        "feature_group": "A-协议与命令通道",
        "feature": "channel-transport-modes",
        "title": "TCP 通道的分帧、模式握手与鉴权",
        "page_file": "a01-channel-transport-modes.md",
        "boundary": "负责一条 TCP 连接上的行分帧、START 模式握手、口令鉴权与进程级关闭闸门；"
                    "不负责命令语义解析、不负责检索执行、不负责持久化。",
        "refs": [
            {"path": "server/src/channel/handle.rs",
             "symbols": ["ChannelHandle", "client", "ensure_start", "configure_stream",
                         "handle_stream", "ChannelHandleError", "MAX_LINE_SIZE", "BUFFER_SIZE",
                         "CONNECTED_BANNER", "PROTOCOL_REVISION", "LINE_END_GAP",
                         "TCP_TIMEOUT_NON_ESTABLISHED", "BUFFER_LINE_SEPARATOR"]},
            {"path": "server/src/channel/mode.rs",
             "symbols": ["ChannelMode", "from_str", "to_str"]},
            {"path": "server/src/channel/listen.rs",
             "symbols": ["ChannelListen", "run", "teardown", "CHANNEL_AVAILABLE"]},
            {"path": "server/src/main.rs",
             "symbols": ["LINE_FEED", "THREAD_NAME_CHANNEL_CLIENT", "THREAD_NAME_TASKER",
                         "spawn_channel"]},
        ],
    },
    {
        "feature_group": "A-协议与命令通道",
        "feature": "command-dispatch-responses",
        "title": "命令路由、元参数与响应头拼装",
        "page_file": "a02-command-dispatch-responses.md",
        "boundary": "负责把一行命令切成命令名与参数、解析引号文本与 KEY(VALUE) 元参数、"
                    "按模式路由到 dispatch_*、并把内部响应枚举还原成线上字符串；"
                    "不负责分帧与鉴权、不负责分词、不负责存储读写。",
        "refs": [
            {"path": "server/src/channel/message.rs",
             "symbols": ["ChannelMessage", "ChannelMessageMode", "gen_channel_message_mode_handle",
                         "ChannelMessageResult", "extract", "COMMAND_ELAPSED_MILLIS_SLOW_WARN"]},
            {"path": "server/src/channel/command.rs",
             "symbols": ["ChannelCommandBase", "parse_text_parts", "parse_next_meta_parts",
                         "commit_pending_operation", "generate_event_id", "EVENT_ID_SIZE",
                         "COMMANDS_MODE_SEARCH", "COMMANDS_MODE_INGEST", "COMMANDS_MODE_CONTROL",
                         "CONTROL_TRIGGER_ACTIONS", "ChannelCommandError", "ChannelCommandResponse",
                         "TEXT_PART_BOUNDARY", "TEXT_PART_ESCAPE"]},
            {"path": "server/src/channel/format.rs", "symbols": ["unescape"]},
            {"path": "server/src/channel/statistics.rs",
             "symbols": ["ChannelStatistics", "gather", "CLIENTS_CONNECTED", "COMMANDS_TOTAL",
                         "COMMAND_LATENCY_BEST", "COMMAND_LATENCY_WORST"]},
        ],
    },

    # ============ B-倒排键与写入 ============
    {
        "feature_group": "B-倒排键与写入",
        "feature": "kv-index-key-schema",
        "title": "9 字节键与 OID/IID 双映射",
        "page_file": "b01-kv-index-key-schema.md",
        "boundary": "负责五种键命名空间的编号、9 字节键的字节布局与 u32 压缩 id 的生成；"
                    "不负责值的合并语义、不负责检索打分、不负责 FST。",
        "refs": [
            {"path": "core/src/store/kv/keys.rs",
             "symbols": ["KvStoreKey", "StoreMetaKey", "META_TO_VALUE", "TERM_TO_IIDS",
                         "OID_TO_IID", "IID_TO_OID", "IID_TO_TERMS", "into_prefix", "IIDIncr",
                         "ObjectCount", "as_u32"]},
            {"path": "core/src/store/types.rs",
             "symbols": ["StoreItemPart", "StoreObjectIid", "StoreObjectOid", "StoreTermHash",
                         "StoreItemBuilder", "STORE_ITEM_PART_LEN_MAX", "STORE_ITEM_PART_LEN_MIN",
                         "into_compact", "from_depth_3"]},
            {"path": "core/src/util/hash.rs", "symbols": ["NoopU32HasherBuilder"]},
        ],
    },
    {
        "feature_group": "B-倒排键与写入",
        "feature": "push-ingest-merge-operator",
        "title": "推文与 merge operator 增量写入",
        "page_file": "b02-push-ingest-merge-operator.md",
        "boundary": "负责 PUSH 一次批写入的键分配、词去重、NEW 续写复用同一 IID，"
                    "以及 RocksDB 三种 merge operator 的归并语义；不负责删除、不负责检索、"
                    "不负责 FST 落盘时机。",
        "refs": [
            {"path": "core/src/executor/push.rs",
             "symbols": ["push", "assign_new_iid", "last_assumed_new_oid", "WriteBatch"]},
            {"path": "core/src/store/kv/util.rs",
             "symbols": ["default_merge_operator", "prepend_u32_list", "u32_max", "i32_counter",
                         "encode_u32_list_mapped", "decode_u32_list_mapped"]},
            {"path": "core/src/store/kv/mod.rs",
             "symbols": ["KvStore", "KvStoreActionReadWrite", "get_new_iid",
                         "iid_incr_per_bucket", "add_term_to_iids", "add_iid_to_terms",
                         "add_object_count", "do_write"]},
        ],
    },

    # ============ C-检索打分与词形扩展 ============
    {
        "feature_group": "C-检索打分与词形扩展",
        "feature": "search-scoring-matrix",
        "title": "搜索打分矩阵与 IDF 加权",
        "page_file": "c01-search-scoring-matrix.md",
        "boundary": "负责一次 QUERY 的词级打分矩阵、三种匹配档位的分数公式、"
                    "IDF 早退与特殊 token 的隐式 AND、以及分页取 OID；"
                    "不负责词形建议本身、不负责分词。",
        "refs": [
            {"path": "core/src/executor/search.rs",
             "symbols": ["search", "scoring_matrix", "higher_limit", "alternates_try", "minimum_idf",
                         "prefix_score", "typo_score", "overall_score", "document_frequency",
                         "bm25_lite_idf", "merge_suggestions", "update_score"]},
            {"path": "core/src/executor/types.rs",
             "symbols": ["QuerySearchLimit", "QuerySearchOffset", "QueryMatchScore",
                         "QueryResultScore"]},
            {"path": "core/src/config.rs",
             "symbols": ["SearchConfig", "retain_word_objects", "query_alternates_try",
                         "query_minimum_term_idf_default",
                         "query_minimum_term_idf_minimum_object_count",
                         "typo_factor_word_lengths"]},
        ],
    },
    {
        "feature_group": "C-检索打分与词形扩展",
        "feature": "fst-prefix-typo-lookup",
        "title": "FST 前缀补全与 Levenshtein 纠错",
        "page_file": "c02-fst-prefix-typo-lookup.md",
        "boundary": "负责在单桶 FST 图上做 begins 正则搜索与 typo 因子递增的模糊搜索、"
                    "以及 typo 因子如何按词长放开；不负责打分矩阵、不负责图的重建与合流。",
        "refs": [
            {"path": "core/src/store/fst/mod.rs",
             "symbols": ["FstStore", "lookup_begins_", "lookup_typos_", "lookup_begins",
                         "lookup_typos", "suggest_words", "typo_factor", "WORD_LIMIT_LENGTH",
                         "FstStreamIterator"]},
            {"path": "core/src/lexer/ranges.rs",
             "symbols": ["LexerRegexRange", "LexerRange", "RANGE_LATIN", "RANGE_MANDARIN",
                         "write_to"]},
            {"path": "core/src/executor/suggest.rs", "symbols": ["suggest"]},
        ],
    },

    # ============ D-分词归一与语言 ============
    {
        "feature_group": "D-分词归一与语言",
        "feature": "tokenizer-preprocessor",
        "title": "分词器、特殊模式与归一化器",
        "page_file": "d01-tokenizer-preprocessor.md",
        "boundary": "负责把原文切成 Token（含邮箱/URL/UUID 等特殊模式）、大小写与变音归一、"
                    "可选词干化，以及 span 表的零拷贝布局；不负责停用词与语种判定、"
                    "不负责倒排写入。",
        "refs": [
            {"path": "core/src/lexer/token.rs",
             "symbols": ["Preprocessor", "preprocess", "PreprocessorOutput", "TokenSpan",
                         "TokensIter", "Token", "TokenKind", "SpecialTokenKind", "Lexer",
                         "LexerTokens", "LexerToken", "Tokenizer", "Normalizer", "UniqueBy",
                         "SPECIAL_PATTERNS"]},
            {"path": "core/src/config.rs",
             "symbols": ["TokenizationConfig", "NormalizationConfig", "UnicodeNormalization"]},
            {"path": "core/src/lexer/stemming.rs", "symbols": ["snowball_algorithm"]},
        ],
    },
    {
        "feature_group": "D-分词归一与语言",
        "feature": "language-stopwords-detection",
        "title": "语种探测与停用词过滤",
        "page_file": "d02-language-stopwords-detection.md",
        "boundary": "负责按文本长度在 n-gram 与停用词计数两条路径间择一探测语种、"
                    "并据语种决定哪些词算停用词（含 allow/deny 覆盖）；"
                    "不负责切词、不负责归一化、不负责索引。",
        "refs": [
            {"path": "core/src/lexer/stopwords.rs",
             "symbols": ["is_stopword", "LexerStopWord", "guess_lang", "lang_stopwords",
                         "STOPWORDS_ENG"]},
            {"path": "core/src/lexer/token.rs",
             "symbols": ["detect_lang", "detect_lang_fast", "detect_lang_slow",
                         "TEXT_LANG_TRUNCATE_OVER_CHARS", "TEXT_LANG_DETECT_PROCEED_OVER_CHARS",
                         "TEXT_LANG_DETECT_NGRAM_UNDER_CHARS"]},
            {"path": "core/src/config.rs", "symbols": ["StopwordsConfig"]},
        ],
    },

    # ============ E-删除与后台整理 ============
    {
        "feature_group": "E-删除与后台整理",
        "feature": "pop-flush-erase",
        "title": "POP 差集删除与桶/集合级清空",
        "page_file": "e01-pop-flush-erase.md",
        "boundary": "负责按 POP 给出的词做差集、只剩部分词就重建列表、词表空则整对象摘除，"
                    "以及 FLUSHB/FLUSHC 的前缀区间删与 COUNT 三级统计；"
                    "不负责 FST 合并、不负责后台定时。",
        "refs": [
            {"path": "core/src/executor/pop.rs",
             "symbols": ["pop", "remaining_terms", "iid_terms_hashes", "count_popped",
                         "batch_flush_bucket"]},
            {"path": "core/src/executor/flushb.rs", "symbols": ["flushb"]},
            {"path": "core/src/store/kv/mod.rs",
             "symbols": ["batch_erase_bucket", "batch_flush_bucket", "delete_term_to_iids",
                         "set_term_to_iids"]},
            {"path": "core/src/executor/count.rs",
             "symbols": ["counto", "countb", "countc", "legacy_countb"]},
        ],
    },
    {
        "feature_group": "E-删除与后台整理",
        "feature": "tasker-consolidation",
        "title": "tasker 定时整理与 FST 合流重建",
        "page_file": "e02-tasker-consolidation.md",
        "boundary": "负责 10 秒一次的 tick 三件事（janitor 关池、KV flush、FST consolidate）、"
                    "以及 pending 集合如何整图重写成新 FST；不负责前台读写语义、"
                    "不负责备份恢复。",
        "refs": [
            {"path": "core/src/store/fst/pool.rs",
             "symbols": ["FstStorePool", "consolidate", "consolidate_item", "FstStoreId",
                         "ConsolidateStats", "count_collection_buckets", "janitor", "close"]},
            {"path": "core/src/store/generic.rs",
             "symbols": ["StoreGeneric", "StoreGenericPool", "StoreGenericPoolExt",
                         "proceed_janitor", "proceed_acquire_open"]},
            {"path": "server/src/tasker/runtime.rs",
             "symbols": ["Tasker", "tick", "TASKER_TICK_INTERVAL", "TaskerBuilder"]},
            {"path": "core/src/store/fst/mod.rs",
             "symbols": ["push_word", "pop_word", "should_consolidate", "FstStorePending"]},
            {"path": "core/src/store/fst/util.rs", "symbols": ["check_over_limits"]},
            {"path": "core/src/executor/mod.rs", "symbols": ["DynamicConfig", "DynamicConfigStore"]},
        ],
    },
]
