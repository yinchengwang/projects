---
project: manticoresearch
feature: index-attach-detach
title: 索引的 Attach 与 Detach：把整张表改名为目标表的一个磁盘 chunk，零数据重写完成迁移
page_type: feature
schema_version: 2
refs:
  - path: src/searchd.cpp
    symbols: [HandleMysqlAttach, STMT_ATTACH_INDEX, IsConfigless]
  - path: src/sphinxrt.cpp
    symbols: [AttachDiskIndexImpl, CanAttach, AttachDiskChunkMove, AttachRtIndex, AttachRtChunksExtCopy, AttachRtChunksNoExtCopy, AttachRtChunkExtCopy, AttachCopyExt, AttachSaveDiskChunk, PopDiskChunk, AttachSetSettings, IsSameAttrStorage, m_bFinallyUnlink, DiskAttachRes_e, ExtFiles_h]
  - path: src/sphinxrt.h
    symbols: [AttachArgs_t, DiskAttachRes_e, RtIndex_i]
  - path: src/sphinx.h
    symbols: [RenameEx, RenameResult_e, RE_OK, RE_FAIL, RE_FATAL]
  - path: src/indexsettings.h
    symbols: [IndexSettingsContainer_i, CopyExternalFiles]
  - path: src/indexfiles.h
    symbols: [RemoveOutdatedFiles]
---

# 索引的 Attach 与 Detach：把整张表改名为目标表的一个磁盘 chunk，零数据重写完成迁移

## 先讲个场景

你有一张离线构建好的 plain 表 `plain`，还有一张正在对外服务的实时表 `rt`。你想把 `plain` 的数据并进 `rt`，又不希望重新索引一遍几十 GB 的语料，也不希望服务停下来。Manticore 给出的动作是 `ATTACH TABLE plain TO TABLE rt`：它不是把文档一条条读出来再写进去，而是**把 plain 表的整族文件改名为 rt 表下一个新的磁盘 chunk，然后更新元数据**。官方手册直接说它「不改变任何表数据，本质上只是重命名文件并更新元数据，通常不到一秒完成」。这篇讲的就是这条链：daemon 的语句入口怎么把关，`RtIndex_c` 怎么在串行段里完成所有权转移，外部文件（stopwords、wordforms、exceptions、hitless、jieba 词典）在 configless 模式下怎么被复制或去重，以及「Detach」在这个体系里到底是什么——**源码里没有公开的 SQL DETACH 语句**， detach 的语义落在 `PopDiskChunk` 的摘除与 `m_bFinallyUnlink` 的生命周期控制上。把这一点说清楚，才不会把「Detach」想象成一条对等的反向命令。

## 一句话职责

`HandleMysqlAttach` 校验源表与目标表类型后，plain 源走 `AttachDiskIndexImpl`、RT 源走 `AttachRtIndex`；两者都在 `SerialChunkAccess` 串行段里把源表的磁盘 chunk 逐个 `RenameEx` 到目标表的新 chunk 编号，必要时 `CopyExternalFiles` 复制外部文件并用 `ExtFiles_h` 按哈希去重，最后 `SaveMeta` 并清查询缓存——整个过程零数据重写，失败时靠 `m_bFinallyUnlink` 把已摘下的 chunk 文件销毁回滚。

## 机制是什么

### 它解决什么

**第一，把「数据迁移」变成「文件改名」。** 磁盘索引是一族同前缀文件（`.sph` / `.spd` / `.spp` / `.spe` 等），RT 表的磁盘 chunk 用的也是同一套格式。`AttachDiskChunkMove` 里一行 `pIndex->RenameEx(GetFilename(iChunk))` 就把源表的文件族改名为目标表第 `iChunk` 号 chunk 的文件族，随后 `pIndex->SetName(...)`、`pIndex->m_iChunk = iChunk`、`pIndex->SetBinlog(false)`。**因为格式相同，不需要解析、重写、校验任何文档内容**，所以大表迁移也能在亚秒级完成——这是 attach 快得反直觉的根本原因。

**第二，处理「目标表非空」的冲突。** 如果目标 RT 表已有 RAM 段，`AttachDiskIndexImpl` 先 `SaveDiskChunk(true)` 把内存段刷成一个磁盘 chunk，让接下来的 attach 只面对磁盘段；然后 `pIndex->BuildDocList()` 取出将被挂入表的文档 ID 列表，`Uniq()` 去重，`ApplyKillList(dIndexDocs)` 把重复 ID 在目标表里标记为已删。手册的说法是「相同 ID 的文档会被 kill」。**这一步把 attach 从「追加」变成「带冲突解决的合并」**，代价是目标表已有数据的删除位图会被改动，收益是不需要逐文档去重比较。

**第三，把外部文件当作可去重的附属资源。** stopwords、wordforms、exceptions、hitless words、jieba 用户词典不随 chunk 文件改名，它们在 configless 模式下由 `IndexSettingsContainer_i::CopyExternalFiles` 复制到目标路径并带 chunk 后缀，再交给目标 chunk 的 tokenizer / dictionary。多个 chunk 往往引用同一份外部文件，逐个复制会浪费空间和时间，于是 `AttachRtChunkExtCopy` 先用 `BuildExtCacheEntry` 算出 `m_uHash`，在 `ExtFiles_h` 哈希缓存里查：命中就直接 `ApplyCachedExtSettings`，连复制都省掉；未命中才 `CollectExtSettings` → `CopyExternalFiles` → `ApplyExtSettings` → `StoreExtCacheEntry`。**这就是「部分文件被复用而非复制」的真实含义：复用的判断靠内容哈希，不是靠路径比较。**

<figure class="wiki-viz" data-viz="manticoresearch-attach-copy-ext-seq" data-kind="sequence-diagram" data-title="AttachCopyExt 外部文件复制的调用时序" data-steps="5"></figure>

### 它不解决什么

- **不是 SQL 级的反向命令。** daemon 只实现了 `STMT_ATTACH_INDEX` / `HandleMysqlAttach`，全仓没有对应的 detach 语句处理器；「detach」只作为内部所有权转移动作存在。
- **不支持集群表参与。** `HandleMysqlAttach` 里只要源或目标属于集群就报错「can not issue ATTACH」——复制模块尚未实现 attach 的 writeset。
- **不保证任意 schema 都能挂。** 目标非空时 `CanAttach` 要求 tokenizer 的 `GetSettingsFNV()`、dictionary 的 `GetSettingsFNV()` 相同，且 `GetMatchSchema().CompareTo(...)` 与 `IsSameAttrStorage(...)` 都通过，否则直接拒绝。
- **不复制普通索引文件。** 主索引文件走 `RenameEx` 转移所有权；只有外部文件在 configless 模式下走复制。
- **不重写 binlog。** `AttachDiskChunkMove` 里 `SetBinlog(false)`，源码注释里还留着 `FIXME? what about copying m_TID etc?`——attach 后的 TID / binlog 语义并不完整。
- **不做在线的增量同步。** attach 是一个瞬时切换，切换后新写入照常进入目标 RT 表，但不把源表的后续变更继续搬过来。

### 上下游是谁

- **上游**：MySQL 协议层解析 `ATTACH TABLE ... TO TABLE ... [WITH TRUNCATE]` 成 `STMT_ATTACH_INDEX`，`HandleMysqlAttach` 是唯一 SQL 入口；bulk_import 的最终阶段也调 `AttachDiskIndexWithMeta` / `AttachIndexerRtBulkChunk` 把构建好的 chunk 挂进目标表。
- **下游**：挂入后 `SaveMeta()` 重写 RT 表 meta、`QcacheClearByIndexId` 清两张表的查询缓存、`CheckStartAutoOptimize()` 让新 chunk 进入自动合并视野。
- **协作方**：`OptimizeGuard_c` 在 `AttachRtChunksExtCopy` / `AttachRtChunksNoExtCopy` 里同时冻结源表与目标表的 optimize，防止 chunk 被偷走的同时后台合并把它换掉。

## 数据结构长什么样

### AttachArgs_t 与两条分派路径

`AttachArgs_t` 是 RT 源 attach 的参数包：`m_pSrcIndex`（源 `RtIndex_i*`）、`m_bTruncate`、`m_bConfigless`、`m_bFatal` 四个字段，构造时只接收源指针。`HandleMysqlAttach` 按源表类型分流：plain 源拿写视图 `WIdx_c pPlainFrom`，调 `pTo->AttachDiskIndex(...)`；RT 源填好 `AttachArgs_t`（`m_bConfigless = IsConfigless()`），调 `pTo->AttachRtIndex(tArgs, sError)`。成功后从 `g_pLocalIndexes` 删除源表条目，`pServedFrom->ReleaseIdx()` 释放所有权；失败且 `m_bFatal` 为真也删除源表，因为此时它已经不再拥有完整的 chunk 集合。**三态返回 `DiskAttachRes_e`（NOT_ATTACHED / OK / META_FAILED）让「没挂上」「挂上了」「挂上了但 meta 写失败」成为可区分的结果。**

### RenameEx 的三态与 m_bFinallyUnlink

`RenameEx` 返回 `RenameResult_e`：`RE_OK` / `RE_FAIL` / `RE_FATAL`。`AttachDiskChunkMove` 对后两者都报「ATTACH failed, ...」，但 `RE_FATAL` 额外置 `bFatal = true`——注释写「not just failed, but also rollback wasn't success. Source index is damaged!」。`m_bFinallyUnlink` 是 chunk 对象上的一个布尔，语义是「销毁时删除索引文件」：`PopDiskChunk` 把源表的头一个 chunk 摘下后，调用方立刻把它置为 true，表示一旦失败就让析构把文件真删掉；只有整条链走通、chunk 被加入目标集合时才改回 false。**这对布尔与三态返回值共同构成 attach 的回滚协议：失败时不允许留下「源表少了 chunk、目标表又没收到」的中间态。**

### 外部文件缓存条目 ExtFiles_h

`ExternalFilesCacheEntry_t` 记录一份外部文件集合的指纹与路径：stopwords、wordforms、exceptions、hitless、jieba 路径各自拼成字符串，`m_uHash` 是它们的哈希。`ExtFiles_h` 是以 `m_uHash` 为键的开放寻址哈希表。`BuildExtCacheEntry` 从索引设置里抽出这些路径，`StoreExtCacheEntry` 把条目放进缓存，`ApplyCachedExtSettings` 把命中条目的路径重新灌进一个 `IndexSettingsContainer_i` 再 `ApplyExtSettings`。`InitExtCache` 在 attach 开始前先遍历目标表已有的磁盘 chunk，把它们的外部文件指纹预置进缓存——**这样新挂进来的 chunk 如果和已有 chunk 用同一份词典文件，就不会被重复复制。**

### chunk 编号与写视图

`m_tChunkID` 是 RT 表内部的 chunk 号分配器，`MakeChunkId(m_tRtChunks)` 扫描当前 chunk 集合给出下一个可用编号；attach 把源表改名成 `GetFilename(iChunk)`，就是把文件族对齐到这个编号上。`RtWriter()` 拿到的是 `RtWriter_c` 写视图，`CopyChunksTo(tNewSet)` 把现有 chunk 数组复制一份，再 `m_pNewDiskChunks->Add(...)` 把新 chunk 挂进这份副本——**整个过程是写时复制（copy-on-write）：读者仍持有旧集合，直到新集合被原子发布**。这也是为什么 attach 不需要停读：读侧看到的始终是某个完整版本的 chunk 集合，不会看到「改了一半」的文件族。

把这几种状态按转移顺序排一遍：源表是「一张独立 plain 表 / 一个独立 RT 表」→ `RenameEx` 后变成「目标表第 iChunk 号磁盘 chunk 的文件族」→ `RtWriter` 发布后变成「目标表 m_pNewDiskChunks 里的一个成员」。外部文件则是另一条独立的线：源路径 → 按 `m_uHash` 判定 → 要么直接复用缓存条目、要么复制到带 chunk 后缀的目标路径。两条线在 `ApplyExtSettings` 处汇合，共同构成目标表能正确检索这个新 chunk 的全部前提。**理解 attach 的关键，就是把「主文件改名」与「外部文件去重」这两条并行的状态转移分开看**：前者代价与数据量无关，后者代价只与不同外部文件数量有关。

<figure class="wiki-viz" data-viz="manticoresearch-attach-file-share" data-kind="graph-relate" data-title="源表与目标表的文件复用与改名关系" data-steps="1"></figure>

## 怎么实现的

### 第一步：SQL 入口的四道校验

`HandleMysqlAttach` 先 `sphCheckWeCanModify(tOut)` 确认实例可写；再比较 `sFrom` 与 `sTo`，相同就报「can not ATTACH table to itself」（历史 issue #168 就是自挂死锁）；然后 `GetServed` 两张表，源必须是 `PLAIN` 或 `RT`，目标必须是 `RT`；最后 `IsPartOfCluster` 检查两边，任一在集群里就拒绝。**四道校验全部在建对象之前完成**，失败不触碰任何文件。

### 第二步：plain 源的 AttachDiskIndexImpl

进入函数即 `ScopedScheduler_c tSerialFiber(m_tWorkers.SerialChunkAccess())` 与 `TRACE_SCHED("rt", "AttachDiskIndex")`，注释明确说「从这一行起我们工作在索引简单调度器里，不需要再关心锁与访问顺序」。`bTruncate` 为真时先 `Truncate(sError, TRUNCATE)`；`CanAttach` 校验通过后，若 RAM 段非空就 `SaveDiskChunk(true)` 刷盘；然后 `AttachDiskChunkMove(pIndex, bFatal, sError)` 完成实际转移。

### 第三步：chunk 的所有权转移

`AttachDiskChunkMove` 里先根据目标是否非空决定文档列表：非空则 `BuildDocList()` + `Uniq()`，空则直接 `GetCount()`。接着 `iChunk = m_tChunkID.MakeChunkId(m_tRtChunks)` 分配新编号，`pIndex->RenameEx(GetFilename(iChunk))` 改名，`ApplyKillList(dIndexDocs)` 置死重复 ID，累加 `m_tStats.m_iTotalBytes` 与 `m_iTotalDocuments`（活文档减去被 kill 数），最后 `SetName`、`SetBinlog(false)`、`m_iChunk = iChunk`。**改名失败时 RE_FATAL 表示连回滚都没成功，源表被视为已损坏。**

### 第四步：发布新集合与收尾

回到 `AttachDiskIndexImpl`，`RtWriter()` 拿写视图、`CopyChunksTo(tNewSet)` 复制现有 chunk 数组、`m_pNewDiskChunks->Add(DiskChunk_c::make(pIndex))` 把新 chunk 挂进去。若 `bKeepDefinition` 为假，则 `AttachSetSettings(pIndex)` 把 schema / tokenizer / dictionary 从源表拷到目标表并 `PostSetup()`。最后 `SaveMeta()` 重写 meta——**meta 写失败会让整次 attach 返回 `META_FAILED`，即便 chunk 已经挂上了**，这是三态返回存在的理由。

### 第五步：RT 源的两条分支

`AttachRtIndex` 同样先串行段、`CanAttach(..., !bConfigless, sError)`、必要时先刷目标 RAM 段，再 `pSrcRtIndex->AttachSaveDiskChunk()` 把源表 RAM 段刷盘。之后按 `bConfigless` 分流：真则 `AttachRtChunksExtCopy`，假则 `AttachRtChunksNoExtCopy`。两条分支末尾都 `AttachSetSettings`、`PostSetup`、`m_iTID = Max(m_iTID, pSrcRtIndex->m_iTID)`、两边 `SaveMeta()`、清缓存。

### 第六步：逐个摘除与 choose-copy

`AttachRtChunksNoExtCopy` 用 `for(;;)` 循环 `pSrcRtIndex->PopDiskChunk()`，摘不到就退出；每个 chunk 置 `m_bFinallyUnlink = true` 后 `AttachDiskChunkMove`，成功后收进 `dOthers`。`AttachRtChunksExtCopy` 多两步：先 `InitExtCache` 预置目标已有 chunk 的外部文件指纹；每个 chunk 转移后调 `AttachRtChunkExtCopy`，再 `UpgradeDocidLookup` 与 `RewriteHeader`——注释解释「重写的头携带固定的格式版本，必须先把 docid lookup 同步过来（#4852）」。循环结束把 `dOthers` 里每个 chunk 的 `m_bFinallyUnlink` 改回 false 并加入目标集合。

### 第七步：外部文件的哈希去重

`AttachRtChunkExtCopy` 先 `BuildExtCacheEntry` 得到源 chunk 的 `m_uHash`，`hExtCache.Find` 命中就 `ApplyCachedExtSettings` 直接重建 tokenizer / dictionary；未命中才 `CollectExtSettings` → `CopyExternalFiles(sDstPath, iChunk)` → `ApplyExtSettings` → `ResetCleanup()` → `StoreExtCacheEntry`。`AttachCopyExt`（plain 源 configless 场景）走同一套 `AttachRtChunkExtCopy`，只是没有逐 chunk 循环，并在末尾断言 wordforms 数量与 wordforms 文件信息数量一致。**同一份 stopwords 被十个 chunk 引用时只复制一次，省下的不只是磁盘空间，还有十次 tokenizer 重建的开销。**

<figure class="wiki-viz" data-viz="manticoresearch-attach-state-diff" data-kind="state-diff" data-title="attach 前后目标表指向的 chunk 集合" data-steps="4"></figure>

## 一次操作里数据怎么变

以 `ATTACH TABLE plain TO TABLE rt` 且 `rt` 当前有一个 RAM 段、两个磁盘 chunk 为例：

1. **校验**：`HandleMysqlAttach` 确认 `plain` 是 plain 表、`rt` 是 RT 表、两者都不在集群、不是自挂。
2. **串行段**：`AttachDiskIndexImpl` 进入 `SerialChunkAccess`，不开 truncate。
3. **兼容检查**：目标非空，`CanAttach` 比对 tokenizer FNV、dictionary FNV、`CompareTo` 与 `IsSameAttrStorage` 全部一致。
4. **刷 RAM 段**：`SaveDiskChunk(true)` 把 `rt` 的 RAM 段落成一个磁盘 chunk，此时目标表变成三个磁盘 chunk。
5. **分配编号并改名**：`MakeChunkId` 给出编号 3，`plain` 的文件族被 `RenameEx` 改名为目标表第 3 号 chunk 的文件族，`plain` 这个名字从 `g_pLocalIndexes` 移除。
6. **冲突解决**：`BuildDocList()` 取出 plain 文档的 docid，`ApplyKillList` 把目标表中同 ID 的旧文档置死，`m_tStats` 按「plain 活文档数 − 被 kill 数」增加。
7. **发布与收尾**：`m_pNewDiskChunks->Add(pIndex)` 把新 chunk 挂进目标集合，`AttachSetSettings` 复制 schema 与词典，`SaveMeta()` 写回 meta，清两张表的查询缓存，`CheckStartAutoOptimize()` 让新 chunk 参与合并评估。

贯穿这七步的不变量是：**磁盘 chunk 的格式在源与目标之间完全相同，所以迁移的代价与文档数无关**。变体也值得注意：若 attach 的是一张 RT 源表且处于 configless 模式，则第 5 步之前还会走 `AttachRtChunksExtCopy`——源表的每个磁盘 chunk 被逐个 `PopDiskChunk`，外部文件按哈希决定是否复制，复制后用 `UpgradeDocidLookup` 与 `RewriteHeader` 把格式版本对齐。若中途某个 chunk 失败，`m_bFinallyUnlink` 仍为 true，已摘下的 chunk 会被销毁，源表因为已经少了 chunk 而被标记为 `m_bFatal`。**这个「宁可删掉已摘下 chunk 也不留半挂状态」的选择，是 attach 正确性最关键的纪律。** 再看 plain 源在 configless 模式下的变体：它没有逐 chunk 循环，单次 `AttachCopyExt` 完成后还会断言 `m_dWordforms` 的长度与 wordforms 文件信息长度一致——这是把「词典条目数」与「实际文件数」绑在一起的检查，避免挂进来的 chunk 引用不存在的 wordforms 文件。而 `AttachRtIndex` 的收尾里 `m_iTID = Max(m_iTID, pSrcRtIndex->m_iTID)` 把两张表的最大事务号取大，保证目标表不会回退到源表之前的 TID。八个步骤（configless 下多一步外部文件复制）走完，目标表对外服务看到的是一个连续的 chunk 集合，查询路径没有增加任何分支——**迁移的复杂度全部被压缩到这一次的写操作里**。

## 关键取舍

**改文件族 vs 重写数据。** attach 选择 `RenameEx`，代价是源表与目标表必须在同一文件系统命名空间可见、格式版本兼容；收益是大表迁移几乎瞬时完成。这是「格式相同就用操作系统原语搬运」的典型。

**kill-list 合并 vs 拒绝重复。** attach 遇到同 ID 文档不是报错，而是 `ApplyKillList` 把旧文档置死，代价是目标表留下死行要靠后续 optimize 回收；收益是运维不必先清空目标表。

**外部文件哈希去重 vs 无条件复制。** `ExtFiles_h` 多一层哈希查找，代价是几行缓存代码；收益是同一份词典在多个 chunk 间只复制一次，也只重建一次 tokenizer / dictionary。

**Detach 内化 vs 暴露为命令。** 源码不提供 SQL DETACH，只把摘除能力放在 `PopDiskChunk` 与 `m_bFinallyUnlink` 里，代价是用户不能直接做「反向 attach」；收益是避免把所有权转移的中间态暴露给外部命令，减少一类难排查的半挂故障。

## 边界与常见误解

- **以为 ATTACH 会逐条搬文档，其实只 `RenameEx` 改文件名**：主索引文件零拷贝，只有 configless 模式下的外部文件会被 `CopyExternalFiles` 复制。
- **以为存在反向的 DETACH TABLE 命令，其实 daemon 只实现 `STMT_ATTACH_INDEX`**：`PopDiskChunk` 是内部摘除动作，不是 SQL 语句。
- **以为任意两张表都能 attach，其实目标非空时 tokenizer / dictionary 的 `GetSettingsFNV()` 与 schema 都必须一致**：`CanAttach` 会把不一致挡在改文件之前。
- **以为集群表也能 attach，其实 `HandleMysqlAttach` 对源或目标在集群中的情况直接报错**：复制模块还没实现 attach 的 writeset。
- **以为 `RenameEx` 失败就是普通失败，其实 `RE_FATAL` 表示源表已损坏**：此时 `bFatal` 会把源表从 `g_pLocalIndexes` 删除。
- **以为 attach 完成后 meta 一定写好了，其实 `SaveMeta()` 失败会返回 `META_FAILED`**：chunk 已挂上但状态需要后续修复。
- **以为外部文件每次都复制，其实 `ExtFiles_h` 命中时走 `ApplyCachedExtSettings` 直接复用**：`InitExtCache` 还会预先把目标已有 chunk 的外部文件指纹放进缓存。
- **以为 attach 会同步 binlog，其实 `SetBinlog(false)` 明确关掉了 chunk 的 binlog**：源码里还留着 `FIXME?` 注释说明 TID 与 binlog 语义并不完整。
- **以为 attach 期间 optimize 照常跑，其实 `OptimizeGuard_c` 冻结了源与目标的 optimize**：防止 chunk 被摘走的同时被后台合并替换掉。
- **以为源表文件被原样留下，其实它已被改名成目标表的 chunk**：源表名从 `g_pLocalIndexes` 删除，plain 源只能通过下一次重建恢复；RT 源则变成空表。
- **以为 `m_bConfigless` 为假时外部文件也要复制，其实此时走 `AttachRtChunksNoExtCopy`**：只在 configless 模式下才做外部文件的复制与去重。
- **以为 `m_tChunkID` 会复用已删 chunk 的编号，其实 `MakeChunkId` 为本次 attach 分配新编号**：新 chunk 以目标表的新编号命名，避免与现有 chunk 冲突。

## 源码落点

SQL 入口在 `src/searchd.cpp` 的 `HandleMysqlAttach` / `STMT_ATTACH_INDEX` / `IsConfigless`。plain 与 RT 两条挂在 `src/sphinxrt.cpp` 的 `AttachDiskIndexImpl` / `AttachRtIndex` / `AttachDiskChunkMove` / `AttachSaveDiskChunk` / `PopDiskChunk`，兼容检查在 `CanAttach` / `IsSameAttrStorage`，三态返回在 `src/sphinxrt.h` 的 `DiskAttachRes_e` 与 `AttachArgs_t`。改名三态在 `src/sphinx.h` 的 `RenameEx` / `RenameResult_e` / `RE_OK` / `RE_FAIL` / `RE_FATAL`。外部文件的复制与去重在 `src/sphinxrt.cpp` 的 `AttachRtChunksExtCopy` / `AttachRtChunksNoExtCopy` / `AttachRtChunkExtCopy` / `AttachCopyExt` / `BuildExtCacheEntry` / `ApplyCachedExtSettings` / `ExtFiles_h`，容器接口在 `src/indexsettings.h` 的 `IndexSettingsContainer_i` / `CopyExternalFiles`，过期文件清理在 `src/indexfiles.h` 的 `RemoveOutdatedFiles`。

## 参考

- [Manticore 官方手册：ATTACH TABLE](https://manual.manticoresearch.com/Data_creation_and_modification/Adding_data_from_external_storages/Adding_data_to_tables/Attaching_one_table_to_another)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：RT 表结构](https://manual.manticoresearch.com/Securing_and_compacting_a_table/RT_table_structure)

## 与主核 / AI 的关系

这一页对应「用操作系统原语完成状态切换」这一通用模式：当两份数据在格式上已经一致时，迁移的最优解不是读取重写，而是改指针或改文件名。对 agent 系统来说，把一批产物从暂存区「发布」到正式区时，如果格式已经对齐，rename 目录比逐个复制文件快得多，也更容易做成原子操作。Manticore 给出三条可借鉴的纪律：**格式一致就交给 rename**（代价是文件系统边界与版本兼容，收益是与数据量无关的切换时间）、**冲突用标记而非拒绝**（kill-list 置死重复 ID，把清理推迟到后台合并）、**所有权转移要有显式的失败语义**（`m_bFinallyUnlink` + `DiskAttachRes_e` 三态，宁可删除已摘下部分也不留半挂状态）。同时也要注意它的边界：外部依赖靠哈希去重、binlog 语义不完整、集群尚未接入——**一个看起来「瞬时完成」的操作，正确性其实压在几处生命周期标志与前置校验上。**
