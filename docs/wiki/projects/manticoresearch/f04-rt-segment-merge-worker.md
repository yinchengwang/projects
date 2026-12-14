---
project: manticoresearch
feature: rt-segment-merge-worker
title: RT 段合并的 worker 流程
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.cpp
    symbols: [MergeSeg_e, CheckWeCanMerge, CheckSegmentsPair, Find2Minimums]
  - path: src/sphinxrt.cpp
    symbols: [MergeSegmentsStep, StartMergeSegments, StopMergeSegmentsWorker, RunMergeSegmentsWorker, m_eSegMergeQueued, RtWriter_c]
  - path: src/sphinxrt.cpp
    symbols: [MergeTwoSegments, MergeKeywords, CopyAttributesFromAliveDocs, CopyWord]
  - path: src/sphinxrt.h
    symbols: [RtSegment_t, GetMergeFactor]
  - path: src/sphinxrt.cpp
    symbols: [GatherUpdates, FromChunksOrSegments, UpdateAttributesOffline, AdoptSegment]
---

# RT 段合并的 worker 流程

## 先讲个场景

一张实时表跑了一天，每笔 `INSERT ... COMMIT` 都生成一个不可变 RAM 段。段数从 1 涨到 5、10、20，查询时 `RtGuard_t` 要把每个段都扫一遍，打开的词表与文档串越来越多，延迟悄悄爬升。如果没有人管，段数会一直涨到内存上限。Manticore 的办法是后台开一个 worker 协程：它不随着写入阻塞调用方，而是被一个信号悄悄唤醒，挑两个最小的段合并成一段，再回到休眠；合并期间写入照常进行，新写入落进新段，不会被正在合并的段挡住。

这套机制的精妙在于「分步」与「可停」。`MergeSegmentsStep` 每次只做一步——要么决定刷盘、要么合并一对段、要么什么也不做回到闲置，做完就返回；`RunMergeSegmentsWorker` 是一个死循环，收到 `NEWSEG` 信号就推进一步，若还有活就再给自己发一个信号继续。关停时 `StopMergeSegmentsWorker` 往信号里写 `EXIT`，worker 在循环顶部看到就退出，不会留下半合并的段。合并产物通过 `RtWriter_c` 在一个写锁临界区里发布，慢工作全在发布前完成。

这一页要讲清四件事：worker 状态机怎么被驱动、每一步怎么决策（段数、内存水位、梯度）、合并本身怎么按词有序归并两个段，以及合并期间的新写入/新删除怎么被收集并补到结果上——最后这一条是「合并不阻塞写入」能成立的关键。

## 一句话职责

`RunMergeSegmentsWorker` 是由 `m_eSegMergeQueued` 信号驱动的后台协程，它反复调用 `MergeSegmentsStep` 做单步决策：`CheckWeCanMerge` 按段数/内存/梯度选出两个最小段，`MergeTwoSegments` 用 `MergeKeywords` 按词有序归并并只搬活行，结果经 `GatherUpdates` 补齐合并期间的增量后由 `RtWriter_c` 原子发布——全程写入不阻塞、关停不残留半段。

## 机制是什么

### 它解决什么

**第一，把合并成本从写入路径上挪走。** `CommitReplayable` 提交完只调一次 `StartMergeSegments(pNewSeg ? NEWSEG : KILLED)`，往信号里写个值就返回；实际的合并由串行 worker 协程异步推进。写入者不会因为「现在要合并两个 100MB 的段」而卡住——它只负责发信号。

**第二，用单步函数把长任务切成可让出的片段。** `MergeSegmentsStep` 每次调用只做一件事：`CheckWeCanMerge` 决策 → 若是刷盘则起一个协程做 `SaveDiskChunk` 并返回 false 进入闲置；若是合并则挑两个最小段、打上 `m_iLocked` 标记、调用 `MergeTwoSegments`、收集增量、用 `RtWriter_c` 发布，然后返回 true 让 worker 再推进一步。每一步结束都回到协程调度点，其他协程（写入、删除、查询）有机会推进。

<figure class="wiki-viz" data-viz="manticoresearch-rt-merge-worker-gantt" data-kind="timeline-gantt" data-title="MergeSegmentsStep 在串行 worker 上分步推进与写入并行的时间线"></figure>

**第三，让合并任务可启动、可停止、可收敛。** `MergeSeg_e` 只有四态：`NONE`（闲置）、`KILLED`（发生了删除）、`NEWSEG`（插入了新段）、`EXIT`（关停退出）。`StartMergeSegments` 用 `ModifyValue` 合并新信号（若当前是 `EXIT` 就不覆盖），`StopMergeSegmentsWorker` 用 `SetValueAndNotifyOne(EXIT)` 强制退出。worker 在循环顶部 `Wait(eVal != NONE)`，醒来 `ExchangeValue(NONE)` 取走信号——这套「电平 + 唤醒」的写法让连续多次 Start 不会丢失信号，也不会重复排队。

### 它不解决什么

- **不保证合并一定发生。** `CheckWeCanMerge` 有四个提前退出点：段数不足、软内存水位 <=0、段数不到阈值、梯度已满足。`NOMERGE` 是合法结果，worker 会直接回到闲置，不做无用功。
- **不阻塞写入等待合并完成。** 合并期间新写入照常提交成新段，代价是要在合并后用 `GatherUpdates` 收集增量补到结果上；若某段在合并中被删空，整个结果段会被丢弃。
- **不在合并期间保持旧段完全静止。** 两个源段被 `m_iLocked` 标记为「准备退役」，但它们仍可能收到属性更新；`MergeSegmentsStep` 在合并后用 `GatherUpdates::FromChunksOrSegments(dOld)` 把这些更新补到新段，这是正确性关键。
- **不合并磁盘 chunk。** 这一层只处理 RAM 段；磁盘 chunk 的合并走 `MergeNChunks` / optimize 策略（见 e01）。但 `CheckWeCanMerge` 的 `FLUSH` / `FLUSH_EM` 分支会起协程把 RAM 段刷成磁盘 chunk，是两条路径的交界。
- **不无限重试。** worker 只在 `MergeSegmentsStep` 返回 true 时给自己 `StartMergeSegments(NEWSEG, false)` 继续下一步；返回 false 就进入闲置等下一次写入信号。

### 上下游是谁

- **上游**：`CommitReplayable` 在每次提交后调 `StartMergeSegments(pNewSeg ? NEWSEG : KILLED)`；`RtIndex_c` 析构时调 `StopMergeSegmentsWorker` 并 `WaitAllRoutinesFinished`。
- **下游**：`MergeTwoSegments` 产出新段，`RtWriter_c` 以写锁发布；`SaveDiskChunk` 在 `FLUSH` 分支把段刷成磁盘 chunk。
- **协作方**：`GatherUpdates` 收集合并期间的属性更新，`ApplyKillList` 在删除路径上对段置死行位——三者共享 m_tWorkers.SerialChunkAccess 串行协程，因此合并步骤之间不存在真正的并行写冲突。

## 数据结构长什么样

### MergeSeg_e：四态信号

`sphinxrt.cpp` 里 `enum class MergeSeg_e : BYTE { NONE=0, KILLED=1, NEWSEG=2, EXIT=4 }`——注意这是按位设计的（1/2/4），`NEWSEG` 与 `KILLED` 可以并存，但 worker 取出后 `ExchangeValue(NONE)` 一次性清掉。`m_eSegMergeQueued` 是 `Coro::Waitable_T<MergeSeg_e>`，初值 `NEWSEG`：构造时就有一次「可能需要合并」的信号，所以表加载后 worker 会先跑一轮。

<figure class="wiki-viz" data-viz="manticoresearch-rt-merge-worker-states" data-kind="flow-chart" data-title="StartMergeSegments 与 StopMergeSegmentsWorker 的四态信号机"></figure>

### CheckMerge_e：五种决策

`CheckMerge_e` 有 `MERGE` / `NOMERGE` / `FLUSH` / `FLUSH_EM` 四值（外加调试用的 UNKNWN）。`FLUSH` 是常规刷盘，`FLUSH_EM` 是 emergency flush——当硬内存水位低于软水位（`iHardRamLeft < iSoftRamLeft`）时，说明内存已经顶到上限，合并让位于立即刷盘。`CheckSegmentsPair` 用 `ESTIMATE(_v)` 宏按活行比例估算两段的词/文档/命中/blob/行缓冲合并后大小，若估计值超过可用内存就返回 `NOMERGE`，若某个向量超过 `MAX_SEGMENT_VECTOR_LEN` 就返回 `FLUSH`——两个不同层面的容量判据。

### 合并因子与梯度

`RtSegment_t::GetMergeFactor()` 只有一行 `return m_uRows`：合并完全按物理行数挑最小段，`Find2Minimums` 在线性扫描里维护两个最小下标。`CheckWeCanMerge` 的梯度判据是 `pB->GetMergeFactor() > pA->GetMergeFactor() * 2 && iSegs < MAX_SEGMENTS`——如果最小段比次小段还不到一半，且段数没到上限，就不合并：这是在等待「更平衡的合并机会」，避免把两个悬殊的段硬捏在一起。`MAX_SEGMENTS = 32`、`MAX_PROGRESSION_SEGMENT = 8` 是另外两个门槛（见 f01）。

### 行号重映射与词表归并

`MergeTwoSegments` 先 `CopyAttributesFromAliveDocs(*pSeg, *pA, tCtx)` 和 `CopyAttributesFromAliveDocs(*pSeg, *pB, tCtx)`，把两段活行的属性搬到新段，两个返回值是 `dRowMapA` / `dRowMapB`——**老行号到新行号的映射表**。因为新段的 `tNextRowID` 从 0 开始递增，段 A 的第 5 行搬到新段可能变成第 3 行（前面有死行被跳过），段 B 的第 0 行可能变成第 8 行；倒排条目里存的都是行号，所以每个词、每条命中都要经这张表翻译后才能写进新段。这也是为什么 `MergeKeywords` 的签名要同时收下两张映射表。

随后 `MergeKeywords(*pSeg, *pA, *pB, dRowMapA, dRowMapB)` 做词表归并：两个 `RtWordReader_c` 各读一段的词，`CompareWords` 比较后取较小者，两词相等时 `CopyWord` 两次（各段一次），`CopyWord` 用行映射把老行号翻译成新行号、只写活行。`tOutDoc.ZipRestart()` 在每个词后重置文档串编码状态——因为 doclist 的 docid 是差分编码的，换一个词就得从头记基准。

### 内存估算宏的两个尺度

`CheckSegmentsPair` 里的 `ESTIMATE(_v)` 宏按活行比例外推合并后的向量长度：`pA->_v.GetLength() + pB->_v.GetLength()` 之和乘以 `iAlive / uRows`。之所以要乘这个比例，是因为两段里的死行不会搬进新段——直接相加会高估内存需求，导致本可合并的段被拒。宏展开到 `m_dWords` / `m_dDocs` / `m_dHits` / `m_dBlobs` / `m_dKeywordCheckpoints` / `m_dRows` 六类缓冲，累加进 `iEstimatedMergedSize`，同时用 `iMaxFutureVecLen` 记录最大的单个向量。前者与总可用内存比（`iEstimatedMergedSize > iRamLeft` 则不合并），后者与 `MAX_SEGMENT_VECTOR_LEN` 比（超过则刷盘）——一个防总内存爆掉，一个防单个向量过大导致后续操作退化。

<figure class="wiki-viz" data-viz="manticoresearch-rt-merge-worker-keywords" data-kind="graph-relate" data-title="MergeKeywords 把两个源段词表按序归并到目标段"></figure>

## 怎么实现的

### 第一步：提交只发信号，不等合并

`CommitReplayable` 在统计更新后调用 `StartMergeSegments(pNewSeg ? MergeSeg_e::NEWSEG : MergeSeg_e::KILLED)`。写入者到此返回，不等待任何合并动作。`StartMergeSegments` 在 `SerialChunkAccess` 协程里用 `m_eSegMergeQueued.ModifyValue` 合并信号：若旧值是 `EXIT` 就不覆盖（关停优先），否则写成新值；`bNotify` 为真时 `NotifyOne()` 唤醒 worker。

### 第二步：worker 的死循环

`RunMergeSegmentsWorker` 先 `StartRoutine()` 登记后台任务，然后在串行协程里 `while(true)`：`m_eSegMergeQueued.Wait(eVal != NONE)` 等到有信号；`auto eVal = m_eSegMergeQueued.ExchangeValue(NONE)` 取走并清空；若 `eVal == EXIT` 就 `return` 退出；否则 `PublishSystemInfo("RT MERGE")` 发布任务描述，调用 `MergeSegmentsStep(eVal)`，若返回 true 就 `StartMergeSegments(NEWSEG, false)` 继续下一步。`bNotify=false` 是关键——它避免在同一轮里重复唤醒自己，只是把信号留在变量上供下一轮 `Wait` 立即通过。

### 第三步：收集未锁段与内存水位

`MergeSegmentsStep` 先设 `iHardRamLeft = m_iRtMemLimit`、`iSoftRamLeft = m_iSoftRamLimit`，然后遍历 `m_tRtChunks.RamSegs()`：未锁（`!dSeg->m_iLocked`）的段加入 `dSegments` 并从软水位里扣 `GetUsedRam()`，所有段都从硬水位里扣。这里区分「软/硬」是为了让合并决策有两个尺度：软水位用于决定是否合并，硬水位用于触发紧急刷盘。两个水位都通过 `TRACE_COUNTER` 上报 perfetto，可观测合并为何没做。

### 第四步：CheckWeCanMerge 的四道退出

`CheckWeCanMerge(tSmallest, dSegments, iHardRamLeft, iSoftRamLeft, bNewAdded)` 依次判断：① 不是新段且段数 < `MAX_SEGMENTS` → `NOMERGE`；② 硬水位低于软水位就取硬水位并标记 `FLUSH_EM`；③ 软水位 <= 0 → 刷盘；④ 段数 < `MAX_SEGMENTS - MAX_PROGRESSION_SEGMENT`（即 < 24）→ `NOMERGE`。过了这四道，`Find2Minimums` 找两个最小段，检查梯度（次小段不到最小段两倍且段数未满则 `NOMERGE`），最后 `CheckSegmentsPair` 按内存估算法判断是否 `MERGE` 还是 `FLUSH`。

### 第五步：FLUSH 分支起协程刷盘

若决策是 `FLUSH` / `FLUSH_EM`，worker 先 `m_tNSavesNow.Wait(iVal < SIMULTANEOUS_SAVE_LIMIT)` 等刷盘并发数降下来；若等待期间 `m_iSavedGeneration` 变了（别的刷盘刚完成），就 `return true` 让下一轮重新决策——这是「条件可能已变，重算」的写法。否则 `StartRoutine()`、`Coro::Go([...]{ SaveDiskChunk(false, eMergeAction == FLUSH_EM); StopRoutine(); }, SerialChunkAccess())`，把刷盘丢到独立协程，本步 `return false` 进入闲置。RAM 段与磁盘 chunk 的边界在这条分支上被跨过。

### 第六步：标记退役并合并两个段

若决策是 `MERGE`，取 `dSegments[tSmallest.first]` 与 `dSegments[tSmallest.second]` 为 pA、pB，`iMergeOp = m_tWorkers.GetNextOpTicket()` 拿到一个操作票号，把两段的 `m_iLocked` 都设成这个票号——它们被标记为「正在退役」，其他操作看到锁就不会碰它们。`pMerged = MergeTwoSegments(pA, pB)` 执行实际合并：先检查两段一致性，建 `RtAttrMergeContext_t` 与列存 builder，新段 `m_dRows` 按两段活行数较大者预留，`CopyAttributesFromAliveDocs` 搬活行属性、`m_tDeadRowMap.Reset` 建干净位图、`BuildDocID2RowIDMap` 重建 docid 索引、`MergeKeywords` 归并词表、`FixupSegmentCheckpoints` 与 `BuildSegmentInfixes` 重建采样点与中缀。

### 第七步：MergeKeywords 的按词有序归并

`MergeKeywords` 用两个 `RtWordReader_c` 并行读两段词表，`CompareWords(pWords1, pWords2, bWordDict)` 比较后取字典序较小者写入 `tWord`，`m_uDocs`/`m_uHits` 清零、`m_uDoc` 指向输出文档串当前位置。两词相等时条件 `iCmp<=0` 与 `iCmp>=0` 都成立，`CopyWord` 分别从段 1 和段 2 拷贝，命中被合并到同一个词下；只有不等时 `CopyWord` 只调一次。每次 `CopyWord` 用 `dRowMap1` / `dRowMap2` 把源段行号翻译成新段行号，且只复制活行。若 `tWord.m_uDocs` 非零才 `tOut << tWord` 写进新词典——完全死掉的词不会出现在结果里。源码注释特别警告 `tWord` 指向 reader 的静态缓冲，**必须在移动 reader 前存好词**，否则读到被覆盖的内容。

### 第八步：收集合并期间的增量更新

合并不是原子的：pA、pB 在 `m_iLocked` 后仍可能收到属性更新。`MergeSegmentsStep` 在合并完成后检查 `if (pMerged && pMerged->m_tAliveRows > 0)`：把 pA、pB 放进 `dOld`，`auto dUpdates = GatherUpdates::FromChunksOrSegments(dOld)` 从两段上收集被推迟的属性更新，再 `pMerged->UpdateAttributesOffline(dUpdates)` 一次性补到结果段上。`GatherUpdates` 用 `CSphOrderedHash` 与 `CanBePeeked` 判断更新的依赖顺序，保证应用次序与原写入一致。合并期间的新删除则靠另一条路径生效：若 pMerged 的活行数在合并后归零，说明它被删空，`pMerged = nullptr` 整个丢弃。

### 第九步：收集被删空的段

合并后 worker 再遍历 `dSegments`，把所有 `m_tAliveRows == 0` 的段也打上 `iMergeOp` 票号（若还没票号就新取一个）——这些段可能在合并期间被删空，需要一并从段清单里移除。`dSegments.Reset()` 释放临时列表。若既没有合并产物、也没有任何要移除的段（`!pMerged && !iMergeOp`），`return false` 进入闲置——「没做」与「做失败」在这里被明确区分，前者是正常决策结果。

### 第十步：RtWriter_c 一次性发布新清单

最后构造 `auto tNewSet = RtWriter(); tNewSet.InitRamSegs(RtWriter_c::empty);`，遍历当前 RAM 段清单，把 `m_iLocked != iMergeOp` 的段逐条 `Add` 进新清单，若有合并产物则 `Add(AdoptSegment(pMerged))`。writer 析构时在上锁临界区把 `m_pSegments` 换成新清单——搜索拿到的永远是合并前或合并后的一致快照，不会看到「两个源段还在、新段也在」的中间态。旧段由引用计数保活，等最后一个读者释放才析构。

### 第十一步：关停时不留半合并段

`RtIndex_c::~RtIndex_c` 在协程内先 `ScopedScheduler_c tSerialFiber{SerialChunkAccess()}`，`m_dSavingTimer.UnEngage()`、`m_tSaving.SetShutdownFlag()`，然后 `StopMergeSegmentsWorker()` 把信号写成 `EXIT` 并唤醒。worker 在循环顶部看到 `EXIT` 就 return，不会开始新的合并；已经开始的合并步骤会做完当前一步并发布，然后下一轮循环看到 `EXIT` 退出。析构再 `m_tNSavesNow.Wait(iVal == 0)` 等刷盘归零、`WaitAllRoutinesFinished()` 等所有后台协程结束，最后 `SaveRamChunk()` 把剩余 RAM 段落盘。这套顺序保证关停后不存在「合并到一半的段清单」。

### 第十二步：为什么串行协程是关键前提

`MergeSegmentsStep` 签名带 `REQUIRES(m_tWorkers.SerialChunkAccess())`，`MergeTwoSegments`、`ApplyKillList`、`CommitReplayable` 的串行区也都跑在同一个调度器上。这意味着合并期间不会有另一个写入者同时改段的死行位图或段清单——所有变更都排成一条协程队列。正因如此，worker 才能把 `m_iLocked` 当作「这俩段我要用了」的独占标记，而不用担心锁本身有竞争；`GatherUpdates` 只需处理「锁定前已提交、合并中未搬入」的更新，不必处理真正的并发写。

### 第十三步：梯度与 24 段阈值的工程含义

`MAX_SEGMENTS - MAX_PROGRESSION_SEGMENT = 24` 不是拍脑袋：它让段数在 24 以内优先靠「新段与最小段合并」消化，只在段数逼近 32 时才考虑刷盘。梯度判据 `pB > 2*pA` 让「一个刚提交的小段」不会被立刻和另一个大段合并——等它长大一些再合，合并次数更少。两个门槛一起把合并成本摊到写入生命周期里，而不是让每次提交都触发一次重写。

### 第十四步：与磁盘 chunk 合并的分工

RAM 段合并解决「查询打开太多内存段」，磁盘 chunk 合并（e01 的 `MergeNChunks` / optimize）解决「磁盘上 chunk 太多」。两者共用 `CheckWeCanMerge` 的容量思想，但发布路径不同：RAM 段合并走 `RtWriter_c` 换段清单，chunk 合并走 `PublishMergedChunks` 逐个探询替换。`FLUSH` 分支正是两层之间的桥——当内存吃紧或段太大，worker 就把段刷成 chunk，交给 optimize 去管。

## 一次操作里数据怎么变

走一次「连续提交 25 个段 → worker 逐步合并 → 关停」，看段清单怎么变：

1. **初始**：`m_eSegMergeQueued` 初值 `NEWSEG`，worker 启动后跑一轮 `MergeSegmentsStep`，段数 0，`NOMERGE`，回闲置。
2. **提交 1–23 段**：每次 `CommitReplayable` 发 `NEWSEG` 信号，worker 醒来发现段数 < 24，`CheckWeCanMerge` 第四道退出返回 `NOMERGE`，不做合并。段清单稳定增长。
3. **提交第 24 段**：段数到 24，`CheckWeCanMerge` 过了阈值这道，`Find2Minimums` 找两个最小段。若它们行数悬殊（次小 > 2×最小）且段数 < 32，梯度判据仍返回 `NOMERGE`——等更平衡的时机。
4. **提交第 25 段**：又来一个段，梯度不再悬殊，`CheckSegmentsPair` 估算合并后大小在内存预算内，返回 `MERGE`。worker 给两个最小段打 `m_iLocked = iMergeOp`，`MergeTwoSegments` 搬活行、归并词表、建中缀。
5. **增量收集**：合并期间又提交了第 26 段，并对被锁段更新了某行属性。`GatherUpdates::FromChunksOrSegments` 收集到这条更新，`UpdateAttributesOffline` 补到合并段上；第 26 段没被锁，原样留在清单里。
6. **发布**：`RtWriter()` 构造新清单——跳过两个被锁的源段（以及任何被删空的段），加上合并段和第 26 段。writer 析构换指针，段数从 26 变成 25。搜索在此期间拿到的快照始终是旧清单或新清单之一。
7. **继续推进**：`MergeSegmentsStep` 返回 true，worker 给自己发 `NEWSEG`（bNotify=false），下一轮再挑两个最小段合并，直到 `NOMERGE` 回闲置。
8. **关停**：析构调 `StopMergeSegmentsWorker` 写 `EXIT`。worker 若正在合并，先完成当前一步并发布，下一轮循环看到 `EXIT` 退出；析构等所有后台协程结束、刷盘归零后 `SaveRamChunk` 落盘。不存在半合并段。

这里有个「票号」贯穿合并始终，值得单独看一眼。`GetNextOpTicket()` 返回的 `iMergeOp` 既用来标记两个退役源段（`pA->m_iLocked = pB->m_iLocked = iMergeOp`），也用来在发布时筛掉它们（`if (pSeg->m_iLocked != iMergeOp) Add(pSeg)`）。如果合并期间又有别的段被删空，它们会在第九步被补上同一个票号，于是一并在发布时被移除。票号把「哪些段属于这次合并事务」编码成一个整数，不需要额外的集合来记录——`RtWriter_c` 只做一次线性扫描就得到新清单。

另一个容易忽略的点是「合并期间被删空」与「合并后变空」是不同的机制。前者是源段在合并进行中收到 kill-list，活行数归零，靠第九步的 `m_tAliveRows == 0` 扫描被踢出清单；后者是合并产物本身被删空（比如两段的活行在合并期间全被删），`pMerged->m_tAliveRows == 0` 时 `pMerged = nullptr`，连 `AdoptSegment` 都不调用。两条路径都在第十步的清单构建里汇合：新清单里既没有源段、也没有空的新段，合并等于「什么都没留下」，但段数依然减少——这才是删除真正见效的时刻。

再看一个内存吃紧的变体。假设段数只有 10（远低于 24），但 `iHardRamLeft < iSoftRamLeft` 且 `iSoftRamLeft <= 0`：`CheckWeCanMerge` 在第三道退出直接返回 `FLUSH_EM`。worker 不等刷盘并发降下来就 `Wait(iVal < SIMULTANEOUS_SAVE_LIMIT)`，起协程 `SaveDiskChunk(false, true)` 做紧急刷盘，本步回闲置。**合并让位于刷盘**——因为此时瓶颈是内存而不是段数，把段移到磁盘上比合并更能缓解压力。这解释了为什么 `FLUSH_EM` 和 `MERGE` 是两个不同的决策值。

## 关键取舍

**异步发信号 vs 同步合并。** worker 模型让提交路径只做一次 `NotifyOne`，代价是合并结果有延迟——刚提交的段可能要等几轮才被合并。同步合并虽然立刻见效，但会让写入者承担整个重写成本。Manticore 选了前者，因为实时表写多、单段小，延迟合并完全可接受。

**单步函数 vs 一次性大合并。** `MergeSegmentsStep` 每次只做一步就返回，让协程调度器有机会跑其他任务；代价是状态要跨多次调用维护（票号、锁标记、清单）。`MergeSegmentsStep` 返回 true/false 的小协议把「还要继续」与「回闲置」表达得极简。

**GRADIENT 等待 vs 立即合并。** `pB > 2*pA` 时宁可不合并，等段长大后再合。这让合并次数更少、每次合并收益更高，代价是短期内段数偏多、查询要扫更多段。24 段阈值与 32 上限把这个等待的代价钉在有界范围内。

**锁标记 + 增量收集 vs 全局写锁。** 合并期间不阻塞写入，靠 `m_iLocked` 标记源段、用 `GatherUpdates` 补增量；代价是合并逻辑要处理「合并期间被删空」「被更新」等边界。若改用全局写锁，合并代码会简单很多，但写入延迟会随合并耗时飙升——实时表不能接受。

## 边界与常见误解

- **以为提交时会同步合并**：不会。`CommitReplayable` 只 `StartMergeSegments` 发信号，实际合并由后台 worker 异步做。
- **以为段数一多就立刻合并**：不是。`CheckWeCanMerge` 有四道退出（段数、软水位、24 阈值、梯度），`NOMERGE` 是常见结果。
- **以为合并会阻塞写入**：不会。源段被 `m_iLocked` 标记但不冻结，新写入落进新段，合并后的增量用 `GatherUpdates` 补齐。
- **以为 worker 收到 EXIT 会丢弃正在合并的段**：不会。当前合并步骤会做完并发布，worker 在下一轮循环顶部才看到 EXIT 退出；析构还会等所有协程结束。
- **以为 MergeKeywords 会把两段所有词都写进新段**：不会。`CopyWord` 只搬活行，完全死掉的词 `m_uDocs == 0` 不写进新词典。
- **以为 `NEWSEG` 与 `KILLED` 是两个独立队列**：不是。它们共用 `m_eSegMergeQueued` 一个 `Waitable_T`，`ExchangeValue(NONE)` 一次性取走，连续信号不会丢失也不会重复排队。
- **以为合并在磁盘 chunk 上做**：这一层只合并 RAM 段；`FLUSH` 分支把 RAM 段刷成 chunk 后，交给 `MergeNChunks` / optimize 管（见 e01）。
- **以为 `m_iLocked` 是并发锁**：它是操作票号（取 `GetNextOpTicket`），标记「这几段属于这次合并」；真正的互斥来自所有变更都跑在同一个 `SerialChunkAccess` 串行协程上。
- **以为合并途中关停会留下半合并段**：不会。`EXIT` 是信号的一个合法值，worker 只会在循环顶部读它；当前合并步骤做完并发布后才退出，析构还会 `WaitAllRoutinesFinished` 等所有协程收尾。
- **以为两段词表有重复词就会生成两条**：不会。`CompareWords` 相等时两个 `CopyWord` 都写进同一个 `tWord`，命中被合到同一词下；完全死掉的词（`m_uDocs==0`）根本不写进新词典。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/sphinxrt.cpp` | `MergeSeg_e` | 四态信号 `NONE/KILLED/NEWSEG/EXIT` |
| `src/sphinxrt.cpp` | `CheckWeCanMerge` / `CheckSegmentsPair` / `Find2Minimums` | 四道退出、内存估算、两最小段挑选 |
| `src/sphinxrt.cpp` | `MergeSegmentsStep` | 单步决策：刷盘/合并/回闲置，打票号、发布 |
| `src/sphinxrt.cpp` | `StartMergeSegments` / `StopMergeSegmentsWorker` | 信号合并与 EXIT 关停 |
| `src/sphinxrt.cpp` | `RunMergeSegmentsWorker` | 后台协程死循环与自我续步 |
| `src/sphinxrt.cpp` | `MergeTwoSegments` / `MergeKeywords` | 搬活行属性、按词有序归并词表 |
| `src/sphinxrt.cpp` | `CopyAttributesFromAliveDocs` / `CopyWord` | 行号重映射与活行搬运 |
| `src/sphinxrt.cpp` | `GatherUpdates` / `UpdateAttributesOffline` | 合并期间增量属性更新补齐 |
| `src/sphinxrt.h` | `RtSegment_t` / `GetMergeFactor` | 合并因子就是物理行数 `m_uRows` |
| `src/sphinxrt.h` | `RtWriter_c` / `AdoptSegment` | 新段清单的原子发布 |

## 参考

- [Manticore Search 官方仓库](https://github.com/manticoresoftware/manticoresearch)：`src/sphinxrt.cpp` / `src/sphinxrt.h` 的 RT 合并实现，本页所有符号的出处。
- [Manticore 官方文档：实时表后台合并与 optimize](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Real-time_table#Optimizing)：segment 数量阈值与手动/自动合并的关系。
- [Manticore 官方文档：RT 表的内存与刷盘设置](https://manual.manticoresearch.com/Server_settings/Searchd#rt_mem_limit)：硬/软内存水位如何影响刷盘与合并决策。
- [Sphinx RT 索引设计说明](https://www.sphinxsearch.com/docs/current.html#rt-indexes)：RAM 段合并与磁盘 chunk 分层的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 的 vacuum 是同步/半后台的页级回收：事务删除留下死元组，vacuum 按页扫描、原地整理，全程受 MVCC 快照保护。Manticore RT 合并是「离线构建新段 + 短临界区发布」：两个不可变段被读进内存、归并出一个新段、writer 换指针，旧段由引用计数自然退场。前者在同一份存储上原地腾挪，后者在副本上重建再切换。

对 agent 工程的启示有三条。其一，**长任务做成单步函数 + 信号驱动**：`MergeSegmentsStep` 每次只做一步并明确返回「继续/闲置」，worker 用 `Waitable_T` 驱动，比一个大循环更容易让出、更容易测试、也更容易安全关停。其二，**关停协议要内置在状态机里**：`EXIT` 是信号的一个合法值而非外部标志位，worker 在循环顶部检查，保证「当前步做完再退」，agent 设计可取消后台任务时该把取消当作状态机的输入，而不是从外面 killing。其三，**不阻塞写入就要为增量付代价**：`m_iLocked` 只标记源段、`GatherUpdates` 补合并期间更新、活行数归零则丢弃结果——这套「乐观合并 + 事后对齐」的复杂度，正是「写入不被长时间锁住」的对价；agent 若把长任务做成同步阻塞，省掉的是这部分复杂度，付出的是延迟。
