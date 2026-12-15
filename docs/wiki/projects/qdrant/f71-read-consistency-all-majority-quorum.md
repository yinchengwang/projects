---
project: qdrant
feature: read-consistency-all-majority-quorum
title: 一致性读：ReadConsistencyType的All与Majority与Quorum
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/operations/consistency_params.rs
    symbols: [ReadConsistency, ReadConsistencyType, Factor, Majority, Quorum, All, deserialize_factor]
  - path: lib/collection/src/shards/replica_set/execute_read_operation.rs
    symbols: [execute_read_operation, execute_and_resolve_read_operation, execute_cluster_read_operation, execute_local_read_operation, required_successful_results]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaSetState, ReplicaState, is_readable, readable_peers, active_peers]
  - path: lib/collection/src/shards/replica_set/mod.rs
    symbols: [ShardReplicaSet, peer_is_readable, peer_is_initializing, peer_state, this_peer_id]
  - path: lib/collection/src/shards/resolve.rs
    symbols: [Resolve, ResolveCondition, resolution_count, CountResult]
---

# 一致性读：ReadConsistencyType的All与Majority与Quorum

## 先讲个场景

你刚写入一批点，立刻发一次查询，却发现结果里少了一条刚写的点。换一个副本查，这条点又在。同一份数据、同一个查询、相隔不到一秒，两次结果不一样——这不是 bug，而是副本复制天然的"最终一致"窗口：写先落到主副本，转发给其余副本需要时间，在这段时间里各副本的数据新旧不一。

如果你能接受"可能读到旧值"，默认走本地副本就够了——延迟最低，代价是可能陈旧。但有些场景不能接受：对账系统要确认一条记录真的写进去了，测试脚本要在写入后立刻断言，金融场景要求读到的值必须是多数副本都认可的。这些时候你需要主动告诉 qdrant："这次查询别只打一个副本，去问够多的副本，并按某种规则把结果合起来。"

这就是 `ReadConsistency` 的入口。你可以在请求里写 `"all"`、`"majority"`、`"quorum"`，也可以写一个数字 `2`、`3`。四个选项对应四种不同的扇出规模与合并规则：All 问全部副本、要求结果都同意；Majority 问全部副本、取多数认可的结果；Quorum 只打半数加一个副本、再要求这些结果都同意；数字 `N` 打 N 个副本并要求都同意。默认不写时是数字 `1`——只打一个副本。

但这四个选项并不是"一个比一个强"的简单梯度。Quorum 在代码里是"问 total/2+1 个，用 All 合并"，Majority 是"问全部，用 Majority 合并"——两者一个少问、一个宽合，路径完全不同。而且扇出前有两道硬闸：副本的 `ReplicaState` 决定它能不能被读，活跃与初始化副本的数量决定这次读够不够条件发起。这一页就把"选哪种一致性 → 筛哪些副本 → 问够几个 → 怎么合并"这条路逐段拆开。

<figure class="wiki-viz" data-viz="qdrant-read-consistency-replica-state" data-kind="collection-state" data-title="各副本此刻的 ReplicaState 集合：哪些可读、哪些不可读，扇出前先筛一遍"></figure>

## 一句话职责

`execute_and_resolve_read_operation` 按 `ReadConsistency` 决定读请求扇出到几个副本、并用 `ResolveCondition` 合并结果：`All` 问全部副本取交集、`Majority` 问全部副本取多数、`Quorum` 只打 `total/2+1` 个再取全部同意、`Factor(N)` 打 N 个，默认 `Factor(1)`；只有 `ReplicaState::is_readable()` 为真的副本才参与扇出，可读副本不足时直接报 service error 而不是空转。

## 机制是什么

### 一致性的两个维度：问几个、怎么合

`ReadConsistency` 是请求参数，枚举有两个变体：`Factor(usize)` 与 `Type(ReadConsistencyType)`。`ReadConsistencyType` 又是三选一：`All`、`Majority`、`Quorum`。四个选项本质上是在回答两个独立的问题：

1. **扇出多少**（`required_successful_results`）：需要成功拿到多少份响应才算这次读可以收口。
2. **合并条件**（`ResolveCondition`）：拿到多份响应后，用什么规则把它们合成一份——`All` 要求所有响应都同意，`Majority` 要求过半同意。

代码里这两个维度是分开赋值的：

- `All` → `(total_count, ResolveCondition::All)`：问全部，全同意。
- `Majority` → `(total_count, ResolveCondition::Majority)`：问全部，过半同意。
- `Quorum` → `(total_count / 2 + 1, ResolveCondition::All)`：只问半数加一，全同意。
- `Factor(f)` → `(f.clamp(1, total_count), ResolveCondition::All)`：问 f 个（至少 1、至多 total），全同意。

注意 `Quorum` 与 `Majority` 的差别：前者**少问**（只要半数加一的响应）但**严合**（这些响应必须都同意）；后者**全问**但**宽合**（过半同意即可）。用户文档里把 `majority` 描述成"发 N/2+1 个请求"、把 `quorum` 描述成"发给所有节点取多数"，但实现里的命名恰好反过来了——这是读这份代码时最容易踩的坑，一切以 `execute_read_operation.rs` 的 match 分支为准。

### 默认不是"强一致"，是 Factor(1)

`ReadConsistency::default()` 返回 `Factor(1)`。`TryFrom<Option<ReadConsistencyGrpc>>` 在收到 `None` 时也回落成 `Factor(1)`。也就是说，不显式设置一致性的请求只打一个副本——优先本地，本地不可读就打一个远端。这是最低延迟、最弱一致性的一条路。所谓"强一致读"必须用户主动要求，`All`/`Majority`/`Quorum` 都不是默认行为。

`Factor` 的校验很严：0 不合法（`validate()` 报 range 错误，反序列化时 `deserialize_factor` 也拒绝），并用 `clamp(1, total_count)` 把请求值夹在合法区间——要 10 个副本但只有 3 个，就按 3 个处理，不会因为要求过多而卡死。

### ReplicaState 是扇出前的第一道闸

不是所有副本都能被读。`ReplicaSetState` 用 `HashMap<PeerId, ReplicaState>` 记录每个副本的状态，`ReplicaState::is_readable()` 判定哪些状态可参与读：

- 可读：`Active`、`ReshardingScaleDown`、`ActiveRead`。
- 不可读：`Dead`、`Partial`、`Initializing`、`Listener`、`PartialSnapshot`、`Recovery`、`Resharding`、`ManualRecovery`。

这里有几个值得记的点：`Listener` 的注释写的是"receives data, but is not used for search"，所以它明确不参与读；`Resharding` 是 f70 讲过的重分片目标片，追平前不读；`ReshardingScaleDown` 却被视为可读（它"acts like Active until resharding is committed"）；`ActiveRead` 是"对读者 Active、对写者 Partial"，因此可读。

`peer_is_readable(peer_id)` 在 `is_readable()` 之上又加了一条：`&& !self.is_locally_disabled(peer_id)`。所以一个副本即使状态是 Active，只要被本地标记为 disabled，也不会被扇出。扇出前先筛可读副本，是为了不让查询打到一个还在初始化、数据不全的副本上——那才是真正的"读旧"。

### 可读不够就直接拒绝，不空转

`execute_and_resolve_read_operation` 统计四个数：`local_count`（本地副本是否存在）、`active_local_count`、`initializing_local_count`、`remotes_count` 及其中的 `active_remotes_count`、`initializing_remotes_count`。合出 `total_count`、`active_count`、`initializing_count`。

第一道检查：`if active_count + initializing_count < required_successful_results`，直接返回 `CollectionError::service_error("The replica set for shard ... does not have enough active replicas")`。也就是说，连"活跃 + 初始化中"加起来都不够要求数时，读请求当场失败，不会挂起等待。把 initializing 算进来是因为它们虽然现在不可读，但正在追数据、很快会就绪——它们是"潜在可读容量"。

第二道调整：`if active_count < required_successful_results`，把要求数下调到 `max(required - initializing_count, active_count)`。意思是：如果活跃副本不够原本要求数，就把"初始化中"那部分从要求里扣掉，但最低不能低于当前活跃数。这一步让请求在"有副本正在就绪"的场景下不至于被一刀切拒绝，同时也不会把要求降到低于已经能读的副本数。

### 合并由 Resolve trait 完成，规则随结果类型而变

选出响应后，`Res::resolve(responses, condition)` 把多份结果合成一份。`ResolveCondition` 只有 `All` 与 `Majority`，`resolution_count(num)` 分别是 `num` 与 `num/2+1`。不同结果类型的合并语义不同：

- `CountResult`：`All` 取所有 count 的最小值（最保守），`Majority` 取排序后的中位数。
- `FacetResponse`：先按值聚合各副本的计数，过滤掉"出现次数不足 resolution_count"的值，再对每个值用 CountResult 的规则合并。
- `ScoredPoint` 列表（搜索结果）：按点 id 求交集/多数集——这正是"All 取全部副本交集、Majority 取多数副本结果"这句话的实现来源。

合并逻辑不写在 `execute_read_operation.rs`，而由各结果类型在 `resolve.rs` 里各自实现 `Resolve` trait。这让"扇出与合并条件"和"具体结果怎么合"解耦：前者是通用的副本集逻辑，后者是结果类型的领域逻辑。

### 扇出本身是带超时与补位的并发循环

`execute_cluster_read_operation` 把候选副本排成有序列表：默认本地优先、远端随机打乱；有 `RoutingToken` 时按 `(token, peer_id)` 稳定哈希排序、取消本地优先（这是另一条确定性路由路径，见本页边界）。先并发发出 `required + read_fan_out_factor` 个操作，进入 `tokio::select!` 循环：每收到一份成功响应就累加，够数就收口；收到可重试的瞬时错误就记录并补发下一个候选；`update_watcher` 触发（本地副本正在应用更新）或 `fan_out_delay` 定时器到点，也会补发一个候选。收口时若成功数不足，把错误拼成字符串返回 service error。

### 它不解决什么

`ReadConsistency` 不提供线性一致性保证——它只控制"问几个副本、怎么合"，不保证读到的值是全局最新写入；写后立即读是否需要等待，取决于副本复制是否已追上，一致性读只让这种"追不上"更容易被发现。`Factor`/`Quorum` 的"全同意"是"参与这次响应的副本全同意"，不是"全集群所有副本全同意"。它也不改变写路径——写的一致性由 `WriteOrdering` 决定（f68）。它更不决定请求落到哪个分片——那是 f66/f67 的哈希路由。

<figure class="wiki-viz" data-viz="qdrant-read-consistency-fanout-fork" data-kind="flow-chart" data-title="读请求从筛可读副本到判就绪数再到扇出合并的分叉流程"></figure>

## 数据结构长什么样

### ReadConsistency：一个 untagged 枚举装两种表达

```rust
#[serde(untagged)]
pub enum ReadConsistency {
    Factor(usize),
    Type(ReadConsistencyType),
}

pub enum ReadConsistencyType { Majority, Quorum, All }
```

`#[serde(untagged)]` 让它能同时接受 JSON 数字 `2` 和字符串 `"all"`/`"majority"`/`"quorum"`——前者解成 `Factor(2)`，后者解成 `Type(...)`。gRPC 侧有对应的 `ReadConsistencyGrpc`/`ReadConsistencyTypeGrpc`，通过 `TryFrom` 双向转换。序列化名字用 snake_case，因此 URL 与 JSON 里写的是 `"read_consistency": "majority"` 或 `"read_consistency": 2`。

### 四种选项的扇出/合并对照表

| 写法 | 变体 | `required_successful_results` | `ResolveCondition` | 语义 |
|---|---|---|---|---|
| 不写 | `Factor(1)`（默认） | 1 | `All` | 只打一个副本 |
| `"all"` | `Type(All)` | `total_count` | `All` | 问全部，结果要全同意 |
| `"majority"` | `Type(Majority)` | `total_count` | `Majority` | 问全部，过半同意即可 |
| `"quorum"` | `Type(Quorum)` | `total_count / 2 + 1` | `All` | 只问半数加一，这些要全同意 |
| `N` | `Factor(N)` | `clamp(N, 1, total_count)` | `All` | 问 N 个，全同意 |

这张表最值得背的是 `quorum` 与 `majority` 两行：扇出数与合并条件并不绑定，"少问 + 严合"（Quorum）和"全问 + 宽合"（Majority）是两条不同的路。

### ReplicaState 的 is_readable 白名单

| 状态 | `is_readable()` | 说明 |
|---|---|---|
| `Active` | 是 | 健康主副本 |
| `ReshardingScaleDown` | 是 | 重分片缩容中，视作 Active |
| `ActiveRead` | 是 | 对读者 Active、对写者 Partial |
| `Initializing` | 否 | 集合/分片正在创建 |
| `Listener` | 否 | 收数据但不用作搜索 |
| `Partial` / `ManualRecovery` | 否 | 部分加载/人工恢复 |
| `Recovery` / `PartialSnapshot` | 否 | 快照/外部恢复中 |
| `Resharding` | 否 | 重分片目标片，追平前不读 |
| `Dead` | 否 | 故障 |

`peer_is_readable` 再叠一条 `!is_locally_disabled(peer_id)`，所以真正参与扇出的副本必须同时满足"状态可读"与"未被本地禁用"。

### ResolveCondition：两种合并规则

```rust
pub enum ResolveCondition { All, Majority }

impl ResolveCondition {
    fn resolution_count(&self, num_replicas: usize) -> usize {
        match self {
            Self::All => num_replicas,
            Self::Majority => num_replicas / 2 + 1,
        }
    }
}
```

`CountResult` 的合并最能说明差异：`All` 取所有 count 的最小值（只有所有副本都至少数到这么多的部分才算可信），`Majority` 取中位数（过半副本认可的那个值）。搜索结果的合并则是按点 id 做交集/多数集，逻辑写在 `Resolve for Vec<ScoredPoint>` 一类的实现里。

### 扇出循环的候选结构

`execute_cluster_read_operation` 把每个候选副本表示成 `(peer_id, BoxFuture)`：本地对象的 future 打上 `true` 标记（用于 `is_local_operation_resolved`），远端打 `false`。候选列表经本地优先/哈希排序/`shuffle` 后放进 `FuturesUnordered`，初始只取 `required + read_fan_out_factor` 个并发跑，其余留在 `operations` 迭代器里按需补位。三个 `pin` 住的条件源——操作完成的 `pending_operations`、`update_watcher`、扇出延迟 `fan_out_delay_sleep`——在 `tokio::select!` 里竞争，谁先触发谁决定下一步。

### Resolver：搜索结果合并的真正骨架

`CountResult` 的合并只是一行取最小值/中位数，搜索结果的合并则要复杂得多，核心是 `resolve.rs` 里的 `Resolver<Item, Id, Ident, Cmp>`。它有四个字段：`items: HashMap<Id, ResolverRecords>` 按点 id 归集各副本的同一条记录，`identify` 从 Item 取出 id，`compare` 判断同一 id 的两条记录是否"内容相同"。`Resolver::resolve` 先把各副本的点全部 `add_all` 进这张表，再用 `condition.resolution_count(items.len())` 算出门槛——`All` 门槛等于副本数（每个副本都得有这条且内容一致），`Majority` 门槛是半数加一。

### 坐标法：不复制内容就能选出被认可的点

`Resolver` 选点的手法很巧：它不直接拷贝 Item，而是给每个被认可的 Item 收集一组"坐标"（副本号 + 在该副本结果里的位次），存进 `HashSet`。`resolved_coords` 就是所有满足 `count >= resolution_count` 的 Item 的坐标并集。随后有一处剪枝：`is_consistent = resolved_coords.len() == all_items_len`，如果所有坐标都被认可（各副本结果完全一致），就直接返回第一个副本的结果，跳过整轮过滤——这是热路径上的快捷方式，健康集群里绝大多数搜索读都走这条支，合并成本接近零。

`FacetResponse` 的合并复用同一套 `MergeInOrder`：先按值把各副本的计数聚成 `HashMap<FacetValue, Vec<CountResult>>`，滤掉出现次数不足 `resolution_count` 的值，再对每个值用 CountResult 的规则合并，最后用 `MergeInOrder::new(filtered_iters, |hit| hit.value.clone(), resolution_count)` 按原顺序收拢。`Vec<RecordInternal>` 与 `Vec<Vec<ScoredPoint>>` 则各自调 `Resolver::resolve`，前者按 `record.id`、后者按 `point.id` 归集——后者多了 `transposed_iter` 一步，把"按副本分组"转成"按查询批次分组"，让一次批量查询里每个批次的 Top-k 分别做一致性合并。

## 怎么实现的

### 第一步：入口分两条路

`execute_read_operation` 是不带一致性参数、不需要合并的原始读：本地优先，扇出 1 个，取一份返回。`execute_and_resolve_read_operation` 才是带 `ReadConsistency` 与 `Resolve` 的版本——`local_only` 为真时两者都直接走 `execute_local_read_operation`，只读本地、不做任何扇出。这一层短路意味着显式要求 `all` 但设置 `local_only=true` 时，一致性参数被完全忽略，这是调用方要自己注意的语义。

### 第二步：统计副本规模

`execute_and_resolve_read_operation` 从 `peer_state(this_peer_id())` 判断本地副本是否存在（`local_count`），从 `peer_is_readable`/`peer_is_initializing` 判断本地是否可读/初始化中，再遍历 `remotes` 统计远端的可读数与初始化数。四个量合成 `total_count = local_count + remotes_count`、`active_count`、`initializing_count`。注意 `total_count` 用的是"副本是否存在"，不是"是否可读"——一个 Dead 副本仍计入 total，所以 `Factor(3)` 在三副本但一个 Dead 时会要求 3 份响应，随后被第一道闸拦下。

### 第三步：match 出扇出数与合并条件

前面讲过的四分支 match 在这里执行，产出 `(required_successful_results, condition)`。这一步是纯计算，不碰 IO。`Factor` 的 `clamp` 保证扇出数落在 `[1, total_count]`。

### 第四步：两道闸——不足则拒、active 不够则下调

第一道闸 `active + initializing < required` 直接 `service_error`。第二道闸 `active < required` 时把 required 下调为 `max(required - initializing, active)`。这两条的顺序很重要：先判断"有没有足够的潜在容量"，再在潜在容量够但当前活跃不够时做折衷。如果反过来，可能把一个根本没有足够副本的请求下调到一个很低的 required，造成"安静地读到少数副本"的假一致。

### 第五步：扇出与合并

`execute_cluster_read_operation(read_operation, required, routing_token, Some(remotes))` 执行并发扇出，返回 `Vec<Res>`。随后按响应数收口：0 份返回 `Res::default()`，1 份直接返回，多份才调 `Res::resolve(responses, condition)`。0 份返回默认值而不是报错，是因为第二道闸已经保证 required 不会超过可用副本——流程走到这里仍 0 份，说明所有并发操作都瞬时失败，此时返回类型默认值是约定行为。

### 第六步：本地优先与打乱

默认路由下，候选列表把本地放首位、远端用 `rand::rng()` 打乱，让同一分片的多次读均匀分散到不同远端，避免热点。`default_fan_out` 的规则：有 `RoutingToken`（确定性路由）或本地可读且更新已就绪时为 0，否则为 1。也就是说，本地副本健康时默认只查本地，不额外扇出——除非用户通过 `read_fan_out_factor` 配置覆盖，或一致性参数抬高了 `required`。`read_fan_out_delay_ms` 则控制"先查本地、稍等再补查远端"的延迟补位。

### 第七步：并发循环里的三种触发

`tokio::select!` 同时等三件事：一个候选操作完成、本地 `update_watcher` 触发、扇出延迟定时器到点。每次触发都调 `pending_operations.extend(operations.next())` 补一个候选进来。成功响应够数即 `break`；瞬时错误被收集并补位，非瞬时错误直接返回。`is_local_operation_resolved` 标记保证本地 future 只补位一次，`is_fan_out_delay_resolved` 保证延迟只触发一次。

### 第八步：RoutingToken 是另一条确定性通道

当请求带 `RoutingToken` 时，候选按 `token.peer_key(peer_id)` 稳定哈希排序（每个节点算出的顺序一致），本地优先被关闭、`default_fan_out` 强制为 0，读会黏在 token 的主副本上、只在失败时按哈希顺序回退。这条路径与 `ReadConsistency` 的扇出逻辑叠加：`required` 仍生效，但候选顺序固定而非随机。理解这一分支才能解释"为什么同一个 token 的请求在不同节点上落到同一个副本"。

### 第九步：合并规则由结果类型自己定义

`Res::resolve` 的 `Res: Resolve` 约束把合并责任交给结果类型。`CountResult` 用最小值/中位数，`FacetResponse` 按值过滤后合并，`ScoredPoint` 列表按 id 交集/多数集合并。所以"All 取交集"不是 `execute_read_operation.rs` 里写死的，而是 `resolve.rs` 里各实现按 `ResolveCondition` 各自完成的——扇出层只负责把条件传下去。

### 第十步：强一致读拒绝空转的意义

两道闸合起来的效果是：当用户要求 `all`（需要全部副本响应）但只有一个副本可读时，请求直接失败，而不是"用一个副本的结果假装满足 all"。这是强一致读的诚实性边界——宁可报错也不给出看似一致实则只来自单一副本的结果。对调用方来说，这意味着设置 `all` 之前必须确认副本集足够健康，否则会把"副本不足"暴露成查询错误。

<figure class="wiki-viz" data-viz="qdrant-read-consistency-stale-vs-caught-up" data-kind="state-diff" data-title="写后立即读时两副本新旧并存，与等追齐后读新的差异"></figure>

## 一次操作里数据怎么变

三副本分片，副本 A（本地，Active）、B（Active）、C（Initializing），客户端先写 points=42，再分别用不同一致性读。

| 时刻 | 副本 A | 副本 B | 副本 C | 读法 | 结果 |
|---|---|---|---|---|---|
| t0 写入后 | 42 | 41 | 追数据中 | 不写（Factor(1)） | 打本地 A，读到 42 |
| t0 写入后 | 42 | 41 | Initializing | `"quorum"` | required=3/2+1=2，但 active+initializing=2+1=3 够；required 不下调；扇出 2 个（A、B），All 合并：A=42、B=41 不一致，按交集规则可能丢点 |
| t0 写入后 | 42 | 41 | Initializing | `"all"` | required=3，active+initializing=3 够；active=2<3，下调为 max(3-1,2)=2；问 A、B，All 合并 |
| t1 C 追平，全 Active | 42 | 42 | 42 | `"all"` | required=3，问三个，全同意，稳定读到 42 |

这张表暴露了一个重要事实：一致性参数控制的是"问几个、怎么合"，**不控制副本何时追上**。t0 时 B 还是 41，`quorum`/`all` 问到 B 就会拿到旧值——"全同意"的合并规则会让这类不一致点被过滤掉，看起来像"读不到刚写的点"，而不是"读到错的旧值"。真正想读到自己刚写的值，要么等复制追平，要么把写也设成强一致（f68 的 `WriteOrdering::Strong`）。这也是"强一致读"这个名字容易误导的地方：它保证的是多副本结果的合取规则，不是"一定能读到最新写入"。

`Resolver` 的合并规则决定了 t0 时"读不到"的具体表现。假设 A 返回 `{42, 41, 7}`、B 返回 `{41, 7}`（B 还没收到 42 与另一次删除），`All` 的门槛是 2：42 只在 A 出现、count=1 被淘汰；41 与 7 两边都有且内容一致，留下。于是结果里 42 消失——不是因为服务返回了旧值 41，而是因为 42 没达到"所有副本都认可"的门槛。换句话说，强一致读在这里牺牲了"读己之写"，换来"绝不返回被单一副本声称、其他副本不认的数据"。调用方若把这种读用于写后断言，会把"一致性过滤"误判成"写入丢失"——区分办法是用默认 `Factor(1)` 读本地确认写入是否落盘，再用一致性读确认多副本是否已追平。

`Resolver` 还留了一条巧妙的快路径：当各副本返回完全一致（`is_consistent` 为真）时直接返回第一个副本的结果，不做坐标收集与过滤。这意味着 t1 之后所有副本追平、写入不再发生时，强一致读的额外成本几乎为零——真正的开销只出现在副本结果有分歧的那段时间里。这也解释了为什么 qdrant 敢把 `all`/`majority` 做成按需选项而不是默认：健康集群上它们与单副本读差别很小，只有在副本滞后或故障时才会显出延迟与过滤代价。

再看响应数为 0 的边界。两道闸保证 required 不超过可用副本，所以走到扇出时所需副本都在；但若这些并发请求全部瞬时失败，`Vec<Res>` 为空，收口逻辑返回 `Res::default()`——对搜索就是空结果、对 count 就是 0。这与"副本不足"的 service error 是两种不同的失败：前者是"请求发出去了但都失败"，后者是"根本不够条件发起"。调用方若只看"有没有报错"会漏掉前者，正确的做法是结合结果类型判断空结果是否可信。

最后看副本不足的情况：假设 A Active、B Dead、C Dead，total=3、active=1、initializing=0。请求 `"all"` 时 required=3，`active+initializing=1 < 3`，第一道闸直接报 service error——即使只想要一个副本的结果也拿不到，因为你明确要求了 all。而默认 `Factor(1)` 时 required=1，`active=1` 够，正常读 A。这就是"强一致读拒绝空转"的具体表现。

## 关键取舍

### 取舍一：默认 Factor(1) 而不是默认 all

默认 all 会让每次查询都打全部副本，延迟与网络开销翻倍。qdrant 选默认单副本，把"要不要强一致"交给调用方按场景决定。**用"默认低延迟"换掉了"默认强一致"**——好处是常规查询快，代价是不了解这个默认值的开发者会以为"写入后立即读"必然读到最新。

### 取舍二：Quorum 少问严合，Majority 全问宽合

如果用户文档与代码命名对不上，实现选择了明确的两维度拆分：`Quorum` 控制扇出数（半数加一），`Majority` 控制合并条件（过半同意）。这让"少问但严合"与"全问但宽合"两种策略都能表达。**用"两个正交参数"换掉了"一个强度旋钮"**——代价是四选项不再是线性强度梯度，需要理解两个维度才能选对。

### 取舍三：可读副本不足直接报错，不降级

第一道闸宁可让强一致读失败，也不用少数副本的结果冒充满足要求。这守住了强一致语义的诚实性。**用"可用性下降"换掉了"语义欺骗"**——在副本不健康的集群里，`all` 请求会持续失败，运维必须修复副本而不是靠降级掩盖。

### 取舍四：本地优先 + 随机打乱而非固定顺序

默认本地可读时先读本地（最低延迟），远端打散避免热点；有 `RoutingToken` 时改用确定性哈希排序，牺牲负载均衡换取"同一 token 黏在同一副本"。**用"两条路由模式"换掉了"一种顺序走天下"**——代价是读路径多了一个需要理解的分支条件。

### 取舍五：合并逻辑下放结果类型

扇出层只传 `ResolveCondition`，具体怎么合由 `Resolve` trait 的各实现决定。这让 Count、Facet、搜索结果各自用最合适的规则（最小值/中位数/交集）。**用"trait 分派"换掉了"一处巨型 switch"**——代价是"All 到底怎么合"要跳到 `resolve.rs` 对应实现才看得见。

## 边界与常见误解

**误解一：以为 `quorum` 是"问全部副本取多数"。** 实现里正相反：`Quorum` 是 `total/2+1` 份响应 + `ResolveCondition::All`（全同意）；`Majority` 才是问全部 + `ResolveCondition::Majority`（过半同意）。用户文档的措辞与代码命名对不上，判断行为必须看 match 分支。

**误解二：以为 `all` 一定能读到最新写入。** 它只保证"问到的所有副本结果按 All 规则合并"，不保证副本已追上最新写。写后立刻读若某副本还是旧值，All 规则会让该点被过滤掉——表现为"读不到"，而不是"读到旧值"。要读己之写需配合写侧强一致或等待复制。

**误解三：以为不设一致性就是强一致。** 默认是 `Factor(1)`，只打一个副本，是最弱的一档。`local_only=true` 时连一致性参数都被忽略，直接读本地。

**误解四：以为 Initializing/Listener 副本会被扇出。** 不会。`is_readable()` 白名单只含 `Active`、`ReshardingScaleDown`、`ActiveRead`；`peer_is_readable` 还要求未被本地禁用。Initializing 只被计入"潜在容量"参与数量判断，不作为响应来源。

**误解五：以为 `Factor(N)` 里 N 大于副本数会报错。** 不会，它被 `clamp(1, total_count)` 夹到合法上限。只有 N=0 在校验期被拒。

**误解六：以为响应数为 0 会报错。** `execute_cluster_read_operation` 之后的收口逻辑是 0 份返回 `Res::default()`、1 份直接返回、多份才合并。报错发生在扇出之前的数量闸（副本不足）与扇出之中（所有操作失败且不足 required）两处。

**误解七：以为 `RoutingToken` 与 `ReadConsistency` 互不干扰。** 带 token 时候选改按稳定哈希排序、本地优先关闭、`default_fan_out` 强制 0，但 `required_successful_results` 仍由一致性参数决定——两条机制叠加在同一条扇出路径上。

**误解八：以为扇出数是固定的。** 初始并发是 `required + read_fan_out_factor`，运行中的 `update_watcher`、扇出延迟定时器、瞬时错误补位都会让实际打出的请求数超过 required。required 只是"至少要成功几份"，不是"最多打几个"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/operations/consistency_params.rs` | `ReadConsistency` | `Factor`/`Type` 两变体，默认 `Factor(1)` |
| `lib/collection/src/operations/consistency_params.rs` | `ReadConsistencyType` | `All`/`Majority`/`Quorum` 三选项 |
| `lib/collection/src/shards/replica_set/execute_read_operation.rs` | `execute_and_resolve_read_operation` | 统计副本数、四分支 match、两道闸、扇出与合并 |
| `lib/collection/src/shards/replica_set/execute_read_operation.rs` | `execute_cluster_read_operation` | 候选排序、并发扇出循环、三种补位触发 |
| `lib/collection/src/shards/replica_set/replica_set_state.rs` | `ReplicaState` | `is_readable()` 白名单 |
| `lib/collection/src/shards/replica_set/mod.rs` | `peer_is_readable` | 状态可读且未被本地禁用 |
| `lib/collection/src/shards/resolve.rs` | `ResolveCondition` | `All`/`Majority` 与 `resolution_count` |
| `lib/collection/src/shards/resolve.rs` | `CountResult` | 最小值/中位数两种合并示例 |

## 参考

- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`operations/consistency_params.rs` 与 `shards/replica_set/execute_read_operation.rs` 是本页符号出处。
- [Qdrant 文档：Read consistency](https://qdrant.tech/documentation/concepts/search/#read-consistency)：四种选项的用户侧说明（注意其中 majority/quorum 的措辞与实现命名对不上）。
- [Qdrant 文档：Replication](https://qdrant.tech/documentation/guides/distributed_deployment/#replication)：副本集、ReplicaState 与写复制的整体背景。

## 与主核 / AI 的关系

主核同样要在多副本间做读一致性选择，对照这一页，五条工程启示：

1. **把"问几个"和"怎么合"拆成两个维度。** `required_successful_results` 与 `ResolveCondition` 正交，让"少问严合"和"全问宽合"都能表达。给 agent 设计一致性接口时，一个"强度枚举"往往不够——两个正交旋钮能覆盖更多真实策略。

2. **默认值即语义。** 默认 `Factor(1)` 意味着"不设就是弱一致"。默认值要和文档一起讲清楚，否则调用方会误以为默认强一致——这是接口设计里最常见的隐性契约。

3. **拒绝空转比降级更安全。** 副本不足时强一致读直接报错，不用少数结果冒充。给 agent 的错误处理规则也应如此：宁可显式失败，也不要静默降级到不满足契约的结果。

4. **命名与文档要对齐实现。** 用户文档说 majority 是"发半数加一"，代码里却是 Quorum 少问、Majority 宽合。这类错位会长期误导使用者——写文档前先回代码确认分支，比照着名字猜语义可靠。

5. **合并规则下放给结果类型。** `Resolve` trait 让 Count、Facet、搜索结果各用最合适的合并逻辑。给 agent 设计多类型结果的聚合层时，"通用扇出 + 类型自合"比"一处巨型 switch"更易扩展。
