---
project: duckdb
feature: parser-binder-extension
title: SQL 解析、绑定与扩展装载
page_type: feature
schema_version: 1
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
## 一句话职责

`Parser` 把 SQL 文本解析成 `SQLStatement`，`Binder` 把名字与类型绑定到目录对象，`ExtensionLoader` 让扩展把函数与 schema 注入这个体系。

## 机制是什么

DuckDB 把「文本 → 可优化计划」拆成解析与绑定两个阶段。`Parser` 提供 `ParseQuery(const string&)` 填充语句列表，`ParseTopLevelStatement(TokenIterator&, query)` 解析单条顶层语句，`Tokenize`/`KeywordList`/`IsKeyword` 暴露词法信息，`IsQueryComplete` 支持交互式客户端判断是否需要继续读输入。`Parser` 不接触目录与存储——这是它能被独立测试与复用的前提。

`Binder` 提供大量 `Bind` 重载：`Bind(SQLStatement&)`、`Bind(SelectStatement&)`、`Bind(InsertStatement&)`、`Bind(CopyStatement&, CopyToType)` 等，还有 `BindSelectNode(SelectNode&, BoundStatement from_table)`、`BeginSubqueryBind`/`FinishSubqueryBind` 处理作用域。绑定结果的类型是 `BoundStatement`；表达式层的类型检查交给 `ExpressionBinder`。**解析得到语法树，绑定得到带目录引用与具体类型的计划节点。**

`ExtensionLoader` 是扩展面：构造时接受 `ExtensionActiveLoad` 或 `(DatabaseInstance&, extension_name)`；提供 `SetDescription`、`UseDedicatedSchemaForExtension`、`AddSchemaToSearchPath`、`RegisterFunction(ScalarFunction/AggregateFunction/...)`。`RegisterFunction` 有多套重载，说明扩展可以直接注册函数对象或 `Create*FunctionInfo`。

## 怎么实现的

`Parser::ParseQuery` 的实现（`parser/parser.cpp`）调用底层 grammar/matcher，把词法 token 逐条转成 `SQLStatement`；`ParseTopLevelStatement` 供增量解析使用。`Parser::GetBuiltinParser()` 返回不依赖 `ClientContext` 的解析器，便于工具链单独做语法检查。

`Binder::Bind(SelectStatement&)` 是 `SELECT` 的入口，内部 `BindSelectNode` 负责 FROM/WHERE/GROUP BY 的绑定；子查询用 `BeginSubqueryBind(parent, binder)` / `FinishSubqueryBind()` 建立父子作用域链。绑定阶段会查 `CatalogSet` 解析表名与函数名，查函数集做重载分派——这也是为什么前面两篇（函数目录、优化器）必须排在绑定之后。

`ExtensionLoader::UseDedicatedSchemaForExtension` 有两个重载（带名字与无参），配合 `CreateSchema` 与 `AddSchemaToSearchPath`，让扩展的函数不污染默认 schema。`RegisterFunction` 最终构造 `CreateScalarFunctionInfo` 等对象并经目录注册，因此扩展函数的生命周期与内置函数一致：同一 `CatalogSet`、同一事务/undo 机制、同一绑定路径。

## 关键取舍

**源码事实：** `src/include/duckdb/parser/parser.hpp` 声明 `ParseQuery`、`ParseTopLevelStatement`、`Tokenize`、`KeywordList`、`IsQueryComplete` 与 `GetBuiltinParser()`；`src/include/duckdb/planner/binder.hpp` 有 `Bind(SQLStatement&)`、`Bind(SelectStatement&)`、`BindSelectNode`、`BeginSubqueryBind`、`FinishSubqueryBind`；`src/include/duckdb/main/extension/extension_loader.hpp` 提供 `RegisterFunction` 多重载、`UseDedicatedSchemaForExtension`、`AddSchemaToSearchPath`。

**架构推论：** Parser 不依赖目录使语法检查可独立运行（`GetBuiltinParser()` 即证据）；Binder 用父子作用域链处理子查询，比把所有名字塞进一个 map 更贴近 SQL 语义。**扩展自带 schema** 避免函数名冲突，这是多扩展共存的关键。

**架构推论：** 绑定结果 `BoundStatement` 直接进入 `Planner::CreatePlan`，解析与计划之间没有中间 AST 序列化，减少一次转换。

**而有一处主核明显更强：SPI 与 COPY 的统一入口。** 主核 `src/spi/registry.c`、`table_opener.c` 与 `COPY` 路径让多模态数据（JSON/向量/图/时序）走同一注册与打开协议；DuckDB 的扩展 loader 更偏函数级注册，没有等价的 `COPY`/外部表能力注册表。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/parser/parser.hpp` | `Parser` | SQL 文本到语句树 |
| `src/parser/parser.cpp` | `ParseQuery` | 解析实现 |
| `src/include/duckdb/planner/binder.hpp` | `Binder` | 名字与类型绑定 |
| `src/include/duckdb/main/extension/extension_loader.hpp` | `ExtensionLoader` | 扩展函数/schema 注册 |

## 参考

- [DuckDB 源码：parser.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parser/parser.hpp)
- [DuckDB 源码：binder.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/planner/binder.hpp)
- [DuckDB 源码：extension_loader.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/main/extension/extension_loader.hpp)
- [DuckDB 文档：扩展开发](https://duckdb.org/docs/extensions/overview)

## 与主核 / AI 的关系

主核 `engine/db/` 的 SQL 前端是手写的：`src/query/exec_bind.c` 做语句绑定，`catalog.c` 提供 `catalog_find_table`/`catalog_table_cols`，`src/spi/table_opener.c` 统一外部表的打开。它没有独立的 AST 类型与解析阶段——词法、绑定、执行贴得较紧。DuckDB 把 `Parser`（语法树）、`Binder`（名字/类型绑定到目录）、`ExtensionLoader`（扩展注册）分成三类，扩展还能通过 `UseDedicatedSchemaForExtension` 自带 schema，避免函数名冲突。PG 的 `COPY` 与 SPI 提供统一外部数据入口，主核的 `src/spi/` 有类似意图但规模小得多。

**有一处主核明显更强：多模态统一入口。** 主核的 SPI 注册表让 JSON、向量、图、时序等模态通过同一 `AM_CAP_*` 协议接入，`COPY` 风格的数据导入也走这条路径；DuckDB 的 loader 更偏函数级注册，没有等价的多模态表入口注册面。这是「扩展生态」与「模态生态」的差别。

对 agent 工程最直接的价值有五条。其一，**输入解析要独立于执行**：`Parser::GetBuiltinParser()` 让语法检查可单独跑。其二，**作用域链要显式建**：`BeginSubqueryBind`/`FinishSubqueryBind` 的父子关系是 SQL 语义正确性的基础。其三，**扩展要有命名空间隔离**：独立 schema 避免第三方工具撞名。其四，**绑定失败要报出具体名字**：agent 的 plan 绑定错误应定位到参数/字段。其五，**解析、绑定、执行三段分别可测**：这是把 agent 流水线做成可诊断系统的前提。
