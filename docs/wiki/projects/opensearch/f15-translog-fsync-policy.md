---
project: opensearch
feature: translog-fsync-policy
title: Translog 的 fsync 策略：durability 与 sync_interval 的取舍
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Durability, ASYNC, REQUEST, sync, syncNeeded]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_DURABILITY_SETTING, INDEX_TRANSLOG_SYNC_INTERVAL_SETTING, getTranslogDurability, getTranslogSyncInterval]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, add, sync, syncUpTo, syncNeeded, forceWriteThreshold, nonFsyncedSequenceNumbers]
  - path: server/src/main/java/org/opensearch/index/IndexService.java
    symbols: [updateFsyncTaskIfNecessary, AsyncTranslogFSync, maybeFSyncTranslogs]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [sync, maybeSync, isSyncNeeded, getTranslogDurability]
  - path: server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java
    symbols: [sync]
---

# Translog 的 fsync 策略：durability 与 sync_interval 的取舍

## 先讲个场景

一次 bulk 请求带着几百条文档写进分片，返回的条目看起来都成功了。但"成功"到底意味着什么？如果这台机器此刻断电，这些文档还在不在？答案取决于一个看起来很朴素的设置：`index.translog.durability`。设置成 `REQUEST`，每个高层请求（bulk、index、delete）在回 ACK 之前都会把 translog 刷到磁盘并 fsync，所以只要客户端收到成功响应，数据就已经落盘——代价是每次请求都要付一次 fsync 的磁盘同步开销，吞吐被文件系统拖住。设置成 `ASYNC`，写入只进内存缓冲，由一个后台任务按 `index.translog.sync_interval`（默认 5 秒）定期 fsync，吞吐高得多，但窗口期内断电就会丢掉最近几秒的写。

这就是这一页要讲的核心取舍：fsync 频率与安全边界直接挂钩。理解它的关键不是记住两个设置名，而是看清一条完整的落盘链——从 `TranslogWriter.add` 把字节塞进内存缓冲，到 `syncUpTo` 把缓冲刷进文件通道并调 `channel.force(false)`，再到 checkpoint 写盘、序号回执，最后到 REQUEST 模式下 ACK 前等待 sync 完成。每一步都有明确的责任人，也有明确的失败窗口。

<figure class="wiki-viz" data-viz="os-fsync-freq-curve" data-kind="curve-plot" data-title="fsync 频率与写入吞吐、数据安全的关系"></figure>

## 一句话职责

在每次请求落盘（REQUEST）与按固定间隔后台落盘（ASYNC）之间择一，决定写操作的持久化边界与 ACK 时机。

## 机制是什么

OpenSearch 把 fsync 策略建模成一个可动态更新的枚举 `Translog.Durability`，定义在 `Translog` 类里，只有两个值：`REQUEST`（每个高层请求同步一次 translog）与 `ASYNC`（按时间间隔同步）。设置 `INDEX_TRANSLOG_DURABILITY_SETTING` 的默认值是 `REQUEST`，带 `Property.Dynamic` 与 `Property.IndexScope`，意味着可以在索引创建后热更新。另一个设置 `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` 默认 5 秒，最小 100 毫秒，同样动态——它只在 ASYNC 模式下生效。

两种模式的分野体现在三个层面。第一层是后台任务：`IndexService.updateFsyncTaskIfNecessary` 在 durability 切成 REQUEST 时关闭并清空 `fsyncTask`，在 ASYNC 时创建或更新 `AsyncTranslogFSync`。后者继承 `BaseAsyncTask`，跑在 `ThreadPool.Names.FLUSH` 线程池上，按 `getTranslogSyncInterval()` 的间隔周期性触发 `maybeFSyncTranslogs()`。第二层是 ACK 路径：`TransportWriteAction` 在主分片写完后根据 `sync` 标志决定要不要调 `indexShard.sync(location, listener)` 并等待回执——这是 REQUEST 模式"ACK 前必 fsync"的实现点。第三层是 writer 内部：`TranslogWriter.add` 无论哪种模式都先把操作写进内存 `buffer`，累计到 `forceWriteThreshold` 才主动刷盘（但刷盘不等于 fsync），真正的 fsync 只在 `syncUpTo` 里发生。

这里要分清三个容易混的动作：**写缓冲**（`add` 把字节放进 `ReleasableBytesStreamOutput`）、**刷盘**（`writeBufferedOps` → `writeAndReleaseOps` 把缓冲写进 FileChannel）、**fsync**（`channel.force(false)` 把文件元数据与数据真正同步到磁盘）。REQUEST 模式在 ACK 前把三者都走完；ASYNC 模式通常只做前两步，第三步交给定时任务的 `syncUpTo`。`syncNeeded()` 用三个条件判断是否真的需要同步：当前偏移与上次同步 checkpoint 的偏移不一致、global checkpoint 变了、或最小 translog 代变了。

<figure class="wiki-viz" data-viz="os-fsync-durability-flow" data-kind="flow-chart" data-title="不同 durability 配置的落盘分支"></figure>

## 数据结构长什么样

| 字段 / 设置 | 类型 / 默认 | 作用 |
|---|---|---|
| `Durability` | 枚举：ASYNC / REQUEST | 决定同步时机；REQUEST 每次请求同步，ASYNC 按间隔同步 |
| `INDEX_TRANSLOG_DURABILITY_SETTING` | `index.translog.durability`，默认 REQUEST | 动态、索引级；切换时触发 `updateFsyncTaskIfNecessary` |
| `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` | `index.translog.sync_interval`，默认 5s，最小 100ms | 动态；只在 ASYNC 下被 `AsyncTranslogFSync` 使用 |
| `buffer` | `ReleasableBytesStreamOutput` | 写缓冲；`add` 把操作字节追加到这里 |
| `bufferedBytes` / `forceWriteThreshold` | long / int | 缓冲字节数超过阈值就主动 `writeBufferedOps` 刷盘 |
| `nonFsyncedSequenceNumbers` | `List<Long>` | 记录尚未 fsync 的序号；sync 完成后逐条回执 |
| `lastSyncedCheckpoint` | `Checkpoint` | 上次同步的偏移、global checkpoint、最小 translog 代，供 `syncNeeded` 比对 |
| `syncLock` | Object | 串行化并发同步，保证同一时刻只有一个 `syncUpTo` 在跑 |
| `translogSyncProcessor` | `AsyncIOProcessor<Translog.Location>` | 异步合并同一批写请求的 location，按最大 location 一次性 sync |

`Durability` 的定义里带着清晰的注释：ASYNC 是"translogs are synced based on a time interval"，REQUEST 是"translogs are synced for each high level request (bulk, index, delete)"。这两个句子就是理解整条链的路标。`lastSyncedCheckpoint` 是同步状态的锚点——`syncNeeded()` 只比对三个容易变的字段，不比对整个 checkpoint 对象，这让"是否要 fsync"的判断非常便宜。

`translogSyncProcessor` 是 `IndexShard` 里的一台 `AsyncIOProcessor<Translog.Location>`，由 `createTranslogSyncProcessor` 构造。多个并发写请求各自产生一个 location，`BulkPrimaryExecutionContext.mergeLocationToSync` 把它们折叠成"最大的那个 location"，`TransportWriteAction` 再把这个 location 连同回调塞进处理器。处理器按 location 归入批次，一批只做一次 sync，然后唤醒这一批所有等待的 listener——这就是 REQUEST 模式下 fsync 仍能被批量摊薄的原因。

### checkpoint 是恢复的锚点

每次同步写下的 `checkpoint` 记录着 `offset`（当前写到哪）、`numOps`（操作数）、`generation`（代）、`minSeqNo`/`maxSeqNo`（序号区间）、`globalCheckpoint`、`minTranslogGeneration` 与 `trimmedAboveSeqNo`。`syncNeeded()` 只盯住其中三个会频繁变的——偏移、global checkpoint、最小 translog 代——只要三者都没动，就跳过这次 fsync。这解释了为什么 ASYNC 定时器每 5 秒跑一次却不会每次都真的写盘：没有新写时 `syncNeeded()` 为假，`syncUpTo` 直接返回 false。反过来，只要三者之一变了（比如一批新写把偏移推前），下一次定时器或下一次 REQUEST ACK 就会触发同步。checkpoint 同时承担两件事：它既是"哪些写已经安全"的凭据（恢复时从它的 offset 往后读就是未落盘的部分），也是删除策略判断 translog 代能否回收的输入——写侧和清理侧共用同一份同步状态，避免了两套账本不一致。

### 三个动作的边界要分清

写缓冲、刷盘、fsync 三者各由不同代码负责，混淆它们就会算错数据安全边界。`add` 只写 `ReleasableBytesStreamOutput` 这块内存缓冲；`writeBufferedOps` 把缓冲交给 `writeAndReleaseOps` 写进 `FileChannel`，数据进入操作系统页缓存，但此时 `channel.force(false)` 还没调用，突然断电页缓存里的内容会丢；只有 `syncUpTo` 里那句 `channel.force(false)` 配合随后的 `writeCheckpoint`，才算把数据真正钉在盘上。远端 translog 是这个模型的例外：`remoteTranslogEnabled` 为真时跳过本地 force，靠对象上传作为持久化点。理解这三个边界，才能判断"某个写到底安全了没有"。

<figure class="wiki-viz" data-viz="os-fsync-window-diff" data-kind="state-diff" data-title="同步与异步 fsync 的失败窗口"></figure>

## 怎么实现的

### 写缓冲与阈值刷盘

`TranslogWriter.add(data, seqNo)` 是每次写操作的入口。它先看 `bufferedBytesBeforeAdd` 是否已经达到 `forceWriteThreshold`，达到了就先调 `writeBufferedOps(Long.MAX_VALUE, ...)` 把旧缓冲刷出去；第二个参数是 `bufferedBytesBeforeAdd >= forceWriteThreshold * 4`，即当积压超过阈值四倍时用 `writeLock.acquire()` 阻塞等待现有 writer 完成，否则用 `tryAcquire()` 非阻塞尝试。接着在 `synchronized(this)` 里分配偏移、累加 `totalOffset`、把字节写进 `buffer`、更新 min/maxSeqNo、把 seqNo 加进 `nonFsyncedSequenceNumbers`，最后返回一个 `Location(generation, offset, data.length())`。注意这一步只写内存，不碰磁盘——这也是 ASYNC 模式能提供高吞吐的根本原因。

### syncUpTo 的四段式同步

`sync()` 只是 `syncUpTo(Long.MAX_VALUE)` 的薄封装。真正的工作在 `syncUpTo(offset)`：先用 `lastSyncedCheckpoint.offset < offset && syncNeeded()` 做外层判断，再拿 `syncLock` 后做同样一次双重检查（double-checked locking，避免并发线程重复 fsync）。进锁后拿 `writeLock`，在 `synchronized(this)` 里生成 `checkpointToSync`、`pollOpsToWrite()` 取出缓冲、`flushedSequenceNumbers = nonFsyncedSequenceNumbers` 并把列表换成新的空表。然后在 `writeLock` 内调 `writeAndReleaseOps(toWrite)` 把字节写进 FileChannel。关键点来了：真正的 `channel.force(false)` 被特意放在 `writeLock` 之外，这样 fsync 这几十毫秒里写线程仍可继续往缓冲追加——注释写得很直白："now do the actual fsync outside of the synchronized block such that we can continue writing to the buffer etc."

### checkpoint 与序号回执

fsync 之后紧接着 `writeCheckpoint(checkpointChannel, checkpointPath, checkpointToSync, remoteTranslogEnabled)`，把这次同步对应的 checkpoint 落盘。这里有一个远端存储分支：`if (!Boolean.TRUE.equals(remoteTranslogEnabled))` 才执行本地 `channel.force(false)`——远端 translog 的持久化点是上传对象，不是本地 fsync。两步都成功后，逐条 `flushedSequenceNumbers.forEach(persistedSequenceNumberConsumer::accept)` 发出持久化回执，最后更新 `lastSyncedCheckpoint = checkpointToSync`。任何一步抛异常都会走 `closeWithTragicEvent` ——同步失败不是"重试一下"，而是把这个 writer 判死、以 tragic event 关闭。

### 后台定时 fsync（ASYNC）

ASYNC 模式的定时链是这样的：`IndexService.updateFsyncTaskIfNecessary` 发现 durability 不是 REQUEST 就建 `AsyncTranslogFSync`，它的 `runInternal()` 调 `maybeFSyncTranslogs()`。后者遍历所有分片，只处理 `shard.isSyncNeeded()` 为真的：`shard.sync()` → `getIndexer().translogManager().syncTranslog()` → 最终落到 `TranslogWriter.syncUpTo`。间隔由 `getTranslogSyncInterval()` 读出来，`updateIfNeeded()` 让动态改间隔立即生效。所以 ASYNC 模式下，从一次写成功到真正落盘，最长要等一个 sync_interval——这就是它的数据安全窗口。

### ACK 前的 location 同步（REQUEST）

REQUEST 模式没有后台任务（`fsyncTask` 被关掉），它的 fsync 挂在写请求链上。主分片写完后，`BulkPrimaryExecutionContext` 把本次请求涉及的所有 location 折叠成最大的一个（`mergeLocationToSync`），`TransportShardBulkAction.finishRequest` 把这个 location 交给 `WritePrimaryResult`。在 `TransportWriteAction` 里，若 `sync` 标志为真，就调 `indexShard.sync(location, listener)`——它把 location 和回调塞进 `translogSyncProcessor`。处理器把同批 location 合并，执行一次 syncUpTo 到最大 location，再逐个唤醒 listener。只有这个回调返回，写请求才给用户回 ACK。这条链保证了 REQUEST 模式下"ACK 即落盘"。

### 动态切换的一致性

durability 与 sync_interval 都是动态设置，切换时有两处需要同步。`IndexSettings` 用 `addSettingsUpdateConsumer` 把变更接到 `setTranslogDurability` 与 `setTranslogSyncInterval`；`IndexService.updateFsyncTaskIfNecessary` 则根据新的 durability 决定开/关/更新后台任务。一个细节是 `IndexShard.maybeSyncGlobalCheckpoint`：ASYNC 模式下 local checkpoint 只在 fsync 时推进，可能落后，所以它会在 asyncDurability 且 global checkpoint 落后时额外触发一次 global checkpoint 同步，避免副本永远追不上。分片交接（relocate）时，`IndexShard` 还会强制做一次 blocking sync——注释明确写：即使 REQUEST durability，最新已 ACK 的操作可能还在缓冲上传路径里，交接前不同步就会静默丢失。

### 失败窗口的两种形状

REQUEST 的失败窗口是"ACK 之前"：数据在内存缓冲、还没 fsync 就断电，请求本来也不会收到成功回执，用户知道这次写没成功。ASYNC 的失败窗口是"ACK 之后、下次 sync 之前"：用户已经收到成功，但数据还在页缓存里，断电会丢——这正是两种模式最本质的差别。二者共享同一个失败处理策略：`channel.force`、`writeAndReleaseOps`、`writeCheckpoint` 任一异常都触发 `closeWithTragicEvent`，writer 进入 tragic 状态并被关闭，而不是带病继续服务。

## 一次操作里数据怎么变

以 REQUEST 模式下一批 3 条写为例。起点：`buffer` 为空，`totalOffset=1000`，`lastSyncedCheckpoint.offset=1000`，`nonFsyncedSequenceNumbers=[]`。第 1 条 `add`：draw 缓冲无处可刷（`bufferedBytes < forceWriteThreshold`），分配偏移 1000、`totalOffset` 变 1008、字节进缓冲、seqNo=101 进未同步列表，返回 `Location(g=5, offset=1000, len=8)`。第 2、3 条类似，`totalOffset` 涨到 1024，列表变成 `[101,102,103]`。此时三条都只在内存，磁盘上的 checkpoint 仍停在 1000。

请求收尾时，`mergeLocationToSync` 折叠出最大 location（offset=1016 那条），塞进 `translogSyncProcessor`。处理器触发 `syncUpTo(Long.MAX_VALUE)`：`syncNeeded()` 发现 `totalOffset(1024) != lastSyncedCheckpoint.offset(1000)`，进锁；`pollOpsToWrite()` 把 24 字节缓冲取走、`flushedSequenceNumbers` 变成 `[101,102,103]` 且未同步列表清空；`writeAndReleaseOps` 把 24 字节写进 FileChannel；退出 writeLock 后 `channel.force(false)` 真正落盘；`writeCheckpoint` 写入 offset=1024 的 checkpoint；三条序号逐条回执；`lastSyncedCheckpoint` 更新到 1024。回调唤醒 listener，用户收到 ACK。此刻即使立刻断电，这三条也能从 translog 恢复。

换成 ASYNC 模式，前三步完全一样——`add` 照常写缓冲，请求照常返回成功——但收尾时不会走 location sync。数据停在"缓冲里、未 fsync"的状态，直到 `AsyncTranslogFSync` 的下一次 `runInternal` 触发同一套 `syncUpTo`。如果在这 5 秒内断电，`lastSyncedCheckpoint` 仍是 1000，恢复时只能读到偏移 1000 之前的写，三条新文档丢失，而用户此前已经收到了成功。这就是同一套 writer 代码在两种 durability 下产生的两种数据边界。

再补一个阈值提前刷盘的中途态：假如第 2 条写完后 `bufferedBytes` 已经越过 `forceWriteThreshold`，下一次 `add`（第 3 条）进来时会先触发一次 `writeBufferedOps`——它把前两条的字节写进 FileChannel、进入页缓存，但**没有** fsync，checkpoint 也还没更新。此刻前两条数据"在盘上但未持久化"，第 3 条仍在内存缓冲。如果紧接着断电，恢复侧按 checkpoint.offset=1000 判断，两条都读不回来——哪怕它们已经通过了 writeBufferedOps。这个中途态再次印证：只有 `channel.force` 加 checkpoint 落盘才算安全边界，刷盘本身不算。

最后看序号回执的收尾：`flushedSequenceNumbers` 在同步开始时把 `nonFsyncedSequenceNumbers` 整个换走，写线程随后产生的序号落到一张全新的列表里，和这次 fsync 解耦。等到 `channel.force` 与 checkpoint 写盘都成功，才逐条 `persistedSequenceNumberConsumer.accept`。这意味着"正在 fsync 的这一批"和"fsync 期间新写入的下一批"互不干扰——新写入不会等这次同步结束，也不会错误地搭上这次回执。

## 关键取舍

第一组也是最主要的一组：吞吐 vs 持久性。REQUEST 每次请求一次 fsync，数据安全最强，但 fsync 是同步磁盘操作，高并发小写入场景下吞吐受限于磁盘 IOPS。ASYNC 把 fsync 摊到固定间隔，吞吐显著提高，代价是最多一个 sync_interval 的数据暴露在丢盘风险里。这个取舍没有"正确答案"，取决于业务对"ACK 之后丢数据"的容忍度。

第二组是 fsync 粒度与批量摊薄。看似 REQUEST 是"每请求一次 fsync"，但 `translogSyncProcessor` 会把并发请求的 location 合并，一批只 sync 一次。这让 REQUEST 在高并发下不至于退化成"每请求强制一次同步磁盘"。反过来说，ASYNC 的定时同步同样受益于 `syncNeeded()` 的去重——没有新写时不 fsync，写满了阈值则提前 `writeBufferedOps`。

第三组是 fsync 与持续写入的锁竞争。`syncUpTo` 特意把 `channel.force(false)` 放在 `writeLock` 外，让 fsync 期间写线程还能追加缓冲；这是用"同步时刻的短暂不一致"换"不阻塞所有写"。同时 `add` 用 `forceWriteThreshold * 4` 作为阻塞线：积压太深时才用阻塞 acquire 施加背压，平时非阻塞。

## 边界与常见误解

- **以为 `index.translog.durability=REQUEST` 就等于"每条文档单独 fsync"**：其实同步粒度是"高层请求"，bulk 里几百条文档共享一次 location sync。`translogSyncProcessor` 还会把并发请求的 location 折叠成一批，一批一次 fsync——所以它是"每请求边界"，不是"每文档边界"。

- **以为 ASYNC 模式下写缓冲满就自动 fsync 了**：`writeBufferedOps` 只是把缓冲写进 FileChannel（write），并没有调 `channel.force`。真正的 fsync 只在 `syncUpTo` 里发生。所以"刷盘了"不等于"持久化了"，这是两个动作。

- **以为 `sync_interval` 改小就能保证不丢数据**：它只在 ASYNC 模式下生效，而且再小也有窗口——最小只能设到 100 毫秒。要真正消除"ACK 后丢写"，必须用 REQUEST，或者依赖远端 translog 的上传持久化点。

- **以为 fsync 失败可以重试**：`syncUpTo` 里任何异常都走 `closeWithTragicEvent`，writer 被判死关闭，不会带病重试。这是刻意选择——一个无法保证持久化的 translog 继续服务比直接失败更危险。

- **以为远端 translog 也会走本地 `channel.force`**：代码明确跳过——`if (!Boolean.TRUE.equals(remoteTranslogEnabled))` 才 force。远端场景的持久化点是对象上传，本地 fsync 被有意省掉。

- **以为 ASYNC 模式下分片交接不设防**：分片 relocate 前 `IndexShard` 会强制做一次 blocking sync。注释专门解释：即使 REQUEST durability，最新已 ACK 的操作也可能还在缓冲上传路径里，交接前不 sync 就会在目标分片从远端恢复时静默丢失。所以交接是一次"无论哪种 durability 都补一刀"的安全闸门。

- **以为 `syncNeeded()` 每次都会真的 fsync**：定时器每 5 秒跑一次，但 `syncUpTo` 开头有双重检查，偏移、global checkpoint、最小 translog 代三者都没变就直接返回 false。所以"定时器触发"和"真的写盘"不是一回事，空闲索引上几乎不产生 fsync。

## 源码落点

- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`Durability` 枚举与 `sync`/`syncNeeded` 门面。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：durability 与 sync_interval 两个动态设置。
- `server/src/main/java/org/opensearch/index/translog/TranslogWriter.java`：`add`、`syncUpTo`、`syncNeeded`、`forceWriteThreshold` 与 `channel.force(false)`。
- `server/src/main/java/org/opensearch/index/IndexService.java`：`updateFsyncTaskIfNecessary`、`AsyncTranslogFSync`、`maybeFSyncTranslogs`。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`sync`、`maybeSync`、分片交接时的强制同步。
- `server/src/main/java/org/opensearch/action/support/replication/TransportWriteAction.java`：ACK 前的 location sync 回调。

## 参考

- [OpenSearch 官方文档：translog 设置](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

fsync 策略处于写入持久化链路的末端，决定"一次向量写什么时候算真正落盘"。对 AI 检索场景而言，批量向量入库通常采用 bulk 写入，durability 的选择直接影响"入库成功返回后向量是否保证不丢"——若业务把向量库当权威存储，应选 REQUEST；若向量可由源数据重建，ASYNC 的高吞吐更划算。它不改变向量索引结构或查询打分，只守住"写入不丢"这条底线。
