---
project: tigerbeetle
feature: replica
title: VSR 副本状态机与法定人数提交
page_type: feature
schema_version: 1
refs:
  - path: src/vsr/replica.zig
    symbols: [Replica, ReplicaType, on_prepare, on_prepare_ok, on_commit, quorum_replication, transition_to_view_change_status]
  - path: src/vsr/clock.zig
    symbols: [Clock, Epoch, Marzullo, realtime_synchronized, tick]
---
## 一句话职责

`Replica` 把客户端请求变成全局有序、法定人数复制、可提交的状态机操作，并用 `Clock` 给每条 prepare 盖上集群时间戳。

## 机制是什么

TigerBeetle 的核心不是单机事务引擎，而是 **VSR（Viewstamped Replication）副本状态机**。`ReplicaType(StateMachine, MessageBus, Storage, AOF)` 是一个编译期工厂，返回的结构体里 `const Replica = @This();`（`src/vsr/replica.zig:144-155`），也就是说整台副本的行为都由这个 12459 行的巨型类型承载。

协议分两件事：**正常路径**上主节点把请求编成 `Message.Prepare`，备份用 `on_prepare` 接收、写入 WAL、回 `prepare_ok`；主节点在 `on_prepare_ok` 里数到法定人数就推进提交。**异常路径**上，超时触发 `transition_to_view_change_status`，进入 `view_change` 状态重新选主。源码把这两种状态显式编码进 `Status` 枚举（`normal` / `view_change` / `recovering` / `recovering_head`），日志前缀 `LogPrefix` 用 n/v/r/h 四个字符打印当前状态，主节点大写——**状态机自身就是可观测性入口**。

第三件事是**时间由共识驱动**。`clock.zig` 的模块注释原话是："we don't use time to drive consensus, we use consensus to drive time!"——只有主节点给 prepare 赋时间，状态机再用 `prepare_timestamp + object_index` 给批次里每个对象分配唯一 u64 纳秒时间戳。时间戳同时充当 LSM 的合成主键，天然带时间局部性。

## 怎么实现的

**法定人数判定。** `Prepare` 结构体持有 `ok_from_all_replicas: QuorumCounter`（`BitSetType(replicas_max)`）与 `ok_quorum_received: bool`。`on_prepare_ok` 先更新 `commit_mins[replica]` 和 `head_ops[replica]`，再用 `prepare_by_prepare_ok` 找回对应 prepare，然后 `const threshold = self.quorum_replication;`，调用 `count_message_and_receive_quorum_exactly_once(...)`，返回值恰好等于 threshold 才把 `prepare.ok_quorum_received = true` 并 `commit_pipeline()`。注释里强调「exactly once」：重复 `prepare_ok` 不会二次计数，这是提交正确性的关键。

**提交管线。** `CommitStage` 枚举依次是 `check_prepare → prefetch → stall → reply_setup → execute → checkpoint_durable → compact → checkpoint_data → checkpoint_superblock`；`stall` 的注释写明是「Primary delays committing as backpressure, to allow backups to catch up」——**复制延迟被显式建模成管线里的一个阶段**。`on_commit` 则负责备份侧推进 `commit_max`。

**备节点的转发决策。** `on_prepare` 的注释列出两个目标："replicate anything that remote replicas are likely missing" 与 "avoid a feedback loop of cascading needless replication"，因此用 `has_prepare`（header + body 都在）而不是 `has_header` 判断是否帮忙复制，避免「先收到 header 后收到 body」的竞态。若 `message.header.op > commit_min + 2 * pipeline_prepare_queue_max` 就打「lagging behind」告警。

**视图切换。** `transition_to_view_change_status(view_new_min)` 有一串 assert 保护不变量：`view_new_min >= log_view`、`> view`（recovering 例外）、`commit_max >= op -| pipeline_prepare_queue_max`。一个细节：若本副本正在 `syncing` 且是新主候选，则 `view_new = view_new_min + 1`，注释是「A syncing replica is not eligible to be primary」。进入新视图时把 pipeline 从 `queue` 转成 `cache`（`PipelineCache.init_from_queue`），并重置 `exit_view` / `join_view` 法定人数计数器——源码注释明确说这是为了「quorum intersection property essential for correctness」。

**时钟侧。** `Clock.learn(replica, m0, t1, m2)` 用 ping/pong 的单调时间戳估计偏移：`one_way_delay = (m2 - m0) / 2`，`clock_offset = t1 + one_way_delay - t2`；`estimate_asymmetric_delay` 按论文 Algorithm 1 修正单向延迟。`tick()` 每拍调 `synchronize()`，若 epoch 超过 `epoch_max` 就打 "no agreement on cluster time (partitioned or too many clock faults)" 并重置。`realtime_synchronized()` 用 `std.math.clamp` 把系统时间夹进集群区间，取不到就返回 `null`，主节点必须等待。
## 关键取舍

**源码事实：** `src/vsr/replica.zig`（12459 行）`const Replica = @This();` 位于 155 行，`ReplicaType` 工厂在 144 行。`on_prepare_ok`（2241 行）里的判定是 `const threshold = self.quorum_replication;` + `count_message_and_receive_quorum_exactly_once(&prepare.ok_from_all_replicas, message, threshold)`；`transition_to_view_change_status`（10197 行）有 `self.reset_quorum_exit_view()` / `self.reset_quorum_join_view()` 且注释写 "violate the quorum intersection property essential for correctness"；syncing 副本的视图跳变是 `view_new_min + 1`。`src/vsr/clock.zig` 的模块注释原话 "we don't use time to drive consensus, we use consensus to drive time!"，`learn()` 在 250 行，`tick()` 在 382 行。

**架构推论：** 「提交法定人数用 BitSet 去重」把「恰好一次计数」变成数据结构的不变量，而不是散落在分支里的判断。

**架构推论：** 「提交管线显式 stall 阶段」把背压变成可观测、可计时的状态，而不是隐式阻塞。

**架构推论：** 「syncing 节点不可当主」用 +1 跳视图换取「同步中的节点不携带陈旧日志进入新视图」的安全性。

**架构推论：** 「时钟区间 clamp 而非直接采信」让 NTP 断连时集群仍可用一致时间，代价是主节点可能阻塞等待同步。

而有一处主核明显更强：**主核 `engine/db/` 的 WAL 与复制状态是单节点内聚的**，`pg_stat_activity.wait_event_type` 可以直接观察等待事件、`pg_locks` 可以观察锁冲突；TigerBeetle 虽然用 trace 记录 `replica_prepare_ok_quorum`，但没有 SQL 级的可查询系统视图——「为什么这条提交还没完成」要靠日志前缀与 trace 推断，而不是查表。

对 agent 工程最直接的价值有五条。其一，**「法定人数计数要恰好一次」**：agent 多工具并行结果聚合也要按 id 去重。其二，**「背压是显式状态」**：agent 调度队列应把「等待下游」建成阶段而非 sleep。其三，**「接管者资格要显式排除」**：agent leader 选举中要排除正在恢复状态的节点。其四，**「时间由共识产生」**：agent 的事件序号应由协调者分配，而非各自本地时钟。其五，**「外部时间源要给区间而非点」**：agent 的超时判断要带误差界。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/replica.zig` | `Replica` / `ReplicaType` | 副本主体与编译期工厂（12459 行） |
| `src/vsr/replica.zig` | `on_prepare` / `on_prepare_ok` / `on_commit` | 复制协议的消息处理 |
| `src/vsr/replica.zig` | `quorum_replication` / `transition_to_view_change_status` | 法定人数阈值与视图切换 |
| `src/vsr/clock.zig` | `Clock` / `Epoch` / `Marzullo` | 集群时钟与区间同步 |
| `src/vsr/clock.zig` | `realtime_synchronized` / `tick` | 时间夹紧与周期同步 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [VSR 论文：Viewstamped Replication Revisited](https://pmg.csail.mit.edu/papers/vsr-revisited.pdf)
- [Three Clocks are Better than One（TigerBeetle 博客）](https://tigerbeetle.com/blog/2021-08-30-three-clocks-are-better-than-one)
- [PostgreSQL 监控：pg_stat_activity](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

**与 PostgreSQL 风格的 `engine/db/` 对照：** 主核是单节点内核，WAL 写入与提交由本地 `pager`/`wal` 协同，崩溃恢复靠本地重放；TigerBeetle 的 WAL 是**复制协议的一部分**——一条 prepare 必须先被 `quorum_replication` 个副本确认才能进入 `CommitStage.execute`。这直接对应 PG 的 `synchronous_commit` 与流复制 quorum，但 TigerBeetle 把它做进状态机骨架，而不是配置选项。主核用 `pg_stat_activity.wait_event_type` / `pg_locks` 暴露等待与锁，TigerBeetle 则靠 `LogPrefix` 的 n/v/r/h 字符与 trace 的 `replica_prepare_ok_quorum` 事件。

**对 agent 工程的启示：** 其一，**结果聚合要按 id 恰好一次计数**——多 agent 投票不能重复计票。其二，**背压要建模为阶段**——`stall` 是可观测状态，不是隐式 sleep。其三，**选举资格要显式排除恢复中节点**——`view_new_min + 1` 的跳变值得借鉴。其四，**分布式事件序号由协调者分配**——避免各 agent 本地时钟造成的因果倒置。其五，**外部时间源给区间而非点**——`realtime_synchronized` 的 clamp 让超时判断带误差界，agent 的调度超时同理。
