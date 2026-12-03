---
project: arangodb
feature: rocksdb-collection
title: RocksDB 文档集合与列族映射
page_type: feature
schema_version: 1
refs:
  - path: arangod/RocksDBEngine/RocksDBCollection.cpp
    symbols: [RocksDBCollection, insertDocument, lookupDocumentVPack]
  - path: arangod/RocksDBEngine/RocksDBColumnFamilyManager.cpp
    symbols: [RocksDBColumnFamilyManager, get]
---
## 一句话职责

把一个逻辑文档集合映射到 RocksDB 的多个列族，用 `LocalDocumentId` + `RevisionId` 双标识完成文档的插入、查找、更新与删除，并把写操作登记进事务的 WAL 追踪。

## 机制是什么

**ArangoDB 的文档存储不是「一个集合一张表」，而是「一个集合多个列族」。** `RocksDBColumnFamilyManager`（`arangod/RocksDBEngine/RocksDBColumnFamilyManager.cpp`）用固定数组 `_internalNames` / `_externalNames` / `_handles` 管理 11 个列族：`default`、`Documents`、`PrimaryIndex`、`EdgeIndex`、`VPackIndex`、`GeoIndex`、`FulltextIndex`、`ReplicatedLogs`、`ZkdIndex`（为兼容保留的旧名）、`MdiPrefixed`、`VectorIndex`。`get(Family)` 把枚举转成数组下标返回 handle，`initialize()` 把 Definitions 位置的内部名替换为 RocksDB 默认列名。**「按用途分列族」让不同索引类型可以独立配置压缩、bloom 与 compaction，又不破坏共享 WAL 的原子性**。

**文档的物理标识与逻辑修订号是两套系统。** `generateDocumentId(LogicalCollection const&, RevisionId)` 在 `RocksDBCollection.cpp` 里决定 `LocalDocumentId`：按集合配置可能由 `RevisionId` 派生（`LocalDocumentId::create(revisionId)`），也可能独立生成。文档的 `_key` 在主键索引中映射到 `LocalDocumentId`，`RevisionId` 则是用户可见的 `_rev`（HLC 时间戳）。`RocksDBKey::documentId(slice)` 从 rocksdb key 尾部 8 字节解出 `LocalDocumentId`；索引键尾部同样携带它（`indexDocumentId` / `edgeDocumentId`）。**「内部稳定 ID + 外部逻辑版本」让索引只需引用 8 字节 ID，而不是变长的 `_key`**。

**文档正文以 VelocyPack 原样存储。** `lookupDocumentVPack(trx, token, cb, ...)` 用 `LocalDocumentId` 到 Documents 列族取出值，回调拿到的就是 VelocyPack slice；`insertDocument` / `removeDocument` / `updateDocument` 走 `RocksDBTransactionMethods` 的 `GetForUpdate`、`PutUntracked`、`SingleDelete`。注意用的是 `SingleDelete` 而非普通 `Delete`：**它针对「同一 key 只被 Put 一次」的场景，能更快消除 tombstone，但要求严格配对**。

**每次修改都穿过 savepoint。** insert/update/remove 的公开入口（`insert(trx, indexesSnapshot, savepoint, newRevisionId, newDocument, options)`）先 `savepoint.prepareOperation(newRevisionId)`，内部再 `prepareOperation` / `trackInsert` / `trackRemove`，最后 `savepoint.finish(newRevisionId)`。`RocksDBLogValue::TrackedDocumentInsert/Remove` 把 `LocalDocumentId` 与 revision 编进 WAL log value。**「savepoint 把索引更新、元数据调整、WAL 追踪绑成一个操作」是集合写入不变量的核心**。

**集合元数据与文档数据分离。** Definitions 列族存集合定义、索引定义、计数等；Documents 列族只存文档正文。集合的 `adjustNumberDocuments(seq, revisionId, diff)` 走单独的元数据路径，配合 `RocksDBMetaCollection` 做计数修正。恢复时通过 timeline 与 revision 重新对齐计数。**「数据面与控制面分列族」让计数修复不必扫描全部文档**。

## 怎么实现的

**`RocksDBCollection::insertDocument` 的写入序列。** 先断言 key 包含目标 `LocalDocumentId`，用 `GetForUpdate` 检查同 key 是否已存在；若存在则按 `OperationOptions` 决定报冲突还是覆盖。然后 `PutUntracked` 把 VelocyPack 文档写进 Documents 列族，`operationOptions` 里的 `waitForSync` 决定是否显式同步。`TRI_IF_FAILURE("RocksDBCollection::insertFail1/2")` 等故障注入点在关键步骤前后。**「先查后写 + 显式故障点」让冲突与注入测试都落在同一条路径上**。

**`lookup` 的多态入口。** `lookupKey` / `lookupKeyForUpdate` 把 `_key` 解析成 `LocalDocumentId` 与 `RevisionId` 对；`lookupRevision` 只取修订号；`lookup(trx, token, cb, options, snapshot)` 按 token 直接读文档。带 snapshot 参数的重载用于恢复与复制一致性读。**「同一查找逻辑支持「读自己写」与快照读两种可见性」靠 transaction methods 选择不同 ReadOptions**。

**列族的初始化发生在引擎启动时。** `RocksDBEngine.cpp` 构造 `cfFamilies`，为 `Definitions`、`Documents`、`PrimaryIndex`、`EdgeIndex`、`VPackIndex`、`GeoIndex`、`FulltextIndex`、`ReplicatedLogs`、`MdiIndex`、`MdiVPackIndex`、`VectorIndex` 逐个添加 descriptor，再 `set(family, cfHandles[i])`。`_internalNames[Definitions]` 被改写成 default 列名，因为 Definitions 复用 default CF。**「列族布局在建库时固定」意味着新增索引类型需要迁移路径，不能动态创建任意 CF**。

**`_key` 到物理 key 的编码。** `RocksDBKey::constructDocument(objectId, docId)` 把集合 objectId 与 `LocalDocumentId` 编成固定 16 字节键；主键索引键则形如 objectId + `_key` 字符串 + docId。`RocksDBComparator` 按 key 类型做定制比较，使同一 CF 内不同类型键能有序共存。**「键编码与比较器是一对」——索引前缀扫描的正确性依赖两者严格一致**。

**文档的 VelocyPack 内容直接可索引。** `insertDocument` 之后，各索引的 `insert` 回调用同一个 VelocyPack slice 提取 `_from`/`_to`、geo、全文等字段，写入各自 CF。索引更新与文档写入处在同一事务中，WAL 里既有文档记录也有索引记录。**「一次写入、多索引同步更新」由事务保证原子性，代价是每个索引都要解析一遍文档**。

## 关键取舍

**源码事实：** `RocksDBColumnFamilyManager.cpp` 定义 11 个列族名与 `_handles` 数组，`get(Family)` 按枚举取 handle；`RocksDBCollection.cpp` 中 `generateDocumentId` 决定本地 ID，`insertDocument`/`removeDocument` 使用 `GetForUpdate`/`PutUntracked`/`SingleDelete`，`RocksDBLogValue::TrackedDocumentInsert/Remove` 记录 WAL log value；`RocksDBKey::documentId` 从 key 尾部解出 8 字节 ID。

**架构推论：** 「按用途分列族」让不同索引类型有独立调优空间，同时共享一个 WAL 保证跨列族原子写。

**架构推论：** 「LocalDocumentId 与 RevisionId 分离」让索引键短小固定，而用户可见版本保持逻辑语义。

**架构推论：** 「SingleDelete 要求严格配对」把正确性责任推给上层 savepoint，换来更少的 tombstone 堆积。

**架构推论：** 「savepoint 统一追踪文档、索引与计数」使 WAL 记录可重放且可检测不一致，但增加了写入路径的层数。

**而有一处主核明显更强：「catalog 驱动的 schema 校验」。** 主核 `engine/db/` 的 `catalog/catalog.c` 在 `catalog_create_table_locked` / `catalog_create_index_locked` 中集中管理列定义与索引定义，`query/exec_write.c` 在写入前经 catalog 解析列；`catalog_find_table` 在锁保护下查表。ArangoDB 的 `EdgeIndexDefinition::normalize` 甚至对用户建边索引直接返回 `TRI_ERROR_FORBIDDEN`（边索引由系统自动创建），schema 约束分散在集合与索引层。**主核「写入前按 catalog 校验类型」比「写入后靠索引回调解析」更早发现错误**——对 agent 的工具参数校验尤其重要。

对 agent 工程的直接价值有五条：**其一，「内部 ID + 外部版本」**——agent 的消息应用稳定内部 ID 引用，同时对外暴露逻辑版本；**其二，「按用途分桶」**——不同种类的数据分开存储/配置，但共享同一事务日志；**其三，「写操作绑定 savepoint」**——多步写入要有一个显式的原子边界；**其四，「值即序列化格式」**——VelocyPack 原样存储避免二次转换；**其五，「故障注入点内置于写路径」**——用可控失败验证冲突与回滚。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/RocksDBEngine/RocksDBCollection.cpp` | `RocksDBCollection / insertDocument / lookupDocumentVPack` | 文档 CRUD 与事务方法调用 |
| `arangod/RocksDBEngine/RocksDBColumnFamilyManager.cpp` | `RocksDBColumnFamilyManager / get` | 列族注册与 handle 查询 |
| `arangod/RocksDBEngine/RocksDBKey.cpp` | `documentId / indexDocumentId` | 物理键编码与 ID 提取 |
| `arangod/RocksDBEngine/RocksDBLogValue.cpp` | `TrackedDocumentInsert/Remove` | WAL 逻辑元数据 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [RocksDB Column Families](https://github.com/facebook/rocksdb/wiki/Column-Families)
- [ArangoDB 存储引擎文档](https://docs.arangodb.com/stable/components/arangodb-server/storage-engine/)

## 与主核 / AI 的关系

文档集合的列族映射与主核 `engine/db/` 的表/索引分层形成对照。

**其一，catalog 驱动 schema。** 主核 `catalog/catalog.c` 集中管理列与索引定义，`query/exec_write.c` 在写前校验；ArangoDB 的边索引甚至禁止用户创建，schema 职责分散在集合/索引层。

**其二，内部 ID 与主核 Rid。** `LocalDocumentId` 对应主核 `Rid`，都是索引引用的稳定短标识；主核 `btree_insert(bt, key, klen, rid)` 直接把 Rid 作为值。

**其三，事务 WAL 记录。** `wal_append_xid` 显式写 xid，ArangoDB 用 `RocksDBLogValue` 编码，能力相近但显式程度不同。

**其四，savepoint 与主核 xid 传参。** 主核要求 xid 显式传参，ArangoDB 的 savepoint 绑定在 `transaction::Methods` 上。

**其五，可观测性。** 主核 catalog 视图可查询，ArangoDB 的计数在 Definitions CF 里需专门读取。

**对 agent 的启示：** 用稳定内部 ID 引用实体、把多步写绑定到显式 savepoint，并在写入前完成 schema 校验。
