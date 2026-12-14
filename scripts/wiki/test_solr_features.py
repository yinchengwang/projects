# -*- coding: utf-8 -*-
"""solr 特性清单的门禁。"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import solr_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 110, f"只有 {n} 条，漏了整块能力")
        self.assertLessEqual(n, 180, f"{n} 条，可能按函数切碎了")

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
        self.assertLessEqual(t["words"], 180 * 6800, "字数超出 T4 上限预算")


class TestSolrCoreCoverage(unittest.TestCase):
    CORE = [
        "SolrCore", "CoreContainer", "IndexSchema", "SchemaField", "FieldType",
        "CopyField", "动态字段", "DocValues", "TrieField", "DenseVectorField",
        "BinaryQuantizedDenseVectorField", "LateInteractionVectorField",
        "TokenizerChain", "ReversedWildcardFilter", "DirectUpdateHandler2",
        "UpdateLog", "TransactionLog", "VersionInfo", "CommitTracker",
        "软提交", "AddUpdateCommand", "DeleteUpdateCommand",
        "AtomicUpdateDocumentMerger", "SolrCmdDistributor", "PeerSync",
        "RealTimeGet", "QParserPlugin", "DisMaxQParser", "ExtendedDismaxQParser",
        "BoolQParserPlugin", "CollapsingQParserPlugin", "KnnQParserPlugin",
        "QueryUtils", "本地参数", "DocSet", "DocList", "CursorMark",
        "提前终止", "FacetComponent", "StatsComponent", "HighlightComponent",
        "SpellCheck", "MoreLikeThisHandler", "SolrCloud", "ZkController",
        "Overseer", "LeaderElector", "ClusterState", "DocCollection",
        "CloudDescriptor", "RecoveryStrategy", "ReplicationHandler",
        "SnapShooter", "IndexFetcher", "SplitIndexCommand", "ConfigSet",
        "CaffeineCache", "CacheConfig", "查询结果缓存", "CachingDirectoryFactory",
        "MMapDirectoryFactory", "SolrRequest", "SolrClient", "CloudSolrClient",
        "QueryResponse", "MaxSim", "向量", "分面", "提交",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 solr 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    FORBIDDEN = [
        "translog", "Elasticsearch", "OpenSearch", "_source", "translog 刷盘",
        "Quickwit", "SplitMetadata", "routing_expression", "Lucene 段继承",
        "Milvus", "Qdrant", "Weaviate", "IVFFlat", "HNSW 图索引",
        "pgvector", "LevelDB", "RocksDB", "Raft", "Paxos", "MVCC 快照",
        "VACUUM", "binlog", "WiredTiger", "Citus", "ClickHouse",
    ]

    def test_没有他库专属词(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        hit = [w for w in self.FORBIDDEN if w in text]
        self.assertEqual(hit, [], f"这些是他库专属词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    ROOT = r"D:\opensource-repos\search\solr"

    SYMBOLS = [
        "SolrCore", "CoreContainer", "SolrConfig", "ConfigOverlay", "ConfigSet",
        "IndexSchema", "IndexSchemaFactory", "SchemaField", "FieldType",
        "FieldProperties", "CopyField", "TrieField", "DatePointField",
        "DenseVectorField", "BinaryQuantizedDenseVectorField",
        "LateInteractionVectorField", "FieldInfo", "DocValues",
        "SolrAnalyzer", "TokenizerChain", "ReversedWildcardFilter",
        "DirectUpdateHandler2", "UpdateLog", "TransactionLog", "CommitTracker",
        "VersionInfo", "AddUpdateCommand", "DeleteUpdateCommand",
        "CommitUpdateCommand", "RollbackUpdateCommand",
        "AtomicUpdateDocumentMerger", "SolrCmdDistributor", "UpdateRequestProcessor",
        "UpdateShardHandler", "PeerSync", "RealTimeGetHandler",
        "SolrIndexWriter", "MergePolicyFactory", "TieredMergePolicyFactory",
        "QParserPlugin", "BoolQParserPlugin", "DisMaxQParser",
        "DisMaxQParserPlugin", "ExtendedDismaxQParser", "CollapsingQParserPlugin",
        "KnnQParserPlugin", "QueryUtils", "SolrQueryParser", "SolrRangeQuery",
        "DocSet", "BitDocSet", "DocList", "DocSlice", "CursorMark",
        "EarlyTerminatingCollector", "FacetComponent", "FacetField",
        "StatsComponent", "HighlightComponent", "MoreLikeThisHandler",
        "SpellCheckComponent", "ZkController", "Overseer", "LeaderElector",
        "ShardLeaderElectionContext", "CloudDescriptor", "ClusterState",
        "DocCollection", "Slice", "Replica", "RecoveryStrategy",
        "ReplicationHandler", "SnapShooter", "IndexFetcher",
        "SplitIndexCommand", "SolrIndexSplitter", "ConfigSetService",
        "CaffeineCache", "CacheConfig", "CacheRegenerator",
        "CachingDirectoryFactory", "MMapDirectoryFactory",
        "NRTCachingDirectoryFactory", "SolrRequest", "SolrClient",
        "CloudSolrClient", "QueryResponse", "SolrDocument", "UpdateRequest",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "solr 源码不在本机")
    def test_符号能在源码里找到(self):
        from pathlib import Path

        root = Path(self.ROOT)
        # 核心 Java 源在 solr/ 子目录下，solrj 是客户端。
        parts = []
        for sub in ("solr/core/src/java", "solr/solrj/src/java",
                    "solr/cloud/src/java"):
            base = root / sub
            if not base.is_dir():
                continue
            for p in base.rglob("*.java"):
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 solr 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
