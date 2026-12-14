---
project: elasticsearch
feature: segment-immutable
title: 不可变段：写入只追加，更新靠合并
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java
    symbols: [LuceneFilesExtensions, SI, DOC, POS, PAY, TIM, TIP, DVD, DVM, VEC]
  - path: server/src/main/java/org/elasticsearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, readSegmentsInfo, MetadataSnapshot, getMetadata, loadFromIndexCommit, cleanupAndVerify]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, indexWriter, lastCommittedSegmentInfos, flushHoldingLock, shouldPeriodicallyFlush, refreshLastCommittedSegmentInfos, maybeRefresh, softUpdateDocuments]
  - path: server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java
    symbols: [MergePolicyConfig, DEFAULT_MERGE_FACTOR, DEFAULT_SEGMENTS_PER_TIER, tieredMergePolicy]
  - path: server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java
    symbols: [ElasticsearchConcurrentMergeScheduler, maybeStall, doMerge, beforeMerge]
  - path: server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, findSafeCommitPoint, getSafeCommitInfo]
---

# 不可变段：写入只追加，更新靠合并

## 先讲个场景

你往一个 Elasticsearch 索引里连续写三条文档，refresh 之后立刻用 `_search` 能看到它们。接着你更新其中一条文档的一个字段，再查，看到的已经是新值。直觉上你以为 Elasticsearch 把磁盘上那份文档「改掉了」——但如果此时你去数据目录里看文件列表，会发现旧文件并没有被就地改写：它还在，只是不再被当前提交点引用；新值写进了另一个新段。真正把旧段与新段整理成一个更干净的段的，是稍后异步发生的合并。

这个「写了不改、改了就换」的行为，正是 Lucene 段（segment）不可变性的直接后果。Elasticsearch 自己并不实现倒排表的字节布局，它背后是 Lucene；而 Lucene 的核心约定是：一个段一旦写完就再也不会变。删除通过单独的分片文件记录，更新通过「删旧+写新」表达，段与段的数量增长靠合并来收敛。理解这一点，你才能解释三件看起来矛盾的事：为什么 refresh 很便宜而 flush 很贵；为什么一次更新会让磁盘上暂时出现两份数据；为什么一次大合并期间磁盘空间会先涨后降。

这一页把这三条线索落到 Elasticsearch 自己的源码上。Elasticsearch 在这一机制里的角色是「段的持有者与调度者」：它用 `InternalEngine` 持有一个 `IndexWriter`，把写入、刷新、提交、合并串成一条流水线；用 `Store` 读取提交点、管理哪些文件属于当前可见集合；用 `MergePolicyConfig` 和 `ElasticsearchConcurrentMergeScheduler` 决定什么时候合并、合并多快；用 `CombinedDeletionPolicy` 在多个提交点之间挑出安全的那个。它不重写 Lucene 的段格式，但整条「段集合如何演化」的故事都在这些文件里。

读完你应该能回答：一个段由哪些文件组成、为什么这些文件可以被 mmap 长期缓存；一次 update 为什么是「软删加追加」而不是原地写；一次 flush 前后 `lastCommittedSegmentInfos` 到底换了什么；以及为什么合并期间磁盘空间会先膨胀。

## 一句话职责

不可变段机制把「修改数据」这个动作拆成两件可独立推进的事：**新数据只追加到新段，旧数据标记为删除，随后由合并把仍存活的文档拷贝进更大的新段并整体丢弃旧段**。Elasticsearch 在这里负责持有 `IndexWriter`、驱动 refresh 与 flush、选择合并策略与调度、并从提交点读出当前有效段集合；段内部的字节格式交给 Lucene，但段的生命周期完全由 Elasticsearch 编排。

<figure class="wiki-viz" data-viz="elasticsearch-segment-immutable-layers" data-kind="arch-layers" data-title="索引、分片、段与段内文件四层之间的关系"></figure>

## 机制是什么

### 用户能用它做什么

对使用者来说，不可变段最直观的体现是「写入即可见，但持久性另算」。文档写入后先进入内存缓冲与 translog，refresh 之后变成一个可被搜索的新段——此时数据还没落到稳定的提交点，但已经能被搜到。真正把段集合Durability 固定下来的是 flush，它让 `IndexWriter` 提交一次，生成新的提交点。使用者感知不到段，但 `_cat/segments` 暴露的正是这一层：每个段有自己的文档数、删除数、大小与生成号。

### 段是文件集合，不是单个文件

`LuceneFilesExtensions` 这个枚举把 Elasticsearch 认识的 Lucene 文件扩展名逐一列出来，并标注它是不是元数据、是否适合 mmap。一个段不是一份文件，而是一组各司其职的文件：`.si` 是段信息，`.tim`/`.tip` 是词项字典与索引，`.doc` 是频率，`.pos`/`.pay` 是位置与 payload，`.dvd`/`.dvm` 是 doc values，`.vec`/`.vex`/`.vem` 是向量数据与索引，`.liv` 是存活文档集合。枚举里甚至为每类文件写了取舍理由：`.dvd` 与 `.tim` 的注释都写「性能敏感、页缓存热点，所以用 mmap」，而 `.cfs` 复合文件的注释写基准测试表明不 mmap 反而更好。

### 为什么不可变能换来简单性

段一旦写完就不再变，带来的直接好处是：文件可以被 mmap 后长期驻留页缓存，读取路径上不需要写锁；多个读者可以同时持有同一个段的引用而互不干扰；索引损坏的判定可以退化为「文件是否在提交点里、校验和是否匹配」。`Store.MetadataSnapshot` 正是把提交点里引用的文件与校验和收成一个不可变快照，恢复时按字节比对，而不是逐条数据重放。代价则是更新不能原地做——必须「标记旧文档删除，再追加新文档」，段数量因此只增不减，直到合并介入。

### 删除与更新如何表达

Lucene 把删除记录在与段同名的 `.liv` 文件里，用文档号位图标记哪些文档已死；搜索时靠存活位过滤结果。Elasticsearch 在这一层之上还做了软删除：`InternalEngine.softUpdateDocuments` 用 uid 词项做更新，把旧版本留在段里并打上软删除标记，这样副本恢复与版本冲突检测才能拿到历史。`InternalEngine` 里的 `lastCommittedSegmentInfos` 保存最后一次提交时的段信息，flush 之后会调 `refreshLastCommittedSegmentInfos` 重新读取它——段集合的更替就是在这里被感知到的。

### 合并负责收敛

合并是唯一能把多个段变成一个更大段的路径。`MergePolicyConfig` 同时持有 `tieredMergePolicy` 与时间序列用的合并策略，`DEFAULT_MERGE_FACTOR` 默认 32（注释明确说与 Lucene 默认 8 不同），`DEFAULT_SEGMENTS_PER_TIER` 控制每层允许多少段。调度侧 `ElasticsearchConcurrentMergeScheduler` 决定并发合并的线程数，它的 `maybeStall` 恒返回 true，把「是否暂停写入」的责任上移到索引限流。这两个层次的分工，让「何时合并」与「合并多快」可以独立调节。

### 它不解决什么

段机制不负责决定可见性频率，那是 refresh 的事；不负责崩溃后 translog 重放，那是事务日志的事；也不负责分片如何在节点间分布，那是路由与分配的事。它只回答一个问题：已经写进索引的数据，以什么形态存在、怎样被安全替换。

<figure class="wiki-viz" data-viz="elasticsearch-segment-immutable-files" data-kind="array-segments" data-title="一个段内 .si/.tim/.tip/.doc/.pos/.dvd/.liv 等文件的分段布局"></figure>

## 数据结构长什么样

### `LuceneFilesExtensions` 是一张带元数据的扩展名表

枚举的每个常量有四个字段：扩展名字符串、人可读的描述、是否元数据、是否用 mmap。比如 `SI("si", "Segment Info", true, false)` 说明段信息是元数据但不 mmap；`DOC("doc", "Frequencies", false, true)` 说明频率文件用 mmap；`DVD("dvd", "DocValues", false, true)` 的说明写着 doc values 性能敏感、是页缓存热点，所以用 mmap。这张表是 `Store` 判断文件身份的依据：`isLuceneExtension` 与 `fromFile` 把磁盘上的文件名映射回枚举，恢复时对每类文件采取不同处理。

| 扩展名 | 含义 | 元数据 | mmap | 谁写它 |
|---|---|---|---|---|
| `.si` | 段信息 | 是 | 否 | 段写入完成时 |
| `.tim` / `.tip` | 词项字典与索引 | 否 | 是 | postings 写入器 |
| `.doc` | 词频与文档号差 | 否 | 是 | postings 写入器 |
| `.pos` / `.pay` | 位置与 payload | 否 | 否 | postings 写入器 |
| `.dvd` / `.dvm` | doc values 数据与元数据 | 否 / 是 | 是 / 否 | doc values 写入器 |
| `.vec` / `.vex` / `.vem` | 向量数据、索引与元数据 | 否 / 否 / 是 | 是 / 是 / 否 | knn 向量写入器 |
| `.liv` | 存活文档集合 | 否 | 否 | 删除应用时 |

这张表之所以重要，是因为它把「段不可变」落到了文件粒度：每一种文件都有明确的写入时机与读取方式，没有任何一种文件会在段发布后被原地改写。`.si` 描述段本身有哪些文件、文档数与删除数；`.tim` 与 `.tip` 是词项查找的入口，mmap 后能常驻页缓存；`.doc` 存文档号差值与词频；`.liv` 是唯一会随删除而更新的文件，但更新方式是重写整份位图，而不是在已有文件里翻动某一位。字段信息在 `.fnm`，norm 在 `.nvd`/`.nvm`，存储字段在 `.fdt`/`.fdx`，它们同样遵循「写时生成、发布后只读」的约定。

### `SegmentInfos` 是段的清单

`Store.readLastCommittedSegmentsInfo` 返回 `SegmentInfos`，它记录了当前提交点引用的所有段以及提交的用户数据。`Store.MetadataSnapshot.loadFromIndexCommit` 会遍历其中的每个 `SegmentCommitInfo`，把段里的每个文件登记成 `StoreFileMetadata`（带校验和），再加上 `segments_N` 这个提交点文件本身。于是「哪些文件有效」变成一个简单的集合查询：属于快照的就是有效的，不属于的就是待删除或尚未提交的。

`MetadataSnapshot` 的注释还专门指出，它会忽略 `segments.gen` 这个可选文件；恢复时逐文件比对校验和，按段分组，再单独比较每个提交的 `segments_N`。这意味着「段集合是否一致」可以用纯文件级别的校验来判断，不需要理解段内部格式——这正是不可变性换来的最大简化。

### `lastCommittedSegmentInfos` 是引擎侧的镜像

`InternalEngine` 在构造时调 `store.readLastCommittedSegmentsInfo()` 初始化这个字段，并从它的 `userData` 里恢复 `historyUUID`、序列信息等。flush 路径里，提交完成后会调 `refreshLastCommittedSegmentInfos` 重新读取，然后取 `getGeneration()` 作为新代次。这个字段把「磁盘上的提交点」与「引擎内存里的段视图」连接起来：提交点是权威，引擎只是它的缓存。

### 合并策略配置是两个策略加一组旋钮

`MergePolicyConfig` 把 `tieredMergePolicy` 与 `timeBasedMergePolicy` 同时握在手里，前者是通用的分层合并，后者用于时间序列索引（只合并相邻段）。`DEFAULT_MERGE_FACTOR = 32` 与 `DEFAULT_SEGMENTS_PER_TIER` 决定一次合并挑多少段；`MergeSchedulerConfig` 则管 `MAX_THREAD_COUNT_SETTING` 与自动限流。配置层与调度层的分离，是理解合并期间磁盘行为的前提。

<figure class="wiki-viz" data-viz="elasticsearch-segment-immutable-diff" data-kind="state-diff" data-title="三次写入与一次 flush 前后段集合的变化"></figure>

## 怎么实现的

### 第一步：写入先变成内存中的文档

文档进入 `InternalEngine` 后，先写 translog 保证耐久，再进入 `IndexWriter` 的内存缓冲。此时磁盘上没有任何新段，搜索也看不到这批文档。也就是说，「写入完成」与「出现新段」中间隔着一次 refresh——这一层分离是不可变段机制能被高效实现的前提：如果每写一条就生成一个段，段数量会瞬间爆炸。

### 第二步：refresh 把缓冲刷成新段

`InternalEngine.maybeRefresh` 是 refresh 的入口，它最终会走 `referenceManager.maybeRefresh()` 或 `maybeRefreshBlocking()`，让 `IndexWriter` 把内存中的文档刷成一个新段并提交给一个新的 reader。新段一旦生成就是不可变的：它有自己的 `.si`、`.tim`、`.doc` 等文件，之后不会再被修改。refresh 不触碰 translog，也不生成新的提交点——所以 refresh 之后可见的数据，在崩溃后仍要靠 translog 重放才能恢复。

### 第三步：更新用「软删 + 追加」表达

`InternalEngine.softUpdateDocuments` 用 uid 词项定位旧文档，把它标记为软删除，然后把新文档作为一条新记录追加。结果是一个段里同时存在旧版本（已死）和新版本（存活）。`SegmentInfos` 里的删除数会增长，`.liv` 文件记录哪些文档号已死。搜索时靠存活位过滤，所以用户只看到新值；但物理上两份数据都在，直到合并把它们分开处理——旧版本在合并时会被丢弃，新版本会被拷贝到新段。

### 第四步：flush 生成新提交点

`InternalEngine.flushHoldingLock` 是提交路径。它先拿引擎读锁再拿 flush 锁，然后判断是否需要提交：有未提交改动、被调用方强制、达到周期阈值，或本地检查点比上次提交里的更靠新。条件满足时，它先 `translog.rollGeneration()` 滚动分代，再 `commitIndexWriter(indexWriter, translog)` 让 `IndexWriter` 提交，随后 `refresh("version_table_flush", ...)` 清理旧版本值，并 `translog.trimUnreferencedReaders()`。提交完成后调用 `refreshLastCommittedSegmentInfos()` 把磁盘上的新段集合同步到引擎内存，再用 `lastCommittedSegmentInfos.getGeneration()` 作为这次 flush 的代次回调给监听器。

### 第五步：提交点决定重启后谁可见

`Store.readSegmentsInfo` 在 `commit == null` 时走 `Lucene.readSegmentInfos(directory)`，否则走 `Lucene.readSegmentInfos(commit)`。前者读最新提交点，后者读指定提交点。`MetadataSnapshot` 只收录提交点引用的文件，并在 `getSegmentsFile()` 里把 `segments_N` 单独识别出来。`Store.cleanupAndVerify` 在清理时专门保护这些文件——注释写得很明白：先重命名所有临时文件，等段文件都成功重命名后再重命名提交点，避免留下半成品提交。这就是「不可变 + 提交点」组合带来的崩溃安全：要么整份旧提交点有效，要么整份新提交点有效，不会停在中间。

### 第六步：合并把段收敛

合并由 `MergePolicyConfig` 选段、`ElasticsearchConcurrentMergeScheduler` 调度。合并开始时，新段还没写完，旧段仍被当前提交点引用，所以两份数据同时在盘上——这就是大合并期间磁盘空间先涨的原因。合并完成后，`IndexWriter` 原子地切换提交点，新段生效，旧段文件不再被引用，`Store` 的清理逻辑才会删掉它们。`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒返回 true，把停写决策交给 `InternalEngine` 的索引限流，避免调度器自己锁死写入路径。

### 第七步：安全提交点由删除策略选择

`CombinedDeletionPolicy` 把 translog 保留策略与 Lucene 的提交删除策略合在一起，`findSafeCommitPoint` / `getSafeCommitInfo` 从多个提交点中挑出那个「恢复时既不会丢数据、又不会保留过多 translog」的提交点。合并与 flush 都在制造新提交点，而删除策略决定哪些旧提交点可以安全丢弃。这一层让「不可变段不断产生新版本」不会无限堆积提交点。

## 一次操作里数据怎么变

跟着一次「写入三条文档 → refresh → 更新一条 → flush → 合并」的操作看段集合的变化。

1. **写入三条**：translog 多三条记录，`IndexWriter` 内存缓冲多三条文档，磁盘段集合为空。此时 `_search` 看不到它们。
2. **refresh**：生成段 `_0`，含三条文档，`.si`/`.tim`/`.doc` 等文件落盘。段集合从空变成 `{_0}`。`_search` 能看到三条。提交点未变。
3. **更新一条**：translog 多一条更新记录，内存缓冲多一条新文档，段 `_0` 本身一个字节没改。此时搜索仍看到三条旧值。
4. **再 refresh**：生成段 `_1`，含新版本；段 `_0` 的 `.liv` 标一条删除。段集合变成 `{_0, _1}`。搜索看到三条，其中一条是新值。提交点仍未变。
5. **flush**：`IndexWriter` 提交，生成新的 `segments_N`，引用 `_0` 与 `_1`；translog 滚动到新一代。`lastCommittedSegmentInfos` 被刷新，代次 +1。崩溃后也能恢复到这个状态。
6. **合并**：合并策略选中 `_0` 与 `_1`，开始写新段 `_2`。这一刻盘上同时有 `_0`、`_1`、`_2`（未完成），空间占用最高。合并完成后提交点切到 `{_2}`，`_0`/`_1` 的文件变成孤儿，被 `Store.cleanupAndVerify` 删除。段集合收敛成一个。

整个过程里，没有任何一次操作去改写 `_0` 的 `.doc` 或 `.tim` 文件——它们从生成到删除都是只读的。变的只有：新增文件、`.liv` 位图、提交点指向的段清单，以及 `InternalEngine` 内存里的 `lastCommittedSegmentInfos`。

把这条时间线再展开一点，能看清「可见性」与「持久性」为什么能错开。第 2 步 refresh 之后，`_0` 已经对读者可见，但 `InternalEngine` 的 `lastCommittedSegmentInfos` 仍指向旧代次；此时如果进程崩溃，重启后 `Store.readLastCommittedSegmentsInfo()` 读不到 `_0`，只能从 translog 重放第 1 步的三条写入。第 5 步 flush 之后，`segments_N` 才把 `_0`/`_1` 写进提交点，重放边界随 translog 滚动前移。也就是说，段文件生成、读者可见、持久提交这三件事分别发生在 refresh、refresh 后的 reader 切换、flush 三个不同时刻——不可变性让它们之间没有相互阻塞的必要。

合并阶段还有一个容易被忽略的细节：第 6 步里 `_2` 在写完之前，任何其他读者都不会看到它。`IndexWriter` 只在合并完全成功、新段所有文件都落盘并校验通过后，才原子地切换提交点；若合并中途失败，旧段保持原样，新段的临时文件被清理。这种「先全部写好、再一次性切换」的做法，正是不可变段能够既支持并发读、又支持崩溃恢复的原因。

## 关键取舍

**源码事实：** `LuceneFilesExtensions` 里 `.dvd` 与 `.tim` 的注释都写「performance-sensitive and hot in the page cache, so we use mmap」；`.cfs` 的注释写「Benchmarks suggested that not mapping them hurts performance」。这两个结论方向相反，说明 mmap 与否是按文件访问模式逐个决定的，不是全局开关。`MergePolicyConfig.DEFAULT_MERGE_FACTOR = 32` 的注释明确说与 Lucene 默认的 8 不同。`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒返回 true，把停写责任交给 `InternalEngine.IndexThrottle`。

**架构推论：** 不可变性把并发控制问题变成了引用管理问题——读者只要持有段的引用就能安全读取，不需要锁住写入；写入只要追加新段就不会破坏读者的视图。代价是任何修改都要走「追加 + 标记 + 合并」三步，磁盘写放大比原地更新高。Elasticsearch 选择在读多写少的检索场景里接受这个代价。

**架构推论：** 提交点与段分离，让「可见」和「持久」成为两个独立维度。refresh 只改读者看到的段集合，不改提交点；flush 才改提交点。`InternalEngine.flushHoldingLock` 里那一串动作（滚动 translog → 提交 → 刷新版本表 → 裁剪 translog → 刷新段信息）本质上是在维护这两个维度之间的一致性边界。

**架构推论：** mmap 决策下沉到文件类型是「按访问模式优化」的典型。词项字典与 doc values 是随机读热点，mmap 让操作系统页缓存接管；位置与 payload 文件访问模式不同，不 mmap。这种细粒度取舍只有在段不可变、文件写完即冻结的前提下才成立——可变文件无法安全地长期 mmap。

**对 AI 工程的启示：** 把「修改」建模成「追加新版本 + 标记旧版本失效 + 后台收敛」，是很多系统里可复用的模式：向量索引的增量插入、特征存储的快照更新、乃至上下文版本管理都可以套这个形状。关键是要有明确的「提交点」概念，让读者知道自己看到的是哪个版本集合；否则多版本共存会变成数据不一致。

## 边界与常见误解

- **误解：更新会原地改写段文件。** 不会。段一旦写完就是只读的，更新通过「软删旧文档 + 追加新文档」表达，旧版本只在合并时才被物理丢弃。`.liv` 位图记录删除，不改写 `.doc`。
- **误解：refresh 之后数据就持久了。** 不持久。refresh 只让新段对搜索可见，没有生成新提交点；崩溃后这批数据要靠 translog 重放。持久化发生在 flush。
- **误解：段合并会把所有段合成一个。** 不会无条件合成。`tieredMergePolicy` 按层数与 `DEFAULT_MERGE_FACTOR` 挑段，时间序列索引还用专门的相邻段合并策略；单个超大段不会被反复重写。
- **误解：删除文档会立刻释放磁盘空间。** 不会。删除只是标记，空间要等包含该文档的段被合并、且新提交点切换后才真正释放。这也是大文档量删除后磁盘占用不降反升的原因。
- **误解：段越多查询越慢，应该随时 force merge。** force merge 成本很高，且会与写入竞争资源；`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒 true 说明连正常合并都把停写决策上交，强行合并更需要谨慎。
- **误解：`.liv` 的删除标记会马上把文档从倒排表里抹掉。** 不会。倒排表里的词项与文档号仍旧存在，只是查询时再用存活位过滤；文档真正从.postings 消失要等合并重写整段。所以「删了 100 万条」通常不会让 `.tim`/`.doc` 立刻变小。
- **误解：一个大段会比多个小段更容易维护。** 恰恰相反。Lucene 的合并策略会刻意避免反复重写超大段，因为重写一次的成本与段大小成正比；`DEFAULT_MAX_MERGE_AT_ONCE` 这类上限限制单次要处理的字节量。段数多带来的是元数据开销，而段过大带来的是合并尖峰，两者需要权衡。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java` | `LuceneFilesExtensions` | 段内各类文件的扩展名、元数据标记与 mmap 决策 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `readLastCommittedSegmentsInfo` | 读取当前提交点的段清单 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `MetadataSnapshot` | 提交点引用的文件与校验和快照 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `lastCommittedSegmentInfos` | 引擎内存里的已提交段视图 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushHoldingLock` | 提交路径：滚 translog、提交、刷新段信息 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `tieredMergePolicy` | 通用分层合并策略与参数 |
| `server/src/main/java/org/elasticsearch/index/engine/ElasticsearchConcurrentMergeScheduler.java` | `maybeStall` | 停写决策上移到索引限流 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `findSafeCommitPoint` | 在多个提交点里挑安全提交点 |

## 参考

- [Lucene 官方文档：IndexWriter 与段](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexWriter.html)
- [Elasticsearch 官方文档：索引模块](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)
- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Elasticsearch 段合并说明](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-merge.html)

## 与主核 / AI 的关系

主核（多模态数据库内核）的页式存储里，页是可变的：B+ 树节点分裂时在页内搬槽位、写 WAL 前像支持回滚。Elasticsearch 的段恰好相反——**不可变、只追加、靠合并收敛**。这不是优劣之分，而是负载不同：主核要支持高频原地更新与事务回滚，段式索引面对的是读多写少、批量写入的检索负载。

对 AI 工程更值得借鉴的是「提交点 + 不可变快照」这一对组合。向量索引的增量写入同样可以采用「新段只读 + 提交点切换」的形状，让查询侧无需加锁就能读到一致的版本集合；而 translog 与 flush 的分离提醒我们，**「可见」与「持久」是两个独立决策**，把它们混在一起的系统在崩溃恢复时往往没有好的中间状态可退。

另一条经验是 mmap 决策的粒度。主核对不同文件采用统一缓冲管理，Elasticsearch 则在 `LuceneFilesExtensions` 里逐类型决定 mmap 与否。在向量检索这类随机读密集的场景里，把「哪些数据结构值得常驻页缓存」做成显式声明，往往比统一策略更能压住尾延迟。
