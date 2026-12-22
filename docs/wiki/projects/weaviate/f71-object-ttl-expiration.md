---
project: weaviate
feature: object-ttl-expiration
title: 对象 TTL 过期：类级规则、查询过滤与分批墓碑删除
page_type: feature
schema_version: 2
refs:
  - path: entities/models/object_ttl_config.go
    symbols: [ObjectTTLConfig, DefaultTTL, DeleteOn, Enabled, FilterExpiredObjects]
  - path: adapters/repos/db/ttl/config.go
    symbols: [ValidateObjectTTLConfig, IsTtlEnabled, IsTtlConfigChanged, minDefaultTtl]
  - path: usecases/object_ttl/object_ttl.go
    symbols: [Coordinator, objectTTLAndVersion, Start, triggerDeletionObjectsExpiredLocalNode, triggerDeletionObjectsExpiredRemoteNode, extractTtlDataFromCollection, LocalStatus, SetRunning, Abort, Finish]
  - path: usecases/cron/gocron.go
    symbols: [cronsObjectsTTL, newCronsObjectsTTL, Init, objectsTTLJobName]
  - path: adapters/handlers/rest/clusterapi/object_ttl.go
    symbols: [ObjectTTL, incomingDelete, incomingAbort]
  - path: adapters/repos/db/crud.go
    symbols: [DeleteExpiredObjects]
  - path: adapters/repos/db/index_objects_ttl.go
    symbols: [IncomingDeleteObjectsExpired, incomingDeleteObjectsExpired, incomingDeleteObjectsExpiredUuids, findUUIDsForExpiredObjects, tenantTTLLoop, deleteFromShards, ttlPauseAfterBatch]
  - path: adapters/repos/db/shard_write_delete.go
    symbols: [DeleteObject, deleteObject, cleanupInvertedIndexOnDelete]
  - path: adapters/repos/db/shard_write_batch_delete.go
    symbols: [DeleteObjectBatch, deleteObjectsBatcher, flushWALs]
  - path: adapters/repos/db/index.go
    symbols: [batchDeleteObjects]
  - path: usecases/traverser/explorer.go
    symbols: [keepObjectsWithTTL]
---

# 对象 TTL 过期：类级规则、查询过滤与分批墓碑删除

## 先讲个场景

用户画像集合中有一条两小时有效的临时偏好，另一条是长期保存的档案。现在想“超过有效期后就忘掉这条临时记忆”，但并不希望为每一条记录配一个延时任务，也不能把它当成一份旧知识只在更新时间之后由检索层面忽略。Weaviate 把 `ObjectTTLConfig` 挂在集合上，按选择的时间字段和默认生存时长计算到期；后台定时挑选过期 UUID，再走已有的批删和墓碑机制。两个对象即使在同一集合，依各自时间字段也可能一个已到期、一个继续存在。

这里有三张不同的时间表：定时器决定什么时候开始一轮清扫；业务日期决定哪些对象合格；查询传入的搜索时间与过滤器决定当下是否可见。三者时间可以领先或落后彼此，所以理解这个功能时要先问“谁在什么时候决定”，而不是把到期那瞬间想成所有副本立即抹掉了某个文件。

<figure class="wiki-viz" data-viz="weaviate-ttl-clock-cutoff" data-kind="timeline-gantt" data-title="TTL 判定轴：回退得到阈值，再比较可供扫描的日期"></figure>

## 一句话职责

类级 TTL 设置 `Enabled`、`DefaultTTL`、`DeleteOn` 与可选的 `FilterExpiredObjects`。`usecases/object_ttl` 的 `Coordinator` 在时钟触发后把当前阈值、删除标记时间和启用规则传给节点，`Index.incomingDeleteObjectsExpired` 按分片挑到期的 UUID，`batchDeleteObjects` 删除对象。检索的 `keepObjectsWithTTL` 与这条删除管线分离，既非所有读取都强制过滤，也非删除执行前才由查询单独计时。

## 机制是什么

### 声明的是类规则，比较的是各对象的字段

当前模型里 `DefaultTTL` 是秒数，`DeleteOn` 是字段名，`Enabled` 是统一开关。文档把 `deleteOn` 搭配的时间属性当作对象观察日期，再按这条默认值判断。后台 `extractTtlDataFromCollection` 计算 `ttlThreshold = ttlTime.Add(-time.Second * time.Duration(ttlConfig.DefaultTTL))`，分片构造 `OperatorLessThanEqual` 的本地日期过滤器。早于或恰好等于阈值的字段变为待删，不是“现在距最近一次访问多久”的服务端闲置计时。

`DeleteOn` 可以选内部创建时间、最后更新时间，也可选自定义日期属性。创建内部时间作为基准时不要求用户每次手工写入；自定义属性则要满足数据校验，并且属于一个未启用 TTL 的类仍可按普通日期保存，这是配置与存储的不同层面。没有单独的 HTTP TTL 请求只改这个对象而不改其业务时间：本功能在集合层工作，所谓“对象级过期”是结果按每条记录的日期彼此不同，不是每条记录有独立策略结构。

### 修改配置有前置条件，不是后台自行猜字段

`ValidateObjectTTLConfig` 要求 `DeleteOn` 非空、存在且是日期类型；自定义属性须显式启用可过滤或范围过滤之一。用内部创建/更新时间时要求 `InvertedIndexConfig.IndexTimestamps`；新增类可以在该路径补设，更新类缺时返回错误。内部时间基准的最小 TTL 默认一分钟，也可以用 `OBJECTS_TTL_MINIMUM_DEFAULT_TTL` 指定最低值；`DefaultTTL` 的单位是秒，不能把这个值当成毫秒。自定义属性走独立校验，代码不会对它套用内部时间分支的同样 TTL 下限；对零或负值，不能套用内建时间分支的结论，实际保留取决于是否有合法业务日期和比较结果。

启用时要求配置了删除频率，空频率会被拒绝。更新接口对 TTL 设定发生变化的请求另外检查集合数据的 `DELETE` 权限，不只是改元数据的 `UPDATE` 权限。这符合“把生存规则改为会删业务数据”的后果。读取库里已经持久化的配置与允许新配置是两步；规模、索引与权限问题并不靠轮询恢复正常。

### 过滤是独立的读侧决定

`keepObjectsWithTTL` 在使用非零 `searchStartTime` 时，要求 TTL 已启用且 `FilterExpiredObjects` 为真。它直接看 `DeleteOn` 对应字段，计算 `expirationTime.Add(DefaultTTL)` 是否在搜索时间之后，决定对象是否还可构成结果。缺失自定义日期时读侧返回保留，不使用当前时间凭空补一个值。代码有专门对零搜索时间的早退，不能假定每个调用者都执行过期过滤。

这个可选项与后台删除不等价。开启过滤可以用来隐藏到期结果，同时周期任务仍可实际删除；关掉过滤即便到了业务日期，读侧仍可能返回一条正等待后台清扫的记录。表里出现的删除标记来自写路径，不会仅由某个查询者的一次数字比较自动写入。

<figure class="wiki-viz" data-viz="weaviate-ttl-filter-branches" data-kind="flow-chart" data-title="查询过滤：时钟、开关和业务日期分别决定什么"></figure>

## 数据结构长什么样

### 类配置、扫描谓词与本轮时钟

`ObjectTTLConfig` 是挂在类上的小结构，字段包含 `DefaultTTL`（秒）、`DeleteOn`（字段名）、`Enabled`、`FilterExpiredObjects`。校验会清理 `DeleteOn` 首尾空白；变更比较纳入四个字段，避免只改了过滤开关时误认为没有 TTL 变化。它不包含某个对象自己的剩余秒数，也没有单独的 cron 表达式。每个集合共享同一条类定义，对象日期不同就被同一个计算出来的判定分开。

分片扫描只传 `deleteOnPropName`、`ttlThreshold`、`deletionTime` 和 `schemaVersion` 等。`ttlTime` 是这一轮协调时取到的基准，删除时间另记，后续批删时用作对象墓碑的比较时间。调度一次可能跨过数个自己设定的时间点，观察者不能把批处理调用交付时间自动代替本轮基准，也不能把每个遍历到该记录的瞬间当作规则写入的到期时间。

`LocalStatus` 是执行节点保存的正在运行标志和可取消的上下文；`SetRunning` 用互斥保护认领单个槽，`Abort` 取消因 `ErrAborted`，`Finish` 取消因 `ErrFinished` 并释放。处于取消途中不会马上宣布槽为空，必须等工作最终退出，因为处理路径在批次、暂停或等待中才观察到取消。`Coordinator` 还有本地 CAS 标记、集群节点解析接口、HTTP 客户端和 `objectTTLLastNode`，用于组织远程执行。它不像一张每条任务的逐对象状态表对每个 UUID 记账。

### 分片上的批次、结果计数与租户

一个 `ttlTenantsManager` 能给租户查询状态并延迟停活；`tenantTTLLoop` 记录类、租户、是否自动激活以及查找 UUID 和批删两个闭包。它按批次前进，`filed` 避免一个租户在一次清扫内反复记同一轮错误。非多租户路径用 `shards2uuids` 汇总分片到期 UUID，并把 `dropped` 与 `filed` 用来避免没有可行进展的分片被本轮反复无谓重选。被用完额度或失败的批，不保证所有到期对象本轮一定已删除。

`batchDeleteObjects` 接受以分片或租户为键的 UUID 表，产出 `BatchSimpleObjects` 的结果数组，每个条目含 UUID 与对应的 `Err`。`incomingDeleteObjectsExpiredUuids` 用无错的条目推进删除计数，并把错误限定在汇总串，不会把整批已删除对象都当作失败。检查 UID 时应看本批结果和独立调度状态，不能仅凭批次调用走到了末尾断言所有对象都已经消失。

### 权限与代价至少有读、删两层

批量扫描方法收到累计阈值后使用日期叶子生成内部本地过滤；它落到的 `batchDeleteObjects` 又根据分片有没有多个可写副本，决定调 `replicator.DeleteObjects` 或本地/远程分片入口。最终可进入 `Shard.DeleteObjectBatch`，每个 UUID 生成对应结果，完成后再刷各类 WAL。没有为 TTL 对象另创建一种保留对象字节的专用表：其可见性与合并回收仍沿用主核删除和墓碑的规则。

## 怎么实现的

### 定时入口：一次协调覆盖多个集合

[object TTL 的 Cron 注册](https://github.com/weaviate/weaviate/blob/main/usecases/cron/gocron.go) 把 `cronsObjectsTTL` 配置成动态读取 `ObjectsTTLDeleteSchedule` 的任务；空字符串代表关闭，不填默认表达式。`Init` 给出调度触发时调用 `Coordinator.Start` 的闭包，使用本次开始的 `started` 同时作 `ttlTime` 和 `deletionTime`。`Start` 自身没有领导仲裁；Cron 侧的 `tickGate` 用来把调度限制在合适节点，不能在普通直接调用时假定已隐含全局选主。

`Start` 用 CAS 保护进行中的一轮，始终在返回前清标记。它取 schema 中启用的集合和版本，移除命名空间未激活的类；即便有一个全局执行者，目标执行节点仍可能是集群另一成员。`targetOwnNode` 为真或只有本地候选时本地处理；否则从非本地节点中选一个，单节点时直接选中，多个候选时随机，未选择时走本地。`extractTtlDataFromCollection` 在每一情况下算出本轮要发给该节点的类阈值；非启用项在选择前就已退出。

### 远程派发：用节点状态防止同站点同时清扫

`triggerDeletionObjectsExpiredRemoteNode` 路径中存在 `objectTTLLastNode`，若有历史选中节点，先通过 `/cluster/object_ttl/status` 看其是否仍有一个删除运行；错误只记日志，处理继续，真正仍在进行时返回跳过这一轮。随后把类名、版本、字段、`TtlMilli` 与 `DelMilli` 调成 `ObjectsExpiredPayload`，`StartRemoteDelete` 用 POST 发给选中的节点。HTTP 接受之后才是异步处理，`StartRemoteDelete` 遇到非接受状态会报错，而与运行状态分开。已接受或稍后查到正在运行，都不是具体对象已经删除的证明。

节点接收方在散发 goroutine 前先 `SetRunning` 认领；另一份请求到来会被拒绝而返回，避免在该节点上叠加删除循环。解析请求失败时立即 `Finish`，成功时新协程最终执行 `Finish`。按类寻找目标索引，同类的后续 `IncomingDeleteObjectsExpired` 会先把上下文传给写入入口。网络层返回不代表远程所有批次已经完成，协调层仍要由本地状态／远端状态和后续轮次协调。`Abort` 可以走到各个节点，但正在删除的批仍可能已经完成。

### 单个集合：批量定位再走删除入口

`DeleteExpiredObjects` 在 DB 的 `indexLock` 读锁下按规范化类名查 root 索引并锁住 `dropIndex`，不存在直接返回。`IncomingDeleteObjectsExpired` 合并关闭上下文，令索引关闭或清理的取消能传入循环。索引以 `OperatorLessThanEqual` 对配置字段做 `filters.Value` 日期查询，`replication` 的 `ConsistencyLevelOne` 放在本地过滤执行上下文；它不是所有操作都沿用默认强一致性的证明。

查询的时点、索引里的日期值与配置比较决定 UID 集合。`findUUIDsForExpiredObjects` 在每轮为分片取受 `ObjectsTTLBatchSize` 限制的名单，注释明确限额是到期 UUID 条数，遍历中可能跨过无对象行以便找到下一个匹配。非多租户路径把分片拼成 `shards2uuids`，用 `deleteFromShards` 把每份非空名单送给 `deleteShard`；`deleteFromShards` 受组并发上限控制，不能在此之后又假定它一次性清空整个分片。成功有进展的分片可以下一轮再选；一批成功只删除部分仍视为有进展，但逐个返回的失败会进汇总；无结果且无进展的分片在本轮记入 `dropped`。

### 多租户路径：不把 idle 租户全叫醒，不丢 COLD 恢复

多租户入口先读取租户列表。已经懒加载且未载入的分片在 `shardIsLazyUnloaded` 判断下跳过，因为强行启动可能把 idle 的租户在每个清扫都载入；如果它被访问材料化，后续有轮次可以再清扫。不能把它解释成冷租户永不删除，而是依据具体是否已惰性未载入和schema 状态。

每个处理中的租户进入 `tenantTTLLoop`：批次删除直到没有命中或没进展，面对 `tenantsManager` 状态以判定开始时已 COLD 且允许自动激活的租户是否要在结束时重新停活。`ensureDeactivation` 使用有界的新上下文，避免父上下文因取消而跳过清理；返回值与错误则另行汇总。这样不会把为删除而短暂激活的自动管理租户永久留热，而错误也只能显式查看，结果不承诺一切都是事务式。

### 批删管线：复用对象删除，不独立地删字节

批删找到分片结果后交给 `batchDeleteObjects`。若目标租户、分片支持多副本写，调用 `replicator.DeleteObjects`；单写路径走 `withShardOrRemote`，在有界写/读锁和备份锁下进入本地 `Shard.DeleteObjectBatch` 或远端入口，期间由 `schemaVersion` 协调对应类结构。这里不重复实现另一套删除数据格式。`Shard.DeleteObjectBatch` 的 `deleteObjectsBatcher.Delete` 排列好结果槽，分批并发地调用 `batchDeleteObject`，再把 store WAL、向量队列、地理队列和属性长度信息分别刷出，并把刷写失败落到对应结果上。

标准对象删除中，主对象 Bucket 追加带二级 docID 键的墓碑并清理关联倒排、变化日志与哈希树、投递向量和地理队列的删除。底层的段文件不是收到一个到期 UUID 就被局部擦除：依赖 LSMKV 的段归并回收旧版本和墓碑，索引队列之后也需维护。因此“某对象过了字段阈值”“查询已经看不到”“删除回执有了”“磁盘合并又省了空间”是依次可不同步的四个判断。

### 避免反复空扫与压住在线负载

`ttlPauseAfterBatch` 在每经过配置数量的处理单位后，根据 `ObjectsTTLPauseEveryNoBatches` 与 `ObjectsTTLPauseDuration` 定时暂停；多租户中单位是批，普通索引路径中是分片批次的一轮。默认值可从配置常量看到一万条、每十批和一分钟等，但实际使用读取动态配置，不能当每个部署都不变。一次暂停的睡眠可被取消上下文提前结束；错误既保留具体批删错误，也保留停止原因。它是在条件合适时给前台让路，不是按查询观察自动调参。

`ttlBatchFailedOutright` 以 `err != nil && deleted == 0` 判出整批一场空，这时不要把整个清扫无休止死循环在同批 UUID 上；`ttlFailureReason` 和 `errTTLNoProgress` 也把“没有实际删除且没报错”作为一个状态分类，使本轮停止重试。真正部分成功则允许继续，让剩余对象和错误在合理范围内暴露。对于大量确实到期的对象，可以观察多轮新查询和删除；本批成功不等于全局到此清空。

### 读侧最后一道取舍：到期点不是仅在后台给一个标志

`keepObjectsWithTTL` 按字段计算到期点后与 `searchStartTime` 比较，只有严格晚于该时刻才保留；相等时已被视为过期。它没有取后台 Latest sweep 的行。对于内部 `Created`/`Updated` 取毫秒时间，对自定义日期以 RFC3339 字符串解析；缺失自定义值走保持的例外。因此同一对象在不同查询参数、不同 provider 或非过滤调用中的表象可能不同，不能把一次空结果全归于物理包已经删除。晚到的数据是否也在各查询路径受过滤，要看是否采用这个读入口；Hybrid 的零搜索时间等早退就是源码提供的具体边界。

## 一次操作里数据怎么变

示意集合有 e1、e2、e3 三条临时记录和 k1 一条长期资源，当前阈值包含前三条。协调者把本轮时间传到索引，批次查找只取限额内的 e1、e2、e3，不把 k1 送入删除。待删名单只是一个 UUID 数组；此时原对象在主桶仍可能在，读路径也可能尚未过滤它。批删对三个 UUID 分别走标准删除，结果可为两个成功、一个失败，不会把它们当成一个不可分业务事务。列表交付和刷盘完成后，成功的对象有相应的墓碑及索引清理队列工作，失败者仍由错误报告。

<figure class="wiki-viz" data-viz="weaviate-ttl-sweep-machine" data-kind="step-machine" data-title="TTL 批处理推进：逐对象结果与清理副作用分开"></figure>

失败者的日期可能仍在阈值内，但在遍历已经结束且本轮继续时，下一轮可能再重新找到它；源码也以删除进展和失败分类防止某个根本没有变化的对象被反复缠住。下一次查询中，开启过滤的到期对象可能本就不显示；后台完成对其中一些墓碑写入后，未过滤的查询或直接对象读取也不会把它们当活对象返回。其它节点若没收到那次删除的信号而仍有活动副本，它们的查询结果和下一轮清扫状态取决于各自路由、一致性回执和可读副本。

删除完成后空间回收由主容器的合并负责，期间看到旧数据文件并不能推出活动记录没有删。合并有旧的就是墓碑遮蔽，而不是存在一整套 TTL 专用物理文件清理器。若租户是懒加载未载入的，本轮可能没有开始处理；一次关闭过滤的查询可能仍能看到合格对象，即使同时在另一个请求的带过滤搜索里不可见。因而一个观察者不能仅凭“搜索没返回”断定 “删除管线已经成功”；检查数据时要同时描述读路径和对象写入路径。

## 关键取舍

- **一条类配置，按各对象日期判断。** 后端不必为每条记录单独存倒计时，更新类规则即可作用于受日期规则覆盖的记录；代价是策略影响面宽，改权限、再写或日期变更需要相应管理流程，而不是针对一个用户关闭某个全局开关。
- **先列 UUID 再批删，分担扫描与写成本。** 到期名单拿住后走已经验证过的对象删除路径，可以与批删安全/副本逻辑复用；代价是名单获取与每个删除可能不同步，成员之间失败独立，不会天然成为单次原子 CAS。
- **定期清扫并愿意跳轮/暂停。** 调度频率并非保证精确到秒，运行中槽、远程检查分部、批间隔给系统减压；代价是对象可能在实际阈值后多存活一轮甚至更久。清理不是启动失败就凭空追回每个历史事件。
- **过滤与后台删除可选解耦。** 读侧可以屏蔽应到期而未删记录，也能独立于周期清扫决定玩法；代价是不能忽略开关、缺字段、searchStartTime 与缺失副本区别，不能期待所有访问自动揭露一个统一状态。

## 边界与常见误解

- **清单“对象级 TTL”指规则比较粒度，不是每条独立配置或精确单条计时器。** `ObjectTTLConfig` 归集合，每对象只有可选的字段参与判断。启用后台除了设置开关，还要有合法日期索引、默认时长和运行频率等前置。
- **不是 WAL 或文件级 TTL。** 到期的是对象的逻辑条目；它的属性、向量图中相关条目和倒排会经删除路径与后续回收变化。文件是否可读、段文件何时合并、无需把整个集合的目录按条目的寿命分别定时删除。
- **不是在期限到点那刻所有节点同步清理。** 调度入口有周期、节点执行有单槽与暂停、每次最多取一批，远程有结果回传，单副本失败不会令所有成员一起回滚。更不宜拿后台 `ttlTime` 与搜索当前时钟互换：查询上界的时间语义决定过滤，删除扫描阈值决定清单。
- **不是每份过滤搜索都绝对遵守 TTL。** `FilterExpiredObjects`、`Enabled`、零 `searchStartTime`、调用路径是不同条件；大量读接口和混合搜索未必使用同一个过滤封装。自定义字段缺失在读取分支受保留，删除时的日期过滤也不会产生不存在的值。这一点需要按产品要求单独处理，而不是靠把普通日期属性取个名字。
- **清理有可选项不等于可以忽略时间顺序。** 后台 Enabled 为真时，过滤开关关闭并不阻止真实墓碑删除；Enabled 关闭后配置仍在，也不让已经删除对象自动回来，恢复需要满足数据副本或备份等条件。多租户跳过懒加载分片、失败对象或批次取消都应在清理报告中解释为尚未处理，而不是“不可见即不存在”。

## 源码落点

- [类 TTL 规则](https://github.com/weaviate/weaviate/blob/main/entities/models/object_ttl_config.go) 与 [配置校验](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/ttl/config.go)。
- [定时注册](https://github.com/weaviate/weaviate/blob/main/usecases/cron/gocron.go)；[节点协调与单槽](https://github.com/weaviate/weaviate/blob/main/usecases/object_ttl/object_ttl.go)；[HTTP 接收](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/clusterapi/object_ttl.go)。
- [分片扫描与批删](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/index_objects_ttl.go)、[批量结果入口](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/index.go)、[删除与刷盘](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_write_batch_delete.go)。
- [对象的墓碑删除与后续空间回收](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_write_delete.go)；[读侧过滤](https://github.com/weaviate/weaviate/blob/main/usecases/traverser/explorer.go)。

## 参考

- [Weaviate 官方文档：对象 TTL 配置](https://weaviate.io/developers/weaviate/config-refs/schema#object-ttl)
- [Weaviate 源码：TTL Coordinator](https://github.com/weaviate/weaviate/blob/main/usecases/object_ttl/object_ttl.go)
- [Weaviate 源码：索引中的批量清扫](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/index_objects_ttl.go)
- [相邻页：对象删除与墓碑可见性](f11-object-delete-tombstone.md)

## 与主核 / AI 的关系

记忆型 AI 常需要“只保留临时对话两天、若干长期知识不删”，本页说明应当把想按日期算法遗忘的对象放在适用类与属性的模型中，并同时设计检索侧是否隐藏和后台是否删。向量索引里一个过期的嵌入若不参与过期的可见性规则，可能继续被相似搜索召回；只查到结果为空也不证明嵌入及磁盘废旧材料已经消掉。用类级阈值可以集中管理，但生产设计应查各自查询路径、租户唤醒、批处理延迟与副本确认。不要将 TTL 当成训练数据的版权或安全保证，也不把它与后台 WAL checkpoint、日志保留或索引重建设为同一策略。清理和查询的各自语义清楚，才可能解释一次搜索缺失究竟来自业务时间、过滤规则，还是已经删掉的墓碑。
