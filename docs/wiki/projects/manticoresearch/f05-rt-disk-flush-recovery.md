---
project: manticoresearch
feature: rt-disk-flush-recovery
title: RT 刷盘与 checkpoint 重建：从内存段到可重启的磁盘 chunk
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.cpp
    symbols: [SaveDiskData, WriteAttributes, WriteDeadRowMap, WriteDocs, WriteCheckpoints, SaveDiskHeader, SaveDiskDataContext_t, SaveDiskDataTimings_t]
  - path: src/sphinxrt.cpp
    symbols: [LoadMeta, LoadMetaImpl, LoadMetaJson, LoadMetaLegacy, LoadRamChunk, bRebuildInfixes, META_VERSION, PreallocDiskChunks]
  - path: src/sphinxrt.cpp
    symbols: [RtWordWriter_c, RtSearchCheckpointWrd, m_iWordsCheckpoint]
  - path: src/sphinxrt.cpp
    symbols: [SaveRamChunk, SaveRamSegment, LoadRamChunk, BuildSegmentInfixes, m_tSaving]
  - path: src/sphinxrt.cpp
    symbols: [MAX_TOLERATE_LOAD_SEGMENTS, FixupIndexSettings, FilesCleanup_t, sphCreateInfixBuilder]
  - path: src/sphinxrt.h
    symbols: [RtWordCheckpoint_t, RtSegment_t, m_dWordCheckpoints]
  - path: src/sphinx.cpp
    symbols: [CSphIndex_VLN, Preread]
  - path: src/sphinxint.h
    symbols: [PrereadMapping, PrereadMappingCountingBits]
  - path: src/indexformat.h
    symbols: [CSphWordlistCheckpoint, DictHeader_t]
  - path: src/indexformat.cpp
    symbols: [CWordlist, Preread, FindCheckpointCrc, FindCheckpointWrd]
---

# RT 刷盘与 checkpoint 重建：从内存段到可重启的磁盘 chunk

## 先讲个场景

一张实时表在服务中收了几百万条写入，RAM 段越堆越高，到了该落盘的时刻。如果我们只是把内存按字节原样倒到磁盘上，重启之后：「这些段属于哪张表、用到哪个分词器、字典格式是 CRC 还是关键词、词表里每隔多少词有一个检查点、infix 过滤器的布隆参数有没有变」全都无从得知——下一次打开时既无法判断数据是否完整，也不知道该用哪套解码器去读。Manticore 的做法是把一次刷盘拆成两个互补动作：`SaveDiskData` 把若干不可变 RAM 段的逻辑内容重新编码成一整套磁盘文件，`SaveDiskHeader` / `SaveMeta` 把「怎么读这些文件」的元信息写进 `.sph` 与 `.meta`；重启时 `LoadMeta` 先读元数据，判断版本与 infix 定义是否变化，再决定按原样加载还是重建 infix 索引。

这里还藏着第二个问题：词表可能有几千万个词，查询一个词如果从头扫描词表就是 O(词典大小)。但落盘时写入器每隔 `m_iWordsCheckpoint` 个词就记一个 `RtWordCheckpoint_t`（字段是 `m_uWordID` / `m_szWord` 联合体加 `m_iOffset`），磁盘上对应 `CSphWordlistCheckpoint`。查询时 `FindCheckpointCrc` / `FindCheckpointWrd` 在这些稀疏检查点上二分定位，只从最近的检查点往后线性扫描几步。这页要讲清三件事：落盘各文件的固定次序与分工、检查点结构如何支撑二分定位、以及版本判定与 `Preread` 如何让冷启动后的首查不必等全表读进内存。

## 一句话职责

`SaveDiskData` 按「属性 → 死行位图 → 文档列表/命中/跳表 → 词典检查点与 infix → `.sph` 头」的固定顺序把 RAM 段编码成磁盘 chunk，`RtWordCheckpoint_t` / `CSphWordlistCheckpoint` 在词表上按间隔布点使查询能二分定位；重启时 `LoadMeta` 校验版本、必要时置 `bRebuildInfixes`，`LoadRamChunk` 恢复段，`Preread` 提前把 mmap 页读入内存，从而把「内存段」变成「可恢复、可快速查询的磁盘段」。

## 机制是什么

### 它解决什么

**第一，把可变内存表示翻译成不可变磁盘格式。** RAM 段里的词、文档、命中是紧凑字节数组，但它们是给内存查询用的；磁盘格式要支持 mmap、要区分字段、要有跳表与位置列表。`SaveDiskData` 不复制字节，而是按 `ConstRtSegmentSlice_t` 里每个段重建一遍：`WriteAttributes` 写属性列、blob、二级索引与 KNN 向量；`WriteDeadRowMap` 写死行位；`WriteDocs` 一边归并多个段的词、一边写 `.spd` 文档列表、`.spp` 命中位置与 `.spe` 跳表；`WriteCheckpoints` 往 `.spi` 词典尾部写检查点与 infix 哈希；最后 `SaveDiskHeader` 写 JSON 格式的 `.sph` 头。**这个顺序就是恢复时读取的顺序**——每个文件自描述，头引用检查点偏移，检查点再引用词表位置，形成一条单向的偏移链。

<figure class="wiki-viz" data-viz="manticoresearch-rt-flush-steps" data-kind="step-machine" data-title="SaveDiskData 写词典、属性、docinfo 与 checkpoint 的固定次序" data-steps="6"></figure>

**第二，用稀疏检查点替代全表扫描。** 写入词表时 `RtWordWriter_c::operator<<` 每接到一个词就把 `m_iWords` 加一，当 `++m_iWords == m_iWordsCheckpoint` 时追加一个 `RtWordCheckpoint_t`。CRC 词典里它存 `m_uWordID`，关键词词典里 `m_uWordID` 实际是关键词在 `m_dKeywordCheckpoints` 中的字节偏移，并补一个 `'\0'`。落盘后 `CSphWordlistCheckpoint` 是定长条目：一个 union 词标识加一个 `m_iWordlistOffset`。读侧 `CWordlist::FindCheckpointCrc` / `FindCheckpointWrd` 对这组定长条目做二分，定位到「最后一个不大于目标词的检查点」，然后只在这个块内顺序解码。**间隔是一个可配的旋钮**：`m_iWordsCheckpoint` 来自 meta 的 `words_checkpoint`，间隔越小检查点越多、随机定位越快，但词典体积也越大。

**第三，让升级后的旧段仍可读。** `LoadMetaJson` 读 meta 的 `meta_version`，为零或超过 `META_VERSION`（当前 25）就报版本错误，低于 20 则要求用 `index_converter` 转换；`uVersion == 21` 被特判成 20，因为 21 只是 20 的小版本。更要紧的是 infix：meta 里记录 `bloom_per_entry_vals_count` 与 `bloom_hashes_count`，若与编译期常量 `BLOOM_PER_ENTRY_VALS_COUNT` / `BLOOM_HASHES_COUNT` 不一致，就置 `bRebuildInfixes = true`，让 `LoadRamChunk` 重算 infix 过滤器——磁盘上的词表与文档列表不用动，只重建那层派生的布隆索引。**「升级后旧段还能用」靠的就是把派生结构与基础数据分开存放。**

### 它不解决什么

- **不把 binlog 的未提交事务写进磁盘 chunk。** `SaveDiskData` 只处理已经提交、进入 RAM 段的文档；binlog 负责崩溃后重放尚未刷盘的变更，两者通过事务号协同（见 f06）。
- **不保证刷盘过程中掉电后 `.sph` 与数据文件同时完整。** 各文件由 `FilesCleanup_t` 守护：只有全部写成功才把 `m_bRemoveFiles` 置 false，否则删除已生成的半成品文件；正式的原子替换由 rotate 机制负责（见 f02）。
- **不在 `SaveDiskData` 里做段合并。** 它把传入的若干 RAM 段并归成一个磁盘 chunk，但段何时挑、何时并是 `MergeSegmentsStep` 的事（见 f04）。
- **不把死行从磁盘上物理删除。** `WriteDeadRowMap` 只写一张位图，已删文档仍占空间，靠后续 optimize 重写 chunk 才回收。
- **不在 `Preread` 里做查询。** `PrereadMapping` 只是按半页步长逐页触摸 mmap 区，把页从磁盘拉进内存；真正的解码在首次查询时发生。

### 上下游是谁

- **上游**：`SaveDiskChunk` 在写锁下取出 RAM 段切片，调用 `SaveDiskData` 与 `SaveDiskHeader`；`RtIndex_c::PreallocDiskChunks` 在启动时按 `.meta` 中的 chunk 名预分配磁盘 chunk 对象。
- **下游**：磁盘 chunk 的 `ISphWordlist` 实现 `CWordlist` 通过 `Preread` 加载检查点，查询经 `FindCheckpointWrd` 二分定位；RAM 段的 `RtSearchCheckpointWrd` 对 `m_dWordCheckpoints` 做同样的二分。
- **旁支**：`taskpreread.cpp` 的 `PrereadIndexes` 在后台协程里对全部索引调 `Preread`，`WaitPrereadFinished` 让关停流程等待预读结束。

## 数据结构长什么样

### RtWordCheckpoint_t：内存侧的两词一偏移

`RtWordCheckpoint_t` 只有两个字段，用一个 union 复用词标识：CRC 词典时是 `SphWordID_t m_uWordID`，关键词词典时是 `const char * m_szWord`；另一个字段 `int m_iOffset` 是词在段内字节数组的位置。它随 `RtSegment_t` 的 `m_dWordCheckpoints` 存在 RAM 里，段被 `RtWordWriter_c` 构建时按 `m_iWordsCheckpoint` 间隔生成。因为关键词词典里词长可变，写入器把词字节额外放进 `m_dKeywordCheckpoints`，检查点的 `m_uWordID` 记的是这段字节的起始偏移——这就是字段联合体与旁挂字节数组的分工。

### CSphWordlistCheckpoint：磁盘侧的定长索引项

`CSphWordlistCheckpoint` 同样是 union 词标识加 `SphOffset_t m_iWordlistOffset`，但它是定长的，存在 `.spi` 词典文件尾部的检查点区，`DictHeader_t` 的 `m_iDictCheckpointsOffset` 指向这个区的起点。定长是二分的前提：`FindCheckpointCrc` 用下标直接算出第 i 项位置，无需顺序解码。`SaveDiskData` 的 `WriteCheckpoints` 先写一个 ZipInt 零标记与上一篇 doclist 长度（供 CRC 校验），再写 infix 哈希项，然后逐条写检查点，最后写词典头标签 `g_sTagDictHeaderV2` 或 `g_sTagDictHeader` 与计数、偏移、最大码点长度——**这段尾部布局本身就是磁盘词典的自描述目录**。

<figure class="wiki-viz" data-viz="manticoresearch-rt-flush-struct" data-kind="struct-layout" data-title="RtWordCheckpoint_t 与 CSphWordlistCheckpoint 的字段布局对照" data-steps="4"></figure>

### SaveDiskDataContext_t：贯穿一次刷盘的账本

`SaveDiskDataContext_t` 继承 `BuildHeader_t`，持有文件基名 `m_tFilebase`、RAM 段切片 `m_tRamSegments`、infix 构建器 `m_pInfixer`、检查点向量 `m_dCheckpoints`、关键词字节池 `m_dKeywordCheckpoints` 与每个段的行映射 `m_dRowMaps`。`m_dRowMaps[seg][row]` 初值是 `INVALID_ROWID`，写入时把活行映射成新文档的行号，死行保持无效——**这张映射把「段的逻辑行号」翻译成「磁盘文档的行号」**，是 docinfo 与属性对齐的关键。配套的 `SaveDiskDataTimings_t` 分字段记下写属性、死行位图、文档、infix、检查点、头各部分耗时，刷盘日志据此定位瓶颈。

### meta 与 infix 派生参数

`.meta` 是 JSON 对象，`LoadMetaJson` 从里面取 `meta_version`、`total_documents`、`total_bytes`、`tid`、`schema`、`index_settings`、`tokenizer_settings`、`dictionary_settings`、`words_checkpoint`、`max_codepoint_length` 以及两个布隆参数。`LoadMetaLegacy` 处理老版本的二进制 meta，只在 JSON 解析报 `ParseError_e` 时兜底。两个布隆参数决定是否重建 infix：`iBloomKeyLen != BLOOM_PER_ENTRY_VALS_COUNT || iBloomHashesCount != BLOOM_HASHES_COUNT` 就置重建标志并记一条 warning，列出旧值与新值。**这类「比较派生参数而不是比较数据」的判定，是升级兼容的核心手段。**

把这些结构放在一起看，会发现它们共享同一个不变量：**词标识与位置偏移成对出现，且后者是前者在顺序字节流里的锚点。** 内存里 `RtWordCheckpoint_t` 的 `m_iOffset` 锚定 `m_dWords`，磁盘上 `CSphWordlistCheckpoint` 的 `m_iWordlistOffset` 锚定 `.spi` 的词块，`DictHeader_t` 的 `m_iDictCheckpointsOffset` 又锚定整片检查点区。三层锚点串起来，读端就能从文件头走到任一词的 doclist，中间不需要重建任何映射表。字段宽度也有讲究：词标识在 CRC 表是 32 位 ID、在关键词表是可变字节串的起始位置，但偏移一律用 `SphOffset_t`（64 位），因为大索引的词表早已越过 4GB，`SaveDiskHeader` 里 legacy 格式超过 `UINT_MAX` 的告警正是为这道边界准备的。

## 怎么实现的

### 第一步：SaveDiskChunk 在写锁下准备切片

刷盘入口位于 `SaveDiskChunk`，它持有 `SerialChunkAccess` 串行协程锁，先拿到当前 RAM 段的不可变切片 `ConstRtSegmentSlice_t`。这里的关键是「只 RAM 段参与」：`SaveDiskData` 的注释明确写着 `only RAM segments here in game`。已经存在的磁盘 chunk 不重写，新生成的 chunk 与它们并列。切片一旦构造，段就被视为只读，写入者后续提交进新段，不会改动正在落盘的内容——这是「不阻塞写入也能刷盘」的前提。

### 第二步：WriteAttributes 写列、blob 与辅助索引

`WriteAttributes` 根据 schema 打开 `.spa`（属性）、`.spb`（blob）、`.spt`（docid lookup）、`.spa` 之外的二级索引与 KNN 文件，逐段按 `m_dRowMaps` 把活行的属性重写到磁盘行号。blob 属性走 `sphCreateBlobRowBuilder`，二级索引用 `AttrIndexBuilder_c` 顺便建 min/max 区，KNN 向量交给 `StoreKNNParallel`。这一步同时处理 UUID 主键表：docid lookup 里的 UUID 条目由 `WriteDocidLookup` 成对写入，与数值 docid 段共存于同一个 `.spt` 文件。属性写完后 `m_tDocsOffset` 已经被推进到文档列表该从哪个偏移开始——这个偏移后面会写进检查点，作为 CRC 校验的已知下界。

### 第三步：WriteDeadRowMap 写死行位图

`WriteDeadRowMap` 调用全局 `::WriteDeadRowMap`，文件名来自 `SPH_EXT_SPM`，内容来自每段的 `m_tDeadRowMap`。它写的是「哪些文档行已死」的位，不删除文档本身。写位图放在写文档之前，是因为恢复时要先知道哪些行 alive，才能正确计算文档计数、跳过死行。刷盘同时 `SaveDiskDataTimings_t::m_tmDeadRowMap` 记下这一步耗时——在小段上它几乎为零，在大量删除的表上会显著上升。

### 第四步：WriteDocs 归并多段并生成跳表

`WriteDocs` 打开 `.spp`、`.spd`、`.spe` 三个文件，各写一个版本字节 1。它为每段构造一个 `RtWordReader_c`，然后进入主循环：每次用 `CompareWords` 在所有段的当前词里挑字典序最小的那个（这是 k 路归并），用 `CSphKeywordDeltaWriter` / `CSphKeywordDeltaWriterV2` 写词差值，把该词在各段的所有命中按行映射打包进 doclist，并按 `m_iSkiplistBlockSize = m_tSettings.m_iSkiplistBlockSize` 采样 `SkiplistEntry_t` 写入 `.spe`。`m_tDocsOffset` 在这一步被更新，`tCtx.m_tLastDocPos` 记录最后位置——两者之差是最后一条 doclist 的长度，稍后作为零检查点的载荷写入，CRC  reader 据此校验文件没被截断。

### 第五步：WriteCheckpoints 写词典检查点与 infix

`WriteCheckpoints` 先 `tWriterDict.ZipInt(0)` 写一个哨兵，表示「词表结束、接下来是检查点」，再 `ZipOffset(uOff)` 写下 `tCtx.m_tDocsOffset - tCtx.m_tLastDocPos`。如果构建了 infix，`m_pInfixer->SaveEntries` 先把哈希项写进词典流。接着分两种格式写检查点：关键词 V2 里检查点的 `m_uWord` 是 `m_dKeywordCheckpoints` 的偏移，用 `GetPackedKeywordV2` 解出词字节，`ZipInt(iLen)` + 字节 + `PutOffset(i.m_uOffset)`；老关键词格式用 `PutDword(iLen)`；CRC 格式最紧凑，只写两个 offset。infix 块由 `SaveEntryBlocks` 追加在后面。最后写词典头标签与计数、检查点偏移、码点长度、infix 块偏移——读侧 `CWordlist::Preread` 靠这些偏移一次性跳过词表，直接加载检查点区。

### 第六步：RtWordWriter_c 在段构建期布点

检查点不是刷盘时才生成的，而是段构建期 `CreateSegmentHits_T` 里 `RtWordWriter_c` 一边写词一边布的。它的 `operator<<` 每处理一个 `RtWord_t` 就把 `m_iWords` 加一，达到 `m_iWordsCheckpoint` 就 `m_dCheckpoints.Add()` 一条 `RtWordCheckpoint_t`：CRC 存 `tWord.m_uWordID`，关键词格式把词字节写进 `m_dKeywordCheckpoints` 并补 `'\0'`，检查点存那串字节的起始偏移，然后重置 `m_tLastKeyword` / `m_tLastKeywordV2` 以支持差值编码。段被刷盘或存 `.ram` 时，`m_dWordCheckpoints` 随 `SaveVector` 一起落盘；`LoadRamChunk` 读回时逐条恢复 `m_iOffset` 与 `m_uWordID`，再对关键词词典调 `FixupSegmentCheckpoints` 修正词指针。**「写时布点、读时二分」这条链路在 RAM 与磁盘两侧各实现了一遍，但共用同一个间隔参数 `m_iWordsCheckpoint`。**

### 第七步：二分定位怎么走

`RtSearchCheckpointWrd` 是 RAM 侧的二分：先取检查点数组的首尾，`bStarMode` 时对首词用 `sphDictCmp`、否则用 `sphDictCmpStrictly`，目标比首词还小就直接返回空；比末词大或等于就返回末检查点；否则 `while (pEnd - pStart > 1)` 取中点、比较、收缩区间，最后返回 `pStart`。调用方（`GetPrefixedWords` / `GetInfixedWords`）拿到这个检查点后，从它的 `m_iOffset` 开始顺序解码词表，直到词超出范围。磁盘侧 `FindCheckpointCrc` / `FindCheckpointWrd` 对 `m_dCheckpoints` 做同样的边界检查与折半。二分把「从几千万词里找一个」压到「几十次比较 + 一个小区块扫描」，而检查点间隔决定了小区块有多大。

### 第八步：LoadMeta 的版本与 infix 判定

<figure class="wiki-viz" data-viz="manticoresearch-rt-flush-flow" data-kind="flow-chart" data-title="LoadMeta 校验版本与 infix 重建的分支" data-steps="4"></figure>

启动时 `RtIndex_c` 先拿 `.lock` 文件锁，再调 `LoadMeta`。`LoadMetaImpl` 先看 `.meta` 是否可读：不可读说明还没有磁盘部分，直接返回 true。可读时先 `LoadMetaJson`；解析结果 `ParseError_e` 就退回 `LoadMetaLegacy` 解析二进制 meta，还是失败就报 warning 返回 false；`GeneralError_e` 直接失败。`LoadMetaJson` 校验 `meta_version`：21 特判成 20，零或大于 `META_VERSION` 报错，低于 20 提示用 `index_converter`。它读 `tid`，负数就把 `m_bBinlog` 置 false；读 schema、索引设置、分词器与词典设置并重建这些对象；读 `words_checkpoint` 到 `m_iWordsCheckpoint`，读两个布隆参数决定 `bRebuildInfixes`。**如果 `LoadMeta` 失败且设置了环境变量 `dump_corrupt_meta`，它把损坏的 meta 复制到指定目录**，便于事后分析。

### 第九步：从 meta 到可查询状态

`LoadMeta` 成功后，`PreallocDiskChunks` 按 meta 里的 chunk 名逐个 `PreallocDiskChunk`，校验每个磁盘 chunk 的 match schema 与内部 schema 一致；随后 `LoadRamChunk` 读 `.ram` 恢复 RAM 段（文件不存在就直接返回 true），按段恢复词、关键词检查点、词检查点、文档、命中、属性行与死行位图，若 `bRebuildInfixes` 为真就重算 infix。最后把磁盘计数与 RAM 计数加总到 `m_dFieldLens`，核对 meta 里的 `m_iTotalDocuments` 与实际 `GetCount()`，不一致就打 warning 并以实际值为准。**「meta 里的计数只是提示，实际存活行数才是事实」**——注释明确说删除后没刷盘就关停会让 meta 计数偏高，而 binlog 重放也救不了，因为 kill-map 是 mmap 的、不是事务性的。

### 第十步：Preread 把页提前拉进内存

`CSphIndex_VLN::Preread` 按固定顺序触摸六块 mmap 区：attributes、blobs、skip-list、dictionary、docid-lookup、kill-list。每块调 `PrereadMapping`，它以半页为步长遍历缓冲区，对每个半页做一次异或并把结果异或进静态 volatile 字节 `g_uHash`，这样优化器无法把「遍历」消掉；遍历本身触发缺页，把磁盘页读进内存。若配置了 mlock，`MemLock` 尝试锁住页，失败只打 warning 不算错误。`PrereadMappingCountingBits` 是变体，额外用 `sphBitCount` 统计置位数，给死行位图这类稀疏结构用。每触摸完一块就检查 `sphInterrupted()`，做到一半收到关停信号就返回。`m_bPassedRead` 保证同一索引只预读一次。**预读把「首次查询触发冷页缺页」的代价移到启动阶段，且关停可中断，是冷启动体验与运维可控性之间的折中。**

### 第十一步：RAM 段的另一条落盘路径 SaveRamChunk

除了刷成磁盘 chunk，RAM 段还有一条更轻的持久化路径：`SaveRamChunk` 把段写进 `.ram` 文件。它先确认 `m_tSaving.ActiveStateIs(SaveState_c::ENABLED)`，否则直接返回 false；然后打开 `ram.new`，写一个零 DWORD 占位与段数，逐段持读锁 `SccRL_t` 调 `SaveRamSegment`，再写字段长度 `SaveRamFieldLengths`。注意注释「no locks here, because it's only intended to be called from dtor」——这条路径假定只在析构或受控点调用，锁的责任在调用方。写完 close、检查错误，最后 `sph::rename(ram.new, ram)` 原子替换。跟 `SaveDiskData` 把段重编码成一整套 `.spa/.spd/.spi/...` 不同，`.ram` 是「段字节数组的直接序列化」：读回时 `LoadRamChunk` 按同一顺序还原，所以它更快、更小，但只有 RT 引擎自己能读，查询还是要扫描段。**两条例份并存：`.ram` 服务快速重启恢复 RAM 段，磁盘 chunk 服务长期存储与跨版本兼容。**

### 第十二步：版本化 docstore 与 infix 的迁移

`LoadRamChunk` 恢复每段时不只是读字节，还按 `uVersion` 做迁移。docstore 的 RAM 布局没有存进文件，代码注释写得很清楚：v25 才在末尾追加 chunk spans 条目，所以老 chunk 要按写入时的布局读、再迁移。具体是 `bLegacyLayout = uVersion < 25`，`SetupDocstoreFields(*pSeg->m_pDocstore, m_tSchema, !bLegacyLayout)` 按版本选择布局，`Load` 之后若 `bLegacyLayout && GetNumKnnChunkSpansDocstoreFields(m_tSchema)` 为真，就建一个新 docstore 调 `Alter_AddRemoveFromDocstore` 把字段迁过去。infix 向量 `m_dInfixFilterCP` 无条件读回；若 `bRebuildInfixes` 为真，用 `BuildSegmentInfixes` 按当前 `m_iMinInfixLen` / `m_iWordsCheckpoint` / 码点宽度重建，而不是用文件里的旧值。关键词词典段还会调 `FixupSegmentCheckpoints` 修正检查点里的词指针。最后 `BuildDocID2RowIDMap` 重建 docid→行号索引、`CheckSegmentConsistency` 校验一致性。**这些步骤说明「恢复」不是把字节读回内存就完事：凡是派生结构（infix、docstore 布局、行号映射）都要按当前版本重新计算或迁移，这正是 meta 里要带版本与派生参数的原因。**

`bSafeLoad` 分支还揭示了一个安全策略：当段数超过 `MAX_TOLERATE_LOAD_SEGMENTS` 且 `bFixup` 为真时，代码先打 warning「RAM chunk has N segments, need to be repaired...」，然后逐段统计 `m_tAliveRows`，只把活行非零的段收进 `dRawSegments`，空段计入 `iEmpty` 直接丢弃。正常路径则每段都 `AdoptSegment` 进新 RAM 段列表。这是「恢复时顺手修复」的取舍：崩溃可能留下大量空段，与其原样恢复拖慢后续查询，不如在加载时筛掉——**但只在显式 fixup 模式下做，调试用 `bFixup=false` 仍能看到原始段形态**。

### 第十三步：刷盘的条件分支与失败清理

`SaveDiskData` 开头不是无条件刷所有东西：只有 `m_tSettings.m_iMinInfixLen` 非零且 `m_pDict->GetSettings().IsWordDict()` 为真时，才用 `sphCreateInfixBuilder` 建 infix 构建器，且创建失败立刻返回 false——**CRC 词表不需要 infix，这项能力按词典类型与配置开关决定是否启用**。每个阶段之间都有 `pTimings` 计时点：写属性、写死行位图、写文档、写检查点、写头各记一项，`WriteCheckpoints` 的 infix 时间还要从检查点总时间里扣掉，避免重复计入。

失败路径由 `FilesCleanup_t tFiles(szFilename)` 守护：它在栈上构造，若函数中途任何一步返回 false，析构会删除已生成的半成品文件；只有全部成功、走到末尾 `tFiles.m_bRemoveFiles = false` 才保留这批文件。词典写入器 `tWriterDict.CloseFile()` 之后还要 `IsError()` 检查一次——关闭时的 I/O 错误不会被前面的 `OpenFile` 捕获。`SaveDiskHeader` 里 `FixupIndexSettings` 把 hit 格式强制成 `SPH_HIT_FORMAT_INLINE`、boundary step 置 0、stopword/overshort step 置 1：这些是磁盘 chunk 的固定约定，与 RAM 段的设置分开。**「要么整套文件齐全，要么一个都不留」是刷盘对崩溃一致性的最低承诺**，上一节的 `.ram` 原子 rename 与这里的 `FilesCleanup_t` 是同一思路在两条路径上的不同实现。

## 一次操作里数据怎么变

以一段包含两篇文档的词表为例，词是 `alpha`、`beta`、`gamma`，`m_iWordsCheckpoint = 2`：

1. **段构建**：`RtWordWriter_c` 写 `alpha`（`m_iWords=1`）、`beta`（`m_iWords=2`，触发检查点）——追加 `RtWordCheckpoint_t {m_uWordID = beta 的词 ID, m_iOffset = beta 在 m_dWords 的位置}`；再写 `gamma`（`m_iWords=3`）。段内词数组与检查点数组就此定型。
2. **刷盘决策**：`SaveDiskChunk` 取到该段的只读切片，构造 `SaveDiskDataContext_t`，`m_dRowMaps` 按段行数预填 `INVALID_ROWID`；活行在 `WriteAttributes` 里被映射成新磁盘行号。
3. **写属性与死行位**：`WriteAttributes` 写 `.spa` / `.spb` / `.spt` 等文件，`m_tDocsOffset` 前移；`WriteDeadRowMap` 写 `.spm`，若一篇文档已删，它的行仍是 `INVALID_ROWID`，不进文档列表。
4. **写文档与检查点**：`WriteDocs` 按词序把 `alpha`/`beta`/`gamma` 的 doclist 写进 `.spd`，命中进 `.spp`，采样点进 `.spe`；`WriteCheckpoints` 在 `.spi` 尾部写哨兵零、最后 doclist 长度、各检查点、infix 块与词典头。此时磁盘上形成一整套自描述的 chunk 文件。
5. **写头与 meta**：`SaveDiskHeader` 用 `IndexWriteHeader` 写 `.sph` JSON 头，`SaveMeta` 记下 chunk 名与当前 TID。至此「内容文件 + 读法」齐全，重启可恢复。
6. **重启恢复**：`LoadMetaJson` 读版本 25 与两个布隆参数，发现与编译期一致，`bRebuildInfixes = false`；`PreallocDiskChunks` 建 chunk 对象，`LoadRamChunk` 恢复尚未刷盘的 RAM 段，`Preread` 把 attributes、dictionary 等六块 mmap 区拉进内存。
7. **首次查询**：查 `beta`，`FindCheckpointWrd` 取检查点数组首尾，`beta` 正好等于检查点词，直接命中；查 `alpha`，二分定位到首检查点，从它的偏移开始扫几个词就找到。冷页已被预读，不必等磁盘 random IO。若这篇 `alpha` 所在文档在刷盘前已被删除，它的行会保持 `INVALID_ROWID` 并写进死行位图，查询返回时 `MaskAlive` 把它滤掉——刷盘没有抹掉这条文档，但也没有让它重新可见。

再往细处看，第 4、5 步之间跨文件的对齐全靠偏移而不是靠记录数：`.spd` 里每个 doclist 的字节位置写进 `.spe` 的 `SkiplistEntry_t`，`.spe` 的采样块起点又由 `m_tDocsOffset - m_tLastDocPos` 在检查点区留了一份校验值。恢复时任何一步读错偏移，后续 CRC 就会失败——**这套格式用「链式偏移 + 逐段校验」替代了集中式的页目录**，好处是每个文件可以独立被 mmap，坏处是排查损坏时要顺着这条链逐段核对。

贯穿这七步的东西只有一条：**写入端按固定间隔布点并写清偏移，读取端只信偏移与校验值，不重新扫描全表。**

## 关键取舍

**检查点密度 vs 词典体积。** `m_iWordsCheckpoint` 越小，二分后要线性扫的词越少，但检查点数组与关键词字节池越大，`.spi` 尾部也越占空间；percolate 索引用 128 而普通 RT 用默认值，说明这是按负载可调的旋钮，不是一刀切常量。

**重建派生索引 vs 拒绝旧数据。** infix 布隆参数不匹配时选择置 `bRebuildInfixes` 重算，而不是拒绝加载旧段：基础词表与 doclist 没变，重算一层派生哈希比要求用户重建整个索引便宜得多。代价是启动时多一段 CPU 工作，且 warning 必须写清楚旧值新值。

**元信息集中 vs 分散。** meta 里集中放 schema、设置、版本与派生参数，`.sph` 里再放一份 settings 作为磁盘 chunk 的自描述头；两处存在重叠，但换来的是「读 meta 就能决定是否兼容、读 `.sph` 就能独立打开一个 chunk」。

**预读 vs 惰性加载。** `Preread` 在启动时付 IO 成本，换来首次查询无缺页停顿；配置 `mlock` 还能把热点页钉在内存。但预读不可中断到一半就白费，因此每块之间都查 `sphInterrupted()`；`bPassedRead` 又保证重复调用无副作用。这是「宁可启动慢一点，也要首查稳」的选择。

## 边界与常见误解

- **以为检查点词里存的都是词 ID，其实关键词词典里 `m_uWordID` 字段是 `m_szWord` 指针/字节偏移**：`RtWordCheckpoint_t` 与 `CSphWordlistCheckpoint` 都用 union 复用这个字段，CRC 词典才是真正的 32 位词 ID。把检查点当纯词 ID 处理会在关键词表上读错偏移。
- **以为 infix 参数不匹配会拒绝加载旧索引，其实只是置 `bRebuildInfixes` 重算 infix 过滤器**：磁盘上的词表与文档列表原样使用；这条只重建派生布隆层，不碰基础数据。
- **以为 `.meta` 里的文档计数是权威，其实它只是提示**：`LoadRamChunk` 之后用实际 `GetCount()` 与 `m_tStats.m_iTotalDocuments` 比对，不一致以实际值为准并打 warning——删除后未刷盘就关停会让 meta 偏高，kill-map 不是事务性的，binlog 重放也补不回这一点。
- **以为刷盘会顺手合并段并物理删除文档，其实 `SaveDiskData` 只把 RAM 段按行映射重写成新 chunk，死行走 `INVALID_ROWID` 与死行位图**：合并交给 `MergeSegmentsStep`，空间回收交给 optimize 重写整个 chunk。
- **以为 `Preread` 就是顺序 `read()` 一遍文件，其实它遍历 mmap 区、逐半页做异或防止被优化掉，并可选 `MemLock` 锁页**：目的是触发缺页把页拉进内存，而不是把数据复制到别处；真正解码仍在查询时进行。
- **以为 `LoadMeta` 只读 JSON，其实 JSON 解析失败会退回 `LoadMetaLegacy` 读二进制 meta**：两套格式并存是为了兼容老表；`uVersion == 21` 被特判成 20 也是同类历史包袱。

## 源码落点

刷盘主链在 `src/sphinxrt.cpp` 的 `RtIndex_c::SaveDiskData`、`WriteAttributes`、`WriteDocs`、`WriteCheckpoints`、`WriteDeadRowMap`、`SaveDiskHeader` 与账本 `SaveDiskDataContext_t` / `SaveDiskDataTimings_t`；检查点写入与查询在 `RtWordWriter_c` 与 `RtSearchCheckpointWrd`，结构定义见 `src/sphinxrt.h` 的 `RtWordCheckpoint_t` / `RtSegment_t`。恢复链在 `src/sphinxrt.cpp` 的 `LoadMeta` / `LoadMetaImpl` / `LoadMetaJson` / `LoadMetaLegacy` / `PreallocDiskChunks` / `LoadRamChunk`。读侧磁盘词典在 `src/indexformat.h` 的 `CSphWordlistCheckpoint` / `DictHeader_t` 与 `src/indexformat.cpp` 的 `CWordlist::Preread` / `FindCheckpointCrc` / `FindCheckpointWrd`。预读在 `src/sphinx.cpp` 的 `CSphIndex_VLN::Preread` 与 `src/sphinxint.h` 的 `PrereadMapping` / `PrereadMappingCountingBits`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：实时索引](https://manual.manticoresearch.com/Real_time_indexes)
- [Manticore 官方手册：index_converter 工具](https://manual.manticoresearch.com/Tools/index_converter)

## 与主核 / AI 的关系

这一页对应的是「不可变快照 + 派生索引」这条通用工程范式：RAM 段只增不改，落盘时按固定次序重写成可 mmap 的文件族，版本与派生参数放进 meta，查询靠稀疏索引定位。对 agent 系统来说，同样的结构出现在「只追加的产物日志 + 定期生成的索引快照」里：快照一旦发布就不可变，派生索引（embedding、布隆过滤、摘要）单独存，升级时只重建派生层而不动原始产物。Manticore 用 meta 版本号与 infix 参数比较表达兼容性，用的正是「数据不变、读法可演进」这条纪律。
