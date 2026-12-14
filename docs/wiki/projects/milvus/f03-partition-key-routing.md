---
project: milvus
feature: partition-key-routing
title: 分区键与分区字段：按字段值切分数据
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/task.go
    symbols: [validatePartitionKey, CreateCollectionTask]
  - path: internal/proxy/dml/util_dml.go
    symbols: [getPartitionKeyFieldData]
  - path: internal/util/typeutil/hash.go
    symbols: [HashKey2Partitions, int64PartitionKeyHasher, stringPartitionKeyHasher, locatePartitionNamesByRoutingTable]
  - path: pkg/common/hash_routing_table.go
    symbols: [HashRoutingTable, NewHashRoutingTable, LocateKey, RoutingMember]
  - path: pkg/util/typeutil/hash.go
    symbols: [HashKey2Partitions, RearrangePartitionsForPartitionKey, HashString2Uint32]
  - path: internal/proxy/dql/task_search.go
    symbols: [ParseKeys, AssignPartitionKeys, GetPartitionIDs]
---

# 分区键与分区字段：按字段值切分数据

## 先讲个场景

你有一个十亿行的设备遥测集合，每台设备有个 `device_id`（`Int64`），查询几乎总是「查某一台设备最近一小时的数据」。如果所有设备的数据都在同一个物理分区里，每次查询都要扫整个集合；如果按 `device_id` 手动建一万个分区、写入时自己算分区名，客户端就得背下整套分区规则，一旦分区数调整，历史数据和新数据会落到不同的映射里。

Milvus 的答案是把这件事交给服务端：建集时在一个字段上打 `is_partition_key` 标记，声明一组物理分区（不指定就用默认值）；写入时用户只管给字段值，Proxy 拿这个值算哈希、定位到某个物理分区；查询时表达式里带上这个字段的过滤条件，Proxy 用同一套哈希把条件翻译成分区 ID 列表，只把这几个分区下发下去。

这里最容易被误解的一点是：**分区键不是查询期的一个普通过滤条件，而是写入期就把行放进了不同分区**。查询侧之所以能省扫描，不是因为它「过滤得更聪明」，而是因为它复用了写入时的同一个哈希函数，直接知道要去哪几个分区找。这一页把建集校验、哈希路由表、写入分桶、查询裁剪这四段串起来。

## 一句话职责

分区键是 `FieldSchema` 上一个 `is_partition_key` 标记：建集时由 `validatePartitionKey` 校验唯一性、类型与分区数，写入时由 `getPartitionKeyFieldData` 取出键值、经 `HashKey2Partitions` 和 `HashRoutingTable` 定位物理分区，查询时由 `ParseKeys` 把表达式里的键值抽出来、用同一套哈希算出分区名再换成分区 ID，实现扫描裁剪。

## 机制是什么

### 它解决什么

**第一，把分区选择从客户端搬到服务端。** 用户只声明「哪个字段是分区键」和「要多少个物理分区」，不必自己维护分区名到数据的映射。`validatePartitionKey` 在 `GetNumPartitions() == 0` 时把分区数补成 `common.DefaultPartitionsWithPartitionKey`，若它超过 `RootCoordCfg.MaxPartitionNum` 就取上限。这个默认值是建集期就定下来的——它直接决定哈希路由表的槽位数。

**第二，让读写两端用同一把尺子。** 写入路径 `repackInsertDataWithPartitionKeyForStreamingService` 调 `HashKey2Partitions(partitionKeys, partitionNames)` 得到每行对应的分区下标；查询路径 `AssignPartitionKeys` 调的是同名函数，只是入参是 `GenericValue` 列表和分区名列表。两者最终都落到 `common.HashRoutingTable.LocateKey`，即 `hash(key) % len(keys)`。同一把钥匙、同一把锁，裁剪才成立。

**第三，给分区集合一个稳定顺序。** `RearrangePartitionsForPartitionKey` 按分区名最后一个下划线后的数字排序，把 map 里的分区名和 ID 整理成下标对齐的两个切片。哈希路由表按这个顺序建 `keys`，所以分区名从 `_0` 到 `_N-1` 的排列一旦确定，键到分区的映射就是确定的，与 map 遍历顺序无关。

### 它不解决什么

- **不做唯一性约束**。分区键只是一个路由维度，不是主键；`validatePartitionKey` 甚至明确禁止它同时是主键。
- **不保证均匀分布**。哈希函数只保证确定性，不保证业务键在各分区间均衡。某个热键的所有行一定会落到同一个分区。
- **不允许手动指定分区名**。`getPartitionKeyFieldData` 在开启分区键模式后发现请求里带了 `PartitionName`，直接返回参数错误（除非 `SkipPartitionKeyCheck` 打开）。
- **不支持任意类型**。建集校验与两个 `HashKey2Partitions` 都只接受 `Int64` 与 `VarChar`，向量字段作为分区键会被明确拒绝。
- **不对结构体数组子字段开放**。`validatePartitionKey` 遍历 `StructArrayFields` 的子字段，发现 `IsPartitionKey` 就报非法 schema。

### 上下游是谁

- **上游**：建集请求里的 `FieldSchema.IsPartitionKey` 与 `NumPartitions`；写入请求里的分区键字段数据；查询/删除表达式里对分区键字段的谓词。
- **下游**：`metaCache.GetPartitionsIndex` 给出分区名列表，`GetPartitionID` 把名字换成 ID；消息流按分区与虚拟通道分桶；查询请求带着裁剪后的 `PartitionIDs` 下发。
- **邻居**：导入路径 `internal/datanode/importv2/hash.go` 的 `HashDataBySchema` 用 `hashByPartition` 把行分到 `[vchannelIndex][partitionIndex]` 的 `HashedData` 桶里；它与在线写入走的是"相同的分区语义、不同的实现入口"。

<figure class="wiki-viz" data-viz="milvus-partkey-routing" data-kind="tree-ops" data-title="分区键哈希到分区集合的路由树：从字段值到物理分区"></figure>

## 数据结构长什么样

### 路由表是一个带锁的取模映射

`common.HashRoutingTable[K, V]` 有四个成员：`mu sync.RWMutex`、`hasher Hasher[K]`、`values map[string]V`、`keys []string`。`NewHashRoutingTable` 把传入的 `values` 按 `String()` 去重后建 map，同时把名字按顺序记进 `keys`。`LocateKey` 在读锁里做三步：空表返回 `ErrRoutingTableNoValues`，无 hasher 返回 `ErrRoutingTableNoHasher`，否则 `h % uint64(len(t.keys))` 取下标，再从 `values[t.keys[idx]]` 拿值。

`NewValueOp` 返回 `hashValueOp`，用 `Add`/`Remove` 累积变更、`Commit` 在写锁里一次性增删。这意味着分区集合可以在运行时调整，且调整期间读操作被读写锁挡住——不会出现"哈希取模用了新长度、值还在旧 map 里"的撕裂。

### 两种键、两个哈希器

`internal/util/typeutil/hash.go` 里定义了 `int64PartitionKeyHasher` 与 `stringPartitionKeyHasher`：前者调 `pkg/util/typeutil.Hash32Int64`（内部是 murmur3 `Sum32` 再与 `0x7fffffff`），后者调 `HashString2Uint32`（CRC32 IEEE，且只取前 `substringLengthForCRC = 100` 个字节）。两个哈希器都返回 `uint64`，交给路由表取模。

`locatePartitionNamesByRoutingTable` 每次调用都新建一张路由表，把所有分区名转成 `common.RoutingMember`，逐个键 `LocateKey`，再把结果放进 `map[string]struct{}` 去重——**多个键路由到同一分区时，查询只下发一个分区 ID**。这与写入侧按行分桶不同：写入需要保留每一行，查询只需要去重后的分区集合。

### 写入侧的 `HashedData`

导入路径的 `HashedData` 定义为 `[][]*storage.InsertData`，注释写明维度是 `[vchannelIndex][partitionIndex]`。`buildRowSelections` 先建 `channelNum × partitionNum` 个空切片，再逐行取主键与分区键值、分别调 `hashPK` 与 `hashPartition`，把行号 `i` 追加进 `selections[c][p]`。`gatherHashRows` 按每个桶的行数分配 `InsertData`，用 `CopyFrom` 一次性拷入。这是一个纯路由结构：它只决定行去哪，不改变行内容。

### `ValueOp`：运行时增删分区

`HashRoutingTable.NewValueOp()` 返回一个 `hashValueOp`，内部攒 `adds` 与 `removes` 两个切片，`Add`/`Remove` 只往里追加，`Commit` 才在写锁里真正改动表。提交时先按 `String()` 去重加入 `values` 与 `keys`，再从 `values` 删除并被 `keys` 里移除对应名字；重复 commit 会返回 `ErrRoutingTableOpCommitted`。这个"先攒后提交"的形状保证一次分区变更是原子的：读线程要么看到旧表、要么看到新表，不会看到"长度已经变了但 map 还没更新"的中间态。对取模路由来说，这种撕裂会直接把键指到错误的分区。

### 两个哈希器的实际差别

`int64PartitionKeyHasher.Hash` 把 `int64` 转成 `uint64` 后交给 `pkg/util/typeutil.Hash32Int64`，后者用 `twmb/murmur3` 的 `Sum32` 并与 `0x7fffffff` 相与——源码注释解释为什么不用另一个 murmur3 包：它在 `-race` 构建下会被 checkptr 拒绝。`stringPartitionKeyHasher.Hash` 走 `HashString2Uint32`，它是 CRC32 IEEE，且只取字符串前 `substringLengthForCRC = 100` 个字节。两者都返回 `uint64`，但一个侧重整数的雪崩混合，一个侧重定长截断的廉价计算。选哪种由字段 `DataType` 决定，用户无法干预。

### 分区名到 ID 的二次翻译

路由表给出的是分区名字符串，而查询请求下发的是 `int64` 分区 ID。`GetPartitionIDs` 用正则匹配分区名，从 metaCache 换出 ID；`repackInsertDataWithPartitionKeyForStreamingService` 则在写入侧遍历 `partitionNames` 逐个 `GetPartitionID` 建 `map[string]int64`。名字是哈希的稳定锚点，ID 是存储层的身份，两者必须一一对应——这也是 `RearrangePartitionsForPartitionKey` 要把名字和 ID 放进下标对齐的两个切片的原因。

<figure class="wiki-viz" data-viz="milvus-partkey-write" data-kind="flow-chart" data-title="带分区键与不带分区键写入的分叉：默认分区 vs 哈希定位"></figure>

## 怎么实现的

### 第一步：建集时把约束一次判完

`validatePartitionKey` 扫描 `schema.Fields`，遇到第一个 `IsPartitionKey` 为真的字段时依次检查：是否已有第二个（有则报"more than one partition key"）、是否同时是主键、是否 `nullable`、类型是否 `Int64`/`VarChar`、`NumPartitions` 是否为负、是否超过 `MaxPartitionNum`。检查通过后记下下标 `idx`，循环结束再按它做两个兜底判定：`MustUsePartitionKey` 打开但没主键字段时报错，`idx == -1` 但指定了 `NumPartitions` 时报"num_partitions should only be specified with partition key field enabled"。

### 第二步：给分区数补默认值

`GetNumPartitions() == 0` 时，代码取 `common.DefaultPartitionsWithPartitionKey` 和 `MaxPartitionNum` 的较小值写回 `t.NumPartitions`。这一步发生在校验函数内部，所以后续组件看到的 schema 与请求里的分区数已经一致。需要注意源码里的判断写的是 `GetNumPartitions() < 0` 报错——负数非法，零才是"让服务端决定"。

### 第三步：写入前先取出分区键列

`InsertTask.PreExecute` 调 `schema.IsPartitionKeyCollection()`（`SchemaInfo` 里就是返回 `HasPartitionKeyField`）。为真时，`getPartitionKeyFieldData` 遍历 `insertMsg.FieldsData` 按 `FieldId` 找到分区键列；为假时，走默认分支：请求没带分区名就调 `GetMetaCache().GetPartitionInfo(..., "")` 拿到默认分区名写回 `insertMsg.PartitionName`，再做 `ValidatePartitionTag`。两条路互斥——分区键模式下手动指定分区名会被拒绝。

### 第四步：哈希到分区名

`AssignPartitionKeys`（`internal/proxy/util.go`）先 `metaCache.GetPartitionsIndex` 取分区名列表，再 `typeutil.GetPartitionKeyFieldSchema` 拿分区键字段，最后调 `internal/util/typeutil.HashKey2Partitions(fieldSchema, keys, partitionNames)`。这个函数按字段类型把 `GenericValue` 拆成 `[]int64` 或 `[]string`，调用 `locatePartitionNamesByRoutingTable`，返回去重后的分区名切片。类型不匹配（比如 `Int64` 字段却传了字符串值）报"the data type of the data and the schema do not match"。

### 第五步：写入时按行放到分区桶

流式写入的 `repackInsertDataWithPartitionKeyForStreamingService` 先把行按主键哈希分到虚拟通道（`assignChannelsByPK`），再取默认分区名列表与对应 ID，然后调 `pkg/util/typeutil.HashKey2Partitions(partitionKeys, partitionNames)` 得到每行一个 `uint32` 分区下标。循环 `channel2RowOffsets` 时，`partitionName := partitionNames[hashValues[idx]]`，把行号收进 `partition2RowOffsets`。**主键决定通道，分区键决定分区，两个维度正交**——同一分区的行可以散在不同通道，同一通道的行也会落到不同分区。

### 第六步：查询时把谓词变成分区 ID

`SearchTask` 在生成执行计划后调 `exprutil.ParseExprFromPlan`，再用 `exprutil.ParseKeys(expr, exprutil.PartitionKey)` 从表达式里抽出分区键的字面值。`AssignPartitionKeys` 用同一套哈希算出分区名，`GetPartitionIDs` 用正则匹配把名字换成 ID。没有任何分区键命中时返回 `nil`，表示不做裁剪；命中多个键时 `locatePartitionNamesByRoutingTable` 已经去重，所以同一个分区只下发一次。

### 第七步：分区集合变化时的顺序保证

`RearrangePartitionsForPartitionKey` 接收 `map[string]int64`，按分区名最后一个 `_` 后面的数字排序，填进与下标对齐的 `partitionNames` 和 `partitionIDs` 两个切片；名字格式不对或下标越界都报错。这条保证很关键：路由表的 `keys` 顺序来自这个切片，如果每次从 map 遍历得到的顺序不同，同一个键会在不同调用里落到不同分区，读写两端就对不上了。

<figure class="wiki-viz" data-viz="milvus-partkey-partitions" data-kind="collection-state" data-title="各分区当前段数与行数状态：哈希桶里的负载倾斜"></figure>

## 一次操作里数据怎么变

拿一个开了分区键的集合看一次写入与一次查询：分区键字段 `device_id` 是 `Int64`，建集时 `NumPartitions = 0`，服务端补成默认值；分区名按 `_0`、`_1`、… 排好。

| 步 | 动作 | 数据形态 |
|---|---|---|
| 0 | 建集校验 | `validatePartitionKey` 通过，`NumPartitions` 被补成默认值 |
| 1 | 分区名排序 | `RearrangePartitionsForPartitionKey` 把 map 整理成下标对齐的两个切片 |
| 2 | 写入受理 | `getPartitionKeyFieldData` 取出 `device_id` 列，拒绝手动分区名 |
| 3 | 通道分桶 | `assignChannelsByPK` 按主键哈希把行号分到各虚拟通道 |
| 4 | 分区分桶 | `HashKey2Partitions` 对每行 `device_id` 取哈希模分区数，得分区下标 |
| 5 | 消息落桶 | `partitionNames[hashValues[idx]]` 决定每行的目标分区，按 `(channel, partition)` 组包 |
| 6 | 查询裁剪 | `ParseKeys` 从表达式抽出 `device_id` 值，同一哈希算出分区名，换 ID 后下发 |

三点值得留意。第一，第 2 步到第 5 步之间，行的分区归属已经确定，但还没有真正写到段文件——分区是写入期的路由决策，不是查询期的过滤条件。第二，第 3 步和第 4 步用的是两个不同的哈希：`assignChannelsByPK` 用主键算通道，`HashKey2Partitions` 用分区键算分区。第三，查询侧的第 6 步能省扫描，是因为第 4 步用了同一个 `HashRoutingTable.LocateKey`；如果分区数在第 4、6 步之间变了，裁剪就会指错分区。

### 一次写入里主键与分区键各走各的路

把第 3、4 步再放大：`assignChannelsByPK(result.IDs, channelNames, insertMsg)` 用主键算 `HashPK2Channels`，把每行分到虚拟通道；`HashKey2Partitions(partitionKeys, partitionNames)` 用分区键算分区下标。两个结果在 `repackInsertDataWithPartitionKeyForStreamingService` 里才汇合——外层循环遍历 `channel2RowOffsets`，内层用 `partitionNames[hashValues[idx]]` 把行号收进 `partition2RowOffsets`。所以消息最终是按 `(channel, partition)` 二维分桶的，任意一维都不能代替另一维。

### 分区倾斜为什么无法靠路由避免

`hash(key) % N` 的均匀性完全取决于键的分布。热键的所有行必然落到同一槽位，这不是 bug，而是"同一键总去同一分区"这一保证的代价。路由表本身不观测桶内行数，`ValueOp` 也只能增删分区、不能把某个热键单独挪走。结果就是写入倾斜会直接变成段数倾斜——某个分区先攒满 growing 段、先封存。想缓解只能换分区键或调整分区数（而后者会让历史数据的映射失效）。

### 查询裁剪的边界

`ParseKeys` 只能从表达式里抽出显式的键值字面量。如果查询条件是范围比较、或者分区键列只出现在函数里，抽不到键，`AssignPartitionKeys` 返回空，请求就退化成不裁剪——扫全部分区。裁剪是"能抽到键才省扫描"的优化，不是无条件保证。这一点和写入侧不同：写入无论如何都要选一个分区。

## 关键取舍

### 取舍一：哈希路由 vs 范围分区

`hash(key) % N` 让任意键都能直接定位，不需要维护键到分区的映射表；代价是范围查询（比如 `device_id > 1000`）无法转成连续分区范围，只能当普通过滤在选中分区里做。Milvus 选择哈希，是把它定位成"精确匹配字段的分桶维度"，而不是通用分区方案。

### 取舍二：分区键不许手动指定分区名

`getPartitionKeyFieldData` 看到请求带了 `PartitionName` 就直接报错。这让"键 → 分区"的映射只有服务端一份，避免了客户端算错导致数据散乱。代价是用户无法把特定业务键固定在特定分区，也无法做手工数据重分布。

### 取舍三：只支持 Int64 与 VarChar

两个 `HashKey2Partitions` 与建集校验一致地只认这两种类型。整数走 murmur3，字符串走 CRC32（且截断到 100 字节）。好处是哈希函数简单、确定、跨语言可复现；代价是时间、浮点、布尔等类型都不能当分区键，截断也让超长字符串的前 100 字节之后的部分不参与路由。

### 取舍四：路由表用读写锁而不是无锁

`HashRoutingTable.LocateKey` 持读锁、`ValueOp.Commit` 持写锁。高 QPS 下每次路由都要拿一次读锁，看起来是开销；换来的是分区增删时不会出现长度与 map 不一致的撕裂。对一个"分区变更很少、路由极频繁"的结构，这个交换是合理的。

## 边界与常见误解

**误解一：以为分区键是查询期的过滤条件。** 它首先决定写入期行落到哪个物理分区；查询裁剪只是复用同一个哈希反查分区。写入时选错分区，查询按正确哈希也找不到数据。

**误解二：以为可以给分区键字段手动指定分区名。** `getPartitionKeyFieldData` 明确拒绝——只要请求带了 `PartitionName` 且 `SkipPartitionKeyCheck` 没开，就报"not support manually specifying the partition names if partition key mode is used"。

**误解三：以为分区键可以与主键是同一个字段。** `validatePartitionKey` 里 `field.GetIsPrimaryKey()` 为真时直接报错，两者必须分开。写入时主键哈希决定通道、分区键哈希决定分区，本来就是两个维度。

**误解四：以为分区键字段可以是任意标量。** 建集校验与两个哈希入口都只支持 `Int64` 和 `VarChar`，向量字段作为分区键会报"currently not support vector field as partition keys"。

**误解五：以为字符串哈希覆盖整串。** `HashString2Uint32` 取 `v[:100]`（`substringLengthForCRC`），超长字符串只有前 100 字节参与 CRC32。两个前 100 字节相同的长字符串一定落到同一分区。

**误解六：以为 `NumPartitions = 0` 会报错。** 恰好相反：`validatePartitionKey` 检查的是 `< 0`，零表示"让服务端补默认值"，代码把 `DefaultPartitionsWithPartitionKey` 与 `MaxPartitionNum` 的较小值写回去。

**误解七：以为查询命中多个键值会下发多个重复的分区。** `locatePartitionNamesByRoutingTable` 把结果放进 `map[string]struct{}` 去重，同一分区只保留一个名字。

**误解八：以为分区名可以从 map 随意遍历。** `RearrangePartitionsForPartitionKey` 按名字末尾的数字排序，保证 `HashRoutingTable` 的 `keys` 顺序稳定；顺序一变，同一个键的取模结果就变，读写两端立即错位。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/task.go` | `validatePartitionKey` | 建集校验：唯一、非主键、非空、类型、分区数上限与默认值 |
| `internal/proxy/dml/util_dml.go` | `getPartitionKeyFieldData` | 从写入消息取分区键列，拒绝手动分区名 |
| `internal/proxy/dml/task_insert.go` | `InsertTask` | 写入前按分区键模式分叉的入口 |
| `internal/util/typeutil/hash.go` | `HashKey2Partitions` | 查询侧：键值到分区名，按类型分派 |
| `internal/util/typeutil/hash.go` | `locatePartitionNamesByRoutingTable` | 建路由表、逐键定位、结果去重 |
| `pkg/common/hash_routing_table.go` | `HashRoutingTable` / `LocateKey` | `hash % len(keys)` 的带锁路由表 |
| `pkg/util/typeutil/hash.go` | `HashKey2Partitions` | 写入侧：分区键列到分区下标 |
| `pkg/util/typeutil/hash.go` | `RearrangePartitionsForPartitionKey` | 按名字末尾数字排序，保证下标稳定 |
| `pkg/util/typeutil/hash.go` | `HashString2Uint32` | 字符串键的 CRC32 哈希（截断到 100 字节） |
| `internal/proxy/dql/task_search.go` | `ParseKeys` / `AssignPartitionKeys` / `GetPartitionIDs` | 查询表达式到分区 ID 的裁剪链 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：本文所有符号的出处，`internal/proxy` 与 `pkg/util/typeutil` 覆盖建集、写入与查询三段路由。
- [Milvus 分区键文档](https://milvus.io/docs/partition_key.md)：用户侧的分区键声明与自动分区行为。
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)：Proxy、协调层与查询节点在分区裁剪中的分工。

## 与主核 / AI 的关系

主核 `engine/db/` 的分区能力落在表继承与查询约束排除上，分区键由声明式约束给出，规划期把谓词转成分区裁剪；Milvus 把这件事压成了一个哈希取模：写入期就把行放进物理分区，查询期用同一哈希反查。两者都追求"少扫数据"，但主核的裁剪基于值的范围，Milvus 的裁剪基于精确键的哈希槽位。

四条工程启示：

1. **写入期决策要让查询期能用同一把尺子。** Milvus 的读写两端都调 `HashRoutingTable.LocateKey`，裁剪才成立。给 agent 设计分桶时，"写入怎么放"和"查询怎么找"必须是同一个函数的两次调用，而不是两份相似代码。
2. **顺序也是一种契约。** `RearrangePartitionsForPartitionKey` 按名字末尾数字排序，防止 map 遍历顺序改变哈希结果。凡是"取模定位"的结构，槽位顺序都必须显式稳定化。
3. **拒绝客户端的越权表达。** 分区键模式下禁止手动指定分区名，把映射权收在服务端一处。给 agent 设计接口时，能收敛到一个权威来源的决策，就不要让调用方"帮忙"算一遍。
4. **哈希只保证确定性，不保证均衡。** 热键必然落同一分区，`hash % N` 不解决倾斜。用这类机制时要明确告诉使用者：它省的是"找哪几个分区"，不是"每个分区数据量相同"。
