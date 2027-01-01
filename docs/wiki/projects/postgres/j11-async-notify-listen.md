---
project: postgres
feature: async-notify-listen
page_type: feature
schema_version: 2
refs:
  - path: src/backend/commands/async.c
    symbols: [Async_Notify, Async_Listen, ProcessIncomingNotify, PreCommit_Notify]
---

# LISTEN/NOTIFY

<figure class="wiki-viz" data-viz="postgres-j11-async-notify-listen" data-kind="flow-chart" data-title="LISTEN/NOTIFY"></figure>

## 一句话职责


LISTEN/NOTIFY 提供数据库内的异步消息：事务内发起的 `NOTIFY` 在提交时按提交顺序写入共享队列，监听该频道的后端在空闲点被唤醒并从队列中按序读取、转换为发给客户端的通知消息。

讲 LISTEN/NOTIFY 的实现：共享 SLRU 通知队列、全局频道→监听者表、事务本地的 pending 链、PreCommit_Notify 的串行化写入、AtCommit_Notify 的监听表变更与 SignalBackends 唤醒、ProcessIncomingNotify 的读取与投递。

## 先讲个场景

两个会话，一个在等「有新订单」这个事件，另一个在订单写入后喊一声。这就是 `LISTEN`/`NOTIFY`：会话 A 执行 `LISTEN orders`，此后只要任何会话提交了 `NOTIFY orders, 'payload'`，A 就会收到一条通知。它不需要 A 反复轮询，也不是点对点的（所有 `LISTEN` 了同一频道的会话都会收到），而且通知是异步的 —— 写入方提交后立刻返回，接收方在「下一个机会」才读到并转发给客户端。

机制上，PostgreSQL 用一个共享的 SLRU 通知队列保存这些通知，用一张全局的「频道 → 监听者」表记录谁在听，每个监听者各自记住自己读到了队列的哪个位置。写入方在提交前把通知写进队列，然后扫描监听者表，决定是给它发信号唤醒，还是干脆帮它把位置往前推（如果它正好落在这次写入的位置上，推进一下就等价于「已经读过了」——它本来就没在等通知，因为它的客户端在空闲）。接收方被信号唤醒后，从自己的位置读到当时的队头，把每条通知组一个 `NotificationResponse` 消息发给客户端。

这个设计里最值得体会的是那把「数据库 0 上的排他锁」：写入方在提交时对它加 `AccessExclusiveLock`，一直持到提交或回滚。源注释自己承认这个锁标签「很丑」，但理由是它让同一时刻全库只有一个事务在写通知队列 —— 于是队列里只有「已提交、按提交顺序」的条目，读者不必去判断某条通知来自一个还没提交的事务。代价是写入通知的提交被串行化了。

## 数据结构长什么样


### 队列的页与 `QUEUE_HEAD`

`async.c` 把通知队列组织成 SLRU 的页（每页 `QUEUE_PAGE_SIZE` / `ALIGNAL` 对齐的字节块），页里存放变长的条目。`QUEUE_HEAD` 是一个「队列位置」（由页号、页内偏移、偏移量等组成的 `QueuePosition`），指向「下一个要写入/要读的位置」。每个监听者在共享内存里有自己的位置 `QUEUE_BACKEND_POS(i)`，以及几个标志位：`QUEUE_BACKEND_WAKEUP_PENDING`（这次写入已经打算唤醒它）、`QUEUE_BACKEND_IS_ADVANCING`（它正在读队列，别人不要直接改它的位置）。`NotifyQueueLock` 是保护队列与这些位置的 LWLock。页号的跨度与截断相关（`QUEUE_CLEANUP_DELAY`），页何时能被重新利用属于 SLRU 的存储细节。

### `globalChannelTable`：频道 → 监听者

`globalChannelTable` 是一个放在共享内存里的 `dshash`（动态共享哈希表）。每个频道对应一组 `ListenerEntry`，每一项记录一个监听者的 PID（或 procno）与「它希望被唤醒的队列位置」。`initGlobalChannelTable()` 在第一次使用时（`PreCommit_Notify` 预检）建立，此后 `BecomeRegisteredListener`/`PrepareTableEntriesForListen` 等负责把监听注册进去、`asyncQueueUnregister` 在本地频道表变空时把它注销。由于 `LISTEN`/`UNLISTEN` 是每个会话本地也维护一份「我监听了哪些频道」，加入或退出这个全局表发生在提交时。

### 事务本地的 `NotificationList` 与 `ActionList`

`pendingNotifies` 是一个链表，节点是 `NotificationList`：每个节点有 `nestingLevel`（属于哪个子事务层）、一个 `Notification` 数组（变长：头部 `channel_len`/`payload_len`，数据区依次是频道和 payload 字符串）、条目数与 `hashtab`/`uniqueChannelHash`（事件数达到 `MIN_HASHABLE_NOTIFIES`=16 后建立，用于去重与找本次的唯一频道）。`pendingActions` 是另一个链表，节点 `ActionList` 里是 `ListenAction`（LISTEN/UNLISTEN/UNLISTEN * 及频道名）。它们都分配在事务上下文中，提交或回滚后随事务一起释放。

### `QueuePosition`：队列位置怎么表示

队列位置 `QueuePosition` 是一个由 `(页号、页内偏移、…)` 组成的小结构（在 `async.c` 里通过 `QUEUE_POS_PAGE`、`QUEUE_POS_OFFSET` 等相关宏/字段访问）。`QUEUE_HEAD` 是一个全局的队列位置，指向「下一个要写入的位置」；每个监听者的位置存于共享数组（按 backend 的 `PROC` 编号索引），配合 `QUEUE_BACKEND_WAKEUP_PENDING`、`QUEUE_BACKEND_IS_ADVANCING` 两个标志位。比较两个位置（`QUEUE_POS_EQUAL`）用来判断某监听者是否已经追平队头 —— 这正是 `SignalBackends` 里「跳过已追平者」与「位置落在本次写入区间内则直接推进」的依据。位置只能单调向前推进：读者读完后把自己的位置写成读到的队头，写者只能把它推到本次写入之后的队头。

### 监听者在本地的频道表

每个监听中的后端在**本地内存**里还有一张频道表（`HASH` 表，元素是频道名），由 `Async_Listen`/`Async_Unlisten` 的提交结果维护。`ProcessIncomingNotify` 一上来先看「本地频道表是否为空」，为空就直接返回 —— 这意味着「不监听任何频道」的后端即使收到遗留信号也几乎不做事。全局的 `globalChannelTable`（共享）与本地这张表的关系是「全局 = 各后端的本地表的并集」，提交时把本地的增删同步到全局；后端退出或执行 `UNLISTEN *` 时从全局注销。

### 队列条目 `Notification` 的布局

一条通知在队列里的字节布局是：一个固定头（含 `channel_len`、`payload_len`，以及（新版本）一个短的消息 ID），后面紧跟 `channel_len` 字节的频道名与 `payload_len` 字节的 payload，都不带结尾 NUL。源码把 payload 长度上限定为 `BLCKSZ - NAMEDATALEN - 128`，保证一条通知连同头一定放得进一个页，从而一次页读就能取出整条。这个「一条通知不超过一页」的不变量简化了跨页读取的处理。

## 机制是什么


它的核心是一个**共享的 SLRU 通知队列**加一张**全局频道→监听者表**。写者（调用 `NOTIFY` 的事务）在提交前把通知写进队列；读者（执行过 `LISTEN` 的后端）各自维护一个队列读取位置，被写者用信号唤醒后从自己的位置读到当时的队头。因为写入只发生在提交路径且写者被一把跨事务的重型锁串行化，队列内容天然是“已提交、按提交序”的，读者可以据此把未提交事务写入的条目视为“尚未可见”。

事务内 `NOTIFY` 与 `LISTEN` 都不立即生效：`Async_Notify` 只是把事件挂在事务本地的 `pendingNotifies` 链上（并按频道+payload 去重），`Async_Listen`/`Async_Unlisten`/`Async_UnlistenAll` 只是把动作记进 `pendingActions` 链。真正的状态推进分成两个阶段：`PreCommit_Notify` 在提交前做预检与写入（可失败回滚），`AtCommit_Notify` 在写 CLOG 之后才应用本地监听表变更、注册/注销监听者并给目标后端发信号。

本页只讲队列写入、监听表维护、唤醒与读取投递这条链路；队列条目如何在 SLRU 页上组织、页何时被截断（`QUEUE_CLEANUP_DELAY` 等）属于 async 队列存储细节，`NOTIFY` 的 SQL 语义与客户端收到 `NotificationResponse` 后的处理也不在此展开。

LISTEN/NOTIFY 的设计可以概括成「**一个只有已提交条目的共享队列 + 每个监听者自己的读取位置 + 一次写后扫描决定唤醒谁**」。写入方在 `PreCommit_Notify` 里先用「数据库 0」上的 `AccessExclusiveLock` 把自己和别的写者串行化，再把通知逐页写进 SLRU 队列（`NotifyQueueLock` 保护每一页的写入）；提交之后 `AtCommit_Notify` 才把 `LISTEN` 的效果落地到全局频道表，并调用 `SignalBackends` 扫描监听者：要么把位置直接推进（若它恰好停在这次写入的起点），要么给它发信号。接收方被信号唤醒来读队列，逐条通过 `NotificationResponse` 发给客户端。读取过程不持队列锁（因为队列只会向队头之外延伸，而自己的位置不动，别人不会截断它正在读的页），只在开始与结束时短暂持共享锁读写位置与标志。

## 怎么实现的


1. `Async_Notify(channel, payload)` 先拒绝 `IsParallelWorker()`；校验频道非空且长度小于 `NAMEDATALEN`、payload 长度小于 `NOTIFY_PAYLOAD_MAX_LENGTH`（源码定义为 `BLCKSZ - NAMEDATALEN - 128`）。然后把事件构造成变长的 `Notification`（头部记录 `channel_len`/`payload_len`，数据区依次放频道和 payload）分配在 `CurTransactionContext` 中——它要活到事务结束。
2. 去重与分层：若当前没有 `pendingNotifies` 或本次事务嵌套层更深，则新建一个 `NotificationList`（在 `TopTransactionContext` 中分配，`nestingLevel` 记当前层）压栈；否则先在已有表里查重——事件数达到 `MIN_HASHABLE_NOTIFIES`（16）后会用 `hash_create` 建 `hashtab` 与 `uniqueChannelHash` 加速，未达阈值则线性扫描。重复事件直接 `pfree` 丢弃。
3. `Async_Listen(channel)` 只调 `queue_listen(LISTEN_LISTEN, channel)`：把 `ListenAction` 记进 `pendingActions`，并按嵌套层压 `ActionList`。源码明确**不在这一步合并重复动作**，因为要保留顺序语义（例如 `UNLISTEN *` 与后续 `LISTEN` 的交互），最终意图在 `PreCommit_Notify` 才计算。`Async_Unlisten` 还会先判断“根本不可能在监听则不必排队”。
4. `PreCommit_Notify` 是提交前的可失败阶段：若无 pending 动作和通知则直接返回；先 `initGlobalChannelTable()` 预检全局表可用，再对 `pendingActions` 逐个调用 `BecomeRegisteredListener()` / `PrepareTableEntriesForListen` / `PrepareTableEntriesForUnlisten` / `PrepareTableEntriesForUnlistenAll` 来暂存变更（此时不动全局状态）。
5. 随后处理 `pendingNotifies`：先算出本次要通知的**唯一频道名**（有 `uniqueChannelHash` 就走 hash 扫描，否则退回 O(N²) 列表比较），并预分配 `signalPids`/`signalProcnos`（`MaxBackends` 大小，放在 `TopMemoryContext`）。再 `GetCurrentTransactionId()` 提前拿 XID，避免之后持锁时才取。
6. 关键串行化：`LockSharedObject(DatabaseRelationId, InvalidOid, 0, AccessExclusiveLock)` —— 对“数据库 0”加一把 `AccessExclusiveLock`，一直持到提交或回滚后由锁管理器释放。源码说明两个目的：①保证队列条目按提交顺序出现，不会出现“未提交条目堵在已提交条目前面”；②让 `SignalBackends` 的直接推进优化成立，因为写者之间被完全串行化。注释也承认“锁在 database 0 上很丑”，但值得，并给出替代方案：若将来为扩展性去掉这把锁，就必须在全部插入期间持 `NotifyQueueLock` 排他而非逐页释放。
7. 写队列时逐条推进，`SET_QUEUE_POS(queueHeadBeforeWrite, 0, 0)` 先给安全初值；循环里每轮 `LWLockAcquire(NotifyQueueLock, LW_EXCLUSIVE)`、首次迭代记录 `queueHeadBeforeWrite = QUEUE_HEAD`、`asyncQueueFillWarning()`、`asyncQueueIsFull()` 为真则 `ERROR`（“too many notifications in the NOTIFY queue”）、`asyncQueueAddEntries` 写一批、记录 `queueHeadAfterWrite`、再释放锁。逐页加锁的原因写在注释里：让读者能在写者推进过程中插入。此处仍处于“尚未提交到 CLOG”的阶段，因此报错还能回滚。
8. `AtCommit_Notify` 在 CLOG 提交之后运行：`ApplyPendingListenActions(true)` 落地监听表变更；若原本是注册监听者且本地表已空则 `asyncQueueUnregister()` 退出监听者数组；若有 pending 通知则 `SignalBackends()`。
9. `SignalBackends` 在 `NotifyQueueLock` 排他锁下只做“算目标列表”，不发信号：先按本次唯一频道查 `globalChannelTable`（`dshash_find`），遍历 `ListenerEntry`，跳过 `QUEUE_BACKEND_WAKEUP_PENDING` 已置位者、跳过 `QUEUE_POS_EQUAL(pos, QUEUE_HEAD)` 已追平者，其余置 wakeup 标志并记入数组。注意注释指出：即使监听者在 `PreCommit` 后失败、`removeOnAbort` 未生效，也照样会被选入信号列表——它收到信号什么也不会做，但若不这样做，新监听者可能因直接推进逻辑而漏消息。
10. 同一次扫描还做“直接推进”优化：对未被标记、且不在推进中的监听者，若其位置不早于 `queueHeadBeforeWrite` 且早于 `queueHeadAfterWrite`，直接把 `QUEUE_BACKEND_POS(i)` 改到 `queueHeadAfterWrite`，省掉一次唤醒；否则若它落后到 `QUEUE_CLEANUP_DELAY` 个页以上就唤醒让它追赶。释放锁之后才真正 `kill` 目标 PID。
11. `ProcessIncomingNotify(bool flush)` 是读者侧：**无论是否在监听都必须先清 `notifyInterruptPending`**；本地频道表为空则直接返回。随后 `set_ps_display("notify interrupt")`，并且必须在事务中调用 `asyncQueueReadAllNotifications()`（注释说明否则出错会有麻烦），完成后 `CommitTransactionCommand()`，`flush` 为真时 `pq_flush()` 保证客户端尽快收到，再恢复 `set_ps_display("idle")`。
12. `asyncQueueReadAllNotifications` 先在 `NotifyQueueLock` 共享锁下取自己的 `QUEUE_BACKEND_POS` 与当前 `QUEUE_HEAD`，并清 wakeup 标志；若已追平就直接返回。否则置 `QUEUE_BACKEND_IS_ADVANCING = true` 后放锁，用 `RegisterSnapshot(GetSecondarySnapshot())` 取快照用于判定“写入事务是否仍in progress”（源码用一段双后端时序图说明为何必须这样取，并提示应用必须在 `LISTEN` 提交后才检查数据库状态）。
13. 读取循环临时把 `ExitOnAnyError` 打开，使发送失败（例如编码转换失败）升级为 FATAL 并断连接——源注释给出理由：过去只是跳过坏消息继续，会让客户端在收到 ERROR 却漏掉通知的状态下无法判断是否丢消息，断连是明确信号。`asyncQueueProcessPageEntries` 反复处理直到到达进入时的 stop 位置、页尾或未提交条目；处理期间不持 `NotifyQueueLock`（因为队列只会往 head 之外延伸，且自己的位置不动，没人会截断其页），最后再在共享锁下写回位置并清 advancing 标志。
14. 单条投递由 `NotifyMyFrontEnd(channel, payload, srcPid)` 完成：远端输出时组 `PqMsg_NotificationResponse`（PID、频道、payload）并 `pq_endmessage`，**不在这一层 flush**，把合并发包的机会留给上层；非远端输出（如独立后端）则退化为 `elog(INFO, ...)`。

实现上的几个要点：**去重**。同一个事务里对同一频道、同一 payload 多次 `NOTIFY` 只应产生一条通知，`Async_Notify` 在 `pendingNotifies` 里查重（条目数达到 16 后用哈希表加速），重复的直接 `pfree` 丢弃 —— 但注意源码强调去重是「同一事务内」的，跨事务不去重。**保序**。用那把跨事务的排他锁换掉「在队列里记录并排序未提交条目」的复杂度：锁一直持到提交或回滚，于是队列里写入顺序 == 提交顺序。**唤醒的两种方式**。`SignalBackends` 对位置落在本次写入区间内的监听者直接推进其位置（省一次唤醒），对更早位置者置 `QUEUE_BACKEND_WAKEUP_PENDING` 并记 PID 在锁外 `kill`；对落后超过 `QUEUE_CLEANUP_DELAY` 个页的也强制唤醒以便追赶。**对「注册失败/注销未生效」的容错**：源码说明即使某个监听者在 `PreCommit` 之后失败、`removeOnAbort` 没生效而仍留在表里，也照样把它选进信号列表 —— 它收到信号什么也不做，但若不这样，新注册的监听者可能因直接推进逻辑而漏消息。**错误处理**：读队列时临时设置 `ExitOnAnyError`，使发送失败（如编码转换失败）升级为 `FATAL` 并断连接，而不是跳过坏消息继续 —— 避免客户端在「收到 ERROR 却漏掉通知」的状态下无法判断是否丢消息。

## 一次操作里数据怎么变


把一次 `NOTIFY` 的写入拆成具体的共享状态变化。执行 `NOTIFY orders, '42'` 时，`Async_Notify` 先构造一个 `Notification`（频道 `orders`、payload `42`），挂在 `pendingNotifies` 上 —— 此时队列里什么都没有，别的会话什么也看不到。接着事务继续执行其它语句。

到了提交，`PreCommit_Notify` 先处理 `pendingActions`（如果有 `LISTEN`），再处理 `pendingNotifies`：它算出「本次通知涉及的唯一频道名」（就是 `orders`），预先分配好要用的 `signalPids`/`signalProcnos` 数组，然后获取 `DatabaseRelationId` 上 `InvalidOid`（数据库 0）的 `AccessExclusiveLock`。随后逐页加 `NotifyQueueLock`：第一次循环时记下 `queueHeadBeforeWrite`（写之前队列写到哪了），检查队列是否已满（满了就 `ERROR`，此时仍在提交前，可以回滚），把这一批条目写进当前页，记下 `queueHeadAfterWrite`，释放锁。重复直到所有通知写完。

这时还没提交 —— 但写者这里依然持有那把排他锁，所以没有别的写者能往队列里插。接着事务提交写 CLOG。提交成功后 `AtCommit_Notify` 运行：先 `ApplyPendingListenActions(true)` 让可能的 `LISTEN` 生效（把本后端加入 `globalChannelTable`，位置记为当前队头）；再调 `SignalBackends()`。`SignalBackends` 在 `NotifyQueueLock` 排他锁下扫描 `globalChannelTable` 里 `orders` 的监听者：如果某个监听者的位置恰好在这个区间 `[queueHeadBeforeWrite, queueHeadAfterWrite]` 内（说明它之前已经读到了写之前的位置），代码直接把它的位置改成 `queueHeadAfterWrite`，不置唤醒标志 —— 因为它的下一个 `Read` 反正也会读到这些通知。其它监听者置上 `QUEUE_BACKEND_WAKEUP_PENDING` 并记进 `signalPids`。锁释放后才逐个 `kill(pid, SIGUSR1)`。

接收端 A 在收到信号时把 `notifyInterruptPending` 置真；它正在处理某条消息的间隙里遇到 `CHECK_FOR_INTERRUPTS()`，就调用 `ProcessIncomingNotify()`：开一个事务，`asyncQueueReadAllNotifications` 在共享锁下取自己的位置与 `QUEUE_HEAD`，发现自己落后了，就置 `advancing`、放锁，逐页读出条目；每条条目对应一次 `NotifyMyFrontEnd`，往客户端连接里追加一个 `NotificationResponse`（PID、频道 `orders`、payload `42`）；读完在共享锁下把位置写回 `QUEUE_HEAD`；最后 `CommitTransactionCommand()` 并 `pq_flush()`。客户端于是收到通知。

### 事务内的子事务层：回滚时数据怎么消失

设想事务先 `LISTEN a`，再开一个保存点，在保存点里 `NOTIFY a, 'x'`，然后回滚到保存点。`pendingNotifies` 是分层的：回滚到保存点会把这一层的 `NotificationList` 从链上摘掉并释放，所以那条通知不会被写进队列；而外层的 `LISTEN a` 动作仍在 `pendingActions` 里，提交时照常生效。反过来，若在保存点里 `UNLISTEN a` 并回滚，则 `UNLISTEN` 动作被丢弃，外层仍然监听着。这就是为什么 `ActionList`/`NotificationList` 都带 `nestingLevel` 并按层压栈：回滚一个子事务（`AtSubAbort_Notify` 之类）就是「把这个层的链表节点丢弃」。

### 后台进程扫到信号时怎么处理

接收方并不是一有信号就立刻读队列。信号处理函数 `NotifyInterruptHandler`（SIGUSR1 的一种）只做最小的事：置 `notifyInterruptPending = true` 并设 `interruptPending`。真正的读取在 `ProcessIncomingNotify()`，它是在 `ProcessInterrupts()`（`CHECK_FOR_INTERRUPTS` 路径）里被调用的 —— 所以一个长时间运行、迟迟不检查中断的查询会延迟送达通知。这也是为什么 `asyncQueueReadAllNotifications` 必须在事务内运行：它要开临时事务、用快照判断条目对应的事务是否已提交（未提交的条目视为尚未可见，遇到就停），读完后提交这个临时事务。

### 队列满时的数据状态

当 `asyncQueueIsFull()` 为真（写入将超过 SLRU 可用页数），`PreCommit_Notify` 在 `NotifyQueueLock` 下直接 `ERROR`（「too many notifications in the NOTIFY queue」）。此时事务还没提交，所以报错会让整个事务回滚 —— `pendingNotifies` 里的通知当然也就没写进队列。已经写入的一部分条目怎么办？它们位于队列的尾部；此时还没提交、并且仍持有那把「数据库 0」的排他锁，所以这个事务的回滚不会让任何读者看到它们为「已提交」。源码中为了避免浪费，会在报错前按 `QUEUE_HEAD` 的旧值回退已写入的页位置（或者等到检查时自然被覆盖）—— 总之队列状态保持一致。

## 边界与常见误解

- **误解：`NOTIFY` 是同步送达的。** 它是异步的：写入方提交后通知进了队列，接收方要在下一个机会（消息处理间隙，或回到空闲时）才读队列并把 `NotificationResponse` 放进连接缓冲区。
- **误解：事务里 `LISTEN` 立刻生效。** 不。`Async_Listen` 只记入 `pendingActions`；真正注册监听者发生在提交后的 `AtCommit_Notify`。回滚就丢弃；子事务回滚只丢弃该子事务层的动作。
- **误解：`NOTIFY` 在事务执行到那一行时就进了队列。** 不。写入发生在 `PreCommit_Notify`（提交前），所以此时队列满等问题还能让事务回滚；而且写之前要先拿到那把「数据库 0」的排他锁。
- **误解：未提交事务的 `NOTIFY` 会被别的会话看到。** 不会：写入只发生在提交路径，且写者被那把锁完全串行化 —— 队列里只有已提交、按提交顺序的通知。这正是读者能「从自己位置读到队头」而不必逐条查提交状态的前提。
- **误解：通知保证送达。** 它尽力而为：`LISTEN` 不回溯（注册前发生的通知收不到）；队列满时写入方报错；发通知时若编码转换失败，会临时打开 `ExitOnAnyError` 把它升级为 `FATAL` 并断开连接（让客户端明确知道可能漏了消息，而不是静默跳过）。
- **边界**：本页讲队列写入、监听表维护、信号唤醒与投递到前端。SLRU 页的物理组织、页何时被截断/复用（`QUEUE_CLEANUP_DELAY` 等）属于 async 队列存储细节；`NOTIFY` 的 SQL 语义与客户端收到 `NotificationResponse` 后的处理也不在本页展开。

## 关键取舍

- 源码事实：`PreCommit_Notify` 用 `LockSharedObject(DatabaseRelationId, InvalidOid, 0, AccessExclusiveLock)` 在“数据库 0”上加排他锁，一直持到提交/回滚后由锁管理器释放；源码注释明确说这是为了“队列条目按提交顺序出现”，并承认锁标签的选择“很丑”。架构推论：用一把跨事务的重型锁换取全局写者串行化，从而不需要在队列里记录、排序或清理未提交条目；代价是同一时刻全库只有一个事务能提交带通知的改动，热点库上 NOTIFY 写入被串行化，且该锁的获取顺序会参与死锁检测。
- 源码事实：写队列时逐页 `LWLockAcquire(NotifyQueueLock, LW_EXCLUSIVE)` 并随即释放，而不是整批持锁；`SignalBackends` 又依赖 `queueHeadBeforeWrite`/`queueHeadAfterWrite` 做“直接推进”。架构推论：逐页持锁让读者能在写者推进期间读取，减小持锁窗口；而直接推进需要“写者之间没有别人插入”这一保证，故必须由上面那把重型锁兜住。若去掉重型锁，注释给出的替代是全程持 `NotifyQueueLock` 排他，换来更长的锁持有时间。
- 源码事实：`Async_Notify` 在事务内做频道+payload 完全匹配的去重（表项达到 `MIN_HASHABLE_NOTIFIES`=16 才建哈希），`Async_Listen` 却刻意**不去重**而保留动作顺序。架构推论：通知是“最终要投递的事件集合”，同一事务内重复的同一事件对语义无影响；而监听动作有顺序依赖（`UNLISTEN *` 之后的 `LISTEN` 必须生效），必须保留序列到 `PreCommit` 才归纳。代价是监听列表可能比实际变更长很多。
- 源码事实：`ProcessIncomingNotify` 在 `asyncQueueReadAllNotifications` 前临时把 `ExitOnAnyError = true`，发送失败即 FATAL 断连；且清理 `notifyInterruptPending` 发生在“是否在监听”判断之前。架构推论：宁可断连也不让客户端处于“收到过 ERROR 但不知道自己漏了通知”的不确定状态，同时确保中断标志不会被“我没在监听”这条提前返回路径漏清；代价是一次可恢复的编码错误会直接终结会话。
- 源码事实：`Async_Notify`/`Async_Listen` 都只写本事务上下文里的链表，`PreCommit_Notify`/`AtCommit_Notify` 才分两阶段落地，且 `PreCommit` 阶段仍可 `ERROR` 回滚（队列满即报 “too many notifications in the NOTIFY queue”）。架构推论：把“能失败的准备工作”放在提交前、把“不可失败的状态变更与唤醒”放在 CLOG 之后，使队列满这类问题还能干净回滚；代价是逻辑被拆成两个函数，两次都要处理 `pendingActions`/`pendingNotifies` 为空时的快速返回。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/commands/async.c` | `Async_Notify` | 事务内收集 NOTIFY：校验频道/payload 长度上限，构造 `Notification` 并在 `pendingNotifies` 链上做去重与分层压栈。 |
| `src/backend/commands/async.c` | `Async_Listen` | 只把 `LISTEN_LISTEN` 动作排入 `pendingActions`，不做去重，保留顺序到 `PreCommit_Notify` 才计算最终监听意图。 |
| `src/backend/commands/async.c` | `PreCommit_Notify` | 提交前可失败阶段：预检全局表、暂存监听变更、算唯一频道、加跨事务重型锁、在 `NotifyQueueLock` 下逐页把通知写入共享 SLRU 队列。 |
| `src/backend/commands/async.c` | `ProcessIncomingNotify` | 读者侧被唤醒后的处理：清中断标志、在事务中读队列并投递到客户端、按需 flush，再恢复空闲显示状态。 |

- `src/backend/commands/async.c`：`Async_Notify`、`Async_Listen`、`Async_Unlisten`、`Async_UnlistenAll`、`PreCommit_Notify`、`AtCommit_Notify`、`SignalBackends`、`ProcessIncomingNotify`、`asyncQueueReadAllNotifications`、`NotifyMyFrontEnd`、`initGlobalChannelTable`、`BecomeRegisteredListener`。
- `src/include/commands/async.h`：对外接口与 `Notification`/`ListenAction` 相关声明。
- `src/backend/storage/ipc/` 与 SLRU 相关代码：`QUEUE_HEAD`、页与队列位置的读写原语（`SetQueuePosition` 等）。

## 与主核 / AI 的关系


主核没有 PostgreSQL 这种基于共享 SLRU 队列与频道→监听者全局表的进程间异步消息机制，也没有 `LISTEN`/`NOTIFY` 的提交序保证模型。可借鉴的是把“事务内收集 → 提交前可失败写入 → 提交后唤醒”分成三段以保持可回滚性；不要把它与普通发布订阅或进程内事件总线等同。

LISTEN/NOTIFY 是「异步事件」在数据库里的一个经典实现。对自研内核的启发在于：把「写入队列」放在提交路径（可以在提交前失败并回滚），把「对别人可见的状态变更」放在提交之后；用一个共享队列加每个读者的位置实现一对多广播；以及「唤醒」与「直接推进位置」两条路径并用 —— 后者是常见的省一次上下文切换的技巧，但需要小心不要漏掉刚注册的读者。对 AI / 应用侧来说，它也是「数据库作为消息总线」的一个轻量选择（不需要外部消息队列，但保证弱、不适合关键任务）。

## 参考

- [PostgreSQL 文档：NOTIFY](https://www.postgresql.org/docs/current/sql-notify.html) —— 说明 NOTIFY 的频道名、payload 限制与提交后投递语义。
- [PostgreSQL 文档：LISTEN](https://www.postgresql.org/docs/current/sql-listen.html) —— 说明 LISTEN 的会话作用域与与 NOTIFY 的配对关系。
- [PostgreSQL 官方源码：async 通知实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/async.c) —— 支撑队列写入、跨事务锁与读者推进的实现事实。
