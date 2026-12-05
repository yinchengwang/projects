---
project: influxdb
feature: query-execution
title: DataFusion 扫描、InfluxQL 重写与 chunk 剪枝
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_query_executor/src/lib.rs
    symbols: [QueryExecutorImpl, QueryTable, supports_filters_pushdown, CreateQueryExecutorArgs]
  - path: influxdb3_query_executor/src/query_planner.rs
    symbols: [Planner, SqlQueryPlanner, InfluxQLQueryPlanner]
  - path: core/iox_query/src/pruning.rs
    symbols: [prune_chunks, ChunkPruningStatistics, PruningObserver, NotPrunedReason]
  - path: core/data_types/src/lib.rs
    symbols: [Statistics, ColumnSummary]
---
## 一句话职责

把一条 SQL 或 InfluxQL 变成针对「内存缓冲 chunk + 已落盘 Parquet 文件」的物理计划，并在扫描前用统计信息把不可能命中的 chunk 剔掉——这是 InfluxDB 3 查询侧的全部自有代码，其余都委托给 DataFusion。

## 机制是什么

InfluxDB 3 的查询侧没有自己的执行器。`QueryExecutorImpl` 的字段清单就能说明这一点：`catalog`、`write_buffer`、`exec: Arc<Executor>`（来自 `iox_query::exec`）、`datafusion_config`、`query_execution_semaphore`、`query_log`、`telemetry_store`、`sys_events_store`、`started_with_auth`，以及一个 `processing_engine: Arc<OnceLock<Arc<ProcessingEngineManagerImpl>>>`（注释解释「Uses `Arc<OnceLock<...>>` for post-construction initialization, since `ProcessingEngineManagerImpl` requires a `QueryExecutor` reference to initialize」）。**它自己只做三件事：把表注册成 DataFusion 的 `TableProvider`、把两种查询语言翻成逻辑计划、把执行并发与日志管起来。**

`QueryTable` 是表提供者的实现，三个字段 `db_schema`、`table_def`、`write_buffer` 都是 `Arc`，注释没写但含义清楚：**查询开始时抓到的 schema 快照，中途不会被目录变更影响**。`TableProvider` 的实现逐项看：

- `schema()` 直接 `self.table_def.schema.as_arrow()`；
- `table_type()` 返回 `TableType::Base`；
- `supports_filters_pushdown` 返回 `vec![TableProviderFilterPushDown::Inexact; filters.len()]`——**全部标成 Inexact**，含义是「我会用过滤器做剪枝，但不能保证完全过滤，DataFusion 你还要再判一次」；
- `scan(...)` 先 `self.chunks(ctx, projection, &filters, limit)?` 收集 chunk，逐个 `builder.add_chunk(chunk)` 喂给 `ProviderBuilder::new(table_name, schema)`，最后 `provider.scan(...)` 交出执行计划。

`chunks()` 里有一段常被忽略但很关键的逻辑：先 `ChunkFilter::new(&self.table_def, filters)` 从谓词里抽出时间边界与 tag 字面量保证，然后查 `self.db_schema.get_retention_period_cutoff_ts_nanos(now, &table_id)`。如果表有保留期，就把 `buffer_filter.time_lower_bound_ns` 提成 `lb.max(retention_period_cutoff.timestamp_nanos())` 或直接设为 cutoff——**保留期在查询侧变成一次「抬高时间下界」**，于是「已过期但还没被后台删的文件」直接被剪掉，不需要等 `RetentionPeriodHandler` 跑。没有保留期时走一条早退分支，直接调 `get_table_chunks`。

计划构造在 `query_planner.rs` 的 `Planner`。它的 doc comment 说明了存在理由：「A query planner for creating physical query plans for SQL/InfluxQL queries made through the REST API using a separate threadpool.」——**独立线程池**，因为规划本身可能是 CPU 密集的（谓词改写、常量折叠），不该占用执行线程。`new` 里 `ctx.child_ctx("rest_api_query_planner")` 建子上下文。

`sql(...)` 走 `SqlQueryPlanner::new()`，先 `planner.logical_plan(query, params, &ctx).await?` 再 `ctx.create_physical_plan(&logical_plan).await`。`influxql(...)` 走 `InfluxQLQueryPlanner::statement_to_plan(statement, params, &ctx).await?`，然后**多做一次 schema 合并**：建物理计划后取 `input_schema`，把 `logical_plan.schema().metadata()` 合并进去，用 `SchemaExec::new(input, schema)` 包一层。注释只说「A physical operator that overrides the `schema` API, to return an amended version owned by `SchemaExec`. The principal use case is to add additional metadata to the schema.」——**InfluxQL 的输出需要额外的 schema 元数据**（比如 measurement 名与 tag 的映射），而这些信息在逻辑计划里而不在物理计划里。

剪枝在 `core/iox_query/src/pruning.rs`。`prune_chunks(table_schema, chunks, filters)` 把所有 chunk 的 `stats()`、`schema()` 收成 `Summary`，把多个过滤器 `reduce(|a, b| a.and(b))` 合成一个表达式；没有过滤器就返回 `Err(NotPrunedReason::NoExpressionOnPredicate)`——**「没得剪」是一种成功且被显式表达的结果**。然后 `prune_summaries(ChunkPruningStatistics::new(table_schema, &summaries), &filter_expr)` 返回 `Vec<bool>`，「`false` indicates that the predicate can be proven to evaluate to `false` for every single row」。

`NotPrunedReason` 三个值给了三类原因：`NoExpressionOnPredicate`、`CanNotCreatePruningPredicate`、`DataFusionPruningFailed`。`PruningObserver` 的 `could_not_prune` 注释强调「pruning is optional and _only_ improves performance but its lack does not affect correctness, this will NOT lead to a query error」——**剪枝失败不报错**，只是退化成全扫。这个声明让剪枝可以从任何一层安全地放弃。

`Statistics` / `ColumnSummary` 是剪枝的输入形态，来自 `core/data_types`。每个 chunk 带自己的时间范围与每列的 min/max/null 计数，`parse/persist` 两侧都填：`create_chunk_statistics(Some(row_count), &schema, Some(timestamp_min_max), &NoColumnRanges)` 在落盘侧填行数与时间范围，列级范围留空（`NoColumnRanges`）——**内存 chunk 的列级统计还不全**，这是剪枝精度的现实边界。

## 怎么实现的

一次查询的完整路径：

1. HTTP 层解析出 SQL 或 InfluxQL，`QueryExecutorImpl` 用 `query_execution_semaphore` 限并发（`AsyncSemaphoreMetrics::new(&metrics, &[("semaphore", "query_execution")])` 打点），然后交给 `Planner`；
2. `Planner` 调对应语言的 planner 得到逻辑计划，`create_physical_plan` 得到物理计划；
3. DataFusion 在规划/执行到 `QueryTable` 时调 `scan`；
4. `scan` → `chunks` → `write_buffer.get_table_chunks(...)`（或 `get_table_chunks_and_parquet_files`），后者按 `ChunkFilter` 过滤缓冲 chunk 与已落盘文件；
5. chunk 集合进 `ProviderBuilder`，`provider.scan` 产出实际执行计划；
6. 执行期在 chunk 级用 `prune_chunks` 判定「这个 chunk 一定没有命中行」，跳过的 chunk 不打开、不读字节。

第 6 步的收益在 Parquet 侧最明显：一个 chunk 对应一个 Parquet 文件时，剪枝成功意味着**一次对象存储 GET 都不用发**。`PruningObserver` 的 `was_pruned` / `was_not_pruned` 两个回调就是给这类计数用的。

第 4 步的时间过滤有两条独立的来源：谓词里的时间条件，与保留期截止时间。`chunks()` 把两者合并成「下界取更大者」，这让「保留期已过但数据还在桶里」的文件被过滤掉。这个设计与 `RetentionPeriodHandler` 形成双保险：**查询侧立刻正确，物理删除可以慢慢来**。

`ProviderBuilder` 的 `add_chunk` 接受 `Arc<dyn QueryChunk>`，而 `QueryChunk` 是缓冲 chunk（`BufferChunk`）与 Parquet chunk（`ParquetChunk`）的共同接口，两个实现都在 `influxdb3_write/src/chunk.rs`。也就是说**查询侧对「数据在内存还是对象存储」不做区分**，只在 `stats()` 与读取路径上不同——这是把「缓冲与文件」统一成一个抽象的关键接口。

订阅与数量限制还有两处细节：`QueryExecutorImpl` 构造时注册 `LAST_CACHE_UDTF_NAME`（`last_cache`）与 `DISTINCT_CACHE_UDTF_NAME`（`distinct_cache`）两个表函数（源码里 `lib.rs` 的 643 与 650 行附近），于是缓存可以被 SQL 直接查；`query_log` 记录每条的 `QueryText`、`StateReceived`、`QueryCompletedToken`，用于系统表与可观测性。

## 关键取舍

**源码事实：** `QueryExecutorImpl` 的字段清单与 `processing_engine: Arc<OnceLock<...>>` 注释；`supports_filters_pushdown` 返回 `vec![TableProviderFilterPushDown::Inexact; filters.len()]`；`chunks()` 里 `time_lower_bound_ns = lb.max(retention_period_cutoff.timestamp_nanos())` 与无保留期的早退分支；`Planner` 的「using a separate threadpool」；`influxql` 的 `SchemaExec` 与「add additional metadata to the schema」；`prune_chunks` 的 `filters.iter().cloned().reduce(|a, b| a.and(b))` 与 `NoExpressionOnPredicate`；`prune_summaries` 的 `Vec<bool>` 语义「`false` indicates that the predicate can be proven to evaluate to `false` for every single row」；`PruningObserver::could_not_prune` 的「pruning is optional and _only_ improves performance」；`create_chunk_statistics(... , &NoColumnRanges)`；`last_cache` / `distinct_cache` 两个 UDTF 的注册。

**架构推论：**

- **把过滤器标成 Inexact 是唯一正确的选择**：InfluxDB 的剪枝基于 min/max 与 tag 保证，能证明「没有」但不能证明「全是」，所以必须让 DataFusion 保留一份精确过滤。
- **保留期在查询侧生效**，意味着保留期是一个「逻辑可见性」属性而不是「物理存在性」属性。这让删除变成纯后台优化，读路径不必等它。
- **两种查询语言共用一套 chunk 抽象**，所以剪枝、缓存、UDTF 都只写一遍；代价是 InfluxQL 需要 `SchemaExec` 补元数据。
- **剪枝失败不报错**是刻意的容错边界：任何新的统计字段缺失都只是退化成全扫，不会让查询失败。

**而有一处主核明显更强：** 主核 `engine/db/src/btree/btree_cursor.c` 与 `heap_scan.c` 的扫描是**索引驱动的**：B 树给出精确的 key 区间，堆扫描按元组可见性逐行判定，代价模型能区分「走索引」与「全表扫」。InfluxDB 3 的扫描是**统计驱动的**：只有 chunk 级 min/max，没有二级索引，谓词命中率低时只能整文件读。主核还有 `db_stmt.c` 的 `EXPLAIN` 输出让「估算 vs 实际」可对照；InfluxDB 3 的 `PruningObserver` 只给了「剪了/没剪/剪不了」三态计数，没有代价反馈回路。换来的是：InfluxDB 3 不需要维护任何索引结构，写入路径上没有任何随机写放大——在时序场景里，时间范围的 min/max 几乎总是最有效的过滤维度，这个取舍是成立的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_query_executor/src/lib.rs` | `QueryExecutorImpl` | 目录 + 写缓冲 + DataFusion 执行器 + 并发闸门 |
| `influxdb3_query_executor/src/lib.rs` | `QueryTable` | 把一张表注册成 DataFusion 的 `TableProvider` |
| `influxdb3_query_executor/src/lib.rs` | `supports_filters_pushdown` | 全部标成 Inexact，剪枝后仍由引擎精确过滤 |
| `influxdb3_query_executor/src/lib.rs` | `CreateQueryExecutorArgs` | 构造参数：目录、缓冲、执行器、指标、并发上限 |
| `influxdb3_query_executor/src/query_planner.rs` | `Planner` | 独立线程池上的联合规划器 |
| `influxdb3_query_executor/src/query_planner.rs` | `SqlQueryPlanner` | SQL 到逻辑计划的转换入口 |
| `influxdb3_query_executor/src/query_planner.rs` | `InfluxQLQueryPlanner` | InfluxQL 语句到逻辑计划，并补 schema 元数据 |
| `core/iox_query/src/pruning.rs` | `prune_chunks` | 把多 chunk 的统计收成摘要后统一判定 |
| `core/iox_query/src/pruning.rs` | `ChunkPruningStatistics` | 实现 DataFusion 的 `PruningStatistics` |
| `core/iox_query/src/pruning.rs` | `PruningObserver` | 剪了 / 没剪 / 剪不了三态回调 |
| `core/iox_query/src/pruning.rs` | `NotPrunedReason` | 没有谓词、建不出剪枝谓词、引擎失败三因 |
| `core/data_types/src/lib.rs` | `Statistics` | chunk 级统计：行数、时间范围、列摘要 |
| `core/data_types/src/lib.rs` | `ColumnSummary` | 单列的 min/max/null 计数 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [Apache DataFusion 的 TableProvider 文档](https://docs.rs/datafusion/latest/datafusion/datasource/trait.TableProvider.html)
- [InfluxQL 语言参考](https://docs.influxdata.com/influxdb3/core/reference/influxql/)
- [DataFusion 的谓词下推与剪枝设计说明](https://datafusion.apache.org/blog/2024/07/31/datafusion-parquet-pruning/)
- [InfluxDB 3 Core 的 SQL 查询文档](https://docs.influxdata.com/influxdb3/core/query-data/sql/)

## 与主核 / AI 的关系

主核 `engine/db/` 的查询是**索引驱动 + 代价模型**，InfluxDB 3 的查询是**统计驱动 + 引擎委托**。两者在「要不要自己写执行器」上给出了相反答案。

**其一，执行器的归属。** 主核自己实现了解析、绑定、优化、执行，`engine/db/src/query/` 与 `engine/db/src/spi/` 是它的核心资产；InfluxDB 3 直接复用 DataFusion，自研代码只覆盖「表提供者」与「谓词抽取」两层。前者的收益是可控的代价模型与可解释的 `EXPLAIN`，后者的收益是「十年积累的向量化执行与优化规则白拿」。

**其二，过滤的粒度。** 主核能走 B 树 key 区间，过滤成本与命中行数成正比；InfluxDB 3 只能按 chunk 剪枝，过滤成本与「未被剪掉的 chunk 大小」成正比。前者的最坏情况是索引不适用时的全表扫，后者的最坏情况是「一个 chunk 覆盖整个时间范围」。

**其三，可见性与保留期。** `chunks()` 把保留期截止时间抬成时间下界，这个动作在主核里对应的是 MVCC 的 `xmin` 判定——两者都在读路径上做「逻辑删除」，但主核的判据是版本，InfluxDB 3 的判据是时间戳。前者能表达「这行对某事务不可见」，后者只能表达「这段时间之前的数据都不要了」。

**其四，缓存的可查询性。** InfluxDB 3 把 last cache 与 distinct cache 注册成表函数，于是「预聚合结果」与「原始数据」在 SQL 里是平级的；主核没有等价的「物化视图表函数」，预聚合要靠用户自己建表。这一条 InfluxDB 3 反而更顺手。

对 agent 工程的启示：**一，把「复用」与「自研」的边界画在接口上**，`QueryTable` 只实现 `TableProvider`，其余全交给引擎——边界清楚了，升级引擎不会牵动业务逻辑。**二，`Inexact` 是剪枝型系统的默认答案**，「能排除但不能保证」的过滤器必须让下层再判一次。**三，剪枝失败要能安全退化**，`NotPrunedReason` 三个值加一句「does NOT lead to a query error」，让统计字段演进不再需要联动所有查询路径。**四，把保留期做成读路径的过滤条件**，物理删除就能异步化，用户感知不到延迟。**五，缓存要能被查询语言直接访问**，表函数是最短的路径。
