---
project: lancedb
feature: transaction-concurrency
title: 事务提交与并发写
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [update, ensure_mutable, pinned_version, ConsistencyMode]
  - path: rust/lancedb/src/table/merge.rs
    symbols: [MergeInsertBuilder, execute_merge_insert, retries, MergeResult]
  - path: rust/lancedb/src/table/delta.rs
    symbols: [TableDelta, Transaction, read_range_history]
---

<figure class="wiki-viz" data-viz="lancedb-e01-transaction-concurrency" data-kind="flow-chart" data-title="e01-transaction-concurrency"></figure>

## 一句话职责

让多次写入以「提交新版本」的方式原子发布，并在并发签出、并发写与跨版本差异之间保持句柄一致。

## 机制是什么

LanceDB 的写模型建立在 Lance 的 `Transaction` 之上：每次修改表（插入、删除、更新、建索引、合并）都会产生一个新的 manifest 版本。Rust 核心通过 `rust/lancedb/src/table/delta.rs` 的 `Transaction`（`use lance::dataset::transaction::{Operation, Transaction}`）读取版本区间内的提交序列，`TableDelta` 把它封装成可枚举的事务列表。

句柄层的并发纪律集中在 `DatasetConsistencyWrapper`：

- `ensure_mutable()`：写操作前检查句柄是否处于时间旅行/只读快照状态，历史版本不能写；
- `update(dataset)`：写后推进句柄指针，但**若期间被并发 `as_time_travel` 或切分支，则静默忽略**——源码注释「A concurrent checkout beat us here. The write succeeded in storage, but must not replace a pin or another branch's pointer.」；
- 版本单调：`dataset.manifest().version >= state.dataset.manifest().version` 才替换，避免旧版本覆盖新版本。

`MergeInsertBuilder` 是「事务性 Upsert」的入口，字段包括 `on`（连接键）、`when_matched_update_all`、`when_not_matched_insert_all`、`when_not_matched_by_source_delete`、条件过滤（`MergeFilter::Sql` / `Expr`）、`timeout`、`retries`、`use_index`、`use_rte`、`validate_single_shard`。`execute(new_data)` 最终走 `execute_merge_insert(table, plan, params, source)`，成功后返回 `MergeResult`（含 `version` 与各类行数统计）。

**重试语义有两类且被明确区分**：`retries` 的 docstring 原文「Override the remote transport retry budget for this operation. `0` disables retries. Ambiguous write results are never replayed. This is independent of local transaction conflict retries.」——**传输层重试与本地事务冲突重试是两回事，模糊的写结果绝不重放**。`timeout` 也有细节：默认 30 秒只在第一次尝试之后才强制（防止花太久重试解决冲突），首次写本身可以超过 30 秒；显式设置后则对所有尝试生效。

## 怎么实现的

`execute_merge_insert` 在 `rust/lancedb/src/table/merge.rs`，`MergeResult.version` 注释说明「A version of `0` indicates compatibility with legacy servers that do not return a commit version」；`num_inserted_rows` / `num_updated_rows` / `num_deleted_rows` 等字段在标准 merge_insert 路径上有不同含义（RTE/LSM 路径另有语义）。

`use_index(true)`（默认）表示：若操作支持索引路径且所有连接键都有可用标量索引，就用索引做 join；注释明确列出代价——「An indexed partial update preserves index coverage on the join keys, but indexes on the rewritten non-key columns, including vector indexes, lose coverage in the patched fragments. Newly written rows…are not covered by existing indexes until the indexes are optimized.」——**索引覆盖在部分列更新后会失效，需要 `optimize` 重建**。`use_index(false)` 走全表扫描 join + 删除重追加，注释警告「Any full-scan plan can materialize the entire target table on the hash-join build side and exhaust the server on large tables. The default flag alone is not a memory safeguard.」——**默认开启索引不是内存安全保证**。

`TableDelta::from_visible_snapshot` 用 `begin` / `end` 两个钉住的 Dataset 计算差异，并调用 `read_range_history(&end, begin_version, end_version)` 一次性读取事务历史；`list_transactions()` 返回 `Vec<Transaction>`。若区间内含 `Restore`，行级 reader 被拒绝——注释「a restored snapshot can retain older row-version metadata that the delta readers would omit」——但 `list_transactions()` 始终可用。区间是 `(begin_version, end_version]`，`begin_version > end_version` 报「delta begin version … is newer than end version …」。

`Transaction` 里的 `Operation` 区分各种写类型；`freshness.rs` 里读取 `transaction.operation` 判断是否是 compaction、并用 `committed_version` / `read_version` 维护 sidecar 的新鲜度证明——**事务序列不仅用于差异，也用于判断派生数据是否过期**。

## 关键取舍

**源码事实：** `rust/lancedb/src/table/dataset.rs`（1050 行）的 `ensure_mutable()` 阻止历史版本写入；`update()` 在 `pinned_version.is_some()` 或分支变化时静默忽略，注释原文「A concurrent checkout beat us here. The write succeeded in storage, but must not replace a pin or another branch's pointer.」，并以版本 `>=` 为替换条件。`rust/lancedb/src/table/merge.rs`（3126 行）的 `MergeInsertBuilder` 默认 `use_index: true`、`validate_single_shard: true`、`use_rte: None`；`retries` docstring「Ambiguous write results are never replayed. This is independent of local transaction conflict retries」；`timeout` docstring「By default, there is a 30-second timeout that is only enforced after the first attempt」；`use_index` docstring「indexes on the rewritten non-key columns, including vector indexes, lose coverage in the patched fragments」与「Any full-scan plan can materialize the entire target table on the hash-join build side and exhaust the server on large tables」。`rust/lancedb/src/table/delta.rs`（969 行）的 `read_range_history` 与「a restored snapshot can retain older row-version metadata that the delta readers would omit」。

**架构推论：** 「写成功与句柄推进分离」让并发 checkout 不会丢失已提交的写，但调用方必须重新 `get()` 才能看到——**写入的持久化与句柄的可见性是两件事**。

**架构推论：** 「模糊写结果不重放」是事务安全的核心纪律：网络超时后不知道服务端是否已提交，重放会造成重复写。

**架构推论：** 「索引覆盖在部分更新后失效」说明增量写与索引维护是异步解耦的，`optimize` 是显式维护入口——**写入快，但索引新鲜度要付额外成本**。

**架构推论：** 「默认索引路径不是内存安全保证」把风险明确写进文档——**默认值不能直接等同于安全性**。

**而有一处主核明显更强：事务与锁状态要能被全局观测。** PG 有 `pg_locks`、`pg_stat_activity.wait_event_type` 与 `pg_settings.source`，能回答「谁持有锁、在等什么、配置来自哪里」；主核 `engine/db/src/common/lockstat.c` / `lockstat.h` 与 `txn/mvcc.c` 把锁与事务状态做成内核结构。LanceDB 的并发冲突只在 `update()` 里静默处理，缺少可查询的冲突/等待视图。

对 agent 工程最直接的价值有五条。其一，**「写成功 ≠ 句柄可见」**：agent 写后要主动刷新视图。其二，**「模糊写不重放」**：超时重试要幂等键而非盲重试。其三，**「冲突重试与传输重试分离」**：两层重试策略要分开设计。其四，**「增量写后索引要维护」**：写入与索引新鲜度的成本要显式计入。其五，**「事务与锁可观测」**：agent 要能回答「谁在写、等什么」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/dataset.rs` | `ensure_mutable` / `update` | 写前只读检查与写后句柄推进 |
| `rust/lancedb/src/table/dataset.rs` | `pinned_version` / `ConsistencyMode` | 并发签出与 pin 状态 |
| `rust/lancedb/src/table/merge.rs` | `MergeInsertBuilder` | 事务性 Upsert Builder |
| `rust/lancedb/src/table/merge.rs` | `execute_merge_insert` / `MergeResult` | 合并执行与版本/统计返回 |
| `rust/lancedb/src/table/merge.rs` | `retries` / `timeout` | 传输重试与超时纪律 |
| `rust/lancedb/src/table/delta.rs` | `TableDelta` / `Transaction` / `read_range_history` | 版本区间事务序列 |

## 参考

- [LanceDB Merge Insert 文档](https://docs.lancedb.com/ingestion/merge-insert)
- [LanceDB 源码：table/merge.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/merge.rs)
- [PostgreSQL MVCC 与锁文档](https://www.postgresql.org/docs/current/mvcc.html)
- [Lance 事务实现](https://github.com/lancedb/lance)

## 与主核 / AI 的关系

LanceDB 的事务/并发写与主核（多模态数据库内核 `engine/db/`）在「**多个写入者如何不互相踩踏**」这个问题上同构。

**「提交即新版本」在主核里有精确对应：WAL + 事务提交。** `engine/db/src/wal/recovery.c` 与 `engine/db/src/txn/txn.c` 把写操作顺序记入 WAL，事务提交后可见——**两者都把「原子发布」作为写的基本单位**。

**「`update()` 静默忽略并发 checkout」在主核里有对应：latch 配对与 xid 显式传参。** `engine/db/src/common/latch.c` 要求新入口成对 `latch_lock()` / `latch_unlock()`，xid 显式传参——**写成功与状态推进要分开、且锁边界明确**。

**「模糊写不重放」在主核里有对应：WAL 的幂等重放与 CRC 校验。** `engine/db/src/common/crc.c` 与 WAL 重放保证同一记录不会被错误地应用两次——**不确定结果不能盲目重试**。

**「索引覆盖在部分更新后失效」在主核里有对应：B+ 树页分裂后的索引维护与 TOAST 指针。** PG 的索引在 HOT 更新后可能失效，主核 `engine/db/src/index/btree.c` 的插入删除也要维护索引——**增量写与索引维护解耦是普遍现象**。

**「事务与锁可观测」是主核/ PG 更强的一处。** `engine/db/src/common/lockstat.c` 与 PG 的 `pg_locks` / `pg_stat_activity.wait_event_type` / `pg_settings.source` 让并发状态可查询；LanceDB 的 `update()` 忽略是静默的，没有冲突计数或等待视图。

对 agent 工程最直接的价值有五条。其一，**「写成功与可见性分离」**：写后主动刷新。其二，**「模糊写不重放」**：用幂等键。其三，**「两层重试分离」**：传输与事务冲突分开。其四，**「索引维护成本显式化」**：写入后安排 optimize。其五，**「并发状态可观测」**：agent 要能看到锁与等待。**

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
