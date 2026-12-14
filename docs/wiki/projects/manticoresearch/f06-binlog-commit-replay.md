---
project: manticoresearch
feature: binlog-commit-replay
title: binlog 提交与崩溃回放：先记日志再刷盘，按事务号重放未落盘变更
page_type: feature
schema_version: 2
refs:
  - path: src/binlog.h
    symbols: [Txn_e, UPDATE_ATTRS, COMMIT, PQ_ADD_DELETE, ReplayFlags_e, REPLAY_ACCEPT_DESC_TIMESTAMP, REPLAY_IGNORE_OPEN_ERROR, REPLAY_IGNORE_TRX_ERROR, REPLAY_IGNORE_ALL_ERRORS, Commit, Replay, NotifyIndexFlush]
  - path: src/binlog.cpp
    symbols: [Binlog, Commit, NotifyIndexFlush, Binlog_c, BinlogCommit, SingleBinlog_c, BinlogWriter_c, StartTransaction, EndTransaction, BinlogTransactionGuard_c, BLOP_MAGIC_TXN_, FlushAction_e]
  - path: src/binlog.cpp
    symbols: [Replay, ReplayBinlog, ReplayTxn, ReplayIndexAdd, ReplayCacheAdd, ReplayIndexID, PerformChecks, BINLOG_VERSION, BinlogIndexInfo_t, BinlogFileDesc_t]
  - path: src/binlog.cpp
    symbols: [LoadMeta, PreflightReplayVersion, CheckCrc, m_iFlushedTID, m_iMaxTID, m_iMinTID, SaveMeta, OpenNewLog]
  - path: src/binlog.cpp
    symbols: [DoCacheWrite, CheckDoRestart, ADD_CACHE, m_iRestartSize, LeakFD]
  - path: src/sphinxrt.cpp
    symbols: [BinlogCommit, CommitReplayable, NotifyIndexFlush]
  - path: src/searchd.cpp
    symbols: [uReplayFlags, REPLAY_IGNORE_OPEN_ERROR, REPLAY_IGNORE_TRX_ERROR, REPLAY_IGNORE_ALL_ERRORS]
---

# binlog 提交与崩溃回放：先记日志再刷盘，按事务号重放未落盘变更

## 先讲个场景

一次 `INSERT` 进了实时表，新的 RAM 段已经在内存里生成，查询马上就能看见它。但进程在这一刻被 `kill -9`——磁盘上的 `.ram` 文件还是几秒前的旧内容，那笔写入如果只存在于内存，就永久丢了。数据库系统的标准答案是预写日志：先把「做了什么」持久化，再允许内存状态被看到。Manticore 的 binlog 就是这层保险：`CommitReplayable` 在提交时把一个事务的字节交给 `Binlog::Commit`，后者分配递增的事务号 TID、写一个带 `BLOP_MAGIC_TXN_` 与 CRC 的事务块，按 `binlog_flush` 配置决定是 `fsync`、`write` 还是延迟刷；只有日志落稳，提交才算完成。

崩溃后的重启是另一条链路。`LoadMeta` 读 `binlog.meta` 拿到需要重放的日志文件列表，`PreflightReplayVersion` 预检每个文件的版本与「是否其实是空 binlog」，然后 `Binlog_c::Replay` 从旧到新逐个文件调用 `ReplayBinlog`；每读到一个事务块，`ReplayTxn` 按 `Txn_e` 分派给索引的 `ReplayTxn`，比较日志里的 TID 与索引当前 `m_iTID`，只对「更新」的事务应用变更。如果日志本身损坏（缺 magic、CRC 不符、版本不对），默认会 `sphDie` 让运维显式选择：用 `--replay-flags=ignore-open-errors` 跳过打不开的文件，或用 `--replay-flags=ignore-trx-errors` 跳过坏事务，或用 `ignore-all-errors` 全跳。这一页把这条「写入先记、崩溃重放」的链路拆开，讲清事务布局、提交时序、回放状态推进与错误忽略策略。

## 一句话职责

`Binlog::Commit` 给每次提交分配递增 TID，用 `BinlogTransactionGuard_c` 把 `Txn_e` 记录包成带 `BLOP_MAGIC_TXN_` 与 CRC 的事务块并按 `FlushAction_e` 持久化；`NotifyIndexFlush` 在 RAM 段刷盘后推进每张表的 `m_iFlushedTID`，让已覆盖的日志文件可被回收；`Binlog::Replay` 在启动时按 `ReplayFlags_e` 逐文件、逐事务重放 TID 大于索引当前 TID 的变更，把未刷盘的写入补回内存。

## 机制是什么

### 它解决什么

**第一，把「内存已改、磁盘未改」的窗口用日志填上。** RAM 段生成后、刷盘前这段时间里，唯一持久的证据就是 binlog。事务块里写的是索引 `ReplayTxn` 能直接消费的字节——在 RT 表里就是「一个新段对应的插入数据」，在属性更新里是 `UPDATE_ATTRS` 记录，在 percolate 表里是 `PQ_ADD_DELETE`。日志接近数据本身大小，好处是回放简单，不需要页级 redo。

**第二，用 TID 把「日志已经持久化」和「索引已经持久化」对齐。** 每张表有 `m_iTID`（最后提交的事务号），binlog 侧为每个日志文件记 `m_iMaxTID`（该文件里出现的最大 TID）与 `m_iFlushedTID`（该表最后刷盘到的 TID）。当 `m_iFlushedTID >= m_iMaxTID` 时，这个文件对该表已无恢复价值，`SingleBinlog_c::NotifyIndexFlush` 就 unlink 它。**这三个数字是回收判据的全部**：不看墙钟时间，不看文件大小，只看事务号的包含关系。

<figure class="wiki-viz" data-viz="manticoresearch-binlog-commit-seq" data-kind="sequence-diagram" data-title="Binlog::Commit 到 NotifyIndexFlush 的事务号与刷盘状态时序" data-steps="6"></figure>

**第三，让损坏日志的处置成为可选项而不是一刀切。** `ReplayFlags_e` 用位标志给出三种忽略：`REPLAY_IGNORE_OPEN_ERROR`（跳过打不开的日志文件）、`REPLAY_IGNORE_TRX_ERROR`（跳过坏事务）、`REPLAY_IGNORE_ALL_ERRORS = 0xFF`（全跳）。命令行 `--replay-flags=ignore-open-errors` 等选项把它们置位，`Log()` 函数按标志决定是 `sphDie` 还是仅打 warning。**默认严格、可放宽**——数据珍贵时宁可拒绝启动，也不静默丢事务。

### 它不解决什么

- **不保证每次提交都 `fsync`。** `binlog_flush` 的四个值映射到 `FlushAction_e`：`ACTION_NONE`、`ACTION_FSYNC`、`ACTION_WRITE`、`ACTION_FSYNC_ON_CLOSE`。默认 2 即 `ACTION_WRITE`，操作系统崩溃时仍可能丢最后一批；只有 1 才是每次提交都 fsync。
- **不写未提交的变更。** 只有 `CommitReplayable` 走到 `Binlog::Commit` 的数据才进日志；事务在构造途中崩溃不会在日志里留下半条记录，因为 `BinlogTransactionGuard_c` 的析构才补 CRC 与长度。
- **不替代磁盘 chunk 的原子发布。** binlog 保证「未刷盘的变更能重放」，文件族的原子替换由 rotate 机制负责；binlog 回收以刷盘成功为前提。
- **不把属性更新的值写进 RT 段日志。** 属性更新是独立的 `UPDATE_ATTRS` 记录，回放走 `ReplayUpdate`，与插入的新段记录分类型处理。
- **不在回放中重新刷盘。** `Replay` 结束后注释明确说「索引可能在回放期间被刷盘了，但我们暂时只等下一次 flush 再统一更新 m_iFlushedTID」。回放本身不改刷盘状态。

### 上下游是谁

- **上游**：RT 提交的 `CommitReplayable`、属性更新路径的 `UPDATE_ATTRS` 写入、percolate 表的 `PQ_ADD_DELETE`；启动阶段的 `Binlog::Configure` 传入 `uReplayFlags`。
- **下游**：索引的 `ReplayTxn` 虚函数，按 `Txn_e` 分派到 `ReplayInsert` / `ReplayUpdate` / percolate 自己的处理；磁盘 chunk 刷盘后各调用点发 `Binlog::NotifyIndexFlush`。
- **协作方**：`binlog.meta`（`LoadMeta` / `SaveMeta`）持久化日志文件列表与版本；`PreflightReplayVersion` 在真正回放前识别旧版本的空 binlog。

## 数据结构长什么样

### Txn_e：三类事务记录

`Txn_e` 只有三个值：`UPDATE_ATTRS`、`COMMIT`、`PQ_ADD_DELETE`。每条记录的第一个字节就是 `Txn_e`，`SzTxnName()` 把它们映射成 `"update"`、`"commit"`、`"pq_add_delete"` 供日志使用。`COMMIT` 是 RT 表插入新段的类型；属性批量更新写 `UPDATE_ATTRS`；percolate 表的查询增删写 `PQ_ADD_DELETE`。回放时 `ReplayTxn` 读这个字节，按类型分派到不同的处理函数。**三类记录共处一个 binlog 文件，靠类型字节而非靠文件分开**，所以回放循环里要先读类型再决定怎么解析后续负载。

<figure class="wiki-viz" data-viz="manticoresearch-binlog-txn-segments" data-kind="array-segments" data-title="Txn_e 三类事务记录在同一个 binlog 文件里的布局" data-steps="4"></figure>

### 事务块的封装：magic + 类型 + 负载 + CRC

每个事务由 `BinlogTransactionGuard_c` 包起来：构造时 `StartTransaction()` 写 `BLOP_MAGIC_TXN_`（四字节，字面量 `'TXN!'`），析构时 `EndTransaction()` 对从事务起点起的缓冲区算 `sphCRC32` 并追加四字节 CRC。事务内部结构由 `TransactionSizeGuard_c` 等关键区守卫负责：先写四字节长度占位，析构时把实际长度回填——**长度在尾部之前、负载在中间**，读端就能按长度跳过整条记录而不解析内容。`BINLOG_VERSION = 17` 写在每个日志文件的头部，与 magic `BINLOG_HEADER_MAGIC_SPBL` 一起构成文件级版本校验。

### ReplayFlags_e：位标志的错误策略

`ReplayFlags_e` 的四个值里前三个是独立位：`REPLAY_ACCEPT_DESC_TIMESTAMP = 1`（接受时间戳下降）、`REPLAY_IGNORE_OPEN_ERROR = 2`、`REPLAY_IGNORE_TRX_ERROR = 4`，第四个 `REPLAY_IGNORE_ALL_ERRORS = 0xFF` 是全开的简写。注意第一个不是「忽略错误」而是「放宽时间顺序校验」——这提示回放除了 CRC 与 TID，还有时间戳单调性这一道检查。命令行解析在 `searchd.cpp`：`ignore-open-errors` / `ignore-trx-errors` / `ignore-all-errors` 分别位或进去；`Configure` 保存这个 `uReplayFlags`。

### 每表与每文件的回放账本

`BinlogFileDesc_t` 描述一个日志文件：`m_iExt` 是文件序号，`m_dIndexInfos` 是其中每张表的信息列表。`BinlogIndexInfo_t` 含表名、索引指针、`m_iMinTID` / `m_iMaxTID` / `m_iFlushedTID`。回放时 `BinlogReplayFileDesc_t` 在文件粒度上累计这些信息，`ReplayIndexID` 把记录里的表 ID 映射到 `m_dIndexInfos` 的下标。启动时 `LoadMeta` 读 `binlog.meta` 的 magic `BINLOG_META_MAGIC_SPLI`、版本、文件名位数与活跃文件扩展名列表，填进 `m_dSavedFiles`，再由 `PreflightReplayVersion` 逐个预检。**版本预检与真正回放分开，是为了在动数据之前先判断「这是不是旧版本留下的空日志」。**

把这些结构放在一起看，TID 的三重身份就显出来了：对提交方它是递增的序号，对回放方它是「这条记录要不要应用」的过滤条件，对回收方它是「这个日志文件还有没有价值」的判据。同一个 64 位数在三个地方被比较，却从不重新计算——这消除了「日志认为已刷盘、索引认为还没刷」这类跨界分歧的余地。相对地，文件名位数与 magic 这类「格式元数据」只在 `LoadMeta` / `PreflightReplayVersion` 里被读一次，之后所有逻辑都建立在已经确认的版本契约上。**一处确认、多处复用，是这套日志格式保持简单的关键。**

## 怎么实现的

### 第一步：提交入口 Binlog::Commit

`Binlog::Commit` 是自由函数，先检查全局 `g_pRtBinlog` 与 `*pTID != -1`：binlog 未启用或该表 TID 为 -1 时直接返回 true（表示不需要记日志）。否则转调 `Binlog_c::BinlogCommit`。TID -1 是「这张表不参与 binlog」的哨兵，`LoadMetaJson` 在读到负数 tid 时会把 `m_bBinlog` 置 false，与这里首尾呼应。**提交的第一道判定不是「写不写得下」，而是「这张表该不该记日志」。**

### 第二步：分配 TID 并构造事务块

`Binlog_c::BinlogCommit` 在写锁下为这张表取下一个 TID，交给 `BinlogWriter_c`。写入过程用两个 RAII guard 套起来：外层 `BinlogTransactionGuard_c` 在构造时写 `BLOP_MAGIC_TXN_`，析构时追加 CRC；内层 `TransactionSizeGuard_c` 在构造时写长度占位，析构时回填实际字节数。调用方传入的 `FnWriteCommit` 回调在这两层之间写入真正的记录字节——这个回调就是「索引把新段序列化进日志」的钩子。**RAII 的危害处在于「异常或提前 return 也不会漏写尾部」**：无论中间写什么失败，析构都会补 CRC，读端不会看到一个永远等不到尾部的半事务。

### 第三步：按 FlushAction_e 决定持久化强度

写完事务块后，`SingleBinlog_c::DoFlush` 按 `m_eFlushFlavour` 行动：`ACTION_NONE` 只留在缓冲区，等缓冲区超过 `BINLOG_WRITE_BUFFER` 或定时再写；`ACTION_WRITE` 调用写接口但不 fsync；`ACTION_FSYNC` 每次都 fsync；`ACTION_FSYNC_ON_CLOSE` 在关闭文件时 fsync。`Configure` 从配置的 `binlog_flush`（默认 2）映射这四个值，`CheckDoRestart` 在缓冲写满后检查是否需要重开文件。**持久化强度是「吞吐 vs 数据安全」的显式旋钮**：最高档每次提交一次 fsync，最低档把多次提交攒在一起，换来吞吐但承认 OS 崩溃时可能丢最后几批。

### 第四步：NotifyIndexFlush 推进刷盘水位

RAM 段刷盘成功后，各调用点（RT 刷盘、truncate、drop table、关停）调用 `Binlog::NotifyIndexFlush(iTID, 表名, Shutdown_e, ForceSave_e)`。`Binlog_c::NotifyIndexFlush` 先判是否 replay 模式与日志是否可写，再按是否 common binlog 分两路：common 模式直接取该表的写入 binlog 调 `SingleBinlog_c::NotifyIndexFlush`；按表分文件模式取 flush binlog，回收后若整个文件空了就删除哈希项并 `SaveMetaUnlock`。`SingleBinlog_c::NotifyIndexFlush` 遍历所有日志文件，对每个文件的每张表信息：表名匹配就把 `m_iFlushedTID` 更新为 `Max(旧值, iFlushedTID)`；若该表仍有 `m_iFlushedTID < m_iMaxTID`，说明这个文件还有恢复价值，标记 `bUsed` 保留。文件里所有表都已覆盖就 unlink，并把当前文件关闭、必要时 `OpenNewLog` 或 `FixNofFiles` 回退扩展名。**回收条件完全由 TID 的大小关系决定，不需要计时器。**

### 第五步：LoadMeta 与版本预检

启动时 `Binlog_c::LoadMeta` 打开 `binlog.meta`：不可读就返回 `BINLOG_VERSION`（表示没有恢复数据）；可读时校验 magic，读版本——v1 是开发期残次格式、高于当前 `BINLOG_VERSION` 也直接 `sphDie`。接着读文件名位数（v<15 时这个字节是 docid 位数，且必须是 1（64 位）；v>=15 是文件名十进制位数）与活跃文件扩展名列表，填 `m_dSavedFiles`，把 `m_iNextBinlog` 设为最大扩展名加一。若有实际恢复数据且版本不一致，置 `m_bWrongVersion`。随后 `PreflightReplayVersion` 遍历这些文件：打不开且版本不一致就 die；文件为空（大小 8，只有头与版本）则跳过；magic 不对或版本不一致也 die。**预检专门识别「旧版本留下的空日志」**：只要文件确实没有数据记录（仅 header 或一个零表项的 cache 记录），就允许版本不匹配，避免升级被历史空文件卡住。

### 第六步：Replay 的外层循环

`Binlog_c::Replay` 置 `m_bReplayMode = true`，只要 `m_dSavedFiles` 非空就取最后一个扩展名（从旧到新），构造 `BinlogReplayFileDesc_t` 并调 `ReplayBinlog`，得到该文件的状态；随后弹出扩展名，若该文件的 `m_dIndexInfos` 为空就删掉文件或让前一个 info 吸收它；否则把每张表的信息 `AdoptIndex` 到对应的 `SingleBinlog_c`，并在切换表时 `OpenNewLog(ePrevLogState)`。每个文件回放完调一次进度回调。最后若没有任何 info，就 `SaveMetaUnlock(eForce)`；有则让最后一个 `pPrevInfo->OpenNewLog(eLastLogState)`。**回放不只是「读日志」，还要顺便重建运行时的 binlog 文件与元数据**，否则重启后下一次写入会找不到该写哪个文件。

### 第七步：ReplayBinlog 的逐条推进

`ReplayBinlog` 打开文件、读 magic 与版本，若大小恰好 8 就当空文件跳过。然后进入主循环：只要没到文件尾、没读错、且 `bReplayOK` 为真，就读四字节 `BLOP_MAGIC_TXN_`，`ResetCrc()`，读一个 `Blop_e` 类型字节，校验类型在合法范围；`m_bWrongVersion` 且类型不是 `ADD_CACHE` 就 die（因为旧版日志可能只有 cache 记录是安全的）。每条记录读完后 `CheckCrc("txn", ..., iTxnPos)` 校验 CRC；遇到魔数缺失、未知类型、第二个 cache 记录等异常，调 `Log(REPLAY_IGNORE_TRX_ERROR, ...)` 按标志决定 die 还是继续。**这个循环用「位置 + 类型 + 校验」三件事表达进度，任何一步失败都能定位到具体字节偏移。**

<figure class="wiki-viz" data-viz="manticoresearch-binlog-replay-states" data-kind="step-machine" data-title="Binlog::Replay 逐条重放的状态推进" data-steps="5"></figure>

### 第八步：ReplayTxn 的 TID 判定

`Binlog_c::ReplayTxn` 是单条事务的中心：先 `ReplayIndexID` 读表 ID 并映射到 `m_dIndexInfos` 下标，再读 TID（`UnzipOffset`）与负载长度（`GetDword`）。如果表不存在、TID 不大于索引当前 `m_iTID`、或索引 TID 是 -1，就只需按长度 `SkipBytes` 跳过负载并校验 CRC——这是幂等性的来源：**已经应用过的事务不会被重复应用**。否则读类型字节，`SzTxnName` 取名，调 `tIndex.m_pIndex->ReplayTxn(...)`，传入一个回调：回调里先 `PerformChecks` 校验表信息、TID 与位置，再判 `iTID > m_iTID` 决定 `m_bApply`，并允许 TID 不连续（只打 warning）。回放成功后无条件把索引 `m_iTID` 更新为日志里的 TID，并更新 `m_iMinTID` / `m_iMaxTID`。**TID 不要求连续，只要求递增**——这是为了容忍已经刷盘或被跳过的事务留下的空洞。

### 第九步：按 Txn_e 分派到索引

索引的 `ReplayTxn` 虚函数按 `uOp` 分派：RT 表把 `COMMIT` 交给插入重放（反序列化段并 `AdoptSegment`），`UPDATE_ATTRS` 交给 `ReplayUpdate`，percolate 表处理 `PQ_ADD_DELETE`。`SzTxnName` 让日志里出现的是可读的 `"update"` / `"commit"` / `"pq_add_delete"` 而不是数字。`ReplayIndexAdd` 与 `ReplayCacheAdd` 处理的是文件级的表登记与 cache 记录，不在事务分派里。**「三类记录共用一个文件、按类型字节分派」让 RT 插入、属性更新与 percolate 变更能共享同一套 TID 与回收逻辑。**

### 第十步：错误忽略策略怎么生效

`Log()` 辅助函数收一个标志位与消息：标志命中 `REPLAY_IGNORE_OPEN_ERROR` 或 `REPLAY_IGNORE_TRX_ERROR` 时只 `sphWarning` 并返回，否则 `sphDie`。因此 `ReplayBinlog` 里打开失败、magic 缺失、版本不符、事务标记缺失、未知记录类型、CRC 失败全都走同一套「严格则停、宽松则跳」的入口。`ReplayTxn` 里事务应用失败也走 `Log(REPLAY_IGNORE_TRX_ERROR, ...)` 并返回 false，让 `bReplayOK` 变假、退出该文件循环。`REPLAY_IGNORE_ALL_ERRORS = 0xFF` 把所有位都置上，等于运维明确说「尽可能启动，丢点数据也认」。**默认 die 是为了保护数据；可放宽是为了让运维在损坏场景下有第三条路，而不是只能手工删文件。**

### 第十一步：cache 记录与文件大小上限

除了三类 `Txn_e`，binlog 文件尾部还有一种文件级记录 `ADD_CACHE`：`DoCacheWrite` 在文件超过 `m_iRestartSize` 时被 `CheckDoRestart` 调用，写一个 `BinlogTransactionGuard_c` 包住的 cache 块——一个 `ADD_CACHE` 字节、受影响表数，然后每表写表名与 `m_iMinTID` / `m_iMaxTID` / `m_iFlushedTID`，最后 `Write()`。这条记录不是「某个文档变更」，而是「这个文件里涉及哪些表、各自的 TID 范围」的摘要，正是 `PreflightReplayVersion` 判断「旧版本空日志是否安全」时唯一允许存在的非 header 记录。`CheckDoRestart` 写完 cache 后 `LeakFD` 把文件描述符交给一个协程，等 `m_tFlushRunning` 空闲、`ACTION_FSYNC_ON_CLOSE` 时 fsync、再 close，随后 `OpenNewLog` 开新文件——**切文件不在写入关键区里同步 fsync，而是把收尾工作挪到后台协程，避免某次大文件轮换卡住提交。**

## 一次操作里数据怎么变

以一张表连续两次插入后崩溃为例：

1. **第一次提交**：`CommitReplayable` 生成 RAM 段，`Binlog::Commit` 分配 `TID=100`，`BinlogTransactionGuard_c` 写 `BLOP_MAGIC_TXN_`，回调写入 `COMMIT` 记录与新段字节，`EndTransaction` 追加 CRC；按 `binlog_flush=2` 只 `write` 到 OS 缓冲。索引 `m_iTID=100`，日志里该文件 `m_iMaxTID=100`。
2. **第二次提交**：同样流程，`TID=101`，索引 `m_iTID=101`，日志 `m_iMaxTID=101`。`m_iFlushedTID` 仍是上次刷盘值（比如 99），所以两个文件都不能删。
3. **刷盘成功**：RT 把两段刷成新磁盘 chunk，调 `NotifyIndexFlush(101, ...)`；`SingleBinlog_c` 找到对应表信息，`m_iFlushedTID` 从 99 更新到 101，此时 `m_iFlushedTID >= m_iMaxTID`，日志文件被 unlink，`SaveMeta` 写回新的文件列表。
4. **假设没刷盘就崩溃**：磁盘上的 .ram 仍是 99 的状态，binlog 文件幸存。重启 `LoadMeta` 读到该文件扩展名，`PreflightReplayVersion` 确认版本 17 且非空，`Replay` 开始。
5. **回放 TID=100**：`ReplayTxn` 读到 `iTID=100 > m_iTID=99`，`m_bApply = true`，索引反序列化段并 `AdoptSegment`，成功后 `m_iTID=100`。
6. **回放 TID=101**：同样 `> 100`，应用后 `m_iTID=101`。若日志里还有一条旧的 `TID=99`，它的 `<= m_iTID` 分支只 `SkipBytes` + CRC 校验，不重复应用。
7. **收尾**：`Replay` 把回放中收集的表信息 `AdoptIndex` 到写入 binlog，`OpenNewLog` 准备下一次写入；`m_bReplayMode` 复位为 false。进程恢复到了崩溃前的可见状态，唯一差别是这些变更现在还在 RAM 段里，等下一次刷盘才进磁盘 chunk。

这条链里最重要的不变量是：**TID 同时是提交顺序、回放过滤条件与日志回收判据**。三处用同一个数字，才让「已刷盘的不用重放、未刷盘的必须重放」在崩溃边界上成立。

如果第 2 步之后紧接着一次刷盘、再崩溃，故事就反过来：回放读到 `TID=100` 与 `101` 时索引的 `m_iTID` 已经是 101，两条都走 `SkipBytes` 分支，只校验 CRC 不应用；binlog 文件也已在刷盘时被回收，根本不出现在 `m_dSavedFiles` 里。**「同一套回放逻辑既处理'补回未落盘'，也处理'确认已落盘'」**，靠的正是 TID 比较而不是记录内容比对。

再看回访收尾的两种形态。`Replay` 结束时，如果所有日志文件里都没有任何表信息（例如全是空文件或已被跳过的坏文件），它调 `SaveMetaUnlock(eForce)` 把空的活跃文件列表写回 `binlog.meta`，下次启动就没有任何恢复工作；只要还有表信息，就让最后一个 `pPrevInfo->OpenNewLog(eLastLogState)` 开一个新日志文件，新文件会按上一个文件的状态决定是否先写一份 cache 记录。`m_bReplayMode` 最后复位为 false，运行期写入恢复正常路径。这两个分支说明**回放不是只读过程**：它一边把旧变更补进索引，一边把 binlog 系统本身重整到「可以继续写」的状态，免得运维在恢复后还要手工清理残留文件。

## 关键取舍

**每次 fsync vs 攒批写。** `binlog_flush=1` 每次提交 fsync，数据安全最高但吞吐最低；默认 2 只 write，OS 崩溃可能丢最后一批；0 完全靠溢出与关闭时写；3 在关闭时 fsync。这是把「丢多少」的权利交给部署方，而不是在代码里写死一种。

**日志接近数据大小 vs 页级 redo。** binlog 记录的是「索引能直接消费的段字节」，回放简单、不需要随机页重放，代价是日志体积接近写入数据本身。相比页级 WAL 更小的日志量，这里换的是实现简单与恢复逻辑直白。

**默认严格 vs 可配置宽松。** 版本不符、magic 缺失、CRC 错误默认 `sphDie`，避免静默丢数据；`ReplayFlags_e` 让运维在明确知情时逐类放宽。Geist 之处在于 `REPLAY_ACCEPT_DESC_TIMESTAMP` 不是错误忽略而是顺序放宽，说明时间戳单调性也被当成一道可松可紧的校验。

**TID 连续 vs 递增。** 回放允许 `iTID != m_iTID + 1`，只打 warning 不拒绝；这让已刷盘、已跳过或被删表留下的 TID 空洞变得无害。代价是「日志漏了一半」不会被 TID 检查发现，只能靠 CRC 与预检兜底。

## 边界与常见误解

- **以为 `binlog_flush=2` 每次提交都 fsync，其实默认只是 `ACTION_WRITE`**：写进 OS 缓冲但未落盘，机器断电时最后一批仍可能丢；只有值 1 才是每次 fsync。
- **以为回放会把所有日志记录都重新应用一遍，其实 `iTID <= m_iTID` 的记录只跳过负载并校验 CRC**：这就是幂等性来源，也解释了为什么 TID 不要求连续。
- **以为 `REPLAY_IGNORE_ALL_ERRORS` 只是忽略两类错误，其实它是 `0xFF` 全位**：连同 `REPLAY_ACCEPT_DESC_TIMESTAMP` 一起打开，等于把时间戳顺序校验也放宽了。
- **以为旧版本 binlog 一律拒绝启动，其实 `PreflightReplayVersion` 会识别「空 binlog」**：只有 header（大小 8）或仅有一个零表项 cache 记录的文件允许版本不匹配，避免历史空文件卡住升级。
- **以为 `NotifyIndexFlush` 只是记个日志，其实它推进 `m_iFlushedTID` 并据此 unlink 日志文件、必要时 `OpenNewLog`**：回收判据是 `m_iFlushedTID >= m_iMaxTID`，不是时间或大小。
- **以为三类事务记录分别存在不同文件里，其实 `Txn_e` 的 `UPDATE_ATTRS` / `COMMIT` / `PQ_ADD_DELETE` 共处一个 binlog 文件**：每条记录首字节是类型，回放时按类型分派。
- **以为回放完会立刻更新所有 `m_iFlushedTID`，其实源码注释明确说暂时等下一次 flush**：回放期间可能被刷盘的索引，其刷盘水位要等后续正常路径统一收敛。

## 源码落点

入口与提交链在 `src/binlog.h` 的 `Commit` / `Replay` / `NotifyIndexFlush` / `Txn_e` / `ReplayFlags_e` 与 `src/binlog.cpp` 的 `Binlog::Commit`、`Binlog_c::BinlogCommit`、`BinlogWriter_c::StartTransaction` / `EndTransaction`、`BinlogTransactionGuard_c`、`FlushAction_e`、`SingleBinlog_c::DoFlush`。回收链在 `src/binlog.cpp` 的 `NotifyIndexFlush`、`m_iFlushedTID` / `m_iMaxTID`、`SaveMeta`、`OpenNewLog`。回放链在 `src/binlog.cpp` 的 `LoadMeta`、`PreflightReplayVersion`、`Replay`、`ReplayBinlog`、`ReplayTxn`、`ReplayIndexAdd` / `ReplayCacheAdd` / `ReplayIndexID`、`PerformChecks`、`CheckCrc`。命令行标志在 `src/searchd.cpp` 的 `--replay-flags=ignore-open-errors` / `--replay-flags=ignore-trx-errors`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：binlog 与flush](https://manual.manticoresearch.com/Server_settings/Searchd#binlog_flush)
- [SQLite WAL 模式文档（对照预写日志思想）](https://www.sqlite.org/wal.html)

## 与主核 / AI 的关系

binlog 是「预写日志 + 幂等重放」这一通用范式的实例：先持久化意图，再允许内存状态可见；崩溃后按单调序号重放尚未落盘的意图，已覆盖的部分靠水位跳过。对 agent 系统来说，同样的结构是「工具调用日志 + 快照」：每次工具调用先追加一条带序号的记录，定期把状态写成快照，重启时从快照的水位之后重放日志。Manticore 用 TID 同时表达顺序、过滤与回收，用 `ReplayFlags_e` 把「数据损坏时怎么办」变成运维可选项——这两条对设计 agent 的任务恢复机制同样适用：**一个序号贯穿三个用途，一个策略位表达失败边界。**
