---
project: weaviate
feature: aggregation-grouped
title: 聚合查询：Aggregator 分组与度量
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/aggregator/aggregator.go
    symbols: [Aggregator, Do, aggTypeOfProperty, GetPropertyLengthTracker]
  - path: adapters/repos/db/aggregator/grouped.go
    symbols: [groupedAggregator, identifyGroups, aggregateGroup, group]
  - path: adapters/repos/db/aggregator/grouper.go
    symbols: [grouper, addElementById, addItem, aggregateAndSelect, insertOrdered, ScanAllLSM]
  - path: adapters/repos/db/aggregator/shard_combiner.go
    symbols: [ShardCombiner, combineGrouped, mergeNumericalProp, finalizeGroup, getPosOfGroup]
  - path: adapters/repos/db/aggregator/unfiltered.go
    symbols: [unfilteredAggregator, property, scanObjects, objectScan]
  - path: adapters/repos/db/aggregator/numerical.go
    symbols: [numericalAggregator, addNumericalAggregations, AddNumberRow, buildPairsFromCounts]
---

# 聚合查询：Aggregator 分组与度量

## 先讲个场景

你在一张 `Article` 集合里存了几万篇文档，每篇有 `author`（文本）、`wordCount`（数值）、`published`（日期）。现在产品要一个"按作者统计"的面板：每位作者发了几篇、平均字数多少、最近一篇是什么时候，而且只显示发文量前 10 的作者。

这不是检索——你不要任何一篇具体文档，你要的是把文档按 `author` 归堆之后，每堆压成一个统计值。直觉上可以把所有对象捞回客户端，用 Python 的 `groupby` 算一遍；但几万篇文档走网络回传、再在客户端反序列化，代价远大于在存储层就地算完只返回十来个数字。Weaviate 的聚合查询就是把这件事放进 `adapters/repos/db/aggregator/` 里，让每个分片在自己持有的数据上算好小计，再由上层把各分片的小计并成一份最终答案。

更难的是这件事要在分布式环境里成立。集合的数据散在多个 shard 上，shard 又可能有多个副本；"按 author 分组求平均字数"不能简单地在每个 shard 上算一个平均数再对平均数取平均——那样的结果在作者跨 shard 分布不均时是错的。引擎必须让每个 shard 带上"原始分布状态"而不是只带最终数字，合并层才能重算出正确均值。这就是本页要讲的核心：`groupedAggregator` 的两步走、`ShardCombiner` 的两阶段合并，以及"为什么要传分布状态而不是传结果"。

还要先厘清一个范围问题：聚合在很多数据库里是"扫索引附近的行做统计"，而 Weaviate 的分组聚合目前是**扫描对象桶**来识别组，不走分组属性的倒排加速。这一点和选题里"分组属性有无倒排走不同路径"的想象不同——源码里真正因"有无倒排"分叉的是**无过滤的整体聚合**在算度量属性时的路径选择，不是分组阶段。读这页时要分清"识别分组"和"算组内度量"是两段独立逻辑，各有各的路径。

## 一句话职责

`Aggregator.Do` 按请求是否带分组、过滤、向量把查询分派给三种聚合器；分组场景由 `groupedAggregator` 先识别 top-N 组、再逐组算度量，跨 shard 的结果由 `ShardCombiner` 按分组键合并并回填最终统计值。

## 机制是什么

### 顶层三路分派

`Aggregator` 是单个分片上的聚合入口，持有 `store`（LSM 存储）、`params`（本次聚合参数）、`propLenTracker`（属性长度统计）等一批依赖。`Do` 是整个模块的 dispatcher，它按参数形状把请求分到三条路径：

1. `params.GroupBy != nil` → `newGroupedAggregator(a).Do(ctx)`，走分组聚合。
2. 有过滤、有搜索向量、或带 hybrid 参数 → `newFilteredAggregator(a).Do(ctx)`，走带候选集过滤的聚合。
3. 都没有 → `newUnfilteredAggregator(a).Do(ctx)`，走面向全量数据的快速聚合。

分组的优先级最高：只要带了 `GroupBy`，无论有没有过滤条件，都进分组路径，因为分组本身就要求逐组收集对象。这个顺序在源码里是硬编码的 `if` 链，读代码时要从上往下看，不能以为三种路径可以随意组合。

### 分组聚合是两步

`groupedAggregator.Do` 的注释把算法写得很直白："a two-step process. First a whole-db scan is performed to identify the groups, then the top-n groups are selected ... Only for those top groups an actual aggregation is performed."

第一步 `identifyGroups` 调用 `grouper`：从对象桶扫出每个对象的分组属性值，把它们归并成 `map[value]` 下的 docID 集合，再按集合大小取 top-N。第二步对每个选中的组调 `aggregateGroup`，用 `filteredAggregator.properties` 在该组的 docID 列表上算各属性的度量。这个"先选组、再算"的两段式，是控制成本的关键——如果不先按 `limit` 砍掉长尾组，几百个小组会带来几百次属性扫描。

### 度量分派按属性类型

算组内度量时，`aggTypeOfProperty` 先从 schema 读出属性的 `DataType`，把它映射成聚合类型：数值/整数/数组 → `PropertyTypeNumerical`，布尔 → `PropertyTypeBoolean`，文本 → `PropertyTypeText`，日期 → `PropertyTypeDate`，引用 → `PropertyTypeReference`；地理坐标与电话号码明确报错"can't be aggregated"。`filteredAggregator.prepareAggregatorsForProps` 据此为每个属性建一个 `propAgg`，内含类型专用的 `numericalAgg` / `boolAgg` / `textAgg` / `dateAgg` / `refAgg`，扫描时把每个对象的值喂给对应的聚合器。

这一步揭示了一个设计取舍：度量算法不放在 schema 层，也不放在 LSM 层，而是聚合模块自己按类型选算法。好处是新增一种度量只改聚合包，坏处是 schema 里加新数据类型时，必须回来补 `aggTypeOfProperty` 的 `switch` 分支，否则落到 default 报 "unrecoginzed dataType"。

<figure class="wiki-viz" data-viz="weaviate-agg-group-flow" data-kind="flow-chart" data-title="无过滤聚合中属性按有无倒排索引走倒排桶或对象桶扫描的分叉"></figure>

## 数据结构长什么样

### grouper 的分组中间状态

`grouper` 的核心是一个双层 map：`values map[interface{}]map[uint64]struct{}`。外层键是分组属性值（`interface{}`，因为值可以是字符串、数字、布尔、引用 beacon），内层是一个以 docID 为键的 `struct{}` 集合——用 map 当 set，是为了让同一对象在同一组里只记一次（数组属性可能让同一对象贡献多个值）。`topGroups []group` 是选出的 top-N，`limit int` 是上限，默认 100。

`group` 这个辅助结构同时承载最终要返回给用户的 `aggregation.Group`（含 `GroupedBy`、`Count`、`Properties`）和一份 `docIDs []uint64`——后者是第二步算组内度量时要用的对象 id 列表。换句话说，第一步不只产出"有哪些组"，还顺手把每组的成员 id 攒了下来，供第二步直接复用，避免二次扫描对象桶去找组成员。

### 度量聚合器的状态

`numericalAggregator` 是度量状态里最复杂的一个。它持有 `count`、`min`、`max`、`sum`、`maxCount`、`mode`，以及两张分布结构：`pairs []floatCountPair`（按值排序的"值-出现次数"对，供中位数用）与 `valueCounter map[float64]uint64`（供众数与分布重建用）。`sync.Mutex` 内嵌其中，因为并发扫描会从多个 goroutine 喂值进来。它还带一个 `serializePairs bool`：只有请求了 mode / median 才把分布序列化到跨节点线上，mean 只需要 count 和 sum。

这个状态为什么要跨节点传？`addNumericalAggregations` 在请求 mode/median/mean 时，会把 aggregator 本身塞进 `NumericalAggregations["_numericalAggregator"]`。这个键不是给用户看的，是给合并层用的——合并层要把各 shard 的分布 `absorb` 到一起，再重算 mean/median/mode，最后 `finalizeNumerical` 把这个内部键删掉。这正是"传原始状态而非传结果"的落地：平均数用 count+sum 可重算，中位数必须拿到整份分布。

### 度量结果的属性容器

`prepareAggregatorsForProps` 按请求属性建出的 `propAgg`，最终经 `propAggs.results()` 变成 `map[string]aggregation.Property`。每个 `aggregation.Property` 带一个 `Type`（即 `aggTypeOfProperty` 映射出的聚合类型），并按类型挂上 `BooleanAggregation` / `TextAggregation` / `NumericalAggregations` / `DateAggregations` / `ReferenceAggregation` 之一。`numericalAggregations` 本身是一张 `map[string]interface{}`，键是用户请求的度量名（mean、sum、min、max、median、mode、count），值是算好的数；合并期才额外出现那个内部键 `_numericalAggregator`。这种"一张 map 装所有度量结果"的形态让新增度量不必改结构体字段，代价是值的静态类型丢失，读写两边都得靠类型断言，这也是 `ShardCombiner` 里到处是 `value.(float64)` / `value.(int64)` 的原因。

### 合并结果的结构

`aggregation.Result` 里是 `Groups []aggregation.Group`。`ShardCombiner.combineGrouped` 输出的每个 group 有 `GroupedBy.Value` 作为分组键、`Count` 作为该组对象数、`Properties` 作为各属性度量。合并时按 `getPosOfGroup` 在已有组里找同键值的位置：找到就 `mergeIntoCombinedGroupAtPos` 把小计并进去，找不到就 `append` 一个新组。合并完再 `finalizeGroup` 把内部状态清掉，最后按 `Count` 降序 `sort.Slice`。

<figure class="wiki-viz" data-viz="weaviate-agg-grouper-state" data-kind="collection-state" data-title="grouper 维护的分组键到 docID 集合与按计数排序的 top-N 组状态"></figure>

## 怎么实现的

### 第一步：识别分组

`grouper.Do` 先看 `params.GroupBy.Slice()` 的长度，大于 1 就报 "grouping by cross-refs not supported"——当前不支持按跨属性路径分组。然后判断是否有过滤/向量/hybrid：都没有走 `groupAll`，否则走 `groupFiltered`。

`groupAll` 调 `ScanAllLSM`：拿对象桶的 `CursorReplaceReusable` 游标从头遍历，对每个对象用 `storobj.FromBinaryOptionalDisk` 解码出指定分组属性（`PropertyExtraction.PropertyPaths` 只取分组属性那一列，不解码全文），再调 `addElementById`。`groupFiltered` 则先 `fetchDocIDs` 拿到候选 id（可能来自向量搜索、hybrid 融合或过滤 allowlist），再 `docid.ScanObjectsLSM` 只扫这些 id。

`addElementById` 从对象的属性 map 里取出分组键的值，按类型分派：字符串数组、浮点数组、布尔数组、`[]interface{}` 逐个 `addItem`；`models.MultipleRef` 逐个取 `Beacon` 转成普通字符串再 `addItem`——源码注释专门解释，跨节点时远端会把 beacon JSON 解成 string，本地还保留命名类型，两者做 interface 键不相等，会被 `ShardCombiner` 拆成两组、计数各减半，所以这里刻意统一成 `string`。`addItem` 就是把 docID 放进对应值下的集合。

### 第二步：选出 top-N 组

`aggregateAndSelect` 遍历 `values`，对每个分组值算 `len(idsMap)` 作为 `Count`，把 id 集合拷成 slice，构造 `group{res, docIDs}` 调 `insertOrdered`。`insertOrdered` 维护一个按 `Count` 降序的 `topGroups`：遍历已有组，遇到第一个 `Count` 更小的就插到它前面；超过 `limit` 就砍掉末尾；没插进去且列表没满就追加。这是一个小的有序插入，组数多时是 O(组数 × limit)，但 limit 默认只有 100，代价可控。

### 第三步：逐组算度量

`groupedAggregator.aggregateGroup` 对每个选中组建一个 `filteredAggregator`，调它的 `properties(ctx, ids)`。注意这里丢弃了 `properties` 返回的 liveCount：源码注释解释，grouper 建组时的 id 已经来自"能解析成存活对象"的扫描（删除的 id 解析不到，进不了组），所以 `Count` 已经是活对象数，不必再数一遍。`prepareAggregatorsForProps` 按请求属性建好类型专用聚合器，`AnalyzeObject` 用 `addPropValue` 把每个值喂进去——布尔/数值/文本/日期各有类型断言与数组展开分支，引用走 `AddReference`。扫完 properties 后 `propAggs.results()` 把各聚合器变成 `aggregation.Property`。

### 无过滤聚合为何有两条路

`unfilteredAggregator` 是三路里最"省"的一条：它假设没有子集筛选，可以直接读倒排桶。`property` 方法先试 `countFromLengthIndex`——如果属性是数组类型、请求只要 count、且属性长度索引覆盖了全部对象，就直接 `sumLengths` 把长度乘对象数累加出来，完全不扫对象。否则按聚合类型分派：数值的 `floatProperty`/`intProperty`、布尔的 `boolProperty`、日期的 `dateProperty` 会从属性倒排桶（`BucketFromPropNameLSM`）读行，用 `iteratorConcurrently` 把每行的值和出现次数喂给聚合器；文本、数组、以及走不到索引的属性则返回 `needsScan=true`，交给 `scanObjects` 扫描对象桶。

`scanObjects` 的关键在注释里：它把对象桶游标每读一个对象，就喂给所有待处理的 `objectScan`，所以"查询代价不随需要扫描的属性个数增长"——一次遍历同时算完所有需要扫的属性。这就是选题所说的"有倒排走快速聚合、没有走扫描聚合"的真实来源：速度差来自度量属性有没有倒排桶，而不是分组属性。`objectScan` 的 `add`/`result` 两个闭包让每种属性类型自己定义怎么累加、怎么出结果。

### 跨 shard 合并

`Index.aggregate` 先 `buildReadRoutingPlan`，count-star 走 `aggregateCount`；否则 `SpreadReplicas` 把各 shard 的副本摊到不同节点，`eg.SetLimit(_NUMCPU*2+1)` 并发跑 `aggregateShard`。每个 shard 的结果落到 `results[j]`，最后 `aggregator.NewShardCombiner().Do(results)`。`combineGrouped` 按值合并各 shard 组，`mergeNumericalProp` 先把分布 `absorb` 再重算 mean/median/mode，`mergeDateProp` 类似，`mergeBooleanProp`/`mergeTextProp` 直接累加计数。`RestoreSerializedAggregators` 处理跨节点 JSON 后类型丢失的问题：远端传来的分布是 `map[string]interface{}`，要还原成 `*numericalAggregator` / `*dateAggregator` 才能合并。

<figure class="wiki-viz" data-viz="weaviate-agg-combine-tree" data-kind="tree-ops" data-title="各分片组内小计沿 ShardCombiner 合并树逐级归并到顶层结果"></figure>

## 一次操作里数据怎么变

假设一个集合有两个 shard：`shardA` 有作者 alice 的两篇（字数 10、20）和 bob 的一篇（字数 30）；`shardB` 有 alice 的一篇（字数 40）。请求是按 `author` 分组、统计 `wordCount` 的 mean 和 count，limit=10。

1. **分片内识别组**：`shardA` 的 `grouper` 扫对象桶，`addElementById` 把 alice→{doc1,doc2}、bob→{doc3} 塞进 `values`；`aggregateAndSelect` 产出两个组，Count 分别是 2 和 1。`shardB` 产出 alice→{doc1'}，Count 1。
2. **分片内算度量**：每个组用 `filteredAggregator.properties` 扫自己的 docID，`numericalAggregator.AddNumberRow` 把字数累加。`shardA` 的 alice 组得到 count=2、sum=30、mean=15；`shardB` 的 alice 组得到 count=1、sum=40、mean=40。注意两边各带一份 `_numericalAggregator` 分布状态，而不只是 mean。
3. **跨节点序列化**：远端 shard 的结果走 JSON，`MarshalJSON` 因为请求了 mean 而带上 count/sum（请求 median 才带 pairs）。`aggregateOnReplica` 收到后调 `RestoreSerializedAggregators` 把 map 还原成 typed aggregator。
4. **顶层合并**：`combineGrouped` 用 `getPosOfGroup` 找到 alice 组的位置，`mergeIntoCombinedGroupAtPos` 先把 Count 加成 3，再 `mergeNumericalProp` 把两个分布 `absorb`，sum 加成 70、count 加成 3。
5. **回填最终值**：`finalizeGroup` 调 `finalizeNumerical`，基于合并后的分布重算 mean = 70/3 ≈ 23.33——这不是 (15+40)/2 = 27.5，因为均值按对象数加权。然后删掉 `_numericalAggregator` 内部键。
6. **排序返回**：`combineGrouped` 末尾 `sort.Slice` 按 Count 降序，alice(3) 排在 bob(1) 前，用户拿到两组的最终统计。

这个例子点破了分布式聚合最容易踩的坑：任何"对各 shard 的结果再做一次算术平均"的实现，在组跨 shard 分布不均时都会给出错误答案。Weaviate 用"传原始分布状态 + 合并层重算"避开了它，代价是跨节点线上要多传一份分布数据。

再看一个 limit 生效的场景：如果 alice 组有 200 个对象、bob 有 3 个、carol 有 2 个，`limit=2`，`insertOrdered` 只会保留 alice 和 bob，carol 在插入时因列表已满且 Count 最小而被丢弃——它的 docID 列表都不进入第二步，度量开销被限制在前 2 组。这也是为什么 `groupedAggregator` 要先选组再算度量：反过来先给每组都算度量，长尾组会浪费大量扫描。

把这个例子再推一步，能看清"传状态而非传结果"在合并期的具体动作。`mergeNumericalProp` 进入时先处理 `_numericalAggregator`：shardA 的 aggregator 已经 count=2、sum=30、valueCounter 里 {10:1, 20:1}；shardB 的 aggregator 是 count=1、sum=40、{40:1}。`absorb` 把后者的键值逐条 `AddNumberRow` 进前者，得到 count=3、sum=70、{10:1,20:1,40:1}，再 `buildPairsFromCounts` 排成有序 pairs。随后遍历度量名：遇到 count/sum 直接相加；遇到 mean 就从合并后的 aggregator 取 `Mean()` = 70/3；遇到 median 必须确认 `hasCompleteDistribution()` 为真（pairs 的计数总和等于 count），否则报"incomplete distribution state"。整个合并里没有一次"对两个 mean 求平均"，只有对原始量的重算。

最后是分组键本身的一个边界。如果同一个作者的对象在不同 shard 上分别以 `models.MultipleRef` 与 JSON 解码后的 `string` 出现，`addElementById` 统一把它们转成普通字符串；否则 interface 键一个是命名类型、一个是 string，`getPosOfGroup` 就会把它们当两组，alice 被拆成两个半计数组。这个细节正是 `grouper.go` 里那段长注释的由来，也说明"分组值"在分布式聚合里远不只是个显示标签。

## 关键取舍

**先选组再算度量。** 分组聚合宁可多扫一遍对象桶识别组，也要先用 limit 砍掉长尾，再只对 top-N 组做属性扫描。这让代价随"选中组数"而非"总组数"增长，代价是组内成员的 docID 要额外攒在内存里（每组的 `docIDs` slice）。

**传分布状态而非最终值。** 跨 shard 合并传的是 count/sum/pairs 这些原始量，合并层重算 mean/median/mode。正确性得到保证，代价是线上数据变大，且 `RestoreSerializedAggregators` 要处理 JSON 类型还原、count 合法性校验（`wireCount` 拒绝负数、非整数、≥2^53 的值）等一整套反序列化防御。

**扫描对象 vs 读倒排桶。** 无过滤聚合对有倒排的数值/日期/布尔属性直接读桶、对文本/数组扫对象。前者快但要求属性建了相应索引，后者通用但要解码整个对象。`scanObjects` 用"一次遍历喂所有扫描"把多属性扫描摊成一次遍历，缓解了后者的代价。

**类型分派集中在聚合层。** `aggTypeOfProperty` 与 `basicComparatorProvider`（排序器里的同构设计）都把类型→算法映射放在模块内部。新增类型要改多处 switch，是这套设计的隐性维护成本。

**count-star 单独走一条路。** `Index.aggregateCount` 不进 `ShardCombiner`，而是用 `replicator.CountObjects` 在 `ConsistencyLevelAll` 下按 shard 计数再求和——因为 count 是可加的，不需要合并分布状态，走专门路径更快也更符合副本一致性语义。

## 边界与常见误解

**误解一：以为分组属性有倒排就能加速分组。** 源码里 `grouper.groupAll` 用 `ScanAllLSM` 扫对象桶提取分组属性，并没有走分组属性的倒排桶。真正因"有无倒排"分叉的是无过滤聚合算**度量属性**时 `unfilteredAggregator.property` 的路径选择，与分组阶段无关。

**误解二：以为跨 shard 的均值可以直接对子均值取平均。** 错。`mergeNumericalProp` 合并的是 count 与 sum（以及分布 pairs），再由 `finalizeNumerical` 重算。直接平均子均值在组跨 shard 分布不均时给出错误答案。

**误解三：以为 `_numericalAggregator` 是返回给用户的字段。** 它是合并期的内部状态载体，`finalizeNumerical` 会 `delete` 掉它。用户在结果里看不到这个键。

**误解四：以为 median/mode 和 mean 都只需 count+sum。** 不是。mean 只需 count+sum；median 与 mode 需要完整的值分布。`addNumericalAggregations` 只在请求 mode/median 时把 `serializePairs` 置真并附带 pairs，`requirePairsForModeMedian` 会拒绝"带了 mode/median 却没分布"的线上数据。

**误解五：以为分组能按多列路径。** `grouper.Do` 明确拒绝 `GroupBy.Slice()` 长度大于 1："grouping by cross-refs not supported"。当前只支持单属性分组。

**误解六：以为 `GroupedBy.Value` 是稳定的字符串。** 它是 `interface{}`，可以是字符串、浮点、布尔甚至引用 beacon。`grouper.addElementById` 特意把引用 beacon 转成 `string`，就是为了避免本地命名类型与远端 JSON 解码后的 string 做 map 键不等、把一组拆成两组。

**误解七：以为 count-star 和带属性的 count 走同一条路。** 不是。纯 count 走 `Index.aggregateCount` + `replicator.CountObjects`，带属性的 count 走 `ShardCombiner`。两条路的副本一致性语义不同。

**误解八：以为扫描阶段是单线程的。** `unfilteredAggregator.scanObjects` 用 `iteratorConcurrently` 并发喂 `objectScan`，所以 `numericalAggregator` 内嵌 `sync.Mutex`、`addComparable` 一类操作都按并发安全设计。写自定义聚合器时忘了加锁会踩数据竞争。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/aggregator/aggregator.go` | `Aggregator` / `Do` | 顶层三路分派与类型映射 |
| `adapters/repos/db/aggregator/grouped.go` | `groupedAggregator` / `identifyGroups` / `aggregateGroup` | 分组两步走 |
| `adapters/repos/db/aggregator/grouper.go` | `grouper` / `addElementById` / `insertOrdered` / `ScanAllLSM` | 识别分组与选 top-N |
| `adapters/repos/db/aggregator/shard_combiner.go` | `ShardCombiner` / `combineGrouped` / `mergeNumericalProp` | 跨分片合并与重算 |
| `adapters/repos/db/aggregator/unfiltered.go` | `unfilteredAggregator` / `property` / `scanObjects` | 有无倒排的路径分叉 |
| `adapters/repos/db/aggregator/numerical.go` | `numericalAggregator` / `addNumericalAggregations` | 度量状态与分布序列化 |
| `adapters/repos/db/index.go` | `aggregate` / `aggregateCount` | 分片并发调度与 count-star |

## 参考

- [Weaviate 文档：聚合](https://docs.weaviate.io/weaviate/manipulate-data/aggregate)：分组与度量的官方接口说明。
- [Weaviate 源码：aggregator 包](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/aggregator)：`grouper.go`、`shard_combiner.go`、`numerical.go` 的实现。
- [分布式聚合的两阶段模型](https://en.wikipedia.org/wiki/Aggregate)：局部聚合与全局合并的通用概念。

## 与主核 / AI 的关系

聚合查询是"把计算下推到数据所在层、只回传压缩结果"的典型。对 AI 工程有三条启示。

其一，**下推计算要先想清楚合并律**。均值不是可结合的简单量，必须传 count+sum；中位数要传整份分布。设计任何分布式统计（例如 agent 的跨分片记忆统计、向量库的全局向量质心）时，先判断目标统计量是否可分解、合并期需要携带什么中间状态，比先写扫描逻辑更重要——Weaviate 用 `_numericalAggregator` 承载这份状态，正是这个思路的落地。

其二，**长尾要先砍再做重活**。`groupedAggregator` 先选 top-N 组再算度量，避免了长尾组拖垮代价。做 RAG 的按文档类型/时间聚合分析时，如果维度基数很高，同样应该先按计数裁剪再精算，否则一次聚合会退化成全量扫描。

其三，**"传结果还是传状态"是正确性边界**。各 shard 只传 mean 会让加权平均算错；传分布状态虽然多占带宽，却换来了正确性与可扩展的合并逻辑。这条经验尤其适用于多租户、多副本的 agent 记忆系统：任何"先各自算、再合并"的统计，都要能在合并期重算，而不是对局部结果做二次近似。
