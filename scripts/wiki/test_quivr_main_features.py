# -*- coding: utf-8 -*-
"""quivr-main 特性清单的门禁（阶段 A）。

十类门禁照 test_pgmq_features.py 结构：
1 特性数区间（T3-大 70–110）2 无 0 图 3 骨架全在 VIZ_KINDS 4 同条不重复骨架
5 标题 + 「让读者看到……从而理解……」理由 ≥14 字 6 平均图数 2–6
7 ≥10 种骨架 8 防串词（前序 10 项目 + 其他 RAG 项目专属词，带语境）
9 源码符号真实性（skipUnless 保护）10 本项目核心机制 CORE 覆盖。

防串说明：Quivr 自己就有 Change Cursor / Subscription / workqueue 的概念，
这些是 CONTEXT.md 的领域词，不是 Pulsar 的 cursor/subscription/backlog；
禁用表只列前序项目与同域 RAG 项目的专属类名/API 名，不误禁通用术语。
Weaviate 的 rescore 量化参数是源码事实（VectorName 哈希含 RescoreLimit），
故禁小写 rescore 但不禁 RescoreLimit 这个真实符号。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import quivr_main_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大档目标 70–110 页；低于 70 漏了整块能力，高于 110 是在按函数切。"""
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 110, f"{n} 条，可能按函数切了")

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


class TestQuivrCoreCoverage(unittest.TestCase):
    """quivr 内容引擎核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "Receipt", "Version", "Manifest", "Part", "Blob", "Corpus", "Record",
        "Withdraw", "幂等", "不可变", "隔离", "归一化", "切分", "嵌入", "Embedding",
        "Segmentation", "recipe", "插件", "Pipeline Plan", "Pin", "manifest",
        "检索", "候选", "重排", "profile", "降级", "searchChain", "查询向量",
        "检索空间", "served", "evaluation", "投影", "代际", "重建", "回填",
        "Operation", "checkpoint", "workqueue", "Temporal", "租约", "reprocess",
        "Saved Query", "Subscription", "Match", "Delivery", "FanOut", "facets",
        "变更日志", "游标", "审计", "principals", "MCP", "apply", "connector",
        "checkpoint", "签名", "重放", "事件聚类", "5-gram", "引语", "槽位",
        "framing", "可见性", "ACL", "法律保留", "Tombstone", "lifecycle",
        "Live", "Issue", "契约", "HTTP API",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 quivr 内容引擎核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词：前序 10 项目 + 其他 RAG 项目专属词一律 FAIL。

    Quivr 自己的 Change Cursor/Subscription/workqueue 是 CONTEXT.md 领域词，
    不在禁用表；带语境的词（如 rescore 量化配置）只在那些语境下禁。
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
    # 本任务附加：其他 RAG 项目的专属项目名/类名/API 名，带语境。
    OTHER_RAG_ONLY = [
        "rag-anything", "RAG-Anything", "docling", "cognita", "HippoRAG",
        "hipporag", "KAG-master", "OpenSPG", "openrag", "mem0", "mem0ai",
        "PageRank", "LightRAG", "GraphRAG", "LlamaIndex",
    ]

    GROUPS_OF_BLEED = (
        FAISS_HNSW_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_KERNEL_ONLY, OTHER_RAG_ONLY,
    )

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目与其他RAG串词(self):
        text = self._text()
        for idx, words in enumerate(self.GROUPS_OF_BLEED):
            hit = [w for w in words if w in text]
            self.assertEqual(hit, [], f"第 {idx + 1} 组串词抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫 .go/.sql，别每个符号重扫；源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\ai-rag\quivr-main"

    # 全部由 internal/、migrations/ 的真实源码验证过。
    SYMBOLS = [
        # 内容模型与发布
        "Source", "Manifest", "Part", "Relation", "VerifiedBlob", "Command",
        "CompanionRole", "MaxCompanions", "Withdrawal", "Receipt", "Record",
        "Version", "ResolvedRelation", "PartBlob", "PackRange", "Publication",
        "StoredVersion", "Work", "SubmissionStore", "MaterializationStore",
        "Accept", "Withdraw", "LookupEntry", "ValidText", "CheckManifest",
        "boundedManifestStructure", "validateSourceBlobIDs", "verifyCompanions",
        "verifyPartBlob", "ErrArtifactMissing", "Hydrated", "SourceRange",
        "SourceExcerpt", "SourceSlices", "partText", "SegmentInput",
        "PluginSegmentation", "lookupReadConcurrency", "lookupRelationConcurrency",
        "maxManifestParts", "maxGenericJSONBytes",
        # 归一化与派生
        "Normalize", "SaveNormalized", "RecordConflict", "CountAttempt",
        "MaxAttemptsCap", "TimeoutCap", "CodeRetriesExhausted", "CodeInvalidOutput",
        "IngestionDescriptor", "PluginDeriver", "PagedIngestionPlugin", "PluginPage",
        "SegmentAndEmbedTimeoutCap", "EnrichmentTimeoutBudget", "ErrSpaceUnowned",
        "LexicalEnricher", "VersionRoute",
        # 检索
        "ProfileVersion", "DefaultProfile", "MaxLimit", "CandidateLimit",
        "MaxQueryCodepoints", "KeywordMatch", "HybridOptions", "Hit", "Result",
        "Degradation", "Route", "Routing", "Projection", "QueryEncoder",
        "Ranker", "ProfileRouter", "SpaceRegistry", "RetrievalSession",
        "invocationID", "ErrPluginInvalid", "recoverGo", "readEach",
        "searchChain", "profileSpend", "addVisibleCandidate", "rankProfile",
        "runDefaultFallback", "recheckServed", "DegradationVectorsUnavailable",
        "DegradationRerankerBudgetExceeded", "DefaultMinRerankBudget",
        "QueryVectorCache", "queryVectorEntries", "queryVectorTimeout",
        "queryVectorFailureTTL", "queryFlight", "SpaceSnapshots",
        "coverageFailureBackoff", "CoverageCache", "coverageKey",
        "RebuildTarget", "RebuildCandidate", "RebuildStore", "rebuildGapSQL",
        "ActivateRebuild", "CheckpointRebuild", "PurgeGeneration", "PurgeVersion",
        "PurgeItem", "DefaultPurgeGrace",
        # 插件协议与计划
        "ManifestFile", "ReservedContributions", "DefaultMaxSegments",
        "DefaultMaxAttempts", "Issue", "protocolSchema", "validateAgainst",
        "leafIssues", "PinConfig", "Pin", "RouteRequired", "RouteOptional",
        "SpaceServed", "SpaceEvaluation", "IngestionDerivation", "Resolve",
        "resolveMembers", "StateRegistered", "StateDraining", "StateInactive",
        "SourceRollback", "Live", "newSnapshot", "WorkOf", "CheckSubscriptionOutput",
        "DecisionMatch", "MaxExplanationRunes", "SigningKeys", "ParseSigningKeys",
        "EnvSigningKeys", "ErrNoPlan", "plugins:admin",
        # 监控与信号
        "Definition", "SavedQueryVersion", "SavedQuery", "SubscriptionVersion",
        "EvaluatorKey", "Engine", "maxConcurrentCalls", "FanOut", "dispatchStep",
        "fanOutPage", "RelationBreakingNew", "RelationWireRelay",
        "RelationRewrittenRelay", "RelationIndependentCorroboration", "BuildReport",
        "shingleSize", "shingles", "foldTokens", "quoteMarks", "KindNumeric",
        "ExtractSlots", "DetectDiscrepancies", "RoundingTolerance", "Evaluate",
        # 连接器、上传、可见性
        "KeyPrefix", "IsConnectorKey", "ConnectorVersion", "DefaultMaxPages",
        "MaxSubmissionConcurrency", "DefaultAttachmentBudget", "BlobGrants",
        "ReceiptChecker", "Progress", "Signature", "validateSignature",
        "ReplayStore", "WebhookPath", "WebhookURL", "MaxUploadBytes",
        "ErrVerificationMismatch", "Grant", "Sources", "ValidMode",
        "MaxPrincipals", "compileVisibility", "recordACLRestrictedProperty",
        # 适配器、调度与在线命令
        "BeginRebuild", "rankAgainstRoute", "Quarantined", "ReprocessSize",
        "stuckSQL", "ReadChanges", "StartChanges", "CountFacets", "facetRows",
        "VectorName", "legacyVector", "tenantContext", "itemProperty",
        "analyzedProperty", "maxItemPassages", "passageBM25K1",
        "ModalityCenteringFirstOrder", "DefaultModalityCenteringBeta",
        "Intent", "IntentSource", "dispatchAttempt", "dispatchSettle",
        "ingestionDispatchBatch", "pollIntents", "EnvAPIURL", "ExitDenied",
        "ExitUnavailable", "mcpHandlers", "MCPProfiles", "applyRun", "journalFile",
        "DefaultRetention", "ResyncURL", "ValidActorID", "RecordTarget",
        "AfterCommit", "Admit", "WorkContext",
        # 迁移表与索引
        "corpus_projection_routes", "projection_generations", "operation_outbox",
        "queue_document_attempts", "queue_backlog_snapshots",
        "bulk_ingestion_outbox", "bulk_ingestion_batches", "projection_coverage",
        "monitoring_checkpoints",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "quivr-main 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".go", ".sql"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 quivr-main 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
