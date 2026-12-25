---
project: lancedb
feature: view-refresh-atomic-replace
title: "物化视图的全量刷新：先钉住源版本、再整表换片段，最后靠版本号 +1 认出并发提交"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/materialized_view/refresh.rs
    symbols: [RefreshMode, RefreshMaterializedViewResult, refresh_lock, execute_refresh, replace_materialized_view_fragments, replace_fragments, REFRESH_TOKEN_ID, refresh_conflict_filter, ensure_no_mem_wal, open_source, compute_stream, to_view_batch, UnnestPlan]
---

# 物化视图的全量刷新：先钉住源版本、再整表换片段，最后靠版本号 +1 认出并发提交

## 先讲个场景

物化视图把一条查询结果物化成一张真实的表。源表在变，视图就要重算。全量重算最容易出的问题不是算得慢，而是「算的这一刻源表已经变了」：查询在 `v3` 上开始，提交时源表已经是 `v4`，写进视图的数据却标着「反映 `v3`」。更糟的是两个人同时刷新，后提交的那次会把先提交那次的结果整体覆盖，却谁也察觉不到。

LanceDB 的本地刷新把这件事拆成三段：先用一个可选的 `pinned` 版本决定读哪一份源表，把结果算成一条流；再用 Lance 的「未提交写入」把这批行暂存成新片段；最后提交一个 `Update` 事务，把旧片段全部标为移除、新片段全部加入，并核对提交后的版本号是否恰好是读到的版本 +1。版本对不上就报「并发提交抢进了这次刷新」。

三段之外还有一道前置：视图与源表都必须不带内存 WAL，否则连算都不开始。

## 一句话职责

`execute_refresh` 负责整个本地刷新：校验实验性开关、要求可写、按视图 URI 取一把进程内互斥锁、重新加载视图、检查视图与源表都不带内存 WAL、读出存储的查询定义、按 `pinned` 打开源版本、对照计划出的字段与视图实际 schema，然后算流、换片段、更新句柄。`replace_materialized_view_fragments` 是它和远端 SQL 刷新作业共享的部分：不做定义校验，只锁、重新加载、确认是物化视图，再换片段。

## 机制是什么

### 锁按 URI 取，不在表句柄上

`refresh_lock(uri)` 维护一张全局 `HashMap<String, Arc<Mutex<()>>>`，用 `OnceLock` 初始化，按视图的 dataset URI 取同一个异步互斥锁。因此同一路径上的两个并发刷新会被串行化，即使它们各自持有不同的 `Table` 句柄。注释没有解释为什么不用表级锁，但从实现看：刷新路径会 `reload` 视图并重新读定义，锁绑定在「这份数据在哪」而不是「谁打开了它」，更符合「同一目录不能被两次刷新交错」的意图。

锁内第一件事是 `native.dataset.reload().await?`。这意味着刷新看到的是最新提交的视图定义，而不是句柄创建时的那份；随后 `ensure_no_mem_wal` 对视图与源表各查一次，只要 `list_mem_wal_latest_shard_ids()` 非空或 `mem_wal_index_details()` 有值就拒绝——理由是普通 dataset 扫描看不到未压缩的 RTE 层。

<figure class="wiki-viz" data-viz="lancedb-f99-view-refresh-flow" data-kind="flow-chart" data-title="六段推进：锁、重载、校验定义与 schema、算流、换片段、核版本"></figure>

### 钉版本是可选的，但记录必须有

`pinned: Option<u64>` 决定是否 `source.checkout_version(version)`；不给就用源表当前版本。无论哪种，`source_version` 都会从 `source.version().version` 读出并写进结果，因此返回的 `RefreshMaterializedViewResult` 总能说明「这次刷新反映的是哪一版源表」。结果里其余三个字段都写成 `Option` 并注明「远端 SQL 刷新暂不提供」，`version` 则是必填的视图版本——本地刷新的核心指标就是它。

## 数据结构长什么样

### 结果对象把「能证明的」与「可能缺失的」分开

| 字段 | 类型 | 本页关注的区别 |
|---|---|---|
| `mode` | `Option<RefreshMode>` | 只有 `Rebuild` 一个取值，"从零重算"。 || `rows_written` | `Option<u64>` | 由流里累积的 `AtomicU64` 读出，可能缺。 |
| `source_version` | `Option<u64>` | 反映的源表版本；本地路径总能填。 |
| `version` | `u64` | 提交后的视图版本，是并发检查的依据。 |

`RefreshMode` 是只有一个变体的枚举并标了 `serde(rename_all = "snake_case")`。单变体枚举在这里不是冗余：它把「本次是增量还是全量」这个问题在类型层面定死为「只有全量」，避免以后加增量时改变已有字段的含义。真正让调用方能判断的仍是 `source_version` 与 `version` 的组合。

四个字段里三个是 `Option`、一个是必填，这个形状本身就是信息：`version` 必有，因为任何能返回的刷新都已提交；其余三项取决于后端有没有能力报告。

`refresh_conflict_filter` 里的 `REFRESH_TOKEN_ID = u64::MAX` 是一个哨兵键：用视图第一列的 field id 建一个只含这一个值的 `KeyExistenceFilter`，作为 `inserted_rows_filter` 交给提交。它不参与筛选业务行，而是让这次 `Update` 带上「我插入了哪些行」的描述。

`ensure_no_mem_wal` 的两条判据都不看片段内容，只看 WAL 的登记状态：`list_mem_wal_latest_shard_ids()` 返回非空说明还有未压缩的分片，`mem_wal_index_details()` 返回 `Some` 说明这份 dataset 带 RTE 索引细节。任一成立就报 `NotSupported`，错误消息里带上角色（`materialized view` 或 `source table`）与表名，于是失败时能立刻区分是视图本身还是它的源带了内存 WAL。

### 展开列与投影在 refresh 里各有一套物理表达式

`UnnestPlan` 是「视图定义带展开列」时的中间结构：五个字段分别记录展开列名、需要从源表读的原始列、读 schema、投影的物理表达式与过滤的物理表达式。`new` 先收集 `inputs` 的根列名并加上展开列，去重排序后按 `flattened_schema` 找字段——找不到就报「视图读的源列缺失」。随后用 `Planner` 在只有这几列的窄 schema 上解析投影 SQL 与过滤 SQL，各自走 `parse_expr`、`optimize_expr`、`create_physical_expr` 三步，任何一步失败都带上「视图列名」或「视图过滤」前缀。

`apply` 逐批执行：先 `unnest_batch` 把一列列表展开成多行，再按读 schema 重建批次，然后按需过滤（`keep` 必须是布尔数组，否则报「视图过滤没有求值成布尔」），最后用投影表达式逐列算出输出。`unnest_batch` 自己构造两组索引：`repeat` 把非空行的行号按每个列表的长度重复，`ranges` 收集每个非空行对应的元素下标，再用 `take` 分别取出其余列与被展开的元素；展开列在输出 schema 里变成它的元素类型且强制可空。

## 怎么实现的

### 提交是一次 Update 而不是先删后写

`replace_fragments` 的流程是三步写操作：先记下 `read_version` 与现有全部 `fragment.id()`，再 `InsertBuilder` 以 `Append` 模式 `execute_uncommitted_stream(stream)` 把新行写进未提交的新片段；然后构造 `Operation::Update { removed_fragment_ids, new_fragments, .. }` 提交，其中 `updated_fragments`、`fields_modified`、`compacted_sstables` 等字段全为空。于是「整表替换」在事务层面是一条记录：旧片段集合被移除，新片段集合被加入，中间没有「表为空」的窗口。

提交后立刻比对 `committed.version().version == read_version + 1`，不等就返回「a concurrent commit raced this refresh」并带上两个版本号。这条检查是刷新能自称「原子」的最后一环：即使 `Update` 本身在事务层成功，若版本跳了两格，说明有别的事务插在中间，本次结果不能当作对 `read_version` 的有效替换。

<figure class="wiki-viz" data-viz="lancedb-f99-view-refresh-commit" data-kind="state-diff" data-title="读版本、未提交新片段、Update 事务与提交后版本核对"></figure>

### 算流时先对 schema，再决定走分组还是普通扫描

在算之前有一段 schema 校验。`super::plan(source_schema, &definition)` 会把存储的查询在新源表上重规划，规划失败分两种错误文案：视图列对不上源表（可能源列被删或被改名）、整条查询对不上源表。随后对视图的物理 schema 检查三件事：声明过的计算列必须能被规划、计算列不得声明为非空（否则无法用 NULL 占位）、以及「计划出的字段」与「存储的非计算列字段」逐一相等——名字、类型、可空性都要对上，任一不符就报「存储定义不再产出这张视图的 schema，请重建视图」。

算流本身在 `compute_stream` 里分叉：分组视图交给 `grouped::stream`；否则普通扫描，`filter` 只在没有 `unnest` 时套上，`projections` 通过 `project_with_transform` 应用。`limit == Some(0)` 时直接返回空流而不去扫表；其他 `limit` 转成 `i64` 并在溢出时报错。最后一层 `map` 对每个批次先应用 unnest 计划、再 `to_view_batch` 补齐计算列为 NULL、并累加 `rows_written`。

## 一次操作里数据怎么变

设视图 `V` 定义在源表 `S` 上，当前视图版本 `7`，源表版本 `12`，调用方不给 `pinned`。刷新开始：拿到 `V` 的 URI 对应的锁，`reload` 后视图仍是版本 `7`，定义读出来是 `Query` 变体；`S` 与 `V` 都没有内存 WAL；`open_source` 打开 `S`，`source_version` 记为 `12`；`plan` 在 `S` 的 `12` 版 schema 上重规划成功，字段与 `V` 的物理 schema 对上。

接着算流并暂存：`InsertBuilder` 写出新片段，但此时视图版本仍是 `7`。这一阶段的关键在于「写入未提交」：新片段已经落盘，可视图的提交点没有任何变化，任何读取者看到的仍是版本 `7` 的旧片段集合。`refresh_conflict_filter` 用第一列 field id 与哨兵值构造过滤器；`CommitBuilder` 提交 `Update`，`removed_fragment_ids` 是 `V` 在版本 `7` 的全部片段。提交成功后版本应为 `8`，检查通过，句柄 `native.dataset.update(committed)` 换到新版本，返回 `mode=Rebuild`、`rows_written=实际行数`、`source_version=12`、`version=8`。

若在提交前后有另一个进程提交了别的操作，`committed.version()` 会是 `9` 而不是 `8`，函数报「并发提交抢进了刷新」，并且**不更新句柄**——它把 `Dataset` 交回去了但没写进 `native.dataset`。调用方拿到的是一次失败，视图保持对方提交后的状态。

若源表在算流期间被改名或删列，`plan` 阶段就会失败，此时尚未写出任何片段，视图与源表都没有被修改。

第四个场景是带展开列的视图：设 `items` 是源表里的一列列表，视图定义让 `items` 按元素展开。`UnnestPlan::new` 先把这个列表列与其余根列收集成读 schema，再用 `Planner` 解析投影与过滤；`apply` 对每批先展开成多行（行号按元素个数重复，元素按下标区间取出），再重建批次、过滤、算投影。展开列在输出 schema 里变成元素类型并且可空，这与 `to_view_batch` 给计算列填 NULL 的处理是同一种「输出形状可以先于数据确定」的思路。

若 `limit` 设为 0，`compute_stream` 直接返回一个空流而不扫表；此时 `rows_written` 停在 0，提交仍然发生（新片段集合为空，旧片段被移除），于是视图变成一张有 schema 但零行的表。这条路径与「算出来零行」在结果上一致，但在计算开销上不同。

## 关键取舍

- **用 Update 事务而不是先删后写。** 一次事务里同时给出「移除哪些片段」与「加入哪些片段」，读到中间态的读者不会看到空表；代价是必须自己算出全部旧片段 id，`removed_fragment_ids` 与真实旧集合不一致时事务语义就不再是「整表替换」。
- **版本 +1 作为并发判据。** 提交后核对版本号是最省的乐观检查，不需要额外令牌；代价是它只能发现「有人插进了一次提交」，无法区分是谁、也无法自动重试，失败后要由调用方重新刷新。
- **拒绝内存 WAL，而不是尝试读穿。** `ensure_no_mem_wal` 直接拒绝带未压缩 RTE 层的视图或源表；代价是这类表在切换到刷新路径前必须先压实，好处是刷新结果的可见性边界没有含糊地带。
- **锁按 URI 而非句柄。** 同一路径的并发刷新会被串行，跨路径则各自独立；代价是锁表是进程内的，跨进程仍要靠 Lance 的事务层兜底。

## 边界与常见误解

- **`pinned` 只固定源版本，不固定视图版本。** 传入旧版本会读旧数据，但提交仍以当前视图版本为基准，所以「刷新到历史快照」与「视图回到历史状态」是两件事。
- **失败不自动回滚到旧结果。** 版本检查失败时函数返回错误且不更新句柄，但已经提交的 `Update` 属于对方那次提交；本次算出的片段没有被提交，成为孤儿由后续清理处理，而不是「刷新回滚了」。
- **远端 SQL 刷新与本地刷新共用换片段逻辑，但结果字段不同。** `replace_materialized_view_fragments` 返回的只有版本号，`mode`、`rows_written`、`source_version` 对它都是 `None`；把本地结果结构原样套到远端会误以为这些指标「等于零」。
- **`limit = 0` 的刷新也会提交。** 空流路径不会扫表，但仍会走一次 `Update`，把旧片段全部移除；视图因此变成零行表。把它当作「什么都没发生」会误判视图版本没有前进。
- **锁是进程内的。** `refresh_lock` 的表只在本进程可见，跨进程并发只能由 Lance 的事务层与版本检查兜底；把进程内锁当成全局互斥会高估刷新的串行程度。

## 源码落点

- [刷新结果与进程内锁](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L37-L71)：`RefreshMode` 单变体、`RefreshMaterializedViewResult` 四个字段与 `refresh_lock` 的 URI 键。
- [本地的六段推进](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L73-L193)：可写校验、重载、定义读取、`pinned` 检出版本、schema 三重比对与提交。
- [共享的换片段入口](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L195-L218)：`replace_materialized_view_fragments` 的锁与「是不是物化视图」检查。
- [Update 事务与版本核对](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L220-L272)：`read_version`、`removed_fragment_ids`、未提交流与 `read_version + 1` 断言。
- [哨兵过滤器与内存 WAL 拒绝](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L274-L327)：`REFRESH_TOKEN_ID`、`refresh_conflict_filter` 与 `ensure_no_mem_wal` 的两处判据。
- [算流与输出批次](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/materialized_view/refresh.rs#L329-L400)：分组分叉、`unnest`、`limit` 处理与 `to_view_batch` 的计算列占位。

## 参考

- [LanceDB 源码：materialized_view/refresh.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/refresh.rs)：本页依据的源码位置；未在本机构建 LanceDB，未运行其 Rust 测试。
- [Lance 格式的事务与片段](https://lancedb.github.io/lance/format/overview.html)：`Operation::Update`、片段与版本号的语义来源；本页只用源码中的调用方式核对，不引用未验证的存储性能结论。

## 与主核 / AI 的关系

把「查询结果物化成表」当成检索或特征预计算的缓存时，刷新是否原子决定了缓存能否被无条件信任：版本 +1 检查失败意味着视图反映的不是你以为的那份源数据。`source_version` 是唯一能说明「这份物化结果有多新」的字段，缺少它的路径（例如远端 SQL 刷新）就无法回答这个问题。对依赖物化结果的模型流程而言，宁可把一次刷新失败当作缓存未更新，也不应按计划继续用旧结果。
