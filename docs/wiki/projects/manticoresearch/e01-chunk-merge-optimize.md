---
project: manticoresearch
feature: chunk-merge-optimize
title: 磁盘 chunk 合并与 optimize 策略
page_type: feature
schema_version: 1
refs:
  - path: src/sphinxrt.h
    symbols: [OptimizeTask_t, StartOptimize, ForceDiskChunk, ProcessDiskChunk]
  - path: src/sphinxrt.cpp
    symbols: [CheckValidateOptimizeParams, MergeTwoChunks, MergeNChunks, MergeCanRun, PublishMergedChunks]
  - path: src/index_rotator.h
    symbols: [CheckIndexRotate_c, StepAction_c, ActionSequence_c, RunDefers, UnRunDefers]
---
## 一句话职责

RT 索引越写、磁盘 chunk 越多，查询就越慢；本页讲合并如何把多个 chunk 归并成一个、新 chunk 怎么在「旧的不动、新的原子顶上」的前提下发布，以及 optimize 的两种策略如何选块。

## 机制是什么

**`OptimizeTask_t` 用一个动词枚举覆盖七种操作。** `OptimizeVerb_e` 的取值是 `eManualOptimize`、`eDrop`、`eCompress`、`eSplit`、`eMerge`、`eAutoOptimize`、`eDedup`；参数是 `m_iCutoff`（保留多少）、`m_iFrom` / `m_iTo`（chunk 区间）、`m_bByOrder`（是否按顺序而非按编号解释 from/to）、`m_sUvarFilter`（`eSplit` 用的过滤条件）。**一个结构体承载七种语义，靠动词字段分派**——`src/sphinxrt.cpp` 里的 `operator<<` 把每种动词渲染成不同的日志文案，读那份 switch 就能看清每种操作要哪些参数。

**前置校验分两层。** `CheckValidateOptimizeParams` 先按动词决定要校验哪几个 chunk 编号（`eMerge` 校验 `m_iTo` 再 fallthrough 校验 `m_iFrom`；`eDrop`/`eCompress`/`eSplit`/`eDedup` 只校验 `m_iFrom`），校验完把 `m_bByOrder` 复位。**`CheckValidateChunk` 会先看 `pChunk->m_bOptimizing.load( std::memory_order_relaxed )`，已经在优化中的 chunk 直接拒绝并告警**——这是防止两条 optimize 抢同一块 chunk 的第一道闸。

**第二层是全局闸门。** `Optimize` 的进入条件是三连：`GetNumOfLocks() > 0` 时 `StartOptimize` 直接返回假（有保存操作在跑就不开始）；`OptimizesRunning() >= iParallelMerges` 就打印「Escape optimize as N tasks is already running」并返回；`MergeCanRun()` 为假也返回。**`MergeCanRun` 的实现只有一行：`!m_tSaving.IsInterrupted() && !m_bOptimizeStop.load( std::memory_order_relaxed )`。**

**合并本体是「先离线构建、再原子发布」两段。** `MergeNChunks` 的第一段是 `MergeDiskChunksN( szParentAction, dChunks, tProgress, tTimings )`，注释点明「merge data to disk ( data is constant during that phase )」——**待合并的 chunk 在整个构建期保持不变，所以可以并发读**。第二段在 `m_tWorkers.SerialChunkAccess()` 这把串行纤程锁下做：重置每个源 chunk 的 kill hook、把合并期收集到的删除批量施加到新 chunk（`tMerged.KillMulti( tMonitor.GetKilled() )`）、然后通过 `PublishMergedChunks` 换掉 chunk 集合。

**`PublishMergedChunks` 与它的回调是本页最精妙的一处。** 它接受一个 `std::function<bool ( int, DiskChunkVec_c& )>&& fnPusher`，遍历当前 chunk 集合，对每个 chunk 调 `fnPusher( chunkId, newChunkVec )`：返回真表示「这个旧 chunk 被替换了」，就把新 chunk 加进去并 `SetChunkRuntimeSettings` 同步运行期设置；返回假就把旧 chunk 原样留下。最后如果一次都没替换成功，就打印「unable to locate victim chunk after merge, leave everything unchanged」并把 `m_tChangeset.m_pNewDiskChunks = nullptr` 丢弃改动。**这是「以旧集合为准、逐个探询是否被替换」的发布模型，天然支持「部分替换」。**

**两种 optimize 策略的差异在选块。** `ClassicOptimize` 是一行 while：`while ( bWork && m_tRtChunks.GetDiskChunksCount() >= 2 ) bWork &= MergeCanRun() && MergeTwoChunks( ChunkIDByChunkIdx(0), ChunkIDByChunkIdx(1), &iAffected );`——**永远合并最旧的两个**。`ProgressiveOptimize` 则是「取最小的若干个、按 id 排序、标明 optimizing、合并」的循环：先 `ScopedScheduler_c tSerialFiber( m_tWorkers.SerialChunkAccess() )` 进串行段，`GetSmallestChunksByID( *pChunks )` 取最小的几个，把大小为 0 的空 chunk 单独摘出来 `DropDiskChunks`，按大小排序后截断到 `iJobSize`，**再按 `m_iId` 重排一遍**（注释解释：「we need to make sure that A is the oldest one」，因为某些操作如 ALTER RECONFIGURE 依赖顺序），然后逐个 `DiskChunkByID` 取指针、标 `m_bOptimizing.store( true )`，出串行段后 `MergeGuardMulti_c tGuard { dChosenChunks }` 再 `MergeNChunks`。

**自动 optimize 有一个可调的触发阈值。** `CheckStartAutoOptimize` 先取 `AutoOptimizeCutoffMultiplier()`，为 0 直接 return（关闭）；乘以 `GetCutOff( m_tMutableSettings, m_tSchema.HasKNNAttrs() )`；若用户没显式设过 `OPTIMIZE_CUTOFF` 且 `OptimizeCutoffExplicit()` 为假，就 `iCutoff = Max( iCutoff, 2 )`；最后 `if ( m_tRtChunks.GetDiskChunksCount() <= iCutoff ) return;`，否则建一个 `eAutoOptimize` 任务交给 `StartOptimize`。**注意 KNNAttrs 走的是另一套默认值（`AutoOptimizeCutoffKNN()`，代码里是 `Max( GetNumPhysicalCPUs()/2, 1 )`）**——向量索引的合并代价不同，阈值也要不同。

**`ForceDiskChunk` 是另一条路径：把 RAM 段强制落盘成新 chunk。** 它不是合并，但同样要经过 chunk 集合的换装；`ForceDiskChunkResult()` 返回 `RtActionResult_e`（`OK`/`TABLE_UNUSABLE`/`TABLE_USABLE`），后者注释写着「operation failed after publishing valid table state; report the error without dropping the table」——**「失败了但表还是可用的」被单独建模成一个返回值**，这让调用方能区分「致命」与「已发布但有问题」。

## 怎么实现的

**第一步，任务从一个动词开始。** `StartOptimize( OptimizeTask_t tTask )` 的实现很短：先 `if ( GetNumOfLocks() > 0 ) return false;`，再 `StartRoutine()`，然后 `Threads::StartJob( [tTask = std::move( tTask ), this]() { auto pDesc = PublishSystemInfo( "OPTIMIZE" ); pDesc->m_dCrashIndex = FromSz( GetName() ); Optimize( std::move( tTask ) ); StopRoutine(); } );`，返回真。**注意 `PublishSystemInfo` 与 `m_dCrashIndex`：优化任务在崩溃现场里要能自己报出「我当时在优化哪张表」**，否则一次合并崩溃无法归因。

**第二步，run-count 是原子增减而不是布尔。** `Optimize` 里 `m_tOptimizeRuns.ModifyValue( []( int& i ){ ++i; } )` 之后才真正干活，干完 `ModifyValueAndNotifyAll( []( int& i ){ --i; } )`。**`OptimizesRunning()` 直接读这个计数，所以「已经在跑几个」是一等状态**，`iParallelMerges = Max( 1, ParallelChunkMergesLimit() )` 就是拿它比的。

**第三步，`CommonOptimize` 按动词分流。** 它先 `bool bProgressive = g_bProgressiveMerge;`，然后 switch：`eMerge` → `MergeTwoChunks( m_iFrom, m_iTo, &iChunks )`；`eDrop` → `DropDiskChunk`；`eCompress` → `CompressOneChunk`；`eDedup` → `DedupOneChunk`；`eSplit` → `SplitOneChunk( m_iFrom, m_sUvarFilter.cstr(), &iChunks )`；`eAutoOptimize` 把 `bProgressive` 置真并落入 `default`。最后 `return bProgressive ? ProgressiveOptimize( tTask.m_iCutoff ) : ClassicOptimize();`。**「手动单块指令」与「整体策略」在同一次分派里分开，是因为前者有明确目标而后者要看全局状态。**

**第四步，`MergeTwoChunks` 只负责拿指针与建守卫。** 它 `DiskChunkByID` 取两块，任一为空就告警并返回假；然后 `MergeGuardMulti_c tOptimizingGuard; tOptimizingGuard.Add( pA ); tOptimizingGuard.Add( pB );`；再把两块塞进一个 `CSphFixedVector<ConstDiskChunkRefPtr_t> dChunks( 2 )` 交给 `MergeNChunks`。**守卫对象的存在保证「不管从哪条路径退出，`m_bOptimizing` 都会被复位」。**

**第五步，`MergeNChunks` 的阶段划分。** 它先建 `RTMergeCb_c tMonitor( &m_bOptimizeStop, this )` 与 `CSphIndexProgress tProgress( &tMonitor )`，把构建期耗时记到 `tTimings.m_tmBuild`；用一个 `AtScopeExit` 记录发布期耗时到 `m_tmPublish`；再用另一个 `AtScopeExit` 保证退出时对所有源 chunk 调 `ResetPostponedUpdates()`。**两个 scope-exit 分别管「计时」与「清理」，都是异常安全的关键。** 构建失败或 `tMonitor.NeedStop()` 为真就直接返回假；`RenameOptimizedChunk( pMerged, szParentAction )` 失败也返回假（把新 chunk 从临时名改成正式名）。

**第六步，删除在发布前批量补施。** 串行段里先对每个源 chunk `SetKillHookFor( nullptr, pChunk->Cidx().m_iChunk )` 解除 kill 钩子，然后 `if ( tMonitor.HasKilled() ) iKilled = tMerged.KillMulti( tMonitor.GetKilled() );`。**顺序很关键：先解钩子、再补删除**，否则合并期新到的删除会既进监控列表又直接落到源 chunk 上，导致重复或遗漏。

**第七步，`ProgressiveOptimize` 的两轮排序是有讲究的。** 第一轮 `dSmallest.Sort( Lesser( []( const auto& a, const auto& b ){ return a.m_iSize < b.m_iSize; } ) )` 后 `Resize( iJobSize )` 取最小的 N 个；第二轮 `dSmallest.Sort( Lesser( []( const auto& a, const auto& b ){ return a.m_iId < b.m_iId; } ) )` 把选中的按 id 重排。注释解释了第二轮的动机：**「indexes go from oldest to newest so A must-go before B (A is always older than B); this is not required by bitmap killlists, but by some other stuff (like ALTER RECONFIGURE)」**——即顺序是给别的机制用的契约，不是合并本身需要的。

**第八步，`ProgressiveOptimize` 的收尾还会做一次轻量清理。** 主循环之后有一段：`for ( int i = 0; bWork && i < m_tRtChunks.GetDiskChunksCount(); ++i ) { auto pVictim = m_tRtChunks.DiskChunkByIdx( i ); const CSphIndex& tVictim = pVictim->Cidx(); SkipOrDrop( tVictim.m_iChunk, tVictim, false, &iAffected ); }`，日志写「Optimize: start compressing pass for the rest of N chunks」。**即「合并若干次之后，把剩下的全被删空的 chunk 顺手丢掉」**。最后 `m_iManualOptimizeCutoff.store( 0, std::memory_order_relaxed );` 复位手工 cutoff。

**第九步，整表级的改名/换装靠一个动作序列。** `src/index_rotator.h` 的 `StepAction_c` 只有两个动作：`Action()` 与 `Rollback()`；`ActionSequence_c` 是 `CSphSwapVector<StepActionPtr_c>` 加一个 `int m_iRun` 计数。`RunDefers` 顺序执行，任一失败就 `UnRunDefers()`；`UnRunDefers` 从 `m_iRun-1` 倒着调 `Rollback()`。**失败时它还做了一件额外的事：把回滚自身的错误拼到原错误后面（`SphSprintf( "%s; than %s", ... )` 并把 `m_tError.second` 或起来），这样调用方能同时看到「为什么失败」与「为什么回滚也没成功」。**

**第十步，具体动作由几个工厂造。** `RenameIdx( pIdx, sTo )` 造一个 `RenameIdx_c( ".new", pIdx )` 并设目标路径，`Action()` 是 `DoRename( m_szTo, m_sTargetPath )`、`Rollback()` 是 `DoRename( "cur", m_sOrigPath )`；`RenameIdxSuffix( pIdx, szToExt )` 造 `RenameServedIdx_c` 并先拿一个 `RWIdx_c` 写锁；`RenameFiles( tFiles, szFromExt, szToExt )` 走 `IndexFiles_c::TryRenameSuffix`，失败且 `IsFatal()` 时抛出「…rename failed: …; rollback also failed, TABLE UNUSABLE」并把致命位传出去。**「表不可用」是一个被显式建模的终态，而不是一个异常。**

## 关键取舍

**源码事实：** `src/sphinxrt.h` 的 `OptimizeTask_t::OptimizeVerb_e` 有七个取值，字段是 `m_eVerb`、`m_iCutoff=0`、`m_iFrom=-1`、`m_iTo=-1`、`m_bByOrder=false`、`m_sUvarFilter`；`RtActionResult_e` 三个取值并带注释「operation failed after publishing valid table state; report the error without dropping the table」。`src/sphinxrt.cpp` 的 `Optimize` 首句是 `if ( !CheckValidateOptimizeParams( tTask ) ) return;`，之后 `const int iParallelMerges = Max( 1, ParallelChunkMergesLimit() )`、`if ( OptimizesRunning() >= iParallelMerges )` 打日志退出，再 `if ( !MergeCanRun() ) return;`。`MergeCanRun` 是 `!m_tSaving.IsInterrupted() && !m_bOptimizeStop.load(std::memory_order_relaxed)`。`ClassicOptimize` 是 `while ( bWork && m_tRtChunks.GetDiskChunksCount() >= 2 ) bWork &= MergeCanRun() && MergeTwoChunks( ChunkIDByChunkIdx(0), ChunkIDByChunkIdx(1), &iAffected );`。`ProgressiveOptimize` 里第二轮排序的注释是「indexes go from oldest to newest so A must-go before B」。`CheckStartAutoOptimize` 里 `iCutoff = Max( iCutoff, 2 );` 只在不显式设置时生效。`src/index_rotator.cpp` 的 `UnRunDefers` 是 `for ( auto i=m_iRun-1; i>=0; --i )`，`RunDefers` 失败时把回滚错误拼成 `"%s; than %s"`。

**架构推论：** 「一个结构体七种动词」让 optimize 的调用方只需要填一个 `OptimizeTask_t`，**但每个动词对字段的合法性要求不同，而校验是运行期 switch 而不是类型系统**。填错动词（比如给 `eDrop` 填了 `m_iTo`）不会报错，只会静默忽略。

**架构推论：** 「先离线构建、再串行发布」把合并的重活放在无锁区，**只在最后换装时进串行段**。这是 Manticore 里少见的「长任务 + 短临界区」写法，也是 `MergeNChunks` 能并发跑多个的原因。

**架构推论：** 「`PublishMergedChunks` 逐个探询替换」让部分成功成为合法结果：合并了 3 块、只有 2 块被找到替换，剩下 1 块保留。**代价是它必须信任 `fnPusher` 的判断**，如果回调对某个 id 返回了错误的真假，chunk 集合就会错。

**架构推论：** 「两轮排序」把「选谁」与「按什么顺序做」拆开。**这个分离是对的**：选择依据是体量，执行顺序依据是年龄契约。把两者混在一次排序里，任何一方变化都会破坏另一方。

**架构推论：** 「`TABLE_USABLE` 这个返回值」承认了一类真实状态：操作已经发布了新状态但随后出错。**把它建模成独立返回值而不是抛异常，让调用方能继续服务而不是下拉整表**——这是一个成熟系统的标志。

**架构推论：** 「`RunDefers` 失败时拼错误」让「主操作失败 + 回滚也失败」这个最糟组合有了可读的诊断串，并把致命状（`m_tError.second`）标出来。**这是把「灾难路径」当作一等公民处理的做法。**

**而有一处主核明显更强：「合并/清理的进度与收益可查询」。** 主核 `engine/db/src/txn/vacuum.c` 与 `storage/heap_compact.c` 能按表报出「扫了多少页、回收多少字节」，`query/exec_explain.c` 让这些数字进入可读输出，`test_vacuum_compact.c` 对回收效果做断言；Manticore 的合并统计只进日志（`RtMergeTimings_t` 的 build/attrs/words/finalize/publish 五段耗时），**没有任何 SQL 视图能回答『这张表现在有几个 chunk、上次合并省了多少行、下次会自动合并吗』**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sphinxrt.h` | `OptimizeTask_t` | 七种动词 + 参数的统一任务描述 |
| `src/sphinxrt.h` | `StartOptimize` | 起一个后台优化任务 |
| `src/sphinxrt.h` | `ForceDiskChunk` | 强制把 RAM 段落盘 |
| `src/sphinxrt.h` | `ProcessDiskChunk` | 带锁访问指定 chunk |
| `src/sphinxrt.cpp` | `CheckValidateOptimizeParams` | 按动词校验 chunk 编号 |
| `src/sphinxrt.cpp` | `MergeTwoChunks` | 两块合并（含 optimizing 守卫） |
| `src/sphinxrt.cpp` | `MergeNChunks` | 多块合并：构建 + 发布两段 |
| `src/sphinxrt.cpp` | `MergeCanRun` | 中断与停止标志的联合判据 |
| `src/sphinxrt.cpp` | `PublishMergedChunks` | 以旧集合为准的逐个替换发布 |
| `src/sphinxrt.cpp` | `ProgressiveOptimize` | 取最小 N 块并合并的循环 |
| `src/sphinxrt.cpp` | `ClassicOptimize` | 永远合并最旧两块的循环 |
| `src/index_rotator.h` | `StepAction_c` | Action / Rollback 两步动作 |
| `src/index_rotator.h` | `ActionSequence_c` | 顺序执行 + 逆序回滚的序列 |
| `src/index_rotator.h` | `RunDefers` | 顺序执行，失败即回滚 |
| `src/index_rotator.h` | `UnRunDefers` | 逆序回滚已执行步骤 |
| `src/index_rotator.h` | `CheckIndexRotate_c` | 判断该从 `.new` 还是从现有文件装载 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：OPTIMIZE TABLE](https://manual.manticoresearch.com/Updating_documents/OPTIMIZE)
- [Manticore 官方文档：FLUSH RAMCHUNK](https://manual.manticoresearch.com/Updating_documents/FLUSH)
- [LSM-tree 与合并策略综述](https://www.cs.umb.edu/~poneil/lsmtree.pdf)

## 与主核 / AI 的关系

chunk 合并与主核（`engine/db/`）的空间回收是两个看起来相似、本质不同的问题。

**其一，回收单位。** Manticore 合并「整个 chunk 文件」，产出新文件再换装，单位是文件；主核的 `storage/heap_compact.c` 在页内整理元组、`storage/freelist.c` 回收空闲页，单位是页。**前者整文件重写，后者页内搬移。**

**其二，删除的表达。** Manticore 的删除在合并期通过 `RTMergeCb_c` 收集、再 `KillMulti` 批量施加到新 chunk；主核的删除靠 `txn/mvcc.c` 的 `xmax` 与 `txn/vacuum.c` 的可见性判定。**前者是「合并时补施」，后者是「读取时判定」**。

**其三，原子性。** Manticore 用 `ActionSequence_c` 的「正序执行 + 逆序回滚」模拟多步原子，`PublishMergedChunks` 用「逐个探询替换」允许部分成功；主核用 `wal/wal.c` 让一次目录变更成为可重放的日志记录。**前者的原子性上限是文件系统，后者由日志保证。**

**其四，策略选择。** Manticore 有 classic（合最旧两块）与 progressive（合最小 N 块）两种，靠 `g_bProgressiveMerge` 全局开关切换，自动触发靠 `AutoOptimizeCutoff` 阈值；主核的 `txn/vacuum.c` 按死元组比例触发，阈值可由参数调。**前者的策略是二选一，后者的回收是按页按需**。

**其五，失败后的状态。** Manticore 有 `RtActionResult_e::TABLE_USABLE` 明确表达「已发布但有问题」；主核的 `db_recover.c` 在启动时重建一致性，运行期失败走 `common/error.c` 的错误码。**前者把中间态显式建模，后者靠事后恢复**。

**而有一处主核明显更强：「回收的因果关系可追溯」。** 主核能回答「这次 VACUUM 回收了多少页、被谁挡住了（长事务 xmin）、下次预计回收多少」，因为 `txn/vacuum.c` 把统计与阻塞原因都算出来；Manticore 的合并只输出五段耗时与 chunk 数变化，**「为什么这次合并只回收了 3% 的行」没有任何数据支撑**——删除位图里没有密度统计。

**对 agent 工程的 5 条启示：**

1. **长任务离线构建、短临界区发布。** `MergeNChunks` 的分段是所有后台整理任务的范本：把重活放在无锁区，只在换装那一刻进串行段。
2. **发布用「逐个探询是否被替换」，天然支持部分成功。** 比「要么全换要么全不换」更贴近真实系统的容错需求。
3. **中间态要显式建模。** `TABLE_USABLE` 这个返回值让「操作出错但状态已发布」不再被当成纯失败；agent 的多步任务也该有「已提交但报错」的终态。
4. **选择依据与执行顺序分开排。** 两轮排序各自服务于不同契约，混在一起就必然有一方被牺牲。
5. **灾难路径的日志要拼完整。** `"%s; than %s"` 这种把主错误与回滚错误串起来的做法，是排查「为什么回滚也没成功」的唯一线索。
