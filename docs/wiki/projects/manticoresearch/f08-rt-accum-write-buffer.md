---
project: manticoresearch
feature: rt-accum-write-buffer
title: RT 内存的写入累加器 RtAccum_t：批量写入先攒缓冲再一次性提交
page_type: feature
schema_version: 2
refs:
  - path: src/accumulator.h
    symbols: [RtAccum_t, m_dAccum, m_dAccumRows, m_dAccumKlist, m_dBlobs, m_dPerDocHitsCount, m_dCmd, m_eDictFormat, AddDocument, SetupDict, Sort, Cleanup, CleanupPart]
  - path: src/accumulator.cpp
    symbols: [RtAccum_t, AddDocument, CleanupDuplicates, SetupDict, ResetDict, Cleanup, CleanupPart, Sort, GetPackedKeywords]
  - path: src/sphinxrt.cpp
    symbols: [PrepareAccum, BindAccum, Commit, PreCommit, CommitReplayable, RollBack, PreCommitAcc, DeleteDocument, CreateSegment, CleanupHitDuplicates]
  - path: src/indexsettings.h
    symbols: [DictFormat_e, CRC, KEYWORDS, KEYWORDS_V2]
  - path: src/searchd.cpp
    symbols: [GetAcc, RollBack, sphHandleMysqlInsert]
---

# RT 内存的写入累加器 RtAccum_t：批量写入先攒缓冲再一次性提交

## 先讲个场景

你有一个实时索引，客户端在一个事务里连发几百条 `INSERT`，中间还夹着几条按主键覆盖的 `REPLACE` 和几条 `DELETE`。如果每来一条文档就改一次内存段、刷一次位图、建一次倒排链，那么这几百次改动会互相踩踏：同一篇文档写了三次就要在段里留下三份，删除旧版本的 kill 列表要立刻作用到尚未成形的段上，词表在写的过程中还要不停扩容。Manticore 的做法是把整个事务的写入「先攒起来」：进程内有一个 `RtAccum_t` 累加器，它持有若干条向量缓冲，插入时只往这些缓冲里追加，删除只往 kill 列表里记 DocID，直到 `COMMIT` 才把攒好的数据一次性构建成一个新 RAM 段并发布出去。这样一次事务在索引结构里只留下一次可见的变更，批量写入的合并收益来自「先攒后交」这四个字。这一页就把这个累加器里有哪些缓冲、怎么绑定词典、怎么在提交与回滚之间分叉讲清楚。

## 一句话职责

`RtAccum_t` 在一次事务内收集文档行、词命中、kill 列表、复制命令与词典引用，写入期只追加不发布，提交时经 `PrepareAccum` / `BindAccum` 绑定词典格式、由 `Commit` 调 `CreateSegment` 构段、`CommitReplayable` 记 binlog 并应用删除，失败则 `RollBack` 调 `Cleanup` 丢弃全部缓冲。

## 机制是什么

### 它解决什么

**第一，把多条写入合并成一次结构变更。** 累加器用 `m_dAccumRows` 攒每一行的属性值（`CSphRowitem` 数组），用 `m_dAccum` 攒所有 `CSphWordHit` 词命中，用 `m_dPerDocHitsCount` 记每篇文档的命中数，用 `m_uAccumDocs` 记文档总数。`AddDocument` 里只做 `Append` 与 `Reserve`，不碰索引的段数组。等到 `Commit`，`CreateSegment` 才拿这些缓冲一次性构建只读段。**写入期的成本是线性的追加，发布期才是一次性的结构重组**——这是批量吞吐的前提。

**第二，把删除与新增分开记，最后统一裁决。** 每篇文档写入时 `AddDocument` 先 `m_dAccumKlist.Add(tDocID)`，把「同名旧文档要被杀掉」记进 kill 列表；`DeleteDocument` 也是往 `m_dAccumKlist.Append(dDocs)` 追加。`Commit` 阶段 `CleanupDuplicates` 先在同一批缓冲内去重，`UniqAsUnsigned` 再给 kill 列表排序去重，最后 `CommitReplayable` 先 `ApplyKillList` 再发布新段。**删除与新增在缓冲里是两股独立的流，裁决点被推迟到提交期**，所以同事务内「先删后写」也能得到正确结果。

<figure class="wiki-viz" data-viz="manticoresearch-rt-accum-buffers" data-kind="collection-state" data-title="RtAccum_t 持有的待提交缓冲集合" data-steps="5"></figure>

**第三，让词典格式随表而定，而不是写死。** `m_eDictFormat` 默认是 `DictFormat_e::CRC`，`m_pDict` 存词典引用，`m_pRefDict` 只用于比较。「CRC 词典」把词压成 64 位哈希，「KEYWORDS / KEYWORDS_V2 词典」保留原始词串，两者的词命中宽度不同。`SetupDict` 在第一次绑定时按表的 `GetDictFormat()` 决定用哪种，`IsKeywordDict()` 为真时还会 `sphCreateRtKeywordsDictionaryWrapper` 包一层关键词包装器。**累加器因此能服务 CRT 与 percolate 两类表**：前者 `PrepareAccum(pAcc, GetDictFormat())` 传实际格式，后者固定传 `KEYWORDS`。

### 它不解决什么

- **不在写入期构建倒排段。** `m_dAccum` 里的命中是无序的，只有 `PreCommitAcc` 调 `Sort()` 与 `CleanupHitDuplicates()` 后才有序可查；段本身由 `CreateSegment` 在提交期生成。
- **不负责持久化。** 累加器是纯内存结构，`CommitReplayable` 里的 `BinlogCommit` 才把事务写进 binlog；累加器自己不落盘，崩溃后从 binlog 回放而不是从累加器恢复。
- **不跨表共享。** `PrepareAccum` 检查 `pAcc->GetIndex()` 若非 nullptr 且不等于当前表，直接报「current txn is working with another table」；一个累加器一次只绑一张表。
- **不保证事务原子可见。** `CommitReplayable` 里有明确注释：先 kill 再 add，整个过程「is *not* atomic, ACID is broken here」。累加器只负责收集与交接，不提供快照隔离。
- **不管理磁盘 chunk。** 刷盘由 `SaveDiskData` 那条路径负责，累加器只管 RAM 段。

### 上下游是谁

- **上游**：`searchd.cpp` 的 `CSphSessionAccum::GetAcc` 在会话首次写入时取出或创建 `RtAccum_t`，`GetAcc(pIndex, sError)` 内部调 `pIndex->BindAccum` 完成绑定；`sphHandleMysqlInsert` / DELETE 的 SQL 处理把文档喂进来。
- **下游**：`RtIndex_c::Commit` 调 `CreateSegment(pAcc, ...)`，把缓冲转成 `RtSegment_t`；`CommitReplayable` 消费 `m_dAccumKlist` 与 `m_iAccumBytes`；复制路径 `ForEachUuidDocid`、`m_dCmd`、`m_tCmdReplicated` 把事务打成 writeset。
- **协作方**：`SetIndex` / `SetupDict` 记录归属；`GenerateRowID` / `ResetRowID` 管临时行号；`m_bPreparedForCommit` 配合 `PreCommit` 的向量生成做两阶段提交。

## 数据结构长什么样

### 缓冲家族：行、命中、kill 列表、blob

`RtAccum_t` 的公开字段就是一条条待提交缓冲：`m_uAccumDocs` 是文档计数，`m_iAccumBytes` 是累计字节；`m_dAccum` 是 `CSphTightVector<CSphWordHit>` 装全部词命中，`m_dAccumRows` 是 `CSphTightVector<CSphRowitem>` 装每行属性，`m_dAccumKlist` 是 `CSphVector<DocID_t>` 装待删 DocID，`m_dBlobs` 装字符串与 JSON 的 blob 字节，`m_dPerDocHitsCount` 记每篇的命中数。`m_dAccum` 在首次用时 `Reserve(128 * 1024)` 预留空间，避免小批写入反复扩容。**这些缓冲的共性是可追加、可整体排序、可一次性清空**，正好对应「攒—整理—交出」三段式。

### 词典与格式字段

`m_eDictFormat` 记录当前词典格式，`m_pDict` 是 `DictRefPtr_c` 智能引用，`m_pRefDict` 是裸指针只用于 `==` 比较；`m_dPackedKeywords` 在 keyword 词典模式下缓存打包后的词串。`SetupDict` 的短路条件是「表指针、词典指针、格式三者都不变则直接返回」，否则 `GetStatelessDict(pDict)` 取无状态词典，keyword 模式再套一层 `m_pDictRt`。`ResetDict` 只重置 keyword 包装器的关键词并清空 `m_dPackedKeywords`，不动主词典。**词典绑定是「按引用比对、按格式切换」的**，这也解释了为什么表结构变更（改词典格式）必须让事务失效。

### 复制与状态字段

`m_dCmd` 是 `CSphVector<std::unique_ptr<ReplicationCommand_t>>`，`m_tCmdReplicated` 是已复制命令的占位。`AddCommand` 有个关键细节：`ReplCmd_e::RT_TRX` 若上一条也是 `RT_TRX`，直接复用上一条，把整个事务合成单条复制命令——注释写明「all writes to RT index go as single command to serialize accumulator」。私有字段里 `m_bReplace` 表示 insert/replace 模式（影响 `CleanupDuplicates` 的去重取舍），`m_bPreparedForCommit` 配合两阶段提交，`m_pIndex` / `m_iIndexGeneration` / `m_sIndexName` / `m_iIndexId` 记录归属与代数，`m_pUuidRegistry` / `m_dUuidLeases` 承接上一页讲过的 UUID 租约。

把五类字段按生命周期排一遍：写入期最活跃的是行、命中、kill 列表三条缓冲；准备期加上词典与打包词；提交期复制命令与 UUID 租约被一并带走；`Cleanup` 之后 `m_pIndex` 置空、`m_dCmd.Reset()`、`ResetUuidLeases()`，累加器回到可复用的空态。**整页的核心不变量是：一个事务的所有待提交状态都住在 `RtAccum_t` 里，索引的段数组在提交前完全不知道它们的存在。** 值得强调的是这些缓冲虽然形态各异，却被同一种生命周期管理：写入期只追加，准备期排序整理，提交期一次性交给 `CreateSegment` 与 `CommitReplayable`，之后统一由 `CleanupPart` 清空。行式属性与列式属性在 `m_dAccumRows` 与 `m_pColumnarBuilder` 里各走各的通道，但共享同一批行号；字符串与 MVA 通过 `m_pBlobWriter` 写进 `m_dBlobs`，再把定位器写回行。这样设计的好处是「追加」阶段几乎不需要分支判断，所有按列类型的繁重分派都集中在 `AddDocument` 的一个 switch 里，而整理与构段阶段面对的已经是规整的连续数组。读者如果把它想象成数据库里的「写缓冲区」，就会发现它和 WAL 之前的 memtable 是同一类东西：先把随机写变成顺序追加，再在检查点统一刷出。

## 怎么实现的

### 绑定：PrepareAccum 的三道检查

`RtIndex_i::PrepareAccum(pAcc, eDictFormat, pError)` 先断言 `pAcc` 非空；第一道检查：若 `pAcc->GetIndex()` 已指向别的表，报「current txn is working with another table」并返回 false；第二道检查：若已绑定且 `GetSchemaHash()` 与当前表不同，报「working with table's another schema, restart session」；第三道是断言 `GetIndex()==nullptr || ==this`。通过后若尚未绑定，就 `SetIndex(this)` 并 `SetupDict(this, m_pDict, eDictFormat)`。**三道检查把「跨表混用」「schema 被 ALTER 后继续写」挡在累加器之外**，这也是 `Commit` 里 `GetIndexGeneration()!=m_iAlterGeneration` 报「table was altered during txn」的前置防线。

### 绑定：BindAccum 的 UUID 注册表

`RtIndex_c::BindAccum` 先记 `bFirstBind = !pAccExt->GetIndex()`，再调 `PrepareAccum(pAccExt, GetDictFormat(), pError)`。之后断言「有 UUID link 属性」等价于「有 `m_pUuidRegistry`」，首次绑定时 `BindUuidRegistry(m_pUuidRegistry)`，最后断言 `IsUuidRegistry(m_pUuidRegistry.Ptr())`。**`BindAccum` 比 `PrepareAccum` 多做的一件事就是把 UUID 注册表挂进累加器**，这样 `ResolvePrimaryIdForAdd` 在写入期就能用同一个注册表复用 DocID。percolate 表的 `BindAccum` 则固定 `PrepareAccum(pAccExt, DictFormat_e::KEYWORDS, pError)`，不挂 UUID 注册表。

<figure class="wiki-viz" data-viz="manticoresearch-rt-accum-bind" data-kind="step-machine" data-title="PrepareAccum 到 BindAccum 的准备过程" data-steps="5"></figure>

### 追加：AddDocument 往三条缓冲里写

`RtAccum_t::AddDocument(pHits, tDoc, bReplace, iRowSize, pStoredDoc)` 一进来 `ResetPreparedForCommit()` 并设 `m_bReplace = bReplace`；把 `tDoc.GetID()` 追加到 `m_dAccumKlist`（先杀同名旧文档）；行数据 `tDoc.m_tDoc.m_pDynamic` 按 `iRowSize` 追加到 `m_dAccumRows`，得到临时 `pRow` 指针。随后遍历内部 schema 的每个属性：字符串与 JSON 走 `m_pBlobWriter->SetAttr`，MVA / 向量走 `m_pBlobWriter` 的 `MVA_INT64` 路径，columnar 属性走 `m_pColumnarBuilder->SetAttr`。**属性写入按列类型分派，行式与列式各自有一套 builder**，最后 `sphSetRowAttr` 把 blob 定位器写回行。

### 追加：词命中的去重与字段长度

词命中循环里先建立 `tLastHit`，逐条跳过与上一个完全相同的 hit；`pFieldLengths` 非空时按字段切换累加字段长度，跳过 blended 部分与词元重复。每条 hit 通过 `m_dAccum.ReserveGap(pHits->GetLength())` 预留后追加。命中写完后 `m_dPerDocHitsCount` 记下本篇命中数，`m_uAccumDocs` 加一，`m_iAccumBytes` 累加 `tDoc.m_iTotalBytes`。**写入期的去重只比相邻 hit，真正的全局排序留到提交期**——这是「追加便宜、整理推迟」的直接体现。

### 准备：PreCommit 与两阶段提交

`RtIndex_c::PreCommit(pAccExt, sError)` 对空事务直接返回 true；否则 `PreCommitAcc(*pAccExt, m_tSchema.GetRowSize())`，再做 `FetchEmbeddings(m_pEmbeddings.get(), m_dAttrsWithModels, sError)` 生成向量，最后 `MarkPreparedForCommit()`。`Commit` 里若 `IsPreparedForCommit()` 为真就跳过第二次 `PreCommitAcc`，避免重复排序。**`m_bPreparedForCommit` 把「整理」与「生成向量」这两件昂贵的事做成可复用的前置阶段**，复制路径 `PrepareAccForSave` 也靠它保证提交前状态一致。

### 整理：CleanupDuplicates 的取舍

`PreCommitAcc` 依次做 `CleanupDuplicates(iRowSize)`、`Sort()`、`CleanupHitDuplicates(m_dAccum)`。`CleanupDuplicates` 在 `m_uAccumDocs > 1` 时把每篇文档的 DocID 与下标装进 `AccumDocHits_t` 排序；若 `m_bReplace` 为真则「后写覆盖先写」把前面的行标 `INVALID_ROWID`，否则「先写胜出」把后面的标掉；随后重建行号映射 `dRowMap`、压缩 `m_dAccum` 里的 hit 行号、`RemoveColumnarDuplicates` 去列式重复、`SwapRows` 同步 docstore 与 embeddings，最后 `Resize` 各缓冲并更新 `m_uAccumDocs`。**去重规则由 `m_bReplace` 一开关决定，insert 与 replace 的语义差别就落在这一个判断上。**

### 提交：CommitReplayable 的分叉

`Commit` 建好 `pNewSeg` 后把 `m_dAccumKlist` 用 `UniqAsUnsigned` 排序去重，进入 `CommitReplayable(pNewSeg, dAccKlist, m_iAccumBytes, iKilled, sError)`。它先 `ScopedScheduler_c tSerialFiber{m_tWorkers.SerialChunkAccess()}` 进串行段，若有新段则 `m_tUnLockedSegments.Wait` 等段数降到 `MAX_SEGMENTS` 以下；然后 `BinlogCommit` 先落日志，再 `ApplyKillList(dAccKlist)` 应用删除，再把新段 `AdoptSegment` 挂进 `RtWriter_c::m_pNewRamSegs`。**先日志、再杀、后加，顺序写死在代码里**；`BinlogCommit` 失败直接返回 false，累加器不清空，留给上层重试或 `RollBack`。

### 回滚：RollBack 与 Cleanup 的分工

`RtIndex_c::RollBack(pAcc)` 只是 `BindAccum(pAcc)` 成功后 `pAcc->Cleanup()`。`Cleanup` 调 `CleanupPart()` 再置空归属：`m_pIndex = nullptr`、`m_pBlobWriter.reset()`、`m_uAccumDocs = 0`、`m_iAccumBytes = 0`、`m_dAccumKlist.Reset()`、`m_dCmd.Reset()`、`ResetUuidLeases()`。`CleanupPart` 更细：清行、清 blob、清列式 builder、清命中、清 docstore 与 embeddings、`ResetDict()`、`ResetRowID()`。**回滚不撤销已发布的段，只丢弃尚未交接的缓冲**——因为 `CommitReplayable` 之前索引段数组根本没被改过，回滚的成本就是清空几个向量。

## 一次操作里数据怎么变

以一次包含两条插入和一条删除的事务为例（表用 CRC 词典）：

1. **取累加器**：`CSphSessionAccum::GetAcc(pIndex, sError)` 发现会话还没有累加器，`BindAccum` 首次绑定：`SetIndex`、`SetupDict` 按 `GetDictFormat()` 设为 CRC，挂 UUID 注册表（若有）。
2. **第一条插入**：`AddDocument` 把 DocID 记进 `m_dAccumKlist`，行属性追加到 `m_dAccumRows`，10 个词命中追加到 `m_dAccum`，`m_dPerDocHitsCount` 记 10，`m_uAccumDocs` 变 1。
3. **第二条插入（同 DocID，REPLACE）**：`m_bReplace = true`，kill 列表里同 DocID 出现两次，行与命中继续追加，`m_uAccumDocs` 变 2。
4. **一条删除**：`DeleteDocument` 第三个 DocID 追加到 `m_dAccumKlist`，`ResetPreparedForCommit()` 把准备标记清掉。此时索引的段数组一点没动。
5. **COMMIT**：`PreCommitAcc` 先 `CleanupDuplicates` 按 DocID 排序，replace 模式下第一条被标 `INVALID_ROWID`，第二条胜出，命中行号重映射；`Sort()` 把 `m_dAccum` 按词、行、位置排序，`CleanupHitDuplicates` 去掉残余重复。
6. **构段**：`CreateSegment(pAcc, ...)` 用整理后的缓冲建出一个 `RtSegment_t`，`BuildSegmentInfixes` 补 infix，`CleanupPart()` 释放行与命中缓冲，`UniqAsUnsigned(m_dAccumKlist)` 把 kill 列表压成有序唯一集。
7. **提交**：`CommitReplayable` 进串行段、`BinlogCommit` 落日志、`ApplyKillList` 把 kill 列表作用到所有 RAM 段与磁盘 chunk、`AdoptSegment` 把新段加入 `m_pNewRamSegs`，更新统计，`StartMergeSegments` 通知合并 worker。
8. **收尾**：`Cleanup()` 清空全部缓冲与归属，`GrabLastWarning` 把累积告警交给会话。整条链路里只有第 5–7 步碰到了索引结构，前面都是往内存向量里追加。

<figure class="wiki-viz" data-viz="manticoresearch-rt-accum-commit-rollback" data-kind="flow-chart" data-title="CommitReplayable 提交或回滚的分叉" data-steps="6"></figure>

贯穿这八步的不变量是：**事务的可见变更只有提交期那一次，之前所有写入都是对 `RtAccum_t` 私有缓冲的追加。** 这让批量写入的合并收益与回滚的低成本同时成立。再看一个变体：如果整个事务只有删除没有插入，`m_uAccumDocs` 保持 0、`pNewSeg` 为 nullptr，`Commit` 会跳过 `CreateSegment`，直接把 `m_dAccumKlist` 交给 `CommitReplayable` 应用，统计里 `iNewDocs` 为 0、`iTotalKilled` 为实际删除数；`StartMergeSegments` 这次收到的是 `MergeSeg_e::KILLED` 而不是 `NEWSEG`。也就是说同一条提交链在「有段」与「纯删」两种情形下都能走通，区别只在于有没有 `AdoptSegment` 这一步。对运维来说，这意味着一次纯 DELETE 事务不会产生新的 RAM 段，只是把旧文档标记为死行，空间回收仍然留给后面的合并 worker。反过来，如果事务里既有插入又有删除，`AddDocument` 记入 kill 列表的 DocID 与 `DeleteDocument` 追加的 DocID 会混在一起，靠 `UniqAsUnsigned` 统一压成有序唯一集，避免同一次提交里重复杀同一篇文档。

## 关键取舍

**先攒后交 vs 逐条写段。** 攒起来需要额外的内存与一次整理排序，换来的是批内重复自动合并、只发布一次段、回滚只需清空缓冲。对实时索引的写入密集场景，这个取舍明显划算。

**kill 列表独立成流 vs 写入时立刻删。** 独立记录让「同事务内先删后写」能靠提交期排序统一裁决，代价是删除延迟到 `ApplyKillList` 才生效，期间查询仍能看到旧文档。Manticore 接受这个短暂延迟。

**CRC 与关键词词典共用一个累加器 vs 各写一套。** 共用靠 `m_eDictFormat` 与 `SetupDict` 的包装器切换，省掉重复代码，代价是绑定期多几道格式一致性检查（`schema` 变更、跨表混用都要挡）。

**复制命令合并成单条 vs 每写一条复制一次。** `AddCommand` 把连续 `RT_TRX` 合成一条，让整个事务在复制层原子化，代价是 `m_dCmd` 里要维护「最后一条」的语义。

## 边界与常见误解

- **以为写入时就在改 RAM 段，其实 `AddDocument` 只往 `RtAccum_t` 的私有向量里追加**：段数组在 `CommitReplayable` 之前完全未被触碰，`RollBack` 才能只靠 `Cleanup` 完成。
- **以为 `m_dAccum` 里的命中天然有序，其实它先是无序追加，靠 `PreCommitAcc` 里的 `Sort()` 与 `CleanupHitDuplicates()` 才变成可构段的有序序列**：跳过这两步直接构段会得到错误倒排。
- **以为 insert 与 replace 的去重一样，其实 `CleanupDuplicates` 按 `m_bReplace` 分叉**：replace 后写胜出，insert 先写胜出，差一个开关结果完全不同。
- **以为累加器能跨表复用，其实 `PrepareAccum` 一旦发现 `GetIndex()` 指向别的表就报「current txn is working with another table」**：会话级累加器绑定一张表，换表必须重开事务。
- **以为 schema 改了还能继续提交，其实 `PrepareAccum` 比 `GetSchemaHash()`、`Commit` 比 `GetIndexGeneration()`，两者任一变化都会拒绝**：ALTER 之后必须重启会话。
- **以为 `RollBack` 会撤销已发布的段，其实它只 `Cleanup()` 掉未交接的缓冲**：一旦 `AdoptSegment` 把新段挂进 `m_pNewRamSegs`，那部分已经可见，回滚管不到。
- **以为 `CommitReplayable` 是原子的，其实源码注释直言「whole change is *not* atomic, ACID is broken here」**：先 kill 后 add 之间有一个非原子窗口。
- **以为 `Cleanup` 会清掉词典本身，其实它只 `CleanupPart()` 里的 `ResetDict()` 重置 keyword 包装器与打包词，主词典由表持有**：累加器对词典是借用引用。

## 源码落点

缓冲字段与方法在 `src/accumulator.h` 的 `RtAccum_t` / `m_dAccum` / `m_dAccumRows` / `m_dAccumKlist` / `m_dBlobs` / `m_dPerDocHitsCount` / `m_dCmd` / `m_eDictFormat`；追加与整理在 `src/accumulator.cpp` 的 `AddDocument` / `CleanupDuplicates` / `SetupDict` / `ResetDict` / `CleanupPart` / `Cleanup` / `Sort`。绑定与提交在 `src/sphinxrt.cpp` 的 `PrepareAccum` / `BindAccum` / `PreCommit` / `Commit` / `PreCommitAcc` / `CreateSegment` / `CommitReplayable` / `RollBack` / `DeleteDocument` / `CleanupHitDuplicates`。词典格式枚举在 `src/indexsettings.h` 的 `DictFormat_e` / `CRC` / `KEYWORDS` / `KEYWORDS_V2`，复制命令枚举见 `src/accumulator.h` 的 `ReplCmd_e`。会话入口在 `src/searchd.cpp` 的 `GetAcc` / `RollBack` / `sphHandleMysqlInsert`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：实时索引](https://manual.manticoresearch.com/Creating_a_table/Real_time)
- [Manticore 官方手册：事务与 REPLACE](https://manual.manticoresearch.com/Data_creation_and_modification/Adding_documents_to_a_table/Adding_documents_to_a_real-time_table)

## 与主核 / AI 的关系

这一页对应「写缓冲区（write buffer）」这一通用模式：把一批变更先累积在私有结构里，整理一次再原子发布，既提升吞吐又让回滚变得廉价。对 agent 系统来说，一次工具调用往往会触发多次状态更新（写文档、更新倒排、记删除），如果每一步都立刻对外可见，失败时就会留下半成品；用一个累加器把整批变更攒到提交点，是比到处加 try/catch 更稳的做法。Manticore 的实践给出三条可借鉴的纪律：**写入期只追加、整理推迟到提交点**（把昂贵操作集中到一处）、**用独立的删除流把冲突裁决推迟**（同批内的相互覆盖统一排序解决）、**把词典格式等外部契约绑定进累加器**（格式不匹配在入口就拒绝，而不是写到一半才发现）。
