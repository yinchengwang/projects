---
project: postgres
feature: wal-archive-backup-interfaces
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlogfuncs.c
    symbols: [pg_backup_start, pg_backup_stop, pg_walfile_name]
---

# 备份与归档接口

<figure class="wiki-viz" data-viz="postgres-b17-wal-archive-backup-interfaces" data-kind="flow-chart" data-title="备份与归档接口：pg_backup_start/stop 与 pg_walfile_name"></figure>

## 一句话职责


`xlogfuncs.c` 把在线备份起止、WAL 文件名解析等能力暴露为 SQL 函数，并将会话级输入校验、备份上下文与底层 WAL 协调流程接起来。

更准确地说，这一页只覆盖**SQL 侧的备份起止接口与 WAL 文件名换算**。备份实际怎么拷贝文件、用哪种方法（流式、文件复制）是工具（如 `pg_basebackup`）的事；归档（`archive_command` / `archive_library` 与 archiver 的状态机）是另一套机制，本页不展开；WAL 的写入与刷盘在 b01，恢复时怎么读在 b03。

## 先讲个场景


做一次在线基础备份（base backup）：把数据目录拷一份，同时数据库还在被使用。这里有两个必须由数据库配合的地方。第一，拷贝一个文件的过程中，这个文件里的页可能正被改写 —— 拷到的页可能是「一半新一半旧」的。第二，拷完之后恢复时，需要知道「从哪个 WAL 位置开始重放」，以及「重放到哪里算这份备份已经一致」。
PostgreSQL 给的接口是一对 SQL 函数：`pg_backup_start(label)` 与 `pg_backup_stop(waitforarchive)`。开始的时候，数据库会开启一个「正在备份」的共享标志（让 WAL 记录对每个被改的页都带整页镜像）、强制做一次 checkpoint、切一个 WAL 段，然后返回一个起点 LSN。结束的时候，数据库写一条 `XLOG_BACKUP_END` 记录、切段，返回终点 LSN 以及两份文本：`backup_label`（起点、检查点位置、时间线、标签等）与 `tablespace_map`（表空间 OID 到目录的映射）。拷贝文件和把这两份文本写进备份目录，是外部工具的事。
这一页讲 `xlogfuncs.c` 里这两个 SQL 函数与它们背后的 `do_pg_backup_start` / `do_pg_backup_stop`，以及那个只做位置换算的 `pg_walfile_name`。归档本身（`archive_command` 与 archiver 的状态机）是另一套机制，不在本页。

## 数据结构长什么样


### `BackupState`

定义在 `xlogbackup.h`。**开始时填的**：`char name[MAXPGPATH + 1]`（标签）、`XLogRecPtr startpoint`、`TimeLineID starttli`、`XLogRecPtr checkpointloc`（最近的 checkpoint 位置）、`pg_time_t starttime`、`bool started_in_recovery`；另有增量备份相关：`XLogRecPtr istartpoint`、`TimeLineID istarttli`。**结束时填的**：`XLogRecPtr stoppoint`、`TimeLineID stoptli`、`pg_time_t stoptime`。

### 会话级状态：`sessionBackupState`

枚举 `SessionBackupState` 只有两个值：`SESSION_BACKUP_NONE`、`SESSION_BACKUP_RUNNING`。它是一个后端本地变量（每个会话各自一份），`get_backup_status()` 返回它。`pg_backup_start` 检查它是不是 `RUNNING`（是就报错「a backup is already in progress in this session」）；`pg_backup_stop` 要求它必须是 `RUNNING`（否则报错「backup is not in progress」）。`do_pg_backup_start` 在最后一步才把它置为 `RUNNING`；`do_pg_backup_stop` 与 `do_pg_abort_backup` 把它清回 `NONE`。

### 共享状态：`runningBackups` 与 `lastBackupStart`

`XLogCtl->Insert.runningBackups` 是一个整数，受所有 WAL insertion locks 保护（修改时要拿全部锁）。`XLogInsertRecord` 里 `doPageWrites = Insert->fullPageWrites || Insert->runningBackups > 0` —— 所以只要它在零以上，每个被修改的页都要记整页镜像。另一个 `XLogCtl->Insert.lastBackupStart` 是「最近一次备份的起点」，用来确保并发备份拿到不同的起点。

### 两个内存对象：`backup_state` 与 `tablespace_map`

`xlogfuncs.c` 里的静态指针。它们分配在 `backupcontext`（`TopMemoryContext` 的子上下文）里：因为 `pg_backup_start` 返回后、`pg_backup_stop` 被调用之前，这些数据必须一直活着。第一次 `pg_backup_start` 时创建这个上下文；之后再开始一次备份时 `MemoryContextReset(backupcontext)` 重用；`pg_backup_stop` 结束时 `MemoryContextDelete(backupcontext)` 并把它置为 NULL。### 为什么 `BackupState` 要放在 `TopMemoryContext` 的子上下文里

`pg_backup_start` 与 `pg_backup_stop` 是两次独立的 SQL 调用：中间隔着的可能是一个外部工具拷完整个数据目录所花的几十分钟。普通的事务级内存上下文早就被释放了，所以这份状态必须挂在一个活得足够久的地方 —— `TopMemoryContext` 的子上下文 `backupcontext`。它不随事务提交或回滚释放，只在 `pg_backup_stop` 成功结束时 `MemoryContextDelete`。若中间出错（比如客户端断开），退出钩子 `do_pg_abort_backup` 会把共享计数减回去，但内存上下文要等下一次 `pg_backup_start` 时 `MemoryContextReset` 重用 —— 源码注释明说「出错时内存会泄漏在这个上下文里，直到下一次调用 start」。

### `tablespace_map` 的格式

它是一份文本，每行 `OID 路径`。路径里的反斜杠、换行、回车在写入前会被加一个反斜杠转义（否则恢复时无法正确还原）。OID 是 `pg_tblspc` 目录下的条目名（只认十进制正整数的名字）。路径是 `readlink` 得到的符号链接目标（绝对路径）；若目标位于数据目录之内，还会另外记录一个相对路径供 `tablespaces` 列表使用。恢复时这份文本会被写进备份目录下的同名文件，由恢复流程据此重建 `pg_tblspc` 下的链接。

### `XLOG_BACKUP_END` 记录的内容

它非常小：只有主数据区里一个 `XLogRecPtr` —— 就是备份的 `startpoint`。重放时（`xlogrecovery.c` 里的 `xlogrecovery_redo`）读到它，把记录里带的 startpoint 与 `backupStartPoint` 比较：相等则说明「这就是我这次备份的结束记录」，把 `backupEndPoint` 设为当前 LSN，下一次 `CheckRecoveryConsistency` 就会做结束备份的处理（更新控制文件、清 `backupEndRequired` 等）。若不等，只记一条 DEBUG 日志说看到了别的备份的结束记录。

## 机制是什么




对 base backup 而言，外部工具需要一对可配对的开始/结束操作：开始时取得 restore 所需起点信息、强制建立正确 checkpoint/FPI 边界并生成 `backup_label` 所需状态；结束时取得 stop LSN、timeline、label 与 tablespace map，并可选等待归档。SQL 函数 `pg_backup_start` / `pg_backup_stop` 只做接口适配；实际协调工作由 `xlog.c` 的 `do_pg_backup_start` / `do_pg_backup_stop` 完成。`xlogfuncs.c` 明确说明 `pg_backup_stop` 返回的 `backup_label` 与 `tablespace_map` 由调用者写入备份目标目录，数据库端不会替外部工具写这两个文件。

本页只负责**面向 SQL/运维的备份接口和回调生命周期**，不讲 WAL writer 如何缓存、写文件或 flush（b01），也不讲 restore/recovery 从 archive 取回 WAL 的流程（b03）。`pg_walfile_name` 也不只是备份工具的附属：它把给定 LSN 映射到当前 timeline 与 segment 大小下的 WAL 文件名，不切段、不归档、不下载，也不验证目标文件是否已经存在。

归档侧是另一条独立链路，**不在本页展开**。`archive_command` 与 `archive_library` 是同一个归档出口的两种实现选择（同时设置会被拒绝），由 archiver 进程按 `.ready` 状态调用模块回调执行——那套状态机、重试策略与回调异常处理属 `i10-archive-and-base-backup` 的机制范围，本页只负责 SQL 侧的备份起止与WAL 文件名换算。本页提到的「归档完成」仅指 `pg_backup_stop(waitforarchive => true)` 会等待所需 WAL 段被归档，不表示归档目标一定已持久保存。

备份接口要做的事可以归纳为「把一段不确定的、正在变化的时间窗口，变成 WAL 能描述的一段确定区间」：开始点是 checkpoint 的 redo 位置，结束点是一条 `XLOG_BACKUP_END` 记录的 LSN（主库）或 `minRecoveryPoint`（备库）。窗口之内，数据页可能在变；但因为强制整页写入，备份拷到的任何一个不完整的页，都能在重放时被 WAL 里的整页镜像覆盖成正确的版本。窗口之外（开始之前）的页，由强制 checkpoint 保证已经是干净的。

对 base backup 而言，外部工具需要一对可配对的开始/结束操作：开始时取得 restore 所需起点信息、强制建立正确 checkpoint/FPI 边界并生成 `backup_label` 所需状态；结束时取得 stop LSN、timeline、label 与 tablespace map，并可选等待归档。SQL 函数 `pg_backup_start` / `pg_backup_stop` 只做接口适配；实际协调工作由 `xlog.c` 的 `do_pg_backup_start` / `do_pg_backup_stop` 完成。`xlogfuncs.c` 明确说明 `pg_backup_stop` 返回的 `backup_label` 与 `tablespace_map` 由调用者写入备份目标目录，数据库端不会替外部工具写这两个文件。

还需要理解 `pg_backup_start` 返回的是**什么 LSN**：它返回 `backup_state->startpoint`，即刚做的那个 checkpoint 的 redo 位置 —— 恢复从备份起手时，需要从这条 checkpoint 开始重放，所以起点必须是它的 redo，而不是 checkpoint 记录本身的位置。而 `checkpointloc`（checkpoint 记录的位置）也会写进 label，供恢复时定位那条 checkpoint 记录。两者相差很远（在线 checkpoint 的 redo 点指向一条更早的 `XLOG_CHECKPOINT_REDO` 记录，见 b02）。

再一个是「备份的起点为什么要唯一」。备份历史文件名里包含起点的段号与偏移，若两个并发备份拿到同一个起点，它们的结束记录（各带一个 startpoint）就分不清是谁的，历史文件名也会相撞。`lastBackupStart` 的比较就是为此：拿不到唯一起点就重新 checkpoint。

## 怎么实现的


1. **开始函数校验 session 状态并建立长生命周期数据。** `pg_backup_start` 把 SQL label 转成 C 字符串，调用 `get_backup_status()` 拒绝同一 session 已经运行的另一个 backup；`backup_state` 与 `tablespace_map` 放入 `TopMemoryContext` 子级的 `backupcontext`，因为它们要跨 SQL 调用存活到 `pg_backup_stop`。然后注册 persistent abort handler，调用 `do_pg_backup_start`，返回 startpoint LSN。
2. **底层 start 在共享 WAL 状态中置位。** `do_pg_backup_start` 在所有 WAL insertion locks 持有期间递增 `runningBackups`，以与 `XLogInsertRecord` 互锁；这确保在线备份期间启用 full-page writes，且强制 checkpoint 先清掉可能被拷走但没有相应 WAL 的脏页。它在主库侧先切 WAL segment，之后发 `CHECKPOINT_FORCE | CHECKPOINT_WAIT`（可按 fast 请求加 `CHECKPOINT_FAST`），读取 checkpoint location、redo startpoint、timeline 和 full-page-writes 状态，再构造 tablespace map 与 backup state。失败路径由 `PG_ENSURE_ERROR_CLEANUP(do_pg_abort_backup, ...)` 撤销 running-backup 状态。
3. **stop 校验与解除 session backup 状态。** SQL `pg_backup_stop` 要求当前 session 状态为 `SESSION_BACKUP_RUNNING`，再调 `do_pg_backup_stop`。底层在 WAL insertion lock 保护下递减 `runningBackups` 并清 `sessionBackupState`；注释强调这段不能插入 `CHECK_FOR_INTERRUPTS()`，否则异常退出可能让共享计数与 session 状态不一致。
4. **主库与 standby 的停止信息不同。** 主库写 `XLOG_BACKUP_END`，以 startpoint 与 segment 切换形成可识别的结束位置，再建立 backup history 文件；可选 `waitforarchive` 等待相关 WAL segment 被归档。standby 不写 end-of-backup WAL record，返回 `pg_control` 的 minimum recovery point；同时验证 backup 期间没有 promotion，也检查恢复到的 WAL 都在 full_page_writes 保护下，否则报错并指出该备份不可用。
5. **SQL 返回后释放只属于接口层的内存。** `pg_backup_stop` 用 `backup_state->stoppoint`、label 与 tablespace map 组复合返回值，再将 session variables 置空并删除 `backupcontext`。start/stop 的配对约束由底层 `sessionBackupState` 执行；调用 `pg_backup_start` 后必须在同一 session 成功 stop，或使用 abort handler 清理。
6. **WAL 文件名函数只做位置换算。** `pg_walfile_name` 在 recovery 中拒绝调用；否则按 `wal_segment_size` 计算 segment number，再用 `GetWALInsertionTimeLine()` 与 `XLogFileName` 生成当前 insertion timeline 的 24 位文件名。邻近的 `pg_walfile_name_offset` 还返回段内 offset。函数不访问归档目录，也不检查传入 LSN 是否已写出。

并发边界是全局备份计数与每 session 状态两层：前者由 WAL insertion lock 保护，避免在线写 WAL 与开关 FPI 发生竞态；后者由当前调用 session 的备份状态管理。底层函数注释把权限检查明确交给 caller；SQL 权限则由常规 GRANT 机制控制。

1. **开始函数校验 session 状态并建立长生命周期数据。** `pg_backup_start` 把 SQL label 转成 C 字符串，调用 `get_backup_status()` 拒绝同一 session 已经运行的另一个 backup；`backup_state` 与 `tablespace_map` 放入 `TopMemoryContext` 子级的 `backupcontext`，因为它们要跨 SQL 调用存活到 `pg_backup_stop`。然后注册 persistent abort handler，调用 `do_pg_backup_start`，返回 startpoint LSN。
2. **底层 start 在共享 WAL 状态中置位。** `do_pg_backup_start` 在所有 WAL insertion locks 持有期间递增 `runningBackups`，以与 `XLogInsertRecord` 互锁；这确保在线备份期间启用 full-page writes，且强制 checkpoint 先清掉可能被拷走但没有相应 WAL 的脏页。它在主库侧先切 WAL segment，之后发 `CHECKPOINT_FORCE | CHECKPOINT_WAIT`（可按 fast 请求加 `CHECKPOINT_FAST`），读取 checkpoint location、redo startpoint、timeline 和 full-page-writes 状态，再构造 tablespace map 与 backup state。失败路径由 `PG_ENSURE_ERROR_CLEANUP(do_pg_abort_backup, ...)` 撤销 running-backup 状态。
3. **stop 校验与解除 session backup 状态。** SQL `pg_backup_stop` 要求当前 session 状态为 `SESSION_BACKUP_RUNNING`，再调 `do_pg_backup_stop`。底层在 WAL insertion lock 保护下递减 `runningBackups` 并清 `sessionBackupState`；注释强调这段不能插入 `CHECK_FOR_INTERRUPTS()`，否则异常退出可能让共享计数与 session 状态不一致。
4. **主库与 standby 的停止信息不同。** 主库写 `XLOG_BACKUP_END`，以 startpoint 与 segment 切换形成可识别的结束位置，再建立 backup history 文件；可选 `waitforarchive` 等待相关 WAL segment 被归档。standby 不写 end-of-backup WAL record，返回 `pg_control` 的 minimum recovery point；同时验证 backup 期间没有 promotion，也检查恢复到的 WAL 都在 full_page_writes 保护下，否则报错并指出该备份不可用。
5. **SQL 返回后释放只属于接口层的内存。** `pg_backup_stop` 用 `backup_state->stoppoint`、label 与 tablespace map 组复合返回值，再将 session variables 置空并删除 `backupcontext`。start/stop 的配对约束由底层 `sessionBackupState` 执行；调用 `pg_backup_start` 后必须在同一 session 成功 stop，或使用 abort handler 清理。
6. **WAL 文件名函数只做位置换算。** `pg_walfile_name` 在 recovery 中拒绝调用；否则按 `wal_segment_size` 计算 segment number，再用 `GetWALInsertionTimeLine()` 与 `XLogFileName` 生成当前 insertion timeline 的 24 位文件名。邻近的 `pg_walfile_name_offset` 还返回段内 offset。函数不访问归档目录，也不检查传入 LSN 是否已写出。

这里说的「本页不展开归档侧」需要解释一句：`archive_command` 与 `archive_library` 是同一个归档出口的两种实现，同时设置会被拒绝；archiver 进程按 `.ready` 文件的状态调用其中之一。`pg_backup_stop(waitforarchive => true)` 等的就是「这段 WAL 不再处于待归档状态」，它不关心归档具体怎么做的。归档状态机与重试策略属于另一组页面。

## 一次操作里数据怎么变


### 开始：从 SQL 到底层

`pg_backup_start(PG_FUNCTION_ARGS)`：取参数 `backupid`（text）与 `fast`（bool），`text_to_cstring` 转成 C 字符串；`get_backup_status()` 若为 `RUNNING` 就报错。接着准备 `backupcontext`：若还没有就 `AllocSetContextCreate(TopMemoryContext, "on-line backup context", ALLOCSET_START_SMALL_SIZES)`；否则清空两个指针并 `MemoryContextReset(backupcontext)`。切到该上下文里 `palloc0_object(BackupState)` 与 `makeStringInfo()`（表空间映射），切回原上下文。`register_persistent_abort_backup_handler()` 注册会话退出时的清理。然后调 `do_pg_backup_start(backupidstr, fast, NULL, backup_state, tablespace_map)`。返回 `backup_state->startpoint`。

`do_pg_backup_start`：`backup_started_in_recovery = RecoveryInProgress()`。若不在恢复中且 `!XLogIsNeeded()` → 报错「WAL level not sufficient for making an online backup」。若 `strlen(backupidstr) > MAXPGPATH` → 报错太长；若含 `
` 或 `
` → 报错。拷进 `state->name`。`WALInsertLockAcquireExclusive()`、`XLogCtl->Insert.runningBackups++`、`WALInsertLockRelease()`。进入 `PG_ENSURE_ERROR_CLEANUP(do_pg_abort_backup, BoolGetDatum(true))`：若 `!backup_started_in_recovery` 则 `RequestXLogSwitch(false)`。然后循环：`RequestCheckpoint(CHECKPOINT_FORCE | CHECKPOINT_WAIT | (fast ? CHECKPOINT_FAST : 0))`；在 `ControlFileLock` 共享锁下读 `checkPoint` → `state->checkpointloc`、`checkPointCopy.redo` → `state->startpoint`、`checkPointCopy.ThisTimeLineID` → `state->starttli`、`checkPointCopy.fullPageWrites` → 局部 `checkpointfpw`。若开始于恢复：检查 `lastFpwDisableRecPtr`，若 `!checkpointfpw || state->startpoint <= recptr` → 报错（备份期间重放了不带整页写入的 WAL，备份不可用）；并直接认定起点唯一。否则拿全部插入锁看 `lastBackupStart < state->startpoint`：是则更新 `lastBackupStart` 并认定唯一；不是就再来一轮（重新 checkpoint）。得到唯一起点后，扫 `pg_tblspc` 目录：只认名字是正整数的条目；符号链接要 `readlink` 并把路径中的 `\`、`
`、`
` 转义后以 `"%s %s
"` 追加到表空间映射；直接是目录的（`allow_in_place_tablespaces` 测试用）记为相对路径；同时把每个表空间填进 `tablespaces` 列表（如果有）。`FreeDir`；`state->starttime = time(NULL)`。出 `PG_ENSURE_ERROR_CLEANUP`。`state->started_in_recovery = backup_started_in_recovery`；最后 `sessionBackupState = SESSION_BACKUP_RUNNING`。

### 结束：两条路径

`pg_backup_stop(PG_FUNCTION_ARGS)`：取 `waitforarchive`；`get_call_result_type` 检查返回类型是复合；若状态不是 `RUNNING` → 报错「backup is not in progress」。调 `do_pg_backup_stop(backup_state, waitforarchive)`。然后 `backup_label = build_backup_content(backup_state, false)`，把 `stoppoint`、`backup_label`、`tablespace_map->data` 组成三列返回；`pfree(backup_label)`；把两个静态指针置空并 `MemoryContextDelete(backupcontext)`。

`do_pg_backup_stop(state, waitforarchive)`：`backup_stopped_in_recovery = RecoveryInProgress()`；非恢复且 `!XLogIsNeeded()` 报错。`WALInsertLockAcquireExclusive()`；断言 `runningBackups > 0` 后 `--`；`sessionBackupState = SESSION_BACKUP_NONE`；放锁（注释：这几步中间不能 `CHECK_FOR_INTERRUPTS()`，否则共享计数与会话状态可能不一致）。若 `state->started_in_recovery && !backup_stopped_in_recovery` → 报错「the standby was promoted during online backup」。

若此刻在恢复中：检查 `lastFpwDisableRecPtr`（若 `state->startpoint <= recptr` 报错）；在 `ControlFileLock` 下取 `state->stoppoint = ControlFile->minRecoveryPoint`、`state->stoptli = ControlFile->minRecoveryPointTLI`。否则（主库）：`XLogBeginInsert()`、`XLogRegisterData(&state->startpoint, sizeof)`、`state->stoppoint = XLogInsert(RM_XLOG_ID, XLOG_BACKUP_END)`；`state->stoptli = XLogCtl->InsertTimeLineID`；`RequestXLogSwitch(false)`；`state->stoptime = time(NULL)`；由 `startpoint` 算出历史文件名并写出 `build_backup_content(state, true)`；`CleanupBackupHistory()`。

最后 `waitforarchive` 且归档开启时：算最后一段 WAL 的文件名与历史文件名，循环 `XLogArchiveIsBusy`，每 1 秒醒来一次（`WaitLatch`），超过 5 次发一次 NOTICE，之后每 60 秒（翻倍）发一次 WARNING；等两者都不忙了发 NOTICE 结束。未开归档则发一条 NOTICE 提醒「需要自己确保 WAL 被拷走」。### 备份窗口里，WAL 记录多了什么

窗口从 `runningBackups` 加一之后开始，到减一之后结束。在这段时间里，`XLogInsertRecord` 计算的 `doPageWrites` 为真（见 b01），因此每次修改一个页时，如果这个页自上次检查点以来还没被整页记过，就要附上整页镜像。备份结束时 `runningBackups` 归零，此后修改的页只在检查点后的第一次才带镜像。换句话说，这个共享计数器改变的不只是「备份状态」，而是**WAL 的记录方式**；这也是它必须与插入路径严格互锁的原因。

## 边界与常见误解


- 以为 `pg_backup_start` 会拷贝文件：不会。它只做准备、返回起点 LSN；拷文件是外部工具（如 `pg_basebackup`）的事。
- 以为数据库会把 `backup_label` 写进备份目录：不会。`pg_backup_stop` 返回它的文本内容，由调用方写入。
- 以为可以在一个会话里同时开两个备份：不行。`pg_backup_start` 检查 `sessionBackupState`，已在运行时直接报错。
- 以为备份结束了标志就立刻清了：清 `runningBackups` 与 `sessionBackupState` 时持有全部插入锁，且中间不能有 `CHECK_FOR_INTERRUPTS()` —— 否则异常退出会留下不一致的共享计数。
- 以为开始备份只需要 `wal_level = minimal`：在线备份要求 `wal_level` 至少是 `replica`（`XLogIsNeeded`）。
- 以为备份期间只是「多写了一点 WAL」：关键是 `runningBackups > 0` 让 `doPageWrites` 为真（见 b01），于是每个被改的页都记整页镜像；再配合一个强制 checkpoint 清除开始前未写 WAL 的脏页。
- 以为两个并发备份可以共用一个起点：不行。`lastBackupStart` 的比较会迫使后来者重新 checkpoint，直到起点唯一。
- 以为备库上的备份与主库一样写结束记录：不一样。备库不写 `XLOG_BACKUP_END`、不写历史文件，终点取 `pg_control` 的 `minRecoveryPoint`。
- 以为备库上可以无条件做备份：如果备份期间重放了 `full_page_writes=off` 产生的 WAL，会报错说明备份不可用。
- 以为 `waitforarchive` 保证 WAL 已持久：它只等 `XLogArchiveIsBusy` 不再为真，即 archiver 认为这段不再待处理；不保证归档目标真的永久保存。
- 以为 `pg_walfile_name` 会检查这个 LSN 是否存在：不会。它只是按段大小与当前时间线做换算，恢复中还拒绝调用。

## 关键取舍


**开始在线备份时强制 checkpoint 与 FPI，而不是只返回一个 LSN。** 备份工具会并发复制数据页，页面可能恰好被写到一半而形成 torn page。源码注释说明，只有 backup interval 的首次 WAL 写入带 full-page image，redo 才能修复这种部分页；checkpoint 则保证开始点前的 dirty page 不会在 backup 期间被复制、却没有相应 WAL。代价是 backup start 可能触发较重的 checkpoint 与 WAL 切段；更轻的方案不能满足页面一致性约束。

**返回 label/map 内容而不直接创建文件。** `pg_backup_stop` 把 `backup_label` 与 `tablespace_map` 作为 SQL 结果返回，源码明确由调用者负责把文件写进将被 restore 的目录。放弃的是数据库端对所有备份工具输出路径的统一控制，换来备份接收器可写入自己的临时目录、远端对象存储或流式目标；替代方案会让 server 进程承担任意目标文件写入与权限管理。

**主库写 backup-end 记录并要求唯一 startpoint；standby 不写同类记录。** 主库要让后续 restore 能从 WAL/backup history 匹配该次备份，所以并发备份会通过 `lastBackupStart` 与再次 checkpoint 确保不同起点；注释承认替代方案是给每个 backup 生成独立唯一 ID，但当前认为多一次 checkpoint 成本可接受。standby 则没有正常 WAL insertion，依靠 `pg_control` 的 minimum recovery point；放弃的是相同历史文件/结束记录语义，因此其 backup stop 会额外验证 promotion 与 FPI 条件。真实分支 caller 即 `do_pg_backup_stop` 的 `RecoveryInProgress()` 判断。

**`pg_walfile_name` 拒绝 recovery 状态下调用，而不是尝试从 replay timeline 猜文件。** 函数明确 `ereport(ERROR)`，因为函数使用的是当前 WAL insertion timeline 与 segment size；恢复期间这不等于安全可用的读/archive timeline。放弃的是 standby 上查询任意 LSN 对应 WAL 文件名的便利，换来不让调用方误把本机 insertion filename 当成归档恢复文件。该回退由真实 caller `pg_walfile_name` 本体中的 recovery 检查执行。

**备份状态挂在会话上（`TopMemoryContext` 子上下文）而不是每次 SQL 调用独立。** 源码事实：`pg_backup_start` 把 `backup_state` 与 `tablespace_map` 放进跨调用存活的 `backupcontext`，并注册 persistent abort handler；`pg_backup_stop` 结束时才删除该上下文。放弃的是「无状态、每次调用各取所需」的简单接口形态——那要求调用者自己保管 startpoint 与 tablespace map，而外部备份工具通常在两个进程/两段脚本里分别执行 start 与 stop，状态无处安放。代价是 server 必须为每个会话维护这份内存，并在会话异常退出时靠 abort handler 撤销 `runningBackups` 计数；若只在正常 stop 路径递减，客户端中途断开就会让进程永久处于备份中状态。

- **用一对 SQL 函数而不是让工具直接读控制文件**：工具只需调开始、拷文件、调结束；起点、检查点、时间线这些内部状态由数据库给。代价是必须同一会话配对调用，并有退出钩子兜底。
- **备份期间强制整页写入**：让备份不依赖「拷到的页是完整的」这个假设。代价是备份期间 WAL 体量明显增大。
- **强制 checkpoint 并确保起点唯一**：保证开始点之前没有未写 WAL 的脏页，且并发备份各有不同的起点（历史文件名也因而不冲突）。代价是开始备份可能要多做一次 checkpoint。
- **`runningBackups` 要在全部插入锁下改**：与 `XLogInsertRecord` 读 `doPageWrites` 的时机互锁；代价是一个全局计数要拿所有锁。
- **备库备份用 `minRecoveryPoint` 而不是写结束记录**：备库不能写 WAL；代价是终点不如主库精确，且要额外检查备份期间有没有 promotion、有没有不带整页写入的 WAL。
- **`waitforarchive` 只等 archiver 状态**：不保证归档目标真的持久；这是接口能力的边界。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_start` | SQL 开始接口：拒绝重复 session backup、创建跨调用存活的 `BackupState`/tablespace map、注册 abort 清理回调并调用底层 start |
| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_stop` | SQL 结束接口：要求该 session 正在 backup，调用底层 stop，打包 stop LSN/label/map 返回值并销毁 session backup 内存上下文 |
| `src/backend/access/transam/xlogfuncs.c` | `pg_walfile_name` | 将给定 LSN 用当前 segment 大小和 insertion timeline 换算成文件名；recovery 时明确拒绝，并不执行归档操作 |

| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_start` | SQL 入口：校验会话状态、准备内存上下文 |
| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_stop` | SQL 入口：调用底层、组装三列返回值 |
| `src/backend/access/transam/xlog.c` | `do_pg_backup_start` | 置 runningBackups、强制 checkpoint、取起点 |
| `src/backend/access/transam/xlog.c` | `do_pg_backup_stop` | 清计数、写结束记录或取最小恢复点、等待归档 |
| `src/backend/access/transam/xlog.c` | `do_pg_abort_backup` | 出错或退出时的清理回调 |
| `src/backend/access/transam/xlogbackup.c` | `build_backup_content` | 生成 backup_label 或历史文件的内容 |
| `src/backend/access/transam/xlogfuncs.c` | `pg_walfile_name` | LSN 到 WAL 文件名的换算 |
| `src/include/access/xlogbackup.h` | `BackupState` | 一次备份的簿记结构 |

## 参考



- [PostgreSQL 文档：基础备份 SQL 函数](https://www.postgresql.org/docs/current/functions-admin.html) —— `pg_backup_start` / `pg_backup_stop` 的用户可见调用契约
- [PostgreSQL 文档：连续归档与基础备份](https://www.postgresql.org/docs/current/continuous-archiving.html) —— backup label、WAL 归档与恢复所需关系
- [PostgreSQL 官方源码：xlogfuncs.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogfuncs.c) —— SQL 接口适配与 session 状态管理

- [PostgreSQL 官方文档：pg_backup_start](https://www.postgresql.org/docs/current/functions-admin.html)
- [PostgreSQL 官方文档：连续归档与 PITR](https://www.postgresql.org/docs/current/continuous-archiving.html)
- [PostgreSQL 源码：xlogfuncs.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogfuncs.c)
- [PostgreSQL 源码：xlogbackup.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogbackup.c)

- [PostgreSQL 官方文档：pg_backup_stop](https://www.postgresql.org/docs/current/functions-admin.html)
- [PostgreSQL 官方文档：pg_walfile_name](https://www.postgresql.org/docs/current/functions-admin.html)
- [PostgreSQL 源码：xlogbackup.h](https://github.com/postgres/postgres/blob/master/src/include/access/xlogbackup.h)
- [PostgreSQL 官方文档：base backup 与备份标签](https://www.postgresql.org/docs/current/backup-basebackup.html)

## 与主核 / AI 的关系


暂无直接对应。

在线备份是「在数据持续变化时取得一份一致副本」的经典问题。PostgreSQL 的解法是：先把「从现在开始，每个被改的页都写全量镜像」这个开关打开，再取一个干净的时间点作为起点 —— 于是备份窗口内的所有变化都可以由 WAL 重建。它不需要停下来，也不需要快照式文件系统。

