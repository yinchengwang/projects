---
project: qdrant
feature: resharding-shard-count-change
title: Resharding重分片：片数中途增减
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/collection/resharding.rs
    symbols: [start_resharding, commit_read_hashring, commit_write_hashring, finish_resharding, abort_resharding, AbortReshardingScope]
  - path: lib/collection/src/shards/resharding.rs
    symbols: [ReshardState, ReshardingStage, ReshardKey, MigratingPoints, ReadHashRingCommitted, WriteHashRingCommitted]
  - path: lib/collection/src/hash_ring.rs
    symbols: [HashRingRouter, HashRing, start_resharding, get, is_in_shard, HASH_RING_SHARD_SCALE]
  - path: lib/collection/src/shards/shard_holder/resharding.rs
    symbols: [set_resharding_state, commit_read_hashring, commit_write_hashring, split_by_mode, revert_resharding_hashring, hash_ring_filter]
  - path: lib/collection/src/shards/shard_holder/routing.rs
    symbols: [split_by_shard, select_shards]
  - path: lib/collection/src/operations/cluster_ops.rs
    symbols: [ReshardingDirection]
---

# Resharding重分片：片数中途增减

## 先讲个场景

一个集合建的时候定了 3 个分片，跑了大半年，数据量从几百万涨到几十亿。单分片磁盘吃紧、查询延迟抬头，运维决定把片数从 3 加到 4。看起来只是"多加一个分片"，但问题在于：分片是按 `HashRing` 哈希环把点分散出去的，片数从 3 变 4 意味着原来落在某一片上的相当一部分点，按新环应该落到新片上去。这些点必须被真实搬走，否则新环一生效就会有一批点"查不到"。

更难的是，这几十亿点所在的集合一直有人在写。你不可能停下来搬完再恢复——迁移要跑几十分钟甚至几小时，期间每一秒的新写入都必须同时反映到旧归属和新归属，否则要么丢写、要么读到旧归属上的陈旧副本。迁移还没结束时如果有人查询，同一个点在新旧两环里各有一个归属，读取必须给出一个一致的答案，不能一会儿命中旧片、一会儿命中新片。

再往下想一层：整个过程必须能被中途打断并安全回退。节点可能宕机、传输可能失败、进程可能在任意一步崩溃重启。如果搬了一半就失败，集合必须回到"还是 3 个分片、数据完好、读写如常"的原状，而不是卡在一个"4 个分片但有一半点没搬"的中间态。反过来，如果成功走到最后，收尾必须原子——不能出现"片数配置已经改成 4、但新片目录还没建好"这种一重启就崩的状态。

qdrant 把这件多阶段大工程叫做 `Resharding`。它由 `ReshardState` 记录进度，用 `ReshardingStage` 把流程切成三个有序阶段，靠 `HashRingRouter` 的 `Single`/`Resharding` 两态切换完成归属变化，用批量 `ShardTransfer` 搬运受影响的数据，迁移期按新旧环双写，全部迁移与确认完成后才把环切到新环、删掉旧片。这一页就把这套机制从状态机、哈希环双归属、双写拆分到失败回退逐段拆开。

<figure class="wiki-viz" data-viz="qdrant-resharding-stages" data-kind="step-machine" data-title="从 MigratingPoints 到双写确认再到删旧片：重分片的状态机推进"></figure>

## 一句话职责

`Resharding` 在集合生命周期中途改变分片数：`HashRingRouter` 先构造 `Resharding{old,new}` 双环，批量 `ShardTransfer` 把归属变化的点搬到新片，迁移期按阶段把写操作拆成"写全部"与"只写已存在"两路实现新旧双写，待读环、写环依次提交后把环收敛到 `Single(new)`，最后删掉旧片并清空状态；任一步失败则整场回退到旧环，且每一步幂等、状态最后清空以支持崩溃重放。

## 机制是什么

### 分片数变化本质是哈希环的归属重算

集合的分片归属不是一张静态表，而是 `HashRing` 哈希环：每个点按稳定哈希落到环上的某个虚拟位点，再映射到具体分片。`HASH_RING_SHARD_SCALE` 固定为 100，表示每个分片在环上铺 100 个虚拟位点，让分布更均匀。分片数从 3 变 4，等价于往环里加入一个新分片节点——新节点会"抢走"环上相邻区段里的点，这些点原来属于旧分片，现在按新环属于新分片。`ReshardingDirection` 有两个方向：`Up` 是加片（`old.remove(shard)` + `new.add(shard)`），`Down` 是减片（`old.add(shard)` + `new.remove(shard)`）。

这里的关键不是"算出一个新环"，而是"在切换期间同时持有两个环"。`HashRingRouter` 专门为此设计了 `Resharding { old, new }` 变体：它同时保存旧环和新环，让系统在过渡期能同时看到两套归属。等切换完成，`commit_resharding` 把 `*self = Single(new.clone())`，双环才塌缩成单环。

### 三阶段状态机把切换切成不可跨越的有序门槛

`ReshardingStage` 是一个**有序**枚举（`Ord` 派生），只有三档，且注释明确"Cluster Manager 依赖这些序列化值和含义，避免破坏性改动"：

1. `MigratingPoints`（默认）：正在搬点，此时新片还在后面追数据。
2. `ReadHashRingCommitted`：读环已经切到新环，读请求按新归属走，但写还要照顾旧归属。
3. `WriteHashRingCommitted`：写环也切到新环，双写结束，环可以塌缩成单环。

三档的顺序是硬约束：`commit_read_hashring` 用 `check_stage(MigratingPoints)` 校验当前必须停在搬点阶段才能推进；`commit_write_hashring` 用 `check_stage(ReadHashRingCommitted)` 校验读环已提交。中间态被编码成阶段序号，而不是散落的布尔标记——这一设计让"阶段能否推进"变成一次枚举比较，也让崩溃重放变得可以判断："当前阶段 >= 目标阶段" 就说明这一步已经应用过，直接跳过。

### 双环的"并集读取"与"新环判定"分工明确

`HashRingRouter::get` 在 `Resharding` 态把 `old.get(key)` 和 `new.get(key)` 链起来再去重（`dedup`）——同一个点在新旧环里可能落到同一个分片，只保留一份。所以过渡期一个点可能命中**两个**分片：一个旧归属、一个新归属。这正是"双归属"的名字来源。

与 `get` 不同，`is_in_shard` 在 `Resharding` 态只看 `new` 环（注释写明"in case of resharding, the new hashring is checked"）。也就是说：判断"这个点最终属于哪片"用新环，而"这个点现在可能在哪片"用并集。两个函数分工不同，前者服务于写入归属判定的收敛方向，后者服务于迁移期不漏读。

`hash_ring_filter` 又是第三种取法：在 `Resharding` 态，它挑节点数**更多**的那个环（`new.len() > old.len()` 取 new，否则取 old）来构造 `HashRingFilter`。这个过滤器服务于 `split_by_mode` 的点集拆分——选出"该搬到目标片的点"。

### 读环与写环分步提交，是双写正确性的支点

为什么读环和写环要分两次提交，而不是一次切完？因为读写对"新归属"的可接受时机不同：

- 读环一旦切到新环，查询就开始按新归属去新片找点。这**必须**发生在新片已经通过 `ShardTransfer` 追平数据之后，否则查新片会查不到刚搬过去的点。所以 `commit_read_hashring` 之前，先把受影响旧片标记为需要清理（invalidate clean state），再推进阶段。
- 写环切到新环之前，写操作必须同时落到旧归属和新归属（双写），保证正在迁移的点在两边都不丢。写环提交后，`set_resharding_state` 在阶段 `>= WriteHashRingCommitted` 时调用 `ring.commit_resharding()`，把双环塌成单环，双写结束。

这个"先切读、后切写"的顺序，使得任何时刻都不会出现"读到还没数据新片"或"写只落了新片而旧片上的副本没同步"的窗口。

### 搬运用批量 ShardTransfer，而不是单条复制

点的迁移不是逐条 `upsert`，而是复用既有的 `ShardTransfer` 机制，方法为 resharding 专用的 `ReshardingStreamRecords`（`is_resharding()` 返回 true）。上一页 f69 讲过的 Snapshot/StreamRecords/WalDelta 四种手法在这里收敛成一种流式搬运：因为有新旧双环兜底，搬运期的新写由双写覆盖，所以不必像独立副本迁移那样纠结全量快照与 WAL 差值的权衡。所有与本场 resharding 相关的传输可以用 `get_transfers(|t| t.is_related_to_resharding(&key))` 一次性找出，便于回退时批量中止。

### 幂等与"状态最后清"是贯穿全局的纪律

`finish_resharding` 与 `abort_resharding` 的文档注释都明确写着："Every step is idempotent, and resharding state is cleared *last*"。这句话是整套机制的稳定性支点：只要持久化的 `ReshardState` 还在，任何一步崩溃后重放都会重新走到同一个结果——每一步要么已经做过（跳过），要么重做一遍（结果相同）；只有当状态最后被清掉，重放才会变成彻底的 no-op。这个"门闩"设计让分布式共识层的重放天然安全，不需要额外的事务日志。

### 它不解决什么

`Resharding` 不决定"该往哪个节点放新片"——那是集群管理与分片分布的职责。它不做负载均衡的触发决策——加片减片由运维或容量策略发起。它不负责把点从磁盘物理擦除——删的是副本登记与本地分片对象，磁盘文件由后续清理处理。它也不替代副本迁移 f69——那是"同一分片换节点"，本页是"分片总数改变"。它更不负责集群配置如何经共识达成一致——那是 f72 要讲的 Raft 状态机的事。

<figure class="wiki-viz" data-viz="qdrant-resharding-dual-ring" data-kind="graph-relate" data-title="过渡期同一个点在新旧两环各有一个归属，get 取并集、is_in_shard 只看新环"></figure>

## 数据结构长什么样

### ReshardState：一场重分片的全部持久化进度

`ReshardState` 是重分片唯一需要持久化到集群状态里的结构，字段如下：

| 字段 | 类型 | 语义 |
|---|---|---|
| `uuid` | `Uuid` | 本场重分片任务唯一标识，重放时用它判断"是不是同一场" |
| `peer_id` | `PeerId` | 发起节点 |
| `shard_id` | `ShardId` | 目标分片：Up 时是新建的片，Down 时是要删的片 |
| `shard_key` | `Option<ShardKey>` | 自定义分片键；自动分片下为 `None` |
| `direction` | `ReshardingDirection` | `Up` 或 `Down` |
| `stage` | `ReshardingStage` | 当前阶段，随流程推进而变 |

`ReshardState::new` 把你传入的 uuid/direction/peer/shard/key 组装起来，并把 `stage` 固定初始化为 `MigratingPoints`。`matches(&ReshardKey)` 逐一比较 uuid、direction、peer_id、shard_id、shard_key 五个字段——注意它**不比较 stage**，所以同一场重分片在不同阶段都能被识别为"同一个任务"，而 stage 的推进不影响任务身份。`key()` 方法则反过来把 state 去掉 stage 转回 `ReshardKey`。

### ReshardingStage：有序三档

```rust
#[derive(Copy, Clone, Debug, Default, Eq, PartialEq, Ord, PartialOrd, ...)]
pub enum ReshardingStage {
    #[default]
    MigratingPoints,
    ReadHashRingCommitted,
    WriteHashRingCommitted,
}
```

`Ord`/`PartialOrd` 的派生不是装饰——`check_stage` 与 `commit_*` 大量使用 `state.stage >= ReshardingStage::XXX` 这种比较来判断"是否已达或越过某阶段"。序列化用 `snake_case`，对应三个字符串 `migrating_points`、`read_hash_ring_committed`、`write_hash_ring_committed`。注释警告这是一个有序枚举且被 Cluster Manager 依赖，不能改动其含义——这说明阶段值本身已经写进了集群状态的持久化格式。

### ReshardKey：任务的身份

`ReshardKey { uuid, direction, peer_id, shard_id, shard_key }` 是发起一场重分片时的输入，也是后续所有 `commit_*`/`finish`/`abort` 调用的定位符。它的 `debug_assert_targets_last_shard(shard_number)` 钉住一条自动分片不变式：重分片永远针对**最后一个**分片 id，`shard_number` 必须等于 `shard_id` 或 `shard_id + 1`，否则会"silent corrupt the count via the id-derived shard_number update"。这是因为片数更新不是递减计数，而是按目标片 id 推导出来的（详见后文），所以必须保证目标是末片。

### HashRingRouter：单环与双环的两态

```rust
pub enum HashRingRouter<T = ShardId> {
    Single(HashRing<T>),
    Resharding { old: HashRing<T>, new: HashRing<T> },
}
```

`start_resharding(shard, direction)` 负责从单环进入双环：先把 `Single(ring)` 克隆成 `Resharding{old: ring.clone(), new: ring.clone()}`（两环起初完全一样），再按方向做差——Up 时 `old.remove(shard)` + `new.add(shard)`，Down 时反过来，且 `assert!(new.len() > 1)` 防止删掉最后一个分片。`commit_resharding` 把双环塌成 `Single(new.clone())`。`abort_resharding` 则反向把这个差撤销。

`add(shard)` 在双环态有特殊处理：只有当新旧环都不含该分片时才同时往两环加，避免破坏"Up 时 new 多一片、Down 时 old 多一片"的不变式。

### AbortReshardingScope：崩溃重放的"我来处理"标记

`AbortReshardingScope` 有两个 `Option` 字段：`skip_replica: Option<(ShardId, PeerId)>` 和 `skip_transfer: Option<ShardTransferKey>`。它解决的是一个很隐蔽的重放问题：`SetReplicaState(Dead)` 和 `Transfer::Abort` 这类共识操作，本身也负责判断"是否要中止重分片"，判断依据正是 resharding abort 会改的那份状态。如果 abort 先改了状态然后进程崩溃，重放时这些操作会看到"已改"的状态而跳过自己的步骤，导致某些步骤永久不应用。所以调用方用这个 scope 告诉 abort："这两个状态更新我自己最后来做，你别碰"——保证重放时能重新跑完整条操作链。

### OperationsByMode：双写的两路拆分结果

`split_by_mode` 返回 `OperationsByMode { update_all, update_only_existing }`：

- `update_all`：写全部相关分片（双写）。
- `update_only_existing`：只写"已经有这个点"的分片。

当一条更新里的点全都属于目标片、`target_point_ids.len() == point_ids.len()` 时，整条操作走 `update_only_existing`；一个都不属于时走 `update_all`；部分属于时用 `retain_point_ids` 按点集拆成两条——不属于目标片的点进 `update_all`，属于的进 `update_only_existing`。这个拆分让"迁移中的点写两边、未迁移的点只写原片"得以在一条批量更新里同时表达。

## 怎么实现的

### 第一步：start_resharding 建新片、改配置、落状态

`Collection::start_resharding` 是入口。它先拿 `shards_holder` 的写锁，调 `check_start_resharding` 做校验（自动分片不能带 shard key、自定义分片必须带 shard key、已有其他重分片在跑则报错、Down 不能删最后一片等）。校验通过后分三种情况：

1. **Up 且目标片尚不存在**：`create_replica_set` 建一个新副本集，初始 `ReplicaState` 设为 `Resharding`（不是 `Active`），这样新片在追平前不会对外服务。
2. **Down**：不建片，目标片已经存在，只是要被搬空后删除。
3. **重放场景**：Up 但 `contains_shard` 已为真——说明上次已经建过片（可能崩在建目录与落状态之间），这时不再重建，避免抹掉已有数据。

接着调 `start_resharding_unchecked`：它拿当前环克隆成 `previous_ring`，必要时 `add_shard` 注册新片，然后 `set_resharding_state(Some(ReshardState::new(...)))`。这里有一个关键的失败回滚：如果状态持久化失败，它把 `self.rings.insert(shard_key, previous_ring)` 恢复原环——因为注册新片已经改了路由，状态没落盘就必须让更新继续打到原来持有数据的分片。

最后，Up 场景还要更新 `shard_number`：自动分片下把片数设成 `shard_id + 1`（不是自增，而是按 id 推导，保证重放收敛到同一值），并 `config.save`。自定义分片不改持久化片数。

### 第二步：set_resharding_state 把阶段翻译成环形态

`ShardHolder::set_resharding_state` 是"状态 → 环"的翻译器，也是全页最值得逐行读的函数。给定 `Some(state)`，它：

1. `get_ring` 确保该 shard key 的环存在。
2. 从**已注册分片**重建一个单环（不是沿用当前环），遍历 `self.shards.keys()`，把属于该 shard key 的分片都加进去。注释解释这是为了"replay does not start scale-down on an already reduced ring"——崩溃重放时不能基于已经缩小过的环再缩一次。
3. `ring.start_resharding(state.shard_id, state.direction)` 把单环变成带差的双环。
4. 如果 `state.stage >= WriteHashRingCommitted`，立刻 `ring.commit_resharding()` 把环塌成单环。
5. 写持久化状态，成功后 `self.rings.insert(key, ring)`。

第 3、4 步合起来意味着：阶段直接决定环形态——`MigratingPoints` 和 `ReadHashRingCommitted` 是双环，`WriteHashRingCommitted` 是单环。`set_resharding_stage` 只是改 state 里的 stage 再调 `set_resharding_state`，所以推进阶段与重建环形态是一次原子操作。

### 第三步：HashRing 双环的 get 让一个点落到两个分片

`HashRingRouter::get` 在双环态把 `old.get(key)` 与 `new.get(key)` 串起来再去重。假设原来 3 片、点 P 属于片 1，加片后新环把 P 划给新片 4。过渡期对 P 调 `get` 会返回 `{片1, 片4}`——两个分片都会被选中参与操作。这就是"双归属"在数据面的体现：写入时两边都写，读取时按 `is_in_shard`（只看新环）判断哪个是最终归属。

`is_in_shard` 的注释写得很直白："In case of resharding, the new hashring is checked." 它用新环的 `ring.get(key) == Some(&shard)` 来判断点是否属于某片。所以在整个过渡期，"最终归属"始终是新环说了算，旧环只是"点当前还可能在这里"的兜底。

### 第四步：批量 ShardTransfer 把归属变化的点搬到目标片

搬运本身复用 `ShardTransfer`，方法为 `ReshardingStreamRecords`。搬哪些点由 `resharding_filter()` 决定：它取 `resharding_state` 里的 shard_id，调 `hash_ring_filter(shard_id)`；后者在双环态挑节点数更多的那个环构造 `HashRingFilter`。`HashRingFilter::check(point_id)` 判断一个点是否该被搬到目标片。

传输是批量的：一次 resharding 会为多个相关分片各起一条 transfer，统一在 `get_transfers(|t| t.is_related_to_resharding(&key))` 里管理。搬运期目标片是 `Resharding` 或 `ReshardingScaleDown` 状态，不对外服务，只管追数据。这也解释了为什么 start_resharding 时 new replica 初始状态就是 `Resharding`——它从一开始就是"影子"，追平前不会被读到。

### 第五步：split_by_mode 实现迁移期的双写拆分

这是双写的核心。`split_by_mode(shard_id, operation)` 先判断当前点在这场 resharding 里是接收方还是发送方：

- **receiver**：Up 时是目标片，Down 时是非目标片（接收搬来的点）。
- **sender**：与 receiver 相反。

然后按阶段决定要不要拆：

- receiver 在 `MigratingPoints` 阶段，且操作不是 `upsert`：拆。因为这些点正在被搬入，非 upsert 的更新（delete、update 等）必须同时作用到旧副本与新副本。
- sender 在 `>= ReadHashRingCommitted` 阶段且方向为 Up：拆。因为读环已切、写环未切，sender 上的点正在迁出，需要双写覆盖。

拆的方法就是前面讲的 `target_point_ids` 三分法：`resharding_filter` 判断每个点是否目标点，全是的走 `update_only_existing`，全否的走 `update_all`，部分是的拆成两条。注意 delete 操作被显式排除（"There's no point splitting delete operations"），因为删了就删了，双写没有意义；`upsert` 在 receiver 的 MigratingPoints 阶段也被排除——upsert 会整条重写点，交给搬运流程去覆盖即可。

### 第六步：commit_read_hashring 切读环并让旧片失效

`commit_read_hashring` 做两件事。第一件事是幂等与阶段推进：如果没有 resharding 在跑、或阶段已达 `ReadHashRingCommitted`，打日志直接返回 `Ok(())`；否则 `shards_holder.commit_read_hashring` 校验必须停在 `MigratingPoints`，然后把阶段推进到 `ReadHashRingCommitted`。

第二件事是失效清理：按方向调 `invalidate_clean_local_shards`——Up 时把旧环 `old.nodes()` 上的本地分片标记为"需要清理"（因为点已经从这些片搬出，它们含有的点不再与自己归属相符），Down 时把即将被删的 `resharding_key.shard_id` 标记失效。这一步在集合层完成，让后续本地清理任务知道哪些片要重扫。

### 第七步：commit_write_hashring 切写环，环塌缩成单环

`commit_write_hashring` 同样先做幂等判断（阶段已达 `WriteHashRingCommitted` 就跳过），然后校验当前必须停在 `ReadHashRingCommitted`，把阶段推进到 `WriteHashRingCommitted`。这一步的副作用发生在 `set_resharding_state` 里：因为阶段现在 `>= WriteHashRingCommitted`，重建出来的环会立刻 `commit_resharding()` 塌成 `Single(new)`。从此读写都按新环走，双写结束。

三阶段的设计在这里收口：读环先在阶段 1→2 切，写环在阶段 2→3 切，环在阶段 3 塌缩。任何阶段都不会跨越——`check_stage` 保证只能顺序推进。

### 第八步：finish_resharding 删旧片并清状态

`finish_resharding` 先 `check_finish_resharding`：`Proceed` 继续，`NoOp` 直接返回（说明状态已清或换了一场新的）。然后：

1. **Down 方向**：`remove_shard_from_key_mapping` 解除片 id 到 shard key 的映射；把 `shard_number` 设成 `shard_id`（被删片的 id，而不是递减当前计数，保证重放幂等）并 `config.save`——注意顺序：**先改配置再删目录**，否则崩溃后会留下"配置指向已删目录"的状态，启动时 panic；最后 `drop_and_remove_shard` 删片。
2. **最后一步**：`clear_resharding_state(&key)` 清状态。

注释反复强调状态最后清：崩溃在清状态之前，重放会重跑所有步骤且结果相同；崩溃在清状态之后，重放发现没有匹配状态，整场 no-op。Up 方向的 finish 不删片——新片在 start 时就建好并一直在服务，finish 只需清状态；片数在 start 时已经更新。

### 第九步：abort_resharding 八步回退到旧环

失败时 `abort_resharding` 把一切撤销，共八步：

1. 失效受影响本地分片的 clean 状态（Up：新建的目标片；Down：router 节点集）。
2. Down 方向把 `ReshardingScaleDown` 状态的副本 `set_replica_state(Active)` 恢复（跳过 scope 里指定留给调用方的副本）。
3. Down 方向 `scale_down_cleanup_points` 删掉本场搬过去的点。
4. `revert_resharding_hashring` 把双环回退成单环（对目标片与方向做 `abort_resharding`）。
5. Up 方向把 `shard_number` 设回 `shard_id`（回滚 start 时的加片），先改配置。
6. Up 方向 `scale_up_drop_target_shard` 删掉新建的目标片。
7. `get_transfers` 找出本场所有传输，逐个 `abort_shard_transfer`（跳过 scope 指定的那条）。
8. `clear_resharding_state` 最后清状态。

八步全部幂等，"状态最后清"的门闩同样适用。第 2、7 步与 `AbortReshardingScope` 配合，解决前面讲的崩溃重放状态漂移问题。

### 第十步：为什么加片与减片的清理方向相反

Up 和 Down 的失效对象恰好相反，这是理解重分片的最后一个坎：

- **Up（加片）**：新片从旧片抢点。搬完后，旧片上残留着"已经不属于自己"的点，所以要失效的是**旧环节点**（`old.nodes()`）；新片是干净的接收方。
- **Down（减片）**：被删片的点搬到其余片。搬完后，其余片上多出"从被删片搬来"的点，所以要失效的是**目标片（被删片）本身**；其余片接收了新点。

`split_by_mode` 里 receiver/sender 的定义也随之翻转：Up 时 target 是 receiver、非 target 是 sender；Down 时非 target 是 receiver、target 是 sender。同一个字段在两个方向下语义相反，这是读这段代码时最容易搞混的地方。

### 第十一步：与集群共识的衔接

本页只讲集合层如何执行重分片，但 start/commit/finish/abort 每一步都要经共识落盘再广播——这正是 f72 要讲的 Raft 状态机的事。换句话说，`ReshardingStage` 的每一次推进都是一次共识操作，重放安全性依赖于共识层的"状态最后清"门闩与幂等应用。集合层负责"做什么"与"怎么幂等"，共识层负责"如何让所有节点按顺序做同一件事"。两层各自承担一半正确性。

`check_stage` 与 `state.stage >= target` 在这里扮演不同角色：`check_stage` 是**推进前置条件**，保证阶段只能顺序前进，不满足就报错，防止共识层把乱序操作应用进来；`>=` 是**幂等跳过条件**，保证重放时已经做过的步骤不再做。前者用于"我要往前走"，后者用于"这一步我是不是已经走过"。把两种判断混用，要么让乱序操作通过，要么让重放重复执行——理解这一区分，才算读懂三阶段状态机与共识层的接口。

### 第十二步：把整条路径连成一次完整推演

把前面的步骤连起来看一次 Up 重分片的完整生命周期：运维发起 → 集合层 `check_start_resharding` 校验 → 建新片（Resharding 状态）→ `set_resharding_state` 布双环、落 `MigratingPoints` → 批量 transfer 搬点、`split_by_mode` 双写 → `commit_read_hashring` 切读环、失效旧片 → `commit_write_hashring` 切写环、环塌缩 → `finish_resharding` 清状态收尾。任何一环失败，`abort_resharding` 八步把这一切按逆序撤销，最终状态与从未发起过重分片完全一样。

这条路径里最容易被忽视的是"状态"与"环"始终保持一致：`set_resharding_state` 是唯一同时改这两者的入口，阶段决定环形态（阶段 < `WriteHashRingCommitted` 是双环，>= 是单环），环形态又决定 `get`/`is_in_shard`/`hash_ring_filter` 三套读取语义。只要守住"所有阶段与环的改动都走这一个入口"这条纪律，读写就不会在某个瞬间看到互相矛盾的世界视图。这也是为什么 `commit_*` 不直接改环，而是改阶段再让 `set_resharding_state` 重建——把一致性收敛到一个函数，比在五六个地方各改一半安全得多。

再往细处看，abort 时环的回退也不是简单把双环丢掉。`revert_resharding_hashring` 拿到当前 shard key 对应的 router，调 `abort_resharding(shard_id, direction)`：它对双环做与 `start_resharding` 完全相反的差操作——Up 时把新片从 `new` 环移除、在 `old` 环加回，Down 时反过来——并在新旧环重新相等时把 router 塌回 `Single`。这个"加差与撤差严格对称"的设计，让 abort 后的环与从未发起过重分片时的环逐位一致，而不是"接近但差一点"。也正因为撤销的是同一组差，`abort_resharding` 才敢把回退环放在第八步清状态之前——即使回退后立刻崩溃，重放时从已注册分片重建的环也仍是那个单环，不会二次偏移。

<figure class="wiki-viz" data-viz="qdrant-resharding-abort-fork" data-kind="flow-chart" data-title="任一迁移或确认失败就整场回退到旧环，全部成功才删旧片清状态的分叉"></figure>

## 一次操作里数据怎么变

以"3 片加到 4 片"的 Up 重分片为例，跟踪点 P（原属片 1、新环属片 4）与点 Q（新旧环都属片 2，未受影响）在一场成功重分片里的经历：

| 步 | 动作 | 环形态 | 阶段 | 点 P 的写入去向 | 点 Q 的写入去向 |
|---|---|---|---|---|---|
| 0 | 起始 | `Single(old)` | 无 | 片 1 | 片 2 |
| 1 | `start_resharding` 建片 4 | `Resharding{old,new}` | MigratingPoints | 片 1 + 片 4（双写） | 片 2 |
| 2 | 批量 transfer 搬 P 到片 4 | 双环 | MigratingPoints | 片 1 + 片 4 | 片 2 |
| 3 | `commit_read_hashring` | 双环 | ReadHashRingCommitted | 读按新环走片 4；写仍双写 | 片 2 |
| 4 | `commit_write_hashring` | `Single(new)` | WriteHashRingCommitted | 只写片 4 | 片 2 |
| 5 | `finish_resharding` 清状态 | `Single(new)` | 无 | 片 4 | 片 2 |

第 1 步的双写来自 `split_by_mode`：P 在 receiver（片 4）的 MigratingPoints 阶段，非 upsert 更新会拆成 `update_all`（写片 1）与 `update_only_existing`（写片 4）；Q 不属于目标片，不拆，只写片 2。第 3 步读环切到新环后，读 P 会按 `is_in_shard` 判定到片 4——此时片 4 已经在第 2 步通过 transfer 追平，所以读得到正确数据。第 4 步写环切完，环塌缩，双写结束。

如果第 2 步的 transfer 失败，`abort_resharding` 会把环回退到 `Single(old)`、删掉新建的片 4、把 `shard_number` 改回 3、清状态——P 和 Q 都回到起始状态，客户端读写如常。关键在于第 2 步失败时读环还没切（还在 MigratingPoints），所以查询一直按旧环走，从未读到过半迁移态。

再细看第 2、3 步之间的那段"读新写双"窗口，它是最容易出错也最见设计功夫的一段。此时 `commit_read_hashring` 已经把阶段推到 `ReadHashRingCommitted`，`get` 在双环态仍返回新旧并集，`is_in_shard` 却已经只认新环。对点 P 的一次读会命中片 4（新归属），而片 4 上的数据正是第 2 步 transfer 追平的；对点 P 的一次写，因为 sender（片 1）在 `>= ReadHashRingCommitted` 且方向为 Up，`split_by_mode` 会把它拆成两路——一路写片 1（旧副本），一路写片 4（新副本）。所以这段窗口里 P 的两个副本都在持续接收最新写，读切到哪边都不会读到陈旧值。这正是"读环先切、写环后切"的用意：把双写的成本局限在这一小段窗口内，而不是全程双写。

反过来，如果顺序颠倒——先切写环再切读环——就会露出一个危险窗口：写已经只写新片，读还在旧片找，用户刚写进去的值立刻读不到。三阶段状态机用 `check_stage` 把这个顺序钉死，不是随便排的。

再补一个容易忽略的点：Q 从头到尾只写片 2，因为它在新旧两环里都归片 2，`target_point_ids` 为空，`split_by_mode` 判断"没有点需要拆"就整条走 `update_all` 的快路径。这说明双写不是无差别地写满所有分片——只有归属真正发生变化的点才会被拆成两路，绝大多数未受影响的点仍走原来的单写路径。对几十亿点的集合来说，这是重分片能把写放大控制住的关键：迁移成本只落在被新环抢走的那部分点上，而不是全库翻倍。

最后看一眼"崩溃"这一列。假设第 3 步之后、第 4 步之前进程崩了：重启时 `ReshardState` 还在、阶段是 `ReadHashRingCommitted`。共识层重放时，`commit_read_hashring` 看到 `stage >= ReadHashRingCommitted` 直接跳过，`commit_write_hashring` 看到阶段正好停在 `ReadHashRingCommitted` 就继续推进——不会重跑搬点（点已经搬完），也不会把读环切两遍。每一步的幂等判断在这里起了作用。若崩溃发生在第 4 步之后、第 5 步清状态之前，`finish_resharding` 重放会再删一次旧片——但 `drop_and_remove_shard` 对"已经不存在的片"是安全的，`shard_number` 也被设成同一个值而非再减一——这就是"按 id 推导而非递减"在重放场景下真正的价值。

## 关键取舍

### 取舍一：双环并存而不是一次性原子切换

原子切换要求"瞬间把点全部搬完再切环"，这在几十亿点面前不现实。qdrant 选择双环并存，让迁移可以渐进推进，代价是过渡期同一个点有两个归属、写要双写、读要靠 `is_in_shard` 收敛到新环。**用"过渡期复杂度"换掉了"迁移期间的可用性"**——集合一直可读写，没有停机窗口。

### 取舍二：三阶段有序状态机而不是一堆布尔

`MigratingPoints`/`ReadHashRingCommitted`/`WriteHashRingCommitted` 三档用 `Ord` 比较代替"读环切了没""写环切了没"两个独立布尔。好处是阶段可比较、可判断是否已达，幂等判断变成 `stage >= target`。代价是三个阶段不能再细分——如果你想在中间插一步，必须改这个被 Cluster Manager 依赖的有序枚举。**用"阶段数量固定"换掉了"推进判定简单"**。

### 取舍三：状态最后清 + 每步幂等，而不是分布式事务

真正的分布式事务需要两阶段提交、协调者与回滚日志。qdrant 选择让每一步都幂等、把 `ReshardState` 当门闩最后清。崩溃在任意点重放都能收敛。代价是每一步都要写"如果已经做过就跳过"的幂等判断（`commit_*` 里那一堆 `state.stage >= xxx` 的日志分支），代码啰嗦。**用"每步多写几行幂等判断"换掉了"一整套事务机制"**。

### 取舍四：读环先于写环切

先切读环意味着读先看到新归属，写随后跟上。反过来（先切写后切读）会导致新片已经收到写但读还去旧片找、读到陈旧值。选这个顺序的代价是过渡期写必须双写一段时间。**用"一段双写开销"换掉了"读陈旧数据"的正确性风险**。

### 取舍五：Up/Down 共用一套状态机但清理方向相反

加片减片用同一套 `ReshardingStage` 与同一个 abort 流程，只是 receiver/sender、失效对象、片数更新方向相反。好处是机制统一，代价是同一字段在两方向下语义翻转，读代码时极易混淆——这正是注释里花大段画 ASCII 图解释 receiver/sender 的原因。**用"一份状态机"换掉了"两套几乎相同的流程"，代价是靠注释而非类型区分方向**。

## 边界与常见误解

**误解一：以为重分片是"加一台节点"就完了。** 加片不等于加节点。`Resharding` 改变的是**分片数**，搬运的是哈希归属变化影响的点，节点上可以已有多片。它和 f69 的 `ShardTransfer`（整片换节点）是两件事，只是复用了 transfer 做搬运。

**误解二：以为新旧环同时生效时读取会重复 counting。** `get` 虽然返回新旧环并集，但会 `dedup()`——同一点若在新旧环落到同一分片只算一次；而"最终归属"由 `is_in_shard` 只看新环决定。过渡期读取不会因为双归属而把同一个点算两遍。

**误解三：以为 `commit_read_hashring` 一切，写就立刻只写新环。** 不是。读环提交后写仍然双写，直到 `commit_write_hashring` 把阶段推到 `WriteHashRingCommitted`、`set_resharding_state` 才把环塌成单环。两个阶段之间有一段"读新写双"的窗口，这是有意为之。

**误解四：以为 `finish_resharding` 靠递减 `shard_number` 减片。** 它把 `shard_number` 设成**被删片的 id**（Down）或**新片的 id + 1**（Up 在 start 时），而不是 `old - 1`。这是为了崩溃重放幂等——重放不会二次递减。这也解释了 `debug_assert_targets_last_shard` 为什么强制目标是末片。

**误解五：以为 abort 只是"把环切回去"。** `abort_resharding` 有八步：失效 clean、恢复副本状态、清理搬过去的点、回退环、回滚片数配置、删新建片、中止所有传输、最后清状态。少任何一步都会留下脏数据或错误配置。

**误解六：以为 `ReshardingState` 的阶段判断是"相等"。** 大量判断用的是 `>=`（`state.stage >= ReshardingStage::ReadHashRingCommitted`），因为重放时阶段可能已经越过目标。`check_stage` 用的是精确相等校验"必须停在某一阶段才能推进"，两者用途不同——一个是幂等跳过，一个是推进前置条件。

**误解七：以为 Down 方向也新建片。** Down 的目标片本就存在，只是要被搬空后删除；`start_resharding` 只在 Up 且目标片不存在时 `create_replica_set`。这也是为什么 `create_replica_set` 那段要判 `contains_shard`——防的是 Up 的重放，不是 Down。

**误解八：以为 `set_resharding_state` 沿用当前环。** 它从已注册分片**重建**单环，再叠加 resharding 差。这是为了让崩溃重放不基于已经缩小过的环再缩一次——如果沿用当前环，Down 重放会把已经删掉的那片又当作"还在"来处理，导致状态漂移。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/collection/resharding.rs` | `start_resharding` | 入口：校验、建新片、落初始状态、Up 改片数配置 |
| `lib/collection/src/collection/resharding.rs` | `commit_read_hashring` | 切读环并使受影响旧片失效 |
| `lib/collection/src/collection/resharding.rs` | `commit_write_hashring` | 切写环，阶段推到塌缩点 |
| `lib/collection/src/collection/resharding.rs` | `finish_resharding` | 删旧片（Down）、改配置、最后清状态 |
| `lib/collection/src/collection/resharding.rs` | `abort_resharding` | 八步回退到旧环 |
| `lib/collection/src/collection/resharding.rs` | `AbortReshardingScope` | 标记留给调用方最后更新的副本与传输，防重放漂移 |
| `lib/collection/src/shards/resharding.rs` | `ReshardState` | 一场重分片的持久化进度与身份 |
| `lib/collection/src/shards/resharding.rs` | `ReshardingStage` | 有序三阶段枚举 |
| `lib/collection/src/shards/resharding.rs` | `ReshardKey` | 任务定位符，`debug_assert_targets_last_shard` |
| `lib/collection/src/hash_ring.rs` | `HashRingRouter` | `Single`/`Resharding` 双态 |
| `lib/collection/src/hash_ring.rs` | `start_resharding` | 单环变双环的加减差 |
| `lib/collection/src/hash_ring.rs` | `get` | 双环并集读取（去重） |
| `lib/collection/src/hash_ring.rs` | `is_in_shard` | 只看新环判最终归属 |
| `lib/collection/src/shards/shard_holder/resharding.rs` | `set_resharding_state` | 阶段翻译为环形态，重建单环再叠加差 |
| `lib/collection/src/shards/shard_holder/resharding.rs` | `split_by_mode` | 迁移期双写拆分，`OperationsByMode` 两路 |
| `lib/collection/src/shards/shard_holder/resharding.rs` | `revert_resharding_hashring` | abort 时回退双环 |
| `lib/collection/src/shards/shard_holder/routing.rs` | `split_by_shard` | 按哈希环把操作分到各片 |
| `lib/collection/src/operations/cluster_ops.rs` | `ReshardingDirection` | `Up`/`Down` 两方向 |

## 参考

- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/collection/src/collection/resharding.rs` 与 `shards/resharding.rs` 是本页所有符号的出处。
- [Qdrant 官方文档：分布式与分片](https://qdrant.tech/documentation/guides/distributed_deployment/)：分片、副本与集群模式的整体介绍。
- [Qdrant GitHub：Resharding 设计与实现](https://github.com/qdrant/qdrant/issues/2593)：重分片功能的原始设计与讨论，解释三阶段状态机的由来。

## 与主核 / AI 的关系

主核在扩容时同样要处理"归属随分片数变化"的问题，对照这一页，五条工程启示：

1. **过渡态要有名字。** `ReshardingStage` 把"正在搬点""读已切写未切""全部切完"三档显式命名并排序，而不是藏在布尔组合里。给 agent 设计多步异步流程时，显式状态机比隐式标志组合可靠得多——后者会让"部分就绪"这个真实状态无法表达。

2. **幂等 + 门闩胜过分布式事务。** "每步幂等、状态最后清"让崩溃重放天然安全。设计可被中断重试的 agent 工作流时，让每一步可安全重做、把"完成"标记放在最后一步，比引入复杂协调机制更轻。

3. **并发读写要分开考虑切换时机。** 读环先切、写环后切，中间用双写覆盖。凡是有读写两条路径的系统做在线迁移，都要分别问"读什么时候看新""写什么时候停双写"，而不是一刀切。

4. **方向相反的逻辑不要靠人记。** Up/Down 下 receiver/sender 语义翻转，源码靠大段注释解释。若能让类型或命名本身携带方向信息（例如 `ReceiverShard`/`SenderShard` 新类型），就不必依赖读者时刻记住"当前是加片还是减片"。

5. **重建优于沿用。** `set_resharding_state` 从已注册分片重建环而不是沿用当前环，阻断重放时的二次偏移。这是"从权威源重算"而非"在可能已污染的状态上增量修改"的体现——对容易重复执行的工作流，前者天然抗重放。
