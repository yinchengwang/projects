---
project: orientdb
feature: sbtree-index-engine
title: SBTree 桶分裂与索引引擎
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java
    symbols: [OSBTreeV2, validatedPut, iterateEntriesBetween, firstKey, lastKey, keyStream, acquireAtomicExclusiveLock, fetchNextCachePortion, isNullPointerSupport]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeBucketV2.java
    symbols: [OSBTreeBucketV2, switchBucketType, addLeafEntry, addNonLeafEntry, find, getLeftSibling, getRightSibling, shrink, isLeaf, SBTreeEntry]
  - path: core/src/main/java/com/orientechnologies/orient/core/storage/index/engine/OSBTreeIndexEngine.java
    symbols: [OSBTreeIndexEngine, VERSION, DATA_FILE_EXTENSION, updateUniqueIndexVersion, remove, get, put, load, clear]
---
## 一句话职责

用线程化的 B+-tree（SBTree）按键有序存放键值与 RID，提供点查、范围迭代与桶分裂；`OSBTreeIndexEngine` 把它包装成索引引擎并管理版本与唯一性；不做全文分词、SQL 解析与事务投票。

## 机制是什么

`OSBTreeV2` 的类注释非常详细：这是「based on B+-tree implementation threaded tree」，与经典 B+tree 的差异有两点——删除后空桶不回收而是复用；所有非叶桶都有指向邻居桶的链接，邻居包含比当前桶更小/更大的键。注释还说明 null 键支持默认关闭，开启时 null 键对应的值存在只有一个页面的独立文件里。

桶内部布局是「双端生长的排序数组」：页首是桶元信息（条目数、邻居链接），随后是两组数组——一组从页首往后长的 offset 数组，另一组从页尾往前长的真实 key-value 字节。offset 数组按键序排列，因此查找用二分搜索；插入时把新 pair 追加到后半段、把 offset 插进前半段正确位置。注释明确说这样「minimize amount of memory involved in performing of operations and as result speed up data processing」。

`OSBTreeBucketV2` 是桶的页表示，方法覆盖 `isLeaf`、`find`、`addLeafEntry`、`addNonLeafEntry`、`switchBucketType`、`getLeftSibling`/`getRightSibling`、`shrink`、`SBTreeEntry`。`OSBTreeV2` 的上层方法有 `put`、`get`、`remove`、`validatedPut`、`iterateEntriesBetween`、`firstKey`/`lastKey`、`keyStream`、`acquireAtomicExclusiveLock`、`fetchNextCachePortion`。`OSBTreeIndexEngine` 再包一层：`VERSION`、`DATA_FILE_EXTENSION`、`updateUniqueIndexVersion`、`put`/`get`/`remove`/`load`/`clear`。

## 怎么实现的

`OSBTreeV2` 的常量直接来自全局配置：`SPLITERATOR_CACHE_SIZE = indexCursorPrefetchSize()`、`MAX_KEY_SIZE = sbtreeMaxKeySize()`、`MAX_EMBEDDED_VALUE_SIZE = sbtreeMaxEmbeddedValueSize()`、`MAX_PATH_LENGTH = sbtreeMaxDepth()`、`ROOT_INDEX = 0`。比较器是 `ODefaultComparator.INSTANCE`，另有 `OAlwaysLessKey` 与 `OAlwaysGreaterKey` 两个哨兵用于边界扩展。`checkNullSupport` 在尝试 null 键但未开启时抛 `OTooBigIndexKeyException` 相关校验。

插入路径 `validatedPut` 会先校验键大小再 `put`；`put` 内部 `findBucket` 沿树找到目标桶，`splitBucket`/`splitRootBucket`/`splitNonRootBucket` 在满时分裂，`updateSize` 维护树大小。`addLeafEntry`/`addNonLeafEntry` 分别写入叶/非叶桶；`switchBucketType` 处理叶转非叶的分裂场景。

范围查询由 `iterateEntriesBetween`、`iterateEntriesMinor`、`iterateEntriesMajor` 支撑，内部有 `iterateEntriesBetweenAscOrder`/`DescOrder` 与 `enhanceCompositeKey*` 系列处理复合键前缀。`keyStream` 返回 `Stream<K>`，`fetchNextCachePortion` 用 `SPLITERATOR_CACHE_SIZE` 做游标预取——这说明索引迭代不是一次一页，而是批量预取以降低页访问次数。

`OSBTreeIndexEngine` 的 `updateUniqueIndexVersion` 给唯一索引加版本号，配合 `validatedPut` 做冲突检测；`acquireAtomicExclusiveLock` 把结构变更纳入原子操作锁。

## 关键取舍

**源码事实：** `OSBTreeV2` 注释明确「Buckets are not compacted/removed if they are empty after deletion」与「All non-leaf buckets have links to neighbor buckets」；常量 `SPLITERATOR_CACHE_SIZE`、`MAX_KEY_SIZE`、`MAX_EMBEDDED_VALUE_SIZE`、`MAX_PATH_LENGTH` 来自 `OConfiguration.global()`；方法含 `validatedPut`、`splitBucket`、`findBucket`、`fetchNextCachePortion`、`acquireAtomicExclusiveLock`、`isNullPointerSupport`。`OSBTreeBucketV2` 有 `addLeafEntry`/`addNonLeafEntry`/`switchBucketType`/`shrink`。

**架构推论：** 空桶复用避免删除后频繁回收页，代价是树可能长期保有空洞；邻居链接让范围扫描可以顺序跨桶，不必回溯父节点。

**架构推论：** offset 数组与数据区双端生长，让桶内二分查找无需额外索引结构。

**架构推论：** 游标预取把随机页访问变成批量顺序访问，适合范围查询但不利于单点小查询的内存占用。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B-tree 与 buffer pool 分层清晰（L2 index 禁依赖 query），OrientDB 的 SBTree 直接持有 `OAtomicOperation` 与 `OCacheEntry` 并自己管理页锁，索引结构与存储/事务的耦合更紧。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java` | `OSBTreeV2` | 线程化 B+-tree 主实现 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java` | `validatedPut` / `keyStream` / `iterateEntriesBetween` | 校验插入与范围迭代 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java` | `acquireAtomicExclusiveLock` / `isNullPointerSupport` | 原子锁与 null 键开关 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeV2.java` | `fetchNextCachePortion` / `firstKey` / `lastKey` | 游标预取与边界 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeBucketV2.java` | `OSBTreeBucketV2` | 桶页表示 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/sbtree/local/v2/OSBTreeBucketV2.java` | `addLeafEntry` / `addNonLeafEntry` / `switchBucketType` / `shrink` | 桶内增删与类型转换 |
| `core/src/main/java/com/orientechnologies/orient/core/storage/index/engine/OSBTreeIndexEngine.java` | `OSBTreeIndexEngine` / `VERSION` / `updateUniqueIndexVersion` | 索引引擎与唯一性版本 |

## 参考

- [B+tree 维基百科](https://en.wikipedia.org/wiki/B%2Btree)
- [TinyLFU 论文](https://arxiv.org/abs/1512.00727)
- [OrientDB 索引文档](https://orientdb.com/docs/3.2/sql/Indexes)
- [PostgreSQL B-tree 索引文档](https://www.postgresql.org/docs/current/indexes-types.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 B-tree 索引与 buffer pool，本机制给出五条 agent 工程启示。

**其一，顺序扫描要顺邻居走。** 非叶桶的兄弟链接让范围查询线性扫过，agent 的向量/关键词混合检索也应给相邻桶留链接。

**其二，删除后空桶复用优于立即回收。** 延迟回收减少抖动；agent 的会话槽位也可复用而非反复分配。

**其三，桶内双端数组是值得借鉴的紧凑布局。** offset 与数据相向生长、二分查找；agent 的本地缓存结构可用同样思路压缩内存。

**其四，预取大小要可配置。** `indexCursorPrefetchSize()` 把批量度交给配置；agent 的批量检索也应暴露参数而非硬编码。

**其五，结构变更要进原子锁。** `acquireAtomicExclusiveLock` 把分裂纳入原子操作；agent 共享索引的并发改写同样需要显式互斥。

**而有一处主核明显更强：** 主核的 index 层禁依赖 query，边界由依赖门禁保证；OrientDB 的 SBTree 同时接触缓存、WAL 与原子操作，agent 系统应尽早把「索引结构」与「事务/存储」拆开，否则并发正确性难以推理。
