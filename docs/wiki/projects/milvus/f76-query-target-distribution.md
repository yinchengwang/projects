---
project: milvus
feature: query-target-distribution
title: QueryCoord：目标段与副本分布
page_type: feature
schema_version: 2
refs:
  - path: internal/querycoordv2/meta/target.go
    symbols: [CollectionTarget, NewCollectionTarget, FromPbCollectionTarget, resolveSegments]
  - path: internal/querycoordv2/meta/target_manager.go
    symbols: [TargetManager, NewTargetManager, UpdateCollectionCurrentTarget, UpdateCollectionNextTarget, GetSealedSegmentIDsByCollection, GetDmChannelsByCollection]
  - path: internal/querycoordv2/meta/replica.go
    symbols: [Replica]
  - path: internal/querycoordv2/meta/replica_manager.go
    symbols: [ReplicaManager, Get, GetByCollection, GetByNode]
  - path: internal/querycoordv2/meta/segment_dist_manager.go
    symbols: [Segment, SegmentDistManager, Update, GetByFilter]
  - path: internal/querycoordv2/utils/util.go
    symbols: [CheckCollectionsQueryable, checkCollectionQueryable, CheckDelegatorDataReady]
  - path: internal/querynodev2/services.go
    symbols: [LoadSegments]
  - path: internal/querynodev2/delegator/delegator_data.go
    symbols: [LoadSegments]
  - path: internal/views/coord/loadmgr/load_info_store.go
    symbols: [LoadConfigStore, GetLoadInfo]
  - path: internal/views/coord/balancer/balancer.go
    symbols: [DefaultBalancer, Reconcile, apply]
  - path: internal/views/qviews/view.go
    symbols: [QueryViewAtWorkNode]
---

# QueryCoord：目标段与副本分布

## 先讲个场景

写入方刚封存了一批段，数据已经在对象存储中；但查询节点还不能把它们全当作内存里已有。一个集合若有多个副本，每个副本中的每台节点又各自持有不同的段。假设集合的目标新增一段，节点甲已经有了，节点乙还没有，另一些段刚被删除、仍占着部分节点的内存。若只看一个“目标版本号已经增长”的事实，就无法说明差集算在哪里、为什么新数据可能迟到，也分不清节点加载慢和节点本来就不该加载。

还要注意，本页讲的是协调用的“目标”和“分布”，不是把查询计划整包放在一个全局数组里。源码同时保留传统集合目标及副本分布相关结构，以及正在使用的查询视图与决策路径。读到触发函数与界面看到的目标，应分别落在真实的模块边界，不能把历史观察器名字当成当前所有协调状态的唯一入口。

## 一句话职责

`TargetManager` 在集合级把观察到的段集合做成可查的目标，尤其区分 `current` 与 `next`；`ReplicaManager` 说明哪些副本和节点服务集合，节点分布记录“已经加载了什么”，而执行者负责把差集变成真实的加载或释放。平衡器还会把目标与现状转换为分片视图，而不只是更新一个数字。

<figure class="wiki-viz" data-viz="milvus-query-target-distribution-diff" data-kind="collection-state" data-title="目标集合、当前集合及差集"></figure>

## 机制是什么

### 集合目标是身份集合，不是数据副本

`CollectionTarget` 在一个不可变对象的生命周期里固定三组身份映射：全部段、按渠道分组的段、按分区分组的段；另有渠道信息与分区集合。`NewCollectionTarget` 从 `SegmentInfo` 构造这些集合，时间为基准构造版本。对象将段完整 proto 留在共享元缓存中，按需解析详情，而目标自身保留的是身份和分组。这样形成目标时可以迅速比较身份，却不能因此把目标当作一段总是最新的内容快照；段内部的 manifest 或数据版本可以在目标保持时变化。

保存过的目标也是可恢复的输入。`FromPbCollectionTarget` 从持久结构读回身份和分组并保留先前版本，元缓存不可提供某段信息时会记录缺少段信息。这种状态说明它无法提供足够的当前详情，并不意味着把整个集合凭空转换成空集合。缓存里完整段的字段与旧目标记录的有限字段用途不同，计算成本或搬运前必须能识别所需详情是否齐全。

### TargetManager 的 current 与 next 是不同的责任

`TargetManager` 分别持有 `current` 和 `next`。源码注释将读取操作对应当前目标，把新增段和渠道的更新放到 next，而删除需在两边保持一致。`UpdateCollectionNextTarget` 从 `GetRecoveryInfoV2` 取渠道与段信息并重建目标，`UpdateCollectionCurrentTarget` 才替换当前目标并移除 next 中的对应集合。因此一次观察发现段发生变化，不等于读者已经访问到变化。在两种目标之间是否有合法的切换窗口、某个观察者何时推进版本，需要按实际调用路径判断。

这是两套观察分层的典型做法。`next` 先成为可核对的候选，`current` 保留已经对读者可见的要求；增长段与已封存段的处理也会进入渠道信息。某段从目标消失可能由删除、重建或输入不再适合目标导致，本页不从缺少段 ID 就推断文件已经被协调者清理。

### 副本不是复制同一个可变指针

`ReplicaManager` 能从集合、节点和资源组取得 `Replica`，节点集合带有可用、只读和不同角色属性的区分。`Replica` 还记录了加载优先级、资源组就绪等协调条件。集合有多个副本，通常各自有节点，各自需要达成目标；其中某个节点正在加载，并不会自动让另一个节点也有一份。讨论不均衡时也要注意角色：不是所有节点都能放置所有段，不能让只可看渠道或增长数据的角色承担普通数据段的均衡负担。

集合的目标是“一份服务需要哪些数据”的描述，副本是“谁提供这份服务”的资格与组织，分布是“目前谁实际持有哪一段”的事实。三者彼此有关，但版本和所有权属性不同。`Segment` 视为分布在某节点的记录：包含段元数据、Node、加载版本，也包含已加载索引信息。它没有把“一个段在内存里有多少副本”压成极简短地址，节点及其可靠性影响后续过滤。

### 差集不等于两条立即执行的指令

以目标 T、节点或副本已加载集合 C 为例，T 减 C 是缺少加载的身份；C 减 T 是超出目标的身份。它们解释任务规划方向，却不能直接等同于“立刻加载”和“立刻释放”两条命令。某个段已存在但需要搬到别的节点，还必须考虑来源、目标、是否已有有效资源与连接协议；某段被同版本目标覆盖，并没有保证节点内部字段每个版本都相同。维护搬运条件与查询服务边界，比简单比较 ID 更复杂。

加载可以来自新目标发现，也可以来自故障恢复、负载均衡或人工调整。释放必须满足目标允许不再持有、有效查询者能接管以及任务本身的准入约束，不能仅仅因为节点上有旧 ID 就立即删内存。`TargetManager.CanSegmentBeMoved` 等查询接口是协调者按状态与相关条件判断是否可移动的例子；它不是任意图算法上“任意边都可走”的证明。

### 一段多副本的观测要靠各节点独立完成

副本和节点上的当前状态通常经由周期观察、反馈或加载报告重新对齐。记录中的加载版本、校验点与已加载字段索引帮助识别正在使用的状态，也帮助判断反馈是不是来自某个已知阶段。对于某一段，A 节点可能有合适资源，但还没有完成最后更新；B 节点已在查询路径上服务。协调者不能把集合目标版本同节点实际状态混为同一个值，否则会把全局目标切换误判成每个副本同时交付。

对查询路径而言，光有段已经加载也不一定足够：委派者需要正确处理删除记录、渠道与该段的可见范围，否则节点能读到原始数据，搜出来的集合仍可能不完整。因而可查询性检查还会核对 channel、leader、数据分布与目标有某种对应。本页描述的分布差集属于其中一部分，并不取代所有这些前置条件。

## 数据结构长什么样

### CollectionTarget 的四种映射

`CollectionTarget` 的字段可分为身份索引、服务范围和版本三组。`segmentIDs map[int64]struct{}` 汇总集合段；`channel2SegmentIDs` 与 `partition2SegmentIDs` 保存各分组对应的集合。它们使按渠道或分区查询时不必每次从集合总表重新遍历所有段。`dmChannels` 包含渠道本身的信息，其中有检查点、已封存与未封存等列表；`partitions` 记录目标分区；`version` 记录该目标的生成或恢复版本。缺段信息复用元缓存，还需要保留能否加载完整元数据的可观察状态。

目标不可变针对身份映射，并不意味着集合的整个内容与服务语义永远不可变。一次封存、删除或重写后的新目标会具有新的身份集合，外层的 current/next 更新再决定读者看见哪一组。保留旧版目标是为了说明一致的服务对象和版本，不是留下一个可以随每次统计报告悄然变化的对象。

### next、current 与共享的元缓存

`TargetManager` 持有 `broker`、`meta` 和 `metaView`，并持有目标对象。`broker` 用来取恢复与段元信息，`meta` 解释当前集合与服务需要，`metaView` 按需求和段身份供应近期信息。两层设计实际引出三种对象：已经出版的 `current`；有待推进或观察的 `next`；可以供后续解析但不是目标一部分的共享数据条目。后者内容变更不改变目标的身份集合，这能避免一次元数据读取顺便改写需求。

### Segment 与 Replica 的粒度对照

`Segment` 的 Node 是磁盘上所在查询节点，Version 是加载时的版本，还要记录最后增量的时间和已加载索引信息，允许查询时只访问适合自己的段。它不是集群级一段白色摘要，而是按观察单位存在的条目。`Replica` 则以副本为单位拥有节点集合、资源组、加载风格和状态，多个节点同属一个副本时不会因此共享节点内存；多个副本的名称也不是三份可随意重定向的内存缓冲区。

`DistributionManager` 统一提供分布状态，`SegmentDistManager` 可保存、寻找和清理某节点或某些过滤条件下的段。来源节点与目标节点在搬运动作中需要明确区分；一次移动既要源有占有，又要目的节点或容器有可容纳的位置，还要有如何可靠转换的机制。`GetByFilter` 与 `WithReplica`、`WithNodeID` 等过滤只控制观察哪份记录，不能把筛选结果当作实际执行资源的使用统计。

### 最新的 QueryView 与这些传统集合不是同一个对象

在最新的协调路径里，`internal/views/qviews` 使用按分片视图表达的投入内容和准备工作。工作侧的 `QueryViewAtWorkNode` 与查询视图反馈共同描述工作端的视图与反馈证据，计划器以分片及副本为上下文，读入配置、数据、节点资源等输入。传统的 `CollectionTarget`/`Replica` 模型仍是这些源码中可命名的现实结构，但不能把用它的查段接口当作每个最新查询决策都必须经过的全流程。

尤其是“目标段来自哪里”“当前节点是否已加载”“某条边可以怎样分配响应”等细节，要按视图提供者解释。新视图可以有版本和反馈证据，定位负载单位也不一定只是段数。理解这一点有助于避免把本页图中的集合差、节点复制链误读成所有实现路径共享的精确算法。

## 怎么实现的

### 构造目标时按渠道与分区倒排

`NewCollectionTarget` 接收段元数据的映射、渠道信息、目标分区与共享视图，用空映射分别为整个集合、每条写入渠道、每个分区准备索引。遍历段时同时把每个 ID 加入三段集合，按段的 `InsertChannel` 和 `PartitionID` 登记归属。即使没有被某个分组选中的段，总集合仍保留它，因此存在段和目标覆盖范围不完全一致的情况。版本从当前纳秒时钟产生，调用者必须关注同一目标生命周期内的身份稳定性。

从持久化目标恢复时，函数按渠道、分区、段的层次依次展开，构造段身份并填入所属渠道及分区。它不能只依赖 proto 里一个总数，而要保留分组语义，否则按渠道加载和观察时会把不同渠道的段混在一起。恢复还会沿用保存时版本，确保同一逻辑目标不是重新生成一个值就立刻宣布新代。

### 更新 next 首先得到不可变的候选

`UpdateCollectionNextTarget` 使用有界重试从协调服务获取恢复信息，然后把渠道和段信息包装进 `next` 的目标。读取一段目标的业务方不能直接拿到正在拼接的半成品；需要 next 中候选的业务使用相应的目标作用域，并承担对新目标先核对的责任。broker 报错、重试耗尽或只有不完整信息时要停止更新，避免把一个空或缺失状态的候选写进读者使用的目标。

`UpdateCollectionCurrentTarget` 先从 next 取得对应集合目标，不存在或为空就返回假；否则把该目标更新到 current，再从 next 移除。源码注释明确对已有集合第二次手动调用可能双更新、让当前目标不可用，正常推进应与目标观察者同步。其意义不是做一个宽松的复制，而是把目标转换时点在协调者控制的路径里做清楚。

### 从目标构造加载要求，不把 RPC 当成本地函数

目标经理按集合、渠道、分区或某个段提供查询，用到的 `GetSealedSegmentIDsByCollection`、`GetDmChannelsByCollection` 等方法返回选择后的身份或渠道。它们给调用者一个可验证的需求集合，调用者仍需要区分目标里的旧段与当前源分布，随后选择加载和迁移策略。数据协调侧提供的信息与查询侧的目标层之间有 RPC、元缓存和版本边界，任何一侧的失败或滞后都可能使一次计算暂时不适用，不能省略重新核对。

当计划需要实际加载，`LoadSegments` 是明确的服务边界。`internal/querynodev2/services.go` 里的入口检查节点健康状态、模式需要索引时所需索引是否存在，并可补全缺失的存储日志尺寸。请求包含目标节点和段加载信息；`NeedTransfer` 为真时会由委派者处理，非转移请求则直接由该节点的工作资源接续。协调层的 `Worker.LoadSegments` 封装通过 gRPC 调用；返回错误必须进入任务状态，而不是先记成成功。

### 委派者承担加载转交与所需上下文

`shardDelegator.LoadSegments` 取 `DstNodeID` 并找到对应 worker，处理加载期间的删除缓冲与删除时间边界。它与协调者的目标记录不是同一层：前者决定本次搬过来的段怎样可被查询查找，后者决定当前集合该容纳哪些段以及什么水平已经达到。加载成功后源节点若仍存在，一般需要按过渡策略在释放或新查询路径的平衡中处理，而不是普通程序一样两边同时持有或同时删除。该过程带来内存、删除记录张力和失败恢复问题，也解释为何“载毕才可见”不是靠静默替换即可。

执行语义还受查询节点对象访问条件影响。源码的加载入口遇到健康或索引缺失时会直接拒绝或返回错误；委派器若找不到所需 worker 也不能继续假加载。因此同一目标下的不同节点，可能一个完成、一个处于等待或失败状态。目标本身不能被画成能绕开节点资源和校验的承诺。

### 查询路径核验要进一步观察分片

`CheckCollectionsQueryable` 与 `checkCollectionQueryable` 以集合、目标、分布、节点管理等作为输入。`CheckDelegatorDataReady` 还会结合委派者对渠道的数据状态检查目标相关段，并考虑作用域差异。一个节点完成加载可能只意味着它持有的段可以访问，不代表查询要求的所有 leader 与渠道都就绪。部分分区或在线与离线副本的不同作用范围，也不能用全体集合同一比较结果来替代。

在这一点上，目标中的需求、节点加载事实、委派者可服务的范围形成三个视角。最终查询可见迟滞来源于它们之间的推进：有新目标后要形成任务，任务完成资源加载，再由证据更新可查询范围。即使只查看段分布，也应该保留渠道和版本等背景，否则可能把一个有数据的节点误认成完整服务节点。

### 视图化目标与平衡器再分发职责

`internal/views/coord/loadmgr/load_info_store.go` 的 `GetLoadInfo` 按集合和版本返回不可变加载要求，版本为零时原子选择当前活跃版本，而不会选正在释放的版本。它没有自己维护一套无限有效缓存：不同读取者按版本获取快照，后续分配视图需要固定版本。这个接口说明，在最新视图路径上，需求以带版本的配置表达，不能把它和传统目标的 current/next 字段一一强等同。

`DefaultBalancer.Reconcile` 在读取器上创建计划上下文，输入不限于节点数，还包括分片视图、数据版本、集合资源与目标节点，随后生成计划并应用。`apply` 中的更改再次被协调记录；外部观察再看这种变化是否实际落地。因此生成新目标、算出更好的节点分配与节点成功执行，是三个各自有不同的输入、持有者和结果的阶段。这跟后面的副本管理与均衡页相接，但不因此在这页假定均衡总是最先发生。

### 故障、资源不足与“目标达成”的边界

某个节点挂掉或加载失败，副本节点集合可能先出现资源不足。这是活着服务能力的问题，不能通过把目标里的段移走掩盖；目标需求仍然存在。若空间不够，旧段回收可能减轻节点压力，但只能释放已经不属于必要服务对象并能安全弃用的引用。若新数据增多则相反，所有加载都需要新的空间，协调算法无法凭比较集合凭空使物理资源足够。

同时，副本数和可用节点数的判断依赖资源池与角色，而不只检查 `Replica` 中有几个节点。共享节点服务多个集合时还要避免一个副本加载占满了别的集合资源。本页用于解释如何观察和表达需求与占用；具体选择哪些节点、怎样均衡，由后页的方案策略补充。

## 一次操作里数据怎么变

设集合需要两段 `S1`、`S2`，某副本节点上只有 `S1`。新目标加入 `S3`，随后源端报告其中 `S2` 不再需要服务。此前节点分布中的 `S1` 是加载过的记录；当目标仍包含 `S1` 与 `S2` 时，目标减已加载只明确缺少 `S2`，不能推出已经拥有 `S3`。

**先形成候选。** 恢复信息带来新的段集合，`UpdateCollectionNextTarget` 把渠道和分区映射装入 next，给这份目标一个版本；这时 current 仍可以保持先前的身份。某些实际观察器或新视图实现把观察、准备和推进分开，不能单凭函数是否被调用就认定某一组读者已经看到新目标。对象本身保存的还是身份，段详情随后经共享元缓存解析。

**再把缺口变成真实加载。** 依据目标与服务副本、当前分布可生成任务；请求中会带段身份、渠道、模式和索引等必要信息。`LoadSegments` 被工作节点执行，委派器可能在加载前补齐所需上下文。成功返回后，反馈还要使节点或分片的已加载信息得到更新。一个 RPC 的成功响应不等同于整个集合都可供查询，仍要等待观察路径形成可用的服务视图。

**然后处理多余的旧段。** 当变成只有 `S1` 与 `S3` 的目标，而节点还持有 `S2`，才出现多余目标段的释放候选。释放不是从源端传输反向执行一次加载，而要先考虑别的节点是否能接续服务。节点收到释放后，对应的当前记录要经过任务完成与观察更新；本地的段分布和持久化待加载要求不是同时原子替换的。若故障或重试发生，之前的事实仍可用于诊断，不会被一个新目标版本自动抹掉。

**最后把查询可见性纳入检查。** 查询方除看目标段有没有加载外，还要看委派者的渠道、删除记录、leader 与分区作用域是否满足。新段已经产生的任务可能处于等待、发送返回但未提交、已加载但未进入可用服务范围等不同时点。若询问的是单个节点的存储统计，它回答持有；若询问的是集合可返回哪些数据，查询轨迹和图论上“谁在本地有数据”不是一条同义问句。

<figure class="wiki-viz" data-viz="milvus-query-target-distribution-fanout" data-kind="graph-relate" data-title="集合目标到副本和节点的指向链"></figure>

<figure class="wiki-viz" data-viz="milvus-query-target-distribution-bootstrap" data-kind="flow-chart" data-title="新目标生成到节点加载可见"></figure>

## 关键取舍

**集合级目标使用不可变身份，读者按版本推进。** 段身份、渠道与分区归属稳定，交给元缓存解析不断变化的段详情，减少每个目标都复制大对象的开销；代价是读取需求、读取段详细情况是两个需要核对版本的步骤，信息缺失不能当成零。

**current/next 将需求形成与对外可见性分开。** 读者能访问一组稳定的目标，服务升级有验证和切换余地；但如果协调器本身的重启恢复和迁移不仔细处理，双更新会损害可用性。所以实现特别标明不能随意在观察器外再更新一次。

**复制、存储与查询服务不是同一个集合。** 副本让集合有多个服务位置，每节点又有自己的段状态，leader 还负责权威的渠道范围。分层丰富可以独立加副本、迁移负载或释放旧产物；但表现为更多阶段和通信，需要分布式状态与瞬时不一致的描述，比单机数组复制更复杂。

**计划目标不保证立即实际完成。** 目标只需在协调状态表达想要的数据，执行必须经过节点资源和任务。此机制可以在个别节点不可用时让协调继续掌握既有服务需求；代价是所谓“目标版本更新”与“查询已验证”容易混淆，必须用独立可用性检查。

## 边界与常见误解

**“目标包含一段，所有查询节点就都有这段。”** 目标是集合级需求，节点分布和各副本加载进度分别记录。目标只给出了谁应该持有什么，并不提供已持有的证明。

**“目标中的段都是该数据当前最新 manifest。”** 构造目标给段身份和分组稳定的描述，完整详情来自元缓存；目标存续期间数据版本可以变化。不能把不可变身份误解成字节内容永不改变。

**“差集就是立即增删内存的指令。”** 通常还要经过任务准入、目标节点资源和执行反馈。缺段也可能是正在迁移目标，多余段可能仍被其他查询路径或过渡服务需要。

**“副本等于把同一段同时加载在一个列表里。”** 副本是服务单位，包含多个节点角色；某个节点完成加载不等于副本里每一个角色都应当持有它。节点角色与集合负载能力会过滤候选。

**“所有最新 QueryCoord 决策只读 CollectionTarget 的 current 字段。”** 最新源码已包含按分片视图、带版本投入要求和均衡规划；观察目标集合的传统结构仍能解释部分机制，但不可认定它就是所有现行代码唯一语义。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/querycoordv2/meta/target.go` | `CollectionTarget`、`NewCollectionTarget`、`FromPbCollectionTarget` | 目标身份、分组与恢复 |
| `internal/querycoordv2/meta/target_manager.go` | `TargetManager`、`UpdateCollectionNextTarget`、`UpdateCollectionCurrentTarget` | next 候选与 current 推进 |
| `internal/querycoordv2/meta/segment_dist_manager.go` | `Segment`、`GetByFilter` | 节点加载分布查询 |
| `internal/querycoordv2/meta/replica_manager.go` | `ReplicaManager` | 按副本、集合或节点寻找组织 |
| `internal/querynodev2/services.go` | `LoadSegments` | 查询节点加载入口 |
| `internal/querynodev2/delegator/delegator_data.go` | `LoadSegments` | 委派者转交与删除缓冲处理 |
| `internal/views/coord/loadmgr/load_info_store.go` | `GetLoadInfo` | 读取固定版本的加载要求 |
| `internal/views/coord/balancer/balancer.go` | `Reconcile`、`apply` | 视图化规划与协调更新 |

## 参考

- [Milvus 源码：querycoordv2/meta/target.go](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/target.go)
- [Milvus 源码：querycoordv2/meta/target_manager.go](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/target_manager.go)
- [Milvus 源码：querynodev2/services.go](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/services.go)
- [Milvus 源码：views/coord/loadmgr/load_info_store.go](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/loadmgr/load_info_store.go)

## 与主核 / AI 的关系

- **目标与实况分开**不仅服务向量检索。主核若要复制索引到多层节点，集合需求、节点加载状态和服务可用性应有不同记录，避免把期望当作事实统计。
- **副本复制的是责任，不是单个对象指针。** 对 AI 检索使用的索引，用户可独立增加服务副本；每个 worker 的执行状态要独立推进，失败和资源限制应由策略区分。
- **版本化需求便于过渡。** 按版本保留要求有助于观察同一发布前后哪些分配和查询有意义。实现替代路径时要同时考虑节点实际加载与安全释放，不能只凭版本号宣布切换完毕。