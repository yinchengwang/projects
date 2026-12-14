---
project: opensearch
feature: compound-file-cfs
title: 复合文件 CFS：把小段的多个文件打成一个
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, INDEX_USE_COMPOUND_FILE, useCompoundFile]
  - path: server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java
    symbols: [NativeLuceneIndexWriterFactory, setUseCompoundFile, IndexWriterFactory]
  - path: server/src/main/java/org/opensearch/index/IndexModule.java
    symbols: [IndexModule, INDEX_STORE_HYBRID_NIO_EXTENSIONS]
  - path: server/src/main/java/org/opensearch/index/store/FsDirectoryFactory.java
    symbols: [FsDirectoryFactory, HybridDirectory, useDelegate, createPreloadPredicate]
  - path: server/src/main/java/org/opensearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, MetadataSnapshot, cleanupAndVerify]
---

# 复合文件 CFS：把小段的多个文件打成一个

## 先讲个场景

你往一个新 OpenSearch 索引里写 100 篇文档然后 refresh。Lucene 生成一个很小的 segment，但它并不只写一个文件——`.si`、`.fnm`、`.tim`、`.fdt`、`.dvd`、`.nvd` 各有各的扩展名。高频 refresh 时每次 flush 都产出一打文件，几分钟就能堆出几千个文件：句柄耗尽、目录列举变慢、文件系统元数据成为瓶颈。复合文件（CFS）把小段的多个逻辑文件打包进一个 `.cfs`，再用 `.cfe` 记录各逻辑文件在包内的偏移，让 OS 只看到少量物理文件。

这个问题在高频 refresh 的场景尤其突出：每隔一秒 flush 一个小段，每个段带十几个文件，几分钟就是几千个文件。文件系统对目录里文件数的敏感远超对文件大小的敏感——列目录、建 inode、查元数据都是按文件数付费。CFS 把"逻辑文件很多"与"物理文件很少"解耦，让 Lucene 内部的段结构保持丰富，同时让 OS 看到一个精简的目录。

OpenSearch 的开关是索引级设置 `index.use_compound_file`，默认 true，经 `EngineConfig.useCompoundFile()` 传到 `IndexWriterConfig.setUseCompoundFile`。与 Elastic 不同，这里关闭时不打警告，静默生效。另一个有意思的联动是 hybrid 文件系统：`index.store.hybrid.nio.extensions` 的默认列表里含 `cfe`、不含 `cfs`——偏移表走 NIO、打包数据走 mmap。理解"打包决策交给 Lucene、物理访问策略由 OpenSearch 的目录工厂按扩展名分派"，是理解这一页的关键。

## 一句话职责

CFS 把小 segment 的多个逻辑文件打包成 `.cfs` 并用 `.cfe` 记录内部偏移，减少文件句柄与目录元数据开销；OpenSearch 通过 `index.use_compound_file` 默认开启，并在 hybrid 目录里让 `.cfe` 走 NIO、`.cfs` 走 mmap。

## 机制是什么

### 一个段本来会产生多个文件

Lucene 段由许多逻辑文件组成：`.si`（段信息）、`.fnm`（字段）、`.tim`/`.tip`（词项字典与索引）、`.fdt`/`.fdx`（行存）、`.dvd`/`.dvm`（DocValues）、`.nvd`/`.nvm`（norms）等等。小段里几乎每种都有，但每个可能只有几 KB——文件数远超数据量。CFS 把这些逻辑文件塞进一个物理文件，OS 看到的文件数从十几个降到两三个。

### .cfs 与 .cfe 的分工

`.cfs` 是打包后的数据，内部按偏移顺序放着各个逻辑文件的内容；`.cfe` 是条目表，记录每个逻辑文件的名字、起始偏移与长度。读一个逻辑文件时，Lucene 的复合目录先查 `.cfe` 得到偏移，再在 `.cfs` 的对应区间读取。对上层的 `Directory` 接口来说，逻辑文件看起来跟没打包时一样——打包是纯布局决策。

### 开关来自索引设置

`EngineConfig.INDEX_USE_COMPOUND_FILE` 是 `Setting.boolSetting("index.use_compound_file", true, Property.IndexScope)`，默认 true，索引级。`useCompoundFile()` 用 `indexSettings.getValue(INDEX_USE_COMPOUND_FILE)` 读当前值。`NativeLuceneIndexWriterFactory` 构造 `IndexWriterConfig` 时调 `iwc.setUseCompoundFile(engineConfig.useCompoundFile())` 把值传给 Lucene。OpenSearch 自己不打包，只负责把设置翻译过去。

### OpenSearch 与 Elastic 的默认列表不同

值得注意的是，`NativeLuceneIndexWriterFactory` 里没有 Elastic 那种"关闭时打警告"的代码——它只是静默地把值传下去。默认 true 保证生产安全，但关闭时不额外提醒。这是两个分支在这个设置上的细微差别：同样的设置名、同样的默认值，一个带告警、一个不带。

### hybrid 目录按扩展名分派 mmap 与 NIO

`FsDirectoryFactory.HybridDirectory` 同时包着一个 `MMapDirectory`（delegate）与一个 NIOFSDirectory（自身）。`useDelegate(name)` 取文件扩展名，若不在 `nioExtensions` 集合里就走 delegate（mmap），否则走 NIOFSDirectory。`index.store.hybrid.nio.extensions` 的默认列表里明确包含 `cfe`、`fdx`、`fdt`、`nvm`、`dvm`、`si` 等，但不包含 `cfs`——所以偏移表与行存索引用 NIO，打包数据文件用 mmap。注释把 `cfe` 放进 NIO 列表，与 Lucene 对复合文件"不映射条目表"的经验一致。

### 打包决策仍是 Lucene 的

OpenSearch 传的是"要不要允许复合文件"，真正"这个段要不要打包"由 Lucene 在 flush/merge 时按段大小决定。段小则打包、段大则拆开。OpenSearch 这一层没有段大小阈值——它只给一个总开关。这与它对 codec 的态度一致：把内核细节交给 Lucene，自己做配置与封装。

<figure class="wiki-viz" data-viz="os-cfs-offset-table" data-kind="struct-layout" data-title="复合文件内各逻辑文件的偏移表与 mmap 分派"></figure>

## 数据结构长什么样

### 打包前后的文件清单

| 逻辑文件 | 扩展名 | 打包后 |
|---|---|---|
| Segment Info | `.si` | `.cfs` 内一段 |
| Fields | `.fnm` | `.cfs` 内一段 |
| Term Dictionary | `.tim` / `.tip` | `.cfs` 内两段 |
| Field Data / Index | `.fdt` / `.fdx` | `.cfs` 内两段 |
| DocValues | `.dvd` / `.dvm` | `.cfs` 内两段 |
| Norms | `.nvd` / `.nvm` | `.cfs` 内两段 |

`.cfe` 为每项保存文件名、偏移、长度。Lucene 的逻辑文件名不变，复合目录按 `.cfe` 把名字解析成 `.cfs` 内的区间。一个典型小段的物理文件从十几降到 `.cfs`、`.cfe`、`.si` 三个——把"逻辑丰富"与"物理精简"同时保住，正是 CFS 的设计意图。注意打包不是把所有逻辑文件无脑塞进去：`.si` 通常独立，因为它记录段的提交信息，恢复时需要先读它才知道段里有哪些文件。

### 默认 NIO 扩展名列表的意味

`IndexModule.INDEX_STORE_HYBRID_NIO_EXTENSIONS` 默认值包含 `segments_N`、`write.lock`、`si`、`cfe`、`fnm`、`fdx`、`fdt`、`pos`、`pay`、`nvm`、`dvm`、`tvx`、`tvd`、`liv`、`dii`、`vem`。注意 `cfe` 在内、`cfs` 不在内——复合文件的条目表走 NIO，数据走 mmap。这与 Lucene 自身对 compound file 的经验一致：偏移表小、反复查，整体读入即可；数据块大、随机访问，映射更高效。`fnm`、`si` 这些元数据也在 NIO 列表里，同理。这个列表是"expert setting"——注释明确写着，普通用户不该改它；一旦改错，某类文件会走不合适的 IO 路径，性能下降却不报错。

### 为什么行存也走 NIO

默认列表里 `fdt`、`fdx`、`pos`、`pay` 都在——行存数据、行存索引、位置、payload 都走 NIO 而非 mmap。这与 Lucene 默认行存格式对随机 doc id 访问的优化判断一致：行存块按 doc id 读，映射整个大文件未必比按偏移读快。打包后的 `.cfs` 因为装着所有逻辑文件（包括行存），统一走 mmap——这是打包带来的访问粒度变化：拆开时各文件按热点分别决策，打包后整包一个策略。这也是为什么 hybrid 的默认列表要专门把 `cfe` 放进去，而让 `cfs` 落在外侧走 mmap。

### useDelegate 的判定逻辑

`HybridDirectory.useDelegate(name)` 只有两行：取 `FileSwitchDirectory.getExtension(name)`，返回 `nioExtensions.contains(extension) == false`。也就是说"不在 NIO 列表里"就走 mmap delegate。列表是 `indexSettings.getValue(IndexModule.INDEX_STORE_HYBRID_NIO_EXTENSIONS)` 构造的 `HashSet`，查一次是 O(1)。扩展名判定让物理访问策略与文件内容解耦——同一个 `.cfs` 无论装了什么逻辑文件，都按数据文件映射。

### Store 以物理文件为单位管理

`Store.readLastCommittedSegmentsInfo()` 读提交点；`Store.MetadataSnapshot` 是目录文件的元数据快照；`cleanupAndVerify(reason, sourceMetadata)` 删除不再被提交点引用的文件。打包后目录里是 `.cfs`/`.cfe`，快照与清理按它们处理；恢复时 Lucene 按偏移表访问包内内容，OpenSearch 的恢复流程不需要知道文件是否打包。元数据快照特别重要——它记录了每个物理文件的校验和与大小，peer recovery 比对两端快照决定要传哪些文件，单位是物理文件而非逻辑文件。

<figure class="wiki-viz" data-viz="os-cfs-pack-flow" data-kind="flow-chart" data-title="use_compound_file 从索引设置到 Lucene writer 的分支"></figure>

## 怎么实现的

### 第一步：设置解析出开关

`EngineConfig.INDEX_USE_COMPOUND_FILE` 用 `Setting.boolSetting(..., true, Property.IndexScope)` 定义，默认 true、索引级。`useCompoundFile()` 返回 `indexSettings.getValue(...)` 的当前值。设置可以在索引创建时给定，作用域是 index。

### 第二步：构造 IndexWriterConfig 时传下去

`NativeLuceneIndexWriterFactory` 在构造 writer 配置时调 `iwc.setUseCompoundFile(engineConfig.useCompoundFile())`。这里没有额外的 warn 分支——与 Elastic 不同，关闭时不打日志。之后 `iwc.setCodec(...)`、`iwc.setSimilarity(...)` 等其他配置一起完成，返回 writer 配置。

### 第三步：Lucene 在 flush 时决定是否打包

`IndexWriter` 写新段时，若允许复合文件且段大小低于阈值，把多个逻辑文件写进 `.cfs`，同时写 `.cfe` 偏移表。段大时直接写普通文件。OpenSearch 不参与判断，没有段大小阈值。

### 第四步：偏移表让逻辑文件可读

读侧请求一个逻辑文件时，Lucene 的复合目录先查 `.cfe` 得到偏移与长度，再从 `.cfs` 的区间读。上层看到的仍是 `IndexInput`，与没打包时接口一致。OpenSearch 的 `Store` 按物理文件工作，Lucene 的段信息知道哪些逻辑文件在包里。

### 第五步：hybrid 目录决定物理访问方式

`FsDirectoryFactory` 根据 store 类型构造目录：hybrid 类型返回 `HybridDirectory`，它是 `NIOFSDirectory` 的子类并持有一个 `MMapDirectory` delegate。`openInput(name, context)` 调 `useDelegate(name)`，按扩展名决定用 mmap 还是 NIO。于是 `.cfe` 走 NIO、`.cfs` 走 mmap——两种物理访问策略在同一目录里共存。

### 第六步：preload 也可按扩展名配置

`FsDirectoryFactory.createPreloadPredicate(preLoadExtensions)` 支持按扩展名预加载：`*` 表示全部预加载，否则检查文件名最后一个点后的扩展名是否在集合里。`setPreload` 把这个 predicate 装到 `MMapDirectory`。这与 NIO 列表是两套独立的扩展名策略——一个决定"怎么读"，一个决定"要不要提前加载"。两者都按扩展名分派，与 CFS 的布局决策形成三层互补。

### 第七步：Store 的元数据与清理

打包后目录里出现 `.cfs`/`.cfe`。`MetadataSnapshot` 按物理文件记录校验和与大小，`cleanupAndVerify` 按提交点清理无用文件。恢复流程 `readLastCommittedSegmentsInfo` 读段信息后，Lucene 自己按 `.cfe` 解析包内逻辑文件。OpenSearch 的 peer recovery、快照、索引恢复都不需要写解包分支。

### 第八步：关闭开关的后果

`index.use_compound_file=false` 让每个小段写十几个独立文件，物理文件数大幅上升。OpenSearch 不像 Elastic 那样打警告，所以运维要自己留意这个设置——它静默生效。测试里关闭它便于断言某个具体文件（如 `.fdt`）的内容；生产里关闭则可能拖垮目录扫描与句柄预算。

<figure class="wiki-viz" data-viz="os-cfs-file-count" data-kind="space-scale" data-title="打包前后物理文件数量对比"></figure>

## 一次操作里数据怎么变

跟踪一次 refresh 生成的小段在四种配置下的物理文件布局，看四个量：开关值、段大小、物理文件数、物理访问方式。

| 步 | 配置 | 开关 | 段大小 | 物理文件 | 访问方式 |
|---|---|---|---|---|---|
| 0 | 默认 hybrid + 打包 | true | 小 | `.cfs` + `.cfe` + `.si` | cfs mmap / cfe NIO |
| 1 | 默认，大段合并后 | true | 大 | 多独立文件 | 按各自扩展名 |
| 2 | 关闭 CFS | false | 小 | 十几个独立文件 | 按各自扩展名 |
| 3 | 纯 mmapfs + 打包 | true | 小 | 同上三步 | 所有文件 mmap |

### 第 0 步：hybrid 目录下的默认小段

`useCompoundFile=true`，flush 出的小段被打包成 `.cfs` + `.cfe` + `.si`。`HybridDirectory.openInput` 按扩展名分派：`.cfs` 不在 NIO 列表里走 mmap，`.cfe` 在列表里走 NIO，`.si` 也在列表里走 NIO。一个段只占三四个物理文件，同时每种文件按其访问特性走最合适的 IO 路径。

### 第 1 步：合并后的大段

合并产生大段后，Lucene 不再打包，直接写十几个独立文件。`.fdt`/`.fdx`/`.nvm`/`.dvm` 都在 NIO 默认列表里，走 NIO；`.tim`/`.dvd`/`.nvd` 不在列表里，走 mmap。开关仍为 true——只是段大小没触发打包条件。

### 第 2 步：显式关闭 CFS

`index.use_compound_file=false` 经 `iwc.setUseCompoundFile(false)` 让所有段都不打包。OpenSearch 不打警告，配置静默生效。文件数与句柄压力上升，测试里则换来直接观察 `.fdt` 的能力。

### 第 3 步：换 store 类型

如果用 `mmapfs` 而非 hybrid，`FsDirectoryFactory` 直接返回 `MMapDirectory`，没有 `useDelegate` 分派——所有文件都走 mmap，包括 `.cfe` 和 `.fdt`。所以 CFS 的布局收益与物理 IO 策略是两件事：前者由 Lucene 决定文件数，后者由 store 类型与扩展名列表决定访问方式。把它们分开理解，才不会误以为"关了 CFS 就会变慢"——真正决定访问方式的是 directory 工厂。

### 打包是布局不是语义

回看四步，CFS 不改变倒排、行存、DocValues 的内容，只改变它们落在几个物理文件里。读写逻辑文件名不变，提交点仍指向同一段。变化的是 OS 看到的文件数与 IO 分派粒度——这也是它能成为索引级开关而不影响上层的理由。

### 目录工厂的三种 store 类型

`FsDirectoryFactory` 按 store 设置构造不同目录：`hybrid` 返回 `HybridDirectory`（NIO 子类 + mmap delegate，按扩展名分派）；`mmapfs` 直接返回 `MMapDirectory`（所有文件 mmap）；`niofs`/`simplefs` 返回 `NIOFSDirectory`（所有文件 NIO）。CFS 的打包发生在这些目录之下——目录只决定"打开一个物理文件时用什么 IO"，不关心文件里装的是打包数据还是普通数据。所以同一份打包段在不同 store 类型下会有完全不同的访问路径，但逻辑结构一致。

### 文件扩展名是跨层契约

`IndexModule.INDEX_STORE_HYBRID_NIO_EXTENSIONS` 里的那一长串扩展名，本质是 OpenSearch 与 Lucene 文件格式之间的契约。Lucene 升级若新增文件类型或改扩展名，这个默认列表就要跟着更新，否则新文件会落到"不在 NIO 列表"的分支、意外走 mmap。列表被标成 expert setting，正是因为它一旦改错不会报错、只会悄悄改变性能——这种"静默的配置耦合"是维护扩展名列表时最需要警惕的地方。

### preload 与 NIO 是两套独立策略

`createPreloadPredicate` 按扩展名决定"要不要提前加载"，`useDelegate` 按扩展名决定"用 mmap 还是 NIO"。前者作用于 `MMapDirectory.setPreload`，后者作用于 `HybridDirectory.openInput`。两者都读扩展名，但一个管加载时机、一个管访问方式，互不干扰：一个文件可以既不在 NIO 列表里（走 mmap）又被 preload（提前映射）。把这两个设置混为一谈会导致调错旋钮——想提升热点文件访问速度该调 NIO 列表，想减少首次查询延迟该调 preload 列表。

## 关键取舍

### 取舍一：少文件句柄 vs. 随机访问间接层

打包把十几个文件合成一个，省句柄与目录元数据；代价是读内部逻辑文件要先查 `.cfe` 再在包内定位。小段上文件数收益大于间接成本，大段相反。

### 取舍二：mmap vs. NIO 按扩展名分派

hybrid 目录用 `nioExtensions` 列表把元数据与小索引（`.si`、`.cfe`、`.fdx`）走 NIO、热点数据（`.cfs`、`.tim`、`.dvd`）走 mmap。好处是每种文件走合适路径；代价是列表要随 Lucene 文件格式演进而维护——`IndexModule` 里那一长串默认扩展名就是这份维护成本。

### 取舍三：默认开但静默 vs. 显式告警

OpenSearch 默认 true、关闭时不告警。好处是代码简单、默认安全；代价是误配可能不被注意。这与 Elastic 同一设置带 warn 的做法形成对照——两种哲学都成立，差别在做选择时要把"静默"这一点记在心里。

### 取舍四：ES 传开关 vs. Lucene 判断段大小

OpenSearch 只传总开关，段大小阈值与打包判断在 Lucene。职责清晰、跟 Lucene 升级自动同步；代价是 OpenSearch 无法按自己场景微调阈值——它也不打算这么做。

## 边界与常见误解

**误解一：以为 CFS 改变索引内容。** 它只改变物理布局，逻辑文件与读写接口不变。

**误解二：以为 `.cfs` 是唯一文件。** 还需要 `.cfe` 偏移表；`.si` 一般独立存在。

**误解三：以为 `.cfe` 也走 mmap。** `index.store.hybrid.nio.extensions` 默认列表含 `cfe`，它在 hybrid 目录里走 NIO；`cfs` 不在列表里才走 mmap。

**误解四：以为 OpenSearch 决定哪些段打包。** 它只传总开关，段大小阈值与判断在 Lucene。

**误解五：以为关闭 CFS 会打警告。** OpenSearch 不像 Elastic 那样在关闭时 warn，它静默生效。

**误解六：以为 store 类型只影响一段。** `mmapfs` 下所有文件走 mmap，没有 hybrid 的扩展名分派；布局与访问是两件事。

**误解七：以为元数据快照看到逻辑文件。** `MetadataSnapshot` 按物理文件工作，看到的是 `.cfs`/`.cfe`。

**误解八：以为恢复要先解包。** 打包封在 Lucene 内部，OpenSearch 的恢复流程无解包分支。

**误解九：以为一张索引里所有文件走同一种 IO。** hybrid 目录下按扩展名分派，cfs 走 mmap、cfe 走 NIO；mmapfs 下才全部 mmap。

**误解十：以为 preload 与 NIO 列表是同一个设置。** 一个管加载时机、一个管访问方式，互不干扰，调错旋钮南辕北辙。

**误解十一：以为 .si 也打进 cfs。** 段信息通常独立，恢复时要先读它才知道段有哪些文件。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/engine/EngineConfig.java` | `INDEX_USE_COMPOUND_FILE` | 设置名与默认 true |
| `server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java` | `setUseCompoundFile` | 把设置传给 Lucene writer |
| `server/src/main/java/org/opensearch/index/IndexModule.java` | `INDEX_STORE_HYBRID_NIO_EXTENSIONS` | 默认 NIO 扩展名列表，含 cfe 不含 cfs |
| `server/src/main/java/org/opensearch/index/store/FsDirectoryFactory.java` | `useDelegate` | 按扩展名分派 mmap 与 NIO |
| `server/src/main/java/org/opensearch/index/store/Store.java` | `MetadataSnapshot` | 以物理文件为单位管理目录 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`EngineConfig`、`FsDirectoryFactory`、`IndexModule` 的源码出处。
- [Lucene CompoundFileDirectory 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/store/CompoundFileDirectory.html)：复合文件的读写机制。
- [OpenSearch index.store 设置文档](https://opensearch.org/docs/latest/install-and-configure/configuring-opensearch/index-settings/)：store 类型与 hybrid 扩展名设置。

## 与主核 / AI 的关系

主核用固定文件组织存储，OpenSearch 把物理布局与访问方式都做成可配置策略。五条工程启示：

1. **小对象打包、大对象拆开。** 文件数成本在小对象上占比最高，打包只针对这个区间。
2. **间接层要透明。** `.cfe` 偏移表让逻辑文件名不变，打包成为纯布局决策。
3. **布局策略与访问策略分开。** CFS 管文件数，directory 工厂管 mmap/NIO；把两者混为一谈会误判性能。
4. **按扩展名分派要维护默认值。** hybrid 的 NIO 列表是一份需要随格式演进更新的清单——配置即契约。
5. **静默默认值要在文档里讲清。** OpenSearch 关闭 CFS 不打 warn，使用者必须自己知道这个设置的重量。
