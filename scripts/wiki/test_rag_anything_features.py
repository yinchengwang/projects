# -*- coding: utf-8 -*-
"""rag-anything 特性清单的门禁（第一版：颗粒度与图规划）。

源码锚点：D:\\opensource-repos\\ai-rag\\rag-anything（HKUDS/RAG-Anything）。
档位 T0-微（23,572 行 / 37 源文件），条目 20–32。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import rag_anything_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 20, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 32, f"{n} 条，可能按函数切了")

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


class TestRAGCoreCoverage(unittest.TestCase):
    """rag-anything 多模态摄取与查询核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "RAGAnything", "LightRAG", "content_list", "解析", "模态", "doc_id",
        "doc_status", "multimodal_processed", "解析器", "MinerU", "Docling",
        "PaddleOCR", "注册表", "content_list_v2", "页面", "page_idx", "分块",
        "chunks_list", "track_id", "解析缓存", "mtime", "sha256", "指纹",
        "文本插入", "实体", "图谱", "向量", "chunk_id", "modal_entity_name",
        "ContextExtractor", "上下文", "token", "caption", "ASR", "音频",
        "视频", "场景", "VLM", "base64", "引用", "回调", "重试", "熔断",
        "批处理", "manifest", "提示词", "PDF", "OMML", "续表", "继承",
        "级联删除", "安全目录", "初始化锁",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 rag-anything 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目专属词 + 其他 RAG 项目专属词一律 FAIL。

    带语境的通用词（如 Pipeline、Chunk、Graph）不在禁用表；
    LightRAG 是本仓底座，其专属类名也不算本仓条目，一并禁掉带语境的写法。
    """

    FAISS_HNSW_ONLY = [
        "faiss", "HNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW",
    ]
    HNSWLIB_ONLY = [
        "hnswlib", "SpaceInterface", "DELETE_MARK", "VisitedList",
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
        "COW", "mdb_page", "mmap 零拷贝", "MDB_cursor", "MDB_env",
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
        "TOAST", "B-tree", "SKIP LOCKED", "WAL",
    ]
    # 其他 RAG 项目专属类名/API 名（带语境，不误禁通用术语）
    MEM0_ONLY = [
        "AsyncMemory", "MemoryItem", "entity_store", "score_and_rank",
        "linked_memory_ids", "graph_memory",
    ]
    LIGHTRAG_ONLY = [
        "StorageNameSpace", "BaseKVStorage", "BaseGraphStorage",
        "BaseVectorStorage", "QueryParam", "extract_entities",
        "chunking_by_token_size", "apipeline_process_enqueue_documents",
    ]
    GRAPHRAG_ONLY = [
        "GraphRagConfig", "community report", "NounPhraseExtractorType",
        "SearchMethod", "IndexingMethod",
    ]
    RAGFLOW_ONLY = [
        "ChatPipelineService", "Knowledgebase", "ParserType", "PipelineTaskType",
    ]
    OTHER_RAG_ONLY = [
        "HippoRAG", "Personalized PageRank", "OpenIE", "LogicForm",
        "CiteEvidence", "cognita", "openrag", "quivr",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, MEM0_ONLY, LIGHTRAG_ONLY,
        GRAPHRAG_ONLY, RAGFLOW_ONLY, OTHER_RAG_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与RAG同行串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 rag-anything 符号必须真实存在于源码。

    一次扫完 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-rag\rag-anything"

    # 核心类、函数、字段与常量：由 raganything/*.py 真实源码验证过。
    SYMBOLS = [
        # 门面与配置
        "RAGAnything", "RAGAnythingConfig", "_initialization_lock",
        "_initialize_lightrag", "_initialize_processors", "finalize_storages",
        "check_parser_installation", "verify_parser_installation_once",
        "_configure_entity_types", "_instance_prompts", "update_prompts",
        "get_config_info", "get_processor_info", "atexit",
        # 解析器与注册表
        "Parser", "MineruParser", "DoclingParser", "PaddleOCRParser",
        "register_parser", "unregister_parser", "list_parsers", "get_parser",
        "_normalize_parser_name", "_CUSTOM_PARSERS", "SUPPORTED_PARSERS",
        "parse_document", "parse_pdf", "parse_image", "parse_office_doc",
        "parse_html", "check_installation", "MineruExecutionError",
        "_mineru_safe_path_hash", "_prepare_mineru_paths", "_run_mineru_command",
        "_read_output_files", "_cleanup_mineru_temp_dir", "_download_file",
        "html_requires_docling_error", "_text_to_content_blocks",
        "convert_mineru_content_list_v2", "MineruContentListV2Error",
        "include_layout_blocks", "extract_omml_equations",
        "enrich_content_list_with_docx_equations", "omml_to_latex",
        # 内容规整
        "separate_content_with_page_map", "build_sanitized_page_map",
        "replay_chunk_spans", "annotate_chunks_with_page_idx",
        "extract_neighbor_text_from_content_list", "merge_continued_tables",
        "_try_merge_markdown_tables", "_try_merge_html_tables",
        "truncate_text", "truncate_table", "_fit_rows", "TokenBudgetError",
        "MEDIA_PATH_FIELDS", "attach_public_media_urls",
        "public_url_for_local_path", "_restricted_url_fetcher",
        # 摄取主链与缓存
        "process_document_complete", "parse_document", "_generate_cache_key",
        "_get_cached_result", "_store_cached_result", "_file_content_fingerprint",
        "_generate_content_based_doc_id", "_record_parsed_output_location",
        "_compute_parsed_output_dirs", "relevant_parser_kwargs",
        "insert_text_content", "_wait_for_text_processing",
        "_annotate_text_chunk_pages", "_text_chunk_page_labels",
        "_upsert_doc_status", "_drop_placeholder_doc_status",
        "_get_multimodal_processed_flag", "_set_multimodal_status_record",
        "_mark_multimodal_processing_complete", "is_document_fully_processed",
        "get_document_processing_status", "DocStatus",
        # 多模态处理与模态处理器
        "_process_multimodal_content", "_process_multimodal_content_batch_type_aware",
        "_process_multimodal_content_individual", "_mark_multimodal_failed",
        "_build_multimodal_extraction_chunks", "_apply_chunk_template",
        "_store_chunks_to_lightrag_storage_type_aware",
        "_batch_extract_entities_lightrag_style_type_aware",
        "_batch_merge_lightrag_style_type_aware", "skip_kg_for",
        "ContextExtractor", "ContextConfig", "extract_context",
        "_extract_page_context", "_extract_chunk_context", "_truncate_context",
        "BaseModalProcessor", "ImageModalProcessor", "TableModalProcessor",
        "EquationModalProcessor", "GenericModalProcessor", "ModalCaptionError",
        "_robust_json_parse", "_progressive_quote_fix",
        "_extract_fields_with_regex", "_create_entity_and_chunk",
        "validate_image_file", "_encode_image_to_base64",
        # 音频与视频
        "AudioModalProcessor", "VideoModalProcessor", "_resolve_asr_mode",
        "audio_deps_available", "video_deps_available", "transcribe",
        "atranscribe", "_normalize_segments", "_group_segments_by_tokens",
        "_detect_scenes", "_describe_scenes", "_extract_frame_at",
        "_extract_audio_track", "_add_audio_only_segments", "_merge_channels",
        "_plan_windows", "_redistribute", "generate_chunk_sections",
        # 图与删除
        "modal_chunk_id", "_IndexDelta", "append_doc_index", "merge_modal_graph",
        "document_caption_entities", "refresh_surviving_captions", "graph_lock",
        "caption_node", "adelete_by_doc_id",
        "_resolve_parsed_output_dirs_for_deletion",
        # 查询
        "QueryMixin", "aquery", "aquery_with_multimodal", "aquery_vlm_enhanced",
        "_run_with_query_callbacks", "_process_image_paths_for_vlm",
        "_build_vlm_messages_with_images", "_call_vlm_with_multimodal_content",
        "extract_multimodal_citations", "MultimodalCitation",
        "_PreparedVisionImage", "return_multimodal_context", "vlm_enhanced",
        # 工程护栏
        "ProcessingCallback", "ProcessingEvent", "MetricsCallback",
        "CallbackManager", "dispatch", "retry", "async_retry",
        "CircuitBreaker", "CircuitBreakerOpen", "_acquire_permission",
        "BatchMixin", "BatchParser", "BatchProcessingResult",
        "_load_incremental_manifest", "_save_incremental_manifest",
        "_filter_incremental_files", "_file_signature",
        "EnhancedMarkdownConverter", "convert_markdown_to_pdf",
        "convert_file_to_pdf", "_get_recommended_backend",
        "PromptRegistry", "prompt_templates_for_language",
        "validate_custom_prompts", "register_prompt_language",
        "RAGAnythingConfig", "DocProcessingStatus",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "rag-anything 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 rag-anything 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
