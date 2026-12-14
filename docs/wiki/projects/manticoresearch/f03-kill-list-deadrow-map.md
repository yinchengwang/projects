---
project: manticoresearch
feature: kill-list-deadrow-map
title: kill-list 与死行映射的删除闭环
page_type: feature
schema_version: 2
refs:
  - path: src/killlist.h
    symbols: [DeadRowMap_c, DeadRowMap_Disk_c, DeadRowMap_Ram_c, DocidListReader_c, Intersect]
  - path: src/killlist.cpp
    symbols: [Set, CheckForDead, GetNumDeads, MaskAlive, CountDeads]
  - path: src/sphinx.h
    symbols: [KillMulti, CheckThenKillMulti, BlockerFn]
  - path: src/sphinx.cpp
    symbols: [KillMulti, CheckThenKillMulti, KillByLookup, ProcessIntersected]
  - path: src/sphinxrt.cpp
    symbols: [ApplyKillList, Kill, KillMulti, RtSegment_t]
  - path: src/searchd.cpp
    symbols: [ApplyKillListsTo, ReloadConfigAndRotateIndexes]
---

# kill-list 与死行映射的删除闭环

## 先讲个场景

一张索引已经建好，几十万个文档躺在只读的 `.spd` / `.spp` 文件里。运营下发一条 `DELETE`，要抹掉其中一千条。直觉会以为引擎打开了倒排文件、找到那一千条的位置、把字节擦掉——但 Manticore 完全不是这么做的。它只是把这一千个文档号对应的**行号**在一份叫「死行映射」（dead-row map）的位图里置成 1，全程没有碰倒排文件的一个字节。查询时，命中遍历器在每一步都问一句「这个行死了吗」，死了就跳过去，于是用户看不到已删文档。

删除本身因此极快：一千次置位，每次是几条 CPU 指令。但代价是**磁盘空间没有回收**——那一千条文档的字节还原样躺在文件里，只是被位图盖住了。空间真正还回来，要等下一次合并：合并器一边搬活文档，一边把 kill-list 当成排除过滤器，死文档干脆不被写进新文件。于是「删除 → 遮蔽 → 回收」形成一个闭环：删除当天只改位图，合并时物理清除。

这页要讲的就是这个闭环的三层实现：位图本身怎么按行号定位与计数（数据结构层），一次批量删除怎么把文档号翻译成行号并批量置位（写入层），以及 kill-list 在提交与合并两条路径上怎么分别被消费（应用层）。RT 表和磁盘表共用这套抽象，但一个用内存位图、一个用 mmap 文件，合并语义也不完全相同——这些差异会在「怎么实现的」里逐条拆开。

## 一句话职责

`DeadRowMap_c` 用一张按行号索引的位图记录「哪些行已被删除」，让删除变成 O(1) 的置位、查询变成按位跳读；`DocidListReader_c` 把待删文档号喂给求交流程，`KillMulti` 把文档号翻译成行号批量置位，而 `ApplyKillList` 在提交与合并两处消费这份标记——提交时遮蔽新写入之外的老数据，合并时把死行彻底排除在新文件之外。

## 机制是什么

### 它解决什么

**第一，把删除从「改数据」变成「改元数据」。** 倒排索引的文档列表是紧凑编码的变长字节流，原地删除一条意味着后面所有条目的偏移都要重算——代价巨大且会破坏只读性。`DeadRowMap_c` 换了个思路：不动数据，只在一个与行号一一对应的位图上立标记。基类 `IsSet` 的核心是一行表达式：`pData[tRowID >> 5] & (1UL << (tRowID & 31))`，即用行号的高位选 32 位字、低位选字内位。查询侧看到置位就跳过，用户视角等于删除完成。

<figure class="wiki-viz" data-viz="manticoresearch-kill-list-deadmap-bits" data-kind="struct-layout" data-title="DeadRowMap_c 位图与 DocidListReader_c 文档号游标的布局"></figure>

**第二，让「删除集合」成为可复用的值，而不是一次性的副作用。** `DocidListReader_c` 只是包了一对游标（`m_pIterator` / `m_pMaxIterator`）扫过一段有序的 `DocID_t` 数组，提供 `ReadDocID`。这份文档号列表会被反复消费：提交时用它给 RAM 段与磁盘 chunk 置位，合并时用它构造排除过滤器，rotate 时还能通过 `LoadKillList` 从源表读出来再写到目标表。删除意图一旦记下来，下游有四种消费方式，不需要重新下发。

**第三，让内存表与磁盘表共用一套删除语义。** `DeadRowMap_c` 有两个子类：`DeadRowMap_Ram_c` 用 `CSphFixedVector<DWORD>` 存位图（RAM 段内），`DeadRowMap_Disk_c` 用 `CSphMappedBuffer<DWORD>` 映射 `.spm` 文件（磁盘 chunk）。基类把置位、判位、计数的逻辑统一起来，两个子类只负责存储。RT 表的 `ApplyKillList` 因此可以对磁盘 chunk 和 RAM 段调用同一个 `KillMulti`，上层完全不必区分数据在哪一层。

### 它不解决什么

- **不回收磁盘空间。** 置位只遮蔽，不删字节。`GetNumDeads()` 给出死行数，`m_uRows - GetNumDeads()` 才是逻辑文档数；物理字节要等合并重写才消失。
- **不让删除跨段立刻一致。** 一次删除要遍历所有 RAM 段与所有磁盘 chunk 分别置位；`ApplyKillList` 是一个循环，中途某个段置位成功、另一个段失败时会返回部分计数，靠 binlog 重放兜底而非事务原子性。
- **不对 kill-list 做自动排序或去重。** `DocidListReader_c` 假设输入已是有序的 `DocID_t` 数组，`Intersect` 靠两边有序做归并；RT 提交路径里另做 `UniqAsUnsigned` 去重，那是调用方的责任，不是读取器的。
- **不保证每次置位都真的改动位图。** `DeadRowMap_c::Set` 用原子或运算返回 `bSet = !(uPrev & uMask)`：重复删除同一行返回 false、不增计数。这既是幂等保障，也是「已删就跳过」快路径的基础。
- **不在查询热路径重算死行数。** `GetNumDeads()` 有惰性缓存 `m_iNumDeads`（`-1` 表示未初始化），第一次调用才 `CountDeads()` 逐位 popcount；此后直接用缓存，避免每条查询扫全位图。

### 上下游是谁

- **上游**：删除入口（SQL `DELETE` 或 binlog 重放）把待删文档号攒成 `VecTraits_T<DocID_t>`，经 `RtAccum_t::m_dAccumKlist` 或磁盘表的 kill-list 文件进入删除流程。
- **下游**：查询侧命中迭代器 `RowIterator_T` / `RowIteratorAlive_c` 在遍历时查 `IsSet` 跳过死行；`CountDocs` 用死行数修正返回文档总数；合并侧 `KillByLookup` / `ProcessIntersected` 用文档号与行号的交集驱动物理排除。
- **邻居**：rotate 路径的 `ApplyKillListsTo` / `ApplyKilllistsMyAndToMe` 在新索引发布前后重新挂接 kill-list 目标关系；`DoMerge` 把源表的 kill-list 转成 `tPurge` 排除过滤器（见 f02）。

## 数据结构长什么样

### DeadRowMap_c：位图的公共骨架

基类持有三个字段：`bool m_bHaveDead`（是否曾有过删除，快判据）、`mutable int64_t m_iNumDeads = -1`（惰性计数，负数表示未算过）、`DWORD m_uRows`（行数）。`IsSet(tRowID, pData)` 在 `m_bHaveDead` 为 false 时直接返回 false——**绝大多数没有删除的索引走的就是这一个分支**，连位图内存都不用读。若真有删除，则断言 `tRowID < m_uRows` 后做位运算取位。

`Set(tRowID, pData)` 是写入核心。它先排除 `INVALID_ROWID`，定位 `DWORD *pDword = pData + (tRowID >> 5)` 与掩码 `1UL << (tRowID & 31)`，然后用平台原语原子或：`__sync_fetch_and_or`（有 `HAVE_SYNC_FETCH`）、`_InterlockedOr`（Windows）、否则用 `ScopedMutex_t` 包住手动或运算。返回的 `bSet = !(uPrev & uMask)` 告诉调用方「这是不是第一次删」，只有第一次才 `m_bHaveDead = true` 并递增已缓存的计数。

### 两个存储子类

`DeadRowMap_Ram_c` 用 `CSphFixedVector<DWORD> m_dData` 存位图，构造时 `Reset(uRows)` 按 `(uRows + 31) / 32` 分配字；它额外提供 `GetNumAlive()`（`m_uRows - GetNumDeads()`）、`Load` / `Save`（刷盘时把位图写进 chunk）。`DeadRowMap_Disk_c` 用 `CSphMappedBuffer<DWORD> m_tData` 映射 `.spm` 文件，`Prealloc(uRows, filename, error)` 预分配、`Flush` 落盘、`Preread` 预热、`Dealloc` 卸载映射。两者都 override `CountDeads()`——RAM 版逐字 popcount，磁盘版走映射内存。

`MaskAlive(tBase, pBits, iWords)` 是磁盘版特有的一次批量运算：它用 `bitmap::AndNot(pBits, pBits, m_tData.GetReadPtr() + (tBase >> 5), iLiveWords)` 把一段候选位图与死行位图求差，得到活行集合——合并挑选活文档时走的就是这条路，比逐行 `IsSet` 快得多。

### 两种存储的取舍与刷盘衔接

RAM 版位图随段生于内存、死于引用计数归零：构造 `RtSegment_t` 时 `m_tDeadRowMap(uDocs)` 按行数分配，段被刷盘重写时由 `Save` 写进 chunk 的 `.spm` 区，加载时 `Load(uRows, rdChunk, m_sLastError)` 读回。磁盘版位图则是 mmap 到文件的一块 `CSphMappedBuffer<DWORD>`，`Prealloc` 时按 `m_uRows` 分配文件、置位发生在映射内存上、`Flush(bWaitComplete, error)` 决定何时落盘、`Dealloc` 卸载映射。

两份实现的置位逻辑都收敛到基类 `Set`，所以「删除一条文档」在 RAM 段和磁盘 chunk 上是同一条原子或指令；差异只在字节住在哪里、什么时候持久化。`m_bHaveDead` 让两者共享同一个快判据：整个索引没有任何删除时，查询路径不会去碰任何一份位图。

### 位图为什么按行号而不是文档号

倒排索引里，文档号与物理位置之间没有固定关系——docid 可能是稀疏的、乱序的、UUID 映射来的；而行号是文档在表内的紧凑下标，天然适合位图。`m_tDocidLookup` / `m_tDocIDtoRowID` 承担「文档号 → 行号」的翻译：磁盘表是有序查找结构，支持 `Intersect` 归并；RT 段是开放寻址哈希，支持 O(1) 查。删除时先翻译再置位，查询时命中遍历器手里本来就拿的是行号，直接 `IsSet` 即可——**把翻译成本付在低频的删除侧，高频的查询侧只剩一次位测试**。这也是为什么 kill-list 里存的是文档号（对外稳定）而位图里存的是行号（对内紧凑）：两者各取所需。

### DocidListReader_c 与 Intersect

`DocidListReader_c` 的 `ReadDocID(DocID_t &)` 在游标未越界时取出一个文档号并前进，越界返回 false；`Read(DocID_t&, RowID_t&)` 是静态空实现（返回 false），`HintDocID` 是空操作——这两个方法是为模板 `Intersect` 统一接口用的，不同的 reader 提供不同能力。模板函数 `Intersect(reader1, reader2, functor)` 做有序归并：`<` 时给 reader1 提示推进，`>` 时给 reader2 提示推进，`==` 时把行号与文档号交给回调。合并与删除都靠这套「有序求交」避免嵌套扫描。

<figure class="wiki-viz" data-viz="manticoresearch-kill-list-killmulti-steps" data-kind="step-machine" data-title="KillMulti 把一批文档号翻译成行号并批量置位的五个步骤"></figure>

## 怎么实现的

### 第一步：删除意图先攒进累加器

RT 表的 `DeleteDocument` 极轻：它只把文档号序列追加到 `RtAccum_t::m_dAccumKlist`，返回 true，连段都不碰。磁盘表的删除则落到 kill-list 文件或直接构造 `VecTraits_T<DocID_t>`。两种形态最终都汇成同一个东西——一段待删文档号数组。这一步没有任何位图操作，因此一批一万条删除只需要一次后续提交，而不是一万次散乱写。

### 第二步：文档号必须先翻译成行号

位图按**行号**索引，而删除请求带的是**文档号**。两者的映射存在索引里：磁盘表用 `m_tDocidLookup`（docid → rowid 的有序查找结构），RT 段用 `OpenHashTable_T<DocID_t, RowID_t> m_tDocIDtoRowID`。`CSphIndex_VLN::KillMulti` 构造 `LookupReaderIterator_c tTargetReader(m_tDocidLookup.GetReadPtr(), m_uVersion)` 读目标表的 docid/rowid 对，再用 `DocidListReader_c tKillerReader(dKlist)` 读待删 docid，然后进入求交。找不到对应行的 docid 直接被忽略——删除一个不存在的文档是安全的空操作。

### 第三步：磁盘表的 KillMulti 两条分支

`KillMulti` 先看 `HasKillHook()`：没有 hook 时走 `KillByLookup(tTargetReader, tKillerReader, m_tDeadRowMap)`，这是纯位图置位的最快路径；有 hook（如 percolate 表需要在删除时同步反查）时走 `ProcessIntersected`，在交集回调里先 `m_tDeadRowMap.Set(tRow)`，成功才 `KillHook(tDocID)`。两条路径都会在 `iTotalKilled > 0` 时置 `ATTRS_ROWMAP_UPDATED` 状态位，通知下游行映射已变化。

### 第四步：CheckThenKillMulti 的阻塞式置位

磁盘表还有个 `CheckThenKillMulti`：它在回调里先问 `m_tDeadRowMap.IsSet(tRow)`——已删就返回 false 跳过；否则先调用传入的 `fnWatcher()`，只有它返回 true 才真正 `Verify(m_tDeadRowMap.Set(tRow))`。这个 watcher 是 `ApplyKillList` 传进来的「等保存可用」检查：当刷盘被禁用时，磁盘 chunk 正处于 mmap 可写/只读切换的敏感期，删除要排队等索引解锁。这是删除与刷盘之间唯一的同步点，避免了「改到一半的位图被 mmap 换出去」。

### 第五步：RT 段的 KillMulti 逐条调 Kill

RAM 段的 `RtSegment_t::KillMulti` 实现很短：`for (auto iDocID : dKlist) iTotalKilled += Kill(iDocID);`，源码里还留着一句 `// fixme: implement more efficient batch killer`。`Kill(tDocID)` 先查 `GetRowidByDocid`，若 `m_tDeadRowMap.Set(rowID)` 返回 true（第一次删），则 `m_tAliveRows.fetch_sub(1, relaxed)` 原子减活行数、触发 `KillHook`，返回 1；重复删返回 0。这里 `m_uRows`（物理行数）永远不变，只有 `m_tAliveRows` 与位图反映删除——这正是 f01 讲过的「段不可变」纪律：字节一个不改，元数据独立变化。

### 第六步：ApplyKillList 把删除扇出到所有层

`RtIndex_c::ApplyKillList(dAccKlist)` 是 RT 删除的中枢。若列表为空直接返回 0。它断言当前在 `m_tWorkers.SerialChunkAccess()` 串行协程里。先看磁盘 chunk 清单：不在协程中或保存状态为 `ENABLED` 时，对每个 chunk 直接 `KillMulti`；否则走 `CheckThenKillMulti` 并传入 watcher——第一次需要置位时才 `WaitEnabledOrShutdown()` 等保存可用，等完之后**重新取一次 chunk 清单**再补一轮 `KillMulti`，因为等待期间可能有刷盘发布过新 chunk。处理完磁盘层，再遍历 RAM 段清单对每个段 `const_cast<RtSegment_t*>(pSeg.Ptr())->KillMulti(...)`（段本身逻辑不可变，但死行位图与活行数是可变区，所以需要非常量指针）。

### 第七步：提交时「先删后加」的非原子顺序

`CommitReplayable` 在 binlog 落盘后调用 `iTotalKilled = ApplyKillList(dAccKlist)`，随后才通过 `RtWriter_c` 把新段加进段清单。源码注释明确写「we 1-st kill, then add - whole change is *not* atomic, ACID is broken here」。删除先生效可以避免新插入的文档被同一批旧 kill-list 误杀；代价是中间窗口里读者可能看到「老文档已删、新文档未现」。这个窗口不靠锁消除，靠 binlog 先写 + 崩溃重放兜底——重放会把整个事务（新段字节 + kill-list）重做一遍，最终收敛到顺序执行的结果。

<figure class="wiki-viz" data-viz="manticoresearch-kill-list-apply-flow" data-kind="flow-chart" data-title="ApplyKillList 在磁盘 chunk 与 RAM 段上的分支与等待重取"></figure>

### 第八步：查询侧逐命中跳读死行

死行标记要在查询热路径生效。磁盘表用 `RowIterator_T<true>`（有死行时）或 `RowIterator_T<false>`（无死行时的快路径）——`RunFullscanOnAttrs` 里若 `m_tDeadRowMap.HasDead()` 就选前者、否则选后者；`RowIteratorAlive_c` 包装任意 iterator 做同样过滤。`CountDocs(bUseKlist ? &m_tDeadRowMap : nullptr)` 用死行数修正返回文档总数；`IsFastTermCountQuery` 的快路径额外要求 `!m_tDeadRowMap.HasDead()`，因为有死行时必须逐行核对。RT 段的 qword 在 `RtQwordSetupSegment` 里把 `m_pKilled = &pSegment->m_tDeadRowMap`，解码每一层时查位跳过。整个查询没有任何地方修改位图——它只是读。

### 第九步：计数与状态修正

`GetNumDeads()` 惰性计数保证文档的对外数量正确：磁盘表 `m_iDocinfo - GetNumDeads()` 是逻辑文档数，`m_pRes->m_iDead` 把死行数上报状态页；RAM 段 `GetNumAlive()` 用于合并决策。位图右移一位的除法 `tRowID >> 5` 与取模 `tRowID & 31` 让置位/判位都是常数时间，`m_bHaveDead` 让无删除的索引完全不承担位图读取成本。这些计数不参与查询正确性，只参与统计与合并策略——**查询正确性只依赖 `IsSet`**。

### 第十步：合并时把死行真正排除

物理回收发生在合并。`DoMerge` 在 indexer 里把源表的 kill-list 转成 `tPurge` 中一个 `m_bExclude=true` 的 `SPH_FILTER_VALUES`，`pDst->Merge(pSrc, tPurge, true, ...)` 重写目标时直接不写死文档。底层 `CSphIndex_VLN::DoMerge` 在搬移前用 `pDstIndex->m_tDeadRowMap.IsSet(i)` 与 `pSrcIndex->m_tDeadRowMap.IsSet(i)` 判断行是否活着，`DoMergeN` 同样按 `m_tDeadRowMap.IsSet(uRow)` 过滤。这样「删除时立位、合并时不写」两步衔接，死行占用的空间才真正还给磁盘。

### 第十一步：RT 合并时只搬活行

RT 段的合并走另一条路：`MergeTwoSegments` 调用 `CopyAttributesFromAliveDocs` 与 `CopyWord`，只从源段复制活行；合并后的新段 `m_tDeadRowMap.Reset(pSeg->m_uRows)` 从一张干净的位图开始（源码注释：「it seems safe to kill documents directly during merging. already killed will not come to the merged」）。但合并期间可能又有新删除落到源段——`MergeSegmentsStep` 在合并完成后用 `GatherUpdates::FromChunksOrSegments(dOld)` 收集增量更新并 `UpdateAttributesOffline` 补到结果上，最后若结果段的 `m_tAliveRows` 归零则整个丢弃（见 f04）。这是「合并期间不阻塞写入」与「删除不丢失」之间的折中。

### 第十二步：rotate 时重新挂接目标关系

plain 表 rotate 后，新索引对象没有旧索引的 kill-list 关系。`ApplyKillListsTo` 与 `ApplyKilllistsMyAndToMe`（`RotateIndexMT` 在发布前调用）重新读取 kill-list 目标声明，把「我指向谁、谁指向我」的关系挂到新对象上；`DoMerge` 的 `--drop-src` 还会写出一份「只声明目标、不含实际条目」的 kill-list 文件，影响后续索引加载顺序。若漏掉这一步，rotate 后的新表会看不到之前累积的删除——这是删除闭环里最容易被忽略的一环。

### 第十三步：刷盘时位图随段一起落盘

RT RAM 段的死行位图要跟着刷盘迁移：`SaveDiskDataContext_t::m_dRowMaps` 为每段保存一份行映射，死行填 `INVALID_ROWID`；`WriteDeadRowMap` 把 RAM 段的 `m_tDeadRowMap` 写进新 chunk，加载时 `pSeg->m_tDeadRowMap.Load(uRows, rdChunk, m_sLastError)` 读回。于是删除标记跨越「RAM → 磁盘」的边界不丢失：同一个文档即使从内存段刷成磁盘 chunk，依然被同一张位图遮蔽。

### 第十四步：恢复时校验位图一致性

加载 chunk 后 `DebugCheck_DeadRowMap(tSegment.m_tDeadRowMap.GetLengthBytes(), tSegment.m_uRows, tReporter)` 校验位图字节数与行数匹配，`DWORD uCalcAliveRows = tSegment.m_tDeadRowMap.GetNumAlive()` 重算活行数并与段元数据对照。不一致说明位图文件损坏或行数被改过——这类错误在建索引阶段被 `sphDie` 拦下，而不是留到查询时才出现乱码。删除闭环的可信度，最终落在这张位图的持久化正确性上。

## 一次操作里数据怎么变

走一次完整的「delete 三条 → commit → 查询 → 合并」，看位图与文件怎么变：

1. **删除前**：RAM 段有 3 行，`m_uRows = 3`、`m_tAliveRows = 3`，`m_bHaveDead = false`、`m_iNumDeads = -1`（未算），位图三个字都是 0。查询扫到三行，全部返回。
2. **`DELETE` 三条**：文档号 10、20、30 追加到 `RtAccum_t::m_dAccumKlist`；此刻位图完全没变，其他会话仍能查到这三条。删除意图只存在于累加器里。
3. **commit**：`ApplyKillList` 对每个段调 `KillMulti`。以 `m_tDocIDtoRowID` 查到 10→行 0、20→行 1、30→行 2；三次 `DeadRowMap_c::Set` 用原子或把位图第 0/1/2 位立 1，`m_bHaveDead = true`，`m_tAliveRows` 从 3 减到 0，`m_iNumDeads` 若已缓存则从 0 增到 3。倒排字节一个没动。
4. **查询**：qword 解码到行 0，`IsSet(0)` 为真，跳过；行 1、行 2 同理。结果为空。`GetNumDeads()` 第一次调用触发 popcount，得到 3 并缓存，状态页报告 `m_iDead = 3`。
5. **合并/刷盘**：`MergeTwoSegments` 的 `CopyAttributesFromAliveDocs` 发现活行数为 0，新段没有行；或刷盘时 `WriteDeadRowMap` 把位图写进新 chunk，磁盘版 `MaskAlive` 把候选位与死行位求差。最终新文件里要么没有这三条，要么带着遮蔽它们的位图。
6. **重复删除**：再删一次 10，文档号翻译到行 0，`Set` 发现 `uPrev & uMask` 已为 1，返回 false，`m_tAliveRows` 不再减，`iTotalKilled` 不加——幂等，不会把活行数减成负数。

这一串状态里有个值得停一下的细节：第 3 步之后，RAM 段的五块字节数组（`m_dWords` / `m_dDocs` / `m_dHits` / `m_dRows` / `m_dBlobs`）**与删除前逐字节相同**，变化的只有位图的三个位与 `m_tAliveRows`。因此第 4 步的慢查询即使在删除提交前后各拿一次快照，它看到的倒排内容也完全一致，只是第二次快照里多了三个遮蔽位。查询不需要为删除加锁，删除也不需要等待查询结束——这正是 f01 讲的「不可变段 + 小可变区」分工在删除这条线上的具体兑现。位图本身用原子或写入，读侧用普通位测试读取，两者之间不互斥：在最坏情况下，一个查询要么看到置位前的位、要么看到置位后的位，结果分别是「返回这条已删文档」或「跳过它」，都符合快照语义，不会出现读半个字的情况。

再看磁盘表的变体。假设一张 plain 表有 100 万行，删除 500 个文档：`KillMulti` 把 500 个 docid 与 `m_tDocidLookup` 求交，命中的行在 mmap 的 `.spm` 位图上置位，500 个 `DWORD` 字被原子或改写，`m_iDocinfo - GetNumDeads()` 从 100 万变成 999500。查询时 `HasDead()` 为真，走 `RowIterator_T<true>` 逐行跳读。一周后 `indexer --merge` 跑 `DoMerge`，把 500 个 docid 转成排除过滤器，重写目标索引时这 500 条不再出现，新文件比旧文件小——**空间在这一刻才真正回收**。

最后看一个容易踩坑的交叉：RT 表刷盘被禁用时收到删除。`ApplyKillList` 走 `CheckThenKillMulti`，watcher 第一次被调用时 `WaitEnabledOrShutdown()` 阻塞等待保存结束；等待期间另一个刷盘刚发布了一个新 chunk，于是代码重新取 `pChunks = m_tRtChunks.DiskChunks()` 再补一轮 `KillMulti`，把删除也打到新 chunk 上。若没有这次「等待后重取」，删除会漏在刚发布的 chunk 里，用户查到已删文档。这是整个闭环里最隐蔽的竞态处理。

## 关键取舍

**置位 O(1) vs 空间延迟回收。** 死行位图让删除变成一次原子或，代价是死行字节长期驻留。写多删少的场景极优；删多写少的场景会让位图越来越稀、合并要做大量无用搬运。`GetNumDeads` 的惰性计数与 `HasDead` 快判据是对这个代价的缓解：没有删除的表几乎零开销。

**位图遮蔽 vs 原地删除。** 主核 `engine/db/` 用 MVCC 的 `xmin/xmax` 标记版本、vacuum 就地回收；这里用位图 + 整块重写。前者回收及时但需要复杂的事务与锁，后者回收滞后但让文件保持只读、让查询无锁。两套哲学没有优劣，取决于「读多写少」还是「写多删多」。

**逐条 Kill vs 批量位运算。** `RtSegment_t::KillMulti` 逐条调 `Kill`（源码留了 `fixme`），简单但慢；磁盘版 `MaskAlive` 用 `bitmap::AndNot` 一次求差一批，快但只适用于「从候选集合里剔除死行」的场景。前者面对「给一批 docid 立位」，后者面对「从一批行里筛活行」——方向不同，工具不同。

**提交时遮蔽 vs 合并时排除。** 同一份 kill-list 在提交路径变成位图置位（在线、增量、O(1)），在合并路径变成排除过滤器（离线、全量、一次清扫）。用两种消费方式覆盖「立刻可见」与「彻底回收」两个目标，代价是两条路径要各自保证不漏——`CheckThenKillMulti` 的等待重取与 `DoMerge` 的 kill-list 转过滤器正是各自防漏的关键。

## 边界与常见误解

- **以为删除会从倒排文件里抹掉字节**：不会。`DeadRowMap_c::Set` 只改位图，倒排字节一个不动；查询靠 `IsSet` 跳过死行。
- **以为 `m_tAliveRows` 减少等于 `m_uRows` 减少**：不是。`m_uRows`（物理行数）永久不变，只有 `m_tAliveRows` 原子减一；空间回收发生在合并重写时。
- **以为重复删除同一文档会再减一次活行数**：不会。`Set` 返回 `bSet = !(uPrev & uMask)`，重复置位返回 false，`Kill` 不再 `fetch_sub`。
- **以为 `GetNumDeads()` 每次都扫位图**：不是。它有 `m_iNumDeads` 惰性缓存（`-1` 表示未算），第一次才 `CountDeads()` popcount，之后直接返回缓存。
- **以为 kill-list 只在删除时用**：不是。提交时给 RAM 段与磁盘 chunk 置位，查询时逐命中跳读，合并时转排除过滤器，rotate 时重新挂接目标关系——至少四处消费。
- **以为 RT 合并会把删除重放一遍**：不会。`MergeTwoSegments` 只搬活行、新段从干净位图开始；合并期间的新删除靠 `GatherUpdates` 补到结果上，若结果活行数归零则整个丢弃。
- **以为刷盘后删除标记会丢**：不会。`WriteDeadRowMap` 把 RAM 位图写进新 chunk，`Load` 读回，`DebugCheck_DeadRowMap` 校验字节数与行数一致。
- **以为 `DocidListReader_c` 会排序输入**：不会。它只是一对游标的薄封装，`Intersect` 假设两边有序做归并；去重排序是调用方（如 RT 提交的 `UniqAsUnsigned`）的职责。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/killlist.h` | `DeadRowMap_c` | 位图公共骨架：`m_bHaveDead` / `m_iNumDeads` / `IsSet` / `Set` |
| `src/killlist.h` | `DeadRowMap_Ram_c` / `DeadRowMap_Disk_c` | 内存向量版与 mmap 文件版两种存储 |
| `src/killlist.h` | `DocidListReader_c` / `Intersect` | 文档号游标与有序求交模板 |
| `src/killlist.cpp` | `Set` / `CheckForDead` / `MaskAlive` | 原子置位、死行探测、批量求差 |
| `src/sphinx.cpp` | `KillMulti` / `CheckThenKillMulti` | 磁盘表删除：带/不带阻塞 watcher 的两条路径 |
| `src/sphinx.cpp` | `KillByLookup` / `ProcessIntersected` | docid→rowid 求交驱动置位 |
| `src/sphinxrt.cpp` | `ApplyKillList` | RT 删除中枢：磁盘 chunk + RAM 段扇出，等待后重取 |
| `src/sphinxrt.cpp` | `Kill` / `KillMulti` | RAM 段逐条置位与活行数递减 |
| `src/searchd.cpp` | `ApplyKillListsTo` | rotate 前后重新挂接 kill-list 目标关系 |

## 参考

- [Manticore Search 官方仓库](https://github.com/manticoresoftware/manticoresearch)：`src/killlist.h` / `src/killlist.cpp` / `src/sphinxrt.cpp` 的删除实现，本页所有符号的出处。
- [Manticore 官方文档：kill-list 与 killlist_target](https://manual.manticoresearch.com/Advanced_usage/Kill_lists)：删除标记如何在实时索引与磁盘索引之间传递。
- [Manticore 官方文档：indexer --merge 与空间回收](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Plain_table#Merging_tables)：合并时死行如何被物理排除。
- [Sphinx 搜索引擎历史文档](https://www.sphinxsearch.com/docs/current.html)：docid lookup 与 rowid 位图的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 用 MVCC 的 `xmin/xmax` 在元组头标记版本、vacuum 后台回收，删除是「给版本打删除标记」；Manticore 用 `DeadRowMap_c` 在独立位图标记行号，删除是「给位图置位」。前者把删除信息贴在元组上、回收可以增量进行；后者把删除信息与数据完全分离、回收要整块重写。**前者牺牲读取路径的简洁换空间效率，后者牺牲空间效率换读取路径的无锁与不可变。**

对 agent 工程的启示有三条。其一，**用独立元数据承载「删除意图」比改数据更安全**：`DeadRowMap_c` 不改倒排字节，让所有读路径可以继续只读，agent 设计可撤销产物时也该把「撤销」记在旁路标记上而不是原地抹数据。其二，**同一份意图可以有多个消费者**：kill-list 在提交、查询、合并、rotate 四处被消费，各自以最合适的形式（位图、跳读、过滤器、目标关系）使用；agent 生成删除/回滚逻辑时，应把「意图」与「执行形式」分开，避免为每个消费者重复记录。其三，**惰性计数 + 快判据是热路径的门票**：`m_bHaveDead` 让无删除的表零开销、`m_iNumDeads` 避免每次查询 popcount——凡是在热路径上要回答「有没有/有多少」，先想清楚能不能缓存到首次使用。
