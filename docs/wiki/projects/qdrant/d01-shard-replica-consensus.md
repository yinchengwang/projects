---
project: qdrant
feature: shard-replica-consensus
title: Shard 路由、副本状态与 Raft 共识
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/hash_ring.rs
    symbols: [HashRingRouter, HASH_RING_SHARD_SCALE, start_resharding]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaSetState, ReplicaState]
  - path: src/consensus.rs
    symbols: [RaftMessageBroker]
---

<figure class="wiki-viz" data-viz="qdrant-d01-shard-replica-consensus" data-kind="flow-chart" data-title="Qdrant Shard 路由、副本状态与 Raft 共识：三层分布式的协调"></figure>

## 一句话职责

把点按稳定哈希路由到 shard，用副本状态机管理每个 shard 的多副本，再用 Raft 把所有元数据变更排成全局一致的顺序。

## 机制是什么

qdrant 的分布式有三层：

**路由层**（`hash_ring.rs`，390 行）：`HashRingRouter` 枚举只有两个值——`Single(HashRing)` 与 `Resharding { old, new }`。`HASH_RING_SHARD_SCALE = 100` 是虚拟节点数（`HashRing::fair(100)`）。扩容/缩容时 `start_resharding(shard, direction)` 把单环克隆成 old/new 双环：扩容（`Up`）从 old 删除、往 new 添加；缩容（`Down`）反过来，并断言 `new.len() > 1`（「cannot remove last shard from hash ring」）。`commit_resharding` 把 new 提升为 Single，`abort_resharding` 回滚。注释明确定义不变式：resharding 期间点可能在两个 shard 中。

**副本层**（`replica_set_state.rs`，317 行）：`ReplicaSetState { is_local, this_peer_id, peers: HashMap<PeerId, ReplicaState> }`。`ReplicaState` 枚举有十种状态：`Active` / `Dead` / `Partial`（正在从其它副本接收数据）/ `Initializing` / `Listener`（只接收写、不参与搜索）/ `PartialSnapshot`（1.9 后弃用）/ `Recovery` / `Resharding` / `ReshardingScaleDown` / `ActiveRead`（对读 Active、对写 Partial）/ `ManualRecovery`。`MANUAL_RECOVERY_SHARD_STATE_VERSION = 1.16.4-dev` 用静态版本门槛控制兼容性。

**共识层**（`src/consensus.rs`，1816 行）：`Consensus` 线程持有 `Node`（raft crate 的节点）、`RaftMessageBroker`、有界消息队列 `mpsc::channel(max_message_queue_size)`。docstring 说它「Manages proposed changes to consensus state, ensures that everything is ordered properly」。消息分 `FromClient` 与 `FromPeer(Box<RaftMessage>)` 两类。

### 为什么用虚拟节点

HASH_RING_SHARD_SCALE 设 100：一个 shard 带 100 个虚拟节点 —— 分布更均匀。

### 为什么要有全局共识

所有元数据变更要排成一致顺序 —— 否则各节点看到不同的集合状态。

### 为什么单个 shard 要副本

副本提供冗余与读扩展 —— 读优先本地。

### 为什么用 RwLock

读多写少 —— 读并发。

### 为什么用虚拟节点而不是直接哈希

虚拟节点让分布更均匀 —— 增删 shard 时迁移更少。

### 为什么写入要等所有副本

读可能走到任意副本 —— 写必须一致。

### 为什么不能只靠本地状态

多节点看到的必须一致 —— 全局顺序由共识保证。

## 怎么实现的

**`ShardReplicaSet`**（`replica_set/mod.rs`，1733 行）是副本层的执行者，docstring 精确描述行为：「Handles operations so that the state is consistent across all the replicas of the shard. Prefers local shard for read-only operations. Perform updates on all replicas and report error if there is at least one failure.」——读优先本地，写广播到所有副本且任一失败即报错。`local: RwLock<Option<Shard>>` 用抽象 `Shard` 类型以便复制期间换成 Proxy；`replica_state: Arc<SaveOnDisk<ReplicaSetState>>` 自动持久化到 `replica_state.json`。`locally_disabled_peers` 是「本地标记死亡但尚未提交到共识」的 peer 列表，每轮共识检查并提交——这是故障检测的本地视图与全局视图之间的缓冲。

**`RaftMessageBroker::send`** 把消息按 peer 分发到各自的 `RaftMessageSender`。后者有两个队列：普通消息的 `messages`（mpsc）与心跳的 `heartbeat`（tokio watch，**只保留最后一个值**）。`exec()` 用 `tokio::select! { biased; ... }` 优先消费普通消息，只有普通队列空了才发心跳。注释用一张四消息表解释：消息 3（心跳）会让消息 2（心跳）过时，watch 通道天然只留最新值，因此跳过旧心跳是安全的。

**乱序保护**：因为 biased select + watch 覆盖，取出顺序可能是 `1, 4, 3`。代码用显式序号解决：`if prev_index <= index { send(...); prev_index = index; }`——只发送序号不小于上一条的消息，丢弃乱序的旧消息。这是「用单调序号换乱序容忍」的经典模式。

**有界 channel 做背压**：`max_message_queue_size` 在 `Consensus::run` 里创建，注释说明 channel 在 `Consensus` 之外创建，使它在共识线程重启时幸存——「messages accumulated while consensus is down are drained once it is rebuilt」。共识线程失败会用 backoff 重启（首次启动失败则 fail-fast）。

### 为什么队列创建在 Consensus 外

共识线程会重启 —— 队列存活才能不丢积压的客户端消息。

### 为什么用 Arc

replica_state 被多线程共享 —— Arc 引用计数。

### 为什么用 select 而不是两个任务

一个任务里选一个源 —— 顺序可控。

### 为什么用静态常量

版本门槛是版本相关的代码 —— 不可变。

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

## 先讲个场景

### 场景一：点按哈希路由到 shard

HashRingRouter 只有 Single 与 Resharding 两种状态 —— 扩容或缩容时变成 old/new 双环。

### 场景二：读本地、写广播

ShardReplicaSet：读优先本地，写广播到所有副本且任一失败即报错。

### 场景三：共识排顺序

Consensus 线程「Manages proposed changes to consensus state, ensures that everything is ordered properly」。

### 场景四：心跳只留最新

heartbeat 是 tokio watch 通道，只保留最后一个值 —— 旧心跳被覆盖就跳过。

### 场景五：ActiveRead 的双面

对读是 Active、对写是 Partial —— 一个状态两种视角。

### 场景六：Listener 只收写

Listener 只接收写、不参与搜索 —— 给追赶的副本用。

### 场景七：Raft 管元数据

点数据的分片与路由在共识之外，但集合、分片、副本状态的元数据变更走 Raft。

### 场景八：节点死了要标记

Dead 状态 —— 本地先记在 locally_disabled_peers 里，提交共识后全局一致。

### 场景九：三层不是并列的

路由决定去哪、副本决定谁存、共识决定谁先改 —— 三层各有其职。

### 场景十：为什么用哈希环

点按 ID 哈希落进虚拟节点 —— 扩容时只有部分点迁移，而不是全部。

## 数据结构长什么样

### HashRingRouter

枚举两个值：Single(HashRing) 与 Resharding { old, new }；HASH_RING_SHARD_SCALE = 100（虚拟节点数，HashRing::fair(100)）。

### ReplicaSetState 与 ReplicaState

ReplicaSetState { is_local, this_peer_id, peers: HashMap<PeerId, ReplicaState> }；ReplicaState 十种：Active、Dead、Partial、Initializing、Listener、PartialSnapshot（1.9 后弃用）、Recovery、Resharding、ReshardingScaleDown、ActiveRead（对读 Active、对写 Partial）、ManualRecovery。

### Consensus 的组成

Node（raft crate 的节点）、RaftMessageBroker、有界 mpsc::channel(max_message_queue_size)；消息分 FromClient 与 FromPeer(Box<RaftMessage>)。

### ShardReplicaSet 的字段

local: RwLock<Option<Shard>>（抽象 Shard，便于复制期间换成 Proxy）、replica_state: Arc<SaveOnDisk<ReplicaSetState>>、locally_disabled_peers。

### 版本门槛常量

MANUAL_RECOVERY_SHARD_STATE_VERSION = 1.16.4-dev —— 用静态版本门槛控制兼容性。

### 三层分布式的分工

路由层（hash_ring.rs 390 行）、副本层（replica_set_state.rs 317 行）、共识层（consensus.rs 1816 行）—— 各自负责一层。

### ShardReplicaSet 的行数

replica_set/mod.rs 1733 行 —— 副本层的执行者。

### SaveOnDisk 的自动持久化

replica_state 用 Arc<SaveOnDisk<ReplicaSetState>> —— 自动持久化。

### 为什么用 RwLock<Option<Shard>>

读多写少 —— RwLock 合适；Option 让段可以先空。

### 为什么用抽象 Shard

复制期间要能换成 Proxy —— 用 trait 对象。

### 十种副本状态清单

Active、Dead、Partial、Initializing、Listener、PartialSnapshot、Recovery、Resharding、ReshardingScaleDown、ActiveRead、ManualRecovery —— 覆盖正常、故障、恢复与再平衡。

### peers 的 map

peers: HashMap<PeerId, ReplicaState> —— 每个 peer 一个状态。

### is_local

标记本地是否是该副本集的一员。

### this_peer_id

本节点的 peer id —— 判断 peers 里哪个是自己。

### 为什么 ReplicaState 这么多

每种状态对应一次转移：初始化、收数据、追写、恢复……

### HashRing 的结构

HashRing 持有虚拟节点（vnode）映射 —— 每个 shard 占若干虚拟节点。

### 为什么虚拟节点数常数

HASH_RING_SHARD_SCALE 固定 100 —— 每个 shard 贡献相同数量的点。

### RaftMessageSender 的两个队列

messages 与 heartbeat —— 两种不同的消费语义。

### 为什么用 tokio watch

watch 只保留最新值 —— 心跳的天然语义。

### 为什么用 mpsc

普通消息要保序、不能丢 —— 有界队列。

### 为什么用 PeerId 作键

副本的状态按 peer 记 —— 不是按 role。

### 为什么 ReplicaSetState 带 is_local

本地是副本的一员时——读路由优先本地。

### 为什么在 peers 里查自己

this_peer_id 与 peers 的键比对 —— 亲和本地优先。

### 为什么 ReshardingScaleDown 单独

缩容的方向另有一个状态 —— 与 Resharding 区分。

### 为什么用 HashMap 的 peers

按 peer 查状态 O(1) —— 副本数少但也用哈希。

### 为什么 Resharding 是变体而不是字段

枚举的两个变体裁然不同的行为 —— 类型层区分。

### 为什么用 watch 通道

只保留最新值 —— 心跳不需要历史。

### 为什么 Sender 有 messages 队列

普通消息要保序 —— mpsc 有界。

### 为什么有 max_message_queue_size

防止无界积压 —— 有界产生背压。

### 为什么 Consensus 是线程

共识有自己的事件循环 —— 独立线程跑。

### 为什么 Node 来自 raft crate

Raft 实现由库提供 —— qdrant 只做集成。


### 结构小结

三层各有一个核心类型：HashRingRouter 两个变体、ReplicaSetState 一个 map、Consensus 线程一个 Node —— 配上持久化与队列。

### 为什么 HashRing 用 fair 构造

HashRing::fair(100) 让每个 shard 均匀占虚拟节点 —— 避免数据倾斜。

### 为什么用 PeerId 标识节点

peer 在网络里唯一 —— 副本与共识都用它当键。

## 一次操作里数据怎么变

### 一次 start_resharding

把单环克隆成 old/new 双环：扩容（Up）从 old 删除、往 new 添加；缩容（Down）反过来，并断言 new.len() > 1 —— cannot remove last shard from hash ring。

### 一次 commit_resharding 与 abort_resharding

前者把 new 提升为 Single，后者回滚 —— resharding 期间点可能在两个 shard 中。

### 一次 RaftMessageSender 的两个队列

messages（普通，mpsc）与 heartbeat（tokio watch）—— exec() 用 tokio::select! { biased; ... } 优先消费普通消息。

### 一次乱序保护

if prev_index <= index { send(...); prev_index = index; } —— 只发送序号不小于上一条的消息，丢弃乱序旧消息。

### 一次 locally_disabled_peers

本地标记死亡但尚未提交到共识的 peer 列表，每轮共识检查并提交 —— 故障检测的本地视图与全局视图之间的缓冲。

### 一次 backoff 重启

共识线程失败用 backoff 重启，首次启动失败则 fail-fast；channel 在 Consensus 之外创建，重启后幸存，积压的消息在重建后清空。

### 一次 Up 方向

扩容：从 old 删、往 new 加 —— 点迁移到新 shard。

### 一次 Down 方向

缩容：反过来 —— 并断言 new.len() > 1。

### 一次 commit 时机

resharding 完成后把 new 提升为 Single —— 之后只有新环。

### 一次 abort 的回滚

失败时回滚到 old —— 双环取消。

### 一次 exec 的次序

biased 让普通消息优先 —— 心跳只在队列空时发。

### 一次 full snapshot 的 Partial

Partial 表示正在从其它副本接收数据 —— 收完变 Active。

### 一次 恢复中的三种

Recovery、ManualRecovery、Resharding —— 各有固定含义。

### 一次 转移锁

写广播 —— 任一失败即报错。

### 一次 消息的两类来源

FromClient 与 FromPeer(Box<RaftMessage>)。

### 一次 队列的容量

max_message_queue_size 有界 —— 背压。

### 一次 RaftMessageSender::send

按 peer 分发到对应的 sender —— 每个 peer 一个。

### 一次 心跳跳过

旧心跳被覆盖而跳过是安全的 —— 因为只需最新。

### 一次 乱序的丢弃

prev_index 大于当前 index 的消息被丢弃 —— 它已经过时。

### 一次 locally_disabled_peers 的提交

每轮共识检查并提交 —— 本地与全局的同步。

### 一次 backoff

共识线程失败重试用 backoff —— 不猛刷。

### 一次 首次失败

首次启动失败 fail-fast —— 不重试。

### 一次 环的克隆

start_resharding 把单环克隆成 old 与 new —— 点可以在两边。

### 一次 为什么能回滚

old 一直保留到 commit —— abort 时恢复。

### 一次 为什么需要断言

缩容不能删掉最后一个 shard —— 断言保护。

### 一次 两次统计

resharding 期间去重按点 ID —— 可能在两个 shard 出现。

### 一次 提交失败

commit 失败就 abort —— 不留半状态。

### 一次 为什么本地优先读

读走本地副本省网络 —— 只有写要广播。

### 一次 为什么任一失败即报错

保证所有副本一致 —— 不能部分成功。

## 边界与常见误解

- 「resharding 期间点只在一个 shard」：不变式明确：期间点可能在两个 shard 中。
- 「缩容可以删到只剩一个」：断言 new.len() > 1，删最后一个会报 cannot remove last shard from hash ring。
- 「读总是去远端」：ShardReplicaSet 读优先本地。
- 「写可以部分失败」：写广播到所有副本，任一失败即报错。
- 「心跳丢了就出错」：watch 只留最新值，旧心跳被覆盖是安全的。
- 「消息顺序天然可靠」：biased select + watch 覆盖会取出 1, 4, 3 —— 用 prev_index 的单调序号过滤。
- 「共识线程重启会丢消息」：channel 在外部创建，重启后幸存，积累的消息被 graceful 消费。
- 「Listener 参与搜索」：Listener 只接收写、不参与搜索。
- 「PartialSnapshot 还有用」：1.9 之后弃用。
- 「locally_disabled_peers 只是缓存」：它每轮会被检查并提交到共识 —— 本地视图最终要与全局一致。

- 为什么用序号：乱序容忍靠单调序号 —— prev_index 只增不减。
- 为什么心跳只留最新：旧心跳过时 —— watch 天然覆盖。

- 为什么 ReplicaSetState 能持久化：SaveOnDisk 自动写 replica_state.json —— 重启后恢复。
- 为什么用版本门槛：ManualRecovery 是较新的状态 —— 旧版本读不了要拒绝。

- 为什么用 biased：普通消息必须优先 —— 避免心跳饿死它们。
- 为什么心跳可以丢：watch 只保留最新 —— 心跳语义本来如此。
