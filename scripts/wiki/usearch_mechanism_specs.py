# -*- coding: utf-8 -*-
"""usearch 机制清单（v3.0.0-rc.1 tarball，源码锚点 usearch@3.0.0-rc.1）。

盘点范围：`.cache/repos/usearch` 共 650 个文件、约 41.97 万行；
`include/` 94 文件 14.18 万行（核心模板：dense/basic/sequence/shapes/geospatial + utilities）、
`src/` 157 文件 2.12 万行（各 CPU/GPU 特化）、`test/` 66 文件 3.47 万行、
`python/` 16 文件 2.10 万行、`cpp/` 10 文件 5663 行、另有 c/rust/node/java/go/swift 等绑定。

项目定位：**「一个邻近图，横跨 RAM / VRAM / NVMe 的向量检索引擎」**（README 副标题原话）。
与旧版「单一 HNSW 头，simsimd 距离 + fp16/int8 量化」不同，本 tarball 已重构为
**多维模态 × 多驻留层**的模板矩阵：`dense/`、`basic/`、`sequence/`、`shapes/`、`geospatial/`
五类模态，每类都有 `ram_index`、`vram_*_index`、`nvme_index` 三个驻留实现。

三个独有机制面：
1. **批处理即事务**：`ram_index::insert` 用 `dispense_` 一次 CAS 分配一批 ID、`await_turn_`
   按序等待水印，`keyed_.publish(range)` 与 `publish_(range)` 紧邻——读者看到整批或什么都看不到；
   `reserve` 会关闭 dispenser 挡住加载/精修并发。
2. **能力阶梯 + 多标量量化**：`quads_ladder<scalar,caps>` / `highest_kit` 在编译期按 CPU 能力
   选距离核；`nk_dtype_of` 把 f16/bf16/e4m3/e5m2/i8/u8/u4x2/u1x8 映射到 NumKong dtype；
   `u1x8_serial_quads_kit_t` 的 `step_dimensions = 128` 表明显式位量化路径。
3. **遍历即算子**：`a_fold` 概念让 `search` / `search_if` / `multiply` / `attend` / `maxsim`
   共用同一 HNSW 样式的 best-first 图游走，只在 fold 处分叉。

源码锚点：`usearch@3.0.0-rc.1`（VERSION 文件；codeload tarball，无 .git commit）。
"""

GROUP_ORDER = [
    "A-图索引与事务插入",
    "B-距离核与量化",
    "C-检索与过滤遍历",
    "D-持久化与驻留",
    "E-绑定与调度",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-图索引与事务插入",
        "feature": "hnsw-graph",
        "title": "邻近图与批量事务插入",
        "page_file": "a01-hnsw-graph.md",
        "boundary": "负责 RAM 图节点的邻居接线与批量发布；不负责量化、不负责距离核编译。",
        "refs": [
            {"path": "include/usearch/dense/ram_index.hpp",
             "symbols": ["ram_index", "insert", "dispense_", "await_turn_", "publish_", "last_visible_id_",
                         "back_link_neighbors"]},
        ],
    },
    {
        "feature_group": "A-图索引与事务插入",
        "feature": "capacity-growth",
        "title": "容量增长与配置结构",
        "page_file": "a02-capacity-growth.md",
        "boundary": "负责几何/容量/预留配置与 2^10~2^23 分块增长；不负责邻居选择策略。",
        "refs": [
            {"path": "include/usearch/dense/ram_index.hpp",
             "symbols": ["keyed_nodes", "reserve", "non_zero_expansion_factor"]},
            {"path": "include/usearch/dense/types.hpp",
             "symbols": ["geometry_t", "insert_config_t", "search_config_t", "refine_config_t", "reshard_config_t"]},
        ],
    },
    {
        "feature_group": "B-距离核与量化",
        "feature": "quantization-ladder",
        "title": "标量量化与能力阶梯",
        "page_file": "b01-quantization-ladder.md",
        "boundary": "负责 dtype→NumKong 映射与编译期距离核选择；不负责索引结构。",
        "refs": [
            {"path": "include/usearch/dense/types.hpp",
             "symbols": ["nk_dtype_of", "quads_ladder"]},
            {"path": "include/usearch/dense/ram_metric.hpp",
             "symbols": ["highest_kit", "f16_serial_quads_kit_t", "i8_serial_quads_kit_t",
                         "u8_serial_quads_kit_t", "u1x8_serial_quads_kit_t"]},
        ],
    },
    {
        "feature_group": "B-距离核与量化",
        "feature": "simd-distance",
        "title": "SIMD 距离核与扫描评分",
        "page_file": "b02-simd-distance.md",
        "boundary": "负责按 CPU 能力选择距离核与精确扫描的评分路径；不负责图游走。",
        "refs": [
            {"path": "include/usearch/dense/ram_metric.hpp",
             "symbols": ["bf16_haswell_quads_kit_t", "no_tiles_kit_t", "elementwise_ladder"]},
            {"path": "include/usearch/dense/ram_index.hpp",
             "symbols": ["scan_scorer", "quads_scorer", "tiles_scorer"]},
        ],
    },
    {
        "feature_group": "C-检索与过滤遍历",
        "feature": "filtered-search",
        "title": "过滤搜索与扫描回退",
        "page_file": "c01-filtered-search.md",
        "boundary": "负责谓词过滤与 scan_k 精确回退；不负责插入接线。",
        "refs": [
            {"path": "include/usearch/dense/ram_index.hpp",
             "symbols": ["search", "search_if", "walk_", "scan_if_", "predicate_fold", "ask_quad", "settle_predicate"]},
            {"path": "include/usearch/dense/types.hpp", "symbols": ["search_config_t", "synchronization_t"]},
        ],
    },
    {
        "feature_group": "C-检索与过滤遍历",
        "feature": "multi-vector-batch",
        "title": "多向量批算子与聚类式折叠",
        "page_file": "c02-multi-vector-batch.md",
        "boundary": "负责 multiply/attend/maxsim 这类把游走结果折叠成张量的算子；不负责持久化。",
        "refs": [
            {"path": "include/usearch/dense/ram_index.hpp",
             "symbols": ["multiply", "attend", "indexer_heads"]},
            {"path": "include/usearch/dense/ram_indexes.hpp", "symbols": ["maxsim"]},
            {"path": "include/usearch/dense/vram_index.hpp", "symbols": ["vram_attend_t", "vram_maxsim_t"]},
        ],
    },
    {
        "feature_group": "D-持久化与驻留",
        "feature": "io-checkpoint",
        "title": "检查点保存与加载计划",
        "page_file": "d01-io-checkpoint.md",
        "boundary": "负责 monolith/分片检查点计划与原子提交；不负责 NVMe 设备驱动。",
        "refs": [
            {"path": "include/usearch/dense/shard_checkpoints.hpp",
             "symbols": ["save", "load", "finish", "part_column_sources_t"]},
            {"path": "include/usearch/basic/shard_checkpoints.hpp",
             "symbols": ["shard_columns", "save_plan_t", "load_plan_t"]},
        ],
    },
    {
        "feature_group": "D-持久化与驻留",
        "feature": "nvme-residency",
        "title": "NVMe 驻留与异步 IO 队列",
        "page_file": "d02-nvme-residency.md",
        "boundary": "负责绕过页缓存的设备队列与图游走预取；不负责 RAM 插入事务。",
        "refs": [
            {"path": "include/usearch/utilities/nvme_device.hpp",
             "symbols": ["io_queue_variant", "nvme_executor", "io_buffers", "file_medium_t"]},
            {"path": "include/usearch/utilities/nvme_walks.hpp",
             "symbols": ["query_walker", "nvme_shard_locators", "nvme_reads_t", "nvme_flight"]},
            {"path": "include/usearch/dense/nvme_index.hpp", "symbols": ["nvme_index", "walk_t"]},
        ],
    },
    {
        "feature_group": "E-绑定与调度",
        "feature": "python-binding",
        "title": "Python 绑定与异步执行器",
        "page_file": "e01-python-binding.md",
        "boundary": "负责 Python 类型桩、DEFERRED 轮询与执行器接口；不负责 C++ 索引内部。",
        "refs": [
            {"path": "python/usearch/lib.pyi",
             "symbols": ["DenseIndex", "DenseBatch", "DenseCursor", "DenseSearchStream", "Deferred", "On"]},
            {"path": "python/usearch/__init__.py", "symbols": ["_settled", "Status", "DEFERRED"]},
        ],
    },
    {
        "feature_group": "E-绑定与调度",
        "feature": "cpp-sdk",
        "title": "C++ SDK 的接收器与竞技场",
        "page_file": "e02-cpp-sdk.md",
        "boundary": "负责 RAII 句柄、三种完成模式与 arena 输出；不负责 Python 专属轮询。",
        "refs": [
            {"path": "cpp/usearch/dense_index.hpp",
             "symbols": ["dense_index", "dense_index_t", "deferrable", "on", "deferred", "value_lookup_t"]},
            {"path": "cpp/usearch/types.hpp", "symbols": ["executor_t", "arena_t", "answered_", "owner", "plan"]},
        ],
    },
]
