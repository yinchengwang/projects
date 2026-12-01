# -*- coding: utf-8 -*-
"""pyserini 机制清单（wiki 生产项目）。

盘点范围：`.cache/repos/pyserini` codeload tarball（无 .git 目录），共 341 个
Python 文件、50368 行：顶层 `pyserini/` 136 文件/23238 行、`scripts/` 112
文件/10514 行、`tests/` 62 文件/12965 行、`integrations/` 31 文件/3651 行。
Java 源码与 Anserini jar 不算在盘点内（只看 Python 侧）。

项目定位：Pyserini 是「可复现 IR 研究工具包」——Python 侧通过 PyJnius
把 Anserini/Lucene 的 Java 类包装成薄壳，同时提供 FAISS 稠密检索与
query/document encoder，形成稀疏 BM25、学习稀疏、稠密、混合、融合、评测
六条可组合的检索研究链路。

三个独有机制面：
1. **Java 桥接薄壳**：`SimpleSearcher` / `IndexReaderUtils` 只是被 Python
   `autoclass` 包装；BM25 打分、倒排索引、相关性反馈的主体在 Java 侧，
   Python 侧负责分支（如 `set_rm3` 的 `use_python` 双路径）。
2. **encoder 与索引的分层**：`QueryEncoder`/`DocumentEncoder` 定义最小契约，
   `FaissSearcher` 直接消费 `query_encoder.encode()`，把 embedding 与
   FAISS 索引解耦；`LuceneImpactSearcher` 则把稀疏权重映射到 impact index。
3. **run 是一等公民**：`TrecRun` 用 pandas 表格承载 run，`reciprocal_rank_fusion`
   与 `HybridSearcher` 在 run/结果列表上做二次排序与融合，评测走外部进程
   `trec_eval` 与 MS MARCO 的 MRR@10 脚本。

源码锚点：pyserini@2.5.0（pyproject.toml version，codeload tarball 无 commit，
本地目录 `.cache/repos/pyserini`）。
"""

GROUP_ORDER = [
    "A-索引与稀疏检索",
    "B-稠密与重排",
    "C-编码与分析",
    "D-融合与评测",
    "E-数据读取与桥接",
]

MECHANISM_SPECS = [
    # ============ A-索引与稀疏检索 ============
    {
        "feature_group": "A-索引与稀疏检索",
        "feature": "lucene-search",
        "title": "Lucene 稀疏检索与 BM25 入口",
        "page_file": "a01-lucene-search.md",
        "boundary": "负责把 Python 查询转给 Anserini SimpleSearcher 并取回 scored hits；"
                    "不负责索引构建、不负责 encoder。",
        "refs": [
            {"path": "pyserini/search/lucene/_searcher.py",
             "symbols": ["LuceneSearcher", "JSimpleSearcher", "search_raw", "set_bm25", "set_qld", "batch_search_raw"]},
            {"path": "pyserini/search/lucene/__init__.py",
             "symbols": ["JQuery", "JQueryGenerator", "JScoredDoc", "JBagOfWordsQueryGenerator"]},
        ],
    },
    {
        "feature_group": "A-索引与稀疏检索",
        "feature": "index-reader",
        "title": "索引读取与统计量校验",
        "page_file": "a02-index-reader.md",
        "boundary": "负责读取倒排索引的文档/词项统计、文档向量并校验预构建索引；"
                    "不负责检索打分、不负责查询构造。",
        "refs": [
            {"path": "pyserini/index/lucene/_base.py",
             "symbols": ["LuceneIndexReader", "JIndexReader", "Document", "IndexTerm", "Posting", "validate", "analyze"]},
        ],
    },

    # ============ B-稠密与重排 ============
    {
        "feature_group": "B-稠密与重排",
        "feature": "faiss-search",
        "title": "FAISS 稠密检索",
        "page_file": "b01-faiss-search.md",
        "boundary": "负责把 query encoder 产出的向量交给 FAISS 索引并还原 docid；"
                    "不负责训练 encoder、不负责稀疏打分。",
        "refs": [
            {"path": "pyserini/search/faiss/_searcher.py",
             "symbols": ["FaissSearcher", "DenseSearchResult", "search", "batch_search", "_normalize_to_unit_interval", "search_and_reconstruct"]},
        ],
    },
    {
        "feature_group": "B-稠密与重排",
        "feature": "relevance-feedback",
        "title": "RM3 / Rocchio 相关性反馈重排",
        "page_file": "b02-relevance-feedback.md",
        "boundary": "负责两阶段检索中的伪相关反馈与查询扩展；"
                    "不负责初检打分、不负责稠密向量。",
        "refs": [
            {"path": "pyserini/search/lucene/rerank/rm3_reranker.py",
             "symbols": ["RM3Reranker", "compute_relevance_model", "interpolate", "fb_terms"]},
            {"path": "pyserini/search/lucene/rerank/reranker_base.py",
             "symbols": ["RelevanceFeedback", "get_document_vector", "filter_terms", "l1_normalize"]},
        ],
    },

    # ============ C-编码与分析 ============
    {
        "feature_group": "C-编码与分析",
        "feature": "encoders",
        "title": "查询与文档编码器契约",
        "page_file": "c01-encoders.md",
        "boundary": "负责定义 QueryEncoder/DocumentEncoder 的最小接口与预编码查询加载；"
                    "不负责索引、不负责打分。",
        "refs": [
            {"path": "pyserini/encode/_base.py",
             "symbols": ["QueryEncoder", "DocumentEncoder", "load_encoded_queries", "_load_embeddings", "_mean_pooling"]},
            {"path": "pyserini/encode/__init__.py",
             "symbols": ["AutoQueryEncoder", "AnceQueryEncoder", "DprQueryEncoder", "TctColBertQueryEncoder"]},
        ],
    },
    {
        "feature_group": "C-编码与分析",
        "feature": "analysis",
        "title": "Analyzer 与查询构造",
        "page_file": "c02-analysis.md",
        "boundary": "负责文本分词与 Lucene JQuery 构造；"
                    "不负责索引写入、不负责检索执行。",
        "refs": [
            {"path": "pyserini/analysis/_base.py",
             "symbols": ["get_lucene_analyzer", "Analyzer", "compute_document_vector", "JAnalyzerUtils", "JWhiteSpaceAnalyzer"]},
            {"path": "pyserini/search/lucene/querybuilder.py",
             "symbols": ["get_term_query", "get_boolean_query_builder", "get_boost_query", "JBooleanClauseOccur"]},
        ],
    },

    # ============ D-融合与评测 ============
    {
        "feature_group": "D-融合与评测",
        "feature": "hybrid-fusion",
        "title": "混合检索与倒数排名融合",
        "page_file": "d01-hybrid-fusion.md",
        "boundary": "负责跨 dense/sparse 结果列表的分数合并与 RRF 融合；"
                    "不负责初检、不负责指标计算。",
        "refs": [
            {"path": "pyserini/search/hybrid/_searcher.py",
             "symbols": ["HybridSearcher", "_hybrid_results", "weight_on_dense", "normalization"]},
            {"path": "pyserini/fusion/_base.py",
             "symbols": ["reciprocal_rank_fusion", "FusionMethod", "interpolation", "rrf_k"]},
            {"path": "pyserini/trectools/_base.py",
             "symbols": ["TrecRun", "merge", "rescore", "RescoreMethod"]},
        ],
    },
    {
        "feature_group": "D-融合与评测",
        "feature": "evaluation",
        "title": "TREC 与 MS MARCO 评测",
        "page_file": "d02-evaluation.md",
        "boundary": "负责把 run 交给 trec_eval 或 MS MARCO MRR@10 脚本并解析指标；"
                    "不负责检索、不负责融合。",
        "refs": [
            {"path": "pyserini/eval/trec_eval.py",
             "symbols": ["trec_eval", "get_qrels_file", "judged_result", "cmd_prefix"]},
            {"path": "pyserini/eval/msmarco_passage_eval_raw.py",
             "symbols": ["compute_metrics", "MRR", "quality_checks_qids", "MaxMRRRank"]},
        ],
    },

    # ============ E-数据读取与桥接 ============
    {
        "feature_group": "E-数据读取与桥接",
        "feature": "collection",
        "title": "集合与文档读取",
        "page_file": "e01-collection.md",
        "boundary": "负责把磁盘上的语料包装成可迭代的 SourceDocument；"
                    "不负责建索引、不负责检索。",
        "refs": [
            {"path": "pyserini/collection/_base.py",
             "symbols": ["Collection", "FileSegment", "SourceDocument", "JCollections", "JFileSegment"]},
            {"path": "pyserini/collection/_collection_support.py",
             "symbols": ["Cord19Article", "is_full_text", "body", "cord_uid"]},
        ],
    },
    {
        "feature_group": "E-数据读取与桥接",
        "feature": "topics-jquery",
        "title": "Topics / Qrels 读取与 Java 桥接",
        "page_file": "e02-topics-jquery.md",
        "boundary": "负责从远端元数据定位 topics/qrels 并缓存到本地；"
                    "不负责文档读取、不负责检索打分。",
        "refs": [
            {"path": "pyserini/search/_base.py",
             "symbols": ["get_topics", "get_qrels", "get_qrels_file", "JTopicReader", "_download_and_cache", "_parse_topics"]},
            {"path": "pyserini/pyclass.py",
             "symbols": ["autoclass", "JString", "JArrayList"]},
        ],
    },
]
