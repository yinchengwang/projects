---
project: postgres
feature: synchronous-wal-wait
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlogwait.c
    symbols: [WaitForLSN, WaitLSNWakeup, WaitLSNCleanup]
---

# WAL/LSN 等待与唤醒

<figure class="wiki-viz" data-viz="postgres-b18-synchronous-wal-wait" data-kind="flow-chart" data-title="WAL/LSN 等待与唤醒：按 LSN 排序的等待堆与原子最小值"></figure>

## 一句话职责


LSN 等待器把 backend 对某条 WAL 进度线的等待注册到共享内存，由真正推进 replay/write/flush 位置的进程在越过目标时以 latch 唤醒它。

它提供一族「等到某个 WAL 位置达到某种进度」的同步原语：等待者登记自己的目标，进度推进者（恢复、接收、刷盘）在推进后调用唤醒入口，到期的等待者被重新唤醒并自行复核。等待本身不推进任何进度，也不产生 I/O；它是条件满足的通知机制。

## 先讲个场景


在复制体系里，「WAL 到了某个位置」这句话有几种不同的含义。在主库上，它指的是**已经刷到磁盘的 flush LSN**；在备库上，它可能是**已经收到并写进 WAL 文件的 write 位置**、**已经 fsync 的 flush 位置**，或者**已经被启动进程重放到的 replay 位置**。有些操作需要等到其中某一个到达某个位置：比如某个查询要等「主库的 flush 到了 X」；比如复制相关的工具要等「备库重放到了 X」。
如果每个等待者都在共享内存里留一个条件、由进度推进者每次去扫描，那么等待者越多，推进进度的那条热路径就越慢 —— 而它恰恰是每秒都在跑的。`xlogwait.c` 的做法是把等待者组织成按目标 LSN 排序的堆，并维护一个「当前最小的被等待 LSN」的原子量。唤醒者先无锁地比较一下：如果最小的目标都还没到，就什么都不用做。只有确实有人可能到期了，才去拿锁、从堆顶把到期的弹出来。
这一页讲这套等待与唤醒设施：共享结构、四种等待类型各自对应哪个进度、等待循环怎么防止漏掉唤醒、唤醒者怎么做到「锁外戳一下」、以及超时、恢复结束、陈旧唤醒这几种边界。它**不**定义同步复制的策略（等几个副本、等哪种确认由别的机制决定），也不负责 WAL 的生成、写出与重放本身。

## 数据结构长什么样


### `WaitLSNState`

```c
typedef struct WaitLSNState
{
    pg_atomic_uint64 minWaitedLSN[WAIT_LSN_TYPE_COUNT];
    pairingheap waitersHeap[WAIT_LSN_TYPE_COUNT];
    WaitLSNProcInfo procInfos[FLEXIBLE_ARRAY_MEMBER];
} WaitLSNState;
```

`minWaitedLSN[]` 每种类型一个原子量：当前最小的被等待 LSN，没有等待者时为 `PG_UINT64_MAX`。`waitersHeap[]` 每种类型一棵配对堆，比较函数 `waitlsn_cmp` 按 `waitLSN` 排序（小的在堆顶；返回正数表示第一个更大）。`procInfos[]` 是柔性数组，按进程号索引，长度是 `MaxBackends + NUM_AUXILIARY_PROCS`。整个结构由 `WaitLSNLock`（一把 LWLock）保护，只有 `minWaitedLSN` 的读是无锁的。

### `WaitLSNProcInfo`

字段：`XLogRecPtr waitLSN`（在等的位置）、`WaitLSNType lsnType`（等哪种进度）、`ProcNumber procno`（自己被唤醒时用的进程号）、`bool inHeap`（是否还在堆里）、`pairingheap_node heapNode`（堆节点）。一个进程同一时刻只等一种类型，所以一个 `inHeap` 标志就够了。

### 结果与类型枚举

`WaitLSNResult`：`WAIT_LSN_RESULT_SUCCESS`、`WAIT_LSN_RESULT_NOT_IN_RECOVERY`、`WAIT_LSN_RESULT_TIMEOUT`。`WaitLSNType`：`WAIT_LSN_TYPE_STANDBY_REPLAY`、`WAIT_LSN_TYPE_STANDBY_WRITE`、`WAIT_LSN_TYPE_STANDBY_FLUSH`、`WAIT_LSN_TYPE_PRIMARY_FLUSH`；`WAIT_LSN_TYPE_COUNT` 等于最后一个加一。每个类型在 `WaitLSNWaitEvents[]` 里对应一个等待事件名（`WAIT_EVENT_WAIT_FOR_WAL_REPLAY`、`WAIT_EVENT_WAIT_FOR_WAL_WRITE`、`WAIT_EVENT_WAIT_FOR_WAL_FLUSH`），在 `pg_stat_activity` 里显示为「waiting for WAL ...」。

### 堆的实现与 `inHeap` 的两种写者

配对堆（pairing heap）是一种支持「取最小」「插入」「删除任意节点」的优先队列，源码在 `lib/pairingheap.c`。这里每类只用到「插入」「取最小并删除」「按节点删除」三种操作。`inHeap` 由等待者自己在锁下置真，唤醒者可以在锁下置假（把它从堆里摘掉时）。因此等待者读它时可能看到假（确定被摘了）或一个「过时的真」（其实刚被摘）—— 两种都安全，因为假的时候它要重新登记，真的时候它去锁下检查。

### 静态的唤醒批

`WAKEUP_PROC_STATIC_ARRAY_SIZE` 是 16：`wakeupWaiters` 在栈上开一个 `ProcNumber wakeUpProcs[16]` 数组，每次拿锁最多摘 16 个，放锁后逐个 `SetLatch`，若本批满了再循环。注释说 16 个「在绝大多数情况下一次就能把所有等待者唤醒」。

### 为什么用「最小值 + 排序堆」而不是一个条件变量广播

设想等待者各自有一个条件变量，唤醒者在每条 WAL 应用后广播一次：广播要遍历所有等待者、逐个唤醒，而且被唤醒的大多数根本还没到期，白白醒来又睡下。改成「按目标 LSN 排序的堆」后，唤醒者只需要看堆顶：堆顶都没到，其余更不可能到。那把「最小值」再单独放进一个原子量，是为了让「没到」这个最常见判断完全不碰锁 —— 单线程恢复里每条记录都推进，锁竞争会很明显。

### 为什么 `procInfos` 是柔性数组而不是指针数组

因为它在共享内存里按固定大小分配：`WaitLSNShmemRequest` 用 `offsetof(WaitLSNState, procInfos) + (MaxBackends + NUM_AUXILIARY_PROCS) * sizeof(WaitLSNProcInfo)` 算出总大小，一次申请。进程号直接做下标，既不用哈希，也不用指针 —— 共享内存里的指针在各后端地址可能不同，用下标最稳。每个进程恰好一个槽，跟 `PGPROC` 的编号一一对应。

### 原子量与屏障

`minWaitedLSN[i]` 用 `pg_atomic_uint64`：写的一方在锁内用 `pg_atomic_write_membarrier_u64` 发布，读的一方的快速路径用 `pg_atomic_read_membarrier_u64` 读。这样保证「等待者被入堆」这件事先于「最小值更新」对唤醒者可见；否则唤醒者可能读到旧的最小值（较大）而漏掉刚入堆的等待者。漏掉的后果不是永久丢失，因为等待者入堆之后还会自己重查一次进度，但内存序仍要配对，源码对此有注释说明。

## 机制是什么



写入/回放事务会产生不同阶段的 WAL 进度：主库有 flush LSN，standby 有 replay、receive-write、receive-flush LSN。某些操作要等指定的 WAL 位置已达到阶段条件；若每个请求都扫描所有 backend，会让进度推进路径成本随 waiter 数量线性增长。`xlogwait.c` 为每种 `WaitLSNType` 维护一棵按目标 LSN 排序的 pairing heap，并缓存 `minWaitedLSN[type]`。唤醒者先以原子最小值做无锁快速排除，只有可能有 waiter 到期时才取 `WaitLSNLock` 处理 heap。

本页描述的是**等待指定 LSN 到达并唤醒**，不定义同步复制策略：哪些 standby 被认为同步、需要等待多少个副本、`synchronous_commit` 的策略都由 `syncrep.c`（WAL 发送/同步复制层）决定。`WaitForLSN` 的四种类型是 primary flush 与 standby replay/write/flush，不含「同步副本确认应用到 LSN」这种策略语义。它也不负责 WAL 生成、写盘或 redo 本身，推进进度的是 xlog writer、walreceiver 与 startup recovery；等待器只记录条件并睡眠。

共享结构 `WaitLSNState` 中，`procInfos[]` 每个 backend 一项（包含目标 `waitLSN`、类型、proc number、heap membership flag 与 heap node），`waitersHeap[]` 和 `procInfos[]` 在 `WaitLSNLock` 下维护；`minWaitedLSN[]` 是带 memory barrier 的 atomic 快速摘要。每进程最多等待一种 LSN 类型。等待者睡在自己的 `MyLatch` 上，因此唤醒是通知「重新检查进度」而非把条件结果直接交给它。

这套设施解决的是「多个等待者 + 一个高频推进者」的匹配问题。朴素做法是每次推进都检查一遍所有等待者，代价与等待者数量成正比；这里把等待者按目标排好序，推进者只要看最小的那个就知道有没有人到期，而这个「最小」还是放在一个原子量里的，所以最坏情况下的每次推进只多一次原子读。真正需要动数据结构的，只有「确实有人到期」的那部分。

四种类型的语义各不相同：`STANDBY_REPLAY` 等的是重放位置；`STANDBY_WRITE` 等的是「已写入」位置，但不低于重放位置（因为被重放的 WAL 必然已在盘上）；`STANDBY_FLUSH` 等的是「已 fsync」位置，同样不低于重放位置；`PRIMARY_FLUSH` 等的是本机的 flush LSN。这种「取较大者」的定义让等待条件更宽松，也更符合「这份数据已经确认在磁盘上」的真实含义。

还有一点是「谁在等」与「等什么」的关系。这套设施里的 waiter 是后端进程（每个进程一个槽位，类型只能选一种），等待入口 `WaitForLSN` 是一个阻塞调用，返回三种结果之一。它不是为「某个后台进程顺便看一眼有没有人等」设计的，而是为「当前进程需要阻塞直到条件满足」设计的 —— 相应地，它也必须在进程退出、事务中止时能够清理自己的登记。

## 怎么实现的


1. **注册 waiter。** `WaitForLSN(type, targetLSN, timeout)` 确认共享状态已初始化、proc number 有效，先注册共享内存退出清理 callback（顺序保证它在 `ProcKill` 前移除 waiter）。`addLSNWaiter` 在 `WaitLSNLock` 排他锁下填入 `procInfos[MyProcNumber]`，把节点插入对应 heap，更新该类型最小目标 LSN 的原子缓存；解锁后留 injection point 供竞态测试。
2. **重查当前阶段位置。** 每轮用 `GetCurrentLSNForWaitType` 获取相应进度：replay 直接读 replay LSN；standby write/flush 取接收位置与 replay 位置两者的最大值，因为 replay 到达的 WAL 已存在于 base backup、归档还原或此前 streaming 数据中，不必要求 walreceiver 再接收一遍；primary flush 读本机 flush LSN。随后比对 `targetLSN <= currentLSN`，避免目标恰好在注册与睡眠之间到达造成丢失唤醒。
3. **睡眠及恢复结束处理。** 若仍未到目标，先处理 interrupt，再用 `WaitLatch(MyLatch, WL_LATCH_SET | WL_POSTMASTER_DEATH [| WL_TIMEOUT])` 等待。standby 型 wait 每轮还检查 `RecoveryInProgress()`；恢复结束时先删除 waiter，再重新读一次最终位置，只有 promotion 已触发且目标已达才返回 success，否则返回 `NOT_IN_RECOVERY`。postmaster death 返回 FATAL；deadline 到期后返回 timeout。
4. **进度推进者选择性唤醒。** `WaitLSNWakeup` 读取 `minWaitedLSN`；若它比当前进度还大就无需取锁。否则 `wakeupWaiters` 在排他锁下从 heap 最小值开始弹出所有已到期 waiter（每批最多 `WAKEUP_PROC_STATIC_ARRAY_SIZE`，源码常量为 16），标记 `inHeap=false` 并更新 min cache；释放锁之后才逐个 `SetLatch`，避免在共享锁内做较慢的唤醒操作。批次满时循环处理剩余 waiter。
5. **移除与 stale wakeup 复原。** 正常结束、timeout、recovery 结束、事务 abort 都调用清理；`WaitLSNCleanup` 依据本进程记录类型调用 `deleteLSNWaiter`，而 backend 退出 callback 兜底清理。由于 walreceiver 的 `writtenUpto/flushedUpto` 在新 timeline 或 streaming restart 时可能回退，已被 waker 移出 heap 的 waiter 可能收到 stale latch；`WaitForLSN` 发现 `inHeap=false` 就重新注册并重读进度，再决定睡眠或返回，避免遗漏重启后的新一轮推进。

真实唤醒者分属三类：`xlogrecovery.c` 每条 WAL record apply 后以 `lastReplayedEndRecPtr` 唤醒 standby replay/write/flush（replay 到达也意味着已写且已 flush）；`walreceiver.c` 收到并写入 WAL 后唤醒 standby write，fsync 并更新共享 flush 位置后唤醒 standby flush；primary `xlog.c` 在 flush 完成且释放高竞争 WAL 锁之后唤醒 primary flush。promotion 时传入 `InvalidXLogRecPtr` 表示清空该类型所有 waiter。

补充关于清理的设计。`WaitLSNCleanup` 可以被多处调用（例如事务中止路径）：它只是拿自己的那个槽位、按记录的 `lsnType` 调 `deleteLSNWaiter`。如果自己没在等（`inHeap` 为假），`deleteLSNWaiter` 的无锁快路径会直接返回。而共享内存初始化时 `procInfos` 被清零，所以「从未用过的槽位」的 `lsnType` 是 0，恰好是合法的枚举值 —— 源码注释特意说明了这一点，所以清理对未用过的槽位也是安全的。

另一个是进程退出时的顺序问题。`WaitLSNShmemExit` 通过 `on_shmem_exit` 注册，且只注册一次（静态标志）；它会调用 `WaitLSNCleanup`。因为 `on_shmem_exit` 的回调是后注册先执行，`WaitForLSN` 在等待前才注册的这个回调会早于更早注册的 `ProcKill` 执行 —— 这样才能保证在进程槽被新进程复用之前，等待项已经从堆里摘掉了。否则堆里会留着一个指向已被复用槽位的节点，唤醒时可能错误地唤醒不相干的新进程（虽然那只是多戳一下 latch，无害，但堆本身会出错）。

## 一次操作里数据怎么变


### 一次等待

`WaitForLSN(lsnType, targetLSN, timeout)`：断言 `waitLSNState` 已初始化、`MyProcNumber` 在范围内；取 `procInfo = &waitLSNState->procInfos[MyProcNumber]`。`RegisterWaitLSNShmemExit()` 注册退出回调（只注册一次）：注释解释了为什么必须在登记之前注册 —— `on_shmem_exit` 的回调按注册的逆序执行，先注册的这个会在更早注册的 `ProcKill` 之前跑，从而在进程槽被复用之前把等待项摘掉。若 `timeout > 0`：`endtime = TimestampTzPlusMilliseconds(GetCurrentTimestamp(), timeout)`，唤醒事件加上 `WL_TIMEOUT`。`addLSNWaiter(targetLSN, lsnType)`：拿排他锁、填 `procno`/`waitLSN`/`lsnType`、断言 `!inHeap`、`pairingheap_add`、`inHeap = true`、`updateMinWaitedLSN(lsnType)`、放锁；锁外有一个注入点 `wait-for-lsn-after-register` 供竞态测试。

循环体：`currentLSN = GetCurrentLSNForWaitType(lsnType)`。若这是 standby 类型且 `!RecoveryInProgress()`：`deleteLSNWaiter`，再重读一次 `currentLSN`（恢复结束后的最终位置是稳定的），若 `PromoteIsTriggered() && targetLSN <= currentLSN` 返回 SUCCESS，否则返回 NOT_IN_RECOVERY。否则若 `targetLSN <= currentLSN` 就 `break` 退出循环。`CHECK_FOR_INTERRUPTS()`。然后看 `procInfo->inHeap`：为假说明 waker 已经把我们摘掉了（但进度没到 —— 可能位置又回退了），此时 `addLSNWaiter` 重新登记并 `continue`。若有超时，算 `delay_ms = TimestampDifferenceMilliseconds(GetCurrentTimestamp(), endtime)`，`<= 0` 就 `break`。`rc = WaitLatch(MyLatch, wake_events, delay_ms, WaitLSNWaitEvents[lsnType])`；若 `rc & WL_POSTMASTER_DEATH` 则 `ereport(FATAL, "terminating connection due to unexpected postmaster exit", errcontext("while waiting for LSN"))`；`ResetLatch(MyLatch)`，回到循环头。

退出循环后：`deleteLSNWaiter(lsnType)`（可能已被 waker 摘掉，安全）；若 `targetLSN > currentLSN` 返回 TIMEOUT，否则 SUCCESS。

### 一次唤醒

`WaitLSNWakeup(lsnType, currentLSN)`：若 `currentLSN` 有效且 `pg_atomic_read_membarrier_u64(&minWaitedLSN[i]) > currentLSN` 直接返回 —— 这是最常见的路径：没有任何人的目标到了。否则调 `wakeupWaiters(lsnType, currentLSN)`。`currentLSN` 无效时不做这个快速判断，直接进 `wakeupWaiters`，那里对每一项都不做 `waitLSN > currentLSN` 的比较（因为 `XLogRecPtrIsValid` 为假就跳过这个判断），于是全部弹出 —— 这就是「全部唤醒」的用法。

`wakeupWaiters` 的循环：拿排他锁；`while (!pairingheap_is_empty)` 取堆顶；若 `currentLSN` 有效且 `procInfo->waitLSN > currentLSN` 就 `break`；否则把 `procno` 记进数组、`pairingheap_remove_first`、`inHeap = false`；数组满 16 个也 `break`。`updateMinWaitedLSN(lsnType)`、放锁。然后对数组里每个进程 `SetLatch(&GetPGProcByNumber(procno)->procLatch)`。若本批正好满了 16 个就再来一轮。注释解释了在锁外 `SetLatch` 为什么安全：`procLatch` 从不被释放，最坏的情况是给了一个错误的进程或一个已经不等的进程，戳一下无害。

### 进度从哪里读

`GetCurrentLSNForWaitType`：`STANDBY_REPLAY` → `GetXLogReplayRecPtr(NULL)`；`STANDBY_WRITE` → `Max(GetWalRcvWriteRecPtr(), GetXLogReplayRecPtr(NULL))`；`STANDBY_FLUSH` → `Max(GetWalRcvFlushRecPtr(NULL, NULL), GetXLogReplayRecPtr(NULL))`；`PRIMARY_FLUSH` → `GetFlushRecPtr(NULL)`。注释解释了后两个取最大值的理由：重放位置之前的 WAL 一定已经在磁盘上（来自基础备份、归档恢复或之前的流），没有理由要求 walreceiver 再收一遍。注释还说明这四个来源都提供内存屏障语义（前两个显式、后两个用自旋锁）。

### 谁调用唤醒

恢复主循环每应用一条记录后，用 `lastReplayedEndRecPtr` 唤醒 `STANDBY_REPLAY`、`STANDBY_WRITE`、`STANDBY_FLUSH` 三种（重放意味着 WAL 已经写过也刷过）；walreceiver 在写入后唤醒 write、在 fsync 后唤醒 flush；主库 `XLogFlush` 在放掉写锁之后唤醒 `PRIMARY_FLUSH`。提升时传 `InvalidXLogRecPtr` 把该类型的等待者全部唤醒，让它们发现「恢复已结束」。

## 边界与常见误解


- 以为 `WaitForLSN` 是同步复制：不是。它只负责「等某个进度到某个位置」；哪些副本算同步、等几个、等哪种确认是别的机制的事。
- 以为唤醒者会检查条件：不会。唤醒者只报告「进度到了这里」，等待者自己重新比较。
- 以为等待者会被直接设置一个「成功」标志：不会。唤醒只是 `SetLatch`，等待者醒来重查。
- 以为每次进度推进都要拿 `WaitLSNLock`：不用。`minWaitedLSN` 的原子读在锁外先过滤，绝大多数推进根本不会进锁。
- 以为「当前进度」对四种类型是同一个值：不是。主库是 flush LSN；备库的 write / flush 还要与 replay 位置取较大者。
- 以为 `inHeap` 为假就一定是「已经到目标了」：不是。waker 摘掉它可能是因为进度到了，也可能是位置随后又回退了（新时间线或重启流）—— 所以等待者要重新登记。
- 以为唤醒是在锁内做的：不是。摘完放锁后才逐个 `SetLatch`；代价是可能戳到错误的进程，但无害。
- 以为超时返回成功：只有 `targetLSN <= currentLSN` 才返回 SUCCESS；否则超时返回 TIMEOUT。
- 以为恢复结束后等待一定失败：若 promotion 已触发且目标已经达到，仍返回 SUCCESS；否则返回 NOT_IN_RECOVERY。
- 以为一个进程可以同时等两种 LSN：不行。每个进程一个 `WaitLSNProcInfo`，一个 `inHeap` 标志，一种类型。

## 关键取舍


**按 LSN 排序的 heap 加最小值缓存，而不是每次进度变化扫描全体进程。** 插入/删除 waiter 需要 `WaitLSNLock`，但常态进度事件仅需一次原子比较；只有最小目标已到期才扫描 heap 顶部。放弃的是纯无锁的 heap 更新能力，换来总唤醒成本随「到期 waiter 数」而不是所有注册 waiter 数增长。代价是共享 heap 仍可能有锁竞争；`minWaitedLSN` memory barrier 只能用于跳过无关唤醒，不能替代 heap 锁。

**在 `WaitLSNLock` 下摘 waiter，但把 `SetLatch` 延后到解锁后。** 放弃的是状态变更与唤醒动作同一临界区的原子性，换取较短锁持有时间。源码注释证明这安全：`procLatch` 不会被释放，最坏只是误设置一个 latch 或设置到已经不再等待的 process；waiter 醒来会自己重新读当前 LSN 并检查条件。

**把 wakeup 定义成「提示重新检查」，并允许 waiter 重注册，而不是相信每次通知都代表条件单调满足。** standby receive 位置在新 timeline/stream restart 时会重置到较低点；已经被弹出 heap 的请求可能醒来时目标仍不满足。实现检测 `inHeap == false` 后重新插入并再读当前位置，代价是少数情况下额外一次锁与循环，换来不会把旧进度误当成新 timeline 的到达证明。相关退化路径真实 caller 是 `walreceiver.c` 的 `RequestXLogStreaming()`：源码注释点明重启会重种 `writtenUpto` / `flushedUpto`。

**promotion/恢复终止时清空 standby waiter，而不是让它无限等待。** `WaitLSNWakeup(type, InvalidXLogRecPtr)` 会跳过 fast-path 并移出该类型所有 waiter；waiter 再根据稳定的最终位置与 `PromoteIsTriggered()` 判断成功还是 `NOT_IN_RECOVERY`。放弃的是进程角色变化后继续等待同一 standby 进度的语义，换来明确终局与资源清理。

- **按目标 LSN 排序的堆 + 原子最小值**：推进路径上的代价是一个原子读；代价是要维护堆与最小值的同步（`updateMinWaitedLSN` 每次增删都重算堆顶）。
- **唤醒与条件检查分离**：唤醒者只报进度，不判断谁成功。代价是等待者醒来要自己重查；收益是唤醒者完全不需要知道等待者的目标。
- **先登记再检查**：避免「目标在登记与睡眠之间到达」而丢掉唤醒。代价是可能多一次循环。
- **锁外 `SetLatch`**：缩短临界区；代价是可能对已离开的进程或无用的进程戳一下（无害）。
- **每批 16 个**：栈上固定数组、放锁后批量唤醒，不占共享内存；代价是等待者超过 16 个时多轮循环。
- **允许「陈旧唤醒」并靠 `inHeap` 重新登记**：不需要精确知道进度是否可能回退，等待者醒来发现不在堆里就重新入堆；代价是偶尔多一轮循环。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlogwait.c` | `WaitForLSN` | 注册 waiter 并在 latch 循环中重读对应 LSN 进度，处理 timeout、promotion/recovery 终止、stale wakeup 重注册与 postmaster death |
| `src/backend/access/transam/xlogwait.c` | `WaitLSNWakeup` | 根据每种等待类型的原子最小目标做无锁排除，再调用 heap 批量摘除已满足项并在锁外 latch 唤醒 |
| `src/backend/access/transam/xlogwait.c` | `WaitLSNCleanup` | 从共享 pairing heap 中移除当前 backend 尚未完成的 waiter，供 abort 与 backend exit 路径确保不会留下悬挂 PGPROC 槽位引用 |

- `src/include/access/xlogwait.h`：`WaitLSNResult`、`WaitLSNType`、`WaitLSNProcInfo`、`WaitLSNState` 与对外函数声明。
- `src/backend/access/transam/xlogrecovery.c`、`walreceiver.c`、`xlog.c`：三种唤醒者的实际调用点。
- `src/backend/lib/pairingheap.c`：这里用到的配对堆实现。

## 参考


- [PostgreSQL 文档：`WAIT` 命令](https://www.postgresql.org/docs/current/sql-wait.html) —— 用户选择 standby replay/write/flush 或 primary flush 的等待入口
- [PostgreSQL 文档：同步复制](https://www.postgresql.org/docs/current/warm-standby.html#SYNCHRONOUS-REPLICATION) —— 同步副本策略与等待指定进度机制的边界
- [PostgreSQL 官方源码：xlogwait.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogwait.c) —— waiter heap、LSN 重查与 latch 唤醒实现

- [PostgreSQL 官方文档：pg_stat_activity 的 wait_event 与 WAL 相关等待](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [PostgreSQL 官方文档：运行时配置中的同步提交](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 源码：xlogwait.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogwait.c)
- [PostgreSQL 源码：xlogwait.h](https://github.com/postgres/postgres/blob/master/src/include/access/xlogwait.h)

## 与主核 / AI 的关系


暂无直接对应。

这是一个「条件变量的一种低成本替代」：不是让每个等待者都去睡在一个条件变量上、由唤醒者广播，而是让等待者按条件值排进一个堆，唤醒者只看最小值。它的前提是条件可以按一个数值排序（这里是 LSN）。对任何「有多个等待者、条件是一个单调递增的量」的系统，这个模式都可以直接借用。

