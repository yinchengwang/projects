# -*- coding: utf-8 -*-
"""lancedb 特性清单的门禁。

与 test_faiss_features.py / test_milvus_features.py 同构的 10 类判据 + lancedb 专属检查：

1. 颗粒度：特性条数落在 T3-大 区间（70–110），每条一页，每组 ≥3 页
2. 深页白名单自洽：DEEP ⊆ 特性集合，deep + std == pages
3. 图不为零：每条特性至少 2 图
4. 骨架合法：只能取 wiki_schema.VIZ_KINDS，且同一条特性内不重复用同一骨架
5. 图标题与理由的写法：标题 ≥14 字，理由必须写「让读者看到…从而理解…」而非画面描述
6. 平均图数与骨架种类：平均 2–6 图/页，至少用到 10 种骨架
7. 字数按页型逐节累加：深页 6,800、标准页 4,500，不许取平均
8. 核心机制覆盖（TestLancedbCoreCoverage）：CORE ≥20 个关键词必须出现
9. 防串项目（TestNoBleed）：别的向量库/存储引擎的专有机制词一律 FAIL；lancedb 自有机制
   （LSM 追加写、SSTable、compaction、WAL、PQ/HNSW/IVF 这些通用族名）不列禁用，避免误伤
10. 防虚构（TestRealSymbols）：SYMBOLS ≥30 个符号必须能在真实生产源码里搜到

第 10 类只在源码存在时跑（`skipUnless`），不让无源码环境红掉。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import lancedb_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大（280,389 行 / 371 文件）目标 70–110 页；低于 70 是漏整块，高于 110 是按函数切。"""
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

    def test_每条特性至少两张图(self):
        """lancedb 的机制都跨「请求 → 计划 → 存储」三处，一张图讲不清。"""
        thin = [(f, len(figs)) for _, f, _, figs in _all() if len(figs) < 2]
        self.assertEqual(thin, [], f"这些特性图太少：{thin}")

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
                    self.assertGreaterEqual(len(title), 14, f"{f}: 标题太短 —— {title}")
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

    def test_图标题跨特性不逐字重复(self):
        """一条机制拆成两页的信号：同一标题出现在两条特性下。同特性内重复不算。"""
        seen, dups = {}, []
        for _, f, _, figs in _all():
            for _kind, title, _why in figs:
                owner = seen.setdefault(title.strip(), f)
                if owner != f:
                    dups.append((owner, title, f))
        self.assertEqual(dups, [], f"图标题跨特性重复：{dups}")


class TestLancedbCoreCoverage(unittest.TestCase):
    """lancedb 核心机制必须在，缺一个就是漏了整块机制。

    这些词都写进了 GROUPS 的特性名、能力句或图标题/理由里——grep 得到，
    不是从 README 抄的宣传语。
    """

    CORE = [
        # 连接与目录
        "ConnectBuilder", "ListingDatabase", "Catalog", "一致性", "OAuth",
        "Namespace", "主键", "Secrets",
        # 表与版本
        "checkout", "restore", "merge_insert", "RTE", "checkpoint_rte",
        "计算列", "freshness", "schema", "分支", "时间旅行", "索引",
        # 查询与过滤
        "QueryFilter", "prefilter", "fast_search", "SubqueryPrefilterExec",
        "create_plan", "refine_factor", "distance_range", "take_offsets",
        "投影", "explain",
        # 索引与构建
        "Index", "IVF", "PQ", "HNSW", "标量索引", "BloomFilter", "ZoneMap",
        "建索引", "索引优化",
        # 混合检索与 FTS
        "全文检索", "execute_hybrid", "normalize_scores", "RRFReranker",
        "WAL-PK-FUSION", "重排",
        # Python 客户端与 Embedding
        "AsyncConnection", "QueryResult", "LanceModel", "Embedding",
        "StreamingDataset", "置换", "pydantic",
        # 远端与企业版
        "REST", "IPC", "Flight", "作业", "Blob", "描述符", "镜像",
        # 维护与周边
        "compact", "prune", "optimize", "物化视图", "视图", "属性图",
        "预热", "Function",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 lancedb 核心机制：{kw}")

    def test_核心机制词数够多(self):
        self.assertGreaterEqual(len(self.CORE), 20, "CORE 至少 20 个关键词")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境）。

    **刻意不列**的通用族名（lancedb 自己就在用，列进去会误伤自有机制）：
      - `LSM` / `SSTable` / `memtable`：RTE 写路径（table/merge/lsm.rs）真的用 LSM 式追加
      - `compaction` / `Compact`：table/optimize.rs 的 OptimizeAction::Compact 是自有动作
      - `WAL`：RteStats 报 WAL 落后，是自有的追加写日志
      - `IVF` / `PQ` / `HNSW` / `Flat`：index.rs 的 IndexType 变体就叫这些
      - `RaBitQ`：index.rs 的 IvfRq 变体注释明确写 RabitQ Quantization，是自有索引族
    禁的是他库的**专有类型名与实现细节**（faiss 的 IndexIVF 族、pgvector 的 SQL 类型、
    Milvus/Qdrant 的对象模型、leveldb/lmdb/memcached 的页与槽结构等）。
    """

    FAISS_ONLY = [
        "IndexIVF", "IndexHNSW", "IndexIDMap", "IndexRefine", "IndexPreTransform",
        "IndexScalarQuantizer", "IndexFlat", "Cagra", "Panorama", "faiss", "Faiss",
        "hnswlib", "SpaceInterface", "VisitedTable", "ProductQuantizer",
    ]
    PGVECTOR_ONLY = [
        "varlena", "opclass", "heaptids", "halfvec", "sparsevec", "ivfflat.probes",
        "pgvector", "TOAST", "pg_class", "HeapTuple",
    ]
    MILVUS_ONLY = ["Milvus", "milvus", "Knowhere", "Segcore", "BinlogWriter", "RootCoord"]
    QDRANT_ONLY = ["qdrant", "Qdrant", "segment payload", "payload index"]
    WEAVIATE_ONLY = ["weaviate", "Weaviate", "HNSWIndexConfig"]
    CHROMA_ONLY = ["chroma", "Chroma", "Blockfile", "WAL3"]
    SQLITE_VEC_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector"]
    LEVELDB_ONLY = [
        "leveldb", "LevelDB", "VersionEdit", "WriteBatch", "MANIFEST", "TableCache",
        "MemTable", "DBImpl",
    ]
    LMDB_ONLY = ["lmdb", "LMDB", "mdb_page", "MDB_cursor", "MDB_env"]
    MEMCACHED_ONLY = ["memcached", "Memcached", "slab class", "LRU crawler", "item_alloc"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq", "amrescan", "amgettuple"]
    AEROSPIKE_ONLY = ["aerospike", "Aerospike", "as_partition", "as_record"]
    REDIS_ONLY = ["redis", "Redis", "RESP3", "quicklist", "sdsnew"]
    ES_ONLY = ["Elasticsearch", "elasticsearch", "Lucene", "Lucene99"]
    ANN_FRAMEWORK_ONLY = ["ScaNN", "Annoy", "DiskANN", "Vamana"]

    GROUPS = {
        "faiss/hnswlib": FAISS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "milvus": MILVUS_ONLY,
        "qdrant": QDRANT_ONLY,
        "weaviate": WEAVIATE_ONLY,
        "chroma": CHROMA_ONLY,
        "sqlite-vec": SQLITE_VEC_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "redis": REDIS_ONLY,
        "elasticsearch": ES_ONLY,
        "ann框架": ANN_FRAMEWORK_ONLY,
    }

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有他库专属词(self):
        text = self._text()
        for name, words in self.GROUPS.items():
            with self.subTest(project=name):
                hit = [w for w in words if w in text]
                self.assertEqual(hit, [], f"这些是 {name} 的词，抄错了：{hit}")

    OWNED = ("LSM", "SSTable", "memtable", "compaction", "WAL",
             "PQ", "HNSW", "IVF", "RTE", "RabitQ", "Index")

    def test_自有机制词不在禁用表里(self):
        """反向自检：lancedb 真实使用的机制词不能被误禁，否则门禁逼人写错事实。

        `Index` 是 lancedb 自己的枚举名（`Index::IvfPq` 等），禁用表只列他库的
        确切拼写（`IndexIVF`/`IndexFlat`…），不列这个泛称——这条断言把它钉住。
        """
        banned = {w for words in self.GROUPS.values() for w in words}
        hit = [w for w in self.OWNED if w in banned]
        self.assertEqual(hit, [], f"自有机制词被误列进禁用表：{hit}")

    def test_自有机制词在清单里出现过(self):
        """清单必须真的用上 lancedb 的自有机制词，否则说明写成了通用向量库介绍。"""
        text = self._text()
        for w in ("LSM", "WAL", "PQ", "HNSW", "IVF", "RTE"):
            self.assertIn(w, text, f"清单里应该出现自有机制词 {w}")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 lancedb 生产源码。

    **只扫生产源码**：`rust/lancedb/src/` 与 `python/python/lancedb/`。
    测试目录与 `*_test.rs` / `test_*.py` 不算证据——符号要在实现里存在，
    而不是只在测试夹具里被提到。一次扫完再比对，别每个符号重扫。
    源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\lancedb"

    SOURCE_DIRS = (
        ("rust", "lancedb", "src"),
        ("python", "python", "lancedb"),
    )

    SYMBOLS = [
        # 连接与目录
        "ConnectBuilder", "ConnectRequest", "ConnectNamespaceBuilder",
        "ListingDatabase", "LanceNamespaceDatabase", "CatalogConnection",
        "ConnectCatalogBuilder", "RemoteDatabase", "RemoteCatalogOptions",
        "NamespaceClientPushdownOperation", "TableFreshness",
        "ReadFreshnessContextProvider",
        # 表与版本
        "DatasetConsistencyWrapper", "ConsistencyMode", "pinned_version",
        "checkout_as_of", "checkout_latest", "list_versions", "create_branch",
        "cherry_pick", "TableDelta", "DatasetDelta", "MergeInsertBuilder",
        "MergeFilter", "execute_merge_insert", "execute_lsm_merge_insert",
        "lsm_dispatch_decision", "RTEWriteSpec", "ShardWriterCache",
        "ComputedColumnKind", "computed_column_from_field", "DirtyRows",
        "fragment_input_signature", "prune_sidecars", "execute_refresh_column",
        "set_unenforced_primary_key", "LANCE_UNENFORCED_PRIMARY_KEY",
        "AddDataBuilder", "AddDataMode", "NaNVectorBehavior",
        # 查询与过滤
        "QueryFilter", "and_filters", "canonicalize_sql_predicate",
        "expr_to_sql_string", "SubqueryPrefilterExec", "create_plan",
        "configure_scanner", "TakeQuery", "VectorQueryRequest",
        "AnalyzePlanDistributedMetrics",
        # 索引与构建
        "IndexBuilder", "IndexType", "IvfFlatIndexBuilder", "IvfPqIndexBuilder",
        "IvfSqIndexBuilder", "IvfRqIndexBuilder", "IvfHnswPqIndexBuilder",
        "IvfHnswFlatIndexBuilder", "suggested_num_sub_vectors",
        "BTreeIndexBuilder", "BitmapIndexBuilder", "BloomFilterIndexBuilder",
        "ZoneMapIndexBuilder", "PluginIndexBuilder", "guarded_index_name",
        "resolve_index_field", "wait_for_index", "num_unindexed_rows",
        # 混合检索与 FTS
        "FtsTableFunction", "parse_fts_query", "InvertedIndexParams",
        "execute_hybrid", "normalize_scores", "RRFReranker", "Reranker",
        # 远端与企业版
        "RestfulLanceDbClient", "RetryCounter", "RemoteWriteExec",
        "read_freshness", "x-lancedb-min-timestamp", "BlobDescriptor",
        "BlobRangeRequest", "JobState",
        # Python 客户端与 Embedding
        "LanceDBConnection", "AsyncConnection", "DBConnection",
        "RemoteDBConnection", "LanceNamespaceDBConnection",
        "LanceVectorQueryBuilder", "LanceFtsQueryBuilder",
        "LanceHybridQueryBuilder", "LanceTakeQueryBuilder", "AsyncVectorQuery",
        "FullTextSearchQuery", "MatchQuery", "PhraseQuery", "BoostQuery",
        "BooleanQuery", "MultiMatchQuery", "LinearCombinationReranker",
        "MRRReranker", "ColbertReranker", "EmbeddingFunctionRegistry",
        "LanceModel", "pydantic_to_schema", "StreamingDataset",
        "StreamingDataLoader", "QueryResult",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "lancedb 源码不在本机")
    def test_符号能在源码里找到(self):
        parts = []
        for segs in self.SOURCE_DIRS:
            base = Path(self.ROOT).joinpath(*segs)
            for p in base.rglob("*"):
                if p.suffix not in (".rs", ".py"):
                    continue
                if p.name.endswith("_test.rs") or p.name.startswith("test_"):
                    continue
                if "tests" in p.parts:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 3_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 lancedb 源码里找不到：{missing}")

    def test_符号数量够多(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "SYMBOLS 至少 30 个")


if __name__ == "__main__":
    unittest.main()
