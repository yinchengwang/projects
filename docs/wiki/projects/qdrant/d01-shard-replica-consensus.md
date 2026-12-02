---
project: qdrant
feature: shard-replica-consensus
title: Shard 路由、副本状态与 Raft 共识
page_type: feature
schema_version: 1
refs:
  - path: lib/collection/src/hash_ring.rs
    symbols: [HashRingRouter, HASH_RING_SHARD_SCALE, start_resharding]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaSetState, ReplicaState]
  - path: src/consensus.rs
    symbols: [RaftMessageBroker]
---
## 一句话职责

把点按稳定哈希路由到 shard，用副本状态机管理每个 shard 的多副本，再用 Raft 把所有元数据变更排成全局一致的顺序。

## 机制是什么

qdrant 的分布式有三层：

**路由层**（`hash_ring.rs`，390 行）：`HashRingRouter` 枚举只有两个值——`Single(HashRing)` 与 `Resharding { old, new }`。`HASH_RING_SHARD_SCALE = 100` 是虚拟节点数（`HashRing::fair(100)`）。扩容/缩容时 `start_resharding(shard, direction)` 把单环克隆成 old/new 双环：扩容（`Up`）从 old 删除、往 new 添加；缩容（`Down`）反过来，并断言 `new.len() > 1`（「cannot remove last shard from hash ring」）。`commit_resharding` 把 new 提升为 Single，`abort_resharding` 回滚。注释明确定义不变式：resharding 期间点可能在两个 shard 中。

**副本层**（`replica_set_state.rs`，317 行）：`ReplicaSetState { is_local, this_peer_id, peers: HashMap<PeerId, ReplicaState> }`。`ReplicaState` 枚举有十种状态：`Active` / `Dead` / `Partial`（正在从其它副本接收数据）/ `Initializing` / `Listener`（只接收写、不参与搜索）/ `PartialSnapshot`（1.9 后弃用）/ `Recovery` / `Resharding` / `ReshardingScaleDown` / `ActiveRead`（对读 Active、对写 Partial）/ `ManualRecovery`。`MANUAL_RECOVERY_SHARD_STATE_VERSION = 1.16.4-dev` 用静态版本门槛控制兼容性。

**共识层**（`src/consensus.rs`，1816 行）：`Consensus` 线程持有 `Node`（raft crate 的节点）、`RaftMessageBroker`、有界消息队列 `mpsc::channel(max_message_queue_size)`。docstring 说它「Manages proposed changes to consensus state, ensures that everything is ordered properly」。消息分 `FromClient` 与 `FromPeer(Box<RaftMessage>)` 两类。

## 怎么实现的

**`ShardReplicaSet`**（`replica_set/mod.rs`，1733 行）是副本层的执行者，docstring 精确描述行为：「Handles operations so that the state is consistent across all the replicas of the shard. Prefers local shard for read-only operations. Perform updates on all replicas and report error if there is at least one failure.」——读优先本地，写广播到所有副本且任一失败即报错。`local: RwLock<Option<Shard>>` 用抽象 `Shard` 类型以便复制期间换成 Proxy；`replica_state: Arc<SaveOnDisk<ReplicaSetState>>` 自动持久化到 `replica_state.json`。`locally_disabled_peers` 是「本地标记死亡但尚未提交到共识」的 peer 列表，每轮共识检查并提交——这是故障检测的本地视图与全局视图之间的缓冲。

**`RaftMessageBroker::send`** 把消息按 peer 分发到各自的 `RaftMessageSender`。后者有两个队列：普通消息的 `messages`（mpsc）与心跳的 `heartbeat`（tokio watch，**只保留最后一个值**）。`exec()` 用 `tokio::select! { biased; ... }` 优先消费普通消息，只有普通队列空了才发心跳。注释用一张四消息表解释：消息 3（心跳）会让消息 2（心跳）过时，watch 通道天然只留最新值，因此跳过旧心跳是安全的。

**乱序保护**：因为 biased select + watch 覆盖，取出顺序可能是 `1, 4, 3`。代码用显式序号解决：`if prev_index <= index { send(...); prev_index = index; }`——只发送序号不小于上一条的消息，丢弃乱序的旧消息。这是「用单调序号换乱序容忍」的经典模式。

**有界 channel 做背压**：`max_message_queue_size` 在 `Consensus::run` 里创建，注释说明 channel 在 `Consensus` 之外创建，使它在共识线程重启时幸存——「messages accumulated while consensus is down are drained once it is rebuilt」。共识线程失败会用 backoff 重启（首次启动失败则 fail-fast）。

## 关键取舍

**源码事实：** `lib/collection/src/hash_ring.rs`（390 行）中 `HASH_RING_SHARD_SCALE = 100`，`start_resharding` 的 `Down` 分支断言「cannot remove last shard from hash ring」；注释定义 resharding 期间「points may be in either or both shards」。replica_set_state.rs（317 行）的 `ReplicaState` 有十个变体，`ActiveRead` 的注释是「Active for readers, Partial for writers」。src/consensus.rs（1816 行）的 `RaftMessageSender::exec` 用 `tokio::select! { biased; ... }` + `prev_index <= index` 过滤乱序消息，注释详述 watch 通道「only retains the last sent value」。

**架构推论：** 「old/new 双环 + 提交/回滚」是**扩容期间的不可变视图切换**：读写路径看到的是一致的环，而不是逐步修改的环——与数据库 online schema change 的双版本思路同构。

**架构推论：** 「十种副本状态」说明**副本生命周期不是一个布尔位**：Listener/ActiveRead/ManualRecovery 各自表达「可读不可写」「可写不可读」等细粒度能力，避免用一个状态塞不下语义。

**架构推论：** 「本地死亡标记先于共识提交」是**故障检测的可用性与一致性折中**：本地立即停止访问可疑 peer，但全局状态变更仍走共识串行化。

**架构推论：** 「watch 通道丢旧心跳 + 序号过滤」是**消息压缩 + 乱序容忍**的组合：心跳天然可丢，普通消息靠序号保序。

**而有一处主核明显更强：「锁与等待事件要能被查询」。** PG 有 `pg_locks`、`pg_stat_activity.wait_event_type`，能实时看到谁持锁、在等什么；qdrant 的 `write_ordering_lock` / `snapshot_recovery_lock` 是内部 `Mutex`，没有对外的锁视图——**「当前谁在等什么」在主核里可查，在 qdrant 里只能靠日志推断。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/collection/src/hash_ring.rs` | `HashRingRouter` / `HASH_RING_SHARD_SCALE` | 单环/双环路由（390 行） |
| `lib/collection/src/hash_ring.rs` | `start_resharding` | 扩容/缩容环切换 |
| `lib/collection/src/shards/replica_set/replica_set_state.rs` | `ReplicaSetState` / `ReplicaState` | 十种副本状态 |
| `lib/collection/src/shards/replica_set/mod.rs` | `ShardReplicaSet` | 副本读写协调（1733 行） |
| `src/consensus.rs` | `Consensus` / `RaftMessageBroker` | Raft 线程与消息分发 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：分布式](https://qdrant.tech/documentation/guides/distributed_deployment/)
- [Raft 论文（USENIX ATC）](https://raft.github.io/raft.pdf)

## 与主核 / AI 的关系

分布式分片与共识对应主核的**并行查询与事务协调**层。

**一致性哈希环**对应 PG 的 `pg_dist_shard`（Citus）或分区表的 hash partition：按 key 把数据分散到多个物理节点，`HASH_RING_SHARD_SCALE = 100` 的虚拟节点对应一致性哈希的 vnodes。

**old/new 双环 resharding**对应 PG 的 `ALTER TABLE ... ATTACH PARTITION` 与在线重定义：新旧布局并存，切换原子完成。

**`ReplicaState` 枚举**对应 PG 流复制的 `pg_stat_replication.state`（`streaming` / `catchup` / `backup` / `sync`）：副本状态机是分布式数据库通用抽象。

**Raft 有界队列与背压**对应 PG 的 WAL sender 队列与 `max_wal_senders` / `wal_keep_size`：元数据变更要排队且不能无限堆积。

**「锁视图缺失」的差距**对应 PG 的 `pg_locks` / `pg_stat_activity.wait_event_type`——**「谁在等什么」的主核可观测性是 qdrant 的短板。**

对 agent 工程最直接的价值有五条。其一，**「一致性哈希 + 虚拟节点」**——agent 的分布式任务分片用稳定哈希减少迁移量。其二，**「双视图切换」**——agent 的扩容/配置变更用不可变视图 + 原子切换。其三，**「状态要细分到能力」**——agent 的 worker 状态区分可读/可写，别用单一布尔。其四，**「消息按序号去重保序」**——agent 的异步消息系统要防乱序。其五，**「锁与等待要可观测」**——agent 的并发瓶颈要能查询。
