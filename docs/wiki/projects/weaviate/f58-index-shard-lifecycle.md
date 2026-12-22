---
project: weaviate
feature: index-shard-lifecycle
title: 本地索引状态：Index 与 Shard 的启动、就绪与关闭
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/index.go
    symbols: [Index, initAndStoreShards, initShard, initLocalShardWithForcedLoading, loadOrPromoteShard, Shutdown, drop, dropShards, UnloadLocalShard, unloadLocalShard, requestCycleStops, ForEachShard, ForEachLoadedShard, pinLoadedShard, getLoadedShard, withShardForWrite, getOptInitLocalShard]
  - path: adapters/repos/db/shard_lazyloader.go
    symbols: [LazyLoadShard, NewLazyLoadShard, loadIfCold, mustLoad, loadedShard, currentShard, Shutdown, drop, GetStatus]
  - path: adapters/repos/db/shard_init.go
    symbols: [NewShard, cleanupPartialInit, NotifyReady, inheritResourcePressureReadOnly]
  - path: adapters/repos/db/shard_init_lsm.go
    symbols: [initNonVector, initLSMStore]
  - path: adapters/repos/db/shard_init_vector.go
    symbols: [initShardVectors, initVectorIndex, vectorIndexConfigsByStorage]
  - path: adapters/repos/db/shard_shutdown.go
    symbols: [shutdownOrRestoreShard, restoreShardIfStillAlive, shardKnownShut, shardStillAlive, shardTeardownError, ShardUnloadOutcome, ShardUnloadOutcomeRefusedInUse, ShardUnloadOutcomeTorn, preventShutdown, refCountSub, drainRefsForDrop, Shutdown, performShutdown]
  - path: adapters/repos/db/shard_status.go
    symbols: [ShardStatus, registerCountedStatus, releaseCountedStatus, GetStatus, UpdateStatus, UpdateStatusIf, SetStatusReadonly, updateStatusUnlocked, isReadOnly]
  - path: adapters/repos/db/shard.go
    symbols: [Shard, ShardLike]
  - path: adapters/repos/db/shard_drop.go
    symbols: [drop]
  - path: adapters/repos/db/shard_lazyloader.go
    symbols: [LazyLoadShard, NewLazyLoadShard, loadIfCold, drop, mustLoad, dropUnloadedVectorIndex]
  - path: entities/storagestate/status.go
    symbols: [Status, StatusLoading, StatusReady, StatusIndexing, StatusReadOnly, StatusShutdown, StatusLazyLoading, ValidateStatus]
---

# 本地索引状态：Index 与 Shard 的启动、就绪与关闭

## 先讲个场景

节点重启时，它要恢复的不只是"打开几个文件"：一个 Collection 可能有一堆分片（多租户时每个租户一片），每片要建 LSM 桶、打开 HNSW 图、恢复提交日志、跑完迁移、再把状态从 `LOADING` 推到 `READY`。如果是惰性模式，绝大多数分片根本不会在这一刻加载——它们只是占着一个"冷"的占位，等第一次被访问才真正建起来。

而当你要停用一个租户、卸载一片，或者整个集合被删除时，问题反过来了：一个分片此刻可能正被一批查询引用着、向量队列里还有待提交的项、提交日志还没刷、LSM memtable 还没合段。这时候关早了，就是读到半截状态或句柄悬空；关晚了或者并行关，就是同一目录被开两次。这一页要讲清 `Index` 与 `Shard` 这对本地对象的生命周期：先看它们各持有什么，再看启动时按什么次序建、什么时候才对外可见，最后看关闭与删除时每一层按什么次序收尾。

<figure class="wiki-viz" data-viz="weaviate-shard-owner-graph" data-kind="graph-relate" data-title="Index 持有 Shard，Shard 持有桶与向量索引"></figure>

<figure class="wiki-viz" data-viz="weaviate-shard-boot-steps" data-kind="step-machine" data-title="开一个分片：从空对象到可服务的推进过程"></figure>

<figure class="wiki-viz" data-viz="weaviate-shard-close-flow" data-kind="flow-chart" data-title="关一个分片：先关回调，再关队列与索引，最后关存储"></figure>

## 一句话职责

`Index` 是本节点上一个集合的索引本体，持有该集合所有分片的 `shards` 表与共享配置；每个分片由 `*Shard` 或 `*LazyLoadShard` 表示（`ShardLike` 接口），一个 `Shard` 持有自己的 `lsmkv.Store`、各命名向量的 `VectorIndex`、地理属性索引、属性长度追踪器与 `metadataDB`，其 `ShardStatus` 从 `LOADING` 经 `NotifyReady` 到 `READY`（或由资源压力/手工切到 `READONLY`、由关闭切到 `SHUTDOWN`）。

## 机制是什么

### 三层对象与一个接口

`Index` 是一个 Go 结构体，字段很多但语义清晰：`shards shardMap`（内部是带按名字分片锁的 `sync.Map` 包装）、`Config`（含类名、向量索引配置、`EnableLazyLoadShards` 等）、`centralJobQueue`、`scheduler`、`cycleCallbacks`、`shardCreateLocks`（按分片名的锁数组）、`backupLock`、`closeLock`、`closed`、`inflight`（正在进行的读请求计数）、`closeRequestedCtx`/`closingCtx`/`closeReqOnce`。前几项决定"分片怎么被创建和查找"，后几项决定"集合被关或删时怎么把请求拦住"。

`Shard` 是真正干活的：它持有 `index *Index`、`class *models.Class`、`store *lsmkv.Store`、`vectorIndexes` 与 `geoProps`、`propertyIndices`、`metadataDB`、`counter`（计数字段）、`status ShardStatus`、`shut atomic.Bool`、`shutdownLock *sync.RWMutex`、`shutdownRequested atomic.Bool`、`inUseCounter atomic.Int32`、`shutCtx`/`shutCtxCancel`、`migrationRecords` 等。

`LazyLoadShard` 是冷占位：它只保存 `shardOpts *deferredShardOpts` 与一个 `shard atomic.Pointer[Shard]`（为 nil 表示冷），以及一把 `mutex`。它的几乎所有方法都遵循两种模式之一：`mustLoad(ctx)` 冷则加载、失败则 panic；`loadIfCold(ctx)` 冷则加载、返回 `(shard, built, err)`。`ShardLike` 把两者统一成同一接口（含 `drop()`、`Shutdown(ctx)`、`GetStatus()` 等），`Index` 只面向接口编程。

### 状态：ShardStatus 与它的"视图"

`ShardStatus{Status storagestate.Status, Reason string}` 是分片对外的状态。取值来自 `storagestate`：`LOADING`、`READY`、`INDEXING`、`READONLY`、`SHUTDOWN`，以及惰性对话时 `LazyLoadShard.GetStatus` 给出的 `LazyLoading`。`Reason` 有约定的字符串常量：资源压力、资源恢复、手工设置、关闭、`NotifyReady`、以及迁移镜像未武装。

值得注意的是 `Shard.GetStatus` 不是简单读字段：当状态是 `READY` 或 `INDEXING` 且存在向量索引时，它重算——只要任一向量队列或 geo 队列非空，对外就报 `INDEXING`。所以一个刚 `NotifyReady` 的分片，如果还有未消化的向量写入，对外看到的是 `INDEXING` 而不是 `READY`。`UpdateStatus` 会先调 `retryHeldMigrations`，再在 `statusLock` 下校验状态字、把新状态写进 `s.store.UpdateBucketsStatus(targetStatus)`，最后把 old→new 反映到指标计数器 `countedStatus`。

`READONLY` 的拦截在 `Shard.isReadOnly`：仅当状态恰好是 `READONLY` 时返回带 reason 的错误。所以状态机的"卡住"是显式的——写入路径每次都会问它。

## 数据结构长什么样

### Index 侧：分片表与几把锁

```
type Index struct {
    Config ...
    shards          shardMap          // 名字 → ShardLike（cold / loaded / recovering）
    shardCreateLocks ...              // 按分片名的互斥锁
    backupLock      ...               // 备份期间防卸载
    closeLock       sync.RWMutex      // enterRead/beginClose
    closed          bool
    inflight        ...               // 读者计数
    centralJobQueue chan job
    scheduler       *queue.Scheduler
    cycleCallbacks  indexCycleCallbacks
    allShardsReady  atomic.Bool
    ...
}
```

`shards` 里的值有四种可能：冷 `*LazyLoadShard`、已加载 `*Shard`、以及恢复中的占位 `*RecoveringShard`；名字取对应租户名（多租户）或集合默认分片名。`cycleCallbacks` 里的 compaction/flush/vector/geo 周期是这个集合所有分片共享的后台周期，`requestCycleStops` 在关闭时统一 Stop 它们。

`Index.Shutdown` 与 `Index.drop` 的区别是理解"关闭 vs 删除"的关键：

- `Shutdown` 先把 `closeRequestedCtx` 取消并标 `beginClose`（此后新读请求被 `enterRead` 拒），再 `requestCycleStops()` 让周期别再启动新的 compaction/flush；然后并行对每个分片调 `shard.Shutdown(ctx)`（`backupLock.RLock(name)` 持有保护）；最后 `waitForCycleStops` 等周期回调退出。不删任何数据。
- `drop` 走 `beginClose` 后对每个分片 `LoadAndDelete` 出表再 `shard.drop()`（并行、受 `backupLock` 与 `shardCreateLocks` 保护），接着停周期（1 秒预算，超时不算失败），再 `renameForAsyncDelete(i.path())` 把整个索引目录改名并异步 `RemoveAll`。数据从这一刻起不可达。

### Shard 侧：一个分片装了什么

```
type Shard struct {
    index *Index; name string; class *models.Class
    store        *lsmkv.Store     // 对象桶 / 属性桶 / 倒排桶 / 二级索引
    vectorIndexes ...              // 按命名向量，HNSW / flat / dynamic / nof
    geoProps     ...
    propertyIndices ...
    metadataDB   *shardmeta.DB     // 分片自有 Bolt 文件 index.db
    manifest     *vectormanifest.Manifest // 向量清单：名字 ↔ 存储目录
    counter      *indexcounter.Counter
    status       ShardStatus       // 初值 StatusLoading
    shut         atomic.Bool
    shutdownLock *sync.RWMutex
    shutdownRequested atomic.Bool
    inUseCounter atomic.Int32
    shutCtx context.Context; shutCtxCancel context.CancelCauseFunc
    teardownErr  error             // 深层 teardown 失败后粘住
    metricsRegistered atomic.Bool
    ...
}
```

### 状态、计数与失败标记之间的对应

| 字段 / 概念 | 在哪里 | 语义 | 谁读 |
|---|---|---|---|
| `status.Status` | `Shard.status` | 对外状态：LOADING→READY/INDEXING↔READONLY→SHUTDOWN | `isReadOnly`、`GetStatus`、管理接口 |
| `countedStatus` / `metricsRegistered` | `Shard` | 该分片是否已在指标里被计为 loaded/unloaded | `UpdateStatus`、`FinishUnloadingShard` |
| `shut` | `Shard` | 已进入关闭（不可逆）；关闭完成后才为真 | `performShutdown`、`preventShutdown`、`shardStillAlive` |
| `teardownErr` | `Shard` | 关闭中途失败后写下，用于把"撕裂"与"干净关闭"区分开 | `shardKnownShut`、`shardTeardownError`、`shardTeardownError` |
| `inUseCounter` | `Shard` | 当前被多少个请求 pin 住 | `performShutdown`、`drainRefsForDrop` |
| `shutdownRequested` | `Shard` | 已有人要求关；引用归零时自动补跑 | `preventShutdown`、`refCountSub` |
| `dropRequested` | `Shard` | 已进入 drop 流程 | `preventShutdown`、`drainRefsForDrop` |

`Index` 侧也有对应的三组：`closeRequestedCtx`（已请求关闭，read 准入开始拒绝）、`closingCtx`（teardown 已开始，`closeCause` 读它）、`closed`（已完成）。`closeRequestedCause` 优先读请求侧，`closeCause` 读关闭侧；前者让"刚提交删除、teardown 尚未开始"的窗口里也能识别集合已判死。

### 把这些字段串成两条链来看

第一条链是**"能不能用这个名字找到分片"**：`Index.shards` 从名字映射到 `ShardLike`，而 `ShardLike` 可以是活 `*Shard`、冷 `*LazyLoadShard`、或恢复中的 `*RecoveringShard` 包装。名字的来源是 schema（租户名或默认分片名），所以同一个名字在不同节点的表里可能有三种状态之一。`initLocalShardWithForcedLoading` 拿到名字后做的判断都围绕这条链：有没有表项、表项是否被撕裂（`shardTeardownError`）、是否已干净关闭（`shardKnownShut`）、需要强制加载吗（`mustLoad`）；拿不到就经 `initShard` 建新实例并 `publishShard`。`UnloadLocalShard` 做的是反向：`LoadAndDelete` 把名字从表里拿走，失败时再判断要不要放回。所以"在表里"不等价于"活着"，"加载"不等价于"在表里（有一步在构造时才写入）"——这两条注释在源码里被反复强调。

第二条链是**"一个请求如何把分片钉住直到释放"**：`Index.enterRead` 对 `closeLock.RLock` 持读锁并 `inflight.Add(1)`，`exitRead` 扣减；之后才 `shardCreateLocks.Lock(name)` 取分片，拿到后 `preventShutdown` 在 `shutdownLock.RLock` 下检查 `shutdownRequested`/`dropRequested`/`shut` 三个标志、对 `inUseCounter` 加一，并返回一个幂等的 release 闭包（用 `CompareAndSwap` 防重复释放把计数打到负数）。请求结束时 release 释放计数，若它恰好把计数减到 0 且 `shutdownRequested` 为真，这次释放的调用方就在自己的路径上补跑 `performShutdown`。对应的三层字段就是 `inflight`（Index 级，挡整个集合关闭）、`inUseCounter`（Shard 级，挡单分片关闭）、`shutdownLock`/`dropRequested`/`shut`（决定谁有权跑 `performShutdown`）。

第三条是**"失败的痕迹留在哪里"**：`teardownErr` 在 `Shard` 上、`ShardTeardownError` 函数读它、`shardKnownShut` 也读它；`Index` 侧则把失败映射为 `ShardUnloadOutcomeTorn`。这里有个容易忽略的细节：`Shard.Shutdown` 对 `errTeardownFailed` 用 `backoff.Permanent`，不再耗尽剩余重试；`teardownErr` 一旦记下，后续 `performShutdown` 入口也检查它并直接返回同样的失败——二者共同保证"撕裂"是一个粘性状态而不是一次可重试错误。

| 想回答的问题 | 应该读哪个字段 | 不要拿什么代替 |
|---|---|---|
| 这个分片此刻是否可对外服务 | `status.Status`（`GetStatus` 重算后）| `shut`、是否在 `shards` 表里 |
| 这个分片是否已在指标数里 | `countedStatus`、`metricsRegistered` | `status` |
| 能不能把它关掉 | `inUseCounter`、`shutdownRequested`、`dropRequested` | `shardCreateLocks` |
| 关失败了怎么办 | `teardownErr` + `ShardUnloadOutcome` | `Backoff` 是否耗尽 |
| 这个冷分片是否可安全驱逐重建 | `shardKnownShut`、`shardTeardownError` | `shards.Load != nil` |

## 怎么实现的

### 第 1 步：Index 构造时按配置枚举分片

`initAndStoreShards` 在 Index 构造函数末尾调用（此时还没有并发对手，所以注释说不用 `shardCreateLocks`）。它先看命名空间状态 `namespaces.ShardsShouldBeOpen(state)`：挂起或删除中的命名空间不开任何分片，直接 `allShardsReady = true` 返回；挂起状态还会走 `recoverMissingShardsWhileSuspended`。正常状态先 `readLocalShards(className)` 把磁盘上的分片分成 `openLocalShards`（schema 说该开）与 `coldLocalShards`（schema 说关、但目录还在）；`coldLocalShards` 的目录会被重命名挪走。

随后对每个 open 的分片，最优先看 `recoverShardFromPeerIfNeeded`：目录缺失且自恢复开着时交给恢复编排器，并把该分片计入 lazy，避免启动进度卡住。否则在 `eg`（并发度 `_NUMCPU`）里分三种情况：`EnableLazyLoadShards` 为真时只 `ensureShardDir` 再 `Store` 一个 `NewLazyLoadShard`；空分片且允许跳加载时也惰性；默认则 `Acquire` 加载许可、`NewShard` 真正加载、`promMetrics.NewLoadedShard` 再 `shards.Store`。

### 第 2 步：拿到分片名的入口——锁、表、pin

请求按名字拿分片时走 `getOptInitLocalShard(ctx, shardName, ensureInit, caller)`：先 `enterRead`（若 Index 正在关/删则失败），再 `shardCreateLocks.Lock(shardName)`，从 `shards.Load(name)` 取。命中的处理分三档：

1. `shardTeardownError(shard) != nil`（撕裂）：直接返回错误，不重建。
2. `shardKnownShut(shard)`：干净关过的，`evictShutShard` 从表里删掉再往下走——重建一个新实例。
3. 还在（活或冷）：按 `mustLoad` 决定要不要 `loadOrPromoteShard`（强制加载），否则返回现有的冷占位。

没命中就 `initShard` 新建：`disableLazyLoad = mustLoad || !EnableLazyLoadShards`；懒时 `NewLazyLoadShard`，否则 `NewShard`。建好后 `publishShard` 写进表。

拿到之后请求还要 pin 住：`pinResidentShard` / `getLoadedShard` 返回一个 `release` 函数，它内部调 `Shard.preventShutdown()`——后者在 `shutdownLock.RLock` 下检查 `shutdownRequested`/`dropRequested`/`shut`，通过则 `inUseCounter.Add(1)`。这样在请求持有引用期间关分片会看到 `errShardStillInUse` 并等待，而不是把 memtable 拆掉。

顺带一句 `getLoadedShard` 的注释：真正保活的是引用计数而不是 `shardCreateLocks`，因为请求不该拿着创建锁跑完整次查询。

### 第 3 步：NewShard 的构造顺序

`NewShard` 是一个很长的函数，顺序本身是有意义的：

1. 清掉上次未加载分片留下的 usage 文件与已删向量索引的残留；建指标；`status = StatusLoading`；`shutCtx` 从这里出生。
2. `defer` 里挂两个保险：`recover()` 把 panic 转成错误；`err != nil` 时用 120 秒新上下文 `cleanupPartialInit`（本质是 Shutdown）清半成品，并 `entsentry.CaptureException`。
3. 建分片目录、打开 `metadataDB`（Bolt，带 flock 超时），用它建 `vectormanifest`；`sweepChangelogDir` 清残留变更日志。
4. 同步 `initLSMStore`：建 `lsmkv.Store` 并加载桶。
5. `finalizeLegacyMigrations` / `reconcileMigrationRecords` / `restoreMigratedOverlays`：把迁移记录里已切换的目录名处理完；删除不存在的属性索引桶；把在飞的 rangeable 迁移标为未就绪。
6. `initNonVector`：见下；再 `clearDroppedVectorDimensions`（需要 dimensions 桶）。
7. `initShardVectors`：见下。
8. `NotifyReady()`；`inheritResourcePressureReadOnly`（如果全局资源扫描正把 DB 判为只读，新分片也立刻 READONLY）；最后 `armRecoveredMigrations`，失败则 `holdReadOnlyForUnarmed`。

### 第 4 步：initNonVector 与 initShardVectors 里"先谁后谁"

`initNonVector` 在一个 errgroup 里并行起 `initObjectBucket` 与 `initProplenTracker`，同时准备属性列表：geo 属性存在时先等一轮，因为 geo 索引要依赖对象桶；然后 `initProperties(eg, class)` 把属性桶也挂到同一个 eg 上并行打开。eg.Wait 后做维度重索引、属性长度重算，再按 `asyncReplicationStateForShard` 决定加载或丢弃 hashtree。

`initShardVectors` 的次序更值得注意：先从 `index.GetVectorIndexConfig("")` 与 `getTargetVectorIndexConfigs()` 取全部向量配置，剔除 `droppedVectorNames`，再按 `vectorIndexHasStorage` 分出要落盘的与跳过落盘的（`Skip` 的 HNSW 走 `noop`）。然后是：

```go
entries, firstLoad, err := s.manifest.Open(ctx, active, dropped)   // 列表先说清每个索引在哪
if firstLoad { newCompressedVectorsMigrator(...).do(s, entries) } // 新布局迁移
for _, e := range entries { s.createVectorIndex(...) }            // 逐个建
for name, cfg := range skipped { s.createVectorIndex(...) }       // 跳过的也占个槽
s.manifest.Ready(active)
```

这一段的注释把理由讲明白了：manifest 说每个索引住在哪，没理清之前什么都不打开。`createVectorIndex` 再调 `initVectorIndex`——按 `IndexType()` 分支到 `hnsw.New` / `flat.New` / `dynamic.New` / `hfresh`；HNSW 与 dynamic 分支各自启动 `vectorCommitLoggerCycle` 与 `vectorTombstoneCleanupCycle` 并传 `MakeCommitLoggerThunk`；被 `Skip` 的 HNSW 直接用 `noop.NewIndex()`。

### 第 5 步：就绪之后状态还会变

`NotifyReady` 只是 `UpdateStatus(READY, statusReasonNotifyReady)`，把桶也一起置为 READY。之后：
- 资源压力扫描把 DB 判为只读时，`SetStatusReadonly(statusReasonResourcePressure)` 将分片置 READONLY；压力退去后 Webhook/恢复逻辑用带 reason 的 `UpdateStatusIf` 转回。
- `migrationMirrors` 未武装的迁移会挡住非 READONLY 的状态变更：`updateStatusUnlocked` 在 `targetStatus != StatusReadOnly && len(heldUnarmed()) > 0` 时直接返回错误，不让你从 READONLY 回头。
- 关闭时 `UpdateStatus(SHUTDOWN, statusReasonShutdown)` 在 `store.Shutdown` 之前写。
- 惰性模式：`LazyLoadShard.GetStatus` 在 `shard == nil` 时报 `StatusLazyLoading`；`GetStatusReason` 同理。

### 第 6 步：优雅关闭的步骤与每一层的保护

关闭入口有两个：`Index.Shutdown`（整集合）与 `DB.UnloadShard`→`Index.UnloadLocalShard`（单片）。两者都最终落到 `shard.Shutdown(ctx)`。困难在于"还能被引用时怎么办"，`Shard.Shutdown` 的答案整套写在 `shard_shutdown.go`：

1. **先记意图**：`shutdownRequested.Store(true)`，然后 `backoff` 重试 `performShutdown`（200ms 常数退避 × 10，约 2 秒，注释说可配置）。
2. **引用保护**：`performShutdown` 拿 `shutdownLock` 后若 `inUseCounter.Load() > 0` 返回 `errShardStillInUse`，不置 shut。重试耗尽后，`Shutdown` 会把 `shutdownRequested` 清掉——但**保留** `errShardStillInUse` 这一条：已有 pin 的请求释放时 `refCountSub` 检查到 `shutdownRequested` 为真，就在释放路径上再调一次 `performShutdown`（“延迟关闭”）。这就是为什么这个开关不能被简单清掉。
3. **一旦开始就必须走完**：置 `shut=true` 后，`performShutdown` 把 ctx 的取消去掉只保留 deadline（`context.WithoutCancel` 再 `WithDeadline`），因为中途停下会在“已报 shut”的分片上留下没刷的桶。
4. **按层次反序关**：先 `GetPropertyLengthTracker().Close()`，再 `Unregister` 所有周期回调（compaction、flush、vector、geo），再对每个向量队列 Flush+Close、geo 队列 Flush+Close，`ShutdownGeoIndices`，再对每个 `VectorIndex` 先 `Flush()` 后 `Shutdown(ctx)`（`Flush` 必须在 `Shutdown` 之前：墓碑清理的 RemoveTombstone 记录要落盘，否则重启后永远试图清一个不存在的墓碑），再 `store.Shutdown(ctx)`、`counter.Close()`、`metadataDB.Close()`。
5. **失败粘住**：`defer` 里如果 teardown 已失败且 `teardownErr == nil` 就记下它。之后 `performShutdown` 看到 `shut==true` 且有 `teardownErr`，直接返回带 `errTeardownFailed` 的错误，不让重试变成静默成功；`Shard.Shutdown` 对 `errTeardownFailed` 走 `backoff.Permanent` 不再重试。

### 第 7 步：Unload 与 torn shard 的取舍

`Index.UnloadLocalShard` 是"关掉并从表里拿掉"。它在 `shardCreateLocks` 下先做针对扫描的守卫（`forSweep` 时跳过 `RecoveringShard` 与正被搬移持有的分片，`heldForMovement` 返回 `movement_source`/`movement_target`），然后 `shards.LoadAndDelete(shardName)` 出表，再调 `shutdownOrRestoreShard`。

`shutdownOrRestoreShard` 的策略是这段代码里最精细的地方：

- `Shutdown` 成功或 `errAlreadyShutdown`：算干净卸载，`DeleteUnloadedShard` 计数。
- 失败且 `restoreShardIfStillAlive` 为真：分片其实还活着（失败通常只因还在被用），于是 `shards.Store(name, shard)` **放回表里**。不放回的后果是表里没有它、但实例还有打开的目录，下一次加载会在同一目录上开第二个实例。
- 失败且 `teardownErr != nil`（撕裂）：同样留在表里——注释说该条目是"可能仍打开的句柄的最后引用"，后续请求得到粘性错误，直到进程重启或 `Index.dropShards`。放在表里的代价是让错误可被重复看到，收益是不会让新实例和泄漏句柄撞进同一个桶注册表。
- 失败且分片已干净关闭（并发释放路径赢了）：报 `errAlreadyShutdown`，视为成功。

`shardKnownShut` 与 `shardStillAlive` 是同一个问题的两面：前者判断"能不能被重建顶掉"（`shut && teardownErr == nil`），后者判断"实例还活着吗"（`!shut`）。冷 `LazyLoadShard` 两者都是假/特殊：它是正常稳态，不能因为没加载就把它驱逐，否则会与并发 `Load()` 抢同一目录。

### 第 8 步：drop——删除不是关闭

删除（集合 drop 或租户 delete）走的是 `Shard.drop` / `LazyLoadShard.drop`，与 `Shutdown` 不同：

- 先从表里移除该分片（`Index.drop` 是 `shards.LoadAndDelete`；`dropShards` 是批量版本），所以即使 teardown 中途失败，它也不再被计数、也不会再被路由到；`drop` 开头用 `shutdownLock.RLock` 把指标计数从“已加载/已卸载”正确切走。
- `drainRefsForDrop` 把 `dropRequested` 置真并等 `inUseCounter` 归零，最多 30 秒；超时只记错误并继续——“在途请求会失败，但不会再创建新的 pin”。
- 不跑 `performShutdown` 的完整顺序，而是直接走：删指标标签、清 `replicationMap`、`mayStopAsyncReplication(false)`（不持久化 hashtree）、依次 drop 队列/geo/vector、`s.store.Shutdown`、`counter.Close`、`metadataDB.Close`，最后改名分片目录并异步删除。读代码时能注意到源码在注释里两次强调：这些 Drop 早退时 store 的 Shutdown 仍必须执行（用 `defer` 保证），因为只有它把桶从全局注册表注销并关闭文件句柄。
- 未加载的 `LazyLoadShard.drop()` 有捷径：没有活实例，就直接删指标、清注册表、改名并异步删目录，不会为了删除去加载它。

`Index.dropShards` 对一批名字并行做同样的事；`Index.drop` 则是对所有分片做且删除整个索引目录。`LazyLoadShard.drop` 里还有一句注释提醒：`Shard.drop` 之外的副作用（比如注册表清理）也必须在未加载路径里重复一遍，否则两条路会不一致。

## 一次操作里数据怎么变

用一次"租户从挂起到激活"的时间线看这些状态如何配合：

1. 租户被挂起，`DB.UnloadShard` → `Index.UnloadLocalShard`。`enterRead` 通过，持 `shardCreateLocks`，`shards.LoadAndDelete` 把它拿出表；随后 `shutdownOrRestoreShard` 调 `Shard.Shutdown`：若当时有查询 pin 着，前几次返回 `errShardStillInUse` 并等待，最后一次成功后分片被置 `shut`、各层关闭、指标计为已卸载。若超时仍有请求，分片被放回表里——表里这时是一个“活着但已请求关闭”的实例。
2. 请求最终释放引用，`refCountSub` 看到 `shutdownRequested` 为真，补跑 `performShutdown`；这次 `inUseCounter` 为 0，于是整条关闭走完，指标释放。下一次加载会走 `shardKnownShut` → `evictShutShard` 把它从表里换掉。
3. 若关闭中途失败在 `teardownErr` 写下之后：这个分片会带着粘性错误留在表里，`DB.UnloadShard` 返回 `ShardUnloadOutcomeTorn`，后续对它的请求快速失败。**不会**再尝试在同一目录开第二个 `*Shard`。
4. 租户被重新激活：`Index.LoadLocalShardForTenantActivation` → `loadLocalShardUnlessNamespaceClosed` → `initLocalShardWithForcedLoading`（带 `mustLoad`）。它先 `enterRead`、查命名空间是否允许加载、拿 `shardCreateLocks`；若表里有条目且 `shardTeardownError` 非空则返回错误；若是干净关闭过的就直接驱逐重建；否则按 `mustLoad` 走 `loadOrPromoteShard`（对 `RecoveringShard` 先确认目录已重命名再解封）。不命中就 `initShard` 新建并 `publishShard`。
5. 新实例 `NewShard`：状态从 `LOADING` 开始，`initNonVector` 打开桶、`initShardVectors` 从 manifest 建索引、`NotifyReady` 写 `READY`。如果此时全局资源扫描正处于只读，`inheritResourcePressureReadOnly` 立即把它置 READONLY。若在构造中途失败，`defer` 里的 `cleanupPartialInit` 用 120 秒上下文再调一次 `Shutdown` 回收，错误被捕获上报。

再补一个"整集合关闭"的时间线：`Index.Shutdown` 先 `signalCloseRequested(errIndexShutdown)`、`beginClose`（让新请求在 `enterRead` 被拒）、`requestCycleStops()`（先让周期别再启动新的 compaction/flush），然后并行地对每个分片 `backupLock.RLock(name)` + `shard.Shutdown(ctx)`，每个都走第 6 步的顺序；最后 `waitForCycleStops`。`waitForCycleStops` 放在分片之后是有注释理由的：单个周期回调若忽略 abort，也不能耗尽别的调用方的 ctx。整个过程**不删目录、不改路由数据**——这跟 `drop` 的"先出表、再改名异步删"是两件不同的事。

再看一个跨步骤的并发切片，把"引用计数"和"表"的关系压实。假设第 3 步的查询正在 `Shard.ObjectSearch` 里跑，此时租户挂起触发 `UnloadLocalShard`：`enterRead` 放行（Index 没关），`shardCreateLocks` 拿锁，`shards.LoadAndDelete` 把名字拿出表；`shutdownOrRestoreShard` 调 `Shard.Shutdown`，第一次 `performShutdown` 在 `shutdownLock` 内看到 `inUseCounter == 1`，返回 `errShardStillInUse`；重试 10 次仍如此的话，`Shard.Shutdown` 从 `backoff` 回来时 `stillInUse` 为真——但注意它**不清除** `shutdownRequested`，因为后面还有查询要释放。`unloadLocalShard` 得回错误后调 `restoreShardIfStillAlive`：因为分片还没 `shut`，它被 `shards.Store` 放回表里。此时表里是"活着但已请求关闭"的实例。查询结束调 release → `refCountSub` 把 `inUseCounter` 减到 0，看到 `shutdownRequested` 为真，于是在这个查询 goroutine 里补跑 `performShutdown(ctx.TODO())`：这次计数为 0，完整关闭、置 `shut`、按层回收并释放指标。下一次 `LoadLocalShard` 进来时，`shardKnownShut` 为真，`evictShutShard` 把旧条目清掉再新建——**旧目录不会被两个活实例同时打开**。如果这个补跑关闭中途出现 `teardownErr`，分片留在表里带粘性错误，`shardKnownShut` 为假、`shardTeardownError` 非空，新加载直接失败。

与它对称的一条（拿了 `shards.Load` 却没有 `pin` 的路径）：`LazyLoadShard.loadIfCold` 在 `l.mutex` 下调 `NewShard` 并把指针 `l.shard.Store`，`l.mutex` 同时是 `LazyLoadShard.Shutdown` 与 `drop` 的互斥锁——冷加载与冷关闭不会交错在半构建的 `*Shard` 上；对 `Shard` 本身，`Index` 侧的 `shardCreateLocks` 负责"同名的建/关/重建"互斥，`Shard` 侧的 `inUseCounter` 负责"已发布实例不能在被引用时拆"。两把锁管的是两件事：名字冲突，与实例生命周期。

## 关键取舍

**分层持有、按层反序回收。** Index 不碰桶或向量索引，Shard 不碰 schema 表与路由；关闭时先让最上层"停掉会再产生工作的东西"（周期回调与队列），再关中间层（向量索引），最后关最底层（LSM store、counter、metadata）。若反过来，先关了 store 还可能有队列在写，或周期回调正在 compact 一个已经关掉的桶。

**引用计数而不是创建锁承担保活。** `getLoadedShard` 的注释明说：请求持着的应当是引用而不是锁，因为一次查询可能很久。代价是关闭要轮询等 `inUseCounter` 归零，并需要 `refCountSub` 的延迟关闭兜底；收益是不停顿的正常请求永远不被关闭操作阻塞。`drop` 的 `drainRefsForDrop` 则只等 30 秒就要继续删，这是"删除不能无限等"，超时后在该分片上的请求会失败。

**失败要么放回、要么留作证据，绝不放孤儿。** 关闭失败时把活实例放回表、把撕裂实例留在表，两件事都是为了同一个不变量：同一目录至多一个活实例。`teardownErr` 是粘性的，让撕裂可被后续调用看到而不是被幂等短路吞掉。

**懒加载是"占位 + 首访加载"，不是"少做事"。** 冷 `LazyLoadShard` 在表里但 `shard==nil`，`GetStatus` 报 `LazyLoading`；加载时才真正 `NewShard`，并把指针存进 `atomic.Pointer`。`loadedShard`（等待加载完成但不启动加载）与 `loadIfCold`（启动加载）的区分，让例如 async replication 查询 "hashtree" 这类调用不会意外把冷分片拉热。

**两套"关闭"语义分明。** `Shutdown` 可被重试、幂等、保目录；`drop` 是删除，删目录前先出表、删后异步清文件。`UnloadLocalShard` 返回的 `ShardUnloadOutcome`（unloaded / refused_in_use / torn / index_closing / failed / recovering / movement_source / movement_target）就是把这个语义分级给调用方与看板用的。

## 边界与常见误解

**误解一：以为 `NotifyReady` 之后 `GetStatus` 一定是 READY。** 存在向量索引时 `GetStatus` 会按队列是否为空重算，队列里有待处理的项就报 `INDEXING`。所以"就绪"只代表启动序列走完了，不代表向量索引已追平当前写入。

**误解二：以为 `shut` 为真就代表关闭完成。** `shut` 只是第一步就置的"已进入关闭"标记，清理还在后面。`teardownFinished` 的注释写得很清楚：要等 `shutdownLock` 的读锁才能确认关闭是否走完。

**误解三：以为 Unload 失败就是"还在用，分片没事"。** 有一种失败是撕裂（`teardownErr`）；此时分片还在表里但已经不可用，后续请求看到的是粘性错误，而不是正常的 in-use 重试。需要看返回的 `ShardUnloadOutcome` 区分 `refused_in_use` 与 `torn`。

**误解四：以为删除分片等价于调用 Shutdown 再删目录。** `Shard.drop` 不跑 `performShutdown` 的完整顺序，它有自己的 drain、自己的指标与注册表清理、自己的目录改名；未加载的 `LazyLoadShard.drop` 甚至不加载分片就直接删。二者都要求 `store.Shutdown` 必须执行，因为只有它注销桶注册表并关闭句柄。

**误解五：以为 `Index.Shutdown` 会停掉所有后台周期。** 它会先 request 再 wait，但周期回调若忽略 abort，`waitForCycleStops` 会按 ctx 报出未停的周期名，而不是无限等。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/index.go` | `initAndStoreShards` / `initShard` / `initLocalShardWithForcedLoading` / `UnloadLocalShard` / `unloadLocalShard` | 枚举启动分片、按名拿分片、卸载并出表 |
| `adapters/repos/db/index.go` | `Shutdown` / `requestCycleStops` / `drop` / `dropShards` | 集合关闭、停周期、删除路径 |
| `adapters/repos/db/shard_lazyloader.go` | `LazyLoadShard` / `loadIfCold` / `mustLoad` / `Shutdown` / `drop` | 冷占位与按需加载 |
| `adapters/repos/db/shard_init.go` | `NewShard` / `cleanupPartialInit` / `NotifyReady` / `inheritResourcePressureReadOnly` | 构造顺序、失败回收、就绪切换 |
| `adapters/repos/db/shard_init_lsm.go` | `initLSMStore` / `initNonVector` | 存储与对象/属性结构初始化 |
| `adapters/repos/db/shard_init_vector.go` | `initShardVectors` / `initVectorIndex` | 按命名向量打开 manifest 并建索引 |
| `adapters/repos/db/shard_shutdown.go` | `Shard.Shutdown` / `Shard.performShutdown` / `shutdownOrRestoreShard` / `preventShutdown` / `refCountSub` / `drainRefsForDrop` | 引用计数、延迟关闭、按层关、失败粘性 |
| `adapters/repos/db/shard_status.go` | `ShardStatus` / `GetStatus` / `UpdateStatus` / `updateStatusUnlocked` | 状态读写与 READY/INDEXING 重算 |
| `adapters/repos/db/shard_drop.go` | `Shard.drop` | 删除时的清理顺序 |

## 参考

- [Weaviate 文档：复制架构](https://docs.weaviate.io/weaviate/concepts/replication-architecture)：副本与分片的用户视角。
- [Weaviate 源码：adapters/repos/db/shard_shutdown.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_shutdown.go)：引用计数与优雅关闭。
- [Weaviate 源码：adapters/repos/db/shard_init.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_init.go)：分片构造顺序。
- [Weaviate 源码：adapters/repos/db/shard_lazyloader.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_lazyloader.go)：惰性分片。

## 与主核 / AI 的关系

本地索引的生命周期管理是可以直接迁移到任何"带内存缓冲 + 磁盘段的索引服务"的工程模式。可迁移的要点有三条。其一，**关闭顺序由"谁能产生新工作"决定**：先停周期调度与队列，再关索引，最后关底层存储——与"先停消费者、再停生产者、最后停持久层"同构；在向量库里，向量索引的 Flush-in-Shutdown 顺序（先刷提交日志再关）直接决定了重启后会不会反复尝试清理已不存在的墓碑。其二，**"正在用"与"可以拆"用引用计数分开**：创建锁只负责串行化创建，查询期间保活的是引用；这样关闭不会卡住普通请求，也保证不会在同一目录上开出两个开文件句柄的实例。其三，**失败状态要可观测、可区分，而不是一刀切成功**：`torn`、`refused_in_use`、`already_shut` 是不同的对外结果，迁移到 AI 服务的模型热更新或索引重建时同样成立——部分完成的拆除若被当成"已完成"，下一次加载就可能在残留句柄之上再开一遍。惰性加载占位则是另一条可借鉴的：**"已登记"与"已加载"要分开表达**，冷对象的存在本身不意味着它持有资源。
