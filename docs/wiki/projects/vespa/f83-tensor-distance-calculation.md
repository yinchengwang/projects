---
project: vespa
feature: tensor-distance-calculation
title: 张量距离计算：长度匹配、最近子空间与原始分
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/distance_calculator.h
    symbols: [DistanceCalculator, _attr_tensor, _query_tensor, _dist_fun, _distances_computed, has_single_subspace, calc_raw_score, calc_with_limit, calc_closest_subspace, make_with_validation]
  - path: searchlib/src/vespa/searchlib/tensor/distance_calculator.cpp
    symbols: [DistanceCalculator, is_compatible, supported_tensor_type, make_with_validation]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function_factory.h
    symbols: [DistanceFunctionFactory, for_query_vector, for_insertion_vector, make_distance_function_factory]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp
    symbols: [make_distance_function_factory, make_quantized_distance_function_factory]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function.h
    symbols: [DistanceConverter, to_rawscore, to_distance, convert_threshold, min_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/angular_distance.cpp
    symbols: [BoundAngularDistance, calc, convert_threshold, to_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/euclidean_distance.cpp
    symbols: [BoundEuclideanDistance, calc, convert_threshold, to_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/prenormalized_angular_distance.cpp
    symbols: [BoundPrenormalizedAngularDistance, calc, convert_threshold, to_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/mips_distance_transform.cpp
    symbols: [BoundMipsDistanceFunction, calc, to_rawscore, to_distance, min_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/geo_degrees_distance.cpp
    symbols: [BoundGeoDistance, earth_mean_radius, calc, convert_threshold, to_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/hamming_distance.cpp
    symbols: [BoundHammingDistance, calc, convert_threshold, to_rawscore]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function_vector_access.h
    symbols: [DefaultDistanceFunctionVectorAccess, ReferenceVectorAccess, TemporaryVectorAccess, QuantizedDistanceFunctionVectorAccess, rotate_vector_inplace]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.cpp
    symbols: [TensorAttribute, distance_function_factory, distance_metric]
  - path: searchlib/src/vespa/searchlib/features/distance_calculator_bundle.cpp
    symbols: [make_distance_calculator, DistanceCalculatorBundle]
  - path: searchlib/src/tests/tensor/distance_calculator/distance_calculator_test.cpp
    symbols: [DistanceCalculatorTest, calc_distance, calc_rawscore, calc_closest_subspace, make_calc_throws]
---

# 张量距离计算：长度匹配、最近子空间与原始分

## 先讲个场景

查询带着 `[7,10]`，某个文档有一个 `[3,10]` 的子空间。如果距离指标是平方欧氏距离，两个位置的平方差之和是十六；用 `get_vector` 计算过的内部距离，与提供给排序的分数不是同一个数。在把结果交给下游前还要知道：这一次是算出一个稠密向量还是先挑出文档中较接近查询的一个子空间？某个文档没有值，它应当得到最差分，还是保持无子空间的观察？原始分越大越好时，如何把距离方向正确翻转？

`DistanceCalculator` 把这些不同的出口放在同一条计算路径旁：创建时选距离工厂并绑定查询，`calc_raw_score` 返回可由下游合并的分数，`calc_with_limit` 返回直接距离，`calc_closest_subspace` 只挑候选再取标签。时间、内存和数值含义由实时读取的细胞、距离函数与批内选择规则决定，不只是选一种名叫欧氏的枚举。

<figure class="wiki-viz" data-viz="vespa-distance-objects" data-kind="graph-relate" data-title="属性、查询、距离函数和文档细胞各有输入责任"></figure>

## 一句话职责

`DistanceCalculator` 在已有张量属性和查询张量之间绑定距离计算器，提供单或多子空间的分数、距离和最近子空间入口；距离函数再负责把内部数学量变成排序可比较的原始分。

## 机制是什么

距离的数学量、原始分、对外的距离和搜索约束分别有单位。`BoundDistanceFunction` 继承 `DistanceConverter`，以 `calc`、`calc_with_limit` 计算内部量，`to_rawscore` 将其变常用单调转换，`convert_threshold` 把阈值换进内部单位。后者必须是这个转换的逆方向，不是对阈值套同一个分数公式。例如平方欧氏方法阈值取平方，Cos 类角度阈值用 `cos(threshold)`；地理实现有单独的半径与 Haversine 阈值。

创建时选择由属性或图的距离工厂提供，保存的不是每对坐标的分数表。一个计算器绑定一个查询，各个 RHS 文档细胞可经不同的存储布局取到，也可只是已放在另一条向量数组中的候选。对混合张量，`VectorBundle` 提供若干子空间；对稠密属性，单子空间路径读取编号零，并检测非存在属性的标志。两棵分支可以共用同一个计算函数，却有不同的汇总与失效处理。

## 数据结构长什么样

### 计算器抓住的对象

| 成员 | 类型及含义 | 读法 |
|---|---|---|
| `_attr_tensor` | 张量属性引用 | 提供文档细胞、类型与距离工厂；不能因为非量化属性在 CPU 上使用了 f32 等工作区，就丢掉原类型描述 |
| `_query_tensor` | 查询 `Value` 的地址 | 对创建调用期间的输入负有绑定前提；后续点积用的 `_dist_fun` 已有自己的数据。不可在查询被销毁后再调用计算器 |
| `_dist_fun` | `std::unique_ptr<BoundDistanceFunction>` | 一次查询的绑定结果，接口标记不应跨线程共享，实现可以有可变临时存储 |
| `_distances_computed` | 距离调用计数 | 只记本计算器已做的 RHS 或子空间评判；子空间扫描中途未命中也计，不替代下层图遍历指标 |
| `has_single_subspace` | 属性类型 `is_dense()` 的结果 | 是取数、打分和结果表达的分支条件；不以查询是何种稠密张量推断 |

`VectorBundle` 提供子空间数与每个切片的 `TypedCells`；`TypedCells` 带元素宽度和长度，在读取缺失单子空间时还带 `_non_existing_attribute_value`。距离函数持有查询绑定及计算时所需的工作区或共享状态。它们的全局归属不同：工厂保存共享的配置或 MIPS 状态，计算器绑定查询，`BoundDistanceFunction` 可引用查询细胞或保留归它管理的工作区。

### 负载体、绑定和配置是三个不同的对象

`Value` 是查询到达时的对象，存张量的索引组织与 `TypedCells`；计算器只记它的地址，并不把它当成可随时从其他线程取数的字典。绑定的距离函数不比查询 `Value` 更小：只需保存计算时可能反复使用的查询范数或几何工作区。每次调用传入的是另一侧的细胞视图，因此不能把绑定对象想成“每个满足条件的查询都存了一份”；每次创建的绑定对象需要调用方自己控制其并发访问和使用时间。若细胞类型和目标类型相同且允许引用，函数可能直接保留原始地址，只读算子的数量由实现决定。

| 需要回答的问题 | 对应观察入口 | 容易混淆的另一概念 |
|---|---|---|
| 本次文档有多少可比较的向量 | bundle 的 `subspaces()` 或单子空间标记 | 一维稀疏文档的存在 / 逻辑细胞容量 |
| 这次比较用的是什么数学量 | `calc`、`calc_with_limit` 之间的接口含义 | 以原始分方式把排序贡献送出去 |
| 值为何反相或平方 | 某工厂所指 `BoundDistanceFunction` 的单位转换 | 存储的原始浮点字节与整数编码 |

<figure class="wiki-viz" data-viz="vespa-distance-creation" data-kind="flow-chart" data-title="make_with_validation：形状、工厂和运行时检查不是一道门"></figure>

## 怎么实现的

### 工厂把指标与细胞规划分开

`TensorAttribute` 构造时调用带参数的 `make_distance_function_factory`，输入指标、属性细胞类型、未量化张量的稠密子空间大小及可选量化参数。属性持有工厂，随后查询只需用它生成绑定函数。没有图时 `DistanceCalculator` 从属性获得工厂；若查到了近邻图，则取图的 `distance_function_factory()`。这保证计算器使用的函数与图支持的计算方式有同一来源，而不是另取而假定等价。

非量化的 `make_distance_function_factory` 用外层枚举选择语义实现，内层细胞类型选择模板。Angular、Euclidean、PrenormalizedAngular 与 Hamming 的已知四类 DOUBLE、INT8、BFLOAT16、FLOAT 各有模板，外部调用还把健康细胞引用标为允许直接使用。把外部指标配置名映射到此工厂使用的距离内部实现，是需要查表的工作。

<figure class="wiki-viz" data-viz="vespa-distance-factories" data-kind="matrix-grid" data-title="非零距离指标类别与量化工厂覆盖"></figure>

### 接入函数具备数值含义，不只是 cell_type

`DistanceConverter` 提供 `convert_threshold`、`to_rawscore` 及默认 `to_distance(rawscore) = 1 / rawscore - 1`，最小原始分为零；MIPS 覆写转换与下界。内部量并不普遍等于“越大越近”。余弦系的距离量可以随相似性增大而减小；点积得到原始分时却用负的内部点积，最小原始分是 double 最低值而不是零。把内部欧氏数组或原始点积直接交给排序，会遗漏方向和标度转换。

`BoundAngularDistance` 在绑定时算一次查询侧平方范数，对每个 RHS 再算范数、内积和归一化，内部量为 `1 - cosine`。`to_rawscore` 把越界的舍入结果夹到余弦区间，经 `acos` 得角度进而用 `1/(1+angle)`。阈值转换用弧度限制映射到余弦距离，不能把所谓分数阈值直接送给 `calc_with_limit`。

`BoundEuclideanDistance` 调底层平方欧氏距离，阈值平方后用于内部量，得原始分时才 `sqrt` 并取 `1/(1+d)`；这个 `d` 才是距离转换所用的欧氏距离。两种距离倒数都适合本位页常用非负距离的例子，但不是所有指标都遵循默认转换，尤其 MIPS 要读其专用转换。

### 准备数据可以发生于每次比较，也可动用临时空间

`DefaultDistanceFunctionVectorAccess` 对异细胞类型通过临时存储转换。`TemporaryVectorStore` 在构造时分配 `vectorSize * 2` 长度的目标类型向量；`storeLhs` 与 `convertRhs` 各用一块，若 RHS 已经是目标类型则直接返回它的切片。重点是坐标系和计算类型的一致性，不是“查询有一个大的 dtype，所以引擎只要直接用原字节”。在 factory 的 `_reference_insertion_vector` 为真时，使用与目标类型一致的 `ReferenceVectorAccess`，其 store 与 convert 直接建立对应类型的 span，省去额外转换；因此适配性还依赖这些细胞的制备路径满足前置假设。

有量化参数时，工厂根据指标制造相应的量化距离类，输入原始维数、位数和 seed。普通 float 查询的路径先检查查询细胞数与原维数相等，并在可变的 LHS 暂时缓冲里执行一次 `rotate_vector_inplace`，让查询进入量化坐标；量化插入方向直接核对 INT8 细胞数与量化大小。`QuantizedDistanceFunctionVectorAccess` 使用专门的 `EdenEvaluator` 或 `EdenQuantizer` 运算，以不透明量化字节和内积、平方距离等方式工作。其接口注释强调查询端 INT8 在此会按整数数值提升为浮点，而非自动当作量化编码来解码。故量化工厂必须携带正确参数，不能只把存储类型改为 int8。

### 把几何语义写进单独的比例与边界

非量化角度算法从范数、内积算余弦，`BoundPrenormalizedAngularDistance` 则直接算 `lhs_norm_sq - dot_product`，按比例在绑定时保存查询范数，并在对阈值的计算中返回到相似度。这由注释所言共同范数前提支撑，不是任意尺度下的免费余弦实现；非正范数的特殊分支设为 `1.0`。实际距离仍由公式求，长范数带来的数值范围与除以零情况不应和普通 Angular 混谈。

`BoundMipsDistanceFunction` 在带共享 `MaximumSquaredNormStore` 的工厂下创建。插入侧带额外维，初始最大平方范数至少为 `1.0`，其额外分量为 `sqrt(max_sq - lhs_sq_norm)`；RHS 也补同一参照下的分量，点积加上分量乘积后取负作为内部距离。原始分是内部距离取负，阈值保留输入但最小原始分下翻到最低 double。查询绑定走不含额外维的模板，插入流程与查询流程不是同一个状态依赖组合。工厂共享状态与 MIPS 的图变换有关，不是所有指标都共同维护一个可变最大值。

`GeoDegrees` 的 `BoundGeoDistance` 从经纬度输入算 Haversine 中央角所用的半正矢量，半径是 `6371.0088` 公里。对象绑定时先存查询向量，计算时再转换 RHS 并检查二者长度为二；阈值夹在地理语义相应范围，转回公里再算倒数原始分。Hamming 对 int8 解释为比特差异，其他模板算不一致的单元个数。这里名称相同不意味着每种输入都看同一个差别函数；测试和配置若忽略量化或域，就把身份误认为语义。

### 校验创建，构造却还依赖工厂的保持条件

`DistanceCalculator::make_with_validation` 先确认对应的是张量，再检查 `unquantized_tensor_type()`：一排索引维的 dense 张量或有一个 indexing 维、至少一个 mapped 维的 mixed 张量可接受。查询必须 dense；兼容判定读 `indexed_dimensions()` 的完整定义是否一致。测试用 `tensor(x{},y[2])` 和三轴映射的候选证明后者不一定只有一个 mapped 维；两个只含映射轴的属性，或者查询索引轴是一组 map 而不是 y[2]，会被拒绝。兼容就不只看数组长度。

接受后 `make_unique<DistanceCalculator>` 才真正选函数。`for_query_vector` 的返回 ID 被 `CHECK` 要求非空；典型实现由属性工厂和查询细胞类型匹配。至于量化与 Geo 等组合，量化工厂的 default 路径显式 `abort`，不能把它当成校验函数已保证构造有关闭返回的可用替代。观测调用方如距离特征通过 bundle 处理查找、类型和异常，外层再决定记问题或缺失结果；计算器本体的数值方法标为 `noexcept`，不会为你额外抛出数值溢出异常。

## 一次操作里数据怎么变

1. **查询到达并准备。** 距离特征等调用者用 `make_with_validation` 检查属性、查询形状，构造器从图的工厂或属性工厂调 `for_query_vector`。长度相同、非量化的已知细胞类型可被绑定；量化查询先在所用工作区里变换坐标系。预存查询范数或 MIPS 因子按所选实现建立，计算器没有改写查询张量本体之意。
2. **选到有真实值的切片。** 对混合张量，`get_vectors(docid)` 返回若干切片。完整向量未必与查询的 mapped 轴全同：确认 `indexed_dimensions()` 一致，绑定的查询才适用于该被取出的每个序号的子空间；映射标签不值于假定和另一个文档相同。
3. **每个子空间取内部量。** RHS 的细胞可能需要适配或从原始 float 查量化表示；距离函数调用底层点积、平方欧氏或专用方法。`calc_raw_score` 对每个值调用 `to_rawscore`，再以最大的原始分代表文档。对非负距离，这对应查找最小内部距离；MIPS 有独立转换且不严格照抄这个直觉。
4. **带阈值时输出直接距离。** `calc_with_limit` 沿子空间取直接 `calc_with_limit` 返回的距离中最小者；其初值无穷大，不代表真实距离。某单子空间的细胞携带非存在标记时，分数返回 `min_rawscore()`，距离返回 `+infinity`，这两种不等于相同的小数。各接口并不全为查询执行同一套提前退出。
5. **标记核对与计数。** 单子空间缺值在调用计算函数前检查，通常不把这一个调用计入。混合张量的循环对取出的子空间调用距离，然后累计这些数；单子空间也计数。极值合并可以是空循环的初值，所以不能只看见某个输出来数判定某文档有实际向量。
6. **最近编号交还标签。** 最近子空间的方法是另一条辅助出口，只在有值时选择更小的内部距离，返回编号或尚未选中。它没有先把每个子空间换成原始分后再由相关消费者比最大；因此一般非负距离时便于定位标签，但没有额外把取距离的调用和阈值路径合并。

## 关键取舍

距离计算可以复用每查询的预处理，避免每次算内积、范数或坐标变换；这使已绑查询对象适合批处理，却让可变适配工作区不可自由并发共享。HNSW 插入也返回独立函数适配候选一侧，不能当作可以把查询一次绑定拿来持续处理所有插入的通用函数。

直接输出原始分有利于由外部比较和归并，但会掩盖实际单位。用 `calc_raw_score` 和 `calc_with_limit` 对照时要同时考虑 MIPS 最小分和阈值换单位，而不是强求每指标都得出相同的分数公式。用分数做阈值和用距离做限界适用不同接口；一个数学上接近的结果必须有同一转换、同一范围和真实的对照计算。

## 边界与常见误解

**距离计算器不替代近邻索引。** `DistanceCalculator` 对一个给定 RHS 细胞或 bundle 计算，不负责全部候选召回、HNSW 建边或分数之外的查询过滤。`calc_closest_subspace` 也不是把 HNSW 所有节点搜索一遍；它选的是提供 bundle 内的编号，一个查询可能有多个已绑函数，由上层处理。硬件向量化与图算法可以互相利用，但不能相互替代。

距离计算器不拥有文档的数据区。查询对象若能取得，仍应先检查其存在与类型，确认它是否和属性形状兼容，再生成可用的函数；仅检查工厂返回是否非空不能替代校验。若自定义工厂直接基于目标字节解释，需要由之前准备的表示负起对应类型前提，不能从未存在字段、错误轴定义或其他指标的运算结果凭空得到合理距离。

**`calc_with_limit` 的接口名称不提供全体恒成立的剪枝保证。** 当前多种 `calc_with_limit` 实现直接调用 `calc`，包括测例所展示的平方欧氏。上层不能只因存在可传阈值的方法，就说每个计算都会在部分和越过 limit 后立即停止。实际结果、指标和实现须逐一判断；计算器按 bundle 取距离最小值，不是在所有实现上都承诺已经提前算最优。

**计算距离与 `closest` 标签抽取是两步。** 最近编号会被转换为映射维度标签的输出，直接属性可直接经张量引用取组织；这两种入口仍需先把细胞视图与查询绑定，再由距离器选子空间。从“输入映射轴不同”并不能推出“非稠密文档都没结果”；真实无值和映射维度定义不匹配的真相在源码里可能走不同入口，错误或候选缺失也会被上层处理。

**量化改变了可用数值路径，但不把距离改成另一个指标名。** Angular 仍按角度相关语义计算，Euclidean 仍按平方距离对应，具体数值由量化表示推算并保有相关误差与工作坐标。工厂没有让所有指标和所有量化配置套用同一模板；它显式排除了一些组合，部分还直接终止。不能在未量化与量化之间由此推出相同的数值保证。

## 源码落点

- [distance_calculator.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_calculator.cpp>) 的工厂选择、类型校验以及 [distance_calculator.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_calculator.h>) 的三种数值出口和非存在标志检查，形成页内的主路径。
- [distance_function_factory.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp>) 是 `make_distance_function_factory` 的指标与 cell type 选择，量化分支另看维度、位宽、seed 和覆盖限制；[distance_function_vector_access.h](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_function_vector_access.h>) 区分几何查询细胞和量化的旋转、坐标与点数。
- [angular_distance.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/angular_distance.cpp>)、[euclidean_distance.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/euclidean_distance.cpp>) 与 [geo_degrees_distance.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/geo_degrees_distance.cpp>) 提供对内部量、阈值与原始分的直接反例；[mips_distance_transform.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/mips_distance_transform.cpp>) 说明另一个值和最小分边界。
- [distance_calculator_test.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/tests/tensor/distance_calculator/distance_calculator_test.cpp>) 包含平方距离、映射轴的接受与拒绝及缺失文档的测试；[distance_calculator_bundle.cpp](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/features/distance_calculator_bundle.cpp>) 展示查询对象可达性及创建异常实际在调用方被处理。

## 参考

- [距离与邻近性特征参考](https://docs.vespa.ai/en/reference/ranking-expressions.html#distance-and-closeness)：用于对照原始排序分、距离和 closeness 的语境；本页入口数值和边界以列出的源码为准。
- [张量指南](https://docs.vespa.ai/en/tensor-user-guide.html)：索引张量中混合维度与映射轴的背景；此处接受矩阵和计算推断引用的仍是测试及实现。
- [距离函数访问适配](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/distance_function_vector_access.h>) 与 [临时向量存储](<D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/tensor/temporary_vector_store.h>)：分别用于查询/插入绑定和细胞转换的核对，不能单由存储 cell type 推断工作值。

## 与主核 / AI 的关系

主核可以借鉴把度量语义、预处理与细胞生命周期分层的做法：批量查询绑定查询，一次绑定同时定下范数、坐标或量化状态；打分和最近子空间输出分开。尤其要为量化查询准备同坐标系，并把阈值放进内部单位。高维距离求和还容易受到浮点舍入、范数、负数与范围影响；本页公式说明方向，不能代替精度评估。对 ANN 外层的元数据过滤、节点召回和返回数，距离计算器只是比较步骤；观察每次距离的计数也不能直接说明一次查询总体计算量。要查整段程序对某批数据的数值适用性，应从具体工厂、配置和测试确认真实路径，不把未量化和量化、内部距离和输出分数混为同一等级。
