---
project: opensearch
feature: flush-and-translog-commit
title: Flush 与 translog 提交：把内存状态固化成提交点，再回收旧日志
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, flush, commitIndexWriter, flushLock, shouldPeriodicallyFlush, FlushFailedEngineException, pruneDeletedTombstones]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, ensureCanFlush, rollTranslogGeneration, trimUnreferencedReaders, pendingTranslogRecovery]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Translog, rollGeneration, syncBeforeRollGeneration, trimUnreferencedReaders, deleteReaderFiles, getMinGenerationForSeqNo]
  - path: server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java
    symbols: [CombinedDeletionPolicy, onCommit, indexOfKeptCommits, updateRetentionPolicy]
  - path: server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java
    symbols: [FlushFailedEngineException]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, flush, flushStats, flushOnIdle]
---

# Flush 与 translog 提交：把内存状态固化成提交点，再回收旧日志

## 先讲个场景

一批写请求进来，数据已经进了内存 buffer，也记进了 translog，但磁盘上的 Lucene 提交点还停在半小时前。此时如果进程崩溃，恢复时要从旧的提交点开始，把半小时的 translog 一条条重放——日志越大，恢复越慢，运维能明显感觉到重启后分片迟迟不能服务。flush 就是来解决这件事的：它让 Lucene 把当前内存里的段写成一个新的提交点，同时把"哪些 seqno 已经进了这个提交点"记进 commit userData，然后把 translog 轮转到新一代，删掉不再被引用的旧日志。做完之后，磁盘上的索引状态追上了内存，translog 只剩提交点之后的那点增量，重启恢复的代价被压到最小。这一页按源码走一遍 flush 从拿锁、判条件、轮转日志、写提交点到删旧文件的完整步骤，看清 flush 前后 translog 与段的关系，以及中途失败时怎么回滚——这些步骤的顺序不是随意排的，理解它才能判断哪些失败是"恢复慢一点"、哪些是"引擎直接废掉"。

<figure class="wiki-viz" data-viz="os-flush-commit-steps" data-kind="step-machine" data-title="一次 flush 从提交到删日志的步骤"></figure>

## 一句话职责

把内存里未提交的 Lucene 变更固化成一个新提交点，并把 translog 轮转到新一代、清理不再被任何提交点引用的旧日志，让崩溃恢复只需重放少量增量。

## 机制是什么

flush 的入口是 `InternalEngine.flush(boolean force, boolean waitIfOngoing)`。它先 `ensureOpen()`，然后做一条参数校验：`force=true` 时 `waitIfOngoing` 必须为 true，否则抛 `IllegalArgumentException`——强制 flush 不能"试一下就走"，必须等到拿到锁。接着在 `readLock` 下抢 `flushLock`：抢不到时按 `waitIfOngoing` 决定是阻塞等待还是直接返回。这把 `flushLock` 保证同一时刻只有一个 flush 在跑，并发的写入靠 `readLock` 与它协调。

拿到锁后先 `flushActiveTranslogBatches()`，把正在进行的 translog 批次收尾。然后判断要不要真做：四个条件任一成立才执行——`hasUncommittedChanges()`（Lucene 有未提交文档）、`force`（调用方强制）、`shouldPeriodicallyFlush()`（周期阈值触发）、或者"当前已处理 checkpoint 大于上次提交里记的 local checkpoint"（提交点里的 checkpoint 信息陈旧，会拖慢后续恢复）。四个条件都明确写在源码注释里，说明 flush 不是"每次调用都硬写"，而是有明确触发语义。

真正执行的顺序是关键：`translogManager.ensureCanFlush()` 先确认没有挂起的 translog 恢复（有则抛异常，防止"flush 成功但 translog 恢复失败"导致丢数据）；`rollTranslogGeneration()` 把当前日志冻成只读 reader 并开新一代；`commitIndexWriter()` 让 Lucene 写新提交点；`refresh("version_table_flush", INTERNAL, true)` 清掉旧版本值；最后 `trimUnreferencedReaders()` 删除无用旧日志。任何异常被包成 `FlushFailedEngineException`，经 `maybeFailEngine("flush", ex)` 可能让引擎失败；`finally` 里释放 `flushLock`。

`commitIndexWriter` 是 Lucene 提交的具体实现。它在 `writer.setLiveCommitData` 回调里准备一组 userData：`TRANSLOG_UUID_KEY`、`LOCAL_CHECKPOINT_KEY`、`MAX_SEQ_NO`、`MAX_UNSAFE_AUTO_ID_TIMESTAMP_COMMIT_ID`、`HISTORY_UUID_KEY`、`MIN_RETAINED_SEQNO`，可选的 `FORCE_MERGE_UUID_KEY`。这些键值把"哪个 translog 属于这个提交点、提交点覆盖到哪个 seqno"持久化下来，是重启后判断从哪恢复的依据。注意 `localCheckpoint` 在回调外先算好（因为必须在 Lucene flush 段之前取值），而 `MAX_SEQ_NO` 故意延迟到迭代器被调用时算——源码注释解释：只有 `commit()` 把所有文档刷进 Lucene 之后才知道最大 seqno，早算可能偏小，导致恢复后复用 seqno 写重复文档。

## 数据结构长什么样

### 提交点里的 userData 键

commit userData 是 flush 与恢复之间的契约。`TRANSLOG_UUID_KEY` 把提交点绑定到唯一的 translog 实例——恢复时若 UUID 不匹配就知道拿错了日志。`LOCAL_CHECKPOINT_KEY` 记"已处理的连续 seqno 水位"，恢复时用它判断哪些操作已经进了索引、只需重放它之后的。`MAX_SEQ_NO` 记见过的最大 seqno，保证恢复后新写不会复用旧号。`MIN_RETAINED_SEQNO` 供软删除策略判断保留边界。`HISTORY_UUID_KEY` 标识索引历史，副本恢复时用来确认同源。这一组键值都由 `commitIndexWriter` 一次性写入，与 Lucene 的段集合原子地绑在同一个提交点里。

### flushLock 与 readLock 的分工

`flushLock` 是一把独占锁，保证 flush 之间互斥；`readLock` 是一把读写锁的读端，写入等正常操作持有它来与 flush 协调。flush 在 `readLock` 内抢 `flushLock`——这个嵌套顺序很重要：它让 flush 与写入互斥，但多个 flush 之间也互斥。`waitIfOngoing=false` 时抢不到 `flushLock` 就直接返回，是一种"非阻塞尝试"的语义，供那些不值得等待的调用方使用。

### 轮转前后的 translog 文件

`rollGeneration` 先 `syncBeforeRollGeneration()`（在锁外 `sync()`，尽量把数据刷盘，减少持锁时间），然后 `closeIntoReader()` 把当前 writer 冻成只读 `TranslogReader` 加入 readers 列表，把活检查点拷成 `translog-N.ckp` 这样的"提交检查点"，再 `createWriter(generation+1)` 开新一代。注意注释强调"这不提交 translog"——轮转只是换文件，提交点由 Lucene 的 `commit()` 写。`trimUnreferencedReaders` 随后按 `TranslogDeletionPolicy` 给出的 `getMinReferencedGen()` 删除所有代号小于它的旧 reader 及其文件，每删一个就 `current.sync()` 一次，注释说明这样保证"最多只有一个未引用代"——即使删完文件前崩溃，`recoverFromFiles` 也允许"检查点已同步但文件还没删"的中间态。

### 失败时的状态

`rollGeneration` 用 `try/catch` 包住"冻旧文件 + 开新文件"：任何异常都 `tragedy.setTragicException(e)` 并 `closeOnTragicEvent(e)`，把引擎置成悲剧状态。`trimUnreferencedReaders` 若删除过程中异常，也设为悲剧事件。`flush` 外层把普通异常包成 `FlushFailedEngineException` 并 `maybeFailEngine("flush", ex)`。三处失败处理各有分工：文件操作本身失败要关闭引擎，业务条件不满足（如挂起恢复）抛异常拒绝 flush，而具体异常类型让调用方知道是 flush 失败而非写入失败。

### 提交检查点文件

轮转时 `copyCheckpointTo(location.resolve(getCommitCheckpointFileName(current.getGeneration())))` 把活检查点拷成一代一份的"提交检查点"。它与活检查点 `translog.ckp` 的区别在于：活检查点随每次 sync 前进，而提交检查点冻结在轮转那一刻，专门供某个提交点引用。`recoverFromFiles` 恢复时读的就是这些冻结副本——它保证即使之后日志继续追加、检查点继续推进，属于旧提交点的恢复边界仍然固定不变。这是"提交点与日志边界对齐"在文件层面的落实。

### 安全提交与删除边界

`CombinedDeletionPolicy` 把 Lucene 提交与 translog 删除绑在同一个 local checkpoint 上。`onCommit` 在每次提交时记录新的提交点，`indexOfKeptCommits` 算出哪些旧提交仍需保留（safe commit 之前的不能删），`updateRetentionPolicy` 把"安全提交的 checkpoint"传给 `TranslogDeletionPolicy.setLocalCheckpointOfSafeCommit`。后者据此算出 `getMinGenerationForSeqNo`——小于这个(seqno 对应代)的 translog 才能删。这样"哪些段文件能删"与"哪些日志能删"由同一个水位线决定，不会出现"段已提交但日志先被删掉"的空洞。

<figure class="wiki-viz" data-viz="os-flush-commit-state" data-kind="state-diff" data-title="flush 前后 translog 与段的关系"></figure>

## 怎么实现的

### 从入口到条件判断

`flush(force, waitIfOngoing)` 的入口校验有两层：`force && !waitIfOngoing` 直接抛参数异常；`ensureOpen()` 确认引擎没关。随后 `readLock` + `flushLock` 的双重获取，把并发 flush 挡在门外。`flushActiveTranslogBatches()` 把进行中的批量 translog 写入收尾——这是为了保证接下来判断 `hasUncommittedChanges()` 时状态稳定。四个触发条件的判断随后展开：未提交变更、强制、周期阈值、checkpoint 陈旧。只有至少一个为真才进入提交流程；否则 flush 什么也不做，直接释放锁返回。这意味着"空转 flush"的代价被压到很低——几把锁加几次布尔判断。

### 轮转与提交的先后

先轮转再提交，是这个流程最关键的顺序。`rollTranslogGeneration()` 把当前日志冻成一代只读文件，开新代承接后续写入；随后 `commitIndexWriter()` 才让 Lucene 把段写成新提交点。这样新提交点里的 `TRANSLOG_UUID_KEY` 指向的 translog，其"提交时点"正好落在轮转边界上——恢复时从新提交点出发，只需重放新一代里提交点之后的少量操作。反过来若先提交再轮转，提交点与日志边界错开，恢复范围会变大。源码注释把这个顺序的理由写得很清楚：flush 产生的提交点必须"指向不同的 translog 代，才能释放旧 translog"。

### 提交点的写入

`commitIndexWriter` 的 `setLiveCommitData` 回调在 `commit()` 真正执行时被调用，把准备好的 userData 交给 Lucene 写进 `segments_N`。这里有一个精心的时序：`localCheckpoint` 在回调外用 `getProcessedCheckpoint()` 先取，因为 userData 必须在段刷盘之前确定；`MAX_SEQ_NO` 用 `getMaxSeqNo()` 在回调内取，因为只有刷盘后才知道确切的最大值。注释警告"绝不能让 MAX_SEQ_NO 小于最后一个进提交的 seqno"，否则恢复后可能把同一个 seqno 写两个不同文档。`writer.commit()` 返回后，`shouldPeriodicallyFlushAfterBigMerge` 被清零——大合并后的那次强制 flush 需求已经满足。

### 清版本表与刷新提交点

提交完成后，`refresh("version_table_flush", INTERNAL, true)` 对内建 reader 做一次刷新，源码注释写明目的是"清掉旧版本值"——合并或提交后，同一文档 id 的旧版本条目不再需要，刷新让内部 reader 看到最新状态。随后 `refreshLastCommittedSegmentInfos()` 重新从 `store.readLastCommittedSegmentsInfo()` 读回提交点，更新 `lastCommittedSegmentInfos` 字段。这一步用 `store.incRef()` 加引用保护，注释解释：如果引擎在悲剧事件后被关闭，拿不到写锁就要等独占访问，而此时 store 引用可能已递减甚至关闭，所以必须先增引用。

### 旧日志的回收

`trimUnreferencedReaders()` 先在读锁下快速判断 `getMinReferencedGen() == getMinFileGeneration()`——相等就没有可回收的，直接返回。否则在锁外 `sync()` 把数据尽量刷盘，再拿写锁遍历 readers：代号小于 `minReferencedGen` 的 reader 被移出列表、关闭、删文件，每删一个 `current.sync()`。删除走 `deleteReaderFiles`，连 `.tlog` 和对应 checkpoint 文件一起清。`TranslogDeletionPolicy` 提供 `getMinReferencedGen()`——它综合安全提交的 local checkpoint、保留大小/时间/文件数等维度算出最小必需代。删除后有一条断言：若 readers 全被清空，当前 writer 的代号必须等于 `minReferencedGen`，否则说明删多了。

### 收尾与墓碑清理

flush 的 `finally` 释放 `flushLock`；锁外还有一步 `pruneDeletedTombstones()`，只在 `isEnableGcDeletes()` 为真时跑。源码注释解释它为什么放在锁外、且要"防御性地"执行：即使墙钟时间倒退，也能保证至少偶尔清理一次删除墓碑。这一步不属于提交本身，但借 flush 的时机顺手做掉——墓碑是软删除留下的标记，累积过多会拖慢查询，需要周期性回收。

### 失败分支的处理

`flush` 内部的提交块用 `try/catch` 分层：`AlreadyClosedException` 走 `failOnTragicEvent(e)` 再抛出；其他异常包成 `FlushFailedEngineException`。外层再 `catch (FlushFailedEngineException ex)` 调 `maybeFailEngine("flush", ex)`——这决定这次 flush 失败是否严重到让整个引擎失败。`ensureCanFlush()` 抛的 `IllegalStateException`（挂起 translog 恢复时）发生在提交块之前，不会被包成 FlushFailedEngineException，而是直接向上抛。三种失败路径的语义不同：参数错、状态不允许、IO 失败，各有各的出口。

<figure class="wiki-viz" data-viz="os-flush-failure-branches" data-kind="flow-chart" data-title="flush 失败时的回滚分支"></figure>

## 一次操作里数据怎么变

跟踪一次手动 flush。调用方调 `IndexShard.flush()`，透传到 `InternalEngine.flush(false, true)`：`force=false` 所以不做强制校验，`waitIfOngoing=true` 表示拿不到锁就等。

`ensureOpen()` 通过，拿到 `readLock`，`flushLock.tryLock()` 成功。`flushActiveTranslogBatches()` 收尾正在进行的批次。假设内存里有 500 条未提交的文档，`hasUncommittedChanges()` 返回 true，四个条件中第一个成立，进入提交流程。

`ensureCanFlush()` 检查 `pendingTranslogRecovery`——为 false，通过。`rollTranslogGeneration()` 先把当前 translog `sync()` 到磁盘（锁外），再拿写锁：`closeIntoReader()` 把 translog-12 冻成只读 reader，把活检查点拷成 `translog-12.ckp`，`createWriter(13)` 开新文件。此刻新写入进 translog-13，translog-12 不再追加。

`commitIndexWriter()` 取 `localCheckpoint=1200`，`setLiveCommitData` 准备好八个键值，`writer.commit()` 把 500 条文档写成新段 `segments_9`，其 userData 记着 `TRANSLOG_UUID=uuid-xxx, LOCAL_CHECKPOINT=1200, MAX_SEQ_NO=1250`。这表示"seqno ≤ 1200 的操作已经进索引，恢复时只需重放 1201 之后的"。

`refresh("version_table_flush", INTERNAL, true)` 清掉版本表里的旧条目。`refreshLastCommittedSegmentInfos()` 从 store 读回 `segments_9`，更新本地字段。`trimUnreferencedReaders()` 算 `minReferencedGen=12`——translog-12 仍被 `segments_9` 引用（因为提交点覆盖到 1200 但删除策略还保留一代以防万一），所以不删；若安全提交已推进到让 `minReferencedGen=13`，则 translog-12 被关闭并删除文件，每次删前 `current.sync()`。最后释放 `flushLock`，`pruneDeletedTombstones()` 清掉过期墓碑。

此刻磁盘状态：提交点 `segments_9` + translog-13（含 1201 之后的操作）。崩溃恢复时从 `segments_9` 出发，读 `LOCAL_CHECKPOINT=1200`，只重放 translog-13 里 seqno > 1200 的少量操作——恢复时间与未提交增量成正比，而不是与全天写入量成正比。这就是 flush 的价值。

再走一遍"不需要 flush"的对照。若这次调用时 `hasUncommittedChanges=false`（上次 flush 后没有新写入）、`force=false`、未达周期阈值、提交的 checkpoint 也不陈旧，四个条件全不成立。flush 拿完锁、收尾批次后判断一圈，什么也不做就释放 `flushLock` 返回。没有轮转、没有写提交点、没有删文件——所以对一个空闲索引频繁调 flush 几乎零成本，源码把它设计成"带条件的固化"而非"无条件重刷"。

再走一遍"checkpoint 陈旧单独触发"的场景。假设内存里没有新文档，但最近一批写入的 local checkpoint 已从 900 推到 1100，而提交点 `segments_8` 的 userData 仍记着 900。此时 `getProcessedLocalCheckpoint() > 900` 成立，即使前三个条件都不满足，flush 也会执行——目的不是固化新数据（没有），而是把提交点里的 checkpoint 水位更新到 1100。这样下次恢复不必从 900 开始多放 200 条已经在索引里的操作。源码注释明确把这个条件单独列出，理由是"陈旧的 checkpoint 信息会拖慢未来恢复"。

换一个失败场景：`writer.commit()` 抛 IOException。异常被包成 `FlushFailedEngineException`，`maybeFailEngine("flush", ex)` 可能让引擎失败。此时 translog-12 已经被冻成 reader、translog-13 已开——但提交点还是旧的 `segments_8`。恢复时会从 `segments_8` 出发，重放 translog-12 和 translog-13 里的所有操作——数据不丢，只是恢复变慢。这正是"先轮转再提交"的安全性：提交失败只会让恢复范围变大，不会让已确认的写丢失。

## 关键取舍

第一组取舍是"何时真正提交"。`flush` 有四个触发条件，任一成立才做，避免了无条件 flush 的高 IO 代价。未提交变更触发保证数据最终固化；强制触发给运维和测试一个确定性的控制点；周期阈值触发让 translog 不无限增长；checkpoint 陈旧触发保证恢复速度不退化。四个条件合起来，让 flush 既不过于频繁，也不会缺席。

第二组取舍是"先轮转再提交 vs 先提交再轮转"。先轮转让提交点与日志边界对齐，恢复范围最小；代价是提交失败时已轮转的日志要多重放一些——但数据安全。这是一个典型的"宁可恢复慢，不可丢数据"的取舍。

第三组取舍是"持锁刷盘 vs 锁外刷盘"。`syncBeforeRollGeneration()` 和 `trimUnreferencedReaders()` 都刻意把 `sync()` 放在写锁外，注释明确说"减少持锁时间，因为阻塞所有线程"。代价是需要处理"同步期间状态变化"的竞态——所以拿到写锁后要重新检查 `closed.get()` 和 `minReferencedGen`。用额外的检查换更高的并发度。

第四组取舍是"删文件立即同步 vs 批量"。每删一个旧 translog 都 `current.sync()`，保证"最多一个未引用代"的中间态可恢复；代价是多次 fsync。`recoverFromFiles` 专门允许"检查点已同步但文件还在"的情况，让这种保守策略不会引入恢复失败。

## 边界与常见误解

- **以为 flush 等于 refresh**：完全不同。refresh 只换 reader 让数据可见，不写提交点、不清 translog；flush 才把段提交到磁盘并回收旧日志。两者在 `InternalEngine` 里是独立方法。

- **以为每次 flush 都会写新提交点**：不会。四个条件都不成立（无未提交变更、非强制、未达阈值、checkpoint 不陈旧）时，flush 直接返回，什么也不写。

- **以为轮转 translog 就是提交**：不是。`rollGeneration` 的注释明确写"does not commit the translog"——它只换文件，提交点由 Lucene 的 `commit()` 写。

- **以为挂起 translog 恢复时还能 flush**：不能。`ensureCanFlush()` 在 `pendingTranslogRecovery=true` 时抛 `IllegalStateException`，防止"flush 成功但恢复失败"丢文档。

- **以为 `force=true` 可以不等待**：不行。`force && waitIfOngoing=false` 直接抛参数异常——强制 flush 必须等到拿到 `flushLock`。

- **以为删除旧 translog 是"提交后无条件删"**：不是。删除由 `TranslogDeletionPolicy` 算出的 `getMinReferencedGen()` 决定，仍被提交点或保留策略引用的代不会被删。

- **以为 flush 失败一定让引擎失败**：不一定。`maybeFailEngine("flush", ex)` 才决定是否失败；参数错、状态不允许这类异常不会走到这里，只有提交过程中的 IO 失败才会。

- **以为提交检查点就是活检查点**：不是。轮转时 `copyCheckpointTo` 把活检查点冻结成一代一份的提交检查点，供特定提交点引用；活检查点随每次 sync 前进。恢复用的是冻结副本，保证边界稳定。

- **以为 checkpoint 陈旧不会触发 flush**：会。即使没有未提交文档，只要当前 checkpoint 大于提交点里记的值，第四个条件就成立，flush 会专门把水位更新进去——这是为了加快未来恢复，不是为了固化新数据。

## 源码落点

- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`flush` 四条件判断、`commitIndexWriter` 的 userData、`flushLock` 协调与失败处理。
- `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java`：`ensureCanFlush`、`rollTranslogGeneration`、`trimUnreferencedReaders` 的协调。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`rollGeneration`、`syncBeforeRollGeneration`、`deleteReaderFiles` 的文件操作。
- `server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java`：`onCommit` / `indexOfKeptCommits` / `updateRetentionPolicy` 决定哪些提交与 translog 代可回收。
- `server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java`：flush 失败的专用异常。

## 参考

- [OpenSearch 官方文档：Flush 与 translog](https://docs.opensearch.org/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene：IndexWriter.commit 与提交点](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

flush 是 OpenSearch 把"近实时"的临时状态转成"可持久恢复"的稳定状态的关口，和主核 `engine/db/` 的 WAL checkpoint 形成直接对照。主核的 WAL 检查点把页缓存里的脏页刷盘、推进 checkpoints、回收 WAL 段，OpenSearch 的 flush 把内存段写成 Lucene 提交点、推进 seqno 水位、回收 translog 代——两者解决的是同一个问题："崩溃后要重放多少日志"。区别在于粒度：主核按页刷盘、WAL 按字节偏移回收；OpenSearch 按不可变段提交、translog 按整代文件回收。对 AI 向量检索来说，flush 决定了"向量索引的持久化边界"——未 flush 的向量只在内存 buffer 与 translog 里，一旦节点丢失且无副本，就要靠重放恢复；而 flush 之后向量进入段文件，成为可搜索快照的一部分。理解"先轮转再提交"的顺序与提交点里的 seqno 水位，才能解释为什么向量写在了 flush 前、重启后仍能恢复，以及为什么恢复时间与未 flush 的增量成正比。
