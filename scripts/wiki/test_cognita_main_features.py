# -*- coding: utf-8 -*-
"""cognita-main 特性清单的门禁（阶段 A）。

通用判据：特性条数（T0-微 20–30）、无 0 图、骨架合法且同条不重复、
理由写的是卡点不是画面、平均图数 2–6、至少 10 种骨架、字数按页型累加。

项目专属：
- CORE：覆盖配置/模型网关、加载器、解析器、增量索引、元数据、向量适配、
  检索重排、流式 API、进程池与迁移这些源码里真实存在的机制。
- NoBleed：cognita 是 RAG 框架编排层，自己不实现 HNSW/LSM/B+ 树等索引或
  存储算法；前序 10 个数据库/向量项目的算法专属词、其他 RAG 项目（mem0、
  rag-anything、HippoRAG、KAG、openrag、quivr）的类名与 API 名一律 FAIL。
  带语境的通名只按完整短语禁，不误禁通用词。Qdrant / Prisma / LangChain 是
  cognita 合法接入的组件，不在禁用表里。
- RealSymbols：清单引用的符号必须能在真实源码里搜到；一次扫完所有 .py，
  源码不在本机时跳过，不让 CI 在无源码环境红掉。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import cognita_main_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


def _text():
    return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                    for _, f, c, figs in _all())


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档（实测 10,011 行 / 93 文件）目标 20–30 页。"""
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

    def test_特性名不重复(self):
        names = [f for _, f, _, _ in _all()]
        self.assertEqual(len(names), len(set(names)), "有重名特性，可能把同一机制拆成了两页")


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
        """第三段要说「让读者看到……从而理解……」，不许「展示 X」。"""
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
        """标准页 4,500 字，深页 6,800 字，不许取平均。"""
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestCoreCoverage(unittest.TestCase):
    """cognita 的 RAG 编排核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        # 任务卡片方向：配置/加载、解析、检索、重排、生成
        "配置", "模型网关", "加载器", "解析", "检索", "重排", "生成",
        # 配置与模型层
        "provider", "embedder", "LLM", "缓存", "reranker", "阈值",
        # 数据源与加载
        "FQN", "data_source_fqn", "快照", "增量", "批次", "hash",
        # 解析与切块
        "切块", "注册表", "PDF", "音频", "视频",
        # 索引与元数据
        "状态机", "ingestion run", "collection", "Prisma", "元数据",
        # 向量适配
        "Qdrant", "向量库", "upsert", "迁移",
        # 查询与流式
        "查询控制器", "retriever", "similarity", "mmr", "multi-query",
        "contextual-compression", "prompt", "SSE", "流式", "进程池",
    ]

    def test_核心机制都被覆盖(self):
        text = _text()
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 cognita-main 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目的算法专属词 + 其他 RAG 项目的类名/API 名一律 FAIL。

    cognita 把 Qdrant / Prisma / LangChain 当黑盒组件接入，自己不实现
    HNSW / LSM / B+ 树 / COW 等算法，也不使用其他 RAG 项目的记忆/图 API。
    带语境的通名只按完整短语禁，避免误禁通用术语。
    """

    # faiss / hnswlib / sqlite-vec / sqlite-vector / vectorchord 的索引算法词
    VECTOR_ALGO_ONLY = [
        "HNSW", "IVF", "vec0", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW", "SpaceInterface",
        "DELETE_MARK", "VisitedList", "LevelLogger", "xBestIndex",
        "sqlite-vss", "blob_reopen", "影子表", "TurboQuant", "BFloat16",
        "qtype", "vchordg", "vchordrq", "rabitq varlena", "amrescan",
        "amgettuple", "nprobe", "efSearch", "prune_headroom", "count_below",
    ]
    # leveldb / lmdb / memcached / aerospike / postgres 的内核结构词
    ENGINE_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "MemTable", "WriteBatch", "skiplist", "InternalKey", "TableCache",
        "DBImpl", "COW", "mdb_page", "MDB_cursor", "MDB_env",
        "slab class", "LRU crawler", "item_alloc", "CAS token",
        "as_partition", "as_record", "XDR", "sprig",
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST",
    ]
    # 其他 RAG 项目（同域，最容易抄条目）的专属类名/API 名
    RAG_PEER_ONLY = [
        "rag-anything", "RAG-Anything", "HippoRAG", "KAG-master",
        "openrag", "quivr", "mem0", "MemoryClient", "AsyncMemory",
        "linked_memory_ids", "entity_store", "session_scope",
        "normalize_bm25", "BM25", "PostHog",
    ]
    # 通名：只有连同语境出现才算串词，不能误禁 cognita 的正常用词
    CONTEXT_ONLY = [
        "DiskANN(sqlite 语境)", "freelist(lmdb 语境)", "MVCC(PG 语境)",
        "pickle(hnswlib 语境)", "bloom(leveldb 语境)",
        "SIMD 全扫描(sqlite-vector 语境)", "mmap 零拷贝(lmdb 语境)",
        "CQ 队列(memcached 语境)", "assoc(memcached 语境)",
        "fabric(aerospike 语境)", "sprig(aerospike 语境)",
    ]

    def _check(self, words, label):
        text = _text()
        hit = [w for w in words if w in text]
        self.assertEqual(hit, [], f"这些是 {label} 的词，抄错了：{hit}")

    def test_没有向量项目算法词(self):
        self._check(self.VECTOR_ALGO_ONLY, "向量项目")

    def test_没有数据库内核结构词(self):
        self._check(self.ENGINE_ONLY, "数据库内核")

    def test_没有其他_RAG_项目专属词(self):
        self._check(self.RAG_PEER_ONLY, "其他 RAG 项目")

    def test_带语境通名没有误用(self):
        self._check(self.CONTEXT_ONLY, "带语境通名")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码；一次扫完所有 .py。"""

    ROOT = r"D:\opensource-repos\ai-rag\cognita-main"

    # 全部由 backend/ 下实际读过的文件验证；覆盖配置、加载、解析、索引、
    # 元数据存储、向量适配、检索重排、服务与迁移。
    SYMBOLS = [
        # 配置与模型网关
        "MODELS_CONFIG_PATH", "PROCESS_POOL_WORKERS", "ML_REPO_NAME",
        "Settings", "ModelGateway", "MAX_CACHE_SIZE",
        "ModelProviderConfig", "ModelType", "ModelConfig",
        "provider_name", "api_key_env_var", "base_url",
        "get_embedder_from_model_config", "get_llm_from_model_config",
        "get_reranker_from_model_config", "get_audio_model_from_model_config",
        "_embedder_cache", "_llm_cache", "_reranker_cache", "_audio_cache",
        # 类型
        "FQN_SEPARATOR", "DataSourceType", "DataPoint", "DataPointVector",
        "LoadedDataPoint", "DataIngestionMode", "DataIngestionRunStatus",
        "IngestDataToCollectionDto", "Collection", "RagApplication",
        "DATA_POINT_FQN_METADATA_KEY", "DATA_POINT_HASH_METADATA_KEY",
        "DATA_POINT_FILE_PATH_METADATA_KEY",
        # 加载器
        "LOADER_REGISTRY", "BaseDataLoader", "LocalDirLoader", "WebLoader",
        "TrueFoundryLoader", "load_filtered_data", "get_loader_for_data_source",
        "extract_urls_from_sitemap", "use_sitemap", "previous_snapshot",
        # 解析器
        "PARSER_REGISTRY", "PARSER_REGISTRY_EXTENSIONS", "BaseParser",
        "register_parser", "get_parser_for_extension_with_cache",
        "_create_cache_key", "UnstructuredIoParser", "MultiModalParser",
        "AudioParser", "VideoParser", "WebParser", "contains_text",
        "max_chunk_size", "call_vlm_agent", "chunking_strategy",
        # 索引作业
        "sync_data_source_to_collection", "get_data_point_fqn_to_hash_map",
        "ingest_data_points", "enrich_chunk_with_data_point_metadata",
        "ingest_data", "raise_error_on_failure", "run_as_job", "trigger_job",
        "FETCHING_EXISTING_VECTORS", "DATA_CLEANUP_STARTED",
        # 元数据存储
        "BaseMetadataStore", "METADATA_STORE_REGISTRY", "PrismaStore",
        "get_client", "aupdate_data_ingestion_run_status",
        "alog_errors_for_data_ingestion_run",
        "aassociate_data_sources_with_collection", "adelete_collection",
        "include_runs", "associated_data_sources",
        # 向量库
        "BaseVectorDB", "SUPPORTED_VECTOR_DBS", "get_vector_db_client",
        "VECTOR_STORE_CLIENT", "QdrantVectorDB", "list_data_point_vectors",
        "delete_data_point_vectors", "MAX_SCROLL_LIMIT", "BATCH_SIZE",
        "QdrantClientConfig", "replication_factor", "PayloadSchemaType",
        "MatchAny", "MatchText", "MilvusVectorDB", "MongoVectorDB",
        "SingleStoreVectorDB", "WeaviateVectorDB", "SSDB",
        "COLLECTION_NAME_PATTERN", "_validate_collection_name",
        # 检索与重排
        "VectorStoreRetrieverConfig", "MultiQueryRetrieverConfig",
        "ContextualCompressionRetrieverConfig", "BaseQueryInput",
        "allowed_search_types", "QdrantFilter", "GENERATION_TIMEOUT_SEC",
        "InfinityRerankerSvc", "compress_documents", "relevance_score",
        "BaseQueryController", "required_metadata", "_get_retriever",
        "_get_contextual_compression_retriever", "_get_multi_query_retriever",
        "_internet_search", "_intent_summary_search", "_sse_wrap",
        "_stream_answer",
        # 查询控制器与服务
        "QUERY_CONTROLLER_REGISTRY", "register_query_controller",
        "ClassBasedView", "query_controller", "BasicRAGQueryController",
        "MultiModalRAGQueryController", "_generate_payload_for_vlm",
        "_stream_vlm_answer", "AsyncProcessPoolExecutor", "_async_to_sync",
        "run_in_executor", "_process_pool_lifespan_manager", "check_pool_health",
        "restart_pool",
        # 迁移
        "migrate", "_has_custom_shards", "_recreate_collection",
        "_migrate_collection", "migrate_collection", "_recreate_payload_schema",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "cognita-main 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".py":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 50_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 cognita-main 源码里找不到：{missing}")
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "真实符号少于 30 个")


if __name__ == "__main__":
    unittest.main()
