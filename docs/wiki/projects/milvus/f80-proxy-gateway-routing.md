---
project: milvus
feature: proxy-gateway-routing
title: Proxy 网关：准入、元数据缓存与后端路由
page_type: feature
schema_version: 2
refs:
  - path: internal/distributed/proxy/service.go
    symbols: [getMetaCache]
  - path: internal/proxy/privilege_interceptor.go
    symbols: [PrivilegeInterceptorWithMetaCache, UnaryServerInterceptor, StreamPrivilegeInterceptor, CheckClusterPrivilege]
  - path: internal/proxy/rate_limit_interceptor.go
    symbols: [RateLimitInterceptorWithMetaCache, getCollectionAndPartitionID, getCollectionAndPartitionIDs]
  - path: internal/proxy/simple_rate_limiter.go
    symbols: [SimpleLimiter, Check, isNotCollectionLevelLimitRequest]
  - path: internal/proxy/util.go
    symbols: [GetRequestInfo, GetFailedResponse]
  - path: internal/proxy/impl.go
    symbols: [Search, Query, Insert, DropCollection, CreatePartition, CreateAlias, InvalidateCollectionMetaCache]
  - path: internal/proxy/proxy.go
    symbols: [Proxy, Init, setMetaCache, IsDQLQueueFull]
  - path: internal/proxy/metacache/meta_cache.go
    symbols: [MetaCache, Cache, CollectionInfo, PartitionInfos, updateWithSingleflight, GetCollectionID, GetCollectionInfo, GetPartitionInfos, ResolveCollectionAlias, RemoveCollection, RemovePartition, InvalidateCollectionMeta, evictCollectionEntryLocked]
  - path: internal/proxy/search_auto_load.go
    symbols: [retryDQL, shouldLoadCollection, shouldRefreshDQLView]
  - path: internal/proxy/shardclient/manager.go
    symbols: [GetShard, GetShardLeaders, GetShardLeaderList, updateShardLocationCache, parseShardLeaderList2QueryNode, InvalidateShardLeaderCache]
  - path: internal/proxy/shardclient/lb_policy.go
    symbols: [LBPolicy, Execute, ExecuteWithRetry]
  - path: internal/proxy/scheduler/task_scheduler.go
    symbols: [BaseTaskQueue, enqueue, addUnissuedTask, IsFull, DqTaskQueue, Enqueue]
  - path: internal/proxy/dql/task_search.go
    symbols: [SearchTask, PreExecute, Execute, executeByQueryView]
  - path: internal/proxy/dql/task_query.go
    symbols: [QueryTask, executeWorkload, executeByQueryView, shardRequest, queryShard, shardReplyError]
  - path: internal/proxy/dml/task_insert.go
    symbols: [InsertTask, PreExecute]
  - path: internal/proxy/request_registry.go
    symbols: [registerRequest, finishRequest]
  - path: internal/proxy/collection_visibility.go
    symbols: [tryLocalCollectionVisibility]
  - path: internal/proxy/privilege/cache.go
    symbols: [CanSeeCollection, SupportsCollectionVisibility, RefreshPolicyInfoWithVisibility]
---

# Proxy 网关：准入、元数据缓存与后端路由

## 先讲个场景

一个向量检索请求到达 Milvus。调用者持有合法账号、名字拼对了，集合却尚未建好；另一个请求名称有效，但已经超出了配额；还有一个集合已在控制面删除，网关的本地缓存仍留着旧名字。不能把这些情况都叫做“被后端拒绝”。真实的代理把服务入口、元数据解析和任务调度组合起来，分别给出结果。

调用者会先检查认证是否成立；代理在取得请求后要先解释数据库、名称和操作目标，再对照身份与资源授权。此后还有限流额度与本地任务容量。这些检查不一定都来自同一个模块：认证在 gRPC 入口，授权由 RBAC 策略拦截器处理，配额在 `SimpleLimiter`，队列则属于各任务类型的调度器。同一个失败请求需要记录在哪一层被拦截，才能决定该修正凭据、资源权限，还是退让重试。

这条路径需要区分**谁在调用、请求指向谁、要花多少额度、当前哪些组件可以承接以及何时可以返回**。收到请求不代表拥有执行许可；被路由到某节点也不代表这个节点承担全部历史状态。下面先追踪一次可接受查询的往返，再拆开拒绝、缓存、重试与实际执行的分层。

<figure class="wiki-viz" data-viz="milvus-proxy-gateway-routing-roundtrip" data-kind="sequence-diagram" data-title="请求与回执：准入、元数据、后端计算和归并"></figure>

## 一句话职责

`Proxy` 是客户端入口，实现面向用户的 Milvus 服务，同时掌握身份、元数据缓存、限流器、路由缓存与分类型任务队列。它把名称或别名解析为身份，把查询分片和结果交给对应后端；在入口检查与执行期间校验、重试或拒绝。向量索引和数据库段仍由后端承担，不能把 Proxy 当作每次都要把完整向量重新跑一遍的计算节点。

## 机制是什么

### 入口先分清楚“验证身份”与“整理请求上下文”

`internal/distributed/proxy/service.go` 在服务启动时组装 gRPC 一元拦截器。当前自定义链可见：旧代理转发、`DatabaseInterceptor`、统计、访问日志、认证、`PrivilegeInterceptorWithMetaCache`、用户钩子、日志、`RateLimitInterceptorWithMetaCache`、权限信息更新、追踪和连接保活。认证和授权发生在限流前，因此不能因一个匿名请求限额已满，就把认证失败改报成超额。数据库、请求统计和其它后台处理同样在请求进入业务方法前执行。

`DatabaseInterceptor` 为缺省库补全上下文，不是把用户字段悄悄清空。认证负责把凭据归到用户，授权按操作的 RBAC 主体和资源检查；两者不是同一判断。`getMetaCache` 取的是运行时当前的缓存，不是服务器构造时记录的 nil 指针，避免启动顺序让后续请求看不到已经初始化的条目。

### 准入不是只有一道“配额满了就拒绝”

`PrivilegeInterceptorWithMetaCache` 校验 RPC 对象的目标；遇到有特定业务内容的权限还需调 `CheckClusterPrivilege`，不能靠请求类型的静态标注覆盖所有细粒度情况。`SimpleLimiter.Check` 是入口限流检查，按全局、数据库、集合到分区依次扣额度，任一失败会取消本次已经成功的层级扣减，避免同一请求失败却占用了前几层。具体哪些检查会直接拒绝、哪些重试或执行期过载由其他分支负责，不可简化成一个包含所有原因的拒绝字段。

`DqQueue` 主要接收外部查询。进入任务队列时还要在单独的 `enqueue` 判定一次是否已满，满了返回 TooManyRequests 类错误。标准入队路径先检查队列满和上下文是否已取消，避免为马上会被拒绝的任务请求时间戳；最终进入未发出列表时还必须再在同一锁下看容量。队列满和配额不足虽然都会向调用者显示拒绝，检查时段、作用额度以及恢复条件并不一样。

### 元数据是一份有失效机制的索引

`MetaCache` 当前实现位于 `internal/proxy/metacache`，根 `proxy/meta_cache.go` 的 `Cache` 类型是对它提供的别名。集合 ID 是主存储键，名字和别名是查询提示。`CollectionInfo` 将集合身份、数据库、Schema、属性、渠道和关联别名聚在一起，分区清单另有按集合 ID 的缓存。`GetCollectionID` 可在缓存命中直接返回；缺失或不可信时重新向协调者获取并建立条目。

名称命中本身不等于永远正确。名字或别名提示在每次使用前要和主身份匹配，不能指向已删的旧项。`PartitionInfos` 同时服务按名字取一个分区、列出完整分区和部分分区键顺序读取；解析损坏名字索引可以退回普通列表，不让错误名字引发下标越界。缓存读提供不可变对象或受锁保护查询，不会为了新版本覆盖旧列表指针，从而顺手改掉已导出任务正在按它走的查询范围。

### 路由缓存与元数据缓存不是同一份数据

元数据缓存中的集合信息包含若干虚拟渠道，真正“这次问哪个查询节点”还要随 Leader 变化。`ShardClientMgr` 拥有维护 `collLeader` 缓存的另一层；Shard Leader 失效通知按集合身份清除这些索引。底层 RPC 方可能返回 `NodeID`、地址、可服务标志与资源组；新版本的组数组若整体缺省意味着未知标签，非空但长度不齐则更要警觉，不能拿错位标签过滤路由。`NodeInfo.ResourceGroup` 标注的是所服务副本的组，不一定是此节点自身所在组；而空组范围等于不设限，不能与“找不到指定组”混用。若某分片在指定组不可服务，应在选该渠道时明确报出缺口，不能直接把整条渠道从扇出表删掉，否则客户端可能误以为搜索了一个完整的集合。训练循环或检索服务可借鉴这两级关注点：名字到集合的解析是一种数据，集合适用的执行资源随时间变化是另一种数据。

### 执行与收口在同一个协调层可查

`Search` 和 `Query` 在进入循环前注册请求，便于运维列出与取消。搜索的每次完整尝试可能再建任务、做优化闭路重试、按需要计算基准召回；这些内部动作不另起一个可执行用户请求登记。返回前调用完成标记并转换取消原因，避免内部只是看到了取消上下文而客户端收到貌似成功的旧回执。注册请求后，代理还要等一个有限长度的预处理阶段：集合和字段形状、通道或视图承载的数据以及时序考虑尚未满足时，这一步也能失败。可见的外部服务把名称、权限与承载这些对象的后端连成一个接口，但具体层负责的结论不同；本篇按当前代码路径解释这些边界。

## 数据结构长什么样

### 准入代码需要请求形状，而非完整展开的向量

`GetRequestInfo` 的返回包含 `dbID`、`collectionIDToPartIDs`、`RateType` 与 token 数。插入、更新、删除走标量分区解析；Search、HybridSearch 与 Query 走分区列表接口。搜索按请求中的查询数折算成本，`GetRequestInfo` 调 `searchRequestNq` 读搜索输入并处理子请求；Query 的配额单位是 1。Insert/Upsert 与导入路径有请求字节大小上路，但不是所有接口都按同一个字节乘数计算。快照类等部分接口返回零，明确在注释中不消耗配额或遵守 DDL 强制拒绝；不认识的类型还会得到空作用域、零数量和警告。因此不能以“重复调用都到限流器”证明所有请求被限制。

`SimpleLimiter` 持有 `RateLimiterTree`，其根是集群级、子节点按数据库、集合、分区组织的多种限流器。单次 `Check` 收到同一个身份图，按层次分别尝试；比如有分区配置的是分区粒度，某些 DDL 不走集合层。`isNotCollectionLevelLimitRequest` 对集合/分区 DDL 特别处理 `DDLCollection`、`DDLPartition`、`DDLIndex`、`DDLCompaction`，并不表示不同客户端或全部 DDL 都无集合计费。出来的拒绝需要由整条链处理。

### 拒绝返回的形态并不统一

`GetFailedResponse` 针对 Insert、Delete、Upsert 包成含 Status 的 `MutationResult`，其余类型按实现转换各自的结果接口；部分管理 API 直接返回状态。若没有合适的壳，限流拦截器可以返回 gRPC 错误或日志警告。调用方看普通业务错误时通常先读 `Status`，而非“只要调用没抛异常就是成功”；框架层某些错误直接表现为 RPC 错误。`Search` 最终还统一查取消状态。转换出的业务 Status 与直接返回的 gRPC 错误由不同层解释，不能只看响应对象是否非空来判定成功。

### 元信息与缓存群之间的约束

`MetaCache.collections` 是按 `UniqueID` 的主存储；`nameIdx` 与 `aliasInfo` 是提示索引。`fillMu` 确保填充与失效之间有序：填写在单飞路径里全程持读锁，包括缓存写入及发回结果的结束段；失效持写锁，等旧填充退出后才清理。这使旧 RPC 返回不能在看起已经清空之后反手复活一条老缓存。缓存命中不需要取得这把填充闸，普通读取另用表锁；`sfGlobal` 合并相同键的未完成取数，`sfPartitionCache` 管分区列表的并发取数。

`fillError` 只把本缓存自己的填充超时造成的截止错误标注为缓存服务不可用，不会把协调者本来返回的明确错误统一伪装。`CollectionInfo.isCollectionCached` 看有非零身份且 Schema 存在。改名、跨库或别名指向更换时，都需要重新校验提示，不能只看缓存条目的名称字面值。

## 怎么实现的

### 集合名字解析与首次填充

`GetCollectionID` 先查按名字索引的候选项。命中计一个缓存命中指标；没命中时进 `updateWithSingleflight`，按规范库名和名字建立单飞键；拿到一个名字未命中错误再映射为用户输入错误，区分于协调者已知道但此进程暂缺的内部查询。`UpdateByName` 的底部调用 `describeCollection`，将请求的库、名字和 `CollectionID` 发往协调器；有最终状态错误则返回。更新时把集合以集群唯一 ID 入主表，重建名字和别名实例。

`getCollection` 按名先查名字提示，校验主项还活着、Schema 的真正名称和规范化数据库都与当前坐标相同；之后按别名提示到目标真名、再到名字直达 ID。`GetCollectionInfo` 还接受 ID：按名字查到后若 ID 不一致，便走 ID 刷新；只给 ID 时直接求取主记录。`GetCollectionSchema` 走同一集合缓存。任务也往往要再读一次库信息来把输入的默认库规范化，因此一次数据读并不是“只扫数据文件”；它还会解析元信息和分区。若某阶段丢弃对象引用，另一个并发流仍可能使用自己已固定的某个旧快照，清除本地内存在任何时刻都不应被理解为把远端组件和服务器一起删掉。

### 单飞填充与失效之间的秩序

`updateWithSingleflight` 的读保护延续到返回完成，注释强调单飞完成结果在其内部清理以前仍可达。若只在写回处短锁，而之后再发失效，新到的同键调用可加入那个已完成的旧飞行直接拿到 DDL 前结果。当前实现用 `fillMu` 在这段封住窗口。失效方写锁等待在途填充，同时拦后面开始的填充；遍历身份和提示更新时还在 `m.mu` 下避免同进程的映射竞争。

每次失效会先解析出待删身份，再统一驱逐。`InvalidateCollectionMeta` 从名字、别名目标和直接携带的 ID 中汇总非零身份并去重，避免先删掉可作为另一个索引目标的提示。`evictCollectionEntryLocked` 一起删除主项、它拥有的别名提示、只仍指向它的名字提示乃至该 ID 的分区列表；分区列表只有主集合还活着时才写回，否则请走不带缓存的响应，避免残留被下次同 ID 回填再采用。删同集合不留下残分区，新同名集合有不同唯一 ID，不能因名字索引还旧而把旧分区列表错交给新集合。

`RemoveCollection` 可面对旧版 alias-DDL 广播，只拿到别名名而非目标 ID，所以除了按名找基础集合，也会按别名提示继续清目标；`RemoveAliasHolders` 兜底扫描所有缓存并发的声明别名，避免在活跃的改名/换指向场景中因名字已改说不到老目标。这些路径在函数注释里特意保留，不能把复杂兜底删成“只删一个 map”。集群内卸载或集合内容改变也走驱逐，牺牲部分下一次读取命中，换取不持续持有已经失效的视图。

### 分区缓存、同名分区与分区键

`GetPartitionInfos` 提供按 ID 保存的全部 `PartitionInfo`、`Name2ID` 和 `Name2Info`；`PartitionInfos.IndexedPartitionNames` 另记录分区键形态下的组顺序。函数从响应构造索引；若标为分区键，按命名后缀解析编号放回相应槽。若名字不规范、编号不合法或序号超出实际列表，则返回未重排缓存的普通结果，不是制造空槽或缺页的解释。查询/写入对所给分区名、命名空间、分区键的选择也需要核实，目标是区分未指定合法分区范围、未被加载的分区和仅空结果这三种情况。

`RemovePartition` 清理对应 ID 的分区清单，而更细的 collection alter 可以走集合失效。若使用命名空间映射到分区，资源解析会把真正分区换成接口里没显示这个名字的具体 ID；限流器的集合到分区图并不止于字符串形式。没有选到任何实际分区、索引力度不足、或者分区键模式没传具体分区时，图的形状会不同，不能把空数组一律当成零成本。

### 限流以 token 档位逐级尝试

`GetRequestInfo` 对 `SearchRequest` 使用 `searchRequestNq`，高级搜索则调 `hybridSearchRequestNq`，返回可命名的限流种类。Insert、Upsert 属于 `DMLInsert` 请求类型；Delete 属于 `DMLDelete`；批量导入可被跳过磁盘配额选项覆盖为 0。不同 API 的 token 语义与请求 schema 同时出现，因此看配额应与实际协议类型一起看。元数据缺失时，信息提取可能返回错误，限流拦截器记录警告后继续调 handler；这不表示后端无限容量，而是让执行层能够报告具体失败，另有实际并发和队列限制。

`SimpleLimiter.Check` 先判断限流总开关和是否还有正数成本；接着在集群根层试扣，已经成功者记录进 `doneLimiters`。数据库层成功就加入列表，后继集合或分区失败，调用 `cancelAllLimiters` 撤销此前取得额度。`Alloc` 把 `Check` 包在睡眠与重试循环里，所以某调用方若显式选择 `Alloc`，行为不是永不排队；直接走拦截器的 `Check` 可由拒绝返回。两者不要混称为相同的阻塞方式。关闭 `QuotaAndLimitsEnabled` 也不意味着代理整体无保护。

### 从请求名到后端位置的第二次索引

`ShardClientMgr.GetShardLeaders` 以集群唯一集合号作为 Leader 缓存键；若已有缓存且允许使用缓存，就直接读；否则调用 `updateShardLocationCache` 发一个 `GetShardLeaders`，请求可带 `WithUnserviceableShards: true`，再由 `parseShardLeaderList2QueryNode` 把渠道转为节点列表、地址、可服务标志与资源组。这里缓存可能保存暂时不能服务的选择，留作状态观察或重试，并不按“响应中有名字”等同于发送会成功。新列表整体替换该集合的路由表，重置选点游标；`GetClient` 通过节点编号获得客户端，节点间地址不是永远不变的最高真值。

`InvalidateShardLeaderCache` 对集合号直接删字典；通知或发现陈旧 Leader 可促使下一次调用请求协调者。失败处理调用不应把缓存失效全当成同一性质：请求上下文确实被取消，错误处理分支区分它和一般超时；`shardReplyError` 对 `NotShardLeader` 及 `CollectionNotLoaded` 采取措施并返回错误，因此上层能重选或刷新。对于不能确定的错误，立即把整个缓存清空也不是更好的恢复策略。

### 插入：列数据先被检查，再送往消息流

`Insert` 先检查 `GetStateCode` 是否健康、集合是否属于外置只读模式，再构造任务并放 `DmQueue` 等待其完成。`NewInsertTask` 保留协议输入的字段数据，初始消息标为列式版本；入队时 `SetChannels` 将缓存里集合 ID 对应的虚拟渠道列表装上，后续任务才有分发目标。`InsertTask.PreExecute` 才做字段数据规范化、主键列存在与类型检查、自动 ID 和行时间戳准备、字段校验及消息大小检查。对需要动态字段、命名空间、结构字段的输入，在此阶段检查并整理。超 `MaxInsertSize` 的已物化消息作为输入错误返回，不会因为入口允许某 token 就突破大小门槛。

任务执行后代理读回 `InsertCnt`，按失败行数算指标并上报操作信息；`InsertCnt` 等于提交的行数不自动意味着每行都成功，若结果里的错误行位非空，必须按其 Status 与 `ErrIndex` 判断。`RateCollector` 观察后续字节流量用统计，不是一开始的准入扣减，也不等同于所有失败都产生实际持久写入。这一区分对诊断“已返回业务失败但仍计入代理观测”尤为重要。

### 查询执行选择 QueryView 或既有分片客户端

`SearchTask.PreExecute` 先借缓存解析集合为唯一 ID，再读集合信息，拿到 Schema 与渠道配置。集合不存在、没有向量字段、查询参数和 Schema 不支持，在构造后端请求之前就有明确分类。在当前 `Execute`，若 `viewQueryClient` 存在，就会走 `executeByQueryView`，委托给 `legacy.Search` 返回的批量结果或结果流。它收集计划、成本、时间水位及必要的分段数据，后续由 `consumeSearchResultStream` 消费结果块：在 TopK 对应范围内处理偏移和限额，逐行核验命中、分数和元素索引个数的一致性，最后生成合并的 `SearchResultData`。分组与排序有额外的保留策略；需要保留候选时，不能仅凭最后一个 TopK 已满就提前跳出。消费成功后才设置任务的 `reducedResult` 等结果字段。名录与权限类入口的拦截不等于这些业务规则不再验证。

没有 QueryView 客户端时，`SearchTask.Execute` 构造 `CollectionWorkLoad`，把执行函数 `searchShard` 和请求交付给 `LBPolicy` 分发。`LBPolicyImpl.selectNode` 先把候选按请求的资源组范围筛选；组内还有被排除的节点时，使用可选的服务节点，若缓存范围导致候选全被排除，可刷新重取再试，但保留可区分的无候选错误。缓存给出的位置与当前服务判断都可能过时，因此选路和失败回报必须相连；只记住一个降延迟的响应节点，不能保证这个分片长期可用。`QueryTask.executeWorkload` 形态相近，query 分桶值为 1；材质化（materialization）只在原有路由和配置条件适用时走相应实现，当前 QueryView 请求明确保留它绑定的视图、Schema 和执行快照。两种执行不能共用同一个简单“跳所有段各发一份然后再排序”的脑内流程，其路径选择总是落在明确的代码分支上。

`Proxy.Query` 外层 `retryDQL` 可能先处理自动加载。`shouldLoadCollection` 对后端明确未加载集合返回真；在带视图的读路径上它也问 `HasAvailableReplicas`，决定是否需要加载入口。`retryDQL` 对可重试的 `QueryViewNotReady` 在次数限制内主动使集合元数据缓存失效，再从 Schema 与整请求重做。写和内部重查可能绑定其父任务 Schema；不是所有内部 query 都能在更新后自由切换。

### 入队、TSO、可取消请求与任务回执

公开 `Query` 或 `Search` 在顶层调用注册表，标明用户、集合、初始化信息，随后才开始执行或自动加载等待；`registerRequest` 为每用户请求生成可查的记录，后续后台判断无需再起一份。用户取消的管理接口可先通知任务上下文，随后最终对外状态再经 `finishRequest` 检查取消。

`BaseTaskQueue.enqueue` 调 `OnEnqueue`，先按未执行长度快速查满，再检查任务上下文是否已被取消或超时；之后只有在允许时才请求时间戳或跳过标准 TSO 用相应构造值，令 `OnEnqueue` 内提前失败不需要分配。实际的加入发生在 `addUnissuedTask`，在那里再检查队列容量，这防止并发一步冲过容量。通知使用容量一、边沿触发语义，只保证醒来后扫描未执行任务，不保证每个入队都配一次完整唤醒；取消后的元素可由 `removeUnissuedTask` 只删它自己在列表里的等待位置。已经运行的读写请求和仅处于队列尾的任务，取消后的等待和状态路径不同。

`DqTaskQueue` 有主申请门与用于内部子查询的子通道：普通查询的准入按主队列容量，子任务进入另一条，不让一个调用自动把多次 requery 的请求当多项新的入口继续挤压主队；指标汇总仍然显示两者。`BaseTaskQueue.IsFull` 只检查未发出任务数，不把已经取出、正在运行数量简单并入这条阈值；运行时观测看未分配与活动数两个指标。

### 失效通知不把每个变更都当作删除

`Proxy.InvalidateCollectionMetaCache` 按广播类型选动作。DropCollection、RenameCollection 与别名操作会定向促进行缓存失效；alias DDL 还区分建立指向、切换与删除，以决定要删名、查旧别名的持有者或只是清 alias。LoadCollection/ReleaseCollection 在带集合身份时刷新相关集合，并让 Leader 路由缓存失效，以收掉旧可用状态。DropPartition/CreatePartition 需要明确分区名，不能收一个空名却默认全部删掉；DropDatabase 清集合和分区范围，AlterDatabase 只删库级元信息，未必要清掉全部集合。DropCollection 还会清除限定在代理集合的统计、计量子标签，与清缓存同属例行收尾。

通知函数只维护本代理的缓存，不负责删除磁盘数据或根协调上的真实记录；它也可能收到过期通知，所以执行前需要核对身份与当前作用域。`ListCanSee` 的权限类可见性由 RBAC 的专用结构服务，`MetaCache` 名字命中不等于权限判断。权限缓存也以自身策略版本和操作更新，看不到完整投影时让调用方回源权威 RC 路径；这避免把一个高速本地查询当成初始化未完成时的不受限许可。

## 一次操作里数据怎么变

设集合 A 是热集合，网关缓存已知 ID 与字段清单，元数据存在；集合 B 尚未见过。外部请求 `Search(A)` 在 gRPC 认证通过后按权限决定是否入内。若限额有一条有效预算，`SimpleLimiter` 会反馈可继续；代理才继续处理。此前查集合名称和分区列表的请求可能已借同一缓存找到 ID；服务和队列的负载是另一类观测。最后就绪的情况下，搜索任务获得 `QueryView` 或既有分片路由，返回大口径搜索结果。

紧随一次 `DropCollection(A)` 确认，RootCoord 的广播到来。代理不会因为调用某个手工删缓存函数就会自动取消查询；管理层先检查健康、处理广播并以 `InvalidateCollectionMeta` 同批清集合、提示和分区缓存，若还持有相关 Leader 缓存也清它。外部调用者继续搜索 A 时，下一次名字解析会触发新鲜元数据访问，按协调者当前状态返回未找到，而不是用缓存中旧 ID 继续打后端。若重建同名 A 会有新 ID，较该版本保存的分区表已经不再属于新对象，否则名字太容易命中到错路由。

<figure class="wiki-viz" data-viz="milvus-proxy-gateway-routing-denials" data-kind="flow-chart" data-title="拒绝的入口不止一个：权限、配额与队列分别返回"></figure>

对于并发缓存填充，操作变化可能夹在查询发起与返回之间。一次旧 `DescribeCollection` 已被协调者处理并成功，结果尚未落入代理时收到失效；持有读锁的旧填充仍把该次结果送达到它自己的调用者，但失效方在拿到写锁时清掉结果，下个调用不能偷偷加入这个已完成飞行。反过来，在失效之后开始的填充会读协调者新提交的状态。如果双路取数都在安排中，哪个请求接收的是哪一代数据要按它发起时的边界解释，不是纯用一个单飞就保证所有同时读取共享同一时刻。

再考虑两个不同的写请求。某次 Insert 有自动 ID 输入但当前 Schema 中主键列本人没出，代理准备生成 ID 并检查消息大小；结果小规模错误行返回时仍算入 `InsertCnt` 而用 `ErrIndex` 等字段标记失败行。另一请求若 `DmQueue` 已满，`DmTaskQueue.Enqueue` 可能在安装好渠道后就拒绝，调用方不能把无效请求也当成已向消息流提交，因上报指标的采集事件和实际写入必须分开核算。维度的极值违反、列型不符等检查若在预处理才拦下，它没有进入后端数据节点的执行阶段。

回到突发查询。假设队列已满，常规 `Search` 的 `DqQueue.Enqueue` 返回拒绝，外层做成搜索结果 Status；这与限流器超特定数据库配额、主键权限不足有区别。稍后队列有空间，再试普通查询可按同样路由完成。如果外部 Service 被后台停掉，新请求会被 `CheckHealthy` 拦下；这也不等于管理接口会自动清掉已运行的其他读者，取消和失败恢复需按元数据及后端状态。

<figure class="wiki-viz" data-viz="milvus-proxy-gateway-routing-cache" data-kind="collection-state" data-title="本地元数据主表与提示：删除、重建与别名的状态"></figure>

## 关键取舍

**把常用检查放在本地，降低每轮请求往返。** 名称、Schema、分区列表与 Leader 信息由缓存和索引复用，限流则在若干层快速检查。这以更多失效边为代价：目录变更、Leader 切换、流式或视图更新都可能让一部分本地快照过期。正确性靠明确维护与重取，而不是靠缓存永不失效。

**路由需要可用性与状态分层。** Leader 缓存记录可服务标志和资源组，路由策略可依据它选择并重试；实际错误仍可能迫使刷新。保持更长的候选表可能避免频繁查协调者，但使用前仍有健康、加载与权限约束。一个已访问地址不是服务承诺，一次 RPC 错误也不证明其全部存储状态都已回滚。

**短批请求可以等，过载不应无限拖长。** 队列和预处理、异步节点返回轮询之间有等待，但入队有容量与上下文取消检查。拒绝给客户端一个可以退避的反馈，比继续在本地浪费内存更好。风险是错误重试会放大突发；自动加载、重新取视图、获取 TSO 和内部子任务都需要限定范围，而不能简单使用无限重试掩盖资源紧。

**缓存移除保留旧读者是权衡，不是遗漏。** 已取得的不可变值有执行意义，强行撤销正在操作它的指针可能造成中途缺数据；但把删除后的提示或分区当成以后还能用则是错误。失效和填充排序优先解决后者，旧任务仍须通过读取视图与后端反馈决定能否推进。

**平台可观测性比一道正常路径返回更丰富。** 配额拒绝、队列满、输入错误与后端未加载在用户看到的成功/失败上可能相同，排查需要拦截器阶段、缓存命中、路由、队列与具体错误码。把这些痕迹串起来也带来观测成本；指标不是另一个可取代权限的系统。内部认知、面向运营者的统计与对数据安全的要求要分别评估。

## 边界与常见误解

**“到 Proxy 就等于权限或配额已经通过。”** 入口是多阶段流程；拦截器链之前可能有认证、库上下文与代理转发；最佳用例里也仍可能被预处理、排队或业务路径拒绝。`GetRequestInfo` 算不出作用域或成本时走该拦截器自己的跳过分支，具体安全由余下边界共同决定；不能仅据静态函数名判断覆盖的全部 RPC。

**“都超配额时都应该回 HTTP 429 或同一个错误码。”** `SimpleLimiter` 返回拒绝由拦截器按请求类型组织业务响应，队列满表现为 `WrapErrTooManyRequests`，不同入口或后端失败再转成各框架自己的表示。REST 文档中的直接限额拒收与本地 gRPC 入口、内部状态错误要分开看。即使同为 gRPC 调用，也要读 `Status` 的具体错误原因。

**“元数据缓存既是真实表又能随便删来刷新。”** 主存储只持有本地已知集合的副本；协调器和重述清单有权威来源。`RemoveCollection` 的正确性取决于索引和主项的同步清理；直接删一个键不会把别名或分区也修整齐。允许新视图刷新不代表删 Cache 后就能恢复尚未完成的模型加载或改变集群实际状态。

**“请求重试就是向同一个节点再发一遍。”** 查询可能先在 `ShardClientMgr` 的目标列表另选，刷新陈旧 Leader 或替换整个集合路由；视图重试则按同次请求的新尝试重取数据、计划及元信息。已开始的流式输出与客户端自己重发并不一样，Proxy 需限制可重试阶段，保留已得到的时间水位和取消状态。不能把 `shardReplyError` 的全部错误一概投递同一节点重试。

**“查询节点的当前路由由 Proxy 重整数据就能修好。”** 加载时丢失段、目标身份或索引加载错误在后端纠错；Proxy 负责选路和回执，不会把不存在的数据复制补齐。自动加载开也只是对特定未加载错误触发协调流程，有配置、请求类型、可用性、失败次数约束；特别实时的强一致性场景还必须查相应水位和就绪保证。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/distributed/proxy/service.go` | `getMetaCache` | 组合 gRPC 链，动态读取正在使用的缓存 |
| `internal/proxy/privilege_interceptor.go` | `PrivilegeInterceptorWithMetaCache`、`StreamPrivilegeInterceptor` | 一元与流式操作；对 RBAC 资源范围的不同判定 |
| `internal/proxy/rate_limit_interceptor.go` | `RateLimitInterceptorWithMetaCache`、`getCollectionAndPartitionIDs` | 计算请求限域、拒绝壳层与格式适配 |
| `internal/proxy/simple_rate_limiter.go` | `SimpleLimiter.Check` | 多级扣减和失败撤销 |
| `internal/proxy/util.go` | `GetRequestInfo`、`GetFailedResponse` | token 数和集合到分区图 |
| `internal/proxy/metacache/meta_cache.go` | `MetaCache`、`updateWithSingleflight`、`InvalidateCollectionMeta` | 不确定元数据缓存、单飞与驱逐 |
| `internal/proxy/impl.go` | `Proxy.InvalidateCollectionMetaCache`、`Insert`、`Search`、`Query` | 广播被消费、服务工作与请求收尾 |
| `internal/proxy/scheduler/task_scheduler.go` | `BaseTaskQueue.enqueue`、`DqTaskQueue.Enqueue` | 容量、取消与申请通道 |
| `internal/proxy/dql/task_search.go` | `SearchTask.PreExecute`、`executeByQueryView` | 使用缓存验证、视图与旧路由分叉 |
| `internal/proxy/dql/task_query.go` | `queryShard`、`shardReplyError` | 分片 RPC 结果、缓存失效与返回错误 |
| `internal/proxy/dml/task_insert.go` | `InsertTask.PreExecute` | 预检、主键和行数物化及大小 |
| `internal/proxy/shardclient/manager.go` | `parseShardLeaderList2QueryNode`、`InvalidateShardLeaderCache` | 路由表的并行数组与失效 |
| `internal/proxy/search_auto_load.go` | `retryDQL`、`shouldRefreshDQLView` | 自动加载与再取视图的边界 |

## 参考

- [Milvus 源码：外部 gRPC 服务及拦截器链](https://github.com/milvus-io/milvus/blob/master/internal/distributed/proxy/service.go)
- [Milvus 源码：元数据缓存和填充失效](https://github.com/milvus-io/milvus/blob/master/internal/proxy/metacache/meta_cache.go)
- [Milvus 源码：多层限流](https://github.com/milvus-io/milvus/blob/master/internal/proxy/simple_rate_limiter.go)
- [Milvus 源码：查询任务与视图执行](https://github.com/milvus-io/milvus/blob/master/internal/proxy/dql/task_search.go)
- [Milvus 源码：权限拦截的本地可见性](https://github.com/milvus-io/milvus/blob/master/internal/proxy/privilege/cache.go)

## 与主核 / AI 的关系

- **检索运行时可把解析、鉴定与执行分开。** 先定位集合为稳定身份，再选择可用后端，最后才把计算提交。名称压缩、临时凭证和短期路由都可能改变，客户端无法从一次成功映射推断所有后续查询一直有效。AI 工具代理和应用缓存也可以这样解释来源与责任。
- **尽量让拒绝可分类并尽早发生。** 身份错误应授权解决，超大输入需拆批或缩短，全局预算不足要退避，单进程 worker 队列满则转别处或延后。只取一个统一“失败”标签会让重试远离最便宜的恢复动作。对模型服务，也应保留此层差异并检验是否能在重试语义上安全执行。
- **状态可复用时把淘汰也设计完。** 热路由和元数据值得缓存，但替代版本、在途调用和删除必须一起维护。对于知识检索和推理上下文缓存，可用 `fillMu` 这里体现的“旧填充完成之前不得把清理放过去”的模式来避免反写过后代，同时确保消费者仍有权限和一致性证据才作后续执行。
