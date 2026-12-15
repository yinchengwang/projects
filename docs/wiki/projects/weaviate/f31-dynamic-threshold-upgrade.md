---
project: weaviate
feature: dynamic-threshold-upgrade
title: Dynamic 动态索引：小分片 Flat 大分片转 HNSW
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [dynamic, New, init, threshold, status, TryUpgrading]
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [ShouldUpgrade, Upgrade, doUpgrade, upgradeUsing, buildUpgraded]
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [copyToVectorIndex, installUpgraded, commitUpgrade, clearUpgradingMarker]
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [recoverInterruptedUpgrade, rebuildCompressedFromRaw, restoreFlatStage, cleanupAbortedUpgrade]
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [verdictFlat, verdictUpgraded, upgradingMarkerKey, compressesOnUpgrade, uncompressedDuringCopy]
---

# Dynamic 动态索引：小分片 Flat 大分片转 HNSW

## 先讲个场景

你刚建好的 collection 只有几百条向量，查询快得几乎没有延迟——因为引擎用的是 Flat 精确索引，逐条算距离但数据量小，结果还百分之百准。你持续灌数据，过了几万条之后发现查询开始变慢。如果这是静态配置的 Flat，你只能手动改 schema 换成 HNSW 再重建整个索引；Dynamic 索引替你做这件事：它在分片规模没过阈值时把查询委派给 Flat，超过 `threshold` 就自动启动一次后台升级，把全部向量灌进一张新 HNSW 图，建完才把流量切过去。

这里有意思的地方不在"阈值到了就切"这一句，而在切换过程中必须同时满足三件事：**查询不能停**（建图期间老 Flat 继续服务）、**崩溃不能留下半截状态**（建到一半断电，重启必须能干净地退回 Flat 或继续）、**切换点必须原子**（ verdict 一旦写成已升级，就必须保证 HNSW 的图已经完整落盘）。源码为此引入了两个独立的持久化标记、一套后台状态机、一条拆分到批次的拷贝循环，以及若干失败回滚路径。这一页就把这些机制串起来，顺便指出"回滚可配"这种说法在实仓里到底是什么——不是配置一个布尔开关，而是靠崩溃恢复标记与失败路径上的重建把状态拉回 Flat。

<figure class="wiki-viz" data-viz="weaviate-dynamic-upgrade-flow" data-kind="flow-chart" data-title="分片规模过阈值时的分叉：未过阈值留 Flat、过阈值后台建 HNSW、建完才切流"></figure>

## 一句话职责

`dynamic` 是一个持有 `VectorIndex` 接口的门面：`New` 按磁盘上的 verdict 决定启动 Flat 还是 HNSW，`ShouldUpgrade` 用 `threshold` 判断该不该升，`Upgrade` 用 `status.TryUpgrading` 抢占一次后台升级并在 `buildUpgraded` 里新建 HNSW、`copyToVectorIndex` 分批灌入，最后 `installUpgraded` 在排他锁内先 `commitUpgrade` 落 verdict 再换指针；升级前写 `upgrading` 标记、失败与中断都靠这个标记把 Flat 共享压缩桶重建回一致状态。

## 机制是什么

### 它解决什么

**第一，把索引选型从静态决策变成运行时迁移。** 用户只声明 `dynamic` 和阈值，引擎按数据量自动从精确扫描切换到图索引。小分片享受精确与低延迟，大分片享受 HNSW 的次线性查询——中间件替用户做了一次本需要手工重建的决策。

**第二，让升级期间的查询零中断。** `buildUpgraded` 的建图闭包持有 `dynamic.RLock`，而 Add/Delete/Search 也都只拿读锁。读锁不相斥，所以整个建图期间老 Flat 继续服务；只有最后的 `installUpgraded` 拿排他锁做指针切换。切换本身只是把 `dynamic.index` 从 Flat 换成 HNSW 并 drop 老索引，窗口极小。

**第三，用两个独立命名空间的状态标记撑住崩溃恢复。** verdict 键（`upgraded_<tv>`）只有两个取值 `verdictFlat=0` 与 `verdictUpgraded=1`，决定启动哪个阶段；`upgrading` 标记（`upgrading_<tv>`，在独立的 `StateNamespace` 里）记录"升级正在进行"。两者分开是刻意的：verdict 保持原有两态语义，老版本二进制即使不认识 upgrading 键也能按 verdict 启动；而新版本看到 upgrading 存在但 verdict 还是 Flat，就知道上次升级半途而废，必须把被污染的压缩桶重建回 Flat 状态。

### 它不解决什么

- **不是"阈值与回滚都可配"的通用开关。** `threshold` 确实可配（`uc.Threshold`），但回滚没有配置开关——它由两个持久化标记加恢复流程自动完成。所谓可回滚指的是机制层保证，不是用户拧一个参数。
- **不在升级期间同步写两边。** 建图期间的新写入只进老 Flat，靠 `copyToVectorIndex` 的一次全表拷贝带入 HNSW；如果拷贝过程中有新写入，它们落在 Flat 而不会被这次升级捕获——这是这类"后台重建"方案的固有限制，源码没有额外的写入追赶机制。
- **不在拷贝期间压缩。** `uncompressedDuringCopy` 把 HNSW 配置的 BQ/RQ 都关掉，因为 Flat 阶段一直在读共享压缩桶；压缩推迟到切换完成后由 `compressUpgraded` 异步进行。
- **不把元数据库当索引存储删掉。** `Drop` 的注释专门解释：state DB 是分片共享的，`Drop` 只删本向量自己的 key，不能关掉整个句柄——关了会连累所有兄弟向量。

### 上下游是谁

- **上游**：shard 的向量索引工厂用 `dynamic.New(cfg, uc, store)` 创建门面，`Config` 里注入了 `State`（状态操作）、`VectorForIDThunk`、`MakeCommitLoggerThunk`、`TombstoneCallbacks` 等依赖。
- **下游**：内部 `index` 字段在 Flat 与 `hnsw.HNSW` 之间切换，所有 `Add` / `Search` / `Delete` 都通过读锁转发给它；升级时 `copyToVectorIndex` 直接读 shard 的向量桶、`AddBatch` 灌进新 HNSW。
- **邻居**：HNSW 自己的提交日志（f29 讲过）在 `commitUpgrade` 里被 `PrepareForBackup` 刷新并 fsync；`cleanupAbortedUpgrade` 删掉半成品的 HNSW 提交日志目录，避免下次 `hnsw.New` 重放出残缺状态。

<figure class="wiki-viz" data-viz="weaviate-dynamic-migration-machine" data-kind="step-machine" data-title="Flat 名单分批灌入 HNSW：标记、建图、分批拷贝、切流与压缩的推进过程"></figure>

## 数据结构长什么样

### dynamic 结构体的关键字段

```go
type dynamic struct {
    sync.RWMutex
    threshold         uint64
    index             VectorIndex
    status            status        // atomic.Pointer[string]：nil / "upgrading" / "upgraded"
    state             StateOps      // 分片共享的元数据操作
    upgradeFn         func() error  // New 里绑到 doUpgrade，测试可注入
    upgradeRunning    atomic.Bool
    compressRetryAfter atomic.Int64
    ctx               context.Context
    cancel            context.CancelFunc
    // ...依赖注入字段若干
}
```

`threshold` 直接来自 `uc.Threshold`。`index` 用 `RLock` 保护：所有对外转发方法都拿读锁，只有 `installUpgraded` 与 `UpdateUserConfig` 的切换段拿排他锁。`status` 是基于 `atomic.Pointer[string]` 的封装，`TryUpgrading` 用 `CompareAndSwap(nil, &upgrading)` 保证只有第一个调用者抢到升级权——这是并发兜底，防止两个 goroutine 同时触发升级。

### 三层状态各管什么

| 状态载体 | 取值 | 作用 |
|---|---|---|
| verdict 键 `upgraded_<tv>` | `verdictFlat=0` / `verdictUpgraded=1` | 决定启动时进 Flat 还是 HNSW，持久化在分片元数据库 |
| `upgrading` 标记 | 存在 / 不存在 | 记录升级进行中，独立于 verdict 的命名空间；存在且 verdict 仍 Flat 表示中断 |
| 内存 `status` | nil / `upgrading` / `upgraded` | 进程内并发门闩，`TryUpgrading` 抢占、`Reset` 失败回退、`Upgraded` 成功置位 |

三层各管一段：verdict 管重启后选阶段，标记管崩溃恢复判据，内存 status 管同进程并发。把它们混成一层会立刻出问题——老版本读不懂第三个 verdict 值，而升级中标记若靠 verdict 加后缀派生，会被名字里带 `_upgrading` 的目标向量撞键。源码注释详细写了这两个理由。

### 标记键的命名空间纪律

`StateNamespace = "dynamic"` 是元数据库里本索引专用的命名空间，`dbKeyForID(physicalID)` 生成 verdict 键，`upgradingKeyForID(physicalID)` 生成标记键。注释特别强调标记键**不能**从 verdict 键加后缀得到——若 verdict 键是 `upgraded_<tv>`、标记是 `upgraded_<tv>_upgrading`，那么一个名字恰好叫 `<tv>_upgrading` 的目标向量，它的 verdict 键就会和前一个向量的标记键撞车。改用 `upgrading_<tv>` 前缀后，`upgraded…` 与 `upgrading…` 在任何后缀之前就已分叉，对所有名字都不撞。

### 升级过程中的临时结构

`copyToVectorIndex` 每轮借一个长度 `batchSize = 500` 的 `ids []uint64` 与 `vectors [][]float32`，从游标读一批（最多 500 条）再 `AddBatch`。游标与 bucket pin 都是**每批重新获取**（`AcquireBucketForRead` + `cursor.Close()` + `release()`），注释解释：跨整轮升级一直 pin 住 bucket 会拖住 teardown，而短游标正是为了避免这一点。读到的键用 `binary.BigEndian.Uint64` 解出 ID，值经 `float32SliceFromByteSlice` 还原成向量。

### 配置字段怎么决定升级形态

`uc.Threshold` 是 Flat 阶段的规模阈值，`uc.FlatUC` 与 `uc.HnswUC` 是两份子配置——未升级时 `New` 把 `FlatUC` 交给 `flat.New`，切换后 `installUpgraded` 把 `HnswUC` 用 `UpdateUserConfig` 应用到新索引。`UpdateUserConfig` 在两种状态下选不同子配置：已升级走 `HnswUC`、未升级走 `FlatUC`，而且拿排他锁跨过"检查状态 + 使用配置"两步，避免升级恰好在中间换掉 `dynamic.index`，把 Flat 的子配置塞进 HNSW。

`compressesOnUpgrade(uc)` 判定升级后要不要压缩：`uc.BQ.Enabled` 为真，或 `uc.RQ.Enabled && !uc.RQ.Centering` 为真。注意居中 RQ 不在这里——它靠索引队列后续训练，不是切换时立刻做的。`uncompressedDuringCopy` 则在建图期间把 BQ、RQ 都关掉，因为 Flat 阶段还在读共享压缩桶，新 HNSW 若同时写桶会污染 Flat 的码。这两个函数一个管"切完后压"、一个管"建图时不压"，配合起来让共享桶在切换前后各归其主。

`upgradeFn` 是个可注入的函数字段，`New` 把它绑到 `doUpgrade`；测试可以替换成一个会失败或阻塞的实现，生产路径永远跑真实重建。类似的注入还有 `vectorForIDThunk`、`makeCommitLoggerThunk` 等——这些 Thunk 让 Dynamic 的升级逻辑不直接依赖具体的向量读取与提交日志实现。

## 怎么实现的

### 第一步：New 按磁盘状态选启动阶段

`New` 先构造 `dynamic` 并把 `upgradeFn` 绑到 `doUpgrade`，再调 `init` 拿到两个布尔：`upgraded` 与 `interrupted`。`init` 的逻辑：读 `upgradingMarkerPresent()` 与 verdict 值；verdict 为 `verdictUpgraded` 就置 `upgraded=true`；若无 verdict、无标记但目标向量有物理后缀，则从 HNSW 提交日志目录是否存在推断 verdict 并迁移写入（兼容老版本命名向量共用键的 bug）；verdict 已升级但标记还在，说明提交后崩在清标记之前，直接清掉这个陈旧标记；标记在但 verdict 仍 Flat，就是一次未提交的升级，置 `interrupted=true`；此外只要最终不是 upgraded，就 `os.RemoveAll(hnswCommitLogDirectory(...))` 清掉残留的 HNSW 提交日志，避免下次升级继承半截状态。

`upgraded=true` 时 `New` 建 `hnsw.New` 并 `status.Upgraded()`；否则建 `flat.New`，若 `interrupted` 再调 `recoverInterruptedUpgrade()` 把被污染的压缩桶从原始向量重建。

### 第二步：所有对外方法都经读锁转发

`Add` / `AddBatch` / `Delete` / `SearchByVector` / `SearchByVectorDistance` / `Compressed` / `QueryVectorDistancer` 全部是 `RLock` + 转发 + `RUnlock` 三行。这样设计是为了让升级期间的建图闭包（同样持 `RLock`）与正常查询并行。`UpdateUserConfig` 是例外：它拿排他锁跨过"检查状态 + 使用配置"两步，防止升级恰好在中间把 `dynamic.index` 换掉，导致把 Flat 的子配置塞进新的 HNSW。

### 第三步：ShouldUpgrade 决定何时升、升什么

`ShouldUpgrade` 分三种情形。未升级时返回 `(true, int(threshold))`，调用方据此判断当前向量数是否够。已升级后，如果 HNSW 配置了升级时要压缩（BQ 开启，或 RQ 开启且未居中）而 HNSW 自己还没压缩，就返回 `(true, 1)` 触发一次压缩升级——但会先看 `UpgradeInProgress()` 与 `compressRetryAfter` 冷却（`compressRetryCooldown = time.Minute`），失败后一分钟内不再重试。其余情况转发给内部索引的 `ShouldUpgrade()`。

这里有个值得强调的事实：Dynamic 的"大分片转 HNSW"是**一次性结构升级**，转成 HNSW 之后不会再退回来；后续触发的只是 HNSW 自身的压缩。所谓"阈值可配"只在 Flat 阶段生效。

### 第四步：Upgrade 用 CAS 抢占并起后台任务

`Upgrade` 先检查 `ctx.Err()`，已取消就同步调 callback 返回。若已升级，走压缩分支：有未完成的压缩时 `upgradeRunning.CompareAndSwap(false, true)` 抢占，起一个 goroutine 调 `compressUpgraded`，结束关 callback；否则直接转发内部索引的 `Upgrade`。未升级时走结构升级分支：`status.TryUpgrading()` 抢不到就说明已有升级在跑，直接调 callback 返回，不阻塞；抢到后 `upgradeRunning.Store(true)`，起 `enterrors.GoWrapper` 跑 `upgradeFn`，并用 defer 保证失败或 panic 时把 status 复位以便重试。

`GoWrapper` 的作用是捕获 panic——注释明确说"在错误和 panic 上重新武装"，因为 `doUpgrade` 只在成功时才翻 status，任何中途失败都必须让下一次 `Upgrade` 有机会重试。

### 第五步：buildUpgraded 先写标记再建图

`buildUpgraded` 第一件事是 `markUpgrading()` 把 in-progress 标记**持久化写下去**，在碰任何 bucket 之前。注释给了理由：提交步骤会在写 verdict 之前删掉 Flat 阶段的压缩桶，若在这之间崩溃，标记就是恢复流程判断"需要从原始向量重建压缩桶"的唯一凭据。然后持 `RLock` 建一个新的 `hnsw.New`（配置来自 `uncompressedDuringCopy`，把 BQ/RQ 关掉），并用一个 `built` 布尔加 defer 保证失败或 panic 时调 `cleanupAbortedUpgrade` 删掉半成品。

接着 `copyToVectorIndex` 把向量灌进去，`index.PostStartup(ctx)` 启动新 HNSW 的提交日志维护，置 `built=true`。注意新 HNSW 的 `cachePrefilled` 在建图时已设好（新索引没有提交日志状态），`PostStartup` 的预填是空操作，缓存由 `AddBatch` 直接填充。

### 第六步：分批拷贝为什么用短游标

`copyToVectorIndex` 的外层 `for` 每轮重新 `AcquireBucketForRead`，建 `Cursor`，从上次的键 `Seek(k)` 或首次 `First()` 开始，最多读 `batchSize` 条到 `ids` / `vectors`，随后立刻 `cursor.Close()` + `release()`，再调 `index.AddBatch`。注释说得很直接：跨整轮升级 pin 住 bucket 会拖住 teardown，短游标让其他 KV 操作（比如 flush）不被长时间阻塞。每轮还检查 `ctx.Err()`，取消就干净退出。这里"建完才切流"的实现就是：拷贝全部完成后才进 `installUpgraded`，期间查询一直走老 Flat。

### 第七步：installUpgraded 在排他锁内完成原子切换

`installUpgraded` 拿 `dynamic.Lock()`，先检查 ctx 是否已关闭，再 `commitUpgrade`；失败就 `cleanupAbortedUpgrade` + `restoreFlatStage`。成功后 `clearUpgradingMarker()`——这个失败是非致命的，因为 verdict 已经提交了升级，残留标记下次加载会当陈旧标记清掉。然后 `dynamic.index.Drop(ctx)` 关掉老 Flat，`dynamic.index = index` 换指针，`dynamic.status.Upgraded()` 翻内存状态。最后后台清掉老 Flat 的向量桶目录、把 HNSW 配置应用上去，这些错误只聚合成告警，不回滚已提交的升级。

### 第八步：commitUpgrade 的顺序就是崩溃安全协议

`commitUpgrade` 的顺序不能改：① `index.PrepareForBackup(ctx)` 强制轮换并 fsync HNSW 提交日志；② `diskio.Fsync(commitLogDir)` 把提交日志目录项也刷下去；③ `removeCompressedBucket()` 关掉并删除 Flat 阶段的共享压缩桶、fsync 其父目录；④ 最后 `state.Put(dbKey(), []byte{verdictUpgraded})` 写 verdict。注释一句话点题："Order matters for crash safety: flush, remove the flat compressed bucket, then verdict." 只有图先落盘、旧桶先清掉，verdict 写成已升级才是安全的；反过来先写 verdict 再落图，崩溃后就会启动一个半空的 HNSW。

### 第九步：崩溃在两个标记之间的恢复

`recoverInterruptedUpgrade` 处理 verdict 仍 Flat、标记存在的情况：若当前 Flat 是压缩的，先从原始向量桶 `rebuildCompressedFromRaw` 重编码每个向量（原始向量是 `flat.Add` 归一化后写进去的，重编码结果与最初逐字节一致），然后 `flushCompressedBucket` 把重建出的码刷到段文件——这一步必须在清标记之前，因为标记写在 fsync 过的元数据库，而码走的是 bufio 缓冲、没有逐 Put fsync；不 flush 就清标记，崩溃可能留下"Flat、一切正常"但码还在缓冲区丢失的状态。最后才 `clearUpgradingMarker`。重建是幂等的，flush 后崩在清标记之前只会重做一遍同样的修复。

反过来，若 verdict 已是 `verdictUpgraded` 而标记还在（`init` 里识别），说明提交已完成只是没来得及清标记，直接清掉即可，不动数据。

### 第十步：升级后的压缩与冷却

`compressUpgraded` 调 `startCompression`：拿读锁，若 ctx 取消、配置不要求压缩、或索引已压缩就返回；否则 `CreateOrLoadBucket` 建压缩桶，再 `index.Upgrade(callback)` 触发 HNSW 自身压缩，等 `done` 通道确认完成，并检查 `index.Compressed()` 为真。失败时 `compressRetryAfter` 设成一分钟后——`ShouldUpgrade` 会据此拒绝一分钟内重试。BQ 开启时还会 `SetCompressedVectorCacheMaxObjects` 设缓存上限。

<figure class="wiki-viz" data-viz="weaviate-dynamic-recall-state" data-kind="state-diff" data-title="切换前后同查询的结果集与耗时：精确结果换近似结果、全扫描换图游走"></figure>

## 一次操作里数据怎么变

跟踪一个 threshold=10000 的动态索引从 9999 条涨到 10001 条并触发升级的过程。

| 步 | 当前 index | status | verdict / 标记 | 查询走哪条路 |
|---|---|---|---|---|
| 0 | Flat（9999 条） | nil | Flat / 无 | `flat.searchByVector` 全扫描，精确 |
| 1 | Flat（10001 条） | nil | Flat / 无 | 同上，但 O(n) 已明显变慢 |
| 2 | Flat（10001 条） | `upgrading` | Flat / `upgrading` 已写 | 仍走 Flat，查询不受影响 |
| 3 | Flat + 新 HNSW 建图中 | `upgrading` | Flat / `upgrading` | 仍走 Flat，新 HNSW 后台 `AddBatch` |
| 4 | Flat + HNSW 已建好 | `upgrading` | Flat / `upgrading` | 仍走 Flat，等待排他锁 |
| 5 | HNSW | `upgraded` | `verdictUpgraded` / 标记清除 | `hnsw.search` 图游走，近似 |
| 6 | HNSW（压缩后） | `upgraded` | 同上 | 量化粗排 + 重排，更快 |

第 2 步到第 4 步是升级窗口：查询始终走老 Flat，结果精确且不停服。第 5 步的切换在排他锁内完成，之后同样的查询走 HNSW 图游走——结果变成近似 Top-k，耗时从与分片大小线性相关变成次线性。这就是自动切换拿什么换什么：**拿一点点召回换数量级的延迟下降**。

崩溃情形值得单独看。若崩在第 3 步（HNSW 建到一半），重启时 `init` 看到标记在、verdict 仍 Flat，于是 `interrupted=true`，`New` 走 Flat 分支并 `recoverInterruptedUpgrade` 重建压缩桶；`init` 还会 `RemoveAll` 残留的 HNSW 提交日志目录。下一次 `ShouldUpgrade` 再次返回真，升级从头重来。若崩在第 5 步 verdict 已写、标记还在，重启时 `init` 清掉陈旧标记并直接启动 HNSW——因为 `commitUpgrade` 的顺序保证了图已经完整落盘。

还有两个更细的边界值得记下来。第一，若崩溃发生在"verdict 已写但标记未清"的窗口，`init` 判定为 upgraded 且 upgradingPresent，直接 `clearUpgradingMarker` 后启动 HNSW；这个分支不会去碰压缩桶，因为 `commitUpgrade` 在写 verdict 之前已经删掉了 Flat 的压缩桶，HNSW 要么是压缩索引、要么由后续压缩流程补上，不存在需要重建的 Flat 码。第二，若崩溃发生在 `removeCompressedBucket` 之后、verdict 之前，verdict 仍 Flat 且标记在，恢复路径会把 Flat 压缩桶从原始向量重建——`rebuildCompressedFromRaw` 的可行性建立在"原始向量桶一直没被删"这个不变式上，而 `commitUpgrade` 把删压缩桶排在删原始桶之前，正是为了守住这条不变式。

从查询语义看，第 0 步到第 4 步的结果完全一致（全表精确 Top-k），第 5 步之后变成果图游走的近似 Top-k——同一个查询、同一批数据，返回的具体 ID 集合可能与 Flat 阶段略有差异。`state-diff` 图对比的正是这个差别：不是数据变了，而是搜索路径换了，速度反转的同时召回从满格降到接近满格。对这个变化有预期，是使用 Dynamic 索引的前提。

## 关键取舍

**后台建图换零停机。** 建图期间老 Flat 继续服务，代价是这段时间的写入不会被新 HNSW 捕获（没有写入追赶机制），且要维护一整套标记与回滚流程。对写多读少、升级窗口内可接受少量遗漏的场景，这个取舍成立。

**两个标记换版本兼容。** verdict 保持两态让老二进制能启动，标记独立命名空间避免键名碰撞。代价是状态机复杂度上升，排障时要分清三层状态。

**短游标换不阻塞 teardown。** `copyToVectorIndex` 每批重新拿 bucket pin，避免长 pin 拖住 shard 关闭；代价是每批都要重新 `Seek`，循环逻辑稍复杂。

**先落图再写 verdict 换崩溃安全。** `commitUpgrade` 的四步顺序不可调换，代价是每一步都要 fsync，切换路径比普通赋值重得多；换来的是任何崩溃点都能被 `init` 的标记判据唯一解释并恢复。

**压缩延后换拷贝期一致。** 建图期间关掉 BQ/RQ，避免 Flat 与新 HNSW 争夺共享压缩桶；代价是切换后还要异步压缩一轮，并且失败要等一分钟冷却重试。

## 边界与常见误解

- **以为"回滚可配"是用户可拧的开关。其实回滚是标记驱动的自动流程**：`upgrading` 标记在、verdict 仍 Flat 就重建压缩桶退回 Flat，没有配置项控制这件事。
- **以为 verdict 有三个状态（Flat / upgrading / Upgraded）。其实 verdict 只有两态**，`upgrading` 是独立命名空间里的另一个键，内存 `status` 才是第三层的并发门闩。
- **以为标记键可以从 verdict 键加后缀派生。源码明确禁止**：名字带 `_upgrading` 的目标向量会让两种键碰撞，必须用 `upgrading_<tv>` 前缀让两个命名空间在任何后缀前就分叉。
- **以为升级期间新写入会同时进 Flat 和 HNSW。其实只进 Flat**，`copyToVectorIndex` 做一次性全表拷贝，没有写入追赶；这是后台重建方案的固有窗口。
- **以为切换后可以退回 Flat。其实不能**：结构升级是一次性的，之后 `ShouldUpgrade` 触发的是 HNSW 自身的压缩，不是反向降级。
- **以为 verdict 写了就等于升级完成。其实 `commitUpgrade` 有严格顺序**：图日志先 fsync、旧压缩桶先删、verdict 最后写；反过来会启动半空 HNSW。
- **以为清 `upgrading` 标记可以随时做。其实恢复路径必须先 `flushCompressedBucket` 再清标记**：码走 bufio 缓冲没有逐 Put fsync，先清标记会让崩溃留下"一切正常但码丢了"的状态。
- **以为 `Drop` 会关掉共享元数据库。其实它只删本向量的 key**：state DB 由整个 shard 共享，关掉会连累所有兄弟向量。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/dynamic/index.go` | `dynamic` / `New` / `init` | 门面结构、启动阶段选择、verdict 与标记的读取判据 |
| `adapters/repos/db/vector/dynamic/index.go` | `threshold` / `ShouldUpgrade` / `Upgrade` | 阈值判断、CAS 抢占、后台升级任务 |
| `adapters/repos/db/vector/dynamic/index.go` | `buildUpgraded` / `copyToVectorIndex` / `installUpgraded` | 标记先行、分批灌入、排他锁内切流 |
| `adapters/repos/db/vector/dynamic/index.go` | `commitUpgrade` / `clearUpgradingMarker` | 图日志 fsync → 删旧桶 → 写 verdict 的崩溃安全顺序 |
| `adapters/repos/db/vector/dynamic/index.go` | `recoverInterruptedUpgrade` / `rebuildCompressedFromRaw` | 中断升级后的 Flat 压缩桶重建与有序清标记 |
| `adapters/repos/db/vector/dynamic/index.go` | `verdictFlat` / `verdictUpgraded` / `upgradingMarkerKey` | 两态 verdict 与独立标记命名空间 |
| `adapters/repos/db/vector/dynamic/index.go` | `compressesOnUpgrade` / `uncompressedDuringCopy` | 拷贝期关压缩、切换后异步压缩的判定 |

## 参考

- [Weaviate 官方仓库：dynamic 索引实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/vector/dynamic)：本页所有符号的出处。
- [Weaviate 文档：Dynamic 索引](https://docs.weaviate.io/weaviate/database/schema/indexing#dynamic-index)：阈值配置与 Flat→HNSW 自动升级的官方说明。
- [Weaviate 0 号仓库 issue 451](https://github.com/weaviate/0-weaviate-issues/issues/451)：源码注释引用的升级中断压缩桶污染缺陷，本页恢复流程的设计动机。

## 与主核 / AI 的关系

Dynamic 展示的是"运行时自动选路 + 崩溃安全的后台迁移"这一组合，对 AI 应用有三条启示：

1. **选路依据要落在真实状态上。** verdict 决定启动阶段、标记决定恢复动作、内存 status 决定并发门闩，三者不混用。给 agent 设计自动迁移时，把"当前是什么"与"正在做什么"分开记录，才能让崩溃恢复有唯一判据。
2. **先持久化意图，再动数据。** `markUpgrading` 在碰任何 bucket 之前写盘，`commitUpgrade` 先落图再写 verdict。给长耗时操作做中断恢复，写入顺序本身就是协议——顺序错了，恢复逻辑再复杂也救不回来。
3. **切流前别动数据源。** 拷贝期关压缩、建完才换指针、切换在排他锁内一次完成。让后台重建与在线查询并存，关键是"旧路径一直可用到新路径完全就绪"，而不是边建边切。
