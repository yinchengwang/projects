---
project: vespa
feature: reduce
title: Reduce：沿维度归约与聚合
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/Reduce.java
    symbols: [Reduce, Aggregator, outputType, evaluate, reduceIndexedVector, reduceAllGeneral, reduceIndexedTensor, reduceGeneral, createIndexesToReduce, createIndexesToKeep, ValueAggregator, SumAggregator, AvgAggregator, MaxAggregator, MinAggregator, MedianAggregator, ProdAggregator, CountAggregator]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java
    symbols: [reduce]
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java
    symbols: [IndexedTensor, directAddress, get]
  - path: vespajlib/src/main/java/com/yahoo/tensor/DirectIndexedAddress.java
    symbols: [DirectIndexedAddress, setIndex, getStride, getDirectIndex]
---

# Reduce：沿维度归约与聚合

## 先讲个场景

你在排序表达式里算出了一个向量 `tensor<float>(x[3]):[1,2,3]`，想把它变成一个分数参与排序：写 `reduce(向量, sum)` 得到标量 6，写 `reduce(向量, max)` 得到 3，写 `reduce(向量, avg)` 得到 2。如果进来的是一个矩阵 `tensor<float>(x[3],y[2])`，写 `reduce(矩阵, sum, x)` 会把 x 轴压掉、留下 y 轴，得到 `tensor<float>(y[2])`——每个 y 列各自把 3 个 x 值加成一个数。Reduce 就是这样一个收尾算子：**列出一组要移除的维度，沿这些维度做聚合，其余维度保留成结果的形状**。它不改变值的存储类型之外的任何东西，只把被点名的那几条轴上的格子折叠成一个数。同一份数据选 `sum`、`avg`、`max` 打出的分完全不同，选错聚合方式比选错维度更隐蔽——结果形状是对的，分数却不是你想表达的意思。这一页讲它如何推导结果类型、三条求值路径怎么分工、七个聚合器各自的初始值与空输入行为，以及维度列表为空与列全时的特殊分支。

## 一句话职责

`Reduce` 沿一组指定维度聚合一个张量，去掉这些维度得到更小的张量；列表为空表示归约全部维度，得到零维标量。

## 机制是什么

### 三个字段定语义

`Reduce<NAMETYPE>` 继承 `PrimitiveTensorFunction<NAMETYPE>`，只有三个字段：`argument` 待归约的参数张量函数、`dimensions` 要移除的维度名列表、`aggregator` 聚合方式。两个单维度与空列表的构造器都委托给三参构造器，后者对参数做 `Objects.requireNonNull` 并把维度列表 `List.copyOf` 成不可变副本。维度名可经 `context.resolveBinding` 解析，所以列表里写的不一定是字面量。

### 结果类型由 TypeResolver.reduce 推

`type(context)` 先把 `dimensions` 里的每个名字用 `context.resolveBinding` 解析，再调 `TypeResolver.reduce(argument.type(context), resolvedDimensions)`。结果类型就是输入类型去掉被点名的维度、其余维度原样保留；维度名的校验在求值时还有一道：`evaluate` 开头先检查 `argument.type().dimensionNames().containsAll(dimensions)`，有任何一个维度不在输入里就抛「Not all those dimensions are present in this tensor」。类型层和求值层都做这道检查。

### 三条求值路径

`evaluate(Tensor argument, List<String> dimensions, Aggregator aggregator)` 先判**是不是归约全部**：`dimensions.isEmpty()` 或 `dimensions.size()` 等于输入维度数。全归约再分三支：输入为空直接返回 `Tensor.from(0.0)`；一维且是 `IndexedTensor` 走 `reduceIndexedVector`；否则走 `reduceAllGeneral`。非全归约则按 `argument instanceof IndexedTensor && reducedType.hasOnlyIndexedBoundDimensions()` 分流：全是稠密 indexed 维走 `reduceIndexedTensor`，其余走 `reduceGeneral`。三条路径对外语义一致，区别只在遍历方式与容器。

### 稠密路径：直接下标递归

`reduceIndexedTensor` 建一个 `IndexedTensor.Builder` 与 `DirectIndexedAddress` 目标地址，然后递归。外层按 `indexesToKeep` 遍历保留维度，每走到最内层就调 `reduce(argument, valueAggregator, address, toReduce, 0)`：这层按 `indexesToReduce` 递归，到最后一个待归约维度时算出 `increment = address.getStride(currentIndex)`，用 `argument.get(directIndex + i*increment)` 沿轴步进、逐格喂给聚合器。聚合完 `builder.cell(valueAggregator.aggregatedValue(), destAddress.getIndexes())` 写入结果。整条路径不创建迭代器，全靠下标算术定位。

### 稀疏路径：部分地址做键

`reduceGeneral` 建一个 `HashMap<TensorAddress, ValueAggregator>` 初始容量取 `argument.sizeAsInt()`。遍历 `argument.cellIterator()`，对每个格子用 `cell.getKey().partialCopy(indexesToKeep)` 只保留保留维度的标签拼出归约后地址，`computeIfAbsent` 取或新建聚合器，再 `aggregate(cell.getValue())`。全部扫完后用 `reducedBuilder.cell(reducedAddress, aggr.getValue())` 写回。这条路径对 mapped 与多值张量一视同仁，按结果地址自然分组。

### 七个聚合器与初始值

`Aggregator` 枚举列出 `avg, count, max, median, min, prod, sum` 七种，`ValueAggregator.ofType` 用 switch 造出对应子类。各自的初始值与累积方式：`SumAggregator` 从 0.0 加、`ProdAggregator` 从 1.0 乘、`AvgAggregator` 同时维护 `valueCount` 与 `valueSum`，取值时 `valueSum / valueCount`；`CountAggregator` 只看计数、不看值；`MaxAggregator` 从 `Double.NEGATIVE_INFINITY` 起步、`MinAggregator` 从 `Double.POSITIVE_INFINITY` 起步；`MedianAggregator` 收集全部 `Double` 到 `List`，取值时 `Collections.sort` 后取中位，偶数个取中间两数平均，只要接受过一个 NaN 就返回 NaN。

### 归约全部的三条简化通道

维度列表为空在语义上等价于「归约全部维度」，但求值层给出了三条简化通道：空张量在 `argument.isEmpty()` 时直接返回 `Tensor.from(0.0)`，不区分聚合器；一维稠密向量走 `reduceIndexedVector`，循环 `argument.get(i)` 逐格喂聚合器，结果写进 `TensorType.empty` 的 builder；其余（多维、含 mapped）走 `reduceAllGeneral`，遍历 `argument.valueIterator()` 把所有值喂进化出来的 `ValueAggregator`，结果同样写进 `TensorType.empty`。三条通道的结果都是一个零维标量。

### 中位数为什么要单独存列表

其他六个聚合器都是可增量的常数空间：sum 累加、max 跟踪最大值、count 计数。只有 `MedianAggregator` 必须把所有值收进 `List<Double>` 再排序才能取中位，取值时才 `Collections.sort`。所以同一个维度上换 `median` 的代价是线性的额外内存，而 `sum` 几乎没有。源码注释写明「若是任何 NaN 加入，结果应当是 NaN」，实现用 `isNaN` 标志短路后续 `values.add`。

<figure class="wiki-viz" data-viz="vespa-reduce-step-machine" data-kind="step-machine" data-title="沿维度逐格累计聚合的推进过程"></figure>

## 数据结构长什么样

### 输入与输出

| 对象 | 内容 | 由谁提供 |
|---|---|---|
| `argument` | `TensorFunction`，求值得 `Tensor` | 表达式树 |
| `dimensions` | `List<String>`，要移除的维度名 | 表达式字面量或绑定 |
| `aggregator` | `Aggregator` 枚举七个值 | 表达式关键字 |
| `indexesToReduce` / `indexesToKeep` | 输入维度下标数组 | `createIndexesToReduce` / `createIndexesToKeep` |
| `reducedType` | 去掉被归约维度后的 `TensorType` | `outputType` → `TypeResolver.reduce` |

`createIndexesToReduce` 把每个维度名换成它在输入类型里的下标；`createIndexesToKeep` 遍历输入全部维度下标，把不在归约集合里的按原顺序留下。两个数组互补，合起来覆盖输入的全部维度。

### 聚合器内部状态

| 聚合器 | 内部字段 | 初值 | 取值方式 |
|---|---|---|---|
| `SumAggregator` | `valueSum` | 0.0 | 返回累加和 |
| `ProdAggregator` | `valueProd` | 1.0 | 返回累乘积 |
| `AvgAggregator` | `valueCount`、`valueSum` | 0、0.0 | `valueSum / valueCount` |
| `CountAggregator` | `valueCount` | 0 | 返回计数 |
| `MaxAggregator` | `maxValue` | `Double.NEGATIVE_INFINITY` | 返回历史最大 |
| `MinAggregator` | `minValue` | `Double.POSITIVE_INFINITY` | 返回历史最小 |
| `MedianAggregator` | `values`、`isNaN` | 空列表、false | 排序后取中位，或遇 NaN 返回 NaN |

每个聚合器都实现 `aggregate(double)`、`aggregatedValue()`、`reset()` 三个方法，`reset` 把状态恢复成初值。`ofType` 的 switch 覆盖七个枚举值，缺失则抛 `UnsupportedOperationException`。

### 两种容器里的分组键

稠密路径不存分组键：`indexesToKeep` 在结果地址里就是按顺序排的，递归到最内层把聚合结果写进 `destAddress.getIndexes()` 对应的位置。稀疏路径则用 `TensorAddress` 当 HashMap 键：`partialCopy(indexesToKeep)` 只拷贝保留维度的标签，**被归约维度的标签在拷贝里被丢掉**，于是所有只在被归约维度上不同的格子落到同一个键、共用一个聚合器。这就是 partialCopy 在归约里起作用的方式。

### 三种路径共享的类型与地址对象

三条路径都靠同样的几个对象支撑：输入张量 `argument` 提供 `type()`、`dimensionNames()`、`valueIterator()` 与 `cellIterator()`，前两个是 java 列表、后两个是迭代器；结果类型 `reducedType` 由 `TypeResolver.reduce` 返回，只有它决定 builder 分配哪种容器。稠密路径额外用到 `IndexedTensor.Builder.of(reducedType)` 与 `DirectIndexedAddress.of(DimensionSizes.of(reducedType))` 两个构造入口；通用路径则用 `Tensor.Builder.of(reducedType)` 与 `HashMap<TensorAddress, ValueAggregator>`。两条路径的结果都通过 `builder.build()` 物化成 `Tensor`，调用方拿到的都是实现 `Tensor` 接口的对象。

### 维度下标数组的语义

`createIndexesToReduce` 与 `createIndexesToKeep` 返回的两个数组都存「输入类型里的维度位置」。比如输入是 `x[3],y[2]`，归约 `x`，则 `indexesToReduce = [0]`、`indexesToKeep = [1]`；若归约 `y`，则分别是 `[1]` 与 `[0]`。递归函数 `reduce(builder, ...)` 的 `keepIndex` 指向结果地址的第几个位置，`address` 的 `currentIndex` 指向输入地址的第几个位置——两者通过 `toKeep[keepIndex]` 关联。这正是「结果有哪些维度、顺序怎么排」完全由保留数组决定的原因。

### 递归函数的两组参数对照

`reduce(IndexedTensor.Builder builder, DirectIndexedAddress destAddress, IndexedTensor argument, Aggregator aggregator, DirectIndexedAddress address, int[] toKeep, int keepIndex, int[] toReduce)` 有八个参数：`builder` 与 `destAddress` 负责结果、`argument` 与 `address` 负责输入，`toKeep` 与 `keepIndex` 是保留维度的下标表与游标，`toReduce` 是与 `aggregator` 配套的归约表。另一个重载 `reduce(IndexedTensor argument, ValueAggregator aggregator, DirectIndexedAddress address, int[] reduce, int reduceIndex)` 只有五个参数，专门处理归约轴。读这段代码时把「地址里记录的是输入维度下标、目标地址里记录的是结果维度下标」分清，就不会被两组下标绕晕。

<figure class="wiki-viz" data-viz="vespa-reduce-aggregator-matrix" data-kind="matrix-grid" data-title="聚合方式与结果语义的对应矩阵格"></figure>

## 怎么实现的

### 第一步：解析并校验维度

`type(context)` 把 `dimensions` 逐个 `context.resolveBinding` 成实际维度名，交给 `TypeResolver.reduce`。求值时 `evaluate(Tensor, List<String>, Aggregator)` 开头再检查一次 `argument.type().dimensionNames().containsAll(dimensions)`，不在输入里的维度直接抛 `IllegalArgumentException`，报错信息带出张量与维度名。

### 第二步：判是不是归约全部

`dimensions.isEmpty()` 与 `dimensions.size() == argument.type().dimensions().size()` 都走全归约分支。前者是语义约定（空列表表示归约全部），后者是「把每个维度都点名了」。两者都走同一个分支，避免为全归约建 keep 数组。

### 第三步：全归约的三个子分支

空张量 `argument.isEmpty()` 命中时直接 `Tensor.from(0.0)`，不区分聚合器——因为没有值可喂。一维 `IndexedTensor` 走 `reduceIndexedVector`，循环 `dimensionSize` 次取 `argument.get(i)` 喂聚合器，结果写进 `Tensor.Builder.of(TensorType.empty)`。其余走 `reduceAllGeneral`：新建一个 `ValueAggregator`，遍历 `argument.valueIterator()` 逐值累加，写进空类型 builder。三条子分支的结果类型都为零维。

### 第四步：非全归约算结果类型

`reducedType = outputType(argument.type(), dimensions)` 调 `TypeResolver.reduce`。同时 `createIndexesToReduce` 把维度名映射成输入里的下标，`createIndexesToKeep` 把剩下的下标按原顺序收集。

### 第五步：分派到稠密或通用路径

判据是 `argument instanceof IndexedTensor && reducedType.hasOnlyIndexedBoundDimensions()`。满足则 `reduceIndexedTensor`：新建结果 builder 与一个 `DirectIndexedAddress` 目标地址，调递归。不满足则 `reduceGeneral`：走 HashMap 聚合。前者的前提是结果仍全是 index-bound 维度，也就隐含输入是稠密 indexed 型。

### 第六步：递归遍历保留维度

`reduce(builder, destAddress, argument, aggregator, address, toKeep, keepIndex, toReduce)`：当 `keepIndex < toKeep.length` 时取当前保留维度下标 `currentIndex`，该维度尺寸 `dimSize`，循环 `i` 从 0 到 `dimSize-1`：`address.setIndex(currentIndex, i)` 记下输入地址的当前维度下标，`destAddress.setIndex(keepIndex, i)` 记下结果地址的对应下标，递归到下一个保留维度。这是标准的多维下标笛卡尔遍历，每层只管自己那一维。

### 第七步：在最内层沿归约维度步进

`keepIndex` 走完后，新建一个 `ValueAggregator`，调内层 `reduce(argument, valueAggregator, address, toReduce, 0)`。这个重载按 `toReduce` 递归：若 `reduceIndex + 1 < toReduce.length` 则对当前归约维度循环 `i`，`address.setIndex(currentIndex, i)` 后递归下一维度；到最后一个归约维度时，先 `address.setIndex(currentIndex, 0)`，取 `increment = address.getStride(currentIndex)`，`directIndex = address.getDirectIndex()`，再 `for i` 循环 `aggregator.aggregate(argument.get(directIndex + i * increment))`。这就是「沿轴步进」：同一轴上的相邻格子在稠密数组里隔着固定步长 `getStride`。

### 第八步：结果写回

内层递归返回后，`reduce(builder, ...)` 把 `valueAggregator.aggregatedValue()` 作为值、`destAddress.getIndexes()` 作为地址写进 `builder.cell`。外层保留维度继续推进到下一个组合。全部保留维度遍历完后 `reducedBuilder.build()` 产出结果张量。

### 第九步：通用路径的聚合并键

`reduceGeneral` 用 `argument.cellIterator()` 遍历每个格子：`reducedAddress = cell.getKey().partialCopy(indexesToKeep)` 把被归约维度从地址里删掉，`aggregatingCells.computeIfAbsent(reducedAddress, ...)` 取或建聚合器，`aggr.aggregate(cell.getValue())`。`partialCopy` 只保留 `indexesToKeep` 指定的标签位置，被归约维度的标签被丢弃，所以其值不同的格子自然归到同一键。

### 第十步：通用路径的物化

遍历完后新建 `Tensor.Builder.of(reducedType)`，遍历 `aggregatingCells.entrySet()`，对每个地址与聚合器调 `reducedBuilder.cell(entry.getKey(), entry.getValue().aggregatedValue())`，最后 `build()`。这条路径靠 HashMap 迭代顺序决定写入顺序，但地址是键本身，顺序不影响结果内容。

### 第十一步：中位数的排序与 NaN

`MedianAggregator.aggregate` 遇 `Double.isNaN(value)` 置 `isNaN = true`；只要 `isNaN` 为真，后续值不再 `values.add`。`aggregatedValue()`：若 `isNaN || values.isEmpty()` 返回 `Double.NaN`；否则 `Collections.sort(values)`；元素个数为偶数时返回 `(values.get(n/2 - 1) + values.get(n/2)) / 2`，奇数时返回 `values.get((n-1)/2)`。每调一次 `aggregatedValue` 都会排序一次，所以应把它当作一次性的收尾调用。

### 第十二步：空输入与标量边界

空输入时 `evaluate` 走 `Tensor.from(0.0)` 直接返回，不调任何聚合器，因此 `avg`、`prod` 在空输入上也是 0.0 而非 1.0 或 NaN。一维稠密向量走 `reduceIndexedVector` 时，`dimensionSize` 与 `argument.get(i)` 走 `Convert.safe2Int` 与数组访问，不做额外边界处理。`max` 与 `min` 遇到只有 `-Infinity`/`+Infinity` 的输入时聚合器初值与此一致，不会产生越界。

<figure class="wiki-viz" data-viz="vespa-reduce-size-curve" data-kind="curve-plot" data-title="归约维度越长时结果格数下降曲线"></figure>

### 如果维度名写错或列了多余项

求值入口先做 `containsAll(dimensions)` 校验，任何不在输入维度名列表里的名字都会抛 `IllegalArgumentException`，报错信息带出原张量与维度名，便于定位。类型推导阶段 `TypeResolver.reduce` 同样按名字过滤，因此表达式在建树阶段就能发现未声明的维度。校验通过后 `createIndexesToReduce` 才用 `indexOfDimension` 取下标，此处不会出现空 `Optional`，前提正是前面的名字校验已经通过。

### 输入与结果的存储形态

稠密路径只接受 `IndexedTensor`，结果要求 `hasOnlyIndexedBoundDimensions()` 为真，因此输出的格子在内存里是连续的 `double[]`，由 builder 一次分配。通用路径接受任意实现 `Tensor` 的输入——包括含 mapped 维度的混合张量与稀疏张量，它用 HashMap 按结果地址聚合，最后按地址写入 builder，结果可以是稀疏存储。两条路径都把「输入每格 → 输出每格」的聚合关系表达清楚，只是容器不同：一边是连续数组与步长算术，一边是哈希表与地址对象。

## 一次操作里数据怎么变

以 `reduce(tensor<float>(x[3],y[2]):[[1,2],[3,4],[5,6]], sum, x)` 为例，从输入六格到输出两格。

1. **解析维度**：`dimensions = [x]`，`resolveBinding` 后仍是 `x`。校验 `x` 在输入维度里。
2. **非全归约**：向量大小 1 不等于输入维度数 2，不进全归约分支。
3. **算结果类型**：`TypeResolver.reduce` 去掉 `x`，得 `tensor<float>(y[2])`；`indexesToReduce = [0]`，`indexesToKeep = [1]`。
4. **稠密分派**：输入是 `IndexedTensor` 且结果只有 y 这一 index-bound 维，走 `reduceIndexedTensor`。
5. **遍历 y**：keep 维只有 y，`i=0` 时 `address.setIndex(1,0)`、`destAddress.setIndex(0,0)`；`i=1` 同理。结果地址分别是 `[0]`、`[1]`。
6. **沿 x 步进**：x 是待归约维，`setIndex(0,0)` 后取 `increment = address.getStride(0)`，`directIndex` 是 y=该值的起点，循环 `i=0,1,2` 喂入 `get(directIndex + i*increment)` 得到 1、3、5。
7. **写出每个 y 的和**：y=0 格聚合 1+3+5=9，写进结果 `[0]`；y=1 格聚合 2+4+6=12，写进结果 `[1]`。
8. **物化**：`builder.build()` 得到 `tensor<float>(y[2]):[9,12]`。

如果换成 `reduce(输入, sum)`（空列表），维度列表为空命中全归约分支，输入不是一维 `IndexedTensor` 也不是空，走 `reduceAllGeneral`，`valueIterator` 扫六格求和得 21，结果是零维标量 21。

### 沿轴步进的几何意义

`DirectIndexedAddress.getStride(currentIndex)` 返回沿该维度走一步在连续数组里跨过多少格。对于 `x[3],y[2]` 的行优先布局，y 步长 1、x 步长 2（因为每行有 2 个 y 格）。归约 x 时 `setIndex(0,0)` 后得 `directIndex = y + 0*2`，循环 i 得 `y + i*2` 就是每一行同列位置。如果归约 y，步长就是 1，逐个取相邻格。无论哪个轴被压掉，都是同一套下标算术：先写死其余维度下标，再让被归约轴在直连索引上按固定步长扫。

### 保留维与归约维的遍历嵌套

递归结构把两类维度串成两层：外层 `reduce(builder, ...)` 沿 `toKeep` 逐维取值，内层 `reduce(argument, valueAggregator, address, toReduce, 0)` 沿 `toReduce` 逐维取值。每个外层迭代都会新建一个 `ValueAggregator`，这保证了「每个结果格一份独立累加状态」：外层的 y=0 与 y=1 各有自己的 sum 实例，互不串值。内层聚合结束后立刻 `builder.cell(aggregatedValue, destAddress.getIndexes())` 写回，然后外层推进到下一个保留维组合，旧聚合器被丢弃、新聚合器重新从初值开始。这种「一结果格一聚合器」的写法也让 `reset` 方法在当前递归里派不上用场——它是给复用聚合器实例的调用场景留的接口。

### 通用路径的处理

如果输入不是稠密 `IndexedTensor`（比如 MD 稀疏张量或含 mapped 维），走 `reduceGeneral`。同样这六格若存成稀疏形式：遍历每个 `(address, value)`，`partialCopy([1])` 只留下 y 标签得到新地址，如 `y[0]` 收到 1、3、5 三个值、`y[1]` 收到 2、4、6，聚合器各自累加后写回。结果与稠密路径相同。

## 关键取舍

**三路径同语义，按容器分派。** `reduceIndexedVector`、`reduceIndexedTensor`、`reduceGeneral` 三种实现通过同一入口分派，对外行为一致。选稠密路径的代价是要求输入是 `IndexedTensor` 且结果维度全部 index-bound；其余一律走通用路径，按地址哈希聚合。好处是稠密张量跑下标算术、无需建 HashMap，稀疏张量也不报错。

**版本聚合器 vs 通用存储。** 七个聚合器都是 `Reduce` 的私有内部类，`ofType` 的 switch 有默认抛 `UnsupportedOperationException`。新加聚合方式要同时改枚举与 switch，不能只加枚举值；好处是每种聚合器都能用最紧凑的状态，sum 只需一个 double、median 只在自己那支里承担内存代价。

**全归约的空列表是约定，不是省略。** 构造器只给单维度和「归约全部」两个便捷入口，空 `List` 的语义由调用方（三参构造器注释）写明。空列表与「列全维度」两条规则叠加在同一个判断里，避免了「空列表 = 不改维度」这种歧义。

**`partialCopy` 拷贝会丢弃被归约维度。** 通用路径靠 `partialCopy(indexesToKeep)` 做分组键、无需手工拼地址。代价是每格多拷一份的部分地址对象，换来按结果地址自然分组、不必维护索引数组的映射。

**中位数的 NaN 传播与排序时机。** `MedianAggregator` 只要接受过 NaN 就整体返回 NaN，保证 NaN 不因排序位置而丢失；排序推迟到 `aggregatedValue()` 调用时才做，且每次调用都重排。对中位数要值的场景，多次调用 `aggregatedValue()` 是浪费，应缓存结果。

## 边界与常见误解

- **以为 `reduce` 支持所有张量类型**：`reduceIndexedTensor` 需要输入是 `IndexedTensor` 且结果只含 index-bound 维；含 mapped 维或多值映射的张量走 `reduceGeneral`，两条路径都覆盖，但稠密快速路径走不到。
- **以为维度列表里不存在的维度会被忽略**：`evaluate` 开头检查 `dimensionNames().containsAll(dimensions)`，不存在就抛异常。
- **以为 `avg` 与 `prod` 的空输入遵循各自的单位元**：空张量在 `argument.isEmpty()` 时统一返回 `Tensor.from(0.0)`，不管聚合器是谁。
- **以为归约对排序是「求和池化」**：聚合方式由表达式里的 `Aggregator` 决定，同一维度换 `max`、`avg`、`sum` 得到完全不同的分数，结果形状相同但语义不同。
- **以为 `median` 的内存与 `sum` 相同**：`MedianAggregator` 把全部值收进 `List<Double>`，代价是线性的；`SumAggregator` 只有一个 double。
- **以为 `bytes`、`int8` 等整数张量会被转换后再归约**：`ValueAggregator.aggregate` 接受的是 `double`，`getValue`、`valueIterator` 取出的值参与聚合时都按 double 处理。
- **以为维度名可以任意映射**：维度名在 `type()` 与 `evaluate()` 里都经 `context.resolveBinding` 解析，表达式里的名字需要先与输入类型对齐。
- **以为空张量上 `avg` 会返回 NaN 或 `prod` 返回 1**：求值入口把 `argument.isEmpty()` 放在任何聚合器分派之前，直接返回 `Tensor.from(0.0)`，与选哪种聚合器无关。
- **以为 `sum` 与 `avg` 可以互换**：两者输出形状相同、语义不同，`sum` 看总量、`avg` 看水平，同一批数据换聚合器得到的分可能差一个数量级，排序结果随之翻转。
- **以为 `max` 与 `min` 的初值是 0**：`MaxAggregator` 从 `Double.NEGATIVE_INFINITY` 起步、`MinAggregator` 从 `Double.POSITIVE_INFINITY` 起步，只有这样才能正确处理全负或全正的输入。
- **以为归约后维度顺序会变**：结果维度按输入中未归约维度的原顺序保留，`createIndexesToKeep` 按下标递增收集，因此 `x[3],y[2],z[4]` 归约 `y` 得到 `x[3],z[4]`，顺序仍是 x 在前。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Reduce.java` | `Aggregator` / `ValueAggregator` / 七个子类 | 聚合方式枚举与各自状态机 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Reduce.java` | `evaluate` / `reduceIndexedVector` / `reduceAllGeneral` | 全归约的三个简化通道 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Reduce.java` | `reduceIndexedTensor` / `reduceGeneral` | 稠密步进与稀疏按地址分组 |
| `vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java` | `reduce` | 结果类型推导 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `partialCopy` | 通用路径的分组键构造 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：reduce 表达式的写法与维度参数语义。
- [Vespa 源码：Reduce.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/functions/Reduce.java)：归约算子、三条求值路径与七个聚合器。

## 与主核 / AI 的关系

Reduce 的「列出要移除的维度、其余原样保留」是张量运算里最朴素的收尾范式，三点启示如下。

1. **移除维度而非指定保留维度。** 传入的是要压掉的轴，代码先算 `indexesToReduce` 再补出 `indexesToKeep`。给 agent 设计聚合接口时，「点掉哪些维」比「保留哪些维」更直观，也从根上避免两者写重。
2. **同一张量换聚合器等于换语义。** `sum`、`avg`、`max` 结果形状一样，分数含义完全不同。给 agent 做特征收口时要把聚合方式显式写进契约，别让下游默认「就是求和」。
3. **增量聚合与需看全局的聚合分开。** 六种聚合器常数空间可增量，`median` 必须收全值再排序与处理 NaN。给 agent 做流式统计时，把这两类算子的内存量级提前说清，别让调用方以为所有聚合都一样便宜。