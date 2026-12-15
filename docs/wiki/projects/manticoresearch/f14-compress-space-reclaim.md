---
project: manticoresearch
feature: compress-space-reclaim
title: 索引的压缩与磁盘空间回收：OptimizeTask_t 统一入口、死行判变与离线重写发布
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.h
    symbols: [OptimizeTask_t, OptimizeVerb_e, ForceDiskChunk, ProcessDiskChunk]
  - path: src/sphinxrt.cpp
    symbols: [StartOptimize, Optimize, CheckValidateOptimizeParams, CommonOptimize, MergeCanRun]
  - path: src/sphinxrt.cpp
    symbols: [CompressOneChunk, SkipOrDrop, ChangeDiskChunk, RenameOptimizedChunk, PublishMergedChunks]
  - path: src/sphinxrt.cpp
    symbols: [CheckStartAutoOptimize, ProgressiveOptimize, ClassicOptimize, ManualOptimizeCutoff, GetCutOff]
  - path: src/sphinxrt.cpp
    symbols: [MergeTwoChunks, MergeNChunks, MergeDiskChunksN, DropDiskChunk]
  - path: src/sphinxrt.cpp
    symbols: [GetEffectiveSize, GetChunkSize, NumAliveDocs, MergeGuardMulti_c]
  - path: src/killlist.h
    symbols: [DeadRowMap_c, GetNumDeads, MaskAlive]
  - path: src/searchd.cpp
    symbols: [HandleMysqlOptimize, StartAndWaitOptimize, RunSynchronousOptimize]
  - path: src/indexfiles.h
    symbols: [RemoveOutdatedFiles]
---

# 索引的压缩与磁盘空间回收：OptimizeTask_t 统一入口、死行判变与离线重写发布

## 先讲个场景

一张实时表跑了三个月，每天删除并重写一批文档。查询一切正常——死行映射把已删文档挡在结果之外——但磁盘占用一路涨到初始值的三倍：每个磁盘 chunk 里躺着大量永远不会被返回的文档，它们占着词典条目、doclist 字节和属性行。运维执行 `OPTIMIZE TABLE` 之后，占用率应声下降，重启后依然保持低位。这里有个容易被误解的细节：`OPTIMIZE` 并没有「原地擦除死行」这个动作，它是把仍存活的文档**重写到一个全新的 chunk**，再把旧 chunk 从命名空间里摘掉、等引用归零后删除文件。于是空间真正还给磁盘的时刻，不在发出命令的瞬间，而在重写完成、发布切换、旧文件 unlink 三件事都做完之后。更微妙的是， daemon 还会在段数超过阈值时**自动**发起同类合并，用户手动触发与后台自触发走的是同一个 `OptimizeTask_t` 任务结构和同一条 `StartOptimize` 通道。这篇讲清楚：任务结构如何区分「压缩、合并、丢弃、拆分」等动词，压缩前怎样用死行计数判断「值不值得做」，以及离线重写的结果怎样在不阻塞查询的前提下原子发布。**先立一个源码事实：压缩与自动合并共用一套调度骨架，区别只在动词与选段策略；「把删除的空间还给磁盘」是重写加发布的组合效果，不是某一步的就地回收。**

## 一句话职责

`OptimizeTask_t` 把手动 `OPTIMIZE` 与段数超阈值的自动合并统一成一个后台作业：校验参数后由 `StartOptimize` 投递 `Threads::StartJob`，`CommonOptimize` 按动词分派到 `CompressOneChunk` / `MergeTwoChunks` / `DropDiskChunk`；前者用 `SkipOrDrop` 依据 `NumAliveDocs` 与 `GetEffectiveSize` 判变，用 `sphMerge` 离线重写成新 chunk，再经 `RenameOptimizedChunk` 与 `PublishMergedChunks` 在 serial fiber 里切换指针，旧文件置 `m_bFinallyUnlink` 后由 `RemoveOutdatedFiles` 清理，从而把死行占据的空间真正释放。

## 机制是什么

### 它解决什么

**第一，把「删除不回收」这笔账补齐。** RT 索引的删除是 O(1) 的位图置位：死行映射 `DeadRowMap_c` 只记哪些 RowID 已删，查询时靠 `MaskAlive` 跳过，文档本体一字节不动。这套设计的代价就是空间不会自己回来。压缩路径用 `NumAliveDocs` 算存活数（`GetStats().m_iTotalDocuments - tStatus.m_iDead`），`SkipOrDrop` 据此把极端情况一次性处理掉：**全死就直接 `DropDiskChunk` 丢掉整段，零死就跳过压缩，只有部分死才值得重写**。这里有个关键限定：`bCheckAlive=true` 时「零死跳过」才生效，因为压缩的收益假设就是死行占比；拆分等其他动词传 `false`，不做这个判断。

**第二，给「值不值得做」一个量化口径。** `GetEffectiveSize` 按死行比例估算有效体积：没有死行时返回 `m_iDiskUse` 原值，全部死亡返回 0，否则按 `m_iDiskUse * (1 - dead/total)` 线性折算。`GetChunkSize` 把这个估算包成单段的口径，`ProgressiveOptimize` 再用 `GetSmallestChunksByID` 按它排序选最小的几段合并。**注意这是 naive 的线性估算**，源码注释写得很直白——它只用于挑段与打日志，不是精确的字节回收量；真正的磁盘占用只能看合并后新 chunk 的实际文件。把这两个数分清，才能理解「为什么日志里的 kb 数和 `du` 的结果对不上」。

**第三，把手动与自动合并收进同一条任务通道。** 手动路径从 `HandleMysqlOptimize` 解析语句，经 `RunSynchronousOptimize` 造一个 `eManualOptimize` 任务；自动路径从 `CheckStartAutoOptimize` 在段数超过 cutoff 时造一个 `eAutoOptimize` 任务。两者都调 `StartOptimize`，进而都进入 `Optimize` → `CommonOptimize`。区别只在：`eAutoOptimize` 强制走 `ProgressiveOptimize`（选最小段、按 cutoff 收敛），而手动无 cutoff 时按 `g_bProgressiveMerge` 决定走 progressive 还是 `ClassicOptimize`（永远合并第 0、1 段）。**「同一任务、不同策略」是这道题的主结构。**

<figure class="wiki-viz" data-viz="manticoresearch-compress-optimize-flow" data-kind="flow-chart" data-title="OptimizeTask_t 触发的分支" data-steps="5"></figure>

### 它不解决什么

- **不做原地擦除。** 没有任何代码把死行字节从旧文件里「挖掉」；回收靠重写新段加替换旧段。
- **不保证一次命令立刻回收。** 手动命令经 `StartAndWaitOptimize` 轮询等待，自动合并只是投递作业后返回；压缩尚未完成时磁盘占用不会下降。
- **不精确计算可回收字节。** `GetEffectiveSize` 是线性估算，只为选段与日志服务，不是文件系统的真实占用。
- **不阻塞写入。** 重写在协程后台做，重写期间收集的 kill 与新属性更新在 serial fiber 里补到新段上，详见「怎么实现的」。
- **不合并 RAM 段。** 这里处理的是磁盘 chunk；RAM 段的合并走另一套 worker 流程。
- **不处理跨节点协调。** 每个 daemon 在本地表上独立调度自己的合并，复制到其他节点是另一条链路。
- **不在压缩时改变 schema。** 新段沿用旧段的设置；若合并期间发生 `ALTER`，发布阶段用 `SetChunkRuntimeSettings` 把运行时设置补回去。

### 上下游是谁

- **上游**：`searchd.cpp` 的 `HandleMysqlOptimize` / `StartAndWaitOptimize` / `RunSynchronousOptimize` 处理 `OPTIMIZE TABLE` 语句；`sphinxrt.cpp` 的 `CheckStartAutoOptimize` 在刷盘与提交路径（约 5680、10356 行处的调用点）检查段数并投递自动任务。
- **下游**：`sphMerge` / `sphMergeN` 负责把存活文档写成新文件，`PreallocDiskChunk` 预分配目标 chunk，`RenameOptimizedChunk` 给新段分配 chunk ID 与文件名，`PublishMergedChunks` 用 `RtWriter` changeset 切换段集合，`SaveMeta` 持久化段清单，`RemoveOutdatedFiles` 风格的外部文件清理由 `RemoveOutdatedOwnedExternalFiles` 完成。
- **协作方**：`DeadRowMap_c` / `GetNumDeads` 提供死行计数，`MergeGuardMulti_c` 管理 `m_bOptimizing` 标志，`RTMergeCb_c` 把关停信号与 kill 收集接进合并进度回调，`PublishSystemInfo("OPTIMIZE")` 提供可观测打点。

## 数据结构长什么样

### OptimizeTask_t 的七个动词

`src/sphinxrt.h` 里的 `OptimizeTask_t` 是一个很小的 POD：一个 `OptimizeVerb_e m_eVerb`，四个参数 `m_iCutoff`（目标段数上限）、`m_iFrom` / `m_iTo`（源段与目标的 chunk ID）、`m_bByOrder`（参数是否按序号而非 ID 解释），外加一个 `m_sUvarFilter`（拆分过滤用的用户名变量）。动词枚举共七个：`eManualOptimize`（手动整体优化）、`eDrop`（丢弃单段）、`eCompress`（压缩单段）、`eSplit`（按条件拆分）、`eMerge`（合并指定两段）、`eAutoOptimize`（自动按 cutoff 收敛）、`eDedup`（段内去重）。**注意 `eManualOptimize` 与 `eAutoOptimize` 本身不指定源段**，它们最终都落到「选哪些段、合并到几个」的策略函数上；而 `eDrop` / `eCompress` / `eSplit` / `eDedup` 都是单段动作，靠 `m_iFrom` 定位。校验函数 `CheckValidateOptimizeParams` 用 `CheckValidateChunk` 逐项检查 `m_iTo` 与 `m_iFrom`，`eMerge` 会贯穿检查两个参数（源码里刻意不 break），校验通过后把 `m_bByOrder` 清掉再返回。

### 死行计数与有效体积的估算

磁盘 chunk 的状态里有两个容易混的数字：`GetStats().m_iTotalDocuments` 是段内文档总数（含死行），`CSphIndexStatus::m_iDead` 是死行数。二者相减得 `NumAliveDocs`。`DeadRowMap_c` 在 `src/killlist.h` 里提供 `GetNumDeads` 与 `MaskAlive`：前者给出死行计数，后者在查询时把存活行掩码交给上层。压缩路径并不直接遍历死行映射来统计——它读的是状态里的计数，这把 O(段内文档数) 的统计降成 O(1) 的字段读取。`GetEffectiveSize` 再用这两个数算一个「看起来还活着多大」的估算值，公式分支只有三条：零死、全死、部分死线性折算。**这套估算与真实文件体积的偏差，正是「死行比例决定合并收益」这张图要表达的东西：比例越高，估算值与真实占用的落差越大，重写收益越高。**

<figure class="wiki-viz" data-viz="manticoresearch-compress-space-scale" data-kind="space-scale" data-title="活跃文档与死行在段内的空间占比"></figure>

### 发布用的 changeset 与守卫

`PublishMergedChunks` 接收一个 `fnPusher` 回调，在 `RtWriter()` 造出的 changeset 上从空段集合开始重建：遍历当前所有 disk chunk，若回调认领了某个 chunk ID 就把新段加进去、否则原样留住旧段。`changeset.m_pNewDiskChunks` 最终要么整体发布，要么在没有任何 chunk 被替换时置空丢弃——**「找不到 victim 就什么都不改」是发布阶段的安全底线**，对应源码里那句 warning「unable to locate victim chunk after merge, leave everything unchanged」。`MergeGuardMulti_c` 是另一半：构造时给参与合并的每段置 `m_bOptimizing=true`，析构时复位，且 `GetSmallestChunksByID` 会跳过正在优化的段，从而避免同一段被两个合并作业同时选中。

### 压缩前后的文件体积该怎样读

把 `GetEffectiveSize` 的三条分支画成量化对照会更有体感。假设某段 `m_iDiskUse = 100 MB`、总文档 1,000,000：死行 0 时有效体积 100 MB，`SkipOrDrop` 会跳过压缩；死行 1,000,000 时有效体积 0，整段被丢弃；死行 500,000 时有效体积约 50 MB，重写后的新段大致落在这个量级，文件系统上能回收约一半。这里要强调三点：一是 `m_iDiskUse` 来自 `CSphIndexStatus`，不是 `stat` 出来的文件长度之和；二是线性折算只是选择用，源码注释自己叫它 naive formulae；三是压缩期间若有新 kill 进来，它们会通过 `RTMergeCb_c` 的 `GetKilled()` 收集，在发布前对**新段**再执行一次 `KillMulti`，所以新段的死行数不会是重写那一刻的旧值。理解了这三点，就不会把「有效体积估算」错当成「压缩后精确磁盘占用」。

<figure class="wiki-viz" data-viz="manticoresearch-compress-state-diff" data-kind="state-diff" data-title="压缩前后索引文件体积的量化变化" data-steps="3"></figure>

## 怎么实现的

### 入口一：手动 OPTIMIZE

`HandleMysqlOptimize` 解析 `OPTIMIZE TABLE` 语句，为每张目标表造一个 `eManualOptimize` 任务，`RunSynchronousOptimize` 填好 `m_iCutoff`（有 cutoff 时非零），再调 `StartAndWaitOptimize`。后者先在有 cutoff 时 `ManualOptimizeCutoff` 把值存进原子字段，再 `StartOptimize`；投递成功后用 `PollOptimizeRunning` 轮询，直到 `OptimizesRunning()` 归零。带 cutoff 时还会复查 `GetStatus(&tStatus).m_iNumChunks`：没达到目标就再投一轮，两轮仍不达标则返回「did not reach the requested cutoff」错误。**这段逻辑解释了「OPTIMIZE TABLE 是同步命令，但底层作业是异步的」这一表象：同步性由调用方的轮询提供，不是任务本身阻塞。**

### 入口二：段数超阈值的自动合并

`CheckStartAutoOptimize` 在刷盘与提交路径上被调用。它先取 `AutoOptimizeCutoffMultiplier()`，为零则直接返回；然后乘以 `GetCutOff(m_tMutableSettings, m_tSchema.HasKNNAttrs())`——设置里显式给了 `OPTIMIZE_CUTOFF` 就用它，否则 KNN 表取 `m_iOptimizeCutoffKNN`、普通表取 `m_iOptimizeCutoff`；若既没显式设置也没有 `OptimizeCutoffExplicit()`，再把结果抬到至少 2。当 `GetDiskChunksCount() <= iCutoff` 时不做任何事，否则造一个 `eAutoOptimize` 任务调 `StartOptimize`。**cutoff 是「最终允许剩几段」，不是「本次合并几段」**，这个区别在 `ProgressiveOptimize` 里体现得更清楚。

### 共同的调度骨架

`StartOptimize` 先看 `GetNumOfLocks()>0`——有刷盘锁在身就拒绝，返回 false，调用方据此报「Can't optimize frozen table」；通过则 `StartRoutine()` 登记活跃协程，再 `Threads::StartJob` 投递 lambda：作业体里 `PublishSystemInfo("OPTIMIZE")` 打点、把表名写进 `m_dCrashIndex`，调 `Optimize`，最后 `StopRoutine()`。进入 `Optimize` 后先打日志与 `CheckValidateOptimizeParams`，再算并行上限 `iParallelMerges = Max(1, ParallelChunkMergesLimit())`，若 `OptimizesRunning() >= iParallelMerges` 就打印「Escape optimize as ... tasks is already running」直接返回；随后 `MergeCanRun()` 检查 `m_tSaving.IsInterrupted()` 与 `m_bOptimizeStop`，通过才 `m_tOptimizeRuns` 加一、进 `CommonOptimize`，退出时减一并通知等待者。**四道闸门——锁、参数、并行数、关停标志——都在真正动文件之前。**

### 压缩单段：判变、重写、改名、发布

`CompressOneChunk` 是「回收空间」最纯粹的形态。它按 `m_iFrom` 取 `DiskChunkByID`，取不到就 warning 返回；接着 `SkipOrDrop(iChunkID, tVictim, true, pAffected)` 做判变：全死直接丢段、零死跳过，只有部分死继续。之后打一条 `compress %d (%d kb)` 日志，用 `MergeGuardMulti_c` 把 victim 标成优化中，`RTMergeCb_c` 接上关停与 kill 收集，`ChangeDiskChunk("compress", pVictim, tProgress, { nullptr, 0 })` 内部调 `sphMerge(&tChunk, &tChunk, ...)` 把存活行重写到一个 `.tmp` 预分配的新 chunk。重写完成后 `RenameOptimizedChunk` 用 `m_tChunkID.MakeChunkId` 分配正式 ID 并 `Rename` 到正式文件名。随后进入 `ScopedScheduler_c tSerialFiber(m_tWorkers.SerialChunkAccess())` 序列化临界区：`SetKillHookFor(nullptr, iChunkID)` 重置 kill hook、对**新段**执行 `KillMulti(tMonitor.GetKilled())` 补上重写期间积攒的删除、把 victim 的 `m_dPostponedUpdates` 用 `UpdateAttributesOffline` 补进新段并 `Reset`、`CollectOwnedExternalFiles` 记下旧外部文件，最后 `PublishMergedChunks("compress", ...)` 替换段指针。成功后给旧段置 `m_bFinallyUnlink=true`、新段置 false，`SaveMeta()`、`Preread()`、`RemoveOutdatedOwnedExternalFiles(dOldExternalFiles)`，收尾记一条 `compressed a=..., new=..., killed=...`。**整条路径里没有一步修改旧段字节：旧文件只是从段清单里消失，引用归零时才由析构 unlink。**

### 合并两段与清理空段

`MergeTwoChunks` 按 `iAID` / `iBID` 取两个段，用 `MergeGuardMulti_c` 同时标记，`MergeNChunks` 走的是同一套骨架但用 `sphMergeN` 合并 N 段：先离线 `MergeDiskChunksN` 生成新段，再 `RenameOptimizedChunk`，进 serial fiber 重置各源段 kill hook、对新段补 `KillMulti(tMonitor.GetKilled())`、用 `GatherUpdates::FromChunksOrSegments(dChunks)` 汇集各源段的延后属性更新并 `UpdateAttributesOffline`，然后用一个 `fnFilter` 让 `PublishMergedChunks` 把最后一个源段换成新段、其余源段从集合中移除。所有源段置 `m_bFinallyUnlink=true`，新段置 false，再 `SaveMeta` / `Preread` / 清外部文件。`ProgressiveOptimize` 在循环里还先 `GetSmallestChunksByID` 取最小的几段、剔除空段并 `DropDiskChunks`、按 ID 排序（保证 A 比 B 老，源码注明这是为 ALTER RECONFIGURE 而非位图 kill-list 服务）、逐段标记 `m_bOptimizing`，最后 `MergeNChunks`。`ClassicOptimize` 则最简单：只要段数 ≥2 就反复 `MergeTwoChunks(ChunkIDByChunkIdx(0), ChunkIDByChunkIdx(1), ...)`。

### 发布临界区与命名空间回收

所有「改写段清单」的动作都必须先拿 `m_tWorkers.SerialChunkAccess()`。`PublishMergedChunks` 在这个临界区里用 `RtWriter()` 造 changeset、从空集合重建段数组；`SetChunkRuntimeSettings` 给新段补回合并期间可能变更的运行时设置；若没有任何 chunk 被替换就丢弃整个 changeset。发布之后 `SaveMeta()` 把新段清单写进 meta 文件，`Preread()` 重新建立读取视图——**先发布内存指针、再持久化清单、最后重建预读视图**的顺序，保证崩溃恢复与在线查询都只看到完整版本。旧段文件靠 `m_bFinallyUnlink=true` 让引用计数归零时删除，外部文件（如列存、向量侧附带文件）靠 `CollectOwnedExternalFiles()` 前后两次快照的差集由 `RemoveOutdatedOwnedExternalFiles` 清理。这正是「空间真正还给磁盘」的最后一环：不是发布那一刻，而是旧段对象析构、文件被 unlink 的那一刻。

## 一次操作里数据怎么变

以一张有 5 个磁盘 chunk、其中第 2 号段一半文档已删、运维执行 `OPTIMIZE TABLE` 为例：

1. **投递**：`HandleMysqlOptimize` 造 `eManualOptimize` 任务，`StartOptimize` 过掉锁检查，`StartJob` 投递，`PublishSystemInfo("OPTIMIZE")` 打点，调用方开始 `PollOptimizeRunning` 轮询。
2. **分派**：`Optimize` 过参数校验、并行数闸门与 `MergeCanRun()`，`CommonOptimize` 按 `g_bProgressiveMerge` 选策略；假设走 progressive，`ProgressiveOptimize` 用 `GetCutOff` 算出 cutoff，`GetSmallestChunksByID` 按 `GetEffectiveSize` 排序选最小的几段。
3. **重写**：`MergeNChunks` 调 `sphMergeN` 把选中段的存活文档写成新的临时 chunk，`RenameOptimizedChunk` 分配新 ID 并改名到正式文件名；期间新来的 kill 与属性更新分别由 `RTMergeCb_c` 与 `m_dPostponedUpdates` 收集。
4. **发布**：进入 serial fiber，重置 kill hook，对新段 `KillMulti` 与 `UpdateAttributesOffline`，`PublishMergedChunks` 用 changeset 把源段换成新段，`SaveMeta` / `Preread` 落到磁盘与读取视图，旧段置 `m_bFinallyUnlink=true`。
5. **回收**：旧段对象引用归零后析构 unlink 文件，`RemoveOutdatedOwnedExternalFiles` 删掉不再被引用的外部文件，文件系统可用空间上升；`OptimizesRunning()` 归零，`PollOptimizeRunning` 结束，命令返回。

贯穿这五步的不变量是：**段清单的任何变更都发生在 serial fiber 里、以整体 changeset 的形式发布；查询线程在此期间要么看到旧段集合、要么看到新段集合，不会看到半更新的集合**。变体也很清楚：若第 2 号段全部文档已删，`SkipOrDrop` 直接 `DropDiskChunk`，连重写都省了；若零死，压缩被跳过，磁盘占用不变；若合并期间收到关停信号，`MergeCanRun()` 与 `RTMergeCb_c::NeedStop()` 会让作业提前返回，旧段集合保持原样。自动合并的区别只在第 1 步：`CheckStartAutoOptimize` 投递 `eAutoOptimize` 任务，没有调用方轮询，后续第 2–5 步完全相同。

把「回收」与「释放」两条时间线分开看会更清楚：回收线是逻辑动作——从段清单里移除 victim、把新段挂上去，它发生在 serial fiber 的瞬间；释放线是物理动作——旧文件从文件系统消失，它发生在引用计数归零与 `RemoveOutdatedOwnedExternalFiles` 执行时。两条线之间的延迟取决于还有没有在途查询持有旧段引用。**「OPTIMIZE 返回了但 `df` 没涨」往往不是机制失效，而是旧段还被某条长查询引用着。** 一个运维上的推论也值得写下来：因为有 `MergeCanRun()` 的关停检查，关停期间不会留下半合并段——要么合并完成并发布，要么旧集合原样保留，不存在「合到一半的段」进入服务。

## 关键取舍

**重写替换 vs 原地擦除。** 选重写，代价是合并期间磁盘上同时存在旧段与新段、峰值占用上升，且要重写整段数据；收益是旧段自始至终不可变，查询与合并可以并发，且发布只是一瞬间的指针切换。对「写多删少、查询密集」的负载，这个取舍非常划算。

**线性有效体积估算 vs 精确统计。** `GetEffectiveSize` 用 `dead/total` 线性折算，代价是估算值不等于真实可回收字节；收益是选段时只读状态字段、O(1) 完成，且规则简单可预测。它把「估算」与「发布」彻底解耦——发布从不依赖估算的准确性。

**统一任务结构 vs 每动词一套入口。** `OptimizeTask_t` 把七个动词塞进一个结构，代价是每个动词的参数字段有冗余（单段动作不用 `m_iTo`，整体优化不用 `m_iFrom`）；收益是手动与自动合并共享同一套校验、并行控制、关停检查与打点，不会各自漂移。

**serial fiber 发布 vs 细粒度锁。** 段清单变更集中在一个临界区里整体替换，代价是发布时要短暂独占 worker；收益是绝不会出现「两个合并同时改同一段」或「victim 找不到却改了清单」的中间态，`MergeGuardMulti_c` 与 `GetSmallestChunksByID` 的 `m_bOptimizing` 跳过共同把重复选段挡在外面。

**cutoff 收敛 vs 一次合并到底。** `ProgressiveOptimize` 每次只选最小的几段、循环到剩余段数 ≤ cutoff，代价是一次 `OPTIMIZE` 可能多轮；收益是每轮重写量小、可随时被关停打断、对写入的干扰平坦。`ClassicOptimize` 的无脑两两合并只留给显式关闭 progressive 的兼容场景。

## 边界与常见误解

- **以为 OPTIMIZE 会原地删掉死行，其实它重写一个新段再替换旧段**：旧文件只在引用归零后才被 unlink。
- **以为手动与自动合并是两套实现，其实都走 `OptimizeTask_t` → `StartOptimize` → `CommonOptimize`**：差别只在动词与选段策略。
- **以为 `m_iCutoff` 是「本次合并几段」，其实它是「最终允许剩几段」**：`ProgressiveOptimize` 循环到 `iFinallyRemainigChunks <= iCutoff` 才停。
- **以为 `GetEffectiveSize` 给出精确可回收字节，其实它是 `m_iDiskUse * (1 - dead/total)` 的线性估算**：源码注释自称 naive formulae。
- **以为零死行也会被压缩一遍，其实 `SkipOrDrop` 在 `bCheckAlive=true` 时直接跳过**：只有部分死的段才进重写。
- **以为全死段也要重写，其实 `SkipOrDrop` 直接 `DropDiskChunk`**：连临时文件都不产生。
- **以为关停会留下半合并段，其实 `MergeCanRun()` 与 `RTMergeCb_c` 的 `NeedStop()` 让作业整段放弃**：要么发布完成，要么旧集合原样。
- **以为新段只含重写那一刻的存活文档，其实重写期间的 kill 与属性更新会在 serial fiber 里补进去**：靠 `GetKilled()` 与 `GatherUpdates::FromChunksOrSegments`。
- **以为 `eManualOptimize` 与 `eAutoOptimize` 指定具体源段，其实它们靠策略函数选段**：`m_iFrom` / `m_iTo` 只给单段动作与 `eMerge` 用。
- **以为发布失败会导致段清单半更新，其实 `PublishMergedChunks` 找不到 victim 就把 changeset 置空丢弃**：warning 后原样返回。
- **以为 `ALTER` 期间的合并会让新段用旧设置，其实 `SetChunkRuntimeSettings` 在发布阶段补回运行时设置**：源码注释明确提到 prealloc 发生在合并前、期间可能有 ALTER。

## 源码落点

任务结构与动词枚举在 `src/sphinxrt.h` 的 `OptimizeTask_t` / `OptimizeVerb_e`，接口入口有 `ForceDiskChunk` / `ProcessDiskChunk`。调度骨架在 `src/sphinxrt.cpp` 的 `StartOptimize` / `Optimize` / `CheckValidateOptimizeParams` / `CommonOptimize` / `MergeCanRun`；自动触发在 `CheckStartAutoOptimize` / `GetCutOff` / `ManualOptimizeCutoff`，两种策略在 `ProgressiveOptimize` / `ClassicOptimize`。压缩与合并在 `CompressOneChunk` / `SkipOrDrop` / `ChangeDiskChunk` / `MergeTwoChunks` / `MergeNChunks` / `MergeDiskChunksN` / `DropDiskChunk`；体积估算在 `GetEffectiveSize` / `GetChunkSize` / `NumAliveDocs`，并发标记在 `MergeGuardMulti_c`。发布在 `RenameOptimizedChunk` / `PublishMergedChunks`，外部文件清理是 `RemoveOutdatedOwnedExternalFiles`（与 `src/indexfiles.h` 的 `RemoveOutdatedFiles` 同思路）。死行计数接口在 `src/killlist.h` 的 `DeadRowMap_c` / `GetNumDeads` / `MaskAlive`。SQL 入口在 `src/searchd.cpp` 的 `HandleMysqlOptimize` / `StartAndWaitOptimize` / `RunSynchronousOptimize`。

## 参考

- [Manticore 官方手册：OPTIMIZE TABLE](https://manual.manticoresearch.com/Securing_and_compacting_an_index/Compacting_an_index)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：RT 表的磁盘 chunk 与优化](https://manual.manticoresearch.com/Real_time_indexes)

## 与主核 / AI 的关系

这一页对应「不可变对象 + 整体发布」这一通用模式：要把一批旧数据替换成新数据，最稳的办法不是就地改，而是离线造好新版本、在一个短临界区里整体换指针、让旧版本随引用归零自然消亡。Manticore 把这套模式用在磁盘 chunk 上，给出三条可借鉴的纪律：**判变先于动手**（`SkipOrDrop` 用零死/全死两个边界省掉无意义的重写）、**估算与发布解耦**（`GetEffectiveSize` 只管选段，从不参与正确性判断）、**发布临界区只做指针切换**（重活全在 serial fiber 之外）。对 agent 系统来说，向量索引的增量重建、缓存分片的换血、模型版本的灰度替换都是同一形状：把昂贵的新版本构建放在后台，把危险的状态切换压到一个可审计的瞬间。同时要记住它的边界：**回收不是发布那一刻完成的，而是旧引用全部释放之后**；把这条时间差显式暴露给运维（比如「为什么 df 还没涨」），比假装命令返回即释放更诚实。与主核 `engine/db/` 的 `txn/vacuum.c` 相比，前者是「重写整段 + 引用计数回收」，后者是「就地标记 + 后台清理」，两条路各自的代价与收益完全不同，不能混用。
