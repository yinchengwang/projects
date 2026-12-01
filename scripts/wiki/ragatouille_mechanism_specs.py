# -*- coding: utf-8 -*-
"""ragatouille 机制清单（codeload tarball 快照，无 .git 元数据）。

盘点范围：`.cache/repos/ragatouille` 共 45 文件、7860 行；其中 27 个 py 文件，
源码主体集中在 `ragatouille/`（包目录，723 行 + models/ 1755 行 + data/ 343 行
+ negative_miners/ 193 行 + integrations/ 66 行），另有 tests/ 577 行、
examples/ 2963 行（ipynb）。`--src-prefix` 为 `ragatouille`。

ragatouille 是 ColBERT 风格 late interaction（后期交互）检索库：
把一段文本编码成**逐 token 的多向量**，用 MaxSim（每个 query token 对
doc token 取最大内积再求和）打分，而不是把整段压成单个向量。

三个独有机制面：
- **PLAID 索引 + KMeans 后端替换**：`ModelIndexFactory` 只真正支持 PLAID；
  `PLAIDModelIndex.build` 按集合大小动态切 nbits / kmeans_niters，并在
  小集合且未指定 use_faiss 时把 `CollectionIndexer._train_kmeans`
  monkey-patch 成本仓的 PyTorch 实现，失败再回退 FAISS。
- **无索引内存检索**：`encode()` 把 doc token 向量 + mask 留在内存，
  `search_encoded_docs()` 直接用 `_colbert_score` 做 MaxSim topk。
- **训练闭环**：RAGTrainer → TrainingDataProcessor（pairs/labeled_pairs/
  triplets 三态归一化 + 三元组配额）→ SimpleMiner（Voyager 向量索引挖
  10-100 名硬负例）→ `ColBERT.train`。

词边界验证：临时脚本核对 13 个 refs 文件、100 个候选符号，0 失败。
源码锚点：`ragatouille@<codeload tarball snapshot>`（目录无 .git，
无法给出 commit hash）。
"""

GROUP_ORDER = [
    "A-模型与门面",
    "B-索引与后端",
    "C-集合与存储",
    "D-训练闭环",
    "E-检索扩展",
]

MECHANISM_SPECS = [
    # ============ A-模型与门面 ============
    {
        "feature_group": "A-模型与门面",
        "feature": "rag-pretrained-facade",
        "title": "预训练模型门面",
        "page_file": "a01-rag-pretrained-facade.md",
        "boundary": "负责加载 checkpoint/索引并暴露检索、索引、重排、编码四类入口；"
                    "不负责 token 级打分实现、不负责索引后端。",
        "refs": [
            {"path": "ragatouille/RAGPretrainedModel.py",
             "symbols": ["RAGPretrainedModel", "from_pretrained", "from_index",
                         "index", "search", "rerank", "encode",
                         "as_langchain_retriever"]},
            {"path": "ragatouille/integrations/_langchain.py",
             "symbols": ["RAGatouilleLangChainRetriever",
                         "RAGatouilleLangChainCompressor"]},
        ],
    },
    {
        "feature_group": "A-模型与门面",
        "feature": "late-interaction-scoring",
        "title": "后期交互打分",
        "page_file": "a02-late-interaction-scoring.md",
        "boundary": "负责 token 级向量与 MaxSim 打分；不负责索引持久化、不负责参数调优。",
        "refs": [
            {"path": "ragatouille/models/base.py", "symbols": ["LateInteractionModel"]},
            {"path": "ragatouille/models/colbert.py",
             "symbols": ["ColBERT", "_colbert_score", "_index_free_search"]},
        ],
    },

    # ============ B-索引与后端 ============
    {
        "feature_group": "B-索引与后端",
        "feature": "plaid-index-build",
        "title": "PLAID 索引构建与后端替换",
        "page_file": "b01-plaid-index-build.md",
        "boundary": "负责按集合规模选量化位数/KMeans 迭代并构造 PLAID 索引；"
                    "不负责搜索期参数、不负责集合元数据。",
        "refs": [
            {"path": "ragatouille/models/index.py",
             "symbols": ["PLAIDModelIndex", "ModelIndexFactory", "faiss_kmeans",
                         "pytorch_kmeans", "CollectionIndexer", "Indexer"]},
            {"path": "ragatouille/models/torch_kmeans.py",
             "symbols": ["compute_pytorch_kmeans", "_train_kmeans", "KMeans"]},
        ],
    },
    {
        "feature_group": "B-索引与后端",
        "feature": "searcher-tuning",
        "title": "搜索器与检索参数",
        "page_file": "b02-searcher-tuning.md",
        "boundary": "负责 Searcher 懒加载、ncells/ndocs 与 force_fast 快通道；"
                    "不负责建索引、不负责结果到文档的映射。",
        "refs": [
            {"path": "ragatouille/models/index.py",
             "symbols": ["PLAIDModelIndex", "_load_searcher", "Searcher",
                         "force_fast", "ncells", "ndocs",
                         "centroid_score_threshold", "_upgrade_searcher_maxlen"]},
        ],
    },

    # ============ C-集合与存储 ============
    {
        "feature_group": "C-集合与存储",
        "feature": "corpus-processing",
        "title": "语料切分与标识生成",
        "page_file": "c01-corpus-processing.md",
        "boundary": "负责把原始文档切成块并生成 document_id / 预处理链；"
                    "不负责编码、不负责索引构建。",
        "refs": [
            {"path": "ragatouille/data/corpus_processor.py",
             "symbols": ["CorpusProcessor", "process_corpus",
                         "document_splitter_fn", "preprocessing_fn"]},
            {"path": "ragatouille/data/preprocessors.py",
             "symbols": ["llama_index_sentence_splitter", "SentenceSplitter",
                         "chunk_overlap"]},
            {"path": "ragatouille/RAGPretrainedModel.py",
             "symbols": ["_process_metadata", "_process_corpus"]},
        ],
    },
    {
        "feature_group": "C-集合与存储",
        "feature": "multi-vector-metadata",
        "title": "多向量索引元数据",
        "page_file": "c02-multi-vector-metadata.md",
        "boundary": "负责 passage id 与 document id 的双向映射及 JSON 持久化；"
                    "不负责 token 向量存储本身。",
        "refs": [
            {"path": "ragatouille/models/colbert.py",
             "symbols": ["_save_index_metadata", "_write_collection_files_to_disk",
                         "_get_collection_files_from_disk", "_invert_pid_docid_map",
                         "pid_docid_map", "docid_pid_map", "docid_metadata_map"]},
        ],
    },

    # ============ D-训练闭环 ============
    {
        "feature_group": "D-训练闭环",
        "feature": "trainer-config",
        "title": "训练器与训练配置",
        "page_file": "d01-trainer-config.md",
        "boundary": "负责编排数据准备与训练超参；不负责三元组生成细节、"
                    "不负责硬负例检索算法。",
        "refs": [
            {"path": "ragatouille/RAGTrainer.py",
             "symbols": ["RAGTrainer", "prepare_training_data", "train",
                         "ColBERTConfig", "use_ib_negatives", "warmup_steps"]},
        ],
    },
    {
        "feature_group": "D-训练闭环",
        "feature": "triplet-generation",
        "title": "训练三元组生成",
        "page_file": "d02-triplet-generation.md",
        "boundary": "负责把原始对/标注对/三元组归一成 ColBERT 格式并导出；"
                    "不负责启动训练、不负责编码。",
        "refs": [
            {"path": "ragatouille/data/training_data_processor.py",
             "symbols": ["TrainingDataProcessor", "_make_individual_triplets",
                         "_get_new_negatives", "export_training_data",
                         "_make_data_map"]},
        ],
    },

    # ============ E-检索扩展 ============
    {
        "feature_group": "E-检索扩展",
        "feature": "hard-negative-mining",
        "title": "硬负例挖掘",
        "page_file": "e01-hard-negative-mining.md",
        "boundary": "负责在数据准备期用稠密向量索引挖排名区间内的负例；"
                    "不负责最终训练、不负责 ColBERT 检索索引。",
        "refs": [
            {"path": "ragatouille/negative_miners/simpleminer.py",
             "symbols": ["SimpleMiner", "DenseModels", "mine_hard_negatives",
                         "build_index", "query_index", "corpus_map"]},
            {"path": "ragatouille/negative_miners/base.py",
             "symbols": ["HardNegativeMiner"]},
        ],
    },
    {
        "feature_group": "E-检索扩展",
        "feature": "in-memory-rerank",
        "title": "无索引内存检索与重排",
        "page_file": "e02-in-memory-rerank.md",
        "boundary": "负责对临时文档集合在内存里编码并用 MaxSim 重排；"
                    "不负责落盘索引、不负责训练。",
        "refs": [
            {"path": "ragatouille/models/colbert.py",
             "symbols": ["_set_inference_max_tokens", "_index_free_retrieve",
                         "_encode_index_free_queries", "_encode_index_free_documents",
                         "rank", "encode", "search_encoded_docs",
                         "clear_encoded_docs"]},
            {"path": "ragatouille/RAGPretrainedModel.py",
             "symbols": ["rerank", "encode", "search_encoded_docs",
                         "clear_encoded_docs"]},
            {"path": "ragatouille/integrations/_langchain.py",
             "symbols": ["RAGatouilleLangChainCompressor", "compress_documents",
                         "relevance_score"]},
        ],
    },
]
