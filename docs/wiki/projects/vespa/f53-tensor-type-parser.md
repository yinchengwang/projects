---
project: vespa
feature: tensor-type-parser
title: TensorTypeParser：类型字符串的解析与校验
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java
    symbols: [TensorTypeParser, fromSpec, START_STRING, END_STRING, indexedPattern, mappedPattern, tryParseIndexedDimension, tryParseMappedDimension, parseValueTypeSpec, formatException, dimensionOrder]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorType.java
    symbols: [TensorType, fromSpec, Value, fromId, Builder, Dimension, indexed, mapped, build]
  - path: document/src/main/java/com/yahoo/document/TensorDataType.java
    symbols: [TensorDataType, getTensorType, isValueCompatible]
---

# TensorTypeParser：类型字符串的解析与校验

## 先讲个场景

schema 里写 `field embedding type tensor<float>(x[768])`，ONNX 模型的输入输出写着 `tensor<float>(input{}, x[10])`，查询参数里写 `queryFeature type tensor(x[])`——这些字符串散落在应用包的不同角落，最终都要变成同一个 `TensorType` 对象。把它们转换过去的就是 `TensorTypeParser.fromSpec`。它做的事看起来简单：读一个字符串，吐一个类型对象。但真正的值在于"写错时怎么报"：`tensor(x[3]` 少个右括号、`tensor(x{3})` 把 mapped 维度写成带长度、`tensor<float32>(x[3])` 值类型拼错、`tensor(x[abc])` 长度不是数字——这四类错分别在不同位置被发现，报错信息也各不相同。Parser 把语法层的形状检查、值类型括号检查、维度记号检查分成三道，任何一道不过都在解析期抛异常，不会让一个含糊的类型流到喂数据或查询阶段。这页拆的就是这条解析流水线：外壳怎么剥、值类型怎么取、维度怎么逐段归约、两类错误为什么报得不一样、成功与失败时返回的东西差在哪。

## 一句话职责

`TensorTypeParser` 把类型串（如 `tensor<float>(x[3],y[4])`）解析成 `TensorType`：剥外壳、读值类型、逐维匹配 indexed/mapped 正则，写错的记号与括号在解析期就抛带位置信息的异常。

## 机制是什么

### 它就是两个正则加一段切分

整个 Parser 的核心只有两个 `Pattern`：`indexedPattern = (\w+)\[(\d*)\]` 匹配 `x[3]` 或 `x[]`，`mappedPattern = (\w+)\{\}` 匹配 `name{}`。`fromSpec` 剥掉外壳后，把维度段按逗号 `split(",")`，每片先试 indexed 正则再试 mapped 正则，都不中就报格式错。没有语法分析器、没有状态机库、没有 AST——类型串的语法足够简单，两段正则加一次切分就覆盖全部形态。这也是它能放在 vespajlib 里被 document、config-model、container 各端共用的原因：零依赖、纯字符串处理。

### 入口有两个重载

`fromSpec(String)` 是对外入口，内部调 `fromSpec(specString, null)`。第二个参数是可选的 `dimensionOrder` 列表：若非 null，解析时按用户写法顺序把维度名逐个加进去。这是唯一能拿回"写法顺序"的通道——`TensorType` 构造器会把维度按名字排序，所以需要一个旁路保存原始顺序。大多数调用方用不着它，传 null 即可。

### 外壳检查只认死前缀后缀

`fromSpec` 先 `trim()`，然后要求字符串以 `tensor` 开头、以 `)` 结尾，否则走 `formatException`。注意这里用的是 `startsWith`/`endsWith` 而非完整正则：`tensor(x[3])junk` 中以 `)` 结尾不为真会被拒，但 `tensorx(x[3])` 中以 `tensor` 开头为真，接下来 `substring` 会切出 `x(x[3]`，后续维度解析才失败。外壳检查是快速拒绝，不追求一次定位所有错误。

### 值类型段由第一个左括号定位

剥掉 `tensor` 与末尾 `)` 后得到 `specBody`。若它以 `(` 开头，说明没写值类型，直接按默认 `DOUBLE` 处理，维度段是 `substring(1)`。否则用 `indexOf("(")` 找第一个左括号，找不到就报格式错；左括号之前的整段交给 `parseValueTypeSpec`，之后的作为维度段。这个"找第一个括号"的分界决定了值类型必须写在维度段之前且用尖括号包裹——写在别处就会被当成维度记号而匹配失败。

### parseValueTypeSpec 只做括号与枚举比对

`parseValueTypeSpec` 要求入参以 `<` 开头、以 `>` 结尾，否则抛带"Value type spec must be enclosed in <>"细节的格式异常。去掉尖括号后的内容交给 `Value.fromId`，后者遍历 `DOUBLE`/`FLOAT`/`BFLOAT16`/`INT8` 的 id 比对，找不到就抛 `IllegalArgumentException`。Parser 用 try/catch 接住这个异常，把它的消息作为细节再包一层 `formatException`。所以 `tensor<float32>(x[3])` 的报错会带上 fromId 的"must be either double, float, bfloat16 or int8"——错误从枚举层原样冒泡到解析层。

### 两类维度各自成对象

`tryParseIndexedDimension` 用 indexedPattern 匹配，group(1) 是名字、group(2) 是长度串；长度串为空调 `Dimension.indexed(name)` 造未定长维度，非空调 `Dimension.indexed(name, Integer.valueOf(size))` 造定长维度。`tryParseMappedDimension` 用 mappedPattern 匹配，只取 group(1) 名字调 `Dimension.mapped(name)`。两者都返回 null 表示"不是我这个格式"，由调用方决定下一步。注意 `Integer.valueOf` 会把非数字长度抛成 `NumberFormatException`——但 indexedPattern 的 `\d*` 已经保证 group(2) 全是数字，所以正常路径不会走到这里。

<figure class="wiki-viz" data-viz="vespa-ttparser-machine" data-kind="step-machine" data-title="类型串逐段解析成维度表并收尾的推进过程"></figure>

## 数据结构长什么样

### Parser 的静态字段

| 字段 | 值 | 作用 |
|---|---|---|
| `START_STRING` | `"tensor"` | 外壳前缀，判断是否要走类型串解析 |
| `END_STRING` | `")"` | 外壳后缀，与前缀一起构成快速拒绝 |
| `indexedPattern` | `(\w+)\[(\d*)\]` | indexed 维度正则，捕捉名字与可选长度 |
| `mappedPattern` | `(\w+)\{\}` | mapped 维度正则，只捕捉名字 |

四个字段都是 `private final static`，类本身没有实例状态——`fromSpec` 全走静态方法。把 Parser 做成无状态工具类，意味着它可以被任意线程并发调用而无需 synchronization。

### 正则的两个捕捉组

`indexedPattern` 的 `(\w+)` 捕捉维度名，`\[(\d*)\]` 捕捉方括号里的数字（`\d*` 允许空串）。`x[3]` 匹配出 name=`x`、size=`3`；`x[]` 匹配出 name=`x`、size=空串。`mappedPattern` 的 `(\w+)\{\}` 只捕捉名字，花括号里不允许任何内容——`name{3}` 匹配失败，会落到格式错。两个正则都用 `matcher.matches()` 做全匹配，不是 `find()`，所以 `x[3]y` 这种尾部多余字符不会被误接受。

### formatException 的三个重载

`formatException(String spec)` 传 `Optional.empty()`；`formatException(String spec, String detail)` 把细节包成 `Optional.of`；核心的 `formatException(String spec, Optional<String> errorDetail)` 真正抛异常。三条消息拼成一句：固定前缀"a tensor type spec must be on the form tensor..."，可选的细节句，以及两个例子 `tensor(x[3])` 与 `tensor<float>(name{}, x[10])`。注意核心方法内部直接 `throw`，名字叫 formatException 但返回类型是 `IllegalArgumentException`——调用处写 `throw formatException(...)` 时其实是双重 throw 语法，无害但容易看花眼。

### 与 TensorType 的分工边界

Parser 只产出两样东西：`TensorType.Value` 与 `List<TensorType.Dimension>`。它不校验维度名是否合法——那在 `Dimension` 构造器的 `requireIdentifier` 里；它不排序维度——那在 `TensorType` 主构造器里；它不派生子类型——也在那里。Parser 的职责止于"字符串到语法成分"，`TensorType.Builder(valueType, dimensions).build()` 才把语法成分变成语义对象。这条边界让语法错与语义错天然分离，下面会展开。

### 剥壳后的两段切分示意

以 `tensor<float>(query{}, x[768])` 为例，`specBody` 是 `<float>(query{}, x[768])`。因为开头不是 `(`，Parser 用 `indexOf("(")` 找到左括号的位置，把它前面的一段 `<float>` 当作值类型段，后面的一段 `query{}, x[768]` 当作维度段。若输入是 `tensor(x[3])`，`specBody` 是 `(x[3])`，以 `(` 开头直接走默认 `DOUBLE`，维度段是 `x[3]`。可以看到，尖括号与圆括号承担的是完全不同的切分职责：圆括号把"值类型 + 维度整体"圈进外壳，尖括号把值类型单独圈出来；两者缺一，`substring` 的边界就会错位，后续正则自然匹配不上。

### 解析过程中的中间量

解析过程会短暂持有四样东西：外层剥出的 `specBody` 字符串、值类型段切分后得到的 `valueType`、按逗号切出的维度字符串数组、以及逐个造出的 `TensorType.Dimension` 列表。前三是临时字符串，第四样才是产物——维度列表在方法末尾连同 `valueType` 一起交给 `Builder`。若调用方传了 `dimensionOrder`，还会多一份按写法顺序积累的维度名列表。所有这些中间量都是方法内的局部变量，方法返回后除了维度列表与值类型进入类型对象外，其余都丢弃；这就是为什么 Parser 没有实例状态，也不需要任何缓存。

### 为什么输出停在"语法成分"

让 Parser 停在值类型与维度列表这一层，是为了让同一份语法能被不同语义层复用。`TensorType.Builder` 关心的是排序、名字校验与子类型派生，这些规则可能随张量代数演化而变；Parser 的正则切分则稳定得多。两层分开后，改兼容规则不必动解析器，改类型串语法也不必动兼容判定。代价是调用方要多写一行 `Builder` 调用，换来的是两层各自独立演进的自由度。

## 怎么实现的

### 第一步：入口转发并准备顺序旁路

`fromSpec(String specString)` 一行转发到 `fromSpec(specString, null)`。带 `dimensionOrder` 的重载先 `trim()` 去掉首尾空白，然后进入外壳判断。这一步看似平凡，却是"写法顺序"唯一的保存点：每次成功解析一个维度，若 `dimensionOrder != null` 就把 `dimension.name()` 加进去。排序发生在下游，顺序在这里旁路。

### 第二步：外壳的死前缀后缀检查

`if (!specString.startsWith(START_STRING) || !specString.endsWith(END_STRING)) throw formatException(specString)`。少写 `tensor`、少写末尾 `)`、写成 `Tensor(...)`（大写）都在这一步被拒。这是最便宜的一道闸——一次 startsWith 加一次 endsWith，不碰正则。报错走 `formatException` 的空细节版本，消息只有固定形式说明与两个例子。

### 第三步：切出维度段与值类型段

`specBody = specString.substring(6, length-1)` 剥掉 `tensor` 六个字符与末尾一个字符。接着判断 `specBody.startsWith("(")`：为真则值类型取 `DOUBLE` 默认、维度段是 `substring(1)`；为假则 `indexOf("(")`，负数就报格式错，否则值类型段是开头到左括号、维度段是左括号之后。这里决定了一个语法约束：写了值类型就必须用 `<...>` 且紧贴 `tensor` 之后，否则 `indexOf("(")` 与 `substring` 会把尖括号切进维度段，导致维度匹配失败。

### 第四步：空维度段直接造零维类型

`if (dimensionsSpec.isEmpty()) return new TensorType.Builder(valueType, List.of()).build()`。`tensor()` 与 `tensor<float>()` 都走这条捷径，造出 rank=0 的类型。还记得 f52 讲过零维即标量吗？这里正是那条语义的构造入口——空维度段不进循环，直接给 Builder 一个空列表。

### 第五步：按逗号切分并逐维尝试

`for (String element : dimensionsSpec.split(","))`，每片先 `trim()`。先调 `tryParseIndexedDimension(trimmedElement)`，返回 null 再调 `tryParseMappedDimension`；两者都 null 才 `throw formatException(specString, "Dimension '" + element + "' is on the wrong format")`。注意报错里带的是原始 `element`（未 trim 的切片），所以用户能看到自己写的那一片长什么样。每个成功解析的维度先加进 `dimensions` 列表，再按需加进 `dimensionOrder`。

### 第六步：indexed 维度的两条构造路径

`tryParseIndexedDimension` 里 `matcher.matches()` 成功后取两个 group。长度串为空返回 `Dimension.indexed(dimensionName)`（未定长），非空返回 `Dimension.indexed(dimensionName, Integer.valueOf(dimensionSize))`（定长）。`Dimension.indexed` 是 f52 讲过的静态工厂，分别造 `IndexedUnboundDimension` 与 `IndexedBoundDimension`。Parser 在这里不校验长度范围——那由 `IndexedBoundDimension` 构造器负责（≥1 且 ≤ Integer.MAX_VALUE），所以 `tensor(x[0])` 会在下游构造器抛异常，而不是 Parser。

### 第七步：mapped 维度只要名字

`tryParseMappedDimension` 匹配 `(\w+)\{\}` 后只取 group(1) 调 `Dimension.mapped(dimensionName)`。花括号必须为空——这是 `mappedPattern` 写死的。若用户写 `name{foo}`，正则不匹配，落到第五步的 wrong format 分支。这条设计让 mapped 维度保持"只有名字、没有长度也没有初值"的极简形态。

### 第八步：值类型的枚举比对与异常包装

`parseValueTypeSpec` 先检查 `<` 与 `>` 包裹，再 `Value.fromId(valueTypeSpec.substring(1, length-1))`。`fromId` 是 f52 里的枚举方法，匹配 id 返回 `Value`，否则抛 `IllegalArgumentException`。Parser 用 try/catch 接住，把 `e.getMessage()` 交给 `formatException(fullSpecString, detail)` 再抛一次。这是全 Parser 唯一一处 catch——它存在的意义是把枚举层的错误消息并进解析层的统一格式，让用户既看到"合法取值列表"又看到"完整类型串形式"。

### 第九步：formatException 拼装最终消息

三个重载最终汇聚到核心方法，它 `throw new IllegalArgumentException("A tensor type spec must be on the form tensor[<valuetype>]?(dimensionidentifier[{}|[length]*), but was '" + spec + "'. " + detail + " Examples: tensor(x[3]), tensor<float>(name{}, x[10])")`。细节可选，所以外壳错只有形式说明与例子，值类型错多一句 fromId 的消息，维度错多一句 wrong format。这解释了"为什么报错信息长得不一样"——不是两套错误系统，而是同一个格式串拼上了不同的细节。

### 第十步：交给 Builder 完成语义层

所有维度解析完后 `return new TensorType.Builder(valueType, dimensions).build()`。Builder 构造器接收 valueType 与维度集合，逐个 `dimension()` 加入 LinkedHashMap，`build()` 交给 TensorType 主构造器排序、校验名字、派生子类型。Parser 的产出到此为止——它不知道子类型、不知道兼容规则、也不存任何格子。语法层与语义层的这条接缝，是整页最重要的结构认知。

### 第十一步：为什么括号结构不能省

从第三步、第八步能看出每对括号的职责：`tensor(...)` 的外壳界定整个类型串；`<...>` 界定值类型且必须在维度段之前；`[n]` 或 `[]` 界定 indexed 长度；`{}` 界定 mapped。省掉任何一对，正则或 `indexOf` 就会在错误的位置切分——`tensor(x[3]` 少了右括号，外壳检查直接拒；`tensor<float(x[3])` 少了 `>`，`parseValueTypeSpec` 的包裹检查拒；`tensor(x{3})` 用错括号，mappedPattern 不匹配。括号不只是装饰，它们是切分依据。

### 第十二步：顺序旁路的消费方

`dimensionOrder` 参数在 config-model 的张量解析里会被用到——当类型串的写法顺序影响某个配置生成时，调用方传一个 `List<String>` 进来，解析完按原顺序拿到维度名。类型对象本身已排序，所以这个旁路是唯一能还原"用户到底按什么顺序写的"的地方。大多数场景不需要它，传 null 省一次列表写入。

### 它不解决什么

它不校验维度名合法性（`requireIdentifier` 的事）、不检查定长范围（构造器的事）、不做类型兼容判断（`isAssignableTo` 的事）、不解析表达式里的张量常量（那是 ranking expression 解析器的事）。它只处理"类型串 → 值类型 + 维度列表"这一段。

### 上下游是谁

- **上游**：schema 字段声明、ONNX 模型元数据、查询参数、常量张量文件里的类型串，都汇入 `fromSpec`。
- **消费**：`TensorDataType.getTensorType` 在写入端拿类型做兼容校验，`TensorAddress.Builder` 按 `indexOfDimensionAsInt` 把标签落槽，C++ 侧按同一串装配属性列。

<figure class="wiki-viz" data-viz="vespa-ttparser-error-fork" data-kind="flow-chart" data-title="外壳错、值类型错与维度错三类报错的分叉路径"></figure>

## 一次操作里数据怎么变

看 `tensor<float>(query{}, x[768])` 从字符串到类型对象，每一步字符串怎么被啃掉。

1. **入口**：`fromSpec("tensor<float>(query{}, x[768])")` 转 `fromSpec(spec, null)`，trim 后原串不变。
2. **外壳**：`startsWith("tensor")` 为真、`endsWith(")")` 为真，通过；`specBody = "<float>(query{}, x[768])"`。
3. **分界**：`specBody.startsWith("(")` 为假（开头是 `<`），`indexOf("(")` 返回 7；值类型段是 `<float>`，维度段是 `query{}, x[768])` 去掉左括号后的 `query{}, x[768]`。
4. **值类型**：`parseValueTypeSpec("<float>", ...)` 首尾尖括号齐全，`Value.fromId("float")` 命中 `FLOAT`，无异常。
5. **第一维**：`split(",")` 得 `["query{}", " x[768]"]`。首片 trim 成 `query{}`；indexedPattern 不匹配；mappedPattern 匹配出 name=`query`；造 `Dimension.mapped("query")`，加进 dimensions。
6. **第二维**：次片 trim 成 `x[768]`；indexedPattern 匹配出 name=`x`、size=`768`；走 `Integer.valueOf("768")` 造 `Dimension.indexed("x", 768)`，加进 dimensions。
7. **构造**：`new Builder(FLOAT, dimensions).build()`，构造器排序两维为 `query`、`x`，派生 `mappedSubtype=tensor(query{})`、`indexedSubtype=tensor<float>(x[768])`。
8. **回写**：`toString()` 拼回 `tensor<float>(query{},x[768])`——顺序按排序后输出，与输入写法一致是因为 q 在 x 前。

### 空维度段与默认值的两个旁路

除了主流程，`fromSpec` 还有两条短路径值得单独看。其一是空维度段：`tensor()` 与 `tensor<float>()` 切出空串后直接 `return new Builder(valueType, List.of()).build()`，不进 for 循环，造出 rank=0 的零维类型。其二是默认 `DOUBLE`：`tensor(x[3])` 的 `specBody` 以 `(` 开头，值类型不进 `parseValueTypeSpec`，直接钉成 `DOUBLE`。这两条旁路说明 Parser 并非只能处理"值类型 + 多个维度"的完整形态——省略值类型、省略维度都是合法写法，分别由默认值与空列表兜底。把这三条路径混在一起，就容易误判 `tensor()` 是错误写法。

再看三个反例怎么被拦：`tensor(x[3]` 在第 2 步外壳检查失败；`tensor<float32>(x[3])` 在第 4 步 fromId 抛"must be either double..."，被 catch 后并进 formatException；`tensor(x{3})` 在第 5 步 indexedPattern 与 mappedPattern 都不匹配，抛 wrong format，细节里带原始切片 `x{3}`。三处报错落在解析的不同阶段，这正是"报错信息为什么长得不一样"的实测答案。

<figure class="wiki-viz" data-viz="vespa-ttparser-parse-diff" data-kind="state-diff" data-title="解析成功给出完整类型对象、失败带出错位置与细节的差异对比"></figure>

### 为什么 indexed 尝试在前

先试 indexed 再试 mapped 是固定的：indexedPattern 用方括号、mappedPattern 用花括号，两者互斥，顺序不影响结果。但如果维度名含下划线或数字，`\w+` 都能覆盖。`tryParseIndexedDimension` 返回 null 不代表字符串非法，只代表"不是 indexed 格式"——调用方必须再试 mapped 才能下结论。这个"返回 null 表示不匹配而非错误"的约定，是两个 tryParse 方法协作的基础。

### 为什么 `dimensionOrder` 是可选的

大多数调用方只关心类型对象，不关心写法顺序；`TensorType` 已经按名字排序，顺序对类型身份无影响。只有极少数配置生成场景需要还原原写法，才传一个列表进来。做成可选参数避免每次解析都分配列表——这是热路径上的小优化，来自"类型串会被大量解析"的现实。

## 关键取舍

**正则切分 vs 完整语法分析。** 两个 Pattern 加一次 split 覆盖全部类型串形态，代码短、零依赖、易维护；代价是错误消息只能定位到"哪一片维度"，不能精确到列号，也不支持未来复杂语法。

**外壳死检查 vs 精确报错。** `startsWith`/`endsWith` 是最便宜的拒绝，但 `tensorx(...)` 这种错要等到维度段才暴露；用一次廉价检查换掉复杂的前缀语法分析，在"绝大多数输入合法"的前提下划算。

**语法层/语义层分离。** Parser 只出语法成分，名字校验、排序、子类型派生都在 TensorType 里。代价是同一个字符串的错误要分两处报；收益是两层的错误语义清晰，不会把"括号写错"和"名字非法"混成一条消息。

**默认 DOUBLE vs 强制显式。** 不写值类型时按 DOUBLE，让常见写法更短；代价是 `tensor(x[3])` 与 `tensor<double>(x[3])` 写法不同但类型相同，读者需要知道默认值规则。

**顺序旁路 vs 排序类型。** 类型对象排序保证可比，写法顺序靠 `dimensionOrder` 旁路保留。代价是两个口径并存；收益是既满足类型比较又满足"还原写法"的少数需求。

## 边界与常见误解

- **以为 `tensor(x[3]` 报维度错，其实外壳检查先拒**：少右括号在 `endsWith(")")` 一步就被 formatException 拦，根本没走到维度解析。
- **以为 `tensor(x[abc])` 会抛 NumberFormatException，其实 indexedPattern 的 `\d*` 先挡住**：非数字长度不匹配正则，落到 wrong format 分支。
- **以为 `tensor(x[0])` 在 Parser 被拒，其实长度范围由 `IndexedBoundDimension` 构造器检查**：Parser 只做 `Integer.valueOf(0)`，0 的拒绝发生在下游。
- **以为 `tensor(x{3})` 是 mapped 维度的合法写法，其实 mappedPattern 要求花括号为空**：带内容的花括号不匹配，报 wrong format。
- **以为值类型能写在末尾，其实 Parser 用第一个 `(` 定位分界**：值类型必须紧贴 `tensor` 并用 `<...>` 包裹，写在别处会被切进维度段。
- **以为维度顺序会被保留，其实 `TensorType.Builder.build()` 按名字排序**：只有传 `dimensionOrder` 才能拿到写法顺序。
- **以为 fromId 的错误会原样抛出，其实 Parser catch 后再包一层 formatException**：最终消息同时含合法取值列表与完整形式说明。
- **以为 `formatException` 会返回一个异常对象，其实它内部直接 `throw`**：调用处写 `throw formatException(...)` 是双重语法，但只有内层 throw 生效。
- **以为 `tensor()` 会造一个"空但可写"的类型，其实它走 `Builder(valueType, List.of())` 造零维即标量的不可变类型**。
- **以为 Parser 有实例状态，其实四个静态字段加全静态方法是无状态工具类**：可被多线程并发调用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java` | `fromSpec` | 外壳剥离、分界、逐维解析的主流水线 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java` | `indexedPattern` / `mappedPattern` | 两类维度的正则记号 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java` | `parseValueTypeSpec` / `formatException` | 值类型包裹检查与统一报错拼装 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorType.java` | `Builder` / `Dimension.indexed` / `Dimension.mapped` | 语法成分到语义对象的交接 |

## 参考

- [Vespa 文档：Tensor type spec](https://docs.vespa.ai/en/reference/ranking/tensor.html#tensor-type-spec)：类型串语法与写法示例。
- [Vespa 源码：TensorTypeParser.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java)：解析与报错的权威实现。
- [Vespa 源码：TensorType.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TensorType.java)：Builder 与 Dimension 工厂的实现。

## 与主核 / AI 的关系

TensorTypeParser 把"字符串到类型对象"做成零依赖、错误分层的解析范式，五条启示如下。

1. **简单语法别上重武器。** 两个正则加一次切分就覆盖全部形态，比引入语法分析器轻得多。给 agent 设计输入格式时，先评估语法复杂度，够简单就用最朴素的切分。
2. **错误分层暴露。** 外壳错、值类型错、维度错各在不同阶段被发现，报错带不同细节。给 agent 做校验时，把不同层次的输入错误分开报，用户才知道改哪里。
3. **语法与语义分离。** Parser 只出语法成分，语义校验交给类型构造器。给 agent 设计解析管线时，别让一层同时管形状与含义，否则错误语义会互相污染。
4. **无状态工具可并发共享。** 四个静态字段、全静态方法，天然线程安全。给 agent 设计高频调用的工具函数时，做成无状态可共享，省掉同步开销。
5. **可选旁路保留原始信息。** `dimensionOrder` 只在需要时分配，既保留写法顺序又不污染排序后的类型。给 agent 设计"规范化 + 保留原貌"双重需求时，用可选旁路而非在主对象里塞两套状态。
