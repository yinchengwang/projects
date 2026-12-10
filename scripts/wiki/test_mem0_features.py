# -*- coding: utf-8 -*-
"""mem0 特性清单的门禁。

通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面。
项目专属：
- CORE：必须覆盖记忆抽取、批量写入、混合检索、实体存储、作用域、生命周期、
  后端工厂与 API 层等 OSS SDK 真正实现的机制。
- NoBleed：mem0 是 LLM 记忆层，自己不实现 HNSW / IVF / LSM / B+ 树等索引或
  存储算法；前序 10 个向量/数据库项目的算法专属词一律 FAIL。带语境的通名
  （DiskANN / freelist / MVCC / pickle / bloom 等）只禁完整短语，不误禁通用词。
  注意 faiss / pgvector / qdrant / sqlite 是 mem0 合法接入的后端或历史库，
  不在禁用表里。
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
import mem0_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


def _text():
    return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                    for _, f, c, figs in _all())


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T2-中档目标 42–72 页；低于 42 是漏了整块能力，高于 72 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 42, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 72, f"{n} 条，可能按函数切了")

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
                self.assertEqual(len(kinds), len(set(kinds)), f"{f}: 同骨架用了两次 {kinds}")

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


class TestCoreCoverage(unittest.TestCase):
    """OSS SDK 的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        # 任务卡片给的七个方向
        "记忆", "抽取", "存储", "检索", "排序", "API",
        # 写入流水线
        "add", "批量", "去重", "LLM", "提示词", "hash", "历史",
        # 检索与排序
        "search", "BM25", "语义", "阈值", "reranker", "explain", "实体",
        # 作用域与实体存储
        "filters", "身份", "作用域", "entity_store", "linked_memory_ids",
        "过期", "infer", "session",
        # 生命周期
        "get", "get_all", "update", "delete", "reset", "close",
        # 后端生态与 API 层
        "工厂", "provider", "VectorStoreBase", "Qdrant", "faiss",
        "MemoryClient", "REST", "鉴权", "SQLite", "通知",
        # 同步异步与低层设施
        "AsyncMemory", "to_thread", "asyncio", "异常", "遥测",
    ]

    def test_核心机制都被覆盖(self):
        text = _text()
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 mem0 OSS 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """前序 10 项目的算法专属词一律 FAIL；带语境的通名只禁完整短语。

    mem0 自己不实现下列算法，也不使用下列数据库内核结构。faiss / pgvector /
    qdrant / sqlite 是它合法接入的后端或历史库，不在禁用表里；BM25 / sigmoid /
    词形还原是它自己实现的检索逻辑，也不在禁用表里。
    """

    # faiss / hnswlib / sqlite-vec / sqlite-vector / vectorchord：向量索引算法词
    VECTOR_ALGO_ONLY = [
        "HNSW", "IVF", "vec0", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "IndexHNSW", "SpaceInterface",
        "DELETE_MARK", "VisitedList", "LevelLogger", "mdb_page", "rescore",
        "xBestIndex", "sqlite-vss", "blob_reopen", "影子表", "TurboQuant",
        "BFloat16", "qtype", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple", "nprobe", "efSearch",
    ]
    # leveldb / lmdb / memcached / postgres / aerospike：单机引擎或分布式 KV 结构词
    ENGINE_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "MemTable", "WriteBatch", "skiplist", "InternalKey", "TableCache",
        "COW", "MDB_cursor", "MDB_env", "slab class", "LRU crawler",
        "item_alloc", "as_partition", "as_record", "XDR", "pd_lower",
        "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
    ]
    # 通名：只有连同语境出现才算串词，不能误禁 mem0 自己的正常用词
    CONTEXT_ONLY = [
        "DiskANN(sqlite 语境)", "freelist(lmdb 语境)", "MVCC(PG 语境)",
        "pickle(hnswlib 语境)", "bloom(leveldb 语境)",
        "SIMD 全扫描(sqlite-vector 语境)", "mmap 零拷贝(lmdb 语境)",
        "CQ 队列(memcached 语境)", "assoc(memcached 语境)",
        "fabric(aerospike 语境)", "sprig(aerospike 语境)",
    ]

    def test_没有向量索引算法专属词(self):
        hit = [w for w in self.VECTOR_ALGO_ONLY if w in _text()]
        self.assertEqual(hit, [], f"这些是向量索引项目的算法词，抄错了：{hit}")

    def test_没有数据库引擎专属词(self):
        hit = [w for w in self.ENGINE_ONLY if w in _text()]
        self.assertEqual(hit, [], f"这些是数据库/KV 内核的结构词，抄错了：{hit}")

    def test_没有带语境的通名串词(self):
        hit = [w for w in self.CONTEXT_ONLY if w in _text()]
        self.assertEqual(hit, [], f"这些通名只在别的项目语境里出现才算串词：{hit}")

    def test_没有把平台专属能力写成已实现(self):
        """README 宣传的 temporal / decay / graph memory 在 OSS SDK 里是拒绝或降级路径。"""
        text = _text()
        self.assertNotIn("图遍历", text, "OSS SDK 没有图遍历，不要照 README 编")
        self.assertNotIn("Neo4j 图遍历", text, "Neo4j 只是示例适配器，不是 OSS 主流程")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫完所有 .py，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-agent\mem0"

    # 结构、函数与常量：都由 mem0/ 与 server/ 的真实源码验证过。
    SYMBOLS = [
        # 入口与配置
        "Memory", "AsyncMemory", "MemoryConfig", "MemoryItem", "MemoryType",
        "from_config", "entity_store", "LLMError", "VectorStoreError",
        "DependencyError", "_safe_deepcopy_config",
        # 写入流水线
        "add", "_add_to_vector_store", "_build_filters_and_metadata",
        "_build_session_scope", "_escape_scope_value", "_strip_identity_keys",
        "_IDENTITY_KEYS", "ENTITY_PARAMS", "_validate_and_trim_entity_id",
        "_validate_search_params", "_normalize_expiration_date",
        "_payload_is_expired", "_entity_collection_name", "DELETE_ALL_BATCH_SIZE",
        "_create_memory", "_update_memory", "_delete_memory",
        "_create_procedural_memory", "remove_code_blocks", "extract_json",
        "parse_messages", "parse_vision_messages", "process_telemetry_filters",
        # 检索与打分
        "search", "_search_vector_store", "score_and_rank", "get_bm25_params",
        "normalize_bm25", "ENTITY_BOOST_WEIGHT", "lemmatize_for_bm25",
        "_compute_entity_boosts", "_search_entity", "rerank",
        # 实体抽取与实体存储
        "extract_entities", "extract_entities_batch", "_EntityCandidate",
        "_resolve_candidates", "_add_ner_candidates", "_add_quoted_candidates",
        "_add_topic_phrase_candidates", "_upsert_entity",
        "_existing_entities_by_text", "_remove_memory_from_entity_store",
        "_link_entities_for_memory", "linked_memory_ids", "search_batch",
        # 生命周期
        "get", "get_all", "update", "delete", "delete_all", "history",
        "reset", "close", "_OSSProject", "chat",
        # 后端与工厂
        "VectorStoreBase", "VectorStoreFactory", "LlmFactory",
        "EmbedderFactory", "RerankerFactory", "load_class", "provider_to_class",
        "Qdrant", "FAISS", "keyword_search", "_encode_bm25", "_create_filter",
        "_has_bm25_slot", "SafeUnpickler",
        # 历史、通知与遥测
        "SQLiteManager", "_migrate_history_table", "batch_add_history",
        "get_last_messages", "save_messages", "capture_event", "MEM0_TELEMETRY",
        "FLAG_KEY", "DISPLAYED_VARIANT", "HOLDOUT_VARIANT",
        "display_first_run_notice", "detect_scale_threshold_from_top_k",
        "PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS",
        # 提示词
        "ADDITIVE_EXTRACTION_PROMPT", "AGENT_CONTEXT_SUFFIX",
        "PROCEDURAL_MEMORY_SYSTEM_PROMPT", "generate_additive_extraction_prompt",
        # API 层
        "MemoryClient", "AsyncMemoryClient", "_prepare_payload", "_prepare_params",
        "verify_auth", "require_admin", "_client_error", "_redact_config",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "mem0 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 mem0 源码里找不到：{missing}")

    def test_符号表至少三十个(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "符号表太薄，覆盖不了核心机制")


if __name__ == "__main__":
    unittest.main()
