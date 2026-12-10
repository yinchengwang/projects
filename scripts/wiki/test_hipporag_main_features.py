# -*- coding: utf-8 -*-
"""HippoRAG-main 特性清单的门禁（通用 10 类 + RAG 同域防串词）。

- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面、
  平均图数、骨架种数、逐页字数累加。
- 项目专属：必须覆盖 OpenIE / 三元组 / 三类 store / igraph / PPR / manifest /
  provenance / 事实重排 / IRCoT / MCP / 对照基线等核心机制。
- 防串项目：设计文档 §6 的前序 10 项目专属词（带语境，不误禁通用术语），
  外加同域 RAG 组（rag-anything / KAG / cognita / openrag / quivr / mem0）的
  专属类名与 API 名——它们机制不同，不许互相抄条目。
- 防虚构：清单与理由引用的符号必须在真实源码里搜到（源码不在本机时跳过）。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import wiki_schema
import hipporag_main_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档（实测 9,648 行）目标 20–30 页。"""
        n = len(_all())
        self.assertGreaterEqual(n, 20, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 30, f"{n} 条，可能按函数切了")

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")


class TestFigurePlan(unittest.TestCase):
    def test_零图特性不存在(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_骨架全部合法(self):
        allowed = set(wiki_schema.VIZ_KINDS)
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertIn(kind, allowed, f"{f}: {kind} 不在 VIZ_KINDS")
                    self.assertIn(kind, wiki_schema.VIZ_KIND_NAMES, f"{kind} 缺中文名")

    def test_同一特性不重复用同一骨架(self):
        for g, f, c, figs in _all():
            kinds = [k for k, _, _ in figs]
            with self.subTest(feature=f):
                self.assertEqual(len(kinds), len(set(kinds)),
                                 f"{f}: 同骨架用了两次 {kinds}")

    def test_每张图有标题和理由(self):
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertGreaterEqual(len(title), 5, f"{f}: 标题太短")
                    self.assertGreaterEqual(len(why), 14, f"{f}: 理由太短 —— {why}")

    def test_理由写的是卡点不是画面(self):
        bad_openers = ("展示", "显示", "呈现", "描绘", "介绍")
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertFalse(any(why.startswith(b) for b in bad_openers),
                                     f"{f}: 理由以空话开头 —— {why}")
                    self.assertIn("让读者看到", why, f"{f}: 没写清楚读者卡在哪 —— {why}")
                    self.assertIn("从而理解", why, f"{f}: 没写清楚理解障碍 —— {why}")

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreater(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页型逐节累加(self):
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestHippoRAGCoreCoverage(unittest.TestCase):
    """HippoRAG 2 的核心机制必须在清单里，缺一个就是漏了整块能力。"""

    CORE = [
        "OpenIE", "三元组", "igraph", "PPR", "PageRank", "manifest",
        "provenance", "chunk", "实体", "事实", "段落", "MD5", "hash",
        "同义", "source_id", "DSPyFilter", "IRCoT", "damping",
        "linking_top_k", "passage_node_weight", "index_identity", "MCP",
        "FileLock", "Recall", "ExactMatch", "F1", "StandardRAG", "save_dir",
        "producer", "KNN", "schema", "gold_docs",
        "force", "namespace", "pickle",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 HippoRAG 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词：前序 10 项目的专属词 + 同域 RAG 项目的专属类名。

    `pickle` 不在这里：HippoRAG 真的用 igraph 的 graph.pickle 做持久化，
    带语境的通用术语不能误禁。同理 `KNN` / `向量` / `graph` 是本项目的核心词。
    """

    # faiss / hnswlib（向量索引算法专属）
    VECTOR_ONLY = [
        "faiss", "hnswlib", "vec0", "sqlite-vec", "IVF", "nprobe", "efSearch",
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "SpaceInterface", "DELETE_MARK", "VisitedList",
        "LevelLogger", "prune_headroom", "count_below",
    ]
    # sqlite-vec / sqlite-vector / leveldb / lmdb / memcached 专属
    STORE_ONLY = [
        "sqlite-vss", "影子表", "blob_reopen", "xBestIndex", "rescore",
        "TurboQuant", "BFloat16", "qtype", "LSM", "SSTable", "compaction",
        "MANIFEST", "VersionEdit", "MemTable", "WriteBatch", "skiplist",
        "COW", "mdb_page", "freelist", "MDB_", "mmap 零拷贝",
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    # vectorchord / aerospike（Aerospike 的 as_partition / fabric / XDR）
    DB_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    # postgres 内核专属（HippoRAG 的 SQLite 缓存不是 PG 内核）
    PG_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST", "B-tree",
    ]
    # 同域 RAG 项目专属类名与 API：机制不同，不许互相抄条目
    RAG_PEER_ONLY = [
        "RAGAnything", "LightRAG", "parse_content_list",
        "KAGBuilderChain", "SPGPrompt", "OpenSPG", "KgGraph", "LFPlanner",
        "KGWriter", "DataIngestionRun", "BaseQueryController",
        "ModelGateway", "PrismaStore", "DoclingRemoteComponent",
        "OpenSearchVectorStoreComponent", "LangFlow", "WeaviateClient",
        "PushSource", "ComposeReset", "mem0", "MemoryClient",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量索引项目专属词(self):
        hit = [w for w in self.VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是向量索引项目专属词，抄错了：{hit}")

    def test_没有单机存储项目专属词(self):
        hit = [w for w in self.STORE_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是单机存储项目专属词，抄错了：{hit}")

    def test_没有数据库内核专属词(self):
        hit = [w for w in self.DB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是数据库项目专属词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        hit = [w for w in self.PG_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 postgres 内核词，抄错了：{hit}")

    def test_没有同域_RAG_项目专属词(self):
        hit = [w for w in self.RAG_PEER_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是同域 RAG 项目的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码；源码不在本机时跳过。"""

    ROOT = r"D:\opensource-repos\ai-rag\HippoRAG-main"

    # 全部来自本任务实读的 src/hipporag 源码，覆盖索引/图/检索/状态/服务五条链。
    SYMBOLS = [
        # 主流程（HippoRAG.py）
        "HippoRAG", "initialize_graph", "pre_openie", "add_fact_edges",
        "add_passage_edges", "add_synonymy_edges", "augment_graph",
        "add_new_nodes", "add_new_edges", "save_igraph", "get_graph_info",
        "load_existing_openie", "merge_openie_results", "save_openie_results",
        "_remove_fact_sources_from_graph", "prepare_retrieval_objects",
        "get_query_embeddings", "get_fact_scores", "dense_passage_retrieval",
        "get_top_k_weights", "graph_search_with_fact_entities", "rerank_facts",
        "run_ppr", "retrieve_ircot", "answer_with_ircot", "rag_qa_dpr",
        "_validate_or_create_index_manifest", "_current_openie_provenance",
        "_validate_openie_provenance", "_openie_state_identity",
        # 配置与状态
        "BaseConfig", "validate", "passage_node_weight", "synonymy_edge_topk",
        "synonymy_edge_sim_threshold", "linking_top_k", "retrieval_top_k",
        "damping", "qa_top_k", "max_qa_steps", "openie_mode",
        "force_index_from_scratch", "force_openie_from_scratch",
        "vector_store_type", "StateConsistencyError", "embedding_index_identity",
        "component_class_identity", "validate_or_create_index_manifest",
        "remove_sources_from_mapping",
        # 三库与工具
        "EmbeddingStore", "BaseEmbeddingStore", "get_embedding_store",
        "insert_strings", "_upsert", "_validate_embeddings", "text_to_hash_id",
        "get_missing_string_hash_ids", "compute_mdhash_id", "Chunk",
        "QuerySolution", "RetrievalResult", "NerRawOutput", "TripleRawOutput",
        "extract_entity_nodes", "flatten_facts", "reformat_openie_results",
        "min_max_normalize", "text_processing", "retrieve_knn",
        # OpenIE / LLM / 缓存
        "OpenIE", "batch_openie", "triple_extraction",
        "_extract_json_list_field", "_parse_bare_json_string_list",
        "fix_broken_generated_json", "filter_invalid_triples",
        "VLLMOfflineOpenIE", "TransformersOfflineOpenIE", "batch_infer",
        "CacheOpenAI", "cache_response", "_validate_azure_request_model",
        "resolve_azure_openai_settings", "chat_max_tokens_key",
        "normalize_generation_token_params", "MAX_TOKEN_ALIASES", "GATEWAYS",
        "find_gateway", "PromptTemplateManager", "is_template_name_valid",
        "get_query_instruction", "EmbeddingCache", "_normalize_embeddings",
        "_get_embedding_model_class",
        # 图/后端/服务/评测
        "build_collection_name", "resolve_vector_store_namespace",
        "QdrantEmbeddingStore", "ChromaEmbeddingStore", "MilvusEmbeddingStore",
        "_to_qdrant_id", "DSPyFilter", "parse_filter", "best_dspy_prompt",
        "HippoRAGService", "create_server", "index_documents",
        "delete_documents", "retrieve_passages", "answer_question",
        "index_stats", "IndexStats", "DocumentInput", "MAX_TOP_K",
        "RetrievalRecall", "QAExactMatch", "QAF1Score", "BaseMetric",
        "normalize_answer", "StandardRAG",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "HippoRAG-main 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*.py"):
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 HippoRAG-main 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
