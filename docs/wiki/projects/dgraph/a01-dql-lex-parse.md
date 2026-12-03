---
project: dgraph
feature: dql-lex-parse
title: DQL 词法状态机与查询解析
page_type: feature
schema_version: 1
refs:
  - path: dql/dql.go
    symbols: [ParseDQL]
  - path: dql/state.go
    symbols: [lexQuery]
  - path: dql/parser.go
    symbols: [ParseWithNeedVars, checkDependency, getQuery]
---
## 一句话职责

把用户提交的 DQL/GraphQL+- 文本切成词法项、组装成查询树，并在执行前完成变量替换与依赖关系校验。

## 机制是什么

Dgraph 的查询入口并不直接把文本变成执行计划。`dql/dql.go` 的 `ParseDQL` 先做一次轻量判别：`lex.Lexer` 重置输入后运行 `lexTopLevel` 状态机，调用 `ValidateResult` 检查括号/引号是否配平，然后只看第一个有效词法项的类型——若命中 `itemUpsertBlock` 就转给 upsert 解析器；若命中 `itemMutationOp` 就转给变更解析器；其余情况原样把整段文本塞进 `api.Request` 的 `Query` 字段。也就是说普通查询在这一层只是“识别它不是变更”，真正的语法树构造发生在下游 `dql/parser.go`。

词法层由一组状态函数构成。`dql/state.go` 的 `lexIdentifyMutationOrQuery` 读到 `set`、`delete`、`del` 时发射 `itemMutationOp` 并转入变更词法；读到别的名字则发射 `itemName` 转入 `lexQuery`。`lexQuery` 维护同时维护花括号深度 `Depth` 与参数圆括号深度 `ArgDepth`：遇到 `{` 增深度、`}` 减深度，深度归零就退回顶层状态；遇到 `@` 转去解析指令或语言列表；遇到 `<...>` 形式交给 `lex.IRIRef` 处理 IRI 引用；`-` 发射数学运算符；`#` 转入注释状态。这样词法层只产出扁平的词法项流，不承担语义。

语义组装由 `ParseWithNeedVars` 完成：它把外部变量映射转成内部 `varMap`，再跑一遍同样的顶层词法状态机；按词法项类型分派到 `getSchema`、`getFragment`、`getVariablesAndQuery` 与 `getQuery`。解析结束后，每个查询先展开 fragment，再执行变量替换与变量收集，最后把各查询的 needs/defines 汇总交给 `checkDependency` 校验。`needVars` 参数专门用于 upsert 块：查询块里定义的变量要被随后的变更块引用，若不放行就会误报“变量已定义但未使用”。这条链把“文本 → 词法项 → 查询树 → 变量闭包”拆成可分别测试的阶段。

## 怎么实现的

具体看几处关键分支。`ParseWithNeedVars` 在 `itemOpType` 分支里直接拒绝新的 `mutation` 块并报 “Mutation block no longer allowed”，说明独立 mutation 块已被收回，变更只能走 upsert 或 API 字段；`schema` 块与 `query` 块互斥，且只允许一个 schema 块；`fragment` 先存进 `fragmentMap`，等所有查询解析完再逐条 `expandFragments`。变量替换走 `substituteVariables`，它对函数参数、过滤树乃至数学表达式分别处理；随后 `collectVars` 把每条查询实际定义的变量和引用的变量收集到 `Vars` 结构，与 `needVars` 拼接后交给 `checkDependency` 做定义/引用的闭合检查，未定义或被重复定义的变量在这里报错，而不是拖到执行期。

`getQuery` 负责把词法项流读成一个 `GraphQuery`：它处理命名查询、根函数、参数列表、过滤树与子节点列表。词法项本身来自 `lexQuery` 的扁平流，因此查询树是在解析期用花括号深度与 `itemLeftCurl`/`itemRightCurl` 配对重建的，而不是词法器直接产出嵌套结构。这样做的好处是同一个词法器能同时服务查询、schema、变更与 upsert 四种入口；代价是解析器必须自行维护嵌套状态，诸如 `expand(_all_)` 这类带指令的函数要在后续规划阶段再解释。

`ParseDQL` 与 `ParseWithNeedVars` 形成两阶段：前者做入口分流且保留原始查询字符串，后者做真正的语法解析与变量闭包。这种分层让 HTTP/gRPC 层可以用极低成本判断请求类型，同时让 GraphQL 重写器生成的 DQL 字符串可以直接复用同一条解析链——只要它符合状态机的词法约定，就不必另写一套解析器。

## 关键取舍

**源码事实：**

- `ParseDQL` 对普通查询不做语法树构造，仅把原文放入 `api.Request.Query`；语法解析由 `ParseWithNeedVars` 第二次扫描完成。
- `lexQuery` 用 `Depth` 与 `ArgDepth` 两个计数器管理嵌套，深度归零才回到 `lexTopLevel`，没有独立的语法栈。
- `needVars` 显式补齐 upsert 场景下“查询块定义、变更块使用”的依赖，防止 `checkDependency` 误报。
- `itemOpType` 分支拒绝独立 mutation 块，schema 块与 query 块互斥。

**架构推论：**

- 两阶段解析把“请求分类”与“语法实例化”解耦，入口层可以便宜地分流，语义层可以独立演进。
- 变量闭包在解析期完成，使执行期不必再猜测变量来源，规划器的输入更干净。
- 扁平词法流 + 解析器重建树，让查询/schema/变更/upsert 共用一套状态机，减少重复实现。

**而有一处主核明显更强：** `engine/db/` 把对象定义与类型 descriptor 集中在 catalog 层（`src/catalog/catalog.c`、`catalog_write.c`），解析与重写阶段就能查到权威的谓词/列类型；Dgraph 的 `ParseDQL` 在文本阶段只做分类，字段合法性要到 `worker/proposal.go` 的 `proposeAndWait` 才做尽力检查，等价的“早失败”被推迟了一个网络往返。若让 agent 在第一时间发现字段名拼错，主核的 catalog 前置校验模型更值得照搬。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `dql/dql.go` | `ParseDQL` | 入口分流：普通查询/变更/upsert |
| `dql/state.go` | `lexQuery` | 查询词法状态机与括号深度维护 |
| `dql/parser.go` | `ParseWithNeedVars` | 查询树组装与变量替换 |
| `dql/parser.go` | `checkDependency` | needs/defines 依赖闭合检查 |
| `dql/parser.go` | `getQuery` | 词法项流到 GraphQuery |

## 参考

- [Dgraph 官方文档：DQL 语法](https://dgraph.io/docs/dql/dql-syntax/)
- [Dgraph 源码：DQL 解析器](https://github.com/dgraph-io/dgraph/blob/master/dql/parser.go)
- [Go 标准库：text/scanner 词法扫描约定](https://pkg.go.dev/text/scanner)

## 与主核 / AI 的关系

Dgraph 把词法、语法、变量依赖拆成三段；`engine/db/` 的查询层（`src/query/`）直接面向已由 catalog 描述的结构化字段，没有通用文本前端。`engine/db/` 的分层门禁禁止 query 依赖 modalities，正是靠“类型信息先于解析”换来的解耦。

给 agent 的启示：

1. 先做廉价分流，再做昂贵解析：入口只识别请求类别，别在网关层构造完整语法树。
2. 变量依赖要在解析期闭合，避免执行期才发现未定义变量；这是可测试的纯函数。
3. 词法项保持扁平，树由解析器重建，能让查询、schema、变更、upsert 共用一套状态机。
4. 像 `checkDependency` 那样把校验独立成函数，方便为“定义未使用/使用未定义”写针对性用例。
5. 对照主核 catalog：若项目已有权威 schema，把字段合法性校验尽量前移，减少一次网络往返才发现拼错字段。
