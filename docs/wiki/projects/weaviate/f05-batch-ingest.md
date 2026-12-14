---
project: weaviate
feature: batch-ingest
title: 批量导入：AddObjects 与 AddBatchReferences 的两级分组与逐条错误
page_type: feature
schema_version: 2
refs:
  - path: usecases/objects/batch_add.go
    symbols: [AddObjects, addObjects, validateAndGetVector, unanimousLimitExceeded]
  - path: usecases/objects/batch_types.go
    symbols: [BatchObject, BatchObjects, BatchReference, BatchReferences]
  - path: adapters/repos/db/batch.go
    symbols: [BatchPutObjects, AddBatchReferences, batchQueue, estimateBatchMemory]
  - path: adapters/repos/db/index.go
    symbols: [putObjectBatch, AddReferencesBatch, duplicateErr]
  - path: adapters/repos/db/shard_write_batch_objects.go
    symbols: [PutObjectBatch, putBatch, objectsBatcher, storeSingleBatchInLSM, flushWALs, findDuplicatesInBatchObjects]
  - path: usecases/objects/batch_references_add.go
    symbols: [validateReferencesConcurrently, autodetectToClass, validateReference, referencesChanToSlice]
---

# 批量导入：AddObjects 与 AddBatchReferences 的两级分组与逐条错误

## 先讲个场景

你要把一百万条商品数据灌进 Weaviate。如果按单条对象一个 HTTP 请求写，客户端要发一百万次往返，每次都要走一遍鉴权、schema 查询、属性分析、倒排写入与 WAL 刷盘，光网络往返就能吃掉整个下午。批量接口的做法是：客户端把几百到几千条对象塞进一次请求，服务端把这批数据拆开、合并、分组，再并发地打到各个分片上。

但批量带来的不只是"少发几次请求"。真正决定性能的是**分组的层级**：数据库层先按 class 把对象归堆，因为每个 class 对应一个 `Index`；索引层再按目标分片把对象归堆，因为同一个 shard 可以一次拿到整组对象做批量落桶；最后 shard 内部把写对象存储、写向量索引、刷 WAL 拆成几个阶段，用后台 worker 消化。一次批量请求在服务端要过三道分组，每一道都把"逐条独立处理"变成"一组一起处理"。

这里有一个必须先纠正的直觉：批量**不是全有全无的事务**。清单里"一条非法时整批被拒"的说法在源码里不成立。`validateAndGetVector` 会给出错的那一条打上 `Err` 然后继续处理下一条，后面 `BatchPutObjects` 只跳过带 `Err` 的项，其余照常落盘；返回给客户端的 `BatchObjects` 与原请求逐位对齐，每条自带错误。真正的"整批拒绝"只发生在顶层错误上——比如 schema 版本等不到、内存压力过大、或者所有条目都命中同一个配额上限时 `unanimousLimitExceeded` 才把错误提升成顶层错误。这一页把这条链路完整拆开：从 usecases 层的校验与向量化，到 DB 层的按 class 分组，再到 Index 层的按 shard 并发，最后到 shard 内部的批量落桶与错误回写。

## 一句话职责

批量导入把一次请求里的成批对象或成批引用拆成逐条结果槽，先并发校验与批量向量化，再在 DB 层按 class、Index 层按 shard 两次分组下发，最后由 shard 的 `objectsBatcher` 分阶段写入；每条的成功或失败写回它原来的位置，只有全体一致失败才升级成顶层错误。

## 机制是什么

### 两级分组：先按 class，再按 shard

`DB.BatchPutObjects` 第一件事是建两个 map：`objectByClass map[string]batchQueue` 和 `indexByClass map[string]*Index`。它遍历已经校验过的 `BatchObjects`，把 `Err == nil` 的对象按 `item.Object.Class` 分组，`batchQueue` 里同时存对象列表和它们在原批次里的 `originalIndex`。这个 `originalIndex` 是整条链路的导航线：无论后面怎么分组、并发、乱序完成，错误都要靠它写回原位置。

分组完成后才去拿索引。代码把 `db.indexLock.RLock()` 包在一个立即执行的匿名函数里，只为遍历 `db.indices` 的那几行持锁，取到 `index` 后立刻升级成每个索引自己的 `dropIndex.RLock()`，然后释放全局锁。这个锁序让"按 class 找索引"和"删索引"不互相阻塞太久。如果某个 class 的索引在遍历期间被删了，就给这一组所有 `originalIndex` 打上同一个错误并继续处理其他组。

`Index.putObjectBatch` 接手后做第二级分组：对每个对象调 `i.shardResolver.ResolveShard(ctx, obj)` 得到目标 shard，再把对象放进 `byShard map[string]objsAndPos`。注意这一层的分组键是 `target.Shard` 而不是 class——一个 class 的数据可能散在多个 shard 上。分组完，每个 shard 起一个 `enterrors.GoWrapper(f, i.logger)` 协程，主协程 `wg.Wait()` 等全部完成。批量加速的第二段就在这里：N 个 shard 并发写，而不是串行遍历。

### 逐条错误槽：为什么失败的对象不删掉

`BatchObject` 有四个字段：`OriginalIndex`、`Err`、`Object`、`UUID`。源码注释写得很清楚——消费方拿到 batch object 时**必须先检查 `Err`**，而错误可能来自任何一层（校验、鉴权、向量化、落桶）。出错的条目**不从切片里移除**，因为响应必须与请求在顺序和内容上一一对应。

这个设计有两层后果。第一，下游必须自己跳过错误项：`BatchPutObjects` 和 `validateAndGetVector` 都有 `if item.Err != nil { continue }`。第二，返回值与请求等长，所以调用方可以用下标直接对回包——代价是错误条目仍占一个槽、仍持有对象引用，直到响应序列化完毕才释放。

引用走的是平行的另一条链：`BatchReference` 带 `From`、`To`、`Tenant`、`OriginalIndex`、`Err`，还有一个 `UpdateTime`。`AddReferencesBatch` 在入口给每个引用补一个统一的 `nowMs`（只有当 `UpdateTime == 0` 时），源码注释解释得很直白：每个副本各调一次 `time.Now()` 会产生分歧，进而触发异步复制的无关修复；统一盖时间戳让所有副本写同一个 `LastUpdateTime`。转发来的批次已经带值时保留不动。

### 批量向量化：按 class 合并一次调用

`validateAndGetVector` 校验完每条后，把通过的对象再按 class 装进 `objectsPerClass`，同时用 `originalIndexPerClass` 记住它们原来的位置。然后对每个 class 调一次 `b.modulesProvider.BatchUpdateVector(...)`，把整组对象一起向量化。这是批量比逐条快的第三段：向量化模块通常是外部模型调用，一次带一批文本比一条一次省掉大量请求开销。

如果 `BatchUpdateVector` 整体返回错误，这个函数把错误复制给该 class 下的每一个对象；如果只是部分条目出错，`errorsPerObj` 里的错误逐条写回对应 `originalIndex`。向量化之后还会调 `schema.HashBlobHashProperties` 把 `BlobHash` 属性从原始 base64 转成哈希。换句话说，"校验通过"和"可以落桶"之间还隔着一次整组向量化，这一层的失败模式是整组或逐条两种都有。

### 与逐条写共用的 shard 内部阶段

走到 shard 层后，批量写与单条写最终共用同一套存储原语。`Shard.PutObjectBatch` 先做两道整批级检查：`s.isReadOnly()` 和 `s.index.usageLimits.CheckObjects(...)`。注意第二道检查在 `fromReplicaRepair` 或 `fromChangeLogReplay` 上下文里会被跳过——这两种写是在复制集群已经接受的对象，不该再被目标节点的配额挡住。

之后的 `putBatch` 按 `s.index.AsyncIndexingEnabled` 分两条路：同步路径让 `objectsBatcher.Objects` 跑完并用 `batcher.wg.Wait()` 等到所有对象进完向量索引；异步路径的 `putBatchAsync` 只依次调用 `init`、`storeInObjectStore`、`markDeletedInVectorStorage`、`storeAdditionalStorageWithAsyncQueue`、`flushWALs`，不等待向量索引 worker 消化完——向量索引有自己的队列在后台推进。两条路径的差别不在"写不写向量"，而在"这次请求等不等向量写完"。

### objectInsertStatus：落桶结果的三种形态

`putObjectLSM` 返回的 `objectInsertStatus` 是批量写能正确更新向量索引的关键。它至少区分三种情形：全新对象（没有老 docID）、同 UUID 的更新但 docID 被保留（`docIDPreserved`）、以及更新导致 docID 改变（`docIDChanged` 且带 `oldDocID`）。第一种要为对象分配新的内部 docID 并写对象桶；第二种说明向量没变，后续 `storeAdditionalStorageWithAsyncQueue` 会直接跳过它，避免重复建图；第三种则要求先从所有向量队列删掉旧 docID，再把新 docID 与向量插进去。这个状态按 UUID 存进 `objectsBatcher.statuses`，所以后续几个阶段不必重新查对象桶——批量把"一次查找、多次复用"的好处从对象桶延伸到了整个写路径。落桶时 `determineInsertStatus` 会先查老对象的向量是否变化，向量一致才可能走 `docIDPreserved`；一旦向量变了，`docIDChanged` 为真，老 docID 就成为必须清理的幽灵条目。

### 错误的两套索引方式

`objectsBatcher` 里 `statuses` 按 UUID 索引、`errs` 按位置索引，这不是随意选择。status 描述的是"这个对象现在处于什么状态"，同一个 UUID 在批次里出现多次时只有最后生效的那次需要保留状态，用 UUID 做键天然覆盖旧值；而错误要逐槽返回给客户端，必须按下标。两套索引并存带来一个后果：写对象存储阶段用 `setErrorAtIndex` 按下标写错，而 `markDeletedInVectorStorage` 阶段用 `statuses[object.ID()]` 按 UUID 查状态。同一个 UUID 的重复条目共享同一份状态，却各有各的错误槽——这正是"最后一个生效、前几个也返回成功"能成立的结构原因。也正因为如此，客户端不能从"槽里没有错误"推出"这个对象被独立写了一次"——它只说明这个 UUID 最终在库里存在。

<figure class="wiki-viz" data-viz="weaviate-batch-ingest-seq" data-kind="sequence-diagram" data-title="一次批量对象请求从 usecases 校验到各 shard 并发落桶的往返时序"></figure>

### 它不解决什么

**不是事务。** 没有跨条目的原子提交，也没有批次级的回滚。一条失败只影响它自己那个槽，其余条目照常写入。`validateAndGetVector` 里 `autoSchema` 失败、UUID 解析失败、class 不在 schema 里、`validator.Object` 失败，都是逐条设 `Err` 后继续。

**不保证顺序。** DB 层按 class 分组用 map 遍历，Index 层按 shard 分组也用 map 遍历并起协程。同一个 class 内不同对象的写入先后是不确定的，只有响应槽位顺序被 `originalIndex` 固定住。

**不去重。** 对象批次的去重发生在 `objectsBatcher.init` 里的 `findDuplicatesInBatchObjects`：它数每个 UUID 出现几次，保留最后一次，前面的下标放进 `duplicates` map 被 `storeObjectOfBatchInLSM` 直接跳过。这个"保留最后一个"的策略与响应槽位无关——被跳过的那些条目仍然返回成功，因为最后一个会替它们落盘。这是批量语义里一处容易被忽略的"部分写入"。

**不跳过 schema 等待。** `addObjects` 先算 `maxSchemaVersion`，在 auto-schema 锁外调一次 `schemaManager.WaitForUpdate`；`BatchPutObjects` 里还有一次 `db.schemaReader.WaitForUpdate`。等待失败是整批级的 `return nil, err`，与逐条错误完全不同。

### 上下游是谁

上游是 REST 的 batch 端点与 gRPC 的 batch 服务；它们把请求体里的对象数组交给 `AddObjects`，或把引用数组交给 `AddReferences`。usecases 层还负责命名空间解析（`resolveNS`）、鉴权（`Authorize` 与 `AuthorizeAndRequireActiveNamespace`，按 class 与 shard 数据范围）、自动建租户（`autoTenants`）和租户激活（`EnsureTenantActiveForWrite`）——这些操作失败都是整批级错误，因为它们是"整批能不能做"的前提。

下游是 `Index.putObjectBatch` 与 `Index.AddReferencesBatch`，再到 `Shard.PutObjectBatch` / `Shard.AddReferencesBatch`。引用批次的 shard 分组用 `i.shardResolver.ResolveShardByObjectID(ctx, ref.From.TargetID, ref.Tenant)`，按源对象 ID 定位；有副本时走 `i.replicator.AddReferences`，否则本地走 `shard.AddReferencesBatch`、远端走 `i.remote.BatchAddReferences`。

## 数据结构长什么样

### BatchObject 与 BatchReference 的槽位契约

| 字段 | 类型 | 作用 |
|---|---|---|
| `BatchObject.OriginalIndex` | `int` | 原请求下标，错误回写的唯一凭据 |
| `BatchObject.Err` | `error` | 任一层产生的错误；非空表示这一条没写 |
| `BatchObject.Object` | `*models.Object` | 对象体，即使失败也保留在响应里 |
| `BatchObject.UUID` | `strfmt.UUID` | 主键；空 class 的对象也有 UUID |
| `BatchReference.From` | `*crossref.RefSource` | 源对象定位（class / property / targetID / peer） |
| `To` 字段（`*crossref.Ref`） | `*crossref.Ref` | 目标 beacon |
| `BatchReference.UpdateTime` | `int64` | 协调器盖的统一时间戳，零表示未设置 |

`BatchObjects` 与 `BatchReferences` 都是切片类型，注释明确说明"顺序与原请求一致"。这两个类型还各自带有 `.Response()` 方法用来转成对外响应体。把错误与数据绑在同一个槽里，是为了让客户端在部分成功时仍能逐条知道结果——这与"返回一个整体错误"的模型完全不同。

### batchQueue：按 class 聚合的中间容器

```go
type batchQueue struct {
    objects       []*storobj.Object
    originalIndex []int
}
```

两个切片严格平行：`objects[j]` 的下标 j 对应 `originalIndex[j]`。`DB.BatchPutObjects` 把 `models.Object` 转成 `storobj.Object`（内部存储形态）时就同时记下 `item.OriginalIndex`，此后 class 分组、shard 分组、并发写都带着这份映射。`Index.putObjectBatch` 里的 `objsAndPos` 是同一套结构的另一个实例，只是分组键换成了 shard。

### objectsBatcher：shard 内部的阶段状态

`objectsBatcher` 持有 `objects`、`statuses map[strfmt.UUID]objectInsertStatus`、`errs []error`、`duplicates map[int]struct{}` 与一个 `sync.WaitGroup`。`statuses` 是按 UUID 索引的，因为同一个 UUID 的插入状态（老 docID、新 docID、docID 是否变化）要在后续阶段被反复查；`errs` 是按位置索引的，因为响应要逐条返回。两套索引并存是这个类型最容易看错的地方。

### 引用批次的字段布局

引用批次的对象形状与对象批次平行，但字段换了含义。从 `crossref.RefSource` 里能读到源 class、属性名、目标 ID 与 peer 名，`validateReference` 明确要求源必须指向本地 peer；`crossref.Ref` 则是目标 beacon，网络引用会被拒绝。`Tenant` 字段决定引用落在哪个租户的分片上，`UpdateTime` 由协调器在 `AddReferencesBatch` 入口统一盖一个毫秒时间戳，零值表示"尚未设置，下游可以按 `time.Now()` 回退"。把时间戳放进槽里而不是让每个副本自己取当前时间，是为了避免副本分歧触发异步复制的无关修复——这是引用批量里一处细小的但很关键的一致性设计。

### 错误如何升级成顶层错误

`unanimousLimitExceeded` 只在**每一条** `BatchObject.Err` 都是同一个配额错误（`Limit` 与 `Value` 都相同）时才返回一个 `*usagelimits.LimitExceededError`。源码注释说得很清楚：这样做的目的是让 REST/gRPC handler 能把它映射成 429 / `RESOURCE_EXHAUSTED`。只要有一条不是这个错误（比如它是成功，或者别的校验错误），就返回 `nil`，逐条结果照常给客户端。这条规则把一个"批次级语义"压缩成了一个很窄的特例，避免把部分成功误报成整体限流。

<figure class="wiki-viz" data-viz="weaviate-batch-ingest-groups" data-kind="collection-state" data-title="批次内对象先按 class 再按 shard 聚成两组，originalIndex 始终随行"></figure>

## 怎么实现的

### 第一步：AddObjects 先做命名空间解析与整批鉴权

`AddObjects` 在 ctx 上挂 `classcache.ContextWithClassCache(ctx)`，然后遍历对象：空 `Class` 的对象跳过解析（交给后面逐条报 `ErrEmptyClass`），非空对象调 `resolveNS` 解析命名空间并写回 `obj.Class`，同时把 `obj.Tenant` 记进 `classesShards[obj.Class]`。

接下来按 `slices.Sorted(maps.Keys(classesShards))` 排序后遍历——源码注释写明排序是为了"每次运行返回同一个错误"。每个 class 调 `GetCachedClassNoAuth` 拿 `versioned.Class`，再分别用 `UPDATE` 和 `CREATE` 权限调 `Authorize` 与 `AuthorizeAndRequireActiveNamespace`。任何一项失败都 `return nil, err`，整批失败。最后才把已解析的类信息作为 `knownClasses` 传给 `addObjects`。gRPC 路径有 `AddObjectsGRPCAfterAuth`，它跳过这一步的鉴权（gRPC 有自己的检查），直接进 `addObjects`。

### 第二步：addObjects 等待 schema、校验并批量向量化

`addObjects` 先做指标记账（`BatchInc` / `BatchOp`），空批次直接返回 `errEmptyObjects`。然后从 `fetchedClasses` 里取最大版本，调一次 `WaitForUpdate`——注释解释为什么只等一次：如果放到 auto-schema 锁里等，schema 落后的节点会对每个对象重等一次，最终拖垮整批。

`validateAndGetVector` 是逐条处理的核心。它为每条对象先写 `OriginalIndex` 和 `Object`，再依次处理：空 class → `ErrEmptyClass`；`autoSchema` 失败 → 记错误；空 ID → 生成 UUID，非空 ID → `uuid.Parse`；属性为 nil → 置空 map；时间戳统一盖 `now`；class 不在 schema → 记错误；`validator.Object` 失败 → 记错误。所有失败都只是 `continue`，不中断循环。通过校验的对象才进入 `objectsPerClass`。

随后按 class 调 `BatchUpdateVector`；整组错误复制给整组，逐条错误写回对应槽。至此 `BatchObjects` 已经带着每条的最终结果（成功为 `Err == nil`，失败为具体错误），交给 DB 层。

### 第三步：自动租户与租户激活

校验完之后，`addObjects` 再调 `autoSchemaManager.autoTenants` 处理自动建租户，返回新的 schema 版本与租户数。然后为那些 `Tenant` 非空且该条没有错误的对象建 `classTenants`，排序、去重（`slices.Compact`）后调 `EnsureTenantActiveForWrite`。注释特别指出："失败条目被跳过，因为 `BatchPutObjects` 本来就不会写它。"最终 `maxSchemaVersion` 汇总了来自 schema、租户创建、租户激活三处的版本号，一起传给 DB 层。

### 第四步：DB 层按 class 分组并发拿索引

`DB.BatchPutObjects` 先按上一节所述建 `objectByClass`。如果异步索引关闭，还会用 `estimateBatchMemory` 估算整批内存并调 `db.memMonitor.CheckAlloc`，内存不足就是整批错误；异步索引开启时这段检查被跳过，因为 HNSW 的分配检查会在队列 worker 插入时做。

分组后 `WaitForUpdate(ctx, schemaVersion)` 等 schema 追上，再用 `indexLock.RLock()` 的短临界区把每个 class 映射到 `Index`，同时升级为每个索引的 `dropIndex.RLock()`。用 `defer` 保证 panic 时也能释放剩余的读锁。找不到索引时，给该组所有条目写同一个错误（同时检查 `originalIndex` 是否越界，防止日志里打出无意义的下标）。

然后遍历 `indexByClass`，每个 class 调一次 `index.putObjectBatch`。错误按 `queue.originalIndex[i]` 写回原槽；同一个 `index` 处理完就从 map 置 nil，让 defer 跳过它的锁释放——因为循环体里已经手动 `RUnlock` 了。这个"先置 nil 再解锁"的小技巧避免了双重释放。

### 第五步：Index 层按 shard 分组并起协程

`Index.putObjectBatch` 先处理两个前置条件：`replProps == nil` 时用 `defaultConsistency()`；`schemaVersion > 0` 时再等一次 schema，失败则 `duplicateErr` 把同一个错误复制给整组对象——这是少数真正的整批失败之一。

然后按 `ResolveShard` 分组，每个 shard 起一个协程。协程里先 `recover()`：如果发生 panic，给该组所有位置写一个"an unexpected error occurred"错误，并上报 sentry、打印堆栈——这是对"批量中一条把整个协程打崩"的兜底，保证其他 shard 协程不受影响。租户名取组内第一个对象的（源码注释论证了同组必定同租户）。有副本走 `i.replicator.PutObjects`，否则走 `withShardOrRemote`：本地调 `shard.PutObjectBatch`，远端调 `i.remote.BatchPutObjects`，两条路都拿 `errs []error`，再按 `group.pos` 写回。整个函数用 `wg.Wait()` 收尾。

引用批次 `AddReferencesBatch` 结构几乎相同，差别是分组前先统一盖 `UpdateTime`，分组用 `ResolveShardByObjectID`，有副本走 `i.replicator.AddReferences`，本地走 `shard.AddReferencesBatch`。它没有 `recover` 兜底，也没有等待向量索引的步骤。

### 第六步：shard 内部先做整批拒绝检查

`Shard.PutObjectBatch` 的两道检查都是整批级的：`isReadOnly()` 失败或 `usageLimits.CheckObjects` 失败都用 `duplicateErr(err, len(objects))` 给每条写同一个错误。源码注释强调 `duplicateErr` 这种"一个错误复制到整组"的模式只在整批拒绝时用——写复制与 changelog 回放路径跳过配额检查，因为它们是集群内部已经接受的数据。

`putBatch` 的同步路径创建 `objectsBatcher`，调 `Objects` 后 `wg.Wait()`。异步路径的 `putBatchAsync` 把五个阶段显式拆开调用，不等待向量 worker。两条路径共用的 `objectsBatcher` 是 shard 层批量的真正执行者。

### 第七步：objectsBatcher 的五阶段流水线

`init` 填好状态表、错误表和重复表。`storeInObjectStore` 调 `storeSingleBatchInLSM`：先用 `ctx.Err()` 判断上下文是否还活着，死了就给所有条目写 "begin batch" 错误；然后用 `enterrors.NewErrorGroupWrapper` 以 `_NUMCPU` 为并发上限，对每个对象起一个任务调 `storeObjectOfBatchInLSM`，用互斥锁写回错误。类信息只 `getClass()` 一次并复用——注释说明 `getClass()` 每次调用都会克隆，所以不能在循环里反复取。

`storeObjectOfBatchInLSM` 先跳过重复项，再用 `rejectDroppedObjectVectors` 拒绝被丢弃的向量，解析 UUID 并转成 16 字节，调 `s.putObjectLSM` 真正落桶，最后把返回的 `objectInsertStatus` 按 UUID 存进 `statuses`。

`markDeletedInVectorStorage` 扫状态表，找出 `docIDChanged` 的条目（更新导致旧 docID 失效），收集 `oldDocID` 后对每个向量队列与 geo 队列调 `Delete`。`storeAdditionalStorageWithWorkers`（同步）或 `storeAdditionalStorageWithAsyncQueue`（异步）把新 docID 与向量交给向量索引队列；后者还会处理 geo 索引、跳过 `docIDPreserved` 的条目、按 target vector 归类后一次性 `queue.Insert(ctx, vectors...)`。最后 `flushWALs` 调 `Store().WriteWALs()`、逐个向量队列 `Flush()`、geo 队列 `Flush()`、属性长度 tracker `Flush()`，任意一个失败都给**所有**对象写同一个错误——这是批量里第三类真正的"整批失败"。

### 第八步：引用批次的并发校验与自动补类

`validateReferencesConcurrently` 给每条引用起一个协程调 `validateReference`，结果写进带缓冲 channel，主协程 `wg.Wait()` 后关闭 channel，再由 `referencesChanToSlice` 收成切片。校验内容：`crossref.ParseSource` 解析源且必须指向本地 peer；`crossref.Parse` 解析目标且不接受网络引用（"importing network references in batch is not possible"）；目标 ID 统一转小写。

`autodetectToClass` 为没写目标 class 的引用补类：按 `className + propName` 缓存查过的目标，从 schema 里 `GetPropertyByName`；多目标引用直接跳过（无法自动判定）。它先看 `ref.Err` 再看 `To` 字段（即 `BatchReference` 的 `To`），因为解析失败时目标为 nil，先解引用会 panic。这是源码注释专门标出来的 defensive 写法。

<figure class="wiki-viz" data-viz="weaviate-batch-ingest-fail" data-kind="flow-chart" data-title="单条校验失败只标记该槽并跳过落桶，整批失败只在 schema、内存与 WAL 三处发生"></figure>

## 一次操作里数据怎么变

一批三个对象、两个 class、A 类两个分片，走一遍完整流程，只看槽位、分组和错误三样东西。

| 步 | 动作 | 槽位状态 | 分组状态 |
|---|---|---|---|
| 0 | 请求到达 | 3 个槽，均无错 | 尚无 |
| 1 | `validateAndGetVector` | 第 2 条 UUID 非法 → 槽 1 记 `Err` | `objectsPerClass[A]` 收 2 条，`[B]` 收 0 条 |
| 2 | `BatchUpdateVector` | A 类两条都拿到向量 | 错误按 `originalIndexPerClass` 可回写 |
| 3 | DB 按 class 分组 | 槽 1 被跳过 | `objectByClass[A].objects = [槽0, 槽2]` |
| 4 | Index 按 shard 分组 | 映射继续随行 | shard1 收槽 0，shard2 收槽 2，各起协程 |
| 5 | shard 落桶 | 槽 0、槽 2 成功 | 槽 1 仍带错误 |
| 6 | 响应 | 3 个槽原序返回，第 2 条带错误 | 分组容器丢弃 |

第 1 步到第 3 步之间最容易误判：槽 1 已经被打上错误，但它的 `Object` 字段还在，响应里仍能看到这条对象的内容。`objectsBatcher.init` 里还有一道去重：如果槽 0 与槽 2 是同一个 UUID，槽 0 会被跳过，槽 2 的写入生效，但两个槽都返回成功——因为从调用方视角这批对象最终确实存在。这与"每条独立写一次"的语义不同，是批量特意采用的行为。

第 5 步还有一个隐藏分支：如果槽 0 是一次更新且 docID 变了，`markDeletedInVectorStorage` 会先从向量队列删掉旧 docID，再把新 docID 插入；如果这一步失败，错误写回槽 0，但对象已经落进 LSM 桶——批量路径在这里没有补偿事务，靠后续修复流程兜底。若槽 0 与槽 2 恰好是同一 UUID，`findDuplicatesInBatchObjects` 会跳过槽 0、只让槽 2 生效，两个槽却都返回成功——从调用方看这批对象最终存在，但从写入次数看并不是逐条各写一次。

再细看 `statuses` 与 `errs` 的分工，还会发现一处非对称：同一个 UUID 的重复条目共享同一份 `objectInsertStatus`（因为 map 键是 UUID），但各自有独立的错误槽（因为 `errs` 是按下标分配的切片）。所以"最后一个 UUID 生效"和"每个槽独立报告"这两件事能同时成立，却不意味着每个槽对应一次物理写入。把这三件事分开看，才不会把批量响应误解成"每条各写一次"的凭据。

响应的构造不是新的数据结构，而是把 `BatchObjects` 原地返回：前端拿到的数组下标与请求下标一一对应，第 2 条的 `err` 字段非空。这正是"逐条结果优于整体结果"的设计意图。

## 关键取舍

**按 class 分组 vs 按请求顺序写。** 分组打破了顺序，换来的是一次索引查找、一次批量向量化、一次 shard 并发下发。代价是同一批里后写同 UUID 的对象未必真的最后生效——`findDuplicatesInBatchObjects` 显式保留了最后一个，算是把顺序语义显式化到了一个局部。

**逐条错误 vs 事务。** 逐条错误让一批里坏数据不拖累好数据，也让响应能精确告诉客户端哪条失败。代价是没有原子性：写对象存储成功、写向量索引失败时，库里会留下一个只有对象没有向量的条目，需要靠修复流程补齐。

**错误复制 vs 错误定位。** `duplicateErr` 用于整批拒绝，一个错误复制给所有槽；`BatchPutObjects` 找不到索引时也这么做。这让调用方不用区分"整批没做成"和"逐条失败"两种模型，但代价是错误信息里没有"到底是哪条触发"的线索——因为整批失败本来就不是某一条触发的。

**同步等待 vs 异步队列。** `AsyncIndexingEnabled` 决定这次请求要不要等向量索引写完。等，则响应返回时数据完全可查；不等，则吞吐更高但有一段"对象已存、向量未建"的窗口。这是批量导入场景里最重要的一个配置旋钮。

## 边界与常见误解

**误解一：以为批量是全有全无的事务。** 源码里没有批次回滚。`validateAndGetVector` 给坏条目打 `Err` 后继续，`BatchPutObjects` 跳过它们，其余照常落桶。清单里"一条非法时整批被拒"的说法不符合源码，本页图也按逐条语义重画。

**误解二：以为存在名为 `BatchAdd` 的 Go 函数。** usecases 层的入口是 `AddObjects` 与 `AddReferences`，DB 层是 `BatchPutObjects` 与 `AddBatchReferences`，shard 层是 `PutObjectBatch` 与 `AddReferencesBatch`。`BatchAdd` 是接口层的概念名，不是这条调用链上的符号。

**误解三：以为响应只包含成功的条目。** `BatchObject` 注释明确说错误条目不删除，为的是保持顺序与内容对齐。消费方拿到槽后必须先查 `Err`，不能假设 `Object` 非空就可查。

**误解四：以为批次里的每个对象都会被写一次。** `findDuplicatesInBatchObjects` 会跳过重复 UUID 中除最后一个以外的所有条目。被跳过的槽不报错，因为最后一个会替它们落盘。

**误解五：以为引用批次和对象批次走完全相同的路径。** 引用批次没有 `objectsBatcher`，不写 LSM 对象桶，也不做自动 schema 与租户激活；它用 `ResolveShardByObjectID` 按源对象定位，并统一盖 `UpdateTime` 以避免副本间时间分歧。

**误解六：以为 `unanimousLimitExceeded` 会把任意配额错误升级成 429。** 只有当每一条都是同一个 `Limit` 与 `Value` 的限流错误时才升级；一条成功或一条别的错误都会让它返回 `nil`，走逐条结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `usecases/objects/batch_add.go` | `AddObjects` | 命名空间解析、整批鉴权入口 |
| `usecases/objects/batch_add.go` | `addObjects` | schema 等待、校验、租户激活与落库编排 |
| `usecases/objects/batch_add.go` | `validateAndGetVector` | 逐条校验与按 class 批量向量化 |
| `usecases/objects/batch_add.go` | `unanimousLimitExceeded` | 全体一致限流才升级为顶层错误 |
| `usecases/objects/batch_types.go` | `BatchObject` / `BatchReference` | 带 `OriginalIndex` 与 `Err` 的逐条结果槽 |
| `adapters/repos/db/batch.go` | `BatchPutObjects` | 按 class 分组、索引查找、错误回写 |
| `adapters/repos/db/batch.go` | `batchQueue` | 对象列表与原下标的平行数组 |
| `adapters/repos/db/index.go` | `putObjectBatch` | 按 shard 分组、协程并发、panic 兜底 |
| `adapters/repos/db/index.go` | `AddReferencesBatch` | 引用批次的平行分组下发 |
| `adapters/repos/db/shard_write_batch_objects.go` | `objectsBatcher` | shard 内部五阶段批量流水线 |
| `adapters/repos/db/shard_write_batch_objects.go` | `findDuplicatesInBatchObjects` | 同批 UUID 只保留最后一个 |
| `usecases/objects/batch_references_add.go` | `validateReferencesConcurrently` | 引用并发校验与结果收拢 |

## 参考

- [Weaviate 官方仓库](https://github.com/weaviate/weaviate)：`usecases/objects/` 与 `adapters/repos/db/` 下批量导入相关源码。
- [Weaviate 文档：批量导入](https://docs.weaviate.io/weaviate/manage-objects/import)：批量端点的使用方式与批处理参数说明。
- [Weaviate 文档：数据导入与批处理](https://docs.weaviate.io/weaviate/guides/batch-import)：客户端批处理配置与吞吐调优建议。

## 与主核 / AI 的关系

批量导入的核心不是"把多条 SQL 拼在一起"，而是**把一次请求拆成可并行的分组、同时保留逐条结果语义**。这对 AI 工程有三条直接启示。

其一，`originalIndex` 这类随行下标是并发结果归位的最小可靠机制。agent 批量调用外部工具时，若结果不带上原始下标，任何并发化都会让结果对不上请求；把下标当成数据的一部分传递，比事后按内容匹配可靠得多。

其二，错误槽与数据槽绑在一起、失败条目不出队，是"部分成功"最直观的表示方式。agent 的批量动作不该只有"全成/全败"两种结局，逐条 `Err` 让上层能决定重试哪几条、跳过哪几条。

其三，整批拒绝与逐条失败必须分开。`duplicateErr` 表达的"这件事根本没开始"与槽位里的"这一条没写成"是两种不同的故障语义，混在一起会让重试策略失效：前者该整批重试，后者只该重试失败槽。给 agent 设计批量工具时，这两层错误应当在类型上就可区分。
