---
project: qdrant
feature: hashring-shard-placement
title: HashRing哈希环：分片位点上环
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/hash_ring.rs
    symbols: [HashRingRouter, HashRing, HASH_RING_SHARD_SCALE, ShardIds, HashRingFilter, start_resharding, commit_resharding, abort_resharding, is_in_shard, fair]
  - path: lib/common/common/src/stable_hash.rs
    symbols: [StableHash, StableHashed]
  - path: lib/collection/src/operations/mod.rs
    symbols: [SplitByShard, OperationToShard, split_iter_by_shard, point_to_shards]
---

# HashRing哈希环：分片位点上环

## 先讲个场景

你有一个装满向量的集合，最初建了三个分片，几百万个点按 ID 散落在上面。业务增长逼你扩到四个分片。最朴素的做法是重新算一遍"点 ID 对分片数取模"，把每个点重新分配——结果几乎全库的数据都要搬家，迁移期间集群忙于搬运，读写延迟一起抖。

你真正想要的是：加一个分片，只让新分片从老分片那里接走大约四分之一的数据，其余三个分片的绝大多数点原地不动。qdrant 的 `HashRing` 就是为这件事准备的。它把每个分片当成环上的一批位点，点 ID 经稳定哈希后落到环上某个位置，由该位置的位点决定归属分片。增删分片只是往环上加/删一批位点，受影响的只有新旧位点之间的那一小段弧——这正是"一致性哈希"的价值。

但 qdrant 的实现有两个容易被忽略的细节。第一，分片不是裸坐在环上的一个点，而是通过 `HashRing::fair` 按 `HASH_RING_SHARD_SCALE = 100` 展开成一百个虚拟位点（元组 `(shard, idx)`），让每个分片在环上均匀占一段而不是随机占一个点；第二，重分片期间 `HashRingRouter` 会同时持有 old 与 new 两张环，一个点可能同时命中两片，路由结果从单个 ID 变成 `ShardIds`（一个最多装两个 ID 的 `SmallVec`）。这两件事决定了"点落哪片"远不是一次取模那么简单。这一页就从环的结构讲到落位、增删节点的迁移范围，再到重分片期的双环过渡。

## 一句话职责

把分片按稳定哈希布置成环、把点 ID 映射到环上找到归属分片，并通过 fair 虚拟位点把数据均匀摊到每个分片；增删分片时只有相邻弧段上的点改变归属，重分片期用 old/new 双环让同一个点暂时命中两片。

## 机制是什么

### 环是什么：从裸位点到 fair 虚拟位点

`HashRing<T>` 有两个变体。`Raw` 变体只放一个 `hashring::HashRing<StableHashed<T>>`，每个节点在环上占一个位点；`Fair` 变体放的是 `hashring::HashRing<StableHashed<(T, u32)>>`，每个节点按 `scale` 展开成 `scale` 个位点。`HashRingRouter::single()` 用的正是 `HashRing::fair(HASH_RING_SHARD_SCALE)`，而 `HASH_RING_SHARD_SCALE` 是写死的常量 100。

为什么要有 fair：`Raw` 模式下每个分片只有一个位点，四个分片就四个位点，点落位的均匀程度完全取决于这四个哈希值在环上的间距——运气不好时某个分片可能占据半圈。`Fair` 模式把每个分片铺成一百个位点，一百个点把环切成许多细弧，各分片占的总弧长趋于相等，落位更均匀。源码注释说得很直白：`scale` 越高分布越均匀，但分片查找会变慢——因为环上的位点数变成 `分片数 × 100`。

### 落位：稳定哈希加一层包装

`HashRing::get` 先把查询键用 `StableHashed::wrap_ref` 包一层，再调用底层 `hashring` crate 的 `ring.get`，从返回的虚拟位点里解包出分片 ID。`StableHash` trait 在 `lib/common/common/src/stable_hash.rs` 里定义，为 `i32`、`u32`、`u64`、`usize` 以及 `(A, B)` 元组实现；`StableHashed<T>` 包一层后实现标准 `Hash`。所谓"稳定"是指：同一个点 ID 在不同进程、不同版本、不同 HashMap 随机种子下都哈希到同一个值——否则重启之后所有点的归属全变了，分片表就失去意义。用 `BuildHasherDefault<SipHasher24>` 作为环的 hasher，也是为了这种确定性。

落到环上以后由哪一片接住，是底层 `hashring` crate 的职责（沿哈希序找到归属节点）；qdrant 自己负责的是"用哪些位点表示分片"和"把位点映射回分片 ID"。把这个边界分清楚，就不会误以为 qdrant 自己实现了环查找算法。

### 增删节点为什么只动相邻弧段

`add(shard)` 先往 `nodes` 集合插分片 ID，插不进去（重复）就直接返回 `false`；插进去了再按变体往环里加位点：`Raw` 加一个 `StableHashed(shard)`，`Fair` 循环 `0..scale` 加一百个 `(shard, idx)`。`remove(shard)` 是对称操作，先从 `nodes` 移除，再按同样方式删掉对应位点。

一致性哈希的关键在于：加一个分片，只是在环上新插入一批位点；只有落在新位点与其前驱位点之间的点，归属才会从原分片变成新分片。其他点位置不变、归属不变。这与"重新取模"形成鲜明对比——取模改变了整个映射函数，所有点都要重算。分摊到 fair 的一百个虚拟位点上，迁移的粒度更细：新增第 N+1 个分片时，理想均分模型下大约 1/(N+1) 的数据需要迁移，分片越多单次迁移占比越小。

<figure class="wiki-viz" data-viz="qdrant-hashring-ring-graph" data-kind="graph-relate" data-title="哈希环上分片虚拟位点与点 ID 落位的环图关系"></figure>

### 重分片期的双环

`HashRingRouter` 有两个变体：`Single(HashRing<T>)` 和 `Resharding { old, new }`。普通状态只有一张环；重分片开始时 `start_resharding(shard, direction)` 把单环克隆成 old/new 两张，再根据方向改一张：`ReshardingDirection::Up`（加片）时从 old 删掉新分片、往 new 加上；`Down`（减片）时反过来，并且先断言 `new.len() > 1`，不允许把最后一片删掉。

这个不对称是刻意的：扩容时新片只在 new 环上，缩容时旧片只在 old 环上。查询走 `get`：单环直接返回一个分片；双环时把 old 和 new 的结果串起来再去重，得到 `ShardIds`——过渡期同一个点可能要同时读写新旧两片。`is_in_shard` 是个例外，它永远只看 new 环，用来判断"按最新视图，这个点属不属于指定分片"。重分片结束 `commit_resharding` 把 new 克隆成新的单环；中途放弃则 `abort_resharding` 反向改环，只有 old 与 new 完全相等时才退回单环，否则保持双环并告警。

### 它不解决什么

`HashRing` 只回答"点归哪片"，不回答"这条分片在哪个节点"——分片到节点的副本分布由副本集与共识层管理。它也不做负载均衡的实时反馈：环上位点均匀不等于数据均匀，点 ID 的分布若本身有偏，落到各片的数量仍会倾斜。它更不负责迁移本身：环的变化只决定"哪些点该搬"，真正的数据搬运是 `ShardTransfer` 的事。另外，环的查找性能随 `scale` 线性增长，fair 的均匀性是用查找成本换来的。

### 上下游是谁

上游是集合配置里的分片数与 `ShardingMethod`：自动模式下 `ShardHolder` 只维护一个以 `None` 为键的 router，自定义模式下每个分片键各有一张 router。下游是 `SplitByShard` trait：`point_to_shards` 拿点 ID 与 router 调 `ring.get`，`split_iter_by_shard` 按结果把一批操作拆成 `OperationToShard::ByShard`，逐片下发；按条件的删除等无法定位到具体点的操作走 `ToAll` 广播，不经过环。

## 数据结构长什么样

### HashRing 的两个变体

```rust
pub enum HashRing<T: Eq + StableHash + Hash> {
    Raw { nodes: HashSet<T>, ring: HashRing<StableHashed<T>, StableHashBuilder> },
    Fair { nodes: HashSet<T>, ring: HashRing<StableHashed<(T, u32)>, StableHashBuilder>, scale: u32 },
}
```

两个变体都带一份 `nodes: HashSet<T>`，它是"这个环里有哪些分片"的权威集合，`add`/`remove`/`contains`/`len`/`nodes` 都只读写它；`ring` 才是真正参与落位的哈希环。`Fair` 多出来的 `scale` 决定每个分片展开多少虚拟位点。`nodes` 与 `ring` 必须保持一致：`add` 先插 `nodes` 成功再往 `ring` 加位点，若 `nodes` 里已存在就直接返回 `false`，避免重复往环里塞同样的位点。

| 字段 | 变体 | 类型 | 作用 |
|---|---|---|---|
| `nodes` | Raw/Fair | `HashSet<T>` | 分片集合，判重与统计的依据 |
| `ring` | Raw | `HashRing<StableHashed<T>>` | 每片一位点的裸环 |
| `ring` | Fair | `HashRing<StableHashed<(T, u32)>>` | 每片 `scale` 个虚拟位点的环 |
| `scale` | Fair | `u32` | 虚拟位点数，启动时固定为 100 |

### Router 的双环形态

```rust
pub enum HashRingRouter<T: Eq + StableHash + Hash = ShardId> {
    Single(HashRing<T>),
    Resharding { old: HashRing<T>, new: HashRing<T> },
}
```

`ShardIds<T>` 是 `SmallVec<[T; 2]>`，注释写明两个 ID 是重分片下的最大预期数量——正是为双环过渡量身定做的。`get` 在 `Resharding` 分支把 old 与 new 的结果 `.chain()` 再 `.dedup()`，两环命中同一片时只留一个，所以返回值长度只能是 1 或 2。

### 稳定哈希包装

`StableHashed<T>` 是对任意 `T: StableHash` 的透明包装，自己实现 `Hash`，把底层值交给确定的 hasher。`StableHash` trait 为整数与二元组实现，这意味着 `(shard, idx)` 这个虚拟位点元组本身也能稳定哈希——fair 模式正是靠这一点把一百个位点散到环上。`StableHashBuilder = BuildHasherDefault<SipHasher24>` 固定了哈希算法，不依赖进程的随机种子。同一个分片 ID 无论在哪台机器、哪次重启，经 `SipHasher24` 得到的哈希值都一样，所以它在环上的位置是确定的；这也是"稳定"二字的全部含义——不是为了密码学安全，而是为了跨进程的可复现。

`HashRing::add` 在 Fair 分支里逐个构造 `StableHashed((shard, idx))` 并把它们交给底层环。位点编号 `idx` 从 0 数到 `scale - 1`，同一个分片的一百个位点彼此不同（因为二元组不同），但都在 `get` 时被解包回同一个分片 ID。换句话说，虚拟位点只是环内部的"锚点"，用来把弧长切细；对上层路由而言，一百个位点与一个位点没有区别，看到的都是同一个分片。这个设计让"均匀分布"成为环内部的细节，而不污染对外的分片语义。

### HashRingFilter 的用途

`HashRingFilter` 持有一张 `HashRing<ShardId>` 与一个 `expected_shard_id`，`expected_count` 用 `points / ring.len()` 估算每片应有点数，`is_in_shard` 判断 `ring.get(&point_id)` 是否等于预期的分片。它是从环派生出来的校验器：想知道一批点是否都落在预期分片，用它逐个检查，而不必走完整的分片路由路径；`expected_count` 则给出每片应有数量的估算基线。

<figure class="wiki-viz" data-viz="qdrant-hashring-migrate-steps" data-kind="step-machine" data-title="新分片上线接走环上相邻一段、其余分片不动的迁移推进"></figure>

## 怎么实现的

### 第一步：构造环

`HashRingRouter::single()` 只有一行：`Self::Single(HashRing::fair(HASH_RING_SHARD_SCALE))`。`HashRing::fair(scale)` 造一个空的 `nodes` 集合与一个用 `StableHashBuilder` 的底层环，记下 `scale`。此时环上没有位点，`is_empty` 为真。分片通过 `add` 逐个上线，`single()` 本身不往环里放任何分片。

### 第二步：分片上环

`add` 的写顺序值得注意：先 `nodes_mut().insert(shard)`，重复就返回 `false`；然后按变体展开位点。Fair 分支是 `for idx in 0..*scale { ring.add(StableHashed((shard, idx))) }`。一百次插入把这一个分片均匀地撒到环的各个区域——不是连续占一段弧，而是以一百个散点的方式占据总长约 1/N 的弧长之和。这也是 fair 名字的由来：不是让一个分片独占一段，而是让每个分片的"份额"由许多小段拼成。

### 第三步：点 ID 落位

`HashRing::get` 用 `StableHashed::wrap_ref(key)` 包住查询键，交给底层环查找。Raw 分支把结果 `StableHashed(shard)` 解包出分片；Fair 分支把 `StableHashed((shard, _))` 解包，丢掉虚拟位点编号，只保留分片 ID。也就是说，虚拟位点只是环上的"锚"，对调用方完全不可见——上层看到的永远是分片 ID。

### 第四步：单环与双环的分流

`HashRingRouter::get` 在 `Single` 分支直接转给内层环并收成 `ShardIds`；在 `Resharding` 分支分别查 old 与 new，`.chain()` 后 `.dedup()`。这就是为什么重分片期一个点会对应两个分片：它在新旧两张环上各有一个归属，读写都要兼顾两边，直到迁移完成。`is_in_shard` 不看 old，只看 new——它回答的是"按最新视图这个点属不属于指定片"，用于判定迁移是否到位。

### 第五步：开始重分片

`start_resharding` 先把单环克隆两份变成 `{old, new}`，再按方向改一边。扩容（Up）时 `old.remove(&shard)` 把新片从旧视图拿掉、`new.add(shard)` 把新片加进新视图；缩容（Down）时先断言 `new.len() > 1`，然后 `old.add(&shard)` 把被删片留在旧视图、`new.remove(&shard)` 把它从新视图拿掉。扩容与缩容互为镜像，但都保证"一个视图里有、另一个视图里没有"这个不变量，这正是过渡期能同时服务新旧路由的前提。

### 第六步：提交或中止

`commit_resharding` 取 new 克隆成单环，过渡结束。`abort_resharding` 反向操作：扩容的回滚是把新片从 new 拿掉、加回 old；缩容的回滚是把旧片加回 new、从 old 拿掉。它还会检查 old 与 new 是否已经相等（`old == new`），相等就直接退回单环，不相等则保持双环并告警——因为此时其他分片的迁移可能还在进行，不能单方面把 router 收成单环。

### 第七步：操作按分片拆分

路由结果最终交给 `SplitByShard`。`point_to_shards(point_id, ring)` 调 `ring.get` 返回 `ShardIds`，注释说明通常返回一个，重分片期可能多个。`split_iter_by_shard` 遍历一批点，按分片 ID 聚合，产出 `OperationToShard::ByShard`；无法定位到点的操作（如按过滤条件删除）走 `ToAll` 广播。带键写入时先由分片键选出对应的 router，再在这张环上按上面的步骤落位——环的逻辑本身不区分是否带键。

### 第八步：迁移范围由位点决定

增删节点时，环上被改动的只是新位点附近的一小段弧。`add` 之后，落在前驱位点与新位点之间的点归属变化，其余点的前驱位点没变，归属不变。fair 的虚拟位点让这个"相邻段"被切成许多小段，每个分片各让出一小部分，而不是某一个分片整片让出。这就是一致性哈希迁移成本低的机制来源:变更的是映射表的一小段，不是整个映射函数。

<figure class="wiki-viz" data-viz="qdrant-hashring-migration-curve" data-kind="curve-plot" data-title="节点数增加时单次扩容受影响数据占比的理想均分曲线"></figure>

## 一次操作里数据怎么变

以三个分片（A/B/C）、`scale = 100` 的 fair 环、一批六个点为例，看加第四个分片 D 前后发生了什么。下表的"归属"是 `HashRing::fair` 环上 `get` 的结果，迁移比例为理想均分模型下的估算。

| 步 | 动作 | 环上位点数 | 点归属变化 | 受影响比例 |
|---|---|---|---|---|
| 0 | 三片在环上 | A/B/C 各 100，共 300 | 六点分散落在 A/B/C | — |
| 1 | `add(D)` 插入 `nodes` | 300 | `nodes` 多一个 D，环未变 | 0 |
| 2 | 循环 100 次加 `(D, idx)` | 400 | 新位点切入若干弧段 | 部分点改判 |
| 3 | `get` 逐个重算六点 | 400 | 约四分之一改落 D，其余不动 | 约 1/4 |
| 4 | `split_iter_by_shard` 聚合 | 400 | 改动点被拆到 D，其余留在原片 | — |
| 5 | 后续 `ShardTransfer` 搬数据 | 400 | 只搬改判的点 | 约 1/4 |

第 1 步与第 2 步之间是一个容易忽略的中间态：`nodes` 已经包含 D，但底层的 `ring` 还没加 D 的位点。此时若有并发查询，`get` 完全看不到 D，仍按三片路由；`nodes` 的改动只影响 `len`/`contains` 这类元信息查询。这两步之间不是原子的，但对外可见的路由结果没有歧义——因为落位只查 `ring`。

第 3 步是迁移范围的真相：不是"D 均匀从 A/B/C 各拿一点"这种刻意的调度，而是 D 的一百个虚拟位点随机插入环的各个位置，每个位点从它的前驱那里截走一小段弧。某个分片可能让出多一点，另一个少一点，但总体上每个分片让出的弧长与它的份额成比例。fair 的 scale 越大，这个"截弧"越细碎、越均匀。

第 5 步要强调职责边界：环告诉你"哪些点改了归属"，但不会替你搬。真正的数据搬迁走 `ShardTransfer`，它按新路由把点送到 D，完成后由共识提交新的环状态。环本身只维护映射，不持有数据。

### 双环过渡期的一次读写

重分片扩容时，`start_resharding(D, Up)` 之后 router 变成 `{old: 三片环, new: 四片环}`。此时 `get(point)` 会查两张环：点在 old 上落 A、在 new 上落 D，返回 `[A, D]`。`split_iter_by_shard` 把这个点拆到两片，写入会同时打到新旧两侧，读取也要考虑两边。`commit_resharding` 之后 router 变成单环（new），`get` 只返回 `[D]`，双写期结束。若中途失败，`abort_resharding` 把 new 里的 D 移除，两环重新相等，退回三片单环。

## 关键取舍

**均匀性与查找成本的交换。** `HASH_RING_SHARD_SCALE = 100` 让每个分片铺成一百个虚拟位点，分布更均匀，但环上位点总数是 `分片数 × 100`，查找路径更长。源码注释明确点了这对矛盾：`scale` 越高越均匀，但分片查找越慢。选 100 是折中，不是越大越好。

**稳定哈希换掉取模。** 取模简单快速，但分片数一变全量重算；稳定哈希让映射只受"环上有哪些位点"影响，增删节点只动相邻弧段。代价是要维护一个 `hashring` 依赖、把点 ID 包成 `StableHashed`，并且不能随意更换哈希算法——换了就等于全库重映射。

**双环换过渡一致性。** 重分片期同时保留 old/new，让同一个点暂时命中两片，避免了"切换瞬间旧路由读到空片"的问题。代价是 `ShardIds` 变成可能有两个元素的 `SmallVec`、所有下游都要处理"一个点对两片"的情况，而且旧环要一直保存到提交或中止。

**`nodes` 与 `ring` 双份状态。** 用 `HashSet` 管分片集合、用 `hashring` 管落位，两者必须同步维护。好处是 `len`/`contains`/`nodes` 是 O(1) 的集合查询，不用去数环上位点；坏处是任何一处忘了同步就会出现"集合说有这片、环上找不到位点"的不一致，源码用"`nodes` 插入成功才加位点"的顺序把风险压到最低。

## 边界与常见误解

- **以为每个分片在环上只有一个位点，其实 fair 模式下有 100 个。** `HashRing::fair` 用 `(shard, idx)` 元组把每片展开一百个虚拟位点，位点散在环上而非连成一段，落位更均匀。
- **以为点 ID 直接按数值大小映射到分片，其实经过稳定哈希包装。** `StableHashed::wrap_ref` 把键包一层再交给 `SipHasher24`，目的是跨进程、跨重启结果不变；取模那种"ID 除以分片数"的直觉在这里不成立。
- **以为重分片期一个点只属于一片，其实 `HashRingRouter::get` 在双环下可能返回两片。** `ShardIds` 是 `SmallVec<[T; 2]>`，两片正是为重分片过渡准备的；`is_in_shard` 又只看 new 环，两者口径不同。
- **以为 `add` 上环就完成了迁移，其实它只改了路由表。** `add` 把位点插进环，让后续查询按新归属走；已存在的数据要由 `ShardTransfer` 搬运，环本身不移动任何点。
- **以为缩容可以删到最后一片，其实 `start_resharding` 的 Down 分支有断言。** `assert!(new.len() > 1, "cannot remove last shard from hash ring")` 明确禁止把新环删空。
- **以为 `abort_resharding` 无条件退回单环，其实只在 old 与 new 相等时才退。** 其他迁移还在进行时强行收成单环会丢失双环视图，源码选择保持双环并告警。
- **以为均匀环等于数据均匀，其实环均匀不代表点均匀。** fair 只保证位点均匀铺开，若点 ID 分布本身有偏，落到各片的数量照样倾斜；环不提供负载反馈。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/hash_ring.rs` | `HASH_RING_SHARD_SCALE` | 虚拟位点倍率，固定为 100 |
| `lib/collection/src/hash_ring.rs` | `HashRing` | Raw/Fair 两种环，`add`/`remove`/`get` 的落点 |
| `lib/collection/src/hash_ring.rs` | `HashRingRouter` | Single/Resharding 双形态与 `get` 的双环合并 |
| `lib/collection/src/hash_ring.rs` | `start_resharding` | 按 Up/Down 方向拆出 old/new 双环 |
| `lib/collection/src/hash_ring.rs` | `commit_resharding` | 提交 new 环、退回单环 |
| `lib/collection/src/hash_ring.rs` | `abort_resharding` | 反向回滚，两环相等才退回单环 |
| `lib/collection/src/hash_ring.rs` | `ShardIds` | `SmallVec<[T; 2]>`，双环过渡的返回类型 |
| `lib/collection/src/hash_ring.rs` | `HashRingFilter` | 从环派生的分片归属校验器 |
| `lib/common/common/src/stable_hash.rs` | `StableHash` | 稳定哈希 trait，为整数与元组实现 |
| `lib/common/common/src/stable_hash.rs` | `StableHashed` | 环节点与查询键的确定性包装 |
| `lib/collection/src/operations/mod.rs` | `point_to_shards` | 点 ID 经环解析为分片 ID |
| `lib/collection/src/operations/mod.rs` | `split_iter_by_shard` | 按落片拆分一批操作 |
| `lib/collection/src/operations/mod.rs` | `OperationToShard` | 拆分结果：ByShard 或 ToAll |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`hash_ring.rs`、`stable_hash.rs` 与 `operations/mod.rs`，本页所有符号的出处。
- [Qdrant 官方文档：分布式与分片](https://qdrant.tech/documentation/guides/distributed_deployment/)：分片数与副本数如何配置，以及扩容时的迁移行为。
- [一致性哈希原始论文](https://www.cs.cmu.edu/~karger/published/karger97consistent.pdf)：Karger 等人提出的一致性哈希与虚拟节点思想，fair 环的理论基础。

## 与主核 / AI 的关系

主核（`engine/db/`）目前是单机内核，没有分片环这一层，但一致性哈希是它未来做水平分片时绕不开的候选方案。对照这一页，五条工程启示：

1. **稳定的映射胜过简单的映射。** 取模快但一变全量重算，稳定哈希让变更局部化。给 agent 设计任务分片时，任务 ID 到 worker 的映射应当用稳定哈希，否则扩一个 worker 就要重排全部任务。
2. **虚拟节点是均匀性的廉价杠杆。** 一个节点一个位点容易倾斜，铺成一百个位点就能把偏斜摊薄。把"一份权重拆成多个虚拟份额"是通用的负载均衡手法。
3. **过渡态要显式建模。** 双环与 `SmallVec<[T; 2]>` 让"一个点暂属两片"成为可表达的状态，而不是靠临时补丁处理。agent 做在线迁移时，新旧视图并存的过渡期也需要第一-class 的表示。
4. **路由与搬迁要分离。** 环只回答"归谁"，搬运由 `ShardTransfer` 负责。让决策层与执行层解耦，才能让迁移失败时回滚决策而不动数据。
5. **不变量要靠构造顺序守住。** `nodes` 插入成功才加位点、`new.len() > 1` 才允许缩容，这些小断言把不一致挡在源头。给 agent 写状态容器时，也要把这类前置条件写成显式检查而不是注释。
