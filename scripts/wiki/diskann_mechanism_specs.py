# -*- coding: utf-8 -*-
"""DiskANN3 机制清单（Rust，Microsoft DiskANN）。

盘点范围：`.cache/repos/diskann` codeload tarball，1493 文件、880 个 .rs、
约 30.91 万行 Rust。主力 crate：`diskann-quantization/` 144 文件/6.13 万行、
`diskann/` 86 文件/3.52 万行、`diskann-inmem/` 63 文件/2.84 万行、
`diskann-wide/` 104 文件/2.76 万行、`diskann-providers/` 77 文件/2.54 万行、
`diskann-disk/` 85 文件/1.88 万行、`diskann-label-filter/` 50 文件/1.27 万行、
`diskann-bftree/` 7 文件/0.58 万行、`diskann-garnet/` 11 文件/1.33 万行。

项目定位：DiskANN3 是**可组合的向量索引库**——核心算法（`diskann`）只依赖
`DataProvider` trait，存储层由 provider 决定（内存 / SSD / BfTree / Garnet KV）。
三个独有机制面：

- **Vamana 图构建与 PiPNN 无搜索建图**：`graph/config` 的 `PruneKind` /
  `robust_prune` 与 `graph/pipnn` 的三步（重叠叶 → 叶内近邻 → RobustPrune）；
- **磁盘索引的 PQ + graph on SSD**：`diskann-disk` 用搜索期 PQ 压缩、扇区对齐读取、
  批加载 + 缓存把 Vamana 图放到 SSD 上；
- **实时更新与并发**：`diskann-inmem` 用 epoch-based reclamation (`Registry` /
  `ReadGuard` / `Retire` / `try_advance`) 与 striped locks 支撑无合并更新。

源码锚点：`diskann@967d8fa9b`（codeload tarball，无 .git 元数据；commit 由
主 agent 提供；README 版本 0.63.0）。所有 symbols 已用词边界正则逐文件验证。

GROUP_ORDER：A 图构建 / B 搜索参数 / C 存储与 IO / D 并发与更新 / E 生态绑定。
"""

GROUP_ORDER = [
    "A-图构建与量化",
    "B-搜索与过滤",
    "C-磁盘与IO",
    "D-内存与并发",
    "E-存储后端与绑定",
]

MECHANISM_SPECS = [
    # ============ A-图构建与量化 ============
    {
        "feature_group": "A-图构建与量化",
        "feature": "vamana-build-config",
        "title": "Vamana 图构建参数与剪枝规则",
        "page_file": "a01-vamana-build-config.md",
        "boundary": "负责 Vamana 邻接表的度/alpha/剪枝策略配置与校验；不负责搜索参数、不负责 provider。",
        "refs": [
            {"path": "diskann/src/graph/config/mod.rs",
             "symbols": ["Config", "PruneKind", "IntraBatchCandidates", "MaxDegree", "TriangleInequality", "Occluding"]},
            {"path": "diskann/src/graph/internal/prune.rs",
             "symbols": ["robust_prune", "SortedNeighbors", "occlude_factor", "force_saturate"]},
        ],
    },
    {
        "feature_group": "A-图构建与量化",
        "feature": "pipnn-quantization",
        "title": "PiPNN 无搜索建图与量化体系",
        "page_file": "a02-pipnn-quantization.md",
        "boundary": "负责无搜索的三步建图与 PQ/SQ/MinMax 量化训练；不负责磁盘布局、不负责在线搜索。",
        "refs": [
            {"path": "diskann/src/graph/pipnn/mod.rs",
             "symbols": ["build_graph", "Rows", "Dataset", "Backend", "Kernels", "leaf_k", "c_max", "p_samp", "fanout", "max_depth"]},
            {"path": "diskann-quantization/src/product/train.rs",
             "symbols": ["LightPQTrainingParameters", "TrainQuantizer", "ncenters", "lloyds_reps", "BasicTable"]},
            {"path": "diskann-quantization/src/scalar/train.rs",
             "symbols": ["ScalarQuantizationParameters", "standard_deviations", "train"]},
        ],
    },

    # ============ B-搜索与过滤 ============
    {
        "feature_group": "B-搜索与过滤",
        "feature": "search-params",
        "title": "KNN 搜索的 L 与 beam width",
        "page_file": "b01-search-params.md",
        "boundary": "负责 beam search 的 L/beam width 参数与 scratch 管理；不负责建图、不负责磁盘 IO。",
        "refs": [
            {"path": "diskann/src/graph/search/knn_search.rs",
             "symbols": ["Knn", "BeamWidthZero", "LZero", "l_value", "beam_width", "SearchStats"]},
            {"path": "diskann/src/graph/search/scratch.rs",
             "symbols": ["SearchScratch", "PriorityQueueConfiguration", "Fixed", "Resizable", "beam_nodes"]},
        ],
    },
    {
        "feature_group": "B-搜索与过滤",
        "feature": "filtered-search",
        "title": "标签过滤与自适应 L 搜索",
        "page_file": "b02-filtered-search.md",
        "boundary": "负责谓词解析、倒排索引与 inline beta/adaptive-L 搜索；不负责图构建、不负责磁盘布局。",
        "refs": [
            {"path": "diskann-label-filter/src/parser/query_parser.rs",
             "symbols": ["ALLOWED_DEPTH_LIMIT", "QueryFilterError", "get_value_by_path", "parse_query_filter"]},
            {"path": "diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs",
             "symbols": ["GenericIndex", "reverse_key", "PostingList"]},
            {"path": "diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs",
             "symbols": ["InlineBetaStrategy", "InlineBetaComputer", "beta", "FilterResults"]},
            {"path": "diskann/src/graph/search/inline_filter_search.rs",
             "symbols": ["AdaptiveL", "InlineFilterSearch", "sample_count", "scale_factor"]},
        ],
    },

    # ============ C-磁盘与IO ============
    {
        "feature_group": "C-磁盘与IO",
        "feature": "disk-index-pipeline",
        "title": "磁盘索引构建流水线",
        "page_file": "c01-disk-index-pipeline.md",
        "boundary": "负责 PQ 训练/压缩、Vamana 内存建图、扇区化落盘的组合；不负责在线查询、不负责 provider 实现。",
        "refs": [
            {"path": "diskann-disk/src/build/builder/build.rs",
             "symbols": ["DiskIndexBuilder", "MergedVamanaIndexBuilder", "determine_build_strategy"]},
            {"path": "diskann-disk/src/build/configuration/disk_index_build_config.rs",
             "symbols": ["CommonBuildConfig", "VamanaBuildConfig", "DiskIndexBuildConfig", "MemoryBudget"]},
            {"path": "diskann-disk/src/storage/quant/pq/pq_generation.rs",
             "symbols": ["PQGeneration", "PQGenerationContext", "generate_pq_pivots", "TransposedTable"]},
        ],
    },
    {
        "feature_group": "C-磁盘与IO",
        "feature": "disk-io-cache",
        "title": "磁盘图读取与缓存层",
        "page_file": "c02-disk-io-cache.md",
        "boundary": "负责 SSD 图的对齐读取、批加载、节点缓存与 PQ scratch；不负责建图、不负责量化训练。",
        "refs": [
            {"path": "diskann-disk/src/search/provider/disk_vertex_provider.rs",
             "symbols": ["DiskVertexProvider", "centroid_vertex_id", "vector_buf", "max_batch_size", "loaded_nodes"]},
            {"path": "diskann-disk/src/search/provider/cached_disk_vertex_provider.rs",
             "symbols": ["CachedDiskVertexProvider", "filter_cached_nodes"]},
            {"path": "diskann-disk/src/data_model/cache.rs",
             "symbols": ["Cache", "mapping", "capacity"]},
            {"path": "diskann-disk/src/search/provider/aligned_file_reader/traits/aligned_file_reader.rs",
             "symbols": ["AlignedFileReader", "Alignment"]},
            {"path": "diskann-disk/src/search/pq/pq_scratch.rs",
             "symbols": ["PQScratch", "aligned_pqtable_dist_scratch", "aligned_pq_coord_scratch"]},
        ],
    },

    # ============ D-内存与并发 ============
    {
        "feature_group": "D-内存与并发",
        "feature": "inmem-epoch",
        "title": "内存索引与 epoch 回收",
        "page_file": "d01-inmem-epoch.md",
        "boundary": "负责内存图的 Representation/Provider 与 epoch-based reclamation；不负责磁盘 IO、不负责搜索参数。",
        "refs": [
            {"path": "diskann-inmem/src/lib.rs",
             "symbols": ["Provider", "Context", "Strategy"]},
            {"path": "diskann-inmem/src/epoch.rs",
             "symbols": ["Registry", "ReadGuard", "WriteGuard", "Retire", "try_advance"]},
            {"path": "diskann-inmem/src/repr/mod.rs",
             "symbols": ["Representation", "RepresentationConfig", "retire", "read_guard"]},
        ],
    },
    {
        "feature_group": "D-内存与并发",
        "feature": "concurrent-build",
        "title": "并发批量插入与删除",
        "page_file": "d02-concurrent-build.md",
        "boundary": "负责 multi-insert 的三阶段并发、minibatch 上限与原地删除；不负责 EBR 原语、不负责磁盘构建。",
        "refs": [
            {"path": "diskann/src/graph/index.rs",
             "symbols": ["DiskANNIndex", "multi_insert", "max_minibatch_par", "DynamicBalancer", "InplaceDeleteMethod", "ConsolidateKind"]},
            {"path": "diskann/src/graph/glue.rs",
             "symbols": ["SearchStrategy", "InsertStrategy", "PruneStrategy", "SearchAccessor", "PruneAccessor", "InplaceDeleteStrategy"]},
            {"path": "diskann/src/provider.rs",
             "symbols": ["DataProvider", "SetElement", "Delete", "HasId", "ExecutionContext"]},
        ],
    },

    # ============ E-存储后端与绑定 ============
    {
        "feature_group": "E-存储后端与绑定",
        "feature": "bftree-provider",
        "title": "BfTree 与可组合 Provider",
        "page_file": "e01-bftree-provider.md",
        "boundary": "负责 BfTree 支撑的异步索引存储与 provider 抽象；不负责图算法、不负责 Garnet FFI。",
        "refs": [
            {"path": "diskann/src/provider.rs",
             "symbols": ["DataProvider", "SetElement", "NeighborAccessor"]},
            {"path": "diskann-bftree/src/lib.rs",
             "symbols": ["BfTreeId", "NoStore", "Config"]},
            {"path": "diskann-bftree/src/provider.rs",
             "symbols": ["BfTreeProvider", "BfTreeProviderParameters", "FullPrecision", "Quantized", "StripedLocks"]},
            {"path": "diskann-bftree/src/quant.rs",
             "symbols": ["SphericalQuantizer"]},
        ],
    },
    {
        "feature_group": "E-存储后端与绑定",
        "feature": "ffi-bindings",
        "title": "Garnet FFI 与 Python/C 绑定边界",
        "page_file": "e02-ffi-bindings.md",
        "boundary": "负责 extern C 导出表、回调与索引生命周期；不负责索引算法、不负责 BfTree 实现。",
        "refs": [
            {"path": "diskann-garnet/src/lib.rs",
             "symbols": ["create_index", "search_vector", "insert", "drop_index", "IndexState", "ADAPTIVE_L_SAMPLES"]},
            {"path": "diskann-garnet/src/garnet.rs",
             "symbols": ["ReadCallback", "WriteCallback", "DeleteCallback", "FilterCallback"]},
            {"path": "diskann-garnet/docs/ffi-design.rs",
             "symbols": ["create_index", "search_vector", "import_term"]},
        ],
    },
]
