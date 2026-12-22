---
project: vespa
feature: rename
title: Rename：维度重命名与维度忽略
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/functions/Rename.java
    symbols: [Rename, fromToMap, simpleRenameIsPossible, evaluate, type, fromDimensions, toDimensions]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java
    symbols: [rename, Dimension, withName]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java
    symbols: [partialCopy]
  - path: vespajlib/src/main/java/com/yahoo/tensor/Tensor.java
    symbols: [withType, cellIterator]
---

# Rename：维度重命名与维度忽略

## 先讲个场景

两个张量要连接，可一个叫 `x`、一个叫 `y`：`join(a, b, f)` 一眼看去该把它们怎么对齐？Join 的规则是**同名维度才配对、异名维度按笛卡尔积展开**——所以 `x[2]` 与 `y[3]` 连出来是六格，而不是你想要的逐位配对。想让它们对上，把 `a` 的 `x` 改名为 `y` 就成：`rename(a, x, y)` 之后两个张量都是 `y` 维，Join 按标签配对得三格，结果类型 `y[3]`。这就是 Rename 的典型用法：**在连接之前把维度名对齐**，让算子看到它期望的轴名。Rename 只换名字、不动数据：形状的长度一个不变，格子地址只换标签不换位置，求值只决定要不要重建张量——如果改名后维度顺序没变，甚至直接调用 `tensor.withType(renamedType)` 复用原张量，零拷贝。而「维度忽略」是另一件事：忽略意味着某个维度在匹配时被当作「任意」而不参与对齐约束，这条通道不走 Rename，而是表达式层对维度名的特殊记号。两者经常被放在一起说，但实现与后果完全不同，这页把它们分开讲。

## 一句话职责

`Rename` 把张量里指定的维度名换成新名字（支持一次改多个、按位置一一对应）；维度被忽略时该维不参与对齐约束。两者都只影响名字，不影响长度与值。

## 机制是什么

### 一个张量函数，三样字段

`Rename<NAMETYPE>` 继承 `PrimitiveTensorFunction<NAMETYPE>`，构造时收 `argument`（输入张量函数）、`fromDimensions`（旧名列表）、`toDimensions`（新名列表）。构造器对三个参数做 `Objects.requireNonNull`，要求 `fromDimensions` 非空、两个列表长度相等，不满足就抛「Rename from and to dimensions must be equal」。内部还有一份 `fromToMap`：用 `fromDimensions` 的每个元素作键、`toDimensions` 对位元素作值，建一个 `HashMap`。

### 类型推导：改名字、保长度

`type(context)` 把 `fromDimensions` 与 `toDimensions` 的每个名字先用 `context.resolveBinding` 解析，然后调 `TypeResolver.rename(argument.type(context), resolvedFrom, resolvedTo)`。后者把输入维度装进 `oldDims` 表，逐条取出旧名对应维度、`dim.withName(newName)` 生成新维度放进 `newDims`，未命名的维度原样保留。最后检查维度数没丢，丢了抛「Bad rename, lost some dimensions」。**值的类型完全不变**：`new TensorType(inputType.valueType(), newDims.values())`，只有维度名变了。

### 忽略维度不需要改类

「维度忽略」在 Vespa 里是另一条路：表达式或类型声明中的某个维度被标成「忽略」后，连接与合并的匹配逻辑会跳过这个名字。`Rename` 类本身没有 `ignore` 参数，也没有相应字段。所以「rename 能改维度名或把维度标为忽略」这句话要拆开看：改维度名是 `Rename`、`TypeResolver.rename` 这条线；忽略维度是声明层与类型层对维度名的特殊含义，二者不在一个类里。

### 求值：能复用就复用

`evaluate(context)` 先求输入张量、`TypeResolver.rename` 得到新类型，然后算 `toIndexes`：对输入类型的每个维度位置 i，取它的名字 `dimensionName`，从 `fromToMap` 查新名（没有改名就用原名），再用 `renamedType.indexOfDimension(newDimensionName)` 找出新类型里的位置。结果数组 `toIndexes[新位置] = i`。**`simpleRenameIsPossible(toIndexes)`** 检查这个数组是不是恒等排列：若所有 `toIndexes[i] == i`，维度顺序没变，就直接 `return tensor.withType(renamedType)` 复用原张量——只换一个类型对象，没有复制任何格子。否则建新 builder，对每个 `Tensor.Cell` 用 `cell.getKey().partialCopy(toIndexes)` 重排地址标签，再 `builder.cell(...)` 写入值。

### 为什么改名能免拷贝

免拷贝的条件是「维度顺序不变」。`toIndexes` 恒等意味着新类型的每个维度位置与旧类型的同位置名字换了但顺序照旧，比如 `x[3],y[2]` 的 `x` 改名 `z`：新类型是 `z[3],y[2]`，位置 0 的维度还是位置 0、位置 1 还是位置 1，数组是 `[0,1]`，直接 `withType` 即可。如果改完名后顺序变了（例如 `x` 改名后与 `y` 的名字撞车，TypeResolver 里 `oldDims` 与 `newDims` 的合并可能导致位置重排），`toIndexes` 不再恒等，就必须重建张量并重排地址。

<figure class="wiki-viz" data-viz="vespa-rename-flow-fork" data-kind="flow-chart" data-title="重命名后连接成功与失败的分叉图"></figure>

## 数据结构长什么样

### 三个列表与一份映射

| 对象 | 内容 | 用途 |
|---|---|---|
| `fromDimensions` | `List<String>` 旧维度名 | 构造期校验非空、与 `toDimensions` 等长 |
| `toDimensions` | `List<String>` 新维度名 | 同位置对应旧维度 |
| `fromToMap` | `Map<String,String>` | 求值时按旧名查新名 |
| `toIndexes` | `int[]` 长度 = 输入维度数 | 新位置 → 旧位置 的排列 |

`toIndexes` 是求值期临时构造的：对输入类型每个位置 i 找新名、再找新类型里的位置，把 `i` 填到 `toIndexes[新位置]` 里。这个数组就是 `partialCopy` 要用的索引图。`fromToMap` 在构造器里就建好：按 `fromDimensions` 的下标逐位配对，`map.put(from[i], to[i])`，所以改名点名的顺序会影响映射内容，但对每个给定的旧名只关心它映射到哪个新名。

### TypeResolver.rename 的中间表

`oldDims` 是 `Map<String,Dimension>`，按输入维度名存；逐条从 `from` 取旧名，找到就 `remove` 出来、`withName` 成新维度进 `newDims`，找不到就只打一条警告日志、跳过。最后把 `oldDims` 里没被改名的维度原样补进 `newDims`。结尾比 `inputType.dimensions().size()` 与 `newDims.size()`：不相等说明某次改名把两个维度撞进了同一名字（丢了一个），抛异常。

### TensorType 的维度不可变

`withName` 返回一个新的 `Dimension` 对象（名字换成新名，其余标签、尺寸照抄），原维度对象不动。所以 `rename` 产出的新 `TensorType` 是一份「同值类型 + 新维度对象集合」的新对象，旧的类型对象仍然可用、仍描述原张量。值类型字段直接沿用 `inputType.valueType()`，不经过 `largestOf` 或任何提升，因此 rename 对值类型零影响。

### 两个容易混的概念

- **重命名（rename）**：名字从 `x` 变 `y`，维度还是那一维、长度不变、标签集合不变。
- **忽略维度（ignored）**：维度名被标记成「任意都能匹配」，在 Join 的维度合并时它不参与相等性检查——本质上放宽约束，而不是换名字。

### 两个实际例子看清排列

例一：输入 `tensor<float>(x[2]):[1,2]`，`rename(a, x, y)`。输入维度位置 0 的名字是 `x`，`fromToMap` 查到新名 `y`，`renamedType.indexOfDimension("y")` 返回 0，于是 `toIndexes[0]=0`——恒等排列，`withType(y[2])` 复用。例二：输入 `tensor<float>(x[3],y[2])`，改名 `x→y`，新维度集合里只容得下一个 `y`，`newDims.size()` 比输入少一维，`TypeResolver.rename` 抛「Bad rename, lost some dimensions」；所以「改成与另一个已有维度同名」在 rename 里是非法操作，不是合并。

### 值的承载与零拷贝的含义

`Tensor` 接口的 `withType(TensorType)` 只更换类型引用、不重建内容：同一份底层格子数组与同一批 `TensorAddress` 被新类型对象重新解释。因为 rename 只改维度名，不改顺序（恒等排列时），新类型对象描述的就是同一份数据，复用完全安全。若改名造成维度位置重排，`toIndexes` 不再恒等，就必须走 `Tensor.Builder` 重建：对每个 `Tensor.Cell` 用 `cell.getKey().partialCopy(toIndexes)` 重排其地址标签，再写入值——重排的是标签位置，数值随地址一起搬，不会错位。

<figure class="wiki-viz" data-viz="vespa-rename-state-diff" data-kind="state-diff" data-title="改名与忽略两种处理后的维度表对比"></figure>

## 怎么实现的

### 第一步：构造时校验两个列表

`Rename(TensorFunction, List<String> from, List<String> to)` 先对三者 `requireNonNull`，若 `from.isEmpty()` 抛「from dimensions is empty, must rename at least one dimension」，若两个列表长度不等抛「Rename from and to dimensions must be equal」。通过后 `List.copyOf` 两份不可变副本、`fromToMap` 建映射。所以任何「改一个维度」的构造都至少要给一条 from/to 对。

### 第二步：解析绑定名

`type(context)` 用 `context.resolveBinding` 把每个维度名解析成实际名——维度名可以来自表达式里的变量绑定，不一定是字面量。解析完才进 `TypeResolver.rename`。

### 第三步：TypeResolver 里逐条改名

`TypeResolver.rename` 先判 `from.isEmpty()` 抛「Renaming no dimensions」、`from.size() != to.size()` 抛「Bad rename, from size ... != to.size ...」。然后建 `oldDims` 装输入全部维度，建 `newDims`；对每一对 `(from[i], to[i])`：旧名在 `oldDims` 里就 `remove` 它、用 `dim.withName(newName)` 造新维度放进 `newDims`；找不到旧名只打 `logger.log(Level.WARNING, "Renaming non-existing dimension ...")` 并跳过，不抛异常。

### 第四步：未改名维度原样保留

`oldDims` 剩下的就是没被点名的维度，循环 `for (var keep : oldDims.values()) newDims.put(keep.name(), keep)` 原样补进去。这样改一个维度不会影响别的维度。

### 第五步：碰撞导致丢维度时抛错

结尾 `inputType.dimensions().size() == newDims.size()` 为真才返回 `new TensorType(inputType.valueType(), newDims.values())`；不等就抛「Bad rename, lost some dimensions」。不等的原因是把两个不同旧名都改成了同一个新名，`newDims` 的键去重后少了一个维度。这条校验保证 rename 的结果维度数永远等于输入维度数。

### 第六步：evaluate 先改名类型

`evaluate` 调 `TypeResolver.rename(tensor.type(), fromDimensions, toDimensions)` 得 `renamedType`。与 `type()` 的区别是这里的 `fromDimensions` 与 `toDimensions` 是字段（构造时已解析过绑定），不再走 `context.resolveBinding`。

### 第七步：算 toIndexes 排列

建 `int[] toIndexes`，大小是输入维度数。对输入类型第 i 个维度 `dimensionName`，查 `fromToMap.getOrDefault(dimensionName, dimensionName)` 得新名，`renamedType.indexOfDimension(newDimensionName).get()` 找出新类型里的位置，把 `i` 写到该位置。所有 i 走完后 `toIndexes[新位置] = 旧位置`。

### 第八步：恒等就零拷贝

`simpleRenameIsPossible(toIndexes)` 遍历数组：任一 `toIndexes[i] != i` 就返回 false。全相等时 `return tensor.withType(renamedType)`——只换一个类型引用。大多数「改单个维度名、不撞名」的情况走这里，代价近乎为零。

### 第九步：不恒等就重建张量

若存在位置变化，用 `Tensor.Builder.of(renamedType)` 建新 builder，对每个 `Tensor.Cell` 用 `cell.getKey().partialCopy(toIndexes)` 重排地址标签，再 `builder.cell(...)` 写入值。这一步把每格的地址按排列重新映射，旧地址的标签顺序变成新类型顺序。有构造器或类型校验失败时抛异常，不会产出半成品。

### 第十步：值类型从不被改

`TypeResolver.rename` 的返回语句是 `new TensorType(inputType.valueType(), newDims.values())`——值类型直接取输入的值类型，不做任何 `largestOf` 提升。这与 `Map` 会抬到 float 不同：rename 不碰值，只碰类型里的维度名。

<figure class="wiki-viz" data-viz="vespa-rename-downstream-relate" data-kind="graph-relate" data-title="重命名算子到下游表达式接口的衔接关系图"></figure>

### 跳过旧名之后会发生什么

`TypeResolver.rename` 里 `oldDims` 不含 `from` 中某个名字时，只 `logger.log(Level.WARNING, "Renaming non-existing dimension ...")` 然后跳过，不抛异常。结果就是该对 from/to 没生效——新名也没加进来、旧名仍留在 `oldDims` 里、事后原样补回 `newDims`。这一点和构造器里对 `from` 长度的硬校验不同：构造只保证「至少给一对、长度对齐」，不保证旧名一定在输入类型里；所以重命名一个不存在的维度不会报错，只会有一条日志。

### val 值与地址一起搬

非恒等重建时，每格的 `Tensor.Cell` 带着它自己的 `TensorAddress` 与值一起被遍历：`cell.getKey().partialCopy(toIndexes)` 生成重排后的新地址，`cell.getValue()` 原样作为新值写进 builder。所以即使标签位置变了，每格的值跟着它所属的那一维标签走，不会出现「值错位到另一维度」的 bug。builder 按 `renamedType` 分配，维度长度与原来一一对应（改名不改长度），只是名字与顺序按 `toIndexes` 摆。

### 重命名的边界情形

只有一个维度时，改名仍是合法路径：输入 `x[2]` 改 `z`，`newDims` 只有 `z[2]`，维度数保持，返回新类型。传入的 `from` 与 `to` 等长且非空由构造器保证，所以「改一个维度」是最小合法单元；多条同时改时，`fromToMap` 逐位配对，`toIndexes` 依赖每个旧名查到的唯一新名——若两条旧名映射到同一新名，就会丢维抛错。

## 一次操作里数据怎么变

拿 `a = tensor<float>(x[2]):[1,2]`、`b = tensor<float>(y[3]):[10,20,30]` 走一遍「改对齐再连接」。

1. **连接前的形状**：a 是 `x[2]`、b 是 `y[3]`；直接 `join(a, b, f)` 得 `x[2],y[3]` 六格——维度名互不相交，按笛卡尔积展开。
2. **构造 rename**：`new Rename<>(a, "x", "y")`，from=[x]、to=[y]，映射 `{x -> y}`。
3. **类型推导**：`TypeResolver.rename(x[2], [x], [y])` 把 x 换成 y，得 `y[2]`；未改名维度保留，值类型仍是 float。
4. **求值**：`evaluate` 算 `toIndexes`——输入只一维，位置 0 的新名是 y，新类型里 y 在位置 0，所以 `toIndexes=[0]`。
5. **零拷贝判断**：`[0]` 是恒等，`simpleRenameIsPossible` 返回 true，直接 `tensor.withType(y[2])` 复用原张量。
6. **连接**：`join(改名后的 a, b, f)` 现在两个张量都有 y 维，按同维逐标签配对，结果 `y[2]`——不再是六格。
7. **改一个名字的结果**：若把 a 的 `x` 改名 `z` 而不是 `y`，仍是 `x[2]` → `z[3]` 的同构改名，连接还是六格——改名必须**改成对方已有的名字**才能让配对发生。

### 重名冲突的后果

如果 a 是 `x[3],y[2]`，把 `x` 改名 `y`，则 `newDims` 里 `y` 会出现两次、哈希表键去重后少一维，`TypeResolver.rename` 末尾的 `inputType.dimensions().size() == newDims.size()` 不成立，抛「Bad rename, lost some dimensions」。所以**不能把维度改成另一个已存在的维度名**——rename 不合并维度，只拒绝这种会导致维度丢失的改名。

### 非恒等排列的重建

当 rename 造成维度顺序变化时 `toIndexes` 不是恒等，走 builder 重建：新地址由 `partialCopy(toIndexes)` 生成，标签位置按排列重排。这时虽然地址顺序变了，但**每格的值与它所在的那一维的标签**的对应没有错位——这是遍历 `cellIterator` 时每格带着自己的地址一起被重排的结果。重建的开销与输入非缺值格数成正比：每格要生成一个新地址对象再写进 builder，所以能走零拷贝的改名宁可让它保持恒等。

### 同一条流水线上的数值怎么活

改名的全过程中，每一格的数值 `Double` 从输入带到输出：恒等路径下直接复用同一个张量对象，值自然不变；重建路径下 `cell.getValue()` 原样写进 builder。类型对象也一路沿用输入的值类型，没有被替换。于是「改名」在数据层面可以看成一次只换标签的重新标注：左边是原来的 `(x0,1)、(x1,2)`，右边是改名后的 `(y0,1)、(y1,2)`，格子数、值、值类型三项逐一相同，唯独维度名从 x 变 y。下游表达式读到的是改名后的 `y[2]`，按同名维度与另一张 `y[3]` 张量逐标签配对，连接结果不再是异名展开的六格。

## 关键取舍

**零拷贝复用 vs 兼容非恒等顺序。** 改名不改顺序时 `tensor.withType(renamedType)` 直接返回原张量，几乎零成本；顺序变了才重建。代价是这条快速路径要求 `toIndexes` 恒等，而多数实际改名（改单个、不重名）正好满足，所以常见用法很便宜。

**严格保维度数 vs 容忍重名。** `TypeResolver.rename` 结尾对维度数做相等检查，重名直接拒绝。好处是结果不会悄悄少一个维度；代价是不能拿 rename 当「合并同名维」的捷径——那得用 Join 或别的手段。

**只改名字 vs 忽略维度。** rename 是名字对齐：名字变了但约束还在，连接要求两边名字真的相等；忽略维度是把约束放松（不参与匹配），走的是声明层另一条路。把两者混为一谈会误以为「忽略」是改名字的变体。

**值类型不变 vs Map 的抬升。** rename 完全不改值类型，输入 `int8` 映射学出来的仍是 `int8`；Map 会抬到 float。两者定位不同：一个动名字、一个动数值。

## 边界与常见误解

- **以为 rename 能删维度**：不能。`TypeResolver.rename` 结尾就查维度数是否相等，删维度要走 `Reduce`。
- **以为把 `x` 改名为已存在的 `y` 会合并两维**：不会，重名让 `newDims` 少一维，`rename` 抛「Bad rename, lost some dimensions」。
- **以为改名字会重排或改值**：值类型与值都不变；只要维度顺序不变，连张量对象都复用（`withType`）。
- **以为改一个不存在的维度会报错**：`TypeResolver.rename` 对找不到的旧名只打 `WARNING` 并跳过，不抛异常。
- **以为 `Rename` 能「忽略」维度**：类里没有 ignore 参数；忽略维度是声明与匹配层的概念，Rename 只负责改名。
- **以为忽略就是改名**：忽略是直接不参与匹配的相等检查、放宽约束；改名是换名字、约束仍在。两者在实现与后果上都不相同。
- **以为改名的零拷贝对所有改名都生效**：只有 `toIndexes` 恒等（维度顺序不变）才走 `withType`，否则仍需重建张量重排地址。
- **以为改名会检查旧名也确实存在**：旧名不在 `oldDims` 时只打警告并跳过，不抛异常；只有结构性问题（空 from、长度不等、丢维）才抛。
- **以为改名字会改动数值格**：`evaluate` 恒等路径复用原张量，重建路径也只是 `partialCopy` 重排标签，`cell.getValue()` 原样写回。
- **以为 rename 会重排或改值**：值类型与值都不变；只要维度顺序不变，连张量对象都复用（`withType`）。
- **以为改一个不存在的维度会报错**：`TypeResolver.rename` 对找不到的旧名只打 `WARNING` 并跳过，不抛异常。
- **以为 rename 会把维度名一起重建进值**：值里不带维度名，只带格子与地址编排；改名只作用于类型对象与地址标签。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Rename.java` | `Rename`、`fromToMap` | 构造校验、字段与旧名到新名的映射 |
| `vespajlib/src/main/java/com/yahoo/tensor/functions/Rename.java` | `evaluate`、`simpleRenameIsPossible` | 算排列、零拷贝判断、必要时重建 |
| `vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java` | `rename`、`withName` | 维度改名与保维度数校验 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `partialCopy` | 非恒等时按排列重排地址标签 |
| `vespajlib/src/main/java/com/yahoo/tensor/Tensor.java` | `withType` | 恒等排列下复用张量只换类型 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：rename 表达式的写法与维度对齐语义。
- [Vespa 源码：Rename.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/functions/Rename.java)：重命名算子与零拷贝路径。
- [Vespa 源码：TypeResolver.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TypeResolver.java)：`rename` 的维度改名与丢维校验。

## 与主核 / AI 的关系

Rename 的「只改名字、不碰数据」是张量对齐里最省成本的一档，三点启示：

1. **名字对齐先于配对**。两个张量连接能否按标签配对，取决于维度名是否真相等；改名是最便宜的预对齐手段。给 agent 设计多源合并接口时，把「改维度名」做成独立一步，别和合并混在一起，便于定位对不上的轴。
2. **零拷贝是顺序不变的直接后果**。维度顺序没变就能复用原张量，这提示我们让变换「能不改数据就不改数据」。给 agent 做结构变换时，能用元数据改写的就别重建整份数据。
3. **忽略维度是另一条通道**。忽略不等于改名，它放宽匹配约束，而改名的约束仍在。给 agent 做对齐规则时把二者分开建模，别让「忽略一个轴」被误实现成「改个名碰运气」。