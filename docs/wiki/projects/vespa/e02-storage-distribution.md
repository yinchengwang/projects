---
project: vespa
feature: storage-distribution
title: Bucket 数据库与分布决策
page_type: feature
schema_version: 1
refs:
  - path: storage/src/vespa/storage/bucketdb/btree_bucket_database.h
    symbols: [BTreeBucketDatabase, BucketDatabase, acquire_read_guard, getAppropriateBucket, process_update]
  - path: storage/src/vespa/storage/distributor/bucket_ownership_calculator.h
    symbols: [BucketOwnershipCalculator, this_distributor_owns_bucket, ClusterState, Distribution]
---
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
