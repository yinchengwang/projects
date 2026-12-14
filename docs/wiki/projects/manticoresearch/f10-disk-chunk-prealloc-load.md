---
project: manticoresearch
feature: disk-chunk-prealloc-load
title: 磁盘 chunk 的预分配与加载：启动时逐个校验文件句柄，让首条查询不再做昂贵检查
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.cpp
    symbols: [Prealloc, PreallocDiskChunks, PreallocDiskChunk, LoadMeta, LoadMetaImpl, LoadMetaJson, LoadMetaLegacy, LoadRamChunk, m_bPreallocPassedOk, m_dChunkNames, RtIndex_c, DiskChunk_c, META_VERSION, LOAD_E]
  - path: src/sphinx.cpp
    symbols: [CSphIndex_VLN, Prealloc, PreallocWordlist, PreallocAttributes, PreallocDocidLookup, PreallocKilllist, PreallocDocstore, PreallocSkiplist, SpawnReaders, m_bPassedAlloc, m_bPassedRead]
  - path: src/sphinx.h
    symbols: [CSphIndex, Prealloc]
  - path: src/sphinxrt.h
    symbols: [RtIndex_i, RtSegment_t]
  - path: src/indexfiles.h
    symbols: [SPH_EXT_SPH, SPH_EXT_SPD, SPH_EXT_SPP, SPH_EXT_SPE]
---

# 磁盘 chunk 的预分配与加载：启动时逐个校验文件句柄，让首条查询不再做昂贵检查

## 先讲个场景

你有一张实时索引，已经刷出几十个磁盘 chunk，每个 chunk 又拆成 `.sph` 头、`.spd` 文档列表、`.spp` 词表、`.spe` 跳过表、属性、kill-list、docstore、列存等多份文件。daemon 重启时，如果等到第一条查询打到某个 chunk 才去打开文件、读头、校验版本、建映射，那么这条查询会突然慢上几百毫秒——它承担了本该在启动期做完的全部初始化。更糟的是，如果某个 chunk 的文件在新版本二进制下已经不兼容，错误会在用户查询时才炸出来，而不是在启动时就明确报「这份 meta 是 v.12，二进制是 v.25」。Manticore 的做法是「启动即预分配」：`RtIndex_c::Prealloc` 在表加载路径上先拿锁、读 meta 判版本，再 `PreallocDiskChunks` 遍历所有 chunk 名字逐个 `PreallocDiskChunk`，后者调底层 `CSphIndex_VLN::Prealloc` 打开头、校验数据文件、建好所有 reader 与映射，最后才 `LoadRamChunk` 把内存段读回来。这一页讲的就是这条「启动时把文件句柄与版本校验全部备好」的链路，以及它怎样把首查延迟降到最低。

## 一句话职责

`RtIndex_c::Prealloc` 在启动时加锁读 meta、判 `META_VERSION` 与 infix 重建标志，经 `PreallocDiskChunks` 逐段调 `PreallocDiskChunk` 与 `CSphIndex_VLN::Prealloc` 打开并校验所有数据文件、建好 reader 与映射，再 `LoadRamChunk` 载入内存段，使服务进入可用状态前全部文件句柄与版本校验已完成。

## 机制是什么

### 它解决什么

**第一，把「文件打开与校验」从查询路径移到启动路径。** `CSphIndex_VLN::Prealloc` 先 `Dealloc()` 清旧状态，`LoadHeaderJson(GetFilename(SPH_EXT_SPH), ...)` 读 `.sph` 头（解析失败再退回 `LoadHeaderLegacy`），然后逐个 `sphIsReadable` 确认 `.spd` / `.spp` / `.spe` 可读，`SpawnReaders()` 建读器，再依次 `PreallocWordlist` / `PreallocAttributes` / `PreallocDocidLookup` / `PreallocKilllist` / `PreallocHistograms` / `PreallocDocstore` / `PreallocColumnar` / `PreallocKNN` / `PreallocSkiplist` / `PreallocSecondaryIndex`。**十项预分配把每个子系统的文件句柄、映射与长度都提前备好**，最后置 `m_bPassedAlloc = true`。查询侧只需 `Preread()` 做一次映射预热，不再做格式解析与可读性检查。

**第二，逐段校验 schema，防止新旧格式混装。** `PreallocDiskChunks` 里 `ARRAY_FOREACH(iName, m_dChunkNames)` 遍历每个 chunk 编号，`GetFilename(iChunkIndex)` 得到路径，`PreallocDiskChunk` 造出 `DiskChunk_c`，然后 `m_tSchema.CompareTo(pIndex->GetMatchSchema(), m_sLastError, true, true)` 断言磁盘 chunk 的对外 match schema 与当前内部 schema 完全一致，不一致直接返回 false。**这一步把「某个 chunk 是旧 schema、其他是新 schema」的混装挡在启动期**，避免查询时才在字段定位上出错。

**第三，把版本差异变成显式的兼容动作。** `LoadMetaLegacy` 读 `uVersion`，检查 `uVersion==0 || uVersion>META_VERSION`（RT 的 `META_VERSION = 25`），以及 `uVersion < 14` 时直接拒绝并提示用 `index_converter` 转换；再从 meta 里读 `iBloomKeyLen` 与 `iBloomHashesCount`，与常量 `BLOOM_PER_ENTRY_VALS_COUNT` / `BLOOM_HASHES_COUNT` 比较，不等就置 `bRebuildInfixes = true` 并记一条告警。**老版本的 infix bloom 定义不匹配不会让表打不开，而是走「重建 infix」这条显式兼容路径**，在 `LoadRamChunk` 里用 `BuildSegmentInfixes` 补建。

<figure class="wiki-viz" data-viz="manticoresearch-disk-prealloc-steps" data-kind="step-machine" data-title="Prealloc 遍历 chunk 文件的过程" data-steps="5"></figure>

### 它不解决什么

- **不重写老格式文件。** 低于 v.14 的 meta 被拒并建议 `index_converter`；`bRebuildInfixes` 只重建内存 infix，不改磁盘字节。
- **不替代 binlog 回放。** `LoadRamChunk` 载入的是上次刷盘的 RAM 段，未落盘的事务由 binlog 回放补齐（见 f06）。
- **不在 Prealloc 里做 `Preread()`。** 预分配只建好 reader 与映射结构，真正的页预热是独立的 `Preread()`，由 `m_bPassedAlloc` 守卫、`m_bPassedRead` 去重。
- **不做分布式协调。** 这是单表启动路径，集群层面的 SST 与序号同步属于复制模块。
- **不保证零失败。** 任一 chunk 打不开、schema 不符、库缺失（columnar / KNN）都会让 `Prealloc` 返回 false，表加载失败。

### 上下游是谁

- **上游**：daemon 的 `PreallocNewIndex` / 表加载路径调 `RtIndex_c::Prealloc`；配置重载时新表也走这条入口。
- **下游**：`PreallocDiskChunks` 把 `DiskChunk_c` 加进 `RtWriter_c::m_pNewDiskChunks` 并累加磁盘字段长度；`LoadRamChunk` 把 RAM 段加进 `m_pNewRamSegs`；字段长度汇总为 `m_dFieldLens[i] = m_dFieldLensDisk[i] + m_dFieldLensRam[i]`。
- **协作方**：`m_tWorkers.InitWorkers()` 与 `ScopedScheduler_c tSerialFiber(m_tWorkers.SerialChunkAccess())` 把加载收进串行段；`LoadEmbeddingModels` 加载向量模型；`m_iSavedTID = m_iTID` 与 `m_tmSaved = sphMicroTimer()` 设定定时保存基线。

## 数据结构长什么样

### 锁文件、meta 与 chunk 名表

`Prealloc` 开头用 `GetFilename("lock")` 得到锁路径，`::open(sLock, SPH_O_NEW, 0644)` 打开，`sphLockEx(m_iLockFD, false)` 加排他锁——注释写「locking uber alles」，RT 后端必须多线程安全，这里直接加锁且不走 fork 的 Lock/Unlock。`DWORD uVersion = 0` 与 `bool bRebuildInfixes = false` 是 meta 解析的输出参数；`m_dChunkNames` 是 `CSphVector<int>` 维护的 chunk 编号表，`PreallocDiskChunks` 遍历它、结束时 `m_dChunkNames.Reset(0)` 清空。**锁文件保证同一张表不会被两个进程同时预分配，chunk 名表则把「有哪些磁盘段」变成可遍历的清单**。

### LOAD_E 三态与 META_VERSION

`LOAD_E` 枚举 `Ok_e` / `ParseError_e` / `GeneralError_e`：`ParseError_e` 表示格式不匹配（JSON 解析失败可退回 legacy），`GeneralError_e` 表示版本或内容真的有问题。`LoadMetaImpl` 的回退逻辑是「先 `LoadMetaJson`，若 `ParseError_e` 就 `sphInfo("Index meta format is not json...")` 再 `LoadMetaLegacy`；若 legacy 仍 `ParseError_e` 则警告并返回 false；`GeneralError_e` 同样返回 false」。RT 的 `META_VERSION = 25`（注释「next should be 26」）定义在哪一侧由 `src/sphinxrt.h` 的类内常量给出，indextool 与 index_converter 各有自己的 `META_VERSION`，不要混为一谈。**三态让「格式不同」与「版本非法」走不同分支**，是兼容旧格式的关键。

### DiskChunk_c 与 CSphIndex_VLN 的预分配状态

`DiskChunk_c::make(PreallocDiskChunk(...))` 把一个 `std::unique_ptr<CSphIndex>` 包装成带引用计数的 chunk 句柄；`PreallocDiskChunk` 用 `sphCreateIndexPhrase` 造具体索引对象，设置 `m_iExpansionLimit`、`SetMutableSettings`、`SetGlobalIDFPath`、`SetBinlog(false)`、`m_iChunk = iChunk`，最后调 `pDiskChunk->Prealloc(m_bPathStripped, pFilenameBuilder, dWarnings)`。底层 `CSphIndex_VLN` 用 `m_bPassedAlloc` / `m_bPassedRead` 两个布尔把「预分配完成」与「已预热」分开；`Prealloc()` 成功后 `m_bPassedAlloc = true`，`Preread()` 检查该断言再置 `m_bPassedRead = true`。**两级状态把昂贵动作切成两段**：结构准备在启动期，页预热在随后按需触发。

把启动期状态按阶段排一遍：加锁读 meta 得到版本与 infix 标志 → 载入可变设置与全局 IDF 路径 → 检查 columnar / KNN 库是否可用 → 串行段内逐 chunk 预分配并校验 schema → 载入 RAM 段并按需重建 infix → 汇总字段长度、加载 embedding 模型、设定保存基线、修正文档计数。**核心不变量是：表对外提供服务之前，所有磁盘 chunk 的文件句柄都已打开、版本已校验、schema 已比对，查询路径不再做这些事。** 这几种状态之间的边界很清晰：`m_dChunkNames` 只是「待办编号表」，`m_pNewDiskChunks` 才是「已就绪对象集合」；`m_bPassedAlloc` 表示结构层已备齐，但 `m_bPassedRead` 仍为 false 表示页还没预热；`m_bPreallocPassedOk` 记录 RAM 段是否成功载入，供后续刷盘与恢复逻辑判断表是否处于健康状态。把「编号表 → 对象集合」「结构就绪 → 数据预热」这两组转换分清楚，就能理解为什么加载路径要分成 Prealloc 与 Preread 两个入口，而不是一个大函数做完所有事。对运维而言，这也意味着启动日志里「Prealloc」打点与「Preread」打点是两个不同的阶段，分别对应不同的耗时来源：前者慢通常是 chunk 数量多或文件 IO 慢，后者慢通常是内存映射与页错误多。

## 怎么实现的

### 第一步：加锁与 meta 解析

`RtIndex_c::Prealloc` 先 `m_bPreallocPassedOk = false`，打开锁文件并 `sphLockEx`，失败则报「failed to lock ...」并返回 false（debug check 模式下允许锁失败继续）。接着 `LoadMeta(pFilenameBuilder, bStripPath, uVersion, bRebuildInfixes, dWarnings)`。`LoadMeta` 在 `LoadMetaImpl` 失败时会检查环境变量 `dump_corrupt_meta`：设置了就把损坏的 meta 拷到指定路径再返回 false，方便离线取证。**锁 + meta 解析构成启动期第一道门**，版本或格式不对在这里就明确报错。

### 第二步：可变设置与依赖库检查

从 `GetFilename(SPH_EXT_SETTINGS)` 读 `m_tMutableSettings`，先把 `m_iMemLimit` 设为 `m_iRtMemLimit` 以避免默认值覆盖 meta 里的值，再 `Load(...)` 并 `SetMemLimit`；若 `IsSet(MutableName_e::GLOBAL_IDF)` 就取 `m_sGlobalIDFPath`。随后检查：schema 有列存属性但 `IsColumnarLibLoaded()` 为假、或有 KNN 属性但 `IsKNNLibLoaded()` 为假，都直接报「failed to load table ... without ... library」返回 false。**这一步把「设置与库依赖是否齐全」在启动期问清楚**，不留给查询时崩溃。

### 第三步：debug check 的旁路

若 `m_bDebugCheck` 为真，直接 `m_bPreallocPassedOk = LoadRamChunk(uVersion, bRebuildInfixes, false)` 并返回，不启动 worker、不遍历磁盘 chunk。这是 testrt 等离线检查用的路径：**只验证 RAM 段能否载入，跳过磁盘部分**，让诊断工具跑得更快。

### 第四步：进入串行段遍历 chunk

正常路径先 `m_tWorkers.InitWorkers()`，再 `ScopedScheduler_c tSerialFiber(m_tWorkers.SerialChunkAccess())` 与 `TRACE_SCHED("rt", "Prealloc")`。然后 `PreallocDiskChunks(pFilenameBuilder, dWarnings)`。`RtWriter()` 拿写视图，`tWriter.InitDiskChunks(RtWriter_c::empty)` 准备空的新 chunk 数组；`ARRAY_FOREACH(iName, m_dChunkNames)` 逐个 `GetFilename(iChunkIndex)` 得到文件名。`PreallocDiskChunk` 造 chunk 并调底层 `Prealloc`，成功后 `m_tSchema.CompareTo(pIndex->GetMatchSchema(), m_sLastError, true, true)` 比对 schema，通过才 `tWriter.m_pNewDiskChunks->Add(pChunk)`；有字段长度属性时累加 `m_dFieldLensDisk[i] += pLens[i]`。最后 `m_dChunkNames.Reset(0)`。**一处失败整表失败，绝不带着半预分配的 chunk 集合继续启动**。

<figure class="wiki-viz" data-viz="manticoresearch-disk-prealloc-flow" data-kind="flow-chart" data-title="LoadMetaImpl 的版本与 infix 重建分支" data-steps="5"></figure>

### 第五步：底层逐个打开子系统

`CSphIndex_VLN::Prealloc` 的顺序是硬编码的：`Dealloc()` → `LoadHeaderJson(.sph)`（失败退 `LoadHeaderLegacy`）→ `m_bIsEmpty = !m_iDocinfo` → 检查 `.spd`/`.spp`/`.spe` 可读 → `SpawnReaders()` → 逐个调用 `PreallocWordlist` / `PreallocAttributes` 等十个预分配函数 → `m_bPassedAlloc = true`。**先头、再数据文件可读性、再 reader、最后各子系统**，每一步失败都直接返回 false。这里的 `LoadHeaderJson` / `LoadHeaderLegacy` 与 meta 那一层是两套独立的文件（`.sph` vs `.meta`），各自做 JSON/二进制双格式兼容。

### 第六步：版本判据与 infix 重建标志

`LoadMetaLegacy` 里 `uVersion = rdMeta.GetDword()` 后连续三道检查：`uVersion==0 || uVersion>META_VERSION` 报「is v.X, binary is v.25」；`uVersion < 14` 报「prior to v.14 are no longer supported (use index_converter tool)」；再读 `m_iWordsCheckpoint` 与 `m_iMaxCodepointLength`，接着两个 `GetByte()` 得 `iBloomKeyLen` / `iBloomHashesCount`。`bRebuildInfixes = (iBloomKeyLen != BLOOM_PER_ENTRY_VALS_COUNT || iBloomHashesCount != BLOOM_HASHES_COUNT)`，为真则记一条「infix definition changed ... rebuilding...」告警。`LoadMetaJson` 做同样的 bloom 比较。**版本检查决定是否允许打开，infix 标志决定打开后要不要补建索引**，两者分工明确。

### 第七步：载入 RAM 段并补建 infix

`m_bPreallocPassedOk = LoadRamChunk(uVersion, bRebuildInfixes)`。RAM chunk 按段逐个读，`uVersion>=19` 时读列存标记并 `CreateColumnarRT`；`LoadVector` 读 infix checkpoint 后，若 `bRebuildInfixes` 就 `BuildSegmentInfixes(pSeg, bHasMorphology, GetDictFormat(), m_tSettings.m_iMinInfixLen, m_iWordsCheckpoint, m_iMaxCodepointLength>1, m_tSettings.m_eHitless)`，再 `BuildDocID2RowIDMap` 与 `CheckSegmentConsistency`。**跨版本兼容的最终落点是把旧 infix 在新参数下重建一遍**，而不是拒绝加载整个 RAM 段。

### 第八步：收尾与计数修正

`ARRAY_FOREACH(i, m_dFieldLens)` 汇总 `m_dFieldLensDisk[i] + m_dFieldLensRam[i]`；`LoadEmbeddingModels(m_sLastError)` 加载向量模型；`m_iSavedTID = m_iTID`、`m_tmSaved = sphMicroTimer()` 设定定时保存基线。最后 `iCount = GetCount()`，若 `m_tStats.m_iTotalDocuments != iCount` 就记一条「Detected wrong count of indexed documents: X in meta vs Y actually」告警并把统计改成实际数——注释解释原因是删除后未刷盘就退出，kill-map 是 mmap 且非事务，回放 binlog 也检测为已删。**这一步把 meta 的陈旧统计在启动期纠正**，避免后续优化与报表基于错误计数。

## 一次操作里数据怎么变

以一张已有 3 个磁盘 chunk、1 个待刷 RAM 段的表在 daemon 重启后加载为例：

1. **加锁**：`RtIndex_c::Prealloc` 打开 `.lock` 并 `sphLockEx`，确认没有其他进程在预分配同一张表。
2. **读 meta**：`LoadMetaImpl` 先试 `LoadMetaJson`，这份 meta 是老二进制格式，解析失败退回 `LoadMetaLegacy`，读出 `uVersion = 22`（≤25 且 ≥14，通过）、`bRebuildInfixes = true`（bloom 参数变了），记一条告警。
3. **设置与库**：载入 `SPH_EXT_SETTINGS` 的可变设置、全局 IDF 路径；schema 有列存属性，确认 `IsColumnarLibLoaded()` 为真。
4. **串行段**：`InitWorkers` 后拿 `SerialChunkAccess`，`TRACE_SCHED("rt", "Prealloc")` 打点。
5. **逐段预分配**：`PreallocDiskChunks` 遍历 `m_dChunkNames` 的 3 个编号；第一个 chunk 经 `PreallocDiskChunk` → `sphCreateIndexPhrase` → `CSphIndex_VLN::Prealloc`，读 `.sph` 头、确认 `.spd/.spp/.spe` 可读、`SpawnReaders`、`PreallocWordlist` 等十个预分配函数，schema 比对通过，加入 `m_pNewDiskChunks`，累加磁盘字段长度；另外两段同样处理。
6. **RAM 段**：`LoadRamChunk(22, true)` 读出那 1 个 RAM 段，因 `bRebuildInfixes` 为真调 `BuildSegmentInfixes` 补建 infix，再 `BuildDocID2RowIDMap`、`CheckSegmentConsistency`，加入 `m_pNewRamSegs`。
7. **收尾**：汇总字段长度、加载 embedding 模型、`m_iSavedTID = m_iTID`；`GetCount()` 与 meta 计数不一致时记告警并修正。
8. **对外服务**：此时 3 个 chunk 的文件句柄、reader、映射与 schema 校验都已备好，首条查询进来只需走 `Preread()` 的映射预热，不再做文件打开与格式检查，首查延迟显著降低。

<figure class="wiki-viz" data-viz="manticoresearch-disk-prealloc-state" data-kind="state-diff" data-title="预分配前后文件句柄状态的对照" data-steps="4"></figure>

贯穿这八步的不变量是：**服务可用 = 所有 chunk 已打开且版本/schema 已校验**。任何一段失败都会让整表加载失败，这正是「宁可启动报错，不要查询时炸」的选择。把一个变体也纳入视野：若 `m_bDebugCheck` 为真（testrt 等离线诊断），整条磁盘预分配链被跳过，只走 `LoadRamChunk(uVersion, bRebuildInfixes, false)` 并返回——代价是磁盘部分不被验证，收益是诊断工具能更快只针对 RAM 段做检查。生产路径则绝不走这条旁路，`PreallocDiskChunks` 一个 chunk 失败就整表失败。再看另一种失败形态：如果某段 meta 损坏且设置了环境变量 `dump_corrupt_meta`，`LoadMeta` 会先把损坏的 meta 拷到指定目录的 `index.meta` 再返回 false，给离线取证留下现场；没有这个环境变量就直接失败。**这两种设计共同体现了「启动期把问题暴露清楚、并尽量留下线索」的思路**：要么快速失败并留现场，要么在诊断模式下刻意缩小范围。

## 关键取舍

**启动期全量预分配 vs 查询时惰性打开。** 全量预分配把成本集中到启动，代价是 chunk 很多时启动变慢；收益是首查延迟稳定、格式错误在启动时暴露。Manticore 选择前者，符合数据库「启动即就绪」的运维预期。

**JSON 优先、legacy 回退 vs 只认一种格式。** `LoadMetaJson` 失败（ParseError）才退 `LoadMetaLegacy`，代价是多一次解析尝试，收益是新格式快路径与老格式兼容并存。`bRebuildInfixes` 进一步把「能打开但参数变了」的情况转成重建动作，而不是拒绝。

**逐段 schema 强校验 vs 信任 meta。** `CompareTo(..., true, true)` 对每段都比对，代价是启动时多几次 schema 比较，收益是杜绝「某个 chunk 是旧 schema」这种最难排查的混装故障。

**预分配与预热分离 vs 一次做完。** `m_bPassedAlloc` / `m_bPassedRead` 两级状态把「建 reader」与「预热映射」分开，代价是多一个状态位，收益是启动不必强制把所有页读进内存，预热可以按需或批量触发。

## 边界与常见误解

- **以为 `Prealloc` 会把数据全读进内存，其实它只打开文件、建 reader 与映射**：真正的页预热是独立的 `Preread()`，由 `m_bPassedAlloc` 守卫、`m_bPassedRead` 去重。
- **以为 meta 和 `.sph` 头是同一份文件，其实各有各的 JSON/二进制双格式兼容**：meta 走 `LoadMetaJson`/`LoadMetaLegacy`，chunk 头走 `LoadHeaderJson`/`LoadHeaderLegacy`。
- **以为低于 `META_VERSION` 的老表都能自动升级，其实 v.14 以下直接拒绝并提示 `index_converter`**：`META_VERSION = 25` 只定义「上限」, `uVersion < 14` 另有下限。
- **以为 infix 不匹配会让表打不开，其实只置 `bRebuildInfixes` 记告警，随后在 `LoadRamChunk` 里用 `BuildSegmentInfixes` 补建**：这是跨版本兼容的显式路径。
- **以为一个 chunk 失败可以跳过继续启动，其实 `PreallocDiskChunks` 任一环节返回 false 整表加载失败**：核心不变量是「全备好才可用」。
- **以为 `PreallocDiskChunk` 会写回磁盘，其实它只读**：`SetBinlog(false)` 明确关掉 chunk 的 binlog，预分配期不产生任何写入。
- **以为 `m_dChunkNames` 会一直保留，其实 `PreallocDiskChunks` 结尾 `Reset(0)` 清空**：chunk 列表已经被转成 `m_pNewDiskChunks` 里的对象，名字表完成使命。
- **以为 `debug check` 路径也会预分配磁盘 chunk，其实它只 `LoadRamChunk(..., false)` 并直接返回**：离线诊断刻意跳过磁盘部分，所以该模式下磁盘段是否有问题不会被发现。
- **以为 `m_bPreallocPassedOk` 与 `m_bPassedAlloc` 是同一回事，其实前者记 RAM 段是否载入成功、后者记底层 reader 是否建好**：两个标志服务不同层级的健康判断。

## 源码落点

入口与遍历在 `src/sphinxrt.cpp` 的 `Prealloc` / `PreallocDiskChunks` / `PreallocDiskChunk` / `m_bPreallocPassedOk` / `m_dChunkNames`，meta 解析在 `src/sphinxrt.cpp` 的 `LoadMeta` / `LoadMetaImpl` / `LoadMetaJson` / `LoadMetaLegacy` 与 `src/sphinxrt.h` 的 `META_VERSION` / `LOAD_E` / `RtIndex_c` / `DiskChunk_c`。底层逐子系统预分配在 `src/sphinx.cpp` 的 `CSphIndex_VLN` / `Prealloc` / `PreallocWordlist` / `PreallocAttributes` / `PreallocDocidLookup` / `PreallocKilllist` / `PreallocDocstore` / `PreallocSkiplist` / `SpawnReaders`，接口与两级状态位在 `src/sphinx.h` 的 `CSphIndex` / `Prealloc` / `m_bPassedAlloc` / `m_bPassedRead`。RAM 段载入与 infix 重建在 `src/sphinxrt.cpp` 的 `LoadRamChunk`。扩展名常量在 `src/indexfiles.h` 的 `SPH_EXT_SPH` / `SPH_EXT_SPD` / `SPH_EXT_SPP` / `SPH_EXT_SPE`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：实时索引的启动与加载](https://manual.manticoresearch.com/Creating_a_table/Real_time)
- [Manticore 官方工具：index_converter](https://manual.manticoresearch.com/Tools/index_converter)

## 与主核 / AI 的关系

这一页对应「启动期预检（eager validation）」这一通用模式：把本该在第一个请求上发生的打开文件、校验版本、比对 schema 等动作提前到启动阶段，让服务以「全就绪」状态对外提供。对 agent 系统来说，加载工具集、向量索引、模型权重时同样面临「首次调用才初始化」带来的长尾延迟与迟到的格式错误；把预检放到启动期、把不兼容转成显式告警或重建动作，是更稳的做法。Manticore 给出三条可借鉴的纪律：**全量预分配换稳定首查延迟**（chunk 多则启动慢，但查询路径干净）、**双格式回退 + 显式重建标志**（旧格式能打开，参数变了走重建而不是拒绝）、**两级状态位把准备与预热分开**（结构就绪不等于数据预热，二者可分别调度）。
