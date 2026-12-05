---
project: openobserve
feature: promql-engine
title: PromQL 兼容求值引擎
page_type: feature
schema_version: 1
refs:
  - path: src/promql/src/lib.rs
    symbols: [DEFAULT_LOOKBACK, MAX_DATA_POINTS, TableProvider, align_start_end]
  - path: src/promql/src/parser.rs
    symbols: [parse]
  - path: src/promql/src/engine/mod.rs
    symbols: [Engine, exec]
  - path: src/promql_service/src/service.rs
    symbols: [MetricsQueryRequest]
---
## 一句话职责

这条机制负责把一条 PromQL 表达式（`rate(http_requests_total{job="api"}[5m])` 这种）解析成语法树、再对一个时间窗口求值出序列数据。它是**独立于 SQL 路径的第二套求值引擎**：不走 DataFusion 的逻辑计划，而是自己遍历 AST、按算子语义逐步算。它不负责把指标写进存储（那是 `a01`/`a02`），也不负责 SQL 查询的分区与扫描（那是 `c01`/`d01`）。它要回答的问题是：**PromQL 里那些 Prometheus 特有的语义（lookback、步长对齐、区间向量、`@` 修饰符、聚合去标签）怎么在这套存储上落地。**

## 机制是什么

`promql` crate 分成六层，从下往上：

**一、解析层 `parser`。** `parse(query)` 做两件事：用 `LEGACY_FUNCTIONS: OnceLock<Result<(), String>>` 一次性注册 `holt_winters` 这个「老版本 Prometheus 有、新版解析器里没有」的平滑函数（`Function::new("holt_winters", vec![Matrix, Scalar, Scalar], 0, Vector, false)`），再用 `parser::parse(query)` 得到 `Expr`，最后用 `SupportedModifiers` 这个 `ExprVisitor` 遍历整棵树、**拒绝所有 binary fill 修饰符**（`fill` / `fill_left` / `fill_right`，报 `Unsupported binary fill modifier`）。后者的注释是 `Preserves the legacy smoothing function and rejects modifiers the evaluator cannot execute.`——**解析成功不等于能求值，所以要在解析期就把「求值器做不到的语法」挡掉**。

**二、AST 辅助层 `ast`。** 一堆专项 visitor：`at_modifier`（`@` 时间戳固定，导出 `Pin` 与 `uses_at`）、`label_usage`（推导需要哪些标签、哪些在根被丢掉）、`name_visitor`、`result_order`、`rewrite`、`selector_visitor`、`selector_window`（区间向量的窗口）、`subquery_grid`、`timestamp_selector`、`tree`、`visitor`。这一层的存在说明**求值不是简单的递归求值**——很多语义要从 AST 里静态推出来（比如「这个查询根本不需要标签」）。

**三、数据接入层 `TableProvider` trait。** 这是 crate 与宿主（OpenObserve）之间的唯一接口，文档注释写得很细：`create_context(...)` 为「一个 selector 在一个时间范围」创建若干 `ScanContext`；**每个返回的 `ScanContext` 必须自带它该从哪个 `ScanSource` 读**，且注释明确：`the evaluator reads exactly that source and never retries a context another way`。参数 `streaming: bool` 决定「调用方会不会逐序列消费 `HashSorted`/`Blocks`」——只有流式调用方才允许 provider 返回 `Blocks`（按 range 读文件，不预先缓存和索引选择）；物化调用方传 `false` 并读 `Table`。

`ScanContext` 五个字段：`ctx: SessionContext`（DataFusion 会话）、`schema`、`scan_stats`、`keep_filters`（注释：`false once an exact index selection has applied the matchers`）、`source: ScanSource`、`warnings`（注释：`Errors from nodes that were skipped, so the data read may be incomplete`）。`ScanSource` 三态：`Table`（普通表，物化路径整体加载）、`HashSorted`（表已按 `(__hash__, _timestamp)` 声明有序，逐系列流式读）、`Blocks(Arc<MetricsBlockScan>)`（直接读 MIDX 块，逐系列流式读）。`streams()` 返回 `!matches!(self, Table)`。

**四、求值层 `engine`。** `Engine` 六字段：`trace_id`、`ctx: Arc<PromqlContext>`、`eval_ctx: EvalContext`、`label_selector: HashSet<String>`、`skip_labels: bool`、`result_type: Option<String>`、`has_at_modifier: bool`。`exec(prom_expr)` 先做三件预处理再进入求值：`self.label_selector = grouping_labels(prom_expr)`（只加载需要的标签列）、`self.skip_labels = !query_exemplars && !query_data && labels_dropped_at_root(prom_expr)`（注释：`If true, the query provably discards all labels (e.g. sum(rate(m[5m])) without a modifier), so series labels are never loaded at all`）、`self.has_at_modifier = uses_at(prom_expr)`。然后走一条三级快速路径：`exec_root_range_selector` → `exec_root_subquery` → `exec_expr`。

**五、算子层。** `engine/` 下按 PromQL 语义分文件：`aggregate`、`at_modifier`、`call`、`selector`、`streaming`、`subquery`；`aggregations/` 有 `avg`/`count`/`count_values`/`dispersion`/`extrema`/`group`/`limit`/`max`/`min`/`quantile`/`rank`/`stddev`/`stdvar`/`sum`；`functions/` 有 `absent`/`absent_over_time`/`avg_over_time`/`changes`/`clamp`/`count_over_time`/`deriv`/`extrapolated`/`first_over_time`/`histogram`/`holt_winters`/`idelta`/`irate`/`label_join`/`label_replace`/`last_over_time`/`mad_over_time`/`math_operations`/`max_over_time`/`min_over_time`/`predict_linear`/`present_over_time`/`quantile_over_time`/`resets`/`scalar`/`sort`/`stddev_over_time`/`stdvar_over_time`/`sum_over_time`/`time_operations`/`ts_of_over_time`/`vector`。`binary/` 分 `scalar_operations` 与 `vector_operations`。

**六、服务层 `promql_service`。** `MetricsQueryRequest` 是 HTTP 契约：`query`、`start`、`end`、`step`、`query_exemplars`、`use_cache`、`search_type`、`search_event_context`、`regions`、`clusters`。它的 `From` 实现把它翻成集群 RPC 的 `MetricsQueryRequest`（`MetricsQueryStmt` 里 `query_data: false`、`label_selector: vec![]`），并生成 trace_id 切前 7 位作为 `job`。

## 怎么实现的

**步长与起止时间有三层对齐函数，各自服务不同目的。** `round_step(step)` 先把 step 向下取整到秒（`step -= step % second`）；`step == 0` 返回 `DEFAULT_STEP`（15 秒）；`step > 60s` 再取整到分钟倍数；`step > 10s` 取整到 5 秒倍数。`align_start_end(start, end, step)` 把 start 向下取整、end 向上取整到 step 的整数倍。`adjust_start_end(start, end, step)` 先在点数太少时（`points < MIN_TIMESERIES_POINTS_FOR_TIME_ROUNDING = 10`）原样返回，否则 `align_start_end` 之后再用 `while new_points > points { end -= step }` 把点数压回原值。**后者的注释给出了根本理由：`Round start and end to values divisible by step in order to enable response caching.`**——时间范围不对齐，缓存键就永远命中不了。

**三个常量各有明确出处。** `DEFAULT_LOOKBACK = 5 分钟`（Prometheus 的默认回看窗口，用于把「瞬时向量」在时间轴上定位）、`MINIMAL_INTERVAL = 1 秒`（最小分辨率）、`MAX_DATA_POINTS = 256`（注释：`Width of panel: window.innerWidth / 4`——**这个数来自前端面板宽度**，是产品约束而不是存储约束）、`DEFAULT_MAX_POINTS_PER_SERIES = 30000`。把「前端面板宽度」写进后端常量并注明，是这套代码里少见的跨界注释。

**求值的入口有三级快速路径，这是性能设计的关键。** `Engine::exec` 里：

```
match self.exec_root_range_selector(prom_expr).await? {
    Some(value) => value,
    None => match self.exec_root_subquery(prom_expr).await? {
        Some(value) => value,
        None => self.exec_expr(prom_expr).await?,
    },
}
```

**「根节点就是区间选择器」与「根节点就是子查询」是两种最常见、也最容易特化的形态**，为它们各开一条快路径，就能在「整条查询只是取一个窗口的原始数据」时跳过通用求值的开销。这不是缓存，是**控制流特化**。

**`@` 修饰符的处理是「先判有没有、再按需 pin」。** `exec_expr` 开头：`if self.has_at_modifier && let Pin::At(at) = pin(prom_expr)? && prom_expr.value_type() != ValueType::Matrix { return self.exec_pinned(prom_expr, at).await; }`。三个条件按代价从低到高排列：先看整棵树有没有 `@`（`uses_at` 在 `exec` 里算一次），有才逐节点算 `pin`，且**区间向量（Matrix）不参与 pin**——注释：`a range vector has no value to repeat, the call around it is what gets pinned`。

**`skip_labels` 是「静态证明不需要标签」的优化。** `labels_dropped_at_root(prom_expr)` 判断「这个表达式在根节点就把所有标签丢掉了」（典型：不带 modifier 的 `sum(...)`）。成立且未要求 exemplars/data 时，`skip_labels = true`，此时**连标签列都不读**。这与 `label_selector = grouping_labels(prom_expr)`（只读需要的标签列）是同一族优化的两个层次：前者是「一列都不读」，后者是「只读这几列」。

**标量与向量的混合运算有专门的分支。** `exec_expr` 的 `Binary` 分支先把两侧各过一遍 `scalar_operand(...)`，再按 `value_type()` 判断哪边是 Scalar，然后分派：两个 `Float` 走 `binary::scalar_binary_operations`；`Matrix` 与「单序列 `Matrix`（实为标量）并且右侧是 scalar」走 `binary::vector_step_scalar_bin_op`。源码注释点明这个特例的必要性：`a range-query scalar is one label-less series that label matching would drop`——**在区间查询里标量被表示成一条无标签序列，如果按常规的标签匹配去处理，它会被匹配逻辑丢掉。**

**一元负号顺手把 metric name 去掉。** `UnaryExpr` 分支对 `Matrix` 的处理是：`range.labels = std::mem::take(&mut range.labels).without_metric_name()`，再逐 sample 取负。**这是 Prometheus 的语义**（一元运算会丢 metric name，防止 `-up` 被当成新的 `up`），代码里没有注释但它与上游一致。

**服务层的 RPC 转换保留了使用计量上下文。** `MetricsQueryRequest → proto::cluster_rpc::MetricsQueryRequest` 的 `From` 里，`search_event_type` 被 `to_string()`、`search_event_context` 被 `map(Into::into)` 保留下来。配的测试名就叫 `a_public_promql_request_keeps_its_usage_ids_through_the_cluster_request`，断言 `rpc.search_event_context` 反解回来与输入相等——**计量字段在跨节点传输里丢掉是最容易发生的静默 bug，所以配了一个专门盯它的测试**。

**取消是可选能力，通过 trait 默认方法提供。** `TableProvider::register_cancellation(&self, trace_id)` 的默认实现返回 `Ok(None)`，注释：`OSS and standalone providers use the default implementation, while the OpenObserve provider supplies a receiver backed by its query manager.`——**求值器刻意不知道宿主有没有取消机制**，这层解耦让开源版本与商业版本共用同一套求值代码。

**`blocks` 路径是「不缓存、不预选索引」的读取形态。** `ScanSource::Blocks(Arc<MetricsBlockScan>)` 的注释：`The MIDX blocks of these files, streamed series by series`；而 `TableProvider::create_context` 的文档说明只有 `streaming = true` 的调用方才允许返回 `Blocks`，理由是 `whose files are read by range instead of cached and index-selected up front`。**流式消费可以省掉「先把文件全下载并选好行」这一步**，代价是必须能边读边算。

## 关键取舍

**源码事实：** `parse` 用 `LEGACY_FUNCTIONS` 一次性注册 `holt_winters` 并用 `SupportedModifiers` 拒绝全部 binary fill 修饰符；`DEFAULT_LOOKBACK = 5 分钟`、`MINIMAL_INTERVAL = 1 秒`、`MAX_DATA_POINTS = 256`（注释 `Width of panel: window.innerWidth / 4`）、`DEFAULT_MAX_POINTS_PER_SERIES = 30000`、`DEFAULT_STEP` 15 秒、`DEFAULT_SUBQUERY_STEP` 60 秒、`MIN_TIMESERIES_POINTS_FOR_TIME_ROUNDING = 10`；`round_step` 三级取整；`adjust_start_end` 的注释写明对齐是为了 `enable response caching`；`Engine::exec` 的三级快速路径；`skip_labels` 的静态证明条件；`TableProvider::register_cancellation` 的默认 `Ok(None)`；`ScanSource::Blocks` 只在 `streaming = true` 时可用。

**架构推论：**
- **PromQL 与 SQL 走两套引擎，是因为两者的语义结构不同。** SQL 是「关系代数 + 优化器」，PromQL 是「时间序列代数 + 回看窗口 + 标签匹配」。硬把 PromQL 翻成 SQL 会丢语义（尤其是 `@`、lookback、`absent` 这类），所以 OpenObserve 选择在 Rust 里自己写一个求值器，只借用 DataFusion 做「读文件成 RecordBatch」这一件事（通过 `TableProvider` 返回 `SessionContext`）。**这个切分把「读」交给成熟引擎、「算」留在自己手里。**
- **解析期否决比运行期报错好。** 求值器做不到的 fill 修饰符在 `parse` 就报错，而不是等到求值到那个节点才发现。这让「这个查询能不能跑」在毫秒级就有答案，也让前端的查询校验与后端一致。
- **`Engine` 的字段全是「从 AST 静态推出的信息」。** `label_selector`、`skip_labels`、`has_at_modifier`、`result_type` 都不来自数据，而是来自对表达式的分析。**把「静态分析结果」缓存在引擎实例上，是这种「一次求值一棵树」场景的标准做法**——不必重复遍历。
- **`ScanSource` 三态是对「物化 vs 流式」的显式建模。** 求值器需要区分「我能流式消费」与「我必须先把表装进内存」，否则要么做不出流式优化，要么在物化场景下拿到流式源却用不了。把它做成枚举并由 provider 在创建时决定，是把「能不能省」变成类型信息。
- **对齐时间范围是为了缓存，不是为了美观。** `adjust_start_end` 的注释把因果关系说清了。这也解释了 `MIN_TIMESERIES_POINTS_FOR_TIME_ROUNDING = 10` 为什么存在：**点数太少时对齐会显著改变查询范围**（比如从 3 个点变成 5 个点），得不偿失。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「第二套求值引擎」——它只有一套 SQL 执行路径，聚合与窗口函数都在同一套算子里。这带来的好处是**语义只有一份，改一处不会漏另一处**。OpenObserve 要为 PromQL 单独维护 `aggregations/`（14 个文件）、`functions/`（33 个文件）、`binary/`（2 个文件）、`engine/`（6 个文件）、`streaming_eval/`（4 个文件）、`series_stream/`（6 个文件）——**这是一整棵平行于 SQL 路径的树**，每个函数都要单独测、单独修。主核的「只有一套」让它不可能出现「SQL 里 `avg` 对、PromQL 里 `avg` 错」这种不一致；OpenObserve 必须靠大量测试来守住两条路径的语义一致，而 `MAX_DATA_POINTS` 这种「从前端面板宽度来的常量」也不会出现在主核里，因为主核不服务前端面板。

## 源码落点

- `src/promql/src/lib.rs` —— `DEFAULT_LOOKBACK`/`MINIMAL_INTERVAL`/`MAX_DATA_POINTS`/`DEFAULT_MAX_POINTS_PER_SERIES`/`DEFAULT_STEP`/`DEFAULT_SUBQUERY_STEP`/`MIN_TIMESERIES_POINTS_FOR_TIME_ROUNDING` 七个常量与各自注释、`TableProvider` trait 的 `create_context` 与 `register_cancellation` 默认实现及它们的文档、`ScanContext` 的五字段与 `table`/`with_warnings`、`ScanSource` 三态与 `streams()`、`micros_since_epoch`/`micros`/`round_step`/`align_start_end`/`adjust_start_end` 及其测试。
- `src/promql/src/parser.rs` —— `LEGACY_FUNCTIONS` 的 `holt_winters` 注册、`SupportedModifiers` 对 fill 修饰符的拒绝、`parse` 的三步流程、以及「格式化后函数名保持不变」「arity 报错带函数名」「任意深度都拒绝 fill」三组测试。
- `src/promql/src/engine/mod.rs` —— `Engine` 的六字段与各自注释、`exec` 的三级快速路径与三处静态分析、`exec_expr` 的 `@` 前置判断、`UnaryExpr` 的 `without_metric_name`、`Binary` 的 `scalar_operand` 与 `vector_step_scalar_bin_op` 特例、`scalar_operand`/`range_value` 辅助函数。
- `src/promql_service/src/service.rs` —— `MetricsQueryRequest` 的十个字段、`From` 转换里 `query_data: false`/`label_selector: vec![]`/trace_id 切 7 位做 `job`、`a_public_promql_request_keeps_its_usage_ids_through_the_cluster_request` 测试。

未建页但相关：`src/promql/src/aggregations/`（14 个聚合）、`src/promql/src/functions/`（33 个函数）、`src/promql/src/ast/`（`at_modifier`/`label_usage`/`selector_window` 等 visitor）、`src/promql/src/series_stream/`（`blocks`/`hash_sorted`/`matrix`/`plan`）、`src/promql/src/streaming_eval/`。

## 参考

- [Prometheus 官方文档：查询基础](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [Prometheus 官方文档：@ 修饰符](https://prometheus.io/docs/prometheus/latest/querying/basics/#modifier)
- [promql-parser crate 文档](https://docs.rs/promql-parser/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)

## 与主核 / AI 的关系

主核 `engine/db/` 只有一套 SQL 求值路径；OpenObserve 为 PromQL 建了一整棵平行树。对照两者给 agent 五条工程启示：

1. **「读」与「算」的边界要用 trait 切开，而不是用模块切开。** `TableProvider` 只有两个方法（`create_context`、`register_cancellation`），却让求值器完全脱离存储实现；开源版与商业版的差异只体现在这个 trait 的实现上。主核若要接第二种查询语言，同样应该先定义「怎么拿到一批行」的 trait，再在它之上写求值器，而不是把第二种语言硬塞进现有算子。
2. **把「求值器做不到的语法」在解析期挡掉。** `SupportedModifiers` 遍历整棵树拒绝 fill 修饰符，注释写明理由 `rejects modifiers the evaluator cannot execute`。主核若实现任何 SQL 子集，都应在解析/校验期给出明确错误，而不是在执行到一半时返回内部错误——**前者是契约，后者是 bug**。
3. **静态分析结果要缓存在引擎实例上。** `label_selector`、`skip_labels`、`has_at_modifier` 都是遍历一次 AST 得出的，供整个求值过程复用。主核的 `db_stmt_prepare` 若有类似的「从语句推出的常量」，也应缓存在 statement 上而不是每次 `db_stmt_exec` 重算。
4. **对齐时间范围的目的要写出来，否则会被当成洁癖。** `adjust_start_end` 的注释 `in order to enable response caching` 让后来者知道「去掉这段会损失什么」。主核任何「看起来多余」的规范化（路径归一化、名字大小写统一）都应该在注释里挂上它的下游收益。
5. **跨节点传输里最容易丢的是「与功能无关的计量字段」。** 那个 `a_public_promql_request_keeps_its_usage_ids_through_the_cluster_request` 测试守的就是这一类。主核若将来有 RPC 层（`db/src/repl_*.c` 这类已有雏形），凡是「不影响结果但影响计费/审计」的字段，都要有专门的往返测试。
