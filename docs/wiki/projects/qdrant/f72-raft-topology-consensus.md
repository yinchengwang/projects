---
project: qdrant
feature: raft-topology-consensus
title: 集群共识与状态机：Raft管拓扑变更
page_type: feature
schema_version: 2
refs:
  - path: lib/storage/src/content_manager/mod.rs
    symbols: [ConsensusOperations, CollectionMeta, AddPeer, RemovePeer, UpdatePeerMetadata, SetQuotaConfig]
  - path: lib/storage/src/content_manager/consensus_manager.rs
    symbols: [ConsensusManager, apply_entries, apply_normal_entry, propose_consensus_op_with_await, apply_conf_change_entry]
  - path: lib/storage/src/content_manager/consensus_state_machine/mod.rs
    symbols: [ConsensusStateMachine, plan, apply_actions, Plan]
  - path: lib/storage/src/content_manager/consensus_state_machine/state/mod.rs
    symbols: [ClusterState, collections, peer_address_by_id, all_peers_at_version]
  - path: lib/storage/src/content_manager/consensus_state_machine/action.rs
    symbols: [Action, AddPeer, RemoveReplica, CreateAndRegisterShards, SetShardNumber]
  - path: lib/storage/src/content_manager/consensus_manager/state_machine.rs
    symbols: [apply_with_state_machine, execute_actions, plan_operation, notify_operation]
---

# 集群共识与状态机：Raft管拓扑变更

## 先讲个场景

一个三节点集群里，你往其中一台机器发请求："给这个集合加一个分片""把节点 4 加进集群""删掉节点 2 上的某个副本"。这些请求如果各节点各自执行，立刻就会出乱子：节点 A 认为新分片在节点 4、节点 B 还不知道节点 4 是谁，一次查询在两个节点上落到不同的分片归属，结果对不上。更糟的是，如果请求只发给了节点 A 而没同步给 B、C，A 崩溃重启后这份"只有它自己知道"的拓扑变更就丢了——集群的真相出现永久分裂。

所以 qdrant 把这类"改变全集群共同认知"的操作全部塞进一条单一路径：先变成一个 `ConsensusOperations` 值，经 Raft 复制到多数节点并落盘，然后每个节点按相同的顺序、用同一份状态机把它应用到本地。单点改配置不算数——一个节点不能擅自改全集群的分片归属，必须过半数同意。这就是这一页的主题：拓扑与集合配置变更如何经 Raft 过半生效，以及"状态机"这层如何保证每个节点重放同一串操作后得到完全一致的 `ClusterState`，即使在崩溃与重放的扰动下也不分裂。

<figure class="wiki-viz" data-viz="qdrant-raft-consensus-sequence" data-kind="sequence-diagram" data-title="变更经 Raft 过半落盘后各节点按序应用的时序往返"></figure>

## 一句话职责

集群拓扑与集合配置变更被封装成 `ConsensusOperations`，经 `propose_consensus_op_with_await` 发给 leader、由 Raft 复制到多数节点后作为已提交日志条目交给 `apply_normal_entry`；`ConsensusStateMachine.plan` 把操作翻译成一组有序且幂等的 `Action`，`execute_actions` 逐条应用到本地，全部成功后 `apply_actions` 推进内存状态——多数派是配置生效的硬门槛，单一节点无法擅自改动全集群的分片归属。

## 机制是什么

### 共识管的是"全集群共同认知"

不是所有操作都走 Raft。点数据的读写（upsert、search）走的是另一条路径，按分片路由、按副本复制，不需要全集群排序。只有那些"改了会让每个节点的视图不一致"的操作才进共识：`ConsensusOperations` 枚举列出全部种类——`CollectionMeta`（建/删集合、改配置、改别名、分片转移、重分片、改副本状态）、`AddPeer`、`RemovePeer`、`UpdatePeerMetadata`、`UpdateClusterMetadata`、`SetQuotaConfig`、`RequestSnapshot`、`ReportSnapshot`。换句话说，凡是涉及"集群里有谁""集合长什么样""分片归谁"的变更，都必须过共识。

### 多数派是生效门槛，不是优化

Raft 的核心承诺是：一条日志条目只有在多数节点复制成功并提交后才算生效。节点 4 加入集群这件事，如果只写进节点 A 的本地状态，其余两个节点不知道，那么"节点 4 是不是集群成员"在集群里就有两个答案。`propose_consensus_op_with_await` 在发起前先等 `is_leader_established`（leader 已确定），确保提案能到位；提交后的条目由每个节点独立应用。掉两个节点（五节点集群剩三个）仍能变更，因为三已经过半；掉到剩两个（不足半数）则无法提交新变更——这正是"过半"作为门槛的意义。

### 配置变更走 ConfChangeV2，和普通操作分开

`ConsensusOperations::AddPeer`/`RemovePeer` 虽然也在这个枚举里，但它们携带的是成员变更，必须转成 Raft 的 `EntryConfChangeV2` 配置条目，而不是普通日志条目。`apply_normal_entry` 里有一条硬检查：如果解出来的操作是 `AddPeer`/`RemovePeer`，直接返回 service error "Peer changes must be committed as configuration entries"。普通条目与配置条目走两条 apply 路径（`apply_normal_entry` 与 `apply_conf_change_entry`），混用会被当场拒绝。

### 状态机是"操作 → 有序动作"的翻译层

`ConsensusStateMachine` 不直接改任何东西。`plan(&operation)` 只做一件事：对着当前 `ClusterState` 算出需要执行哪些 `Action`，返回一个 `Plan { actions, result }`，**不改变状态**。真正改状态分两步：`execute_actions` 把动作逐个应用到存储与外部世界（建集合目录、改分片归属等），全成功后 `apply_actions` 再把这些动作应用到内存的 `ClusterState`。文档注释明确："Storage executes the actions before advancing the cached state through the same actions"——先落外部存储，再推进缓存状态，顺序不能反。

### 动作是幂等的，且"记录已应用"的动作放最后

状态机有两条重放安全规则（写在模块文档注释里）：**永不拒绝一个部分应用的操作**（拒绝会让部分状态永久固化），完全应用的操作可以因为状态已完备而被拒绝；**只发出缺失的幂等动作**，且把"记录操作已应用"的那个动作放在最后。这两条是崩溃安全的支点：崩溃在任何一步后重放，`plan` 会看当前状态缺什么就补什么，已经做过的动作因幂等而被跳过；最后才写"已应用"标记，保证标记之前的所有步骤在崩溃后仍会被重放补齐。

### 内存状态机可以失效重建

`apply_entries` 若返回错误，会调 `invalidate_state_machine(EntryFailed)`——因为条目可能只应用了一部分持久化写入，而内存状态机可能已整体推进。失效后下次 `prepare_state_machine` 会从"已应用的实际状态"重建缓存（读持久状态、同步脏集合），再重新 plan 重试。这套机制让"外部存储"与"内存状态"即使短暂失配，也能在重试时收敛，而不是带着错误状态继续跑。

### 它不解决什么

共识不保证点数据的强一致读写——那是 f71 的 `ReadConsistency` 与 f68 的 `WriteOrdering` 的事。它不做分片内的数据搬运——那是 f69/f70 的 ShardTransfer 与 Resharding。它不决定 leader 选举算法本身——qdrant 用 `raft` crate 的 `RawNode`，本页只讲它如何接入状态机。它也不保证外部存储动作本身是原子的——状态机靠"动作幂等 + 最后写标记"来兜底，而不是靠事务。

<figure class="wiki-viz" data-viz="qdrant-raft-leader-followers" data-kind="graph-relate" data-title="领导节点把日志复制到多数跟随节点，掉两个节点仍可变更的关系图"></figure>

## 数据结构长什么样

### ConsensusOperations：所有要过共识的操作

```rust
pub enum ConsensusOperations {
    CollectionMeta(Box<CollectionMetaOperations>),
    AddPeer { peer_id: PeerId, uri: String },
    RemovePeer(PeerId),
    UpdatePeerMetadata { peer_id: PeerId, metadata: PeerMetadata },
    UpdateClusterMetadata { key: String, value: serde_json::Value },
    SetQuotaConfig(QuotaConfig),
    RequestSnapshot,
    ReportSnapshot { peer_id: PeerId, status: SnapshotStatus },
}
```

它用 `#[derive(Hash, Eq, PartialEq)]`，因为 `propose_consensus_op_with_await` 把完全相同的在途操作去重——同一个操作被两个调用方同时提出时，第二个只订阅第一个的广播通道，不重复提案。`TryFrom<&RaftEntry>` 用 `serde_cbor` 从日志条目的 data 反序列化出操作，即网络与 WAL 里存的是 CBOR 编码。

枚举上还挂了一组构造函数把高层意图包成共识操作：`abort_transfer`、`finish_transfer`、`abort_resharding`、`finish_resharding`、`set_replica_state`、`remove_replica`、`start_transfer` 等。这正是 f70 讲的"每一步都要经共识"的落点——resharding 的 start/commit/finish/abort 最终都变成 `CollectionMeta(Resharding(...))` 这样的操作值。

### Plan 与 Action：算出来要做什么

`ConsensusStateMachine::plan` 返回 `Plan { actions: Vec<Action>, result: bool }`。`result` 是给调用方的返回值（例如删一个不存在的集合返回 false），`actions` 是要执行的有序动作列表。`Action` 枚举是状态机与外部世界的接口，每个变体代表一个可幂等执行的原子改动：

| Action | 作用 |
|---|---|
| `AddPeer { peer_id, uri }` | 登记节点地址 |
| `RemovePeer { peer_id }` | 各集合删完副本后移除节点地址与元数据 |
| `CreateCollection { collection, state }` | 建集合并写入初始状态 |
| `DropCollection { collection }` | 删集合（目录不存在也合法） |
| `UpdateCollectionConfig { collection, diff }` | 应用配置差量 |
| `CreateAndRegisterShards { shards: Vec<(ShardId, Vec<PeerId>, ReplicaState)> }` | 一次映射写注册多个分片副本集 |
| `InvalidateCleanLocalShards { shard_ids }` | 分片目录消失前停掉清理任务 |
| `RemoveShardKey { shard_key }` | 先持久化重放门闩再删分片目录 |
| `DropShard { shard_id }` | 删分片 |
| `SetShardNumber { shard_number }` | 改持久化片数 |

这些动作的排序本身就是语义：例如移除节点前必须先在所有集合里删掉它的副本（`plan_remove_peer` 遍历所有集合生成 `RemoveReplica` 动作，最后才 push `Action::RemovePeer`），否则会留下"节点已不在集群但还占着副本"的脏状态。

### ClusterState：共识状态机的内存镜像

`ClusterState { collections, aliases, peer_address_by_id, peer_metadata_by_id, cluster_metadata, quota_config }` 是状态机维护的全集群视图，注释写明它"Mirrors SnapshotData"——与 Raft 快照携带的数据同形。`apply_action` 把每个 `Action` 应用到它上面，且**不会失败**（"Apply one action. Cannot fail"）——因为规划期已经用同一套校验函数验过，能走到应用的动作必然合法；实现里若真遇到非法情况用 `debug_assert!(false)` 加日志兜底，而不是返回错误。这个"应用不可失败"的性质是重放安全的基础：重放一串动作不会出现"应用到一半失败"的新失败点。

### apply 路径的两种条目

`apply_entries_impl` 遍历未应用日志条目，按类型分派：空 data（leader 当选时的空条目）直接跳过；`EntryNormal` 走 `apply_normal_entry`（用户数据操作）；`EntryConfChangeV2` 走 `apply_conf_change_entry`（成员变更）；`EntryConfChange`（旧格式）直接报错。普通条目应用后若是 user error 视为已应用（状态机已记录拒绝），若是 service error 则停掉共识等人工修复——两类错误的处理完全不同。

<figure class="wiki-viz" data-viz="qdrant-raft-quorum-fork" data-kind="flow-chart" data-title="少数派提议被拒与多数派通过的分叉：过半才提交应用"></figure>

## 怎么实现的

### 第一步：把高层意图包成 ConsensusOperations

调用方（集合管理、toc 层）不直接构造日志条目，而是调 `ConsensusOperations` 的构造函数或写出枚举值。例如 resharding 收尾是 `ConsensusOperations::finish_resharding(collection_id, key)`，它展开成 `CollectionMeta(Box::new(Resharding(collection_id, ReshardingOperation::Finish(key))))`。这一步把"要改什么"表达成一个可哈希、可序列化、可去重的值。

### 第二步：等 leader 就绪再去重提案

`propose_consensus_op_with_await` 先等 `is_leader_established.await_ready_for_timeout(wait_timeout)`——没有确定的 leader 就不提案，超时报 service error。然后加锁检查 `on_consensus_op_apply` 里是否已有完全相同的在途操作：有就订阅现有广播通道（避免重复提案），没有就 `propose_sender.send(operation.clone())` 发给共识线程并登记广播 sender。发起方随后 `await_receiver` 等结果，超时或 leader 变更导致提案被丢弃时返回错误，调用方可重试。

### 第三步：Raft 复制并落 WAL

提案进入 raft 线程后由 `RawNode` 复制给多数节点，达成一致的条目写进共识 WAL（`consensus_wal.rs`）。只有多数复制成功的条目才被标记为已提交——这一步由 raft crate 保证，qdrant 只需处理"已提交条目"的应用。掉线节点落后没关系，恢复后从快照或日志补齐。

### 第四步：应用线程逐条取未应用条目

`apply_entries` 拿 `apply_lock` 串行应用，避免并发应用打乱顺序。它先 `persistent.write().save_if_dirty()` 落盘已应用索引，再 `loop` 取 `current_unapplied_entry()`，逐条从 WAL 读出。若应用出错，`invalidate_state_machine` 让下次重建缓存重试。整个循环保证条目按日志顺序应用——顺序错乱会让"先加节点再删副本"变成"先删副本再加节点"，状态就不一致了。

### 第五步：分派条目类型

`apply_normal_entry` 先 `entry.try_into()` 解出操作，再检查是不是 `AddPeer`/`RemovePeer`——是则报"必须作为配置条目提交"。通过后 `apply_with_state_machine(entry.index, &operation)`，最后 `notify_operation` 把结果广播给等待方（就是第二步登记的 sender）。配置条目走 `apply_conf_change_entry`，把 `ConfChangeV2` 的每个 change 转成对应 `ConsensusOperations`（`AddNode`/`AddLearnerNode` → `AddPeer`，`RemoveNode` → `RemovePeer`），再走同一套状态机应用。

### 第六步：plan 算出缺失的动作

`apply_with_state_machine` 调 `plan_operation` → `prepare_state_machine().machine.plan(operation)`。`prepare_state_machine` 先看缓存是否失效：失效则从持久状态重建，否则用 `take_dirty_collections` 把外部已变更的集合同步进状态机。然后 `plan` 对当前 `ClusterState` 求值，返回"要补齐哪些动作"。这一步是纯计算，不改真实状态、不发 IO。

### 第七步：按顺序执行动作

`execute_actions` 逐个 `apply_action(action)`，出错时把错误包装成"Failed to apply action N/M <action>"，标明失败在第几个动作——排障时能立刻知道崩在哪一步。动作全是幂等的：建一个已存在的集合、删一个已不存在的副本，都是安全的 no-op。这正是"部分应用可重放"的前提。

### 第八步：推进内存状态

全部动作落盘成功后，`finish_state_machine` 对每个 plan 调 `cached.machine.apply_actions(&plan.actions)`，把同样的动作应用到内存 `ClusterState`。应用后再 `resync_collections` 同步外部变更（局部快照恢复可能在应用期间改了集合状态）。debug 构建每条都做 `validation::compare` 校验状态机与外部状态一致，release 只抽样 1%——因为集合读很贵。

### 第九步：广播结果，唤醒发起方

`notify_operation` 从 `on_consensus_op_apply` 取出该操作的广播 sender，`send(result)` 唤醒所有等待方。广播通道是 one-shot（`broadcast::channel(1)`），发送完即移除。发起方拿到 `Ok(true)` 才知道"变更已过半并应用完成"，至此一次拓扑变更走完完整往返。

### 第十步：移除节点的顺序编排

`plan_remove_peer` 最能体现状态机的编排能力：它遍历所有集合（排序保证确定性），对每个集合生成"中止该节点相关 resharding → 中止相关 transfer → 移除该节点所有副本"的动作序列，逐个应用到临时状态（`apply_actions(&mut planned, ...)`），让后续集合的规划看到前面集合的变更效果，最后才 push `Action::RemovePeer`。这个"先清副本、再摘节点"的顺序保证任何中间态都不会留下孤儿副本。

### 第十一步：为什么单点改不了归属

把整条路径连起来看，单点改配置之所以无效，是因为：变更必须先进 Raft 日志并过半提交，未提交的条目不会被任何节点 `apply_entries` 应用；即便某节点本地自改了内存状态，`validation::compare` 会在抽样校验时发现它与外部/多数状态不符，而重启后状态机从持久状态重建，本地私改会丢失。全集群的分片归属只认"过半提交并按序应用的那一串操作"——这就是共识作为唯一真相源的意义。

## 一次操作里数据怎么变

以"把节点 4 加入三节点集群"为例跟踪各节点状态：

| 步 | 发起节点 A | 节点 B | 节点 C | 节点 4 | 日志状态 |
|---|---|---|---|---|---|
| 0 | 收到 AddPeer 请求 | 不知道节点 4 | 不知道节点 4 | 未入集群 | 无条目 |
| 1 | 包成 `AddPeer` 提案，等 leader | — | — | — | 未提交 |
| 2 | leader 复制给多数（A、B） | 收到并持久化 | 掉线，未收到 | 未入集群 | 多数复制成功 |
| 3 | 提交，`apply_normal_entry` → 配置条目路径 | 应用同一条目 | 仍掉线 | — | 已提交 |
| 4 | `plan` 出 `Action::AddPeer`，执行 + 推进状态 | 同样执行 | — | — | 已应用 |
| 5 | 广播结果给发起方 | — | — | 恢复后从日志补齐 | 全局一致 |

第 2 步是门槛：只有 A、B 两个（多数）确认复制，条目才提交。C 掉线不影响生效——这就是"掉两个节点仍可变更"的由来（五节点集群同理，剩三个即过半）。第 5 步 C 恢复后从日志或快照补齐，最终四个节点状态一致。整个过程里节点 4 的"入群"不是谁在本地写一条记录，而是"过半节点按序应用了同一条 AddPeer 操作"。

若第 1 步时集群没有确定 leader（正在选举），`await_ready_for_timeout` 超时返回错误，提案根本不发——宁可失败也不在Leader未定状态下改拓扑。若提案发出后 leader 变更、条目被截断丢弃，发起方等待超时，调用方重试时会因操作已部分应用而被状态机的幂等规划补齐，不会重复改坏状态。

把"配置变更"和"点数据写入"放进同一张表对比，能看清为什么要分两条路：加节点、改分片归属、删集合这类操作，一旦各节点理解不同就会让查询路由彻底错乱，所以必须进 Raft 全序、过半提交；而一条点的 upsert 即便在两台副本上先后不一，也可以靠 `ClockTag` 判先后、`ReadConsistency` 合并（f68/f71）来收敛，不需要拖慢到全集群排队。换句话说，判断一个操作该不该进共识，就看"如果各节点看到的顺序不同，会不会破坏拓扑认知"——会，就走 Raft；不会，就走数据面。

再看"部分应用后重放"的一个具体例子：假设移除节点的变更生成了 `[RemoveReplica(集合1), RemoveReplica(集合2), RemovePeer]` 三个动作，执行到第二个时进程崩溃。重启后 `apply_entries` 重放同一条目，`plan` 对着当前 `ClusterState` 计算——集合1 的副本已经删了（状态里没有），于是跳过；集合2 的副本还在，发出 `RemoveReplica`；`RemovePeer` 还没做，也发出。三个动作都幂等，重放只补缺失的那两个，最后 `RemovePeer` 收尾。这正是"永不拒绝部分应用的操作、只发缺失动作"两条规则在真实崩溃点上的效果——不会把已删的副本再删一次，也不会卡在半途。

最后看校验的抽样策略：`validation::compare` 在 debug 构建里每条都跑，release 只抽样 1%，注释写明原因是"集合读很贵"。这意味着生产环境里状态机与外部状态的失配不是每次都被立刻发现，而是靠低概率抽样兜底加上"失败即重建"的纠正——这是正确性保障与运行开销之间的一次工程折衷，不是"状态机永远自洽"的强承诺。理解这一点，才能在抽样没抓到、但运维观察到视图漂移时，知道该手动触发状态机重建而不是怀疑共识本身。

## 关键取舍

### 取舍一：共识操作与点数据读写分离

建集合、加节点、改分片归属走 Raft 全序；点数据的 upsert/search 走分片路由与副本复制，不进共识。若把每次写入都塞进 Raft，吞吐会被共识往返拖垮。**用"控制面走共识、数据面走复制"换掉了"全局单一顺序"**——代价是两类操作的一致性语义不同，需要开发者分清哪类要强一致。

### 取舍二：plan 纯计算、apply 才落盘

`plan` 只算出要做什么、不改状态；`execute_actions` 落外部存储；`apply_actions` 推进内存状态。三段分离让"预演"与"执行"解耦——校验可以用同一套函数提前做，执行失败也不污染状态。**用"三段式"换掉了"边算边改"**——代价是同一个动作要在两处应用（外部与内存），必须严格同序。

### 取舍三：状态最后推进、动作幂等

"记录已应用的动作放最后"+"只发缺失的幂等动作"让崩溃重放天然安全，不必引入分布式事务。**用"每步幂等 + 门闩"换掉了"两阶段提交"**——代价是每个规划函数都要写"状态已完备就跳过"的判断，代码繁琐。

### 取舍四：配置条目与普通条目分开

AddPeer/RemovePeer 转成 ConfChangeV2，其余走普通日志，混用直接报错。成员变更是最敏感的拓扑操作，单独走 Raft 的成员变更路径能利用 raft crate 的 joint consensus 安全性。**用"两条 apply 路径"换掉了"一种条目走天下"**——代价是调用方要清楚哪些操作属于成员变更。

### 取舍五：状态机可失效重建而非容忍漂移

应用出错就 `invalidate_state_machine`，下次从持久状态重建，而不是带着可能错误的状态继续。**用"失败即重建"换掉了"增量修补"**——代价是一次失败会让后续多次操作都走重建路径，但在正确性面前这点开销值得。

## 边界与常见误解

**误解一：以为所有操作都走共识。** 不是。只有拓扑与集合配置变更进 `ConsensusOperations`；点数据读写不进共识，走分片路由与副本复制（f68/f71）。

**误解二：以为 AddPeer 是普通日志条目。** 它必须转成 `EntryConfChangeV2` 配置条目，`apply_normal_entry` 遇到它会直接报错 "Peer changes must be committed as configuration entries"。

**误解三：以为 plan 会改状态。** `ConsensusStateMachine::plan` 明确"without changing state"，只返回动作列表。真正推进状态的是执行成功后的 `apply_actions`。

**误解四：以为掉节点就无法变更。** 只要剩余节点过半就能提交。三节点掉一个、五节点掉两个都仍可变更；不足半数才无法提交新变更。

**误解五：以为 `apply_action` 会失败。** 它设计为"Cannot fail"，规划期已用同一校验函数验过；真出现非法情况用 `debug_assert` 暴露而非返回错误——这是重放安全的基础。

**误解六：以为本地私改内存状态能生效。** 不能。重启会从持久状态重建状态机，私改会丢失；`validation::compare` 抽样校验也会发现与外部状态不符。真相源是过半提交并应用的日志。

**误解七：以为失败的应用会让状态机停摆。** 应用出错只让当前缓存失效，下次 `prepare_state_machine` 从已应用的实际状态重建并重试——条目会被重新规划、补齐缺失动作。

**误解八：以为集合与节点可以按任意顺序清理。** 顺序是语义的一部分：`plan_remove_peer` 先在每个集合里中止 resharding、中止 transfer、移除副本，最后才 `Action::RemovePeer`，保证不留孤儿副本。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/storage/src/content_manager/mod.rs` | `ConsensusOperations` | 所有要过共识的操作种类与构造函数 |
| `lib/storage/src/content_manager/consensus_manager.rs` | `apply_entries` | 串行取未应用条目、分派、失败失效 |
| `lib/storage/src/content_manager/consensus_manager.rs` | `propose_consensus_op_with_await` | 等 leader、去重提案、等结果 |
| `lib/storage/src/content_manager/consensus_state_machine/mod.rs` | `ConsensusStateMachine` | `plan` 纯计算、`apply_actions` 推进状态 |
| `lib/storage/src/content_manager/consensus_state_machine/state/mod.rs` | `ClusterState` | 全集群视图，`apply_action` 不可失败 |
| `lib/storage/src/content_manager/consensus_state_machine/action.rs` | `Action` | 有序可幂等的原子动作枚举 |
| `lib/storage/src/content_manager/consensus_manager/state_machine.rs` | `apply_with_state_machine` | plan → 执行 → 推进 → 广播主流程 |

## 参考

- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/storage/src/content_manager/consensus_state_machine/` 是本页符号出处。
- [Qdrant 文档：Distributed deployment](https://qdrant.tech/documentation/guides/distributed_deployment/)：集群模式、共识与拓扑变更的用户侧说明。
- [Raft 论文：In Search of an Understandable Consensus Algorithm](https://raft.github.io/raft.pdf)：多数派提交、成员变更与日志复制的理论基础。

## 与主核 / AI 的关系

主核同样要在多节点间同步元数据变更，对照这一页，五条工程启示：

1. **控制面与数据面分开。** 拓扑/配置走全序共识，数据走路由与复制。给 agent 设计多节点系统时，把"改结构"和"改内容"分到不同通道，才能让高频数据路径不被低频控制路径拖慢。

2. **plan 与 apply 分离。** "算要做什么"和"真的去做"分成两段，让校验可提前、执行失败不污染状态。让 agent 先产出动作计划、再由受控执行器落地，比边想边改安全得多。

3. **幂等 + 门闩替代事务。** 每步可安全重做、完成标记最后写，比引入两阶段提交更轻。给 agent 的长流程加断点续跑能力时，这是最实用的模式。

4. **失败即重建胜过带病增量。** 状态机出错就失效重建，避免漂移累积。对会重复执行、可能被中断的 agent 工作流，从权威源重算比在可能已污染的状态上增量更新更可靠。

5. **顺序即语义。** 移除节点必须先清副本、重放动作必须同序。给 agent 编排多步操作时，步骤顺序本身就是契约，需要显式表达与校验，不能交给"碰巧的执行顺序"。
