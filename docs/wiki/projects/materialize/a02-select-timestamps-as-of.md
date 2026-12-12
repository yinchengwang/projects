---
project: materialize
feature: select-timestamps-as-of
title: select_timestamps 的双 as_of 选择
page_type: feature
schema_version: 2
refs:
  - path: src/adapter/src/coord/sequencer/inner/create_materialized_view.rs
    symbols: [create_materialized_view_finish, select_timestamps, initial_as_of]
  - path: src/adapter/src/coord/read_policy.rs
    symbols: [ReadHolds, least_valid_read, acquire_read_holds]
  - path: src/adapter/src/coord/timestamp_selection.rs
    symbols: [TimestampDetermination, determine_timestamp_for_inner, determine_timestamp_via_constraints, greatest_available_read, least_valid_write]
  - path: src/adapter/src/peek_sequencing.rs
    symbols: [determine_timestamp, real_time_recency_ts]
  - path: src/adapter/src/coord/sequencer/inner.rs
    symbols: [determine_real_time_recent_timestamp, await_real_time_recent_timestamp, RtrTimestampFuture]
  - path: src/repr/src/refresh_schedule.rs
    symbols: [RefreshSchedule, round_up_timestamp, last_refresh]
---

# select_timestamps 的双 as_of 选择

## 先讲个场景

你有一张订单明细表，想在上头建一张按小时刷新的物化视图：`CREATE MATERIALIZED VIEW mv_hourly AS SELECT shop_id, count(*) FROM orders GROUP BY shop_id REFRESH EVERY '1h'`。语句返回时，集群里已经多了一个数据流，但它的输出还是空的——第一次刷新要等到整点。

现在有两个互相矛盾的诉求。**第一个来自用户**：语句一返回，客户端立刻 `SELECT * FROM mv_hourly`，用户希望看到的是"整点那次刷新的结果"，而不是一个空表。如果视图的存储起点被定在"现在"，用户就会在这一个小时内反复查到一个空的 `mv_hourly`，然后怀疑自己建错了。**第二个来自机器**：数据流本身必须从现在就开始跑，把 `orders` 从当下这个时刻到整点之间的增量先算出来。如果数据流的起点也被钉在整点，那么从建表到现在这一整段时间的输入就没人处理，等到整点第一次刷新时，它还得回头补这半小时的账，第一次刷新反而会晚。

这两个诉求没法用同一个时间戳满足。于是 Materialize 在一次建视图里**选两个时间戳**：一个交给存储侧做可见性边界，一个交给计算侧做数据流起点。这就是 `select_timestamps` 干的事——它返回 `(dataflow_as_of, storage_as_of, until)` 三个前沿，前两个通常不相等。

而"选时间戳"这件事在系统里还有第二套代码：用户真正执行 `SELECT` 时，`peek_sequencing.rs` 里的 `determine_timestamp` 会从约束求解器里算出一个时间戳，并且可能先向存储要一个"实时新鲜度"时间戳（real-time recency）当硬下界。**同一次建视图、同一次查询，选点用的不是同一套逻辑**：建视图那套只看读锁和刷新表，查询那套还要看隔离级别、时间戳 oracle、`AS OF` 子句和 RTR。这一页把两套都讲清楚，重点是它们的差别为什么必须存在。

## 一句话职责

`select_timestamps` 在 `create_materialized_view_finish` 里被调用一次，输入是物理计划的导入集合、可选的 `RefreshSchedule` 和已经拿到的 `ReadHolds`，输出三个前沿：`storage_as_of`（存储集合的可见性起点，带 `REFRESH` 时被推到第一次刷新）、`dataflow_as_of`（数据流起点，取"可用最新读时刻"与首次刷新里更早的那个以便预热）、以及 `until`（只由"最后一次刷新"决定，周期刷新时为空前沿）；查询侧的 `determine_timestamp` 则走另一条路，用约束求解器把读锁前沿、时间戳 oracle、隔离级别、用户 `AS OF` 与 real-time recency 时间戳合成一个 `TimestampDetermination`。

## 机制是什么

### 它解决什么

三个具体问题，每个都能对上一种真实误用：

1. **"建好了但是空的"**。`storage_as_of` 就是存储集合的 `since`。用户查这张视图时，读的时刻必须不早于它。把它推到第一次刷新时刻，等价于"查询会阻塞到第一次刷新完成"。这是有意的：宁可让用户等，也不要让他看到一个结构正确但内容为空的表——空表和空结果在 SQL 里长得太像了。
2. **"第一次刷新特别慢"**。`dataflow_as_of` 只推到 `greatest_available_read`（当前可用数据的最新时刻），不推到首次刷新。这样从建表到首次刷新之间的这段时间，数据流可以先把输入消化掉，等到刷新时刻只需要做最后一步。`select_timestamps` 的注释把这句话写得很直白：直接把 `dataflow_as_of` 推到首次刷新会"阻止第一次刷新前的预热"。
3. **"这张视图永远不会刷新了"**。带 `REFRESH AT` 的视图有个硬失败条件：如果所有 `AT` 时刻都已经早于 `least_valid_read`，那么第一次刷新永远等不到。这时 `round_up_timestamp` 返回 `None`，代码返回 `MaterializedViewWouldNeverRefresh(last_refresh, least_valid_read)`，而不是悄悄建一张永远空的表。

### 它不解决什么

四条明确边界：

- **不分配时间戳**。`select_timestamps` 全程不碰时间戳 oracle，也不看隔离级别。它拿到的 `least_valid_read` 是 `ReadHolds` 里各 hold 的 `since` 的 join，是"这些集合现在最早能读到哪"，不是"现在几点"。
- **不判断能不能读**。`REFRESH AT` 时刻是否可读，是在 `create_materialized_view_validate` 里用同一个 `least_valid_read` 逐个比对 `refresh_schedule.ats` 做的，失败报 `InputNotReadableAtRefreshAtTime`。`select_timestamps` 只负责"选点"，不负责"校验"。
- **不负责重装时的时间戳**。重启后 bootstrap 走 `bootstrap_storage_collections`，它读的是 catalog 里持久化的 `create_sql` 和 `initial_as_of`，不重新调这个函数。这也是把 `storage_as_of` 写进 SQL 文本的原因。
- **不解释冲突**。`least_valid_write` 用 `extend` 逐个往前沿里塞元素，所以某个输入的写前沿是空集（集合已封口）时它**不贡献任何元素**，而不是把整体拉成空。只有当所有输入都封口时结果才是空前沿，此时 `greatest_available_read` 也是空，`meet` 与 `join_assign` 都把它当格子的顶、传下去仍是空，最后装着空 `as_of` 装上去、不产数据。函数对这条路径没有特判，唯一的"空"分支是读侧 `least_valid_read.as_option()` 为 `None` 的那句 `soft_panic_or_log`。

### 上下游是谁

- **上游**：`create_materialized_view_finish` 先用 `dataflow_import_id_bundle` 把物理计划拆成 `CollectionIdBundle`（`source_imports` 摊成 storage id，`index_imports` 摊成目标 cluster 下的 compute id），再去 `txn_read_holds` 里找这条连接已有的 holds——带 `REFRESH` 的语句在 purification 阶段就已经拿过了；没找到才现场 `acquire_read_holds`。
- **下游**：三个返回值分别落到三个地方。`storage_as_of` 变成 `CollectionDescription::for_other` 的 `since`、`initial_as_of` 字段、以及重写进 `create_sql` 的 `AS OF`；`dataflow_as_of` 进 `df_desc.set_as_of`；`until` 进 `df_desc.until`。
- **邻居**：查询侧的 `determine_timestamp`（在 `peek_sequencing.rs`）与 `determine_real_time_recent_timestamp`（在 `coord/sequencer/inner.rs`）是同一件事的另一半，它们共享 `ReadHolds`、`least_valid_write`、`greatest_available_read` 这些基础设施。

<figure class="wiki-viz" data-viz="st-refresh-fork" data-kind="flow-chart" data-title="无 REFRESH 与有 REFRESH 的分叉：两条前沿在哪一步分开、哪一步会返回 MaterializedViewWouldNeverRefresh"></figure>

## 数据结构长什么样

### 返回值是一个三元组，不是两个字段

`select_timestamps` 的签名里没有结构体，直接返回三个 `Antichain<mz_repr::Timestamp>` 的元组，顺序是 `(dataflow_as_of, storage_as_of, until)`。这个顺序在调用点被同一行 `let` 解构，没有名字可依赖，所以下面三个变量名就是唯一的语义载体。三个都是**前沿**而不是标量：前沿可以是一个时间点，也可以是空集（`[]`），空集表示"再也不会有数据了"。

用前沿而不是 `Timestamp` 的直接好处是 `until` 能表达"没有终点"。不带最后一次刷新的视图（`REFRESH EVERY`）没有终点，用空前沿表示；带 `REFRESH AT` 的视图有终点，用 `{最后一次刷新 + 1}` 表示。如果换成 `Option<Timestamp>`，下游 `set_as_of` / `until` 的调用点就要多一层适配，而 `DataflowDescription` 本来就用 `Antichain`。

### ReadHolds 是两张表，加上一个 join

`ReadHolds` 只有两个字段：`storage_holds: BTreeMap<GlobalId, ReadHold>` 与 `compute_holds: BTreeMap<(ComputeInstanceId, GlobalId), ReadHold>`。存储侧按 `GlobalId` 索引，计算侧按"实例 + `GlobalId`"索引，因为同一个 `GlobalId` 在不同 cluster 上是不同的集合。

`least_valid_read()` 的实现是把 `since` 逐个 `join_assign` 进一个从 `Timestamp::minimum()` 起头的单元素前沿。这里的关键是**起点是 minimum 而不是空集**：没有任何 hold 时返回 `{0}`，而不是 `[]`。空集只会出现在某个 hold 的 `since` 本身为空的时候，也就是那个集合在被持有期间被删掉了。

`ReadHolds::id_bundle()` 是反向操作，把这些 key 摊回一个 `CollectionIdBundle`。`select_timestamps` 开头那句 `assert!` 就是拿它和入参比：`id_bundle.difference(&read_holds.id_bundle()).is_empty()`。方向不能反——只要求"计划要的输入都有 hold"，不要求"hold 里没有多余的东西"，因为 purification 阶段按 `sufficient_collections` 拿的 hold 通常比这条计划的直接输入更大。

### RefreshSchedule 只有两个向量

`RefreshSchedule` 的字段只有 `everies: Vec<RefreshEvery>` 与 `ats: Vec<Timestamp>`。`RefreshEvery` 也只有两个字段：`interval: Duration` 与 `aligned_to: Timestamp`。`REFRESH EVERY '1h'` 落到这里是一条 `everies` 记录，`REFRESH AT '2026-01-01'` 落到 `ats` 里一个元素。两者可以同时出现，SQL 层不禁止。

三个方法决定了下游的全部行为：

- `round_up_timestamp(timestamp)` 返回"不早于 `timestamp` 的下一个刷新点"。对 `everies` 里的每一项算一次周期取整（**饱和**，溢出就返回 `Timestamp::MAX`），把 `ats` 里所有 `>= timestamp` 的元素也放进候选，取最小值。全都没有就返回 `None`。
- `last_refresh()` 在 `everies` 非空时**恒返回 `None`**，只有在 `ats` 非空且 `everies` 为空时才返回 `ats` 的最大值。这条规则直接决定了 `until`。
- `is_empty()` 判断两个向量都空。SQL 规划阶段正是用它把"没写 `REFRESH`"归一成 `None` 而不是空 `RefreshSchedule`。

### TimestampDetermination 的八个字段

查询侧不返回三元组，返回一个 `TimestampDetermination`，八个字段分成四组：

- **选出来的点**：`timestamp_context: TimestampContext`，要么是 `TimelineTimestamp { timeline, chosen_ts, oracle_ts }`，要么是 `NoTimestamp`。注意 `chosen_ts` 与 `oracle_ts` 是两个字段——注释专门说明"当集合在 oracle 时间戳上不可读时，选中的时刻会晚于 oracle"，此时必须等 oracle 也推进到 `chosen_ts` 才能回包。
- **前沿快照**：`since`（就是 `read_holds.least_valid_read()`）、`upper`（`least_valid_write`）、`largest_not_in_advance_of_upper`（`upper` 里每个元素 `step_back`，`{0}` 退不动就取 `Timestamp::minimum()`）。
- **三个来源各自的证据**：`oracle_read_ts`、`session_oracle_read_ts`、`real_time_recency_ts`，各自 `Option`。它们不是"用了哪个"，而是"当时手上有什么"，用于 `EXPLAIN TIMESTAMP` 展示与 `Constraints` 里的 `Reason` 对齐。
- **`constraints: Constraints`**：`lower` 与 `upper` 两个 `Vec<(Antichain, Reason)>`。`Reason` 有五种：`ComputeInput`、`StorageInput`、`IsolationLevel`、`RealTimeRecency`、`QueryAsOf`。这是"这个时间戳为什么是这个值"的可解释性载体。

`respond_immediately()` 只读两个字段：`timestamp_context` 与 `upper`。`chosen_ts` 不早于 `upper` 的所有元素时返回真，意思是"结果已经就绪，不用等"。物化视图创建不产生 peek，所以这个方法在建视图路径上完全用不到。

### MaterializedView 条目里的 initial_as_of

`Finish` 阶段写进 catalog 的 `MaterializedView` 有一个 `initial_as_of: Option<Antichain<Timestamp>>`，注释写明"它不随重启改变，而数据流自己的 `as_of` 可以不同"。它和 `create_sql` 里的 `AS OF` 是同一份信息的两种形态：一个是结构化的字段，一个是能被解析回来的文本。

`create_sql` 里那份是 bootstrap 用的，`initial_as_of` 字段是运行期用的。两处都存在，是因为 bootstrap 的第一步只能拿到 SQL 文本（此时还没解析出表达式），而运行期不想反复解析字符串。

<figure class="wiki-viz" data-viz="st-asof-pair" data-kind="state-diff" data-title="dataflow_as_of 与 storage_as_of 的差别：一次带 REFRESH 的建视图里两个前沿分别落在哪"></figure>

## 怎么实现的

### 第一步：一条"建视图"里其实有三个起点

先把三个命名的东西摆清楚，后面所有细节都挂在这三个名字上：

- `storage_as_of`：存储集合的 `since`，也就是"这张视图从哪一刻开始可读"。它决定用户查询会不会被挡住。
- `dataflow_as_of`：数据流被安装时的 `as_of`，也就是"计算从哪一刻开始积累"。它决定预热从什么时候开始。
- `initial_as_of`：`Finish` 阶段用 `storage_as_of.clone()` 得到的一份副本，同时写进 catalog 条目和 `create_sql`。

三者里只有前两个是 `select_timestamps` 选的，第三个是它的拷贝。这个拷贝动作只有一行，但它把"本次安装用的时刻"转成了"这个对象终身的时刻"，重要性远大于它的长度。

### 第二步：先把输入摊成一个 id bundle

第一步不是选点，是算"这次要读哪些集合"：

```rust
let id_bundle = dataflow_import_id_bundle(global_lir_plan.df_desc(), cluster_id);
```

`dataflow_import_id_bundle` 的函数体只有三条语句：`source_imports.keys()` 收成 `storage_ids`，`index_imports.keys()` 收成 `compute_ids` 并挂到传入的 `compute_instance` 下，最后组装成 `CollectionIdBundle`。它读的是**物理计划（LIR）**，不是未优化的表达式，也不是全局 MIR。这个选择很重要：优化可能把某个输入整个消掉（比如常量折叠后不再需要某个索引），用物理计划算出来的集合才是真正要持有读锁的集合。

反过来，如果用未优化表达式算，就会为一堆实际不读的集合拿读锁——不仅浪费，还会因为多拿了 hold 而让 `least_valid_read` 变早（join 的是多个 `since` 的上界，多一个就可能更早），从而选出一个更旧的起点。

顺带说一句方向：`compute_ids` 的键是 `cluster_id`，即**这张视图要装到哪个 cluster 上**，而不是输入索引原本所在的 cluster。语义上"我要读这个索引"这个动作发生在目标 cluster 的实例里，所以 hold 也要按目标实例记。

### 第三步：read holds 从哪来——复用还是现拿

拿到 bundle 之后，第一件事是找现成的 hold：

```rust
let read_holds = if let Some(txn_reads) = self.txn_read_holds.get(ctx.session().conn_id()) {
    txn_reads
} else {
    read_holds_owned = self.acquire_read_holds(&id_bundle);
    &read_holds_owned
};
```

这里 `read_holds_owned` 在 `if` 之前就声明，是这个写法的必然结果：两个分支要返回同一个引用，而其中一个分支的所有者必须在分支外活着。Rust 不允许把只在 `else` 里构造的值的引用交出去。

为什么带 `REFRESH` 的语句一定有现成 hold？因为 purification 阶段的 `resolve_mz_now_for_create_materialized_view` 一旦发现 `with_options` 里有任何 `Refresh(...)`，就会 `acquire_read_holds(&ids)` 并 `store_transaction_read_holds`。它的注释解释了为什么对所有 `REFRESH` 选项都拿、而不只是 `REFRESH AT`——"避免出现太多条做不同事情的代码路径"。同一段注释里还有一句更关键的：**必须在确定 `least_valid_read` 之前拿 hold**，否则 `since` 可能从脚底下往前推。

`acquire_read_holds` 本身是"最早可用时刻"的持有：对每个 storage id 调 `storage_collections.acquire_read_holds`，对每个 compute id 调 `compute.acquire_read_hold`，任一集合不存在就 `expect` 崩掉。它是同步函数，不返回 `Result`——因为调用方在更早的阶段已经确认过这些集合存在。

### 第四步：least_valid_read 是 join 出来的，不是读出来的

```rust
let least_valid_read = read_holds.least_valid_read();
let mut dataflow_as_of = least_valid_read.clone();
let mut storage_as_of = least_valid_read.clone();
```

两个 `clone` 说明无 `REFRESH` 时两条前沿是**同一个值**，不是"恰好相等"。这一点值得记住：无刷新视图的两个 as_of 不需要任何后续修正，`storage_as_of` 就是 `least_valid_read`，`dataflow_as_of` 也是，`until` 是空前沿。

`least_valid_read` 是各 hold 的 `since` 的 join。对单元素前沿来说 join 就是取较大者，所以它的含义是"所有输入都还能读到的、最晚的那个时刻"，也就是**最紧的可读下界**。读锁的作用是把每个集合的 `since` 钉在拿到锁的那一刻；只要锁还活着，这个值就不会往前走。

### 第五步：greatest_available_read 是写前沿退一步

后面 `dataflow_as_of` 的修正要用到 `greatest_available_read`，它的定义只有几行：

```rust
fn greatest_available_read(&self, id_bundle: &CollectionIdBundle) -> Antichain<Timestamp> {
    let mut frontier = Antichain::new();
    for t in self.least_valid_write(id_bundle) {
        frontier.insert(t.step_back().unwrap_or(t));
    }
    frontier
}
```

`least_valid_write` 把所有输入的写前沿摊平成一个前沿（storage 的 `collection_upper` 与 compute 的 `compute_write_frontier` 全部 `extend` 进去）。`greatest_available_read` 再对每个元素 `step_back`，退不动的（`{0}`）就原样保留。

这个"退一步"不是保守，是必要的：写前沿是"这个时刻之后的数据还没到"，所以"已经到的最后一个时刻"就是前沿减一。如果直接用写前沿，数据流会从一个保证还没到齐的时刻开始，等于自我承诺了一个空转的起点。

注意 `unwrap_or(t)` 这个兜底：`step_back` 在 `{0}` 上返回 `None`，此时取 `t` 本身。也就是说 `{0}` 的写前沿会给出 `{0}` 的读时刻，而不是空前沿。

### 第六步：有 REFRESH 才动 storage_as_of

真正的分叉只有一个 `if let`：

```rust
if let Some(refresh_schedule) = &refresh_schedule {
    if let Some(least_valid_read_ts) = least_valid_read.as_option() {
        if let Some(first_refresh_ts) = refresh_schedule.round_up_timestamp(*least_valid_read_ts) {
            storage_as_of = Antichain::from_elem(first_refresh_ts);
            dataflow_as_of.join_assign(&self.greatest_available_read(&id_bundle).meet(&storage_as_of));
        } else {
            let last_refresh = refresh_schedule.last_refresh().expect(
                "if round_up_timestamp returned None, then there should be a last refresh",
            );
            return Err(AdapterError::MaterializedViewWouldNeverRefresh(last_refresh, *least_valid_read_ts));
        }
    } else {
        soft_panic_or_log!("creating a materialized view with an empty `as_of`");
    }
}
```

三层嵌套各挡一类情况。第一层区分"有刷新表 / 没有"。第二层用 `as_option()` 判"`least_valid_read` 是不是空集"——空集说明某个输入在拿 hold 期间被封口了，此时选什么点都没意义，代码只记一条 `soft_panic_or_log`，两条前沿保持空集，不返回错误。第三层才是真正的选点。

`storage_as_of = Antichain::from_elem(first_refresh_ts)` 是一个**赋值**而不是 `join_assign`。语义上它把存储起点从"现在"推到"首次刷新"，方向是往前（更晚），所以不需要与旧值取上界。这里刻意没有写成 `advance_by`，因为 `advance_by` 在前沿为空或已经更晚时是 no-op，而这里需要的是"精确设为首次刷新"。

`select_timestamps` 的注释对这个赋值给了理由，两条并列：让查询阻塞到第一次刷新（而不是显示空视图）；以及往前推到 `greatest_available_read` 与首次刷新的最小值，因为"首次刷新之前的结果反正不会被看见"。这两条合起来才解释了为什么两个变量一个被赋值、一个被 `join_assign`。

<figure class="wiki-viz" data-viz="st-read-frontier" data-kind="step-machine" data-title="从 least_valid_read 到最终两个前沿：读锁、写前沿、取整、取小各改一次"></figure>

### 第七步：round_up_timestamp 的饱和与 None

`round_up_timestamp` 的返回值只有两种命运，理解它的边界就理解了 `MaterializedViewWouldNeverRefresh` 的全部触发条件：

- 只要 `everies` 非空，它就**一定**返回 `Some`。`RefreshEvery::round_up_timestamp` 内部是 `saturating_add`，溢出就饱和到 `Timestamp::MAX`，不会返回 `None`。所以 `REFRESH EVERY` 永远不会报 "would never refresh"，即使时间戳已经接近上限。
- `everies` 为空时，候选只剩 `ats.iter().filter(|at| *at >= timestamp)`。全都被过滤掉就返回 `None`。这时 `last_refresh()` 一定是 `Some`（因为 `everies` 空），所以那句 `expect` 成立——`round_up_timestamp` 返回 `None` 蕴含 `last_refresh()` 返回 `Some`，这是一个可以被证明的不变量，不是随手写的兜底。

`RefreshEvery::round_up_timestamp` 里还有两个 `assert`：`result >= timestamp` 与 `result - timestamp < interval`。它们把"取整"的两条性质写成了运行期断言：结果不早于输入，且差距小于一个周期。更早的分支里还专门处理了 `timestamp == aligned_to` 的情况，因为另一条分支里的 `x - 1` 会下溢。

### 第八步：dataflow_as_of 为什么取 min 而不是直接跳到首次刷新

`dataflow_as_of.join_assign(&greatest_available_read.meet(&storage_as_of))` 这一行是全函数最绕的地方。拆成两步：

1. `meet(&storage_as_of)`：`storage_as_of` 此时已经是 `{first_refresh}`，所以 `greatest_available_read` 与它取更早者——即 `min(可用最新读时刻, 首次刷新)`。因为首次刷新通常在未来，这一步实际上常常返回 `greatest_available_read` 本身。
2. `join_assign(...)`：把上一步的结果与 `least_valid_read` 取较大者。单元素前沿时 `join` 就是取较大值，所以最终是 `max(least_valid_read, min(greatest_available_read, first_refresh))`。

为什么要这层 `join`？因为 `greatest_available_read` 可能**早于** `least_valid_read`——写前沿退一步算出来的"最后到达的时刻"完全可能落在读锁要求的下界之前（比如输入刚刚被 compact 过）。此时若直接赋给 `dataflow_as_of`，数据流会从一个不可读的时刻起步，装上就报错。`join` 把下界重新抬回 `least_valid_read`。

那为什么不干脆 `dataflow_as_of = min(greatest_available_read, first_refresh)` 一步到位？因为作者把这个表达式写成了"在初值上叠加修正"的形式，初值是 `least_valid_read`，`join_assign` 天然保证不会低于它。用 `max(lvr, ...)` 的写法能表达同一件事，但 `join_assign` 在初值已经是多元素前沿时也成立，而 `max` 不成立。

### 第九步：until 只由 last_refresh 决定

`until` 的两行看起来像在"取最后一次刷新再加一"，实际上中间隔了一层：

```rust
let until_ts = refresh_schedule
    .and_then(|s| s.last_refresh())
    .and_then(|r| r.try_step_forward());
let until = Antichain::from_iter(until_ts);
```

三个 `and_then` 各排除一种情况。没有刷新表 → `None`。`everies` 非空 → `last_refresh()` 返回 `None` → 依然没有 `until`（周期刷新没有终点）。最后一次刷新是 `Timestamp::MAX` → `try_step_forward` 返回 `None` → 也不设 `until`，因为再往后不可能有数据。

注意 `until` 的语义是"数据流到这一刻就关闭"。取 `最后一次刷新 + 1` 而不是"最后一次刷新"，是因为 `until` 是**排他**上界：要让最后一次刷新的结果被看到，上界必须严格晚于它。少加这个 1，最后一次刷新会被切掉。

`RefreshSchedule::last_refresh` 的文档注释里专门留了一段说明：如果 `everies` 非空，饱和取整会把刷新点放在 `Timestamp::MAX`，所以"返回 `Timestamp::MAX` 而不是 `None`"也有道理，但另一些调用方对 `None` 做了别的事，因此不把这个选择硬编码进这个函数。`select_timestamps` 正是那种"对 `None` 做别的事"的调用方——它把 `None` 解释成"不设 `until`"。

### 第十步：查询侧走的是另一条路——约束求解

现在切到第二套代码。`peek_sequencing.rs` 的 `determine_timestamp` 做三件事，顺序固定：

```rust
let (read_holds, upper) = self.acquire_read_holds_and_least_valid_write(id_bundle).await?;
let (det, read_holds) = <Coordinator as TimestampProvider>::determine_timestamp_for_inner(
    session, id_bundle, when, timeline_context, oracle_read_ts, real_time_recency_ts,
    isolation_level, read_holds, upper.clone(),
)?;
```

第一步同时拿到 holds 和写前沿——注意它比建视图路径多拿了一个 `least_valid_write`，因为查询需要知道"什么时候结果算齐"。第二步把八样东西塞进 `determine_timestamp_for_inner`。

`determine_timestamp_for_inner` 先做两道前置检查，再求解。前置检查一：`since.is_empty()` 时报 `CollectionUnreadable { id }`，并且会把所有 `since` 为空的集合都列出来——注释说明空 `since` 出现在"集合在查询被排序期间被并发删除"时，所以错误信息要能指名道姓。前置检查二：`BoundedStaleness` 隔离级别只支持 `EpochMilliseconds` 时间线，其他时间线直接报 `BoundedStalenessTimelineUnsupported`，因为它的新鲜度算法把时间戳当墙钟毫秒用。

然后 `determine_timestamp_via_constraints` 开始叠约束，最后 `TimestampContext::from_timeline_context` 把选出的标量包成上下文，再组装成 `TimestampDetermination`。

### 第十一步：约束的上下界从哪来

约束的来源按加入顺序排：

1. `read_holds.least_valid_read()` 进 `lower`，`Reason::StorageInput` 与 `Reason::ComputeInput` 各一条（分别对应非空的 storage id 与非空的 compute id）。
2. `when.advance_to_timestamp()` 进 `lower`，`Reason::QueryAsOf`；如果 `when.constrains_upper()` 为真，同一时刻也进 `upper`。这就是用户写 `AS OF` 时的约束形态：`AS OF` 是精确点，上下界都钉住。
3. `oracle_read_ts` 按隔离级别决定是否进 `lower`。`StrongSessionSerializable` 与 `BoundedStaleness` 是**例外**——它们把 oracle 当下界会在后面遮蔽自己的语义（一个要用会话本地 oracle，一个要用 `oracle - D` 的锚点），所以显式 `hard_lower_bound = false`。
4. `real_time_recency_ts` 进 `lower`，`Reason::RealTimeRecency`，并且带一个断言：只有 `real_time_recency` 变量为真且隔离级别是 `StrictSerializable` 时才允许传进来。
5. `BoundedStaleness(d)` 再加两条：`anchor - D` 进 `lower`，`largest_not_in_advance_of_upper` 进 `upper`。上界这条是让"不可满足的新鲜度要求"在协调器里立刻失败，而不是去 compute 上阻塞等写前沿推进——注释说后者的失败模式会依赖集群形状。

之后 `constraints.minimize()` 删掉被支配的约束，再按 `Preference` 选点。`Preference::FreshestAvailable` 只在 `when.can_advance_to_upper()` 且隔离级别是 `Serializable` 或 `BoundedStaleness` 或没有时间线时选，其余情况都是 `StalestValid`。选点失败时，`BoundedStaleness` 会先尝试给出带 `gap_ms` 的 `BoundedStalenessExceeded`，其余情况报 `ImpossibleTimestampConstraints` 并附上格式化后的约束列表——那句话就是用户能在错误信息里看到"为什么这个时间戳不可行"的全部依据。

### 第十二步：real_time_recency 是懒的

`determine_real_time_recent_timestamp` 的返回类型是关键：

```rust
pub(crate) async fn determine_real_time_recent_timestamp(
    &self,
    source_ids: impl Iterator<Item = GlobalId>,
    real_time_recency_timeout: Duration,
) -> Result<Option<RtrTimestampFuture>, AdapterError>
```

其中 `RtrTimestampFuture = BoxFuture<'static, Result<Timestamp, StorageError>>`。返回的不是时间戳，是一个**还没跑完的 future**。原因在注释里：RTR 的定义是"所有对象都能被查询、并返回上游系统在查询发起时已可见的全部数据"的最小 `T`，而要给这个值，存储侧得先确认上游已经 ingest 到某个位置，这可能需要等。

三步里只有前两步是同步的：

1. 把 `source_ids` 解析成 item id，解析失败报 `RtrDropFailure(gid)`——注意这里的参数是 `GlobalId` 的字符串形式，因为此时还不知道名字。
2. 从用户对象出发做一遍 `uses()` 的广度优先遍历，收集全部传递依赖，再摊平成 `GlobalId` 集合。注释写了两条理由：RTR 必须基于源（连外部系统的 storage 对象）的重映射数据来定；以及"作弊"一下，非用户对象不可能是 RTR 源，所以过滤掉。**如果过滤后一个用户对象都没有，直接返回 `Ok(None)`**，因为不涉及外部系统就没有 RTR 概念。
3. 把集合和超时交给 `controller.determine_real_time_recent_timestamp`，它转到存储侧并返回那个 future。

`Ok(None)` 与 `Ok(Some(fut))` 的区别是"不需要"与"待定"。调用方 `command_handler.rs` 收到 `Some(fut)` 后会 `task::spawn` 一个小任务去 `await_real_time_recent_timestamp(catalog, fut)`，再把结果通过 channel 发回；收到 `None` 就直接回 `Ok(None)`。这个 spawn 的存在说明 RTR 可能比协调器愿意阻塞的时间长。

`await_real_time_recent_timestamp` 只做一件事：把 `StorageError` 翻译成带名字的 `AdapterError`。`RtrTimeout(id)` 与 `RtrDropFailure(id)` 都会用 `try_get_entry_by_global_id` 把 id 换成条目名，换不到就退回 id 的字符串形式。这个"能换就换"的写法比 `expect` 稳，因为对象可能在这期间被删掉——而 `RtrDropFailure` 这个错误名本身就是在说"对象没了"。

### 第十三步：两个 as_of 落到三个不同的地方

回到建视图路径，`create_materialized_view_finish` 拿到三元组之后做了四件事，每件对应一个落点：

1. `let initial_as_of = storage_as_of.clone();` —— 复制一份给 catalog 条目。
2. 把 `storage_as_of` 写回 `create_sql`：解析 SQL、`stmt.as_of = Some(storage_as_of_ts.into())`、`to_ast_string_stable()` 重新渲染。注释给的顺序理由是"bootstrap 在 `bootstrap_storage_collections` 里用它"。注意这里写的是 `storage_as_of` 而不是 `dataflow_as_of`——bootstrap 只关心存储集合从哪开始，不关心本次数据流从哪预热。
3. 在事务副作用里：`df_desc.set_as_of(dataflow_as_of)`、`df_desc.set_initial_as_of(initial_as_of)`、`df_desc.until = until`。前两个分别写到 `as_of` 与 `initial_storage_as_of` 两个字段——`set_initial_as_of` 的实现就是 `self.initial_storage_as_of = Some(initial_as_of)`。
4. `CollectionDescription::for_other(output_desc, Some(storage_as_of))` 的第二个参数是 `since`。`for_other` 的实现把 `data_source` 设成 `DataSource::Other`、`timeline` 设成 `None`、`primary` 设成 `None`（替换场景才填 `primary`）。

所以 `storage_as_of` 有**三个**落点（SQL 文本、catalog 的 `initial_as_of`、存储集合的 `since`），`dataflow_as_of` 只有**一个**（本次安装的 `DataflowDescription.as_of`）。这个不对称是有意的：前者是对象终身的属性，重启后必须复原；后者只是一次安装的参数，重启时会重新算。

### 第十四步：重装时走的是另一条重算路径

重启后 `bootstrap_storage_collections` 对每个 `MaterializedView` 条目做的是：`CollectionDescription::for_other(desc, mv.initial_as_of.clone())` 重建存储描述，`primary` 链按替换关系串起来；`bootstrap` 主流程那边则从 `try_get_physical_plan` 拿计划，再把 `initial_as_of` 塞进 `df_desc.set_initial_as_of`，`until` 则用 `refresh_schedule.last_refresh().and_then(try_step_forward)` 与已有值 `meet_assign`。

注意这里用的是 `meet_assign` 而不是直接赋值：因为物理计划本身可能已经带了一个 `until`（来自别处的约束），重装时只应该把它收紧、不应该放宽。这条与 `select_timestamps` 里的"直接赋值"形成对照——创建时是从零开始选择，重装时是往已有值上叠加约束。

也正因为重装不走 `select_timestamps`，`greatest_available_read` 那套"预热到可用最新读时刻"的逻辑在重启后不会重演。`dataflow_as_of` 在重装时由 `bootstrap_dataflow_as_ofs` 重新决定：它把每条数据流的物理计划收集起来交给 `as_of_selection::run`，那是一个基于 as-of 上下界双向传播的算法（`apply_upstream_storage_constraints`、`apply_warmup_constraints`、`propagate_bounds_downstream` 等），与创建侧的"读锁 + 取整"完全是两套。

## 一次操作里数据怎么变

拿一条具体语句走完：集群 `c1` 上有表 `orders`，`orders` 有一个索引；执行 `CREATE MATERIALIZED VIEW mv_hourly AS SELECT shop_id, count(*) FROM orders GROUP BY shop_id REFRESH EVERY '1h'`。假设拿到读锁时 `least_valid_read = 1000`，输入写前沿退一步得到的 `greatest_available_read = 2500`，周期取整给出 `first_refresh = 3600000`。

| 步 | 动作 | storage_as_of | dataflow_as_of | until | 谁被改了 |
|---|---|---|---|---|---|
| 0 | 起点（两个变量都初始化为 least_valid_read） | `{1000}` | `{1000}` | 空 | — |
| 1 | `dataflow_import_id_bundle` 摊出 storage id 与 compute id | `{1000}` | `{1000}` | 空 | 无（只是算集合） |
| 2 | 复用 `txn_read_holds` 里的 holds（purification 已拿） | `{1000}` | `{1000}` | 空 | 无 |
| 3 | `least_valid_read()` join 出可读下界 | `{1000}` | `{1000}` | 空 | 无 |
| 4 | `round_up_timestamp(1000)` 得到 3600000 | `{3600000}` | `{1000}` | 空 | 存储起点前移到首次刷新 |
| 5 | `greatest_available_read` = 2500，`meet(&storage_as_of)` = 2500 | `{3600000}` | `{1000}` | 空 | 无（只是算候选） |
| 6 | `join_assign(2500)` | `{3600000}` | `{2500}` | 空 | 计算起点前移到预热边界 |
| 7 | `last_refresh()` 因 `everies` 非空返回 `None` | `{3600000}` | `{2500}` | 空 | `until` 保持空 |
| 8 | `initial_as_of = storage_as_of.clone()` | `{3600000}` | `{2500}` | 空 | 多出一份拷贝 |
| 9 | 重写 `create_sql` 的 `AS OF` 为 3600000 | `{3600000}` | `{2500}` | 空 | 持久化 SQL 文本 |
| 10 | `for_other(output_desc, Some(storage_as_of))` | `{3600000}` | `{2500}` | 空 | 存储集合的 `since` |
| 11 | `df_desc.set_as_of(dataflow_as_of)` / `set_initial_as_of` | `{3600000}` | `{2500}` | 空 | 数据流的 `as_of` 与 `initial_storage_as_of` |

三点值得留意。

**第 4 步和第 6 步方向相反。** `storage_as_of` 一步跳到 3600000，`dataflow_as_of` 只走到 2500。之后两条前沿再也不交汇——第 7 步之后它们就是两个独立的数，直到第 11 步分别落到不同字段。这就是"双 as_of"的字面含义。

**第 6 步的 `join` 在这里没起作用。** 因为 `2500 > 1000`，`max(1000, 2500) = 2500`。它真正起作用的是另一种情况：输入刚被 compact 过，`greatest_available_read` 算出 800，此时 `max(1000, 800) = 1000`，`dataflow_as_of` 停在 `least_valid_read` 上，不会掉到不可读区间。

**第 10 步和第 11 步不在同一层。** 第 10 步改的是存储控制器里的集合描述，第 11 步改的是要交给计算控制器的数据流描述。两者在 catalog 事务的副作用闭包里按固定顺序执行，先 `create_collections` 再 `ship_dataflow`——因为计算侧装数据流时要读存储侧的集合前沿。

### 换一条不带 REFRESH 的语句

把 `REFRESH EVERY '1h'` 去掉，`refresh_schedule` 是 `None`，第 4 到第 7 步全部跳过。三个前沿变成：`storage_as_of = {1000}`、`dataflow_as_of = {1000}`、`until` 空。表里唯一保留的差别是第 9 到第 11 步仍然执行——`create_sql` 里**照样**会写进 `AS OF 1000`，`initial_as_of` 照样是 `{1000}`。

这一点容易看漏：无刷新视图也会被写 `AS OF`。用户写不出来（会被拒），但内部一定写。所以"catalog 里的 `create_sql` 带 `AS OF`"不是带 `REFRESH` 的标志。判断有没有刷新表要看 `refresh_schedule` 字段，不是看 SQL 文本。

### 换成 `REFRESH AT` 且时刻已过期

语句改成 `REFRESH AT '2026-01-01'`，而 `least_valid_read = 1000` 对应的时间点已经晚于 2026-01-01。此时 `round_up_timestamp(1000)` 的候选只剩 `ats` 里那些 `>= 1000` 的元素，而这个 `at` 小于 1000，全被过滤掉，返回 `None`。第 4 步不执行，直接走 `else` 分支：`last_refresh()` 返回 `Some(那个 at)`，然后 `return Err(MaterializedViewWouldNeverRefresh(last_refresh, least_valid_read))`。

失败发生在**第 4 步**，也就是数据流还没安装、catalog 事务还没开。所以这条语句的后果是"什么都没建"，而不是"建了一张永远空的表"。这个区别在排障时很重要：前者查不到对象，后者能查到但永远没数据。

### 换成查询侧的一次 `SELECT`

同一条视图上执行 `SELECT shop_id, count(*) FROM mv_hourly GROUP BY shop_id`，隔离级别默认 `StrictSerializable`。查询侧的表完全换一套：

| 步 | 动作 | 手上多出什么 |
|---|---|---|
| 1 | `acquire_read_holds_and_least_valid_write` | holds 与 `upper` |
| 2 | 判断要不要 oracle：`needs_linearized_read_ts` 为真 | `oracle_read_ts = Some(T_o)` |
| 3 | 判断要不要 RTR：变量开启且严格可串行且会话没有读时间戳 | `real_time_recency_ts = Some(T_rtr)` |
| 4 | 约束求解：`since` 与 `T_o` 与 `T_rtr` 进 `lower` | `Constraints` |
| 5 | `minimize()` 删被支配的约束 | 更短的约束列表 |
| 6 | 按 `StalestValid` 取 `lower` 的最大值 | `chosen_ts` |
| 7 | `respond_immediately()` 比较 `chosen_ts` 与 `upper` | 布尔 |

第 6 步"取 `lower` 的最大值"看起来像"取最旧的时刻"是错的：`StalestValid` 的语义是"在可行区间里选最小的那个"，而可行区间的下界是 `lower` 的最大值。所以 `StalestValid` 选出的就是下界本身——这是"没有新鲜度要求时，尽量不推进时间戳，避免影响别人"的意思。注释里的例子是 `AS OF AT LEAST`。

## 关键取舍

### 取舍一：`storage_as_of` 一步跳到首次刷新，放弃"立即可读"

把存储 `since` 推到第一次刷新，等于主动让建视图之后的查询**阻塞**到那个时刻。如果首次刷新在两小时后，用户就要等两小时才能看到第一行数据——这期间任何 `SELECT` 都挂着。

放弃的是"建完立刻能查"。换来的是"查到的要么是完整结果，要么还在等"，而不是"查到一个空表"。注释直接把理由写成对比：block until the first refresh (rather than to show an empty MV)。这个取舍在"用户分不清空表和空结果"的现实下是划算的，但它确实把延迟从"秒级"推到了"一个刷新周期"。

### 取舍二：`dataflow_as_of` 取 min，放弃"最省算力"

如果只考虑算力，把 `dataflow_as_of` 也推到首次刷新是最省的：首次刷新之前的时间根本不会被看见，那段时间的计算全是白跑。代码没有这么做，注释解释了原因——那样会"阻止第一次刷新前的预热"。

放弃的是"不算无用功"，换来的是"首次刷新不用现算"。真正的账是这样的：预热阶段的计算量是"从 now 建到首次刷新"的增量，如果不预热，这笔账会在首次刷新那一刻集中还要，而那一刻正是用户最期待结果的时候。所以宁可先算，把延迟摊平。

### 取舍三：创建侧不走约束求解器

`select_timestamps` 只有二十来行，而查询侧的 `determine_timestamp_via_constraints` 有上百行。两者本可以合并——都是"给定一组输入，选一个时刻"。代码没有合并。

放弃的是"一套代码两种用途"的整洁。换来的是两件东西：一是创建侧不需要 oracle（物化视图的起点不该被隔离级别影响），二是创建侧的失败模式必须可解释（`MaterializedViewWouldNeverRefresh` 带两个具体时间戳，比 `ImpossibleTimestampConstraints` 带一串约束列表好懂得多）。让查询侧的约束求解器去处理建视图，最直接的后果是用户会看到一条"约束不可满足"的错误，而不是"你要求的所有刷新时刻都已过期"。

### 取舍四：RTR 返回 future 而不是值

`determine_real_time_recent_timestamp` 可以设计成"算好再返回"，那样调用方拿到 `Option<Timestamp>` 就完事。代码选择返回 `Option<BoxFuture<...>>`，并在 `command_handler.rs` 里 spawn 一个小任务去等。

放弃的是接口的简单性。换来的是协调器不被阻塞：RTR 可能要等存储侧确认 ingest 位置，这段时间里协调器要处理别的连接。代价是错误处理多了一层——`StorageError` 要在 await 之后才出现，所以 `await_real_time_recent_timestamp` 必须单独存在，把 `RtrTimeout` / `RtrDropFailure` 翻译成带对象名的 `AdapterError`。

## 边界与常见误解

**误解一：以为 `dataflow_as_of` 和 `storage_as_of` 总是同一个值。** 不带 `REFRESH` 时确实相同，都是 `least_valid_read`，而且是同一份值的两次 `clone`。带 `REFRESH` 时故意分开：`storage_as_of` 被赋值成首次刷新，`dataflow_as_of` 被 `join_assign` 到"可用最新读时刻"与首次刷新里更早的那个。两个变量在同一个 `if let` 里被两条不同的语句改掉，这是全函数唯一的分歧点。

**误解二：以为用户可以写 `CREATE MATERIALIZED VIEW ... AS OF`。** 不能。`command_handler.rs` 里对 `cmvs.as_of.is_some()` 直接返回 `AdapterError::Unsupported("CREATE MATERIALIZED VIEW ... AS OF statements")`，注释写明这个语法"disallowed for users and is only used for storing initial frontiers in the catalog"。所以 catalog 里看到的 `AS OF` 全部是 `Finish` 阶段写进去的，用户从来没写过。

**误解三：以为 `select_timestamps` 会去读时间戳 oracle。** 不会。它全程不碰 oracle、不看隔离级别、不看 `QueryWhen`。它拿到的 `least_valid_read` 是读锁的 `since` 的 join，是一个纯集合侧的数值。oracle 是在查询侧的 `determine_timestamp` 里才出现的，通过 `needs_linearized_read_ts` 判断要不要取。

**误解四：以为 `round_up_timestamp` 返回 `None` 表示"没有配 `REFRESH`"。** 反了。没有 `REFRESH` 时这个函数根本不会被调用（外层 `if let Some(refresh_schedule)` 已经挡掉）。返回 `None` 只意味着一件事：`everies` 为空，且 `ats` 里所有元素都早于传入的时刻。只要 `everies` 非空就一定返回 `Some`，因为周期取整是饱和的。

**误解五：以为 `until` 取的是 `ats` 的最大值加一。** 只有在 `everies` 为空时才等价。`until` 走的是 `last_refresh()`，而它在 `everies` 非空时恒返回 `None`。所以同时写 `REFRESH EVERY` 和 `REFRESH AT` 的视图**没有** `until`——周期刷新没有终点，`AT` 那些点只是额外插入的刷新时刻。

**误解六：以为 `id_bundle` 与 `read_holds` 不匹配会返回错误。** 它是 `assert!`，直接 panic。注释写的是"we must have read holds for all involved collections"，语气是不变量而不是可恢复条件。方向也只有一个：`id_bundle.difference(&read_holds.id_bundle())` 必须为空，即"计划要的输入都得有 hold"；反过来不要求，因为 purification 按 `sufficient_collections` 拿的 hold 通常更大。

**误解七：以为 RTR 是一个立刻能拿到的时间戳。** 它先返回 `Option<BoxFuture<...>>`，然后才被 `await`。而且"不需要 RTR"与"RTR 待定"是两种不同的返回：`Ok(None)` 表示过滤掉非用户对象后一个源都不剩，`Ok(Some(fut))` 表示要去存储侧问。`Ok(None)` 这条路径连 controller 都不碰。

**误解八：以为 `least_valid_read` 在没有 hold 时是空前沿。** 不是。它从 `Antichain::from_elem(Timestamp::minimum())` 起头逐个 join，所以没有 hold 时返回 `{0}`。空前沿只可能来自某个 hold 的 `since` 本身为空——那意味着集合在持有期间被删掉了，`determine_timestamp_for_inner` 会把它翻译成 `CollectionUnreadable` 并把所有 `since` 为空的集合列出来。

**误解九：以为重装物化视图会重新跑一遍 `select_timestamps`。** 不会。bootstrap 走 `bootstrap_storage_collections` 与 `bootstrap_dataflow_as_ofs`，读的是 catalog 里持久化的 `initial_as_of` 与 `create_sql` 里的 `AS OF`，`until` 用 `meet_assign` 与已有值取交。`greatest_available_read` 那套预热逻辑在重装时不会重演，`dataflow_as_of` 由 `as_of_selection::run` 用上下界双向传播重新算。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `select_timestamps` | 三元组的全部选择逻辑：赋值 `storage_as_of`、`join_assign` `dataflow_as_of`、算 `until` |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `create_materialized_view_finish` | 调用点：算 bundle、找 holds、写 SQL、开事务、下发 |
| `src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` | `initial_as_of` | `storage_as_of` 的拷贝，同时进 catalog 与 `df_desc` |
| `src/adapter/src/coord/read_policy.rs` | `ReadHolds` | 两张 hold 表，`least_valid_read` 的输入 |
| `src/adapter/src/coord/read_policy.rs` | `least_valid_read` | 从 `Timestamp::minimum()` 起逐个 join 出可读下界 |
| `src/adapter/src/coord/read_policy.rs` | `acquire_read_holds` | 现拿 hold 的同步入口，集合不存在就崩 |
| `src/adapter/src/coord/timestamp_selection.rs` | `greatest_available_read` | 写前沿逐个 `step_back`，退不动就取原值 |
| `src/adapter/src/coord/timestamp_selection.rs` | `least_valid_write` | 把 storage 与 compute 的写前沿摊平成一个前沿 |
| `src/adapter/src/coord/timestamp_selection.rs` | `determine_timestamp_for_inner` | 查询侧：前置检查 + 求解 + 组装 `TimestampDetermination` |
| `src/adapter/src/coord/timestamp_selection.rs` | `determine_timestamp_via_constraints` | 五种 `Reason` 的约束叠加与 `minimize` |
| `src/adapter/src/coord/timestamp_selection.rs` | `TimestampDetermination` | 八个字段：选点、前沿快照、三个来源证据、约束 |
| `src/adapter/src/peek_sequencing.rs` | `determine_timestamp` | 查询侧入口：拿 holds 与 `upper`、取 oracle、要 RTR |
| `src/adapter/src/coord/sequencer/inner.rs` | `determine_real_time_recent_timestamp` | 解析源、BFS 依赖、返回 `Option<RtrTimestampFuture>` |
| `src/adapter/src/coord/sequencer/inner.rs` | `await_real_time_recent_timestamp` | 把 `StorageError` 翻成带对象名的 `AdapterError` |
| `src/adapter/src/coord/sequencer/inner.rs` | `RtrTimestampFuture` | `BoxFuture<'static, Result<Timestamp, StorageError>>` |
| `src/repr/src/refresh_schedule.rs` | `round_up_timestamp` | 饱和取整；`everies` 非空必 `Some`，`ats` 全过期才 `None` |
| `src/repr/src/refresh_schedule.rs` | `last_refresh` | `everies` 非空恒 `None`，决定 `until` 的有无 |
| `src/adapter/src/optimize/dataflows.rs` | `dataflow_import_id_bundle` | 把物理计划摊成 `CollectionIdBundle` |
| `src/adapter/src/coord.rs` | `bootstrap_storage_collections` | 重装路径：用 `initial_as_of` 重建存储描述 |
| `src/adapter/src/coord.rs` | `bootstrap_dataflow_as_ofs` | 重装路径：用 `as_of_selection::run` 重算每条数据流的 as_of |

## 参考

- [Materialize 官方仓库](https://github.com/MaterializeInc/materialize)：本文所有符号的出处，`src/adapter/src/coord/sequencer/inner/create_materialized_view.rs` 里的 `select_timestamps` 是主战场。
- [CREATE MATERIALIZED VIEW 的 REFRESH 选项](https://materialize.com/docs/sql/create-materialized-view/)：`REFRESH EVERY`、`REFRESH AT`、`REFRESH ON COMMIT` 的官方语义，与第七、九步的取整规则对得上。
- [事务隔离级别](https://materialize.com/docs/sql/set-transaction/)：隔离级别与读时间戳的关系，帮助理解为什么查询侧的 `determine_timestamp` 要拿 oracle 而建视图侧不用。
- [Materialize 架构总览](https://materialize.com/docs/get-started/key-concepts/)：adapter / storage / compute 的分工，解释 `storage_as_of` 与 `dataflow_as_of` 为什么落在两个不同的控制器里。

## 与主核 / AI 的关系

主核的 DDL 路径目前是"校验 + 直接写元数据"，没有"一次操作选两个时间戳"的需求，也没有隔离级别与时间戳 oracle。对照这一页，四条工程启示：

1. **同一个概念的两个用途要显式拆成两个名字。** 这里如果只有一个 `as_of`，那么"让查询等到第一次刷新"和"让计算提前预热"必然有一个要妥协。拆成 `storage_as_of` 与 `dataflow_as_of` 之后，取舍变成了两个独立的决定，可以分别解释、分别持久化。给 agent 设计状态时同理：一个字段承担两种语义，后面一定会在某个分支上打架。
2. **失败要发生在副作用之前，并且带足证据。** `MaterializedViewWouldNeverRefresh(last_refresh, least_valid_read)` 带两个时间戳，用户能直接看出"我要的刷新点比你最早能读的点还早"。这比"约束不可满足"有用得多。设计错误类型时，"带两个能让用户自己比大小的数"往往是最高性价比的可解释性。
3. **懒返回要连错误翻译一起设计。** RTR 返回 future，于是错误只能在 await 之后出现，所以必须有一个 `await_real_time_recent_timestamp` 专门做 `StorageError` 到 `AdapterError` 的翻译，并且用"能换名字就换、换不到退回 id"的写法容忍对象已被删。把异步接口的错误路径当独立设计项，而不是当附赠品。
4. **用断言表达不变量，用错误表达用户可解的问题。** `id_bundle` 与 hold 不匹配是 `assert!`（程序错误），`REFRESH AT` 过期是 `Err`（用户可解）。这条分界线在 `select_timestamps` 里划得很清楚：一个 panic 一个返回，混用任何一种都会让排障方向跑偏。
