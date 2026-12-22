---
project: vald
feature: create-index-two-phases
title: CreateIndex 的删除相与插入相：先消费墓碑，再插入，取消时保留可继续的边界
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [ngt, CreateIndex, createIndexLocked, loadStatistics, CreateAndSaveIndex]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [RangePopInsert, RangePopDelete, popIfSame, getVector]
  - path: pkg/agent/core/ngt/service/ngt_test.go
    symbols: [Test_ngt_createIndexLocked_doesNotApplyInsertsAfterPartialDeletes, TestCreateIndex_exportsIndexInfoOutsideIndexingWindow]
---

# CreateIndex 的删除相与插入相：先消费墓碑，再插入，取消时保留可继续的边界

## 先讲个场景

同一条 uuid 的旧向量已经在图中，新值还在插入队列。与此同时，一份删除请求还在删除队列。一次 `CreateIndex` 要同时处理 uuid 映射、NGT 图对象、两种队列和代次计数。若先插入新值，再按旧删除的 oid 去删图，可能把刚建立的新对象删掉；若删除只做了一半，就把更新中的新插入应用上，kvs 已指向新 oid，而旧 oid 仍留在图里，变成孤儿。

源码用**删除相、插人相的顺序**组织一次构建。更值得注意的是取消的处理：某一删除已经被应用之后，如果此时才看到上下文失效，插入相可以不作，但本轮的建图与计数仍要尝试完成。读起来违反直觉，却避免了这条更新保留一半队列语义。读图时还要注意，源码里的删除是唯一性映射，删除返回成功表示映射已不再存在，但图内核的移除仍单独返回错误。本文以 `createIndexLocked` 为主线，拆出上层的等待、两相与核心建图、计数以及错误返回。

## 一句话职责

`createIndexLocked` 在一个 `cimu` 保护的窗口里，按快照时间 `now` 先调用 `RangePopDelete` 应用删除，再视 ctx 决定是否调用 `RangePopInsert`；随后调用图核心建索引，成功才增加 `nocie` 与已处理队列计数。上层 `CreateIndex` 负责入口拒绝、并发去重、等待彼此不重叠，以及完成后可选地上报索引信息。

## 机制是什么

### 先删除是防新对象误伤，不只是为了顺序好看

删除相在回调前检查 kvs 时间戳，已索引对象比删除更新时返回 false。否则调用 `kvs.Delete` 取 oid，再调用核心 `Remove`。插入相也检查 kvs，新插入不比旧对象更新时返回 true 滑过；通过才 `Insert` 与更新映射。两个方向都必须看已经索引的对象与 `now`，所以单独切换函数调用顺序不会得到同样的结论。

### 同时间戳不是为了谁先执行就谁赢

源码写 `kts > dts` 就跳过删除，而 `kts >= timestamp` 就跳过插入。因此索引对象与新插入等值时，旧对象不被插入替换。写成简单的先插后删会破坏这一点；即使在正确的两相里，每项仍要各自计算是否可应用，不是队列全量执行。

### 图提交与计数是分开的

两相处理 `ngt` 的映射与待索引对象，`n.core.CreateIndex(poolSize)` 才让图核心完成自己的建图。核心成功后 `created=true`，`nocie` 与 `nopvq` 才增长。`nopvq` 积攒已经处理但未由一轮成功保存兑现的数量，并非当前双队列里的长度。取消造成的保留队项和失败返回，使这个流水线的完成状态不能只看 RPC 是否返回成功。

<figure class="wiki-viz" data-viz="vald-createindex-phase-machine" data-kind="step-machine" data-title="删除相、上下文断点与插入相的推进路线"></figure>

## 数据结构长什么样

### 对象、映射与队列各有参与角色

`ngt` 持有 `kvs` 双向映射、`vq` 双队列、图核心 `core`、`fmap map[string]int64`，以及决定能否开始或继续的原子状态。`kvs.Delete(uuid)` 同时删除正反向关联并回传旧 oid；`kvs.Set(uuid,uint32(oid),timestamp)` 把 uuid 指向本次新 oid。图里的对象以 oid 删除或替换，uuid 是外部接口与队列使用的名称。删除映射失败并 `Remove` 失败时，已有详细账目：`fmap[uuid]` 记下整数形式的 oid，仍用 `fmu` 保护。

`ctx context.Context` 不是普通缓存值，它可被取消或超时。运行时读 `ctx.Err()`；若已取消，`ctx.Done()` 的通道处于可读状态。两相中的回调使用它作为提前停下的信号。`now := time.Now().UnixNano()` 在进入窗口后拍下，两项调用都接收这个 `now`，本轮不会把更晚的新任务算进来。

### 每个容器记得什么

两相会改写四个对象：`n.vq` 的插入与删除侧、`n.kvs` 的正逆映射、`core` 中的图对象与 `n.fmap` 的失败 uuid 到 oid 的映射。插入队列元素除了 uuid 还携带 `vector []float32` 与 `timestamp int64`；删除侧同样按 uuid 组织，但没有向量。`n.kvs.Set` 把 uuid 指向新 oid 并把旧映射替换掉，返回的是成功与否，调用方另存旧 oid 供清理。`vq.IVQLen` 与 `vq.DVQLen` 是队列项计数，队列的读写可能并发，入口读长度并不冻结快照；操作结果以实际返回值为准。

```text
kvs: u1 ─oid=3,kts=5─▶ 图中旧对象（等待删除时 kvs 仍在）
dl:  删除 u1 @ 10        （只有时间戳与 uuid）
il:  插入 u1 @ 11        （还携带新向量）
```

### 局部计数代表这一轮掌握的事实

`vqProcessedCnt` 是窗口里累计的 `uint64`，删除回调应用后加一；插入回调通过后更新映射并计数。只插了图却未完成映射不算这次回调的处理成功。它在当前轮完成建图且核心成功时加到 `nopvq`。`icnt` 是插入相内 `atomic.Uint32`，只统计成功完成的插入数，供未显式提供 `poolSize` 时选择核心建图的池大小。它和跨阶段累计的 `vqProcessedCnt` 职责不同。

### 失败映射的键与图对象 id

`fmap` 的值是 `int64`，写入口把 `int64(oid)` 存进去，同一条 uuid 在 kvs 的值是 `uint32`。这种区别留下一个直接可读的失败账本；`removeInvalidIndex` 路径删除无效映射后也把失败的 oid 写入这里，不只删除相。因此 fmap 非空不代表本轮一定删过，前轮残留或保存前清理都可能留下记录。成功插入同一 uuid 后清 fmap 键，下一次保存把它与图数据一并考虑。

### 锁、标志与时间窗不是同一把锁

`cimu` 在整个 `createIndexLocked` 作用域持有；`smu` 在 `saveIndex` 的落盘窗口持有；两者服务于构建和保存互相等待的流程。`indexing`、`saving` 是原子布尔状态，`wfci` 是进入等待的调用计数；入口在等待前依据它们和 `flushing` 决定是否等待。`nocie` 和 `lastNocie` 是保存去重时比较的代次与已记账代次；`nopvq` 还需成功保存才扣减。`fmu` 单独保护失败映射。接口没有把这些字段合并为一个统一事务结构。

<figure class="wiki-viz" data-viz="vald-createindex-collections" data-kind="collection-state" data-title="删除相、插入相之后插入队列与失败映射的状态"></figure>

## 怎么实现的

### CreateIndex 的三个入口条件

`CreateIndex(ctx,poolSize)` 先拒绝只读副本 `ErrWriteOperationToReadReplica` 和刷新中的 `ErrFlushingIsInProgress`。它用 `IVQLen()+DVQLen()` 看队列总量，为零就返回 `ErrUncommittedIndexNotFound`。然后原子增加 `wfci`。值大于一说明有等待者，该调用立刻回滚加数并返回 nil：并发通知并不让所有调用各建一次。首个调用在等待前，可能在顶层看见零队列而直接返回，另一个入口是否更新队项取决于它自己的观测，不能把双队列检查理解成跨入口的持久互斥锁。

### 等待各自状态完成，失败或取消时不遗弃调用计数

首个调用若在等待，建立 100 毫秒的 ticker，反复判断 `IsIndexing() || IsSaving() || IsFlushing()`，为空才准备执行。等待期还 `runtime.Gosched()`，让正在结束的工作得以推进。`select` 里可以返回 `ctx.Err()`；无论成功还是错误，退出这段等待都回滚 `wfci` 的一次增加。之后的 `createIndexLocked` 通过 `cimu` 串行，遇到刷新标志时也不越过窗口进核心；它早先检查过上下文，若进入窗口时已经取消，则不会应用任何队项。

### 构建窗口：索引状态先绷紧，结束后先松图锁

`createIndexLocked` 先 `n.cimu.Lock()`；`defer Unlock` 覆盖整段。设 `n.indexing.Store(true)`，并在它的 defer 中先 `indexing.Store(false)` 再 `n.gc()`。这样图构建完成后便释放阻断搜索的标志；后面的统计遍历持读锁和垃圾回收不需要把搜索一直挡着。即使 cimu 仍保持给下一轮建索引用，标志已允许搜索，两者作用范围并不相同。注释特别点名统计遍历不在这条紧绷的窗口内。紧接着再检查一次队列总量和入口 `ctx.Err()`；开始前就取消，直接 `(false,err)`，两边队项都留下。

### 删除回调：跳过，或删除映射后尝试移除图项

`n.vq.RangePopDelete(ctx,now,func(uuid string,dts int64) bool)` 用删除任务的时间戳执行。回调先 `n.kvs.Get(uuid)`，已有映射且 `kts>dts`，记 Debug 后返回 false；不能删掉索引中更新的一代。`kvs.Delete` 给出旧 oid；若这个映射不存在，记录 ID 找不到的告警并返回 true，让它按可结束处理，而不是卡住队列。拿到 oid 时调用 `n.core.Remove(uint(oid))`。如果 Remove 报错，记日志并给 `fmap[uuid]` 填入 oid，随后计数与返回 true 仍然执行。成功 Remove 同样继续，日志所写「已移除」不是新条件，源码没有在 core.Remove 出错的分支返回 false。

### 删除侧的计数不等于图移除一定成功

删除回调走到 `vqProcessedCnt++`，意味着不完整删除不会在这条路径上自动重试本次图移除：kvs 的映射已经先删，fmap 只是留下本次失败的映射。返回给 `RangePopDelete` 的 true 是应用/消费语义，不等于 core 返回零错误。不许把该计数解释成“已从图中确实删掉”。插入相 `kvs.Set` 成功后若 `exists` 表示替换过旧映射，还会尝试 `core.Remove(uint(ooid))`；若这次删除失败，也只有错误日志，不把刚更新的映射撤回。正常删除之间少一个旧映射时，这个照顾同 uuid 旧对象的补偿不会帮忙清掉它。

### RangePop 的快照与回调返回值

两相调用的不是 `Queue.Range` 那种遍历：`RangePopDelete` 对截至 `now` 的删除按新到旧递送回调；`RangePopInsert` 也使用快照，并处理截至 `now` 的插入。源码队列的回调返回值与 `popIfSame` 协作：插入回调返回 true 才按先前读到的队项身份尝试摘除，false 留下供下次裁决；删除回调同样由 applied 决定弹出还是留下。插入队列另有推迟处理：若看到一个尚在等待、时间不晚于它的删除，先让它留在队列，避免先重指向 uuid，随后那条旧删除又删到新对象。若上下文取消，两个 range 会尽早停止，不承诺一个循环把整个快照处理完。

### 两相之间：为什么恰好在这里检查取消

删除相结束后记「delete phase finished」，先 `n.gc()`，然后 `skipped := ctx.Err()`。这个断点很重要：删除相交由专门接口控制，已经应用多少由计数代表；它不会因为自己读到了取消，就贸然开始前半批的插入。如果 `skipped != nil && vqProcessedCnt==0`，函数 `return false,skipped`。此时没有已应用删除、也没有插入，核心无需替本次建图。若 `vqProcessedCnt>0`，它也不在断点处直接草率 return，而是将路线转入“只完成已经开始的删除那一边”。源码注释给出的理由是避免同一 `Update` 的插入落在删除仍排队的半套状态。

### 跳过插入相不等于跳过图提交

`skipped != nil` 且有删除时，源码记录跳过插入的告警；`RangePopInsert` 没有执行，`icnt` 保持 0。随即仍调用 `n.core.CreateIndex(poolSize)`；`poolSize` 若未指定的计算结果是零，作为核心调用的参数。这个调用会重建图的状态，而不是只对那几个插入调用 Insert。核心建图的 `poolSize` 与取消时的插入相同，若未指定且没有可用的非零配置，本例传入 0。核心成功后即使 `created=true` 也不忽略当前上下文：`n.indexing.Store(false)`、`n.nocie.Add(1)`、`n.nopvq.Add(vqProcessedCnt)`、标志 `created=true`，然后若 `skipped!=nil` 返回 `(created,skipped)`。之所以这样，删除后的图代次要与已处理计数被后续保存追赶；直接报错却没完成图提交，可能让已删映射和待保存已经应用的状态更难对齐。

### 为什么断点后不把已经应用的删除放回

取消不是撤销开关。回滚一份删除可能需要恢复 kvs 映射与原图对象，源码这里没有执行这组操作；已有回调的副作用不靠 `skipped` 恢复。它只阻止新一类操作（插入）加入，保留两个已应用的唯一依据——`vqProcessedCnt`；如果计数为零，连核心都不进入。如果删除队列有多条、取消发生在处理中间，可能已应用的若干条在队列上已消费或已处理，剩下来的仍可能仍在队列；源码并不承诺“取消后全部保留”。断点只看本轮总共应用过几个，不是只检查最后一个回调的返回码。

### 插入相的两道检查与三种落盘式错路

未取消时调用 `RangePopInsert(ctx,now,...)`。先拿 `ooid,kts,exists := n.kvs.Get(uuid)`，若 `exists && kts>=timestamp`，返回 true，跳过这次插入，让这条旧更新不盖过索引值。未被跳过则 `oid,err = n.core.Insert(vector)`。错误为 `ErrIncompatibleDimensionSize` 或 `ErrNaNOrInfVector` 时记错误并返回 true，不重试；其他插入错误记警告，随后同向量再试一次 `n.core.Insert`。重试仍失败即返回 true，不写映射、不递增 `icnt`，也没有写 fmap。不要把所有 Insert 失败都说成“写 fmap 后重试”。

### 插入成功之后，映射、旧 oid 和 fmap 的顺序

成功 `Insert` 拿到 oid，`kvs.Set(uuid,uint32(oid),timestamp)`，`icnt.Add(1)`；如果 `exists`，尝试 `core.Remove(uint(ooid))`，失败只记日志；然后 `n.fmu.Lock()` 删 `n.fmap[uuid]`，解锁，计数 `vqProcessedCnt++` 并返回 true。`fmap` 的删除没有拿 `exists` 做条件，所以成功插入为同一 uuid 时都会清对应失败账目；源码没有校验先前失败记录的 oid 是否正好等于本次被替换的 oid。源码没有检查 `kvs.Set` 的结果；因此这里不能把映射写入、旧图项移除和失败账本清除说成三条写入加补偿的原子事务。

### 建图、池大小与返回统计

两相都结束后，根据 `poolSize` 计算提交参数：它小于等于零时，如果配置的 `n.poolSize>0` 且小于 `icnt.Load()` 才选 `n.poolSize`，否则选 `icnt.Load()`。核心可以在几乎没插入时也能做图维护，因此不能因为 `icnt=0` 就推断不调用核心。`core.CreateIndex` 出错就 `return false,err`：不增加代次、不加已处理累计，已应用映射与队列不在这一分支倒退，defer 仍清 indexing 和触发 gc。核心成功则清 `indexing`，加 `nocie/nopvq`，置 `created`；若已有 `skipped` 提前返回。没有跳过时再 `loadStatistics(ctx)`。统计失败由最后一行返回，此时 `created` 仍为真、计数已加；上层调用者看到错误，不等于“本轮图没有提交”。

### 删除相返回后，还有多少条目会被正常留下

`RangePopDelete` 先枚举截至 `now` 的队项，按时间戳从大到小处理。返回 false 时仅尝试按原来的指针摘除刚比较过那一条；期间新压入的删除虽然时间更新，但不会由这次过期比较一并证明可以被丢弃，因此留着等下一轮。返回 true 时表示映射已删；源码还会按 uuid 依次弹出其删除项，取到的戳不小于本轮已比较值以覆盖并发条目，并尝试只摘除比第一个到期删除还旧的那条插入；更新的插入不随之撤回。`RangePopInsert` 也有类似身份保护：摘除之前先确认还是同一个指针，遇到尚未处理的删除则保留。

### 从底层错误到上层通知

`CreateIndex` 拿到 `created,err := n.createIndexLocked(...)`。只有 `created && n.enableExportIndexInfo` 才调用 `exportMetricsOnCreateIndex(ctx)`，尽管核心可能成功、最终统计返回了错误，或 `created=true` 伴随取消。导出若失败，`err=errors.Join(err,eerr)` 保留原来的底层错误。导出在 `createIndexLocked` 返回之后、索引锁与 indexing 标志的窗口之外运行；`TestCreateIndex_exportsIndexInfoOutsideIndexingWindow` 正是钉住导出的那一刻 `IsIndexing` 为假。不能把 K8s 上报延迟理解成整个图构建耗时。

<figure class="wiki-viz" data-viz="vald-createindex-skip-flow" data-kind="flow-chart" data-title="删除相已应用后取消：跳过插入仍走建图并计数"></figure>

## 一次操作里数据怎么变

对一次被删除盖过的插入，条件并不只写在 memstore 的可见性判断里。`RangePopInsert` 读取尚未消费的删除队项时，如果删除时间更晚，就把这条插入从队列摘掉；如果只有同等或更早的删除仍在等待，则保留插入，等待删除相先执行。因而 `CreateIndex` 的两相不是在原始待办上逐条硬跑，而是在每次快照送出之前，先由队列排除或暂存这类版本冲突。

再追踪不需要取消的一轮。kvs 中 `u1→oid3`；队列等待删除 `dts=10`，同 uuid 队列有 `its=11` 的新向量，`now` 晚于两者。删除回调检查 `kts>dts`。若是通常比删除更早的 `kts`，没有理由跳过，`kvs.Delete(u1)` 取回旧 oid 3，调用 core.Remove(3)；无错误就不添 fmap，`vqProcessedCnt=1`。若 `kts>dts`，它返回 false，不按旧删除处理；只看单独这个回调不能断言最后一定删除成功，还要看队列如何留下队项。

上下文有效，随后进入插入相。`kvs.Get` 已不命中，不需要比较旧 kts，`core.Insert` 若成功返回 oid 9，`kvs.Set(u1,9,11)` 就建立新映射，`icnt=1`，`vqProcessedCnt=2`。即使之前这个 uuid 有失败记录，fmap 中的 u1 也在这里移除。核心图批量提交成功后，持久化代次增加，处理计数累积到上一轮仍未保存的数量里；图已经包含新 oid，不表示 `SaveIndex` 已经落盘。

```text
删除相：dl 里 u1@10，il 里 u1@11，fmap 留 {u1: 42}
      ↓ 正常 ctx：删除与插入都按条件处理
队列：无适用 u1 的新任务；fmap 移除 u1
      ↓ ctx 在断点 cancel 且已有删除被应用
删除已应用：dl 不恢复；il 中尚未插入的 u1@11 保留
```

如果删除相在开始采集时已经取消，源代码的队列遍历会立即返回，回调没有机会执行。若取消发生在处理中，删除相已经调用的项不必全部消费，剩余删除可能留在队列。插入队列采集同样见上下文失效就停；对于已经复制出来的插入快照，还要先看这一项是否时间不晚于 `now`，以及有没有仍待应用的同名删除。没有冲突才递送回调。即使回调返回 true，摘除也要满足原指针未换；如果另一线程已经把 u1 的同名队项替换，本轮不会误删新指针对应的插入。后续插入残留就是下一轮的自然起点。

### 一次有成功删除、随后被取消的样例

下面把映射和图里对象的改法与队列长度分别列出；它不是源码保证的一次事务提交，只是读代码时检查在哪个位置发生了变化。

```text
起点：kvs u1→oid3，dl u1@10，il u1@11，fmap={u1:42}
删除应用后：kvs 无 u1；core.Remove(3) 返回 nil；dl 已摘除 u1；il 暂未碰
断点：ctx.Err()!=nil，但 vqProcessedCnt=1，所以不早退
路由：RangePopInsert 不进入，il 仍保存 u1@11；core.CreateIndex 若成功则 created=true、nocie+1、nopvq+1
余量不表示失败；本例调用最终返回取消错误，尽管核心提交成功。`kvs.Len()` 的实际变动与 `nopvq` 累计值也不是同一个计数。
```

## 关键取舍

**两相顺序、分相检查，是为了防孤儿与半更新，不是承诺全回滚。** 先删后插避免新映射的对象被旧墓碑误伤；删除应用后取消便不再插，保护已经留着墓碑的旧对象不被改指到新 oid。源码也清楚记录哪些失败不处理：映射已消失但 `core.Remove` 报错时 fmap 留账，不能因为队列处理成功就说图已经完整清理。

**在提交前保留有意义的失败信息。** 有删除已应用时仍提交并记代次，而不是把已运行的部分当不存在；上层仍会拿到 canceled，或者可带上统计或导出错误。调用者要区别“图曾建出了这一代”与“调用没有全部执行”。

**为不同开销设置各自的状态窗口。** 建图的 `indexing` 在图提交和统计前松开，K8s 导出又在索引函数之外；搜索等查询的可见时窗因此不被每次外发元数据整段封住。代价是必须靠计数与锁确定谁应继续或去重，不能用单一长锁当作所有流程的检验。

## 边界与常见误解

- **“先于轮询检查 ctx 取消已经保证插入绝不执行”不正确。** 取消检查在开始前与两相之间，进入插入相后不会每处理一个条目再验证，实际队列的遍历遇到取消才停下。取消是协作式信号，不是随时打断。
- **“删除相一有错误就返回 RPC 失败”不正确。** kvs 无项与 core.Remove 错误并不都使回调中止，core 移除错误记 fmap 后仍计数；核心批量建图未能成功才是此函数返回 `created=false` 的这条建设结果。
- **“超时总能退回干净状态”不正确。** 元数据、图、映射、队列并非一个原子数据库事务。需要恢复的内容依取消时点变化，不能假定 kvs、图、队列都回滚。
- **“新建之后都只清当前 uuid 的旧 oid”不充分。** 正常插入路径会删替换掉的旧 oid，但有些删除失败记录的 oid 与本次成功记录的 oid 没那么明确的对应；不承诺一次保存能把所有孤儿自动补齐。
- **“nocie 增长就说明核心完全成功了一切”不准确。** CreateIndex 锁内 core 成功先加代次，统计读取错误或随后导出错误并不撤销它；`created` 与最后 `err` 要分别看。
- **“这是幂等批处理，随便重跑两相就行”不成立。** 只有队列条件、时间戳检查、映射和核心行为一起决定重跑的后果。取消后不能在错误分支直接提前返回；若已完成删除，仍需尝试图提交与记代次，以保留后续保存的钩子。

## 源码落点

| 文件 | 符号 | 关键行为 |
|---|---|---|
| `pkg/agent/core/ngt/service/ngt.go` | `CreateIndex` | 入口、等待、并发去重、图窗口之外导出 |
| `pkg/agent/core/ngt/service/ngt.go` | `createIndexLocked` | 两相、断点、映射维护、核心提交、代次与返回值 |
| `pkg/agent/internal/vqueue/queue.go` | `RangePopDelete` | 截至 `now` 的删除快照，回调决定是否摘掉 |
| `pkg/agent/internal/vqueue/queue.go` | `RangePopInsert` | 插入快照与延后处理的保护 |
| `pkg/agent/core/ngt/service/ngt_test.go` | `Test_ngt_createIndexLocked_doesNotApplyInsertsAfterPartialDeletes` | 取消后保留插入，已应用删除仍建图计数，再跑可补齐 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Go 上下文文档](https://pkg.go.dev/context)：理解 `ctx.Done()` 的协作式取消，不等同于打断 goroutine。

## 与主核 / AI 的关系

对主核的映射是批处理的中间态设计：多个映射、图、队列共同构成可见视图，循环可以在副作用出现后中止，必须在数据处理侧为每一代记录实际已应用的数量。vald 的删除相断点让新的插入停在安全边界，是一种比笼统“全部失败就回滚”对大型图更现实的方案。

对 AI 检索系统也同样重要：重建向量索引没过统计或通知阶段，并不能推断索引没有生效。重建状态、持久化代次与调用结果应拆开看。调用方依据这类状态决定重试、保存与恢复，比只看一次接口是否返回成功更接近实际的一致性边界。
