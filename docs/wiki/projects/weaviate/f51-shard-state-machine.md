---
project: weaviate
feature: shard-state-machine
title: 分片状态机：shardState 与本地就绪判定
page_type: feature
schema_version: 2
refs:
  - path: entities/storagestate/status.go
    symbols: [StatusReadOnly, StatusIndexing, StatusLoading, StatusLazyLoading, StatusReady, StatusShutdown, StatusUnavailable, StatusRecovering, ValidateStatus]
  - path: adapters/repos/db/shard_init.go
    symbols: [NewShard, NotifyReady, inheritResourcePressureReadOnly]
  - path: adapters/repos/db/shard_status.go
    symbols: [ShardStatus, GetStatus, getStatusUnlocked, isReadOnly, SetStatusReadonly, UpdateStatus, UpdateStatusIf]
  - path: adapters/repos/db/index.go
    symbols: [ensureShardLocallyReady, getShardForWrite, getShardForRead, getShardsStorageStatus, localShardStatus]
  - path: adapters/repos/db/resource_use.go
    symbols: [markShardReadOnly, markShardReady, reconcileShardResourcePressure]
---

# 分片状态机：shardState 与本地就绪判定

## 先讲个场景

集群刚重启，一个节点正在把某个分片的 LSMKV 桶、倒排段和向量索引逐个打开。这时候一条写请求路由到了这个分片：如果引擎不加分辨地写进去，一个还没建好倒排、向量索引还空着的分片就会收到对象，要么写坏索引结构，要么写完查不出来。Weaviate 的做法是给每个本地分片挂一个状态：分片刚构造出来时是 LOADING，加载完成由 `NotifyReady` 置为 READY；向量索引队列积压时对外呈 INDEXING；资源压力或人工干预会把它压成 READONLY；副本追赶期间还可能是 RECOVERING。读路径拿 `ensureShardLocallyReady` 把 LOADING / RECOVERING 的本地分片挡下，让调用方去副本重试；写路径靠 `isReadOnly` 拒绝 READONLY 分片的变更。这一页讲清这套状态机：状态全集有哪些、存在哪里、谁在推进它、读写各自在哪一道门被拒，以及"本地已就绪但集群别的节点还不知道"这个短暂窗口怎么处理。

## 一句话职责

本地分片状态机用一个 `ShardStatus{Status, Reason}` 描述分片此刻能不能服务：构造期置 LOADING、加载完 `NotifyReady` 置 READY，`GetStatus` 依据向量队列在 READY/INDEXING 间重算，`UpdateStatus` 把状态同步进桶；读路径 `ensureShardLocallyReady` 挡 LOADING/RECOVERING、写路径 `isReadOnly` 挡 READONLY，各节点状态经 `getShardsStorageStatus` 汇总成一张按节点索引的视图。

## 机制是什么

### 它解决什么

**第一，把"分片可用"从布尔量变成一组可解释的状态。** `entities/storagestate/status.go` 定义了八个状态常量：`READONLY`、`INDEXING`、`LOADING`、`LAZY_LOADING`、`READY`、`SHUTDOWN`、`UNAVAILABLE`、`RECOVERING`。它们不是装饰性的标签：`READONLY` 直接对应写拒绝，`LOADING` 和 `RECOVERING` 对应读拒绝，`LAZY_LOADING` 表示冷租户分片还没加载，`UNAVAILABLE` 是状态汇总时对不可达节点的兜底填值。有了这组状态，"这个分片现在能不能查"就有了一个各组件都能读的单一答案。

**第二，用 Reason 字段解释状态来源，避免状态互相踩踏。** `ShardStatus` 只有 `Status` 与 `Reason` 两个字段，但 Reason 是恢复逻辑的依据。`shard_status.go` 里定义了一组标准原因：`resource pressure`、`resource usage below threshold`、`manually set by user`、`shutdown`、`notify ready`、`a reindex migration could not re-arm its double-write mirror`。`markShardReady` 用 `UpdateStatusIf` 只在"当前是 READONLY 且原因恰好是 resource pressure"时才放回 READY——这样人工置的 READONLY 不会被资源扫描误解除。Reason 让同一个 READONLY 状态按来源分治。

**第三，读写走两道不同的门。** 写路径在分片对象内部：`isReadOnly` 看 `StatusReadOnly` 就返回带原因的 `ErrStatusReadOnlyWithReason`，对象落桶前先过这道门。读路径在 Index 层：`ensureShardLocallyReady` 看分片状态是 `StatusLoading` 或 `StatusRecovering` 且开启了副本（`replicationEnabled` 为真），就返回 `ErrUnprocessable`——注意这里刻意只挡读、不挡写，而且没有副本时照常放行，因为"没有副本可退"时拒绝只会让分片彻底不可服务。两道门的判据与失败语义都不一样，这是理解"状态机上线门槛"的关键。

### 它不解决什么

**不保证状态在集群里瞬时一致。** 每个节点各自维护本地分片的 `Status`，`getShardsStorageStatus` 遍历副本节点逐个问，远程节点超时就填 `UNAVAILABLE`。本地 READY 与远端仍报 INDEXING 之间必然有一个广播延迟窗口，状态机本身不消除这个窗口，读路由用副本集与版本号把它绕开。

**不负责数据搬迁与副本追赶。** `RECOVERING` 只是一个可观测状态，真正的副本恢复由复制状态机执行；状态机只负责标记"这个分片正在恢复，别查它"。

**不把 INDEXING 当硬拒绝。** `getStatusUnlocked` 在 READY/INDEXING 两态下会看向量队列：`ForEachVectorQueue` / `ForEachGeoQueue` 只要有一个 `queue.Size() > 0` 就把状态算成 INDEXING。但 `ensureShardLocallyReady` 只挡 LOADING/RECOVERING，所以 INDEXING 分片照样能读——它只是提示索引还没追平，不是不可用。

### 上下游是谁

- **状态定义层**：`entities/storagestate/status.go` 给出状态常量与 `ValidateStatus`——只有 READONLY/INDEXING/READY/SHUTDOWN 能通过校验写入。
- **分片层**：`adapters/repos/db/shard_init.go` 的 `NewShard` / `NotifyReady` 置初态与就绪态；`shard_status.go` 的 `GetStatus` / `UpdateStatus` / `isReadOnly` 管理状态与门槛。
- **资源管理层**：`adapters/repos/db/resource_use.go` 的 `markShardReadOnly` / `markShardReady` 按原因升降 READONLY。
- **Index 层**：`adapters/repos/db/index.go` 的 `ensureShardLocallyReady` / `getShardForWrite` / `getShardForRead` / `getShardsStorageStatus` 消费状态并做读写路由与汇总。

<figure class="wiki-viz" data-viz="weaviate-shard-state-machine" data-kind="step-machine" data-title="分片从初始化到就绪的状态推进过程图"></figure>

## 数据结构长什么样

### ShardStatus：状态加原因的两字段结构

`adapters/repos/db/shard_status.go` 的 `ShardStatus` 是全状态机的核心载体，只有两个字段：`Status` 是 `storagestate.Status`（底层是 string），`Reason` 是解释这次变更来源的短语。分片对象 `Shard` 里以 `status ShardStatus` 保存它，配一把 `statusLock sync.RWMutex` 保护；源码注释还特意区分了 `countedStatus`——它记录这个分片当前被计入哪个指标桶，空串表示未计数，与 `status.Status` 分开是为了"一次失败的更新不会让 release 去递减一个从未进入的桶"。这说明状态不只是一个显示字段，它同时驱动监控计量：`registerCountedStatus` / `moveCountedStatusUnlocked` / `releaseCountedStatus` 三者分别在初始化、变更、释放时维护 `weaviate_index_shards_total` 桶。

### Status 常量与可写入集合

`status.go` 里 `Status` 定义为 `type Status string`，八个常量取值就是大写字符串。`ValidateStatus(in string)` 只接受四个：`READONLY`、`INDEXING`、`READY`、`SHUTDOWN`，其余一律返回 `ErrInvalidStatus`。这是一个容易误解的点：`LOADING`、`RECOVERING`、`LAZY_LOADING`、`UNAVAILABLE` 虽然存在，却不能通过 `UpdateStatus` 写进去——LOADING 是在 `NewShard` 构造时直接赋给结构体的初态，RECOVERING 由 `localShardStatus` 在检测到 `IsShardRecovering` 时直接返回字符串，LAZY_LOADING 由冷分片判定得出，UNAVAILABLE 是状态汇总时对超时节点的填值。也就是说，状态机里"能写入的"和"能观测到的"是两个集合，后者比前者大。

### 分片对象的状态相关字段

`adapters/repos/db/shard.go` 的 `Shard` 结构体在第 345 行附近声明 `status ShardStatus` 与 `statusLock`。`ShardLike` 接口对外暴露 `GetStatus() storagestate.Status`、`GetStatusReason() string`、`UpdateStatus(status, reason string) error`、`UpdateStatusIf(cond, status, reason)`、`SetStatusReadonly(reason)`、`NotifyReady()` 这一组方法。上层 Index 只认接口，不碰字段——这让 `getShardsStorageStatus` 能同时处理真实分片、冷分片与恢复中分片，而不必知道具体类型。

### 按节点索引的状态汇总视图

`getShardsStorageStatus` 的注释直接给了形状：`map[string]map[string]string`，外层键是分片名，内层键是节点名，值是状态字符串，例如 `shard-0 → {node-0: READY, node-1: READONLY}`。第二返回值是 legacy 视图 `map[string]string`，按"第一个含该分片的节点、优先本机"折成单值。汇总时对每个副本节点：本机走 `localShardStatus` 取真实状态，超时节点填 `StatusUnavailable`，其余节点经远程客户端取。这张视图就是运维看到的"每个分片在每个节点上什么状态"的数据来源。

### 三态重算的判定路径

`getStatusUnlocked` 的重算逻辑值得单列：如果当前状态既不是 READY 也不是 INDEXING，直接返回原状态（LOADING/READONLY/RECOVERING 都不参与重算）；如果没有任何向量索引 `hasAnyVectorIndex()` 为假，也直接返回；否则从 READY 起步，遍历所有向量队列与地理队列，只要有一个 `Size() > 0` 就改为 INDEXING，并把结果写回 `s.status.Status`。注意这段重算只改内存里的状态值，不移动监控计数桶——源码注释写明"The gauge is not moved by the recompute, only by status writes"。这解释了为什么监控上的状态跃迁次数远少于状态被读取的次数。

## 怎么实现的

### 第 1 步：构造期先置 LOADING

`NewShard` 构造分片时，在结构体字面量里直接写 `status: ShardStatus{Status: storagestate.StatusLoading}`，紧接着调 `s.registerCountedStatus(storagestate.StatusLoading)` 把指标桶计入 LOADING。此刻分片还没打开 LSM 存储、没扫 changelog、没恢复迁移记录——源码随后才做 `sweepChangelogDir`、`initLSMStore`、`finalizeLegacyMigrations`、`reconcileMigrationRecords` 等步骤。把 LOADING 放在最前面，是为了让这段初始化期间任何进来的读都能被上层识别为"尚未就绪"。`NewShard` 还注册了一个 `defer recover()`：初始化 panic 会被转成错误并走 `cleanupPartialInit`，避免半初始化的分片留在分片表里。

### 第 2 步：加载完成由 NotifyReady 置 READY

分片初始化走到末尾会调 `s.NotifyReady()`，它的实现只有一行核心动作：`s.UpdateStatus(storagestate.StatusReady.String(), statusReasonNotifyReady)`，再打一条 startup 调试日志。`UpdateStatus` 内部先 `retryHeldMigrations(in)` 处理被迁移镜像占住的分片，再拿 `statusLock`，调 `updateStatusUnlocked`。后者用 `ValidateStatus(strings.ToUpper(in))` 校验，把 `s.status.Status` 与 `s.status.Reason` 一起改写，然后调 `s.store.UpdateBucketsStatus(targetStatus)` 把状态同步到底层桶——这一步让状态不只活在内存里，桶层也能据此拒绝或放行操作。若桶更新失败，`updateStatusUnlocked` 返回错误但内存状态已被改写，源码在这里记录 error 日志；这是状态机的一处"内存先行"取舍。

### 第 3 步：读路径的就绪门

`Index.ensureShardLocallyReady(shard ShardLike)` 是全页最关键的门槛，实现只有几行：取 `shard.GetStatus()`，若状态是 `StatusLoading` 或 `StatusRecovering` 且 `i.replicationEnabled()` 为真，就返回 `enterrors.NewErrUnprocessable(fmt.Errorf("local %s shard is not ready", shard.Name()))`；否则返回 nil。两个细节必须看清：一是它只挡读，不挡写；二是 `&& i.replicationEnabled()` 这个合取——副本因子为 1 时，即使分片在 LOADING 也照常放行，因为没有别的副本可以退。这个函数的调用点遍布按 ID 取对象、批量取、聚合、搜索等只读路径，每个入口在真正下沉到 `shard.ObjectByID` 之前先过一次。

### 第 4 步：写路径的只读门

写路径不走 `ensureShardLocallyReady`，而是在分片内部用 `isReadOnly()` 拦。`isReadOnly` 拿 `statusLock` 后只判一个条件：`s.status.Status == storagestate.StatusReadOnly`，成立就返回 `storagestate.ErrStatusReadOnlyWithReason(s.status.Reason)`，把原因带进错误。分片的对象变更方法在入口先调它。`SetStatusReadonly(reason)` 只是 `UpdateStatus(StatusReadOnly.String(), reason)` 的一层包装。于是 READONLY 是唯一硬拒写的状态——LOADING、INDEXING、RECOVERING 都不拦写，这与读门恰好互补。

### 第 5 步：资源压力按原因升降

`resource_use.go` 的 `markShardReadOnly` / `markShardReady` 展示 Reason 的实际用法。`markShardReady` 先定义一个闭包 `heldByResourcePressure`，要求"当前是 READONLY 且 Reason 等于 statusReasonResourcePressure"，再把它交给 `shard.UpdateStatusIf(heldByResourcePressure, StatusReady.String(), statusReasonResourceRecovery)`。`UpdateStatusIf` 把"判断条件"和"写入"放在同一次 `statusLock` 获取里，源码注释明确说这是为了防止两次写入之间被其他 writer 改掉状态而覆盖。因此人工置的 READONLY（reason 是 `manually set by user`）不会被资源扫描自动解除。`reconcileShardResourcePressure` 在分片刚发布时按当前压力标志调用两者之一，冷分片跳过——因为改状态会强制加载它。

### 第 6 步：状态汇总与远程视图

`getShardsStorageStatus` 遍历 `SchemaReader.Shards(className)` 拿到的分片名，对每个分片再 `ShardReplicas` 拿副本列表，用 `errgroup` 并发探测。本机节点走 `localShardStatus`：它先 `shardForStatusRead`，若 `enterrors.IsShardRecovering(err)` 返回 `StatusRecovering`，冷分片返回 `StatusLazyLoading`，最后 `shard.GetStatus().String()`。远程节点若出现在 `TimedOutPeersFrom(ctx)` 的超时集合里，直接填 `StatusUnavailable`。第二返回值 legacyStatus 优先取本机状态，用于兼容旧接口。这张视图让"本地 READY、远端 INDEXING"的差异变成可查询的数据，而不是藏在各自内存里的秘密。

### 第 7 步：副本集过滤与本地状态互补

读路由还有一道与状态无关的过滤：`getShardForRead` 调 `router.GetReadReplicasLocation` 拿可读副本集，若本机节点不在其中就返回 nil shard，让上层把请求转发到副本。这与 `ensureShardLocallyReady` 形成互补：前者按"我是不是被选中的副本"过滤，后者按"我这个副本是否已经就绪"过滤。`localShardStatus` 里也有一处类似判断——多租户分区开启时，用 `r.FilterOneShardReplicasRead` 检查本机是否在可读副本里，不在就返回空串。两道判断的共同目标是：宁可让请求去一个就绪的远端副本，也不要打在一个本地未就绪的分片上。

<figure class="wiki-viz" data-viz="weaviate-shard-not-ready-gate" data-kind="flow-chart" data-title="状态未就绪拒绝写入与读取的分叉判定流程图"></figure>

## 一次操作里数据怎么变

一次"节点重启后查一个刚加载的分片"的完整链条：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 构造分片 | `NewShard` | 结构体字面量直接置 `StatusLoading` |
| 计入监控 | `registerCountedStatus(Loading)` | 指标桶与状态同步 |
| 加载资源 | `initLSMStore` / 恢复迁移记录 | 此刻分片存在但不可查 |
| 置就绪 | `NotifyReady` → `UpdateStatus(READY, "notify ready")` | `ValidateStatus` 校验后写桶 |
| 读门判定 | `ensureShardLocallyReady` | LOADING/RECOVERING + 有副本才拒 |
| 状态汇总 | `getShardsStorageStatus` → `localShardStatus` | 各节点状态汇成按节点索引的 map |

### 从 LOADING 到 READY 之间发生了什么

`NewShard` 把状态置成 LOADING 之后，串行做了一串重活：打开 metadataDB、新建向量 manifest、扫 changelog 目录、初始化 LSM store、收尾旧格式迁移、对账迁移记录、恢复迁移覆盖层、确认不再存在的属性索引桶被移除，最后才是初始化向量索引。只有这些全部成功走到末尾，`NotifyReady` 才被调用。任何一个中间步骤失败，`defer recover()` 与错误分支会调 `cleanupPartialInit` 清理半初始化状态，分片不会以 READY 形态留在分片表里。"刚启动时查不到数"的真相就在这里：分片对象可能已经建好，但只要没走到 `NotifyReady`，状态就是 LOADING，有副本时读门会把它挡下。

### READY 与 INDEXING 之间为什么来回翻

`GetStatus` 不是简单返回字段值，它在 READY/INDEXING 两态下会重算。假设分片已 READY，用户导入一批向量，向量索引队列 `VectorIndexQueue` 出现积压，`queue.Size() > 0` 让 `getStatusUnlocked` 把状态算成 INDEXING；导入结束、队列被消费干净，下一次 `GetStatus` 又算回 READY。这个翻转完全在内存里发生，不动 `countedStatus` 指标桶，也不调用 `store.UpdateBucketsStatus`——所以它不改变写权限（两态都不被 `isReadOnly` 拦），只是给状态查询一个"索引是否追平"的信号。

### 一次人工置只读如何被解除

运维把分片置为 READONLY，Reason 记为 `manually set by user`。随后资源扫描跑起来：若此时 `resourceScanState.isReadOnly` 为假，`markShardReady` 的 `heldByResourcePressure` 闭包判定失败——因为 Reason 不是 `resource pressure`——于是 `UpdateStatusIf` 什么都不做，分片保持人工只读。只有当初确实是资源压力置的只读，`markShardReady` 才会把它放回 READY，Reason 改为 `resource usage below threshold`。这个"按原因而非按状态"的解除策略，是 Reason 字段存在的全部意义。

### 本地与远端状态不一致时会发生什么

假设 node-0 的分片刚 `NotifyReady` 变 READY，但 node-1 上的副本还在 INDEXING，广播尚未到达。`getShardsStorageStatus` 会如实返回 `{shard-0: {node-0: READY, node-1: INDEXING}}`，这是最终一致元数据在状态视图上的体现。读请求若被路由到 node-1，先过 `ensureShardLocallyReady`——INDEXING 不在拒绝集合里，node-1 照常服务；若 node-1 还在 LOADING 且有副本，`ErrUnprocessable` 会让调用方换一个就绪副本。所以状态机处理不一致窗口的方式不是"等完全一致"，而是"按本地状态做局部判定，配合副本集过滤把请求导向可用节点"。

<figure class="wiki-viz" data-viz="weaviate-shard-local-remote-state" data-kind="state-diff" data-title="本地就绪与远程已知的状态不一致窗口图"></figure>

## 关键取舍

**拒读窄、拒写准。** `ensureShardLocallyReady` 只挡 LOADING/RECOVERING 且仅在有副本时挡，避免单副本节点在恢复期彻底不可服务；`isReadOnly` 只挡 READONLY 一个状态。两道门都很窄，代价是 INDEXING 分片可能在索引未追平时返回次优结果——这是用"可用性优先"换"结果新鲜度"的明确取舍。

**内存先行、桶同步随后。** `updateStatusUnlocked` 先改 `s.status.Status` 再调 `store.UpdateBucketsStatus`，若桶更新失败内存已变。换来的好处是状态切换不会被桶层的慢操作拖延；代价是失败路径下内存与桶可能短暂错位，靠 error 日志与后续重试收敛。

**按原因而非按状态解锁。** `UpdateStatusIf` 把条件判断与写入放在同一把锁 acquisition 内，Reason 决定谁能解除 READONLY。这避免了不同来源的只读互相踩踏，代价是调用方必须正确维护 Reason——一个写错的 Reason 会让分片永远停在 READONLY。

**状态可观测但不保证瞬时一致。** `getShardsStorageStatus` 让每个节点的状态都能被查到，远程超时填 UNAVAILABLE；代价是这张视图天然滞后于本地真实状态，不能作为"分片此刻一定可读"的强判据。

## 边界与常见误解

**误解一：以为 LOADING 分片会拒绝写入。** 不。`isReadOnly` 只认 `StatusReadOnly`；LOADING 不拦写，拦的是有副本时的读。

**误解二：以为 `ensureShardLocallyReady` 在所有情况下都拒未就绪读。** 不。它带 `&& i.replicationEnabled()` 条件，副本因子为 1 时即使 LOADING/RECOVERING 也放行——没有副本可退时拒绝只会让分片不可用。

**误解三：以为 INDEXING 是不可服务状态。** 不。INDEXING 只表示向量队列有积压，`GetStatus` 在 READY/INDEXING 间重算，读门不挡它，写门也不挡它。

**误解四：以为 LOADING / RECOVERING 能通过 `UpdateStatus` 写进去。** 不。`ValidateStatus` 只接受 READONLY/INDEXING/READY/SHUTDOWN；LOADING 是构造期直接赋值，RECOVERING/UNAVAILABLE/LAZY_LOADING 都是判定或汇总时算出的观测值。

**误解五：以为资源压力解除会把所有 READONLY 分片放开。** 不。`markShardReady` 只解除 Reason 为 `resource pressure` 的那批，人工置的 READONLY 保持不动。

**误解六：以为 `GetStatus` 重算会更新监控计数。** 不。源码注释明确写 gauge 只随 status writes 移动，重算不改 `countedStatus`。

**误解七：以为本地 READY 就等于集群所有副本 READY。** 不。每个节点独立维护状态，`getShardsStorageStatus` 看到的按节点视图天然有广播延迟窗口，读路由靠副本集过滤与就绪门兜底。

**误解八：以为状态汇总视图能当强一致判据。** 不。远程节点一旦超时就被填成 UNAVAILABLE，这只表示"这次没探到"，不代表它真的坏了；视图滞后于本地真实状态，查询路由按本地判定与副本集过滤决定去哪，而不是等这张表全部 converge。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/storagestate/status.go` | `Status` / `ValidateStatus` | 状态常量全集与写入校验 |
| `adapters/repos/db/shard_init.go` | `NewShard` / `NotifyReady` | 构造期置 LOADING、加载后置 READY |
| `adapters/repos/db/shard_status.go` | `ShardStatus` / `GetStatus` / `isReadOnly` / `UpdateStatusIf` | 状态载体、三态重算、写门、按条件更新 |
| `adapters/repos/db/index.go` | `ensureShardLocallyReady` / `getShardsStorageStatus` / `localShardStatus` | 读门、按节点状态汇总、本地状态判定 |
| `adapters/repos/db/resource_use.go` | `markShardReadOnly` / `markShardReady` | 按原因升降资源压力只读 |

## 参考

- [Weaviate 文档：架构与分片](https://docs.weaviate.io/weaviate/concepts/architecture)：分片与副本在集群中的分布说明。
- [Weaviate 源码：entities/storagestate/status.go](https://github.com/weaviate/weaviate/blob/main/entities/storagestate/status.go)：状态常量与 ValidateStatus 的权威定义。
- [Weaviate 源码：adapters/repos/db/shard_status.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_status.go)：ShardStatus、读镇重算与写门实现。

## 与主核 / AI 的关系

分片状态机是"用显式状态替代隐式假设"的范例：把"这个分片能不能服务"从调用方的猜测变成一个带原因、可汇总、可按条件演进的状态对象。对 AI 工程有三条可迁移经验。其一，**状态要带来源**——Weaviate 用 Reason 区分同样是 READONLY 的人工锁与资源压力锁，让自动恢复只解除该解除的那类；LLM 服务的限流、降级开关同样该记录"谁置的"，否则自动巡检会误开人工关停的闸门。其二，**读写可以用不同的就绪判据**——读门挡未就绪副本、写门挡只读副本，两道门窄而准，比一个笼统的"healthy"布尔量更贴合真实故障模式；向量检索服务的在线/离线流量分层也可照此设计。其三，**本地判定配合最终一致的集群视图**——`getShardsStorageStatus` 不追求瞬时一致，而是让每个节点按本地状态做决定、把请求导向可用副本；分布式推理集群做健康检查时也该接受"视图滞后"，用副本过滤而不是等全局收敛来处理短暂不一致。
