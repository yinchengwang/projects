---
project: redis
feature: ae-event-loop
page_type: feature
schema_version: 2
refs:
  - path: src/ae.c
    symbols: [aeMain, aeProcessEvents, aeWait]
  - path: src/ae.c
    symbols: [aeCreateFileEvent, aeDeleteFileEvent]
---

# 事件循环与文件事件分派

<figure class="wiki-viz" data-viz="redis-a01-ae-event-loop" data-kind="flow-chart" data-title="# 事件循环与文件事件分派"></figure>

## 一句话职责

Redis 用自带的极小事件库把「哪些文件描述符可读或可写」变成一轮轮回调，单线程主循环因此只做两件事：等事件、分派事件。

## 先讲个场景

Redis 服务端的主线程大部分时间都停在事件循环里：等着某个客户端套接字变得可读（有命令到达）、或者某个套接字变得可写（上次没写完的回复终于能发出去了）、或者一个定时任务到期（`serverCron` 每秒跑若干次）。这些等待都由 `ae.c` 里的 `aeEventLoop` 组织：它保存一张按 fd 索引的表，每个 fd 上记着当前关心哪些事件（可读、可写）以及相应回调；调用方通过 `aeCreateFileEvent` 登记，通过 `aeDeleteFileEvent` 撤销。

进入 `aeProcessEvents` 后，它先算出「最多可以阻塞多久」——如果有定时器，就把超时设为距最早到期定时器的剩余时间；然后调用编译期选定的多路复用后端的 `aeApiPoll` 阻塞等待。醒来后它把就绪的 fd 逐个取出来，按登记的掩码调用读回调与写回调（默认先读后写）；等全部文件事件处理完，再处理到期的时间事件。整个过程中所有回调都在同一条线程上串行执行，这正是 Redis 命令处理可以「不用锁」的根本原因。

## 数据结构长什么样


### `aeEventLoop`、`aeFileEvent`、`aeFiredEvent`

`src/ae.c` 中的几个结构（其定义在 `ae.h` 中 `typedef`）：

- `struct aeEventLoop`：`int maxfd`（当前已注册的最大 fd，没有则为 -1）、`int setsize`（`events` 容量）、`long long timeEventNextId`、`aeFileEvent *events`（按 fd 索引的定长数组）、`aeFiredEvent *fired`、`int fired`（本次就绪的事件个数）、`aeBeforeSleepProc *beforesleep`、`aeBeforeSleepProc *aftersleep`、`int flags`、`void *apidata`（后端私有：epoll 的 `epfd` 与 `events` 缓冲）、`aeTimeEvent *timeEventHead`、`int stop`。
- `struct aeFileEvent`：`int mask`（`AE_NONE`、`AE_READABLE`、`AE_WRITABLE`、`AE_BARRIER` 的组合）、`aeFileProc *rfileProc`、`aeFileProc *wfileProc`、`void *clientData`。
- `struct aeFiredEvent`：`int fd`、`int mask`。
- `struct aeTimeEvent`：`long long id`、`long long when`（毫秒）、`aeTimeProc *timeProc`、`aeEventFinalizerProc *finalizerProc`、`void *clientData`、`aeTimeEvent *prev`、`aeTimeEvent *next`。

### 掩码与常量

在 `ae.h` 里：`AE_NONE`、`AE_READABLE`、`AE_WRITABLE`、`AE_BARRIER`；`AE_FILE_EVENTS`、`AE_TIME_EVENTS`、`AE_ALL_EVENTS`、`AE_DONT_WAIT`、`AE_CALL_BEFORE_SLEEP`、`AE_CALL_AFTER_SLEEP`；返回值 `AE_OK`、`AE_ERR`、`AE_NOMORE`。`aeMain` 每轮传给 `aeProcessEvents` 的 flags 是 `AE_ALL_EVENTS | AE_CALL_BEFORE_SLEEP | AE_CALL_AFTER_SLEEP`。

### 一个文件事件条目在内存里的样子

按套接字号索引的事件数组中，每一项都是一个固定大小的小结构，里面是四样东西：一个整型的掩码，说明这个套接字现在关心哪些事件（可读、可写、是否需要在分派时反转次序）；一个读回调函数指针；一个写回调函数指针；还有一个不透明的客户端数据指针，Redis 服务端注册时放的是客户端对象的地址。这个布局让「一个套接字上挂了什么」成为一个可以直接读写的值对象：登记一个事件就是置掩码、填回调、填数据；撤销就是清掉对应的掩码位与回调；分派时按掩码位选回调调用。

### 事件表与就绪表的关系

事件表按套接字号索引，长度固定为创建事件循环时给出的上限，之后可按需成倍增长但不越过上限；就绪表则是一个小一些的固定数组，由多路复用后端在每次轮询返回时把「这一次就绪的那些套接字及其事件类型」填写进去，并返回一个计数。分派循环只遍历就绪表的前计数项，用每项里的套接字号回事件表取条目，再用「就绪掩码和当前掩码的交集」决定到底调读回调还是写回调。由于就绪表只存这一次的临时结果，它的条目不需要任何指针或所有权，只是「号加掩码」两个整数。

### 时间事件链表

时间事件串在一条双向链表上，链表头存在事件循环里。每个节点记着：它的唯一编号、下一次触发的时间（毫秒）、触发时要调的时间回调、一个可选的析构回调、回调的客户端数据指针、以及前后链表指针。链表不按时间排序：新定时器总是插在头部，找最早到期时要把整条链表走一遍。服务于定时任务的节点会在每次触发后由回调返回「下一次要在多久之后」来更新自己的触发时间；回调返回一个特殊值表示不再需要这个定时器，节点就被删除。

## 机制是什么


`src/ae.c` 里的 ae 是 Redis 自带的事件驱动库，只认识两类事件：**文件事件**（按 fd 记录可读/可写掩码与回调指针）与**时间事件**（到期才触发的定时回调）。多路复用后端在编译期按性能顺序固定，`ae.c` 顶部的条件 include 链是 `HAVE_EVPORT` → `HAVE_EPOLL` → `HAVE_KQUEUE` → `HAVE_SELECT`，运行时不再探测。

服务端主循环是 `aeMain`：`while (!eventLoop->stop)` 死循环，每轮调用 `aeProcessEvents`，参数固定为 `AE_ALL_EVENTS | AE_CALL_BEFORE_SLEEP | AE_CALL_AFTER_SLEEP`——既处理文件事件也处理时间事件，并且每轮都触发睡前与睡后两个钩子。

注册侧只有两个入口：`aeCreateFileEvent` 按 fd 登记掩码与回调，`aeDeleteFileEvent` 摘掉某类事件。本页只讲注册、轮询与分派本身，不涉及客户端协议解析、命令语义与后台线程调度。

### 为什么 ae 用「按 fd 索引的数组」而不是哈希表

Redis 的 fd 是小整数且集中（从 0 开始分配，数量不超过 `setsize`），直接用 `events[fd]` 索引，取事件是 O(1)，不需要哈希；事件的掩码与两个回调指针在一起，一次访问就全拿到。代价是数组要按 `setsize` 预分配、并可能因 fd 变大而扩容（`aeCreateFileEvent` 里按 `max(旧长度×2, fd+1)` 增长，上限 `setsize`）。就绪事件列表 `fired` 也是一段定长数组，`aeApiPoll` 直接往里写就绪的 fd 与掩码。

## 怎么实现的


**注册。** `aeCreateFileEvent` 先检查 fd 是否超出 `setsize`，超出则置 `errno = ERANGE` 并返回 `AE_ERR`。若 fd 超出现有 `events`/`fired` 数组长度，就按「新长度取 `max(旧长度×2, fd+1)`、且不超过 `setsize`」扩容，新增槽位的掩码初始化为 `AE_NONE`。随后交给后端 `aeApiAddEvent`（epoll 下按该 fd 是否已有事件选 `EPOLL_CTL_ADD` 或 `EPOLL_CTL_MOD`，并把旧掩码合并进本次请求），再把回调按位写进 `fe->rfileProc` / `fe->wfileProc`，最后抬高 `maxfd`。

`aeDeleteFileEvent` 在 fd 越界、或该槽位本来就是 `AE_NONE` 时直接返回；若待删掩码含 `AE_WRITABLE`，源码会顺带把 `AE_BARRIER` 一并清掉（注释写明：移除可写时总要移除 barrier）。删完若这个 fd 恰是 `maxfd` 且掩码归零，就向前回扫找到下一个仍有事件的 fd 作为新的 `maxfd`。

**一轮循环。** `aeProcessEvents` 的 flags 决定这一轮做什么：`AE_FILE_EVENTS` 处理文件事件、`AE_TIME_EVENTS` 处理时间事件、`AE_DONT_WAIT` 不阻塞、`AE_CALL_BEFORE_SLEEP` 与 `AE_CALL_AFTER_SLEEP` 决定是否调钩子；两个事件标记都没给时函数立刻返回 0。真正进入阻塞等待的条件是「有 fd 被注册（`maxfd != -1`）」或「要处理时间事件且不要求立即返回」。

超时这样定：参数 flags 或 `eventLoop->flags` 带 `AE_DONT_WAIT` 就用零超时；否则若要处理时间事件，用 `usUntilEarliestTimer` 算出离最近到期定时器还有多久作为超时；两者都不满足则给后端传 `NULL`，即无限等待。源码注释专门解释了「即使没有文件事件要处理，只要还要处理时间事件也照样要调 `aeApiPoll`」——好让线程睡到下一个真正的期限，而不是空转轮询。`beforesleep` 钩子在计算超时**之前**调用，注释指出 `eventLoop->flags` 可能在钩子里被改掉，因此必须在它之后再判断 `AE_DONT_WAIT`，而参数 flags 优先级最高：参数一旦带 `AE_DONT_WAIT`，`eventLoop->flags` 设成什么都忽略。

`aeApiPoll` 返回后，若本轮不要文件事件就把事件数清零；随后调 `aftersleep` 钩子，再进入分派循环。

**分派。** 每个就绪事件按 fd 取回 `fe`，再用 `fe->mask & mask &` 过滤一次——前一个回调可能已经摘掉了这次触发的事件。默认先调可读再调可写，注释给的理由是：这样有机会在处理完查询后立刻把回复发出去。若 `fe->mask` 带 `AE_BARRIER` 则反转成先可写后可读，注释给的理由是让应用能在 `beforeSleep` 里先把东西落盘再回客户端。可读与可写回调是同一个函数指针时只调用一次。需要点明的是，Redis 自身注册文件事件时并未设置 `AE_BARRIER`（模块 API 的 `eventLoopToAeMask` 只映射可读/可写），所以这条反转分支在服务端当前是未被触发的。

**时间事件。** 时间事件在本轮所有文件事件回调**之后**才处理（`processTimeEvents`）。定时器回调的返回值决定下一次到期时间，返回 `AE_NOMORE` 则该定时器被删除。

**`aeWait`。** 这是给「同步等一个 fd」用的旁路接口：不走事件循环，直接用 `poll(2)` 等一个 fd 可读或可写并返回掩码，其中 `POLLERR` 与 `POLLHUP` 都被算作可写。Redis 服务端自己不用它，调用方在 `src/socket.c`（等可写）、`src/asyncio.c`、`src/redis-cli.c` 等处。

### `aeProcessEvents` 的超时计算顺序

源码里先检查 `flags & (AE_FILE_EVENTS|AE_TIME_EVENTS)` 是否为空（空则 `return 0`）。然后确定 `tvp`：若 `flags & AE_DONT_WAIT` 或 `eventLoop->flags & AE_DONT_WAIT`，`tvp.tv_sec = tvp.tv_usec = 0`；否则若 `flags & AE_TIME_EVENTS`，`tvp.tv_usec = usUntilEarliestTimer(eventLoop)` 并设 `tvp.tv_sec = 0`（微秒数可大于一百万，这里直接放 `tv_usec` 由后端处理）；否则 `tvp = NULL`（无限等待）。随后若 `flags & AE_CALL_BEFORE_SLEEP` 调 `eventLoop->beforesleep(eventLoop)`——它必须在算超时**之后**才生效吗？实际上源码先调 `beforesleep`，再判断 `AE_DONT_WAIT`（因为钩子可能修改 `eventLoop->flags`）。接着 `numevents = aeApiPoll(eventLoop, tvp)`，`if (flags & AE_CALL_AFTER_SLEEP) eventLoop->aftersleep(eventLoop)`，然后当 `flags & AE_FILE_EVENTS` 时分派 `fired` 数组，最后 `if (flags & AE_TIME_EVENTS && !(flags & AE_DONT_WAIT))` 调 `processTimeEvents(eventLoop)`。

## 一次操作里数据怎么变


### 一个客户端套接字从登记到被分派

1. 客户端连上之后，服务端 `accept` 得到 `fd`，调用 `aeCreateFileEvent(eventLoop, fd, AE_READABLE, readQueryFromClient, c)`：若 `fd >= setsize` 返回 `AE_ERR`；否则交给 `aeApiAddEvent` 把该 fd 加入后端的监听集合，填上 `fe->rfileProc = readQueryFromClient`、`fe->clientData = c`，并可能抬高 `maxfd`。
2. 主循环进入 `aeProcessEvents`：`maxfd != -1` 所以要阻塞；因为要处理时间事件，用 `usUntilEarliestTimer` 算出距最近定时器到期的微秒数作为 `tvp`；调 `beforesleep` 钩子；`aeApiPoll` 睡到有 fd 就绪或超时。`aeApiPoll` 返回时把就绪的 fd 与事件掩码写进 `eventLoop->fired[0..n-1]` 并返回 `n`。
3. 若 `n > 0`，调 `aftersleep` 钩子；进入分派循环：对每个 `fired[j]`，若 `fired[j].mask & fe->mask` 含 `AE_READABLE`，调 `fe->rfileProc(eventLoop, fd, fe->clientData, mask)`——这里就是 `readQueryFromClient`，它把命令读进查询缓冲。
4. 回调里处理完命令后可能想回写，于是给这个 fd 注册 `AE_WRITABLE`（或已经注册）；`aeApiAddEvent` 修改后端监听掩码。下一轮（或在同一轮若已就绪）写回调被调用，把回复发出。
5. 若客户端关闭，`readQueryFromClient` 返回后由上层调 `aeDeleteFileEvent(eventLoop, fd, AE_READABLE|AE_WRITABLE)`：清掉掩码与回调、从后端删除；若 `fd == maxfd` 则回扫找新的 `maxfd`；最后 `close(fd)`。

### 定时器在每轮里的变化

假设服务端注册了一个每若干毫秒跑一次的定时任务（比如服务端的周期函数）。它被创建时在时间事件链表的头部插入一个节点，记下第一次到期的时间并拿到自己的编号。以后每一轮轮询前，事件循环遍历链表取最小的到期时间，据此算出本轮最多能睡多久：如果最近一次到期就在十毫秒后，就睡最多十毫秒；如果期间有客户端数据到达，后端会提前醒来，本轮先处理这些文件事件。处理完文件事件后，事件循环再看链表里有哪些节点的到期时间不晚于现在：若周期函数的回调返回「再过一百毫秒」，它的到期时间就被改成当前时间加一百毫秒；若返回的是「不再继续」，这个节点就从链表中摘下并调用其析构回调然后释放。于是定时任务在没有任何连接活动时也能按节拍运行，而轮询的阻塞时间总是由最近的到期时间兜住。

## 边界与常见误解

1. **「ae 只处理文件事件」——不。** 它有两类事件：文件事件（按 fd 就绪的读写）与时间事件（定时器到期）；时间事件由一条无序链表 `timeEventHead` 组织，在所有文件事件之后处理。
2. **「多路复用后端在运行时选择」——不是。** 后端是编译期按 `HAVE_EVPORT`、`HAVE_EPOLL`、`HAVE_KQUEUE`、`HAVE_SELECT` 的先后顺序条件编入的，运行时不再探测。
3. **「没有文件事件就不能阻塞等待」——可以。** 即使 `maxfd == -1`，只要还要处理时间事件且没有要求 `AE_DONT_WAIT`，仍会调 `aeApiPoll` 让线程睡到下一个到期时间（超时由最近定时器决定）。
4. **「回调里删掉了自己的事件仍会被调用」——有保护。** 分派时用 `mask & fe->mask` 再过滤一次，前一个回调删掉的事件对应的本次触发会被跳过；同一 `callbacks` 指针可读可写时可只调用一次。
5. **「默认先写后读」——默认先读后写。** 只有 `fe->mask` 带 `AE_BARRIER` 时才反转成先写后读；Redis 自身注册文件事件并不设 `AE_BARRIER`（模块 API 的 `eventLoopToAeMask` 只映射可读/可写），所以该反转分支当前不被触发。
6. **「每个 IO 线程各自有事件循环所以并发安全由它保证」——不是。** 所有文件事件回调在主线程上串行执行才是「命令处理不需要锁」的原因；IO 线程有自己的 `aeEventLoop`，但它们只负责读/写套接字，不执行命令。

## 关键取舍


**源码事实：** 所有文件事件回调在同一条线程上串行执行，命令处理天然不需要锁。**源码事实：** 时间事件是一条无序链表，找最近到期的定时器是 O(N)——`usUntilEarliestTimer` 的注释写明「Redis 目前不需要优化」，并列出有序插入与改用跳表两种可选方案。**源码事实：** 后端在编译期固定，运行时不再探测可用接口。

**架构推论：** 把「注册与分派」和「每轮前后该做什么」拆成 `beforeSleep`/`aftersleep` 两个钩子，是让 ae 库保持业务无关的关键——IO 线程各自持有一个 `aeEventLoop` 并注册了自己的钩子（`src/iothread.c`），同一套库被复用到多线程场景。**架构推论：** 超时由「最近到期定时器」而非固定轮询间隔决定，使空闲时事件循环能睡满；代价是每轮都要遍历一次定时器链表。**架构推论：** 若改成多线程各自跑事件循环，命令执行的串行性就没了——这正是 Redis 选择单线程主循环、只让 I/O 线程做读写的原因。

### 单线程事件循环的取舍

所有文件事件回调在主线程串行执行，使命令处理不必加锁，数据结构可以放心用非线程安全的实现（大部分 Redis 内部结构都是如此）；代价是单个回调如果执行太久（如同步的慢命令或大范围腾退），整个事件循环会被阻塞。Redis 把耗时操作移到后台线程（`bio`）或异步处理，并限制单次处理的数据量，以尽量缩短回调占用事件循环的时间——这属于上层责任，不是 ae 的职责。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/ae.c` | `aeMain` | 单线程主循环，反复调用 `aeProcessEvents` |
| `src/ae.c` | `aeProcessEvents` | 一轮的事件处理：算超时、跑钩子、分派文件事件、跑时间事件 |
| `src/ae.c` | `aeWait` | 旁路接口，用 `poll` 同步等单个 fd |
| `src/ae.c` | `aeCreateFileEvent` | 注册文件事件，必要时扩容事件数组 |
| `src/ae.c` | `aeDeleteFileEvent` | 摘除文件事件并维护 `maxfd` |

### 符号与文件对应

- `src/ae.c`：`aeMain`、`aeProcessEvents`、`aeWait`、`aeCreateEventLoop`、`aeDeleteEventLoop`、`aeResizeSetSize`、`aeStop`、`aeCreateFileEvent`、`aeDeleteFileEvent`、`aeGetFileClientData`、`aeGetFileEvents`、`aeCreateTimeEvent`、`aeDeleteTimeEvent`、`aeSetBeforeSleepProc`、`aeSetAfterSleepProc`、`usUntilEarliestTimer`、`processTimeEvents`。
- `src/ae.h`：`aeEventLoop`、`aeFileEvent`、`aeFiredEvent`、`aeTimeEvent` 的 `typedef`，掩码与 flags 常量，`aeFileProc`/`aeTimeProc` 等函数指针类型。
- `src/ae_epoll.c`（以及 `ae_kqueue.c`、`ae_evport.c`、`ae_select.c`）：`aeApiCreate`、`aeApiResize`、`aeApiFree`、`aeApiAddEvent`、`aeApiDelEvent`、`aeApiPoll`、`aeApiName` 的后端实现。
- `src/server.c`：`aeMain` 的调用点、`beforesleep`/`aftersleep` 钩子、`aeSetBeforeSleepProc` 的调用。

## 参考



- [Redis 源码：ae.c](https://github.com/redis/redis/blob/unstable/src/ae.c)
- [Redis 源码：ae_epoll.c](https://github.com/redis/redis/blob/unstable/src/ae_epoll.c)
- [epoll(7) 手册页](https://man7.org/linux/man-pages/man7/epoll.7.html)
- [Redis 文档：诊断延迟问题](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)

- [Redis 源码：src/ae.c（事件循环实现）](https://github.com/redis/redis/blob/unstable/src/ae.c)
- [Redis 源码：src/ae.h（事件循环接口与常量）](https://github.com/redis/redis/blob/unstable/src/ae.h)
- [Redis 文档：事件驱动库与 io 模型](https://redis.io/docs/latest/operate/oss_and_stack/management/config/)

- [Redis 源码：src/ae.c（事件循环实现）](https://github.com/redis/redis/blob/unstable/src/ae.c)
- [Redis 源码：src/ae.h（事件循环接口与常量）](https://github.com/redis/redis/blob/unstable/src/ae.h)
- [Redis 事件库说明（README 中对事件循环与后端选择的描述）](https://github.com/redis/redis/blob/unstable/README.md)

## 与主核 / AI 的关系

ae 的「注册—等待—分派」三段式可以作为主核 I/O 与后台任务层的事件循环参照，但主核是多写者引擎，Redis 的单线程串行保证不能照搬：主核必须自行定义回调之间的互斥与可见性边界。AI 推理请求在事件循环里只是一次可读事件，回调耗时被拉长时暴露的是事件循环延迟问题，Redis 靠把读写下放给 I/O 线程来缓解，主核若引入长耗时回调需要同类的分层。
