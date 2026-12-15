---
project: lancedb
feature: schema-evolution
title: Schema evolution：加列、改列与删列
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/schema_evolution.rs
    symbols: [execute_add_columns, execute_declare, commit_add_columns, execute_alter_columns, execute_drop_columns, commit_function_unbinding, execute_update_field_metadata, ensure_not_embedding_column, new_column_names, ensure_only_computed_columns_of_a_view]
  - path: rust/lancedb/src/table/add_columns.rs
    symbols: [AddColumnsBuilder, transform, computed, function, function_as, read_columns, computed_options, execute]
  - path: rust/lancedb/src/table.rs
    symbols: [add_columns, alter_columns, drop_columns, update_field_metadata]
  - path: rust/lancedb/src/table/computed_columns.rs
    symbols: [ensure_not_function_bound, ensure_no_foreign_declarations, plan_function_unbinding, ensure_not_an_input, ensure_not_an_input_of, ensure_not_retyped, ensure_not_bound_by, field_root, FUNCTION_BINDINGS_META_KEY, is_declaration_key]
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [ensure_mutable, update]
---

# Schema evolution：加列、改列与删列

## 先讲个场景

一张已经存了几百万行的向量表上线后，产品要求给每条记录补一列「分类标签」，用已有列的 SQL 表达式算出来；过两周又把其中一列改名，再把一列从 Int32 升成 Int64；最后清理掉一列临时字段。如果每次改列都要把整张表重写一遍，几百万行的搬运成本和版本膨胀会让人无法接受。LanceDB 的答案是 schema evolution：加列、改列、删列都走 Lance 的 schema  evolution 事务，每次变更各自提交一个新版本，历史版本通过 manifest 指针继续可读，旧数据文件不被重写。

但这三个动作不是「改一行 schema 定义」那么简单。表上可能挂着 embedding 函数绑定、计算列声明、物化视图定义，还有企业级后台任务消费的配置。加进来的新列若与某个绑定同名，或者删掉的列正好被一个计算列读取，绑定就会悬空——后续每次写入都会因为校验不过而失败。所以 `schema_evolution.rs` 里真正的大段逻辑不是「怎么改字段」，而是「改之前把每一种悬空可能挡住」。本页讲清三种变更各自的推进步骤、共同的守卫，以及为什么删列有时会产生两个版本而不是一个。

<figure class="wiki-viz" data-viz="lancedb-schema-evolution-add-machine" data-kind="step-machine" data-title="加列请求从表达式求值到提交的推进"></figure>

## 一句话职责

把加列、改列、删列翻译成 Lance 的 schema evolution 事务，在提交前逐一拦下会弄坏 embedding 绑定、计算列绑定与视图定义的改法，每个合法变更各自提交一个版本并返回版本号。

## 机制是什么

### 三种变更各自的入口与结果

对外入口在 `Table` 上：`add_columns()` 返回一个 `AddColumnsBuilder`，配置好 transform 或计算列声明后由 `execute()` 落地；`alter_columns()` 与 `drop_columns()` 直接接收参数数组；`update_field_metadata()` 负责改字段级元数据。它们最终分别落到 `schema_evolution.rs` 里的 `execute_add_columns`、`execute_alter_columns`、`execute_drop_columns` 与 `execute_update_field_metadata`。四个结果类型都只带一个 `version` 字段，注释明确写着版本为 0 表示兼容不返回提交版本的旧服务端——调用方不能把 0 当成有效版本做增量同步。

### 每个入口先克隆数据集再改

三个执行函数共享同一个骨架：`ensure_mutable()` 确认句柄可写，然后把当前数据集句柄解引用克隆出来，在克隆体上调用 Lance 的 `add_columns` / `alter_columns` / `drop_columns`，拿到新版本后 `table.dataset.update(dataset)` 把句柄换到新版本，最后返回结果。这个「克隆—改—换句柄」的节奏与 add、merge 等写路径一致：修改发生在本地副本上，提交成功后才替换共享句柄，失败时旧句柄保持原样，不会出现半更新状态。

### 声明是加列的单独准入通道

普通加列与「计算列声明」被刻意分开。`execute_declare` 是声明元数据的唯一入口，它先 `require_experimental_functions()`，再 `checkout_latest()` 针对最新已提交状态校验，而不是针对调用方手里的旧快照。原因写在注释里：RTE 写规格把可见行放在 refresh 触不到的层里，声明后这些行永远不会有值。因此 `execute_declare` 会检查表上是否还有残留的 MemWAL 分片或已安装的写规格——分片目录在索引被移除后仍然存在，是「曾经有未收敛行」的持久证据——命中就报 `NotSupported`，提示计算列不能装在带 LSM 写规格的表上。声明最终也是走 `commit_add_columns`，只是 transform 是 `AllNulls`：列先提交为空，值由后面的 refresh 填。

### 加列的 transform 是五选一

`NewColumnTransform` 有五个变体：`SqlExpressions` 用 SQL 表达式按行求值、`AllNulls` 全空列、`BatchUDF` 用批函数映射、`Stream` 与 `Reader` 从数据流或读取器取值。`new_column_names` 按变体取出顶层列名，守卫统一拿到这份名字清单。builder 侧的 `execute()` 有一组互斥规则：transform、SQL 计算列、Function 声明三者不能混在一次调用里，`declaration_count > 1` 也直接拒绝——理由是它们无法原子地加到一起。`read_columns` 只适用于 `BatchUDF`，用在其他 transform 或计算列上都会报错，因为那些形态自己决定读哪些列。

### 守卫拦的是「悬空引用」而不是「语法错误」

字段是否合法由 Lance 判断，lancedb 这一层关心的是绑定关系。`ensure_not_function_bound` 检查列是否被某个计算列或 Function 绑定读/写；`ensure_not_embedding_column` 检查列是否出现在 embedding 配置里。后者会从 schema 元数据 `embedding_functions` 和 `TableDefinition` 两处收集 source/vector 列名，兼容 `sourceColumn` / `vectorColumn` / `destColumn` 等别名，并且用 `field_root` 按 Lance 的路径语法解析——所以带反引号的写法和嵌套路径都绕不过检查，改子字段也算改了 embedding 输入。这些守卫分布在三个执行函数的不同位置，但共享同一目标：让每个成功提交的版本都保持绑定完整、refresh 可用，不留下列名悬空或元数据自相矛盾的表。

<figure class="wiki-viz" data-viz="lancedb-schema-evolution-alter-diff" data-kind="state-diff" data-title="改列前后绑定关系与字段形状的差异"></figure>

### 改列区分「会打断绑定」与「不影响绑定」

`execute_alter_columns` 把变更分成两拨。`rename` 与 `data_type`（改类型）会让表达式重新解析时找不到原来的字段，所以两者都进 `rebinding` 清单，交给 `ensure_not_an_input` 检查是否被声明读取；同时 `ensure_not_function_bound` 把所有 alteration 的原路径和 rename 的目标路径都纳入检查——绑定的字段形状连可空性都精确记录，所以改名、改类型、改可空性三种都算改动，改名落到的新名字也不能撞上被绑定占用的列。改类型还要额外过 `ensure_not_retyped`。`set_nullable` 单独走：可空性不参与表达式解析，只改可空性的 alteration 不进 rebinding，也就不会因为「是计算列的输入」被拦下。embedding 检查只针对 rename——因为 embedding 配置按列名引用，改名会让名字悬空，改类型或可空性不会。

### 删列先解绑再投影

`execute_drop_columns` 是最复杂的一条。`plan_function_unbinding` 先算出要退役的绑定：如果被删的是某个多输出绑定的一部分，会把同一绑定的兄弟输出列一起列进 `assignment_columns`，要求整组一起删，否则报「must drop every output of its binding」。然后 `ensure_not_bound_by` 确认没有保留下来的绑定还引用这些列，`ensure_not_an_input_of` 再查一遍输入关系。真正的顺序是关键：若需要解绑，先 `plan_drop_columns` 把整个投影针对当前版本规划一遍——注释解释说 Lance 会拒绝删掉结构体最后一个子字段、也会拒绝元数据语义不一致的数据文件，这些规则必须在绑定消失之前验证完——然后 `commit_function_unbinding` 单独提一个 `Operation::UpdateConfig`，最后才 `dataset.drop_columns`。解绑先于投影提交，是因为事务 proto 里的 `Project` 只记字段，元数据改动塞进去只活在这次写入者的内存里。

<figure class="wiki-viz" data-viz="lancedb-schema-evolution-drop-fork" data-kind="flow-chart" data-title="删列时被索引或计算列依赖的判定分叉"></figure>

### 视图与字段元数据的旁路口

`ensure_only_computed_columns_of_a_view` 处理物化视图：视图存储的列就是其定义的输出，refresh 按视图 schema 校验，因此视图上只允许改或删计算列，动普通列会报「not a view」类错误。`execute_update_field_metadata` 则有一条专门的保护：声明的元数据键（如 `lancedb:*` 里那些标记）不能在这里编辑，`replace` 整个元数据映射也不能用在已声明的列上——否则相当于绕过声明期的整体校验、凭空造一个声明或把绑定从 refresh 底下移走。错误提示统一是「drop the column and declare it again」。

## 数据结构长什么样

### AddColumnsBuilder 的六个槽

`AddColumnsBuilder` 持有六个字段：`parent` 是表句柄，`transform: Option<NewColumnTransform>` 装值生成方式，`computed: Vec<(String, String)>` 装 SQL 计算列的名字与表达式，`functions: Vec<(FunctionApplication, Option<String>)>` 装 Function 声明与可选目标名，`read_columns` 限制 `BatchUDF` 读哪些列，`options` 装 `ComputedColumnOptions`（自动刷新间隔、资源预算等）。`execute()` 先校验 options 与互斥关系，再按 `(transform, computed.is_empty(), functions)` 三元组分派到三条底层路径：transform 走 `parent.add_columns`，计算列走 `parent.add_computed_columns`，Function 走 `parent.add_function_columns` 或 `parent.add_function_bindings`。

### AlterColumnsResult 与 ColumnAlteration

`ColumnAlteration` 带 `path`、`rename`、`nullable`、`data_type` 四个可选项。`Table::alter_columns` 在转发前做一次表层校验：三者全为空就报「One of rename, nullable or data_type must be specified」，这样链式调用不会静默变成空操作。`AlterColumnsResult` 只有一个 `version`。测试 `test_alter_multiple_columns` 演示了一次调用里同时改名一列、改另一列可空性，schema 里两个变化都生效，说明 alteration 数组是批量原子提交的。

### FunctionUnbinding 的三处落地

`FunctionUnbinding` 是 `plan_function_unbinding` 的产物，至少带三个字段：`is_noop()` 判断是否真的需要解绑、`assignment_columns` 列出要一起删的输出列、`retained` 是必须保持绑定的列集合、`cleared_columns` 是字段元数据要清空的列、`bindings_metadata` 是改写后的绑定信封。`commit_function_unbinding` 用一个 `Transaction::new(version, Operation::UpdateConfig {...}, None)` 同时更新 schema 级元数据（`FUNCTION_BINDINGS_META_KEY`）和每个输出列的字段元数据——清空所有 `is_declaration_key` 的键。测试 `the_unbind_commit_leaves_a_valid_table_before_the_drop` 验证了这个中间版本：解绑提交后列还在但已是普通列，任何后续写入都能接受，崩在这里也不会留下坏表。

### embedding 配置的两种来源

`ensure_not_embedding_column` 内部定义了 `EmbeddingColumns` 结构，字段 `source_column` 与 `vector_column` 都带 serde 别名。第一种来源是 schema 元数据 `embedding_functions` 的 JSON 数组，解析失败报 `Invalid embedding_functions metadata`；第二种来自 `TableDefinition::try_from_rich_schema`，把 `ColumnKind::Embedding` 的列转成同样的记录，`dest_column` 缺省时按 `{source_column}_embedding` 推导。两条来源合并后逐路径比对，命中就报「Cannot {operation} column '{path}' because it is used by an embedding function」。测试覆盖了 `sourceColumn` / `vectorColumn` 驼峰写法与带空格的列名，证明别名与路径解析确实生效。

### 结果的版本语义

`AddColumnsResult`、`AlterColumnsResult`、`DropColumnsResult`、`UpdateFieldMetadataResult` 结构完全相同，只有 `version`。测试 `test_schema_operations_increment_version` 连续做加列、改名、删列，断言每次返回的 version 严格递增且等于表当前版本。带解绑的删列是唯一例外：`the_unbind_commit_leaves_a_valid_table_before_the_drop` 断言 `before + 2`，因为解绑和投影是两个提交。调用方若用版本号做增量同步，必须知道「一次 drop_columns 可能推进两个版本」。

### 字段元数据更新的合并与替换

`FieldMetadataUpdate` 用点分路径定位字段，`metadata: HashMap<String, Option<String>>` 里有值表示设置、无值表示删除，`replace` 表示整体替换而不是合并。构造器 `new` / `set` / `remove` / `replace` 让链式表达清晰。`execute_update_field_metadata` 里先把声明列的名字收集成 `declared`，逐个更新检查：元数据键不能是声明键，`replace` 不能指向声明列的根。这两条把「编辑普通描述字段」与「篡改声明」分清——前者允许，后者必须走 drop 再 declare。

## 怎么实现的

### 加列：从 builder 到提交

`Table::add_columns()` 只是包一个 `AddColumnsBuilder::new(self.inner.clone())`。用户链式调用 `transform` 或 `computed`，`execute()` 校验 options 与互斥后分派。底层 `execute_add_columns` 依次做四件事：`ensure_not_a_view("add columns to")` 拦住视图上的非法变更；`ensure_not_function_bound` 检查新列名是否撞上已有绑定；按 transform 变体调 `ensure_no_foreign_declarations` 检查新列字段里没有夹带外部声明元数据；最后进 `commit_add_columns`。这一步的守卫专注于「别把一个声明偷偷塞进普通加列」，因为声明只能从 `execute_declare` 进来。

### 加列：提交动作

`commit_add_columns` 先 `ensure_mutable`，克隆数据集，调用 `dataset.add_columns(transforms, read_columns, None)`。第三个参数是事务回调，这里传 `None`——lancedb 不需要在提交时注入额外操作。Lance 在内核里按 transform 求值新列、追加到 schema 清单并提交新版本；lancedb 只做交接，不参与量化或索引内核。拿到 `dataset.version().version` 后更新句柄并返回。

### 改列：表层校验

`Table::alter_columns` 遍历 alteration，三项全空就报错，避免空操作。然后转发给 `execute_alter_columns`。

### 改列：视图与绑定守卫

`execute_alter_columns` 先 `ensure_mutable` 并克隆数据集，从 schema 构造 `ArrowSchema`。`ensure_only_computed_columns_of_a_view` 处理视图特例。`ensure_not_function_bound` 把所有 alteration 的路径与 rename 目标路径都送进去——绑定精确记录字段形状，任何一个改动都要拦。`ensure_not_embedding_column` 只挑 rename 的路径检查，防止 embedding 按名引用失效。

### 改列：只拦真正会打断绑定的改动

`rebinding` 只收 rename 或 data_type 的 alteration，交给 `ensure_not_an_input`；`retyped` 只收 data_type 的，交给 `ensure_not_retyped`。可空性变更不在两拨里，因此只改 `set_nullable` 不会因绑定而失败。这正是图里「改名/改类型让绑定失效、只改可空性不动绑定」的来源。

### 改列：提交

所有守卫通过后调用 `dataset.alter_columns(alterations)`，取版本、更新句柄、返回 `AlterColumnsResult`。

### 删列：规划解绑

`execute_drop_columns` 先做视图检查和 `plan_function_unbinding`。若被删列是某绑定的一部分，解绑计划会把兄弟输出列一起纳入 `assignment_columns`，`ensure_not_bound_by` 与 `ensure_not_an_input_of` 分别确认没有保留绑定引用它们、也没有输入关系漏网。

### 删列：先验证投影再解绑

`if !unbinding.is_noop()` 分支里，先 `dataset.plan_drop_columns(&dropped)` 让 Lance 针对当前版本验证整个投影——注释明确写「结构体最后一子字段」和「元数据语义不一致的数据文件」这两种拒绝 must be known valid before 绑定消失。验证通过才 `commit_function_unbinding`。

### 删列：提交解绑事务

`commit_function_unbinding` 构造 `Operation::UpdateConfig`，带上 `schema_metadata_updates`（改写后的绑定信封）和 `field_metadata_updates`（清空每个输出列的声明键），用 `CommitBuilder::new(...).execute()` 提交。这一步单独成一个版本，让中间状态始终可被后续写入接受。

### 删列：最终投影

解绑提交后 `dataset.drop_columns(&dropped)` 做真正的列删除，取版本、更新句柄、返回 `DropColumnsResult`。无绑定要解绑时直接走这一步，只有一个新版本。

### 字段元数据：单独的安全门

`execute_update_field_metadata` 先 `ensure_mutable`、克隆、建 `ArrowSchema`，再 `ensure_not_function_bound` 拦住绑定列。接着收集声明列名，逐个更新拒绝声明键编辑与声明列的 replace，最后用 `dataset.update_field_metadata()` 的 builder 合并或替换元数据，取版本返回。

## 一次操作里数据怎么变

### 加列后版本怎么走

`test_add_columns_with_sql_expression` 里，表从初始版本走到加列后的新版本，`doubled` 列每行都等于 `id * 2`；查询时 `select` 直接能取到这列。加列不是把新列物理追加到每个旧数据文件——Lance 的 schema evolution 事务把新列的 transform 记在 manifest 里，读的时候按需求值。历史版本仍指向旧 manifest，钉住旧版本的句柄看不到新列，这就是「不重写历史」的具体含义。`test_add_multiple_columns` 一次加两列，schema 字段数从 1 变 3，version 只推进一次；`test_add_column_with_constant_expression` 用常量表达式填全列 42，说明 transform 的求值结果对每行都成立，而不是只覆盖写入当批。声明式加列则更极端：列先提交为空，只有 refresh 填过的分片才有值，大表声明也因此做到瞬时完成。

### 改列后字段形状怎么变

`test_alter_column_rename` 里 `old_name` 消失、`new_name` 出现，版本递增。`test_alter_column_cast_type` 把 Int32 的 `num` 升成 Int64，查询返回的类型也变成 Int64。这些变化都落在 schema 层，数据文件通过 Lance 的类型转换在读时解释。可空性变更（`test_alter_column_set_nullable`）同理只改字段约束。绑定列的任何这些改动都在提交前被拒，版本不动——测试 `test_schema_evolution_refuses_the_columns_a_function_binding_uses` 逐个断言改名、改可空性、改元数据、加列、删列全部失败且版本不变。

### 删列后绑定怎么退役

多输出绑定必须整组删：`dropping_every_output_retires_the_binding` 一次删掉两个输出列后，schema 里 `FUNCTION_BINDINGS_META_KEY` 消失、声明标记清空，原本被绑定保护的普通列此后可以自由改。`dropping_part_of_an_output_group_names_the_missing_siblings` 只删一个输出会被拒，并点名缺少的兄弟列。`an_input_drops_with_the_binding_that_reads_it` 演示输入列不能单独删，必须和读它的绑定一起删。这些规则共同保证「要么绑定完整存在，要么彻底退役」，不存在半绑定表。

### 两个版本的中间态

`the_unbind_commit_leaves_a_valid_table_before_the_drop` 把版本推进 `before + 2`，然后在 `before + 1` 处 checkout：schema 里已无绑定信封、输出列也无声明键，列本身还在且是普通列，`ensure_supported_function_metadata` 通过，`function_bindings` 为空。这个中间态是刻意设计的：崩溃或中断发生在这里时，表依然可写可查，下一次 drop 可以重来。

## 关键取舍

### 事务式演进 vs 重写数据

schema evolution 把列变化记在 manifest 而非改写数据文件，换来瞬时加列与不膨胀的历史；代价是读路径要按 transform 求值新列，绑定关系必须显式维护，任何可能弄坏绑定的改法都要在提交前拦。这是「元数据换数据搬运」的典型取舍。

### 强守卫 vs 灵活变更

三种变更共用一个原则：宁可拒绝也不产生看似成功但语义坏掉的表。embedding 列不能改、绑定输入不能动、声明元数据和普通元数据分流——这些限制让调用方在写脚本时必须先了解依赖关系。好处是任何成功返回的版本都保证绑定完整、refresh 可用。

### 解绑独立提交 vs 折进投影

把解绑单独提一个 `UpdateConfig` 而不是折进删列的 `Project`，牺牲了一次原子性（一次 drop 推进两个版本），换来任何中断点都留下可写状态。注释解释得很直接：事务 proto 的 `Project` 只记字段，塞进去的元数据改动只会活在这次写入者的内存里，落盘即丢。这是「存储格式约束决定提交边界」的例子。

## 边界与常见误解

- **结果里的 version 可能是 0**：四个结果类型都约定 0 表示旧服务端不返回提交版本，拿它当真实版本做增量同步会错位。
- **一次 drop 可能产生两个版本**：有绑定要解绑时先提交 `UpdateConfig` 再提交投影，`before + 2`；单纯删列才是一个版本。
- **只改可空性不会打断计算列绑定**：可空性不参与表达式解析，只有 rename 与 data_type 进 rebinding 清单；别以为任何 alteration 都会被绑定守卫拦。
- **带反引号或嵌套路径绕不过 embedding 检查**：`ensure_not_embedding_column` 用 `field_root` 按 Lance 路径语法解析，引号与子字段都算同一列。
- **多输出绑定不能只删一个输出**：必须一次删完整组，否则报「must drop every output of its binding」并点名兄弟列，版本不动。
- **声明列不能靠改元数据伪造**：声明键不能编辑、声明列不能 replace 整个元数据映射，否则报「drop the column and declare it again」。
- **RTE 表上不能声明计算列**：未收敛层里的行对 refresh 不可见；残留 MemWAL 分片即使索引已移除也算证据，`execute_declare` 会拒绝。
- **视图上只能动计算列**：视图存储的列就是定义输出，改普通列会触发 `ensure_only_computed_columns_of_a_view` 报错。
- **带解绑的删列先验证投影再提交**：注释明确要求 `plan_drop_columns` 在绑定消失前完成——结构体最后一子字段、元数据语义不一致的数据文件都由 Lance 在这一刻拒绝；所以不能先解绑再试投影。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/schema_evolution.rs` | `execute_add_columns` / `commit_add_columns` / `execute_declare` | 加列守卫、提交与声明的唯一准入通道 |
| `rust/lancedb/src/table/schema_evolution.rs` | `execute_alter_columns` / `execute_drop_columns` / `commit_function_unbinding` | 改列分拨、删列解绑与两阶段提交 |
| `rust/lancedb/src/table/add_columns.rs` | `AddColumnsBuilder` / `execute` | transform、计算列与 Function 的互斥分派 |
| `rust/lancedb/src/table/computed_columns.rs` | `plan_function_unbinding` / `ensure_not_function_bound` / `field_root` | 绑定解绑规划与三类悬空引用守卫 |
| `rust/lancedb/src/table.rs` | `add_columns` / `alter_columns` / `drop_columns` / `update_field_metadata` | 表层入口与参数校验 |
| `rust/lancedb/src/table/dataset.rs` | `ensure_mutable` / `update` | 可写校验与提交后换句柄 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Apache Arrow Schema 文档](https://arrow.apache.org/docs/python/api/datatypes.html)

## 与主核 / AI 的关系

Schema evolution 把「列定义变化」做成版本化元数据事务，与主核 `engine/db/` 的 catalog 变更思路同构：都是改定义不改数据、都靠版本指针保留历史。差别在于 LanceDB 把绑定完整性检查放在提交前，而主核更依赖 DDL 期的约束声明。

对 AI 工程而言有四个要点：给表加派生列优先用 transform 或声明而不是重写数据；消费版本号时记住一次 drop 可能推进两步；被 embedding 或计算列引用的列不要直接改名或删；需要删多输出绑定时整组删。把「列依赖图」显式建模，agent 才能在演进 schema 时提前判断哪些操作会被拦、哪些会产生额外版本。
