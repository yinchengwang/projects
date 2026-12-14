---
project: manticoresearch
feature: rt-ram-disk-dual-layer
title: RT 索引的 RAM 段与磁盘 chunk 双层结构
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.h
    symbols: [RtIndex_i, RtSegment_t, RtWord_t, RtDoc_t, CSphIndexStub]
  - path: src/sphinxrt.cpp
    symbols: [RtIndex_c, RtData_c, ConstRtData, RtWriter_c, CommitReplayable, ApplyKillList]
  - path: src/sphinxrt.cpp
    symbols: [ConditionalDiskChunk, SaveDiskChunk, MAX_SEGMENTS]
  - path: src/sphinx.h
    symbols: [CSphIndexStub, CSphIndex]
  - path: src/accumulator.h
    symbols: [RtAccum_t, AddDocument]
---

# RT 索引的 RAM 段与磁盘 chunk 双层结构

## 先讲个场景

你用 `CREATE TABLE ... TYPE='rt'` 建了一张实时表，然后连续 `INSERT` 三条文档，紧接着 `SELECT` 就查到了它们。这几条文档没有经过 indexer，没有落盘成 `.spd` / `.spa` 文件，也没有触发一次完整的索引构建——它们住在一块内存里。过一会儿，后台线程把这块内存刷成了一个磁盘 chunk，你再查，结果一模一样。

这里有三个问题值得追问。第一，刚插入的文档凭什么立刻可搜？答案不是「边写边建 B 树」，而是每次 `COMMIT` 把事务累加器里的命中排序后**生成一个全新的不可变内存段**，挂到索引的数据集上。第二，刷盘时服务要不要停？答案是不要——`RtData_c` 用读锁发布只读快照给搜索，用写锁原子替换「段清单 + chunk 清单」两个指针，搜索拿到的永远是一个一致快照。第三，写一半崩了怎么办？答案是 binlog 先落事务字节，内存段的生成是它的回调；崩溃后按 binlog 重放，而不是从半写的段里恢复。

这一页讲的就是这套双层结构：`RtIndex_c` 如何同时持有一组 RAM 段与一组磁盘 chunk，为什么所有变更都走 copy-on-write，以及「实时」这个词在 Manticore 里到底意味着什么——注意源码里有一处极其坦白的注释，说先删后加这条路径**不是原子的、ACID 在这里被打破**。理解这处例外，才算真正理解了 RT 索引的边界。

## 一句话职责

`RtIndex_c` 是实时表的具体实现，它在 `RtData_c` 里同时持有 `m_pSegments`（一组不可变 RAM 段）与 `m_pChunks`（一组只读磁盘 chunk），搜索通过 `RtData()` 拿只读快照同时扫两层，写入通过 `RtWriter()` 拿 copy-on-write 写入器、在析构时以写锁原子替换两个清单。`RtSegment_t` 是内存段的字节容器，`RtIndex_i` 继承 `CSphIndexStub` 把 RT 表接到通用索引接口上。

## 机制是什么

### 它解决什么

**第一，把「写后立即可读」和「磁盘索引格式」解耦。** 磁盘 chunk 用的是与离线 indexer 完全相同的索引格式（词典、doclist、属性、docstore），所以 RT 表刷盘后不需要一套专门的读路径。内存里则用 `RtSegment_t` 的五块紧凑数组承接高频写入。搜索层拿到 `ConstRtData` 快照后，既扫 RAM 段也扫磁盘 chunk，调用方完全不知道数据在哪一层。

<figure class="wiki-viz" data-viz="manticoresearch-rt-ram-disk-dual-layer-layers" data-kind="layer-graph" data-title="RtIndex_c 同时持有 RAM 段与磁盘 chunk：搜索扫两层、写入只碰 RAM 层"></figure>

**第二，用只读快照替代段内锁。** `RtData_c` 的注释写得很清楚：「provides read-only snapshots for searches / provides serialized access for changing chunks and segments」。搜索拿 `RtData()` 时只持一次很短的读锁，拿到的是 `ConstRtData { m_pChunks, m_pSegs }` 两个引用计数指针；此后它在自己那份快照上遍历，与原数据集的后续修改互不干扰。修改方 `RtWriter_c` 在构造时复制两份清单，改完在析构时一次性换上去。

**第三，让刷盘成为纯粹的搬运。** RAM 段与磁盘 chunk 共用同一套「词→文档→命中」语义，`SaveDiskChunk` 只是把若干 RAM 段的字节重新编码成磁盘格式并生成一个新的 chunk，然后通过 `RtWriter_c` 把段清单清空、chunk 清单加上新项。整个过程不需要停写——新写入会落进新的 RAM 段，与正在搬运的旧段互不冲突。

### 它不解决什么

- **不保证提交是原子的。** `CommitReplayable` 的注释明确写着：「As we 1-st kill, then add - whole change is *not* atomic, ACID is broken here.」先应用 kill-list、再加入新段，中间窗口里删除已生效而新增尚未可见。正确性靠 binlog 重放兜底，不是靠事务隔离。
- **不在 RAM 段里做就地删除。** 删除只在 `m_tDeadRowMap` 与 `m_tAliveRows` 上立位/减一，倒排字节一个不改；空间回收要等段合并或刷盘重写。
- **不无限增长 RAM 段数。** `MAX_SEGMENTS = 32`、`MAX_PROGRESSION_SEGMENT = 8`：段数逼近上限时会触发刷盘或合并，`CommitReplayable` 里 `m_tUnLockedSegments.Wait([]{ return iVals < MAX_SEGMENTS; })` 会在段太多时阻塞提交。
- **不替搜索层隐藏层的差异。** 两个 qword 实现分别处理 RAM 段与磁盘 chunk（`RtQwordSetupSegment` 与磁盘 qword 的 setup 是两条路径），只是对上层 `MultiQuery` 统一了结果收集。

### 上下游是谁

- **上游**：`RtIndex_i` 定义 `AddDocument` / `DeleteDocument` / `Commit` / `RollBack` / `ForceRamFlush` / `Optimize` 等虚函数；`RtIndex_c` 全部实现，并额外实现 `ISphWordlist`、`ISphWordlistSuggest`、`IndexAlterHelper_c` 三个接口，所以词表展开、建议查询、ALTER TABLE 也走同一个对象。
- **下游**：`RtData_c` 管数据集，`RtWriter_c` 管变更，`RtGuard_t` 把 `ConstRtData` 拆成 `m_dDiskChunks` 与 `m_dRamSegs` 两个常量引用供搜索器用；`RtAccum_t` 是一次事务的命中、行数据、待删列表与复制命令。
- **邻居**：`CSphIndexStub : CSphIndex` 是通用索引的桩基类，`RtIndex_i` 继承它，让搜索调度层可以用同一套 `CSphIndex` 接口对待 RT 表与普通磁盘索引。

## 数据结构长什么样

### RtData_c：两份清单一把短锁

```cpp
class RtData_c {
    mutable RwLock_t m_tLock;                       // very short-term
    ConstDiskChunkVecRefPtr_t m_pChunks GUARDED_BY ( m_tLock );
    ConstRtSegVecRefPtr_t    m_pSegments GUARDED_BY ( m_tLock );
};
```

两个成员都是「引用计数指针指向常量向量」：`DiskChunkVec_c = RefCountedVec_T<ConstDiskChunkRefPtr_t>`，`RtSegVec_c = RefCountedVec_T<ConstRtSegmentRefPtf_t>`。注意 `Const` 前缀贯穿整条链——向量是常量、向量里的元素也是常量指针。注释专门强调「keep this constage from casts!」，意思是不要试图把它转成可写指针；要改数据必须走 `RtWriter_c`。

`RtData()` 在短读锁内返回 `{ m_pChunks, m_pSegments }` 这个二元组，`DiskChunks()`、`RamSegs()`、`IsEmpty()`、`GetRamSegmentsCount()`、`GetDiskChunksCount()` 都遵循同一模式：拿读锁、读指针、放锁。锁的持有时间只有一次指针赋值，所以搜索并发读不会形成热点。

### ConstRtData 与 RtGuard_t：快照的两个视角

`ConstRtData` 只有两个字段：`m_pChunks` 与 `m_pSegs`。`RtGuard_t` 持有这份快照，并在构造时把两个指针解引用成 `const DiskChunkVec_c & m_dDiskChunks` 与 `const RtSegVec_c & m_dRamSegs`。搜索器代码只跟 `RtGuard_t` 打交道，因此不可能拿到可写引用。这是「用类型系统把不变式钉死」的做法：想改？没有入口。

### RtWriter_c：复制-改写-发布

`RtWriter_c` 构造时把 owner 当前的 RAM 段与磁盘 chunk 逐条复制进 `m_pOldRamSegs` 与 `m_pOldDiskChunks`，然后暴露 `m_pNewRamSegs` / `m_pNewDiskChunks` 两个可写指针。调用方用 `InitRamSegs(copy)` / `InitRamSegs(empty)` / `InitDiskChunks(copy)` / `InitDiskChunks(empty)` 决定新清单从复制开始还是从空开始。

析构函数是真正的发布点：先 `CheckDiskConsistency()` 与 `CheckRAMConsistency()`——比较改动前后的 chunk id 列表与段指针列表，长度或内容变了就 `sphDie("Table damaged")`，防止并发改动把数据集改坏；然后如果两个新指针都没设就直接返回，否则拿写锁，把 `m_tOwner.m_pChunks` 与 `m_tOwner.m_pSegments` 换成新指针（`Leak()` 把引用计数所有权转交），放锁后调 `m_fnOnRamSegsChanged()` 回调更新未锁段计数。整个设计是典型的 COW：修改过程完全不影响读者，只有最后一刻的指针替换需要排他。

### RtSegment_t：五块只增数组加两处可变区

`RtSegment_t final : IndexSegment_c, ISphRefcountedMT`。核心成员是五块紧向量：`m_dWords`（词典区字节）、`m_dDocs`（每词的文档串）、`m_dHits`（命中位置串）、`m_dRows`（行式属性，带 `GUARDED_BY(m_tLock)`）、`m_dBlobs`（变长属性池，同样带锁）。另有 `m_dWordCheckpoints`（词项采样点）、`m_dInfixFilterCP`（中缀过滤采样点）、`m_dKeywordCheckpoints`（关键词文本区）。

元数据里 `m_uRows` 是「实际分配的行数」，`std::atomic<int64_t> m_tAliveRows` 是「活行数」。两者永久分离：删除不减 `m_uRows`，只减 `m_tAliveRows` 并在 `m_tDeadRowMap` 立位。另有 `OpenHashTable_T<DocID_t, RowID_t> m_tDocIDtoRowID` 与 `OpenHashTable_T<UuidDocidKey_t, DocID_t, UuidDocidKeyHash_fn> m_tUuidDocID` 两套哈希，分别支持数值主键与 UUID 主键。

<figure class="wiki-viz" data-viz="manticoresearch-rt-ram-disk-dual-layer-segment" data-kind="struct-layout" data-title="RtSegment_t 的词表、文档、命中、行与 blob 五块缓冲区布局"></figure>

### RtWord_t 与 RtDoc_t：解码栈的两个中间结构

`RtWord_t` 把词 ID（`SphWordID_t m_uWordID`）与词指针（`const BYTE * m_sWord`）放进联合体，另有 `m_iWordLen`、`m_uDocs`、`m_uHits`、`m_uDoc`（指向段内文档串起始）与 `m_bHasHitlist`。`RtDoc_t` 是 `m_tRowID`（行号）、`m_uDocFields`（字段掩码）、`m_uHits`（命中数）与 `m_uHit`（要么是整个段的命中串内偏移，要么在单命中时直接内联那个命中值）。`RtWordReader_c` → `RtDocReader_c` → `RtHitReader_c` 三层解码器逐层推进，全程零拷贝。

### RtIndex_i 到 CSphIndexStub 的继承

`RtIndex_i : public CSphIndexStub`，构造时直接把索引名与路径交给 `CSphIndexStub` 的构造函数。`RtIndex_c final : public RtIndex_i, public ISphNoncopyable, public ISphWordlist, public ISphWordlistSuggest, public IndexAlterHelper_c`——一个具体 RT 表同时扮演五种角色：可搜索索引、禁止拷贝的词表提供者、建议提供者、表结构变更助手。`sphCreateIndexRT` 工厂返回 `std::unique_ptr<RtIndex_i>`，上层只认抽象接口。

## 怎么实现的

### 第一步：写入先进累加器，不直接碰段

`AddDocument` 把文档拆成词命中与行数据，塞进 `RtAccum_t`：`m_dAccum`（`CSphWordHit` 向量）、`m_dAccumRows`、`m_dAccumKlist`（待删 docid）、`m_dBlobs`、`m_dPerDocHitsCount`，外加 `m_dCmd`（`ReplicationCommand_t` 列表）。这一阶段完全在调用线程本地，没有锁，也没有全局可见性。`DeleteDocument` 更轻：只是把 docid 序列追加到 `m_dAccumKlist` 并返回 true，连段都不碰。

### 第二步：提交时先构造新段

`Commit` 先 `BindAccum(pAcc)` 把累加器绑定到索引；若 `m_uAccumDocs == 0` 且 kill list 为空，则空事务直接 `Cleanup()` 返回 true。接着检查 `GetIndexGeneration() != m_iAlterGeneration`，不等就报「table was altered during txn!」——ALTER TABLE 与事务不能交错。若累加器尚未准备好则 `PreCommitAcc`，然后 `CreateSegment(pAcc, m_iWordsCheckpoint, m_tSettings.m_eHitless, m_dHitlessWords, sCreateError)` 一遍扫描生成全新的 `RtSegment_t`。

### 第三步：新段生成后立刻建中缀

拿到 `pNewSeg` 后，`Commit` 调 `BuildSegmentInfixes(pNewSeg, m_pDict->HasMorphology(), GetDictFormat(), m_iMinInfixLen, m_iWordsCheckpoint, m_iMaxCodepointLength > 1, m_tSettings.m_eHitless)`。这一步为新段的词表建中缀/前缀索引采样点，让通配查询与 `GetInfixedWords` 能立刻用上。然后 `pAcc->CleanupPart()` 释放累加器里已经搬进段的部分，并对 kill list 做 `UniqAsUnsigned` 去重排序。到这里为止全是线程本地工作，没有碰全局数据集。

### 第四步：进入串行区，先等段数回落

`CommitReplayable` 一开始就 `ScopedScheduler_c tSerialFiber { m_tWorkers.SerialChunkAccess() }`，把后续改动串行化。若这次提交带新段（`pNewSeg` 非空），先 `m_tUnLockedSegments.Wait([]{ return iVals < MAX_SEGMENTS; })`——未被其他操作锁住的段数必须小于 32，否则提交在这里阻塞。这道背压把内存段数钉在上限附近，避免无限堆积；纯删除事务不需要等，因为它不会增加段数。

### 第五步：先写 binlog，再做内存改动

进入串行区后的第一件事是 `BinlogCommit(pNewSeg, dAccKlist, iAddTotalBytes, sError)`。它把新段的字节与 kill list 作为一个事务写进 binlog，失败直接返回 false、整个提交放弃。**顺序至关重要**：binlog 先落盘，后面的内存改动才有恢复依据。若反过来，写 binlog 前就改了内存，崩溃后会留下「内存变了但日志没有」的状态，重放无从补起。这里也解释了 binlog 为什么只接收一个写回调而不认识段结构——物理字节由调用方写，框架只管事务边界与 CRC。

### 第六步：先删后加，源码明确标注非原子

`iTotalKilled = ApplyKillList(dAccKlist)` 先把删除应用到所有 RAM 段与磁盘 chunk；随后才 `auto tNewState = RtWriter(); tNewState.InitRamSegs(copy); tNewState.m_pNewRamSegs->Add(AdoptSegment(pNewSeg))` 把新段加进段清单。源码注释写在两者之间：「we 1-st kill, then add - whole change is *not* atomic, ACID is broken here」。这不是疏忽，而是有意的顺序选择：删除先生效可以避免新插入的文档被旧 kill list 误杀；代价是中间窗口里，另一个读者若恰好在两次发布之间拿快照，会看到「删除已生效、新增未出现」的中间态。`RtWriter_c` 的析构会在每一次清单替换时发布一个一致快照，但两次替换之间不存在跨清单的原子性。

### 第七步：统计更新与后台触发

新段加入后，`m_tStats.m_iTotalDocuments += iNewDocs - iTotalKilled`、`m_tStats.m_iTotalBytes += iAddTotalBytes`；若有字段长度统计，则 `m_dFieldLensRam[i] += dLengths[i]` 并 `m_dFieldLens[i] = m_dFieldLensRam[i] + m_dFieldLensDisk[i]`。随后 `StartMergeSegments(pNewSeg ? NEWSEG : KILLED)` 决定要不要合并、`m_tmDataWriten.store(sphMicroTimer())` 记录最后写入时间、`ConditionalDiskChunk()` 判断要不要刷盘。注意这些都在 `RtWriter_c` 析构**之前**——后台任务看到的数据集可能还是旧的，但时间戳与统计已经是新的，这是一处细微的先后关系。

### 第八步：搜索拿快照同时扫两层

`RtGuard()` 返回 `RtGuard_t { RtData() }`，构造时把 `ConstRtData` 拆成两个常量引用。搜索器在 `MultiQuery` 里对 RAM 段走 `RtQwordSetupSegment`，对磁盘 chunk 走各自的 `CSphIndex` 接口；两者产出的命中进入同一个 sorter。因为快照不可变，搜索期间发生的 `COMMIT` 只会产生新的数据集版本，不会影响当前查询正在遍历的向量——这就是「无段内锁」的底气。`ProcessDiskChunk(iChunk, fnVisitor)` 则提供了按 chunk 下标访问只读 chunk 的受控入口。

### 第九步：刷盘条件有四个闸门

`ConditionalDiskChunk()` 决定何时把 RAM 段落盘。第一道闸：`tmFlushWriteUs < 0` 时直接返回（FlushSearch 关闭）。第二道：`tmDataWriten` 或 `tmDataSearched` 为零时返回——既不写也不查的表不刷。第三道：若现在离最近一次写不到 `tmFlushWriteUs`，重新 `m_dSavingTimer.EngageAt(tmNextFlushByWriteUs)` 并返回；若离最近一次查询超过 `tmFlushSearchUs`（post-only 或归档表），也返回。第四道：optimize 正在跑且最终 chunk 数已达标时跳过。四道都过了，才在 `SerialChunkAccess()` 的协程里统计未被保存的活行数，`iAliveNonSavingDocs < SMALL_INDEX_THRESH` 时再次放弃，否则 `SaveDiskChunk(false)`。

### 第十步：刷盘重写格式并原子换清单

`SaveDiskChunk` 把当前若干 RAM 段编码成磁盘格式：`SaveDiskDataContext_t` 持有 `m_tFilebase`、`m_dRowMaps`（每段一份行映射，死行填 `INVALID_ROWID`）、`m_dCheckpoints`、`m_dKeywordCheckpoints`；`WriteAttributes`、`WriteDocs`、`WriteCheckpoints`、`WriteDeadRowMap`、`StoreKNNParallel` 各写一类数据，`SaveDiskHeader` 写头。写完后 `SaveMeta(iTID, dChunkNames)` 把新的 chunk 编号列表写进 meta，再通过 `RtWriter_c` 把段清单清空、chunk 清单替换。因为搜索拿的是旧快照，正在读旧 RAM 段的查询不受影响；新查询看到的是新 chunk 清单。

### 第十一步：段数上限驱动合并而非只靠刷盘

`MAX_SEGMENTS = 32` 与 `MAX_PROGRESSION_SEGMENT = 8` 把段数分成两个区：24 以内靠合并消化，24 以上优先刷盘。`CheckWeCanMerge` 的四个退出点依次处理「不是新段且段数不足 32」「软内存水位<=0」「段数不到 24」「两最小段的行数已呈两倍以上梯度」；`RtSegment_t::GetMergeFactor()` 只返回 `m_uRows`，所以合并是纯体量驱动的。`MergeTwoSegments` 与 `MergeNChunks` 用 `CopyWord` 逐词搬运文档串、`CopyAttributesFromAliveDocs` 只搬活行，合并后的新段再通过 `RtWriter_c` 发布。

### 第十二步：崩溃恢复靠 binlog 重放而非段自检

进程重启后，`LoadMeta` 读 chunk 清单、`LoadRamChunk` 读回内存段，然后 binlog 从最后安全事务号开始 `ReplayTxn` / `ReplayCommit`。因为 `BinlogCommit` 在内存改动之前落盘，重放能重建「binlog 已记但内存未改」的那部分；反过来内存已改而 binlog 没记的窗口不存在。`NotifyIndexFlush(iFlushedTID, szFlushedIndexName, ...)` 在刷盘成功后告诉 binlog「到这个 TID 为止已安全落盘」，binlog 据此回收旧日志。`ForceSave_e` 的 `NoSave`/`ForceSave`/`DropTable` 区分正常刷盘、关机强制保存与删表三种语义。

<figure class="wiki-viz" data-viz="manticoresearch-rt-ram-disk-dual-layer-diff" data-kind="state-diff" data-title="一次 COMMIT 与一次刷盘前后，RAM 段与磁盘 chunk 的占比变化"></figure>

### 第十三步：为什么 CSphIndexStub 这一层不能省

`RtIndex_i` 继承 `CSphIndexStub : CSphIndex`，意味着 RT 表对搜索调度层就是一个普通 `CSphIndex`：`MultiQuery`、`GetKeywords`、`ExplainQuery`、`GetStatus` 这些入口与磁盘索引同签名。差异被封在 `IsRT()`（返回 true）、`ProcessDiskChunk`（访问内部 chunk）、`PreallocDiskChunk`（预分配并配置 chunk 运行参数）这几个虚方法里。若没有这层，搜索层就要到处 `if (is_rt)` 分支；有了它，序列化执行与聚合逻辑可以统一写一遍。

### 第十四步：ALTER TABLE 为什么要检查 generation

`RtIndex_c` 额外实现 `IndexAlterHelper_c`，`AlterRebuild`、`AddRemoveAttribute`、`AddRemoveField`、`Reconfigure` 都会改动 schema。事务提交时 `GetIndexGeneration() != m_iAlterGeneration` 就拒绝——因为在事务进行中改了字段，累加器里的命中是按旧 schema 切的，继续提交会把新字段写进旧格式里。`RaiseAlterGeneration()` 在 schema 变更后递增计数，把这类交错挡在提交入口。这处检查与「段不可变」是同一条纪律：格式一旦定下就不能在飞行中改变。

## 一次操作里数据怎么变

走一次完整的「insert 三条 → commit → 后台 flush → 再 insert 一条」，看两层清单怎么变：

1. **初始**：`RtData_c` 里 `m_pChunks` 指向空 `DiskChunkVec_c`，`m_pSegments` 指向空 `RtSegVec_c`。搜索拿到的 `ConstRtData` 两边都空，返回零结果。
2. **三次 insert**：每次 `AddDocument` 只往线程本地的 `RtAccum_t` 追加命中与行数据，`m_dAccum` 逐步增长；全局数据集完全不变，其他会话看不到任何东西。
3. **commit**：`CreateSegment` 把累加器变成一个新 `RtSegment_t`（假设 3 行），`BinlogCommit` 先把这段字节写进 binlog，`ApplyKillList` 应用删除（此例为空），然后 `RtWriter()` 构造 writer、`InitRamSegs(copy)` 复制旧清单、`m_pNewRamSegs->Add(AdoptSegment(pNewSeg))` 加入新段；writer 析构时拿写锁发布。此刻 `m_pSegments` 有 1 个段、`m_pChunks` 仍为空——新文档立刻可搜。
4. **后台 flush**：`ConditionalDiskChunk()` 四道闸都通过，`SaveDiskChunk` 把那 1 个 RAM 段编码成一个磁盘 chunk（编号由 `m_tChunkID` 分配），`SaveMeta` 写入新清单。随后一个 writer 把 `m_pSegments` 设为空、`m_pChunks` 加上新 chunk。搜索结果不变，但数据已从 RAM 搬到磁盘。
5. **再 insert 一条并 commit**：新的累加器生成第 2 个 RAM 段并发布。此刻 `m_pSegments` 有 1 个段、`m_pChunks` 有 1 个 chunk，`RtGuard_t` 把它们拆给两条查询路径，命中汇入同一个 sorter。

再补一个「删除穿插其间」的变体，看非原子窗口具体在哪。假设第 3 步的 `ApplyKillList` 删掉了 docid=7，而同一批 insert 又新增了 docid=7（替换语义）：`ApplyKillList` 先把 7 在旧 RAM 段与磁盘 chunk 的 `m_tDeadRowMap` 里立位，随后新段才带着 docid=7 的新行发布。如果另一个会话恰好在两次 `RtWriter_c` 析构之间拿快照，它会看到「7 已死、新 7 尚未出现」——查不到 docid=7。等到新段发布后的下一次查询，7 又活了过来。这个窗口不靠段内锁消除，而是靠 binlog：若进程在窗口里崩溃，重放会把 `BinlogCommit` 里那条完整事务（新段字节 + kill list）重做一遍，最终状态和顺序执行一致。

另一个角度是看「谁持有引用」。第 4 步刷盘时，若有一个慢查询正在扫旧 RAM 段，那个段由引用计数保活，即使 writer 已把 `m_pSegments` 换成清单，旧段也不会析构——`ConstRtSegmentRefPtf_t` 的引用计数会等到最后一个读者释放。因此「刷盘把数据搬走」从来不是删除旧副本，而是「发布新清单并等旧副本自然退场」。这正是为什么快照式读取能在完全无锁的情况下与刷盘、合并并发。

整段过程里最重要的不是任何单个字段，而是**发布的粒度**：每一次 `RtWriter_c` 析构只原子替换「段清单」或「chunk 清单」之一，commit 与 flush 各自是一个独立的发布点。跨两个清单的原子性不存在——这正是源码那句「ACID is broken here」的精确含义，也是 binlog 必须先行、重放必须能补的原因。

## 关键取舍

**实时 vs 原子。** RT 表用「binlog 先行 + 两段发布」换来写后立即可读，代价是 commit 内部存在「删除已生效、新增未出现」的窗口。主核 `engine/db/` 用 WAL + MVCC 在事务提交点一次性发布所有改动，原子性强但写入路径更长。两种取向没有优劣，取决于业务能否容忍那个窗口。

**COW 发布 vs 段内锁。** `RtWriter_c` 复制两份清单、最后换指针，让搜索完全无锁；代价是每次发布要复制指针向量、构造引用计数对象，且两次清单替换之间没有跨清单原子性。若改用段内细粒度锁，可以一次事务同时改两层，但每条查询都要处理锁竞争——Manticore 明确选了前者。

**五块分离 vs 单一行存。** RAM 段把词、文档、命中、行、blob 分五块，让每类的访问模式各自最优；代价是跨区关联全靠偏移，任何一块写错都会读出错位数据而不越界。b01 页讲过这套布局的解码栈，这一页的要点是：双层结构里的 RAM 层就是这五块数组，磁盘层则共用离线索引格式。

**32 段上限 vs 无限内存。** `MAX_SEGMENTS = 32` 把段数钉死，`CommitReplayable` 在超限时直接阻塞提交。这让内存占用有上界、合并策略有明确触发点，代价是高并发写入可能被背压卡住——这不是 bug，而是用延迟换空间与查询稳定性的有意设计。

## 边界与常见误解

- **以为 insert 之后数据立刻落盘**：不是。`AddDocument` 只写线程本地累加器，直到 `Commit` 才生成 RAM 段；再等 `ConditionalDiskChunk` 的四道闸通过才刷成磁盘 chunk。刚 insert 未 commit 的数据对任何会话都不可见。
- **以为 commit 是原子的**：源码明确说不是。`CommitReplayable` 先 `ApplyKillList` 再加新段，注释写「whole change is *not* atomic, ACID is broken here」。原子性由 binlog 先行与崩溃重放保证，不是由内存发布顺序保证。
- **以为搜索需要给 RAM 段加锁**：不需要。`RtData()` 在短读锁内返回 `ConstRtData` 快照，之后搜索在自己那份不可变向量上遍历；变更方 `RtWriter_c` 用写锁在最后一步换指针。段本身在生成后只读，只有属性区带 `m_tLock`。
- **以为删除会缩小 RAM 段**：不会。`m_uRows` 不减、`m_tAliveRows` 原子减一、`m_tDeadRowMap` 立位，倒排字节一个不改。空间回收发生在段合并或刷盘重写时。
- **以为 `MAX_SEGMENTS = 32` 是软提示**：它是硬背压。`CommitReplayable` 里 `m_tUnLockedSegments.Wait([]{ return iVals < MAX_SEGMENTS; })` 在段数超限时阻塞提交，纯删除事务例外。
- **以为 RT 表与磁盘索引用两套查询代码**：不是。`RtIndex_i : CSphIndexStub : CSphIndex`，`MultiQuery` 等入口对两者统一；差异只在 `RtQwordSetupSegment`（RAM 段）与磁盘 qword setup 两条内部路径，以及 `IsRT()` / `ProcessDiskChunk` 几个虚方法。
- **以为刷盘时正在读 RAM 段的查询会失败**：不会。搜索拿的是旧快照里的引用计数指针，刷盘只是把新清单发布出去；旧段由引用计数保活，等最后一个读者释放后才真正析构。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/sphinxrt.h` | `RtIndex_i` | RT 索引抽象，继承 `CSphIndexStub`，定义 Add/Delete/Commit/Optimize |
| `src/sphinxrt.h` | `RtSegment_t` | 五块紧凑数组的 RAM 段容器；`m_uRows` 与 `m_tAliveRows` 分离 |
| `src/sphinxrt.h` | `RtWord_t` / `RtDoc_t` | 词项与文档条目的解码中间结构 |
| `src/sphinxrt.cpp` | `RtIndex_c` | 具体 RT 表：提交、刷盘、合并、查询入口 |
| `src/sphinxrt.cpp` | `RtData_c` | 持 `m_pChunks` 与 `m_pSegments`，读锁发布快照 |
| `src/sphinxrt.cpp` | `ConstRtData` / `RtGuard_t` | 只读快照二元组及其搜索侧视图 |
| `src/sphinxrt.cpp` | `RtWriter_c` | copy-on-write writer，析构时以写锁替换清单 |
| `src/sphinxrt.cpp` | `CommitReplayable` | binlog 先行 → kill-list → 加新段；非原子注释出处 |
| `src/sphinxrt.cpp` | `ConditionalDiskChunk` / `SaveDiskChunk` | 四道闸的刷盘判定与磁盘 chunk 重写 |
| `src/sphinx.h` | `CSphIndexStub` | 通用索引桩基类，让 RT 表接到 `CSphIndex` 接口 |
| `src/accumulator.h` | `RtAccum_t` | 一次事务的命中、行、kill list 与复制命令 |

## 参考

- [Manticore Search 官方仓库](https://github.com/manticoresoftware/manticoresearch)：`src/sphinxrt.h` / `src/sphinxrt.cpp` 的 RT 索引实现，本页所有符号的出处。
- [Manticore 官方文档：实时表](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Real-time_table)：RT 表的写入、刷盘与合并语义。
- [Manticore 官方文档：binlog 与崩溃恢复](https://manual.manticoresearch.com/Server_settings/Searchd#binlog_path)：事务日志如何支撑重放。
- [Sphinx RT 索引设计说明](https://www.sphinxsearch.com/docs/current.html#rt-indexes)：RAM 段与磁盘 chunk 双层结构的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL + MVCC + buffer pool 组织可变存储：事务在提交点一次性发布，读者靠事务快照看到一致版本。Manticore RT 表用 binlog + COW 清单发布组织半可变存储：每次 commit 生成一个不可变 RAM 段，通过写锁换指针发布，跨清单的原子性有意放弃。

对 agent 工程的启示有三条。其一，**发布的粒度决定一致性边界**：`RtWriter_c` 一次只换一份清单，所以「段清单已换、chunk 清单未换」是合法中间态；agent 设计多资源事务时，必须明确「哪些改动属于同一个发布点」，否则会误以为跨对象天然原子。其二，**把不变式写进类型**：`ConstRtData` 全链 `Const`，想改数据只能走 `RtWriter_c`，比靠注释约束可靠得多。其三，**恢复路径决定写入顺序**：因为先写 binlog 再改内存，崩溃重放才能补上中间态；这个顺序不是性能选择而是正确性选择，agent 生成持久化代码时要把「日志先行」当作不可交换的约束。
