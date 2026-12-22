---
project: milvus
feature: metatable-etcd-persistence
title: MetaTable 元数据表与 etcd 持久化：内存视图是从键值表重建出来的
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/meta_table.go
    symbols: [MetaTable, NewMetaTable, reload, reloadWithNonDatabase, setCollectionLocked, AddCollection, RemoveCollection, markCollectionDropping, persistCollectionDropping]
  - path: internal/rootcoord/root_coord.go
    symbols: [initMetaTable, initKVCreator]
  - path: internal/metastore/kv/rootcoord/rootcoord_constant.go
    symbols: [ComponentPrefix, DatabaseMetaPrefix, DBInfoMetaPrefix, CollectionInfoMetaPrefix, CollectionMetaPrefix, PartitionMetaPrefix, FieldMetaPrefix, AliasMetaPrefix, CollectionAliasMetaPrefix210, SuffixSnapshotTombstone]
  - path: internal/metastore/kv/rootcoord/kv_catalog.go
    symbols: [Catalog, NewCatalog, BuildDatabaseKey, BuildCollectionKey, BuildCollectionKeyWithDBID, BuildPartitionKey, BuildFieldKey, BuildFunctionKey, BuildStructArrayFieldKey, BuildAliasKey, BuildAliasKey210, BuildAliasKeyWithDB, buildCollectionKV, buildCreateCollectionChildKvs, buildDropCollectionKeys, CreateCollection, DropCollection, CreatePartition, CreateAlias, AlterAlias, IsTombstone]
  - path: internal/metastore/kv/rootcoord/update.go
    symbols: [Update]
  - path: internal/metastore/kv/rootcoord/recovery_loader.go
    symbols: [ListCollectionsForRecovery, attachRecoveryChildMetadata]
  - path: internal/metastore/kv/txn/builder.go
    symbols: [Builder, New, Save, Remove, RemovePrefix, CommitSave, CommitRemove, Require]
  - path: internal/metastore/kv/txn/commit.go
    symbols: [Commit, CommitWithoutFallback, commitAtomic, commitFallback, flushNonCommitOps, flushRun]
  - path: internal/kv/etcd/etcd_kv.go
    symbols: [etcdKV, NewEtcdKV, Save, MultiSaveAndRemove, LoadWithPrefix, MaxTxnOps]
---

# MetaTable 元数据表与 etcd 持久化：内存视图是从键值表重建出来的

## 先讲个场景

RootCoord 重启了。重启前它刚收到一条建集合的 ack，内存里的 `collID2Meta` 有 42 个集合；也可能就在重启前一刻，某个集合的名字已经从 `names` 里查不到了。重启之后这些内存全部消失，但集群期望的还是同一套集合、分区、别名与权限。RootCoord 从哪恢复它们？答案不是快照文件、也不是另一个协调者，而是 etcd（或 TiKV）里一张扁平的键值表：每一条集合元数据是「路径 → protobuf 字节串」。这张表里没有集合计数器、没有名字索引，它们都是启动时算出来的。这页讲这条「键值表 ↔ 内存视图」的来回：路径怎么组成，值怎么编码，一次复合写入怎么保证不留下半成品，重启时怎么从表重建内存，以及伪造的墓碑标记怎样被识别。RootCoord 的广播与协调语义在另一页；这里只看持久化这一层是怎么托住它的。

<figure class="wiki-viz" data-viz="milvus-mt-struct" data-kind="struct-layout" data-title="元数据键的路径与值编码布局"></figure>

## 一句话职责

MetaTable 是 RootCoord 的内存视图，etcd 里的 KV 是权威存储：所有元数据修改先以 protobuf 形式写到带前缀的键上（复合写入走 Builder 事务），内存视图在写成功之后才更新；RootCoord 启动时 `NewMetaTable` 调 `reload` 用前缀扫描从表里重建内存，因此任何键都被持久化或删除之后，重启得到的内存视图与表一致。

## 机制是什么

### 一个前缀，七种键

`rootcoord_constant.go` 以 `ComponentPrefix = "root-coord"` 为根，派生出一组前缀：`DatabaseMetaPrefix = "root-coord/database"`、`DBInfoMetaPrefix = DatabaseMetaPrefix + "/db-info"`、`CollectionInfoMetaPrefix = DatabaseMetaPrefix + "/collection-info"`、`CollectionMetaPrefix = "root-coord/collection"`、`PartitionMetaPrefix = "root-coord/partitions"`、`FieldMetaPrefix`、`StructArrayFieldMetaPrefix`、`FunctionMetaPrefix`、`AliasMetaPrefix`、`CollectionAliasMetaPrefix210`。路径由 `kv_catalog.go` 里的 `Build*Key` 函数拼出来，统一用 `fmt.Sprintf` 把 ID 按十进制写进去。所有键共享一个前缀意味着一次 `LoadWithPrefix` 就能列出某一类的全部条目。

### 集合由主键 + 若干子键共同构成

`buildCollectionKV` 产出一条键 `BuildCollectionKey(DBID, CollectionID)` 与一个 protobuf 值；`buildCreateCollectionChildKvs` 另外产出分区、字段、结构数组字段、函数四类子键。主键是「提交标记」：复合写入时子键先写，主键最后写。`Catalog.CreateCollection` 的注释把契约写得很直白——如果主键还没落地之前崩溃，重启时没有 collection key 就不会进 `collID2Meta`，集合不可见，DDL ack 回调重试会把孤儿孩子键覆盖掉。

### 值是 protobuf 字节串

`model.MarshalCollectionModel(coll)` 把内存模型转成 `etcdpb.CollectionInfo`，`proto.Marshal` 成字节串当 value 存。数据库用 `MarshalDatabaseModel`、分区别用 `MarshalPartitionModel`、字段直接 `proto.Marshal(field)`（值就是 `schemapb.FieldSchema`）、函数用 `MarshalFunctionModel`。读回来时 `proto.Unmarshal` 后经 `model.Unmarshal*Model` 还原。这也说明值里没有「路径 ID」——`CollectionID` 在键里也有，读回来是信任值里的字段。

### 写入是事务性的，但不总是原子的

`Catalog.Update` 把 `metastore.CollectionEntry` 与 `ActionAdd`/`ActionDelete` 转成 `txn.Builder` 里的操作：`b.Save` 记常规 put，`b.CommitSave` 记提交标记，`b.CommitRemove` 记提交删除，`b.Remove` 记删除。`txn.Commit` 判断 `len(b.ops) <= txn.MaxTxnOps()`：成立则 `commitAtomic` 走一次底层事务，否则 `commitFallback` 按顺序分块刷非提交操作、最后统一提交主键。这个阈值来自 `etcdKV.MaxTxnOps()`，它实时读 `metastore.maxEtcdTxnNum`，不硬编码——换 TiKV 等后端时同一个 Builder 自动换成对应上限。

### 键的兼容性被显式管理

路径里有多个历史版本：`CollectionAliasMetaPrefix210` 是 2.1.0 前的别名键，`CollectionMetaPrefix` 是无数据库时代的老集合键，`BuildCollectionKey` 的 `NonDBID` 分支照旧拼旧路径。`CreateAlias` 在一个 `MultiSaveAndRemove` 里同时写新键 `BuildAliasKeyWithDB`、删两个旧键；`ListCollectionsForRecovery` 先扫旧前缀把老集合迁到默认库，再扫新前缀。老版本用 `SuffixSnapshotTombstone`（3 字节 `0xe2 0x9b 0xbc`）作为被删键的替代值，`IsTombstone` 判断它，`loadCollectionFromDb` 见到它直接报 `merr.WrapErrCollectionNotFound(collectionID, "tombstone")`。

<figure class="wiki-viz" data-viz="milvus-mt-state" data-kind="state-diff" data-title="重启前后内存视图与 etcd 内容的对比"></figure>

## 数据结构长什么样

### 路径模板一览

| 元数据 | 键 | 构造器 |
|---|---|---|
| 数据库 | `root-coord/database/db-info/<dbID>` | `BuildDatabaseKey` |
| 有库的集合 | `root-coord/database/collection-info/<dbID>/<collID>` | `BuildCollectionKeyWithDBID` |
| 老集合 | `root-coord/collection/<collID>` | `BuildCollectionKey`（NonDBID） |
| 分区 | `root-coord/partitions/<collID>/<partID>` | `BuildPartitionKey` |
| 字段 | `root-coord/fields/<collID>/<fieldID>` | `BuildFieldKey` |
| 函数 | `root-coord/functions/<collID>/<funcID>` | `BuildFunctionKey` |
| 结构数组字段 | `root-coord/struct-array-fields/<collID>/<fieldID>` | `BuildStructArrayFieldKey` |
| 别名（有库） | `root-coord/database/aliases/<dbID>/<alias>` | `BuildAliasKeyWithDB` |
| 旧别名 | `root-coord/aliases/<alias>` / `root-coord/collection-alias/<alias>` | `BuildAliasKey` / `BuildAliasKey210` |

这些路径都是字符串，etcd 层 `GetPath(key)` 会在前面拼上 `rootPath`（由 `EtcdCfg.MetaRootPath` 配置）。`LoadWithPrefix` 取回的不带 rootPath 被 `trimRootPath` 去掉；`WalkWithPrefix` 分页遍历（`clientv3.WithLimit` + 按 key 排序，遇到 `resp.More` 就把最后一个 key 加零字节后继续）。

### 内存视图是几张大 map

`MetaTable` 的字段就是「从表重建」的目标：`dbName2Meta`（库名 → `*model.Database`）、`dbID2Name`、`collID2Meta`（集合 ID → `*model.Collection`）、`partitionName2ID`（集合 ID → 分区名 → 分区 ID）、`names *nameDb`（库 → 名字 → ID）、`aliases *nameDb`（库 → 别名 → ID）、`collViews` 与 `dbViews`（只读视图的并发 map）、`fileResourceName2Meta` 与 `fileResourceID2Meta`、`fileResourceRefCnt`、`generalCnt` 与可用集合计数。这些字段都不是持久化的对象——它们只是表内容的投影。

### Catalog 是表操作的接口实现

`internal/metastore/kv/rootcoord/kv_catalog.go` 的 `Catalog` 结构只有两个字段：`Txn kv.TxnKV` 与 `pool *conc.Pool[any]`（读并发池，大小取 `MetaStoreCfg.ReadConcurrency`）。`NewCatalog(metaKV)` 返回的是 `metastore.RootCoordCatalog` 接口。`initMetaTable` 在 etcd 与 TiKV 两种配置下都用 `kvmetastore.NewCatalog(metaKV)`——真实分歧只在 `metaKV` 是 `etcdkv.NewEtcdKV` 还是 TikV 实现。另一个值得注意的形状是 `RootCoordCatalog` 上的 `Update`：它是批量写入口。

### Builder 的操作记录

`txn.Builder` 里是 `ops []op` 与 `require []predicates.Predicate`；每个 `op` 带 `key`、`value`、`kind`（`opPut`/`opDel`/`opDelPrefix`）与 `commit bool`。`Save` 与 `CommitSave` 都是 put，差别只在 `commit` 标记；`Remove`/`CommitRemove` 与 `RemovePrefix` 同理。`Require` 添加前提条件：有谓词时 `Commit` 走 `CommitWithoutFallback`，一次事务要么全成要么不动——因为谓词只有原子提交才能保证。`commitFallback` 只处理没有谓词的普通复合写。`opDelPrefix` 这一类删除允许把整个前缀下的键一次剔除，`commitAtomic` 遇到它时改走 `MultiSaveAndRemoveWithPrefix`；前缀删除与精确删除混在同一批时，需要 `KeysAndPrefixesRemover` 这个可选能力。`CommitSave`/`CommitRemove` 的语义不同：它们是「完成标志」，只会在分块回退的最后一次性提交，而普通的 `Save`/`Remove` 只是数据，宁可先落盘让主键决定可见性。

### 一次原子事务里怎么被翻译成 etcd 操作

`commitAtomic` 先遍历 ops：`opPut` 进 `saves` map，`opDel` 进 `removals` 切片，`opDelPrefix` 进 `prefixRemovals` 切片；然后把 `b.require` 里的谓词作为比较条件。`etcdKV.MultiSaveAndRemove` 给每个 key 拼上 `rootPath` 前导，把删除键减去与保存集合的差集（正在写入的键不删），最终形成 `clientv3.OpDelete`/`clientv3.OpPut` 的切片，交给 `getTxnWithCmp(ctx1, cmps...)` 得到的 txn，一次 `Then(ops...).Commit()`。`executeTxn` 在 `err == nil && resp.Succeeded` 时记录 `MetaOpCounter` 成功指标与传输字节数，否则记失败并返回错误；`!resp.Succeeded` 被解释为谓词未满足。

### 错误即「不发布」

`AddCollection` 的结构是：`catalog.CreateCollection` 返回 `err` 时直接 `return err`；只有它返回 `nil` 才会拿到 `ddLock`、`setCollectionLocked`、`names.insert`、递增计数。`CompleteRestoreCollection` 与 `markCollectionDropping` 同样先 catalog 后内存。`persistCollectionDropping` 先在读锁下确认可改、克隆模型并 `catalog.AlterCollection`，返回后才在写锁下更新 state 与计数。三个方法共享一条纪律：**内存只在表确认之后才动**。

## 怎么实现的

### 第一步：路径构造与两代布局

`BuildCollectionKey(dbID, collectionID)`：`dbID != util.NonDBID` 时走 `BuildCollectionKeyWithDBID`，拼 `CollectionInfoMetaPrefix + "/%d/%d"`；否则拼 `CollectionMetaPrefix + "/%d"`，即旧版没有数据库的集合。`BuildPartitionKey`、`BuildFieldKey`、`BuildFunctionKey`、`BuildStructArrayFieldKey` 都是「前缀 + 集合 ID + 分隔斜杠 + 子 ID」。别名的三个构造器分别指向 `CollectionAliasMetaPrefix210/<alias>`、`AliasMetaPrefix/<alias>`、`DatabaseMetaPrefix+"/aliases/<dbID>/<alias>"`。这四代路径不是冗余：恢复时先扫旧路径、再扫新路径。

### 第二步：序列化与编码

`buildCollectionKV`：先 `BuildCollectionKey`，再 `model.MarshalCollectionModel(coll)`，`proto.Marshal(collInfo)`，`string(v)`。`buildCreateCollectionChildKvs`：对 `coll.Partitions` 逐个 `MarshalPartitionModel` → `BuildPartitionKey(CollectionID, PartitionID)`；`coll.Fields` 逐个 `proto.Marshal(field)` → `BuildFieldKey(CollectionID, FieldID)`；`coll.StructArrayFields` → `BuildStructArrayFieldKey`；`coll.Functions` → `BuildFunctionKey`。值全是字符串，etcd 的 put 接口接受字符串，`etcdKV.Save` 把字符串转成 byte 后 `putEtcdMeta`。`Save` 带 `getContextWithTimeout`，默认超时 10 秒。

### 第三步：复合写组装

`CreateCollection`（CATALOG）先检查 `State` 只能 Created/Restoring，再 `kc.Update(ctx, ts, metastore.CreateCollection(coll))`。`Update` 用 `txn.New()` 建 Builder，从 `metastore.CollectionEntry` 区分为 `ActionAdd` 与 `ActionDelete`。`ActionAdd`：`buildCollectionKV` 得到主键与值、`buildCreateCollectionChildKvs` 得到子键 map；子键全部 `b.Save`，主键 `b.CommitSave`。`ActionDelete`：`buildDropCollectionKeys` 得到主集合键与要删的子键列表（别名三代键、分区键、字段键、结构数组字段键、函数键），子键全部 `b.Remove`，主键 `b.CommitRemove`。最后 `txn.Commit(ctx, kc.Txn, b)`。

### 第四步：原子提交

`commitAtomic` 把 `opPut` 收进 `saves map[string]string`，把 `opDel` 收进 `removals`、`opDelPrefix` 收进 `prefixRemovals`。没有前缀删除时调 `MultiSaveAndRemove(ctx, saves, removals, preds...)`；只有前缀删除时调 `MultiSaveAndRemoveWithPrefix`；两者混用需要 txn 实现 `KeysAndPrefixesRemover`，否则报 `ErrServiceUnimplemented`。谓词数超过 `MaxTxnOps` 时也报错，注释说明 etcd 对比较条件的上限与操作数相同。`etcdKV.MultiSaveAndRemove` 把 saves 与 removals 转成 `clientv3.OpPut`/`OpDelete` 数组，去掉同时在 saves 里的删除键（`removeKeys.Complement(saveKeys)`），调 `executeTxn` 的 `txn.Then(ops...).Commit()`；`!resp.Succeeded` 返回包装了 `predicates.ErrNotMet` 的 IO 失败。

### 第五步：超限回退

`Commit` 判定 `total <= limit` 不成立时调 `commitFallback`。它先把 `commit` 标记的 put/delete 分到末尾一组，再把非提交操作交给 `flushNonCommitOps`。后者按记录顺序把连续的同类操作切成 `limit` 大小的块，逐块 `MultiSave(ctx, partialKvs)` 或 `MultiSaveAndRemove(ctx, nil, partialKeys)`。注释强调：不能直接按 map 分批，否则同一 kind 的先后顺序会丢；跨 kind 的相对顺序可能影响正确性（如先删后存同一键）。全刷完后把末尾主键组作为一个事务 `MultiSaveAndRemove`。若主键组本身超过 limit 就报 `composite commit set exceeds txn limit`。这个方案在中间失败时主键未写，读者看不到半成品。

### 第六步：写成功之后才更新内存

`MetaTable.AddCollection`：读 `ddLock.RLock()` 看 `collID2Meta` 里有没有同 ID，有就日志后返回 `nil`。否则 `catalog.CreateCollection(ctx1, coll, coll.CreateTime)`——不持全局锁。返回 `nil` 后加 `ddLock.Lock()`，再查一次同 ID（处理了 catalog 写入期间另一个一模一样的请求），没有才 `setCollectionLocked(coll.Clone())`、`names.insert`、按 `Available` 累计计数、建立分区索引、`generalCnt += pn*ShardsNum`、`StaticPChannelStatsManager.AddVChannel`。`defer` 在锁释放后 `NotifyAdded`。

### 第七步：失败时不写内存

`catalog.CreateCollection` 返回错误时，`AddCollection` 直接返回它。此时没有 setCollectionLocked、没有 names.insert、没有计数变化、没有 Publish。调用方 `applyCollectionCreation` 把错误包成 `failed to add collection to meta table`，随后 ack 回调失败。由于此时表里子键可能已部分落下（回退路径中途失败），下一次重试会走同一条 `CreateCollection`——catalog.CreateCollection 没有前提条件，同 ID 重写是幂等覆盖，注释明确写 `a retry after a fully-committed write is an idempotent overwrite, not a failure`。

### 第八步：启动重建的总顺序

`Core.initMetaTable` 用 `retry.Do` 尝试 10 次：按 `MetaStoreCfg.MetaStoreType` 是 etcd 还是 TiKV，创建 `metaKV` 并 `kvmetastore.NewCatalog(metaKV)`，也在这里启动 legacy snapshot/tombstone GC；随后 `NewMetaTable(c.ctx, catalog, c.tsoAllocator)`。`NewMetaTable` 构造 `MetaTable` 后立刻 `reload()`：`ddLock` 独占，清空 `dbName2Meta`、`dbID2Name`、`collID2Meta`、`partitionName2ID`、`fileResourceRefCnt`、`fileResourceRefHolds`，重建 `names` 与 `aliases` 为 `newNameDb()`，并从 `collViews`/`dbViews` 的 Keys 逐个 Remove。然后 `ListDatabases` 取全部库，依次 `setDatabaseLocked`。

### 第九步：默认库与恢复集合

`reload` 检查默认库存在与否：不在就 `createDefaultDb`（发 TSO、写默认属性、`CreateDatabase` 写表），在就 `names.createDbIfNotExist(DefaultDBName)` 与 `aliases.createDbIfNotExist`。接着构造 `dbIDs`：含 `NonDBID` 与所有已知库 ID，调 `ListCollectionsForRecovery(ctx, dbIDs, MaxTimestamp)`。`reloadWithNonDatabase` 先处理旧路径下无库归属的集合：`ensureCollectionMaxFieldIDProperty` 保底字段 ID、`setCollectionLocked` 放进 `collID2Meta`、可用集合插入 `names[DefaultDBName]`、累加 `fileResourceRefCnt` 与 `generalCnt`。旧别名也在此处插入默认库。

### 第十步：每个库回收集合与别名

对每个 `db` 与它的集合：`collection.DBName = dbName` 修正归属；`ensureCollectionMaxFieldIDProperty`；`setCollectionLocked(collection)`；建 `partitionName2ID[collection.CollectionID]` 并放入可用分区名 → ID；**只有 `collection.Available() || State == CollectionRestoring`** 才把集合名插进 `mt.names`、把 `FileResourceIds` 每个 ID 的引用计数加一、`generalCnt += pn * ShardsNum`、计入该库的集合与分区指标。之后对每个库 `ListAliases`，逐个 `mt.aliases.insert(dbName, alias.Name, alias.CollectionID)`。`Dropping` 集合留在 `collID2Meta` 但不在名字索引里。

### 第十一步：把子键拼回主集合

`ListCollectionsForRecovery` 要求 `kc.Txn` 实现分页扫描接口 `kv.MetaKv`（`WalkWithPrefix`）。它先扫 `CollectionMetaPrefix+"/"`（旧格式），把每条解码为集合；再扫 `CollectionInfoMetaPrefix+"/"`，按前缀里的库 ID 把新格式集合放进对应 `collectionsByDB[dbID]`。`decodeCollection` 判定子键是否分存：若是，就把集合上的 `Partitions`/`Fields`/`StructArrayFields`/`Functions` 清空，把集合放进 `targets[collectionID]`。然后 `attachRecoveryChildMetadata` 用 `errgroup` 并发扫四个前缀——`PartitionMetaPrefix`、`FieldMetaPrefix`、`StructArrayFieldMetaPrefix`、`FunctionMetaPrefix`——每个条目按路径里的 collection ID 归并到目标集合。

### 第十二步：扫描后的尾部

所有库的集合挂完子键后，`reload` 调 `rebuildAvailableCollectionCountLocked()` 重新按库统计可用集合数。再遍历所有 `collID2Meta`，对 `Available()` 或 `CollectionRestoring` 的集合收集 `VirtualChannelNames`，交给 `channel.RecoverPChannelStatsManager(vchannels)` 重建物理通道统计。最后 `catalog.ListFileResource` 取文件资源清单与版本号，填充 `fileResourceName2Meta` 与 `fileResourceID2Meta`，设置 `fileResourceVersion`，置数据库数指标，写 `RootCoord meta table reload done` 日志。`NewMetaTable` 之后还调用 `refreshPrivilegeGroupCount` 恢复权限组计数。

### 第十三步：墓碑与迁移

`loadCollectionFromDb` 先取 key 所在的值：`Load` 出错按原样返回（兼容路径要区分缺失 key 与 IO 错误）；`IsTombstone(collVal)` 为真直接报 `ErrCollectionNotFound(collectionID, "tombstone")`——这是旧版本删除集合时把值写成 3 字节墓碑标记的兼容处理。`ListDatabases` 同样跳过 `IsTombstone(val)` 的条目。`SuffixSnapshotTombstone = []byte{0xE2, 0x9B, 0xBC}`，`ConstructTombstone()` 复制它、`ComposeSnapshotKey(prefix, key, sep, ts)` 拼老快照键。新的删除路径不再写墓碑标记：`buildDropCollectionKeys` 直接把子键与主键列入 `Remove`，`commitFallback` 保证主键最后删。

### 第十四步：部分删除、恢复态与 `ddLock` 之外

`DropCollection` 先在 `ddLock.RLock` 下读集合、把 `State` 改成 Dropping 的克隆交给 `catalog.AlterCollection`（不阻止别的集合的 catalog 写，只要不与分区 GC 冲突）；返回后再在 `ddLock.Lock` 下替换 `collID2Meta` 并减计数、`RemoveVChannel`。如果这一步的 `AlterCollection` 失败，内存仍旧不变。`CompleteRestoreCollection` 用于 Restoring → Created，先 `catalog.AlterCollection(..., MODIFY, ...)`，成功后 `setCollectionLocked(clone)`。`RemoveCollection` 的 `catalog.DropCollection` 用只带必要字段的 `newColl`（含 `Aliases`），让 `buildDropCollectionKeys` 能删掉三代别名键。

### 第十五步：etcd 适配层的语义

`etcdKV` 实现 `kv.TxnKV` 与 `kv.WatchKV`，字段只有 `client`、`rootPath`、`requestTimeout`。`GetPath(key)` 用 `util.GetPath(rootPath, key)`。`Save` 单键 put；`MultiSaveAndRemove` 是事务接口：把 saves 与 removals 组成 `[]Op` 后一次 `Commit()`。`MaxTxnOps()` 返回 `MetaStoreCfg.MaxEtcdTxnNum`，注释说明它每次读最新配置，不重建 store。`MultiSaveAndRemoveWithPrefix` 与 `MultiSaveAndRemoveKeysAndPrefixes` 分别处理前缀删除与混合删除，后者让 `commitAtomic` 能把精确删除和前缀删除放进同一个 `clientv3.Txn`。`SaveBytesWithLease` 与 put 的租约变体是给会话等有 TTL 的键用的，rootcoord 元数据不用租约。

### 第十六步：新建分区与新建别名的单键写入

`Catalog.CreatePartition` 先 `loadCollection` 取集合判断 `partitionVersionAfter210`：新版本直接 `BuildPartitionKey` → `MarshalPartitionModel` → `proto.Marshal` → `Txn.Save` 单一键，不再改写集合主键；旧版本才把分区 ID、名、创建时间追加到集合旧值再重写整个 `CollectionInfo`。`Catalog.CreateAlias` 在一个 `MultiSaveAndRemove` 里写新键 `BuildAliasKeyWithDB` 并删两个旧键；`AlterAlias` 直接复用它。这是「同一类逻辑在持久化层按版本分两条路」的例子：老表结构里分区内嵌集合值，新表结构里分区独立成键，所以划分到哪一个键里不能混用。

<figure class="wiki-viz" data-viz="milvus-mt-flow" data-kind="flow-chart" data-title="元数据写入：原子事务与分块回退的两条路"></figure>

## 一次操作里数据怎么变

看一次「建集合落盘 → 写失败 → 重试」的往返。

**写之前的形状**：`MetaTable.AddCollection` 拿到模型的 `Clone`。读锁下查 `collID2Meta[id]`，无记录。catalog 通过接口调 `createCollection`：`buildCollectionKV` 拼出 `root-coord/database/collection-info/<dbID>/<collID>` 与一段 `CollectionInfo` 字节；`buildCreateCollectionChildKvs` 拼出 `partitions/<collID>/<partID>`、`fields/<collID>/<fieldID>`、`struct-array-fields/...`、`functions/...` 等若干键，值各自是 protobuf。假设一共 12 个操作：9 个 Save + 1 个 CommitSave（集合主键），再加 2 个别的子键。

**事务决策**：`txn.Commit` 计算 total=12，`MaxTxnOps()` 若为 128，`12 ≤ 128`，走 `commitAtomic`。所有操作合成一次 `MultiSaveAndRemove`。在 etcd 侧 translate 成一次 `clientv3.Txn().If().Then(ops...).Commit()`。成功返回后，etcd 里键值与内存模型逐字段对应——这一次没有任何部分成功的中间态对外可见。

**若 etcd 侧返回错误**：`executeTxn` 把错误包成 `merr.WrapErrIoFailedErr` 上抛；`catalog.CreateCollection` 原样返回。`AddCollection` 直接把那错误返回给 ack 回调。内存完全没动：`collID2Meta` 没有该 ID、`names` 没有该名字、计数不变、视图无该集合。下一次回调重试进来时 catalog 写入幂等覆盖。

**若操作数超阈值**：例如 200 个操作而 `MaxTxnOps=128`，total=200>128，走 `commitFallback`。`flushNonCommitOps` 把 199 个非提交操作按记录顺序分块，逐批 `MultiSave`；随后主键 `CommitSave` 作为一个 `MultiSaveAndRemove` 提交。如果在第一批之后就崩了：等值 `CollectionInfo` 主键尚未写入，重启的 `ListCollectionsForRecovery` 看不到集合键、这些孤儿孩子键不会被挂到集合上；`names` 没有它，`collID2Meta` 没有它。

**重启后重新对上**：若写成功，重启时的 `ListCollectionsForRecovery` 会先在 `CollectionInfoMetaPrefix+"/"` 下扫到这条主键，把 protobuf 解码成集合模型，再把 `partitions/`、`fields/` 等前缀下的子键按 collectionID 挂回它的 `Partitions`、`Fields` 数组；`reload` 为它建 `partitionName2ID`、插 `names`、给 `generalCnt` 加一分片乘分区。这是从键的路径解析出归属、再把值拼回对象树的过程，与写入时的拆开恰好对称。

**若操作数超过事务上限但带 `Require` 谓词**：`Commit` 检测到 `b.require` 非空，直接走 `CommitWithoutFallback`。它不拆批：`len(b.ops) > limit` 时返回 `atomic composite update needs N ops but the transaction limit is M`，什么都不写。谓词与 ops 绑定，拆批提交无法让它保持语义。

**重启时怎么变回去**：新进程里 `NewMetaTable` 调 `reload`：闸门先清空内存、`names`、`aliases`；`ListDatabases` 读回库；`ListCollectionsForRecovery` 扫旧前缀、新前缀，并并发扫四个子键前缀；对每个集合 `setCollectionLocked`、补 `partitionName2ID`、条件性地插 `names`、累加 `generalCnt` 与文件资源计数；`ListAliases` 填 `aliases`；`RecoverPChannelStatsManager` 重建渠道统计；`ListFileResource` 恢复文件资源视图。恢复后各 map 中的值与 etcd 里的键值表一致——若磁盘上的表被外部改动过（例如旧实现的墓碑标记），恢复过程会跳过它、把它当成不存在。

## 关键取舍

**内存视图与权威表分开。** MetaTable 的每个字段都是从 KV 表重建出来的投影；RootCoord 的 DDL 逻辑只跟内存视图交互，但内存视图在写失败时不改。好处是运行期读路径不访问 etcd（快），重启时又以表为准（对）；代价是代码里必须时刻遵守「先写表、后写内存」的顺序，每个写方法都要手工保证。

**单事务与分块回退的选择是按后端的实际上限定的。** tiKV 的事务上限大，就能把 200 个操作装进一个 txn；etcd 上限小，同样的写入自动改为「非提交操作按序分块 + 主键最后提交」的可见性标记模式。好处是一套 `txn.Commit` 兼容两种后端；代价是 etcd 上的超限集合创建不是原子的：中途崩溃会留下主键未写的孤儿键，需要重启后的恢复逻辑和重试覆盖它们。

**加锁范围尽量小。** `AddCollection` 的两次读锁检查只护内存临界区，`catalog.CreateCollection` 在锁外跑。好处是 catalog 的慢 IO 不阻塞其他集合的读写；代价是必须做「锁内再查一次」的 double-check，以及依赖上层资源键锁来串行化同一集合的并发写。

**保留旧路径、旧墓碑而不是强制迁移。** 旧版本写下的 `root-coord/collection/<id>`、`root-coord/collection-alias/<name>`、3 字节墓碑标记在新恢复路径都被识别。好处是升级不用停机迁移；代价是路径探测（先试探旧键、失败再走新键）与墓碑检查散布在 `loadCollectionFromDb`、`ListDatabases`、`CreateAlias` 等多处，每一处都要写对。

**持久化层不保存内存里的索引结构。** etcd 里只有主键与逐对象的子键，没有 `names`、`aliases`、`partitionName2ID`、`generalCnt`、`collViews` 这些派生结构。它们在 `reload` 中重新算出。好处是表结构稳定、写入量小；代价是启动恢复要做数次前缀扫描和一次全量归并。

**`Update` 只认识 `CollectionEntry`。** 当前 `Catalog.Update` 对非 `CollectionEntry` 的 action 直接返回内部错误。复合事务的机会不是对所有写路径都开放——当前的 `CreateCollection`/`DropCollection` 用了它，分区、别名的创建仍是各自的单键/双键事务。

## 边界与常见误解

**误解一：MetaTable 就是 etcd 里那棵树的镜像。** 不完全是。`collViews`/`dbViews`、`names`/`aliases`、`partitionName2ID`、`generalCnt`、计数都不在 etcd 里；它们由内存计算，重启时重算。一致性靠恢复逻辑保证，而不是逐字段存储。

**误解二：写入失败会回滚内存。** 内存不是「回滚」，而是根本还没动。`AddCollection`、`CompleteRestoreCollection`、`markCollectionDropping`、`DropAlias` 的顺序都是「catalog 成功再改内存」，所以失败时内存保持旧值。`MetaTable` 没有事务性的回滚步骤。

**误解三：复合写要么全成要么全不成。** 只有在 `len(ops) ≤ MaxTxnOps` 的原子路径如此。超限后进入 `commitFallback`：非提交操作先按块写入，主键最后提交。中途失败会在 etcd 留下孩子键，但主键未提交，恢复时不会把它们当成完整集合；重试会覆盖。

**误解四：etcd 上所有键都是同一套结构。** 不是。旧版集合键 `root-coord/collection/<id>` 与新版的 `root-coord/database/collection-info/<dbID>/<collID>` 并存；旧版分区内嵌在集合值里，新版分区独立成键（`partitionVersionAfter210` 判定）；旧版别名键有两种。恢复代码同时处理新旧。

**误解五：旧墓碑标记还是现在的删除方式。** 不是。新代码用 `Remove` 删键；只有 legacy suffix-snapshot 删除时会写 3 字节 `0xE2 0x9B 0xBC` 墓碑。`IsTombstone`、`SuffixSnapshotTombstone`、`ConstructTombstone` 是为兼容这些旧值而留的。

**误解六：`MetaTable.reload` 只读集合。** 不。它还要读数据库、别名、文件资源、重建 `generalCnt` 与可用计数、调用 `RecoverPChannelStatsManager` 重建物理通道统计、重新统计权限组。集合只是其中最大的一块。

**误解七：写入顺序可以任意，因为都是前缀分开的。** 不行。同 kind 的非提交操作会按记录顺序分块，跨 kind 的顺序保持原序；注释明确说随机 map 迭代会破坏先删后存同一键的正确性。`commitAtomic` 的注释也承认它只有在一个 `Update` 内对同一键同时 Save 与 Remove 时才会出问题，而当前没有调用方这样做。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/rootcoord/meta_table.go` | `MetaTable` / `NewMetaTable` / `reload` / `AddCollection` / `RemoveCollection` / `markCollectionDropping` | 内存视图与重建顺序 |
| `internal/rootcoord/root_coord.go` | `initMetaTable` / `initKVCreator` | 启动时选择存储后端并加载 MetaTable |
| `internal/metastore/kv/rootcoord/rootcoord_constant.go` | `CollectionInfoMetaPrefix` / `PartitionMetaPrefix` / `SuffixSnapshotTombstone` | 路径前缀与旧墓碑常量 |
| `internal/metastore/kv/rootcoord/kv_catalog.go` | `BuildCollectionKey` / `buildCollectionKV` / `buildCreateCollectionChildKvs` / `buildDropCollectionKeys` / `CreateCollection` / `CreatePartition` / `CreateAlias` | 键构造、值编码与各元数据的写路径 |
| `internal/metastore/kv/rootcoord/update.go` | `Update` | 复合写组装为 Builder 操作 |
| `internal/metastore/kv/rootcoord/recovery_loader.go` | `ListCollectionsForRecovery` / `attachRecoveryChildMetadata` | 一次前缀扫描 + 四路并发归并子键 |
| `internal/metastore/kv/txn/builder.go` | `Builder` / `CommitSave` / `CommitRemove` / `Require` | 操作记录与提交标记 |
| `internal/metastore/kv/txn/commit.go` | `Commit` / `commitAtomic` / `commitFallback` | 原子或分块的提交决策 |
| `internal/kv/etcd/etcd_kv.go` | `etcdKV.MultiSaveAndRemove` / `LoadWithPrefix` / `WalkWithPrefix` / `MaxTxnOps` | etcd 事务、前缀读与上限来源 |

## 参考

- [Milvus 源码：kv rootcoord catalog](https://github.com/milvus-io/milvus/tree/master/internal/metastore/kv/rootcoord)：路径构造、protobuf 编码、恢复加载器与复合更新。
- [Milvus 源码：txn builder/commit](https://github.com/milvus-io/milvus/tree/master/internal/metastore/kv/txn)：组合事务的原子与分块两路。
- [Milvus 源码：etcd kv 适配](https://github.com/milvus-io/milvus/blob/master/internal/kv/etcd/etcd_kv.go)：`TxnKV` 的 etcd 实现与事务上限。
- [Milvus 源码：meta_table.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/meta_table.go)：`reload` 的重建顺序与内存视图。

## 与主核 / AI 的关系

主核（`engine/db/`）若要把元数据交给外部 KV 存储，这份机制给出四条经验：

1. **持久化用「先子后主」的可见性标记。** 大对象拆成子键写入时，把主键留到最后；恢复只认主键在不在，孤儿键天然被忽略，重试时被覆盖。
2. **内存是投影，重建时清空再扫描。** 所有派生索引（名字、分区名、计数）不落盘，启动时从权威键重算；避免磁盘上的缓存与真实表不一致。
3. **后台存储的能力决定提交策略，而非写死阈值。** 上层通过 `MaxTxnOps()` 询问上限，小上限后端回退到有序分块；带前提条件的写永不拆批。
4. **旧格式的兼容集中在一处。** 新旧路径、墓碑标记、内嵌 vs 独立分区的版本判断都收在 catalog 里，上层 MetaTable 不感知格式差异。
