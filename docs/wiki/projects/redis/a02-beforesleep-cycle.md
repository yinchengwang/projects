---
project: redis
feature: beforesleep-cycle
page_type: feature
schema_version: 2
refs:
  - path: src/server.c
    symbols: [beforeSleep, afterSleep]
---

# 每轮事件循环前后的固定动作

<figure class="wiki-viz" data-viz="redis-a02-beforesleep-cycle" data-kind="flow-chart" data-title="# 每轮事件循环前后的固定动作"></figure>

## 一句话职责


`beforeSleep` 与 `afterSleep` 是事件循环每轮等待前后的两个固定钩子，把「睡前必须做完的收尾」与「刚睡醒的记账」固化在每个循环周期里执行。

Redis 服务端注册在事件循环上的两个每轮钩子：beforeSleep 在 aeProcessEvents 计算阻塞超时之前执行「不做完就不能睡」的动作（处理待读数据、唤醒阻塞客户端、快速过期、AOF 落盘、写回复、IO 线程交接、统计并释放模块 GIL），afterSleep 在轮询返回后、文件事件回调之前取回 GIL、记录本轮起点并刷新缓存时间。

## 先讲个场景

客户端发来的命令可能产生回复、阻塞的客户端可能被解锁、键可能已经过期、AOF 缓冲里还有没落盘的数据、IO 线程刚处理完一批客户端等着交回主线程——这些事不必等定时任务，在主线程还没有睡下的那一刻顺手做完最合适。于是 Redis 在事件循环库 ae 上留了两个槽位：一轮 `aeProcessEvents` 在阻塞等待**之前**调 `beforeSleep`，在多路复用**返回之后**调 `afterSleep`；服务端初始化时把这两个槽位注册成 `server.c` 里的同名函数。

`beforeSleep` 的内容是一长串有先后约束的动作：先处理待读数据（TLS、压缩），再唤醒被阻塞的客户端，快速跑一遍过期扫描，把 AOF 缓冲写盘，把带待发回复的客户端写出去，把客户端交接给 IO 线程再把它们处理完的收回来，顺手裁剪复制积压与驱逐超内存的客户端，记录统计，最后才释放模块的全局解释锁。`afterSleep` 短得多，但同样有边界：它必须在最前面取回 GIL，记录本轮的起点时间与命令计数快照，然后更新缓存时间。两个函数里的「WARNING: 不许在这里加东西」的注释，标出的是主线程与模块线程之间的数据访问边界。

## 数据结构长什么样


### 钩子槽位与调用参数

在 `aeEventLoop` 里，`beforesleep` 与 `aftersleep` 两个成员是两个函数指针槽位，签名是 `void (*)(struct aeEventLoop *)`；注册用 `aeSetBeforeSleepProc`、`aeSetAfterSleepProc`（`src/ae.c`）。`aeProcessEvents` 的 `flags` 里对应 `AE_CALL_BEFORE_SLEEP` 与 `AE_CALL_AFTER_SLEEP` 两位，只有在带上时才会调用。服务端在 `initServer` 阶段设置 `aeSetBeforeSleepProc(server.el, beforeSleep)` 与 `aeSetAfterSleepProc(server.el, afterSleep)`。

### 主线程与 IO 线程/模块共享的原子标志

- `server.running`：IO 线程数大于一时使用。主线程带 `atomicSetWithSync(server.running, 0)` 声明自己即将睡眠，醒来在 `afterSleep` 里以 `atomicSetWithSync(server.running, 1)` 置回。
- `ProcessingEventsWhileBlocked`：一个全局整数，`processEventsWhileBlocked()`（`networking.c`）在 RDB/AOF 载入或阻塞脚本期间进入时置位，使 `beforeSleep`/`afterSleep` 走「重入」子集。
- `server.events_processed_while_blocked`：重入时累计处理了多少事件。
- `server.el_start`、`el_cmd_cnt_start`、`el_cmd_cnt_max`、`el_cron_duration`、`stat_numcommands`：每轮事件循环的起点时间、起始命令数与统计量，用于延迟与吞吐统计。
- `server.dont_sleep` 不在那里——它是 `beforeSleep` 的局部变量，最终经 `aeSetDontWait(server.el, dont_sleep)` 写进事件循环的 `flags`。
- `server.aof_state`（`AOF_ON` / `AOF_WAIT_REWRITE`）、`server.fsynced_reploff`、`server.get_ack_from_slaves`、`server.io_threads_num`、`server.cluster_enabled`：决定 `beforeSleep` 走哪些分支。

### 钩子与事件循环标志的接口

两个钩子都是只接收一个事件循环指针、无返回值的回调。注册它们的两个设置函数也只是把指针存进事件循环的两个成员，并返回旧值以便需要时恢复。真正决定是否调用的是每一轮传到事件处理函数里的标志位：调用方在其中置上「睡前调用」与「醒后调用」两位，处理函数就在相应的位置检查这两位并调用相应的钩子。也就是说，钩子存在与否与是否启用是两件事：装了钩子但调用方没传对应的位，它这一轮不会被调；装了并按主循环的标准方式传这两个位，它每轮都会在被睡之前、醒来之后各被调一次。

### 每轮钩子在服务端碰到的几类集合

在睡前的钩子里，服务端会反复访问几类待办集合：等待被写的客户端列表（有输出缓冲区但还没发完的）、刚由 IO 线程处理完等待主线程接手的客户端、应被异步关闭释放的客户端、被阻塞等待某个键或命令而需要在数据变化后被唤醒的客户端、还有等待 AOF 落盘的写缓冲。钩子按固定的顺序逐类处理，并在此过程中决定这一轮到底可不可以真的阻塞等待：只要发现有的连接上还有已经读进缓冲却未处理的数据、或者刚收回的客户端里还有活，它就把一个「不要睡」的本地标志置起来，最后通过设置事件循环的「不等待」标志把这个决定传给事件循环。醒来之后的钩子只处理与线程所有权有关的记账，不再碰这些待办队列。

## 机制是什么


ae 层只提供两个回调槽位（`aeSetBeforeSleepProc` / `aeSetAfterSleepProc`），由 `aeProcessEvents` 在阻塞等待之前、之后各调一次；带 `AE_CALL_BEFORE_SLEEP` / `AE_CALL_AFTER_SLEEP` 标记才会触发。Redis 服务端在初始化时把这两个槽位注册成 `src/server.c` 里的 `beforeSleep` 与 `afterSleep`。

`beforeSleep` 负责的是「不做完就不能睡」的固定动作：把待发回复写出去、唤醒阻塞客户端、刷新持久化缓冲、把手上的客户端交接给 I/O 线程。`afterSleep` 负责的是「刚睡醒」的记账：取回模块 GIL、记录本轮起点时间、刷新缓存时间。本页不涉及定时任务本身（那是 `serverCron` 的事），也不涉及回复的协议编码细节。

### 为什么把「睡前/醒后」做成钩子

事件循环库 ae 只负责等待与分派，不应该知道 Redis 的数据：它不能调用客户端的写队列、AOF 缓冲或集群逻辑。把这部分固定动作放到两个可注册的钩子里，ae 就保持了业务无关、可被其它组件（IO 线程各自的事件循环也是如此）复用；而业务侧拥有了一个确定会在「每一轮等待之前」与「每一轮醒来之后」被调用的执行点。Redis 利用这个执行点做那些「不必等定时任务、现在顺手做最合适」的工作：把输出写出去可以让等待更可能被可写事件立即唤醒；把 AOF 落盘放在睡前保证 `appendfsync=always` 时回复不会先于数据持久化到达客户端。

## 怎么实现的


**触发点。** `beforeSleep` 在 `aeProcessEvents` 计算阻塞超时**之前**被调用，`afterSleep` 在多路复用调用返回后、文件事件回调**之前**被调用。源码注释写明这个函数「目前」只被两处调用：`aeMain`（服务端主循环）与 `processEventsWhileBlocked`（`src/networking.c`，RDB/AOF 载入与阻塞脚本期间处理客户端）。

**`beforeSleep` 的重入分支。** 函数开头判断 `ProcessingEventsWhileBlocked`：若为真，只执行一个低风险子集——`connTypeProcessPendingData`、`clientCompressionProcessPendingData`、AOF 打开时的 `flushAppendOnlyFile(0)`、`handleClientsWithPendingWrites`、`freeClientsInAsyncFreeQueue`、`processClientsOfAllIOThreads`、`sendPendingClientsToIOThreads`——然后立刻返回。注释解释：重入时不能做全部动作（例如不希望在载入期间做键过期），但至少要做上面这些。

**`beforeSleep` 的完整路径。** 源码注释给出的顺序约束比动作本身更重要：

1. `updatePeakMemory` 更新内存峰值。
2. `connTypeProcessPendingData` 与 `clientCompressionProcessPendingData`——注释写明「必须在 `flushAppendOnlyFile` 之前」处理连接层（典型是 TLS）与压缩层的待处理数据。
3. 计算 `dont_sleep`：连接层或压缩层还有待读数据时置位。
4. 集群模式下 `clusterBeforeSleep` 与 `clusterCommonBeforeSleep`——注释说明它可能改变集群状态（正常与失败之间切换），所以要在服务被解除阻塞的客户端之前做。
5. `blockedBeforeSleep`——注释写明必须在 `flushAppendOnlyFile` 之前，因为被解除阻塞的客户端可能写数据（`appendfsync=always` 时尤其重要）。它内部处理阻塞客户端超时、被 `WAIT`/`WAITAOF` 阻塞的客户端、按键阻塞的客户端与模块解除阻塞的客户端。
6. 快速过期循环：`server.active_expire_enabled` 且 `iAmMaster()` 时调用 `activeExpireCycle(ACTIVE_EXPIRE_CYCLE_FAST)`，注释说明被调用方不需要时会立刻返回；`ACTIVE_EXPIRE_CYCLE_FAST_DURATION` 在 `src/expire.c` 里定义为 1000 微秒。
7. 模块事件 `REDISMODULE_EVENT_EVENTLOOP` / `REDISMODULE_SUBEVENT_EVENTLOOP_BEFORE_SLEEP`。
8. `sendGetackToReplicas`——上一轮有客户端因等待复制确认而被阻塞时，向副本索取 ACK。
9. `updateFailoverStatus`，并断言客户端侧缓存的待失效键列表与待推送消息列表都为空。
10. `trackingBroadcastInvalidationMessages` 广播失效消息。
11. `flushAppendOnlyFile(0)`——注释写明必须在 `handleClientsWithPendingWrites` 与 `sendPendingClientsToIOThreads` 之前执行，因为 `appendfsync=always` 时会同步落盘。
12. 更新已 fsync 的复制偏移；若偏移发生变化且有 `WAITAOF` 等待者，则把 `dont_sleep` 置位。
13. I/O 线程交接：`processClientsOfAllIOThreads` 返回非零说明线程正忙，`dont_sleep` 置位；否则先把 `server.running` 原子置 0（表示要睡了），再补调一次以免漏掉刚转移过来的客户端。
14. 统计本轮是否发生过客户端输入缓冲处理。
15. `handleClientsWithPendingWrites`——注释给的理由是：希望直接把回复写进客户端输出缓冲，不必先用一次系统调用去装可写事件、等它被触发再写。
16. `putReplicasInPendingClientsToIOThreads` 与 `sendPendingClientsToIOThreads`。
17. `freeClientsInAsyncFreeQueue` 释放标记为待关闭的客户端。
18. `incrementalTrimReplicationBacklog(10*REPL_BACKLOG_TRIM_BLOCKS_PER_CALL)` 增量裁剪复制积压缓冲，`REPL_BACKLOG_TRIM_BLOCKS_PER_CALL` 在 `src/server.h` 里定义为 64。
19. `evictClients` 驱逐占用内存过多的客户端。
20. 事件循环延迟采样：`durationAddSample` 记 `EL_DURATION_TYPE_EL` 与 `EL_DURATION_TYPE_CRON`，并调用 `offCpuCheckEventLoopCycle`——注释说明 AOF 写与 fsync 的耗时会从 off-CPU 判定里扣掉，免得磁盘等待被算成事件循环延迟，但它仍然计入 `EL_DURATION_TYPE_EL` 采样。
21. `aeSetDontWait(server.el, dont_sleep)`——把「下一轮要不要立刻返回不睡」的判断交回事件循环。
22. `moduleReleaseGIL` 释放模块全局锁；源码在此处有一段醒目警告注释：`moduleReleaseGIL` 之后不允许再添加任何代码。

**`afterSleep`。** 非重入时先取回模块 GIL（`moduleAcquireGIL`，并用延迟监控记 `module-acquire-GIL`），随后做两件事：记录事件循环起点 `server.el_start = getMonotonicUs()`，记录本轮命令计数起点 `server.el_cmd_cnt_start = server.stat_numcommands`——这两个正是 `beforeSleep` 计算事件循环耗时与本轮命令数的基准。I/O 线程模式下把 `server.running` 原子置 1。最后 `updateCachedTime(1)` 刷新 `server.ustime`/`server.mstime`/`server.unixtime` 缓存并更新夏令时标志（注释说明缓存时间是为了避免每次对象访问都调 `time()`），并把 `server.cmd_time_snapshot` 设为当前 `mstime`。

### `beforeSleep` 中「先算超时还是先调钩子」的细节

在 `aeProcessEvents` 里，超时 `tvp` 在 `beforesleep` 调用**之前**就已经算好了（`usUntilEarliestTimer` 的结果放在 `tvp` 里）；`beforesleep` 之后代码再检查 `eventLoop->flags & AE_DONT_WAIT`——因为钩子（例如 Redis 的 `beforeSleep` 末尾 `aeSetDontWait(server.el, dont_sleep)`）可能改变这个标志。同时，调用参数 `flags` 里的 `AE_DONT_WAIT` 优先级最高：只要调用者传了这个位，`eventLoop->flags` 里是什么都会被零超时覆盖。`aftersleep` 在 `aeApiPoll` 返回之后、`if (flags & AE_FILE_EVENTS)` 的分派循环之前调用；若 `AE_CALL_AFTER_SLEEP` 未置位则跳过。

## 一次操作里数据怎么变


### 一条客户端回复从「等着发」到「发出」走过的路径

命令执行后，如果暂时不能把回复全部写出去，客户端会被记入「带待发输出」的列表。主线程回到事件循环，进入 `aeProcessEvents` 的起点，`beforesleep` 被调用：它先处理待读数据（若某个连接的 TLS 层还有解密后的数据没读，这时读掉，并因为在输入上可能有更多活而设 `dont_sleep`）、经过 cluster 与阻塞客户端唤醒、快速过期；接着把 AOF 缓冲写盘；然后调用 `handleClientsWithPendingWrites()`——这一步把待发列表里的客户端逐个尝试写出回复，写完的从列表移除，没写完的（套接字写缓冲满）登记 `AE_WRITABLE` 文件事件，等它变得可写时由写回调继续。随后把客户端交给 IO 线程并收回上一轮处理完的；释放异步关闭、裁剪、驱逐；设置是否本轮不阻塞（`aeSetDontWait`）；释放模块 GIL。接着 `aeApiPoll` 等待，可能因为这个套接字可写而立刻返回；`afterSleep` 取回 GIL、记录新的一轮起点；文件事件分派时写回调把剩余回复写完，客户端从待发列表消失。

### 「不要睡」标志在一轮里怎样被设起来、怎样被用掉

睡前的钩子一开始就把本轮的「不要睡」标志设为假。在处理待读数据的步骤里，若某个连接由于加密层或压缩层的原因还有已到达但尚未解出的字节可读，这个步骤会把「有待读数据」的结果带回来，钩子据此把标志置为真；若收回 IO 线程客户端的那一步确实收到了需要主线程处理的客户端，也会把标志置真；另外在某些情况下（例如 AOF 已刷盘的偏移相对上次发生了变化、且还有等待确认的客户端）也会置真，好让这些等待者尽快被唤醒。到了钩子的末尾，它把这个标志交给事件循环的「不等待」设置，事件循环下一轮计算超时就会用零超时：不阻塞、立刻再轮询一次。但如果本轮调用方自己已在参数里带了「不等待」，那它优先于钩子设置的标志，轮询仍然零超时。等下一轮钩子再次执行时，标志又被重新初始化为假，如此循环。

## 边界与常见误解


1. **「beforeSleep 只在真正要睡眠时才调用」——每轮都调。** 只要 `flags` 带 `AE_CALL_BEFORE_SLEEP`（`aeMain` 每轮都带），即使本轮因 `AE_DONT_WAIT` 不会阻塞也调用。
2. **「afterSleep 在文件事件回调之后」——在轮询返回后、回调之前。** 它的作用是让主线程在访问数据之前先取回模块 GIL，并记下本轮起点时间。
3. **「beforeSleep 里做什么都行、顺序无所谓」——顺序有硬约束。** 源码注释逐处写明：待读数据必须在 AOF 落盘之前；阻塞客户端唤醒必须在 AOF 落盘之前；AOF 落盘必须在写回复与交接 IO 线程之前。
4. **「重入路径和正常路径做同样的事」——不。** `ProcessingEventsWhileBlocked` 为真时只执行待读数据、AOF 落盘、写回复、异步关闭队列、IO 线程收回/交接这个低风险子集，不做过期扫描与统计，并立刻返回。
5. **「释放 GIL 之后还能加点东西」——不能。** 源码在两处 `moduleReleaseGIL`/`moduleAcquireGIL` 旁用大写的 WARNING 注释标出边界：释放后主线程不再碰数据。
6. **「serverCron 是被 beforeSleep 调用的」——不是。** `serverCron` 是时间事件，由 `aeProcessEvents` 在文件事件处理完之后处理；`beforeSleep` 只做一次快速过期尝试（`ACTIVE_EXPIRE_CYCLE_FAST`）。

7. **「钩子里的统计按整秒计时」——不是。** 睡前钩子用单调时钟在几处取时间戳，把其中某几段（例如从本轮开始到 AOF 开始、AOF 本身的耗时、写完回复之后的收尾）分别累加到不同的延迟统计样本里；这些都是每轮采样，是否输出与何时输出由统计子系统决定。
8. **「afterSleep 会处理客户端的输出队列」——不会。** 它只做与线程所有权和时钟有关的记账（取回模块 GIL、记录起点、置运行标志、刷新缓存时间），客户端待办队列全部留在睡前钩子里处理；这也是为什么睡前钩子的顺序如此重要而醒来后的钩子如此简单。

## 关键取舍


**源码事实：** `beforeSleep` 挂在「阻塞等待之前」而不是「事件回调之后」，因此这些收尾动作每轮只做一次，且一定发生在真正睡着之前。**源码事实：** `beforeSleep` 有一段重入分支，载入或阻塞期间只执行子集并提前返回。**源码事实：** `dont_sleep` 是贯穿整段的布尔量，连接层待处理数据、I/O 线程交接、`fsynced_reploff` 变化三处都会把它置位，最终由 `aeSetDontWait` 交给事件循环。**源码事实：** `moduleReleaseGIL` 之后有明确的禁止继续添加代码的警告注释。

**架构推论：** 把「回复写回」放进 `beforeSleep` 而不是等可写事件，可以省掉一次系统调用与一轮事件循环延迟；代价是 `beforeSleep` 的执行时间直接计入命令延迟。**架构推论：** 把模块 GIL 的释放与获取分别绑在「睡」与「醒」两个点上，主线程睡着期间模块线程才能访问数据集，省掉了额外的同步原语；代价是 `beforeSleep` 结尾成为禁区。**架构推论：** 源码注释里反复出现的顺序约束（连接层数据在 AOF 之前、阻塞客户端在 AOF 之前、AOF 在写回之前）本质上是同一条不变式——**持久化必须早于对客户端可见**；这条不变式一旦被重排就会破坏 `appendfsync=always` 与 `WAITAOF` 的语义。**架构推论：** 若把这些收尾动作改为事件回调内即时触发，每个命令都要重复做一遍，摊销成本反而更高。

### 每轮钩子的代价与收益

`beforeSleep` 每轮事件循环都运行，而事件循环每秒可能转很多轮，所以它里面的每一步都必须能快速判断「有没有必要做」。Redis 的做法是把大部分动作写成「先检查有无待办、没有就立刻返回」（如快速过期、待发输出列表为空时立即返回、增量裁剪按块数做）；同时把耗时的完整过期与统计留给每约 `hz` 次的 `serverCron`。代价是 `beforeSleep` 本身变长、顺序敏感；收益是主线程不必为这些杂务专门多睡或少睡，队列的响应延迟更低。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server.c` | `beforeSleep` | 睡前固定动作：唤醒阻塞客户端、刷 AOF、写回回复、交接 I/O 线程 |
| `src/server.c` | `afterSleep` | 睡后记账：取回模块 GIL、记录事件循环起点、刷新缓存时间 |

### 符号与文件对应

- `src/ae.c`：`aeSetBeforeSleepProc`、`aeSetAfterSleepProc`、`aeProcessEvents`（钩子调用点与 `AE_CALL_BEFORE_SLEEP` / `AE_CALL_AFTER_SLEEP` 标志）、`aeSetDontWait`。
- `src/server.c`：`beforeSleep`、`afterSleep`、`initServer` 里 `aeSetBeforeSleepProc` 的调用、`serverCron`（对比：时间事件）。
- `src/networking.c`：`processEventsWhileBlocked`（第二处调用 `beforeSleep` 的地方，置位 `ProcessingEventsWhileBlocked`）、`handleClientsWithPendingWrites`。
- `src/blocked.c`：`blockedBeforeSleep`。
- `src/aof.c`：`flushAppendOnlyFile`。`src/expire.c`：`activeExpireCycle`（`ACTIVE_EXPIRE_CYCLE_FAST`）。

## 参考



- [Redis 源码：server.c](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 文档：诊断延迟问题](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)
- [Redis 命令：INFO](https://redis.io/docs/latest/commands/info/)

- [Redis 源码：src/server.c（beforeSleep 与 afterSleep 的实现及注释）](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 源码：src/networking.c（processEventsWhileBlocked）](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 源码：src/ae.c（钩子槽位与调用点）](https://github.com/redis/redis/blob/unstable/src/ae.c)

- [Redis 源码：src/server.c 的 beforeSleep 与 afterSleep](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 源码：src/ae.c 的钩子槽位与调用点](https://github.com/redis/redis/blob/unstable/src/ae.c)
- [Redis 源码：src/networking.c 的 processEventsWhileBlocked](https://github.com/redis/redis/blob/unstable/src/networking.c)

## 与主核 / AI 的关系

「睡前刷、醒后记账」的结构可作为主核后台刷盘与事务可见性维护的参照，但 Redis 的顺序约束是为 AOF 落盘与回复时效服务的，主核必须按自己的事务边界重排，不能照抄次序。主核是多写者引擎，「每轮只做一次收尾」的前提在并发写入下不成立。AI 侧的回调通常远长于一条命令，主核需要更强的超时与取消机制，不能指望事件循环的轮次来兜底。
