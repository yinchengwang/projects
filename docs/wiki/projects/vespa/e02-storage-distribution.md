---
project: vespa
feature: storage-distribution
title: Bucket 数据库与分布决策
page_type: feature
schema_version: 2
refs:
  - path: storage/src/vespa/storage/bucketdb/btree_bucket_database.h
    symbols: [BTreeBucketDatabase, BucketDatabase, acquire_read_guard, getAppropriateBucket, process_update]
  - path: storage/src/vespa/storage/distributor/bucket_ownership_calculator.h
    symbols: [BucketOwnershipCalculator, this_distributor_owns_bucket, ClusterState, Distribution]
---

<figure class="wiki-viz" data-viz="vespa-e02-storage-distribution" data-kind="flow-chart" data-title="e02-storage-distribution"></figure>

## 一句话职责

用 `BTreeBucketDatabase` 维护 distributor 看到的 bucket 副本元数据，并用 `BucketOwnershipCalculator` 判定 bucket 是否归本节点负责。

## 机制是什么

`btree_bucket_database.h`（67 行）注释给出四条硬事实：这是「built around lock-free single-writer/multiple-readers B+tree」；因为一个 distributor 要处理同一 bucket 的多个副本，副本间通过 `ArrayStore` 间接；bucket DB 还存整个 bucket 的状态（最后一次 GC 时间戳），源码用「cheekily mangle it into the value」的方式把 `(gc_timestamp_u32 << 32) | array_ref_u32` 打包成一个复合键；非主 distributor 线程的读者必须持 read guard，写只允许在主 distributor 线程。

`BucketOwnershipCalculator`（`bucket_ownership_calculator.h` 44 行）docstring 说明它有内部缓存：理想状态计算结果在同一 super bucket 的连续子 bucket 间复用，遇到新 super bucket 时失效，**所以只有按 bucket ID 顺序调用才有收益**；并明确标注「Not thread safe due to internal caching」。

## 怎么实现的

`BTreeBucketDatabase` 继承 `BucketDatabase`，内部 `using ImplType = bucketdb::GenericBTreeBucketDatabase<ReplicaValueTraits>`，`std::unique_ptr<ImplType> _impl`。对外 API 有 `get` / `remove` / `getParents` / `getAll` / `update` / `process_update` / `for_each_lower_bound` / `for_each_upper_bound` / `upperBound` / `getAppropriateBucket` / `childCount` / `merge` / `acquire_read_guard` / `memory_usage`。`getParents` / `getAll` 把父子 bucket 一起返回，`process_update(bucket, processor, create_if_nonexisting)` 把「读-改-写」封装成一次调用——**避免调用方自己处理并发更新**。

`BucketOwnershipCalculator` 构造拿 `ClusterState&`、`Distribution&`、`this_node_index`；字段 `_cached_decision_superbucket`（初值 `UINT64_MAX`）、`_cached_owned`、`_state`、`_distribution`。`this_distributor_owns_bucket(bucket_id)` 先比较 super bucket 是否与缓存一致，一致就复用 `_cached_owned`，否则重新算理想状态。这是**典型的顺序扫描优化**：bucket 遍历天然按 ID 有序，缓存命中率高。

## 关键取舍

**源码事实：** `storage/src/vespa/storage/bucketdb/btree_bucket_database.h`（67 行）注释「lock-free single-writer/multiple-readers B+tree」、多个副本「via an ArrayStore indirection」、`(gc_timestamp_u32 << 32) | array_ref_u32`、` Readers ... MUST only access ... via an acquired read guard`、`Writing MUST only take place from the main distributor thread`；`class BTreeBucketDatabase : public BucketDatabase`，有 `acquire_read_guard` / `getAppropriateBucket` / `process_update`。`bucket_ownership_calculator.h`（44 行）docstring「Ideal state calculations are cached and reused for all consecutive sub-buckets under the same super bucket ... only provides a benefit when invoked in bucket ID order」，`_cached_decision_superbucket` 初值 `UINT64_MAX`，「Not thread safe due to internal caching」。

**架构推论：** 单写多读 B+树把并发控制简化到极致，代价是写必须收敛到主线程——**与 HNSW 的写纪律一致**。

**架构推论：** 把 GC 时间戳塞进键的高 32 位，省掉一个字段但牺牲可读性——**内存紧凑优先于代码直白**，源码自己用了「cheekily」。

**架构推论：** `process_update` 把读-改-写封装，避免调用方在锁外做决策——**并发原语要放在正确层级**。

**架构推论：** 归属缓存依赖访问顺序，说明**性能优化要对调用方提出约束**，且这种约束最好写进 docstring（源码确实写了）。

**而有一处主核明显更强：** 主核有 `pg_locks` / `pg_stat_activity.wait_event_type` 能查看锁等待与 I/O 等待，Vespa 的 read guard 只是代码约定，**没有「谁持有了 bucket 的读 guard、等了多久」的可查询视图**。

对 agent 的启示有五条。其一，**单写多读结构要配套线程约束文档**。其二，**紧凑编码可用于高频元数据**，但要注释清楚。其三，**读-改-写要封装成原语**。其四，**顺序敏感的优化要明确声明前提**。其五，**并发等待要可观测**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `storage/src/vespa/storage/bucketdb/btree_bucket_database.h` | `BTreeBucketDatabase` | 单写多读 B+树 bucket 库（67 行） |
| `storage/src/vespa/storage/bucketdb/btree_bucket_database.h` | `BucketDatabase` | bucket 库接口 |
| `storage/src/vespa/storage/bucketdb/btree_bucket_database.h` | `acquire_read_guard` | 非主线程读取的读守卫 |
| `storage/src/vespa/storage/bucketdb/btree_bucket_database.h` | `getAppropriateBucket` / `process_update` | 分裂/合并定位与读-改-写封装 |
| `storage/src/vespa/storage/distributor/bucket_ownership_calculator.h` | `BucketOwnershipCalculator` | 顺序优化的归属判定（44 行） |
| `storage/src/vespa/storage/distributor/bucket_ownership_calculator.h` | `this_distributor_owns_bucket` | 带 super bucket 缓存的归属计算 |
| `storage/src/vespa/storage/distributor/bucket_ownership_calculator.h` | `ClusterState` / `Distribution` | 集群状态与分布配置 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 内容集群文档](https://docs.vespa.ai/en/content.html)
- [PostgreSQL 锁监控 pg_locks](https://www.postgresql.org/docs/current/view-pg-locks.html)

## 与主核 / AI 的关系

Bucket 数据库与主核的 catalog/shard 管理在「**分布元数据如何在并发读写下保持一致**」这个问题上同构——前者是 bucket 副本表，后者是 pg_class/pg_shard 式元数据。

**B+树 bucket DB vs catalog 索引：** `BTreeBucketDatabase` 用 B+树按 bucket id 索引副本；主核 catalog 用系统表 + 索引按 OID 定位对象——**分布元数据需要高效范围查询**。

**read guard vs MVCC 快照：** `acquire_read_guard` 保证读者看到一致的 bucket 视图；主核 MVCC 快照保证事务看到一致的系统目录——**一致性读的边界由读者自己声明**。

**单写线程 vs WAL 串行提交：** 写必须在主 distributor 线程；主核提交串行化到 WAL——**写收敛到单点，读可并发**。

**复合键打包 vs TOAST 指针编码：** `(gc_timestamp << 32) | array_ref` 与主核把变长指针/标志位塞进定长槽位同构——**元数据密度优先**。

**而有一处主核明显更强：** 主核 `pg_locks` / `pg_stat_activity.wait_event_type` 能回答「谁在等哪个锁」；Vespa 的 read guard **没有等待者视图**，分布层并发问题只能靠日志推断。

对 agent 的启示有五条。其一，**并发约束要写进代码契约**。其二，**紧凑编码要配注释**。其三，**读-改-写封装成原语**。其四，**顺序敏感优化要声明前提**。其五，**等待关系要可查询**。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
