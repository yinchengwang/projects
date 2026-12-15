---
project: qdrant
feature: sharding-key-routing
title: ShardingKey自定义分片键：按键打散
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/config.rs
    symbols: [ShardingMethod, Auto, Custom]
  - path: lib/collection/src/operations/cluster_ops.rs
    symbols: [CreateShardingKey, DropShardingKey, CreateShardingKeyOperation, DropShardingKeyOperation]
  - path: lib/collection/src/collection/sharding_keys.rs
    symbols: [create_and_register_shards, create_replica_set]
  - path: lib/collection/src/shards/shard_holder/mod.rs
    symbols: [ShardHolder, rings, key_mapping, shard_id_to_key_mapping]
  - path: lib/collection/src/shards/shard_holder/shard_mapping.rs
    symbols: [ShardKeyMapping, shard_ids, shard_key, shard_id_to_shard_key]
  - path: lib/collection/src/shards/shard_holder/routing.rs
    symbols: [split_by_shard, select_shards, get_shard_ids_by_key, route_with_fallback_for_read]
  - path: lib/collection/src/operations/mod.rs
    symbols: [SplitByShard, OperationToShard, split_iter_by_shard, point_to_shards]
---

# ShardingKey自定义分片键：按键打散

## 先讲个场景

你为一个多租户 SaaS 应用建向量集合，每个租户的数据必须能被单独批量导入、导出和删除。默认的自动分片按点 ID 哈希打散，同一个租户的点会均匀散落在不同分片上——按租户批量操作时，请求必须广播到所有分片，再在集合层汇总，既浪费带宽又难以做"只删这个租户"这种局部操作。你希望的是：给每个租户一个业务键，带这个键写入的点集中落到该键名下的分片里，按该键查询或删除时只需打这一组分片。

qdrant 用 `ShardingMethod::Custom` 与分片键解决这件事。集合创建时声明分片方式为 custom，之后通过 `CreateShardingKey` 建键，每个键关联一组分片；写入请求带上 `shard_key`，路由层按这个键找到对应的哈希环，把点分派到该键名下的分片。读取时用 `ShardKey` 选择器只选这组分片。没有键的点仍可走默认（None）环。要特别澄清一个常见误解：分片键决定的是"点落到哪一组分片"，同一键下若有多个分片，组内仍由哈希环按点 ID 打散；只有当该键只关联一个分片时，点才真正"必落指定分片"。把分片键理解成"指定业务分区"比"指定单个分片"更准确。

理解这一页要抓住四件事：分片键如何建立并登记映射、每个键怎样拥有独立哈希环、带键写入的路由路径、以及带键读取如何只选目标分片。四件事合起来，就是"按键打散"在 qdrant 里的真实实现。

## 一句话职责

让开发者在自定义分片模式下为每个业务键建立一组专属分片，写入时按分片键把点路由到该键的哈希环、读取时用键选择器只查询该组分片，从而把局部业务操作收敛到少数分片而不必全库广播。

## 机制是什么

### 自动分片与自定义分片的分水岭

`ShardingMethod` 只有两个取值：`Auto` 与 `Custom`。自动模式下，`ShardHolder.rings` 里只有一个以 `None` 为键的哈希环，所有点都按 ID 哈希在这一个环上找分片；自定义模式下，`rings` 为每个已定义的分片键各存一个环，`None` 环不存在（除非另有默认键）。这就是两种模式的分水岭：不是"点了不同算法"，而是"有几张环"。自动模式一张环容纳全部点，自定义模式每个业务键一张独立环，点先按键选环、再在环上按 ID 落片。

### 分片键是一个独立的管理对象

分片键不是点上的普通字段，而是通过集群操作显式创建与删除的对象。`ClusterOperations` 枚举里有 `CreateShardingKey` 与 `DropShardingKey` 两个变体，各自的 operation 结构只带一个 `shard_key` 字段。创建键会走 `create_and_register_shards`：为每个待建分片构建 `ShardReplicaSet`（带上这个 shard_key），再调用 `holder.add_shards(built, shard_key.clone())` 把它们登记到 holder——这一步同时把分片 ID 写入 `key_mapping` 的对应键下，并在 `rings` 里为该键建环。删除键则走 `remove_shard_key`，先清映射再删环。也就是说，键的生命周期与一组分片的生命周期绑定，不是一个可以随手贴在点上而不建结构的标签。

### 一张映射表、一张反向表、一组环

`ShardHolder` 用三份结构管理分片键：`key_mapping: SaveOnDisk<ShardKeyMapping>` 持久化"键 → 分片 ID 集合"；`shard_id_to_key_mapping: AHashMap<ShardId, ShardKey>` 是它的反向索引，供按分片 ID 的操作带出键信息；`rings: HashMap<Option<ShardKey>, HashRingRouter>` 为每个键存一张哈希环。`ShardKeyMapping` 内部是 `HashMap<ShardKey, HashSet<ShardId>>`，`Option` 包装让"没有键"也能作为映射的一项。三份结构各司其职：映射表回答"这个键有哪些分片"，反向表回答"这个分片属于哪个键"，环回答"某个点在这个键下落到哪片"。

<figure class="wiki-viz" data-viz="qdrant-sharding-key-matrix" data-kind="matrix-grid" data-title="默认按ID哈希与按键落片的对照矩阵"></figure>

## 数据结构长什么样

### ShardKey 与分片键选择器

`ShardKey` 是 segment 层定义的类型，可以是数字或字符串，同一集合里两种形态可以并存。`ShardKeyMapping` 用 `HashMap<ShardKey, HashSet<ShardId>>` 表达一对多关系，并提供 `shard_ids()` 取所有分片、`shard_key(shard_id)` 按分片反查键、`shard_id_to_shard_key()` 生成反向映射。它的持久化走 `SerdeHelper(Vec<KeyIdsPair>)`，把每个键值对写成一条记录——源码注释指向一个历史 bug（PR 5838），说明这张表曾因直接序列化 HashMap 出过问题，现在改用显式的键值数组保存。

读取侧的选择器是 `ShardSelectorInternal`，有 `All`、`ShardKey`、`ShardKeys`、`ShardKeyWithFallback`、`ShardId` 几种形态。写入侧用 `Option<ShardKey>` 表达"这次写带哪个键"——`update_from_client` 的 `shard_keys_selection` 参数就是这个值。一个简单的 Option 承担了全部写入路由语义：有值就按该键的环分派，无值就走默认环。

### 每个键一张 HashRingRouter

`HashRingRouter` 在自动模式下是 `Single(HashRing)`，重分片期间是 `Resharding { old, new }` 双环。自定义模式下 `rings` 里每个键各有一张这样的 router。`HASH_RING_SHARD_SCALE = 100` 控制环上每个分片的虚拟节点数——每张环用 `HashRing::fair(scale)` 生成，让分片在环上均匀占据弧段。点落位时先算点 ID 的稳定哈希，再在环上顺时针找到第一个分片。这个"选环 + 环上落位"的两步，是自定义分片最核心的结构差异：默认模式跳过第一步，自定义模式必须先由键决定用哪张环。

### OperationToShard：拆分的两种结果

`SplitByShard` trait 把一次操作拆成 `OperationToShard<O>`，取值是 `ByShard(Vec<(ShardId, O)>)` 或 `ToAll(O)`。带点 ID 的写操作（upsert、delete by id）走 `split_iter_by_shard`，对每个点调用 `point_to_shards` 得到分片 ID，再按分片聚合；按过滤条件的删除、字段索引操作等走 `ToAll`，广播到所有相关分片。`point_to_shards` 的注释写明通常返回一个分片，重分片期间可能返回多个。这张二分结构解释了为什么按分片键批量删除能省成本：带键且带 ID 的删除会被拆到该键的几个分片，而不需要键的过滤删除只能广播。

<figure class="wiki-viz" data-viz="qdrant-sharding-key-trace" data-kind="trace-path" data-title="带键点写入直达键下分片的路径轨迹"></figure>

### 键的回退选择

`ShardSelectorInternal::ShardKeyWithFallback` 带 `target` 与 `fallback` 两个键。`route_with_fallback_for_read` 先查 target 键的分片：若 target 存在且所有目标副本都有可读分片，就用 target；否则退回 fallback 键的分片；两者都没有则报 shard_unavailable。写侧 `route_with_fallback_for_write` 略有不同：即使 target 分片处于 Partial 状态，也会同时路由到 target 与 fallback，以保证数据一致。回退机制让一个键尚未建好 or 暂时不可用时，读写不至于直接失败——这是多租户场景下"新租户先借用默认键"这种模式的源码支撑。

## 怎么实现的

### 建键：从集群操作到分片注册

`CreateShardingKey` 经共识层应用后，调用集合的 `create_and_register_shards(shard_key, shards)`。这个方法先读 holder 里已有分片 ID 集合，跳过已存在的分片；对每个新分片调用 `create_replica_set` 构建副本集——它根据分片里是否含本节点决定 `is_local`，把其余节点作为远端副本。建好副本集后，把集合当前所有 payload 索引以 `FieldIndexOperation` 应用到每个新副本集上，确保新分片带上同样的索引定义。全部成功后拿 holder 的写锁，`add_shards(built, shard_key)` 一次性登记。若中途失败，已构建的副本集被停掉、目录留在映射之外，启动时会被忽略、重放时再重建——这是源码注释明确写的错误恢复策略。

### add_shards 同时写映射与环

`ShardHolder::add_shards` 拿到 shard_key 后，把新分片 ID 加进 `key_mapping` 里该键的 `HashSet`，同时在 `shard_id_to_key_mapping` 里写入反向条目；`rings` 里若该键还没有环则新建。源码里 `create_and_register_shards` 还有一处细节：若加分片前该键已有环，会在注册后把旧环放回去——因为给已有键加分片会触发重分片，而重分片状态落盘并安装双环之前，路由仍应走旧环，否则新旧状态交替时会路由错乱。这一手"先暂存旧环再恢复"是状态交接期的保护。

### 写入：带键请求的分派路径

用户写一个带 `shard_key` 的点，`update_from_client` 把这个键作为 `shard_keys_selection` 传给 `shard_holder.split_by_shard(operation, &shard_keys_selection)`。`split_by_shard` 先按选项取环：`rings.get(&shard_keys_selection.clone())`，取不到就报 "Shard key … not found" 或 "Shard key not specified"。拿到环后调用操作的 `split_by_shard(hashring)`：带 ID 的 upsert 把每个点经 `point_to_shards` 映射到该环上的分片，按分片聚合成 `ByShard`；按过滤的删除返回 `ToAll`，由调用方广播到该键下的所有分片。随后每个分片各自走 `update_with_consistency`——分片内部的选主与副本同步和 f65 讲的一致，分片键只影响"选哪些分片"，不改分片内部的写语义。

### 读取：按键选择分片再走副本路由

读侧先由 `select_shards` 按 `ShardSelectorInternal` 筛分片：`ShardKey(k)` 调 `get_shard_ids_by_key(k)` 从 `key_mapping` 取出该键的分片 ID 集合，再逐个转成副本集句柄；`ShardKeys([k1,k2])` 对多个键依次取并追加；`ShardKeyWithFallback` 走前面说的回退逻辑。选出的每个分片再各自进入 `ShardReplicaSet` 层做副本选择（本地优先或令牌粘滞），最后集合层汇总。整条链路是两级路由：holder 层按业务键选分片集合，副本集层按可用性选副本。分片键省下的正是第一级里的全分片枚举——只打目标键的几片，其余分片完全不参与。

### 默认环与没有键的点

自定义模式下，若写入不带 shard_key，`split_by_shard` 会查 `rings.get(&None)`。若集合从未定义过 None 环，请求会得到 "Shard key not specified" 错误——自定义分片集合要求显式指定键，不能混着写。这与自动模式不同：自动模式 `ShardHolder::new` 里直接 `HashMap::from([(None, HashRingRouter::single())])`，天然支持无键写入。这个差异是切换分片方式时必须注意的边界：从 auto 改成 custom 不是改个开关，还必须先建键、把点迁到对应分片，否则写入会因找不到环而失败。

<figure class="wiki-viz" data-viz="qdrant-sharding-key-coverage" data-kind="state-diff" data-title="同键聚区与散落各片的检索覆盖差异"></figure>

### 按键聚合带来的操作收益

把同键的点聚到一组分片后，三类操作直接受益。批量写入只需拆到该键的几个分片，不再全库广播；按键查询用 `ShardKey` 选择器只查这几片，查询扇出按比例缩小；按键删除若带点 ID，走 `split_iter_by_shard` 只删目标分片；即便按过滤删除走 `ToAll`，`ToAll` 也只发给该键下的分片而非全集合。代价是热点键会形成负载倾斜——某个租户的点全挤在一组分片上，别的分片闲置。这是分片键最本质的取舍：用局部性换均衡性。

## 一次操作里数据怎么变

### 建一个带两个键的集合

用户创建集合时设 `sharding_method=Custom`。`ShardHolder::new` 里 `rings` 是空表，没有任何环。用户通过集群操作建两个键 `tenant-a` 与 `tenant-b`，各关联一个分片。每个键走 `create_and_register_shards`：构建 `ShardReplicaSet`、安装 payload 索引、`add_shards` 登记。此刻 `key_mapping` 里有两条记录，`rings` 里有两张各含一个分片的环，`shard_id_to_key_mapping` 有两条反向索引。

### 带键写入一个点

用户以 `shard_key=tenant-a` 写入一批点。`update_from_client` 把键传给 `split_by_shard`，它取到 `tenant-a` 的环，对每个点算稳定哈希、在环上找到该键下唯一的分片，按分片聚合成 `ByShard`。因为该键只有一个分片，所有点都落到这一片。该分片再做写选主、应用、副本同步。若这批点改用不带键的写入，在 custom 模式下会因 `rings.get(&None)` 为空而失败——这是显式的边界，不是静默走默认。

### 按键查询

用户以 `ShardKey(tenant-a)` 查询 Top10。`select_shards` 从 `key_mapping` 取到 tenant-a 的分片 ID，转成副本集句柄；每个副本集按本地优先或令牌选一个可读副本执行搜索；集合层把该键分片的结果汇总。tenant-b 的分片完全没被触碰。若改成 `ShardKeyWithFallback { target: tenant-c, fallback: tenant-a }` 且 tenant-c 尚未建好，读会退回 tenant-a 的分片，不会直接失败。

### 给已有键加分片

用户给 tenant-a 再加一个分片以扩容量。`create_and_register_shards` 构建新副本集后，`add_shards` 把新分片加入 tenant-a 的映射。因为该键已有环，加分片触发重分片：源码先暂存旧环、登记完成后恢复，等 `SetReshardingState` 落盘并安装双环后，点才按新环分布到两片。迁移期间同一键下的点可能落在旧片或新片，由重分片的双环状态协调——分片键的"聚合"语义在迁移期仍然成立，只是目标集合暂时是两个。

### 误用回退键的一次写入

若用户给 tenant-c 配置了 fallback=tenant-a，而 tenant-c 尚未建好，`route_with_fallback_for_write` 会返回两组分片：target 与 fallback 各一组。写入会同时落到两处，即使 tenant-c 的分片还处于 Partial 状态——这是写回退与读回退的关键差别，宁可多写也不让两处分叉。等 tenant-c 就绪后，读路由会切回 target 分片，此前写入的冗余数据由后续的一致性流程处理。这个例子说明分片键的回退不是简单的"找不到就换一个"，写路径要额外承担一致性责任。

### 未带键写入的失败

若用户在 custom 集合里发一个不带 shard_key 的写入，`update_from_client` 把 None 传给 `split_by_shard`，它执行 `rings.get(&None)`。由于 custom 模式建 holder 时 rings 是空表、只有显式建键才会插入环，这里取不到环，直接返回 "Shard key not specified" 错误。整批写入在拆分页就失败，不会有任何点落到分片——这是显式边界，不是静默退化为默认分片。运维接入一个新写入方时，必须先为它确定分片键，否则第一批数据就会被拒。

## 关键取舍

**局部性 vs 均衡性。** 分片键把同键的点聚到一组分片，局部操作变快、扇出变小；代价是热点键会让这组分片过载，别的分片闲置。选键时要挑基数适中、分布相对均匀的字段——用租户 ID 做键通常合适，用布尔字段做键就会把全部数据挤到两片。

**键内仍哈希 vs 一键入一片。** 分片键决定键到分片集合的映射，集合内多个分片时点仍按 ID 哈希打散。想要"某键绝对只落一片"就给该键只关联一个分片；给多个分片则是为了这个键的数据量能继续扩展。理解这一层，才能正确评估"带键写入直达指定分片"到底省了什么。

**自定义模式的显式性 vs 自动模式的省心。** 自定义模式要求每次读写显式带键、键要先建好，换来精准的局部操作；自动模式零配置、点自动均匀散开，但按业务键操作时只能广播。从 auto 切到 custom 要迁数据、建键，不是改个配置就完事。

**回退读的安全 vs 写的一致性。** 读回退在目标键不可用时改用备用键，避免请求失败；写回退则在目标分片处于 Partial 时同时写目标与备用，宁可多写也不丢一致性。两者策略不同，是因为读可以容忍稍旧的数据、写不能容忍分叉。

## 边界与常见误解

- **误解：分片键等于把点钉死到一个分片。** 不完全是。键先决定一组分片，组内多个分片时仍按点 ID 哈希打散；只有键关联单片时才真落死在一片。
- **误解：custom 模式下可以不带键写。** 不行。`rings.get(&None)` 为空时 `split_by_shard` 报 "Shard key not specified"；自定义集合要求显式键，不能无键混写。
- **误解：分片键是点上的普通 payload 字段。** 不是。它是通过 `CreateShardingKey` 集群操作创建、由 `key_mapping` 与 `rings` 共同支撑的结构，不是点里随便写的一个属性。
- **误解：按过滤的删除也能只打一片。** 不能。`DeletePointsByFilter` 走 `OperationToShard::ToAll`，会广播到该键下所有分片；只有带点 ID 的删除才能用 `point_to_shards` 精确定位。
- **边界：一个键可关联多个分片。** `ShardKeyMapping` 的值是 `HashSet<ShardId>`，键到分片是一对多；键的分片数决定该业务分区的容量与并行度。
- **边界：回退读要求目标所有副本可读。** `route_with_fallback_for_read` 用 `all(...readable_shards 非空)` 判定 target 是否可用；任一分片无可读副本就整体回退到 fallback。
- **边界：加分片触发重分片。** 给已有键加分片时，`create_and_register_shards` 暂存旧环、`SetReshardingState` 再安装双环，迁移期点按双环状态分布在旧片与新片。
- **边界：字段索引操作广播。** `FieldIndexOperation` 与 `VectorNameOperation` 在 `SplitByShard` 里走 `ToAll`，不受分片键约束——建索引是全集合操作。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 分片方式枚举 | `lib/collection/src/config.rs` | `ShardingMethod`、`Auto`、`Custom` |
| 建键与删键操作 | `lib/collection/src/operations/cluster_ops.rs` | `CreateShardingKey`、`DropShardingKey`、`CreateShardingKeyOperation` |
| 键的分片注册 | `lib/collection/src/collection/sharding_keys.rs` | `create_and_register_shards`、`create_replica_set` |
| 环与映射持有 | `lib/collection/src/shards/shard_holder/mod.rs` | `ShardHolder`、`rings`、`key_mapping`、`shard_id_to_key_mapping` |
| 键映射结构 | `lib/collection/src/shards/shard_holder/shard_mapping.rs` | `ShardKeyMapping`、`shard_ids`、`shard_key`、`shard_id_to_shard_key` |
| 按键路由与回退 | `lib/collection/src/shards/shard_holder/routing.rs` | `split_by_shard`、`select_shards`、`get_shard_ids_by_key`、`route_with_fallback_for_read` |
| 操作拆分 | `lib/collection/src/operations/mod.rs` | `SplitByShard`、`OperationToShard`、`split_iter_by_shard`、`point_to_shards` |

## 参考

- [Qdrant 官方文档：自定义分片](https://qdrant.tech/documentation/guides/distribution/#custom-sharding)
- [Qdrant 官方文档：分片键 API](https://qdrant.tech/documentation/concepts/sharding-key/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)

## 与主核 / AI 的关系

这一页对应主核里"按业务维度做物理分区"的思路：用一个显式的分区键把数据布局与业务边界对齐，让局部操作不必扫描全库。对 AI 工程而言，分片键最常见的用法是按租户或按语料库分区——每个租户一个键，检索与删除只打自己的分片，既隔离数据又降低延迟。要记住两点：一是键决定的是分片集合而非单个分片，键内仍有哈希，想让某键完全独占一片就只给它关联一个分片；二是自定义模式要求显式键，无键写入会直接失败。用错键（比如低基数字段）造成的热点倾斜，比自动分片更难靠扩容治愈——因为热点键的所有点仍聚在同一组分片里。
