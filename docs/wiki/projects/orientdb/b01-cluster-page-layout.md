---
project: orientdb
feature: cluster-page-layout
title: Cluster 页内布局与位置映射
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java
    symbols: [OClusterPage, PAGE_SIZE, MAX_RECORD_SIZE, INDEX_ITEM_SIZE, MARKED_AS_DELETED_FLAG, POSITION_MASK, appendRecord, deleteRecord, getFreePosition, findHole, doDefragmentation, ENTRY_KIND_HOLE]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OPaginatedClusterV2.java
    symbols: [OPaginatedClusterV2, allocatePosition, createRecord, findNewPageToWrite, readRecord, getPhysicalPosition]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OClusterPositionMapV2.java
    symbols: [OClusterPositionMapV2, allocate, get, remove, update, getLastPosition]
---
## 一句话职责

把逻辑记录放进固定大小的页槽并维护 cluster position 到物理页的映射：`OClusterPage` 负责页内追加/删除/碎片整理，`OPaginatedClusterV2` 负责跨页分配与读写，`OClusterPositionMapV2` 维护 position 索引；不负责事务可见性、WAL 编码与索引。

## 机制是什么

OrientDB 的 cluster 是一组分页文件，记录按 position 编号，position 通过位置映射表找到物理页。`OClusterPage` 的常量把页布局写得很清楚：`PAGE_SIZE = OConfiguration.global().diskCachePageSize() * 1024`（默认页大小乘 1024），`INDEX_ITEM_SIZE = INT_SIZE + VERSION_SIZE`，`MAX_ENTRY_SIZE = PAGE_SIZE - PAGE_INDEXES_OFFSET - INDEX_ITEM_SIZE`，`MAX_RECORD_SIZE = MAX_ENTRY_SIZE - 3 * INT_SIZE`。页头依次是 next/prev 页指针、空闲链表头、空闲位置、空闲空间计数、条目数、索引数组长度、索引数组起点。

页尾的索引数组是「offset + version」条目，`MARKED_AS_DELETED_FLAG = 1 << 16` 与 `POSITION_MASK = 0xFFFF` 把 offset 与删除标志打包进一个 int：高 16 位标记删除，低 16 位是槽内位置。记录本身带 `3 * INT_SIZE` 的元数据（entry size、index、bytes length），版本另存于索引项。这种「页尾索引从后往前长、记录区从前往后长」的双向布局让索引定位是 O(1) 偏移。

`OPaginatedClusterV2` 在上层做跨页协调：`allocatePosition` 分配逻辑位置，`createRecord` 写记录，`findNewPageToWrite`/`findNextFreePageIndexToWrite` 找可写页，`getPhysicalPosition` 返回物理位置。`OClusterPositionMapV2` 用独立的 `.cpm` 文件维护 position→物理页偏移，`allocate`、`get`、`update`、`remove`、`getLastPosition` 是它的原语。

## 怎么实现的

`OClusterPage.appendRecord` 先取 `getFreePosition()` 与 `getPageIndexesLength()`，算出最后一个索引槽的位置 `computePointerPosition(indexesLength)`，再算 `entrySize = record.length + 3 * INT_SIZE`。若 `checkSpace(entrySize)` 失败直接返回 -1；若 `freePosition - entrySize` 会覆盖索引数组，则先看 `requestedPosition < 0` 时能否 `findHole(entrySize, freePosition)` 复用洞，否则返回 -1 让上层换页。

`deleteRecord` 不是真的抹掉字节，而是在索引项上打 `MARKED_AS_DELETED_FLAG`，同时更新空闲链表与空闲空间计数；`isDeleted` 靠标志判断。`doDefragmentation` 在碎片过多时压缩页内记录，`ENTRY_KIND_HOLE = -1`、`ENTRY_KIND_DATA = +1`、`ENTRY_KIND_UNKNOWN = 0` 三态描述槽位类型。

`OPaginatedClusterV2` 的 `createRecord` 会 `serializeRecord` 并 `calculateClusterEntrySize`，把记录切成 chunk 写入页；`readRecord`/`internalReadRecord` 反向组装。`getPhysicalPosition` 走 `OClusterPositionMapV2.get`，后者把 64 位 position 拆成页索引与页内偏移。`getLastPosition` 让追加分配能从末尾继续。

这套布局的代价是：删除只打标记，空间回收依赖 `doDefragmentation`；而 position 映射表本身也是分页文件，需要自己的 WAL 与缓存路径。

## 关键取舍

**源码事实：** `OClusterPage` 定义 `PAGE_SIZE`、`INDEX_ITEM_SIZE`、`MARKED_AS_DELETED_FLAG = 1 << 16`、`POSITION_MASK = 0xFFFF`、`ENTRY_KIND_HOLE/UNKNOWN/DATA`，`appendRecord` 在 `checkSpace` 失败或覆盖索引区时返回 -1 并尝试 `findHole`，`deleteRecord` 通过标志位删除，`doDefragmentation` 负责压缩。`OPaginatedClusterV2` 提供 `allocatePosition`/`createRecord`/`getPhysicalPosition`，`OClusterPositionMapV2` 提供 `allocate`/`get`/`getLastPosition`。

**架构推论：** 页尾索引与记录区相向生长，让定位是偏移计算而非搜索；删除标记化则把回收成本推迟到碎片整理。

**架构推论：** position 与物理位置分离，使记录在页间移动时 RID 不变——这是上层 RID 编址稳定的前提。

**架构推论：** 返回 -1 让上层换页，把「页满」决策交给跨页层，页内只管单页布局。

**而有一处主核明显更强：** 主核 `engine/db/` 的 storage/heap 与 pager 有明确的层级门禁（L1 只依赖 common、L2 禁依赖 query），OrientDB 的 cluster 页、位置映射与缓存耦合在同一 storage 包内，改动边界靠约定而非编译期检查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java` | `OClusterPage` | 页内记录槽管理 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java` | `PAGE_SIZE` / `MAX_RECORD_SIZE` / `INDEX_ITEM_SIZE` | 页布局常量 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java` | `MARKED_AS_DELETED_FLAG` / `POSITION_MASK` | 删除标志与槽位掩码 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/OClusterPage.java` | `appendRecord` / `deleteRecord` / `findHole` / `doDefragmentation` | 增删与碎片整理 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OPaginatedClusterV2.java` | `allocatePosition` / `createRecord` / `getPhysicalPosition` | 跨页分配与读写 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OClusterPositionMapV2.java` | `OClusterPositionMapV2` | position 映射表 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/cluster/v2/OClusterPositionMapV2.java` | `allocate` / `get` / `getLastPosition` | 映射表原语 |

## 参考

- [OrientDB 存储引擎文档](https://orientdb.com/docs/3.2/internals/Storage)
- [OrientDB 源码仓库](https://github.com/orientechnologies/orientdb)
- [PostgreSQL 页面布局文档](https://www.postgresql.org/docs/current/storage-page-layout.html)
- [SQLite 文件格式文档](https://www.sqlite.org/fileformat2.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 storage/pager 分层，本机制给出五条 agent 工程启示。

**其一，稳定逻辑地址与物理地址要分离。** position→物理页映射让记录移动不改 RID；agent 的记忆条目也应有稳定 ID，底层重排不影响引用。

**其二，删除标记化 + 延迟整理是可行的折中。** 立即抹除成本高，标记删除配碎片整理更适合写密集场景；agent 的会话日志同理可做逻辑删除。

**其三，把「放不下」交给上层决策。** `appendRecord` 返回 -1 让跨页层换页；agent 的上下文装配也应把容量不足上抛给调度层，而不是内部截断。

**其四，常量要显式写明布局。** `MARKED_AS_DELETED_FLAG`、`POSITION_MASK` 把位布局写进代码；agent 的二进制协议同样要命名常量，避免魔法数。

**其五，层级边界要靠门禁守住。** 页内布局、位置映射、缓存三者职责不同；agent 系统也应把解析、状态、持久化分层并用检查脚本强制。

**而有一处主核明显更强：** 主核用 `check_deps.sh` 把依赖方向做成可执行门禁，OrientDB 的 storage 包内边界主要靠代码组织——agent 系统应把架构纪律写成脚本，而不是文档约定。
