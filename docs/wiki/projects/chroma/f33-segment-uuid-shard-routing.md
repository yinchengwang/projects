---
project: chroma
feature: segment-uuid-shard-routing
title: SegmentUuid 与 Shard 路由：段身份如何落到 worker 选择
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/executor/distributed.rs
    symbols: [DistributedExecutor, resolve_clients, choose_client_weighted, choose_query_client_weighted, ClientSelectionConfig, is_retryable_error]
  - path: rust/memberlist/src/client_manager.rs
    symbols: [ClientAssigner, clients, assigned_clients, members_for_tier, node_name_to_client, member_id_to_node_name, replication_factor]
  - path: rust/config/src/assignment/rendezvous_hash.rs
    symbols: [Hasher, assign, assign_one, Murmur3Hasher, merge_hashes, AssignmentError]
  - path: rust/types/src/collection.rs
    symbols: [CollectionAndSegments, CollectionUuid, collection_id]
  - path: rust/types/src/execution/operator.rs
    symbols: [Scan, shard_index, num_shards, log_upper_bound_offset]
  - path: rust/types/src/segment.rs
    symbols: [Segment, SegmentUuid, SegmentShard, get_shards, num_shards, construct_prefix_path]
---

# SegmentUuid 与 Shard 路由：段身份如何落到 worker 选择

## 先讲个场景

你在 chroma 里建了一个集合，写了几百万条向量，然后发一次 knn 查询。你打开源码想搞清楚"这条查询被送到哪台 worker"，凭直觉去找"SegmentUuid 到机器的映射表"——毕竟每个段都带一个 `SegmentUuid`，段文件也按 `segment/{SegmentUuid}` 分目录，路由总该按这个 UUID 来吧。

找了一圈，你没有找到。真正决定请求去哪台机器的，是 `DistributedExecutor::resolve_clients` 里的这一行：

```
let assignment_key = format!("{}:{}", collection.collection_id, scan.shard_index);
```

集合 ID 加 shard 下标，没有 SegmentUuid。你以为的"段路由"实际上是"集合 × 分片槽位路由"，而且这个 key 只在查询编排层出现，不在 segment 层。

让你困惑的第二个点是：`Scan` 结构体里明明带着一个完整的 `CollectionAndSegments`——里面有 `metadata_segment`、`record_segment`、`vector_segment` 三个 `Segment`，每个都有自己的 `SegmentUuid`——可路由时只用到了 `collection.collection_id`。那三个 UUID 去哪了？答案是它们被 worker 用来打开段文件（段的文件路径前缀里含 UUID），而选择"由哪台 worker 打开"这件事完全由集合 ID 与 shard 下标决定。

第三个点是扩容。你往集群里加一台 worker，预期的迁移量取决于路由算法。如果路由是按 `SegmentUuid` 逐一映射，加机器会改动大量 key 的落点；如果按 rendezvous hashing，只有分数被新机器抢走的那些 key 会动。chroma 用的是后者，而且具体到实现是 `murmur3_x64_128` 加一个 `merge_hashes`， members 按名字排序后每次重新 set 进 assignment policy。

这一页要把这套分层讲清：`SegmentUuid` 是段的身份与文件定位符，`SegmentShard` 是执行层的切片，`scan.shard_index` 是路由的第二个坐标，而 `ClientAssigner` 用 rendezvous hashing 把 `集合ID:shard下标` 映射成一组 worker 客户端。扩容之所以"只迁部分 Shard"，根源在哈希算法的性质，不在任何显式的迁移逻辑。

## 一句话职责

`SegmentUuid` 是段的稳定身份，出现在 `Segment.id` 与段文件路径前缀 `segment/{id}` 里；`Shard` 是 `Segment::get_shards()` 按 `num_shards()` 生成的执行切片，带 `shard_index`；`DistributedExecutor::resolve_clients` 把 `collection.collection_id` 与 `scan.shard_index` 拼成 `assignment_key`，交给 `ClientAssigner` 经 rendezvous hashing 选出 `replication_factor` 个 worker 客户端，再用加权随机挑一个发 gRPC 请求。

## 机制是什么

### 它解决什么

**一、把"数据身份"和"执行位置"解耦。** `Segment.id: SegmentUuid` 一旦生成就不变，段文件的所有路径都带它——`Segment::construct_prefix_path_impl` 拼出 `tenant/{tenant}/database/{database_id}/collection/{collection}/segment/{segment_id}`。这个 UUID 回答"我读的是哪份数据"，但完全不回答"谁去读"。执行位置由另一套维度回答：`Scan.shard_index` 与 memberlist 里的活成员集合。两套维度各管一件事，段搬迁时身份不变，成员扩缩容时文件不动。

**二、把分片从"数据切分"降级为"执行槽位"。** `Segment::get_shards()` 的实现很朴素：`num_shards()` 从 `file_path` 里各个 Vec 的长度推出来（并强制所有 Vec 等长），然后 `(0..num_shards).map(|shard_index| SegmentShard::try_from((self, shard_index as u32)))`。它不切向量——每个 `SegmentShard` 复用同一个 `SegmentUuid` 和同一个 `collection`，只是 `file_path` 从 `HashMap<String, Vec<String>>` 变成 `HashMap<String, String>`，即"每个键取第 shard_index 个路径"。所以 shard 更像是"同一组文件族里的第几份"的索引，而不是独立的数据分片。

**三、用 rendezvous hashing 让扩容只影响少量 key。** `Hasher::assign` 对每个成员算 `hash(member, key)`，`Murmur3Hasher::hash` 用 `murmur3_x64_128` 分别哈希 member 和 key，取前 64 位再 `merge_hashes`；然后按分数排序、反转、取前 k 个。这个算法的性质是：新增一个成员时，只有那些新成员分数最高的 key 才会换落点，其余 key 的排名几乎不变。chroma 因此不需要写任何数据迁移逻辑——成员集合变了，路由结果自然只变一小部分。

**四、把 tier 隔离和副本选择收进同一个 assigner。** `ClientAssigner::members_for_tier` 把成员按名字字典序排序，按 `tiers` 容量切成若干层，最后一层吸收剩余成员；请求某 tier 时只在对应层里选。`assigned_clients` 再用 `min(replication_factor, members.len())` 做目标副本数，调用 `assignment_policy.assign(assignment_key, target_replication_factor)`，把选出的节点名转成 gRPC 客户端。 tier 隔离与副本冗余是同一次 assign 的结果，不是两套独立的逻辑。

### 它不解决什么

**不按 SegmentUuid 路由。** 这是本页最需要纠正的一点。`resolve_clients` 拼 key 时用的是 `collection.collection_id`（一个 `CollectionUuid`）和 `scan.shard_index`（u32），段 ID 一次都没出现。

**不做数据迁移。** 成员变化时 `ClientManager` 通过 memberlist 更新 `node_name_to_client` 与 `member_id_to_node_name`，`assignment_policy.set_members(members)` 重设成员集合，仅此而已。没有后台搬运任务、没有 rebalance 队列。数据文件仍按 `SegmentUuid` 的路径放着，只是"谁去读"变了。

**不做强一致选主。** `clients()` 返回的是一组候选客户端（`Vec<T>`，由 `HashMap.into_values()` 得来，顺序不保证），具体打给哪一个由 `choose_client_weighted` 加权随机决定。首次尝试用 `first_attempt_weights`（默认 `[1.0, 1.0, 1.0]`），重试时若 `uniform_on_retry` 为真（默认 true）改用均匀权重。这里没有 leader，只有"按权重挑一个"。

**不决定 shard 数。** `num_shards()` 纯粹从 `file_path` 的 Vec 长度推导。以 HNSW 段为例，flush 只往 `hnsw_index` 键下写一个路径，所以 HNSW 段的 shard 数通常是 1——这意味着对 HNSW 集合而言，"只迁部分 Shard"的粒度非常粗：一次只迁一个槽位。

### 上下游是谁

- **上游**：frontend 的 handler 把请求翻译成 `Count` / `Get` / `Knn` / `Search` plan，每个 plan 带一个 `Scan`；`Scan.collection_and_segments` 是 `CollectionAndSegments`，里面装着三个 `Segment`。
- **中间**：`DistributedExecutor` 持有 `client_assigner`、`replication_factor`、`backoff`、`client_selection_config`、`tiers_config` 五个字段。
- **下游**：`ClientAssigner` → `AssignmentPolicy`（实现是 `RendezvousHashingAssignmentPolicy`，内部一个 `Murmur3Hasher`）→ `node_name_to_client` 里的 `QueryExecutorClient`，最终发 gRPC 到 worker 的 `QueryExecutor` 服务。

## 数据结构长什么样

### CollectionAndSegments：一次扫描拿到的完整快照

```
pub struct CollectionAndSegments {
    pub collection: Collection,
    pub metadata_segment: Segment,
    pub record_segment: Segment,
    pub vector_segment: Segment,
}
```

四个字段，一个集合加三个段。`is_uninitialized()` 用"维度为空且向量段没有文件"来判断集合还没初始化。这个结构体的作用是给 worker 提供一份一致快照——注释明确写着 "consistent snapshot of collection"。路由时只从 `collection` 取 `collection_id`，三个段的 UUID 留给 worker 打开各自的段文件。

<figure class="wiki-viz" data-viz="chroma-sr-collection-state" data-kind="collection-state" data-title="一次 Scan 此刻实际装入的字段：CollectionUuid、三个 SegmentUuid、shard_index 与 client_assigner 的成员表"></figure>

### Scan：路由坐标所在的地方

```
pub struct Scan {
    pub collection_and_segments: CollectionAndSegments,
    pub shard_index: u32,
    pub num_shards: u32,
    pub log_upper_bound_offset: i64,
}
```

`shard_index` 与 `num_shards` 是路由的两个坐标；`log_upper_bound_offset` 是 frontend scout 出来的日志上界，0 表示 worker 要自己 scout。从 proto 转换时有一行 `let num_shards = value.num_shards.max(1)`——即使上游传 0，也至少按 1 个 shard 处理。这条保证让 `shard_index` 永远有合法取值。

### Segment 与 SegmentShard：两种 file_path

`Segment.file_path` 是 `HashMap<String, Vec<String>>`，`SegmentShard.file_path` 是 `HashMap<String, String>`。`SegmentShard` 的五个字段 `id` / `type` / `scope` / `collection` / `metadata` 与 `Segment` 完全一样，唯一差别在 file_path ——从"一个键对应一组路径"变成"一个键对应一个路径"。`SegmentShard::construct_prefix_path` 复用 `Segment::construct_prefix_path_impl`，所以同一个段的每个 shard 前缀路径都含同一个 `SegmentUuid`。

`Segment::num_shards()` 的逻辑是：取第一个 Vec 的长度（至少 1），然后校验所有 Vec 长度都等于它；不等就返回 `SegmentShardError::MismatchedShardCounts`。这个不变量是 shard 机制的基础——如果 `hnsw_index` 键下有 1 个路径而 `user_id_to_offset_id` 键下有 3 个，整个段就无法派生 shard。

`Segment::filepaths_to_prefetch` 也依赖这个结构：按 shard_index 取每个键下的第几个路径，预取该 shard 涉及的全部 blockfile。它明确跳过 `USER_ID_BLOOM_FILTER` 这个键——布隆过滤器由 `BloomFilterManager` 单独管理，不随段预取。对 `Spann` 段只预取 `posting_list_path`，对 `QuantizedSpann` 段预取 `quantized_spann_cluster` / `quantized_spann_embedding_metadata` / `quantized_spann_scalar_metadata` 三个键。这段逻辑说明 shard 不只是路由槽位，也是"一次查询要提前拉哪些文件"的分组单位。

`SegmentUuid` 本身是 `pub struct SegmentUuid(pub Uuid)`，一个包住 `Uuid` 的 newtype，实现了 `Copy / Clone / Eq / Hash / Ord` 等派生（`rust/types/src/segment.rs` 开头处），以及 `FromStr`（解析失败返回 `SegmentConversionError::InvalidUuid`）。它和 `CollectionUuid` 是两个不同的类型——编译器因此不会让你把段 ID 误传成集合 ID。这正是路由 key 用 `collection.collection_id` 而非 `segment.id` 时，类型系统帮得上的地方：想拼错都得显式解包。

### ClientAssigner：成员、客户端与策略的三张表

```
pub struct ClientAssigner<T> {
    node_name_to_client: Arc<RwLock<HashMap<String, T>>>,
    member_id_to_node_name: Arc<RwLock<HashMap<String, String>>>,
    assignment_policy: Box<dyn AssignmentPolicy>,
    replication_factor: usize,
    tiers: Vec<usize>,
}
```

三张表/字段：节点名到客户端、成员 ID 到节点名、assignment 策略对象；外加两个配置量。`assignment_key` 是 `&str`——在 `resolve_clients` 里就是那个 `format!("{}:{}", ...)` 生成的临时字符串。

### RendezvousHashingAssignmentPolicy 与 Murmur3Hasher

`RendezvousHashingAssignmentPolicy` 内部只有一个 `Murmur3Hasher`，`set_members` 把成员存进策略对象，`assign(key, k)` 转发给 `hasher.assign(members, key, k)`。`Murmur3Hasher::hash(member, key)` 分别对 member 与 key 调 `murmur3_x64_128(&mut Cursor::new(...), 0)`，取 128 位结果的前 64 位，再用 `merge_hashes` 合成一个 u64 分数。`Hasher::assign` 把 `(score, member_name)` 排序后 `.rev().take(k)`，即取分数最高的 k 个。

这里有个实现细节值得记：`assign` 在成员数小于 k 时返回 `AssignmentError::InsufficientMember(k, len)`，但 `assigned_clients` 已经用 `min(replication_factor, members.len())` 把 k 压到不超过成员数，所以正常路径不会触发这个错误。

## 怎么实现的

### 第一步：从 plan 里取 Scan，拼出 assignment key

`DistributedExecutor` 的四个方法 `count` / `get` / `knn` / `search` 开头都做同一件事：`let clients = self.resolve_clients(&plan.scan)?;`。`Search` 虽然走的是 fan-out 路径，最终也落到某个 `Scan`。

`resolve_clients` 只有五行：取 `scan.collection_and_segments.collection`，调 `self.tiers_config.resolve_tier(collection)` 解析 tier，拼 `assignment_key = format!("{}:{}", collection.collection_id, scan.shard_index)`，再 `self.client_assigner.clients(&assignment_key, tier)`。失败统一包装成 `ExecutorError::Internal`。

值得强调的是 `collection.collection_id` 的类型是 `CollectionUuid`，`scan.shard_index` 是 `u32`。两者拼出来的字符串形如 `3f2a...:0`。同一个集合的不同 shard 会得到不同的 key，因此可能落到不同的 worker；同一个集合的同一个 shard 在不同请求里得到相同的 key，因此稳定落到同一组 worker（除非成员集合变化）。

### 第二步：tier 解析在 assignment 之前

`tiers_config.resolve_tier(collection)` 返回一个 `Tier`。`ClientAssigner::members_for_tier` 拿所有成员名按字典序排序，然后按 `tiers` 里每层的容量切分：第 i 层取 `tiers[i]` 个成员，最后一层吸收剩下的；请求的层为空时回退到最后一个有成员的层；`tiers` 为空时所有成员都属于默认层。

这套设计让"高优先级集合只在专属 worker 上跑"成为配置问题而不是代码问题。代价是分层完全依赖成员名字的字典序—— worker 名字变了（比如换命名规范），所属层就可能跟着变。

### 第三步：set_members 后做 rendezvous assign

`assigned_clients` 先拿 `node_name_to_client` 的读锁，把键集合交给 `members_for_tier` 得到本层成员；然后 `target_replication_factor = min(self.replication_factor, members.len())`；接着 `self.assignment_policy.set_members(members)`；最后 `assign(assignment_key, target_replication_factor)` 拿到节点名列表。

`set_members` 每次调用都重设成员集合——这不是全局一次性初始化，而是每次路由都做。看起来浪费，但它保证了 memberlist 变化时路由立刻跟上，不需要额外的"成员变更"事件处理。

拿到节点名后，`assigned_clients` 逐个从 `node_name_to_client` 取客户端并 clone；找不到就返回 `ClientAssignmentError::NoClientFound`。最后 `clients()` 把 `HashMap` 用 `into_values()` 摊平成 `Vec<T>`——顺序不保证，这正是下一步要加权随机的原因。

### 第四步：加权随机挑一个客户端发请求

`choose_client_weighted` 先看候选数：0 个返回 `no_clients_found_status()`（gRPC status），1 个直接返回。多个时：

- 首次尝试（`is_retry == false`）用 `config.first_attempt_weights`，默认 `[1.0, 1.0, 1.0]`；候选数少于权重数就截断并打 warn。
- 重试且 `uniform_on_retry` 为真（默认 true）时，权重变成 `vec![1.0; clients.len()]`——重试时把流量均匀撒到其它副本，避免一直打同一个失败的节点。
- 归一化权重后构造 `rand::distributions::WeightedIndex`，`dist.sample(&mut rng)` 取下标。

`count` / `get` / `knn` / `search` 外层都套了 `.retry(self.backoff).when(is_retryable_error)`，重试前会调 `replan_closure(last_error_code)` 重新生成 plan——因为错误码可能意味着 segment 版本变了，旧 plan 里的 `SegmentUuid` 已经过期。

### 第五步：扩容为什么只迁部分 key

`Hasher::assign` 给每个成员按 `hash(member, key)` 打分并取 top-k。新增成员 M 时，M 对某个 key 的分数如果排不进 top-k，那个 key 的选中集合完全不变；只有 M 分数足够高的 key 才会把原来排名最末的成员挤出去。这是 rendezvous hashing（也叫 highest random weight）的标准性质。

chroma 没有写任何"迁移"代码：memberlist provider 发现新成员 → `ClientManager` 往 `node_name_to_client` 加一条 → 下次 `assigned_clients` 读到新成员集合 → `set_members` → assign 结果自然变化。被"迁"走的只有那些哈希落点变化的 `集合ID:shard下标`，其余请求照旧。

### 第六步：shard 数决定扩容粒度

`num_shards()` 从 `file_path` 推导，HNSW 段 flush 时只写 `hnsw_index` 一个键、一个路径，所以 HNSW 段的 shard 数是 1。也就是说，一个 HNSW 集合的 `assignment_key` 形如 `collection_id:0`，只有一个 key。加一台 worker 要么把这个 key 迁走、要么不迁——不存在"只迁 10% 向量"这种细粒度。

真正有多 shard 的是 record / metadata 段：它们的 `file_path` 里同一键下会有多个路径（对应多个 blockfile 分片），`num_shards()` 返回大于 1。但注意路由 key 用的是集合 ID 加 shard 下标，而不是三个段各自的 shard 数——`Scan.shard_index` 是编排层统一给的，三个段必须能派生出相同数量的 shard（`VectorSegmentWriter::from_segment` 会校验 vector 与 record 的 shard 数一致），否则就要返回 `MismatchedShardCount`。

### 第七步：错误路径上的三态

`ClientAssignmentError` 只有两种：`NoClientFound`（成员表里有名字但客户端没建好）与 `AssignmentError`（哈希或成员不足失败），两者都映射成 `ErrorCodes::Internal`。gRPC 侧的 `is_retryable_error` 决定哪些状态码触发重试；`NotFound` 在 backoff 的 `adjust` 里被改成零延迟——segment 版本变化导致 plan 过期时，立刻 replan 比重睡更有意义。

<figure class="wiki-viz" data-viz="chroma-sr-matrix" data-kind="matrix-grid" data-title="rendezvous assign 判定矩阵：每个 worker 成员对每个 集合ID:shard下标 的哈希分数是否进入 top-k 副本集合"></figure>

### 第八步：SegmentUuid 在整条链上的真实位置

把 UUID 的出现点列一遍，就能看清它的职责边界：`Segment.id` 持有它；`SegmentShard.id` 复制它；`construct_prefix_path_impl` 把它拼进文件路径；`DistributedHNSWSegmentWriter::id` 用它标识写入器；flush 用 `IndexUuid`（一个不同的 UUID 类型）标识图文件。而路由 key 里一次都没有它。SegmentUuid 是"数据在哪"的答案，不是"谁来读"的答案。

<figure class="wiki-viz" data-viz="chroma-sr-steps" data-kind="step-machine" data-title="从 Scan 到 gRPC 的逐步推进：每步改了哪个字段，assignment_key 何时生成、成员何时重设、副本何时选出"></figure>

## 一次操作里数据怎么变

拿一次 `knn` 请求走完整条路由，只看每一步的状态变化。起点：memberlist 里有三个 worker 节点 `w-0` / `w-1` / `w-2`，`replication_factor = 2`，`first_attempt_weights = [1.0, 1.0, 1.0]`，`uniform_on_retry = true`，tiers 为空。

| 步 | 经过什么 | 产生的状态变化 | 关键字段 |
|---|---|---|---|
| 1 | frontend 把请求翻译成 `Knn` plan | plan 里生成一个 `Scan`，带上 `CollectionAndSegments` | `scan.shard_index=0`, `num_shards=1` |
| 2 | `resolve_clients(&plan.scan)` | 解析 tier；拼出字符串 `assignment_key` | `collection.collection_id` + `:0` |
| 3 | `client_assigner.clients(key, tier)` → `assigned_clients` | 拿读锁，成员按名字排序，members_for_tier 返回三节点 | `members = [w-0, w-1, w-2]` |
| 4 | 算 `min(replication_factor, members.len())` | 目标副本数定为 2 | `target_replication_factor = 2` |
| 5 | `assignment_policy.set_members(members)` | 策略对象内部的成员集合被刷新 | members 写进 assignment policy |
| 6 | `hasher.assign(key, 2)` | 每个成员算 murmur3 分数，排序取 top-2 | `(score, name)` 排序 |
| 7 | 节点名转客户端 | `node_name_to_client` 查表，clone 出两个 `QueryClient` | `Vec<QueryClient>`（无序） |
| 8 | `choose_client_weighted(..., is_retry=false)` | 按 `[1,1,1]` 归一化后随机选一个 | 选中假设 `w-2` |
| 9 | 发 gRPC `knn(Request)` | 请求到 `w-2`；若返回可重试错误，`attempt_count` 加一 | `is_retry = true` |
| 10 | 重试 | `replan_closure` 用新错误码重建 plan；权重改均匀，可能选 `w-0` | 新 plan 里的 `Scan` 可能带新 `SegmentUuid` |

三点值得留意。

**第一，第 2 步只用集合 ID 和 shard 下标。** 三个段的 `SegmentUuid` 全程不参与路由 key 的生成——它们在第 9 步被 worker 用来打开段文件，但"选哪台 worker"早在第 6 步就定了。

**第二，第 5 步每次路由都重设成员。** 这不是 bug：memberlist 变化可能随时发生，重设保证了路由结果的实时性，代价是每次请求都多一次成员集合拷贝与排序。`set_members` 把成员按顺序存进 `RendezvousHashingAssignmentPolicy`，`assign` 再按 `hash(member, key)` 排序取 top-k。由于 `merge_hashes` 对 (member_hash, key_hash) 做确定性的位混合，同一个 `assignment_key` 在成员集合不变时每次都会得到相同的选中集合——这是"稳定路由"的全部保证来源，没有额外的 sticky session 或会话亲和表。

**第三，第 10 步的 replan 可能改变 SegmentUuid。** segment 版本在 compaction 后会换文件族，旧 plan 里的段 UUID 指向老快照，worker 可能返回 NotFound；`adjust` 把这类错误的退避改成零延迟，让 replan 立刻拿到新快照，而不是睡一个退避周期再重试一个必然失败的 plan。

### 如果此时加一台 worker w-3

memberlist 把 `w-3` 加进 `node_name_to_client`。下一次请求的第 3 步读到四个成员，第 5 步 set 四个成员，第 6 步重新打分。若 `w-3` 对 `collection_id:0` 的分数进不了 top-2，选中集合不变；若能进，原来排名第二的节点被挤掉。没有任何"迁移数据"的步骤——文件仍按 `SegmentUuid` 的路径放在对象存储上，只是下一次读它的 worker 可能换了。

## 关键取舍

### 取舍一：路由 key 用集合 ID + shard 下标，不用 SegmentUuid

**拿到的是**：同一个 shard 的所有请求稳定落到同一组 worker（成员不变时），而同一个集合的不同 shard 可以分散到不同 worker；段 UUID 变化时（compaction 产生新快照）路由不变，避免"改一次段就全网重路由"。

**付出的是**：路由粒度由 shard 数决定，而 shard 数从 `file_path` 推导——HNSW 段通常只有 1 个 shard，所以一个 HNSW 集合的所有查询共享同一个路由 key，无法按向量范围拆分到多台机器。**用"路由稳定性"换掉了"按段细粒度分散"**。

### 取舍二：rendezvous hashing 替代显式迁移表

**拿到的是**：扩容只需更新成员集合，不需要搬迁数据、不需要一致性哈希环的虚拟节点配置、不需要路由表版本管理。成员增减时只有哈希落点变化的 key 换 worker。

**付出的是**：`murmur3_x64_128` 两次加 `merge_hashes` 每次请求都要对全部成员算一遍；成员很多时这是 O(n) 的 CPU 开销。而且算法依赖成员名字的字典序做 tier 切分，命名规范变化会隐性改变 tier 归属。**用"零迁移逻辑"换掉了"每次请求的哈希计算与命名耦合"**。

### 取舍三：副本数用 min(replication_factor, members.len())

**拿到的是**：集群缩容到只剩一台 worker 时不会报 `InsufficientMember`——k 被压到 1，assign 正常返回。

**付出的是**：副本数静默降级，调用方拿到的候选数可能少于配置期望；`choose_client_weighted` 虽然能处理单候选，但冗余能力实际上没了，重试只能打同一台。**用"缩容不报错"换掉了"副本数不足的显式告警"**。

### 取舍四：重试改均匀权重

**拿到的是**：首次失败后，重试不会按原权重反复打同一个副本（`first_attempt_weights` 可能把流量偏向第一个节点），而是均匀撒到其它副本，提高容错命中率。

**付出的是**：权重本身表达的"优先副本"语义在重试时被抹掉——如果第一个副本只是暂时慢而非失败，重试反而会更多打到次优节点。**用"重试分散"换掉了"权重偏好在重试期继续生效"**。

## 边界与常见误解

**误解一：以为路由按 SegmentUuid 做。** 实际 `resolve_clients` 拼的 key 是 `format!("{}:{}", collection.collection_id, scan.shard_index)`，三个段的 UUID 都不参与。SegmentUuid 只用于段文件身份与路径定位。

**误解二：以为 Shard 是向量的物理切片。** `Segment::get_shards()` 只是从 `file_path` 的各个 Vec 里按 `shard_index` 取一个路径，造出一个 `SegmentShard`；它不切向量、不建独立索引。

**误解三：以为加了 worker 就会触发数据迁移。** memberlist 变化时只更新成员表并重设 assignment policy，没有搬运任务。数据文件仍按原 `SegmentUuid` 路径放着，只是"谁去读"变了。

**误解四：以为 HNSW 集合能按向量范围分散到多台 worker。** HNSW 段 flush 只写一个 `hnsw_index` 路径，`num_shards()` 返回 1，整个集合只有一个 `collection_id:0` 路由 key。

**误解五：以为 `clients()` 返回的顺序就是优先级顺序。** 它用 `HashMap.into_values()` 摊平，顺序不保证；真正的选择是 `choose_client_weighted` 用 `WeightedIndex` 采样出来的。

**误解六：以为 tier 是按集合 ID 哈希分的。** `members_for_tier` 按成员名字字典序排序后按容量切分，`resolve_tier(collection)` 只决定"请求哪个层"，不决定"哪个成员属于哪层"。

**误解七：以为 `replication_factor` 是硬保证。** 目标副本数是 `min(replication_factor, members.len())`，集群缩容时会静默降级成实际成员数。

**误解八：以为重试会用同一组权重。** `uniform_on_retry` 默认 true，重试时权重被换成全 1，只有首次尝试用 `first_attempt_weights`（默认 `[1.0, 1.0, 1.0]`）。

**误解九：以为 `set_members` 只在启动时调用一次。** 它在每次 `assigned_clients` 里都被调用，用当次读到的成员集合重设策略对象。

**误解十：以为 `SegmentShard` 有自己的 UUID。** 它的 `id` 字段是从父 `Segment` 复制来的同一个 `SegmentUuid`，`construct_prefix_path` 也复用父段的实现，所以同一段的所有 shard 路径前缀相同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/executor/distributed.rs` | `resolve_clients` | 拼 `collection_id:shard_index`，调 client_assigner |
| `rust/frontend/src/executor/distributed.rs` | `DistributedExecutor` | 持有 assigner、副本数、退避、选择配置与 tier 配置 |
| `rust/frontend/src/executor/distributed.rs` | `choose_client_weighted` | 加权随机选一个客户端，重试改均匀权重 |
| `rust/memberlist/src/client_manager.rs` | `ClientAssigner` | 成员表、客户端表、策略对象与副本数 |
| `rust/memberlist/src/client_manager.rs` | `members_for_tier` | 按名字排序切 tier，末层吸收剩余 |
| `rust/memberlist/src/client_manager.rs` | `assigned_clients` | 每次 set_members 后 assign 出节点名并转客户端 |
| `rust/config/src/assignment/rendezvous_hash.rs` | `Hasher::assign` | murmur3 打分排序取 top-k |
| `rust/config/src/assignment/rendezvous_hash.rs` | `Murmur3Hasher` | 对 member 与 key 分别哈希再 merge_hashes |
| `rust/types/src/execution/operator.rs` | `Scan` | 携带 shard_index / num_shards 的快照坐标 |
| `rust/types/src/collection.rs` | `CollectionAndSegments` | 一个集合加三个段的 consistent snapshot |
| `rust/types/src/segment.rs` | `Segment` / `SegmentShard` | 两种 file_path 与 UUID 身份 |
| `rust/types/src/segment.rs` | `get_shards` / `num_shards` | 从 file_path 长度派生 shard 数 |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/frontend/src/executor/distributed.rs`、`rust/memberlist/src/client_manager.rs`、`rust/config/src/assignment/rendezvous_hash.rs`、`rust/types/src/segment.rs` 是本页所有符号的出处。
- [Rendezvous hashing（HRW）介绍](https://en.wikipedia.org/wiki/Rendezvous_hashing)：新增成员时只有哈希分数被抢走的 key 才换落点，这是扩容只迁部分 Shard 的算法根据。
- [murmur3 哈希说明](https://en.wikipedia.org/wiki/MurmurHash)：`murmur3_x64_128` 在 chroma 里对 member 与 key 分别求值后由 `merge_hashes` 合成分数。
- [gRPC 重试与负载均衡设计](https://grpc.io/docs/guides/load-balancing/)：理解 `choose_client_weighted` 在首次与重试时权重策略不同的背景。

## 与主核 / AI 的关系

主核用 catalog 与页级锁把"数据在哪、谁来处理"绑在事务与 buffer pool 上，chroma 把两者拆成"SegmentUuid 定身份、rendezvous hash 定执行位置"。对 agent 工程的五条启示：

1. **先分清身份与位置。** 稳定 UUID 回答"是哪份数据"，哈希路由回答"谁去读"；把两者混在一个 key 里（比如用数据 UUID 直接做路由键）会让每次快照更新都引发全网重路由。
2. **一致性哈希让扩容变成成员集合更新。** 不需要写迁移逻辑，只要成员表更新并重设 assignment policy，落点自然只变一小部分；这是把算法性质当成系统能力来用。
3. **副本数要做 min 降级。** 集群缩容时 `min(replication_factor, members.len())` 保证不报错，但也要配合告警，否则冗余静默消失。
4. **重试权重应与首次分离。** 首次按偏好权重、重试按均匀权重，能避免反复打同一个失败副本；把这两个策略写成同一个配置会埋下容错隐患。
5. **粒度由数据结构隐式决定时要写清。** shard 数从 `file_path` 长度推导，HNSW 段因此只有一个槽位；"只迁部分 Shard"对 HNSW 集合几乎不成立，这类隐式约束必须在设计文档里显式说明。
