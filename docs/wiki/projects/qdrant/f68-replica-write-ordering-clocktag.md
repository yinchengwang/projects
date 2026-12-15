---
project: qdrant
feature: replica-write-ordering-clocktag
title: Replica同步写：WriteOrdering与ClockTag
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/replica_set/update.rs
    symbols: [update_with_consistency, leader_peer_for_update, update, update_impl, forward_update, UPDATE_MAX_CLOCK_REJECTED_RETRIES, run_update_futures]
  - path: lib/collection/src/operations/point_ops.rs
    symbols: [WriteOrdering, Weak, Medium, Strong]
  - path: lib/shard/src/operations/mod.rs
    symbols: [ClockTag, ClockToken, OperationWithClockTag]
  - path: lib/collection/src/shards/replica_set/clock_set.rs
    symbols: [ClockSet, ClockGuard, Clock, tick_once, advance_to]
  - path: lib/collection/src/shards/local_shard/clock_map.rs
    symbols: [ClockMap, advance_clock_and_correct_tag, advance_clock_impl, Clock]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [SubmitOutcome, ClockRejected, Submitted]
---

# Replica同步写：WriteOrdering与ClockTag

## 先讲个场景

你向一个三副本的 qdrant 分片写一条向量。客户端只发一次 upsert，看起来是一次更新，但集群里躺着三份数据：本地一份、另外两个节点各一份。这三个节点各自有独立的 WAL、独立的段、独立的更新队列，谁也不共享内存。

问题立刻出现。第一，写从哪份开始？如果每个节点都各自接收请求，两个客户端并发改同一个点，三份副本的应用顺序可能不一致，最后各持不同的值。第二，怎么判断一条操作"旧"？节点 A 先收到 op1、节点 B 先收到 op2，两条操作谁先谁后必须有全局一致的判据，否则后到的旧操作会覆盖新值。第三，某个节点临时不可用时，这次写算成功还是失败？

qdrant 的答案分两层。`WriteOrdering` 决定"这次写从哪份副本发起"：`Weak` 就用本地、`Medium` 用当前存活的最高 ID 副本、`Strong` 用配置里的最高副本（不管它是否存活）。`ClockTag` 决定"这条操作到底新不新"：主副本给操作盖上一个逻辑时钟标记，转给其余副本，副本用 `ClockMap` 比较标记的 tick 与本地已见过的 tick，旧的直接拒绝、并把自己的当前 tick 回写给发送方，发送方换一个更新的时钟重试。这一页就把"选主 → 应用 → 转发 → 时钟裁决 → 失败兜底"这条链路逐段拆开。

## 一句话职责

用 `WriteOrdering` 为每次写选出一个主副本，由它给操作盖上 `ClockTag` 并应用到全部副本，副本以 `ClockMap` 的 tick 比较判定新旧、拒绝旧时钟并把当前值回写，发送方据此换新时钟重试，写失败达阈值则摘除故障副本。

## 机制是什么

### 两层问题的分工

选主与定序是两件独立的事。`WriteOrdering` 是客户端可见的请求参数（`weak`/`medium`/`strong`），只决定"这次写先落到哪个副本"，是一致性与可用性的旋钮。`ClockTag` 是节点间内部携带的元数据，不暴露给客户端，负责让同一条操作在三份副本上按同一顺序应用。前者解决"入口在哪"，后者解决"先后怎么定"。把两者混在一起想，就会误以为 `Strong` 是靠 ClockTag 实现的——其实 `Strong` 只是选了一个固定的入口，顺序仍由时钟标记裁决。

### 主副本只有一份，其余靠转发

`update_with_consistency` 先调 `leader_peer_for_update(ordering)` 选主：拿不到主就报 service error。如果主就是本节点，走本地 `update`；否则调 `forward_update` 把请求转给主节点，由主节点完成整条写链路。**客户端请求落在非主节点时，它自己不写，只是转发**。这一点解释了为什么"副本不是各自独立写入"——只有被选中的主会真正应用并驱动其余副本。

### 一条操作盖一个时钟标记

主副本在 `update_impl` 里调 `clock.tick_once()` 取当前时钟的一个新 tick，用 `ClockTag::new(this_peer_id, clock.id(), current_tick)` 造标记，再包成 `OperationWithClockTag` 发给本地与全部远端副本。标记里装着 `peer_id`（哪个节点发起）、`clock_id`（哪只逻辑时钟）、`clock_tick`（第几拍）、`token`（唯一令牌）、`force`（是否绕过检查）。本地与各远端收到的是**同一份标记、同一条操作**——不是各写各的。

### 副本用 ClockMap 裁决新旧

每个本地分片持有一张 `ClockMap`，按 `(peer_id, clock_id)` 记着它见过的最近 tick 与 token。`advance_clock_and_correct_tag` 调 `advance_clock_impl`：若标记的 tick 比本地记录的新，就推进本地记录并接受操作；若标记的 tick 等于本地记录但 token 相同，说明是同一条操作的重放，也接受；若 tick 更旧，就拒绝，并把标记的 `clock_tick` 改写成当前值回写给发送方。唯一的例外是 `force = true`，它无条件接受；而 `clock_tick = 0` 总是拒绝（初始化的时钟从 1 开始）。

<figure class="wiki-viz" data-viz="qdrant-replica-write-sequence" data-kind="sequence-diagram" data-title="主副本应用到本地再转发其余副本、旧时钟被拒后回写更新的时序往返"></figure>

### 三个有序旋钮的取舍

`Weak` 选 `this_peer_id()`（本地）作为主，不要求一致性，写最快，但两个节点并发写同一片时顺序靠时钟标记裁决，短时内可能不一致。`Medium` 选 `highest_alive_replica_peer_id()`（当前可成为真相源的存活副本中 ID 最大者），一致性与 leader 变更期间的短时可用性折中。`Strong` 选 `highest_replica_peer_id()`（副本列表里 ID 最大者，不管它是否存活），最一致，但那个副本挂了写就不可用。选主函数的差异只有这几行，却决定了整个写路径的可用性边界。

### 它不解决什么

ClockTag 不是分布式共识，它是"每个发起者一条单调逻辑时钟"的因果标记。不同 `peer_id` 的时钟 tick 不能直接比较——`ClockMap` 按 `(peer_id, clock_id)` 分键记录，各管各的。它也不保证线性一致性：`Weak` 下两个节点并发写同一片，谁的 tick 先进谁就赢，但客户端拿到的成功响应可能来自失败较少的那份副本。它更不管数据搬迁：分片在节点间迁移由 `ShardTransfer` 与 proxy 负责。

### 上下游是谁

上游是集合层的点操作经 `SplitByShard` 拆到各分片后，对每个副本集调用 `update_with_consistency`。下游是本地分片的 `submit_update`（写 WAL、进更新队列）与远端分片的 `RemoteShard::update`（gRPC 转发）。横向邻居是 `ClockSet`（限制集群并行的逻辑时钟数量，上限 64）与 `ReplicaSetState`（决定哪些副本可更新、谁是真相源）。

## 数据结构长什么样

### WriteOrdering 三值

```rust
pub enum WriteOrdering {
    #[default]
    Weak,
    Medium,
    Strong,
}
```

默认值为 `Weak`。三者只影响 `leader_peer_for_update`：Weak 返回本节点，Medium 取 `peer_can_be_source_of_truth` 过滤后的最大 peer ID，Strong 取 `peers().keys().max()` 不过滤。Strong/Medium 在选到主后会加 `write_ordering_lock`，Weak 不加——这个锁保证同一时刻只有一个强/中序写的选主与转发在进行。

### ClockTag 的五个字段

```rust
pub struct ClockTag {
    pub peer_id: PeerId,
    pub clock_id: u32,
    pub clock_tick: u64,
    pub token: ClockToken,
    pub force: bool,
}
```

`peer_id` 标识发起节点，`clock_id` 是节点内时钟的编号，`clock_tick` 是逻辑时钟的拍数，`token` 是每次新建标记时随机生成的一个 u64，`force` 指示是否跳过时钟检查。`ClockMap` 的 key 就是 `(peer_id, clock_id)` 这个二元组，value 是 `(current_tick, token)`。token 的作用是区分"同一 tick 的两条不同操作"：tick 相同、token 不同的标记会被拒绝，避免两个客户端碰巧拿到同一拍却写了不同内容时被误判为重放。

| 字段 | 类型 | 谁写它 | 作用 |
|---|---|---|---|
| `peer_id` | `PeerId` | `ClockTag::new` 的发起方 | 区分不同节点的时钟命名空间 |
| `clock_id` | `u32` | `ClockGuard::id()` | 节点内并行时钟的编号 |
| `clock_tick` | `u64` | `clock.tick_once()` | 逻辑时钟拍数，判新旧的主依据 |
| `token` | `ClockToken`（u64） | `rand::random()` | 区分同 tick 的不同操作 |
| `force` | `bool` | 调用方 `.force()` | 绕过恢复态与时钟检查 |

### ClockSet 与 ClockGuard

`ClockSet` 持一个 `Vec<Arc<Clock>>`，上限 `DEFAULT_MAX_CLOCKS = 64`。`get_clock()` 遍历找第一个能 `try_lock` 的时钟，找不到且数量没到上限就新建一个。`ClockGuard` 是时钟的 RAII 句柄，实现 `Drop` 时 `release()`；`tick_once()` 推进一拍并返回当前值，`advance_to()` 在副本回写更新 tick 时把本地时钟往前推。限制时钟数量的注释写得很清楚：所有创建过的时钟会保留整个集群生命周期，限制数量等价于限制并行写数量——但 64 个足以覆盖所有合理场景。

### SubmitOutcome 的两种结果

本地分片提交更新后返回 `SubmitOutcome`：`Submitted` 表示操作已写进 WAL 并派发给更新 worker，带一个 `oneshot::Receiver` 供后续等待结果；`ClockRejected` 表示操作因时钟旧被拒，什么都没入队，只带回被改写过的 clock tag。这个二分是"重试而非丢弃"的基础——被拒的操作没有产生任何副作用，可以自由地换个时钟重发。

### 写一致性因子与最小成功数

`write_consistency_factor` 是集合配置里的另一个旋钮，决定一次写要多少副本确认才算成功。`update_impl` 用它算 `minimal_success_count = write_consistency_factor.min(replica_count)`：副本数只有两份时即使配置了因子 3，也会被钳到 2。它与 `WriteOrdering` 正交——ordering 管从哪写，consistency factor 管写下去要几份确认。一个管入口，一个管出口，混在一起就会误以为强序写天然要全部副本确认。

### 副本可更新状态的过滤

`is_peer_updatable` 与 `peer_can_be_source_of_truth` 决定哪些副本能参与写。`update_impl` 先快照可更新的远端分片，把不可更新的排除在并发更新之外；收尾时又要求至少一个成功结果来自 `peer_can_be_source_of_truth`（如 Active、Resharding 状态），否则即便成功数够也报错。这两道过滤把"Recovery/Dead 状态的副本不算数"写进了写路径，而不是靠调用方自己判断。

<figure class="wiki-viz" data-viz="qdrant-replica-clock-state" data-kind="collection-state" data-title="各副本 ClockMap 当前 tick 与写入状态、被拒操作留在重试队列的集合状态"></figure>

## 怎么实现的

### 第一步：入口选主

`update_with_consistency` 第一件事是 `leader_peer_for_update(ordering)`。三个分支分别返回本节点、存活真相源的最大 ID、副本列表最大 ID。没有主（比如 Strong 指定的副本已从副本集移除）就直接返回 service error。选主后若主是别人，走 `forward_update` 分支：在该分支里，若错误是 transient，会拿 `replica_state.read()` 把主副本标记为 locally disabled（`add_locally_disabled`），再返回 service error——这就是"转发瞬断就摘除该副本"的落点。

### 第二步：主副本加锁并进本地路径

主是本节点时，Strong/Medium 会 `write_ordering_lock.lock().await` 拿写序锁，Weak 不拿。然后调 `update`。这个锁让强/中序写的"选主 + 应用"串行化，避免两个并发强写各自选了不同的主。锁持有到本次 `update` 完成才释放。

### 第三步：取时钟并盖标记

`update` 先拿 `clock_set` 的 `ClockGuard`（超时则返回 timeout 错误），进入重试循环。`update_impl` 里先快照可更新的远端分片、判断本地是否可写，然后 `clock.tick_once()` 取新 tick，`ClockTag::new` 造标记，`OperationWithClockTag::new` 把操作与标记绑在一起。**这一步在整个重试循环里每轮都重新做**——重试时拿到的是新 tick 与新 token，这正是"旧时钟被拒后换新时钟重试"的实现。

### 第四步：本地与远端并发应用

`update_impl` 把本地提交与所有远端更新放进同一个 future 集合，由 `run_update_futures` 按 `update_concurrency` 并发执行。本地走 `submit_update`（写 WAL 后派发），远端走 `remote.update`。如果本地提交返回 `ClockRejected`，它不进 WAL、不入队，于是这一轮所有副本都可能返回 ClockRejected，触发外层重试。各副本返回的结果里带着 echo 的 clock tag，主副本取所有成功结果中最大的 tick，`clock.advance_to(new_clock_tick)` 把自己的时钟推到最新——这样下一轮重试不会又用旧 tick。

### 第五步：副本侧时钟裁决

本地分片 `submit_update` 里，WAL 追加前会调 `ClockMap::advance_clock_and_correct_tag`。`advance_clock_impl` 按 `(peer_id, clock_id)` 查表：新键且 tick > 0 就初始化并接受；已有键走 `Clock::advance_to`——tick 更大就更新 tick 与 token 并接受，tick 相同且 token 相同（同一操作重放）也接受，否则拒绝。被拒时把标记的 `clock_tick` 改写成当前值回写，发送方拿到后就能 `advance_to`。`force = true` 的操作（恢复期内部使用）无条件接受。

### 第六步：重试上限

`update` 的循环最多 `UPDATE_MAX_CLOCK_REJECTED_RETRIES = 3` 次。每轮 `update_impl` 返回 `Some(result)` 就成功返回；返回 `None`（表示全被拒）则记一条 warn（tick 非零时才记，`clock_tick = 0` 的拒绝是预期行为），换时钟再来。三次都被拒则返回 service error："Failed to apply operation ... after 3 attempts, all attempts were rejected"。**被拒的操作不会被丢弃成"成功"，也不会无限重试**。

### 第七步：成功数与失败兜底

`update_impl` 收齐结果后，按 `write_consistency_factor.min(replica_count)` 算最小成功数。若有失败但成功数够，就把失败的副本交给 `handle_failed_replicas` 摘除——前提是至少有一条 `UpdateStatus::Completed` 的完整成功；若只有 Acknowledged/ClockRejected/WaitTimeout，则只摘除 transient 错误的副本。若成功数不够，直接返回第一个错误。最后还有一道闸：成功结果里必须至少有一个来自 `peer_can_be_source_of_truth`（Active 等可当真相源的状态），否则报 service error——Acknowledged 但没人真正落稳，不算成功。

### 第八步：结果合并与回写

多个成功结果由 `merge_successful_update_results` 合并：状态取优先级最高的（`WaitTimeout > ... > ClockRejected`，`Completed` 与 `Acknowledged` 按枚举优先级），具体内容取 peer ID 最大那份以保证确定性。重试机制保证走到合并时不会有 ClockRejected 混进来——源码有 `debug_assert` 断言这一点。客户端最终看到的是一份统一的 `UpdateResult`，完全不知道背后选过主、盖过时钟、拒过几次、转发过几轮。

<figure class="wiki-viz" data-viz="qdrant-replica-write-fork" data-kind="flow-chart" data-title="时钟被拒换新时钟重试、转发瞬断摘除副本、成功数不足报错的分叉"></figure>

## 一次操作里数据怎么变

以三副本（peer 1/2/3）、客户端在 peer 1 发 `weak` 写、点 id=42 为例，看一次成功写里数据形态怎么变。

| 步 | 动作 | peer 1（主/本地） | peer 2（远端） | peer 3（远端） |
|---|---|---|---|---|
| 0 | 初始 | ClockMap 空，无点 42 | ClockMap 空 | ClockMap 空 |
| 1 | 选主（Weak） | 主 = peer 1 | — | — |
| 2 | `tick_once()` | clock tick=1，造 tag(1,0,1,token) | — | — |
| 3 | 盖标记并发 | tag 写入本地 WAL | 收到 tag(1,0,1) | 收到 tag(1,0,1) |
| 4 | 副本裁决 | 接受，点 42 入队 | tick 1 > 0，接受 | tick 1 > 0，接受 |
| 5 | 回写结果 | 收齐 3 份成功 | echo tag(1,0,1) | echo tag(1,0,1) |
| 6 | 合并返回 | `UpdateResult{Completed}` | — | — |

第 4 步里三份副本都第一次见到 `(peer=1, clock_id=0)` 这个 key，tick=1 > 0 于是初始化并接受，各自把 `ClockMap` 记为 `(1,0) → (1, token)`。三份数据从"无点 42"变成"都有点 42"，靠的是同一条带标记的操作，而不是三次独立写入。

### 旧时钟被拒的一次重试

紧接着，另一个客户端在 peer 3 也写点 42，选主得 peer 3。此时 peer 3 的时钟从没给 peer 3 自己发过标记，`tick_once()` 得到 1，tag(3,0,1)。但 peer 1/peer 2 的 ClockMap 里 `(peer=3, clock_id=0)` 还没记录——第一次见，tick=1 > 0，仍接受。真正出现拒绝是这种情形：peer 3 先前已经发过 tick=5，某个慢请求带着 tick=3 到达 peer 1，而 peer 1 的 `(3,0)` 已经是 5。此时 `advance_clock_impl` 返回 `(false, 5)`，把标记改写成 tick=5，本地不写 WAL、不入队。peer 3 收到回写后 `clock.advance_to(5)`，下一轮用 tick=6 重发，三副本才接受。**旧操作被拒而不是被应用，重写时钟后重发**——这就是"不丢弃"的语义。

### 转发瞬断的摘除

若主是 peer 2，peer 1 走 `forward_update` 把请求转过去，但 peer 2 此时网络瞬断返回 transient 错误（由 `CollectionError::is_transient` 判定）。peer 1 不自己写，而是拿 `replica_state.read()` 把 peer 2 标记为 locally disabled（`add_locally_disabled`），再返回 service error。这里有个细节：`from_state` 会过滤掉已经是 Partial/Recovery 状态的副本，不对它们重复摘除。后续请求选主时 peer 2 已不在可更新集合里（Weak 下本地仍可写，Medium 下 `highest_alive_replica_peer_id` 不再选它），故障副本被隔离，数据靠另一条恢复路径从存活副本追齐。

### 转发失败与主节点直写的差异

还要区分"转发失败"和"主节点自己写失败"。前者发生在请求落到非主节点时，由转发方摘除主副本；后者发生在主节点 `update` 内部，由 `handle_failed_replicas` 摘除失败的远端副本。两条路径都汇到"失败副本被隔离、成功仍要满足最小成功数"这个共同终点，但触发点不同——一个是入口转发层，一个是副本应用层。客户端只看到 service error 或成功回执，看不见是哪一层摘的副本。

### 重试三次全被拒的收尾

三次重试全返回 ClockRejected 时，`update` 返回 service error，文案里带着操作摘要与"after 3 attempts, all attempts were rejected"。这个错误是刻意的失败优先：与其用旧时钟覆盖新值造成静默的数据错乱，不如明确告诉调用方"这次写没成功，请重试"。调用方重试时会走一条全新的 `update_with_consistency`，重新选主、重新取时钟，不再是旧请求的重放。

## 关键取舍

**可用性 vs 一致性（WriteOrdering 三档）。** Weak 最快但短时可能不一致，Strong 最一致但主挂了就不可用。把旋钮交给调用方，而不是库里定死一种——不同业务对"写成功"的定义不同。代价是开发者必须理解三档的语义，选错 Strong 会在主节点故障时拿到错误。

**一条主写 vs 三份独立写。** 由主盖章、并发转发，保证三副本应用同一条带标记的操作，避免各自接收请求导致顺序分叉。代价是主节点成为写路径的中心：非主节点收到的写要转发一跳，主节点挂掉时 Strong 写直接不可用。

**拒绝并重试 vs 丢弃或强写。** 旧时钟操作被拒后什么都不写，换时钟重发，保证不会被过期的写覆盖新值。代价是最多 3 次重试，高冲突下可能三次都被拒而报错——这个报错是刻意的，比悄悄写错好。

**时钟数量上限 64。** `ClockSet` 限制并行逻辑时钟数，因为所有时钟要保留整个集群生命周期。好处是内存与状态有界，坏处是超过 64 个并发写会阻塞在 `get_clock()` 直到有交易释放——用等待换有界资源。

## 边界与常见误解

- **以为三个副本各自接收写请求，其实非主节点只转发。** `update_with_consistency` 在主不是本节点时调 `forward_update`，本节点自己不写；只有被选中的主才应用并驱动其余副本。
- **以为 `Strong` 是靠 ClockTag 实现强一致，其实它只是选固定入口。** Strong 选 `highest_replica_peer_id()` 不管存活与否，保证入口唯一；顺序仍由 ClockTag 裁决，两者是正交的。
- **以为不同节点的 tick 可以直接比大小，其实 ClockMap 按 `(peer_id, clock_id)` 分键。** peer 1 的 tick=5 与 peer 2 的 tick=3 在不同命名空间，互不比较；token 还用来区分同 tick 的不同操作。
- **以为被拒的操作被丢弃，其实它原封不动可以重试。** `SubmitOutcome::ClockRejected` 没有写 WAL、没有入队，外层 `update` 换新 tick 与新 token 重发，最多三次。
- **以为 `clock_tick = 0` 的拒绝是异常，其实它是预期行为。** 时钟从 1 开始，tick=0 的操作总被拒；源码特意只在非零 tick 被拒时才记 warn。
- **以为返回 Acknowledged 就算写成功，其实还要有真相源落稳。** `update_impl` 最后要求成功结果里至少有一个来自 `peer_can_be_source_of_truth`，否则报 service error——Acknowledged 不算稳。
- **以为转发失败就本节点补写，其实会摘除主副本并报错。** `forward_update` 遇 transient 错误调 `add_locally_disabled` 标记主副本不可用，返回 service error，不会在本地兜底写。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/shards/replica_set/update.rs` | `update_with_consistency` | 选主、加锁、本地写或转发的入口 |
| `lib/collection/src/shards/replica_set/update.rs` | `leader_peer_for_update` | 三档 WriteOrdering 到主副本的映射 |
| `lib/collection/src/shards/replica_set/update.rs` | `update_impl` | 盖 ClockTag、并发应用、收齐结果 |
| `lib/collection/src/shards/replica_set/update.rs` | `UPDATE_MAX_CLOCK_REJECTED_RETRIES` | 时钟被拒的重试上限 3 |
| `lib/collection/src/shards/replica_set/update.rs` | `run_update_futures` | 本地与远端更新的并发执行 |
| `lib/collection/src/operations/point_ops.rs` | `WriteOrdering` | Weak/Medium/Strong 三值，默认 Weak |
| `lib/shard/src/operations/mod.rs` | `ClockTag` | 五字段时钟标记结构 |
| `lib/shard/src/operations/mod.rs` | `OperationWithClockTag` | 操作与标记的绑定 |
| `lib/collection/src/shards/replica_set/clock_set.rs` | `ClockSet` | 上限 64 的时钟池 |
| `lib/collection/src/shards/replica_set/clock_set.rs` | `ClockGuard` | 时钟 RAII 句柄，`tick_once`/`advance_to` |
| `lib/collection/src/shards/local_shard/clock_map.rs` | `ClockMap` | 每分片记录见过的 tick 与 token |
| `lib/collection/src/shards/local_shard/clock_map.rs` | `advance_clock_impl` | 新旧裁决与标记回写的核心 |
| `lib/collection/src/shards/local_shard/shard_ops.rs` | `SubmitOutcome` | Submitted 与 ClockRejected 两种提交结果 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`replica_set/update.rs`、`clock_set.rs`、`clock_map.rs`，本页所有符号的出处。
- [Qdrant 官方文档：副本与写一致性](https://qdrant.tech/documentation/guides/distributed_deployment/#write-consistency)：write_consistency_factor 与 ordering 的语义。
- [Lamport 逻辑时钟论文](https://lamport.azurewebsites.net/pubs/time-clocks.pdf)：逻辑时钟判定事件先后的经典方法，ClockTag 的理论背景。

## 与主核 / AI 的关系

主核（`engine/db/`）是单机内核，没有副本写路径，但"选主 + 逻辑时钟裁决 + 拒绝重试"是任何分布式写系统都要回答的三问。对照这一页，五条工程启示：

1. **入口选择与顺序裁决要分开。** `WriteOrdering` 管入口，`ClockTag` 管顺序，两者正交。给 agent 设计多副本写时，别把"从哪写"和"谁先谁后"揉成一个参数。
2. **单调逻辑时钟是廉价的因果判据。** 不需要全局物理时钟，一条单调递增的 tick 就够判定新旧。agent 的异步任务如果可能乱序到达，给每条消息盖一个发起者的单调标记，比依赖时间戳可靠。
3. **被拒要留重试的余地。** `ClockRejected` 不产生任何副作用，所以能安全重发。设计 agent 的写路径时，让"拒绝"成为无副作用的操作，而不是写一半再回滚。
4. **失败副本要能摘除。** 转发遇 transient 错误就标记 locally disabled，避免后续请求继续打到坏节点。agent 的 worker 池也该有类似的"失败即隔离"，而不是每次都重试同一个坏 worker。
5. **成功要有真相源兜底。** 收到 Acknowledged 不代表写稳了，必须有至少一个真相源确认。给 agent 定义"完成"时，要明确是哪一层确认，而不是收到回执就算。
