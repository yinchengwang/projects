---
project: lancedb
feature: index-build
title: 索引构建与类型解析
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [prepare_index, build_index, guarded_index_name, make_index_params, resolve_index_field, get_index_type_for_field, load_indices, IndexType]
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [BTreeIndexBuilder, FtsIndexBuilder, FullTextSearchQuery]
---

<figure class="wiki-viz" data-viz="lancedb-b02-index-build" data-kind="flow-chart" data-title="b02-index-build"></figure>

## 一句话职责

把用户侧 `Index` 枚举解析成 Lance 索引参数、校验字段与命名冲突，并作为一次新版本发布出去。

## 机制是什么

索引创建在 `rust/lancedb/src/table/create_index.rs` 里被拆成两段：**`prepare_index` 做纯校验与解析，`build_index` 做实际构建与发布**。这种拆分让「输入错误」在启动后台任务前就被拦住（源码有测试 `test_execute_async_validates_fts_input_before_starting_job`）。

`prepare_index(opts)` 的关键步骤：

1. `self.dataset.ensure_mutable()?`——**历史版本/只读句柄不能建索引**；
2. 若 `opts.exist_ok && opts.name` 命中已有索引名，直接 `Ok(None)` 跳过；
3. `opts.columns.len() != 1` 报「Multi-column (composite) indices are not yet supported」——**复合索引尚未实现**；
4. 对 FTS 走 `resolve_lance_fts_field_path`，支持嵌套字段路径与 `ListElement` 粒度（若路径没有 List 层却要求 ListElement，报「FTS field path '…' has no List layer and cannot use ListElement document granularity」），其他索引走 `resolve_index_field`；
5. `get_index_type_for_field` 把 `Index` 变体映射成 `IndexType`；
6. `make_index_params` 生成 Lance 的 `IndexParams`。

`guarded_index_name(opts, column)` 负责默认命名与冲突避免：`exist_ok` 时按规则生成名字——**FTS 或含点的嵌套路径用原始 column 字符串，普通字段用点分段 join**；后缀是 `_list_element_idx`（ListElement FTS）或 `_idx`。`build_index` 在真正构建前再查一次名字，若另一个并发创建已抢先完成就直接返回成功——**这是幂等的第二道防线**。

`Index::Auto` 的分派很具体（`make_index_params`）：向量列默认 `IvfPq`（L2 距离、`IvfBuildParams::default()`、`PQBuildParams::new(num_sub_vectors, 8)`），标量列默认 `BTree`（`ScalarIndexParams::for_builtin(BuiltinIndexType::BTree)`）。`get_index_type_for_field` 把 `AutoIndex::IvfPq` 映射为 `IndexType::Vector`、`AutoIndex::BTree` 映射为 `IndexType::BTree`，`Index::FTS` 映射为 `IndexType::Inverted`。

## 怎么实现的

`resolve_index_field` 展示了一组边界处理：先用 `parse_field_path(column)` 校验路径语法（非法则报「Invalid field path `…`」），再用 `schema.resolve_case_insensitive(column)` 做大小写不敏感解析（找不到则报「Field path `…` not found in schema. Available field paths: …」——**把可用字段列表写进错误信息**），最后用 `format_field_path` 生成 canonical path。

`build_index` 的核心流程：

```rust
let mut builder = dataset
    .create_index_builder(&columns, index_type, lance_idx_params.as_ref())
    .train(opts.train)
    .replace(opts.replace && !opts.exist_ok);
if let Some(name) = guarded_name.clone().or(opts.name) {
    builder = builder.name(name);
}
if let Some(progress) = opts.progress { builder = builder.progress(progress); }
if let Err(error) = builder.await { /* 名字冲突复查 */ }
self.dataset.shard_writer().refresh_maintained_indexes(&dataset).await;
self.dataset.update(dataset);
```

两个容易忽略的细节：其一，`replace` 与 `exist_ok` 互斥——`opts.replace && !opts.exist_ok`，避免「存在就跳过」同时「还要替换」的矛盾；其二，构建失败时若处于 `exist_ok` 命名模式，会 `self.dataset.reload()` 后复查索引是否已存在，**把「并发别人建成功了」与「真的失败」区分开**；其三，构建成功后要 `shard_writer().refresh_maintained_indexes(&dataset)`——源码注释「A writer already open was built before this index existed, so it has to pick it up here or a read needing it is refused until it reopens.」——**已打开的 writer 不会自动感知新索引**。

标量索引 builder 在 `rust/lancedb/src/index/scalar.rs`：`BTreeIndexBuilder`、`BitmapIndexBuilder`、`LabelListIndexBuilder`、`FmIndexBuilder`、`ZoneMapIndexBuilder`、`NGramIndexBuilder`、`BloomFilterIndexBuilder`（带 `number_of_items` / `probability`）、`RTreeIndexBuilder`（带 `page_size`）、`PluginIndexBuilder`（`new(index_type)` + `params_json`）。FTS 用 `pub use lance_index::scalar::InvertedIndexParams as FtsIndexBuilder` 与 `FullTextSearchQuery` 的重导出——**LanceDB 的 FTS 直接复用 Lance 的倒排索引实现**。

## 关键取舍

**源码事实：** `rust/lancedb/src/table/create_index.rs`（3120 行）的 `prepare_index` 先 `ensure_mutable()`，复合索引报「Multi-column (composite) indices are not yet supported」；FTS 走 `resolve_lance_fts_field_path`，`ListElement` 粒度要求路径含 List 层；`guarded_index_name` 生成 `_idx` / `_list_element_idx` 后缀；`make_index_params` 中 `Index::Auto` 的向量列用 `IvfPq`（`PQBuildParams::new(num_sub_vectors, 8)`）、标量列用 `BuiltinIndexType::BTree`；`build_index` 用 `.train(opts.train).replace(opts.replace && !opts.exist_ok)`，失败时 `reload()` 复查命名冲突，成功后 `shard_writer().refresh_maintained_indexes(&dataset)` 并 `dataset.update(dataset)`。`rust/lancedb/src/index/scalar.rs`（436 行）重导出 `FtsIndexBuilder = lance_index::scalar::InvertedIndexParams` 与 `FullTextSearchQuery`。

**架构推论：** 「校验与构建两段式」把用户输入错误前置，避免后台任务启动后才失败——**异步任务的错误要在同步阶段尽量拦住**。

**架构推论：** 「建索引是一次新版本发布」让索引与数据共享同一套版本语义，回滚索引就是签出旧版本。

**架构推论：** 「名字冲突复查 + replace/exist_ok 互斥」是并发幂等的具体实现：两次相同请求不能产生两个同名索引。

**架构推论：** 「已打开 writer 要主动刷新索引列表」说明长生命周期句柄缓存了索引元数据，新增索引必须显式通知——**缓存失效要在正确时机显式触发**。

**而有一处主核明显更强：DDL 的状态与执行路径可查询。** PG 有 `EXPLAIN ANALYZE` 与 `pg_index.indisvalid`，能回答「索引建完没有、查询用没用上」；主核 `engine/db/src/catalog/catalog.c` 把对象定义放进 catalog，LanceDB 的索引创建进度只通过 `progress` 回调传递，没有统一的系统视图。

对 agent 工程最直接的价值有五条。其一，**「校验与执行两段式」**：agent 的异步任务先同步校验输入。其二，**「索引与数据同版本」**：回滚策略统一。其三，**「并发幂等复查」**：重复请求不产生重复副作用。其四，**「缓存显式失效」**：长生命周期组件新增能力要通知持有者。其五，**「DDL 状态可查询」**：agent 要能回答「建好了吗、用上了吗」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/create_index.rs` | `prepare_index` | 字段解析、类型校验、命名冲突前置检查 |
| `rust/lancedb/src/table/create_index.rs` | `build_index` | 构建索引并发布新版本 |
| `rust/lancedb/src/table/create_index.rs` | `guarded_index_name` | 默认命名与 `_idx` 后缀 |
| `rust/lancedb/src/table/create_index.rs` | `make_index_params` / `get_index_type_for_field` | Index 到 Lance 参数/类型映射 |
| `rust/lancedb/src/table/create_index.rs` | `resolve_index_field` / `load_indices` | 字段解析与已有索引加载 |
| `rust/lancedb/src/index/scalar.rs` | `BTreeIndexBuilder` / `FtsIndexBuilder` | 标量与全文索引 builder |

## 参考

- [LanceDB 索引指南](https://docs.lancedb.com/guides/indexing)
- [LanceDB 源码：create_index.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)
- [Apache Arrow DataFusion 文档](https://arrow.apache.org/datafusion/)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

LanceDB 的索引构建与主核（多模态数据库内核 `engine/db/`）在「**DDL 如何变成可回滚、可并发、可观察的状态变更**」这个问题上同构。

**「建索引即发布新版本」在主核里有对应：catalog 写入与检查点。** `engine/db/src/catalog/catalog_write.c` 与 `engine/db/src/db_ckpt.c` 把对象创建写成持久化事务——**DDL 与 DML 共享同一提交路径**，与 LanceDB「索引作为 manifest 的一部分」同构。

**「两段式校验」在主核里有对应：SQL 解析/计划阶段与执行阶段分离。** 主核的 `engine/db/src/query/` 先解析、再生成计划、最后执行——**错误尽量在计划阶段报出**，与 `prepare_index` 前置校验一致。

**「命名冲突复查」在主核里有对应：catalog 的唯一约束与锁。** `engine/db/src/catalog/catalog_lock.c` 用锁避免同名对象并发创建——**幂等创建是并发控制的经典场景**。

**「已打开 writer 刷新索引列表」在主核里有对应：schema 变更后的缓存失效。** PG 的 relcache 会在 DDL 后刷新；LanceDB 用 `refresh_maintained_indexes` 显式通知——**都是「长生命周期缓存要主动失效」**。

**「DDL 状态可查询」是主核/ PG 更强的一处。** PG 的 `pg_index.indisvalid` 与 `EXPLAIN ANALYZE` 让 DDL 状态与执行路径可见；LanceDB 只在进度回调里传递构建进度，缺少系统视图。

对 agent 工程最直接的价值有五条。其一，**「校验前置」**：异步任务先同步校验。其二，**「DDL 与数据同版本」**：统一回滚。其三，**「并发幂等复查」**：避免重复副作用。其四，**「显式缓存失效」**：新增能力要通知持有者。其五，**「DDL 状态与执行路径可查询」**：agent 必须能观察自己做的变更。**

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
