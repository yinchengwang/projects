---
project: elasticsearch
feature: indexwriter-lucene
title: IndexWriter 与 Lucene 对接：ES 如何把文档交给 Lucene 建索引
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, createWriter, getIndexWriterConfig, writeLuceneDocuments, addDocs, addStaleDocs, updateDocs, indexWriter]
  - path: server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java
    symbols: [EngineConfig, getAnalyzer, getCodec, getSimilarity, getIndexingBufferSize, getMergedSegmentWarmer, getUseCompoundFile]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, failEngine, maybeFailEngine, FORCE_MERGE_UUID_KEY, HISTORY_UUID_KEY]
  - path: server/src/main/java/org/elasticsearch/index/store/Store.java
    symbols: [Store, directory, readLastCommittedSegmentsInfo]
  - path: server/src/main/java/org/elasticsearch/common/lucene/Lucene.java
    symbols: [Lucene, SOFT_DELETES_FIELD]
---

# IndexWriter 与 Lucene 对接：ES 如何把文档交给 Lucene 建索引

## 先讲个场景

一条索引请求经过解析、路由、版本检查之后，最终会落到分片上的一个 Java 对象：`InternalEngine`。它手里握着一个 Lucene 的 `IndexWriter`——真正把文档写成倒排、行存、DocValues 的那台引擎。ES 自己并不实现倒排算法，它做的是"把分布式语义翻译成 Lucene 能懂的一次本地写入"：这次写入是追加还是软更新？版本号写进哪个字段？软删除标记打到哪里？写失败了该当成单条文档失败还是整台引擎报废？这些判断都在 `IndexWriter` 被调用之前完成，而真正落到磁盘的动作由 Lucene 负责。

理解这层对接的关键，是看清 ES 在"构造 writer"和"调用 writer"两件事上各做了什么。构造发生在分片引擎启动时：`InternalEngine` 的构造函数先打开 translog、读出上次提交的段信息、建好删除策略，然后调用 `createWriter()` 创建 `IndexWriter`。这次创建携带一整套配置——分析器、codec、相似度、内存缓冲、合并策略、软删除字段——基本是把 `EngineConfig` 里的每索引设置翻译成 `IndexWriterConfig` 的一个 setter。换句话说，**writer 的每一个行为开关都在 ES 这一层被显式设定**，Lucene 拿到的是一份已经填好的配置，不是默认配置。

调用发生在每次写入时：`writeLuceneDocuments` 根据写入计划，把一批 `LuceneDocument` 交给 `indexWriter.addDocuments` / `addDocument`，或者交给 `softUpdateDocuments` / `softUpdateDocument` 做软更新。这里有一个容易被忽略的事实——ES 从不调用硬删除：`ElasticsearchIndexWriter` 覆写了 `deleteDocuments`，在断言开启时直接抛 `AssertionError`。更新与删除统一走软删除字段，这既是 peer recovery 与 CCR 重放的基础，也是 ES 与裸 Lucene 使用方式最大的分野。

<figure class="wiki-viz" data-viz="es-iw-call-layers" data-kind="arch-layers" data-title="ES 索引层到 Lucene 写入层的调用分层"></figure>

## 一句话职责

`InternalEngine` 把每索引设置装配成 Lucene 的 `IndexWriterConfig`，创建并持有一个 `IndexWriter`，把带版本与软删除语义的文档写入翻译成对 writer 的追加或软更新调用，并围绕它管理 reader、失败判定与回滚。

## 机制是什么

### 一层薄薄的包装，但不只是包装

`InternalEngine` 里持有一个 `private final IndexWriter indexWriter`。它到 Lucene 的调用面很窄：写文档、取配置、读待刷字节、回滚、关闭。但围绕这点调用，ES 建立了一整套生命周期管理——writer 创建失败要包成 `EngineCreationFailureException`，reader 打开失败要 `maybeFailEngine` 并回滚，关闭时要先关 reader 再关 translog 最后 `indexWriter.rollback()`。所以这一层的职责不是"转发写入"，而是"管理一个 Lucene writer 的完整生命周期"。

### 构造期：把 EngineConfig 翻译成 IndexWriterConfig

`getIndexWriterConfig()` 是整个对接的配置中枢。它 `new IndexWriterConfig(engineConfig.getAnalyzer())` 起步，然后逐项设置：

- `setCommitOnClose(false)`——关闭时不提交，注释写明"we by default don't commit on close"，提交由 ES 用 translog 对齐后显式驱动；
- `setOpenMode(IndexWriterConfig.OpenMode.APPEND)`——以追加方式打开，绝不重建已有索引；
- `setIndexDeletionPolicy(indexDeletionPolicy)`——用 ES 自己的删除策略接管 Lucene 的提交点保留；
- `setInfoStream(...)`——测试 verbose 时用 Lucene 默认流，否则用 `LoggerInfoStream` 转发到 ES 日志；
- `setMergeScheduler(...)`、`setMergePolicy(wrapMergePolicy(mergePolicy))`——合并调度与策略都来自 ES 配置，策略外面再包一层用于记录合并段大小；
- `setSoftDeletesField(Lucene.SOFT_DELETES_FIELD)`——始终配置软删除字段，即使当前引擎禁用软删除，也要能打开带软删除的 Lucene 索引；
- `setSimilarity`、`setRAMBufferSizeMB(engineConfig.getIndexingBufferSize().getMbFrac())`、`setCodec`、`setUseCompoundFile`、`setIndexSort`、`setLeafSorter`——把评分、缓冲、物理格式、复合文件、排序全部下沉到 writer。

### 写入期：三种写入路径

`writeLuceneDocuments` 按 `IndexingStrategy` 分三条路：`plan.addStaleOpToLucene` 走 `addStaleDocs`（把旧文档先打上软删除标记再追加），`plan.useLuceneUpdateDocument` 走 `updateDocs`（软更新），其余走 `addDocs`（纯追加）。`addDocs` 对多文档批调 `indexWriter.addDocuments(docs)`；`updateDocs` 用 `IdFieldMapper.NAME` 构造 `Term`，调 `softUpdateDocuments` 或 `softUpdateDocument`，把 `softDeletesField` 作为参数传进去。这就是"ES 语义 → Lucene 调用"的翻译表。

### 失败判定：tragic 与普通文档错误的分界

写入 catch 到异常时，ES 用三个条件区分"这是单条文档的问题"还是"writer/引擎已经不可用"：异常不是 `AlreadyClosedException`、`indexWriter.getTragicException() == null`、且 `treatDocumentFailureAsTragicError(op)` 为 false。三条都满足才把异常塞进 `IndexResult` 返回（表示这条没写进去），否则原样重抛，交给上层 `maybeFailEngine` / `failEngine` 让整台引擎失败。源码注释解释得很直白：Lucene 内部多个异常触发 abort 时只有一个会"赢了"成为 tragic event，而只有那个赢的会关闭 writer，所以判断依据只能是"tragic 是否为空"——空则必是文档级失败。

### 回滚：两个明确的分支

writer 的回滚出现在两个位置。其一是 `createReaderManager`：打开 `DirectoryReader` 失败时 `maybeFailEngine("start", e)` 然后 `indexWriter.rollback()`，并在 finally 里关闭 reader 与 writer。其二是 `closeNoLock`：关闭前先关 reader manager 与 translog，然后 `indexWriter.rollback()`，注释写明"no need to commit in this case"，因为快照已经做过、translog 已同步；若回滚抛 `AlreadyClosedException` 则 `failOnTragicEvent` 后重抛。两条路径都体现同一态度：**关闭/失败时不提交，靠回滚退回到已提交点**。

<figure class="wiki-viz" data-viz="es-iw-write-sequence" data-kind="sequence-diagram" data-title="一次文档写入穿过 ES 与 Lucene 两层的时序"></figure>

## 数据结构长什么样

### writer 在引擎里的位置

| 对象 | 持有者 | 作用 |
|---|---|---|
| `IndexWriter` | `InternalEngine.indexWriter` | 真正的段写入、合并与提交执行者 |
| `IndexWriterConfig` | 构造期临时对象 | 承载分析器、codec、合并策略等全部配置 |
| `EngineConfig` | `InternalEngine.engineConfig` | 每索引设置的只读视图，配置的来源 |
| `Store` | 引擎持有 | 提供 `directory()`，即 writer 写入的目标目录 |
| `Lucene.SOFT_DELETES_FIELD` | 全局常量 | 软删除标记的 doc-values 字段名 |

### 配置项的来源与落点

| IndexWriterConfig setter | 值来自 | 语义 |
|---|---|---|
| 构造参数 Analyzer | `engineConfig.getAnalyzer()` | 默认分析器，索引期分词 |
| `setCommitOnClose` | 常量 false | 关闭不提交 |
| `setOpenMode` | 常量 APPEND | 追加打开 |
| `setIndexDeletionPolicy` | `newIndexDeletionPolicy(...)` | ES 的提交点保留策略 |
| `setMergeScheduler` | `createMergeScheduler(...)` | 合并调度，含线程池调度器 |
| `setSoftDeletesField` | `Lucene.SOFT_DELETES_FIELD` | 软删除字段，恒设置 |
| `setRAMBufferSizeMB` | `engineConfig.getIndexingBufferSize().getMbFrac()` | 索引内存缓冲上限 |
| `setCodec` | `engineConfig.getCodec()` | 物理格式，stateless 下再包一层 |
| `setUseCompoundFile` | `engineConfig.getUseCompoundFile()` | 小段是否打包 |

### 一次写入携带的字段

落到 Lucene 的每篇 `LuceneDocument` 不只带业务字段。`IdFieldMapper.NAME` 形式的 uid 字段用于软更新定位，`Lucene.SOFT_DELETES_FIELD` 在 stale 写入路径里被显式加到文档上（值是 1），版本号写进版本字段。这些字段是 ES 语义能翻译成 Lucene 调用的前提——没有 uid 字段就无法构造软更新的 `Term`，没有软删除字段就无法实现"旧版本留在段里、合并时按保留查询筛选"。

### 提交数据里的身份信息

writer 的 commit data 里带着 `Engine.HISTORY_UUID_KEY` 与 `Engine.FORCE_MERGE_UUID_KEY`。构造期用 `commitDataAsMap(writer)` 取出后，`loadHistoryUUID` 读历史 UUID——若缺失就抛 `IllegalStateException("commit doesn't contain history uuid")`。这两个 UUID 是分片身份与强制合并身份的持久化凭据：history UUID 在 peer recovery 中用来判断两端是否同一份数据，force merge UUID 用来标识一次强制合并。writer 不只是写文档，也承载这些引擎级元数据。

### writer 创建过程中的临时对象

构造 writer 是一次有多个中间对象的编排，理解这些对象的位置有助于看清谁拥有谁。`InternalEngine` 的构造函数里先 `store.incRef()` 拿到目录引用，这个引用一直持有到关闭时才 `store.decRef()`；然后 `newIndexDeletionPolicy(...)` 产生删除策略对象，它既交给 writer 的 `setIndexDeletionPolicy`，又被 translog 的删除策略引用；`newSoftDeletesPolicy()` 产生软删除策略，它提供 `getRetentionQuery(...)` 给合并策略，决定哪些软删除文档在合并时被保留。这些对象不是 writer 的一部分，而是 writer 行为的"输入参数"，它们的生命周期比单次写入更长，贯穿整个引擎存活期。

### 配置的两个来源层次

`getIndexWriterConfig` 里的值分两类。一类是常量与引擎内部产物：`setCommitOnClose(false)`、`setOpenMode(APPEND)`、`Lucene.SOFT_DELETES_FIELD` 是写死的纪律，`indexDeletionPolicy`、`mergeScheduler` 是构造期新建的协作对象。另一类是 `engineConfig` 提供的每索引设置：分析器、codec、相似度、索引缓冲、复合文件开关、排序、leaf sorter 都从 `EngineConfig` 的 getter 读出来。这个分层意味着：改一个索引设置只需改 `EngineConfig` 的来源，而"关闭不提交、追加打开、恒设软删除字段"这些纪律不受任何设置影响——它们不是可选项，而是 ES 使用 Lucene 的硬性约定。

### reader 与 writer 的共享关系

`ElasticsearchDirectoryReader.wrap(DirectoryReader.open(indexWriter), shardId)` 让 reader 直接从 writer 打开。此时 reader 与 writer 共享同一份内存中的索引状态：writer 缓冲里还没落盘的文档，通过 reopen 就能被 reader 看到。这个关系解释了两个现象——refresh 为什么能做到秒级可见（不必等 flush 成段），以及为什么关闭引擎时要先关 reader 再回滚 writer（reader 持有对 writer 内部结构的引用）。数据结构上 reader 不是 writer 的副本，而是它的一个视图。

<figure class="wiki-viz" data-viz="es-iw-rollback-branch" data-kind="flow-chart" data-title="writer 失败时的 tragic 判定与回滚分支"></figure>

## 怎么实现的

### 第一步：构造期先备齐依赖

`InternalEngine` 构造函数按严格顺序准备：`store.incRef()` 持有目录引用；`store.trimUnsafeCommits(...)` 清理不安全提交；`openTranslog(...)` 打开事务日志；`store.readLastCommittedSegmentsInfo()` 读出上次提交的段信息；`newSoftDeletesPolicy()` 与 `newIndexDeletionPolicy(...)` 建立软删除与删除策略；`createLocalCheckpointTracker(...)` 建本地检查点跟踪器。只有这些都就位，才调用 `createWriter()`。

### 第二步：createWriter 装配配置并实例化

`createWriter()` 先取 `getIndexWriterConfig()`，再调 `createWriter(store.directory(), iwc)`。后者（protected，便于测试覆写）返回一个 `new ElasticsearchIndexWriter(directory, iwc, logger)`。`createWriter()` 外层 catch `LockObtainFailedException`，打一条 "could not lock IndexWriter" 警告后重抛——这是 writer 拿不到目录写锁的路径，锁的细节属于索引目录管理那一层。整个创建过程若抛 `IOException` 或 `TranslogCorruptedException`，被包成 `EngineCreationFailureException("failed to create engine", e)`。

### 第三步：writer 子类挂上两个钩子

`ElasticsearchIndexWriter` 是 `IndexWriter` 的私有静态子类，覆写两个方法。`onTragicEvent` 在当前 merge scheduler 是 `ThreadPoolMergeScheduler` 时，先调 `mergeScheduler.onTragicEvent(tragedy)`（注释强调必须在 `IndexWriter#onTragicEvent` 之前执行），再在 finally 里 `super.onTragicEvent(tragedy, location)`。`deleteDocuments` 在断言开启时抛 `AssertionError("must not hard delete documents")`，关断言才落到 `super.deleteDocuments`。这两处钩子把 ES 的"软删除优先"和"tragic 要通知合并调度器"两条纪律钉死在 writer 子类里。

### 第四步：写入按计划选路

`writeLuceneDocuments` 拿到 `IndexingStrategy plan`，三条分支如前。`addStaleDocs` 给每篇文档 `doc.add(softDeletesField)` 后走 `addDocuments`；`updateDocs` 用 `new Term(IdFieldMapper.NAME, uid)` 定位，`softUpdateDocuments` / `softUpdateDocument` 把新版本写进当前 segment，旧文档靠软删除标记在合并时被选择性保留——这正是 peer recovery 与 CCR 重放能拿到历史操作的原因。`addDocs` 是纯追加，`numDocAppends.inc(docs.size())` 记指标。

### 第五步：失败时先判 tragic 再决定返回还是抛

`writeLuceneDocuments` 的 catch 块用三条判据区分文档级失败与引擎级失败。文档级失败返回一个带异常的 `IndexResult`，版本号用 `Versions.MATCH_ANY`（源码注释说这值实际不被使用）表示"没写进去"；引擎级失败原样重抛。批处理路径 `indexBatch` 里也有同样的判据，只是给批内每条未填结果的文档都生成一个 `IndexResult(ex, ...)`，保证批内每条都有结果。两处注释都指向同一个事实：tragic 为空是文档级失败的可靠信号。

### 第六步：引擎失败走 failEngine

`maybeFailEngine` 与 `failEngine` 定义在 `Engine` 层。`failEngine` 最终调 `eventListener.onFailedEngine(reason, failure)` 通知分片层，分片再决定是否需要重分配。writer 的 tragic 事件通过上述 `onTragicEvent` 钩子先把合并调度器拉入失败态，再走 Lucene 自己的 tragic 处理，从而让引擎失败与合并线程停止保持一致。

### 第七步：关闭与回滚

`closeNoLock` 里回滚前先关 reader manager 与 translog，再 `indexWriter.rollback()`，并断言 `ClusterApplierService.assertNotApplyingClusterState()`——不在应用集群状态时回滚。回滚抛 `AlreadyClosedException` 时 `failOnTragicEvent(ex)` 后重抛，其余异常只打 warn。reader 创建失败路径则是 `maybeFailEngine("start", e)` → `indexWriter.rollback()` → finally 关 reader 与 writer。两条路径都不提交：writer 退回上次提交点，未提交的业务数据由 translog 在恢复时重放。

### 第八步：writer 也是 reader 的来源

`createReaderManager` 用 `ElasticsearchDirectoryReader.wrap(DirectoryReader.open(indexWriter), shardId)` 从 writer 直接打开 reader。这意味着刚写进 writer 的文档（哪怕还没 flush 成段）能通过 reopen 被实时搜索到——refresh 的可见性就是建立在"从 writer 打开 reader"这条路径上。writer 因此同时是写入终点和近实时读取的起点。

## 一次操作里数据怎么变

跟踪一次更新操作从 ES 入口到 writer 落点，看五列：计划、uid、软删除字段、writer 调用、失败归类。

| 步 | 计划判定 | uid / Term | 软删除字段 | writer 调用 | 异常归类 |
|---|---|---|---|---|---|
| 0 | 文档不存在 | 无需定位 | 不添加 | `addDocuments` / `addDocument` | tragic 空→文档失败 |
| 1 | 文档存在，软更新 | `new Term(IdFieldMapper.NAME, uid)` | 作为参数传入 | `softUpdateDocuments` | tragic 空→文档失败 |
| 2 | stale 操作 | 无需定位 | `doc.add(softDeletesField)` | `addDocuments`（旧版先软删） | tragic 空→文档失败 |
| 3 | writer 已 abort | — | — | 任一调用抛异常 | tragic 非空→重抛 |
| 4 | reader 打开失败 | — | — | `indexWriter.rollback()` | 引擎创建失败 |

### 第 0 步：新建文档走纯追加

`plan` 判定文档不存在，`writeLuceneDocuments` 走 `addDocs`，调用 `indexWriter.addDocuments(docs)`（单篇用 `addDocument`）。文档带着版本号与 uid 字段写进新段，此时没有软删除标记。

### 第 1 步：更新文档走软更新

文档已存在时走 `updateDocs`，`new Term(IdFieldMapper.NAME, uid)` 用 uid 定位旧文档，`softUpdateDocuments` 把新版本写进当前 segment，旧文档被标记软删除而非物理删除。这就是"更新只追加、删除靠合并"在 writer 层面的落点。

### 第 2 步：stale 操作先打标记再追加

`plan.addStaleOpToLucene` 为真时，`addStaleDocs` 给每篇文档加 `softDeletesField` 再追加。语义是"这条操作比当前状态旧，写进去但立刻软删"，用于保证操作历史完整、供恢复与重放使用。

### 第 3 步：tragic 事件改变失败归类

若 writer 因合并或其他原因进入 abort 态，`getTragicException()` 非空。`writeLuceneDocuments` 的 catch 不再返回 `IndexResult`，而是原样重抛，触发 `failEngine` 链路；同时 `ElasticsearchIndexWriter.onTragicEvent` 已把合并调度器拉入失败态。

### 第 4 步：创建期失败整体回滚

若 writer 创建后 reader 打开失败，`maybeFailEngine("start", e)` 标记引擎失败，`indexWriter.rollback()` 撤回到提交点，finally 里关闭 reader 与 writer，最终向外抛 `EngineCreationFailureException`。分片此时没有可用引擎，需由上层重新分配或恢复。

### 不变的与变化的

四步里不变的是"写入永不硬删"——uid 定位、软删除标记、软更新调用贯穿所有更新路径；变化的是失败归类——tragic 是否为空决定这条异常是"一个文档没写进去"还是"整台引擎报废"。writer 本身始终是那个执行者，ES 只是把语义翻译好、把失败分好类。

## 关键取舍

### 取舍一：软删除优先 vs. 硬删除

ES 覆写 `deleteDocuments` 在断言下抛错，强制所有删除走软删除字段。代价是段里会积累软删除文档，需要合并来回收；收益是 peer recovery 与 CCR 能拿到完整操作历史，这正是分布式复制与跨集群复制的基础。

### 取舍二：关闭不提交 vs. 关闭即提交

`setCommitOnClose(false)` 让 writer 关闭不自动提交，提交由 ES 在 translog 对齐后显式驱动。好处是提交点与 translog 一致性可控；代价是 ES 必须自己维护 flush/commit 时机，这也是 `flushHoldingLock` 等机制存在的原因。

### 取舍三：配置全部显式 vs. 依赖 Lucene 默认

writer 的每一项行为都在 `getIndexWriterConfig` 里显式设定。好处是行为可解释、跨 Lucene 版本升级不会被默认值变化悄悄改变语义；代价是配置代码很长，每次 Lucene 新增开关都要判断是否需要在 ES 侧暴露。

### 取舍四：tragic 判空 vs. 逐异常分类

用 `getTragicException() == null` 作为文档级失败的判据，而不是逐个异常类型判断。好处是绕开"多个 abort 异常只有一个赢"的不确定性；代价是依赖 Lucene 对 tragic 的语义约定，版本升级时要重新验证这条假设。

## 边界与常见误解

**误解一：以为 ES 自己实现倒排写入。** 倒排、行存、DocValues 都由 Lucene 的 writer 写；ES 只做配置翻译、语义翻译与生命周期管理。

**误解二：以为 ES 会硬删除文档。** `ElasticsearchIndexWriter.deleteDocuments` 在断言开启时直接抛错，删除统一走软删除字段。

**误解三：以为 `setCommitOnClose(false)` 是疏忽。** 它是有意设置，提交由 ES 在 translog 对齐后显式驱动，避免关闭时产生不一致提交点。

**误解四：以为 writer 创建失败只是打个日志。** 它被包成 `EngineCreationFailureException`，分片失去引擎，需要上层恢复或重分配。

**误解五：以为软更新和追加走同一个 writer 方法。** 追加走 `addDocuments`，软更新走 `softUpdateDocuments` 并传 uid Term 与软删除字段，是两条不同调用路径。

**误解六：以为写入异常都返回 `IndexResult`。** 只有 tragic 为空且非 `AlreadyClosedException` 时才是文档级失败；tragic 非空要原样重抛触发 `failEngine`。

**误解七：以为回滚发生在提交之后。** 关闭与启动期回滚都明确不提交——回滚是退回到上次提交点，未提交数据靠 translog 重放。

**误解八：以为 reader 与 writer 无关。** `DirectoryReader.open(indexWriter)` 直接从 writer 开 reader，这是 refresh 近实时可见性的基础，reader 是 writer 内部状态的一个视图而非副本。

**误解九：以为 `ElasticsearchIndexWriter` 只是换个名字。** 它覆写了 `onTragicEvent` 与 `deleteDocuments` 两个关键钩子，把" tragic 先通知合并调度器"与"禁止硬删除"两条纪律钉在 writer 子类里。

**误解十：以为提交数据只是些无关紧要的元数据。** `HISTORY_UUID_KEY` 缺失会直接抛 `IllegalStateException`，它是分片身份的持久化凭据，peer recovery 要靠它判断两端数据是否同源。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `createWriter` / `getIndexWriterConfig` | 装配配置并实例化 writer |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `writeLuceneDocuments` | 追加/软更新/软删三条写入路径 |
| `server/src/main/java/org/elasticsearch/index/engine/EngineConfig.java` | `getAnalyzer` / `getCodec` | 配置的来源 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `failEngine` / `maybeFailEngine` | 引擎失败判定与上报 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `directory` | writer 写入的目标目录 |
| `server/src/main/java/org/elasticsearch/common/lucene/Lucene.java` | `SOFT_DELETES_FIELD` | 软删除字段名 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`InternalEngine`、`EngineConfig`、`Engine` 的源码出处。
- [Lucene IndexWriter 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/index/IndexWriter.html)：writer 的写入、提交与回滚语义。
- [Elasticsearch 索引模块文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：每索引设置如何落到引擎配置。

## 与主核 / AI 的关系

主核用单一写路径把 WAL 与页缓存串起来，ES 则把"配置翻译—语义翻译—失败分类"拆成三个明确的层次。五条工程启示：

1. **配置显式化。** writer 的每项行为都在一处显式设定，升级底层引擎时不会被默认值变化改变语义——AI 系统调用外部库也应显式传参，不依赖默认值。
2. **语义在调用前翻译。** uid 定位、软删除标记、版本字段都在调用 Lucene 之前备好，底层只负责执行——把领域语义留在自己这层，外部引擎保持通用。
3. **失败分级。** 用 tragic 是否为空区分单条失败与整体不可用，让协调层只需处理两种产物——AI agent 的工具失败也应区分"这条失败"与"这个工具报废"。
4. **不硬删、留历史。** 软删除优先让恢复与重放有完整操作序列——需要撤销的系统必须保留前像，不能只留当前态。
5. **回滚不提交。** 关闭与启动失败都退回提交点，未提交数据交给日志重放——把"持久化"收敛到一个显式动作，避免多处提交点不一致。
