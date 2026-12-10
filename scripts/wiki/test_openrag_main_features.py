# -*- coding: utf-8 -*-
"""openrag-main 特性清单的门禁（wiki v2）。

与 test_aerospike_features.py 同构的通用判据 + openrag-main 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖混合检索、embedding 空间、singleflight 缓存、摄取失败分类、
  Docling 两阶段轮询、写入 bulk 重试、agent 工具、会话所有权、连接器、MCP 等机制
- 防串词：前 10 个已盘项目的专属词，以及同域 RAG 项目（rag-anything / cognita /
  HippoRAG / KAG / quivr / mem0）的项目名与专属叫法；通用 RAG 词不误禁
- 防虚构：清单与理由里引用的 openrag 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import openrag_main_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 45–70 页；低于 45 是漏了整块能力，高于 70 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 45, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 70, f"{n} 条，可能按函数切了")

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
        """设计文档 §5.4：第三段要说「让读者看到……从而理解……」，不许「展示 X」。"""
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
        """设计文档 §3.1：标准页 4,500 字，深页 6,800 字，不许取平均。"""
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestRagCoreCoverage(unittest.TestCase):
    """本项目的 RAG/平台机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "embedding", "OpenSearch", "knn", "jvector", "disk_ann", "chunk",
        "Docling", "OCR", "失败分类", "filename_claims", "bulk", "知识过滤",
        "nudges", "agent", "工具", "MCP", "API Key", "provider", "JWT",
        "trace", "连接器", "OAuth", "会话", "fallback", "score_threshold",
        "singleflight", "轮询", "hybrid", "facet", "租户",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(g + f + c + " ".join(t + w for _, t, w in figs)
                        for g, f, c, figs in _all()).lower()
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw.lower(), text, f"缺 openrag-main 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前 10 个已盘项目的专属词 + 其他 RAG 项目的专属叫法一律 FAIL。

    OpenRAG 自己的 chunk / embedding / hybrid / retrieval / RAG 是通用词，不在禁用表里。
    """

    # 向量与 KV 项目专属（faiss/hnswlib/sqlite-vec/vectorchord/leveldb/lmdb/memcached/aerospike）
    VECTOR_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger",
        "mdb_page", "vec0", "IVF", "DiskANN", "xBestIndex", "sqlite-vss",
        "blob_reopen", "TurboQuant", "BFloat16", "qtype", "LSM", "SSTable",
        "compaction", "MANIFEST", "VersionEdit", "COW", "MDB_", "slab class",
        "LRU crawler", "item_alloc", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple", "as_partition", "XDR", "sprig", "fabric",
        "as_record",
    ]
    # postgres 内核专属（OpenRAG 是应用层，不碰这些字段）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "VACUUM", "MVCC",
        "XID", "TOAST", "pgpass",
    ]
    # 同域 RAG 项目的专属项目名/叫法（带项目语境，不误禁通用 RAG 术语）
    OTHER_RAG_ONLY = [
        "RAG-Anything", "rag-anything", "RAGAnything", "cognita", "Cognita",
        "HippoRAG", "hipporag", "KAG-master", "quivr", "Quivr",
        "mem0", "Mem0", "mem0-main",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量与KV项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量/KV 项目的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，抄错了：{hit}")

    def test_没有_其他RAG项目专属叫法(self):
        text = self._text()
        hit = [w for w in self.OTHER_RAG_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是其他 RAG 项目的叫法，串词了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于 openrag 源码。

    一次扫完所有 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-rag\openrag-main"

    # 核心结构、函数与常量：都由 src/ 的真实源码验证过。
    SYMBOLS = [
        # 检索与混合排序
        "SearchService", "_build_search_filter_clauses", "_discover_embedding_spaces",
        "_apply_exact_match_file_filter", "_is_exact_token_query",
        "_build_file_facet_aggregations", "SUGGEST_HIT_LIMIT", "register_search_service",
        "search_tool", "raw_search_tool", "search",
        # 缓存与建议
        "SingleflightTTLCache", "QUERY_EMBEDDING_CACHE", "SPACES_CACHE",
        "SUGGEST_CACHE", "get_or_compute", "discard_where", "invalidate_corpus_caches",
        "invalidate_user_suggestions", "invalidate_user_spaces",
        "normalize_embedding_text", "normalize_query", "fingerprint",
        "build_preview", "extract_candidates", "escape_wildcard", "_trim_fragment",
        "preview_from_highlight", "best_sentence",
        # 向量字段与空间
        "EmbeddingSpace", "get_embedding_space_id", "split_embedding_space_id",
        "build_embedding_space_aggregation", "embedding_spaces_from_aggregation",
        "embedding_space_after_keys", "build_knn_vector_field",
        "ensure_embedding_field_exists", "get_embedding_field_name",
        "normalize_model_name", "create_index_body",
        # 摄取任务与失败分类
        "TaskService", "IngestionTimeoutError", "DoclingPhaseStatus", "IngestionPhase",
        "TaskStatus", "UploadTask", "FileTask", "filename_claims", "claim_holder",
        "_NON_RETRYABLE_FILE_ERROR_MARKERS", "_DOCLING_TRANSIENT_ERROR_MARKERS",
        "_TRANSIENT_CONNECTIVITY_ERROR_MARKERS", "_OPENSEARCH_TRANSPORT_ERROR_RE",
        "_opensearch_failure_metadata", "_provider_credential_failure_metadata",
        "_context_window_failure_metadata", "exponential_backoff_delay",
        "_periodic_cleanup", "_processing_semaphore", "start_cleanup_scheduler",
        # Docling 与两阶段轮询
        "DoclingPollingService", "PollOutcome", "DoclingTaskState",
        "DoclingStatusSnapshot", "poll_until_ready", "DoclingService",
        "DoclingConfig", "DoclingTransientError", "DoclingPayloadTooLarge",
        "OCR_LANGUAGE_CODES", "resolve_ocr_languages", "strip_provider_prefix",
        "get_docling_preset_configs",
        # 写入路径与标签
        "DocumentIndexWriter", "DocumentIndexContext", "DocumentIndexChunk",
        "_scoped_chunk_id", "_bulk_with_retry", "_raise_for_bulk_errors",
        "delete_ingest_run", "collection_label", "apply_collection_labels",
        "carry_over_memberships", "build_own_document_chunks_query",
        # 对话、agent 与会话
        "ChatService", "native_nudges_chat", "langflow_chat", "nudges_chat",
        "_nudges_history_prompt", "active_conversations", "_calculate",
        "_read_public_url", "_PinnedAddressTransport", "MAX_ITERATIONS",
        "SessionOwnershipService", "claim_session", "get_conversation_sessions",
        "release_conversation_sessions", "_save_ownership_data",
        "_IndeterminateOwnershipWrite", "ConversationPersistenceService",
        "prune_stale_conversations", "PostReplaceSyncError",
        # 连接器与 OAuth
        "BaseConnector", "DocumentACL", "ConnectorDocument", "ConnectionManager",
        "ConnectorService", "sync_connector_files", "get_connector_classes",
        "GoogleDriveConnector", "OneDriveConnector", "S3Connector",
        "get_current_user_microsoft_group_roles", "get_current_user_google_principals",
        "connector_oauth_config_service",
        # 平台、网关与运维
        "split_model_id", "qualified_model_id", "PROVIDER_SEPARATOR",
        "LlmGatewayError", "LlmContextLengthError", "CAPABILITY_FLAGS",
        "CatalogUnavailableError", "litellm_provider_key", "APIKeyService",
        "API_KEY_HASH_PREFIX", "create_mcp_server", "COMPONENT_CUSTOMIZATIONS",
        "RouteMap", "require_permission", "get_user_opensearch_client",
        "trace_span", "Span", "record_check_result", "run_migrations",
        "FlowsService", "ingest_openrag_docs_when_ready",
    ]

    def test_符号数量够(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "符号表少于 30 个")

    @unittest.skipUnless(os.path.isdir(ROOT), "openrag 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".py",):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 openrag 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
