---
project: opensearch
feature: segment-infos-commit-point
title: SegmentInfos 与提交点：segments_N 如何决定重启后可见的数据
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, flush, commitIndexWriter, refreshLastCommittedSegmentInfos, lastCommittedSegmentInfos, shouldPeriodicallyFlush]
  - path: server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, onCommit, onInit, indexOfKeptCommits, findSafeCommitPoint, safeCommit, lastCommit, commitDescription, updateRetentionPolicy, getDocCountOfCommit, maxSeqNoOfNextSafeCommit]
  - path: server/src/main/java/org/opensearch/index/store/Store.java
    symbols: [Store, readLastCommittedSegmentsInfo, commitSegmentInfos, readSegmentsInfo, buildSegmentInfos]
  - path: server/src/main/java/org/opensearch/index/engine/Engine.java
    symbols: [Engine, getSegmentInfo, getMaxSeqNoFromSegmentInfos, getSegmentInfosSnapshot, getLastCommittedSegmentInfos, Segment]
  - path: server/src/main/java/org/opensearch/index/engine/CommitStats.java
    symbols: [CommitStats, getId]
  - path: server/src/main/java/org/opensearch/common/lucene/Lucene.java
    symbols: [Lucene, readSegmentInfos, getIndexCommit]
  - path: server/src/main/java/org/opensearch/index/engine/NRTReplicationEngine.java
    symbols: [NRTReplicationEngine, commitSegmentInfos, updateSegments, lastCommittedSegmentInfos]
  - path: server/src/main/java/org/opensearch/index/engine/NRTReplicationReaderManager.java
    symbols: [NRTReplicationReaderManager, currentInfos, updateSegments, getSegmentInfos]
---

# SegmentInfos 与提交点：segments_N 如何决定重启后可见的数据

## 先讲个场景

一次写入刚 refresh 完，你在 `_search` 里已经能看到新文档；这时机器断电。重启后你发现新文档不见了，但更早写的都在。第一反应是「丢了数据」，实际不是——那批新文档在 translog 里，重放之后会回来。真正的问题在别处：重启时引擎凭什么知道「哪些段文件属于同一份一致的索引」？答案是一个叫 `segments_N` 的提交点文件：它记录当前有效的段集合、每个段的生成号与文件、以及一组 userData 键值。重启时 `Store.readLastCommittedSegmentsInfo` 读的就是它。

这个场景把三个常被混为一谈的概念分开了：**可搜**（refresh 换 reader 就有）、**已提交**（flush 写出新 segments_N 才有）、**可安全恢复**（提交点的 max_seqno 不超过已持久化 global checkpoint 才算 safe commit）。OpenSearch 在 Lucene 的 SegmentInfos 之上加了一套「哪个提交能删、哪个必须留」的策略，这就是 `CombinedDeletionPolicy`。这一页把提交点的字段、生成过程、删除策略、副本引擎的特殊路径逐一走通。

容易走偏的地方是：有人以为提交点等于「所有段文件」，以为重启就是「打开最新那个文件」。实际上一个索引里可以同时存在多个提交点，每个引用一组段；删除策略要挑出 safe commit 与 last commit，快照还能钉住更老的提交。理解这一点，才能解释为什么删除一条数据之后磁盘不会立刻变小、为什么一次大合并之后老文件还在。

## 一句话职责

`SegmentInfos` 是 Lucene 的一段元数据对象：版本号、段列表与 userData 一起描述「某一时刻这份索引由哪些段组成」；每次 flush 把这份对象写成新的 `segments_N` 提交点，`CombinedDeletionPolicy` 决定旧提交何时能删。重启时 `Store.readLastCommittedSegmentsInfo` 读最新提交点，恢复出可见段集合——它是「哪些数据持久化了」的权威答案。

<figure class="wiki-viz" data-viz="opensearch-segment-infos-commit-struct" data-kind="struct-layout" data-title="SegmentInfos 的字段布局：版本、段列表与 userData 各自承担什么"></figure>

## 机制是什么

### 提交点是什么，不是什么

`segments_N` 里的 N 是生成号（generation），每提交一次递增。文件内容包含三块关键信息：一个版本计数、一组 `SegmentCommitInfo`（每个段的名字、生成号、文档数、删除数、各类文件引用），以及 `userData`——一张字符串到字符串的 map。OpenSearch 把 seqno 相关的安全信息全部塞进 userData：translog UUID、local checkpoint、max_seqno、history UUID、最小保留 seqno 等。所以提交点既是「段清单」，也是「这份清单对应哪个 translog 世代」的契约。

它不是数据文件本身。段里的倒排、doc values、stored fields 各自在独立文件里；提交点只负责指向它们。它也不是「最新写入一定在里面」——两次 flush 之间的写入只在内存与 translog 里，提交点还停留在上一次 flush 的状态。`InternalEngine` 用 `lastCommittedSegmentInfos` 缓存当前已提交的这份对象，只在 flush 成功后由 `refreshLastCommittedSegmentInfos` 重新读取。

### 三类提交位置

`InternalEngine` 与 `CombinedDeletionPolicy` 共同维护三个位置。`lastCommit` 是最新提交（max_seqno 可以高于 global checkpoint）；`safeCommit` 是 max_seqno 不超过已持久化 global checkpoint 的最高提交；`maxSeqNoOfNextSafeCommit` 记录下一个可能成为安全提交的 max_seqno，用来决定是否触发周期性 flush。快照还能通过 `snapshottedCommits` 钉住任意更老的提交。这三层决定了恢复行为：last commit 提供最新视角，safe commit 提供「无需操作重放也安全」的基座，被快照钉住的提交提供时间点恢复。

### 为什么 safe commit 必须 ≤ global checkpoint

global checkpoint 是所有副本都确认收到的最高 seqno。若一个提交的 max_seqno 超过它，说明这个提交里含有尚未被所有副本确认的操作；用这个提交做恢复基座可能让某个副本丢掉别人已经有的操作。`indexOfKeptCommits` 从最新提交往前扫，跳过 translog UUID 不同的提交，找到第一个 max_seqno ≤ global checkpoint 的提交位置；若一个都找不到（老版本索引或从远端恢复的索引），退化成最老提交。这就是 `findSafeCommitPoint` 的语义。

### 上下游与邻居

上游是 `InternalEngine.flush`、`commitIndexWriter` 与 NRT 副本引擎的 `commitSegmentInfos`；下游是 `Store.readLastCommittedSegmentsInfo`、`Lucene.readSegmentInfos` 与恢复流程。邻居是 `CommitStats`（从 SegmentInfos 抽取提交统计与 commit id）和 `Engine.getSegmentInfo`（把已提交段与可搜段关联成 `_segments` 视图）。`NRTReplicationReaderManager.currentInfos` 则是副本路径上的一份内存 SegmentInfos，靠 `updateSegments` 从主分片传来的 infos 更新——那是没有 IndexWriter 的引擎如何拿到提交点的另一条路径。

### 它不解决什么

提交点不负责打分、不负责分析、不负责文档在段内的物理编码；也不保证「删了立刻释放空间」——老提交引用的文件要等删除策略允许才能删。它更不负责跨分片的全局一致性，那是集群状态与两阶段发布的事。把这几件事误记到提交点层，会把「恢复慢」错判成「段损坏」。

### 两类引擎的提交路径要分清

普通分片引擎有 Lucene `IndexWriter`，flush 走 `InternalEngine.commitIndexWriter` → `writer.commit()`；NRT 副本引擎没有 IndexWriter，靠 `Store.commitSegmentInfos(infos, maxSeqNo, processedCheckpoint)` 把主分片传来的 SegmentInfos 直接写成提交点，再 `readLastCommittedSegmentsInfo` 读回。两条路径最终都产出 `segments_N`，都走同一套删除策略，但触发时机与 owner 不同。看到 `commitSegmentInfos` 时，先看它属于哪个引擎，别把它当普通 flush 的别名。

<figure class="wiki-viz" data-viz="opensearch-segment-infos-commit-steps" data-kind="step-machine" data-title="一次 flush 生成新提交点的步骤：userData、commit、读回与删除策略"></figure>

## 数据结构长什么样

### `SegmentInfos` 的三个组成部分

从 `Engine.getMaxSeqNoFromSegmentInfos` 与 `CombinedDeletionPolicy.getDocCountOfCommit` 的用法可以看出，`SegmentInfos` 提供三类信息：迭代段列表（`for (SegmentCommitInfo info : infos)`）、读 `userData`（一张 `Map<String,String>`）、以及 `totalMaxDoc()` 汇总文档数。`CommitStats` 构造时接收一份 SegmentInfos，抽取 commit id、文档数、生成号等统计；其注释指向 `SegmentInfos#getId()`，说明 commit id 就来自这份元数据。`Engine.getSegmentInfo` 遍历 `lastCommittedSegmentInfos` 时会读 `info.info.name`、`getDelCount()`、`getSoftDelCount()`、`info.info.maxDoc()`、`info.info.getUseCompoundFile()`、`info.info.getIndexSort()`、`info.info.getAttributes()` 与 `info.sizeInBytes()`——这些字段一起构成用户看到的段级视图。

### userData 的六个键

`InternalEngine.commitIndexWriter` 在 `setLiveCommitData` 回调里构造 commitData：`Translog.TRANSLOG_UUID_KEY`、`SequenceNumbers.LOCAL_CHECKPOINT_KEY`、`SequenceNumbers.MAX_SEQ_NO`、`MAX_UNSAFE_AUTO_ID_TIMESTAMP_COMMIT_ID`、`HISTORY_UUID_KEY`、`Engine.MIN_RETAINED_SEQNO`，有 force merge 时还有 `FORCE_MERGE_UUID_KEY`。其中 local checkpoint 在回调外先取快照（注释要求「必须在 Lucene flush 段之前求值」），而 max_seqno 刻意延迟到迭代器被调用时才取——因为只有 `writer.commit()` 把文档全部刷进段之后，才能知道最后一个进段的文档序号。这个「一个先取、一个后取」的细节是提交点正确性的关键。

### `safeCommitInfo` 的落点

`CombinedDeletionPolicy.onCommit` 在算出 safe commit 后，用 `safeCommit.getUserData().get(LOCAL_CHECKPOINT_KEY)` 与 `getDocCountOfCommit(safeCommit)`（`SegmentInfos.readCommit(...).totalMaxDoc()`）构造 `SafeCommitInfo`。它同时把 safe commit 的 local checkpoint 传给 `softDeletesPolicy.setLocalCheckpointOfSafeCommit` 与 `translogDeletionPolicy.setLocalCheckpointOfSafeCommit`——一次提交点的确定，同时约束了软删除保留窗口与 translog 可删范围。这是「段、软删除、translog 三条保留线由同一个 checkpoint 绑定」的具体实现。

### `maxSeqNoOfNextSafeCommit` 的用途

`onCommit` 在 keptPosition 等于最后一个提交时把它设为 `Long.MAX_VALUE`，否则取 `commits.get(keptPosition + 1).getUserData().get(MAX_SEQ_NO)`。`InternalEngine.shouldPeriodicallyFlush` 用 `lastCommittedSegmentInfos` 与阈值比较来判断是否需要周期性 flush，好把本地 checkpoint 往前推、让下一个提交成为 safe commit。这个字段是「何时该主动做一次提交」的输入，而不是展示用的统计。

### 提交点之间的引用关系

每次 commit 生成一个新 `segments_N`，旧的还留在磁盘上并被各自的 userData 与段文件集合引用。`onCommit` 收到的 `commits` 是按年龄排序的列表（第 0 个最老）；删除策略只会删除 keptPosition 之前、且没有被快照钉住的提交。`commitDescription` 打印 `CommitPoint{segment[segments_N], userData[...]}`，排障日志里看到的就是这个字符串——它同时给出提交点文件名与关键 userData，是判断「哪次提交安全」的第一手信息。

### 一份提交点怎样同时服务三种读者

同一份 SegmentInfos 在仓里被三类代码以不同方式消费，理解这三种读法比记住字段名更重要。`Engine.getSegmentInfo` 把它当**段清单**：逐段读出名字、删除计数、compound 标记、索引排序与属性，填进用户可见的 `Segment` 视图；`CommitStats` 把它当**统计源**：从 commit id、文档数与生成号生成 `_segments` 统计；`CombinedDeletionPolicy` 把它当**恢复契约**：只读 userData 里的 seqno 与 checkpoint 来判断这个提交能不能做基座。三种读者看的是同一份对象，却各自只关心其中一小块——这正是把「段集合」与「安全信息」放在同一个文件里的价值：任何读者都不用跨文件对账。

### userData 为什么是字符串而不是结构化字段

Lucene 的提交数据接口是 `Map<String,String>`，OpenSearch 没有另起一份二进制元数据，而是把 seqno、UUID、checkpoint 全部编码成字符串塞进去。好处是提交点与 Lucene 完全解耦：Lucene 不需要认识 OpenSearch 的 seqno 概念，升级时只要字符串键还在就能读懂老提交；`Store.buildSegmentInfos` 甚至能从主分片传来的 infos 字节直接还原一份 SegmentInfos，用于段复制路径。代价是每次使用都要解析字符串：`InternalEngine` 构造时用 `Long.parseLong(commitUserData.get(SequenceNumbers.MAX_SEQ_NO))`，`CombinedDeletionPolicy.indexOfKeptCommits` 也要逐条 parse。看到满屏 `Long.parseLong` 不要以为是设计偷懒，它是「用通用容器承载专用语义」的必然结果。

<figure class="wiki-viz" data-viz="opensearch-segment-infos-commit-diff" data-kind="state-diff" data-title="提交前后可见段集合与 userData 的变化：新提交纳入新段，老提交被保留或回收"></figure>

## 怎么实现的

### 第一步：flush 判断要不要生成提交点

`InternalEngine.flush` 先拿 `readLock` 与 `flushLock`，然后调用 `flushActiveTranslogBatches`，再判断四个条件：是否有未提交改动（`documentIndexWriter.hasUncommittedChanges()`）、是否被强制（`force`）、是否 `shouldPeriodicallyFlush()`、以及当前本地 checkpoint 是否大于 `lastCommittedSegmentInfos.userData` 里的 local checkpoint。任一成立才进入提交流程。注意 `force=true` 要求 `waitIfOngoing=true`，否则直接抛 `IllegalArgumentException`——这是 API 层的硬约束，不是建议。

### 第二步：滚动 translog 代并持有旧提交

进入提交流程后先 `translogManager.ensureCanFlush()` 与 `rollTranslogGeneration()`，让新提交对应新的 translog 代。若启用了段复制或当前是远端节点，还要先 `acquireLastIndexCommit(false)` 持有最新提交，直到新提交对应的 active reader 更新完成才释放——注释明确说这是为了防止 flush 在刷新监听里把仍被需要的提交点文件删掉。这一步说明提交点不是孤立的元数据，它与 reader 生命周期绑在一起。

### 第三步：commitIndexWriter 写入 userData

`commitIndexWriter` 调 `writer.setLiveCommitData(() -> {...})`，在回调里构造 commitData。这里有两个值得逐字记住的约束。其一，local checkpoint 在回调外先取快照，注释说它必须在 Lucene flush 段之前求值；其二，max_seqno 在回调里才取 `localCheckpointTracker.getMaxSeqNo()`，因为只有 commit 把所有文档刷进段之后，才知道哪些 seqno 真的进了这次提交。回调返回 `commitData.entrySet().iterator()`，交给 Lucene 写进 segments_N。若上下文感知开关打开，还会先做一次 `refresh("commit", INTERNAL, true)` 让文档在提交时保持领先 checkpoint。

### 第四步：writer.commit() 生成新 segments_N

`writer.commit()` 是真正写出新提交点的地方。它把当前内存里所有待刷文档落段、写出新的 `segments_N`，并触发索引删除策略的 `onCommit`。若这一步抛异常，`commitIndexWriter` 会调 `failEngine("lucene commit failed", ex)` 让引擎进入失败状态——提交失败不是可重试的小事，因为此时 translog 已滚动，状态处于中间态。对 `AssertionError` 里 `IndexWriter.filesExist` 的栈还会特殊处理成 `EngineException`，因为测试里随机注入的文件不存在异常也可能导致它。

### 第五步：onCommit 重算三类提交位置

Lucene 回调 `CombinedDeletionPolicy.onCommit(commits)`：在 synchronized 块里调 `indexOfKeptCommits` 得到 keptPosition，先把 `safeCommitInfo` 置空，然后 `lastCommit = commits.get(size-1)`、`safeCommit = commits.get(keptPosition)`；把 keptPosition 之前、没被快照钉住的提交逐个 `deleteCommit`。随后 `updateRetentionPolicy()` 校验 safe/last 都未被删除，并把 safe commit 的 local checkpoint 推给软删除与 translog 删除策略。最后用 safe commit 重建 `safeCommitInfo`。注意删除动作在锁内、而 `safeCommitInfo` 重建在锁外，并有一条断言 `safeCommit == newSafeCommit` 检查 onCommit 是否被并发调用。

### 第六步：refreshLastCommittedSegmentInfos 读回

`InternalEngine.flush` 成功后调 `refreshLastCommittedSegmentInfos()`：先 `store.incRef()` 防止引擎在悲剧事件中被关闭时 store 引用失效，再 `lastCommittedSegmentInfos = store.readLastCommittedSegmentsInfo()`，最后 `decRef()`。若读回失败且引擎未关闭，只记 warn；若判定为损坏异常（`Lucene.isCorruptionException`）则抛 `FlushFailedEngineException`。这里体现了「提交点读回失败不等于引擎立刻不可用」的取舍：内存里的旧值还能用，但恢复时会按磁盘上的提交点来。

### 第七步：Store 怎么读提交点

`Store.readLastCommittedSegmentsInfo()` 先 `failIfCorrupted()`，再调 `readSegmentsInfo(null, directory())`；后者转给 `Lucene.readSegmentInfos(directory)`。若抛出 `EOFException`，包装成 `CorruptIndexException("Read past EOF while reading segment infos")`；其他 IOException 原样冒泡（例如 too many open files 不是损坏），其余异常统一包装成 `CorruptIndexException`。这个分类很关键：把资源不足错判成索引损坏会让集群误封锁分片。

### 第八步：重启恢复把提交点变成可见数据

分片打开时 `InternalEngine` 构造阶段执行 `lastCommittedSegmentInfos = store.readLastCommittedSegmentsInfo()`，并从中读 `Engine.MIN_RETAINED_SEQNO`：有这个键就解析它，否则用 `MAX_SEQ_NO + 1` 兜底(`InternalEngine` 构造段)。`Engine.getSegmentInfo` 再遍历这份 infos，把每个段的文档数、删除数、版本、compound 标记等填进 `Segment`，标上 `committed=true`。用户通过 `_segments` API 看到的就是这份对齐结果——它回答的是「已提交集合」，不是「当前可搜集合」。

### 第九步：safe commit 与恢复的关系

`CombinedDeletionPolicy.onInit` 在引擎打开时也会跑一遍 `onCommit`，并检查 `safeCommit != commits.get(size-1)`——若打开时最新提交不是安全提交，会打日志说明 global checkpoint 与提交里的 seqno 不一致。这是允许的：恢复会靠 translog 重放到 checkpoint，但日志要留下痕迹。`findSafeCommitPoint` 提供静态查询入口，`getDocCountOfCommit` 用 `SegmentInfos.readCommit` 从提交点读总文档数。两者让「哪个提交能作为恢复基座」成为可问、可查的事实，而不是隐含在删除策略内部。

### 第十步：NRT 副本引擎的另一条路径

NRT 副本没有 IndexWriter。它保存 `lastCommittedSegmentInfos`，`updateSegments(infos)` 接收主分片传来的 SegmentInfos；`commitSegmentInfos(infos)` 先取 `getLastCommittedSegmentInfos().files(true)` 作为旧提交文件集合，调 `store.commitSegmentInfos(infos, maxSeqNo, processedCheckpoint)` 写新提交点，再 `readLastCommittedSegmentsInfo()` 读回并 incRef 新提交的文件。`Store.commitSegmentInfos` 在 userData 里写入 local checkpoint 与 max_seqno，然后 `latestSegmentInfos.commit(directory())` 并 `directory.sync(files(true))`。这条路径没有 `commitIndexWriter`，但 userData 的语义与普通引擎完全一致。

### 第十一步：reader 与 infos 的版本判定

`NRTReplicationReaderManager` 用 `currentInfos` 记录当前 reader 的 SegmentInfos；`updateSegments(infos)` 用它更新 reader，而注释指出：比较 on-disk SegmentInfos 版本与 reader 里的版本在 refresh 点总是 `isCurrent=false`，所以 `refreshNeeded` 会返回真但实际只用传入的 infos 刷新。这提醒我们：`SegmentInfos` 的 version 字段在 NRT 路径上不是可靠的「是否最新」判据，真正的一致性来自主分片传来的 infos 本身。

### 第十二步：多条保留线由同一个 checkpoint 绑定

一次提交点确定后，safe commit 的 local checkpoint 同时喂给 soft deletes 与 translog 删除策略。这意味着「段文件是否可删」「软删除是否可清」「translog 是否可删」三条线不再是各自为政的阈值判断，而是由同一个恢复基座推导出来。好处是恢复时三者自洽；代价是 safe commit 若长期推不动（例如某个副本落后），三条保留线都会一起卡住——磁盘与 translog 都涨，而单看任何一个子系统都找不出原因。

### 第十三步：提交点与快照的相互作用

`CombinedDeletionPolicy` 维护 `snapshottedCommits` map，记录每个提交被多少快照引用。`onCommit` 只删除 keptPosition 之前且不在 map 里的提交；`releaseCommit` 在引用归零且提交不是 safe/last 时才允许清理。这让时间点快照能钉住任意老的提交点，代价是老段文件必须一直留着。排障时若看到「合并完磁盘没降」，先查有没有快照钉住老提交，而不是先怀疑合并失败。

### 第十四步：从提交点到用户视图的完整链路

把上面串起来：写入 → translog → refresh（可搜）→ flush（写 segments_N、userData）→ onCommit（重算 safe/last、删旧提交）→ refreshLastCommittedSegmentInfos（内存缓存更新）→ getSegmentInfo（段视图对齐）→ `_segments` API。重启后则从 `Store.readLastCommittedSegmentsInfo` 开始反向重建这条链，再用 translog 把 last commit 之后的操作补上。这条链路里任何一个环节的名字都不能混：segments_N 是提交点文件，SegmentInfos 是它的内存表示，lastCommit 是删除策略里的最新提交位置，safeCommit 是可恢复基座——四者相关但不等同。

<figure class="wiki-viz" data-viz="opensearch-segment-infos-commit-flow" data-kind="flow-chart" data-title="提交点相关调用的分叉：普通引擎 flush、NRT 副本 commitSegmentInfos 与重启读回"></figure>

## 一次操作里数据怎么变

看一次「写入 → flush → 再写入 → 崩溃 → 重启恢复」的完整过程，假设初始只有一个提交点 `segments_3`。

1. **写入**：文档进内存缓冲，translog 追加。磁盘上的 `segments_3` 不动，`lastCommittedSegmentInfos` 仍指向它。
2. **refresh**：缓冲刷成段 `_1`，查询可见；但 `segments_3` 里没有 `_1`，重启直接读它看不到新文档。
3. **flush**：`commitIndexWriter` 先取 local checkpoint 快照，滚动 translog 代，再让 `writer.commit()` 把 `_1` 写进新的 `segments_4`。回调里延迟取的 max_seqno 保证不会小于 `_1` 里最后一个文档的 seqno。
4. **onCommit**：Lucene 回调 `CombinedDeletionPolicy.onCommit`。若 `segments_4` 的 max_seqno 超过 global checkpoint，safe commit 仍停在 `segments_3`；`segments_3` 不被删除，因为它是恢复基座。
5. **读回**：`refreshLastCommittedSegmentInfos` 从 store 读到 `segments_4`，`lastCommittedSegmentInfos` 更新。此时「可搜集合」与「已提交集合」都含 `_1`。
6. **再写入但没 flush**：新文档 `_2` 只进 translog，`segments_4` 不变。
7. **崩溃**：内存里的 `_2` 丢了，`segments_4` 与 translog 留在磁盘上。
8. **重启**：`Store.readLastCommittedSegmentsInfo` 读 `segments_4`，得到段集合 `{_0, _1}`；恢复流程重放 translog 中 `segments_4` 之后的操作，把 `_2` 补回来。若 translog 也丢了那部分，就真的丢了——这正是 flush 频率决定恢复点的原因。
9. **快照场景**：若 `segments_3` 被快照钉住，即使 `segments_4` 成为 last commit，`segments_3` 引用的老段文件也不能删；`snapshottedCommits` 的引用计数是唯一的守门人。
10. **恢复基座核对**：恢复流程还会用 `findSafeCommitPoint(commits, globalCheckpoint)` 静态核对一遍：若 global checkpoint 已经推进到第 8 步之后的值，`segments_4` 的 max_seqno 不超过它，就被认定为安全基座；否则继续用更老的提交。`SafeCommitInfo` 里带上 local checkpoint 与 `totalMaxDoc()`，让上层无需重新读盘就知道这份基座大概覆盖多少文档。
11. **切线之后**：当 translog 把 `_2` 重放完，引擎会按新的写入继续 flush，生成 `segments_5`。此时 `onCommit` 重新评估 safe/last：`segments_4` 变成 safe commit，`segments_5` 是 last commit，两者的 max_seqno 差就是下一次崩溃需要重放的 translog 区间。磁盘上的 userData 也跟着更新：`local checkpoint` 推进到 `_2` 之后的位置，`max_seqno` 成为新的上界，`min retained seqno` 则决定软删除与 translog 还能回收到哪一步——三条保留线在同一份 commitData 里同时前进。

再看一个容易看漏的现象：`refreshLastCommittedSegmentInfos` 在第 5 步只读回一次，之后第 6 步的写入并不会让它自动更新。也就是说，`lastCommittedSegmentInfos` 是「上次 flush 时的快照」，不是「实时真相」。排障时若把它的 userData 当成当前状态，就会把 checkpoint 滞后误判成副本落后；真正的当前状态要分别问 reader（可搜）、translog（已接收）与 global checkpoint（已确认）三处。

整条链的关键不是某个函数，而是**每个状态都有明确的权威来源**：可搜看 reader，已提交看 segments_N，可恢复基座看 safe commit，时间点看快照。把四者合并成一个「当前状态」会立刻丢掉恢复与快照能力。

## 关键取舍

**local checkpoint 先取、max_seqno 后取。** 前者要在刷段前固定，后者要在刷段后才知道。刻意分开取值换来了「提交点里的 max_seqno 不小于任何进段文档」的不变量，代价是 commitData 的构造依赖回调时机，读代码时要理解 Lucene 的 commit 生命周期。

**safe commit 而非 last commit 做恢复基座。** last commit 提供最新视角，但可能含未被所有副本确认的操作；safe commit 用 global checkpoint 卡住这条线，保证基座自洽。代价是恢复要多重放一段 translog。

**提交点引用而非直接删除老文件。** 老提交只要被快照或 safe commit 钉住就不能删。这让时间点恢复成立，代价是磁盘占用滞后于逻辑删除。

**读提交点失败先降级到内存旧值。** `refreshLastCommittedSegmentInfos` 遇到普通异常只记 warn，只有损坏才抛。这让引擎在瞬时 IO 错误下还能服务，代价是内存视图可能落后于磁盘——排障时要以磁盘为准。

**两类引擎共用 userData 语义，但触发路径不同。** 普通引擎靠 `writer.commit()`，NRT 副本靠 `Store.commitSegmentInfos`。统一 userData 让恢复逻辑只写一份，代价是阅读代码时必须先分清当前引擎类型。

## 边界与常见误解

- **以为提交点等于「所有段文件」。** 不是。`segments_N` 只引用当前有效的段集合；每个段的倒排、doc values、stored fields 在独立文件里，老的提交点还引用各自的老文件。
- **以为 refresh 会让数据进入提交点。** 不会。refresh 只换 reader；`lastCommittedSegmentInfos` 要等 flush 成功后 `refreshLastCommittedSegmentInfos` 才更新。
- **以为重启读的是「最新那个段」。** 重启读的是最新提交点 `segments_N`，再按它引用的段集合打开 reader；两次 flush 之间只在 translog 里的数据靠重放补回。
- **以为 safe commit 就是 last commit。** 不是。safe commit 的 max_seqno 不超过已持久化 global checkpoint，last commit 可以更高；两者可能指向同一个提交，也可能不同。
- **以为 max_seqno 可以在刷段前取。** 不行。`commitIndexWriter` 刻意把它延迟到 `setLiveCommitData` 回调被调用时才取，因为只有刷段结束才知道最后一个进段的文档序号。
- **以为读提交点失败就是索引损坏。** 不对。`Store.readSegmentsInfo` 把 `EOFException` 判成损坏，但其他 IOException（如 too many open files）原样冒泡；`refreshLastCommittedSegmentInfos` 遇普通异常只记 warn。
- **以为 NRT 副本引擎也有 `commitIndexWriter`。** 没有。它没有 IndexWriter，走 `Store.commitSegmentInfos(infos, maxSeqNo, processedCheckpoint)` 直接写 `segments_N`。
- **以为 `SegmentInfos.version` 能可靠判断 NRT reader 是否最新。** 不能。`NRTReplicationReaderManager` 注释说明 on-disk 版本在 refresh 点总是不相等，实际刷新靠传入的 infos。
- **以为合并完成就会删老文件。** 不会。只要老提交还是 safe commit 或被快照钉住，它引用的段文件就必须留着。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/engine/InternalEngine.java` | `flush` / `shouldPeriodicallyFlush` | flush 触发判断与提交流程入口 |
| `index/engine/InternalEngine.java` | `commitIndexWriter` | 写 userData、`writer.commit()` 生成新提交点 |
| `index/engine/InternalEngine.java` | `refreshLastCommittedSegmentInfos` / `lastCommittedSegmentInfos` | 提交点读回与内存缓存 |
| `index/engine/CombinedDeletionPolicy.java` | `onCommit` / `onInit` | 重算 safe/last、删除老提交 |
| `index/engine/CombinedDeletionPolicy.java` | `indexOfKeptCommits` / `findSafeCommitPoint` | 安全提交点的选取规则 |
| `index/engine/CombinedDeletionPolicy.java` | `commitDescription` / `updateRetentionPolicy` | 提交点日志描述与保留线联动 |
| `index/store/Store.java` | `readLastCommittedSegmentsInfo` / `readSegmentsInfo` | 从目录读最新提交点并分类异常 |
| `index/store/Store.java` | `commitSegmentInfos` / `buildSegmentInfos` | NRT 路径写提交点与从字节还原 infos |
| `index/engine/Engine.java` | `getSegmentInfo` / `getMaxSeqNoFromSegmentInfos` | 提交段与可搜段的视图对齐 |
| `index/engine/CommitStats.java` | `CommitStats` / `getId` | 从 SegmentInfos 抽取提交统计与 commit id |
| `common/lucene/Lucene.java` | `readSegmentInfos` / `getIndexCommit` | 读提交点的底层桥接 |
| `index/engine/NRTReplicationEngine.java` | `commitSegmentInfos` / `updateSegments` | 副本无 IndexWriter 的提交路径 |
| `index/engine/NRTReplicationReaderManager.java` | `currentInfos` / `updateSegments` | 副本 reader 与 infos 的版本判定 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`index/engine`、`index/store`、`common/lucene` 子树，本页符号的出处。
- [Lucene 官方文档：SegmentInfos 与 IndexCommit](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/SegmentInfos.html)：提交点文件格式与 `IndexCommit` 契约。
- [OpenSearch 官方文档：_flush API](https://docs.opensearch.org/latest/api-reference/document-apis/flush/)：用户视角的 flush 与可恢复点。

## 与主核 / AI 的关系

**其一，把「可搜」「已提交」「可恢复」拆成三个状态。** OpenSearch 用 refresh、segments_N、safe commit 分别回答三个问题，任何一个都不能替代另外两个。给 agent 设计状态机时，把「读得到」「写盘了」「能安全恢复」显式分成三个字段，比一个 `status=ready` 更能支撑排障。

**其二，恢复基座要由协议推导，不由最新写入决定。** safe commit 的 max_seqno ≤ global checkpoint 是分布式协议约束，不是本地性能选择。任何有多副本的系统，"最新"不等于"最安全"；把这一点写进提交点选择逻辑，比靠运维手工回滚可靠。

**其三，一条 checkpoint 绑定多条保留线。** local checkpoint 同时约束段文件、软删除与 translog 的回收。这提示我们：当多个子系统有「保留多久」的问题时，共用一个由协议推导的基座，比各自配独立阈值更自洽——否则它们会在故障时给出互相矛盾的答案。

**其四，把失败分类写进代码。** `Store.readSegmentsInfo` 把 EOF 判成损坏、把 IO 错误原样冒泡、`refreshLastCommittedSegmentInfos` 遇普通异常只降级——这种「哪种错该升级、哪种该降级」的区分，正是 agent 做自动排障时最需要的判据。含糊的 `catch (Exception e)` 会把可恢复的瞬时故障变成集群级封锁。

**其五，元数据要自描述且可问。** `commitDescription` 一行日志同时给出提交点文件名与 userData，`CommitStats.getId` 把 commit id 暴露成统计字段，`_segments` API 把段视图开放给查询。让运行期的元数据可问、可打印、可比对，是 agent 能自主定位「哪次提交出了问题」的前提；缺了它，只能靠人读堆栈猜。
