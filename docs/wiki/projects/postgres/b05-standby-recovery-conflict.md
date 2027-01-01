---
project: postgres
feature: standby-recovery-conflict
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/standby.c
    symbols: [InitRecoveryTransactionEnvironment, ResolveRecoveryConflictWithSnapshot]
---

# 热备恢复冲突

<figure class="wiki-viz" data-viz="postgres-b05-standby-recovery-conflict" data-kind="flow-chart" data-title="热备恢复冲突：快照、锁与缓冲页的等待与取消"></figure>

## 一句话职责


热备冲突处理协调 startup 的 WAL 恢复推进与 standby 查询所持事务快照、对象锁等资源之间的不兼容状态。

恢复记录有时要求回收某一快照之前的版本、删除数据库/表空间，或取得与查询冲突的锁；primary 上这些动作可以等待或按事务语义继续，但 standby 上恢复必须追赶 WAL。冲突管理维护恢复进程的事务跟踪环境，并按冲突类型查找阻塞查询，等待到策略期限后通知取消相应 backend、记录冲突等待。

## 先讲个场景


热备（hot standby）上的查询与主库上不一样：主库上你删掉一行，别人要读它就得等锁；主库上你 `DROP DATABASE`，别人连不上就会失败。热备上这些操作不是由普通后端执行的，而是由启动进程「重放 WAL」来完成的。当重放到「删除这些旧版本」的那条记录时，可能有一个只读查询正拿着旧快照在读那些行；当重放到「删除这个数据库」时，可能有一堆空闲连接正连着它。
重放不能因此停下来等 —— 主库在继续产生 WAL，等下去延迟只会越积越多；但也不能一看到可能冲突就把所有查询都取消，那热备就没法用了。PostgreSQL 的做法是**先等一会儿**：从收到 WAL 的时刻起算，给查询一个延迟上限（默认 30 秒），在它之内重放暂停、等查询自己结束；超过这个上限，就通知挡路的后端取消它的查询或断开连接，然后继续重放。
这一页讲的就是这套「恢复冲突」的机制：怎么判定谁挡了路、等待与超时是怎么算的、信号怎么送达、以及几类冲突（快照、锁、缓冲页、表空间、数据库）各自有什么不同的处理。WAL 的读取与重放本身在 b03，读取器在 b04。

## 数据结构长什么样


### 恢复事务环境：两张哈希表

`InitRecoveryTransactionEnvironment` 为启动进程建立了两张哈希表：`RecoveryLockHash` 的键是 `xl_standby_lock`（xid、dbOid、relOid），值是 `RecoveryLockEntry`（多一个 `next` 指针）；`RecoveryLockXidHash` 的键是 `TransactionId`，值是 `RecoveryLockXidEntry`，里面存着该事务所有锁链的头。用一张表按键查、另一张表按事务串起来，既能在「重放一条加锁记录」时快速判断有没有，又能在「这个事务结束了」时一次释放它的全部锁。

这个环境还做了两件让启动进程「像一个正常事务」的事：调 `SharedInvalBackendInit(true)` 把自己注册成只发不收的失效消息参与者；用 `VirtualXactLockTableInsert` 给自己分配一个虚拟事务号并登记。这样别的进程可以在 `pg_locks` 里看到启动进程、可以等它持有的锁，失效消息也能被正常广播。

### 冲突原因枚举与位掩码

`RecoveryConflictReason` 列出了一组原因：`RECOVERY_CONFLICT_DATABASE`、`TABLESPACE`、`LOCK`、`SNAPSHOT`、`LOGICALSLOT`、`BUFFERPIN`、`BUFFERPIN_DEADLOCK`、`STARTUP_DEADLOCK`。每个原因对应 `PGPROC` 里 `pg_atomic_uint32 pendingRecoveryConflicts` 的一个位。发出信号时先在 `ProcArrayLock` 下核对目标 pid 仍是同一个进程，再 `pg_atomic_fetch_or_u32` 置位，然后 `SendProcSignal(pid, PROCSIG_RECOVERY_CONFLICT, procNumber)` 戳一下。后端收到后在中断处理里读这个掩码，按位决定怎么反应。

### 等待相关的状态

`standbyWait_us` 是文件内的一个静态变量，初值 1000 微秒，每次等待翻倍、封顶一秒，并在开始等一个新的虚拟事务时重置。三个 `volatile sig_atomic_t` 标志 `got_standby_deadlock_timeout`、`got_standby_delay_timeout`、`got_standby_lock_timeout` 由定时器处理函数（`StandbyDeadLockHandler`、`StandbyTimeoutHandler` 等）置位，等待者醒来后据此判断是「到延迟上限了」还是「死锁检查时间到了」。

### 与冲突相关的配置

`max_standby_archive_delay` 与 `max_standby_streaming_delay`（都是毫秒，默认 30000）、`log_recovery_conflict_waits`（是否记录等待）、以及通用的 `DeadlockTimeout`。另有一个 `GetXLogReceiptTime` 提供「最近一次收到 WAL 的时刻」与「它是否来自流」，这是延迟上限的时间基准。### 为什么用「虚拟事务号」而不是进程号

等待的单位是虚拟事务号，而不是进程号。原因有两个：一个后端在同一时刻可能开着几个事务（不同库、不同会话的预备事务），进程号分不清是哪个事务在挡路；而虚拟事务号在事务结束时就会失效，等待者靠「能不能拿到它的锁」就能知道它结束没有，不需要轮询进程表。虚拟事务锁由锁管理器统一管理，所以等待本身就是一次普通的锁等待，能在锁视图里看到。

### 等待时的三种唤醒来源

在 `ProcWaitForSignal` 上睡着的等待者可能被三样东西叫醒：被等的锁或 pin 被放掉（正常路径）、到延迟上限的定时器、到死锁检查时间的定时器。前一种走的是锁管理器或缓冲池的唤醒机制；后两种是超时系统调用处理函数，只置一个静态标志。醒来后代码按「哪个标志被置上」分支 —— 这就是为什么需要三个 `volatile sig_atomic_t`，而不是靠返回值。

## 机制是什么



恢复记录有时要求回收某一快照之前的版本、删除数据库/表空间，或取得与查询冲突的锁；primary 上这些动作可以等待或按事务语义继续，但 standby 上恢复必须追赶 WAL。冲突管理维护恢复进程的事务跟踪环境，并按冲突类型查找阻塞查询，等待到策略期限后通知取消相应 backend、记录冲突等待。

本页仅负责 standby 冲突判定后的等待、取消与日志，不负责 WAL 记录读取、恢复 redo 本身（b03/b04），也不负责 replication slot 的生命周期管理（见 i02）。`ResolveRecoveryConflictWithSnapshot` 根据 WAL 中的 snapshot conflict horizon 找到仍可能看到被清理 XID 的 backend；这一 horizon 由恢复记录调用方基于实际变更提供，不是全库无条件取消所有读事务。

这套机制可以概括成三句话：**判定**靠一个数值边界（快照用 xmin 与 horizon 比较，锁用锁冲突查询，缓冲页用「谁捏着 pin」的自查）；**等待**靠一个以「收到 WAL 的时刻」为基准的上限，在它之内重放暂停；**执行**靠一个位掩码加一次信号，由对方自己决定报错还是无视。三类冲突的差别只在「怎么判」与「等不等」上：快照与锁可以等，表空间与数据库删除不能等。

这套机制有一个容易被忽视的前提：**冲突的判定必须发生在「重放会改变别人可见性」的那一刻**。比如清理一条死元组，只有在它会被删除时才需要保证没有人的快照还看得见它；而「谁在 30 秒前开始了一个查询」这种信息并不需要在每个后端里维护 —— 只要在需要时去问一次进程数组，看谁的 `xmin` 还没越过边界就够了。于是整个设计里没有任何「记录着谁在看什么」的数据结构，只有一张随时可查的进程数组。判定是**查询式**的，不是**登记式**的，这省掉了大量同步开销。

第二点是等待的上限只与「WAL 的到达时间」有关。这意味着：如果主库闲着不产生 WAL，热备的查询可以永远不被取消（没有新的上限被设定）；只有主库在持续写入、重放持续落后，延迟上限才会不断逼近。这种以「落后程度」为预算的做法，让空闲的热备对只读查询几乎无损。

## 怎么实现的



1. `InitRecoveryTransactionEnvironment` 为 startup 建立 RecoveryLockHash 与按 XID 串接锁项的 RecoveryLockXidHash，初始化 shared invalidation，并给 startup 注册虚拟事务 ID。恢复事务可持有锁/发出 invalidation，故需要让锁管理器能识别它。
2. redo 决定冲突类型和范围后，快照冲突入口将 `snapshotConflictHorizon` 与数据库 OID 交给 `GetConflictingVirtualXIDs`，再调用 `ResolveRecoveryConflictWithVirtualXIDs` 逐个等待冲突虚拟事务退出。无效 horizon 表示无需冲突，直接返回。
3. 等待时间由 WAL receipt 时间与来源决定：streaming 与 archive 使用不同配置的最大延迟；负值表示无限等待。等待以逐步增加的睡眠避免忙轮询，若到达限制则通过 recovery-conflict 信号通知冲突 backend 取消，并继续等待其退出。
4. 可选日志在等待超过 `DeadlockTimeout` 后记录冲突类型和 backend PID；后台显示可标注 waiting。数据库删除冲突走另一条路径，因单纯等活跃事务无法处理 idle session，所以持有删除锁后直接反复发信号直至 backend 退出。
5. 冲突解决完成后清除等待显示；关闭恢复事务环境时将已跟踪事务标为结束、释放 standby 跟踪的锁，并销毁 hash 表与虚拟事务入口。

1. `InitRecoveryTransactionEnvironment` 为 startup 建立 RecoveryLockHash 与按 XID 串接锁项的 RecoveryLockXidHash，初始化 shared invalidation，并给 startup 注册虚拟事务 ID。恢复事务可持有锁/发出 invalidation，故需要让锁管理器能识别它。
2. redo 决定冲突类型和范围后，快照冲突入口将 `snapshotConflictHorizon` 与数据库 OID 交给 `GetConflictingVirtualXIDs`，再调用 `ResolveRecoveryConflictWithVirtualXIDs` 逐个等待冲突虚拟事务退出。无效 horizon 表示无需冲突，直接返回。
3. 等待时间由 WAL receipt 时间与来源决定：streaming 与 archive 使用不同配置的最大延迟；负值表示无限等待。等待以逐步增加的睡眠避免忙轮询，若到达限制则通过 recovery-conflict 信号通知冲突 backend 取消，并继续等待其退出。
4. 可选日志在等待超过 `DeadlockTimeout` 后记录冲突类型和 backend PID；后台显示可标注 waiting。数据库删除冲突走另一条路径，因单纯等活跃事务无法处理 idle session，所以持有删除锁后直接反复发信号直至 backend 退出。
5. 冲突解决完成后清除等待显示；关闭恢复事务环境时将已跟踪事务标为结束、释放 standby 跟踪的锁，并销毁 hash 表与虚拟事务入口。

再补两处实现上的细节。第一，冲突的「判定」完全在 redo 一侧：`standby.c` 里的入口函数信任调用方给的 horizon 或锁标签，自己不分析记录内容；所以「哪些记录会产生冲突」这件事散落在各资源管理器的重做代码里，而「产生了冲突怎么办」集中在这一个文件。第二，`SignalRecoveryConflictWithVirtualXID` 在 `ProcArrayLock` 下先按 vxid 找到对应的 `PGPROC`、取它的 pid，置位后再发信号；若 vxid 已经不在（对方刚好结束）就什么也不做。这种「找不到就算了」的处理让等待循环无需担心竞态。

另外几点值得留意。衔接上，冲突入口由各资源管理器的重做代码调用，例如堆表的 vacuum 清理记录会传一个 horizon；调用方拿到的 `snapshotConflictHorizon` 来自生成这条 WAL 时对可见性的判断，所以恢复端并不重新计算「哪些行会消失」。

关于时间基准：`GetXLogReceiptTime` 给出的是最近一次从外部收到 WAL 的时间，而不是「重放到这一条的时间」。若是流复制，它由 walreceiver 每次收到数据时更新；若是归档恢复，则从读文件时更新。于是 `GetStandbyLimitTime` 返回的是一个绝对时间戳，等待循环只需拿当前时间与它比较。

关于等待的显示与日志：只在 `report_waiting` 为真且「开了等待日志或更新进程标题」时才取起始时间 —— 否则不取，省一次时钟调用。进程标题在等了 500 毫秒之后加上 `waiting` 后缀（源码注释说这个数是硬编码的），日志则在超过 `deadlock_timeout` 之后记一条，等结束再记一条「等待已结束」。

关于死锁：启动进程拿着缓冲页的 pin 去等锁、而持锁者又要等那个页，就会死锁。`CheckRecoveryConflictDeadlock` 是热备上后端的**早期检测**：它在后端准备睡在一个锁上之前就先看「我是不是捏着让恢复在等的那个页」，是的话立刻报错，不等超时。注释自己承认这个检测是悲观的（无法确认真的会死锁），但出错概率很低。

## 一次操作里数据怎么变


### 一次快照冲突的完整过程

重放到一条清理旧版本的记录，redo 逻辑（比如堆表的 vacuum 清理）算出这条记录会抹掉哪些事务留下的版本，把这些事务号的上界作为 `snapshotConflictHorizon` 传给 `ResolveRecoveryConflictWithSnapshot`。后者先看这个值是否有效 —— 无效说明这条记录不影响可见性（例如只是冻结一个 xmax），直接返回。有效则调 `GetConflictingVirtualXIDs(horizon, locator.dbOid)`：在 `ProcArrayLock` 共享锁下遍历所有活跃后端，跳过已准备事务和其他库的后端，取每个后端的 `xmin`；`xmin` 有效且不晚于 horizon 的，把它的虚拟事务号放进结果数组。

然后进入 `ResolveRecoveryConflictWithVirtualXIDs`：对数组里每个 vxid，先重置睡眠时长，再循环 `VirtualXactLock(vxid, false)` —— 这个函数尝试拿对方的虚拟事务锁，对方还在就返回假。拿不到时 `WaitExceedsMaxStandbyDelay` 检查：先处理中断，再看当前时间是否已超过 `GetStandbyLimitTime()` 算出的上限；没超就按 `standbyWait_us` 睡一觉并翻倍。超了则调 `SignalRecoveryConflictWithVirtualXID(vxid, RECOVERY_CONFLICT_SNAPSHOT)` 置位并发信号，然后睡 5 毫秒，再试。

与此同时，被通知的后端在中断点看到自己的 `pendingRecoveryConflicts` 里有快照冲突那一位，就报错「canceling statement due to conflict with recovery」。它的事务（或当前语句）结束后，虚拟事务号失效，`VirtualXactLock` 成功，启动进程跳到下一个。等完之后，如果之前记过日志，再记一条「等待已结束」；若改过进程标题，把 `waiting` 后缀去掉。若开了逻辑解码且这是目录表，还会调 `InvalidateObsoleteReplicationSlots` 让仍持有旧 horizon 的槽失效。

### 一次锁冲突与缓冲页冲突

锁冲突走的是另一条路：启动进程在 `ProcSleep` 里排队等一把锁，等待中会调 `ResolveRecoveryConflictWithLock`。它先看当前时间是否已过上限：过了就直接查出所有持有冲突锁的后端（`GetLockConflicts`）并按锁冲突取消；没过则装上两个定时器（到上限的 `STANDBY_LOCK_TIMEOUT`、到 `DeadlockTimeout` 的 `STANDBY_DEADLOCK_TIMEOUT`），然后 `ProcWaitForSignal` 睡下。醒来若是死锁定时器，就通知持锁者去查死锁（原因 `RECOVERY_CONFLICT_STARTUP_DEADLOCK`）；若是上限定时器，就回到上层再判一次。

缓冲页冲突由 `LockBufferForCleanup` 触发：启动进程要清理一个页（比如把它截断），必须等所有 pin 都放掉。`ResolveRecoveryConflictWithBufferPin` 同样装上两个定时器然后睡。到上限时调 `SendRecoveryConflictWithBufferPin` —— 它给**所有**后端发信号（`SignalRecoveryConflictWithDatabase(InvalidOid, reason)`），因为启动进程并不知道是谁捏着那个页；每个后端收到后检查自己是否 `HoldingBufferPinThatDelaysRecovery()`，是的话报错。到死锁定时器则发另一种原因，让持 pin 的后端检查自己是否陷入了与恢复的死锁。

### 表空间与数据库冲突

`ResolveRecoveryConflictWithTablespace` 拿 `GetConflictingVirtualXIDs(InvalidTransactionId, InvalidOid)` —— 无效的 limitXmin 表示「所有有快照的后端都算」，因为删除表空间不可回滚，必须把所有可能往那里写临时文件的人都赶走。`ResolveRecoveryConflictWithDatabase` 更直接：它不等待事务，而是在 `CountDBBackends(dbid) > 0` 的循环里不断发信号、每次睡 10 毫秒，直到该库的连接数归零。原因是空闲会话也会挡住数据库删除，而只等事务结束对它们无效。### 结束时的清理

`ShutdownRecoveryTransactionEnvironment` 把恢复事务环境拆掉：`ExpireAllKnownAssignedTransactionIds` 把所有跟踪中的事务标成结束，`StandbyReleaseAllLocks` 释放它们持有的全部锁，然后销毁两张哈希表并 `VirtualXactLockTableCleanup`。注释强调这个函数在启动进程退出时也必须调 —— 否则那些被跟踪事务持有的锁不会释放，会挡住还没退出的其他进程。

## 边界与常见误解


- 以为热备上只要重放到一条删除记录就会取消所有查询：只有快照 `xmin` 落在 `snapshotConflictHorizon` 之内的后端才冲突；horizon 无效的记录根本不产生冲突。
- 以为 `max_standby_*_delay` 是「已经等了多久」：它是「落后 WAL 多久」—— 上限 = 最近收到 WAL 的时刻 + 该延迟。
- 以为延迟上限是无限的默认值：默认 30 秒，只有显式设为负值才是无限等待。
- 以为被信号通知的后端立刻报错：信号只是置位并戳一下；后端要到下一个中断检查点才处理，缓冲页冲突还要先确认自己确实捏着那个页。
- 以为启动进程在等待时不会出现在锁视图里：它注册了虚拟事务号并真的在等锁，在 `pg_locks` 里能看到。
- 以为锁冲突与快照冲突用同一套等待：快照冲突是在 `ResolveRecoveryConflictWithVirtualXIDs` 里睡眠轮询；锁冲突与缓冲页冲突是在 `ProcWaitForSignal` 上用定时器唤醒。
- 以为数据库删除会等事务结束：不会。它直接反复发信号把该库的所有连接赶走，包括空闲的。
- 以为启动进程在等锁时不会死锁：会。所以有 `RECOVERY_CONFLICT_STARTUP_DEADLOCK` 与 `CheckRecoveryConflictDeadlock` 这套早期检测。
- 以为等待期间可以随便发信号：源码注释明确说发过信号后要睡一小会儿，避免在负载重时把不响应的后端淹没。

## 关键取舍


- **按 WAL 冲突 horizon 精确找快照，而非见恢复记录就取消查询（源码事实）**：仅可能受删除/清理影响且快照仍覆盖 horizon 的事务进入候选；无效 horizon 不做处理。粗暴取消所有查询会降低 standby 可用性且扩大恢复影响面。
- **允许延迟恢复推进，超过时间再取消读者（源码事实）**：按 archive/stream 的 WAL 接收时点计算等待上限，避免正常查询与恢复争用时立即中断查询；代价是在延迟期内 redo 暂停，standby replay lag 增加。设无限等待则保留查询但恢复可能永不推进。
- **数据库级冲突不用虚拟事务等待队列（源码事实）**：`ResolveRecoveryConflictWithDatabase` 指出 idle session 也会阻塞数据库删除，因此直接强制结束该数据库连接。若只等待活动事务完成，空闲连接可能令恢复永久卡住；过于激进则会立即断开所有相关连接。

- **按 WAL 冲突 horizon 精确找快照，而非见恢复记录就取消查询（源码事实）**：仅可能受删除/清理影响且快照仍覆盖 horizon 的事务进入候选；无效 horizon 不做处理。粗暴取消所有查询会降低 standby 可用性且扩大恢复影响面。
- **允许延迟恢复推进，超过时间再取消读者（源码事实）**：按 archive/stream 的 WAL 接收时点计算等待上限，避免正常查询与恢复争用时立即中断查询；代价是在延迟期内 redo 暂停，standby replay lag 增加。设无限等待则保留查询但恢复可能永不推进。
- **数据库级冲突不用虚拟事务等待队列（源码事实）**：`ResolveRecoveryConflictWithDatabase` 指出 idle session 也会阻塞数据库删除，因此直接强制结束该数据库连接。若只等待活动事务完成，空闲连接可能令恢复永久卡住；过于激进则会立即断开所有相关连接。
- **缓冲页冲突只能广播**：启动进程不知道是谁捏着 pin，只能通知所有后端各自自查。代价是多数被通知者是无辜的。
- **睡眠指数退避、封顶一秒**：避免忙轮询，也避开某些平台上 `pg_usleep` 不可被打断的问题。代价是「该取消」的时刻最多晚一秒才被察觉。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/storage/ipc/standby.c` | `InitRecoveryTransactionEnvironment` | 初始化 startup 恢复事务跟踪、锁哈希和虚拟事务身份 |
| `src/backend/storage/ipc/standby.c` | `ResolveRecoveryConflictWithSnapshot` | 按 XID horizon 找出可能阻碍 redo 的 standby 查询并等待/取消 |

| `src/backend/storage/ipc/standby.c` | `ResolveRecoveryConflictWithSnapshot` | 快照冲突入口，按 horizon 找后端 |
| `src/backend/storage/ipc/standby.c` | `ResolveRecoveryConflictWithVirtualXIDs` | 逐个等待并超时发信号 |
| `src/backend/storage/ipc/standby.c` | `GetStandbyLimitTime` | 由 WAL 接收时刻算延迟上限 |
| `src/backend/storage/ipc/standby.c` | `ResolveRecoveryConflictWithLock` | 锁冲突：定时器等锁或通知查死锁 |
| `src/backend/storage/ipc/procarray.c` | `GetConflictingVirtualXIDs` | 按 xmin 与 horizon 挑出冲突后端 |
| `src/backend/storage/ipc/procarray.c` | `SignalRecoveryConflictWithVirtualXID` | 置位 pendingRecoveryConflicts 并戳信号 |
| `src/include/storage/standby.h` | `RecoveryConflictReason` | 冲突原因枚举（对应位掩码的位） |

## 与主核 / AI 的关系


暂无直接对应。该机制是只读热备节点的恢复与查询协调，不应直接映射为主核常规事务锁等待或 replication slot 管理。

热备的恢复冲突是「两个进度不同的进程共享同一份数据」这一问题的典型样本：读的一方要看到一致的过去，写的一方必须往前走。解法不是让一方永远等，也不是让一方永远被杀，而是给等待设一个**基于落后程度**的预算，并把「谁被影响」精确到最小的集合。这套思路对任何「复制 + 只读副本」的系统都适用。

## 参考


- [PostgreSQL 文档：热备冲突处理](https://www.postgresql.org/docs/current/hot-standby.html#HOT-STANDBY-CONFLICT) —— 说明恢复冲突类别、延迟和取消行为。
- [PostgreSQL 官方源码：standby.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/standby.c) —— 支撑冲突虚拟事务等待、时间限制与日志实现。
- [PostgreSQL 文档：热备参数](https://www.postgresql.org/docs/current/runtime-config-replication.html#RUNTIME-CONFIG-REPLICATION-STANDBY) —— 支撑 archive/streaming 最大 standby delay 参数语义。

- [PostgreSQL 官方文档：热备与恢复冲突](https://www.postgresql.org/docs/current/hot-standby.html)
- [PostgreSQL 官方文档：max_standby_archive_delay](https://www.postgresql.org/docs/current/runtime-config-replication.html)
- [PostgreSQL 源码：standby.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/standby.c)
- [PostgreSQL 源码：procarray.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/procarray.c)

