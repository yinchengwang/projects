# -*- coding: utf-8 -*-
"""deepep 特性清单的门禁（骨架：先写用例，数据文件尚未存在时导入失败）。

与 test_aerospike_features.py 同构的通用判据：
- TestGranularity：特性数区间、pages 一致、分组下限、深页白名单
- TestFigurePlan：无 0 图、骨架合法、同页不重复、标题与理由、平均图数、骨架种类、字数公式
项目专属门禁（CORE / NoBleed / RealSymbols）在 Step 6 补齐。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema
import deepep_features as F


def _all():
    return [(g, f, c, figs) for g, items in F.GROUPS for f, c, figs in items]


class TestGranularity(unittest.TestCase):
    def test_特性数在区间内(self):
        """T0-微档目标 20–32 页（repo_scale 实测 8,944 行 / 56 文件）。"""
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
        t = F.totals()
        self.assertEqual(t["words"], t["deep"] * 6800 + t["std"] * 4500)


class TestCoreCoverage(unittest.TestCase):
    """MoE 专家并行通信库的核心机制必须在，缺一个就是漏了整块能力。"""

    CORE = [
        "MoE", "专家", "all-to-all", "dispatch", "combine", "EPBuffer",
        "通信", "缓冲", "同步", "NCCL", "Gin", "NVLink", "RDMA", "scaleup",
        "scaleout", "channel", "warp", "topk", "FP8", "TMA", "barrier",
        "QP", "对称", "barrier", "rank", "token", "EPHandle", "EventOverlap",
        "Bucket", "Engram", "PPBuffer", "lb_", "redundancy_mapping",
    ]

    def test_核心机制都被覆盖(self):
        text = " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())
        for kw in self.CORE:
            with self.subTest(kw=kw):
                self.assertIn(kw, text, f"缺 deepep 核心机制：{kw}")


class TestNoBleed(unittest.TestCase):
    """防串词表：前序 10 项目的专属词与 DeepSpeed/Megatron-LM 并行库词一律 FAIL。

    带语境才禁：ZeRO / tensor parallel / pipeline parallel 只有在宣称是本项目
    机制时才算串；裸出现训练策略名不误伤。这里 selective 检查出现位置附近的
    「本项目实现」信号，避免误禁通用词。
    """

    # 前序 10 项目专属词（faiss/hnswlib/sqlite-vec/sqlite-vector/leveldb/
    # lmdb/memcached/vectorchord/aerospike/postgres）。
    PRIOR_ONLY = [
        "faiss", "hnswlib", "sqlite-vec", "vec0", "IVF", "HNSW",
        "RaBitQ", "Panorama", "Cagra", "MinimaxHeap", "VisitedTable", "IndexHNSW",
        "SpaceInterface", "DELETE_MARK", "VisitedList", "LevelLogger", "mdb_page",
        "TurboQuant", "BFloat16", "qtype", "DiskANN", "xBestIndex", "sqlite-vss",
        "blob_reopen", "影子表", "LSM", "SSTable", "compaction", "MANIFEST",
        "VersionEdit", "bloom", "MemTable", "WriteBatch", "skiplist", "COW",
        "freelist", "MDB_cursor", "MDB_env", "slab class", "LRU crawler", "assoc",
        "CQ 队列", "item_alloc", "vchordg", "vchordrq", "rabitq varlena",
        "amrescan", "amgettuple", "as_partition", "fabric", "as_record", "XDR",
        "sprig", "pd_lower", "pd_upper", "HeapTuple", "pg_class", "XID",
        "VACUUM", "MVCC", "WAL", "TOAST",
    ]
    # DeepSpeed / Megatron-LM 并行库专属词：只有宣称 DeepEP 自己实现时才串。
    # 本项目的 PPBuffer 只是相邻 rank send/recv，不是 Megatron 的流水线并行调度；
    # 共享 communicator 也不等于 ZeRO 分片。
    PARALLEL_LIB_ONLY = [
        "ZeRO", "DeepSpeed", "Megatron", "tensor parallel",
        "tensor-parallel", "张量并行", "流水线并行",
    ]

    def _text(self):
        return " ".join(f + c + " ".join(t + w for _, t, w in figs)
                        for _, f, c, figs in _all())

    def test_没有前序十项目专属词(self):
        text = self._text()
        hit = [w for w in self.PRIOR_ONLY if w in text]
        self.assertEqual(hit, [], f"这些是前序项目专属词，抄错了：{hit}")

    def test_没有把并行库机制当成自己实现(self):
        """清单只在对照段描述 DeepSpeed/Megatron-LM，不得把它们的机制当成本项目。"""
        for g, f, c, figs in _all():
            body = f + c + " ".join(t + w for _, t, w in figs)
            for kw in self.PARALLEL_LIB_ONLY:
                if kw not in body:
                    continue
                # 允许对照语境：同段出现「不是 / 不等于 / 不涉及 / 只做」之一。
                self.assertTrue(any(ctx in body for ctx in ("不是", "不等于", "不涉及", "只做", "同域前序")),
                                f"{f}: 把并行库词 {kw} 当成 DeepEP 自己的机制")


class TestRealSymbols(unittest.TestCase):
    """清单与理由里引用的 DeepEP 符号必须真实存在于源码。

    一次扫完所有源码后缀，别每个符号都重扫。源码不在本机时跳过，
    CI / 无源码环境不红。
    """

    ROOT = r"D:\opensource-repos\ai-llm\deepep"
    EXTS = (".py", ".hpp", ".cuh", ".cpp", ".cu", ".h", ".c")

    SYMBOLS = [
        # Python 层 API 与对象
        "EPBuffer", "EPHandle", "BucketBuffer", "BucketSession", "EngramBuffer",
        "PPBuffer", "BufferAllocator", "BufferBase", "EventOverlap", "NCCLCommHandle",
        "get_nccl_comm_handle", "get_physical_domain_size", "get_logical_domain_size",
        "check_nccl_so", "init_jit", "get_theoretical_num_sms", "get_theoretical_num_qps",
        "lb_get_redundancy_mapping", "lb_prefetch_weights", "lb_reduce_grads",
        "deterministic_sort", "psum_num_recv_tokens_per_expert",
        "psum_num_recv_tokens_per_scaleup_rank", "num_unaligned_recv_tokens_per_expert",
        "recv_src_metadata", "dst_buffer_slot_idx", "token_metadata_at_forward",
        "channel_linked_list", "do_zero_padding", "use_fp8_dispatch", "allow_hybrid_mode",
        "allow_multiple_reduction", "prefer_overlap_with_compute", "num_allocated_qps",
        "sl_idx", "calculate_ep_buffer_size", "get_buffer_size_hint", "capture",
        "barrier", "get_comm_stream", "num_max_inflight_tensors", "num_max_tensor_bytes",
        "check_torch_deterministic", "check_nvlink_connections", "get_rdma_gbs",
        "get_nvlink_gbs", "topk_idx_t", "sf_pack_t", "nv_bfloat16",
        # CUDA 内核与布局
        "EPSignals", "EPWorkspaceLayout", "notify_reduction", "scaleup_rank_expert_count",
        "scaleout_rank_expert_count", "scaleout_channel_signaled_tail",
        "channel_scaleup_tail", "lb_chunk_idx_counter", "LBPrepareSignals",
        "TokenLayout", "BufferLayout", "kNumTMAAlignmentBytes", "kNumRDMAAlignmentBytes",
        "hybrid_dispatch_impl", "hybrid_combine_impl", "dispatch_impl",
        "kNumNotifyWarps", "kNumScaleoutWarps", "kNumForwardWarps",
        "gpu_barrier", "get_qp_mode", "NCCLGin", "ncclDevCommCreate",
        "ncclCommWindowRegister", "get_gin_min_stride", "kDispatchTag0",
        "kHybridDispatchTag0", "timeout_while", "encode_decode_positive",
        "deduplicate", "matching_lane_mask", "ptx::match", "BarrierSignals",
        # Bucket / Engram / PP / JIT
        "BucketWorkspace", "CopyEngineSignals", "SendRecvList", "SendRecvEntry",
        "kNumMaxSendRecvEntries", "kNumMaxBuckets", "comm_precision", "ring_send_recv",
        "send_recv", "reduce_scatter", "all_gather", "all_reduce",
        "accept_unregistered_src", "EngramIssueWarpLayout", "engram_fetch_impl",
        "pending_requests", "doorbell_threshold", "storage_windows",
        "get_storage_size_hint", "get_theoretical_config", "restrict_rd_atomic",
        "NCCL_WIN_STRIDE", "pp_send_impl", "get_pp_buffer_offset", "pp_tma_copy",
        "devCommRuntimeVersionSize", "EP_NUM_TOPK_IDX_BITS", "ncclTeamLsa",
        "ncclTeamWorld", "ncclGinOptFlagsAggregateRequests",
    ]

    @unittest.skipUnless(os.path.isdir(ROOT), "deepep 源码不在本机")
    def test_符号能在源码里找到(self):
        def corpus():
            parts = []
            for p in Path(self.ROOT).rglob("*"):
                if p.suffix not in self.EXTS:
                    continue
                try:
                    parts.append(p.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    pass
            return "\n".join(parts)

        body = corpus()
        self.assertGreater(len(body), 100_000, "扫到的源码太少，路径可能不对")
        missing = [s for s in self.SYMBOLS if s not in body]
        self.assertEqual(missing, [], f"这些符号在 deepep 源码里找不到：{missing}")


if __name__ == "__main__":
    unittest.main()
