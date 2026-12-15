---
project: vespa
feature: tensor-type
title: TensorType：维度、标签与值类型声明
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorType.java
    symbols: [TensorType, Value, DOUBLE, FLOAT, BFLOAT16, INT8, fromId, isEqualOrLargerThan, largestOf, empty, valueType, dimensions, dimensionNames, mappedSubtype, indexedSubtype, indexedUnBoundCount, rank, dimension, indexOfDimension, indexOfDimensionAsInt, sizeOfDimension, isAssignableTo, isConvertibleTo, isRenamableTo, isConvertibleOrAssignableTo, combinedValueType, mathematicallyEquals, dimensionwiseGeneralizationWith, Dimension, Type, indexedBound, indexedUnbound, mapped, name, size, withName, withSize, isIndexed, isMapped, combineWith, requireIdentifier, dimensionNameMatcher, IndexedBoundDimension, IndexedUnboundDimension, MappedDimension, Builder, add, set, indexed, build, getDimension]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java
    symbols: [TensorTypeParser, fromSpec, START_STRING, END_STRING, indexedPattern, mappedPattern, tryParseIndexedDimension, tryParseMappedDimension, parseValueTypeSpec, formatException, dimensionOrder]
  - path: document/src/main/java/com/yahoo/document/TensorDataType.java
    symbols: [TensorDataType, isValueCompatible, getTensorType, createFieldValue, tensorDataTypeCode]
---

# TensorType：维度、标签与值类型声明

## 先讲个场景

应用开发者在 schema 里声明一个张量字段，写下 `tensor<float>(x[3],y[4])`：一个 3×4 的矩阵，格子里的数是 32 位浮点。另一处声明 `tensor<float>(query{}, x[768])`：一个按标签寻址的稀疏维度 `query{}` 加一个定长向量维度 `x[768]`。再有一处只写 `tensor(x[10])`，连值类型都省了，默认按 double 处理。这三行字符串看起来只是写法差异，实际上每一行都在定义一个完整的类型契约：维度叫什么、每个维度是定长还是按需标签寻址、格子是什么数值类型。喂数据时容器侧拿这个契约校验每个格子，查询时 C++ 核拿同一份契约还原张量属性列并决定用哪种索引结构。只要有一端把 `x` 写成 `y`、把 `float` 写成 `double`、把 `x[3]` 写成 `x[4]`，整条链路就会在解析或写入期报错。这页拆的就是这份契约本体——`TensorType`：一个构造后不可变的值对象，把值类型、维度表与两个派生子类型装在一起，供两端反复校验。读懂它，才能明白为什么维度名必须写而长度可以省，为什么写错的标签在解析期就炸，为什么改一个维度长度等于换了张量类型。

## 一句话职责

`TensorType` 是一份不可变的张量类型契约：钉住格子数值类型 `Value`、一组带标签的 `Dimension`（`indexedBound`/`indexedUnbound`/`mapped`），并在构造时派生出 mapped 与 indexed 两个子类型，供类型兼容判断与存储形态选择使用。

## 机制是什么

### 三要素构成一份契约

类注释把 TensorType 定义成"a tensor type with its dimensions"，并明确"This is immutable"。它持三类状态：其一，`valueType` 是格子数值类型，枚举 `Value` 只有 `DOUBLE`、`FLOAT`、`BFLOAT16`、`INT8` 四种；其二，`dimensions` 是排序后的不可变维度列表，每个维度有一个名字与一种标签；其三，构造时算出的 `mappedSubtype`、`indexedSubtype` 与 `indexedUnBoundCount`，是给后续兼容性判定与存储选择用的派生量。三要素缺一不可：没有值类型就不知道格子怎么编码，没有维度名就无法按名定位，没有标签就不知道该按位置还是按标签寻址。

### 维度有三种标签

`Dimension.Type` 枚举列出三种：`indexedBound`（定长，`x[3]`）、`indexedUnbound`（不定长索引，`x[]`）、`mapped`（标签寻址，`name{}`）。三者的共同点是都要有合法标识名——构造时走 `requireIdentifier`，用 `dimensionNameMatcher` 检查；不同点在于 `size()` 只有 bound 维度返回非空 `Optional<Long>`，另两种返回 empty。`isIndexed()` 在前两种为真、`isMapped()` 只在第三种为真。这组判定是后面所有兼容规则的底座：`[]` 和 `[N]` 属于同一族，`{}` 是另一族，两族之间不可互相赋值。

### 类型串是对外的写法

`fromSpec` 是类型字符串到对象的入口，直接委托 `TensorTypeParser.fromSpec`。文档注释给出形式 `tensor(dimension1, dimension2, ...)`，每个维度可以是 `[]`、`[int]` 或 `{}`，例子是 `tensor(x[10],y[20])`（一个矩阵）。`toString()` 是反向操作：默认 `DOUBLE` 时不写值类型，其余写成 `<id>` 前缀，再把各维度用逗号拼起来。这一对互逆方法是类型在 schema、查询、序列化之间往返的通道——类型契约之所以能跨端对齐，靠的就是这两端都用同一套字符串语法。

### 它是值对象而非容器

TensorType 不存任何格子数据，只描述"格子长什么样"。真正的格子在 `IndexedTensor`、`Tensor` 等实现里。把类型与数据分开的收益是：类型对象可以被大量张量、字段、查询项共享，比较时只比结构；而数据可以独立选择稠密数组或稀疏键值结构。f07 讲过 `TensorFieldValue` 如何把类型头和数据一起序列化，那一页的"类型"就是这里的 TensorType——本页补的是它内部到底装了什么。

<figure class="wiki-viz" data-viz="vespa-tensortype-dim-layout" data-kind="struct-layout" data-title="TensorType 的维度表、值类型与两个派生子类型布局"></figure>

## 数据结构长什么样

### TensorType 的字段表

| 字段 | 类型 | 作用 |
|---|---|---|
| `valueType` | `Value` | 格子数值类型，构造时定下，无 setter |
| `dimensions` | `List<Dimension>` | 排序后的不可变维度列表 |
| `dimensionNames` | `Set<String>` | 维度名的不可变集合，由维度表派生 |
| `mappedSubtype` | `TensorType` | 只含 mapped 维度的子类型；没有则为 `empty` |
| `indexedSubtype` | `TensorType` | 只含 indexed 维度的子类型；没有则为 `empty` |
| `indexedUnBoundCount` | `int` | 未定长索引维度个数，供 `hasIndexedUnboundDimensions` 用 |

字段全是 `private final`，没有一处修改器。`empty` 是特权实例：无维度、`DOUBLE`、两个子类型都指向自己。类注释点明"the empty tensor type - which is the same as a double"——零维张量在语义上退化成一个标量 double，这个设定影响后面 `equals` 与 `combinedValueType` 的许多边界行为。

### Value 枚举与宽度次序

`Value` 的四种取值各自带一个字符串 `id`（`double`/`float`/`bfloat16`/`int8`），`toString()` 用小写形式输出。`fromId` 逐个比对 id，找不到就抛异常，错误信息列出全部四种合法值。`largestOf(value1, value2)` 定义了宽度偏序：任一为 `DOUBLE` 取 DOUBLE，任一为 `FLOAT` 取 FLOAT，任一为 `BFLOAT16` 取 BFLOAT16，只有两边都是 INT8 才取 INT8。`isEqualOrLargerThan` 借这条偏序判断"目标类型是否装得下本类型"——这是赋值兼容的第一道闸。注释还特意提醒：新增值类型时必须同步改 `TensorTypeParser.parseValueTypeSpec`、序列化与 `largestOf`，否则三处会失配。

### Dimension 抽象基类与三个子类

`Dimension` 是抽象静态内部类，实现 `Comparable<Dimension>`，自然序按名字排。私有构造器接收名字并立刻 `requireIdentifier` 校验；`name()` 返回名字，`size()`、`type()`、`withName()`、`toString()` 都是抽象方法。三个子类各占一种标签：`IndexedBoundDimension` 多一个 `Long size`，构造器要求 `size >= 1` 且不超过 `Integer.MAX_VALUE`，`toString()` 输出 `name[size]`，`equals` 把 size 也算进去；`IndexedUnboundDimension` 的 `size()` 返回 empty，`toString()` 输出 `name[]`；`MappedDimension` 同样无 size，输出 `name{}`。注意 bound 维度的 equals 比较 size，而基类 equals 只比名字——两个同名不同长度的 bound 维度不相等，这个细节是类型比较的核心。

### 构造时的子类型派生

主构造器接收 `Value` 与维度集合，先把维度拷进 `ArrayList` 排序，再用 `List.copyOf` 固化，同时用 `ImmutableSet.Builder` 收集名字并统计三类维度计数。派生规则分三段：mapped 数为 0 时 `mappedSubtype = empty`、`indexedSubtype = this`（纯索引类型）；索引数为 0 时反过来（纯 mapped 类型）；混合时分别用 stream 过滤出非索引维度与索引维度，各造一个新 TensorType。构造完后 `hasIndexedDimensions()`、`hasMappedDimensions()` 只需判断子类型是否不等于 `empty`，`hasOnlyIndexedBoundDimensions()` 则再加一条"无未定长维度"的约束。

### Builder 的保序与合并

`Builder` 用 `LinkedHashMap<String, Dimension>` 按插入顺序存维度，`valueType` 在构造时固定。`add` 发现同名维度直接抛异常，`set` 则覆盖。`indexed(name,size)`、`indexed(name)`、`mapped(name)` 是三种便捷入口；`dimension(name, type)` 只接受 mapped 与 indexedUnbound，遇到 bound 类型会抛"cannot create a dimension of type indexedBound"——因为定长必须带长度参数。`Builder(TensorType... types)` 是最有用的重载：用 `combinedValueType` 取最宽值类型，再对每个输入类型调 `addDimensionsOf`，后者用 `combineWith` 逐维合并。`build()` 把 map 的值交给主构造器，排序在那里统一完成。

<figure class="wiki-viz" data-viz="vespa-tensortype-tag-matrix" data-kind="matrix-grid" data-title="维度标签组合与存储形态对应矩阵：全 indexed 走稠密格子，带 mapped 走键值"></figure>

## 怎么实现的

### 第一步：名字先过标识符校验

`Dimension` 的构造器调 `requireIdentifier(name)`。静态方法先判 null，再用 `dimensionNameMatcher.matches(name)` 检查。`dimensionNameMatcher` 由 `Ascii7BitMatcher(identStart, identChars)` 构成，`identStart` 是 `charsAndUnderscore()`，`identChars` 是 `charsNumbersAndUnderscore()`——即首字符必须是字母或下划线，后续可带数字。还有一条更宽的 `labelMatcher`（`-_@` 加字符数字）用于格子标签的引号判断，不要与维度名规则混为一谈。名字校验放在维度对象构造的最早时刻，意味着非法名字根本走不到类型对象，更不会被序列化下发。

### 第二步：维度排序并固化成不可变列表

主构造器把传入的 `Collection<Dimension>` 拷成 `ArrayList`，调 `Collections.sort(dimensionList)` 按名字自然序排列，再用 `List.copyOf` 固化。这一步解释了为什么声明顺序在类型内部不保留：张量代数按维度名对齐，排序后两个写法不同的类型才能直接比。反过来，用户写法顺序由 `TensorTypeParser.fromSpec` 的可选参数 `dimensionOrder` 单独记录，供需要"写法顺序"的场景使用——类型对象本身只关心名字集合。

### 第三步：统计三类维度并派生子类型

构造器遍历排序后的维度，`switch (dimension.type())` 对 `indexedUnbound`、`indexedBound`、`mapped` 三类分别计数，存下 `indexedUnBoundCount`。随后按计数分三段派生 `mappedSubtype` 与 `indexedSubtype`：纯索引、纯 mapped、混合各走一条分支，混合时用 stream 的 `filter(d -> !d.isIndexed())` 与 `filter(Dimension::isIndexed)` 拆两半再各自 `new TensorType`。这段派生发生在构造期且只算一次，后续 `hasMappedDimensions()` 之类判断是 O(1) 比较，不需要每次遍历维度表。

### 第四步：定长维度的边界检查

`IndexedBoundDimension` 的私有构造器在 `super(name)` 之后检查 `size < 1` 与 `size > Integer.MAX_VALUE`，分别抛错。前者保证没有零长或负长维度，后者与解析期用 `Integer.valueOf` 读长度相呼应——类型串里的长度是 int 范围。size 存成 `Long`，`size()` 用 `Optional.of(size)` 返回。`toString()` 输出 `name[size]`，与解析器 `indexedPattern` 的 `(\\w+)\\[(\\d*)\\]` 正好对上，构成可往返的语法。

### 第五步：未定长与映射维度只留名字

`IndexedUnboundDimension` 与 `MappedDimension` 都只有名字，`size()` 返回 `Optional.empty()`。二者靠 `type()` 与 `isIndexed()`/`isMapped()` 区分，输出分别是 `name[]` 与 `name{}`。`withName` 各返回自身类型的新实例——这是"改名不改标签"的操作，在张量表达式的维度重命名里会用到。把不定长与映射都做成无长度对象，是让类型串能极简表达稀疏维度：`query{}` 不需要知道有多少个查询词。

### 第六步：维度合并用 combineWith

`Dimension.combineWith(Optional<Dimension> other, boolean allowDifferentSizes)` 定义同名维度相遇时的规则：对方为空返回自己；自己是 mapped 返回自己；对方是 mapped 返回对方；两边都是索引时，任一是 unbound 就取 unbound；两边都是 bound 时，允许不同尺寸则取较小的，否则长度不同直接抛"Unequal dimension sizes"。这套规则既服务 `Builder(TensorType...)` 的多类型合并，也服务 `dimensionwiseGeneralizationWith` 的泛化计算。它体现的语义是：mapped 比 indexed 更一般，unbound 比 bound 更一般，两个 bound 相遇取较小者才安全。

### 第七步：赋值兼容的逐维检查

`isAssignableTo` 与 `isConvertibleTo` 都转进私有的 `isConvertibleOrAssignableTo(generalization, convertible, considerName)`。检查顺序固定：先 `valueType().isEqualOrLargerThan(this.valueType)` 确认目标装得下本值；再比维度数量；再逐维（此时两边都已排序）比 `isIndexed()` 是否一致；`considerName` 为真时比名字；目标维度有 size 时本维度必须有 size；最后按模式分叉——convertible 只要求本 size 不大于目标 size（可零填充），assignable 要求 size 完全相等。`isRenamableTo` 复用同一函数但传 `considerName=false`，于是忽略名字只比结构。

### 第八步：值类型取最宽

`combinedValueType(TensorType... types)` 只收集 `rank() > 0` 的类型的值类型再交给 `Value.largestOf`；空列表由 `largestOf` 返回默认的 `DOUBLE`。这个"跳过零维类型"的细节很关键：零维张量等价于 double，若把它算进去会把所有合并结果抬成 DOUBLE。构造器 `Builder(TensorType...)` 正是用它定 `valueType`，让多个来源张量合并时不丢精度。

### 第九步：逐维泛化

`dimensionwiseGeneralizationWith(other)` 先处理 equals 快捷路径，再要求两者维度数相同、逐维名字相同。同为索引时：两边都有 size 且不等则无泛化（返回 empty Optional）；一边有 size 就取另一边的 unbound 版本；都无 size 取当前维度。同为 mapped 就直接取当前维度。一索引一 mapped 则无泛化。值类型用 `Value.largestOf(valueType, other.valueType)`。结果交给 `Builder` 重建。这个函数支撑"两个张量能不能放进同一表达式"的判定：结果是 unbound 意味着维度长度不固定但仍可运算，结果是 empty 意味着两者根本不能对齐。

### 第十步：字符串往返与等值语义

`toString()` 拼出 `tensor`、可选 `<id>`、括号与逗号分隔的维度串；`fromSpec` 反向解析。`equals` 有特殊规则：两边 rank 都为 0 直接返回 true（零维即 double，不看 valueType），否则比 valueType 与 dimensions 全等。`mathematicallyEquals` 只比维度名序列是否一致，不看标签与值类型——这是"数学上同形"的宽松比较。hashCode 用 `Objects.hash(dimensions, valueType)`。三套比较口径（严格 equals、按名 mathematicallyEquals、按可赋值性 isAssignableTo）服务于不同场景，混淆它们是常见错误来源。

### 第十一步：Builder 的多来源合并

`Builder(TensorType... types)` 的 `addDimensionsOf` 对每个输入维度调 `set(dimension.combineWith(Optional.ofNullable(dimensions.get(dimension.name())), allowDifferentSizes))`。注意这里用 `set` 而不是 `add`，所以同名维度会被合并结果覆盖，不会抛重复异常。`allowDifferentSizes=false` 时两个 bound 维度长度不同就抛，这也是"严格合并"与"宽松合并"两条构造路径的分界。排重、取宽值类型、逐维合并三件事一次完成，是张量表达式推断结果类型的常用手段。

### 第十二步：对外只暴露不可变视图

`dimensions()` 返回的是主构造器里 `List.copyOf` 后的列表，`dimensionNames()` 返回 `ImmutableSet` 构建的集合，调用方拿不到可写引用。`dimension(name)` 通过 `indexOfDimension(name).map(dimensions::get)` 查找；`indexOfDimensionAsInt` 找不到时返回 `Tensor.invalidIndex`（一个哨兵值），`Builder.add(String dimension, ...)` 在 TensorAddress 里正是靠负值判断维度不存在。只读视图加哨兵返回，让类型查询既能安全共享又不必为每次缺失抛异常。

### 第十三步：从类型串到对象的桥接

`TensorType.fromSpec(specString)` 只有一行：`return TensorTypeParser.fromSpec(specString)`。解析器负责语法层——检查 `tensor` 前缀与 `)` 后缀、拆值类型段、按逗号切维度、用正则匹配 indexed 与 mapped；类型构造器负责语义层——校验名字、排序、派生子类型。两层分工让"括号写错"与"维度非法"成为两类不同的错误，具体在 f53 展开。

### 它不解决什么

它不存格子数据，也不决定某个维度的标签值有哪些——那是 `Tensor` 实现与 `TensorAddress` 的事。它不做数值运算，连接、归约、拼接是 `Join`/`Reduce`/`Concat` 的事（后续页展开）。它不解析字符串，语法在 Parser 里。它也不负责跨语言序列化格式，类型头编码在 `TypedBinaryFormat` 里；TensorType 只提供可往返的 `toString`/`fromSpec` 语法基础。

### 上下游是谁

- **上游**：schema 里的张量字段声明、rank 表达式里的类型标注、ONNX 模型输入输出类型，最终都汇成类型串调用 `fromSpec`。
- **构造**：`TensorTypeParser` 出维度列表与值类型，`TensorType` 构造器排序、校验、派生子类型，`Builder` 负责多来源合并。
- **消费**：`TensorDataType.isValueCompatible` 在写字段时比类型，`TensorAddress.Builder` 按 `indexOfDimensionAsInt` 把标签落到正确维度，C++ 侧按同一类型串装配张量属性列。

<figure class="wiki-viz" data-viz="vespa-tensortype-spec-fork" data-kind="flow-chart" data-title="类型串解析失败时的拒绝分叉：前缀后缀、值类型括号与维度格式三道闸"></figure>

## 一次操作里数据怎么变

看 `tensor<float>(query{}, x[768])` 从字符串到一次写入校验，类型信息怎么走全程。

1. **解析外壳**：`TensorTypeParser.fromSpec` 先 trim，检查以 `tensor` 开头、以 `)` 结尾；`specBody` 是 `<float>(query{}, x[768])`，不以 `(` 开头，于是找第一个 `(`，把 `<float>` 交给 `parseValueTypeSpec`。
2. **取值类型**：`Value.fromId("float")` 命中 `FLOAT`；若敲成 `fload`，枚举比对失败抛异常，信息列出四种合法值。
3. **拆维度**：`dimensionsSpec` 的 `query{}` 被 `tryParseMappedDimension` 的 `mappedPattern` 命中，造 `Dimension.mapped("query")`；`x[768]` 被 `tryParseIndexedDimension` 命中，造 `Dimension.indexed("x", 768)`；若两者都没命中，抛"Dimension ... wrong format"。
4. **构造类型**：`new TensorType.Builder(FLOAT, dimensions).build()` 进主构造器，维度排序为 `query`、`x`，统计出 mapped 数 1、bound 数 1，派生出 `mappedSubtype = tensor(query{})`、`indexedSubtype = tensor<float>(x[768])`，`indexedUnBoundCount = 0`。
5. **写入端校验**：喂数据时 `TensorDataType.isValueCompatible` 比较字段声明类型与值的类型；值里带的 TensorType 若写成 `tensor<double>(query{}, x[768])`，`valueType` 不匹配直接拒；写成 `tensor<float>(query{}, x[767])`，`isAssignableTo` 逐维比 size 时发现 767≠768 也拒。
6. **查询端还原**：C++ 侧按同一类型串建属性列，`hasMappedDimensions()` 为真使其走键值式子空间存储，`hasIndexedDimensions()` 为真让每个 mapped 键下挂一条定长向量；`sizeOfDimension("x")` 返回 768 供距离计算确认长度。
7. **表达式合并**：若查询张量是 `tensor<float>(q{}, x[768])`，与文档类型的 `Join` 结果类型可用 `dimensionwiseGeneralizationWith` 推断——维度名 `q` 与 `query` 不同，无泛化，表达式在类型检查阶段就被挡下，不会等到运行期才发现对不齐。

整条链里类型串只被解析一次（构造期），后续全是不可变对象之间的比较。写错维度长度在 `isConvertibleOrAssignableTo` 的 size 分支被拦，写错值类型在 `isEqualOrLargerThan` 被拦，写错维度名在 `considerName` 分支或 `dimensionwiseGeneralizationWith` 被拦——三道闸分别对应三类最常见的手写错误。

### 为什么子类型在构造期就算好

`mappedSubtype` 与 `indexedSubtype` 是构造期的派生量，不是每次查询时过滤维度表。这么做的直接收益是 `TensorAddress.fullAddressOf` 与 `mappedPartialAddress` 能 O(1) 拿到"只含映射维度"的类型去做部分地址拼接——它们是热路径上每格都要调用的操作。代价是构造稍贵、多持有两个对象引用，但 TensorType 构造次数远少于格子访问次数，这笔交易划算。

### 为什么零维类型等于标量

`empty` 的注释写得很明确，且 `equals` 对两个 rank=0 的类型直接返回 true（连 valueType 都不看）。这让 `tensor()` 与 `tensor<double>()` 在比较时等价，也让 `combinedValueType` 能放心跳过 rank=0 的类型而不影响结果宽度。把标量看成零维张量，是张量代数统一处理"一个数与一个向量"的前提。

## 关键取舍

**不可变 vs 可增量构建。** TensorType 全部字段 final、无 setter，换来线程安全与比较缓存友好；代价是任何改动都要新建对象。把可变性集中到 `Builder`，让构建期灵活、发布后固定。

**排序存储 vs 保序需求。** 维度表按名字排序，让两个写法不同的类型可直接逐位比较；代价是用户写法顺序丢失，只能靠 Parser 的可选 `dimensionOrder` 旁带。

**严格 equals vs 宽松兼容。** `equals` 要求值类型与维度（含长度）全等，`mathematicallyEquals` 只看名字，`isAssignableTo` 允许目标更宽、长度相等。三套口径并存，避免把"能不能运算"与"是不是同一个类型"混为一谈。

**构造期派生 vs 按需计算。** 两个子类型与未定长计数在构造时算好，热路径只做引用比较；代价是构造多一次 stream 过滤与小对象分配。

**名校验严格 vs 标签宽松。** 维度名只允许字母数字下划线，格子标签用更宽的 `labelMatcher` 且必要时加引号。把两者分开，既保证类型串语法简单，又允许标签含 `-`、`@` 等字符。

## 边界与常见误解

- **以为维度顺序会被保留，其实构造器 `Collections.sort` 按名字重排**：需要写法顺序时用 `TensorTypeParser.fromSpec(spec, dimensionOrder)` 的可选参数。
- **以为 `x[3]` 与 `x[4]` 只差一点，其实 `IndexedBoundDimension.equals` 把 size 算进去**：两个同名不同长度的维度不相等，`isAssignableTo` 也会因 size 不等而拒绝。
- **以为 `tensor(x[])` 与 `tensor(x{})` 可互换，其实一个 `isIndexed()` 一个 `isMapped()`**：`isConvertibleOrAssignableTo` 在这一位直接返回 false，连名字都不用比。
- **以为 `builder.dimension(name, Type.indexedBound)` 能建定长维度，其实 `dimension(name, type)` 只接受 mapped 与 indexedUnbound**：定长必须走 `indexed(name, size)`。
- **以为同名维度在 `Builder(TensorType...)` 里会抛重复异常，其实 `addDimensionsOf` 用 `set` 覆盖**：只有单个 `add`/`indexed`/`mapped` 才在重复时抛错。
- **以为 `isConvertibleTo` 允许任意放大长度，其实只在本 size 不大于目标 size 时成立**：零填充能补短不能截长，超长直接 false。
- **以为 `mathematicallyEquals` 是完整相等判断，其实它只比维度名序列**：值类型不同、标签不同都可能返回 true，严格判断要用 `equals`。
- **以为 `empty` 只是空类型，其实 rank=0 时 `equals` 忽略 valueType 直接返回 true**：零维即标量的设定贯穿比较与合并逻辑。
- **以为格子标签与维度名用同一套校验，其实标签用更宽的 `labelMatcher` 且必要时加引号**：维度名只允许标识符，标签可以含 `-`、`@`、`$`。
- **以为 `indexOfDimensionAsInt` 找不到会抛异常，其实返回 `Tensor.invalidIndex` 哨兵**：调用方（如 TensorAddress.Builder）靠负值判断维度不存在。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/TensorType.java` | `TensorType` / `Dimension` / `Builder` | 不可变类型、三种维度与多来源合并 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorType.java` | `isConvertibleOrAssignableTo` / `dimensionwiseGeneralizationWith` | 赋值兼容与逐维泛化 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java` | `fromSpec` / `indexedPattern` / `mappedPattern` | 类型串到对象的语法层 |
| `document/src/main/java/com/yahoo/document/TensorDataType.java` | `isValueCompatible` / `getTensorType` | 写入端的类型校验 |

## 参考

- [Vespa 文档：Tensor type spec](https://docs.vespa.ai/en/reference/ranking/tensor.html#tensor-type-spec)：类型串语法与三种维度标签的官方说明。
- [Vespa 源码：TensorType.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TensorType.java)：不可变类型、子类型派生与兼容规则的权威实现。
- [Vespa 源码：TensorTypeParser.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TensorTypeParser.java)：类型串解析与格式错误的实现。

## 与主核 / AI 的关系

TensorType 把"先声明类型、再按类型校验数据"做成了完整的不可变值对象范式，五条启示如下。

1. **类型与数据分离。** TensorType 只描述形状与数值宽度，格子在独立实现里。给 agent 设计数据模型时，把 schema 与数据容器拆开，schema 可共享可比较，数据可独立选择存储形态。
2. **构建期可变、发布后不可变。** `Builder` 负责合并与排重，构造后全部 final。给 agent 设计配置对象时，把变更集中到构建器，发布出去的实例只读，让并发读取零成本。
3. **多套比较口径并存。** 严格 equals、按名 mathematicallyEquals、按可赋值性 isAssignableTo 各管一事。给 agent 做类型系统时，别用一套 equals 兼顾"是否相同"与"是否兼容"，否则边界条件会互相污染。
4. **派生量前移。** 子类型与计数在构造期算好，热路径只做引用比较。给 agent 设计高频查询结构时，把能前移的派生计算放到构造期，用空间换确定性的低延迟。
5. **错误分层暴露。** 语法错（括号、标签）在 Parser，语义错（名字、长度）在构造器与兼容判定。给 agent 做输入校验时，把不同层次的错误分开报，用户才知道该改字符串还是改声明。
