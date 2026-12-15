---
project: qdrant
feature: shard-replica-model
title: 分片与副本模型：Shard与Replica分工
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/config.rs
    symbols: [ShardingMethod, CollectionParams, shard_number, replication_factor, write_consistency_factor]
  - path: lib/collection/src/shards/collection_shard_distribution.rs
    symbols: [CollectionShardDistribution, all_local, from_shards_info, shard_count]
  - path: lib/storage/src/content_manager/shard_distribution.rs
    symbols: [ShardDistributionProposal, new]
  - path: lib/collection/src/shards/shard_holder/mod.rs
    symbols: [ShardHolder, shards, rings, key_mapping, shard_id_to_key_mapping]
  - path: lib/collection/src/shards/shard_config.rs
    symbols: [ShardConfig, ShardType, ReplicaSet]
  - path: lib/collection/src/shards/replica_set/mod.rs
    symbols: [ShardReplicaSet, local, remotes, replica_state]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaSetState, ReplicaState, is_active, is_readable, active_peers, readable_peers]
  - path: lib/collection/src/shards/replica_set/execute_read_operation.rs
    symbols: [execute_read_operation, execute_and_resolve_read_operation, execute_cluster_read_operation, ReadConsistency]
  - path: lib/collection/src/shards/replica_set/update.rs
    symbols: [update_with_consistency, leader_peer_for_update, WriteOrdering]
---

# 分片与副本模型：Shard与Replica分工

## 先讲个场景

你要上线一个十亿级的向量集合，单机放不下、单机也扛不住并发查询。你自然会想到两个旋钮：把数据切成几份摊到不同机器，以及每份多存几份以防某台机器宕机。这两个动作解决的是完全不同的问题——切分让总量能超过单机容量、查询能分摊到多台；复制让任一份数据在某节点挂掉时仍然有别的节点能服务。很多初次接触分布式的人会把两者混为一谈，以为"多副本"能存更多数据，或者以为"多分片"能提高可用性，结果配出来的集群既没扩到容量也没扛住故障。

qdrant 把这两个概念拆成两层清晰的结构：Collection 按 `shard_number` 切成若干分片，每个分片是一个 `ShardReplicaSet`，里面可以有多份副本，副本数由 `replication_factor` 决定。分片是数据的切分单位，副本是同一份切片的完整拷贝。写操作按 `WriteOrdering` 选出一个主副本先应用，再转发给其余副本；读操作则可以在任一可读副本上执行，默认偏好本地副本。理解这一页要抓住五件事：分片数怎么变成节点上的分布、一个分片副本集的内部结构、副本状态机怎么决定谁可读、写如何选主并同步、读如何挑副本并归并结果。这五件事合起来，就是"分片管容量、副本管可用"这句分工的完整实现。

## 一句话职责

把 Collection 按分片数切成若干逻辑分片分散到节点，每个分片以副本集形式持有若干份完整数据副本，写先落主副本再转发其余副本、读从可读副本中挑选并按读一致性归并，从而让容量扩展与故障容错成为两个独立可调的维度。

## 机制是什么

### 分片与副本是两个正交的维度

`CollectionParams` 里有两个相邻但语义完全不同的字段：`shard_number` 是分片数，`replication_factor` 是每个分片的副本数。前者决定数据被切成几份——每份只装全集的一部分，分片数越多单分片越小、能承载的总量越大；后者决定每份切片的拷贝数量——副本数越多，坏掉几台机器后仍留有完整数据的概率越高。两者相乘才是集群里实际存在的分片副本总数。

这个正交性是关键：想存更多数据就调 `shard_number`，想更抗故障就调 `replication_factor`，两者互不影响。源码里 `CollectionShardDistribution.shards` 是 `ShardId -> HashSet<PeerId>` 的映射——一个分片 ID 对应一组承载它的节点，这组节点的个数就是副本数。这个结构一眼就能看出分片与副本的分工：键是分片的身份，值是副本所在的节点集合。

### 一个分片就是一个副本集

每个分片在 `ShardHolder.shards` 里是一个 `Arc<ShardReplicaSet>`。`ShardReplicaSet` 持有一个本地分片 `local: RwLock<Option<Shard>>` 与一组远程副本 `remotes: RwLock<Vec<RemoteShard>>`，外加 `replica_state: Arc<SaveOnDisk<ReplicaSetState>>` 记录每个节点的副本状态。也就是说，"这个分片的某一片数据"在本地是一份 `LocalShard`，在远端是若干 `RemoteShard` 句柄；它们共同构成同一逻辑分片的多个副本。

`ShardConfig` 里 `ShardType::ReplicaSet` 是当前唯一在用的形态，`Local`、`Remote`、`Temporary` 三种都标了 Deprecated。这说明现代 qdrant 里分片与副本的边界被收拢到副本集这一层：不再有"这是一个纯本地分片"或"这是一个纯远程分片"的区分，所有分片统一以副本集的形式管理，本地只是副本集里恰好在本节点的那一份。

### 分片配置与副本状态分开持久化

分片自己的配置存在 `shard_config.json`（`SHARD_CONFIG_FILE`），只记录 `ShardType`；副本的成员状态存在 `ReplicaSetState`，通过 `SaveOnDisk` 落盘。两者分工明确：前者描述"这个目录是一个副本集分片"，后者描述"这个副本集里有哪些节点、各自处于什么状态"。把成员状态单独持久化，是为了让状态变更（比如某副本转为 Dead）能被共识层复制、也能在重启后恢复，而不必重写分片配置。

<figure class="wiki-viz" data-viz="qdrant-shard-replica-layers" data-kind="arch-layers" data-title="节点到分片到副本的三层部署结构"></figure>

## 数据结构长什么样

### CollectionParams 的容量与可用旋钮

`CollectionParams` 里与本章直接相关的字段有四个：`shard_number`（分片数）、`replication_factor`（每片副本数）、`write_consistency_factor`（写成功需要多少副本应用）、`read_fan_out_factor`（读额外并行多少副本）。`sharding_method` 决定用自动哈希还是自定义分片键——自动模式下所有点按 ID 哈希散到分片，自定义模式下按 shard key 路由。四个因子的默认值都是非零，源码里用 `NonZeroU32` 声明，从类型上杜绝配成零。

`write_consistency_factor` 的注释点明它"不影响性能，只影响对不一致的容忍度"——它决定写操作要等多少副本确认才算成功，调高会更稳但更容易因为副本不足而失败。这与 `replication_factor` 的区别是：后者决定副本总数，前者决定写要等几个。把两者混为一谈是常见错误。

### CollectionShardDistribution

```rust
pub struct CollectionShardDistribution {
    pub shards: AHashMap<ShardId, HashSet<PeerId>>,
}
```

这张表是分片布局的核心数据。`all_local` 在单机或测试场景下把一个或若干分片都映射到本节点；`from_shards_info` 从共识状态里的 `ShardInfo` 构建分布，把每个分片的副本节点取成 `HashSet`；`shard_count` 返回分片数。注意值是 `HashSet<PeerId>` 而非单个节点——一个分片天然对应多个副本节点，这个类型选择本身就编码了"分片 × 副本"的二维性。

### ShardDistributionProposal 的放置算法

`ShardDistributionProposal::new(shard_number, replication_factor, known_peers)` 用最小堆给节点分配分片：每个节点维护一个已分配分片计数，堆顶是最空闲的节点。对每个分片，连续取出 `replica_number` 个最空闲节点作为它的副本，其中 `replica_number = min(replication_factor, known_peers.len())`——副本数不会超过节点数，避免出现同一节点上放两份副本的无意义复制。这个算法保证集群里各节点最终持有的分片数尽量均衡，不会把热点全堆到一台机器。

### ReplicaSetState 与副本状态机

`ReplicaSetState` 持有 `this_peer_id` 与 `peers: HashMap<PeerId, ReplicaState>`。`ReplicaState` 是一个十几种取值的枚举：`Active`、`Dead`、`Partial`、`Initializing`、`Listener`、`Recovery`、`Resharding`、`ReshardingScaleDown`、`ActiveRead`、`ManualRecovery` 等。`is_active()` 判断副本能否作为真值来源（只有 `Active` 与 `ReshardingScaleDown` 为真）；`is_readable()` 判断副本是否持有完整数据可供读（在前者基础上加上 `ActiveRead`）。`active_peers()` 与 `readable_peers()` 分别按这两个谓词筛出节点列表。

这两个谓词的差别很有意思：`ReshardingScaleDown` 被当作 active 且 readable，因为缩容中的分片仍持完整数据；`ActiveRead` 可读但非 active，它是"只读副本"——能服务查询但不作为写的主副本来源。`Partial`、`Recovery`、`Initializing` 都在接收数据的过程中，数据不完整，因此既不可读也不 active。源码顶部那段 ASCII 状态图描述了这些状态之间的迁移：Initializing 经共识激活成 Active，Active 在更新失败时转 Dead、在迁移开始时转 Partial，迁移完成后再回到 Active。

<figure class="wiki-viz" data-viz="qdrant-shard-replica-topology" data-kind="graph-relate" data-title="同一逻辑分片的多个副本指向关系图"></figure>

### ShardReplicaSet 的三份持有

`ShardReplicaSet` 用三把锁分别保护本地分片、远程副本列表与副本状态：`local`、`remotes`、`replica_state`。另有 `locally_disabled_peers` 记录被本地标记为失效但还没提交给共识的节点——读写操作都不会碰这些节点。把本地、远程、状态分开加锁，让读操作可以只拿本地的读锁而不阻塞状态更新，这是并发设计上的刻意选择。

<figure class="wiki-viz" data-viz="qdrant-shard-replica-scale" data-kind="state-diff" data-title="单分片单副本与多分片多副本的规模对照"></figure>

## 怎么实现的

### 从 Collection 配置到分片分布

建集合时，用户给出的 `shard_number` 与 `replication_factor` 先被转成 `CollectionParams`。`toc::create_collection` 里，如果 `sharding_method` 是 `Custom`，分片数按用户显式给定或取默认值；如果是 `Auto`，则按节点数与集合数算出一个建议分片数。副本数取用户值或默认 `replication_factor`。这两个值随后被交给 `ShardDistributionProposal::new`，连同已知节点列表一起算出每个分片该放到哪些节点上。这一步只产出"分片 ID 到节点集合"的映射，还没有真正创建任何分片目录或副本。

### 分布提案如何挑节点

`ShardDistributionProposal::new` 内部用一个最小堆维护每个节点已分配的分片数。对每个分片 ID，它从堆顶反复取出当前最空闲的节点，连续取 `replica_number` 个作为该分片的副本，每次取出后把该节点的计数加一放回堆。`replica_number` 被 `min(replication_factor, known_peers.len())` 钳住，保证一份数据不会在同一节点上存两遍。这样遍历完所有分片后，每个节点承载的分片数尽量接近平均值——既避免了热点，也保证副本分散到不同故障域。分布提案最终转成 `CollectionShardDistribution`，成为后续创建分片与副本的依据。

### ShardHolder 持有所有分片

`ShardHolder.shards` 是一个 `BTreeMap<ShardId, Arc<ShardReplicaSet>>`。它特意用 `BTreeMap` 而不是哈希表，注释写明是因为迭代顺序对外可观测——扇出、遥测、共识状态应用都依赖稳定的分片顺序。值是 `Arc`，让读操作能克隆一个分片句柄、释放 holder 的锁后再慢慢执行搜索，避免长时间持锁阻塞写操作（比如新建分片）。另有 `rings` 按 shard key 存哈希环、`key_mapping` 存分片键到分片 ID 的映射、`shard_id_to_key_mapping` 是它的反向索引。这三层结构让分片不仅能按 ID 找到，也能按业务键路由。

### 一个分片就是一个副本集

每个 `ShardReplicaSet` 内部，本地那份数据是 `Option<Shard>`——Option 表示这个节点可能根本不持有该分片的本地副本（纯远程副本节点）。`Shard` 是一个抽象枚举，为了能在复制期间用 Proxy 包住本地分片。远程副本是 `Vec<RemoteShard>`，每个句柄带 `peer_id` 指向远端节点。分片 ID 与副本节点列表来自分布映射，但副本集自己不存储"哪些节点"——它只持有实际存在的副本句柄，成员资格由 `replica_state` 与 holder 的分布共同决定。这种分离让副本的增删（迁移、故障切换）不必重建分片本身。

### 副本状态机决定谁是数据源

每次读写前都要问副本状态：`ReplicaSetState.get_peer_state(peer_id)` 取某节点状态，`active_peers()` 与 `readable_peers()` 分别筛出可作为真值来源与可读的节点。`is_active` 只看 `Active` 与 `ReshardingScaleDown`——写操作只把它们当主副本候选；`is_readable` 在此基础上加 `ActiveRead`——只读副本能服务查询但不参与写。`locally_disabled_peers` 是一层本地覆盖：某节点被本地标记失效后，即使共识状态仍说它 Active，读写也不会路由过去，每轮共识再尝试把本地判断提交上去。这套"共识状态 + 本地覆盖"的双层判定，让故障隔离既能立即生效又能最终一致。

### 写路径：按 WriteOrdering 选主副本

`update_with_consistency` 第一步调用 `leader_peer_for_update(ordering)` 选主：`Weak` 直接选本节点（不要求一致性，写本地即可）；`Medium` 选最高编号的存活副本（`highest_alive_replica_peer_id`）；`Strong` 选最高编号的副本（`highest_replica_peer_id`，不排除暂时失效的）。若选不出主就报 service error。若主就是本节点，`update` 在写顺序锁下应用操作——`Strong` 与 `Medium` 会拿锁串行化、`Weak` 不拿；若主在远端，则走 `forward_update` 把操作转发过去。转发遇瞬时错误时，本节点把主副本加入 `locally_disabled_peers`，避免后续请求反复撞在故障节点上。

### 写要等几个副本确认

主副本应用后会按一致性要求把操作复制到其余副本，`write_consistency_factor` 决定写操作要等多少副本应用才算成功。这个因子只影响成功的门槛，不影响写本身的并行度——源码注释明确它"没有性能影响"，调高只是让写更容易因副本不足而失败。与之配套的是 `UPDATE_MAX_CLOCK_REJECTED_RETRIES`：操作带时钟标签，副本用时钟比较先后，旧时钟的操作被拒后用新时钟重试，最多三次。写路径的健壮性来自"选主 + 复制 + 时钟版本 + 有限重试"四者的组合。

### 读路径：本地优先与随机扇出

`execute_read_operation` 是读的总入口。它先尝试拿本地分片的读锁：`local.try_read()`；若本地分片存在且无更新在进行，就把本地副本排到候选列表首位。`execute_cluster_read_operation` 汇总本地与所有可读远端副本：默认路由下，本地排第一、其余远端用随机数打散以均衡负载；有 `routing_token` 时，改为按 `(token, peer_id)` 的稳定哈希排序，本地不再特殊对待，读会粘在令牌指定的主副本上。默认扇出 `default_fan_out` 在本地可读且就绪时为 0（只读本地），否则为 1（额外拉一个远端副本兜底）。

### 读一致性与结果归并

`execute_and_resolve_read_operation` 处理需要归并的读。它把 `ReadConsistency` 翻译成所需成功副本数：`All` 要全部、`Majority` 要多数、`Quorum` 要 `total/2 + 1`、`Factor(f)` 要 `clamp(1, total)` 个。若活跃副本数不够就报 service error；若部分副本处于初始化状态，所需数会被相应扣减。然后扇出读请求，收齐足够响应后按 `ResolveCondition` 归并：单份直接返回，多份调用 `Res::resolve` 按类型做去重或版本裁决。这套机制让"读任一副本"既快又不会读到过期数据。

### 路由令牌与分片键选择

`ShardSelectorInternal` 决定一次操作打到哪些分片：`All` 遍历所有分片（自定义分片下跳过非活跃分片）、`ShardKey` 与 `ShardKeys` 按分片键取分片 ID、`ShardId` 直接按 ID 定位、`ShardKeyWithFallback` 先查主分片键、不存在时回退到备用键。选中的分片再进入副本集层做副本路由。这形成两级路由：先在 holder 层按分片键或 ID 选分片，再在副本集层按本地优先或令牌选副本。分片键映射存在 `key_mapping`，反向索引 `shard_id_to_key_mapping` 让按 ID 的操作也能带出键信息。

### 容量与可用的分工落到运维

把前面的链路连起来看分工就很清楚：调 `shard_number` 会改变 `CollectionShardDistribution` 的键数量，数据被切得更细、分布到更多节点，总量上限随之提高；调 `replication_factor` 会改变每个键对应的节点集合大小，同一份切片被复制更多份、能容忍更多节点故障。前者影响 `ShardHolder.shards` 的规模，后者影响每个 `ShardReplicaSet.remotes` 的长度。查询扇出到所有分片，每个分片内部再选一个可读副本——所以分片数决定查询要并行几路，副本数决定每路有多少候选副本可选。这两个旋钮各管一维，正是本章标题"分工"的含义。

## 一次操作里数据怎么变

### 建一个三分片两副本的集合

用户建集合时给 `shard_number=3`、`replication_factor=2`，集群有三个节点。`ShardDistributionProposal::new(3, 2, [peer1, peer2, peer3])` 用最小堆给三个分片各挑两个最空闲节点，得到类似 `{0: {1,2}, 1: {3,1}, 2: {2,3}}` 的布局。这份映射转成 `CollectionShardDistribution` 后，共识层据此在六个位置创建副本集：每个分片一个 `ShardReplicaSet`，其中在承载节点上是本地 `LocalShard`，在另一节点上是 `RemoteShard` 句柄。此刻数据还没有写入，只是结构就绪。

### 一次写入如何流过副本集

用户写一批点，holder 按分片键或哈希把操作拆到三个分片。每个分片的 `ShardReplicaSet.update_with_consistency` 按 `WriteOrdering` 选主：假设 Strong，选最高编号副本；若主在远端就 `forward_update` 转发。主副本应用操作后复制到另一个副本。`write_consistency_factor` 决定这次写要等几个副本确认——若为 2 就要两个都成功，若为 1 则主成功即返回。若某副本时钟旧拒了操作，用新时钟重试最多三次；若转发遇瞬时错误，把主副本标记本地失效。写完成后两个副本持有相同数据。

### 一次读如何挑副本

用户查 Top10，`select_shards` 按分片选择器找出三个分片的副本集。每个副本集走 `execute_and_resolve_read_operation`：读一致性默认为弱（单副本），`execute_cluster_read_operation` 把本地副本排首位、远端打散，默认扇出为 0 时只读本地（本地可读且就绪），本地不可用时扇出为 1 拉一个远端。若用户指定 `Quorum`，则要求三个节点中两个返回，按 `ResolveCondition::All` 归并。每个分片返回自己的结果后，集合层再跨分片汇总成全局 Top10。

### 节点故障时的状态变化

peer2 宕机，共识把它承载的副本状态改为 Dead。`ReplicaSetState` 更新后，`is_readable(peer2)` 返回 false，读路由不再选它；`active_peers()` 也把它排除，写不选它当主。分片 0 原本副本是 {1,2}，现在只剩 peer1 可读——若 `replication_factor=2` 且读一致性要求 Quorum，可能暂时凑不够副本而报错，这就是副本数决定容错边界的直接体现。运维补一个新节点后，ShardTransfer 把缺失副本迁移过去，状态经 Partial 回到 Active，容错能力恢复。

## 关键取舍

**分片管容量 vs 副本管可用。** 分片数决定数据切得多细、能 spread 到多少节点，副本数决定每份切片的拷贝数。两者正交，调参时互不干扰。代价是要分别理解两组语义：`shard_number` 影响数据分布与查询扇出，`replication_factor` 影响容错与写放大。

**本地优先 vs 令牌粘滞。** 默认路由偏好本地副本，延迟最低；有 `routing_token` 时改为稳定哈希排序，让同一令牌总落到同一副本，适合有会话局部性的场景。前者快但请求可能分散，后者稳但放弃了本地优势。源码用同一套候选排序支持两者，只是排序键不同。

**写一致性因子 vs 副本数。** 副本数是"存几份"，写一致性因子是"等几份确认"。前者高=更抗故障但写放大更大；后者高=更不容易读到不一致但更容易因副本不足失败。注释明确后者不影响性能，这是理解写可用的关键。

**共识状态 vs 本地覆盖。** 副本是否可用既看共识里的 `ReplicaState`，也看本地的 `locally_disabled_peers`。前者保证集群一致，后者让单节点能立即隔离故障节点而不等共识收敛。代价是两层状态可能在短时间内不一致——这是可用性与一致性之间刻意的折中。

## 边界与常见误解

- **误解：多副本能存更多数据。** 不能。副本是同一份分片的完整拷贝，`replication_factor` 增加的是冗余而非容量；真正扩容量的是 `shard_number`。
- **误解：分片数提高可用性。** 不直接提高。分片数增加的是并行度与容量；容错来自副本数。分片越多反而意味着更多独立部件，单靠分片并不能扛节点故障。
- **误解：ActiveRead 副本能当写主。** 不能。`leader_peer_for_update` 只从 active 副本里选，`is_active` 对 `ActiveRead` 返回 false；它可读但不可写。
- **误解：write_consistency_factor 越高越快。** 相反。它只提高成功门槛、不提升性能，源码注释明确写明"没有性能影响"；调高只会让写更容易因副本不足而失败。
- **边界：副本数不超过节点数。** `replica_number = min(replication_factor, known_peers.len())`，配置再高也不会在同一节点放两份同分片副本。
- **边界：routing_token 关闭本地优先。** 一旦带令牌，本地副本按哈希参与排序、不再特殊对待，读粘在令牌主副本上，失败才按哈希顺序回退。
- **边界：初始化副本可被读一致性计数扣减。** `execute_and_resolve_read_operation` 在活跃副本不足时，会从所需成功数里扣掉处于 initialing 状态的副本数——这些副本数据还不完整。
- **边界：分片 ID 与副本节点是两回事。** `ShardId` 是分片的逻辑身份，`PeerId` 是承载它的节点；`CollectionShardDistribution` 用 `ShardId -> HashSet<PeerId>` 表达这种一对多关系。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 分片数与副本数配置 | `lib/collection/src/config.rs` | `ShardingMethod`、`CollectionParams`、`shard_number`、`replication_factor`、`write_consistency_factor` |
| 分片到节点分布 | `lib/collection/src/shards/collection_shard_distribution.rs` | `CollectionShardDistribution`、`all_local`、`from_shards_info`、`shard_count` |
| 分布放置算法 | `lib/storage/src/content_manager/shard_distribution.rs` | `ShardDistributionProposal`、`new` |
| 分片持有与路由 | `lib/collection/src/shards/shard_holder/mod.rs` | `ShardHolder`、`shards`、`rings`、`key_mapping`、`shard_id_to_key_mapping` |
| 分片配置 | `lib/collection/src/shards/shard_config.rs` | `ShardConfig`、`ShardType`、`ReplicaSet` |
| 副本集结构 | `lib/collection/src/shards/replica_set/mod.rs` | `ShardReplicaSet`、`local`、`remotes`、`replica_state` |
| 副本状态机 | `lib/collection/src/shards/replica_set/replica_set_state.rs` | `ReplicaSetState`、`ReplicaState`、`is_active`、`is_readable`、`active_peers`、`readable_peers` |
| 读副本选择与归并 | `lib/collection/src/shards/replica_set/execute_read_operation.rs` | `execute_read_operation`、`execute_and_resolve_read_operation`、`execute_cluster_read_operation`、`ReadConsistency` |
| 写选主与同步 | `lib/collection/src/shards/replica_set/update.rs` | `update_with_consistency`、`leader_peer_for_update`、`WriteOrdering` |

## 参考

- [Qdrant 官方文档：分布式与分片](https://qdrant.tech/documentation/guides/distribution/)
- [Qdrant 官方文档：副本与一致性](https://qdrant.tech/documentation/concepts/replication/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)

## 与主核 / AI 的关系

这一页对应主核里"逻辑分片 × 物理副本"的两层拓扑：上层用稳定 ID 标识数据切片、下层用可替换的副本成员承载它，成员变更不动逻辑身份。对 AI 工程而言，理解这两个旋钮是部署向量库的第一步——先把 `shard_number` 调到能让数据铺开、查询并行，再把 `replication_factor` 调到能容忍预期的节点故障数。最容易踩的坑是把两者当成同一个"规模"参数：调副本数以为能存更多数据，结果只是多了几份同样的拷贝；或者以为分片能扛宕机，结果一个节点挂了就丢了一整片。记住分工口诀——分片切容量、副本保可用，写先落主再同步、读从任一可读副本走——部署与排障都会清晰很多。
