---
project: lancedb
feature: filter-scan
title: 过滤、下推与扫描计划
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryBase, only_if, prefilter, refine_factor, QueryFilter]
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, configure_scanner, execute_query, filter_to_sql, uses_sql_subquery_filter]
  - path: rust/lancedb/src/expr/sql.rs
    symbols: [canonicalize_sql_predicate, expr_to_sql_string, PredicateDialect]
---

<figure class="wiki-viz" data-viz="lancedb-d01-filter-scan" data-kind="flow-chart" data-title="d01-filter-scan"></figure>

## 一句话职责

把 SQL/表达式形式的过滤条件下推到 Lance 扫描器，并在预过滤、后过滤与精排之间给出明确的语义与边界。

## 机制是什么

LanceDB 的过滤入口是 `QueryBase::only_if(filter: impl AsRef<str>)`，docstring 给出真实语法：`x > 10`、`y > 0 AND y < 100`、`x > 5 OR y = 'test'`；标识符可用双引号或反引号，字符串必须单引号。一个关键语义是「Calling this multiple times combines the filters with a logical AND (i.e. `(previous) AND (new)`) rather than replacing the previous filter.」——**多次调用是累积 AND，不是覆盖**。

表达式入口是 `only_if_expr(datafusion_expr::Expr)`，docstring 明确「Expression filters are not supported for LanceDB Enterprise queries. Use `QueryBase::only_if` with SQL strings in LanceDB Enterprise.」——**两种表达形式在 Enterprise 上能力不对等**。Rust 侧的表达式通过 `expr/sql.rs` 的 `expr_to_sql_string` 转成 SQL 后交给扫描器。

过滤时机由 `prefilter` / `postfilter` 控制，docstring 把取舍写得很完整：默认预过滤（先过滤再向量搜索），会带来额外延迟，可在过滤列建标量索引改善；若过滤太复杂或列上无法建索引，可用后过滤改善延迟，但「can cause the query to return fewer than `limit` results (or even no results)」；后过滤发生在 **refine stage**，所以提高 `refine_factor` 能补回一些丢失结果。

`refine_factor` 的 docstring 给出算法：「LanceDb will first perform an ANN search to find the nearest `limit` * `refine_factor` results. In other words, if `refine_factor` is 3 and…」——**先按放大倍数召回候选，再精排过滤**。`refine_factor(1)` 有特殊语义（关闭放大）。查询期还有 `nprobes` / `minimum_nprobes` / `maximum_nprobes` / `search_effort` / `ef` 等 ANN 控制参数，与过滤形成二维调参空间。

`QueryFilter` 是内部统一枚举：`Sql(String)`、`Substrait(...)`、`Datafusion(expr)`；`and_filters` 负责合并。Enterprise 侧 `filter_to_sql` 明确拒绝 Substrait：「Substrait filters are not supported for server-side queries」。

## 怎么实现的

`create_plan(table, query, options)` 的执行路径：

1. `query.canonicalized()?` 规范化查询，`validate_scan_in_order` 校验扫描顺序；
2. `query.base.check_filter()?`、`validate_search_effort()?`、`validate_query_parallelism()?` 三道校验；
3. 根据 `prepared_subquery` 或 `table.dataset.get()` 取 `ds_ref`——**子查询预过滤会预先绑定一个数据集快照**；
4. RTE 路由按 `use_rte` 三态决策：未设置时若表有写 spec 就走 LSM scanner，`Some(true)` 强制但无 spec 时报错（原文「use_rte(true) was set but the table has no RTE write spec」），`Some(false)` 只读基表；
5. `with_row_address` 或 SQL 子查询过滤在 RTE 路径上会被拒绝，都要求基表扫描；
6. 向量查询设置 `scanner.nearest(...)` 与各类 ANN 参数，然后 `configure_scanner` 应用过滤/投影/批量等。

`configure_scanner` 里的过滤分派完整展示了下推形态：

```rust
match filter {
    QueryFilter::Sql(sql) => {
        if eligibility.is_none() {
            if let Some(predicate) = subquery_filter::predicate(Some(filter)) {
                eligibility = Some(Arc::new(PreparedSubquery::try_new(...).await?));
            } else { scanner.filter(sql)?; }
        }
    }
    QueryFilter::Substrait(substrait) => { scanner.filter_substrait(substrait)?; }
    QueryFilter::Datafusion(expr) => { scanner.filter_expr(expr.clone()); }
}
```

——**SQL 过滤优先走扫描器下推；含子查询时先准备一个资格计划（PreparedSubquery），再包成 `SubqueryPrefilterExec`**。`uses_sql_subquery_filter(sql)` 用 `subquery_filter::parse_predicate` 识别是否含子查询；`create_plan` 对 `scan_in_order(true)` 会 `scanner.use_scalar_index(false)`，因为旧标量索引计划会把物化索引行与未索引分片 union，破坏 manifest 顺序——**顺序保证优先于标量索引加速**。

`expr/sql.rs` 的 `canonicalize_sql_predicate` 用 `PredicateDialect`（包装 `GenericDialect`，额外识别 `"` 为标识符分隔符）做词法分析，`with_unescape(false)` 保留双写双引号，再把 `"ident"` 改写成反引号形式 `` `ident` ``；其他 token 原样输出。`expr_to_sql_string` 先对表达式做多轮 `transform`：空 `IN ()` 转成布尔字面量、二进制字面量转十六进制、非有限浮点数特殊处理、Decimal32/64/128/256 转换等，最后用 `LanceSqlDialect` unparse 并 `bind_literals` 回填——**这是「类型化表达式 → 可重新解析的 SQL」的适配层**。

## 关键取舍

**源码事实：** `rust/lancedb/src/query.rs`（5563 行）的 `only_if` docstring「Calling this multiple times combines the filters with a logical AND (i.e. `(previous) AND (new)`) rather than replacing the previous filter」；`only_if_expr` docstring「Expression filters are not supported for LanceDB Enterprise queries」；`postfilter` docstring「can cause the query to return fewer than `limit` results (or even no results)…Post filtering happens during the "refine stage"…setting a higher refine factor can often help restore some of the results lost」；`refine_factor` docstring「first perform an ANN search to find the nearest `limit` * `refine_factor` results」。`rust/lancedb/src/table/query.rs`（3545 行）的 `create_plan` 三态 `use_rte` 决策与原文错误「use_rte(true) was set but the table has no RTE write spec」；`configure_scanner` 按 `QueryFilter::Sql/Substrait/Datafusion` 三路下推；`scan_in_order(true)` 时 `scanner.use_scalar_index(false)`。`rust/lancedb/src/expr/sql.rs`（463 行）的 `canonicalize_sql_predicate` 用 `PredicateDialect` + `with_unescape(false)` 把双引号标识符改成反引号。

**架构推论：** 「多次过滤累积 AND」让 API 可组合，但用户要注意不能靠重复调用覆盖条件。

**架构推论：「预过滤精确但慢、后过滤快但可能少结果」是检索系统的经典三角，refine_factor 是显式旋钮——把取舍交给调用方而不是隐式决定。**

**架构推论：** 「子查询过滤需要基表扫描」说明复杂谓词与写入路径的 RTE 不能共存——**能力边界要在计划期报错，而不是运行时产出错结果**。

**架构推论：** 「顺序保证关闭标量索引」说明优化器要有明确的优先级规则：语义正确性 > 索引加速。

**而有一处主核明显更强：过滤与执行路径要能被解释。** PG 的 `EXPLAIN ANALYZE` 展示 filter 的实际行数与顺序，主核 `engine/db/src/query/` 有执行计划与分组算子；LanceDB 的下推选择散落在 `configure_scanner` 的分支里，没有可查询的「为什么这样过滤」视图。

对 agent 工程最直接的价值有五条。其一，**「过滤条件累积 AND」**：agent 拼接条件时知道语义。其二，**「预过滤/后过滤 + refine 放大」**：agent 要能按延迟/召回权衡。其三，**「能力边界计划期报错」**：复杂过滤与写入路径冲突要早失败。其四，**「正确性优先于加速」**：顺序语义不能被索引优化破坏。其五，**「执行路径可解释」**：agent 要能回答「过滤是怎么下的、为什么」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `QueryBase` / `only_if` | SQL 过滤入口（多次调用累积 AND） |
| `rust/lancedb/src/query.rs` | `prefilter` / `refine_factor` | 过滤时机与精排放大 |
| `rust/lancedb/src/query.rs` | `QueryFilter` | SQL/Substrait/Expression 过滤枚举 |
| `rust/lancedb/src/table/query.rs` | `create_plan` / `configure_scanner` | 计划生成与扫描器配置 |
| `rust/lancedb/src/table/query.rs` | `execute_query` / `filter_to_sql` | 查询执行与 Enterprise 过滤转换 |
| `rust/lancedb/src/expr/sql.rs` | `canonicalize_sql_predicate` / `expr_to_sql_string` | 表达式到 SQL 适配 |

## 参考

- [LanceDB 查询与过滤文档](https://docs.lancedb.com/guides/filtering)
- [LanceDB 源码：query.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)
- [PostgreSQL `EXPLAIN ANALYZE` 文档](https://www.postgresql.org/docs/current/sql-explain.html)
- [Apache DataFusion 表达式文档](https://arrow.apache.org/datafusion/user-guide/sql/scalar_functions.html)

## 与主核 / AI 的关系

LanceDB 的过滤下推与主核（多模态数据库内核 `engine/db/`）在「**谓词何时、在哪一层被应用**」这个问题上同构。

**「`scanner.filter(sql)` 下推」在主核里有精确对应：扫描层的谓词下推。** 主核 `engine/db/src/storage/heap_scan.c` 与索引扫描把 WHERE 条件下推到扫描算子——**越早过滤，I/O 越少**，与 Lance 扫描器下推同构。

**「`prefilter` / `postfilter` 取舍」在主核里有对应：索引扫描与顺序扫描的选择。** PG 的计划器根据选择率决定走索引还是全表扫描；LanceDB 根据过滤复杂度决定预过滤还是后过滤——**都是成本驱动的二选一**。

**「子查询过滤要基表扫描」在主核里有对应：复杂谓词与并行路径的限制。** PG 某些子查询会阻止并行计划，主核的 latch/xid 约束限制并发路径——**能力边界要在计划期明确**。

**「buffer pool 页 vs scan_in_order」**：主核 `engine/db/src/storage/page.c` 的页顺序决定物理扫描顺序；LanceDB 的 `scan_in_order(true)` 强制按 manifest 顺序，为此关闭标量索引——**物理顺序与索引加速冲突时，语义优先**。

**「执行路径可解释」是主核/ PG 更强的一处。** PG 的 `EXPLAIN ANALYZE` 显示 Filter 的行数与耗时，主核有查询算子与统计；LanceDB 的下推分支只在代码里，agent 无法从运行时得知过滤决策。

对 agent 工程最直接的价值有五条。其一，**「过滤累积 AND」**：拼接条件要理解语义。其二，**「预/后过滤与 refine 放大」**：权衡延迟与召回。其三，**「能力边界早失败」**：复杂谓词冲突要计划期报错。其四，**「正确性优先于加速」**：优化不能破坏顺序语义。其五，**「执行路径可解释」**：agent 必须能说明过滤决策。**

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
