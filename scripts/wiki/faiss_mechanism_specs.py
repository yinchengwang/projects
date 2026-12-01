# -*- coding: utf-8 -*-
"""faiss 机制清单（wiki 生产项目）。

盘点范围：`.cache/repos/faiss` 浅克隆（`ee640eefc8a46e241d0d374c23ff5e4d90ce6ce7`），
仓内约 1240 个文件；源码主体在 `faiss/`（606 文件 / 约 18.7 万行 C++/CUDA/头），
其中 `faiss/impl/` 185 文件 / 6.2 万行、`faiss/` 根 124 文件 / 4.3 万行、
`faiss/gpu/` 137 文件 / 3.2 万行、`faiss/utils/` 94 文件 / 2.6 万行、
`faiss/invlists/` 14 文件 / 4593 行。另有 `tests/` 167 文件 / 6.5 万行。

faiss 是 Meta 开源的**向量相似性检索库**：把「高维向量 → 近似最近邻」做成
一套可组合的 Index 抽象类族。三个独有机制面：

- **IVF（倒排文件）**：`Level1Quantizer` + `IndexIVF` 把空间用 k-means 粗量化器
  切成 `nlist` 个桶，查询只探 `nprobe` 个桶；`InvertedLists` 家族负责桶的存储
  （内存数组 / 磁盘 mmap / 分层组合），`SearchParametersIVF` 暴露一整套探针与预算旋钮。
- **PQ（乘积量化）与量化器家族**：`ProductQuantizer` 把 d 维切成 M 个子空间各自
  k-means（`dsub = d/M`、`ksub = 2^nbits`、`code_size = ceil(nbits*M/8)`），
  `IndexPQ` 用 ADC 查表算近似距离；`ScalarQuantizer` 提供 Lloyd-Max 标量量化。
- **HNSW 图索引**：`HNSW` 用 `random_level` / `set_default_probas` 生成层级，
  `add_links_starting_from` + `shrink_neighbor_list` 用「邻居的邻居更近就剔除」的
  启发式连边，搜索时 `MinimaxHeap` 维护候选与结果两个堆，`efSearch` 控制扩展预算。

此外还有 `index_factory` 的字符串工厂、`read_index` / `write_index` 的 fourcc 序列化、
`IndexIDMap` / `IndexShards` / `IndexRefine` 组合器以及 `GpuIndexIVFPQ` 的
预计算表 GPU 路径。所有 refs 的符号均已用脚本按词边界在对应源码文件内验证。

源码锚点：`faiss@ee640eef`（`.cache/repos/faiss`）。
"""

GROUP_ORDER = [
    "A-索引抽象与暴力检索",
    "B-IVF 倒排与聚类",
    "C-量化与压缩",
    "D-图索引与组合器",
    "E-序列化与加速",
]

MECHANISM_SPECS = [
    # ============ A-索引抽象与暴力检索 ============
    {
        "feature_group": "A-索引抽象与暴力检索",
        "feature": "index-interface",
        "title": "索引接口与字符串工厂",
        "page_file": "a01-index-interface.md",
        "boundary": "负责定义 Index 的统一 add/train/search 契约与用工厂字符串装配复合索引；"
                    "不负责具体距离计算、不负责索引存储。",
        "refs": [
            {"path": "faiss/Index.h",
             "symbols": ["Index", "SearchParameters", "MetricType", "search", "METRIC_L2"]},
            {"path": "faiss/index_factory.cpp",
             "symbols": ["index_factory", "re_match", "find_matching_parentheses"]},
        ],
    },
    {
        "feature_group": "A-索引抽象与暴力检索",
        "feature": "flat-distance",
        "title": "扁平索引与距离计算",
        "page_file": "a02-flat-distance.md",
        "boundary": "负责精确 kNN 的距离堆与 SIMD 距离函数；"
                    "不负责压缩、不负责分区。",
        "refs": [
            {"path": "faiss/IndexFlat.cpp",
             "symbols": ["IndexFlat", "IndexFlatCodes", "knn_L2sqr", "float_maxheap_array_t"]},
            {"path": "faiss/IndexFlatCodes.cpp",
             "symbols": ["IndexFlatCodes", "add_sa_codes", "reconstruct"]},
        ],
    },

    # ============ B-IVF 倒排与聚类 ============
    {
        "feature_group": "B-IVF 倒排与聚类",
        "feature": "ivf-partition",
        "title": "IVF 倒排分区与搜索预算",
        "page_file": "b01-ivf-partition.md",
        "boundary": "负责把向量分到 nlist 个倒排桶并按 nprobe 检索；"
                    "不负责桶内如何压缩、不负责聚类训练。",
        "refs": [
            {"path": "faiss/IndexIVF.h",
             "symbols": ["Level1Quantizer", "IndexIVFInterface", "SearchParametersIVF",
                         "search_preassigned", "nprobe"]},
            {"path": "faiss/IndexIVF.cpp",
             "symbols": ["IndexIVF", "search1", "quantizer", "get_InvertedListScanner"]},
            {"path": "faiss/invlists/InvertedLists.h",
             "symbols": ["InvertedLists", "ArrayInvertedLists", "ScopedCodes", "ScopedIds"]},
        ],
    },
    {
        "feature_group": "B-IVF 倒排与聚类",
        "feature": "clustering-kmeans",
        "title": "k-means 聚类与粗量化器训练",
        "page_file": "b02-clustering-kmeans.md",
        "boundary": "负责粗量化器与 PQ 子空间的 k-means 训练；"
                    "不负责查询时的桶扫描、不负责结果重排。",
        "refs": [
            {"path": "faiss/Clustering.cpp",
             "symbols": ["Clustering", "train_impl", "post_process_centroids",
                         "max_points_per_centroid"]},
            {"path": "faiss/IndexIVFFlat.cpp",
             "symbols": ["IndexIVFFlat", "by_residual", "search_preassigned"]},
        ],
    },

    # ============ C-量化与压缩 ============
    {
        "feature_group": "C-量化与压缩",
        "feature": "product-quantization",
        "title": "乘积量化与 ADC 检索",
        "page_file": "c01-product-quantization.md",
        "boundary": "负责把向量切成 M 段做子空间量化并用查表近似距离；"
                    "不负责分区、不负责精确距离重排。",
        "refs": [
            {"path": "faiss/impl/ProductQuantizer.cpp",
             "symbols": ["ProductQuantizer", "compute_code", "decode",
                         "set_derived_values", "train"]},
            {"path": "faiss/IndexPQ.cpp",
             "symbols": ["IndexPQ", "ST_PQ", "search_core_polysemous"]},
        ],
    },
    {
        "feature_group": "C-量化与压缩",
        "feature": "scalar-quantization",
        "title": "标量量化与 Lloyd-Max 码本",
        "page_file": "c02-scalar-quantization.md",
        "boundary": "负责逐维度标量量化（8bit/fp16/bf16 等）与码本训练；"
                    "不负责乘积分解、不负责图连接。",
        "refs": [
            {"path": "faiss/impl/ScalarQuantizer.cpp",
             "symbols": ["ScalarQuantizer", "kLloydMaxCentroids1", "QT_8bit"]},
            {"path": "faiss/IndexScalarQuantizer.cpp",
             "symbols": ["IndexScalarQuantizer", "sa_encode", "select_InvertedListScanner"]},
        ],
    },

    # ============ D-图索引与组合器 ============
    {
        "feature_group": "D-图索引与组合器",
        "feature": "hnsw-graph",
        "title": "HNSW 分层可导航小世界图",
        "page_file": "d01-hnsw-graph.md",
        "boundary": "负责多层图的连边与束搜索；"
                    "不负责量化压缩、不负责序列化布局。",
        "refs": [
            {"path": "faiss/impl/HNSW.cpp",
             "symbols": ["HNSW", "random_level", "set_default_probas",
                         "neighbor_range", "search_level_0"]},
            {"path": "faiss/IndexHNSW.cpp",
             "symbols": ["IndexHNSW", "efSearch", "efConstruction"]},
            {"path": "faiss/impl/hnsw/MinimaxHeap.h",
             "symbols": ["MinimaxHeap", "MinimaxHeapT"]},
        ],
    },
    {
        "feature_group": "D-图索引与组合器",
        "feature": "refine-composite",
        "title": "重排与索引组合器",
        "page_file": "d02-refine-composite.md",
        "boundary": "负责两阶段重排、ID 映射与分片/复制组合；"
                    "不负责底层索引算法、不负责落盘格式。",
        "refs": [
            {"path": "faiss/IndexRefine.cpp",
             "symbols": ["IndexRefine", "k_factor", "reorder_2_heaps", "refine_index"]},
            {"path": "faiss/IndexIDMap.cpp",
             "symbols": ["IndexIDMap", "add_with_ids", "id_map"]},
            {"path": "faiss/IndexShards.cpp",
             "symbols": ["IndexShards", "syncWithSubIndexes", "successive_ids"]},
        ],
    },

    # ============ E-序列化与加速 ============
    {
        "feature_group": "E-序列化与加速",
        "feature": "index-io",
        "title": "索引序列化与 mmap 加载",
        "page_file": "e01-index-io.md",
        "boundary": "负责用 fourcc 标签把索引/量化器/倒排表写入字节流并恢复；"
                    "不负责索引算法、不负责 GPU 显存分配。",
        "refs": [
            {"path": "faiss/impl/index_write.cpp",
             "symbols": ["write_index", "write_ivf_header", "fourcc"]},
            {"path": "faiss/impl/index_read.cpp",
             "symbols": ["read_index", "fourcc_inv_printable", "read_index_up"]},
            {"path": "faiss/index_io.h",
             "symbols": ["read_index", "write_index", "IO_FLAG_MMAP_IFC"]},
        ],
    },
    {
        "feature_group": "E-序列化与加速",
        "feature": "gpu-index",
        "title": "GPU IVFPQ 与预计算表",
        "page_file": "e02-gpu-index.md",
        "boundary": "负责把 IVFPQ 搬到 GPU 并用预计算表加速扫描；"
                    "不负责 CPU 聚类训练、不负责序列化格式。",
        "refs": [
            {"path": "faiss/gpu/GpuIndexIVFPQ.cu",
             "symbols": ["GpuIndexIVFPQ", "verifyPQSettings_", "setPrecomputedCodes", "copyFrom"]},
            {"path": "faiss/gpu/impl/IVFPQ.cu",
             "symbols": ["IVFPQ", "precomputedCodes_", "searchImpl_"]},
        ],
    },
]
