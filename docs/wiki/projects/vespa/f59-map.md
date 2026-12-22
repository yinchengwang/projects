---
project: vespa
feature: map
title: Map：张量的逐元素映射
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/Map.java
    symbols: [Map, outputType, evaluate, mapper, argument, DoubleUnaryOperator, cellIterator, applyAsDouble]
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/MapSubspaces.java
    symbols: [MapSubspaces, outputType, evaluate, DenseSubspaceFunction, mappedSubtype, indexedSubtype]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java
    symbols: [map, largestOf]
  - path: vespajlib/src/main/java/com/yahoo/tensor/Tensor.java
    symbols: [Builder, cell]
---

# Map：张量的逐元素映射

## 先讲个场景

你从向量距离算子拿到一个张量 `tensor<float>(x[3]):[1,4,9]`，想把它变成打分用的值：每个格各自开平方得 `[1,2,3]`，相除得 `[0.111,0.444,1.000]`，或者用 `1 - v/大值` 把距离翻成相似度。共同点是：**每个格独立算、输入和输出的形状一样**——不是把三个数合成一个（那是 Reduce），也不是两个张量配对（那是 Join），而是把同一段标量算术原样套到每个格子上。Vespa 的 `Map` 类正是为此而生：它持有输入张量函数与一个 `DoubleUnaryOperator`，求值时逐格取出 `Tensor.Cell`，对值应用映射函数，再按原地址写进结果 builder。和它相邻的还有一个容易混的 `MapSubspaces`：那个是「按 mapped 维分组、对每组连续子空间做整套张量变换」，能改变形状；本页要讲的 `Map` 则是纯逐格、形状与维度标签不动、只改值的那一种。两者都叫 map，但一个作用于格子、一个作用于子空间，别混。读排序表达式时，最容易忽略的往往正是这种「形状没变、数字变了」的算子：它不会触发类型报错，却能把分数区间整体拉陡或压平。

## 一句话职责

`Map` 把同一个 `DoubleUnaryOperator` 施加到张量的每个格子：每个格独立计算、输入输出形状与维度标签不变，只改数值。

## 机制是什么

### 两个字段定语义

`Map<NAMETYPE>` 继承 `PrimitiveTensorFunction<NAMETYPE>`，只有两个字段：`argument` 待映射的参数张量函数、`mapper` 一个 `DoubleUnaryOperator`。构造器对两者做 `Objects.requireNonNull`。`toString` 输出 `map(argument, mapper)`：维度名、维度顺序、值类型都不参与——映射本身对「箱子长什么样」没有意见，它只认格子里的 `Double`。

### 类型推导只抬值类型

`type(context)` 返回 `outputType(argument.type(context))`，后者调 `TypeResolver.map(inputType)`。看实现只有三行：取输入值类型 `orig`，与 `Value.FLOAT` 取 `Value.largestOf` 得到 `cellType`；若 `cellType == orig` 原样返回输入类型，否则造一个 `new TensorType(cellType, inputType.dimensions())`——维度对象照搬，只换值类型。所以输入 `tensor<int8>(x[2])` 映射后类型是 `tensor<float>(x[2])`，输入 `tensor<double>(y[3])` 映射后还是 `tensor<double>(y[3])`：维度集合、维度名、维度顺序都不动，最低被抬到 `float`。

### 求值是逐格搬运

`evaluate(context)` 先求输入张量，再 `Tensor.Builder.of(outputType(input.type()))` 造结果 builder，然后 `for (Iterator<Tensor.Cell> i = input.cellIterator(); i.hasNext(); )` 取每个格子，`builder.cell(cell.getKey(), mapper.applyAsDouble(cell.getValue()))` 把「原地址 + 映射后的值」写进 builder。**地址原样传递**是形状不变的实现根据：每个输出格的结果位置就是它对应输入格的位置，没有任何地址换算。最后 `builder.build()` 产出与输入同形的张量。

### 一个格子一次函数调用

`mapper` 是 `DoubleUnaryOperator`，签名是 `double applyAsDouble(double)`。它对每个格子调一次，互相独立、没有跨格状态。所以 `mapper` 里不能做持久化状态，也不能假设被调用的顺序；用有副作用的函数（比如计数器）得自己保证每次调用只影响当前格。

### MapSubspaces 为何不是 Map

同目录下的 `MapSubspaces` 也以 map 为名，语义却是：先按 mapped 维（如 `a{}` 这种标签维）把张量分组，再对每组连续子空间跑整段张量函数。它的结果类型是把映射子类型与 indexed 子类型的输出拼起来——可能多出维度、可能压掉维度。它有 `outputType` 里那段检查：`function` 的输出若含 mapped 维就抛异常；有「mapped 维与函数输出维重名则冲突」的校验。所以 `MapSubspaces` 是「按子空间做张量变换」，`Map` 才是「逐格标量变换」。两者名字近、语义差得远。

### 七个常用逐格函数都由 bimap 承接

`Map` 的 `mapper` 是任意 `DoubleUnaryOperator`，不限定具体运算。实际用到的逐格函数——平方、开方、对数、取负、指数、S 形函数——都只是构造 `Map` 时传进不同 lambda 的能力。Vespa 侧把它们组合在一系列命名函数里（如 `math.abs(x)`、`1/(1+exp(-x))`），但底层机制始终是同一个「每格调一次一元函数」接口。

<figure class="wiki-viz" data-viz="vespa-map-step-machine" data-kind="step-machine" data-title="逐格套用映射函数且形状不变的推进过程"></figure>

## 数据结构长什么样

### 映射前后对照

| 维度 | 输入张量 | 输出张量 |
|---|---|---|
| 维度名与尺寸 | `x[3],y[2]` | `x[3],y[2]`（不变） |
| 格子数 | 6 | 6 |
| 每格 | 原值 `v` | `mapper.applyAsDouble(v)` |
| 值类型 | `int8` | `float`（被抬到至少 float） |
| 格子地址 | `x=i,y=j` | `x=i,y=j`（原地址传入 builder） |

输入输出的唯一差异是每格数值被 `mapper` 改写。维度标签原样保留意味着映射后的张量可以直接进入下一个期望同形的算子，不必重新对齐维度名，也不会因为「换了个位置」而触发任何重排。

### 三个对象：argument、mapper、builder

`argument` 是 `TensorFunction`，求值后给一个 `Tensor`；`mapper` 是 `DoubleUnaryOperator`，每格算一次；`builder` 是 `Tensor.Builder.of(outputType)`，承载结果。求值时三者构成「取来源—算新值—写目标」三段：`input.cellIterator()` 给 `(TensorAddress 键, Double 值)` 对，`cell.getKey()` 直接作为 `builder.cell` 的地址参数，`mapper.applyAsDouble(cell.getValue())` 作为新值。三者之间没有共享的可变状态，所以整条链路是纯函数式的。

### 地址与值类型的分工

`TensorAddress` 表达「哪一格」，由数值标签或字符串标签构成，它对地址的维度顺序敏感，所以用它做地址时必须保持与输入类型一致的维度顺序；`Tensor.Builder` 按类型与地址装值。映射不动地址，只把值换成 `applyAsDouble` 的结果。这意味着结果张量的物理布局（格子数、各维长度、地址集合）与输入完全相同，只是 `Double` 内容变了。若结果类型因值类型抬高要换容器，也由 builder 按 `outputType` 自行选择。

### 稀疏张量的处理

`cellIterator` 对稀疏张量只迭代非缺值格子，所以 `Map` 对稀疏输入只改写那些有值的格——**原来的缺值格在输出里仍然是缺值**，映射不会为它们补一个值。这与「缺省值参与运算」不同：映射只看已有的值，不看空格子。对稠密张量则每个格都有值、逐个遍历，等于全量映射。

### 类型抬高的判据

`TypeResolver.map` 的判断只有一句话：`Value.largestOf(orig, Value.FLOAT)`；等于 `orig` 就用原类型，否则造新的值类型、维度对象沿用。`largestOf` 取两者中更宽的那个，于是 `double` 保持 `double`，`float`、`bfloat16`、`int8` 三者都被抬到 `float`。对比 `reduce` 的结果类型也用同一个 `largestOf`，两类算子在值类型这件事上规则一致。

### 一份典型数据怎么走

输入 `tensor<float>(x[3]):[1,4,9]` 配两种常见的 `mapper`。若 `mapper` 是平方 `v*v`，地址 `x0` 的 1 得 1、`x1` 的 4 得 16、`x2` 的 9 得 81，builder 按相同地址写回，结果 `tensor<float>(x[3]):[1,16,81]`。若 `mapper` 是归一化 `(v-最低)/(最高-最低)`（此处最低为 1、最高为 9，区间为 8），同一份输入得 0、0.375、1，形状和类型都不动。两个例子里，唯一变化是每格数值；地址集合、维度名、格子数逐项相同，下游看不出「曾经做过映射」。

<figure class="wiki-viz" data-viz="vespa-map-state-diff" data-kind="state-diff" data-title="映射前后形状不变而值改变的对比"></figure>

## 怎么实现的

### 第一步：构造时绑定输入与函数

`Map(TensorFunction argument, DoubleUnaryOperator mapper)` 对两个入参 `Objects.requireNonNull`。`withArguments` 只接受 1 个参数，否则抛 `Map must have 1 argument`；`toPrimitive` 把 `argument.toPrimitive()` 后的新输入与同一个 `mapper` 重新包成 `Map`。所以 `Map` 的不可变面很干净：换输入就是新对象，`mapper` 本身被共享。

### 第二步：类型推导只碰值类型

`type(context)` 先求 `argument.type(context)`，再 `outputType` 调 `TypeResolver.map`。`largestOf` 决定值类型：输入为 `int8`/`bfloat16`/`float` 这三种，结果抬到 `float`；输入已经是 `double`，原样保留。返回的 `TensorType` 复用输入的 `dimensions()` 列表。由于维度列表是同一份对象，下游看到的维度名与长度和输入一模一样。

### 第三步：求值先拿输入张量

`evaluate(context)` 第一行 `Tensor input = argument().evaluate(context)`。参数求值可能很贵（比如它自己是个 join），但 `Map` 不缓存也不改它，拿到的是不可变张量对象——满足「求值不反过来修改输入」的前提。

### 第四步：造结果 builder

`Tensor.Builder.of(outputType(input.type()))` 按结果类型建 builder。当结果类型就是输入类型（float 映射），builder 的格子数与输入一致；当结果类型被抬到 float 或 double，builder 按新值类型分配或按地址写值。

### 第五步：遍历每个格子

`for (Iterator<Tensor.Cell> i = input.cellIterator(); i.hasNext(); )` 走完全部格子。`cellIterator` 对稠密张量按地址顺序逐个给出，对稀疏张量只给非缺值格子。无论哪种，每个被迭代到的格子算一次 `mapper`——**输出格数等于输入非缺值格数**，映射不添格也不减格。

### 第六步：把新值写进原地址

`builder.cell(cell.getKey(), mapper.applyAsDouble(cell.getValue()))` 一次完成「取原地址、算新值、写结果」。注意 `cell.getValue()` 是 `double`，无论输入张量原本是 `int8` 还是 `bfloat16`，进入 `mapper` 前已经转成 `double`；`applyAsDouble` 的返回也是 `double`，再由 builder 按结果类型收进对应容器。

### 第七步：builder.build 返回张量

遍历结束后 `return builder.build()`。结果张量类型为 `outputType`，地址集合与输入相同，每个地址的值是 `mapper` 的结果。若 `mapper` 对某些输入返回 NaN，builder 照样收下并把 NaN 落到对应地址，不做任何过滤。

### 第八步：与 MapSubspaces 的分界

`MapSubspaces.evaluate` 走的是完全另一条路：先用 `inputType.mappedSubtype()` 与 `indexedSubtype()` 拆出两类维度，再把每条完整地址拆成 mapped 地址与 dense 地址分别建对象；按 mapped 地址把稀疏同类格子聚成多个 `Tensor.Builder`，每组 `build` 成一个稠密子空间；随后 `function.map(denseInput)` 对这整个子空间做张量变换；最后把子空间结果按映射地址与输出地址拼回。这里可以改变维度，因此需要 `mappedOutputType`、重名冲突检测那类检查。`Map` 从没有这些——它只看得到单格。

### 第九步：值类型抬高的实际后果

`TypeResolver.map` 把 int8/float 输入一律抬到 float，这是实现事实。好处是 `mapper` 拿到的值按浮点精度处理、避免整数运算溢出；代价是结果张量可能比输入宽，尤其对原本很小的整数张量是明显膨胀。若只做 `x*2` 这类保整数运算，也得吃下浮点类型。

### 第十步：与 reduce / join 的分界

`Reduce` 遍历的时候把多个格子折成一个 `ValueAggregator`，结果地址由 `partialCopy` 保留维度拼出；`Join` 对两个张量配对地址后造新地址；`Map` 既不折也不配，一进一出同址。三者类型推导也各自独立：`reduce` 会删维度、`join` 会合并维度、`map` 一个维度都不碰。

<figure class="wiki-viz" data-viz="vespa-map-functions-matrix" data-kind="matrix-grid" data-title="常用映射函数与用途的对照矩阵格"></figure>

## 一次操作里数据怎么变

以 `[[1,2],[3,4],[5,6]]` 的 `tensor<int8>(x[3],y[2])` 做平方映射为例。

1. **输入**：类型 `tensor<int8>(x[3],y[2])`，六个格子，地址 `x0y0`…`x2y1`。
2. **类型推导**：`TypeResolver.map` 见到 `int8`，`largestOf(int8, float)` 返回 `float`，结果类型 `tensor<float>(x[3],y[2])`。
3. **取格子**：`cellIterator` 依次给出 `cell(1)`、`cell(2)`、…、`cell(6)`，值已转成 `double`。
4. **逐格算**：`mapper.applyAsDouble(v)` 对每个值调用，得 1、4、9、16、25、36。
5. **写回原地址**：每个新值按对应 `cell.getKey()` 写进 builder，地址不动。
6. **产出**：结果是 `tensor<float>(x[3],y[2])`，值为 `[[1,4],[9,16],[25,36]]`。
7. **衔接下游**：结果同形，可直接进另一个 `Map` 或 `Reduce(sum, x)`；若 stdin 是 reduce 结果 `[10,52]` 再映射得 `[100,2704]`，与「先映射再 reduce」`[10,52]` 对不上平方顺序——映射与聚合不可交换，选在树里哪一层要按公式定。

### 为什么形状不变

因为 `builder.cell(cell.getKey(), ...)` 用的是**输入的地址**。输入有哪些地址、分别在哪些维度上取了多少值，输出就一模一样。类型推导端同样只换 `valueType`、`dimensions` 照搬。两侧一起保证了「形状不动」：地址侧不动，所以格子数、地址集合、标签集合都不动；类型侧不动，所以维度名、维度长度、维度顺序都不动。

### 为什么值不变类型也可能变

`int8` 张量映射后类型抬到 `float` 不是 bug，是 `largestOf(orig, float)` 的明确规则。所以看结果时别只看「形状对上了」就以为「类型也对上了」——要留意值类型是否被抬高，尤其当结果要喂给期望窄类型的下游时。

### 映射与下游的衔接

结果类型与输入同形，因此可以无缝接到下一个同形算子上。若下游是 `Reduce(sum, x)`，映射与归约的先后顺序由公式决定：`sum(v²)` 与 `(sum(v))²` 数值不同，选哪条要按目标表达式来定。若下游是另一个 `Map`，则两个 `mapper` 合成一个复合函数，只是被调两次。若下游是 `Join`，同形分类不变，只是每格值已被改过。

### 求值失败与异常

`mapper` 可能抛异常（如自定义运算遇到非法输入），异常会沿 `evaluate` 向外传播，不会留下半成品结果——builder 在 `build()` 之前没有对外发布。数值层面的非法（如 `log` 遇负）不抛异常，只是把 NaN 作为值写进 builder。

## 关键取舍

**逐格独立 vs 跨格依赖。** `DoubleUnaryOperator` 只拿到当前格的 `double`，看不到邻居、看不到地址、看不到总格数。这条约束让 Map 极其简单、可组合，也意味着需要「按格的位置算」「参考全局均值」的运算不能用 Map 写，得换表达方式。

**原地址回写 vs 新地址重排。** 映射把 `cell.getKey()` 原样交给 builder，省去了所有地址计算，也保证形状不变。代价是它不能表达任何「换位置」的语义——那属于 reshape/transpose 类算子，不是 Map。

**至少 float 的兜底 vs 保留原精度。** 值类型被 `largestOf(orig, float)` 抬高，为浮点运算兜底；代价是小整数张量经过 Map 会变宽。需要保持窄整数的程序要么不经过 Map，要么自己掌握这一点。

**Map 与 MapSubspaces 的分工。** `MapSubspaces` 支持按 mapped 维分组、对整段子空间做张量变换并检查维度冲突，能力更强也更重；`Map` 只做逐格标量算。读调用点时先确认名称：逐格变换走 Map，子空间变换走 MapSubspaces，两者别互相替代。

## 边界与常见误解

- **以为 `Map` 会改动输入张量**：`evaluate` 先求输入再新建 builder，结果写入 builder；输入对象不会被回写或修改。
- **以为 `Map` 能改变形状**：它不换地址、不删维度、不增减格数。删维度是 `Reduce` 的事，配两个张量是 `Join` 的事，「按子空间变换」是 `MapSubspaces` 的事。
- **以为映射后维度集合可能被重新排序**：类型推导复用输入的 `dimensions()`，顺序不动。
- **以为 `Map` 接受的函数能看到邻居或地址**：`DoubleUnaryOperator` 签名只收一个 `double`，无地址、无上下文，全部逐格独立。
- **以为取对数对负值也没问题**：`mapper` 不做域检查，`log` 遇到非正数产出 NaN，builder 照收不误，结果里就多了 NaN。
- **以为 `MapSubspaces` 与 `Map` 是一个东西**：`MapSubspaces` 的结果类型由 `mappedSubtype` 与 `indexedSubtype` 拼合，可增删维度并检查重名；`Map` 只抬值类型。
- **以为 `Map` 的输出地址会重新排布**：输出地址就是输入的 `cell.getKey()`，一字不改；所以既不会重排、也不会合并或拆分地址。
- **以为空张量或缺失格会被映射补值**：稀疏输入只迭代非缺值格，缺值格不进 `mapper`，映射不会为它们造一个值。
- **以为映射会改变张量的地址顺序**：地址不经任何重排或换算，原样传入 builder。
- **以为映射是昂贵的重排操作**：逐格调用一元函数，没有地址重排，没有跨格通信。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Map.java` | `Map`、`evaluate`、`mapper` | 逐元素映射：构造、逐格求值与同址写回 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Map.java` | `outputType` | 调 `TypeResolver.map` 得结果类型 |
| `vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java` | `map`、`largestOf` | 值类型抬到至少 float、维度不变 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/MapSubspaces.java` | `MapSubspaces`、`outputType` | 易混的邻居：按 mapped 维分组的子空间变换 |
| `vespajlib/src/main/java/com/yahoo/tensor/Tensor.java` | `Builder`、`cell` | 结果张量按原地址写入 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：张量函数表达式与逐元素算术的写法。
- [Vespa 源码：Map.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/functions/Map.java)：逐元素映射的权威实现。
- [Vespa 源码：TypeResolver.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java)：`map` 的结果类型规则。

## 与主核 / AI 的关系

Map 的「只改值不改形」是向量打分链路里最常被低估的一档语义，三点启示：

1. **形状不变是自由组合的前提**。映射不动机器可用的维度结构，所以可以插到表达式树任何位置而不破坏类型。给 agent 写流程编排时，把「逐元素变换」与「折合」做成显式两类，别让一次「顺手加个变换」顺带改形状。
2. **映射选错，排序悄悄变**。平方放大差距、对数压缩差距，单调函数改间距、非单调函数改序。给 agent 设计评分链时把映射函数的单调性与数值域写进契约，而不是当无害装饰。
3. **映射不是聚合**。逐格算不会减少格子数；需要「多少分」的汇总必须显式聚合。给 agent 做结果归并时，把「逐项变换」与「跨项合并」分开建模，避免以 map 冒充 reduce 导致结果形状莫名。