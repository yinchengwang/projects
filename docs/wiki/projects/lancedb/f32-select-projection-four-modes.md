---
project: lancedb
feature: select-projection-four-modes
title: select 投影四态：全列、列名、动态列与表达式的取舍
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [Select, expr_projection, select, QueryBase, with_row_id]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner, convert_to_namespace_query, enrich_lance_field_not_found]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [unsupported]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_query_params]
---

# select 投影四态：全列、列名、动态列与表达式的取舍

## 先讲个场景

一张 1024 维的文档表，每行除了向量还有正文和几十个元数据列。检索命中十行，应用只需要每行的标识和标题，却默认拿回了全部列——向量列一个就够可观的。`select` 就是解决这件事的旋钮。但只用「取哪几列」来理解它还不够：这里还能把 `id` 改名成 `id2`、直接要求「把 `a + b` 的结果当作 `combined` 列返回」、或者用 Rust 原生算子拼表达式。这四种写法都挂在同一个 `Select` 枚举上，各自对应 Lance 扫描器不同的入口；哪一种被服务端下推支持、哪一条会被 RTE 写层拒绝，代码里都有明确的分岔。理解四态的差异，才算真正会用投影。举两个容易踩的细节：投影后结果 schema 里不再有未被列出的列，哪怕下游曾经能按名取到它；`Dynamic` 与 `Expr` 在服务端下推路径上待遇并不相同，一个被明确拒绝，一个被改成 SQL 文本后放行。下面把请求字段、四条下推分支和每次调用前后的数据形态逐一拆开。

<figure class="wiki-viz" data-viz="lancedb-select-projection-modes-matrix" data-kind="matrix-grid" data-title="四种投影取值与可用表达式能力的对应矩阵"></figure>

## 一句话职责

`Select` 是一个四变体枚举，`QueryBase::select(self, selection)` 把它放进 `self.request.select`，由此决定本次查询从存储读取哪些列、以什么名字和顺序、是否计算新值，以及客户端是只发列名还是发一组「输出名 → 表达式」变换。

## 机制是什么

### 四态由同一个枚举承载

接口文档 `QueryBase::select` 把用途写得很清楚：默认返回表的所有列，但这对延迟影响很大；LanceDB 用列存存储，因此可以让 I/O 精确对齐到所需的列；同时可以用它基于已有列创建「动态」列，正如 SQL 的 SELECT 子句能写 `a + b` 那样。枚举本身有四个变体：`All`「选取全部非系统列」，`Columns(Vec<String>)`「选取给定的列」，`Dynamic(Vec<(String, String)>)`「允许动态列计算的第一项为新列名、第二项为求值 SQL」，`Expr(Vec<(String, datafusion_expr::Expr)>)`「使用类型安全 DataFusion 表达式的动态列」。

### 三种构造函数只是便捷拼装

`Select` 上并列提供 `columns`、`dynamic`、`expr_projection` 三个静态方法，参数都是 `&[(impl AsRef<str>, …)]` 切片，内部用 `map` 逐个转成 `String` 或克隆表达式，返回对应变体。它们没有隐藏逻辑，等价于手写 `Select::Columns(vec![…])` 等。`expr_projection` 的参数类型 `&[(impl AsRef<str>, datafusion_expr::Expr)]` 正好说明：`Expr` 变体的第一元素是输出列名，第二元素是 `datafusion_expr::Expr`，不是 SQL 文本。对 `Dynamic`，文档举的等价 SQL 是 `SELECT a + b AS combined, c`，对应 `&[("combined", "a + b"), ("c", "c")]`。

### 默认值是 All

`QueryRequest` 的默认构造把 `select` 设为 `Select::All`。所以一个不带 `select` 的查询会返回全部用户列，不会自动省略向量列或正文列。字段文档提醒：这总是比只选所需列慢。`All` 返回的是「非系统」列：`_rowid` 是系统列，不在 `All` 的结果中，要它必须用 `with_row_id()` 追加，或者显式把 `_rowid` 放进投影列表——`reader.rs` 的 `has_row_id` 那条注释专门点出了这一点。

### 列顺序总是调用方给的顺序

`QueryBase::select` 的文档用一句强保证收尾："Columns will always be returned in the order given, even if that order is different than the order used when adding the data."。这不仅适用于 `Columns`，也适用于 `Dynamic` 与 `Expr`：`Select::dynamic(&[("id2", "id * 2"), ("id", "id")])` 的输出 schema 是 `id2` 在前、`id` 在后，与源表或添加数据的顺序无关。测试 `test_select_with_transform` 用 `query.output_schema()` 断言了恰好的两个字段与顺序。

<figure class="wiki-viz" data-viz="lancedb-select-projection-modes-schema" data-kind="struct-layout" data-title="投影结果 schema 的字段布局"></figure>

### 非 All 变体的输出是「投影说了算」

当查询不是 `All` 时，下游能看到哪些列、叫什么名字、什么类型、什么顺序，完全取决于投影列表：`Columns` 列名原样保留，没有别名的概念；`Dynamic` 留下列表里写的目标列名（如 `id2`），原名只在被显式列出时存在；`Expr` 的列名来自每个元组的第一个字符串。测试断言两种表达式投影的输出字段可为空（`true`）。下游若按「源表一定有 `vector` 或 `body` 列」去取名，遇到只选 `id` 的投影就会失败——这是调用方错误的假设，不是投影出错。

<figure class="wiki-viz" data-viz="lancedb-select-projection-modes-width" data-kind="state-diff" data-title="投影前后行宽与返回列数的差异"></figure>

## 数据结构长什么样

### 枚举定义

```
pub enum Select {
    All,
    Columns(Vec<String>),
    Dynamic(Vec<(String, String)>),
    Expr(Vec<(String, datafusion_expr::Expr)>),
}
```

`Select` 派生了 `Debug` 与 `Clone`。`Vec` 中的 `String` 说明 `All` 无负载，`Columns` 只有名字列表，`Dynamic` 是字符串对列表，`Expr` 是对带表达式树的列表。它挂在 `QueryRequest.select`，被 `VectorQueryRequest.base` 间接共享，因此普通扫描、向量检索、全文查询、混合检索两路的请求里都是同一个字段。

### 三种构造的空类型参数

`Select::columns(columns: &[impl AsRef<str>]) -> Self`、`Select::dynamic(columns: &[(impl AsRef<str>, impl AsRef<str>)]) -> Self`、`Select::expr_projection(columns: &[(impl AsRef<str>, datafusion_expr::Expr)]) -> Self`：前两者接受任何可借成字符串切片的类型（`&str`、`String` 等），第三个把第二元素固定为 `Expr`，不能误传字符串。`expr_projection` 的名字明示「类型化表达式投影」，与 `Dynamic` 的原始字符串形成对照。

### 与行号相关的特殊名字

`with_row_id()` 只把 `request.with_row_id` 置真，输出多出的元数据列名叫 `_rowid`（由 `ROW_ID` 常量定义）。`take_row_ids` 路径（`prepare_take_lookup`）对四种投影做了特殊处理：在 `Columns` 里显式写的 `ROW_ID` 会被临时移除再按 `with_row_id` 规则重新追加到末尾；在 `Dynamic` / `Expr` 里若把输出别名写成 `_rowid`，内部先改成占位别名 `__lancedb_take_row_id`，避免与真实的元数据行号混淆，查找结束后由 `output_projection` 还原成调用方的预期列。这说明 `_rowid` 这个名字在宿主侧有特殊地位，不应被当作普通列名使用。

### 命名空间协议翻译时的数据结构

除枚举自身外，投影涉及的第二个数据形态是元组列表。`Expr` 的元组第一项 `String` 是给人看的输出名，第二项 `datafusion_expr::Expr` 是给编译器看的表达式树；在 `convert_to_namespace_query` 里它被逐元素映射成 `(String, String)` 再装入协议字段。`Columns` 的列表则是扁平的 `Vec<String>`，没有别名映射。`Dynamic` 在命名空间协议中没有对应槽位，因此整个变体不可翻译。最后，结果批次中的每一列都是一个 Arrow 字段：名字、数据类型与可空性共同决定下游取值，投影列表决定这些字段的排列。以 `Select::dynamic(&[("id2", "id * 2"), ("id", "id")])` 为例，传给扫描器的变换列表就是两个字符串对，第一个负责生产新的计算列，第二个把原本的 `id` 原样作为别名保留，因此最终结果里 `id` 一列仍然存在，只是位置取决于调用方给出的先后。若改为 `Select::columns(&["id"])`，则列表只有一个名字没有变换语义，可空性等字段属性继承自源列。服务端那侧存的是 SQL 文本，返回值则重新经过 Arrow 序列化，字段布局由服务端按其表 schema 与投影拼接。

### 可空性与别名的类型提示

测试对两种表达式投影都断言结果字段为 `Int32` 且可空。这意味着表达式运算的结果不会因为源列非空或表达式含常量就自动变成不可空；下游解包时仍要处理空值分支。对于只列名的 `Columns`，字段的类型与可空性沿用源 schema，没有额外推断。所有这些差异都体现在返回批次的 `Schema` 上，最终可供调用方用 `output_schema` 事先检查。

### 命名空间协议翻译时的数据结构

`convert_to_namespace_query` 把 `Select` 翻译成服务端 `QueryTableRequestColumns`：`All` 时该字段为 `None`；`Columns(cols)` 时 `column_names: Some(cols.clone())`、`column_aliases: None`；`Expr(pairs)` 时先逐项 `expr_to_sql_string`，得 `Vec<(String, String)>`，放进 `column_aliases`，而 `column_names: None`；`Dynamic` 直接返回 `Error::NotSupported`。远端 `apply_query_params` 的 JSON 体里则把 `Columns` 序列化成 `columns` 字符串数组，`Dynamic` 与 `Expr` 及三者中的非 `All` 都写成字符串到 SQL 的映射对象。

## 怎么实现的

### 构建器只写入一个字段

`QueryBase` 定义了 `select(self, selection: Select) -> Self`。`Query`、`VectorQuery` 等可执行查询类型通过 `HasQuery` 取得 `mut_query()`；具体实现只有 `self.request.select = selection; self`（特征对象默认实现一侧同理），不校验列名、不编译 SQL。`select` 可多次调用，后写覆盖前写——它是赋值而不是追加。`QueryBase` 还带 `with_row_id`，把 `with_row_id` 置真，是 `All` 之外的独立开关。

### configure_scanner 的四路 match

本地嵌入式路径里，投影在 `configure_scanner` 中下推给 Lance 的 `Scanner`，位于 `scanner.prefilter(...)` 之后、`with_row_id` 之前：

```
match query.base.select {
    Select::Columns(ref columns) => { scanner.project(columns.as_slice())?; }
    Select::Dynamic(ref select_with_transform) => {
        scanner.project_with_transform(select_with_transform.as_slice())?;
    }
    Select::Expr(ref expr_pairs) => {
        let sql_pairs: crate::Result<Vec<(String, String)>> = expr_pairs
            .iter()
            .map(|(name, expr)| expr_to_sql_string(expr).map(|sql| (name.clone(), sql)))
            .collect();
        scanner.project_with_transform(sql_pairs?.as_slice())?;
    }
    Select::All => {}
}
```

四路里只有 `All` 是空操作。`Columns` 直接传名字切片。`Dynamic` 原样传列表，其中 SQL 字符串由 Lance 侧解析。`Expr` 先用发包的 `expr_to_sql_string` 逐项转成 SQL 字符串；任一项失败，`collect` 得到 `Err`，`?` 使整个 `configure_scanner` 提前返回错误，扫描器完全不会建立。

### Expr 的类型安全在哪里兑现

`Expr` 的价值是 Rust 类型系统在构造表达式树时检查列引用和算子类型（通过 `crate::expr::{col, lit}` 等帮手），从而在本地计划前就在客户端拦住拼错的列名之类错误。但 Rust 的 `datafusion_expr::Expr` 并不直接交给 Lance；`Select` 文档写明：「对服务端查询，表达式会被自动序列化为 SQL 字符串，与 `Select::Dynamic` 一样」。本地路径也一样要序列化。所以类型安全止于「构造到发送」这一段；序列化之后执行器只看到 SQL 文本。本页不展开 SQL 生成器对每种算子的重写细节，那也是宿主依赖的一部分。

### 名字一圈都找不到时的错误增强

`create_scanner_plan` 调用 `scanner.create_plan()`，若 Lance 报错就先过 `enrich_lance_field_not_found`：从错误链里找 `DataFusionError::SchemaError` 的 `FieldNotFound`，取出 `Column` 交给 `field_not_found_error`。它用 `leaf_field_paths` 遍历 schema 的叶子字段，构造「Schema error: No field named XX. Valid fields are …」，每个字段用反引号包裹并把反引号翻倍，源码注释解释：裸的小写字段名如 `true` 会被解析成表达式而非标识符，反引号在本地 SQL 解析器中能保住原名。返回的是专门的 `Error::FieldNotFound`，带 `name` 与源错误。于是对 `Dynamic` / `Expr` 表达式引用了不存在组合的列时，错误会列出合法的叶子路径，而不是只说缺个字段。嵌套 struct 的子字段也覆盖——`visit` 递归展开 `DataType::Struct`，空名字的段被跳过，因为本地计划器无法寻址。

### 服务端下推：Columns 与 Expr 能去，Dynamic 不能

`convert_to_namespace_query` 中 `AnyQuery::VectorQuery(vq)` 与 `AnyQuery::Query(q)` 两个分支各自匹配 `select`：`All` → `columns: None`；`Columns(cols)` → `column_names: Some(cols.clone()), column_aliases: None`；`Dynamic(_)` → 返回 `Error::NotSupported`，向量查询一侧的消息是 "Dynamic column selection is not supported for server-side queries"，普通查询一侧是 "Dynamic columns are not supported for server-side query"；`Expr(pairs)` → 用 `expr_to_sql_string` 转成 `column_aliases: Some(sql_pairs…)`。所以带 `Expr` 投影的查询可以下推服务端，而 `Dynamic` 会在翻译阶段被拒。注意 `can_execute_namespace_query` 的语义是因故不本地就下推；这里 `Dynamic` 是直接报错，而不是回退到本地执行。

### 远端 HTTP 的表示

`RemoteTable::apply_query_params` 里 `match &params.select` 处理 JSON 请求体：`All` 不写字段；`Columns` 写 `body["columns"]` 为字符串数组；`Dynamic` 把元组用 `serde_json::Map::from_iter` 组装成对象，注释说必须启用 `serde_json` 的 `preserve_order` 特性才能保住调用方的别名顺序；`Expr` 逐项 `expr_to_sql_string` 后走同样以别名为键、SQL 为值的对象。远端表路径因此与命名空间路径不同：`Dynamic` 在这里被允许发给服务端。两个路径的差异是真实的，使用带命名空间下推的 `LanceNamespaceDatabase` 时需要特别留意。

### RTE 写层的拒绝与 LSM 的真实范围

`table/query/lsm.rs` 的校验函数里：`match &query.base.select { Select::All | Select::Columns(_) => {}, Select::Dynamic(_) | Select::Expr(_) => return unsupported("dynamic column projection") }`——`Dynamic` 与 `Expr` 在 RTE 写层扫描上都因 "dynamic column projection" 被拒。源码把 `Dynamic` 字符串形式也归在「动态列投影」这个错误下；把它传进去即便内容只是改名也会被拒绝。表带 RTE 写规格时并非一定走 LSM，可以 `use_rte(false)` 显式读基准表，那就不会命中这条限制。

### Dynamic 与 Expr 在行号投影上的路径

`TakeQuery::request_with_row_offset`（按 offset 取行）与 `prepare_take_lookup`（按行号取行）分别对四种变体做适配。前者面对 `All` 时把 schema 全部列名拷贝成 `Columns` 并附加 `_rowoffset`；面对 `Columns` 时若不含 `_rowoffset` 则 push 进去；面对 `Dynamic` 时在列表末尾追加内部名生成的 `("__lancedb_take_row_offset", "_rowoffset")`，如果调用方列里已有这个名字就不断加下划线直到不撞名；`Expr` 同理追加 `(internal_name, col(ROW_OFFSET))`。这说明表达式投影列表能容纳宿主自己塞进去的额外列，且名字冲突被系统性避开。

### 文档测试里给出的两种写法等价

`test_select_with_transform` 与 `test_select_with_expr_projection` 是对照测试。前者 SQL 写法是 `&[("id2", "id * 2"), ("id", "id")]`，后者用 `Select::expr_projection(&[("id2", col("id") * lit(2)), ("id", col("id"))])`。两者都断言 `output_schema` 等于 `[id2 Int32 nullable, id Int32 nullable]`，断言批次 `num_columns() == 2`，断言每行 `id * 2 == id2`。另有测试 `table/query.rs` 中用 `Select::dynamic(&[("aliased_distance", "_distance")])` 重命名向量检索自动投影出的距离列，并验证别名值与公开比例尺上的 `_distance` 一致。

### 与混合检索和 WAL 融合的交互

`wal_fusion.rs` 里对 `Select` 的匹配：`All` 时返回空列表不去补列；`Columns` 只取字符串集合；`Dynamic` 与 `Expr` 通过元组的 `name` 确定已有输出列，缺的会补成 `(pk, pk)` 这样的原样列或对应表达式，确保融合需要的主键列仍在投影里。`create_take_plan` 在有 `output_projection` 时把输出再包一层 `ProjectionExec`，用 `physical_col` 查列、按 `(input, output)` 名映射；注意它能处理「别名重名」的场景，以上测试用例 `dynamic_alias` 与 `expr_alias` 就覆盖了 `_rowid` 改名。

## 一次操作里数据怎么变

### 起点：默认请求

`table.query()` 或 `table.vector_search(...)` 构造出的请求中 `select = Select::All`、`with_row_id = false`。执行时 `configure_scanner` 的投影 match 走空操作，扫描器保留全部非系统列。结果批次的 schema 是源表的用户列全集；若表有向量列，向量列此时按固定大小列表整列随行返回，正文列也完整返回，它们都是默认投影的附带成本。这一默认值来自 `QueryRequest::default` 对结构体逐字段的初始化，而不是扫描器临时决定读取范围；所以仅改执行选项不会改变投影。

### 改为窄投影

调用 `.select(Select::columns(&["body", "id"]))`。`select` 把字段直接替换为 `Columns(vec!["body","id"])`，其余不变。`configure_scanner` 走 `scanner.project(&["body","id"])`；输出 schema 变成两个字段，顺序为 `body`、`id`，`vector` 不在结果里。若此前用了 `with_row_id()`，扫描器仍会在投影后追加 `_rowid`。若随后把请求翻译给声明了 `QueryTable` 能力的命名空间服务端，`columns` 中是 `column_names: Some([body, id])` 而 `column_aliases: None`；服务端按名读取同样两列。

### 改用动态投影

`.select(Select::dynamic(&[("id2", "id * 2"), ("id", "id")]))` 后，字段变成 `Dynamic(SQL 字符串对)`。`configure_scanner` 调 `scanner.project_with_transform`，把字符串对交给 Lance。`test_select_with_transform` 中批次有 2 列且逐行 `id2 = id * 2`。若在远端 `RemoteTable` 发送，JSON `body["columns"]` 成为以 `id2`、`id` 为键的对象；若在启用下推的命名空间连接上，会在 `convert_to_namespace_query` 返回错误。

### 改用类型化表达式

`.select(Select::expr_projection(&[("id2", col("id") * lit(2)), ("id", col("id"))]))` 后，字段变成 `Expr`。`configure_scanner` 逐项调用 `expr_to_sql_string`，生成 `Vec<(String,String)>`，再走同一 `project_with_transform`。返回的两列与 Dynamic 版本同名同值。如果表达式引用了不存在的列，就会在 `scanner.create_plan` 处报错并被 `enrich_lance_field_not_found` 包装成带合法叶子路径的 `FieldNotFound`。在命名空间下推路径中，`convert_to_namespace_query` 同样先转换表达式，再把各对送入 `column_aliases`；转换失败时整个请求在构造阶段就返回错误，不会到达服务端。

### 在 RTE 写层上执行时

若表的 `use_rte` 未设且带 RTE 写规格，`create_plan` 改走 `lsm::create_lsm_plan`。投影是 `Dynamic` 或 `Expr` 时校验失败，返回不支持的 "dynamic column projection"；`All` 与 `Columns` 通过。调用方设 `use_rte(false)` 可回退到基准表，不命中这条，但不会读到尚未收敛的 RTE 写入。

### 同一查询改为 `select` 重置再执行

同一个 Query 对象可重复调 `select`：最后一次覆盖前一次，不累加。若先 `.select(Columns(["id"]))` 再 `.select(All)`，最终请求是 `All`，恢复全列。

## 关键取舍

### 为什么不用一种「列名 + 表达式」统一写法

`Columns` 最简单，服务端协议、RTE 写层、目录下推都原生支持，但它表达不了计算列。`Dynamic` 用 SQL 字符串，表达力强且服务端 HTTP 路径都认；但服务端 SDK 的 `LanceNamespaceDatabase` 下推不支持它，RTE 写层也拒绝。`Expr` 用 Rust 类型安全替代字符串，解释了为什么要和 `Dynamic` 并存；再到执行层它又必须序列化为 SQL，不是独立执行路径。保留四种形态是为了让每条路径都可翻译或明确拒绝，而不是硬塞进一个万能变体。

### Columns 是最省传输的写法

docstring 把「只选需要的列」称为最佳实践。从 `configure_scanner` 可以看到 `All` 不走任何投影，`Columns` 才走 `scanner.project`。`Dynamic` 可以只引用 `id` 却返回计算出来的 `id2`，多了一列。示例里每行载荷从示意 56 字节降到只取 `id` 时的 4 字节是示意性量级，用来理解比例；本仓代码不做自适应挑列，调用方要自己说明所需列。

### 不兼容时不静默降级

`Dynamic` 在命名空间下推路径直接 `NotSupported`，在 RTE 写层校验直接失败；宿主没有偷偷把它翻译成 `Expr` 或回退到全表再在客户端投影。这种显式失败的代价是用户要改写查询，换来实现路径语义的一致与可预测。

### 服务端和本地各自表达不同

同一 `Select` 在嵌入式路径交给 `Scanner` 的方法，在命名空间转换里交给 `QueryTableRequestColumns` 结构，在远端 HTTP 路径又交给 JSON。`Expr` 在两端都需要转 SQL 字符串；`Dynamic` 在远端可用、在命名空间下推报错。这个不一致是源码的现状，调用前应知道自己落在哪条路径。路径选择由表连接类型、`NamespaceClientPushdownOperation` 能力与 `can_execute_namespace_query` 决定。

## 边界与常见误解

- **`All` 不含 `_rowid`**：它是系统列，要它调用 `with_row_id()` 或显式加入投影列表；`reader.rs` 注释写的是 "`_rowid` is a system column and is not included in `Select::All`"。
- **`Expr` 的「类型安全」不等于执行期仍用 Rust 表达式**：`configure_scanner` 和命名空间转换都用 `expr_to_sql_string` 转成 SQL。类型检查发生在构造与序列化之前，序列化错误会让整个查询直接返回错误。
- **命名空间下推不支持 `Dynamic`**：`convert_to_namespace_query` 对两种查询形态都会返回 `NotSupported`。`Expr` 被支持，`Columns` 与 `All` 也被支持。远端 `RemoteTable` 的 `apply_query_params` 则把 `Dynamic` 序列化成 JSON 对象，两条路径行为不同，不是笔误。
- **RTE 写层拒绝 `Dynamic` 与 `Expr`**：`lsm.rs` 的报错文本是 "dynamic column projection"；表有 RTE 写规格且未设 `use_rte(false)` 时读查询会被 LSM 接管，带这两种投影就失败。
- **投影是覆盖而非追加**：同一个 QueryBuilder 多次 `select` 只有最后一次生效；`with_row_id` 是独立开关。
- **输出列顺序与名字以投影为准**：不是源表顺序，未列出的列不存在于结果里；按源表列名去取被投影掉或改名的列会失败。`Dynamic`/`Expr` 表达式的求值结果列名取决于元组第一项。
- **`_rowid` 不可随意用作动态列或表达式的别名**：在按行号取行（take）路径上，宿主会临时改别名以防被误认为真实行号；用普通集合枚举名做自己列名时最好避开系统列前缀的语义。
- **列缺失的错误经过增强**：`scanner.create_plan` 的字段缺失会经 `enrich_lance_field_not_found` 变为 `Error::FieldNotFound` 并列出用反引号包裹的合法叶子路径，但它仍是错误，不是空结果。
- **只到交接处为止**：`scanner.project`、`scanner.project_with_transform`、`Scanner::create_plan` 内部如何读取列块、SQL 表达式如何执行都在 git 依赖的 Lance 内核里；本页仅描述宿主侧的类型、调用与错误处理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `Select` / `expr_projection` / `select` / `QueryBase` / `with_row_id` | 四态枚举、构造函数、写请求字段的入口 |
| `rust/lancedb/src/table/query.rs` | `configure_scanner` / `convert_to_namespace_query` / `enrich_lance_field_not_found` | 本地四处下推、命名空间翻译差异、字段缺失错误增强 |
| `rust/lancedb/src/table/query/lsm.rs` | `unsupported` | RTE 写层对动态投影的拒绝 |
| `rust/lancedb/src/remote/table.rs` | `apply_query_params` | 远端 JSON 请求体中的四态表示 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [DataFusion 官方文档](https://datafusion.apache.org/)

## 与主核 / AI 的关系

主核查询层里「取哪些列」通常是优化器按代价算出来的投影下推；LanceDB 把它做成了调用方显式可控的四种形态，并把部分高级表达放在 SQL 执行器之上。对 AI 工程最直接的启发是：检索召回十行时永远先想「我到底要哪几列」，用 `Select::columns` 把向量列和正文列挡在传输之外；需要在结果里直接算标题长度、下采样或别名分数时才上 `Dynamic` 或 `Expr`。同时三份清单要记住：服务端命名空间下推只认 `All`/`Columns`/`Expr`，RTE 写层只认前两种，`All` 不含 `_rowid`。把投影形态当作查询协议的一部分来设计，而不是事后裁剪，才能让性能、兼容性与迁移成本都可预测。
