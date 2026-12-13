# -*- coding: utf-8 -*-
"""marqo 特性清单的门禁（T0-微档）。

十类判据，前五类与 test_agentlite_features / test_faiss_features 同构：
- 颗粒度：页数落在 T0-微（20–32）、分组≥3、深页白名单不多不少
- 图规划：无 0 图、骨架合法且同条不重复、理由写卡点不写画面、骨架种数、字数按页型累加
- 核心覆盖：CORE 关键词（≥20）必须全部出现在清单文本里
- 防串项目：他库专有词（进程内索引库、SQL 扩展、其它向量库的段管理）一律 FAIL
- 真实符号：SYMBOLS（≥30）必须能在源码里搜到

后五类是本项目自己的判据：
- 源码锚点：docstring 里每条 `src/marqo/….py 起-止` 必须在盘上真实存在且跨度合法
- 深页纪律：深页比例落在 1/5–1/2，且每条深页都跨≥2 个源文件（docstring 里点过名）
- 命名与分组：分组名按 A–E 有序、特性名唯一、能力描述讲用户能做什么
- 档位纪律：与 repo_scale 的 T0-微 记录一致，不靠手写区间自我声明
- 诚实性：docstring 必须写明真实规模与本版本没有的机制（hybrid / 查询语言 / 分片路由）
"""
import os
import re
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import marqo_features as F


def _source_root():
    """源码根：优先用仓库登记表（`R.root_for('marqo')`），掉不到再退回硬编码。"""
    try:
        import wiki_repo_roots
        found = wiki_repo_roots.root_for("marqo")
        if found:
            return str(found)
    except Exception:  # pragma: no cover - 登记表不可用时走硬编码
        pass
    return r"D:\opensource-repos\vector\marqo"


ROOT = _source_root()
SRC = os.path.join(ROOT, "src")


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


def _text():
    """清单的可判文本：特性名 + 能力描述 + 图标题与理由（不含 docstring）。"""
    return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                    for _, f, c, figs in _all())


class TestGranularity(unittest.TestCase):
    def test_特性数落在T0微区间(self):
        """T0-微档（4,379 行 / 36 文件）目标 20–32 页；低于 20 是漏块，高于 32 是按函数切。"""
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

    def test_每特性二到四张图(self):
        """T0 项目每条 2–4 图：少于 2 讲不清结构，多于 4 是没有取舍。"""
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 张图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 张图，太多了")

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
                    self.assertGreaterEqual(len(title), 10, f"{f}: 标题太短 —— {title}")
                    self.assertGreaterEqual(len(why), 20, f"{f}: 理由太短 —— {why}")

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


class TestMarqoCoreCoverage(unittest.TestCase):
    """marqo 的核心机制必须在，缺一个就是漏了整块机制。

    这些不是函数名清单，而是「读完之后应该能对用户讲清楚的概念」：
    客户端/HTTP 层、索引 meta 与字段命名约定、写入切块、检索分发与合并、模型注册与 ONNX。
    """

    CORE = [
        # A 客户端与 HTTP
        "Client", "Config", "HttpRequests", "MarqoApiError",
        # B 索引创建与 meta 缓存
        "knn", "ef_search", "__chunks", "neural_settings", "index_defaults",
        "IndexInfo", "knn_vector", "hnsw", "nmslib",
        # C 文档写入与预处理
        "bulk", "JSONL", "split_text", "split_overlap", "chunk_image", "PatchifySimple",
        # D 搜索分发与向量检索
        "NEURAL", "LEXICAL", "nested", "msearch", "inner_hits", "score_mode",
        # E 模型注册与 ONNX
        "vectorise", "MODEL_PROPERTIES", "loaders", "SBERT_ONNX", "onnxruntime",
    ]

    def test_核心机制都被覆盖(self):
        text = _text()
        missing = [kw for kw in self.CORE if kw not in text]
        self.assertEqual(missing, [], f"缺 marqo 核心机制：{missing}")

    def test_核心词条数达标(self):
        self.assertGreaterEqual(len(self.CORE), 20, "CORE 少于 20 条，覆盖不住机制面")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL。

    marqo 自己是内存里的 Python 客户端，索引与打分在 OpenSearch；
    所以出现进程内索引库的类名、SQL 扩展的访问方法、别的库的段管理词，都说明抄错了。
    反面：hnsw / nmslib / knn 是本项目 mapping 里的合法字段值，**不在禁用表**里。
    """

    FAISS_ONLY = ["IndexFlat", "IndexIVF", "index_factory", "RaBitQ", "Panorama",
                  "Cagra", "MinimaxHeap", "InvertedLists", "Clustering"]
    HNSWLIB_ONLY = ["hnswlib", "SpaceInterface", "VisitedList", "LevelLogger", "DELETE_MARK"]
    PGVECTOR_ONLY = ["varlena", "opclass", "ivfflat", "pgvector", "heaptids"]
    MILVUS_ONLY = ["Milvus", "段合并", "Compaction", "segment合并", "Segcore"]
    QDRANT_ONLY = ["Qdrant", "segment优化", "WAL重放"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "TurboQuant"]
    LEVELDB_ONLY = ["SSTable", "MemTable", "WriteBatch", "VersionEdit", "leveldb"]
    LMDB_ONLY = ["mdb_page", "MDB_env", "freelist", "lmdb"]
    MEMCACHED_ONLY = ["slab class", "item_alloc", "LRU crawler", "memcached"]
    POSTGRES_ONLY = ["HeapTuple", "pg_class", "pd_lower", "TOAST"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "milvus": MILVUS_ONLY,
        "qdrant": QDRANT_ONLY,
        "sqlite": SQLITE_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "postgres": POSTGRES_ONLY,
    }

    def test_没有他库专属词(self):
        text = _text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")

    def test_本库合法词没被误禁(self):
        """hnsw / nmslib / knn 是 marqo mapping 里的值，不能被当成他库词。"""
        banned = {w for words in self.GROUPS.values() for w in words}
        for own in ("hnsw", "nmslib", "knn"):
            with self.subTest(word=own):
                self.assertNotIn(own, banned)


class TestRealSymbols(unittest.TestCase):
    """清单与理由里暗引的符号必须真实存在于 marqo 源码（一次扫完，别逐个重扫）。"""

    # 全部由 src/marqo/ 下的真实源码验证过；T0 项目从 36 个文件里挑 60+ 个真实名字。
    SYMBOLS = [
        # A 客户端与 HTTP
        "Client", "_turn_off_auto_create_index", "_ensure_nltk_setup", "_base64url_encode",
        "Index", "_batch_request", "_maybe_datetime", "Config", "set_url",
        "cluster_is_remote", "cluster_is_s2search", "indexing_device", "search_device",
        "HttpRequests", "send_request", "ALLOWED_OPERATIONS", "OPERATION_MAPPING",
        "MarqoError", "MarqoApiError", "MarqoNonNeuralIndexError",
        "MarqoCommunicationError", "MarqoTimeoutError", "construct_authorized_url",
        "qualified_version",
        # B 索引创建与 meta 缓存
        "create_vector_index", "_autofill_neural_settings", "get_default_neural_index_settings",
        "IndexInfo", "get_vector_properties", "get_text_properties", "get_neural_settings",
        "index_info_cache", "populate_cache", "refresh_index", "empty_cache", "get_cache",
        "get_index_info", "add_customer_field_properties", "get_cluster_indices",
        "validate_field_name", "validate_doc", "validate_vector_name",
        "validate_searchable_vector_props", "NeuralField", "NeuralSettingsField",
        "MediaType", "MlModel", "SearchMethod", "SplitMethod", "vector_prefix",
        "MAX_VECTOR_SEARCH_RESULT_COUNT", "INDEX_NAMES_TO_IGNORE",
        "ILLEGAL_CUSTOMER_FIELD_NAME_CHARS", "dicts_to_jsonl", "generate_vector_name",
        "truncate_dict_vectors",
        # C 文档写入与预处理
        "split_text", "_splitting_functions", "_reconstruct_multi_list",
        "check_make_string_valid", "chunk_image", "PatchifySimple", "PatchifyPytorch",
        "patchify_image", "filter_boxes", "rescale_box", "generate_boxes",
        "greedy_select", "distance_matrix", "get_centers", "calc_area",
        "load_pytorch_rcnn", "load_rcnn_image", "get_default_rcnn_params",
        "IndexChunk", "add_documents_mp", "_run_chunker", "get_processes",
        "get_device_ids", "get_gpu_count", "get_max_processes", "get_threads_per_process",
        # D 搜索分发与向量检索
        "_lexical_search", "_vector_text_search", "_clean_doc", "sort_chunks", "sort_docs",
        "format_ordered_docs_simple", "format_ordered_docs_preserving",
        # E 模型注册与 ONNX
        "vectorise", "_create_model_cache_key", "_load_model", "_get_model_loader",
        "get_model_properties", "_convert_vectorized_output", "_check_output_type",
        "clear_loaded_models", "load_model_properties", "_get_model_load_mappings",
        "_get_clip_properties", "_get_sbert_properties", "_get_hf_properties",
        "_get_sbert_onnx_properties", "_get_random_properties", "_get_sbert_test_properties",
        "available_models", "MODEL_PROPERTIES", "SBERT_ONNX", "ModelCache",
        "_get_onnx_provider", "_convert_to_onnx", "_load_sbert_session", "_prepare",
        "mean_pooling", "cls_pooling", "AutoModelForSentenceEmbedding", "HF_MODEL", "SBERT",
        "CLIP", "encode_text", "encode_image", "_is_image", "format_and_load_CLIP_image",
        "Random", "sentence_to_hash", "get_default_device", "get_default_normalization",
        "get_default_seq_length", "FloatTensor", "ImageType",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "marqo 源码不在本机")
    def test_符号能在源码里找到(self):
        parts = []
        for dirpath, _dirnames, filenames in os.walk(SRC if os.path.isdir(SRC) else ROOT):
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                try:
                    with open(os.path.join(dirpath, name), encoding="utf-8",
                              errors="ignore") as fh:
                        parts.append(fh.read())
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "真实符号不足 30 个")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 marqo 源码里找不到：{missing}")


class TestSourceAnchors(unittest.TestCase):
    """docstring 里的「源码锚点」必须是实测行号，不是估的。

    锚点格式：`src/marqo/xxx.py  起-止`。起止都必须落在文件真实行数内，
    且覆盖到 src/marqo 下**全部 35 个非空 py**（空 __init__ 不用点）。
    """

    ANCHOR_RE = re.compile(r"^\s{2}(src/marqo/[\w/]+\.py)\s+(\d+)-(\d+)", re.M)

    def _anchors(self):
        return self.ANCHOR_RE.findall(F.__doc__ or "")

    def test_锚点不少于三十条(self):
        anchors = self._anchors()
        self.assertGreaterEqual(len(anchors), 30, f"只有 {len(anchors)} 条锚点")

    @unittest.skipUnless(os.path.isdir(ROOT), "marqo 源码不在本机")
    def test_每条锚点文件存在且行号合法(self):
        bad = []
        for rel, start, end in self._anchors():
            path = os.path.join(ROOT, rel.replace("/", os.sep))
            if not os.path.isfile(path):
                bad.append((rel, "文件不存在"))
                continue
            with open(path, encoding="utf-8", errors="ignore") as fh:
                total = sum(1 for _ in fh)
            if not (1 <= int(start) <= int(end) <= total):
                bad.append((rel, f"{start}-{end} 超出 1-{total}"))
        self.assertEqual(bad, [], f"锚点与源码不符：{bad}")

    @unittest.skipUnless(os.path.isdir(ROOT), "marqo 源码不在本机")
    def test_锚点覆盖主要机制文件(self):
        src = os.path.join(ROOT, "src")
        real = []
        for dirpath, _dirnames, filenames in os.walk(src):
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                full = os.path.join(dirpath, name)
                with open(full, encoding="utf-8", errors="ignore") as fh:
                    if sum(1 for _ in fh) > 0:
                        real.append(os.path.relpath(full, ROOT).replace("\\", "/"))
        listed = {rel for rel, _, _ in self._anchors()}
        missing = sorted(set(real) - listed)
        self.assertEqual(missing, [], f"这些非空源文件没有锚点：{missing}")


class TestDeepPageDiscipline(unittest.TestCase):
    """深页不是标签，是承诺：≥2,500 字的机制链才配。

    可自动判的两条：比例落在 1/5–1/2；每条深页在 docstring 的判据段里
    都点名了 ≥2 个源文件（说明它真跨文件，不是单函数包装）。
    """

    DEEP_LINE_RE = re.compile(r"^\s{2}(\S.*?) —— (.+)$", re.M)

    def test_深页比例合理(self):
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.2, f"深页只占 {ratio:.0%}，机制链没标出来")
        self.assertLessEqual(ratio, 0.5, f"深页占 {ratio:.0%}，标得太松")

    def _declared_files(self):
        """docstring 判据段里 `特性 —— a.py + b.py …` 的文件清单。"""
        doc = F.__doc__ or ""
        out = {}
        for feat, files in self.DEEP_LINE_RE.findall(doc):
            if feat.strip() in F.DEEP:
                out[feat.strip()] = re.findall(r"[\w/]+\.py", files)
        return out

    def test_深页都在判据段里点了名(self):
        declared = self._declared_files()
        missing = sorted(set(F.DEEP) - set(declared))
        self.assertEqual(missing, [], f"这些深页没在 docstring 判据段列文件：{missing}")

    def test_每条深页都跨两个以上源文件(self):
        for feat, files in self._declared_files().items():
            with self.subTest(feature=feat):
                self.assertGreaterEqual(len(files), 2,
                                        f"深页 {feat} 只点了 {files}，跨文件不足以撑 2,500 字")

    @unittest.skipUnless(os.path.isdir(ROOT), "marqo 源码不在本机")
    def test_深页点名的文件真实存在(self):
        """判据段写的是裸文件名（如 backend.py），按 basename 在 src/marqo 下找。

        裸名允许，但必须真的存在，且同名文件只能有一处——出现两处就说明点名不精确。
        """
        src = os.path.join(ROOT, "src", "marqo")
        by_name = {}
        for dirpath, _dirnames, filenames in os.walk(src):
            for name in filenames:
                if name.endswith(".py"):
                    by_name.setdefault(name, []).append(
                        os.path.relpath(os.path.join(dirpath, name), src).replace("\\", "/"))

        bad, ambiguous = [], []
        for feat, files in self._declared_files().items():
            for rel in files:
                base = os.path.basename(rel)
                hits = by_name.get(base, [])
                if not hits:
                    bad.append((feat, rel))
                elif len(hits) > 1 and rel == base:
                    ambiguous.append((feat, rel, hits))
        self.assertEqual(bad, [], f"深页点名的文件在 src/marqo 下找不到：{bad}")
        self.assertEqual(ambiguous, [], f"深页点名的裸文件名有多处同名，请写全路径：{ambiguous}")


class TestNaming(unittest.TestCase):
    """分组按 A–E 有序，特性名唯一，能力描述讲「用户能做什么」。"""

    def test_分组名有序且五组(self):
        names = [g for g, _ in F.GROUPS]
        self.assertEqual(len(names), 5, f"分组数变成 {len(names)}：{names}")
        self.assertEqual([n[0] for n in names], ["A", "B", "C", "D", "E"], f"分组前缀不是 A-E：{names}")

    def test_特性名唯一(self):
        feats = [f for _, f, _, _ in _all()]
        dup = {f for f in feats if feats.count(f) > 1}
        self.assertEqual(dup, set(), f"特性名重复：{dup}")

    def test_特性名与描述都不空(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(f), 6, f"{g}: 特性名太短 —— {f}")
                self.assertGreaterEqual(len(c), 20, f"{f}: 能力描述太短 —— {c}")

    def test_描述以用户动作为主(self):
        """能力描述要说清「用户做什么、marqo 做什么」，不写内部函数导读。"""
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertTrue(c.startswith(("用户", "调用方", "开发者")),
                                f"{f}: 描述没从用户视角开头 —— {c[:12]}")


class TestTierDiscipline(unittest.TestCase):
    """档位不能靠手写自我声明：必须与 repo_scale 的实测记录一致。"""

    def test_repo_scale记录的是T0微(self):
        try:
            import repo_scale
        except ImportError:  # pragma: no cover
            self.skipTest("repo_scale 不可用")
        info = repo_scale.info_for("marqo")
        if not info:
            self.skipTest("repo_scale 没有 marqo 的记录")
        self.assertTrue(info["tier"].startswith("T0"), f"档位变成 {info['tier']}，本清单按 T0-微 断")
        n = len(_all())
        self.assertGreaterEqual(n, info["pages_min"], f"{n} 页低于 {info['tier']} 下限 {info['pages_min']}")
        self.assertLessEqual(n, info["pages_max"], f"{n} 页高于 {info['tier']} 上限 {info['pages_max']}")


class TestBodySymbols(unittest.TestCase):
    """正文（图标题与理由）里出现的标识符必须能在源码里找到，不许臆造。

    比 TestRealSymbols 更严的一层：那一层查的是我手写的清单，这一层查的是
    正文里自然写出来的名字。用 wiki_plan_symbols 的通用抽取器，白名单只放
    通用缩写与外部产品名（OpenSearch/NLTK/ONNX 等）。
    """

    ALLOW = frozenset({
        "API", "HTTP", "HTTPS", "URL", "JSON", "JSONL", "CPU", "GPU", "CUDA",
        "TLS", "ID", "IDs", "ONNX", "NLTK", "punkt", "OpenSearch", "PyTorch",
        "torch", "numpy", "torchvision", "fasterrcnn", "simple", "knn", "hnsw",
        "nmslib", "innerproduct", "ef_search", "ef_construction", "provider",
        "CPUExecutionProvider", "CUDAExecutionProvider", "opset", "tokenizer",
    })

    @unittest.skipUnless(os.path.isdir(ROOT), "marqo 源码不在本机")
    def test_正文标识符都能在源码里找到(self):
        import wiki_plan_symbols as PS
        gaps = PS.audit(F, ROOT, allowlist=self.ALLOW)
        self.assertEqual(gaps, [], f"正文里这些标识符源码里没有：{gaps}")


class TestCrossProjectFigureUniqueness(unittest.TestCase):
    """跨特性图标题不得逐字重复，也不得只换一个虚词就复用（与全仓门禁同口径）。"""

    def test_跨特性图标题唯一(self):
        import wiki_figure_unique as FU
        exact = FU.exact_duplicates(F)
        self.assertEqual(exact, [], f"图标题跨特性逐字重复：{exact}")
        near = FU.near_duplicates(F)
        self.assertEqual(near, [], f"图标题跨特性近似重复：{near}")


class TestDocstringHonesty(unittest.TestCase):
    """docstring 要写明真实规模与本版本没有的机制，别按 README 宣传写。"""

    def test_写了实测规模(self):
        doc = F.__doc__ or ""
        self.assertIn("4,379", doc, "docstring 没写 repo_scale 实测行数")
        self.assertIn("36", doc, "docstring 没写实测文件数")
        self.assertIn("T0-微", doc, "docstring 没写档位")

    def test_点名了本版本没有的机制(self):
        doc = F.__doc__ or ""
        for absent in ("hybrid", "query.py", "routing.py", "filter_boxes"):
            with self.subTest(item=absent):
                self.assertIn(absent, doc, f"docstring 没交代本版本没有的 {absent}")

    def test_点名了跨文件深页判据(self):
        doc = F.__doc__ or ""
        self.assertIn("深页判据", doc, "docstring 没写深页判据")
        self.assertIn("2,500", doc, "docstring 没写深页字数门槛")

    def test_没有把他库当同类(self):
        """对照段要说明「marqo 进程里没有索引结构」，不能把它写成索引库。"""
        doc = F.__doc__ or ""
        self.assertIn("OpenSearch", doc, "docstring 没交代真值在 OpenSearch")
        self.assertIn("没有倒排表", doc, "docstring 没说明 marqo 自身不持有索引结构")


if __name__ == "__main__":
    unittest.main()
