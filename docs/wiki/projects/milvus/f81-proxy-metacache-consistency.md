---
project: milvus
feature: proxy-metacache-consistency
title: MetaCache：网关元数据缓存与变更失效
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/metacache/meta_cache.go
    symbols: [Cache, CollectionInfo, DatabaseInfo, PartitionInfos, PartitionInfo, MetaCache, NewMetaCache, liveLocked, getCollection, update, NormalizeDBName, newCollectionInfo, updateWithSingleflight, UpdateByName, UpdateByID, GetCollectionID, GetCollectionName, GetCollectionInfo, GetCollectionSchema, ResolveCollectionAlias, describeCollection, showPartitions, parsePartitionsInfo, InvalidateCollectionMeta, evictCollectionEntryLocked, RemoveAlias, RemoveAliasHolders, RemoveCollection, RemovePartition, RemoveDatabase, RemoveDatabaseInfo, stalePartitionCacheLocked]
  - path: internal/proxy/metacache/schema_cache.go
    symbols: [GetWriteSchema, loadCollectionSchema]
  - path: internal/proxy/impl.go
    symbols: [InvalidateCollectionMetaCache, InvalidateShardLeaderCache]
  - path: internal/proxy/meta_cache.go
    symbols: [NewMetaCache, initMetaCache]
---

# MetaCache：网关元数据缓存与变更失效

## 先讲个场景

一个检索客户端刚创建好集合 `orders`，马上发起查询。Proxy 收到请求后，要先知道这个集合的编号、模式、分区以及所属数据库和分片信息；这些信息如果把每个请求都转发给协调者询问一次，代价会很高。它于是把第一次拿到的集合描述留在进程内，下一次只靠「数据库加名称」就能答出来。对调用者来说，这只是同一套行为的第二次执行；对网关来说，是少了一次跨节点往返。

接着管理员给这个集合加了一个字段，或者在同名删掉并重建集合。新请求如果仍使用旧条目，就会依据旧字段清单校验插入，或把数据写向一个已不存在的集合编号。本章要讲的，就是这份进程内元数据怎样被缓存、怎样从协调者与流式元数据服务补齐，以及变了以后怎样保证读者不会再把旧快照当成新事实。

<figure class="wiki-viz" data-viz="milvus-metacache-lookup-trace" data-kind="trace-path" data-title="一次元数据校验命中缓存的路径"></figure>

## 一句话职责

`MetaCache` 是 Proxy 独有的集合、数据库和分区元数据缓存。它把名称解析成一个集群内唯一的 CollectionID，再让后续调用从主表直接取出 `CollectionInfo`。它不是元数据的所有者：真正的描述来自 `mixCoord.DescribeCollection`，模式内容还会向流式 WAL 的 Schema 客户端取一次完整版本。缓存提供的是较低延迟的读视图，而变更通知与一套失效规则负责把视图推进到新状态。

## 机制是什么

这里有三种不同的状态，不能混为一谈。第一种是**主条目**：`collections` 以集合编号为键保存 `CollectionInfo`，它也保存 Schema、隔离或一致性等属性。第二种是**定位提示**：`nameIdx` 记录某数据库内真实名称到编号，`aliasInfo` 记录别名到真实名称；两者只是指向主条目的索引。第三种是**分区表**：`partitionCache` 以编号为键存完整的 `PartitionInfos`，按名称点查时从中取条目，按列表读时整个取出。

源码把“条目还活着”定义为“编号仍在主表中”。名称提示能命中还必须过两道校验：该编号的条目存在，并且条目内的 Schema 名称、规范化的数据库名与请求一致。这样即使一次重命名尚未被广播，一个旧名字提示最多只能导致一次未命中，不会带着旧名字返回当前条目。`removeCollectionByID` 这样的淘汰入口统一经 `evictCollectionEntryLocked` 摘除主条目，并连带摘除该条目在名称、声明别名与分区表中持有的状态。

缓存条目的来源并非一次独立的读取。`update` 先尝试命中，否则调 `describeCollection`；收到响应后用 `newCollectionInfo` 建出字段、渠道、更新时间和别名清单。集合模式则走 `loadCollectionSchema`：它用响应的第一个虚拟通道和模式版本，带 `BypassCache: true` 向 Schema 客户端请求完整版本，再把系统字段滤掉后建立读索引。因此，即使一次元数据变更没有把模式版本推进，缓存未命中后也会重新取到已发布的模式。写路径若要含系统字段的模式，走 `GetWriteSchema` 而不是这份只读快照。

## 数据结构长什么样

`CollectionInfo` 是由一次描述响应构造出的值对象。与请求最相关的是 `CollID`、`DBID`、`DBName` 和 `Schema`；其中 `Schema` 只是 `SchemaInfo` 的别名，内部包含名称到字段等读索引。其余字段保留给校验与路由：`ConsistencyLevel`、`QueryMode`、`PartitionKeyIsolation`、`CollectionTTL` 决定读写语义，`VChannels` 与 `PChannels` 保存虚拟和物理通道以便寻找模式来源，`ShardsNum`、`NumPartitions`、`UpdateTimestamp`、`Aliases` 与 `Properties` 则来自描述响应。`GetCollectionTTL` 对缺失或非正值返回零。

```go
type MetaCache struct {
    mixCoord    types.MixCoordClient
    collections map[typeutil.UniqueID]*CollectionInfo
    nameIdx     map[string]map[string]typeutil.UniqueID
    aliasInfo   map[string]map[string]string
    partitionCache map[string]*PartitionInfos
    mu     sync.RWMutex
    fillMu sync.RWMutex
}
```

上面的类型是节选。`dbInfo` 另存 `DatabaseInfo`，包含编号、创建时间与属性。`PartitionInfo` 有名称、编号、创建时间与默认分区标记；`PartitionInfos` 同时维护原始列表、`Name2ID` 与 `Name2Info` 两张索引，以及在启用分区键时按尾号重排的 `IndexedPartitionNames`。重排遇到名称不规则或尾号越界时，不会凭空补位，而是保留未索引的结果。

还须看锁的分布。代码中另有两组单飞对象：一个汇总名称和编号型集合补全，另一个汇总相同集合的分区补全；不同键可以并行，也不该把某一组的完成误当作另一组已经被预先填好。主表保存的是条目指针，内部查询返回脚本化列表，分区表把一项的完整数据与按名称定位的索引放在一起，这使一段路由选择期间取到的分区列表可以被当场使用；而名称、别名、集合编号这些定位信息各自仍有独立的层级，不会只凭一张扁平表串成单一身份键。数据库名进入缓存前先归一化，因此空库与默认库不会各自生成一条孤立记录；编号则来自协调者而不是客户端，名字同名的另一集合只能拿到另一编号。集合被删后编号不复用，使按编号持有的分区缓存不必猜测旧列表是否属于新对象。

`fillMu` 并不保护命中路径，`mu` 则同时保护主表、两张提示和分区表。一次补全时，`sfGlobal` 中的键决定哪些读者等待同一个返回值；但它不会以管理员变更通知为键，所以失效不能只靠清表本身去驱逐一个已经完成计算、尚待回调交还的结果。读锁覆盖到整个补全记录的清理，才使结果与表上写入在同一时段内交付。`PartitionInfos` 内部的名称索引由同一份列表构建，`IndexedPartitionNames` 缺省为空，启用分区键并成功解析时才补齐；它们是该表条目的派生索引，不是另一份需要独立在线更新的真相。一次补缓存从 RPC 到写回结果全程持读锁，多个不同键的补缓存可以并行；一次失效持写锁，既等待所有正在进行的补缓存结束，也阻止后来的补缓存加入，直到淘汰完成。命中路径不拿 `fillMu`，所以它不会为无关的失效或慢查询排长队。`sfGlobal` 是集合级单飞，`sfPartitionCache` 是分区级单飞，两个键的错误不同，名字型键和编号型键也分开。

## 怎么实现的

### 入口：先查主表，再决定从哪里补

`GetCollectionID` 先只用名称查 `getCollection`。命中时记录缓存命中计数并返回编号；未命中时记录未命中，再走 `UpdateByName`，把补全耗时计入 `ProxyUpdateCacheLatency`。`GetCollectionName` 和 `GetCollectionSchema` 形状相同，分别只传编号或传入名称。`GetCollectionInfo` 稍有不同：它既接受名字也接受编号，而且如果调用同时给了名字和编号，命中结果里的 `CollID` 与给定编号不同，也会被视为不可信任并重新按编号取。名字查询时不传编号，编号查询才看这个主表校验。

`getCollection` 的顺序是：用编号查时直接看 `collections`，因为编号在集群内唯一，协调者按编号描述时不依赖数据库名；用名称查时先规范化空库为 `util.DefaultDBName`，再查真实名称提示，最后查别名提示。每条提示都验证主条目身份。`isCollectionCached` 还要求编号非零且模式非空，因此一个只有空壳的主条目不会被当作完整命中。

### 补全：未命中时并不只是简单赋值

`updateWithSingleflight` 以两种调用方式汇入 `update`：`UpdateByName` 用“数据库-名称”的单飞键，`UpdateByID` 用“数据库--编号”的单飞键。后者故意不把空数据库改写成默认库，否则 `update` 无法区分“来自外部的不带库上下文的编号查询”和“有明确库的内部刷新”。它同时全程持有 `fillMu.RLock`。这是因为单飞对象在回调返回之后、清理自己之前仍可能把结果交给加入者；若只保护回调里面的写回，后一个调用可能绕过刚清空的主表，直接拿到已失效的结果。

`update` 调 `describeCollection` 时通过 `newFillContext` 给这次补全加一个代理参数控制的超时。只有确实由这个超时触发的截止错误，`fillError` 才把它改写为服务不可用；协调者若在同一时刻返回了更具体的故障，保留后者，不把它吞成一个模糊的超时。`UpdateByName` 再把名称解析得到的集合或数据库不存在错误标记为输入错误；编号型路径保持系统错误的分类，以便内部重试循环仍能处理瞬时未找到。

### 写回：主表、名称、别名与旧身份

拿到描述后，`update` 以响应中的真实名称作为规范化位置，不能把调用者传进来的别名当集合真名。分区键隔离和查询模式从集合属性解析，完整模式由 `loadCollectionSchema` 重建读索引。旧版协调者按编号答复时可能省略数据库名，这样的响应能返回 `CollectionInfo`，但不会按名称加入缓存，避免猜一个库名后无法被对应数据库的失效覆盖。

写回时若发现同一个编号已有旧条目，且其库或名称与新返回不同，会删除旧名称提示——前提是该提示仍指向这个编号。随后把新条目放进主表、登记新名称，并只按响应声明的 `Aliases` 写别名提示，调用者输入的那个别名不会凭空成为声明。分区列表属于另一张表，集合元数据补全不必顺手把分区也查一遍；分区读取有自己的单飞和读取入口。

### 失效：把同一条目持有的东西一起摘掉

失效不只发生在删除集合。`InvalidateCollectionMetaCache` 是代理接收协调者要求清缓存消息的入口，按消息类型分流：删除、重命名、别名增改删走集合失效，并根据是否别名操作决定是否删除显式别名提示；装载和释放、修改集合与字段也清集合；建删分区的消息调用 `RemovePartition`；删库调用 `RemoveDatabase`；改库属性只清数据库条目，不扫描整个库的集合。

多目标失效由 `InvalidateCollectionMeta` 完成。它先在 `fillMu` 与 `mu` 两把锁下把请求中的名称、别名解析出的编号和请求携带的编号收集去重，再一起摘除。之所以先解析再淘汰，是因为第一个条目的名称与别名提示会在摘除时消失，若边摘边查，第二个仍由同一别名指出的目标可能找不到。`evictCollectionEntryLocked` 只移除仍指向该编号的提示，免得把同名重建后的新提示误删；同时摘掉该条目声明的别名与分区列表。若别名改指向时广播不携带旧目标编号，调用者还会使用 `RemoveAliasHolders` 扫描持有该别名的条目；这属于找不到旧目标时的兜底，不是每条消息都会扫全表。

### 分区：名称与列表共用一份表

分区缓存以集合编号的字符串为键，因为编号不复用，同名重建不会意外命中旧的格式表。`GetPartitionInfos` 和按名取分区都汇到这里，建分区或删分区后直接使该集合的分区表失效，集合与分区共用的失效路径也会摘掉对应分区。`parsePartitionsInfo` 建两张按名字查的表，启用分区键时还把逐个尾号解析成位置。格式错误的结果不按调用者的错处理，而是保留已有表并走未索引分支；来源结构和保护性判断比单纯把数组排序更严格。

### 按名字读与按编号读汇合到同一份主条目

调用者通常知道的是名字，后来交给后端路由的却是编号；也可能任务上下文只有编号。前者走名称或别名的提示链，后者直接从主表中取，写回后的两者共享同一个编号条目。`GetCollectionName` 负责回过来由编号取名称，`GetCollectionSchema` 只要模式，`GetCollectionInfo` 则可以一次给齐编号、数据库属性、通道与隔离选项。`ResolveCollectionAlias` 是授权入口常用的转发：缓存中已有条目就返回真实名称；未命中走 `GetCollectionInfo` 补全，由于新建条目本身登记响应声明的那批别名，下个请求不必为同一个名字再次发协调者查询。若服务明确回复集合或别名不存在，它把调用者的输入原样交还，留给后面的业务判断；其他故障则向上返回。这个行为与“解析失败就是权限成功”不同，它不抹掉未知名字，只避免授权阶段空等一次确定的未找到。

### 清理分区不会借整张集合表的关系来想当然

分区也会被装载、释放、修改或删除，这些消息在 `InvalidateCollectionMetaCache` 中按类型分流。创建或删除分区直接用名称、编号定位到具体记录，再去掉缓存里这份格式清单；如果这次操作还会改变集合主条目，调用 `stalePartitionCacheLocked` 就使它对应的分区列表一起失效。若一次分区操作后名称仍在，而具体记录没有正确清除，后面的读取可能继续对一个旧的分区编号路由；因此缓存并未把分区视为可以独立于集合随意修改的一份纯展示数据。分区表还与其他条目一样受 `fillMu` 保护，在分区查询尚未返回时不会发出提前删除的命令。

### 对数据库与字段属性的变更不能都扩大成全库清空

修改数据库属性只需令 `DatabaseInfo` 失效，集合本身仍可能有效，代码因此提供了 `RemoveDatabaseInfo`，而不是每次都用需要遍历集合的 `RemoveDatabase`。删除数据库则不同：它要让所有在该库内的集合条目都不再命中，且归属的规范名要一致，否则只删一个数据库级条目会留下可被名称找到的孤儿集合。集合的加字段或改字段，同样要由 `AlterCollection`、`AlterCollectionField` 等消息驱动其集合条目失效；如果系统需要一份含系统字段的写模式，`GetWriteSchema` 会向模式通道取当前写版本，不把这份缓存中的读快照强行改装成写接口。

## 一次操作里数据怎么变

假设集合 `orders` 暂时不在缓存里，一个按名称读 Schema 的请求到达。它在 `GetCollectionSchema` 里先查主表，得到未命中；随后进入按名称补全。单飞键只允许一个进行中的补全真正去协调者，其他同名请求在这段读锁下等待同一个结果。协调者返回的模式版本与 WAL 中的模式内容被组装成 `CollectionInfo`，主表加入该编号，名称提示指向它，模型中声明的别名也一起登记；此时这次请求才拿到缓存中的只读 Schema。

再假设管理员随后删除集合，协调者发出失效。到这之前若有一次补全已取到旧快照，它必须先写出、把结果交给等待者，然后才让失效拿到写锁；旧主条目及由它派生的名称、别名、分区随之被删掉。之后到达的请求重新查表会未命中；如果能再到协调者取得新描述，就建立新的条目；若集合已经不存在，描述本身返回错误，调用者得到失败而不是旧模式。

<figure class="wiki-viz" data-viz="milvus-metacache-fill-order" data-kind="step-machine" data-title="补全与失效推进：读锁内写回，排空后清表"></figure>

若是首次请求，补全期间其他同名请求在单飞结果上等待，它们不各自向协调者发一次 DescribeCollection。协调者与模式通道返回前读者拿到的是空占位或等待结果，而不是半建成的条目：名称提示与模式要么随主条目一起被写入，要么在未成功时根本不会出现。换为一次未命中后又发生并发写入的场景，增量不会由缓存替用户验证；写操作携带的字段清单与模式只用来做准入和路由所需的信息，最终能否提交由任务侧和数据面把关。

可把状态变化记成三笔。第一笔来自补全：一个带有明确来源与模式的条目进入主表，由它支撑下一次可以命中的读取；这本身不是后台对象已改变的证据。第二笔来自变更通知：主表里不再有对应编号，所有派生提示与局部清单也随之消失，下一次访问得到的是由协调者重新回答的结果。第三笔来自调用者：若已经拿到了旧的 `CollectionInfo`，即使表里的条目后来被删，这份对象仍然可读，删除不会把指针改写成另一个模式。要判断这次业务写入是否应在更新的版本上执行，就必须让它进入真正的提交路径。

<figure class="wiki-viz" data-viz="milvus-metacache-invalidation-diff" data-kind="state-diff" data-title="失效前后：旧提示不再指向活条目"></figure>

## 关键取舍

这份缓存选择了**进程内、不设 TTL 的显式失效**。落入缓存后不会按时间自动过期，所以它解决的是高频读的往返代价，不是读己之写的一致性保证。代价是失效必须由协调者的消息真正送到每个代理，并且代理必须把准消息作用到的条目。代码因此把边界从“缓存里字段多富”推进到三个方向：缓存读取是否可证明仍是该条目，消息驱动失效是否等正在进行的补全完成，以及失败情形下如何分类而不误报。

用 `fillMu` 而不是给每条写一个时间戳版本，是因为时间戳对未能返回请求时间的旧版本响应、以及别名解析写回都不够可靠。排空读锁的方式覆盖它们。代价是失效会短暂等待活跃补全，但补全设有独立超时，命中路径也不拿这把锁。缓存中保存的模式是可用于读写校验的已发布读快照，不把系统字段带进来；需要当前写模式时另取。这种拆分让不需要写语义的请求不背额外复杂度，也避免把关起门来的系统字段误当作调用者定义的结构。

## 边界与常见误解

- **名称带集合不等于缓存总是最新。** “名称带集合，所以缓存总是最新的”不成立。条目存在只表示它曾被读入，读前对身份的比较只能防住错名和旧名字提示，不能单凭本地状态知道后来的删除已经发生。再看失效的作用范围：它清的是元数据条目和由条目派生的提示，缓存不提供集群范围内所有节点已一致的最新视图。条目和打出的 `CollectionInfo` 指针离开锁后，一次失效可以立刻把表里的条目删掉；已经拿走这条读结果的请求仍按它做自己的工作，所以若业务要求对最新模式作判断，仍要在实际的数据面操作中核对。最后，本源码以 `fillMu` 的顺序保证替代了早期按集合维护版本下限的方案，不应把“查版本号变大再替换”当作现状。

- **命中计数不等于全局正确性评分。** 还有几种容易误读的边界。命中数字只表示这次按缓存取值的成功或未命中，不是所有请求的全局正确性评分；缓存条目里的 `UpdateTimestamp` 是保存的元数据，并不等于数据面写入的时间水位。这里的读视图是每个代理进程自己维护的，代理重连或事务性的元数据变更是否到达、何时到达，仍需看控制面的实际分发。数据库名也需归一化后参与校验，否则同一个空库和默认库之间可能出现错误命中。模式未改变但属性改变的情况，要靠响应中其它属性来体现，模式版本本身不作为“元数据绝对不变”的标记。最后，按编号描述若来自旧版本协调者且缺少数据库名，代码不猜测性入库，这是一致性优先于填满缓存的明确选择；容量统计在这类条目上会显得未命中频繁，不等于每次都发生了错误。

- **命中、变更与身份三件事别混说。** 一个请求虽然在传入编号上命中主表，也不能跳过该条目本来要求的名称与数据库核对，因为编号和名称可能已经被写进同一请求却分别指向不同身份。一次变更如果只清写者本进程或只改协调者，那些仍持旧值的读者不会因为“表已改”自动改变。不同数据库、不同真实名称与别名可以处在不同的一致性时刻，但不能把本地内存中的条目当成已对所有节点完成广播的证明。

当读到未命中时，存在名为不存在或只是尚未加载两种情况，`GetCollectionInfo` 有编号时会改走按编号补全，而没有编号时按名称补全；不能仅看一个零值编号就断定远端没有此集合。缓存中保存的模式经过过滤，不意味着数据库里没有系统字段；只为普通写入证明模式版本的来源，也只是元数据读取方式，不额外提供事务隔离。对这些概念的区分，比把每次命中都叫作一致读更贴近代码。

## 源码落点

- `internal/proxy/metacache/meta_cache.go`：`MetaCache`、`getCollection`、`update`、`updateWithSingleflight`、`loadCollectionSchema` 相关调用、`InvalidateCollectionMeta` 和 `evictCollectionEntryLocked` 是主实现。
- `internal/proxy/metacache/schema_cache.go`：`loadCollectionSchema` 与 `GetWriteSchema` 分离两种模式读取。
- `internal/proxy/meta_cache.go`：代理包内的别名 `Cache`、`MetaCache` 与 `initMetaCache` 导出入口。
- `internal/proxy/impl.go`：`InvalidateCollectionMetaCache` 依赖消息类型决定失效对象，并级联处理分片领导者缓存。

## 参考

- [meta_cache.go](https://github.com/milvus-io/milvus/blob/master/internal/proxy/metacache/meta_cache.go)，重点读 `MetaCache` 的注释、`getCollection`、`updateWithSingleflight` 与失效批处理。
- [Milvus：Proxy 包内的缓存导出](https://github.com/milvus-io/milvus/blob/master/internal/proxy/meta_cache.go)，模式补齐与写 Schema 的边界。
- [Proxy 请求失效入口](https://github.com/milvus-io/milvus/blob/master/internal/proxy/impl.go)，删除、重命名、别名和数据库变更如何落到不同失效入口。

## 与主核 / AI 的关系

对向量检索的上游应用，这一层让每次查询前的集合与模式检查留在代理进程，不必每次通过协调者；对数据库本体，它只是一个可丢弃的读视图，不承担模式存储、范围校验或可见性认证。代理拿到元数据只说明自己知道目标集合，真正的插入、污染或检索是否已对该快照生效，仍取决于数据面的写入时间和查询视图是否就绪。阅读这一章时，应把这里的“卸载一次访问”与“发布一次新状态”分开看待。
