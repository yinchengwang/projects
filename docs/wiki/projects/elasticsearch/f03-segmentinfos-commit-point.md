---
project: elasticsearch
feature: segmentinfos-commit-point
title: SegmentInfos 与提交点：重启后谁可见
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, readSegmentsInfo, getMetadata, MetadataSnapshot, loadFromIndexCommit, checksumFromLuceneFile, cleanupAndVerify, recoveryDiff, getSegmentsFile]
  - path: server/src/main/java/org/elasticsearch/index/store/StoreFileMetadata.java
    symbols: [StoreFileMetadata, toWriterUuid, checksum, writtenBy]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, lastCommittedSegmentInfos, preCommitSegmentGeneration, flushHoldingLock, commitIndexWriter, refreshLastCommittedSegmentInfos, hasUncommittedChanges, getTranslogLastWriteLocation]
  - path: server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, findSafeCommitPoint, indexOfKeptCommits, getSafeCommitInfo]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, ES_VERSION, HISTORY_UUID_KEY, MIN_RETAINED_SEQNO]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, TRANSLOG_UUID_KEY, rollGeneration, readGlobalCheckpoint]
---

# SegmentInfos 与提交点：重启后谁可见

## 先讲个场景

你运维一个 Elasticsearch 集群，某天一个数据节点宕机重启。重启后你最关心的问题是：它恢复到哪个时刻？搜出来的数据是宕机前的哪一秒？有没有可能「一半文档是新值、一半是旧值」？

答案藏在一个很小的文件里——`segments_N`，也就是 Lucene 的提交点。它列出当前有效的所有段，加上一段 `userData`（包含集群写进去的 `es_version`、`history_uuid`、`translog_uuid`、序号信息等）。节点重启时，`Store.readLastCommittedSegmentsInfo()` 读的就是这份文件；紧接着 `MetadataSnapshot.loadFromIndexCommit` 按它列出的段，逐个收集文件名与校验和。凡是没被提交点引用的文件，不管磁盘上还在不在，都对这次重启「不可见」。

但事情没这么简单。一次 flush 会生成新的 `segments_N+1`，旧的 `segments_N` 不会立刻删掉；合并会产生新的段；translog 还在滚动分代。`CombinedDeletionPolicy.findSafeCommitPoint` 要在多个提交点里挑一个「安全」的——它的最大序号不能超过持久化的 global checkpoint，否则重放 translog 时会出现空洞。这一页就讲清楚：提交点里到底有什么、一次提交怎么生成新提交点、提交前后可见段集合怎么变、以及为什么「安全提交点」不能简单取最新的那个。

## 一句话职责

`SegmentInfos` 是 Lucene 提交点的内存表示：它持有一组 `SegmentCommitInfo`、一个代次号和一段 `userData`。Elasticsearch 用 `Store` 读取它、用 `MetadataSnapshot` 把它展开成「文件 → 校验和」的可见集合、用 `InternalEngine` 在 flush 时刷新它，并用 `CombinedDeletionPolicy` 在多个提交点中挑出可用于恢复的安全点。**提交点定义了「重启后哪些数据算数」，translog 只是把提交点之后的操作补上。**

<figure class="wiki-viz" data-viz="elasticsearch-segmentinfos-struct" data-kind="struct-layout" data-title="SegmentInfos 与 MetadataSnapshot 的字段布局"></figure>

## 机制是什么

### 用户能用它做什么

提交点本身没有用户 API，但它决定了三个用户可观察的行为：节点重启后能搜到哪些文档；副本恢复时哪些段可以直接复用；`_cat/segments` 里看到的段集合属于哪个提交点。换句话说，所有「数据是否还在」的问题，最终都会落到「提交点引用了哪些段、translog 从哪里开始重放」。

### `SegmentInfos` 是段清单加一段字典

从源码看，`Store.readSegmentsInfo` 在非 null commit 时调 `Lucene.readSegmentInfos(commit)`，否则调 `Lucene.readSegmentInfos(directory)`。返回值 `SegmentInfos` 可以迭代，每个元素是 `SegmentCommitInfo`。`MetadataSnapshot.loadFromIndexCommit` 从中取三样东西：`Lucene.getNumDocs(...)` 汇总文档数、`segmentCommitInfos.getUserData()` 复制成 `Map<String, String>`、`segmentCommitInfos.getSegmentsFileName()` 得到提交点文件名。它还会取所有段里最大的 Lucene 版本作为当前索引版本。

### `userData` 是 Elasticsearch 贴在 Lucene 提交点上的信封

Lucene 的提交点允许带一组自定义键值，Elasticsearch 把关键元数据塞进去：`Engine.ES_VERSION`（索引写入时版本）、`Engine.HISTORY_UUID_KEY`（标识这段历史，防止跨历史混用）、`Translog.TRANSLOG_UUID_KEY`（绑定 translog）、`SequenceNumbers.MAX_SEQ_NO` 与 `LOCAL_CHECKPOINT_KEY`（序号边界）、`Engine.MIN_RETAINED_SEQNO`（保留下界）。`Store.updateCommitData` 用 `writer.setLiveCommitData(userData.entrySet())` 写入，`InternalEngine` 启动时再从 `lastCommittedSegmentInfos.userData` 读回。这些键值不是装饰——安全提交点的选择完全依赖它们。

### `MetadataSnapshot` 把段清单展开成文件集合

`MetadataSnapshot` 是一个 record，三个字段：`fileMetadataMap`（文件名到 `StoreFileMetadata`）、`commitUserData`（提交字典）、`numDocs`。`loadFromIndexCommit` 遍历每个 `SegmentCommitInfo` 的 `info.files()`，为每段文件调 `checksumFromLuceneFile`，把文件名、长度、校验和、写者 UUID 登记进去；最后再把提交点文件 `segments_N` 自己也登记进去。它的注释明确写：只收录属于最后一次 Lucene 提交的文件，忽略可选的 `segments.gen`（因为它可能并发变化）。

### 提交点与 translog 是成对出现的

`flushHoldingLock` 的顺序很讲究：先 `translog.rollGeneration()`，再 `commitIndexWriter(indexWriter, translog)`。注释解释了为什么：新提交点必须指向新的 translog 代次，这样提交点之前的 translog 才能安全裁剪；反过来如果先提交再滚代次，崩溃时会有一个指向旧代 translog 的提交点，恢复边界就乱了。`preCommitSegmentGeneration` 在提交前被设为 `lastCommittedSegmentInfos.getGeneration() + 1`，用于在并发的 archive 操作里正确标记文档 ID 属于哪一代。

### 安全提交点不是最新的那个

`CombinedDeletionPolicy.findSafeCommitPoint` 接收一组提交点与 global checkpoint，返回 `indexOfKeptCommits` 算出的那个。`indexOfKeptCommits` 倒序扫描：先取最新提交点的 `translog_uuid` 作为期望值，忽略 uuid 不同的旧提交；再找第一个 `max_seq_no <= globalCheckpoint` 的提交点。如果都找不到（比如 6.2 之前创建的索引或远端恢复），就退化成最老的提交点。这条逻辑保证恢复时「提交点里的数据 + translog 中 ≥ max_seq_no 的操作」恰好拼成完整历史，不会漏也不会重。

### 它不解决什么

提交点不负责段内部格式；不负责 refresh 的可见性（那是 reader 的事）；也不决定分片分配到哪个节点。它只回答一个问题：给定磁盘上的一堆文件，哪一份段清单是权威的。

<figure class="wiki-viz" data-viz="elasticsearch-segmentinfos-machine" data-kind="step-machine" data-title="从读基线到清理旧提交的九个关键步骤"></figure>

## 数据结构长什么样

### `SegmentInfos` 的三个核心成分

从 `Store` 和 `InternalEngine` 的使用方式看，`SegmentInfos` 暴露的是：`getGeneration()` 返回提交代次（flush 后 +1）、`getUserData()` 返回提交字典、`getSegmentsFileName()` 返回 `segments_N` 文件名；它又能被 `for (SegmentCommitInfo info : segmentCommitInfos)` 迭代。三个成分分别对应「这是第几版提交」「这版附了什么元数据」「这版引用了哪些段」。

| 成分 | 来源 | 谁读它 | 作用 |
|---|---|---|---|
| 代次 `generation` | `getGeneration()` | `InternalEngine.flushHoldingLock` | flush 后作为新 generation 回调 |
| 段列表 `SegmentCommitInfo` | 迭代 `SegmentInfos` | `MetadataSnapshot.loadFromIndexCommit` | 展开成文件与校验和 |
| 提交字典 `userData` | `getUserData()` | `InternalEngine`、`CombinedDeletionPolicy` | 版本、uuid、序号边界 |
| 提交点文件 `segments_N` | `getSegmentsFileName()` | `MetadataSnapshot` | 提交点自身也要校验 |

这四个成分合起来构成一份「自描述的基线」。代次给出全序关系，两个节点比较代次就知道谁更新；段清单给出可见集合；字典把这份集合与 translog、索引版本、历史 uuid 绑定；提交点文件本身连同它引用的段文件一起进校验集合。缺任何一个，恢复时都会出现歧义：只有代次没有清单就不知道哪些段有效，只有清单没有字典就不知道 translog 从哪里接。

### `StoreFileMetadata` 是单个文件的身份卡

它记录文件名、长度、校验和、写者 UUID。`Store` 在生成 `MetadataSnapshot` 时，用 `StoreFileMetadata.toWriterUuid(info.getId())` 把段的 writer id 转成 UUID，再和 `segmentCommitInfoId` 一起传给 `checksumFromLuceneFile`。恢复时靠「文件名 + 校验和 + UUID」三元组判断两个节点上的段是否一致。`recoveryDiff` 把文件按段分组比较：段相同就只比提交点文件，段不同则提交点文件也判为不同。

`checksumFromLuceneFile` 还会区分段信息文件（`SEGMENT_INFO_EXTENSION`）与一般段文件，给前者用 `segmentInfoId`、后者用 `segmentCommitInfoId` 作为写者标识。这个区分对应 Lucene 里 `SegmentInfo`（段固有信息）与 `SegmentCommitInfo`（每次提交可能变化的删除数、字段Infos 生成号）的两层结构：同一个段跨多次提交时，`.si` 文件身份不变，但删除位图等文件会换新的 commit id。

### `MetadataSnapshot` 是不可变的目录视图

`loadFromIndexCommit` 的最后一行把 map 包成 `unmodifiableMap` 再构造 record。注释写这个类代表「从最后一次 Lucene 提交构建出的目录快照」，只考虑提交内的文件。`Store.getMetadata(commit)` 在 `commit == null` 时读最新提交点，否则读指定提交点，并可选择是否锁目录——`IndexShard.acquireLastIndexCommit` 提供的 `IndexCommit` 需要调用方显式释放。快照一旦构造就不再变，所以副本恢复、快照备份、文件校验可以并发读它而不必担心目录在脚下变化。

### `preCommitSegmentGeneration` 是并发标记

`InternalEngine` 注释写它记录「正在进行的提交的段代次，或最后一次已完成提交的代次」。flush 前设为 `lastCommittedSegmentInfos.getGeneration() + 1`，因为提交后紧接着可能有新文档写入并被 refresh 移到 archive；如果不预先登记，archive 会误以为这些改动没进提交点而提前清理。它与 `lastUnsafeSegmentGenerationForGets` 一起，把「哪些段代次可被读取」变成一个单调推进的下界，而不是每次都去问 `IndexWriter`。

<figure class="wiki-viz" data-viz="elasticsearch-segmentinfos-diff" data-kind="state-diff" data-title="flush 前后 SegmentInfos 与可见段集合的差别"></figure>

## 怎么实现的

### 第一步：启动时读取上一次提交点

`InternalEngine` 构造时调 `store.readLastCommittedSegmentsInfo()`，把结果存进 `lastCommittedSegmentInfos`。这个调用最终落到 `Store.readSegmentsInfo(null, directory())`，后者在 `commit == null` 时走 `Lucene.readSegmentInfos(directory)`——启动时读的是目录里最新的 `segments_N`。`Store.readSegmentsInfo` 还会把 `EOFException` 包装成 `CorruptIndexException("Read past EOF while reading segment infos")`，让「提交点读不出来」在启动阶段就显式失败。

读到 `SegmentInfos` 后，构造函数从 `userData` 恢复 `historyUUID` 与 `forceMergeUUID`，用 `SequenceNumbers.loadSeqNoInfoFromLuceneCommit(lastCommittedSegmentInfos.userData.entrySet())` 读回序号信息；若字典含 `Engine.MIN_RETAINED_SEQNO` 就解析它，否则用 `max_seq_no + 1` 兜底。同时用 `getGeneration()` 初始化 `lastUnsafeSegmentGenerationForGets` 与 `preCommitSegmentGeneration`。后面所有读路径的「安全段代次」都从这里派生。

### 第二步：flush 判断要不要提交

`flushHoldingLock` 先拿引擎读锁再拿 flush 锁。注释专门解释了顺序：若只拿 flush 锁，并发 engine reset 可能持写锁等 flush 锁，而当前线程又等写锁释放，形成死锁。拿到锁后用 `hasUncommittedChanges()`（即 `indexWriter.hasUncommittedChanges()`）判断。满足以下任一条件就提交：有未提交改动、调用方 `force`、`shouldPeriodicallyFlush()` 为真、或 `getProcessedLocalCheckpoint()` 大于提交字典里 `LOCAL_CHECKPOINT_KEY` 的值——最后一条的原因是陈旧检查点会拖慢恢复。

若拿不到 flush 锁且 `waitIfOngoing == false`，直接回调 `FLUSH_REQUEST_SKIPPED_DUE_TO_COLLISION` 返回，不阻塞写入；只有 `force == true` 才强制要求 `waitIfOngoing == true`，否则抛 `IllegalArgumentException`。这让「周期 flush」与「用户强制 flush」在同一把锁上有不同语义。

### 第三步：先滚 translog，再提交 IndexWriter

条件满足后，flusher 先 `getTranslogLastWriteLocation()` 记下位置，再 `translog.rollGeneration()` 滚动分代（内部先 `syncBeforeRollGeneration()`），接着 `preCommitSegmentGeneration.set(lastCommittedSegmentInfos.getGeneration() + 1)`，最后 `commitIndexWriter(indexWriter, translog)`。`preCommitSegmentGeneration` 的注释写明：提交后紧接着的新写入可能被 refresh 移到 archive，不预先登记代次，archive 会误判这些改动没进提交点而提前清理。

顺序不能颠倒：提交点通过 `translog_uuid` 绑定新代次，只有先滚代次，旧 translog 才能安全退出保留集合。`Store.updateCommitData` 用 `writer.setLiveCommitData(userData.entrySet())` 把字典贴到 IndexWriter，`Engine.ES_VERSION` 每次写成当前 `IndexVersion`。于是提交时写进 `segments_N` 的字典，正是那些身份键与序号边界。

### 第四步：提交后刷新版本表与 translog

`commitIndexWriter` 之后，flush 路径调 `refresh("version_table_flush", SearcherScope.INTERNAL, true)` 清理旧版本值，再 `translog.trimUnreferencedReaders()` 释放不再被快照引用的 reader。然后比较 `writeLocationAfterFlush` 与提交前的位置：只有位置变了且 `hasUncommittedChanges() == false` 才更新回调位置，并断言新位置严格大于旧位置。这保证监听器拿到的 translog 位置既不停留在旧点，也不把未提交操作算进来。

提交起始时间戳只在全部成功后才写回 `lastFlushTimestamp`，注释明确说这是为了防止异常路径让引擎误以为刚 flush 过。若提交抛 `AlreadyClosedException` 走 `failOnTragicEvent`，其他异常包装成 `FlushFailedEngineException`；`finally` 释放两把锁后，最外层 `afterFlush(generation)` 与 `waitForCommitDurability` 才在锁外执行。

### 第五步：重新读取 SegmentInfos

`refreshLastCommittedSegmentInfos()` 用 `store.incRef()` 包住读取，注释解释这是为了应对 tragic event 并发关闭引擎时 store 被 decref 到关闭的竞态，`finally` 里 `store.decRef()`。它重新调 `store.readLastCommittedSegmentsInfo()` 赋给 `lastCommittedSegmentInfos`；读失败时若引擎未关闭则打 warning，只有损坏异常才抛 `FlushFailedEngineException`。完成后 `generation = getGeneration()`，回调 `flushListener.afterFlush(generation, commitLocation)` 与 `afterFlushWithLock(generation)`。

有一处值得玩味：条件不满足而没有提交时，`generation` 也取自同一字段的旧 `getGeneration()`。flusher 的返回值永远等于「磁盘上当前最新提交点的代次」，而不是「这次是否产生了新提交点」——调用方要自己判断代次是否变化。

### 第六步：把提交点展开成可见文件快照

`Store.getMetadata(commit)` 在 `commit == null` 时经 `MetadataSnapshot.loadFromIndexCommit(null, directory, logger)` 读最新提交点，否则读指定 commit；`lockDirectory` 决定是否持有 IndexWriter 锁。`loadFromIndexCommit` 先读 `SegmentInfos`，汇总 `numDocs` 与 `commitUserData`，再遍历每个 `SegmentCommitInfo` 的 `info.files()`，对每个文件调 `checksumFromLuceneFile`，传入从 `info.getId()` 与 `info.info.getId()` 转出的 writer UUID 与版本。段文件处理完后，把 `segmentCommitInfos.getSegmentsFileName()` 也登记进同一个 map，且元数据标记为 true。

若遍历抛出非损坏类异常，`loadFromIndexCommit` 兜底调 `Lucene.checkSegmentInfoIntegrity(directory)` 做段信息完整性检查再抛原异常。最后把 map 包成 `unmodifiableMap` 构造 record，并断言快照非空时段文件数恰好为 1。这份快照就是「重启后可见文件集合」的权威定义。

### 第七步：删除策略挑安全点

`CombinedDeletionPolicy` 继承 `ElasticsearchIndexDeletionPolicy`，`onCommit` 时通知 `commitsListener.onNewAcquiredCommit(newCommit, additionalFiles)`。`findSafeCommitPoint(commits, globalCheckpoint)` 先校验列表非空，再调 `indexOfKeptCommits`：`expectedTranslogUUID` 取列表最后一项（最新提交）的 `translog_uuid`，然后倒序扫描——遇到 uuid 不匹配的提交就返回 `i + 1`（更老的都不属同一历史，全部排除）；读到 `max_seq_no <= globalCheckpoint` 就返回当前下标。一路扫不到就返回 0（最老提交点）作为退化路径，服务于 6.2 之前创建的索引或远端恢复场景。

关键取舍是「宁可用旧提交点，也不越界」：越过 global checkpoint 的提交含尚未被全副本确认的操作，拿它做基线会和 translog 重放重叠；退化到最老提交点只是多重放一些 translog，仍然正确。

### 第八步：清理时保护提交点文件

`Store.cleanupAndVerify` 对比当前目录与 `MetadataSnapshot`，删除不属于快照的多余文件。注释写明提交顺序：先重命名所有临时文件，等段文件都成功重命名后再重命名提交点，避免留下半成品提交。`recoveryDiff` 把文件按段分组比较——段相同就只比 per-commit 的 `segments_N`；段不同则提交文件也判为不同。`getSegmentsFile()` 从快照里挑出名字以 `IndexFileNames.SEGMENTS` 开头的文件返回。按组比较让恢复时用最少传输量判断两份目录是否一致。

### 第九步：重启后按快照校验

节点重启时 `InternalEngine` 重复第一步，但从新提交点出发：`MetadataSnapshot` 收集各段所有文件校验和，`CombinedDeletionPolicy` 用持久化的 global checkpoint 复核安全点，`Translog.readGlobalCheckpoint` 读出边界，translog 从 `max_seq_no + 1` 开始重放。恢复后的可见状态恰好是「提交点里的已提交部分 + translog 的后续操作」。整个过程中没有任何一步需要读段内部格式来判断哪份数据算数——这正是清单式提交点带来的解耦。

### 第十步：`onCommit` 维护安全点与保留策略

`CombinedDeletionPolicy.onCommit` 是每次新提交后真正干活的回调。它先用 `indexOfKeptCommits(commits, globalCheckpointSupplier.getAsLong())` 算出安全点位置，再取 `getNewSafeCommitInfo(safeCommit)`。后者从安全点的 `LOCAL_CHECKPOINT_KEY` 读本地检查点，若解析失败就沿用旧的 `safeCommitInfo` 并在日志里说明；若检查点没变也直接复用旧对象——注释说「LCP 相同但 doc count 可能不同，这是暂态，doc count 只用于过期保留租约的启发式判断，少量不准可以容忍」。只有检查点真的前进才构造新的 `SafeCommitInfo`；取文档数若抛异常，就退而用旧对象的 docCount。

方法在 `synchronized (this)` 块里更新三个字段：`safeCommitInfo`、`lastCommit`（列表最后一项）、`safeCommit`。然后 `updateRetentionPolicy()` 把安全点的本地检查点分别喂给软删除策略与 translog 删除策略——这一步把「哪个提交点安全」翻译成「哪些历史可以回收」。`maxSeqNoOfNextSafeCommit` 也在这里更新：若安全点就是最新提交，设为 `Long.MAX_VALUE`；否则取安全点之后那个提交的 `max_seq_no`，作为下一个安全点必须越过的门槛。

### 第十一步：谁来删除旧提交点

`onCommit` 在锁内遍历 `i < keptPosition` 的所有旧提交，未被 `acquiredIndexCommits` 持有的才调 `deleteCommit(commit)`，并把它们收进 `deletedCommits` 列表。若 `safeCommit` 或 `lastCommit` 被误删，断言会直接失败——代码把「安全提交必须保活」当成硬约束。锁外才回调监听器：`newCommit != null` 时 `onNewAcquiredCommit(newCommit, additionalFiles)`，`deletedCommits` 非空时逐条 `onDeletedCommit`。`acquireIndexCommit(false, true)` 返回的 `IndexCommitRef` 会固定最新提交点的文件，直到引用关闭才释放——副本恢复与快照正是靠它拿到一份不会中途消失的目录视图。

`assertSafeCommitUnchanged(safeCommit)` 在锁外再断言一次，确认并发调用没有改写 `safeCommit`。注释写明这段代码受 IndexWriter 上的锁保护，但断言是为了将来锁条件变化时能立刻发现。这类「冗余断言」在提交点路径上很常见——因为错误一旦发生就是数据丢失，代价远大于一次比较。

### 第十二步：清理与恢复差异如何算

`Store.cleanupAndVerify` 拿 `MetadataSnapshot` 当白名单：不属于快照的文件才删。`getSegmentsFile()` 从快照的 `fileMetadataMap` 里挑出文件名以 `IndexFileNames.SEGMENTS` 开头的那一项——一个快照恰好有一个提交点文件，断言也验证了这一点。`recoveryDiff(targetSnapshot)` 把双方文件按段分组比较：先逐段比 `StoreFileMetadata` 的文件名、长度、校验和与 UUID；段相同再把 per-commit 文件单独比一遍；只要有一个段不同，所有 per-commit 文件都判为不同。这个分组策略让「段完全没变、只是提交点代次不同」的恢复只需传一份 `segments_N`，而不是整段数据。

把这些串起来看，提交点不是一个孤立的持久化动作：写入端由 `flushHoldingLock` 生成，安全端由 `findSafeCommitPoint` 判定，生命周期由 `onCommit` 与删除策略管理，读取端由 `MetadataSnapshot` 展开，恢复端由 `recoveryDiff` 比对。五个角色各守一段，靠 `segments_N` 里的清单与字典衔接——这正是它能同时支撑实时读、崩溃恢复与副本同步的原因。

### 第十三步：`additionalFiles` 补齐提交点之外的文件

`onCommit` 传给监听器的不只是 `IndexCommit`，还有 `additionalFiles` 集合。`IndexCommitListener.onNewCommit` 的签名带 `Set<String> additionalFiles`，`InternalEngine` 在包装 listener 时把它转成 `IndexCommitRef` 传给 `wrappedListener.onNewCommit(shardId, store, primaryTerm, indexCommitRef, additionalFiles)`。这些是提交点清单之外、但恢复仍需要的文件——典型的是 translog 文件与 branch history UUID 之类由引擎额外管理的内容。副本恢复时，`RecoverySourceHandler` 拿到提交点后再把 `additionalFiles` 一并考虑，才不会漏掉「提交点说不清但恢复必须」的那部分状态。

这也是为什么 `MetadataSnapshot` 只覆盖 Lucene 提交点引用的文件，却不足以单独完成恢复：它回答「Lucene 索引的哪些文件有效」，而 translog 与额外文件的边界由引擎层决定。两层元数据叠加，才构成完整的恢复基线。

### 第十四步：把安全点翻译成保留下界

`updateRetentionPolicy` 的两行代码是整个提交点体系的「下游出口」：`softDeletesPolicy.setLocalCheckpointOfSafeCommit(localCheckpointOfSafeCommit)` 与 `translogDeletionPolicy.setLocalCheckpointOfSafeCommit(localCheckpointOfSafeCommit)`。前者决定软删除文档何时可以真正从段里清掉，后者决定 translog 哪些代次可以安全删除。`getSafeCommitInfo()` 把这个下界连同 `docCount` 交给 `ReplicationTracker` 与保留租约逻辑，用于判断某个分片的全局检查点是否落后到该回收租约了。

于是「安全提交点」这个概念沿着一条链传导：`globalCheckpoint` 决定哪个提交点安全 → 安全点的 `local_checkpoint` 决定软删除与 translog 的保留下界 → 保留下界决定合并时能丢哪些历史 → 合并产生新段又回到新的提交点。这是一个闭环——提交点既是恢复的起点，也是垃圾回收的刻度。理解了这个闭环，才能解释为什么 `findSafeCommitPoint` 宁可退化到最老提交点也不越界：越界不只是恢复错乱，还会把仍在被副本需要的历史提前回收掉。

## 一次操作里数据怎么变

跟着一次 flush 看提交点相关的状态变化，每一步都对应源码里可查的动作。

1. **flush 前**：磁盘上有 `segments_3`，引用段 `_0`、`_1`；translog 在代次 7；`lastCommittedSegmentInfos.generation = 3`，字典里 `LOCAL_CHECKPOINT_KEY = 120`。`versionMap` 此时可能处于 unsafe 状态，实时读靠 `lastUnsafeSegmentGenerationForGets` 这个下界判断该等哪一代。
2. **判断提交**：`hasUncommittedChanges()` 为真（有 10 条新写入未提交），且 `getProcessedLocalCheckpoint() = 130 > 120`，命中陈旧检查点这一独立提交理由；等不到 flush 锁时则按 `waitIfOngoing` 决定阻塞还是返回跳过。
3. **滚 translog**：`translog.rollGeneration()` 先同步再切到代次 8；新写入继续进代次 8，旧代次 7 暂被保留。`getTranslogLastWriteLocation()` 记下位置，之后回调要拿它做恢复锚点。
4. **提交 IndexWriter**：`preCommitSegmentGeneration` 设为 4，`commitIndexWriter` 生成 `segments_4`，引用 `_0`、`_1` 与新段 `_2`；字典写入 `es_version`、`history_uuid`、`translog_uuid=新代次`、`max_seq_no=130`。旧 `segments_3` 暂时仍在盘上。`assertingCommitsOrderListener` 在这里断言新代次严格大于前一代次，防止乱序通知污染监听器。
5. **刷新内存**：`refresh("version_table_flush", INTERNAL, true)` 清掉旧版本；`trimUnreferencedReaders()` 释放不再用的 translog reader；`refreshLastCommittedSegmentInfos()` 读到 `segments_4`，`lastCommittedSegmentInfos.generation = 4`，`afterFlush` 拿到的 generation 是 4。实时读路径的 `versionMap.safeGenerationForGets(4)` 返回有值的那一刻，`lastUnsafeSegmentGenerationForGets` 被推到 4，读者就知道不必再额外 refresh。
6. **删除策略介入**：global checkpoint 已是 130，`findSafeCommitPoint` 判定 `segments_4` 安全（max_seq_no 130 ≤ 130）；旧的 `segments_3` 在后续清理中被删除。

重启时，引擎读 `segments_4`，`MetadataSnapshot` 收集 `_0`/`_1`/`_2` 的所有文件校验和；translog 代次 8 从序号 131 开始重放。于是恢复后的状态恰好是「提交点里的 130 条 + translog 里的后续操作」。提交点前后没有任何「半可见」的段集合——要么读到 `segments_3`，要么读到 `segments_4`，`cleanupAndVerify` 的「先重命名段文件、再重命名提交点」顺序保证不会停在中间态。

这条时间线里还有一个容易忽略的点：`versionMap.safeGenerationForGets` 把「版本表里的 unsafe 操作已经进了哪个提交代次」变成了一个可查询的下界。若返回值不是 -1，实时读只需等待那个代次可见，不必触发同步 refresh；只有返回 -1 才走 `refreshInternalSearcher(REAL_TIME_GET_REFRESH_SOURCE, true)`。换句话说，提交点不仅服务于重启恢复，也服务于运行中的实时读一致性——它把「何时可以安全读」变成了代次比较，而不是封锁整个版本表。

## 关键取舍

**源码事实：** `MetadataSnapshot` 的注释写它「ignores the {@code segments.gen} file since it's optional and might change concurrently for safety reasons」。`findSafeCommitPoint` 的注释写「The max sequence number of a safe commit point should be at most the global checkpoint」，且找不到安全点时返回最老提交点。`InternalEngine.refreshLastCommittedSegmentInfos` 用 `store.incRef()` 包住读取，注释解释这是为了应对 tragic event 并发关闭引擎。`flushHoldingLock` 里 `preCommitSegmentGeneration.set(lastCommittedSegmentInfos.getGeneration() + 1)` 的注释把它和 archive 的竞态直接写出来。

**架构推论：** 提交点用「清单 + 校验和」而不是「重放日志」来定义基线，把恢复成本从 O(日志长度) 降到 O(文件数)。代价是每次提交都要写一份新的清单文件，并维护复杂的删除策略——`CombinedDeletionPolicy` 那套 uuid 匹配与序号倒扫就是代价的具体形态。

**架构推论：** 把 `history_uuid` 与 `translog_uuid` 塞进 `userData`，是用「身份标识」代替「内容推断」。跨分片的段拷贝、跨历史的 translog 混用，不需要逐条比对内容，只要 uuid 不匹配就整批排除。这是比「尽量兼容」更强的正确性保证。

**架构推论：** `preCommitSegmentGeneration` 与 `store.incRef()` 这类细节说明，提交点不是孤立的持久化动作，而是嵌在并发读写里的一个同步点。设计类似的快照机制时，必须同时回答「谁在快照过程中可能关闭存储」和「快照发布瞬间的新写入算哪一代」。

**对 AI 工程的启示：** 给不可变数据配一份「显式清单 + 身份 uuid + 序号上界」的提交点，是比「最后写入的文件优先」可靠得多的恢复协议。向量库、特征存储、模型版本管理都可以套这个形状：清单定义可见集合，序号定义恢复边界，uuid 防止跨代混用。

## 边界与常见误解

- **误解：提交点就是 `segments.gen`。** 不是。`MetadataSnapshot` 明确忽略 `segments.gen`，因为它是可选文件且可能并发变化；权威的是 `segments_N`。
- **误解：最新的提交点总是最安全。** 不一定。`findSafeCommitPoint` 要求 `max_seq_no <= globalCheckpoint`；比 checkpoint 更新的提交点含未确认操作，恢复时会和 translog 重放重叠，必须排除。退化路径返回最老提交点而不是最新。
- **误解：flusher 先提交 IndexWriter 再滚 translog。** 顺序相反。源码是 `translog.rollGeneration()` 在前、`commitIndexWriter` 在后，这样提交点才能绑定新代 translog，旧代才能安全裁剪。
- **误解：提交点文件不在校验范围里。** 在。`loadFromIndexCommit` 遍历完段文件后，还专门对 `segmentCommitInfos.getSegmentsFileName()` 调一次 `checksumFromLuceneFile`，把提交点自身也登记进快照。
- **误解：flush 失败后 `lastCommittedSegmentInfos` 会被改成半成品。** 不会。`refreshLastCommittedSegmentInfos` 只在提交成功后被调；若读取抛损坏异常则走 `FlushFailedEngineException`，原字段保持旧值。
- **误解：flush 回调的 generation 等于「这次新建的提交点代次」。** 不一定。没有实际提交时，flusher 也用 `lastCommittedSegmentInfos.getGeneration()` 回调，即当前最新提交点的代次；调用方需要自己比较前后值判断是否真的提交。
- **误解：实时读必须等 versionMap 完全安全才能返回。** 不必。`getVersionForRead` 在 `versionMap.isUnsafeForGets()` 时先问 `safeGenerationForGets(lastCommittedSegmentInfos.getGeneration())`，有值就只等那个提交代次可见；只有返回 -1 才触发同步 refresh。提交点在这里充当的是「unsafe 操作已落进哪一版」的证明。
- **误解：commit listener 收到的代次可以乱序。** 不可以。`InternalEngine.assertingCommitsOrderListener` 用 `AtomicLong` 记住上一代，断言 `prevGen < nextGen`；这层断言保证以代次为序的恢复与读等待逻辑不会被乱序通知打破。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `readLastCommittedSegmentsInfo` | 读取最新提交点的 `SegmentInfos` |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `MetadataSnapshot` | 提交点展开成文件与校验和快照 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `checksumFromLuceneFile` | 登记单个文件的校验和与写者 UUID |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushHoldingLock` | 滚 translog、提交、刷新段信息的完整路径 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `refreshLastCommittedSegmentInfos` | 提交后重读磁盘提交点 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `findSafeCommitPoint` | 按 global checkpoint 挑安全提交点 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `indexOfKeptCommits` | 倒扫、过滤 uuid、比序号的具体实现 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `TRANSLOG_UUID_KEY` | 绑定提交点与 translog 的身份键 |

## 参考

- [Lucene 官方文档：IndexCommit](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexCommit.html)
- [Elasticsearch 官方文档：translog](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)
- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Elasticsearch 官方博客：translog 与 flush](https://www.elastic.co/blog/elasticsearch-durability-and-translog)

## 与主核 / AI 的关系

主核的 `db_ckpt` 把检查点做成显式的控制流命令，WAL 记录带 `lsn`/`prev_lsn` 与前后像。Elasticsearch 的提交点走的是另一条路：把基线写成一份 Lucene 清单文件，再靠 `userData` 里的 uuid 与序号把它和 translog 绑在一起。两者都在回答「恢复从哪里开始」，但主核能靠前像回到过去，ES 的 translog 只能前滚。

对 AI 工程最值得搬走的是「安全提交点」的判定思路：**不是取最新，而是取「已确认序号之内的最新」**。`findSafeCommitPoint` 先过滤 uuid、再倒扫比序号，本质上是在做「已确认边界内的最大可见版本」。任何带异步确认的写系统（向量索引后台构建、特征批流合并、模型 checkpoint）都需要类似的边界，否则恢复时会把未确认的状态当成已提交。

另一条经验是「提交点自身也要进校验集合」。`loadFromIndexCommit` 在遍历完段文件后，专门把 `segments_N` 自己登记进 `MetadataSnapshot`。这提醒我们：元数据清单本身是最该校验的东西——它一旦损坏，所有数据文件都失去了归属。

最后，`store.incRef()` 包住重读提交点的做法提醒我们：快照读取要和生命周期管理绑在一起。AI 系统里后台构建索引、切换模型版本时，读者持有的往往不是一个指针，而是一组彼此关联的文件；用一次引用计数把整组固定住，比逐个文件加锁简单得多，也更不容易出错。
