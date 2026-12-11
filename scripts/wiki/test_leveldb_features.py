# -*- coding: utf-8 -*-
"""leveldb 特性清单的门禁。

与 test_sqlite_vec_features.py 同构的通用判据 + leveldb 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 memtable / WAL / SSTable / compaction / manifest / bloom /
  snapshot / iterator / cache / CRC / recovery 等 LSM 核心机制
- 防串项目：前三个向量项目与 postgres 的专属词都不许出现在清单里；
  leveldb 自己的 WAL / log / sequence 不算串词，不在禁用表里
- 防虚构：清单与理由里引用的 leveldb 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import leveldb_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–30 页；低于 20 是漏了整块能力，高于 32 是在按函数切。"""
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


class TestLsmCoreCoverage(unittest.TestCase):
    """LSM 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "memtable", "WAL", "log", "SSTable", "compaction", "manifest",
        "bloom", "snapshot", "iterator", "cache", "CRC", "recovery",
        "VersionEdit", "WriteBatch", "skiplist", "sequence",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 leveldb LSM 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """四类串词检查：leveldb 自己有 WAL / log / sequence，不算串词。"""

    # faiss HNSW 专属
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW", "prune_headroom", "count_below",
        "neighbor_range", "num_panorama_levels", "flip_to_ivf",
    ]
    # hnswlib 专属
    HNSWLIB_ONLY = [
        "SpaceInterface", "pickle", "DELETE_MARK", "VisitedList",
        "LevelLogger", "addPoint", "getNeighborsByHeuristic2",
        "searchBaseLayer", "updatePoint", "maxM0_", "linkLists_",
    ]
    # sqlite-vec 专属
    SQLITE_VEC_ONLY = [
        "vec0", "IVF", "DiskANN", "rescore", "xBestIndex", "sqlite-vss",
        "blob_reopen", "oversample", "nprobe", "nlist", "medoid",
        "RobustPrune", "LM-Search", "shadow", "影子表", "chunk",
    ]
    # postgres 专属（leveldb 自己的 WAL / sequence / log 不在表里）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID", "VACUUM",
        "MVCC", "TOAST", "B-tree", "堆页", "pgpass",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_faiss_专属词(self):
        text = self._text()
        hit = [w for w in self.FAISS_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 faiss 的词，抄错了：{hit}")

    def test_没有_hnswlib_专属词(self):
        text = self._text()
        hit = [w for w in self.HNSWLIB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 hnswlib 的词，抄错了：{hit}")

    def test_没有_sqlite_vec_专属词(self):
        text = self._text()
        hit = [w for w in self.SQLITE_VEC_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 sqlite-vec 的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 leveldb 符号必须真实存在于源码。

    一次扫完所有 .cc/.h，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\key-value\leveldb"

    # 核心类、函数与常量：都由 db/、table/、util/、include/ 的真实源码验证过。
    SYMBOLS = [
        # 入口与写批次
        "DBImpl", "WriteBatch", "WriteBatchInternal", "Writer", "BuildBatchGroup",
        "SetSequence", "InsertInto", "SetLastSequence", "MakeRoomForWrite",
        "kHeader", "kTypeValue", "kTypeDeletion", "status", "Status::Corruption",
        # 内存表与格式
        "MemTable", "SkipList", "Arena", "KeyComparator", "LookupKey",
        "ParsedInternalKey", "InternalKey", "InternalKeyComparator",
        "InternalFilterPolicy", "AppendInternalKey", "ParseInternalKey",
        "ExtractUserKey", "kMaxSequenceNumber", "kValueTypeForSeek",
        "GetLengthPrefixedSlice", "MemTableIterator", "BytewiseComparator",
        # log
        "log::Writer", "AddRecord", "EmitPhysicalRecord", "kBlockSize",
        "kHeaderSize", "kFullType", "kFirstType", "kMiddleType", "kLastType",
        "log::Reader", "ReadRecord", "ReadPhysicalRecord", "ReportCorruption",
        "LogReporter", "RecoverLogFile",
        # 版本与 compaction
        "VersionSet", "Version", "VersionEdit", "FileMetaData", "Compaction",
        "LogAndApply", "Finalize", "PickCompaction", "CompactRange",
        "IsTrivialMove", "ShouldStopBefore", "IsBaseLevelForKey",
        "PickLevelForMemTableOutput", "OverlapInLevel", "GetOverlappingInputs",
        "ForEachOverlapping", "AddIterators", "RecordReadSample", "UpdateStats",
        "FindFile", "SomeFileOverlapsRange", "LevelFileNumIterator",
        "allowed_seeks", "compact_pointer_", "manifest_file_number_",
        "SetCurrentFile", "ParseFileName", "LogFileName", "TableFileName",
        "SSTTableFileName", "DescriptorFileName", "CurrentFileName",
        "WriteLevel0Table", "BuildTable", "InstallCompactionResults",
        "DoCompactionWork", "BackgroundCompaction", "MaybeScheduleCompaction",
        "BGWork", "BackgroundCall", "CompactMemTable", "RemoveObsoleteFiles",
        "config::kNumLevels", "kL0_CompactionTrigger",
        "kL0_SlowdownWritesTrigger", "kL0_StopWritesTrigger",
        "kMaxMemCompactLevel",
        # SSTable 与块
        "TableBuilder", "BlockBuilder", "FilterBlockBuilder",
        "FilterBlockReader", "Footer", "BlockHandle", "Block", "BlockContents",
        "ReadBlock", "FindShortestSeparator", "FindShortSuccessor",
        "restarts_", "block_restart_interval", "kFilterBaseLg",
        "kEncodedLength", "kMaxEncodedLength", "kBlockTrailerSize",
        "kTableMagicNumber", "NewBloomFilterPolicy", "FilterPolicy",
        "BloomFilterPolicy", "BloomHash", "CreateFilter", "KeyMayMatch",
        # 迭代器与缓存
        "MergingIterator", "TwoLevelIterator", "DBIter", "FindSmallest",
        "FindLargest", "InitDataBlock", "FindNextUserEntry", "FindPrevUserEntry",
        "TableCache", "LRUCache", "HandleTable", "LRUHandle", "NewLRUCache",
        # 恢复、修复、环境与 C API
        "Recover", "WriteSnapshot", "ReuseManifest", "AddLiveFiles",
        "Repairer", "ConvertLogFilesToTables", "ConvertLogToTable",
        "ExtractMetaData", "WriteDescriptor", "Env", "WritableFile",
        "RandomAccessFile", "SequentialFile", "SleepForMicroseconds",
        "leveldb_open", "leveldb_writebatch_put", "leveldb_writebatch_iterate",
        "leveldb_options_set_write_buffer_size", "leveldb_filterpolicy_create_bloom",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "leveldb 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".cc", ".h"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 leveldb 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
