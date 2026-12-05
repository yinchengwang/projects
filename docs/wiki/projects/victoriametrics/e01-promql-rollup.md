---
project: victoriametrics
feature: promql-rollup
title: MetricsQL 滚动函数与窗口配置
page_type: feature
schema_version: 1
refs:
  - path: app/vmselect/promql/rollup.go
    symbols: [rollupFuncs, getRollupConfigs, rollupConfig, newRollupConfig, rollupFuncsRemoveCounterResets]
  - path: app/vmselect/promql/eval.go
    symbols: [EvalConfig, evalRollupFunc, evalExpr, evalRollupFuncWithoutAt]
---
## 一句话职责

查询执行的核心难点是「范围向量怎么变成瞬时向量」——`increase(metric[5m])` 里的 `[5m]` 是一个窗口，每个求值时刻都要在窗口内做一次折叠。`app/vmselect/promql/rollup.go` 用一张 `rollupFuncs` 注册表把几十个折叠函数登记成 `newRollupFunc`，再由 `getRollupConfigs` 把「函数名 + 窗口 + 步长 + lookback」翻译成一组 `rollupConfig`；`eval.go` 的 `EvalConfig` 提供求值参数、`evalRollupFunc` 负责逐节点求值。它不负责标签过滤（那是 `netstorage`），不负责存储检索。

## 机制是什么

`rollupFuncs` 是一张 `map[string]newRollupFunc`，把每个 MetricsQL 函数名映射到一个构造函数。条目形如 `"avg_over_time": newRollupFuncOneArg(rollupAvg)`、`"increase": newRollupFuncOneArg(rollupDelta)` 后面跟一句注释 `// + rollupFuncsRemoveCounterResets`、`"rollup": newRollupFuncOneOrTwoArgs(rollupFake)`。注意 `increase` / `rate` / `irate` 等映射到的**不是**同名函数而是基础函数（`rollupDelta` / `rollupDerivFast` / `rollupIderiv`）——真正的差异由辅助映射表补齐。

四张辅助表把「同名不同语义」的差异集中管理。`rollupFuncsRemoveCounterResets` 登记了需要先做「计数器复位修正」的 8 个函数（`increase`、`increase_prometheus`、`increase_pure`、`irate`、`rate`、`rate_prometheus`、`rollup_increase`、`rollup_rate`），注释写「contains functions, which need to call removeCounterResets over input samples before calling the corresponding rollup functions」。`rollupFuncsSamplesScannedPerCall` 记录每个函数**实际会扫多少样本**（1 或 2），注释「It is expected that the remaining rollupFuncs scan all the samples passed to them」——这是个为内存预估服务的表。`rollupFuncsCanAdjustWindow` 登记「VictoriaMetrics 可以延长回看窗口」的函数，注释解释了动机：「This is needed for returning the expected non-empty graphs when zooming in the graph in Grafana, which is built with `func_name(metric)` query」。`rollupFuncsKeepMetricName` 登记「不改变物理含义、因而不丢指标名」的函数。

`getRollupConfigs` 的签名把输入摊开：`(funcName string, rf rollupFunc, expr metricsql.Expr, start, end, step int64, maxPointsPerSeries int, window, lookbackDelta int64, sharedTimestamps []int64)`，返回 `(preFunc, []*rollupConfig, error)`。**返回 `preFunc` 是设计要点**：它不是配置的一部分，而是「在折叠之前对样本做的预处理」，`rollupFuncsRemoveCounterResets` 里为真的函数把 `preFunc` 设成 `removeCounterResets(values, timestamps, stalenessInterval)`。

**与 prometheus 的对照**：prometheus 的 PromQL 只有 `avg_over_time` 这类 `_over_time` 函数加 `rate`/`irate`，函数集合相对固定；MetricsQL 在此基础上扩出一整套 `rollup_*`（`rollup_rate`、`rollup_delta`、`rollup_candlestick`、`rollup_scrape_interval`…），并允许 `func_name(metric)` 省略窗口后自动调整回看窗口。**这种「可以自己延长窗口」的语义在 prometheus 里不存在**。

## 怎么实现的

`getRollupConfigs` 开头先算 `stalenessInterval`：默认等于 `lookbackDelta`，若非 0 则 `stalenessInterval += window`，注释给了两个理由——「window > stalenessInterval, see .../issues/8342」与「window captures prevValue in doInternal while removeCounterResets does not, see .../issues/8935」。这段注释是本页最值得读的地方：它说明**窗口与陈旧判定在边界上会互相吃掉对方的样本**，必须把两者相加才不会漏。

接着构造 `newRollupConfig` 闭包，把 `TagValue`、`Func`、`Start`、`End`、`Step`、`Window`、`MaxPointsPerSeries`、`MayAdjustWindow`、`LookbackDelta`、`Timestamps`、`isDefaultRollup`、`samplesScannedPerCall` 一次性填进 `rollupConfig`。其中 `MayAdjustWindow: rollupFuncsCanAdjustWindow[funcName]`、`samplesScannedPerCall: rollupFuncsSamplesScannedPerCall[funcName]`、`isDefaultRollup: funcName == "default_rollup"` 三处都是**查辅助表**而不是 switch，这样新增函数只需加表项。

然后是按函数名分支处理「多输出」家族。`appendRollupConfigs` 处理 `rollup` / `rollup_rate` / `rollup_deriv` / `rollup_increase` / `rollup_delta` / `rollup_candlestick`：从第二个参数里读 `tag`（`getRollupTag` 要求它必须是字符串字面量，空则报错「rollup tag cannot be empty」），`tag == ""` 时一次生成多个 config——`rollup` 生成 `min`/`max`/`avg` 三个，`rollup_candlestick` 生成 `open`/`close`/`low`/`high` 四个，各自带 `TagValue` 用于给结果打标签。`rollup_rate` / `rollup_deriv` 还会把 `preFunc` 包一层 `derivValues`，`rollup_increase` / `rollup_delta` 包一层 `deltaValues`。

求值侧，`EvalConfig` 的字段就是「一次查询的全部参数」：`Context`、`Start`/`End`/`Step`、`MaxSeries`、`MaxPointsPerSeries`、`QuotedRemoteAddr`、`MayCache`、`OptimizeRepeatedBinaryOpSubexprs`、`LookbackDelta`、`RoundDigits`、`EnforcedTagFilterss`、`CacheTagFilters`、`GetRequestURI`、`QueryStats`，还有私有的 `timestamps []int64` 与 `timestampsOnce sync.Once`（时间轴只算一次）。`evalRollupFunc` 先处理 `@` 修饰符：若 `re.At != nil` 就求值它、要求「must return a single series」、取第一个非 NaN 值转成毫秒时间戳，然后 `copyEvalConfig(ec)` 把 `Start`/`End` 都设成该时刻、调 `evalRollupFuncWithoutAt`，最后把单点结果**展开回原时间轴**（注释「expand single-point tss to the original time range」）。`evalRollupFuncWithoutAt` 则处理 `offset`：`re.Offset.Duration(ec.Step)` 算偏移后同样复制配置并平移 `Start`/`End`。

## 关键取舍

**源码事实：** `app/vmselect/promql/rollup.go` 的 `rollupFuncs` 是一张 `map[string]newRollupFunc`，条目形如 `"increase": newRollupFuncOneArg(rollupDelta) // + rollupFuncsRemoveCounterResets`；四张辅助表 `rollupFuncsRemoveCounterResets`（8 项）、`rollupFuncsSamplesScannedPerCall`（值为 1 或 2）、`rollupFuncsCanAdjustWindow`（注释提到 Grafana 缩放场景）、`rollupFuncsKeepMetricName`；`getRollupConfigs` 里 `stalenessInterval += window` 的两条 issue 依据（8342、8935）；`newRollupConfig` 填 `MayAdjustWindow` / `samplesScannedPerCall` / `isDefaultRollup`。`app/vmselect/promql/eval.go` 的 `EvalConfig` 字段含 `LookbackDelta`、`MaxPointsPerSeries`、`OptimizeRepeatedBinaryOpSubexprs`、私有 `timestamps` + `timestampsOnce`；`evalRollupFunc` 对 `@` 修饰符要求单序列并展开回原时间轴，`evalRollupFuncWithoutAt` 处理 `offset`。

**架构推论：** 其一，**「注册表 + 辅助表」而不是大 switch**，让新增函数变成加一行映射加一个函数，语义差异用表表达。其二，**`preFunc` 与 `rollupConfig` 分离**，因为预处理对整条序列做一次、折叠对每个窗口做一次，混在一起会重复预处理。其三，**`samplesScannedPerCall` 这种「元数据表」**服务于内存预估——知道每个函数只看 1 或 2 个样本，就能提前算出这次查询要扫多少。其四，**`MayAdjustWindow` 把「产品体验」写进引擎**：Grafana 缩放时窗口不变会导致空图，于是引擎自己延长回看窗口，这是把 UI 需求下沉到查询层的典型案例。其五，**`@` 与 `offset` 都用「复制配置 + 平移时间轴 + 事后展开」**，避免把修饰符逻辑渗透进每个折叠函数。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询有**统一的表达式中枢**：所有算子走同一套 `query/` 层执行器，有共同的代价模型、共同的表达式树与共同的 `EXPLAIN` 输出。VictoriaMetrics 的 MetricsQL 求值是**按节点类型分派的一长串 `if`**（`evalExprInternal` 里依次判 `MetricExpr`、`RollupExpr`、`FuncExpr`、`AggrFuncExpr`、`BinaryOpExpr`…），每类节点各自实现求值、各自决定是否缓存，没有统一的算子接口。主核在查询执行架构上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `app/vmselect/promql/rollup.go` | `rollupFuncs` | 函数名 → 构造函数的总注册表 |
| `app/vmselect/promql/rollup.go` | `rollupFuncsRemoveCounterResets` | 需先做计数器复位修正的函数集合 |
| `app/vmselect/promql/rollup.go` | `getRollupConfigs` | 生成 `preFunc` 与一组 `rollupConfig` |
| `app/vmselect/promql/rollup.go` | `rollupConfig` / `newRollupConfig` | 单次折叠的全部参数 |
| `app/vmselect/promql/eval.go` | `EvalConfig` | 一次查询的全部求值参数 |
| `app/vmselect/promql/eval.go` | `evalRollupFunc` | 处理 `@` 修饰符并展开结果 |
| `app/vmselect/promql/eval.go` | `evalRollupFuncWithoutAt` | 处理 `offset` 并进入折叠 |
| `app/vmselect/promql/eval.go` | `evalExpr` | 表达式树求值入口 |

## 参考

- [MetricsQL 函数参考](https://docs.victoriametrics.com/metricsql/)
- [VictoriaMetrics 源码：app/vmselect/promql/rollup.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/app/vmselect/promql/rollup.go)
- [VictoriaMetrics 源码：app/vmselect/promql/eval.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/app/vmselect/promql/eval.go)

## 与主核 / AI 的关系

主核 `engine/db/` 的对应物是**聚合与窗口函数的执行器**：`query/` 层把 `GROUP BY`、窗口帧、聚合函数翻译成统一的执行节点，代价模型决定是否用哈希聚合还是排序聚合。VictoriaMetrics 的 rollup 没有代价模型，它把「每个时间窗口内怎么折叠」写成了几十个独立函数，靠一张注册表分派。

**具体对照**：`rollupFuncs` ≈ 主核 `pg_proc` 里的聚合函数目录，都是「名字 → 实现」的映射，但主核可 `CREATE FUNCTION` 扩展、VM 只能改代码；`rollupConfig.Window` ≈ 主核窗口函数的 `ROWS/RANGE BETWEEN` 帧定义，但 VM 的窗口是**按时间对齐的固定区间**而非按行；`preFunc` 的 `removeCounterResets` ≈ 主核的 `FILTER (WHERE ...)` 前置过滤，都是「在主体计算前先改样本」；`MayAdjustWindow` ≈ 主核的 `enable_seqscan` 这类 planner GUC——都是把「工具行为」做成引擎开关，但主核有代价模型判断、VM 是硬编码白名单。**主核更强的一处**是窗口语义的统一：主核所有窗口函数共用一套帧语义，VM 每个 rollup 函数自己解释窗口。

对 agent 工程直接的启示有五条。其一，**「注册表 + 辅助语义表」代替巨型分支**：新增能力只加映射项，语义差异用表表达而不是改主流程。其二，**「预处理与主体计算分离」**：`preFunc` 只跑一次，折叠跑 N 次，混在一起会重复劳动。其三，**「把每个算子的读取量做成元数据」**：`samplesScannedPerCall` 让内存预估变成查表。其四，**「修饰符用'复制配置 + 平移 + 展开'实现」**：`@` 与 `offset` 都不污染折叠函数。其五，**「把下游产品需求显式写进引擎」**：`MayAdjustWindow` 的注释直接点名 Grafana，这种「承认引擎为某类客户端做适配」的诚实比隐藏特例更好维护。
