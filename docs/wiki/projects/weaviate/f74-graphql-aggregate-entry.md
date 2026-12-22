---
project: weaviate
feature: graphql-aggregate-entry
title: GraphQL Aggregate：入口校验、度量树与跨分片小计
page_type: feature
schema_version: 2
refs:
  - path: adapters/handlers/graphql/local/aggregate/aggregate.go
    symbols: [Build, classFields, classField, classPropertyFields, classPropertyField, metaObject, makePropertyField, passThroughResolver]
  - path: adapters/handlers/graphql/local/aggregate/resolver.go
    symbols: [Resolver, resolveAggregate, extractProperties, extractAggregators, extractGroupBy, extractLimit, extractObjectLimit, validateObjectLimitUsage, makeResolveClass]
  - path: adapters/handlers/graphql/local/aggregate/properties.go
    symbols: [numericPropertyFields, datePropertyFields, booleanPropertyFields, referencePropertyFields, extractReferenceAggregation]
  - path: entities/aggregation/params.go
    symbols: [Params, ParamProperty, Aggregator, ParseAggregatorProp, IsCountStar]
  - path: entities/aggregation/result.go
    symbols: [Result, Group, Property]
  - path: entities/filters/path.go
    symbols: [Path, ParsePath]
  - path: usecases/traverser/traverser_aggregate.go
    symbols: [Aggregate, addTypeInformation]
  - path: adapters/repos/db/search.go
    symbols: [DB]
  - path: adapters/repos/db/index.go
    symbols: [aggregate, aggregateShard, aggregateOnReplica]
  - path: adapters/repos/db/shard_aggregate.go
    symbols: [Aggregate]
  - path: adapters/repos/db/aggregator/shard_combiner.go
    symbols: [ShardCombiner, Do, combineGrouped, combineUngrouped, RestoreSerializedAggregators, mergeIntoCombinedGroupAtPos, mergeNumericalProp, mergeDateProp, finalizeNumerical]
---

# GraphQL Aggregate：入口校验、度量树与跨分片小计

## 先讲个场景

内容团队要按作者的投稿状态统计每类文章数量、平均字数和近一年内发布时间范围。它不需要每篇文章的正文或向量，只想取一个统计结果；数据分散在多个分片，作者也分布在不同节点。客户端写成一次 `Aggregate`，指定 `groupBy`、度量字段和 `where`，还可在不做分组时只取 `meta { count }`。这些统计值将随过滤器、上报时间与来源集合解释，而不是一个和对象记录无关联的缓存数字。

下面三个时点都要分清：入口把 GraphQL 参数变成 `aggregation.Params` 并对明显无效的请求报错；索引把可用候选分派到各分片，分片算局部小计；顶层再按真正的汇总规则合并。它还要先把参数的用法与执行模型对接，再保留实际数据在分片内的取值范围。因此这里即使没有要求返回每篇文章，也不代表它在执行前就能不碰任何候选数据、不经历任一远程调用或不对错误负责。

## 一句话职责

`classField` 为每类构建统计输出形状与参数；`resolveAggregate` 把 `groupBy`、`limit`、度量子树、`where`、近邻、混合和 `tenant` 转成 `aggregation.Params`，并进行一部分入口校验和权限检查；`Traverser.Aggregate` 进一步补向量和目标校验；`Index.aggregate` 从读路由计划选分片、汇集 `aggregation.Result`，`ShardCombiner.Do` 合并。GraphQL 层只把返回的 `Groups` 交给协议层；入口不把它们聚合两遍，图里常称作两阶段是为了区分局部与全局合并。

## 机制是什么

### 先分“要算什么”和“用什么办法算”

GraphQL 的类型树来自类的每个属性。`classPropertyFields` 为普通属性建立按类型可选的统计对象，另外加 `meta` 和 `groupedBy`。一次请求中，客户端每个属性下的 `mean`、`minimum` 等叶子选择，经 `extractAggregators` 变成 `ParamProperty.Aggregators`；返回的仍是每属性一份 `aggregation.Property`，GraphQL resolver 按字段拿到对应的统计值。`groupedBy` 是 GraphQL 的输出元信息字段，下划线前缀不在源码字段名里；它不是某个类的真实属性，`resolver.go` 的 `extractProperties` 明确把它从普通计算清单中剔除，否则底层会去 schema 找不存在的字段。

`groupBy` 是输入参数，为路由到分组执行提供路径；`groupedBy` 是输出对象，告诉你这一组的键及其路径。`meta { count }` 既可以作为无分组的结果计数入口，也可以留在分组统计输出里。`extractProperties` 只在看到 `meta` 时设 `IncludeMetaCount`，不把输出层存在这个字段等同于必然请求了对象计数；具体是否做快速计数还由更严格的 `IsCountStar` 决定。`where` 是候选取集条件，`limit` 在分组语义里通常是组数，在非分组结果中另有含义；`objectLimit` 只参与某些近邻和混合召回，不是 GraphQL 输出页大小。

这个聚合协议的重组与查询执行并不一一对应。入口的 `aggregate.Build` 用 `FieldsThunk` 增加类统计类型，参数表包括 `limit`、`where`、`groupBy`、`nearVector`、`nearObject`、`objectLimit`、`hybrid`，模块可另注入项目要的参数。比如该方法本身并不列出独立 `bm25` 参数；本文不把 BM25 聚合法写成默认 GraphQL 入口的一等分支。模块提供的查询和 hybrid 内的参数应另行看实现，不拿查询 Get 的参数表照搬。

## 数据结构长什么样

`aggregation.Params` 是被分发到索引和各分片的输入对象。`ClassName`、`Tenant` 定位集合，`Filters` 是已解析的条件，`GroupBy *filters.Path` 为可选分组路径。`Properties []ParamProperty` 保存「属性名 → 所请求的度量列表」，`IncludeMetaCount` 控制顶层对象计数请求，`Limit` 约束组的数量，`ObjectLimit` 用于输入召回。`NearVector`、`NearObject`、`Hybrid` 与 `ModuleParams` 保留搜索来源；`SearchVector`、`TargetVector`、`Certainty` 是随后由 Traverser 填的模型。`Params` 自带 `Selection` 字段；本文主要依据入口实际赋值，不会假设 GraphQL 已经填充这份可选模型。存储中还要读取属性名/分布等对应的实际对象信息，而不能从 Params 中的组键或一个 `limit` 就预测返回组数。`IncludeMetaCount` 与 `IsCountStar` 一个表示请求有计数组合、一个实际决定能否绕过完整聚合，请分开读。

`filters.Path` 有 `Class`、`Property` 和可选 `Child`。`extractGroupBy` 要求参数是列表，并由 `ParsePath` 为根类补上开头位置后按类名/属性名交替解析；这样合法的多层引用路径能保留目标类，不会被一个点号拆成普通文本。grouper 当前明确拒绝超过单层长度的分组路径，因此入口能表示路径不是能执行任意跨引用分组的证明。`ParamProperty.Aggregators` 由 `ParseAggregatorProp` 解析叶名：数值属性有 `sum`、`mean`、`minimum`、`maximum`、`mode`、`median`、`count`，布尔有 `totalTrue`、`false` 与计数/占比，日期可求极值/分布类度量，文本看到的是 `topOccurrences` 和公共项 `type`，引用含 `pointingTo`、`type`。这只是解析合法个名，具体类属性是否允许该度量还取决于类型与实际计算代码。

`topOccurrences` 的默认局部额度由 `NewTopOccurrencesAggregator` 给出 5，提取器还优先用 `extractLimitFromArgs` 把字段上的 limit 覆写进 `Aggregator.Limit`；它与组数 `limit` 不是同一份指针。`aggregation.Result.Groups` 是合并与返回的公共容器。每个 `Group` 有 `GroupedBy`、`Count` 与 `Properties`，`GroupedBy` 含组值及来源路径。`GroupedBy == nil` 表示无分组的整体结果；无分组时也可能返回一个这样的结果槽，即使列表里只有一个元素，也应根据 `GroupedBy` 判定结构。每个数值/日期度量有统计用的值容器，布尔用数量结构，引用是 `pointingTo` 与类型。部分算法把中间分布放在内部键中，在跨节点传回后靠 `RestoreSerializedAggregators` 恢复；这些结构不是用户要求直接选出的 GraphQL 结果。内部状态含义是合并临时工作，字段值才是要回给客户端的数据：同一个 `Properties` 容器在局部执行、恢复和最终化之间可以承担不同目的，不应简单拿来直接做 JSON 回包。它也不保存整个候选对象正文，副本汇总仅依靠要算组键与统计所需信息。

## 怎么实现的

### 1. 先由 schema 定只允许声明哪些度量子字段

`Build` 若没有类就返回错误；`classFields` 构建 `AggregateObjectsObj`，每类的 `classField` 把返回类型变成 `[]Aggregate<Class>`，并设置 `FieldsThunk` 生成类属性和参数。该 Thunk 不能正常返回构建错误，因此 `classPropertyFields` 的失败会用 panic 表达。`classPropertyField` 根据 `schema.DataType` 选 `numericPropertyFields`、`datePropertyFields` 等；例如日期输出字段是 `String`，数值平均输出 `Float`。`makePropertyField` 的 resolver 从真实的 `aggregation.Group.Properties[property.Name]` 取单个属性结果，所以一个字段下面 ≠ 另一字段下，一个结果里不存在的字段会报错而不是重新查询。

有些类型此处直接返回 nil 或没有给出可聚合字段定义：地理坐标和电话号码属于当前跳过范围，UUID、对象和对象数组也未加入；文本、整型/浮点数组和布尔数组按对应的组求值器处理。这种“GraphQL 树里没挂该对象”是能力声明，不能与底层度量空集合、字段值为 null 混淆。`metaObject` 把 `meta { count }` 绑定到 `aggregation.Group.Count`；`groupedBy` 的 resolver 从来源 `Group` 或 map 读取，不是再扫倒排。按类型分别构造输出，减少将不可用字段错误暴露为可执行配置的机会。

### 2. AST 提取：边读度量选择，边处理特殊项

`resolveAggregate` 先验证来源 map 有可用 `Resolver`，提取 `tenant`，以 `READ` 检查 `ShardsData`。随后 `extractProperties` 遍历顶层选择：`groupedBy`、`__typename` 不进属性请求；`meta` 置 `IncludeMetaCount`；其他叶子先做首字母小写，例如 GraphQL 的 `WordCount` 会变为 schema 的 `wordCount`，再为它调用 `extractAggregators`。因此属性名到参数名并不是完全不改变，下划线/普通错误大小写等仍由 schema 名称约束决定。`ParseAggregatorProp` 的未知度量会返错，`__typename` 在内部子项被跳过；不会把查询元信息发去计算。

`resolveAggregate` 提取 `groupBy`、`limit`、`objectLimit` 后，对非空 `objectLimit` 立即验为正整数，再提取 `where` 并验证权限；解析近邻、模块参数与 hybrid；把所有输入放入 `aggregation.Params`。`validateObjectLimitUsage` 允许 `NearObject`、`NearVector`、非空 `ModuleParams` 或 `Hybrid`，普通列表的 `objectLimit` 会被拒绝。这里的报错不必然意味着已经跨节点查询过一轮；它常发生在向 `resolver.Aggregate` 调用的前一步。返回前 `makeResolveClass` 会再包装用户错误，过载的 `queryadmission.ErrOverloaded` 还要先经 `errors.Is` 转成限流语义，免得把入口错误与下游资源拒绝平铺。

### 3. Traverser 再验证，不是把入口的第一次检查当全部

`Traverser.Aggregate` 先增加查询指标，再 `validateFilters`，对过滤涉及引用或元数据做权限验证；nearObject 的种子继续 `authorizeNearObjectBeacon`。有近邻或模块参数时 `validateNearParams`、`targetFromParams`、`GetTargetVectorOrDefault`、`vectorFromParams` 负责确定目标、可能做模块向量化、取实际向量，写入 `TargetVector`、`SearchVector`。这不是“任何语义查询都能不经模块处理”；未提供有效 certainty 且未提供 `objectLimit` 会报错误。hybrid 若没有现成向量，也会提取 certainty 或回退到输入上限要求。此处的 `certainty`/向量目标仍是聚合输入，不是把 GraphQL 输出字段改成向量。

`vectorSearcher.Aggregate` 后，`addTypeInformation` 只针对请求了 `TypeAggregator` 的属性附上 schema 类型；它遍历返回的每个组，必要时建立 `Property`，引用类型还填 `PointingTo`。注意有些度量如 `pointingTo` 自己可以计算，而只需 `type` 的结果即使没有实际统计也可以用 schema 补出来，所以不能把 `type` 的返回值当已证实存在引用目标。这里位于分片汇总之后，补的是局部结构没带的输出语义。

### 4. 索引分发：分片局部代价与全局合并是两层

数据库 `DB.Aggregate` 按类名取 `indexForRead`，`Index.aggregate` 先 `buildReadRoutingPlan(tenant)`。`IsCountStar` 确定为仅要顶层数量且没有过滤、分组、度量、限制、向量或模块等条件时，走 `aggregateCount`；不走这一专门分支不表示错误，其他请求进入通用聚合。通用路径对 `readPlan.SpreadReplicas()` 生成独立的局部任务，建 `replicasOf` 分组记录同片可选副本。`eg` 限制并发但允许各分片并行，索引先 `eg.Wait()` 再 `ShardCombiner.Do`，即不是边收边草率重算全局数字。

每个局部任务经 `aggregateShard` 遍历首选先的候选副本，某次 `aggregateOnReplica` 返回错误才轮询同分片其他候选；上下文取消就停。本地直接 `shard.Aggregate`；远端经过 `admitRemoteRead`、远端调用和 `RestoreSerializedAggregators` 还原不可直接 JSON 表达的统计中间状态，载荷畸形会被报错。准确地说，这里“随机抽查”不是正确性策略：不同副本不是全部拿来逐条相加；正常按路由计划选中的可读副本计算，只有局部读取失败时才换仍属同分片的备选。这样避免把副本当成独立分片重复计数，代价是可能只返回选定副本的状态。

### 5. 局部扫描：grouper 先识别，aggregator 再计值

`Aggregator.Do` 是否分组决定路径。`groupedAggregator` 由 `grouper` 识别组：`Do` 检查路径和向量，既无过滤又无向量/hybrid 时 `groupAll` 用 `ScanAllLSM` 扫描对象并把分组路径做 `PropertyExtraction`；有过滤或检索输入时 `groupFiltered` 先取候选 docID，`docid.ScanObjectsLSM` 只在候选中读取分组属性。这里的候选取得可能走向量或 hybrid，而不仅仅是倒排；`addElementById` 对数组逐项喂给 `addItem`，同一对象在同一组由 `map[uint64]struct{}` 去重，引用则使用 beacon 字符串，防止本地/远端类型不一致拆出两个同名组。

`aggregateAndSelect` 将局部候选归成计数和 docID 列表，`insertOrdered` 保留局部 top-N 组；随后 `aggregateGroup` 按这些 docID 计算选中组的属性度量。局部 `limit` 阻止为全部长尾组再做二次扫描，但这不等于全局只有这些小分片组就永远够。把顶层 `limit` 给局部前要核对其传递路径和必要的垫高；聚合完整性要求跨片的同键组能做小计组合，不能拿某一分片的命中来代表全集。选择组数与在选中的组里计算复杂的分布度量的成本不是一个数量级。

### 6. 为什么合并不只是加总各片已算出的数字

`ShardCombiner.Do` 收纳各结果，恢复序列化中间量，全空返回空 `Result`；以首个非空结果的 `GroupedBy` 判断全局是否有分组，后续若混入另一类结构直接报错。无分组调用 `combineUngrouped`，将各片首个槽合并修正到同一槽。分组调用 `combineGrouped`，先 `getPosOfGroup` 按 `GroupedBy.Value` 找同键，有则合并，无可复制到全局列表；完成后 `finalizeGroup` 消去临时中间量，按组 `Count` 降序排序。在 `grouper` 当前分支里没有额外后截未发现，不能把最后 `Count` 降序误说成隐含全局 top-K；返回组数量由局部限制、组键寻址与调用方参数共同形成。不能拿局部排序预测全局顺序。

`mergeNumericalProp` 先吸收分布的计数对，再处理 `sum`、`count` 等可加量，`mean`、`median`、`mode` 则从合并后的足够分布重算；`finalizeNumerical` 清掉临时 `_numericalAggregator`。日期分支同理先合 `_dateAggregator` 分布再求中位数/众数，极值用可比较值处理，另核对格式、字段类型和计数。布尔计数合起来后可在 `finalizeBoolean` 重算真/假百分比；文本的候选出现次数需作整组合并再选择；引用累加可比较目标。对真实均值的正确性而言，把各片均值简单等权平均会错误；例如 A 组一片有两个值 10、另一片有一个值 4，真实均值是 8；把两片的最终均值 5 和 4 直接等权平均则得 4.5。中位数更不能只传单片保单值。

<figure class="wiki-viz" data-viz="weaviate-agg-entry-roundtrip" data-kind="sequence-diagram" data-title="一次 Aggregate：入口折叠、局部执行、顶层合并后再展开"></figure>

### 7. 入口小计与一层校验：别把实时性当成强事务承诺

分片入口 `Shard.Aggregate` 通过节点级 `QueryAdmission.Admit` 取预算，持有到聚合返回，然后按需取目标向量索引并调用 `Aggregator.Do`。因此即使在 GraphQL 入口没有请求到对象列表，也会有真实的局部计算和准入。`Index.aggregate` 的局部并行与 `Shard.Aggregate` 的节点预算相互叠置，不能在“已经开始分片聚合”之后还宣称一定没有等待。上层错误可以来自权限、格式、未知类、类型不支持、远端、取消或拒绝，它们不应混为同一统计意义上的零。

本页的“入口先过一遍”对应多个入口校验点：`resolveAggregate` 的 GraphQL 参数与权限，Traverser 的模型校验和向量目标解析，再到分片度量能处理的范围。不是一份表把所有字段名校验都在入口完全检查一次。运行时读取对象、合并形似但类型不同的字段、局部扫描等都可能在最后一层才暴露；因此错误可以发生在 RPC 后。局部缓存/视图与确定读路由给出可执行视图，但跨分片汇总并非对所有并发生命周期提交统一的一项关系事务，别把时间上并行读到的列当作一个写锁内快照。

<figure class="wiki-viz" data-viz="weaviate-agg-entry-reject-flow" data-kind="flow-chart" data-title="封装阶段能拦下哪些错：参数与权限已进、计算未必开始"></figure>

## 一次操作里数据怎么变

以“只按 `status` 分组，求 `words` 的 mean，`limit:2`，并附 `meta { count }`”为例。连接器的输入 `Properties` 有 `{Name:status, Aggregators:[]}` 和 `{Name:words, Aggregators:[mean]}`，`IncludeMetaCount` 为是，`Limit` 指针为 2。AST 中的 `groupedBy` 是输出元信息，不形成额外要扫描的属性；参数上的 `groupBy` 则是筛选出局部键的路。

| 阶段 | 数据形态与变化 | 合并后果 |
|---|---|---|
| GraphQL 参数折叠 | `Params` 持有分组路径、度量要求和 `where`、`tenant` 等执行要求 | 不接收对象正文作为结果；如果需先做向量或混合召回，Traverser 会在 `Params` 补向量和 certainty |
| 局部聚合 | 每片得到例如 A=2、B=1 的小组。数值度量带本片足够统计状态，而不是只有用户看到的 mean 字段 | 同组对两片做同键合并，Count 加总；均值根据分布或和与数，不按分片数做简单平均 |
| 顶层结果 | `Groups` 包含已清除内部键的组和 `Properties`，按 Count 降序 | 对候选某组 A，第一片两个值都是 10，第二片一个值是 4，全局均值 8；不能保留两片各自的 5 与 4。 |
| GraphQL 展开 | `classPropertyFields` resolver 对每个 group 读其 `Properties` 与 `Count`，输出客户端选的 mean 和 meta.count | 返回字段是序列化视图；`groupedBy.path/value/count` 可以读，其他未选择度量不显式返回 |

只有一个 shard 与多个 shard 在顶层都走共同接口，但快路 `IsCountStar` 可以不需要构造逐组度量；纯计数与需要均值/中位数的请求，不能用相同代价预期。若客户端只改变 GraphQL 输出字段，而参数里仍存在近邻、候选或分组要求，也不会因此取消底层扫描。若只选 `meta { count }` 但带 `groupBy`，count 按 `Group.Count` 统计该组对象；不能把各组数量再加总无用地等同于原始筛选命中数，因为一个对象的数组字段可贡献多个键，而顶层只取部分组也会改变可见总数。

这些变化也解释了为何聚合结果不是一组平均值的集合：局部小计先进入合并与初始化的对象，最终才被 GraphQL 按所选子字段展开。客户端选 `meta { count }` 和统计属性并不对应网络层面的两块独立计算；剖开时看到的是实际返回对象、附加类型、内部统计状态与后续清理，彼此出现在不同阶段。

<figure class="wiki-viz" data-viz="weaviate-agg-entry-shard-totals" data-kind="collection-state" data-title="合并前是分组局部统计状态，合并后才成为用户看到的数值"></figure>

## 关键取舍

一对较清晰的边界在 GraphQL 入口与索引：**入口负责合法性/参数归一，执行层负责数据形态**。把明显不存在的度量、坏的路径、非法 `objectLimit` 在发请求之前拒绝，避免无谓的节点往返；但没必要把需要在数据上知道的空值、类型、分布等都提前检查。因而有两次验证，有服务端统一的用户错误包装，也保留了分片真实失败的可能。

分组上限在局部执行前后是两层策略：分片先只求局部 top 组再算复杂度量，既减少长尾运算，又必须让顶层能作全局合并；局部数字足以提供贡献，全局不直接把局部的 mean/median 拼起来。跨节点恢复分布和校验能够保持汇总语义，代价是线路数据可能大于最终数字，多片不用同一副本做双算防止重复。`IsCountStar` 有独立的快速路，所以在压测中只测这个分支会高估普通带过滤、分组或 median 查询的能力。换言之，有 `meta { count }` 与只需要对象数并不总等价，有分组时要看 `Group.Count` 的组内口径。

## 边界与常见误解

- **GraphQL Aggregate 就是任意 SQL 聚合？** 不是。它的 schema 决定哪些属性有哪类度量、部分数据类型被跳过，分组路径当前也有跨引用限制。UC 的模型带更广输入，模块能扩展参数，不代表 GraphQL 默认在每种情况下都支持。
- **入口通过就等于所有分片成功算完？** 不。入口处理与 Traverser 检查只做确定性的参数/权限/模型准备；健康的聚合器会在分片再次检查、读取并合并。重试首选失败到达的其他副本是索引的行为，不能把每片回包都相加。
- **小计字段可直接加总？** 均值、众数、中位数和真值百分比不是靠加各片最终值就可靠，合并先吸收可重建统计的状态。跨节点键类型也要一致，源码 grouper 专门把引用 beacon 转为 plain string 防类型拆分。
- **两阶段就是外层入口再调用一个总节点？** 不。路由计划选择可读副本后并发局部计算，再由 `ShardCombiner` 在接收方重建；重试才可能落到不同副本。它不承诺所有分片处于同一业务数据切点，也不保证异常时隐瞒部分失败。

## 源码落点

| 路径与符号 | 职责 |
|---|---|
| `local/aggregate/aggregate.go` 的 `Build` / `classField` / `classPropertyFields` | GraphQL 查询形状、参数、输出类型 |
| `resolver.go` 的 `resolveAggregate` / `extractProperties` / `extractAggregators` | 校验、转换参数与度量、组装 `Params` |
| `entities/aggregation/params.go` / `entities/filters/path.go` | 聚合请求与路径结构、`IsCountStar` |
| `usecases/traverser/traverser_aggregate.go` 的 `Aggregate` / `addTypeInformation` | 模型验证、向量原料、类型描述 |
| `adapters/repos/db/index.go` 的 `aggregate` / `aggregateShard` | 读计划、分片并发、副本选择与结果合并 |
| `adapters/repos/db/shard_aggregate.go` 的 `Aggregate` | 节点准入与 `Aggregator.Do` 调用 |
| `adapters/repos/db/aggregator/shard_combiner.go` 的 `Do` / `combineGrouped` | 局部小计的键合并、恢复与最终化 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)
- [GraphQL 官方规范](https://spec.graphql.org/)
- [Weaviate Aggregate API 文档](https://docs.weaviate.io/weaviate/api/graphql/aggregate)
- 源码未规定固定跨节点往返数或固定入口校验延迟节省；本文按调用链描述。

## 与主核 / AI 的关系

AI 记忆与分析系统常用聚合回答“按主题/租户统计多少、近义词召回的平均得分、最常发生的引用对象”之类的问题。如果为每个候选拉回整篇再于模型上下文算平均，网络和去重代价很高；Weaviate 的入口把度量形状限制为明确的 DTO，存储层只汇总统计。它也可用于检索前的数据分布摸底，但本页的 `groupBy` 是输出分组，不是 Get 那种先按最佳命中折叠再取组的显示策略。

与主核相比，最值得借鉴的是 **不可直接相加的度量要带分布、同键合并规则、快路只对可证明条件放行**。需要强调的短板也要知道：中间分布可能消耗内存或带宽；入口和 executor 分散在多层，所谓校验有时到分片才完成。应用应缓存稳定的统计但不能将它当现实时财务账本；要转化为业务指标，需补充刷新时间、过滤条件以及对于不确定/空结果的解释。
