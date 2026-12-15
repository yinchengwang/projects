---
project: weaviate
feature: shard-collection-routing
title: 分片 Shard：Collection 到分片的路由
page_type: feature
schema_version: 2
refs:
  - path: usecases/sharding/state.go
    symbols: [State, Physical, Virtual, Shard, PhysicalShard, virtualByToken, initPhysical, initVirtual, distributeVirtualAmongPhysical, GetPartitions]
  - path: usecases/sharding/config/config.go
    symbols: [Config, DefaultKey, DefaultFunction, DefaultVirtualPerPhysical, ParseConfig]
  - path: adapters/repos/db/sharding/resolver.go
    symbols: [ShardResolver, NewShardResolver, byUUIDShardResolver, byTenantShardResolver, ShardTarget, ResolveShard]
  - path: cluster/schema/meta_class.go
    symbols: [ShardFromUUID, ShardOwner, ShardReplicas, ErrShardNotFound]
  - path: cluster/schema/reader.go
    symbols: [SchemaReader, ShardOwnerWithVersion, ShardReplicasWithVersion, ShardFromUUIDWithVersion]
  - path: adapters/repos/db/index.go
    symbols: [shardResolver, withShardOrRemote, ensureShardLocallyReady, shardHasMultipleReplicasWrite]
---

# 分片 Shard：Collection 到分片的路由

## 先讲个场景

你建了一个存放上亿条向量的 Collection，数据分散在集群的三台节点上。现在应用写进来一个对象：这个对象该落到哪台节点的哪个分片？Weaviate 给出的答案不是"查一张中心路由表"，而是一次纯计算——把对象的 UUID 解析成 16 字节，喂给 murmur3 哈希得到一个 64 位 token，用这个 token 在一个有序的虚拟环上找到落点，再读出该虚拟分片归属的物理分片，最后查这个物理分片的副本节点列表。整个过程不访问任何数据文件，只依赖一份经 Raft 同步到每个节点的 `State`。反过来，一条不带 tenant 的查询要么广播到所有物理分片再合并局部 TopK，要么在带 tenant 的多租户场景下直接把租户名当分片名定向送达。这一页要讲清的正是这条从 Collection 到分片再到节点的路由链：分片状态由哪些字段构成、UUID 如何变成片号、虚拟分片这层为什么存在、写入与查询分别怎么用它，以及分片键选得好不好为什么直接决定会不会出现热点。

## 一句话职责

分片路由把"一条对象/一次查询"翻译成"哪一组物理分片、哪台节点"：单租户用 `PhysicalShard` 把对象 UUID 哈希成 token 经 `virtualByToken` 落到 `Physical`，多租户用租户名直接当分片名；`ShardOwner` / `ShardReplicas` 再把分片名解析成节点，写路径据此定位落点、查询路径据此决定广播还是定向。

## 机制是什么

### 它解决什么

**第一，把"数据放哪"变成一次可复现的计算。** 如果每个对象都要去中心节点查"我该去哪"，路由就会成为吞吐瓶颈，且中心节点宕机整库不可写。Weaviate 的做法是让每个节点持有一份相同的 `State`，其中包含物理分片表 `Physical` 与虚拟分片数组 `Virtual`。任何节点拿到同一个 UUID，都能独立算出同一个分片——这就是 `PhysicalShard` 的意义：murmur3 哈希是确定性的，token 到虚拟分片的映射也写在同一份状态里，因此"写时算出的片号"和"读时算出的片号"天然一致，不需要额外的映射存储。

**第二，用虚拟分片这层中间层抹平扩缩容的搬迁量。** 若一个物理分片直接对应一段哈希区间，增加节点时几乎一半数据要重新分布。Weaviate 在每个物理分片之上铺了 `VirtualPerPhysical` 个虚拟分片（默认 128），哈希先落到虚拟分片，再由 `AssignedToPhysical` 指到物理分片。虚拟分片数量在建集合时一次性定好，靠 `rand.Shuffle` 打散后轮询分配给物理分片。这样即便未来重排物理归属，搬的是一个个虚拟分片而不是整段连续区间——这一层是"分片键到物理机"之间的解耦垫。

**第三，把多租户和单租户两种路由收敛到一个接口。** `NewShardResolver` 根据集合是否开启多租户，构造 `byUUIDShardResolver` 或 `byTenantShardResolver`。前者走哈希，后者干脆把租户名当分片名返回。上层 `Index` 只调 `ResolveShard`，不关心底下是哪一种——这让"一个 Collection 切成若干分片"在单租户下是哈希分布、在多租户下是按租户切分，两种语义共用一条调用链。

### 它不解决什么

**不保证分片绝对均衡。** 哈希均匀是概率意义上的，某一批 key 集中在同一段 token 区间就会造成倾斜；`OwnsPercentage` 记录的是虚拟分片按 token 区间算出的理论占比，不是当前对象数。真正的数据倾斜要靠监控看实际对象数，路由层本身不做再平衡。

**不负责把分片搬到节点。** `GetPartitions` 只"算"出每个分片该落在哪些节点，返回一张 map，不改内部状态；真正的副本迁移由 Raft 与后台复制流程完成。路由层读的是已经生效的 `BelongsToNodes`，不参与搬家的执行。

**不在路由阶段校验状态是否就绪。** 路由算出分片名就返回，加载中的分片是否被拒读由 `ensureShardLocallyReady` 在真正取分片时判断——路由和就绪判定是两件事，别混。

### 上下游是谁

- **配置层**：`usecases/sharding/config/config.go` 的 `Config` 定义 `Key` / `Strategy` / `Function` 与分片数，`ParseConfig` 校验只支持 `_id` / `hash` / `murmur3`。
- **状态层**：`usecases/sharding/state.go` 的 `State` / `Physical` / `Virtual` 是路由的权威数据，`Shard` / `PhysicalShard` / `virtualByToken` 做计算，`initPhysical` / `initVirtual` / `distributeVirtualAmongPhysical` 在建集合时铺环。
- **解析层**：`adapters/repos/db/sharding/resolver.go` 的 `ShardResolver` 把对象映射成 `ShardTarget`，统一单租户与多租户两条路。
- **Schema 层**：`cluster/schema/meta_class.go` 的 `ShardFromUUID` / `ShardOwner` / `ShardReplicas` 把 UUID 或分片名解析成片号、属主、副本集；`SchemaReader` 为其加版本与指标包装。
- **存储层**：`adapters/repos/db/index.go` 的 `shardResolver`、`withShardOrRemote`、`ensureShardLocallyReady` 消费解析结果，完成写入与读取的实际分发。

<figure class="wiki-viz" data-viz="weaviate-shard-collection-relations" data-kind="graph-relate" data-title="Collection 到分片再到节点的三级关系图"></figure>

## 数据结构长什么样

### State：一份全节点一致的路由快照

`usecases/sharding/state.go` 的 `State` 是整个分片路由的权威结构。它带 `IndexID`（仅用于监控上报，不参与计算）、`Config`（哈希配置）、`Physical`（分片名到 `Physical` 的 map）、`Virtual`（虚拟分片数组）、`PartitioningEnabled`（是否按分区路由）、`ReplicationFactor`（副本因子），以及一个不序列化的 `localNodeName`——它是每个节点自己的名字，用来判断某分片是否在本机。注意这份状态里同时装着"拓扑"（哪些分片、在哪些节点）与"算法参数"（哈希函数、虚拟分片数），正因为两者在一处，任一节点才能独立路由。

### Physical：分片本体与它的节点归属

`Physical` 结构字段不多但每个都关键：`Name` 是分片名（也是它在 index 目录下的名字）、`OwnsVirtual` 是它持有的虚拟分片名列表、`OwnsPercentage` 是这些虚拟分片的 token 占比之和、`BelongsToNodes` 是副本所在节点列表、`Status` 是租户活动状态。旧格式迁移字段 `LegacyBelongsToNodeForBackwardCompat` 兼容 v1.17 前的单节点记录。`BelongsToNode` 为向后兼容只返回 `BelongsToNodes` 的第一个元素；`IsLocalShard` 拿 `localNodeName` 与 `BelongsToNodes` 比对判断分片是否在本机。路由读的"分片→节点"这一跳，就是 `BelongsToNodes`。

### Virtual：哈希环上的一段 token 区间

`Virtual` 有四个字段：`Name` 是随机生成的虚拟分片名（长度 12 的字符串）、`Upper` 是该名字经 murmur3 哈希后的 64 位上界、`OwnsPercentage` 是它占的 token 区间比例、`AssignedToPhysical` 指向它归属的物理分片名。`initVirtual` 按 `DesiredVirtualCount` 建这么多虚拟分片，逐个哈希得 `Upper`，再按 `Upper` 升序排序——排序之后相邻 `Upper` 的差就是每个虚拟分片"拥有"的 token 段宽度，首段要加上从 `math.MaxUint64` 回绕到 0 的部分。这段宽度除以 `math.MaxUint64` 得到 `OwnsPercentage`。虚拟分片本身不存数据，它只是 token 区间到物理分片的一张映射卡。

### Config：只支持一套固定组合的哈希配置

`Config` 里 `VirtualPerPhysical` 默认 128、`Key` 默认 `_id`、`Strategy` 默认 `hash`、`Function` 默认 `murmur3`；`DesiredCount` 默认等于节点数，`DesiredVirtualCount = DesiredCount * VirtualPerPhysical`，`ActualCount` / `ActualVirtualCount` 暂时与期望值相同。`ParseConfig` 的 `validate` 很严格：`Key` 必须是 `_id`、`Strategy` 必须是 `hash`、`Function` 必须是 `murmur3`，否则直接报错——也就是说当前版本分片键不可自定义，路由键固定是对象 ID。这一点决定了"分片键选不好会热点"在 Weaviate 里主要不是用户选错字段，而是 UUID 分布或数据量本身造成的倾斜。

### ShardTarget：解析结果的最小载体

`adapters/repos/db/sharding/resolver.go` 的 `ShardTarget` 只有两个字段：`Shard` 是目标分片名，`Object` 是原对象指针——把名字和对象绑在一起穿过解析流水线。`ShardTargets` 是它的切片，`GroupByShard` 按分片名把对象聚成 `ShardBatches`（map 到对象切片），供批量写入一次分片一组地提交。批量路径先把整批对象解析成 `ShardTargets`，再 `GroupByShard` 分组——这是批量比逐条省往返的结构基础。

### 三级关系的落点

把上面几个结构串起来，就是图里那条三级链：一个 Collection 对应一份 `State`；`State.Physical` 把 Collection 切成若干 `Physical` 分片，每个 `Physical` Through `OwnsVirtual` 关联一组 `Virtual`；`Virtual.AssignedToPhysical` 反向指回物理分片，`Physical.BelongsToNodes` 再把分片落到具体节点。写入时 token 先命中 `Virtual`，再顺着 `AssignedToPhysical` 到 `Physical`，最后读 `BelongsToNodes` 决定本机处理还是转发。

## 怎么实现的

### 第 1 步：建集合时铺好虚拟环

`State` 的初始化走 `initPhysical` → `initVirtual` → `distributeVirtualAmongPhysical` 三连。`initPhysical` 用 `cluster.NewNodeIterator(nodes, cluster.StartAfter)` 建一个节点迭代器并把起点设为节点列表最后一个，然后按 `DesiredCount` 生成物理分片：每个分片名由 `generateShardName` 随机产生，用 `nodeSet` 去重保证同一轮里不重复选同一个节点作为首节点，副本则顺着一个 `for i := replFactor; i > 1; i--` 循环把迭代器的右邻居依次加进 `BelongsToNodes`。当 `nodeSet` 装满一圈就清空重来，于是分片首节点在集群里循环分布。节点列表为空时直接报错——这是幂等的先验检查。

### 第 2 步：算出虚拟分片的 token 上界

`initVirtual` 先按 `DesiredVirtualCount` 建数组，每个虚拟分片的名字同样由 `generateShardName` 生成，再用 `murmur3.New64()` 把名字写进去取 `Sum64()` 作为 `Upper`。随后 `sort.Slice` 按 `Upper` 升序排。排序是这一步的关键：只有有序，后面 `virtualByToken` 才能用"token 落进哪两个 Upper 之间"来定位。接着逐个算区间宽度——第 0 个特殊，用 `s.Virtual[0].Upper + (math.MaxUint64 - s.Virtual[len-1].Upper)` 把环首尾的回绕段算进去；其余用相邻两个 `Upper` 的差。宽度除以 `math.MaxUint64` 写进 `OwnsPercentage`。这一层把 64 位 token 空间切成若干段，每段挂一张虚拟分片卡。

### 第 3 步：把虚拟分片打散到物理分片

`distributeVirtualAmongPhysical` 先把所有虚拟分片名收进 `ids`，用 `rand.Shuffle` 随机打散，再按 `i % len(physicalIDs)` 轮询挑物理分片。对每张卡：设它的 `AssignedToPhysical` 为挑中的物理分片名，同时把这个虚拟分片追加进该 `Physical.OwnsVirtual`，并把卡的 `OwnsPercentage` 累加到物理分片的 `OwnsPercentage`。轮询 + 打散的组合让每个物理分片拿到的 token 总量尽量接近——即便每段宽度不同，随机分配也能把大段小段混搭开。源码注释直说这是"primitive distribution that only works for initializing"，将来要做动态分片得换更聪明的算法。读到这里就知道：`OwnsPercentage` 是初始化时算出的理论占比，不是实时对象数。

### 第 4 步：token 到虚拟分片的查找是线性扫描

`virtualByToken(token)` 的实现很朴素：从 `Virtual[0]` 开始遍历，只要 `token > s.Virtual[i].Upper` 就 `continue`，遇到第一个 `Upper >= token` 的虚拟分片就返回；扫完都没有就兜底返回 `Virtual[0]`。因为数组按 `Upper` 升序排好，这个"找第一个上界不小于 token"等价于二分查找的语义，但实现用的是线性扫描——源码注释写明它"only used during shard init and update operations, not in regular"。这意味着高频读路径并不直接调它，实际 online 路由走的是 `ShardFromUUID` 那条带版本缓存的链；线性扫描只出现在初始化与变更期。理解这一点，才不会误以为每次写入都在 O(虚拟分片数) 地扫环。

### 第 5 步：PhysicalShard 是哈希到片号的核心

`State.PhysicalShard(in []byte)` 接收对象 ID 的字节形式，先检查 `Physical` 与 `Virtual` 不能为空（否则 `panic`——这是内部不变量，调用方保证已初始化），然后 `h := murmur3.New64(); h.Write(in); token := h.Sum64()` 得到 64 位 token；接着 `virtual := s.virtualByToken(token)` 找到虚拟分片，返回 `virtual.AssignedToPhysical`。整条函数十几行，没有任何 I/O、没有查表锁、没有网络调用——这就是"路由是纯计算"的源码证据。同一个 `in` 永远得到同一个 `AssignedToPhysical`，前提是 `State` 不变；一旦重新分区，`State` 变了，同一对象的落点也会变。

### 第 6 步：Shard 按是否分区分两条路

`State.Shard(partitionKey, objectID string)` 是更上层的入口。当 `PartitioningEnabled` 为真时，它拿 `partitionKey` 直接去 `Physical` map 查：存在就返回 `partitionKey` 本身（源码注释写着 "will change in the future"），不存在返回空串。当分区未开启时，它走 `PhysicalShard([]byte(objectID))`——Key 配置固定是 `_id`，所以 `objectID` 就是对象 ID。这两条分支对应两种产品语义：分区（多租户）按租户名定位分片，非分区（单租户）按对象 UUID 哈希定位。注意分区分支不做哈希，它把 key 当分片名直接用，这也是为什么多租户下"租户名 == 分片名"。

### 第 7 步：ShardResolver 统一两种解析策略

`adapters/repos/db/sharding/resolver.go` 定义了 `ShardResolver`，它把三个函数字段——`resolveShard` / `resolveShards` / `resolveShardByObjectID`——在构造时绑定到具体策略。`NewShardResolver(className, multiTenancyEnabled, schemaReader)` 是分岔口：`multiTenancyEnabled` 为真时绑 `byTenantShardResolver`，否则绑 `byUUIDShardResolver`。`byUUIDShardResolver.ResolveShard` 先跑 `tenantValidator.ValidateTenants(ctx, tenant)`（单租户要求 tenant 为空），再把 `object.ID()` 用 `uuid.Parse` 解析、`MarshalBinary` 转成 16 字节，最后 `r.schemaReader.ShardFromUUID(r.className, uuidBytes)` 拿到分片名，装进 `ShardTarget`。`byTenantShardResolver.ResolveShard` 则校验 tenant 存在且活跃后，直接 `return &ShardTarget{Shard: object.Object.Tenant, Object: object}`——UUID 完全不参与。两条路对上层返回同一种类型，这就是门面价值。

### 第 8 步：从 UUID 到片号经由 Schema 层

`byUUIDShardResolver` 调的 `ShardFromUUID` 不在 resolver 里实现，而在 `cluster/schema` 包。`metaClass.ShardFromUUID(uuid []byte)` 加读锁后直接 `return m.Sharding.PhysicalShard(uuid), m.version()`——注意它把传入字节原样交给 `PhysicalShard`，所以 resolver 里的 `MarshalBinary` 得到的 16 字节才是哈希输入。`SchemaReader.ShardFromUUID(class, uuid)` 再包一层，加一个 `prometheus.NewTimer` 记录 `SchemaReadsLocal` 指标，然后转调 `ShardFromUUIDWithVersion(context.TODO(), class, uuid, 0)`；带版本的方法会走 Raft 读保证读到足够新的状态。于是"本地纯计算"与"读到最新状态"两件事被拆开：计算确定，状态新鲜度由版本读保证。

### 第 9 步：分片名到节点由 ShardOwner / ShardReplicas 完成

算出片号后还需要知道它在哪台节点。`metaClass.ShardOwner(shard)` 拿 `m.Sharding.Physical[shard]`，找不到返回 `ErrShardNotFound`，`BelongsToNodes` 为空返回 "owner node not found"，否则 `return x.BelongsToNodes[rand.Intn(len(x.BelongsToNodes))], m.version(), nil`——多副本时随机挑一个属主，源码注释写明三个理由：避免热点、容忍宕机节点、分散负载。`ShardReplicas(shard)` 则返回 `slices.Clone(x.BelongsToNodes)` 的完整副本列表。`SchemaReader` 同样用 `ShardOwnerWithVersion` / `ShardReplicasWithVersion` 做带版本的包装。路由层用的"主节点"并不固定，是每次随机选——这点对理解读写一致性很关键。

### 第 10 步：写入路径消费解析结果

`Index.PutObject` 一段把前面所有环节串起来：`targetShard, err := i.shardResolver.ResolveShard(ctx, object)` 得到目标分片；若 `shardHasMultipleReplicasWrite(tenantName, targetShard.Shard)` 为真，就先 `i.replicator.PutObject` 写到副本，再走 `withShardOrRemote` 处理本地或远端。`withShardOrRemote` 判断分片是否在本机：本机则 `i.GetShard` 拿分片并执行本地写，非本机则用 `i.remote.PutObject` 转发给属主节点。`shardHasMultipleReplicasWrite` 先看 `replicationEnabled`（副本因子 > 1），再看复制 FSM 是否有该分片的活跃迁移，最后才问 router 的写副本位置——三层判断决定写要不要走复制协调。整条写路径里，路由器只负责"算出名字"，副本协调与跨节点转发是后续环节的职责。

### 第 11 步：读路径的广播与定向

查询分两种。单租户的向量查询不知道对象 UUID（它在找最近的向量），因此由上层把查询广播到 `State.AllPhysicalShards()` 列出的每个分片，各分片算局部 TopK 再合并——`GetClass` 这一层负责跨分片聚合，路由层只提供"有哪些分片"的清单。多租户查询带 tenant，`byTenantShardResolver` 直接把 tenant 当分片名，查询被定向到那一组分片，不必广播。这就是清单里"查询要么广播要么按条件定向"的真相：定向的前提是调用方能给出 tenant 或分片键；给不出时只能全片扫。写路径因为总有对象 ID，永远能定向到单片。

### 第 12 步：新增节点时 GetPartitions 只算不搬

`State.GetPartitions(nodes []string, shards []string, replFactor int64) (map[string][]string, error)` 是扩节点时的分区计算入口。它先校验 `nodes` 非空、`replFactor <= len(nodes)`，再用 `cluster.NewNodeIterator` 按 `StartAfter` 从末节点开始给每个分片选副本节点，逻辑与 `initPhysical` 几乎一样。关键在 `for _, name := range shards` 里的跳过条件：若 `s.Physical[name]` 已存在且 `Status` 不是 FROZEN/FREEZING（即分片还在线），就 `continue` 不再分配——已在线的分片保持原位，避免搬家。返回的 map 只是"建议落点"，源码注释直接写了 TODO："Ensure this function is higherorder, if the repartition result is changed, this will result in inconsistency"。真正的分片迁移由 Raft 与后台流程执行，不在路由层。

<figure class="wiki-viz" data-viz="weaviate-shard-hash-step" data-kind="step-machine" data-title="写入算哈希选分片的推进过程图"></figure>

### 第 13 步：为什么分片键选不好会热点

路由的均衡程度取决于两个因素。其一是 token 区间占比：`OwnsPercentage` 在建集合时由虚拟分片的哈希上界算出，`rand.Shuffle` 打散分配已经尽量把大段小段混搭；但这是概率均衡，段宽本身就随机，某些物理分片天然分到更多 token。其二是实际数据分布：单租户下哈希固定作用于 UUID，若某个业务的 UUID 生成规则带前缀或时间戳聚集，murmur3 仍会把它们打散，但数据量的绝对倾斜——比如某个分片承载的对象远多于其他片——仍会发生。多租户下更明显：租户名直接当分片名，一个"大租户"的数据全落在自己的分片上，不存在哈希打散。因此"分片键选不好会热点"在这套实现里的准确说法是：单租户靠 UUID 哈希天然均衡，风险主要在数据量偏差；多租户是显式按租户切分，热点取决于租户大小分布，路由层不提供自动再平衡。

<figure class="wiki-viz" data-viz="weaviate-shard-owns-state" data-kind="collection-state" data-title="各分片 token 占比 OwnsPercentage 的分布状态图"></figure>

## 一次操作里数据怎么变

一次单租户写入 `{class: "Doc", id: <uuid>}`：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 构造解析器 | `NewShardResolver(class, false, reader)` → `byUUIDShardResolver` | 单租户绑 UUID 策略 |
| 解析对象 | `ResolveShard` → `uuid.Parse` → `MarshalBinary` | UUID 变 16 字节 |
| 算片号 | `SchemaReader.ShardFromUUID` → `PhysicalShard` | murmur3 得 token |
| 找虚拟片 | `virtualByToken(token)` → `Virtual.AssignedToPhysical` | 有序环上定位 |
| 定节点 | `ShardOwner` / `ShardReplicas` | 从 `BelongsToNodes` 选属主 |
| 落盘 | `withShardOrRemote` → 本地 `GetShard` 或 `remote.PutObject` | 本机直接写，远端转发 |

### 从 UUID 到落点一共几次转换

UUID 字符串 → `uuid.UUID` 结构 → 16 字节 `[]byte` → murmur3 的 64 位 token → `Virtual` 的 `Upper` 区间 → `AssignedToPhysical` 片名 → `BelongsToNodes` 节点名。前四步是纯计算，后两步是查 `State`。整个链条里没有任何一步需要读数据文件，这解释了为什么路由本身极快——它本质上是一次哈希加两次 map/数组访问。

### 读的时候为什么看不到"分片键"

因为读不知道对象 ID。向量查询输入是一个向量，关键词查询输入是一个词，都无法哈希成片号。唯一能定向的条件是 tenant——多租户下它等于分片名。所以读路径天然是"广播 + 合并"，而写路径天然是"定向单片"。这个不对称是理解 Weaviate 查询成本的关键：一次近向量搜索的扇形度等于物理分片数，而一次写入只碰一个分片。

### 写入与读取的不对称来自哪里

写路径手里天然握着对象 ID，因此任何一次写入都能定向到唯一分片；读路径手里只有向量或关键词，无法反推对象 ID，只能把请求扇出到全部物理分片。这个不对称不是缺陷，而是路由函数的输入决定的：哈希需要 key，写入有 key，查询没有。理解这一点，就能解释为什么近向量搜索要合并各片局部 TopK，而写入只需要一片一次确认。

### 重新分区后旧对象去哪

如果 `State` 的虚拟分片归属被重新 `distributeVirtualAmongPhysical`，同一个 `Upper` 区间可能换到另一个 `AssignedToPhysical`，于是同一 UUID 算出不同的片名。路由层不搬数据——它只保证"按当前 State 算出的片名"。数据一致性要靠后台的分片迁移把对象搬到新片名对应的目录。这也是为什么 `GetPartitions` 会跳过在线分片：不动在线数据，只在显式迁移流程里改归属。

### 为什么同一份 State 必须同步到每个节点

因为路由是"各算各的"，没有任何节点在写时居中裁决。若两个节点持有的 `Physical` 或 `Virtual` 版本不同，同一个 UUID 会被算到两个不同分片，写进去的数据就再也读不回来。这正是 `ShardFromUUIDWithVersion` / `ShardOwnerWithVersion` 要带版本号读的原因：它们在路由前先把本地状态推进到足够新，把"算"与"状态新鲜度"解耦，但绝不省掉状态一致这个前提。

## 关键取舍

**纯计算换零查表。** `PhysicalShard` 不访问存储、不加锁，让每个节点独立路由；代价是路由正确性完全依赖各节点 `State` 一致，状态不一致时同一对象会被算到不同分片。

**虚拟分片换搬迁粒度。** 128 倍虚拟分片让扩缩容时搬的是小段而非整片；代价是初始化多一层哈希与排序，`virtualByToken` 线性扫数组，且 `OwnsPercentage` 只是理论占比不代表真实负载。

**随机属主换抗热点与容错。** `ShardOwner` 用 `rand.Intn` 选节点，避免固定主节点成为热点、也容忍单机宕机；代价是同一分片的读写可能被打到不同节点，一致性要靠副本协调层单独保证。

**统一接口换两套语义。** `ShardResolver` 让单租户哈希与多租户按名两种策略共用一条调用链；代价是读代码时必须先看清 `multiTenancyEnabled`，否则会把"租户名直接当片名"误读成哈希结果。

## 边界与常见误解

**误解一：以为路由要查中心表。** 不查。`PhysicalShard` 是 murmur3 哈希加有序数组查找，各节点靠一致的 `State` 独立算。

**误解二：以为 `OwnsPercentage` 是当前对象数。** 不是。它来自虚拟分片哈希上界算出的 token 区间宽度，初始化时定死，跟实际写入多少对象无关。

**误解三：以为虚拟分片存数据。** 不存。`Virtual` 只是 token 区间到物理分片的映射卡，`AssignedToPhysical` 指到 `Physical`，数据实际落在物理分片目录里。

**误解四：以为 `virtualByToken` 每次写都跑。** 高频在线路由走 `ShardFromUUID` 带版本读的链；`virtualByToken` 的线性扫描只用在初始化与更新期。

**误解五：以为多租户也按 UUID 哈希选片。** 不。`byTenantShardResolver` 直接返回 tenant 名当 `Shard`，UUID 完全不参与，热点取决于租户大小。

**误解六：以为 `ShardOwner` 返回固定主节点。** 不。多副本时 `rand.Intn` 每次随机挑，注释明说是为避热点和容错。

**误解七：以为 `GetPartitions` 会真的搬分片。** 不。它只返回建议落点的 map，且会跳过在线分片；实际迁移由 Raft 与后台流程做。

**误解八：以为分片键可以配置。** 当前不能。`ParseConfig.validate` 硬性要求 `Key == "_id"`、`Strategy == "hash"`、`Function == "murmur3"`。

**误解九：以为同一分片的总有一个固定主节点。** 没有。`ShardOwner` 每次用 `rand.Intn(len(BelongsToNodes))` 重挑，跨节点的读写可能打到不同副本，一致性由复制协调层兜底。

**误解十：以为路由状态各节点可以略有差异。** 不行。路由是各节点独立算的，任何 `Physical`/`Virtual` 版本不一致都会让同一 UUID 落到不同片名，所以读路径要用 `ShardFromUUIDWithVersion` 把状态推到足够新再算。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/sharding/state.go` | `State` / `Physical` / `Virtual` / `PhysicalShard` | 分片状态与哈希路由核心 |
| `usecases/sharding/config/config.go` | `Config` / `ParseConfig` | 哈希配置与严格校验 |
| `adapters/repos/db/sharding/resolver.go` | `ShardResolver` / `ResolveShard` | 单租户与多租户解析统一 |
| `cluster/schema/meta_class.go` | `ShardFromUUID` / `ShardOwner` / `ShardReplicas` | UUID 到片、片到节点 |
| `cluster/schema/reader.go` | `SchemaReader` | 带版本与指标的读包装 |
| `adapters/repos/db/index.go` | `shardResolver` / `withShardOrRemote` | 写入分发与本机/远端判定 |

## 参考

- [Weaviate 文档：分片与数据分布](https://docs.weaviate.io/weaviate/concepts/architecture)：用户视角的分片与节点关系说明。
- [Weaviate 文档：多租户](https://docs.weaviate.io/weaviate/manage-data/multi-tenancy)：租户名即分片名的路由语义。
- [Weaviate 源码：sharding/state.go](https://github.com/weaviate/weaviate/blob/main/usecases/sharding/state.go)：哈希路由与虚拟环的权威实现。

## 与主核 / AI 的关系

分片路由是"用确定性计算替代查表"的经典范例：把数据分布编码进一份全节点一致的状态，写入与读取各自独立算出同一落点，省掉了中心路由的可用性瓶颈。对 AI 工程有三条可迁移经验。其一，**确定性哈希是最轻的路由**——当路由规则稳定、能容忍重新分区时，与其维护一张要同步的分片表，不如让每个客户端用同一份配置独立算；向量库按 UUID 哈希选片、按租户名选片，本质都是把"放哪"变成一次可复现的函数调用。其二，**中间层决定扩缩容成本**——128 倍虚拟分片把物理机的变更收敛成小段映射的重新指派，这与分布式缓存的一致性哈希环同构；任何需要水平扩展的 AI 索引服务都该在"键"和"机器"之间垫一层稳定的虚拟单元。其三，**算落点与搬数据必须解耦**——`GetPartitions` 只算不搬、在线分片不重分配，是因为路由正确性依赖状态一致，而数据搬迁是另一套带状态机的流程；LLM 系统做分片缓存、会话亲和或模型分片时，也要把"路由决策"和"状态迁移"分开，否则半迁移期就会出现同一请求被算到两个位置的不一致。
