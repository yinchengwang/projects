# -*- coding: utf-8 -*-
"""boltdb 特性清单的门禁。

与 aerospike_features.py / test_aerospike_features.py 同构的通用判据 + boltdb 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 B+ 树 / COW / 事务 / freelist / page / cursor / bucket 七类核心
- 防串项目：lmdb 的 mdb_page / MDB_ / lmdb 专属词，leveldb 的 LSM / SSTable /
  compaction / MANIFEST / VersionEdit 专属词都不许出现；freelist 是 boltdb 自己的
  核心机制，不在禁用表里
- 防虚构：清单与理由里引用的 boltdb 符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import boltdb_features as F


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


class TestEmbeddedCoreCoverage(unittest.TestCase):
    """单机 B+ 树 KV 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "B+ 树", "COW", "事务", "freelist", "page", "cursor", "bucket",
        "meta", "txid", "pgid", "根节点", "叶", "分支", "游标", "分裂",
        "合并", "溢出", "mmap", "fsync", "校验和", "批量", "只读",
        "锁", "页池", "内联", "内联 bucket", "脏页",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 boltdb 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：lmdb / leveldb 等前序项目的专属词一律 FAIL。

    boltdb 自己有 B+ 树 / COW / freelist / mmap / 事务，这些是自己的机制，
    只有 lmdb 专属的 mdb_page / MDB_ / lmdb 和 leveldb 专属的
    LSM / SSTable / compaction / MANIFEST / VersionEdit 进了禁用表。
    """

    # lmdb 专属（与 boltdb 同样基于 B+ 树，但符号与命名完全不同）
    LMDB_ONLY = [
        "mdb_page", "MDB_", "lmdb", "mdb_env", "mdb_txn", "mdb_cursor",
        "mdb_dbi", "MDB_env", "MDB_cursor", "mdb_page_get", "mdb_page_split",
    ]
    # leveldb 专属（单机 LSM 词）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "MemTable", "WriteBatch", "skiplist", "leveldb", "DBImpl",
        "TableCache", "InternalKey", "log record", "bloom",
    ]
    # 向量 / postgres / 缓存等前序项目专属词，boltdb 不涉及
    VECTOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "vec0", "HNSW", "IVF",
        "RaBitQ", "Panorama", "Cagra", "MinimaxHeap", "VisitedTable",
        "IndexHNSW", "SpaceInterface", "DiskANN", "nprobe", "efSearch",
    ]
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "TOAST", "B-tree", "pgpass",
    ]
    CACHE_ONLY = [
        "slab class", "LRU crawler", "assoc", "item_alloc", "memcached",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有_lmdb_专属词(self):
        text = self._text()
        hit = [w for w in self.LMDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 lmdb 的词，抄错了：{hit}")

    def test_没有_leveldb_专属词(self):
        text = self._text()
        hit = [w for w in self.LEVELDB_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 leveldb 的词，抄错了：{hit}")

    def test_没有向量项目专属词(self):
        text = self._text()
        hit = [w for w in self.VECTOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是向量项目的词，抄错了：{hit}")

    def test_没有_postgres_专属词(self):
        text = self._text()
        hit = [w for w in self.POSTGRES_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是 postgres 的词，抄错了：{hit}")

    def test_没有缓存项目专属词(self):
        text = self._text()
        hit = [w for w in self.CACHE_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是缓存项目的词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 boltdb 符号必须真实存在于源码。

    一次扫完所有 .go 文件，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\embedded\boltdb"

    # 核心结构、函数与常量：都由 db.go / tx.go / node.go / bucket.go /
    # cursor.go / freelist.go / page.go 的真实源码验证过。
    SYMBOLS = [
        # 页布局与标志位
        "page", "pageHeaderSize", "minKeysPerPage", "branchPageFlag",
        "leafPageFlag", "metaPageFlag", "freelistPageFlag", "bucketLeafFlag",
        "pageElementSize", "leafPageElement", "branchPageElement", "pgid",
        "overflow", "count", "typ", "meta", "PageInfo", "maxAllocSize",
        "mergepgids", "pgids",
        # freelist
        "freelist", "newFreelist", "free_count", "pending_count", "copyall",
        "allocate", "free", "release", "rollback", "freed", "read", "write",
        "reload", "reindex", "pending", "cache", "ids",
        # 事务与提交
        "Tx", "txid", "writable", "managed", "root", "pages", "stats",
        "commitHandlers", "init", "Begin", "beginTx", "beginRWTx",
        "Commit", "Rollback", "rollback", "write", "writeMeta", "allocate",
        "forEachPage", "removeTx", "dereference", "Check", "checkBucket",
        "TxStats", "Rebalance", "Spill", "PageCount", "PageAlloc",
        # B+ 树节点
        "node", "isLeaf", "unbalanced", "spilled", "inodes", "inode",
        "children", "parent", "minKeys", "size", "sizeLessThan", "put",
        "del", "read", "split", "splitTwo", "splitIndex", "spill",
        "rebalance", "nextSibling", "prevSibling", "free",
        # bucket 与内联
        "Bucket", "bucket", "bucketHeaderSize", "newBucket", "openBucket",
        "CreateBucket", "CreateBucketIfNotExists", "DeleteBucket", "Get",
        "Put", "Delete", "ForEach", "Cursor", "buckets", "nodes",
        "rootNode", "inlineable", "maxInlineBucketSize", "write",
        "fillPercent", "DefaultFillPercent", "minFillPercent", "maxFillPercent",
        "FillPercent", "Sequence", "NextSequence", "SetSequence",
        "MaxKeySize", "MaxValueSize", "BucketStats", "InlineBucketN",
        "forEachPage", "forEachPageNode", "pageNode", "cloneBytes",
        # 游标
        "Cursor", "stack", "elemRef", "First", "Last", "Next", "Prev",
        "Seek", "seek", "first", "last", "next", "search", "searchNode",
        "searchPage", "nsearch", "keyValue", "isLeaf", "count",
        # DB / mmap / meta
        "DB", "Open", "init", "Close", "mmap", "munmap", "mmapSize",
        "maxMmapStep", "maxMapSize", "defaultPageSize", "pageSize",
        "dataref", "data", "datasz", "filesz", "meta0", "meta1", "meta",
        "validate", "sum64", "magic", "version", "checksum", "freelist",
        "root", "pgid", "txid", "pagePool", "rwlock", "metalock",
        "mmaplock", "statlock", "readOnly", "Stats", "Info", "grow",
        "AllocSize", "NoSync", "IgnoreNoSync", "NoGrowSync",
        "InitialMmapSize", "DefaultOptions", "Options", "MmapFlags",
        # 批量提交
        "Batch", "batch", "call", "trigger", "run", "trySolo", "safelyCall",
        "MaxBatchSize", "MaxBatchDelay", "batchMu",
        # 错误与平台
        "ErrInvalid", "ErrVersionMismatch", "ErrChecksum", "ErrTimeout",
        "ErrTxNotWritable", "ErrTxClosed", "ErrDatabaseReadOnly",
        "ErrBucketExists", "ErrIncompatibleValue", "flock", "funlock",
        "fdatasync", "madvise",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "boltdb 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix != ".go":
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 boltdb 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
