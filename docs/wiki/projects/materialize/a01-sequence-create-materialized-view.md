---
project: materialize
feature: sequence-create-materialized-view
title: sequence_create_materialized_view 的视图校验与下发
page_type: feature
schema_version: 2
refs:
  - path: src/adapter/src/coord/sequencer/inner/create_materialized_view.rs
    symbols: [sequence_create_materialized_view, create_materialized_view_validate, create_materialized_view_optimize, create_materialized_view_finish, select_timestamps]
  - path: src/adapter/src/coord/sequencer/inner.rs
    symbols: [sequence_staged, handle_spawn, return_if_err, validate_system_column_references]
  - path: src/adapter/src/coord.rs
    symbols: [CreateMaterializedViewStage, Staged, StageResult, ship_dataflow_and_notice_builtin_table_updates]
  - path: src/adapter/src/coord/validity.rs
    symbols: [PlanValidity, transient_revision]
  - path: src/adapter/src/catalog/timeline.rs
    symbols: [validate_timeline_context]
  - path: src/adapter/src/catalog.rs
    symbols: [cache_expressions]
---

# sequence_create_materialized_view 的视图校验与下发

## 先讲个场景

你在给一个实时报表系统建物化视图。`CREATE MATERIALIZED VIEW mv AS SELECT ...` 敲下去，客户端要等几秒到几十秒——因为后台要把这条 SQL 编译成一张真能在集群上跑起来的数据流。它和 `SELECT` 最大的区别是：**这条命令会在 catalog 里留下一个对象**，而且是一个有 shard、有读策略、有写前端的对象，不是一个用完就散的查询计划。

于是问题来了。如果先把对象写进 catalog、再去优化，优化失败时 catalog 里就躺着一个永远建不起来的空壳：用户 `SHOW` 能看见它，`SELECT` 它报错，`DROP` 它还得先知道它坏在哪一步。反过来，如果优化跑完才写 catalog，那么优化期间这个对象在 catalog 里根本不存在，任何并发的 `DROP`、`ALTER CLUSTER`、`ALTER ... SET (REPLICATION FACTOR ...)` 都看不见它——拦不住，也不该拦，但半路被拆掉的依赖会让后面按持久化 SQL 重新解析时直接 panic。

Materialize 的答案是把一次 `CREATE MATERIALIZED VIEW` 拆成**若干个阶段**（stage）。每个阶段要么当场算出下一个阶段、要么把重活扔到阻塞线程池，算完带着新阶段回到协调器线程。在每一次"从线程外回到线程内"的接缝上，都会重新核对一遍"这个世界还是我出发时那个世界吗"。全部阶段跑完之后，才在**一个** catalog 事务里同时"删掉被替换的旧对象"和"插入新对象"，并在同一个事务的副作用闭包里把数据流下发出去。

这一页讲的就是这条流水线：`sequence_create_materialized_view` 本体只有十几行，真正的内容在校验函数到底查了什么、为什么这些检查必须发生在分配 id 和跑优化之前、三个阶段各自在哪条线程上跑、以及最后那一个 catalog 事务里按什么顺序改了哪些状态。

## 一句话职责

`sequence_create_materialized_view` 把一条已经规划好的 `CreateMaterializedViewPlan` 交给 `create_materialized_view_validate` 做一轮**不改 catalog、不占 id** 的前置校验（时间线、log 依赖、system 列歧义、`PlanValidity` 快照、`REFRESH AT` 可读性），校验通过后进入 `sequence_staged` 状态机：`Optimize` 阶段在线程池里跑完三级优化、`Finish` 阶段选定三个时间前沿并把 `as_of` 回写进持久化 SQL、最后在一个 catalog 事务里同时建条目与下发 dataflow；**任何一步失败都停在事务之前，catalog 里不留半个对象**。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实事故：

1. **"对象已存在但不可用"的中间态**。校验与优化全部发生在分配 catalog id **之前**（`Optimize` 阶段才第一次 `allocate_user_id`），所以一条注定失败的 `CREATE MATERIALIZED VIEW` 从头到尾没有往 catalog 写过任何东西。用户拿到的是一条 `AdapterError`，而不是一个需要手动 `DROP` 的残骸。
2. **优化期间依赖被并发拆掉**。优化在线程池里跑，跑的过程中协调器线程是自由的，会继续处理别的 DDL。所以出发前把"我依赖了哪些 item、哪个 cluster、哪个 replica、当前角色是谁"打包进 `PlanValidity`，此后每一次阶段跳转都先 `check` 一遍：依赖没了就报 `ConcurrentDependencyDrop`，集群或副本没了同理，角色被删就报 `Unauthorized`。这条检查把跨线程的"世界漂移"变成一条用户能读懂的错误，而不是在后面某处 panic。
3. **"建了但永远没数据"的视图**。带 `REFRESH` 的物化视图有个额外陷阱：如果 `REFRESH AT` 指定的时间点已经不可读了（读前沿已经推过去了），那张视图会永远停在空的状态。所以校验阶段就拿 `least_valid_read` 逐个比对 `refresh_schedule.ats`，不满足直接报 `InputNotReadableAtRefreshAtTime`；`Finish` 阶段选时间戳时如果再发现没有任何一次刷新可行，报 `MaterializedViewWouldNeverRefresh`。

### 它不解决什么

四条明确边界：

- **不做权限判定之外的语义检查**。它不检查列类型相容、不检查函数签名——那些在 `plan` 阶段（`mz_sql` 的 planner）就做完了。它拿到的 `CreateMaterializedViewPlan` 已经是一个"语法与语义都成立"的计划。
- **不保证优化一定成功**。优化器可能在 `Optimize` 阶段返回内部错误，此时 `ExplainContext::None` 分支直接 `return Err(err)`，阶段链断掉。校验阶段放行的计划不等于可优化的计划。
- **不负责数据流的持续推进**。它只负责"把 dataflow 装上集群"，之后的前沿推进、compaction、重启后重装都是 controller 与 bootstrap 的事。
- **不回收已经写了一半的副作用**。catalog 事务提交之后的副作用（建 storage collection、下发 dataflow、`allow_writes`）如果中途失败，代码不是回滚而是 `unwrap_or_terminate` / `expect`——把状态不确定当成致命错误，交给重启与 bootstrap 去收敛。

### 上下游是谁

- **上游**：`sequencer.rs` 的 `Plan` 分派表把 `Plan::CreateMaterializedView(plan)` 转到这个函数，同时带进 `ResolvedIds`（名字解析阶段记下的 "item → 它涉及的 GlobalId 集合"）。`EXPLAIN CREATE MATERIALIZED VIEW` 与 `EXPLAIN REPLAN` 走 `explain_create_materialized_view` / `explain_replan_materialized_view`，它们复用**同一个** `create_materialized_view_validate`，只是 `explain_ctx` 不是 `None`。
- **下游**：`sequence_staged` 是通用状态机驱动器，`CreateMaterializedViewStage` 实现 `Staged` trait 后就能被它推着走；`catalog_transact_with_side_effects` 负责"catalog 落盘 + 副作用"的成对执行。
- **邻居**：`PlanValidity`（在 `coord/validity.rs`）是跨阶段的一致性凭证；`ReadHolds` 与 `select_timestamps` 决定三个时间前沿；`cache_expressions` 是持久化表达式缓存。

<figure class="wiki-viz" data-viz="cmv-validate-gates" data-kind="flow-chart" data-title="create_materialized_view_validate 的检查顺序：四道检查加一次快照，哪一道不过就直接返回 AdapterError、catalog 一个字节都不动"></figure>

## 数据结构长什么样

### CreateMaterializedViewStage 的三个变体

阶段类型是个普通 `enum`，三个变体各自携带"下一阶段需要的全部输入"：

- `Optimize(CreateMaterializedViewOptimize)` —— 只有四件东西：`validity`、`plan`、`resolved_ids`、`explain_ctx`。这是唯一还没分配 id 的阶段。
- `Finish(CreateMaterializedViewFinish)` —— 多了 `item_id`（catalog 里那一行的 id）、`global_id`（背后持久 pTVC 的 id）、三级优化产出（`local_mir_plan`、`global_mir_plan`、`global_lir_plan`）、以及 `optimizer_features`（要存进表达式缓存的快照）。
- `Explain(CreateMaterializedViewExplain)` —— 带 `global_id`、`df_meta`、`explain_ctx`，注意它**没有** `resolved_ids`，因为 `EXPLAIN` 路径不建对象。

字段的差异本身就是信息：`Finish` 比 `Optimize` 多出来的那一组，正好是"优化跑完了"这件事的产物。

### PlanValidity 的七个字段

`PlanValidity` 是这个状态机能跨线程的原因，它的字段分两类：

- **出发时的快照**：`transient_revision: u64` 是 catalog 的瞬态版本号；`dependency_ids: BTreeSet<CatalogItemId>` 是这条计划依赖的所有 item id；`cluster_id: Option<ComputeInstanceId>` 与 `replica_id: Option<ReplicaId>` 是目标算力位置；`role_metadata: RoleMetadata` 记下当前角色、会话角色、认证角色三者。
- **可选加固**：`dependency_hashes: BTreeMap<CatalogItemId, u64>` 与 `check_dependency_hashes: bool`。默认关闭，只有那些"读改写依赖的 `create_sql`"的计划才会 `with_dependency_hash_check` 打开它。

`check` 的第一行是 `if self.transient_revision == catalog.transient_revision() { return Ok(()) }`——**catalog 没变过就直接放行**，连一遍遍历都不做。这条快路径很重要：状态机每个阶段都要查一次，而绝大多数阶段跳跃之间 catalog 一动不动。

### catalog 里的 MaterializedView 条目

`Finish` 阶段最终写进 catalog 的是 `mz_catalog::memory::objects::MaterializedView`。它的字段能分成三组：

- **可重建的**：`create_sql: String`、`raw_expr`、`locally_optimized_expr`、`desc: VersionedRelationDesc`。前三个都能从 `create_sql` 重新推出来，所以它们是"为了省一次解析"而存的冗余。
- **持久身份的**：`collections: BTreeMap<RelationVersion, GlobalId>`（当前只有一个 root 版本，值就是那个 `global_id`）、`initial_as_of: Option<Antichain<Timestamp>>`。`initial_as_of` 注释写得很清楚：**它不随重启改变**，而 dataflow 自己的 `as_of` 可以不同。
- **`#[serde(skip)]` 的三个**：`optimized_plan`、`physical_plan`、`dataflow_metainfo`。它们不进 catalog dump 的一致性比对，理由是 dump 走的持久化路径重建不出这三样东西。

`initial_as_of` 单独存一份、而不是每次从 `create_sql` 里抠，是因为它是 `storage_as_of`（持久层的前沿），而 dataflow 的 `as_of` 是 `dataflow_as_of`——**两个前沿在带 `REFRESH` 时会故意取不同值**，下面会看到。

### ResolvedIds 是两层映射，不是一袋 id

名字解析留下的 `ResolvedIds` 不是简单的 `BTreeSet<GlobalId>`，而是一个 `BTreeMap<CatalogItemId, BTreeSet<GlobalId>>`：键是用户写的那个 item，值是这个名字在 catalog 里涉及的全部 `GlobalId`。这个双层结构解释了为什么两个访问器返回的东西不一样：

- `items()` 给出所有的键，也就是 item 级 id。`PlanValidity::new` 用它，因为 `check` 要拿它去 `catalog.try_get_entry(id)`——查条目的接口收的是 item id。
- `collections()` 把所有的值摊平，给出 `GlobalId` 集合。校验 `REFRESH AT` 时用它算 `sufficient_collections`，因为 hold 是按 `GlobalId` 记的。

一个 item 可能对应多个 `GlobalId`（例如一个物化视图既有自己的 collection、又可能有多版本），所以这两层不能互换。把 `items()` 当成"全部 id"去查 collection，或者把 `collections()` 拿去查条目，两边都会落空。

### CreateMaterializedViewPlan 里的四个语义开关

计划结构本身也值得看三个字段：`ambiguous_columns: bool` 是"这条 SQL 的列清单会不会随对方 schema 变"的预先判定（`SELECT *` 或 `NATURAL JOIN` 为真），它是 validate 第三道检查的输入；`drop_ids: Vec<CatalogItemId>` 是"被替换对象 + 它的依赖者"的完整清单，`cascade: false` 能成立全靠它已经算全；`if_not_exists: bool` 只在最后那个 `match` 里被读一次。

<figure class="wiki-viz" data-viz="cmv-catalog-item" data-kind="struct-layout" data-title="catalog 里一条 MaterializedView 的字段布局：哪些可重建、哪些是持久身份、哪些 serde 跳过"></figure>

## 怎么实现的

### 第一步：分派只做一件事——把 plan 交给校验

`sequence_create_materialized_view` 的函数体只有两句（外加一个 `#[instrument]`）：

```rust
let stage = return_if_err!(
    self.create_materialized_view_validate(
        ctx.session(), plan, resolved_ids, ExplainContext::None
    ),
    ctx
);
self.sequence_staged(ctx, Span::current(), stage).await;
```

`return_if_err!` 是个本地宏，展开成"成功就取出值、失败就 `ctx.retire(Err(e))` 并 `return`"。它的语义是**把错误变成对客户端的响应并结束这个函数**，而不是往上抛。所以校验失败的时候，这个 async 任务正常结束，客户端收到一条 `AdapterError`，catalog 一个字节都没动过。

注意 `ExplainContext::None` 这个实参：它是"这是真的在建对象"与"这只是个 EXPLAIN"的唯一开关。这个 validate 函数在仓库里有三个调用点——`sequence_create_materialized_view`、`explain_create_materialized_view`、`explain_replan_materialized_view`，差异全部通过这个参数表达，没有第二份校验代码。

### 第二步：时间线校验挡掉跨时间线 join

validate 的第一件事是把 plan 拆开，然后拿**未优化**的表达式算依赖集合：

```rust
let expr_depends_on = expr.depends_on();
self.catalog()
    .validate_timeline_context(expr_depends_on.iter().copied())?;
```

`validate_timeline_context` 收集这些 id 的 `TimelineContext`，把带真实时间线的挑出来数一遍：多于一就报 `Unsupported("multiple timelines within one dataflow")`。它挡的场景是"把实时源和 Debezium CDC 源放在一张视图里 join"——实时源的 timestamp 接近 Unix 毫秒，CDC 源的时间戳是事务序号从 1 开始数，两边的数字碰巧可能重叠，但重叠毫无意义。

这条校验用的是 `HirRelationExpr` 的 `depends_on()`，也就是名字解析后、优化前的依赖集合。这个选择下面在"关键取舍"里单独讲：它宁可多拒，不肯漏拒。

### 第三步：拒绝依赖 introspection log source

紧接着是一段专门为物化视图写的检查，注释里给了理由：**副本不会为 log source 产出同样的确定性集合**。代码分三步：

```rust
let log_names = expr_depends_on
    .iter()
    .map(|gid| self.catalog.resolve_item_id(gid))
    .flat_map(|item_id| self.catalog().introspection_dependencies(item_id))
    .map(|item_id| self.catalog().get_entry(&item_id).name().item.clone())
    .collect::<Vec<_>>();
if !log_names.is_empty() {
    return Err(AdapterError::InvalidLogDependency { ... });
}
```

`introspection_dependencies` 返回的是**它自己踩到的那些 log source 的 item id**：从入参出发做一次工作队列遍历，遇到 `CatalogItem::Log(_)` 就收进结果，遇到 view / materialized view / connection 就把它的 `references()` 全部入队，遇到 sink 就顺着 `sink.from` 走一步。源码注释专门解释了为什么用 `VecDeque` 迭代而不是递归——"依赖链是用户可控的，可以任意深"。所以这里判的不是"你直接引用了 `mz_*` 表"，而是"你的依赖树里有没有人踩着 log source"，跳几层都算。错误里带着 `object_type: "materialized view"` 和人读的 `log_names`，用户能直接看到是哪几个名字惹的。

### 第四步：ambiguity 与 system 列的交叉判定

第三道检查是 `validate_system_column_references(*ambiguous_columns, &expr_depends_on)`。它只在**两个条件同时成立**时报错：计划里出现过 `SELECT *` 或 `NATURAL JOIN` 这类会让列清单随对方 schema 变化的写法（`ambiguous_columns` 为真），并且依赖集合里存在一个"系统 id 且是 relation"的对象。

为什么只查这两者的交集，源码的注释给了一段归纳：没有对象引用的视图不可能歧义；直接引用系统对象又带 `*` 的会被这条拒掉；引用系统对象但不带 `*` 的列名都写明了；带 `*` 但不直接引用系统对象的，它的子视图已经被同一条规则筛过一遍。结论是**只需要检查最外层视图定义**，不必递归整棵依赖树——否则每次建视图都要遍历全图。

### 第五步：PlanValidity 在出发前拍快照

前三道检查都过完之后，才构造 `PlanValidity`：

```rust
let validity = PlanValidity::new(
    self.catalog(),
    resolved_ids.items().copied().collect(),
    Some(*cluster_id),
    *target_replica,
    session.role_metadata().clone(),
);
```

五个参数分别是：catalog（为了读 `transient_revision`）、依赖集合、目标 cluster、目标 replica、角色快照。注意依赖集合来自 `resolved_ids.items()` 而不是 `expr_depends_on`：前者是 item 级 id，后者是 `GlobalId` 级。`PlanValidity::check` 要查的是 `catalog.try_get_entry(id)`，所以必须是 item id。

这一步的顺序不能换。快照必须在**任何线程跳转之前**拍下，否则拍到的就是"优化跑完之后"的世界，等于没有校验。

### 第六步：REFRESH AT 的可读性与输入集稳定性

validate 的最后一段只对带 `REFRESH` 的视图生效，而且要求 `explain_ctx` 是 `None`（`EXPLAIN` 不做这个检查，因为不建对象）：

```rust
if !refresh_schedule.ats.is_empty() && matches!(explain_ctx, ExplainContext::None) {
    let read_holds = self.txn_read_holds.get(session.conn_id())
        .expect("purification acquired read holds if there are REFRESH ATs");
    let least_valid_read = read_holds.least_valid_read();
    for refresh_at_ts in &refresh_schedule.ats { ... }
}
```

这里有个值得记住的前提：**读持有不是在 finish 阶段才拿的**。带 `REFRESH AT` 的语句在 purification（净化）阶段就已经替这条连接拿到了尽可能早的 read holds，所以 validate 能直接 `expect` 它们存在。这个 `expect` 不是随手写的——注释明确写了 "purification acquired read holds if there are REFRESH ATs"，它是一条跨模块的不变量。

拿到 `least_valid_read`（所有 hold 的 `since` 的 join）之后，逐个比对 `refresh_schedule.ats`：任意一个时间点小于 `least_valid_read` 就报 `InputNotReadableAtRefreshAtTime`。含义是"你想在 T 时刻刷一次，但 T 时刻的数据已经被 compact 掉了"。

同一段里还有第二个检查：用 `index_oracle` 重新算一遍"为了让这个视图可读，理论上需要哪些 collection"，和实际拿到的 holds 做差集；非空就报 `ChangedPlan("the set of possible inputs changed during the creation of the materialized view")`。它挡的是"purification 算输入集之后、validate 之前，有人新建了一个索引"——新索引会改变"够用的输入集合"，导致 hold 覆盖不全。

### 第七步：sequence_staged 的循环与取消闸门

校验通过后返回 `CreateMaterializedViewStage::Optimize`，交给 `sequence_staged`。这个驱动器是一个 `loop`，每次迭代做四件事：

1. `return_if_err!(stage.validity().check(self.catalog()), ctx)` —— **先复查**，在任何工作之前。
2. 处理取消通道：`cancel_enabled` 为真时往 `connection_cancel_watches` 里插一个新的 watch channel；如果场上已经有一个且它已经被标记取消过，立刻 `retire(Err(AdapterError::Canceled))`。`CreateMaterializedViewStage` 的 `cancel_enabled` 恒为 `true`，所以物化视图建到一半可以被 `CANCEL`。
3. `stage.stage(self, &mut ctx)` —— 跑这个阶段。返回值是 `StageResult`。
4. 按 `StageResult` 的四条分支走：`Handle(handle)` 把 join handle 交给 `handle_spawn`，并用回调把下一阶段的 `Message` 发回内部命令队列；`HandleRetire(handle)` 同理但回调直接 retire；`Response(resp)` 当场 retire；`Immediate(stage)` 就换掉 `stage` 继续下一轮。

`Handle` 分支的关键在回调：`move |ctx, next| { let _ = internal_cmd_tx.send(next.message(ctx, parent_span)); }`。也就是说，**阶段之间不是靠 await 串起来的，而是靠内部消息队列**。线程池里的活干完之后，通过 `Message::CreateMaterializedViewStageReady { ctx, span, stage }` 把执行上下文原样送回协调器；`message_handler` 收到之后又调一次 `sequence_staged`，从头开始下一轮循环。这就是为什么 `PlanValidity::check` 必须每轮都跑：这是真正意义上的"跨消息"跳转，中间协调器处理过多少别的事都不知道。

`handle_spawn` 本身也没 await，它 `spawn` 一个小任务，里面 `tokio::select!` 在"handle 完成"和"取消信号变真"之间选。取消赢了就 `ctx.retire(Err(AdapterError::Canceled))`，线程池里的优化不会被强杀（Rust 没有这个能力），但结果会被丢弃。

### 第八步：Optimize 阶段分配 id 并把优化扔出去

`create_materialized_view_optimize` 是第一次真正动状态的阶段——它分配 id：

```rust
let (item_id, global_id) = if let ExplainContext::None = explain_ctx {
    self.allocate_user_id().await?
} else {
    self.allocate_transient_id()
};
let (_, view_id) = self.allocate_transient_id();
```

`EXPLAIN` 路径只拿 transient id（不占用户 id 空间），真正建对象才 `allocate_user_id`。第二个 `view_id` 恒为 transient，它是给优化器内部"临时视图"用的占位 id。

注意这里有个细节：id 是在**优化之前**分配的，但 catalog 条目是在**优化之后**才写的。中间这段时间里 `item_id` 已经存在（分配器已经推进），catalog 里却查不到它。这段时间如果这条语句失败，这个 id 就永久空着——id 只保证唯一，不保证连续。

拿完 id 之后是构造优化器和 `spawn_blocking`：

```rust
let mut optimizer = optimize::materialized_view::Optimizer::new(
    self.owned_catalog().as_optimizer_catalog(),
    compute_instance, global_id, view_id,
    column_names.clone(), non_null_assertions.clone(),
    refresh_schedule.clone(), debug_name, optimizer_config,
    self.optimizer_metrics(),
);
Ok(StageResult::Handle(mz_ore::task::spawn_blocking(
    || "optimize create materialized view",
    move || { ... Ok(Box::new(stage)) },
)))
```

`owned_catalog()` 是关键：优化器要在线程池里跑，不能借用协调器，所以把 catalog 的一份 owned 句柄搬进去。同理 `compute_instance` 用的是 `instance_snapshot` 出来的快照，不是活引用。

### 第九步：优化流水线的三级产出与错误三分支

线程池闭包里跑一条三段流水线，每段都包在 `catch_unwind_optimize` 里：

```rust
let local_mir_plan  = optimizer.catch_unwind_optimize(raw_expr)?;
let global_mir_plan = optimizer.catch_unwind_optimize(local_mir_plan.clone())?;
let global_lir_plan = optimizer.catch_unwind_optimize(global_mir_plan.clone())?;
```

`catch_unwind_optimize` 是 `mz_transform` 提供的包装，把优化器内部的 panic 转成 `OptimizerError`。三级产出的含义分别是：本地 MIR（单节点能算的部分）、全局 MIR（带 dataflow 描述的跨节点计划）、全局 LIR（物理计划，可以直接装进 compute）。

错误处理是三分支，这里最容易看错：

- `ExplainContext::None`（真在建对象）→ `return Err(err)`，整个阶段失败。
- `ExplainContext::Plan(explain_ctx)` 且 `explain_ctx.broken` 为真（`EXPLAIN BROKEN`）→ `tracing::error!` 记一条日志，然后带着 `df_meta: Default::default()` 继续走 `Explain` 阶段。理由是"你要的 EXPLAIN 阶段可能发生在出错点之前，还有东西可展示"。
- `ExplainContext::Plan(explain_ctx)` 且 `broken` 为假（普通 `EXPLAIN`）→ 立刻 `return Err(err)`。

闭包最后 `fail::fail_point!("catalog_materialized_view_ready")` 再返回 `Ok(Box::new(stage))`。这个 fail point 是给测试用的：它插在"优化完成、catalog 事务还没开"的位置，注入失败就能测出"优化成功但事务失败"这条路径。

### 第十步：Finish 阶段先验替换目标

`create_materialized_view_finish` 拆开 `CreateMaterializedViewFinish` 之后，第一件事是替换目标校验（仅当 `replacement_target` 是 `Some`）：

```rust
let schema_diff = target.desc.latest().diff(global_lir_plan.desc());
if !schema_diff.is_empty() {
    return Err(AdapterError::ReplacementSchemaMismatch(schema_diff));
}
```

在此之前还有两道：目标必须是物化视图（否则 `AdapterError::internal("create materialized view", "replacement target not a materialized view")`），以及目标不能已经"封口"（`materialized_view_sealed` 为真就报 `ReplaceMaterializedViewSealed`）。`materialized_view_sealed` 的实现简单粗暴——同时问 compute 和 storage 的写前端，**任意一边为空就算封口**，注释解释了原因：两个 controller 是各自独立学到前沿的，谁先看到都算数。

源码自己给这条检查标了 "Best-effort"：检查完之后目标仍然可能封口，所以真正生效的检查在 `APPLY REPLACEMENT` 那边再做一次。`desc.latest()` 的用法也值得注意——它取的是目标的最新版本描述，说明替换目标本身可能已经多版本了。

### 第十一步：select_timestamps 决定三个前沿

接下来是这条流水线里最绕的一段：选时间戳。先算输入集合：

```rust
let id_bundle = dataflow_import_id_bundle(global_lir_plan.df_desc(), cluster_id);
```

它把物理计划的 `source_imports` 摊成 storage id、`index_imports` 摊成 compute id（挂在目标 cluster 下）。然后拿 read holds：如果这条连接在 `txn_read_holds` 里已经有 holds（`REFRESH` 场景就是），直接复用；否则现场 `acquire_read_holds(&id_bundle)`。

`select_timestamps` 返回三个前沿，起点都是 `least_valid_read`，然后按 `refresh_schedule` 调整：

- `storage_as_of` 被推到 **第一次刷新的时间**。理由写在注释里：让用户查这张视图时**等第一次刷新**，而不是先看到一个空视图。
- `dataflow_as_of` 被 `join_assign` 到 `greatest_available_read(&id_bundle).meet(&storage_as_of)`。也就是取"可用的最新读时刻"和"第一次刷新时刻"里更早的那个。为什么不直接跳到第一次刷新：因为那会让第一次刷新之前完全没有预热，`greatest_available_read` 之前的计算反正不会被看见，但"早于第一次刷新"的那段时间可以用来预热。
- `until` 只在"有最后一次刷新"时非空：`refresh_schedule.last_refresh().and_then(|r| r.try_step_forward())`。`try_step_forward` 失败（已经到时间戳上限）就不设 `until`，因为再往后本来也没有数据。

`round_up_timestamp` 返回 `None` 时走 `MaterializedViewWouldNeverRefresh(last_refresh, least_valid_read_ts)`。按 `RefreshSchedule::round_up_timestamp` 的实现，`None` 只可能是"没有 `EVERY`、而且所有 `AT` 都已经早于 `least_valid_read`"——因为只要 `everies` 非空，`round_up_timestamp` 就一定会饱和地给出一个时刻；反过来，只有 `everies` 为空时 `last_refresh()` 才返回 `Some`，所以那句 `expect("if round_up_timestamp returned None, then there should be a last refresh")` 才成立。函数开头还有一句 `assert!(id_bundle.difference(&read_holds.id_bundle()).is_empty(), "we must have read holds for all involved collections")`——它把"输入集合与 hold 集合对不上"当成不变量违反。

不带 `REFRESH` 的普通物化视图走最简单的那条：三个前沿全部等于 `least_valid_read`，`until` 是空前沿。

### 第十二步：把 as_of 写回 create_sql

选完时间戳之后有个容易被忽略的动作：把 `storage_as_of` 写进持久化的 SQL 文本。

```rust
let stmt = mz_sql::parse::parse(&create_sql)?... .ast;
let ast::Statement::CreateMaterializedView(mut stmt) = stmt else { panic!(...) };
stmt.as_of = Some(storage_as_of_ts.into());
create_sql = stmt.to_ast_string_stable();
```

做法是"解析 → 改 AST → 重新渲染成稳定字符串"，不是字符串拼接。`to_ast_string_stable` 保证同一棵 AST 渲染出同一个字符串，这样 catalog dump 的一致性比对才有意义。注释说明了为什么要持久化：**bootstrap 时 `bootstrap_storage_collections` 会读这个 `as_of`**，重启后 storage collection 的起点必须和当初一致，否则会重放或跳数据。

注意写进去的是 `storage_as_of` 而不是 `dataflow_as_of`。两个前沿在这里分道扬镳：一个进 SQL 文本（跟随对象一生），一个只进 dataflow 描述（本次装上集群时用）。

### 第十三步：先写表达式缓存，再开 catalog 事务

下一步是一个有意的顺序颠倒：

```rust
self.catalog().cache_expressions(
    global_id, Some(local_mir_for_cache),
    global_mir_plan.df_desc().clone(), df_desc.clone(),
    df_meta.clone(), optimizer_features,
).await;
```

`cache_expressions` 的文档写得很直白：它"可以在创建条目的 catalog 事务**之前**调用"，而且调用方应该 `.await` 它，这样"任何其他进程（或本进程后续的 bootstrap）在条目变得可见的那一刻，就已经能看到缓存的计划与渲染好的 notice"。

函数内部还会把 `global_mir.as_of`、`global_mir.until`、`physical_plan.as_of`、`physical_plan.until` 全部清空——注释理由是"缓存 timestamp selection 的结果几乎一定是错的，因为将来可能在不同时刻重新安装这个 dataflow"。

这个顺序的代价是：事务如果失败，缓存里就留下一个没有对应 catalog 条目的 `global_id` 条目。它不会被读到（没人拿得到那个 id），但确实占着空间。

### 第十四步：事务副作用里的五步下发顺序

真正改 catalog 的是一个 `ops` 向量，只有两条：

```rust
let ops = vec![
    catalog::Op::DropObjects { objects: drop_ids..., cascade: false },
    catalog::Op::CreateItem { id: item_id, name, item: CatalogItem::MaterializedView(...), owner_id: ... },
];
```

`DropObjects` 在前、`CreateItem` 在后，顺序有意义：替换场景下两个条目可能是同一个名字，先删后建才能过名字唯一性检查。`cascade: false` 也是必须的——`drop_ids` 在规划阶段已经算好了"被替换对象 + 它的依赖者"，这里不允许再级联。

事务的副作用闭包按固定顺序做五件事：

1. `set_optimized_plan(global_id, ...)` 与 `set_physical_plan(global_id, ...)` —— 把两个计划挂到内存 catalog 上（不进 dump）。
2. `persist_dataflow_metainfo(df_meta, global_id)` —— 起一个 future，把 optimizer notice 写进内置表。
3. 给 `df_desc` 装上三个前沿：`set_as_of(dataflow_as_of)`、`set_initial_as_of(initial_as_of)`、`until = until`。
4. `storage.create_collections(storage_metadata, None, vec![(global_id, collection_desc)])` —— 建持久 collection。`collection_desc` 用 `CollectionDescription::for_other(output_desc, Some(storage_as_of))` 构造；如果这是替换场景，还要把 `collection_desc.primary` 指向目标的 `latest_global_id()`，并把 `allow_writes` 置假——**新视图以只读方式起步、直接读写目标那个 shard**，这是替换能平滑切换的关键。
5. `initialize_storage_read_policies(btreeset![item_id], compaction_window.unwrap_or(Default))`，然后 `ship_dataflow_and_notice_builtin_table_updates(df_desc, cluster_id, notice_builtin_updates_fut, target_replica)`，最后 `if allow_writes { coord.allow_writes(cluster_id, global_id) }`。

第 5 步的最后一句是"从只读到可写"的开关。`ship_dataflow_and_notice_builtin_table_updates` 则是把"下发 dataflow"和"等 notice 写入内置表"两个 future 用 `futures::future::join` 并行跑——它不等 catalog 事务提交，因为闭包本身就在事务的副作用阶段执行。

外面那层 `catalog_transact_with_side_effects` 还有一层结构：先 `catalog_transact_inner` 落盘，再 `apply_catalog_implications(...).expect("cannot fail to apply catalog update implications")`，然后 `futures::future::join(side_effect_fut, table_updates)`。那个 `expect` 说明了一件事：**catalog 已经改了但 implication 应用不下去时，代码选择 panic 而不是回滚**，让重启与 bootstrap 去收敛。

### 第十五步：事务结果的三分支与 notice 的迟到

最后是一个三分支 `match`：

- `Ok(_)` → 先把 `raw_df_meta.optimizer_notices` 发给用户（`emit_raw_optimizer_notices_to_user`），再返回 `ExecuteResponse::CreatedMaterializedView`。
- `Err(AdapterError::Catalog(... ItemAlreadyExists(_, _)))` 且 `if_not_exists` 为真 → 给会话加一条 `AdapterNotice::ObjectAlreadyExists { ty: "materialized view" }`，仍然返回 `CreatedMaterializedView`。注意它**只特判这一个错误变体**，其他错误照旧上抛。
- 其余 `Err(err)` → 上抛。

notice 的发送时机是这条流水线里很讲究的一处。`Finish` 阶段渲染了**两遍** notice：一遍用系统会话的 humanizer 渲染，随 catalog 事务持久化（这样重启后与之无关的进程也读得到）；一遍保留原始 `RawOptimizerNotice` 在手上，等事务成功之后才用**用户会话**的 humanizer 渲染并发送。注释解释了原因：如果事务失败，用户不该看到"关于一个根本没建成的对象"的提示。

`notice_ids` 也是提前分配的：`repeat_with(|| self.allocate_transient_id()).take(notices.len())`，因为渲染持久 notice 需要一个稳定的 `GlobalId` 指向那个"还没建出来的自己"，而 `ExprHumanizerExt` 正是用它把裸 id 换成用户看得懂的名字。

<figure class="wiki-viz" data-viz="cmv-plan-to-dataflow" data-kind="sequence-diagram" data-title="从 sequence_create_materialized_view 到 dataflow 装上集群的一次往返：哪几步在协调器线程、哪几步在线程池"></figure>

## 一次操作里数据怎么变

拿一条具体的语句走完：集群 `c1` 上有表 `t`，`t` 已有一个索引；现在执行 `CREATE MATERIALIZED VIEW mv AS SELECT a, count(*) FROM t GROUP BY a`，不带 `REFRESH`。

| 步 | 动作 | catalog | 分配出去的 id | 控制器 |
|---|---|---|---|---|
| 0 | 起点 | 无 `mv` 条目 | `item_id` 未分配 | 无 mv 的 collection / dataflow |
| 1 | `validate`：时间线、log 依赖、system 列、`PlanValidity` 快照 | 未动 | 未分配 | 未动 |
| 2 | 进入 `Optimize`：`allocate_user_id` 拿 `item_id` 与 `global_id`，再拿一个 transient `view_id` | 未动 | `item_id`、`global_id`、`view_id` | 未动 |
| 3 | 线程池跑三级优化，产出 local MIR / global MIR / global LIR | 未动 | 未动 | 未动 |
| 4 | `Finish`：`dataflow_import_id_bundle` 算出输入集合，复用或现拿 read holds | 未动 | 未动 | 未动 |
| 5 | `select_timestamps`：三个前沿全等于 `least_valid_read`（无 `REFRESH` 时最简） | 未动 | 未动 | 未动 |
| 6 | 把 `storage_as_of` 写回 `create_sql` 的 `as_of` | 未动 | 未动 | 未动 |
| 7 | `cache_expressions` 并 await | 表达式缓存里出现 `global_id` 的三份计划 | 未动 | 未动 |
| 8 | `catalog_transact_with_side_effects`：`DropObjects` + `CreateItem` 落盘 | 有 `mv` 条目，`initial_as_of` 已定 | `item_id` 已被占用 | 未动 |
| 9 | 副作用：`set_optimized_plan` / `set_physical_plan` / `persist_dataflow_metainfo` | 内存 catalog 上挂了两个计划 | 未动 | metainfo future 已起 |
| 10 | 副作用：`create_collections` + `initialize_storage_read_policies` | 未动 | 未动 | storage 里出现 mv 的 collection 与读策略 |
| 11 | 副作用：`ship_dataflow_and_notice_builtin_table_updates` | 未动 | 未动 | compute 里出现 dataflow，写前端在 `least_valid_read` |
| 12 | 副作用：`allow_writes(cluster_id, global_id)` | 未动 | 未动 | 写许可从 false 变 true |
| 13 | 事务成功后 `emit_raw_optimizer_notices_to_user` | 未动 | 未动 | 未动 |

三点值得留意。

**第 2 步到第 7 步，catalog 里查不到 `mv`**：这段窗口可能很长（优化是秒级甚至更久）。但 `item_id` 已经被分配走了，所以别人不可能抢到同一个 id——id 的唯一性不依赖 catalog 条目存在。

**第 7 步在第 8 步之前**：表达式缓存先于 catalog 条目可见。反过来的话，其他进程可能在极短窗口里看到一个"有 catalog 条目但缓存里查不到计划"的物化视图。

**第 11 步和第 8 步不是先后关系**：`ship_dataflow` 在事务的副作用闭包里执行，而 `catalog_transact_with_side_effects` 又把副作用 future 与内置表更新 future 并行 join。所以"catalog 已提交但 dataflow 还没装上"这个窗口存在，且是设计上允许的——bootstrap 会补。

带 `REFRESH EVERY '1h'` 时，表里第 5 步会变：`storage_as_of` 变成"下一个整点"，`dataflow_as_of` 变成 `greatest_available_read` 与那个整点里更早的那个，`until` 是空前沿（`EVERY` 没有最后刷新）。带 `REFRESH AT '2026-01-01'` 时 `until` 是那次刷新时间戳的下一步。

### 换一条失败的语句，看每一步在哪停

把上表的语句改成"依赖一张 log source"（比如 `SELECT * FROM mz_metrics` 之类），整张表的后续全部消失，只剩一行：第 1 步里紧接时间线之后的 log 依赖检查返回 `InvalidLogDependency`，`return_if_err!` 把它变成 `ctx.retire(Err(e))`，函数结束。**id 没分配、缓存没写、事务没开、controller 没碰**。这是"失败不留痕"最干净的一种。

换成"优化器内部报错"的语句，前四步照旧走完（有 id 分配、缓存也没写），第 5 步的 `Err(err)` 分支在 `ExplainContext::None` 下 `return Err(err)`，阶段链断开。此时 `item_id` 与 `global_id` 已经烧掉，但 catalog 里没有条目、控制器里没有 collection，所以下一次同名 `CREATE` 会拿到全新的 id，而不是撞上那个幽灵。

再换成"`REFRESH AT` 的时间点已经不可读"的语句，前两步都没走到：这道检查在 validate 的最后一段，直接在第 1 步就报错。

### 同一条语句里三个"角色"各看什么

一次建视图牵动三个视角，它们的"完成"时刻不同：

- **catalog 视角**：第 8 步事务提交即完成。之后 `SHOW MATERIALIZED VIEWS` 能看到它，`information_schema` 里有它的一行。
- **storage 视角**：第 10 步 `create_collections` 完成才算有 collection。这一步在事务副作用里，所以它一定发生在 catalog 提交之后。
- **compute 视角**：第 11 步 `ship_dataflow` 完成才算有 dataflow。它和内置表更新并行，所以"notice 已进表、dataflow 还没装"也是个合法中间态。

这也解释了为什么 `materialized_view_sealed` 要同时问 compute 和 storage：两个视角各有一套写前端，任意一个推进到空前沿都说明这个视图"再也不会变了"。

## 关键取舍

### 取舍一：用未优化的表达式判依赖，宁可多拒

`validate_timeline_context` 和 log 依赖检查用的都是 `expr.depends_on()`，也就是 `HirRelationExpr` 上的依赖，不是优化之后的。注释把理由写明了："我们在**未优化的计划**上做这件事，是为了更好地反映用户写了什么。比如我们想拒绝依赖 log source 的查询，即使我们**技术上能**在优化中把这个引用优化掉。"

代价很实在：一条"从 log source 读了一列但外层常量折叠把它丢掉了"的查询会被拒，尽管优化后的计划里根本没有那个依赖。放弃的是"尽可能放行"，换到的是"错误信息对得上用户写的 SQL"。如果换成优化后再判，用户会收到一条指向他看不出问题的错误，因为在他眼里那列确实被用到了。

### 取舍二：优化在别的线程跑，用 `PlanValidity` 换一致性

`Optimize` 阶段必然 `spawn_blocking`：优化是 CPU 密集的，跑在协调器线程上会把所有连接卡住。这直接放弃了"优化期间世界不变"这个假设——协调器线程在这段时间里会继续处理别的 DDL。

代价是每条语句都可能在阶段跳转处失败，而且失败时**已经烧掉的优化时间全白费**。这是有意的：宁可让用户看到一条 `ConcurrentDependencyDrop` 然后重试，也不接受"优化基于旧 schema、写 catalog 用的是新 schema"这种静默错配。`check` 的快路径（revision 没变就直接返回）把常态开销压到了"读一个 `u64` 并比较"。

### 取舍三：表达式缓存先写、catalog 后写

`cache_expressions` 在事务之前 `await`，换来的是"条目可见那一刻缓存一定在"。反过来的顺序会让别的进程在一个极小窗口里读到"有条目、没计划"的物化视图，那时它只能退化成重新解析 `create_sql`。

代价是事务失败会留下孤儿缓存条目。代码接受了这个代价，因为孤儿条目无法被寻址（`global_id` 只在成功的 catalog 条目里出现），只是占了空间。**用一点空间泄漏换掉一个读侧的一致性缺口**，这个交换在"失败很少、读到很快"的分布下是划算的。

### 取舍四：notice 渲染两遍，用户那份延后

持久化那份要用系统会话的 humanizer（不能依赖任何用户会话还在），发给用户那份要用用户会话的 humanizer（要按用户当前 database/schema 限定名）。两遍渲染各有各的必要性，代码没有试图复用。

代价是 notice 渲染成本翻倍，而且要额外分配一批 transient `GlobalId` 给渲染用。换来的是"失败的事务不会给用户发幻影提示"——这个体验问题在真实使用里比多渲染一遍贵得多。

### 取舍五：替换用只读起步，共享目标 shard

替换场景下新视图的 `collection_desc.primary` 指向目标的 `latest_global_id()`，`allow_writes` 置假，直到 `ship_dataflow` 之后才放开。这放弃了"新视图立刻独立可写"，换来的是替换过程里两个视图读同一个 shard——切换时数据不用搬。

代价是 `materialized_view_sealed` 这条检查只能是 best-effort：两个 controller 各自学前沿，检查完之后目标还可能封口。所以 `APPLY REPLACEMENT` 那边必须再查一次。

## 边界与常见误解

**误解一：以为校验都发生在 `create_materialized_view_validate` 里。** 实际它有四道检查（时间线、log 依赖、system 列歧义、`REFRESH AT` 可读性），但**替换目标的三道检查在 `Finish` 阶段**：目标必须是物化视图、不能已封口、schema 必须一致。分开放不是疏忽——替换目标的名字解析在 `plan` 阶段完成，但它的 schema 要等新视图的 LIR 出来后才有得比。

**误解二：以为 `PlanValidity::check` 每次都全量扫一遍依赖。** 它的第一行是 `if self.transient_revision == catalog.transient_revision() { return Ok(()) }`。catalog 在这期间没被改过就直接返回，一遍遍历都不做。只有真的变了才逐个 `try_get_entry`，查完再把 revision 更新成当前值，让下一次又能走快路径。

**误解三：以为物化视图也开了依赖内容哈希校验。** 没有。`with_dependency_hash_check` 是**选择性开启**的，注释写明只给"读改写依赖的 `create_sql`"的计划用（举的例子是 `ALTER CONNECTION ... ROTATE KEYS`）。物化视图只检查依赖**存在**，不检查依赖的 `create_sql` 有没有被改。原因是良性的 `RENAME` 会重写依赖的 `create_sql`，若默认开启，只读计划会被这种无关改动误伤——依赖是按稳定 id 引用的，改名不影响优化结果。

**误解四：以为 `sequence_create_materialized_view` 就在 `inner.rs` 里。** 不在。`inner.rs` 只是声明了 `mod create_materialized_view;` 并提供了 `sequence_staged`、`handle_spawn`、`return_if_err`、`validate_system_column_references` 这些共用件；`sequence_create_materialized_view` 本体、`create_materialized_view_validate`、`create_materialized_view_optimize`、`create_materialized_view_finish`、`select_timestamps` 全部住在 `inner/create_materialized_view.rs`。按函数名去 `inner.rs` 里找会一无所获——这类"符号在子模块而不是父文件"的错位，是查这类大仓时最容易踩的坑。

**误解五：以为 `create_sql` 存进去就是用户敲的那串字符。** 不是。`Finish` 阶段会把它重新解析、把 `as_of` 设成 `storage_as_of`、再用 `to_ast_string_stable` 渲染回来。所以 catalog 里存的是**改写过 `as_of` 的规范形式**，不是原文。这也意味着 `create_sql` 必须能被本版本的解析器 roundtrip，否则会报 `AdapterError::internal("create materialized view", "original SQL should roundtrip")`。

**误解六：以为 dataflow 是 catalog 事务提交之后才下发的。** 不是。它在 `catalog_transact_with_side_effects` 的副作用闭包里下发，与内置表更新 future 并行。所以"catalog 里有条目、compute 里还没有 dataflow"这个窗口真实存在，而且是被接受的——重启时 bootstrap 会按 catalog 重新装。

**误解七：以为 `dataflow_as_of` 和 `storage_as_of` 总是同一个值。** 无 `REFRESH` 时相同，都是 `least_valid_read`。带 `REFRESH` 时故意分开：`storage_as_of` 推到第一次刷新时刻（让查询等到第一次刷新，而不是看到空视图），`dataflow_as_of` 取 `greatest_available_read` 与它更早的那个（让第一次刷新之前可以预热）。`create_sql` 里持久化的是前者，因为 bootstrap 只关心 storage collection 的起点。

**误解八：以为 `if_not_exists` 会吞掉所有错误。** 不会。它只特判 `AdapterError::Catalog` 里 `ErrorKind::Sql(CatalogError::ItemAlreadyExists(_, _))` 这一个变体，然后加一条 `ObjectAlreadyExists` notice、返回 `CreatedMaterializedView`。其他任何错误——包括同样是 catalog 错误的 `ItemAlreadyExists` 以外的变体——照旧上抛。

**误解九：以为 `REFRESH AT` 的 read holds 是 `Finish` 阶段才拿的。** 不是。purification 阶段就已经替这条连接拿好了，`validate` 里那句 `expect("purification acquired read holds if there are REFRESH ATs")` 就是在依赖这条跨模块不变量。`Finish` 阶段的写法是"有就复用、没有才现拿"（`self.txn_read_holds.get(...)` 命中就用，否则 `acquire_read_holds`），所以两种来源都会出现。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `sequence_create_materialized_view` | 入口：校验 → `sequence_staged`，本体只有两句 |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `create_materialized_view_validate` | 四道前置检查（时间线、log 依赖、system 列歧义、REFRESH AT 可读性）+ 构造 `PlanValidity` |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `create_materialized_view_optimize` | 分配 id、`spawn_blocking` 跑三级优化、错误三分支 |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `create_materialized_view_finish` | 替换目标校验、选时间戳、写缓存、开事务、下发 |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `select_timestamps` | 三个前沿的取值规则与 `WouldNeverRefresh` 判定 |
| `src/adapter/src/coord/sequencer/inner.rs` | `sequence_staged` | 阶段循环：每轮先 `check`、再处理取消、再跑阶段 |
| `src/adapter/src/coord/sequencer/inner.rs` | `handle_spawn` | `select!` 在优化完成与取消之间选，结果经消息队列回协调器 |
| `src/adapter/src/coord/sequencer/inner.rs` | `return_if_err` | 把错误变成 `ctx.retire`，是"失败不留痕"的落点 |
| `src/adapter/src/coord/sequencer/inner.rs` | `validate_system_column_references` | `ambiguous_columns` 与系统 relation 的交叉判定 |
| `src/adapter/src/coord.rs` | `CreateMaterializedViewStage` | 三变体状态机，字段差异标出"优化跑完了" |
| `src/adapter/src/coord.rs` | `Staged` | 阶段契约：`validity` / `stage` / `message` / `cancel_enabled` |
| `src/adapter/src/coord.rs` | `StageResult` | 四条分支决定"当场响应还是扔线程池" |
| `src/adapter/src/coord.rs` | `ship_dataflow_and_notice_builtin_table_updates` | 下发 dataflow 与等 notice 写入内置表并行 |
| `src/adapter/src/coord/validity.rs` | `PlanValidity` | 跨线程一致性凭证，七个字段两类用途 |
| `src/adapter/src/coord/validity.rs` | `transient_revision` | `check` 快路径的判据，未变则零遍历返回 |
| `src/adapter/src/catalog/timeline.rs` | `validate_timeline_context` | 多条时间线混在一个 dataflow 里就拒 |
| `src/adapter/src/catalog.rs` | `cache_expressions` | 事务前写持久表达式缓存，并清空 `as_of` / `until` |

## 参考

- [Materialize 官方仓库](https://github.com/MaterializeInc/materialize)：本文所有符号的出处，`src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` 是主战场。
- [CREATE MATERIALIZED VIEW 语法与选项](https://materialize.com/docs/sql/create-materialized-view/)：`REFRESH`、`AS OF`、`REPLACE` 三类选项的官方语义，与本文第六、十一、十二步的取值规则对得上。
- [Materialize 的 REFRESH 调度说明](https://materialize.com/docs/sql/create-materialized-view/#refresh)：`REFRESH EVERY` 与 `REFRESH AT` 的区别，以及"第一次刷新前查询会阻塞"这一行为的文档依据。
- [Materialize 架构总览](https://materialize.com/docs/get-started/key-concepts/)：adapter / storage / compute 三层的分工，帮助理解为什么一次建视图要碰三个 controller。

## 与主核 / AI 的关系

主核的 DDL 路径目前是"校验 + 直接写元数据"，没有多阶段状态机，也没有跨线程优化。对照这一页，五条工程启示：

1. **把"校验"和"改状态"之间的顺序写成硬约束。** 这里的顺序是"全部门禁过完才分配 id、分配 id 之后才优化、优化成功才开事务"。三步之间的任何一次交换都会造出残骸。给 agent 写这类流程时，顺序必须显式写进规格，只写"要先校验"是不够的——它可能把"分配 id"当成校验的一部分。
2. **跨线程时要有一份"我出发时的世界"的凭证。** `PlanValidity` 只有七个字段，却把"依赖没了、集群没了、角色没了"三类漂移全部变成可读错误。没有这份凭证，跨线程的代码只能靠"大概不会变"来写，那等于把 bug 藏在概率里。
3. **快路径是一致性检查能每轮都跑的前提。** `transient_revision` 相等就直接返回，让"每个阶段跳转都查一遍"这件事的成本降到可以忽略。给 agent 设计任何"每步都验"的方案时，必须同时给出快路径，否则它要么不验、要么被验拖死。
4. **缓存可以早写，但要把不可寻址的孤儿当成可接受代价。** `cache_expressions` 在事务前 `await`，代价是失败留孤儿。这个取舍能成立的前提是"孤儿不可寻址"。给 agent 设计缓存时，得同时说明"失败留下的垃圾怎么不被读到"，否则它会去加一套回滚，把顺序优势全丢掉。
5. **面向用户的输出要等成功之后再发。** notice 渲染两遍、用户那份延后到事务成功，都是为了不让用户看到"关于一个没建成的对象"的提示。这类"迟到但不撒谎"的输出策略，值得写进任何会给用户反馈的流程规格里。
