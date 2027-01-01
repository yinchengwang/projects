---
project: postgres
feature: shared-invalidation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/sinvaladt.c
    symbols: [SIInsertDataEntries, SIGetDataEntries, SharedInvalBackendInit]
---

# 共享失效消息传输原语

<figure class="wiki-viz" data-viz="postgres-a20-shared-invalidation" data-kind="flow-chart" data-title="共享失效广播：环形队列、读游标与重置"></figure>

## 一句话职责


共享失效管理器在后端之间传递有界的失效消息流，并跟踪各接收者的读取进度。

共享失效管理器在后端之间传递有界的失效消息流，并跟踪各接收者的读取进度。每个后端在共享内存里有一格读游标，写者把消息写进环形缓冲并推进一个原子计数；读落后者会被催，再落后就整份缓存作废。

## 先讲个场景


一条 `ALTER TABLE SET SCHEMA` 改动了系统目录。后端 A 做了这件事，可后端 B、C、D 手里还各有一份自己维护的「表长什么样」的本地缓存（relcache）。如果它们继续用旧缓存，就会读到不存在的关系、用错 OID、按错的列数解析元组。
PostgreSQL 的答案是一块共享内存里的**失效公告板**：谁改了元数据，谁就写一条「某某关系/某某 OID 的缓存作废了」进去；所有后端在某个时刻（下次用缓存前、或者被叫醒时）都会来读一遍、按消息逐条清理自己的缓存。公告板是环形缓冲，有上限，所以读落后者要么被催、要么被整体重置。
这页讲的就是这块公告板的实体：`SISeg`（共享内存里的队列）、`ProcState`（每个后端一个读游标）、两把锁（一把给写者、一把给读者），以及「4096 条装不下时怎么办」的整套协议。`sinval.c` 与 `sinvaladt.c` 分工很明确：后者管队列与游标，前者管一条消息怎么从「发出去」走到「在本后端执行清理」。

## 数据结构长什么样


### `SISeg`：共享内存里的公告板

字段：`uint32 minMsgNum`（最旧的、还没被所有人读过的消息号）、`pg_atomic_uint32 maxMsgNum`（下一个要分配的消息号）、`uint32 nextThreshold`（消息数涨到多少就调一次清理）、`SharedInvalidationMessage buffer[MAXNUMMESSAGES]`（4096 项环形缓冲，下标为 `MsgNum % MAXNUMMESSAGES`）、`int numProcs`、`int *pgprocnos`、`ProcState procState[FLEXIBLE_ARRAY_MEMBER]`。

注释把三个游标的关系写得很清楚：`maxMsgNum` 是下一个要写的；`minMsgNum` 是「最旧的还没被所有后端读过的」；每个后端有 `nextMsgNum` 表示它下一条要读哪一条。对每个后端都有 `maxMsgNum >= nextMsgNum >= minMsgNum`。`minMsgNum` 只是**下界**，不严格等于最小的 `nextMsgNum` —— 只有在清理队列时才更新它。

### `ProcState`：每个后端一格

字段：`pid_t procPid`（为 0 表示这一格没在用）、`uint32 nextMsgNum`、`bool resetState`（这个后端需要重置）、`bool signaled`（已经发过 catchup 信号给它）、`bool hasMessages`（有没有未读的消息）、`bool sendOnly`（只发不收 —— 比如恢复期的 startup 进程）、`LocalTransactionId nextLXID`。

`numProcs` 加 `pgprocnos` 是一份**稠密的参加者名单**：把这批进程的 `ProcNumber` 挨个列出来。源码解释了为什么不用 `ProcArray` 那份：一是不想争 `ProcArrayLock`，二是这里只跟踪参与共享缓存失效的进程。`NumProcStateSlots = MaxBackends + NUM_AUXILIARY_PROCS`。

### 六个常量都围绕 4096 这个数

`MAXNUMMESSAGES 4096`（必须为 2 的幂，才能用取模当掩码）、`MSGNUMWRAPAROUND = 4096 × 262144`（消息号快到上限时统一减去它，避免溢出；因为它是 4096 的倍数，环形缓冲里的内容不用动）、`CLEANUP_MIN 2048`（缓冲里至少这么多条才值得清理）、`CLEANUP_QUANTUM 256`、`SIG_THRESHOLD 2048`（落后这么多条就发 catchup 信号）、`WRITE_QUANTUM 64`（一次插入循环最多推入多少条）。

### 两条清单要分开

`ProcArray` 里的那份 `pgprocnos` 记录所有活跃进程；这里的 `pgprocnos` 只记参加强制失效的进程。一个进程退出时会从本名单摘掉，另一个进程加入时会登记上自己的槽（`SharedInvalBackendInit`）。### 为什么用「无限数组」的想象

消息号是单调递增的整数，不是复用的槽号。这样每个后端的读游标就只是一个数：它比某个数小，就说明还没读到那一条。判断「这个人落后了多少条」只要做一次减法；判断「队列里还有多少条没人读完」只要看全局那个最旧的数与最新的数之差。源码注释里把这个模型讲得很清楚：其实缓冲区是环形的，把号对容量取模就得到槽位，取模之所以快是因为容量是常数且是二的幂。

如果直接拿槽号当游标，就麻烦了：4096 条之后同一个槽会被写第二次，读游标的「先后」就无从判断了。加一个独立的「消息号」，前面这层问题就变成两次减法。

### 后端的两种状态位

`resetState` 表示「这个人已经落得太远，下次来读直接告诉他整份作废」。它一旦被置上，这个后端就不再对「最旧未读数」负责 —— 否则它会永远卡住回收。`signaled` 表示「已经有人提醒过他了，不用再催」。这两个位合起来就是一个简单的退避机制：提醒过就不再重复提醒，被通知者动过之后再清零。

### 名单为什么是稠密数组

源码的注释直接点明了动机：`ProcArrayStruct` 里本来就有一份一样的名单，为什么不复用？因为那份名单的读写要拿 `ProcArrayLock`，而失效广播是相当热的路径，访问名单就去碰那个锁，会与快照、提交等路径互相争抢。所以这里另存一份自己的，只在参与过期通知的进程加入退出时改它。

### 一个容易被忽略的字段

`ProcState` 里的 `nextLXID`（下一个本地事务号）看着与失效无关 —— 它其实是借这个地方存「空闲后端的本地事务号」。因为本结构按 `ProcNumber` 索引，源码注释说放在这里「便宜」。当一个后端空闲下来、它的事务号被复活之后，要接着之前的值继续分配，这份值就被暂存在这个槽位里。

## 机制是什么


`sinvaladt.c` 管理共享内存中的失效消息环形缓冲区、消息序号以及每个参与后端的读取游标。生产者写入消息并标记接收方有数据；后端按自身游标批量取出消息。空间回收依据参与回收计算的有效接收者进度：`sendOnly` 后端与已进入 reset 状态的后端不作为普通接收游标；reset 后端需先丢弃本地可失效状态，再重新同步。若环形缓冲区覆盖了其未读内容，后端会被标记为需要整体 reset。

本页只讨论传输原语和队列管理，不展开消息如何使 syscache/relcache 失效，也不重复缓存失效语义。消息传递不是可靠的无限队列：环容量固定，超前接收端可能丢失细粒度历史并被要求清空本地可失效状态。真正的失效解释与本地缓存动作属于上层消费者。

关系缓存、类别缓存这些「后端本地的元数据缓存」在多个进程里各有一份。一个进程改了系统目录，别的进程的副本立刻过期。共享失效（sinval）就是通知机制：谁改了，谁把一条「某某缓存作废」的消息放进共享内存的环形缓冲；所有其他后端在适当的时候读走并按类型清理自己那份。

因为这是「公告板」而不是「点对点」，它有一个硬承诺：每条消息都要被**所有**当时活着的后端读到，才能被遗忘。为了做到这一点，每个后端维护自己的读游标，而全局只保留最旧的「所有人都读过」的位置。缓冲只有 4096 条 —— 有人读得太慢、快满了怎么办？把他标记为「需要重置」，他下一次来读时会得到「你落得太远，把缓存全清掉重来」的答复。

这一层只负责传递消息与记账，它不知道消息的含义，也不直接清理任何缓存 —— 那由上层（`inval.c` / `relcache.c`）按消息类型分派。

## 怎么实现的


共享段 `SISeg` 保存 `minMsgNum`、原子 `maxMsgNum`、固定容量环形消息数组，以及 `ProcState` 数组和活跃 ProcNumber 索引。全局消息号映射到槽位时取模。每个进程状态包含 PID、下条待读消息号、reset/signaled/hasMessages 标志和 sendOnly 属性；新后端通过 `SharedInvalBackendInit` 在写锁下登记，并从当前 `maxMsgNum` 起步，因此加入前的历史消息不需要补读。退出钩子则将槽标 inactive 并从密集索引中移除。

`SIInsertDataEntries` 将任意长度批次切成不超过 `WRITE_QUANTUM` 的片段，持有 `SInvalWriteLock` 串行写入。写入槽位后以带内存屏障的原子写发布新的 `maxMsgNum`，然后标记活跃接收者 `hasMessages`。`SIGetDataEntries` 先用该标记快速跳过空读，再在 `SInvalReadLock` 共享模式下只更新当前后端自己的游标并复制消息；共享模式读锁在这里允许多个后端并行读，但不代表任意代码可用它修改他人状态。

写者可与读者并行，因为写锁保护生产者及队列整理，读锁保护各自的消费状态。`SICleanupQueue` 在需要整理全局游标时升级为独占读锁，计算最慢接收端以推进 `minMsgNum` 并回收槽位。若队列压力上升，会对落后后端发送 `PROCSIG_CATCHUP_INTERRUPT`；无法追上的后端最终可能进入 reset 状态并被排除在最小游标之外，稍后取消息时收到 reset 返回值，必须自行丢弃不再可信的失效状态。

`maxMsgNum` 与消息内容的发布/读取有明确内存顺序要求：消息必须先可见，再让读者看到新上界。消息号接近回绕阈值时，所有相关计数同步减去与环长度整除的偏移，避免移动环内消息。队列管理只保证传输状态一致，不保证消费者已经执行了消息代表的语义动作。

`sinvaladt.c` 是队列本体：`SISeg` 里有 4096 项的环形缓冲、`minMsgNum` 与原子量 `maxMsgNum`、每个后端的 `ProcState`。写入 `SIInsertDataEntries` 按 `WRITE_QUANTUM` 分批，每批拿写锁、必要时清理队列、把消息写进 `buffer[max % 4096]`、用带屏障的原子写发布 `maxMsgNum`，然后给名单上每个后端的 `hasMessages` 置真。读取 `SIGetDataEntries` 只拿读锁的共享模式，只动自己那一格：先清 `hasMessages`、读 `maxMsgNum`、检查 `resetState`，然后从 `nextMsgNum` 逐条拷出，追上就把 `signaled` 清掉。

`sinval.c` 是上层转发：`SendSharedInvalidMessages` 直接调 `SIInsertDataEntries`；`ReceiveSharedInvalidMessages` 反复调 `SIGetDataEntries` 并把消息交给 `invalFunction`，返回 -1 时调 `resetFunction`。它用了静态缓冲和计数器，为的是支持递归调用（缓存清理本身可能触发新的清理）。

落后的一方会被 `SICleanupQueue` 处理：它拿两把锁的排他模式遍历名单，算出真正的 `minMsgNum`、把挡路的（落后超过可用空间）置 `resetState`，从其余里挑出最落后的一个发 `PROCSIG_CATCHUP_INTERRUPT`。收到信号的后端只置 `catchupInterruptPending`；真正的 `ProcessCatchupInterrupt` 在中断检查阶段跑，借一次（必要时新开一次）事务来调 `AcceptInvalidationMessages`。处理完会调 `SICleanupQueue`，把催境信息「接力」传给下一个落后的人。

## 一次操作里数据怎么变


### 一次写入 `SIInsertDataEntries`

把 n 条消息分成每批至多 `WRITE_QUANTUM` 条（64），每批：`LWLockAcquire(SInvalWriteLock, LW_EXCLUSIVE)`；循环读 `numMsgs = maxMsgNum - minMsgNum`，若 `numMsgs + nthistime > MAXNUMMESSAGES || numMsgs >= nextThreshold` 就调 `SICleanupQueue(true, nthistime)`，直到腾出空间；然后 `max = maxMsgNum`，逐条 `buffer[max % MAXNUMMESSAGES] = *data++; max++`；最后 `pg_atomic_write_membarrier_u32(&segP->maxMsgNum, max)` 发布。发布后对名单上每个 `ProcState` 置 `hasMessages = true`（不加锁的写，靠释放写锁时的屏障落到内存），释放锁。

`SendSharedInvalidMessages(msgs, n)` 只是对 `SIInsertDataEntries` 的转发，但它也是上层唯一需要知道的入口。

### 一次读取 `SIGetDataEntries`

先读 `stateP->hasMessages`，假就直接返回 0（无锁的乐观检查）。`LWLockAcquire(SInvalReadLock, LW_SHARED)` 后**先** `stateP->hasMessages = false` —— 注释解释了顺序的理由：若先算要读多少条再清，这中间新到的消息就会被漏掉。然后 `max = pg_atomic_read_membarrier_u32(&segP->maxMsgNum)`。若 `resetState` 为真：`nextMsgNum = max`、清 `resetState` 与 `signaled`、放锁、**返回 -1**（上层据此调 `resetFunction` 整体作废缓存）。否则从 `nextMsgNum` 顺序拷贝到 `data[]` 直到满或追上 `max`；如果 `nextMsgNum >= max` 清 `signaled`（下次还能再被打扰），否则把 `hasMessages` 置回真。放锁返回条数。

### 一次 `SICleanupQueue`

拿写锁（如果调用方没拿）、再拿 `SInvalReadLock` 排他。`min` 从 `maxMsgNum` 起算，`minsig`、`lowbound` 按阈值算好。遍历名单：`resetState` 或 `sendOnly` 的跳过；`nextMsgNum < lowbound` 的置 `resetState = true`（并跳过 —— 不再为它等）；否则更新 `min`，并在未被打扰者里挑最落后的 `needSig`。写回 `segP->minMsgNum = min`；若 `min >= MSGNUMWRAPAROUND` 统一减去一个周期（`maxMsgNum` 用原子的减操作，每个 `nextMsgNum` 也减）。重算 `numMsgs` 与 `nextThreshold`；最后对 `needSig` 发 catchup 信号（`SendProcSignal(..., PROCSIG_CATCHUP_INTERRUPT, ...)`）。### 何时才需要「清理」

清理不是每条消息都会做的，它有三个触发条件：写入时发现「再写这么多就装不下了」；写入时发现「缓冲里的条数已经超过了下一个阈值」；以及一个后端追平了消息、并且此前有人提醒过他（这时他会顺手调一次清理，主要想把这个提醒接力给下一个落后的人）。

清理时要同时拿两把锁：写锁挡住正在写的人，读锁的排他模式挡住正在读的人 —— 因为这条路径要**扫所有人的读游标**并改它们的状态，这在平时是被禁止的。

### 一个后端被重置后会发生什么

它的 `resetState` 被置上之后，别的后端在计算「最旧未读数」时就不再考虑它（跳过），于是空间能被回收、队列能继续往前走。等到这个后端自己来读的时候，它会发现 `resetState` 为真：把自己的读游标一把跳到最新位置、清掉标志、返回一个表示「需要重置」的特殊值。上层收到这个值就把本地缓存整份清掉重新加载。

### 那些只会发不会收的进程

恢复期的 startup 进程要发失效消息（让查询进程看到重放出来的表结构变更），可它自己没有本地缓存可清 —— 所以它被登记为「只发不收」。对这类进程，`SICleanupQueue` 根本不看它的读游标、也不会要求它追上；否则这个永远不会读的进程会把队列永远钉死。

## 边界与常见误解


- 以为每加一条消息就通知所有人：`hasMessages` 只是置个位，谁会去读由调用者的检查频率决定；而且 `nextMsgNum` 与 `maxMsgNum` 才是真正的依据。
- 以为读者拿的是普通的「只读共享锁」：`SInvalReadLock` 共享模式下读者会改自己的 `ProcState`；源码专门提醒「这不是常规意义下的共享读」。
- 以为 `minMsgNum` 精确等于最小的 `nextMsgNum`：它只是下界，只在清理时更新。
- 以为队列满了会阻塞写者：不会。它会清理队列，必要时把最落后的后端标成「需要重置」，然后继续写。
- 以为被重置的后端只是少读几条：它拿到 -1 之后要把自己**整份**缓存作废，代价很大。
- 以为 `sendOnly` 进程也要被等：不用。它没有本地 relcache，只发不收，清理时直接跳过。
- 以为 catchup 信号可以随便多发：源码刻意保证同一时刻最多一个在飞，由接收者在清理时「接力」给下一个落后的人。
- 以为环形缓冲满了就会丢消息：丢是不行的 —— 承诺是「所有活着的后端都看到」；满了就靠重置来重新建立一致。
- 以为消息号会一直涨：涨到 `MSGNUMWRAPAROUND` 就把所有计数一起减一个周期（它是 4096 的倍数，所以不用挪动缓冲里的内容）。
- 以为 `ReceiveSharedInvalidMessages` 可以重入而没问题：它明确处理了递归 —— 用静态缓冲与计数，递归调用要把外层「已取出的」消息先处理完。

## 关键取舍


固定容量环与每后端游标提供了低分配、低拷贝的广播传输；代价是慢消费者最终可能被 reset，而不能无限保留历史。若换成无界队列，慢后端会持续消耗内存；若每条消息单独投递给每个后端，写者成本会随参与者数量成倍增长。共享环把写入成本集中为一次，但需要复杂的最慢游标回收、追赶中断与整体重置恢复策略。

- **环形缓冲 + 每后端读游标**：一份数据服务所有读者，代价是必须等到所有人读完才能回收。
- **队列满则重置最落后者**：用「该后端丢缓存」换「写者不被阻塞」；不这样做就得给写者加背压，那会拖死所有人。
- **catchup 信号最多一个在飞**：避免一群后端同时被叫起来抢锁；代价是接力依赖被叫醒者的清理调用。
- **共享读锁却允许改自己的状态**：读者之间不需要互相排队，只需排除全表级别的清理；代价是这个锁的语义与常规读写锁不同。
- **先清 `hasMessages` 再读 `maxMsgNum`**：保证在「读 maxMsgNum」之后到达的消息不会漏；顺序反了就有竞态。
- **消息号按周期整体回绕**：不用每次做减法，但回绕时要把所有计数一起减（`MSGNUMWRAPAROUND` 是 4096 的倍数，缓冲内容无需移动）。
- **`sendOnly` 进程不参与负责**：恢复中的 startup 只发消息不收，要求它读回自己发的消息毫无意义。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/sinvaladt.c` | `SharedInvalBackendInit` | 登记后端并初始化消费游标 |
| `src/backend/storage/ipc/sinvaladt.c` | `SIInsertDataEntries` | 分批写入环形消息并发布新上界 |
| `src/backend/storage/ipc/sinvaladt.c` | `SIGetDataEntries` | 读取当前后端尚未消费的消息 |
| `src/backend/storage/ipc/sinvaladt.c` | `SICleanupQueue` | 回收空间、追赶或 reset 落后进程 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/sinval.c` | `SendSharedInvalidMessages` | 把一批消息写进共享队列 |
| `src/backend/storage/ipc/sinval.c` | `ReceiveSharedInvalidMessages` | 读出并逐条执行，含重置分支 |
| `src/backend/storage/ipc/sinval.c` | `ProcessCatchupInterrupt` | 在中断检查阶段追上失效消息 |
| `src/backend/storage/ipc/sinvaladt.c` | `SIInsertDataEntries` | 分批写入、按需清理、置 hasMessages |
| `src/backend/storage/ipc/sinvaladt.c` | `SIGetDataEntries` | 每个后端只走自己的读游标 |
| `src/backend/storage/ipc/sinvaladt.c` | `SICleanupQueue` | 推进 minMsgNum、置 reset、发 catchup 信号 |
| `src/backend/storage/ipc/sinvaladt.c` | `SharedInvalBackendInit` | 后端在名单里登记自己 |
| `src/include/storage/sinvaladt.h` | 队列管理接口 | `SISeg` / `ProcState` 所在的模块 |

## 参考



- [PostgreSQL 官方文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)
- [PostgreSQL 源码 API 文档：共享失效队列管理](https://doxygen.postgresql.org/sinvaladt_8c.html)

- [PostgreSQL 源码：sinval.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/sinval.c)
- [PostgreSQL 源码：sinvaladt.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/sinvaladt.c)
- [PostgreSQL 源码：sinval.h](https://github.com/postgres/postgres/blob/master/src/include/storage/sinval.h)
- [PostgreSQL 官方文档：系统目录缓存](https://www.postgresql.org/docs/current/runtime-config-resource.html)

- [PostgreSQL 源码：sinvaladt.c 的 SISeg 与 ProcState 定义](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/sinvaladt.c)
- [PostgreSQL 官方文档：运行时统计与监控](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系


主核用此原语传播需要后端响应的失效通知；传输队列负责哪些消息仍可读取以及何时要求 reset，上层消费者负责消息含义。AI 不应把“已经写入共享环”描述成“所有缓存已完成失效”，也不应把 reset 说成单条消息重放。

共享失效是一个典型的「多读者广播」问题：一份公告、每个读者一个游标、写者只关心最慢的那个。它的解法值得借鉴：用「最旧未读位置」推进回收，满了就牺牲最慢的读者，并用一个「接力式」的提醒避免所有人同时被叫醒。

