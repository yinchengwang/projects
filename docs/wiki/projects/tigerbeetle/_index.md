---
project: tigerbeetle
page_type: overview
display_name: TigerBeetle
repo: https://github.com/tigerbeetle/tigerbeetle
license: Apache-2.0
language: Zig
stars: 17505
stars_as_of: 2026-11-29
refs:
  - path: src/vsr/replica.zig
    symbols: [Replica, ReplicaType, on_prepare_ok, transition_to_view_change_status]
  - path: src/vsr/clock.zig
    symbols: [Clock, Marzullo, realtime_synchronized]
  - path: src/lsm/forest.zig
    symbols: [ForestType, TreeInfo]
  - path: src/lsm/compaction.zig
    symbols: [ResourcePoolType, CompactionType]
  - path: src/vsr/free_set.zig
    symbols: [FreeSet, Reservation]
---
## 一句话职责

用 Zig 写的金融交易数据库：把 VSR 共识复制、LSM 持久化、集群时钟与确定性资源管理绑成一个闭环。

## 机制是什么

**TigerBeetle 的价值在于「把一致性、时间、存储三件事绑成一个闭环」。** 与一般「数据库 + 复制层」的分层不同，它从协议到磁盘是一条贯穿的设计：

- **`src/vsr/`（共识与复制）**：`Replica` 用 prepare/prepare_ok 法定人数、commit 流水线与 view change 把请求复制成全局有序日志；`Journal` 的双环 WAL 是复制协议的一部分；`Clock` 的原话是「we don't use time to drive consensus, we use consensus to drive time!」——**时间由共识产生**。
- **`src/lsm/`（存储引擎）**：`Forest` 把多个 `Groove` 自动生成的 LSM 树注册成共享 table 池，`Compaction` 按拍推进，`KWayMergeIteratorType` 用败者树归并。
- **`src/vsr/grid.zig` + `src/vsr/free_set.zig`（持久化底座）**：Grid 按 u64 地址访问定长块并做 16 路组相联缓存；FreeSet 用 reserve → acquire → forfeit 三阶段把并发分配确定化。
- **`src/vsr/client_sessions.zig` + `src/state_machine/auditor.zig`（会话与校验）**：客户端会话显式注册、确定性淘汰；审计器作为影子状态机复算账本。

**第三个独有面是「确定性资源治理」。** `compaction.zig` 把物理 I/O 计数器（`counters`，明确标注 not fully deterministic）与逻辑配额（`quotas`，must be deterministic）严格分离；`free_set.zig` 的 reservation session 号防止陈旧句柄；`client_sessions.zig` 的 `evictee()` 不依赖 HashMap 容量或迭代顺序。**「所有副本逐字节一致」是贯穿全仓的纪律，而不是某一层的特性**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 共识与复制（2 篇）**、**B LSM 存储结构（2 篇）**、**C 索引与归并（2 篇）**、**D 持久化与资源（2 篇）**、**E 会话与时间（2 篇）**。

**A 组讲「共识复制」。** 副本页讲 `ReplicaType` 工厂、`on_prepare_ok` 里 `count_message_and_receive_quorum_exactly_once` 的恰好一次计数、`stall` 背压阶段、`transition_to_view_change_status` 的 quorum intersection 断言，以及 `Clock.learn()` 的 ping/pong 偏移估计。日志页讲 header/prepares 双环、`SlotRange` 的回绕区间、reserved header 写 slot index 的错位检测、修复 I/O 与提交 I/O 的预算隔离。

**B 组讲「LSM 结构」。** Forest 页讲编译期 `TreeInfo` 注册表、tree id 连续无空洞断言、`table_count_max = 单树上界`、manifest 恢复双策略交叉验证。Compaction 页讲六步归并算法、`compaction_tables_input_max = 1 + growth_factor`、每拍最小块预算、`counters` 与 `quotas` 的确定性分离。

**C 组讲「索引与归并」。** Groove 页讲从结构体字段自动生成 ObjectTree/UniqueKeyTree/IndexTree、tombstone 用 timestamp 最高位编码、`IndexType` 归一化到 u64/u128。K-way merge 页讲 Knuth 败者树、Eytzinger 扁平布局、同 key 用 id 打破平局、`beats()` 在降序要显式处理哨兵。

**D 组讲「持久化与资源」。** Grid 页讲扇区对齐 BlockPtr、三档 CachePolicy、缓存 indirect + stash 引用计数、读失败的本地/全局双回调。FreeSet 页讲 reserve/acquire/forfeit 生命周期、session 自增防陈旧、`shard_bits = 4096` 的分层 bitset 索引、释放延迟一个 checkpoint。

**E 组讲「会话与时间」。** ClientSessions 页讲 VRR 论文两个 bug 的规避、显式会话注册、单 block 编码、`evictee()` 按最小 commit 淘汰且不依赖 HashMap 细节。Auditor 页讲影子状态机、`EnumSet` 期望结果集合、`expire_pending_transfers` 的对称扣减与 `pulse_expiries_max` 限额。

**盘点范围**：`src/` 下 282 个 `.zig` 文件、约 17.56 万行（*`src/vsr/` 33.8k/28、`src/` 28.1k/33、`src/clients/` 27.6k/68、`src/lsm/` 26.1k/40、`src/stdx/` 23.6k/46*）。源码锚点 `tigerbeetle@0aeb306`。

## 关键取舍

**TigerBeetle 最重要的取舍是「共识驱动一切」。** 时间不是输入而是输出——主节点给 prepare 加盖集群时间戳，状态机用它当 LSM 合成主键；compaction 的进度用确定性配额而非物理 I/O 计数；空闲块分配用三阶段预留固定顺序。**一致性优先于灵活性**。

**第二个取舍是「编译期生成 vs 在线可变」。** `ForestType` / `GrooveType` / `ReplicaType` 都是编译期工厂，树集合、索引定义、副本行为在启动时固化，换来零运行时元数据开销，代价是新增索引要改代码重编译。

**第三个取舍是「检查点边界即安全边界」。** `FreeSet.release()` 的注释明确：释放的块要等下一个 checkpoint durable 才真正回收，因为崩溃恢复仍可能需要它；`Grid` 的读写请求都携带 `checkpoint_id`。**用空间/时间放大换崩溃安全**。

**第四个取舍是「诊断细分不进逻辑」。** `Grid.ReadBlockResult` 把块失效分成 checksum/command/padding 等六种原因，但注释说「only use this info for logging, not logic」——修复决策保持单一路径。

**与主核（多模态数据库内核）的关系**：**两者在 WAL、索引、可见性、会话、资源治理五个问题上给出同构但方向相反的答案**。**主核 `engine/db/` 是单节点的 PostgreSQL 风格内核：WAL 是本地重做日志、B-tree 就地更新、MVCC 用 xmin/xmax、buffer pool 管页、pg_settings/pg_stat_activity 可观测**；**TigerBeetle 把 WAL 变成复制介质、用 LSM + snapshot 区间替代 B-tree 就地更新、用集群时间戳替代本地 xid、用 reserve/forfeit 管块、缺少 SQL 级系统视图**。差距很明显：**「系统当前处于什么状态、为什么这样、跑了什么」在主核可以用 `pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE` 查出来，TigerBeetle 要靠源码 assert、日志前缀与 trace 推断**。

**与 AI 工程的关系**：**十篇机制的 agent 启示可收敛为五条**。**「先定序再并发」**——reserve/forfeit 与 prepare_ok 去重；**「影子实现交叉验证」**——Auditor 的 EnumSet 比对；**「背压与预算显式化」**——stall 阶段与修复 I/O 限额；**「时间戳语义全栈一致」**——从时钟到存储主键到到期；**「诊断与决策分离」**——错误分类只进日志。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/replica.zig` | `Replica` / `on_prepare_ok` | VSR 法定人数提交（12459 行） |
| `src/vsr/journal.zig` | `Journal` / `SlotRange` | 双环 WAL 与恢复 |
| `src/lsm/forest.zig` | `ForestType` / `TreeInfo` | 共享表池注册 |
| `src/lsm/compaction.zig` | `ResourcePoolType` / `CompactionType` | 按拍确定性归并 |
| `src/lsm/groove.zig` | `GrooveType` | 自动生成树族 |
| `src/lsm/k_way_merge.zig` | `KWayMergeIteratorType` | 败者树归并 |
| `src/vsr/grid.zig` | `GridType` / `CachePolicy` | 块寻址与缓存 |
| `src/vsr/free_set.zig` | `FreeSet` / `Reservation` | 确定性空闲块管理 |
| `src/vsr/client_sessions.zig` | `ClientSessions` | 会话与确定性淘汰 |
| `src/state_machine/auditor.zig` | `AccountingAuditor` | 影子账本校验 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 官方文档](https://tigerbeetle.com/docs/)
- [VSR 论文：Viewstamped Replication Revisited](https://pmg.csail.mit.edu/papers/vsr-revisited.pdf)
- [Knuth 败者树（Tournament tree）](https://en.wikipedia.org/wiki/Tournament_tree)
- [PostgreSQL 文档：系统目录与监控](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

TigerBeetle 与主核 `engine/db/` 在五个核心问题上给出**方向相反**的答案，这五个对照恰好是本组 10 篇机制页的骨架。

**其一，WAL 的角色。** 主核的 WAL 是单节点重做日志，`synchronous_commit` 只控制本地刷盘；TigerBeetle 的 `Journal` 双环是**复制介质**——prepare 先落 WAL 才能回 `prepare_ok`，法定人数确认后才 execute。对应主核的 `pg_stat_activity.wait_event_type = 'WAL'` 只能看等待，TigerBeetle 则把复制状态编码进 `LogPrefix` 的 n/v/r/h。

**其二，索引结构。** 主核的 B-tree 通过 `VACUUM` 就地回收死元组，`pg_index.indisvalid` 可查构建状态；TigerBeetle 用 **LSM + snapshot 区间**：`Forest` 管理表池，`Compaction` 按拍把表从 level A 归并到 B，`snapshot_min/snapshot_max` 控制可见性，没有在线 DDL。

**其三，时间来源。** 主核用本地 xid / `clock_timestamp()`；TigerBeetle 用 `Clock` + Marzullo 从多数派时钟导出区间，主节点给 prepare 加盖时间戳，再用 `timestamp + object_index` 当 LSM 主键——**共识驱动时间，时间驱动存储顺序**。

**其四，会话与可见性。** 主核用 MVCC `xmin/xmax` 与 `pg_locks` 做并发控制；TigerBeetle 的 `ClientSessions` 把会话号放进复制日志、`evictee()` 按 commit 确定性淘汰，审计器用 EnumSet 离线比对回复。

**其五，资源治理与可观测性。** 主核有 buffer pool + `pg_buffercache`、`pg_settings.source`、`EXPLAIN ANALYZE`；TigerBeetle 用 `Grid` 的组相联缓存 + `CachePolicy`、`FreeSet` 的三阶段预留，但**缺少 SQL 级系统视图**——这处成熟度差距最值得警惕。

**对 agent 工程，十条启示可收敛为五条。** 其一，**「先定序再并发」**：多 agent 抢资源先预定顺序，投票按 id 去重。其二，**「影子实现交叉验证」**：关键输出用独立路径复算，期望结果用集合而非单值。其三，**「背压与预算显式化」**：等待下游是显式阶段，修复任务要限流。其四，**「时间戳语义全栈一致」**：从感知、存储到校验用同一个序号语义。其五，**「诊断与决策分离」**：错误细分只进日志，修复决策保持单一路径。
