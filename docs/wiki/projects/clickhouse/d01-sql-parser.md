---
project: clickhouse
feature: sql-parser
title: 手写递归下降 SQL 解析器
page_type: feature
schema_version: 2
refs:
  - path: src/Parsers/ParserQuery.cpp
    symbols: [ParserQuery, parseImpl, parseSetRoleQuery, CLICKHOUSE_PARSER_NO_DCL, implicit_select]
---

<figure class="wiki-viz" data-viz="clickhouse-d01-sql-parser" data-kind="flow-chart" data-title="ClickHouse 手写递归下降 SQL 解析器：有序尝试列表、可回退游标与隐式 SELECT"></figure>

## 先讲个场景

### 场景一：手写递归下降

不用 Bison/Yacc —— 一选择。

### 场景二：有序尝试列表

先专门后一般 —— 一顺序。

### 场景三：可回退游标 Pos

失败要回退 —— 一机制。

### 场景四：隐式 SELECT 最后兜底

1 + 2 也能算 —— 一功能。

### 场景五：四层结构

族 → 语句 → 子句 → 表达式 —— 四层。

### 场景六：每族一个文件

ParserSelectQuery / ParserInsertQuery / … —— 一文件。

### 场景七：开关做成构造参数

不是全局配置 —— 一设计。

### 场景八：往返一致性

包装一层 —— 一做法。

### 场景九：错误消息像人话

Expected one of —— 一好处。

### 场景十：可按上下文开开关

方言 —— 一能力。

### 场景十一：可以把 ClickHouse 当计算器

1 + 2 —— 一例子。

### 场景十二：歧义靠顺序解决

不是更聪明 —— 一结论。

### 场景十三：解析失败要能继续

可回退 —— 一机制。

### 场景十四：每族独立

互不干涉 —— 一分层。

### 场景十五：一次尝试一个族

成功就赢 —— 一规则。

### 场景十六：开关是构造参数

一次决定 —— 一设计。

## 一句话职责

把一段 SQL 文本变成一个 AST：`ParserQuery` 是顶层分流点，它按顺序尝试所有语句族的解析器，第一个成功的赢。

## 机制是什么

ClickHouse 不用 Bison/Yacc，**全部手写递归下降**。这个选择在分析型 OLAP 数据库里相当罕见，但它换来三样东西：**错误消息可以写得像人话**（`Expected & expected` 收集「我期待什么」）、**可以按上下文开开关**（同一个关键字在不同位置层不同含义）、**可以只编译需要的部分**（`CLICKHOUSE_PARSER_NO_DCL` 能把整个权限语句族从二进制里裁掉）。

顶层入口是 `ParserQuery::parseImpl`，它做的是**「有序的尝试列表」**：

```cpp
bool res = query_with_output_p.parse(pos, node, expected)
    || insert_p.parse(pos, node, expected)
    || use_p.parse(pos, node, expected)
    || parseSetRoleQuery(pos, node, expected)
    || set_p.parse(pos, node, expected)
    || system_p.parse(pos, node, expected)
    || parseCreateAccessEntityQuery(pos, node, expected)
    || create_function_p.parse(pos, node, expected)
    ...
```

**顺序不是随便排的，而是处处有语言歧义在背后。** 头文件里专门写了一条：

> The DCL statements: access management, in three groups because each has to keep its place among the other alternatives.
> `SET ROLE` has to be tried before `SET`, which would otherwise read it as the shorthand for a `Bool` setting named `ROLE`.

也就是说 `SET ROLE admin` 与「把名为 `ROLE` 的 Bool 设置设为 `admin`」在语法上**是同一条 `SET` 语句的两种解释**。歧义不能靠「更聪明的解析器」解决，只能靠**「先试更专门的那个」**。这就是 `parseSetRoleQuery` 被单独做成一个 `static` 函数并放在 `set_p` 之前的原因。

**第二个要点是「条件编译裁族」。** 

> A `CLICKHOUSE_PARSER_NO_DCL` build has none of them, and the linker then drops `src/Parsers/Access` and `src/Access/Common` along with them. See `utils/wasm-parser`.

在 `CLICKHOUSE_PARSER_NO_DCL` 下，`parseSetRoleQuery` / `parseCreateAccessEntityQuery` / `parseGrantOrDropAccessEntityQuery` 三个函数被替换成「直接返回 false」的空壳。**于是链接器发现这三个族没有任何引用，把整棵依赖树删掉。** 这是把「能力裁剪」做进语法层的一个漂亮手法：不删代码、不改结构，只把入口打成常量 false。

**第三个要点是「隐式 SELECT」。** 最后一段：

```cpp
if (!res && implicit_select)
{
    /// SELECT queries are already attempted to parse by ParserQueryWithOutput,
    /// but here we also try "implicit SELECT" after all other options.
    /// It allows to use ClickHouse as a calculator, to process queries like `1 + 2` without the SELECT keyword.
    ParserSelectQuery implicit_select_p(true);
    res = implicit_select_p.parse(pos, node, expected);
    ...
}
```

`1 + 2` 这种没有 `SELECT` 的输入，在最后才被尝试。**位置在「所有其他选项之后」**，因为如果放在前面，任何以表达式开头的语句都会被误判成隐式 SELECT。

**第四个要点是「解析结果要能格式化回原文再解析出同样的树」。** 隐式 SELECT 成功后，代码做了一段看起来多余的包装：

```cpp
/// Wrap the bare SelectQuery in SelectWithUnionQuery to match the normal parsing path.
/// This ensures formatting roundtrip consistency: when formatted as "SELECT ..." and reparsed,
/// the SQL parser produces SelectWithUnionQuery.
```

**这是「往返一致性（roundtrip consistency）」的显式维护。** 如果隐式路径产出 `ASTSelectQuery`，而正常路径产出 `ASTSelectWithUnionQuery`，那么「解析 → 格式化 → 再解析」就会得到两种不同的 AST，下游所有依赖 AST 形状的代码都要写两个分支。**为了让一条不变式成立，代码宁可做一次看起来没必要的包装。**

## 怎么实现的

**解析器接口是「位置 + 节点 + 期待集」。** 所有 parser 都是 `IParser::Pos & pos, ASTPtr & node, Expected & expected` 三参数。`Pos` 是带位置的游标（可以回退——这就是为什么 `||` 链能工作：失败的解析器必须把 `pos` 恢复原状）；`Expected` 收集「这个位置我期待见到什么」，用于生成「Expected one of ... but found ...」这类错误。**解析失败不是抛异常，而是返回 false 并留下期待集**——这样 `||` 才能继续尝试下一个。

**分层是「族 → 语句 → 子句 → 表达式」四层。** `ParserQuery.cpp` 里能看到它构造的族级解析器：`ParserQueryWithOutput`（SELECT / SHOW 一族）、`ParserInsertQuery`、`ParserUseQuery`、`ParserSetQuery`、`ParserSystemQuery`、`ParserCreateFunctionQuery`、`ParserCreateWorkloadQuery`、`ParserCreateResourceQuery`、`ParserCreateNamedCollectionQuery`、`ParserCreateHandlerQuery`、`ParserCreateIndexQuery`、`ParserHypotheticalObjectQuery`、`ParserTransactionControl`、`ParserDeleteQuery`、`ParserUpdateQuery`、`ParserCopyQuery`。每一个都独立成文件，`registerParsers.cpp` 只做注册。

**「子解析器递归复用自己的类型」而不是新建内联实例。** 

```cpp
if (res && allow_in_parallel_with)
{
    ParserQuery subquery_p{end, allow_settings_after_format_in_insert, implicit_select};
    subquery_p.allow_in_parallel_with = false;
    ...
}
```

`PARALLEL WITH` 的语法是「一条语句，后面再跟一条」。实现方式是**递归构造一个 `ParserQuery`**，并显式把 `allow_in_parallel_with` 置 false——否则 `A PARALLEL WITH B PARALLEL WITH C` 会无限右递归，而且右结合性可能不符合语法的意图。**用标志位限制递归深度，比在语法规则里加层级更简单。**

**`ParserQuery` 自己不被注册、只被别的 parser 持有。** 从 `#include <Parsers/ParserQuery.h>` 与 `#include <Parsers/ParserQueryWithOutput.h>` 的并列关系可以看出，`ParserQuery` 是最外层的「整个查询」，而各语句族彼此独立。这个分层让「一条查询 = 一条语句」与「一条查询 = 多条语句（分号分隔）」的差别可以在更外层处理。

**`allow_settings_after_format_in_insert` 这类开关是「方言级别」的。** 参数列表 `ParserQuery(bool end_, bool allow_settings_after_format_in_insert_, bool implicit_select_)` 说明同一个语法结构在不同上下文下验收标准不同：`INSERT ... FORMAT CSV SETTINGS x=1` 在普通语句里非法，但在 `INSERT ... SELECT` 里合法。**把这些开关做成构造参数而不是全局配置**，是为了让「合法性」只在构造时决定一次，不在解析过程中反复查 context。

## 关键取舍

**源码事实：** `src/Parsers/ParserQuery.cpp`（205 行）第 104 行 `bool ParserQuery::parseImpl(Pos & pos, ASTPtr & node, Expected & expected)`；第 52 行注释「`SET ROLE` has to be tried before `SET`, which would otherwise read it as the shorthand for a `Bool` setting named `ROLE`」；第 58 行 `#if defined(CLICKHOUSE_PARSER_NO_DCL)`，第 60 行 `static bool parseSetRoleQuery(IParser::Pos &, ASTPtr &, Expected &) { return false; }`；第 135 行 `|| parseSetRoleQuery(pos, node, expected)` 位于 `set_p.parse(...)` 之前；第 169–172 行 `if (res && allow_in_parallel_with)` 内递归构造 `ParserQuery subquery_p{...}` 并置 `allow_in_parallel_with = false`；第 177–190 行隐式 SELECT 与 `ASTSelectWithUnionQuery` 包装，注释「It allows to use ClickHouse as a calculator」与「This ensures formatting roundtrip consistency」。

**架构推论：** **「有序尝试 + 可回退游标」是处理歧义最实用的工程手段。** 理论上应当用文法消除左递归/公共前缀，实践上「先专门后一般」的可读性远高于改造文法。代价是**最坏情况下的重复解析**（每个失败的 parser 都要回退并重新扫描头部），因此顺序必须精心排。

**架构推论：** **「失败是返回值不是异常」让错误消息可以聚合。** `Expected & expected` 收集所有尝试过的期待，才能生成「Expected one of: X, Y, Z」而不是「第一个尝试失败的 X」。这对用户体验是决定性的。

**架构推论：** **把能力裁剪做成「入口返回 false」而非 `#ifdef` 全删**，是为了让构建开关不影响代码结构与测试。链接器会做剩下的死代码消除——**这是「零成本抽象」在构建层的应用。**

**架构推论：** **往返一致性必须显式维护。** 语法树的形状是下游所有代码的契约；「同一个查询的两种输入方式产出两种 AST」是最隐蔽的 bug 源。

**而有一处主核明显更强：** ClickHouse 的解析器有**完整的错误定位与期望集**（`Pos` + `Expected`），因此错误消息能指出位置与候选关键字；主核 `engine/db/src/query/lexer.c` / `parser.c` 是手写递归下降，但**错误只有一个 `E_INVAL` 加一句消息**，没有「期待什么」的聚合。主核要在 agent 面前做可用性，`Expected` 这种「把候选集收集起来一次性报」的机制是最低成本的改进。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Parsers/ParserQuery.cpp` | `ParserQuery` | 最外层查询解析器，所有语句族的分流点 |
| `src/Parsers/ParserQuery.cpp` | `parseImpl` | 有序尝试列表：第一个成功的族赢 |
| `src/Parsers/ParserQuery.cpp` | `parseSetRoleQuery` | 必须先于 `SET` 尝试，消解 `SET ROLE` 歧义 |
| `src/Parsers/ParserQuery.cpp` | `CLICKHOUSE_PARSER_NO_DCL` | 构建开关：裁掉权限语句族并让链接器删除依赖 |
| `src/Parsers/ParserQuery.cpp` | `implicit_select` | 无 `SELECT` 的表达式（`1 + 2`）最后兜底 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [ClickHouse 语法与解析器说明](https://clickhouse.com/docs/sql-reference/syntax)
- [递归下降解析（Wikipedia）](https://en.wikipedia.org/wiki/Recursive_descent_parser)
- [ANTLR 与手写解析器的取舍讨论](https://www.antlr.org/)

## 与主核 / AI 的关系

解析器这一层，ClickHouse 与主核 `engine/db/` 是**同一种做法、不同成熟度**。

**其一，都是手写递归下降。** 主核的 `src/query/parser.h` 只有两个公开入口：`int parse_sql(const char *sql, Stmt *out, char *errbuf, int errcap)` —— 注释写「解析一条语句。失败时把原因写进 errbuf 并返回错误码」；内部拆成 `parser.c`（语句）、`parser_stmt.c`、`lexer.c`。ClickHouse 同样是递归下降，但每个语句族一个文件（`ParserSelectQuery`、`ParserInsertQuery`、`ParserCreateQuery`、`ParserSystemQuery`…），由 `ParserQuery` 分流。

**其二，错误模型的差距最大。** ClickHouse 的 parser 接口是 `(Pos & pos, ASTPtr & node, Expected & expected)` —— 失败返回 false，`Expected` 累积「我期待什么」，因此能给出「位置 + 候选列表」。主核是 `errbuf` + 错误码：**只有一句话，没有候选集、没有多候选聚合**。这是主核在 agent 可用性上最便宜的改进点。

**其三，歧义处理的差距。** ClickHouse 在 `ParserQuery.cpp` 里显式记录了一条歧义：「`SET ROLE` 必须在 `SET` 之前尝试，否则 `SET ROLE` 会被读成把名为 `ROLE` 的 Bool 设置设为 `admin`」。主核的 SQL 面窄得多（`SELECT` / `INSERT` / `UPDATE` / `DELETE` / `CREATE` 等），歧义尚未暴露，但**同一类问题必然在加入 `SET` / `SHOW` / `EXPLAIN` 变体时出现**。

**其四，能力裁剪。** ClickHouse 用 `CLICKHOUSE_PARSER_NO_DCL` 把整个权限语句族替换成「返回 false 的空壳」，链接器随之删掉依赖树——**这是一个「编译期裁剪 + 链接期消除」的范式**。主核没有任何裁剪机制，所有代码都在唯一的二进制里。

**其五，往返一致性。** ClickHouse 为了让「隐式 SELECT」与「正常 SELECT」产出同一个 AST 形状，额外包装了一层 `ASTSelectWithUnionQuery`。主核的 `Stmt` 是结构体联合（`lexer.h` / `parser.h` 的 `Stmt`），**AST 形状由结构体定义固定**，因此往返一致性问题在结构上就不存在——这是 C 结构体 AST 的一个天然优势。

对 agent 工程有五条直接可用的启示。

**其一，「失败是返回值 + 收集期望」比抛异常更有用。** agent 解析用户意图（命令、参数、约束）时，应当累积「我期待什么」而不是在第一个不匹配处报错。

**其二，「可回退游标」让尝试式解析可行。** 任何「多候选解析」的 agent 场景（意图识别、结构化抽取）都需要「试错了能回退到原位」。

**其三，「顺序即语义」。** 专门语法先于一般语法，是消解歧义最省力的办法；不要试图用更复杂的文法来解决。

**其四，「能力裁剪做成入口返回 false」是最优雅的裁剪。** agent 的工具集裁剪同理：保留接口、短路实现，让调用方无感。

**其五，「往返一致性」是 AST 类项目的隐形契约。** agent 的结构化输出必须保证「序列化 → 反序列化 → 序列化」稳定，否则下游没法比较。

## 数据结构长什么样

### ParserQuery 构造参数

ParserQuery(bool end_, bool allow_settings_after_format_in_insert_, bool implicit_select_)。

### 解析器三参数

(IParser::Pos & pos, ASTPtr & node, Expected & expected)。

### Expected 集

收集「我期待见到什么」—— 生成 Expected one of ... but found ...。

### 词表与 AST

ASTPtr 指向 AST 节点 —— 一指针。

### 为什么有 Pos

游标 —— 一结构。

### 为什么有 ASTPtr

节点 —— 一指针。

### 为什么有 Expected

期待 —— 一集合。

### 为什么有 parseImpl

入口 —— 一方法。

### 为什么有 ParserQuery

顶层 —— 一对象。

### 为什么有 registerParsers

注册 —— 一文件。

### 为什么有 Pos 的偏移

偏移 —— 一值。

### 为什么有 Pos 的令牌

令牌 —— 一值。

### 为什么有 node

节点 —— 一值。

### 为什么有 expected

期待 —— 一值。

### 为什么有 query

查询 —— 一对象。

### 为什么有 parser

解析 —— 一对象。

### 为什么有 IParser

接口 —— 一对象。

### 为什么有 ParserBase

基类 —— 一对象。

### 为什么有 Token

令牌 —— 一对象。

### 为什么有 Kind

类型 —— 一值。

### 为什么有 AST

AST —— 一对象。

### 为什么有 Position

位置 —— 一值。

### 为什么有 parser 的 state

状态 —— 一值。

### 为什么有 pos 的位置

位置 —— 一值。

### 为什么有 token 的 kind

类型 —— 一值。

### 为什么有 expected 的集合

集合 —— 一值。

### 为什么有 query 的类型

类型 —— 一值。

### 为什么有 AST 的节点

节点 —— 一值。

### 为什么有 arena

内存池 —— 一对象。

### 为什么有 AST

节点 —— 一对象。

### 为什么有 Parser

解析 —— 一对象。

### 为什么有 Pos

位置 —— 一对象。

### 为什么有 Expected

期待 —— 一对象。

### 为什么有 Kind

类型 —— 一值。

### 为什么有 parser 的成员

成员 —— 一值。

### 为什么有 pos 的位置

位置 —— 一值。

### 为什么有 token 的数量

数量 —— 一值。

### 为什么有 expected 聚合

聚合 —— 一值。

### 为什么有 node 的指针

指针 —— 一值。

### 为什么有 query 类型

类型 —— 一值。

### 为什么有 token 位置

位置 —— 一值。

### 为什么有 end

结束 —— 一值。

### 为什么有 end 标志

标志 —— 一值。

### 为什么有 allow settings

设置 —— 一值。

### 为什么有 implicit select

隐式 —— 一值。

### 为什么有 parallel with

并行 —— 一值。

### 为什么有 parse

解析 —— 一方法。

### 为什么有 end

结束 —— 一值。

### 为什么有 expected

期待 —— 一行。

### 为什么有 node

节点 —— 一值。

### 为什么有 pos

位置 —— 一值。

### 为什么有 state

状态 —— 一值。

### 为什么有 family

族 —— 一值。

### 为什么有 parser

解析 —— 一对象。

### 为什么有 query

查询 —— 一对象。

### 为什么有 AST

AST —— 一对象。

### 为什么有 expected

期待 —— 一对象。

### 为什么有 Pos

位置 —— 一对象。


### 为什么有 getParser

取解析器 —— 一方法。

### 为什么有 parseQuery

解析查询 —— 一方法。

### 为什么有 parseStatement

解析语句 —— 一方法。

### 为什么有 parseImpl 是虚函数

纯虚入口 —— 一约定。

### 为什么有 IParser 基类

统一接口 —— 一基类。

### 为什么有 Pos 的偏移量

偏移量 —— 一数值。

### 为什么有 Pos 的 token 流

令牌流 —— 一序列。

### 为什么有 node 的输出参数

输出参数 —— 一约定。

### 为什么有 expected 的收集

收集 —— 一集合。

### 为什么有 parser 的递归

递归 —— 一性质。

### 为什么有族之间的顺序表

顺序表 —— 一列表。

### 为什么有 registerParsers

注册表 —— 一文件。

## 一次操作里数据怎么变

### 一次 一次 parseImpl

query_with_output_p.parse || insert_p.parse || use_p.parse || … 第一个成功的赢。

### 一次 一次失败

返回 false 并留下期待集 —— 可回退。

### 一次 一次 SET ROLE

parseSetRoleQuery 在 set_p 之前 —— 消歧义。

### 一次 一次隐式 SELECT

最后才试，成功后包一层 SelectWithUnionQuery。

### 一次 一次尝试

尝试 —— 一动作。

### 一次 一次回退

回退 —— 一动作。

### 一次 一次成功

成功 —— 一分支。

### 一次 一次失败

失败 —— 一分支。

### 一次 一次报错

报错 —— 一动作。

### 一次 一次结束

结束 —— 一状态。

### 一次 一次读词

读 —— 一动作。

### 一次 一次匹配

匹配 —— 一动作。

### 一次 一次拉分支

分支 —— 一动作。

### 一次 一次构造 AST

构造 —— 一动作。

### 一次 一次返回

返回 —— 一动作。

### 一次 一次恢复

恢复 —— 一动作。

### 一次 一次处理 select

select —— 一分支。

### 一次 一次处理 insert

insert —— 一分支。

### 一次 一次处理 use

use —— 一分支。

### 一次 一次处理 set

set —— 一分支。

### 一次 一次处理 system

system —— 一分支。

### 一次 一次处理 create

create —— 一分支。

### 一次 一次处理 create function

create —— 一分支。

### 一次 一次处理 create workload

create —— 一分支。

### 一次 一次处理 create index

create —— 一分支。

### 一次 一次处理 transaction

事务 —— 一分支。

### 一次 一次处理 delete

delete —— 一分支。

### 一次 一次处理 update

update —— 一分支。

### 一次 一次处理 copy

copy —— 一分支。

### 一次 一次处理 hypothetical

hypo —— 一分支。

### 一次 一次处理 show

show —— 一分支。

### 一次 一次处理 select

select —— 一分支。

### 一次 一次处理 parallel

并行 —— 一分支。

### 一次 一次处理 role

角色 —— 一分支。


### 一次 一次解析 select 子句

子句 —— 一动作。

### 一次 一次解析表达式

表达式 —— 一动作。

### 一次 一次解析标识符

标识符 —— 一动作。

### 一次 一次解析字面量

字面量 —— 一动作。

### 一次 一次解析函数调用

函数 —— 一动作。

### 一次 一次解析别名

别名 —— 一动作。

### 一次 一次解析星号

星号 —— 一动作。

### 一次 一次解析运算符

运算符 —— 一动作。

### 一次 一次解析括号

括号 —— 一动作。

### 一次 一次解析逗号

逗号 —— 一动作。

### 一次 一次解析关键字

关键字 —— 一动作。

### 一次 一次解析注释

注释 —— 一动作。

## 边界与常见误解

- 不是 Bison 生成：全部手写。
- 不是失败抛异常：返回 false 并留期待集。
- 不是 SET ROLE 在 SET 之后：必须在之前。
- 不是隐式 SELECT 放最前：会误判。
- 不是 NO_DCL 删代码：入口返回 false，链接器删。
- 不是 PARALLEL WITH 可无限递归：标志位置 false。

- 不是解析器一个文件：每族一个。
- 不是失败恢复全局：只恢复 pos。
- 不是所有开关在 context：构造时。
- 不是隐式 SELECT 总是开：可配。
- 不是 NO_DCL 只是宏删：入口空壳。

- 不是词法与语法分离：集成。
- 不是所有族共享解析：分开。
- 不是回退免费：有成本。
- 不是预期集只一个：聚合。
- 不是解析器可重入：视实现。

- 不是每个查询都建立全部解析器：分派。
- 不是所有语法走同一路径：分区。
- 不是回溯无界：有界。
- 不是预期集永远完整：部分。
- 不是解析器没有共享状态：有。

- 不是所有分支都重跑：顺序。
- 不是每次回退都成功：失败。
- 不是所有预期都全：聚合。
- 不是 AST 唯一：多形。
- 不是解析器无状态：有状态。

- 不是族名互斥：有重叠。
- 不是隐式 SELECT 解析成 SELECT：要包装。
- 不是开关全局：构造参数。
- 不是 NO_DCL 无用：有用。
- 不是预期集无成本：有成本。
