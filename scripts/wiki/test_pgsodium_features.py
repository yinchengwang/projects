# -*- coding: utf-8 -*-
"""pgsodium 特性清单的门禁。

与 test_aerospike_features.py 同构的通用判据 + pgsodium 专属检查：
- 通用判据：特性条数、无 0 图、骨架合法且同条不重复、理由写的是卡点不是画面
- 项目专属：必须覆盖 libsodium 绑定、服务器托管密钥、派生与 context、
  对称加密/AEAD、签名与哈希、随机数、TCE 安全标签与视图、事件触发器、ipcrypt
- 防串项目：postgres 内核专属词、leveldb/lmdb/memcached 与向量项目专属词
  都不许出现在清单里；pgsodium 是扩展，不是存储引擎，不实现 LSM / B+ 树
- 防虚构：清单与理由里引用的符号必须能在真实源码里搜到
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import pgsodium_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页；低于 20 是漏了整块密码学 API，高于 32 是在按函数切。"""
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


class TestPgsodiumCoreCoverage(unittest.TestCase):
    """密码学扩展核心机制必须在，缺一个就是漏了整块 API 族。"""

    CORE = [
        "key 管理", "加密", "解密", "签名", "哈希", "随机数", "context", "权限",
        "派生", "nonce", "secretbox", "AEAD", "box", "pwhash", "hmac", "密钥",
        "valid_key", "create_key", "masking", "事件触发器", "ipcrypt", "零化",
        "getkey", "key_id", "角色", "sodium", "associate", "字节",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                         for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 pgsodium 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词一律 FAIL。

    pgsodium 是 PostgreSQL 扩展，不实现内核页布局，也不是 LSM/B+ 树/缓存/向量索引。
    """

    # postgres 内核专属（扩展不是内核）
    POSTGRES_ONLY = [
        "pd_lower", "pd_upper", "HeapTuple", "pg_class", "WAL",
        "VACUUM", "MVCC", "TOAST", "B-tree", "XID", "pgpass",
    ]
    # leveldb 专属（单机 LSM 词），含 brief 追加的 WriteBatch
    LEVELDB_ONLY = [
        "LSM", "SSTable", "compaction", "MANIFEST", "VersionEdit",
        "bloom", "MemTable", "WriteBatch", "skiplist", "leveldb",
        "TableCache", "DBImpl", "InternalKey",
    ]
    # lmdb 专属（单机 B+ 树 / COW / mmap）
    LMDB_ONLY = [
        "COW", "mdb_page", "freelist", "mmap", "MDB_", "lmdb", "B+ 树",
    ]
    # memcached 专属（纯内存缓存）
    MEMCACHED_ONLY = [
        "slab class", "LRU crawler", "CAS token", "memcached",
        "slab", "LRU", "item_crawler",
    ]
    # 向量项目专属（faiss / hnswlib / sqlite-vec / vectorchord 等）
    VECTOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "vec0", "HNSW", "IVF",
        "DiskANN", "MinimaxHeap", "VisitedTable", "nprobe", "efSearch",
        "RaBitQ", "Panorama", "Cagra", "2Level", "SpaceInterface",
        "IndexHNSW", "pickle", "DELETE_MARK", "VisitedList", "LevelLogger",
        "vchordg", "vchordrq", "rabitq varlena", "amrescan", "amgettuple",
        "sqlite-vss", "blob_reopen", "影子表", "TurboQuant", "BFloat16",
        "qtype", "SIMD 全扫描",
    ]
    # 分布式 KV 项目专属（aerospike）
    AEROSPIKE_ONLY = ["as_partition", "fabric", "as_record", "XDR", "sprig"]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                         for _, f, c, figs in _all())

    def test_没有_postgres_内核专属词(self):
        hit = [w for w in self.POSTGRES_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是内核专属词，扩展清单抄错了：{hit}")

    def test_没有_leveldb_专属词(self):
        hit = [w for w in self.LEVELDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是单机 LSM 词，抄错了：{hit}")

    def test_没有_lmdb_专属词(self):
        hit = [w for w in self.LMDB_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是 B+ 树词，抄错了：{hit}")

    def test_没有_memcached_专属词(self):
        hit = [w for w in self.MEMCACHED_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是缓存词，抄错了：{hit}")

    def test_没有向量项目专属词(self):
        hit = [w for w in self.VECTOR_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是向量项目词，抄错了：{hit}")

    def test_没有_aerospike_专属词(self):
        hit = [w for w in self.AEROSPIKE_ONLY if w in self._text()]
        self.assertEqual(hit, [], f"这些是分布式 KV 词，抄错了：{hit}")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的符号必须真实存在于源码。

    一次扫完所有 .c/.h/.sql，别每个符号都重扫。源码不在本机时跳过，
    不让 CI 在无源码环境红掉。
    """

    ROOT = r"D:\opensource-repos\extension\pgsodium"

    # 核心函数/结构/常量/SQL 对象，均由 src/ 与 extension/ 真实源码验证过。
    SYMBOLS = [
        # 加载、取钥与内存卫生
        "_PG_init", "sodium_init", "pgsodium_object_relabel",
        "register_label_provider", "process_shared_preload_libraries_in_progress",
        "DefineCustomBoolVariable", "DefineCustomStringVariable", "getkey_script",
        "enable_event_trigger", "PG_GETKEY_EXEC", "pgsodium_secret_key",
        "sodium_malloc", "hex_decode", "sodium_memzero", "proc_exit",
        "_pgsodium_zalloc_bytea", "_pgsodium_zalloc_text", "context_cb_zero_buff",
        "MemoryContextRegisterResetCallback", "_pgsodium_cb", "SET_VARSIZE",
        "PGSODIUM_UCHARDATA", "PGSODIUM_UCHARDATA_ANY", "ERRORIF",
        "PG_FUNCTION_INFO_V1", "VARSIZE_ANY_EXHDR", "PG_GETARG_BYTEA_PP",
        # 托管密钥与派生
        "pgsodium.key", "pgsodium.key_status", "pgsodium.key_type",
        "pgsodium.create_key", "pgsodium.valid_key", "pgsodium.decrypted_key",
        "pg_extension_config_dump", "raw_key", "raw_key_nonce", "parent_key",
        "key_context", "associated_data", "pgsodium_derive", "pgsodium_derive_helper",
        "crypto_kdf_derive_from_key", "crypto_kdf_KEYBYTES", "pgsodium_crypto_kdf_keygen",
        # 对称加密与 AEAD
        "pgsodium_crypto_secretbox", "pgsodium_crypto_secretbox_open",
        "pgsodium_crypto_secretbox_by_id", "crypto_secretbox_easy",
        "crypto_secretbox_NONCEBYTES", "crypto_secretbox_MACBYTES",
        "pgsodium_crypto_aead_ietf_encrypt", "pgsodium_crypto_aead_ietf_decrypt",
        "crypto_aead_chacha20poly1305_ietf_encrypt",
        "crypto_aead_chacha20poly1305_IETF_ABYTES",
        "pgsodium_crypto_aead_det_encrypt", "crypto_aead_det_xchacha20_encrypt",
        "crypto_aead_det_xchacha20_decrypt", "s2v", "s2v_dbl256", "s2v_xor",
        "crypto_aead_det_xchacha20_ABYTES", "pgsodium_crypto_stream_xchacha20_xor_ic",
        "pgsodium_crypto_secretstream_xchacha20poly1305_keygen",
        # 哈希、认证与辅助
        "pgsodium_cmp", "pgsodium_sodium_bin2base64", "pgsodium_sodium_base642bin",
        "sodium_base64_ENCODED_LEN", "sodium_base64_VARIANT_URLSAFE_NO_PADDING",
        "pgsodium_crypto_auth", "pgsodium_crypto_auth_verify", "crypto_auth_KEYBYTES",
        "pgsodium_crypto_auth_hmacsha512", "pgsodium_crypto_auth_hmacsha256",
        "pgsodium_crypto_generichash", "crypto_generichash_KEYBYTES_MIN",
        "pgsodium_crypto_shorthash", "crypto_shorthash_KEYBYTES",
        "pgsodium_crypto_pwhash", "crypto_pwhash_STRBYTES",
        "crypto_pwhash_OPSLIMIT_MODERATE", "crypto_pwhash_MEMLIMIT_MODERATE",
        "crypto_pwhash_str_verify", "pgsodium_crypto_hash_sha256",
        "pgsodium_crypto_hash_sha512",
        # 公钥、签名与交换
        "pgsodium_crypto_box_keypair", "crypto_box_seal", "crypto_box_SEALBYTES",
        "crypto_box_easy", "pgsodium_crypto_sign_init", "pgsodium_crypto_sign_update",
        "pgsodium_crypto_sign_final_create", "crypto_sign_state",
        "PG_GETARG_BYTEA_P_COPY", "crypto_sign_update_agg",
        "pgsodium_crypto_sign_detached", "pgsodium_crypto_sign_verify_detached",
        "pgsodium_crypto_kx_client_session_keys", "pgsodium_crypto_kx_server_session_keys",
        "crypto_kx_SESSIONKEYBYTES", "pgsodium_crypto_signcrypt_sign_before",
        "pgsodium_crypto_signcrypt_sign_after", "crypto_signcrypt_tbsbr_sign_before",
        "crypto_signcrypt_tbsbr_STATEBYTES",
        # TCE 与 ipcrypt
        "pgsodium.masking_rule", "pgsodium.mask_columns", "pgsodium.decrypted_columns",
        "pgsodium.encrypted_columns", "pgsodium.create_mask_view", "pgsodium.mask_role",
        "pgsodium.has_mask", "pgsodium.update_masks", "pgsodium.trg_mask_update",
        "pgsodium_trg_mask_update", "pgsodium_masks", "pg_seclabel",
        "pgsodium_crypto_ipcrypt_ip2bin", "sodium_ip2bin", "crypto_ipcrypt_KEYBYTES",
        "pgsodium_crypto_ipcrypt_pfx_keygen", "pgsodium_crypto_ipcrypt_nd_tweakgen",
        "pgsodium_crypto_ipcrypt_ndx_encrypt",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "pgsodium 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in (".c", ".h", ".sql"):
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        self.assertGreaterEqual(len(self.SYMBOLS), 30, "符号表不足 30 个")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 pgsodium 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
