---
project: solr
feature: stats-component-two-phase-aggregation
title: "统计的两次累加：分片各自算局部值，协调节点再用同一种对象累加回来"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/handler/component/StatsComponent.java
    symbols: [StatsComponent, prepare, process, modifyRequest, handleResponses, finishStage, unwrapStats, convertToResponse]
  - path: solr/core/src/java/org/apache/solr/handler/component/StatsInfo.java
    symbols: [StatsInfo, getStatsFields, getStatsField, getStatsFieldsByTag, getAggregateStatsValues, tagToStatsFields, distribStatsValues]
  - path: solr/core/src/java/org/apache/solr/handler/component/StatsValues.java
    symbols: [StatsValues, accumulate]
  - path: solr/core/src/java/org/apache/solr/handler/component/StatsField.java
    symbols: [StatsField, getOutputKey, computeBaseDocSet, computeLocalStatsValues, getTagList]
---

# 统计的两次累加：分片各自算局部值，协调节点再用同一种对象累加回来

## 先讲个场景

在分布式集合上请求某个数值字段的统计，你会同时得到总数、最小值、最大值、平均值、平方和与标准差、以及按需的百分位。协调节点拿到的不是「原始值列表」，而是一批已经在各分片上算好的局部结果；平均值一类的量若把各片平均值再取一次平均，就会偏离真实值。更隐蔽的是，不同分片的文档集本身也可能不同。

所以统计的实现分两层：分片侧把文档集里的字段值折叠成一份局部值，协调节点把各分片的局部值**用同一个统计值对象**再累加一次。真正关键的不是哪一行代码做加法，而是「两份局部值能不能合成一份正确值」这一语义必须由统计对象自己保证——它累加的是可合并的量（计数、和、平方和、最值），而不是把平均值再平均一遍。

## 一句话职责

`StatsComponent` 在 `prepare` 里把 `stats.field` 参数解析成 `StatsInfo`（一组 `StatsField`），并在每个 `process`/`handleResponses`/`finishStage` 阶段驱动同一个聚合容器。`StatsInfo` 在构造时为每个输出键创建一个 `StatsValues` 实例放进 `distribStatsValues`；分片返回后，`handleResponses` 逐个调用它的 `accumulate(NamedList)`；最后的 `finishStage` 把聚合结果转成响应结构。单机请求与分布式请求走的是同一段代码，区别只在于有没有分片响应需要累加。

## 机制是什么

### 一条请求从参数解析到两次累加

`prepare` 在 `STATS` 为真时置 `needDocSet`、把 `doStats` 置真、构造 `StatsInfo`，随后做一次前置校验：`isPointField` 且没有 docValues 的字段直接报 `BAD_REQUEST`，理由写在异常消息里「Can't calculate stats on a PointField without docValues」。这一步把「统计需要 docValues 支撑」当作请求级约束，而不是等到集合构建时才失败。

分布式路径的 `modifyRequest` 只给 `PURPOSE_GET_TOP_IDS` 那一次分片请求打上 `PURPOSE_GET_STATS`，其余请求显式把 `STATS` 参数设成 `false`——统计随首选回文档的那次请求一起下发，而不是单独再发一轮。注释里那句「我们也可以把这些统计参数删掉」说明实现选择的是保留参数、只改开关；这与 `prepare` 之后不再重读参数并不冲突，因为分片侧是按收到的参数独立解析的。

`computeBaseDocSet` 的默认返回是 `rb.getResults().docSet`，只有当该字段带 `ex` 排除列表且请求上下文里存在 `tags` 映射时才重算：它按排除的 tag 从 `tags` 里取对应的 `QParser`，用 `IdentityHashMap` 收集要排除的 `Query` 对象，再把主查询与未被排除的过滤查询重新交给 `searcher.getDocSet(qlist)`。解析失败会包成 `BAD_REQUEST`，注释说明正常情况下请求早该在解析阶段失败，这是兜底。因此「同一请求里不同 `stats.field` 统计的文档集可以不同」是显式支持的，而不是实现疏漏。

`computeLocalStatsValues` 有三条分支：统计项为空时直接返回一个新对象（注释举的例子是 `stats.field={!min=$domin}myfield` 且把开关关掉，等于什么都不算）；非点字段的多值字段走 `DocValuesStats.getCounts`；其余走 `computeLocalValueSourceStats`。前两条路径都产出同一个 `StatsValues` 接口的实现，所以分片返回值对协调节点是同构的。

<figure class="wiki-viz" data-viz="solr-f26-stats-two-phase" data-kind="flow-chart" data-title="准备、分片局部、协调累加与收尾四个阶段，累加容器全程是同一批 StatsValues"></figure>

### 响应先被剥开一层，才交给累加

分片返回的外层是 `stats`，真正的字段结果在 `stats_fields` 里。`handleResponses` 先用 `SolrResponseUtil.getSubsectionFromShardResponse(rb, srsp, "stats", false)` 取子节点，取不到就 `continue`，再用 `unwrapStats` 剥出 `stats_fields`，之后才对每个字段键调用 `allStatsValues.get(key).accumulate(shardStv)`。这个顺序说明「缺统计的分片」不会导致失败，只是不参与累加；而键存在与否由 `StatsInfo` 在构造时决定，所以 `get(key)` 返回的必定是先前创建好的对象而不是新建的。

## 数据结构长什么样

### 三个容器分别管字段、映射与聚合

| 对象 | 持有内容 | 本页关注的边界 |
|---|---|---|
| `StatsInfo` | `statsFields`（列表）、`distribStatsValues`（输出键 → `StatsValues`）、`statsFieldMap`（输出键 → `StatsField`）、`tagToStatsFields`（tag → 字段列表） | 构造时一次性建齐；`getAggregateStatsValues()` 返回不可修改的视图，注释说明「可能不完整，但永不为 null」。 |
| `StatsField` | 单个 `stats.field` 的解析结果、tag 列表与输出键 | 一个参数可以挂多个 tag；tag 与键的映射在 `StatsInfo` 里维护，字段本身不保存聚合状态。 |
| `StatsValues` 接口 | `accumulate(int docID)`、`accumulate(BytesRef, count)`、`accumulate(NamedList<?> stv)`、`getStatsValues()` | 前两个用于分片内逐文档/逐值累加，最后一个用于把分片局部结果再累加回聚合容器。 |

`StatsInfo` 的构造里有一处容易忽略的先后：`statsFields.add`、`tagToStatsFields` 追加、`statsFieldMap.put`、`distribStatsValues.put` 各自发生，但**只有 `distribStatsValues` 是在构造时立刻创建聚合对象**。因此聚合容器的存在不依赖分片是否返回，`handleResponses` 里可以直接 `get(key)` 而不判空。

`StatsValues` 的累加接口是分层的：`docID` 版用于在分片本地遍历文档集，`BytesRef` 版用于遍历 docValues 值（带出现次数），`NamedList` 版用于把别的分片算好的结果合并进来。三种入口最终都必须产出可合并的量，否则 `NamedList` 版就失去了意义。

`tagToStatsFields` 与 `statsFieldMap` 都用 `LinkedHashMap`，而 `statsFields` 是 `ArrayList`，三者保持同一插入顺序。请求里写了几个 `stats.field`，聚合容器就有几条；两个字段即使指向同一 schema 字段，只要输出键不同就是两条独立的累加轨迹——输出键才是聚合与响应结构的身份，字段名只是它的一部分来源。

`StatsInfo` 在构造末尾没有额外校验，例如不检查输出键是否重复：`distribStatsValues.put` 用的是同一个键，后一个会覆盖前一个。因此两条 `stats.field` 若解析出相同输出键，前一条的 `StatsValues` 会从聚合容器里消失，而 `statsFields` 列表里仍留着它。单机 `process` 按列表遍历，`convertToResponse` 却按映射遍历，两处口径因此在键重复时分叉。

`StatsField` 一侧持有所在字段的解析结果与排除列表，`computeBaseDocSet` 与 `computeLocalStatsValues` 都是它的方法。于是「字段级过滤」与「字段级统计项选择」都被收在一个对象里，协调节点不需要知道这些细节，只按输出键累加。代价是这两类语义差异全都隐没在同一个键下面：响应里看到的是 `price` 的一个数字，看不出它的文档集是否排除过某条过滤。

`StatsValues.getStatsValues()` 返回的 `NamedList` 既是「分片侧的输出」也是「协调侧的输入」：`handleResponses` 把分片那个 `NamedList` 直接交给 `accumulate`，同一份结构在两处被解释，所以字段名与类型必须在两侧保持一致，否则累加会静默地少算而不抛错。

## 怎么实现的

### `doStats` 是贯穿四个阶段的开关

`prepare` 置位 `rb.doStats` 之后，`process`、`modifyRequest`、`handleResponses`、`finishStage` 都以它为第一道判断：没请求统计时直接返回，不改分片请求、不累加、不写响应。这让「统计是否参与」成为响应构建器上的一个布尔，而不是各阶段各查一次参数——参数在 `prepare` 之后就不再被读取。

`finishStage` 还多一个阶段判断：`rb.getStage() != ResponseBuilder.STAGE_GET_FIELDS` 时返回，注释写「等到 STAGE_GET_FIELDS，让 result 先进入响应，纯为了美观」。随后它把聚合结果写进 `rb.rsp`，并把 `rb._statsInfo` 置空以释放对象。注意它写的是**同一份** `getAggregateStatsValues()`，而不是重新计算；`process` 阶段单机路径写的是局部值，两者在分布式下不会同时发生。

### 收尾时输出结构与单机路径一致

`convertToResponse` 无论输入是局部值还是聚合值，都生成 `stats` 套 `stats_fields` 的两层 `SimpleOrderedMap`，每个键下有该字段的 `getStatsValues()` 结果。这使得单机与分布式两种返回可被同一份客户端解析；代价是分布式路径里「何时累加」完全隐藏在 `handleResponses`，从响应结构上看不出这份数据是被合并过的。

<figure class="wiki-viz" data-viz="solr-f26-stats-accumulate" data-kind="state-diff" data-title="分片局部值、剥壳后的字段值、聚合容器与最终响应四者的对应关系"></figure>

## 一次操作里数据怎么变

设一个两分片的集合，请求 `stats.field=price` 与 `stats.field={!tag=p}rating`。`prepare` 构造 `StatsInfo`：两条参数各生成一个 `StatsField`，`distribStatsValues` 得到两个键对应的 `StatsValues`，`tagToStatsFields` 只有 `p` 一项。`modifyRequest` 让首轮分片请求带上统计，其余请求把 `STATS` 关掉。

第二个可对照的场景是 `ex` 排除。若某条 `stats.field` 用了 `{!ex=type}price`，而请求里另有一条带 `tag=type` 的过滤查询，则该字段的 `computeBaseDocSet` 会重建文档集：主查询与未排除的过滤进入 `qlist`，被排除的那条不进。于是同一次请求里 `price` 的统计面向更大的文档集，别的字段仍按原文档集统计。这个差异在响应里看不出来，因为每个字段只报自己的数字。

分片 A 与 B 各自在自己的文档集上算出局部值并返回。协调节点的 `handleResponses` 对每个响应先取 `stats` 子节，剥出 `stats_fields`，然后对每个存在的字段键调 `accumulate(shardStv)`：`price` 的和与平方和相加、最值取极值、计数相加；`rating` 同样按自己的统计类型处理。若某个分片的响应里没有 `stats`，这一片就被跳过，聚合容器不会因此变成 null，也不会凭空造出一条空值。

`finishStage` 在 `STAGE_GET_FIELDS` 阶段把聚合结果写进响应，并把 `_statsInfo` 置空。单机部署下走 `process` 分支：`computeBaseDocSet` 与 `computeLocalStatsValues` 直接产出一份值，写进响应，没有 `accumulate` 这一步。两种部署的差别只在「有没有第二次累加」，输出结构完全相同。

还有一条分布式下的细节：`PURPOSE_GET_STATS` 只挂在取回首选文档的那次请求上，所以统计与文档取回共享同一次往返，但也意味着分片对统计的文档集判断发生在取回文档之前。若两次请求之间发生了 commit 或新的删除，统计与随后取回的文档可能来自不同版本；响应里并不会提示这种版本差异。

### 分片侧的省略与空值是两种情况

`computeLocalStatsValues` 在统计项为空时返回一个新建的 `StatsValues`，此时该字段仍然出现在响应里，只是各项没有数值来源；这与分片完全没返回 `stats` 子节是两回事：前者是一个参与累加的「空壳」，后者在 `handleResponses` 里被 `continue` 掉。两者在最终响应上可能都表现为字段存在、数值缺失，但一个来自请求参数（把统计项关掉），一个来自分片响应缺失，排查时应当分开归因。

## 关键取舍

- **聚合放在同一批对象上累加。** `distribStatsValues` 在构造时就建好，分片结果逐片喂进去，最后读一次。好处是不需要在收尾时重算、也不怕漏片；代价是「聚合结果是否完整」无法从对象本身判断，只能靠响应里出现了几个分片的 `stats` 子节来推断。
- **统计搭在首选回文档那次请求上。** 不给统计单独发一轮分片请求，用 `purpose` 位把两者绑在一起，减少一次往返；代价是 `modifyRequest` 必须显式关掉其余请求的统计参数，否则会在不需要的请求上重复计算。
- **前置校验放在 `prepare`。** `isPointField` 且无 docValues 的字段在请求期就被拒绝，错误消息直接指出缺什么；代价是这条约束只在「已启用统计」时生效，不用统计的请求不受它影响。

## 边界与常见误解

- **分布式统计不是「先取回文档再本地算」。** 分片只回局部值与计数，协调节点不重新读文档；因此没有办法从响应里恢复原始值序列，也无法计算局部值没有覆盖的新统计量。
- **`getAggregateStatsValues()` 的「可能不完整」指的是还没收到全部分片。** 它在构造时就返回一个含全部键的映射，注释说明对象永不为 null；把「键都在」误读成「数据都到了」会得出过早的结论。
- **跳过分片响应不等于该分片无数据。** `stats` 子节缺失时 `handleResponses` 直接 `continue`，既不报错也不补零；要判断覆盖情况应看分片响应的成功/失败计数，而不是看聚合对象里的键是否齐全。
- **不同字段的文档集可以不同。** `computeBaseDocSet` 用 `ex` 排除列表重建文档集，只对带了排除的字段生效；因此同一响应里两个字段的计数与和可能建立在不同文档集合上，把它们互相比较得出的差值是「排除的过滤」而不是数据缺失。
- **输出键重复不会报错。** 两条 `stats.field` 落到同一输出键时，聚合容器与响应映射只保留后一条的对象，而字段列表里两条都在；单机路径按列表遍历、响应按映射输出，同一请求的两种遍历口径因此不一致。

## 源码落点

- [组件四阶段与前置校验](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/StatsComponent.java#L38-L121)：`prepare` 拒绝无 docValues 的点字段、`process` 单机路径、`modifyRequest` 的 purpose 位、`handleResponses` 与 `finishStage`。
- [响应剥壳与结构转换](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/StatsComponent.java#L123-L148)：`unwrapStats` 取 `stats_fields`、`convertToResponse` 的两层包裹。
- [字段解析与聚合容器](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/StatsInfo.java#L33-L104)：四个容器的建立顺序与 `getAggregateStatsValues` 的不可修改视图。
- [统计值接口的三重入口](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/StatsValues.java#L30-L77)：按文档、按值、按分片结果三种累加。

## 参考

- [Apache Solr 统计组件实现](https://github.com/apache/solr/blob/main/solr/core/src/java/org/apache/solr/handler/component/StatsComponent.java)：本页依据的源码位置；未在本机构建 Solr、未运行其测试。
- [Solr 的 stats 组件文档](https://solr.apache.org/guide/solr/latest/query-guide/stats-component.html)：`stats.field` 与返回结构的外部说明；本页只用本地源码核对，不引用未验证的性能结论。

## 与主核 / AI 的关系

把统计结果当作检索质量或数据画像的输入时，要知道它是「两次累加」的产物：局部值覆盖的范围由各分片的文档集决定，聚合值只是可合并量的再相加，不包含未被算进去的文档。判断一份统计是否可用，应当同时看分片响应覆盖与字段的 docValues 前提，而不是只看键是否齐全。这类数值也不应与向量相似度或排序分数混为一谈，它们衡量的是不同对象。
