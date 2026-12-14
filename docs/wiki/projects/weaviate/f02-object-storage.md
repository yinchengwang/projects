---
project: weaviate
feature: object-storage
title: 对象存储：UUID 与内部 docID 与属性载荷
page_type: feature
schema_version: 2
refs:
  - path: entities/storobj/storage_object.go
    symbols: [Object, DocID, Vectors, MultiVectors, MarshalBinaryDisk, FromBinaryDisk, DocIDFromBinary, PatchDocID]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putOne, putObjectLSM, determineInsertStatus, objectInsertStatus, upsertObjectDataLSM, fetchObject]
  - path: adapters/repos/db/shard_read.go
    symbols: [ObjectByID, MultiObjectByID]
  - path: adapters/repos/db/shard.go
    symbols: [docIdLock, uuidToIdLockPoolId]
  - path: adapters/repos/db/indexcounter/counter.go
    symbols: [Counter, GetAndInc]
  - path: adapters/repos/db/helpers/helpers.go
    symbols: [ObjectsBucketLSM, ObjectsBucketLSMDocIDSecondaryIndex]
---

# 对象存储：UUID 与内部 docID 与属性载荷

## 先讲个场景

你调一次写对象接口，请求体里只有一个 `id`：`"9f8b...-...`，加几项属性和一条向量。数据库返回一个成功，你以为它把"这个对象"存成了一个文件、占了一行。三件事在内部同时发生，而这三件事用的键**互不相同**。

第一，你的 UUID 被 `uuid.MustParse(...).MarshalBinary()` 转成 16 字节，作为 `objects` 桶的主键；整个对象（属性 JSON、向量、时间戳、类名）被 `MarshalBinaryDisk` 压成一段二进制，作为值。第二，分片另从 `indexcounter.Counter` 取一个单调递增的整数 `docID`，它不出现在你的请求里，却写进对象二进制头的固定偏移，还作为二级键挂在同一条桶记录上。第三，同一份向量被抽出来送进向量索引，属性被 `AnalyzeObject` 拆成词项送进倒排桶——它们不再和对象待在一起。

于是你就会撞上三个真实的困惑。为什么按 UUID 取对象是一次 `bucket.Get(16字节)` 就能完成，而按 `docID` 取对象却必须走 `SecondaryViewLookup`？为什么一个"更新"有时候保留原 docID、有时候又分配一个新 docID，而且前者能省掉最贵的向量索引重建？为什么向量索引的倒排/图里存的是整数而不是 UUID，跨桶对账时靠什么把两拨数据拼回同一个对象？

这一页就是把这条"外部 UUID → 内部 docID → 分桶载荷"的链路拆开：42 字节的二进制头长什么样，`determineInsertStatus` 的四档状态怎么决定 docID 的去留，为什么写对象要按"先校验、再定位、再序列化、再落桶、最后建索引"的顺序走，以及这个顺序里哪几步是真正的串行硬约束、哪几步只是实现习惯。

## 一句话职责

`storobj.Object` 是 Weaviate 的对象载体：外部身份是 `models.Object.ID`（UUID），内部身份是 `DocID uint64`，载荷是 `Object`（类名、属性、时间戳）、`Vector` / `Vectors` / `MultiVectors` 三套向量共存的二进制。分片把它按"UUID 主键 + 序列化值 + docID 二级键"写进 `objects` 桶（`helpers.ObjectsBucketLSM`），再把向量与属性分别推给向量索引和倒排桶；读取时按 UUID 主键直接定位，按 docID 走二级视图反查。

## 机制是什么

### 两套编号各解决什么问题

UUID 是**给外部用的稳定身份**：它由调用方提供或由 `checkIDOrAssignNew` 在为空时生成，跨分片、跨节点、跨备份都保持不变，是 REST / GraphQL 里唯一承认的对象标识。它的代价是 16 字节、无序，直接拿它当向量索引的节点号会让图结构和位图索引膨胀且难以压缩。

docID 是**给内部用的紧凑序号**：`indexcounter.Counter.GetAndInc()` 在分片粒度上分配，每次分配返回 `uint64` 并递增持久化计数。它有序、短、可做位图（`roaringset` 与倒排 posts 列表都用 docID），是向量索引节点、倒排列表条目、切面扫描指针的共同货币。它只在单个分片内有意义——同一个整数在不同租户/分片里可以指不同对象，所以对账必须在分片边界内进行。

**关键点是两套编号不是简单的一对一映射表。** 源码里没有一张独立的 `uuid → docID` 映射桶。UUID 是 `objects` 桶的主键，docID 既是对象二进制头里的一个字段，又是同一条记录的二级键（`ObjectsBucketLSMDocIDSecondaryIndex = 0`）。换句话说，"映射"就藏在载荷里和二级索引里，没有第三份状态需要维护。这正是图规划里"UUID 先查映射得到内部编号"这句需要修正的地方：按 UUID 读对象时根本不查 docID，直接主键命中；只有从向量索引/倒排那边拿着 docID 要回对象时，才需要 `SecondaryViewLookup` 做反查。

<figure class="wiki-viz" data-viz="weaviate-object-id-chain" data-kind="graph-relate" data-title="外部 UUID、内部 docID 与三类桶之间的指向关系：映射藏在载荷与二级键里"></figure>

### 一个对象在磁盘上到底长什么样

`storobj.Object` 的字段分三组。`Object models.Object` 装类名、属性 map 与时间戳；`Vector []float32` 是传统单向量；`Vectors map[string][]float32` 是命名向量；`MultiVectors map[string][][]float32` 是多向量；再加 `DocID uint64`、`MarshallerVersion uint8`、`BelongsToNode` / `BelongsToShard` / `IsConsistent` 这些运行时标记（后三者带 `json:"-"`，不落盘）。

`MarshalBinaryDisk` 产出的字节流有一个固定长度的头部，源码注释写得很明确：`version(1) + docID(8) + kind(1) + uuid(16) + createTime(8) + updateTime(8) = 42 bytes`，常量 `marshallerV1HeaderLen = 42`、`marshallerV1UpdateTimeOffset = 34`。头部之后依次是类名、schema JSON、meta JSON、vectorWeights JSON、目标向量偏移量表、目标向量段、多向量偏移量表、多向量段——每一段都是"4 字节长度 + 内容"的前缀格式。

这个布局解释了两个常用操作为什么存在。`DocIDFromBinary(in)` 只需读头部的 8 字节就能拿到 docID，不必反序列化整个对象；`PatchDocID(in, docID)` 能在不重新 marshal 的前提下原地改写这 8 字节。后者服务于一条真实路径：副本同步时源节点把已经序列化好的 `PrecomputedDiskBinary` 直接传过来，目标节点只改 docID 就落盘——源码注释称它为 raw-propagation write path。如果头部不是定长且 docID 不在固定偏移，这个优化就不可能做。

### 为什么对象与向量/属性要分开存

把属性、向量、docID 都塞进同一条桶记录是最直观的做法，Weaviate 没有这么做，原因在查询形态。一次带向量排序 + 属性过滤的查询要先在向量索引里拿到一批 docID，再判断这些 docID 的属性是否满足过滤条件；如果属性和向量在同一个值里，每个候选都要反序列化完整对象，代价随向量维度线性增长。分开存之后，向量索引给整数、倒排桶给 docID 位图、对象桶只在最终取回命中项时读一次。

反过来，分开存带来一个一致性责任：三处写入必须在一次 `putOne` 里按序完成，任何一步失败都要让对象处于"可读但不完整"或"完全没写"的状态，不能处于"对象在桶里但索引没有它"。源码用顺序和 early-return 来处理这件事——这一步是硬约束，后面会逐行拆。

### `objects` 桶的键值与二级索引

桶名来自 `helpers.ObjectsBucketLSM`，常量值就是字符串 `"objects"`；二级索引编号 `ObjectsBucketLSMDocIDSecondaryIndex` 是 `int` 类型的 `0`。写对象时 `upsertObjectDataLSM` 做两件事：把 UUID 的 16 字节当主键 `Put`，同时用 `lsmkv.WithSecondaryKey(0, docIDBytes)` 把 docID 的 8 字节小端表示挂成二级键。

读对象时两条路径对称。`ObjectByID` 把 UUID 转 16 字节后 `bucket.Get(idBytes)`，命中就 `FromBinaryDisk(bytes, className)`；`MultiObjectByID` 把一批 UUID 逐个转字节并批量 `Get`，再用 `FromBinaryDiskWithProps` 按当前 schema 抽属性——源码注释明确说"存储里有但 schema 里已删的属性会被丢弃"。反过来，从 docID 出发的扫描（`docid.ScanObjectsLSM`）先 `SecondaryViewLookup()` 拿一个一致视图，然后把 8 字节 docID 转成主键去读，指针解析不到对象就跳过。

这里有个容易误读的点：二级键是"另建一份 docID → UUID 主键"的索引，不是把 docID 映射直接存在值里。两条信息（值里的 docID 字段与二级键）由同一次 `Put` 写入，所以正常情况下它们不可能指向不同对象；但如果有人绕过 `upsertObjectDataLSM` 直接写桶，这个不变式就没有守护者。

### 写入不是一步，是"校验 → 定位 → 落桶 → 建索引"

`Shard.putOne` 把写对象拆成一条清晰的流水线：先 `rejectDroppedObjectVectors` 拒掉向量索引已删却还带向量的对象；再 `putObjectLSM` 完成对象桶与倒排的写入；然后按 `objectInsertStatus` 的标记决定要不要更新向量索引、要不要清理旧 docID；最后 `WriteWALs()` 刷写缓冲的 WAL 并刷属性长度 tracker 到磁盘。

`putObjectLSM` 内部又是一段串行：`putObjectLSM` 开头先对所有命名向量、多向量、legacy 向量逐个做 `ValidateBeforeInsert` / `ValidateMultiBeforeInsert`，并显式检查向量索引存在（`found == false` 直接报 `vector index not found for %q`）。这段校验在所有状态变更之前，源码注释写得很硬：missing index is a failure here，因为"存了但没索引"的对象在重试时会被当成未变化而跳过建索引，永久成为幽灵。

接着拿 `objectsBucket()`、按 `uuidToIdLockPoolId(idBytes)` 选一把 `docIdLock` 锁，在 `asyncReplicationRWMux.RLock` 下加锁后 `fetchObject(bucket, idBytes)` 读旧对象，再 `determineInsertStatus(prevObj, obj)` 决定 docID 去留。只有过了这一步才 `MarshalBinaryDisk`、`upsertObjectDataLSM`、`AppendChangeLogPut`、`mayUpsertObjectHashTree`、`updateInvertedIndexLSM`。

<figure class="wiki-viz" data-viz="weaviate-object-write-sequence" data-kind="sequence-diagram" data-title="写对象的串行三步：先校验向量、再分配 docID 落桶、最后建向量与属性索引"></figure>

### 锁池为什么按 UUID 取模

`docIdLock []sync.Mutex` 在 `shard_init.go` 里按 `IdLockPoolSize` 分配，`uuidToIdLockPoolId(uuidBytes)` 从 UUID 字节算出一个池下标。它保护的是"同一个 UUID 的读旧对象 → 判状态 → 写新对象"这段临界区：两个并发写同一个 UUID 时必须串行，否则两者都读到 `prevObj == nil`、都去 `GetAndInc()` 拿不同 docID，最后谁后写谁覆盖，前一个 docID 就永远残留在向量索引里。

锁池而不是每 UUID 一把锁，是为了避免随对象数线性增长；代价是不同 UUID 落在同一槽位时会互相阻塞，属可接受的伪冲突。注释里还写明了锁序：`Index.backupLock.RLock(shard) > asyncReplicationRWMux > docIdLock[poolId]`，写路径在 `waitForMinimalHashTreeInitialization` 之后才加 `asyncReplicationRWMux.RLock`，因为初始化 hashtree 需要写锁，持读锁等待会自锁。

### 增量计数器的语义

`indexcounter.Counter` 的 `GetAndInc()` 是"读当前值、加一、返回旧值"的原子操作，并且把计数持久化。这意味着 docID 不是对象数——删除对象不会回收 docID，重试写同一对象若走了新分配路径也会消耗一个新号。分片初始化时 `shard_init_lsm.go` 把 `s.counter.Get()` 记进 `docIDPruneWatermark`，注释说"counter is incremented whenever a new docID is fetched and never"，水印用于判断哪些 docID 已不可能再被引用。

计数器持久化还有一个跨进程含义：重启后新分配的 docID 不会与旧对象冲突，向量索引的 commitlog 才能安全地用 docID 当节点标识。这是"内部编号必须单调"的物理原因，不是风格选择。

### 读取路径为什么一次定位就够

`ObjectByID` 只有四步：UUID 转 16 字节 → `objectsBucket()` 拿桶 → `bucket.Get(idBytes)` → `FromBinaryDisk`。没有"先查 UUID 映射表"这一步，因为主键本身就是 UUID。这是图规划里"按 ID 取对象只需一次定位"的准确表述——它成立的前提是把 UUID 当主键，而不是把 docID 当主键再建映射。

`MultiObjectByID` 稍微绕一点：它先转好一批 `ids`，拿桶后读一次 `bucket.ClassName()`，构造 `AllPropertiesExtraction(schema)`，再逐条 `Get` + `FromBinaryDiskWithProps`。编译 schema 里的属性抽取器一次、复用给整批，是这里唯一的批处理优化；拿不到对象的槽位留 `nil`，由上层 `DB.MultiGet` 按 `OriginalPosition` 组装时跳过。

### 三处同步写入与它们的失败语义

一次成功的写入会改三处：`objects` 桶的记录（含二级键）、倒排桶（属性词项/数值/引用 beacon）、向量索引（图节点或 flat 条目）。`putOne` 的顺序是先对象桶和倒排（在 `putObjectLSM` 里，倒排在对象 upsert 之后），再向量索引，最后 hashtree 与 changelog。

这个顺序有一个明确的好处：向量索引的更新是最后做的，若前面任一步失败，向量索引里不会出现"指向不存在对象"的节点。反过来，若向量索引更新失败，对象已经在桶里且倒排已建——重试时 `compareObjsForInsertStatus` 会发现内容没变、`skipUpsert = true`，`putOne` 直接返回，**不会重做向量索引**。源码用一条注释把这个坑钉死了：missing index is a failure here，因为跳过就永远补不回来。所以"写对象"在失败后不是幂等重放，而是一次可能留下半状态的操作——这是理解重试语义最关键的一点。

### 更新时 docID 的四档状态

`objectInsertStatus` 有五个字段：`docID`、`docIDChanged`、`oldDocID`、`oldUpdateTime`、`docIDPreserved`、`skipUpsert`。`determineInsertStatus` 的判定分四路：

1. `prevObj == nil`：新对象，`GetAndInc()` 拿新 docID。
2. 内容完全相同（`compareObjsForInsertStatus` 返回 `skip`）：保留旧 docID、置 `skipUpsert`；但源码加了一条修正——如果新对象的 `LastUpdateTimeUnix` 更大，就改走 `docIDPreserved` 路径，因为跳过会留下陈旧更新时间，破坏基于时间戳的对账、异步复制与 read-repair。
3. 内容变了但向量没变：`docIDPreserved = true`，保留旧 docID，只更新对象行、hashtree 与倒排（含时间戳 postings），**跳过昂贵的向量索引更新**。
4. 内容变了且向量也变了：地理索引（`geoCoordinates` 用 HNSW 实现）要求 delete+insert 换 docID，因为删除先加墓碑会"盖掉"同 docID 的插入；其他类型同样走 `GetAndInc()` 拿新号，置 `docIDChanged = true`。

这四档解释了为什么"更新"不一定换号，也解释了为什么换号时必须清掉旧 docID 的向量：源码在 `putOne` 里对 `docIDChanged` 分支调 `deleteOldDocIDFromMissingVectors(object, status.oldDocID)`。

### 墓碑、水印与跨桶对账

docID 一旦分配就不回收，但对象可以被删除。删除走 `shard_write_delete.go`，同样按 `uuidToIdLockPoolId` 加锁，先读旧对象拿它的 docID 再删桶记录；向量索引用墓碑标记 docID，倒排 postings 里旧条目靠读取时按对象存在性过滤。这套机制让"docID 仍出现在索引里但对象已删"成为常态而不是错误。

对账工具 `docid.ScanObjectsLSM` 从向量索引/倒排拿到一串 docID 指针，通过二级视图把它们翻译回对象，翻译不到的就跳过（`ScanObjectsLSM` 的注释明确说调用次数可能小于输入长度）。`docIDPruneWatermark` 则划出"低于此值的 docID 不可能再被新写入引用"的界限，为清理提供依据。

### 它不解决什么

不保证跨分片的 docID 唯一——编号是分片本地的，跨节点对账必须用 UUID。不提供 docID 到对象的通用读 API，只有扫描与二级视图查找这两条内部路径。不为属性与向量提供事务快照：对象桶、倒排桶、向量索引分属不同存储，`PutObject` 结束后若进程崩溃在 WAL 刷盘前，可能出现三者进度不一致，需要恢复流程按 changelog 追平。不校验 UUID 与对象内 `models.Object.ID` 一致——写路径用的是参数里的 UUID，而 `FromObject` 构造的对象在 `ID()` 方法里读的是 `Object.ID`，这条一致性依赖上层保证。

### 上下游是谁

- **上游**：`Manager.AddObject` 做完鉴权、补默认值、`ValidateObjectAndNormalizeNames`、`UpdateVector` 之后调 `DB.PutObject`；`Index.PutObject` 按分片路由，最后落到 `Shard.PutObject` / `putOne`。`checkIDOrAssignNew` 在这一层决定 UUID 是沿用调用方给的还是新生成。
- **下游**：`objects` 桶（`helpers.ObjectsBucketLSM`）存值；`updateInvertedIndexLSM` 把属性写进倒排桶与长度 tracker；`updateVectorIndex` 把向量写进 hnsw/flat/dynamic 索引；`AppendChangeLogPut` 与 `mayUpsertObjectHashTree` 服务于异步复制的对账与差异检测。
- **邻居**：`docid.ScanObjectsLSM` 从向量/倒排侧的 docID 回扫对象；`MultiObjectByID` 供引用解析的批量取对象；`docIDPruneWatermark` 是清理旧 docID 的水印。

<figure class="wiki-viz" data-viz="weaviate-object-bucket-struct" data-kind="struct-layout" data-title="objects 桶里的键值与 42 字节载荷布局：docID 既在头里也是二级键"></figure>

## 数据结构长什么样

### `Object` 的字段分组

`storobj.Object` 的字段可以分成三组，理解分组才能理解"为什么一个对象要写三处"。

| 组 | 字段 | 落盘形态 | 消费方 |
|---|---|---|---|
| 身份 | `DocID uint64`、`MarshallerVersion uint8`、`Object.ID`（UUID） | 头部定长字段 + 桶主键 | 二级视图、向量索引、备份 |
| 属性 | `Object models.Object`（类名、Properties、创建/更新时间） | schema JSON + meta JSON 段 | 倒排桶、GraphQL 返回 |
| 向量 | `Vector []float32`、`Vectors map[string][]float32`、`MultiVectors map[string][][]float32` | 目标向量段 + 多向量段 | hnsw / flat / dynamic 索引 |
| 标记 | `BelongsToNode`、`BelongsToShard`、`IsConsistent`、`PrecomputedDiskBinary` | `json:"-"`，不按普通字段落盘 | 副本传播、raw 写路径 |

`PrecomputedDiskBinary` 值得单独说：当写路径已经有一段序列化好的字节（副本传播场景），它会被原样持久化，只由 `PatchDocID` 改掉头里的 8 字节。这是"载荷与 docID 解耦"带来的直接优化——如果属性与 docID 混在同一段可变 JSON 里，就做不到。

### 42 字节头的精确偏移

`storage_object.go` 里的注释与常量把头部钉死了：

```
version(1) + docID(8) + kind(1) + uuid(16) + createTime(8) + updateTime(8) = 42 bytes
marshallerV1HeaderLen        = 1 + 8 + 1 + 16 + 8 + 8 // 42
marshallerV1UpdateTimeOffset = 1 + 8 + 1 + 16 + 8     // 34
```

| 字段 | 偏移 | 宽度 | 谁读它 |
|---|---|---|---|
| `version` | 0 | 1B | `FromBinaryDisk` 分派解码版本 |
| `docID` | 1 | 8B | `DocIDFromBinary`、`PatchDocID` |
| `kind` | 9 | 1B | 解码分派 |
| `uuid` | 10 | 16B | 解码后写回 `Object.ID` |
| `createTime` | 26 | 8B | `CreationTimeUnix` |
| `updateTime` | 34 | 8B | `LastUpdateTimeUnix`、对账比较 |

头部之后是"4 字节长度 + 内容"的序列：类名、schema JSON、meta JSON、vectorWeights JSON、目标向量偏移量表、目标向量段、多向量偏移量表、多向量段。`maxVectorLength = math.MaxUint16`、`maxSchemaLength = math.MaxUint32` 等一组上限常量定义了每段的最大尺寸。

### 桶里的键值布局

```
key   = uuid.MarshalBinary()                       // 16 字节
value = MarshalBinaryDisk(skipClassName)           // 42B 头 + 前缀长度段
2nd   = lsmkv.WithSecondaryKey(0, LE64(docID))     // 8 字节小端
```

`ObjectsBucketLSM` 常量值是 `"objects"`，`ObjectsBucketLSMDocIDSecondaryIndex` 常量值是 `0`。二级视图 `SecondaryViewLookup()` 由 `bucket` 提供，在 docID 扫描里取一次一致视图，避免每读一个指针都重新固定 segment 集合。把主键、值、二级键三种视图放在同一个桶上，是"一次 Put 保证三处一致"的物理基础：LSM 的一次写对 memtable 与后续 segment 是原子的，不会出现主键写成功而二级键缺失的中间态。

### 为什么桶值里同时留 UUID 与 docID

既然主键已经是 UUID，为什么值头里还要再存一份 16 字节 UUID？因为向量索引、倒排列表、changelog、备份清单这些结构只带 docID 或二进制载荷，不带桶主键。它们在需要"回连对象身份"时，要么查二级键拿主键、要么直接从载荷头读 UUID。后者省一次索引查找：`DocIDFromBinary` 与 `DocIDAndTimeFromBinary` 这类 digest-only 扫描只读头部 `MarshallerV1HeaderLen = 42` 字节，就能同时拿到 docID、UUID 与更新时间，不必把整个属性 JSON 与向量段解出来。这是"头部定长"设计的第二个收益，第一个是 `PatchDocID` 的原地改写。

### `objectInsertStatus` 的五字段

| 字段 | 语义 | 谁设置 |
|---|---|---|
| `docID` | 本次要用的编号 | 所有分支 |
| `docIDChanged` | 换了新号，旧号要从向量索引清掉 | 第 4 路（向量变） |
| `oldDocID` | 换号前的编号 | 有旧对象时 |
| `oldUpdateTime` | 旧更新时间，供 hashtree 抹除旧叶 | 有旧对象时 |
| `docIDPreserved` | 内容变了但向量没变，跳过向量索引 | 第 2/3 路修正后 |
| `skipUpsert` | 内容完全没变，连对象桶都不写 | 第 2 路 |

这张表是理解"更新到底做了什么"的钥匙：两个布尔（`docIDChanged` 与 `docIDPreserved`）互斥地决定是否碰向量索引，`skipUpsert` 决定是否碰任何存储。

## 怎么实现的

### 第一步：入口先拒 dropped 向量与只读分片

`PutObject` 先查 `isReadOnly()` 与 `usageLimits.CheckObjects(ctx, 1, className)`，再把 `object.ID()` 转 16 字节。`putOne` 紧接着调 `rejectDroppedObjectVectors`：命名向量或 legacy 向量若指向一个已被标记 `none`（索引删除）的目标，写请求直接失败，早于任何桶变更。这是"模式层"对对象写的第一道拦截，与 `usecases/objects` 里的 `validateObjectAndNormalizeNames` 分属两层。

### 第二步：三组向量各自做存在性与维度校验

`putObjectLSM` 开头有三段循环，分别处理 `obj.Vectors`、`obj.MultiVectors`、`obj.Vector`：

- 命名向量：`WithVectorIndex(targetVector, ...)` 找不到索引就返回 `vector index not found for %q`。
- 多向量：先 `asMultiVectorIndex` 确认索引支持多向量，再 `ValidateMultiBeforeInsert`。
- legacy 向量：仅当 `s.index.GetVectorIndexConfig("") != nil` 时才校验，否则无索引的集合允许不带向量写入。

源码注释把顺序的理由写得很直白：校验发生在任何变更落盘之前，因为"没有索引的对象"在重试时会被判成未变化（`skipUpsert`）而永不建索引。

### 第三步：拿锁、读旧对象、判状态

校验过后才 `objectsBucket()` 拿桶句柄，按 `uuidToIdLockPoolId(idBytes)` 选 `docIdLock` 槽位。锁在 `asyncReplicationRWMux.RLock()` 之内加，且要等 `waitForMinimalHashTreeInitialization(ctx)` 完成——注释说初始化 hashtree 需要在写锁下装 gate，持读锁等待会自锁。锁内 `fetchObject(bucket, idBytes)` 读旧对象，交给 `determineInsertStatus`。

`determineInsertStatus` 的四路判定见前文"更新时 docID 的四档状态"。其中第 2 路的时间戳修正值得再强调：`if skip && nextObj.LastUpdateTimeUnix() > prevObj.LastUpdateTimeUnix()` 就把 `preserve, skip = true, false`，从"完全跳过"改成"刷新对象行但不碰向量索引"。源码注释指向 timestamp-based reconciliation（异步复制、read-repair）——跳过会让陈旧时间戳留在桶里，破坏按时间选新的逻辑。

### 第四步：序列化并落桶，一次 Put 写三处

`obj.DocID = status.docID` 之后，`MarshalBinaryDisk(skipClassName)` 产出字节；若 `PrecomputedDiskBinary != nil` 则走 raw 路径只 `PatchDocID`。然后 `upsertObjectDataLSM(bucket, idBytes, objBinary, status.docID)` 把 16 字节 UUID 当主键、docID 的小端 8 字节当二级键，一次 `bucket.Put` 写完。

紧接着 `AppendChangeLogPut(idBytes, lastUpdateTime, objBinary)` 把这次写进 changelog（异步复制的 SSOT 是桶，changelog 是给对账用的旁路），再 `mayUpsertObjectHashTree` 按 `hashtreeLeafForHeight(uuidBytes, height)` 定位叶并 `AggregateLeafWith`。旧对象存在时先用 `oldUpdateTime` 抹除旧叶，再写入新叶，顺序是先 live tree 后 checkpoint tree，避免 fold 失败留下撕裂叶。

### 第五步：倒排与向量索引按序更新，失败不做补偿

`updateInvertedIndexLSM` 在 `putObjectLSM` 末尾执行：先 `loadPropValueIndexState()` 取属性索引状态快照，再对新对象 `AnalyzeObject`，若有旧对象也分析一份用于差量；`docIDChanged || docIDPreserved` 时先 `subtractPropLengths(prevProps)` 把旧的属性长度贡献减掉，再写新词项。

回到 `putOne`，向量索引在对象桶之后更新：三组向量各走 `updateVectorIndex` / `updateMultiVectorIndex`，`docIDChanged` 时额外 `deleteOldDocIDFromMissingVectors`。最后 `WriteWALs()` 与 `GetPropertyLengthTracker().Flush()` 刷盘。这条流水线没有事务、没有回滚：任一步失败，前面已写的部分留在原地，靠重试语义与恢复流程兜底——而 `skipUpsert` 会让部分重试路径跳过补写，这是必须记住的边界。

### 第六步：读路径按 UUID 一次定位

`ObjectByID` 四步：UUID 转字节 → `objectsBucket()` → `bucket.Get(idBytes)` → `FromBinaryDisk(bytes, className)`。`className` 从 `bucket.ClassName()` 读，写对象时 `skipClassName` 参数决定是否把它存进载荷，所以读侧必须从桶元数据补。

`MultiObjectByID` 先转好一批 `ids`，拿桶后读一次 `bucket.ClassName()`，用 `AllPropertiesExtraction(schema)` 构造属性抽取器，再逐条 `Get` + `FromBinaryDiskWithProps`。拿不到的槽位留 `nil`，`DB.MultiGet` 按 `OriginalPosition` 组装时跳过——引用展开时目标被删就是走这条路返回空引用，而不是整查询失败。

### 第七步：docID 回扫与水印

`docid.ScanObjectsLSM` 的 `init()` 拿 `objects` 桶，`scan()` 里 `SecondaryViewLookup()` 取一致视图，然后按并发 worker 把每个 8 字节 docID 当二级键查回主键、读对象、调 `ObjectScanFn`。注释说指针解析不到对象就跳过，所以扫描调用数可能小于输入长度。`docIDPruneWatermark` 在 `shard_init_lsm.go` 里记成 `s.counter.Get()`，界定"不可能再有新写引用"的旧号范围，为清理提供判据。

## 一次操作里数据怎么变

拿一次"新建对象 + 原地更新属性 + 再更新向量"走三遍，只看五个量：UUID 主键、docID、`objects` 桶记录数、倒排条目、向量节点。

| 步 | 动作 | UUID 主键 | docID | 桶记录 | 倒排 | 向量节点 |
|---|---|---|---|---|---|---|
| 0 | 空分片 | — | counter=0 | 0 | 0 | 0 |
| 1 | `checkIDOrAssignNew` 得到 UUID `9f8b…` | `9f8b…` | — | 0 | 0 | 0 |
| 2 | `validateObjectAndNormalizeNames` 通过 | 同上 | — | 0 | 0 | 0 |
| 3 | `putObjectLSM` 校验向量、读旧对象为 nil | 同上 | — | 0 | 0 | 0 |
| 4 | `determineInsertStatus`：`GetAndInc()` | 同上 | **1** | 0 | 0 | 0 |
| 5 | `MarshalBinaryDisk` + `upsertObjectDataLSM` | 同上 | 1 | 1 | 0 | 0 |
| 6 | `updateInvertedIndexLSM` | 同上 | 1 | 1 | **N** | 0 |
| 7 | `updateVectorIndex` | 同上 | 1 | 1 | N | **1** |
| 8 | 改一个属性（向量不变）再写 | 同上 | **1（保留）** | 1 | N（增删差量） | 1（跳过） |
| 9 | 改向量再写 | 同上 | **2（新号）** | 1 | N | **2**（旧 1 加墓碑） |

第 5 步那条桶记录有两个入口：主键是 16 字节 UUID，二级键是 docID=1 的 8 字节小端值。第 6 步的 `N` 是属性被切出的词项/数值数量，由 `AnalyzeObject` 决定；它和对象值不在同一个桶里。第 9 步最值得记：UUID 主键没变（所以按 UUID 读还是拿到同一对象），但 docID 从 1 变成 2，向量索引里新增节点 2、节点 1 被墓碑化，`objects` 桶记录仍是 1 条——**docID 不是对象的稳定身份，UUID 才是**。

### 同一份对象被两条路径读到的差异

按 UUID 读（`ObjectByID`）拿到的是 `FromBinaryDisk` 解出的完整对象，包含所有落盘属性；按 docID 扫（`ScanObjectsLSM`）默认也能解出完整值，但在带 `properties` 参数的批量路径里，`FromBinaryDiskWithProps` 只抽 schema 里还存在的属性。所以一个属性被删掉以后，老对象在两种读法下可能呈现不同字段集，这不是 bug，而是"schema 是读视图"的直接后果。

### 重试时的半状态

第 7 步失败是最麻烦的：桶和倒排已经写好，向量节点没建。再次写同一对象时 `fetchObject` 读到旧对象，`compareObjsForInsertStatus` 判定内容相同、`skipUpsert = true`，`putOne` 直接返回，向量节点永远补不上。这就是 `putObjectLSM` 开头那段"missing index is a failure"检查存在的原因——它把"索引不存在"提升为写失败，让调用方有机会在建好索引后重来，而不是静默跳过。

### 从 docID 的视角重看这九步

如果把观察点从 UUID 挪到 docID，这张表讲的是另一个故事：counter 从 0 到 1（第 4 步）代表"分片里第一次有对象获得内部身份"；第 5 步把这个 1 同时写进值头偏移 1 和二级键；第 7 步让向量索引的节点 1 与倒排 postings 里的 1 都指向同一个对象；第 9 步 counter 涨到 2，节点 1 被墓碑、节点 2 顶上，但二级键仍只有 docID=2 指向那条主键为 `9f8b…` 的记录。counter 单调不回头，所以旧 docID=1 永远不会被下一个新对象复用，向量索引里的墓碑不会误伤后来的对象——这是"编号只增不减"换来的安全性，也是 `docIDPruneWatermark` 能够划出清理界限的前提。

## 关键取舍

### 取舍一：UUID 当主键、docID 当二级键，而不是反过来

按 UUID 读对象是最高频操作（GET by id、引用解析的 MultiGet 都走它），让它一次 `bucket.Get` 命中省掉一层映射查询。代价是所有内部结构（向量图、倒排位图、扫描指针）都得用 docID，于是必须维护"值里的 docID 字段 + 二级键"两处一致。源码没有额外校验这两处相等，等于把一致性交给了 `upsertObjectDataLSM` 这一个写入口。

### 取舍二：定长 42 字节头 + 前缀长度段

定长头让 `DocIDFromBinary` 和 `PatchDocID` 能在 O(1) 内读写 docID，支撑 raw-propagation 路径不重新序列化；后面的"4 字节长度 + 内容"让新增的目标向量段、多向量段可以向后兼容地追加。代价是头部字段顺序成为跨版本协议，任何改动都要同时改 `marshallerV1HeaderLen` 与 `marshallerV1UpdateTimeOffset` 并做迁移。

### 取舍三：更新时保留 docID 以跳过向量重建

向量索引更新是写路径里最贵的一步（HNSW 要贪心搜索、选邻居、可能压缩）。用 `docIDPreserved` 把"属性变了但向量没变"的情况识别和隔离出来，能省掉这一步。代价是 `objectInsertStatus` 从布尔变成五字段状态机，`determineInsertStatus` 里多了时间戳推进与地理索引两条特例，读代码时必须逐条排除才能确定自己是哪一档。

### 取舍四：锁池而不是每 UUID 一把锁

`docIdLock` 是固定大小的 `sync.Mutex` 数组，按 UUID 取模选槽。内存恒定、分配零成本，代价是哈希冲突时无关对象互相阻塞；锁序文档（`backupLock > asyncReplicationRWMux > docIdLock`）也随池化变得必须遵守，否则跨槽操作容易死锁。

### 取舍五：docID 单调不复用

计数器只增不减，避免删除后新对象复用旧 docID 时向量索引里的旧墓碑"误杀"新节点。代价是长期运行的分片 docID 会一直涨，位图与偏移量表随之变大，所以才需要 `docIDPruneWatermark` 这条界限来做清理判断。

## 边界与常见误解

**误解一：以为有一张 `UUID → docID` 的独立映射桶。** 没有。UUID 是 `objects` 桶主键，docID 是值里的固定字段兼二级键（`ObjectsBucketLSMDocIDSecondaryIndex = 0`）。按 UUID 读直接主键命中，根本不经过 docID；只有从向量/倒排侧拿 docID 回来时才用 `SecondaryViewLookup`。

**误解二：以为 `DocID` 是对象的稳定身份。** 它是分片内的临时序号。属性更新保留它，向量更新会换号（`docIDChanged`），删除不回收它。跨分片、跨备份、跨节点唯一的是 UUID。

**误解三：以为 docID 等于对象数。** 它等于"累计分配次数"。删除不减、更新换号会加、重试可能额外消耗，`counter.Get()` 在分片初始化时记成 `docIDPruneWatermark` 就是这个语义。

**误解四：以为"更新对象"一定会重建向量索引。** 只有 `docIDChanged` 或首次写入才重建；`docIDPreserved` 分支明确跳过向量索引；`skipUpsert` 分支连对象桶都不写。

**误解五：以为对象里只有一条向量。** `Object` 同时有 `Vector`（legacy 单向量）、`Vectors`（命名向量 map）、`MultiVectors`（多向量 map）三组字段，`putOne` 按三组分别调用不同的更新函数，写前也分别做不同的校验。

**误解六：以为 `FromBinaryDisk` 会把对象原样返回。** 它按落盘字节解出完整属性；批量路径用 `FromBinaryDiskWithProps` 时会按当前 schema 抽取，已删属性被丢弃。所以"同一个对象的字段集"取决于读路径。

**误解七：以为写失败后重试一定补得上。** `putObjectLSM` 成功但 `updateVectorIndex` 失败时，重试会因为 `skipUpsert` 直接返回，向量节点永久缺失。源码把"索引不存在"设为写失败就是为了减少这种半状态，但没有做成事务。

**误解八：以为 42 字节头里的 docID 是最后写入的。** 布局是 `version(1) + docID(8) + kind(1) + uuid(16) + createTime(8) + updateTime(8)`，docID 在偏移 1，updateTime 在偏移 34（`marshallerV1UpdateTimeOffset`）。`PatchDocID` 改的正是偏移 1 那 8 字节。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `entities/storobj/storage_object.go` | `Object` | 对象载体：类名/属性、三组向量、`DocID` |
| `entities/storobj/storage_object.go` | `MarshalBinaryDisk` | 序列化成 42 字节头 + 前缀长度段的落盘字节 |
| `entities/storobj/storage_object.go` | `DocIDFromBinary` / `PatchDocID` | 定长头带来的 O(1) docID 读写 |
| `adapters/repos/db/shard_write_put.go` | `putOne` | 写对象主流水线：拒 dropped 向量 → 落桶 → 建索引 → 刷 WAL |
| `adapters/repos/db/shard_write_put.go` | `determineInsertStatus` | 新分配 / skip / 保留 / 换号 四档判定 |
| `adapters/repos/db/shard_write_put.go` | `upsertObjectDataLSM` | UUID 主键 + docID 二级键的同一次 Put |
| `adapters/repos/db/shard_read.go` | `ObjectByID` / `MultiObjectByID` | 按 UUID 主键一次定位，批量按 schema 抽属性 |
| `adapters/repos/db/shard.go` | `docIdLock` / `uuidToIdLockPoolId` | 按 UUID 取模的锁池与锁序 |
| `adapters/repos/db/indexcounter/counter.go` | `Counter.GetAndInc` | 分片内单调 docID 分配与持久化 |
| `adapters/repos/db/helpers/helpers.go` | `ObjectsBucketLSM` | 对象桶名与 docID 二级键编号 |

## 参考

- [Weaviate 源码仓库：storobj 包](https://github.com/weaviate/weaviate/tree/main/entities/storobj)：`Object` 结构、`MarshalBinaryDisk` 的头部布局与 `PatchDocID` 的原始传播路径。
- [Weaviate 源码仓库：db 适配层](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db)：`putOne` / `putObjectLSM` 的写入顺序与 `docIDPruneWatermark` 的定义。
- [Weaviate 文档：Architecture - Shards](https://docs.weaviate.io/weaviate/architecture/architecture)：分片、对象存储与向量索引的关系说明。

## 与主核 / AI 的关系

主核同样要处理"外部稳定身份 vs 内部紧凑编号"的双重表示，差别在透明程度：主核把映射放进可查询的目录与索引元数据，Weaviate 把 docID 藏在对象二进制头和二级键里，只有读源码或跑扫描工具才能看到。五条工程启示：

1. **稳定身份与紧凑身份必须分清职责。** UUID 对外、docID 对内，各自的唯一性作用域不同。让一个编号同时承担两种职责，会在跨分片对账时立刻出问题。

2. **"映射"不一定是一张表。** 把内部编号同时写进值头和二级键，省掉一份状态，但要求所有写入都走同一个函数。给 agent 设计存储时，若采用这种隐式映射，必须把写入口收窄到一处。

3. **定长头是可优化性的前提。** `PatchDocID` 能存在，是因为 docID 在固定偏移且头长已知。设计序列化格式时，把"会被频繁原地修改的字段"放在定长区，能把一次全量重写降成一次 8 字节写。

4. **状态机比布尔更能表达更新语义。** `objectInsertStatus` 的五字段让"属性变了但向量没变"成为可识别的一档，省掉最贵的索引重建。凡是"跳过某一步"能带来数量级收益的地方，都值得把判定显式建模。

5. **非事务的多处写入要有明确的失败语义。** 对象桶、倒排、向量索引不在同一事务里，`skipUpsert` 会让重试漏掉补索引。给 agent 写这类流水线时，要么把补偿逻辑做成可重入，要么在每一步写入前就把"下一步还能不能做"检查完。
