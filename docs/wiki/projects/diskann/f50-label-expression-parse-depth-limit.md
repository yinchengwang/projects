---
project: diskann
feature: label-expression-parse-depth-limit
title: 标签表达式解析与嵌套深度上限：把 JSON 过滤对象建成语法树，逻辑嵌套最多两层
page_type: feature
schema_version: 2
refs:
  - path: diskann-label-filter/src/parser/query_parser.rs
    symbols: [ALLOWED_DEPTH_LIMIT, QueryFilterError, parse_query_filter, parse_query_filter_with_depth, get_value_by_path]
  - path: diskann-label-filter/src/parser/ast.rs
    symbols: [ASTExpr, CompareOp, ASTVisitor, PrintVisitor, Display]
---
# 标签表达式解析与嵌套深度上限：把 JSON 过滤对象建成语法树，逻辑嵌套最多两层

## 先讲个场景

你要在 DiskANN 里做带条件的向量检索：只搜“部门等于研发、或者分类是技术文档，同时审批状态不是草稿”的向量。表达这个意图的最直接做法，是写一个类似 MongoDB 的 JSON 对象：`$and` 里嵌 `$or`，`$or` 里每个字段再带 `$eq`、`$gt` 这样的比较操作符。`diskann-label-filter` 这个 crate 的解析器就吃这种对象：`parse_query_filter` 接收一个 `serde_json::Value`，吐出一棵 `ASTExpr` 语法树，后面的求值器只认这棵树。问题在于，JSON 是任意深度的，而语法树要在 Rust 的调用栈上一层层递归下来，每层递归还要切分 Vec、装箱 `Box<ASTExpr>`。如果放任调用方写出五十层嵌套的表达式，解析本身就可能变成一次栈溢出或者一场小的拒绝服务。源码给出的答案是给逻辑嵌套设一个硬上限 `ALLOWED_DEPTH_LIMIT = 2`，超过就用专门的错误变体 `NestingTooDeep` 拒绝。这个场景决定了本页要讲清的三个问题：哪些 JSON 结构会被翻成节点、深度怎么数，以及不合法的表达式在哪一步被拦下。

<figure class="wiki-viz" data-viz="diskann-f50-ast-tree" data-kind="tree-ops" data-title="示例表达式解析出的语法树：逻辑节点在上，字段比较在叶子"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f50-ast-tree.html" title="示例表达式解析出的语法树：逻辑节点在上，字段比较在叶子" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`parse_query_filter` 是整个 crate 的表达式入口，职责单一：把调用方写的过滤 JSON 翻译成 `ASTExpr` 语法树，并在这个过程中把结构问题和类型问题尽早报出来。它不执行任何过滤，也不接触索引数据；它只回答“这串东西是不是一棵结构合法、类型匹配的过滤树”。解析失败时返回 `QueryFilterError`，变体明确区分深度超限、不支持的逻辑运算符、不支持的比较运算符、值类型不符和一般解析失败。

## 机制是什么

解析器的工作方式可以概括为“递归下降，但递归的对象是 JSON 对象”。对每一个对象，它先看当前深度是否已经越过上限，然后看这个对象是不是一个逻辑运算符节点（`$and`、`$or`、`$not`），如果是就把子项逐个递归解析、把深度加一，最后把得到的子树包进对应的 `ASTExpr` 变体。如果对象不是逻辑节点，就把它当作“字段到条件”的映射来扫描，对每个字段下的每个比较运算符做白名单匹配，生成 `ASTExpr::Compare` 叶子。多个字段、同一字段的多个运算符会被隐式合并成一个 `And`。递归的最深一条路径决定最终成功还是失败：任何子树溢出上限，都会让整棵树的构造以 `?` 短路返回错误。

<figure class="wiki-viz" data-viz="diskann-f50-depth-branch" data-kind="flow-chart" data-title="一次递归调用里的检查顺序：先看深度，再看逻辑运算符，最后才看比较运算符"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f50-depth-branch.html" title="一次递归调用里的检查顺序：先看深度，再看逻辑运算符，最后才看比较运算符" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

语法树只有四种节点。`ASTExpr::And(Vec<ASTExpr>)` 表示所有子表达式都要成立；`ASTExpr::Or(Vec<ASTExpr>)` 表示至少一个成立；`ASTExpr::Not(Box<ASTExpr>)` 对单个子表达式取反，用 `Box` 是因为递归类型必须有确定的尺寸；`ASTExpr::Compare { field, op }` 是叶子，携带一个点号路径字段名和一个 `CompareOp`。`CompareOp` 有六个变体：`Eq(Value)` 与 `Ne(Value)` 直接包着 `serde_json::Value`，因此任意 JSON 值都能存进去；`Lt(f64)`、`Lte(f64)`、`Gt(f64)`、`Gte(f64)` 包的是原生浮点数，这就是“序关系只接受数字”在类型上的体现——非数字在构造节点之前就过不了 `as_f64()` 这一关。`Display` 实现与 `PrintVisitor` 把树打印成可读文本，例如 `AND(\n age>30,\n name=="John"\n)`，调试时可以直接看解析结果。除了树本身，解析器还有两个配套的小结构：`QueryFilterError` 枚举承载五种失败原因，`get_value_by_path` 则是一个按点号路径在标签 JSON 里取值的辅助函数，与解析分开，留给求值阶段使用。

图里把例子画成两层逻辑：根 `AND` 在深度零，它的两个子节点 `OR` 和 `NOT` 在深度一，`OR` 的两个 `Compare` 停在深度二；`NOT` 下面那个 `Compare` 也是深度二，因为 `$not` 的子项同样要递归一次。换言之，深度数的是“从根走到当前逻辑子项经过了几次递归”，根节点自己占深度零；而字段名到比较值的映射层（`{"a": {"$eq": 1}}` 里的 `$eq`）不会再加深一层。

再看这些节点在内存里怎么装。`And` 与 `Or` 装的是一个可能为空的向量，每个元素又是完整的 `ASTExpr`，所以树的每一层逻辑都对应一次堆分配；`Not` 只包一个子表达式，但同样因为类型递归必须借助 `Box` 放到堆上。叶子的字段名是 `String`，比较值分成两类：相等与不等把 JSON 原样存着，序关系统一只留一个八字节的浮点数。整棵树没有父指针、没有节点编号，也没有扁平化成数组，访问方式只有从根向下的模式匹配——`ASTVisitor` 定义四个方法，`visit` 按节点类型分派到 `visit_and`、`visit_or`、`visit_not`、`visit_compare`，任何想遍历树的代码都要顺着这棵树往下走。这就是为什么解析端的递归深度必须受限：不仅解析时递归，之后无论是打印、检查还是求值，都是在这棵更高的树上再递归一遍。

错误类型本身也值得一看。`QueryFilterError` 是普通的枚举，没有实现 `From` 之外的包装，`Display` 给每一条固定模板：深度超限把上限数字嵌进句子，不支持操作符的错误把操作符名嵌进去，类型错误同时带期望与实际。这意味着调用方若要区分具体失败原因，直接对这些变体做模式匹配即可，例如测试里就按 `NestingTooDeep { max_depth }` 取出上限来断言。

<figure class="wiki-viz" data-viz="diskann-f50-op-matrix" data-kind="matrix-grid" data-title="六个比较运算符与值类型的对应：$eq/$ne 存原值，序关系只收数字"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f50-op-matrix.html" title="六个比较运算符与值类型的对应：$eq/$ne 存原值，序关系只收数字" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 入口与深度计数

公开函数 `parse_query_filter(filter: &Value)` 只有一行实质代码：调用 `parse_query_filter_with_depth(filter, 0)`，把初始深度设为零。真正的逻辑都在带 `depth: usize` 参数的内部递归函数里。开局第一件事是判断 `depth > ALLOWED_DEPTH_LIMIT`，成立就返回 `QueryFilterError::NestingTooDeep { max_depth: ALLOWED_DEPTH_LIMIT }`。常量定义在文件顶部，注释写着这是过滤表达式的最大允许嵌套深度，值是二。严格大于意味着深度等于二的调用仍然可以继续，只要它不再往逻辑子项递归；深度三的调用才被拒绝。根调用是零，所以一棵树最多能在根之上再叠两层逻辑。

### 顶层必须是对象，然后先认逻辑运算符

若当前 `Value` 不是对象，直接返回 `ParseFailure("\"Not a JSON object\"")`。是对象之后，解析器按固定顺序尝试三种逻辑运算符。`$and` 只有在值能 `as_array()` 成功时才被认领，随后遍历数组、对每个元素用 `depth + 1` 递归；任何一个元素解析失败都会由 `?` 立即把错误往上抛，不会丢弃坏分支。收集完成后，若数组为空返回 `ParseFailure("Empty $and array or no valid expressions")`，否则包成 `ASTExpr::And(exprs)` 并直接返回，不再扫描别的键。`$or` 的代码与之对称，对应 `ASTExpr::Or` 和 `"Empty $or array or no valid expressions"`。`$not` 取单个子值，递归后包成 `ASTExpr::Not(Box::new(expr))`。三者的优先级由代码顺序决定：一个对象若同时写了 `$and` 与 `$or`，`$and` 先被认领，`$or` 被忽略；这种写法在测试里没有覆盖，调用方不应依赖。

### 未知的美元键：逻辑运算符白名单

逻辑运算符都没命中之后，解析器先检查键名：只要某个键以美元符号开头，就被当作未支持的逻辑运算符，返回 `UnsupportedLogicalOperator(field.clone())`。这一检查发生在逐字段处理之前，所以 `{"$any": [...]}` 得到的是逻辑运算符错误而不是比较错误。这里有一个细节：`$and` 的值若不是数组，`$and` 不会被认领，但它仍以美元键开头，于是落入这条检查，报的也是 `UnsupportedLogicalOperator("$and")`。也就是说，形状不对的内置逻辑键通过与未知键同一条路径被拒，错误消息只带键名，不带数组下标。

### 字段映射与比较运算符白名单

过了美元键检查，剩下的键都被当作字段名处理。对每个字段，它的值必须是对象才会被进一步展开；不是对象（例如 `{"a": 1}`）则静默跳过。展开后逐项匹配操作符字符串：`$eq` 与 `$ne` 把 `val.clone()` 原样放进 `CompareOp`，因此数字、字符串、布尔、数组、对象都能用；`$lt`、`$lte`、`$gt`、`$gte` 则先调 `as_f64()`，成功就用 `CompareOp::Lt(num)` 这样的节点，失败则返回 `InvalidValueType("numeric", val.to_string())`，错误里带了期望类型和实际值的文本。`$in` 与 `$nin` 虽然出现在源码的匹配分支里，但处理是立即返回 `UnsupportedComparisonOperator(op.clone())`；源码中带 `$in` 的测试被标了 `#[ignore]`，注释写着该运算符已被移除。其他任何字符串都走默认分支，返回同一个不支持的比较运算符错误。每次成功匹配都生成一个 `Compare` 叶子，字段名原样保留点号路径。

### 隐式合取：对象迭代顺序

一处容易忽略的实现细节是，解析器用 `obj.iter()` 遍历字段、用 `cond_obj.iter()` 遍历同一字段下的运算符，顺序就是 `serde_json::Map` 的迭代顺序（默认 BTreeMap，按键字典序，而不是书写顺序）。所有生成的 `Compare` 被推进一个 `subexprs` 向量。若最终只有一个，直接返回那一个，不包一层 `And`；若有多个，包成 `ASTExpr::And(subexprs)`。于是 `{"age": {"$gte": 18, "$lt": 65}}` 与 `{"a": {...}, "b": {...}}` 都会得到隐式合取的语法树，而 `{"a": {"$eq": 1}}` 得到的是一棵只有叶子的树。源码测试里专门有一条检查多运算符被合成两个 `And` 子项，并注明顺序不保证。

### 空结果与兜底错误

如果字段扫描完一个叶子都没产出，返回 `ParseFailure("No valid expressions found")`。这条覆盖了空对象 `{}`、只含非对象字段值的对象、以及像 `{"$and": {"field": {"$eq": 1}}}` 这种把逻辑键写错形状的对象（它先在美元键检查处被拦成 `UnsupportedLogicalOperator`，真正走到这里的是 `{}` 与 `{"a": 1}` 这类输入）。源码测试 `test_empty_filter`、`test_non_object_filter`、`test_malformed_logical_structure` 分别锁定这些行为。

### 错误信息的粒度

`QueryFilterError` 的 `Display` 是模板化的：`NestingTooDeep` 打出 `Maximum nesting depth of 2 exceeded`；未支持的操作符打出 `Unsupported logical operator: $invalid` 或 `Unsupported comparison operator: $invalid`；类型不符打出 `Invalid value type: expected numeric, got "not-a-number"`；`ParseFailure` 则是一段固定文案。错误枚举里没有任何位置信息：没有 JSON 路径、没有字节偏移、没有数组下标。因此“报错能指到具体的运算符或期望类型”是对的，但“能指到表达式里的行列位置”是这个实现给不了的，需要在调用方自己补上下标或路径。

### 辅助函数与打印

`get_value_by_path` 把点号分隔的字符串切成若干段，从根对象一路 `map.get(key)` 取值，中途遇到非对象就返回 `None`。它属于标签文档的取值工具，解析器只保存字段名字符串，不展开路径；求值时才会用它取到值再比较。`PrintVisitor` 则让语法树可以转回文本：`And` 与 `Or` 都按缩进层次打印，单子项折叠、空子项分别打印 `true`/`false`；`CompareOp` 的 `Display` 输出 `==`、`!=`、`<`、`<=`、`>`、`>=` 六个符号，因此测试可以直接断言打印字符串。这些都是解析之外、围绕语法树的读侧工具。

### 与其他解析器无关

本页只讲 `diskann-label-filter/src/parser/` 下的这个 JSON 解析器。仓库里另有 RFC 草案目录下的解析实验代码，也有 `query.rs`、`document.rs` 等模块，它们不在本页的引用范围内；凡是说“解析器”都指 `parse_query_filter` 及其递归函数。

## 一次操作里数据怎么变

拿指南场景里的表达式走一遍：`{"$and":[{"$or":[{"dept":{"$eq":"rd"}},{"kind":{"$eq":"doc"}}]},{"state":{"$ne":"draft"}}]}`。调用 `parse_query_filter`，深度零，根对象有 `$and` 并且值是数组，非空。遍历第一个元素：一个只有 `$or` 键的对象，深度一，`$or` 值是数组，继续遍历它的两个元素。第一个是 `{"dept": {"$eq": "rd"}}`，深度二，没有美元键，字段 `dept` 的值是对象，`$eq` 命中，生成 `Compare { field: "dept", op: Eq("rd") }`，单叶子直接返回。第二个同理生成 `Compare { field: "kind", op: Eq("doc") }`。`$or` 收集到两个叶子后包成 `Or(vec![...])` 交回深度一的调用。第二个元素 `{"state": {"$ne": "draft"}}` 同样在深度二被解析成单个 `Compare { field: "state", op: Ne("draft") }`。根节点收集到两个子项，返回 `And(vec![Or(...), Compare(...)])`。整个过程中 `Value` 只在 `$eq`/`$ne` 处被克隆进节点，其余节点改由路径与数值承载。

为了对比成功与失败，把表达式改成 `$and` 套 `$or` 再套 `$and`：根深度零，`$or` 在深度一，内层 `$and` 在深度二，它的字段比较又递归到深度三。深度三的调用第一行就失败，`NestingTooDeep` 沿 `?` 一层层返回，调用方拿不到任何部分结果。

把这次过程按时刻摆开，变化落在三个地方。第一处是深度计数：从根零开始，每进入一层逻辑子项就加一，一旦到达三就触发拒绝；同一层的兄弟子项是逐个调用的，因此前一个兄弟解析成功不会让后面的深度累加，深度只取决于“路径有多深”，不取决于“树有多宽”。第二处是已构造的子树：解析一个 `Compare` 时，字段名从键名克隆而来，比较值按操作符决定是克隆原值还是转成浮点数；解析一个逻辑节点时，要等所有子项都递归成功才把向量包进节点，所以中途失败时这个正在构建的向量连同已经解析好的兄弟一起被释放，不会留下半棵树。第三处是返回值：成功时调用方拿到一个新的 `ASTExpr` 拥有权，失败时拿到一个 `QueryFilterError`。这两者互斥，调用方要么得到整棵可求值的树，要么得到明确归类的原因。

还可以把同一表达式换成两种顺序来观察。若把内层那个 `$and` 的字段去掉、只留两个比较（即示例里的形状），深度二的调用停在叶子，整棵树成功构造；若在深度二的字段上写一个不支持的比较运算符 `$in`，报出来的就是 `UnsupportedComparisonOperator` 而不是深度错误，因为深度先在某条分支通过了才有机会走到那个字段。这有助于理解检查顺序如何影响最终拿到的错误：深度是每一层入口的总闸，运算符白名单只在已经进入该层后才发挥作用。对调用方来说，改法也不同：前者需要把查询拆浅，后者只需换掉运算符。

## 关键取舍

深度上限取二，而不是不限、或者做成可配置参数。上限低意味着三种逻辑运算符能组合出的真实查询形状有限，例如“与里面套或、或里面套与”就已经触顶，用户必须改写或者在应用层拆成多次查询再合并。换来的是解析递归深度恒定、语法树高度可控、也挡住了恶意深嵌套。没有提供配置入口也意味着这是一个明确的契约而非建议。

把类型检查放在解析期，而不是求值期。序关系运算符在构造 `CompareOp` 前就把值转成 `f64`，非法类型连树都建不出来；代价是 `as_f64()` 会把所有 JSON 数统一成浮点，整数超过浮点精确范围时精度会丢，而这一点实现里没有额外分支保护。只做白名单匹配、不带位置，则让错误处理保持简单，但调用方要自己定位问题所在的运算符。

## 边界与常见误解

- **“嵌套深度上限”数的是逻辑运算符的递归层数，不是 JSON 的键层数。** 字段名到 `$eq` 的值这一层不会再递归；一个对象里出现多少个字段、一个字段下出现多少个运算符都不会触顶，只会让叶子数量增加。
- **上限是二，不是三。** 源码里 `ALLOWED_DEPTH_LIMIT = 2`，检查是 `depth > 2`；根在零，所以允许两层逻辑嵌套在其内，第三层逻辑子项被拒。
- **报错不带位置。** `QueryFilterError` 只携带操作符名、期望类型或上限值；没有任何行列或 JSON 路径。清单式描述里的“指到具体位置”应理解为指到出问题的运算符或类型。
- **错误检查顺序有先后。** 深度检查在每个递归调用的最前面，先于逻辑运算符识别；未知的美元键检查先于逐字段扫描；因此同一表达式若同时有深度超限与不支持的比较运算符，先报的是深度问题。
- **一个对象既写 `$and` 又写 `$or` 时只认 `$and`。** 这是代码顺序造成的，不是语法错误；不要依赖这种行为。
- **`$in`、`$nin` 已经不在支持列表里。** 源码匹配分支对它们显式返回不支持错误，对应的测试已忽略。
- **字段值不是对象时被跳过，而不是报错。** `{"a": 1}` 会落入“没有有效表达式”的 `ParseFailure`，`{"a": {"$eq": 1}, "b": 2}` 则会忽略 `b` 只保留 `a` 的条件。

## 源码落点

| 位置 | 符号 | 作用 |
|---|---|---|
| `diskann-label-filter/src/parser/query_parser.rs` | `ALLOWED_DEPTH_LIMIT` | 逻辑嵌套上限二 |
| 同上 | `QueryFilterError`、`Display` | 五种解析错误变体及文案 |
| 同上 | `parse_query_filter` | 入口，以深度零调用内部函数 |
| 同上 | `parse_query_filter_with_depth` | 深度检查、逻辑节点递归、比较白名单与隐式合取 |
| 同上 | `get_value_by_path` | 点号路径取值，供求值阶段使用 |
| `diskann-label-filter/src/parser/ast.rs` | `ASTExpr`、`CompareOp` | 四种树节点与六种比较操作符 |
| 同上 | `ASTVisitor`、`PrintVisitor`、`Display` | 访问者与语法树打印 |

## 参考

- [MongoDB 查询操作符文档](https://www.mongodb.com/docs/manual/reference/operator/query/)：`$and`、`$or`、`$not` 与比较运算符的语义背景，DiskANN 的 JSON 形状与之相似但支持范围更窄。
- [serde_json `Value`](https://docs.rs/serde_json/latest/serde_json/enum.Value.html)：`as_f64`、`as_array`、`as_object` 等类型判断方法的说明。
- [Rust 递归枚举与 `Box`](https://doc.rust-lang.org/book/ch15-01-box.html)：`Not(Box<ASTExpr>)` 为什么必须装箱的语言背景。

## 与主核 / AI 的关系

这套解析器的思路对主核（`engine/db/`）的向量检索过滤有直接参考价值：把外部输入的结构化过滤条件先编译成受限的语法树，在编译期就做深度与类型白名单检查，再交给执行器求值。对 AI 检索服务而言，过滤条件常由模型或用户生成，深度上限和运算符白名单相当于一道天然的护栏，避免任意 JSON 进入递归解析。需要注意的是它的错误不含位置信息，若要把解析错误回传给模型让其重写，建议调用方在错误里补上字段或下标。
