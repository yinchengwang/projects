---
project: memgraph
feature: cypher-parser
title: openCypher 两阶段语法解析
page_type: feature
schema_version: 1
refs:
  - path: src/query/frontend/opencypher/parser.hpp
    symbols: [Parser, ParseSLL, ParseLL, FullContextPredictions, BailErrorStrategy]
  - path: src/query/frontend/opencypher/parser.hpp
    symbols: [FirstMessageErrorListener, FullContextCounter]
---
## 一句话职责

把一条 openCypher 文本转成 ANTLR 语法树；先用便宜的 SLL 预测试一次，只在失败时才用完整上下文的 LL 重跑，并把第一次语法错误包装成人类可读的 `SyntaxException`。

## 机制是什么

`src/query/frontend/opencypher/parser.hpp` 的 `Parser` 构造函数把整件事压缩在几行里：移除默认错误监听器、挂上 `FullContextCounter`、调用 `ParseSLL()`，若返回空再调用 `ParseLL()`。注释写得很直白：语法没有语义谓词和动作，所以 SLL 要么给出与 LL 相同的树，要么失败；只有失败才耗得起全上下文模拟。这个「先快后准」的两阶段策略是整页的骨架：绝大多数合法查询只走一次 SLL，异常查询才付 LL 的代价，同时还能得到更完整的诊断信息。

`Parser` 把输入、词法器、词流、语法器都作为成员：`ANTLRInputStream input_{query_}`、`MemgraphCypherLexer lexer_{&input_}`、`CommonTokenStream tokens_{&lexer_}`、`MemgraphCypher parser_{&tokens_}`。也就是说对象构造时整条流水线已经就位，`ParseSLL` 与 `ParseLL` 只是切换同一个 parser 的预测模式与错误处理策略，而不是重建词法器。

## 怎么实现的

`ParseSLL()` 先通过 `getInterpreter<antlr4::atn::ParserATNSimulator>()->setPredictionMode(PredictionMode::SLL)` 切到 SLL，再把错误处理器换成 `BailErrorStrategy`；任何 `ParseCancellationException` 都被吞掉并返回 `nullptr`。`ParseLL()` 则调用 `parser_.reset()`、切回 `PredictionMode::LL`、换回 `DefaultErrorStrategy`，并挂上 `FirstMessageErrorListener`；若 `getNumberOfSyntaxErrors()` 非零，就抛出带行列与 token 文本的 `query::SyntaxException`。

错误可读性由两个监听器分工。`FirstMessageErrorListener::syntaxError` 只在 `error_` 为空时记录第一条消息；对 `NoViableAltException` 会重新抛出异常取出上下文，拼出「Error on line / position / with the token / underlying parsing error」的提示，否则退化为不带 token 的简版。`FullContextCounter::reportAttemptingFullContext` 只做 `++count_`，`FullContextPredictions()` 把这个计数暴露出来——它既是性能观测点，也印证了注释里「零表示 SLL 独自完成」的说法。

几个细节值得记住：`#pragma push_macro("EOF")` / `pop_macro` 把系统 `EOF` 宏在 ANTLR 头文件作用域内暂时藏起来，避免宏展开污染；`tree()` 返回裸 `ParseTree *`，注释解释只能用类而非自由函数，因为 `parser.cypher()` 返回的指针无法交出所有权。语法文件 `MemgraphCypher.g4` 与 `MemgraphCypherLexer.g4` 是生成源，头文件引用的 `generated/MemgraphCypher.h` 属于构建产物。

## 关键取舍

**源码事实：** 两阶段复用同一个 lexer/token stream/parser 对象，切换的只是 `PredictionMode` 与 `ErrorStrategy`；`FullContextCounter` 被挂在 SLL 阶段之前，因此即使 SLL 成功也能统计到「曾尝试全上下文」的次数。

**架构推论：**

- SLL 快而 LL 准，把语法歧义的成本从「所有查询」转移到「少量歧义查询」，这是典型的快速路径优化。
- 只报第一条错误避免错误级联，对 RAG/agent 场景尤其友好：一次只暴露一个可修复点。
- 计数接口把「语法器的内部行为」变成可观测指标，便于压测时验证「绝大多数查询零 LL」的假设。
- 语法生成物不入库、手写头文件只做薄封装，减少了生成器版本漂移带来的维护面。

**而有一处主核明显更强：** `engine/db/` 的查询入口把 SQL 解析结果直接交给 catalog 做名字绑定，解析与语义绑定之间有明确中间表示；Memgraph 的 `Parser` 只产出 ANTLR 树，还要经 `CypherMainVisitor` 才能成为 AST，agent 在两处都要追踪上下文，主核的单步绑定更省心智负担。

## 源码落点

- `src/query/frontend/opencypher/parser.hpp`：`Parser`、`ParseSLL`、`ParseLL`、`FirstMessageErrorListener`、`FullContextCounter` 都在这个文件里，是本篇唯一权威落点。
- `src/query/frontend/opencypher/grammar/MemgraphCypher.g4` 与 `MemgraphCypherLexer.g4`：语法规则源，生成物在 `generated/` 下。
- `src/query/frontend/ast/cypher_main_visitor.hpp` / `.cpp`：把 ANTLR 树转换成内部 AST 的下一站。
- `src/query/cypher_query_interpreter.hpp`：调用 `Parser` 的上游，见 a02。

## 参考

- [ANTLR4 运行时与预测模式文档](https://github.com/antlr/antlr4)
- [openCypher 语法参考](https://opencypher.org/resources)

## 与主核 / AI 的关系

1. **快速路径要可证伪**：`FullContextPredictions()` 告诉我们，SLL 假设不能只写在注释里，必须能计数验证；agent 做缓存或短路优化时也应预留观测点。
2. **错误只报第一条**：`FirstMessageErrorListener` 的 `error_.empty()` 守卫是一个很实用的 agent 工具设计——逐步暴露问题，避免一次性倾倒错误级联。
3. **复用对象、切换策略**：SLL/LL 共用同一 lexer/token stream，节省构建成本；agent 处理多策略任务时优先考虑策略注入，而不是复制整条流水线。
4. **头文件的边界意识**：`#pragma push_macro("EOF")` 这类细节提醒 agent，C++ 集成层最容易被宏污染，写包装头时要显式隔离第三方头。
5. **对照 `engine/db/`**：主核的存储与查询分层里也有「先查目录再定位对象」的快速路径；agent 在设计元数据解析时应模仿这种「先廉价判断、再昂贵解析」的两段式，而不是一上来就全量扫描。
