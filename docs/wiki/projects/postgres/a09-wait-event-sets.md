---
project: postgres
feature: wait-event-sets
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/waiteventset.c
    symbols: [CreateWaitEventSet, AddWaitEventToSet, WaitEventSetWait]
---

# 等待事件集

<figure class="wiki-viz" data-viz="postgres-a09-wait-event-sets" data-kind="flow-chart" data-title="等待事件集：latch、socket 与超时"></figure>

## 一句话职责

WaitEventSet 将 latch、socket、超时和 postmaster 存活等异构等待源统一为一次可中断的事件等待。

## 先讲个场景

一个后端在文件 I/O 上等着：它等的可能是 socket 可读、可能是某个 latch 被别的进程 set、也可能是 postmaster 死了。这些事件来自不同的系统机制，却要在同一个循环里用一次睡眠全部覆盖——`WaitEventSet` 就是做这件事的。

没有它的时候用的是 `poll()` / `select()`：先检查一下 latch 有没有 set，没有就去睡。这里有个经典竞态——检查完、还没睡下去，别的进程 set 了 latch，于是这次唤醒丢了，睡过头。`WaitEventSet` 解决的正是「检查」与「睡眠」之间的这个窗口。

所以它的定位不是「socket 多路复用库」：它把 latch 的通知、socket 的就绪、postmaster 的死亡、还有超时，统一成一个「一次等待调用」。平台差异（epoll / kqueue / poll / Windows event）收在里面，调用者只看到 `CreateWaitEventSet`、`AddWaitEventToSet`、`WaitEventSetWait` 三个名字。

它不保证事件对应的业务操作成功，只报告「等待条件变化了」；返回值是一批就绪事件，调用方要自己重新检查真实状态。

再补一句为什么非得有「集合」这东西：如果每个等待源各等各的，就变成「先等 latch，再等 socket」，中间那段空窗里别的通知又会丢；而且每多等一次就多一次系统调用。把几个源登记进同一个集合后，一次 `epoll_wait` / `poll` 就把它们一起覆盖了——登记时的那个 `user_data` 指针也顺带带回来，调用方一眼知道是哪个事件。

## 数据结构长什么样

### 一次性的整片分配

`CreateWaitEventSet` 不分别 `malloc` 三个数组，而是算好 `sz` 后 `MemoryContextAllocZero(TopMemoryContext, sz)` 一整片，然后用 `MAXALIGN` 依次切：先是 `WaitEventSet`，再是 `WaitEvent[nevents]`，最后是平台数组（epoll 的 `struct epoll_event[nevents]`、kqueue 的 `kevent`、poll 的 `pollfd`、或 Win32 的 `HANDLE` 数组，Windows 要多一个）。注释解释了为什么 `MAXALIGN`：某些平台上 `epoll_event` 需要 8 字节对齐，光按 `sizeof` 累加不够。

### `WaitEventSet` 与 `WaitEvent`

`WaitEvent` 是「一个被登记的事件」：`pos`（它在 `events[]` 里的下标）、`fd`、`events`（字段位）、`user_data`。`WaitEventSet` 是容器：`events` 指针、`nevents` / `nevents_space`、`latch` / `latch_pos`、`exit_on_postmaster_death` 等，加上平台各自的后端 fd（`epoll_fd` 或 `kqueue_fd`）与返回数组指针。

### 平台数组与外部 FD

epoll 实现要 `epoll_create1(EPOLL_CLOEXEC)` 拿一个 fd；kqueue 要 `kqueue()`；两者都要在 `AcquireExternalFD()` 成功之后才能真正打开，打开失败会 `ReleaseExternalFD()` 再 `elog(ERROR)`。计数在 fd.c 的 `numExternalFDs` 里，也就是 `max_safe_fds` 比较里的一份。

### `WaitEvent` 的几个标志位

`WL_LATCH_SET`、`WL_SOCKET_READABLE` / `WRITEABLE` / `CONNECTED` / `ACCEPT`（合成 `WL_SOCKET_MASK`）、`WL_POSTMASTER_DEATH`、`WL_EXIT_ON_PM_DEATH`、`WL_TIMEOUT`。其中 `WL_EXIT_ON_PM_DEATH` 是 `WL_POSTMASTER_DEATH` 的变体——注册时被改写成后者，同时把 `exit_on_postmaster_death` 置真。

### 返回用的 `WaitEvent`

`WaitEventSetWait` 的 `occurred_events` 是调用方给的数组，每个元素填 `fd`、`pos`、`user_data`、`events` 四个字段。`pos` 就是登记时的下标，`user_data` 是登记时给的指针——于是「事件」与「调用方关心的事物」之间的对应关系是登记时定好的。

### 几个容易被忽略的字段

`nevents` 是当前已登记的数量，`nevents_space` 是容量；两者之差是「还能再加几个」。`latch_pos` 记住 latch 在哪一格，等待时用它来填 `pos`。`epoll_ret_events` 是给 `epoll_wait` 写结果用的缓冲区。kqueue 构建下还有 `kqueue_ret_events`；poll 构建下有 `pollfds`。每个平台的字段在 `CreateWaitEventSet` 里跟着 `#if` 分支一起分配。

### 资源的所有权

`set->owner` 是 `ResourceOwner`：创建时 `ResourceOwnerRememberWaitEventSet(resowner, set)`，`FreeWaitEventSet` 时 `ResourceOwnerForgetWaitEventSet(set->owner, set)`。所以即使调用方忘了关，事务结束/资源所有者被释放时也会收掉它。

### 三个数组为什么要连着放

三个数组（集合头、事件描述、平台事件）放在同一块内存里，分配的只有一次。好处是释放时不用逐个归还，也不需要三个指针分别管理；坏处是任何一个数组的大小变了，整片都要重来——所以容量在创建时就定死，想多放事件就得新建一个更大的集合。对齐是另一个理由：平台事件对对齐有要求，整片分配可以统一按最大对齐处理。

### 事件的身份

一条被登记的事件有两个坐标：在数组中的位置（位置号），以及用户自己的数据指针。位置号是「集合内部的地址」，用户数据指针是「调用方那边的地址」。等待返回时两个都带回来：位置号让调用方能找到自己那份登记信息，用户数据指针让它不用再查表就能知道是哪一个业务对象。

## 机制是什么


事件集允许一个后端在一次等待调用中监视多个事件，并通过平台相关后端实现 poll/epoll/kqueue 等等待能力。核心目标包括避免检查 latch 后到进入系统等待之间丢失唤醒，以及使信号处理与 socket 就绪等待可协调。

它是等待原语抽象，不是线程调度器、网络协议栈或任务队列。Latch 表达进程内/进程间通知意图；socket 由调用者拥有并管理；`WaitEventSetWait` 返回就绪事件，调用者决定处理逻辑。它也不保证事件对应的业务操作成功，只报告等待条件变化。

事件集允许一个后端在一次等待调用中监视多个事件，并通过平台相关后端实现 `poll` / `epoll` / `kqueue` 等等待能力。核心目标包括避免检查 latch 后到进入系统等待之间丢失唤醒，以及使信号处理与 socket 就绪等待可协调。

它是等待原语抽象，不是线程调度器、网络协议栈或任务队列。Latch 表达进程内或进程间通知意图；socket 由调用者拥有并管理；`WaitEventSetWait` 返回就绪事件，调用方决定处理逻辑。它也不保证事件对应的业务操作成功，只报告等待条件变化。

文件顶部的注释把它比作 `ppoll()` 或 `pselect()`：与普通的 `poll()` / `select()` 不同，它把「检查标志位」与「进入睡眠」当作一次原子动作来处理，因此通知不会在读与睡之间丢。

## 怎么实现的


`CreateWaitEventSet` 分配集合及容量、平台事件数组和资源所有者清理信息。`AddWaitEventToSet` 把事件类型、socket、latch 及用户数据绑定到集合项，并更新后端等待设施所需的登记状态。集合可以复用，避免循环中重复创建底层 poller 对象。

`WaitEventSetWait` 首先处理已设置 latch、超时等可直接满足的条件，再进入平台等待调用。实现通过 latch 的自管通知机制与系统事件等待整合，关键在于把检查和睡眠之间的竞态封闭：若通知在进入等待前发生，也必须能够被观察。返回数组包含命中事件的类型及关联数据；一次调用可能返回多个事件，也可能因 timeout 返回零个。

不同平台的等待后端会维护自己的 fd 注册或唤醒 fd，且处理信号、中断和重复等待的细节不同。集合的创建、删除、关闭 socket 等生命周期需与所有者协同；WaitEventSet 不拥有 socket 的业务生命周期。调用者应在返回后重新检查真实状态，因为就绪通知不等价于完整读写。

`CreateWaitEventSet` 分配集合及容量、平台事件数组和资源所有者清理信息。`AddWaitEventToSet` 把事件类型、socket、latch 及用户数据绑定到集合项，并更新后端等待设施所需的登记状态。集合可以复用，避免循环中重复创建底层 poller 对象。

`WaitEventSetWait` 首先处理已设置 latch、超时等可直接满足的条件，再进入平台等待调用。实现通过 latch 的自管通知机制与系统事件等待整合，关键在于把检查和睡眠之间的竞态封闭：若通知在进入等待前发生，也必须能够被观察。返回数组包含命中事件的类型及关联数据；一次调用可能返回多个事件，也可能因 timeout 返回零个。

不同平台的等待后端会维护自己的 fd 注册或唤醒 fd，且处理信号、中断和重复等待的细节不同。集合的创建、删除、关闭 socket 等生命周期需与所有者协同；`WaitEventSet` 不拥有 socket 的业务生命周期。调用者应在返回后重新检查真实状态，因为就绪通知不等价于完整读写。

具体说：`CreateWaitEventSet` 对 epoll 与 kqueue 各要一个后端 fd，由 `AcquireExternalFD` 计入外部描述符预算；`AddWaitEventToSet` 把事件登记进去并在各平台的后端里挂上；`WaitEventSetWait` 在循环里检查 latch、计超时、调平台等待。

## 一次操作里数据怎么变

### 一次创建

1. `sz` 累加 `MAXALIGN(sizeof(WaitEventSet))`、`MAXALIGN(sizeof(WaitEvent) * nevents)`，再加平台数组。
2. `resowner` 非空先 `ResourceOwnerEnlarge(resowner)`。
3. `data = MemoryContextAllocZero(TopMemoryContext, sz)`，然后逐段赋给 `set`、`set->events`、平台数组。
4. 填 `nevents_space = nevents`、`exit_on_postmaster_death = false`、`latch = NULL`。
5. 平台部分：`epoll_create1` 或 `kqueue()`，成功则 `AcquireExternalFD()` 记一笔。
6. 有 `resowner` 时 `ResourceOwnerRememberWaitEventSet(resowner, set)`。

### 一次登记

`AddWaitEventToSet(set, events, fd, latch, user_data)`：容量检查 → 对 latch 做三项检查（`owner_pid == MyProcPid`、只能一个 latch、`WL_LATCH_SET` 必须是 `events` 的全部）→ 对 socket 做「没有 fd 却要等 socket」检查 → 填 `pos/fd/events/user_data` → `WL_LATCH_SET` 的事件把 fd 换成 self-pipe 或 signalfd → `WL_POSTMASTER_DEATH` 的事件换成 postmaster 存活 fd → 按平台注册 → 返回 `pos`。

### 一次等待

`WaitEventSetWait(set, timeout, occurred_events, nevents, wait_event_info)`：

1. `timeout >= 0` 时记录开始时间 `INSTR_TIME_SET_CURRENT(start_time)`；然后 `pgstat_report_wait_start(wait_event_info)`。
2. 循环：若 `set->latch && !set->latch->is_set`，把 `maybe_sleeping = true` 加一个 `pg_memory_barrier()` 再复查。
3. 若 `latch->is_set`：填一条 `WL_LATCH_SET` 事件；若输出缓冲还没满，把 `cur_timeout` 设 0 再 poll 一次把别的就绪事件也收上来。
4. 调 `WaitEventSetWaitBlock(set, cur_timeout, ...)`：返回 -1 是超时退出，0 是重试，>=1 是拿到的事件数。
5. 若这次没有任何事件且设了 timeout，用 `INSTR_TIME_GET_MILLISEC` 算剩余时间继续；超了就退出循环。
6. `waiting = false`，`pgstat_report_wait_end()`，返回 `returned_events`。

### 一次在 epoll 下真正 sleep 的调用

`epoll_wait(set->epoll_fd, set->epoll_ret_events, Min(nevents, set->nevents_space), cur_timeout)`；返回 0 就是超时（转成 -1），返回 <0 且 `errno == EINTR` 就当 0 重试；否则遍历 `epoll_ret_events`，用 `data.ptr` 找回对应的 `WaitEvent`——这就是为什么 `epoll_event` 里能直接带 `WaitEvent` 指针。

### 一次超时重算

`timeout >= 0` 时进入循环前先记 `start_time`，每轮没拿到事件就用 `INSTR_TIME_SET_CURRENT(cur_time) → INSTR_TIME_SUBTRACT → INSTR_TIME_GET_MILLISEC` 算出已过去多久，`cur_timeout = timeout - 已用毫秒`；`<= 0` 就退出循环。这样「被信号打断后重等」不会把整个超时重新算一遍——剩余时间是累计的。

### 一次修改

`ModifyWaitEvent(set, pos, events, latch)` 用登记时返回的位置号把那一条改掉：换事件掩码，换 latch，或者把某一位去掉。不重新分配，也不重新算位置号。所以调用方如果预先登记了一堆事件，之后只想启用其中几个，可以反复调它——不必销毁重建，也不会丢掉已有位置号。

### 一次销毁

`FreeWaitEventSet` 先撤销资源所有者的登记，再按平台关掉后端描述符（epoll 的 fd 或 kqueue 的 fd），最后把平台事件清理掉。销毁之后位置号全部失效，集合不能再被等待。

还有一种情况要交代：如果这一轮拿到的事件已经把调用方给的缓冲填满，循环会提前 `break`。剩余的未处理事件留给下一次等待调用去取——它们还在内核里挂着。

## 边界与常见误解

- 以为 `WaitEventSet` 就是 epoll：它抽象了 epoll / kqueue / poll / Windows 四种后端，上层代码一样。
- 以为 lunch 一 set 就能立刻醒来：得靠 self-pipe（poll 后端）或 signalfd（epoll 后端）；信号在 poll 之前到也会让 poll 立刻返回，这是 self-pipe 的意义所在。
- 以为一个集合能等多个 latch：`AddWaitEventToSet` 里 `if (set->latch) elog(ERROR, "cannot wait on more than one latch")`。
- 以为可以等别人的 latch：`latch->owner_pid != MyProcPid` 直接报错。
- 以为容量会自动扩：`nevents_space` 在创建时定死，加满了只能重建集合或 `ModifyWaitEvent` 换掉已有条目。
- 以为返回了就绪就代表读写能成功：只报告「条件变化」；`WL_SOCKET_*` 的 EOF 与错误也会被报成就绪，让调用方自己处理。
- 以为 Windows 不用额外事件：`handles[0]` 固定是 `pgwin32_signal_event`，需要多留一个槽。
- 以为 `timeout` 的单位是秒：是毫秒（注释里写 `at most timeout milliseconds`）。
- 以为 `WaitEventSetWait` 会把 latch 清掉：它只报告 latch 被 set；清不清由调用方 `ResetLatch` 决定。
- 以为 `timeout` 到期就返回空：返回 0 个事件，调用方要自己决定是继续等、报错还是重试。
- 以为 `wait_event_info` 只是个标签：`pgstat_report_wait_start/end` 靠它把「现在在等什么」显示到监控里；它也是 pgsql 的 wait event 枚举值。
- 以为 `pgstat_report_wait_start/end` 在睡的过程中不动：`WaitEventSetWait` 里每次真正 sleep 前后都会被打点。
- 以为 `maybe_sleeping` 是个纯记账字段：它是与 latch 的设置者配合的关键位——setter 看到它才会去写 self-pipe 唤醒；`WaitEventSetWait` 置位后必须 `pg_memory_barrier()` 再复查 `is_set`。

## 关键取舍


- 统一接口隐藏 poller 平台差异，代价是抽象需覆盖不同平台事件能力；若业务代码直接调用 poll/epoll，平台代码会扩散且 latch 竞态容易各自处理不一致。
- 复用事件集降低重复注册成本，但增加状态生命周期管理；每次等待临时建集更简单，却在高频循环产生额外分配和系统调用。
- 允许多个事件同时返回而非只报告首个命中，改善处理吞吐；调用方需正确处理一批事件与部分状态变化。

- 统一接口隐藏 poller 平台差异，代价是抽象需覆盖不同平台事件能力；若业务代码直接调用 poll/epoll，平台代码会扩散且 latch 竞态容易各自处理不一致。
- 复用事件集降低重复注册成本，但增加状态生命周期管理；每次等待临时建集更简单，却在高频循环产生额外分配和系统调用。
- 允许多个事件同时返回而非只报告首个命中，改善处理吞吐；调用方需正确处理一批事件与部分状态变化。
- 自管唤醒（self-pipe 或 signalfd）而不是靠信号中断：交给内核来中断等待要可靠得多，代价是多一个 fd 与一段平台代码。
- 用一个位置号而非指针来标识登记项：位置号稳定、调用方易存；代价是集合容量在创建时就定死。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/waiteventset.c` | `CreateWaitEventSet` | 创建等待集合 |
| `src/backend/storage/ipc/waiteventset.c` | `AddWaitEventToSet` | 登记一种等待源 |
| `src/backend/storage/ipc/waiteventset.c` | `WaitEventSetWait` | 等待并返回就绪事件 |
| `src/include/storage/waiteventset.h` | `WaitEventSet` | 对外等待集合接口定义 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/waiteventset.c` | `CreateWaitEventSet` | 创建等待集合 |
| `src/backend/storage/ipc/waiteventset.c` | `AddWaitEventToSet` | 登记一种等待源 |
| `src/backend/storage/ipc/waiteventset.c` | `WaitEventSetWait` | 等待并返回就绪事件 |
| `src/backend/storage/ipc/waiteventset.c` | `ModifyWaitEvent` | 按位置号改事件掩码与 latch |
| `src/backend/storage/ipc/waiteventset.c` | `FreeWaitEventSet` | 释放集合与后端 fd |
| `src/include/storage/waiteventset.h` | `WaitEventSet` | 对外等待集合接口定义 |

## 参考


- [PostgreSQL 官方文档：等待事件](https://www.postgresql.org/docs/current/monitoring-stats.html#WAIT-EVENT-TABLE)
- [PostgreSQL 官方文档：Latch 接口](https://www.postgresql.org/docs/current/xfunc-c.html#WAIT-FOR-EVENTS)
- [PostgreSQL 源码：waiteventset.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/waiteventset.c)

- [PostgreSQL 官方文档：等待事件](https://www.postgresql.org/docs/current/monitoring-stats.html#WAIT-EVENT-TABLE)
- [PostgreSQL 官方文档：Latch 接口](https://www.postgresql.org/docs/current/xfunc-c.html#WAIT-FOR-EVENTS)
- [PostgreSQL 源码：waiteventset.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/waiteventset.c)
- [PostgreSQL 官方文档：async I/O 与等待](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-STATS)

## 与主核 / AI 的关系


主核中的网络服务、后台任务可采用事件集模型合并 I/O 与内部通知等待；需自行保证通知不会在检查与睡眠间丢失。AI 推理任务的完成队列可作为事件来源，但 WaitEventSet 本身不提供推理调度和结果语义。

主核中的网络服务、后台任务可采用事件集模型合并 I/O 与内部通知等待；需自行保证通知不会在检查与睡眠间丢失。AI 推理任务的完成队列可作为事件来源，但 `WaitEventSet` 本身不提供推理调度和结果语义。

