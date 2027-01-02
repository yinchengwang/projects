---
project: redis
feature: servercron-timers
page_type: feature
schema_version: 2
refs:
  - path: src/server.c
    symbols: [serverCron]
---

# serverCron 定时任务

<figure class="wiki-viz" data-viz="redis-a03-servercron-timers" data-kind="flow-chart" data-title="# serverCron 定时任务"></figure>

## 一句话职责


`serverCron` 是挂在事件循环上的定时回调，按 `server.hz` 的节奏集中驱动客户端维护、后台持久化、复制与集群等周期性工作。

Redis 服务端唯一的周期维护时间事件：aeCreateTimeEvent 以 1 毫秒初始延迟注册 serverCron，它每次返回 1000/server.hz 决定下一次触发；入口处按客户端数动态调高 hz（上限 500）、可用 DEBUG pause-cron 暂停、可选软件看门狗，随后以 clientsCron/databasesCron 等每轮动作加 run_with_period(ms) 取模分派的周期动作（100ms/1s/2s/5s）完成过期、重哈希、复制、持久化子进程检查与统计采样。

## 先讲个场景

Redis 主线程在事件循环里等客户端命令，但有很多事没有客户端命令也必须做：键过期的完整扫描、哈希表的增量重哈希、复制状态的推进、检查后台保存或 AOF 重写是否完成、给客户端做超时与闲置清理。它们不能每轮事件循环都做（太频繁），也不能等客户端来触发（可能永远不来）。Redis 为它们设了一个定时器：`serverCron`，一个由 `aeCreateTimeEvent` 注册进事件循环的时间事件回调。

`serverCron` 被调用时返回「下一次隔多少毫秒再来」。它返回 `1000/server.hz`，所以默认以每秒十次（`hz` 默认 10）的速率被调用。但它里面的任务并不是都以十赫兹的频率执行：函数用 `run_with_period(ms)` 宏把任务分成 100 毫秒一次、1 秒一次、5 秒一次等不同周期，靠一个每轮递增的计数器 `server.cronloops` 来取模决定这一轮要不要做。此外，客户端数量多的时候它还会把自己的频率翻倍（最多到 500），以便更勤快地维护客户端相关状态。

这一页讲它的调度方式：`hz` 频率、`run_with_period` 的取模节流、动态频率、暂停开关与看门狗，以及它和 `beforeSleep` 之间怎样分工。

## 数据结构长什么样


### 时间事件节点与回调返回值

`serverCron` 作为时间事件注册进 `ae`，它的「数据结构」是 `aeTimeEvent` 节点（`ae.h`）：`id`、`when`（下次触发的毫秒时间）、`timeProc`（指向 `serverCron`）、`finalizerProc`、`clientData`、`prev`/`next`。`aeCreateTimeEvent(eventLoop, milliseconds, proc, clientData, finalizer)` 分配节点并插到链表头，返回它的 `id`。`processTimeEvents` 对到期的节点调用 `timeProc(eventLoop, &now, clientData)`：返回值大于 0 时表示「再过多少毫秒再调我」，节点保留且 `when` 被更新；返回 `AE_NOMORE` 则删除该节点。

### 决定周期的几个量

- `server.hz`：本轮 serverCron 的调用频率（次/秒）。初值 `server.config_hz`，表示配置的 `hz` 值；`CONFIG_DEFAULT_HZ = 10`、`CONFIG_MAX_HZ = 500`（`server.h`）。
- `server.config_hz`：配置值，每轮开头把 `hz` 重置回它。
- `server.dynamic_hz`：是否按客户端数动态调整 `hz`（配置项 `dynamic-hz`，默认开启）。
- `server.cronloops`：serverCron 已被调用的轮数，每轮末尾 `++`；`run_with_period` 的取模分子。
- `MAX_CLIENTS_PER_CLOCK_TICK = 200`：动态调整的阈值——每轮（tick）平均客户端数超过它就把 `hz` 翻倍。
- `server.pause_cron`：调试开关（`DEBUG pause-cron` 设置），为真时直接返回。
- `server.watchdog_period`：看门狗周期（毫秒），非零时调用 `watchdogScheduleSignal(server.watchdog_period)`。
- `server.el_cron_duration`：本轮耗时（微秒），`cron_start` 取自 `getMonotonicUs()`。

### `run_with_period` 宏

`src/server.h`：

```c
#define _run_with_period(_cronloops_, _ms_, _hz_)     if (((_ms_) <= 1000/(_hz_)) || !((_cronloops_)%((_ms_)/(1000/(_hz_)))))
#define run_with_period(_ms_) _run_with_period(server.cronloops, (_ms_), server.hz)
```

条件为「`ms <= 1000/hz`（周期不超过一个 tick，每轮都做）」或「`cronloops % (ms / (1000/hz)) == 0`」。

### 每轮里的两类工作怎样被组织

打开这个函数会看到两种写法反复交替。一种是直接调用的维护例程，它们每轮都执行；另一种被包在一个「周期宏」里，宏在进入时不产生任何对象，只是判断这一轮的轮数是否命中该周期，命中才执行花括号里的代码块。因此从数据结构的角度看，这个函数没有自己的持久状态，它依赖的是服务端全局对象里的几个计数量（当前频率、配置频率、已运行轮数、是否动态调频、是否暂停、看门狗周期、耗时统计）以及各子系统自己的全局结构（客户端列表、数据库数组、复制作业状态、子进程记录）。这些计数量被函数每轮读改：先把当前频率重置回配置值，再按客户端数把它上推，然后周期宏依据这个当前频率和已运行轮数决定这一轮做哪些周期工作，最后轮数加一、当前频率决定返回值。

### 一个周期宏在预处理后的形态

周期宏在编译前就展开成普通的条件语句：先比较请求的毫秒数是否不超过一个节拍（若不超过就恒真，等价于每轮执行），否则用「已运行轮数对（请求毫秒数除以节拍）取余」判断是否为零。这里有一个值得注意的取整效应：当请求周期不是节拍的整数倍时，分母是整数除法得到的商，于是实际周期被向下取整成一个或几个节拍，而不是精确的请求值。比如节拍一百毫秒时，请求一百五十毫秒的任务分母为一、每轮都跑，实际间隔只有一百毫秒。这是用轮数计数替代绝对时钟的代价。

## 机制是什么


`serverCron` 是 ae 库里的**时间事件**回调。服务端初始化时用 `aeCreateTimeEvent(server.el, 1, serverCron, NULL, NULL)` 注册它（初始延迟 1 毫秒）；回调的返回值决定下一次触发时间，`serverCron` 返回 `1000/server.hz` 毫秒，因此它以 `server.hz` 次/秒的频率运行。

节流分两层。第一层是频率本身：`server.hz` 初始取 `server.config_hz`（`hz` 配置项的默认值是 `CONFIG_DEFAULT_HZ`，即 10），必要时按客户端数上调。第二层是 `run_with_period(ms)` 宏——定义在 `src/server.h`，条件为 `(_ms_ <= 1000/_hz_) || !((_cronloops_) % ((_ms_)/(1000/_hz_)))`，其中计数用的是 `server.cronloops`，频率用的是 `server.hz`。也就是说：请求周期不大于一个 cron tick 时每轮都执行，否则每「请求周期 ÷ tick」轮执行一次。

本页只讲周期性工作的**调度点与节流方式**，不写过期扫描、内存淘汰这些算法本身。

### 为什么用一个「定时器 + 轮数计数」而不是为每个周期任务各设一个定时器

如果每个周期任务都注册一个独立的 ae 时间事件，时间事件链表的遍历成本与定时器数量成正比，而且每个回调都可能在不同轮次被触发、彼此交错。Redis 用一个 `serverCron` 作为唯一的时间事件，内部再用 `run_with_period(ms)` 以轮数取模分派各个子任务：时间事件链表里只有极少数节点（serverCron 与少数其它），遍历成本固定；子任务的周期也在同一个函数里按源码顺序可见，便于理解它们的先后关系。代价是周期的精度取决于 `hz` 与轮数，忙时会被事件延迟——对维护类任务这可以接受。

## 怎么实现的


**频率自适应。** 每轮开头先把 `server.hz` 重置为 `server.config_hz`。若 `server.dynamic_hz` 打开（`dynamic-hz` 配置项默认开启），就进入循环：当 `listLength(server.clients) / server.hz` 大于 `MAX_CLIENTS_PER_CLOCK_TICK`（`src/server.h` 里定义为 200）时把 `server.hz` 翻倍；一旦翻到超过 `CONFIG_MAX_HZ`（同文件里定义为 500）就钳到 500 并退出循环。源码注释给的理由是：客户端多时希望 `serverCron` 跑得更频繁。

**调试与看门狗。** `server.pause_cron` 为真时直接返回 `1000/server.hz`，跳过全部实际工作——这个开关只由 `DEBUG pause-cron` 子命令设置（`src/debug.c`），注释写明是「for debug purposes」。若 `server.watchdog_period` 非零（`watchdog-period` 配置项默认 0，即关闭），则先调 `watchdogScheduleSignal` 安排 SIGALRM：若这一轮没能在该周期内返回，信号处理程序就会打断它。

**每轮固定动作**（按源码顺序）：

1. `run_with_period(100)`：`trackInstantaneousMetric` 更新命令数、网络流入流出字节、复制流量、事件循环次数与耗时等瞬时指标；`statsUpdateActiveClients` 清理活跃客户端滑动窗口里的陈旧槽位。
2. `server.lruclock = getLRUClock()` 推进 LRU 时钟。
3. `cronUpdateMemoryStats()` 刷新内存相关指标。
4. **关停处理**：`shouldShutdownAsap()` 且尚未进入关停流程时，按 `shutdown_on_sigint` / `shutdown_on_sigterm` 组装 `shutdownFlags` 调 `prepareForShutdown`，成功则 `exit(0)`；已进入关停流程时按 `server.shutdown_mstime` 到期或 `isReadyToShutdown()` 调 `finishShutdown`。源码注释说明为什么放在这里：不能在信号处理器里做这些事。
5. `run_with_period(5000)`：逐库打印键数与槽位数（仅当 `server.verbosity` 不高于 `LL_VERBOSE`）。
6. `run_with_period(5000)`：打印已连接客户端数（非哨兵模式）。
7. `clientsCron()`：客户端超时等定期维护。
8. `databasesCron()`：后台数据库维护入口，其中包含主节点上的慢速过期扫描（副本走 `expireSlaveKeys`）、`activeDefragCycle`、以及在无后台子进程时的增量扩容与 rehash。
9. `backupCron()`：备份相关维护。
10. 被推迟的 AOF rewrite：满足「无活跃子进程、无备份进行中、未被限流」且 `server.aof_rewrite_scheduled` 时调 `rewriteAppendOnlyFileBackground()`。
11. 有子进程（`hasActiveChildProcess()` 或 `ldbPendingChildren()`）时走 `run_with_period(1000)` 的 `receiveChildInfo()` 与 `checkChildrenDone()`；否则改为检查 `saveparams` 里的变更数与时间阈值以触发 bgsave，并按 AOF 相对基准文件的增长率触发 rewrite。
12. `updateDictResizePolicy()`。
13. AOF 推迟刷盘：`server.aof_flush_postponed_start` 置位时调 `flushAppendOnlyFile(0)`。
14. `run_with_period(1000)`：上次 AOF 写失败时重试 `flushAppendOnlyFile(0)`。
15. `updatePausedActions()` 清理已暂停动作的状态。
16. `replicationCron()`：处于故障转移中时用 `run_with_period(100)`，否则用 `run_with_period(1000)`。
17. `run_with_period(100)`：集群模式下 `clusterCron()` 与 `asmCron()`。
18. 哨兵模式下 `sentinelTimer()`。
19. `run_with_period(1000)`：`migrateCloseTimedoutSockets()` 清理超时的 MIGRATE 缓存连接。
20. `run_with_period(1000)`：`handleExpiredIdmpEntries()` 清理已跟踪流的过期条目。
21. `run_with_period(2000)`：`pendingCommandPoolCron()` 收缩命令复用池。
22. `hashTemplatesCron()` 维护哈希模板注册表。
23. 存在跟踪客户端时 `trackingLimitUsedSlots()` 调整跟踪键表大小。
24. 热点键追踪时长到期时自动停止。
25. `run_with_period(100)`：有模块时 `modulesCron()`。
26. 向模块广播 `REDISMODULE_EVENT_CRON_LOOP` 事件，携带 `RedisModuleCronLoopV1`（含当前 `server.hz`）。
27. `server.cronloops++`——`run_with_period` 的计数基准正是在这里推进。
28. `server.el_cron_duration = getMonotonicUs() - cron_start` 记录本轮 cron 耗时。
29. `return 1000/server.hz`，决定下一次到期时间。

**调度点。** 时间事件在 ae 的一轮里排在**所有文件事件回调之后**执行，因此 `serverCron` 看到的是本轮已经处理完命令后的状态。默认 `hz` 为 10（`CONFIG_DEFAULT_HZ`），tick 约 100 毫秒；按 `run_with_period` 的整数除法换算，`run_with_period(100)` 每轮都跑，`run_with_period(1000)` 每 10 轮跑一次（约 1 秒），`run_with_period(2000)` 每 20 轮跑一次（约 2 秒），`run_with_period(5000)` 每 50 轮跑一次（约 5 秒）。

**退化路径。** 阻塞期间事件循环不会走主循环的常规节奏：`src/networking.c` 的 `processEventsWhileBlocked` 调用 `aeProcessEvents` 时带的标记是 `AE_FILE_EVENTS | AE_DONT_WAIT | AE_CALL_BEFORE_SLEEP | AE_CALL_AFTER_SLEEP`，其中没有 `AE_TIME_EVENTS`，所以时间事件不会被处理，`serverCron` 也就不会运行。此时由 `src/server.c` 的 `whileBlockedCron` 顶替——它的注释写明「在 RDB 或 AOF 载入以及脚本阻塞期间充当 serverCron 的角色」，做法是按 `server.hz` 推进 `server.cronloops`（让 `run_with_period` 继续可用），并在载入期间执行 `defragWhileBlocked` 与 `cronUpdateMemoryStats`。也就是说，阻塞期间大部分周期工作是不执行的——`clientsCron`、`replicationCron` 这些都被跳过，只有少数几项有替代实现。

### `serverCron` 的一轮骨架

函数开头 `if (server.watchdog_period) watchdogScheduleSignal(server.watchdog_period);` 然后 `server.hz = server.config_hz;`，若 `server.dynamic_hz` 进入翻倍循环（见上）。接着 `if (server.pause_cron) return 1000/server.hz;`，并记下 `monotime cron_start = getMonotonicUs()`。之后的实际工作分两类：**每轮必做**的 `clientsCron()`、`databasesCron()`、`backupCron()`、AOF 重写调度判断、子进程检查（`checkChildrenDone` 无子进程时判断要不要开始新的保存或重写）；以及**按周期**的多个 `run_with_period(...)` 块（统计指标采样、`replicationCron`、接收子进程信息、触发保存/重写条件、模块周期事件等）。末尾 `moduleFireServerEvent(REDISMODULE_EVENT_CRON_LOOP, 0, &ei)`、`server.cronloops++`、`server.el_cron_duration = getMonotonicUs() - cron_start`、`return 1000/server.hz`。

## 一次操作里数据怎么变


### 一个「每秒一次」的任务在 100 毫秒节拍上的取模

设 `hz = 10`，tick = `1000/10 = 100` 毫秒，`cronloops` 每轮 serverCron 末尾加一。`run_with_period(1000)` 的取模分母是 `1000 / 100 = 10`，条件 `cronloops % 10 == 0`：第 0 轮、第 10 轮、第 20 轮……执行，也就是每十轮一次。由于每轮 serverCron 的返回间隔是 `1000/hz = 100` 毫秒，十轮约一秒，正好是请求的周期。`run_with_period(100)` 的分母是 `100/100 = 1`，`% 1` 永远为 0，外加「周期不超过一个 tick」的短路——每轮都执行。

### 把 hz 调高之后这些任务怎样变化

假设客户端很多，`dynamic_hz` 打开，本轮开头 `hz` 从 10 翻倍到 20：tick 变成 `1000/20 = 50` 毫秒，返回值 `1000/hz = 50` 毫秒。此时 `run_with_period(1000)` 的分母变为 `1000/50 = 20`，条件变成 `cronloops % 20 == 0`——由于每轮实际间隔缩短了一半，仍然是每约一秒执行一次。`run_with_period(100)` 的分母是 `100/50 = 2`，条件变成偶数轮执行——仍然是每约 100 毫秒一次。也就是说 `run_with_period` 用「轮数 × 本轮 tick」来近似所请求的毫秒周期：`hz` 变化时，这两个因子同时变化，积大致保持为请求的周期。

### 几项任务在同一轮里被触发的情况

设节拍为一百毫秒，轮数为四十（即第 41 轮）。这一轮开始先把当前频率设回配置值十，客户端数除以十若不超过二百就不作调整。看门狗周期为零则跳过；暂停开关为假则继续。进入工作：先处理每轮都要做的客户端维护与数据库后台工作；然后每一个周期宏按「请求毫秒数除以节拍」得到分母，计算轮数对分母取余：请求一百毫秒的分母为一，余数恒为零，执行；请求五百毫秒（若有）的分母为五，四十对五取余为零，执行；请求一千毫秒的分母为十，四十对十取余为零，执行；请求两千毫秒的分母为二十，四十对二十取余为零，执行；请求五千毫秒的分母为五十，四十对五十取余为四十不为零，跳过这一轮，等轮数到五十时再执行。最后轮数加一变为四十一，记下耗时，返回一百毫秒。于是同一轮里统计采样、复制推进、子进程检查、保存触发判断都做了，而大周期的任务又等到下一个命中的轮次。

## 边界与常见误解


1. **「serverCron 由 beforeSleep 调用」——不是。** `serverCron` 是 `aeCreateTimeEvent` 注册的时间事件回调，由 `aeProcessEvents` 在所有文件事件处理完之后调 `processTimeEvents` 触发；`beforeSleep` 是另一条路径（每轮事件循环的钩子）。
2. **「serverCron 每 100 毫秒精确触发」——是「至少这么久」。** 定时事件在 `aeProcessEvents` 里于文件事件之后处理，如果一轮里有大量文件事件，时间事件会被推迟；到期时间只是「下一次可被触发的最早时刻」。
3. **「hz 只是配置项，不会变」——会变。** `server.dynamic_hz` 打开时，每轮开头按 `listLength(server.clients) / server.hz > MAX_CLIENTS_PER_CLOCK_TICK` 把 `hz` 翻倍，直到满足或到达 `CONFIG_MAX_HZ = 500`；本轮结束时返回的间隔也是用调整后的 `hz` 计算的。
4. **「run_with_period 基于绝对时间」——基于轮数。** 宏用 `server.cronloops` 取模、`server.hz` 算分母；所以 `hz` 变化会影响周期任务的实际间隔（同时改变分母与轮长，近似保持请求的毫秒周期）。
5. **「pause_cron 只在测试里存在」——是 DEBUG 子命令。** `DEBUG pause-cron` 设置 `server.pause_cron`；为真时 `serverCron` 只返回间隔不做任何工作，用于调试。
6. **「serverCron 卡死了就没人知道」——有看门狗。** `watchdog-period` 非零时函数开头注册 SIGALRM；若本轮未能按时返回，信号会打断它并交由看门狗处理。

7. **「周期宏按请求值精确调度」——受节拍量化。** 请求周期若不是一个节拍的整数倍，分母取整后实际周期落在一个或几个节拍上；要看真实实际间隔须乘以当轮的节拍长度，而节拍又可能因动态调频而变。
8. **「暂停开关会停掉事件循环」——只停这个定时任务。** 暂停时这一轮函数立刻按当前频率返回下次间隔，文件事件照常分派、其他时间事件照常触发、客户端的命令照常执行，只是这份周期维护被跳过。

## 关键取舍


**源码事实：** `serverCron` 是单线程里的协作式定时任务，所有周期工作共享主线程的时间预算。**源码事实：** 频率来自 `server.hz`，`dynamic_hz` 打开时会随客户端数翻倍，上限 `CONFIG_MAX_HZ`。**源码事实：** `run_with_period` 用整数除法取模，节流精度受 tick 长度限制，真实周期只能向上取整到 tick 的倍数。**源码事实：** 阻塞期间 `serverCron` 不运行，替代者 `whileBlockedCron` 只覆盖少数几项工作。

**架构推论：** 用「一个回调 + 取模节流」而不是给每类任务各建一个定时器，可以避开 ae 定时器链表的 O(N) 查找开销——`ae.c` 的注释明确说定时器列表无序、查找最近到期项是 O(N)。**架构推论：** `hz` 随客户端数上调，是为了让超时类维护在连接数大时不被拖慢；代价是空转时 CPU 消耗随 `hz` 线性增长，也意味着所有周期任务的实际周期会随 `hz` 一起缩短。**架构推论：** 把关停流程放进 cron 而不是信号处理器，是为了让「安全落盘再退出」有完整的执行上下文；代价是关停要等下一个 tick。**架构推论：** 若改成独立后台线程跑周期任务，主线程就不再有串行保证，与主核的多写者引擎相比，这种「协作式、定时、限预算」的模式既易实现也更可预测。

### 一个全局 hz 的取舍

周期任务的粒度只能细到 `1000/hz` 毫秒：在 `hz=10` 时，请求 100 毫秒的任务每轮做，请求 150 毫秒的任务分母 `150/100 = 1` 也会每轮做——实际周期被量化为 tick 的整数倍。要更高精度只能提高 `hz`，而这会让每轮的固定开销（clientsCron、databasesCron 里的检查）更频繁。Redis 的选择是默认 10（每 100 毫秒一轮），在客户端多时自适应上调到最多 500；把需要「更快响应」的工作（如快速过期）放到每轮事件循环都跑的 `beforeSleep` 里，把需要「每秒若干次」的周期工作放在 `serverCron`。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server.c` | `serverCron` | 周期性工作的统一入口：频率自适应、节流宏、看门狗、关停处理与各类维护调度 |

### 符号与文件对应

- `src/server.c`：`serverCron`（函数头、动态 hz 循环、`pause_cron`、`watchdogScheduleSignal`、各 `run_with_period` 块、`server.cronloops++`、`return 1000/server.hz`）。
- `src/server.h`：`CONFIG_DEFAULT_HZ`、`CONFIG_MAX_HZ`、`MAX_CLIENTS_PER_CLOCK_TICK`、`run_with_period` 与 `_run_with_period` 宏。
- `src/ae.c`：`aeCreateTimeEvent`、`aeDeleteTimeEvent`、`processTimeEvents`、`usUntilEarliestTimer`。
- `src/debug.c`：`DEBUG pause-cron` 子命令的实现（设置 `server.pause_cron`）。
- `src/networking.c`：`processEventsWhileBlocked`（阻塞期间推进 `cronloops`，见 `server.blocked_last_cron` 相关代码）。

## 参考



- [Redis 源码：server.c](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 文档：诊断延迟问题](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)
- [Redis 命令：INFO](https://redis.io/docs/latest/commands/info/)

- [Redis 源码：src/server.c 的 serverCron](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 源码：src/server.h 的 run_with_period 宏与 hz 常量](https://github.com/redis/redis/blob/unstable/src/server.h)
- [Redis 配置文档：hz 与 dynamic-hz](https://redis.io/docs/latest/operate/oss_and_stack/management/config/)

- [Redis 配置文档：hz、dynamic-hz 与 watchdog-period](https://redis.io/docs/latest/operate/oss_and_stack/management/config/)
- [Redis 源码：src/server.h 的 run_with_period 宏](https://github.com/redis/redis/blob/unstable/src/server.h)
- [Redis 源码：src/server.c 的 serverCron](https://github.com/redis/redis/blob/unstable/src/server.c)

## 与主核 / AI 的关系

「固定频率 + 取模节流」是可直接借鉴的调度思想，但主核是多写者引擎，把周期任务收进单线程回调意味着这些任务与前台事务争抢同一份时间片，主核更适合把它们放到独立后台线程并自带预算与取消。`server.hz` 这类频率旋钮也不能用来推断主核的超时语义——主核的事务超时与租约过期有各自的时钟源。AI 侧若用 Redis 承担向量缓存，`serverCron` 触发的过期与淘汰节奏会直接影响召回结果的时延可预测性，调小 `hz` 会同时抬高 CPU 占用与统计开销。
