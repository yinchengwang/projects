---
project: vespa
feature: dotproduct-item
title: DotProductItem：查询向量与字段点积项
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/DotProductItem.java
    symbols: [DotProductItem, getItemType, toProtobuf, hasOnlyLongs, ItemType]
  - path: container-search/src/main/java/com/yahoo/prelude/query/WeightedSetItem.java
    symbols: [WeightedSetItem, addToken, addInternal, getTokens, getIndexName, CopyOnWriteHashMap]
  - path: searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp
    symbols: [handle, addDotProduct, fillTermProperties, ItemDotProductOfString, ItemDotProductOfLong]
  - path: searchlib/src/vespa/searchlib/query/tree/termnodes.h
    symbols: [DotProduct, MultiTerm, Term, addTerm]
  - path: searchlib/src/vespa/searchlib/queryeval/dot_product_blueprint.h
    symbols: [DotProductBlueprint, addTerm, getNextChildField, createLeafSearch, createFilterSearchImpl, calculate_flow_stats]
  - path: searchlib/src/vespa/searchlib/queryeval/dot_product_blueprint.cpp
    symbols: [DotProductBlueprint, addTerm, createLeafSearch, createFilterSearchImpl, sort, fetchPostings]
  - path: searchlib/src/vespa/searchlib/queryeval/dot_product_search.cpp
    symbols: [DotProductSearchImpl, doSeek, doUnpack, SingleTermDotProductSearch, create, setRawScore, get_weight]
  - path: searchlib/src/vespa/searchlib/features/dotproductfeature.cpp
    symbols: [DotProductBlueprint, setup, prepareSharedState, createExecutor, createQueryVector, createFromObject, execute]
  - path: searchlib/src/vespa/searchlib/features/dotproductfeature.h
    symbols: [DotProductBlueprint, wset, IntegerVector, StringVector, EnumVector, DotProductExecutorBase, syncMap]
---

# DotProductItem：查询向量与字段点积项

## 先讲个场景

你给一篇文档存了一组标签和权重，比如 `tags` 字段里 `[5:3, 7:1, 12:2]`——数字 5、7、12 是标签 id，冒号后面是这篇文档在该标签上的强度。现在你想按一组查询词的权重给候选打分：查询里给 `5:2, 7:4`，希望文档的得分是 `3×2 + 1×4 = 10`，也就是两组带权集合的内积。这就是 `DotProductItem` 的用武之地：它在查询里带一个"词 → 权重"的映射，对每篇候选文档，把命中的词项权重与文档字段里的权重相乘再累加，得到一个标量。

这里有个很容易踩空的认知偏差需要一开始就澄清。很多人把 `dotProduct` 和向量近邻的 `nearestNeighbor` 混成一件事，以为点积项也是拿查询张量去和"张量属性"算内积。源码事实并非如此：`DotProductItem` 继承的是 `WeightedSetItem`，它操作的是**带权词集合**，序列化成 protobuf 的 `ItemDotProductOfString` 或 `ItemDotProductOfLong`；内容侧的 `dot_product` 排序特征作用于**加权集合（wset）或数组（array）属性**，而不是稠密张量字段。稠密张量的近邻走的是另一条链（`NearestNeighborItem` + HNSW）。这一页讲清楚带权集合点积这条链：从 Java 查询项的权重映射，到 C++ 的 `DotProductSearch` 迭代器怎么在候选上累加分数，再到 `dotProduct` 排序特征怎么从查询属性里取向量。

<figure class="wiki-viz" data-viz="vespa-dotproduct-reference-graph" data-kind="graph-relate" data-title="点积项到查询向量与字段属性的引用关系：项只存字段名与权重映射"></figure>

## 一句话职责

`DotProductItem` 是一个带权词集合查询项：容器侧把它序列化成 `ItemDotProductOfString` / `ItemDotProductOfLong`，内容侧 `DotProductBlueprint` 为每个词建叶子迭代器并保留权重，求值期 `DotProductSearch` 按文档把命中词的"查询权重 × 字段权重"累加成 raw score，交给排序或作为过滤判据。

## 机制是什么

### 它是查询项，也是打分源

`DotProductItem` 有两副面孔。作为**匹配项**，它像 Or 一样工作：文档只要命中词集合里的任一词就算命中，`DotProductSearch::doSeek` 用一组子迭代器推进到下一个有命中词的文档。作为**打分源**，`doUnpack` 把命中词的"查询权重 × 文档权重"累加，通过 `_tmd.setRawScore(docId, score)` 写进 term field match data，供后续排序特征读取。这两个角色共用同一次倒排访问——匹配时已经把子迭代器 seek 到位，打分时不必再扫一遍。

### 稠密张量近邻是另一条链

必须把边界画清楚：`nearestNeighbor(field, tensorName)` 引用的是**查询张量特征**，配合声明成张量属性的字段，走 HNSW 图搜索（`NearestNeighborItem` + `nearest_neighbor_blueprint`）。而 `dotProduct` 走的是带权集合/数组属性，查询向量来自查询属性里的一个 property（可以是字符串形式的 `{key:weight}` 映射，也可以是张量 blob 解码出的稠密数组），由 `DotProductBlueprint::prepareSharedState` 一次性解析后存进 object store，再由 executor 在每篇候选上算内积。两者都叫"点积"，但数据结构、索引形态与执行器完全不同。

### 权重是整数，分数是浮点

查询项的权重是 `Map<Object, Integer>`，`addInternal` 要求权重至少为 1，重复词保留较大的那个。文档侧字段的权重来自 `WeightedValue` 的 `weight()`，类型依属性而定（整数或字符串键）。C++ 求值期把查询权重 `int32_t` 转成 `double` 再与文档权重相乘累加——`dot_product_search.cpp` 里 `double tmp = _weights[child]; tmp *= _children.get_weight(child, docId); score += tmp;`。所以最终 raw score 是浮点，即使输入权重都是整数。

### 它不解决什么

它不做归一化——内积随文档字段长度和查询词数增长，不能当余弦相似度用。它不做过滤下推之外的剪枝——作为过滤器时退化成 Or 过滤（`create_atmost_or_filter`），没有分数累加。它不负责把结果排序——只产出 raw score，排不排、怎么排由 rank profile 决定。它也不校验字段类型——类型不匹配时 `createFromObject` 落到 `SingleZeroValueExecutor`，报一条 issue 然后返回 0，而不是在配置期报错。

## 数据结构长什么样

### 容器侧：一个词到整数的映射

`DotProductItem extends WeightedSetItem`，后者持有一个 `CopyOnWriteHashMap<Object, Integer> set` 和 `String indexName`。`addToken(long, int)` / `addToken(String, int)` 写进映射，`addInternal` 用 `put` 并在旧值更大时回写旧值——所谓"重复词保留最大权重"。`getTokens()` 返回映射的迭代器，`getNumTokens()` 返回词数。`DotProductItem.getItemType()` 返回 `ItemType.DOTPRODUCT`，`getName()` 沿用父类。`toProtobuf` 分两条路：`hasOnlyLongs()` 为真写 `ItemDotProductOfLong`，每个词是 `PureWeightedLong`（`setValue(long)` + `setWeight(int)`）；否则写 `ItemDotProductOfString`，每个词是 `PureWeightedString`。两条路都先 `ToProtobuf.buildTermProperties(this, getIndexName())` 写字段属性——`indexName` 就藏在这里。

### 内容侧：节点树与蓝图里的权重向量

反序列化的 `proto_tree_converter.hpp` 里两个 `handle` 重载分别读 `ItemDotProductOfString` / `ItemDotProductOfLong`，`fillTermProperties` 取出 `index_view`、`uniqueId`、`weight`、`noRankFlag`、`noPositionDataFlag`，然后 `_builder.addDotProduct(arity, index_view, uniqueId, weight)` 建出 `DotProduct` 节点，再逐词 `dp.addTerm(value, query::Weight(weight))`。`termnodes.h` 里 `DotProduct` 继承 `QueryNodeMixin<DotProduct, MultiTerm>` 与 `Term`——它既是多词项容器，又是一个可打分的 term。

`BlueprintBuilderVisitor.visit(ProtonDotProduct&)` 走 `buildTerm(n)`，最终落成 `queryeval::DotProductBlueprint`。它持有 `MatchDataLayout _layout`、`std::vector<int32_t> _weights`、`std::vector<Blueprint::UP> _terms`——权重与孩子按下标对齐，与 WeakAnd 的 `_weights` 是同一种纪律。`reserve(n)` 预分配三个容器，`addTerm(term, weight, estimate)` 累加孩子的命中估计并 push 权重与孩子，`createLeafSearch` 检查 `tfmda.size() == 1`、`getState().numFields() == 1`，为每个孩子建 `TermFieldMatchData` 后调 `DotProductSearch::create`。

<figure class="wiki-viz" data-viz="vespa-dotproduct-accumulate-machine" data-kind="step-machine" data-title="对候选逐个算内积并累加的推进过程：每篇候选算一次内积、结果进排序特征"></figure>

### 迭代器侧：一把左堆管所有命中词

`DotProductSearchImpl` 持有 `TermFieldMatchData& _tmd`、`Weights _weights`、`std::vector<uint32_t> _termPos`、`CmpDocId _cmpDocId`（按 `_termPos` 比较）、`std::vector<ref_t> _data_space` 和三个指针 `_data_begin` / `_data_stash` / `_data_end`，里面装着还没处理完的孩子下标。`initRange` 把所有孩子 push 进一个左堆，`doSeek` 反复把堆顶孩子的 `_termPos` seek 到目标 docid，再用 `HEAP::adjust` 重新排序，直到堆顶孩子的位置不小于 docid。只有单孩子时走 `SingleTermDotProductSearch`，直接把孩子的 raw score 乘以 `_weight` 写回。

### 排序特征侧：查询向量的四种解析形态

`features::DotProductBlueprint` 的 `setup(params)` 读两个参数：`params[0]` 是属性名、`params[1]` 是查询向量名，并生成两个 key（`_attrKey`、`_queryVectorKey`）。`prepareSharedState` 从 object store 取属性与查询向量；`createQueryVector` 按属性类型解析：数组属性优先查 `<base>.<queryVector>.tensor` property 当作张量 blob 解码，否则用 `ArrayParser::parsePartial` 解析稀疏数组；加权集合属性用 `WeightedSetParser::parse` 解析成 `IntegerVector` / `StringVector` / `EnumVector`。解析结果是一个 `fef::Anything` 对象，跨候选共享，避免每篇文档重复解析查询向量。

### 查询向量的内存表示：vector 与 hash map 双份

`dotproductfeature.h` 里查询向量统一落成 `VectorBase<DimensionVType, DimensionHType, ComponentType>`：一份 `_vector` 是按输入顺序排的 `(dimension, component)` 对，另一份 `_dimMap` 是 `vespalib::hash_map`，把维度（整数、字符串指针或枚举句柄）映射到权重分量。`syncMap()` 负责从 `_vector` 重建 `_dimMap`，分配容量时按 `_vector.size() * 2` 预留以减少冲突。执行期用 `_dimMap.find(values[i].value())` 查维度——这是 O(1) 查找，而不是拿查询词逐个扫文档字段。整数维度用 `IntegerVectorT<T>`（`T` 可为 `int8_t` / `int32_t` / `int64_t`），字符串维度用 `StringVector`，枚举维度用 `EnumVector`，后者通过 `attribute->findEnum(label, e)` 把字符串标签转成 `EnumHandle`，只在有稳定枚举的属性上可用。

### 稀疏数组的 indexes 与 scratch 缓冲

数组属性的查询向量还有一套稀疏表示：`ArrayParam<T>` 同时存 `values` 与 `indexes` 两个向量。`parseVectors` 先按 `ArrayParser::parsePartial` 读出 `(值, 下标)` 列表并排序，再判断稀疏程度——若 `(最大下标 + 1) / 词数 < 10`，就分配一个到最大下标的稠密 `values` 数组按下标填值；否则把值与下标分别压进两个向量。`SparseDotProductExecutorBase` 持有一个 `_scratch` 缓冲，`getAttributeValues(docid)` 时按 `queryIndexes` 从属性值里挑出对应位置填进 scratch，再交给 `hwaccelerated::dot_product` 计算。这套表示让"查询只关心少数维度"时不必为文档的全部数组长度买单，代价是多一次按索引取值。

### 执行器的类型分派矩阵

`createFromObject` 按属性的 `CollectionType` 与 `BasicType` 二次分派：数组属性支持 `INT8` / `INT32` / `INT64` / `FLOAT` / `DOUBLE` 五种基本类型，分别落到 `createForDirectArray<T>`；加权集合属性先按 `hasEnum()` 分枚举与非枚举两路，枚举走 `DotProductExecutorByEnum`，非枚举再按字符串/整数类型落到 `DotProductByWeightedSetReadViewExecutor` 或 `IntegerVectorT<T>` 版本。查询向量只有一个词时还有 `SingleDotProductByWeightedValueExecutor` / `SingleDotProductExecutorByEnum` 短路——它们遍历文档的加权值，找到唯一匹配的键就返回一次乘法，找不到返回 0。这份矩阵解释了为什么"字段声明成张量"不会命中点积特征：那里没有 wset 或 array 的 `CollectionType`，分派落不到任何分支，直接给 0 分。

## 怎么实现的

### 第一步：容器侧构造与序列化

用户在 YQL 里写带权词集合，`YqlParser` 造出 `DotProductItem`，逐词 `addToken(key, weight)`。序列化时 `hasOnlyLongs()` 决定 protobuf 消息类型：全整数键写 `ItemDotProductOfLong`，否则写 `ItemDotProductOfString`。字段属性由 `buildTermProperties` 带上，包含 `index_view` 与 `uniqueId`。这与 `nearestNeighbor` 的序列化路径完全不同——后者写的是 `ItemNearestNeighbor`，携带字段名与查询张量名。

### 第二步：反序列化成节点树

`proto_tree_converter.hpp` 的两个 `handle` 重载读回权重映射，调 `addDotProduct(arity, ...)` 建 `DotProduct` 节点并逐词 `addTerm`。`fillTermProperties` 还处理两个开关：`noRankFlag` 让节点 `setRanked(false)`，`noPositionDataFlag` 让节点 `setPositionData(false)`——前者决定这个项是否参与打分，后者决定是否需要位置数据。这两处是"作匹配项 vs 作排序项"语义分叉的源头。

### 第三步：蓝图构建与权重对齐

`BlueprintBuilderVisitor.visit(ProtonDotProduct&)` 走 `buildTerm(n)`，造出三个容器对齐的 `DotProductBlueprint`。`createLeafSearch` 为每个孩子建 `TermFieldMatchData`，把孩子的 sub_search 与权重一起交给 `DotProductSearch::create`。`createFilterSearchImpl` 走 `create_atmost_or_filter`：作为过滤器时，点积项退化成"命中任意词即可"的 Or 过滤，不再算分数。这个分流解释了为什么同一查询项在不同位置会有完全不同的代价。

### 第四步：单孩子短路

`DotProductSearch::create` 先看 `childMatch.size()`：等于 1 时直接返回 `SingleTermDotProductSearch`。它的 `doSeek` 只是转发孩子的 `doSeek`，`doUnpack` 里 `_tmd.setRawScore(docid, _weight * _childTmd.getWeight())`——一次乘法，没有堆、没有循环。这是对"只有一个查询词"的常见情况做的特化，省掉堆操作的开销。

### 第五步：多孩子的左堆推进

多孩子时，`DotProductSearchImpl` 用左堆维护"当前 docid 最小的孩子"。`doSeek(docId)` 先把 `_data_stash` 之后所有未入堆的孩子 seek 到 docId 并 push，然后循环：若堆顶孩子的 `_termPos` 小于 docId，就把它 seek 到 docId 并 `HEAP::adjust`；直到堆顶位置不小于 docId，`setDocId(_termPos[front])`。这样每次 seek 只推进最落后的那个孩子，而不是扫描所有孩子——代价随需要推进的词项数增长，不是固定 O(m)。

### 第六步：解包时累加内积

`doUnpack(docId)` 判断 `!_field_is_filter && !_tmd.isNotNeeded()`，若成立，反复从堆顶取出 `_termPos == docId` 的孩子，`score += _weights[child] * _children.get_weight(child, docId)`，最后 `_tmd.setRawScore(docId, score)`。若字段是过滤器或 match data 不需要，则走 `_tmd.resetOnlyDocId(docId)`——不算分。`_field_is_filter` 来自蓝图的 `getState().fields()[0].isFilter()`，这是"同名查询项在匹配位置与排序位置代价不同"的直接体现。

### 第七步：排序特征的计算路径

独立于查询项，`features::DotProductBlueprint::setup` 声明一个 `scalar` 输出，描述写的是"The result after calculating the dot product of the vector represented by the weighted set and the vector sent down with the query"。`execute` 在 `DotProductExecutorBase` 里：对加权集合，遍历文档的 `WeightedValue` 列表，用 `getDimMap().find(values[i].value())` 在查询向量里查同名维度，命中就 `val += weight × queryValue`；对数组属性，用 `vespalib::hwaccelerated::dot_product(&_queryVector[0], values.data(), commonRange)` 算定长数组的内积，长度取两者较小值。稀疏数组另有 `SparseDotProductExecutorBase`，按 `queryIndexes` 从属性值里挑出对应位置再点积。

### 第八步：类型不匹配的降级

`createFromObject` 按 `attribute->getCollectionType()` 和 `getBasicType()` 分发到五种数组类型与整数/字符串/枚举加权集合。若属性既不是数组也不是加权集合，或基本类型不在支持列表，`createExecutor` 报 `Issue::report("dot_product feature: The attribute vector '%s' was not found ...")` 或类型不支持的 issue，然后返回 `SingleZeroValueExecutor`——静默给出 0 分。这是 Vespa 排序特征一贯的降级风格：配置期不拦，运行期给默认值并记 issue，避免一个字段配置错误拖垮整条查询。

<figure class="wiki-viz" data-viz="vespa-dotproduct-match-vs-rank" data-kind="state-diff" data-title="点积作匹配项与作排序项的语义差异：同样权重，一个决定进不进结果，一个只决定分高低"></figure>

## 一次操作里数据怎么变

设字段 `tags` 是整数加权集合属性，文档 d 存 `5:3, 7:1, 12:2`；查询项权重是 `5:2, 7:4`，走排序位置（非过滤器）。看数据怎么从 Java 映射走到 raw score。

1. **构造**：`DotProductItem.addToken(5, 2)` 与 `addToken(7, 4)` 写进 `CopyOnWriteHashMap`，`indexName` 设为 `tags`。此时没有任何文档被访问。
2. **序列化**：`hasOnlyLongs()` 为真，写 `ItemDotProductOfLong`，`weightedLongs` 两项分别是 `{value:5, weight:2}` 与 `{value:7, weight:4}`，`properties` 里带 `index_view=tags`。
3. **反序列化**：`handle(ItemDotProductOfLong)` 读回两项，`addDotProduct(2, tags, ...)` 建 `DotProduct` 节点，`addTerm(5, Weight(2))`、`addTerm(7, Weight(4))`。
4. **蓝图**：`DotProductBlueprint` 的 `_weights = [2, 4]`，`_terms` 是两个叶子蓝图，`_layout` 给每个孩子分配一个 `TermFieldMatchData`。`calculate_flow_stats` 用 `OrFlow::estimate_of` 估算命中量。
5. **seek**：`DotProductSearchImpl::doSeek` 把两个孩子的倒排迭代器推进到文档 d。词 5 命中（文档权重 3），词 7 命中（文档权重 1），词 12 不在查询里所以没有对应孩子。
6. **unpack**：从堆里取出两个命中孩子，算 `2×3 = 6` 与 `4×1 = 4`，`score = 10`，`_tmd.setRawScore(d, 10.0)`。这一步的代价正比于命中词数——文档命中查询词越多，累加次数越多。
7. **排序**：后续 rank profile 读这个 raw score，与其他特征组合成最终分。点积项本身不决定排名，只提供标量输入。

整条链里最值得记住的是**权重只在两个地方出现**：查询侧的 `_weights`（来自 protobuf 的 `PureWeightedLong/String.weight`）和文档侧的 `get_weight(child, docId)`（来自属性列的 `WeightedValue.weight()`）。内积就是这两组数在命中词上的逐项相乘再求和，没有别的隐含步骤。

再把两条路径的规模代价放在一起看会更清楚。查询项路径上，`DotProductSearch` 的 seek 只推进倒排里落后的词项，代价与"需要推进几次才能把命中词对齐到同一 docid"成正比：两个高频词几乎同步命中时，每篇候选只多几次 seek；一个词很稀疏时，另一个词要被反复推进，代价接近稀疏词的命中数。排序特征路径上，`DotProductExecutorBase::execute` 对每篇候选遍历它的全部加权值，用哈希 map 查查询向量——代价是 O(文档字段长度)，与查询词数无关。两条路径都在"每篇候选"这个粒度上算分：这就是点积项代价随候选数线性增长的机械原因——候选从 1 万涨到 10 万，seek 与 execute 的调用次数同步涨十倍，没有任何摊销。

也可以对照稀疏数组的路径。若字段是 `array<int>` 而非 wset，`createForDirectArray` 走 `hwaccelerated::dot_product(&_queryVector[0], values.data(), commonRange)`，长度取查询与文档两者的较小值；若查询只给少数下标，`SparseDotProductByArrayReadViewExecutor` 按 `queryIndexes` 从文档数组里挑值填进 `_scratch`，内积只在挑出的位置上算。这两种形态都没有额外的索引结构，内积就是一次线性扫描——这也是为什么它适合标签、-category 这类短列表，而不是上千维的稠密向量。

## 关键取舍

**匹配项 vs 排序项。** 同一个 `DotProductItem` 放在查询树的不同位置，语义完全不同：作匹配项时它只决定文档进不进候选集，`_field_is_filter` 为真走 `resetOnlyDocId`，不算分；作排序项时它才累加 raw score。放错位置会丢掉大量本该参与排序的候选——这是这一机制最容易误用的地方。

**多孩子堆 vs 单孩子短路。** 一个查询词时走 `SingleTermDotProductSearch`，一次乘法；多个词时用左堆推进，每次只动最落后的孩子。这个分叉让"标签点积"这种词数不多的场景几乎没有堆开销，而长查询也不会退化成逐词全扫。

**整数权重 vs 浮点分数。** 输入权重是整数（查询侧 `Integer`、文档侧 `WeightedValue` 依属性类型），但累加用 `double`。好处是分数不会溢出，代价是与"纯整数打分"相比多一层转换，且不同基本类型的属性（int8/int32/int64/float/double）走不同的执行器模板。

**运行期降级 vs 配置期报错。** 字段类型不支持时返回 `SingleZeroValueExecutor` 并记 issue，而不是让应用包发布失败。这让一个字段的配置错误局限在这一条查询特征上，代价是错误很隐蔽——查询能跑，只是分数恒为 0，要看日志里的 issue 才发现。

## 边界与常见误解

- **以为点积项操作张量属性，其实它操作加权集合或数组属性。** `DotProductItem` 继承 `WeightedSetItem`，`dotProduct` 特征的 `createFromObject` 只分发 wset 与 array；稠密张量近邻是 `nearestNeighbor` + HNSW 那条独立链路。把两者混为一谈会导致字段声明错误、查询静默返回 0 分。

- **以为 `dotProduct` 和 `nearestNeighbor` 可以互换，其实一个算内积一个走图。** 前者是显式的带权词内积，结果是可解释的标量；后者是近似最近邻搜索，返回按距离排序的文档。它们甚至用不同的 protobuf 消息与不同的蓝图。

- **以为查询项一定会打分，其实作过滤器时完全不算。** `DotProductBlueprint::createFilterSearchImpl` 走 `create_atmost_or_filter`，`DotProductSearchImpl` 在 `_field_is_filter || _tmd.isNotNeeded()` 时只 `resetOnlyDocId`。同一项放在过滤位置与排序位置，代价和结果都不同。

- **以为权重可以设 0 或负数，其实 `addInternal` 要求至少为 1。** 重复词保留较大的权重。想表达"不相关"应该不放这个词，而不是放一个权重 0 的词。

- **以为多孩子时会逐个全扫，其实用左堆只推进最落后的那个。** `doSeek` 循环里只对堆顶孩子 `seek` 并 `adjust`，命中词的推进次数与分析粒度相关，不是固定 O(词数)。

- **以为查询向量每次按文档重新解析，其实 `prepareSharedState` 只解析一次存进 object store。** `createQueryVector` 按属性类型解析成 `fef::Anything`，跨候选共享；executor 只从 store 取出来用。

- **以为字段类型不配会报错拦下查询，其实会静默返回 0 分并记 issue。** `createExecutor` 的兜底是 `SingleZeroValueExecutor`。排查"点积永远是 0"时先看日志里的 `dot_product feature` issue，而不是怀疑权重写错。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/DotProductItem.java` | `DotProductItem` | 带权词集合查询项与两条 protobuf 序列化路径 |
| `container-search/src/main/java/com/yahoo/prelude/query/WeightedSetItem.java` | `WeightedSetItem` | 词到整数权重的映射与重复词取最大 |
| `searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp` | `handle` | 反序列化点积项、建 `DotProduct` 节点 |
| `searchlib/src/vespa/searchlib/queryeval/dot_product_blueprint.cpp` | `DotProductBlueprint` | 权重对齐、叶子迭代器与过滤分流 |
| `searchlib/src/vespa/searchlib/queryeval/dot_product_search.cpp` | `DotProductSearchImpl` | 左堆推进与 raw score 累加 |
| `searchlib/src/vespa/searchlib/features/dotproductfeature.cpp` | `DotProductBlueprint` | 查询向量解析、执行器选择与类型降级 |
| `searchlib/src/vespa/searchlib/features/dotproductfeature.h` | `wset` | 查询向量的整数/字符串/枚举表示 |

## 参考

- [Vespa 文档：dotProduct 排序特征](https://docs.vespa.ai/en/reference/rank-features.html)：点积特征的声明方式与查询向量属性写法。
- [Vespa 文档：加权集合属性](https://docs.vespa.ai/en/reference/schema-reference.html)：weighted set 字段的声明与权重语义。
- [Vespa 源码：dot_product_search.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/dot_product_search.cpp)：点积迭代器的推进与累加实现。

## 与主核 / AI 的关系

点积项是把"显式特征权重"注入检索的典型：查询侧给一组带权词，文档侧存一组带权标签，内积给出一个可解释的标量分。与向量近邻相比，它的分数能逐项拆解——哪几个词贡献了多少一目了然，这在需要可解释排序的场景（广告、推荐、规则混合）很有价值。

五条工程启示：其一，**先分清机制再起名**——"点积"既可以是带权词内积，也可以是向量近邻，名字相同不等于数据结构相同。其二，**匹配与打分要分离开关**——同一项在过滤位置和排序位置代价天差地别，接口应让这个区别显式可见。其三，**共享查询状态只解析一次**——`prepareSharedState` 把查询向量放进 object store，避免每篇候选重复解析。其四，**少孩子走短路**——单孩子直接乘法、多孩子才用堆，是"常见情况最优化"的务实取舍。其五，**降级要可观测**——静默返回 0 分必须配 issue 日志，否则错误会伪装成"分数就是低"。
