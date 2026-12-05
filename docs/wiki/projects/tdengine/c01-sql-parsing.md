---
project: tdengine
feature: sql-parsing
title: SQL 词法、语法与语义翻译
page_type: feature
schema_version: 1
refs:
  - path: source/libs/parser/src/parser.c
    symbols: [qParseSql, qParseSqlSyntax, qAnalyseSqlSemantic, qIsInsertValuesSql]
  - path: source/libs/parser/src/parTokenizer.c
    symbols: [tGetToken, taosInitKeywordsTable, taosIsKeyWordToken]
  - path: source/libs/parser/src/parAstCreater.c
    symbols: [createRawExprNode, createColumnNode, createValueNode]
  - path: source/libs/parser/src/parTranslater.c
    symbols: [translateQuery, translateExprList, translateValue]
---
## 一句话职责

把 SQL 文本变成一棵带完整元信息的 `SQuery` 抽象语法树：先切词（识别关键字、标识符、字面量），再按文法归约（构造语法树），最后做语义翻译（把裸标识符变成带类型与所属表的列引用，把时间窗口表达式展开成结构化节点）。它不决定执行路径，也不管算子调度。

## 机制是什么

**解析分三步，不是一个函数。** `qParseSql` 是总入口，内部依次调 `qParseSqlSyntax`（语法分析，产出原始 AST）与 `qAnalyseSqlSemantic`（语义分析，把原始 AST 翻译成最终 `SQuery`）。**这个分离是必要的**：语法分析只需知道文法的形状，语义分析需要元数据（表是否存在、列是什么类型、函数签名是什么），两者依赖不同、失败模式不同。

**词法分析用手写状态机 + 关键字表。** `tGetToken` 逐字符扫描返回 token，`taosInitKeywordsTable` 在启动时把关键字建成哈希表，`taosIsKeyWordToken` 判断某个 token 是不是关键字。**手写而非用 lex 生成，是因为 SQL 的词法规则需要「上下文相关」的判断** —— 比如一个字面量在不同位置可能有不同解释，生成的词法器难以表达。

**原始 AST 是「满二叉树 + 节点类型」的结构。** `createRawExprNode` 造一个二元表达式节点（左子树、右子树、操作符），`createColumnNode` 造列引用节点（此时只有字符串名字），`createValueNode` 造字面量节点。**此时列引用还不知道属于哪张表、是什么类型** —— 这些信息要等语义分析阶段填。

**语义翻译是「名字解析 + 类型推导 + 表达式改写」。** `translateQuery` 遍历原始 AST，对每个 `createColumnNode` 产出的节点做名字解析（在 FROM 子句的表集合里找这个列），对每个函数调用做签名匹配（重载解析），对时间窗口表达式做展开（`INTERVAL(1m)` 变成内部的结构化表示）。`translateExprList` 与 `translateValue` 是它的两个子过程。

**`qIsInsertValuesSql` 是一条快路径判断。** 它检查 SQL 是不是 `INSERT INTO ... VALUES ...` 这种最简单的形式 —— 因为批量写入是 TDengine 最高频的操作，这条路径要能做到「不解完整语法树就知道怎么执行」。**这是「高频路径特殊优化」的典型做法**。

**解析结果是 `SQuery`，不是通用 AST。** `SQuery` 里有明确的字段：`pTableList`（涉及的表）、`pWindow`（时间窗口）、`pExprs`（选择列表）、`pCondition`（WHERE）、`pGroupbyExpr`（分组）、`pOrderByExpr`（排序）、`pLimit`（限制）。**这种「结构化到具体字段」而非「通用节点树」的设计，让下游 planner 不需要遍历判断节点类型，直接读字段即可**。

## 怎么实现的

`qParseSql` 的流程：初始化解析上下文 → `qParseSqlSyntax`（词法 + 语法，产出 `SRawQuery`）→ `qAnalyseSqlSemantic`（语义，产出 `SQuery`）→ 释放中间结构。

**语法分析用递归下降 + 优先级表。** 它按运算符优先级逐层下降（OR → AND → NOT → 比较 → 加减 → 乘除 → 一元），每层是个循环处理同级运算符。**递归下降的好处是错误信息精确**（「这里期望一个右括号」），代价是文法不能有左递归（需要改写）。

**语义分析要处理三件麻烦事。** 其一是**列名歧义**：多表 JOIN 时 `id` 属于哪张表要靠表别名前缀化解，无前缀且多表都有该列时报错。其二是**函数重载**：`count(*)` / `count(col)` / `count(distinct col)` 是三个不同签名，要按参数个数与形态选择。其三是**窗口展开**：`INTERVAL(1m) SLIDING(30s)` 这种要展开成内部结构，而不是当成函数调用。

**时间窗口的展开是 TDengine 特有的。** 它的 SQL 方言有 `INTERVAL`、`SLIDING`、`SESSION`、`STATE_WINDOW`、`FILL` 等专有子句，语义分析要把它们从语法糖展开成 `SWindow` 结构（含窗口类型、间隔、滑动步长、填充策略）。**这是全流程里最复杂的一段**，因为窗口的合法组合有约束（比如 `SLIDING` 必须小于等于 `INTERVAL`）。

**列引用在翻译后携带三种信息：** 表 id（`tb_uid_t`）、列 id（`col_id_t`）、数据类型（`int8_t`）。**这三者在运行期不再需要查元数据** —— 名字解析的结果被固化进 AST，下游 planner 与 executor 只用 id 与类型。

**`qIsInsertValuesSql` 的判定依赖词法层，不依赖语法层。** 它扫描前几个 token 判断是不是 `INSERT INTO xxx VALUES` 的形状。**这样即使整条 SQL 有语法错误，只要前缀匹配就能走快速路径** —— 对高频写入场景是必要的宽松。

**解析上下文是可复用的。** 解析器对象（含关键字表、临时内存池）在多次解析之间复用，避免每次解析都重新分配。**这是「高频调用路径避免重复初始化」的典型优化**。

## 关键取舍

**源码事实：** `qParseSql` 依次调用 `qParseSqlSyntax` 与 `qAnalyseSqlSemantic` 两阶段；`tGetToken` 是手写词法扫描器，`taosInitKeywordsTable` / `taosIsKeyWordToken` 维护关键字哈希表；`createRawExprNode` / `createColumnNode` / `createValueNode` 构造原始 AST 节点；`translateQuery` / `translateExprList` / `translateValue` 做语义翻译；`qIsInsertValuesSql` 只看词法前缀；最终产物是结构化字段的 `SQuery` 而非通用节点树。

**架构推论：**

- **两阶段解析（语法 + 语义）是好设计，因为两者的依赖与失败模式完全不同。** 语法错误是「用户写错了」，语义错误是「用户引用错了」。分开后错误信息可以分别优化，且语法树可以被缓存（相同 SQL 文本的语法树与元数据无关）。
- **手写词法器而非 lex 生成，是为了表达上下文相关的规则。** 代价是维护成本高（新增关键字要改表），收益是错误恢复更灵活（可以在遇到非法 token 时跳过而不是直接放弃）。
- **原始 AST 用「满二叉树」而非 N 元节点，简化了构造但增加了深度。** `a AND b AND c` 会被构造成 `((a AND b) AND c)`，深表达式可能导致栈溢出。**这是递归下降解析器的通病**，缓解手段是限制嵌套深度。
- **`SQuery` 的结构化字段设计让下游更简单。** 若用通用节点树，planner 要写「遍历找 SelectNode 的子节点」这类代码；结构化后直接 `q->pWindow` 即可。**代价是把「哪些子句合法组合」的知识固化在了结构里** —— 新增 SQL 特性可能需要改 `SQuery` 定义而不是加个节点类型。
- **`qIsInsertValuesSql` 的词法前缀判定是「用正确性换性能」。** 它可能在极少数畸形 SQL 上误判（比如注释里含 `INSERT INTO`），但换取的是高频写入路径的零解析开销。**这种「明确知道代价的宽松」是合理的**，只要误判最终会走到慢路径并正确报错。
- **时间窗口展开是方言解析的核心复杂度。** TDengine 的窗口子句有多个变体与约束关系，语义分析要同时做「展开」与「校验」。**这是所有时序 SQL 方言的共同负担** —— InfluxQL 的 `GROUP BY time()`、PromQL 的 range selector 都有类似逻辑。

**而有一处主核明显更强：** 主核 `engine/db/` 的 SQL 解析（若存在）走的是**标准 SQL 文法 + catalog 驱动的名字解析**：解析器产出的 AST 是通用的（表/列/表达式节点），名字解析在 binder 阶段查询 catalog（`pg_class` / `pg_attribute` 的等价物），**类型推导用一套统一的规则系统**。TDengine 的 `SQuery` 因为要表达时序专有的窗口、填充、会话窗口，结构比通用 AST 复杂得多，且语义分析阶段的逻辑与文法强耦合。**同一个「列引用解析到哪个表的哪一列」的问题，在主核里是一条统一的 binder 规则，在 TDengine 里要根据是否在窗口内、是否在聚合里、是否是标签列走不同分支。** 这是「方言越丰富、解析越复杂」的必然结果；主核因为只做标准 SQL，这套逻辑可以保持简洁。

## 源码落点

- `source/libs/parser/src/parser.c` —— 解析总入口。`qParseSql`（三步串联）、`qParseSqlSyntax`（语法分析）、`qAnalyseSqlSemantic`（语义分析）、`qIsInsertValuesSql`（快路径判定）。
- `source/libs/parser/src/parTokenizer.c` —— 词法分析。`tGetToken`（逐 token 扫描）、`taosInitKeywordsTable`（建关键字表）、`taosIsKeyWordToken`（关键字判定）。
- `source/libs/parser/src/parAstCreater.c` —— 原始 AST 构造。`createRawExprNode`（二元表达式）、`createColumnNode`（列引用）、`createValueNode`（字面量）。
- `source/libs/parser/src/parTranslater.c` —— 语义翻译。`translateQuery`（总入口）、`translateExprList`（表达式列表）、`translateValue`（值翻译）。
- 相关数据结构：`source/libs/parser/inc/parAst.h`（原始 AST 节点定义）、`source/libs/parser/inc/sql.h`（`SQuery` 与各子句结构）、`source/libs/parser/inc/parToken.h`（token 类型）。
- 下游消费者：`source/libs/planner/src/planner.c` 的 `planCreateAllLogicPlans`（见 c02 篇）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine SQL 手册](https://docs.tdengine.com/tdengine-reference/sql-manual/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [递归下降解析与运算符优先级](https://en.wikipedia.org/wiki/Recursive_descent_parser)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的解析层代表两种「SQL 方言复杂度」的处理方式。对照两者，给 agent 五条工程启示：

1. **先问「AST 是通用节点树还是结构化字段」，再谈其它。** 通用树灵活但下游要遍历判断；结构化字段下游简单但加特性要改结构。**这是「解析器通用性」与「下游简单性」的零和取舍**，选哪个取决于方言会不会持续膨胀。
2. **语法与语义分两阶段是必要的，因为依赖不同。** 语法只依赖文法，语义依赖元数据。**分开后语法树可以缓存**（同一 SQL 文本重复解析时省掉第一步），这是高频查询场景的实在收益。
3. **快路径必须显式标注代价。** `qIsInsertValuesSql` 只看词法前缀，可能在畸形输入上误判。**关键是误判后的行为必须正确**（走到慢路径并报错），而不是静默给出错误结果。主核若有类似的快路径（如 prepared statement 的快捷执行），同样要保证 fallback 正确。
4. **语义分析阶段的复杂度与方言丰富度成正比。** TDengine 的时间窗口展开占了语义分析的大半工作量。主核若保持标准 SQL，这套逻辑可以很薄；**一旦引入专有语法（如向量检索的 `ORDER BY distance`），复杂度会立刻跳升**。
5. **名字解析的结果应固化进 AST。** `translateQuery` 把列名解析成 `tb_uid_t` + `col_id_t` + 类型，下游不再查元数据。主核的 binder 同样产出「已解析」的计划树。**这避免了「每个算子都去查 catalog」的性能灾难**。
