---
project: postgres
feature: backend-proc-slots
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/lmgr/proc.c
    symbols: [InitProcess, InitProcessPhase2, ProcSleep]
---

# 后端进程槽

<figure class="wiki-viz" data-viz="postgres-a07-backend-proc-slots" data-kind="flow-chart" data-title="后端进程槽：PGPROC 的初始化、复用与退出"></figure>

## 一句话职责

Proc 子系统为每个数据库进程准备共享的进程状态槽，并把进程纳入锁等待与唤醒协议。

## 先讲个场景

锁管理器的等待队列上挂着一个「进程」。这个进程是谁、别人怎么找到它、它睡在哪个信号量上、醒来怎么知道结果——这些问题的答案都在一个共享内存里的结构里：`PGPROC`。

PostgreSQL 的每个后端（普通连接、autovacuum worker、bgworker、walsender）在启动时从 `ProcGlobal` 的某个空闲链表里取到一个 `PGPROC`，此后 `MyProc` 就指向它。它既是「这个后端在共享内存里的身份」，也是锁管理器、`ProcArray`、等待事件、信号量这些机制的共同落脚点：别人要排我进等待队列，读的是我的 `PGPROC` 里的 `waitLink`；我要睡，睡的是 `PGPROC.sem`；别人叫醒我，敲的是 `PGPROC.procLatch`。

这一页讲三件事：槽从哪里来（空闲链表与进程类型分池）、槽怎么被重置（复用之前要把所有残留清干净）、槽什么时候进入共享的进程数组（`InitProcessPhase2`）。它不是进程创建器：`fork` 与 postmaster 的职责在别处。

一句话：`PGPROC` 是一个「可复用的共享槽位」，初始化与清理这两端做得越干净，锁与管理事设施就越不会读错人。

## 数据结构长什么样

### `PGPROC` 的字段分组

结构体开头就 `alignas(PG_CACHE_LINE_SIZE)`；注释说按缓存行对齐只是性能考虑，避免伪共享——因为别的后端会高频读写它。字段大致分五组：

- **身份**：`pid`、`backendType`、`databaseId`、`roleId`、`tempNamespaceId`、`pgxactoff`、`statusFlags`。`pgxactoff` 是它在 `ProcGlobal->xids[]` 等镜像数组里的下标。
- **事务与快照**：`vxid`（`procNumber` 加 `lxid`）、`xid`、`xmin`、`subxidStatus`、`subxids`。
- **进程间信号**：`procLatch`（通用 latch）、`sem`（一个信号量，睡在它上面）。
- **等待**：`waitStatus`、`waitLock`、`waitProcLock`、`waitLink`、`waitStart`、`lwWaiting`、`lwWaitMode` 等。`waitLink` 是挂进 `LOCK.waitProcs` 队列的链节点。
- **链表**：`procgloballist`（属于哪条空闲链表）、`freeProcsLink`（在空闲链表里的位置）。

### 五种空闲链表

`ProcGlobal` 里按进程类型分了：`freeProcs`（普通后端）、`autovacFreeProcs`、`bgworkerFreeProcs`、`walsenderFreeProcs`，另有 `AuxiliaryProcs[]` 给辅助进程。`InitProcess` 按 `AmAutoVacuumWorkerProcess()` / `AmBackgroundWorkerProcess()` / `AmWalSenderProcess()` 选一条；`InitAuxiliaryProcess` 走 `AuxiliaryProcs`。共享内存初始化时 `ProcGlobalShmemInit()` 把这些链表建好。

### 两套等待原语

`PGSemaphore` 是重量级的——一个后端一个，信号量值就是睡眠。`Latch` 轻得多，`procLatch` 是「通用的 latch」，别的后端可以 `SetLatch` 把它叫醒。`ProcSleep` 睡的是信号量，但等待一个锁时同时挂着 `waitStatus` 与 `waitLink`。

### 休眠相关的几组字段

- `waitLock`：正在等哪个 `LOCK`；`waitProcLock`：自己的 `PROCLOCK`。
- `waitLink`：挂进 `LOCK.waitProcs` 的链节点；出队时就从这条链表上摘掉。
- `lwWaiting` / `lwWaitMode`：等 LWLock 的状态与模式，与等常规锁的字段分开。
- `waitStart`：开始等待的时刻（`pg_atomic_write_u64(&MyProc->waitStart, 0)` 清零），供 `pg_locks` / 等待事件用。
- `latch`：`procLatch` 的类型是 `Latch`，别的进程用 `SetLatch` 敲它。

### 另外两组容易忽略的

同步复制：`waitLSN`、`syncRepState`、`syncRepLinks`；组事务状态更新与组 XID 清除：`clogGroupMember*`（成员标记、xid、状态、页、LSN）与 `procArrayGroupMember*`。注释说它们都在 `InitProcess` 里显式重置为「不在组里」的初值。

### 辅助进程的槽从哪来

`AuxiliaryProcs` 是独立的一份数组，在共享内存里按 `MyLatch` 之外的位置分配。`InitAuxiliaryProcess` 取槽、清空与普通进程略有不同：不设置死锁检查器、不进 `ProcArray`、不分配 VXID。`Startup` 进程是例外中的例外：它用锁、参与 sinval 发送（`sendOnly`），所以它有 VXID 并会出现在 `pg_locks` 里。

### `ProcGlobal` 里和这个槽位有关的东西

`ProcGlobal` 不只是一堆 `PGPROC`。它有四个空闲链表头与各自的自旋锁 `freeProcsLock`、`autovacFreeProcs` 等、`allProcs[]`（按 `PGPROCNumber` 下标）、`xids[]`、`subxidStates[]`、`statusFlags[]` 这三个与 `PGPROC` 镜像的数组，`spins_per_delay`，以及 `avLauncherProc` 这样的「特殊进程登记」。注释里有一句「见 ProcGlobal 注释解释为什么两个锁都持有」——`ProcArrayLock` 与 `XidGenLock` 总是一起拿。`InitProcess` 里 `GetNumberFromPGProc(MyProc)` 算的就是在 `allProcs[]` 里的下标。

### 为什么所有字段都要清

`PGPROC` 是复用的：`ProcKill` 把槽位挂回空闲链表，下一个后端从链表头拿到的可能就是它。这时候，它身上还带着上一任留下的东西——等待状态、信号量计数、latch 的归属、各个链表节点。所以 `InitProcess` 的字段清单看起来很长，但不是冗余：每一项都对应一个可能残留的旧值。注释里还写着「we might be reusing a semaphore that belonged to a failed process」。

## 机制是什么


进程槽是共享内存中的 `PGPROC` 状态记录，锁管理器借它追踪进程身份、等待状态、等待队列链接、持有/等待的轻量锁等信息。初始化流程把当前后端与一条可供共享同步设施识别的记录关联；`ProcSleep` 在等待常规锁时使用该状态与队列协议睡眠，唤醒后恢复执行。

它不是进程创建器、事务快照集合或 SQL 锁模式定义者。postmaster/后台工作者框架负责进程生命周期；procarray 维护 MVCC 活跃事务集合；lock manager 决定常规锁冲突与排队规则；LWLock 则保护共享内存结构并提供低层同步。PGPROC 是这些机制间的共享进程状态载体之一，而非其全部语义。

进程槽是共享内存中的 `PGPROC` 状态记录，锁管理器借它追踪进程身份、等待状态、等待队列链接、持有/等待的轻量锁等信息。初始化流程把当前后端与一条可供共享同步设施识别的记录关联；`ProcSleep` 在等待常规锁时使用该状态与队列协议睡眠，唤醒后恢复执行。

它不是进程创建器、事务快照集合或 SQL 锁模式定义者。postmaster/后台工作者框架负责进程生命周期；procarray 维护 MVCC 活跃事务集合；lock manager 决定常规锁冲突与排队规则；LWLock 则保护共享内存结构并提供低层同步。`PGPROC` 是这些机制间的共享进程状态载体之一，而非其全部语义。

这个载体被好几个子系统同时读写：锁管理器改它的等待字段；`ProcArray` 读它的 `xid` 与 `xmin`；等待事件统计读它的 `wait_event_info`；信号量用来叫醒它。因此对它的并发纪律很严：写必须在对应的锁或自旋锁下，读则要留意内存序。

## 怎么实现的


启动初始化分阶段进行。`InitProcess` 为当前进程取得可用的 `PGPROC` 槽，建立本地 `MyProc` 引用和基本标识，并初始化用于等待/唤醒、持锁追踪及错误恢复的状态。部分场景需要在更晚阶段由 `InitProcessPhase2` 才进入完整的共享处理状态，避免启动早期就参加某些同步域。

锁等待路径在持有必要的锁管理器保护时，将 PGPROC 加入目标等待队列并记录等待锁/模式，再释放队列保护后睡眠。`ProcSleep` 循环处理唤醒与中断检查，醒来后需重新确认等待结果，避免把“被唤醒”误判为已经取得锁。死锁检测、取消或退出等路径可改变等待状态，队列操作与状态标志必须在相应同步保护下保持一致。正常路径移除队列节点并清除等待信息；异常路径也需保证后续重用槽不会继承旧等待状态。

PGPROC 槽来自共享进程数组及其辅助结构，容量规划和槽分配由初始化配置与进程类型共同决定。槽会被后续进程复用，因此其清理、重置与引用有效期是安全性的关键。进程槽本身不保证上层事务已结束，也不负责回收该进程持有的所有锁语义。

启动初始化分阶段进行。`InitProcess` 为当前进程取得可用的 `PGPROC` 槽，建立本地 `MyProc` 引用和基本标识，并初始化用于等待/唤醒、持锁追踪及错误恢复的状态。部分场景需要在更晚阶段由 `InitProcessPhase2` 才进入完整的共享处理状态，避免启动早期就参加某些同步域。

锁等待路径在持有必要的锁管理器保护时，将 `PGPROC` 加入目标等待队列并记录等待锁/模式，再释放队列保护后睡眠。`ProcSleep` 循环处理唤醒与中断检查，醒来后需重新确认等待结果，避免把「被唤醒」误判为已经取得锁。死锁检测、取消或退出等路径可改变等待状态，队列操作与状态标志必须在相应同步保护下保持一致。正常路径移除队列节点并清除等待信息；异常路径也需保证后续重用槽不会继承旧等待状态。

`PGPROC` 槽来自共享进程数组及其辅助结构，容量规划和槽分配由初始化配置与进程类型共同决定。槽会被后续进程复用，因此其清理、重置与引用有效期是安全性的关键。进程槽本身不保证上层事务已结束，也不负责回收该进程持有的所有锁语义。

关于两阶段：`InitProcessPhase2` 的存在理由写在源码注释里——没有 `PGPROC` 就不能拿 `LWLock`，而 `ProcArrayAdd` 需要锁；在 `EXEC_BACKEND` 构建下还要等 `AttachSharedMemoryStructs`。

## 一次操作里数据怎么变

### 一次 InitProcess

1. 检查 `ProcGlobal != NULL`、`MyProc == NULL`（否则 `elog(ERROR, "you already exist")`）。
2. 选空闲链表；`SpinLockAcquire(&ProcGlobal->freeProcsLock)`，`set_spins_per_delay` 顺手抄一下。
3. `dlist_pop_head_node(procgloballist)` 取到 `MyProc`；空链表 → `FATAL`（walsender 是另一句）。
4. `MyProcNumber = GetNumberFromPGProc(MyProc)`，并断言 `procgloballist` 一致。
5. 逐项清字段：`waitStatus = PROC_WAIT_STATUS_OK`、`xid/xmin = Invalid`、`pid = MyProcPid`、`vxid.procNumber = MyProcNumber`、`waitLock = NULL`、`dlist_node_init(&waitLink)`、`waitStart` 原子写 0……
6. 收尾：`OwnLatch(&MyProc->procLatch)` → `SwitchToSharedLatch()`；`pgstat_set_wait_event_storage(&MyProc->wait_event_info)`；`PGSemaphoreReset(MyProc->sem)`；`on_shmem_exit(ProcKill, 0)`；`InitLWLockAccess()`；`InitDeadLockChecking()`。

### 一次 InitProcessPhase2

`ProcArrayAdd(MyProc)` 把槽位挂进共享的 `procArray`（那一步要拿 `ProcArrayLock` 与 `XidGenLock`），再 `on_shmem_exit(RemoveProcFromArray, 0)`。注释明确说：之所以单独一个阶段，是因为「没有 PGPROC 就不能拿 LWLock」，而 `EXEC_BACKEND` 下 `ProcArrayAdd` 还要等 `AttachSharedMemoryStructs`。

### 一次 ProcKill（进程退出）

`on_shmem_exit` 注册的回调。它把 `MyProc` 在所有锁分区上的 `myProcLocks` 清空、释放持有的锁、把它从等待队列摘下、`DisownLatch(&MyProc->procLatch)`，并把槽位挂回 `procgloballist` 的链表头；信号量也要释放回可用集合。因为 `on_shmem_exit(LIFO)`，`RemoveProcFromArray` 先跑（后注册的先执行），然后才轮到 `ProcKill`。

### 一次等待的落脚点

`ProcSleep` 里：`MyProc->waitLock` 指向目标锁、`MyProc->waitStatus` 初始 `PROC_WAIT_STATUS_OK`、`waitLink` 挂在 `LOCK.waitProcs` 上；睡在 `MyProc->sem` 上。`ProcWakeup` 是把 `waitStatus` 置好、从队列摘下、`ResetLatch` / `SetLatch` 叫醒。死锁超时唤醒的路径也会改 `waitStatus`——所以 `ProcSleep` 醒来必须再确认结果。

### 一次复用

槽位被 `ProcKill` 还回链表之后，下一个后端拿到的就是它。`InitProcess` 的重置清单里，`waitLink` 的 `dlist_node_init` 与 `PGSemaphoreReset` 是两处最容易出问题的地方：前者防止新后端一进队列就挂在旧链上，后者防止一睡就被旧计数唤醒。

### 一次空链表（FATAL 路径）

`dlist_is_empty(procgloballist)` 为真时，先 `SpinLockRelease`：walsender 报 `number of requested standby connections exceeds "max_wal_senders"`，其他报 `sorry, too many clients already`。这条路径不在 `ProcSleep` 里，而在初始化时，因此「连接太多」的错误其实来自 PGPROC 槽位耗尽。

### 一次 latch 切换

`InitProcess` 里的 `OwnLatch(&MyProc->procLatch)` 与 `SwitchToSharedLatch()`：进程在进入 `InitProcess` 之前，本地 `MyLatch` 指向一个进程私有的 latch；从这里开始，等待点指向共享内存里这个 `PGPROC` 的 `procLatch`。别人 `SetLatch(&proc->procLatch)` 才能叫醒它——锁管理器唤醒等待者走的就是这条路。

### 一次 ProcKill 的细节

`ProcKill` 是 `on_shmem_exit` 回调，参数是 `code` 与 `Datum arg`。它拿到 `MyProc` 之后会做几件事：如果持有常规锁就 `LockReleaseAll`；把 `myProcLocks[i]`（每个分区一条链表）逐个清空；`UnlinkLockGroup`；`DisownLatch(&MyProc->procLatch)`；`PGSemaphoreUnlock(MyProc->sem)` 归还信号量；最后 `dlist_push_head(procgloballist, &MyProc->freeProcsLink)` 把槽位放回它来源的那条空闲链表。前提是这些字段的状态「干净到可以复用」。

注意 `myProcLocks[]` 在断言构建里还会被 `Assert(dlist_is_empty(...))` 检查：上一个进程如果没清干净，下一个 `InitProcess` 一进来就会在这里断言失败。

## 边界与常见误解

- 以为 `PGPROC` 是进程创建用的：它是进程在共享内存里的状态记录，创建由 postmaster / fork 负责。
- 以为一个后端可以有两个 `PGPROC`：`InitProcess` 见到 `MyProc != NULL` 直接 `elog(ERROR, "you already exist")`。
- 以为所有进程共用一条空闲链表：普通后端、autovac、bgworker、walsender 分池，辅助进程另用 `AuxiliaryProcs`。
- 以为辅助进程也进 `ProcArray`：注释明确说辅助进程不进 ProcArray、不参与 sinval、也不分配 VXID。
- 以为 `PGSemaphoreReset` 可以省：复用的信号量里可能留着上一任的计数，必须清零。
- 以为 `InitDeadLockChecking` 与 `InitLWLockAccess` 在更早阶段：它们都在拿到 `PGPROC` 之后才调，因为都需要锁。
- 以为槽位退出就自动干净：`ProcKill` 要逐项清理；残留的 `waitLink` 或挂着的锁分区列表都会污染下一个使用者。
- 以为 `procLatch` 能随便改：`OwnLatch` 只能拥有自己的、先 `DisownLatch` 才能换。
- 以为 `waitStatus == OK` 就意味着拿到锁：`ProcSleep` 里醒来要再确认，拿不到就是别的结果。
- 以为 `InitProcess` 之后就能查 `pg_stat_activity`：要等 `InitProcessPhase2` 把自己加进 `ProcArray`，别的后端才看得到这个槽位。

- 以为 `ProcArrayAdd` 可以随便放在 `InitProcess` 里：注释解释了为什么要分阶段——没有 PGPROC 就拿不了 LWLock，而 `ProcArrayAdd` 需要 `ProcArrayLock`。
- 以为 `PGPROC` 里存的是页或元组：它存的是进程与事务状态，页在缓冲池里、元组在堆里。

## 关键取舍


- 共享槽让其他进程可观察等待者并协作唤醒，代价是状态更新必须遵守严格的锁与内存可见性协议。若改成仅用私有状态，跨进程锁等待队列无法高效协调。
- 初始化分阶段可避开启动期间不适用的共享同步环节；若所有初始化一次性完成，启动路径的依赖顺序更难控制。
- 使用槽复用减少动态共享内存分配，但要求完整重置状态，否则新进程会受到前任残留状态污染。

- 共享槽让其他进程可观察等待者并协作唤醒，代价是状态更新必须遵守严格的锁与内存可见性协议。若改成仅用私有状态，跨进程锁等待队列无法高效协调。
- 初始化分阶段可避开启动期间不适用的共享同步环节；若所有初始化一次性完成，启动路径的依赖顺序更难控制。
- 使用槽复用减少动态共享内存分配，但要求完整重置状态，否则新进程会受到前任残留状态污染。
- 按进程类型分池（普通、autovac、bgworker、walsender、辅助）：避免一类进程占满所有槽导致另一类无法启动；代价是各类槽位数量在启动前就要定好。
- `PGPROC` 按缓存行对齐：多进程高频读它时减少伪共享；代价是结构体尾部可能有padding。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/proc.c` | `InitProcess` | 绑定进程到共享 PGPROC 槽 |
| `src/backend/storage/lmgr/proc.c` | `InitProcessPhase2` | 完成延后阶段的进程状态初始化 |
| `src/backend/storage/lmgr/proc.c` | `ProcSleep` | 睡眠并处理 heavyweight lock 等待结果/唤醒；加入锁等待队列由 `JoinWaitQueue` 完成 |
| `src/include/storage/proc.h` | `PGPROC` | 共享进程状态结构定义 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/proc.c` | `InitProcess` | 绑定进程到共享 PGPROC 槽 |
| `src/backend/storage/lmgr/proc.c` | `InitProcessPhase2` | 完成延后阶段的进程状态初始化 |
| `src/backend/storage/lmgr/proc.c` | `ProcSleep` | 睡眠并处理 heavyweight lock 等待结果/唤醒；加入锁等待队列由 `JoinWaitQueue` 完成 |
| `src/backend/storage/lmgr/proc.c` | `InitAuxiliaryProcess` | 辅助进程的 PGPROC 初始化入口 |
| `src/include/storage/proc.h` | `PGPROC` | 共享进程状态结构定义 |
| `src/backend/storage/lmgr/proc.c` | `ProcKill` | 退出时释放槽位 |

## 参考


- [PostgreSQL 官方文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 官方文档：监控锁等待](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-LOCKS-VIEW)
- [PostgreSQL 源码：proc.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/proc.c)

- [PostgreSQL 官方文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 官方文档：监控锁等待](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-LOCKS-VIEW)
- [PostgreSQL 源码：proc.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/proc.c)
- [PostgreSQL 源码：proc.h](https://github.com/postgres/postgres/blob/master/src/include/storage/proc.h)
- [PostgreSQL 官方文档：max_connections](https://www.postgresql.org/docs/current/runtime-config-connection.html#GUC-MAX-CONNECTIONS)

## 与主核 / AI 的关系


多进程主核可借鉴“共享进程状态槽+受保护等待队列”的结构，但必须自行定义进程代际、故障回收和唤醒规则。该机制不等价于业务任务调度器或 AI 作业队列。

多进程主核可借鉴「共享进程状态槽 + 受保护等待队列」的结构，但必须自行定义进程代际、故障回收和唤醒规则。该机制不等价于业务任务调度器或 AI 作业队列。

