---
project: nebula
feature: gql-parser
title: nGQL 语法解析与语句树构造
page_type: feature
schema_version: 1
refs:
  - path: src/parser/GQLParser.h
    symbols: [GQLParser, parse, Sentence, GraphScanner]
  - path: src/parser/parser.yy
    symbols: [GraphParser, yylex, checkExprDepth, GoSentence]
---

## 一句话职责

把用户提交的 nGQL 文本经词法扫描与语法归约构造成 `Sentence` 语句树，为后续语义校验与计划生成提供统一的输入表示。

## 机制是什么

**解析入口是 `GQLParser`**，它把 flex 生成的 `GraphScanner` 与 bison 生成的 `GraphParser` 组合在一起。`src/parser/GQLParser.h` 中的构造函数设立一个 `readBuffer` 回调：scanner 不再一次性持有整条查询，而是按 `maxSize` 从 `buffer_` 的 `pos_` 到 `end_` 区间填充字节，返回实际填充数；到尾部时把指针清空并返回 0。**这是流式扫描接口**：词法器只关心「给我一块可写缓冲区」，不关心查询字符串来自哪里。

**查询长度是硬约束**。`GQLParser::parse` 在 `GQLParser.h` 里先取 `FLAGS_max_allowed_query_size`，若查询字节数超过该上限，直接返回 `Status::SyntaxError("Query is too large ...")`，连 scanner 都不启动。超限时不进入语法分析，避免超长输入把 parser 栈压爆——源码注释写得很直白：GraphScanner 需要可写缓冲区，所以查询字符串必须复制一份到 `buffer_`。解析失败时 `flushBuffer` 清空内部缓冲，并删除已构造的 `sentences_`，让同一 parser 对象能复用。

**语法文件是 `src/parser/parser.yy` 与 `src/parser/scanner.lex`**。bison 规则用 `%define api.parser.class { GraphParser }` 指定生成的解析器类名；`checkExprDepth` 在表达式递归下降时限制嵌套深度，防止恶意深表达式造成栈溢出；语法动作里大量 `make` 前缀函数（`makePlus`、`makeMinus`、`makeEQ`、`makeAnd`、`makeOr`、`makeIsNull`、`makeStartsWith` 等）把语义值包装成表达式节点，`rewritePred` / `rewriteLC` / `rewriteReduce` 在归约阶段重写谓词与逻辑表达式。词法侧 `yylex` 由 GraphScanner 提供，`to_string`、`codePointToUtf8`、`strtoul` 处理数字字面量与转义。

**语句树以 `Sentence` 为根**。`src/parser/Sentence.h` 定义 `Sentence` 抽象基类与 `Kind` 枚举（`kSequential`、`kCreate`、`kDrop`、`kExplain` 等），`src/parser/TraverseSentences.h` 定义 `GoSentence`、`MatchSentence`、`FetchVerticesSentence`、`FindPathSentence`、`GetSubgraphSentence`、`LookupSentence`、`YieldSentence`、`OrderBySentence`、`LimitSentence` 等具体节点。每个句子节点用 `setFrom` / `setOver` / `setStep` / `setWhere` / `setYield` 等 setter 逐步填充子句；`toString()` 用于 EXPLAIN 回显与日志。**解析层只产出语法结构，不做 schema 校验**。

## 怎么实现的

**词法与语法通过缓冲区回调解耦**。`GQLParser` 构造函数把 `readBuffer` lambda 交给 `scanner_.setReadBuffer`；`parse` 把查询迁入 `buffer_`，设置 `pos_` / `end_`，再调用 `scanner_.setQuery(&buffer_)`。bison 解析器调用 `parser_.parse()`，词法器按需向回调要数据。解析成功后 `sentences_` 持有根节点，`parse` 返回 `StatusOr<std::unique_ptr<Sentence>>`；调用方用 `NG_RETURN_IF_ERROR` 展开状态，失败则拿不到语句树。

**语法规则分文件组织**。`TraverseSentences.h` / `MutateSentences.h` / `MaintainSentences.h` / `AdminSentences.h` / `UserSentences.h` / `ProcessControlSentences.h` 分别对应图遍历、增删改、维护、集群管理、用户权限与流程控制语句。`SequentialSentences.cpp` 把多条句子串成 `SequentialSentences`，`AssignmentSentence` 支持 `LET` 变量绑定，`PipedSentence` 支持管道写法。语法规则在 `parser.yy` 中按这些类别分节，动作代码直接调用相应 setter。

**表达式构造是归约时的核心动作**。`makePlus` / `makeMultiply` 等函数接收已归约的子表达式指针并生成二元表达式节点；`makeEQ` / `makeNE` / `makeLT` / `makeGT` 生成比较表达式；`makeIn`、`makeContains`、`makeStartsWith`、`makeEndsWith`、`makeIsNull` 生成谓词；`rewritePred` 把 `WHERE` 子句里的谓词规范化，`rewriteLC` 处理逻辑连接的优先级，`rewriteReduce` 处理聚合归约。**「语法动作即轻量 IR 构造」让语法树从一开始就是可求值的表达式树，而不是原始 token 序列**。

**错误恢复靠清空状态**。`parse` 失败时先把 `pos_` / `end_` 置空，再 `scanner_.flushBuffer()` 冲刷词法器内部缓冲，并删除 `sentences_`。`GraphScanner` 的 `syntax_error` 由 bison 的错误回调触发，错误信息存在 `error_` 成员中。**同一个 parser 实例可以连续解析多条查询，失败不会污染下一次解析**。

**与执行层的接口很窄**。`QueryInstance::validateAndOptimize` 只做一件事：`GQLParser(qctx()).parse(rctx->query())`，拿到 `Sentence` 后交给 `Validator::validate`；解析阶段产生的 `QueryContext` 指针仅用于少数依赖上下文的语法动作（如元信息查询），不参与执行。**解析、校验、计划三层用 `Sentence` → `AstContext` → `PlanNode` 三级 IR 逐级收窄**。

## 关键取舍

**源码事实：** `src/parser/GQLParser.h` 中 `parse` 用 `FLAGS_max_allowed_query_size` 做入口长度检查，超限返回 `Status::SyntaxError`；构造函数安装 `readBuffer` 回调，`parse` 里 `scanner_.setQuery(&buffer_)`、`parser_.parse()`、失败时 `scanner_.flushBuffer()` 并删除 `sentences_`。`src/parser/parser.yy` 用 `%define api.parser.class { GraphParser }`，`checkExprDepth` 限制表达式深度，`makeEQ` / `makeAnd` / `rewritePred` / `rewriteLC` / `rewriteReduce` 在归约时构造与重写表达式。`src/parser/TraverseSentences.h` 定义 `GoSentence`、`FetchVerticesSentence`、`FindPathSentence`、`GetSubgraphSentence`、`OrderBySentence`、`LimitSentence` 等具体句子类型。

**架构推论：** 「流式 buffer 回调 + 查询长度上限」把拒绝服务攻击挡在语法分析之前——**入口限流比在语法规则里处处设防更可靠**。

**架构推论：** 「语法动作直接构造表达式节点」让 parser 输出的就是半结构化 IR，Validator 不必再做一次 token 到表达式的映射——**少一层转换就少一类不一致**。

**架构推论：** 「句子类型分文件、setter 逐步填充」让新增语句只需加一个头文件和若干语法规则——**扩展点清晰是长生命周期语法系统的关键**。

**架构推论：** 「失败时清空 scanner 与语句树」保证 parser 可复用，适合 graphd 长驻进程里每条查询新建 parser 的模式。

**而有一处主核明显更强：** 主核 `engine/db/` 的 SQL 解析后直接产出绑定了 catalog 对象的执行计划，词法/语法/语义三段共享同一个类型系统；NebulaGraph 的 parser 只产出语法节点，属性类型信息要等 Validator 从 metad 拉取 schema 后才能确定。对 agent 工程而言，**「输入解析阶段能否尽早绑定类型与权限」决定了后续能否提前拒绝非法请求**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/parser/GQLParser.h` | `GQLParser` / `parse` | 流式缓冲、长度检查与解析入口 |
| `src/parser/GQLParser.h` | `GraphScanner` / `Sentence` | 词法器与语句树根类型 |
| `src/parser/parser.yy` | `GraphParser` / `yylex` | bison 语法规则与词法接口 |
| `src/parser/parser.yy` | `checkExprDepth` / `GoSentence` | 表达式深度护栏与遍历语句构造 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [nGQL 语法文档](https://docs.nebula-graph.io/master/3.ngql-guide/1.nGQL-overview/)
- [Bison 生成解析器文档](https://www.gnu.org/software/bison/manual/bison.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的 SQL 前端与 NebulaGraph 的 nGQL parser 都在做「把文本变成可执行结构」，但一个是强类型绑定，一个是先产出语法节点再补语义。

**第一，入口长度限制是 agent 提示词工程的镜像。** `FLAGS_max_allowed_query_size` 相当于给用户输入设 token 上限；agent 在把自然语言转成工具调用前，也应有类似的量级护栏，避免畸形输入消耗全部上下文。

**第二，流式缓冲对应增量解析。** agent 处理长输出或流式工具结果时，不应要求「全文到位才能开始理解」；`readBuffer` 回调的分块思想可直接借鉴。

**第三，归约时构造 IR 优于二次遍历。** 主核的 parser 与 NebulaGraph 的 `makeEQ` / `rewritePred` 都说明：越早把 token 变成有语义的节点，后续阶段越简单。agent 的结构化输出也应尽量在生成时完成，而不是事后正则抽取。

**第四，错误恢复要显式。** `flushBuffer` 与删除 `sentences_` 让解析器可复用；agent 的多轮对话同样需要「上一轮失败不污染下一轮」的显式状态清理。

**第五，主核在类型绑定上更靠前。** 主核 parser 直接引用 catalog 类型，NebulaGraph 要等 Validator；agent 若能让工具调用的 schema 在生成阶段就约束模型输出，能显著减少运行期校验失败。
