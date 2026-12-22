---
project: vespa
feature: tensor-expression-ranking
title: 张量表达式组合：排序式里的算子嵌套与求值
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/features/rankingexpressionfeature.cpp
    symbols: [RankingExpressionBlueprint, setup, prepareSharedState, createExecutor, InterpretedRankingExpressionExecutor, UnboxingInterpretedRankingExpressionExecutor, CompiledRankingExpressionExecutor, LazyCompiledRankingExpressionExecutor, FastForestExecutor]
  - path: searchlib/src/vespa/searchlib/features/rankingexpressionfeature.h
    symbols: [RankingExpressionBlueprint]
  - path: eval/src/vespa/eval/eval/interpreted_function.h
    symbols: [InterpretedFunction, Instruction, Context]
  - path: eval/src/vespa/eval/eval/interpreted_function.cpp
    symbols: [InterpretedFunction, eval, compile_tensor_function]
  - path: eval/src/vespa/eval/eval/make_tensor_function.cpp
    symbols: [TensorFunctionBuilder, make_tensor_function, make_inject, make_reduce, make_map]
  - path: eval/src/vespa/eval/eval/optimize_tensor_function.cpp
    symbols: [optimize_tensor_function]
  - path: eval/src/vespa/eval/eval/compile_tensor_function.h
    symbols: [compile_tensor_function]
---

# 张量表达式组合：排序式里的算子嵌套与求值

## 先讲个场景

排序配置里写下一行看起来像数学公式的表达式：把文档属性里存的向量、查询时带来的向量、以及一个权重张量连起来先做 `join`，再对若干维度做 `reduce`，外面套一层 `map` 做非线性变换，最后归约成一个数作为第一阶段的分数。这一行被配置成 `RankingExpressionBlueprint` 的一项特征（模板名 `rankingExpression`），由排序框架在建立特征执行计划时调用它的 `setup`：取出脚本、解析成 `Function` 抽象语法树、检查每个算子的输出类型、确认可求值性，再决定走解释执行还是原生编译。等到逐文档打分时，执行器对每个候选文档调用一次同一个已准备好的函数，往输入里填入这个文档的属性张量与查询参数，函数返回一个 `Double`，写进特征的 `out` 输出槽。整页讲的就是这条从「一行嵌套的排序脚本」到「每候选一次求值、一个标量分」的路。

## 一句话职责

`RankingExpressionBlueprint` 把排序配置里的一段 Vespa 表达式（含 join、reduce、map 等张量算子任意嵌套）在准备期编译成可复用的求值函数；每个候选求值时把文档与查询特征作为输入注入，按嵌套结构逐层算出中间张量，顶层若归约为标量则输出一个数值。

## 机制是什么

### 表达式在排序框架里就是一个特征蓝图

`RankingExpressionBlueprint` 继承 `fef::Blueprint`，构造时 `Blueprint("rankingExpression")`。它的 `setup` 先决定脚本从哪来：优先把名为 `rankingScript` 的属性串起来，其次按 `expressionName` 去查命名表达式，再次取 `params[0]`，都没有则 `fail("No expression given.")`。解析用 `Function::parse(script, rankingexpression::FeatureNameExtractor())`——第二个参数是特征名提取器，把脚本里的符号当成待注入的输入。

### 输入注入：`defineInput`

解析后蓝图对 AST 的每个参数调用 `defineInput(名字, AcceptInput::ANY)`，把排序框架里同名特征的输出类型登记为输入。若是普通数值，输入类型记为 `double_type()`；若是张量（`is_object()`），记入 `input_types` 并把 `do_compile` 置为假——带张量的表达式走解释器。若某参数解析不到对应特征，登记 `dependency_error` 并让 `setup` 返回 `false`，表示这不是错误而是依赖尚未就绪。举脚本 `reduce(join(tensor(doc, x[4]), tensor(q, x[4]), f(x, y)(x * y)), x, sum)` 为例，它的参数是 `doc` 与 `q` 两个张量输入，`f(x, y)(x * y)` 是一个 lambda 参数，都会被 `defineInput` 问到。

### 类型推导：编译之前先把每个节点的类型算出来

所有输入类型收集完后，`NodeTypes node_types(*rank_function, input_types)` 递归推导 AST 上每个节点（包括 lambda 体）的结果类型；`node_types.get_type(rank_function->root())` 取根节点类型。若根类型是 `error_type()` 或任何节点出了类型问题，`setup` 打印每条 `node_types.errors()` 后 `fail("ranking expression contains type errors: ...")`。类型推导是嵌套表达式报错的集中点：内层 `join` 的两个参数张量如果没有公共维度且连接符不适用于它们，或宽度不一致的稠密维度试图配对，或者 `reduce` 请求的维度名不在输入类型里，这里就会得到错误类型而不是等到运行时。

<figure class="wiki-viz" data-viz="vespa-tensor-expr-type-mismatch" data-kind="flow-chart" data-title="张量表达式类型不匹配时在哪一层断裂"></figure>

### 选路：解释器、原生编译、GBDT 快路径

判完类型后，`setup` 用 `CompiledFunction::detect_issues` 与 `InterpretedFunction::detect_issues` 分别探测两条求值路径能否承接这棵树。规则是：若当前选择原生编译、编译路径报告问题而解释器没有，就关掉编译（`do_compile = false`）并记录 debug 日志；最后按下定决心使用的路径收集问题，有问题则 `fail("ranking expression cannot be evaluated: ...")`。所以一个仅含数值、编译友好的表达式走 `CompileCache::compile(*rank_function, PassParams::LAZY 或 ARRAY)`；含张量对象或含编译不支持的节点则走 `new InterpretedFunction(FastValueBuilderFactory::get(), *rank_function, node_types)`。另有一个 `FastForest::try_convert` 快路径：仅当 `do_compile` 为真且 `eval::UseFastForest` 属性允许时尝试，把可识别的树形模型表达式转成森林求值器。树模型表达式之外，其余算术表达式不进入该路径。

### 输出类型：数值还是张量对象

`FeatureType output_type = (do_compile || _should_unbox) ? FeatureType::number() : FeatureType::object(root_type)` 后 `describeOutput("out", ..., output_type)`。走原生编译的表达式必须全为双精度，所以输出是数值。走解释器时，若根类型是 `Double` 则设 `_should_unbox = true`，运行时取 `eval(...).as_double()`；若根类型还是张量，则按对象输出，留给下一个同样按对象读输入的表达式。这就是嵌套的最后一步「归约成单值分」为什么离不开顶层归约：不归约，输出就是张量而不是数值。

### 求值器的种类与每候选一次调用

`createExecutor` 按准备结果分派：`_intrinsic_expression`（被 `ExpressionReplacer` 换成内置算子替身的）交给替身；`_interpreted_function` 生成 `InterpretedRankingExpressionExecutor` 或 `UnboxingInterpreted...`；`_fast_forest` 生成 `FastForestExecutor`；其余按 `_compile_token` 的 `PassParams` 生成 `CompiledRankingExpressionExecutor`（数组参数）或 `LazyCompiledRankingExpressionExecutor`（惰性参数）。所有执行器都 `isPure() == true`。每次 `execute(docId)` 所做的工作只是把当前文档的输入交给函数：编译版把 `inputs().get_number(i)` 拷进 `_params` 后调 `_ranking_function(_params.data())`；惰性编译版调 `_ranking_function(resolve_input, make_ctx(inputs()))`；解释版调 `_function.eval(_context, _params)` 并写入对象或数值输出。

## 数据结构长什么样

### 蓝图的准备产物

| 成员 | 类型 | 谁填、何时用 |
|---|---|---|
| `_intrinsic_expression` | `IntrinsicExpression::UP` | `setup` 里 `maybe_replace` 命中时填；求值走替身 |
| `_interpreted_function` | `InterpretedFunction::UP` | 解释路径在 `setup` 里构造，按每查询执行器复用 |
| `_fast_forest` | `FastForest::UP` | 仅当编译路径且允许时由 `try_convert` 生成 |
| `_compile_token` | `CompileCache::Token::UP` | 编译路径 `CompileCache::compile` 返回的句柄，持有编译结果 |
| `_input_is_object` | `std::vector<char>` | 逐输入标记是特征对象还是数值 |
| `_should_unbox` | `bool` | 解释结果的根类型为 `Double` 时为真 |

### `InterpretedFunction` 的内部状态

解释函数构造时把 `TensorFunction` 编译成线性指令序列 `_program`（`std::vector<Instruction>`），每条 `Instruction` 是一个 `op_function` 函数指针加一个 64 位的立即数 `param`。与每条指令同时存在的是 `State`：一个 `ValueBuilderFactory&`、当前参数 `LazyParams*`、一个 `Stash`（指令产生的 `Value` 对象都从这儿分配、在 stash 生命周期内有效）、一个 `std::vector<Value::CREF> stack` 求值栈、程序计数器 `program_offset` 与 `if_cnt`。`Context` 仅包着一个 `State`，头文件注释写明「结果只在 context 析构或重用之前有效」。

### `TensorFunction` 树：节点即算子

`make_tensor_function` 把 AST 转成 `TensorFunction` 节点树：`TensorFunctionBuilder` 遍历 AST 借助 `stack` 自底向上组合节点。`make_inject` 为输入符号造 `tensor_function::inject(type, param_idx, ...)`；`make_reduce` 取栈顶造 `tensor_function::reduce(a, aggr, dimensions, ...)`；`make_map` 取栈顶造 `tensor_function::map(a, function, ...)`；余下的 join、concat、const 等同理。`make_tensor_function.cpp` 末尾 `root.traverse(builder); CHECK(builder.stack.size() == 1); return builder.stack[0];`——栈里恰好剩一个是合法表达式的直观体现。

### 优化阶段：嵌套结构可能被折叠

`optimize_tensor_function` 对 `TensorFunction` 树跑一遍优化器 `run_optimize_pass`，每个节点依次尝试多种融合优化：`DenseDotProductFunction::optimize`、`SparseDotProductFunction::optimize`、`MixedInnerProductFunction::optimize`、`DenseMatMulFunction::optimize`、`DenseSingleReduceFunction::optimize`、`SparseMergeFunction::optimize`、`DenseTensorPeekFunction::optimize` 等。这意味着「join(reduce(...))」这类常见形式未必按字面逐步执行：优化器可能把它替换成一次专门的融合函数。原文表达式始终是 `setup` 的输入，树在编译前才被改写。

<figure class="wiki-viz" data-viz="vespa-tensor-expr-layers" data-kind="layer-graph" data-title="嵌套张量表达式的求值分层"></figure>

### 后端的三种形态

同一个 `TensorFunction` 根最终会落到三种执行器之一：解释执行器的 `InterpretedFunction` 指令数组；编译执行器的原生函数指针（`arr_function` 为 `double (*)(const double*)`，或惰性函数用回调取参数）；森林执行器带 `FastForest::Context::UP` 与 `std::vector<float>` 参数区。张量表达式通常属于第一种。

### 解释器的指令与求值栈长什么样

指令只有两个字段：一个 `op_function` 函数指针（签名为 `void(*)(State&, uint64_t)`）与一个 64 位立即数。立即数里通常装的是常量下标、输入序号或输出槽位号。执行一条指令时它先去 `State::stack` 的栈顶和栈顶之下取输入，再从 `State::factory` 往 `Stash` 上分配结果 `Value`，最后用 `pop_push` / `pop_pop_push` 这类辅助方法把栈调整成「操作数弹出、结果压入」的形态。例如一个二元算子占用两个操作数，就会用 `pop_pop_push`：栈短一位，栈顶换成本次算出的张量对象。

求值栈里存的不是张量格子的拷贝，而是 `Value::CREF` 引用——指向 `Stash` 上那个 `Value` 对象的引用。所以每压入一个中间张量，实际新增的是两样东西：`Stash` 上的一份 `Value` 对象（连同它拥有的格子数组），以及栈上多占的一个引用槽。嵌套越深、同一时刻需要同时存活的中间值越多，`Stash` 的占用越大；程序执行完毕时栈里只剩顶层的那个结果。

### 输入参数的两种形态

`MyLazyParams` 是 `LazyParams` 的子类，持有三个东西：对 `FeatureExecutor::Inputs` 的引用、对 `_input_is_object` 的那个 `std::span<const char>`、以及继承自父类的 `resolve(size_t idx, vespalib::Stash&)`。这个 `resolve` 就是注入指令取输入的唯一入口：标记为对象的槽读到的是 `inputs.get_object(idx)`，那是前面某个特征放进特征执行上下文的对象张量；标记为数值的槽则现建一个 `DoubleValue(inputs.get_number(idx))`，包在本次求值的 `Stash` 上。因此 `_input_is_object` 这个字符数组的长度与脚本的输入参数个数一致，执行器构造时把它整份拷进 `Stash` 保存。

### 执行器家族一览

| 执行器类 | 何时由 `createExecutor` 选出 | 每次 `execute` 的动作 |
|---|---|---|
| `CompiledRankingExpressionExecutor` | 编译且 `PassParams::ARRAY` | 数组版把输入拷进 `_params`，调 `_ranking_function(_params.data())` |
| `LazyCompiledRankingExpressionExecutor` | 编译且 `PassParams::LAZY` | 传回调 `resolve_input` 与 `inputs()` 上下文，原生代码按需取参 |
| `FastForestExecutor` | `_fast_forest` 非空 | 输入拷进 `std::vector<float> _params`，`_forest.eval(*_ctx, &_params[0])` |
| `InterpretedRankingExpressionExecutor` | 解释器且根类型非 `Double` | `outputs().set_object(0, _function.eval(...))` |
| `UnboxingInterpretedRankingExpressionExecutor` | 解释器且根类型为 `Double` | `outputs().set_number(0, _function.eval(...).as_double())` |

另外还有若 `_intrinsic_expression` 存在则直接使用替身创建的执行器。前三个与后两个的共同点是 `isPure()` 返回真：它们的输出只取决于本次 `inputs()`，框架不必为不同文档分别警惕副作用。

## 怎么实现的

### 第一步：取脚本、解析

`setup` 从 `env.getProperties().lookup(getName(), "rankingScript")` 逐段拼接脚本文本；否则按 `expressionName` 取命名表达式；否则用第一个参数。`Function::parse(script, FeatureNameExtractor())` 返回 `std::shared_ptr<Function>`，若 `has_error()` 就带着解析器报错 `fail`。解析产物是一棵 `nodes::Node` 为根的 AST，参数名列表在 `Function::_params`。

### 第二步：登记输入类型

对每个 `param_name(i)` 调用 `defineInput`，记录是对象还是数值，并写 `input_types`。任何依赖缺失时设置 `dependency_error` 并让 `setup` 返回 `false`，框架稍后重试；因此脚本可以引用一个由别的特征提供的张量输入而不会被判为语法错误。

### 第三步：整树类型推导

`NodeTypes` 构造时自底向上算每个节点的 `ValueType`。对于 `join`、`reduce`、`map` 这类张量算子，需要子节点类型完全确定才能确定父节点类型与维度：例如 `reduce` 要求被归约的维度名出现在参数类型中，`join` 按同名维度配对、异名按笛卡尔展开，两操作数在重名维度上长度不等则是错误。错误被收集在 `node_types.errors()`，根节点类型为 `error_type()` 时 `setup` 失败。

<figure class="wiki-viz" data-viz="vespa-tensor-expr-sequence" data-kind="sequence-diagram" data-title="一个嵌套表达式对单个候选求值的时序"></figure>

### 第四步：探测可求值性

原生编译路径由 `CompiledFunction::detect_issues` 判断：含张量算子或类型混合的表达式会在此报告编译限制。解释路径由 `InterpretedFunction::detect_issues` 检查哪些节点还没有解释器支持。两者的取舍规则在 `setup` 里写死：当 `do_compile` 为真且有编译限制、解释无限制时降级到解释；若最终选定路径仍有问题则整个 `setup` 失败。这让「不支持的功能」在部署时被拒绝，而不是在查询时返回半个分数。

### 第五步：准备求值函数

解释路径构造 `InterpretedFunction(FastValueBuilderFactory::get(), *rank_function, node_types)`，构造器里调 `make_tensor_function` 得树，调 `compile_tensor_function` 生成 `_program`。编译路径则调 `CompileCache::compile(...)` 取 `Token`，按 `CompiledFunction::should_use_lazy_params` 或 `eval::LazyExpressions` 属性在 `PassParams::LAZY` 与 `PassParams::ARRAY` 间选；`VERIFY_SETUP` 模式下跳过这两步，只验证脚本合法。

### 第六步：建执行器

`createExecutor` 根据上面填好的成员创建执行器对象并放在 `Stash` 上。对解释路径，它把 `_input_is_object` 拷贝进 stash 后构造执行器，后者在构造时创建 `InterpretedFunction::Context` 与 `MyLazyParams`。`MyLazyParams::resolve(idx, stash)` 是输入读取的关键：`input_is_object[idx]` 为真时返回 `inputs.get_object(idx)`（张量对象），否则返回 `DoubleValue(inputs.get_number(idx))`（数值）。

### 第七步：逐候选求值

`InterpretedRankingExpressionExecutor::execute` 调 `_function.eval(_context, _params)` 写入对象槽；`Unboxing...` 的同名方法加 `.as_double()` 写入数值槽 0。`InterpretedFunction::eval` 的循环是 `while (state.program_offset < _program.size()) _program[state.program_offset++].perform(state)`：每条指令在 `Stash` 上建出新的 `Value`（张量、向量、双精度值），放入或替换求值栈顶，后一条指令从栈上取子结果。求值过程中间张量全部在 `Stash` 里按值或引用存活到本次求值结束。

### 第八步：解释器里的张量算子

编译 `TensorFunction` 时，每个节点注册成一个或多个指令：`inject` 指令在调用时通过 `params.resolve` 取输入张量或生成 `DoubleValue`；`reduce` 指令从栈顶取参数张量，按 `Aggr` 与维度列表算出降维后的张量压回栈；`map` 指令对栈顶的每个格子调用一元函数生成同形张量；`join` 指令按维度合并规则算出笛卡尔积或逐格乘积。嵌套越深，需要压栈并保持的中间张量就越多，每个都是一个 `Value` 对象与一份格子数据。

### 第九步：按顶层类型决定是否拆箱

`setup` 在解释路径下检查 `root_type.is_double()` 设置 `_should_unbox`。因此「join 后 reduce」只要最终维度被归约干净就落成数值输出，`describeOutput` 报 `number()`；如果顶层仍是张量，`describeOutput` 报对象类型，特征值按对象暂存，会成为下游特征的张量输入。同样一份表达式若所有输入都是标量且节点都支持编译，`do_compile` 保持为真，`root_type` 一定是 `Double`，自动走数值输出。

### 第十步：编译执行器的两种参数传递

数组版 `CompiledRankingExpressionExecutor` 在构造时按 `compiled_function.num_params()` 分配 `_params`，每次 `execute` 用步长四的循环把输入拷进数组，再把数组指针交给 `_ranking_function`。惰性版不预拷，传入 `resolve_input` 回调和 `inputs()` 上下文，让原生代码在需要时才读参数；`resolve_input` 内部就是 `get_number(idx)`。两版都直接 `outputs().set_number(0, ...)`。这表明标量编译路径对每候选的额外开销主要是参数搬运或回调，而张量解释路径每个算子都要分配中间 `Value`。

### 第十一步：`prepareSharedState` 与内置替身

`prepareSharedState` 只对 `_intrinsic_expression` 转发到替身的 `prepare_shared_state`，比如把常数张量放进了对象存储。普通表达式没有查询级预备，全靠 `createExecutor` 时从 `_interpreted_function` / `_compile_token` 取共享函数。

## 一次操作里数据怎么变

用 Python 式伪码描述一个具体表达式 `score = reduce(map(join(doc, q, f(x, y)(x * y)), f(c)(c * c)), x, sum)`，文档向量的特征是 `doc`，查询向量是 `q`，类型均为 `tensor<float>(x[3])`；文档为 `[1,2,3]`，查询为 `[4,5,6]`。

1. **准备期**：解析脚本得到根节点 `reduce`，其子节点是 `map`，`map` 的子节点是 `join`，`join` 的两个子节点是输入 `doc`、`q` 与 lambda；`defineInput` 把 `doc`、`q` 登记为对象输入，`_should_unbox` 置真。类型推导：`doc` 与 `q` 都是 `x[3]`，`join` 按同名维度配对、lambda 输出同形 `x[3]`；`map` 后仍是 `x[3]`；`reduce` 归约 `x` 得 `Double`。`do_compile = false`，所以 `_interpreted_function` 被创建。
2. **编译期**：`make_tensor_function` 造出对应树，`optimize_tensor_function` 可能把整体改写成融合函数（如带平方的点积）；`compile_tensor_function` 生成指令序列存入 `_program`。
3. **建执行器**：`createExecutor` 看到 `_interpreted_function` 且 `_should_unbox`，生成 `UnboxingInterpretedRankingExpressionExecutor`，内部建好 `Context`（带空求值栈与 `Stash`）。
4. **候选求值**：`execute(docId)` → `eval`。`inject` 指令用 `params.resolve` 把 `doc` 的张量对象 `[1,2,3]` 与 `q` 的 `[4,5,6]` 压栈；`join` 指令逐格求 `1*4, 2*5, 3*6` 得中间张量 `[4,10,18]`；`map` 指令逐格平方得 `[16,100,324]`；`reduce` 指令求和得 `440.0`；`.as_double()` 取标量写进输出槽。计数上看，三条中间张量每条都分配在 `Stash` 上。
5. **换一种写法**：若顶层不归约，只写 `map(join(doc, q, ...), f(c)(c*c))`，根类型是 `x[3]`，`_should_unbox` 为假，输出是对象张量 `[16,100,324]`，这个数值不会成为排序分数，只能被另一个以它作输入的特征继续组合。
6. **标量对照**：若脚本是 `doc_weight * query_weight + 1.0` 这样纯数值表达式，输入都登记为 `double_type()`，`do_compile` 为真，`setup` 产出的是 `CompiledRankingExpressionExecutor` 或 `LazyCompiledRankingExpressionExecutor`，没有 `_program`、没有张量中间值。
7. **再看逐指令的栈变化**：`inject doc` 后栈为 `[doc]`；`inject q` 后为 `[doc, q]`；`join` 消费这两个操作数压入中间张量 `[join(doc,q)]`；`map` 弹出它压入 `[mapped]`；`reduce` 弹出 `[mapped]` 压入 `[440.0]`。栈长最多二，但 `Stash` 上先后立起五份结果，前四份在求值结束前都不得回收，因为它们或仍在栈上或占据着 `Value` 引用链。
8. **如果输入是标量而表达式含张量算子**：比如拿两个数值去构造张量再 reduce，输入都按 `double_type()` 登记，`NodeTypes` 推导出节点类型不是双精度，`node_types.all_types_are_double()` 为假，`do_compile` 被置假，转由解释器执行。
9. **如果依赖缺失**：脚本引用了一个尚未注册的特征名，`defineInput` 返回空，`dependency_error` 置真，`setup` 返回 `false`；框架在依赖特征可用后再次调用 `setup` 重走上述过程，这不算错误。

上面九步合起来说明了同一份嵌套脚本在准备与执行两个阶段的全部数据流：准备期把名字解析成类型、把类型推成树、把树编成指令；执行期每个候选只需让输入进入栈顶、让指令跑完。


## 关键取舍

**部署期选路 vs 运行时兜底。** `setup` 一次决定解释还是编译、以及能否求值；运行期不尝试换路径。代价是含张量的脚本一定走解释器、性能低于原生编译；收益是任何类型错误或不可求值都在配置应用时暴露，查询时 `execute` 只有一条路径。

**嵌套深度 = 中间张量个数。** 解释执行每条算子指令都把结果立在 `Stash` 上，外层算子在运行时才读取内层结果。写复杂表达式时每多一层 reduce/map/join 就多一次完整张量物化；编译支持的表达式可以靠原生局部变量与优化器融合规避这一成本，张量表达式只能靠 `optimize_tensor_function` 的特定融合模式部分缓解。

**对象输入 vs 数值输入。** `_input_is_object` 逐参数记录，`MyLazyParams::resolve` 在每次取参数时二选一：对象直接返回引用，数值现造 `DoubleValue`。不是所有输入都提前变成 `Value`，数值输入的转换成本只在指令真正执行时支付。

**顶层归约才产出数值。** `_should_unbox` 只在根类型恰为 `Double` 时为真。一个没有归约干净的张量表达式输出对象，它不属于第一阶段能直接排序的数值特征。写排序式时，最后的 `reduce(..., sum)` 或取某一格不是可选项。

**纯函数可共享。** 所有执行器都声明 `isPure()` 为真，与 `docId` 无关的计算框架可缓存；输入从 `inputs()` 读取，执行器本身不保存跨文档状态（`_params` 已由输入覆盖）。

## 边界与常见误解

- **以为表达式类型错误在第一次查询时才出现**：`NodeTypes` 与 `detect_issues` 在 `setup` 里就报告，类型错误让 `setup` 失败。
- **以为含张量的表达式也能原生编译**：只要有一个对象输入就把 `do_compile` 置假，走 `InterpretedFunction`。
- **以为解释执行逐节点重新解析**：解析与类型推导各一次；`InterpretedFunction` 持有编译好的指令数组，求值只跑指令。
- **以为 `join` 的「类型不兼容」都是同一种**：宽度不等、维度组合导致结果类型构造失败、或操作数形态不支持 join 等，都在 `NodeTypes` 里以类型错误出现，错误消息带出在 `node_types.errors()`。
- **以为中间张量会被执行器复用**：结论只到本次求值结束，`interpreted_function.h` 的注释写明结果仅在 context 析构或重用前有效。
- **以为嵌套写法和融合后的执行一一对应**：优化器可能用 `DenseDotProductFunction`、`DenseSingleReduceFunction` 等替换子树，树结构在编译前被改写。
- **以为未归约的表达式也能当第一阶段分数**：根类型不是 `Double` 时输出是对象，不会有 `_should_unbox`。
- **以为 `VERIFY_SETUP` 模式会真正编译**：该模式下跳过 `CompileCache::compile` 与解释器构造，只做校验。
- **以为 `RankingExpressionBlueprint` 的类名就是配置模板名**：继承构造时注册的名字是小写开头的 `rankingExpression`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/features/rankingexpressionfeature.cpp` | `setup`、`createExecutor` | 取脚本、类型推导、选路、建执行器 |
| `searchlib/src/vespa/searchlib/features/rankingexpressionfeature.cpp` | `InterpretedRankingExpressionExecutor`、`Unboxing...`、`MyLazyParams` | 解释路径的每候选求值与输入解析 |
| `eval/src/vespa/eval/eval/interpreted_function.h` | `InterpretedFunction`、`Instruction`、`Context` | 指令数组、求值栈与生命周期 |
| `eval/src/vespa/eval/eval/make_tensor_function.cpp` | `TensorFunctionBuilder`、`make_tensor_function` | AST 到张量函数树 |
| `eval/src/vespa/eval/eval/optimize_tensor_function.cpp` | `optimize_tensor_function` | 算子融合优化 |
| `eval/src/vespa/eval/eval/compile_tensor_function.h` | `compile_tensor_function` | 张量函数到解释指令 |

## 参考

- [Vespa 文档：Ranking expressions](https://docs.vespa.ai/en/ranking-expressions.html)：表达式语法、张量算子与 `rankingExpression` 特征模板。
- [Vespa 文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：join、reduce、map 的使用与类型规则。
- [Vespa 源码：rankingexpressionfeature.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/features/rankingexpressionfeature.cpp)。

## 与主核 / AI 的关系

**其一，表达式是一棵带类型的树，不是一个字符串。** 类型推导放在部署期让整个嵌套结构的错误定位到具体节点，这条经验对任何「把配置翻译成执行计划」的系统都成立。

**其二，两种执行后端共享一份语义。** 标量走原生编译、张量走解释器，但类型检查和优化哲学一致；优化器在更低层做融合而不改变脚本层面对张量算子的写法。

**其三，中间张量的分配是嵌套成本的主项。** 顶层归约越早、嵌套越扁，解释执行的物化次数越少；原生编译路径正是靠函数内局部值规避这一点。设计打分 DSL 时值得保留显式的归约习惯。

**其四，结果的生命周期写入契约。** 「结果只在 context 有效」是 `Stash` 分配的必然结果，也是这类求值器能在候选间复用同一块内存的前提。
