---
project: postgres
feature: lock-manager-deadlock
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/lmgr/lock.c
    symbols: [LockAcquireExtended, LockRelease]
  - path: src/backend/storage/lmgr/lmgr.c
    symbols: [LockRelationOid, UnlockRelationOid]
  - path: src/backend/storage/lmgr/deadlock.c
    symbols: [DeadLockCheck]
---

# 常规锁与死锁检测

<figure class="wiki-viz" data-viz="postgres-a05-lock-manager-deadlock" data-kind="flow-chart" data-title="锁管理器与死锁检测"></figure>

## 一句话职责

常规锁管理器协调事务对数据库对象的互斥访问，并在等待关系形成环时检测和打破死锁。

## 先讲个场景


两个事务各拿着对方想要的东西，谁都不放，这就是死锁。PostgreSQL 的常规锁管理器要在「等」和「不等」之间做两个决定：我请求的锁现在能不能拿到？如果不能我就进队列等，那到底谁该被牺牲？
先分清它管什么。常规锁（heavyweight lock）是事务级对象锁，粒度是表、行以外的对象、甚至事务本身；它不是页缓冲区的锁（buffer content lock），也不是 LWLock，更不是 SSI 的 SIREAD 谓词锁。常规锁的等待图里如果出现环，就只有两条路：拒绝其中一个事务，或者想办法把环解开。
机制可以拆成三层：**本地**（每个后端自己记着持有的锁和次数）、**共享**（LOCK 对象、PROCLOCK 持有关系、等待队列）、**检测**（超时触发、对等待图做一次搜索、报告或缩小）。这三层各自有自己要写的结构，下面逐层展开。
一句话总结整条路径：本地表先记账 → 共享表定冲突 → 冲突就上等待队列睡 → 睡到超时点，才由死锁检测器决定是重排队列还是牺牲一个事务。

## 数据结构长什么样


### 本地层：LOCALLOCK
每个后端有一张 `LockMethodLocalHash` 哈希表。键是 `LOCALLOCKTAG`（`LOCKTAG lock; LOCKMODE mode`），值是 `LOCALLOCK`：`nLocks`、`lock`、`proclock` 两个指针、`numLockOwners` / `maxLockOwners` / `lockOwners`（按 ResourceOwner 分账的数组）、`holdsStrongLockCount`、`lockCleared`。`lock` 与 `proclock` 为 NULL 有两种意思：这条是快速路径拿到的，或者它根本没拿到。
`nLocks` 是「这个后端自己持有这只锁多少次」；同一个后端再请求一次同一模式的锁，只是把它加一，不去动共享表。注释里说得很清楚：本地表让重复请求不去访问共享内存，也按 ResourceOwner 记录以便只释放属于某个 owner 的锁。
### 共享层：LOCK 与 PROCLOCK
- **`LOCK`**：按「可锁对象」一条。字段有 `tag`、`grantMask` / `waitMask`（已授予 / 正在等待的锁模式位图）、`procLocks`（关联的 PROCLOCK 链表）、`waitProcs`（等待中的 PGPROC 链表）、`requested[MAX_LOCKMODES]` / `granted[MAX_LOCKMODES]` 与各自的计数。
- **`PROCLOCK`**：按「对象 × 后端」一条。`tag` 是 `PROCLOCKTAG{myLock, myProc}`，外加 `holdMask`、`releaseMask`、`groupLeader`，以及 `lockLink` / `procLink` 两个链表指针。注释说，`holdMask` 为零的 PROCLOCK 也存在——它表示「我在队列里等着」。
`PROCLOCK` 一创建就同时挂进两个链表：`LOCK` 的 `procLocks` 和 `PGPROC` 的 `procLocks`；等待者另外再挂进 `lock->waitProcs`。
### 等待图上的三种结构
- **`EDGE`**：`PGPROC *waiter; PGPROC *blocker; LOCK *lock; int pred; int link;`。`pred` 与 `link` 是拓扑排序用的工作区；`waiter` / `blocker` 都是锁组 leader，不是组里任意成员。
- **`WAIT_ORDER`**：`LOCK *lock; PGPROC **procs; int nProcs;`——某个锁的等待队列可以重排成的新顺序。
- **`DEADLOCK_INFO`**：`LOCKTAG locktag; LOCKMODE lockmode; int pid;`——只保留报告需要的字段，因为报告要在放掉分区锁之后才做，指针不能跨放锁存活。
### 全部锁分区
`NUM_LOCK_PARTITIONS` 必须是 2 的幂；`LockHashPartition(hashcode) = hashcode % NUM_LOCK_PARTITIONS`，`LockHashPartitionLock(hashcode)` 取对应的 `MainLWLockArray` 槽位。死锁检查要拿全部分区锁，按分区号递增的顺序拿，注释里说这是为了避免 LWLock 层面的死锁。
### 几个常量
`MAX_LOCKMODES = 10`；`DEADLOCK_TIMEOUT` 这个超时的默认值是 `deadlock_timeout` 的 1 秒；`MaxBackends` 是 `DeadLockCheckRecurse` 各张表（`curConstraints`、`possibleConstraints` 等）的规模上限——`maxCurConstraints = MaxBackends`，`maxPossibleConstraints = MaxBackends * 4`。
### 快速路径的本地存储
`MyProc->fpInfo` 里的 `fpLockBits` 与 `fpRelId[]` 两个数组，按 `FAST_PATH_REL_GROUP` 分组记录「关系 OID + 已授予的锁模式位」。它只服务关系级锁，并且只服务那些不与强锁冲突的模式（`RowExclusiveLock` 及以下）。`FastPathLocalUseCounts[]` 是每组已用的槽数——用满了就不再试快速路径。
### 关系锁怎么落到 LOCKTAG 上
`LockRelationOid` 把 OID 和一个 `LOCKMODE` 包装成 `LOCKTAG`：`locktag.locktag_type = LOCKTAG_RELATION`、`locktag.locktag_field1 = MyDatabaseId`、`locktag.locktag_field2 = relid`，再调 `LockAcquire`。`UnlockRelationOid` 走对称的 `LockRelease`。锁类型不止关系：`LOCKTAG` 的 `locktag_type` 还有对象、元组、事务、虚拟事务等取值。
### 计数与位图的分工
`LOCK.requested[]` 与 `granted[]` 是按锁模式分开计数（`MAX_LOCKMODES` 也就是 10 个槽），`nRequested` 与 `nGranted` 是它们的总和；而 `grantMask` / `waitMask` 是位图，只回答「这一位有没有」。位图判断 O(1)，计数回答「有几把」。冲突判定用的是位图：`conflictTab[lockmode] & mask` 非零就是冲突。
`PROCLOCK` 上还有 `groupLeader` 与 `lockLink` / `procLink` 两个链表节点；两个链表一个按锁挂、一个按进程挂，删一条 UP 时从两边一起摘掉。

## 机制是什么


锁管理器以 LockTag 标识锁对象，以锁模式及冲突矩阵判定请求能否立即授予；同一事务可持有对象锁，并在冲突时进入等待队列。关系级 SQL 锁由 `lmgr.c` 包装调用底层锁接口。它不同于 buffer content lock、轻量锁以及 SSI SIREAD 谓词锁：这里主要管理事务级对象锁及其等待，不保护单个页内存操作，也不检测 SSI 的 rw 依赖。

常规锁的对象由 `LOCKTAG` 标识，请求能否立即授予由锁模式的冲突矩阵判定；同一个事务可以对同一对象多次持有同一模式的锁，这时只是计数。锁管理器把「谁在等谁」组织成等待图：`LOCK.waitProcs` 上挂着在前端等这个锁的后端。释放锁或授予变更时，唤醒队列里现在能授予的等待者。

死锁是等待图里的一个环。`DeadLockCheck` 就在图上做一次搜索：先尝试重排队列把环解开，解不开才判定硬死锁。因为搜索要拿全部分区锁，所以它不是每次加锁都做，而是等进程睡了一段时间之后、由超时触发。

分清它不做什么：常规锁不保护单页内存操作（那是 buffer content lock），不是 LWLock，也不包含 SSI 的谓词锁。它的等待图只覆盖事务之间的对象锁关系。

## 怎么实现的


`LockAcquireExtended` 根据 LockTag 在共享锁表定位或建立 LOCK 项，并按进程本地持有状态与共享 LOCK/PROCLOCK 状态处理重复请求、模式计数和授予。若现有持有模式与请求模式冲突，请求者进入等待队列并通过进程等待机制睡眠；释放或授予变更会唤醒可运行等待者。快速路径用于常见局部锁持有，必要时再转入共享哈希表，降低热点锁表竞争。

关系操作入口 `LockRelationOid` 将 OID 和模式转换为关系锁请求；`UnlockRelationOid` 释放对应持有。锁的持有期限依锁类别及事务/会话语义决定，不应把所有锁都简化成语句结束自动释放。

死锁检查由**超时**驱动，不是每次加锁都做。`ProcSleep` 在进入等待前用 `enable_timeout_after(DEADLOCK_TIMEOUT, DeadlockTimeout)` 安排一次性超时；等待循环里只有 `got_deadlock_timeout` 被置位时才调 `proc.c` 的 `CheckDeadLock`，由它取得全部锁分区 LWLock 后调用 `DeadLockCheck`。`DeadLockCheck` 基于等待图搜索环：若能通过重排等待队列解除环则尝试调整，否则选当前事务作为牺牲者并报告死锁，使其回滚释放锁。因此检测时机由 `deadlock_timeout` 配置决定，默认 1 秒；等待时间短于该值不会触发一次检查。检测最终只解决锁等待图中的环，不涵盖应用层逻辑循环或 SSI 冲突图。

`LockAcquireExtended` 是加法入时。它查共享锁表（分区锁保护）、调 SetupLockInTable 定位或创建共享 LOCK/PROCLOCK。`grantMask`/`waitMask` 是位图；每个后端自己持有的统计在 PROCLOCK 的 holdMask 里。若可以授予就调 GrantLock，否则 JoinWaitQueue 进入等待：挂到 LOCK.waitProcs 上、把 waitMask 置上自己请求的模式、插入队列。之后释放分区锁，WaitOnLock 里做睡眠。

死锁检测由超时驱动：ProcSleep 进入等待前用 enable_timeout_after(DEADLOCK_TIMEOUT, DeadlockTimeout) 安排一个一次性超时。等待循环里只有 got_deadlock_timeout 为真时，才调用 CheckDeadLock；CheckDeadLock 按分区号顺序拿全部分区锁，然后 DeadLockCheck(MyProc)。DeadLockCheck 先尝试重排等待队列；如果重排能解决就重新 ProcLockWakeup 并返回 DS_SOFT_DEADLOCK。如果无法解决，RemoveFromWaitQueue 把自己从等队列摘除，waitStatus 被置成 PROC_WAIT_STATUS_ERROR，于是 ProcSleep 报 deadlock detected 并回滚。

`LockRelease` 是减计数：nLocks 减一，归零时释放共享状态并唤醒可授予的等待者。`DeadLockReport` 打印已经记录在 deadlockDetails 里的信息，而不是在持锁时同步打印。

## 一次操作里数据怎么变


### 一次简单加锁
1. 把 `locktag` 与 `lockmode` 合成 `LOCALLOCKTAG`，`hash_search(LockMethodLocalHash, ..., HASH_ENTER, &found)`。
2. 若 `locallock->nLocks > 0`：这就是重复请求，`GrantLockLocal(locallock, owner)` 只在本地下账，返回 `LOCKACQUIRE_ALREADY_HELD` 或 `LOCKACQUIRE_ALREADY_CLEAR`。
3. 否则看能不能走快速路径（`EligibleForRelationFastPath`），不行就 `LWLockAcquire(partitionLock, LW_EXCLUSIVE)`，`SetupLockInTable` 建好 LOCK 与 PROCLOCK。
4. `lockMethodTable->conflictTab[lockmode] & lock->waitMask` 非零就冲突（等队列里有人），否则 `LockCheckConflicts` 比对已授予的模式。
5. 没冲突就 `GrantLock`；有冲突就 `JoinWaitQueue`。
### 一次冲突后进入睡眠
1. `JoinWaitQueue` 把自己挂上 `lock->waitProcs`，`lock->waitMask` 置上请求模式。
2. `waitResult == PROC_WAIT_STATUS_WAITING` → 放掉分区锁 → `WaitOnLock(locallock, owner)` → 进入 `ProcSleep`。
3. `ProcSleep` 设置超时（`enable_timeout_after(DEADLOCK_TIMEOUT, DeadlockTimeout)`），然后循环等待，直到 `MyProc->waitStatus` 改变或被死锁超时唤醒。
4. 唤醒后若 `got_deadlock_timeout` 为真，`CheckDeadLock()`。拿到 `DS_HARD_DEADLOCK` 时 `RemoveFromWaitQueue` 把 `waitStatus` 置成 `PROC_WAIT_STATUS_ERROR`，回到 `ProcSleep` 报 `deadlock detected`。
5. 拿到锁的那一方在 `LockRelease` 里做 `ProcLockWakeup`，被唤醒的等待者直接得到授予，不必再检查。
### 一次 deadlock_timeout 到点后的检查
1. 按索引 0..`NUM_LOCK_PARTITIONS`-1 依次 `LWLockAcquire(LockHashPartitionLockByIndex(i), LW_EXCLUSIVE)`。
2. `MyProc->waitLink` 已被摘（别人已授予）就直接返回 `DS_NO_DEADLOCK`。
3. `DeadLockCheck(MyProc)` → `DeadLockCheckRecurse`：
   - `TestConfiguration` 返回当前配置下需要的软边条数；`-1` 表示硬死锁。
   - 每条软边试着加进 `curConstraints` 再递归。
4. 有解（`nWaitOrders > 0`）：按 `WAIT_ORDER` 重排 `waitProcs` 并 `ProcLockWakeup`，返回 `DS_SOFT_DEADLOCK`。
5. 都走不通：`FindLockCycle` 再跑一次记下 `deadlockDetails`，返回 `DS_HARD_DEADLOCK`。
6. 最后按逆序 `LWLockRelease` 所有分区锁。
### 一次不阻塞的加锁失败
`LockAcquireExtended(..., dontWait = true, ...)` 统一返回"拿不到"的结果。`JoinWaitQueue` 在带 `dontWait` 时如果发现当下不能授予，就返回 `PROC_WAIT_STATUS_ERROR`；`LockAcquireExtended` 看到它之后会把半成品整个撤销：`AbortStrongLockAcquire`、从 proclock 的两个链表摘掉并 `HASH_REMOVE`、`lock->nRequested--` 与 `requested[lockmode]--`，然后放掉分区锁。`logLockFailure` 为真时还会把持有者与等待者各写一行日志。最后返回 `LOCKACQUIRE_NOT_AVAIL`。
### 一次释放
`LockRelease` 的基本动作是：先在本地 `LOCALLOCK` 上把 `nLocks` 减一；归零就 `LockReleaseAll` 式的清理，把共享侧的 `PROCLOCK.holdMask` 与 `LOCK.grantMask` 去掉这一位，然后 `ProcLockWakeup` 叫醒等队列里可以授予的人。若这次释放让整个 `LOCK` 的请求计数归零，共享哈希表里这条会被回收。
### 一次被唤醒
别的后端 `LockRelease` 之后 `ProcLockWakeup` 会查队列里哪些等待者现在能授予，把它们的 `waitStatus` 置成 `PROC_WAIT_STATUS_OK` 并把对应的 `PROCLOCK.holdMask`、`LOCK.grantMask` 置位。`ProcSleep` 醒来看到 `waitStatus == OK` 就直接返回，不需要再走一遍 `LockAcquireExtended`。
队列是双链表 `dclist_head waitProcs`，入队用 `dclist_push_tail`；`DeadLockCheck` 重排时先 `dclist_init` 再按新顺序逐个入队。
等待中的 `PROCLOCK` 一样挂在两个链表里，只是 `holdMask` 还是空的；当它被唤醒出队时，才会在同一把分区锁里把这一位补上。

## 边界与常见误解


- 以为死锁检测是每次加锁都做：源码里它是超时驱动的，只有 `got_deadlock_timeout` 为真才进 `CheckDeadLock`。
- 以为检测一次就够：`DeadLockCheck` 会**先尝试重排等待队列**（`DeadLockCheckRecurse` 找可解配置），只有实在解不开才判 `DS_HARD_DEADLOCK`。
- 以为常规锁和 LWLock 是一回事：LWLock 是几十字节的自旋锁，常规锁有 LOCK/PROCLOCK 对象、等待队列与死锁检测，两者在不同的分区里。
- 以为 SSI 的谓词锁也走这张表：SIREAD 谓词锁在 `predicate.c`，它记录的是「读过哪些范围」，不阻塞写。
- 以为快速路径和共享表的锁可以随便混：拿强冲突模式时，`FastPathTransferRelationLocks` 会把已有的快速路径锁搬进共享表，否则就是两套互不相见的锁。
- 以为 `dontWait` 真不会进队列：注释说即使 `dontWait` 也调 `JoinWaitQueue`——因为它在队列里可能立刻就能拿到。
- 以为 `LOCALLOCK.nLocks` 与共享侧的 `LOCK.nGranted` 等价：前者是这个后端自己持有多少次（按 ResourceOwner 分账），后者是所有后端的合计。
- 以为检测的起点一定是自己：`DeadLockCheck(MyProc)` 查的是**包含** MyProc 的环；报告时选择哪个事务当牺牲者另有规则（`DeadLockReport` 不做选择，选择由调用方与 `CheckDeadLock` 的上下文决定）。
- 以为 `fast-path` 锁在共享表里有一份镜像：没有，成功时 `locallock->lock` 与 `proclock` 就是 NULL；只有被强模式冲突时才会被搬进去。
- 以为 `LOCK.grantMask` 是某个后端的：它是所有后端在这个对象上已授予模式的并集；每个后端自己持有什么在 `PROCLOCK.holdMask`。

## 关键取舍


**源码事实：**锁管理器用冲突矩阵与每分区等待队列实现共享对象锁，冲突时默认让请求者排队等待，而不是立即失败。**源码事实：**死锁检查由 `DEADLOCK_TIMEOUT` 一次性超时触发，触发点唯一——`ProcSleep` 的等待循环里 `got_deadlock_timeout` 为真时调用 `CheckDeadLock`。**架构推论：**若所有冲突都立即失败，上层要自己实现重试与退避，争用高时会放大失败率；若永不检测等待环，参与死锁的事务将永久等待，只能靠语句超时兜底。**架构推论：**把检查推迟到超时而非每次加锁扫描，是因为全图搜索需要持有所有锁分区 LWLock，代价是真实死锁最长要等满一个 `deadlock_timeout` 才被发现，且检测只覆盖锁等待图，覆盖不到应用层协议级循环等待。

**源码事实：** 锁管理器用冲突矩阵和每对象的等待队列实现共享对象锁，冲突时请求者默认排队等待，而不是立即失败。**源码事实：**死锁检查由 DEADLOCK_TIMEOUT 一次性超时触发；ProcSleep 的等待循环里只有 got_deadlock_timeout 为真时才调 CheckDeadLock，这把检查推到等待一段时间之后，避开了每次加锁都跑一遍死锁搜索的开销。

**架构推论：**若所有冲突都立即失败，上层要自己实现重试与退避，争用高时会放大失败率；若永不检测等待环，参与死锁的事务将永久等待，只能靠语句超时兜底。把检查推迟到超时而非每次加锁扫描，代价是真实死锁最长要等满一个 deadlock_timeout 才被发现；而且检测只覆盖锁等待图，覆盖不到应用层协议级的循环等待。

另外：明知等待代价高，仍然让等待者在队列里排队而不是直接报错——因为大多数等待是短暂的（别的后端很快提交或回滚）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/lock.c` | `LockAcquireExtended` | 申请、授予或排队 |
| `src/backend/storage/lmgr/lock.c` | `LockRelease` | 释放锁与唤醒等待者 |
| `src/backend/storage/lmgr/lmgr.c` | `LockRelationOid` | 关系锁上层入口 |
| `src/backend/storage/lmgr/lmgr.c` | `UnlockRelationOid` | 关系锁释放入口 |
| `src/backend/storage/lmgr/deadlock.c` | `DeadLockCheck` | 等待图死锁检测与修复 |

## 参考


- [PostgreSQL 文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 文档：锁管理器监控视图](https://www.postgresql.org/docs/current/monitoring-locks.html)

- [PostgreSQL 官方文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 官方文档：锁管理器监控视图](https://www.postgresql.org/docs/current/monitoring-locks.html)
- [PostgreSQL 官方文档：死锁（deadlock_timeout）](https://www.postgresql.org/docs/current/runtime-config-locks.html#GUC-DEADLOCK-TIMEOUT)
- [PostgreSQL 源码：lock.c / deadlock.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/deadlock.c)

## 与主核 / AI 的关系


常规锁等待图与 SSI 依赖图是不同机制；诊断时可用锁视图观察等待，但不能据此推断所有事务级冲突。

常规锁的等待图与 SSI 的依赖图是两套不同的机制；诊断时可以用锁视图观察等待，但不能把每一条等待都当成死锁，也不能推断所有事务级冲突。对主核，它有参考价值的是「本地记账 + 共享状态 + 超时触发检测」这种分层。

