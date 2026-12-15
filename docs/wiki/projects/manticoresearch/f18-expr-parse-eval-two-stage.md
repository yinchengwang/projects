---
project: manticoresearch
feature: expr-parse-eval-two-stage
title: 查询表达式从解析到求值的两段执行：flex/bison 建树、优化折叠与逐命中 Eval
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxexpr.h
    symbols: [ISphExpr, ESphEvalStage, ExprParseArgs_t, AttrDependencyMap_c, sphExprParse, SPH_EVAL_STATIC, SPH_EVAL_POSTLIMIT]
  - path: src/sphinxexpr.l
    symbols: [DOTBOUNDS, STRING_BEGIN, ProcessRawToken, ErrLex, pParser]
  - path: src/sphinxexpr.y
    symbols: [ExprParser_t, TOK_CONST_INT, AddNodeInt, TOK_CONST_FLOAT]
  - path: src/sphinxexpr.cpp
    symbols: [ExprParser_t, Parse, Create, Optimize, ConstantFoldPass, VariousOptimizationsPass, MultiNEPass, CreateTree, Eval]
  - path: src/sphinxexpr.cpp
    symbols: [sphExprParse, FetchAttrDependencies, AttrDependencyMap_c, IsIndependent, Expr_Udf_c]
  - path: src/querycontext.cpp
    symbols: [GetEarliestStage, CSphQueryContext]
---

# 查询表达式从解析到求值的两段执行：flex/bison 建树、优化折叠与逐命中 Eval

## 先讲个场景

开发者在 SphinxQL 里写 `SELECT price*100 AS p FROM t WHERE price*100 > 500 ORDER BY p DESC`，还可以写 `LEVENSHTEIN(title, 'database')`、`GEODIST(lat, lon, 39.8, 116.4)` 甚至自己用 C 写的 UDF。这些字符串看起来都像「副作用在查询时算一下」，实际上引擎干了两件完全不同的事：**第一段在查询开始前只做一次——把字符串经 flex/bison 解析成 `ExprNode_t` 节点数组，跑四遍优化（规范化、常量折叠、杂项优化、NE 变换），再把它编译成一棵可复用的 `ISphExpr` 求值对象树；第二段在每条命中文档上做——对这棵不可变树调 `Eval`，只做树遍历与求值。** 理解这个分界，才能解释「为什么同一表达式在百万命中上不会重新解析」「为什么常量子表达式只算一次」「为什么 `ESphEvalStage` 能把昂贵的表达式推迟到 LIMIT 之后」。先立一个源码事实：**`sphExprParse` 返回的 `ISphExpr*` 是一个引用计数对象，解析期算出的 `m_eEvalStage`、`m_bNeedDocIds`、`m_pUsesWeight` 等元信息通过 `ExprParseArgs_t` 的出参回填给调用方——解析与求值的边界就画在这份出参上。**

## 一句话职责

`sphExprParse` 用 `ExprParser_t` 把表达式字符串解析成 `CSphVector<ExprNode_t>` 抽象语法树，`Create` 阶段经 `Optimize`（`CanonizePass` / `ConstantFoldPass` / `VariousOptimizationsPass` / `MultiNEPass`）与类型检查后 `CreateTree` 编译成 `ISphExpr` 对象树；`ExprParseArgs_t` 回填求值阶段与依赖元信息，运行期仅对每条命中调 `ISphExpr` 的 `Eval` 做树遍历。

## 机制是什么

### 两段执行的分界线在哪

第一段是 `sphinxexpr.l`（flex 词法）与 `sphinxexpr.y`（bison 语法）生成的解析器。`ExprParser_t::Parse` 建 `yy1lex` 扫描器、`yy1_scan_buffer` 把表达式字符串喂进去、`yyparse(this)` 产出节点数组 `m_dNodes` 与根下标 `m_iParsed`，然后 `Create(pUsesWeight, sError)` 把节点数组变成求值对象树。第二段是对象树本身的 `Eval(const CSphMatch&)`——它是 `ISphExpr` 的纯虚方法，每个具体节点（算术、函数、UDF、JSON 路径等）各自实现，只对传进来的 `CSphMatch` 取值并组合。**两段之间没有共享可变解析状态**：`ExprParser_t` 在 `sphExprParse` 返回后销毁，`ISphExpr` 树独立存活。

### 解析产物不是树结构而是一组下标

`ExprParser_t` 内部用 `CSphVector<ExprNode_t> m_dNodes` 存所有节点，节点之间通过整数下标 `m_iLeft` / `m_iRight` 互指。词法分析器 `AddNodeInt` / `AddNodeFloat` / `AddNodeAttr` / `AddNodeOp` / `AddNodeFunc` 等函数不断往数组里追加节点并返回下标。这样设计的好处是：**解析期只需要整数索引，树遍历是数组跳转，没有指针追逐；`CheckDescendingNodes` 能在 debug 下校验节点单调性。** 节点数组是解析期的临时产物，`CreateTree` 完成后求值树里是另一套 `ISphExpr` 指针结构。

<figure class="wiki-viz" data-viz="manticoresearch-expr-compile-chain" data-kind="arch-layers" data-title="sphinxexpr.l/y 到 ISphExpr 的编译链" data-steps="5"></figure>

### 四遍优化在编译前改写节点数组

`ExprParser_t::Create` 先 `Optimize(m_iParsed)`。非 profile 模式下 `Optimize` 依次跑 `CanonizePass`、`ConstantFoldPass`、`VariousOptimizationsPass`、`MultiNEPass`；DOTEXPR profile 模式下每遍之间还会 `RenderAndAddWithName` 存一份快照，供可视化。`ConstantFoldPass` 对纯常量子树直接算出值：一元 `TOK_NEG` / `TOK_NOT`、二元 `+ - * /`（整数常量走整数分支，除法因除零语义走浮点分支），把父节点 token 改成 `TOK_CONST_INT` / 浮点常量、断开左右孩子。**常量折叠把「每条命中都重算一次 100*2」变成「解析期算成 200，求值树里只剩一个常量节点」。**

### 求值阶段由解析期决定

`ESphEvalStage` 枚举有六级：`SPH_EVAL_STATIC`（静态无需算）、`SPH_EVAL_PREFILTER`（候选过滤前）、`SPH_EVAL_PRESORT`（最终排序前）、`SPH_EVAL_SORTER`（sorter 对象算）、`SPH_EVAL_FINAL`（不参与过滤排序，可推迟到最终结果产出）、`SPH_EVAL_POSTLIMIT`（更贵，推迟到所有 LIMIT 之后）。解析器有成员 `m_eEvalStage`（默认 `SPH_EVAL_FINAL`），`sphExprParse` 结束时若 `tArgs.m_pEvalStage` 非空就把解析得到的阶段回填。`GetEarliestStage`（`CSphQueryContext` 所在文件）会取依赖列最晚的阶段与各列阶段的最小值，决定表达式到底在哪一级算。**阶段是解析期算出的元信息，不是求值期现判的分支**——这是「两段」的又一体现。

### 属性依赖靠命令接口提取

`ISphExpr` 有一组 `Command` 接口，其中 `SPH_EXPR_GET_DEPENDENT_COLS`（`src/sphinxexpr.h`）让表达式把自己引用的列名追加进调用方给的 `StrVec_t`。`FetchAttrDependencies` 做传递闭包：对每个属性名，若它在 schema 里且挂了 `m_pExpr`，就向它问依赖列、递归展开、去掉自引用，最后 `Uniq()`。`AttrDependencyMap_c` 构造时对每个带表达式的属性跑一遍 `FetchAttrDependencies`，建出「依赖列 → 依赖它的属性集合」的反向哈希 `m_hDependents`，`IsIndependent(sAttr)` 只需查这个属性有没有依赖者。**这告诉执行层哪些属性必须预先加载**——同时也是解析期的静态分析，不碰任何文档数据。

## 数据结构长什么样

### ExprNode_t 与下标化的语法树

`ExprNode_t`（`src/sphinxexpr.cpp`）记录一个解析期节点：token 类型、常量值、返回类型 `m_eRetType`、左右孩子下标 `m_iLeft` / `m_iRight`，UDF 节点还有 `m_iNode` 指向 `m_dUdfCalls`。`StackNode_t`（`m_iNode` / `m_iLeft` / `m_iRight`）服务于 `m_dGatherStack`，用于 `GatherArgNodes` 等argc 收集。**节点是数组里的定长记录，孩子关系是整数**——解析期可以用 `WalkTree` / `GatherArgFN` 等模板统一遍历，无需关心每个节点的具体 C++ 类型。求值期则换成另一套对象结构：`ISphExpr` 派生类通过组合持有孩子指针（例如 `Expr_Udf_c` 通过组合持有孩子指针）。

<figure class="wiki-viz" data-viz="manticoresearch-expr-dep-tree" data-kind="tree-ops" data-title="表达式节点树与属性依赖关系图" data-steps="5"></figure>

### ExprParseArgs_t：两段之间的契约

`ExprParseArgs_t`（`src/sphinxexpr.h`）是入参加出参的混合结构：入参有 `m_pHook`、`m_pProfiler`、`m_eCollation`、`m_bResolveUuidDocid`、JOIN 表名；出参有 `m_pAttrType`（结果类型）、`m_pUsesWeight`（是否引用 relevance）、`m_pEvalStage`（求值阶段）、`m_pNeedDocIds`（是否需要文档 ID）、`m_pZonespanlist`、`m_pPackedFactorsFlags`、`m_pStoredField`。`sphExprParse` 在解析结束时把这些出参从 `ExprParser_t` 的对应成员回填。**这张结构就是解析段与求值段的接口边界**：调用方（queuecreator / sortsetup / searchdsql 等）解析一次，拿到一个 `ISphExpr*` 加一组元信息，后续每条命中只用前者。

### ISphExpr 求值接口的多形态

`ISphExpr` 继承 `ISphRefcountedMT`（多线程引用计数），提供 `Eval`（float）、`IntEval`、`Int64Eval`、`StringEval`、`MvaEval`、`FactorEval` 等多种形态，默认实现对不支持的形态 `assert(0)`。求值树节点各自选择最合适的形态：算术节点实现 `Eval` / `IntEval`，字符串节点实现 `StringEval`，UDF 节点按声明的参数类型分别取 `IntEval` / `Int64Eval` / `Eval` / `StringEval`。**一份表达式树可能同时被多条路径消费**：filter 走 `IntEval`、sort 走 `Eval`、返回列走 `StringEval`——解析一次，多形态复用。

### AttrDependencyMap_c 的反向哈希

`AttrDependencyMap_c` 只有一个私有成员 `SmallStringHash_T<sph::StringSet> m_hDependents`：键是依赖列名，值是依赖它的属性名集合。构造时对每个带 `m_pExpr` 的属性 `tAttr`，先把自己放进 `dDeps`，`FetchAttrDependencies` 递归补全依赖闭包，再为每个非自身的依赖列 `m_hDependents.AddUnique(sDep).Add(tAttr.m_sName)`。`IsIndependent(sAttr)` 查该属性有没有依赖者。**这个结构把「哪些属性必须先算」从运行期动态判断变成解析期一次性建好的静态索引。**

### 求值对象树：组合而非继承

`CreateTree` 造出的求值树是组合结构：每个具体 `ISphExpr` 派生类持有孩子指针。算术节点如 `Expr_Mul_c` / `Expr_Add_c` 持有左右两个孩子指针；`Expr_Udf_c`（`src/sphinxexpr.cpp`）用 `m_dArgs` 存参数表达式列表、用 `m_dArgvals` 存每次求值的实参字节；函数节点把参数收进 `VecRefPtrs_t<ISphExpr*>` 后按函数签名分派。与解析期的下标数组相反，求值树是真正的指针图——**它一旦建成就不再改结构**，`Eval` 只读孩子、只读 `CSphMatch`，因此可以被多条查询、多个命中安全共享（配合引用计数）。这也是「表达式可跨查询复用」在对象层面的依据。

### 常量节点：折叠的产物

`ConstantFoldPass` 把纯常量子树压成单个节点：整数字面量用 `m_iConst` 与 `TOK_CONST_INT`，浮点用 `m_fConst`。`CreateTree`（`src/sphinxexpr.cpp`）遇到它们时按返回类型造出 `Expr_GetIntConst_c` / `Expr_GetInt64Const_c` / `Expr_GetConst_c`（浮点）或 `Expr_GetStrConst_c`（字符串），`Eval` 直接返回存下来的值、不再访问 `CSphMatch`。看一棵表达式树时，「哪些节点是常量求值器」直接反映了折叠的效果——**编译期算掉的常量在求值树里连孩子都没有，是叶子**。

## 怎么实现的

### 第一步：入口与扫描器初始化

`sphExprParse(szExpr, tSchema, sError, tArgs)` 造一个 `ExprParser_t tParser(tArgs.m_pHook, tArgs.m_pProfiler, tArgs.m_eCollation)`，把 `m_bResolveUuidDocid` 从入参拷进去，然后调 `tParser.Parse(...)`。`Parse` 先复制字符串到 `CSphString sCopy`（因为扫描器会临时写终止符），用 `m_sExpr = {szExpr, len}` 记录输入、`m_pSchema` / JOIN 表名记入成员，`m_iConstNow = time(nullptr)` 固定 `NOW()` 常量。`yy1lex_init` 初始化扫描器，`yy1_scan_buffer` 用带哨兵的缓冲区启动词法分析，接着 `yyparse(this)` 让 bison 归约语法树。

### 第二步：语法规则把 token 变成节点

`sphinxexpr.y` 的语法动作调用 `AddNodeOp` / `AddNodeFunc` / `AddNodeInt` 等，把终结符与非终结符组合成 `m_dNodes` 里的新节点。词法侧 `sphinxexpr.l` 的 `yylex` 识别数字、字符串、属性名、函数名、操作符；`ParseAttr` / `ParseField` / `ParseAttrsAndFields` 分辨属性与字段，`AddUservar` 收集 `@变量`，`CheckGeodist` 处理地理函数特例。解析完成后 `m_iParsed` 是根下标；若 `m_iParsed < 0` 或词法/语法错误串非空，`Parse` 返回 `nullptr` 并写出 `sError`。

### 第三步：Create 里跑四遍优化

`Create` 先 `CheckDescendingNodes`（debug），再 `Optimize(m_iParsed)`。`CanonizePass` 把表达式归一（例如调整交换律顺序），`ConstantFoldPass` 折叠常量子树（一元与二元算术），`VariousOptimizationsPass` 做其它代数化简，`MultiNEPass` 处理 `!=` 链（`MultiNEMatch` / `TransformNENE` / `TransformInNE` 把 `a != b AND a != c` 转成 `a NOT IN (b,c)` 之类）。每遍都只改 `m_dNodes` 数组与下标，**不产生新的求值对象**——优化全部在「解析产物」这一层完成。

### 第四步：类型检查与建树

优化后 `Create` 用 `TypeCheck_fn` 跑 `WalkTree(m_iParsed, tTypeChecker)` 做语义检查，出错写 `m_sError` 并返回 `nullptr`。通过后 `CreateTree(m_iParsed)` 递归地把每个 `ExprNode_t` 变成具体 `ISphExpr` 派生对象：常量节点造 `Expr_GetIntConst_c` / `Expr_GetConst_c`，属性节点造属性读取器，函数节点经 `CreateFuncExpr` / `PrepareFuncArgs` 把参数收成 `VecRefPtrs_t<ISphExpr*>`，UDF 节点经 `CreateUdfNode` 造 `Expr_Udf_c`。`WeightCheck_fn` 与 `HookCheck_fn` 各跑一遍 `WalkTree`，分别回填 `pUsesWeight` 与校验 hook 使用。`Create` 最终 `return pRes.Leak()`——**引用计数所有权交给调用方**。

### 第五步：栈深估算与代理包装

`Parse` 在 `Create` 前有个「TREE_SIZE_THRESH = 20」的判断：节点数超过 20 时，用 `EvalMaxTreeHeight` 算树高，调 `EvalStackForExpr` 分别估算解析建树与求值的栈需求；若求值栈不够，`session::ExpandDesiredStack(iStackEval)` 扩展协程栈，并用 `Expr_ProxyFat_c` 包住求值树，让后续每次 `Eval` 都在足够栈上跑。这是深表达式（递归函数、深嵌套）不爆栈的保障。**注意这一步也发生在解析期，求值时只多一层代理调用。**

### 第六步：出参回填与调用方决策

回到 `sphExprParse`，它把 `tParser.m_bHasZonespanlist`、`m_eEvalStage`、`m_uPackedFactorFlags`、`m_uStoredField`、`m_bNeedDocIds` 回填进 `tArgs` 的对应出参。调用方据此决策：`queuecreator.cpp` 里 `tExprParseArgs.m_pEvalStage = &tExprCol.m_eStage` 让列带上求值阶段；`m_pNeedDocIds` 决定是否要求 ranker 提供 DocID；`m_pUsesWeight` 决定是否在结果里保留 relevance。`GetEarliestStage` 再结合列的 `m_eStage` 取最小值，定下最终执行阶段。**「解析一次、多处消费」的关键就在这些出参里。**

### 第七步：逐命中求值只做树遍历

<figure class="wiki-viz" data-viz="manticoresearch-expr-eval-steps" data-kind="step-machine" data-title="ISphExpr::Eval 在每条命中上的调用" data-steps="5"></figure>

运行期，每条命中 `CSphMatch` 传给求值树根节点的 `Eval`。`Expr_Udf_c` 的 `FillArgs` 是个好例子：遍历 `m_dArgs`，按 `tArgs.arg_types[i]` 分派——`SPH_UDF_TYPE_UINT32` 调 `m_dArgs[i]->IntEval(tMatch)`、`INT64` 调 `Int64Eval`、`FLOAT` 调 `Eval`、`STRING` 调 `StringEval`，把结果写进 `m_dArgvals` 与 `SPH_UDF_ARGS`，最后调真正的 UDF 函数。**整条链上没有 flex/bison、没有节点数组、没有类型检查**——只有 `ISphExpr` 虚调用与 `CSphMatch` 取值，这正是「求值开销随命中数线性增长」的原因。

### 第八步：属性依赖的传递闭包

解析期还会建 `AttrDependencyMap_c`。`FetchAttrDependencies(dAttrNames, tSchema)` 对列表里每个属性：用 `hProcessed` 去重避免环，若该属性在 schema 里且挂了 `m_pExpr`，就 `Command(SPH_EXPR_GET_DEPENDENT_COLS, &dAttrNames)` 把依赖列追加进来，去掉自引用，最后 `Uniq()`。`AttrDependencyMap_c` 构造时对每个计算属性跑一遍，建出反向哈希。**执行层用它判断哪些属性必须预先加载**——例如表达式 `alias*2` 依赖 `alias`，而 `alias` 又是 `a+b`，闭包会把 `a`、`b` 都找出来，避免只加载 `alias` 导致求值读到空列。

### 词法层怎样把一个 token 变成节点

`sphinxexpr.l` 的规则比「识别数字和名字」要细得多。每条规则靠 `pParser`（`ExprParser_t*`）回调解析器：数字走 `ProcessRawToken`，字符串在 `QSTR` / `DQSTR` 独占起始里靠 `STRING_BEGIN` / `STRING_END` 把「起始偏移 + 长度」打包进 `lvalp->iConst`，`.` 开头的字段名在 `DOT` 状态里用 `DOTBOUNDS` 记录边界。标识符规则有三条并列：`{ALPHA}{ALNUM}+` 设 `iTrailingBr=0`、`{ALPHA}{ALNUM}*/"("` 设 1、`{ALPHA}{ALNUM}*{SPACE}+/"("` 设 2——**iTrailingBr 记录函数名后有没有括号、有没有空格，让解析器能区分「字段名」「函数名」「函数名加空格」三种写法**。词法器遇到无法归类的 token 就调 `pParser->ErrLex(...)` 写出词法错误串；`%option reentrant` 与 `prefix="yy1"` 让每个 `ExprParser_t` 持有独立扫描器实例，互不干扰。

### 语法动作怎样构造并收窄类型

`sphinxexpr.y` 是每个产生式配一段动作，绝大多数都是一句 `pParser->AddNodeXxx(...)`：常量走 `AddNodeInt`，二元运算走 `AddNodeOp`，函数走 `AddNodeFunc` / `AddNodeFunc0`，属性走 `AddNodeAttr`（用 `uint64_t` 编码 locator）。`GetWidestRet(iLeft, iRight)` 在造二元节点时取左右孩子返回类型中较宽的那个作为 `m_eRetType`——**类型在解析期就定下来，不求值时现判**。`Parse` 末尾还有一处类型修正：MVA / string / float vector 这类池化属性在表达式里可以读，但写进 schema 要换成 `_PTR` 对应类型，`sphPlainAttrToPtrAttr(eAttrType)` 完成这次转写。结果类型通过 `pAttrType` 出参交回调用方。

### Create 里的三遍遍历各管什么

`Create` 在 `CreateTree` 之外还跑了三次 `WalkTree`：`TypeCheck_fn` 做语义检查（类型不匹配就写 `m_sError` 并返回 nullptr），`WeightCheck_fn` 回填 `pUsesWeight`（表达式有没有引用 relevance 权重），`HookCheck_fn` 校验自定义 hook 的使用是否合法。三次遍历都走同一棵树、同一套 `WalkTree` 模板，只是函子不同。**这是「一次解析、多处分析」的又一处体现**：优化、类型检查、依赖收集、权重检查各自一遍，都发生在编译段，热路径上一遍都不用重跑。`Create` 最终 `return pRes.Leak()` 把引用计数所有权交给调用方。

### Command 接口把运行期上下文注入求值树

`ISphExpr` 除了 `Eval` 系列，还有 `Command(ESphExprCommand, void*)` 一族命令：`SPH_EXPR_SET_BLOB_POOL` 注入 blob 内存池、`SPH_EXPR_SET_DOCSTORE_ROWID` / `SPH_EXPR_SET_DOCSTORE_DOCID` 注入按 RowID / DocID 回取原文的回调、`SPH_EXPR_SET_KNN_VEC` 注入查询向量、`SPH_EXPR_SET_COLUMNAR` / `SET_COLUMNAR_COL` 注入列存访问、`SPH_EXPR_GET_DEPENDENT_COLS` 提取依赖列、`SPH_EXPR_FORMAT_AS_TEXT` 让节点输出可读文本。这些命令在求值树建好之后、开始求值之前由执行层调用——**它们往不可变树里注入的是「外部能力」（去哪里取数据），不是改写树结构**。这与 `Eval` 的只读遍历并不矛盾：树结构是编译期定的，依赖的外部资源是运行期绑的。

### UDF 节点构造期的 ABI 准备

`Expr_Udf_c` 构造函数（`src/sphinxexpr.cpp`）不只是存函数指针：它按 `tArgs.arg_count` `new` 出 `arg_values`（`char*` 数组）与 `str_lengths`（`int` 数组），把 `m_dArgvals` 每项的地址填进 `tArgs.arg_values[i]`，让 UDF 的 `SPH_UDF_ARGS` 直接指向这些槽位。析构时若 `m_pUdf->m_fnDeinit` 存在就调它释放 UDF 自己的状态。求值时 `FillArgs` 按 `arg_types` 把每个孩子的求值结果写进这些槽位（整数写 `DWORD` / int64，浮点写 `float`，字符串写指针与长度，MVA 与 packed factors 另有分支）。**这套 ABI 适配全部在编译段备好**——热路径上只剩「按类型写槽位 + 调函数」，没有分配、没有查表。

### 常量折叠的具体分支

`ConstantFoldPass` 先递归折叠左右孩子，再对当前节点分类处理。一元运算：`TOK_NEG` 对整/浮点取负、`TOK_NOT` 取逻辑非，折叠后把父节点 token 改成孩子的常量类型、断开左孩子、把孩子 token 清零。二元算术：整常量的 `+ - *` 直接算整数，`/` 因为除零无法用整型表示而走浮点分支（`fRight!=0.0f ? fLeft/fRight : 0.0f`，源码注释坦言「We don't have NULL」）；混合类型统一转浮点算。函数层还有 `FUNC_CEIL` / `FUNC_FLOOR` 对常量实参直接算。NE 链另走 `MultiNEMatch` / `TransformNENE` / `TransformInNE`：把两个 `a!=b AND a!=c` 这样的比较合并成一次集合判断。**每一条折叠规则都在解析期跑一遍，把「每命中重算」变成「编译期算一次」。**

### 深表达式的栈扩展与代理

`Parse` 里有个 `TREE_SIZE_THRESH = 20`：节点数超过 20 才做栈估算。它用 `EvalMaxTreeHeight(m_dNodes, m_iParsed)` 算树高，构造 `StackSizeParams_t`（`iMaxDepth` 与解析/求值两组栈项大小），两次调 `EvalStackForExpr` 分别估算建树与求值的栈需求。若求值需要更多栈，`session::ExpandDesiredStack(iStackEval)` 扩展协程栈，并用 `Expr_ProxyFat_c`（继承 `Expr_Unary_c`）包住求值树——**代理节点的 `Eval` 只在扩好的栈上转发给真正的孩子**。`Create` 走 `Threads::Coro::Continue(iStackNeeded, ...)` 在足够栈上执行。源码注释明确说栈估算只是近似（不同编译器生成代码不同），所以走的是「宁可多给」的策略。

### 六个出参各自驱动哪条决策

`sphExprParse` 回填的六个出参不是摆设：`m_pAttrType` 决定结果列类型，`m_pUsesWeight` 决定 sorter 是否保留 relevance，`m_pEvalStage` 决定表达式在流水线的哪一级算，`m_pNeedDocIds` 决定是否要求 ranker 提供 DocID，`m_pZonespanlist` 决定要不要 zonespanlist 回调，`m_pPackedFactorsFlags` / `m_pStoredField` 决定 packed factors 与 stored 字段的取舍。`queuecreator.cpp` 里 `tExprParseArgs.m_pEvalStage = &tExprCol.m_eStage`、`m_pUsesWeight = &tExprCol.m_bWeight`、`m_pNeedDocIds = &bExprsNeedDocids` 逐一绑定。**这些决策全部在解析完成后一次性做出**——这正是「两段执行」的第二段之所以能保持纯粹的根本原因：它拿到的已经是一个配置完整、只待求值的对象。

### 求值形态的选择在解析期定死

`sphExprParse` 的 `m_pAttrType` 出参不只是给 schema 用，它决定求值树根节点该实现哪一种求值形态。若结果类型是 `SPH_ATTR_INTEGER` / `SPH_ATTR_BIGINT`，调用方倾向调 `IntEval` / `Int64Eval`；是字符串就走 `StringEval`；是 MVA / packed factors 就走 `MvaEval` / `FactorEval`。`ISphExpr` 默认实现里不支持的形态是 `assert(0)` 加降级到 `Eval`——**如果调用方选错形态，debug 构建会立即暴露**。这也是为什么「解析一次、多形态消费」说得通：一棵树里不同节点各自实现最适合的形态，但根节点的结果形态在编译期就由 `m_pAttrType` 固定，调用方据此选一条路径走到底。

### 表达式缓存与跨查询复用

`ISphExpr` 继承 `ISphRefcountedMT`（多线程引用计数），`Clone()` 让同一棵编译好的树能被复制到多个查询上下文。查询缓存 `QcacheEntry_c` 里可以存表达式结果，命中的查询不必重新求值；节点缓存也能缓存重复的表达式子树，避免反复解析同一段字符串。因为求值树是不可变的（除 `Command` 注入外部能力外结构不变），它被多个 `CSphMatch`、多个协程、甚至多个查询并发调用时不需要加锁——**只读结构 + 引用计数是它能安全复用的全部依据**。代价是任何运行期状态（如 UDF 的 init/deinit 状态）都得放在节点自己的成员里，由 `Expr_Udf_c` 构造期分配、析构期释放，不能靠改树来传递。

### 解析失败的三类错误串

`ExprParser_t` 有三个独立错误串：`m_sLexerError`、`m_sParserError`、`m_sCreateError`。词法层遇到未闭合字符串、非法数字、无法识别的 ID 时由 `ErrLex` 写 `m_sLexerError`；语法层归约失败写 `m_sParserError`；建树阶段（类型检查、函数参数不合法、UDF 未注册）写 `m_sCreateError`。`Create` 按「词法 → 语法 → 建树」优先级取第一个非空串写进 `sError`，全空才报 "general parsing error"。**三段各管一段错误**——这与三段式编译模型一致，也让用户看到的报错能定位到「是词写错了、语法错了、还是这个函数根本不存在」。

### 优化遍之间为何有依赖顺序

`Optimize` 的四遍不是随意排列的。`CanonizePass` 先把表达式归一成稳定形态（例如把 `2+aaa` 与 `aaa+2` 统一到一个顺序），后续遍才能用统一的模式匹配；`ConstantFoldPass` 接着把常量子树压成叶子，让 `VariousOptimizationsPass` 面对的是更简单的树；`VariousOptimizationsPass` 做完代数化简后，`MultiNEPass` 最后处理 `!=` 链——它需要比较左右子树的形态（`IsSupportedNEType` 检查操作数是常量还是列），如果前面的遍没把常量折叠好，NE 变换就会漏判。DOTEXPR profile 模式下每遍之间 `RenderAndAddWithName` 存快照，正是为了让人看到「每一遍把树改成了什么样」。**优化顺序是语义的一部分，不是实现细节**。

### 为什么标量标志也算「解析产物」

`m_eEvalStage` / `m_bNeedDocIds` / `m_pUsesWeight` 这几个看起来只是「布尔标志」的东西，实际上是解析段对求值段的「编译指令」。`GetEarliestStage` 在 `querycontext.cpp` 里遍历依赖列、取各列阶段的最小值，把这个最小值定成表达式的执行阶段；`m_bNeedDocIds` 让 ranker 知道这条查询必须在 match 里保留 DocID，否则表达式取不到文档号；`m_pUsesWeight` 让 sorter 知道要不要保留 relevance 字段。**这些决定只在解析期做一次，因为做决定所需的全部信息（引用了哪些列、列在哪个阶段可用、是否用到 weight）都只在解析树上有**。求值段拿到的是已经拍板的指令，不需要、也没有能力重新判断。

### 从表达式到执行列的完整交接

调用方（以 `queuecreator.cpp` 为例）拿到 `ISphExpr*` 后，把它连同类型与阶段写进一个 `CSphColumnInfo`：`tExprCol.m_pExpr = pExpr`、`m_eAttrType = *pAttrType`、`m_eStage = *m_pEvalStage`。这个列随后进入 sorter schema 或结果列集合。执行时，列按 `m_eStage` 被驱动的那一遍调用 `m_pExpr->Eval`（或 `IntEval` 等）——**解析段产出的树被「挂」到 schema 的一个列上，从此列的生命周期就是表达式的生命周期**。这也解释了为什么表达式能跨查询复用：`CSphColumnInfo` 可以被 clone，表达式树用引用计数共享，直到所有引用方都释放。

## 一次操作里数据怎么变

以 `SELECT price*100 AS p FROM t WHERE price*100 > 500` 为例：

1. **解析**：`sphExprParse` 对 `price*100` 建两个节点（属性 `price`、常量 `100`）与一个乘号节点，`m_iParsed` 指向乘号；`m_eEvalStage` 初为 `SPH_EVAL_FINAL`。
2. **优化**：`ConstantFoldPass` 发现 `2*3` 这类纯常量子树直接算值；`price*100` 含属性，不折叠；`CanonizePass` / `VariousOptimizationsPass` / `MultiNEPass` 依序跑一遍。
3. **建树**：`CreateTree` 造出 `Expr_Mul_c`（左=属性读取器、右=常量 100）；`m_pUsesWeight` 为 false；`m_pNeedDocIds` 视属性而定。
4. **回填**：`tArgs.m_pAttrType` 拿到结果类型，`tArgs.m_pEvalStage` 拿到阶段，调用方把阶段写进结果列 `tExprCol.m_eStage`。
5. **逐命中求值**：每条命中的 `CSphMatch` 传进来，`Expr_Mul_c` 取 `price` 列值乘 100；百万命中就调百万次，但解析只发生了一次。
6. **依赖分析**：若 `p` 又被 `ORDER BY p+1` 引用，`AttrDependencyMap_c` 会把 `p` 的依赖（含 `price`）收进闭包，保证排序列加载了底层列。

贯穿六步的不变量是：**解析产物（`ExprNode_t` 数组、`ExprParser_t`）在 `sphExprParse` 返回后即销毁，求值只依赖不可变的 `ISphExpr` 树与元信息出参**。变体也很清楚：常量表达式被折叠成单节点；深表达式多包一层 `Expr_ProxyFat_c`；UDF 表达式在求值时按参数类型分派取值。

再看一次「出参」在两段之间扮演的角色。解析段结束时，`ExprParser_t` 这个对象带着十几个成员：节点数组 `m_dNodes`、根下标 `m_iParsed`、错误串、常量 `m_iConstNow`、求值阶段 `m_eEvalStage`、是否 zonespanlist、packed factors 标志、stored field 标志、是否需要 DocID、UDF 调用列表、用户变量列表。**这些成员里只有两类会活过 `sphExprParse`：编译出的 `ISphExpr*` 树，以及通过 `ExprParseArgs_t` 出参写出去的标量标志。** 节点数组、扫描器、错误串全部随解析器析构。这条「只传重要状态」的纪律让求值段可以完全不依赖解析器的实现细节——它拿到的是一个普通的 `ISphExpr` 指针和一组值，可以在任何线程、任何 `CSphMatch` 上重复调用。

把两段并排看会更清楚：解析段是「字符串 → flex token → bison 归约 → 节点数组 → 四遍优化 → 类型检查 → ISphExpr 树 + 出参元信息」；求值段是「CSphMatch → 根节点 Eval → 孩子 Eval 递归 → 常量/列/UDF 组合 → 一个数值/串/MVA」。两段唯一的交接物是 `ISphExpr` 树与出参。**这正是「表达式能跨查询复用、开销随命中线性增长」的全部结构依据。**

## 关键取舍

**下标化节点数组 vs 指针树。** 解析期用整数下标连节点，遍历是数组跳转、缓存友好；代价是最终还要 `CreateTree` 另造一套对象树；收益是优化遍可以在紧凑数组上反复读写，不必处理指针重连。

**四遍优化在编译前 vs 求值时短路。** 常量折叠等放在解析期，代价是多一轮遍历；收益是每条命中省掉常量子树的重复计算，百万命中下收益被放大百万倍。

**多形态 Eval vs 单一 float。** `ISphExpr` 提供 float/int/int64/string/MVA 多种求值形态，代价是接口面更宽、默认实现要 `assert`；收益是同一棵树能被 filter、sorter、返回列按各自最优路径消费。

**ESphEvalStage 分级 vs 一律最后算。** 六级阶段把昂贵表达式推迟到过滤/排序之后，代价是阶段推导（`GetEarliestStage` 取最小）要跨 schema 判依赖；收益是 `SPH_EVAL_POSTLIMIT` 的表达式只在真正要返回的行上算。

**依赖闭包静态分析 vs 求值时按需取。** `AttrDependencyMap_c` 在解析期建反向哈希，代价是建 schema 时多一次遍历；收益是执行层知道必须预加载哪些列，避免求值到一半发现列没加载。

## 边界与常见误解

- **以为每条命中都会重新解析表达式，其实解析只在 `sphExprParse` 发生一次，命中上只调 `Eval`**。
- **以为常量折叠在求值时做，其实 `ConstantFoldPass` 在 `Create` 阶段跑，折叠后节点数组里只剩常量**。
- **以为 `ESphEvalStage` 是运行时判断，其实它由解析器在解析期算出并经 `ExprParseArgs_t` 的 `m_pEvalStage` 出参回填**。
- **以为表达式树是一棵指针树，其实解析期是 `CSphVector<ExprNode_t>` 加整数下标，`CreateTree` 后才变成 `ISphExpr` 指针树**。
- **以为 `ISphExpr` 只有 `Eval(float)`，其实还有 `IntEval` / `Int64Eval` / `StringEval` / `MvaEval` 多形态，按消费方选**。
- **以为 `NOW()` 每条命中取当前时间，其实 `m_iConstNow = time(nullptr)` 在解析期固定**。
- **以为深表达式会爆栈，其实超过 `TREE_SIZE_THRESH=20` 会估算栈并用 `Expr_ProxyFat_c` 包装**。
- **以为 UDF 参数都按 float 取，其实 `Expr_Udf_c` 的 `FillArgs` 按声明的 `arg_types` 分别调 `IntEval` / `Int64Eval` / `Eval` / `StringEval`**。
- **以为属性依赖是求值期动态发现的，其实 `AttrDependencyMap_c` 在解析期用传递闭包建好反向哈希**。
- **以为 `MultiNEPass` 只是语法糖，其实它把 `a!=b AND a!=c` 这类链做实质变换以减少求值分支**。
- **以为常量节点在求值树里还带原始字面量结构，其实 `CreateTree` 把它们变成 `Expr_GetIntConst_c` / `Expr_GetConst_c` 等无孩子的叶子求值器**。
- **以为所有函数节点都走同一求值形态，其实 `CreateTree` 按 token 分别造 `Expr_Mul_c` / `Expr_Add_c` / 地理距离等专用节点**。

## 源码落点

接口与数据结构在 `src/sphinxexpr.h`：`ISphExpr`（多形态 Eval）、`ESphEvalStage` 六级枚举、`ExprParseArgs_t`（两段交接契约）、`AttrDependencyMap_c`、`sphExprParse` 声明、`SPH_EXPR_GET_DEPENDENT_COLS` 命令。词法与语法在 `src/sphinxexpr.l` 的 `yylex` 与 `src/sphinxexpr.y` 的 `yyparse`。解析主流程在 `src/sphinxexpr.cpp`：`ExprParser_t::Parse` / `Create` / `Optimize` / `CanonizePass` / `ConstantFoldPass` / `VariousOptimizationsPass` / `MultiNEPass` / `CreateTree`，建树辅助 `CreateFuncExpr` / `PrepareFuncArgs` / `CreateUdfNode`，栈估算 `EvalStackForExpr` / `EvalMaxTreeHeight`，求值与依赖 `Expr_Udf_c` 的 `FillArgs` / `FetchAttrDependencies` / `AttrDependencyMap_c::IsIndependent` / `sphExprParse`。阶段决策在 `src/querycontext.cpp` 的 `GetEarliestStage` 与 `CSphQueryContext`。

## 参考

- [Manticore 官方手册：表达式与函数](https://manual.manticoresearch.com/Searching/Expressions)
- [Manticore 官方手册：UDF 与插件](https://manual.manticoresearch.com/Extensions/UDFs_and_Plugins)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)

## 与主核 / AI 的关系

表达式的「解析一次、逐命中求值」是一个很通用的模式：**把昂贵的结构分析（词法、语法、类型检查、优化、依赖闭包）集中在一次性的编译段，把热路径压到不可变树上的虚调用**。Manticore 的 `ISphExpr` 树就是一台小型 VM，输入 `CSphMatch`、输出值，`ESphEvalStage` 决定它在流水线的哪一级被驱动。对 agent 系统来说，这很像「把 prompt 模板/工具调用图先编译成可执行计划，再对每条输入复用同一份计划」：编译期做的常量折叠与依赖分析，等价于把不变的判断提前固化，运行期只保留最小的动态求值。要记住它的边界：**求值开销仍随命中数线性增长**——两级执行省掉的是解析与优化，不是求值本身；所以昂贵表达式要靠 `ESphEvalStage` 推迟到 postlimit，而不是指望编译能抹掉它的成本。与主核 `engine/db/` 相比，后者把表达式求值嵌在 `query/` 的执行器里，没有独立的 flex/bison 编译段与六级求值阶段；Manticore 把它做成一个可复用、多形态、带阶段调度的独立子树，是专用查询引擎在表达式密集场景下的取舍。
