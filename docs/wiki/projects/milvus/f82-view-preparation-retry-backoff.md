---
project: milvus
feature: view-preparation-retry-backoff
title: 加载准备失败：分片退避与失败原因缓存
page_type: feature
schema_version: 2
refs:
  - path: internal/views/coord/coordview/preparation_backoff.go
    symbols: [initialPreparationBackoff, maxPreparationBackoff, preparationBackoff, onFailure, onUp, preparationNodesChanged]
  - path: internal/views/coord/coordview/shard_view_manager.go
    symbols: [ShardViewManager, makeOnSyncResponse, makeOnQueryNodeLost, consumeDirtyEventLocked, syncResponseCompletesTarget]
  - path: internal/views/coord/coordview/dirty_view_flush_scheduler.go
    symbols: [DirtyViewFlushScheduler, markReadyLocked, dirtyViewDelayTask, Execute, cancelDelayLocked, flushBatch, complete, claim]
  - path: internal/views/coord/coordview/shard_view_registry.go
    symbols: [RecoverShardViewRegistry, ShardViewRegistry, Ensure]
  - path: internal/querycoordv2/meta/failed_load_cache.go
    symbols: [expireTime, GlobalFailedLoadCache, failInfo, FailedLoadCache, NewFailedLoadCache, Get, Put, Remove, TryExpire]
  - path: internal/querycoordv2/services.go
    symbols: [ShowLoadCollections, ShowLoadPartitions]
---

# 加载准备失败：分片退避与失败原因缓存

## 先讲个场景

查询节点开始准备一份新视图。协调者已经记录它，但它还要等节点装载资源并回报状态。某个节点返回准备失败，而别的分片仍在装载，已经可读的旧视图也仍在服务。这时如果协调者立刻再次尝试准备，只是让同一个坏条件更快地损耗节点；如果为了一个失败分片停止整个调度器，别的好分片又会被拖住。调度器需要把**进度正常的准备**与**真实失败引起的准备**区别开来，并且在失败后仍然读得出原因。

本章沿着视图准备状态机看两个分工明确的部件。第一个是 `preparationBackoff`：它记下失败版本与下一次可发布此准备工作的最早时间。第二个是 `FailedLoadCache`：它按集合与错误码记录失败的次数、最后错误与时间。前者决定何时继续发布，后者向查询状态接口提供尚未装载的原因。两者都不是“遇到错误就自动再发送同样请求 N 次”的客户端重试循环。

<figure class="wiki-viz" data-viz="milvus-prep-backoff-steps" data-kind="step-machine" data-title="准备失败到退避期限：版本、时延与发布闸门"></figure>

## 一句话职责

`preparationBackoff` 属于分片的 `ShardViewManager` 生命周期，用来限制失败准备工作的再发布节奏。失败时从一个固定初值起步，每次新的失败把时限翻倍，最高封顶；重复报告不叠加。另一套 `FailedLoadCache` 由查询协调服务保存集合级的失败记录，按错误码分桶，读时给出计数最高的错误，支持人工清理和超时删除。前者是时间闸门，后者是可查询的诊断状态，不在于节点返回失败时互相触发。

## 机制是什么

准备是一份分片视图从生成、资源准备到后来投入服务的过程。节点回报 `Unrecoverable` 后，`makeOnSyncResponse` 只有在状态机在报告前正处于 `Preparing` 或 `Ready`、报告后变为 `Unrecoverable` 时，才调用 `prepareBackoff.onFailure`。这避免把准备成功又失去服务的状态来回记成准备失败。它还把事件 `notBefore` 随 `consumeDirtyEventLocked` 发出，让批处理器看到该分片下一次准备工作还不能发。

`scheduler` 不能把等待写成一个原地睡眠。`DirtyViewFlushScheduler.markReadyLocked` 发现事件尚未到时限，就让该分片从就绪堆中撤下，并把一个 `dirtyViewDelayTask` 交给节点调度器；到期时该任务再回到 `markReadyLocked`。等待期间，这个分片的新状态事件仍然可以合并或替换旧事件。截止时间相同则保留原定时任务，不等价则取消旧的；新工作可以取代更早的退避。

失败记录是另一个方向：`FailedLoadCache.Get` 返回的不是“最大错误码”，也不是最近一次调用的错误，而是按错误码分桶后计数最大的那个桶保留的最后错误。若不同原因计数相同，代码只是扫描 Go 映射，并没有排序次序承诺。实际 `Put` 写一个错误会增加该错误码的计数并刷新桶时间，`nil` 被忽略。`TryExpire` 逐桶在最后写入超过二十四小时后删除；一个集合的桶全空时才删除集合记录。

## 数据结构长什么样

准备退避由四个平凡值构成，却靠版本比较决定是否接纳一个失败。`lastFailure` 记最近计入的视图版本，`failed` 是曾失败过的标记，`delay` 是当前指数运算下的时延，`notBefore` 是当前期限。`shard_view_manager.go` 把该结构嵌在 `ShardViewManager` 的 `prepareBackoff` 字段，管理器的互斥锁保护它。它不是按集合的全局计数器，所以不同分片可各自延迟，互不占用同一份 `delay`。

```go
type failInfo struct {
    count    int
    err      error
    lastTime time.Time
}
type FailedLoadCache struct {
    mu sync.RWMutex
    records map[int64]map[int32]*failInfo
}
```

`FailedLoadCache` 的外键是集合编号，内键是 `merr.Code(err)` 返回的错误码；`failInfo` 只有成功 `Put` 之后才有意义。二十四小时只决定一个桶何时过期，不把整个缓存与集合装载截止时间绑定。`GlobalFailedLoadCache` 是包级引用，在查询协调初始化时创建；进度查询在此时从缓存读取原因。

准备延迟任务不是进程重试计数，它的静态结构只携带调度器和分片标识：`dirtyViewDelayTask` 有 `scheduler`、`shardID`、`notBefore` 与一个取消句柄。当该分片的新事件再次进就绪状态时，调度器用同一分片 ID 查找旧延迟槽；比较的不是错误内容，而是完整的旧截止时间。若相同则让当前定时任务继续，若不同则取消前一个，再建立新槽位。两个分片即使失败原因一模一样，也分别占各自的槽位和 `notBefore`，因此暂停一份工作不会制造另一份任务同等的等待。这里的 `dirtyViewEvent` 还按工作节点装载 `syncs`，等待控制的是该事件何时进入批次，而不是事件里每条节点消息自身的传输超时。

失败缓存的互斥锁只保护读写表，不把节点 RPC 放在锁内；`Get` 返回的错误值是已保存对象，离开锁后调用者不应把它当成仍需原地刷新的字段。错误码是整数分类，同一分类的 `err` 每次写入时及其最后时间替换为最近一次；桶中的计数可以作为文本查询的锚点，但不是按节点、按分片细分的矩阵。源码初始化把工厂的映射设为空，集合没有记录与集合有桶但未成功写入是不同状态，正常 `Put` 会忽略空错误。两个结构都没有持久化到目录再逐项回放的字段：退避随管理器恢复重建，失败缓存是进程内现状；把一次崩溃前推进到的毫秒档位或桶计数当作重启后的续点，会和源码的初始化方式不一致。

## 怎么实现的

### 失败的版本边界：同版本重报与更旧报告

`onFailure` 每次先判断 `b.failed && !version.GT(b.lastFailure)`，满足就直接返回，既不变更 `delay`，也不推进 `notBefore`。当从未失败，或者版本确实更晚时，才接收失败。如果此前无时延，取 `initialPreparationBackoff` 即一百毫秒；否则使用 `min(maxPreparationBackoff, b.delay*2)`，五秒封顶。`notBefore` 由传入的 `now` 加当前 `delay` 得到。它把纯计算和设置期限放在同一个方法，便于测试自己提供时间，也避免在一次判定中多个地方用不同的当前时间。

重复的 `Unrecoverable` 报告可能来自同一节点或同一版本的多个回调；这些事件不是新的失败证据。因此，由同一个版本先造成的一次失败只占用一个时延档位。当新的版本确实准备失败，版本大于上一次失败，才扩大下一次延迟。这里与常规重试“次数加一”不同：去重主线是视图版本，而不是一个进程启动后永久加起来的总次数。

### 已完成与失败：旧视图不能把后的失败抹掉

`onUp` 的版本比较方向与失败相反，值得单独看。它若见过失败，而当前 `Up` 版本不大于 `lastFailure`，就忽略；只有比最近失败更新的 `Up` 才把结构整体清空。测试场景是旧 schema 的已服务视图在目标新 schema 失败之后变成 Up；它只能说明旧工作还在，不足以证明新工作准备成功。把 `failed` 直接改成 false 或清空 `delay`，会让接下来目标版本再次失败时从初值重新开始，于是短时反复冲击。

正常路径中，新版本经报告和状态迁移最终达到 Up，`onUp` 清零的是该管理器这一轮的退避。这个完成信号也意味着，后续要再出现同版本问题的计数并不能永远继承；失败历史不是跨版本的永久黑名单。代码按顺序检查版本的关系，避免不同版本在两个回调中交错到达时互相抹掉对方。

### 发布路径：协调者决定何时发，不阻塞其他分片

`consumeDirtyEventLocked` 只在存在 `preparingView` 且未请求释放时，在事件的 `notBefore` 填入退避值。事件把当前累积的持久化、同步响应与移除回调一起带走。`markReadyLocked` 先问该事件此刻是否可发。可发但这个期限还在将来，调度器就把分片从 ready 堆移除。若前一期限不同的延迟任务存在，它会取消旧任务；仅当同一分片与新事件具有相同时限时，保留该任务避免反复重排。

`dirtyViewDelayTask.Execute` 没有忙循环。它拿调度器锁后再次检查对象是否仍是同分片当前延迟任务，以及期限是否尚未到；如果提早唤醒，返回 `nodescheduler.DelayUntil(t.notBefore)`。节点调度器识别这一明确的延迟信号，不会把它变成准备失败的回调。时间已到后才清理延迟槽，标记可发并补足足够的可执行任务。别的分片有自己的策略位置，可以在这个分片处于延迟时从 ready 操作数领取任务，批执行时也不会为了这一分片的退避而空等。

### 为什么批次调度不自动重放

有人会以为回调度器重新入队就是重新准备一次。需要看 `DirtyViewFlushScheduler` 的真实定义：它提交持久化与向节点同步视图的批次，并不是加载接口本身。任务报错若并非关闭，`Execute` 走不可恢复的错误路径；批次中的持久化副作用与回调已被消费，不能把它当作幂等 RPC 再跑一遍。注释明确这是一项故障约定，节点调度器里针对某些任务的指数重排不能不加区分地套到这个批量写入任务上，也不能用缓存去给它兜底重试。

由此，退避所限制的是失败后这份分片准备工作的发布时机；真实装载实现如何把失败反馈到视图状态机，要靠相应的同步报告来触发。状态机或排程器做了错误的失败归类，若此前从未设置延迟，不会自己生出一次退避；同样，发生普通的 GVC 任务报错而不满足该状态条件，也不会直接增加 `prepareBackoff`。把“注册调度器”和“已确认准备失败”两件事混起来，就会高估重试会保护什么。

### 失败缓存写入与读取的边界

`FailedLoadCache.Put` 先判断是否为空的错误，然后从错误得到整数码；它在锁内找到集合的桶，再找该码对应的 `failInfo`，创建不小于规则所需的对象、递增计数、覆盖为当前原因、写下时间戳，日志中记录集合编号与错误。读取是实际写路径的对偶：锁内遍历该集合的桶，找计数最大的一项，并用其中的错误值返回。多个原因可能同时在表中，某个错误原因被再次记录不会无端清掉另一个码的桶；这使诊断可以累计不同原因的失败。

`Remove` 按集合删全部原因，适用于已经确定可以重新加载或不希望继续保留失败情况的路径。它不会逐个把错误换成成功记录。`TryExpire` 相反，只看桶的最后写入时间；该集合如果还有其他尚未过期的桶，就继续保留集合记录。计数大的桶到期后，读取自然会落到另外仍在的桶，新的失败才会使原有计数再增大。两个操作都没有“达到固定重试次数就告警”的条件；告警主要体现在日志与查询状态中。

### 服务层的查询接口把失败映射为可读原因

`ShowLoadCollections` 和 `ShowLoadPartitions` 在读取真实进度时，若集合没有可用的加载配置，会尝试取 `GlobalFailedLoadCache.Get(collectionID)`；找到错误时，把记录的错误内容包装到未装载原因中，而不是只返回笼统的未装载。具体分区请求要求该分区并未在已加载配置中，也走这条映射。这个方法只证明那里为什么尚不可用，不推动一次重试或替调用者完成加载。

查询接口的另一个分支是按特定资源组过滤进度。当整个集合没有加载配置且缓存没有该集合的失败记录，接口会给出该资源组没有副本的空结果语义，而不是断言整个集合加载失败。因此查询结果必须同时看请求范围、配置是否存在，以及失败缓存是否有条目；同一个“当前不可用”状态，可以来自尚未装载、只是在别的资源组、或确有失败原因。

## 一次操作里数据怎么变

第一个完整例子是工作的目标版本准备失败。版本 v2 发往节点，协调者起初该分片没有延迟；节点报告 v2 不可恢复，报告回调发现发生了准备失败，此时退避从零变成一百毫秒，`notBefore` 变成此后一百毫秒，新产生的事件也携带这个时间。调度器没有把该分片放到马上可发的位置，而是交出延迟任务；其他分片仍能提交、合并并执行其工作。

在期限前，同一版本又返一份失败报告。版本不大于 `lastFailure`，因此计数用的时延仍是一百毫秒，且期限保持原来时刻；即便它来得较晚，也不会把到期时刻再后推。另一目标 v3 若也真实准备失败，它就大于 v2，时延由一百毫秒变为两百毫秒，新期限以本次失败时间为起点。重复出现的新失败会继续在两百、四百、八百毫秒等档位增长，至多五秒。一个比 v2 更大的版本成功变成 Up，结构清零，排空的旧延迟事件会被新事件替换或取消。

第二个例子是进度查询需要的失败记录。某集合先因服务内存不足返回错误码 A，再次返回相同码 A，该桶的计数从一变为二，错误与时间更新；若随后返回 B，则新建 B 桶。查询在 B 计数未超过 A 时仍可能拿到 A；B 再失败超过 A 后才有新的最大桶。真正为某个桶过去超过一天的记录清理时，只去掉那个桶，集合中其他最近失败的桶仍保留。

发布批次中还有一类现实可见的“错误”：调度器把已提交工作重新领取时，若批任务最早的 durable 操作返回错误，调度器按不可恢复处理，不能把整个批原样再次执行。但这类判断针对批任务的持久化同步路径，与节点准备返回不可恢复后的分片退避不是同一张状态表。一次加载准备失败后，系统可能同时保留旧的已服务视图、待发的目标视图、独立的延迟槽与失败原因记录；看到一条新的节点报告，不应判断四项会同时更新。最终可服务的状态是另一条状态机路径产生的，失败记录也不替代该状态机关于未就绪和释放的判定。

在缓存诊断路径，读取某集合失败记录时有几类不同情形：没有条目时直接返回空；有记录而最大计数对应的错误就是被诊断那一刻留下的原因；之后另一个桶变多，这个选择就会改变。记录过期只按月时限清理该次进入缓存的标记，不会暂停当前仍在进行的节点 RPC。文章中的毫秒和集合记录时间是便于说明源码数学模型与集合状态的变化，不意味着真实分布式执行具有图中图示的精确时间对齐。

<figure class="wiki-viz" data-viz="milvus-prep-failure-disposition" data-kind="flow-chart" data-title="失败后的去向：分片退避、原因记录、其它工作继续"></figure>

## 关键取舍

退避的指数增长减少了稳定的失败条件对节点的压力，但基线不是零：第一档就是一百毫秒；后来每有新版本失败才加倍。指数并不等于七次后永久放弃，五秒的封顶也不是阈值的终局，而是下次允许发布前最多等五秒。若恢复成功发生在比失败更新的版本上，清除整轮阶段；若旧的已服务视图仍健康，它并不提供这个清除条件。这两个方向具体地说明了失败的历史如何保留而不让错误永远不减。

通知去重与版本比较使“报告次数”不等于“失败次数”。这样做可避免重复回调给同一版本多记一笔，但也需要节点把版本正确附在每个报告上；不能只看两张报告都写着相同的错误文案就把他们当新失败。调度器用延迟任务与就绪堆分离，改的是等待方法而非停止整个容器。节点丢失与显式释放可以直接清掉准备期限，是为了尽快尝试可达的替代位置，并不把它们记成失败次数。这一取舍说明退避节流的是失败触发的工作，不妨碍恢复事件发出。

## 边界与常见误解

- **节点返回不可恢复，不等于协调者一定退避。** `makeOnSyncResponse` 要看报告前后的状态是否从准备或已就绪转到 `Unrecoverable`，以及是否进入准备退避的回调条件。Delayed task 的存在也不等于发出过新的节点装载请求。
- **等待精确时，事件可以覆盖旧截止时间。** 调度器取消不相同的旧 deadline；这不是保证每个版本都独享一次完整等待。旧版本报告被去重、释放或节点丢失清期限也有具体条件。
- **超过阈值没有自动终止重试。** 退避的任务能由更晚的失败延长至五秒上限，也可以由节点丢失、释放或完成信号解封；这里的分片调度器没有把该时延到达固定次数后转成人工标记的路径。原因缓存二十四小时按桶过期，查询读取最大计数桶，也不产生阈值告警或自动拒绝下一次加载。告警文本与计数出现在 `FailedLoadCache` 日志，真正的不可恢复批失败由批执行器暴露为中止，二者的处置不同。

- **原因缓存不是重试调度器，查询结果也不是一次完整重试计划。** 二键结构由集合与错误码组成，同一集合的其它原因不会因某桶更新而被删；`Get` 按最大计数选出错误，并不给出所有码的明细。二十四小时过期处理不是针对整个集合的直接清空，并且潜伏在分片 A 的延迟任务不因在集合级别记录了一条原因就马上恢复。

<figure class="wiki-viz" data-viz="milvus-prep-failed-reason-buckets" data-kind="collection-state" data-title="失败原因按集合同码累计，查询返回计数最大的桶"></figure>

## 源码落点

- `internal/views/coord/coordview/preparation_backoff.go`：初值、封顶、版本接纳、清零与比较规则。
- `internal/views/coord/coordview/shard_view_manager.go`：失败报告条件、延迟事件、节点丢失和设置期限。
- `internal/views/coord/coordview/dirty_view_flush_scheduler.go`：延迟任务、补齐就绪工作及不能盲目重放的批次失败路径。
- `internal/querycoordv2/meta/failed_load_cache.go`：双键失败桶、读取、写入、清理和按桶过期。
- `internal/querycoordv2/services.go`：失败原因怎样并进尚未装载的结果。

## 参考

- [Milvus：准备失败的退避实现](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/coordview/preparation_backoff.go)。
- [Milvus：分片视图管理器](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/coordview/shard_view_manager.go)。
- [Milvus：失败加载缓存](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/failed_load_cache.go)。

## 与主核 / AI 的关系

对一次查询所依赖的可用性，视图准备失败先是影响分片的暖启动和恢复，不是向量算法算错或数据已损坏。协调者把过期节点和不完整视图与其它工作隔开，下游看到未装载时才能沿失败缓存诊断原因。对智能体调用查询，读取“尚未可用”应处理为可重试的服务状态，而不是不断发出新的加载命令；重试前看当前进度与原因，避免未确认可重试的错误反复加压。退避不是释放一致性，旧服务视图、别处资源与后台写入仍在进行，也不是每份数据的存储权威。
