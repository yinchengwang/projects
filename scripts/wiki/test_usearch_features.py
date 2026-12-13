# -*- coding: utf-8 -*-
"""usearch 特性清单的门禁。

与 test_faiss_features.py 同构的通用判据 + usearch 专属检查：
- 通用判据：特性条数（T3-大 70-110）、无 0 图、骨架合法且同条不重复、
  标题与理由够长、理由写「让读者看到……从而理解……」、平均图数、字数累加
- 项目专属：必须覆盖图游走、批量事务、同步契约、量化阶梯、位量化、
  1-to-4 与 tiled 两套内核、扫描评分器、SafeGraphs 检查点、NVMe 队列、
  多语言绑定与协议验证
- 防串项目：他库专有机制（faiss 工厂串与 nprobe、milvus 段合并、pgvector
  类型接入、leveldb LSM、hnswlib SpaceInterface、磁盘图索引 DiskANN）带语境
  禁用；HNSW、SIMD、召回、量化这类通名不列禁用，避免误伤自有机制
- 防虚构：SYMBOLS 必须能在真实源码里搜到
"""
import os
import re
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import usearch_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T3-大档目标 70-110 页；低于 70 是漏整块，高于 110 是在按函数切。"""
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

    def test_特性名不重复(self):
        feats = [f for _, f, _, _ in _all()]
        dup = sorted({x for x in feats if feats.count(x) > 1})
        self.assertEqual(dup, [], f"特性名重复：{dup}")

    def test_深页不超过总页数(self):
        t = F.totals()
        self.assertLessEqual(t["deep"], t["pages"])
        self.assertEqual(t["std"] + t["deep"], t["pages"])

    def test_深页约三分之一(self):
        """设计要求深页约 1/3，给一个宽容区间但别退化成全是标准页。"""
        t = F.totals()
        ratio = t["deep"] / t["pages"]
        self.assertGreaterEqual(ratio, 0.25, f"深页只占 {ratio:.2f}，太少")
        self.assertLessEqual(ratio, 0.50, f"深页占 {ratio:.2f}，太多")

    def test_深页白名单没有多余项(self):
        features = {f for _, f, _, _ in _all()}
        extra = set(F.DEEP) - features
        self.assertEqual(extra, set(), f"DEEP 里列了不存在的特性：{extra}")

    def test_每组都有一部分深页(self):
        """深页不能全挤在一组里，也不能有一组全是标准页。"""
        features = {f for _, f, _, _ in _all()}
        self.assertTrue(set(F.DEEP) <= features,
                        f"DEEP 里有不存在的特性：{set(F.DEEP) - features}")
        for g, items in F.GROUPS:
            with self.subTest(group=g):
                deep = [f for f, _, _ in items if f in F.DEEP]
                self.assertGreaterEqual(len(deep), 1, f"{g} 一个深页都没有")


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

    def test_每条特性图数落在区间(self):
        for g, f, c, figs in _all():
            with self.subTest(feature=f):
                self.assertGreaterEqual(len(figs), 2, f"{f} 只有 {len(figs)} 张图")
                self.assertLessEqual(len(figs), 4, f"{f} 有 {len(figs)} 张图，太碎")

    def test_骨架种类够多(self):
        used = set(k for _, _, _, figs in _all() for k, _, _ in figs)
        self.assertGreaterEqual(len(used), 10, f"只用了 {len(used)} 种骨架")

    def test_字数按页型逐节累加(self):
        """设计文档 §3.1：标准页 4,500 字，深页 6,800 字，不许取平均。"""
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestUsearchCoreCoverage(unittest.TestCase):
    """usearch 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        # 图与游走
        "游走", "入口点", "候选", "邻居", "连通", "分片", "水印", "插入",
        # 事务与并发
        "同步契约", "并发", "不可变", "独占", "等轮", "发布", "原子",
        # 量化与精度
        "量化", "位量化", "整数量化", "FP8", "bf16", "范数", "召回", "重排",
        # 内核与内存
        "SIMD", "距离核", "tiled", "预取", "arena", "对齐", "缓存",
        # 检索算子
        "过滤", "谓词", "乘积", "注意力", "maxsim", "折叠",
        # 持久化与驻留
        "检查点", "SafeGraphs", "清单", "NVMe", "io_uring", "VRAM",
        "内存", "磁盘", "驻留", "保存计划",
        # 绑定与工程
        "C ABI", "Python", "JavaScript", "Rust", "SDK", "构建", "模型检查",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 usearch 核心机制：{kw}")

    def test_核心词不重复(self):
        dup = sorted({k for k in self.CORE if self.CORE.count(k) > 1})
        self.assertEqual(dup, [], f"CORE 里重复：{dup}")

    def test_至少二十条核心词(self):
        self.assertGreaterEqual(len(self.CORE), 20)


class TestNoBleed(unittest.TestCase):
    """防串词表：他库专有机制一律 FAIL（带语境）。

    usearch 自有实现的名字（SafeGraphs、ram_index、nvme_index、quads、
    tiles、maxsim、keep_diverse 等出现在 usearch 源码里）不列禁用；
    HNSW、SIMD、召回、量化、倒排之外的通用词也不列，避免误伤。
    本清单文本里不应出现下列任何他库专有词。
    """

    FAISS_ONLY = ["index_factory", "nprobe", "IVFPQ", "IndexFlat", "IndexIVF",
                  "ProductQuantizer", "ScalarQuantizer", "faiss"]
    MILVUS_ONLY = ["Milvus", "segment合并", "段合并", "Compaction", "compaction"]
    PGVECTOR_ONLY = ["pgvector", "varlena", "opclass", "ivfflat"]
    LEVELDB_ONLY = ["LSM", "SSTable", "MANIFEST", "VersionEdit", "MemTable",
                    "WriteBatch", "leveldb"]
    LMDB_ONLY = ["mdb_page", "MDB_env", "MDB_cursor", "lmdb"]
    MEMCACHED_ONLY = ["slab class", "LRU crawler", "memcached", "item_alloc"]
    HNSWLIB_ONLY = ["SpaceInterface", "DELETE_MARK", "VisitedList",
                    "LevelLogger", "hnswlib", "maxM0_", "getNeighborsByHeuristic"]
    DISKANN_ONLY = ["Vamana", "DiskANN", "磁盘图索引"]
    AEROSPIKE_ONLY = ["as_partition", "as_record", "aerospike", "sprig"]
    VECTORCHORD_ONLY = ["vectorchord", "vchordg", "vchordrq"]
    SQLITE_ONLY = ["vec0", "xBestIndex", "sqlite-vec", "sqlite-vector"]
    POSTGRES_ONLY = ["pd_lower", "pd_upper", "pg_class", "HeapTuple", "TOAST"]

    GROUPS = {
        "faiss": FAISS_ONLY,
        "milvus": MILVUS_ONLY,
        "pgvector": PGVECTOR_ONLY,
        "leveldb": LEVELDB_ONLY,
        "lmdb": LMDB_ONLY,
        "memcached": MEMCACHED_ONLY,
        "hnswlib": HNSWLIB_ONLY,
        "diskann": DISKANN_ONLY,
        "aerospike": AEROSPIKE_ONLY,
        "vectorchord": VECTORCHORD_ONLY,
        "sqlite": SQLITE_ONLY,
        "postgres内核": POSTGRES_ONLY,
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

    def test_禁用表覆盖多个他库(self):
        self.assertGreaterEqual(len(self.GROUPS), 8)


class TestRealSymbols(unittest.TestCase):
    """清单里暗引的符号必须真实存在于 usearch 源码。

    一次扫完 include/ src/ cpp/ c/ python/ javascript/ rust/ 下的源码，别每个
    符号都重扫。源码不在本机时跳过，不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\vector\usearch"

    SYMBOLS = [
        # basic 层与游走
        "basic", "ram_index", "ram_indexes", "ram_cursor", "traversal_context",
        "walk_demand_t", "predicate_fold", "keep_diverse_t", "keep_closest_t",
        "scored_node", "links_view", "columns_extents_t",
        # 事务、容量与同步
        "insert_config_t", "search_config_t", "refine_config_t", "reshard_config_t",
        "reserve_capacity_t", "chunk_schedule", "geometry_t", "synchronization_t",
        "concurrent_k", "immutable_k", "exclusive_k", "contended_k",
        "dispense_", "await_turn_", "last_visible_id_", "health_plan_t",
        "reachability_t", "traversal_stats_t",
        # 量化、内核与内存
        "dtype_t", "nk_dtype_of", "quads_ladder", "highest_kit", "tiles_ladder",
        "u1x8_serial_quads_kit_t", "i8_serial_quads_kit_t", "scan_scorer",
        "quads_scorer", "tiles_scorer", "elementwise_ladder",
        # 折叠算子
        "maxsim", "multiply_fold", "attention_rescoring", "indexer_rescoring",
        "search_if", "search_stream", "a_fold", "dummy_fold_t", "metric_staging_t",
        "seeded_bijection", "growing_hash_set", "keep_diverse_t",
        # 持久化与驻留
        "safegraphs", "persisted_columns_t", "saved_shape_t", "shard_checkpoints",
        "nvme_index", "nvme_indexes", "nvme_executor", "io_queue_variant",
        "file_medium_t", "io_buffers", "blocking_files", "replace_file_durably",
        "vram_index", "vram_dense_kernel_t",
        "vram_nvidia_index", "vram_amd_index", "vram_apple_index",
        # 工具与基础设施
        "chunked_multimap", "ram_tables", "ram_sorts", "ram_buffers",
        "sample_plan", "sanitizers", "ram_device", "ram_shards",
        # 绑定
        "usearch_status_t", "usearch_scalar_t", "usearch_outcome_t",
        "usearch_predicate_cost_t", "usearch_dense_index_t", "dense_index_t",
        "Deferred", "arena_t", "executor_t",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "usearch 源码不在本机")
    def test_符号能在源码里找到(self):
        suffixes = (".hpp", ".cpp", ".c", ".h", ".cu", ".cuh", ".hip", ".metal",
                    ".py", ".pyi", ".rs", ".ts", ".js")
        parts = []
        for sub in ("include", "src", "cpp", "c", "python", "javascript", "rust"):
            base = Path(self.ROOT) / sub
            if not base.is_dir():
                continue
            for p in base.rglob("*"):
                if p.suffix not in suffixes:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
        body = "\n".join(parts)
        self.assertGreater(len(body), 1_000_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 usearch 源码里找不到：{missing}")

    def test_符号数够多(self):
        self.assertGreaterEqual(len(self.SYMBOLS), 30)


class TestSourceAnchors(unittest.TestCase):
    """docstring 的「源码锚点」段：每行必须是真实文件 + 实测行数，不许编。"""

    ROOT = TestRealSymbols.ROOT
    PATTERN = re.compile(r"^\s{2}(\S+)\s+(\d+)\s+行\s*$", re.M)

    def _anchors(self):
        doc = F.__doc__ or ""
        head, sep, _ = doc.partition("**与同域前序项目的对照")
        self.assertTrue(sep, "docstring 缺「源码锚点」之后的对照段")
        start = head.find("源码锚点")
        self.assertGreaterEqual(start, 0, "docstring 缺「源码锚点」段")
        return self.PATTERN.findall(head[start:])

    def test_锚点条数够多(self):
        rows = self._anchors()
        self.assertGreaterEqual(len(rows), 30, f"只有 {len(rows)} 条锚点")

    def test_锚点路径不重复(self):
        rows = [r[0] for r in self._anchors()]
        dup = sorted({x for x in rows if rows.count(x) > 1})
        self.assertEqual(dup, [], f"锚点重复：{dup}")

    @unittest.skipUnless(os.path.isdir(TestRealSymbols.ROOT), "usearch 源码不在本机")
    def test_锚点行数是实测值(self):
        root = Path(self.ROOT)
        bad = []
        for rel, claimed in self._anchors():
            p = root / rel
            with self.subTest(path=rel):
                self.assertTrue(p.is_file(), f"锚点文件不存在：{rel}")
                actual = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
                if actual != int(claimed):
                    bad.append((rel, int(claimed), actual))
        self.assertEqual(bad, [], f"这些锚点行数与实测不符：{bad}")


if __name__ == "__main__":
    unittest.main()
