# -*- coding: utf-8 -*-
"""typechat 特性清单的门禁。

- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面、
  平均图数、骨架种类、字数按页型累加
- 项目专属：CORE 词表覆盖 schema / prompt / 校验 / 修复 / 翻译 / LLM 输出等机制
- 防串项目：前序 10 项目的专属词（带语境）都不许出现在本清单里
- 防虚构：清单与理由里引用的 typechat 符号必须能在真实源码里搜到，
  源码不在本机时跳过，不让 CI 在无源码环境红掉
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import typechat_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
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


class TestTypeChatCoreCoverage(unittest.TestCase):
    """类型驱动 / schema / 校验 / 修复 / 翻译 / LLM 输出的核心机制必须在。"""

    CORE = [
        "类型", "schema", "prompt", "system", "user", "校验", "validate",
        "修复", "repair", "翻译", "translate", "LLM", "JSON", "模型",
        "Result", "枚举", "diagnostic", "Zod", "TypeScript", "Python",
        "pydantic", "程序", "@steps", "重试", "temperature", "token",
        "多模态", "模型输出", "preamble", "虚拟编译器", "花括号",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 typechat 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 个项目的专属词不许出现在 typechat 清单里。

    这些词都是向量索引 / 单机 LSM / B+ 树 / 缓存 / 分布式 KV / PG 内核的
    机制名，typechat 一样都不实现；通用的「索引」「B+ 树」概念不在禁用表。
    括号里带语境的通名（DiskANN/RaBitQ/freelist）按设计文档只在对应语境禁。
    """

    # faiss / hnswlib 专属
    VECTOR_ONLY = [
        "faiss", "hnswlib", "IndexHNSW", "RaBitQ", "Panorama", "Cagra", "2Level",
        "MinimaxHeap", "VisitedTable", "SpaceInterface", "DELETE_MARK",
        "VisitedList", "LevelLogger", "nprobe", "efSearch", "prune_headroom",
        "count_below",
    ]
    # sqlite-vec / sqlite-vector / vectorchord 专属
    SQLITE_VECTOR_ONLY = [
        "vec0", "DiskANN", "xBestIndex", "sqlite-vss", "blob_reopen", "影子表",
        "TurboQuant", "BFloat16", "qtype", "vchordg", "vchordrq",
        "rabitq varlena", "amrescan", "amgettuple",
    ]
    # leveldb / lmdb 专属
    KV_STORAGE_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit", "bloom",
        "MemTable", "WriteBatch", "skiplist", "COW", "mdb_page", "freelist",
        "MDB_cursor", "MDB_env", "mmap 零拷贝",
    ]
    # memcached / aerospike 专属
    CACHE_DIST_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    # postgres 专属
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "WAL", "TOAST", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_sqlite_向量与_vectorchord_专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite 向量/vectorchord 的词，抄错了：{hit}")

    def test_没有单机存储引擎专属词(self):
        text = self._text()
        hit = [w for w in self.KV_STORAGE_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb/lmdb 的词，抄错了：{hit}")

    def test_没有缓存与分布式专属词(self):
        text = self._text()
        hit = [w for w in self.CACHE_DIST_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 memcached/aerospike 的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 typechat 符号必须真实存在于源码。

    一次扫完所有 .ts/.py/.mts/.json/.md/.yml，别每个符号都重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\ai-agent\typechat"

    SYMBOLS = [
        # 翻译器与 prompt
        "createJsonTranslator", "TypeChatJsonTranslator", "TypeChatTranslatorOptions",
        "promptLayout", "schema-first", "legacy", "createSystemPrompt", "createRequestPrompt",
        "getLegacyPromptParts", "createRepairPrompt", "validateInstance", "attemptRepair",
        "stripNulls", "getSchemaText", "getTypeName", "PromptSection", "PromptContent",
        "MultimodalPromptContent", "TextPromptContent", "ImagePromptContent", "ImageUrl",
        "promptPreamble", "typeChatSchemaValidation",
        # 解析/修复/结果
        "withResponseMetadata", "TypeChatMetadata", "TypeChatResponseMetadata",
        "TypeChatTokenUsage", "responseText", "metadata",
        # TS 校验器/编译器
        "createTypeScriptJsonValidator", "createTypeScriptJsonValidatorWithCompiler",
        "TypeScriptJsonValidator", "TypeScriptCompiler", "createCompiler", "CompilerHost",
        "CompilerProject", "createVirtualFileSystem", "validateSchema", "validateJson",
        "getStringEnumTypeTexts", "getEnumInfo", "getEnumTypeTexts", "getAssignments",
        "collectEnumInfo", "collectEnumTypeTexts", "describeAssignment", "expandMissingProperties",
        "flattenDiagnostic", "CompilerDiagnostic", "CompilerAssignment",
        "createUniqueJsonWireTypeName", "createJsonWireTypeDefinition",
        "normalizeJsonWireTypeNames", "normalizeDiagnosticText", "skipTemplateLiteral",
        "findTypeArgumentEnd", "createModuleTextFromJson", "configFileName", "schemaFileName",
        "jsonFileName", "schemaValidationFileName", "libText",
        # Zod
        "createZodJsonValidator", "getZodSchemaAsTypeScript", "safeParse", "getTypeKind",
        "getTypePrecedence", "getTypeIdentity", "ZodTypeKind", "expandingTypes",
        # Program
        "createProgramTranslator", "createModuleTextFromProgram", "evaluateJsonProgram",
        "Program", "FunctionCall", "Expression", "ResultReference", "JsonValue",
        "@steps", "@func", "@args", "@ref", "isValidFunctionName", "describeProgram",
        "programSchemaText", "onCall",
        # 模型接入
        "createLanguageModel", "createOpenAILanguageModel", "createAzureOpenAILanguageModel",
        "createOpenAILanguageModelFromClient", "TypeChatLanguageModel", "TokenProvider",
        "ChatCompletionClient", "ResponsesClient", "useResponsesApi", "isResponsesApiUrl",
        "retryMaxAttempts", "retryPauseMs", "timeoutMs", "maxResponseBytes",
        "defaultTimeoutMs", "defaultMaxResponseBytes", "fetchWithTimeout", "readResponseJson",
        "readModelResponse", "getRetryDelayMs", "isTransientHttpError", "responseMetadata",
        "completionResult", "proxySettingsFromEnv", "resolveProxySettings",
        "resolveProxyDispatcher", "importUndici", "EnvHttpProxyAgent", "ProxyAgent",
        "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "OPENAI_ENDPOINT", "AZURE_OPENAI_ENDPOINT",
        "temperature", "OPENAI_ORGANIZATION",
        # Python
        "python_type_to_typescript_schema", "python_type_to_typescript_nodes",
        "TypeScriptSchemaConversionResult", "TypeScriptNodeTranslationResult",
        "declare_type", "declare_property", "reserve_name",
        "inherited_type_arguments", "attribute_identical_in_all_bases",
        "ts_declaration_to_str", "ts_type_to_str", "InterfaceDeclarationNode",
        "TypeAliasDeclarationNode", "PropertyDeclarationNode", "TypeReferenceNode",
        "UnionTypeNode", "InitVar", "ClassVar", "TypedDict", "TypeAliasType",
        "TypeChatValidator", "validate_object", "TypeAdapter",
        "_max_repair_attempts", "_has_unmigrated_request_hook", "_create_system_prompt",
        "_create_request_prompt", "_get_legacy_prompt_parts", "_create_repair_prompt",
        "HttpxLanguageModel", "AsyncContextManager", "_responses_completion_result",
        "_normalize_prompt", "_read_capped", "_ResponseTooLargeError", "_TRANSIENT_ERROR_CODES",
        "_token_provider", "_use_responses_api", "processRequests", "readline",
        # 示例
        "createAgentRouter", "taskClassifier", "handlerUnknownTask", "routeRequest",
        "localParser", "parseOut", "getLastTrackList", "shuffleOn", "shuffleOff",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "typechat 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".ts", ".py", ".mts", ".json", ".md", ".yml"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 typechat 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
