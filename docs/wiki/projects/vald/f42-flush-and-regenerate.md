---
project: vald
feature: flush-and-regenerate
title: Flush 与索引重建：RegenerateIndexes 关掉内存映射、清掉磁盘目录、换上一个全新的 NGT 实例
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [ngt, RegenerateIndexes, copyNGT, loadStatistics, IsFlushing, Close, SaveIndex, CreateIndex]
  - path: pkg/agent/core/ngt/handler/grpc/flush.go
    symbols: [Flush]
  - path: internal/file/file.go
    symbols: [DeleteDir]
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [New, gen, create, Close]
  - path: pkg/agent/core/ngt/service/ngt_test.go
    symbols: [Test_ngt_RegenerateIndexes_closesOldCore]
---
# Flush 与索引重建：RegenerateIndexes 关掉内存映射、清掉磁盘目录、换上一个全新的 NGT 实例

## 先讲个场景

运维发现一个 vald agent 的索引已经乱了：映射与图的条目对不上，想把这块盘上的向量全部作废、从空索引重新开始。调用 `Flush` RPC，agent 侧的 `server.Flush` 不自己处理请求参数，而是调用 `s.ngt.RegenerateIndexes(ctx)`。这个函数名里的 “Regenerate” 容易让人以为只是重建图，实际它还做清场：先等当前没有建索引、没有存索引，再把 `flushing` 与 `indexing` 两个标志都立起来挡住读写，关掉内存里的 `kvs`，把磁盘上的活动目录与备份目录一起删掉，然后调用 `newNGT` 生成一个全新的实例，把旧核心交给 `Close` 等它上面的在飞调用结束，最后重新加载统计。读这条路径时最容易混淆的是三件事：等待只等索引与保存，不等另一次 Flush；删除只删 `origin` 与 `backup`，不删 `broken` 与 `tmpPath`；新实例替换了核心、映射、队列，但 `nocie`、`lastNocie`、`nogce` 这几个历史计数不会被清零。读完之后还要记住清场期间读写都被丢掉，而不是排队；只有早已交到内核手上的在飞搜索会先结束，其它新请求直接返回清场中的错误，让运维在下一次重灌数据之前有一段明确可观察的窗口。

## 一句话职责

`RegenerateIndexes` 在只读副本上返回 `ErrWriteOperationToReadReplica`、在已 Flush 时返回 `ErrFlushingIsInProgress`，等待 `indexing` 与 `saving` 清空后持 `cimu` 置位 `flushing`、`indexing`，关闭 `kvs`、清空磁盘的 `origin` 与 `backup` 目录，用 `newNGT` 新建实例并经 `copyNGT` 把它装回当前对象，关闭旧核心并重新加载统计。它既清内存映射与磁盘目录，也把服务对象的四个实例字段一起换成全新对象，而不只是重建图结构。

## 机制是什么

### 先关门，再清场

函数开头的两个前置检查很快。只读副本直接拒绝；已有 `IsFlushing()` 为真时直接返回 `ErrFlushingIsInProgress`。之后进入等待循环：用 100 毫秒的 ticker 反复检查 `IsIndexing()` 与 `IsSaving()`，两者都假才继续，同时 `runtime.Gosched()` 让出处理器，ctx 取消则返回 `ctx.Err()`。等到了，才取得 `cimu` 并把 `flushing`、`indexing` 两个标志设为真，并用 defer 在返回时复位。这时读请求的 `searchWithCore` 与 `linearSearchWithCore` 会立刻返回 `ErrFlushingIsInProgress`，写请求的多个入口也检查同一标志并拒绝。清场与换实例这段时间内，没有新的读写能插手旧对象。

### 清内存与清磁盘不是一件事

拿到窗口后先 `n.kvs.Close()`。它是 Go 内存中双向映射的关闭，不是把磁盘上的 kvs 文件删掉；即使 Close 返回错误也只记录日志继续。接着 `runtime.GC()` 触发回收并 `n.nogce.Add(1)`。磁盘删除在 `!n.inMem` 时进行：先 `file.DeleteDir(ctx, n.path)` 删掉 `origin`，如果 `enableCopyOnWrite` 为真再删 `n.oldPath`（`backup`）。每次删除失败同样只记录日志不中断流程。`broken` 目录保存的是历史上启动时坏掉的索引，`tmpPath` 是写时复制模式下保存时用的临时写目标，这两个都不在这次删除范围内。

### 换实例、关旧核心、重载统计

`nn, err := newNGT(n.cfg, n.opts...)` 在 `flushing` 仍为真、`cimu` 仍被持有时新造一套 `ngt`；作为持久化模式，它会走 `prepareFolders` 重建 `origin`、`broken`，CoW 下还会建新 `backup` 与新临时目录，然后 `initNGT` 从空目录新建核心。新建失败时直接返回错误，此时 `n.core` 还是旧对象。成功时 `old := n.core`，`n.copyNGT(nn)` 把新核心、新 `kvs`、新 `fmap`、新 `vq` 与路径等字段装进当前对象，随后 `if old != nil { old.Close() }` 释放旧核心；这一步会等旧核心上的在飞调用结束，正如测试 `Test_ngt_RegenerateIndexes_closesOldCore` 所断言。最后 `return n.loadStatistics(ctx)` 重新从新核心读取统计并缓存。

<figure class="wiki-viz" data-viz="vald-flush-regen-machine" data-kind="step-machine" data-title="Flush 深入 RegenerateIndexes：从等待空闲到换上新核心"></figure>

## 数据结构长什么样

### ngt 结构体上被清场触碰的字段

`ngt` 是一套放在 agent 里的服务对象，它的字段可以分成几组来理解。第一组是状态标志：三个原子布尔 `flushing`、`indexing`、`saving`，加三个相等的 `Is` 方法。`RegenerateIndexes` 会自己置位并复位 `flushing` 与 `indexing`，不会碰 `saving`；等的是别人是否在 `saving` 或 `indexing`。第二组是被替换的实例：`core` 是 NGT 图核心接口，`kvs` 是 `kvs.BidiMap` 映射，`vq` 是插入删除队列，`fmap` 是失败映射；四个都由 `copyNGT` 从新实例 `nn` 克隆字段引用。第三组是历史计数：`nocie` 是已经完成的建索引次数，`lastNocie` 是登记到保存的代次，`nopvq` 是待保存处理计数，`nogce` 是主动垃圾回收次数，`nobic` 是坏索引备份数量；清场时只有 `nogce` 会递增，其余不归零。第四组是路径与锁：`path`、`oldPath`、`brokenPath`、`tmpPath`、`basePath`，以及 `cimu`、`cowmu`、`smu`、`fmu` 几把锁。

```text
清场前：n.core → oldCore，n.kvs → oldKVS，n.fmap → 旧失败映射，n.vq → 旧队列
持 cimu 后：flushing=true, indexing=true
  1. n.kvs.Close()                      （olds 的 BidiMap 被关闭）
  2. runtime.GC(); n.nogce.Add(1)
  3. !inMem → DeleteDir(path) [, DeleteDir(oldPath) 若 enableCopyOnWrite]
  4. nn = newNGT(cfg, opts...)          （新 core/kvs/fmap/vq 及路径；CoW 时新 tmp 目录）
  5. old := n.core; n.copyNGT(nn); old.Close()
  6. loadStatistics(ctx)                （统计开关打开时写 statisticsCache）
defer：flushing=false, indexing=false, cimu.Unlock()

不随清场归零：nocie / lastNocie / nopvq
```

### 为什么必须等索引与保存空闲

`CreateIndex` 内部调用 `createIndexLocked`，它拿 `cimu` 并置 `indexing=true`，做完后复位。`SaveIndex` 在开始时置 `saving=true` 并持 `smu` 做落盘，结束时复位。`RegenerateIndexes` 若不等这两种状态结束就直接删目录，保存中的 `eg.Wait` 或保存后的目录切换可能落到已经删掉的路径，或者把新一轮目录覆盖；所以等待循环检查这两个标志。等到两者为假后再进入窗口，`cimu` 又把后来的 `CreateIndex`(及同样要拿 `cimu` 的 `removeInvalidIndex`)挡在窗口外，`IsFlushing()` 检查把并发的另一个 `RegenerateIndexes` 直接拒掉，而不是排队。另一个容易忽略的事实是：等的是 `indexing` 与 `saving`，并不等 `wfci` 里那些由 `CreateIndex` 计数、正在等锁的调用者，他们会在本窗口结束后看到自己的 `CreateIndex` 继续运行在空的、新的 `kvs` 上。

### 清理前后的字段快照

`RegenerateIndexes` 涉及的状态可以按生命周期排成一张快照对照表：开始前有旧核心、旧映射、旧队列与旧统计；进窗口后标志置为真、`kvs` 关闭、`nogce` 加一；`newNGT` 成功时新实例 `nn` 已经独立存在但还没装入 `n`；`copyNGT` 把 `nn` 的四个实例引用与路径拷贝进来，`n.nopvq` 归零，`n.nobic` 与路径沿用新实例的；旧核心交给 `old.Close()`；最后 `loadStatistics` 在有统计开关时写入新的统计缓存，defer 清掉标志。下表与后面的状态差分图把这一串变化展开，特别标出哪些字段在 Flush 前后保留着原来的数值，例如 `nocie`、`lastNocie`、`nogce`，以及新核心装入前后 `n.core` 指向的对象。另一个要单列出来的字段是 `n.nopvq`：它在 `copyNGT` 里被显式置成零，因为新实例没有待保存的处理量；而 `n.nobic` 与路径字段则直接从新实例拷贝，所以坏索引计数和路径名仍与新实例准备时的一致。把这两组字段分开看，才能理解为什么 Flush 后的服务对象既像“空了”，又在历史统计上没变。

### Flush handler 对错误的包装

`pkg/agent/core/ngt/handler/grpc/flush.go` 的 `Flush` 只做转发与包装：成功时返回一个空的 `payload.Info_Index_Count`，不携带计数；出错时如果错误是 `ErrFlushingIsInProgress` 则转成 `status.WrapWithAborted("Flush API aborted due to flushing indices is in progress", ...)`，如果是 `ErrWriteOperationToReadReplica` 则转成 `status.WrapWithAborted("Flush API aborted due to agent is read only", ...)`，其他错误统一 `status.WrapWithInternal("Flush API failed", ...)`。ctx 取消导致的错误不会被单独识别，会落入 Internal 分支。这说明 Flush 只有两种 Aborted 来源，自己已在清场与只读副本；因为等待中获得取消而返回的错误会变成 Internal。在服务层返回之前，`RegenerateIndexes` 还必须在 `IsIndexing() || IsSaving()` 都为假时才进入 `cimu` 临界区，并用 defer 把 `flushing` 与 `indexing` 复位；这两条被拒路径都在任何标志改变之前就返回。

<figure class="wiki-viz" data-viz="vald-flush-reject-forks" data-kind="flow-chart" data-title="Flush 的三种前置状态：两种立即拒绝，一种等待"></figure>

## 怎么实现的

### RegenerateIndexes 的入口检查顺序

函数第一行判断 `n.isReadReplica`，是则直接返回 `ErrWriteOperationToReadReplica`；第二行判断 `n.IsFlushing()`，是则返回 `ErrFlushingIsInProgress`。两者都不进入等待。随后把等待循环封装在立即执行的闭包里，ticker 周期 100 毫秒，`defer ticker.Stop()`；循环条件为 `IsIndexing() || IsSaving()`，每次迭代先 Gosched，再在 select 中等待 ctx 结束或 ticker 触发。ctx 结束返回 `ctx.Err()`；循环退出返回 nil。若闭包返回错误，函数直接返回，还没加锁、没置任何标志。

### 窗口与标志的建立与拆除

等待成功后 `n.cimu.Lock()`，并 `defer n.cimu.Unlock()`。紧接着 `n.flushing.Store(true)` 与 `n.indexing.Store(true)`，然后注册两个 defer 将它们复位为 false。defer 按注册的逆序执行，所以先复位 `indexing` 再复位 `flushing`，最后解锁。设置 `indexing=true` 还有一个作用：`IsIndexing()` 为真的期间搜索返回 `ErrCreateIndexingIsInProgress`，不过这层防护对搜索的影响会被先检查的 `flushing` 盖住：两个都为真时搜索看到 `IsFlushing()` 先返回。对写入入口，`insert`/`update`/`delete`/`UpdateTimestamp` 只检查 `IsFlushing()`，因此清场期间被拒。

### kvs.Close 与 GC

`err = n.kvs.Close()` 关闭双向映射。在 NGT 服务里 `n.kvs` 是内存中的 BidiMap（并非持久化的 LevelDB），Close 的错误记录为日志后继续，`err` 随后在删文件时被覆盖。然后调用 `runtime.GC()` 并 `n.nogce.Add(1)`。这一步只是尽力触发一次垃圾回收，不保证对象马上被物理释放。清 `nogce` 不需要取得 `poolSize` 等参数。

### DeleteDir 的路径与错误处理

仅在 `!n.inMem` 时删除磁盘内容。先 `file.DeleteDir(ctx, n.path)`；再判断 `n.enableCopyOnWrite`，真则 `file.DeleteDir(ctx, n.oldPath)`。这两个删除中的错误各自只通过 `log.Errorf` 记录，不做 early return，所以删除失败并不会阻止后续 `newNGT`。`file.DeleteDir` 内部先 `ExistsWithDetail`，路径不存在时直接返回 nil，存在时 `os.RemoveAll` 并包装删除错误。注意 `n.path` 此时就是 `basePath/origin`（`prepareFolders` 已布置过），`n.oldPath` 是 `basePath/backup`；`n.brokenPath` 和 `n.tmpPath` 不在删除之列。在内存模式 `inMem` 下它也不会去删磁盘目录，只清内存对象。

### newNGT 负责重建一个干净实例

`nn, err := newNGT(n.cfg, n.opts...)`：`newNGT` 初始化新的结构体，加载选项；如果 `n.path` 非空就调用 `prepareFolders`，把 `origin`、`broken` 建好，开 CoW 时也建 `backup` 并 `mktmp`；然后 `initNGT`，对内存模式直接 `core.New`，对磁盘模式从空目录 `load` 失败后进 `rebuild` 建核心。如果 `newNGT` 返回错误，`RegenerateIndexes` 直接 `return err`，此时既没有 `old := n.core` 也没有 `copyNGT`，`n.core` 仍是旧对象，defer 清 flags 解锁。返回成功时 `nn` 是完整的独立实例，`RegenerateIndexes` 还没把它装进 `n`。

### copyNGT 决定哪些东西被换掉、哪些留下

`n.copyNGT(nn)` 把 `src`（即 `nn`）的字段逐个赋给 `n`：`core`、`kvs`、`fmap`、`vq` 四个实例引用；计数里只拷 `nobic`，把 `nopvq` 设为零，不拷 `wfci`（注释说明它是等待 `CreateIndex` 的调用者计数，若归零会令等待者退出时回绕）；路径里拷 `path`、`tmpPath`、`oldPath`、`basePath`、`brokenPath`。其余字段如 `nocie`、`lastNocie`、`nogce`、`saving`、`flushing`、`indexing` 并不从 `src` 拷回，所以清场不重置这些历史计数。`copyNGT` 只是把新实例引用装回，不是深拷贝数据。

### old.Close 等待在飞调用

`old := n.core` 先把旧核心存起来，`n.copyNGT(nn)` 后 `if old != nil { old.Close() }`。`internal/core/algorithm/ngt` 的 `Close` 以 `smu -> mu` 顺序加锁，与 `CreateIndex`/`SaveIndex` 同序，等这些飞上在途的搜索、插入、删除、读向量、统计调用结束，再调用底层 `C.ngt_close_index(n.index)`。因为此前 `flushing`/`indexing` 已挡住新的读写，所以这里的 Close 不会被新流量阻塞太久。测试 `Test_ngt_RegenerateIndexes_closesOldCore` 用一个记录关闭次数的包装核心验证：旧核心被关恰好一次，`n.core` 换成了非同一个新对象，而之后对服务对象调用 `Close` 不会再把旧核心关一次。

### loadStatistics 重载统计

最后 `return n.loadStatistics(ctx)`。它只在 `IsStatisticsEnabled()` 为真时工作：启动一个 `n.eg.Go` 的 goroutine 调 `n.core.GetGraphStatistics(ctx, core.AdditionalStatistics)`，用 `done` 通道与 ctx 取消二选一等待；出错或取消返回对应错误，统计为 nil 只警告返回 nil，否则把各项字段填入 `payload.Info_Index_Statistics` 并用 `n.statisticsCache.Store(&...)` 覆盖旧缓存。注意这一步发生在 `old.Close()` 之后，读的是新核心 `n.core` 的图统计。

### handler 侧 Flush 与其他调用方的关系

`server.Flush` 的实现见前面数据结构章节。它在成功时不等待任何结果、返回空计数。服务层的 `RegenerateIndexes` 并不只被 gRPC handler 调用；测试直接调它，任何通过接口拿到 `service.NGT` 的代码也可以调。`Close` 走的是 `waitForInflightIndexing` 后尝试 `CreateIndex` 与 `SaveIndex`，与 `RegenerateIndexes` 是完全不同的收尾路径，不要混为一谈。`Wait` 循环只等 `indexing`/`saving`，另一条 Flush 由 `IsFlushing()` 早退，所以同一 agent 上没有两轮清场并行。

## 一次操作里数据怎么变

设想一个可写副本在清场之前 `nocie=7`、`lastNocie=7`、`nogce=3`，`kvs` 中有若干 uuid 映射，磁盘 `origin` 中保存上轮索引 `A`，`backup` 中保存更早的 `B`。一次 `Flush` 到达：handler 调 `RegenerateIndexes`，只读检查通过，等待 `indexing`/`saving` 清空，持 `cimu`，`flushing` 与 `indexing` 变为 true。`kvs.Close()` 之后内存映射对象被关闭；`runtime.GC()` 并 `nogce` 加一变为 4。非内存模式下 `DeleteDir(origin)` 删 A，若开启 CoW，`DeleteDir(backup)` 也删 B。此时磁盘上 `broken` 与 `tmpPath` 还在。

接着 `newNGT` 构造 `nn`：`prepareFolders` 重新建 `origin`，重新建 `broken`（已存在则保留），CoW 时 `backup` 重新建并 `mktmp` 建新的空临时目录；`initNGT` 面对空的 `origin` 走 `rebuild` 创建一个空图。`nn` 有自己的空 `kvs`、`fmap`、`vq` 与 `core`。此时 `n` 仍指向旧核心 `old`。`copyNGT(nn)` 之后，`n.core`、`n.kvs`、`n.fmap`、`n.vq` 变成 `nn` 的；`n.nopvq` 被置零；路径拷自 `nn`，`n.nobic` 保留；`nocie`、`lastNocie`、`nogce` 维持原值（`nogce=4`）。`old.Close()` 等旧核心在飞请求结束后释放底层句柄。统计开关打开时，`loadStatistics` 把新核心的统计重新写入 `statisticsCache`。返回时 defer 先复位 `indexing`、`flushing` 再解锁 `cimu`，handler 返回空 `Info_Index_Count`。从外部看，索引已空而历史计数没有归零。

如果 `newNGT` 失败，`copyNGT` 与 `old.Close()` 都不执行，旧核心仍在服务；但新实例已经尝试准备过目录，`cimu` 保护下的两个标志也会在 defer 里被复位。如果 ctx 在等待循环里被取消，还没有加锁或改任何字段，`RegenerateIndexes` 返回 `ctx.Err()`，Flush handler 把它包成 Internal。换一个带统计开关的场景：`loadStatistics` 会在旧核心关闭之后调用新核心的 `GetGraphStatistics`，把返回的各字段写进 `payload.Info_Index_Statistics` 并原子地替换 `statisticsCache`；关闭统计开关时它直接返回，缓存保持原样，不会主动清空。如果开启 CoW，`prepareFolders` 在 `newNGT` 中还会创建新的空 `tmpPath`，下一次保存会在这个新目录里写，而不会被旧路径残留影响。无论哪种配置，这一轮的清场已经结束，新的读写请求会被 `flushing=false` 与 `indexing=false` 放行到空的新核心上。

如果客户端在返回后立刻调用 `IndexInfo` 或读取长度，它看到的将是来自新 `kvs` 的空映射；如果这时还有保存在队列里的向量，它们属于清场后被拒绝前尚未入队的请求，需要客户端重新发送。所有事情完成后，`cimu` 在 defer 的末尾解锁，这时新的 `CreateIndex` 才能运行。把整段过程与普通的 `SaveIndex` 对照：`SaveIndex` 不换核心，只是把当前已建索引持久化到磁盘；`RegenerateIndexes` 则既丢内存对象也删磁盘目录，随后把一切都初始化成空，两者的语义方向正好相反。

<figure class="wiki-viz" data-viz="vald-flush-state-diff" data-kind="state-diff" data-title="RegenerateIndexes 前后：旧核心被关闭、统计重载、计数保留"></figure>

## 关键取舍

- **清空 vs 保留历史**：要的是干净索引，所以内存映射、图上对象、磁盘的 `origin` 与 `backup` 目录都被清掉；但 `nocie`、`lastNocie`、`nogce`、`nobic` 这几个计数仍然保留，因此对外读到的“建索引次数”“主动 GC 次数”不会因 Flush 归零。需要计数归零的话得另找路径。
- **立即拒绝而非排队**：正在 Flush 时再调 Flush 返回 `ErrFlushingIsInProgress` 并被 handler 转成 Aborted，没有队列；正在索引或保存时却会等。选择立即拒绝避免并发清场和锁的嵌套。
- **删除错误只记日志**：删磁盘目录失败只写错误日志不中止流程；这样做让后续重建尽可能完成，但可能留下删不掉的旧目录残留在后面被重新写入。
- **窗口不可取消**：拿到 `cimu` 并把两个标志置位之后，后续的 `kvs.Close`、删目录、`newNGT`、`old.Close` 都不再检查 ctx（`DeleteDir` 忽略 ctx），只能等它们完成。

## 边界与常见误解

1. **Flush 不是“把待处理队列落盘”**：`RegenerateIndexes` 删除队列中的未提交内容并清掉一切，和 `SaveIndex` 把已建索引写盘恰好相反。它清掉 `kvs` 映射和磁盘目录，之后新的插入要从空图重新开始。
2. **不会清零全部计数**：`copyNGT` 只把 `nn` 的 `nobic` 拷回并将 `nopvq` 置零；不拷 `nocie`、`lastNocie`、`nogce`，因此前两者保留旧值。旧 `core` 上未来的调用会被 `Close` 挡住并释放，但统计口径并不重置。
1. **Flush 不是“把待处理队列落盘”**：`RegenerateIndexes` 删除队列中的未提交内容并清掉一切，和 `SaveIndex` 把已建索引写盘恰好相反。它清掉 `kvs` 映射和磁盘目录，之后新的插入要从空图重新开始。调用前若还有未建索引的批量数据，应先考虑 `CreateIndex` 把已接收的向量固化到图上，否则这些只存在于队列与磁盘旧目录里的内容会随清场一起消失。
2. **不会清零全部计数**：`copyNGT` 只把 `nn` 的 `nobic` 拷回并将 `nopvq` 置零；不拷 `nocie`、`lastNocie`、`nogce`，因此前两者保留旧值。旧 `core` 上未来的调用会被 `Close` 挡住并释放，但统计口径并不重置。把 Flush 理解成“整个服务回到出厂状态”会误判监控曲线。第三个观测点是 `statisticsCache`，它由 `loadStatistics` 从新核心重新取数，旧缓存虽在对象上，但在启用统计时会被新的空图统计覆盖。
3. **等待的只是索引与保存，并非所有后台活动**：`RegenerateIndexes` 开头拒绝只读副本与已在清场的调用；随后只等 `indexing` 与 `saving` 两种状态清空。进窗口后的 `IsFlushing()` 挡的是另一轮清场，`cimu` 挡的是 `CreateIndex` 及其内部的 `removeInvalidIndex`。前后检查不对称，但都落在进入临界区之前或窗口里，不存在两轮清场并行。
4. **失败返回后旧数据可能已不在原目录**：`DeleteDir` 的错误只记日志、不中止流程，因此即使之后的 `newNGT` 报错返回，磁盘上的 `origin`（及 CoW 时的 `backup`）也可能已被删掉，同时 `flushing` 与 `indexing` 会被 defer 复位。不要把它当作“失败就保持原状”的事务；若需要保留原索引，应先做副本或在调用前停写并考虑退出路径。4. **只删 `origin` 与 `backup`**：`broken` 里保留的坏索引备份不受影响，`tmpPath` 的临时写入目标也不在删除范围内；如果 `inMem` 为真，磁盘目录一律不动。
5. **失败可能是 Internal 而非 Aborted**：Flush handler 只把两种 sentinel 包成 Aborted，ctx 取消导致的等待中断会落入 Internal。`CreateIndex`、`SaveIndex` 也有各自的错误映射，不是与 Flush 共用一个 switch 分支。
6. **CoW 开启时 `prepareFolders` 会重建 `backup`**：清场删除 `backup` 之后，`newNGT` 调用 `prepareFolders` 又把它建出来并把新的临时目录存进 `tmpPath`；所以清场后不一定“所有目录都不存在”。

## 源码落点

- `pkg/agent/core/ngt/service/ngt.go`：`ngt`、`newNGT`、`copyNGT`、`RegenerateIndexes`、`loadStatistics`、`IsFlushing`、`IsIndexing`、`IsSaving`、`initNGT`、`prepareFolders`、`Close`。
- `pkg/agent/core/ngt/handler/grpc/flush.go`：`server.Flush` 的调用与错误包装。
- `internal/file/file.go`：`DeleteDir` 的早退与 `RemoveAll`。
- `internal/core/algorithm/ngt/ngt.go`：`New` 调 `gen(false, ...)`，后者 `create` 创建空图；`Close` 按 `smu -> mu` 顺序释放底层索引。
- `pkg/agent/core/ngt/service/ngt_test.go`：`Test_ngt_RegenerateIndexes_closesOldCore` 验证旧核心被关闭一次且新核心不同。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`pkg/agent/core/ngt/service/ngt.go` 与 `handler/grpc/flush.go`。
- [Vald 官方文档](https://vald.vdaas.org/docs/)：Flush RPC 的说明。
- [Go sync.Mutex 文档](https://pkg.go.dev/sync#Mutex)：理解 `cimu` 持有窗口内不可重入。
- 同项目组件页：[Copy-on-Write 切换与目录交换](f41-copy-on-write-switch.md)、[saveIndex 多路并发落盘](f40-save-index-parallel-persistence.md)。

## 与主核 / AI 的关系

Flush 是 agent 服务上的运维动作，作用在服务持有的索引实例、内存映射与磁盘目录上；底层图核心的创建与关闭由 `internal/core/algorithm/ngt` 承担，检索算法本身并未改变。对 AI 检索应用来说，Flush 意味着该 agent 刚建的图与尚未建图的向量一起消失，向量需要从上游重新灌入并再走 `CreateIndex`/`SaveIndex`；它不会帮你迁移到主核或其他存储。
