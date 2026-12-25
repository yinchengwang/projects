---
project: opensearch
feature: stats-flags-bitset-aggregation
title: "索引统计的位图开关：一次长整数携带全部分组，聚合是逐分片相加而不是采样"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/action/admin/indices/stats/CommonStatsFlags.java
    symbols: [CommonStatsFlags, ALL, NONE, Flag, all, clear, anySet, isSet, set, unSet, clone, groups, fieldDataFields, completionDataFields, includeSegmentFileSizes, includeUnloadedSegments, includeCaches, setLevels, includeIndicesStatsByLevel]
  - path: server/src/main/java/org/opensearch/action/admin/indices/stats/TransportIndicesStatsAction.java
    symbols: [TransportIndicesStatsAction, shardOperation, readRequestFrom]
  - path: server/src/main/java/org/opensearch/action/admin/indices/stats/IndexStats.java
    symbols: [IndexStats, getIndexShards, getTotal, getPrimaries, IndexStatsBuilder]
  - path: server/src/main/java/org/opensearch/action/admin/indices/stats/CommonStats.java
    symbols: [CommonStats, add]
  - path: server/src/main/java/org/opensearch/action/admin/indices/stats/ShardStats.java
    symbols: [ShardStats, Builder, getRetentionLeaseStats]
---

# 索引统计的位图开关：一次长整数携带全部分组，聚合是逐分片相加而不是采样

## 先讲个场景

调用一次索引统计接口，参数里只想要 `docs` 与 `store` 两项。返回的结构看起来和要全部指标时一模一样——每个分片都把字段填满，缺的只是没请求那几组是空的。一次跨节点请求要把这些选项传下去：若每个分组各用一个布尔字段，请求体就会膨胀，且新增分组还要再补一个字段。

OpenSearch 的做法是把 `Flag` 枚举的顺序号当作位号，把一组开关压进一个 `long`。`CommonStatsFlags` 在构造与读写时都围绕这个位图，并额外携带几项不在这张位图里的选项（分组名、字段名、是否包含未加载段、缓存类型、层级）。服务端拿到标志后按分片取统计，再在索引层面逐分片相加得到总计与主副本小计。所以同一份返回里存在三种口径：单分片的、整个索引的、只要主副本的；三者来自同一批分片对象，却回答不同的问题。

## 一句话职责

`CommonStatsFlags` 持有 `EnumSet<Flag>` 与若干附加字段，`writeTo` 把标志压成一个 `long`，`StreamInput` 读回时按位还原；`TransportIndicesStatsAction.shardOperation` 对每个分片构造 `CommonStats` 并收集 `commitStats`、`seqNoStats`、`retentionLeaseStats`、`pollingIngestStats`；`IndexStats` 把同一索引的分片统计按 shard id 归并，`getTotal` 把全部分片相加，`getPrimaries` 只加主分片。包起来看：位图决定「取哪些组」，聚合决定「怎么合」。

## 机制是什么

### 位图只装枚举，附加选项另存

`Flag` 的每个常量带一个 REST 名与一个位置号，从 `store` 的 0 排到 `recovery` 的 16，其中 14 号被注释说明「曾用于 Suggest」而空置。`writeTo` 遍历已选标志，用 `longFlags |= (1 << flag.getIndex())` 拼成一个长整数；读者在 `CommonStatsFlags(StreamInput)` 里反向按位检查。位号密度不满，但 `long` 有 64 位，仍留出扩展余量。

其余选项不在这张位图里：`groups`、`fieldDataFields`、`completionDataFields` 是字符串数组，`includeSegmentFileSizes`、`includeUnloadedSegments`、`includeAllShardIndexingPressureTrackers`、`includeOnlyTopIndexingPressureMetrics`、`includeIndicesStatsByLevel` 是布尔，`includeCaches` 是 `EnumSet<CacheType>`，`levels` 是字符串数组。它们各自按版本条件写出，因此「同一份标志」在不同节点版本上的序列化内容不同。

<figure class="wiki-viz" data-viz="opensearch-f35-stats-flags" data-kind="matrix-grid" data-title="十六个分组位与四类附加选项：位图管分组，其余字段管范围与粒度"></figure>

### 版本门槛决定哪些字段会出现在流里

读侧对 `Version.V_2_0_0` 之前的输入多读一个字符串数组（注释在写侧对应地补写空数组），保证旧版本发来的消息仍能解析；`includeCaches` 与 `levels` 只在 `V_2_14_0` 及以后出现；`includeIndicesStatsByLevel` 只在 `V_2_17_0` 及以后出现。这形成一条「按目标版本裁剪」的规则：同一个对象写到不同版本，得到的字节流长度不同，而读侧靠同一组版本判断还原对应字段。

`ShardStats` 的序列化也有同类门槛：`pollingIngestStats` 只在 `V_3_0_0` 及以后读写。它不参与标志位判断，属于分片统计结构自身的演进。两处门槛互不替代——前者管请求标志，后者管返回结构。

## 数据结构长什么样

### 标志对象与结果对象职责分工

| 对象 | 持有内容 | 本页关注的边界 |
|---|---|---|
| `CommonStatsFlags` | `EnumSet<Flag>`、`groups`、`fieldDataFields`、`completionDataFields`、四个布尔、`includeCaches`、`levels`、`includeIndicesStatsByLevel` | 构造时默认取 `EnumSet.allOf(Flag.class)`；`ALL` 与 `NONE` 是预置常量实例，`all()` 还把 `includeCaches` 设为全部缓存类型。 |
| `ShardStats` | 路由、路径、`CommonStats`、可空的 `commitStats`/`seqNoStats`/`retentionLeaseStats`/`pollingIngestStats` | 后四项在分片已关闭时为 `null`，`AlreadyClosedException` 被捕获后不再填。 |
| `IndexStats` | 索引名、uuid、`ShardStats[]`，并提供 `getIndexShards`、`getTotal`、`getPrimaries` | 三个聚合结果都惰性缓存；`getTotal` 与 `getPrimaries` 每次第一次调用时构造新的 `CommonStats` 并逐片 `add`。 |

`IndexStats` 一侧的「统计对象」由 `CommonStats` 承担：它每个分组一个可空字段，`docs`、`store`、`indexing`、`get`、`search`、`merge`、`refresh`、`flush`、`queryCache`、`fieldData`、`completion`、`segments`、`translog`、`requestCache`、`recovery` 各自独立存在或缺失。位图选中的分组被填，未被选中的保持空；因此「结果里有这个键」与「这次请求要了这个分组」并非同一件事——空值同样会在结构里出现，只是在序列化成 JSON 时取决于各分组的 `toXContent`。

`CommonStatsFlags` 的 `clone()` 只深拷贝 `flags`，其余字段（字符串数组、布尔、缓存枚举集、层级数组）与原件共享引用。这种浅拷贝对只读使用的请求对象足够安全，但若调用方在克隆后修改 `includeCaches` 或 `levels`，原件也会看到变化。`all()` 与 `clear()` 都会把 `levels` 重置为空数组，但它们对 `includeCaches` 的处理不同：`all` 置为全部类型，`clear` 置为空集。

`ShardStats` 是分片级的容器：除 `CommonStats` 外还带路由、数据路径、状态路径与「是否自定义数据路径」三项字符串/布尔。这三项与位图无关，任何一次分片统计都会带上；即使只要 `docs`，返回里仍能看到该分片的数据目录，这对定位磁盘压力有用，也意味着无法通过标志位裁剪路径信息。

`ShardStats` 的构造只能经由 `Builder` 进入，路由与路径都是必填，四项附加统计是可选；`Builder` 内部把 `shardPath` 的根数据路径与根状态路径分别取字符串存入，因此构造完成后只保留路径文本，不再持有 `ShardPath` 对象。这一取舍让统计结果易于序列化，也让「写侧与读侧版本不同」时路径字段的兼容只需要字符串协议，不必同步 `ShardPath` 的演化。

`IndexStats` 的三个聚合结果都是 `CommonStats` 实例而非原始数字。`getTotal` 新建一个 `CommonStats` 并把每个 `ShardStats` 的 `CommonStats` 依次 `add` 进去；`getPrimaries` 只对 `shardRouting.primary()` 为真的分片做同样的事；`getIndexShards` 返回按 shard id 分桶的 `IndexShardStats`，桶里是同一逻辑分片的主与副本。同一份响应因此能同时回答「全部副本合计」「主副本合计」与「某逻辑分片内主副本各是多少」三个问题，且都从同一批 `ShardStats` 派生。

## 怎么实现的

### 分片统计在异常处更保守

`shardOperation` 先取 `IndexService` 与 `IndexShard`，若路由为空则抛 `ShardNotFoundException`——注释写明「还没有路由表时候，统计层面视作该分片尚未就绪」。随后构造 `CommonStats` 并一次性读取四项附加统计；四项读取共用一个 `try`，一旦抛出 `AlreadyClosedException`，四项全部置 `null` 而不是保留已读到的部分。源码注释是「分片已关闭，没有统计也正常」。这使一些「部分成功」的中间态在结构上不可能出现：要么四项都在，要么四项都空。

`CommonStats` 的构造接收 `request.flags()`，因此位图在这里生效：未被选中的分组不会填充数值。逐个 `Flag` 的 `switch` 把每个分组映射到分片上的一个取值方法，`Segments` 还额外传 `includeSegmentFileSizes` 与 `includeUnloadedSegments` 两个开关，`Search` 传 `groups()`，`FieldData` 与 `Completion` 各传对应的字段名数组；`default` 分支抛 `IllegalStateException`，所以位图里出现未知位置时不会静默忽略。每个取值都在自己的 `try` 内捕获 `AlreadyClosedException`——与 `shardOperation` 中四项附加统计共用一个 `catch` 不同，这里**逐组**失败只让该组留空，其余组照常填写。

### 求和按分组各自处理空值

`CommonStats.add(stats)` 对每个分组重复同一套两分支：若自己的字段为空而对方的非空，就新建该组对象并 `add` 对方；若自己已有值，直接把自己的对象 `add` 进去。这意味着「空 + 空」仍然是空，「空 + 有值」变成有值的一组的数值，「有值 + 空」会在有值那侧调用 `add(null)`——它是否安全取决于各分组自己的实现，类本身没有统一判空。聚合的正确性因此部分依赖各分组 `add` 的实现，而不是完全由这一层保证。

### 聚合发生在索引层，且每次都是新对象

`IndexStats.getIndexShards` 在首次调用时把 `shards` 按 `shardRouting.id()` 分桶，每桶重建一个 `IndexShardStats`；桶的第一项用于取 `shardId`。`getTotal` 与 `getPrimaries` 各自新建 `CommonStats` 再逐片 `add`，不修改任何 `ShardStats`。因此同一响应里的总计与单分片值可以相互校验：总计应当等于各分片值之和，主副本小计应当只等于主分片之和。

<figure class="wiki-viz" data-viz="opensearch-f35-stats-aggregate" data-kind="flow-chart" data-title="按分片取值、捕获已关闭、再按索引逐片相加得到总计与主副本小计"></figure>

## 一次操作里数据怎么变

设某索引有两个主分片，各一个副本，请求只选了 `docs` 与 `store` 两组的标志位。四个分片都会被 `shardOperation` 访问：读路由、构造 `CommonStats`（只填这两组）、读四项附加统计。若第二个副本恰好刚关闭，`AlreadyClosedException` 让那一个分片的四项统计为空，`CommonStats` 仍带着路由信息返回。响应里的 `successfulShards` 与分片路由数量由上层汇总，和这里的 `null` 字段是两回事。

索引层 `getTotal` 把四份 `CommonStats` 相加：已关闭分片的数值项若为零则不影响和，但「哪一片缺失附加统计」在总计里看不出来。`getPrimaries` 只加两个主分片的 `CommonStats`，所以它的值可能明显小于总计——这是设计如此，不是丢数据。

若改成全部标志位，位图变成 `EnumSet.allOf`，`CommonStats` 会填满所有分组；但附加统计的四项仍与关闭状态无关地全有或全无。标志位无法表达「只要附加统计的一部分」：`commitStats`、`seqNoStats`、`retentionLeaseStats`、`pollingIngestStats` 是分片统计固定携带的字段，`pollingIngestStats` 还受版本门槛约束。

请求层并不因选项多寡而多访问或跳过某个分片：`shardOperation` 对每个路由到的分片都执行一次，先取路由再构造统计。因此把 `docs` 换成全部十六组，网络往返与分片调用次数都不变，差别只在每个分片上调用多少取值方法与序列化多少字段。真正会减少分片数量的，是请求里的索引与分片范围，与标志位无关。

还有一处容易忽略的差异：`CommonStats` 构造里每个分组的取值都在自己的 `try` 内，因此「某组因分片关闭而失败」只让那一组为空，别的组照样有值；而 `shardOperation` 里四项附加统计共用一个 `catch`，一项失败则四项全空。同一次响应里因此可能看到「部分分组有值、附加统计全空」的组合，这是两层异常处理粒度不同造成的，不是数据不一致。

再把请求发到旧版本节点：写侧会省略 `includeCaches`、`levels` 与 `includeIndicesStatsByLevel`；读侧在同一组版本判断下不会尝试读取它们。位图本身始终以 `long` 传输，不受版本影响。因此「跨版本传输的两个标志对象不相等」可能只是因为附件字段被裁掉，而不是分组位不同。

## 关键取舍

- **一个长整数替代逐字段布尔。** 新增分组只需在枚举里加常量与位号，序列化格式不变；代价是位号成为协议的一部分，删除或重排枚举会让旧客户端解析错位（源码保留 14 号空位正是这种顾虑的痕迹）。
- **分片统计的附加四项要么全有要么全空。** 共享一个 `catch` 让返回结构没有「读了一半」的状态，便于聚合；代价是其中一项读取失败会连带丢掉其余三项，即使它们本来能读到。
- **聚合惰性计算且不写回分片对象。** `getTotal`、`getPrimaries`、`getIndexShards` 各自缓存，第一次调用才相加；多次调用返回同一份缓存。好处是同一响应内数值稳定，代价是若 `ShardStats` 数组在构造后被替换，缓存不会更新（类中字段为 `final`，实际不发生）。

## 边界与常见误解

- **标志位只决定分组，不决定分片是否被访问。** `shardOperation` 对每个被路由到的分片都会执行，网络与调用开销与标志多少无关；选少几组只让 `CommonStats` 少填字段，不会减少请求的分片数量。
- **`getTotal` 不等于「主副本小计的两倍」。** 副本分布、关闭分片与不同数量的分片都会让两者关系不成立；要判断副本一致性，应看每片的 `seqNoStats` 与 `commitStats`，而不是靠总计反推。
- **`ALL` 与 `NONE` 不是「全开」与「全关」的严格反义。** `NONE` 只是 `EnumSet.noneOf` 加各字段清零，`ALL` 还额外把 `includeCaches` 设为全部类型；两者与「用 `clear()`/`all()` 生成的新实例」在共享引用上也可能不同（`ALL`、`NONE` 是静态常量实例，被改动会影响所有使用者）。
- **标志位选的是分组，不是分片方法。** 每个分组对应 `indexShard` 上的一个取值方法，选中即调用；`QueryCache` 走的是 `IndicesQueryCache.getStats`，不是分片自身，因此它的数值口径与同索引其它分片统计不同层。把两者当成同一来源会误判缓存命中率的分母。
- **`CommonStats.add` 不统一判空。** 「有值 + 空」会直接向已存在的分组对象 `add(null)`，安全性由各分组自己的实现决定；因此聚合结果能否与手工相加一致，取决于每个分组类型对空参的容忍度，而不是本类保证。读这段代码时不要假设所有分组都做了空值检查。

## 源码落点

- [标志位与位图序列化](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/indices/stats/CommonStatsFlags.java#L54-L134)：默认全选、`long` 打包与按版本裁剪的附件字段。
- [分组枚举与位号](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/indices/stats/CommonStatsFlags.java#L312-L354)：十六个 REST 名、14 号空位与位置号。
- [分片统计的构造与关闭兜底](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/indices/stats/TransportIndicesStatsAction.java#L132-L167)：路由缺失抛异常、四项附加统计共用 `catch`。
- [索引层的三种聚合](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/indices/stats/IndexStats.java#L77-L133)：按 shard id 分桶、总计与主副本小计的惰性求和。

## 参考

- [OpenSearch 统计标志实现](https://github.com/opensearch-project/OpenSearch/blob/main/server/src/main/java/org/opensearch/action/admin/indices/stats/CommonStatsFlags.java)：本页依据的源码位置；未在本机构建 OpenSearch、未运行相关测试。
- [OpenSearch 索引统计 API](https://opensearch.org/docs/latest/api-reference/index-apis/stats/)：REST 参数与返回结构的外部说明；本页只用本地源码核对，不引用未验证的性能数字。

## 与主核 / AI 的关系

把索引统计作为检索质量或容量判断的输入时，要先确认它来自哪一层口径：单分片、整索引总计，还是只看主副本。`successfulShards` 与「字段为空」是两类不同信号，前者是请求结果，后者是结构允许的空值。模型上下文若依赖「索引里有多少文档」这类数字，应知道总计是逐片相加的结果，会随分片关闭与副本变化而变，且不受标志位影响的部分（如附加统计）仍可能缺失。
