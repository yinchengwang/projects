# -*- coding: utf-8 -*-
"""pgroonga 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + pgroonga 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖全文检索、索引方法、分词、查询语法、打分、更新同步、
  JSONB、WAL/crash safer/custom scan 等核心机制
- 防串项目：向量项目（faiss/hnswlib/sqlite-vec/vectorchord 等）的索引算法词、
  postgres 内核专属词（pgroonga 是扩展不是内核）、单机 KV 词都不许出现；
  pgroonga 自己的 WAL / pgroonga_vacuum / 词典 trie 不算串词
- 防虚构：清单与理由里引用的 pgroonga 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pgroonga_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T1-小档目标 30–45 页；门禁区间用 28–46。"""
        n = len(_all())
        self.assertGreaterEqual(n, 28, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 46, f"{n} 条，可能按函数切了")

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


class TestPgroongaCoreCoverage(unittest.TestCase):
    """全文检索扩展核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "全文检索", "分词", "查询语法", "打分", "pgroonga_handler", "amapi",
        "sources 表", "词典", "tokenizer", "normalizer", "lexicon", "match",
        "query", "regexp", "prefix", "similar", "semantic", "score",
        "pgroonga_score", "JSONB", "WAL", "crash safer", "rmgr", "redo",
        "custom scan", "GUC", "tokenize", "query_expand", "highlight", "vacuum",
        "alias", "RLS", "standby", "applier", "GRN_OP", "PGrnScanOpaque",
        "PGrnInsert", "PGrnWAL", "maxRecordSize", "prefix_rk", "策略号",
        "倒排", "ctid", "同义词", "XXH3",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pgroonga 全文检索核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：向量项目、postgres 内核、单机 KV 的词一律 FAIL。

    pgroonga 自己有 WAL / pgroonga_vacuum / 词典 trie，这些不在禁用表里。
    通名（freelist / DiskANN / RaBitQ 等）按设计文档要求带语境才禁，
    这里用「lmdb freelist」「sqlite-vec DiskANN」这种带语境的写法。
    """

    # faiss / hnswlib / sqlite-vec / vectorchord 等向量索引项目专属
    VECTOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "sqlite_vec", "vec0", "HNSW", "IVF",
        "DiskANN", "MinimaxHeap", "VisitedTable", "nprobe", "efSearch",
        "prune_headroom", "count_below", "RaBitQ", "Panorama", "Cagra",
        "2Level", "IndexHNSW", "SpaceInterface", "DELETE_MARK", "VisitedList",
        "LevelLogger", "rabitq varlena", "vchordg", "vchordrq", "amrescan",
        "amgettuple", "sqlite-vec DiskANN", "sqlite-vector",
    ]
    # postgres 内核专属（pgroonga 是扩展，不碰页布局与元组可见性）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "TOAST", "B-tree", "pgpass", "LSN", "checkpoint", "BufPage",
    ]
    # 单机 KV / SQL 引擎专属（pgroonga 是全文检索扩展，不是 LSM/B+ 树/缓存）
    KV_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "bloom",
        "MemTable", "WriteBatch", "skiplist", "leveldb", "lmdb", "COW",
        "mdb_page", "MDB_", "lmdb freelist", "mmap 零拷贝", "slab class",
        "LRU crawler", "CAS token", "item_alloc", "memcached", "as_partition",
        "fabric", "as_record", "XDR", "sprig", "xBestIndex", "blob_reopen",
        "sqlite-vss", "影子表", "rescore", "TurboQuant", "BFloat16", "qtype",
        "SIMD 全扫描", "B+ 树",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_postgres_内核专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 内核的词，抄错了：{hit}")

    def test_没有单机_KV_专属词(self):
        text = self._text()
        hit = [w for w in self.KV_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是单机 KV 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 pgroonga 符号必须真实存在于源码。

    一次扫完所有 .c/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pgroonga"

    # 核心结构、函数与常量：都由 src/ 的真实源码验证过。
    SYMBOLS = [
        # handler / 索引创建 / 构建
        "pgroonga_handler", "PGrnCreate", "PGrnCreateCheckType",
        "PGrnCreateLexicon", "PGrnCreateDataColumn", "PGrnCreateIndexColumn",
        "PGrnCreateSourcesTable", "PGrnSetSources", "PGrnIsForFullTextSearchIndex",
        "PGrnIsRegexpStrategyIndex", "PGrnIsRegexpStrategyV2Index",
        "PGrnIsForRegexpSearchIndex", "PGrnIsForPrefixSearchIndex",
        "PGrnIsForSemanticSearchIndex", "PGrnIsForInclude", "PGrnIsJSONBIndex",
        "PGrnBuildCallback", "PGrnInsert", "PGrnInsertColumn",
        "PGrnNeedMaxRecordSizeUpdate", "PGrnUpdateMaxRecordSize",
        "PGrnComputeSize", "PGrnBuildStateData", "PGrnPrimaryKeyColumn",
        "pgroonga_build_copy_source_execute", "grn_obj_flush_recursive",
        # 扫描 / 搜索 / 条件 / 排序 / score
        "PGrnScanOpaqueData", "PGrnScanOpaqueInit", "PGrnScanOpaqueReinit",
        "PGrnScanOpaqueFin", "PGrnScanOpaqueResolveID", "PGrnSearch",
        "PGrnSort", "PGrnRangeSearch", "PGrnFillBorder",
        "PGrnIsMeaningfullMaxBorderValue", "PGrnIsMeaningfullMinBorderValue",
        "PGrnSearchBuildCondition", "PGrnSearchBuildConditionQuery",
        "PGrnSearchBuildConditionLikeMatch", "PGrnSearchBuildConditionLikeRegexp",
        "PGrnSearchBuildConditionPrefixRK", "PGrnSearchBuildConditionScript",
        "PGrnSearchBuildConditionSemanticSearch",
        "PGrnSearchBuildConditionBinaryOperation",
        "PGrnSearchBuildConditionPrepareCondition", "PGrnSearchDataInit",
        "PGrnSearchDataFree", "PGrnSearchData", "PGrnContext",
        "PGrnCollectScore", "PGrnCollectScoreGetScore",
        "PGrnCollectScoreOneColumnPrimaryKey",
        "PGrnCollectScoreMultiColumnPrimaryKey", "PGrnCollectScoreCtid",
        "PGrnCtidPack", "PGrnCtidUnpack", "PGrnCtidIsAlive",
        "pgroonga_score", "pgroonga_score_row", "pgroonga_score_ctid",
        "pgroonga_table_name", "pgroonga_command", "pgroonga_command_escape_value",
        # 操作符族 / SQL 函数族
        "PGrnMatchStrategyNumber", "PGrnMatchStrategyV2Number",
        "PGrnQueryStrategyNumber", "PGrnRegexpStrategyNumber",
        "PGrnPrefixRKStrategyV2Number", "pgroonga_match_text",
        "pgroonga_match_text_condition", "pgroonga_match_text_condition_with_scorers",
        "pgroonga_query_text", "pgroonga_regexp_text", "pgroonga_similar_text",
        "pgroonga_script_text", "pgroonga_prefix_text", "pgroonga_prefix_rk_text",
        "pgroonga_equal_text", "pgroonga_match_in_text", "pgroonga_query_escape",
        "pgroonga_query_expand", "pgroonga_query_extract_keywords",
        "pgroonga_normalize", "pgroonga_tokenize", "pgroonga_highlight_html",
        "pgroonga_snippet_html", "pgroonga_match_positions_byte",
        "pgroonga_match_positions_character", "pgroonga_language_model_vectorize",
        "pgroonga_index_column_name_name", "pgroonga_index_column_name_index",
        # custom scan / 顺序搜索 / 并行
        "PGrnCustomScanEnable", "PGrnSetRelPathlistHook", "PGrnPlanCustomPath",
        "PGrnCreateCustomScanState", "PGrnBeginCustomScan", "PGrnExecCustomScan",
        "PGrnEndCustomScan", "PGrnReScanCustomScan", "PGrnEstimateDSMCustomScan",
        "PGrnInitializeDSMCustomScan", "PGrnInitializeWorkerCustomScan",
        "PGrnParallelScanAcquire", "PGrnScanState", "PGrnPathMethods",
        "PGrnExecuteMethods", "PGrnSequentialSearchDatum",
        "PGrnSequentialSearchExecute", "PGrnSequentialSearchSetQuery",
        "PGrnSequentialSearchSetMatchTerm", "PGrnSequentialSearchSetEqualText",
        "PGrnSequentialSearchSetPrefix", "PGrnSequentialSearchSetRegexp",
        "PGrnSequentialSearchSetScript", "PGRN_SEQUENTIAL_SEARCH_QUERY",
        "PGRN_SEQUENTIAL_SEARCH_EQUAL_QUERY", "vacuumFrequency",
        # 分词 / token / 选项
        "PGrnTokenizeSetModule", "PGrnTokenizeCreateArray", "PGrnTokenize",
        "PGrnToken", "PGrnInitializeTokenize", "PGrnFinalizeTokenize",
        "PGrnInitializeNormalize", "PGrnFinalizeNormalize", "PGrnOptions", "PGrnResolvedOptions",
        "PGrnResolveOptionValues", "PGrnOptionUseCase", "PGrnEnablePlugins",
        "PGRN_LEXICON_TYPE_HASH_TABLE", "PGRN_LEXICON_TYPE_PATRICIA_TRIE",
        "PGRN_LEXICON_TYPE_DOUBLE_ARRAY_TRIE",
        "PGRN_RELATION_GET_LOCATOR_NUMBER", "PGrnKeywordsUpdateTable",
        "PGrnKeywordsSetNormalizer", "PGrnCreateSimilarTemporaryLexicon",
        "PGrnInitializeHighlightHTML",
        # JSONB 三表
        "PGrnJSONBCreateData", "PGrnJSONBInsertData", "PGrnJSONBCreate",
        "PGrnJSONBInsert", "PGrnJSONBInsertContainer",
        "PGrnJSONBBuildSearchCondition", "PGrnJSONBLookupPathsTable",
        "PGrnJSONBLookupValuesTable", "PGrnJSONBLookupTypesTable",
        "PGrnJSONBLookupFullTextSearchLexicon", "PGrnJSONBSetSource",
        "PGrnJSONBIteratorTokenToString", "PGrnJSONBValueTypeToString",
        "PGrnJSONBParse", "pgroonga_match_jsonb", "pgroonga_query_jsonb",
        "pgroonga_script_jsonb", "pgroonga_match_script_jsonb",
        "PGRN_JSON_GENERATE_PATH_IS_ABSOLUTE",
        # WAL / 资源管理器 / crash safer / standby
        "PGrnWALStart", "PGrnWALFinish", "PGrnWALAbort", "PGrnWALData",
        "PGrnWALInsertStart", "PGrnWALInsertFinish", "PGrnWALInsertColumn",
        "PGrnWALInsertKey", "PGrnWALBulkInsertStart", "PGrnWALBulkInsertFinish",
        "PGrnWALApply", "PGrnWALResourceManagerIsOnlyEnabled",
        "PGRN_WAL_ACTION_INSERT", "PGRN_WAL_RESOURCE_MANAGER_ID",
        "PGRN_WAL_RECORD_CREATE_TABLE", "PGRN_WAL_RECORD_INSERT",
        "PGRN_WAL_RECORD_BULK_INSERT", "PGrnWRMRedoData", "PGrnWRMContext",
        "GRN_WAL_ROLE_PRIMARY", "pgroonga_wal_apply_index",
        "pgroonga_wal_apply_all", "pgroonga_wal_status",
        "pgroonga_wal_truncate_index", "pgroonga_wal_truncate_all",
        "pgroonga_wal_set_applied_position_all", "pgroonga_crash_safer_main",
        "pgroonga_crash_safer_flush_one", "pgroonga_crash_safer_reindex_one",
        "pgroonga_crash_safer_reindexing", "fsync_fname",
        "pgrn_crash_safer_statuses_entry", "pgrn_crash_safer_statuses_use",
        "pgrn_crash_safer_statuses_release",
        "PGRN_CRASH_SAFER_STATUSES_VERSION", "flushStartFailed",
        "nUsingProcesses", "preparePID", "LW_SHARED", "LW_EXCLUSIVE",
        "pgroonga_standby_maintainer_main", "pgroonga_wal_applier_main",
        "MaxParallelWALAppliersPerDB",
        # 运维 / 诊断 / 权限 / 别名 / 状态
        "pgroonga_vacuum", "pgroonga_is_writable", "pgroonga_set_writable",
        "PGrnIsWritable", "PGrnSetWritable", "PGrnRemoveUnusedTable",
        "PGrnRemoveUnusedTables", "pgroonga_list_broken_indexes",
        "pgroonga_physical_table_names", "pgroonga_database_remove",
        "PGrnAliasAdd", "PGrnAliasDelete", "PGrnAliasLookupColumn",
        "PGrnIndexStatusDelete", "PGrnIndexStatusGetMaxRecordSize",
        "PGrnIndexStatusGetWALAppliedPosition",
        "PGrnIndexStatusSetWALAppliedPosition",
        "PGRN_INDEX_ONLY_SCAN_THRESHOLD_SIZE", "PGrnCheckRLSEnabled",
        "PGrnCheckRLSEnabledSeqScan", "PGrnResetRLSEnabled",
        "PGrnVariablesApplyInitialValues", "PGrnCostEstimateUpdateSelectivity",
        "PGrnEnableRLS", "PGrnIsRLSEnabled", "check_enable_rls",
        "EEOP_FUNCEXPR", "fcinfo_data", "grn_obj_is_locked",
        "PGrnIndexIsPGroonga", "PGrnInitializeGroongaFunctions",
        "grn_expr_syntax_escape_query", "XXH3", "pg_atomic_fetch_add_u32",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pgroonga 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pgroonga 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
