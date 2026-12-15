---
project: vespa
feature: join
title: Join：同名维度上的张量连接
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/Join.java
    symbols: [Join, outputType, evaluate, hasSingleIndexedDimension, indexedVectorJoin, singleSpaceJoin, subspaceJoin, indexedSubspaceJoin, joinSubspaces, joinedSize, generalSubspaceJoin, subspaceIndexes, generalJoin, indexedGeneralJoin, joinTo, joinedSizeOf, mappedGeneralJoin, mappedHashJoin, commonDimensions, mapIndexes, joinAddresses, mapContent, partialAddress]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java
    symbols: [join, firstIsBoundSecond, firstIsSmaller, largestOf]
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java
    symbols: [IndexedTensor, subspaceIterator, cellIterator, valueIterator, getAsDouble, dimensionSizes]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java
    symbols: [TensorAddress, partialCopy]
---

# Join：同名维度上的张量连接

## 先讲个场景

排序表达式里最常见的动作是把两个张量拼成一个分：`queryTensor * documentTensor`、`sum(x)(a*b)`、把查询向量和文档向量按元素相乘再归约。这些写法背后都是同一个算子 `Join`。假设有 `tensor<float>(x[3]):[1,2,3]` 和 `tensor<float>(x[3]):[4,5,6]`，`join(a, b, (x,y)->x*y)` 按同名维度 x 逐位配对，得 `[4,10,18]`——这里共同维度 x 上「同标签才配」，不是 3×3=9 种任意组合。再看 `tensor<float>(x[2]):[1,2]` 与 `tensor<float>(y[3]):[10,20,30]`，两者没有同名维度，结果类型变成 `tensor<float>(x[2],y[3])`，六个格子是两边每对格子的乘积：这是「独有维度各自展开」。两种情形合起来才是 Join 的完整语义：**结果维度取两边并集，共同维度按相同标签匹配，独有维度做笛卡尔积**。这一页讲 `Join` 怎么算结果类型、怎么按五种情形选算法、以及连接结果为什么会比两边都大——写错维度名会让共同维度消失、整条连接退化成规模爆炸的笛卡尔积。排序框架里几乎每个二元打分算子都落成一次 Join，所以它的分派路径和维度对齐规则是理解 Vespa 表达式求值的核心入口，值得单独拆开讲透。

## 一句话职责

`Join` 把两个张量在共同维度上按相同标签配对、在各自独有维度上做笛卡尔积，用 combinator 函数逐对算值，结果类型由 `TypeResolver.join` 按两边维度的并集推导。

## 机制是什么

### 一个 combinator 加两个参数

`Join<NAMETYPE>` 继承 `PrimitiveTensorFunction<NAMETYPE>`，只有三个字段：`argumentA`、`argumentB` 两个张量函数参数，加一个 `DoubleBinaryOperator combinator`。combinator 就是「每对格子怎么合成一个值」——乘、加、减、取最大都行。构造器对三者做 `Objects.requireNonNull`，缺谁都当场抛。`toString` 输出 `join(a, b, <combinator>)`，`hashCode` 把 "join" 与三个字段一起算——这让连接表达式能被缓存与比较。

### 结果类型由 TypeResolver.join 推

`outputType(a, b)` 调 `TypeResolver.join`。后者先定值类型：两边 rank 都大于 0 时取 `Value.largestOf(a.valueType, b.valueType)`，只有一边是张量时取那一边，最后再与 `Value.FLOAT` 取一次 largest——结果至少是 float，不会因为两边都是 int8 就溢出。维度用一张 `Map<String, Dimension>` 汇总：先放 lhs 的全部维度，再遍历 rhs，同名就判兼容、不同名就直接加入。兼容性规则是这套算子的关键：完全相等最好；一个 bound 一个 unbound 时取 bound（`firstIsBoundSecond`）；一个 mapped 一个 indexed 时取 mapped（`{}` 与 `[]` 相遇变 `{}`，注释注明这在 C++ 里不允许）；其余「同名但不等」的维度抛「Unequal dimension」。

### 五种算法按形状分派

`Join.evaluate(a, b, joinedType, combinator)` 不直接写死一套循环，而是按张量形状选五条路：
1. 两边都是「单一 indexed 维度」且维度名相同 → `indexedVectorJoin`；
2. 结果维度数与两边都相等 → `singleSpaceJoin`；
3. a 的维度包含 b 的全部维度 → `subspaceJoin(b, a, ..., true, ...)`（b 是子空间）；
4. b 的维度包含 a 的全部维度 → `subspaceJoin(a, b, ..., false, ...)`；
5. 其余 → `generalJoin`。

`reversedArgumentOrder` 这个布尔值记住「谁被换了位」，保证 combinator 的左右参数顺序仍是调用方写的顺序——`combinator.applyAsDouble(subspaceValue, supercell.getValue())` 还是反过来，取决于这条标志。没有它，交换律不成立的操作（减法、除法）就会算反。

### 共同维度如何对齐

Join 的「连接」发生在共同维度上：`joinAddresses` 造一个长度等于结果 rank 的 `Label[]`，先全填 `INVALID_INDEX_LABEL`，再用 `mapIndexes` 把两边的地址标签搬到结果位置。`mapContent` 逐位检查目标位置——空就直接写，已写过且值不同就返回 false（不可连接），值相同才算兼容。所以共同维度上只有「相同标签」才配对，不同标签返回 null 被跳过；独有维度因为只在一边出现，天然不冲突，各自填入自己的标签。这套「搬标签 + 冲突检测」就是维度对齐的全部实现，不依赖维度在类型里的顺序。

### 独有维度如何展开

`generalJoin` → `indexedGeneralJoin` 的 `joinTo` 展示展开过程：先算 `sharedDimensions`（两边维度名的交集）、`dimensionsOnlyInA`（差集），再对 a 只在独有维度上做 `subspaceIterator` 外层遍历，对每个 a 格子用共同维度的地址造 `PartialAddress`，去 b 里 `cellIterator(matchingBCells, ...)` 找所有匹配的格子。每个匹配对拼出结果地址、跑一次 combinator、写进 builder。所以独有维度是「外层 × 内层」的嵌套循环，共同维度是「按部分地址查」的匹配——两者在代码里清清楚楚分开，不是一锅端的全笛卡尔积。

### 稀疏路径的哈希加速

`mappedHashJoin` 处理含 mapped 维度的情况：若有共同维度，先把较小张量的格子按共同维度的部分地址建 `HashMap<TensorAddress, List<Tensor.Cell>>`，再扫较大张量、按部分地址查表，只在桶内配对。没有共同维度才回退 `mappedGeneralJoin` 的全双重循环。这是经典的「小表建哈希、大表探测」——把 O(n×m) 降到接近 O(n+m)，代价是一次哈希映射的构建与 `swapTensors` 的参数顺序回 swap。

<figure class="wiki-viz" data-viz="vespa-join-dimension-matrix" data-kind="matrix-grid" data-title="两张量维度对齐与连接结果的矩阵格"></figure>

## 数据结构长什么样

### 输入与输出的三方对照

| 对象 | 内容 | 谁提供 |
|---|---|---|
| `argumentA` / `argumentB` | 两个 `TensorFunction`，求值得 `Tensor` | 表达式树 |
| `combinator` | `DoubleBinaryOperator`，两值合成一值 | 表达式里的运算符 |
| `joinedType` | 两边维度的并集，值类型至少 float | `TypeResolver.join` |

`evaluate` 先分别 `argumentA.evaluate(context)`、`argumentB.evaluate(context)` 拿到两个具体张量，再 `outputType(a.type(), b.type())` 算结果类型，最后把三者交给静态 `evaluate`。类型计算与实际求值分开：表达式编译期就能靠 `type()` 提前知道结果形状，运行期只管算值。

### joinedType 的维度表

`TypeResolver.join` 用 `HashMap<String, Dimension>` 汇总维度。同名维度按 `firstIsBoundSecond` / `firstIsSmaller` / mapped 优先三条规则合并；不同名维度各自保留。map 的 `values()` 交给 `new TensorType(cellType, ...)` 构造结果类型——维度顺序由 HashMap 迭代顺序决定，不保证与输入一致，但 Join 的标签搬运靠名字而非位置，所以顺序无所谓。这一点与 `IndexedTensor` 的「按名字字母序标准化」不同：Join 在类型层不排序，在标签层按名字对齐。

### joinAddresses 的 Label 数组

结果地址的载体是 `Label[] joinedLabels`，长度等于 `joinedType.dimensions().size()`，初值全为 `LabelCache.INVALID_INDEX_LABEL`。`mapContent(from, to, indexMap)` 把来源地址的每个 `objectLabel(i)` 搬到 `to[indexMap[i]]`。`indexMap` 由 `mapIndexes(fromType, toType)` 生成：逐维 `toType.indexOfDimensionAsInt(fromDim.name())`，不在结果类型里就是 `Tensor.invalidIndex`（负数）。冲突检测靠 `INVALID_INDEX_LABEL` 哨兵——目标位置已经写过不同值就判不兼容。最后 `TensorAddressAny.ofUnsafe(joinedLabels)` 零拷贝包装成结果地址。

### joinedSize 的尺寸表

`joinedSize(joinedType, a, b)` 为结果类型每个维度定实际尺寸：两边都有该维度取较小值（`Math.min`），只有一边有就取那边的尺寸。这是稠密结果的形状依据——共同维度取 min 保证不越界，独有维度继承原尺寸。builder 用这份 `DimensionSizes` 分配 `double[]`，所以结果格数是「共同维度 min 的乘积 × 独有维度尺寸的乘积」。

### 子空间迭代器

`subspaceJoin` 依赖 `IndexedTensor.subspaceIterator(Set<String> dimensions, DimensionSizes sizes)`：`subspace` 是被包含的一方（维度更少），`superspace` 是包含的一方。`superDimensionNames` 是超空间独有的维度名，用它做外层 `subspaceIterator`，每次拿一个超空间子空间，内层用 `joinSubspaces` 把子空间的 `valueIterator` 与超空间的 `SubspaceIterator` 按 `Math.min(size)` 逐位配对。`reversedArgumentOrder` 决定 combinator 的两个参数谁在前。

### 五种路径的适用面

| 路径 | 触发条件 | 复杂度 |
|---|---|---|
| `indexedVectorJoin` | 两边都是单一同名 indexed 维度 | O(n) 双指针 |
| `singleSpaceJoin` | 结果维度数与两边都相等 | O(n) 按地址查 |
| `subspaceJoin` | 一边维度包含另一边 | O(n×k) 子空间配对 |
| `indexedGeneralJoin` | 稠密但有交叉维度 | O(n×m) 部分地址匹配 |
| `mappedHashJoin` | 含 mapped 维度且有共同维度 | 近 O(n+m) 哈希 |

`mappedGeneralJoin` 是最后的兜底：完全没有共同维度时，双循环遍历两边所有格子，逐对 `joinAddresses`，冲突就跳过。此时结果规模是两边格数乘积，是最慢也最容易炸内存的一条路。

<figure class="wiki-viz" data-viz="vespa-join-pair-machine" data-kind="step-machine" data-title="逐对组合两边格子生成连接结果的推进过程"></figure>

## 怎么实现的

### 第一步：编译期算结果类型

`Join.type(context)` 把两个参数的 `type` 交给 `outputType`，后者转发 `TypeResolver.join`。这一步在表达式编译期就能跑，让排序框架知道连接结果有几个维度、值类型是什么。`TypeResolver.join` 的 `Unequal dimension` 异常在这个阶段就把「同名不同形」的维度揪出来——比如 `x[3]` 与 `x[4]` 都是 bound 且不相等，`firstIsSmaller` 两个方向都不成立，直接抛异常。

### 第二步：运行期求值与分派

`evaluate(context)` 先求两个参数的具体张量，再算 `joinedType`，然后进五路分派。`hasSingleIndexedDimension` 判 rank 为 1 且那维 `isIndexed`。这个特判很重要：两个同名向量 join 是打分表达式里最高频的操作，走 `indexedVectorJoin` 的双指针只做 `min(sizeA, sizeB)` 次迭代。

### 第三步：向量特判的双指针

`indexedVectorJoin` 取 `Math.min(a.dimensionSizes().size(0), b.dimensionSizes().size(0))` 作为 `joinedRank`，建一个一维 builder，循环 i 从 0 到 joinedRank：`a.valueIterator().next()` 与 `b.valueIterator().next()` 各取一格，combinator 合成后 `builder.cell(值, i)`。两个迭代器按标准顺序推进，天然按同一标签配对。结果长度取 min，较长的向量尾部被忽略——这与 `joinedSize` 里共同维度取 min 的规则一致。

### 第四步：同空间按地址查

`singleSpaceJoin` 用于结果维度数与两边都相等的情形（典型：两边都是 `tensor(x{})` 且 x 是 mapped）。它遍历 a 的每个 cell，用同一个 key 调 `b.getAsDouble(key)`；b 有这个 key 就合成、写进 builder，没有就跳过。这是「同维度集合上的按标签求交」，复杂度与 a 的格数线性相关，不做笛卡尔积。

### 第五步：子空间包含的分派

`subspaceJoin(subspace, superspace, joinedType, reversed, combinator)` 判两边是否都是 `IndexedTensor`：是就走 `indexedSubspaceJoin`，否则 `generalSubspaceJoin`。前者先 `joinedSize` 定结果尺寸、建稠密 builder，再用超空间独有维度做外层迭代；后者用 `subspaceIndexes(supertype, subtype)` 算出「超空间里哪些位置对应子空间维度」，对每个超空间格子 `partialCopy(subspaceIndexes)` 抽子地址，查子空间的值，合成后 builder 写格子。两条路径共享「子空间按部分地址匹配」的思路，只差存储是否稠密。

### 第六步：joinedSize 定稠密结果形状

`joinedSize` 遍历结果类型的每个维度，`indexOfDimension` 在两边查：都有取 `Math.min`，只有一边取那边的尺寸。`joinedSizeOf(type, joinedType, joinedSize)` 反过来把结果尺寸投影回某边的维度顺序，供 `subspaceIterator` 用。这套投影保证「结果维度顺序与输入维度顺序不同」时也能正确迭代——名字是唯一锚点。

### 第七步：joinSubspaces 逐位配对

`joinSubspaces` 用 `Math.min(subspaceSize, superspaceSize)` 作长度，循环取 super cell 与 subspace 值，按 `reversedArgumentOrder` 决定 combinator 参数顺序，结果通过 `builder.cell(supercell, value)` 写到 super cell 的地址上。这里直接复用 super cell 的地址对象——子空间维度被包含在超空间里，结果地址就是超空间地址，不需要重算位置。

### 第八步：通用连接的外层与内层

`indexedGeneralJoin` → `joinTo` 是最能体现「共同维度匹配、独有维度展开」的地方。`Sets.intersection` 与 `Sets.difference` 算出共同/独有维度集合；外层 `a.subspaceIterator(dimensionsOnlyInA, aIterateSize)` 遍历 a 的独有维度组合，内层对每个 a 格子造共同维度的 `PartialAddress`，`b.cellIterator(matchingBCells, bIterateSize)` 找出所有匹配的 b 子空间，逐格配对写结果。共同维度越短，哈希/部分地址匹配越小，内层循环越少。

### 第九步：哈希连接的两侧交换

`mappedHashJoin` 先 `commonDimensions(a, b)` 造共同维度类型；没有共同维度就回退 `mappedGeneralJoin`。`swapTensors = a.size() > b.size()` 把大张量换到 b，小张量建哈希 Map。遍历 a 的每个格子，`partialCopy(aIndexesInCommon)` 抽共同地址作 key，把 cell 加进桶；再遍历 b，按共同地址查桶，桶内每个 a cell 与 b cell 配对。最后按 `swapTensors` 决定 combinator 参数顺序，恢复调用方的左右语义。

### 第十步：joinAddresses 的冲突检测

`joinAddresses(a, aToIndexes, b, bToIndexes, joinedType)` 是稀疏路径的核心。它把两个地址的标签搬到结果 `Label[]`：共同维度上两边都想写同一个位置，只有值相同才兼容；不同就直接返回 null，调用方 `if (combinedAddress == null) continue` 跳过这对格子。`mapContent` 用 `INVALID_INDEX_LABEL` 判空位，用 `isEqualTo` 比标签——字符串与数值标签都由 `Label` 统一表示，比较规则一致。

### 第十一步：结果的物化

所有路径最后都调 `builder.cell(地址, 值)` 累积结果，再 `builder.build()` 返回 `Tensor`。稠密路径用 `Tensor.Builder.of(joinedType, joinedSizes)` 预分配数组，稀疏路径用 `Tensor.Builder.of(joinedType)` 按地址写 map。builder 类型由结果类型决定：结果全 indexed 就得到 `IndexedTensor`，含 mapped 维度就得到 `MixedTensor`。Join 本身不关心结果怎么存，只负责把每对格子的合成值交给 builder。

### 它不解决什么

Join 不决定 combinator 的语义（那是传进来的函数）、不处理维度重命名（那由 `TypeResolver.join` 的相等判定拒绝）、不在结果里填零（没有匹配对就不写该格，稀疏结果里它是缺失；稠密结果里 builder 的初值是零）。它只做「按共同维度匹配、按独有维度展开、逐对合成值」。

### 上下游是谁

- **上游**：表达式树的两个参数张量、排序框架传入的 combinator、`TypeResolver.join` 的结果类型推导。
- **消费**：`Reduce` 常接在 Join 后把结果维度归约成标量分；`IndexedTensor` 的子空间迭代器与 `getAsDouble` 支撑匹配；builder 物化出结果张量供后续算子继续连接。

<figure class="wiki-viz" data-viz="vespa-join-scale-curve" data-kind="space-scale" data-title="连接结果规模随两边维度膨胀的比例图"></figure>

## 一次操作里数据怎么变

看 `join(tensor(x[2]):[1,2], tensor(y[3]):[10,20,30], (a,b)->a*b)` 从类型推导到六格结果的流动。

1. **算类型**：`TypeResolver.join` 见 lhs 有 x、rhs 有 y，无同名维度，结果类型是 `tensor<float>(x[2],y[3])`，值类型取 `largestOf(FLOAT,FLOAT)` 再与 FLOAT 取大，仍是 FLOAT。
2. **分派算法**：两边都不是单维同名、结果 rank 2 与两边 rank 1 都不等、互不包含 → 走 `generalJoin`；两边都是 `IndexedTensor` → `indexedGeneralJoin`。
3. **定结果尺寸**：`joinedSize` 给 x=2（只在 lhs）、y=3（只在 rhs），`totalSize=6`，builder 分配 `double[6]`。
4. **算维度映射**：`aToIndexes = mapIndexes(x[2], x[2],y[3])` 得 `[0]`；`bToIndexes = mapIndexes(y[3], x[2],y[3])` 得 `[1]`。
5. **外层遍历**：`sharedDimensions` 为空 → `matchingBCells = empty`；`a.subspaceIterator(dimensionsOnlyInA={x}, ...)` 外层只有一个 x 子空间，里面两个格子 a=1、a=2。
6. **内层遍历**：对每个 a 格子，`b.cellIterator(empty, bIterateSize)` 把 b 的三格全吐出来：10、20、30。
7. **拼地址写值**：`joinAddresses` 把 a 的标签写进结果下标 0、b 的标签写进下标 1，得地址 (x=i,y=j)；combinator 算 a×b，写进结果格子。六次配对后结果格依次是 10、20、30、20、40、60。
8. **物化**：`builder.build()` 返回 `IndexedDoubleTensor`，值按标准顺序 y 先增排列。

若把 rhs 改成 `tensor(x[2]):[10,20]`，结果变成 `tensor(x[2])`，走 `indexedVectorJoin`：共同维度 x 逐位配对，结果 `[10,40]`——两格而不是四格。维度名写错的代价在这里最直观：`y` 写成 `x`，规模从 2×3=6 掉到 2；反过来本该同名却写成不同名，规模从 2 炸到 2×2 或更大。

### 为什么结果不是两边格数之和

`joinedType` 的维度是并集，`joinedSize` 的尺寸按维度乘起来。独有维度各自展开成笛卡尔积，共同维度取 min 匹配。所以结果格数约等于「共同维度尺寸 × 独有维度尺寸之积」，是乘积结构而非加法结构。两个 768 维向量若维度名不同，连接结果是 768×768≈59 万格；同名则只有 768 格。这就是为什么大向量连接前必须确认维度名一致。

这十步里，数据的形态经历三次变化。前两步是「定形状」：编译期推出结果维度并集，运行期按形状选五条路径之一。中间五步是「配对写值」：`joinTo` 的外层按独有维度遍历 a、内层按部分地址匹配 b，每对格子经 `joinAddresses` 拼出结果地址、combinator 合成值。最后三步是「物化与校验」：尺寸取 min 的结果由 builder 分配数组，格按标准顺序落位，维度名写错则整个分派路径都会改变。三次变化共享同一个不变量——**维度名是匹配的唯一锚点**。名字一致，两个向量按标签逐位配对；名字不同，它们各自变成独有维度做乘积展开。这个不变量不在任何一行代码里显式断言，而是散布在 `TypeResolver.join` 的 Map 合并、`mapIndexes` 的名字查找、`joinAddresses` 的冲突检测三处，任何一处写错都会让结果规模悄悄变化。

### 为什么共用维度取 min 不取 max

`joinedSize` 对共同维度取 `Math.min`：两边长度不一致时，多出来的那部分格子在另一边没有搭档，没法合成值。取 min 保证每个结果格都有两个来源。`indexedVectorJoin` 的 `joinedRank = min(...)` 是同一规则在向量路径上的体现。

## 关键取舍

**五种算法 vs 一套通用循环。** 按形状分派出五条专用路径，热路径（同名向量、同空间）极快；代价是分派逻辑本身复杂，`reversedArgumentOrder` 这类状态要小心维护。

**哈希连接 vs 全笛卡尔积。** 有共同维度时建哈希桶，把 O(n×m) 压到近 O(n+m)；代价是额外内存与 `swapTensors` 的参数顺序翻转。

**共同维度取 min vs 报错。** 长度不一致时截到较短，不抛异常；收益是表达式能继续算，代价是较长张量尾部被静默忽略。

**维度按名字对齐 vs 按位置。** `mapIndexes` 用 `indexOfDimensionAsInt` 按名字定位，顺序无关；收益是维度声明顺序不影响结果，代价是写错名字不会在位置层面暴露，只会退化成独有维度展开。

**结果至少 float vs 继承输入类型。** `TypeResolver.join` 把值类型抬到至少 FLOAT；收益是避免整数乘法溢出，代价是 int8 张量连接后内存翻倍。

## 边界与常见误解

- **以为 join 在共同维度上做全配对，其实只配相同标签**：`mapContent` 检测冲突，标签不同返回 null 跳过。
- **以为结果格数是两边之和，其实是维度乘积**：独有维度做笛卡尔积，两个 768 维异名向量连接出约 59 万格。
- **以为维度顺序影响结果，其实按名字对齐**：`mapIndexes` 靠 `indexOfDimensionAsInt`，顺序无关。
- **以为共同的 `x[3]` 与 `x[4]` 能连接，其实 `TypeResolver.join` 抛异常**：两个 bound 不等，`firstIsSmaller` 两向都不成立。
- **以为 mapped 与 indexed 同名维度冲突，其实取 mapped**：`{}` 与 `[]` 相遇变 `{}`，注释注明 C++ 不允许这种合并。
- **以为交换参数不影响减法结果，其实 `reversedArgumentOrder` 专门恢复顺序**：`combinator` 参数顺序随它翻转。
- **以为共同维度长度不等会报错，其实取 min**：较长的尾部被忽略，不抛异常。
- **以为稀疏连接一定比稠密慢，其实有共同维度时哈希连接接近线性**：`mappedHashJoin` 用小表建桶、大表探测。
- **以为结果一定是稠密张量，其实取决于结果类型**：含 mapped 维度时 builder 产出 `MixedTensor`。
- **以为 `mappedGeneralJoin` 是常规路径，其实它是没有共同维度时的兜底**：有共同维度优先走哈希。
- **以为结果尺寸总取较大值，其实共同维度取 min**：`joinedSize` 对共同维度取较小值，独有维度才继承原尺寸，避免为没有搭档的格子分配空间。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Join.java` | `evaluate` / `joinTo` / `joinAddresses` | 五路分派、通用连接与标签对齐 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Join.java` | `mappedHashJoin` / `commonDimensions` | 稀疏哈希连接与共同维度提取 |
| `vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java` | `join` / `firstIsBoundSecond` | 结果类型推导与维度冲突规则 |
| `vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java` | `subspaceIterator` / `getAsDouble` | 子空间遍历与稀疏值查找 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `partialCopy` | 共同维度部分地址的抽取 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：join 表达式的写法与维度对齐语义。
- [Vespa 源码：Join.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/functions/Join.java)：五种连接算法与标签冲突检测的权威实现。
- [Vespa 源码：TypeResolver.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java)：结果类型推导与维度兼容规则。

## 与主核 / AI 的关系

Join 把「按共同键匹配、按独有维度展开、值由函数合成」做成了完整范式，五条启示如下。

1. **结果 schema 先于数据算。** `TypeResolver.join` 在编译期就推出结果维度与值类型。给 agent 设计算子组合时，先做 shape 推导再做数据计算，错误能在执行前暴露。
2. **匹配与展开分开。** 共同维度按部分地址匹配、独有维度按嵌套循环展开。给 agent 设计多源连接时，把「对齐键」与「展开轴」显式区分，别混成一个全笛卡尔积。
3. **高频形状走专用路径。** 同名向量 join 走双指针，同空间走按地址查，避免每次都进通用循环。给 agent 设计热路径时，为最常见的两三种形状开快速通道。
4. **哈希换复杂度，但守住参数顺序。** `swapTensors` 换来近线性复杂度，`reversedArgumentOrder` 换回调用方的左右语义。给 agent 做等价改写时，非交换操作要显式记住哪边是原始左值。
5. **维度名是语义锚点。** 顺序无关、名字决定连接还是展开，写错名字不会报错只会静默改变规模。给 agent 设计张量/表连接 DSL 时，把维度名当一等公民，并在结果规模异常时给出告警。
