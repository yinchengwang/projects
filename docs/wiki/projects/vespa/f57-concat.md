---
project: vespa
feature: concat
title: Concat：沿指定维度拼接张量
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/Concat.java
    symbols: [Concat, DimType, common, separate, concat, argumentA, argumentB, dimension, evaluate, oldEvaluate, ensureIndexedDimension, concatSize, concatenateTo, combineAddresses, mapIndexes, mapContent, CellVector, CellVectorMap, CellVectorMapMap, SplitHow, ConcatPlan, aOnly, bOnly, bothAandB, Helper, concatDimensionSize, combine, merge, decompose, unitTensor, multiply, hasMappedDimensions, resultType]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java
    symbols: [concat, firstIsBoundSecond, firstIsSmaller, largestOf]
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java
    symbols: [IndexedTensor, subspaceIterator, dimensionSizes, cellIterator, getAsDouble]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorType.java
    symbols: [indexed, dimension, hasMappedDimensions, dimensions, indexOfDimension]
---

# Concat：沿指定维度拼接张量

## 先讲个场景

你在排序表达式里想把两段特征接成一条更长的向量：前半段是 `tensor<float>(x[2]):[1,2]`，后半段是 `tensor<float>(x[3]):[10,20,30]`，写 `concat(a, b, x)` 得到 `tensor<float>(x[5]):[1,2,10,20,30]`——目标维度 x 变成两段长度之和，其余维度保持原样。换个写法：两个矩阵 `tensor<float>(x[2],y[2])` 与 `tensor<float>(x[2],y[2])`，`concat(a, b, y)` 沿 y 拼成 `x[2],y[4]`——每个 x 行里，a 的两个值与 b 的两个值首尾相接。但如果你写成 `concat(a, b, y)` 而两边的 x 长度一个是 2、一个是 3，这条拼接会被拒绝或按最小尺寸处理，绝不会"对齐一半拼一半"。这就是 Concat 的契约：**只有目标维度允许长度不同并相加，所有非目标维度必须一致**。目标维度不存在时还能补一格新轴，但 mapped 维度一律不许作目标——这条限制比 Join 严格得多。这一页讲它怎么把两段格子排进新维度、怎么处理"维度缺失"与"维度不匹配"两类分叉、以及它和 Join 在结果形状上的根本区别——拼接是把两边排在一起，连接是把两边配对展开，两个算子不能互换。排序表达式里想把两段特征接成一条更长向量时，用的正是这个算子，值得把两条求值路径和偏移规则拆开讲透。

## 一句话职责

`Concat` 按指定维度把两个张量首尾相接：目标维度变成长度之和，其余维度必须一致，目标维度必须是 indexed 或缺失。

## 机制是什么

### 三个字段定语义

`Concat<NAMETYPE>` 继承 `PrimitiveTensorFunction<NAMETYPE>`，只有三个字段：`argumentA`、`argumentB` 两个参数张量函数，加一个 `String dimension` 指定沿哪一维拼接。构造器对三者做 `Objects.requireNonNull`。`toString` 输出 `concat(a, b, <dimension>)`，其中维度名经 `context.resolveBinding(dimension)` 解析——维度名可以来自表达式里的变量绑定，不一定是字面量。

### 结果类型由 TypeResolver.concat 推

`type(context)` 调 `TypeResolver.concat(argA.type, argB.type, resolveBinding(dimension))`。后者先定值类型：两边 rank 都大于 0 且值类型相同就继承，不同就取 `largestOf` 并至少抬到 float；只有一边是张量就取那一边。维度用一张 `Map<String, Dimension>` 汇总：目标维度单独记为 `first`/`second`，其他维度按名字合并——同名不等时按 `firstIsBoundSecond`（bound 优先）、`firstIsSmaller`（取较短的 bound）、否则抛「Unequal dimension」。最后校验目标维度不能是 mapped（否则抛「Bad concat dimension」），再定目标维度：任一 unbound 则取 unbound，两个都 bound 则长度为两者之和。所以 `concat` 的结果类型在编译期就能算出，且目标维度的"相加"规则就写在类型推导里。

### 两条求值路径

`evaluate(context)` 求两个参数张量后分两条路：两边都是 `IndexedTensor` 走 `oldEvaluate`（稠密的直接路径）；否则走 `Helper`（新路径，用 ConcatPlan 处理含 mapped 维度或稀疏的情况）。两条路径并存是演进痕迹——旧路径只覆盖全稠密，新路径用一套"拆分—归并"框架覆盖更一般的形状。它们共享同一个 `TypeResolver.concat` 结果类型，所以对外语义一致，只是内部算法不同。

### 稠密路径的 ensureIndexedDimension

`oldEvaluate` 先对两边调 `ensureIndexedDimension`：维度存在且是 indexed 就直接返回；存在但是 mapped 抛「requires that dimension to be indexed or absent」；维度不存在时，若张量含任何 mapped 维度也抛「requires an indexed tensor」，否则造一个 `tensor<float>(dimension:1)` 的 unitTensor（只有一格、值 1），用 `tensor.multiply(unitTensor)` 把张量扩出这个新维度。这条规则解释了标题里的"指定维度"：它不必原先存在，缺失就补一个长度为 1 的轴——这是拼接标量或纯向量时的便利通道，但 mapped 张量不走这条路。

### concatSize 定新形状

`concatSize(concatType, a, b, dimension)` 为结果每个维度定尺寸：目标维度取 `aSize + bSize`；非目标维度若两边都有且长度不等取 `min`，否则取 `max`（一边没有就取另一边）。注意这里与 `TypeResolver.concat` 的"不等就抛"不同——类型层拒绝的是同名 bound 不等且无法调和的情形，尺寸层用 min 作为稠密结果的兜底。builder 用这份尺寸分配连续数组，结果格数是各维尺寸之积。

### 两次 concatenateTo 与偏移

`oldEvaluate` 调两次 `concatenateTo`，两次的第一个参数与第二个参数互换、offset 也不同：第一次 `concatenateTo(aIndexed, bIndexed, aDimensionLength, ...)`，第二次 `concatenateTo(bIndexed, aIndexed, 0, ...)`。读懂内部很关键：**写入的值来自第二个参数的格子**（`builder.cell(combinedAddress, bCell.getValue())`），而目标维度的偏移由 `combineAddresses` 加到第二个参数标签上。所以第一次写 b 的值、落在 `[aLen, aLen+bLen)`；第二次写 a 的值、落在 `[0, aLen)`。外层 `subspaceIterator(otherADimensions)` 按非目标维度分行，`mapContent` 对非目标维度做冲突检测：结果位已写过不同值就返回 null 跳过。两次调用值源与偏移对调，段间不交错、不重叠。

### 稀疏路径的拆分与归并

`Helper` 路径先 `new ConcatPlan(a.type, b.type, dimension)`，把结果每个维度标成 `common`（两边都有）、`separate`（只有一边有）、`concat`（目标维度），并生成 `CombineHow`（both/left/right/concat）列表。`decompose` 把每个张量的格子按这三类的标签拆进 `CellVectorMapMap`：外层 key 是 common 地址，内层 key 是 separate 地址，值是一个 `CellVector`（按目标维度下标索引的稠密小数组）。`merge` 遍历 a 与 b 的 common 地址交集，对每对 separate 组合，先把 a 的每个格子写到 `combine(..., i)`，再把 b 的每个格子写到 `combine(..., i + aConcatSize)`——偏移逻辑与稠密路径的 `offset` 完全同构，只是搬到了"按 common 对齐、按 concat 下标排"的稀疏容器上。

### concatDimensionSize 的一致性闸

`Helper.concatDimensionSize` 收集所有 CellVector 的长度，若出现多个不同的长度就抛「inconsistent size of concat dimension」——这是稀疏路径的对齐校验：同一个目标维度在各子空间里必须一样长，否则没法确定 b 该偏移多少。空集合返回 1。这道闸对应稠密路径里"目标维度长度由 dimensionSizes 统一给出"的隐含前提。

<figure class="wiki-viz" data-viz="vespa-concat-segment-layout" data-kind="array-segments" data-title="拼接后张量按维度分段的布局图"></figure>

## 数据结构长什么样

### 输入与输出的三方对照

| 对象 | 内容 | 谁提供 |
|---|---|---|
| `argumentA` / `argumentB` | 两个 `TensorFunction`，求值得 `Tensor` | 表达式树 |
| `dimension` | 目标维度名，必需 | 表达式里的字面量或绑定 |
| `conatType` / `concatSize` | 结果类型与每维实际尺寸 | `TypeResolver.concat` / `concatSize` |

`evaluate` 先求两个参数的具体张量，再进两条路径之一。结果类型由 `TypeResolver.concat` 唯一决定，稠密路径再用 `concatSize` 定实际尺寸、稀疏路径用 `concatDimensionSize` 验证各段一致。类型与尺寸分开算，和 Join 的做法一致。

### ConcatPlan 的维度分类

`ConcatPlan` 构造时按字母序合并 a、b 的维度名：同名调 `bothAandB`（两边都记 common，CombineHow 记 both），只在 a 调 `aOnly`（separate + left），只在 b 调 `bOnly`（separate + right），目标维度无论哪边有都记 concat。若合并后 `combineHow` 长度小于结果 rank，说明目标维度在两边都缺失，就在 `resultType.indexOfDimension(concatDimension)` 处补一个 concat。这份 plan 是稀疏路径的"装配说明书"：`combine` 按 `CombineHow` 顺序从 common/left/right/concat 四个来源各取一个标签，拼出结果地址。

### CellVector 与两级 Map

`CellVector` 是一个 `ArrayList<Double>`，`setValue(ccDimIndex, value)` 用补零的方式扩容到目标下标再写——它把"目标维度上的一段格子"压紧成一个小数组。`CellVectorMap` 是 `Map<TensorAddress, CellVector>`（key 是 separate 地址），`CellVectorMapMap` 是 `Map<TensorAddress, CellVectorMap>`（key 是 common 地址）。两级 map 对应两类对齐：common 维度必须完全相等才归并，separate 维度做笛卡尔组合，concat 维度用数组下标排。这是稀疏路径里"按新维度分段"的物理形态：段不在于连续内存，而在于 CellVector 的下标。

### 稠密路径的尺寸表

`concatSize` 返回一个 `DimensionSizes`：目标维度 `aSize+bSize`，非目标维度两边都有且不等取 min、否则取 max。`Tensor.Builder.of(concatType, concatSize)` 据此分配 `double[]`。`concatenateTo` 用 `aIndexed.subspaceIterator(otherADimensions)` 遍历非目标维度组合——这里 `otherADimensions` 是 a 除目标维度外的维度名集合，它让每个"行"独立处理，行内再逐格搬移。两段在数组里首尾相接，a 占 `[0,aLen)`、b 占 `[aLen,aLen+bLen)`。

### combineAddresses 的偏移写入

`combineAddresses(a, aToIndexes, b, bToIndexes, concatType, concatOffset, dimension)` 造一个长度等于结果 rank 的 `long[]`，初值全填 `Tensor.invalidIndex`。`concatDimensionIndex = concatType.indexOfDimension(dimension).get()`。`mapContent` 对目标维度写 `from.numericLabel(i) + concatOffset`，对其他维度写原值并检查冲突。注释点明一个细节：第一次调用会在目标维度留下"无意义的值"，第二次调用覆盖成正确值——所以 `offset` 是分段落点的关键，不是可有可无的加法。

### mapped 维度的拒绝面

`ensureIndexedDimension` 与 `TypeResolver.concat` 两处都拒绝目标维度是 mapped：前者在稠密路径对具体张量拒绝，后者在类型层对声明拒绝。这解释了为什么"concat 比 join 的对齐要求更严"——Join 允许 mapped 与 indexed 同名相遇并取 mapped，Concat 完全不允许 mapped 作目标维度。非目标维度上若有 mapped 维度，稠密路径走 `subspaceIterator` 按地址遍历，稀疏路径走 common/separate 分类，两者都不要求连续内存，但都要求 common 维度的标签严格一致。

<figure class="wiki-viz" data-viz="vespa-concat-align-reject-fork" data-kind="flow-chart" data-title="非目标维度不一致时的拒绝分叉图"></figure>

## 怎么实现的

### 第一步：编译期算结果类型

`Concat.type(context)` 把两个参数类型与解析后的维度名交给 `TypeResolver.concat`。目标维度不能是 mapped（抛「Bad concat dimension」），两个 bound 长度相加、unbound 优先。非目标维度按名字合并，bound≠bound 时取较短、bound 与 unbound 取 unbound、其余抛「Unequal dimension」。这一步让表达式编译期就知道结果形状，不必等到运行期。

### 第二步：运行期选稠密或稀疏路径

`evaluate` 求两个参数张量后判 `a instanceof IndexedTensor && b instanceof IndexedTensor`：都是稠密就走 `oldEvaluate`，否则走 `Helper`（内部再判是否稀疏容器）。分派的依据是"两边能否直接用连续数组搬运"——都能就走直接路径，否则走按地址拆装的通用路径。两条路径共享结果类型，所以调用方看不出差别。

### 第三步：ensureIndexedDimension 补轴或拒绝

稠密路径对每个张量调 `ensureIndexedDimension(dimension, tensor, concatType.valueType())`。维度存在且 indexed 就放行；存在但 mapped 抛；不存在时若 `tensor.type().hasMappedDimensions()` 为真抛「requires an indexed tensor」，否则造 `tensor<float>(dimension:1)` 的 `unitTensor`，`tensor.multiply(unitTensor)` 把原张量广播出新轴。这条通道让"拼一个标量与一个向量"成为可能，但代价是 introduced 维度只有一格。

### 第四步：concatSize 定稠密尺寸

`concatSize` 遍历结果类型的每个维度：目标维度取两边尺寸之和；非目标维度若两边都有且不等取 min，否则取 max（一边缺失取另一边）。`Tensor.Builder.of(concatType, concatSize)` 据此分配数组。注意维度顺序以结果类型为准——`TypeResolver.concat` 用 HashMap 汇总维度，顺序不定，但 `combineAddresses` 靠 `mapIndexes` 按名字把两边标签搬到正确下标，顺序无关。

### 第五步：第二次 concatenateTo 写 b 段（带 a 长度偏移）

`oldEvaluate` 先取 `aDimensionLength = aIndexed.type().indexOfDimension(dimension).map(...).orElseThrow(...)`。第一次调用 `concatenateTo(aIndexed, bIndexed, aDimensionLength, ...)`：写入的值来自**第二个参数 bIndexed** 的格子，外层用第一个参数 a 的非目标维度做 `subspaceIterator` 分行，`combineAddresses` 把 b 的目标维度标签加上 `aDimensionLength` 偏移。于是 b 的格子落到后半段 `[aLen, aLen+bLen)`。第一次调用虽然传了 a 作第一个参数，但 a 只提供遍历的"行骨架"，实际写进 builder 的是 b 的值——这是读这段代码最容易看反的地方。

### 第六步：第一次 concatenateTo 写 a 段（零偏移）

第二次调用 `concatenateTo(bIndexed, aIndexed, 0, ...)`：参数对调，这次写入的值来自 aIndexed，偏移为 0，a 的格子落到前半段 `[0, aLen)`。外层用 b 的非目标维度分行。`combineAddresses` 先把目标维度填成 `numericLabel + concatOffset`，非目标维度由 `mapContent` 检查冲突——已写过不同值就返回 null 跳过。两次调用合起来：a 段在 `[0,aLen)`、b 段在 `[aLen,aLen+bLen)`，段间不交错、不重叠。核对源码时要盯住"第二个参数提供值"这一点，否则会把两次调用的值源与偏移完全理解反。

### 第七步：mapContent 的冲突检测

`combineAddresses` 先填 `Tensor.invalidIndex` 哨兵，再依次 `mapContent(a, ...)` 与 `mapContent(b, ...)`。后者遇到目标维度会写 `numericLabel + concatOffset`；遇到非目标维度发现目标位已有不同值就返回 false，`combineAddresses` 返回 null，调用方 `if (combinedAddress == null) continue` 跳过。这保证只有 common 维度标签一致的格子才归并，不一致就不写——不做部分拼接。

### 第八步：稀疏路径的 ConcatPlan

`Helper` 构造 `ConcatPlan`，按字母序把结果维度分成 common/separate/concat 三类，并生成 `CombineHow` 列表。这个 plan 同时服务 decompose（决定每个维度标签进 common 地址、separate 地址还是目标下标）与 combine（决定结果地址的每个位置从哪个来源取标签）。`combineHow` 里 concat 的位置由 `resultType.indexOfDimension(concatDimension)` 确定，缺失时补在末尾。

### 第九步：decompose 拆格子

`decompose(input, splitInfo)` 遍历每个格子，按 `handleDims` 的 DimType 把地址标签分到 `commonLabels`、`separateLabels` 与 `ccDimIndex`（目标维度下标）。`commonAddr` 与 `separateAddr` 用 `TensorAddressAny.ofUnsafe` 包装，`result.lookupCreate(commonAddr).lookupCreate(separateAddr).setValue(ccDimIndex, cell.getValue())` 把值写进 CellVector 的目标下标。这一步把"二维地址 + 一维值"拆成"common 键 → separate 键 → 目标维度上的小数组"。

### 第十步：merge 归并与偏移

`merge(a, b)` 遍历 a 的 common 地址，只在 b 也有同一 common 地址时才归并。对每对 `(leftOnly, rightCells)` × `(rightOnly, rightCells)`，先把 a 的 CellVector 每个值写到 `combine(common, leftOnly, rightOnly, i)`（i 从 0 起），再把 b 的每个值写到 `combine(..., i + aConcatSize)`——偏移由 a 的目标维度长度决定，与稠密路径的 `aDimensionLength` 同源。`combine` 按 `CombineHow` 从 common/left/right 取标签、把 concat 位的标签设为 `LabelCache.GLOBAL.getOrCreateLabel(concatDimIdx)`，最后 `TensorAddressAny.ofUnsafe(labels)` 包装结果地址。

### 第十一步：concatDimensionSize 的一致性

`Helper.concatDimensionSize(data)` 收集所有 CellVector 的长度：空集返回 1，只有一种长度就返回它，多种长度抛「inconsistent size of concat dimension」。这道校验确保 a 的各子空间目标维度一样长，`merge` 才能用一个统一的 `aConcatSize` 给 b 加偏移——否则不同子空间该偏移多少就无从谈起。

### 第十二步：结果的物化

两条路径最终都调 `builder.cell(地址, 值)` 累积结果，再 `builder.build()` 返回 `Tensor`。稠密路径用 `Tensor.Builder.of(concatType, concatSize)` 预分配数组，稀疏路径用 `Tensor.Builder.of(plan.resultType)` 按地址写 map。结果类型全 indexed 时产出 `IndexedTensor`，含 mapped 维度时产出 `MixedTensor`。Concat 本身不决定存储，只负责把每格搬到目标维度的正确位置。

### 它不解决什么

Concat 不决定 combinator（它没有 combinator，值原样搬运）、不处理目标维度是 mapped 的张量（两处都拒绝）、不补齐 common 维度不一致的格子（不一致就跳过，不做部分拼接）、不做归约或连接（那是 Reduce / Join 的事）。它只做一件事：沿目标维度把两个张量首尾接起来。

### 上下游是谁

- **上游**：表达式树的两个参数、`TypeResolver.concat` 的结果类型推导、`ensureIndexedDimension` 的补轴。
- **消费**：`Reduce` 常接在 Concat 后把拼接后的维度归约成标量分；`IndexedTensor` 的子空间迭代器支撑按非目标维度分段遍历；builder 物化出结果张量供后续算子继续处理。

<figure class="wiki-viz" data-viz="vespa-concat-vs-join-diff" data-kind="state-diff" data-title="拼接与连接后结果形状的差异对比"></figure>

## 一次操作里数据怎么变

看 `concat(tensor(x[2]):[1,2], tensor(x[3]):[10,20,30], x)` 从类型推导到五格结果的流动。

1. **算类型**：`TypeResolver.concat` 见目标维度 x 两边都是 bound，结果 `tensor<float>(x[5])`，值类型 FLOAT。
2. **判路径**：两边都是 `IndexedTensor` → `oldEvaluate`。
3. **ensureIndexedDimension**：x 存在且 indexed，两边原样返回。
4. **定尺寸**：`concatSize` 给 x = 2+3 = 5，builder 分配 `double[5]`。
5. **算映射**：`aToIndexes` 与 `bToIndexes` 都把 x 映到结果下标 0；`aDimensionLength=2`。
6. **搬 b 段**：`concatenateTo(a, b, aDimensionLength=2, ...)` 写入的是 b 的值（第二个参数），目标维度标签加偏移 2，b 的 x=0、1、2 落到结果下标 2、3、4，值 10、20、30。
7. **搬 a 段**：`concatenateTo(b, a, 0, ...)` 写入的是 a 的值，偏移 0，a 的 x=0、1 落到结果下标 0、1，值 1、2。两次调用第一个参数只提供非目标维度的行骨架，第二个参数才提供值——这是最需要盯住的实现细节。
8. **物化**：`builder.build()` 返回结果张量。若两个张量的 x 长度相同而维度名写成不同名（x 与 y），结果会变成 `tensor(x[2],y[2])` 四格——拼接退化成笛卡尔展开，这是写错维度名最隐蔽的代价。

若把维度换成 `concat(tensor(x[2],y[2]), tensor(x[2],y[2]), y)`，结果 `tensor(x[2],y[4])`：每个 x 行里 a 的两个值与 b 的两个值首尾相接，段间不交错——这正是 `subspaceIterator(otherADimensions)` 按 x 分行搬运的直接后果。

### 为什么段间不交错

`concatenateTo` 的外层按非目标维度做 `subspaceIterator`，每个子空间（行）独立处理：先写 a 这一行的目标维度格子，再写 b 这一行。外层行不交叉，内层段相邻，所以结果数组里同一行的两段紧挨着。`Helper` 路径用 `common` 地址做归并键，也保证只有 common 标签相同的行才拼在一起——两行的 common 标签不同就各自成段，不会串到一起。

### 为什么非目标维度必须一致

`mapContent` 在非目标维度上做冲突检测：结果位已有不同值就返回 null，那对格子被跳过。若两边非目标维度标签集合不同，`Helper` 路径的 `merge` 只遍历 common 地址交集——不一致的部分根本不进结果。这与稠密路径的 `concatSize` 用 min 兜底不同：稀疏路径直接丢弃不匹配的行。所以"非目标维度必须一致"不是一句口号，而是两种实现共同的约束，只是拒绝方式不同（跳过 vs 截断）。

## 关键取舍

**两条求值路径 vs 一条通用算法。** 全稠密走 `oldEvaluate` 直接数组搬运，最快；含稀疏走 `Helper` 的拆分—归并，通用但多两级 map。代价是两条路径的偏移逻辑要各自维护一致，读代码时要同时核对两处。

**目标维度相加 vs 非目标维度取 min。** 目标维度是唯一允许长度变化并相加的轴，其余维度必须一致或按 min 截断。收益是语义清晰；代价是非目标维度写错长度不会报错，只会静默丢数据。

**缺轴补 unitTensor vs 拒绝。** 目标维度不存在时用 `multiply(unitTensor)` 补一格新轴，让标量/向量拼接成为可能；代价是这条路径只适用无 mapped 维度的稠密张量。

**mapped 维度全面拒绝 vs Join 的兼容合并。** Concat 不允许 mapped 作目标维度，非目标维度的 mapped 也要按地址分类处理；Join 则允许 mapped 与 indexed 相遇取 mapped。收益是拼接结果形状确定；代价是适用面比 Join 窄。

**common 交集归并 vs 全量展开。** `Helper.merge` 只处理两边都有的 common 地址，按 separate 做笛卡尔组合；收益是避免无效配对，代价是 common 不一致的行被静默丢弃。

## 边界与常见误解

- **以为 concat 沿所有维度拼接，其实只沿指定维度**：目标维度相加，其余维度必须一致或截断。
- **以为目标维度可以是 mapped，其实两处都拒绝**：`ensureIndexedDimension` 与 `TypeResolver.concat` 都抛异常。
- **以为维度不存在会报错，其实会补一格 unitTensor**：前提是无 mapped 维度的稠密张量。
- **以为拼接和连接结果一样，其实拼接是排在一起、连接是配对展开**：`tensor(x[2])` 与 `tensor(x[3])` 拼接得 x[5]，连接同名 x 得 x[2]（按 min）。
- **以为非目标维度长度不等会报错，其实稠密路径取 min、稀疏路径只归并 common 交集**：两种拒绝方式都静默改变结果。
- **以为两次 `concatenateTo` 靠相同 offset 分段、第一个参数是值源，其实两次 offset 不同（第一次带 a 长度、第二次为 0），且值来自第二个参数**：读代码要盯住"第二个参数提供值、第一个参数提供行骨架"这条规则。
- **以为 `concatDimensionSize` 只是优化，其实它是一道硬闸**：各子空间目标维度长度不一致直接抛异常。
- **以为 `CellVector` 存的是地址，其实它是按目标维度下标索引的值数组**：地址拆到 common/separate 两级 map 的 key 里。
- **以为结果一定是稠密张量，其实含 mapped 维度时 builder 产出 `MixedTensor`**：存储由结果类型决定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Concat.java` | `oldEvaluate` / `concatenateTo` / `combineAddresses` | 稠密拼接、两次搬运与偏移写入 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Concat.java` | `ConcatPlan` / `decompose` / `merge` | 稀疏拆分与按 common 归并 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Concat.java` | `ensureIndexedDimension` / `concatSize` | 缺轴补维度与结果尺寸 |
| `vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java` | `concat` / `firstIsSmaller` | 结果类型推导与目标维度相加 |
| `vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java` | `subspaceIterator` | 按非目标维度分段遍历 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：concat 表达式的写法与目标维度语义。
- [Vespa 源码：Concat.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/functions/Concat.java)：稠密与稀疏两条拼接路径的权威实现。
- [Vespa 源码：TypeResolver.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java)：拼接结果类型与目标维度的相加规则。

## 与主核 / AI 的关系

Concat 把"沿一根轴排段、其余轴对齐"做成了完整范式，五条启示如下。

1. **一根轴可变、其余轴不变。** 目标维度相加、非目标维度必须一致。给 agent 设计序列拼接 API 时，先声明唯一可变轴，其余轴做严格校验，别让调用方隐式决定在哪拼。
2. **缺轴补一 vs 直接拒绝。** `ensureIndexedDimension` 用 unitTensor 补一格新轴，让标量能拼进向量。给 agent 设计形状提升时，把"缺维度"当成可补的一元操作，而不是异常。
3. **对齐失败要显式跳过，不做部分拼。** `mapContent` 冲突返回 null，那对格子根本不写。给 agent 设计多源合并时，键对不上就整条丢弃，避免留下半截结果污染下游。
4. **稠密与稀疏两条路径同语义。** 结果类型由同一处推导，内部算法不同但对外一致。给 agent 设计存储可插拔的算子时，把语义固定在类型层，把算法留在实现层。
5. **拼接与连接不可互换。** 拼接排段、连接配对展开，写错一个维度名就从 5 格变 4 格或 6 格。给 agent 设计张量/表算子 DSL 时，把 concat 与 join 做成两个显式算子，并在结果规模异常放大时给出告警。
