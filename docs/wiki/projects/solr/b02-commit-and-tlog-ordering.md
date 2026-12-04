---
project: solr
feature: commit-and-tlog-ordering
title: 提交语义与 tlog 写入顺序
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java
    symbols: [DirectUpdateHandler2, addDoc, addDoc0, doNormalUpdate, commit, shouldCommit, rollback]
  - path: solr/core/src/java/org/apache/solr/update/UpdateHandler.java
    symbols: [UpdateHandler, addDoc, commit]
  - path: solr/core/src/java/org/apache/solr/update/CommitTracker.java
    symbols: [CommitTracker, DOC_COMMIT_DELAY_MS, addedDocument]
  - path: solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java
    symbols: [CommitUpdateCommand, prepareCommit, openSearcher]
  - path: solr/core/src/java/org/apache/solr/update/UpdateLog.java
    symbols: [UpdateLog, bufferUpdates, applyBufferedUpdates, getRecentUpdates, getDBQNewer]
  - path: solr/core/src/java/org/apache/solr/update/TransactionLog.java
    symbols: [TransactionLog, write, lookup, getLogSize]
---
## 一句话职责

`DirectUpdateHandler2` 把每条 add/delete 先写进 Lucene 的 IndexWriter、再追加到事务日志 tlog，然后用「硬提交 / 软提交 / 自动提交」三档开关分别控制「耐久」与「可见」——写进去不等于看得见，看得见不等于落了盘。

## 机制是什么

三个提交档位由 `CommitUpdateCommand` 上的布尔量表达。字段是 `openSearcher`（默认 true）、`waitSearcher`（默认 true）、`softCommit`（默认 false）、`prepareCommit`（默认 false）、`expungeDeletes`（默认 false）。类头注释还列出三种组合的语义差别，本质是「要不要顺带开新 searcher」与「要不要等它开完」。

`DirectUpdateHandler2` 持两个 `CommitTracker`：一个 `"Hard"`、一个 `"Soft"`。构造处从 `updateHandlerInfo` 读三组上限：`docsUpperBound`、`timeUpperBound`、`fileSizeUpperBound`，软提交的 size 参数固定传 `NO_FILE_SIZE_UPPER_BOUND_PLACEHOLDER`（值是 -1，即不按大小触发）。`commitWithinSoftCommit` 是另一个开关：`commitWithin` 参数打到软提交还是硬提交。

`CommitTracker` 里三个常量值得记：`DOC_COMMIT_DELAY_MS = 1`、`SIZE_COMMIT_DELAY_MS = 1`、`WAIT_SEARCHER = true`。前者表示「按文档数触发时只延迟 1ms」，因为触发点已经在该提交的时候；`WAIT_SEARCHER` 恒真意味着自动提交默认等到新 searcher 注册完毕才返回。

`UpdateLog` 是 tlog 的门面，`TransactionLog` 才是文件。`UpdateLog` 的常量组把「日志里有什么」写得很细：`TLOG_NAME = "tlog"`、`BUFFER_TLOG_NAME = "buffer.tlog"`、`LOG_FILENAME_PATTERN = "%s.%019d"`；`State` 枚举有 `REPLAYING(0)`、`BUFFERING(1)`、`APPLYING_BUFFERED(2)`、`ACTIVE(3)`，注释特意提醒 "when adding new states make sure to keep existing numbers, because external metrics monitoring may depend on these values being stable" —— **枚举序号是外部契约**。操作码是位常量：`ADD = 0x01`、`DELETE = 0x02`、`DELETE_BY_QUERY = 0x03`、`COMMIT = 0x04`、`UPDATE_INPLACE = 0x08`，配 `OPERATION_MASK = 0x0f` 取低四位。记录内部按下标布局：`FLAGS_IDX = 0`、`VERSION_IDX = 1`、`PREV_POINTER_IDX = 2`，`PREV_POINTER_IDX` 的注释说明它只在 `UPDATE_INPLACE` 时才有意义。

`TransactionLog` 则是一个带头部的追加文件。`writeLogHeader` 在 `pos == 0` 时写入一个 `LinkedHashMap`，第一个键是 `header.put("SOLR_TLOG", 1);`，注释写 "a magic string + version number"，第二个键是 `globalStringList`（全局字符串表，用于压缩重复字段名）；`endRecord(startRecordPosition)` 在记录末尾回填一个 `int` 长度：`fos.writeInt((int) (fos.size() - startRecordPosition));` 并把 `numRecords` 加一。所以每条记录都是「内容 + 尾部长度」，反查可以从尾往前跳。`checkWriteHeader` 里那段注释解释了为什么可以先无锁判断：`fos.size()` 不可能在真为 0 时返回假非零，只有 `rollback()` 能把它归零，而 `rollback` 会阻塞更新。

`TransactionLog.lookup(pos)` 按偏移反查，`getLogSize()` 读文件长度，`incref` / `decref` 是给引用计数用的——因为清理旧 tlog 必须等没人读它。

## 怎么实现的

写入路径。`addDoc(cmd)` 只是异常装饰器：它按异常类型把 `AlreadyClosedException`、`IllegalArgumentException`（其中特别区分 `BytesRefHash.MaxBytesLengthExceededException`，提示「Perhaps the document has an indexed string field (solr.StrField) which is too large」）、以及一般 `RuntimeException` 翻成带文档 id 的 `SolrException`，真正逻辑在 `addDoc0`。

`addDoc0` 先累加三个计数器（`addCommands`、`addCommandsCumulative`、`submittedAdds`），然后三选一：若命令带 `IGNORE_INDEXWRITER` 标记就只 `ulog.add(cmd)` 直接返回 1；若 `cmd.overwrite` 为真则先查 `ulog.getDBQNewer(cmd.version)` 看有没有比自己更新的 delete-by-query，有就走 `addAndDelete`（在 update 锁内先写文档再按 DBQ 顺序删），否则走 `doNormalUpdate`；若不允许覆盖就走 `allowDuplicateUpdate`。最后按 `commitWithinSoftCommit` 决定把 `commitWithin` 交给哪个 tracker。

`doNormalUpdate` 的注释是整页的要点：「Add to the transaction log *after* successfully adding to the index, if there was no error. This ordering ensures that if we log it, it's definitely been added to the index. This also ensures that if a commit sneaks in-between, that we know everything in a particular log version was definitely committed.」**先索引后日志**，方向与多数 WAL 相反。

提交路径。`commit(cmd)` 先处理 `prepareCommit` 这个特殊档（直接调 `prepareCommit(cmd)` 返回）。然后若非软提交就 `solrCoreState.getCommitLock().lock()` —— **硬提交之间互斥，软提交不受这把锁约束**。接着按「强度」取消待定的自动提交：`cmd.openSearcher` 为真时取消挂起的软提交；非软提交且（`openSearcher` 为真或硬提交 tracker 的 openSearcher 为假）时取消挂起的硬提交。取 writer 后：`optimize` 走 `forceMerge(maxOptimizeSegments)`，`expungeDeletes` 走 `forceMergeDeletes()`；非软提交时先进 `synchronized (solrCoreState.getUpdateLock())` 调 `ulog.preCommit(cmd)`，再 `shouldCommit(cmd, writer)` 判「有没有未提交变更」，有才 `writer.commit()`，然后 `numDocsPending.reset()` 与 `callPostCommitCallbacks()`。

可见性路径。软提交走 `ulog.preSoftCommit` → `core.getSearcher(true, false, waitSearcher, true)` → `ulog.postSoftCommit`，注意第四个参数 `updateHandlerReopens` 是 true（用 UpdateHandler 重开，让 RTG 语义正确）。硬提交在 `cmd.openSearcher` 为真时同样走 `core.getSearcher(...)`，为假但又不是关闭场景时改调 `core.openNewSearcher(true, true)` 再 `decref()`——注释说明这是「force open a new realtime searcher so realtime-get and versioning code can see the latest」。所以**即使不开搜索可见，实时读也能看到最新**。

## 关键取舍

**源码事实：** `doNormalUpdate` 的注释明确写 tlog 写在索引之后，理由是「if we log it, it's definitely been added to the index」；`commit` 里硬提交才 `getCommitLock().lock()`，软提交跳过；`shouldCommit` 的实现是 `writer.hasUncommittedChanges() || (cmd.commitData != null && !cmd.commitData.isEmpty())`；`CommitTracker.WAIT_SEARCHER = true`、`DOC_COMMIT_DELAY_MS = 1`、`SIZE_COMMIT_DELAY_MS = 1`；`_scheduleMaxDocsTriggeredCommitIfNeeded` 用 `docs == docsUpperBound + 1` 而不是 `>`，注释写 "so we only trigger once on the way up"；`rollback` 在 ZooKeeper 模式下直接抛 `UnsupportedOperationException("Rollback is currently not supported in SolrCloud mode. (SOLR-4895)")`。

**架构推论：** 「先索引后日志」牺牲了「日志先落盘」的经典保证，换来的是「日志里有的必然已索引」这条更强的推理，代价是崩溃窗口内的那条更新会丢日志而索引里已有——恢复时靠 peer-sync 版本比对而不是纯回放。

**架构推论：** 软提交不拿提交锁，是为了让 NRT 场景下的开 searcher 不被硬提交阻塞；代价是软提交与硬提交可能交错，因此顺序靠「取消待定提交」这套逻辑维持，而不是靠互斥。

**架构推论：** `docs == upperBound + 1` 这种写法把「只在上升沿触发一次」写成了整数相等，避免重复排提交；`WAIT_SEARCHER` 恒真则把「自动提交何时算完成」定成「新快照可用」，代价是提交线程可能被预热拖住。

**架构推论：** tlog 的 `State` 枚举被外部监控依赖序号，于是「加状态」变成「只能在尾部追加」，这是一条用注释维持的向后兼容约定；agent 对外暴露的枚举、错误码同样应把序号当契约，否则升级即破坏。

**架构推论：** 每条记录尾部写长度、头部写字符串表，让日志既能顺序读也能反向跳，代价是写入端多一次回填 `int`；这类「为读优化、让写多付一点」的取舍在恢复路径上尤其划算，因为恢复时读的次数远多于写。

**架构推论：** `prepareCommit` 单独成档而不复用软/硬提交，说明作者把「两阶段提交」视为独立语义而不是某种提交的变体；它存在的前提是外部协作者能理解「已准备但未提交」这个中间态，否则这个档位没有意义。

**架构推论：** `addDoc0` 把三种情形（不落索引只记日志 / 覆盖写 / 允许重复写）压在一个方法里，并用 `UpdateCommand.IGNORE_INDEXWRITER`、`IGNORE_AUTOCOMMIT` 两个标志位控制旁路。标志位的好处是不用改方法签名就能让调用方跳过部分语义，坏处是「这个命令最终会做什么」只能靠读 `addDoc0` 全部分支才能确定——**用位标志换接口稳定，代价是可读性**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 是先在 `src/wal/wal.c` 落日志、再由 `src/wal/recovery.c` 前滚重放，崩溃恢复有一条确定的「重放到一致」路径，并且 `WAL_ABORT` 与 `WAL_ABORT_DONE` 显式区分了中断态；Solr 的 tlog 只能前滚补洞，**没有「回滚到某个一致点」的机制，`rollback` 在云模式下甚至直接禁用**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `addDoc` | 写入的异常装饰层，翻成带 id 的错误 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `addDoc0` | 按 overwrite / IGNORE_INDEXWRITER 分派 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `doNormalUpdate` | 先写索引再写 tlog 的那段 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `commit` | 硬/软提交的主干，含取消待定提交 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `shouldCommit` | 无变更就不真提交 |
| `solr/core/src/java/org/apache/solr/update/DirectUpdateHandler2.java` | `rollback` | 云模式下显式不支持 |
| `solr/core/src/java/org/apache/solr/update/UpdateHandler.java` | `UpdateHandler` | 五个抽象命令方法组成的契约面 |
| `solr/core/src/java/org/apache/solr/update/CommitTracker.java` | `CommitTracker` | 按 docs/time/size 三档排自动提交 |
| `solr/core/src/java/org/apache/solr/update/CommitTracker.java` | `DOC_COMMIT_DELAY_MS` | 文档数触发后的调度延迟，1ms |
| `solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java` | `CommitUpdateCommand` | 提交命令的四组布尔开关 |
| `solr/core/src/java/org/apache/solr/update/CommitUpdateCommand.java` | `prepareCommit` | 两阶段提交的第一阶段 |
| `solr/core/src/java/org/apache/solr/update/UpdateLog.java` | `bufferUpdates` | 恢复期把新更新转入缓冲 |
| `solr/core/src/java/org/apache/solr/update/UpdateLog.java` | `applyBufferedUpdates` | 缓冲回放，返回恢复进度 |
| `solr/core/src/java/org/apache/solr/update/TransactionLog.java` | `write` / `lookup` | 追加一条记录 / 按偏移反查 |

## 参考

- [Solr 提交与近实时搜索](https://solr.apache.org/guide/solr/latest/indexing-guide/indexing-with-update-handlers.html)
- [Solr 更新日志与副本恢复](https://solr.apache.org/guide/solr/latest/deployment-guide/real-time-get.html)
- [Lucene IndexWriter commit 语义](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/IndexWriter.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边写路径是「写 WAL → 改页 → 提交事务」，日志先行；这边是「写索引 → 写 tlog」，日志后行。两者都在解决「崩溃后怎么知道哪些已生效」，但主核靠重放日志，Solr 靠日志与索引的包含关系加对端同步。

**其一，可见性与耐久性必须分开。** 软提交只让新 searcher 看见数据，硬提交才 `writer.commit()`。agent 的记忆写入同样该区分「立刻可检索」与「已持久化」，否则要么每次都 fsync 慢，要么重启丢数据。

**其二，把不变量写成可推理的注释。** `doNormalUpdate` 那句「if we log it, it's definitely been added to the index」把顺序理由写清楚，后来的人才敢改。agent 代码里凡是「必须这个顺序」的地方，都该在注释里写清反例。

**其三，触发条件用上升沿。** `docs == upperBound + 1` 让「只在刚超过时触发一次」变成整数相等判断，天然幂等。agent 的阈值告警也该考虑重入，别每来一条就发一次。

**其四，不支持的能力要显式拒绝。** `rollback` 在云模式抛 `UnsupportedOperationException` 并附 issue 号。agent 的工具集里那些「在当前模式下做不了」的动作，应明确报错而不是静默降级。

**其五，缓冲是恢复的标准手法。** `bufferUpdates` / `applyBufferedUpdates` 让副本在同步期间不丢新写入。agent 在做长任务（重建索引、迁移）时也该有 buffer + replay 两阶段，而不是拒绝服务。

**而有一处主核明显更强：** 主核的 WAL 带 `before` 镜像与显式中止标记（`WAL_ABORT` / `WAL_ABORT_DONE`），能区分「提交到一半崩了」；Solr 的 tlog 没有中止记录，只能靠版本号比对推断，**恢复语义比主核粗一档**。
