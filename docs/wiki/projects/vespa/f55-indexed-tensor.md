---
project: vespa
feature: indexed-tensor
title: IndexedTensor：稠密张量的格子数组存储
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java
    symbols: [IndexedTensor, standard value order, cellIterator, valueIterator, subspaceIterator, get, getFloat, getAsDouble, has, get(long, toValueIndex, productOfDimensionsAfter, shape, cells, withType, remove, throwOnIncompatibleType, DirectIndexedAddress, directAddress, Builder, of, BoundBuilder, UnboundBuilder, dimensionSizes, cell, cellByDirectIndex, Indexes, SubspaceIterator, LazyCell]
  - path: vespajlib/src/main/java/com/yahoo/tensor/DimensionSizes.java
    symbols: [DimensionSizes, sizes, productOfSizesFromHereOn, totalSize, size, dimensions, productOfDimensionsAfter, of, Builder, set, add, build]
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedDoubleTensor.java
    symbols: [IndexedDoubleTensor, values, size, sizeAsInt, get, getFloat, withType, BoundDoubleBuilder, cell, cellByDirectIndex, build]
  - path: vespajlib/src/main/java/com/yahoo/tensor/serialization/TypedBinaryFormat.java
    symbols: [TypedBinaryFormat, encode, decode, getFormatEncoder, DenseBinaryFormat, DENSE_BINARY_FORMAT_WITH_CELLTYPE, hasIndexedDimensions]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h
    symbols: [DenseTensorAttribute, DenseTensorStore, extract_cells_ref, get_vector]
---

# IndexedTensor：稠密张量的格子数组存储

## 先讲个场景

你在排序表达式里声明一个稠密向量 `tensor<float>(x[3])`，写入三个值 1、2、3；再声明一个二维张量 `tensor<float>(x[2],y[3])`，按行优先写入六个数。这两样东西在 Java 侧都不是「数组的数组」，而是一个 `IndexedTensor`：一块连续格子，加上一份描述维度名与维度长度的 `TensorType` 和一份 `DimensionSizes`。取 `x=1,y=2` 那一格，不是走两层引用，而是按 `y` 的步长 1、`x` 的步长 3 折成一个下标 `1×3+2=5`，直接读第 5 格。这套布局还带一条「标准值顺序」约定：维度按名字字母序排，最右维度先变，所以值的排列不依赖你声明维度时的书写顺序。写完之后，`TypedBinaryFormat` 把它编成带类型头的字节流，C++ 侧 `DenseTensorAttribute` 按同一类型把格子装进属性列，供 HNSW 近邻索引按向量读取。这一页拆的就是这条链的第一段：稠密张量怎么在内存里排格子、地址怎么折下标、写入怎么一次只动一格、以及它序列化和落到 C++ 之间发生了什么。读懂它，才能理解为什么向量能原地更新而不用重排整列，也才能理解什么场景必须改用 mapped 标签的稀疏张量。

## 一句话职责

`IndexedTensor` 是所有维度都定长（indexed）的张量实现：格子按标准顺序摊平进一个一维数组，维度信息只活在类型与尺寸对象里，取值靠地址乘加折成下标。

## 机制是什么

### 抽象基类加两份元数据

`IndexedTensor` 是抽象类，只有两个字段：`TensorType type` 描述「有哪些维度、叫什么、值类型是什么」，`DimensionSizes dimensionSizes` 描述「每个维度多长」。构造函数是包级可见的，接受这两个对象。真正装值的是子类：`IndexedDoubleTensor` 持一个 `double[] values`，`IndexedFloatTensor` 等持 `float[]`。这个分层的意义在于：**存储布局与值类型解耦**。所有下标换算、迭代器、类型改写都在基类里写一遍，子类只负责「一块数组 + 怎么读一格」。所以换元素类型不改寻址逻辑，这也是 `Builder.of` 能按 `Value` 分派到不同具体 builder 的前提。

### 标准值顺序

类注释写得很清楚：格子按递增下标排列，**右侧维度先于左侧维度递增，维度按名字字母序排**。 consequence 是值的顺序与维度书写顺序无关——`tensor(x[2],y[3])` 与 `tensor(y[3],x[2])` 有相同的格子序列。这条约定贯穿 `cellIterator`、`valueIterator`、`cells`、`toString` 与序列化：大家都按同一顺序走，才不会出现「写进去是一个序、读出来是另一个序」。最右维度的值相邻，是这条约定最重要的物理后果——向量内积、逐元素相加这类操作按最右维连续扫，缓存友好。

### 步长如何预计算

`DimensionSizes` 构造时做一件关键的事：从右往左扫 `sizes` 数组，把「从此处往后的尺寸乘积」记进 `productOfSizesFromHereOn`，同时累出 `totalSize`。于是 `productOfDimensionsAfter(i)` 是 O(1) 查表，而不是每次循环乘一遍。以 `x[2],y[3],z[4]` 为例：右起 `z` 步长 1、`y` 步长 4、`x` 步长 12，`totalSize=24`。取一格只需三个乘加。这个数组是「稠密张量为什么快」的答案：地址换算没有循环中的分支，也没有指针追逐。

### 地址到下标的两条路径

`toValueIndex(long[] indexes, DimensionSizes sizes)` 处理整数索引数组，`toValueIndex(TensorAddress address, DimensionSizes sizes, TensorType type)` 处理带类型标签的地址。两者核心都是 `valueIndex += productOfDimensionsAfter(i) * 第 i 位索引`，越界抛 `IllegalArgumentException`。第一条路径对 0 维直接返回 0、对 1 维直接返回唯一索引（注释写着 "for speed"），跳过循环。第二条路径还负责把字符串标签经 `numericLabel` 转成数值——非数值标签是负数，`get(TensorAddress)` 遇到负下标返回 0.0，`has` 返回 false。

### 读取的三种语义

`get(long... indexes)` 与 `get(long valueIndex)` 是严格读：越界抛异常。`get(TensorAddress)` 与 `getAsDouble(TensorAddress)` 是宽容读：捕获越界异常，返回 0.0 或 null。三者的区别是刻意的——表达式求值里对可能缺失的格子要拿 0.0 继续算，而内部迭代知道自己走的是合法下标，可以用严格版本省掉异常开销。`has(TensorAddress)` 再补一个存在性判定：负下标为假，下标小于 `size()` 为真。

### 序列化与跨端落点

`TypedBinaryFormat.getFormatEncoder` 看张量「是否有 indexed 维度」决定编码器：全 indexed 的双精度走 `DENSE_BINARY_FORMAT_TYPE=2`，非 double 值类型走 `DENSE_BINARY_FORMAT_WITH_CELLTYPE=6`（前面先写元素类型字节）。编码格式码、值类型、维度信息，再按标准顺序写格子。C++ 侧 `DenseTensorAttribute` 把每行张量存进 `DenseTensorStore`，`extract_cells_ref` 与 `get_vector` 把格子暴露给近邻索引。字节里的类型头服务 Java 侧的自描述；C++ 侧的类型来自 schema 配置，两边靠同一个类型字符串对齐。

### 为什么这套布局值得单独成页

稠密张量看似只是「一块数组」，但它同时约束了四件事，任何一件出错都会让整条检索链错位。第一，格子的物理顺序必须与标准值顺序一致，否则 `valueIterator` 读出的序列与写入时的语义对不上，向量内积算的是错的两两配对。第二，步长表必须与类型声明同步，`DimensionSizes` 一变，同一个下标就指向不同格子。第三，序列化的编码格式码必须让读端选对解码器，否则字节被按错误的元素宽度切开。第四，C++ 属性列的类型必须与 Java 侧声明一致，否则每行宽度错位。这四道约束分散在基类、尺寸对象、编码器与属性列里，靠同一个类型字符串串起来。理解它们之间的依赖，才能解释「为什么改一个维度长度必须重建整列属性、而不是覆盖写几个格子」——这正是稠密存储用空间换速度之后必须付的维护代价。

<figure class="wiki-viz" data-viz="vespa-indextensor-cell-layout" data-kind="struct-layout" data-title="稠密索引张量按行优先排平的一维格子数组布局"></figure>

## 数据结构长什么样

### 基类持有的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `type` | `TensorType` | 声明的张量类型，决定维度顺序与值类型 |
| `dimensionSizes` | `DimensionSizes` | 每维实际长度，决定步长与格数 |
| `values`（子类） | `double[]` / `float[]` | 连续格子，长度等于 `totalSize()` |

`type` 是「规定和可能抽象的类型」——注释里写它可以是 abstract 类型（含 unbound 维度）的实例规定；`dimensionSizes` 才是这份张量的实际形状。`shape()` 就是把 `dimensionSizes` 逐维拷成 `long[]` 返回。`withType(TensorType)` 先 `throwOnIncompatibleType` 判 `isRenamableTo`，通过则构造一个共享同一 `values` 数组、只换类型对象的新张量——重命名维度不改底层数据。

### DimensionSizes 的内部数组

`DimensionSizes` 有三个 `final` 字段：`sizes`（每维长度）、`productOfSizesFromHereOn`（每维步长）、`totalSize`（总格数）。构造器把 builder 的 `sizes` 数组拿过来后立即把 builder 里的引用置 null，防止 builder 继续修改同一数组——这是一次性转移，不是复制。步长数组从右往左算：最后一个维度步长 1，左邻步长乘上右邻的长度。`of(TensorType)` 要求所有维度都是 `indexedBound`，否则抛「contains dimensions without a size」——这正是「稠密张量的前提是所有维度定长」在类型层的表达。

### Builder 的三条造法

`Builder.of(type)` 先看 `BoundBuilder.dimensionSizesOf(type)` 能否从类型取出全部定长维度：能就造 `BoundBuilder`，否则造 `UnboundBuilder`。`Builder.of(type, float[]/double[])` 用现成值数组直接填充；`Builder.of(type, DimensionSizes)` 走值类型分派到 `IndexedDoubleTensor.BoundDoubleBuilder` 或 `IndexedFloatTensor.BoundFloatBuilder`。`validateSizes` 检查值向量长度是否等于尺寸乘积，`validate` 检查尺寸维度数是否与类型一致、声明长度的维度不能被实际尺寸超过。构造路径把这些校验集中在建 builder 时，写入路径就只管写。

### BoundBuilder 直接写数组

`BoundBuilder` 尺寸已知，构造时就能分配 `values = new double[(int)sizes.totalSize()]`。`BoundDoubleBuilder.cell(value, indexes)` 一行 `values[(int)toValueIndex(indexes, sizes())] = value`——按坐标算下标、原地写。`cell(TensorAddress, value)` 同理走地址版 `toValueIndex`。`cellByDirectIndex(index, value)` 连换算都省了，直接按下标写，越界时包装成带类型说明的 `IllegalArgumentException`。`build()` 造出张量后把 `values` 置 null，杜绝构建后继续改动——这是不可变性的边界：builder 用完即废，张量一旦建成就没人能再从 builder 侧改它。

### UnboundBuilder 的嵌套 List

类型里带 `indexedUnbound` 维度时无法预知尺寸，`UnboundBuilder` 用一个 `List<Object> firstDimension` 暂存：每个元素要么是该维的子 `List`，要么是 `Double` 值。`cell(value, indexes)` 按索引路径逐层 `ensureCapacity` 补 null、造子列表，最后在末位 set 值。`build()` 先 `findDimensionSizes` 递归确认每层长度一致（不一致抛「Missing values in dimension」），再按尺寸乘积分配 `double[]`，`fillValues` 递归写进去，缺值由 `nullAsZero` 当 0。这条路径用「先攒嵌套表、再一次性摊平」换取对不定长维度的支持，代价是一次递归与更多临时对象。

### 迭代器家族

`cellIterator()` 返回 `CellIterator`，`valueIterator()` 返回 `ValueIterator`，两者内部都持一个 `Indexes`，按标准顺序推进。`cellIterator(PartialAddress, DimensionSizes)` 返回 `SubspaceIterator`：先按部分地址把已指定的维度固定成 `startAddress`，未指定的维度收进 `iterateDimensions`，只在子空间里遍历。`subspaceIterator(Set<String> dimensions, DimensionSizes sizes)` 返回 `SuperspaceIterator` 套 `SubspaceIterator`：外层遍历指定的「超空间」维度组合，内层遍历剩余维度。`Indexes.of` 按遍历维度数量分派到 `EmptyIndexes` / `SingleValueIndexes` / `SingleDimensionIndexes` / `MultiDimensionIndexes` / `EqualSizeMultiDimensionIndexes`——常见路径都不走通用多维循环。`LazyCell` 复用同一个 cell 对象，只在 `getValue` 时从当前下标读数组，避免每格分配一个 `Cell`。

### 不可移除与类型兼容

`remove(Set<TensorAddress>)` 直接抛「Remove is not supported for indexed tensors」——稠密张量没有「删一格」的概念，每格都有值，删除等于写 0 或换稀疏表示。`throwOnIncompatibleType` 用 `isRenamableTo` 判类型兼容，只允许换名不允许换形。这两条一起把 `IndexedTensor` 钉死成「形状固定、格子全在、可按类型视图重命名」的存储。

<figure class="wiki-viz" data-viz="vespa-indextensor-address-machine" data-kind="step-machine" data-title="按张量地址逐格读写稠密数组的推进过程"></figure>

## 怎么实现的

### 第一步：从类型算出尺寸与步长

构造 `IndexedTensor` 时，`DimensionSizes` 已经算好。`DimensionSizes` 的构造器从右往左遍历：`productOfSizesFromHereOn[last]=1`，然后 `product *= sizes[i]` 往前推进。`totalSize` 就是循环结束时的乘积。这一步把「每维多长」变成「每维步长」，后面每次取值都查这张表。以 `x[2],y[3]` 为例，`productOfSizesFromHereOn` 是 `[3,1]`，`totalSize=6`。注意 `DimensionSizes.of(TensorType)` 只接受 `indexedBound` 维度——只要有 `mapped` 或 `indexedUnbound`，就不能用这张表，必须走键值式或先定尺寸。

### 第二步：整数索引折成一维下标

`toValueIndex(long[] indexes, DimensionSizes sizes)` 先做两个快速返回：0 维返回 0，1 维直接返回 `indexes[0]`。多维才进循环：逐维检查 `indexes[i] < sizes.size(i)`，否则抛带索引数组的异常；然后 `valueIndex += sizes.productOfDimensionsAfter(i) * indexes[i]`。取 `x=1,y=2`：第一维 `1×3=3`，第二维 `2×1=2`，合计 5。这条路径用于内部迭代器和已知合法下标的快速读，没有类型对象的参与。

### 第三步：带标签地址折下标

`toValueIndex(TensorAddress address, DimensionSizes sizes, TensorType type)` 的循环按 `address.size()` 走，逐位 `address.numericLabel(i)`。字符串标签经 `Label.asNumeric()` 变成负数枚举值，代表「非数值标签」；负数下标在 `get(TensorAddress)` 里直接返回 0.0。越界异常的消息带上整个地址与类型，方便定位是哪个维度写错。两条 `toValueIndex` 重载共享同一套步长逻辑，只是一条的索引来自 `long[]`，另一条来自标签列表。

### 第四步：严格读与宽容读分开

`get(long... indexes)` 把索引折成下标后调抽象方法 `get(long valueIndex)`——子类直接读数组，越界由数组访问或前置校验抛异常。`get(TensorAddress)` 走宽容路径：`try` 折下标，负下标返回 0.0，其余调 `get(index)`；`catch (IllegalArgumentException)` 也返回 0.0。`getAsDouble(TensorAddress)` 类似但返回 `Double` 对象，额外检查 `size() <= index` 返回 null。`has` 用同一换算判存在。这四种读法刻意分开：表达式求值需要「缺失当 0」，而内部迭代需要「越界立刻暴露」，一个基类同时提供两种语义，调用方按场景选。

### 第五步：BoundBuilder 的原地写

`BoundDoubleBuilder.cell(double value, long... indexes)` 把坐标交给 `toValueIndex`，结果直接写进 `values`。一次写入只改一个数组元素，不动维度信息、不搬其他格子、不重新分配。`cell(TensorAddress, value)` 是同一操作的带标签版本。`cellByDirectIndex(index, value)` 连换算都跳过——调用方若已知直接下标（比如从 `DirectIndexedAddress` 拿到），写入就是一次数组存。这就是「向量能原地更新而不重排整列」的全部机制：格子与下标一一对应，改一格就是改一个数组槽。

### 第六步：UnboundBuilder 的攒表与摊平

类型含未定长维度时，`BoundBuilder.dimensionSizesOf` 取不到尺寸，走 `UnboundBuilder`。`cell(value, indexes)` 沿索引路径逐层 `ensureCapacity`：列表不够长就填 null 补到目标下标，非末层遇到 null 就造子 `List`，末层 set 值。`build()` 调 `findDimensionSizes` 递归确认每层长度一致，不一致抛「Missing values in dimension」——这是「稠密必须填满」在建表期的校验。随后分配 `double[totalSize]`，`fillValues` 递归写入，offset 按 `productOfDimensionsAfter(currentDimensionIndex) * i` 累加，缺值 `nullAsZero` 当 0。攒表期允许乱序写，摊平期才落到连续数组。

### 第七步：尺寸与值的校验闸

`Builder.of(type, DimensionSizes sizes, double[] values)` 路径里，`validateSizes` 比对 `values.length` 与 `sizes.totalSize()`，不等抛「Invalid size of supplied value vector」。`validate(type, sizes)` 比对 `sizes.dimensions()` 与 `type.dimensions().size()`，并对每个声明了 `size()` 的维度检查实际尺寸不超过声明值——注意是「不超过」而不是「等于」，允许实际数据比声明的最佳情况短。这两道闸在建 builder 时跑一次，之后写入路径不再重复校验，换取热路径的低开销。

### 第八步：迭代器按标准顺序推进

`CellIterator` 持 `Indexes.of(dimensionSizes, dimensionSizes, size())`，`next()` 从当前下标读值并让 `indexes.next()` 推进。`MultiDimensionIndexes.next()` 从最右的遍历维度开始加一，碰到该维末尾就进位到左邻——正是「右侧先增」。`SingleDimensionIndexes` 只在一个维度上走，`sourceStep` 与 `iterationStep` 分别是源尺寸与迭代尺寸的步长，允许「只遍历原张量的一部分」（比如迭代尺寸比源尺寸小）。`EqualSizeMultiDimensionIndexes` 缓存上次算出的源下标，源与迭代尺寸相同时省掉重算。

### 第九步：子空间迭代与部分地址

`cellIterator(PartialAddress partialAddress, DimensionSizes iterationSizes)` 按部分地址固定若干维度：对每个维度 `partialAddress.numericLabel(维度名)`，非负就把该维写成 `startAddress[i]`，负数就把该维加进 `iterateDimensions`。`SubspaceIterator` 用这份 `iterateDimensions` 造 `Indexes`，只在关心的维度上走，其余维度固定。这是 f54 里部分地址「圈出子空间」在稠密张量侧的落地：部分地址负责锁定坐标，子空间迭代器负责在该块里逐格取值。

### 第十步：超空间迭代

`subspaceIterator(Set<String> dimensions, DimensionSizes sizes)` 造 `SuperspaceIterator`。它把指定维度分成外层 `superdimensionIndexes` 与内层 `subdimensionIndexes`：外层按 `SuperspaceIterator` 的 `superindexes` 推进，每个外层组合造一个 `SubspaceIterator` 遍历剩余维度。这支撑「按某几维分组、组内逐格」的求值模式——比如先按 category 分组，再在每个 category 下遍历 indexed 向量。注意维度顺序按字母序处理，与标准值顺序一致。

### 第十一步：cells 输出与零维特例

`cells()` 把全部格子导出成 `Map<TensorAddress, Double>`。零维张量直接 `Map.of(TensorAddress.of(), get(0))`——一个标量格，地址为空。非零维则造 `Indexes`，循环 `size()` 次：`indexes.next()` 推进，`indexes.toAddress()` 取当前地址，`get(i)` 取当前值，塞进 `ImmutableMap.Builder`。`toString` 系列也走 `Indexes` 与 `indexedBlockToString`，按标准顺序把值拼成文本，超过上限用省略标记。输出格式与内部顺序同源，不会错位。

### 第十二步：withType 换视图不换数据

`withType(TensorType type)` 先 `throwOnIncompatibleType`：`this.type().isRenamableTo(type)` 为假就抛「Types are not compatible」。通过则 `new IndexedDoubleTensor(type, dimensionSizes(), values)`——共享同一 `values` 数组，只换类型对象。所以给张量维度改名是零拷贝的：底层格子不动，只是换了一副解释它的类型眼镜。反过来，改尺寸或改值类型都不允许走这条路，因为那会改变下标换算或数组语义。

### 第十三步：序列化选中稠密编码器

`TypedBinaryFormat.getFormatEncoder` 看 `tensor.type().hasMappedDimensions()` 与 `hasIndexedDimensions()`：全 indexed 且值类型是 double 时选格式码 2（`DENSE_BINARY_FORMAT_TYPE`），非 double 时选 6（`DENSE_BINARY_FORMAT_WITH_CELLTYPE`）并先写元素类型字节。编码器再按维度信息写尺寸、按标准顺序写格子。`decode` 读格式码分派回 `DenseBinaryFormat`，可选的 `type` 参数让调用方传期望类型做校验或留空让字节自带的类型说话。这条链把「维度乘积决定格数」从内存延伸到字节流：读字节时先读到维度与长度，才知道后面跟多少个值。

### 第十四步：落到 C++ 属性列

Java 侧编出的字节流转到内容节点后，`DenseTensorAttribute` 按 schema 声明的 `ValueType` 建 `DenseTensorStore`。每篇文档占 `totalSize` 个格子，`extract_cells_ref(docId)` 返回 `TypedCells`，`get_vector(docid, subspace)` 把向量交给 HNSW 近邻索引。C++ 侧不从字节头读类型——类型来自 schema 的 `ValueType::from_spec`，与 Java 侧靠同一个类型字符串对齐。一旦 schema 的维度长度改了而属性列没重建，每行宽度就变了，旧 ref 读出的格子会错位。这正是「类型既是写入契约也是存储布局依据」的直接后果。

### 它不解决什么

它不处理 mapped 维度（那是 `MixedTensor` 与键值存储的事）、不删格子（`remove` 直接抛）、不校验类型兼容的细节（只做 `isRenamableTo` 一层）、不做连接或归约（那是 `Join` / `Reduce` 的事）。它只把「全定长维度的张量」高效地存成一块连续格子，并提供按地址读写与遍历。

### 上下游是谁

- **上游**：`TensorType` / `DimensionSizes` 定形状，`Builder.of` 按值类型分派具体 builder，喂入端 `TensorFieldValue` 提供待序列化的张量。
- **消费**：`IndexedTensor` 的迭代器供 `Join` / `Reduce` 求值，`TypedBinaryFormat` 把它编码成字节，`DenseTensorAttribute` 把它装进属性列供近邻索引读取。

<figure class="wiki-viz" data-viz="vespa-indextensor-space-scale" data-kind="space-scale" data-title="维度乘积决定格子数与存储占用的比例图"></figure>

## 一次操作里数据怎么变

看 `tensor<float>(x[2],y[3])` 从建 builder 到写入、读取、再到序列化的状态流动。

1. **建 builder**：`Builder.of(type)` 发现 x[2]、y[3] 都定长，`BoundBuilder.dimensionSizesOf(type)` 返回 `DimensionSizes{[2,3]}`，走 `BoundDoubleBuilder`，分配 `double[6]`。
2. **写第一格**：`cell(1.0, 0, 0)` → `toValueIndex([0,0])` 得 0 → `values[0]=1.0`。只动一格，维度信息不变。
3. **写末格**：`cell(6.0, 1, 2)` → `1×3+2=5` → `values[5]=6.0`。中间四格仍是 0，但不会因此重排。
4. **建张量**：`build()` 造 `IndexedDoubleTensor(type, sizes, values)`，随后 builder 的 `values` 置 null，写入通道关闭。
5. **按地址读**：`get(TensorAddress.of(1,2))` → `toValueIndex` 折出 5 → `get(5)` 返回 6.0。
6. **宽容读缺失**：`get(TensorAddress.ofLabels("x"))` 里标签是字符串，`numericLabel(0)` 为负 → 返回 0.0，不抛异常。
7. **迭代**：`valueIterator()` 持 `Indexes`，按 0..5 顺序依次吐出六个值，最右维 y 先变。
8. **子空间**：`cellIterator(partialAddress(x=1), sizes)` 固定 x=1，只在 y=0..2 上走三个格子。
9. **序列化**：`TypedBinaryFormat.encode` 选 DENSE 编码器，写格式码、维度 x[2]/y[3]，再按 0..5 写六个 double。
10. **C++ 装载**：`DenseTensorAttribute` 按 schema 的 `tensor<float>(x[2],y[3])` 建 `DenseTensorStore`，`get_vector` 把这六格交给近邻索引。

若把维度换成 `tensor<float>(x[10000],y[10000])`，格子数是 1 亿——哪怕只写两个非零值，也得为 1 亿个 double 分配 800 MB。这就是维度乘积直接决定占用的代价：稠密存储用空间换寻址速度，稀疏数据填进去全是零，这时正确的选择是带 mapped 标签的 `MixedTensor`。

### 为什么更新不用重排整列

从 `BoundDoubleBuilder.cell` 的实现看，一次写入只有一个数组下标计算加一次数组存。没有链表插入、没有 B 树分裂、没有整列搬移。代价是形状必须预先定死——`DimensionSizes` 一旦建成就不可变，`totalSize` 也定死。这是「用不可变形状换原地更新」的交换。

把这十步从头走一遍，能看清数据形态的两次跃迁。前四步是 Java 侧的「攒格子」：`double[]` 从初值被逐个写成目标值，builder 建完即废弃，数组随张量一起被冻结。中间四步是「读格子」：严格读、宽容读、顺序迭代、子空间迭代各有各的入口，但都汇到同一张步长表与同一个数组。最后两步是「搬格子」：`TypedBinaryFormat` 按标准顺序把六个数写进字节流，C++ 侧再按同一形状把它们放回属性列。三次加工用的是同一份维度声明——`x[2],y[3]` 在类型对象里、在尺寸数组里、在字节头里、在 C++ 的 `ValueType` 里各有一份拷贝，靠内容一致而不是靠引用共享对齐。任何一份被单独改动，都会在下一次下标换算或类型校验时暴露出来，这正是这套布局把「维度当原子契约」贯彻到每一层的体现。

### 为什么零维张量也能存

`toValueIndex` 对 0 维返回 0，`cells()` 对 0 维返回单元素 map，`BoundBuilder` 对零索引 `cell(value)` 直接 `firstDimension = List.of(value)`。零维张量（标量）在稠密存储里就是一个长度 1 的数组，没有特殊分支散落在各处，而是被几条快速返回统一处理。

## 关键取舍

**连续数组 vs 键值映射。** 全 indexed 维度折成一维下标最快，代价是维度必须定长、稀疏数据浪费空间；带 mapped 维度走键值寻址，省空间但每次访问要查表。`IndexedTensor` 只管前者。

**步长预计算 vs 现算现乘。** `DimensionSizes` 在构造期算好 `productOfSizesFromHereOn`，读取期 O(1) 查表；代价是尺寸对象不可变、建一次就不能改。

**严格读 vs 宽容读。** `get(long...)` 越界抛异常、`get(TensorAddress)` 越界返回 0.0。收益是表达式求值能自然处理缺失格；代价是同一个「读」有两种语义，调用方要选对版本。

**Bound 直接写 vs Unbound 攒表。** 定长类型直接分配数组原地写，最快；不定长类型用嵌套 List 攒表再摊平，灵活但多一次递归与临时分配。

**共享数组换视图 vs 复制。** `withType` 共享 `values` 只换类型，零拷贝改名；代价是只能用于 `isRenamableTo` 的类型，换形必须重建。

## 边界与常见误解

- **以为 `IndexedTensor` 自己存维度名，其实维度名只在 `TensorType` 里**：张量对象只有 `type` 与 `dimensionSizes` 两个字段，格子是一维数组。
- **以为维度的声明顺序决定格子顺序，其实按名字字母序**：标准值顺序与书写顺序无关，`x[2],y[3]` 与 `y[3],x[2]` 格子序列相同。
- **以为 `get(TensorAddress)` 越界会抛异常，其实返回 0.0**：严格版本是 `get(long...)`，宽容版本吞掉 `IllegalArgumentException`。
- **以为 `BoundBuilder` 能处理未定长维度，其实会走 `UnboundBuilder`**：`BoundBuilder.dimensionSizesOf` 取不到尺寸就分派到攒表路径。
- **以为 `remove` 能把某格设成 0，其实直接抛异常**：稠密张量不支持删除，删格等于换稀疏表示。
- **以为 `withType` 能改维度长度，其实只放行 `isRenamableTo`**：换形会被 `throwOnIncompatibleType` 拦下。
- **以为 `values.length` 等于维度数之和，其实等于维度乘积**：`totalSize` 是所有维度长度相乘，不是相加。
- **以为 `cellByDirectIndex` 会做越界校验后写值，其实靠数组访问抛异常再包装**：越界时抛的是带类型说明的 `IllegalArgumentException`。
- **以为序列化只写格子，其实先写格式码与维度信息**：`DENSE_BINARY_FORMAT_WITH_CELLTYPE=6` 前还有元素类型字节，读端先读头再读格子。
- **以为 C++ 侧从字节头读类型建列，其实类型来自 schema 配置**：`DenseTensorAttribute` 的 `ValueType` 由 `ValueType::from_spec` 从声明字符串解析。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java` | `IndexedTensor` / `toValueIndex` / `dimensionSizes` | 基类、地址折下标与两份元数据 |
| `vespajlib/src/main/java/com/yahoo/tensor/DimensionSizes.java` | `productOfSizesFromHereOn` / `totalSize` / `of` | 步长预计算与尺寸校验 |
| `vespajlib/src/main/java/com/yahoo/tensor/IndexedDoubleTensor.java` | `BoundDoubleBuilder` / `cell` / `cellByDirectIndex` | 定长张量的原地写 |
| `vespajlib/src/main/java/com/yahoo/tensor/serialization/TypedBinaryFormat.java` | `getFormatEncoder` / `DenseBinaryFormat` | 稠密编码器的选择与字节格式 |
| `searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h` | `DenseTensorAttribute` / `extract_cells_ref` | 属性列装配与向量暴露 |

## 参考

- [Vespa 官方文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：稠密张量的类型声明、标签与表达式用法。
- [Vespa 源码：IndexedTensor.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java)：格子布局、下标换算与迭代器的权威实现。
- [Vespa 源码：TypedBinaryFormat.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/serialization/TypedBinaryFormat.java)：稠密张量的二进制编码格式。

## 与主核 / AI 的关系

IndexedTensor 把「形状固定、格子连续、地址即偏移」做成了完整范式，五条启示如下。

1. **形状与数据分离。** 维度名与长度活在类型与尺寸对象里，格子只存值。给 agent 设计向量缓存时，把 schema 与数据块拆开，同一块数据能按不同视图解释而不复制。
2. **多维定位前移成一维偏移。** 构造期算步长、读取期一次乘加。给 agent 设计高频查找时，把可预计算的部分前移，热路径只剩算术，不进分支。
3. **原地更新靠定长承诺换。** 一次写入只改一个数组槽，代价是形状不可变。给 agent 设计可原地改的状态块时，先把形状固定下来，再允许无锁的定点更新。
4. **严格读与宽容读分开。** 内部迭代用抛异常的版本暴露错误，表达式求值用返回零的版本容忍缺失。给 agent 设计取值 API 时，把两种语义做成两个入口，别用一个 flag 混淆。
5. **稀疏数据别硬塞稠密格子。** 维度乘积决定占用，少量非零值放进巨大稠密张量全是浪费。给 agent 设计特征存储时，先估密度再选连续数组还是键值映射，选错会先炸内存而不是先报错。
