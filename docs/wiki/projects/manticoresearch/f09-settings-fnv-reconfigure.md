---
project: manticoresearch
feature: settings-fnv-reconfigure
title: 索引设置的 FNV 校验与热重配：哈希判变、CreateReconfigure 比对与在线词典升级
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxrt.cpp
    symbols: [sphGetSettingsFNV, SchemaFNV, CreateReconfigure, IsSameSettings, Reconfigure, ReconfigureResult, RaiseAlterGeneration, IsStarDict]
  - path: src/sphinxrt.h
    symbols: [CSphReconfigureSettings, CSphReconfigureSetup, RtActionResult_e, IsSameSettings, Reconfigure, ReconfigureResult]
  - path: src/indexsettings.h
    symbols: [DictFormat_e, CRC, KEYWORDS, KEYWORDS_V2, MutableName_e, HasSettings, IsSet, GetDictFormat]
  - path: src/indexsettings.cpp
    symbols: [DictFormatName, ParseDictFormat]
  - path: src/searchd.cpp
    symbols: [PrepareReconfigure, HandleMysqlReconfigure, ReconfigureResult, MutableName_e]
  - path: src/config_reloader.cpp
    symbols: [ReconfigureIndex, SetMutableSettings, SetGlobalIDFPath]
  - path: src/tokenizer/tokenizer.h
    symbols: [ISphTokenizer, GetSettingsFNV]
  - path: src/dict/dict_base.h
    symbols: [CSphDict, GetSettingsFNV]
---

# 索引设置的 FNV 校验与热重配：哈希判变、CreateReconfigure 比对与在线词典升级

## 先讲个场景

你运维一个线上实时索引，白天突然要改三件事：把 HTML 剥离打开、把词库从 `keywords` 升到 `keywords_32k`、把一个可变设置（比如 `morphology`）换掉。如果做法是「停服—重建索引—重新加载」，业务要中断几分钟；如果直接把新设置赋给运行中的表，又怕「看起来只改了一个开关，其实有一堆关联设置没同步重建」，导致分词器与词典各说各话，写出一份新旧混合的索引。Manticore 的做法是「先算哈希判断是否真的变了，再在热路径里重建全套对象，最后一次性替换」：`sphGetSettingsFNV` 把索引设置压成一个 64 位哈希，`ISphTokenizer::GetSettingsFNV` 与 `CSphDict::GetSettingsFNV` 分别给分词器与词典也算一个哈希，`CreateReconfigure` 把新旧两边九类输入逐一比对，只有确有不同才填出 `CSphReconfigureSetup`，由 `ReconfigureResult` 在串行段里强制刷盘、换对象、抬代。这一页讲的就是这条「哈希判变—重建比对—原子替换」的热重配链。

## 一句话职责

运维改配置或执行 `ALTER` 时，`sphGetSettingsFNV` 与分词器/词典的 `GetSettingsFNV` 先给出变化指纹，`CreateReconfigure` 逐项比对并只允许 `KEYWORDS → KEYWORDS_V2` 的词典升级，有变化才产出 `CSphReconfigureSetup`，`ReconfigureResult` 强制刷盘后一次性替换 tokenizer、dict、field filter 与索引设置并 `RaiseAlterGeneration`，让后续写入用新配置、在途事务因代数不符而拒绝。

## 机制是什么

### 它解决什么

**第一，用哈希把「设置是否变了」变成一次整数比较。** `sphGetSettingsFNV(const CSphIndexSettings&)` 先把五个布尔开关（HTML strip、exact words、field lens、SP、binlog）打包进一个 `DWORD uFlags` 位图，再依次喂给 `sphFNV64`：命中格式、HTML 索引属性、HTML 删除元素、zones、hitless、bigram、AOT 过滤掩码、preprocessor、索引 token filter，以及一组整数（最小前缀、infix、子串、边界步长等）。**哈希把几十个字段折叠成一个 u64，让「没变」这条快路径只需一次 `!=` 判断**。分词器与词典各有自己的 `GetSettingsFNV`，同样参与比对；schema 用 `SchemaFNV(tSchema)` 单独比。

**第二，把「哪些变了的判断」集中在 CreateReconfigure 一处。** 它接收旧设置、旧 tokenizer/dict 的哈希、旧 field filter、新配置，返回 `bool bSame`：true 表示无需重配，false 表示 `tSetup` 已填好新对象。比对项包括 `bSame`（上游 schema 判变）、`bDictFormatChanged`、tokenizer 哈希、dict 哈希、`GetMaxCodepointLength`、索引设置哈希、`bReFilterSame`、preprocessor 一致性，以及 `m_tMutableSettings.HasSettings()`。**一处汇总九个判据，避免「只比了索引设置却漏了 tokenizer 变化」这类漏判**。

**第三，只允许特定方向的词典在线升级。** `CreateReconfigure` 开头就算 `bUpgradeToKeywordsV2 = eCurrentDictFormat==KEYWORDS && eNewDictFormat==KEYWORDS_V2`；如果格式变了但不是这一次升级，就报「changing dict from X to Y is not supported by RECONFIGURE」并返回（把错误塞进 `sError`，调用方看到错误就不会重配）。**只有 `keywords → keywords_32k` 被允许在线完成**，其他格式切换（crc↔keywords、反向降级）必须走重建。这正是选题里「在线升级词典路径」的源码依据。

<figure class="wiki-viz" data-viz="manticoresearch-settings-fnv-fields" data-kind="struct-layout" data-title="CSphIndexSettings 参与哈希的字段集合" data-steps="4"></figure>

### 它不解决什么

- **不比较 schema 内容本身。** `IsSameSettings` 单独用 `m_uSchemaHash != SchemaFNV(tSettings.m_tSchema)` 判 schema 变化，`sphGetSettingsFNV` 只管索引设置这一类字段。
- **不在线切换任意词典格式。** 除 `KEYWORDS → KEYWORDS_V2` 外，`CREATE RECONFIGURE` 直接拒绝。
- **不改磁盘 chunk 的物理格式。** 强制刷盘（`ForceDiskChunkResult`）把 RAM 段落成磁盘 chunk，但重配只是换运行期对象与设置，不重写已有 chunk 的倒排。
- **不在配置层做哈希。** `config_reloader.cpp` 的 `ReconfigureIndex` 只克隆表、补可变设置；FNV 比对发生在表侧 `IsSameSettings`。
- **不保证「零停机」的严格原子。** `ReconfigureResult` 用 `ScopedScheduler_c` 串行段把改动收拢，但刷盘失败会返回 `TABLE_UNUSABLE` / `TABLE_USABLE`，不是静默继续。

### 上下游是谁

- **上游**：`HandleMysqlReconfigure`（SQL `ALTER RECONFIGURE`）与 `config_reloader.cpp::ReconfigureIndex`（配置重载）把新配置装进 `CSphReconfigureSettings`，再调 `IsSameSettings`。
- **下游**：`ReconfigureResult` 换 tokenizer、dict、field filter，调 `Setup(tSetup.m_tIndex)`、`SetTokenizer`、`SetDictionary`、`SetFieldFilter`、`RaiseAlterGeneration`、`AlterSave(false)`，必要时 `SaveMeta()`。
- **协作方**：`MutableIndexSettings_c::HasSettings/IsSet` 表示可变设置是否需要下发到磁盘 chunk（`SetChunkRuntimeSettings`）；`GetSettingsFNV` 由 tokenizer/dict 各自实现。

## 数据结构长什么样

### CSphReconfigureSettings 与 CSphReconfigureSetup

两个结构一一对应但角色不同。`CSphReconfigureSettings` 是「新配置」：装 `CSphTokenizerSettings`、`CSphDictSettings`、`CSphIndexSettings`、`CSphFieldFilterSettings`、`CSphSchema`、`MutableIndexSettings_c`，加一个 `m_bChangeSchema` 开关。`CSphReconfigureSetup` 是「待安装的成品」：装已创建好的 `TokenizerRefPtr_c m_pTokenizer`、`DictRefPtr_c m_pDict`、`CSphIndexSettings m_tIndex`、`std::unique_ptr<ISphFieldFilter> m_pFieldFilter`、`CSphSchema m_tSchema`、`MutableIndexSettings_c m_tMutableSettings`，同样带 `m_bChangeSchema`。**前者是配置描述，后者是可直接替换的运行对象**——`CreateReconfigure` 就是从前者的配置文件造出后者的实例。

### DictFormat_e 的三种格式

`DictFormat_e` 枚举三值：`CRC`（把词压成 64 位哈希）、`KEYWORDS`（保留词串、32KB 以内）、`KEYWORDS_V2`（关键词最大宽度更大）。`DictFormatName` 把它们映成字符串 `crc` / `keywords` / `keywords_32k`，`ParseDictFormat` 从字符串反解。`GetKeywordBufSize` / `GetKeywordMaxStoredBytes` 按格式决定关键词缓冲宽度，`CSphDictSettings::SetDictFormat` / `GetDictFormat` / `IsWordDict` 提供统一入口。**这三种格式就是 `bDictFormatChanged` 判据的取值域**，也是在线升级规则的作用对象。

### RtActionResult_e 三态与 MutableName_e

`RtActionResult_e` 三值：`OK`（重配成功）、`TABLE_UNUSABLE`（发布失败、表要摘除）、`TABLE_USABLE`（元数据未提交但表仍可用，binlog 保留待恢复）。调用方 `HandleMysqlReconfigure` 据此决定报错文案，甚至 `g_pLocalIndexes->Delete(tStmt.m_sIndex)`。`MutableName_e` 是可变设置的枚举（如 `GLOBAL_IDF`），`MutableIndexSettings_c::HasSettings()` 看 `m_dLoaded` / `m_dRemoved` 是否有位，`IsSet(eOpt)` 查某个具体选项；`ReconfigureResult` 里 `m_tMutableSettings.Combine` 把新设置合进运行时，再逐个 disk chunk 下发。

把三条数据通路并在一起看：配置改动先进 `CSphReconfigureSettings`，`IsSameSettings` 用 FNV 判变后让 `CreateReconfigure` 造出 `CSphReconfigureSetup`；若无需变化，`Setup` 保持原对象不动；若有变化，`ReconfigureResult` 把 `Setup` 里的成品换进去并抬代。**整条链的核心不变量是「要么完全不变，要么换一整套配套对象，绝不出现半新半旧的 tokenizer/dict 组合」。** 这个不变量之所以重要，是因为 tokenizer 与 dict 之间有强耦合：dict 创建时要拿到 tokenizer，多词形式过滤链要挂到 tokenizer 上，query tokenizer 又从新 tokenizer 派生，bigram filter 也依赖它的词表。如果只换 dict 不换 tokenizer，或者只换 tokenizer 不重建 field filter，索引就会出现「索引期按新规则切词、查询期按旧规则切词」的错位，结果是查询明明看着命中却查不到文档。`CSphReconfigureSetup` 把 tokenizer、dict、field filter、index settings、schema、mutable settings 一并装齐，就是为了让替换动作只有「整包换」这一种可能。代价是即使只有一个布尔开关变了，也要重建整套对象并强制刷盘一次——但这正是「正确性优先于重配延迟」的体现。读者可以把它类比成一次原子的配置发布：新版本的所有依赖都先准备好，切换时一把换掉，旧版本的在途操作靠代数检查自动失效。还有一个容易被忽略的字段是 `CSphReconfigureSettings::m_bChangeSchema`，它不在任何一个 FNV 里，而是作为「是否需要换 schema」的显式开关；`IsSameSettings` 先检查它再决定是否调 `SchemaFNV`，因此 schema 判变与设置判变是两条独立但并列的路径，最终都汇入 `tSetup` 这一个成品结构。

## 怎么实现的

### 第一步：入口装配置

`HandleMysqlReconfigure` 先检查 `IsConfigless()`（RT 模式不支持 `ALTER RECONFIGURE`），用 `GetServed(tStmt.m_sIndex)` 取表并 `ServedDesc_t::IsMutable` 校验可变性，然后 `PrepareReconfigure(szIndex, tSettings, &dWarnings, sError)` 从配置里填出 `CSphReconfigureSettings`。`WIdx_T<RtIndex_i*> pRT {pServed}` 拿写锁，进入 `IsSameSettings`。**入口层只负责「把文本配置变成结构」与「拿锁」，不做判变。**

### 第二步：IsSameSettings 先比 schema

`RtIndex_c::IsSameSettings` 一开始 `bSame = true`；若 `tSettings.m_bChangeSchema && m_uSchemaHash != SchemaFNV(tSettings.m_tSchema)`，就把新 schema 记入 `tSetup.m_tSchema`、置 `m_bChangeSchema = true`、`bSame = false`。随后调 `CreateReconfigure`，把 `IsStarDict(bWordDict)`、`GetDictFormat()`、旧 `m_pFieldFilter`、旧 `m_tSettings`、tokenizer/dict 的 `GetSettingsFNV()`、`GetMaxCodepointLength()`、`GetMemLimit()` 与 `bSame` 全部传进去。**schema 判变与设置判变分成两段，但合流到同一个 `CreateReconfigure`。**

### 第三步：CreateReconfigure 的升级门禁

`CreateReconfigure` 先算 `eNewDictFormat = tSettings.m_tDict.GetDictFormat()` 与 `bDictFormatChanged`，再算 `bUpgradeToKeywordsV2`。若格式变了且不是 `KEYWORDS → KEYWORDS_V2`，用 `DictFormatName` 拼出「changing dict from X to Y is not supported by RECONFIGURE」塞进 `sError` 并 `return true`（true 在这里表示「不需要重配，但因为出错」——调用方还会检查 `sError.IsEmpty()`）。**这是在线词典升级的唯一入口门禁**，其他格式切换被挡在重建路径。

### 第四步：按新配置重建 tokenizer 与词典

门禁过后，`Tokenizer::Create(tSettings.m_tTokenizer, ..., GetMaxTokenBytes(eNewDictFormat))` 按新设置造 tokenizer；再按 `tSettings.m_tDict.IsWordDict()` 选 `sphCreateDictionaryKeywords` 或 `sphCreateDictionaryCRC` 造 dict；接着 `Tokenizer::AddToMultiformFilterTo` 挂多词形式，处理 bigram 词表与 `m_bIndexExactWords` 的自动修正（有形态学或词形文件时才需要 exact words）。**「先 tokenizer、后 dict、再过滤器链」的次序是硬依赖**：dict 的创建要拿到 tokenizer，bigram 的展开也要 tokenizer。

### 第五步：九项哈希与过滤器比对

`CreateReconfigure` 取新 tokenizer/dict 的 `GetSettingsFNV()` 与 `GetMaxCodepointLength()`，取新旧 `sphGetSettingsFNV`，再比 field filter：两边各自把 `m_dRegexps` 每条 `sphFNV64` 后 `Uniq()`、整体再哈希，比较 `uMyFF == uNewFF` 得 `bReFilterSame`；`bPreprocessorSame` 比较 preprocessor 枚举，并据此决定是否复用旧 filter（`pFieldFilter->Clone()`）还是重建 regexp/ICU/jieba 链。最后九项判据任一成立就 `Leak()` 出新 tokenizer/dict 填进 `tSetup` 并返回 false；全相同才返回 true。**`Leak()` 把所有权从局部智能指针转给 `tSetup`，让成品活到安装阶段。**

### 第六步：ReconfigureResult 的串行替换

`ReconfigureResult` 用 `ScopedScheduler_c tSerialFiber(m_tWorkers.SerialChunkAccess())` 串行化，先 `ForceDiskChunkResult()` 把 RAM 段刷成磁盘 chunk（失败就返回该结果）；然后按顺序：`SetSchema`、`m_tMutableSettings.Combine` + `SetMemLimit` + 逐 chunk `SetChunkRuntimeSettings`、`Setup(tSetup.m_tIndex)`、`SetTokenizer`、`SetDictionary`、`SetFieldFilter`、`SetupQueryTokenizer()`、`m_pTokenizerIndexing = m_pTokenizer->Clone(SPH_CLONE_INDEX)` 并追加 bigram filter。最后 `AlterSave(false)`、`RaiseAlterGeneration()`；若 binlog 开关变了还 `m_iSavedTID = m_iTID = ...; SaveMeta()`。**刷盘在前、换对象在中、抬代与元数据在后**，三步顺序保证切换后新写入用新配置、旧事务因代数不符被拒。

### 第七步：结果三态的调用方语义

`HandleMysqlReconfigure` 见 `ReconfigureResult != OK` 时：`TABLE_USABLE` 报「metadata was not committed, table remains available, binlog retained for recovery」；其他情况报「TABLE UNUSABLE」并从 `g_pLocalIndexes` 删表。另一条 `HandleMysqlAlter` 路径在成功后还会看 `tSetup.m_tMutableSettings.IsSet(MutableName_e::GLOBAL_IDF)`，若全局 IDF 路径变了就 `PrereadGlobalIDF` + `RotateGlobalIdf`。**三态把「失败但表还能用」与「失败且必须摘表」区分开**，避免一刀切停服。

### 第八步：配置重载侧的旁路

`config_reloader.cpp::ReconfigureIndex` 走的是另一条路：`MakeFullClone` 克隆已服务的表，`ConfigureLocalIndex` 用新配置填克隆，成功后 `WIdx_c pIdx{pAlreadyServed}`，只 `SetMutableSettings(pClone->m_tSettings)` 与 `SetGlobalIDFPath(pClone->m_sGlobalIDFPath)`，把克隆放进 `m_hNewLocalIndexes`。`LoadLocalFromConfig` 里 `bReconfigured` 只看 expand keywords、file access、preopen、global IDF 四个字段。**配置层的「是否重载」判断是粗粒度的，真正细粒度的 FNV 判变留在表侧**。

## 一次操作里数据怎么变

以一次 `ALTER RECONFIGURE` 把词典从 `keywords` 升到 `keywords_32k`、同时打开 HTML strip 为例：

1. **装配置**：`HandleMysqlReconfigure` 从 SQL 解析出表与新配置，`PrepareReconfigure` 填出 `tSettings`，其中 `m_tDict` 的格式是 `KEYWORDS_V2`，`m_tIndex.m_bHtmlStrip = true`。
2. **取锁判 schema**：拿 `WIdx_T<RtIndex_i*>` 写锁，`IsSameSettings` 先比 `SchemaFNV`，schema 没变则 `bSame` 保持 true。
3. **升级门禁**：`CreateReconfigure` 算 `bDictFormatChanged = true`、`bUpgradeToKeywordsV2 = (KEYWORDS → KEYWORDS_V2) = true`，不是非法切换，`sError` 为空，继续。
4. **重建对象**：按新 tokenizer 设置造 `pTokenizer`，`IsWordDict()` 为真走 `sphCreateDictionaryKeywords`，得到关键词词典；挂多词形式，按需要修正 `m_bIndexExactWords`。
5. **算哈希判变**：`uTokHash` / `uDictHash` 对比旧值，`sphGetSettingsFNV(tIndexSettings)` 因 `m_bHtmlStrip` 从 false 变 true 而不同，`bDictFormatChanged` 也为 true。九项判据里至少三项成立。
6. **填 Setup**：`tSetup.m_pTokenizer = pTokenizer.Leak()`、`tSetup.m_pDict = tDict.Leak()`、`tSetup.m_tIndex = tSettings.m_tIndex`、`tSetup.m_pFieldFilter = std::move(tFieldFilter)`，返回 false（变了）。
7. **串行替换**：`ReconfigureResult` 进串行段，`ForceDiskChunkResult()` 先刷盘；`Setup(tSetup.m_tIndex)` 装新设置，`SetTokenizer` / `SetDictionary` / `SetFieldFilter` 换三件套，`SetupQueryTokenizer`、`AlterSave(false)`、`RaiseAlterGeneration()`。
8. **结果**：返回 `OK`，`tOut.Ok(0, warnings)`。此后新写入的词走 `keywords_32k` 词典，在途事务因 `GetIndexGeneration() != m_iAlterGeneration` 被 `Commit` 拒绝，必须重开事务。

<figure class="wiki-viz" data-viz="manticoresearch-settings-fnv-flow" data-kind="flow-chart" data-title="sphGetSettingsFNV 比较后的分支" data-steps="6"></figure>

<figure class="wiki-viz" data-viz="manticoresearch-settings-fnv-dict-upgrade" data-kind="state-diff" data-title="重配前后词典格式字段值的变化" data-steps="4"></figure>

贯穿这八步的不变量是：**配置变化先变成哈希差异，哈希差异再变成一整套新对象，最后在串行段里一次性替换并抬代。** 任何一步判定「没变」，都不会有对象被换掉，运行中的表保持原样。反过来看两种「看似变了其实没变」的情形：其一，运维在配置里把某个布尔开关显式写成与当前值相同，`m_bHtmlStrip` 打包进 `uFlags` 后哈希不变，九项判据全 false，`CreateReconfigure` 返回 true，没有任何对象重建；其二，只改了 `GLOBAL_IDF` 这类可变设置，`m_tMutableSettings.HasSettings()` 为真会触发重配，但 `ReconfigureResult` 只做 `Combine` 与逐 chunk 下发，不重建 tokenizer/dict。两种情形都不会抬代到让在途事务失效的程度之外——前者完全无操作，后者只更新可变配置。**「哈希判变」的价值就在于把「真的要换词典」与「只是配置文本变了」区分开**，避免运维一次无关的配置重写就触发一次昂贵的词典重建与刷盘。还有一种常见情形是 RECONFIGURE 与配置重载同时发生：前者走表侧的 `IsSameSettings` 做细粒度 FNV 比对，后者走 `config_reloader.cpp` 的粗粒度 `bReconfigured` 四字段判断；两条路径互不调用，但都最终落到 `SetMutableSettings` 与 `RaiseAlterGeneration` 这一类运行时更新上，不会彼此冲突。

## 关键取舍

**哈希快判 vs 逐字段精确比较。** 哈希把几十个字段折叠成 u64，快路径只需一次比较，代价是理论上有碰撞可能（FNV64 对配置字段的碰撞概率可忽略）；CreateReconfigure 仍逐项比九类输入，实际是「哈希做门、精确比对做裁决」。

**允许单向词典升级 vs 任意格式互转。** 只放行 `KEYWORDS → KEYWORDS_V2`，让用户能在线扩关键词容量，代价是其他格式变化必须走重建。把一个复杂的数据结构迁移限制在「加宽」这一个方向，是降低在线风险的有效办法。

**串行段内替换 vs 无锁热替换。** `ScopedScheduler_c` 把改动收进一个 fiber，避免与并发写入交错，代价是重配期间写入要等；换来的是不会出现半新半旧对象组合。

**强制刷盘在前 vs 先换对象再刷。** 先把 RAM 段落成磁盘 chunk，再换配置，保证磁盘上的段与旧词典配套、新配置只影响新写入；代价是重配可能触发一次磁盘写。

## 边界与常见误解

- **以为 `sphGetSettingsFNV` 会把所有设置都哈希进去，其实它只覆盖索引级设置字段**：schema 用 `SchemaFNV` 单独比，tokenizer/dict 各有自己的 `GetSettingsFNV`，field filter 的正则另做哈希。
- **以为任何词典格式都能在线切，其实只有 `KEYWORDS → KEYWORDS_V2` 被放行**：其他变化会被 `CreateReconfigure` 塞错误并返回，调用方看到 `sError` 不为空就不重配。
- **以为 `CreateReconfigure` 返回 true 就代表「配置一致」，其实它也可能因为门禁拒绝或对象创建失败而返回 true**：调用方必须再查 `sError.IsEmpty()` 才能确认没变。
- **以为 `ALTER RECONFIGURE` 在任何模式都能用，其实 `IsConfigless()` 为真时直接报「not supported in RT mode」**：配置less（纯 RT）表不支持这条路径。
- **以为重配后旧事务能继续提交，其实 `RaiseAlterGeneration()` 抬代后 `Commit` 里 `GetIndexGeneration()!=m_iAlterGeneration` 会拒绝**：在途事务必须重开。
- **以为 `TABLE_USABLE` 和 `TABLE_UNUSABLE` 都意味着表坏了，其实前者是「元数据未提交但表仍可用、binlog 保留待恢复」**：调用方据此决定是报错还是删表。
- **以为配置重载也走 FNV 细粒度判变，其实 `config_reloader.cpp` 的 `bReconfigured` 只比较 expand keywords、file access、preopen、global IDF 四个字段**：细粒度 FNV 判变发生在表侧 `IsSameSettings`。
- **以为重配会重写磁盘 chunk 的倒排格式，其实 `ForceDiskChunkResult` 只是把 RAM 段刷成 chunk**：已有 chunk 的倒排不被重写，新词典只作用于新写入。

## 源码落点

哈希与比对在 `src/sphinxrt.cpp` 的 `sphGetSettingsFNV` / `SchemaFNV` / `CreateReconfigure` / `IsSameSettings` / `ReconfigureResult` / `RaiseAlterGeneration` / `IsStarDict`，类型定义在 `src/sphinxrt.h` 的 `CSphReconfigureSettings` / `CSphReconfigureSetup` / `RtActionResult_e` / `IsSameSettings` / `Reconfigure` / `ReconfigureResult`。格式枚举与可变设置位在 `src/indexsettings.h` 的 `DictFormat_e` / `CRC` / `KEYWORDS` / `KEYWORDS_V2` / `MutableName_e` / `HasSettings` / `IsSet` / `GetDictFormat`，字符串互转在 `src/indexsettings.cpp` 的 `DictFormatName` / `ParseDictFormat`。SQL 入口在 `src/searchd.cpp` 的 `PrepareReconfigure` / `HandleMysqlReconfigure` / `ReconfigureResult` / `MutableName_e`，配置重载在 `src/config_reloader.cpp` 的 `ReconfigureIndex` / `SetMutableSettings` / `SetGlobalIDFPath`。两侧 FNV 定义在 `src/tokenizer/tokenizer.h` 的 `ISphTokenizer` / `GetSettingsFNV` 与 `src/dict/dict_base.h` 的 `CSphDict` / `GetSettingsFNV`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：ALTER RECONFIGURE](https://manual.manticoresearch.com/Updating_table_data/ALTER/RECONFIGURE)
- [Manticore 官方手册：词典与分词](https://manual.manticoresearch.com/Creating_a_table/Native/Plain_table#dict)

## 与主核 / AI 的关系

这一页对应「配置指纹 + 幂等重配」这一通用模式：把一组配置压成哈希，只有指纹变化才触发昂贵的对象重建，重建时一次性替换全套相互依赖的对象。对 agent 系统来说，模型配置、工具集、检索词典常常是一组耦合对象；运行时改配置时，最危险的就是只换其中一个而留下半新半旧组合。Manticore 给出三条可借鉴的纪律：**用哈希做门、用逐项比对做裁决**（快路径便宜、关键处精确）、**把可在线迁移限制在单向扩宽**（`keywords → keywords_32k`）、**在串行段里先落盘再换对象再抬代**（在途操作因代数不符自动失效，不会跨配置混写）。
