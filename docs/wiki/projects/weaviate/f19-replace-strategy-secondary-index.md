---
project: weaviate
feature: replace-strategy-secondary-index
title: Replace 策略：对象按主键替换与二级索引的同步维护
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putOne, putObjectLSM, determineInsertStatus, objectInsertStatus, upsertObjectDataLSM, updateInvertedIndexLSM, compareObjsForInsertStatus, fetchObject, fromChangeLogReplay, localIsNewer, mayUpsertObjectHashTree]
  - path: adapters/repos/db/shard.go
    symbols: [docIdLock, uuidToIdLockPoolId]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Put, Get, getActiveMemtableForWrite]
  - path: adapters/repos/db/lsmkv/segment_serialization.go
    symbols: [segmentReplaceNode, KeyIndexAndWriteToWithBuf]
  - path: adapters/repos/db/helpers/helpers.go
    symbols: [ObjectsBucketLSMDocIDSecondaryIndex]
  - path: entities/lsmkv/errors.go
    symbols: [NotFound, Deleted]
---

# Replace 策略：对象按主键替换与二级索引的同步维护

## 先讲个场景

你已经知道对象最终会落进一个 LSMKV 桶。现在想改一条对象：把某篇文章的标题从「旧标题」改成「新标题」，其它属性与向量都不动。直觉上这是「按 UUID 更新一条记录」，但存储层并没有原地 UPDATE——它往 Replace 桶的 memtable 里再写一条同名键的新值，读的时候最新段那份盖住旧值，旧字节等合并才回收。这就是 Replace 策略：**同一个主键，新值覆盖旧值的可见性，旧版本留在磁盘上等合并**。

难点不在「写一条新值」，而在「一条对象不只是一个键」。它有一个内部 docID 供向量索引与倒排引用，有一组按属性建的倒排帖子列表，有二级索引把 docID 反查回对象，有哈希树叶供副本同步。改一次标题，如果只把对象桶里的值换掉、倒排里还留着「旧标题→docID」的帖子，全文搜索就会召回一个属性已经是新标题的对象——索引与真相脱节。所以一次替换必须把「对象桶 + 倒排索引 + 二级索引 + 哈希树 + WAL」一起推进，且要么都不做、要么做完整。

这一页从对象替换的入口讲起：docID 何时保留、何时重新分配，替换的每一步先后是什么，二级索引怎么增删，以及并发写同一 UUID 时源码到底用什么手段防冲突。

<figure class="wiki-viz" data-viz="weaviate-replace-update-steps" data-kind="step-machine" data-title="替换一个对象并刷新二级索引与倒排的推进过程"></figure>

## 一句话职责

`putObjectLSM` 在 `docIdLock` 按 UUID 分片的短锁内 `fetchObject` 取旧对象、用 `determineInsertStatus` 裁决 docID 是保留还是重新分配，然后 `upsertObjectDataLSM` 把新二进制以 UUID 为键、docID 为二级键写进 Replace 桶；`putOne` 随后按状态更新向量索引，`updateInvertedIndexLSM` 用新旧属性分析的差集删旧帖、加新帖并同步属性长度统计——「替换」不是一次写，而是一次由状态对象串起来的多索引同步事务。

## 机制是什么

### Replace 桶写的是「同键新值」，不是原地修改

`Bucket.Put(key, value, opts...)` 是 Replace 策略的写入口：它经 `getActiveMemtableForWrite` 拿活跃 memtable 并 `incWriterCount`，然后 `active.put(key, value, opts...)` 把键值插进内存表。它不检查旧值、不做比较交换——同键再写一次就是新版本。键是对象的 UUID（16 字节），值是 `storobj.MarshalBinaryDisk` 出来的完整对象二进制。读时 `Bucket.Get` 沿 memtable → 段组倒序找到最新版本（见 f17），旧值随合并被回收（见 f18）。

二级键在这里很关键：`upsertObjectDataLSM` 调 `bucket.Put(id, data, lsmkv.WithSecondaryKey(helpers.ObjectsBucketLSMDocIDSecondaryIndex, docIDBytes))`，把 8 字节小端 docID 作为二级索引一同写入。于是「按 docID 反查对象」不必扫全桶，走 `GetBySecondary` 就能定位——倒排帖子列表里存的是 docID，查回对象正是靠这条二级索引。

### 替换的状态裁决：三态 `objectInsertStatus`

`determineInsertStatus(prevObj, nextObj)` 返回一个状态对象，它决定后面所有步骤做不做、怎么做。三种结果：

1. `prevObj == nil` —— 首次插入，从 `counter.GetAndInc()` 领一个新 docID。
2. 对象内容未变（`skipUpsert=true`）—— 连对象桶都不写，直接返回；向量与倒排都不动。
3. 内容变了但向量没变（`docIDPreserved=true`）—— 保留旧 docID，对象与倒排刷新，但跳过耗时的向量索引重建。
4. 向量或 geo 属性也变了 —— 领新 docID、`docIDChanged=true`，向量索引与倒排都要按「删旧加新」处理。

`compareObjsForInsertStatus` 负责比较：geo 属性、单向量、命名向量、多向量任一不同就返回 `(false,false)`（必须换 docID）；只有 additional 属性或普通属性不同时返回 `(true,false)`（保留 docID）；全都一样才返回 `(false,true)`（跳过）。源码注释点明两条 issue：属性变了但向量没变时不该重建向量索引（#3948），对象完全没变时连对象桶都不该写（#3949）。有一个例外：即使内容判定为 `skip`，若 `nextObj.LastUpdateTimeUnix() > prevObj.LastUpdateTimeUnix()`，也要转成 `docIDPreserved` 路径，否则过期的更新时间会破坏基于时戳的副本协调与 read-repair。

### 并发同一 UUID：靠分片锁池，不靠乐观重试

这一点必须按源码说清楚。`putObjectLSM` 在写前拿 `lock := &s.docIdLock[s.uuidToIdLockPoolId(idBytes)]`，在 `asyncReplicationRWMux.RLock()` 内 `lock.Lock()`，把「取旧对象 → 裁决状态 → 写对象桶 → 追加变更日志 → 更新哈希树」整段包住，`defer lock.Unlock()`。`docIdLock` 是按 UUID 哈希分片的锁池，锁粒度是「单个 UUID」而不是整桶：不同对象的写入并行，同一对象的写入串行。

源码里**没有**「比较版本号失败就重试整条替换」的乐观并发循环。检索 `shard_write_put.go` 只有一处出现 retry 字样——注释「an object stored without its index is skipped as unchanged on the retry and never indexed」，讲的是变更日志重放场景（`fromChangeLogReplay` 下 `localIsNewer` 判断本地更新则 `skipUpsert`），不是 CAS 冲突重试。所以本节配套图讲的是「加锁 → 裁决三态 → 短路/写入」的分叉，而不是凭空画一条乐观重试链。这是写这页时回源码核对后纠正的选题措辞。

### 二级索引维护：删旧帖、加新帖、改统计

`updateInvertedIndexLSM(object, status, prevObject)` 是替换的索引侧主体。它先 `AnalyzeObject(object)` 得到新属性帖子，再 `AnalyzeObject(prevObject)` 得到旧属性帖子（若有旧对象）。接着按状态决定：`docIDChanged || docIDPreserved` 时 `subtractPropLengths(prevProps)` 把旧的属性长度从长度统计里扣掉，`docIDChanged` 时 `bitmapFactory.RemoveIds(oldDocID)` 把旧 docID 从位图工厂移除——注释解释这是为了修 NotEquals 过滤的幽灵命中（NotEquals 是用 Equals 取反实现的，旧 docID 若还在位图里，即使倒排已删也会被当成命中）。

然后算差集：`docIDPreserved` 时用 `inverted.DeltaSkipSearchable(prevProps, props, ...)` 与 `DeltaNil` 只取变化的可搜索属性，否则用 `DedupItems` 取全量；`deleteFromInvertedIndicesLSM(propsToDel, ..., oldDocID, st)` 删旧帖、`deleteNestedInvertedIndicesLSM` 删嵌套帖、`extendInvertedIndicesLSM(propsToAdd, ..., docID, st)` 加新帖、`extendNestedInvertedIndicesLSM` 加嵌套帖。若开了 `TrackVectorDimensions`，还要 `removeDimensionsLSM`/`extendDimensionTrackerLSM` 维护维度跟踪帖子。最后 `SetPropertyLengths(props)` 把新长度写回——BM25 的长度归一依赖它（见 f08）。

### 哈希树与变更日志：替换对外可同步

对象桶写入后，`AppendChangeLogPut(idBytes, lastUpdateTime, objBinary)` 追加一条变更日志（供副本 catch-up 与迁移），`mayUpsertObjectHashTree` 更新哈希树叶。`upsertObjectHashTree` 用 `uuidBytes[:8]` 经 `hashtreeLeafForHeight` 算叶子：先若有 `oldUpdateTime` 就把旧 `(uuid, oldTime)` 摘要聚合进去做「擦除」，再聚合新 `(uuid, newTime)`，并按需折叠进 checkpoint。注意注释强调「先更新 live tree，checkpoint 折叠出错也不会留下撕开的叶子」。这一步让「替换」在副本之间可被哈希比对发现差异。

<figure class="wiki-viz" data-viz="weaviate-replace-node-layout" data-kind="array-segments" data-title="Replace 桶中对象节点与二级键的连续排布布局"></figure>

## 数据结构长什么样

### Replace 节点的物理布局

`segmentReplaceNode`（`segment_serialization.go`）是 Replace 桶里每个节点的内存表示，字段有 `tombstone bool`、`value []byte`、`primaryKey []byte`、`secondaryIndexCount uint16`、`secondaryKeys [][]byte`、`offset int`、`scratch [9]byte`。`KeyIndexAndWriteToWithBuf` 写出的字节序列是：`[tombstone:1][valueLen:8][value][keyLen:4][key][二级键…]`。注意这里**没有独立的 version 字段**——版本号不是节点里的数字，而是「它在哪个段里、段在数组里的位置」。同一键的多个版本散落在不同段，最新段那份优先（f17 的倒序裁决）；旧版本与墓碑由合并回收（f18）。清单图注里「每个键带版本号排布、最新版在最前」应理解为「跨段按新旧排列，最新版所在段最靠前」，而不是节点里存了一个版本号。

`scratch [9]byte` 与 `writeBuf [9]byte` 是复用的 9 字节头缓冲：1 字节墓碑标志 + 8 字节小端值长度。注释明确 `w` 必须同步复制 `value` 字节（如 `bufio.Writer`），因为 compactor 传入的是复用的别名缓冲，延迟写或零拷贝会写坏数据。

### 对象二进制里的 docID 与 UUID

`storobj.Object` 落盘时把 UUID 与内部 docID 都编码进二进制：源码路径 `MarshalBinaryDisk` / `PatchDocID` / `FromBinaryDisk` 说明 docID 可以单独打补丁而不重新序列化整个对象（批量导入的 raw 路径用 `PrecomputedDiskBinary` 再 `PatchDocID`）。UUID 是外部身份、docID 是内部数值身份：倒排帖子、向量索引、维度跟踪都用 docID，对象桶用 UUID 作主键、docID 作二级键。替换时「docID 保留」意味着这些索引都不用动；「docID 变更」意味着旧 docID 的所有引用都要删干净。

### `objectInsertStatus` 是状态机而不是布尔

`objectInsertStatus` 有 `docID`、`docIDChanged`、`oldDocID`、`oldUpdateTime`、`docIDPreserved`、`skipUpsert` 六个字段。它不是简单的「插入/更新」二选一，而是把「是否换号、是否刷对象桶、是否刷向量、是否刷倒排、是否刷哈希树」五个决定编码进一个值。调用方（`putOne`、批量写、合并写、geo 属性更新）都读同一个状态对象，因此各条写入路径的分支语义一致，不会各写各的。

### 锁池与复制状态的字段位置

`docIdLock` 是 `Shard` 上的锁数组，用 `uuidToIdLockPoolId(idBytes)` 把 UUID 映射到槽位。`asyncReplicationRWMux` 是副本状态读写锁——写时拿读锁，防止并发的 `initAsyncReplication` 替换哈希树指针导致高度不一致。这两个锁与 `Bucket` 自己的 `flushLock` / `lifetimeLock`（f13）是不同层次：分片锁保护「同一对象的一次逻辑替换」，桶锁保护「memtable 切换与段集合」。替换路径同时跨这两层，但锁序是分开的，不互相嵌套持有。

### 三张图对应的三组结构视角

节点布局图看的是「一个 Replace 节点在段里怎么排」；推进图看的是「一次替换先后改了哪些结构」；并发分叉图看的是「同一 UUID 的两个写怎么被锁池串行化」。三者共享同一个状态对象 `objectInsertStatus`，但观察层次不同：物理格式、操作流程、并发控制。把它们分开看，才能理解为什么「替换」在 LSM 里既是简单的一次 `Put`，又是一整套同步动作。

## 怎么实现的

### 第一步：入口校验——被删掉的向量先拒写

`putOne` 开头若对象带 `Vectors` 或 `MultiVectors`，先 `rejectDroppedObjectVectors(s.index.getClass(), object)`：向量字段已从 schema 删除却还在写，直接报错，不落任何字节。这是一道前置门——先拒绝，避免写进桶再发现索引不存在。

### 第二步：向量索引在写对象之前校验

`putObjectLSM` 一开始遍历 `obj.Vectors` / `obj.MultiVectors`，对每个目标向量经 `WithVectorIndex` 找索引并调 `ValidateBeforeInsert`（多向量走 `ValidateMultiBeforeInsert`）。若索引不存在直接 `fmt.Errorf("vector index not found for %q", targetVector)`。注释点明顺序的意义：校验发生在任何变更落盘之前，且「缺索引就是失败」——否则对象写进去后会被重试当成「未变化」跳过，永远建不上索引。legacy 向量（`obj.Vector`）在 schema 有向量配置时也走同样的校验。

### 第三步：拿分片锁、取旧对象、判更旧

拿 `objectsBucket()` 的 release 句柄后，`lock := &s.docIdLock[s.uuidToIdLockPoolId(idBytes)]`，在 `asyncReplicationRWMux.RLock()` 下 `lock.Lock()`。锁内 `fetchObject(bucket, idBytes)` 取旧对象。若来自变更日志重放（`fromChangeLogReplay(ctx)`），先 `localIsNewer(bucket, idBytes, prevObj, obj.LastUpdateTimeUnix())`：本地更新就返回 `skipUpsert=true` 短路——这是副本同步里的幂等保护，避免旧日志覆盖新数据。注意等待最小哈希树初始化放在拿 RLock 之前，注释解释 `initHashtree` 要写锁，若在 RLock 内等会死锁。

### 第四步：裁决 docID 状态并短路

`determineInsertStatus(prevObj, obj)` 产出状态。`obj.DocID = status.docID` 写回对象，若 `status.skipUpsert` 就返回——对象桶、变更日志、哈希树、向量、倒排全部跳过。这是最快的路径：完全相同的对象重复 PUT 不产生任何写放大。

### 第五步：序列化并写对象桶

若二进制已预计算（`PrecomputedDiskBinary != nil`）走 raw 路径，只 `PatchDocID(objBinary, status.docID)`；否则 `obj.MarshalBinaryDisk(s.index.Config.SkipWriteClassNameOnDisk)`。然后 `upsertObjectDataLSM(bucket, idBytes, objBinary, status.docID)`：把 docID 以小端 8 字节写进 `WithSecondaryKey(ObjectsBucketLSMDocIDSecondaryIndex, docIDBytes)`，再 `bucket.Put(id, data, ...)`。这一 Put 就是 Replace 策略的落点——同 UUID 的新值进 memtable，由 WAL 与段后续承接（f14/f15/f16）。

### 第六步：追加变更日志、更新哈希树

锁内接着 `AppendChangeLogPut(idBytes, lastUpdateTime, objBinary)`，再 `mayUpsertObjectHashTree` → `upsertObjectHashTree`。后者若有 `oldUpdateTime` 先聚合旧摘要擦除，再聚合新摘要；若开了 checkpoint 折叠（`LastUpdateTimeUnix <= asyncCheckpointCutoff`），也同步折叠——但只有当 clone 里确实持有旧版本时才擦除，否则会注入幽灵。整段在锁内完成，保证同 UUID 的两次写不会交叉更新摘要。

### 第七步：出锁后刷向量索引

`putOne` 在锁外遍历命名向量与多向量调 `updateVectorIndex` / `updateMultiVectorIndex`，legacy 向量单独处理；若 `docIDChanged` 还调 `deleteOldDocIDFromMissingVectors`——新对象不再携带某个命名向量时，把旧 docID 从那个队列删掉。`updateVectorIndexIgnoreDelete` 等内部路径在 `docIDPreserved || skipUpsert` 时直接返回，因为向量没变就无需重建。最后 `store.WriteWALs()` 把缓冲的 WAL 全部刷下去，`GetPropertyLengthTracker().Flush()` 刷长度统计——替换到此才算「落稳」。

### 第八步：倒排索引的差量维护

`updateInvertedIndexLSM` 在锁外执行。它分析新旧对象，按状态扣减属性长度、必要时 `bitmapFactory.RemoveIds(oldDocID)`，算 `propsToAdd`/`propsToDel` 差集，先删旧帖（含嵌套与维度跟踪），再把新帖 `extendInvertedIndicesLSM` 写进去，`SetPropertyLengths` 更新长度账。若 `migrationDoubleWrite` 命中迁移场景，还会把这次写镜像到 ingest bucket。差集的意义是：改一个标题只动标题这一列的倒排，不重写整个对象的全部帖子。

### 第九步：并发的真相——短锁串行而非重试

把第三步到第八步串起来看并发：两个 goroutine 同时 PUT 同一 UUID，它们哈希到同一个 `docIdLock` 槽位，第一个拿锁完成「取旧→写桶→日志→哈希树」，第二个拿锁时 `fetchObject` 读到的已经是第一份新值，据此裁决自己的状态。没有版本号比对、没有 CAS 失败回滚、没有整条替换重试——锁池把同键并发变成串行，锁池之间仍并行。所谓「冲突」在这里被消解为「排队等锁」，这是与乐观并发完全不同的设计选择，也意味着锁粒度选错（槽位太少）会成为热点。

<figure class="wiki-viz" data-viz="weaviate-replace-concurrent-flow" data-kind="flow-chart" data-title="同一 UUID 并发替换时按锁池串行、三态裁决与短路的分叉"></figure>

## 一次操作里数据怎么变

以「改标题、向量不变」为例，旧对象 docID=42、标题「旧标题」，新对象标题「新标题」，看各结构的可见变化：

| 步 | 动作 | 对象桶 | 倒排 | 向量 |
|---|---|---|---|---|
| 0 | 取锁、fetchObject | UUID→旧二进制 | 旧标题→42 | 42→旧向量 |
| 1 | determineInsertStatus | — | — | 向量相同 → `docIDPreserved` |
| 2 | upsertObjectDataLSM | UUID→新二进制（docID 二级键仍是 42） | — | — |
| 3 | AppendChangeLogPut + 哈希树 | — | — | — |
| 4 | updateInvertedIndexLSM | — | 删「旧标题→42」，加「新标题→42」 | — |
| 5 | updateVectorIndex | — | — | 因 `docIDPreserved` 跳过 |

结果：全文搜「新标题」命中 docID 42，搜「旧标题」不再命中；按 UUID 取对象拿到新二进制；向量索引里 42 仍指向原向量，没有重复插入。若换成「改向量」，第 1 步变成 `docIDChanged=true` 领新 docID 43，第 4 步用 oldDocID=42 删旧帖、新 docID=43 加新帖，`deleteOldDocIDFromMissingVectors` 清掉缺失命名向量队列里的 42——旧索引被完整淘汰，不留幽灵。

第 2 步值得细看：对象桶里现在同 UUID 有两份值（旧段一份、新 memtable 一份），但读路径按 f17 的倒序裁决只返回新的那份。空间上的浪费要到合并才回收——这正是 Replace 策略「写快、读靠裁决、空间靠合并」的整体节奏。

换成第一个情形之外再看一遍时间线，能看清「锁内」与「锁外」的边界。第三步 `upsertObjectDataLSM` 与第四步的 `AppendChangeLogPut`、`mayUpsertObjectHashTree` 都在 `docIdLock` 的临界区内完成：`fetchObject` 读到的旧值、写进桶的新值、追加的变更日志与哈希树叶，四者在同一把锁下保持一致，第二个写只能等它全部做完才进来。而第五步的倒排差量与向量更新是在锁外做的——源码用 `status` 对象把「做了什么决定」带出锁外，倒排侧据此自己算增删集合。换句话说，一致性由「锁内的状态裁决」保证，重活（分析属性、写倒排、建向量）留在锁外并行。这是这套写入路径能在保证同键正确的同时维持吞吐的关键安排。

时间线上的另一个分叉是变更日志重放。若 `fromChangeLogReplay(ctx)` 为真，`localIsNewer` 会比较本地对象与待写对象的 `LastUpdateTimeUnix`：本地更新则直接返回 `skipUpsert=true`，连对象桶都不碰。这是副本同步里的幂等保护——一条迟到的旧日志不能覆盖已经更新过的本地对象。这与 `determineInsertStatus` 里的「时间戳前进例外」是同一套思想的两次应用：时戳在这些路径里不只是元信息，而是判断「谁更新」的依据。

最后看 WAL 与长度账的收尾。`putOne` 在所有索引更新之后调 `store.WriteWALs()` 把缓冲的 WAL 刷下去、`GetPropertyLengthTracker().Flush()` 把属性长度统计落盘。注意顺序：对象桶、倒排、向量都推进完之后才刷 WAL，因此崩溃恢复（f15）重放时看到的是完整的一次替换，而不是「对象变了、倒排还没变」的中间态。长度统计之所以必须随替换同步更新，是因为 BM25 的词频长度归一会用它——若只换倒排帖不更新长度，同一篇文档在新旧标题下的打分基数就会错。

## 关键取舍

### 取舍一：短锁串行替代乐观重试

用 UUID 分片锁池把同键写串行化，换取「无需版本比对与冲突回滚」的简单性；代价是同槽位热点会排队。**用「锁粒度」换「并发冲突处理的代码复杂度」**——锁池大小决定并行度与争用的平衡点。

### 取舍二：docID 保留避免重建向量索引

向量没变就复用旧 docID，只刷对象与倒排。**用「一次属性比较」换掉了「HNSW 重建的高成本」**——这是 weaviate 写入路径上最重要的快路径，代价是状态机多了 `docIDPreserved` 一态与时间戳例外处理。

### 取舍三：差量倒排而非全量重写

`docIDPreserved` 时用 `DeltaSkipSearchable` 只改变化的可搜索属性；只有换 docID 才 `DedupItems` 全量删加。**用「差集计算」换掉了「帖子列表的重复写入」**——属性多、对象大时收益明显，代价是要维护新旧两份分析结果。

### 取舍四：替换不立即释放旧版本

对象桶写新值、旧段留旧值，等合并回收。**用「空间延迟回收」换掉了「写入时的原地修改与页分裂」**——与 f18 的合并机制配套，读放大靠段组裁决兜住。

## 边界与常见误解

**误解一：以为替换会原地改段文件。** 不会。`Bucket.Put` 只写 memtable，同 UUID 新值成为新版本；旧值留在旧段等合并。

**误解二：以为并发同键替换是乐观重试。** 不是。源码没有 CAS 重试循环，同 UUID 写由 `docIdLock` 分片锁池串行；唯一出现 retry 字样的是变更日志重放的 `skipUpsert` 注释。

**误解三：以为改属性一定要重建向量索引。** 否。向量没变时 `docIDPreserved` 让 `updateVectorIndex` 系列直接返回，省掉最贵的一步。

**误解四：以为内容没变就一定是 `skipUpsert`。** 有例外：更新时间戳前进时要转 `docIDPreserved`，否则时戳协调会读到过期时间。

**误解五：以为 Replace 节点里存了版本号。** 没有。节点布局是墓碑标志、值长、值、键长、键、二级键；版本由段顺序表达。

**误解六：以为二级键只是优化。** 它是 docID 反查对象的正式通道（`ObjectsBucketLSMDocIDSecondaryIndex`），倒排帖子存 docID，没有它反查就要全桶扫描。

**误解七：以为 docID 变更只是向量索引的事。** 不。还要 `bitmapFactory.RemoveIds(oldDocID)` 修 NotEquals 幽灵命中、删旧倒排帖与维度跟踪帖、删缺失命名向量队列里的旧号。

**误解八：以为哈希树更新可以失败后重试整个替换。** 哈希树在锁内与对象桶一起推进，checkpoint 折叠失败只记错不撕叶——它依赖「先更新 live tree」的顺序保证。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/shard_write_put.go` | `putOne` / `putObjectLSM` | 替换入口与校验、写入顺序 |
| `adapters/repos/db/shard_write_put.go` | `determineInsertStatus` / `objectInsertStatus` | 三态 docID 裁决 |
| `adapters/repos/db/shard.go` | `docIdLock` / `uuidToIdLockPoolId` | 同 UUID 写串行化 |
| `adapters/repos/db/lsmkv/bucket.go` | `Put` / `getActiveMemtableForWrite` | Replace 策略写桶 |
| `adapters/repos/db/lsmkv/segment_serialization.go` | `segmentReplaceNode` / `KeyIndexAndWriteToWithBuf` | Replace 节点物理布局 |
| `adapters/repos/db/helpers/helpers.go` | `ObjectsBucketLSMDocIDSecondaryIndex` | docID 二级索引键 |
| `entities/lsmkv/errors.go` | `NotFound` / `Deleted` | 读路径的版本裁决信号 |

## 参考

- [Weaviate 官方仓库：shard_write_put.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_write_put.go)：对象替换、状态裁决与倒排同步的完整源码。
- [Weaviate 官方仓库：lsmkv bucket.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/bucket.go)：Replace 策略 Put 与二级键写入入口。
- [Weaviate 文档：数据模型与对象](https://docs.weaviate.io/weaviate/manage-objects)：UUID、属性与向量的对外关系。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：同键多版本与读裁决的理论基础。

## 与主核 / AI 的关系

主核 `engine/db/` 的 MVCC 更新走版本链并与索引一起提交，Weaviate 的 Replace 走「同键追加新版本 + 多索引差量同步」。对照这一页，五条工程启示：

1. **一次逻辑更新往往横跨多个物理结构。** 对象桶、倒排、二级索引、哈希树必须一起推进；把它们收进一个状态对象（`objectInsertStatus`）比散落的布尔参数更不易出错。
2. **短锁串行可以替代复杂的乐观冲突处理。** 同键写用锁池排队、不同键并行，代码更简单——但要把锁粒度当作可调参数，警惕热点 UUID。
3. **「什么没变」比「什么变了」更值钱。** `docIDPreserved`/`skipUpsert` 让向量重建与重复写入被跳过，是写入性能的主要来源；但时间戳例外提醒我们：快路径不能绕过一致性所需的元信息更新。
4. **删除旧索引引用要一次删干净。** 换 docID 时倒排、位图、维度跟踪、命名向量队列都要清，否则幽灵命中会让过滤结果与对象真相脱节。
5. **对 AI 工程：记忆对象的更新也该带「不变判定」。** 向量没变就别重建图索引、属性没变就别刷倒排；同时把「同键并发串行化」写进设计——agent 并发写同一记忆时，排队比冲突重试更容易保证索引一致。
