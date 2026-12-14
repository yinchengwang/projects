---
project: opensearch
feature: indexwriter-lucene-bridge
title: IndexWriter 与 Lucene 对接：OpenSearch 如何把文档交给 Lucene 建索引
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/NativeLuceneIndexWriterFactory.java
    symbols: [NativeLuceneIndexWriterFactory, IndexWriterConfigBuilder, buildIndexWriterConfig, createWriter, AssertingIndexWriter, setUseCompoundFile]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [indexIntoLucene, getDocumentIndexWriter, documentIndexWriter, failOnTragicEvent, treatDocumentFailureAsTragicError, commitIndexWriter, createWriter]
  - path: server/src/main/java/org/opensearch/index/engine/EngineConfig.java
    symbols: [getAnalyzer, getSimilarity, getCodec, getIndexingBufferSize, useCompoundFile, getIndexSort]
  - path: server/src/main/java/org/opensearch/index/engine/LuceneIndexWriter.java
    symbols: [LuceneIndexWriter, addDocument, softUpdateDocument]
  - path: server/src/main/java/org/opensearch/index/engine/DocumentIndexWriter.java
    symbols: [DocumentIndexWriter, addDocuments, getTragicException]
  - path: server/src/main/java/org/opensearch/index/engine/CompositeIndexWriter.java
    symbols: [CompositeIndexWriter, accumulatingIndexWriter, getGroupingCriteriaForDoc]
  - path: server/src/main/java/org/opensearch/index/engine/IndexWriterFactory.java
    symbols: [IndexWriterFactory, createWriter]
---

# IndexWriter 与 Lucene 对接：OpenSearch 如何把文档交给 Lucene 建索引

## 先讲个场景

你发一条 `index` 请求，文档带着 JSON、`_id`、版本号、序列号落到某个分片。OpenSearch 自己并不写倒排表——真正把字段拆成词项、写进段文件的是 Lucene 的 `IndexWriter`。中间那一层就是这一页的主角：`InternalEngine` 决定「这条文档是新增、更新还是陈旧回放」，`DocumentIndexWriter` 把决定翻译成 Lucene 的 `addDocument` 或 `softUpdateDocument` 调用，而 `NativeLuceneIndexWriterFactory` 负责把 OpenSearch 的索引配置组装成 Lucene 能懂的 `IndexWriterConfig`。

这层对接看着只是「调一下 Lucene」，实际藏着三件必须做对的事。第一，`IndexWriter` 的配置项有几十个——分析器、相似度、codec、合并策略、软删除字段、buffering 大小、提交策略——每个都要从 `EngineConfig` 里准确地翻译过去，翻错一个就会让 Lucene 写出语义错误的段。第二，`IndexWriter` 是整个分片唯一的写入入口，创建时要么成功、要么因拿不到写锁失败，失败路径必须干净。第三，写入异常要分两类：单条文档的格式错误只该让这条请求失败，而让 writer 进入 tragic 状态的致命错误必须让整个分片下线。把这三件事分清楚，才算真正理解 OpenSearch 与 Lucene 的边界。

OpenSearch 在这里的设计取向很一致：它把 Lucene 当成一个能力强大的内核，自己做配置翻译、生命周期管理和失败分类，但不去改内核的写盘逻辑。读代码时只要记住「谁负责算、谁负责传」，这条调用链就不会乱。

<figure class="wiki-viz" data-viz="os-iw-bridge-layers" data-kind="arch-layers" data-title="从分片到 Lucene IndexWriter 的四层调用分层"></figure>

## 一句话职责

把 OpenSearch 的写入意图翻译成 Lucene `IndexWriter` 的配置与调用：工厂组装 `IndexWriterConfig`，引擎用 `DocumentIndexWriter` 门面执行增删改，并把单条失败与致命失败分开处理。

## 机制是什么

### 两层各自负责什么

OpenSearch 的索引层（`InternalEngine`、`EngineConfig`）负责语义：版本冲突判断、序列号分配、translog 追加顺序、软删除策略。Lucene 的写入层（`IndexWriter`）负责物理：把 `IndexableField` 写进倒排表、行存、DocValues，管理段与合并。两层之间靠一个工厂和一个门面连接——`IndexWriterFactory` 定义「怎么造 writer」，`DocumentIndexWriter` 定义「怎么对 writer 做增删改」。

这个分界不是凭空画的。`InternalEngine` 里有一行注释点明「we always open reader on parent IndexWriter」——连 reader 都是从 writer 派生的，但引擎只通过门面写，不直接持有裸 `IndexWriter`。这样上下文感知索引（context-aware）才能把「一个 writer」换成「一个父 writer + 多个子 writer」而不改动引擎主逻辑。

### 工厂：把配置翻译成 IndexWriterConfig

`NativeLuceneIndexWriterFactory` 实现 `IndexWriterFactory`，有两个 `createWriter` 重载：简单的那个只包一层——断言开启时返回 `AssertingIndexWriter`，否则直接 `new IndexWriter(directory, config)`。复杂那个接收 `mergeScheduler`、`commitOnClose`、`openMode`、`deletionPolicy`、`softDeletesPolicy`、`engineConfig`、`logger`、`associatedCriteria`，先用内部的 `IndexWriterConfigBuilder` 造配置，再交给简单重载。

`IndexWriterConfigBuilder.buildIndexWriterConfig()` 是配置翻译的集中地。它 `new IndexWriterConfig(engineConfig.getAnalyzer())` 起步，然后逐项设置：`setCommitOnClose`、`setOpenMode`、`setIndexCreatedVersionMajor`（CREATE 模式下）、`setIndexDeletionPolicy`、`setInfoStream`。合并策略那一段最复杂——拿 `engineConfig.getMergePolicy()`，外面套 `RecoverySourcePruneMergePolicy`、`SoftDeletesRetentionMergePolicy`、`PrunePostingsMergePolicy`，再可能套 `ShuffleForcedMergePolicy`，最后包进 `OpenSearchMergePolicy`。这些包装器保证软删除文档与 recovery source 字段按策略保留，是 OpenSearch（而非 Lucene 默认）的语义。

### 从 EngineConfig 抽取的旋钮

配置翻译的输入来自 `EngineConfig`：`getAnalyzer()` 给分析器，`getSimilarity()` 给评分模型，`getCodec()` 给编码格式，`getIndexingBufferSize().getMbFrac()` 给 `setRAMBufferSizeMB`，`getIndexSort()` 给 `setIndexSort`，`useCompoundFile()` 给 `setUseCompoundFile`。codec 有个特殊分支：上下文感知开启时用 `CriteriaBasedCodec` 包住基础 codec 并附上 `associatedCriteria`，因为这个 criteria 是逐文档算出来的、只能在 writer 初始化时传入。这正是注释里解释「为什么 codec 不放在 CodecService 里配」的原因。

### 门面：DocumentIndexWriter

`DocumentIndexWriter` 是一个接口，定义 `addDocuments`、`addDocument`、`softUpdateDocuments`、`softUpdateDocument` 四种写入，外加 `commit`、`rollback`、`getTragicException`、`setLiveCommitData`。它同时继承 `ReferenceManager.RefreshListener`，意味着 writer 要参与 refresh 周期。默认实现 `LuceneIndexWriter` 只是一层薄包装，把这四种调用直接转发给裸 `IndexWriter`。

上下文感知开启时换成 `CompositeIndexWriter`：它持有一个 `accumulatingIndexWriter`（父 writer）和一组按 criteria 分组的子 writer，写入时用 `getGroupingCriteriaForDoc(doc)` 把文档路由到对应子 writer，refresh 时再把子 writer 同步回父 writer。这一层用 `ReentrantReadWriteLock` 保护「写入期间不能关 writer」——每条写拿读锁，refresh 轮转 map 时拿写锁。

### 失败分类是硬边界

`indexIntoLucene` 的 catch 块把异常分成两类。如果异常不是 `AlreadyClosedException`、writer 的 `getTragicException()` 为空、且 `treatDocumentFailureAsTragicError(index)` 为 false，就当普通文档失败，返回 `IndexResult(ex, MATCH_ANY, ...)`，让单条请求失败而不拖垮分片。否则异常往上抛，最终经 `maybeFailEngine` → `failOnTragicEvent` 触发 `failEngine`。

`treatDocumentFailureAsTragicError` 的判断依据是来源：`REPLICA`、`PEER_RECOVERY`、`LOCAL_RESET` 三种来源下的文档失败一律当致命错误——因为这些来源没有独立请求可以报错，只能让分片下线来保证副本一致。这是「主分片失败单条、副本失败整片」的对称性设计。

## 数据结构长什么样

### 一次写入涉及的字段

| 层 | 载体 | 关键内容 |
|---|---|---|
| 引擎 | `Engine.Index` | uid、parsedDoc、seqNo、primaryTerm、version、origin |
| 策略 | `IndexingStrategy` | executeOpOnEngine、addStaleOpToEngine、useUpdateDocument |
| 门面 | `DocumentIndexWriter` | 四种写入方法 + refresh 监听 |
| Lucene | `IndexWriter` | 持段、buffer、合并线程、live commit data |
| 配置 | `IndexWriterConfig` | analyzer、codec、mergePolicy、similarity、buffer 大小 |

`InternalEngine.indexIntoLucene` 在调用门面前先改文档：`index.parsedDoc().updateSeqID(index.seqNo(), index.primaryTerm())` 把序列号和主术语写进文档的 `_seq_no` / `_primary_term` 字段，`version().setLongValue(plan.version)` 写入版本号。这一步保证落到 Lucene 段的每篇文档自带引擎侧的并发控制元数据。

### 三种写入动作

`indexIntoLucene` 按策略分三路：`addStaleOpToEngine` 为真走 `addStaleDocs`——给每个 doc 加上 `softDeletesField` 再写入，用于回放那些「已经被更新的旧操作」；`useUpdateDocument` 为真走 `updateDocs`，最终调 `softUpdateDocuments` / `softUpdateDocument`；否则走 `addDocs`，文档不存在、可优化为 create。`addDocs` 里按 docs 数量决定调 `addDocuments` 还是 `addDocument`。

### 提交数据

`IndexWriter` 维护一组 live commit data，引擎通过 `setLiveCommitData` 把 translog UUID、history UUID、max unsafe auto-id timestamp、force merge UUID 等写进去。`commitIndexWriter` 先设置这些数据再 `writer.commit()`，把「引擎元数据」与「Lucene 提交点」绑在同一个 commit 上。构造期 `bootstrapAppendOnlyInfoFromWriter` 从已有 writer 的 commit data 反读出 `maxUnsafeAutoIdTimestamp`，让引擎重启后接着维护 auto-id 的单调性。

### 工厂造出的两类 writer

默认路径造的是 `IndexWriter` 或断言开启时的 `AssertingIndexWriter`——后者覆写 `updateDocuments`、`tryDeleteDocument` 等方法直接抛错，用来在测试里抓住「不该用的硬更新路径」。上下文感知路径造的是 `CompositeIndexWriter`，内部每个 criteria 一个子 writer。两条路径对引擎是透明的，因为引擎只认 `DocumentIndexWriter` 接口。

### 门面接口的方法分组

`DocumentIndexWriter` 的方法能分成三组。写入组是 `addDocuments`、`addDocument`、`softUpdateDocuments`、`softUpdateDocument`——前两个对应纯粹的新增，后两个对应带 `_id` 条件的软更新，软更新把旧版本标成软删除而不是物理删除。生命周期组是 `commit`、`rollback`、`setLiveCommitData`、`hasUncommittedChanges`——它们把 Lucene 的提交点纳入引擎的 translog 一致性协议。观测组是 `getTragicException`、`getFlushingBytes`、`isWriteLockedByCurrentThread`、`getPendingNumDocs`——它们让引擎在失败分类、写压力统计与并发断言里能读到 writer 的内部状态，而不必直接访问 Lucene 对象。三组方法合起来构成一个完整的抽象边界：引擎凡是想「改变 writer」或「观察 writer」，都走这组接口。

### writer 持有的状态

裸 `IndexWriter` 内部持有 DWPT（每线程写缓冲）、段Infos、合并调度器与 live commit data。`IndexWriterConfigBuilder` 在初始化时把 analyzer、codec、similarity、`RAMBufferSizeMB`、index sort、leaf sorter 一次性写入配置，之后不再改——配置不可变是 Lucene 的并发前提。`setRAMBufferSizeMB(engineConfig.getIndexingBufferSize().getMbFrac())` 决定内存缓冲到多大触发 flush，这是 OpenSearch 的 `indexing_buffer` 设置与 Lucene 内存管理之间唯一的桥。缓冲越大，单次 flush 产生的段越大、flush 次数越少；缓冲越小，段更碎、合并压力更大。`setIndexSort` 与 `setLeafSorter` 则把索引排序与段搜索顺序交给 Lucene，让排序条件在写段时就固定下来，而不是查询时再排——这也是为什么 `index.sort` 只能在建索引时指定、不能事后修改。

<figure class="wiki-viz" data-viz="os-iw-write-sequence" data-kind="sequence-diagram" data-title="一条文档写入从分片穿过引擎门面到 Lucene 的时序"></figure>

## 怎么实现的

### 第一步：构造引擎时创建 writer

`InternalEngine` 构造函数里 `nativeIndexWriterFactory = new NativeLuceneIndexWriterFactory()`，然后 `getDocumentIndexWriter()`。非上下文感知时返回 `new LuceneIndexWriter(createWriter())`；上下文感知时返回 `CompositeIndexWriter(engineConfig, createWriter(), softDeletesPolicy, softDeletesField, nativeIndexWriterFactory)`。

### 第二步：InternalEngine.createWriter 定下 writer 身份

私有 `createWriter()` 用 builder 链设置 `mergeScheduler`、`commitOnClose(false)`、`openMode(APPEND)`、`deletionPolicy(combinedDeletionPolicy)`、`softDeletesPolicy`、`engineConfig`、`logger`，然后 `createWriter(store.directory(), iwc)`。注意 `commitOnClose(false)`——关 writer 时不自动提交，避免关分片时产生半提交；`APPEND` 模式表示恢复已有索引。`LockObtainFailedException` 被单独 catch 并打警告日志。

### 第三步：builder 组装配置

`buildIndexWriterConfig()` 逐项翻译（见机制一节）。合并策略的层层包装顺序有意义：先套 recovery source 剪枝，再套软删除保留，再套 _id postings 剪枝，再可选地 shuffle forced merge，最后包进 `OpenSearchMergePolicy`（后者提供跨分片的合并调度钩子）。`setSoftDeletesField(Lucene.SOFT_DELETES_FIELD)` 总是配置，即使引擎关闭软删除——这样引擎才能打开带软删除的旧索引。

### 第四步：写入前算策略

`index()` 里先 `indexingStrategyForOperation(index)` 得到 `IndexingStrategy`，再决定要不要在主分片分配序列号（`generateSeqNoForOperationOnPrimary`）或标记已见（`markSeqNoAsSeen`）。只有 `executeOpOnEngine` 或 `addStaleOpToEngine` 为真才进 `indexIntoLucene`；否则直接返回一个带 `currentNotFoundOrDeleted` 的 `IndexResult`，不碰 Lucene。

### 第五步：把语义写进文档并落盘

`indexIntoLucene` 更新 `_seq_no`、`_primary_term`、`_version`，然后按策略走三路。`addDocs` / `updateDocs` / `addStaleDocs` 最终调 `DocumentIndexWriter` 的四个方法之一。成功时返回带 version、primaryTerm、seqNo 的 `IndexResult`，随后 `index()` 把操作追加到 translog——注意顺序是先写 Lucene 再记 translog 位置回来的，因为 translog 条目需要 `IndexResult` 里的信息。

### 第六步：失败分支

`indexIntoLucene` 的 catch 决定这条失败是「文档级」还是「引擎级」。文档级返回 `IndexResult` 失败结果；致命的向上抛，被外层 `index()` 的 catch 经 `maybeFailEngine` 分类。`failOnTragicEvent` 检查 writer 的 `getTragicException()` 和 translog 的 tragic 异常，谁非空就用谁触发 `failEngine`；两者都空却收到 `AlreadyClosedException` 则抛 `AssertionError`——代码注释直说「this smells like a bug」。

### 第七步：refresh 与提交

writer 参与 refresh：`LuceneIndexWriter` 直接把 refresh 事件透传，`CompositeIndexWriter` 则在 `beforeRefresh` / `afterRefresh` 里轮转 writer map、同步子 writer 到父 writer。`commitIndexWriter` 负责把 translog UUID 等写进 commit data 后提交。开启 NRT 复制时还有 child writer 的额外同步路径。

### 第八步：关闭与回滚

关引擎时，文档数追踪、reader manager、translog 依次关闭，最后 `documentIndexWriter.rollback()`——回滚到上次提交，丢弃未提交的内存段，靠 translog 在下次恢复时重放。这一顺序保证「先断读、再断写、最后回滚」。

<figure class="wiki-viz" data-viz="os-iw-failure-rollback" data-kind="flow-chart" data-title="写入异常的文档级失败与引擎级失败分叉"></figure>

## 一次操作里数据怎么变

跟踪一条 `_id=1` 的新文档写入，看五个量：策略、writer 方法、Lucene 状态、translog、失败归属。

| 步 | 动作 | writer 方法 | Lucene 变化 | 失败归属 |
|---|---|---|---|---|
| 0 | 算策略 | — | 无 | — |
| 1 | 填元数据 | addDocument | 无（内存字段） | — |
| 2 | 写 Lucene | addDocuments | buffer 增加一文档 | 文档级或致命 |
| 3 | 记 translog | — | 无 | 致命 |
| 4 | refresh/commit | — | 段可见 / 提交 | 致命 |

### 第 0 步：策略判定

`indexingStrategyForOperation` 看版本、seqNo、来源，得出 `executeOpOnEngine=true`、`useUpdateDocument=false`、`addStaleOpToEngine=false`。这条走 create 优化路径。

### 第 1 步：填引擎元数据

`updateSeqID` 把 seqNo 和 primaryTerm 塞进文档，`version().setLongValue` 写版本。此时还没碰 writer，文档还是 `ParseContext.Document`。

### 第 2 步：写进 Lucene

`addDocs` 发现只有一个 doc，调 `documentIndexWriter.addDocument(doc, uid)`。`LuceneIndexWriter` 转发给 `indexWriter.addDocument(doc)`。文档进入 DWPT 的 in-memory buffer——还没落段、还不可搜。若这一步抛异常，`indexIntoLucene` 的 catch 判断归类。

### 第 3 步：追加 translog

成功后 `translogManager.add(new Translog.Index(index, indexResult))` 追加一条，返回 location 填回 `IndexResult`。local checkpoint tracker 标记 seqNo 已处理、已持久化。若 translog 追加失败且来源是主分片，走 `failEngine`。

### 第 4 步：refresh 与 commit

refresh 换 reader 让文档可搜，commit 把 buffer 里的段刷盘并写入 commit data。这两个动作的失败都归引擎级——因为涉及整个索引的一致性。

### 更新与陈旧回放的两条支路

若策略判定为更新，`updateDocs` 调 `softUpdateDocuments`，把旧 `_id` 对应的文档标成软删除、再写新版本；若这条操作来自副本或恢复、且 seqNo 比当前版本旧，`addStaleDocs` 给每个 doc 加上 `softDeletesField` 后写进去——旧操作也留下痕迹，靠软删除保证 seqNo 单调与副本一致。两条支路最终都走同一个 `DocumentIndexWriter`，区别只在传给它的字段是否带软删除标记。

### 关闭场景

若在第 2 步之后、第 4 步之前关引擎，未提交的段被 `rollback()` 丢弃，translog 里的操作在重启后重放。这就是「先写 Lucene、再记 translog 位置」与「关时回滚、靠 translog 恢复」配合的完整性保证。

### 五个量的一贯性

回看五步：策略决定调哪个 writer 方法，writer 方法决定 Lucene buffer 怎么变，translog 位置在成功之后才回填，失败归属由来源与 tragic 状态共同决定。把这条链记住，就能解释「为什么 refresh 之前搜不到」「为什么主分片坏一条不影响别的」「为什么副本坏一条要整片下线」这三个最常见的疑问——它们都是同一条写入链在不同环节的表现。

## 关键取舍

### 门面抽象 vs. 直接用 IndexWriter

多一层 `DocumentIndexWriter` 让上下文感知索引能把单 writer 换成父子 writer 组合，代价是多一次虚调用与一份接口维护。对一个要支持十几种高级特性的引擎，这点开销换来的是主线代码不被条件分支污染。

### 配置集中在 builder vs. 散落各处

`buildIndexWriterConfig()` 把几十个旋钮收在一处，翻错一个就有文档级后果；好处是审计配置时一眼看全。codec 的 criteria 分支特意留在这里而非 CodecService，因为那是唯一能拿到 `associatedCriteria` 的时机。

### 文档级失败 vs. 引擎级失败

把来源当作判据（副本失败整片、主分片失败单条）换来了分布式一致性，代价是同一条坏文档在主副本上有不同后果。这是「副本无法单独报错」的必然结果，不是疏漏。

### 断言 writer vs. 生产 writer

`AssertingIndexWriter` 在测试里把不该走的路径变成显式错误，生产里零成本。这体现 OpenSearch 的测试哲学：用类型系统（不同实现类）而非运行时 if 来守住不变量。

## 边界与常见误解

**误解一：以为 OpenSearch 自己写倒排表。** 它只做策略与配置翻译，真正的分词与写段在 Lucene `IndexWriter`。

**误解二：以为 `index()` 先写 translog。** 实际先写 Lucene 拿到 `IndexResult`，再追加 translog 并回填 location。

**误解三：以为所有写入失败都让分片下线。** 主分片上的文档格式失败只返回失败结果；只有 tragic 异常或副本来源失败才 `failEngine`。

**误解四：以为 `commitOnClose(false)` 是 bug。** 它刻意避免关分片时产生半提交，靠 rollback + translog 重放保证一致。

**误解五：以为 `CompositeIndexWriter` 只是性能包装。** 它承担跨子 writer 的版本同步与 refresh 轮转，是上下文感知索引正确性的核心。

**误解六：以为 codec 在 CodecService 里定死。** 上下文感知开启时 codec 带 `associatedCriteria`，必须在 writer 初始化时构造。

**误解七：以为软删除关闭就不配 softDeletesField。** 代码总是配置它，否则打不开带软删除的旧索引。

**误解八：以为 `AssertingIndexWriter` 是生产路径。** 只在 `Assertions.ENABLED` 时返回，生产走裸 `IndexWriter`。

**误解九：以为门面只是转发、没有语义。** `CompositeIndexWriter` 承担跨子 writer 的版本同步与 `ReentrantReadWriteLock` 并发控制，是上下文感知索引正确性的核心。

**误解十：以为 refresh 让数据持久化。** refresh 只换 reader 让文档可搜；真正的持久化靠 commit 把段刷盘并写 commit data。

**误解十一：以为写入配置可以在运行中改。** `IndexWriterConfig` 在初始化时固定，改 analyzer、codec 或 buffer 大小都要重建 writer。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/engine/NativeLuceneIndexWriterFactory.java` | `IndexWriterConfigBuilder` | 把 EngineConfig 翻译成 IndexWriterConfig |
| `index/engine/InternalEngine.java` | `indexIntoLucene` | 三路写入与失败分类 |
| `index/engine/EngineConfig.java` | `getAnalyzer` / `getCodec` | 配置翻译的输入 |
| `index/engine/DocumentIndexWriter.java` | `DocumentIndexWriter` | 写入门面接口 |
| `index/engine/LuceneIndexWriter.java` | `softUpdateDocument` | 默认门面实现 |
| `index/engine/CompositeIndexWriter.java` | `accumulatingIndexWriter` | 上下文感知的多 writer 门面 |
| `index/engine/IndexWriterFactory.java` | `IndexWriterFactory` | writer 创建契约 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`InternalEngine`、`NativeLuceneIndexWriterFactory` 的源码出处。
- [Lucene IndexWriter 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/index/IndexWriter.html)：writer 的配置项与提交语义。
- [OpenSearch Engine 源码目录](https://github.com/opensearch-project/OpenSearch/tree/main/server/src/main/java/org/opensearch/index/engine)：写入路径各类的组织方式。

## 与主核 / AI 的关系

主核把写入看成「一条 WAL + 一套页」，OpenSearch 把它看成「一层策略 + 一个 Lucene 内核」。五条工程启示：

1. **门面是演进的支点。** 想从单 writer 换成多 writer，先有门面才不用改主线。
2. **配置翻译要集中。** 几十个旋钮收在一个 builder 里，才审得出「哪个翻错了」。
3. **失败分类靠来源而非靠内容。** 同一条坏文档，主分片与副本必须走不同路径——这是分布式的硬约束。
4. **不变量用类型守住。** 测试期换一个实现类来暴露非法路径，比运行时 if 更可靠。
5. **顺序即契约。** 先 Lucene 后 translog、关时 rollback 靠重放，这条顺序不能凭直觉调换。
