# -*- coding: utf-8 -*-
"""机制清单：lancedb（向量数据库，Rust 核心 + Python/Node 绑定，底层 Lance 列存）。

盘点范围：`.cache/repos/lancedb` 中 `rust/` 192 个 rs 文件约 18.76 万行、
`python/` 261 个 py 文件约 16.27 万行；核心机制集中在
`rust/lancedb/src/table/`（版本、分片、索引构建、过滤扫描、事务、合并）、
`rust/lancedb/src/index/`（向量/标量索引 builder）、`rust/lancedb/src/query/`（混合检索），
`rust/lancedb/src/embeddings.rs` 与 `python/python/lancedb/embeddings/registry.py`
（embedding 注册），`rust/lancedb/src/catalog.rs` / `database/namespace.rs`（catalog 与命名空间）。

项目定位：LanceDB 是「为检索而生的数据库」——嵌入式（Embedded，进程内）与
Enterprise（服务端集群）两种形态，Rust 核心以 Lance 列存格式为底座，把
向量检索、全文检索、过滤与版本管理统一在同一份版本化数据集之上。

三个独有机制面：
1. **版本化数据集 + 一致性包装器**：`DatasetConsistencyWrapper` 用
   `ConsistencyMode`（Lazy/Strong/Eventual）与 `pinned_version` 把「跟随最新」
   与「钉住历史版本（时间旅行）」做成可切换状态，`checkout` / `restore` 让
   历史版本可读写；`TableDelta` 用 Lance `Transaction` 序列表达版本间差异。
2. **Builder 驱动的多族索引**：`IvfFlatIndexBuilder` / `IvfPqIndexBuilder` /
   `IvfHnswPqIndexBuilder` 等把 IVF 分区、PQ 量化、HNSW 图组合成索引族；
   `IndexType` 统一枚举向量（Ivf*）、标量（BTree/Bitmap/…）、FTS 与插件索引。
3. **双路召回 + RRF 融合**：`full_text_search` 声明 BM25 排序的倒排检索，
   `execute_hybrid` 把向量与全文两路结果 `rank` + `normalize_scores` 后交给
   `RRFReranker`（1/(k+rank)，k 默认 60）融合；`prefilter` 与 `refine_factor`
   分别控制过滤时机与精排候选放大。

源码锚点：`lancedb@codeload-tarball`（`.cache/repos/lancedb`，无 .git 目录，1571 文件），
元数据来自 catalog（repo https://github.com/lancedb/lancedb）。
"""

GROUP_ORDER = [
    "A-存储与版本",
    "B-索引家族",
    "C-检索能力",
    "D-查询执行",
    "E-事务与编目",
]

MECHANISM_SPECS = [
    # ============ A-存储与版本 ============
    {
        "feature_group": "A-存储与版本",
        "feature": "columnar-format",
        "title": "版本化列存与一致性包装",
        "page_file": "a01-columnar-format.md",
        "boundary": "负责把 Lance 版本化数据集包装成可切换一致性策略的表句柄；"
                    "不负责索引构建、不负责查询执行。",
        "refs": [
            {"path": "rust/lancedb/src/table/dataset.rs",
             "symbols": ["DatasetConsistencyWrapper", "DatasetState", "ConsistencyMode",
                         "pinned_version", "new_latest", "get", "update"]},
            {"path": "rust/lancedb/src/table.rs",
             "symbols": ["version_as_of", "checkout_as_of", "manifest", "FragmentStatistics"]},
        ],
    },
    {
        "feature_group": "A-存储与版本",
        "feature": "version-time-travel",
        "title": "版本、时间旅行与差异",
        "page_file": "a02-version-time-travel.md",
        "boundary": "负责版本的列举、签出、恢复与两版本间差异计算；"
                    "不负责底层事务提交、不负责索引。",
        "refs": [
            {"path": "rust/lancedb/src/table.rs",
             "symbols": ["checkout", "restore", "list_versions", "version_as_of", "Version",
                         "create_branch", "checkout_branch_version"]},
            {"path": "rust/lancedb/src/table/dataset.rs",
             "symbols": ["new_time_travel", "as_time_travel", "time_travel_version", "as_latest",
                         "ConsistencyMode", "new_snapshot"]},
            {"path": "rust/lancedb/src/table/delta.rs",
             "symbols": ["TableDelta", "Transaction", "list_transactions"]},
        ],
    },

    # ============ B-索引家族 ============
    {
        "feature_group": "B-索引家族",
        "feature": "vector-index",
        "title": "向量索引家族与参数",
        "page_file": "b01-vector-index.md",
        "boundary": "负责定义 IVF/PQ/HNSW 组合索引的 builder 与参数；"
                    "不负责索引落盘构建、不负责查询期选择。",
        "refs": [
            {"path": "rust/lancedb/src/index/vector.rs",
             "symbols": ["VectorIndex", "IvfFlatIndexBuilder", "IvfSqIndexBuilder",
                         "IvfPqIndexBuilder", "IvfHnswPqIndexBuilder", "num_partitions",
                         "num_sub_vectors", "ef_construction", "sample_rate"]},
            {"path": "rust/lancedb/src/index.rs",
             "symbols": ["IndexType", "IvfPq", "IvfHnswPq", "IndexBuilder"]},
        ],
    },
    {
        "feature_group": "B-索引家族",
        "feature": "index-build",
        "title": "索引构建与类型解析",
        "page_file": "b02-index-build.md",
        "boundary": "负责把用户侧 Index 枚举解析成 Lance 参数并发布新版本；"
                    "不负责训练算法本身、不负责执行查询。",
        "refs": [
            {"path": "rust/lancedb/src/table/create_index.rs",
             "symbols": ["prepare_index", "build_index", "guarded_index_name",
                         "make_index_params", "resolve_index_field", "get_index_type_for_field",
                         "load_indices", "IndexType"]},
            {"path": "rust/lancedb/src/index/scalar.rs",
             "symbols": ["BTreeIndexBuilder", "FtsIndexBuilder", "FullTextSearchQuery"]},
        ],
    },

    # ============ C-检索能力 ============
    {
        "feature_group": "C-检索能力",
        "feature": "fts",
        "title": "全文检索与倒排索引",
        "page_file": "c01-fts.md",
        "boundary": "负责 BM25 全文检索的索引参数、查询表达与 UDTF 接入；"
                    "不负责向量检索、不负责结果融合。",
        "refs": [
            {"path": "rust/lancedb/src/index/scalar.rs",
             "symbols": ["FtsIndexBuilder", "InvertedIndexParams", "FullTextSearchQuery",
                         "BTreeIndexBuilder"]},
            {"path": "rust/lancedb/src/table/datafusion/udtf/fts.rs",
             "symbols": ["FtsTableFunction", "parse_fts_query", "FullTextSearchQuery",
                         "to_json", "from_json"]},
            {"path": "rust/lancedb/src/query.rs",
             "symbols": ["full_text_search", "BM25"]},
        ],
    },
    {
        "feature_group": "C-检索能力",
        "feature": "embedding-registry",
        "title": "Embedding 函数注册与注入",
        "page_file": "c02-embedding-registry.md",
        "boundary": "负责 embedding 函数的注册、发现与写入/查询期注入；"
                    "不负责模型推理实现、不负责索引。",
        "refs": [
            {"path": "rust/lancedb/src/embeddings.rs",
             "symbols": ["EmbeddingFunction", "EmbeddingRegistry", "MemoryRegistry",
                         "MaybeEmbedded", "EmbeddingDefinition", "compute_source_embeddings",
                         "compute_query_embeddings"]},
            {"path": "python/python/lancedb/embeddings/registry.py",
             "symbols": ["EmbeddingFunctionRegistry", "register", "get_registry",
                         "list_functions", "parse_functions"]},
        ],
    },

    # ============ D-查询执行 ============
    {
        "feature_group": "D-查询执行",
        "feature": "filter-scan",
        "title": "过滤、下推与扫描计划",
        "page_file": "d01-filter-scan.md",
        "boundary": "负责把 SQL/表达式过滤下推到扫描器并控制预过滤与精排；"
                    "不负责索引构建、不负责融合排序。",
        "refs": [
            {"path": "rust/lancedb/src/query.rs",
             "symbols": ["QueryBase", "only_if", "prefilter", "refine_factor", "QueryFilter"]},
            {"path": "rust/lancedb/src/table/query.rs",
             "symbols": ["create_plan", "configure_scanner", "execute_query", "filter_to_sql",
                         "uses_sql_subquery_filter"]},
            {"path": "rust/lancedb/src/expr/sql.rs",
             "symbols": ["canonicalize_sql_predicate", "expr_to_sql_string", "PredicateDialect"]},
        ],
    },
    {
        "feature_group": "D-查询执行",
        "feature": "hybrid",
        "title": "混合检索与 RRF 融合",
        "page_file": "d02-hybrid.md",
        "boundary": "负责向量与全文两路结果的归一化、排名与融合；"
                    "不负责单路召回的执行、不负责过滤下推。",
        "refs": [
            {"path": "rust/lancedb/src/query/hybrid.rs",
             "symbols": ["rank", "normalize_scores", "query_schemas", "empty_fts_schema",
                         "empty_vec_schema"]},
            {"path": "rust/lancedb/src/rerankers/rrf.rs",
             "symbols": ["RRFReranker", "Reranker", "rerank_hybrid"]},
            {"path": "rust/lancedb/src/query.rs",
             "symbols": ["execute_hybrid", "run_hybrid", "full_text_search"]},
        ],
    },

    # ============ E-事务与编目 ============
    {
        "feature_group": "E-事务与编目",
        "feature": "transaction-concurrency",
        "title": "事务提交与并发写",
        "page_file": "e01-transaction-concurrency.md",
        "boundary": "负责写操作如何提交新版本并在并发下保持句柄一致；"
                    "不负责查询规划、不负责目录服务。",
        "refs": [
            {"path": "rust/lancedb/src/table/dataset.rs",
             "symbols": ["update", "ensure_mutable", "pinned_version", "ConsistencyMode"]},
            {"path": "rust/lancedb/src/table/merge.rs",
             "symbols": ["MergeInsertBuilder", "execute_merge_insert", "retries", "MergeResult"]},
            {"path": "rust/lancedb/src/table/delta.rs",
             "symbols": ["TableDelta", "Transaction", "read_range_history"]},
        ],
    },
    {
        "feature_group": "E-事务与编目",
        "feature": "catalog-namespace",
        "title": "Catalog 与命名空间",
        "page_file": "e02-catalog-namespace.md",
        "boundary": "负责数据库/命名空间的分层编目与下推能力协商；"
                    "不负责表内版本、不负责索引与查询。",
        "refs": [
            {"path": "rust/lancedb/src/catalog.rs",
             "symbols": ["Catalog", "CatalogConnection", "CreateDatabaseRequest",
                         "DropDatabaseRequest"]},
            {"path": "rust/lancedb/src/database/namespace.rs",
             "symbols": ["LanceNamespaceDatabase", "NamespaceClientPushdownOperation",
                         "table_freshness", "from_namespace_client"]},
        ],
    },
]
