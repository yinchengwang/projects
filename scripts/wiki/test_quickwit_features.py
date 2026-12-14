# -*- coding: utf-8 -*-
"""quickwit 特性清单的门禁。

- 通用判据：页数区间、每条一页、每组≥3、骨架合法、理由写卡点、字数预算
- 项目专属：必须覆盖 split/Checkpoint/索引管道/DocMapper/QueryAst/两段式搜索/摄取/合并/存储
- 防串词与防虚构：他库专属词不许出现；清单符号必须能在真实源码里搜到
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import quickwit_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，漏了整块能力")
        self.assertLessEqual(n, 110, f"{n} 条，可能按函数切碎了")

    def test_每条特性一页(self):
        self.assertEqual(F.totals()["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_深页白名单是特性子集(self):
        feats = set(f for _, f, _, _ in _all())
        for d in F.DEEP:
            with self.subTest(deep=d):
                self.assertIn(d, feats, f"深页 {d} 不在清单里")

    def test_深页占比与总数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.20, f"深页占比 {ratio:.1%} 太低")
        self.assertLessEqual(ratio, 0.50, f"深页占比 {ratio:.1%} 太高")

    def test_分组至少六组(self):
        self.assertGreaterEqual(len(F.GROUPS), 6)
        for g, _ in F.GROUPS:
            self.assertRegex(g, r"^[A-Z] ", f"组名格式不对：{g}")


class TestFigurePlan(unittest.TestCase):
    def test_没有一条零图(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每条二到四张图(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 图，太多")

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
                    self.assertGreaterEqual(len(title), 14, f"{f}: 标题太短 —— {title}")
                    self.assertGreaterEqual(len(why), 14, f"{f}: 理由太短 —— {why}")

    def test_理由写的是卡点不是画面(self):
        bad_openers = ("展示", "显示", "呈现", "描绘", "介绍")
        for g, f, c, figs in _all():
            for kind, title, why in figs:
                with self.subTest(feature=f, fig=title):
                    self.assertFalse(any(why.startswith(b) for b in bad_openers),
                                     f"{f}: 理由以空话开头 —— {why}")
                    self.assertIn("让读者看到", why, f"{f}: 没写清读者卡点 —— {why}")
                    self.assertIn("从而理解", why, f"{f}: 没写清理解障碍 —— {why}")

    def test_平均图数落在区间(self):
        t = F.totals()
        avg = t["figs"] / t["pages"]
        self.assertGreaterEqual(avg, 2.0, f"平均 {avg:.1f} 图/页太少")
        self.assertLessEqual(avg, 6.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页逐节累加(self):
        for g, items in F.GROUPS:
            for feat, cap, figlist in items:
                with self.subTest(feature=feat):
                    self.assertIsInstance(cap, str)
                    self.assertGreater(len(cap), 10, f"{feat}: 能力描述太短")
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)

    def test_规模预算(self):
        t = F.totals()
        self.assertLessEqual(t["words"], 110 * 6800, "字数超出 T3 上限预算")


class TestQuickwitCoreCoverage(unittest.TestCase):
    CORE = [
        "Split", "SplitState", "Checkpoint", "IndexMetadata", "DeleteTask",
        "IndexingPipeline", "DocProcessor", "Indexer", "Sequencer",
        "IndexSerializer", "Packager", "Publisher", "Uploader",
        "DocMapper", "DocMapperBuilder", "FieldMappingType", "MappingTree",
        "routing_expression", "tokenizer", "QueryAst", "BoolQuery",
        "TermQuery", "RangeQuery", "FullTextQuery", "PhrasePrefixQuery",
        "QueryFeatureCounts", "root_search", "leaf_search", "search_plan",
        "SearchJob", "TopKCollector", "FetchDocs", "ScrollContext",
        "split 规划", "WarmupMemory", "search_job_placer", "DocBatch",
        "Position", "IngestWorkbench", "PublishTracker", "RoutingTable",
        "mrecordlog", "WalCapacityTracker", "Broadcast", "RateMeter",
        "Metastore", "FileBackedMetastore", "PostgresMetastore", "Manifest",
        "StableLogMergePolicy", "MergePlanner", "MergeExecutor",
        "Storage", "S3CompatibleObjectStorage", "ByteRangeCache",
        "SplitCache", "Debouncer", "Supervisor", "Mailbox", "Checkpoint 位点",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 quickwit 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """他库专有机制词不许出现在 quickwit 清单里。"""

    FORBIDDEN = [
        "translog", "Lucene Segment", "refresh_interval", "translog Flush",
        "SolrCore", "ZooKeeper", "ZkController", "DocValues 全局排序",
        "pgvector", "HNSW", "IVFFlat", "RocksDB", "LevelDB", "LSM 全量 Compact",
        "faiss", "Milvus", "Qdrant", "Weaviate", "BM25 手实现",
        "MySQL binlog", "WiredTiger", "Raft 日志复制",
    ]

    def test_没有他库专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是他库专属词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里可能引用的符号必须真实存在于 quickwit 源码。"""

    ROOT = r"D:\opensource-repos\search\quickwit"

    # 全部经源码 Select-String / 读取核对（大小写敏感）。
    SYMBOLS = [
        "IndexingPipeline", "IndexingPipelineParams", "Indexer", "DocProcessor",
        "IndexSerializer", "Packager", "Publisher", "Uploader", "Sequencer",
        "MergeExecutor", "MergePlanner", "MergeSchedulerService",
        "MergeSplitDownloader", "StableLogMergePolicy", "ConstWriteAmplification",
        "ProcessedDoc", "IndexedSplit", "PackagedSplit",
        "DocMapper", "DocMapperBuilder", "FieldMappingEntry", "FieldMappingType",
        "MappingTree", "TokenizerEntry", "FieldPresence", "RoutingExpr",
        "routing_expression", "date_time_type", "tag_pruning", "query_features",
        "QueryFeatureCounts", "QueryAst", "QueryAstTransformer", "BoolQuery",
        "TermQuery", "RangeQuery", "FullTextQuery", "PhrasePrefixQuery",
        "UserInputQuery", "TermSetQuery", "ExistsQuery", "WildcardQuery",
        "RegexQuery", "MatchQuery", "MultiMatch", "Aggregation",
        "SearchRequest", "SearchResponse", "root_search", "search_plan",
        "SearchJob", "FetchDocsJob", "RootSearchProgress", "leaf_search",
        "LeafSearchContext", "TopKCollector", "ScrollContext",
        "SearchJobPlacer", "SearchPermitProvider", "WarmedHitsInjector",
        "RemoveTimestampRange", "WarmupMemory", "Metastore", "MetastoreResolver",
        "FileBackedMetastore", "PostgresMetastore", "IndexMetadata",
        "SplitMetadata", "SplitState", "SplitMaturity", "Checkpoint",
        "Manifest", "ShardState", "LazyFileBackedIndex", "DeleteTask",
        "Storage", "LocalFileStorage", "S3CompatibleObjectStorage",
        "AzureBlobStorage", "StorageWithCache", "ByteRangeCache", "SplitCache",
        "Debouncer", "mrecordlog_async", "DocBatch", "Position",
        "IngestWorkbench", "PublishTracker", "RoutingTable", "RateMeter",
        "IdleShards", "CapacityScore", "WalCapacityTracker", "IngestSubrequest",
        "Supervisor", "Mailbox", "Command", "Envelope", "Universe", "Actor",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "quickwit 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        root = Path(self.ROOT)
        # quickwit 顶层又套了一层 quickwit/，核心 crate 都在里层。
        candidates = [root / "quickwit", root]
        crate_dirs = []
        for base in candidates:
            if not base.is_dir():
                continue
            found = sorted(p for p in base.iterdir()
                           if p.is_dir() and p.name.startswith("quickwit-")
                           and (p / "src").is_dir())
            if found:
                crate_dirs = found
                break
        self.assertGreater(len(crate_dirs), 5, "没找到 quickwit crate 目录")

        cache = {"text": None}

        def corpus():
            if cache["text"] is None:
                parts = []
                for d in crate_dirs:
                    for p in (d / "src").rglob("*.rs"):
                        try:
                            parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                        except OSError:
                            pass
                cache["text"] = "\n".join(parts)
            return cache["text"]

        body = corpus()
        self.assertGreater(len(body), 500_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 quickwit 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
