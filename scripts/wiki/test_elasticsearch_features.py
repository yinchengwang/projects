# -*- coding: utf-8 -*-
"""elasticsearch 特性清单的门禁。"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import elasticsearch_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 180, f"只有 {n} 条，漏了整块能力")
        self.assertLessEqual(n, 260, f"{n} 条，可能按函数切碎了")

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
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)

    def test_规模预算(self):
        t = F.totals()
        self.assertLessEqual(t["words"], 260 * 6800, "字数超出 T5 上限预算")


class TestElasticsearchCoreCoverage(unittest.TestCase):
    CORE = [
        "倒排索引", "Segment", "SegmentInfos", "DocValues", "Stored Fields",
        "Norms", "复合文件", "IndexWriter", "Translog", "TranslogWriter",
        "TranslogReader", "TranslogDeletionPolicy", "fsync", "sequence number",
        "检查点", "轮转", "Refresh", "RefreshListeners", "RefreshPolicy",
        "Flush", "Memory buffer", "VersionMap", "warmer", "MergePolicy",
        "TieredMergePolicy", "MergeScheduler", "Force Merge", "Mapping",
        "MapperService", "DocumentMapper", "dynamic mapping", "keyword",
        "ObjectMapper", "runtime field", "分析器", "TokenizerFactory",
        "TokenFilterFactory", "CharFilterFactory", "同义词", "ngram",
        "QueryBuilder", "match query", "term query", "range query", "terms query",
        "bool query", "constant_score", "function_score", "dis_max", "multi_match",
        "nested query", "Aggregation", "terms 聚合", "histogram", "date_histogram",
        "cardinality", "percentiles", "top_hits", "InternalAggregation", "composite",
        "SearchRequest", "query_then_fetch", "QueryPhase", "FetchPhase",
        "SearchPhaseController", "DFS", "search_after", "scroll", "count",
        "BM25", "field sort", "track_scores", "highlight", "suggest", "collapse",
        "rescore", "BulkRequest", "BulkProcessor", "TransportBulkAction",
        "ingest pipeline", "乐观并发", "upsert", "背压", "IndexShard",
        "ShardRouting", "文档路由", "primary", "replica", "分片分配", "rebalance",
        "peer recovery", "replica promotion", "ClusterState", "MasterService",
        "Discovery", "quorum", "ClusterHealth", "IndicesClusterStateService",
        "Snapshot", "Repository", "Restore", "SLM", "Query Cache", "Request Cache",
        "Fielddata", "断路器", "dense_vector", "knn", "HNSW", "script", "稀疏向量",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 elasticsearch 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    FORBIDDEN = [
        "SolrCore", "ZkController", "Overseer", "ConfigSet", "DocCollection",
        "quickwit", "SplitCache", "IngestWorkbench", "routing_expression",
        "MRecordLog", "Milvus", "Qdrant", "Weaviate", "IVFFlat", "pgvector",
        "LevelDB", "RocksDB", "VACUUM", "binlog", "WiredTiger",
    ]

    def test_没有他库专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是他库专属词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    ROOT = r"D:\opensource-repos\search\elasticsearch"

    SYMBOLS = [
        "InternalEngine", "EngineConfig", "LuceneChangesSnapshot", "Engine",
        "Translog", "TranslogWriter", "TranslogReader", "TranslogDeletionPolicy",
        "TranslogConfig", "TranslogRecoveryRunner", "Checkpoint", "IndexShard",
        "ShardPath", "Store", "RefreshPolicy", "RefreshListeners", "FlushStats",
        "MergePolicyConfig", "MergeSchedulerConfig", "TieredMergePolicy",
        "MergePolicy", "MergeScheduler", "DocumentMapper", "MapperService",
        "FieldMapper", "IndexFieldMapper", "KeywordFieldMapper", "ObjectMapper",
        "MappingParserContext", "IndexAnalyzers", "AnalyzerProvider",
        "TokenizerFactory", "TokenFilterFactory", "CharFilterFactory",
        "QueryBuilder", "TermQueryBuilder", "MatchQueryBuilder",
        "BoolQueryBuilder", "RangeQueryBuilder", "MultiMatchQueryBuilder",
        "FunctionScoreQueryBuilder", "ConstantScoreQueryBuilder",
        "AggregatorFactory", "TermsAggregator", "HistogramAggregator",
        "DateHistogramAggregator", "CardinalityAggregator", "TopHitsAggregator",
        "InternalAggregation", "SearchContext", "IndexSearcher", "TopDocsCollector",
        "SearchPhaseController", "QueryPhase", "FetchPhase", "ScrollContext",
        "SearchAfterBuilder", "SliceBuilder", "RescoreBuilder", "FieldSortBuilder",
        "ScriptSortBuilder", "HighlightBuilder", "SuggestBuilder", "CollapseBuilder",
        "MultiSearchRequest", "SearchRequest", "SearchResponse", "BulkRequest",
        "BulkResponse", "BulkProcessor", "TransportBulkAction", "TransportSearchAction",
        "TransportShardBulkAction", "ClusterState", "MasterService", "Discovery",
        "ClusterHealth", "ShardRouting", "AllocationService", "GatewayAllocator",
        "IndexMetadata", "Metadata", "Node", "NodeEnvironment", "IndicesService",
        "IndexService", "IndicesClusterStateService", "TransportService",
        "Snapshot", "SnapshotRepository", "RestoreSnapshotRequest",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "elasticsearch 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        root = Path(self.ROOT)
        base = root / "server" / "src" / "main" / "java"
        self.assertTrue(base.is_dir(), "ES server 源码目录不存在")
        parts = []
        for p in base.rglob("*.java"):
            try:
                parts.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 10_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 elasticsearch 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
