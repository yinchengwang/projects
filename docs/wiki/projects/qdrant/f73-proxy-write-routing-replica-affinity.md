---
project: qdrant
feature: proxy-write-routing-replica-affinity
title: 代理写入路由：写走主副本，读走近副本
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/replica_set/mod.rs
    symbols: [ShardReplicaSet, this_peer_id, peer_state, peer_is_readable, peer_is_initializing]
  - path: lib/collection/src/shards/replica_set/update.rs
    symbols: [is_peer_updatable, update_impl, forward_update, handle_failed_replicas, merge_successful_update_results]
  - path: lib/collection/src/shards/replica_set/read_ops.rs
    symbols: [core_search, count, retrieve, scroll_by, query_batch, facet]
  - path: lib/collection/src/shards/replica_set/execute_read_operation.rs
    symbols: [execute_read_operation, execute_and_resolve_read_operation, execute_cluster_read_operation, execute_local_read_operation]
  - path: lib/collection/src/shards/replica_set/locally_disabled_peers.rs
    symbols: [Registry, disable_peer, enable_peer, is_disabled]
  - path: lib/collection/src/shards/remote_shard.rs
    symbols: [RemoteShard, forward_update, forward_update_batch, execute_update_operation]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaState, is_updatable, is_readable, is_active]
  - path: lib/collection/src/shards/shard.rs
    symbols: [Shard, Local, ForwardProxy, QueueProxy, Dummy]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, iterate, add_new]
---

# 代理写入路由：写走主副本，读走近副本

## 先讲个场景

假设你有一个三副本的分片，三个节点上各放着一份完全一样的段数据。现在一位用户给某条记录改 payload：他的请求落在节点 A 的 HTTP 入口，可数据的主副本其实在节点 B 上。如果 A 自己直接写本地那份副本，而不走 B，那么 B 和 C 根本不知道这次修改；下一次读请求去 B 取，拿到的还是旧值，三份数据从此各说各话。反过来，如果读请求永远要求找主副本，那节点 C 明明有一份热乎的副本，却什么忙也帮不上，读流量全压在一个节点上。

Qdrant 的做法是让"谁接请求"和"谁决定去哪"分开：客户端连到的那个节点只是入口，它不负责自己处理完，而是在分片集合（`ShardReplicaSet`）这一层做路由决定——写请求投给主副本所在的节点，读请求在满足一致性要求的副本里挑一个就近或就绪的。这个决定发生在 Collection 与 ShardReplicaSet 这一层，段（Segment）本身完全是本地对象：它只会被本节点上的 `LocalShard` 调用，既不知道别的节点存在，也不知道这次调用是本地来的还是从远程转发来的。

所以这一页要回答两个问题：入口节点怎么把一次写变成一个"到处都认"的写入，以及入口节点怎么给一次读挑副本。理解了这两步，你就能明白为什么同一份数据被放到哪台机器上，对调用方来说都是透明的。

## 一句话职责

分片集合层决定一次写送到哪个副本（主副本），以及一次读从哪些副本取、取哪一个，然后由本地分片或远程分片把请求实际落到段上；段层对此一无所知。

## 机制是什么

### 谁是主副本

在 Qdrant 的分片复制模型里，"主副本"不是靠一个单独的主节点身份来指定的，而是通过写顺序（write ordering）在分片集合里表达。先看 `ReplicaState`：一个副本可以是 `Active`、`Initializing`、`Partial`、`Recovery`、`Resharding`、`ReshardingScaleDown`、`Listener`、`Dead`、`ManualRecovery`、`ActiveRead` 等状态。写路径只认其中"可更新"的那些。

写请求进来时，分片集合先收集所有可更新的远端副本（`updatable_remote_shards`），再看本节点是不是一个可更新的本地副本（`local_is_updatable`）。这两类合在一起就是这次写的目标集合。所谓"主"的语义由三件事共同决定：哪些副本处于可更新状态、写顺序是 `Majority` 还是 `Ordering::Strong`、以及写一致性因子（`write_consistency_factor`）要求几个成功。代码里没有"只发给主副本一个节点"这一步——它默认把写发给所有可更新的副本并收集结果——所以更准确的描述是：**每个分片集合里的所有可更新副本都是这次写的接收者，而不是只挑一个主。**

### 写路径的两次跳转

一次外部写落到某个节点，会经过两处跳转。第一跳是"定片"：Collection 层按分片键（`sharding_key`）和哈希环（`HashRing`）把请求拆到目标分片，然后找到那个分片对应的 `ShardReplicaSet`。第二跳是"找副本"：`ShardReplicaSet::update_impl` 决定这次写要不要在本节点执行、要不要发给远端 `RemoteShard`，再看本地分片的状态。

`update_impl` 里的关键代码是这么组织的：先判断本节点是不是有本地副本且 `is_peer_updatable(this_peer_id)`；然后检查配额（`local_quota_failure`），配额不过就把本地副本从可写集合里剔除；接着给操作打上时钟标签（`OperationWithClockTag`），并发地把这个带标签的操作发给每个远端副本和本地分片（`run_update_futures` 受 `update_concurrency` 限制并发度）。其中 `ForwardProxy` 和 `QueueProxy` 这类代理分片走的是另一条分支——它们是迁移或换片时存在的临时形态，负责把操作转给真正负责的节点。

### 写一致性：多少副本确认才算数

成功与否由 `minimal_success_count = write_consistency_factor.min(replica_count)` 判定：本地成功数加上远端成功数达到这个门槛，写就算成功。失败的副本会被 `handle_failed_replicas` 处理——它们要么是瞬时的（比如远端返回了一个可以重试的错误，记为 `wait_for_deactivation`），要么是硬失败，调用 `add_locally_disabled` 把那个 peer 记成局部禁用并在共识上提议把它降级。注意这一步的后果：**一个副本写失败，不只是这次写少了一个确认，而是可能被标记为 Dead，触发后续的副本恢复。**

### 读路径：主副本约束下的副本选择

读走的是 `execute_read_operation` / `execute_and_resolve_read_operation` 这套函数。每个读操作（`core_search`、`count`、`retrieve`、`scroll_by`、`query_batch`、`facet`）都是对 `execute_and_resolve_read_operation` 的薄包装：它们只提供一个闭包，描述"在一个分片上怎么执行这个读"。副本怎么选、要多少成功、怎么合并结果，全部由 `execute_read_operation` 决定。

读的一致性由 `ReadConsistency` 表达：不传时只读一个副本，传 `All` 要等所有副本，传 `Majority` 要等到多数，传 `Quorum` 要等到一个法定数（具体语义见第 71 页）。但无论哪种，能参与读的副本必须满足 `ReplicaState::is_readable`——`Active`、`ActiveRead`、`Partial`、`Recovery` 这些可读，`Dead` 和 `Initializing` 不可读。读不要求一定去主副本：一个 `ActiveRead` 副本就可以单独承担读流量，这正是"读走近副本"的来源；而需要强一致性的读会要求更多副本返回。

## 数据结构长什么样

### ReplicaState：副本的身份与能力

`replica_set_state.rs` 里的 `ReplicaState` 是一个带 `serde` 的小枚举，它同时定义了三个问题：这个副本现在是什么状态、能不能被写、能不能被读。它的变体包括 `Active`、`Resharding`、`ReshardingScaleDown`、`Listener`、`PartialSnapshot`、`Recovery`、`Partial`、`Initializing`、`ActiveRead`、`Dead`、`ManualRecovery` 等。

配套的 `impl ReplicaState` 提供了几个谓词：

- `is_active()`：`Active | ReshardingScaleDown`，这是"完整且能服务"的副本；
- `is_updatable()`：能在写路径上被当作目标的状态，通常包括 `Active`、`Initializing`（还在追同步、可以接预写）、`Partial`/`Recovery` 等；
- `is_readable()`：只有可读的副本才可能被 `readable_peers` 选进读的候选集；
- `is_initializing()` / `is_partial_or_recovery()`：给恢复、迁移这类流程做分支判定。

因为写路径和读路径用的是不同的谓词，同一个副本可以"可写但不可读"（例如 `Initializing` 阶段正在追同步，能接预写但还不能服务查询），也可以"可读但不参与主写"（`ActiveRead`）。这个区分是整个路由决策的基础。

### ShardReplicaSet：一个分片在集群里的视图

`replica_set/mod.rs` 里的 `ShardReplicaSet` 是路由的载体。它持有一个集合 ID、一个分片 ID、本节点上的 `local` 分片（`Option<LockedShard>`，可能是 `Local`，也可能是 `ForwardProxy`/`QueueProxy`），以及一个 `remotes: RwLock<Vec<RemoteShard>>` 列表；每个 `RemoteShard` 只带一个 `peer_id` 和一个指向远程节点的客户端通道。它还持有 `locally_disabled_peers` 注册表（`locally_disabled_peers.rs` 的 `Registry`）和这一分片的集合配置（包含 `write_consistency_factor` 等参数）。

`is_peer_updatable(peer_id)` 的实现只有两行：查 `state.is_updatable()`，并且这个 peer 没有被 `is_locally_disabled` 标记。这解释了为什么配额失败也会走同一套处理——配额检查失败的结果被塞进 `all_res` 的失败列表，最终进入 `handle_failed_replicas`，被记成本和节点离线一样的一类失败。

### RemoteShard：一次远程写的形状

`remote_shard.rs` 的 `RemoteShard` 实现了 `Shard` 这个 trait 的远程版本：`update` 走 `execute_update_operation`，把 `OperationWithClockTag` 序列化后通过 gRPC 发给对端节点的 `update_shard` 接口；`forward_update` 则用于代理分片把操作原样转给"真正的负责人"，它不重新打时钟标签（注释写着 `clock_tag *has to be None*`），因为标签在源头已经打好了。远端节点收到后走的是和本地完全相同的 `update_impl` 分支——只是它的本地副本就在自己机器上。

### LocallyDisabledPeers：为什么是"局部"禁用

`Registry` 结构很小：一个 `HashMap<PeerId, ...>` 记录被禁用的 peer 以及是否需要通知共识。它叫"局部"禁用是因为它只影响本节点要不要给这个 peer 发写、以及本节点自己的聚合判断；真正把某个副本标成 `Dead` 需要经共识提交，所以 `disable_peer_and_notify_if_elapsed` 会做节流，等一段时间（`notify_elapsed`/`retry_if_elapsed`）再通知，避免每个失败请求都发一条共识提议。

## 怎么实现的

### 分片定位：请求先落到哪个分片

在进入副本级路由之前，请求先被切成按分片的子请求。`operations/mod.rs` 的 `split_iter_by_shard` 与 `SplitByShard` trait 负责这件事：带分片键的集合把请求 key 按 `HashRing` 配方到 shard；自定义分片的集合则按 `ShardKey` 直接映射到一组 shard（见第 66 页）。所以 `ShardReplicaSet` 拿到的已经是一个确定分片的操作，它不再需要关心哈希环。

### 写路径逐步看

`ReplicaSet::update_impl` 的顺序是：

1. 读 `remotes`（`self.remotes.read().await`）并搬出可更新的 `RemoteShard` 列表，然后释放读锁——注释专门说了不能在等待期间持有 `remotes.read()`，否则会和 `add_remote` 的写锁死锁。
2. 取本地副本（`self.local.read().await`），算 `replica_count` 和 `local_is_updatable`。
3. 若操作会消耗配额（`operation.consumes_quota()`）且本地可更新，就调用 `shard::quota::global().check_update()`；失败则 `local_is_updatable` 变 false，失败记到 `local_quota_failure`。
4. 如果既没有可写的远端副本、本地也不可写，而且失败原因是配额，就把这个配额错误返回给客户端（而不是"无可用副本"）。
5. 打时钟标签：`clock.tick_once()`，`ClockTag::new(this_peer_id, clock.id(), current_clock_tick)`。
6. 对每个远端副本构造 `remote.update(operation, wait, timeout)` 的 future。
7. 按 `local` 的具体形态分派：如果本地是 `Shard::Local`，提交写并等本地结果；如果是代理分片，则和其他远端 future 一起 `run_update_futures`。
8. 如果存在 `local_quota_failure`，把它作为本节点的一次失败 push 进 `all_res`。这一步很关键：配额拒绝不会中断整个写，它只是让本节点这一票算失败——只要其他副本凑够 `write_consistency_factor`，写仍然成功。注释的原话是"a node over its quota"被当作"A node that went offline"来处理。
9. `partition_result()` 把结果分成 successes / failures；`merge_successful_update_results` 从成功里挑一个结果返回，选的是**最高 peer ID 的那一个**，这样多副本返回的结果是确定的。
10. `handle_failed_replicas` 处理失败：瞬时错误设 `wait_for_deactivation`；`ReplicaState::Initializing` 的副本失败也不立刻降级；其余失败调用 `add_locally_disabled(Some(state), peer_id, from_state)`，并在需要时向共识提议。

### 代理分片：ForwardProxy 与 QueueProxy

`shard.rs` 里的 `Shard` 枚举有 `Local(LocalShard)`、`Remote(RemoteShard)`、`ForwardProxy(ForwardProxyShard)`、`QueueProxy(QueueProxyShard)`、`Dummy` 等变体。代理分片的用途是分片转移（transfer）期间：源节点在把数据推给目标节点时，为了让目标节点不落后，源节点会把新写入的记录先写进一个代理对象，由代理转发给目标。`ForwardProxyShard` 是同步转发的版本，`QueueProxyShard` 带一个队列、可以缓冲。它们都只存在于"正在迁移的分片"上，并且携带指向目标的 `RemoteShard`。所以 `update_impl` 里遇到代理分片时走的是"把操作同时发给远端"的分支，而不是像普通本地分片那样只写自己。

### 读路径逐步看

`execute_read_operation.rs` 的入口有两个：`execute_read_operation`（调用方给出一组副本或一个选择策略）和 `execute_and_resolve_read_operation`（先根据 `read_consistency` 与 `routing_token` 解析出要访问的副本，再执行）。内部再分成 `execute_local_read_operation` 与 `execute_cluster_read_operation`：前者只在本节点执行，后者把读请求经 gRPC 发给远端副本。读的最后一步是把各副本返回的结果按一致性要求合并——`All` 要求每个副本都成功，`Majority` 等多数，`Quorum` 等法定数；第一个满足门槛的时刻就可以返回。

读路径还有一个"就近"的维度：`routing_token` 携带客户端提示，入口节点据此优先选择本节点或邻近的副本执行；而 `local_only` 参数则让某些内部读（例如需要本节点段状态的检查）不离开本机。这就是"读走近副本"的落地方式：可读状态是硬约束，路由提示与本地优先是软偏好，一致性参数决定要几份结果。

### 失败副本与降级

`handle_failed_replicas` 的逻辑按副本状态和错误性质分支：`Dead`/`Listener`/`ManualRecovery` 直接跳过（它们本来就不参与写）；`Partial`/`Recovery` 下的"缺 point"错误和 `pre_condition_failed` 被忽略，因为它们本来就在追数据；`update_only_existing` 时的缺 point 也忽略。其余一律记录日志并 `add_locally_disabled`。`add_locally_disabled` 会先查当前状态是否和预期一致，避免在 state 已经从 `Partial` 变成 `Active` 时做过时的降级决定。

## 一次操作里数据怎么变

以"三副本分片、入口节点 C、写一个点"为例（C 上的副本是 `Active`，主在 A 与 B；为简单起见假设 C 是 `ActiveRead` 不可写）：

1. 客户端把 `upsert` 发到 C。Collection 层按分片键算出目标 shard，拿到对应的 `ShardReplicaSet`。
2. `update_impl` 在 C 上收集可更新的远端：A、B 两个 `RemoteShard`。C 自己的副本因为 `ActiveRead` 不可更新，`local_is_updatable` 为 false，因此也不会去查配额。
3. 给操作打上 C 的 `ClockTag`。因为 `local_is_updatable` 为 false，C 不写本地段，只把带标签的操作发给 A、B。
4. A、B 各自在本地执行 `update`：校验时钟标签、写 WAL（第 68 页）、应用到段。A、B 都把这当成一次普通本地写。
5. A、B 返回结果，C 收集 successes；如果 `write_consistency_factor` 为 1，第一个成功就够；为 2 则两个都要回。
6. C 调 `merge_successful_update_results`，取 peer ID 最大的那个结果作为响应。客户端看到的是成功，而数据已经落到 A、B 两处（乃至 C 的本地段没变）。

同一套请求如果落在 A 上：A 的本地副本是 `Active`，它会`check_update` 配额、把写同时发给本地和 B、C。此时 C 的副本是 `ActiveRead`，不可写，所以只会落 A、B。若 A 配额失败，则 A 把自己作为一次失败 push 进结果列表，B 的成功仍然让写成功——**一次写不会因为一个节点满了而整体失败，只有当成功数不足门槛时才失败**。

读的情况：客户端把 `search` 发到 C 且不带一致性参数。可读副本包括 A、B 与 C 自己，路由优先在 C 本地执行（`local_only` 或路由提示）。C 的段在 `ActiveRead` 下仍可读，于是 C 直接出结果。若客户端要求 `All`，则三个副本各出一份，`execute_and_resolve_read_operation` 等三份都返回后合并。

同一场景再换一个入口：如果客户端把这次 `search` 发到了节点 A，A 的本地副本 `Active` 同样可读，`Count`、`Retrieve`、`Scroll` 这些读操作把函数改成各自的本地调用后都会走同一条读路由。差别只在请求是落在"有份的节点"还是"完全没份的节点"上——如果请求被路由到一个既无本地副本、又未配置远端副本可用（例如该副本被局部禁用）的入口节点，节点会直接返回"该分片在此节点无副本"，而不会退回去读别处的数据。入口节点不持有分片时就只能靠路由决策把请求交给有副本的节点，这正是"路由落在 Collection / ShardReplicaSet 层"的价值：无论入口怎么选，写最终在所有可更新副本上落一份，读最终在满足一致性要求的副本上得到一份结果。

还要看到一次写结束后留下的状态痕迹：`successes` 中每个 `(peer_id, UpdateResult)` 的 `clock_tag` 被用来推进集合的时钟（`advance clocks`），所以下一次写会带着更大的 tick；而 `failures` 若触发了 `add_locally_disabled`，下一次 `is_peer_updatable` 会直接把这个 peer 排除在外。

## 关键取舍

1. **写广播而不是写单主。** 把写发给所有可更新副本换来的是任意副本都能立即读到最新数据，代价是写放大与多副本时钟协调。`write_consistency_factor` 决定要等几个确认，是在延迟与一致之间拧的旋钮。
2. **本地优先、远端补齐。** 写路径先看 `local_is_updatable`，再收集远端；读路径优先本节点。这让大多数请求（本地有副本时）不产生跨节点往返，只有本地不可写/不可读时才走远程。
3. **配额失败被当作副本失败。** 一个节点超限时，它只是从这次写的成功计数里退出，而不是让整个集群拒写——这是集群能"带病工作"的设计，但代价是超限节点可能被降级，恢复后需要重新追数据。
4. **结果选最高 peer ID。** 这样多节点返回的结果是确定的，排除了"哪个副本先回"对客户端可见的影响。代价是数值上不保证代表最新副本，只保证代表某个成功副本的结果。
5. **局部禁用先于共识降级。** `locally_disabled_peers` 先在本节点生效，避免同一个失败副本被反复请求；共识层面的降级被节流，减少 Raft 提案数量。
6. **代理分片不感知路由。** 迁移期间的 `ForwardProxy`/`QueueProxy` 仍把操作原样转给目标，说明"谁负责"这件事可以换角色，而段始终只做本地读写。

## 边界与常见误解

- **不是"只有一个主副本写"。** 代码里没有单主选举专门用于写；一次写会发给所有可更新的副本。说"写走主副本"是从可更新性与写顺序的结果上看的简化说法。
- **"读走近副本"不是任意的。** 必须 `ReplicaState::is_readable`，且要满足 `ReadConsistency` 要求的最小成功数；`Dead`/`Initializing` 副本不会被读，部分状态的副本对缺 point 错误有特殊容忍。
- **配额失败不一定让写失败。** 只要其他副本成功数达标，写仍可能成功；调用方只有在成功数不足时才看到错误。
- **入口节点自己不写就不查配额。** 只有本节点的副本**可更新且操作消耗配额**时，才调用 `check_update()`（见下一行）；一个只做读转发的入口不会因为自己磁盘满而拒绝这次写。
- **一次失败不一定立刻降级。** 瞬时错误与 `Initializing` 副本的失败只设 `wait_for_deactivation`；`Partial`/`Recovery` 状态的缺 point 与 precondition 错误被忽略。
- **段不感知。** `LocalShard` 的 `update` 收到的就是本地对象，它不知道自己是本地调用还是远程转发来的；迁移或换片后一段数据被装到另一台机器上，对调用方来说没有区别——只要路由层把请求送过去。

## 源码落点

- `lib/collection/src/shards/replica_set/mod.rs` — `ShardReplicaSet` 的结构、远端列表与 `peer_state` 查询。
- `lib/collection/src/shards/replica_set/update.rs` — `update_impl`（写路径主循环）、`is_peer_updatable`、`handle_failed_replicas`、`merge_successful_update_results`、`forward_update`。
- `lib/collection/src/shards/replica_set/read_ops.rs` — `core_search` / `count` / `retrieve` / `scroll_by` / `query_batch` / `facet`，都是读路由的调用方。
- `lib/collection/src/shards/replica_set/execute_read_operation.rs` — `execute_read_operation` 与 `execute_and_resolve_read_operation` 的副本解析与合并。
- `lib/collection/src/shards/replica_set/replica_set_state.rs` — `ReplicaState` 与 `is_updatable` / `is_readable` / `is_active`。
- `lib/collection/src/shards/replica_set/locally_disabled_peers.rs` — `Registry` 的局部禁用与节流通知。
- `lib/collection/src/shards/remote_shard.rs` — `RemoteShard::forward_update` 与远程更新调用。
- `lib/collection/src/shards/shard.rs` — `Shard` 枚举中的 `Local`、`Remote`、`ForwardProxy`、`QueueProxy` 形态。

<figure class="wiki-viz" data-viz="qdrant-proxy-write-route-layers" data-kind="arch-layers" data-title="路由决策层与段执行层的分层关系"></figure>

<figure class="wiki-viz" data-viz="qdrant-proxy-write-route-sequence" data-kind="sequence-diagram" data-title="写请求从入口到各副本落地的往返时序"></figure>

<figure class="wiki-viz" data-viz="qdrant-proxy-write-route-diff" data-kind="state-diff" data-title="副本状态变化前后同一写请求的路由差异"></figure>

## 参考


- [Qdrant 官方文档：分布式部署与副本](https://qdrant.tech/documentation/guides/distributed_deployment/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：本页引用的 `replica_set/update.rs`、`execute_read_operation.rs`、`locally_disabled_peers.rs` 等文件。
- [Raft 共识论文](https://raft.github.io/raft.pdf)：副本状态变更经由共识提交的背景思路，与第 72 页对应。

## 与主核 / AI 的关系

对 RAG 系统来说，这里体现的是"入口节点随便连，读到哪份副本取决于一致性要求"。Qdrant 的检索客户端通常不知道也不关心副本状态：它在写向量后立即读，看到的可能来自本地可用副本或主副本的结果。理解这一步能帮你解释"为什么刚写入的点立刻搜得到"（写在中止前已经广播到所有可更新副本）以及"为什么磁盘满的一个节点不会让整个搜索挂掉"（配额失败只移除一票）。与第 71 页的读一致性和第 68 页的时钟标签配合看，就是一次检索请求在分布式存储里的完整旅程。
