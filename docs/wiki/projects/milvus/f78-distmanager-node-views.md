---
project: milvus
feature: distmanager-node-views
title: DistManager：节点视图、渠道与段分布
page_type: feature
schema_version: 2
refs:
  - path: internal/querycoordv2/meta/dist_manager.go
    symbols: [DistributionManager, NewDistributionManager, GetDistributionJSON]
  - path: internal/querycoordv2/meta/segment_dist_manager.go
    symbols: [SegmentDistManager, nodeSegments, composeNodeSegments, Segment, WithNodeID, Update, Patch, GetByFilter, GetSegmentDist]
  - path: internal/querycoordv2/meta/channel_dist_manager.go
    symbols: [ChannelDistManager, nodeChannels, DmChannel, LeaderView, IsServiceable, GetShardLeader, Patch, GetChannelDist, GetLeaderView]
  - path: internal/querycoordv2/meta/target_manager.go
    symbols: [GetSealedSegmentIDsByCollection, GetDmChannelsByCollection, GetDroppedSegmentsByChannel]
  - path: internal/querycoordv2/meta/target.go
    symbols: [GetAllSegments, GetChannelSegmentIDs, ContainSegment]
  - path: internal/querycoordv2/server.go
    symbols: [GetLeakedResourcesByCollection, GetLeakedResourcesByCollectionPerRG]
  - path: internal/querycoordv2/handlers.go
    symbols: [getCollectionSegmentInfo]
  - path: internal/querynodev2/services.go
    symbols: [GetDataDistribution]
---

# DistManager：节点视图、渠道与段分布

## 先讲个场景

三台查询节点共同服务同一个集合：甲只加载了两段，乙有这四段，丙有另外两段。用户看到的集合只有一份名字，在协调者这里却有三种观察角度：用户到底要求哪些段、哪几个服务节点持有这些段、每个渠道现在能否服务。有人把节点报告和全局目标混成一个集合，就会把乙的节点私有列表误认为集群必须加载的全部段。

真正适合本页的问题是：报告从哪里来，狭窄的查询怎样避免扫描整个节点；为什么一个节点仍能出现在相邻节点的查询结果里。如果下游只取节点视图，可能把某个副本已经加载误报成所有副本就绪；若又把它与集合目标混用，就可能重复下发或过早释放。运维排查时，先确认是哪一个节点在报告、查询范围选了哪一组节点、以及当前比较的是加载身份还是完整数据。这比对总数比某个复数数字重读更有用的原因。

下面的差集图是规划者会如何使用这些视图，不是 `DistributionManager` 直接返回的一对魔法数组。图中节点 3 的缺口为什么存在，要在目标中有要求、该节点却没报告这一事实里找；不能从别的节点上看到同一个段就认定它已经补齐。

<figure class="wiki-viz" data-viz="milvus-distmanager-node-views-diff" data-kind="collection-state" data-title="期望与实际：以目标集合辅助划分加载差量"></figure>

## 一句话职责

查询协调侧的 `DistributionManager` 组合 `SegmentDistManager` 和 `ChannelDistManager`，分别以节点为主键组织已报告的段、渠道和领导者视图；它提供过滤、增量更新、枚举与观测投影。它不拥有按副本加载的最终义务，不负责将所有段搬成相同，也不自动把每次目标变化换算成任务。

## 机制是什么

### 两份分布索引，一张可观测性投影

`DistributionManager` 只有两个负责人：`SegmentDistManager` 记录段观察，`ChannelDistManager` 记录渠道观察并保存 `LeaderView`。`GetDistributionJSON` 把段的分布、渠道的分布、领导者视图装成 `metricsinfo.QueryCoordDist`。当没有相关条目时，它仍会按 JSON 编组空切片的语义输出结构；源码注释所说的“空字符串”不是实际返回约定。真正的空字符串出口是 JSON 编组错误，此时还会记录警告，因此不能用字符串长度断定集群没有段。

### 节点是写入批次的外层键

段与渠道的 `map[int64]nodeSegments`、`map[int64]nodeChannels` 都以节点编号为外层键。同节点 retains 一份内层数组，再根据集合、渠道、段 ID 或渠道名生成桶。这个组织让按节点条件、按集合条件或按段定位只走相关桶；没有很强的索引条件时还要走合并的过滤谓词。

节点是观察源也是更新单位，不表示一个集合独占它。同节点可以持有多个集合、多个副本的观察项；一个副本中的服务节点有自己的段和渠道视图。因此从全局按集合查可以找到多份观察，而按节点回查只返回那一台的事实。测试数据里的手写拓扑属于装置，生产里这些条目由真实的更新或增量补丁进入。读代码与读测试时不要把多条 `Update` 中间状态当成真实网络时序。

### 目标、负载均衡和目标管理器是另一层

`TargetManager` 返回的集合需求是目标，分布管理器返回已有的观察。Core 可以直接对消费者的差集建模，但不能声称分布管理器有专门维护“期望目标减实际”的持久字段。在源码中，`CollectionTarget` 保存段 ID 映射，取其完整数据时会经共享缓存解析；`GetSealedSegmentIDsByCollection` 保留的是目标身份。一个段当前取不到完整数据不等于应从身份集合里撤出。

当前查询协调已经有 `QueryView` 工作视图、反馈和平衡器。`Server.GetQueryNodeDistribution` 的注释明确指出查询节点不再托管渠道委派者，并从 `qviewsRuntime.shardViewRegistry` 获取已确认的段资源，而不是再次用已退役的旧分布心跳推导全量真相。本页各部分对照的是 `meta` 中仍在可命名的管理结构、部分消费者与测试；不能把这些旧结构的查询当成最新的全 QueryView 决策算法。

### “谁应对这个段负责”与“它在哪被报告”不同

`GetLeakedResourcesByCollection` 用的是集合的全部内部 API 副本节点，而不是单一指定副本的名单：节点报告了该段，但不在这些有效节点中，才计入泄漏。不能把另一个仍合格的副本持有副本统计成泄漏。按资源组归因的版本先查普通节点的资源管理映射，再回退到调用者提供的流式节点快照，仍找不到的观察记为空组；它只归因，不负责搬段。

`getCollectionSegmentInfo` 也利用两份信息：先从实际观察取集合的段，再保留名册里确实在当前目标的 ID，只有这些段参与输出元数据归并。在压缩替换进行时，新段正加载而旧目标仍生效，这份接口不把新旧段同时报给 SDK。它展示过渡阶段如何筛观察，不等于把观察表本身删除。

## 数据结构长什么样

### 段快照多了加载身份，而不仅仅是目标 ID

`Segment` 嵌入 `datapb.SegmentInfo`。后者提供集合、分区、插入渠道与生成状态等名称和属性；外层 `Node` 指向报告持有该资源的节点，`Version` 是加载时间戳，`LastDeltaTimestamp` 也是独立记录。`IndexInfo` 是按索引编号映射的字段索引信息，`JSONStatsField` 是 JSON 统计信息；`ManifestPath` 指向当前已加载清单，可能为空的 `*int32` 数据版本用于区分报告来源不支持的滚动升级节点。因此来自目标卡片的“有哪些段”与来自分布卡片的“这个节点加载的哪一代”粒度不同。

`SegmentDistManager` 的互斥字段保护外层映射并维护一个整表 `version`。节点对应的 `nodeSegments` 同时存 `segments`、`collSegments`、`channelSegments`、`segmentSegments`。集合和渠道可以从多个节点汇聚，单段的键通常只指向本节点里的一条。这些是同一批快照的索引，不是把段数据和文件又复制三份。更新替换该节点的桶；过滤时把索引条件和用户谓词合成一个 `segDistCriterion`。

### 渠道报表与领导者报表不是一条

`DmChannel` 嵌入 `datapb.VchannelInfo`，补充 `Node`、`Version` 与可能为空的 `View`。`View` 的类型是 `LeaderView`：有服务节点 `ID`、`CollectionID`、`Channel`、`Version` 和 `Status`，以及 `Segments`、`GrowingSegments`、`TargetVersion`、`NumOfGrowingRows`、`PartitionStatsVersions`。已封存段是段号到 `SegmentDist` 的映射，增长段则以段号到 `Segment` 的映射描述，二者与自身节点持有记录不能混为一谈。

`IsServiceable` 先判 `View != nil`，再读 `Status.GetServiceable()`。一个有渠道名、也已有加载版本的记录未必可服务。`nodeChannels` 保存 `channels`、`collChannels` 和按唯一渠道名建立的 `nameChannel`。`ChannelDistManager` 的整表版本和段管理器分别计数；一次只发渠道补丁不会顺便改变段版本。外层读视图加锁，调用者拿到的是当时的条目集合，不是握有整个后续变更周期的快照。

### 分布表是状态索引，不是持久副本账本

这两个管理器保存的是内存报告与索引，段快照并不独立于节点身份：同一个集合的段在两个节点的表里会产生两条观察，其中共同段号只表示它们都报告了这一段，不能据此退化成单副本。删除节点桶也只是删这个键下的索引，不会把 `datapb.SegmentInfo` 的存储文件或任何副本的内存一起回收。端点和内存资源的定义仍由节点与协调元数据负责。更新一条记录时把 `Node` 设置为它所属的更新参数；不要再把这个坐标当成可直接写进外部对象的事实。`GetByFilter` 返回的是匹配条目的集合；`GetSegmentDist`、`GetChannelDist` 和 `GetLeaderView` 又转成轻量观测结构供 JSON 输出，观测结构与管理器自身的数据结构不可互换。

## 怎么实现的

### 合成节点桶：先存列表，再从同一批次倒排

`composeNodeSegments` 以整节点列表为源，用 `GroupBy` 分别按集合、渠道、段号制表。段版本信息就在同一批快照里，`Update` 对所有条目统一赋 `Node` 后整体构建桶。它用写锁覆盖改写和索引建立，不会把看见新列表却检索到旧索引的中间状态暴露出来。一次更新会使管理器版本递增。

渠道方向相同，但 `composeNodeChannels` 用的是按渠道名建键，且 `IsServiceable` 还要针对原条目和旧条目比较。`Update` 发现本来不可服务或还不存在的渠道在新报告里变成可服务，才将它放在返回的 `newServiceableChannels` 里。原记录已经有同名服务渠道，新批次中仍可服务，不能算一次新鲜晋升。这个返回列表是观察状态变化的通知，不是对每个已就绪管理者无限重放。

正常批大小可能不同。整体替换适合完整报告或专用测试场景；如果只来一条补丁，应保留没有变化的条目，不能在没有查旧状态的情况下用一条新段覆盖整节点。空报告和查询不到是两回事：`Update` 的长度判别处理“该节点报告空”并删除桶，而 `GetByFilter` 在桶找不到时只自然返回空；把缺失误视作空更新会抹掉节点库存。

### 补丁把删除、替换与保留分开

`SegmentDistManager.Patch` 对“upserts 与 removedIDs 均为空”的调用直接返回，不改版本。非空时，先建立删除 ID 集合、把 upsert 按段号放表并写入节点坐标，再遍历旧节点列表：命中删除的跳过，命中更新的也先跳过，其余保留；最终把已全表去重的 upsert 接进去。如果删与被更新的同一 ID 同时出现，旧项先被删集合排掉，之后 upsert 仍会被追加，两个列表不是简单的“删除优先执行”。调用者别把同一个 ID 同时放到破碎的增量意图里。

结果列表若为空就清掉节点外层条目，否则重建四种索引、递增版本。`Patch` 不是把两个输入列表名称变成有顺序的命令段，而是构造一份新集合再发布。新条目会被标上参数里的 `nodeID`。该实现跟随协调者对先增量报告的采用习惯，不代表节点未报告的每个段天然释放。

渠道的 `Patch` 一样无变化不计版本；对更新列表按名称建 `updatesByName`，删除名单不用判服务性，遇到未更新的旧值继续保留，替换命中 `Node` 后记一次由不可服务到可服务的晋升。新加入且服务就绪的也在返回里。循环会从 `updatesByName` 移除已消费的同名项，之后把剩余的新渠道补进去；空结果删除节点桶。`removedChannels` 可表达整个已从节点报告消失的渠道，无需为删一名渠道顺手重报整节点。

### 读时先缩候选，再算完整谓词

`GetByFilter` 先将各过滤器写入准则。段谓词能提供 `nodes`、集合、渠道、段号等信息，并提供 `hasSegmentID`；单渠道、单集合、单段号可按优先级命中对应的桶。渠道谓词能提供节点、集合、渠道名，本地 `nodeChannels.Filter` 会先按渠道名、再按集合、再退回全列表。合并的匹配函数要求传入的每个非空过滤条件均成立：先缩小读范围应只减少候选，不能替代所有条件。

存在节点范围时遍历该范围，一般集合名册场景则遍历所有节点桶。节点范围为空且集合等条件仍存在时可以走索引快，只有通过附加条件标志才进一步逐条验证。支持这种优化的 `AddFilter` 要如实填写准则，自定义匹配谓词若无法靠基础索引表达，就需触发兜底过滤。一个节点一个套过滤条件，而不是按所有节点的最佳集合索引任意混用。

`GetByFilter` 读锁保护整个过程，锁结束后返回条目列表；若另一个写入随后替换条目或复用内部值， руков型快照语义要按调用者处理对象的时机理解。尤其是把 `Update` 交给管理器后继续原地修改原对象，单靠表级互斥不会为调用者提供篡改隔离。`GetSegmentDist` 的用途更直：它为每节点每条段生成观测结构，集合号大于零时过滤，读者若只消费导出结果不要尝试按它确实存在来理解内部的其他桶。

### 既有台账中同样有“以节点分组”的调用

协调服务按集合取得报告的段与渠道，再把它们和内部有效副本节点做集合运算。泄漏指标中的 `leakedSegments` 和 `leakedChannels` 有各自来源，不能相加减为一个通用失效单位。节点若仍属于另一个内部副本，即便不在某一指定副本的列表中也不应判烂账。按资源组的泄漏视图还需要流式节点归属；它会计算报告上的持有者而不是猜测段数据自身写了什么组。

查询可见段名册的读取则是另一种筛选：分叉并不取决于所在节点是不是活，而看段是否在已公布的当前目标的身份集合。这是观测消费者加的保护带。节点的报告和目标的报告可能短暂对不同步，好的消费者只承诺自身输出不混入不该出现的过渡身份，而不是反过来强迫两表原子更新。

### 合并渠道时首先看“能否服务”

`GetShardLeader` 遍历节点桶，只保留集合对应、指定渠道名匹配且在给定副本成员里的渠道。首个候选后，其他候选若可服务而旧候选不可，就算没有更高版本也替换；两者服务性一样时才比较 `Version`。因此恢复可用比版本更大优先，但“某个服务者”也不意味着所有副本都就绪。查找需要查询副本的资格过滤，不能从全集群得到更高版本的另一个副本渠道后直接拿去当本副本的答案。

渠道管理器更新前的旧项和更新的新项可能有不同 `View`。晋升返回仅在首次变为可服务的记录加入。`GetLeaderView` 枚举的是渠道挂着的视图，返回映射转换后的目标版本、增长行数以及封存/增长身份；对于还没渠道的视角不能只用它证明有服务。`IsServiceable` 的 nil 保护则避免没有状态时意外调用可服务对象。

### 更新时序：报告可能小，读表要完整

控制消息或报告可能携带只变化的段和渠道，补丁只把声明变动的部分写到管理器。`GetDataDistribution` 中，源码定义有是否修改、能否构造增量和全量报告的路径。它可以返回 `Segments`、`Channels`、`RemovedSegmentIds` 与 `RemovedChannelNames`，并标 `IsDelta`；没有变动有轻量回执。这解释了为什么调 `Update` 的空节点测试和“节点两节点之间零变化”的协议分支不是一回事。空数组不一定配被解读为请求遗忘全部已有对象，必须区分协议和 API。

管理表也不必等到全体节点在同一瞬汇报才可读；各自的版本和观察项代表不同时间。某个落到空列表的节点已从*当前观察表*撤出，并不证明它的主机已停止，负载均衡、失败恢复和别的副本仍可从资源管理器及各层意图继续判断。这份内存差集的存在不使“看到新目标且没有任何资源报告”变成安全释放条件。

### 观测数据应该保留可回溯的边界

`LastDeltaTimestamp` 若未被赋值与合法的零值都可在 Go 中成为零；空指针数据版本区分“未报告”。对象选择增量过渡时要核查来源是否具备字段，而不是把“不知道”转换为“旧类型”。`GetDistributionJSON` 也可能出现编组报错，导出层失败就不宜当成不存在。过滤器的 `AddFilter`、`Match` 是一致的读接口契约，改一篇专题说明时不能只找一个字面条件，就断言内部索引已同样支持。

## 一次操作里数据怎么变

下面是一次数据协调侧出现新段后，如何组织观察的示意。设集合要求两份服务，每份各两个节点；为简化展示，同一段可在不同副本上被报告，不能给它们合并成一个物理节点名。先取当前目标的身份集合与副本资格。规划者发现某副本少了应加载的段，但另一副本已持有，它不会因为这个全局存在就判缺失副本已满足；在每份服务的范围内，目标持有者与所需节点才是差额计算的范围。

1. 协调目标报告更新了这段，本页的管理器不会凭空靠 Target 更新把某个节点 `Node` 字段追加进去。新的目标版本只是取得要求；节点还没有报告之前，分布中的实际集合仍像之前一样。
2. 节点完成相应加载并经报告通道把含新段的信息送到协调侧。管理器在这一节点桶中构建新段引用，更新总版本。若节点原先有两段而本次替换后应有三段，新桶含三段，不是把三个更新请求拼成三段总量；按段命名后是幂等替换。
3. 若后来只报告段部分的 upsert 或 removed，`Patch` 保留旧列表未触及项并重新倒排，`GetByFilter` 在相关集合桶中能看到新集合。目标与分布此刻已经对齐的段可留原位，为差额产生的加载建议要经过实际执行及就绪判断才算完成。
4. 节点报告空集合后，`Update` 删除节点段视图，把总版本加一；其他节点桶保持索引。若实际由于该节点下线，`GetLeakedResourcesByCollection` 可能把非当前任一内部副本中的段归为泄漏，但"被保住的段"是否已由健康代服务要结合副本与真实反馈；删除本地图一次并不改变查询路径上的其他记录。

<figure class="wiki-viz" data-viz="milvus-distmanager-node-views-offline" data-kind="state-diff" data-title="节点报告撤出前后：局部分布的新旧差"></figure>

目标与分布之差可以帮助定位“这部分应由谁加载”，不是全量重新加载触发器。目标新增一段、协调索引先更新时，图里新出现的是待加载身份，不是该节点的磁盘或内存里的已经存在。加载报告若又丢失数据版本或仍停留旧清单，观察虽出现节点条目，仍需按报告语义解释。副本之间的同一段和同节点的不同段属于两种不同投影，不能把相同 ID 在一个层上去重后强行塞进另一层。

## 关键取舍

**节点优先索引换来了低成本的局部读。** 按节点更新能简单构建集合、渠道、段号多套桶，适合定位某节点、某集合或某段。代价是维护多个索引、锁下重新倒排，并要保证组合过滤仍正确。节点数不多、条件复杂时，某些遍历和条件验证仍不可避免。

**先截候选再验证，比只按一个字符串筛选更正确。** 查段按段号得到较窄桶，但决定是否加载还可能需要集合并集、副本或节点的关系；先命中的不是默认全通过。把窄入口交给后续匹配函数保留了原集合语义，过滤器必须 vs 参与全部条件的保证。

**浅报告便于保持有效，但不等于差量操作是命令。** `Patch` 的更新、删除、保留分类减少广播量。它也要求秩正处理上删除影响与 upsert 的交互，保留不属于本次变更的桶内容。外乱的增量报告不能安全视为一次新加载请求，仍需本机状态以及上游协调协议做依据。

**一个服务者已经可用，并不等于所有副本就绪。** `GetShardLeader` 的优先次序可以令版本更低的刚重新可服务记录压过版本更高但尚未可服务的记录。相同版本下也可能返回先遇到的候选，不能解码成全局唯一高版本查询结果。只能用于有这个副本约束的读取，对每个副本都测可服务性。

**旧表和当前 QueryView 不能混着做结论。** 目标管理器、元分布和 API 的部分消费者仍能解释报告与泄漏，单读 `GetQueryCoord` 的观测代码也不代表新工作已经由它执行。读者在排查最新协调流程时应找到数据来自哪条视图报送链，才能判断版本、副本和加载就绪的证据是否同等新。

## 边界与常见误解

**“DistManager 是一张全局 target minus actual 的实时表。”** 源码证明的是两个分布索引与目标管理器提供分别的信息；计划会用目标身份排查缺失与多余、先列候选再沿标尺计算。索引真实值和规划输入有独立的生命周期，本页因此用集合辅助表示差额，不当作实际结构字段。

**“按节点查到的段就是只有该节点有。”** 那只是一台节点的报告；全集合查询才有更多节点报告可供比较。节点桶里的 `Node` 是它归属的观察坐标，和一个段 ID 可出现在多少节点上属于不同维度。

**“所有报告都是完整的最新快照。”** 既存在完整更新，也存在补丁，以及报告中的增量返回字段。对象条目的新旧取决于谁更新了它；如果观察到版本变化，也要知道该版本是管理器序号还是加载或视图自己的版本，不能用一个数值比较所有对象。

**“渠道可服务就代表整个集合搜索已经可服务。”** 渠道上有视图状态只是条件之一，集合还要覆盖目标、写入可追平、加载与副本就绪等条件。管理器的观测函数不提供无限语义保证。

**“报告空列表表示所有东西都该删了。”** 按测试空列表可撤某节点桶；报告是否完整、调用方听到的是段还是渠道、以及节点去向都必须分开。红旗记录是指标与读取结果，不会替你取消其他节点或副本加载。

<figure class="wiki-viz" data-viz="milvus-distmanager-node-views-projection" data-kind="graph-relate" data-title="集合视图如何从两个按节点排列的分布投影而来"></figure>

## 源码落点

| 文件 | 符号 | 用途 |
|---|---|---|
| `internal/querycoordv2/meta/dist_manager.go` | `DistributionManager`、`GetDistributionJSON` | 汇合两种分布与 leader 视图 |
| `internal/querycoordv2/meta/segment_dist_manager.go` | `nodeSegments`、`Update`、`Patch`、`GetByFilter` | 段快照索引、全量与增量加载 |
| `internal/querycoordv2/meta/channel_dist_manager.go` | `DmChannel`、`LeaderView`、`GetShardLeader` | 渠道可服务性、装载视图和查找次序 |
| `internal/querycoordv2/meta/target_manager.go` | `GetSealedSegmentIDsByCollection`、`GetDmChannelsByCollection` | 目标身份集合与规划输入 |
| `internal/querycoordv2/handlers.go` | `getCollectionSegmentInfo` | 以当前目标过滤中间的段报告 |
| `internal/querycoordv2/server.go` | `GetLeakedResourcesByCollectionPerRG` | 基于有效副本与节点分组的泄漏归因 |
| `internal/querycoordv2/meta/segment_dist_manager_test.go` | `TestNodeOffline`、`TestPatch` | 空列表与补丁行为的测试证据 |
| `internal/querynodev2/services.go` | `GetDataDistribution` | 报告源端的增量、全量与空回执分支 |

## 参考

- [Milvus 源码：段分布管理器](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/segment_dist_manager.go)
- [Milvus 源码：渠道分布管理器](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/channel_dist_manager.go)
- [Milvus 源码：目标管理器](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/target_manager.go)
- [Milvus 源码：分布报告入口](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/services.go)

## 与主核 / AI 的关系

- **把报告索引和需求供给分开。** 主核若为缓存、倒排索引或副本登记持有者，应分别保存期望身份、观察到的位置与已准备代次。一个字面相同的 ID 不能证明内存里的副本来自正确清单。
- **用增量而不是全表替换更新库存。** 索引更新、保留原桶与无变化不涨版本的原则也适用于嵌入式检索缓存。同时需要明确如何清理已经不再有效的条目，以及无法比较的版本字段怎么处理。
- **观测能让 agent 找到下一步，不替它越过提交边界。** 把段学院、报告来源和新旧视图连起来，有助于解释为何等待加载、为何寻找替代服务者。只有观察与确认反馈支持的动作才可提交，线上资源组与副本资格仍然是硬约束。
