---
project: postgres
feature: lwlocks
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/lmgr/lwlock.c
    symbols: [LWLockAcquire, LWLockRelease, LWLockInitialize]
---

# 轻量锁 LWLock

<figure class="wiki-viz" data-viz="postgres-a10-lwlocks" data-kind="flow-chart" data-title="LWLock：短临界区的共享/排他锁"></figure>

## 一句话职责

LWLock 为共享内存中的短临界区提供共享/排他同步，并在竞争时协调等待者入队与唤醒。

## 先讲个场景


内核里有两类锁，分工很不一样。一类是常规锁（heavyweight lock）：事务级的、有冲突矩阵、有等待队列、有死锁检测，用户发的 SQL 一句句对应到它上面。另一类是 **LWLock**：库内部保护共享内存数据结构的短临界区，只有共享与排他两种模式。

它们为什么不能合成一种？因为页缓冲池里查一次哈希表、或者是「刚刚有一个后端把 state 里的 refcount 加了一」这类操作，频率高到常规锁那套成本承受不起。LWLock 的设计目标就是「快”：无竞争时用一两次原子操作拿到；有竞争时排队睡在信号量上，而不是无限自旋烧 CPU。

一句话总结它不适用的地方：它只适合极短的临界区。拿着 LWLock 去等 I/O、去做可能阻塞很久的事，会把别的后端一起卡住；正确性层面还有一个硬约束——同一进程里拿两把 LWLock 必须按固定顺序，否则就是你自己制造死锁，LWLock 自己不做全量死锁检测（它只会把最明显的那种绕回去）。

## 数据结构长什么样


### `LWLock`：三件正事

`typedef struct LWLock` 只有三个字段：`uint16 tranche`（分类标签）、`pg_atomic_uint32 state`（状态字）、`proclist_head waiters`（等待者的 PGPROC 链表）。`LOCK_DEBUG` 构建下多两个：`nwaiters` 与 `owner`。

### `state` 的位布局

低若干位是「共享持有者计数」或「排他哨兵」：定义里 `LW_VAL_SHARED = 1`、`LW_VAL_EXCLUSIVE = (MAX_BACKENDS + 1)`。三个高位标志：`LW_FLAG_HAS_WAITERS`（1<<31）、`LW_FLAG_WAKE_IN_PROGRESS`（1<<30）、`LW_FLAG_LOCKED`（1<<29）。`LW_SHARED_MASK = MAX_BACKENDS`、`LW_LOCK_MASK = MAX_BACKENDS | LW_VAL_EXCLUSIVE`。注释说「MAX_BACKENDS 是 2 的幂减一」有断言检查，因为这样哨兵与共享计数不会撞在同一段位上。

### `LWLockPadded` 与 `MainLWLockArray`

`LWLOCK_PADDED_SIZE = PG_CACHE_LINE_SIZE`，而 `LWLockPadded` 是把 `LWLock` 包进 `char pad[LWLOCK_PADDED_SIZE]` 的 union。注释解释：让每个锁按缓存行对齐、数组步长取 2 的幂，既省索引计算，又免得一个锁横跨两条缓存行。`MainLWLockArray` 是所有内置锁的数组，按 `*_LWLOCK_OFFSET` 分区。

### 本地持有表

`held_lwlocks[MAX_SIMUL_LWLOCKS]`（`MAX_SIMUL_LWLOCKS = 200`）记录「当前进程拿着的锁」：`LWLock *lock` 加 `LWLockMode mode`。它是释放时「你确实拿着吗」的依据，也是出错时 `LWLockReleaseAll` 的依据。另有 `num_held_lwlocks`。

### tranche 与共享内存里的登记表

`LWLockTrancheShmemData`（`LWLockTranches`）是扩展自建 tranche 的登记处：`user_defined[MAX_USER_DEFINED_TRANCHES]` 每项有 `name[NAMEDATALEN]` 与 `main_array_idx`，`num_user_defined`，加一个 `slock_t lock` 保护。`MAX_USER_DEFINED_TRANCHES = 256`。

### 状态字的位怎么用

共享模式下，每个持有者在状态字里贡献一个「1」。排他持有者把整个低位域设成哨兵值。这样「当前有没有排他者」就是一次按位与判断，「有多少个共享持有者」就是直接读数。三个高位的标志位让等待与唤醒不需要额外字段：`HAS_WAITERS` 表示队列非空，`WAKE_IN_PROGRESS` 表示已经有释放者在唤醒别人——有了它，两个释放者不会同时去叫醒同一批人。

### 等待队列的节点在哪

等待者用的不是普通的链表节点，而是 `PGPROC` 里现成的 `lwWaitLink` 字段（`proclist_head` 就是「每条记录自带节点」的链表）。所以一个 `PGPROC` 同时可以排在一个 LWLock 的等待队列上、也在常规锁的等待队列上有另一个链接。两种等待的字段是分开的：`lwWaiting` / `lwWaitMode` 讲 LWLock，`waitLock` / `waitProcLink` 讲常规锁。

### 自旋锁保护的是什么

`waiters` 这条链表由一把自旋锁保护——只有对它增减节点的那一下需要锁。共享内存里的状态字本身靠原子操作更新，不需要这把锁。注释里说得很明确：这把自旋锁只保护很短的队列操作与状态转换，不是持锁期间一直拿着去保护整个临界区。

模式只有两个合法值：`LW_SHARED` 与 `LW_EXCLUSIVE`。`LWLockAcquire` 一进来就断言这一点——其它模式在编译期枚举里也不存在。

`LWLockPadded` 是按缓存行对齐后的类型，数组的每一项都是一整个缓存行的大小。

## 机制是什么


LWLock 针对数据库内部共享结构的并发保护，支持共享模式与排他模式，使用原子状态和等待队列控制竞争。无竞争时尽量通过原子操作快速取得；竞争时等待者登记并睡眠，释放者按状态唤醒适当等待者。

它不是 SQL 层表锁，也不维护事务锁兼容矩阵；后者由常规 lock manager 提供，并依赖 LWLock 保护自己的共享状态。LWLock 也不是条件变量或自旋锁的通用替代品：它有特定的共享/排他持有规则、等待队列和 tranche 诊断归类。短临界区是预期用途，不能在持锁期间执行可能长期阻塞的工作。

LWLock 针对数据库内部共享结构的并发保护，支持共享模式与排他模式，使用原子状态和等待队列控制竞争。无竞争时尽量通过原子操作快速取得；竞争时等待者登记并睡眠，释放者按状态唤醒适当等待者。

它不是 SQL 层表锁，也不维护事务锁兼容矩阵；后者由常规 lock manager 提供，并依赖 LWLock 保护自己的共享状态。LWLock 也不是条件变量或自旋锁的通用替代品：它有特定的共享/排他持有规则、等待队列和 tranche 诊断归类。短临界区是预期用途，不能在持锁期间执行可能长期阻塞的工作。

源码顶部注释还讲了一段历史：早期实现是一个用自旋锁保护状态的普通读写锁，结果「高频拿下共享锁」的工作负载下，大家常常在这把排他自旋锁上白转——明明共享模式是空闲的——所以后来改成了对「无排他者时拿共享锁」免等待的设计。

## 怎么实现的


`LWLockInitialize` 初始化锁状态、等待队列和 tranche 标识。获取时 `LWLockAcquire` 先尝试原子修改状态：共享模式在无排他者且未被排他等待策略阻挡时增加共享持有计数；排他模式要求当前锁无持有者。失败后，等待者在保护队列的自旋锁下登记自己的 PGPROC 状态与请求模式，随后释放队列保护并睡眠。

释放者 `LWLockRelease` 原子更新持有状态；当锁达到可唤醒条件时，操作等待队列并唤醒符合策略的进程。被唤醒者仍需重新竞争并验证状态，而不是把唤醒当成锁已授予。共享/排他冲突与等待者排队共同避免同时进入不兼容临界区；自旋锁只保护短暂的队列及状态转换，并非持有整个用户临界区。

锁可附带 tranche 用于统计与诊断；共享内存规划者负责分配锁结构及初始化。锁持有者通常需在错误路径释放锁，某些 API 维护本地持锁追踪以支持检查。LWLock 不自动检测所有业务级死锁，也不回滚临界区内已修改的数据。

`LWLockInitialize` 初始化锁状态、等待队列和 tranche 标识。获取时 `LWLockAcquire` 先尝试原子修改状态：共享模式在无排他者且未被排他等待策略阻挡时增加共享持有计数；排他模式要求当前锁无持有者。失败后，等待者在保护队列的自旋锁下登记自己的 PGPROC 状态与请求模式，随后释放队列保护并睡眠。

释放者 `LWLockRelease` 原子更新持有状态；当锁达到可唤醒条件时，操作等待队列并唤醒符合策略的进程。被唤醒者仍需重新竞争并验证状态，而不是把唤醒当成锁已授予。共享/排他冲突与等待者排队共同避免同时进入不兼容临界区；自旋锁只保护短暂的队列及状态转换，并非持有整个用户临界区。

锁可附带 tranche 用于统计与诊断；共享内存规划者负责分配锁结构及初始化。锁持有者通常需在错误路径释放锁，某些 API 维护本地持锁追踪以支持检查。LWLock 不自动检测所有业务级死锁，也不回滚临界区内已修改的数据。

补充一点实现事实：`LWLockAcquire` 用 `HOLD_INTERRUPTS()` 包住整段获取，防止在改共享内存状态的半途中被取消信号打断；`held_lwlocks[]` 是一张本地表，用来在释放时核对「确实拿着」并在出错时逐个释放。

## 一次操作里数据怎么变


### 一次无竞争的获取

`LWLockAcquire(lock, mode)`：`LWLockAttemptLock(lock, mode)` 做一次 CAS —— 共享模式在没有排他者时 +1，排他模式在 lockcount 为 0 时换进 `LW_VAL_EXCLUSIVE`。成功则退出循环，把 `(lock, mode)` 记进 `held_lwlocks[]`，`num_held_lwlocks++`，返回。

### 一次有竞争的获取

1. 第一次 `LWLockAttemptLock` 返回需要等（共享模式遇到排他者，或排他模式遇到任何持有者）。
2. `LWLockQueueSelf(lock, mode)`：在保护队列的自旋锁下把自己的 `lwWaitLink` 挂到 `lock->waiters` 上，并在 state 里置上最高位的 `LW_FLAG_HAS_WAITERS`。
3. 再试一次 `LWLockAttemptLock`：成功 → `LWLockDequeueSelf` 把自己从队列摘下 → 退出循环。
4. 仍未成功：`PGSemaphoreLock(proc->sem)` 睡下；被唤醒后清掉 `LW_FLAG_WAKE_IN_PROGRESS`，回到循环。

### 一次释放

`LWLockRelease(lock)`：

1. 从 `held_lwlocks[]` 末尾往前找 `lock`，找不到 → `elog(ERROR, "lock %s is not held")`。
2. 记下 `mode`，把这一项从数组里移除（后面的前移一格），`num_held_lwlocks--`。
3. `pg_atomic_sub_fetch_u32(&lock->state, 按 mode 减 LW_VAL_EXCLUSIVE 或 LW_VAL_SHARED)` 得到旧的 state。
4. `check_waiters` 只有在 `(oldstate & LW_FLAG_HAS_WAITERS) && !(oldstate & LW_FLAG_WAKE_IN_PROGRESS) && (oldstate & LW_LOCK_MASK) == 0` 时才为真 —— 然后调 `LWLockWakeup(lock)`。
5. `RESUME_INTERRUPTS()`。

### 一次等待变量值变化

`LWLockWaitForVar(lock, valptr, oldval, ...)`：在锁持有者可以 `LWLockUpdateVar` 改这个 `pg_atomic_uint64` 的值；等待者等「值变了」或者「锁空了」。`LWLockReleaseClearVar(lock, valptr, val)` 是 `pg_atomic_exchange_u64(valptr, val)` 后 `LWLockRelease` —— 放锁前把变量设成「空闲值」。

### 一次被唤醒之后

`LWLockWakeup` 在释放者的语境里跑：它把队列里的等待者逐个看过去，按当前可授予的模式决定哪些可以被叫醒。被叫醒的进程从 `PGSemaphoreLock` 返回，先检查 `proc->lwWaiting` 是否已经变回「未等待」——如果被叫醒的原因不是这把锁（唤醒信号会累积），它会 `extraWaits++` 再睡。真正被放行的那个，回到循环去再做一次 `LWLockAttemptLock`。因为授权不是由释放者直接完成的，而是「释放者叫醒、等待者自己再抢」，不可避免会出现「被叫醒时锁已被别人抢走」的情形——这时等待者就再睡一次。

### 一次多把锁的持有

`LWLockAcquire` 每拿到一把就往 `held_lwlocks[]` 里追加一条。按固定顺序拿多把锁时，释放一般按相反顺序——`LWLockRelease` 从数组末尾往前找，正好也是释放最近拿的那把时的常见顺序。若某次释放找的不是末尾那把，它会把后面的条目整体前移一格，数组里不留空洞。

### 一次错误后的清理

`LWLockReleaseAll` 在 `ereport(ERROR)` 之后被调用：它循环放掉 `held_lwlocks[]` 里剩下所有的锁；每放一把前先 `HOLD_INTERRUPTS()` 配对 `LWLockRelease` 内部的那一次 `RESUME_INTERRUPTS()`。最后 `Assert(num_held_lwlocks == 0)`。注释里还说明：这个函数要在 LWLock 子系统尚未初始化时也能安全调用，那时 `num_held_lwlocks` 是 0，什么都不做。

排队与唤醒都要经过这把自旋锁，而两次尝试拿锁（排队前后各一次）都是原子操作，不碰它。

## 边界与常见误解


- 以为 LWLock 是常规锁的轻量版：它没有冲突矩阵、没有死锁检测，只有共享/排他两种模式与一个队列；常规锁的事务语义完全不同。
- 以为拿 LWLock 后可以睡：短临界区是前提；持锁做 I/O 会把所有等这把锁的后端一起卡住。
- 以为 LWLock 会自动检测所有死锁：它只按固定顺序拿多把锁时不会死锁——顺序是调用者的责任。
- 以为 `state` 断开的两部分里 refcount 与 flags 互不干扰：错，它们共享一个 32 位字，靠掩码区分。
- 以为 `LW_VAL_EXCLUSIVE` 是随便的整数：它是 `MAX_BACKENDS + 1`，靠 `StaticAssertDecl` 保证它是 2 的幂、不与 `LW_FLAG_MASK` 重叠。
- 以为 `held_lwlocks[]` 容量无限：超过 `MAX_SIMUL_LWLOCKS = 200` 会 `elog(ERROR, "too many LWLocks taken")`。
- 以为 tranche 只是统计标签：它还出现在等待事件名里，是 `pg_stat_activity` / `pg_locks` 这类诊断里「在等哪个锁」的依据。
- 以为释放时只减计数不管等待者：`check_waiters` 为真时必须 `LWLockWakeup`，否则等待者会饿死。
- 以为拿锁不需要 HOLD_INTERRUPTS：`LWLockAcquire` 一进来就 `HOLD_INTERRUPTS()`，因为被取消信号打断到一半的共享内存状态是危险的。
- 以为排队之后就能睡：`LWLockQueueSelf` 之后还要再 `LWLockAttemptLock` 一次——因为排队期间锁可能已经放开。
- 以为释放者直接「授予」等待者：确实会叫醒，但等待者醒来还得自己 `LWLockAttemptLock` —— 所以唤醒与获得不是同一件事。

## 关键取舍


- 快速路径使用原子操作而非每次都进通用锁管理器，降低内部共享结构访问开销；代价是状态机和内存序协议复杂。
- 竞争时排队睡眠而不是无限自旋，避免高竞争下浪费 CPU；低竞争场景则通过快速路径避免系统调用成本。
- 以有限模式（共享/排他）换取较小同步原语；若改用通用事务锁，内部热点会承担更多元数据与兼容检查开销；若只用自旋锁，持锁临界区稍长时会消耗 CPU。

- 快速路径使用原子操作而非每次都进通用锁管理器，降低内部共享结构访问开销；代价是状态机和内存序协议复杂。
- 竞争时排队睡眠而不是无限自旋，避免高竞争下浪费 CPU；低竞争场景则通过快速路径避免系统调用成本。
- 以有限模式（共享/排他）换取较小同步原语；若改用通用事务锁，内部热点会承担更多元数据与兼容检查开销；若只用自旋锁，持锁临界区稍长时会消耗 CPU。
- 状态字把「共享计数」与「排他哨兵」放进同一个 32 位字：一次 CAS 就能判断并更新；代价是依赖 `MAX_BACKENDS + 1` 的数值性质，由断言保证。
- 被唤醒之后还要重新抢：释放者不直接把锁授给某人，避免「唤醒即授予」带来的进程切换与行使的复杂性；代价是被唤醒者可能发现锁已被别人拿走而再睡一次。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/lwlock.c` | `LWLockInitialize` | 初始化锁状态及 tranche |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockAcquire` | 获取共享或排他锁，必要时排队等待 |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockRelease` | 释放锁并在适当时唤醒等待者 |
| `src/include/storage/lwlock.h` | `LWLock` | 锁结构与接口声明 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/lmgr/lwlock.c` | `LWLockInitialize` | 初始化锁状态及 tranche |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockAcquire` | 获取共享或排他锁，必要时排队等待 |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockRelease` | 释放锁并在必要时唤醒等待者 |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockWakeup` | 按可授予状态唤醒队列中的等待者 |
| `src/backend/storage/lmgr/lwlock.c` | `LWLockWaitForVar` | 等一个变量的值变化 |
| `src/include/storage/lwlock.h` | `LWLock` | 锁结构：tranche、state、waiters |

## 参考


- [PostgreSQL 官方文档：锁与并发控制](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 官方文档：LWLock 等待事件](https://www.postgresql.org/docs/current/monitoring-stats.html#WAIT-EVENT-TABLE)
- [PostgreSQL 源码：lwlock.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/lwlock.c)

- [PostgreSQL 官方文档：显式锁定](https://www.postgresql.org/docs/current/explicit-locking.html)
- [PostgreSQL 官方文档：等待事件（含 tranche 名）](https://www.postgresql.org/docs/current/monitoring-stats.html#WAIT-EVENT-LWLOCK)
- [PostgreSQL 源码：lwlock.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/lmgr/lwlock.c)
- [PostgreSQL 源码：lwlock.h](https://github.com/postgres/postgres/blob/master/src/include/storage/lwlock.h)

## 与主核 / AI 的关系


多模态主核中共享目录、缓冲池元数据等短临界区可采用类似的读共享/写排他锁；需区分管理锁与数据锁、避免长时间持锁，也要明确异常释放和等待公平性。该原语不限制 AI 算法，但可用于保护其共享索引元数据。

主核如果要实现真正的共享内存并发结构，LWLock 的「原子状态 + 睡着排队 + 唤醒后重试」是一个可借鉴的骨架；但它的正确性依赖固定的拿锁顺序与短临界区纪律，不能不加修改地用于任意临界区。它也不提供事务语义或死锁检测。

