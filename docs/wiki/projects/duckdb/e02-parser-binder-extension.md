---
project: duckdb
feature: parser-binder-extension
title: SQL 解析、绑定与扩展装载
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/parser/parser.hpp
    symbols: [Parser, ParseQuery, Tokenize, KeywordList]
  - path: src/parser/parser.cpp
    symbols: [Parser, ParseQuery, ParseTopLevelStatement]
  - path: src/include/duckdb/planner/binder.hpp
    symbols: [Binder, Bind, BindSelectNode]
  - path: src/include/duckdb/main/extension/extension_loader.hpp
    symbols: [ExtensionLoader, RegisterFunction, UseDedicatedSchemaForExtension]
---
<figure class="wiki-viz" data-viz="duckdb-e02-parser-binder-extension" data-kind="flow-chart" data-title="SQL 解析、绑定与扩展装载：Parser、Binder 与 ExtensionLoader"></figure>

## 一句话职责


`Parser` 把 SQL 文本解析成 `SQLStatement`，`Binder` 把名字与类型绑定到目录对象，`ExtensionLoader` 让扩展把函数与 schema 注入这个体系。

DuckDB 把「文本到可优化计划」分成两站：Parser 只看 SQL 文法，把文本解析为 SQLStatement 语法树，不依赖目录或连接；Binder 按语句类型分派 Bind 重载，查 CatalogSet 解析表名、列名、函数名，做类型检查与函数重载分派，用 BeginSubqueryBind/FinishSubqueryBind 维护子查询作用域，产出带具体类型与目录引用的 BoundStatement；ExtensionLoader::RegisterFunction 把扩展函数注册进同一目录。

## 先讲个场景

你写下一条 SQL 文本：`SELECT upper(name) FROM users WHERE id = 3`。数据库要把它变成可执行的东西，中间要过两站。

第一站是**解析**：把字符流切成词（关键字、标识符、数字、标点），再按 SQL 语法把词组织成一棵语法树——`SelectStatement` 下面挂着一个 `SelectNode`，里面有投影列表、FROM 的表、WHERE 的表达式。解析器只看语法，不看数据库里有没有 `users` 这张表、有没有 `upper` 这个函数、`id` 是整数还是字符串；所以它可以脱离数据库单独运行，编辑器可以拿它来做语法高亮和「这条语句写完了没有」的判断。

第二站是**绑定**：语法树上的名字要被解析成真正的东西。`users` 要解析成目录里的一个表条目，`id` 要解析成这张表的某一列，`upper` 要解析成目录里的一个函数集，再从它的重载里按实参类型挑出 `upper(VARCHAR)` 那一个。结果是一棵「逻辑计划」：每个节点都带着具体类型与对目录对象的引用。绑定通过之后，优化器才在它上面做规则改写，最后交给计划器生成物理执行计划。扩展注册的函数与内建函数走的是同一条目录与绑定路径，所以扩展对 SQL 来说与内建没有区别。

## 数据结构长什么样


### `Parser` 的状态与接口

`class Parser`（`src/include/duckdb/parser/parser.hpp`）中注释写着「The parsed SQL statements from an invocation to ParseQuery」，即 `vector<unique_ptr<SQLStatement>> statements`。接口有：`void ParseQuery(const string &query)`、`unique_ptr<SQLStatement> ParseTopLevelStatement(TokenIterator &token_iterator, const string &query)`、`bool IsQueryComplete(const string &query)`、`static vector<SimplifiedToken> Tokenize(const string &query)`、`static vector<ParserKeyword> KeywordList()`、`static bool IsKeyword(const string &keyword)`、`static Parser GetBuiltinParser()`。

### `Binder` 的类型与入口

`class Binder : public enable_shared_from_this<Binder>`（`planner/binder.hpp`）。它持有 `ClientContext &context`、`Binder *parent`（外层作用域）、`Catalog &catalog`、`BinderType binder_type`（`REGULAR_BINDER` / `VIEW_BINDER`）、CTE 绑定表、参数绑定信息等。公开的 `Bind` 重载分两类：语句类（`Bind(SQLStatement&)`、`Bind(QueryNode&)`、`Bind(SelectStatement&)`、`Bind(InsertStatement&)`、`Bind(CopyStatement&, CopyToType)` 等二十多个）与表引用类（`Bind(BaseTableRef&)`、`Bind(JoinRef&)`、`Bind(SubqueryRef&)`、`Bind(TableFunctionRef&)`、`Bind(ExpressionListRef&)` 等）。`BindSelectNode(SelectNode&, BoundStatement from_table)` 处理 SELECT 的投影/WHERE/GROUP BY/HAVING；`BeginSubqueryBind`/`FinishSubqueryBind` 管理子查询作用域。

### `ExtensionLoader`

`class ExtensionLoader`（`main/extension/extension_loader.hpp`）：构造函数接受 `ExtensionActiveLoad`；方法 `SetDescription`、`UseDedicatedSchemaForExtension(const Identifier &)` 与无参版本、`AddSchemaToSearchPath(const Identifier &)`，以及一组 `RegisterFunction` 重载：`ScalarFunction`、`ScalarFunctionSet`、`CreateScalarFunctionInfo`、`AggregateFunction`、`AggregateFunctionSet`、`CreateAggregateFunctionInfo`、`WindowFunction`、`TableFunction`、`TableFunctionSet`、`PragmaFunction`、`CreateSecretFunction`、`CopyFunction`、`CreateMacroInfo &` 等。文件末尾注释给出了扩展注册的示例：`loader.RegisterFunction(...);`。

### 语法树上的节点长什么样

解析产出的语法树是一组树形节点。最外层是一条语句对象，它的种类字段说明这是查询、插入、删除、建表还是其它；每种语句有自己的子结构：查询语句下面挂着 SELECT 节点，里面依次有投影列表（表达式树）、来源表（表引用树，可以是基表、连接、子查询、表函数或值列表）、过滤条件、分组键与分组集合、having 条件、去重标志、排序项、限制与偏移。表达式树上的节点分别代表列引用、常量、函数或运算符调用、比较、布尔连接、类型转换、子查询、窗口函数等；表引用树上的节点分别代表基表（带 schema 限定名与别名）、连接（类型加左右子树与连接条件）、子查询（带别名）等。语法树的节点只记名字与结构，不记类型、不记它指向目录里的哪个对象——这正是它不依赖数据库状态的原因。

### 绑定后的节点和语法树差在哪

绑定产出的节点仍是树，但节点上多了在语法树上没有的东西。表达式节点多了它的返回类型以及它所依赖的列来自哪里的绑定编号（表索引加列下标）；列引用节点被替换成了对具体列编号的引用，名字只在别名等信息里保留；表引用被替换成了带目录条目、带列类型与列绑定的扫描节点；函数调用被替换成携带选定函数对象（指向目录里那个重载）的节点。每个节点还有它估计的输出列数、列名与类型列表。因此绑定产物与语法树长得相似，实际上每个节点都已经被「坐实」：不再需要查目录、不再需要推断类型，优化器可以直接对它做算术。

## 机制是什么


DuckDB 把「文本 → 可优化计划」拆成解析与绑定两个阶段。`Parser` 提供 `ParseQuery(const string&)` 填充语句列表，`ParseTopLevelStatement(TokenIterator&, query)` 解析单条顶层语句，`Tokenize`/`KeywordList`/`IsKeyword` 暴露词法信息，`IsQueryComplete` 支持交互式客户端判断是否需要继续读输入。`Parser` 不接触目录与存储——这是它能被独立测试与复用的前提。

`Binder` 提供大量 `Bind` 重载：`Bind(SQLStatement&)`、`Bind(SelectStatement&)`、`Bind(InsertStatement&)`、`Bind(CopyStatement&, CopyToType)` 等，还有 `BindSelectNode(SelectNode&, BoundStatement from_table)`、`BeginSubqueryBind`/`FinishSubqueryBind` 处理作用域。绑定结果的类型是 `BoundStatement`；表达式层的类型检查交给 `ExpressionBinder`。**解析得到语法树，绑定得到带目录引用与具体类型的计划节点。**

`ExtensionLoader` 是扩展面：构造时接受 `ExtensionActiveLoad` 或 `(DatabaseInstance&, extension_name)`；提供 `SetDescription`、`UseDedicatedSchemaForExtension`、`AddSchemaToSearchPath`、`RegisterFunction(ScalarFunction/AggregateFunction/...)`。`RegisterFunction` 有多套重载，说明扩展可以直接注册函数对象或 `Create*FunctionInfo`。

### 为什么解析与绑定要分成两个组件

解析只依赖 SQL 文法和词法表，与数据库内容无关；绑定则必须查询目录（表、列、函数、类型）与执行事务可见性检查。把二者分开后：解析器可以被工具链单独调用（格式化、语法检查、高亮），绑定器可以在一个已经有连接与事务的会话里工作。更重要的是错误分类清晰：语法错误在解析期报告，名字/类型/重载错误在绑定期报告。如果合成一步，工具链要么必须打开数据库才能检查语法，要么绑定器要处理一堆「还没有目录」的分支。

## 怎么实现的



`Parser::ParseQuery` 的实现（`parser/parser.cpp`）调用底层 grammar/matcher，把词法 token 逐条转成 `SQLStatement`；`ParseTopLevelStatement` 供增量解析使用。`Parser::GetBuiltinParser()` 返回不依赖 `ClientContext` 的解析器，便于工具链单独做语法检查。

`Binder::Bind(SelectStatement&)` 是 `SELECT` 的入口，内部 `BindSelectNode` 负责 FROM/WHERE/GROUP BY 的绑定；子查询用 `BeginSubqueryBind(parent, binder)` / `FinishSubqueryBind()` 建立父子作用域链。绑定阶段会查 `CatalogSet` 解析表名与函数名，查函数集做重载分派——这也是为什么前面两篇（函数目录、优化器）必须排在绑定之后。

`ExtensionLoader::UseDedicatedSchemaForExtension` 有两个重载（带名字与无参），配合 `CreateSchema` 与 `AddSchemaToSearchPath`，让扩展的函数不污染默认 schema。`RegisterFunction` 最终构造 `CreateScalarFunctionInfo` 等对象并经目录注册，因此扩展函数的生命周期与内置函数一致：同一 `CatalogSet`、同一事务/undo 机制、同一绑定路径。

### 绑定语句的分派与作用域链

`Binder::Bind(SQLStatement &statement)` 是一个分派器：它读取语句的 `type`（`SelectStatement`、`InsertStatement`、`CopyStatement` 等）并调用对应的 `Bind` 重载。每个重载返回一个 `BoundStatement`，其 `plan` 是逻辑计划根节点（`LogicalOperator`），`types` 是输出列类型。SELECT 的绑定集中在 `BindSelectNode`：它按 SQL 子句的求值顺序绑定 FROM（生成基础表与连接）、WHERE（过滤）、GROUP BY 与聚合、HAVING、投影、DISTINCT、ORDER BY、LIMIT。子查询的绑定在 `BeginSubqueryBind(parent, binder)` 中把当前 Binder 设为新 Binder 的父级，`FinishSubqueryBind()` 恢复；这样表达式绑定器在查找列名时沿 `parent` 链向上查找，实现相关子查询的列引用。

### 表达式绑定器做什么

语句里的每个表达式都要经过表达式绑定器：它按表达式的语法种类分派，对列引用在作用域链里查列名和类型，对常量做字面量类型推断，对函数调用查目录函数集并选择重载、按需插入隐式转换，对运算符找对应的函数实现，对子查询触发一次子查询绑定并把结果类型带回来。它还负责「期望类型」的处理：当某个位置要求特定类型时（例如插入语句的列要求整数），表达式绑定器会尝试按这个目标类型来推断和转换。绑定过程中收集到的列引用会被记进语句的列绑定信息里，供上层做剪枝与重写；绑定失败的表达式抛出绑定错误。

### 扩展加载与目录注册的衔接

扩展在被加载时拿到一个加载器对象，它上面提供注册函数、描述、使用专用模式等接口。注册函数的重载按函数对象的种类区分，也接受「创建信息」对象这一层包装；无论哪一种，最终都是构造相应的目录条目并写入该模式对应的目录集合，得到与内建函数完全相同的登记结果。使用专用模式时，扩展先创建或指定一个以扩展命名的模式，之后注册的函数都落在该模式下，再把这个模式加入搜索路径（或让用户显式限定模式名调用），从而避免扩展函数与内建函数在同一模式下重名冲突。注册发生在扩展加载过程中，一旦加载失败则中断，已注册的部分照常受事务机制约束。

## 一次操作里数据怎么变



### `SELECT upper(name) FROM users WHERE id = 3` 的绑定过程

1. `Parser::ParseQuery` 产生 `SelectStatement`：`SelectNode.select_list` 为 `[FunctionExpression("upper", [ColumnRef("name")])]`，`from_table` 为 `BaseTableRef("users")`，`where_clause` 为 `ComparisonExpression(=, ColumnRef("id"), Constant(3))`。
2. `Binder::Bind(SelectStatement&)` → `BindSelectNode(stmt, from_table)`：先 `Bind(TableRef)` 绑定 `users`，查目录得表条目，生成 `LogicalGet`（带表的列类型与列绑定）。
3. 表达式绑定（`ExpressionBinder`）：`ColumnRef("name")` 解析到 `users` 的列，得到 `BoundColumnRefExpression`（带 `ColumnBinding(table_index, column_index)` 与类型）；`Constant(3)` 变成 `BoundConstantExpression`（类型 `INTEGER`）。
4. `upper(...)`：查目录函数集 → `GetFunctionByArguments` 在重载里选出 `upper(VARCHAR)`；若 `name` 不是 `VARCHAR` 则插入 `BoundCastExpression`。生成 `BoundFunctionExpression`，返回类型 `VARCHAR`。
5. `WHERE id = 3` 生成 `BoundComparisonExpression`；外层包上 `LogicalFilter`，投影生成 `LogicalProjection`。绑定结果是一个 `BoundStatement`（含 `plan` 与 `types`）。
6. 后续：优化器可能把 `id = 3` 下推到 `LogicalGet`（`FILTER_PUSHDOWN`）、按 `UNUSED_COLUMNS` 剪掉不需要的列；由于 `upper` 稳定且 `name` 不是常量，不会被常量折叠。

### 建表语句被绑定的情形

以 `CREATE TABLE t (id INTEGER, name VARCHAR)` 为例：解析器把它组织成一条建表语句，里面有序地放着每个列的定义（列名、类型、可选的约束与默认值）以及表名。绑定这条语句时，绑定器先解析目标表所在的模式、检查这个表名在当前模式下是否已经被占用，再把每个列定义中的类型名解析成数据库的实际类型对象（这一步同样要查目录，因为类型可以是别名类型或扩展注册的类型），把约束里的表达式也各自绑定一遍以检查其合法性。绑定结果是一个建表用的逻辑语句，携带解析好的列清单与模式引用。等执行阶段应用这条语句时，目录集合里就多出一个新的表条目，这就是为什么目录的变更与数据写入一样走同一套事务机制与撤销记录。

### 扩展函数从注册到能被调用的变化

扩展加载器拿到描述之后先按需建立专用模式并加入搜索路径；随后对扩展里定义的每个函数调用注册接口。以标量函数为例，扩展先构造一个函数对象（给它一个名字、一个签名列表里的一项、以及执行回调），再把它放进同名函数集，然后把函数集包装成目录条目写入该模式的目录集合。写入成功后，这个模式的名字下就多了一个函数条目；对之后的任何会话而言，绑定 `SELECT my_ext_fn(x)` 时按搜索路径找到该模式里的函数集，重载分派选出对应签名，生成带函数引用的表达式节点。整个过程没有另建「扩展函数表」：扩展函数与内建函数在同一目录、同一可见性规则之下，会话的事务快照也决定它何时能看到新注册的函数。

## 边界与常见误解


1. **「解析阶段就会检查表是否存在」——不会。** 解析只看语法；表名、列名、函数名的解析都在绑定阶段查目录完成，错误类型也分开（解析错误 vs 绑定错误）。
2. **「IsQueryComplete 表示这条 SQL 能执行」——不表示。** 它只判断语法上语句是否已完整（给交互式客户端决定要不要继续读输入），表名不存在之类的绑定问题它查不出来。
3. **「扩展函数有独立的查找路径」——没有。** 扩展通过 `ExtensionLoader::RegisterFunction` 把函数注册进同一个 `CatalogSet`，绑定与执行路径与内建函数完全一致。
4. **「扩展只能注册标量函数」——不止。** `RegisterFunction` 覆盖标量、聚合、窗口、表函数、PRAGMA、Secret、Copy、宏（`CreateMacroInfo`）等多种。
5. **「子查询是独立编译的」——不完全是。** 子查询通过 `BeginSubqueryBind` 建立带 `parent` 指针的子 Binder，能引用外层列（相关子查询）；绑定后转成相应的连接类算子（SEMI/ANTI/MARK 等）。
6. **「Parser 需要一个数据库连接」——不需要。** `GetBuiltinParser()` 返回不依赖 `ClientContext` 的解析器，工具链可单独使用。

7. **「SQL 里写了可选的位置参数也能绑定」——绑定器会按参数绑定信息记住哪些位置还需要在准备阶段填入值，执行前必须把这些位置补齐。** 这是预编译语句路径：绑定发生在填入实参之前，类型可能仍是待定的，由后续填入的值决定或再做一次检查。
8. **「绑定失败会让整个数据库状态受影响」——不会。** 绑定只读取目录、不产生任何存储写入（建表之类的写入在执行阶段才发生）；绑定失败只返回错误，数据库的目录与数据都不变。

## 关键取舍


**源码事实：** `src/include/duckdb/parser/parser.hpp` 声明 `ParseQuery`、`ParseTopLevelStatement`、`Tokenize`、`KeywordList`、`IsQueryComplete` 与 `GetBuiltinParser()`；`src/include/duckdb/planner/binder.hpp` 有 `Bind(SQLStatement&)`、`Bind(SelectStatement&)`、`BindSelectNode`、`BeginSubqueryBind`、`FinishSubqueryBind`；`src/include/duckdb/main/extension/extension_loader.hpp` 提供 `RegisterFunction` 多重载、`UseDedicatedSchemaForExtension`、`AddSchemaToSearchPath`。

**架构推论：** Parser 不依赖目录使语法检查可独立运行（`GetBuiltinParser()` 即证据）；Binder 用父子作用域链处理子查询，比把所有名字塞进一个 map 更贴近 SQL 语义。**扩展自带 schema** 避免函数名冲突，这是多扩展共存的关键。

**架构推论：** 绑定结果 `BoundStatement` 直接进入 `Planner::CreatePlan`，解析与计划之间没有中间 AST 序列化，减少一次转换。

**而有一处主核明显更强：SPI 与 COPY 的统一入口。** 主核 `src/spi/registry.c`、`table_opener.c` 与 `COPY` 路径让多模态数据（JSON/向量/图/时序）走同一注册与打开协议；DuckDB 的扩展 loader 更偏函数级注册，没有等价的 `COPY`/外部表能力注册表。

### 绑定时做多少事：早决议还是晚决议

DuckDB 选择在绑定期完成名字解析、类型推导、隐式转换插入与重载决议，之后优化器与执行器面对的是完全类型化的计划。好处是执行期没有任何名字查找、也没有重载分派；代价是绑定必须能看到目录的当前事务快照（DDL 与绑定的一致性），并且一个表达式的类型一旦绑定就不再改变（除了优化器改写插入显式转换）。另一种做法是执行期按值动态分派，灵活但会带来运行时开销与「类型错误在执行中途才暴露」的问题。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/parser/parser.hpp` | `Parser` | SQL 文本到语句树 |
| `src/parser/parser.cpp` | `ParseQuery` | 解析实现 |
| `src/include/duckdb/planner/binder.hpp` | `Binder` | 名字与类型绑定 |
| `src/include/duckdb/main/extension/extension_loader.hpp` | `ExtensionLoader` | 扩展函数/schema 注册 |

### 符号与文件对应

- `src/include/duckdb/parser/parser.hpp`、`src/parser/parser.cpp`：`Parser`、`ParseQuery`、`ParseTopLevelStatement`、`Tokenize`、`KeywordList`、`IsQueryComplete`、`GetBuiltinParser`。
- `src/include/duckdb/planner/binder.hpp`、`src/planner/binder.cpp`：`Binder`、各 `Bind` 重载、`BindSelectNode`、`BeginSubqueryBind`、`FinishSubqueryBind`、`BinderType`。
- `src/include/duckdb/planner/expression_binder.hpp`：`ExpressionBinder`（表达式类型推导与函数重载分派）。
- `src/include/duckdb/main/extension/extension_loader.hpp`：`ExtensionLoader`、`RegisterFunction`、`UseDedicatedSchemaForExtension`、`AddSchemaToSearchPath`。
- `src/include/duckdb/main/extension/extension_load.hpp`：`ExtensionActiveLoad`。

## 参考



- [DuckDB 源码：parser.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parser/parser.hpp)
- [DuckDB 源码：binder.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/binder.hpp)
- [DuckDB 源码：extension_loader.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/main/extension/extension_loader.hpp)
- [DuckDB 文档：扩展开发](https://duckdb.org/docs/extensions/overview)

- [DuckDB 文档：扩展开发（ExtensionLoader 与函数注册）](https://duckdb.org/docs/stable/extensions/extension_development)
- [DuckDB 源码：parser.cpp](https://github.com/duckdb/duckdb/blob/main/src/parser/parser.cpp)
- [DuckDB 源码：binder.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/binder.hpp)

- [DuckDB 文档：扩展开发与函数注册（ExtensionLoader）](https://duckdb.org/docs/stable/extensions/extension_development)
- [DuckDB 源码：parser.cpp](https://github.com/duckdb/duckdb/blob/main/src/parser/parser.cpp)
- [DuckDB 源码：binder.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/binder.hpp)

## 与主核 / AI 的关系

主核 `engine/db/` 的 SQL 前端是手写的：`src/query/exec_bind.c` 做语句绑定，`catalog.c` 提供 `catalog_find_table`/`catalog_table_cols`，`src/spi/table_opener.c` 统一外部表的打开。它没有独立的 AST 类型与解析阶段——词法、绑定、执行贴得较紧。DuckDB 把 `Parser`（语法树）、`Binder`（名字/类型绑定到目录）、`ExtensionLoader`（扩展注册）分成三类，扩展还能通过 `UseDedicatedSchemaForExtension` 自带 schema，避免函数名冲突。PG 的 `COPY` 与 SPI 提供统一外部数据入口，主核的 `src/spi/` 有类似意图但规模小得多。

**有一处主核明显更强：多模态统一入口。** 主核的 SPI 注册表让 JSON、向量、图、时序等模态通过同一 `AM_CAP_*` 协议接入，`COPY` 风格的数据导入也走这条路径；DuckDB 的 loader 更偏函数级注册，没有等价的多模态表入口注册面。这是「扩展生态」与「模态生态」的差别。

对 agent 工程最直接的价值有五条。其一，**输入解析要独立于执行**：`Parser::GetBuiltinParser()` 让语法检查可单独跑。其二，**作用域链要显式建**：`BeginSubqueryBind`/`FinishSubqueryBind` 的父子关系是 SQL 语义正确性的基础。其三，**扩展要有命名空间隔离**：独立 schema 避免第三方工具撞名。其四，**绑定失败要报出具体名字**：agent 的 plan 绑定错误应定位到参数/字段。其五，**解析、绑定、执行三段分别可测**：这是把 agent 流水线做成可诊断系统的前提。
