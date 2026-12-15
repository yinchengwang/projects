---
project: qdrant
feature: shard-transfer-migration
title: ShardTransfer副本迁移：整片搬家换节点
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/transfer/mod.rs
    symbols: [ShardTransferMethod, ShardTransfer, ShardTransferConsensus, TransferStage, RecoveryStage, is_resharding]
  - path: lib/collection/src/shards/transfer/driver.rs
    symbols: [transfer_shard, transfer_shard_fallback_default, MAX_RETRY_COUNT, RETRY_DELAY]
  - path: lib/collection/src/collection/shard_transfer.rs
    symbols: [start_shard_transfer, send_shard, finish_shard_transfer, abort_shard_transfer, initial_replica_state_for_transfer, default_shard_transfer_method]
  - path: lib/collection/src/shards/transfer/stream_batches.rs
    symbols: [transfer_batches, TRANSFER_BATCH_SIZE, TRANSFER_READ_AHEAD_BATCHES, TRANSFER_PARALLEL_SENDS]
  - path: lib/collection/src/shards/transfer/snapshot.rs
    symbols: [transfer_snapshot]
  - path: lib/collection/src/shards/transfer/wal_delta.rs
    symbols: [transfer_wal_delta]
---

# ShardTransfer副本迁移：整片搬家换节点

## 先讲个场景

一个三节点集群里，某个分片的副本分布在节点 1、2、3 上。节点 3 的磁盘快满了，运维决定把这份副本挪到新节点 4。你希望的结果是：节点 4 拿到一份与节点 1、2 完全一致的数据，然后加入副本集正常服务，而节点 3 上的那份被删掉——整个过程不能让客户端查询出错，也不能丢掉迁移期间新写入的数据。

这件事比"拷贝一个目录"难得多。迁移要几分钟甚至几小时，期间分片一直在被写。节点 4 拿到的是某个时间点的快照，之后新写的点必须补上，否则它追不上主副本。迁移可能中途失败——网络断了、节点 4 挂了——这时要能安全回退，源副本不能先删。而且"怎么搬"不是一种手法：数据少时直接传记录流最省事，数据多时传快照更快，两节点本来就有共同历史时只补 WAL 差值最快。qdrant 把这些手法做成 `ShardTransferMethod` 的四个变体，由 `transfer_shard` 按方法分派，最后都在"目标追到源版本 → 切主 → 删源"这个终点收口。这一页就把四种手法、双份并存的过渡状态、切主与回退的判定逐段拆开。

## 一句话职责

当副本要换节点时走 `ShardTransfer`，由 `ShardTransferMethod` 选 Snapshot/StreamRecords/WalDelta 等搬运手法，目标分片先以非 Active 状态追平源数据，追到源版本后切为 Active、源副本随之删除，追不平则中止并保留源片。

## 机制是什么

### 迁移是一个有状态的多阶段任务

`ShardTransfer` 描述一次搬运：分片 ID、源节点 `from`、目标节点 `to`、可选的目标分片 ID（resharding 时不同）、以及 `method`。它不是一次函数调用，而是一个经共识提交、可由任务池跟踪的长期任务。`TransferStage` 把进度切成粗粒度阶段：Proxifying（源片建队列/转发代理）、Plunging（等队列里积压的操作处理完）、CreatingSnapshot、Transferring、Recovering、FlushingQueue（传输期积压的更新同步）、OverwritingPoints（WAL delta 独有）、WaitingConsensus、Finalizing。方法决定实际走哪几段，但阶段枚举是所有方法共享的骨架。

### 四种手法对应四种数据量与停机容忍

`ShardTransferMethod` 有四个变体：`StreamRecords` 按记录分批流、`Snapshot` 传整片快照、`WalDelta` 只补 WAL 差值、以及 resharding 专用的 `ReshardingStreamRecords`。选择依据是数据量与两节点的历史：`Snapshot` 是默认（1.18+ 的 `default_shard_transfer_method`），它把整片打成 tar 传过去再恢复，适合大数据量；`StreamRecords` 逐批读记录发送，细水长流；`WalDelta` 假设目标已有大部分数据，只传源目标之间的 WAL 差，最快但要求两边时钟可比对；`ReshardingStreamRecords` 供重分片用，会带上 `is_resharding() == true` 的特殊处理。

### 目标以非 Active 状态开始

`initial_replica_state_for_transfer` 按方法给目标一个初始状态：`StreamRecords` 是 `Partial`，`Snapshot` 与 `WalDelta` 是 `Recovery`，resharding 变体则是 `Resharding`/`ReshardingScaleDown`。这很重要——目标副本从一开始就不接受普通查询，不会在没追平时被读到。`start_shard_transfer` 在目标节点建一个本地分片（或确保远端副本存在），带这个初始状态，然后只有源节点本地分片且本节点是 sender 时才真正 `send_shard`。

### 迁移期两份并存、调用方只认主

迁移过程中，源分片仍在服务，目标分片在后面追。源片会被设成代理（queue proxy / forward proxy），把迁移期间的新写既应用到自己、又排进队列供目标补追。`TransferStage::FlushingQueue` 就是把这段积压的更新同步给目标。目标追平前不是真相源，读请求不会路由到它——这就是"两份都追新版本却不打架"的原因：一份是对外服务的主，一份是静默追赶的影子。

### 追平才切主、源片才删

`finish_shard_transfer` 是终点。它停掉传输任务，把目标副本设为 `Active`（resharding 传输除外，它保持 resharding 状态等所有传输完成再统一切）。对于非 sync、非 resharding 的传输，目标 Active 之后就把源副本移除——本地源片走 `remove_local`，远端源片走 `remove_remote`。`sync` 传输（迁移期双写那种）则保留源片，只把本地源片 unproxify。是否保留源由 `transfer.sync` 决定，这是"整片搬家"与"复制一份"的分界。

<figure class="wiki-viz" data-viz="qdrant-shard-transfer-sequence" data-kind="sequence-diagram" data-title="Snapshot、StreamRecords、WalDelta 三种手法到切主的迁移时序"></figure>

### 它不解决什么

`ShardTransfer` 不决定"哪些点该搬"——那是 `HashRing` 的职责，环告诉你归属变化，传输负责搬运。它也不做分片的负载均衡决策——迁移由运维请求或 resharding 触发，传输只执行。它不保证源节点的数据被物理擦除——非 sync 迁移删的是副本登记与本地分片对象，磁盘文件由后续清理处理。它更不处理集合配置的共识——那是 Raft 状态机的事。

### 上下游是谁

上游是集群操作里的 `MoveShard`/`ReplicateShard`/`AbortShardTransfer` 与 resharding 编排，它们构造 `ShardTransfer` 并交给共识。下游是四种具体传输函数（`transfer_snapshot`、`transfer_stream_records`、`transfer_wal_delta`、`transfer_resharding_stream_records`）与目标分片的恢复逻辑。横向邻居是 `ShardHolder`（登记传输、切主时改副本状态）、`TransferTasksPool`（跟踪进度与取消）、`ShardTransferConsensus`（提交 recovered/partial 状态变更与确认）。

## 数据结构长什么样

### ShardTransferMethod 四变体

```rust
pub enum ShardTransferMethod {
    StreamRecords,
    Snapshot,
    WalDelta,
    ReshardingStreamRecords,
}
```

`is_resharding()` 只有 `ReshardingStreamRecords` 返回 true，其余三个为 false。这个布尔贯穿整个传输的收尾逻辑：resharding 传输失败时不动目标副本状态（因为整场 resharding 会统一回滚），切主时也不立即设 Active（等所有传输完成）。普通迁移则各自独立切主与删源。

### ShardTransfer 结构体的七个字段

```rust
pub struct ShardTransfer {
    pub shard_id: ShardId,
    pub to_shard_id: Option<ShardId>,
    pub from: PeerId,
    pub to: PeerId,
    pub sync: bool,
    pub method: Option<ShardTransferMethod>,
    pub filter: Option<Filter>,
}
```

`shard_id` 是来源分片，`to_shard_id` 只在 resharding 时不同（普通迁移为 `None`），`from`/`to` 是源与目标节点 ID。`sync` 是最容易被忽略的一个：它为 true 时表示这是一次"复制式"迁移，源片不会被删除——源码字段注释写得很清楚"Shard on original peer will not be deleted in this case"。`method` 是可选项，由协调节点在提交共识前填入。`filter` 是迁移时可带的可选过滤条件，只对符合条件的点做搬运，这让分片的部分迁移成为可能。

| 字段 | 类型 | 作用 |
|---|---|---|
| `shard_id` | `ShardId` | 来源分片 ID |
| `to_shard_id` | `Option<ShardId>` | resharding 时的目标分片，普通迁移为 None |
| `from` / `to` | `PeerId` | 源节点与目标节点 |
| `sync` | `bool` | true 时保留源片（复制而非搬家） |
| `method` | `Option<ShardTransferMethod>` | 搬运手法，协调节点提交前填 |
| `filter` | `Option<Filter>` | 可选过滤，只搬符合条件的点 |

`ShardTransfer::key()` 把结构体收敛成 `ShardTransferKey`（只含 `shard_id`、`to_shard_id`、`from`、`to`），刻意排除 `sync`、`method`、`filter`——这四个字段不参与"这是哪次传输"的身份判定。任务池用这个 key 定位、停止、取消传输。`is_source`/`is_target`/`is_source_or_target` 三个辅助方法按 `(peer_id, shard_id)` 判断某节点某分片在这条传输里的角色，让 sender 与 receiver 各自只做自己那一份工作。

### TransferStage 与 RecoveryStage

`TransferStage` 有九个阶段，从 Proxifying 到 Finalizing，注释写明它是"刻意粗粒度"的，具体方法再补充细节。`RecoveryStage` 是目标节点视角下 `Recovering` 阶段的子阶段：Downloading（HTTP 下载快照）、Unpacking（解 tar）、Restoring（应用数据）。两个枚举各带一个 `as_str()` 用于进度展示——这些字符串会出现在传输任务的进度报告里。

### 目标初始状态映射

| 方法 | 目标初始 ReplicaState | 含义 |
|---|---|---|
| `StreamRecords` | `Partial` | 记录流方式，目标可逐步接收 |
| `Snapshot` | `Recovery` | 整片恢复中，暂不可读 |
| `WalDelta` | `Recovery` | 差量恢复中 |
| `ReshardingStreamRecords` | `Resharding`/`ReshardingScaleDown` | 取决于扩/缩容方向 |

这张表是理解"迁移期数据怎么变"的钥匙：目标的初始状态决定了它在这段时间能做什么。`Recovery` 状态只接受带 force 标记的更新，`Partial` 状态能逐步接收记录，而 `Active` 是对外服务的最终状态。

### 默认方法与回退

`default_shard_transfer_method` 返回 `shared_storage_config.default_shard_transfer_method.unwrap_or(ShardTransferMethod::Snapshot)`。`legacy_default_shard_transfer_method` 是给 1.18.0 以前版本的兼容逻辑：若 `prevent_unoptimized` 开启则用 Snapshot，否则用配置值或 StreamRecords。`transfer_shard` 在方法为 `None` 时会拒绝（所有节点都 ≥1.18 时视为 bug），混合集群才回退到 legacy 默认。WalDelta 失败时还会 `transfer_shard_fallback_default` 换成默认方法重来——这是它独有的兜底。

<figure class="wiki-viz" data-viz="qdrant-shard-transfer-state-diff" data-kind="state-diff" data-title="迁移前后同一分片在源与目标双份并存、调用方只认主的状态对比"></figure>

## 怎么实现的

### 第一步：提交传输并选定方法

迁移由集群操作发起，构造的 `ShardTransfer` 被提交到共识。**提交前协调节点必须选定 method**——源码注释明确写：所有节点 ≥1.18 后，method 缺失就是 bug，`start_shard_transfer` 会返回 service error "the coordinating peer must pick a transfer method before submitting to consensus"。这样做是为了让每个节点对同一次传输应用相同的方法，避免各节点理解不一致。混合集群（有 <1.18 的旧节点）才用 `legacy_default_shard_transfer_method` 补一个默认值并记录 warn。

### 第二步：计算目标初始状态

`initial_replica_state_for_transfer(method)` 按方法返回 `ReplicaState`。Snapshot 与 WalDelta 给 `Recovery`，StreamRecords 给 `Partial`，Resharding 变体要先读 `resharding_state()` 拿方向：Up 给 `Resharding`，Down 给 `ReshardingScaleDown`；若没有 resharding 在进行则报 bad_input。这一步把"这次传输以什么身份开始"定下来——身份决定它接下来能接收什么更新、能不能被读到。

### 第三步：登记传输并建目标分片

`register_start_shard_transfer` 把传输登记进 `ShardHolder`。然后按目标节点是否持有本地分片分两条路：目标节点且本地不存在时，用 `LocalShard::build` 建一个空的分片，再 `set_local(shard, Some(initial_state))` 带初始状态装进去；否则对所有节点调 `ensure_replica_with_state(to, initial_state)` 确保远端副本以正确状态存在。源码注释特别点出：即使目标副本之前是 Active，这一步也会把它设成非 Active——**迁移开始就先关掉目标的读取资格**，避免出现"半片被读到"。

### 第四步：只有源节点本地分片驱动发送

`do_transfer = from_is_local && is_sender`。也就是说，即便每个节点都执行了 `start_shard_transfer`，只有持有源本地分片且是 sender 的那个节点会真正 `send_shard`。其余节点只做状态登记。这个分工说明迁移是"一处驱动、全员配合"：sender 负责搬运数据，其他节点通过共识同步状态。

### 第五步：transfer_shard 按方法分派

`transfer_shard` 是驱动入口。它先构造指向目标节点的 `RemoteShard`，调 `initiate_transfer(from)` 等目标进入正确状态，然后 `match transfer_config.method.unwrap_or(fallback_method)` 分派到四个函数之一：StreamRecords → `transfer_stream_records`，ReshardingStreamRecords → `transfer_resharding_stream_records`，Snapshot → `transfer_snapshot`，WalDelta → `transfer_wal_delta`。四种手法从这里分道扬镳，但最终都要走"追平 → 确认 → 切主"的收尾。

### 第六步：Snapshot 手法——整片快照

`transfer_snapshot` 把源分片打成快照 tar：先 proxify 源片冻结一个一致视图，创建快照，通过 HTTP 让目标下载，目标解包并恢复到新分片。恢复期间目标处于 `RecoveryStage` 的 Downloading/Unpacking/Restoring 三段。快照拿的是某个时间点的完整状态，之后源片代理队列里积压的更新要在 `FlushingQueue` 阶段补发。快照的好处是传输量与数据量成正比、与更新频率无关；代价是要占用临时磁盘空间打 tar，且恢复期目标完全不可读。

### 第七步：StreamRecords 手法——分批记录流

`transfer_stream_records` 走 `transfer_batches`。它把源分片的所有点记录按 `TRANSFER_BATCH_SIZE` 分批读取、按顺序发送。源码里有两个关键参数：`TRANSFER_READ_AHEAD_BATCHES`（提前读几批）与 `TRANSFER_PARALLEL_SENDS`（并行发几批）。reader 任务按顺序读批次送进 mpsc 通道，sender 从通道取批次并行发送，用 `try_join!` 等两者都结束。每批持有 forward proxy 更新锁的共享 guard，直到远端接受——这保证远端不会在旧批次之前收到新更新。最后一批要等远端完全应用，由于它只在其他批次都被接受后才发，等它就等于等所有批次。

### 第八步：WalDelta 手法——只补差值与回退

`transfer_wal_delta` 假设目标已有大部分数据，只传源与目标之间的 WAL 差值。它依赖两边的 ClockMap 找共同起点：取目标恢复点时钟，从源 WAL 里找该时钟之后的记录补过去。这是三种手法里最快的，但前提最强——两边时钟必须能比对，且差值不能太大。如果失败，`transfer_shard` 会走 `transfer_shard_fallback_default`：记录 warn "Failed to do shard diff transfer, falling back to default method"，用 fallback 方法（通常是 Snapshot）重新开始传输。这个回退让"快手法失败"不至于卡死迁移。

### 第九步：追赶期间的代理与队列

四种手法都要处理"传输期间的新写"。源片被设成 forward/queue proxy，新写进队列。`TransferStage::Plunging` 等队列里已有操作处理完，`FlushingQueue` 把传输期间积压的更新同步给目标。源码注释反复强调：批次持有 proxy 更新锁的共享 guard，更新要等所有在途批次完成——这保证了顺序不变量：远端永远不会在时间上收到一个后来更新却没收到它之前的批次。WalDelta 独有 `OverwritingPoints` 阶段，用 `overwrite_points` 把被孤儿操作改过的点重写，因为这些点可能没被 WAL 差值覆盖到。

### 第十步：追平后确认与切主

数据传完后进入 `WaitingConsensus` 与 `Finalizing`。`ShardTransferConsensus` 提供 `recovered_switch_to_partial` / `recovered_switch_to_partial_and_confirm_on_remote` 等接口：快照或 WAL delta 恢复完成后，提议把目标从 `Recovery` 切到 `Partial`。这些接口带 confirm-and-retry 变体（`*_confirm_and_retry`），用 `MAX_RETRY_COUNT = 3` 与 `RETRY_DELAY = 1s` 重试，确保共识状态确实生效。确认完成后 `finish_shard_transfer` 把目标设为 `Active`——这就是"切主"。

### 第十一步：源副本的删除与保留

`finish_shard_transfer` 处理源副本时看 `transfer.sync`：sync 传输（迁移期双写）保留源片，只把本地源片 `un_proxify_local()` 解开代理；非 sync 且目标已 Active 时，删源副本——本地走 `invalidate_clean_local_shards` 加 `remove_local`，远端走 `remove_remote`。resharding 传输同样保留源片，因为整场重分片的清理在全部传输完成后统一做。最后 `register_finish_transfer` 把传输从 holder 登记里移除。

### 第十三步：批次为什么不怕乱序到达

`transfer_batches` 的注释里藏着一个反直觉的设计：批次覆盖的是**不相交的点 ID 区间**，所以远端收到批次的顺序其实不影响正确性。既然如此，为什么还要让 reader 按顺序读、让最后一批单独等？原因有两层。第一，每个批次持有 forward proxy 更新锁的共享 guard，从读取之前一直保留到远端接受为止；更新要等所有这些 guard 释放，这保证了远端不会在收到某个较早批次之前先收到针对同一批点的更新。第二，最后一批是"收尾栅栏"：它只在其他所有批次都被接受之后才发送，并且要求远端等它完全应用。由于它排在最后，等它应用完成就等于等前面所有批次都落地——这是一个用单个批次代替逐批等待的收敛技巧。reader 与 sender 用 `tokio::try_join!` 汇合，reader 通过 `mpsc::channel(TRANSFER_READ_AHEAD_BATCHES)` 提前读两批，sender 用 `buffer_unordered(TRANSFER_PARALLEL_SENDS)` 并行发两批，让本地存储与网络同时保持忙碌，而不是轮流等待其中一个。

`TRANSFER_BATCH_SIZE = 100` 决定了每批的点数，`TRANSFER_READ_AHEAD_BATCHES = 2` 与 `TRANSFER_PARALLEL_SENDS = 2` 决定了流水线深度。这三个常量都很小，说明 qdrant 在流式迁移上偏向"小步快跑"：批次小则单批失败重传的代价低，流水线浅则乱序窗口可控、内存占用有界。

### 第十四步：进度是怎么记账的

`TransferTaskProgress` 是传输任务的进度账本。`transfer_batches` 里的 `record_progress` 闭包把每批的 `read_duration` 与 `send_duration` 分别累加进 `total_read` 与 `total_send`，再调 `set_batch_durations` 记进进度对象；同时用 `add(result.count)` 累加已传点数。这样进度报告能把时间拆成"本地读"与"远端发"两部分——排障时一眼能看出瓶颈在本地磁盘还是网络。`transfer_snapshot` 与 WAL delta 也各自更新这个对象，只是阶段不同（快照的恢复进度走目标侧的 `RecoveryProgress`）。把进度做成共享的 `Arc<Mutex<...>>`，让传输驱动与任务池看到同一份账，是这类长任务可观测性的基础。

### 第十五步：WalDelta 的孤儿点覆盖为什么不带时钟

`overwrite_points` 是 WalDelta 独有的收尾步骤，机制很微妙。它把一批点用本地版本覆盖到远端：本地有的点 upsert 过去，本地没有的点 delete 掉。关键在于这些批次**不带 clock tag，而且必须不带**——源码注释解释：远端在自己的 WAL 里保留着那些改动过这些点的"孤儿操作"（orphan operations），位置在这些无标记批次之前。后续从远端发起的 WAL delta 迁移碰到这些无标记记录时会失败，这个失败是**故意的**：它阻止把孤儿操作当作正常增量再传播到别的副本。也就是说，覆盖批次用"无时钟标记"这个信号，把一段历史明确划成"不可再复制"，避免脏数据跨副本扩散。`OVERWRITE_BATCH_SIZE = 100` 与记录流共用同样的批量粒度，每批持有 proxy 更新锁的共享 guard，保证远端在批次之后收到的更新不会被批次覆盖回去。

### 第十六步：共识确认的重试纪律

`ShardTransferConsensus` 的 `start_shard_transfer_confirm_and_retry`、`restart_shard_transfer_confirm_and_retry`、`commit_read_hashring_confirm_and_retry`、`commit_write_hashring_confirm_and_retry` 都是同一个模式：循环 `CONSENSUS_CONFIRM_RETRIES` 次，每次提议后等确认，成功就 break，失败就 sleep `CONSENSUS_CONFIRM_RETRY_DELAY` 再来。这些接口反复强调一个警告——"只提交提议，不保证共识真的跨集群应用"——所以调用方必须用 confirm-and-retry 变体来把"提议成功"变成"确认生效"。传输的启动、重启、中止、读写环提交全部走这套带确认的包装，重试次数与间隔是全局常量。这解释了为什么切主不是一个瞬间动作：`WaitingConsensus` 阶段等的就是这些确认在所有节点上落稳。

### 第十七步：WalDelta 恢复点解析的五段流水线

`transfer_wal_delta` 把差值传输拆得比其他手法更细，逐段推进 `TransferStage`：第一段向远端 `shard_recovery_point` 请求它已有的时钟恢复点——这是差值的起点，拿不到就报 service error。第二段 `replica_set.wal_version()` 取本地下一个 WAL 版本号 `next_wal_version`，再调 `resolve_wal_delta` 用恢复点解析出 `ResolvedWalDelta { version, orphan_point_ids }`，前者是差值该从哪个版本开始，后者是被孤儿操作改动、需要事后覆盖的点集。这里有个精巧的兜底：若解析出的 `version` 为空（远端其实已是最新、差值为空），代码用 `version.or_else(...)` 回退到 `next_wal_version`，目的是让之后进来的新更新仍走队列转发而不丢失——源码注释直接链接到 issue #5271。第三段 `queue_proxify_local` 把本地片设成队列代理并从 `wal_delta_version` 开始转发，`queue_proxy_flush` 把差值刷过去。第四段 `recovered_switch_to_partial_confirm_remote` 经共识把远端切到 Partial，再把队列代理转成 forwarding proxy 补发这期间新到的记录。第五段才是有无孤儿点的分支：若 `orphan_point_ids` 非空，进入 `OverwritingPoints` 阶段调 `overwrite_points` 覆盖，最后 `wait_for_state` 等目标落到 Partial 才算这一程走完。这段流水线说明 WalDelta 的"快"是建立在精细的多阶段状态推进上的——任何一个状态没等到，差值是不会算作传输完成的。

### 中止与回退

`abort_shard_transfer` 走 `abort_shard_transfer_scoped`：先停任务，再按状态处理目标副本。resharding 传输失败时故意不改目标状态——整场 resharding 会回滚，所有副本变更一起丢弃；sync 传输把目标设成 `Dead`；普通非 sync 传输直接 `remove_peer(transfer.to)` 摘掉目标。`register_abort_transfer` 清理 holder 登记。回退的要点是：源片始终保留到确认成功才删，所以中止不会丢数据。resharding 还有 `abort_shard_transfer_and_resharding_scoped`，先中止 resharding 再中止传输，顺序被明确写成"resharding 先、transfer 后"，避免互相干扰。

<figure class="wiki-viz" data-viz="qdrant-shard-transfer-fork" data-kind="flow-chart" data-title="增量追平才切主、WalDelta 失败回退、中止保留源片的判定分叉"></figure>

## 一次操作里数据怎么变

以把分片 7 的一份副本从节点 3 迁到节点 4（Snapshot 手法、非 sync）为例，看数据形态怎么变。

| 步 | 节点 3（源） | 节点 4（目标） | 副本集登记 |
|---|---|---|---|
| 0 | 源片 Active，服务读写 | 无此分片 | 7 的副本 = {1,2,3} |
| 1 | 建代理，冻结快照视图 | 建空 LocalShard，Recovery | 登记传输进行中 |
| 2 | 打 tar，含时间点 T 的数据 | 下载 tar（Downloading） | 目标不可读 |
| 3 | 解包恢复（目标 Restoring） | 得到 T 时点全量 | 目标仍 Recovery |
| 4 | 新写进代理队列 | — | 源仍服务 |
| 5 | FlushingQueue 补发队列 | 追到 T 之后的版本 | 提议 Recovery→Partial |
| 6 | 共识确认 Partial→Active | 目标 Active | 副本 = {1,2,4} |
| 7 | remove_local 删源 | 正常服务 | 副本 = {1,2,4} |

第 1 步里"先建空分片、设为 Recovery"是关键：节点 4 从一开始就不是 Active，即使它已经有了一个LocalShard 对象，查询也不会路由过去。第 3 步恢复完成后目标拿到的是时间点 T 的完整数据，但 T 之后的新写只在源片的代理队列里——所以第 5 步的 FlushingQueue 不可省略，否则节点 4 会永久落后一段。

### 双份并存为什么不打架

第 1 步到第 6 步之间，节点 3 和节点 4 上都有分片 7 的数据。它们不会冲突的原因是状态分层：源是 Active（真相源），目标是 Recovery/Partial（追赶者）。读请求只路由到 Active 副本；写请求经 `WriteOrdering` 选主后由主驱动，目标的更新是传输流程补发的，不是独立写入。到切主那一刻，目标已经是 Active、源被移除，两个状态瞬间交换，没有"两份都当主"的窗口。

### WalDelta 失败的一次回退

若改用 WalDelta，第 2 步之前会先比对两节点时钟。假设节点 4 的恢复点时钟在节点 3 的 WAL 里找不到对应记录（差值无法计算），`transfer_wal_delta` 返回错误。`transfer_shard` 捕获后打 warn，调 `transfer_shard_fallback_default`，用默认方法（Snapshot）重启整个传输——目标从 Recovery 重新走 Downloading/Unpacking/Restoring。源副本全程没删，回退零数据损失。

### 中止时源片的保留

若在第 3 步节点 4 磁盘写满，恢复失败，传输被中止。`abort_shard_transfer_scoped` 对非 sync 传输调 `remove_peer(4)` 摘掉目标，节点 3 的源片仍是 Active、数据完整。整个集群回到迁移前的状态，只是少了一个不成功的目标副本。这正是"源片留到最后才删"这条纪律的价值。

<figure class="wiki-viz" data-viz="qdrant-shard-transfer-timeline" data-kind="timeline-gantt" data-title="全量快照传输与增量追赶重叠的时间轴、末段渐短的推进"></figure>

## 关键取舍

**快照 vs 记录流 vs 差值。** Snapshot 传输量与数据量成正比、与更新频率无关，但要打 tar、占临时磁盘、恢复期不可读；StreamRecords 细水长流、可并行发送，但批次多、协议开销大；WalDelta 最快，但要求时钟可比对且差值小，失败要回退。默认选 Snapshot 是稳妥选择——大多数场景数据量与更新频率下它最可预测。

**双份并存 vs 停机迁移。** 全程源片在线服务，目标在后面追，客户端无感。代价是迁移期要维护代理队列、状态分层、共识确认这一整套机制，比"停机拷一遍"复杂得多。换来的是在线服务不中断——这是数据库级迁移的基本盘。

**源片留到最后 vs 提前删。** `sync` 与非 sync 传输都把源片保留到 `finish_shard_transfer` 才处理，中止时源片始终在。代价是迁移期两份数据占双份磁盘。用空间换可回退性——宁可多占一份磁盘，也不要中断后无法恢复。

**resharding 统一收口 vs 单次独立切主。** resharding 的多个传输失败时保持目标状态不变，等整场回滚；普通迁移各自独立切主。前者保证重分片这个多片工程的原子性，后者让单次迁移能独立完成。同一个 `finish_shard_transfer` 用 `is_resharding()` 分支承载两种语义。

## 边界与常见误解

- **以为迁移是停机拷贝，其实全程在线双份并存。** 源片保持 Active 服务，目标以 Recovery/Partial 状态在后面追，读只认主，切主瞬间完成交接。
- **以为四种手法都走同一条数据路径，其实由 `transfer_shard` 的 match 分派到四个函数。** Snapshot 打 tar、StreamRecords 分批流、WalDelta 补差值、ReshardingStreamRecords 带 resharding 语义，各有独立实现。
- **以为 WalDelta 失败就整场报错，其实会回退到默认方法重来。** `transfer_shard_fallback_default` 用 Snapshot 等默认手法重启，源片全程保留，回退不丢数据。
- **以为目标副本建出来就能被读到，其实初始状态是非 Active。** `initial_replica_state_for_transfer` 给 Recovery/Partial/Resharding，源码还特意把已有 Active 的目标强制设回非 Active。
- **以为切主就是改个状态，其实还要共识确认与源片清理。** `recovered_switch_to_partial` 带 confirm-and-retry（3 次、1 秒），`finish_shard_transfer` 才设 Active 并按 sync/resharding 决定删不删源。
- **以为中止会把目标标记死，其实普通传输直接 remove_peer。** 只有 sync 传输把目标设 Dead；resharding 传输失败则故意不动状态，交给整场回滚。
- **以为 `ShardTransfer` 决定搬哪些点，其实它只负责搬。** 归属变化由 `HashRing` 决定，传输按给定的源/目标分片搬整片；两者职责分离。虽然结构里有 `filter` 字段可限定搬运范围，但"哪片归谁"始终是环说了算，filter 只是片内的二次筛选。
- **以为 method 为空会自动选一个，其实在 1.18+ 集群里这是错误。** 所有节点都 ≥1.18 时，协调节点提交前必须填 method，缺失会被 `start_shard_transfer` 拒绝为 service error，只有混合旧集群才回退到 legacy 默认。
- **以为 `sync` 只影响写入顺序，其实它决定源片去留。** `sync=true` 的复制式迁移保留源片，只有非 sync 的搬家式迁移才在切主后 `remove_local`/`remove_remote`，这是"复制一份"与"整片搬家"的分界。
- **以为中止会让目标状态一律失效，其实分三种。** sync 传输设目标 Dead，普通非 sync 传输直接 `remove_peer`，resharding 传输保持状态不动交给整场回滚——一刀切理解会误判回退后的集群状态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/shards/transfer/mod.rs` | `ShardTransferMethod` | 四种搬运手法与 `is_resharding` |
| `lib/collection/src/shards/transfer/mod.rs` | `TransferStage` | 九个粗粒度阶段骨架 |
| `lib/collection/src/shards/transfer/mod.rs` | `RecoveryStage` | 目标恢复期的下载/解包/应用三段 |
| `lib/collection/src/shards/transfer/driver.rs` | `transfer_shard` | 按方法分派到四种传输函数 |
| `lib/collection/src/shards/transfer/driver.rs` | `MAX_RETRY_COUNT` | 共识确认重试上限 3 |
| `lib/collection/src/collection/shard_transfer.rs` | `start_shard_transfer` | 选方法、定初始状态、建目标分片 |
| `lib/collection/src/collection/shard_transfer.rs` | `finish_shard_transfer` | 切主 Active 与源片删除/保留 |
| `lib/collection/src/collection/shard_transfer.rs` | `abort_shard_transfer` | 中止回退，保留源片 |
| `lib/collection/src/shards/transfer/stream_batches.rs` | `transfer_batches` | 记录流的读 ahead + 并行发送 |
| `lib/collection/src/shards/transfer/snapshot.rs` | `transfer_snapshot` | 整片快照 tar 传输与恢复 |
| `lib/collection/src/shards/transfer/wal_delta.rs` | `transfer_wal_delta` | WAL 差值补齐 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`shards/transfer/` 与 `collection/shard_transfer.rs`，本页所有符号的出处。
- [Qdrant 官方文档：分片转移](https://qdrant.tech/documentation/guides/distributed_deployment/#shard-transfer)：迁移的触发方式与三种方法的选取。
- [Qdrant 博客：Shard transfer methods](https://qdrant.tech/blog/shard-transfer-methods/)：Snapshot/StreamRecords/WalDelta 的设计动机与性能对比。

## 与主核 / AI 的关系

主核（`engine/db/`）是单机内核，没有跨节点整片迁移，但"在线搬家 + 状态分层 + 追平切换"是任何有状态系统做数据重分布都要回答的问题。对照这一页，六条工程启示：

1. **迁移要状态分层，不要瞬时切换。** 目标从 Recovery/Partial 起步、追平后才 Active，让"半片"不会被误读。agent 做在线配置或数据迁移时，也要给新实例一个明确的"追赶中"状态，而不是建好就上线。
2. **源留到最后才删，保证可回退。** 任何中断都能回到迁移前状态，用双份磁盘换零数据损失。agent 做文件/状态替换时，先写新的、验证后再删旧的，别反过来。
3. **快手法要有回退路径。** WalDelta 失败自动降级到 Snapshot，让优化手段的失败不阻塞主流程。给 agent 设计多策略执行时，快路径失败应回退到稳妥路径，而不是整体失败。
4. **顺序不变量要写进并发控制。** 批次持有 proxy 更新锁的 guard，保证远端不会先收到新更新。agent 并行发送任务时，也要用显式守卫维护因果顺序，别依赖"通常不会乱序"。
5. **决策与执行分离。** HashRing 决定搬什么、ShardTransfer 负责怎么搬、共识决定何时切主。让 agent 的规划层与执行层解耦，每层只回答一个问题。
6. **原子性边界要明确。** resharding 的多片传输失败时整场回滚、普通传输各自收口。给 agent 设计批量操作时，要说清"哪些一起成功、哪些可独立成功"，否则失败恢复会没有一致的标准。
