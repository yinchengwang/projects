# -*- coding: utf-8 -*-
"""tigerbeetle 机制清单（wiki 生产）。

盘点范围：`src/` 下 282 个 .zig 文件、约 17.56 万行
（`src/vsr/` 33.8k/28、`src/` 28.1k/33、`src/clients/` 27.6k/68、
`src/lsm/` 26.1k/40、`src/stdx/` 23.6k/46 为主要分区）。

TigerBeetle 是一个用 Zig 写的金融交易数据库：它把「一致性、持久化、
时间」三件事绑成一个闭环：

- **VSR 共识复制**是核心：`Replica` 用 `prepare`/`prepare_ok` 法定人数、
  `commit` 流水线与 view change 把客户端请求复制成全局有序的操作日志；
- **LSM 树存储**是状态机的持久化底座：`Forest` 把多个 `Groove`（每个
  Groove 自动为一族对象生成主键树 + 索引树）组织成共享 table 池，
  `Compaction` 以「拍（beat）」为单位确定性推进，K-way merge 用败者树；
- **时间由共识驱动**：`Clock` 用 Marzullo 算法聚合各副本时钟，
  主节点给每个 prepare 加盖集群时间戳，状态机把它当作 LSM 的合成主键。

第三个独有面是「确定性资源治理」：`FreeSet` 的 reserve/forfeit/acquire
三阶段把并发块的分配顺序固定下来，`ClientSessions` 用显式会话号 +
确定性淘汰保证所有副本的客户端表逐字节一致。

源码锚点：`tigerbeetle@0aeb306`（`.cache/repos/tigerbeetle`，
commit `0aeb306 Merge commit '181ee99db756c237f2ac5c4ddaeecc76b6ea8b57'`）。
"""

GROUP_ORDER = [
    "A-共识与复制",
    "B-LSM 存储结构",
    "C-索引与归并",
    "D-持久化与资源",
    "E-会话与时间",
]

MECHANISM_SPECS = [
    # ============ A-共识与复制 ============
    {
        "feature_group": "A-共识与复制",
        "feature": "replica",
        "title": "VSR 副本状态机与法定人数提交",
        "page_file": "a01-replica.md",
        "boundary": "负责 VSR 复制协议的主备切换、prepare_ok 法定人数与提交流水线，"
                    "以及为 prepare 加盖集群时间的时钟服务；"
                    "不负责磁盘块布局、不负责 LSM 索引。",
        "refs": [
            {"path": "src/vsr/replica.zig",
             "symbols": ["Replica", "ReplicaType", "on_prepare", "on_prepare_ok", "on_commit",
                         "quorum_replication", "transition_to_view_change_status"]},
            {"path": "src/vsr/clock.zig",
             "symbols": ["Clock", "Epoch", "Marzullo", "realtime_synchronized", "tick"]},
        ],
    },
    {
        "feature_group": "A-共识与复制",
        "feature": "journal",
        "title": "双环 WAL 日志与恢复",
        "page_file": "a02-journal.md",
        "boundary": "负责 prepare 的双环形 WAL 写入、冗余 header 与崩溃恢复；"
                    "不负责复制协议、不负责块分配。",
        "refs": [
            {"path": "src/vsr/journal.zig",
             "symbols": ["Journal", "JournalType", "Slot", "SlotRange", "recover",
                         "write_prepare_header", "Writing"]},
        ],
    },

    # ============ B-LSM 存储结构 ============
    {
        "feature_group": "B-LSM 存储结构",
        "feature": "forest",
        "title": "Forest 多棵树共享表池",
        "page_file": "b01-forest.md",
        "boundary": "负责把 Groove 的多棵 LSM 树注册为共享 table 池并编排 compaction；"
                    "不负责单棵树的索引布局、不负责磁盘 I/O。",
        "refs": [
            {"path": "src/lsm/forest.zig",
             "symbols": ["ForestType", "TreeInfo", "tree_info_for_id", "table_count_max"]},
        ],
    },
    {
        "feature_group": "B-LSM 存储结构",
        "feature": "compaction",
        "title": "按拍推进的确定性 Compaction",
        "page_file": "b02-compaction.md",
        "boundary": "负责 LSM 表在相邻层间的移动/归并、配额与非确定性计数器隔离；"
                    "不负责表在 Forest 的注册、不负责客户端协议。",
        "refs": [
            {"path": "src/lsm/compaction.zig",
             "symbols": ["ResourcePoolType", "CompactionType", "compaction_tables_input_max",
                         "compaction_block_count_beat_min"]},
        ],
    },

    # ============ C-索引与归并 ============
    {
        "feature_group": "C-索引与归并",
        "feature": "groove",
        "title": "Groove 自动生成对象树与索引树",
        "page_file": "c01-groove.md",
        "boundary": "负责为对象结构体自动生成主键树与二级索引树，并用时间戳编码 tombstone；"
                    "不负责跨树 compaction、不负责网络复制。",
        "refs": [
            {"path": "src/lsm/groove.zig",
             "symbols": ["GrooveType", "ObjectTreeHelperType", "UniqueKeyTreeType", "IndexTreeType"]},
        ],
    },
    {
        "feature_group": "C-索引与归并",
        "feature": "k-way-merge",
        "title": "败者树 K 路归并迭代器",
        "page_file": "c02-k-way-merge.md",
        "boundary": "负责 k 条有序流的归并与去重；"
                    "不负责流的来源（表/扫描）、不负责 compaction 调度。",
        "refs": [
            {"path": "src/lsm/k_way_merge.zig",
             "symbols": ["KWayMergeIteratorType", "TournamentTreeType", "Node", "sentinel_key"]},
        ],
    },

    # ============ D-持久化与资源 ============
    {
        "feature_group": "D-持久化与资源",
        "feature": "grid",
        "title": "Grid 块寻址与缓存层",
        "page_file": "d01-grid.md",
        "boundary": "负责按 u64 地址读写定长块、缓存策略与跨副本块修复；"
                    "不负责块的空闲管理、不负责复制状态机。",
        "refs": [
            {"path": "src/vsr/grid.zig",
             "symbols": ["GridType", "CachePolicy", "BlockPtr", "CheckpointTrailer"]},
        ],
    },
    {
        "feature_group": "D-持久化与资源",
        "feature": "free-set",
        "title": "FreeSet 确定性空闲块管理",
        "page_file": "d02-free-set.md",
        "boundary": "负责磁盘块的 reserve/acquire/forfeit/release 生命周期与跨 checkpoint 回收；"
                    "不负责块的读写 I/O、不负责 LSM 表布局。",
        "refs": [
            {"path": "src/vsr/free_set.zig",
             "symbols": ["FreeSet", "Reservation", "reserve", "forfeit", "acquire", "release",
                         "shard_bits"]},
        ],
    },

    # ============ E-会话与时间 ============
    {
        "feature_group": "E-会话与时间",
        "feature": "client-sessions",
        "title": "ClientSessions 显式会话与确定性淘汰",
        "page_file": "e01-client-sessions.md",
        "boundary": "负责跨副本一致的客户端会话表与回复槽位；"
                    "不负责回复正文存储、不负责共识消息收发。",
        "refs": [
            {"path": "src/vsr/client_sessions.zig",
             "symbols": ["ClientSessions", "ReplySlot", "Entry", "evictee", "encode", "decode"]},
        ],
    },
    {
        "feature_group": "E-会话与时间",
        "feature": "auditor",
        "title": "AccountingAuditor 状态机对账与到期",
        "page_file": "e02-auditor.md",
        "boundary": "负责从请求/回复重建期望状态并校验转账结果与 pending transfer 到期；"
                    "不负责生产环境状态机、不负责复制协议。",
        "refs": [
            {"path": "src/state_machine/auditor.zig",
             "symbols": ["AccountingAuditor", "PendingTransfer", "PendingExpiry",
                         "expire_pending_transfers"]},
            {"path": "src/state_machine.zig",
             "symbols": ["StateMachineType", "execute_create", "post_or_void_pending_transfer",
                         "execute_pulse"]},
        ],
    },
]
