---
project: vespa
feature: nearest-neighbor-item
title: NearestNeighborItem：查询张量与字段的绑定
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, queryTensorName, field, getQueryTensorName, getIndexName, encode, toProtobuf, resolveTargetHits, distanceThreshold, approximate]
  - path: container-search/src/main/java/com/yahoo/search/searchers/ValidateNearestNeighborSearcher.java
    symbols: [ValidateNearestNeighborSearcher, NNVisitor, isCompatible, badQueryTensorType, isTensorTypeThatSupportsHnswIndex]
  - path: container-search/src/main/java/com/yahoo/search/yql/YqlParser.java
    symbols: [buildNearestNeighbor, NEAREST_NEIGHBOR]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java
    symbols: [RankFeatures, getTensor]
  - path: searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp
    symbols: [handle, add_nearest_neighbor_term]
  - path: searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp
    symbols: [visit, fail_nearest_neighbor_term, get_query_tensor, make_with_validation]
---

# NearestNeighborItem：查询张量与字段的绑定

## 先讲个场景

你在 YQL 里写一句 `{targetHits:10}nearestNeighbor(embedding, q)`：`embedding` 是文档里声明成张量的属性字段，`q` 是你在请求里用 `"input.query(q)": [...]` 塞进去的查询向量。客户端把这句话发给容器，容器要把它变成一棵查询项树下发到内容节点，内容节点再拿它去搜图。这里有个很自然、但会让新手卡住的疑问：容器组装查询项的时候，它手上真的有那个向量吗？

答案是**没有，而且它也不需要**。查询项里从头到尾只存了两个字符串——字段名 `embedding` 和张量名 `q`，没有任何一个浮点数。真正的向量值挂在请求的排序特征里（`ranking.features.query(q)`），要到内容节点执行时才按名字取出来。为什么敢这么设计？因为查询项树要在容器与内容节点之间序列化传输，把向量塞进每个项会让序列化变大、还会把「同一次查询里多个项引用同一个向量」变成多份拷贝。这一页就讲清楚这两个字符串怎么被填进 `NearestNeighborItem`、怎么被序列化下发、又怎么在核内按名字把张量取回来，以及类型对不上时在哪一步被拒。

## 一句话职责

`NearestNeighborItem` 是查询树里代表一次向量近邻搜索的叶节点：它只持有图属性字段名与查询张量名两个绑定，配合 `targetHits` 等参数，经 `encode` / `toProtobuf` 序列化下发；真值由 `ValidateNearestNeighborSearcher` 与内容节点按张量名从排序特征里取出，再转成距离函数与图搜索蓝图。

## 机制是什么

### 项里存的是「名字」而不是「值」

`NearestNeighborItem` 的构造函数只有两个参数：`NearestNeighborItem(String fieldName, String queryTensorName)`，分别写进 `field` 与 `queryTensorName` 两个字段。后者被声明成 `final`——一旦构造就不可改，说明「引用哪个查询张量」是项的身份的一部分。`field` 则可以通过 `setIndexName` 改写。类注释把契约写得很直白：把 `myvector` 当张量名，意味着请求必须设置 `ranking.features.query(myvector)`，而这个特征必须在当前查询档案里配成正确的张量类型；给定的字段名必须是一个属性，且张量类型完全一致。三个约束——特征存在、类型正确、字段是同类型属性——在类注释里就列全了。

### 序列化只写名字与参数

`encode` 依次写入：`super.encodeThis`、`field`、`queryTensorName`、`resolveTargetHits(context)`、`approxNum`（`approximate ? 1 : 0`）、`hnswExploreAdditionalHits`、`distanceThreshold`。整段没有一个向量浮点数。`toProtobuf` 同理：`setProperties` 带上字段名，然后 `setQueryTensorName(queryTensorName)`、`setTargetNumHits`、`setAllowApproximate` 等。这印证了场景里的判断——项可以先序列化下发，因为它携带的只是「去哪里取值」的引用，值本身走另一条通道（请求的排序特征）——两者在内容节点汇合。

### 校验发生在下发之前

`ValidateNearestNeighborSearcher` 带 `@Before(GroupingExecutor.COMPONENT_NAME)` 注解，注释写明「必须在 query.prepare() 之前」。它的 `search` 先调 `validate`，有错就直接 `new Result(query, error)` 返回、不再往下走链。校验用 `ToolBox.visit` 遍历查询树，对每个 `NearestNeighborItem` 调 `NNVisitor.validate`：拼出 `queryFeatureName = "query(" + item.getQueryTensorName() + ")"`，从 `query.getRanking().getFeatures().getTensor(...)` 取值。也就是说，容器在组装阶段就能发现「张量名拼错了」或「特征没设」，不必等内容节点报错。

### 内容节点按名字从请求上下文取张量

到了核内，`proto_tree_converter.hpp` 的 `handle(const ItemNearestNeighbor&)` 把项转成查询树节点：`_builder.add_nearest_neighbor_term(item.query_tensor_name(), d.index_view, ...)`——注意第一个参数就是张量名。`attribute_blueprint_factory.cpp` 的 `visit(NearestNeighborTerm&)` 再调 `getRequestContext().get_query_tensor(n.get_query_tensor_name())`：取不到就 `fail_nearest_neighbor_term` 报「not found in request context」并返回一个空蓝图；取到就用 `DistanceCalculator::make_with_validation` 造距离函数，构造 `NearestNeighborBlueprint`，最终在 `perform_top_k` 里走向 `find_top_k` / `find_top_k_with_filter`。名字这条线一路贯穿到图搜索入口。

### 它不解决什么

`NearestNeighborItem` 不校验类型——那是 `ValidateNearestNeighborSearcher` 的职责。它不持有向量，也不缓存查询结果。它不管 `targetHits` 在多个节点间怎么分摊——那是 `resolveTargetHits` 用 `context.contentShareOf(totalTargetHits)` 在序列化期算的。它也不保证项引用的字段一定建了 HNSW 图——字段是属性、是张量、类型兼容是校验层的事，是否有图索引是内容节点建索引时决定的。

<figure class="wiki-viz" data-viz="vespa-nnitem-reference-graph" data-kind="graph-relate" data-title="查询项只存字段名与张量名，真值引用排序特征的绑定关系"></figure>

## 数据结构长什么样

### 两个绑定字段与一堆参数字段

`NearestNeighborItem` 继承 `SimpleTaggableItem`。核心绑定是两个字符串：`field`（可改写，`getIndexName()` 返回它）与 `queryTensorName`（`final`，`getQueryTensorName()` 返回它）。其余都是查询旋钮：`targetHits`、`totalTargetHits`、`minTargetHits` 三个命中数，`hnswExploreAdditionalHits`、`distanceThreshold`、`approximate`，以及六个 `hnsw*` 可调参数（`hnswApproximateThreshold`、`hnswExplorationSlack`、`hnswFilterFirstExploration`、`hnswFilterFirstThreshold`、`hnswPostFilterThreshold`、`hnswTargetHitsMaxAdjustmentFactor`）。默认值里有两个值得记：`distanceThreshold` 初值是 `Double.POSITIVE_INFINITY`（不过滤），`approximate` 初值是 `true`（允许近似）。字段分两类——绑定决定「查哪个字段、用哪个向量」，参数决定「查多深、怎么近似」。

### YQL 到项的构造

`YqlParser.buildNearestNeighbor(ast)` 是项的构造现场：它要求恰好两个参数，`fetchFieldName(args.get(0))` 取字段名、`fetchLiteral(args.get(1))` 取张量名，然后 `new NearestNeighborItem(indexFactsSession.getCanonicName(field), property)`。注意字段名经过 `getCanonicName` 规范化——用户写的字段别名在这里被折算成规范名。接着 `setTargetHits(buildTargetHits(ast))`、`setTotalTargetHits(...)`、`setMinTargetHits(...)`，再把一堆注解（`DISTANCE_THRESHOLD`、`APPROXIMATE`、六个 `HNSW_*`）通过 `assignAnnotationAsDoubleIfNotNull` / `getAnnotation` 填进项。常量 `NEAREST_NEIGHBOR = "nearestNeighbor"` 是 YQL 关键字与 case 分发的依据。

### targetHits 的解析期决定

`resolveTargetHits(context)` 决定写进序列化的命中数：若显式设了 `targetHits` 就用它；否则要求 `totalTargetHits` 非空（为空抛 `IllegalStateException("targetHits or totalTargetHits must be set before this is serialized")`），取 `minTargetHits`（没设就默认 100，注释写明「确保至少有一些探索」），最后返回 `Math.max(minTargetHits, context.contentShareOf(totalTargetHits))`。这段逻辑说明：节点数与内容分片在一次查询里已知，全局目标可以按份额摊到每个节点，但保底 100 防止小分片探索过浅。

### 校验层的类型三问

`ValidateNearestNeighborSearcher.NNVisitor` 有三组静态方法。`badQueryTensorType` 判断查询张量是否恰好一个 indexed 维（维度数不为 1 或唯一维不是 indexed 就拒绝）。`isTensorTypeThatSupportsHnswIndex` 取字段类型的 `indexedSubtype()`，要求 `rank() == 1 && hasOnlyIndexedBoundDimensions()`。`isCompatible(fieldTensorType, queryTensorType)` 找字段类型里的 indexed 维，与查询的唯一维比较 `equals`。三者构成「查询张量形状 → 字段可建图 → 两边维度一致」的完整判定链。构造函数还从 `AttributesConfig` 建 `validAttributes` 映射，只收 `datatype() == TENSOR` 的属性，按名存它的 `TensorType` 列表。

### 核内的名字载体

查询项转成 protobuf 后是 `SearchProtocol.ItemNearestNeighbor`，带 `query_tensor_name()`、`target_num_hits()`、`allow_approximate()` 等访问器；C++ 侧的 `NearestNeighborTerm` 用 `get_query_tensor_name()` 暴露它。另一条线 `DistanceCalculatorBundle` 在 `make_distance_calculator` 里用 `QueryValue::from_config(query_tensor_name, ...)` + `lookup_value(...)` 从对象存储里按名字取张量，`make_with_validation(attr, *query_tensor)` 造距离计算器——这是排序特征那条线按名字取值的镜像。两条线取的是同一个名字，只是取到的地方不同：蓝图线从请求上下文取，特征线从 object store 取。

### 三个名字空间要对齐

把整条链路里的名字列出来，会发现同一个概念在不同层有不同叫法，但值必须对齐。YQL 里写的是字面量 `q`；Java 项里是 `queryTensorName = q`；请求排序特征里的键是 `query(q)`；C++ 项里是 `query_tensor_name()`；蓝图构造时调 `get_query_tensor("q")`。这些写法都是同一个 `q` 的不同包装，任何一层拼错（比如写成 `query(query(q))` 或漏掉括号）都会在校验层或蓝图层被拒。理解这个对应关系，排障时才能把「项里存的名字」与「请求里设的特征」对上号。

### 参数字段的两档默认值

除绑定字段外，项的旋钮字段有明确的初值分工：`distanceThreshold = Double.POSITIVE_INFINITY` 意味着默认不做距离上限过滤；`approximate = true` 意味着默认允许近似搜索；`hnswExploreAdditionalHits = 0`、六个 `hnsw*` 调优参数为 `null`（没设就是沿用内容节点的默认配置）。这套默认让一个只写 `nearestNeighbor(field, q)` 的最简查询也能工作——`targetHits` 是唯一必须给出的项（否则校验层报「must have either targetHits or totalTargetHits set」）。参数字段之所以也放进项里而不是全留在请求配置里，是为了让每个近邻项能带自己的探索深度与近似策略——同一条查询里可以写多个近邻项，各查不同字段、用不同预算。

<figure class="wiki-viz" data-viz="vespa-nnitem-query-sequence" data-kind="sequence-diagram" data-title="YQL 组装项、序列化下发、核内按张量名取向量走图搜索的时序"></figure>

## 怎么实现的

### 第一步：YQL 解析成项

`buildNearestNeighbor` 从 AST 取两个参数：字段名与字面量张量名，构造 `NearestNeighborItem(indexFactsSession.getCanonicName(field), property)`。到此为止项里只有两个字符串和若干注解参数，没有向量值。这是整个机制的起点——绑定关系在容器组装期就定下来了。

### 第二步：下发前校验拦住三类错误

`ValidateNearestNeighborSearcher.validate` 遍历查询树。它先查命中数参数：`targetHits` 与 `totalTargetHits` 不能同时设、也不能都不设，值必须 ≥1，`minTargetHits` 不能大于 `totalTargetHits`。再拼 `queryFeatureName` 从排序特征取张量：取不到就报「requires a tensor rank feature named ... but this is not present」；取到就查形状。然后查字段：`validAttributes.containsKey(item.getIndexName())` 不成立报「field is not an attribute」；字段类型不支持建图报「not supported」；支持但维度不匹配报「does not match」。任一条命中，`search` 就返回带错误的 `Result`，查询不再下发。这正是「不会拿空向量去搜」的第一道保证：容器在组装期就把特征缺失、类型不符、字段非属性等错误挡住。注意 `NNVisitor.visit` 里 `errorMessage` 只保留最后一个错误（每次命中都 `Optional.of(...)` 覆盖），所以一条查询树里有多个坏近邻项时，客户端只看到最后那条错误——排障时要意识到这一点，不要以为改掉看到的那一条就全好了。

<figure class="wiki-viz" data-viz="vespa-nnitem-type-reject-fork" data-kind="flow-chart" data-title="张量名无对应特征或类型不符时的下发前拒绝分叉"></figure>

### 第三步：项序列化下发

校验通过后，`encode` / `toProtobuf` 把项写进请求。写入的是字段名、张量名、解析后的命中数、近似开关与距离阈值——全是标量或字符串。向量值走独立的排序特征通道。两条数据在内容节点汇合，这正是「项能先序列化下发」的原因。

### 第四步：核内转成查询树节点

`proto_tree_converter.hpp` 的 `handle(const ItemNearestNeighbor&)` 读 `item.query_tensor_name()` 与各项参数，调 `add_nearest_neighbor_term(query_tensor_name, d.index_view, ...)` 造出 `NearestNeighborTerm`。张量名作为节点的第一个参数被保留下来，一路传到蓝图构造。

### 第五步：蓝图按名字取向量

`attribute_blueprint_factory.cpp` 的 `visit(NearestNeighborTerm&)` 调 `getRequestContext().get_query_tensor(n.get_query_tensor_name())`。取不到 → `fail_nearest_neighbor_term` → 空蓝图（等价于这次近邻项召回空）；取到 → `DistanceCalculator::make_with_validation(_attr, *query_tensor)` 造距离函数 → 构造 `NearestNeighborBlueprint`。若类型不兼容，`make_with_validation` 抛 `IllegalArgumentException`，同样被 `fail_nearest_neighbor_term` 兜住变成空蓝图。最终 `perform_top_k` 走到 `find_top_k` 或 `find_top_k_with_filter`。

### 第六步：特征线的按名取值

排序特征那条线由 `DistanceCalculatorBundle` 负责：`make_distance_calculator` 用 `QueryValue::from_config(query_tensor_name, env.getIndexEnvironment())` 取配置、`qvalue.lookup_value(env.getObjectStore())` 取对象存储里的张量、`make_with_validation(attr, *query_tensor)` 造计算器。构造期还会 `prepare_shared_state` 预置共享状态。这保证同一个张量名在排序特征（如 closeness / distance）与图搜索里取到的是同一份值。

## 一次操作里数据怎么变

一次 `{targetHits:10}nearestNeighbor(embedding, q)` 配合 `"input.query(q)":[...]` 的查询，两个通道这样走：

| 步 | 位置 | 项里/请求里有什么 |
|---|---|---|
| 1 | 容器 YQL | 项：`field=embedding`、`queryTensorName=q`、`targetHits=10`；向量在请求特征里 |
| 2 | 容器校验 | 拼 `query(q)` 从 `getTensor` 取到向量、查形状与字段类型，通过 |
| 3 | 序列化 | 项编码成 `ItemNearestNeighbor`（只带名字与参数）；向量走特征通道 |
| 4 | 内容节点转换 | `handle` 读出 `query_tensor_name=q`，造 `NearestNeighborTerm` |
| 5 | 蓝图构造 | `get_query_tensor("q")` 取出向量 → 距离计算器 → `NearestNeighborBlueprint` |
| 6 | 执行 | `perform_top_k` → `find_top_k`，用距离函数在图上搜 |

整个过程中最关键的是第 1 步到第 5 步之间「值与名分离」的形态：项始终只带名字，向量始终待在请求特征或请求上下文里。第 2 步的校验是唯一一次容器同时看到名字和值的地方，它趁机把类型问题挡在下发之前。第 5 步是名字与值首次在内容节点汇合——取不到就退化成空蓝图，不会拿空向量去搜图。

需要注意，向量值并没有在「项」与「蓝图」之间复制：它始终躺在请求的对象存储 / 请求上下文里，各层只持有引用或指针。`RankFeatures.getTensor` 取到的是 `Optional<Tensor>`，`get_query_tensor` 取到的是指针，`lookup_value` 取的也是指针——三处都只是「按名字查表」，没有一份向量被塞进查询项树。这也是为什么同一条请求里多个近邻项引用同一个 `q` 时，只需要设一次 `input.query(q)`：它们最终指向的是同一份特征数据。如果换成「项里带向量」的设计，这项共享就要靠去重或拷贝管理，序列化尺寸也会随向量维度线性增长——Vespa 选的引用方案把这两笔开销都省掉了。

还有一个容易被忽略的细节：`resolveTargetHits` 用的是 `context.contentShareOf(totalTargetHits)`，也就是**按内容份额摊**，而不是「平均除以节点数」。数据分布不均时，拥有更多文档分片的节点会分到更大的目标命中数，拿到的探索预算也更多；`minTargetHits` 只是给份额过小的节点兜底，默认 100。这意味着同一条 `totalTargetHits` 查询在不同分布的数据集上，每个节点实际执行的探索深度并不相同——调参时应把它当作全局召回预算，而不是每个节点的固定值。

## 关键取舍

**名字引用换序列化轻量。** 项只存两个字符串，序列化小、多节点分发便宜；代价是取值推迟到执行期，且必须保证名字在两边一致——这正是校验层存在的理由。

**下发前强校验换执行期简单。** 容器在 `validate` 里把特征缺失、类型不符、字段非属性等一次挡掉；代价是校验逻辑要在 Java 侧重复实现一遍类型判定（`isCompatible` 等），与 C++ 侧的 `make_with_validation` 口径要人工保持一致。

**取不到就空蓝图换查询不崩。** `fail_nearest_neighbor_term` 返回 `EmptyBlueprint` 而不是抛异常，让一个坏项只影响自己的召回，不拖垮整条查询；代价是错误被降级成 Issue 日志，客户端可能只看到「没命中」而不是「你的张量名错了」。同样的策略在校验层也存在：`ValidateNearestNeighborSearcher` 遇到错误直接返回 `new Result(query, error)`，不再走 `execution.search`——两层的共同点是「早失败、局部化」，区别是容器层把错误明确返回给客户端，核内层把它降级成空召回加日志。

## 边界与常见误解

- **以为查询项里带着向量，其实只存字段名与张量名两个字符串**：向量在排序特征里，执行时才按名字取。
- **以为 `queryTensorName` 可以改，其实它是 `final`**：构造后不可变，是项的身份的一部分；可改的是 `field`（`setIndexName`）。
- **以为 `nearestNeighbor(a, b)` 的第二个参数是字段，其实它是查询张量名**：对应特征 `query(b)`；第一个才是属性字段。
- **以为校验在内容节点做，其实 `ValidateNearestNeighborSearcher` 在下发前就拦**：带 `@Before(GroupingExecutor.COMPONENT_NAME)`，保证早于 `query.prepare()`。
- **以为类型不对会报错中断，其实核内取不到/不兼容时退化成空蓝图**：`fail_nearest_neighbor_term` 只报 Issue 日志。
- **以为 `totalTargetHits` 原样下发，其实 `resolveTargetHits` 按内容份额摊到每节点并保底 100**：`targetHits` 与 `totalTargetHits` 不能同时设。
- **以为 `distanceThreshold` 默认会过滤，其实初值是 `Double.POSITIVE_INFINITY`**：不过滤；`approximate` 默认 `true`。
- **以为同一条查询里多个近邻项要各设一次向量，其实引用同一张量名即可**：项里只存名字，多项指向同一份排序特征，不必重复下发向量。
- **以为总命中数按节点平均摊，其实 `contentShareOf` 按内容份额摊**：数据分布不均时各节点探索预算不同，`minTargetHits` 只负责给小分片兜底。
- **以为一条坏项的错误会全部返回，其实 `NNVisitor.errorMessage` 只保留最后一个**：多项出错时客户端只看到最后一条，容易误判。
- **以为校验只看张量名对不对，其实还查字段是不是张量属性、类型是否支持建图**：`validAttributes` 只收 `datatype() == TENSOR` 的属性，非张量字段直接拒。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java` | `NearestNeighborItem` | 两个绑定字段、参数、序列化与 `resolveTargetHits` |
| `container-search/src/main/java/com/yahoo/search/yql/YqlParser.java` | `buildNearestNeighbor` | YQL 到项的构造、注解填充 |
| `container-search/src/main/java/com/yahoo/search/searchers/ValidateNearestNeighborSearcher.java` | `NNVisitor` / `isCompatible` | 下发前的特征、形状与字段类型校验 |
| `container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java` | `getTensor` | 按 `query(name)` 从排序特征取向量 |
| `searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp` | `handle` / `add_nearest_neighbor_term` | 项转查询树节点、保留张量名 |
| `searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp` | `visit` / `fail_nearest_neighbor_term` | 按名取张量、失败退化空蓝图 |

## 参考

- [Vespa 源码：NearestNeighborItem.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java)：查询项的两个绑定字段与序列化实现。
- [Vespa 文档：近邻搜索查询](https://docs.vespa.ai/en/nearest-neighbor-search.html)：`nearestNeighbor(field, queryTensor)` 的写法与排序特征要求。
- [Vespa 文档：查询张量特征](https://docs.vespa.ai/en/query-features.html)：`input.query(q)` 如何变成 `query(q)` 排序特征。
- [Vespa 源码：attribute_blueprint_factory.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp)：核内按张量名取向量并构造蓝图。

## 与主核 / AI 的关系

`NearestNeighborItem` 讲的是「引用与值分离」：项里存名字，值走独立通道，执行期汇合。主核的查询参数化（`?` 占位 + 绑定值）是同构思路——计划树先带占位符，执行时再绑定参数。三条对 AI 工程可迁移的判断：其一，**跨进程传输的查询项应尽量只带引用**，值单独走一条通道，能显著减小序列化体积并支持一份值多处引用；其二，**名字引用必须在下发前强校验**，否则错误会在执行期以「空结果」这种最难排查的形态出现；其三，**按名字取值要有明确的汇合点**，本文里是 `get_query_tensor`，把「名→值」的解析收敛到一处，才能统一处理缺失与类型不符。对 agent 而言，这提醒我们：生成向量查询时，`nearestNeighbor` 的第二个参数必须与请求里设置的查询特征名严格一致，且该特征在查询档案里配成了单一 indexed 维——三处有一处不符，召回就静默变空。
