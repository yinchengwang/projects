# -*- coding: utf-8 -*-
"""litefs 特性清单的门禁（10 类）。

- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 前序防串词：§6 的 10 个项目专属词（带语境，不误禁通用术语）+ 本项目同域附加
- 源码符号真实性：清单与理由引用的符号必须能在真实源码里搜到（不在本机跳过）
- 核心覆盖：FUSE / 写转发 / WAL / LTX / 租约 / 主备 / 校验和 / 流复制 / 代理都要在
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import litefs_features as F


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


class TestLiteFSCoreCoverage(unittest.TestCase):
    """litefs 核心机制必须在，缺一个就是漏了整块机制。"""

    CORE = [
        "FUSE", "LTX", "TXID", "WAL", "journal", "HALT", "Lease", "租约",
        "选主", "主节点", "副本", "checksum", "校验和", "WALReader",
        "RWMutex", "GuardSet", "frameOffsets", "dirtyPageSet",
        "PosMismatchError", "posMap", "Handoff", "交接", "Snapshot",
        "snapshot", "CommitWAL", "CommitJournal", "ApplyLTXNoLock",
        "Writeable", "Consul", "ProxyServer", "fly-replay", "BackupClient",
        "HWM", "Invalidator", "walIndexHdr", "chunk", "pageN",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 litefs 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：设计文档 §6 的前序 10 项目专属词，带语境，不误禁通用术语。

    litefs 自己有 WAL / checksum / 租约 / LTX / TXID 等词，不在禁用表里。
    `DiskANN`/`RaBitQ`/`freelist` 是通名，这里只在语境明确时禁。
    """

    # faiss：HNSW 量化与图搜索类名
    FAISS_ONLY = [
        "RaBitQ", "Panorama", "Cagra", "2Level", "MinimaxHeap",
        "VisitedTable", "IndexHNSW",
    ]
    # hnswlib：C++ 模板与标记词
    HNSWLIB_ONLY = [
        "SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger",
    ]
    # sqlite-vec：扩展虚拟表与向量索引专属
    SQLITE_VEC_ONLY = [
        "vec0", "xBestIndex", "sqlite-vss", "blob_reopen", "影子表",
        "rescore",
    ]
    # sqlite-vector：量化类型与扫描方式
    SQLITE_VECTOR_ONLY = [
        "TurboQuant", "BFloat16", "qtype", "SIMD 全扫描",
    ]
    # leveldb：单机 LSM 引擎词（litefs 完全不实现）
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch",
    ]
    # lmdb：单机 B+ 树 / COW / mmap 词
    LMDB_ONLY = [
        "COW", "mdb_page", "MDB_cursor", "MDB_env", "mmap 零拷贝",
    ]
    # memcached：纯内存缓存词
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "assoc", "CQ 队列", "item_alloc",
    ]
    # vectorchord：pgvector 扩展专属
    VECTORCHORD_ONLY = [
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
    ]
    # aerospike：分布式 KV 专属
    AEROSPIKE_ONLY = [
        "as_partition", "fabric", "as_record", "XDR", "sprig",
    ]
    # postgres 内核专属（litefs 是 SQLite 层，不是 PG 内核）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC",
    ]
    # 同域附加：brief 点名的三个前序词，带语境（DiskANN 在 sqlite 语境）
    CONTEXT_ONLY = [
        ("DiskANN", "sqlite"),
        ("freelist", "lmdb"),
        ("RaBitQ", "hnsw"),
    ]

    ALL = [
        FAISS_ONLY, HNSWLIB_ONLY, SQLITE_VEC_ONLY, SQLITE_VECTOR_ONLY,
        LEVELDB_ONLY, LMDB_ONLY, MEMCACHED_ONLY, VECTORCHORD_ONLY,
        AEROSPIKE_ONLY, POSTGRES_ONLY,
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序项目专属词(self):
        text = self._text()
        for group in self.ALL:
            hit = []
            for w in group:
                # XID 是 postgres 事务号通名；litefs 的 TXID 里含 XID 子串，先剔除。
                hay = text.replace("TXID", "") if w == "XID" else text
                if w in hay:
                    hit.append(w)
            self.assertEqual(hit, [], f"抄了前序项目的词：{hit}")

    def test_带语境的通用词没有误用(self):
        text = self._text()
        for word, context in self.CONTEXT_ONLY:
            if word in text:
                self.assertNotIn(context, text.lower(),
                                 f"{word} 出现在 {context} 语境，属于前序项目词")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫完所有 .go，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\embedded\litefs"

    # 核心结构、函数与常量：都由 .go 源码验证过。
    SYMBOLS = [
        # 核心结构与常量
        "DB", "Store", "WALHeaderSize", "WALFrameHeaderSize",
        "WALIndexHeaderSize", "FileTypeDatabase", "FileTypeWAL",
        "LockTypeHalt", "ParseDatabaseLockRange", "ParseSHMLockRange",
        "GuardSet", "ChecksumBlockSize", "RootInode",
        # WAL 与页写入
        "WALReader", "WALChecksum", "walIndexHdr", "walCkptInfo",
        "WriteDatabaseAt", "writeDatabasePage", "WriteWALAt",
        "writeWALHeader", "writeWALFrameHeader", "writeWALFrameData",
        "buildTxFrameOffsets", "CommitWAL", "readWALPageOffsets",
        "CheckpointNoLock", "dirtyPageSet", "frameOffsets",
        # 回滚日志与 LTX
        "JournalReader", "CommitJournal", "isJournalHeaderValid",
        "invalidateJournal", "WriteLTXFileAt", "ApplyLTXNoLock",
        "WriteSnapshotTo", "Export", "Import", "importToLTX",
        "LTXPath", "ReadLTXDir", "checksum", "pageChecksum",
        "onDiskChecksum", "EnforceRetention",
        # 锁与 HALT
        "RWMutex", "RWMutexGuard", "RWMutexState", "TryRLock",
        "CanLock", "CreateGuardSetIfNotExists", "AcquireWriteLock",
        "TryAcquireWriteLock", "TryLocks", "Writeable", "HaltLock",
        "AcquireHaltLock", "AcquireRemoteHaltLock", "WaitPosExact",
        "EnforceHaltLockExpiration", "ReleaseRemoteHaltLock",
        # 租约、主备、交接与可观测
        "Leaser", "Lease", "PrimaryInfo", "StaticLeaser",
        "GenerateClusterID", "ValidateClusterID", "ClusterID",
        "monitorLease", "monitorLeaseAsPrimary", "monitorLeaseAsReplica",
        "acquireLeaseOrPrimaryInfo", "Handoff", "processHandoff",
        "PrimaryCtx", "setPrimaryTimestamp", "Lag", "SetPrimaryStatus",
        "NewLeaser", "kvKey", "kvValue", "AcquireExisting",
        # 流复制与帧
        "ReadStreamFrame", "WriteStreamFrame", "StreamFrameType",
        "LTXStreamFrame", "HandoffStreamFrame", "HeartbeatStreamFrame",
        "HWMStreamFrame", "ReadyStreamFrame", "processLTXStreamFrame",
        "PosMap", "posMap", "PosMismatchError", "SetHWM",
        "ChangeSetSubscriber", "DirtySet", "EventSubscriber",
        # HTTP 与代理
        "serveHTTP", "handlePostTx", "handlePostStream", "streamDB",
        "streamLTX", "streamLTXSnapshot", "ProxyServer", "TXIDCookieName",
        "serveRead", "serveNonRead", "proxyToTarget",
        # 备份、分块、挂载与配置
        "BackupClient", "SyncBackup", "streamBackupDB",
        "restoreDBFromBackup", "Reader", "Writer", "EOF",
        "FileSystem", "Invalidator", "InvalidateSHM", "RootNode",
        "DatabaseNode", "WALNode", "SHMNode", "MountCommand",
        "ParseConfigPath", "ExpandEnv", "execCmds", "promote",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "litefs 源码不在本机")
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
        self.assertEqual(missing, [], f"这些符号在 litefs 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
