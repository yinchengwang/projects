---
project: lancedb
feature: add-write-modes
title: add 写入与写入模式：追加、覆盖与含 NaN 向量的处置
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/add_data.rs
    symbols: [AddDataBuilder, AddDataMode, NaNVectorBehavior, AddResult, PreprocessingOutput, into_plan, execute, validate_schema, validate_fields]
  - path: rust/lancedb/src/table.rs
    symbols: [add, ensure_mutable, estimate_write_partitions, InsertExec]
  - path: python/python/lancedb/table.py
    symbols: [add, _handle_bad_vector_column, _fill_bad_vector_values, has_nan_values, sanitize_create_table]
---

# add 写入与写入模式：追加、覆盖与含 NaN 向量的处置

## 先讲个场景

一个 embedding 管道每十分钟把新算出的向量批次写进表里。绝大多数时候它是追加：新批次作为新行进入表，历史行原样保留，下游消费者按版本增量同步。但重建索引或重跑全量任务时，管道要先清空旧数据再写入——这时候要用覆盖模式，希望表里只剩这一批数据。两种模式走的是同一份 `add` 接口，只是 `mode` 参数不同，可它们对旧数据、schema 校验与行标识设置的处置完全不同。

写批次里还常常混着坏向量：模型输出偶尔带 NaN，维度因为截断对不齐，或者元素里有 null。默认策略是拒绝——整批报错，让上游修正数据。但有些场景希望「先写进去再说」：保留含 NaN 的行，允许它们存在表里，只是这些向量不进索引、检索时搜不到。LanceDB 把这些选择拆成互不合并的旋钮：`mode` 管追加还是覆盖，`on_nan_vectors` 管拒绝还是保留，`write_parallelism` 管写的时候开几路并行。三者各管一件事，不能合成一个开关。

这一页要把三件事讲透：第一，覆盖模式**为什么会在写前重置表**并因此丢掉旧的行标识设置；第二，含 NaN 向量在 Rust 侧 `NaNVectorBehavior::Keep` 下为什么是「能写进去却搜不到」而不是数据错误；第三，一次 add 从 builder 配置到并行写入、拿到版本号的完整推进。底层 Lance 的写入内核是 git 依赖不在本仓，分片怎么落盘、索引为什么不收 NaN 向量都不在本页范围，这里只写到构建器、预处理计划与调用交接处。

<figure class="wiki-viz" data-viz="lancedb-add-write-struct" data-kind="struct-layout" data-title="写入请求里模式、NaN 策略与并行度等字段的布局"></figure>

## 一句话职责

`AddDataBuilder` 把一次写入配成互不重叠的几组参数——`mode` 决定追加或覆盖、`on_nan_vectors` 决定拒绝还是保留坏向量、`write_parallelism` 决定并行路数；`execute` 校验参数后交给表的 `add` 实现，后者按模式构造预处理计划、并行写完并返回新版本号。

## 机制是什么

### 模式与 NaN 策略是两个独立维度

`AddDataMode` 只有两个变体：`Append`（默认，新行追加到表）与 `Overwrite`（用新数据覆盖已有表）。`NaNVectorBehavior` 也只有两个变体：`Error`（默认，拒绝任何含 NaN 值或 null 元素的向量，整 null 向量除外）与 `Keep`（允许写入 NaN 与 null 元素，但这些向量不进索引、不可被检索）。两个枚举分属不同关注点：一个决定「旧数据怎么处置」，一个决定「坏向量怎么处置」。把它们合并成一个开关会让「覆盖且保留 NaN」这类组合无法表达。

`write_parallelism` 是第三个维度。它不设时由引擎按首批数据的内存大小与行数估算并行路数，上限是 CPU 核数；设为 `1` 关闭并行写入；设为 `0` 在 `execute` 里直接报 `InvalidInput`（「write_parallelism must be greater than 0」）。它只影响写吞吐与峰值内存，与模式、NaN 策略都无关——这解释了为什么这三者不能合一。

### 覆盖在写参数层被翻译成 Overwrite

`AddDataMode::Overwrite` 是 lancedb 表层的意图；真正交给底层 Lance 的是 `WriteMode::Overwrite`。`into_plan` 里判断覆盖有两个来源：显式 `WriteOptions` 里的 `lance_write_params.mode` 为 `WriteMode::Overwrite`，或者 `self.mode` 为 `AddDataMode::Overwrite`——两者取或。表层的 `NativeTable::add` 构造 `lance_params` 时，若没有显式 write params，就按 `output.mode` 映射：`Append → WriteMode::Append`、`Overwrite → WriteMode::Overwrite`。覆盖因此是一次全新的提交，而不是在旧数据上追加一批。

### 覆盖会跳过 schema 校验与类型转换

`into_plan` 对追加与覆盖走两条路。追加时先 `validate_schema(&self.data.schema(), table_schema)`：输入列必须在表中存在（按名字匹配，允许字段顺序不同），输入里多出的列报错，表里缺的列可以补 null，类型不同留待后续 cast。覆盖时整段校验被跳过，因为**输入 schema 将取代表 schema**；`cast_to_table_schema` 也被跳过——覆盖直接用输入自己的 schema。这带来一个后果：覆盖会丢掉旧的 schema 与列上携带的设置，包括稳定行标识这类写参数层的属性。

### NaN 策略在预处理计划里落地

`into_plan` 在计划末尾按 `on_nan_vectors` 分流：`NaNVectorBehavior::Error` 时在计划上叠加 `reject_nan_vectors(plan)`，写前就把含 NaN/null 元素的向量投影出来并拒绝；`NaNVectorBehavior::Keep` 时原样返回计划，坏向量随批次写入表。Rust 侧文档明确：Keep 模式下这些向量「will not be indexed and will not be searchable」——数据进了表，但检索索引不收它，于是出现「能写进去却搜不到」。这是设计而非缺陷：保留是为了让行数据不丢，不索引是为了避免 NaN 污染向量索引的度量计算。

### Python 侧还有更细的坏向量策略

Python 的 `Table.add` 暴露 `on_bad_vectors` 四档：`error`（拒绝）、`drop`（丢掉坏行）、`fill`（用 `fill_value` 填充）、`null`（把坏向量替换为 null），默认 `error`。`_handle_bad_vector_column` 先算 `has_nan` 与 `has_wrong_dim`，两者取或得到 `has_bad_vectors`，再按策略处理：`error` 抛 `ValueError`（维度不符与含 NaN/null 各给不同提示），`drop` 用 `data.filter` 过滤坏行，`null` 用 `pc.if_else` 置 null，`fill` 调 `_fill_bad_vector_values` 按维度切片并填充。`_fill_bad_vector_values` 对变长向量做截断或补 null，再统一填充 NaN 与 null 元素，最后重建成 `FixedSizeListArray`。这一层是 Python 客户端的预处理，与 Rust `NaNVectorBehavior` 的两档不是同一层——四档在写入前处理数据，两档决定写后是否进索引。

<figure class="wiki-viz" data-viz="lancedb-add-write-matrix" data-kind="matrix-grid" data-title="NaN策略与写入结果的对应矩阵"></figure>

## 数据结构长什么样

### AddDataBuilder 的九个字段

`AddDataBuilder` 是 `Table::add` 的配置载体，字段有九个：`parent: Arc<dyn BaseTable>`（目标表）、`data: Box<dyn Scannable>`（可扫描输入）、`mode: AddDataMode`、`write_options: WriteOptions`、`on_nan_vectors: NaNVectorBehavior`、`embedding_registry: Option<Arc<dyn EmbeddingRegistry>>`、`progress_callback`、`write_parallelism: Option<usize>`、`allow_external_blob_outside_bases: bool`、`retries: Option<u8>`。九个字段各管一件事：数据、模式、写参数、NaN 策略、嵌入计算、进度、并行度、blob 策略、远端重试。`new` 把默认值定成 Append + Error + 无并行度提示 + 不允许外部 blob + 无重试覆盖。

###  builder 方法与其约束

`retries(u8)` 覆盖远端重试预算，`0` 关闭重试（含分段上传），模糊提交不重放，嵌入式表忽略；`mode` 设置追加或覆盖；`write_options` 传入底层写参数；`on_nan_vectors` 设置 NaN 策略；`progress` 注册每批一次加完成时一次的回调；`write_parallelism` 设置并行路数；`allow_external_blob_outside_bases` 允许 blob URI 指向注册基地之外（仅 Embedded）。`execute` 只做一件事：校验 `write_parallelism != 0`，然后 `self.parent.clone().add(self).await`——所有真正的写逻辑都在表的 `add` 实现里。

### PreprocessingOutput：预处理计划与元数据

`into_plan` 返回 `PreprocessingOutput`，把执行计划与若干判断一起交给写入层：`plan: Arc<dyn ExecutionPlan>`（已加嵌入、cast 与 NaN 拒绝算子）、`overwrite: bool`（是否覆盖，供远端写入路径判断）、`rescannable: bool`（输入能否重扫，供重试决策）、`write_options`、`mode`、`tracker`（进度跟踪）、`allow_external_blob_outside_bases`、`retries`。把「输入是否可重扫」放在这里很关键：远端重试只能重放可重扫的输入，模糊提交永不重放。

### AddResult 的版本语义

`AddResult` 只有一个字段 `version: u64`，表示这次写关联的提交版本。注释特别说：版本 `0` 表示兼容不返回提交版本的旧服务端。写入完成后，native 表从 `ds_wrapper.get().await?.manifest().version` 读回版本号——它读的是写完之后包装器里数据集的最新 manifest，而不是预估。这个版本号让调用方能把一次写与后续增量同步的起点对应起来。

### 输入 schema 校验的四条规则

`validate_schema` 转 `validate_fields`，规则有四条：输入字段可以按任意顺序（按名字匹配，不按位置）；输入里多出表里没有的列报错；输入缺表里的列可以接受（后续补 null）；类型不完全相同也接受（后续 cast 尝试转换）；可空性不同也接受（cast 时放宽）。此外重复的字段名会在 `validate_fields` 的 HashSet 检查里报错「field is specified more than once」——每个 struct 内字段名必须唯一。覆盖模式跳过这套校验——因为输入 schema 就是新表 schema。

### 写参数与进度跟踪如何共存

`WriteOptions` 里的 `lance_write_params` 与 builder 自己的 `mode` 在 `into_plan` 里取或：只要任一处声明覆盖，就走覆盖路径。这给调用方两种入口——简单的 `.mode(AddDataMode::Overwrite)`，或更细粒度的 `.write_options(WriteOptions { lance_write_params: WriteParams { mode: WriteMode::Overwrite, .. } })`。`progress_callback` 被包进 `Arc<Mutex<_>>` 后交给 `WriteProgressTracker`，它知道输入总行数，每批写一次回调，完成时再补一次带 `done=true` 的回调；并行路数确定后 `set_total_tasks` 告诉它共有几个任务。`FinishOnDrop` 包在写任务外，保证即使中途出错，完成回调也会被触发——调用方不会等到永远不来的结束信号。

<figure class="wiki-viz" data-viz="lancedb-add-write-flow" data-kind="flow-chart" data-title="追加与覆盖在写入前的分叉判定"></figure>

## 怎么实现的

### 第一步：表层 add 构造 builder

`Table::add(data)` 把输入包装成 `AddDataBuilder`，带上 embedding registry，返回 builder 供链式配置。builder 的九个字段在 `new` 里取默认值，调用方通过方法逐个覆盖。这个形态让「写一批数据」与「怎么配置这次写」分离：必填的只有数据，其余都有合理默认。

### 第二步：execute 校验并行度并转交

`AddDataBuilder::execute` 先检查 `write_parallelism` 是否为 0——这是唯一在 builder 层做的校验，错误消息明确。通过后 `self.parent.clone().add(self).await` 把整个 builder 转交给表的 `add` 实现。

### 第三步：写入前置守卫

`NativeTable::add` 先 `table_definition()` 拿表定义，再 `ensure_mutable()`——若句柄签出在历史版本，所有写在这里被拒（f14 的只读约束）。接着 `ensure_not_a_view` 拒绝对视图写入，`computed_columns::ensure_supported_function_metadata` 与 `ensure_not_written` 拦下不支持的函数元数据与计算列直写。覆盖模式额外调 `ensure_no_foreign_declarations`：输入里不能带指向外部表的计算列声明。这些守卫都在构造执行计划之前完成，失败时存储不被触碰。

### 第四步：决定并行路数

若调用方显式给了 `write_parallelism`，直接采用；否则用 `PeekedScannable` 窥探首批数据，取它的内存大小与行数，配合总行数与 CPU 核数调 `estimate_write_partitions` 估算。空输入取 1。窥探过的输入被重新装回 builder，保证后续扫描不会丢掉首批。并行路数既用于 RepartitionExec 的分区数，也用于进度跟踪的总任务数。

### 第五步：into_plan 构造预处理计划

`into_plan` 按前节所述判断 overwrite、校验 schema（非覆盖）、叠加嵌入计算（`scannable_with_embeddings`）、记录 `rescannable`、装进度跟踪器、构造 `ScannableExec`，非覆盖时叠加 `cast_to_table_schema`，最后按 NaN 策略叠加 `reject_nan_vectors` 或原样返回。计划是一条 DataFusion 物理执行链，每个算子各管一件事，写入层只负责执行它。

### 第六步：覆盖模式映射到 Lance WriteMode

`lance_params` 来自显式 `write_options.lance_write_params`，没有就用默认并按 `output.mode` 设置 `WriteMode::Append` 或 `WriteMode::Overwrite`。覆盖模式在写参数层被翻译成 `WriteMode::Overwrite`，这是「覆盖会重置表」的真正落点：底层收到的是一次覆盖提交，而不是追加提交。允许外部 blob 时再置 `allow_external_blob_outside_bases = true`。

### 第七步：按并行路数重分区

若 `num_partitions > 1`，计划被 `RepartitionExec::try_new(plan, Partitioning::RoundRobinBatch(num_partitions))` 包一层，按批次轮转分发到多路。这样每个写任务消费各自分区，互不重叠。设置为 1 时不加这一层——关闭并行写入。

### 第八步：并行执行与失败传播

写入用 `InsertExec::new_with_tracker` 构造执行器，`FinishOnDrop` 保证进度跟踪在退出时收尾。然后用 `FuturesUnordered` 为每个分区 spawn 一个 tokio 任务，每个任务 `execute(partition, ctx)` 逐批消费然后把 batch 的错误转成 `Error`；所有句柄 await 后，任一任务失败或 panic 都转成 `Error::Runtime`（「Insert task panicked」）。这意味着一批写入的并行任务里任何一个出错，整次 add 返回错误。

### 第九步：读回版本号并推进新鲜度

全部任务成功后，从 `ds_wrapper.get().await?.manifest().version` 读回提交版本，调 `bump_freshness()`，返回 `AddResult { version }`。版本号来自写完后的 manifest，不是预估——这保证调用方拿到的版本与实际提交一致。namespace 表的 `bump_freshness` 会推进服务端 freshness 基线，普通嵌入式表是空操作（f14 讲过这个差异）。

### 第十步：Python 侧的预处理路径

`AsyncTable.add` 在调用 Rust 之前先做三件事：`_serialize_json_values` 处理 JSON 值、`_blob_input_to_arrow` 处理 blob 输入、按 `on_bad_vectors` 决定是否跑 `_sanitize_data`。覆盖模式走 `sanitize_create_table` 并传 `overwrite_schema=schema`，让向量列按覆盖后的 schema 推断成 FixedSizeList；非覆盖且 on_bad_vectors 非 error 或表带 embedding 函数时走 `_sanitize_data`。同步 `Table.add` 把这几个步骤用 `LOOP.run` 包成同步调用，语义一致。

## 一次操作里数据怎么变

设一张表当前是 v5，含稳定行标识设置，现写入一批三行数据，其中一行向量含 NaN。

| 步 | 操作 | 表版本 | 行数 | NaN 行 | 说明 |
|---|---|---|---|---|---|
| 0 | 初始 | v5 | 100 | — | 历史数据 |
| 1 | `add(batch, mode=Append, on_nan=Error)` | — | — | — | `reject_nan_vectors` 在写前拒绝，整批失败 |
| 2 | `add(batch, mode=Append, on_nan=Keep)` | v6 | 103 | 存在但不可检索 | NaN 行写入表但不进索引 |
| 3 | `add(batch, mode=Overwrite, on_nan=Keep)` | v7 | 3 | 存在但不可检索 | 表只剩这批，旧行标识设置不再沿用 |

第 1 步的失败发生在预处理计划里，`ensure_mutable` 之后的守卫都已通过，但 `reject_nan_vectors` 把坏向量拦下，存储没被触碰。第 2 步用 Keep，坏向量随批次写入并产生 v6，但检索索引不收它——按向量查时这行不会出现。第 3 步覆盖后表只剩三行，v7 是一次新提交；由于覆盖跳过 schema 校验与 cast、把写参数设为 WriteMode::Overwrite，旧表上由建表时设定的稳定行标识等属性不再沿用。

### 覆盖为什么丢掉旧的行标识设置

稳定行标识是建表时用 `storage_options={"new_table_enable_stable_row_ids": "true"}` 设定的写参数。覆盖模式把写参数 mode 换成 `WriteMode::Overwrite`，输入 schema 取代表 schema，跳过 cast 与 schema 校验——行标识的稳定性设置属于被替换掉的那一层。因此一次覆盖之后，f16 的行级 delta reader 可能不再可用；这也是选题里「覆盖为何会丢掉旧的行标识设置」的落点：不是 bug，而是覆盖按新输入重建表的直接后果。

### NaN 行的可见性分裂

第 2 步之后，NaN 行在 `count_rows` 里算一行，扫描查询也能读到它的非向量列；但向量检索的索引不收录它，所以最近邻搜索永远不会返回它。这种「可见但搜不到」的分裂是 Keep 策略的核心语义：保留了行的存在，牺牲了它的可检索性。审计或数据修复场景可以用 Keep 先把数据留住，修正向量后再次写入并重建索引。

### 并行写入的版本一致性

第 2 步若估算出 3 路并行，`RepartitionExec` 把三行轮转分发，三个 tokio 任务各写一个分区。它们共享同一份 `lance_params`，写完之后只从包装器读一次 manifest 版本——不是每个任务各返回一个版本号。任一任务失败整次 add 返回错误，不会留下「部分成功」的返回码。版本号读回的时机在所有任务 await 之后，保证它是完整提交的结果。

## 关键取舍

### 取舍一：追加与覆盖用不同模式，而不是靠一个布尔标志隐含

好处是两种行为的 schema 校验、写参数与行标识处置差异被编码进不同路径，不会误把覆盖当普通写入；代价是调用方要理解覆盖会重建表。把互斥行为做成可区分的模式，是这个 API 家族一贯的纪律。

### 取舍二：坏向量默认拒绝，保留需要显式选择

`Error` 是默认，`Keep` 要显式设置。好处是脏数据不会悄悄进表污染索引；代价是批处理遇到偶发 NaN 会整批失败，需要上游清理或切到 Keep。默认安全、显式放宽，符合写入路径的保守取向。

### 取舍三：并行度默认估算而非固定

不设时按首批数据与 CPU 核数估算，设置为 1 关闭并行。好处是小批次不浪费、大批次自动提速；代价是峰值内存随并行度上升，文档明确提示内存紧张时调低。把权衡交给调用方，而不是引擎偷偷定死。

### 取舍四：两套 NaN 接口分层而非合并

Python 的 `on_bad_vectors` 四档在写入前处理数据（drop/fill/null），Rust 的 `NaNVectorBehavior` 两档决定写后是否进索引。好处是「数据清理」与「索引准入」各司其职；代价是调用方要分清两层。合并成一个参数会丢掉「保留行但不索引」这种组合。

## 边界与常见误解

**误解一：以为 `mode=Overwrite` 只是把旧行删掉再追加。** 不是。它把写参数设为 `WriteMode::Overwrite`，输入 schema 取代表 schema，跳过校验与 cast，是一次重建式提交，旧的行标识设置不再沿用。

**误解二：以为覆盖前也会做输入 schema 校验。** 不会。`into_plan` 在非覆盖时才 `validate_schema` 与 `cast_to_table_schema`；覆盖时输入 schema 就是新表 schema。

**误解三：以为 `on_nan_vectors=Keep` 让 NaN 行完全正常可查。** 不会。行写入表里、扫描能读到，但向量不进索引，最近邻检索搜不到——「能写进去却搜不到」是设计。

**误解四：以为 Python `on_bad_vectors` 四档和 Rust `NaNVectorBehavior` 两档是一回事。** 不是。四档是写前的数据清理（error/drop/fill/null），两档是写后的索引准入（Error/Keep），分属两层。

**误解五：以为 `write_parallelism=0` 表示让引擎自动决定。** 不是。0 在 `execute` 里直接报 InvalidInput；自动决定是「不设置」这个默认状态。

**误解六：以为递增的版本号由每个并行任务各自产生。** 不是。所有任务完成后只从包装器读一次 manifest 版本，整次 add 返回一个 `AddResult.version`。

**误解七：以为签出历史版本后还能照常 add。** 不能。`ensure_mutable` 在构造计划前就拒绝，只有 `restore` 例外（f14）。

**误解八：以为输入里缺的列会导致写入失败。** 不会。追加模式下表里存在但输入缺失的列会被补成 null；只有输入里多出表里没有的列才报错。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/add_data.rs` | `AddDataBuilder` / `execute` | 配置载体与参数校验入口 |
| `rust/lancedb/src/table/add_data.rs` | `AddDataMode` / `NaNVectorBehavior` | 模式与 NaN 策略枚举 |
| `rust/lancedb/src/table/add_data.rs` | `into_plan` / `PreprocessingOutput` | 预处理计划与覆盖判定 |
| `rust/lancedb/src/table.rs` | `add` / `estimate_write_partitions` | 写入主流程与并行估算 |
| `python/python/lancedb/table.py` | `add` / `_handle_bad_vector_column` | Python 输入预处理路径 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/add_data.rs` 与 `table.rs`，本页所有 Rust 符号的出处。
- [LanceDB 文档：写入数据](https://docs.lancedb.com/guides/quickstart)：`add` 的追加/覆盖模式与坏向量处理的用户侧说明。
- [Lance 数据集写入](https://github.com/lancedb/lance)：`WriteMode` 与底层提交机制的背景，内核不在本仓。

## 与主核 / AI 的关系

主核用 WAL 与事务管理写入，LanceDB 把一次写入配成一组正交旋钮并让守卫前置。三条工程启示：

1. **正交参数优于合并开关。** 模式、NaN 策略、并行度各管一件事，让「覆盖且保留 NaN」这类组合可表达；给 agent 设计写接口时按维度拆分参数，而不是堆布尔标志。
2. **守卫前置到计划之前。** `ensure_mutable`、视图检查、计算列检查都在构造执行计划之前完成，失败时存储不被触碰；自动化流程因此能安全重试被拒的写入。
3. **默认安全、显式放宽。** NaN 默认拒绝、并行度默认估算、重试默认保守，把放宽的选择权交给调用方并要求显式表达；agent 写入前应显式确认这些策略，而不是依赖默认猜意图。
