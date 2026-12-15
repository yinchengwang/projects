---
project: vespa
feature: tensor-address
title: TensorAddress：多维地址与部分地址
page_type: feature
schema_version: 2
refs:
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java
    symbols: [TensorAddress, of, ofLabels, objectLabel, label, numericLabel, withLabel, isEmpty, compareTo, toString, labelToString, partialCopy, fullAddressOf, mappedPartialAddress, Builder, PartialBuilder, add, copy, type, validate, build]
  - path: vespajlib/src/main/java/com/yahoo/tensor/impl/TensorAddressAny.java
    symbols: [TensorAddressAny, of, ofUnsafe, sanitize, label, numericLabel]
  - path: vespajlib/src/main/java/com/yahoo/tensor/impl/LabelCache.java
    symbols: [LabelCache, GLOBAL, getOrCreateLabel, INVALID_INDEX_LABEL]
  - path: vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java
    symbols: [IndexedTensor, toValueIndex, DimensionSizes, productOfDimensionsAfter, get, has, Builder, cell]
  - path: vespajlib/src/main/java/com/yahoo/tensor/TensorType.java
    symbols: [TensorType, dimensions, indexOfDimensionAsInt, mappedSubtype, indexedSubtype, isIndexed, isMapped]
---

# TensorAddress：多维地址与部分地址

## 先讲个场景

一个张量的类型写着 `tensor<float>(x[3],y[4])`：12 个格子按 x、y 两个维度排布。要取 x=2、y=1 那一格，调用方写一个 `TensorAddress.of(2, 1)`；底层把这组标签按"右边先走"的规则折成一个一维下标 `2×4+1=9`，直接读第 9 个格子。若类型换成 `tensor<float>(category{}, x[3])`，地址写成 `TensorAddress.Builder` 逐维 `add("category","news")` 与 `add("x",2)` 后 `build()` 得到的混合标签地址——第一个标签是字符串，第二个是数字，靠类型才知道每个位置对应哪个维度。更微妙的是只给部分标签：排序表达式里想对 `category=news` 这一整块做归约，但 x 维度还不确定，这时用 `PartialBuilder` 只填 category 的标签、让 x 留空，得到的部分地址圈出 `news` 下全部 3 个格子。同一个地址类既承担"精确单格定位"，又承担"按子空间批量取值"，这正是它叫 TensorAddress 而不是 CellIndex 的原因。这页拆的就是这套地址表示：它怎么把标签列表与类型绑定、全地址怎么换算成稠密下标、部分地址怎么圈出子空间、以及选错粒度会付出什么代价。

## 一句话职责

`TensorAddress` 是不可变的标签列表：配合张量类型把一组标签解释成单格地址或子空间范围；全地址按维度步长折成稠密下标，部分地址只指定部分维度用于匹配一片格子。

## 机制是什么

### 地址自己不懂类型

类注释写得很直接：地址"by itself is just a list of cell labels, its meaning depends on its accompanying type"。`TensorAddress` 持一串标签，不持有维度名、不持有顺序规则。同一个 `of("a", 2)` 用在 `tensor(x{},y[3])` 与 `tensor(category{},x[3])` 上含义完全不同——前者 a 是 x 的标签、2 是 y 的下标，后者 a 是 category 的标签、2 是 x 的下标。把类型与地址分开的设计与 f52 的 TensorType 一脉相承：类型定契约，地址只是数据。

### 四种工厂入口

`of(String[] labels)`、`ofLabels(String... labels)`、`of(long... labels)`、`of(int... labels)` 四个静态工厂都转发到 `TensorAddressAny.of(...)`。字符串数组走字符串标签，long/int 数组走数值标签。注意没有 `of(Object[])` 或混合类型的公共工厂——要混合字符串与数字得用 `Builder` 逐个维度 add。四个工厂的实现都在 `TensorAddressAny`，本类只是门面。

### 地址是抽象类

`TensorAddress` 是抽象类，核心抽象方法是 `size()`、`objectLabel(int)`、`label(int)`、`numericLabel(int)`、`withLabel(int, long)`。具体子类 `TensorAddressAny` 在 impl 包里，用 `Label` 对象数组存标签。`isEmpty()` 由 `size()==0` 判定——零维张量的地址是空列表，直接定位那一个标量格子。`compareTo` 逐位比较 `label(i)` 的字符串，用于把地址排序输出。

### Label 与 LabelCache

数值标签在底层被包装成 `Label` 对象，`LabelCache.GLOBAL.getOrCreateLabel(...)` 负责字符串或 long 到 Label 的复用。`INVALID_INDEX_LABEL` 是Builder 初始化数组时填的哨兵，表示"这一维还没填标签"，`validate()` 靠它检查缺漏。缓存的意义在于张量有大量重复标签（同一维度下标反复出现），复用同一个 Label 对象省掉重复分配与比较成本。

### 全地址与部分地址用两套 Builder

`Builder` 用 `createEmptyLabels(type.dimensions().size())` 分配与维度数等长的数组并全填 INVALID_INDEX_LABEL，`add(dimension, label)` 通过 `type.indexOfDimensionAsInt(dimension)` 找到维度位置再写标签，`build()` 先 `validate()` 确保所有位置都填了才构造。而 `PartialBuilder` 继承 `Builder`，唯一区别是重写 `validate()` 为空方法——允许留空位。这一处重写就是"全地址"与"部分地址"的全部机制差异。

<figure class="wiki-viz" data-viz="vespa-tensoraddress-index-segments" data-kind="array-segments" data-title="多维地址按步长累加折成稠密下标的计算分段图"></figure>

## 数据结构长什么样

### TensorAddress 的门面字段

`TensorAddressAny` 按标签个数选择专用子类：`of()` 返回 `TensorAddressEmpty.empty`，1–4 个标签分别造 `TensorAddressAny1`/`Any2`/`Any3`/`Any4`，超过 4 个才用 `TensorAddressAnyN` 包一个 Label 数组。`label(i)` 委托 `objectLabel(i).asString()`，`numericLabel(i)` 委托 `asNumeric()`——即字符串标签在数值读取时经 Label 转成数值枚举。`sanitize` 检查数值标签不小于 `Tensor.invalidIndex`，否则抛 `IndexOutOfBoundsException`。用定长专用类省掉数组的分配与边界检查，是 1–4 维（绝大多数张量地址）的常见路径优化。

### Builder 的状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `type` | `TensorType` | 地址针对的类型，决定维度数与名字到位置的映射 |
| `labels` | `Label[]` | 与维度数等长的标签数组，初值全为 INVALID_INDEX_LABEL |

`type` 在构造时传入且不可变，`labels` 在构造时按维度数分配。`add` 写数组、`copy` 返回共享 type 但复制 labels 的新 Builder——让"基于同一个部分地址派生多个变体"成本低。`type()` 返回类型，供调用方检查。

### add 的三种重载

`add(String label)` 只适用于"恰好一个 mapped 维度"的类型：它先取 `type.mappedSubtype()`，若 rank 不为 1 就抛异常，然后取那唯一 mapped 维度的名字调 `add(name, label)`。`add(String dimension, String label)` 与 `add(String dimension, long label)` 都先 `indexOfDimensionAsInt(dimension)`，负数就抛"does not contain dimension"，否则把标签写进对应位置。前者用 `getOrCreateLabel(label)` 包装字符串，后者包装 long。Deprecated 的 `add(String, int)` 只是转成 long 版本。

### 部分地址的三种构造路径

`partialCopy(int[] indexMap)` 从当前地址按索引映射抽一部分标签造新地址——用于"维度重排后只取某几维"。`mappedPartialAddress(mappedType, dimensions)` 遍历所有维度，只把 mapped 维度的标签加进新 Builder，返回只含 mapped 维的部分地址——这是从全地址派生子空间地址的主路径。`fullAddressOf(dimensions, indexedPart)` 反过来：拿部分地址里的 mapped 标签，补上 indexed 部分的数值标签，拼成完整地址。三者覆盖"全→部分""只取映射维""部分+索引→全"三个方向。

### toString 的两种形态

`toString()` 输出 `cell address (a,b,c)`——调试用的紧凑形式。`toString(TensorType type)` 输出 `{dim0:label0,dim1:label1}`——把维度名带出来，标签按 `labelToString` 规则决定是否加引号：`labelMatcher` 能匹配的直接写，含单引号的用双引号包，否则用单引号包。`labelMatcher` 用 `Ascii7BitMatcher("-_@" + charsAndNumbers, "_@$" + charsAndNumbers)` 构造——注意这与 f52 里维度名的 `dimensionNameMatcher` 不是同一套规则，标签允许 `-`、`@`、`$` 这类字符，所以同一串字符作维度名会被拒、作标签却可直写。前者给用户看紧凑形式，后者给需要维度的场景用。

### 定长专用子类 family

`TensorAddressAny` 的工厂按标签个数分派：0 个返回 `TensorAddressEmpty.empty`（单例），1–4 个分别返回 `TensorAddressAny1`/`Any2`/`Any3`/`Any4`，超过 4 个才 `new TensorAddressAnyN(labelObjs)`。前四个子类把标签直接存成命名字段（如 `TensorAddressAny1` 里的 `label`），`size()` 返回常量——整条路径没有数组分配、没有循环。`ofUnsafe(Label...)` 是 Builder 构建时用的零拷贝入口：它同样按长度分派，只有 N 型直接复用传入数组。这解释了为什么常见张量（1–4 维）的地址访问这么便宜：绝大多数地址根本不走通用数组路径。

<figure class="wiki-viz" data-viz="vespa-tensoraddress-subspace-graph" data-kind="graph-relate" data-title="部分地址到子空间范围的指向关系图"></figure>

## 怎么实现的

### 第一步：工厂把标签列表交给 Any

`TensorAddress.of(long... labels)` 一行 `return TensorAddressAny.of(labels)`。字符串、String[]、int 三个工厂同理。所有标签列表最终都由 Any 类包装成 Label 数组。这里没有类型检查——字符串工厂造出的地址配数值维度会在读取时由 `numericLabel` 转换，反之亦然。类型检查推迟到"地址与类型结合"的时刻。

### 第二步：Builder 按名字定位维度

`add(dimension, label)` 用 `type.indexOfDimensionAsInt(dimension)` 拿位置。这个方法是 f52 里的线性查找，找不到返回 `Tensor.invalidIndex`（负数）。Builder 见负数就抛"does not contain dimension '...'"，带上类型串让人一眼看出写错了哪个维度。这一步把"用户写的维度名"翻译成"数组下标"，是地址与类型绑定的关键。

### 第三步：全地址 build 先校验

`Builder.build()` 调 `validate()`：遍历 labels 数组，任何位置还等于 INVALID_INDEX_LABEL 就抛"Missing a label for dimension '<name>' for <type>"，名字从 `type.dimensions().get(i).name()` 取。校验通过后 `TensorAddressAny.ofUnsafe(labels)` 直接包装，不再复制——因为 Builder 已是构建期对象，之后不再修改。全地址的"全"就体现在这道校验：每个维度都填空。

### 第四步：PartialBuilder 跳过校验

`PartialBuilder` 是 `Builder` 的子类，构造器同样分配数组，但 `validate()` 重写成空方法。`build()` 继承父类，因动态分派调用空校验，于是允许未填维度。它的 `copy()` 返回 PartialBuilder 而非 Builder，保持部分语义。`mappedPartialAddress` 正是用它造地址：`if (!dimension.isIndexed()) builder.add(name, objectLabel(i))`，只填 mapped 维度，indexed 维度留空。

### 第五步：全地址折成稠密下标

稠密张量 `IndexedTensor` 用 `toValueIndex(TensorAddress address, DimensionSizes sizes, TensorType type)` 把地址折成一维下标：对每个维度 i 取 `address.numericLabel(i)`，若 `label >= sizes.size(i)` 抛越界；再累加 `sizes.productOfDimensionsAfter(i) * label`。`productOfDimensionsAfter(i)` 是第 i 维之后所有维度大小的乘积——即该维的步长。这解释了为什么"右边先走"：最右维步长是 1，每加一就换一格；左维步长是右侧所有维度的乘积，加一就跳过一整行。

### 第六步：越界与非数值标签的处理

`toValueIndex` 遇到 `label >= sizes.size(i)` 抛 IllegalArgumentException，消息带完整索引数组。另有注释指出"Non-numeric labels are represented as negative numbers"：`get(TensorAddress)` 里 `toValueIndex` 返回负数就直接当 0.0 返回，`has` 返回 false——字符串标签落到数值张量上不会崩，而是视为不存在。这是稀疏语义与稠密存储相遇时的兜底。

### 第七步：部分地址圈出子空间

`mappedPartialAddress` 造出的地址只含 mapped 维度，因此 `IndexedTensor` 的迭代器 `Indexes.of(...)` 接收它后，只在 mapped 维度上定位外层键，indexed 维度仍可遍历全部。这正是 f52 里 `mappedSubtype`/`indexedSubtype` 的用武之地：mapped 子类型确定部分地址的形状，indexed 子类型确定每个子空间内还要遍历多少格。排序表达式里写 `sum(category=news)` 就是"用部分地址锁定 news，归约它下面整条向量"。

### 第八步：fullAddressOf 补齐索引部分

`fullAddressOf(dimensions, indexedPart)` 从部分地址出发造完整地址：遍历所有维度，是 indexed 就从 `indexedPart[indexedIndex]` 取数值并 `getOrCreateLabel`，是 mapped 就从当前地址的 `objectLabel(mappedIndex)` 取。两个游标分别推进，最后 `ofUnsafe` 包装。这条路径支撑"先按 mapped 键定位子空间，再在子空间内逐格遍历"——迭代器每走到一格就调它把 mapped 标签与当前 indexed 位置拼成完整地址。

### 第九步：partialCopy 的维度重排

`partialCopy(int[] indexMap)` 按映射数组抽标签：`labels[i] = objectLabel(indexMap[i])`。若 indexMap 是 `[2,0]`，新地址就取原地址第 2、0 个标签，顺序也按映射走。它用于维度顺序变化时保持不变义——比如表达式把 x、y 换成 y、x，地址得跟着重排才能指向同一格。

### 第十步：withLabel 的定点改写

`withLabel(int labelIndex, long label)` 返回只改一个标签的新地址。它是不可变对象的"修改器"：原地不改，返回新实例。在逐个维度枚举标签的场景里，调用方固定其他维、只换一维，就用它派生一组地址而不破坏原地址。

### 第十一步：compareTo 与排序输出

`compareTo` 逐位比 `label(i)` 的字符串字典序，第一位不同就返回比较结果，全同返回 0。注意注释里的 TODO："Ordering with different address sizes"——不同长度地址的比较没有严格定义，当前实现按较短长度循环。这个排序服务于 `cells()` 输出与地址集合的稳定展示，不参与数值大小判断。

### 第十二步：地址与类型的绑定时机

地址构造时不带类型，读取时才绑定：`IndexedTensor.get(address)` 把地址、DimensionSizes 与 TensorType 一起交给 `toValueIndex`。类型在这里提供维度顺序与大小，地址提供标签。`Builder` 虽持有 type，但那只是为了让用户按名字 add；构造出的地址本身仍不带类型。这个设计让同一地址能被不同但同形的类型解释——比如类型名不同、维度顺序相同的两个张量可以共用地址。

### 它不解决什么

它不校验标签是否在类型允许范围（越界留给 `toValueIndex`）、不决定格子存哪（存储是 IndexedTensor 的事）、不做归约或连接（那是 Reduce/Join 的事）。它只负责"用一组标签表达位置或范围"。

### 上下游是谁

- **上游**：`IndexedTensor.Builder.cell(TensorAddress, value)` 写格子、排序表达式的常量地址、`mappedPartialAddress` 派生的子空间地址。
- **消费**：`toValueIndex` 折下标、`Indexes` 迭代器按部分地址遍历、`toString(type)` 输出带维度名的地址。

<figure class="wiki-viz" data-viz="vespa-tensoraddress-granularity-diff" data-kind="state-diff" data-title="全地址取单格与部分地址取整块的粒度差异对比"></figure>

## 一次操作里数据怎么变

看 `tensor<float>(category{}, x[3])` 先写入再按部分地址取值，地址怎么流动。

1. **建类型**：`TensorType.fromSpec` 造出 category(mapped)、x(indexedBound=3) 两个维度，派生 `mappedSubtype=tensor(category{})`、`indexedSubtype=tensor<float>(x[3])`。
2. **写格子**：`IndexedTensor.Builder.cell(TensorAddress.ofLabels("news", 2), 1.5f)` 拆出 indexes=`["news",2]`，`numericLabel(1)=2`，在 x 维第 2 位写 1.5；category=news 这条向量其余位置按需补。
3. **读全地址**：`get(TensorAddress.ofLabels("news", 2))` 走 `toValueIndex`：category 维是 mapped，尺寸按实际出现数算，步长是 3；x 维步长是 1；折出下标后读 1.5。
4. **造部分地址**：`address.mappedPartialAddress(mappedSubtype, dimensions)` 遍历两维，只把 category 的标签 `news` 写进 PartialBuilder，x 留 INVALID_INDEX_LABEL；空校验放行，得到只含 news 的部分地址。
5. **圈子空间**：迭代器 `Indexes.of(dimensionSizes, iterateSizes, iterateDimensions, partialAddress)` 用部分地址锁定 category=news，iterateDimensions 只剩 x，于是遍历 x=0..2 三格。
6. **拼回全地址**：每走一格调 `fullAddressOf(dimensions, indexedPart)`：category 从部分地址取 `news`，x 从当前 indexedPart 取 0/1/2，拼出三个完整地址，逐个 `get` 出值。
7. **归约结果**：三格值送进 Reduce 求和——这就是排序表达式 `sum(category=news)` 的地址层实现：部分地址负责圈块，全地址负责逐格。

若把第 2 步换成 `TensorAddress.of(2)`（只给一个数字），类型却有两个维度，`toValueIndex` 的循环只按 `address.size()` 走一轮：`numericLabel(0)=2` 被乘上 category 维的步长 3，得到下标 6——它会被静默解释成"category 第 2 个标签下的第 0 格"，而不是报错。这就是选错地址粒度最隐蔽的代价：少给标签不会当场失败，只会读到错的格子；多给标签才会在 `sizes.size(i)` 越界时抛异常。可见粒度错误必须在地址与类型结合前由调用方保证。

### 为什么稠密只存一维数组

从 `toValueIndex` 的 `productOfDimensionsAfter(i) * label` 累加可见：任意多维地址都能折成单个 long 下标，格子自然排成一维数组。省掉的是每层指针解引用，代价是维度必须都定长——不定长或 mapped 维度没有固定步长，折不出唯一位置，才需要键值式存储。这正是 f52 里 mapped/indexed 标签之分的落地。

### 为什么部分地址不填也能 build

`PartialBuilder.validate()` 空实现让"未指定某些维度"成为合法状态。这不是疏漏而是语义：部分地址本就表示"这些维度不关心"，留空正好表达"任意值"。全地址用 `validate()` 堵住遗漏，部分地址放开——同一个 Builder 体系，靠一个方法重写区分两种契约。

## 关键取舍

**地址不带类型 vs 绑定后校验。** 地址只是标签列表，换取可复用与简单；代价是写错维度或类型时错误延迟到读取期才暴露。

**Builder 校验 vs PartialBuilder 放行。** 全地址强制填满、部分地址允许留空，用一处方法重写表达两种语义；代价是调用方要选对 Builder 类型。

**稠密折下标 vs 稀疏键值。** 全 indexed 维度按步长折成一维下标最快；带 mapped 维度则靠键值寻址。地址类同时服务两者，靠类型决定解释方式。

**Label 缓存 vs 直接存值。** `LabelCache.GLOBAL` 复用重复标签省内存与比较；代价是引入全局可变状态与 INVALID_INDEX_LABEL 哨兵。

**不可变 withLabel vs 原地改。** 改一个标签返回新地址，让地址可安全共享与排序；代价是每次派生都分配对象。

## 边界与常见误解

- **以为地址自带维度名，其实它只是一串标签**：同一地址配不同维度顺序的类型会被解释成不同格子。
- **以为 `of(2, 1)` 总是数值地址，其实字符串工厂造的地址也能配数值维度**：解释权在类型与 `numericLabel` 转换。
- **以为 PartialBuilder 的 build 会校验，其实 `validate()` 被重写成空方法**：留空是合法的部分地址。
- **以为给部分地址就能直接读格子，其实读取要 `fullAddressOf` 补齐 indexed 部分**：部分地址只圈块，不定位单格。
- **以为 `toValueIndex` 越界会返回 0，其实 `get(address)` 遇到负下标才当 0，越界直接抛异常**：两种兜底路径不同。
- **以为 `add(String label)` 能用于任意类型，其实只适用于恰好一个 mapped 维度的类型**：否则抛"Must have exactly one mapped dimension"。
- **以为 `compareTo` 按数值大小排，其实按 `label(i)` 的字符串字典序排**：不同长度地址的排序还有 TODO 标注未严格定义。
- **以为 `withLabel` 原地改地址，其实返回新实例**：地址不可变，派生不破坏原对象。
- **以为 `toString()` 带维度名，其实只有 `toString(type)` 才带**：前者是调试紧凑形式 `(a,b,c)`，后者才是 `{x:a,y:b}`。
- **以为 `PartialBuilder` 造出的 indexed 维度会被随机填值，其实它们留 INVALID_INDEX_LABEL 哨兵**：`validate()` 放行不代表有默认值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `TensorAddress` / `of` / `labelToString` | 不可变地址门面与字符串工厂 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `Builder` / `PartialBuilder` | 全地址校验与部分地址放行 |
| `vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java` | `mappedPartialAddress` / `fullAddressOf` | 部分地址派生与完整地址拼回 |
| `vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java` | `toValueIndex` / `productOfDimensionsAfter` | 多维地址折成一维下标 |
| `vespajlib/src/main/java/com/yahoo/tensor/impl/LabelCache.java` | `GLOBAL` / `INVALID_INDEX_LABEL` | 标签复用与缺位哨兵 |

## 参考

- [Vespa 文档：Tensor user guide](https://docs.vespa.ai/en/tensor-user-guide.html)：张量地址、标签与部分地址的使用方式。
- [Vespa 源码：TensorAddress.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/TensorAddress.java)：地址、Builder 与部分地址的权威实现。
- [Vespa 源码：IndexedTensor.java](https://github.com/vespa-engine/vespa/blob/master/vespajlib/src/main/java/com/yahoo/tensor/IndexedTensor.java)：地址到稠密下标的换算实现。

## 与主核 / AI 的关系

TensorAddress 把"地址与类型分离、全/部分两种粒度"做成了完整范式，五条启示如下。

1. **位置与类型分离。** 地址只是标签列表，意义由类型赋予。给 agent 设计数据访问层时，把键与 schema 拆开，同一键能被不同 schema 解释，提升复用。
2. **两种粒度显式建模。** 全地址校验填满、部分地址允许留空，靠一处方法重写区分。给 agent 设计查询范围时，把"精确点查"与"范围匹配"做成两类对象，别用一个类加 flag 混淆。
3. **换算一次到位。** 多维地址按步长折成一维下标，热路径只剩一次乘加。给 agent 设计高频查找时，把多维定位前移成一维偏移，用确定性换低延迟。
4. **不可变派生安全共享。** `withLabel` 返回新实例，地址可排序可缓存。给 agent 设计可被多任务共享的键对象时，默认不可变、变更走派生。
5. **哨兵要显式定义。** INVALID_INDEX_LABEL 既表示"未填"也参与校验，负下标代表"非数值标签"。给 agent 设计底层编码时，把哨兵值的语义写清楚，否则边界行为会悄悄错。
