---
project: questdb
feature: sql-parse-optimise-codegen
title: SQL 解析、优化与代码生成
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/griffin/SqlParser.java
    symbols: [SqlParser, parse]
  - path: core/src/main/java/io/questdb/griffin/SqlCompilerImpl.java
    symbols: [SqlCompilerImpl, compile, optimise]
  - path: core/src/main/java/io/questdb/griffin/SqlOptimiser.java
    symbols: [SqlOptimiser, optimise, optimiseJoins, rewriteSelectClause]
  - path: core/src/main/java/io/questdb/griffin/SqlCodeGenerator.java
    symbols: [SqlCodeGenerator, generateSelect, generateQuery, generateJoinAsof, generateFilter]
---
## 一句话职责

一条 SQL 进 QuestDB 要过三道关：`SqlParser.parse` 把词法流变成 `ExecutionModel` / `IQueryModel` 模型树，`SqlOptimiser.optimise` 把模型树改写成「可执行的形状」（下推过滤、展开 select、合并 join 顺序），`SqlCodeGenerator` 把它编译成一棵 `RecordCursorFactory` 树——之后执行期只是在这棵树上 `hasNext`。它不负责实际读分区（那是 `RecordCursorFactory` 的实现），也不负责区间裁剪的细节（那是 `WhereClauseParser` 的 intrinsic 模型）。它回答的问题是：**「这段文本该变成哪一组算子树」。**

## 机制是什么

**解析器是有状态的递归下降，不含 AST 到逻辑计划的转换。** `SqlParser.parse(GenericLexer lexer, SqlExecutionContext executionContext, SqlParserCallback sqlParserCallback)` 直接产出 `ExecutionModel`；`SqlCompilerImpl` 持有 `protected CharSequence sqlText` 与一个 `SqlParser` 实例，`compile` 时先 `lexer.of(sqlText)` 再解析。也就是说「词法 → 模型」是一步，没有中间 AST 类型。

**模型树是 `IQueryModel` 的嵌套。** `SqlCodeGenerator.generateSelect` 的实现就是一个 9 分支的 switch，按 `model.getSelectModelType()` 分派：`SELECT_MODEL_CHOOSE`、`SELECT_MODEL_GROUP_BY`、`SELECT_MODEL_VIRTUAL`、`SELECT_MODEL_WINDOW`、`SELECT_MODEL_WINDOW_JOIN`、`SELECT_MODEL_DISTINCT`、`SELECT_MODEL_CURSOR`、`SELECT_MODEL_SHOW`，默认分支再按「有没有 join」走 `generateJoins` 或 `generateNoSelect`。**select 的类型就是算子的类型**，没有独立的算子注册表。

**优化器做的是「模型改写」而不是「代价搜索」。** `SqlOptimiser.optimise(IQueryModel, SqlExecutionContext, SqlParserCallback, int topLevelOrderByMnemonic)` 的入口先看 `optimiseDepth == 0` 清一批状态，然后 `if (!model.isOptimisable()) return model;`。`rewriteSelectClause` 是核心：它递归处理 union model 与 join models，最后 `replaceAndTransferDependents(model, models.getQuick(0))`——「model 永远是它自己 join 列表的第一个」。`optimiseJoins` 是 join 专用的那一段，包括 `addTransitiveFilters`（传递闭包式的过滤下推）。

**「能不能优化」是模型自己的属性。** `isOptimisable()` 这一句在 `optimise` 与 `rewriteSelectClause` 里各出现一次，等于声明：某些模型（例如已经被具体工厂替换掉的）必须原样返回。这让优化器可以安全地被重复调用。

**代码生成是「按模型类型造工厂」。** `generateQuery` / `generateSelect` / `generateSelectChoose` / `generateSelectGroupBy` / `generateJoinAsof` / `generateFilter` 全在 `SqlCodeGenerator` 里，共 1.7 万行。它不做计划缓存（缓存在别处），所以每个模型都要现造工厂对象——这也解释了仓库 `AGENTS.md` 的第一条设计原则「数据路径零 GC」为什么重要：工厂本身是复用池化的。

## 怎么实现的

**`compile` 是「取词法流 → 解析 → 优化 → 生成 → 返回 `CompiledQuery`」。** `SqlCompilerImpl.compile(sqlText, executionContext)` 开头就 `lexer.of(sqlText)`；`compileUsingModel` 里那句 `queryModel = optimiser.optimise(countRowsOf((IQueryModel) model), executionContext, this)` 把优化器的三个依赖（模型、执行上下文、parser callback）一次交代清楚。`SqlCompilerImpl` 自己实现了 `SqlParserCallback`——也就是说「解析器需要回调编译器」这条依赖是显式接口，不是内部字段互访。

**优化器与编译器共享一批状态，靠 setter 传递而不是构造注入。** 文件里能看到 `optimiser.setPendingExpiryReadVersions(parser.getPendingExpiryReadVersions())`、`optimiser.setSubQueryKeptWhole(true)`、`optimiser.setOrderByKept(isOrderByKept)`、`optimiser.setPivotInValueSource(compileRecord)` 这样的连续调用。注释解释了为什么要共享：让优化器拿到「解析器填的同一份 map」，从而 `enumerateColumns` 能拒绝某些编译。

**顺序与保留是显式协商的。** `optimise` 的第三个重载带 `int topLevelOrderByMnemonic`，配合 `isOrderByCleared()`——注释说明「一次 optimise 之后 ORDER BY 被丢掉了，而某个父模型其实需要行序（比如子查询的 ORDER BY 被父查询重新排序）」。`@{@code SqlCompilerImpl.optimiseViewQuery()}` 那种「把查询放在 join 的非首侧」的读取会保留这个 ORDER BY。这里的设计要点是：**ORDER BY 是否被消掉是优化器的一个可查询副作用**，不是隐式行为。

**join 的处理分成「优化期定序」与「生成期选游标」两段。** 优化期的 `optimiseJoins` 决定谁当主表、过滤能不能下推；生成期的 `generateJoinAsof` 才根据 hints（`SqlHints.hasAsOfDenseHint` 等）与元数据（`slave.supportsTimeFrameCursor()`、`slaveMetadata.isColumnIndexed(...)`）挑具体工厂。两段之间靠 `IQueryModel` 的 join context 传递信息。

**过滤器是一个独立的生成步骤。** `generateFilter(factory, model, executionContext)` → `generateFilter0(...)`，它在已有工厂外面再包一层过滤工厂。也就是说 WHERE 在模型树上是一个**显式节点**而不是挂在某个扫描算子上的谓词——这与「intrinsic interval 被抽走后剩下 residual filter」的设计配合（见 intrinsic 那一篇）。

**失败要能整体回收。** `generateSelect` 的 `try` 块在 `catch (Throwable th)` 里逐个 `Misc.free` 掉 `perWorkerFunctions`、`perWorkerKeys`、`perWorkerFilters`、`bindVarFunctions`、`bindVarMemory`、`compiledFilter`、`filter`、`base`，然后重新抛出。深长的资源清理列表说明这条路径上分配的东西很多，而它们都没有 GC 兜底。

## 关键取舍

**源码事实：** `SqlCodeGenerator.generateSelect` 是一个按 `SELECT_MODEL_*` 分派的 9 分支 switch，默认分支才看 join 数量；`SqlOptimiser.optimise` 带 `OrderByMnemonic` 重载，并用 `isOrderByCleared()` 把「ORDER BY 被丢了」暴露给调用方；`SqlCompilerImpl` 里优化器通过一串 `setXxx` 接收解析器状态；`generateSelect` 的 catch 块逐个 `Misc.free` 八个资源。

**架构推论：**
- **「select 类型即算子类型」省掉了算子注册表，但把算子集的增长绑在枚举上。** 加一种新 SELECT 形状就要改 `IQueryModel` 的常量与 `generateSelect` 的 switch；好处是分派零成本、可读性高，坏处是没有插件位。
- **优化器只做改写不做代价搜索。** QuestDB 的 join 顺序由 `optimiseJoins` 的规则决定，而不是枚举 + 估算比较。这让计划稳定可预测，也意味着「更优计划」只能靠新增规则而不是换代价模型。
- **「ORDER BY 是否被消掉」被提升为一等查询接口，是难得的好设计。** 大多数优化器把这类副作用藏在内部，导致父层无法判断。主核若做查询改写，建议照抄：**每个破坏语义的改写都要留下可查询的痕迹。**
- **编译器与优化器之间用 setter 传递共享状态。** 这让两者能共享 map 与版本集合，代价是调用顺序变成隐式契约——必须在 `optimise` 之前 set，否则语义不同。这是「用一个共享可变对象代替参数列表」的典型代价。
- **资源清理列表长，说明分配点分散。** 没有 GC 兜底意味着任何一个新增的中间工厂都必须被登记到清理路径上，漏一个就是泄漏。

**而有一处主核明显更强：** 主核 `engine/db/src/query/` 把流程切成 `lexer.c` → `parser.c` / `parser_stmt.c` → `exec.c` / `exec_scan.c` / `exec_agg.c` / `exec_group.c` / `exec_write.c`，并且有一个**独立的代价模块 `exec_cost.c`** 与 `exec_explain.c`：计划成本是显式计算的、可被 EXPLAIN 打印。QuestDB 的 `SqlOptimiser` 1.86 万行里没有对应的代价模块，`SqlCodeGenerator` 也不产成本估计——它靠规则与 hint 决定策略。此外主核的执行层是「算子 + 迭代器」的统一接口（`exec_scan` / `exec_agg` 各自实现），而 QuestDB 的每个 `RecordCursorFactory` 子类都是一次性的实现，没有统一的算子契约，新增一个算子要写一个新类并接到 1.7 万行的 switch 上。

## 源码落点

- `core/src/main/java/io/questdb/griffin/SqlParser.java` —— `parse(GenericLexer, SqlExecutionContext, SqlParserCallback)` 的入口、`lexer.unparse()` 与 token 非空断言、views/audits 在 `parse` 里的挂接点。
- `core/src/main/java/io/questdb/griffin/SqlCompilerImpl.java` —— `compile` 开头 `lexer.of(sqlText)`、`compileUsingModel`、`compiler` 持有 `protected final SqlOptimiser optimiser` 与 `optimiser.optimise(countRowsOf((IQueryModel) model), executionContext, this)`、一连串 `optimiser.setXxx(...)` 的状态传递、`compileBatch`、自己实现 `SqlParserCallback`。
- `core/src/main/java/io/questdb/griffin/SqlOptimiser.java` —— `optimise` 两个重载（带 / 不带 `OrderByMnemonic`）、`optimiseDepth == 0` 时的清理、`isOptimisable()` 守卫、`rewriteSelectClause` → `rewriteSelectClause0` → `replaceAndTransferDependents`、`optimiseJoins` 与 `addTransitiveFilters`、`isOrderByCleared()`。
- `core/src/main/java/io/questdb/griffin/SqlCodeGenerator.java` —— `generateSelect` 的 9 分支 switch（`SELECT_MODEL_CHOOSE` / `GROUP_BY` / `VIRTUAL` / `WINDOW` / `WINDOW_JOIN` / `DISTINCT` / `CURSOR` / `SHOW` + 默认走 join/no-select）、`generateQuery`、`generateFilter` / `generateFilter0`、`generateJoinAsof`、`generateSelectGroupBy`、`catch (Throwable th)` 里的八项 `Misc.free`。

## 参考

- [QuestDB 官方文档：SQL 语法总览](https://questdb.com/docs/reference/sql/overview/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：EXPLAIN](https://questdb.com/docs/reference/sql/explain/)

## 与主核 / AI 的关系

主核 `engine/db/src/query/` 有独立的代价模块与 EXPLAIN，QuestDB 靠规则与 hint。这个对照给 agent 五条工程启示：

1. **算子分派用枚举 switch 适合稳定算子集，不适合频繁扩展。** `generateSelect` 的 9 分支把「算子 = select 类型」写死，加算子必须改枚举与 switch 两处。主核 `query/exec.c` 的算子接口更开放，但也要小心：开放接口的代价是每次分派都可能是一次间接调用。做 agent 侧改动时先看目标算子集是否稳定。
2. **每个破坏语义的改写都要留下可查询的痕迹。** `isOrderByCleared()` 让上层能知道 ORDER BY 被丢了。主核 `exec_cost.c` 若做「LIMIT 下推」之类的改写，同样应暴露「下推是否发生」给父层，否则父层无法判断是否需要自己补排序。
3. **解析器需要回调时，用接口而不是字段互访。** `SqlCompilerImpl implements SqlParserCallback` 让「解析器需要编译器回答的问题」变成显式契约。主核 `query/parser.c` 与 `query/exec.c` 之间若有类似需求，应走函数表而不是共享全局。
4. **深长资源清理列表是没有 GC 时的必需品，也是最好的「分配点清单」。** `generateSelect` 的 catch 里那八项恰好列出了这条路径上所有需要手工释放的资源。主核 `exec_scan.c` 之类的地方同样应当把清理写成集中一段，而不是散在各分支。
5. **「优化器只改写不做代价搜索」让计划可预测，也是可测试性的来源。** 规则化的改写可以用「输入模型 → 期望模型」的单元测试覆盖；代价搜索只能测「不劣于某个基线」。主核若要提高计划质量，优先加规则而不是加代价模型，可测性收益更大。
