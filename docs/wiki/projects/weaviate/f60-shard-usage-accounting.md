---
project: weaviate
feature: shard-usage-accounting
title: 分片用量统计：shard_usage 容量盘点与对象数口径
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/index_usage.go
    symbols: [UsageForIndex, usageForCollection, usageForShard, calculateLoadedShardUsage, calculateUnloadedShardUsage, splitObjectsBucketSize, emptyShardUsageWithNameAndActivity, vectorUsages]
  - path: adapters/repos/db/shard_usage/usage.go
    symbols: [CalculateUnloadedObjectsMetrics, CalculateUnloadedVectorsMetrics, CalculateUnloadedIndicesSize, CalculateNonLSMStorage, nonLSMStorage, CalculateUnloadedDimensionsUsage, CalculateUnloadedDimensionsUsageAll, ScanTargetVectorDimensions, SaveComputedUsageData, LoadComputedUsageData, RemoveComputedUsageDataForUnloadedShard, VectorConfigsFingerprint, computedUsageGenerations]
  - path: cluster/usage/types/types.go
    symbols: [UsageDisk, UsageDiskVersion, ShardUsage, CollectionUsage, Report, VectorUsage, Dimensionality, CollectionsUsage]
  - path: cluster/usage/service.go
    symbols: [Service, service, Usage, SetShardConcurrency, DefaultShardConcurrency]
  - path: adapters/repos/db/shard.go
    symbols: [ObjectCount, ObjectCountAsync, ObjectStorageSize, VectorStorageUsage]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Count, CountAsync, CountApproximate, countFromCV]
  - path: adapters/repos/db/rebalance_draft_provider.go
    symbols: [rebalanceDraftSizer, rebalanceDraft, draftShardConcurrency, draftHeartbeatInterval, UsageForIndex]
---

# 分片用量统计：shard_usage 容量盘点与对象数口径

## 先讲个场景

晚上十点，运营同学想回答三个普通问题：哪个租户最占磁盘，多少空间是向量而不是原文，能不能把最胖的那个分片搬走。服务的节点没有为此注册任何统计插件，也没有一份实时累加的账单。收到请求之后，节点先按各集合逐片走一遍：热分片从内存里取桶计数，冷分片和懒加载未命中的分片直接读磁盘上的段文件，逐项加出对象、原文字节、向量字节与索引字节，最后拼成每片一份用量记录。若一个分片正处在卸载途中，它暂时不在报告里；若一个分片几天没被访问，它上次算出的记录被当作缓存读出来，省掉再次扫盘。

这一页要讲清的是这份“账”从哪里来：报告的结构长什么样，为什么叫 shard_usage 的代码既算活分片也算死分片，哪些字段是量出来的、哪些是模型推出来的，缓存什么时候还能信，以及为什么同一分片的生产对象数会少掉刚写进内存的那一部分。

<figure class="wiki-viz" data-viz="weaviate-shard-usage-rollup" data-kind="collection-state" data-title="各分片用量汇总到 Collection 报告"></figure>

## 一句话职责

`adapters/repos/db/index_usage.go` 把每个本机分片折算成一份 `types.ShardUsage`（对象数、原文/向量/索引/整片字节、命名向量明细），集合层用 `Index.usageForCollection` 汇总为 `CollectionUsage`，节点层由 `cluster/usage/service.go` 的 `Service.Usage` 拼成 `Report`；`adapters/repos/db/shard_usage/usage.go` 提供不加载分片的磁盘测量与冷分片用量缓存。

## 机制是什么

### 它解决什么

**第一，不为了盘账而把冷分片重新加载进来。** 多租户下绝大多数租户是冷的，一次节点盘点若把每片都载入内存，光打开 HNSW 图就可能把内存打满。`calculateUnloadedShardUsage` 直接在文件系统层面统计目录与段文件，只短暂打开 dimensions 桶做顺序扫描，不触发整个分片的生命周期转换。调用顺序是固定的：`UsageForIndex` 拿 `shardReadSem` 许可、`usageForShard` 在分片创建锁的读锁下判断热冷，再分别走 `calculateLoadedShardUsage` 或 `calculateUnloadedShardUsage`。

**第二，给出能横向比较的字节拆分。** 报告把一片的占用切成 `ObjectsStorageBytes`、`VectorStorageBytes`、`IndexStorageBytes`，并给出不做拆分扣减的 `FullShardStorageBytes`。前三项让人知道钱花在原文、向量还是倒排索引上；整片字节给容量和搬迁决策用。对象桶里其实混着未压缩的向量副本，所以只量总量还不够，`splitObjectsBucketSize` 才要把维度桶估算出的向量字节从对象桶里扣出来。

**第三，让一个分片的一次冷读取可以复用。** 同一冷租户若每秒被盘点一次，每次都重扫段文件与 dimensions 桶并不划算。冷路径算出结果后写一份 `UsageDisk` 到该分片目录，规定下一个请求直接读它；版本号 `UsageDiskVersion` 与 `VectorConfigsFingerprint` 决定这份记录是否仍然描述当前代码与当前向量配置。失效需要主动失效：`RemoveComputedUsageDataForUnloadedShard` 在清理开始前把该片的失效代数加一。`shard_init.go` 的初始化入口调用它，懒加载分片在 `dropUnloadedVectorIndex` 里删除文件后也调用它，因为维度行可以迟到删除而同名向量一旦重建，配置指纹可能不再区分新旧。

### 它不解决什么

`Usage` 不负责把各节点报告加在一起，它返回的是本机视角的 `Report`：`Node` 是本机名，`Collections` 只包含本机持有的分片，`UniqueShardCount` 是处理过的本机分片数。也不负责租户迁移或卸载决策本身：卸载路径不会调用这份统计；工作量重平衡草稿构造时以 `exactObjectCount=false` 调用 `UsageForIndex` 取 `FullShardStorageBytes` 作为 `RebalanceShardSize.Bytes`。对象数默认口径不是强一致的：生产路径取异步计数（详见后文）。

### 上下游是谁

- 报告结构与常量：`cluster/usage/types/types.go` 的 `Report`、`CollectionUsage`、`ShardUsage`、`VectorUsage`、`Dimensionality`。
- 节点级编排：`cluster/usage/service.go` 的 `NewService`、`SetShardConcurrency`；并发许可在多集合间共享，默认 `DefaultShardConcurrency` 为 1。
- 集合与本机分片枚举：`usageForCollection` 用 `i.schemaReader.Read` 遍历 `sharding.State` 的 `Physical` 并过滤 `IsLocalShard`。
- 分片内入口：`adapters/repos/db/shard.go` 的 `ObjectCount`、`ObjectCountAsync`、`ObjectStorageSize`、`VectorStorageUsage`。
- 桶级计数：`adapters/repos/db/lsmkv/bucket.go` 的 `Count`、`CountAsync`、`CountApproximate`。
- 消费者：重平衡草稿的 `rebalanceDraftSizer` 接口，由 `rebalance_draft_provider.go` 以 `draftShardConcurrency` 为 4 的并发限额调用 `UsageForIndex`。

## 数据结构长什么样

### 三层嵌套：Report 到 CollectionUsage 到 ShardUsage

`types.Report` 是节点级根对象：`Version`、`Node`、`Collections`（`CollectionsUsage` 切片）、`Backups`、`GoMemLimit`，以及 `json:"-"` 不外传的 `CollectingTime`。`CollectionUsage` 只有四个字段：`Name`、`ReplicationFactor`、`UniqueShardCount` 与 `Shards`。它没有集合总字节字段，想算总量必须把 `Shards` 里的每一项相加。`UniqueShardCount` 来自 `processed` 原子计数，是成功返回非空的分片数；过渡态返回 nil 的不计入。

`types.ShardUsage` 是最厚的一层：`Name`、`Status`（小写活动状态，如 active/inactive）、`LazyUnloaded`（懒加载器存在但当前未载入时为 true）、`ObjectsCount`（有 json 标签但无 omitempty，空报告时也输出 0），以及四个 `uint64` 字节字段 `ObjectsStorageBytes`、`VectorStorageBytes`、`IndexStorageBytes`、`FullShardStorageBytes`，最后 `NamedVectors` 是 `VectorsUsage`。`VectorUsage` 进一步带 `Name`、`VectorIndexType`、`IsDynamic`、`Compression`、`VectorCompressionRatio`、`Bits`、`Dimensionalities` 与 `MultiVectorConfig`；`Dimensionality` 只有 `Dimensions` 与 `Count` 两个整数。三组切片类型都实现了 `sort.Interface`，按 `Name` 排序，nil 排最前。

### 冷分片缓存文件：UsageDisk

`UsageDisk` 是保存到分片目录的 JSON 外壳：`Version` 对齐 `UsageDiskVersion`（当前为 2）、`ShardUsage` 是指向完整分片记录的指针、`VectorConfigsFingerprint` 是向量配置的 SHA-256 十六进制串。文件没有存放在集中的缓存目录，而是 `usageTmpFileName` 定义的 `usage.json.tmp`，位于 `<index>/<shard>/` 下。名字带 tmp 后缀但它是持久化记录，不是写入中途的半成品。`LoadComputedUsageData` 拒绝版本不符（返回 `ErrUsageVersionMismatch`）、拒绝 `ShardUsage` 为空。

### 内存中的失效代数

`computedUsageGenerations` 是按文件路径索引的 `sync.Map`，值为 `*atomic.Uint64`。扫描开始前用 `ComputedUsageGeneration` 取当前代数，保存时 `SaveComputedUsageData` 在写文件之后比对：代数变了就删掉刚写的文件并报告未保存。`ForgetComputedUsageGeneration` 在分片删除时清掉对应键，避免租户反复创建导致进程内条目只增不减。

### 字段之间的推导关系

读这份结构图要记住几条不变量。其一，`FullShardStorageBytes` 直接等于对象桶原始大小、向量目录、索引目录、提交日志与其它非 LSM 目录之和，不做任何对象向量的内部扣减；而 `ObjectsStorageBytes + VectorStorageBytes + IndexStorageBytes` 里，对象字节已被拆过，向量字节额外包含了 dimensions 桶模型出的未压缩份与提交日志，因此部分项之和不必整齐等于整片字节，各字段服务不同粒度的看账。其二，`ObjectsCount` 是整数对象数，而向量维度的 `Count` 是携带该向量的对象数，命名向量可无数据，此时 `trackedDimensionalities` 返回空而不报一个维度为零的假条目。其三，`Status` 与 `LazyUnloaded` 不是盘上缓存的一部分，它们由盘点当刻分片是否在 `i.shards` 中、懒加载器是否已载入决定。其四，空记录 `emptyShardUsageWithNameAndActivity` 只填名字、状态、懒标记与零计数，其余字节字段保持 Go 零值，深层命名向量为空切片。

<figure class="wiki-viz" data-viz="weaviate-shard-usage-storage-bytes" data-kind="curve-plot" data-title="对象桶字节估算随维度的线性拆分"></figure>

## 怎么实现的

### 集合层：收拢本机分片并限并发

`DB.UsageForIndex` 先在 `db.indexLock.RLock` 下查 `db.indices`，找到之后拿住 `index.dropIndex.RLock`，再用 `cancelOnCloseRequested` 派生上下文。集合正在被删除导致的 `errIndexDropped` 被吞成空结果；由节点关闭造成的扫描中止不被吞。`usageForCollection` 构造回调只收集 `IsLocalShard(shardName)` 为真的分片名，然后对每个名字先 `shardReadSem.Acquire` 再 `eg.Go`，goroutine 数量因此不超过许可数。结果在覆盖 `mu` 的闭包里追加到 `collectionUsage.Shards`，结束时 `processed.Load()` 写入 `UniqueShardCount` 并 `sort.Sort`。处理数每到 1000 片打一条 Debug 日志。

### 分片层：热、冷、懒三岔与过渡态跳过

`usageForShard` 持 `shardCreateLocks.RLock(shardName)`。从 `i.shards.Load(shardName)` 是否为空推出本地状态 active 或 inactive。若 `tenantDirExists` 为假，直接返回 `emptyShardUsageWithNameAndActivity` 构造的全零记录，同时保留 lazy 未载入标记。随后：active 且是 `asLazyLoadShard` 时，`blockLoading` 阻止统计过程中被载入，`currentShard()` 非空走热路径，否则走冷路径；非懒的 active 走热路径；inactive 与 cold 走冷路径。`FROZEN`、`OFFLOADING`、`OFFLOADED`、`ONLOADING`、`UNFREEZING`、`FREEZING` 返回 nil 被跳过。计算返回 `fs.ErrNotExist` 时记录 Warning 并以零用量占位；最后 `Status`、`LazyUnloaded` 被覆写到结果上，因为它们描述当前状态而不是盘上文件。

### 热分片：对象数两根路径与 vectors 目录顺带读维度

`calculateLoadedShardUsage` 第一步 `shard.ObjectStorageSize`——它其实也调 `CalculateUnloadedObjectsMetrics` 且 `includeCount=false`，只累加对象桶所有文件大小。对象数按 `exactCount`：true 调 `shard.ObjectCount` 得到 `b.Count(ctx)`；false 调 `shard.ObjectCountAsync` 得到 `b.CountAsync()`。`Count` 先 `GetConsistentView`，Replace 策略才允许，然后 `countFromCV` 累加 memtable 净增量与 `disk.countWithSegmentList`；`CountAsync` 就是 `b.disk.count()`，注释明确忽略当前 memtable、便宜且最终一致。`VectorStorageUsage` 在算出向量目录大小同时遍历每个向量索引，从 dimensions 桶读 `calcTargetVectorDimensions`，给出 `Count × Dimensions × 4` 的未压缩字节。`CalculateNonLSMStorage` 返回提交日志与其它非 LSM 目录两类字节；`splitObjectsBucketSize` 扣减后组装 `ShardUsage`。`vectorUsages` 对 dynamic 索引取 `UnderlyingIndex().String()` 作为实际类型，缺失配置则从报告省略。

### 字节口径的具体来源

`CalculateUnloadedVectorsMetrics` 只统计名字以 `vector`、HFresh postings 或 HFresh shared 开头的子目录，并记录以压缩桶前缀开头的目录各自大小供 `QuantizedVectorsExist` 判断。`CalculateUnloadedIndicesSize` 统计 dimensions、属性桶与嵌套属性桶。`nonLSMStorage` 对分片根文件跳过 `usage.json.tmp`，遍历根下除 lsm 之外的目录，把后缀为 `commitlog.d` 或 `snapshot.d` 的（含 `.hfresh.d` 里的子目录）归入提交日志一类。`CalculateUnloadedObjectsMetrics` 只扫对象桶目录；需要计数时对 `.cna` 调 `ReadCountNetAdditionsFile`、对 `.metadata` 调 `ReadObjectCountFromMetadataFile`，其他文件只算大小。

### 冷分片：先信缓存，再算并尝试保存

`calculateUnloadedShardUsage` 先看 `ComputedUsageDataExists`；读出的版本和指纹都匹配就返回 `saved.ShardUsage`。否则先取 `ComputedUsageGeneration`，再列出 lsm 子目录，依次算对象、向量、索引与非 LSM。尺寸都算完后 `CalculateUnloadedDimensionsUsageAll` 对 dimensions 桶只开一次，按目标向量名加小端 uint32 维度的键扫描所有行；原始统计 `Raw` 用于字节模型，`Reported` 在 MUVERA 开启时换为编码后维度。`UnloadedStorageIDs` 读不成功或锁被持有则 `cacheable` 为假，只返回本次读数不写缓存。

### 缓存生命周期与失效

没有绑定向量配置时，旧 `UsageDisk` 里的向量清单会一直描述被删掉的索引；没有格式版本时，改变计量含义后旧文件会继续被冷分片提供。因此读侧同时校验 `Version` 与 `VectorConfigsFingerprint`，指纹来自过滤掉 dropped 向量后的 `activeVectorConfigs` 经 `json.Marshal` 再 SHA-256。写侧不能只在保存前检查代数：失效可能恰好发生在扫描期间、文件还不存在，所以 `SaveComputedUsageData` 先写再检查。缓存的 `ShardUsage` 不带租户状态，`usageForShard` 返回前再写当前 `Status` 与 `LazyUnloaded`。

### 维度的独立读取与独立回收

`ScanTargetVectorDimensions` 只接受 `StrategyMapCollection` 与 `StrategyRoaringSet`。两种桶分别以 `len(v)` 或 `v.GetCardinality()` 作为该行对象数。普通向量只需找到首条同时维度、计数非零的行即可停；`encodedDimensions > 0` 时要扫完整个前缀并累加计数，再以固定编码维度上报。`CalculateUnloadedDimensionsUsage` 在锁里 `openUnloadedDimensionsBucket`，用无操作周期管理器与顺序访问提示打开，并在独立上下文关闭以正确释放 `GlobalBucketRegistry` 占用。`RemoveTargetVectorDimensions` 先收集全部待删行键并关闭游标，再删内容；僵尸位图按 10000 条一批移除。

### 分片尺寸的拆分、封顶与报告排序

对象桶字节若小于维度模型推得的向量份，`splitObjectsBucketSize` 记一条 Warning，返回 `withoutVectors=0` 且 `vectors` 为对象桶全部大小，避免无符号减法回绕。冷路径沿用 `scan.Raw.Count * scan.Raw.Dimensions * 4`，并明确注释磁盘计量对多向量只有一条维度行，会低估 token 数不同的多向量。`vectorUsages` 里动态索引的 `IsDynamic` 为真、`VectorIndexType` 写实际底层类型；冷路径由 `UnloadedStorageIDs` 和 `UPgradedOnDisk` 判断是 flat 还是 hnsw。最终 `usageForCollection` 按 `ShardUsage.Name` 排序，`Service.Usage` 汇总本机各集合后按集合名排序。

### 报告里的其它字段

`Service.Usage` 还从已启用备份后端列出成功备份，逐个匹配本节点 `PreCompressionSizeBytes` 换算 GiB 写进 `Backups`；`debug.SetMemoryLimit(-1)` 得到当前内存软限制写进 `GoMemLimit`。`exactObjectCount` 在服务代码注释中被说明主要用于 debug API 测试，生产设为 false。这些字段与分片自身字节分属不同来源：备份大小是备份清单里的节点值，不是本页冷分片模型。

## 一次操作里数据怎么变

设想一个租户分片从热使用中进入盘点。场景一，热分片连续写入后触发 `/debug/usage` 之类精确盘点：`ObjectCount` 调用 `b.Count`，`GetConsistentView` 固定 Active、Flushing 与 Disk 三层快照，`memtableNetCount` 按 `upsertKeys` 逐个键确认是否存在（有墓碑不算），再加上 `disk.countWithSegmentList`；同一时刻生产路径的 `CountAsync` 仍只读盘上段。两者可能差一批尚未刷盘的对象。如果把同一个对象更新两次而两次都在内存，精确计数看的是净新增而不是写入次数；删除对象写入墓碑后净增量下降，因此删除让精确计数立即减少，异步计数要等该段与带新计数的边样文件一起刷出才体现。场景二，分片进入 inactive 后恢复：第一次冷盘点找不到缓存，读取对象桶里各段边车文件求和，扫描 dimensions 桶得到每个目标向量维度与对象数，按前缀汇总各类目录字节，得到 `UsageDisk` 后用 `SaveComputedUsageData` 写入。此后只要指纹和版本匹配，再盘点就返回文件里的值，不改文件内容。还有一条旁路：分片被人访问，懒加载器把冷分片载入内存；此后同一片盘点走热路径，对象数改读一致视图里的内存表净增量计数，向量维度改由索引枚举出的维度桶结果与实时索引的压缩统计给出，同时 `Status` 与 `LazyUnloaded` 覆写为当下状态。若管理员删除一个目标向量（或某片被重新初始化）：`shard_init.go` 或 `shard_lazyloader.go` 的 `dropUnloadedVectorIndex` 调用 `RemoveComputedUsageDataForUnloadedShard` 让代数加一；独立的维度清理入口 `RemoveTargetVectorDimensions` 用游标收齐行键后分批删行。若盘点已经开始，扫描要么在读取时看到代数已变而不保存，要么在写文件后的比对中失败，刚写的文件被删，不会把旧读数留给下次请求。最后一个观察点是空白分片：刚从内存在载入但目录尚不存在，报告直接返回零值记录，不尝试读桶；这时如果它是懒加载器创建却尚未真正载入，仍然标成活动状态并用懒未载入标记解释为什么没有内存数据。

<figure class="wiki-viz" data-viz="weaviate-shard-usage-reconcile" data-kind="state-diff" data-title="计数口径与实际桶占用对账"></figure>

## 关键取舍

- **便宜计数对精确计数。** 默认 `CountAsync` 只数已刷盘段，省掉遍历 memtable 键的开销；精确计数 `Count` 会把 memtable 净增量纳入，但代码自己注释了它对每个 upsert key 近乎做一次存在性检查，成本高。容量估算、监控可以接受暂差，外部对账要显式请求精确值。
- **逐片完整 vs 可缓存。** 不写缓存则每次正确但耗 I/O；写缓存把冷分片变成一次文件 JSON 读取，代价是必须有版本、指纹、代数这套失效规则。
- **默认串行。** `DefaultShardConcurrency` 为 1，一个节点的盘点同一时刻只处理一个分片读者；多集合共享信号量让空闲许可可被其它集合使用。提高并发会让冷分片扫描同时读多份桶，`SetShardConcurrency` 可调但小于 1 会被夹成 1。
- **估算拆分而非逐字节归属。** 对象桶只知道自己总共多少字节，真正向量文件大小另量；对象与向量的拆分来自 `Count × Dimensions × 4` 的模型而非逐对象扫描，省时间但模型可能与实际不一致。

## 边界与常见误解

- **第一处误会：用量统计实时计入刚写入内存的对象。** 默认路径是 `ObjectCountAsync` → `CountAsync` → `disk.count()`，注释明确忽略当前 memtable；`exactObjectCount=true` 才走包含 memtable 的 `Count`。
- **第二处误会：容量数字是抽样估算。** 对象桶、向量目录、索引目录的字节数都是对目录内文件测量值的求和；`usage.json.tmp` 自身被主动排除以免冷热读数不同；`CountApproximate` 在桶里存在但用量路径未采用，只有对象与向量的拆分依赖维度模型。
- **第三处误会：多向量字节也逐字节量出。** 源码注释承认磁盘计量按一条原始维度行推算，可能低估 token 数不同的多向量，字节是近似。
- **第四处误会：报告包括集群所有节点。** `Report.Node` 是本机名、集合只列本机分片，集群总量需聚合各节点报告。
- **第五处误会：冷缓存失效是自动的。** 版本和指纹能拒绝不匹配的旧文件，但某片的数据本身改变（如卸载转冷或重新初始化）依赖 `shard_init.go`、`shard_lazyloader.go` 等路径显式清理缓存并增加代数；指纹只覆盖向量配置，不覆盖数据内容。
- **第六处误会：过渡态或缺失文件一定失败。** 冻结、卸载中等状态被跳过不进报告；文件中途消失被记为零用量 Warning；但除 `ErrNotExist` 以外的读错会让整份报告返回错误而非部分数据。

## 源码落点

- `adapters/repos/db/index_usage.go`：`UsageForIndex`、`usageForCollection`、`usageForShard`、`calculateLoadedShardUsage`、`calculateUnloadedShardUsage`、`splitObjectsBucketSize`。
- `adapters/repos/db/shard_usage/usage.go`：`CalculateUnloadedObjectsMetrics`、`CalculateUnloadedVectorsMetrics`、`CalculateUnloadedIndicesSize`、`CalculateNonLSMStorage`、`SaveComputedUsageData`、`LoadComputedUsageData`、`VectorConfigsFingerprint`。
- `cluster/usage/types/types.go`：`Report`、`CollectionUsage`、`ShardUsage`、`UsageDisk`。
- `cluster/usage/service.go`：`Service.Usage`、`SetShardConcurrency`。
- `adapters/repos/db/shard.go`、`adapters/repos/db/lsmkv/bucket.go`：对象数与对象桶字节。
- `adapters/repos/db/rebalance_draft_provider.go`：以整片字节作为重平衡草稿输入的消费者。

## 参考

- Weaviate 源码 [adapters/repos/db/index_usage.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/index_usage.go)
- Weaviate 源码 [adapters/repos/db/shard_usage/usage.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_usage/usage.go)
- Weaviate 源码 [cluster/usage/service.go](https://github.com/weaviate/weaviate/blob/main/cluster/usage/service.go)

## 与主核 / AI 的关系

对需要按知识库或租户做成本归因的 RAG 系统，这份用量报告是把“存了多少向量、原文与索引各占多少”落到磁盘字节上的最小观测面：对 agent 写容量告警或迁移策略时，应区分最终一致的对象数与实测字节，对多向量场景不要按单向量斜率外推。主核若要做配额或冷热分层，可借鉴其“冷数据只读文件不载入内存、缓存带版本与配置指纹、失效用代数防并发写回”的三件套；但 Weaviate 报告是点查快照，不维护实时增量，需要持续配额计费时仍需额外的计量路径。
