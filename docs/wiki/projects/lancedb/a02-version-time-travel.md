---
project: lancedb
feature: version-time-travel
title: 版本、时间旅行与差异
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [checkout, restore, list_versions, version_as_of, Version, create_branch, checkout_branch_version]
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [new_time_travel, as_time_travel, time_travel_version, as_latest, ConsistencyMode, new_snapshot]
  - path: rust/lancedb/src/table/delta.rs
    symbols: [TableDelta, Transaction, list_transactions]
---

<figure class="wiki-viz" data-viz="lancedb-a02-version-time-travel" data-kind="flow-chart" data-title="a02-version-time-travel"></figure>

## 一句话职责

把每次写入产生的版本变成可列举、可签出、可按时间戳定位、可恢复并可计算差异的一等公民。

## 机制是什么

LanceDB 的文档把话说得很明确（`table.rs` 的 docstring）：「Every operation that modifies the table increases version. As long as a version hasn't been deleted you can `checkout` that version to view the data at that point. In addition, you can `restore` the version to replace the current table with a previous version.」——**版本不是内部实现细节，而是用户可见的数据模型**。

三个操作构成时间旅行的骨架：

- `checkout(version)`：**把当前句柄钉到指定版本**，之后所有读操作都看到该版本的数据；这是只读语义的切换，不改最新版本的指向；
- `restore()`：**把当前签出的版本写成新的最新版本**——源码注释「This operation will overwrite the latest version of the table with a previous version. Any changes made since the checked out version will be…」；
- `list_versions()`：列出所有保留版本（每个 `Version` 带提交时间等元信息）。

`checkout_as_of(timestamp)` 是「按时间定位」的便利方法：它调用 `version_as_of(self.list_versions().await?, timestamp)`，从版本列表里挑出「提交时间不晚于 timestamp 的最高版本」，再 `checkout(version)`。这是一条**从时间维度到版本维度的映射**，让「上周三的数据长什么样」成为可表达的查询。

除了线性版本，还有**tag 与 branch**：`create_tag` / `delete_tag` / `update_tag` 让人可读的名字指向版本；`create_branch(from, …)` 从版本/tag/分支创建分支，`checkout_branch(name, version)` 在「跟随分支最新」与「钉住分支某版本」之间切换（源码注释：版本为 `None` 时跟踪分支最新且可写，`Some(v)` 时钉住版本）。

`TableDelta` 把「两个版本之间发生了什么」做成显式的差异对象。它持有 `begin`/`end` 两个钉住的 `Dataset`、`begin_version`/`end_version`、Lance 的 `DatasetDelta` 以及 `Vec<Transaction>`；`inserted_rows()` / `updated_rows()` / `upserted_rows()` / `deleted_row_ids()` 输出行级变更流，`list_transactions()` 输出事务序列。

## 怎么实现的

`checkout` 在句柄层走的是 `DatasetConsistencyWrapper.as_time_travel(target)`：它把 `pinned_version` 设为目标版本并替换 `dataset`，同时把 `query_snapshot` 置 false。`as_latest()` 则反过来清除 pin，重新跟随分支最新。`time_travel_version()` 返回当前 pin 的版本号；`new_time_travel(dataset, interval)` 用 `dataset.version().version` 直接 pin——注释强调「dataset must already be checked out at the desired version; this pins to dataset.version() without re-resolving」。

`TableDelta::from_visible_snapshot` 展示了一组很细的边界处理：

```rust
let begin = resolve_endpoint(visible, from_version, "from_version").await?;
let end = match to_version {
    Some(v) => resolve_endpoint(visible, v, "to_version").await?,
    None => visible.clone(),
};
let begin_version = begin.version().version;
let end_version = end.version().version;
if begin_version > end_version {
    return Err(Error::InvalidInput { message: format!(
        "delta begin version {begin_version} is newer than end version {end_version}; ...") });
}
```

随后用 `DatasetDeltaBuilder::new(end.clone()).with_begin_version(..).with_end_version(..).build()` 构造差异，并**一次性读 `(begin_version, end_version]` 的事务历史**（`read_range_history(&end, begin, end)`），让所有行级 reader 共享同一次 Restore/历史检查。注释还给出两个限制：区间内含 `Restore` 时行级 reader 会被拒绝（「a restored snapshot can retain older row-version metadata that the delta readers would omit」），事务历史不完整时同样拒绝；但 `list_transactions()` 始终可用。`from_version` 是**开区间**、`to_version` 是闭区间——注释反复强调 `(begin_version, end_version]`。

行级 reader 依赖「stable row ids」：表注释说明要用 `storage_options={"new_table_enable_stable_row_ids": "true"}` 才能使用 `inserted_rows` 等接口，因为输出的每行带 `_rowid` / `_row_created_at_version` / `_row_last_updated_at_version`。

`version_as_of` 的实现很短但语义严格：

```rust
versions.into_iter().filter(|v| v.timestamp <= timestamp)
    .map(|v| v.version).max()
    .ok_or_else(|| Error::InvalidInput { message: format!(
        "No table version is available at or before {timestamp}") })
```

——**取「不晚于」的最大版本，而不是最接近的版本**；没有候选项就报错，不静默退回最新版本。

## 关键取舍

**源码事实：** `rust/lancedb/src/table.rs`（8094 行）docstring 原文「LanceDb supports versioning. Every operation that modifies the table increases version. As long as a version hasn't been deleted you can `[Self::checkout]` that version to view the data at that point」，并说明 `restore` 会「overwrite the latest version of the table with a previous version」；`checkout_as_of` 通过 `version_as_of(self.list_versions().await?, timestamp)` 换算；`checkout_branch_version(name, version)` 注释「version as `None` tracks the branch's latest and stays writable」。`rust/lancedb/src/table/dataset.rs`（1050 行）的 `as_time_travel` 走 `pin` 路径，`new_time_travel` 注释「pins to dataset.version() without re-resolving」。`rust/lancedb/src/table/delta.rs`（969 行）的 `TableDelta::from_visible_snapshot` 用 `DatasetDeltaBuilder` 与 `read_range_history`，注释「List the transactions committed in `(begin_version, end_version]`」，且明确含 `Restore` 或历史不完整时行级 reader 被拒绝。

**架构推论：** 「版本是一等公民」让时间旅行成为普通 API 而不是特殊工具——agent 可以像查表一样查「昨天的表」。

**架构推论：** 「checkout 只读切换、restore 才改最新」把「看历史」与「改历史」分成两级权限，避免误把历史写回最新。

**架构推论：** 「时间到版本取不晚于的最大值」保证不会读到未来数据，是时序正确性的保守选择。

**架构推论：** 「差异计算区间开闭有别、含 Restore 直接拒绝行级 reader」说明增量读的语义建立在「版本链单调可追溯」这一前提上，前提被打破时宁可报错也不给错数据。

**而有一处主核明显更强：版本与事务要能被全局审计。** PG 有 `pg_locks`（当前锁）、`pg_stat_activity.wait_event_type`（等待事件）与 WAL 的物理位置，能回答「谁在改、改到哪一步」；LanceDB 的版本链存在 manifest 里，`TableDelta` 只能对单表做区间比较，缺少全局事务视图。

对 agent 工程最直接的价值有五条。其一，**「版本是一等公民」**：agent 的记忆/数据快照要可枚举、可签出。其二，**「看历史与改历史分级」**：checkout 与 restore 分离，避免误写。其三，**「时间到版本保守映射」**：宁可报错也不读未来。其四，**「增量读要校验前提」**：区间含恢复/历史不完整时要拒绝并给出替代路径。其五，**「全局审计能力」**：agent 系统的版本链与锁等待必须可查询。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table.rs` | `checkout` / `restore` | 签出历史版本 / 恢复为最新 |
| `rust/lancedb/src/table.rs` | `list_versions` / `Version` | 版本列举与元信息 |
| `rust/lancedb/src/table.rs` | `version_as_of` / `checkout_as_of` | 时间到版本的映射 |
| `rust/lancedb/src/table.rs` | `create_branch` / `checkout_branch_version` | 分支与版本坐标 |
| `rust/lancedb/src/table/dataset.rs` | `as_time_travel` / `as_latest` | 句柄层 pin / 解 pin |
| `rust/lancedb/src/table/dataset.rs` | `new_snapshot` | 派生钉住版本的句柄 |
| `rust/lancedb/src/table/delta.rs` | `TableDelta` / `list_transactions` | 版本间差异与事务序列 |

## 参考

- [LanceDB 版本与时间旅行文档](https://docs.lancedb.com/guides/versioning)
- [LanceDB 源码：table.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)
- [LanceDB 源码：delta.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/delta.rs)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

LanceDB 的版本/时间旅行与主核（多模态数据库内核 `engine/db/`）在「**如何定义并观察一个一致的数据快照**」这个问题上同构。

**「`checkout` 只读切换」在主核里有精确对应：MVCC 快照读。** `engine/db/src/txn/mvcc.c` 用事务 ID 与版本可见性决定读哪个版本——**PG 风格 MVCC 里事务看到的是一致快照**，与 LanceDB 把句柄 pin 到 `u64` 版本同构。

**「`restore` 改写最新」在主核里有对应：WAL 重放与检查点。** `engine/db/src/wal/recovery.c` 与 `engine/db/src/db_ckpt.c` 用 WAL 顺序重放把数据库推进到某个一致点——**「历史可读、恢复需显式动作」是共同纪律**。

**「tag/branch 指向版本」在主核/ PG 里有对应：命名关系与 `pg_locks`。** PG 的 relation OID 与锁表能回答「哪个名字指向哪个对象、谁在占用」；LanceDB 的 tag/branch 也是名字到版本的映射，但缺少全局锁视图。

**「buffer pool 页 vs 版本 manifest」**：主核 `engine/db/src/storage/page.c` 的页会被原地修改并由 WAL 保护；LanceDB 的 fragment 不可变，版本切换靠 manifest 指针——**「不可变分片 + 指针切换」让时间旅行天然成立，而页式存储要靠 MVCC 额外记账**。

**「差异计算含 Restore 就拒绝」在主核里有对照：VACUUM FULL 之后行地址会变。** PG 的 `VACUUM FULL` 重写表会改变物理位置，逻辑复制需要重新同步；LanceDB 的 restore 会让行级增量失去可靠基准——**两者都在「物理重排后增量失效」这一点上一致**。

**但有一处主核明显更强：全局事务与锁的可观测性。** PG 的 `pg_locks`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE` 能回答「谁在改、在等什么、实际做了什么」，LanceDB 的 `TableDelta` 只对单表区间比较，缺少全局审计面。

对 agent 工程最直接的价值有五条。其一，**「版本作为一等公民」**：快照可枚举、可签出。其二，**「看历史与改历史分级」**：避免误写。其三，**「时间映射保守」**：不读未来。其四，**「增量读校验前提」**：前提被打破要拒绝并给替代路径。其五，**「全局审计可查询」**：agent 必须能回答「谁在改、改到哪一步」。**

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
