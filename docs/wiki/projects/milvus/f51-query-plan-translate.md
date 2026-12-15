---
project: milvus
feature: query-plan-translate
title: 查询转译 Plan：表达式到执行计划
page_type: feature
schema_version: 2
refs:
  - path: internal/parser/planparserv2/plan_parser_v2.go
    symbols: [parseExpr, handleInternal, parseExprInner, parseExprTemplateInner, CreateSearchPlanArgs, CreateRetrievePlanArgs, ParseExprParams, validateElementFilterPlacement, CreateSearchScorer]
  - path: internal/parser/planparserv2/parser_visitor.go
    symbols: [NewParserVisitor, translateIdentifierWithText, VisitIdentifier, errNullLiteral]
  - path: internal/parser/planparserv2/utils.go
    symbols: [canBeExecuted]
  - path: internal/parser/planparserv2/expr_cache.go
    symbols: [expressionCache, exprCache, newExpressionCache, estimateASTCacheBytes]
  - path: internal/parser/planparserv2/rewriter/entry.go
    symbols: [RewriteExpr, RewriteExprWithConfig]
  - path: internal/util/segcore/plan.go
    symbols: [SearchPlan, createSearchPlanByExpr, NewSearchRequest, ParsePlaceholderGroup]
  - path: internal/core/src/query/Plan.cpp
    symbols: [CreateSearchPlanByExpr, ParsePlanNodeProto, ProtoParser]
---

# 查询转译 Plan：表达式到执行计划

## 先讲个场景

用户在 SDK 里写下这样一次搜索：在 `city == "上海" AND price > 100` 的过滤条件下，对 `embedding` 向量字段做 `topk=10` 的相似检索。这行字符串此刻还只是一段文本，它既不知道 `city` 是哪一列，也不知道 `price > 100` 该调用哪个比较算子。真正发生的事情是：Proxy 先把这段文本连同集合的 Schema 一起送进转译层，转译层把它编译成一棵带字段 ID、类型、算子的计划树（`planpb.PlanNode`），序列化成 protobuf 后随请求下发到每个 QueryNode；QueryNode 侧再经 CGO 把这份字节流交给 C++ 的 segcore，反序列化成内存执行计划，才在各段上真正跑起来。

这里有个关键分工：**转译层从头到尾不碰任何一行数据**。它只做三件事——读懂文本、查 Schema 把名字换成列 ID、把谓词拼成可执行的算子树。正因为计划里已经把列与算子全部锁定，同一份计划可以原封不动地发给持有不同 segment 的多个节点，执行层拿到计划只管照着跑，不需要再猜任何语义。这一页按 `plan_parser_v2.go`、`parser_visitor.go`、`rewriter/entry.go` 与 `segcore/plan.go` 的真实代码，把「表达式到执行计划」这条链逐段还原。

## 一句话职责

`CreateSearchPlanArgs` 与 `CreateRetrievePlanArgs` 把表达式字符串加 `SchemaHelper` 编译成 `planpb.PlanNode`：搜索计划是 `VectorANNS` 节点（锁定向量字段 ID、向量类型、`QueryInfo` 与谓词子树），查询计划是 `QueryPlanNode`（只携带谓词）；两者都在下发前完成列解析、类型检查、模板回填与重写优化。

## 机制是什么

### 两层编译：Go 产计划，C++ 消费计划

计划不是在一种语言里从头走到尾的，而是跨了语言边界的两级编译。Go 侧 `planparserv2` 负责「文本 → protobuf 计划」，产物是 `planpb.PlanNode`；C++ 侧 `internal/core/src/query/Plan.cpp` 的 `CreateSearchPlanByExpr` 负责「protobuf 计划 → 内存执行计划」，它先调 `ParsePlanNodeProto` 把字节流解成 `proto::plan::PlanNode`，再交给 `ProtoParser(schema).CreatePlan` 生成 C++ 计划对象。两层之间的契约就是那份 protobuf 字节：Go 不再解释执行，C++ 不再重新解析文本。

这条分界带来的直接收益是计划可复用。Proxy 编译一次，N 个 QueryNode 各拿同一份字节自己反序列化；C++ 侧还可以用 `CreateSearchPlanFromPlanNode` 直接从已有的 `PlanNode` 建计划，跳过序列化这一步。代价是 Go 与 C++ 必须共同遵守同一份 proto 定义，任何字段语义变更都要两边对齐。

### 三段流水线：词法语法、语义转译、重写优化

Go 侧的编译本身又分三段。`handleInternal` 把表达式串经 `convertHanToASCII` 规范化后交给 ANTLR 词法与语法分析，得到一棵 `IExprContext` 语法树；`handleExprInternal` 用 `NewParserVisitor(schema, args)` 让访问者遍历语法树，把标识符换成 `ColumnExpr`、把字面量换成 `ValueExpr`、把比较换成 `UnaryRangeExpr` 或 `BinaryRangeExpr`，得到 `ExprWithType`；最后 `parseExprInner` 调 `rewriter.RewriteExpr` 对生成的 `planpb.Expr` 做常量折叠与逻辑归一化。三段职责严格分开：第一段只认语法，第二段才查 Schema，第三段只改计划树而不再看文本。

### SLL 两段式解析：快路径与精确回退

`parseExpr` 不是一上来就用完整的 LL 预测。它先用 SLL 模式加一个一次性 `probe` 监听器试解析，绝大多数无歧义的过滤表达式在这一步就能干净通过，直接返回语法树；只有当 `probe` 报了错（可能是真语法错，也可能是 SLL 的误判），才把 token 流 `Seek(0)` 回卷、换上真正的错误监听器和 LL 模式重解析一遍。注释里写得很直白：不采用 `BailErrorStrategy`，是因为 antlr-go 的实现会走到未实现的 `ParseCancellationException` 路径而直接 panic，所以用「探针报错」代替「中断解析」来判定回退。这既保住了常见路径的速度，又没有牺牲错误信息的准确性。

### AST 缓存与错误缓存

`handleInternal` 开头查 `exprCache()`，命中就直接返回缓存的 AST 或错误。这个缓存是 `expressionCache`：底层是带 TTL 的 `expirable.LRU`，默认上限 64 MiB、单条上限 8 MiB、十分钟过期。值得注意的是**错误也会被缓存**——反复提交同一个非法表达式不会反复走一遍完整解析。缓存成本由 `estimateASTCacheBytes` 估算，把表达式串长度、规范化后的 UTF-32 缓冲、token 数与解析树节点都算进去（每个 token 按 256 字节保守计）。淘汰时 `onEvict` 回调扣减 `currentBytes`，因为这个回调可能在后台 TTL 清理时触发，所以记账用原子量而不加锁，避免与 `mu` 形成锁序反转。

### 模板值：占位符与回填

用户可以用 `{value}` 这样的模板占位符提交计划模板，真正的值稍后再填。`UnmarshalExpressionValues` 把模板值表转成 `GenericValue` 映射，`fillExpressionValueWithBudgetAndSchema` 回填到计划树中。回填走的是同一套 Schema 校验，所以模板里写错的列名在填值那一刻就会暴露，不会被推迟到执行期。`MembershipPreflightBudget` 则给主谓词与所有 scorer 过滤器共享一份配额和校验缓存，避免一处超限另一处却放行。

### rewriter：常量折叠与逻辑归一化

`RewriteExpr` 先看 `EnabledOptimizeExpr` 开关，然后依次做 `normalizeTermExprs`、`normalizeEmptyArrayComparisons`，再由 visitor 遍历。它把同操作的 AND/OR 链一次性 `flattenLogicalExpr` 展平（避免左深链被反复展平成 O(N²)），做等值合并成 IN、范围合并、公因子提取、常量吸收（`false AND X → false`、`true OR X → true`），最后 `buildBalancedBinary` 重建成树高 O(log N) 的平衡树。单值 `IN [x]` 改写成 `== x`，`NOT IN [true, false]` 在非可空列上折成恒假。这些改写都在计划层面完成，执行层看到的已经是规范化后的算子。

<figure class="wiki-viz" data-viz="milvus-plan-translate-layers" data-kind="arch-layers" data-title="解析、转译、执行三层依赖方向：转译层只产计划，执行层只跑计划"></figure>

## 数据结构长什么样

### ExprWithType：转译期的中间产物

访问者遍历语法树时并不直接产出 protobuf，而是产出 `ExprWithType`。它带三个字段：`expr` 是 `planpb.Expr`（最终计划片段），`dataType` 是表达式结果的 Schema 类型，`nodeDependent` 标记这个表达式是否还依赖某个节点/列。这三个字段决定了一段表达式能不能当谓词：只有布尔类型且 `nodeDependent` 为假，才算一个可独立执行的判定。`canBeExecuted` 就是这条判定的实现，注释里强调它同时检查类型与节点依赖。

### planpb.Expr 与 PlanNode 的 oneof

`planpb.Expr` 用 protobuf oneof 表达算子形态：`ColumnExpr`（列引用）、`ValueExpr`（常量）、`UnaryRangeExpr`（单值比较）、`BinaryRangeExpr`（区间比较）、`TermExpr`（IN 列表）、`BinaryExpr`（AND/OR）、`UnaryExpr`（NOT）、`NullExpr`、`ElementFilterExpr` 等等。计划树就是这些节点递归嵌套成的。`PlanNode` 同样用 oneof 区分形态：`PlanNode_VectorAnns` 装向量搜索，`PlanNode_Query` 装条件查询。

### ColumnInfo：把名字锁成列 ID

`translateIdentifierWithText` 是「名字 → 列」的落地点。它先做 `decodeUnicode`，再对裸 `null`/`NULL` 做保留字拦截（`errNullLiteral`），然后用 `GetFieldFromNameDefaultJSON` 查 Schema——这个名字很关键，它意味着未声明的动态列会回落到 JSON 路径，而不是直接报未知列。查到字段后填出 `ColumnInfo`：`FieldId`、`DataType`、`IsPrimaryKey`、`IsAutoID`、`NestedPath`、`IsPartitionKey`、`IsClusteringKey`、`ElementType`、`Nullable`。从这一刻起，计划里不再有「city」这个字符串，只有字段 ID 与类型。文本字段还会在这里被显式拒绝（`filter on text field ... is not supported yet`），因为全文检索走的是另一条执行路径。

### VectorANNS 与 QueryPlanNode

搜索计划的 `VectorANNS` 节点把一次检索的全部不变量钉在一处：`VectorType`（由 Schema 字段类型映射成枚举，含 Binary/Float/Float16/BFloat16/Sparse/Int8 与 ArrayOfVector 的 EmbList 变体）、`Predicates`（转译好的谓词子树）、`QueryInfo`（topk、度量、搜索参数）、`PlaceholderTag` 固定为 `$0`（向量值以占位符形式单独传）、`FieldId`（目标向量字段）。`QueryPlanNode` 则只有 `Predicates`，因为条件查询没有向量。`PlanOptions.ExprUseJsonStats` 记录本次是否走 JSON 统计信息，由 `ParseExprParams` 从配置与模板值里算出来。

### ExpressionCache：按字节记账的 LRU

`expressionCache` 持有 `expirable.LRU[string, cachedExprEntry]` 与一个原子计数器 `currentBytes`。缓存键是原始表达式串，值是 AST 或错误加成本。它的三层上限（总字节、单条字节、条数）分别由 `ExprParseCacheMaxBytes`、`ExprParseCacheMaxEntryBytes`、`ExprParseCacheMaxEntries` 控制。这种设计让「同一条谓词在成百上千个请求里重复出现」的场景几乎不再付解析代价，而超大表达式因为单条上限被直接跳过，不会挤掉其他缓存。

### PlanOption 与 scorer 的挂载位

`PlanNode` 除了 oneof 里的核心节点，还有两个平级字段值得留意。`PlanOptions.ExprUseJsonStats` 是个布尔开关，决定执行期能否用 JSON 列的统计信息加速过滤；它由 `ParseExprParams` 同时读全局配置和本次模板值表算出，因此同一份表达式在不同请求里可能带不同的优化开关。`Scorers` 与 `ScoreOption` 则挂打分器列表与打分选项：`CreateSearchScorer` 把 rerank 函数翻译成 `planpb.ScoreFunction`，其中 Boost 类型还会先把随机种子的字段名换成字段 ID。这些字段跟谓词子树一起被序列化下发，保证执行层拿到的计划是完整自洽的——不需要再回 Proxy 查任何配置。

### 从文本到 protobuf 的形态变化

把整条链按数据形态看一遍会更清楚。入口是 UTF-8 文本串；`convertHanToASCII` 后仍是文本，只是字符规范化了；ANTLR 输出 `IExprContext` 语法树，节点上挂着 token 与上下文；访问者输出 `ExprWithType`，这时第一次出现类型与列 ID；`planpb.Expr` 是纯 protobuf 算子树，类型与 ID 都固化在消息字段里；最后 `PlanNode` 把谓词与向量搜索参数装进一个可序列化的消息。每一层都丢弃上一层的一部分信息，同时补上一层的新语义——这正是「编译」的含义。

<figure class="wiki-viz" data-viz="milvus-plan-node-relate" data-kind="graph-relate" data-title="计划节点到列与算子的指向：每个节点指一列一运算，校验在下发前集中完成"></figure>

## 怎么实现的

### 第一步：入口接收表达式与向量字段

`CreateSearchPlanArgs` 收六个参数：`SchemaHelper`、表达式字符串、`vectorFieldName`、`QueryInfo`、模板值表与可选的打分函数，外加 `ParserVisitorArgs`。空表达式的 `parse` 闭包直接返回 `nil` 谓词——这表示不过滤，后续计划里 `Predicates` 为空，执行层按全量候选处理。非空则进 `parseExprInner`。

### 第二步：先备好全局预算

入口第一件事是检查 `visitorArgs.MembershipBudget`，如果为空就用 `NewMembershipPreflightBudget()` 建一个。注释点明这是「整个计划一份预算」：主谓词和后面 `CreateSearchScorers` 解析的每个过滤器共享同一份配额与校验缓存。这样 seg scorer 过滤器与主谓词的超限行为一致——源码里专门提到，早期版本用 `WrapErrQueryPlan` 会把 scorer 侧的 2201 错误覆盖成主谓词的 1102，改成 `merr.Wrap` 后才保留原始码。

### 第三步：parseExprInner 串起四个子阶段

`parseExprInner` 依次调用 `parseExprTemplateInner`（语法加语义，产出谓词）、`UnmarshalExpressionValues`（模板值反序列化）、`fillExpressionValueWithBudgetAndSchema`（回填加校验）、`OnParsedExpr` 回调（让调用方观察解析结果）、`rewriter.RewriteExpr`（重写优化）、`validateElementFilterPlacement`（元素过滤器位置校验）。任何一个子阶段返回错误就直接中止，不会带着半成品计划往下走。

### 第四步：handleInternal 查缓存并规范化字符

`handleInternal` 先检查缓存是否启用、能否命中；命中就把缓存值转成 AST 或错误直接返回。未命中时先 `convertHanToASCII` 把全角字符规范化，再创建错误监听器、从池里取 lexer 与 parser，依次检查词法错误、语法错误，最后还要确认 `parser.GetCurrentToken()` 是 EOF——否则说明表达式后面还有多余 token，报 `invalid expression`。成功时按估算成本把 AST 放进缓存。

### 第五步：两段式语法分析

`parseExpr` 用 SLL 快路径试解析：换上一次性 `probe` 监听器、设 `PredictionModeSLL`、调 `parser.Expr()`；探针没报错就返回。报错则把 token 流回卷、重置解析器内部状态、换真监听器与 LL 模式再解析一次。这里不用 `BailErrorStrategy` 的原因写在注释里：antlr-go 那条路径会命中未实现的 panic。

### 第六步：ParserVisitor 做语义转译

`handleExprInternal` 用 `defer recover` 把访问者里的 panic 兜成 `unsupported expression` 错误。空表达式直接返回 `trueLiteral`（一个布尔真值的 `ExprWithType`）。否则让 `ast.Accept(visitor)` 得到 `ExprWithType`。访问者对标识符走 `translateIdentifierWithText`，对字面量走 `VisitBoolean` 之类的方法，逐节点把语法树翻译成带类型与列 ID 的计划片段。

### 第七步：布尔判定与独立常量折叠

`parseExprTemplateInner` 拿到谓词后先 `getError`/`getExpr`，再做 `canBeExecuted` 检查。单独一个布尔字面量是个特例：它虽然 `nodeDependent` 为假，但形态是 `ValueExpr` 而非谓词算子，所以这里单独识别并把 `true` 换成 `alwaysTrueExpr()`、`false` 换成 `alwaysFalseExpr()`，然后清掉 `nodeDependent`。其余不满足条件的表达式报 `predicate is not a boolean expression`，并带上实际数据类型。

### 第八步：回填模板值与共享预算

`fillExpressionValueWithBudgetAndSchema` 把模板表里的真实值填进计划树。它接收前面备好的 `MembershipBudget`，因此主谓词内部的 membership 类表达式（如大 IN 列表）与其他 scorer 过滤器共用同一份预算。回填阶段会再次用 Schema 校验值与列类型的兼容性，把类型错配挡在下发前。

### 第九步：rewriter 归一化计划树

`RewriteExpr` 依配置开关跑重写。它先归一化 TermExpr 与空数组比较，再把二元逻辑链展平、逐个操作数递归优化、合并且提公因子、折叠常量、重建成平衡树。最终形态比原始语法树更紧凑、更容易被 C++ 侧高效执行——比如 `a==1 OR a==2` 会合并成 `a IN [1,2]`，单值 IN 又变成 `==`。

### 第十步：元素过滤器位置校验

`validateElementFilterPlacement` 用 `walkExpr` 扫整棵树：只要发现非根位置出现 `ElementFilterExpr`，就报 `element_filter must be the top-level filter expression; combine document-level predicates with AND`。C++ 侧只能在计划节点层构造元素过滤器，没法解析嵌在其他表达式里的实例，所以这条限制必须在下发前拦住。注意校验放在重写之后：像 `true OR element_filter(...{value}...)` 这种模板，缺值要能在折叠成 true 之前先报出来。

### 第十一步：向量字段解析与类型映射

谓词处理完，`CreateSearchPlanArgs` 用 `schema.GetFieldFromName(vectorFieldName)` 找目标字段，找不到直接返回错误。接着 `typeutil.IsVectorType` 确认它是向量类型，再按 `DataType` 映射到 `planpb.VectorType` 枚举；`ArrayOfVector` 还要按 `ElementType` 二次映射到 EmbList 变体，非法元素类型单独报错。这一串映射把「用户传的字段名」彻底变成「计划里的字段 ID 加类型枚举」。

### 第十二步：打分器与互斥检查

`CreateSearchScorers` 解析 `FunctionScore` 配置，产出 scorer 列表与选项。若存在段内打分器，同时请求又带 `GroupByFieldId != -1` 或 `SearchIteratorV2Info != nil`，就直接拒绝——段内打分与分组、迭代器搜索互斥。打分器的过滤器也走 `parseExprInner`，与主谓词共享预算，但错误包装方式不同（见第二步）。

### 第十三步：组装 PlanNode 并序列化

所有部件齐备后组装 `planpb.PlanNode`：`VectorAnns` 填 `VectorType`、`Predicates`、`QueryInfo`、`PlaceholderTag: "$0"`、`FieldId`；外层填 `Scorers`、`ScoreOption`、`PlanOptions.ExprUseJsonStats`。`CreateRetrievePlanArgs` 走更简单的路径，只装 `QueryPlanNode{Predicates}`。调用方把这个 `PlanNode` 序列化成 protobuf 字节，放进 `querypb.SearchRequest.Req.SerializedExprPlan` 下发。

### 第十四步：C++ 侧反序列化与执行

QueryNode 的 `NewSearchRequest` 从请求里取出 `SerializedExprPlan`，调 `createSearchPlanByExpr`；后者经 CGO 调 `C.CreateSearchPlanByExpr`，把返回的 `CStatus` 用 `ConsumeCStatusIntoError` 翻译。成功后得到 `SearchPlan` 包装对象，再校验请求里的度量名与计划里 `GetMetricType()` 一致、用 `GetFieldID` 取字段 ID、`ParsePlaceholderGroup` 解出向量占位符的值。C++ 侧 `CreateSearchPlanByExpr` 用 `ParsePlanNodeProto` 读字节流（设了很大的递归上限），再交给 `ProtoParser.CreatePlan` 生成最终内存计划。到这里，文本才算真正变成可执行计划。

## 一次操作里数据怎么变

还是用开头那个例子。集合 Schema 有 `city`（VARCHAR）、`price`（FLOAT）、`embedding`（FLOAT_VECTOR，维度 768）三列，用户提交 `city == "上海" AND price > 100`。

**语法阶段**：ANTLR 把串切成标识符、字面量与运算符，产出 `IExprContext` 树，`And` 节点下挂着两个比较子树。探针 SLL 解析无错，直接返回 AST。

**语义阶段**：`ParserVisitor` 访问左侧 `city`，`translateIdentifierWithText` 查 Schema 得到 `FieldId=101, DataType=VARCHAR`，产出 `ColumnExpr`；字面量 `"上海"` 变成 `ValueExpr`；两者合成 `UnaryRangeExpr(Op=Equal)`。右侧 `price` 得到 `FieldId=102, DataType=FLOAT`，与 `100` 合成 `UnaryRangeExpr(Op=GreaterThan)`。两棵子树合成 `BinaryExpr(Op=LogicalAnd)`，整个 `ExprWithType` 的 `dataType=Bool`、`nodeDependent=false`，通过 `canBeExecuted`。

**回填与重写**：没有模板占位符，`fillExpressionValue` 什么也不改；`rewriter` 检查 AND 链只有两个操作数，不做等值合并，重建后树高不变。

**组装**：`GetFieldFromName("embedding")` 得到 `FieldId=103`、`DataType=FLOAT_VECTOR`，映射成 `planpb.VectorType_FloatVector`。`VectorANNS` 节点带上 `Predicates=那棵 AND 树`、`FieldId=103`、`PlaceholderTag="$0"`、`QueryInfo{topk:10, metricType:"COSINE"}`。

**下发与执行**：序列化后发到三个 QueryNode。每个节点各自 `ParsePlanNodeProto` 解出同一棵树，`ProtoParser` 把它转成 C++ 表达式对象，执行时先对每行算 `city == "上海"`、再算 `price > 100`，两者都为真的行才进入向量距离计算。同一份计划在三个节点上语义完全一致——这就是「计划可跨段复用」的实质。

再看几种变体帮助理解边界。若用户写的是 `city in ["上海", "北京"]`，语法树里是 `TermExpr`，rewriter 在优化开启时保留 IN 形态（两个值不适合合并），执行层一次扫描同时比对两个值。若用户写 `city == "上海" OR city == "北京"`，rewriter 会把同列等值 OR 合并成同一个 IN 表达式，计划节点数减少，执行层只走一次列比较。若用户提交的是模板 `city == {city}` 加值表 `{"city": "上海"}`，解析阶段产出的是带模板标记的算子树，回填阶段才把 `ValueExpr` 填进去，最终执行形态与直接写字符串完全一样——这正是模板能为同一查询形态复用解析结果的原因。

若用户查询的 `city` 并未在 Schema 里声明、但集合开了动态字段，`translateIdentifierWithText` 里的 `GetFieldFromNameDefaultJSON` 会把它当成 JSON 路径访问，计划里落成一个带 `NestedPath` 的列引用；而没有开动态字段的集合会在这一步直接报未知字段。这个差异完全发生在转译期，执行层看到的计划已经明确知道该按普通列还是按 JSON 路径取值，不需要在每行上做判断。这三个变体共同说明一件事：表达式到计划的转译是一次性的语义决策，把后续每行的开销前置到了入口。

## 关键取舍

**先编译后下发，而不是把表达式串发给每个段。** 每个段各自解析同一串既浪费 CPU，又可能因 Schema 版本差异产生不同解释。编译一次、下发计划的代价是 Go 与 C++ 必须共享 proto 契约。

**SLL 快路径加 LL 回退，而不是只用 LL。** 完整 LL 预测对每条表达式都付最贵代价，而绝大多数过滤串没有歧义。两段式让常见请求走轻路，回退只在探针报错时发生，代价是探针与回退两套监听器的代码要保持一致。

**AST 与错误都缓存。** 命中缓存省掉整条解析链，错误缓存还防住恶意 repeated bad request。代价是缓存键只认原始串，语义等价但写法不同的表达式无法合并，而且大表达式受单条上限直接跳过。

**名字到列 ID 在转译期锁定。** 计划里只有 FieldId 与类型，执行期不再查名字。这让计划跨段稳定，也意味着 Schema 变更后旧计划必须失效重建。

**重写优化集中在一处。** 常量折叠、等值合并、公因子提取都在 `rewriter` 里做，执行层只面对规范化的算子树。代价是重写逻辑本身必须保证语义等价，尤其是对可空列与布尔域的边界处理。

**元素过滤器强制顶层。** 位置限制换来实现简单，用户必须用 AND 把文档级谓词与元素过滤器组合，不能用 OR。

## 边界与常见误解

**误解一：计划里还保留用户写的列名。** 不保留。`translateIdentifierWithText` 已经把名字换成 `ColumnInfo{FieldId, DataType,...}`，计划里只有 ID。

**误解二：执行层会重新解析表达式文本。** 不会。下发的是 protobuf 计划字节，C++ 侧 `ParsePlanNodeProto` 直接解成 `PlanNode`，不再碰 ANTLR。

**误解三：未知列名在查询执行时才报错。** 不对。`GetFieldFromNameDefaultJSON` 在转译期就查 Schema：非动态集合上未知字段直接报错；动态集合上会回落到 JSON 路径而不是立即拒绝——这是有意的兼容行为，不是漏检。

**误解四：裸 `NULL` 可以当字段用。** 不行。`errNullLiteral` 把它当保留字拦下并提示改用 `is null`；只有 legacy 集合里真存在一个名为 null 的声明字段才放行。

**误解五：文本字段可以直接用 `==` 过滤。** 不行。转译期就报 `filter on text field ... is not supported yet`，全文检索走专门的匹配表达式路径。

**误解六：`x IN [1]` 和 `x == 1` 在执行层是两种算子。** 重写器会把单值 IN 折成 `==`，最终计划里是同一种 `UnaryRangeExpr`，省掉 SIMD 过滤器的初始化开销。

**误解七：模板值在解析完成后才检查类型。** 不是。`fillExpressionValueWithBudgetAndSchema` 回填时就用 Schema 校验类型，错配在计划下发前暴露。

**误解八：动态字段的未知名字等于错别字被放过。** 不是。`GetFieldFromNameDefaultJSON` 的回落只发生在集合开启动态字段时，且回落的目标是 JSON 路径而不是「模糊匹配相似列名」。关了动态字段照样报未知字段，执行期也绝不会凭字符串相似度猜一个列。

**误解九：rewriter 的等值合并会改变逻辑语义。** 不会。`combineOrEqualsToIn`、`combineAndRangePredicates` 等改写都要求操作数语义等价，还会保留 `IsTemplate` 标记；可空列上的布尔域折叠另有 `canFoldPredicateToBoolConstant` 守卫，避免把三值逻辑错误地折成二值常量。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/parser/planparserv2/plan_parser_v2.go` | `handleInternal` / `parseExpr` | 缓存查询、字符规范化与 SLL/LL 两段式解析 |
| `internal/parser/planparserv2/plan_parser_v2.go` | `parseExprInner` / `CreateSearchPlanArgs` | 四阶段串联与 VectorANNS 计划组装 |
| `internal/parser/planparserv2/parser_visitor.go` | `translateIdentifierWithText` / `errNullLiteral` | 名字换列 ID、空值保留字与文本字段拦截 |
| `internal/parser/planparserv2/utils.go` | `canBeExecuted` | 谓词的布尔类型与节点依赖判定 |
| `internal/parser/planparserv2/expr_cache.go` | `expressionCache` / `estimateASTCacheBytes` | 按字节记账的 AST/错误缓存 |
| `internal/parser/planparserv2/rewriter/entry.go` | `RewriteExpr` | 逻辑归一化、常量折叠与平衡树重建 |
| `internal/util/segcore/plan.go` | `createSearchPlanByExpr` / `NewSearchRequest` | CGO 下发计划字节、度量校验与占位符解析 |
| `internal/core/src/query/Plan.cpp` | `ParsePlanNodeProto` / `ProtoParser` | C++ 侧反序列化并生成内存执行计划 |

## 参考

- [Milvus 源码：plan_parser_v2.go](https://github.com/milvus-io/milvus/blob/master/internal/parser/planparserv2/plan_parser_v2.go)：表达式解析、缓存与 PlanNode 组装的主入口。
- [Milvus 源码：parser_visitor.go](https://github.com/milvus-io/milvus/blob/master/internal/parser/planparserv2/parser_visitor.go)：标识符到 ColumnInfo 的语义转译。
- [Milvus 文档：布尔表达式规则](https://milvus.io/docs/boolean.md)：用户侧谓词语法与支持的算子。

<figure class="wiki-viz" data-viz="milvus-plan-validate-fork" data-kind="flow-chart" data-title="计划校验失败的拦截分支：未知列在转译期报错、执行期不猜"></figure>

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的查询解析也面临「文本谓词怎么变成可执行算子」的问题；Milvus 的做法给出了五条可借鉴的工程经验：

1. **计划是跨节点/跨语言的稳定契约。** 把语义在入口处一次性固化成结构化计划，下游只消费不解释，是分布式与多语言系统共同的解耦手段。给 agent 设计跨进程任务时，也应该下发已解析的任务描述而不是原始提示串。
2. **快路径要配可验证的回退条件。** SLL 探针报错才回退 LL，前提是两个模式对合法输入结果一致；这种「用探针判定是否需要精确路径」的思路，适用于任何要兼顾吞吐与正确性的解析/推理管线。
3. **语义校验必须前置。** 列名、类型、算子兼容性都在转译期检查，执行期不做猜测。把错误拦在最靠近用户的阶段，能大幅降低分布式排障成本——agent 工具调用的参数校验同理。
4. **缓存要按真实成本记账。** AST 与错误都缓存、按 token 数估算字节、单条上限防大对象挤兑，这套记账方式可以直接搬到 LLM 提示模板或工具调用计划的缓存上。
5. **优化集中且可关闭。** `RewriteExpr` 把等价改写收在一处并由配置开关控制，既保证执行层简单，又能在出现语义争议时快速回退到未优化路径。
