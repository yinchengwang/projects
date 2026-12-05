---
project: greptimedb
feature: datafusion-plan
title: DataFusion 集成与分布式计划
page_type: feature
schema_version: 1
refs:
  - path: src/query/src/datafusion/planner.rs
    symbols: [DfContextProviderAdapter]
  - path: src/query/src/dist_plan/planner.rs
    symbols: [DistExtensionPlanner]
  - path: src/query/src/dist_plan/merge_scan.rs
    symbols: [MergeScanLogicalPlan, MergeScanExec]
  - path: src/query/src/dist_plan/region_pruner.rs
    symbols: [ConstraintPruner]
---
## 一句话职责

查询层把「一条 SQL / PromQL 语句」变成「对一批 region 的并行扫描 + 本地归并」。它由三段构成：`DfContextProviderAdapter` 把 GreptimeDB 的 catalog 与函数注入 DataFusion 的 `ContextProvider`，让 DataFusion 能解析表名与自定义算子；`DistExtensionPlanner` 把自己的 `MergeScanLogicalPlan` 规划成 `MergeScanExec`；`ConstraintPruner` 在规划期就把不可能命中的 region 剔掉。它不负责 region 内部怎么读（那是 `mito2/src/read/`）、不负责建表（那是 catalog 与 procedure）、不负责存储格式。

## 机制是什么

**`DfContextProviderAdapter` 是「DataFusion 眼睛里的 GreptimeDB」。** 它实现 DataFusion 的 `ContextProvider`，字段是 `engine_state: Arc<QueryEngineState>`、`session_state: SessionState`、`tables: HashMap<String, Arc<dyn TableSource>>`、`table_provider: DfTableSourceProvider`、`query_ctx: QueryContextRef`，再加两个「DataFusion 没公开所以只能自己存」的字段：`file_formats: HashMap<String, Arc<dyn FileFormatFactory>>` 与 `expr_planners: Vec<Arc<dyn ExprPlanner>>`（注释原话：「DataFusion 不 pub 这个字段，所以我们得自己存」）。`try_new` 的过程是：先用 `session_state.resolve_table_references(df_stmt)` 拿到语句涉及的表名，再用 `DfTableSourceProvider::new(catalog_manager, disallow_cross_catalog_query, query_ctx, Arc::new(DefaultPlanDecoder::new(...)), enable_ident_normalization)` 建出表解析器，然后 `resolve_tables(table_names, &mut table_provider)` 把每个表名解析成 `TableSource`。

**两个自定义表达式规划器被插在最前面。** `expr_planners.insert(0, Arc::new(JsonExprPlanner))` 然后 `expr_planners.insert(0, Arc::new(PgOidAliasExprPlanner))`——**后插的在前**，所以 `PgOidAliasExprPlanner` 优先于 `JsonExprPlanner`，两者都优先于 DataFusion 默认的。这决定了 `->>` 与 `?` 这类算子的解析顺序。

**`QueryEngineState` 是查询引擎的全局状态。** 字段包括 `df_context: SessionContext`、`catalog_manager`、`dyn_filter_registry_manager`、`function_state`、`scalar_functions` / `aggr_functions` / `table_functions`（三个 `Arc<RwLock<HashMap<...>>>`）、`extension_rules: Vec<Arc<dyn ExtensionAnalyzerRule + Send + Sync>>`、`plugins`、`experimental_native_promql`、以及关键的 `with_dist_planner: bool`（注释：「本引擎是否规划分布式语句」）。也就是说**同一份 `QueryEngineState` 既能当单机引擎用，也能当分布式引擎用**，差别只在这一个 bool。

**`MergeScanLogicalPlan` 是一个 DataFusion 的 `UserDefinedLogicalNodeCore`。** 字段是 `input: LogicalPlan`（注释：「逻辑计划阶段只含一个输入」）、`output_schema: DFSchemaRef`（注释：「暴露给本地阶段的 schema」）、`is_placeholder: bool`、`remote_dyn_filter_producer_id: Option<RemoteDynFilterProducerId>`（注释：「在 dist-plan 重写之后赋值，让后续 rewriter 只处理计划形状」）。

最值得注意的一处实现是 `inputs()` **返回空 vec**，注释写得很直接：`Prevent further optimization.` —— **这个节点对 DataFusion 优化器是不透明的**，它的输入必须通过 `self.input()` 显式拿。这是「把一段子树冻结，不让通用优化器改写」的手法。

**`DistExtensionPlanner` 把逻辑节点规划成物理执行器。** 字段是 `catalog_manager`、`partition_rule_manager`、`region_query_handler`、`enable_per_region_metrics`。`plan_extension` 里先 `node.as_any().downcast_ref::<MergeScanLogicalPlan>()`，不是就 `return Ok(None)`（即「交给别人」）。是的话分两条路：`merge_scan.is_placeholder()` 为真时直接 `fallback(input_plan)`（注释：`// ignore placeholder`），否则走 `optimize_input_logical_plan` + `planner.create_physical_plan`。

**`MergeScanExec` 是真正的执行器。** 字段是 `table: TableName`、`regions: Vec<RegionId>`、`plan: LogicalPlan`、`arrow_schema` / `remote_schema`、`region_query_handler`、`metric: ExecutionPlanMetricsSet`、`properties: Arc<PlanProperties>`、`sub_stage_metrics: Arc<Mutex<HashMap<RegionId, RecordBatchMetrics>>>`、`partition_metrics`、`query_ctx`、`remote_dyn_filter_producer_id: Option<...>`（注释：「**可选是因为 RDF 必须 fail open**：缺失 id 就跳过 RDF 但保留正常查询执行」）、`captured_remote_dyn_filters: Arc<Mutex<[Vec<CapturedDynFilter>; 2]>>`（注释：`[0]` 是优化前阶段捕获的 `FilterExec` 谓词，`[1]` 是优化后阶段捕获的 join/TopK 动态过滤器）、`target_partition`、`enable_per_region_metrics`。

**`ConstraintPruner` 是纯函数。** 它没有字段（`pub struct ConstraintPruner;`），只有关联函数 `prune_regions(query_expressions, partitions, column_datatypes) -> Result<Vec<RegionId>>` 与内部的 `prune_regions_with_scan_equalities(...)`。后者的注释说明「还会用直接作用于扫描的等值条件去裁剪 hash 维度」。

## 怎么实现的

**裁剪靠「表达式重叠判定」而不是采样。** `region_pruner.rs` 从 `partition::collider::Collider` 与 `partition::overlap::atomic_exprs_overlap` 借来判定能力，把查询谓词与分区表达式都化成 `AtomicExpr`，再判断是否可能重叠。这解释了为什么 `partition/src/expr.rs` 的 `RestrictedOp` 只有 8 个算子——**裁剪的可判定性由算子集大小决定**。

**谓词抽取是一条「收集 → 逐条转换 → 失败就拆合取项重试」的流水线。** `PredicateExtractor` 是零字段结构体，模块注释一句话：`PredicateExtractor extract a list of PartitionExpr from given LogicalPlan`。`extract_partition_expressions(plan, partition_columns)` 先 `collect_filter_expressions(plan, &mut filter_exprs)` 把计划里所有 Filter 表达式收齐（空则直接返回空 `Vec`），再用 `partition_columns` 建一个 `HashSet` 做归属判断，最后逐条调 `DataFusionExprConverter::convert(&filter_expr)`。**关键在于失败分支**：转换失败时先打一条 `Failed to convert filter expression to PartitionExpr, trying conjuncts` 的 debug，再 `split_conjunction(&filter_expr)` 把整条谓词拆成合取项、逐项再试——**即「整条转不动就拆开转」**，这样 `a = 1 AND unsupported_fn(b)` 里的 `a = 1` 仍能被抽出用于裁剪。

**算子的可交换性有独立判定模块。** `commutativity.rs` 有近 6 万行体量，它依赖 `promql::extension_plan` 的一批节点（`EmptyMetric`、`FusedSeries`、`InstantManipulate`、`RangeManipulate`、`RawSeriesSource`、`SeriesDivide`、`SeriesNormalize`）与 `promql::native::plan` 的 `AggregateStage` / `reads_across_series`，任务是判断「某个算子能不能越过 `MergeScanLogicalPlan` 下推到 region 侧」。**这就是 `reads_across_series` 这类函数的用途：一旦算子需要跨 series 读，它就不能下推**，因为 region 侧只持有本 region 的 series。

**执行计划带两层 metrics。** `MergeScanExec` 同时有 `sub_stage_metrics`（按 region）与 `partition_metrics`（按 partition），并有开关 `enable_per_region_metrics` 控制是否采集 region 级数据。逐 region 的指标代价不低，所以做成可选。

**动态过滤器有回滚保护。** `merge_scan.rs` 里有一个 `SubscriberRollbackGuard`，构造时记下 `added: Vec<(FilterId, Subscriber)>`，`Drop` 时逐个 `registry.remove_subscriber(...)`，`disarm()` 则清空记录。**即：计划构建失败时，已注册的订阅者会被自动撤销**——这是 Rust 的 RAII 用在分布式资源注册上的典型手法。

**`PartialOrd` 实现了「形状相同但 schema 不同就不市序」的语义。** `MergeScanLogicalPlan` 的 `partial_cmp` 先比较 `(input, is_placeholder, remote_dyn_filter_producer_id)`，若相等但 `output_schema` 不同则返回 `None`。这让「两个计划是否可视为同一个节点」这件事变得严格：**schema 不同就不是同一个**，避免把不同输出形状的子树错误合并。

**归并排序是单独的扩展计划。** `MergeSortExtensionPlanner` 在 `plan_extension` 里要求两件事同时成立：`MergeSort` 的输入是 `LogicalPlan::Extension` 且能 `downcast_ref::<MergeScanLogicalPlan>()`，且已规划出的物理输入能 `downcast_ref::<MergeScanExec>()`——两个条件任一不满足就返 `DataFusionError::Internal`，错误信息分别写 `Expect MergeSort to have one physical input` 与 `Expect MergeSort's input is a MergeScanExec`。**这是把「计划形状前提」写成运行期断言**，而不是靠注释约定。

## 关键取舍

**源码事实：** `DfContextProviderAdapter` 里有 `file_formats` 与 `expr_planners` 两个字段，注释都写着「DataFusion 不 pub 这个字段，所以只能自己存」；`expr_planners.insert(0, ...)` 连续两次插入决定优先级；`QueryEngineState` 用一个 `with_dist_planner: bool` 区分单机与分布式；`MergeScanLogicalPlan::inputs()` 返回空 vec 且注释是 `Prevent further optimization.`；`MergeScanExec` 的 `remote_dyn_filter_producer_id` 注释写明「RDF 必须 fail open」；`captured_remote_dyn_filters` 是长度为 2 的数组，注释区分「优化前 FilterExec 谓词」与「优化后 join/TopK 动态过滤器」；`SubscriberRollbackGuard` 在 `Drop` 里撤销订阅；`ConstraintPruner` 是零字段结构体。

**架构推论：**
- **「不透明节点」是为了保住已经做过的重写。** `MergeScanLogicalPlan::inputs()` 返回空，等于告诉 DataFusion 优化器「别看我里面」。如果不这样做，通用优化器会把已经注入的 filter pushdown、动态过滤器、region 裁剪全部推翻重来。**这是「在通用框架里插入自己的优化层」必须付的代价：你得主动切断框架的递归。**
- **单机与分布式共用一个引擎，靠一个 bool 分叉。** 这比维护两套 planner 便宜得多，但风险是「分布式特有的 bug 在单机测不到」。`with_dist_planner` 这个命名很诚实：它不叫 `distributed`，因为它只控制「是否规划分布式语句」。
- **适配层要为上游的私有字段负责。** `file_formats` 与 `expr_planners` 的注释是**对上游 API 缺陷的显式记账**。这类字段一旦升级 DataFusion 就可能失效，所以注释里写清了「为什么存」。
- **动态过滤器 fail open。** 缺 id 就跳过动态过滤、保留正常执行。这是「优化可降级、正确性不可降级」的标准姿态：**优化失效只影响速度，绝不影响结果**。
- **注册即订阅，失败自动回滚。** `SubscriberRollbackGuard` 让「注册了但计划没建出来」不会留下悬空订阅。这是把「分布式资源生命周期」绑到 Rust 局部变量作用域上。
- **裁剪是纯函数。** `ConstraintPruner` 零字段、零 I/O，输入表达式 + 分区信息、输出 region 列表。这让它可单测、可在任意阶段调用，不需要持有连接或状态。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询路径是**手写算子 + 手写谓词下推**：`query/` 里的算子知道 `btree.c` 的索引形态、知道页内行的物理布局，因此「一个谓词能不能走索引」可以在一个函数里读完。GreptimeDB 把这件事交给了 DataFusion，代价是**「优化器做了什么」变成跨三个仓库的知识**：DataFusion 的 rule 集合、`DfContextProviderAdapter` 注入的自定义 planner、`DistExtensionPlanner` 的改写，三者叠加之后的计划形状只能靠 `EXPLAIN` 观察。主核的 `EXPLAIN` 是自己实现的，形状与代码一一对应；GreptimeDB 的 `EXPLAIN` 输出里 `MergeScanExec` 内部是空的（因为 `inputs()` 返回空），**用户看不到 region 级扫了什么**——只能靠 `enable_per_region_metrics` 这类旁路观测。另一处差距是谓词下推的边界：主核下推到页内过滤器是一个函数调用，GreptimeDB 要经过「DataFusion 谓词 → dist-plan 的 `predicate_extractor` → region 级 `ScanRequest` 的谓词 → mito2 的 `Pruner`」四跳，每跳都可能丢谓词。

## 源码落点

- `src/query/src/datafusion/planner.rs` —— `DfContextProviderAdapter` 全字段与 `try_new`、`resolve_tables`、两个 `ExprPlanner` 的插入顺序、`PgOidAliasExprPlanner` / `JsonExprPlanner`。
- `src/query/src/query_engine/state.rs` —— `QueryEngineState` 全字段、`with_dist_planner`、`extension_rules`、三个函数表。
- `src/query/src/dist_plan/merge_scan.rs` —— `MergeScanLogicalPlan` 与其 `inputs()` 返回空、`PartialOrd` 的 schema 比较、`MergeScanExec` 全字段、`SubscriberRollbackGuard` 的 `Drop` 撤销、`CapturedDynFilter` 两阶段数组。
- `src/query/src/dist_plan/planner.rs` —— `DistExtensionPlanner` 与 `MergeSortExtensionPlanner` 的 `plan_extension` 分派、`MergeSortExec` 的构造前提（输入必须是 `MergeScanExec`）。
- `src/query/src/dist_plan/region_pruner.rs` —— `ConstraintPruner::prune_regions` 与 `prune_regions_with_scan_equalities`、对 `partition::collider` 与 `partition::overlap` 的依赖。
- `src/query/src/dist_plan/predicate_extractor.rs` / `analyzer.rs` / `commutativity.rs` —— 谓词抽取、dist-plan 分析与算子可交换性判定。

## 参考

- [Apache DataFusion 官网](https://datafusion.apache.org/)
- [DataFusion 用户指南：扩展点](https://datafusion.apache.org/library-user-guide/extending-the-sql-planner.html)
- [GreptimeDB 官方文档：查询引擎](https://docs.greptime.com/developer-guide/architecture/overview)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 手写算子 + 手写下推的查询路径，这一页给出五条 agent 启示：

1. **在通用框架里插自定义优化层，必须主动切断框架的递归。** `inputs()` 返回空是这条的物理形态。主核若要在自研算子上接第三方优化器，同样要防止优化器把已做的下推推翻。
2. **适配层的私有字段依赖要写注释记账。** `file_formats` / `expr_planners` 的注释是「上游不 pub 所以我存一份」。这类代码在升级时最先坏，注释是唯一的线索。
3. **优化必须 fail open。** `remote_dyn_filter_producer_id` 的「缺失就跳过动态过滤但保留执行」应成为默认姿态。主核里任何「优化失败就返回错误」的路径都应该改成「降级执行」。
4. **注册型副作用要绑到作用域上自动回滚。** `SubscriberRollbackGuard` 的做法可直接照搬到任何「先注册钩子再构建对象」的场景。主核的 `catalog/` 若在注册表时中途失败，也应该自动撤销已注册项。
5. **裁剪器做成零字段纯函数。** `ConstraintPruner` 没有状态，因此可以任意复用、任意单测。主核若要实现「谓词能否走索引」的判断，也应该抽成「输入表达式 + 索引元信息 → 可用性」的纯函数，而不是写在执行器里。
