# -*- coding: utf-8 -*-
"""colbert 机制清单（late interaction 检索，Python）。

盘点范围：全仓 109 个 py / 9305 行；核心包 `colbert/` 82 个 py / 7791 行
（`indexing/` 1270 行、`modeling/` 1027 行、`infra/` 951 行、`search/` 698 行）。
`baleen/`（-hop 检索）与 `utility/`（预处理脚本）不建页。

ColBERT 的价值在于**把相关性计算从「一个查询向量对一个文档向量」改成「每个查询
token 对每个文档 token 的最大相似度求和」（MaxSim）**，并把这套打分提前到索引期：

- **模型面**：`ColBERT` / `BaseColBERT` / `Checkpoint` —— 词级嵌入 + `[Q]`/`[D]`
  标记 + 标点/填充掩码；`class_factory` 让 HF 上的 BERT/RoBERTa/XLM-R 都能变成分词级编码器。
- **索引面**：`CollectionIndexer` 采样训练 faiss K-means 得到 IVF 质心，
  `ResidualCodec` 把「词向量 - 最近质心」的残差按 nbits 分桶、位打包存盘。
- **检索面**：`CandidateGeneration` 用 ncells 个质心探针生成候选，`IndexScorer`
  用质心分数 + `centroid_score_threshold` / `ndocs` 两级剪枝，最后解压残差做精确 MaxSim。

**独有机制面**：（1）`colbert_score` 的 `D_padded @ Q^T` 后按文档位置做 `max(1)`，
再 `sum(-1)`；（2）残差量化 + IVF 的联合剪枝（`score_pids` 里的「近似分数先砍到
ndocs，再砍到 ndocs//4」）；（3）`DefaultVal` + `assigned` 的配置叠加语义与
`from_existing` 的「只叠加被显式赋值的字段」。

源码锚点：`colbert@0765ec2f`（`.cache/repos/colbert`）。
"""

GROUP_ORDER = [
    "A-模型与打分",
    "B-配置与编码",
    "C-索引构建",
    "D-候选与重排",
    "E-检索入口与分布式运行",
]

MECHANISM_SPECS = [
    # ============ A-模型与打分 ============
    {
        "feature_group": "A-模型与打分",
        "feature": "maxsim-scoring",
        "title": "词级 MaxSim 打分",
        "page_file": "a01-maxsim-scoring.md",
        "boundary": "负责把查询词向量矩阵与文档词向量矩阵算成标量分数；"
                    "不负责编码、不负责候选筛选。",
        "refs": [
            {"path": "colbert/modeling/colbert.py",
             "symbols": ["colbert_score", "colbert_score_reduce", "colbert_score_packed",
                         "score", "segmented_maxsim"]},
        ],
    },
    {
        "feature_group": "A-模型与打分",
        "feature": "colbert-model",
        "title": "ColBERT 模型骨架",
        "page_file": "a02-colbert-model.md",
        "boundary": "负责定义词级编码器、训练损失与 checkpoint 包装；"
                    "不负责打分函数本身、不负责索引落盘。",
        "refs": [
            {"path": "colbert/modeling/colbert.py",
             "symbols": ["ColBERT", "query", "doc", "mask", "forward", "compute_ib_loss", "nway"]},
            {"path": "colbert/modeling/base_colbert.py",
             "symbols": ["BaseColBERT", "class_factory", "bert", "linear"]},
            {"path": "colbert/modeling/hf_colbert.py", "symbols": ["HF_ColBERT", "LM"]},
        ],
    },

    # ============ B-配置与编码 ============
    {
        "feature_group": "B-配置与编码",
        "feature": "config-layering",
        "title": "配置叠加与来源追踪",
        "page_file": "b01-config-layering.md",
        "boundary": "负责把多来源配置按「显式赋值优先」叠加成单一配置对象；"
                    "不负责训练、不负责索引。",
        "refs": [
            {"path": "colbert/infra/config/core_config.py",
             "symbols": ["CoreConfig", "DefaultVal", "configure", "set", "assigned", "assign_defaults", "export"]},
            {"path": "colbert/infra/config/base_config.py",
             "symbols": ["BaseConfig", "from_existing", "from_path", "load_from_checkpoint", "load_from_index"]},
            {"path": "colbert/infra/config/config.py", "symbols": ["ColBERTConfig", "RunConfig"]},
            {"path": "colbert/infra/config/settings.py",
             "symbols": ["RunSettings", "DocSettings", "QuerySettings", "IndexingSettings", "SearchSettings"]},
        ],
    },
    {
        "feature_group": "B-配置与编码",
        "feature": "tokenization",
        "title": "查询与文档分词编码",
        "page_file": "b02-tokenization.md",
        "boundary": "负责把查询/文档文本转成定长 id + mask 张量并编码成词向量；"
                    "不负责打分、不负责索引落盘。",
        "refs": [
            {"path": "colbert/modeling/tokenization/query_tokenization.py",
             "symbols": ["QueryTokenizer", "tensorize", "max_len", "full_length_search", "background_maxlen"]},
            {"path": "colbert/modeling/tokenization/doc_tokenization.py",
             "symbols": ["DocTokenizer", "tensorize", "doc_maxlen"]},
            {"path": "colbert/modeling/checkpoint.py",
             "symbols": ["Checkpoint", "queryFromText", "docFromText", "pool_embeddings_hierarchical"]},
        ],
    },

    # ============ C-索引构建 ============
    {
        "feature_group": "C-索引构建",
        "feature": "ivf-clustering",
        "title": "IVF 聚类与质心训练",
        "page_file": "c01-ivf-clustering.md",
        "boundary": "负责采样词向量、训练 K-means 质心、估算分区数并生成倒排；"
                    "不负责残差量化、不负责在线检索。",
        "refs": [
            {"path": "colbert/indexing/collection_indexer.py",
             "symbols": ["CollectionIndexer", "setup", "train", "_train_kmeans", "compute_faiss_kmeans",
                         "_sample_pids", "num_partitions", "heldout_fraction"]},
            {"path": "colbert/indexing/utils.py", "symbols": ["optimize_ivf", "emb2pid", "ivf_lengths"]},
        ],
    },
    {
        "feature_group": "C-索引构建",
        "feature": "residual-codec",
        "title": "残差量化编解码",
        "page_file": "c02-residual-codec.md",
        "boundary": "负责把词向量压成质心 id + 位打包残差并解压还原；"
                    "不负责聚类、不负责候选筛选。",
        "refs": [
            {"path": "colbert/indexing/codecs/residual.py",
             "symbols": ["ResidualCodec", "compress", "binarize", "compress_into_codes",
                         "lookup_centroids", "decompress", "reversed_bit_map"]},
            {"path": "colbert/indexing/codecs/residual_embeddings.py",
             "symbols": ["ResidualEmbeddings", "load_chunks", "load_codes", "load_residuals"]},
        ],
    },

    # ============ D-候选与重排 ============
    {
        "feature_group": "D-候选与重排",
        "feature": "candidate-generation",
        "title": "IVF 候选生成与变长存储",
        "page_file": "d01-candidate-generation.md",
        "boundary": "负责用质心探针生成候选 passage id 并支撑变长张量的 packed/padded 视图；"
                    "不负责精确打分、不负责落盘。",
        "refs": [
            {"path": "colbert/search/candidate_generation.py",
             "symbols": ["CandidateGeneration", "get_cells", "generate_candidates", "generate_candidate_pids"]},
            {"path": "colbert/search/strided_tensor_core.py",
             "symbols": ["StridedTensorCore", "_create_view", "_create_mask", "as_padded_tensor", "offsets"]},
        ],
    },
    {
        "feature_group": "D-候选与重排",
        "feature": "rerank-scoring",
        "title": "候选剪枝与精确重排",
        "page_file": "d02-rerank-scoring.md",
        "boundary": "负责对候选做质心近似剪枝后解压残差做精确 MaxSim 并重排；"
                    "不负责生成候选、不负责编码。",
        "refs": [
            {"path": "colbert/search/index_storage.py",
             "symbols": ["IndexScorer", "rank", "score_pids", "retrieve", "set_embeddings_strided"]},
            {"path": "colbert/search/strided_tensor.py",
             "symbols": ["StridedTensor", "lookup", "lookup_staggered"]},
        ],
    },

    # ============ E-检索入口与分布式运行 ============
    {
        "feature_group": "E-检索入口与分布式运行",
        "feature": "searcher",
        "title": "检索入口与参数分档",
        "page_file": "e01-searcher.md",
        "boundary": "负责装配 checkpoint 与索引、按 k 自动分档检索参数；"
                    "不负责索引构建、不负责底层剪枝实现。",
        "refs": [
            {"path": "colbert/searcher.py",
             "symbols": ["Searcher", "search", "search_all", "dense_search", "encode", "_search_all_Q"]},
        ],
    },
    {
        "feature_group": "E-检索入口与分布式运行",
        "feature": "distributed-launch",
        "title": "分布式索引启动",
        "page_file": "e02-distributed-launch.md",
        "boundary": "负责把索引任务按 rank 分发到多进程/多 GPU 并管理生命周期；"
                    "不负责编码算法、不负责检索打分。",
        "refs": [
            {"path": "colbert/indexer.py",
             "symbols": ["Indexer", "index", "erase", "get_index", "launch_without_fork"]},
            {"path": "colbert/infra/launcher.py",
             "symbols": ["Launcher", "launch", "setup_new_process", "run_process_without_mp", "set_seed"]},
            {"path": "colbert/infra/run.py", "symbols": ["Run", "context", "config", "print_main"]},
            {"path": "colbert/utils/distributed.py", "symbols": ["init", "barrier", "ALREADY_INITALIZED"]},
        ],
    },
]
