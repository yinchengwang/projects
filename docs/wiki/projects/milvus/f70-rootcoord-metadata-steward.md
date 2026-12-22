---
project: milvus
feature: rootcoord-metadata-steward
title: RootCoord 元数据总管：集合、分区、别名与渠道的权威元数据
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/root_coord.go
    symbols: [Core, initMetaTable, CreateCollection, DropCollection, CreatePartition, CreateAlias, DropAlias, AlterAlias]
  - path: internal/rootcoord/meta_table.go
    symbols: [MetaTable, NewMetaTable, reload, AddCollection, RemoveCollection, DropCollection, AddPartition, AlterAlias, GetCollectionID, GetPartitionIDByName, setCollectionLocked, removeAllNamesIfMatchedInternal]
  - path: internal/rootcoord/name_db.go
    symbols: [nameDb, insert, get, removeIfMatched, createDbIfNotExist]
  - path: internal/rootcoord/create_collection_task.go
    symbols: [createCollectionTask, Prepare, assignCollectionID, assignPartitionIDs, assignChannels, validateIfCollectionExists]
  - path: internal/rootcoord/ddl_callbacks.go
    symbols: [RegisterDDLCallbacks, DDLCallback, startBroadcastWithCollectionLock, startBroadcastWithDatabaseLock, expireCaches]
  - path: internal/rootcoord/ddl_callbacks_create_collection.go
    symbols: [broadcastCreateCollectionV1, createCollectionV1AckCallback, applyCollectionCreation, newCollectionModelWithMessage, createCollectionShard]
  - path: internal/rootcoord/ddl_callbacks_drop_collection.go
    symbols: [broadcastDropCollectionV1, dropCollectionV1AckCallback, collectionTombstone]
  - path: internal/rootcoord/ddl_callbacks_create_partition.go
    symbols: [broadcastCreatePartition, createPartitionV1AckCallback]
  - path: internal/rootcoord/ddl_callbacks_alter_alias.go
    symbols: [broadcastCreateAlias, broadcastAlterAlias]
  - path: internal/rootcoord/expire_cache.go
    symbols: [ExpireMetaCache]
  - path: internal/streamingcoord/server/broadcaster/broadcaster_with_rk.go
    symbols: [broadcasterWithRK, Broadcast, Close]
---

# RootCoord 元数据总管：集合、分区、别名与渠道的权威元数据

## 先讲个场景

用户在 Milvus 里建了一个集合 `docs`，设了两个分片，又给它加了一个别名 `docs_live`，随后删除集合再同名重建。每一步客户端拿到的都是「成功」或「失败」两个结论，但在这之前，集群里发生了一连串协调动作：谁分配了集合编号，哪几条虚拟渠道被登记，别名什么时候失效，删除后同名重建为什么不会被旧 GC 误删。

这些问题的答案都在 RootCoord：它维护集群的权威元数据——数据库、集合、分区、别名、渠道，并把这些变更通过广播送到其他组件。它本身不存任何向量、不写 binlog、不建索引。客户端看到的「成功」背后是一次广播的确认回执，看到的「失败」可能发生在入口校验、准备发号、广播写入或落元数据任何一个环节。这页沿 `Core` 的 DDL 入口、`MetaTable` 的四个映射、`DDLCallback` 的 ack 路径，把「协调者维护了什么、怎么广播、消费方看到什么」讲清楚；持久化的键路径与失败回滚留给 MetaTable 那一页。

<figure class="wiki-viz" data-viz="milvus-rc-layers" data-kind="arch-layers" data-title="根协调在集群各组件之上的位置"></figure>

## 一句话职责

RootCoord 是 Milvus 的元数据权威：它接收 Proxy 转来的 DDL 请求，在广播消息的 ack 回调里把集合、分区、别名、渠道与权限写进 `MetaTable` 与 catalog，并在变更完成后让 Proxy 的元数据缓存失效；数据与查询组件按这些元数据工作，但不拥有它。

## 机制是什么

### Core 是装配者，MetaTable 是状态

`Core` 结构体里运行期状态的就是 `meta IMetaTable`：初始化时 `initMetaTable` 用 `catalog` 与 `tsoAllocator` 调 `NewMetaTable`。除此之外它持有 `scheduler`、`broker`、`ddlTsLockManager`、`idAllocator`、`tsoAllocator`、`mixCoord`、`proxyClientManager` 等依赖。CreateCollection 这类入口在 `Core` 上只是薄层——检查健康、打指标、调 `broadcastCreateCollectionV1`。真正的状态都在 `MetaTable` 里，RootCoord 只是把请求翻译成对它的调用。

### 集合是元数据的中心节点

`model.Collection` 通过 `CollectionID` 标识，字段里带着 `DBID`、`DBName`、`Name`、`Fields`、`Functions`、`VirtualChannelNames`、`PhysicalChannelNames`、`Partitions`、`State`、`ShardInfos`、`StartPositions`、`CreateTime`、`UpdateTimestamp`。`MetaTable` 的 `collID2Meta` 按 ID 存它，`names *nameDb` 与 `aliases *nameDb` 按「库→名字→ID」存两个名字空间。集合一旦被 AddCollection 收下，名字、分区、别名、渠道就有了同一个锚点。

### 四个映射回答四个问题

`dbName2Meta` 与 `dbID2Name` 回答「这个库存在吗、ID 是多少」；`collID2Meta` 回答「编号对应的集合完整样子」；`partitionName2ID` 是 `map[int64]map[string]int64`，回答「这个集合里叫 `_default` 的分区编号是多少」；`names` 与 `aliases` 回答「客户端给的名字指向哪个集合」。还有一个不是映射的计数器：`generalCnt` 是「产品=分区数×分片数」的总和，`availableCollectionCount` 按库与全局分别统计可用集合数——建集合前的限额检查读的就是这些数字。

### 集合状态有三个关键值

`CollectionState_CollectionCreated` 表示公开可见；`CollectionState_CollectionDropping` 是墓碑态——名字还在但已不可新访问；`CollectionState_CollectionRestoring` 是恢复态。`MetaTable.AddCollection` 只接受 Created 与 Restoring；`RemoveCollection` 要求当前状态是 Dropping。`dropCollectionV1AckCallback` 的注释写着「Recovery uses this state to distinguish stale DataViews from live ones」——恢复流程靠状态分辨哪个 DataView 是旧版本。判断集合是否可用的辅助函数叫 `Available()`，`GetCollectionByName` 在 `allowUnavailable=false` 时会把它过滤掉。

### 渠道是「每分片一条虚拟渠道」

集合创建消息里带 `VirtualChannelNames` 与 `PhysicalChannelNames` 两个数组，长度都是 `ShardsNum`；`newCollectionModel` 把它们配成 `ShardInfos` 里的 `VChannelName`/`PChannelName`。控制通道的写入结果是一个 `TimeTick`，它既是 `CreateTime`，也是 `UpdateTimestamp`；各数据通道写入结果的 MessageID 被序列化成 `StartPositions`。这个 start position 决定了数据节点从哪个位点开始消费该渠道。

### 别名是 nameDb 里的独立一层

别名不是集合的字段，而是 `aliases *nameDb` 里「库→别名→CollectionID」的一条记录。`MetaTable.GetCollectionID(ctx, dbName, collectionName)` 先查 `mt.aliases.get(dbName, collectionName)`，命中直接返回集合 ID；未命中才查 `collID2Meta` / `names`。创建别名走 `AlterAliasMessageV2`，与修改别名同一条消息路径，区别在于 `OldCollectionId` 填的是 `aliasNoOldTarget`（-1），表示没有旧目标需要从 Proxy 缓存驱逐。

### 变更通过广播传播

所有 DDL 都不直接把状态改掉再通知，而是先构造一个广播消息，经 `broadcaster.Broadcast` 发出。`broadcasterWithRK` 把 `BroadcastID` 盖进消息头，并把消息同时投到控制通道与各数据通道；资源锁守卫 `lockGuards` 由广播任务持有，只有任务完成才会释放。`startBroadcastWithCollectionLock` 拿的两把锁是 `NewSharedDBNameResourceKey(dbName)`（共享读锁）与 `NewExclusiveCollectionNameResourceKey(dbName, collectionName)`（按集合名排他），所以同库不同集合的创建可以并发、同名修改会排队。

<figure class="wiki-viz" data-viz="milvus-rc-relate" data-kind="graph-relate" data-title="集合元数据到分区、别名与渠道的引用网"></figure>

## 数据结构长什么样

### MetaTable 的三个热点字段

`collID2Meta map[typeutil.UniqueID]*model.Collection` 存当前每个集合最新版本的模型，读它之前必须拿 `ddLock.RLock()`，因为返回给调用方的往往是 `ShallowClone` 或 `Clone` 出的副本，注释反复强调「read-only, do NOT modify」。`collViews typeutil.ConcurrentMap` 是同一份 Collection 模型的只读视图，由 `setCollectionLocked` 在写 `collID2Meta` 的同一临界区里更新；`dbViews` 同理。`partitionName2ID` 是双层 map：外层集合 ID，内层分区名到分区 ID。

### nameDb 是什么

`nameDb` 是自己实现的按库分桶的字符串到 ID 映射：`dbName -> map[name]UniqueID`。方法有 `exist(dbName)`、`empty(dbName)`、`insert(dbName,name,id)`、`get(dbName,name)`、`listDB()`、`listCollections(dbName)`、`removeIfMatched(db,name,id)`、`remove(db,name)`。它没有自己的锁，调用方——`MetaTable` 的 `ddLock`——负责互斥。`MetaTable` 里有两份：`names` 存集合名，`aliases` 存别名。

### 一份集合模型里能读出什么

`model.Collection` 是放在 `collID2Meta` 里的值。除了编号与名字，它带 `DBID`、`DBName` 两个归属字段，`Available()` 则决定它是否对外可见。它保存 `Fields`、`StructArrayFields`、`Functions` 三组 Schema 信息，`EnableDynamicField`、`EnableNamespace`、`Properties` 与 `ConsistencyLevel` 描述集合行为；`Partitions` 是分区模型数组；`VirtualChannelNames` 与 `PhysicalChannelNames` 是两条等长数组，`ShardsNum` 等于渠道数；`ShardInfos` 按 vchannel 名索引；`StartPositions` 记录每个物理通道的起点；`CreateTime` 与 `UpdateTimestamp` 是全库统一的时间戳。另有 `FileResourceIds`、`ExternalSource`、`ExternalSpec` 用于引用其他资源或外部表。

### Core 的 DDL 依赖

`ddlTsLockManager`（`ddl_ts_lock_manager.go`）有 `Lock()`、`Unlock()`、`AddRefCnt`、`GetMinDdlTs`、`UpdateLastTs`，提供「最小 DDL 时间戳」的跟踪；`scheduler` 是 `scheduler.go` 里的任务队列，带锁与按 ID/TTL 的调度；`broker` 是向其他协调者转调的中介。Core 还持有 `idAllocator` 与 `tsoAllocator`，前者发集合 ID 与分区 ID，后者发时间戳。

### 广播消息的形态

`CreateCollectionMessageHeader` 里有 `CollectionId`、`DbId`、`PartitionIds` 等；`CreateCollectionRequest` 是一份完整的 body：`DbName`、`CollectionName`、`CollectionSchema`、`PartitionIDs`、`PartitionNames`、`VirtualChannelNames`、`PhysicalChannelNames`、多个 `*ID`。`DropCollectionMessageHeader` 带 `CollectionId`、`DbId`。`BroadcastResult[T]` 里有一个 `map[vchannel]*AppendResult`，对每个 vchannel 有写入结果，其中控制通道的 `TimeTick` 与 `LastConfirmedMessageID` 被用于时间归属。各数组按下标对齐：`PartitionIDs[i]` 对应 `PartitionNames[i]`，`VirtualChannelNames[i]` 对应 `PhysicalChannelNames[i]`；`newCollectionModel` 在构造 `model.Collection` 时逐项配对，顺序错位会让分区名指向别人的编号。

### 状态、统计与写入顺序里的一致性约束

`setCollectionLocked` 的注释要求所有对 `collID2Meta` 的写入都经过它或 `deleteCollectionLocked`，否则视图与模型会漂移；`setDatabaseLocked` 与 `deleteDatabaseLocked` 对 `dbName2Meta` 同理。`generalCnt` 只在 `AddCollection` 与 `markCollectionDropping` 两处增减，增减的表达式完全相同——`pn * coll.ShardsNum`，其中 `pn` 是可用分区数；`availableCollectionCount` 与按库计数则通过 `increaseAvailableCollectionCountLocked` / `decreaseAvailableCollectionCountLocked` 成对维护。`meta_table.go` 的 `GetCollectionID` 先解别名再查集合名，这个顺序是查询路由「别名指向集合 ID」的前提。

### 一个 ID 对应三处结构

`partitionName2ID` 以集合 ID 为外层键，内层是「分区名→分区 ID」；`collID2Meta` 以集合 ID 为键，值里的 `Partitions` 数组是分区模型的权威；`collViews` 存的是同一模型的只读视图。`removeCollectionByIDInternal` 删除前两处并按集合 ID 删掉 `partitionName2ID` 的整层，但别名表不在其内——别名的清理在 `removeAllNamesIfMatchedInternal` 里完成。这三处拆分让「按集合读全部信息」「按名字查分区」「无锁读视图」各自只需一次查表。

### Core.CreateCollection 返回什么

`Core.CreateCollection` 签名为 `(*commonpb.Status, error)`。状态健康检查不过、或 `broadcastCreateCollectionV1` 返回错误时，返回 `merr.Status(err)` 与 `nil`；收到 `errIgnoredCreateCollection` 时返回 `merr.Success()`——当同名集合已存在且 Schema 等完全相等时，创建请求被判定为幂等重试而忽略。这个 `errIgnoredCreateCollection` 只由 `validateIfCollectionExists` 返回，它把新旧 `newCollectionModel` 逐项比较。

### 状态机

```
   Created ──DropCollection──▶ Dropping ──RemoveCollection(GC)──▶ (deleted)
      ▲                                                               
      │                                                                
   Restoring ──CompleteRestoreCollection──▶ Created                  
```

模型上还有 `Available()`（Created 时 true）与 `GetPartitionNum(true)`（只数 Available 分区）。删除流程的 ack 回调把集合从 Created 推到 Dropping；只有 GC 确认所有消费方都释放后，tombstone 的 `Remove` 才真正从 catalog 删掉它。

## 怎么实现的

### 第一步：挂起时的初始恢复

`NewMetaTable` 调 `reload()`：在 `ddLock` 独占下清空五个内存映射，`ListDatabases` 取回库，确保默认库存在（缺失则 `createDefaultDb`），按库 `ListCollectionsForRecovery` 取集合——在旧版本里集合没有 DB 归属，走 `reloadWithNonDatabase` 装进默认库。恢复每个集合时调用 `ensureCollectionMaxFieldIDProperty`，把 Schema 里最大的字段 ID 落到 properties，避免新字段 ID 冲突；同时重建 `partitionName2ID`，把可用集合的 `generalCnt`、计数、`fileResourceRefCnt` 与 vchannel 统计重新累加。最后对 `dbIDs` 做 `ListAliases`，重建别名 map。

### 第二步：广播任务准备阶段

`broadcastCreateCollectionV1` 先 Unmarshal Schema，处理 `ShardsNum` 默认值与 `NumPartitions` 规则，取得 broadcaster，随后执行任务准备阶段。`broadcastCreateCollectionV1` 把这个阶段的方法名写为 `createCollectionTask.Prepare`：先 `GetDatabaseByName` 取库，把库的时区属性补进请求；`TidyCollPropsByDBProps` 按库属性整理集合属性；`validate` 检查分片上限（预创建 topic 时是 `len(TopicNames)`，否是 `RootCoordCfg.DmlChannelNum`，还有 Proxy 的 `MaxShardNum`）、库内集合数上限、总集合数上限；`prepareSchema` 校验函数与外部 Schema；`assignCollectionID` 用 `idAllocator.AllocOne()` 给集合发号；`assignPartitionIDs` 在分区键模式下发 `NumPartitions` 个 `_default_i` 分区，否则只发一个。

### 第三步：渠道分配与重名判定

`assignChannels` 调 `snmanager.StaticStreamingNodeManager.AllocVirtualChannels`，按集合 ID 与 shard 数分配虚拟渠道，逐个写入 `PhysicalChannelNames`（由 `ToPhysicalChannel` 从 vchannel 换算）与 `VirtualChannelNames`。`validateIfCollectionExists` 检查三件事：名字是否已被别名占用、是否存在同名的 Restoring 集合（会拒绝）、是否已有同名集合（Schema 与配置等同则视为幂等，否则报 `create duplicate collection with different parameters`）。准备成功后才构造 `CreateCollectionMessageV1`。

### 第四步：广播与资源租约

广播消息里 `WithBroadcast(broadcastChannel)` 的 `broadcastChannel` 从 `task.body.VirtualChannelNames` 取。`broadcaster.Broadcast` 失败时，如果错误属于 `IsBroadcastTaskNotCreated`，就调 `releaseFileResources()` 释放校验阶段加过的文件资源引用计数——注释写明「Once the broadcast task is created, it will retry until success and owns the reserved refs」：广播一旦发出任务就接管锁与成功与否的重试，调用方不再负责。`broadcasterWithRK.OverwriteBroadcastHeader` 盖入广播 ID 与资源键，`WithBroadcastControlChannel` 指定控制通道。

### 第五步：ack 回执先建渠道

`createCollectionV1AckCallback` 把状态从消息结果推导成 `CollectionCreated`，交给 `applyCollectionCreation`。它遍历 `result.Results`：非控制通道的 vchannel 调 `createCollectionShard`，即 `c.mixCoord.WatchChannels`，把 `StartPositions`（物理通道名到序列化位点的映射）、`Schema`、`CreateTimestamp`、`ChannelWalNames` 传给 MixCoord——语义上是由它通知 DataCoord 开始跟踪这些渠道。控制通道被跳过。

### 第六步：构建模型并写元数据

`newCollectionModelWithMessage` 从 `result` 推导：控制通道的 TimeTick 填 `CreateTime`、`UpdateTimestamp`、各 `PartitionCreatedTimestamp`；每个非控制通道的 `AppendResult.MessageID`（`adaptor.MustGetMQWrapperIDFromMessage`）序列化进 `StartPositions`——注释说明用 MessageID 而不是 LastConfirmedMessageID 是因为 Woodpecker 下零值序列化为 nil 会触发断言。Schema 的属性里必须含一致性级别，`mustConsumeConsistencyLevel` 把它消费出来写进 `ConsistencyLevel` 并从属性列表里删掉。模型就绪后 `c.meta.AddCollection` 被调用。

### 第七步：AddCollection 的顺序

`MetaTable.AddCollection` 先检查 `State` 只能是 Created 或 Restoring，再用 `ddLock.RLock()` 读一眼有没有同 ID 的集合（有就直接返回，幂等）。接着**不持全局锁**调用 `catalog.CreateCollection`——注释解释 broadcaster 的资源键锁已经保证了同集合/同库 DDL 串行，不需要在 catalog 的慢 IO 上挡着所有读。catalog 返回后拿 `ddLock.Lock()` 再次确认没有同 ID 记录，然后 `setCollectionLocked(coll.Clone())`（同时更新 `collViews`），`names.insert`，按 Available 累加可用计数，为分区建 name→ID 索引，`generalCnt += pn * coll.ShardsNum`，`StaticPChannelStatsManager.AddVChannel`。`defer` 在锁释放之后调 `collHooks.NotifyAdded`。

### 第八步：让 Proxy 缓存失效

`applyCollectionCreation` 最后调 `c.ExpireCaches(ctx, ce.NewBuilder().WithLegacyProxyCollectionMetaCache(...))` 三个选项：`OptLPCMDBName`、`OptLPCMCollectionName`、`OptLPCMCollectionID`、`OptLPCMMsgType(MsgType_CreateCollection)`。`ExpireCaches` 把任何实现了 `CacheExpirationsGetter` 的对象转成 `*message.CacheExpirations`，遍历每一项调 `expireCache`；对 `CacheExpiration_LegacyProxyCollectionMetaCache` 这一种类型，最终调到 `Core.ExpireMetaCache`，向所有 Proxy 的 `proxyClientManager.InvalidateCollectionMetaCache` 发请求。`ts` 为 0 时取一个新 TSO。

### 第九步：删除集合要走四步

`Core.DropCollection` 调 `broadcastDropCollectionV1`，广播到 `dropCollectionTask.vchannels` 并带 `OptBuildBroadcastAckSyncUp()`。`dropCollectionV1AckCallback` 在控制通道 ack 时按顺序做四件事：调 `DropLoadConfigMessageBuilderV2` 让 QueryCoord 释放集合；广播 `DropIndexMessageBuilderV2` 删索引；尽力删快照——失败只打 warning，注释说由 GC 兜底；调 `c.meta.DropCollection`，其内部 `markCollectionDropping` 先持久化状态、再改内存，`NotifyDropping` 在锁外触发。之后删除全部 DataView 版本。对每个非控制通道调 `c.mixCoord.DropVirtualChannel`。

### 第十步：墓碑与异步 GC

控制通道处理完后，`c.tombstoneSweeper.AddTombstone(newCollectionTombstone(...))` 把墓碑放进清扫器。`collectionTombstone` 的 `ID()` 是 `c:<collectionID>`，`ConfirmCanBeRemoved` 调 `c.broker.GcConfirm(ctx, collectionID, common.AllPartitionsID)` 询问其他协调者是否仍持有该集合的引用，可删时 `Remove` 才调 `meta.RemoveCollection`。所以删除请求返回成功之后，元数据里仍会有一段 `Dropping` 的墓碑期——这是有意为之，用来挡住同名重建与旧 GC 的竞态。

### 第十一步：RemoveCollection 拆掉引用网

`MetaTable.RemoveCollection` 在 `ddLock` 独占下确认 `dropped` 存在且状态是 Dropping，用 `listAliasesByID` 找出挂在这个集合上的全部别名。`catalog.DropCollection` 用一个裁剪过的 `model.Collection`（只留 `PartitionID`、`PartitionIDs`、`Fields`、`Aliases`、`DBID`）调用，清理 catalog 侧的关联记录。再删权限授予（`DeleteGrantByCollectionName`），然后 `removeAllNamesIfMatchedInternal` 对所有名字——别名列表加上集合名——分别调 `mt.names.removeIfMatched` 与 `mt.aliases.removeIfMatched`。这个 `removeIfMatched` 才是关键：只有映射的当前 ID 等于被删集合的 ID 才删，同名重建的新集合因此不会被误删。

### 第十二步：分区与别名的单独变更

`CreatePartition` 走 `startBroadcastWithAliasOrCollectionLock`（先把别名解析成真实集合名再加锁），`GetCollectionByName` 确认集合存在，用 `GetPartitionIDByName` 判重（已存在返回 `errIgnoerdCreatePartition`），检查分区数上限与配额容量后分配分区 ID 并广播 `CreatePartitionMessageV1`。ack 回调里 `c.meta.AddPartition` 把分区追加进模型的 `Partitions` 数组并写 `partitionName2ID`，`qvresource.Resource().AddPartition` 让 QueryViews 知道新分区，最后同样是 `ExpireCaches`。别名创建走 `broadcastCreateAlias`，拿 `startBroadcastWithDatabaseLock` 的数据库级排他锁，`CheckIfAliasCreatable` 确认别名不与同名集合冲突，广播 `AlterAliasMessageV2`；ack 回调里 `mt.AlterAlias` 写 catalog 再 `mt.aliases.insert`。

### 第十三步：模型与视图是双份

`setCollectionLocked` 把收集 `*model.Collection` 放进 `collID2Meta` 后，立刻 `mt.collViews.Insert(coll.CollectionID, mt.buildCollectionViewLocked(coll))`。这样 `CollectionSource` 这类读路径不需要拿 `ddLock`，可以无锁读 `ConcurrentMap` 发布的视图；写入端必须在持锁时同步两处。`deleteCollectionLocked` 同时删除两处，并且 `removeCollectionByIDInternal` 还会删掉 `partitionName2ID[collectionID]` 整个内层 map，避免留下孤儿分区索引。`reload` 也清空 `collViews` 与 `dbViews`，防止重启前发布的视图混进新状态。

<figure class="wiki-viz" data-viz="milvus-rc-seq" data-kind="sequence-diagram" data-title="建集请求从协调者到落元数据的往返"></figure>

## 一次操作里数据怎么变

看一次「创建集合 `docs` 带两个分片」的完整数据流。

**入口**：客户端请求到 Proxy，Proxy 鉴权后转发 `CreateCollection` 到 RootCoord。`Core.CreateCollection` 检查状态健康，通过后调 `broadcastCreateCollectionV1`。此时 RootCoord 的数据结构还没有任何变化——`docs` 还不存在于任何 map 里。

**准备**：`startBroadcastWithDatabaseLock` 这里用的是 `startBroadcastWithCollectionLock(dbName, "docs")`，拿到数据库共享锁和集合独占锁。`createCollectionTask.Prepare` 依次：取库、整理属性、校验分片数、发 CollectionID（比如 462000000000000001）、为 `_default` 分配分区 ID、分配两条 vchannel 及其物理通道、确认 `docs` 名未被占用。任务对象内现在装着这些 ID，但 `MetaTable` 的 `names` 里还查不到 `docs`。

**广播**：`NewCreateCollectionMessageBuilderV1` 构造消息，`WithBroadcast` 两个 vchannel 名，`broadcaster.Broadcast` 发出并由 broadcaster 持有锁。`Core.CreateCollection` 在这里等待。广播发出之后，DataCoord、QueryCoord 等协调者通过流式消息收到通知，但集合的 `CollectionCreated` 元数据尚未写入。

**ack**：控制通道 ack 后 `createCollectionV1AckCallback` → `applyCollectionCreation`。两条 vchannel 各调一次 `WatchChannels`；`CreateCollectionDataView` 建好；`newCollectionModelWithMessage` 得到模型，其 `CreateTime` 来自控制通道 TimeTick，`StartPositions` 来自两个 vchannel 的 MessageID。`MetaTable.AddCollection` 调 `catalog.CreateCollection` 落盘，再在 `ddLock` 下把模型写进 `collID2Meta`、`docs → ID` 写进 `names`、`_default → partitionID` 写进 `partitionName2ID`、`generalCnt` 加 `2 × 1 = 2`。

**可见**：`ExpireCaches` 让 Proxy 清掉旧缓存。之后客户端 Describe 集合能查到、Proxy 能按名字路由。广播任务完成，资源锁释放，整条 DDL 结束。

**删除**：`DropCollection("docs")` 同理拿到集合锁，广播 `DropCollectionMessageV1`。控制通道 ack 后，`dropCollectionV1AckCallback` 依次通知 QueryCoord 释放 load config、删索引、尽力删快照，再调 `c.meta.DropCollection` 把状态写成 `Dropping`、`generalCnt` 从 2 减到 0、可用计数减一、vchannel 从统计里移除，`docs` 名字仍留在 `names` 里——但 `GetCollectionByName(..., false)` 已经找不到它。非控制通道的结果会逐条 `DropVirtualChannel`。墓碑交给 `tombstoneSweeper`，当所有协调者 `GcConfirm` 回「可删」，`RemoveCollection` 用 `removeIfMatched` 清掉名字与别名、删除 `collID2Meta` 与 `partitionName2ID` 的条目。

**别名**：`CreateAlias(alias="docs_live", collection="docs")` 不碰集合模型，只在 `mt.aliases` 写 `docs_live → 462000000000000001` 并落 catalog。此后 `GetCollectionID(ctx, db, "docs_live")` 先查别名表，命中即返回集合 ID。删除集合后墓碑清扫会对 `docs_live` 也做 `removeIfMatched`，别名随之消失；若同名集合在清扫前重建，旧集合的清扫看不见新 ID，不会误删。

**判重**：同名已存在且参数一致，`validateIfCollectionExists` 返回 `errIgnoredCreateCollection`，`Core.CreateCollection` 把它翻译成成功；同名但参数不同，返回 `create duplicate collection with different parameters`。若名字已被某个别名占用，`DescribeAlias` 命中即报 `AliasCollectionNameConflict`，提示用户换一个唯一的名字。若同名集合处于 Restoring 状态，则报 `collection X is being restored`——恢复中的集合已经占住了名字，即使它的公开元数据尚未可见。

**失败在准备阶段**：如果 `Prepare` 在广播之前返回错误（例如分片数超限、Schema 校验失败、维度非法），`broadcastCreateCollectionV1` 会调 `createCollectionTask.releaseFileResources()` 释放校验时加过的文件资源引用，随后直接返回错误。此时没有任何消息发出，没有 ack 回调，元数据也没有任何改动；这次请求在元数据层面从未存在过。

## 关键取舍

**元数据权威放在 RootCoord，不放在 Proxy。** Proxy 有 MetaCache，但它只是缓存；一旦 RootCoord 完成变更就主动发 `InvalidateCollectionMetaCache`。好处是 Proxy 可以水平扩展且无状态；代价是 RootCoord 要维护 Proxy 列表并逐个发失效消息。

**catalog 写入在全局锁之外。** `AddCollection` 读检查拿读锁、catalog 调用不持锁、写回拿写锁再复查。这样 catalog 慢 IO 不会阻塞其他集合的 DDL，因为共享的串行度已经由 broadcaster 的资源键锁提供。代价是同一集合上存在「检查—写—再检查」的窗口，必须靠第二次检查保持幂等。

**删除分两段：墓碑 + 异步 GC。** 请求返回时元数据只到 `Dropping`，名字要等所有协调者确认不再持有引用后由 `RemoveCollection` 删除。好处是正在读取的 QueryNode、正在回收的段落不会撞上同名新集合；代价是删除后名字仍暂占位，用户同名重建可能要等到 GC 完成。

**每个变更都走广播消息，而不是直接改 MetaTable。** 所有 DDL 的元数据改动都在 ack 回调里执行。好处是顺序由流系统保证，多个协调者看到的时序一致；代价是流程长，且「准备阶段」与「生效阶段」之间有窗口，窗口里请求已发出但元数据未生效。

**名字同步依赖禁用 `removeIfMatched` 之外的手段。** `nameDb` 删名时按 ID 校验归属，所以集合被删除后同名重建不会被旧 GC 误删；这是二维元数据并发正确性的核心不变量。

**MetaTable 的锁分读写，读多写少。** `ddLock` 是 `sync.RWMutex`；读路径允许并发 RLock，写路径独占。`NewMetaTable` 恢复时持写锁，保证重建视图期间无人读取。

## 边界与常见误解

**误解一：RootCoord 存储向量或数据文件。** 不。它只维护数据库、集合、分区、别名、权限与渠道等元数据；任何 binlog、段文件、索引文件都在存储层或数据/查询节点侧。它也不读取渠道里的消息，只把渠道名写进模型并交给协调者管理。

**误解二：建集合返回成功时，集合已经存在于所有节点。** 不是。`Core.CreateCollection` 返回成功前，控制通道 ack 已触发 `applyCollectionCreation` 与缓存失效；但 QueryNode 加载、DataNode 关注渠道是异步推进的，客户端随即发查询可能看不到数据——那属于一致性级别问题，不是元数据问题。

**误解三：删除集合立刻从名字索引消失。** 不。删除请求返回成功时，集合状态是 `Dropping`，`names` 里仍可能留有它的名字与别名，由 `removeIfMatched` 在 GC 确认后才清。真正让它对普通读取不可见的是 `Available()` 为假与 `GetCollectionByName` 的可用性过滤。

**误解四：别名是集合的永久字段。** 不。别名是 `nameDb` 里的「库→别名→ID」记录，与集合模型分开存放、分开持久化。集合被 GC 删除时别名一并被清，它们不是独立生命周期。

**误解五：同名重建被删除中的旧集合挡住永远做不了。** 不会永远。`validateIfCollectionExists` 会检查别名占用与已有同名集合，旧集合处于 `Dropping` 时 `GetCollectionByName(..., false)` 认为它不可见；但若旧集合的 alias 与名字在其 drop 前被重新使用，`removeIfMatched` 保证旧 GC 不会误删新绑定。

**误解六：`Core.CreateCollection` 与 `MetaTable.AddCollection` 是同步调用。** 不是同步阻塞在同一个栈上。创建是在 `applyCollectionCreation` 回调里通过 `c.meta.AddCollection` 完成的，而 `Core.CreateCollection` 等的是广播；没有回调就没有 AddCollection。

**误解七：重复请求或删除不存在的集合会报错。** 这是刻意幂等：同名、同 Schema 的 CreateCollection 返回成功（`errIgnoredCreateCollection`）；同名不同参数才报错；DropCollection 不存在也返回成功（`errIgnoredDropCollection`）；DropAlias 对不存在的别名同样返回成功。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/rootcoord/root_coord.go` | `Core` / `initMetaTable` / `CreateCollection` / `DropCollection` | 装配与 DDL 入口 |
| `internal/rootcoord/meta_table.go` | `MetaTable` / `AddCollection` / `RemoveCollection` / `DropCollection` / `AlterAlias` / `GetCollectionID` | 权威内存结构与名字解析 |
| `internal/rootcoord/name_db.go` | `nameDb` / `removeIfMatched` | 名字索引与归属校验的删除 |
| `internal/rootcoord/create_collection_task.go` | `Prepare` / `assignCollectionID` / `assignPartitionIDs` / `assignChannels` | 准备阶段发号与重名判定 |
| `internal/rootcoord/ddl_callbacks.go` | `RegisterDDLCallbacks` / `startBroadcastWithCollectionLock` | 回调注册与资源键锁 |
| `internal/rootcoord/ddl_callbacks_create_collection.go` | `broadcastCreateCollectionV1` / `applyCollectionCreation` | 建集合广播与 ack 落元数据 |
| `internal/rootcoord/ddl_callbacks_drop_collection.go` | `dropCollectionV1AckCallback` / `collectionTombstone` | 删集合的释放、墓碑与 GC 确认 |
| `internal/rootcoord/ddl_callbacks_create_partition.go` | `broadcastCreatePartition` / `createPartitionV1AckCallback` | 分区变更与 QueryViews 更新 |
| `internal/rootcoord/expire_cache.go` | `ExpireMetaCache` | Proxy 元数据缓存失效 |
| `internal/streamingcoord/server/broadcaster/broadcaster_with_rk.go` | `broadcasterWithRK.Broadcast` | 广播盖广播 ID 与控制通道 |

## 参考

- [Milvus 源码：rootcoord](https://github.com/milvus-io/milvus/tree/master/internal/rootcoord)：RootCoord 的 Core、MetaTable、DDL 回调和广播逻辑。
- [Milvus 源码：meta_table.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/meta_table.go)：集合、分区、别名的内存表与恢复流程。
- [Milvus 源码：ddl_callbacks](https://github.com/milvus-io/milvus/tree/master/internal/rootcoord)：各消息的 ack 回调。
- [Milvus 源码：streamingcoord 广播器](https://github.com/milvus-io/milvus/tree/master/internal/streamingcoord/server/broadcaster)：资源键锁与广播任务。

## 与主核 / AI 的关系

主核（`engine/db/`）若要做分布式协调，这份机制给出四条经验：

1. **废弃态先落墓碑再拆除引用。** 删除不是删除一条记录，而是把状态写成 Dropping、等所有消费方确认、最后再按 ID 校验归属地拆名字映射。
2. **名字与实体分开。** 集合名、别名都是独立的 nameDb 映射，改名不影响 ID；删除时按「名字→ID」的当前值校验归属，防止 GC 误伤新实体。
3. **一致性由广播与回调提供。** 变更先作为消息广播，状态在 ack 回调里才改；准备阶段不暴露给读者，避免半成品。
4. **全局锁只保护内存临界区，不包住外部 IO。** catalog 写入在锁外完成，用资源键锁保证同一对象的串行序，用锁内复查保证幂等。
