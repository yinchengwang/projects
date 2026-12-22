---
project: lancedb
feature: subquery-prefilter-exec
title: SubqueryPrefilterExec：SQL 子查询过滤先物化成行地址掩码再交给扫描器
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/query/subquery_filter.rs
    symbols: [SubqueryPrefilterExec, PreparedSubquery, predicate, parse_predicate, validate_membership_predicate, MembershipSlots, render_scalar_sql, materialize, row_mask]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner, create_plan, requires_local_namespace_execution, prepare_hybrid_subquery, uses_sql_subquery_filter]
  - path: rust/lancedb/src/query.rs
    symbols: [share_subquery_filter_with, run_hybrid, postfilter, QueryRequest]
---

# SubqueryPrefilterExec：SQL 子查询过滤先物化成行地址掩码再交给扫描器

## 先讲个场景

多租户知识库里，文档表叫 `chunks`，另一张 `acl` 表记录每个租户能看的文档标识。开发者最自然的写法是 `only_if("id IN (SELECT id FROM acl WHERE tenant = 'acme')")`——过滤条件本身就是另一张表的查询结果。向量检索（或者全文、或者混合检索）要在这批有资格的行里找最近邻。难题在于：Lance 的扫描器需要先知道「哪些行有资格」才能建排名计划，而这份资格要由 DataFusion 对两张表做联接才能算出来。`SubqueryPrefilterExec` 就是夹在这两者之间的那个算子。它先把子查询算成一个行地址允许集，每一行是不是有资格就看它的行号在不在这个集合里；再把这个掩码交给扫描器去取列和排名。它不读取任何向量列，也不决定最终得分；它只负责回答「谁有资格」，而且把真正算这个答案的时机推迟到流被消费的那一刻。也正因为如此，用户第一次在真库上尝试这条写法时，`explain` 只能看到一个很薄的外壳，真正干活的是被它藏着的那份资格计划。

<figure class="wiki-viz" data-viz="lancedb-subquery-prefilter-exec-steps" data-kind="step-machine" data-title="子查询资格求值到行地址掩码的推进"></figure>

## 一句话职责

`SubqueryPrefilterExec` 是一个只有单个分区、没有子节点的 DataFusion 物理算子，它持有准备好的资格计划 `PreparedSubquery`、尚未加掩码的 Lance `Scanner` 与预览计划，在被 poll 时把资格计划物化成 `RowAddrMask` 并以 `with_row_id_prefilter` 下推给扫描器，随后延迟建出真正的排名计划。

## 机制是什么

### 只认一种写法：SQL 里的 IN 子查询

入口 `predicate(filter)` 只看 `QueryFilter::Sql(sql)`，`parse_predicate` 先做一次廉价的字节扫描：跳过不含 `select`（不区分大小写）的字符串。通过粗筛后再用 `PredicateDialect::default()` 解析整条表达式，要求解析恰好停在 `Token::EOF`，并用 `visit_expressions` 检查树里至少出现一个 `Expr::InSubquery`。只有三步都通过才算子查询过滤。这意味着 `EXISTS`、带 `SELECT` 字面量的普通谓词、不是合法 SQL 的字符串都会返回 `None`，照常下推给 Lance。

### 只接受顶层正合取的 IN

`validate_membership_predicate` 有一套精确的语法限制：统计整棵表达式树里 `InSubquery` 的总数，再统计「顶层正合取」位置上的数量——顶层本身、任意层括号内、以及直接由 `AND` 连接的左右子树上，只数 `negated: false` 的 IN 子查询。两者不相等就返回 `NotSupported`，错误消息列明 `NOT IN`、被布尔表达式包裹的成员测试、嵌套 IN 子查询都不支持。源码注释给出了理由：DataFusion 在下推成员测试时可能用 mark join 而丢失 `UNKNOWN`；顶层正合取只保留命中行，`FALSE` 与 `UNKNOWN` 等价。`id IN (2, 3) AND id NOT IN (2)` 这种普通 IN 列表加 NOT IN 是允许的——后者不是子查询。

### 先决条件：预过滤、数据库连接、基准表

`PreparedSubquery::try_new` 一进门就拒绝 `prefilter == false` 的请求，消息是 "SQL subquery filters require prefiltering."；再检查 `query.database` 是否为 `Some(QueryDatabase(database))`，没有经数据库连接打开的表一律拒绝。后面 RTE 路由还有一道：若扫描走 LSM（`use_rte` 为真或表带 RTE 写规格且未显式关闭），`create_plan` 返回 `NotSupported`，提示用 `use_rte(false)` 只搜基准表。`prepare_hybrid_subquery` 则对 RTE 情况返回 `None`，把普通校验错误留给 `create_plan` 报告。

<figure class="wiki-viz" data-viz="lancedb-subquery-prefilter-exec-flow" data-kind="graph-relate" data-title="子查询算子与扫描器之间的数据流向"></figure>

### 成员测试变布尔槽位，左右操作数分属两个计划器

`MembershipSlots` 是一个 `VisitorMut`：每遇到一个 `InSubquery`，就为它找一个不冲突的布尔槽位列名，格式 `__lancedb_subquery_{n}`，必须既不作为子串出现在原 SQL 里、也不与 schema 中任一大写不敏感的字段名相等。左操作数被 `std::mem::replace` 换出并单独保存，原节点位置是一个占位空值表达式。槽位字段以可空 `Boolean` 追加到 `outer_schema`，原 schema 字段与元数据原样保留。然后 `Planner::new(Arc::new(outer_schema)).parse_filter(&render_scalar_sql(predicate))` 把替换后的整条谓词当作 Lance 过滤表达式编译；每个左操作数又用基于原 schema 的 `operand_planner` 单独 `parse_expr`。注释写得很清楚：外层标量谓词（包括每个 IN 的左操作数）必须按 Lance 过滤解析，不能让 DataFusion 重新绑定列或重新解释 Lance 专有函数与类型转换。`render_scalar_sql` 配套修了一个转义差异：SQLParser 的格式化器把反斜杠当转义，Lance 的分词器不是，所以它先遍历表达式、给单引号字符串里的 `'` 做翻倍替换，再 `to_string()`。

### 子查询在受限的 DataFusion 会话里解析

新建 `PreparedSubquery` 会构造一个 `SessionStateBuilder::new_with_default_features()`、但把 `with_table_functions` 设成空 `HashMap` 的 `SessionContext`，并调用 `register_functions(&ctx)` 注册 Lance 函数。注释说明复制空表函数表的目的：只暴露发起连接的表，尤其不能启用 DataFusion 那些能读任意路径的表函数。它拼出一条 `SELECT 1 FROM `chunks``，解析成 AST 后把投影列换成每个槽位对应的 `InSubquery` 并起别名，再把它交给 `state.sql_to_statement` 与 `statement_to_plan`。`resolve_table_references` 会列出语句引用到的所有表：任一不是 `TableReference::Bare { table }` 就报错 "Use unqualified table names in SQL subquery filters."；若是外层表的裸名则复用同一个 `LanceTableProvider`；其他裸名则由 `database.open_table` 带着表的 namespace、且 `location: None`、`namespace_client: None` 等全部 None 打开，再用 `BaseTableAdapter` 注册为只读表。

### 物化只投影一列行地址

DataFusion 规划出的逻辑计划是：从成员测试投影的输入出发，挂上由 Lance 过滤表达式回填得到的 `filter`，最后接 `.project([col(ROW_ID)])`，所以物化结果天然是按行地址列表组织的。`PreparedSubquery` 的字段是 `dataset: Arc<Dataset>`、`plan: Arc<dyn ExecutionPlan>`、`context: Arc<TaskContext>` 与 `shared_mask: Option<OnceCell<Arc<RowAddrMask>>>`，Debug 实现打的是 `finish_non_exhaustive()`，不暴露内部布局。

## 数据结构长什么样

### PreparedSubquery：准备结果与共享缓存

`PreparedSubquery` 是 `pub struct`，模块对外通过 `pub(crate) use subquery_filter::PreparedSubquery;` 暴露给上层。它的 `dataset` 是准备时取得的 `Arc<Dataset>`，外层扫描与子查询用同一个快照，不会一边读旧版本一边读新版本；`plan` 是已经物化成物理计划的 `Arc<dyn ExecutionPlan>`，整棵树在 `try_new` 返回前就编译完毕；`context` 是该 DataFrame 的 `task_ctx()`。最关键的 `shared_mask` 是 `Option<OnceCell<Arc<RowAddrMask>>>`：构造时传入 `shared: bool`，`shared.then(OnceCell::new)`——普通查询每建一次就是 `None`，混合检索的两路共享时才是 `Some`。注释点明只有混合检索的各腿共享缓存；普通计划可以被重复执行，每次都要产出新的掩码。

### SubqueryPrefilterExec：五个字段与固定属性

`SubqueryPrefilterExec` 是 `pub(super) struct`，字段为 `eligibility: Arc<PreparedSubquery>`、`scanner: Scanner`、`query: VectorQueryRequest`、`preview: Arc<dyn ExecutionPlan>` 与 `properties: Arc<PlanProperties>`。构造器 `new` 用 `preview.schema()` 建 `EquivalenceProperties`，分区固定为 `Partitioning::UnknownPartitioning(1)`，发射类型 `EmissionType::Final`，有界性 `Boundedness::Bounded`。`name()` 返回 `"SubqueryPrefilterExec"`。`Debug` 用 `finish_non_exhaustive()`，不泄露内部；`DisplayAs` 输出 `SubqueryPrefilterExec: eligibility before {preview.name()}`，直接告诉你它排在某个扫描计划之前。

### RowAddrMask 与 RowAddrTreeMap 的来源

掩码类型来自 Lance 的 `lance::dataset::scanner::{RowAddrMask, RowAddrTreeMap}`，行地址常量 `ROW_ID` 来自 `lance_core`，就是语料每行在扫描过程中的身份编号。本仓这侧能看到的只有：子计划的输出 schema 是单列 `UInt64`，`materialize` 遍历批次、把该列（类型 `UInt64Type`）的非空值扩展进 `RowAddrTreeMap`，再 `RowAddrMask::from_allowed(rows)` 得到允许集并包成 `Arc`。禁止列表、区间的内部表示属于 Lance 内核，不在这一页展开。

### 资格异常与错误消息

不满足前提时返回两类错误：`Error::NotSupported`（要求预过滤、要求经数据库连接、要求基准表扫描、禁止限定表名、拒绝非正合取 IN），以及 `Error::InvalidInput` 和若干 `Error::Runtime` 内部一致性错误。现成的消息文本包括 "SQL subquery filters require a table opened through a database connection."、"SQL subquery filters require a base table scan. Use use_rte(false) to search the base table."，以及调试计划时可见的 "SQL subquery filters require positive IN (SELECT ...) as a standalone predicate or directly joined by AND."。

### 两个侧面的数据形态

资格计划输出侧的形态很好记：单列、无嵌套、只装行地址，不重复排序，语料表里的一整行在这里被压成一个 `u64`。下游扫描器拿到的也不是列块，而是被包在 `Arc` 里的整份允许集，所以多个执行流可以同时读同一份额外只读的资格结果而不复制内容。中间手工替换出的槽位列在 finalized 的 `outer_schema` 里名称为 `__lancedb_subquery_0` 这一类，类型 `DataType::Boolean`、可空；这些名字只存在于 Lance 过滤表达式的解析阶段，等 `transform_up` 还原之后，计划里剩下的已经是 DataFusion 自己的 `InSubquery` 成员测试。理解这层「临时列只是桥」的数据形态，就不会误以为最终结果集多出什么布尔列。

<figure class="wiki-viz" data-viz="lancedb-subquery-prefilter-exec-hybrid" data-kind="sequence-diagram" data-title="双路混合检索共享同一份子查询的时序"></figure>

## 怎么实现的

### 入口一：configure_scanner 里的分支

`configure_scanner` 在把 limit、prefilter、投影、fast_search 等都设置完之后处理过滤。它先取 `let mut eligibility = query.base.prepared_subquery.clone();`，然后匹配 `QueryFilter`：`Sql(sql)` 分支里，若 `eligibility.is_none()`，调用 `subquery_filter::predicate(Some(filter))`；是子查询就 `PreparedSubquery::try_new(table, ds_ref.clone(), &query.base, predicate, false).await?` 包成 `Some(Arc::new(...))`，否则 `scanner.filter(sql)?` 保持原路。`Substrait` 与 `Datafusion` 两个分支不参与子查询识别。函数最终把 `Option<Arc<PreparedSubquery>>` 作为返回值交给 `create_plan`。

### 入口二：create_plan 的状态切换与延迟包装

```
let eligibility = configure_scanner(table, &ds_ref, &query, &mut scanner, ...).await?;
if let Some(eligibility) = eligibility {
    let mut preview_scanner = scanner.clone();
    let preview = create_scanner_plan(&mut preview_scanner, schema, &query).await?;
    return Ok(Arc::new(subquery_filter::SubqueryPrefilterExec::new(
        eligibility, scanner, query, preview)));
}
create_scanner_plan(&mut scanner, schema, &query).await
```

这里有两个独立的 `scanner`：`preview_scanner` 是克隆品，仅用于拿到一个有正确输出 schema 的物理计划；真正的 `scanner` 原样放进算子，留到执行期。前面的向量检索设置（`nearest`、`approx_mode`、上下界与 `search_effort`）在 `create_plan` 的更早位置已经写到这个 `scanner` 上，所以算子执行时它会带上全部请求参数。注释说明了克隆预览的原因：规划过程可能把上下界改写成适合 ANN 的形式，而延迟执行的扫描器必须从**原始**上下界出发，保证精确回退路径用的是用户给的值。测试 `subquery_filter_preserves_cosine_bounds_for_appended_rows` 专门覆盖这个点：带余弦距离索引的表又追加了索引外的行，分别用 `distance_range(None, Some(0.5))` 与 `(Some(0.6), None)` 查询，普通过滤 `id = 256` 与子查询过滤 `ELIGIBLE` 的返回一致。

### 子节点的谎言与改写保护

`children()` 直接返回 `vec![]`，注释写 "The scanner's preview is not executed and cannot be rewritten."。`with_new_children` 只接受空列表，否则返回 `DataFusionError::Internal` "SubqueryPrefilterExec does not have children"；`apply_expressions` 什么都不做直接继续。这样 DataFusion 的优化器不会把表达式下推进预览计划或试图替换它，`preview` 纯属 schema 来源。

### execute：stream::once 里完成三步

`execute` 先检查 `partition != 0` 就报 "Invalid SubqueryPrefilterExec partition {partition}"。然后把 `eligibility`、`scanner`、`query` 各自 clone 进 `stream::once(async move { ... })`：取掩码 `eligibility.row_mask().await?`；下推 `scanner.with_row_id_prefilter((*mask).clone())`；调 `super::create_scanner_plan(&mut scanner, eligibility.dataset.schema(), &query).await`，出错映射成 `DataFusionError::External`；最后 `execute_stream(plan, context)`。外层 `.try_flatten()` 把这个「产出一个流」的流拍平成批次流，返回 `RecordBatchStreamAdapter::new(self.schema(), stream)`。

### 规划期绝不触碰资格计划

测试 `planning_never_polls_eligibility_and_timeout_covers_execution` 用 `OneShotExec` 加一个 `stream::once` 手工构造 `PreparedSubquery`，流内部先 `fetch_add(1)` 计数再永远 pending。断言序列是：`explain_plan` 输出含 `SubqueryPrefilterExec` 且计数为 0；`output_schema()` 能按名取到 `id` 字段且计数仍为 0；带 50 毫秒超时调用 `execute_with_options` 返回流时计数仍是 0；最后 `try_collect` 收集时错误信息包含 "Query timeout"，计数变成 1。也就是说，掩码物化被包在查询执行超时里，而不是拖在计划阶段；超时机制由 `TimeoutStream` 负责，它不在这段代码里。

### row_mask 与 materialize 的缓存语义

`materialize` 是 `async fn materialize(&self) -> DfResult<Arc<RowAddrMask>>`，执行 `self.plan.clone()` 与 `self.context.clone()`，把每一批的第 0 列展平后收集。`row_mask` 匹配 `&self.shared_mask`：`Some(cell)` 时 `cell.get_or_try_init(|| self.materialize()).await.cloned()`——并发调用者等同一个初始化，若初始化失败错误会传播，`tokio::sync::OnceCell` 允许下次重试；`None` 时每次都直接 `self.materialize().await`。普通向量、全文与普通扫描走 `None`，混合检索走 `Some`。

### 下推与元数据的硬性绕过

`requires_local_namespace_execution` 第一项就是 `subquery_filter::predicate(query.base().filter.as_ref()).is_some()` 返回 `true`，含义是查询留在本地执行，不下推到 namespace 服务端。测试 `subquery_filter_bypasses_namespace_pushdown` 建了一个声明支持 `QueryTable` 下推的连接，再打开同一张表加 `namespace(vec!["team".into()])`，对本地表与下推表分别执行向量加子查询过滤、全文加子查询过滤，都只返回 `id` 为 2 的行。`execute_with_metadata` 里的 `total_hits` 也不支持，条件是 `request.prepared_subquery.is_some()` 或 SQL 本身是子查询过滤，错误消息是 "total_hits requires a row-level scan or lexical predicate"。对外还有一个 `#[doc(hidden)] pub fn uses_sql_subquery_filter(sql: &str)`，就是 `parse_predicate(sql).is_some()`。

### 混合检索前的共享准备

`prepare_hybrid_subquery(table, query)` 是混合专用入口：`predicate` 为 `None` 就返回 `Ok(None)`；先 `query.check_filter()?`；取快照后判断 RTE——显式 `use_rte == Some(true)`，或者未指定但表有 `mem_wal_index_details()`，都返回 `Ok(None)`，让 `create_plan` 去报普通的 LSM 校验错误；否则 `try_new(table, dataset, query, predicate, true)` 包成 `Arc`。`share_subquery_filter_with` 在其上做共享判定，想直观看这条链，看下面的数据变化。

### 其他相关点

`run_hybrid` 除了两路都 `with_row_id()`，还强制 `ordered_results = true`，因为 RRF 与自定义 reranker 按排名消费每一条腿；共享准备发生在这两步之后、`try_join!` 之前。`AnyQuery::canonicalized` 在执行前会改写 SQL 过滤里的双引号等规范化，因此比较两路过滤字符串相等是在规范化后的形态上比较。`QueryRequest::default` 的 `prepared_subquery` 初始为 `None`；`postfilter()` 与查询重置会清空它。测试名为 `subquery_filter_positive_conjuncts_with_nullable_keys` 的用例说明可空连接键也要保留正合取语义。子查询支持哪些函数由 `register_functions` 决定，规划交给 Lance `Planner` 的谓词由 Lance 规则决定——本页不做超出这些调用的承诺。

## 一次操作里数据怎么变

### 起点：普通向量检索请求

调用 `table.query().nearest_to(v)?.only_if("id IN (SELECT id FROM acl)").limit(1)`。此时 `QueryRequest.filter = Some(QueryFilter::Sql(原字符串))`，`prefilter = true`，`prepared_subquery = None`。请求发出后 `execute_query` 先 `canonicalized()`，规范化 SQL 字符串，其他字段不变。

### 路由：先被迫留本地

`can_execute_namespace_query` 走到 `allows_namespace_query`，其中 `requires_local_namespace_execution` 命中子查询谓词，返回 `false`，于是进入 `execute_generic_query` 调用 `create_plan`。

### 计划：filter 字段被摘出请求

`create_plan` 把普通查询包成 `VectorQueryRequest`，取快照 `table.dataset.get().await?`，因无 RTE 规格不走 LSM。构造 `Scanner`，设好 `nearest` 与 top_k。`configure_scanner` 下推 limit、ordered_results、prefilter 等，不调 `scanner.filter`；返回前 `eligibility` 从 `None` 变成 `Some(Arc<PreparedSubquery>)`，其中 `plan` 是 DataFusion 物理计划，`shared_mask = None`。外层请求的 `filter` 字段本身没有被修改，原始字符串还留在前面几步处理出来的克隆里；只是子查询那次执行不再把它交给 Lance 当作普通 SQL 过滤；外层谓词里除槽位外的条件已转成 Lance 过滤表达式进了资格计划的 `filter`。

### 包装：返回的流还没干活

`create_plan` 用克隆 scanner 得到 `preview`，返回 `Arc<SubqueryPrefilterExec>`。此时子查询一次都没跑，`explain_plan` 能打印 `SubqueryPrefilterExec: eligibility before ...`，`output_schema` 正常。调用方 `await` 到 `execute()` 返回的流时依然如此。

### 执行：流首次被 poll

`execute_stream` 轮询这个单分区计划，进入 `stream::once` 的 future。`row_mask` 看到 `shared_mask = None`，调用 `materialize`：DataFusion 执行资格计划，读 `acl`（以及任何谓词需要的列），过滤、联接、投影出 `chunks` 的 `ROW_ID`，循环扩展进 `RowAddrTreeMap`，转成 `RowAddrMask::from_allowed`，包成 `Arc`。返回的掩码对象先在 `stream::once` 的闭包里被克隆一份、同时仍由 `eligibility` 持有着原引用，方便共享模式下其他调用者取回同一份结果；随后 Lance 扫描器被设置允许集，`create_scanner_plan` 在这个允许集上带向量条件建立排名计划，内层批次流被拍平后向上吐出。返回的批次包含请求的列（如 `id`），若请求 `with_row_id` 也含行号。

### 并发与重复执行

对同一 `PreparedSubquery`、`shared_mask = None` 的情况，每次执行流都会独立走 `materialize`，没有缓存。混合检索时 `shared_mask = Some(OnceCell)`，两条腿各自的 `SubqueryPrefilterExec` 同时 poll，第一个进入 `get_or_try_init` 的物化，另一个挂起等同一个 `Arc<RowAddrMask>`，测试 `hybrid_legs_share_mask_materialization` 断言两份引用 `Arc::ptr_eq`。

### 出错时的数据变化

若请求了 `postfilter()`，翻转到 `try_new` 当场返回 `NotSupported`，没有掩码产生。若物化时 DataFusion 报错，错误经 `?` 透传，包裹为 `DfResult` 进入流；若是查询超时，`TimeoutStream` 取消 poll，上层看到 `Query timeout`。若 `use_rte` 解析为真，更早在 `create_plan` 报错，尚未构造 `Scanner` 的资格部分。

## 关键取舍

### 为什么不让 Lance 扫描器直接吃 SQL 子查询

Lance 的标量过滤表达式不接受跨表子查询；而 DataFusion 能把子查询与联接规划出来。这里没有把整条查询改写成 DataFusion 执行，而是把「资格」这一小段隔离成只输出 `ROW_ID` 的 DataFusion 计划，外层仍交给 Lance 扫描器处理向量、全文与排名。代价是多一次物化与一份掩码内存；收益是排名、索引、距离计算都还走 Lance 自己的路径，完整保留了 ANN 索引的精度与得分列语义。`with_row_id_prefilter` 是 Lance 专门提供的把资格掩码交给排名扫描的口子。

### 为什么延迟到 poll 才建排名计划

如果物化发生或带掩码的扫描器在 `create_plan` 阶段就建立，`explain_plan` 会真的跑一遍子查询，且子查询耗时不会计入查询超时。现在规划期只建一遍 schema 预览，真正工作全在 `execute_stream` 返回的流里，测试用计数和 50 毫秒超时证明了这个设计意图。代价是 `explain` 里的计划树看不到内层扫描器的细节，只能看到 `eligibility before ...` 的名字；也让首次 poll 多一段延迟。

### 为什么只支持顶层正合取 IN

支持任意布尔组合需要精确保留三值逻辑，而 DataFusion 下推成员测试为 mark join 时会丢掉 `UNKNOWN`。与其在复杂布尔表达式上可能出现静默误差，不如明确拒绝：单独一句、括号包着、用 AND 直接相连的正向 IN 才接受。这让 `NOT IN (SELECT ...)` 之类常见写法报错，但错误消息是可读且确定的。

### 同快照、同连接、只允许裸表名

外层表与子查询右表必须有一致的版本视图，所以主表以 `dataset.clone()` 注册给两方。其他表只能由同一个连接打开，这既保证安全（不随意读路径、不启用表函数），也让 `namespace` 语义一致。禁止限定名是这个设计的自然推论：限定名走编目解析，未必落在发起连接的 database 上。跨库、跨 catalog 的关联需要先在应用层把结果物化成单表值列表，或换用 DataFusion 过滤路径自行处理。

### 普通查询不缓存掩码

混合两路共享结果是同一次用户请求内的优化，`OnceCell` 挂在只属于该次准备的 `Arc<PreparedSubquery>` 上，生命周期随查询结束。普通查询的 `execute` 可以重复调用，每次都重新算掩码，语义一致、不保留隐藏的陈旧缓存。若应用层反复执行同一子查询过滤，目前没有宿主侧的掩码复用。

## 边界与常见误解

- **`SubqueryPrefilterExec` 不执行子查询的取数工作**。它持有 `PreparedSubquery.plan`，真正执行在这个 plan 被 `materialize` 调用的那一刻；算子本身只做下推与再规划。
- **`children()` 返回空不代表没有输入**。`preview` 只为拿 schema，资格计划藏在 `eligibility` 里，不是 DataFusion 计划树的子节点，所以优化器动不到它们。
- **名字里的 prefilter 不是 `QueryRequest.prefilter` 开关的另一写法**。后者必须保持 `true`，关掉会在 `try_new` 直接报错，错误消息 "SQL subquery filters require prefiltering."。
- **只识别 `QueryFilter::Sql`**。通过 `only_if_expr` 传入的 DataFusion 表达式、Substrait 计划即便逻辑上等价也不会进入 `subquery_filter`，照原样给扫描器。
- **`NOT IN (SELECT ...)`、`OR` 包裹的 IN、嵌套 IN 子查询都被拒绝**。错误是 `NotSupported`，消息要求 "positive IN (SELECT ...) as a standalone predicate or directly joined by AND"。普通 `NOT IN (2, 3)` 值列表不受限。
- **右表只能是未限定表名，且必须在本连接的 namespace 中打开**。写 `acl.id` 或 `db.acl` 这类带限定符的引用会报 "Use unqualified table names in SQL subquery filters."。子查询会话中 DataFusion 表函数为空表，不能借子查询读任意文件路径。
- **子查询过滤不下推 namespace**。`requires_local_namespace_execution` 直接为它返回 `true`，即使连接声明支持 `QueryTable` 也在本地执行；`total_hits` 元数据同样不支持。
- **不支持 RTE 写层**。表带 RTE 写规格或 `use_rte(true)` 时扫描走 LSM，这条路径报错提示 `use_rte(false)`；混合检索的预准备则返回 `None` 让 `create_plan` 报错。
- **混合检索只有条件全同时才共享**：同一表父对象（`Arc::ptr_eq`）、`use_rte` 相同、`prefilter` 相同、两路过滤是 `QueryFilter::Sql` 且字符串相等。只要有任一不等，两路分别准备、分别物化——结果正确但多算一次。共用同一份掩码是 `OnceCell` 缓存的同一对象，`Arc::ptr_eq` 成立，不是两个碰巧相等的掩码。
- **普通查询不缓存掩码**：`shared_mask = None`，同一请求多次执行会重复物化。
- **只到交接处为止**：`RowAddrTreeMap`、`RowAddrMask::from_allowed`、`Scanner::with_row_id_prefilter`、`create_scanner_plan` 之后如何过滤、排序、回退精确搜索都在 Lance 内核，本仓不在其中；本页不描述这些内部数据结构与算法。
- **`predicate` 的粗筛不完美也无害**：字面量里含 `select` 的普通过滤会进入解析阶段，只要最终没有 `InSubquery` 就返回 `None`，注释明说 "Leave ordinary SQL filters to Lance, including literals containing SQL keywords."。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/query/subquery_filter.rs` | `predicate` / `parse_predicate` | 从 QueryFilter 识别 SQL IN 子查询过滤 |
| `rust/lancedb/src/table/query/subquery_filter.rs` | `validate_membership_predicate` / `MembershipSlots` / `render_scalar_sql` | 正合取校验、槽位替换与标量 SQL 渲染 |
| `rust/lancedb/src/table/query/subquery_filter.rs` | `PreparedSubquery` / `materialize` / `row_mask` | 规划资格计划、物化行地址掩码与共享缓存 |
| `rust/lancedb/src/table/query/subquery_filter.rs` | `SubqueryPrefilterExec` | 延迟下推掩码并生成排名计划的物理算子 |
| `rust/lancedb/src/table/query.rs` | `configure_scanner` / `create_plan` / `prepare_hybrid_subquery` / `uses_sql_subquery_filter` / `requires_local_namespace_execution` | 构建与包装入口、混合准备、本地执行判定 |
| `rust/lancedb/src/query.rs` | `share_subquery_filter_with` / `run_hybrid` / `postfilter` | 两路共享判定、并行执行与缓存清空 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [DataFusion 官方文档](https://datafusion.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的向量检索过滤通常是先拿谓词扫描出行标识集合、再在这些行上建候选；`SubqueryPrefilterExec` 是同一思路在列存与向量索引之上的严格特化：资格计算交给支持多表联接的 DataFusion，得到 `ROW_ID` 允许集后交还 Lance 扫描器，外层 ANN/全文/RRF 的语义丝毫不改。对 AI 工程，常见场景是权限表、法务保留表、可用知识库清单这类「另一张表决定哪些文档可见」的多租户 RAG；记住四个硬边界即可用好它：过滤必须是 SQL 字符串里的正向 IN 子查询且顶层为 AND 合取、表经数据库连接打开、保持预过滤、避开 RTE 写层。混合检索要共享成本，确保两路带的是相同过滤字符串；否则检索仍正确但子查询会被多算一遍。
