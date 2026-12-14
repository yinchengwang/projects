---
project: opensearch
feature: immutable-segment
title: 不可变 segment：一次写入一套文件，更新靠合并重排
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, indexIntoLucene, refresh, flush, lastCommittedSegmentInfos, commitIndexWriter]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [Engine, getSegmentInfo, Segment]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, applyIndexOperationOnPrimary, publishMergedSegment]
  - path: server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java
    symbols: [OpenSearchTieredMergePolicy, findForcedMerges, SegmentCommitInfo]
  - path: server/src/main/java/org/opensearch/index/merge/OnGoingMerge.java
    symbols: [OnGoingMerge, SegmentCommitInfo]
  - path: server/src/main/java/org/opensearch/index/engine/MergedSegmentWarmer.java
    symbols: [MergedSegmentWarmer, warm, shouldWarm]
  - path: server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, onCommit, safeCommit, lastCommit]
  - path: server/src/main/java/org/opensearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, getSegmentMetadataMap]
---

# 不可变 segment：一次写入一套文件，更新靠合并重排

## 先讲个场景

你连续写十条日志，refresh 后再查，十条都在；随后把其中一条改掉，再查只看到新值。直觉上你会以为引擎在原地把那条记录改写了。但如果你打开分片目录看文件，会看到一个反直觉的事实：磁盘上并没有「原地修改」这回事——旧值还躺在老 segment 里，新值躺在另一批文件里，删除用一个独立的 .del 文件记着；只有当合并发生，旧文件才被整体重写成新文件。

这套设计决定了 OpenSearch 的很多上层行为：为什么 refresh 能很快（只换 reader，不重写数据）、为什么大合并会吃满磁盘、为什么一个段上线前要先预热、为什么恢复时要按段文件逐一校验、为什么并发读几乎不需要行锁。这一页就讲清楚「不可变」到底指什么，以及一次更新怎样变成「新段 + 删除标记 + 后续合并」。

需要先划清边界：真正的段文件格式、倒排/位置/payload 的字节编码由 Lucene 提供，不在 OpenSearch 仓里；OpenSearch 自己负责的是「谁来触发生成段、谁决定哪些段合并、谁把合并产物发布出去、谁决定老文件什么时候能删」。你需要多想一步：refresh 已经让十条可查了，flush 还没发生，那么此刻若机器断电，重启后能看到什么？答案是「取决于 translog 而不是段」——已经写进 translog 但还没进提交点的那部分会在恢复时被重放。这个时间窗正是不可变段设计刻意留下的：它让写入路径只需追加、让读路径只需遍历不可变文件，而把「补齐可见性」的责任交给 translog。理解了这一点，你才会明白下面的故事里 refresh、flush、合并是三个独立的角色，而不是同一次写盘的三个别名。它们各自解决不同的问题，也各自留下不同的故障窗口——这正是排障时最需要分清的三件事。

这四件事分别落在 `InternalEngine`、`OpenSearchTieredMergePolicy`、`MergedSegmentWarmer`/`IndexShard` 和 `CombinedDeletionPolicy` 上。

## 一句话职责

Segment 不可变指的是：一个 segment 一旦由 refresh 从内存索引缓冲刷出，就把倒排、doc values、stored fields、norms、删除标记等写成一组只追加的新文件；此后任何更新或删除都不改这些文件，而是写新文档号并保留删除标记，直到一次合并把若干老段读出来、整体重写成更大的新段。`Engine.getSegmentInfo` 把「已提交集合」与「当前可搜集合」对齐后呈现给用户，这就是索引分段视图的来源。

<figure class="wiki-viz" data-viz="opensearch-immutable-segment-layers" data-kind="arch-layers" data-title="从索引到 segment 再到 Lucene 段的层级：谁负责生成、合并、发布与回收"></figure>

## 机制是什么

### 「不可变」的精确含义

不可变不是说段里所有文件都永远不删，而是说**一个段的内容一旦写出就不再被原地改写**。Lucene 的段由一组文件组成：词项字典与倒排表、doc values、stored fields、norms 等各有自己的文件。删除不是去抹掉倒排表里的某条记录，而是在独立的删除文件里记一个文档号；更新实现成「给老文档号打删除标记 + 追加一个新文档」。当合并发生时，合并线程读取若干老段的完整内容，跳过已删除文档，把它们一起写成一批新文件；合并成功后老文件才变成可回收对象。

这个不变式带来的直接好处是：读路径可以放心地缓存段内的偏移、 ord 映射和不可变迭代器，不必担心读到一半内容被改；写路径只需追加，不用在文件中腾挪空间。代价是空间与写入放大——同一条记录的旧版本要等合并才真正消失，合并期间的临时磁盘占用会短暂逼近原段与新段之和。

### 四层各自站在哪

从 `IndexShard` 往下看可以分四层。`IndexShard.applyIndexOperationOnPrimary` 是分片级门面，决定操作的来源与许可；`InternalEngine.indexIntoLucene` 把一次操作翻译成 Lucene 文档并追加到内存索引缓冲，同时让 translog 先落盘；`InternalEngine.refresh` 把缓冲刷成一个或几个新段并换 reader，此时段才可搜；`OpenSearchTieredMergePolicy` 与 `MergedSegmentWarmer` 决定何时合并、合并产物怎样预热，再通过 `IndexShard.publishMergedSegment` 发布出去。最底层的 `Store.readLastCommittedSegmentsInfo` 负责从提交点反查当前有效的段集合与每个段的文件元数据。

### 段的三态：内存缓冲、已刷新、已提交

一个段被 refresh 出来之后、尚未 flush 之前，它已经可搜，但「可搜」不等于「已持久化到提交点」。`InternalEngine` 里的 `lastCommittedSegmentInfos` 只在 flush 成功后由 `refreshLastCommittedSegmentInfos` 更新；在两次 flush 之间，它指向上一次提交时的段集合。`CombinedDeletionPolicy` 还额外维护 `safeCommit` 与 `lastCommit`：前者保证 max_seqno 不超过已持久化的 global checkpoint，后者是最新提交点。理解这三态，才能理解为什么重启后能看到的数据比崩溃前最后一次查询少一截——那部分是 translog 的职责，不是段的职责。

### 它不解决什么

段机制不负责事务隔离，也不给跨段文档号稳定性：文档号只在段内编号，合并重排后会变；不负责文本分析（词项由分析器链产出）；不负责副本一致性（那是 peer recovery 与 translog 的事）；也不保证「删了立刻省空间」——删除标记只是逻辑删除，物理回收要等合并。把这些职责误记到段层，排障时会把合并延迟错判成写入失败。

### 上下游与邻居

上游是 `IndexShard` 的写入入口与 `InternalEngine` 的索引策略；下游是 Lucene 的 `IndexWriter` 与 `Directory`。邻居是段的元数据视图：`Engine.getSegmentInfo` 遍历外部与内部 reader 的叶子，再与 `lastCommittedSegmentInfos` 关联，给每个段标上 `search`/`committed` 等字段；`OnGoingMerge` 记录当前正在进行的合并，让运行期状态可查。

<figure class="wiki-viz" data-viz="opensearch-immutable-segment-file-strip" data-kind="array-segments" data-title="一个段内部的逻辑文件分段：倒排、doc values、stored fields 与删除文件"></figure>

## 数据结构长什么样

### `Segment` 是引擎对外呈现的段视图

`Engine.getSegmentInfo` 先分别从外部搜索器与内部搜索器收集叶子阅读器，并用 `fillSegmentInfo` 填入段级信息；随后遍历 `lastCommittedSegmentInfos` 里的每个 `SegmentCommitInfo`，若同名段还没在 map 里，就新建一个 `Segment`，把 `committed = true`、`delDocCount = info.getDelCount() + info.getSoftDelCount()`、`docCount = info.info.maxDoc() - delDocCount`、`version`、`compound`、`sizeInBytes`、`segmentSort`、`attributes` 填进去；若已经存在，只把 `committed` 改成 true。最后按 generation 排序返回。这段代码说明：**可搜性与已提交性是两个正交的布尔量**，一个段可以同时可搜且已提交、可搜未提交，也可已提交不可搜（例如只被提交引用但当前 reader 未加载）。

### 段内文件的分段布局

一个段在逻辑上由多类文件构成，每类文件服务一种访问模式：倒排表服务词项查询，doc values 服务排序聚合，stored fields 服务 `_source` 取回，norms 服务评分，删除文件服务逻辑删除。这些文件都由该段独占，不跨段共享；段一旦生成，文件内容就固定。`Store.getSegmentMetadataMap(SegmentInfos)` 能从一份 `SegmentInfos` 反推出每个文件名的元数据，用于恢复与校验。需要强调的是，具体的文件格式（例如 PFOR 编码、doc values 的块布局）属于 Lucene，仓内不实现；OpenSearch 的 `PerFieldMappingPostingFormatCodec` 只在 Lucene 的 codec 框架上做逐字段选择。

### `OnGoingMerge` 是合并的运行期快照

合并不是黑盒。`OnGoingMerge` 持有正在合并的 `SegmentCommitInfo` 集合等字段，`OpenSearchConcurrentMergeScheduler` 用它跟踪合并进度。这份快照是「让 agent 能问出发生了什么」的最小投入：没有它，排障只能靠日志猜哪个段正在被重写。

### `MergedSegmentWarmer` 决定合并产物何时可发布

`MergedSegmentWarmer` 实现 Lucene 的 `IndexReaderWarmer`，`warm(LeafReader)` 在 `IndexWriter.mergeMiddle` 阶段被回调。它先调 `shouldWarm(segmentCommitInfo)`：关闭 `isMergedSegmentReplicationWarmerEnabled` 时直接跳过；否则按段大小阈值判断，低于阈值的段不预热。真正预热完成后调 `indexShard.publishMergedSegment(segmentCommitInfo)`，把合并后的段发布给段复制路径。预热失败只记 warn 与计数，不阻断合并——这说明它是优化，不是正确性环节。

### `CombinedDeletionPolicy` 的两个提交位置

该策略在 `onCommit` 里把最新提交记为 `lastCommit`，把 max_seqno 不超过 global checkpoint 的最高提交记为 `safeCommit`；两个位置都可以被快照钉住。`indexOfKeptCommits` 自后向前扫描，跳过 translog UUID 不同的提交，找到 max_seqno 不超过 checkpoint 的最高位置；找不到时退化成最老提交。`findSafeCommitPoint` 是这个逻辑的静态版本。这两个位置决定了恢复时「哪些段文件不能删」：只要还有快照引用某个提交，那个提交引用的段文件就必须留着。

<figure class="wiki-viz" data-viz="opensearch-immutable-segment-state-diff" data-kind="state-diff" data-title="一次更新前后的段集合：老段保留为删除标记，新段追加，合并后才整体重写"></figure>

## 怎么实现的

### 第一步：写入先进内存缓冲和 translog

`IndexShard.applyIndexOperationOnPrimary` 接收一次主分片写操作，经过版本/来源检查后交给 `InternalEngine.indexIntoLucene`。这一刻还没有段产生：文档先进入内存索引缓冲，操作先追加到 translog。translog 先行是可恢复性的前提；段此时既不可搜也不持久。

### 第二步：refresh 把缓冲刷成新段并换 reader

`InternalEngine.refresh` 让 Lucene 把内存缓冲刷成一个或几个新段，然后更换 reader。这个过程不修改任何已有段文件，只是让新段进入「可搜」状态。refresh 之后，同一个查询会同时看到老段与新段，新文档按文档号出现在各自的段里；这也是为什么顶层结果需要按分数或排序键归并各段的命中。

### 第三步：更新与删除都变成追加

更新并不会去老段里改字节。它给老文档号打一个删除标记（Lucene 的软删除或硬删除计数），然后把新文档作为新记录追加到当前内存缓冲；下一次 refresh 再生成新段。删除则只打标记、不追加。所以一次「改一条」在段视图里表现为：老段 `delDocCount` 增加，新段 `docCount` 增加。`Engine.getSegmentInfo` 里 `docCount = maxDoc - delCount - softDelCount` 这行，正是这个语义的直接体现。

### 第四步：合并触发条件由策略决定

`OpenSearchTieredMergePolicy.findForcedMerges` 等入口按段大小、层数、删除比例等规则挑出待合并段。合并一旦开始，`OnGoingMerge` 记录参与段的集合，调度器据此限流与展示。合并线程读取这些段的完整内容，跳过已删除文档，把存活文档写入一批新文件；这一步是「整体重写」，不是增量打补丁。

### 第五步：合并产物先预热再发布

`MergedSegmentWarmer.warm` 在 `mergeMiddle` 阶段被调用。它先判断段复制预热开关与段大小阈值，满足条件的段才做预热；预热完成后通过 `indexShard.publishMergedSegment` 把段发布出去。值得注意的是失败处理：预热异常只记 warn 并累加失败计数，合并照常完成——这再次说明预热是降低首次查询抖动的性能手段，不参与正确性。

### 第六步：flush 生成新提交点

`InternalEngine.flush` 判断是否需要新提交（有未提交改动、被强制、周期性触发、或 local checkpoint 过期）。若需要，先滚动 translog 代，再调 `commitIndexWriter`，把 translog UUID、local checkpoint、max_seqno、history UUID、最小保留 seqno 等写进提交数据，调用 `writer.commit()` 生成新的提交点。只有提交成功后，`refreshLastCommittedSegmentInfos` 才会从 `Store.readLastCommittedSegmentsInfo` 重新读取 `lastCommittedSegmentInfos`。

### 第七步：老文件的回收由删除策略把关

提交点更新后，`CombinedDeletionPolicy.onCommit` 重新计算 `lastCommit` 与 `safeCommit`，并删除不再被快照引用、且不是安全提交的老提交。每个提交通过 `commit.delete()` 释放其引用的段文件；但只要有快照或安全提交还引用某个段，那个段文件就不能删。这解释了为什么一次大合并之后磁盘占用可能不降反升：老段还被旧提交钉着，新段已经写好了。

### 第八步：视图对齐

`Engine.getSegmentInfo` 把三份信息合并：外部 reader 的叶子、内部 reader 的叶子、提交点里的 `SegmentCommitInfo`。同名段只在第一次出现时从 reader 或提交点填字段，第二次只标记 `committed`。返回数组按 generation 排序。用户在 `_segments` API 里看到的 `search`、`committed`、`delDocCount` 就是这么拼出来的；它不是某一份单一数据结构的直接转储。

### 第九步：为什么不可变让并发变简单

因为段内容固定，读路径可以长时间持有段引用而不担心内容漂移；删除与更新只追加标记与新文档，不需要在文件内部挪动字节，也就不需要行级写锁。代价被集中到合并：合并是唯一会「重写已存在内容」的地方，所以它必须由专门的调度器限流，并且需要 `OnGoingMerge` 这类可查状态来支撑排障。

### 第十步：与主核页式存储的对照

主核 `engine/db/` 用可变页 + freelist，更新在原页上做，回收靠改 freelist；OpenSearch 用不可变段 + 合并，更新靠重写整段。前者随机更新便宜、空间回收细粒度，但每页都要 latch 与脏页追踪；后者读路径简单、可缓存，但一次更新要等合并才真正物理生效。这不是优劣之分，而是负载形态不同：日志与搜索偏追加读多，适合段；OLTP 偏原地更新，适合页。

<figure class="wiki-viz" data-viz="opensearch-immutable-segment-write-flow" data-kind="flow-chart" data-title="一次写入到段生命周期的分叉：缓冲、refresh、更新删除、合并、flush 与回收"></figure>

## 一次操作里数据怎么变

拿一个已经有一个段 `_0` 的索引，看「写入一条新文档 → 更新一条老文档 → refresh → flush → 合并」这一串动作。

1. **写入**：`IndexShard.applyIndexOperationOnPrimary` 调 `InternalEngine.indexIntoLucene`。新文档进内存缓冲，translog 追加一条；此时磁盘上仍只有 `_0`。
2. **更新**：老文档属于 `_0`，引擎给它的文档号打删除标记，新版本文档进入内存缓冲。磁盘上 `_0` 的倒排文件一字未改，只是删除计数要等下次刷新提交才反映到段视图。
3. **refresh**：缓冲被刷成新段 `_1`。查询现在同时搜 `_0` 与 `_1`；`_0` 的命中被删除集合过滤，`_1` 提供新值。段集合从 `{_0}` 变成 `{_0, _1}`。
4. **flush**：`InternalEngine.commitIndexWriter` 写新的提交数据，`writer.commit()` 生成新的 `segments_N`；随后 `refreshLastCommittedSegmentInfos` 更新 `lastCommittedSegmentInfos`。这时 `{_0, _1}` 才成为已提交集合，重启后可见。
5. **合并**：`OpenSearchTieredMergePolicy` 选 `_0` 与 `_1` 合并。`MergedSegmentWarmer.warm` 判断段大小达标后预热，再 `publishMergedSegment` 发布；合并产物 `_2` 包含存活文档，老文档已被跳过。
6. **回收**：新的提交点引用 `_2`；`CombinedDeletionPolicy` 确认没有快照钉住 `_0`/`_1` 后，删除旧提交，`_0`/`_1` 的文件才真正从磁盘消失。段集合最终变成 `{_2}`。
7. **视图**：`Engine.getSegmentInfo` 返回的数组里，`_2` 同时是 `search=true` 与 `committed=true`；合并期间 `_0`/`_1` 仍可能作为 `search=true` 出现，直到 reader 切换到 `_2`。

整条链的关键不是某一步特别巧妙，而是**每一步都只做一种改动**：写入只追加，refresh 只换可见性，flush 只换提交点，合并才重写内容，删除策略只回收无人引用的文件。把两步合并成一步（例如让 refresh 同时提交、让删除立刻抹掉倒排记录）会立刻破坏这套系统的并发性与可恢复性。

再看一个容易忽略的细节：第 3 步之后 `_0` 仍然完整躺在磁盘上，只是多了删除计数；第 4 步之后 `_1` 才获得「重启可见」的资格，但在第 5 步合并之前，重启恢复仍要同时处理 `_0` 的删除标记与 `_1` 的新文档。段的不可变性并没有让状态变简单，它只是把复杂度从「原地改字节」搬到了「谁来引用哪一组文件」。这也是为什么提交点、快照与安全提交在这一套设计里如此重要——它们是唯一能回答「此刻哪一组文件属于同一份数据」的依据。

## 关键取舍

**不可换的段内容，换来的读路径简单。** 段一旦写出就固定，读端可以安全缓存迭代器与偏移量；代价是更新要等合并才物理生效，删除在合并前只省查询命中、不省磁盘。

**refresh 与 flush 分离。** refresh 只换 reader，延迟低；flush 写提交点，成本高但决定重启可见性。把两者合一会让近实时搜索失去意义，但把职责分开也意味着「可搜」与「重启可见」之间有一段由 translog 兜底的时间窗。

**合并是唯一的内容重写点。** 把重写集中到合并，调度、限流、预热、可观测都只需在一处做；代价是合并期间磁盘与 IO 会出现尖峰，需要 `OnGoingMerge` 与限流机制配合。

**提交点引用而非直接删除。** 老文件是否回收由 `CombinedDeletionPolicy` 根据快照钉住情况决定，而不是「合并成功立刻删」。这让快照与恢复有了稳定基座，代价是磁盘占用会滞后于逻辑删除。

**预热是优化不是正确性。** `MergedSegmentWarmer` 失败只记 warn，合并照常；这让预热策略可独立演进，代价是首次查询可能抖动。

## 边界与常见误解

- **以为更新会原地改写段文件。** 不会。更新 = 删除标记 + 新文档追加；只有合并会把老段整体重写成新段。
- **以为 refresh 会把数据写进提交点。** 不会。`InternalEngine.refresh` 只换 reader；`lastCommittedSegmentInfos` 要等 `flush` 成功后的 `refreshLastCommittedSegmentInfos` 才更新。
- **以为删除标记立刻释放磁盘。** 不会。逻辑删除只影响查询命中；物理回收要等合并写好新段、且老提交不再被快照钉住。
- **以为 `search` 与 `committed` 是一回事。** 不是。`Engine.getSegmentInfo` 分别填这两个字段，一个段可以可搜未提交，也可以已提交但当前 reader 没加载。
- **以为合并失败会破坏已有段。** 不会。合并写新段，成功后才切换；失败时老段仍然完整。`OnGoingMerge` 与调度器的存在正是为了让这个过程可控可查。
- **以为段内文件格式由 OpenSearch 定义。** 反大部分由 Lucene 提供；OpenSearch 自己负责的是逐字段格式选择、合并调度、预热发布和提交点管理。
- **以为文档号跨段稳定。** 不稳定。文档号在段内编号，合并重排后会变；任何跨段缓存绝对文档号的做法都不成立。
- **以为预热失败会让合并回滚。** 不会。`MergedSegmentWarmer.warm` 的异常只记 warn 与计数，合并照常完成。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/engine/InternalEngine.java` | `InternalEngine` / `indexIntoLucene` | 写入翻译为 Lucene 文档、进入内存缓冲 |
| `index/engine/InternalEngine.java` | `refresh` / `flush` | 换 reader 与写提交点两条独立路径 |
| `index/engine/InternalEngine.java` | `lastCommittedSegmentInfos` / `commitIndexWriter` | 提交点引用与提交数据写入 |
| `index/engine/Engine.java` | `getSegmentInfo` / `Segment` | 可搜集合与已提交集合的视图对齐 |
| `index/shard/IndexShard.java` | `applyIndexOperationOnPrimary` / `publishMergedSegment` | 分片写入口与合并段发布 |
| `index/OpenSearchTieredMergePolicy.java` | `findForcedMerges` / `SegmentCommitInfo` | 待合并段的选择 |
| `index/merge/OnGoingMerge.java` | `OnGoingMerge` | 合并的运行期可查状态 |
| `index/engine/MergedSegmentWarmer.java` | `warm` / `shouldWarm` | 合并产物的预热与发布前判断 |
| `index/engine/CombinedDeletionPolicy.java` | `onCommit` / `safeCommit` / `lastCommit` | 提交点回收与老文件释放把关 |
| `index/store/Store.java` | `readLastCommittedSegmentsInfo` / `getSegmentMetadataMap` | 从提交点读取段集合与文件元数据 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`index/engine`、`index/merge`、`index/store` 子树，本页符号的出处。
- [Lucene 官方文档：IndexWriter 与段合并](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexWriter.html)：段刷出、合并与提交点的底层契约。
- [OpenSearch 官方文档：索引与分片](https://docs.opensearch.org/latest/im-plugin/index/index/)：用户视角下 refresh、flush 与段的行为。

## 与主核 / AI 的关系

**其一，把「改内容」与「改可见性」分开。** OpenSearch 的 refresh 只换 reader，flush 只换提交点，合并才重写内容；三件事各有自己的触发条件与代价。给 agent 设计状态机时，把「数据变更」「可见性变更」「持久化变更」拆成三个动作，比塞进一个 `write()` 更容易解释与排障。

**其二，让每个动作只做一种改动，能把并发正确性问题集中到一处。** 段内容不可变让读端不需要行锁，所有写锁都集中在合并与提交点更新上。这提示我们：并发复杂度不是靠加更多锁解决的，而是靠让大多数路径只读不可变数据。

**其三，逻辑删除与物理回收必须解耦。** 删除标记立刻影响查询，但磁盘回收要等合并与快照引用释放。任何「删了就该立刻省空间」的直觉在带快照的系统里都是错的；把两件事分开，才能同时支持近实时查询与时间点恢复。

**其四，优化路径失败不能阻断主路径。** `MergedSegmentWarmer` 的异常只记 warn，合并照常。给 agent 加缓存、预热、预取这类快路径时，要把「失败时降级到主路径」写进设计，而不是让快路径成为新的单点故障。

**其五，运行期状态要可查。** `OnGoingMerge`、`Segment` 的 search/committed 双标记、`CombinedDeletionPolicy` 的 safe/last 两个提交位置，都是让 agent 能回答「现在发生了什么」的最小信息。缺了它们，agent 只能从最终一致性反推中间状态，排障成本会指数上升。
