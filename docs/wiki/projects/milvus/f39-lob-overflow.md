---
project: milvus
feature: lob-overflow
title: 大对象与长文本的溢出处理：TEXT 字段的内联值与 LOB 外置
page_type: feature
schema_version: 2
refs:
  - path: internal/compaction/lob_compaction.go
    symbols: [LOBCompactionStrategy, GetForcedStrategy, DecideLOBStrategyFromManifest, MergeLOBFiles, DefaultTextInlineThreshold, LOBCompactionContext]
  - path: internal/storagev2/packed/ffi_common.go
    symbols: [LobFileInfo, AddLobFilesToTransaction]
  - path: internal/storagev2/packed/segment_writer_ffi.go
    symbols: [TextColumnConfig, RewriteMode, SegmentWriterConfig]
  - path: internal/core/src/storage/Util.h
    symbols: [VisitTextFieldDataFromManifest, GetTextFieldDatasFromManifest]
  - path: internal/datacoord/gc/lob.go
    symbols: [lobManifestCache, lobManifestCacheEntry]
---

# 大对象与长文本的溢出处理：TEXT 字段的内联值与 LOB 外置

## 先讲个场景

你往一个带 TEXT 字段的集合里插两批数据：第一批是几百字的商品简介，第二批是一篇两百 KB 的长文档。查询拿到结果时，两批文本都正常返回，看起来没什么区别。但你去对象存储里看段文件，却发现两批数据的落点完全不同——短简介老老实实躺在段的主列文件里，长文档却出现在另一个叫 `lobs` 的目录下，主列里只留了一个很小的引用。

更让人困惑的是压缩之后的表现。你把这两个段和其他段合并，压缩完成后发现：短文本所在的列文件被重写了一遍，而长文档那个 LOB 文件原地没动，只是段的 manifest 里多了一条指向它的记录。有些压缩任务下，连 manifest 都不改，LOB 文件彻底不被碰；另一些压缩任务下，长文档又被从 LOB 文件里读出来、重新编码写进新分区。

这三种表现不是 bug，而是 `LOBCompactionStrategy` 的三档策略在起作用。这一页就把这条链讲清楚：一个 TEXT 值凭什么决定留在列里还是外置、外置后的引用里到底装了什么、压缩时靠什么判定该复用还是重写、以及那些看起来像"引用计数"的现象背后真实的条件是什么。

## 一句话职责

Milvus 把超过内联阈值（默认 64 KiB）的 TEXT 值外置到分区 `lobs` 目录的 LOB 文件，主列里只留引用；压缩时由 `LOBCompactionContext` 依据压缩类型的强制策略或 manifest 中的空洞率，为每个 TEXT 字段决定 `LOBStrategyReuseAll`、`LOBStrategyRewriteAll` 或 `LOBStrategySkip`，决定 LOB 文件是原样复用、解码重写还是完全不处理。

## 机制是什么

### 内联与外置的分界：一个按字节数切的两档结构

`internal/core/src/storage/Util.h` 的注释把编码形态写得直白：Milvus 写出的 TEXT 列存的是 LOB 编码的 cell，一个低于内联阈值（默认 64 KiB）的值以一个标记字节（`marker byte`）开头、值本身紧跟其后内联存放；超过阈值的值则是一个指向分区 LOB 文件的引用。用普通 manifest reader 读这一列，拿到的是这些编码后的 cell；要用 `VisitTextFieldDataFromManifest` 才能把两种形态都解析成逻辑上的 UTF-8 值。

这个切分的目的很实际：绝大多数文本很短，如果每个值都外置成独立文件，段里会多出海量小文件，读一行文本要多一次对象存储访问。把小值内联，让"小行不付额外 I/O 开销"；把大值外置，让"大行不把主列撑成几倍"。阈值默认由 `DefaultTextInlineThreshold = 65536` 给出，也可以通过 `getTextInlineThreshold` 读 `dataNode.text.inlineThreshold` 配置覆盖，配了非正数时回落到默认值。

### 三个独立旋钮，不是一个阈值

外置链路不只有内联阈值。`getTextMaxLobFileBytes` 读 `TextMaxLobFileBytes`，默认 64 MiB，限制单个 LOB 文件写多大——写满了就换下一个文件，这也是 `LobFileInfo` 里会有多个文件、每个都要分别记账的原因。`getTextFlushThresholdBytes` 读 `TextFlushThresholdBytes`，默认 16 MiB，控制写缓冲攒到多少就刷一次。三个参数通过 `TextColumnConfig` 一起传给段的 writer，分别管"多大的值外置""一个文件最多装多少""多久刷一次"，互不替代。

### 三档压缩策略，而不是"共享就复制"

`LOBCompactionStrategy` 只有三个值：`LOBStrategyReuseAll`（LOB 文件不动，只在输出 manifest 里登记引用）、`LOBStrategyRewriteAll`（把 TEXT 从源端解码出来，按输出分区重新编码写入新的 LOB 文件）、`LOBStrategySkip`（完全不处理 LOB）。这里的判定单位是**字段**：`Decisions` 是一个 `FieldID → LOBCompactionDecision` 的映射，同一个段里不同 TEXT 字段可以走不同策略。

值得强调的是，源码里没有"共享块复制一份、独有块直搬"这样的分支。真正的分界是"整批 LOB 文件是否原样复用"：复用时连引用都不重新编码，只在 manifest 层把多个段的引用合并、按比例更新有效行数；重写时则把值解码出来重新走一遍内联/外置编码。把这两者理解成"引用计数决定命运"会读错代码——判定依据是空洞率与压缩类型，不是引用计数。

### 空洞率：优雅降级的判定公式

`DecideLOBStrategyFromManifest` 里的公式是 `hole_ratio = 1 - Σ(valid_rows) / Σ(total_rows)`。每个 LOB 文件在 manifest 里记着自己装了多少行（`TotalRows`）和其中多少行还有效（`ValidRows`），把同一字段的所有文件加起来，就能算出这批 LOB 数据里有多少行已经被删除或过期。空洞率超过阈值（默认 `DefaultLOBHoleRatioThreshold = 0.30`，可由 `LOBHoleRatioThreshold` 配置覆盖）就走 `LOBStrategyRewriteAll`，否则走 `LOBStrategyReuseAll`。

这个设计的高明处在于它不读正文：判断"要不要重写"只需要 manifest 里的两个计数，不用打开任何一个 LOB 文件。一个删了九成数据的 LOB 文件，重写能省下大量空间；一个几乎没删的，重写纯属浪费 I/O。这套判定把"大对象很贵、能不读就不读"贯彻得很彻底。

### 上下游是谁

- **上游**：段写入侧按 `TextColumnConfig` 决定内联还是外置、写哪个 `lobs` 目录；压缩任务通过 `CollectLobFilesFromManifests` 把所有源段的 manifest 展开成 `LobFileInfo` 列表。
- **本层**：`LOBCompactionContext` 收集各段 LOB 文件和行统计，`SetCompactionType` 录入压缩类型，`ComputeStrategies` 算出每字段策略，`GetTextColumnConfigs` / `GetSourceTextColumnConfigs` 给 writer 配上对应的编码参数。
- **下游**：`AddLobFilesToTransaction` 把合并后的 LOB 文件引用写回输出 manifest；读侧 `VisitTextFieldDataFromManifest` 解析内联值与外置引用；GC 侧 `lobManifestCache` 缓存 manifest 里的 LOB 文件信息，判断哪些文件已无引用可回收。

<figure class="wiki-viz" data-viz="milvus-lob-inline-scale" data-kind="space-scale" data-title="内联小值与外置大值的占用切分：阈值决定了行内是否付引用开销"></figure>

## 数据结构长什么样

### LobFileInfo：LOB 文件的五行记账

`internal/storagev2/packed/ffi_common.go` 里的 `LobFileInfo` 有五个字段：`Path`（LOB 文件的相对路径）、`FieldID`（属于哪个字段）、`TotalRows`（文件装的总行数）、`ValidRows`（其中有效行数）、`FileSizeBytes`（文件字节数）。`TotalRows` 与 `ValidRows` 是空洞率公式的原料，`FileSizeBytes` 服务于容量统计与 GC 排序。注意这是 manifest 层的记账单位——一个 TEXT 字段可能对应多个 LOB 文件，`AddLobFilesToTransaction` 会把它们逐个作为一个 `LoonLobFileInfo` 加进事务，一次提交写完。

### TextColumnConfig：writer 需要的六个参数

`internal/storagev2/packed/segment_writer_ffi.go` 里的 `TextColumnConfig` 包含 `FieldID`、`LobBasePath`、`InlineThreshold`、`MaxLobFileBytes`、`FlushThresholdBytes` 和 `RewriteMode`。前五个决定"往哪里写、按什么阈值写、写多大"，最后一个 `RewriteMode` 是压缩语义的开关：注释写得很清楚，`true` 表示输入是 LOB 引用、压缩时要解码再重写；`false` 表示输入已经被源侧解码过，writer 直接按常规编码写。这个布尔把"重写路径"和"源侧预解码路径"区分开，避免重复解码。

### LOBCompactionDecision 与 LOBCompactionContext

`LOBCompactionDecision` 记一个字段的判定结果：`FieldID`、`Strategy`、`OverallHoleRatio`、`TotalValidRows`、`TotalRows`。`LOBCompactionContext` 则是整个压缩任务的账本：`Decisions`（字段到决策）、`AllLobFiles`（段 ID 到 LOB 文件列表）、`MergedLobFiles`（复用字段的合并结果）、`SegmentRowStats`（每段的行数与被删行数）、`CompactionType`、`ForcedStrategy`、`IsForced`，以及 `DecodeTextFromSource`。`IsForced` 为真时，`ComputeStrategies` 直接跳过空洞率计算，用强制策略填充所有字段——这解释了为什么有些压缩任务根本不看 LOB 文件内容。

### 引用里到底装了什么

源码注释给出了一个很容易被猜错的事实：LOB 引用只包含文件 ID 和行偏移，读端从输出 manifest 的分区 base 重建 LOB 目录。也就是说，引用并不是"偏移 + 长度"的自描述指针——它不携带字节长度，长度信息在 LOB 文件自己的记录里。这一点直接决定了 `ForceRewriteAllAcrossPartitionBases` 的必要性：一旦输入和输出不在同一个分区命名空间，同样的文件 ID 会在另一个目录下解析出完全不同的文件，必须强制重写。

### 分区命名空间与路径约定

`GetTextColumnConfigs` 的注释写明了路径规则：分区级 base 是 `{root}/insert_log/{coll}/{part}`，每个字段的 LOB 目录是 `{partitionBasePath}/lobs/{field_id}`。`LOBSourcePartitionBaseMismatch` 会把每个源 manifest 解出 base 路径，与输出 base 比较；只要有一个不一致就返回 `true`，触发跨分区重写。路径在这里不是装饰，而是引用的解析上下文——同一个引用放到不同分区 base 下指向的是不同文件。

### 五个字段如何协同回答三个问题

把 `LobFileInfo` 的五个字段拆开看，它们其实在回答三个不同的问题。`Path` 与 `FieldID` 回答"这是哪个字段的哪个文件"，是定位维度；`TotalRows` 与 `ValidRows` 回答"这批数据还有多少活着"，是决策维度；`FileSizeBytes` 回答"这个文件多大"，是容量与回收排序维度。空洞率只用中间两个，GC 取舍主要看后一个，而 REUSE_ALL 的引用合并要求前两个完全一致才能按路径去重。这个分工解释了一个细节：为什么 `MergeLOBFiles` 用 `Path` 做键、累加 `ValidRows`、原样保留 `TotalRows`——它要合成的是一条"同一个文件现在被多少段引用、仍有多少有效行"的记录，`TotalRows` 是文件固有属性，不应随引用数翻倍。反过来，`DecideLOBStrategyFromManifest` 遇到同一路径出现在多个段会报警告，因为正常不变量下一个 LOB 文件只属于一个段，多段引用意味着文件被意外共享或 manifest 记账出错。

<figure class="wiki-viz" data-viz="milvus-lob-ref-graph" data-kind="graph-relate" data-title="行内引用指向 LOB 文件的关系：引用只带文件 ID 与行偏移"></figure>

## 怎么实现的

### 第一步：写入期决定内联还是外置

段写入时，每个 TEXT 列按 `TextColumnConfig` 编码。`getTextInlineThreshold` 给出阈值：值小于它，写成以 `marker byte` 开头的内联 cell；值大于它，写成指向 LOB 文件的引用，由 `MaxLobFileBytes` 和 `FlushThresholdBytes` 控制文件滚动与刷盘。这一步发生在压缩之前，是"溢出处理"的本源——所谓外置，就是让主列只保留能定位到正文的最小信息。

### 第二步：从 manifest 收集 LOB 文件信息

压缩开始时，`CollectLobFilesFromManifests` 遍历 `segmentID → manifestPath` 映射，对每个非空 manifest 调 `packed.GetManifestLobFiles`，展开成 `map[int64][]packed.LobFileInfo`。`AddSegmentLobFiles` 把结果按段记进 `AllLobFiles`。同时，`GetTEXTFieldIDsFromSchema` 从 schema 里挑出 `DataType_Text` 的字段 ID，`GetTEXTFieldIDsFromLOBFiles` 从 LOB 文件列表里挑出字段 ID——两个来源取并集，保证既不漏掉 schema 里声明但还没写数据的字段，也不漏掉只在旧文件里出现的字段。

### 第三步：按压缩类型定强制策略

`SetCompactionType` 调 `GetForcedStrategy`，它是一张switch 表：聚类压缩与分区键聚类压缩强制 `LOBStrategyRewriteAll`（数据被重新分区）；排序压缩与分区键排序压缩强制 `LOBStrategyReuseAll`（行序变了但分区 base 没变）；schema 版本提升压缩强制 `LOBStrategyReuseAll`（只物化新列，TEXT 数据不动）；mix 压缩输出多段时强制 `LOBStrategyRewriteAll`（引用不能被复制到多个 manifest，否则 `ValidRows` 会被放大），输出单段时不强制；L0 删除压缩强制 `LOBStrategySkip`（只应用删除日志，段 LOB 引用不变）。命中强制项就置 `ForcedStrategy` 与 `IsForced`。

### 第四步：没有强制项时算空洞率

未命中强制策略时，`ComputeStrategies` 把所有段的 LOB 文件摊平，对每个字段调 `DecideLOBStrategyFromManifest`。该函数按 `FieldID` 过滤，累加 `ValidRows`；对 `Path` 用 `seenFiles` 去重，同一路径只计一次 `TotalRows`；若发现同一路径被多个段引用，打一条 "LOB file referenced by multiple segments, invariant violation" 警告。最后用公式算 `holeRatio`，大于等于阈值则 `Strategy = LOBStrategyRewriteAll`，否则 `LOBStrategyReuseAll`，结果写进 `Decisions`。

### 第五步：REUSE_ALL 下合并引用并更新有效行数

`GetReuseAllLobFilesWithUpdatedStats` 按段遍历，先取 `SegmentRowStats`，算出存活率 `1 - DeletedRows/TotalRows`（下限截到零），再把每个复用字段的 LOB 文件 `ValidRows` 乘上这个比例。`MergeLOBFiles` 则按文件路径建映射：同一路径只保留一份，把各段的 `ValidRows` 累加，得到合并后的引用列表。这里有一个必须接受的近似：源码显式假设删除行在各 LOB 文件间均匀分布，因为精确追踪每文件删了多少行的代价太高。

### 第六步：REWRITE_ALL 下配置 writer

跨分区或高空洞率时，`GetTextColumnConfigs` 为每个需要重写的字段生成 `TextColumnConfig`，`LobBasePath` 指向输出分区的 `lobs/{field_id}`，`RewriteMode` 设为 `!DecodeTextFromSource`。若输入已经在源侧被解码过，`ForceRewriteAllAcrossPartitionBases` 会把 `DecodeTextFromSource` 置真，`GetSourceTextColumnConfigs` 则生成指向源分区的 LOB 目录配置，让 reader 先用源 base 解出正文，writer 再用输出 base 重新编码——这是一个"先按源上下文解码、再按目标上下文编码"的两段式搬迁。

### 第七步：把合并结果写回 manifest

`ApplyLobCompactionToManifests` 检查 `HasTEXTFields` 与 `HasReuseAllFields`，只对有复用字段的情况动手。`GetReuseAllLobFilesWithUpdatedStats` 取出带更新后统计的引用，`WriteLobFilesToManifest` 转调 `packed.AddLobFilesToTransaction`，后者打开一个 `LOON_TRANSACTION_RESOLVE_FAIL` 事务，逐条 `loon_transaction_add_lob_file`，一次提交产出新版本的 manifest 路径。LOB 文件本身从头到尾没有被打开过。

### 第八步：读侧与 GC 侧的闭环

读端用 `VisitTextFieldDataFromManifest` 解析两种 cell：内联值直接返回，外置引用按 manifest 的分区 base 找到 LOB 文件再取正文；`GetTextFieldDatasFromManifest` 是批量取版本。GC 侧 `lobManifestCache` 以 manifest 路径为键缓存 `LobFileInfo` 列表，条目带 `cachedAt` 时间戳与 TTL，命中就直接返回，未命中才走 `GetManifestLobFilesAsync`，这样每一轮 GC 不必反复做 FFI 调用。缓存的失效与重建，是"LOB 文件何时能安全回收"的基础。

<figure class="wiki-viz" data-viz="milvus-lob-strategy-fork" data-kind="flow-chart" data-title="压缩策略判定分支：先看强制策略，再算空洞率，决定复用、重写还是跳过"></figure>

## 一次操作里数据怎么变

看一个具体例子：段 A 有一个 TEXT 字段，正文是三篇长文，各自超过 64 KiB，写进一个 LOB 文件 `lobs/101/0`，`TotalRows = 3`、`ValidRows = 3`；另有几条短简介内联在主列。随后其中一篇长文被删除，段 A 与段 B 做一次 mix 压缩（输出单段，不强制策略）。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 写入段 A | 主列含 3 个引用 + 短文本内联值 | 长文进 `lobs/101/0` |
| 1 | 删除一行 | manifest 里该行标记删除 | LOB 文件本身不变 |
| 2 | `CollectLobFilesFromManifests` | `LobFileInfo{3, 3}` | 展开段 A、B 的 manifest |
| 3 | `SetCompactionType(Mix, 2, 1)` | `IsForced = false` | 单输出不强制 |
| 4 | `DecideLOBStrategyFromManifest` | `holeRatio = 1 - 3/3 = 0` | 低于 0.30 |
| 5 | `Strategy = ReuseAll` | `Decisions[101] = ReuseAll` | LOB 文件不重写 |
| 6 | `SetSegmentRowStats(A, 3, 1)` | 存活率 `1 - 1/3 = 0.667` | 按比例更新 |
| 7 | `GetReuseAllLobFilesWithUpdatedStats` | `ValidRows = 3 × 0.667 = 2` | 近似值，向下取整 |
| 8 | `AddLobFilesToTransaction` | 新 manifest 登记 `ValidRows = 2` | 一次事务提交 |
| 9 | GC 扫描 | `lobManifestCache` 命中 | 文件仍有 2 行有效，不回收 |

第 4 步值得停一下：空洞率算的是 0，而不是 1/3。因为 `TotalRows` 和 `ValidRows` 都来自 manifest 里 LOB 文件的记账，删除发生时 manifest 里这两个计数还没被更新——更新是在压缩的第 7 步才做的。如果拿压缩后的有效行数反推，会得到错误的空洞率，进而选错策略。这正是"决策读 manifest、不读正文"这条纪律的Direct后果。

第 7 步的 `ValidRows = 2` 是一个按比例摊派的估计值：删掉的那一行可能根本不在这个 LOB 文件里，也可能就在这里。源码选择用段级存活率统一乘，接受这个误差，换取不必逐行追踪删除来源的代价。对 GC 来说这个近似是安全的：它只会让文件晚一点被回收，不会提前删掉还有引用的文件。

第 8 步之后，输出段的主列里写的仍然是那三个引用——它们指向的还是同一个 LOB 文件。所谓"指针随行搬迁"在这里体现为：行被压缩重写到新段，引用作为列值被一起写过去；由于分区 base 没变，引用里的文件 ID 与行偏移不需要改写。只有跨分区的场景才会触发 `ForceRewriteAllAcrossPartitionBases`，把正文真的搬一遍。

把整条链连起来看，这一步的收益来自"引用是极小的定长值"。一次 mix 压缩重写三行 TEXT，若每行都把两百 KB 正文读出来再写回去，就是六百 KB 的对象存储读加六百 KB 的写；走复用路径时，读写正文都是零，只在 manifest 里改了一个记账数字。对包含 millions 级长文本的大段，这个差别直接决定压缩任务能否在预算时间内完成。代价是有效行数变成估计值，GC 回收略微保守——用一点空间上的不精确，换取大对象路径上完全不碰正文，这正是溢出处理的核心经济学。

## 关键取舍

**内联还是外置，用字节数一刀切。** 阈值以下的值不付任何额外 I/O，代价是大值会让主列膨胀；阈值以上的值外置，代价是读一行要多一次对象存储访问。用 `marker byte` 区分两种形态，让同一列能混装，代价是读端必须能同时解析两种 cell——这正是 `VisitTextFieldDataFromManifest` 存在的理由。

**REUSE_ALL 用近似统计换"不读正文"。** 空洞率只靠 manifest 里的两个计数，复用时 `ValidRows` 按段级存活率等比缩放。这套近似让压缩在绝大多数情况下完全不碰 LOB 文件，代价是有效行数不精确，GC 回收会偏保守。对大对象来说，"少一次对象存储读"比"精确的引用计数"值钱得多。

**跨分区必须重写，不接受"引用重定位"。** 引用只带文件 ID 与行偏移，目录靠分区 base 重建，所以跨分区搬运无法只改引用——必须先把正文按源 base 解出来，再按目标 base 写回去。这用一个强制策略 `ForceRewriteAll` 换取了引用的极小体积，代价是聚类压缩这类会重新分区的操作必然重写所有大对象。

## 边界与常见误解

- **误解：外置引用带"偏移与长度"，搬迁只需改指针。** 源码注释明确写的是引用只含文件 ID 与行偏移，长度信息不在引用里；读端靠输出 manifest 的分区 base 重建 LOB 目录。所以搬迁能只改引用是有前提的——分区 base 不变。
- **误解：压缩时"共享块复制一份、独有块直搬"，由引用计数决定命运。** 没有这个分支。真实判定是 `GetForcedStrategy` 的强制策略或 `DecideLOBStrategyFromManifest` 的空洞率，粒度是字段不是块。
- **误解：一个 LOB 文件被多段共享是正常情形。** `DecideLOBStrategyFromManifest` 遇到同一路径出现在多个段时会打 "invariant violation" 警告——这说明系统设计上期望一个 LOB 文件只属于一个段，`MergeLOBFiles` 的按路径累加只是为 REUSE_ALL 合并引用服务的兜底。
- **误解：内联阈值对所有长文本字段生效。** 这套机制针对的是 `DataType_Text` 字段，不是任意 VarChar；普通 VarChar 走的是变长字符串编码路径，不产生 LOB 文件。
- **误解：`DefaultTextInlineThreshold` 是写死的。** 它只是默认值，运行时由 `getTextInlineThreshold` 读 `dataNode.text.inlineThreshold`，配了非正数才回落。
- **误解：REUSE_ALL 下 `ValidRows` 是精确计数。** 它是段级存活率乘出来的近似值，源码注释承认假设删除在各文件间均匀分布；结果是 GC 偏保守，不会误删。
- **误解：L0 删除压缩会更新 LOB 引用。** `GetForcedStrategy` 对 `Level0DeleteCompaction` 返回 `LOBStrategySkip`，LOB 完全不处理，删除只体现在删除日志里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/compaction/lob_compaction.go` | `GetForcedStrategy` / `DecideLOBStrategyFromManifest` | 三策略判定与空洞率计算 |
| `internal/compaction/lob_compaction.go` | `LOBCompactionContext` / `MergeLOBFiles` | 决策账本与 REUSE_ALL 引用合并 |
| `internal/storagev2/packed/ffi_common.go` | `LobFileInfo` / `AddLobFilesToTransaction` | LOB 文件五行记账与事务写回 |
| `internal/storagev2/packed/segment_writer_ffi.go` | `TextColumnConfig` / `RewriteMode` | writer 的内联阈值与重写开关 |
| `internal/core/src/storage/Util.h` | `VisitTextFieldDataFromManifest` | 读端解析内联值与外置引用 |
| `internal/datacoord/gc/lob.go` | `lobManifestCache` | GC 侧 LOB 文件信息缓存 |

## 参考

- [Milvus 源码仓库：lob_compaction.go](https://github.com/milvus-io/milvus/blob/master/internal/compaction/lob_compaction.go)
- [Milvus 文档： TEXT 字段与全文检索](https://milvus.io/docs/full-text_search.md)
- [Apache Arrow：变长二进制列的布局约定](https://arrow.apache.org/docs/format/Columnar.html#variable-size-binary-layout)

## 与主核 / AI 的关系

主核 `engine/db/` 把大字段（TOAST 类机制）外置到独立关系页，主元组里留一个指针，指针里带长度与压缩信息；Milvus 的 LOB 引用更轻，只带文件 ID 与行偏移，把"在哪里找到目录"的责任交给 manifest 的分区 base。两者都在解决"小行不付大值开销"，但一个把指针做成自描述结构，一个把指针做成上下文相关的短路。

对 agent 工程有三条可搬用的经验：其一，用阈值把值分成"内联"与"外置"两档，让绝大多数小数据零额外开销；其二，把"要不要重写"的判定建立在廉价的元数据计数上，而不是打开正文，这是大对象场景的核心性能纪律；其三，让引用的语义依赖显式上下文时，必须有跨上下文的强制重写路径，否则同一个引用会在不同目录下解析出错误的对象。
