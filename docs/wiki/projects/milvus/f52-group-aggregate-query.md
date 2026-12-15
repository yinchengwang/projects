---
project: milvus
feature: group-aggregate-query
title: 分组与聚合查询：按标量分组统计向量
page_type: feature
schema_version: 2
refs:
  - path: internal/agg/aggregate.go
    symbols: [AggregateBase, MatchAggregationExpression, NewAggregate, AccumulateFieldValue, Row, Bucket, FieldValue]
  - path: internal/agg/aggregate_reducer.go
    symbols: [GroupAggReducer, NewGroupAggReducer, PartialAggregationResult, aggregationLayout, prepareLayout, mergeValues, GroupAggBuffer, Merge, DecodePartial, EncodePartial, Finalize]
  - path: internal/proxy/agg_reducer.go
    symbols: [MilvusAggReducer, NewMilvusAggReducer, Reduce]
  - path: internal/util/queryutil/reduce_by_groups_op.go
    symbols: [NewDeduplicateByGroupsOperator, OpReduceByGroups]
  - path: internal/core/src/exec/operator/query-agg/GroupingSet.h
    symbols: [GroupingSet]
  - path: internal/core/src/exec/operator/AggregationNode.cpp
    symbols: [AggregationNode]
---

# 分组与聚合查询：按标量分组统计向量

## 先讲个场景

一个商品集合里每条记录有 `category`（标量 VARCHAR）、`price`（FLOAT）与 `embedding`（向量）三列。运营想知道「每个品类有多少商品、平均价格是多少」——这是一个典型的 `SELECT category, count(*), avg(price) FROM products GROUP BY category`。Milvus 的向量检索接口虽以相似搜索为主，但条件查询这一侧支持完整的分组聚合：用户按标量列分组，对标量列做 count/sum/avg/min/max 聚合，引擎把查询拆到每个 segment 各自算局部聚合，再由协调层把局部结果按组键合并成全局结果。

这件事在分布式系统里不平凡。每个 QueryNode 持有的 segment 只包含一部分行，它算出的「品类 A 有 12 件、总价 360」只是局部和；全局答案需要把所有节点的局部和按 `category` 相加。难点集中在三处：一是每组的状态怎么表示（键与累加值成对驻留），二是合并时怎么按同键相加（哈希分桶加值相等性比对），三是空结果、NULL、组数上限这些边界怎么在两段式归并里保持一致。这一页按 `internal/agg/aggregate.go` 与 `aggregate_reducer.go` 的真实代码，把这些机制逐段还原。

## 一句话职责

`GroupAggReducer` 把多个节点/段返回的局部聚合列（`PartialAggregationResult`）解码、按分组键归并、再编码成最终结果：分组场景用 `GroupAggBuffer` 的哈希桶按同键累加，全局（无分组）场景用单行累加器折叠，最后交给 Proxy 的 `MilvusAggReducer` 做输出字段重组（例如 avg 由 sum 与 count 两列算出）。

## 机制是什么

### 两段式聚合：局部算、全局并

聚合查询天然分两段。第一段在各 segment/QueryNode 上执行：`AggregationNode` 在 C++ 执行器里按分组键维护 `GroupingSet`，逐行把值累加进对应组的槽位，产出每个节点的部分结果；这段贴近数据、并行度高。第二段在 Proxy（或 queryutil 流水线算子里）执行：把各节点的部分结果 `DecodeInternalResults` 成 `PartialAggregationResult`，用 `Merge` 按组键合并，再 `Finalize` 成最终列。两段之间传的是可归并的聚合状态，而不是原始行——这正是并行聚合能省网络带宽的原因。

两段式的收益是计算被推到数据所在地；代价是两段的聚合语义必须严格一致，尤其 avg 不能简单相加，必须拆成 sum 与 count 两个可加状态分别归并，最后才相除。

### 五种聚合算子与 avg 的双槽位

`aggregate.go` 用正则 `aggregationPattern` 识别 `sum(...)`/`count(...)`/`avg(...)`/`min(...)`/`max(...)` 五种写法。`AggregateBase` 接口定义了算子的完整生命周期：`NewState()` 建累加槽、`UpdateState` 累加一行、`Terminate` 收敛出最终值、`ToPB` 转成计划里的 `planpb.Aggregate`。`NewAggregate` 按算子名构造实例，其中 avg 很特别——它返回两个 `AggregateBase`（sum 与 count），因为平均值本身不可直接相加，必须保留分子分母两个状态。

字段类型也有约束：`getAggregateResultType` 规定 count 恒为 Int64、avg 恒为 Double、min/max 保持原类型、sum 对整型返回 Int64、对浮点返回 Double、对 Timestamptz 保持原类型。这些类型在计划下发前就被 `prepareLayout` 固定下来，合并时逐列校验，防止不同节点对同一聚合给出不同类型。

### PartialAggregationResult：可归并的局部贡献

局部结果 `PartialAggregationResult` 只有两个字段：`fieldDatas` 是聚合后的列，`allRetrieveCount` 是扫描计数（纯统计元数据，不参与空值判定）。它的零值就是 Empty——`IsEmpty()` 看列切片是否为空。注释特别强调「没有列代表 Empty，是合并的单位元」，而 `allRetrieveCount` 永远不作为空值判据。这个设计让空节点结果在归并里可以安全地跳过，同时扫描数照常累计。

Empty 的精心处理还体现在编码端：`EncodePartial` 遇到 Empty 会调用 `emptyFields()` 造出零行的空列模板；全局聚合场景还要补一行 identity（count=0、其他状态为 NULL），因为老版本的 reducer 会读第 0 行。注释解释了这个兼容考量——全局空负载若真是零行会让旧 reducer 读越界，所以宁可造一行单位元。

### 归并的两条路径：分组与全局

`mergeValues` 分两条路。带分组键时走 `GroupAggBuffer`：建 buffer、`Merge` 所有部分、`Result` 输出，组状态按哈希桶累加。无分组键（全局聚合）时走单行快速路径：把每份结果的第 0 行组装成 `Row`，逐列用对应的聚合算子 `UpdateFieldValue` 折叠到第一行，最后 `AssembleSingleRow` 输出一行。全局路径要求每份部分最多一行，`DecodePartial` 会对 `rows > 1` 报错。

<figure class="wiki-viz" data-viz="milvus-agg-local-step" data-kind="step-machine" data-title="局部聚合逐行累加的推进：每行进对应组累加器、组数随新值增长"></figure>

## 数据结构长什么样

### GroupAggReducer 与 aggregationLayout

`GroupAggReducer` 持有分组字段 ID 列表、聚合计划列表、组上限、集合 Schema，以及一个 `sync.OnceValues` 包装的 `layout` 函数。`aggregationLayout` 是不可变的、只属于这个 reducer 读 Schema 的布局：`groupFields` 是分组列的 FieldSchema，`columnTypes` 是「分组列类型 + 各聚合结果类型」的定长切片。`prepareLayout` 用 `CreateSchemaHelper` 按 ID 查字段、用 `getAggregateResultType` 推结果类型，一次算好后缓存。注释点明这是为了避免「每个 segment 或 worker 响应都重建一遍完整 Schema 索引」——布局解析只做一次，payload 校验每次都做。

### aggregationLayout 的列顺序契约

局部结果与全局结果的列布局严格一致：前 N 列是分组键，之后是各聚合结果。`validatePartialAggregationResults` 逐份检查列数等于 `expectedColumnCount`（分组键数 + 聚合数）、每列非 nil、类型与布局吻合。`reduce_by_groups_op.go` 的注释进一步说明：聚合列的 FieldId 是 0（reducer 不设置），GROUP BY + ORDER BY 用显式位置映射而非 FieldId 匹配，Proxy 的 schema override 也会跳过 FieldId=0。这是列顺序契约成立的前提——下游不能靠 FieldId 找聚合列，只能靠位置。

### GroupAggBuffer：哈希桶里的分组状态

`GroupAggBuffer` 是分组归并的核心状态容器：`hashValsMap map[uint64]*Bucket` 按哈希把行分桶，`firstFieldData` 是从首份局部结果取的空列模板，`totalGroupCount` 是已累计的不同组数，`allRetrieveCount` 累计扫描数，`limitReached` 标记组上限是否到达。每个 `Bucket` 里是 `[]*Row`，`Row` 持有 `[]*FieldValue`（键值 + 聚合状态）。哈希冲突时 `Bucket.Find` 用 `Row.Equal` 逐列比对前 `keyCount` 列来消歧——null 与 null 视为相等，值与值比 `interface{}` 相等。这让哈希只负责分桶、相等性由精确比较兜底。

### FieldValue 与 NULL 三态

`FieldValue` 有 `val` 与 `isNull` 两个字段，`NewNullFieldValue` 造 NULL 值。`AccumulateFieldValue` 定义了累加的 NULL 语义：new 是 NULL 就跳过；target 是 NULL 就用 new 初始化；两边都非 NULL 才按类型相加（int/int32/int64/float32/float64 各一支），类型不符报 `type mismatch`。这套语义保证「某组在某节点上没有该字段值」不会污染聚合结果——NULL 是「未知」，不是零。

### FinalAggregationResult 与输出重组

`Finalize` 产出 `FinalAggregationResult`，注释强调它是展示数据、不能再喂给 `Merge`——只有最终消费者（Proxy）才能 finalize。Proxy 的 `MilvusAggReducer.Reduce` 拿到最终结果后用 `AggregationFieldMap` 重组输出列：普通聚合/分组列是单索引直接拷贝并改列名；avg 是双索引（sum、count），要调 `ComputeAvgFromSumAndCount` 相除成一个 Double 列。这个重组把内部的「可归并状态」翻译成用户期望的「聚合结果」。

### 聚合算子的状态与收敛

`AggregateBase` 的 `NewState` / `UpdateState` / `Terminate` 三段接口，把「分组时怎么累加」与「最终怎么收敛」分开。以 `operators.go` 里的实现为例：count 只维护一个 Int64 槽，每来一行加一；sum 按输入类型选 Int64 或 Double 槽累加；min/max 用初始为空的槽，第一次遇到值时初始化、之后按大小替换；avg 则实例化成 sum 与 count 两个子聚合，各自累加，收敛时才相除。`AccumulateFieldValue` 统一处理 NULL 跳过、类型校验与五种数值类型的加法，让各算子不必重复写空值逻辑。

### 组上限的两道闸

分组数被两处约束。一处是 reducer 自带的 `groupLimit`（来自请求的 group size 或 pipeline 参数），`-1` 表示不限；`GroupAggBuffer.Merge` 在新建组时检查 `limitReached`，一旦达到就不再接收新组（但同组继续累加）。另一处是全局配置 `CommonCfg.GroupByMaxGroups`，`totalGroupCount` 超过它就报 `GROUP BY produced too many groups`。前者是单次查询的逻辑上限，后者是防止单个查询把内存打爆的系统级硬闸——两道闸分别保护「语义正确」与「系统稳定」。

<figure class="wiki-viz" data-viz="milvus-agg-group-state" data-kind="collection-state" data-title="聚合器当前各组计数状态：键值与累加值成对驻留，合并时按同键相加"></figure>

## 怎么实现的

### 第一步：入口建 reducer

Proxy 侧 `NewMilvusAggReducer` 接收分组字段 ID、聚合计划、输出映射、组上限与 Schema，内部建 `GroupAggReducer`。组上限 `groupLimit <= 0` 时被归一律为 -1（无限制）。`queryutil` 侧的 `NewDeduplicateByGroupsOperator` 则把同一套 reducer 包成流水线算子，输出列布局仍是 `[group..., agg...]`，但按注释说的那样不做输出字段重组。

### 第二步：布局只解析一次

`NewGroupAggReducer` 把 `reducer.prepareLayout` 交给 `sync.OnceValues` 包装。第一次调 `layout()` 才执行：`schema == nil` 直接报参数错误；建 `SchemaHelper`；按每个分组字段 ID 查 FieldSchema 填 `groupFields` 与 `columnTypes`；按每个聚合计划推结果类型——count 恒 Int64，其他按字段类型调 `getAggregateResultType`。之后所有响应复用这份布局。

### 第三步：解码局部结果

`DecodeInternalResults` 遍历各节点的 `RetrieveResults`，逐个 `DecodePartial`。`DecodePartial` 先造 `PartialAggregationResult`，空列直接返回 Empty；否则用共享布局校验列数、类型；再逐列建 `FieldAccessor` 取行数，要求所有列行数一致、validity 位图长度匹配；无分组键时要求最多一行；零行规范化成 Empty。任何不一致都报 `inconsistent aggregate column cardinality`，把脏数据挡在归并前。

### 第四步：Merge 先滤空、再分流

`Merge` 遍历所有部分，累计 `allRetrieveCount`，把非 Empty 的收进 `values`；若全是 Empty，直接返回带计数的 Empty。非空才调 `mergeValues`。这样空节点不参与归并，但扫描数如实计入最终结果——统计与语义分离。

### 第五步：分组路径建 buffer 并设访问器

`GroupAggBuffer.Merge` 要求至少一个分组字段，否则报错。`FromPB` 把每个 `planpb.Aggregate` 变成 `AggregateBase`（count/sum/min/max；avg 在计划里已拆成两个）。从首份非空结果取列数，若 `firstFieldData == nil` 就用 `PrepareResultFieldData(..., 0)` 造空模板。逐列建 `FieldAccessor`：前 `numGroupingKeys` 列当分组键哈希器，其余当聚合累加器。

### 第六步：逐行算哈希、分桶归组

组上限来自 `CommonCfg.GroupByMaxGroups`。对每份结果的每一行：逐分组列算 `Hash(row)`，多列用 `HashMix` 混合成 `hashVal`；同时把键值与聚合值组装成 `Row`。按 `hashVal` 在 `hashValsMap` 找桶：没有就建桶、加行、`totalGroupCount++`；有桶但 `Bucket.Find(row, numGroupingKeys)` 返回 NONE（哈希冲突但值不同）就再加一行；找到同键行则 `Bucket.Accumulate` 按各聚合算子把新行的累加列折叠进目标行。新组若触发 `limitReached` 就跳过后续新组，但同组的累加照常进行。组数超过上限直接报 `GROUP BY produced too many groups`，提示加过滤或调配置。

### 第七步：输出组装

`GroupAggBuffer.Result` 用 `PrepareResultFieldData(firstFieldData, totalGroupCount)` 按组数预分配列，遍历所有桶 `AssembleBucket` 把每组行写进输出列。全局路径则是 `AssembleSingleRow` 把折叠后的第一行写进单行列。两条路径都返回 `PartialAggregationResult`，但全局结果恰好一行、分组结果恰好 `totalGroupCount` 行。

### 第八步：编码与 finalize

`EncodePartial` 把结果列包装成 `RetrieveResults`：每个 `FieldData` 只拷类型、名字、ID、动态标记、payload 与 validity 引用，保持只读共享；排序/切片会另建列。`Finalize` 先 `EncodePartial` 再包成 `FinalAggregationResult`。Proxy 的 `Reduce` 最后按 `outputMap` 重组：单索引直接拷贝，双索引（avg）调 `ComputeAvgFromSumAndCount` 相除，产出用户看到的列名与列值。

<figure class="wiki-viz" data-viz="milvus-agg-merge-roundtrip" data-kind="sequence-diagram" data-title="局部聚合到全局合并的跨节点往返：各节点出局部和、协调层按组相加"></figure>

## 一次操作里数据怎么变

还是商品集合的例子，三个 QueryNode 各持一部分数据，查询 `SELECT category, count(*), avg(price) FROM products GROUP BY category`。

**局部阶段**：每个节点在自己的 segment 上按 `category` 分组。节点 A 算出 `{电子: 12 件/总价 360, 食品: 8 件/总价 80}`；节点 B 算出 `{电子: 5 件/总价 150, 图书: 3 件/总价 60}`；节点 C 算出 `{食品: 7 件/总价 70}`。注意 avg 被拆成 sum 与 count 两个状态分别累加，所以每个节点的部分结果实际有 4 列：`category, count, sum, sum_count`（avg 的 count 槽）。

**下发**：每个节点返回 `RetrieveResults`，其中 `FieldsData` 是这 4 列、`AllRetrieveCount` 是各自扫描的行数。这些是可归并状态而非最终平均值——如果节点直接算 avg，全局就无法正确合并了。

**解码**：Proxy 的 `DecodeInternalResults` 逐份调 `DecodePartial`，用共享布局校验 4 列的类型（category 是 VARCHAR、count 是 Int64、sum 与 sum_count 是 Double/Int64 依据 price 类型）。三份都通过校验，得到三个非空 `PartialAggregationResult`。

**归并**：`GroupAggBuffer.Merge` 逐行处理。电子的哈希桶先由节点 A 建起（count=12, sum=360, sum_count=12）；节点 B 的电子行哈希到同桶，`Bucket.Find` 用 `category == "电子"` 确认同键，`Accumulate` 把 count 加到 17、sum 加到 510、sum_count 加到 17。食品同理从 A 的 8/80 加 C 的 7/70 得 15/150。图书只有 B 的一份，原样保留。`totalGroupCount=3`，没触及组上限。

**结果组装**：`Result` 按 3 组预分配列，`AssembleBucket` 写出 `{电子: 17, 510, 17}, {食品: 15, 150, 15}, {图书: 3, 60, 3}`。

**输出重组**：`MilvusAggReducer.Reduce` 按 `outputMap` 重组用户请求的三列。`category` 单索引直接拷；`count(*)` 单索引直接拷；`avg(price)` 是双索引（sum, sum_count），`ComputeAvgFromSumAndCount` 算出电子 510/17=30、食品 150/15=10、图书 60/3=20。最终用户看到 `{电子: 17, 30.0}, {食品: 15, 10.0}, {图书: 3, 20.0}`——这正是「分段局部聚合再全局合并」的完整链路。

再补两种边界情形帮助理解状态的边界。其一，假设节点 B 在 `{电子: 5 件/总价 150}` 之外还有一条价格字段为 NULL 的电子商品：`AccumulateFieldValue` 遇到 NULL 的 sum 值会跳过，但 count 仍加一（count 算的是行数，NULL 价格不影响计数）。于是电子的 sum 仍是 510、count 变成 18，最终 avg 变成 510/18≈28.3。NULL 不污染金额累加，但照样计入行数——这正是 SQL 语义里 count(*) 与 avg(price) 对 NULL 处理不同的地方。

其二，假设节点 C 返回的食品局部结果是零行的 Empty（该节点没有食品商品）。`DecodePartial` 会把零行规范化成 Empty，`Merge` 直接跳过它，但 `allRetrieveCount` 仍累计节点 C 的扫描行数。食品组最终只来自节点 A 与 B 的局部和，不会多出一个「食品/0/0」的假组。这个例子再次说明 Empty 是合并单位元、扫描数是独立统计元数据——如果把计数错当空值判据，就会凭空多出空组。

其三，若查询带 `GROUP BY` 但用户指定了组上限（如只要前 2 组），`GroupAggBuffer.Merge` 在累计到两个不同组后 `limitReached=true`，后续新键直接跳过；但已存在两组的行继续累加。结果是「前两组完整、其余被裁掉」而非「任意两组」——组出现的顺序由各节点返回顺序决定，这也是用户需要自己加 ORDER BY 才能保证确定性的原因。

## 关键取舍

**传可归并状态而非原始行。** 节点只回传每组的 count/sum 状态，网络传输量与组数成正比而非与行数成正比。代价是 avg 必须拆成两列，输出时再相除。

**哈希分桶加精确比对消冲突。** `hashValsMap` 用 `uint64` 哈希快速定位，`Bucket.Find` 用 `Row.Equal` 逐列比对消歧。收益是常见情形 O(1) 定位；代价是哈希冲突时仍要线性扫描桶内行。

**布局解析一次、校验每次。** `aggregationLayout` 用 `sync.OnceValues` 缓存 Schema 解析，payload 的类型/列数校验每次都跑。收益是避免重复建 Schema 索引；代价是每次归并都要付一遍 O(列数) 校验。

**NULL 与零值分离。** `PartialAggregationResult.IsEmpty()` 只看列是否为空，`allRetrieveCount` 不参与空判定；`AccumulateFieldValue` 遇 NULL 跳过而非当零。收益是「没有值」与「值为零」不会混淆；代价是三态语义要在每个算子里一致实现。

**组上限强制。** `GroupByMaxGroups` 超限直接报错而非截断，提示用户加过滤。收益是防止高基数列把内存打爆；代价是用户必须自己控制分组基数。

**两段职责分离。** `FinalAggregationResult` 不能再 Merge，只有 Proxy 能 finalize。收益是归并语义单一；代价是要靠类型注释而非编译器来约束调用顺序。

## 边界与常见误解

**误解一：avg 在各节点算完平均值再在协调层求平均。** 不对。avg 在计划里拆成 sum 与 count 两个累加器分别归并，Proxy 用 `ComputeAvgFromSumAndCount` 最后相除。直接平均各节点平均值在组大小不等时是错的。

**误解二：空结果会产生一行全零。** 不一定。分组场景 Empty 是零组；全局场景为了兼容老 reducer，`EncodePartial` 会造一行 identity（count=0、其余 NULL）。两种空语义不同，不能混用。

**误解三：分组键为 NULL 的行被丢弃。** 不会。`Row.Equal` 明确把 null == null 视为相等，NULL 组会单独成组；`AccumulateFieldValue` 又把 NULL 值跳过，不污染聚合。

**误解四：聚合列靠 FieldId 在下游定位。** 不是。聚合列的 FieldId 是 0，下游靠列位置（`AggregationFieldMap.IndexesAt`）定位，GROUP BY + ORDER BY 用显式位置映射。这是列顺序契约的关键。

**误解五：组数超限会静默截断。** 不会。`totalGroupCount > maxGroupByGroups` 直接报 `GROUP BY produced too many groups`，让用户加过滤或调 `common.groupBy.maxGroups`。

**误解六：归并时各列行数不一致也能容错。** 不能。`Merge` 逐列比对 rowCount，不一致报 `wrong state`；`DecodePartial` 也校验 validity 长度。这是防止错位合并的硬闸。

**误解七：NULL 价格不影响 avg 的分母。** 影响。`AccumulateFieldValue` 跳过 NULL 的 sum 值，但 count 槽照常加一（count 算行数），所以 avg 的分母包含 NULL 行——这与 SQL 的 avg(price) 忽略 NULL 值的标准语义存在差异，使用该聚合时要留意数据里是否有 NULL。

**误解八：组上限触发后所有新行都被丢弃。** 不是。`limitReached` 只拦新组；已存在组的后续行照样 `Accumulate`。这是「先到先得」的裁剪，不是「冻结状态」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/agg/aggregate.go` | `AggregateBase` / `NewAggregate` | 五种算子的生命周期接口与 avg 双槽位构造 |
| `internal/agg/aggregate.go` | `AccumulateFieldValue` / `Bucket.Find` | NULL 累加语义与哈希桶内的精确键比对 |
| `internal/agg/aggregate_reducer.go` | `GroupAggReducer` / `prepareLayout` | 共享布局的一次性解析与逐份 payload 校验 |
| `internal/agg/aggregate_reducer.go` | `GroupAggBuffer.Merge` / `Result` | 分组状态的哈希累加与按组数组装输出 |
| `internal/proxy/agg_reducer.go` | `MilvusAggReducer.Reduce` | 全局归并入口与 avg 的输出字段重组 |
| `internal/util/queryutil/reduce_by_groups_op.go` | `NewDeduplicateByGroupsOperator` | 流水线形态的分组归算子 |

## 参考

- [Milvus 源码：aggregate_reducer.go](https://github.com/milvus-io/milvus/blob/master/internal/agg/aggregate_reducer.go)：局部聚合结果的解码、哈希归并和 finalize。
- [Milvus 源码：aggregate.go](https://github.com/milvus-io/milvus/blob/master/internal/agg/aggregate.go)：聚合算子接口、NULL 累加语义与桶内精确比对。
- [Milvus 文档：聚合查询](https://milvus.io/docs/aggregate.md)：用户侧 GROUP BY 与 count/sum/avg/min/max 的用法。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）若要支持分布式聚合，同样要面对「局部结果怎么按组合并」的问题；Milvus 的实现给出五条可借鉴的经验：

1. **传可归并状态，不传原始数据。** count/sum 这类 semigroup 状态天然可结合，让网络量随组数而非行数增长。给 agent 设计多源汇总时，优先选可结合的中间状态。
2. **不可结合的量要拆成可结合分量。** avg 拆成 sum 与 count，最后相除。这个技巧可以直接搬到「平均置信度」「平均耗时」这类 agent 指标的聚合上。
3. **空值语义要显式。** Empty 是单位元、NULL 是未知、零是真实值，三者分开。把空值语义编码进类型与注释，能避免大量分布式边界 bug。
4. **哈希定位加精确比对。** 哈希只负责分桶，相等性由逐列比较兜底——这是任何键值对消歧场景的稳妥范式。
5. **上限要报错而非静默截断。** 组数超限时明确报错并给出调参建议，让用户知道结果不完整，比悄悄丢组更负责任。
