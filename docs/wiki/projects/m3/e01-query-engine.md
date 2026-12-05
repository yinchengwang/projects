---
project: m3
feature: query-engine
title: 查询引擎三段式与 PromQL、M3QL 两条解析路径
page_type: feature
schema_version: 1
refs:
  - path: src/query/executor/engine.go
    symbols: [NewEngine, ExecuteProm, ExecuteExpr]
  - path: src/query/executor/state.go
    symbols: [ExecutionState, GenerateExecutionState, CreateSource, CreateTransform]
  - path: src/query/parser/promql/parse.go
    symbols: [Parse, promParser, parseState, adjustOffset]
  - path: src/query/parser/m3ql/grammar.peg.go
    symbols: [rulePipeline, ruleExpression, ruleFunctionCall, pegRule]
  - path: src/query/parser/m3ql/types.go
    symbols: [scriptBuilder, newPipeline, newExpression]
  - path: src/query/block/types.go
    symbols: [SeriesMeta, StepIter, Result]
---
## 一句话职责

M3DB 的查询层回答「一段查询文本 → 一串数据块」的转换。它有**两条互不相通的入口**：`ExecuteProm` 把 PromQL 查询原样转交给 `storage.FetchProm`（即走下推的存储层），`ExecuteExpr` 才真正走「编译 → 规划 → 执行」三段式产出 `block.Block`。三条线各有自己的解析器：PromQL 用 `promql` 解析器做 AST 遍历，M3QL 用 PEG 文法（`grammar.peg`）驱动一个 `scriptBuilder` 回调接口。它不负责从 fileset 读字节（那是 `query/storage` 与 dbnode 的 block 读取），也不负责函数的数学实现（那是 `query/functions`）。

## 机制是什么

**三段式：compile → plan → execute，三段各有独立的 opentracing span。** `ExecuteExpr` 依次调 `newRequest(...)`、`req.compile(ctx, parser)`、`req.plan(ctx, nodes, edges)`、`req.generateExecutionState(ctx, pp)`，最后 `state.Execute(queryCtx)`，从 `state.sink.getValue()` 取结果。`Request` 只持有 `engine` / `params` / `fetchOpts` / `instrumentOpts` 四个字段——**它是一个纯粹的「执行上下文携带者」**，不缓存任何中间结果。

**compile 阶段是「解析器 → DAG」。** `req.compile` 只做一件事：调 `parser.DAG()` 拿 `(nodes, edges)`。`pql` 的 `promParser.DAG()` 建一个 `parseState` 然后 `state.walk(p.expr)`，返回 `state.transforms` 与 `state.edges`。**注意这里没有「抽象语法树」这一层的显式对象**——AST 是 `pql` 库给的，M3 自己的中间表示直接就是「变换节点 + 边」构成的 DAG。

**plan 阶段是两级：逻辑计划 → 物理计划。** `req.plan` 先 `plan.NewLogicalPlan(nodes, edges)` 再 `plan.NewPhysicalPlan(lp, r.params)`。`PhysicalPlan` 里有 `ResultStep`（`ResultOp` 类型的终点）、`TimeSpec`、`BlockType`、`Debug` 四个影响执行的字段，还有 `Step(ID)` 按节点 ID 取 `LogicalStep`、`leafNode()` 取叶节点、`createResultNode()` 建终点、`shiftTime()` 整体平移时间。

**执行阶段是「反向构建的流水线」。** `GenerateExecutionState` 从 `pplan.ResultStep.Parent` 开始，先 `transform.NewOptions(OptionsParams{FetchOptions, TimeSpec, Debug, BlockType, InstrumentOptions})`，再 `state.createNode(step, options)` **递归**建节点；每建一个 source 就 append 进 `state.sources`，最后 `newResultNode()` 当 sink 并 `controller.AddTransform(sink)`。**若 `len(state.sources) == 0` 直接报错 `empty sources for the execution state`**——一个没有任何数据源的执行状态是无意义的。

**两条解析路径的产物形态不同。** PromQL 产出 `parser.Nodes` + `parser.Edges`（可直接进 plan）；M3QL 的 PEG 解析器产出的是**一串对 `scriptBuilder` 的方法调用**：`newMacro` / `newPipeline` / `endPipeline` / `newExpression` / `endExpression` / `newBooleanArgument` / `newNumericArgument` / `newPatternArgument` / `newStringLiteralArgument` / `newKeywordArgument`。`scriptBuilder` 接口的注释与实现都是空的——**这个包里只有接口与 mock，具体实现不在本仓**（`types_mock.go` 由 `//go:generate ... mockgen -source=../../parser/m3ql/types.go` 生成）。

## 怎么实现的

**PromQL 的 `walk` 是一个类型 switch，每个 AST 节点类型一个分支。** `AggregateExpr` 分支先递归 `p.walk(n.Expr)` 再 `NewAggregationOperator(n)`，然后 `parser.NewTransformFromOperation(op, p.transformLen())` 建节点、**从 `lastTransformID()` 连一条边到新节点**、append 进 `transforms`。`MatrixSelector` / `VectorSelector` 两个分支都先 `n.Offset = adjustOffset(n.OriginalOffset, p.stepSize)`，再 `NewSelectorFromMatrix` / `NewSelectorFromVector`，然后**额外调一次 `addLazyOffsetTransform(vectorSelector.OriginalOffset)`**。`Call` 分支先特判 `scalar.VectorType`（`vector()` 函数必须恰好 1 个参数，否则报错），其余情况先把每个参数 `unwrapParenExpr` 再按 `n.Func.ArgTypes` 做类型检查。

**offset 对齐是一条 Prometheus 兼容规则。** `adjustOffset` 的实现是 `align := offset % step`，`align == 0` 直接返回原值；否则 `return offset + step - align`——注释说得很清楚：`Prometheus rounds offsets up to step size, e.g. a 61 second offset with a 1 minute stepsize gets rounded to a 2 minute offset`。**这是「向上取整到步长」而不是「四舍五入」**。

**offset 与一元负号都做成 lazy 变换而不是重写查询。** `addLazyOffsetTransform` 用一个 `tt`（`t.Add(offset)`）与一个 `mt`（`meta.Bounds.Start.Add(offset)`）构造 `block.NewLazyOptions().SetTimeTransform(tt).SetMetaTransform(mt)`，再 `lazy.NewLazyOp(lazy.OffsetType, lazyOpts)`。`addLazyUnaryTransform` 类似：`unaryOp == binary.PlusType` 时**直接返回不做任何事**（注释：`if unary type is "+", we do not apply any offsets`），否则用 `vt := func(val float64) float64 { return val * -1.0 }` 加 `SetValueTransform(vt)`。**两者的共同点是「只改变换层，不动原始选择器」**，因此底层仍按原时间范围取数。

**`createNode` 靠类型断言区分三种节点。** 依次尝试 `step.Transform.Op.(SourceParams)`（数据源）、`step.Transform.Op.(ScalarParams)`（标量源）、以及默认的 `CreateTransform`（普通变换）。代码里有一条 `TODO: consider using a registry instead of casting to an interface.`——**作者自己知道这是可扩展性的薄弱点**。

**block 是唯一的中间表示。** `Block` 接口只暴露 `StepIter()` / `SeriesIter()` / `MultiSeriesIter(concurrency)` / `Meta()` / `Info()` 五个方法加 `io.Closer`。`StepIter` 提供「按时间步聚合后的值」（`StepCount()` / `Current() Step`，`Step` 只有 `Time()` 与 `Values()`），`SeriesIter` 提供「按 series 展开的原始值」，`MultiSeriesIter(concurrency)` 按并发度切批（`SeriesIterBatch{Iter, Size}`）。`SeriesMeta` 极简：只有 `Tags models.Tags` 与 `Name []byte`。`Result` 是 `{Blocks []Block, Metadata ResultMetadata}`——**一次查询可以返回多个块（按时间边界切分）**。

**BlockType 有八个值。** `BlockM3TSZCompressed` / `BlockDecompressed` / `BlockScalar` / `BlockTime` / `BlockLazy` / `BlockContainer` / `BlockEmpty` / `BlockTest`。前两个是数据形态，`BlockScalar` 与 `BlockTime` 是「无数据但有规律」的优化形态（`BlockTime` 的注释：`a block with datapoint values given by a function of their timestamps`），`BlockLazy` 是变换包装，`BlockContainer` 是共享元数据的多块集合，`BlockEmpty` 是「有元数据无数据」。

**`ExecuteProm` 是一条完全不同的路径。** 它只有一行：`return e.opts.Store().FetchProm(ctx, query, fetchOpts)`。**PromQL 请求不走 block 引擎，直接交给 storage 层下推**——这是两条入口最本质的差别。

**引擎的指标是「四段计数器 + 四段直方图」。** `engineMetrics` 有 `all` / `compiling` / `planning` / `executing` 四个 `counterWithDecrement`（每个由一对 `start` / `end` 计数器组成，`Inc` 加 start、`Dec` 加 end，相减即「进行中」），以及四条 `tally.MustMakeExponentialDurationBuckets(time.Millisecond, 10, 5)` 的直方图。

## 关键取舍

**源码事实：** `ExecuteProm` 只有一行转调；`scriptBuilder` 在 `types.go` 里只有接口，实现不在本仓（只有 mockgen 生成的 `types_mock.go`）；`addLazyUnaryTransform` 对 `+` 直接 `return nil`；`addLazyOffsetTransform` 对 `offset < 0` 报错、`offset == 0` 跳过；`adjustOffset` 注释明确写「Prometheus rounds offsets up to step size」；`GenerateExecutionState` 在没有 source 时报 `empty sources for the execution state`；`createNode` 里有 `TODO: consider using a registry instead of casting to an interface.`；`BlockType` 有八个枚举；`SeriesMeta` 只有两个字段。

**架构推论：**
- **两条入口意味着两套语义保证。** `ExecuteProm` 走存储下推，能利用存储层的块级裁剪与聚合；`ExecuteExpr` 走 block 流水线，能做函数组合但要把数据拉到内存里做成块。**同一个 PromQL 表达式走哪条路由是 API 层决定的**（`query/api/v1/handler/prometheus` 侧分别调不同入口），这不是引擎自己能选的事。
- **「lazy 变换」是把「语义」与「取数」解耦的关键。** offset 与负号都不改查询本身，只包一层。好处是底层选择器的原始时间范围保持不变，便于缓存与下推；代价是多一层间接，且 `BlockLazy` 类型必须一路被正确处理。
- **M3QL 的「回调式解析」把语法与语义彻底分开。** PEG 解析器只负责「按文法切分并触发回调」，`scriptBuilder` 的实现决定「切分出来的东西怎么变成查询」。这解释了为什么接口里全是 `newPipeline` / `newExpression` 这种哑名字——**解析器对语义一无所知**。代价是这个包的独立可用性为零：没有实现就只是一个语法检查器。
- **offset 向上取整是一个兼容性决定，不是一个数学选择。** 注释直接承认这是为了对齐 Prometheus 行为。任何声称「兼容 PromQL」的实现都必须做同样的取整，否则 61 秒 offset 在两边会给出不同结果。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询路径是**一条**：`query/parser.c` 解析 SQL → `query/exec.c` 建执行计划 → `query/exec_scan.c` / `exec_agg.c` / `exec_group.c` / `exec_batch.c` 执行算子 → `index/btree_cursor.c` 与 `storage/heap_scan.c` 取行。**从解析到取行是一条可追踪的链路，且 `exec_explain.c` 能把计划打印出来**。M3DB 这里要面对两条互不相通的入口：`ExecuteProm` 的转调意味着「PromQL 的语义由 storage 层解释」，而 `ExecuteExpr` 的块流水线意味着「函数语义由 `query/functions` 解释」；**同一个 PromQL 函数在两条路径上的行为是否一致，没有任何代码保证**（一条路径根本没有 block 层）。此外主核的 `SeriesMeta` 等价物是 catalog 里的显式表定义，而 M3DB 的 `SeriesMeta` 只有 `{Tags, Name}`——**没有类型、没有单位、没有 schema**，所有语义都靠调用方约定。主核在这一点的优势是「元数据与数据同源」：`catalog/catalog.c` 里有的列，查询里一定能拿到；M3DB 里「这个 series 的指标类型是 gauge 还是 counter」这件事只能靠名字推断。

## 源码落点

- `src/query/executor/engine.go` —— `engine` 与 `NewEngine`、`ExecuteProm` 的单行转调、`ExecuteExpr` 的四步（`newRequest` → `compile` → `plan` → `generateExecutionState` → `state.Execute`）与 `state.sink.closeWithError`、`engineMetrics` 的四个 `counterWithDecrement` 与四条指数直方图、`counterWithDecrement.Inc` / `Dec` 用 start/end 两个计数器表达「进行中」。
- `src/query/executor/request.go` —— `Request` 的四个字段、`compile` 只调 `parser.DAG()`、`plan` 的两级（`plan.NewLogicalPlan` → `plan.NewPhysicalPlan`）、`params.Debug` 时打印 dag / 逻辑计划 / 物理计划三段日志、三段各自独立的 opentracing span（`compile` / `plan` / `executing`）。
- `src/query/executor/state.go` —— `ExecutionState` 四字段（`plan` / `sources` / `sink` / `storage`）、`CreateSource` 与 `CreateScalarSource` 都先建 `transform.Controller{ID: ID}`、`CreateTransform`、`GenerateExecutionState` 从 `ResultStep.Parent` 起递归建节点并在无 source 时报 `empty sources for the execution state`、`createNode` 的两次类型断言与 `TODO: consider using a registry instead of casting to an interface.`、`Execute`。
- `src/query/parser/promql/parse.go` —— `Parse`（取 `parseOptions.ParseFn()` 解析出 AST 后包成 `promParser`）、`promParser.DAG()` 建 `parseState` 再 `walk`、`parseState` 五字段、`lastTransformID` / `transformLen`、`addLazyUnaryTransform`（对 `+` 早退）、`addLazyOffsetTransform`（`offset == 0` 跳过、`offset < 0` 报错）、`adjustOffset` 的向上取整与 Prometheus 注释、`walk` 的类型 switch（`AggregateExpr` / `MatrixSelector` / `VectorSelector` / `Call` 四支）。
- `src/query/parser/m3ql/grammar.peg.go` —— `pegRule` 枚举（`ruleGrammar` / `ruleMacroDef` / `rulePipeline` / `ruleExpression` / `ruleFunctionCall` / `ruleArgument` / `ruleKeywordSpecifier` / `ruleNesting` 等）、`//go:generate peg -inline -switch src/query/parser/m3ql/grammar.peg`、`m3ql.Execute` 里的 `ruleAction0..N` 分发到 `newMacro` / `newPipeline` / `endPipeline` / `newExpression`。
- `src/query/parser/m3ql/types.go` —— 只有 `scriptBuilder` 一个接口，十个方法（`newMacro` / `newPipeline` / `endPipeline` / `newExpression` / `endExpression` / `newBooleanArgument` / `newNumericArgument` / `newPatternArgument` / `newStringLiteralArgument` / `newKeywordArgument`）。
- `src/query/block/types.go` —— `BlockType` 八值、`Block` 接口（`StepIter` / `SeriesIter` / `MultiSeriesIter` / `Meta` / `Info` / `Close`）、`Iterator` 基础接口与「`Next` 返回 false 后必须查 `Err()`」的注释、`SeriesMeta` 只有 `Tags` 与 `Name`、`SeriesIterBatch`、`StepIter` 与 `Step`（只有 `Time()` 与 `Values()`）、`Builder` 的 `AddCols` / `SetRow` / `PopulateColumns` / `AppendValue` / `AppendValues` / `Build` / `BuildAsType`、`Result{Blocks, Metadata}`、`TimeTransform` / `MetaTransform` / `SeriesMetaTransform` / `ValueTransform` 四个变换函数类型。

## 参考

- [M3DB 官方文档：查询架构](https://m3db.io/docs/architecture/query/)
- [M3DB 官方文档：PromQL 支持](https://m3db.io/docs/query_engine/promql/)
- [PEG 解析器生成器介绍](https://en.wikipedia.org/wiki/Parsing_expression_grammar)
- [Prometheus PromQL 官方文档](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 只有一条查询链路且带 `exec_explain.c` 可打印计划；M3DB 有两条互不相通的入口、包级实现缺失、中间表示只有 `{Tags, Name}` 的极简元数据。对照两者，给 agent 五条工程启示：

1. **一个系统有多条查询入口时，必须显式写出「哪条保证什么」。** `ExecuteProm` 与 `ExecuteExpr` 的语义差异没有任何代码层面的对齐，只能从调用点推断。主核若有「点查」与「范围扫描」两条路径，也应当在接口注释里写明各自的一致性保证与可用函数集。
2. **解析器与语义用回调解耦是好事，但要把「实现缺失」显式化。** `scriptBuilder` 只有接口与 mock，本仓内无人实现。主核若定义类似的扩展点（如 `spi/` 的回调接口），应当在仓库里至少给一个默认实现或 `noop`，否则后来者无法判断这是「留给外部」还是「烂尾」。
3. **兼容性取整规则要引用上游行为并举例。** `adjustOffset` 的注释给了 61 秒 + 1 分钟步长 → 2 分钟的具体例子。主核的 `query/parser.c` 里若有任何为了兼容某方言而做的宽松处理，也应当用同样方式记录。
4. **「lazy 变换」比「改写查询」更容易保证下推有效。** offset 与负号都只包一层而不改选择器，底层取数范围完全不变。主核若要支持「查询改写优化」，应当优先做成计划节点上的变换，而不是重写 AST 后重新解析。
5. **中间表示越简，语义越靠约定。** `SeriesMeta` 只有 `Tags` 与 `Name`，意味着「这个 series 是 gauge 还是 counter」全靠名字推断。主核的 `catalog/catalog.h` 里有显式列类型，这是它的结构性优势——若要在 `query/` 里加任何依赖类型的优化，必须确认类型信息能一路传到算子层，而不是中途退化成「靠名字猜」。
