# -*- coding: utf-8 -*-
"""vald 特性清单的门禁（10 类）。

与 test_milvus_features.py / test_weaviate_features.py 同构的通用判据 +
vald 专属检查：
- 粒度：T3-大按 70–110 页放宽区间，别按函数切
- 图规划：无 0 图、骨架合法且同条不重复、理由写卡点不写画面
- 核心覆盖：网关广播/聚合/quorum/子集回退、discoverer、index manager、
  索引作业、agent 增量提交（vqueue/时间戳）、NGT 与 Faiss 封装、sidecar 备份、
  filter/元数据、gRPC 传输与容错、operator —— 缺一块就是漏了整块能力
- 防串项目：faiss 上游类名（IndexIVF/IndexFlat/ProductQuantizer 等）、
  hnswlib、leveldb 家族、pgvector、milvus、weaviate、qdrant、diskann、
  vectorchord、aerospike、sqlite-vec 与他库机制词一律不许出现
- 防虚构：SYMBOLS 必须能在真实 Go 源码里搜到；SYMBOLS 数量 ≥ 30
- 锚点实测：docstring 里「path N-M 行」必须与源码行数一致（容差 2%）
"""
import os
import re
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import vald_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    """T3-大：清单区间 70–110 页。"""

    def test_特性数在区间内(self):
        n = len(_all())
        self.assertGreaterEqual(n, 70, f"只有 {n} 条，颗粒太粗")
        self.assertLessEqual(n, 110, f"{n} 条，可能按函数切了")

    def test_条数与实测档位吻合(self):
        """页数区间取自 repo_scale 实测档位，不是手写常量。"""
        import repo_scale
        info = repo_scale.info_for("vald")
        self.assertEqual(info["tier"], "T3-大")
        n = len(_all())
        with self.subTest(tier=info["tier"]):
            self.assertGreaterEqual(n, info["pages_min"])
            self.assertLessEqual(n, info["pages_max"])

    def test_每条特性一页(self):
        t = F.totals()
        self.assertEqual(t["pages"], len(_all()))

    def test_每个分组至少三页(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertGreaterEqual(len(items), 3, f"{g} 只有 {len(items)} 页")

    def test_分组数在区间内(self):
        n = len(F.GROUPS)
        self.assertGreaterEqual(n, 6, f"只分了 {n} 组，用户能力切得太粗")
        self.assertLessEqual(n, 14, f"分了 {n} 组，按模块而不是按能力切了")

    def test_分组名唯一且带字母前缀(self):
        names = [g for g, _ in F.GROUPS]
        self.assertEqual(len(names), len(set(names)), f"分组名重复：{names}")
        for i, g in enumerate(names):
            with self.subTest(group=g):
                self.assertTrue(g.startswith(chr(ord("A") + i)), f"{g} 字母前缀不连续")

    def test_特性标题不重复(self):
        feats = [f for _, f, _, _ in _all()]
        dup = {f for f in feats if feats.count(f) > 1}
        self.assertEqual(dup, set(), f"这些特性重名：{dup}")


class TestDeepPlan(unittest.TestCase):
    """深页判据：跨多文件、多次状态跃迁的机制链才列深页，占比约 1/3。"""

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页占比约三分之一(self):
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreater(ratio, 0.20, f"深页只占 {ratio:.0%}，跨文件机制被漏了")
        self.assertLess(ratio, 0.45, f"深页占 {ratio:.0%}，判据放松了")

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")

    def test_每个分组至少一个深页(self):
        deep_by_group = {}
        for g, items in F.GROUPS:
            deep_by_group[g] = [f for f, _, _ in items if f in F.DEEP]
        for g, deep in deep_by_group.items():
            with self.subTest(group=g):
                self.assertGreaterEqual(len(deep), 1, f"{g} 一个深页都没有")


class TestFigurePlan(unittest.TestCase):
    def test_零图特性不存在(self):
        zero = [f for _, f, _, figs in _all() if not figs]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_每日特性二到四图(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 图，超上限")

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
                    self.assertGreaterEqual(len(title), 8, f"{f}: 标题太短 —— {title}")
                    self.assertGreaterEqual(len(why), 20, f"{f}: 理由太短 —— {why}")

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
        self.assertLess(avg, 5.0, f"平均 {avg:.1f} 图/页太多")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 12, f"只用了 {len(used)} 种骨架")


class TestTotals(unittest.TestCase):
    def test_字数按页型逐节累加(self):
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)

    def test_页数图数深页自洽(self):
        t = F.totals()
        pages = figs = deep = 0
        for _, items in F.GROUPS:
            for feat, _, figlist in items:
                pages += 1
                figs += len(figlist)
                deep += 1 if feat in F.DEEP else 0
        self.assertEqual(t["pages"], pages)
        self.assertEqual(t["figs"], figs)
        self.assertEqual(t["deep"], deep)

    def test_totals键齐全(self):
        t = F.totals()
        self.assertEqual(set(t), {"pages", "figs", "deep", "std", "words"})


class TestValdCoreCoverage(unittest.TestCase):
    """vald 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        # 网关广播与聚合
        "BroadCast", "DoMulti", "Aggregator", "Top-k", "quorum", "ratio",
        "子集", "回退", "配对堆", "轮转",
        # 服务发现
        "discoverer", "快照", "Pod", "Node", "namespace", "K8s", "singleflight",
        # 索引管理与作业
        "Indexer", "ticker", "minUncommitted", "correction", "纠偏",
        "replica", "readreplica", "PVC", "VolumeSnapshot",
        # agent 增量提交
        "vqueue", "uuid", "oid", "kvs", "时间戳", "只读副本", "Flush",
        # 索引后端
        "NGT", "Faiss", "IVFPQ", "CreateIndex", "SaveIndex", "epsilon",
        "nprobe", "训练", "minPointsPerCentroid",
        # sidecar
        "sidecar", "initcontainer", "tar", "对象存储", "压缩", "元数据",
        # 过滤器与元数据
        "ingress", "egress", "向量化", "Redis", "bbolt", "Cassandra", "MySQL",
        # 传输与容错
        "gRPC", "连接池", "熔断", "退避", "状态码", "流式",
        # 平台
        "OTLP", "worker", "operator", "Condition",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        missing = [kw for kw in self.CORE if kw not in text]
        self.assertEqual(missing, [], f"缺 vald 核心机制：{missing}")

    def test_核心词条数够(self):
        self.assertGreaterEqual(len(self.CORE), 20, "CORE 少于 20 条，覆盖不够")


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境不误禁通名）。

    vald 自己封装的 Faiss 用 vald 的接口名（Faiss/Train/Add/Remove）与 vald 的
    methodType 常量（IVFPQ）称呼，所以不把它们列入禁用；faiss 上游的类名与
    其他库的存储/索引实现细节一律禁用。
    """

    FAISS_UPSTREAM_ONLY = [
        "IndexIVF", "IndexFlat", "IndexHNSW", "ProductQuantizer",
        "IndexScalarQuantizer", "IndexPreTransform", "IndexIDMap",
        "index_factory", "InvertedLists", "RaBitQ", "Panorama", "Cagra",
    ]
    HNSWLIB_ONLY = ["SpaceInterface", "DELETE_MARK", "VisitedList", "hnswlib"]
    LEVELDB_ONLY = ["SSTable", "MemTable", "WriteBatch", "VersionEdit", "MANIFEST", "leveldb"]
    LMDB_ONLY = ["mdb_page", "MDB_env", "MDB_cursor", "lmdb"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "memcached", "item_alloc"]
    PGVECTOR_ONLY = ["varlena", "pgvector", "heaptids", "opclass", "ivfflat"]
    MILVUS_ONLY = ["Milvus", "Binlog", "Knowhere", "Segcore", "段合并"]
    WEAVIATE_ONLY = ["weaviate", "LSMKV", "Tenant", "nearVector"]
    QDRANT_ONLY = ["qdrant", "segment payload", "payload index"]
    DISKANN_ONLY = ["Vamana", "DiskANN", "磁盘图索引"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq", "amrescan"]
    AEROSPIKE_ONLY = ["as_partition", "as_record", "aerospike", "sprig"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "TOAST"]
    CHROMA_ONLY = ["chroma", "ChromaDB", "Hnswlib"]

    GROUPS = {
        "faiss上游": FAISS_UPSTREAM_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "milvus": MILVUS_ONLY,
        "weaviate": WEAVIATE_ONLY,
        "qdrant": QDRANT_ONLY,
        "diskann": DISKANN_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "sqlite": SQLITE_ONLY,
        "postgres内核": POSTGRES_ONLY,
        "chroma": CHROMA_ONLY,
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

    def test_没有纯运维清单词(self):
        """清单写的是机制，不是 helm 参数与部署命令。"""
        banned = ["helm install", "kubectl apply", "docker run", "values.yaml"]
        text = self._text()
        hit = [w for w in banned if w in text]
        self.assertEqual(hit, [], f"混进了运维清单词：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 vald 源码。

    一次扫完所有 .go，别每个符号都重扫。源码不在本机时跳过。
    """

    ROOT = r"D:\opensource-repos\vector\vald"

    SYMBOLS = [
        # 网关广播与聚合
        "Aggregator", "valdStdAggr", "valdPairingHeapAggr", "newPairingHeap",
        "pairingNode", "mergeMinNodes", "mergePairsMaxNodes",
        "aggregationSearch", "executeSearchBroadcast", "searchSubsetCount",
        "searchQuorum", "selectAggregator", "calculateNum", "broadcastFirst",
        "existsWithID", "BroadCastKind", "BroadCastSlice", "DoMulti",
        "NextRotateOffset", "broadCastWith", "doMultiCarrier",
        # 服务发现
        "refreshSnapshots", "podsByAppName", "toNodes", "responsePod",
        "byMemoryUsage", "listSyncController", "stripResponsePodNodes",
        "podEntries", "discoverAddrs", "disconnectOldAddrs", "dnsDiscovery",
        # index manager 与作业
        "saveOnTick", "shouldSaveList", "minUncommitted", "loadInfos",
        "createIndexConcurrency", "correctShortage", "correctOversupply",
        "correctTimestamp", "loadReplicaInfo", "NumberOfCorrectedReplication",
        "createSnapshot", "createPVC", "mountedClaimName", "rollbackContext",
        "withReplicaID", "parseReplicaID", "podOnReconcile",
        "reconcileRotatorJob", "needsRotation", "ensureJobConcurrency",
        # agent 增量提交
        "PushInsert", "RangePopDelete", "IVExists", "GetVectorWithTimestamp",
        "BidiMap", "SetTimestamp", "GetInverse", "dropStaleQueued",
        "AgentMetadataFileName", "RegenerateIndexes",
        # NGT / Faiss 封装
        "GetGraphStatistics", "BulkInsertCommit", "createIndexLocked",
        "moveAndSwitchSavedData", "readyForUpdate", "removeInvalidIndex",
        "searchInto", "searchSlow", "GetErrorBuffer", "resetTrainState",
        "removeBuffered", "saveKVS", "searchK", "initFaiss",
        "moveAsideLegacyIndexFile", "GetTrainSize",
        # sidecar
        "StorageObserver", "startBackupLoop", "requestBackup",
        "isValidMetadata", "watchOrigin", "startRestore", "initCompressor",
        "initBucket", "StorageInfo",
        # gRPC 传输与容错
        "RangeConcurrent", "RangeSliceConcurrent", "OrderedRangeConcurrent",
        "poolConn", "refreshConn", "getHealthyConn", "InitCodec",
        "WrapWithAborted", "ParseError", "ValdGRPCResourceTypePrefix",
        "StateHalfOpen", "isReady", "backoffFactor",
        # filter / operator / 平台
        "filterSearchVector", "filterSearchDistances", "filterAddrs",
        "vectorizerAddr", "dynamicTarget", "dialPodSPDY",
        "extractPodsFromEndpoints", "listReconciler", "objectReconciler",
        "phaseWaitForClusterCreate", "reconcilePhase", "syncPhase",
        "nodePoolCapability", "newResourceController", "startJobLoop",
        "FanOut", "Serialize", "AnyToErrorDetail",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "vald 源码不在本机")
    def test_符号能在源码里找到(self):
        parts = []
        for p in Path(self.ROOT).rglob("*.go"):
            if p.name.endswith("_test.go"):
                continue
            try:
                parts.append(p.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 vald 源码里找不到：{missing}")

    def test_符号数量够(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "SYMBOLS 少于 30 条，验证面太窄")

    def test_符号不重复(self):
        dup = {s for s in self.SYMBOLS if self.SYMBOLS.count(s) > 1}
        self.assertEqual(dup, set(), f"SYMBOLS 里重复：{dup}")


class TestSourceAnchors(unittest.TestCase):
    """docstring 里的「path N-M 行」必须与真实源码对得上（实测锚点，不许编）。"""

    ROOT = r"D:\opensource-repos\vector\vald"
    ANCHOR_RE = re.compile(r"^\s+(\S+\.go)\s+1-(\d+)\s+行", re.MULTILINE)

    def _anchors(self):
        return [(m.group(1), int(m.group(2))) for m in self.ANCHOR_RE.finditer(F.__doc__ or "")]

    def test_锚点条数够(self):
        self.assertGreaterEqual(len(self._anchors()), 40,
                                f"只写了 {len(self._anchors())} 条锚点，覆盖不够")

    @unittest.skipUnless(os.path.isdir(ROOT), "vald 源码不在本机")
    def test_锚点路径存在且行数实测吻合(self):
        root = Path(self.ROOT)
        for rel, declared in self._anchors():
            p = root / rel
            with self.subTest(path=rel):
                self.assertTrue(p.is_file(), f"锚点路径不存在：{rel}")
                with p.open(encoding="utf-8", errors="ignore") as fh:
                    actual = sum(1 for _ in fh)
                tol = max(3, int(actual * 0.02))
                self.assertLessEqual(abs(actual - declared), tol,
                                     f"{rel} 声明到 {declared} 行，实测 {actual} 行")

    def test_锚点行号从1开始(self):
        for rel, declared in self._anchors():
            with self.subTest(path=rel):
                self.assertGreater(declared, 1, f"{rel} 的结束行号不合法")


class TestGroupScope(unittest.TestCase):
    """分组按「用户能力」切，不是按包目录切：每组要有自己的机制面，且不许一柱擎天。"""

    def test_分组覆盖十块能力面(self):
        names = [g for g, _ in F.GROUPS]
        self.assertEqual(len(names), 10, f"分组数变了：{len(names)}")
        for key in ("Gateway", "Discoverer", "IndexManager", "Agent",
                    "NGT", "Faiss", "Sidecar", "Filter", "gRPC", "Operator"):
            with self.subTest(key=key):
                hit = [g for g in names if key in g]
                self.assertEqual(len(hit), 1, f"{key} 的能力面应恰好占一组：{names}")

    def test_没有一组一柱擎天(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                self.assertLessEqual(len(items), 15, f"{g} 有 {len(items)} 页，切得太细")

    def test_每组的图数与页数匹配(self):
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                figs = sum(len(f) for _, _, f in items)
                self.assertGreaterEqual(figs / len(items), 2.0,
                                        f"{g} 平均不足 2 图/页")


class TestFigureUniqueness(unittest.TestCase):
    """跨特性图标题唯一性：一条机制拆成两页会在这里暴露。"""

    def test_图标题无逐字重复(self):
        import wiki_figure_unique as FU
        dups = FU.exact_duplicates(F.GROUPS)
        self.assertEqual(dups, [], f"跨特性图标题逐字重复：{dups}")

    def test_图标题无近似重复(self):
        import wiki_figure_unique as FU
        dups = FU.near_duplicates(F.GROUPS)
        self.assertEqual(dups, [], f"跨特性图标题近似重复：{dups}")


class TestPlanSymbols(unittest.TestCase):
    """正文里的英文标识符必须能在源码里找到（与 SYMBOLS 互补的那一层）。"""

    ROOT = r"D:\opensource-repos\vector\vald"

    @unittest.skipUnless(os.path.isdir(ROOT), "vald 源码不在本机")
    def test_正文标识符都真实存在(self):
        import wiki_plan_symbols as PS
        try:
            from test_all_plans_quality import GLOBAL_ALLOW
        except Exception:  # pragma: no cover - 允许单独运行本文件
            GLOBAL_ALLOW = frozenset()
        missing = PS.audit(F, self.ROOT, allowlist=GLOBAL_ALLOW)
        self.assertEqual(missing, [], f"正文里这些标识符在 vald 源码里找不到：{missing}")


class TestFeatureText(unittest.TestCase):
    """每条特性都要写清「用户能做什么」，不是把函数名翻译成中文。"""

    def test_每条特性都有用户能力描述(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(c), 20, f"{f}: 能力描述太短 —— {c}")

    def test_能力描述从用户视角起句(self):
        bad = ("本函数", "该方法", "该函数", "此函数", "本模块")
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertFalse(any(c.startswith(b) for b in bad),
                                 f"{f}: 能力描述是函数说明不是用户能力 —— {c}")

    def test_能力描述不写代码符号(self):
        """能力段用中文说人话，代码符号只在特性名与图理由里出现。"""
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertNotIn("(", c, f"{f}: 能力段不该出现函数签名 —— {c}")
                self.assertNotIn("_", c, f"{f}: 能力段不该出现下划线标识符 —— {c}")


if __name__ == "__main__":
    unittest.main()
