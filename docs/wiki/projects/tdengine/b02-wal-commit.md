---
project: tdengine
feature: wal-commit
title: WAL 顺序号与提交阶段
page_type: feature
schema_version: 1
refs:
  - path: source/libs/wal/src/walWrite.c
    symbols: [walAppendLog, walWriteImpl, walFsync, walCommit, walRollback]
  - path: source/libs/wal/src/walMeta.c
    symbols: [walGetLastVer, walGetCommittedVer, walGetAppliedVer, walSaveMeta, walCheckAndRepairMeta]
  - path: source/libs/wal/src/walTxn.c
    symbols: [walTxnWriteEntry, walTxnPreFsync, walTxnFilesRotate]
  - path: source/libs/wal/inc/walInt.h
    symbols: [SWalFileInfo, STxnPendingFile, SWalIdxEntry]
  - path: source/dnode/vnode/src/vnd/vnodeCommit.c
    symbols: [vnodePrepareCommit, vnodeCommitImpl, vnodeSyncCommit, vnodeAsyncCommit]
  - path: source/dnode/vnode/src/tsdb/tsdbCommit2.c
    symbols: [tsdbPreCommit, tsdbCommitBegin, tsdbCommitCommit, tsdbCommitAbort]
  - path: source/dnode/vnode/src/meta/metaCommit.c
    symbols: [metaBegin, metaCommit, metaFinishCommit, metaAbort]
---
## 一句话职责

WAL 层保证写入的**持久化顺序**：一条写入先落 WAL 拿到顺序号（version），再推进 TSDB 的提交版本，最后才可能对查询可见。它同时把一次提交在 meta、tsdb、内存缓存之间串起来。它不负责副本选举（那是 mnode 与 raft），也不负责文件合并（那是 STT merge）。

## 机制是什么

**WAL 有三个版本游标，不是两个。** `walGetLastVer` 是「最后一条写入 WAL 的 version」，`walGetCommittedVer` 是「最后一条已提交的 version」，`walGetAppliedVer` 是「最后一条已应用到 TSDB 的 version」。**三者的关系是 `lastVer >= committedVer >= appliedVer`** —— 它们之间的差分别对应两种「待处理」状态：`lastVer - committedVer` 是「已落日志但尚未确认提交」，`committedVer - appliedVer` 是「已提交但尚未写进数据文件」。

**「写日志」与「提交」是两个动作。** `walAppendLog` 只追加日志条目（拿到一个 version），`walCommit(pWal, ver)` 才把 `committedVer` 推进到 `ver`。**这个分离是必要的**：一批写入可能包含多条日志，只有整批都追加成功才提交，中途失败可以调用 `walRollback` 回滚到之前的版本。

**fsync 是延迟批量的。** `walFsync(pWal, forceFsync)` 里有个判断：`if (walGetLastFileCachedSize(pWal) > tsWalFsyncDataSizeLimit)` 才真正落盘 —— 也就是说小批量写入会先攒在缓存里，等累积到阈值或显式 `forceFsync` 才刷。**这是「用延迟换吞吐」的典型做法**，代价是崩溃时可能丢失阈值内的最后几条。

**日志文件按大小轮转。** `walTxnFilesRotate` 在文件达到上限时切新文件，`SWalFileInfo` / `STxnPendingFile` 记录「哪些文件是待同步的」。**轮转是为了让「回收」可行**：已应用到 TSDB 的日志文件才能被删除，若只有一个无限增长的文件，就无法回收任何空间。

**meta 有自己的提交序列，独立于 WAL。** `metaBegin` / `metaCommit` / `metaFinishCommit` / `metaAbort` 是 meta 侧的 tdb 事务接口。**它与 WAL 的 version 是两个体系**，但 vnode 提交时要把它们对齐 —— 否则会出现「数据可见但元数据不可见」或反之。

**TSDB 侧是四段式。** `tsdbPreCommit`（准备，收集要写的数据）、`tsdbCommitBegin`（开始，分配文件）、`tsdbCommitCommit`（提交，落盘并切文件集）、`tsdbCommitAbort`（中止，清理临时文件）。**四段而非两段，是因为文件集切换需要「新文件已就绪、旧文件仍可用」的中间态**。

## 怎么实现的

一次同步提交的完整链路（`vnodeSyncCommit`）：`vnodePrepareCommit` 收集本次提交涉及的 TSDB 与 meta 变更 → `vnodeCommitImpl` 执行 → 内部按「WAL 已提交 → meta 提交 → TSDB 提交」的顺序推进。

**WAL 先提交，因为它是恢复的依据。** 若 WAL 还没提交就推进 meta 或 TSDB，崩溃后 WAL 里没有这条记录，重放时无从得知这次变更存在过 —— 数据就丢了。**「WAL 是唯一真相源」这条铁律在 TDengine 里体现为 `committedVer` 必须领先于 `appliedVer`**。

**`tsdbPreCommit` 与 `tsdbCommitCommit` 之间可以并存旧读视图。** 准备阶段收集数据、提交阶段才切文件集，中间读操作仍看到旧视图。**这保证了「提交不是原子的瞬间切换」而是「可并发读的渐进切换」**，代价是准备阶段需要额外的内存暂存。

**`tsdbCommitAbort` 负责清理。** 若准备阶段失败（比如磁盘满），调 abort 把已分配的临时文件删掉。**注意 abort 不撤销 WAL** —— WAL 里那条记录已经存在，恢复时会被重放，但因为没有对应的 meta/TSDB 变更，重放会走「幂等跳过」路径。

**异步提交与同步提交的差别在「等不等落盘」。** `vnodeAsyncCommit` 走 `vnodeAsyncCommitEx`，它只做 `vnodePrepareCommit`，实际的 `vnodeCommitImpl` 交给后台线程；`vnodeSyncCommit` 两者都做。**异步模式牺牲「写入返回即持久」换取吞吐**，适合可容忍少量丢失的场景。

**meta 提交与 TSDB 提交是分别原子的，vnode 提交是它们的外层包装。** 若 meta 提交成功而 TSDB 提交失败，`vnodeCommitImpl` 会把整个提交标为失败并触发 meta 的 `metaAbort` —— 但**已经提交到 sdb 的 meta 变更无法回滚**（sdb 无 undo），因此这条路径实际依赖「TSDB 提交失败极少发生」这一假设。这是全篇最薄弱的一环。

**`walCheckAndRepairMeta` 是崩溃恢复的修补器。** 它在启动时检查三个 version 是否自洽（`lastVer >= committedVer >= appliedVer`），若发现不一致（比如 `appliedVer > committedVer`，说明元数据被写坏了）会试图修复到最近的合法状态。

**日志回收的依据是 `appliedVer`。** 只有 `appliedVer` 之前的日志文件才能删 —— 因为它们的数据已经在 TSDB 里了。**用 `committedVer` 回收是错误的**：已提交但未应用的数据只在 WAL 里，删了日志就永久丢失。

## 关键取舍

**源码事实：** `walGetLastVer` / `walGetCommittedVer` / `walGetAppliedVer` 三个游标，关系是 `lastVer >= committedVer >= appliedVer`；`walAppendLog` 只追加、`walCommit(pWal, ver)` 才推进提交版本、`walRollback` 可回滚；`walFsync` 在 `walGetLastFileCachedSize > tsWalFsyncDataSizeLimit` 时才真落盘；`walTxnFilesRotate` 按大小轮转；TSDB 四段式 `tsdbPreCommit` / `tsdbCommitBegin` / `tsdbCommitCommit` / `tsdbCommitAbort`；`vnodeAsyncCommit` 只做 prepare，`vnodeSyncCommit` 做完整链路；`walCheckAndRepairMeta` 检查三游标自洽性。

**架构推论：**

- **三个游标而不是两个，是因为「已提交」与「已应用」是两种不同的持久性承诺。** 已提交意味着「不会丢」（WAL 有了），已应用意味着「能读到」（TSDB 有了）。**若只用一个游标，就无法表达「写入已确认但查询还看不到」这个状态**。主核的 `wal_append_xid` 与 MVCC 可见性是两个独立概念，本质相同。
- **fsync 延迟批量是「用可量化的丢失窗口换吞吐」。** `tsWalFsyncDataSizeLimit` 就是那个窗口的大小 —— 崩溃时最多丢这么多字节的日志。**这个参数必须与业务的可容忍丢失量对齐**，设太大就是「静默丢数据」。
- **WAL 必须先于 TSDB 提交，这是不可违反的顺序。** 因为 TSDB 的数据文件没有自己的日志，它的正确性完全依赖「WAL 里有对应记录」。反过来，TSDB 应用落后于 WAL 是安全的（重放即可），所以 `appliedVer` 允许滞后。
- **四段式 TSDB 提交是为了「旧视图可读」的中间态。** 两段式（开始 + 结束）会在切换瞬间阻塞读；四段式让「准备」与「提交」之间可以继续用旧视图，只有极短的切换瞬间需要锁。
- **meta 与 TSDB 的提交无法真正原子，这是最大的架构缺口。** 两者是两套独立存储（sdb 与文件集），没有共同的日志来保证「要么都成功、要么都失败」。`vnodeCommitImpl` 只能尽力而为，真正的保证依赖「TSDB 提交失败率极低」。**若要做到真原子，需要两阶段提交或把 meta 也纳入 WAL**，代价是复杂度大幅上升。
- **日志回收依据必须是 `appliedVer` 而不是 `committedVer`。** 用后者回收会把「已提交未应用」的数据永久丢失。这个错误很隐蔽，因为正常运行时两者差距很小。

**而有一处主核明显更强：** 主核 `engine/db/` 的提交是**单一事务边界**：`wal_append_xid` 落盘即提交，随后数据页的修改通过 MVCC 的 xid 标记可见，**WAL 与数据页在同一个 pager 下共用同一个事务状态**。TDengine 的 vnode 提交要在**三个独立存储**（WAL 的三个游标、TSDB 的文件集切换、meta 的 sdb 事务）之间做「尽力而为的顺序推进」，其中 meta 与 TSDB 之间没有共同日志。**同一个「这次提交是否完整」的问题，在主核里读一个 xid，在 TDengine 里要检查三个游标 + 文件集版本 + meta 提交序列并理解它们的偏序**。主核之所以能这样，是因为它只有一个存储；TDengine 分别优化了「时序数据」（文件集 + STT）与「元数据」（sdb KV），两类存储的最优结构不同，代价就是无法共享事务。

## 源码落点

- `source/libs/wal/src/walWrite.c` —— WAL 写入。`walAppendLog`（追加并分配 version）、`walWriteImpl`（底层写）、`walFsync`（延迟批量的刷盘）、`walCommit`（推进提交版本）、`walRollback`（回滚）。
- `source/libs/wal/src/walMeta.c` —— 版本游标与元数据。`walGetLastVer` / `walGetCommittedVer` / `walGetAppliedVer`（三游标）、`walSaveMeta`（落盘）、`walCheckAndRepairMeta`（自洽性检查与修复）。
- `source/libs/wal/src/walTxn.c` —— 事务性写入。`walTxnWriteEntry`、`walTxnPreFsync`（提交前刷盘）、`walTxnFilesRotate`（文件轮转）。
- `source/libs/wal/inc/walInt.h` —— 内部结构。`SWalFileInfo`、`STxnPendingFile`、`SWalIdxEntry`。
- `source/dnode/vnode/src/vnd/vnodeCommit.c` —— vnode 层提交。`vnodePrepareCommit`、`vnodeCommitImpl`、`vnodeSyncCommit`（同步）、`vnodeAsyncCommit`（异步）。
- `source/dnode/vnode/src/tsdb/tsdbCommit2.c` —— TSDB 四段式。`tsdbPreCommit`、`tsdbCommitBegin`、`tsdbCommitCommit`、`tsdbCommitAbort`，以及 `tsdbCommitFileSet`（文件集切换）。
- `source/dnode/vnode/src/meta/metaCommit.c` —— meta 事务。`metaBegin`、`metaCommit`、`metaFinishCommit`、`metaAbort`。
- 上游触发方：`source/dnode/vnode/src/vnd/vnodeWrite.c`（写入入口）与 `vnodeProcessWriteMsg`（消息处理）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 数据写入与提交机制](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [Write-Ahead Logging 原理](https://en.wikipedia.org/wiki/Write-ahead_logging)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的 WAL 层代表两种「持久化承诺」的实现。对照两者，给 agent 五条工程启示：

1. **先问「有几层持久化承诺，每层承诺什么」。** 主核一层（WAL 落盘即提交，MVCC 决定可见性）；TDengine 三层（WAL 三条日志、TSDB 文件集、meta sdb）。**层数越多，能表达的中间状态越细，但一致性论证越难**。
2. **三个游标（last/committed/applied）比两个更能表达状态。** 「已写日志」「已确认提交」「已应用到数据文件」是三个不同的持久性级别。主核的 `wal_append_xid` 与 `mvcc_visible` 是相同概念的另一种表达。**任何 WAL 系统都应能回答「这条记录处于哪个阶段」**。
3. **fsync 延迟批量必须显式定义丢失窗口。** `tsWalFsyncDataSizeLimit` 就是窗口大小。主核的 `wal_sync_method` / `commit_delay` 是同类参数。**这个值必须与业务可容忍丢失量对齐，且要写进文档而不是只写在代码里**。
4. **回收依据必须是「已应用」而非「已提交」。** 用 `committedVer` 回收日志会永久丢失「已提交未应用」的数据。主核的 WAL 回收（checkpoint 后的段删除）同样必须以「数据页已落盘」为依据。
5. **跨独立存储的原子性需要额外机制，不能靠顺序假装。** TDengine 的 meta 与 TSDB 之间没有共同日志，只能「尽力而为」。主核若要拆出独立存储（如把大对象存到文件系统），必须引入两阶段提交或共享日志，**否则一致性只是概率**。
