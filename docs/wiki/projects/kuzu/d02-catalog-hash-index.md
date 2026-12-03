---
project: kuzu
feature: catalog-hash-index
title: Catalog 版本链与主键哈希索引的本地覆盖
page_type: feature
schema_version: 1
refs:
  - path: src/include/catalog/catalog_set.h
    symbols: [CatalogSet, traverseVersionChainsForTransactionNoLock, INTERNAL_CATALOG_SET_START_OID]
  - path: src/include/catalog/catalog.h
    symbols: [Catalog, createTableEntry, getTableCatalogEntry]
  - path: src/include/storage/index/hash_index.h
    symbols: [OnDiskHashIndex, PERSISTENT_SLOT_CAPACITY, lookupInPersistentIndex]
  - path: src/include/storage/index/hash_index_header.h
    symbols: [HashIndexHeaderOnDisk, nextSplitSlotId]
---
## 一句话职责

用目录条目的事务版本链保护 DDL 可见性，用本地增删改覆盖持久化哈希索引，让主键查找在未提交状态下也正确。

## 机制是什么

Kùzu 的 catalog 只有 16 文件、1752 行，但它是 DDL 与查询绑定的中枢。`Catalog` 对外提供表、序列、类型、索引、函数/宏五类条目的增删改查，所有方法都要求显式传入 `Transaction*`——**目录访问必须带事务上下文，这是硬契约**。

`CatalogSet` 是条目的容器，内部是 `case_insensitive_map_t<std::unique_ptr<CatalogEntry>> entries`，配 `shared_mutex`。它有三个关键设计：

1. `traverseVersionChainsForTransactionNoLock` —— 按事务可见性遍历条目版本链。注释里提到 `getCommittedEntryNoLock`，表明同一条目名可以挂多个版本，读事务只看到已提交版本。
2. `INTERNAL_CATALOG_SET_START_OID = 1LL << 63` —— 内部目录（系统表/序列）的 OID 从 2^63 起步，避免与用户表冲突；`isInternal()` 直接看 `nextOID >= INTERNAL_CATALOG_SET_START_OID`。
3. `friend class storage::UndoBuffer` —— 撤销缓冲直接操作目录集，DDL 的回滚由 undo 记录完成。

`HashIndex` 是主键索引的持久化入口。类注释完整描述了它的两段式结构：**persistent storage（磁盘索引文件） + local storage（事务本地层）**；所有查找/删除/插入先走本地层，必要时才进持久层。

## 怎么实现的

`HashIndex::lookupInternal` 的注释把三种本地状态说清楚：先 `localStorage->lookup(key, result, isVisible)`；返回 `KEY_DELETED` 直接 false，`KEY_FOUND` 直接 true，`KEY_NOT_EXIST` 才 `lookupInPersistentIndex`。读事务跳过本地层，写事务先本地后持久。`deleteInternal` 只在本地标记删除，不查持久层；`insertInternal` 先查本地与持久，不存在才追加到本地插入并从本地删除集移除——这是典型的「写时覆盖、提交时合并」。

索引头 `HashIndexHeaderOnDisk` 存 `nextSplitSlotId`、`numEntries`、`firstFreeOverflowSlotId`、`currentLevel`；内存版 `HashIndexHeader` 额外缓存 `levelHashMask` 与 `higherLevelHashMask`。`incrementLevel()` 把 currentLevel 加 1、nextSplitSlotId 归零、两个 mask 按 `(1 << level) - 1` 重算；`incrementNextSplitSlotId()` 在当前 level 的最后一个 slot 之后触发升级。注释解释 `firstFreeOverflowSlotId` 是分裂时回收的空闲溢出槽链的头，分配时优先复用。`PERSISTENT_SLOT_CAPACITY` 由 `getSlotCapacity<T>()` 决定，并用 `static_assert` 约束 `DiskArray<Slot<T>>::getAlignedElementSize()` 落在槽字节容量的一半到一倍之间。

`OnDiskHashIndex` 接口提供 `checkpoint`、`checkpointInMemory`、`rollbackInMemory`、`rollbackCheckpoint`、`bulkReserve`、`reclaimStorage`、`tryLock`/`adoptLock`——把生命周期操作显式列出来。

`Catalog::createTableEntry` / `dropTableEntry` / `alterTableEntry` 在事务内改目录，`CatalogSet::createEntry` / `dropEntry` / `alterTableEntry` 负责版本链操作，`UndoBuffer::createCatalogEntry` 记录回滚所需信息。

## 关键取舍

**源码事实：** `CatalogSet` 的 `INTERNAL_CATALOG_SET_START_OID = 1LL << 63`；`traverseVersionChainsForTransactionNoLock` 是 private 静态函数；`HashIndex::lookupInternal` 三态处理本地查找；`incrementNextSplitSlotId` 到达当前 level 末端时 `incrementLevel()`。

**架构推论：** 版本链 + 显式事务参数让 DDL 具备快照隔离语义：并发读事务看到旧版本目录，写事务在新版本上工作，冲突由目录层处理。

**架构推论：** 本地覆盖让主键索引的写不阻塞读——未提交的插入/删除只存在于事务本地层，持久索引保持一致快照；提交时才合并，避免索引半成品被读到。

**架构推论：** 内部 OID 从 2^63 起步是用地址空间换「无需额外标记位」的简洁性，代价是 OID 解释依赖一个有符号常量。

**而有一处主核明显更强：`engine/db/` 的 catalog 把目录元数据与 `pg_catalog` 风格的可查询视图打通，agent 能直接查询表/索引/函数定义；Kùzu 的 `Catalog` 只是 C++ 接口，没有对外暴露的目录视图，agent 想知道有哪些索引只能调用 API 或读源码。** Kùzu 的增益是本地覆盖与版本链的高并发 DDL，主核的增益是目录可查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/catalog/catalog_set.h` | `CatalogSet` | 目录条目版本链 |
| `src/include/catalog/catalog.h` | `Catalog` | 五类条目 CRUD |
| `src/include/storage/index/hash_index.h` | `HashIndex` | 主键索引本地覆盖 |
| `src/include/storage/index/hash_index_header.h` | `HashIndexHeader` | split 与 mask 状态 |

## 参考

- [Kùzu 源码：hash_index.h](https://github.com/kuzudb/kuzu/blob/master/src/include/storage/index/hash_index.h)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)
- [Linear Hashing 论文](https://dl.acm.org/doi/10.1145/319628.319634)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 catalog 与 `pg_catalog` 风格视图打通，agent 可以查询表、索引、函数定义；Kùzu 用 `CatalogSet` 版本链 + `HashIndex` 本地覆盖实现高并发 DDL 与主键查找，但没有对外的目录视图。主核有一处明显更强：**目录可查询性**——agent 可以直接「问」数据库当前 schema，而不是调用 C++ API。

对 agent 工程的启示有五条。其一，**版本链保护共享元数据**：并发读看到旧版本，写在新版本上工作。其二，**本地覆盖隔离未提交改动**：写事务的索引改动不污染读快照。其三，**用地址空间换简洁**：内部 OID 从 2^63 起避免冲突。其四，**生命周期操作显式列接口**：`OnDiskHashIndex` 把 checkpoint/rollback/lock 都摆出来。其五，**元数据要可查询**：主核的 `pg_catalog` 优势提醒我们，agent 的 schema 推理依赖可查询的元数据面。
