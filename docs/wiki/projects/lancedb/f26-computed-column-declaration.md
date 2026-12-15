---
project: lancedb
feature: computed-column-declaration
title: 计算列声明：规则入库而不写数据
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/computed_columns.rs
    symbols: [COMPUTED_COLUMN_META_KEY, KIND_META_KEY, EXPRESSION_META_KEY, INPUTS_META_KEY, SQL_KIND, FUNCTION_KIND, Unrecognized, ComputedColumnKind, ComputedColumn, computed_column_metadata, function_computed_column_metadata, FUNCTION_BINDINGS_META_KEY, FUNCTION_BINDINGS_VERSION, FUNCTION_LITERAL_BINDINGS_VERSION, plan_declarations, declare, bind, projected_blob_field, validate_declarations, is_declaration_key, admit_create_source]
  - path: rust/lancedb/src/table/schema_evolution.rs
    symbols: [execute_declare, commit_add_columns, new_column_names, ensure_no_foreign_declarations]
  - path: rust/lancedb/src/table/add_columns.rs
    symbols: [AddColumnsBuilder, computed, function, function_as, function_bindings, computed_options, execute]
  - path: rust/lancedb/src/table/schema_evolution.rs
    symbols: [ensure_not_embedding_column, ensure_only_computed_columns_of_a_view]
---

# 计算列声明：规则入库而不写数据

## 先讲个场景

有一张十亿行的表，产品希望加一列「标签」，它等于已有列的某个 SQL 表达式。传统做法要把十亿行全扫一遍、把新列值逐行写进数据文件，代价是几个小时的计算和一次巨大的版本膨胀。计算列声明走的是完全不同的路：声明的那一刻只把「这一列由什么规则算出来、读哪些输入列、类型是什么」写进字段元数据，列本身以全空形式提交，整个过程与表大小无关，是一个瞬时操作。真正的值等刷新时才按分片填，而且只填输入变过的分片。

这套机制对 schema 的「自描述性」要求很高。既然列里暂时没有数据，读方就必须能只靠 schema 元数据还原出完整声明——规则是什么、属于哪种计算列、依赖哪些列、绑定版本是多少。所以 `computed_columns.rs` 里定义了成套的元数据键，`COMPUTED_COLUMN_META_KEY`、`KIND_META_KEY`、`EXPRESSION_META_KEY`、`INPUTS_META_KEY` 各司其职。声明还要防范两类坏状态：一是表名被人偷偷塞进「看起来像计算列」的声明元数据，二是用新版本才认识的种类写下声明、让旧版本读到无法解释的列。本页讲清声明怎么落库、三种种类怎么区分，以及为什么说声明阶段「零行写入」。

<figure class="wiki-viz" data-viz="lancedb-computed-column-declaration-layout" data-kind="struct-layout" data-title="计算列在字段元数据里的键值布局"></figure>

## 一句话职责

把一列的定义以元数据键的形式写进 schema、用全空 transform 提交成一个新版本，声明阶段不写任何行值；读方靠这些键还原声明，种类未知时明确报出而不是悄悄当普通列处理。

## 机制是什么

### 声明是 schema 层的规则登记

计算列声明不产生数据，它登记的是「规则」。字段元数据里 `COMPUTED_COLUMN_META_KEY` 恒为 `"true"` 标记这是计算列；`KIND_META_KEY` 取值 `sql` 或 `function`；`EXPRESSION_META_KEY` 存 SQL 表达式文本；`INPUTS_META_KEY` 存一个 JSON 数组，记录声明期确定的输入列清单。SQL 种类的类型由表达式推导，Function 种类的类型来自绑定里登记的物理输出。这套布局让 schema 本身携带完整定义，读方不需要查任何外部表就能解释一列的含义。

### 三种种类与推定规则

`ComputedColumnKind` 是 `non_exhaustive` 枚举，三个变体：`Sql { expression }` 由 DataFusion 求值，列类型与输入都从表达式推出；`Function { binding_id, output_ordinal }` 指向一份不可变的注册函数绑定，用 `output_ordinal` 定位多输出绑定里的某个物理输出；`Unrecognized { kind }` 表示这是更新版本写下的种类，本版本不认识。最后一种「报告而不是隐藏」是刻意设计：调用方能区分「这列我刷新不了」与「这列本来就不是计算列」，不会因为不认识就把它当普通列误用。没有任何代码会产出 `Unrecognized`，它只由读到未来 kind 时出现。

### Function 种类把完整绑定放在 schema 级

单个字段里的 Function 计算列只存 `binding_id` 与 `output_ordinal`，完整绑定信封存在 schema 级元数据 `FUNCTION_BINDINGS_META_KEY` 里，版本有 `FUNCTION_BINDINGS_VERSION`（1）与 `FUNCTION_LITERAL_BINDINGS_VERSION`（2）两档。把绑定集中放在 schema 级、字段只留一个引用，好处是同一绑定的多个输出共享一份不可变定义，改绑定只需动一处。读取时按版本解释信封，遇到不支持的版本会报错而不是猜。

### 声明期就固定输入列

`INPUTS_META_KEY` 在声明时写入，不随每次刷新重算。注释点明原因：所有种类都有输入，而消费方（刷新规划、依赖排序）不关心输入来自哪种 kind，只关心「读哪些列」，所以把它提到 kind 之外统一存放。来源差异在声明那一刻就结算清楚——SQL 从表达式解析得到，无法解析的种类由调用方直接提供。这让刷新规划只读一个字段就能建依赖图，不必分别解释每种 kind。

### 全空提交是声明的落库形式

`declare` 最终返回一个 `NewColumnTransform::AllNulls`：一个字段、全空值。注释解释「全空列是把尚无值的绑定带进一次提交的载体，`AllNulls` 只是提交的拼写方式，不是列本身的属性」。所以 `AddColumnsBuilder::computed` 才是公开的入口，`declare` 是内部函数。提交走 `commit_add_columns`，与加列共用同一条交接路径——lancedb 只把 transform 交给 Lance，不参与内核求值。

<figure class="wiki-viz" data-viz="lancedb-computed-column-declaration-matrix" data-kind="matrix-grid" data-title="三种计算列种类与类型来源的对应矩阵"></figure>

## 数据结构长什么样

### 写进字段的元数据键集合

`computed_column_metadata(expression, inputs)` 生成五个键：`computed_column=true`、kind=`sql`、expression 文本、inputs 的 JSON 数组、`source_signature="{}"`。`function_computed_column_metadata(binding_id, ordinal, inputs)` 生成另外五个：computed 标记、kind=`function`、`binding_id`、`output_ordinal`、inputs、source_signature。两个构造函数都把 source signature 初始化为空对象 `{}`——签名要等刷新后由 freshness 模块写入，声明期没有可记录的来源事实。

### ComputedColumn 的读回结构

`ComputedColumn` 带 `name`、`kind`、`inputs` 三个字段，是从字段元数据读回的结果。`kind` 是 `ComputedColumnKind`，`inputs` 是声明期记录的输入名清单。读回逻辑先检查 `COMPUTED_COLUMN_META_KEY` 是否为 `"true"`，再按 `KIND_META_KEY` 分派：`sql` 要求 `EXPRESSION_META_KEY` 存在，`function` 要求 `binding_id` 与 `output_ordinal` 都在，其他值落到 `Unrecognized`。缺任意一个键都报错，不会静默降级。

### Function 绑定信封

`FunctionBindingEnvelope` 带 `version: u32` 与 `bindings: Vec<Value>`。`function_bindings_metadata` 在编码前对每个绑定跑 `FunctionBinding::validate_inputs`，按是否含字面量选择 `FUNCTION_LITERAL_BINDINGS_VERSION` 或基础版本。信封让不可变绑定能序列化进 schema 元数据，读方按 version 分派解码。把版本写进信封而非靠 schema 版本推断，是为了让新旧客户端在同一份表上各自能解释自己认识的部分。

### bind 与表达式规划

`bind(schema, name, expression, session)` 把表达式绑到 schema 上，产出 `data_type`、`inputs` 与可选的 `projected_blob_field`。`session` 是表的 DataFusion 会话，表达式可以调用会话里注册的函数；传 `None` 时只允许 Lance 默认函数。测试里 `random()` 这类非确定函数会被拒绝，说明绑定期对表达式的合法性有实际校验，不是把文本原样存起来。

### blob 字段的直接投影

`projected_blob_field` 识别一种特殊形态：表达式只是直接投影一个已有的 blob v2 字段（且是字段路径的直接引用）。这时声明不新建类型，而是继承源字段的 blob 语义，把源字段重命名为新列名。普通表达式则走 `ArrowField::new(name, bound.data_type, true)`。`without_declarations` 会清掉从源字段带来的声明键——源字段的描述性元数据可以继承，但它的 schema 声明不能跟着迁移，否则等于凭空造出一个新声明。

### 声明期的可空性准则

`plan_declarations` 强制把声明列设为 nullable=true。注释写得很直白：声明列的初值全是 null，所以可空性是声明本身的属性，不由表达式的返回类型决定。即使表达式结果永不为 null，声明列仍然可空——直到刷新填值，读方才能期待它有非空值。这个准则避免了「声明时就声称非空、实际全空」的自相矛盾。

### 批量声明与依赖链

`plan_declarations` 逐列处理：先检查名字是否已存在（存在则报 `ColumnAlreadyExists`），bind 当前 schema 与表达式，构造字段元数据与 ArrowField，再把这个字段加进临时 schema，让下一列可以引用它。测试里 `a = x + 1` 与 `b = a * 2` 一起声明能成功，说明声明按给定顺序建立依赖链，后一列可以读前一列。`columns.is_empty()` 直接报「至少一个计算列」——空声明没有意义。

### 建表入口的统一准入

`admit_create_source` 是建表时数据流的统一准入点：它校验表中携带的每个声明，并拒绝任何在计算列里带值的批次——计算列的值只能来自刷新。这让「声明」与「写值」两条通道从源头分离，不管表是怎么创建的，声明规则都走同一套校验。注释强调这是「every way a table is created」的一个边界。

## 怎么实现的

### 公开入口：AddColumnsBuilder 的三条分派

`AddColumnsBuilder::computed(name, expression)` 把名字与表达式收进 `computed` 数组；`function` / `function_as` / `function_bindings` 收 Function 声明。`execute()` 校验 `computed_options` 与互斥关系后分派：`computed` 非空走 `parent.add_computed_columns`，Function 走 `parent.add_function_columns` 或 `parent.add_function_bindings`。`computed_options` 带自动刷新开关与间隔，只有选项而没有计算列或 Function 声明会被拒——没有列需要刷新时配刷新参数是无效配置。带资源预算（total_*）的选项还要求至少有一个注册 Function 声明，因为资源预算是对函数工人池的约束。

### 声明的互斥校验

`execute()` 有一组硬规则：transform、SQL 计算列、Function 应用三者不能混在一次调用里，`declaration_count > 1`（同时给了 computed 与 functions）直接拒绝，理由是它们无法原子地加到一起。`read_columns` 只适用于 `BatchUDF` transform，用在计算列或 Function 上都会报「inputs come from its expression / already bound」。这些校验发生在 builder 层，比底层提交更早，让链式调用的错误在 execute 时一次性暴露。

### execute_declare 的准入顺序

`execute_declare` 是声明元数据的唯一入口，顺序有讲究：先 `require_experimental_functions()` 开启实验特性开关；再 `checkout_latest()` 针对最新已提交状态校验，而不是调用方手里的旧快照；然后 `ensure_not_function_bound` 检查新列名是否撞上已有绑定。注释给出的原因是 RTE 写规格把可见行放在 refresh 触不到的层里，若基于旧快照声明，那些行永远不会得到值。

### RTE 表的拒绝条件

`checkout_latest` 之后，声明会检查表上是否还有残留的 MemWAL 分片或已安装的写规格：`list_mem_wal_latest_shard_ids()` 非空、或 `get_rte_spec()` 返回 Some，都报 `NotSupported`，消息写明「rows in un-compacted tiers are invisible to refresh」。注释解释一个细节：取消设置会移除 MemWAL 索引，但分片目录在索引移除后仍然存在，是「曾经有未收敛行」的持久证据——所以两个条件都要查。这条检查是表里状态而非 schema 状态，因此不在 `validate_declarations` 里，而在提交路径上。

### 从 schema 到 transform

准入通过后取表的 session，调用 `computed_columns::declare(schema, columns, session.datafusion_session())` 得到 transform。`declare` 内部调 `plan_declarations` 生成字段清单，再把字段包成 `NewColumnTransform::AllNulls`。`execute_declare` 用模式匹配确认结果确实是 AllNulls（注释写 `unreachable!`），再把 `options.apply_to_schema(&schema)` 的选项写进字段元数据，最后调 `commit_add_columns`。整个声明路径没有一行值写入——提交的 transform 明确是「全空」。

### plan_declarations 的逐列推进

`plan_declarations` 的循环是声明的核心：对每列先查重名，bind 表达式得到 data_type、inputs 与可能的 blob 投影；SQL 声明走 `computed_column_metadata(expression, inputs)` 组装元数据；有 blob 投影就继承源字段并重命名，否则新建 nullable 的 ArrowField；`without_declarations` 清掉继承来的声明键；把 computed 元数据 extend 到字段元数据上；最后把字段追加进临时 schema，让下一列能引用它。每一步都基于前一步更新后的 schema，因此声明列表本身就是一条依赖链。

### 绑定期都校验什么

`bind` 用 DataFusion 的 Planner 解析表达式并收集列名。`projected_blob_field` 只在表达式是直接字段投影时尝试继承 blob 语义：`is_direct_field_projection` 判定形态，`Planner::column_names_in_expr` 取出唯一路径，`resolve_arrow_field_path` 解析字段，是 blob v2 才返回源字段。普通表达式则把解析类型作为新列类型。测试确认 `x * 2` 这类表达式能得到 Int64 类型与 `["x"]` 输入清单，而非确定函数被拒。

### 提交：与加列共用交接

`commit_add_columns` 先 `ensure_mutable`、克隆数据集、以 `AllNulls` transform 调 `dataset.add_columns`，取版本后 `table.dataset.update`。lancedb 在这一层只做交接，把字段清单与空值 transform 交给 Lance 内核；内核负责把声明字段加进 schema 并提交新版本。声明与加列共用这一段，正是「规则入库而不写数据」的实现基础——对内核来说它就是一次加了几列、每列全空的 schema 演进。

### 字段元数据的来源签名初值

两个元数据构造函数都把 `SOURCE_SIGNATURE_META_KEY` 设为 `"{}"`。这个键记录刷新时看到的输入来源签名，声明期还没有任何刷新发生，所以留空对象。后续 refresh 会按分片把真实签名写进去，freshness 模块据此判断「输入没变就跳过」。声明与刷新通过同一个键衔接：声明负责建键，刷新负责填值，职责分离。

### 建表时的声明准入

`admit_create_source` 把声明校验放在建表数据流的入口：遍历表中携带的声明逐个 `validate`，并拒绝任何计算列带值的批次。这让「声明只能来自 refresh」成为贯穿建表与演进的全局规则，而不是只在 `execute_declare` 一处生效。任何建表路径——从 RecordBatch、从数据流、从已有数据集——都经过这一个边界。

### 声明键的不可编辑性

`is_declaration_key` 判定一个元数据键是否属于声明体系。`execute_update_field_metadata` 会拒绝编辑声明键、拒绝 replace 声明列的整个元数据映射，错误提示是「drop the column and declare it again」。这条规则保证声明只能从 `execute_declare` 进来、通过 drop 退出，不能被普通元数据更新伪造或篡改。声明的完整生命周期因此只有一个入口和一个出口。

### 视图与普通表的分界

`ensure_only_computed_columns_of_a_view` 处理物化视图：视图存储的列就是其定义的输出，声明与演进只允许针对计算列。普通表则可以在任意列上声明计算列。这个分界让视图 refresh 能按视图 schema 校验，不会因为普通列被改动而失去定义一致性。声明路径因此要区分「普通表加计算列」与「视图改计算列」两种语义。

### 未识别种类的处理

读回逻辑遇到未知 kind 落入 `Unrecognized`，带原始 kind 字符串上抛。调用方能据此判断「这列我刷新不了」，而不是把它当普通列读出全空值后误以为是数据缺失。`ComputedColumnKind` 标 `non_exhaustive` 就是为此：未来新增一种 kind 是加法变更，只处理已知种类的旧代码仍能编译，运行时靠 `Unrecognized` 分支显式表达不知道。

<figure class="wiki-viz" data-viz="lancedb-computed-column-declaration-steps" data-kind="step-machine" data-title="从声明一列到该列首次可查询的推进"></figure>

## 一次操作里数据怎么变

### 声明瞬间：schema 多了列，数据一字未写

声明 `doubled = x * 2` 后，schema 里多出一个字段，带五个元数据键；底层数据文件没有任何变化，新列在所有已有行上都是 null。版本号推进一次，但写入量只有 schema 元数据中的几百字节。这就是「大表声明瞬时完成」的含义：代价与行数无关，只与列的声明文本长度有关。

### 读回时 schema 自带完整定义

打开表后读 `ComputedColumn`：名字 `doubled`，kind 为 Sql 并带表达式 `x * 2`，inputs 为 `["x"]`。所有信息都来自字段元数据，不需要查外部注册表或任何辅助表。函数种类则读到 `function` 加 `binding_id` 与 `output_ordinal`，完整绑定从 schema 级的 `FUNCTION_BINDINGS_META_KEY` 取。读方由此能在刷新前就知道这列该由什么规则填。

### 刷新后才出现值

声明之后第一次 refresh 按分片求值表达式，把 `doubled` 填进新版本；只有输入 `x` 变过的分片被重算，没变的分片沿用已有签名与值。测试里声明后查询该列全为 null，刷新后每行都等于 `x * 2`。声明与刷新分两个版本，是「零行写入」与「按需填值」两个阶段的直接体现。

### blob 直接投影的语义继承

声明一个直接投影 blob 字段的计算列时，新列继承源字段的 blob v2 语义，而不是被当成普通二进制列。测试 `test_direct_blob_projection_inherits_semantics` 确认了这一点。同时 `without_declarations` 清掉从源字段带来的声明键——描述性元数据可以继承，声明标记不能跟着复制，否则一次投影就会造出一个未经 `execute_declare` 准入的新声明。

### 批量声明的依赖链

一次声明 `a = x + 1`、`b = a * 2` 时，`plan_declarations` 先把 a 加进临时 schema，再 bind b 时就能解析到 a。最终两列都进入同一个 AllNulls transform、一次提交完成，版本只推进一次。刷新时按依赖顺序逐列填值，b 要等 a 填好才能算——声明顺序与刷新顺序在这里是一致的。

### 拒绝时的状态不变

声明撞上已有绑定名、声明列已存在、表达式含非确定函数、表上有 RTE 写规格或残留 MemWAL 分片，都在提交前报错。表 schema 与版本保持原样，不会留下半声明状态。`validate_declarations` 让调用方在真正提交前就能拿到这些拒绝，适合把声明藏在其它工作之后的编排场景。

## 关键取舍

### 规则入库 vs 数据入库

声明只写元数据、值留给刷新，换来与表大小无关的瞬时加列；代价是声明后列暂时全空，读方必须理解「null 表示还没刷新」而不是「数据缺失」。这套取舍把计算成本从声明时刻推迟到刷新时刻，也让只关心 schema 的调用方不必等待长计算。

### 自描述 schema vs 外部注册表

把完整规则塞进字段元数据，让 schema 自描述、读方无需外部依赖；代价是元数据键变多、版本兼容性要靠 kind 与信封版本来管。`Unrecognized` 分支与 `FUNCTION_BINDINGS_VERSION` 就是为兼容性付的代价——宁可显式报「不认识」，也不悄悄按旧语义解释。

### 统一入口 vs 灵活编辑

声明只能从 `execute_declare` 进来、通过 drop 退出，翻新只能改描述性键。牺牲了直接编辑元数据的灵活性，换来「声明一定经过校验」的不变式。对 agent 而言这是好消息：任何成功存在的声明都保证经过准入，不必担心有人绕过校验凭空造一列。

### 输入列提前固定 vs 每次重解析

`INPUTS_META_KEY` 在声明期固定，刷新规划只读一个字段就能建依赖图；代价是表达式若被元数据编辑改了而输入没同步，签名会失配——所以声明键被设为不可编辑，从源头堵住这种不一致。

## 边界与常见误解

- **声明不写数据**：提交的是 `AllNulls` transform，新列全空，值只在 refresh 时出现；不要把声明当成一次计算。
- **可空性恒为 true**：声明列初值全 null，nullable 是声明属性而非表达式返回类型属性，即使表达式永不返回 null 也一样。
- **未知 kind 会报出而不是忽略**：`Unrecognized` 保留原始 kind 字符串，调用方能区分「刷新不了」与「本来不是计算列」。
- **RTE 表不能声明**：残留 MemWAL 分片或未收敛写规格都会拒绝，分片目录在索引移除后仍在，是持久证据。
- **声明键不能靠改元数据伪造**：`is_declaration_key` 覆盖的键不可编辑，声明列也不能 replace 整个元数据映射，必须 drop 再 declare。
- **直接投影 blob 继承语义**：`projected_blob_field` 让新列继承 blob v2 语义，`without_declarations` 只清声明键、保留描述性元数据。
- **输入列在声明期固定**：`INPUTS_META_KEY` 是 JSON 数组，刷新规划直接消费它，不按表达式重新解析。
- **建表数据流也走统一准入**：`admit_create_source` 拒绝计算列带值的批次，声明与写值两条通道从源头分离。
- **自动刷新选项要配声明**：只有 options 没有计算列或 Function 会报错，total_* 资源预算还要求至少一个 Function 声明。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/computed_columns.rs` | `COMPUTED_COLUMN_META_KEY` / `KIND_META_KEY` / `EXPRESSION_META_KEY` / `INPUTS_META_KEY` | 字段元数据的声明键布局 |
| `rust/lancedb/src/table/computed_columns.rs` | `ComputedColumnKind` / `ComputedColumn` / `Unrecognized` | 三种种类与读回结构 |
| `rust/lancedb/src/table/computed_columns.rs` | `plan_declarations` / `bind` / `projected_blob_field` / `declare` | 表达式绑定、blob 投影与全空 transform |
| `rust/lancedb/src/table/computed_columns.rs` | `FUNCTION_BINDINGS_META_KEY` / `FUNCTION_BINDINGS_VERSION` / `admit_create_source` | 绑定信封与建表准入 |
| `rust/lancedb/src/table/schema_evolution.rs` | `execute_declare` / `commit_add_columns` | 声明准入、RTE 拒绝与提交 |
| `rust/lancedb/src/table/add_columns.rs` | `AddColumnsBuilder` / `computed` / `function` / `execute` | 公开入口与互斥分派 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Apache Arrow Field 元数据文档](https://arrow.apache.org/docs/python/generated/pyarrow.Field.html)

## 与主核 / AI 的关系

计算列声明把「列的定义」做成 schema 里可自描述、可版本化的元数据规则，与主核 `engine/db/` 里生成列与视图定义的存储思路同构：定义与数据分离，读方靠 catalog 还原语义。差别在于这里把规则的完整编码放进字段元数据，并通过 non-exhaustive kind 显式处理版本兼容。

对 AI 工程而言有四个要点：给大表加派生列优先声明而不是重算；把声明与刷新当作两个版本阶段来理解；把声明键视为不可编辑、只能 drop 再 declare；消费 schema 时遇到未知 kind 要显式处理而不是当普通列。把「声明键 + 种类 + 输入清单 + 绑定版本」显式建模，agent 才能在只靠 schema 的情况下还原一列的含义，并安全地安排刷新。
