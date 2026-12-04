# -*- coding: utf-8 -*-
"""typesense 机制清单（C++ 搜索引擎，T2 search 类）。

盘点范围：`.cache/repos/typesense` 共 200 个文件（codeload tarball，无 .git）。
按目录分布：

| 目录 | 文件 | 行数 | 内容 |
|---|---|---|---|
| `src/` | 33 | 23537 | 索引（index 5573 行）、集合（collection 3168 行）、HTTP/API、存储封装、Raft |
| `src/main/` | 3 | 447 | `typesense_server` / `search` / `benchmark` 三个入口 |
| `include/` | 54 | 55058 | 自研头文件 + vendored `json.hpp`(876KB)、`sparsepp.h`、`sse2neon.h`、`backward.hpp` |
| `include/tsl/` | 3 | 3322 | vendored `array_hash` / `htrie_map`（查询期 qtoken_set） |
| `test/` | 52 | 28345 | gtest 用例（collection_test 183KB、collection_filtering_test 99KB 为主） |
| `cmake/` | 10 | 348 | 依赖下载脚本（libfor / RocksDB / braft / s2 / kakasi） |

自研代码的真实体积约 2.4 万行 C++（`src/` + 非 vendored 头文件），是典型的
「小而密」搜索引擎：单进程、全内存索引、RocksDB 只作持久化与 WAL。

项目定位：Typesense 把「倒排 + 模糊纠错 + 分面 + 排序」四件事压进一个进程，
核心取舍写在 `DESIGN.md` 里 —— 全内存主结构、磁盘只做持久化、
读多写少、可用性优于一致性。

**六个真实机制面**（读源码确认，非推测）：
1. **位压缩整数数组**：`array` / `sorted_array` 基于外部库 libfor 的 FOR 编码，
   元素宽度取 `max-min` 的位宽，随机访问走 `for_select`。
2. **ART 词项树**：`art.cpp` 1806 行，node4/16/48/256 四种节点 + 58 字节内联
   `partial` 前缀，叶子挂 posting list；模糊搜索在树上跑 Levenshtein 行。
3. **分块倒排表**：`posting_list_t` 是 `block_t` 单链表，每块 256 个 ID
   （`posting_t::MAX_BLOCK_ELEMENTS`），短小倒排走紧凑编码 `compact_posting_list_t`。
4. **辅助索引族**：`num_tree_t`（`std::map<int64_t,void*>` 值→ID 集）、
   `facet_index_v3`（按 `seq_id % 4` 分片的 facet 哈希表）、`adi_tree_t`（字符串排序 rank）、
   geo 用 S2 `S2RegionTermIndexer`。
5. **单主 Raft 写入**：`ReplicationState` 把每个写请求序列化进 braft 日志，
   `on_apply` 落本地 `$RL_` 前缀，再由 `BatchedIndexer` 按集合名哈希分队列异步执行。
6. **匹配分位打包**：`Match::get_match_score` 把
   `unique_words/words_present/typo/proximity/exact` 压进一个 uint64，
   多字段再叠字段权重 —— **源码里没有 BM25，也没有 tf-idf**（见 e02 页取舍）。

GROUP_ORDER = ["A-索引数据结构", "B-倒排与辅助索引", "C-文档模式与存储",
               "D-写入与复制", "E-检索与打分"]。每组 2 篇，共 10 篇。

refs 前缀：`src`（*实现）与 `include`（*声明与内联实现）—— 本库的机制有一半
写在头文件里（`match_score.h` / `topster.h` / `array_base.h` 全是内联实现），
只认 `src/` 会漏掉一半真实落点。
"""

GROUP_ORDER = [
    "A-索引数据结构",
    "B-倒排与辅助索引",
    "C-文档模式与存储",
    "D-写入与复制",
    "E-检索与打分",
]

MECHANISM_SPECS = [
    # ============ A-索引数据结构 ============
    {
        "feature_group": "A-索引数据结构",
        "feature": "compressed-int-arrays",
        "title": "位压缩整数数组与有序集合",
        "page_file": "a01-compressed-int-arrays.md",
        "boundary": "负责 array_base/array/sorted_array 三层整数容器的 FOR 位压缩编码、"
                    "随机访问与增删语义，以及 posted ID 与 offset 的存储形态；"
                    "不负责树结构与词项（A02）、不负责分块链表组织（B01）。",
        "refs": [
            {"path": "include/array_base.h",
             "symbols": ["array_base", "required_bits", "METADATA_OVERHEAD",
                         "FOR_GROWTH_FACTOR", "uncompress"]},
            {"path": "include/array.h",
             "symbols": ["array", "unsorted_append_size_required", "append", "insert",
                         "remove_index"]},
            {"path": "include/sorted_array.h",
             "symbols": ["sorted_array", "sorted_append_size_required", "binary_search_indices",
                         "numFoundOf", "remove_values", "lower_bound_search_bits"]},
            {"path": "src/sorted_array.cpp",
             "symbols": ["append", "indexOf", "numFoundOf", "lower_bound_search"]},
        ],
    },
    {
        "feature_group": "A-索引数据结构",
        "feature": "art-token-tree",
        "title": "自适应基数树与词项索引",
        "page_file": "a02-art-token-tree.md",
        "boundary": "负责 ART 的四种节点布局、前缀压缩、插入/查找/删除，"
                    "以及叶子把「词项 → 文档集合」挂成倒排容器的组织方式；"
                    "不负责模糊匹配的编辑距离算法（E01）、不负责倒排块内部结构（B01）。",
        "refs": [
            {"path": "include/art.h",
             "symbols": ["art_node", "art_node4", "art_node16", "art_node48", "art_node256",
                         "art_leaf", "art_values", "art_tree", "MAX_PREFIX_LEN", "token_leaf"]},
            {"path": "src/art.cpp",
             "symbols": ["art_inserts", "art_insert", "art_search", "find_child",
                         "recursive_insert", "alloc_node", "add_child", "art_topk_iter",
                         "art_iter_prefix"]},
        ],
    },

    # ============ B-倒排与辅助索引 ============
    {
        "feature_group": "B-倒排与辅助索引",
        "feature": "posting-list-blocks",
        "title": "分块倒排表与批量交集",
        "page_file": "b01-posting-list-blocks.md",
        "boundary": "负责 posting_list_t 的块链组织、块分裂与相邻块合并、offset 索引维护，"
                    "以及紧凑倒排与完整倒排之间的阈值转换和多路交集推进；"
                    "不负责整数编码细节（A01）、不负责打分（E02）。",
        "refs": [
            {"path": "include/posting_list.h",
             "symbols": ["posting_list_t", "block_t", "iterator_t", "BLOCK_MAX_ELEMENTS",
                         "split_block", "merge_adjacent_blocks", "get_offsets",
                         "get_exact_matches", "block_intersect", "at_end2", "id_block_map"]},
            {"path": "src/posting_list.cpp",
             "symbols": ["split_block", "merge_adjacent_blocks", "block_of", "new_iterator",
                         "get_exact_matches", "upsert"]},
            {"path": "include/posting.h",
             "symbols": ["posting_t", "compact_posting_list_t", "MAX_BLOCK_ELEMENTS",
                         "COMPACT_LIST_THRESHOLD_LENGTH", "block_intersector_t",
                         "to_expanded_plists"]},
            {"path": "include/array_utils.h",
             "symbols": ["ArrayUtils", "and_scalar", "or_scalar", "exclude_scalar"]},
        ],
    },
    {
        "feature_group": "B-倒排与辅助索引",
        "feature": "filter-facet-index",
        "title": "数值、分面与排序的辅助索引",
        "page_file": "b02-filter-facet-index.md",
        "boundary": "负责 filter/facet/sort 三类查询所依赖的旁路索引：num_tree_t 数值值域索引、"
                    "facet_index_v3 分片哈希表、adi_tree_t 字符串 rank、geo 的 S2 词项索引，"
                    "以及 do_filtering/do_facets 的执行路径；"
                    "不负责主倒排检索（E01）、不负责匹配分（E02）。",
        "refs": [
            {"path": "include/num_tree.h",
             "symbols": ["num_tree_t", "int64map", "insert", "search", "range_inclusive_search"]},
            {"path": "src/num_tree.cpp",
             "symbols": ["insert", "search", "range_inclusive_search"]},
            {"path": "include/adi_tree.h",
             "symbols": ["adi_tree_t", "index", "rank", "NOT_FOUND"]},
            {"path": "include/field.h",
             "symbols": ["filter", "facet", "facet_count_t", "facet_info_t", "sort_by",
                         "parse_filter_query", "extract_num_comparator", "GeoPoint"]},
            {"path": "src/index.cpp",
             "symbols": ["do_filtering", "do_facets", "compute_facet_infos", "facet_token_hash",
                         "compute_facet_stats"]},
        ],
    },

    # ============ C-文档模式与存储 ============
    {
        "feature_group": "C-文档模式与存储",
        "feature": "collection-schema",
        "title": "集合模式与动态字段",
        "page_file": "c01-collection-schema.md",
        "boundary": "负责 field 结构与其校验规则、静态/动态（`.*` 与 auto/regexp）字段的划分、"
                    "集合元数据的序列化与重启装载，以及 doc_id ↔ seq_id 双键映射；"
                    "不负责底层 KV 封装（C02）、不负责写入批处理（D01）。",
        "refs": [
            {"path": "include/field.h",
             "symbols": ["field", "fields_to_json_fields", "json_fields_to_fields", "is_dynamic",
                         "faceted_name", "has_valid_type", "json_field_to_field"]},
            {"path": "include/collection.h",
             "symbols": ["Collection", "COLLECTION_SEARCH_FIELDS_KEY", "COLLECTION_SYMBOLS_TO_INDEX",
                         "COLLECTION_SEPARATORS", "COLLECTION_META_PREFIX", "SEQ_ID_PREFIX",
                         "DOC_ID_PREFIX", "init_index", "parse_dirty_values_option"]},
            {"path": "src/collection.cpp",
             "symbols": ["init_index", "persist_collection_meta", "get_seq_id_key",
                         "get_doc_id_key", "to_doc", "get_meta_key", "get_override_key"]},
            {"path": "include/collection_manager.h",
             "symbols": ["CollectionManager", "init_collection", "get_collection",
                         "DEFAULT_NUM_MEMORY_SHARDS"]},
        ],
    },
    {
        "feature_group": "C-文档模式与存储",
        "feature": "rocksdb-store",
        "title": "RocksDB 存储封装与键布局",
        "page_file": "c02-rocksdb-store.md",
        "boundary": "负责 Store 类对 RocksDB 的连接参数、读写批、迭代与前缀扫描、"
                    "checkpoint 与 reload，以及集合级键前缀如何把一份 KV 空间切成多租户；"
                    "不负责模式语义（C01）、不负责 Raft 日志（D02）。",
        "refs": [
            {"path": "include/store.h",
             "symbols": ["Store", "UInt64AddOperator", "StoreStatus", "batch_write",
                         "get_updates_since", "create_check_point", "reload", "scan_fill",
                         "delete_range", "WAL_ttl_seconds", "disableWAL"]},
            {"path": "src/collection.cpp",
             "symbols": ["get_seq_id_key", "get_doc_id_key", "get_seq_id_collection_prefix",
                         "batch_index"]},
            {"path": "include/collection.h",
             "symbols": ["COLLECTION_META_PREFIX", "SEQ_ID_PREFIX", "DOC_ID_PREFIX",
                         "COLLECTION_NEXT_SEQ_PREFIX", "COLLECTION_OVERRIDE_PREFIX"]},
        ],
    },

    # ============ D-写入与复制 ============
    {
        "feature_group": "D-写入与复制",
        "feature": "batched-indexing",
        "title": "批量索引管线与字段并行写入",
        "page_file": "d01-batched-indexing.md",
        "boundary": "负责一次 import/upsert 从 HTTP 分块落到 `$RL_` 键、按集合名哈希入队、"
                    "按字段维度并行建索引、再回写文档 JSON 的整条管线；"
                    "不负责 Raft 日志复制（D02）、不负责模式校验规则本身（C01）。",
        "refs": [
            {"path": "include/batched_indexer.h",
             "symbols": ["BatchedIndexer", "RAFT_REQ_LOG_PREFIX", "enqueue", "serialize_state",
                         "skip_index", "GC_INTERVAL_SECONDS"]},
            {"path": "src/batched_indexer.cpp",
             "symbols": ["BatchedIndexer::enqueue", "get_collection_name", "populate_skip_index",
                         "persist_applying_index", "serialize_state"]},
            {"path": "src/index.cpp",
             "symbols": ["batch_memory_index", "index_field_in_memory",
                         "validate_and_preprocess", "validate_index_in_memory",
                         "compute_token_offsets_facets"]},
            {"path": "src/collection.cpp",
             "symbols": ["batch_index", "batch_index_in_memory", "index_in_memory"]},
            {"path": "include/index.h",
             "symbols": ["index_record", "index_operation_t", "Index"]},
        ],
    },
    {
        "feature_group": "D-写入与复制",
        "feature": "raft-replication",
        "title": "单主 Raft 复制与快照",
        "page_file": "d02-raft-replication.md",
        "boundary": "负责 ReplicationState 如何把写请求变成 braft 日志、非主节点如何转发、"
                    "快照如何用 RocksDB checkpoint 生成与装载、快照后为何必须补一条 dummy 写；"
                    "不负责日志落到本地后的索引执行（D01）、不负责 KV 封装（C02）。",
        "refs": [
            {"path": "include/raft_server.h",
             "symbols": ["ReplicationState", "ReplicationClosure", "cached_disk_stat_t",
                         "on_apply", "on_snapshot_save", "leader_term", "is_read_caught_up",
                         "refresh_nodes"]},
            {"path": "src/raft_server.cpp",
             "symbols": ["ReplicationState::write", "on_apply", "save_snapshot",
                         "on_snapshot_load", "write_to_leader", "do_dummy_write",
                         "refresh_catchup_status"]},
            {"path": "include/store.h",
             "symbols": ["get_updates_since", "create_check_point", "get_latest_seq_number",
                         "reload"]},
            {"path": "include/batched_indexer.h",
             "symbols": ["serialize_state", "load_state", "pause_mutex"]},
        ],
    },

    # ============ E-检索与打分 ============
    {
        "feature_group": "E-检索与打分",
        "feature": "fuzzy-prefix-search",
        "title": "分词、前缀与模糊纠错检索",
        "page_file": "e01-fuzzy-prefix-search.md",
        "boundary": "负责 Tokenizer 的分隔/索引符号表与 locale 分支、ART 上的 Levenshtein 模糊遍历、"
                    "按词长收敛的 typo 预算，以及候选词组合的枚举与丢弃策略；"
                    "不负责树节点布局（A02）、不负责候选命中后的打分排序（E02）。",
        "refs": [
            {"path": "include/tokenizer.h",
             "symbols": ["Tokenizer", "get_stream_mode", "index_symbols", "separator_symbols",
                         "is_cyrillic", "no_op"]},
            {"path": "src/tokenizer.cpp",
             "symbols": ["Tokenizer::init", "Tokenizer::next", "get_stream_mode", "is_cyrillic",
                         "transliterator"]},
            {"path": "src/art.cpp",
             "symbols": ["art_fuzzy_search", "art_fuzzy_recurse", "fuzzy_search_state",
                         "levenshtein_dist", "art_topk_iter"]},
            {"path": "src/index.cpp",
             "symbols": ["fuzzy_search_fields", "get_bounded_typo_cost", "search_field",
                         "resolve_space_as_typos", "search_across_fields"]},
            {"path": "include/index.h",
             "symbols": ["token_t", "tok_candidates", "TYPO_TOKENS_THRESHOLD",
                         "DROP_TOKENS_THRESHOLD", "COMBINATION_MIN_LIMIT",
                         "COMBINATION_MAX_LIMIT", "FIELD_LIMIT_NUM"]},
        ],
    },
    {
        "feature_group": "E-检索与打分",
        "feature": "match-scoring-ranking",
        "title": "匹配分位打包与排序聚合",
        "page_file": "e02-match-scoring-ranking.md",
        "boundary": "负责 Match 如何把词数/距离/纠错/精确匹配压进 uint64、多字段结果如何聚合成一个"
                    "可比较的分数、排序字段如何归一成 int64 三元组，以及 Topster 的 K 元素堆与分组；"
                    "不负责过滤与分面（B02）、不负责候选枚举（E01）。",
        "refs": [
            {"path": "include/match_score.h",
             "symbols": ["Match", "get_match_score", "TokenOffset", "token_positions_t",
                         "WINDOW_SIZE", "MAX_DISPLACEMENT"]},
            {"path": "include/topster.h",
             "symbols": ["Topster", "KV", "is_greater", "is_smaller", "swapMe", "group_kv_map"]},
            {"path": "src/index.cpp",
             "symbols": ["search_across_fields", "score_results2", "score_results",
                         "compute_sort_scores", "populate_sort_mapping", "search"]},
            {"path": "include/index.h",
             "symbols": ["Index", "search_args", "search_field_t", "override_t",
                         "ARRAY_FACET_DIM"]},
        ],
    },
]
