---
project: weaviate
feature: sharding-state-hash
title: ShardingState 哈希：属性哈希分片键
page_type: feature
schema_version: 2
refs:
  - path: usecases/sharding/state.go
    symbols: [State, Config, Physical, Virtual, PhysicalShard, Shard, virtualByToken, initVirtual, initPhysical, distributeVirtualAmongPhysical, GetPartitions]
  - path: usecases/sharding/config/config.go
    symbols: [Config, DefaultVirtualPerPhysical, DefaultKey, DefaultStrategy, DefaultFunction, setDefaults, validate, ParseConfig]
  - path: adapters/repos/db/sharding/resolver.go
    symbols: [ShardResolver, NewShardResolver, byUUIDShardResolver, ResolveShard, ShardTarget]
  - path: cluster/schema/meta_class.go
    symbols: [ShardFromUUID, ShardOwner, ShardReplicas]
  - path: cluster/schema/versioned_reader.go
    symbols: [VersionedSchemaReader, ShardFromUUID, WaitForUpdate]
---

# ShardingState 哈希：属性哈希分片键

## 先讲个场景

你往一个单租户 Collection 写一条对象，只给了 UUID 和属性，没指定它该放哪台节点。Weaviate 却总能把同一个对象写到同一个分片——靠的不是查中心路由表，而是 `ShardingState`（源码里的 `sharding.State`）里存着的一份配置：分片数 `DesiredCount`、虚拟片倍率 `VirtualPerPhysical`、哈希函数 `Function=murmur3`、分片键 `Key=_id`、策略 `Strategy=hash`。写入时先把对象 ID 的字节喂给 murmur3 得到 64 位 token，token 落进一个按上界排好序的虚拟片区间，再由虚拟片的 `AssignedToPhysical` 指到物理分片。整个过程是一次纯计算，不读数据文件、不查中心节点，任何拿到同一份状态的节点都会算出同一个落点，写和读天然对得上。但这份状态有个代价：一旦改了 `DesiredCount`，虚拟片数量随之改变，`rand.Shuffle` 重新打散后同一 UUID 会算出不同的片名——几乎所有对象都要重哈希、搬迁，否则旧数据按新片名再也查不到。这一页讲清 `ShardingState` 的字段、哈希落片的每一步、以及"改分片数为什么要全量重哈希"的源码根据。

## 一句话职责

`ShardingState` 把分片数、虚拟片倍率与哈希函数配置存在一份全节点一致的 `State` 里，`PhysicalShard` 用 murmur3 把对象 ID 字节哈希成 token、经有序虚拟环 `virtualByToken` 定位到 `AssignedToPhysical` 片名，写入据此定向落片；`DesiredCount` 一变虚拟环重建，同一对象落点随之改变，必须全量重哈希搬数据。

## 机制是什么

### 它解决什么

**第一，把"数据放哪"变成一次可复现的纯函数。** 如果每个对象写之前都要去中心节点查"我去哪"，路由就是吞吐瓶颈，中心节点宕机整库不可写。`State.PhysicalShard(in []byte)` 把这件事变成算术：检查 `Physical`/`Virtual` 非空后，`h := murmur3.New64(); h.Write(in); token := h.Sum64()`，再 `virtualByToken(token)` 找片。十几行代码、零 I/O、零锁、零网络。因为 murmur3 确定、`Virtual` 有序，任何节点拿同一份 State、同一个对象 ID，都独立算出同一个片名——"写时算出的片"和"读时算出的片"天然一致。

**第二，用虚拟片这层垫子把键与物理机解耦。** 若物理分片直接对应一段连续 token 区间，加机器就要搬整段数据。`State` 里每个物理片之上铺了 `VirtualPerPhysical`（默认 128）个虚拟片：哈希先落到虚拟片，再由 `AssignedToPhysical` 指到物理片。虚拟片数量在建集合时按 `DesiredCount * VirtualPerPhysical` 一次性定好，名字随机生成、按哈希上界排序、再 `rand.Shuffle` 打散轮询分配给物理片。这一层的价值是：拓扑变化可以收敛成"虚拟片归属的重新指派"，而不用把键空间重切一遍。

**第三，把哈希配置集中在一处并严格校验。** `config.Config` 定义了 `Key` / `Strategy` / `Function` 与分片数，`ParseConfig` 先 `setDefaults(nodeCount)` 填默认值（`VirtualPerPhysical=128`、`Key=_id`、`Strategy=hash`、`Function=murmur3`、`DesiredCount=节点数`），再 `validate()` 硬性要求 `Key` 必须是 `_id`、`Strategy` 必须是 `hash`、`Function` 必须是 `murmur3`，否则直接报错。也就是说当前版本分片键不可自定义——"属性哈希分片键"在源码里的真实含义是：键固定是对象 ID（`_id`），不是用户任选的属性。

### 它不解决什么

**不负责把数据搬到新片。** `GetPartitions` 只"算"出每个分片该落在哪些节点，返回一张 `map[string][]string`，源码注释明说 "It doesn't change the internal state"。真正的搬迁由 Raft 与后台迁移流程做。改 `DesiredCount` 后路由算出的片名会变，但旧数据不会自动跟过去。

**不保证负载绝对均衡。** `initVirtual` 用随机名字哈希出上界，段宽本身就随机；`distributeVirtualAmongPhysical` 虽用 `rand.Shuffle` 把大段小段混搭，但 `OwnsPercentage` 只是初始化算出的理论 token 占比，不是实时对象数。热点还取决于数据分布本身。

**不在路由阶段判定状态是否就绪。** `State.Shard` / `PhysicalShard` 只算出片名就返回，加载中的分片是否被拒读由上层 `ensureShardLocallyReady` 判断。路由与就绪判定是两件事。

### 上下游是谁

- **配置层**：`usecases/sharding/config/config.go` 的 `Config` / `ParseConfig` / `validate` 定义并校验哈希配置。
- **状态层**：`usecases/sharding/state.go` 的 `State` / `Physical` / `Virtual` 是路由权威数据，`initVirtual` / `distributeVirtualAmongPhysical` / `virtualByToken` / `PhysicalShard` 做建环与计算。
- **解析层**：`adapters/repos/db/sharding/resolver.go` 的 `byUUIDShardResolver.ResolveShard` 把对象 UUID 转成 16 字节后交给 schema 层。
- **Schema 层**：`cluster/schema/meta_class.go` 的 `ShardFromUUID` 调 `State.PhysicalShard`；`versioned_reader.go` 的 `VersionedSchemaReader.ShardFromUUID` 先 `WaitForUpdate` 再把状态推到足够新。

<figure class="wiki-viz" data-viz="weaviate-sharding-state-layout" data-kind="struct-layout" data-title="ShardingState 字段含分片数的存储布局图"></figure>

## 数据结构长什么样

### State：拓扑与算法参数放在同一份结构里

`usecases/sharding/state.go` 的 `State` 是分片路由的权威快照，字段有：`IndexID`（仅用于监控上报，注释明说 "Does not influence the shard-calculations"）、`Config`（内嵌的哈希配置）、`Physical`（分片名到 `Physical` 的 map）、`Virtual`（虚拟片数组）、`PartitioningEnabled`（是否按分区路由）、`ReplicationFactor`（副本因子）、`localNodeName`（每个节点自己的名字，不序列化）。把"拓扑"（哪些片、在哪些节点）与"算法参数"（哈希函数、虚拟片数）放在一处，正是任意节点能独立路由的前提：算片需要的全部输入都在这份状态里。

### Config：分片数与哈希函数并排存放

`config.Config` 的字段全是 JSON 序列化的：`VirtualPerPhysical` / `DesiredCount` / `ActualCount` / `DesiredVirtualCount` / `ActualVirtualCount` 是五个数量字段，`Key` / `Strategy` / `Function` 是三个算法字段。默认关系为 `DesiredVirtualCount = DesiredCount * VirtualPerPhysical`，`ActualCount` / `ActualVirtualCount` 暂时与期望值相同——源码注释写明只有引入异步的副本或动态扩缩后两者才会不同。`setDefaults` 里 `DesiredCount` 直接取传入的 `nodeCount`，这就是"分片数默认等于节点数"的来历，也是改节点数会影响落点的根源。

### Virtual：一段 token 区间的映射卡

`Virtual` 四个字段：`Name` 是随机生成的虚拟片名，`Upper` 是该名字经 murmur3 后的 64 位上界，`OwnsPercentage` 是它占的 token 区间比例，`AssignedToPhysical` 指到归属的物理片。`initVirtual` 按 `DesiredVirtualCount` 建数组，逐个哈希名字取 `Sum64()` 当 `Upper`，再 `sort.Slice` 按 `Upper` 升序。第 0 个的区间宽度要用 `Virtual[0].Upper + (math.MaxUint64 - Virtual[last].Upper)` 把环首尾回绕段算进去，其余用相邻两个 `Upper` 的差。排序是 `virtualByToken` 能用"找第一个上界不小于 token"定位的前提。

### Physical：分片本体与节点归属

`Physical` 字段：`Name` 是分片名（也是 index 目录下的名字），`OwnsVirtual` 是它持有的虚拟片名列表，`OwnsPercentage` 是这些虚拟片的 token 占比之和，`BelongsToNodes` 是副本所在节点列表，`Status` 是租户活动状态，另有 `LegacyBelongsToNodeForBackwardCompat` 兼容旧格式。`BelongsToNode()` 为向后兼容只返回 `BelongsToNodes[0]`；`IsLocalShard(nodeName)` 拿节点名与列表比对判断分片是否在本机。路由落到最后一步读的就是 `BelongsToNodes`。

### ShardTarget：解析结果的最小载体

`resolver.go` 的 `ShardTarget` 只有 `Shard`（片名）与 `Object`（对象指针）两个字段，把名字与对象绑在一起穿过解析流水线。`ShardTargets` 是它的切片，`GroupByShard` 按片名把对象聚成 `ShardBatches`（map 到对象切片），供批量写入一次一片地提交。批量路径先把整批对象解析成 `ShardTargets` 再分组，这是批量写入比逐条省往返的结构基础。路由层对上层只暴露 `ShardTarget` 这一种结果，单租户哈希与多租户按名两条策略的差异被藏在解析器内部——上层 `Index` 拿到 `ShardTarget.Shard` 就往下走，不必知道这个片名是哈希算出来的还是租户名直接给的。

## 怎么实现的

### 第 1 步：建集合时把配置定下来

`ParseConfig(input, nodeCount)` 先 `out.setDefaults(nodeCount)` 填默认值，再把输入 map 里的 `virtualPerPhysical` / `desiredCount` / `key` / `strategy` / `function` 逐个读出来覆盖（`optionalIntFromMap` / `optionalStringFromMap` 兼容 JSON 数字与 Go int 两种形态）。读完后重算 `DesiredVirtualCount = DesiredCount * VirtualPerPhysical`，把 `ActualCount` / `ActualVirtualCount` 对齐到期望值，最后 `validate()`。校验很严格：`Key != "_id"` / `Strategy != "hash"` / `Function != "murmur3"` / `DesiredCount < 0` 都直接报错。因此"属性哈希分片键"在当前版本里的准确说法是：键只能是 ID，策略只能是哈希，函数只能是 murmur3——用户能调的只有分片数与虚拟片倍率。

### 第 2 步：初始化时铺物理分片

非多租户时 `InitState` 调 `initPhysical(nodes, replFactor)`。它用 `cluster.NewNodeIterator(nodes, cluster.StartAfter)` 建迭代器并把起点设为末节点，按 `DesiredCount` 生成物理片：每片名由 `generateShardName()` 随机产生（12 位字母数字），首节点从迭代器取、用 `nodeSet` 保证同一轮不重复，副本则顺着 `for i := replFactor; i > 1; i--` 把右邻居依次加进 `BelongsToNodes`。`nodeSet` 满一圈就清空重来，于是分片首节点在集群里循环分布。节点列表为空直接报错——这是幂等的先验检查。多租户时 `InitState` 只建空的 `Physical` map，虚拟环不初始化，因为租户名直接当片名。

### 第 3 步：为每个虚拟片算出 token 上界

`initVirtual()` 按 `DesiredVirtualCount` 建 `Virtual` 数组，每个 `Name` 由 `generateShardName()` 随机生成，`h := murmur3.New64(); h.Write([]byte(name)); Upper = h.Sum64()`。随后 `sort.Slice` 按 `Upper` 升序排。接着逐个算区间宽度：第 0 个用回绕公式 `Virtual[0].Upper + (MaxUint64 - Virtual[last].Upper)`，其余用相邻差；宽度除以 `MaxUint64` 写进 `OwnsPercentage`。这一步把 64 位 token 空间切成若干段，每段挂一张虚拟片卡。

### 第 4 步：把虚拟片打散到物理片

`distributeVirtualAmongPhysical()` 先把所有虚拟片名收进 `ids`，用 `rand.Shuffle` 随机打散，再按 `physicalIDs[i % len(physicalIDs)]` 轮询挑物理片。对每张卡：设 `AssignedToPhysical`，把它追加进物理片的 `OwnsVirtual`，并把 `OwnsPercentage` 累加到物理片。轮询加打散让每个物理片拿到的 token 总量尽量接近。源码注释直言这是 "a primitive distribution that only works for initializing"，将来做动态分片要换更聪明的算法。理解这一点，才知道 `OwnsPercentage` 是理论占比、不是实时负载。

### 第 5 步：token 到虚拟片是线性扫描

`virtualByToken(token)` 从 `Virtual[0]` 开始遍历，`token > Virtual[i].Upper` 就 `continue`，遇到第一个 `Upper >= token` 就返回，扫完兜底返回 `Virtual[0]`。因为数组有序，这个"找第一个上界不小于 token"等价于二分查找的语义，但实现是线性扫描——注释明说它 "should only be used during shard init and update operations, not in regular"。高频在线路由并不直接调它，实际写入走的是 `ShardFromUUID` 那条带版本缓存的链。别误以为每次写都在 O(虚拟片数) 地扫环。

### 第 6 步：PhysicalShard 是哈希到片号的核心

`State.PhysicalShard(in []byte)` 先检查 `Physical` 与 `Virtual` 非空（否则 `panic`，这是内部不变量，调用方保证已初始化），再 `h := murmur3.New64(); h.Write(in); token := h.Sum64()`；接着 `virtual := s.virtualByToken(token)`，返回 `virtual.AssignedToPhysical`。整条函数没有任何 I/O、查表锁、网络调用——这是"路由是纯计算"的源码证据。同一个 `in` 永远得到同一个片名，前提是 `State` 不变；一旦重新分区，落点就变。

### 第 7 步：Shard 按是否分区分两条路

`State.Shard(partitionKey, objectID string)` 是更上层入口：`PartitioningEnabled` 为真时拿 `partitionKey` 直接去 `Physical` map 查，存在就返回 key 本身（注释 "will change in the future"），不存在返回空串；未开启时走 `PhysicalShard([]byte(objectID))`。两条分支对应两种语义：分区（多租户）按租户名定位，非分区按对象 ID 哈希定位。分区分支不做哈希——这就是为什么多租户下"租户名 == 分片名"。

### 第 8 步：ID 字节从 resolver 来

`byUUIDShardResolver.ResolveShard` 先跑租户校验（单租户要求 tenant 为空），再把 `object.ID()` 用 `uuid.Parse` 解析、`MarshalBinary()` 转成 16 字节，最后 `r.schemaReader.ShardFromUUID(r.className, uuidBytes)` 拿片名装进 `ShardTarget`。注意哈希输入是那 16 字节二进制，不是 UUID 的字符串形式。`ResolveShardByObjectID` 走的是同一条转换链，只是直接接收 objectID 参数。`NewShardResolver(className, multiTenancyEnabled, reader)` 在构造时按开关绑定 `byUUIDShardResolver` 或 `byTenantShardResolver`，上层只调统一接口。

### 第 9 步：带版本读保证状态新鲜度

`cluster/schema/meta_class.go` 的 `ShardFromUUID(uuid []byte)` 加读锁后直接 `return m.Sharding.PhysicalShard(uuid), m.version()`。`VersionedSchemaReader.ShardFromUUID(ctx, class, uuid, v)` 再包一层：先 `s.WaitForUpdate(ctx, v)` 把本地状态推进到至少版本 v，再调 `s.schema.ShardFromUUID`。于是"纯计算"与"状态新鲜度"被拆开——计算是确定的，新鲜度由版本读保证。`ShardReplicas` 同样有带版本包装，最后从 `Physical.BelongsToNodes` 取完整副本列表。

### 第 10 步：改分片数为什么要全量重哈希

`GetPartitions(nodes, shards, replFactor)` 是扩节点时的分区计算入口：它用 `NodeIterator` 给每个分片选副本节点，且会跳过 `Status` 为 FROZEN/FREEZING 的在线分片。关键在于它只返回建议 map、不改 `State`，注释带 TODO 警告"若重分区结果变了，回放旧日志条目会造成不一致"。真正改 `DesiredCount` 时要走 `initVirtual` + `distributeVirtualAmongPhysical` 重建虚拟环：虚拟片数量从 `DesiredCount * 128` 变成新值，所有名字重新随机生成、重新哈希排序、重新 `rand.Shuffle` 分配。同一个 UUID 的 16 字节没变、murmur3 结果没变，但它落进的虚拟片区间换了、`AssignedToPhysical` 换了，片名就变了。数据还躺在旧片目录里——所以必须按新落点把对象全量搬一遍，否则写进去再也读不回来。这就是"改分片数 = 全量重哈希 + 搬数据"的完整因果链。

<figure class="wiki-viz" data-viz="weaviate-sharding-hash-trace" data-kind="trace-path" data-title="一条对象经哈希落片的实际轨迹图示"></figure>

## 一次操作里数据怎么变

一次单租户写入 `{class: "Doc", id: <uuid>}` 的落片链条：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 建集合 | `ParseConfig` → `initPhysical` → `initVirtual` → `distributeVirtualAmongPhysical` | 定分片数、铺虚拟环、打散分配 |
| 解析对象 | `ResolveShard` → `uuid.Parse` → `MarshalBinary` | UUID 变 16 字节 |
| 算 token | `PhysicalShard` → `murmur3.New64().Sum64()` | 64 位 token，纯算术 |
| 找虚拟片 | `virtualByToken(token)` → `Virtual.Upper` 区间 | 有序环上定位 |
| 定片名 | `Virtual.AssignedToPhysical` | 得到物理片名 |
| 定节点 | `ShardOwner` / `ShardReplicas` | 从 `BelongsToNodes` 选属主 |

### 从 UUID 到落点一共几次转换

UUID 字符串 → `uuid.UUID` 结构 → 16 字节 `[]byte` → murmur3 的 64 位 token → `Virtual.Upper` 区间 → `AssignedToPhysical` 片名 → `BelongsToNodes` 节点名。前四步是纯计算，后两步是查 `State`。整条链没有任何一步要读数据文件——路由极快的根本原因是它本质是一次哈希加两次 map/数组访问。

### 读的时候为什么看不到"分片键"

向量查询输入是一个向量，关键词查询输入是一个词，都无法哈希成片号。唯一能定向的条件是 tenant——多租户下等于分片名。所以读路径天然是"广播到 `State.AllPhysicalShards()` + 合并各片局部 TopK"，写路径因为总有对象 ID 才能定向单片。这个不对称是路由函数输入决定的：哈希需要 key，写入有 key，查询没有。

### DesiredCount 改成 3→4 时同一对象去哪

假设虚拟片总数是 `DesiredCount * 128`。改成 4 后总数从 384 变 512，`initVirtual` 会为这 512 个新随机名字重算 `Upper` 并重排，`distributeVirtualAmongPhysical` 重新打散轮询。同一个 UUID 的 token 不变，但它的 token 落在哪段 `Upper` 区间、那张虚拟片卡归哪个物理片，全都重排了。绝大多数对象的 `AssignedToPhysical` 会换——不是逐个算旧新对比，而是整张映射被换掉。旧片目录里的对象必须按新映射搬迁，否则按新 State 算出的片名查不到它。

### 为什么 GetPartitions 跳过在线分片

`GetPartitions` 遇到 `s.Physical[name]` 已存在且状态不是 FROZEN/FREEZING 就 `continue`，保持它原来的节点归属。这是为了避免扩节点时把所有在线分片都重新分配——那等于无谓搬家。它只给"新"分片（比如新增租户分片）算落点。这个跳过逻辑也说明：路由状态变更与实际数据搬迁是两条独立路径，路由层刻意不动在线数据。

<figure class="wiki-viz" data-viz="weaviate-sharding-count-diff" data-kind="state-diff" data-title="分片数变更前后同一对象的落点差异图"></figure>

## 关键取舍

**纯计算换零查表。** `PhysicalShard` 不访问存储、不加锁，让每个节点独立路由；代价是正确性完全依赖各节点 `State` 一致，版本不一致时同一对象会被算到不同片名，所以读链要 `WaitForUpdate`。

**虚拟片换搬迁粒度。** 128 倍虚拟片把物理机的变更收敛成小段映射的重新指派；代价是初始化多一层哈希与排序，`virtualByToken` 线性扫数组，`OwnsPercentage` 只是理论占比。

**固定键换可预测性。** `validate()` 把 `Key`/`Strategy`/`Function` 锁死在 `_id`/`hash`/`murmur3`；换来的是任何节点、任何版本算出的片名都一致，代价是用户不能按业务属性自定义分片键，热点只能靠 UUID 分布和数据量控制。

**只算不搬换安全。** `GetPartitions` 只返回建议 map、跳过在线分片；代价是它不能单独完成扩缩容，必须与 Raft 和后台迁移配合，且源码 TODO 明示重分区结果变化会让旧日志回放不一致。

## 边界与常见误解

**误解一：以为分片键可以是任意属性。** 不。`validate()` 硬性要求 `Key == "_id"`，"属性哈希分片键"的准确含义是键固定为对象 ID。

**误解二：以为虚拟片存数据。** 不。`Virtual` 只是 token 区间到物理片的映射卡，`AssignedToPhysical` 指到 `Physical`，数据实际落在物理片目录。

**误解三：以为 `OwnsPercentage` 是当前负载。** 不。它由虚拟片哈希上界算出的区间宽度得来，初始化时定死，与实时对象数无关。

**误解四：以为 `virtualByToken` 每次写都跑。** 高频在线路由走 `ShardFromUUID` 带版本读的链；线性扫描只用于初始化与更新期。

**误解五：以为 `GetPartitions` 会真的搬分片。** 不。它只返回建议落点 map，且跳过在线分片；实际迁移由 Raft 与后台流程执行。

**误解六：以为改 `DesiredCount` 只影响新对象。** 不。虚拟环整体重建，绝大多数老对象的 `AssignedToPhysical` 都会变，必须全量重哈希并搬数据。

**误解七：以为多租户也按 UUID 哈希选片。** 不。`PartitioningEnabled` 为真时 `State.Shard` 直接返回 tenant 名，UUID 不参与。

**误解八：以为 `ActualCount` 会跟 `DesiredCount` 不同。** 当前不会。`setDefaults` / `ParseConfig` 里两者始终对齐，源码注释说只有引入异步扩缩后才分叉。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/sharding/state.go` | `State` / `PhysicalShard` / `initVirtual` / `distributeVirtualAmongPhysical` / `GetPartitions` | 分片状态、哈希路由与虚拟环 |
| `usecases/sharding/config/config.go` | `Config` / `ParseConfig` / `validate` | 分片数与哈希配置校验 |
| `adapters/repos/db/sharding/resolver.go` | `ShardResolver` / `ResolveShard` | UUID 转 16 字节并解析分片 |
| `cluster/schema/meta_class.go` | `ShardFromUUID` | 调 PhysicalShard 得片名 |
| `cluster/schema/versioned_reader.go` | `VersionedSchemaReader.ShardFromUUID` | 带版本读保证状态新鲜 |

## 参考

- [Weaviate 文档：分片与数据分布](https://docs.weaviate.io/weaviate/concepts/architecture)：用户视角的分片与节点关系。
- [Weaviate 源码：usecases/sharding/state.go](https://github.com/weaviate/weaviate/blob/main/usecases/sharding/state.go)：哈希路由与虚拟环的权威实现。
- [Weaviate 源码：usecases/sharding/config/config.go](https://github.com/weaviate/weaviate/blob/main/usecases/sharding/config/config.go)：分片数与哈希函数的默认与校验规则。

## 与主核 / AI 的关系

ShardingState 哈希是"用确定性计算替代查表"的经典范例：把数据分布编码进一份全节点一致的配置，写入与读取各自独立算出同一落点。对 AI 工程有三条可迁移经验。其一，**确定性哈希是最轻的路由**——当规则稳定、能容忍重分区时，与其维护一张要同步的分片表，不如让每个客户端用同一份配置独立算；向量库按 ID 哈希选片本质就是把"放哪"变成一次可复现的函数调用。其二，**中间层决定扩缩容成本**——128 倍虚拟片把物理机变更收敛成小段映射的重新指派，与一致性哈希环同构；任何要水平扩展的 AI 索引服务都该在"键"与"机器"之间垫一层稳定虚拟单元。其三，**算落点与搬数据必须解耦**——`GetPartitions` 只算不搬、在线分片不重分配，是因为路由正确性依赖状态一致，而数据搬迁是另一套流程；LLM 系统做分片缓存或会话亲和时，也要把"路由决策"和"状态迁移"分开，否则半迁移期就会出现同一请求被算到两个位置的不一致。
