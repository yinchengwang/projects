---
project: vespa
feature: nn-index-factory
title: 最近邻索引工厂：按类型选择图实现
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp
    symbols: [DefaultNearestNeighborIndexFactory, make, LevelZeroGenerator, make_random_level_generator, HnswIndexConfig, make_distance_function_factory]
  - path: searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.h
    symbols: [DefaultNearestNeighborIndexFactory, NearestNeighborIndexFactory, make]
  - path: searchlib/src/vespa/searchlib/tensor/nearest_neighbor_index_factory.h
    symbols: [NearestNeighborIndexFactory, DocVectorAccess, NearestNeighborIndex, HnswIndexParams, make]
  - path: searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h
    symbols: [HnswIndexParams, max_links_per_node, neighbors_to_explore_at_insert, distance_metric, multi_threaded_indexing]
  - path: config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java
    symbols: [HnswIndexParams, DEFAULT_MAX_LINKS_PER_NODE, DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT, overrideFrom, maxLinksPerNode]
  - path: config-model/src/main/java/com/yahoo/schema/processing/TensorFieldProcessor.java
    symbols: [isTensorTypeThatSupportsHnswIndex, processIndexSettingsForTensorField, validateHnswIndexParametersRequiresIndexing, setHnswIndexParams]
---

# 最近邻索引工厂：按类型选择图实现

## 先讲个场景

你在 `.sd` 里给一个张量字段写了 `index { hnsw { max-links-per-node: 16 } }`，然后往里喂向量。看起来只是加了一小段配置，但部署时它一路变成了一个 C++ 图索引对象：Java 侧解析出参数、派生出 `attributes.cfg`、内容节点把这个配置转成 C++ 的 `HnswIndexParams`，最后 `TensorAttribute` 构造时调工厂 `make`，拿到一个 `std::unique_ptr<NearestNeighborIndex>`。你并不需要知道底层到底实例化了哪个模板类——调用方从头到尾只认这个接口。但如果张量是稀疏的（带 mapped 维），工厂会选 `HnswIndex<MULTI>`；如果是纯稠密的，就选 `HnswIndex<SINGLE>`。更微妙的是，你写的 `max-links-per-node: 16` 到了图配置里，第 0 层实际用的是 32——工厂自己翻了一倍。这一页就把「一份 schema 参数怎么变成一个具体图索引」这条装配链拆开，说清楚谁在选型、谁在换算、哪几道校验会先把不合法的配置挡在门外。读完你会明白，为什么改一个 `max-links-per-node` 在部署时被要求重建，以及为什么稠密字段和稀疏字段虽然共用一套工厂代码，却落在两个不同的模板实例上——这两件事的答案都藏在工厂那几行看似平淡的 `make` 里。

## 一句话职责

`DefaultNearestNeighborIndexFactory` 是生产环境的近邻索引工厂：它接收向量访问器、维度、稠密/稀疏标志、单元格类型、HNSW 参数与量化参数，造出距离函数工厂和层数生成器，按 `multi_vector_index` 选择 `HnswIndex<SINGLE>` 或 `HnswIndex<MULTI>`，并返回一个 `NearestNeighborIndex` 接口指针给调用方。

## 机制是什么

### 工厂是接口，不是具体索引

`NearestNeighborIndexFactory` 只有一个纯虚方法 `make`，签名收六个入参：`DocVectorAccess& vectors`、`size_t vector_size`、`bool multi_vector_index`、`CellType cell_type`、`HnswIndexParams& params`、`optional<QuantizationParams>& quant_params`，返回 `unique_ptr<NearestNeighborIndex>`。它刻意不暴露 `HnswIndex` 的模板参数——调用方拿到的是一个抽象接口，能调 `add_document`、`remove_document`、`set_global_filter`、`top_k` 等，但不知道背后是 SINGLE 还是 MULTI。这个接口边界是「换图实现不用改调用方」的关键：`TensorAttribute` 的构造函数只声明 `index_factory` 为 `const NearestNeighborIndexFactory&`，默认绑定到 `DefaultNearestNeighborIndexFactory()`，想换成别的工厂只要换注入的那一处。

### 选型只看一个布尔量

`make` 里的选型逻辑短得近乎朴素：把 `params.max_links_per_node()` 取出来做 `m`，构造 `HnswIndexConfig cfg(m*2, m, params.neighbors_to_explore_at_insert(), 10000, true)`，再造距离函数工厂，然后 `if (multi_vector_index)` 就 `make_unique<HnswIndex<HnswIndexType::MULTI>>`，否则 `make_unique<HnswIndex<HnswIndexType::SINGLE>>`。两个分支传进构造器的东西完全一样：`vectors`、move 进来的 `dist_ff`、`make_random_level_generator(m)`、`cfg`。模板参数只影响索引内部怎么把节点映射到文档 id 与向量——SINGLE 假设一个文档一个向量，MULTI 支持一个文档多个向量。工厂不检查「这个张量到底该不该是 multi」，它信任调用方传进来的标志。

### m 决定三层东西

`m` 是这一页最值得盯的数字。它同时出现在三处：一是 `HnswIndexConfig` 的 `max_links_on_inserts`（上层每节点连边上界），二是 `max_links_at_level_0 = m*2`（第 0 层上界翻倍），三是 `make_random_level_generator(m)` 里 `InvLogLevelGenerator(m)` 构造的 `_levelMultiplier = 1.0/log(m)`。也就是说，改 `max-links-per-node` 不只改图有多密，还改层数分布的几何衰减率——`Pr(level=k) = (1/M)^k · (1 - 1/M)`，M 越大高层节点越多。工厂把这一个配置值同时喂给连边宽度与层数分布，这也是为什么改动它要重建索引而不是热更新。

### 它不解决什么

工厂不做参数范围校验。`.sd` 里写负的 `max-links-per-node` 或 0，Java 解析期照样 `setMaxLinksPerNode(num)`，`Optional.of(value)` 不拒绝；工厂拿到后按无符号整数构造配置，行为由下游 `uint32_t` 的回绕决定。真正的拒绝发生在更早的 schema 派生期（张量类型不支持 HNSW、字段没配 indexing、没配 attribute 都会 fail）和更晚的距离函数工厂（量化度量不支持时 `abort()`）。工厂也不造空索引：它总是要一个有效的 `DocVectorAccess` 引用，因为 `HnswIndex` 构造后立刻要靠这个访问器从文档 id 取向量。

<figure class="wiki-viz" data-viz="vespa-nn-factory-layers" data-kind="arch-layers" data-title="从 schema 参数到具体图索引的分层装配"></figure>

## 数据结构长什么样

### HnswIndexParams：Java 侧的可选参数包

`config-model/.../schema/document/HnswIndexParams.java` 里三个字段都是 `Optional<Integer>` / `Optional<Boolean>`：`maxLinksPerNode`、`neighborsToExploreAtInsert`、`multiThreadedIndexing`。构造器有两个：无参构造把三者都设为 `empty()`，带参构造接收三个 Optional。`overrideFrom(Optional<HnswIndexParams> other)` 用 `rhs.xxx.or(() -> this.xxx)` 逐个合并——传入值优先，没设才用自己这边的值。取值器 `maxLinksPerNode()` 用 `orElse(DEFAULT_MAX_LINKS_PER_NODE)`，默认 16；`neighborsToExploreAtInsert()` 用 `orElse(DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT)`，默认 200；`multiThreadedIndexing()` 默认 true。这个「Optional 包 + overrideFrom 合并」的结构，让字段级默认能覆盖通用默认，而不必在每个调用点写 if。

### HnswIndexParams：C++ 侧的值参数包

`searchcommon/attribute/hnsw_index_params.h` 里的同名类是纯值类型：四个 `uint32_t`/枚举/布尔字段 `_max_links_per_node`、`_neighbors_to_explore_at_insert`、`_distance_metric`、`_multi_threaded_indexing`，构造时用初始化列表一次填齐，取值器直接返回字段。`operator==` 逐个比较四个字段。它不含任何 Optional——「有没有配置」的问题在 `Config` 层用 `optional<HnswIndexParams>` 表达，`configconverter.cpp` 只在 `cfg.index.hnsw.enabled` 为真时才 `set_hnsw_index_params(...)`。Java 与 C++ 两个同名类分属两端：前者解决「用户写了没写」，后者解决「运行期用什么值」。

### HnswIndexConfig：工厂换算后的图配置

`hnsw_index_config.h` 里是五个字段：`_max_links_at_level_0`、`_max_links_on_inserts`、`_neighbors_to_explore_at_construction`、`_min_size_before_two_phase`、`_heuristic_select_neighbors`。工厂构造时依次填 `m*2`、`m`、`params.neighbors_to_explore_at_insert()`、`10000`、`true`。注意这里已经没有 `distance_metric` 与 `cell_type`——它们被抽走交给距离函数工厂；`multi_threaded_indexing` 也没进这个配置，它留在 `HnswIndexParams` 里由上层线程模型消费。`HnswIndex::max_links_for_level(level)` 按 `level == 0 ? _cfg.max_links_at_level_0() : _cfg.max_links_on_inserts()` 取上界，所以第 0 层最多 32 条边、上层最多 16 条（默认参数下）。`min_size_before_two_phase = 10000` 是插入走单阶段还是两阶段的门槛。

### InvLogLevelGenerator：层数分布的产生器

`inv_log_level_generator.h` 里持有一个 `mt19937_64`（固定种子 `0x1234deadbeef5678uLL`）、一个 mutex、一个 `[0,1)` 均匀分布与 `_levelMultiplier`。`max_level()` 取一个均匀随机数 `unif`，算 `r = -log(1.0 - unif) * _levelMultiplier`，转成 `uint32_t` 返回。类注释写明「理论无界，实践中小于 30」，而 `hnsw_index.h` 里 `max_max_level = 29` 正是按这条注释定的上限；`hnsw_index.cpp` 实测用 `std::min(_level_generator->max_level(), max_max_level)` 把返回值钳住。工厂里还有个本地类 `LevelZeroGenerator`（`max_level()` 恒返回 0），但在这份源码的 `make` 分支里并没有用它——它是同文件里的历史遗留辅助类，别误以为工厂会把层数固定在第 0 层。

### 距离函数工厂：按度量与单元格类型分派

`make_distance_function_factory(variant, cell_type, vector_size, quant_params)` 有重载。非量化路径按 `DistanceMetric`（Angular、Euclidean、PrenormalizedAngular、Mips、Hamming 等）与 `CellType`（DOUBLE、INT8、BFLOAT16、FLOAT）组合出带模板参数的工厂，例如 `AngularDistanceFunctionFactory<double>`、`EuclideanDistanceFunctionFactory<float>`。量化路径忽略 cell type（注释说明内部按量化字节或 float32 处理），改用 `vector_dimensions`、量化位数与 seed 造 `Quantized*DistanceFunctionFactory`；遇到不支持量化的度量直接 `abort()`。`configconverter.cpp` 把 `attributes.cfg` 里的 `Distancemetric` 枚举翻译成 C++ `DistanceMetric`（EUCLIDEAN/ANGULAR/GEODEGREES/INNERPRODUCT/HAMMING/PRENORMALIZED_ANGULAR/DOTPRODUCT），这一枚举是距离工厂分派的输入。

把这几样结构放在一起看，工厂的形状就清楚了：`HnswIndexParams` 是「用户写了什么」的载体，`HnswIndexConfig` 是「图该长什么样」的换算结果，`InvLogLevelGenerator` 与 `DistanceFunctionFactory`是「怎么长」的两个工具，最后交给 `HnswIndex<…>` 这个具体容器。值得注意的是，工厂故意没有为「配置是否合法」单独设一个结构——合法性分散在派生期（类型、indexing、attribute）与距离工厂（量化度量）两处，工厂只做搬运和换算，这也是它代码这么短的原因。

<figure class="wiki-viz" data-viz="vespa-nn-factory-deps" data-kind="graph-relate" data-title="工厂与向量访问、图参数、距离与量化参数的依赖关系"></figure>

## 怎么实现的

### 第一站：schema 解析把 hnsw 块收进 Builder

`SchemaParser.jj` 的 `hnswIndexBody(HnswIndexParams.Builder params)` 逐条读块内配置：遇到 `max-links-per-node` 调 `params.setMaxLinksPerNode(num)`，遇到 `neighbors-to-explore-at-insert` 调 `setNeighborsToExploreAtInsert(num)`，遇到 `multi-threaded-indexing` 调 `setMultiThreadedIndexing(bool)`。外层的 `hnswIndex()` 在建好 Builder 后调 `index.setHnswIndexParams(params.build())`。解析期不校验数值——`setMaxLinksPerNode` 只是 `Optional.of(value)`，负数与 0 都能存进去。

### 第二站：张量字段处理器定「能不能建图」

`TensorFieldProcessor` 在派生阶段做三件事。`validateHnswIndexParametersRequiresIndexing` 查：如果 index 块里有 hnsw 参数但字段没在 indexing 里声明 index，直接 `fail`。`validateIndexingScripsForTensorField` 查：字段声明了 indexing，但张量类型不支持 HNSW 时报错——判据是 `isTensorTypeThatSupportsHnswIndex`，它取 `type.indexedSubtype()`，要求 `rank() == 1 && hasOnlyIndexedBoundDimensions()`。`processIndexSettingsForTensorField` 则是在字段确实 indexing 且类型支持时，先确认字段同时是 attribute（否则 fail），再 `new HnswIndexParams()`、`overrideFrom(index.getHnswIndexParams())`，把合并结果 `setHnswIndexParams` 到 attribute 上。注意方法默认参数里 TODO 写着「按张量维度算默认参数」尚未实现，所以默认值是固定常量。

### 第三站：派生成 attributes.cfg

`derived/AttributeFields.java` 的 `exportAttribute` 在 `attribute.hnswIndexParams().isPresent()` 时建 `AttributesConfig.Attribute.Index.Builder`，写 `ib.hnsw.enabled(true)`、`maxlinkspernode`、`neighborstoexploreatinsert`、`multithreadedindexing`，然后 `aaB.index(ib)`。这一步把 Java 侧的 Optional 值固化成配置文件的确定数字。同一处还有量化配置：只有 `quantizationParams().isPresent()` 时才建 `Quantization.Builder` 写 `bits`，量化与否是工厂后面选哪条距离函数路径的依据。

### 第四站：内容节点把配置翻译成 C++ 参数

`ConfigConverter::convert`（`configconverter.cpp`）先把 `cfg.distancemetric` 枚举翻成 `DistanceMetric dm`（默认 Euclidean），再在 `cfg.index.hnsw.enabled` 为真时 `retval.set_hnsw_index_params(HnswIndexParams(cfg.index.hnsw.maxlinkspernode, cfg.index.hnsw.neighborstoexploreatinsert, dm, cfg.index.hnsw.multithreadedindexing))`。注意 `distance_metric` 被复制进 `HnswIndexParams`（注释说「与 attribute config 一致，这里复制一份简化使用」），所以工厂能直接从 params 取度量而不必再查配置。

### 第五站：TensorAttribute 构造时调工厂

`tensor_attribute.cpp` 构造函数里 `if (cfg.hnsw_index_params().has_value())` 成立才建索引。它算 `vector_size = cfg.unquantized_tensor_type().dense_subspace_size()`——注释明确「总是传未量化原始张量的维度」，即使字段量化了也一样。然后 `_index = index_factory.make(*this, vector_size, !_is_dense, cfg.tensorType().cell_type(), cfg.hnsw_index_params().value(), cfg.quantization_params())`。第一个参数 `*this` 就是 `DocVectorAccess`——`TensorAttribute` 自己实现这个接口，工厂靠它在插入时取向量。第三个参数 `!_is_dense` 意味着稀疏张量（有 mapped 维）走 MULTI，稠密走 SINGLE。

### 第六站：工厂造出具体索引

`make` 里 `m = params.max_links_per_node()`，构 cfg、造 `dist_ff`，再按 `multi_vector_index` 分支 `make_unique<HnswIndex<MULTI|SINGLE>>(vectors, std::move(dist_ff), make_random_level_generator(m), cfg)`。层数生成器是 `InvLogLevelGenerator(m)`，不是那个本地 `LevelZeroGenerator`。返回值类型是 `unique_ptr<NearestNeighborIndex>`，模板实例化细节到此为止——`TensorAttribute` 的 `_index` 成员只认接口。这也是为什么「换图实现」可以不动调用方：只要新实现满足 `NearestNeighborIndex` 契约，换掉注入的工厂即可。

### 第七站：改参数要重建，不是热更新

`AttributeChangeValidator.validateAttributeHnswIndexSetting` 在部署变更校验里比对新旧 `maxLinksPerNode()` 与 `neighborsToExploreAtInsert()`。只要值变了，就 `context.invalid(ValidationId.hnswSettingsChange, ... "requires the hnsw index to be rebuilt during initialization, which may take a long time")`，同时产出一条 `VespaRestartAction`。这条校验解释了为什么工厂参数不能在线调：图已经按旧拓扑建好，改 m 后连边上界与层数分布都会变，只能重建。

<figure class="wiki-viz" data-viz="vespa-nn-factory-reject-fork" data-kind="flow-chart" data-title="从 schema 到工厂的三道拒绝闸门"></figure>

## 一次操作里数据怎么变

### 配置期：从 Optional 到确定值

设字段声明 `tensor<float>(d0[128])`，index 块写 `hnsw { max-links-per-node: 32; neighbors-to-explore-at-insert: 100; }`。解析后 `HnswIndexParams` 的 `maxLinksPerNode = Optional.of(32)`、`neighborsToExploreAtInsert = Optional.of(100)`、`multiThreadedIndexing = empty()`。`processIndexSettingsForTensorField` 用 `overrideFrom` 把这三个值合并进 `new HnswIndexParams()`：前两个取用户值，第三个因为 `empty()` 落到自己的 `empty()`，最终 `multiThreadedIndexing()` 返回默认 true。`exportAttribute` 写出 `hnsw.enabled=true, maxlinkspernode=32, neighborstoexploreatinsert=100, multithreadedindexing=true`。

### 翻译期：cfg 变成 C++ 参数

内容节点读到 `attributes.cfg`，`configconverter.cpp` 把 `distancemetric` 翻成 C++ 枚举，把三个 hnsw 字段与 dm 一起构造成 `HnswIndexParams(32, 100, dm, true)`。这里的 `m = 32`。`TensorAttribute` 构造时 `vector_size = unquantized_tensor_type().dense_subspace_size() = 128`，`_is_dense = true` 所以 `multi_vector_index = false`，`cell_type = FLOAT`，`quantization_params = nullopt`。

### 造图期：一个值分派到三处

工厂里 `HnswIndexConfig cfg(64, 32, 100, 10000, true)`——第 0 层 64 条边、上层 32 条、插入时探索 100 个邻居、一万节点以下走单阶段、用启发式选边。`make_distance_function_factory(dm, FLOAT, 128, nullopt)` 返回按度量与 float 类型实例化的工厂。`make_random_level_generator(32)` 返回 `InvLogLevelGenerator(32)`，`_levelMultiplier = 1/log(32) ≈ 0.301`，层数按几何分布衰减。`multi_vector_index = false` 走 SINGLE 分支，最终 `_index` 拿到一个 `HnswIndex<SINGLE>` 的接口指针。整条链里没有一次显式 `new HnswIndex<...>` 出现在 `TensorAttribute` 里——这就是工厂隔离的价值。

### 就绪期：接口指针可用之后

`_index` 一旦在构造函数里被赋值，`TensorAttribute` 的 `add_document`、`remove_document`、`clearDoc` 就统一通过接口转发进去。插入新向量时，索引内部靠最初传进去的 `DocVectorAccess&`（也就是 `*this`）从文档 id 取向量——这正是「造图必须等属性列先建好」的实际含义：属性列和它的向量访问器先存在，工厂才有东西可建边。如果构造期没走到 `if (cfg.hnsw_index_params().has_value())` 这个分支，`_index` 保持空，后续也不会有任何图操作——字段退化成普通张量属性，查询时走别的路径。

### 变更期：一张图不能原地改拓扑

如果应用后来把 `max-links-per-node` 从 32 改成 64，`AttributeChangeValidator` 会在部署校验阶段发现新旧值不同，报 `ValidationId.hnswSettingsChange` 并要求初始化期重建。旧索引里的邻接表是按 32/64 的旧拓扑建出来的，层数分布也按旧 M 生成；光改配置数字而不重建，图结构与配置就会对不上。这条约束把「改参数」从一个热更新动作变成了一次重建动作——理解这一点，才能解释为什么 HNSW 参数调整通常安排在重启窗口而不是在线完成，也才能解释为什么参数变更会产生一条 `VespaRestartAction` 而不是静默生效。

## 关键取舍

**接口隔离 vs 模板特化**：`HnswIndex` 是模板类，SINGLE 与 MULTI 是两套实例化。工厂把它们统一收在 `NearestNeighborIndex` 接口后面，调用方不感知模板参数。代价是间接层与一处 `make_unique` 的动态分配——但换来的是「换图实现不动调用方」，对上层来说这是一笔划算的交易。

**默认值固定 vs 按维度推导**：`TensorFieldProcessor` 的 TODO 明写「按张量维度算默认参数」未实现，所以 m 默认恒为 16、探索宽度恒为 200。好处是行为可预测、配置文件里出现的值就是最终值；坏处是低维向量可能过度连边、高维向量可能探索不足，用户得自己调。

**第 0 层翻倍 vs 上层节省**：`m*2` 给第 0 层更宽的邻接表，因为底层是搜索入口、需要更高的出度保证可达性；上层用 m 控制索引体积。这是 HNSW 的经典取舍：第 0 层多花存储换召回，高层省边换构建速度。

**构建期严格 vs 运行期兜底**：张量类型、indexing、attribute 三道校验放在派生期（部署前 fail），参数范围不校验、交给运行期 `uint32_t` 与 `abort()` 自然处理。好处是部署期能挡住结构性错误，坏处是极端数值错误要到查询或构建时才暴露。

## 边界与常见误解

- **以为工厂会校验参数范围，实际它只管选型和换算。** `setMaxLinksPerNode` 用 `Optional.of(value)` 不设上下界；工厂直接把值转 `uint32_t` 构造配置。真正会拒绝的是派生期的张量类型/indexing/attribute 校验，以及距离函数工厂对不支持量化度量的 `abort()`——都不是工厂自己做的数值范围检查。

- **以为 `max-links-per-node: 16` 就是每层 16 条边，实际第 0 层是 32。** 工厂构造 `HnswIndexConfig cfg(m*2, m, ...)`，`max_links_for_level(0)` 返回 `_cfg.max_links_at_level_0()`。读源码时若只盯 `m` 会误判底层图的密度。

- **以为工厂里那个 `LevelZeroGenerator` 会把层数锁在 0，实际 `make` 没用它。** 本地类 `LevelZeroGenerator` 定义了 `max_level()` 恒返回 0，但两个分支传的都是 `make_random_level_generator(m)`，也就是 `InvLogLevelGenerator(m)`。前者是同文件里的遗留辅助类，别据它推断生产索引是单层的。

- **以为量化后工厂用量化张量的维度算 vector_size，实际用未量化原始维度。** `tensor_attribute.cpp` 的注释明确写「总是传未量化（原始）张量类型的维度」，`dense_subspace_size()` 取的是 `unquantized_tensor_type()`。量化只改变距离函数工厂走哪条路径，不改变传进去的维度值。

- **以为 `multi_vector_index` 由张量类型自动推导，实际由调用方算好传进来。** `make` 只读这个 bool，两个分支代码几乎一样。真正的推导在 `TensorAttribute`：`!_is_dense`。稀疏张量（带 mapped 维）→ MULTI，稠密 → SINGLE。工厂不复查这个标志是否与张量类型一致。

- **以为层数分布无上限，实际被 clamp 到 29。** `InvLogLevelGenerator` 注释说「实践中小于 30」，`HnswIndex` 里 `max_max_level = 29`，插入时用 `std::min(_level_generator->max_level(), max_max_level)` 钳住。改 M 会让高层变多，但不会突破这个硬上限。

- **以为改 HNSW 参数能热更新，实际部署会被拦。** `AttributeChangeValidator` 对 `max-links-per-node` 与 `neighbors-to-explore-at-insert` 的变化都会报 `ValidationId.hnswSettingsChange` 并要求重建，提示「may take a long time」。这是配置层的硬校验，不是运行时行为。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 工厂接口与默认实现声明 | `searchlib/src/vespa/searchlib/tensor/nearest_neighbor_index_factory.h` / `default_nearest_neighbor_index_factory.h` | `make` 的六个入参与返回类型 |
| 工厂实现：选型与换算 | `searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp` | `m*2`、`multi_vector_index` 分支、`InvLogLevelGenerator` |
| C++ 参数包 | `searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h` | 四字段值类型与 `operator==` |
| Java 参数包与默认值 | `config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java` | `overrideFrom`、16/200/true 默认 |
| 张量字段派生校验 | `config-model/src/main/java/com/yahoo/schema/processing/TensorFieldProcessor.java` | 类型/indexing/attribute 三道校验 |
| 配置翻译与调用 | `searchlib/src/vespa/searchlib/attribute/configconverter.cpp` / `tensor_attribute.cpp` | cfg → C++ 参数 → `index_factory.make` |
| 层数上限与距离工厂 | `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` / `distance_function_factory.cpp` | `max_max_level=29`、`abort()` 边界 |

## 参考

- [Vespa 文档：近似最近邻搜索与 HNSW 索引](https://docs.vespa.ai/en/approximate-nn-hnsw.html)
- [Vespa 文档：张量字段与属性](https://docs.vespa.ai/en/reference/schema-reference.html#tensor)
- [Vespa 源码：default_nearest_neighbor_index_factory.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp)

## 与主核 / AI 的关系

这个工厂是 Vespa 向量检索能力的装配总闸：f19 的 `HnswIndexParams`、f25 的 SINGLE/MULTI 双型、f26 的层数组与邻接表、f28 的插入连边剪枝，最终都靠这一处 `make` 被组装成一个活的对象。对 AI 检索与 RAG 而言，它决定了两件事：稠密单向量字段走 SINGLE 的轻量路径，稀疏/多向量字段走 MULTI 的通用路径；以及 `max-links-per-node` 这一个旋钮同时改图密度与层数分布——调参时不能只按「连边数」理解它。把工厂这层看清楚，才能在召回不达标时判断是该调参数（重建索引）、调距离度量，还是换张量形态，而不是在调用方白找 bug。
