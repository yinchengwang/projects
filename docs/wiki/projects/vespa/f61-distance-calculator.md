---
project: vespa
feature: distance-calculator
title: DistanceCalculator：按属性配置选距离函数并逐候选计算
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/distance_calculator.h
    symbols: [DistanceCalculator, calc_raw_score, calc_with_limit, calc_closest_subspace, distances_computed, make_with_validation, has_single_subspace]
  - path: searchlib/src/vespa/searchlib/tensor/distance_calculator.cpp
    symbols: [supported_tensor_type, is_compatible, make_with_validation, for_query_vector]
  - path: searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp
    symbols: [make_distance_function_factory, make_quantized_distance_function_factory]
  - path: searchlib/src/vespa/searchlib/tensor/bound_distance_function.h
    symbols: [BoundDistanceFunction, calc, calc_with_limit]
  - path: searchlib/src/vespa/searchcommon/attribute/distance_metric.h
    symbols: [DistanceMetric]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.cpp
    symbols: [DenseTensorAttribute, get_vector, get_vectors]
---

# DistanceCalculator：按属性配置选距离函数并逐候选计算

## 先讲个场景

给每个文档存一个 384 维的张量属性，查询时再带一个同样形状的查询向量。近似近邻检索的算子先只给出候选文档号；要真正知道「这个候选离查询向量多远」，靠的是原生距离特征，它背后就是 `DistanceCalculator`。

构造它在一次查询里只做一次：看属性自己声明的是欧氏距离、角度距离还是内积，从工厂取出对应的距离函数工厂，并用查询张量绑定左手边。之后每个候选文档号送进 `calc_raw_score(docid)`，计算器按文档号从属性里取出这条文档的向量，交给已经绑定的函数求出内部距离，再换算成 raw score 返回。同一个对象被这次查询下的所有候选复用，而 `_distances_computed` 记录它一共算过多少次距离，可以用来观察筛选阶段是否真的把计算次数压了下去。如果文档的这个属性没有填，计算器不会把它当成零距离，而是返回该度量的最差分，候选自然排在末尾。读这页时请始终记住两件事：距离函数由属性配置选定，而不是由查询临时指定；返回给排序的是换算后的分数，而不是原始距离。

## 一句话职责

`DistanceCalculator` 把一个 `ITensorAttribute` 和一个查询张量绑在一起：按属性（或其近邻索引）的距离函数工厂选出距离函数，按文档号取出该文档向量，与查询向量求「内部距离」并换算成 raw score；对多子空间属性，返回各子空间里最好的一个 raw score。

## 机制是什么

### 距离函数从哪来：属性说它自己怎么算

计算器的构造器里最关键的两行：`auto* nns_index = _attr_tensor.nearest_neighbor_index();` 然后 `auto& dff = nns_index ? nns_index->distance_function_factory() : attr_tensor.distance_function_factory();`。有近邻索引（HNSW 等）就用索引的工厂，否则退回属性自己的工厂——属性持有的是由 `TensorAttribute` 构造时创建的 `_distance_function_factory`，其入参是 `cfg.distance_metric()`、`cfg.tensorType().cell_type()`、维数和量化参数。接着 `_dist_fun = dff.for_query_vector(query_tensor_in.cells());`。

工厂接口 `DistanceFunctionFactory` 有两个方法：`for_query_vector` 把查询向量绑定为左手边（LHS），`for_insertion_vector` 把入库向量绑定为 LHS；注释说明它允许工厂持有全局状态，而返回的 `BoundDistanceFunction` 持有「某一个向量的状态」。角度距离的绑定对象在构造时就预计算 `_lhs_norm_sq`，内积变换在构造时计算查询向量的额外维，所以绑定是有成本的，正因如此计算器在查询开始前绑一次，而不是每个候选都绑。

<figure class="wiki-viz" data-viz="vespa-distance-calculator-dist" data-kind="matrix-grid" data-title="距离度量与 raw score 方向对照矩阵"></figure>

### 八种距离度量与它们的方向

`DistanceMetric` 枚举有七个取值：`Euclidean`、`Angular`、`GeoDegrees`、`InnerProduct`、`Hamming`、`PrenormalizedAngular`、`Dotproduct`。`make_distance_function_factory(variant, cell_type)` 按值分派：欧氏 → `EuclideanDistanceFunctionFactory`，角度 → `AngularDistanceFunctionFactory`，`InnerProduct` 与 `PrenormalizedAngular` 都落到 `PrenormalizedAngularDistanceFunctionFactory`，`Dotproduct` 落到 `MipsDistanceFunctionFactory`，`GeoDegrees` → `GeoDistanceFunctionFactory`，`Hamming` → `HammingDistanceFunctionFactory`。每种又按 `CellType` 分别实例化 `double`、`float`、`Int8Float`、`BFloat16` 模板；未命中的 cell 类型回退到 `float` 特化。

### 内部距离与 raw score 是两层数

`BoundDistanceFunction::calc(TypedCells rhs)` 的注释是「calculate internal distance (comparable)」——内部距离是**可比较**的，越小越近；`DistanceConverter::to_rawscore(double distance)` 把它变成 raw score 供排序特征使用，默认 `min_rawscore()` 为 `0.0`。几种典型换算：欧氏内部距离是平方欧氏距离，`to_rawscore` 先 `sqrt` 再 `1/(1+d)`；角度内部距离是 `1 - cos`（范围 0..2），raw score 取 `acos` 得到夹角弧度再 `1/(1+angle)`；汉明距离（不同分量个数）用 `1/(1+distance)`；地理距离用 `1/(1+d_km)`；`Dotproduct` 的内部距离直接是 `-dot`，raw score 是 `-distance` 即点积本身，`min_rawscore` 取 `std::numeric_limits<double>::lowest()`，因为点积可以为负。

### 单子空间：一条向量，一次计算

`calc_raw_score<has_single_subspace>` 的模板参数由调用方给出，`has_single_subspace()` 定义为 `getTensorType().is_dense()`。单子空间路径：`get_vector(docid, 0)` 取该文档的唯一向量；若返回的 `TypedCells` 标记 `non_existing_attribute_value()`，直接返回最差分 `min_rawscore()`，而且**不**增加计数；否则先把计数加一，再返回 `std::max(min_rawscore, _dist_fun->to_rawscore(_dist_fun->calc(cells)))`。也就是说一次单向量求值要经过取数、判断缺值、计算内部距离、换算成对外分数、夹一次下限这五步，缺值在第二步就短路返回。

### 多子空间：逐空间算，取最好

非单子空间路径（混合张量：一个索引维、至少一个映射维，即每个映射标签对应一条向量）：`get_vectors(docid)` 得 `VectorBundle`，`result` 初始为 `min_rawscore()`，对每个子空间 `i` 做 `calc` 再 `to_rawscore`，与 `result` 取较大者；循环结束后 `_distances_computed += vectors.subspaces()`。所以一个含三个子空间的文档，raw score 是三者中最高的那一个，计数一次加三，而不是只加一。

### 带阈值上限的版本：`calc_with_limit`

`calc_with_limit(docid, limit)` 走的是另一条语义：单子空间缺值时返回正无穷（而非最差分），否则计数加一后返回 `_dist_fun->calc_with_limit(cells, limit)`；多子空间时初值正无穷，每个子空间算完取较小者。它的 `limit` 交给具体函数决定能否提前返回——当前各 `Bound*` 实现里的 `calc_with_limit` 大多直接调用 `calc`，注释里写着可优化。`calc_closest_subspace` 则是给每个子空间都算一次，挑内部距离最小的那个子空间号并返回它，供需要「查询向量最像哪个标签」的场合使用。

### 校验入口：`make_with_validation`

静态工厂先 `attr.asTensorAttribute()`，为空抛「Attribute is not a tensor」；再取 `unquantized_tensor_type()` 判 `supported_tensor_type`：要么是单维稠密张量，要么是恰好一个索引维且有至少一个映射维的混合张量，否则抛「Attribute tensor type (%s) is not supported」。查询张量必须 `is_dense()`，否则抛「Query tensor type (%s) is not a dense tensor」。最后 `is_compatible` 比较双方的 `indexed_dimensions()` 是否相等，不等抛「are not compatible」。

## 数据结构长什么样

### `DistanceCalculator` 的四个成员

| 成员 | 类型 | 含义 |
|---|---|---|
| `_attr_tensor` | `const tensor::ITensorAttribute&` | 属性张量的只读引用，按 docid 取向量 |
| `_query_tensor` | `const vespalib::eval::Value*` | 指向本次查询的查询张量，只用于构造时绑定 |
| `_dist_fun` | `std::unique_ptr<BoundDistanceFunction>` | 已绑定查询向量的距离函数，含度量的全部算法与状态 |
| `_distances_computed` | `size_t` | 累计求值次数，单子空间 +1，多子空间 +subspaces |

注意 `_query_tensor` 是裸指针，计算器不拥有查询张量；`_dist_fun` 独占持有绑定对象。`function()`、`attribute_tensor()`、`query_tensor()` 是只读访问器，`query_tensor()` 里带 `CHECK(_query_tensor != nullptr)`。`BoundDistanceFunction` 的接口注释明确要求它「single thread only，非线程安全」，绑定对象内部可能持有临时的 `TemporaryVectorAccess` / `TemporaryVectorStore`。

### 工厂与度量的分派表

`make_distance_function_factory` 的入口有两个重载：不带量化参数的按 `(DistanceMetric, CellType)` 返回具体模板工厂；带 `vector_dimensions` 与 `std::optional<QuantizationParams>` 的重载在 `quant_params` 有值时转入 `make_quantized_distance_function_factory`，按度量返回 `QuantizedAngularDistanceFunctionFactory`、`QuantizedEuclideanDistanceFunctionFactory`、`QuantizedPrenormalizedAngularDistanceFunctionFactory`、`QuantizedMipsDistanceFunctionFactory`，`GeoDegrees`、`Hamming` 落进 `default` 直接 `abort()`，注释写着「Incompatible distance functions should not be allowed to be deployed」。

### `VectorBundle`：多子空间的取数结果

`VectorBundle` 持有 `_subspaces` 计数与底层单元视图，`subspaces()` 返回计数，`cells(i)` 返回第 i 个子空间的 `TypedCells`。`DenseTensorAttribute::get_vectors(docid)` 取一次 `acquire_entry_ref(docid)` 后由 `_denseTensorStore.get_vectors(ref)` 构造；`get_vector(docid, subspace)` 在 `subspace == 0` 时取该文档的 entry ref，否则用空 `EntryRef()`——单向量路径永远只传 0。

`VectorBundle` 自己不算距离，它只是把「一个文档的多条向量」摊平成可按下标取用的子空间序列，并和 `TypedCells` 一样知道每个子空间的单元类型与长度。计算器拿到它以后的责任只是循环、调用绑定函数、比较分数、累加计数。把「取数」与「算距离」分开的好处是：属性怎样才能高效地按文档取向量属于存储层的事，计算器只依赖 `ITensorAttribute` 的两个取数虚函数，换一种属性实现不需要改计算器。

### 类型校验涉及的三种张量形态

属性侧接受两种形态：一是单维度稠密张量，比如一个查询维度上固定长度的向量，这是最常见的情形；二是混合张量，恰好有一个索引维并至少带一个映射维，映射维的每个标签各对应一条长度等于索引维大小的向量，这就是多子空间的情形。查询张量侧必须是稠密张量，因为查询本来就只有一条向量，不需要映射维。两边还必须拥有相同的索引维集合，校验函数正是拿索引维集合是否相等来判断兼容性的。

基于这个判断，属性若是多维度稠密张量、或者没有任何映射维的稀疏张量、或者索引维不止一个，都会在校验时被拒绝并给出带类型规格的错误消息。查询张量若带了映射维也会被拒绝。这些检查都在真正构造计算器之前完成，避免一个不匹配的类型组合在第一个文档到来时才出现难以理解的数值错误。实际写应用时如果距离特征报出类型不兼容，先对照属性的张量类型声明和查询向量的构造方式，看索引维名字和长度是不是一致。

### raw score 的取值范围与下限

`DistanceConverter::min_rawscore()` 默认 0，`MipsDistanceFunctionFactory` 的对象重写为 `lowest()`。单子空间结果与 `min_rawscore` 取 `max`，所以对非负度量这是无用操作（结果本就 ≥0），对点积则决定缺值返回「最差」而非零。`calc_raw_score` 多子空间的写法：先给 `result` 赋一次 `min_rawscore()`，再与每个子空间的得分取 `max`。

### `TypedCells` 与缺值

`get_vector` 返回 `vespalib::eval::TypedCells`，它带一个「不存在的属性值」标记；计算器用 `cells.non_existing_attribute_value()` 判断文档该属性是否为空。稠密张量属性的实现走 `_denseTensorStore.get_typed_cells(ref)`，当 docid 无 entry ref 时拿到的是这个空标记而不是抛异常。

<figure class="wiki-viz" data-viz="vespa-distance-calculator-calc" data-kind="collection-state" data-title="距离计算器的状态字段与求值推进"></figure>

## 怎么实现的

### 第一步：构造器里选工厂

构造器初始化列表把 `_dist_fun()`、`_distances_computed(0)` 置空，然后取 `_attr_tensor.nearest_neighbor_index()`；若存在，`dff` 引用索引的 `distance_function_factory()`，否则引用属性的同名方法。最后 `_dist_fun = dff.for_query_vector(query_tensor_in.cells()); CHECK(_dist_fun);`。

### 第二步：绑定时把左手边定下来

对每种度量，`for_query_vector(TypedCells lhs)` 都 `std::make_unique<Bound*Distance<TemporaryVectorAccess<FloatType>>>(lhs)`——查询向量被存进临时向量访问器（若输入 cell 类型与模板不同会被转换），或者如角度距离那样在构造器里读 `lhs` 并算出 `_lhs_norm_sq`。这个对象活到计算器析构，期间对所有候选复用。

### 第三步：单子空间取向量

`calc_raw_score<true>(docid)` 首先调用 `_attr_tensor.get_vector(docid, 0)`。这个虚函数在 `DenseTensorAttribute` 里用 `acquire_entry_ref(docid)` 拿 entry ref，再从 store 取单元视图。

### 第四步：缺值走最差分

若 `cells.non_existing_attribute_value()`，立即返回 `_dist_fun->min_rawscore()`，且该次调用不递增 `_distances_computed`。对欧氏、角度等即 0；对点积即 `lowest()`。这解释了为什么缺属性文档在距离特征里排在最末而不是被当作距离为零的完美匹配。

### 第五步：算内部距离

`_dist_fun->calc(cells)` 由绑定对象实现：欧氏调 `squared_euclidean_distance`，角度算 `dot/(sqrt(norm_lhs*norm_rhs))` 再 `1 - cos`，`PrenormalizedAngular` 的 `calc` 返回 `_lhs_norm_sq - dot`，`Mips` 返回 `-dot`（开启额外维时还加 `_lhs_extra_dim * rhs_extra_dim`），汉明对 `Int8Float` 调 `binary_hamming_distance`，地理用 haversine 公式求半正矢值。这些返回值都是「越小越近」的内部距离。

### 第六步：换算 raw score 并夹下限

`_dist_fun->to_rawscore(distance)` 完成到 raw score 的单调映射，然后 `std::max(min_rawscore, ...)` 夹一次下限。`to_rawscore` 与 `convert_threshold` 是每个度量类自己重写的：欧氏把平方距离开方后 `1/(1+d)`；角度把 `1-distance` 夹到 `[-1,1]` 再 `acos`；`PrenormalizedAngular` 先还原余弦再夹再 `1 - cos` 后 `1/(1+cosine_distance)`；汉明 `1/(1+distance)`；地理 `1/(1+d_km)`；点积 `-distance`。

### 第七步：多子空间循环取最好

`calc_raw_score<false>(docid)`：`get_vectors(docid)`，`result = min_rawscore()`，`for i in 0..subspaces`：`calc(vectors.cells(i))` → `to_rawscore` → `result = std::max(result, score)`。最后 `_distances_computed += vectors.subspaces()`。

### 第八步：计数语义

计数只反映「真正送进距离函数的向量数」：单子空间缺值不加；单子空间有值加一；多子空间一次加全部子空间数（即便中途得不出值也不按子空间分别计数）。特点子 `distance` 用它衡量候选文档有多少个真正被算了距离。

### 第九步：带上限的路径

`calc_with_limit<true>` 缺值返回无穷大，否则把 `limit` 透传给 `_dist_fun->calc_with_limit(cells, limit)`；`<false>` 初值无穷大，逐子空间取 `min`，最后同样累加子空间数。与 `calc_raw_score` 的「取最大 raw score」互补：这个版本返回的是「距离下限」，越小越好。

### 第十步：挑最近子空间

`calc_closest_subspace` 遍历所有子空间，维护 `best_distance` 与 `closest_subspace` 的 `std::optional`，首次赋值直接接受，之后严格小于才替换；返回的是子空间号而不是分数。供 `closest` 特征使用，用于混合张量里找与查询最接近的那条向量。

### 第十一步：校验与创建放在一起

`make_with_validation` 一次性完成类型族检查、稠密查询检查、索引维相等检查，返回 `std::make_unique<DistanceCalculator>(*attr_tensor, query_tensor_in)`；任一项失败抛 `vespalib::IllegalArgumentException`。放在一个静态方法里，调用方（如 `distance_calculator_bundle.cpp` 的 `make_distance_calculator`）只需处理一个异常出口。

### 第十二步：特征层如何使用它

`distancefeature.cpp` 里的执行器先 `prepare_shared_state` 准备共享状态（取出 `DistanceCalculatorBundle`），对每个 docId 调 `elem.calc->calc_raw_score<false>(docId)` 得到 `invdist`——特征名是 `distance`，实际值是换算后的 raw score。也就是说同一查询下所有候选共享同一个计算器，距离函数对象只构造绑定一次。

<figure class="wiki-viz" data-viz="vespa-distance-calculator-paths" data-kind="layer-graph" data-title="距离计算器的三条调用路径分层"></figure>

## 一次操作里数据怎么变

设属性是两维的欧氏向量张量，度量选 `Euclidean`，查询向量取 `[1,0]`，参与比较的文档有三条：甲存的是 `[1,0]`，乙存的是 `[0,2]`，丙的这个属性还没有填值。下面按计算器内部的顺序走一遍这次查询对三条候选做的事情。

1. 构造阶段：属性配置的度量是欧氏，工厂返回 `EuclideanDistanceFunctionFactory<float>`；对它调用 `for_query_vector` 得到 `BoundEuclideanDistance<TemporaryVectorAccess<float>>`，查询向量 `[1,0]` 被复制进临时访问器保存起来。
2. 甲：`get_vector` 返回甲的向量单元视图，不是缺值，计数从零变成一；绑定函数算平方距离，两个分量都相同，得零；换算时分母是一加零的平方根，raw score 为一点零；与下限零比较一，返回一点零。
3. 乙：取出 `[0,2]`，计数从一变成二；两个分量的差是负一和正二，平方和是五，开方约二点二三六，raw score 约零点三零九，说明差得越多换算后的分数越小。
4. 丙：取数返回带缺值标记的单元视图，计算器不等计算就返回 `min_rawscore()` 即零，计数仍停在二。三条候选一共只有两次真正的距离计算。
5. 把度量改成点积再看：甲的点积为一，乙的点积为零，丙返回 `lowest()`，也就是双精度里最小的那个负数。排出来的顺序仍是甲、乙、丙，但丙得到的是一个明确的「最差」标记而不是零。
6. 把度量改成角度距离再看：甲的内部距离是零，换算后夹角为零，raw score 为一；乙与查询夹角是直角，内部距离为一，换算后约零点三九零；丙仍走缺值短路。可见同一批向量在不同度量下数值不同，但「越近分数越高」的方向一致。

到这里一次查询的账很清楚：查询向量只在构造时处理一次，每个候选只多做一次取数和一次距离计算，缺值候选因为标记的存在而省掉计算，而计数如实反映了这一点。

## 关键取舍

**每次求值都取向量，不复用中间结果。** 计算器只缓存「绑定后的距离函数」，不缓存任何文档向量。好处是计算器可以安全地服务同一查询下的不同候选而不必持有全部向量，代价是若同一文档被多次询问距离，会再次取数。

**raw score 一律越大越好，内部距离一律越小越好。** `calc` 返回可比较的内部距离，`to_rawscore` 做单调映射后统一成「越大越近」。点积的 raw score 就是点积本身，可正可负，所以它的 `min_rawscore` 是 `lowest()` 而不是默认的 0。

**缺值返回最差分而不是错误。** 让缺失属性的文档仍能得到分数并被排在末尾，查询不至于因为个别文档缺字段而整体失败。

**量化距离函数不覆盖地理与汉明。** 带量化参数时 `make_quantized_distance_function_factory` 对 `GeoDegrees`、`Hamming` 直接 `abort()`，也就是说这几种度量与量化配置组合在部署期就不该存在。

**计算器绑定查询，不可跨查询/跨线程复用。** `BoundDistanceFunction` 的注释要求单线程使用；构造器持有 `const Value*` 指向查询张量，查询对象不能先于计算器销毁。

## 边界与常见误解

- **以为 `distance` 特征返回的是距离值**：它返回 `to_rawscore` 之后的 raw score，越大越近；内部距离才是越小越近。
- **以为点积的缺值返回 0**：`Dotproduct` 的 `min_rawscore()` 是 `lowest()`，缺值文档排最末；只有欧氏、角度等默认 0 的度量缺值才返回 0。
- **以为 `calc_raw_score` 会对每个候选从头创建距离函数**：绑定在构造器里做一次，之后所有候选共用 `_dist_fun`。
- **以为 `_distances_computed` 等于被调用的 docid 数**：多子空间文档一次调用加 `subspaces()`，缺值文档一次调用加零。
- **以为多子空间的 raw score 是平均值**：取各子空间 raw score 的最大值（`calc_raw_score`），或 `calc_with_limit` 里取最小值（距离空间），都不是平均。
- **以为 `calc_with_limit` 一定提前终止**：当前各 `Bound*` 实现的 `calc_with_limit` 大多直接调 `calc`，没有提前返回，注释里也写着可优化。
- **以为任何张量类型都能用它算**：属性和查询都必须满足 `make_with_validation` 的类型校验，混合张量只允许一个索引维，查询必须是稠密张量，索引维必须相同。
- **以为计算器线程安全**：头文件注明绑定对象单线程使用，计算器持有其 `unique_ptr`，也不是共享对象。
- **以为距离特征的名字叫 `distance` 就返回距离**：它返回的是换算后的 raw score，方向与内部距离相反。
- **以为混合张量的每条向量都会让计数按文档加一**：计数按子空间累加，一条含多个子空间的文档会加多次；而缺值文档一次也不加。
- **以为 `calc_raw_score` 的模板参数决定单子空间还是多子空间**：参数由调用方按属性的稠密与否传入，选错模板会让取数路径与实际属性形态不符。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/distance_calculator.h` | `DistanceCalculator`、`calc_raw_score` | 成员、单/多子空间求值、计数器 |
| `searchlib/src/vespa/searchlib/tensor/distance_calculator.cpp` | `make_with_validation`、`supported_tensor_type`、`is_compatible` | 类型校验与构造 |
| `searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp` | `make_distance_function_factory` | 度量与 cell 类型分派、量化工厂选择 |
| `searchlib/src/vespa/searchlib/tensor/bound_distance_function.h` | `BoundDistanceFunction`、`calc`、`calc_with_limit` | 已绑定函数接口 |
| `searchlib/src/vespa/searchcommon/attribute/distance_metric.h` | `DistanceMetric` | 七种度量枚举 |
| `searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.cpp` | `get_vector`、`get_vectors` | 按 docid 取向量与子空间包 |

## 参考

- [Vespa 文档：Nearest neighbor search](https://docs.vespa.ai/en/nearest-neighbor-search.html)：`distance`、`closeness` 等原生距离特征的语义与 `distance-metric` 配置。
- [Vespa 源码：distance_calculator.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/distance_calculator.h)。
- [Vespa 源码：distance_function_factory.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/distance_function_factory.cpp)。

## 与主核 / AI 的关系

**其一，度量属于数据，不属于查询。** 距离函数由属性的 `distance_metric` 配置决定，计算器不接收度量参数；同一份查询向量配不同度量的属性结果不同。设计这类接口时把度量绑在索引上，查询侧只提供一个向量。

**其二，内部距离与对外分数分开。** 绑定对象先把可比较的内部距离算出来，再统一换算成 raw score，缺值用最差分兜底。对 agent 打分同样可以这样：内部判据负责大小比较，对外接口负责方向统一。

**其三，绑定一次、复用多次。** 查询向量的规范、额外维在绑定时算好，所有候选共享。这种「按查询准备的昂贵状态」与「按候选的廉价状态」分层，是检索系统里常见的成本模型。

**其四，计数器出口可观测。** `distances_computed()` 暴露真实求值次数，可用于诊断过滤与距离计算的先后顺序是否生效。
