---
project: vald
feature: freshness-timestamp-correction
title: correctTimestamp 对齐时间戳：在准入视图中选定最新来源并只发送 UpdateTimestamp
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [correct, Start, loadReplicaInfo, getLatestObject, correctTimestamp, deferFailure, correctedOldIndexCount]
  - path: pkg/index/job/correction/service/options.go
    symbols: [WithIndexReplica, WithStreamListConcurrency, WithDiscoverer, WithGateway]
  - path: pkg/agent/core/ngt/handler/grpc/update.go
    symbols: [UpdateTimestamp, Update_TimestampRequest]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [UpdateTimestamp, IsFlushing, ErrFlushingIsInProgress]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [UpdateTimestamp, dropStaleQueued, GetVectorWithTimestamp, ErrObjectNotFound, ErrNewerTimestampObjectAlreadyExists, PushDelete, PopDelete]
  - path: internal/net/grpc/codes/codes.go
    symbols: [AlreadyExists, InvalidArgument, NotFound, Canceled]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Object_Timestamp, Object_Vector, Update_TimestampRequest]
---

# correctTimestamp 对齐时间戳：在准入视图中选定最新来源并只发送 UpdateTimestamp

## 先讲个场景

运维发现同一 ID 在甲、乙两台上都读得到，但甲的记录时间是六十，乙是八十。离线纠偏把乙当作更新来源，从乙读回对象，试图把甲的时间戳升上来。甲收到的是一个只有 ID 和目标时间的请求；没有浮点数组传入，也没有要求重算索引图。它先看自己有没有这个对象、当前索引与队列处于哪一步，再决定是直接抬升映射时间，还是改写待执行队列里的条目。### 一次纠偏并非全库修复

对齐之后，时间戳较大的记录优先；但对方的图和磁盘快照并不会因此自动换代。读取所得到的候选时间、重新取回来的对象以及远端更新时看到的旧值，各自可能落在不同的时刻。因此，即使请求不带向量，也需要区分“持有对象的代理”“本条写入的目标地址”和“本轮字段保存的内存值”。这一轮试图修正的只是从源与成员处读到的版本关系。

源码里 `correctTimestamp` 与给向量做“删除再插入”的 `Update` 是不同路径。本页解释前者如何决定目标、选择传输的请求，以及接受这个请求后怎样避免把已被新删除压住的对象重新变成可见记录。

## 一句话职责

`correctTimestamp` 按收到的对象时间戳筛选较旧副本，经 `Do` 定向发送 `Update_TimestampRequest{Id, Timestamp}`；它只改时间戳，不搬运新向量。调用侧通过来源复核、目标集合扩展与延迟错误汇总控制范围，代理侧则以 KVS 和 vqueue 的状态决定原地抬升、抬升队列字段或拒绝。

## 机制是什么

### 先处理两个不同的“最新”

时间戳线索来自成员查询，真正的写载荷来自 `GetObject`。`loadReplicaInfo` 只收集 `GetTimestamp` 的响应，将较大的响应保存为 `latest` 候选，并在超过主副本时指定 `latestAgent`；主流程发现自己落后，就由 `getLatestObject` 定向读取那个地址。若读回的向量非空、ID 非空、时间戳不小于候选值，工作对象才换成该向量。否则保留源对象，避免拿未取到的数据拼出写目标。

选定来源以后，`targets` 默认复制 `found` 的映射引用。只有处理对象时间戳被提升时，才另建一个映射，保留各旧目标的条目，并添加原始 `addr` 及它的原始 `ts`。这个附加条目仅参与时间比较：主流程仍以原 `found` 的长度加一计算数量差额。`correctTimestamp` 是尽力尝试的辅助调用，时间戳改动不借用补齐的差额游标与副本计数。

### 比较决定动作，目标不决定来源

`correctTimestamp` 遍历 `found`，对每个 `ots` 只判断 `latestObject.GetTimestamp() > ots.GetTimestamp()`。相等不发送；任何较小目标都要尝试，而不是只改 `latestAgent` 的邻居。由于每次请求的载荷是同一个已选定对象的 ID 与时间，普通成功不会因为某个目标旧而造成下轮反向覆盖。最终状态仍受源侧后来写入、读取失败和版本窗口影响，不能仅凭本函数保证集群永远无版本漂移。

<figure class="wiki-viz" data-viz="vald-freshness-step" data-kind="step-machine" data-title="时间戳纠偏的推进：选定来源、附加旧主副本、逐个定向修改"></figure>

## 数据结构长什么样

`Object_Timestamp` 是只读时间视图，用于收集成员状态；`Object_Vector` 带 ID、向量、时间戳，读回来用于识别可发布的来源。### `Update_TimestampRequest` 与代理侧两份记录

`Update_TimestampRequest` 是窄请求，`Timestamp` 由 `latestObject.GetTimestamp()` 填充，ID 同源。它只有目标时间和对象标识；代理图与待处理队列中的浮点内容没有作为请求参数，因此这个接口不能生成新的向量，也不能证明同一主键在两个地址上有相同浮点数。`Object_Vector` 的读取只用于核对来源是否足够新、内容字段是否具备有效载荷，不能把读到的对象与源地址的后续写入视为同一个固定快照。它和 `Update_Request` 的区别不是命名巧合：发送 `Update_TimestampRequest` 的客户端方法显示为 `UpdateTimestamp`；尽管 `WithGRPCMethod` 标记了 Update 服务名，真正的代理方法仍按请求分布调用到改名操作。不能只读日志中的 RPC 服务名去推断它发送了整向量。

### `Update_TimestampRequest` 与代理侧两份记录

`targets` 的键是 agent 地址，值是当时读到的 `*payload.Object_Timestamp`。`latestObject` 是候选值的整向量来源，而 `ots` 是某个地址原先报告的时间，三者装的是同条逻辑主键，但角色各异。源地址甲在本次扫描里不在 `found` 中，其原始时间要从流对象补充；这不修改原映射的大小，仅用于让另一个入口确认落后的自己同样要更新。例子中 `found={B:80,C:75}`，主副本 A 当时为 60；从 B 读回的时间是 80，于是临时映射为 `{B:80,C:75,A:60}`。如果读不回来，映射仍为 `{B:80,C:75}`，当前对象依旧为 A，80 不大于 80，其目标 B、C 都不满足更新条件。源 A 没有从旧映射自动消失；当对象确实是更新的一份时，它由拷贝补入。

代理侧的 `memstore.UpdateTimestamp` 读 `GetVectorWithTimestamp` 取得插入队列向量、插入时间戳和删除时间戳，再读 `kv.Get` 取得映射、索引时间戳及是否存在。它综合 `its`、`kts`、`dts`。非强制更新时，若有索引或待插时间戳已经不小于请求值，就返回 `ErrNewerTimestampObjectAlreadyExists`。这表示已存入某个同等或更新版本，不代表请求中携带的浮点数组成为新对象。### 从队列读到值，再写回字段

`dropStaleQueued` 与 `PushDelete` 改变待处理队列，索引本体仍等后续应用。代理并非只依赖表头那种逻辑存在性，而是用这些即时读值来组合判断。对象也许仍能在本轮前的平面响应中出现，但已经挂上更高删除时间的记录可能已从读取视图隐藏；若写入直接拿当前字段压过去，就会破坏这个时间屏障。

## 怎么实现的

### 第一步：准入与来源召回

主流程只有在尚未验证的数量修正区段，才先尝试时间对齐。`loadReplicaInfo` 没有返回错误且集合组合允许时，若当前对象较旧，对选定的 `latestAgent` 发 `GetObject`。`getLatestObject` 中的 `NotFound`、`Canceled` 或空对象视为此次未取到；其他失败记录后仍返回空对象。异常结果不应被改写成可用的空向量去触发更新。访问发现层的 `Do` 允许按回调结果跳过当前目标，因此异常调用不一定会作为调用错误自动返回；安全依据主要还是返回值本身。

### 第二步：同一个载荷拆成多个目标

`correctTimestamp` 取出有效对象后生成一张映射并遍历，每个满足大小关系的目标独立调用 `Do`。这里没有服务端批量时间戳 RPC；每个请求的快照来自同一个 `latestObject` 引用，但到达时间不同。期间即使源又更新，它仍发送此轮观察到的时间戳。远端“已经存在相同 UUID”也不自动证明两者版本相同，仍需代理侧比较时间，通过错误或回读结果判断。

### 第三步：代理验证对象与状态

`ngt.UpdateTimestamp` 对 `IsFlushing()` 有前置拒绝，映射到 `ErrFlushingIsInProgress`。否则交给 `memstore.UpdateTimestamp`。后者拒绝空 ID；非强迫模式还拒绝非正目标时间。空的插入队列或空 KVS 都不存在，直接 `ErrObjectNotFound`，不会为了只改时间戳而留下无向量的空壳。这个流程检查的是内存存储视图，和上一轮成员查询之间可能隔着建索引、删除、新建等并发变化。

<figure class="wiki-viz" data-viz="vald-freshness-state" data-kind="state-diff" data-title="同一 ID 的时间戳对齐前后：已提交对象 vs 待插对象"></figure>

### 第四步：已提交对象可直接抬升映射

若只在 KVS 存在，且没有待插条目覆盖它，ۇ请求时间大于已存入时间，普通路径用 `kv.SetTimestamp(uuid, oid, ts)`。这里复用的是同一个内部编号所指向的图记录，并不是删除旧编号再插入一个新编号。若有较新删除队列条目，且允许写时，还会调用 `PopDelete(uuid)` 清掉它，使将被删除的旧图记录不再被删；其他情况下保留已有删除队列。

`SetTimestamp` 返回假表示读取到的映射已经变化，代理会重新运行 `UpdateTimestamp`，而不会拿旧编号对新对象硬写。`PopDelete` 返回的条目若时间戳与先前读到的不同，就 `PushDelete` 回退这次删除条目的摘除；它不能把已经发生的映射时间更新一并撤回。这一点比“整次事务回滚”弱，结果应看成针对当前对象和队列分别收敛，而不是数据库级别提交。

### 第五步：待插对象走重排

若对象同时有待插数据与已提交数据，已提交的是最新一份，那么直接在映射抬升并清理会因新版本而被跳过的旧队列 `dropStaleQueued`，防止陈旧队列获得提升时间后覆盖新对象。如果删除在队列里带有更新版本，或者存在较新待插数据，则情况不同：能保留的待插向量被重新推送，可能临时留下删除条目以阻止旧索引胜过新时间；如果弹出了删除条目却看到时间与先前不同，就把新删除条目重新写回。

它们决定内层偏函数是否可以改索引时间和队列，而不决定 RPC 是否成功发出。逻辑目的不是把时间字段统一成最大数，而是要让下一次 `CreateIndex` 仍按同一套新旧规则选择正确向量。若仅凭请求到达就一律把 KVS 和插入队列都改成未来时间，可能反而跳过必要的删除或让旧向量胜出。

### 第六步：返回码、记录与收尾

外层把 `Canceled`、`AlreadyExists`、`InvalidArgument`、`NotFound` 都视为本次不继续上报的回调结果，其中 `AlreadyExists` 是正常代理比较中常见的已较新状态。其他错误记录到外层日志。全部成功且回调返回常规成功时，`correctedOldIndexCount.Add(1)`，数据来自 `NumberOfCorrectedOldIndex()`。这个计数没有与撤除多余副本共用的“达标”判据，也不能从它推出全集群最终时间完全相等。

时间戳路径不调用 `deferFailure`，`Start` 的无返回值 helper 不会把单次请求失败传播为整条 `errReplicaCorrectionFailed`；外层日志里的失败与最终计数不是等价关系。要让运维知道读流程不完整，仍必须看 `loadReplicaInfo` 的 `err`、`incomplete` 和退出状态，而不能把某次辅助时间修正的日志当作保证。

<figure class="wiki-viz" data-viz="vald-freshness-flow" data-kind="flow-chart" data-title="时间戳方向的分叉：当前对象领先、较旧或复核未取回"></figure>

## 一次操作里数据怎么变

下面把记录分开列，不把三个时间混在一起。甲是流中主副本，`ts=60`、ID 不变；它的图记录内部编号为 `oid=17`。乙实际持有相同 ID 的新版本，查询得到 `80`。甲上还留有一条旧待插副本，其时间低于当前对象，下一次应用会被优先较新的数据抑制。


1. 收集成员得到 `found={B:80}`，最新数 `80` 大于主副本的 `60`、来源指向乙。主流程用 GetObject 取回乙的对象；来源复核通过，工作对象从甲自己的视图切换到乙的对象。
2. 数量差额若按两副本计，此时仍用原集合算二减二等于零；但因为当前对象时间戳确实提高，临时目标还加入甲的旧条目 `{A:60}`，不把它塞进 `found`。
3. 对乙自己判断八十是否大于八十，不写；对甲判断八十是否大于六十，发 `UpdateTimestamp(id,80)`。若乙已经在后续被更新，代理的已存在或更晚版本拒绝路径可以阻止这次普通降级。
4. 甲代理读到的已提交版本仍为六十、ID 对应的 `oid` 为十七。强制停驻刷新时才拒绝；否则索引时间抬至八十，必要时摘掉不会删除该版本本身的旧删除条目。
5. 同一对象若另有一条待插条目时间为六十，抬升后它不再比索引版本更新，`CreateIndex` 应忽略。时间戳纠正确实能减少后续被旧队列覆盖的机会，但拼接队列的各种异常回退仍由代理判断。
6. 成功返回后，外层的旧索引修正计数加一。再启动另一个纠偏者读取时，它可能仍先看到源侧稍晚写入，新一轮按自己的视图处理；这是后续作业的事，不是给已返回的这一份对象追加写。

另一种绑定的例子发生在索引已八十而上一次插入队列已九十、删除暂未出现时：索引虽然确实存在，但要提的只是八十，代理可以因较新待插版本而拒绝这次普通更新。若把待插数据直接改到八十，原本较新的辣椒版本会输掉。这解释了为何代理不能只做单一事务式的时间戳赋值。两个事务边界相交处，外层也可能看到请求失败而计数未增，这是可解释状态，不应当作“发送了请求就算改完”。

## 关键取舍

**窄请求而非整向量替换。** 已经拥有同 ID 的代理无须重新接收维度不定的向量；只抬升时间也避免相邻建索引操作把同值向量按新版本又插一次。代价是版本和内容的一致性依赖现有副本真实相同；对齐动作不验证向量元素是否相同。

**错误主动拒绝比强行覆盖好。** 如果代理已有相同或更高时间，普通更新不把时间降回去。对代理内部，较新旧队列会先被整理，避免破坏后续选版本的顺序。代价是外层按尽力而为统计，无法把日志中忽略的错误自动升级为退出码。

**把版本对齐和数量修正解耦。** 裁剪用计数差额，时间戳用严格大小，二者提出不同问题。时间戳已收敛也不是副本数缩放的证据；数量纠正也不能证明挑选的来源最新。

## 边界与常见误解

- **这不是向量 Update。** 外层传输的是 `Update_TimestampRequest`；不会把乙的向量写入甲。一个已经被完整删除的对象也不会借此被自动复活，代理找不到它时会拒绝。
- **不是所有悬殊都会对齐。** 只比较准备好的对象与目标视图；读取失败可能漏修，源和时间集合不完整时不进入对齐条件，超过作业窗口的流更新会在接收阶段略过。
- **已经最新并不会反向写。** 若本源较新，仍然只需看 `found` 是否落后；附加原甲的低版本目标仅在当前对象后来被更较新的来源替换时发生。
- **相同时间戳也不会做版本 traumatize。** 时间戳相等且内容未知时，不比较向量采用哪份；但时间戳相等不能证明两份向量的内容一致。
- **`AlreadyExists` 不是确认已经改好。** 返回正常表示这次 aid 未上报普通错误，可能是远端已有新版本、可能是无效输入或已经没该 ID。真实需求是保证全局每份立即等于最高版本时，需要另取状态验证或重跑。

## 源码落点

| 位置 | 符号与职责 |
|---|---|
| `pkg/index/job/correction/service/corrector.go` 355–389、549–637 | 候选来源、来源再读、目标映射、条件定向更新与计数 |
| `pkg/agent/core/ngt/handler/grpc/update.go` 269 起 | `UpdateTimestamp` 入参校验、调用代理、返回码转换 |
| `pkg/agent/core/ngt/service/ngt.go` 1354–1359 | 刷新保护后委托 memstore |
| `pkg/agent/internal/memstore/data_manager.go` 141–248 | 比较时间、分叉队列状态、抬升映射、回退队列 |
| `internal/net/grpc/client.go` | `Do` 定向调用以及回调返回码 |

## 参考

- 上一篇[准入判定](<f29-replica-correction-admission.md>)：主副本如何进入纠偏、读错误如何阻止几个分支。
- [补齐、裁剪与原位更新对照](<f12-update-delete-then-insert.md>)：整向量的双方操作与只改时间的请求不能混用。
- [Vald 源码仓库](https://github.com/vdaas/vald)
- [gRPC Go status](https://pkg.go.dev/google.golang.org/grpc/status)：错误码和状态值区分方式。

## 与主核 / AI 的关系

对大模型或向量索引后台的借鉴是拆分“版本证据”和“内容载荷”。同 ID 的逻辑顺序可能需要抬升时间，但整份向量只需要搬一次；把只改元数据做窄接口，就让代理可以删去多余的整对象刷新。也必须分别定义当前值、队列未生效值和删除值；在数据库里同样要先判断这些状态才能解释重放顺序，不能只对单列做覆盖。主核可以复用这种明确列状态的判断排布，但不应把项目里只影响内存视图的时间戳修正误当作持久快照原子回滚。
