---
project: elasticsearch
feature: compound-file-cfs
title: 复合文件 CFS：把小段的多个文件打成一个
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, USE_COMPOUND_FILE, getUseCompoundFile, useCompoundFile]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, getIndexWriterConfig, setUseCompoundFile, useCompoundFile]
  - path: server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java
    symbols: [LuceneFilesExtensions, CFS, CFE, SI, FDT, FDX, DVD, NVD]
  - path: server/src/main/java/org/elasticsearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, MetadataSnapshot, getMetadata, cleanupAndVerify]
---

# 复合文件 CFS：把小段的多个文件打成一个

## 先讲个场景

你往一个新索引里写 100 篇文档然后 refresh。Lucene 会生成一个很小的 segment，但它并不只写一个文件——字段信息、倒排、行存、DocValues、norms、段信息各有各的扩展名（`.fnm`、`.tim`、`.fdt`、`.dvd`、`.nvd`、`.si`…）。如果每次 flush 都产出一打文件，索引目录很快就会被成千上万个文件塞满：文件句柄耗尽、目录列举变慢、文件系统元数据成为瓶颈。复合文件（Compound File Section，CFS）解决的就是这件事——段小的时候把它的多个逻辑文件打包进一个 `.cfs`，再配一个 `.cfe` 记录各逻辑文件在包内的偏移。

这个问题在高频 refresh 的场景尤其突出：每隔一秒 flush 一个小段，每个段带十几个文件，几分钟就是几千个文件。文件系统对目录里文件数的敏感远超对文件大小的敏感——列目录、建 inode、查元数据都是按文件数付费。CFS 把"逻辑文件很多"与"物理文件很少"解耦，让 Lucene 内部的段结构保持丰富，同时让 OS 看到一个精简的目录。

ES 把 Lucene 的 `IndexWriterConfig.setUseCompoundFile` 暴露成索引设置 `index.use_compound_file`，默认开启。更有意思的是默认值不可随意关：代码里明确警告"只在测试中设为 false，生产环境可能造成严重问题"。理解"小段打包、大段拆开、开关默认开但带警告"，是理解 CFS 在 ES 里定位的前提。

## 一句话职责

CFS 把小 segment 的多个逻辑文件打包成一个 `.cfs` 文件并用 `.cfe` 记录内部偏移，减少文件句柄与目录元数据开销；ES 通过 `index.use_compound_file` 默认开启它，并在关闭时打警告。

## 机制是什么

### 一个段本来会产生多个文件

`LuceneFilesExtensions` 枚举列出了 Lucene 段里的几十种文件扩展名：`.si`（段信息）、`.fnm`（字段）、`.tim`/`.tip`（词项字典与索引）、`.fdt`/`.fdx`（行存数据与索引）、`.dvd`/`.dvm`（DocValues）、`.nvd`/`.nvm`（norms）、`.vec`/`.vex`（向量）等等。小段里几乎每种文件都有，但每个文件可能只有几 KB——文件数远超数据量。CFS 就是把这些"逻辑文件"塞进一个物理文件，让 OS 只看一个句柄。

### CFS 的两个文件各管一件事

`CFS("cfs", "Compound Files", false, true)` 是打包后的数据文件，`CFE("cfe", "Compound Files Entries", true, false)` 是条目表。注意 `CFS` 的 mmap 标志是 `true`——枚举里的注释很特别："Compound files are tricky because they store all the information for the segment. Benchmarks suggested that not mapping them hurts performance." 也就是基准测试表明不映射复合文件会伤性能，所以尽管它装着行存这类通常不 mmap 的内容，整体仍走内存映射。`CFE` 是元数据，`mmap=false`、metadata=true，打开目录时整体读入。

### 偏移表把逻辑文件映射到包内位置

`.cfe` 里记录每个逻辑文件的名字、在 `.cfs` 内的起始偏移与长度。Lucene 读一个逻辑文件时先查 `.cfe` 得到偏移，再在 `.cfs` 的对应区间读取——对上层 `Directory` 接口来说，逻辑文件看起来跟没打包时一样。这个间接层让"打包"成为纯存储布局决策，不影响索引读写逻辑。

### ES 的开关是索引级设置

`EngineConfig.USE_COMPOUND_FILE` 常量值是 `index.use_compound_file`，构造时 `indexSettings.getSettings().getAsBoolean(USE_COMPOUND_FILE, true)` 读取，默认 true。`getUseCompoundFile()` 把它暴露给 `InternalEngine.getIndexWriterConfig()`，后者 `iwc.setUseCompoundFile(useCompoundFile)` 传给 Lucene。所以 ES 自己不打包——它只是把索引设置翻译成 Lucene 的 writer 配置。

### 关闭时打警告不是随便写的

`InternalEngine.getIndexWriterConfig` 里 `if (useCompoundFile == false)` 打一条 warn："this should only be used in tests and can cause serious problems in production environments"。这与默认值 true 形成一套完整态度：CFS 是生产默认，关闭是测试专用逃生口。原因不难理解——生产索引若因关闭 CFS 产生海量小文件，句柄与目录元数据问题会直接暴露；测试里为了观察单个段文件、验证 codec 行为，才需要关掉它。

### 打包决策由 Lucene 按段大小做

ES 传的是"要不要允许复合文件"，真正的"这个段要不要打包"由 Lucene 在 flush/merge 时按段大小决定。段大时拆成多文件更利于 mmap 与随机读，段小时打包省句柄。ES 这一层不判断段大小——它只给一个总开关，由 Lucene 的 `IndexWriter` 在每个段上应用。这与 ES 对 codec 的态度一致：把细节交给 Lucene，只做配置与封装。

<figure class="wiki-viz" data-viz="es-cfs-offset-table" data-kind="struct-layout" data-title="复合文件内各逻辑文件的偏移表"></figure>

## 数据结构长什么样

### 打包前后的文件清单

| 打包前（逻辑文件） | 扩展名 | 打包后位置 |
|---|---|---|
| Segment Info | `.si` | `.cfs` 内一段 |
| Fields | `.fnm` | `.cfs` 内一段 |
| Term Dictionary | `.tim` / `.tip` | `.cfs` 内两段 |
| Field Data / Index | `.fdt` / `.fdx` | `.cfs` 内两段 |
| DocValues | `.dvd` / `.dvm` | `.cfs` 内两段 |
| Norms | `.nvd` / `.nvm` | `.cfs` 内两段 |

`.cfe` 为每一项保存文件名、偏移、长度。读写逻辑文件名的代码不用改——Lucene 的 `CompoundDirectory` 按 `.cfe` 把逻辑名解析成 `.cfs` 内的区间。

### 三个扩展名的标志位

| 文件 | 扩展名 | metadata | mmap |
|---|---|---|---|
| Compound Files | `.cfs` | false | true |
| Compound Files Entries | `.cfe` | true | false |
| Segment Info | `.si` | true | false |

`CFS` 的 metadata=false 但 mmap=true 是个有意例外：它虽然装着所有逻辑文件的内容，却不像普通数据文件那样被"整体读入"，而是被映射后按偏移随机访问。枚举注释把基准测试结论直接写在源码里——这是"用数据决定 mmap 策略"的范例。

### 设置读取的两条路径

`EngineConfig` 在构造时从 `indexSettings.getSettings()` 读布尔值，默认 true，存进 `useCompoundFile` 字段；`getUseCompoundFile()` 返回该字段。`InternalEngine.getIndexWriterConfig()` 拿EngineConfig 的值调 `iwc.setUseCompoundFile`。整条路径没有缓存、没有二次判断——索引创建时定下，后续 writer 配置都照此办理。

### Store 看到的提交点

`Store.readLastCommittedSegmentsInfo()` 读取 `.si` 里的提交点；`MetadataSnapshot` 是目录里所有文件的元数据快照；`cleanupAndVerify` 负责清理无用文件。复合文件打包后，目录里出现的是 `.cfs`/`.cfe` 而非内部逻辑文件，快照与清理都以物理文件为单位——不过 Lucene 的段信息仍知道逻辑文件列表，所以恢复时能正确引用包内内容。

### 为什么 .cfe 标成元数据而 .cfs 不标

`LuceneFilesExtensions` 的构造函数第四个参数是 `metadata`、第五个是 `mmap`。`CFE("cfe", "Compound Files Entries", true, false)` 的 metadata=true 意味着它会在目录打开时被整体读入并缓存——因为偏移表小，且每次访问包内文件都要查它。`CFS("cfs", "Compound Files", false, true)` 的 metadata=false 意味着不作为元数据整体缓存，而是靠 mmap 按需加载包内区间。两个标志的组合正好对应"小索引常驻、大数据按需"的分工：偏移表反复查、体积固定小；包内数据可能上百 MB，全读进内存不现实。

### 恢复路径对 CFS 无感

`Store` 的恢复流程以 `MetadataSnapshot` 为入口，逐个校验物理文件的校验和。打包与否不改变提交点引用的段，也不改变 translog 回放的顺序——Lucene 在打开段时自己按 `.cfe` 解析逻辑文件。所以 ES 的 peer recovery、快照、索引恢复这些流程都不需要写"如果打包了就先解包"的分支。这种"布局变化封在 Lucene 内部"的性质，是 ES 敢把 CFS 做成索引级开关而不影响上层的原因。

<figure class="wiki-viz" data-viz="es-cfs-pack-flow" data-kind="flow-chart" data-title="段合并后是否打包成复合文件的分支"></figure>

## 怎么实现的

### 第一步：索引设置解析出开关

`EngineConfig` 构造时用 `indexSettings.getSettings().getAsBoolean(USE_COMPOUND_FILE, true)` 读 `index.use_compound_file`。默认 true；用户可显式设为 false。值存进 `useCompoundFile` 字段，`getUseCompoundFile()` 暴露。

### 第二步：构造 IndexWriterConfig 时传下去

`InternalEngine.getIndexWriterConfig()` 里 `boolean useCompoundFile = engineConfig.getUseCompoundFile()`，然后 `iwc.setUseCompoundFile(useCompoundFile)`。若值为 false，紧跟着打一条 warn，提醒生产环境不要关。这一步把 ES 的索引级设置变成 Lucene writer 的全局配置。

### 第三步：Lucene 在 flush 时决定是否打包

`IndexWriter` 写新段时，若 `useCompoundFile` 允许且段大小低于阈值，就把该段的多个逻辑文件写进一个 `.cfs`，同时写 `.cfe` 偏移表。段大时直接写普通文件。ES 不参与这个判断——它没有段大小阈值、不遍历逻辑文件，这些都在 Lucene 内部。

### 第四步：偏移表让逻辑文件可读

读侧请求某个逻辑文件（例如 `segments_5.fdt`）时，Lucene 的复合目录先查 `.cfe` 找到该文件在 `.cfs` 内的偏移与长度，再从包内读取。上层看到的仍是一个 `IndexInput`，与文件没打包时接口一致。这就是 CFS 对 ES 透明的根源——ES 的 `Store`、`MetadataSnapshot` 都是按物理文件工作，但 Lucene 的段信息知道哪些逻辑文件在包里。

### 第五步：合并时重新判断

段合并产生更大段时，`IndexWriter` 再次按开关与段大小决定是否打包。通常合并后的段超过阈值，会以普通文件形式存在。若用户关了 CFS，则所有段都不打包。合并过程本身不改变逻辑文件内容——打包只是物理布局选择。

### 第六步：Store 以物理文件为单位管理

`Store.getMetadata()` 构造 `MetadataSnapshot`，列出目录里的物理文件；`cleanupAndVerify` 删除不再被提交点引用的文件。打包后 `.cfs`/`.cfe` 是物理文件，快照与清理按它们处理。恢复时 `readLastCommittedSegmentsInfo()` 读段信息，Lucene 按偏移表访问包内内容——ES 的恢复路径不需要知道文件是否被打包。

### 第七步：关闭 CFS 的代价体现在文件数

若 `index.use_compound_file=false`，每次 flush 都直接写十几个独立文件。在高频 refresh 的索引里，文件数很快膨胀到几千甚至几万。ES 的警告正是针对这一点——这不是"少一个优化"那么简单，而是可能拖垮目录扫描与句柄预算。测试里关闭它通常是为了断言某个具体文件的存在或内容，而不是为了性能。

### 第八步：mmap 策略随布局变化

`LuceneFilesExtensions.CFS` 的 mmap=true 让整个复合文件被映射，内部逻辑文件的随机读走页缓存；若拆成独立文件，则每个逻辑文件按自己的标志决定——`.fdt`/`.fdx` 的 mmap=false，`.dvd`/`.nvd` 的 mmap=true。所以打包改变的不只是文件数，还有内存映射的粒度：包内所有内容共享一份映射，拆开后各自按热点程度决定是否映射。基准测试表明对小段而言整体映射更快，这就是 `CFS` 标志的由来。

<figure class="wiki-viz" data-viz="es-cfs-file-count" data-kind="space-scale" data-title="打包前后物理文件数量对比"></figure>

## 一次操作里数据怎么变

跟踪一次 refresh 生成的小段在四种配置下的物理文件布局，看四个量：开关值、段大小、物理文件数、mmap 粒度。

| 步 | 配置 | 开关 | 段大小 | 物理文件 | mmap 粒度 |
|---|---|---|---|---|---|
| 0 | 默认，小段 | true | 小 | `.cfs` + `.cfe` + `.si` | 整个 .cfs 映射 |
| 1 | 默认，大段合并后 | true | 大 | 多独立文件 | 各文件按自己标志 |
| 2 | 关闭 CFS | false | 小 | 十几个独立文件 | 各文件按自己标志 |
| 3 | 测试断言 .fdt | false | 小 | .fdt 独立存在 | fdt 不映射 |

### 第 0 步：默认配置下的小段

`useCompoundFile=true`，flush 出的段很小，Lucene 把 `.fnm`、`.tim`、`.tip`、`.fdt`、`.fdx`、`.dvd`、`.nvd` 等打进一个 `.cfs`，再写 `.cfe` 偏移表。加上 `.si`，物理文件只有三四个。整个 `.cfs` 被 mmap，内部逻辑文件按偏移读。

### 第 1 步：合并后的大段

段合并后超过阈值，Lucene 不再打包，直接写十几个独立文件。此时 `.fdt`/`.fdx` 按自己的 mmap=false 走普通 IO，`.dvd`/`.nvd` 按 mmap=true 走映射。打包与否由段大小决定，开关仍为 true——只是没触发打包条件。

### 第 2 步：显式关闭 CFS

`index.use_compound_file=false` 让 `iwc.setUseCompoundFile(false)`，同时打 warn。每个小段都写独立文件，物理文件数大幅上升。在测试里这便于断言单个文件内容；在生产里这就是警告里说的"serious problems"。

### 第 3 步：验证某文件的存在

测试若要读 `.fdt` 的字节，必须关掉 CFS，否则内容在 `.cfs` 包里，没有独立的 `.fdt` 文件可打开。这正是 `InternalEngine` 警告里"only used in tests"的具体场景——测试需要打破物理布局的抽象，直接观察底层文件。除了断言文件内容，有些 codec 测试还要检查某个逻辑文件是否存在、大小是否符合预期，这些都要求文件不被打包。代价是测试跑在一种生产不会用的布局上，所以结论只能用于验证逻辑，不能用来推断生产的 IO 性能。

### 合并会逐步拆包

默认开关下的生命周期通常是这样的：flush 产生的小段打包成 `.cfs`；随着合并进行，段越变越大；当段超过 Lucene 的打包阈值时，合并输出不再打包，文件重新拆开。所以一个成熟索引里可能同时存在打包的小段与拆开的大段——这不是配置不一致，而是段大小分布的自然结果。理解这一点就不会误以为"索引里出现独立文件说明 CFS 失效了"。

### 打包是布局不是语义

回看四步，CFS 不改变倒排、行存、DocValues 的任何内容，只改变它们落在几个物理文件里。读写逻辑文件名不变，提交点仍指向同一段。唯一变化的是 OS 看到的文件数与 mmap 粒度——这也是为什么它可以是一个索引级开关，而不需要字段或查询侧感知。

## 关键取舍

### 取舍一：少文件句柄 vs. 随机访问粒度

打包把十几个文件合成一个，省句柄与目录元数据；代价是内部逻辑文件的随机访问要先查 `.cfe` 再在包内定位。对小段来说这点间接成本低于文件数收益，大段则相反。

### 取舍二：整体 mmap vs. 按热点分别映射

`.cfs` 整体 mmap，包内所有内容共享映射；拆开后各文件按 mmap 标志决定是否映射。基准测试表明小段整体映射更快——这是"按实测而非直觉定策略"的例子。

### 取舍三：默认开但允许关 vs. 强制开

ES 选择默认 true 并允许显式关闭，同时用警告劝退生产用户。好处是测试与诊断有逃生口；代价是坏配置不会被硬拦，只靠日志提醒。这与很多"可关但默认安全"的工程开关一致。

### 取舍四：ES 传开关 vs. Lucene 按段判断

ES 只把索引设置翻译成 `setUseCompoundFile`，不判断段大小。好处是职责清晰、跟 Lucene 升级自动同步；代价是 ES 层无法针对特定场景（比如某个字段特别多）微调打包阈值——它也不打算这么做。

## 边界与常见误解

**误解一：以为 CFS 改变索引内容。** 它只改变物理文件布局，逻辑文件与读写接口不变。

**误解二：以为 `.cfs` 是唯一文件。** 还需要 `.cfe` 偏移表；`.si` 段信息一般独立存在。

**误解三：以为 `.cfs` 不 mmap。** 枚举注释明确说基准测试表明不映射伤性能，所以 `CFS` 的 mmap=true，尽管它装着行存。

**误解四：以为 ES 自己决定哪些段打包。** ES 只传总开关，段大小阈值与打包判断都在 Lucene。

**误解五：以为关闭 CFS 只是少个优化。** 源码警告指出生产环境会造成严重问题——文件数与句柄可能失控。

**误解六：以为 `index.use_compound_file` 默认 false。** 默认值是 true，在 `EngineConfig` 构造时写死。

**误解七：以为打包后 Store 的元数据快照看到逻辑文件。** 快照按物理文件工作，看到的是 `.cfs`/`.cfe`；逻辑文件由 Lucene 按偏移表访问。

**误解八：以为大段也会打包。** 默认开关下大段通常不打包——CFS 针对的是小段。

**误解九：以为恢复要先解包 CFS。** 打包封在 Lucene 内部，ES 的恢复流程按物理文件校验、按段信息访问，无解包分支。

**误解十：以为成熟索引里不该有独立文件。** 合并后的大段超过阈值就不打包，打包小段与拆开大段并存是正常状态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java` | `USE_COMPOUND_FILE` | 设置名与默认 true |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `setUseCompoundFile` | 把设置传给 Lucene writer 并警告关闭 |
| `server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java` | `CFS` / `CFE` | 复合文件与偏移表的 mmap 标志 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `MetadataSnapshot` | 以物理文件为单位管理目录 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`EngineConfig`、`InternalEngine`、`LuceneFilesExtensions` 的源码出处。
- [Lucene CompoundFileDirectory 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/store/CompoundFileDirectory.html)：复合文件的读写机制。
- [Elasticsearch index.use_compound_file 设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：索引级设置的说明。

## 与主核 / AI 的关系

主核用固定文件组织存储，ES 把物理布局做成可按段大小切换的策略。五条工程启示：

1. **小对象打包、大对象拆开。** 文件数成本在小对象上占比最高，打包只针对这个区间，别一刀切。
2. **间接层要透明。** `.cfe` 偏移表让逻辑文件名不变，打包成为纯布局决策，上层无需感知。
3. **mmap 策略看实测。** `CFS` 整体映射来自基准测试结论，不是"数据文件就不该 mmap"的教条。
4. **危险开关默认安全并给逃生口。** `use_compound_file` 默认 true、关闭时告警——既守住生产底线，又留测试手段。
5. **职责边界清晰。** ES 传开关、Lucene 判断段大小，避免两边同时维护一套打包阈值。
