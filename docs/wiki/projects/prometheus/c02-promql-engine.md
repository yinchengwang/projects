---
project: prometheus
feature: promql-engine
title: PromQL 引擎
page_type: feature
schema_version: 1
refs:
  - path: ./promql/engine.go
    symbols: [Engine, exec, EvalStmt]
---
## 一句话职责

`Engine` 是 PromQL 查询的生命周期管理器：源码注释原话是「Engine handles the lifetime of queries from beginning to end. It is connected to a querier.」它不解析语法（由注入的 `parser.Parser` 完成），不负责采集或存储，只把已解析的 `*parser.EvalStmt` 变成 `Vector` / `Matrix` / `Scalar` / `String` 结果。`promql/engine.go`（6006 行）把入口分成 `NewInstantQuery` 与 `NewRangeQuery`，两者都先构造 `query` 对象、再调 `exec`；`exec` 是唯一的执行总闸，注释写明「At this point per query only one EvalStmt is evaluated」，并在这一个函数里同时包住指标计数、查询日志、并发排队、超时/取消和 span 计时。

## 机制是什么

`EngineOpts` 是引擎的全部旋钮，逐项都写在字段注释里：`Timeout`、`MaxSamples`、`ActiveQueryTracker`；`LookbackDelta determines the time since the last sample after which a time series is considered stale`；`NoStepSubqueryIntervalFn` 是 `[30m:<step>]` 未写 step 时的默认子查询间隔；`EnableAtModifier` 与 `EnableNegativeOffset` 的注释都指出「as of Prometheus v2.33」本应默认开启，保留开关是给把引擎当库用的外部调用方；`EnableDelayedNameRemoval` 把 `__name__` 的移除推迟到最后一步，避免正则匹配该标签时触发重复 labelset 错误；`EnableNativeHistogramsAsClassic` 通过包装 `Queryable` 让 classic 选择器也能读到原生直方图，注释特别说明这只作用于本引擎读取的数据，不影响 remote-read API、federation 或 series API；`EnableQueryCost` 打开可热更新的 max series / max samples read / max query duration 三条护栏。

`Engine` 结构体持有 `timeout`、`maxSamplesPerQuery`、`lookbackDelta`、`activeQueryTracker`、`queryLogger`（配 `sync.RWMutex`）以及由 `queryLimitsLock sync.RWMutex` 保护的 `maxSeries` / `maxSamplesRead` / `maxQueryDuration`。`SetQueryLimits` 的注释明确「It is safe to call concurrently with query execution」，零值关闭对应限制，但零 `maxQueryDuration` 表示继续用 `-query.timeout`；`queryLimits()` 用 RLock 取快照。`NewEngine` 一次性建立 `engineMetrics`：summary `query_duration_seconds` 的目标分位是 `{0.5: 0.05, 0.9: 0.01, 0.99: 0.001}`，histogram `query_duration_histogram_seconds` 配 `NativeHistogramBucketFactor: 1.1`、`NativeHistogramMaxBucketNumber: 100`、`NativeHistogramMinResetDuration: 1 * time.Hour`，还有 `queries`、`queries_concurrent_max`、`query_log_failures_total` 等仪表。

错误类型就是执行边界的清单：`ErrQueryTimeout`（`query timed out in %s`）、`ErrQueryCanceled`、`ErrTooManySamples`、`ErrTooManySeries`、`ErrTooManySamplesRead`、`ErrStorage`，以及带 `ErrLimitAboveCeiling` 的单查询限额越界。`query` 结构体在注释里被称为 `Query` 接口的实现，字段包括原始查询串 `q`、`stmt parser.Statement`、计时器 `stats *stats.QueryTimers`、样本统计 `sampleStats`、可复用的结果 `matrix Matrix`、取消函数 `cancel`，以及 effective 限额。注意 `Statement()` 的注释警告「Calling this after Exec may result in panic」——结果矩阵复用与 AST 生命周期存在隐含契约。

## 怎么实现的

构造阶段：`newQuery` 先建一个裸的 `parser.EvalStmt{Start, End, Interval, LookbackDelta}`（此时 `Expr` 还是空的），把它塞进 `query.stmt`，并返回 `&es.Expr` 这个指针给上层填 AST。`resolveUintLimit` 与 `resolveDurationLimit` 的注释给出关键纪律：单查询覆盖值「may only lower the operator-set ceiling: a request equal to the ceiling is accepted, and a request above it is rejected with an ErrLimitAboveCeiling rather than clamped, so the caller learns its limit was not applied」。随后 `NewInstantQuery` / `NewRangeQuery` 调 `ng.parser.ParseExpr(qs)`，经过 `constructionError(ctx, ng.validateOpts(expr))` 与 `PreprocessExpr(expr, start, end, interval)` 才把 AST 写入 `*pExpr`。range 查询额外要求表达式类型必须是 `ValueTypeVector` 或 `ValueTypeScalar`，否则报 `invalid expression type %q for range query`。`PreprocessExpr` 先 `detectHistogramStatsDecoding`，再 `foldQueryContextFunctions`，再 `parser.Walk(&durationVisitor{step, queryRange})`，最后由 `preprocessExprHelper` 把 step-invariant 子树包成 `StepInvariantExpr`——注释说这是「at the highest level within the tree that is step invariant」，使常量子表达式只算一次。

`exec` 自身是一层严格的护栏：`currentQueries.Inc()` 配对 defer 中 `Dec()` 与 `querySamples` / `querySamplesRead` 累加；`q.executionContext(ctx)` 同时挂上超时与取消；query logger 的 defer 会拼 `params`（query、start、end、step，其中 step 由 `eq.Interval / (time.Second / time.Nanosecond)` 换算为秒）、`stats.NewQueryStats(q.Stats())`、spanID/traceID 与 `QueryOrigin{}` 里的自定义键值，最后 `logger.LogAttrs(context.Background(), slog.LevelInfo, "promql query logged", f...)`。`queueActive` 通过 `activeQueryTracker.Insert(ctx, q.q)` 排队，注释写「The active log guarantees that we don't run over MaxConcurrent queries」；`AcquireQuerySlot` 还允许不经过 `Exec` 的工作（例如 query cost 估算）借用同一个并发槽。

真正的求值在 `execEvalStmt`。它先用 `FindMinMaxTime(s)` 从 AST 反推 `[mint, maxt]`——注释说明会考虑 offsets、`@` modifiers、range selectors，`info()` 的隐式元数据选择也纳入边界，因为「SelectHints cannot expand the scoped Querier's time range」。拿到 `querier` 后立刻 `populateSeries`：对每个 `VectorSelector` 用 `getTimeRangesForSelector` 计算 start/end，设置 `SelectHints{Start, End, Step, Range, Func, By, Grouping}` 并调用 `querier.Select(ctx, false, hints, n.LabelMatchers...)`，把懒展开的 `UnexpandedSeriesSet` 挂在节点上。`extractFuncFromPath` 从路径上找最近的 function 或 aggregation，遇到 `BinaryExpr` 就停止；`extractGroupsFromPath` 只认 `AggregateExpr` 并映射 `!n.Without` 为 `By`。

`@` 修饰符由 `setOffsetForAtModifier(timeMilliseconds(s.Start), s.Expr)` 在求值前改写 selector 的 offset，注释解释「only 1 evaluation will be done on them」。随后构造 `evaluator`：字段 `startTimestamp` / `endTimestamp` / `interval` 全是毫秒；`maxSamples` 来自引擎；`lookbackDelta` 来自 `EvalStmt`；`budget` 是指向 `queryBudget` 的共享指针。即时查询被实现成「range evaluation with one step」：`s.Start.Equal(s.End) && s.Interval == 0` 时把 `interval` 设为 1，结果 `Matrix` 再按表达式类型收敛——`ValueTypeVector` 强制把点时间改成 `start`（注释：Point might have a different timestamp, force it to the evaluation timestamp as that is when we ran the evaluation），`ValueTypeScalar` 取 `mat[0].Floats[0].F`，`ValueTypeMatrix` 走 `sortMatrixResult`。

## 关键取舍

**源码事实：** `promql/engine.go`（6006 行）`type Engine struct` 注释「Engine handles the lifetime of queries from beginning to end.」；`EngineOpts.LookbackDelta` 注释「determines the time since the last sample after which a time series is considered stale」；`SetQueryLimits` 注释「It is safe to call concurrently with query execution」；`resolveUintLimit` 注释「a request above it is rejected with an ErrLimitAboveCeiling rather than clamped, so the caller learns its limit was not applied」。

**源码事实：** `exec` 注释「At this point per query only one EvalStmt is evaluated.」`queueActive` 注释「The active log guarantees that we don't run over MaxConcurrent queries.」`execEvalStmt` 里即时查询分支注释「Instant evaluation. This is executed as a range evaluation with one step.」以及强制时间戳的注释「Point might have a different timestamp, force it to the evaluation timestamp as that is when we ran the evaluation.」`FindMinMaxTime` 注释「takes into account offsets, @ modifiers, and range selectors」，内联注释「SelectHints cannot expand the scoped Querier's time range.」

**架构推论：** 其一，「构造期解析 + 执行期单语句」把语法错误、限额越界挡在排队之前。其二，「即时查询当一步 range 跑」消除两套求值器，代价是时间戳强制改写。其三，`FindMinMaxTime` 把 AST 的时间语义翻译成 `Querier(mint, maxt)` 的物理范围，是逻辑计划到存储裁剪的显式接口。其四，`queryBudget` 通过 panic 共享给子 evaluator，让超限在任意深度立即中断。其五，query logger 用 `context.Background()` 写日志，保证查询被取消后仍能落盘。

而有一处主核明显更强：**主核 `engine/db/` 的 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type` 能把每条 SQL 的实际算子耗时、等待事件、Buffer 命中逐节点暴露；Prometheus 虽然有 `stats.GetSpanTimer` 把 `QueryPreparationTime` / `InnerEvalTime` / `ResultSortTime` 分段计时，但它们只覆盖粗粒度阶段，没有算子树级别的「哪个 VectorSelector 拖慢了查询」视图**——并且引擎把误用直接 panic 掉（如 `invalid expression type` / `unhandled statement of type`），不如主核的 `pg_locks` / 错误码体系那样可在线诊断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `promql/engine.go` | `Engine` | 查询生命周期管理器与全部开关（6006 行） |
| `promql/engine.go` | `NewEngine` / `EngineOpts` | 指标注册与引擎配置 |
| `promql/engine.go` | `NewInstantQuery` / `NewRangeQuery` | 解析、校验、预处理入口 |
| `promql/engine.go` | `exec` | 计数、日志、排队、取消的总闸 |
| `promql/engine.go` | `EvalStmt` | 表达式 + 时间边界 + lookback |
| `promql/engine.go` | `execEvalStmt` | Querier 范围推导与求值 |
| `promql/engine.go` | `FindMinMaxTime` / `populateSeries` | AST 到存储选择 hint 的桥梁 |
| `promql/engine.go` | `evaluator` / `rangeEval` | 逐步求值、样本预算与复用 |

## 参考

- [Prometheus 源码：promql/engine.go](https://github.com/prometheus/prometheus/blob/main/promql/engine.go)
- [Prometheus 文档：Querying Prometheus](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [Prometheus 文档：Query API](https://prometheus.io/docs/prometheus/latest/querying/api/)
- [Prometheus 设计文档：PromQL](https://prometheus.io/docs/prometheus/latest/querying/operators/)

## 与主核 / AI 的关系

Prometheus 的 `Engine` 对应主核 `engine/db/` 的 **SQL 执行器 + 查询调度层**：`query` 对象 ≈ 一次 prepared statement 的执行态；`NewInstantQuery` / `NewRangeQuery` ≈ `EXPLAIN` 与带参数的 `EXECUTE` 两条入口；`queueActive` 的 `ActiveQueryTracker.Insert` ≈ 主核对并发会话的 admission control，`pg_locks` 能看到谁在等；`queryBudget` 的 `ErrTooManySeries` / `ErrTooManySamplesRead` ≈ 主核的 `statement_timeout` + `work_mem` 硬限；`promql_query_duration_seconds` ≈ `pg_stat_statements` 的慢查询统计。**具体对照**：`FindMinMaxTime` 把 AST 折算成 `[mint, maxt]` ≈ 主核优化器把 WHERE 谓词下推成索引扫描范围；`SelectHints{Step, Range, Func, By}` ≈ 主核 `EXPLAIN ANALYZE` 的 `Index Cond` / `Filter` 与聚合下推；`queryLogger` 把 query + stats + traceID 打成一条结构化日志 ≈ 主核的 `log_min_duration_statement` 与 `pg_stat_activity.query`。**主核更强的一处是算子树级可观测性与错误可诊断性**：主核有 `EXPLAIN (ANALYZE, BUFFERS)`、`pg_stat_activity.wait_event_type`、`pg_locks`，Prometheus 只有阶段级 span timer 和 panic 式错误。

对 agent 工程有五条启示。其一，**把解析/限额校验放在排队前**：agent 的工具调用先做静态校验，别让坏请求占执行槽。其二，**共享预算用显式对象传递**：agent 的多步工作流应有一个 `budget` 贯穿所有子步骤。其三，**即时路径复用范围路径**：agent 的单步与多步推理共用一套状态机可减少分叉。其四，**逻辑时间到物理范围要显式翻译**：agent 检索前先把语义时间窗折算成索引范围。其五，**结构化查询日志带 traceID**：agent 的每次工具调用都应能串起参数、统计与错误。
