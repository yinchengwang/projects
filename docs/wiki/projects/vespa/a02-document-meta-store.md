---
project: vespa
feature: document-meta-store
title: 本地文档 ID 与元数据存储
page_type: feature
schema_version: 1
refs:
  - path: searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h
    symbols: [DocumentMetaStore, GidToLidMapKey, LidGidKeyComparator, LidAllocator, MetadataStore, RawDocumentMetadata, getFreeLid]
---
## 一句话职责

用 `DocumentMetaStore` 在本地维护 lid 到 gid 的双向映射与文档元数据，让内容节点能用紧凑本地 ID 引用全局文档。

## 机制是什么

内容节点需要两套 ID：**全局文档 ID（gid）**跨节点唯一、随文档走；**本地文档 ID（lid）**是节点内的紧凑下标，用于索引和属性向量。源码 docstring 定义这个类「provides a storage of <lid, metadata> pairs ... and mapping from lid -> metadata (including gid) and gid -> lid」。它同时继承 `DocumentMetaStoreAttribute`、`DocumentMetaStoreAdapter`、`IBucketizer`、`IDocumentIdProvider`——**一个组件同时承担元数据仓储、适配接口、桶归属和文档 ID 提供四个角色**。

关键取舍是**用紧凑 lid 当索引键、用 B 树维护 gid→lid 反向索引**：`MetadataStore` 是 `TypeStableVectorBase<RawDocumentMetadata>`（按 lid 直接下标），反向映射 `TreeType` 是 `BTree<GidToLidMapKey, BTreeNoLeafData, NoAggregated, const KeyComp&>`，比较器 `LidGidKeyComparator` 把 lid 映射回元数据来比较 gid。正向 O(1)、反向 O(log n)。

## 怎么实现的

`DocumentMetaStore.h`（353 行）里 `LidAllocator _lidAlloc` 负责分配/回收本地文档 ID；`getFreeLid()` / `peekFreeLid()` 两个入口分别消费和窥探空闲 lid。`DocumentIdStore` 是 `ArrayStore<char, EntryRefT<19>, TypeMapper>`，文档 ID 字符串以 EntryRef 间接存放，配套的 `_docid_bytes` 与原子镜像 `_docid_bytes_stats` 分别服务精确记账与并发读取统计。B 树的写入用单一 `Iterator _gid_to_lid_map_write_itr`，源码注释写明「Iterator used for all updates」——**把写串行化在一个迭代器上**，避免 B 树并发写。

内存治理是这套组件的重点：`array_store_alloc_grow_factor = 0.2`、`array_store_grow_factor = 1.03`、`array_store_max_type_id = 400` 控制 ArrayStore 的增长与类型分桶；`before_inc_generation` / `reclaim_memory` / `consider_compact_gid_to_lid_map` / `compact_docid_store` 把回收挂到 Vespa 的 generation 机制上——**读到旧代际的线程不会踩到被回收的内存**。另有 `_shrinkLidSpaceBlockers` 原子计数，阻止在有并发读者时收缩 lid 空间。

## 关键取舍

**源码事实：** `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h`（353 行）中 `class DocumentMetaStore final : public DocumentMetaStoreAttribute, public DocumentMetaStoreAdapter, public search::IBucketizer, public search::IDocumentIdProvider`，docstring「provides a storage of <lid, metadata> pairs」。字段 `MetadataStore _metadataStore`（`TypeStableVectorBase<RawDocumentMetadata>`）、`TreeType _gidToLidMap`（`BTree<GidToLidMapKey, ..., const KeyComp&>`）、`LidAllocator _lidAlloc`、`DocumentIdStore _docid_store`。`array_store_grow_factor = 1.03`，有 `consider_compact_gid_to_lid_map()` / `compact_docid_store()` / `reclaim_memory()` / `_shrinkLidSpaceBlockers`。

**架构推论：** 正向用数组、反向用 B 树，是「热点路径 O(1)、管理路径 O(log n)」的典型取舍。

**架构推论：** 单一写迭代器 + generation 回收，让「一个写线程、多读线程无锁」成立——**与 HNSW 索引用同一套 generation 纪律**。

**架构推论：** 文档 ID 字符串走 ArrayStore 间接，说明**变长字段不放进行式元数据**，否则 lid 直接下标会退化。

**架构推论：** 1.03 的温和增长因子说明**内存平滑优先于峰值性能**，适合长时间在线服务。

**而有一处主核明显更强：** 主核有 MVCC 快照与 `pg_locks` / `pg_stat_activity.wait_event_type` 可观测等待关系；Vespa 这里靠 generation guard 保证安全，**但没有「谁在等哪个 lid 空间收缩」这种可查询的锁/等待视图**。

对 agent 的启示有五条。其一，**内外两套 ID 分离**：对外稳定 ID、对内紧凑下标。其二，**反向索引用 B 树、正向用数组**，按访问频率选结构。其三，**变长数据间接存储**避免污染定长热路径。其四，**世代回收要配套 blocker**，并发收缩不能裸奔。其五，**等待关系要可观测**，否则线上排查只能靠猜。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `DocumentMetaStore` | 四类接口合一的元数据仓储 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `MetadataStore` / `RawDocumentMetadata` | lid→元数据的直接寻址数组 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `TreeType` / `GidToLidMapKey` / `LidGidKeyComparator` | gid→lid 反向 B 树 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `LidAllocator` / `getFreeLid` | 本地 ID 分配 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `DocumentIdStore` / `array_store_grow_factor` | 变长 ID 的间接存储与增长策略 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `reclaim_memory` / `_shrinkLidSpaceBlockers` | 世代回收与收缩阻塞 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa Proton 架构文档](https://docs.vespa.ai/en/proton.html)
- [PostgreSQL MVCC 与锁可见性](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

`DocumentMetaStore` 与主核在「**稳定外部标识与紧凑内部地址如何映射**」这个问题上同构——前者对应 lid/gid，后者对应堆表 TID 与索引键。

**gid→lid vs TID→堆行：** `BTree<GidToLidMapKey, ...>` 是反向索引；主核的 B-tree 索引把键映射到 TID，再由 TID 定位堆行——**索引键、内部地址、用户标识三者分层**同构。

**generation 回收 vs MVCC 快照：** `reclaim_memory` 只回收最老读者不再需要的代际；主核的 VACUUM 只回收所有快照都看不到的死元组——**「读者代际决定回收边界」是同一条纪律**。

**单一写迭代器 vs WAL 串行化：** `_gid_to_lid_map_write_itr` 把 B 树写串行化；主核用 WAL 把修改顺序串行化——**写路径串行、读路径并发**。

**变长 ID 间接 vs TOAST：** `DocumentIdStore` 把字符串放 ArrayStore，元数据只持 EntryRef；主核把大字段搬到 TOAST 表、元组里留指针——**定长热路径不放大字段**。

**而有一处主核明显更强：** 主核有 `pg_locks` / `pg_stat_activity.wait_event_type` 能回答「谁在等什么」；Vespa 的 `_shrinkLidSpaceBlockers` 只是计数器，**没有等待者身份、等待原因的查询接口**。

对 agent 的启示有五条。其一，**外部 ID 与内部地址分离**，内部地址要可复用且紧凑。其二，**变长负载要旁路与间接**。其三，**世代/快照决定回收边界**，这是在线系统的通用纪律。其四，**写串行、读并发**。其五，**阻塞计数器之上还要有可观测的等待视图**。
