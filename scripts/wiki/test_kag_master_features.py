# -*- coding: utf-8 -*-
"""KAG-master 特性清单的门禁。

与 test_pgmq_features.py 同构的 10 类判据 + KAG 专属检查：
- 通用判据：T1 条目数 30–45、无 0 图、骨架合法且同条不重复、理由是卡点不是画面
- 项目专属：必须覆盖 KAG 自己的逻辑形式/SPO、原子查询、构图抽取、outline 切分、
  SPG 对齐、向量化、图存储、混合检索、merger、planner/executor/pipeline、注册与检查点
- 防串词：前序 10 项目专属词 + 其他 RAG 项目（rag-anything/cognita/HippoRAG/
  openrag/quivr/mem0/GraphRAG）的类名与 API 名，带语境，不误禁通用 RAG 术语
- 防虚构：清单与理由里引用的 KAG 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import kag_master_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 30–45 页；低于 30 是漏了整块能力，高于 45 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 30, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 45, f"{n} 条，可能按函数切了")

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


class TestKAGCoreCoverage(unittest.TestCase):
    """KAG 自己的机制必须在，缺一个就是漏了整块管线。"""

    CORE = [
        "逻辑形式", "SPO", "get_spo", "知识图谱", "SubGraph", "构图",
        "原子查询", "AtomicQuery", "sourceChunk", "抽取", "实体", "三元组",
        "标准化", "outline", "切分", "分段", "对齐", "SPG", "SPGAligner",
        "向量化", "EmbeddingVector", "检索", "实体链接", "PageRank", "merger",
        "混合检索", "优先级", "规划", "执行器", "pipeline", "索引", "注册",
        "检查点", "checkpoint", "kb", "Config", "报告", "reporter",
        "MemoryGraph", "GraphApi", "SearchApi", "图表",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 KAG 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + 其他 RAG 项目专属词一律 FAIL。

    KAG 自己有 PageRank / chunk / graph / retrieval / 向量化这些通用词，不在禁用表；
    "Personalized PageRank" 才是 HippoRAG 专属，带完整语境才禁。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "mdb_page",
    ]
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表",
    ]
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist",
    ]
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap 零拷贝", "MDB_cursor", "MDB_env",
    ]
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    POSTGRES_KERNEL_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "XID", "VACUUM", "MVCC",
        "TOAST", "B-tree",
    ]
    # 其他 RAG 项目的专属类名/API 名，带语境禁，不误禁通用 RAG 词。
    RAG_OTHERS_ONLY = [
        "RAGAnything", "LightRAG", "content_list_v2", "modalprocessors",
        "MineruParser", "DoclingParser", "doc_status", "MinerU", "Docling",
        "cognita", "RAGComponent", "CognitaIndexes", "MetadataFilters",
        "HippoRAG", "Personalized PageRank", "OpenIE",
        "openrag", "OpenSearch", "singleflight", "Pydantic AI",
        "quivr", "Supabase", "Brain", "AsyncMemory", "MemoryItem",
        "entity_store", "GraphRAG", "community report",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, RAG_OTHERS_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与别的RAG串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 KAG 符号必须真实存在于源码。

    一次扫完 .py，别每个符号都重扫。源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\ai-rag\KAG-master"

    SYMBOLS = [
        # builder 链与运行器
        "DefaultStructuredBuilderChain", "DefaultUnstructuredBuilderChain",
        "DomainKnowledgeInjectChain", "KAGBuilderChain", "BuilderChainRunner",
        "BuilderChainStreamRunner", "generate_hash_id", "processed_chunk_keys",
        "num_threads_per_chain", "max_concurrency", "process_chain",
        "_init_worker", "ProcessPoolExecutor", "futures_map", "checkpointer",
        "generate_hash_id_and_abstract", "write_to_ckpt", "read_from_ckpt",
        # 切分与 outline
        "OutlineSplitter", "build_catalog_tree", "simplify_catalog_tree",
        "outline_chunk", "process_batch", "align_outlines", "align_outlines_parallel",
        "filter_outlines", "sep_by_outline_with_outline_tree", "sd_content",
        "catalog_tree", "_rule_based_align", "overlap_count", "chunk_size",
        # 抽取器
        "SchemaFreeExtractor", "SchemaConstraintExtractor",
        "KnowledgeUnitSchemaFreeExtractor", "AtomicQueryExtractor",
        "named_entity_recognition", "named_entity_standardization",
        "triples_extraction", "knowledge_unit_extra", "SCHEMA_DICT",
        "get_stand_schema", "output_indices", "atomic_id", "sourceChunk",
        "AtomicQuery", "table_extractor", "init_prompt_with_fallback",
        # 对齐、向量化与写入
        "SPGAligner", "merge", "from_spg_record", "ConstraintTypeEnum",
        "BASIC_TYPES", "EmbeddingVectorManager", "EmbeddingVectorPlaceholder",
        "get_dense_placeholder", "get_sparse_placeholder", "disable_generation",
        "KGWriter", "AlterOperationEnum", "standarlize_graph", "format_label",
        "write_graph", "lead_to_builder", "inherit_input_key",
        # 逻辑形式与检索
        "GetSPONode", "GetSPONodeData", "parse_node_spo", "parse_node_value",
        "MathNode", "DeduceNode", "SearchNode", "binary_expr_parse", "LogicNode",
        "EntityLinking", "recall_entity", "rerank_sematic_type",
        "filter_target_types", "recognition_threshold", "search_vector",
        "PprChunkRetriever", "calculate_pagerank_scores", "get_all_docs_by_id",
        "linking_matched_entities", "pagerank_weight", "RCRetrieverOnOpenSPG",
        # flow、merger 与执行器
        "KAGFlow", "parse_flow", "default_flow_component", "execute_node",
        "topological_order", "break_flag", "nx.DiGraph", "KagMerger",
        "weightd_merge", "min_max_normalize", "limited_merged_chunks",
        "KAGHybridRetrievalExecutor", "do_retrieval", "priority_groups",
        "context_select", "do_summary", "with_llm_select", "RetrieverOutput",
        "KAGRetrieverOutputMerger", "rrf_normalize", "chunk_merge",
        # 图存储与索引
        "MemoryGraph", "get_node_unique_id", "configure_device", "from_ckpt",
        "chunk_ids", "entity_ids", "name2id", "KAGIndexManager",
        "AtomicIndexManager", "ChunkIndexManager", "build_retriever_config",
        "index_cost", "retrieval_method",
        # 规划、服务、注册与配置
        "KAGStaticPlanner", "finish_judger", "query_rewrite", "format_context",
        "check_require_rewrite", "do_qa_pipeline", "get_pipeline_conf",
        "self_cognition_pipeline", "kb_project_ids", "Registrable", "from_config",
        "register", "KAGConfigAccessor", "KAGConstants", "TxtCheckPointer",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "KAG-master 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 KAG 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
