---
project: manticoresearch
feature: filter-tree-hashed-leaves
title: "Manticore 过滤树：布尔节点递归创建，叶节点减到属性、JSON 或表达式"
page_type: feature
schema_version: 2
refs:
  - path: src/sphinx.h
    symbols: [FilterTreeItem_t, CSphFilterSettings]
  - path: src/sphinxfilter.cpp
    symbols: [AddQueryFilter, CreateFilter, CreateFilterNode, CreateFilterTree, CreateFiltersFromSettings, ReorderAndCombine, OptimizeFilters]
  - path: src/sphinxexpr.cpp
    symbols: [ExprLocatorTraits_t, Expr_JsonField_c]
  - path: src/columnarfilter.cpp
    symbols: [GetAttributeName, ColumnarFilter_c]
  - path: src/searchdsql.cpp
    symbols: [OptimizeFilters, CSphQuery]
  - path: src/sphinxfilter.cpp
    symbols: [CreateFilterNode, CreateFilterTree, CreateFiltersFromSettings]
  - path: src/querycontext.cpp
    symbols: [CreateFilters]
---

# Manticore 过滤树：节点的组合与叶子的实际筛选器

## 先讲个场景

查询可以是“状态为开启，且价格不超过某个数”，也可以带多层括号和 OR。解析阶段将条件和布尔关系分开存；建立执行对象时，树只需决定哪里做 AND 或 OR，每个叶条件还得查出属性、表达式或 JSON 的含义，才能决定用什么比较器。它不是真正执行布尔或数值比较的那一步。理解和构造筛子不同，仍要等真实行通过或跳过才能回答查询的是哪些商品。这样构造一层不必反复读取行值，却仍不等于实际数据已经通过或跳过了筛选。长的一层构造可以一会儿完成，却要等反复读取列数据后才产生命中；把构造成功的过滤器当成已经对全部命中作出判定，就会混淆这一步。`FilterTreeItem_t` 指向条目列表中的数字，叶子的 `CreateFilter` 可能从普通属性读取，也可能用列存、JSON 提取或表达式求值；单个布尔判断或数值比较仍由叶子负责，并非顶层函数的职责。

## 一句话职责

Manticore 的 `CreateFilterTree` 将布尔树递归建成过滤器对象，`CreateFilter` 按叶名称和类型创建具体比较；`sphinxfilter.cpp` 还管理不需要树形组合的普通过滤列表，二者一起进入查询上下文。

## 机制是什么

<figure class="wiki-viz" data-viz="manticoresearch-f22-filter-tree-build" data-kind="tree-ops" data-title="同一条件的树、叶与实际筛选器：递归建树不等于每行求值"></figure>

### 布尔组合和具体值比较不在同一层

`CreateFilterNode` 接受节点下标，若 `m_iFilterItem` 非负便取 `m_pFilters` 里的一个 `CSphFilterSettings`，调用 `sphCreateFilter` 并将它返回的 `unique_ptr` 交给本层。若它不是叶，就递归创建左右孩子，再以 `m_bOr` 选用 `Filter_Or` 或 `Filter_And2`。树表保存左右下标与过滤项索引；实际创建的对象通过返回的过滤器指针组合，二者是不同容器。

`AddQueryFilter` 已有树表时，追加一个引用新设置条目的叶节点，再追加左右指向原根和新叶的 AND 节点。`AddQueryFilter` 追加新设置条目，以及用原根和这个新叶子构成 AND 的孩子位置；树表和列表位置分开增长。SQL 添加过滤时先设节点指代列表的叶，再设置条目索引并追加过滤器设置。执行阶段仍须分别处理树、普通列表和权重过滤。

### 原配置不是已准备的对象

`CreateFiltersFromSettings` 若设置列表为空，就在树检查之前返回成功。列表非空且已有非空树时，先交给 `CreateFilterTree`；已有树时源码先递归得到根对象；如果设置列表非空，同一函数之后还会构造列表并覆盖上下文中的过滤器字段。因此同一个函数里的构造动作不等于把两套对象叠加。最终选择哪个对象及其处理角色，要沿调用者继续读取的路径确认。

列表中的特殊名称可能被跳过或换成不同条件，比如全扫描的权重、行号范围在该上下文不声明。比较深的树还可在独立栈中构造代理，再由查询侧等待、释放或求值。创建流程及代理处理都要与返回对象或错误一起阅读。

普通列过滤未必有树。没有树时，源码可以在组合之前执行 `OptimizeFilters`，合并某些同属性范围或数值条件，或产生可由索引直接拒绝的过滤；另有按估计选择性与原本次序形成列表的步骤。它的行为与逐条递归构造列表不同，也不表示划分到多个 OR 叶中的条件能任意做同样合并。

## 数据结构长什么样

### 树的边、叶的索引与列表中的条件

<figure class="wiki-viz" data-viz="manticoresearch-f22-filter-leaf-matrix" data-kind="matrix-grid" data-title="原设置、比较方式和名称与类型：同一叶子的不同检查面"></figure>

`FilterTreeItem_t` 有 `m_iLeft`、`m_iRight`、`m_iFilterItem` 与 `m_bOr`。左右是树节点位置，过滤项是条件列表位置，不是上图中的值。没有保存对应字符串的位置写成左侧哨兵 −1，真正的内部节点左右都有位置。`m_bOr` 为真时选 OR，为假时内部节点按 AND 组合。布尔树里的基本比较器另在叶子内建立，所以并非树对的每个节点都有四种 AND、OR、NOT、比较运算符。节点存下标和标志，真正比较器由 `CreateFilter` 在另一层创建。

### 树用下标保存构造，叶子是实际对象

<figure class="wiki-viz" data-viz="manticoresearch-f22-filter-tree-recursion" data-kind="step-machine" data-title="从树根到叶子建立对象；取下标、构造和后续评估分开"></figure>

叶条件用过滤器设置保存：名称、过滤类别、范围、值列表或字符串都属于输入。除此之外还有权重、JSON 或别名等来源，同一设置也不局限于一个数值。树表可以在解析时建立叶节点，或在执行准备时由内部步骤向列表追加条件，例如滚动范围或连接过滤。一个叶的起源要沿这个关联查看，不能凭用户是否写了某个名字判断。

### 过滤器对象持有材料与作用范围

创建成功的叶是 `ISphFilter` 类型的对象，不是普通表行。它可能使用原属性定位，也可能有 JSON 提取函数、文档存储字段函数或列存定位。普通属性的读取、列存迭代器的读取与表达式的回调是不同组合。有的过滤器在构造时已设定边界和值，有的要随着上下文设置池、列存或权重；源码因此分别设置材料、调用行判定或把它交给其他阶段。甚至一个界面的普通布尔返回值，也可能还要结合对象所属的层次判断是否参与了这一轮行筛选。不要把定义中的 `C` 指针直接视为数据已存在或已接通所有后端。

数据关系还包含第二类身份：名字可能指向匹配结果 schema 的属性，也可能指向索引原列。例如结果里用别名显示过的列，生成过滤器时得确认它代表哪个原始列，以及读取器实际来自哪一个对象。只有名称与范围还不够，能创建对象也要能适当取得它要比较的值。

## 怎么实现的

### 先从名称和类别创建叶，再给对象填设置

`CreateFilter` 依次尝试特殊过滤、设置修正、连接空值、表达式和普通属性等入口。表达式入口在条件属于表达式或 JSON 列别名时可解析成 `ISphExpr`，检查某些来源能否作过滤。普通属性入口不再接受未处理的列存属性，但在获准的地方可以另外造列过滤。JSON 特别区分属性存在与实际路径值，例如非空类型还需要验证键这个条件，否则只套一个独立比较并不等于原语义。

`CreateFilter` 还会把返回对象的作用域设置到一起：能赋定位的赋定位，给出范围、字符串、值及排除包装，再交给调用者。某个 `TryToCreate...` 分支先创建成功，下面的分支可跳过其重复工程。因此看名称像一般属性就认为最后必走普通读取，是不了解构造尝试的顺序。此处也不承诺所有看起来通用的过滤符号都由 `CreateFilter` 执行，外层执行器或索引仍可能直接处理同一设置。

`TryToCreateExpressionFilter` 对解析成功的表达式调用 `CreateFilterExpr`。成功产生一个过滤器，说明它符合这个构造器给出的类型和参数条件；若解析失败且尚无可见错误，该辅助函数会填入无此过滤属性。调用者最后可能在某些合法的路由中接收空对象；因此不能单独根据外层保存的指针不为空、为空或某种报错就概括全查询的成功和命中数。尤其是问题中的过滤资格与“没有命中的常量假过滤器”，是不同的源语义。

### 表现相似的名字可对应不同的输入路径

`ExprLocatorTraits_t` 保存 `m_tLocator`、`m_sAttr` 和可转移给其他读取器的 `m_sColumnarAttr`。普通属性表达式在 `SPH_EXPR_GET_DEPENDENT_COLS` 时报告名称；列存读取器有单独的 `SPH_EXPR_GET_COLUMNAR_COL`。JSON 字段的快速访问类同样通过带定位的对象返回引用名，JSON 的解析函数和名称则另外计算。两者都能从表达式树的某个值得到数据，但不能互用命令、忽略提取器或默认使用同一类型的对象。

源码的结果 schema 检查与索引原列查询要联合使用：匹配结果中的列可能用了别名，也可能改为表达式。`GetAttributeName` 因此可把列存或存储表达式还原到所引用的原列名，过滤和排序由此寻找正确的读取路径。

### 数组组合中记录权重，且可能另行创建普通过滤

`CreateFilterNode` 通过 `IsWeightColumn` 记录当前叶是否引用权重，并在成功拼接子过滤器时把情况向上汇总。若整棵根过滤器涉及权重，外层把它存到权重过滤阶段，不涉及时则进入普通字段。这个标记说明过滤器放在哪一笔处理，不证明下一轮行评价会先运行哪个分支。装饰栈保护也可能在建立后包住整棵树，所以看外观函数仍要区别内部类和包住它的代理类。

`CreateFiltersFromSettings` 在构树后仍调用 `CreateFilter` 构造列表并组合这些对象，并用结果写入上下文的普通或权重过滤字段。这同一个函数里的构造动作不等于各对象并行保存，最后保留哪个对象要沿调用者处理路径继续确认。列表还可能通过条件合并或省略某些条目，具体由查询的上下文决定。列表与树表的输入关系不能仅从其中一张推断。实际计划还要对照各执行器怎样调用 `sphCreateFilters`。

## 一次操作里数据怎么变

设想一个示例：条件列表保存开启状态、某个范围以及带 OR 的分支，树根位于表尾。最初的配置结构只有名称、期望范围和连接标志，并没有任何一行商品。建立时从根进入，先构造左右。如果某一枝只有一条名称，就去相应列表位置取类型，得到范围过滤器、列存读取器或 JSON 过滤工具；只有两个子对象都成功创建，才可按相应布尔运算组合它们。这个树构造函数只负责组装对象，本身不比较商品值。某些叶子是较深的别名或表达式，会逐步创建它的取值对象；失败后外层应停下，不应把未生成的对象认作一个合法空数据集。

当过滤器准备好后，查询上下文可以把它装在普通或权重路径；外层如因树规模需用独立栈，会以代理包住原树；在这种情况下构造对象与之后评估仍不是同一步。之后某条行才会被这个对象判定；返回布尔值、因条件跳过或出错，与这里的布尔 AST 构成是不同阶段。此时取得的仍是用来筛选的对象，不等于已经得到实际通过查询、可读取全部字段的商品。

后面的设置列举还可能由解析器增加新条件，如分页范围、一个不涉及树的新过滤，或连接到其他属性的表达式。它们可受原设置过滤影响，真的进普通列表并不保证改写了树。有些字段在当前结果已经化成表达式，而原索引还有相应的列；准备和构建时需要追到原列。看起来像同一个名称的过滤对象可能因此有不同操作数，这比把名称当唯一 ID 更安全。

## 关键取舍

- **把组合保存在表中，把各叶的比较交给具体类别。** 表的节点只保存或少保存组合索引与布尔标志，实际叶可以连接范围、表达式、列存或 JSON，后续增加新类型的比较时无须把树变成大分支。代价是关键信息分散到两表与名称空间：访问正确的数值、在正确阶段求值以及及时报错仍需多层流程配合。
- **查询准备可以在创建对象前简化设置。** 没有额外组合要求时可以合并若干数值条件；普通列表、权重分支和重排能分别处理。代价是“条件列表”不是对执行策略的字符字面快照，某处仅剩一项不能告诉读者原 SQL 只有这一项，而深层布尔树也不能随意采用只适用于普通列表的替换。
- **需要为每种实际提供者核验列身份。** 登录名称、别名和原始列名有时相同，有时到不同层才解析；定位和目标过滤读取器也不总是同一种。分开检查身份使列存后端可以工作而不把它当普通行，但使诊断依赖索引、当前 schema 及实际字段类型。源图中不同的尝试次序并不给这些途径的数量或速度排名。

## 边界与常见误解

- **“树只有叶子，没有 AND 的运算。”** `CreateFilterTree` 组合的是 AND 和 OR，常用的相等、地址范围、集合或属性间比较都已包含在各自叶内。叶名字虽然看起来是某一个名字，它仍可能承载函数或别名表达式。不要把顶层建树路径解释为简单的四则运算表，也不要从分类名称认定所有属性都走一遍同样的比较对象。
- **“有空列表就没过滤，有树就无须普通过滤，一次 CreateFilter 即一整条 SQL。”** 普通与权重列表、原有树可能在查询中并存，调用者还可增加子条件，树不同性质依据不同表项。正确的问题是当前 context 实际提供哪些设置、谁调用构造、过滤放哪个阶段以及返回了什么；只有表存在，不表示每个分支已经通过认证或正在运行。
- **“见过一个属性过滤器，就能替代任意表达式或 JSON；有过滤器的实现就等于全部类型都能列存加速。”** JSON 路径和类型有单独检查，表达式的存储访问也可能不被允许进入叶入口。列存过滤有自身类型判断及列名访问路径，并非见到同名属性就存在同一对象。构造一个可用筛选器，更不是说外部索引已决定选它作为最快迭代路径。
- **“CreateFilterTree 成功返回，就证明后续所有行都被这个表达式按正确顺序过滤且命中已输出。”** 它负责构造与给出结果/错误，后续还牵涉迭代器、权重、缓存和求值。配置文件中有字面条件与实际加载和预处理后的对象不一样，图中也不能作为谓词取舍或性能前后基准。

## 源码落点

- `src/sphinx.h` 的 `FilterTreeItem_t`，以及 `src/sphinxfilter.cpp` 的 `AddQueryFilter`、`CreateFilterNode`、`CreateFilterTree`：说明表的左右下标、叶设置引用与布尔组合。
- `src/sphinxfilter.cpp` 的 `CreateFilter`、`CreateFiltersFromSettings`、`ReorderAndCombine`、`OptimizeFilters`：说明入口类型和列表的独立处理，以及失败与过滤阶段的边界。
- `src/sphinxexpr.cpp` 的 `ExprLocatorTraits_t`、`Expr_JsonField_c`，以及 `src/columnarexpr.cpp` 的 `Expr_GetColumnar_Traits_c`：说明具体叶使用的不同表达器和按列查询的接口。
- `src/querycontext.cpp` 的 `CreateFilters`：将过滤创建接入上下文，构造结果保存后供查询执行使用。

## 参考

- [Manticore Search：过滤器的创建和树组合](https://github.com/manticoresoftware/manticoresearch/blob/master/src/sphinxfilter.cpp)。
- [Manticore Search：查询上下文](https://github.com/manticoresoftware/manticoresearch/blob/master/src/querycontext.cpp)。
- [Manticore 过滤与属性](https://manual.manticoresearch.com/Searching/Filters)：用户侧的条件的可写形式也要以实际类型、索引模式和版本支持为准。

## 与主核 / AI 的关系

对语义筛除之外，建议用结构化代码保留查询条件、实际选出的过滤对象与其作用角色。做模型提示中的事实回溯或者检索前的策略筛查，也不能把构造时过滤树的成功返回当作用户请求已得到满足。若复用该模型做查询规划，该区分组合器、读取器和比较器即可帮助定位；它不提供真实语料或模型的准确性保证。
