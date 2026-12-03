---
project: janusgraph
feature: kcvs-contract
title: 键值列存储的切片读取与锁校验写入契约
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/KeyColumnValueStore.java
    symbols: [KeyColumnValueStore, getSlice, mutate, acquireLock, getMultiSlices]
  - path: janusgraph-cql/src/main/java/org/janusgraph/diskstorage/cql/CQLKeyColumnValueStore.java
    symbols: [CQLKeyColumnValueStore, mutate, getSlice]
---
## 一句话职责

定义「行键 → 有序列切片」的最小读写契约，并把「先断言锁、再改数据」的语义写进 `mutate`/`acquireLock` 两个方法，成为一切图布局与事务协议的底座。

## 机制是什么

`KeyColumnValueStore` 的类注释把它类比成 BigTable：「data store is comprised of a set of rows each of which is uniquely identified by a key. Each row is composed of a column-value pairs. For a given key, a subset of the column-value pairs that fall within a column interval can be quickly retrieved.」**键、列、值全部是 ByteBuffer**——JanusGraph 不关心后端里存的是字符串还是整数，它只按字节序排列列，然后靠列区间做读取。

契约的核心方法可以分三组。

**读取组**：`getSlice(query, txh)` 取单行键的列切片；`getSlice(keys, query, txh)` 一次取多行；`getMultiSlices` 是把「多组键 × 多组切片查询」批量执行的默认实现——源码注释直说默认实现「not optimized and instead uses blocking calls for each separate SliceQuery」，并强烈建议后端覆写为异步/分组/线程池并行版本。这不是可选的加速，而是应对多顶点查询的必需能力。

**写入组**：`mutate(key, additions, deletions, txh)` 的注释规定了两条硬语义：一是「Deletions are applied strictly before additions」；二是「Verifies acquisition of locks txh from previous calls to acquireLock before writing」——**锁校验发生在 mutate 里，不在 acquireLock 里**。后者的失败甚至允许延迟到这里才抛 `PermanentLockingException`。这使锁可以批量申请、一次校验。

**扫描组**：`getKeys` 有三个重载，分别对应「按键范围 + 列范围」「只按列范围（全局扫描）」「多切片并行扫描」，其中 `getKeys(MultiSlicesQuery, ...)` 的注释明确说它是「mandatory for stores which do not guarantee key orders while running parallel scans」。

## 怎么实现的

**锁是「乐观断言 + 延迟校验」。** `acquireLock(key, column, expectedValue, txh)` 的注释列了四条纪律：expectedValue 必须匹配当前值（null 表示必须不存在）；同一 key/column/txh 的重复调用「after the first have no effect」；锁必须由 `commit()` 或 `rollback()` 自动释放；不支持锁的实现应抛 `UnsupportedOperationException`。**后端不需要自己实现完整事务**——它只需提供「带期望值的条件写」。

**CQL 实现展示了如何把 ByteBuffer 契约压成一张宽列的表。** `CQLKeyColumnValueStore` 定义了固定的列名常量：`KEY_COLUMN_NAME = "key"`、`COLUMN_COLUMN_NAME = "column1"`、`VALUE_COLUMN_NAME = "value"`，外加 `WRITETIME_COLUMN_NAME` 与 `TTL_COLUMN_NAME`——后两者对应 CQL 的 `writetime()` / `ttl()` 函数，也对应 `StoreFeatures.hasTimestamps` / `hasCellTTL`。绑定名（`SLICE_START_BINDING`、`LIMIT_BINDING`、`PER_PARTITION_LIMIT_BINDING` 等）与查询构建器（`selectFrom`、`deleteFrom`、`insertInto`）说明所有查询都是预编译语句，**列区间直接变成 CQL 的 `column1 >= ? AND column1 < ?`**。

**CQL 还实现了 `SplittableScanStore`。** 这不是额外功能，而是 `StoreFeatures.hasConsistentScan` 缺失时的补救：astore 不能给出全表有序键，就把 token 环切成多段并行扫，最后归并。配置里 `PARALLEL_SCAN_TOKEN_RANGES`、`SCAN_PAGE_SIZE`、`SCAN_PER_PARTITION_LIMIT_ENABLED` 都是给这条路径用的。**「能力不足就用切分 + 归并补上」是 JanusGraph 处理后端差异的固定套路。**

**默认实现的可覆写性是契约的一部分。** `getMultiSlices` 是 default 方法，`getKeys(List<StaticBuffer>, ...)` 也是 default（直接抛 `NotImplementedException`）。接口明确区分「必须实现」和「可选优化」，后端可以按自己的能力逐步增强，上层用 `StoreFeatures` 决定走哪条路。

## 关键取舍

**源码事实：** `KeyColumnValueStore.java` 的 `mutate` 注释写「Deletions are applied strictly before additions」「Verifies acquisition of locks txh from previous calls to acquireLock」；`acquireLock` 注释写「expectedValue must match the actual value」「calls after the first have no effect」「Locks acquired by this method must be automatically released on transaction commit() or rollback()」；`getMultiSlices` 默认实现是阻塞逐查询调用、注释「highly advisable to overwrite」；`CQLKeyColumnValueStore` 定义 `COLUMN_COLUMN_NAME = "column1"` 与 `TTL_COLUMN_NAME = "ttl"`，并实现 `SplittableScanStore`。

**架构推论：** **把锁校验推迟到写入，是一次批量化优化。** 一个事务里可以连续申请多个锁，最后一次 mutate 统一验证——减少了网络往返，也简化了「锁和写原子完成」的实现。

**架构推论：** **ByteBuffer 契约让存储层与图语义彻底解耦。** 后端只见字节，不知顶点/边；上层只见列序，不知 Cassandra/HBase。代价是任何结构化查询都要自己编码。

**架构推论：** **「能力不足时切分扫描」比「要求所有后端平等」更务实。** `SplittableScanStore` 是对 `hasConsistentScan = false` 的补偿，而不是后端必须满足的前提。

**架构推论：** **默认方法与 NotImplementedException 划出了演进路径。** 新后端可以先实现最小集，再逐步加批量能力，不会被接口一次性绑死。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `storage/pager.h` / `pager.c` 提供**页级原子写与 WAL 回放**，一个 `pager_write` 就带 LSN、dirty 标记与 pin 计数；JanusGraph 的 KCVS 契约把「原子性」拆成 `acquireLock` + `mutate` 两段协议，正确性依赖后端提供行级强一致（`isKeyConsistent`）和时间戳（`hasTimestamps`），并在缺失时用 consistent-key 协议模拟。主核把崩溃恢复边界放在自己的 pager/WAL 里，确定且可控；JanusGraph 把它外包给后端，换来了跨后端自由，但**一致性保证是条件式的**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/KeyColumnValueStore.java` | `KeyColumnValueStore` | BigTable 式行键—列切片契约 |
| 同上 | `getSlice` / `getMultiSlices` | 单行/批量切片读取 |
| 同上 | `mutate` | 先删后加、并校验先前锁 |
| 同上 | `acquireLock` | 带期望值的条件写式锁 |
| `janusgraph-cql/src/main/java/org/janusgraph/diskstorage/cql/CQLKeyColumnValueStore.java` | `CQLKeyColumnValueStore` | CQL 实现：列名/绑定常量与 token 扫描切分 |
| 同上 | `mutate` / `getSlice` | 宽列表的写入与读取 |

## 参考

- [JanusGraph 数据建模文档](https://docs.janusgraph.org/schema/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)
- [Bigtable 论文](https://research.google/pubs/pub27898/)

## 与主核 / AI 的关系

**其一，ByteBuffer 列切片 vs 页内 slot。** 主核 `storage/pager.h` 的页是固定 4KB 物理块，页内 slot 由 `page.c` 解释；KCVS 只认字节序列区间，语义全在上层。

**其二，延迟锁校验 vs WAL 原子写。** `mutate` 里统一校验 `acquireLock`，主核用 WAL + LSN 一次搞定原子性。

**其三，多后端补偿 vs 单一实现。** `SplittableScanStore` 补 `hasConsistentScan` 的缺失，主核只有一个 pager，无补偿需求。

**其四，能力可选 vs 硬分层。** default 方法允许后端渐进实现，主核靠 `check_deps.sh` 编译期锁死层次。

对 agent 工程有五条启示：

**一，底层接口只传字节**，语义放上层，能获得最大可移植性。

**二，「先删后加」要写进契约**，否则各实现行为不一致。

**三，锁批量申请、一次校验**，可减少往返。

**四，能力不足时用切分 + 归并补偿**，比要求所有实现平等更现实。

**五，把可选优化做成 default 方法**，让新实现可以渐进增强。
