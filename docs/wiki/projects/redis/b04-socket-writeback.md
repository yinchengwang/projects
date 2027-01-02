---
project: redis
feature: socket-writeback
page_type: feature
schema_version: 2
refs:
  - path: src/networking.c
    symbols: [writeToClient, sendReplyToClient]
---

# 回复写回 socket

<figure class="wiki-viz" data-viz="redis-b04-socket-writeback" data-kind="flow-chart" data-title="# 回复写回 socket"></figure>

## 一句话职责

把客户端输出缓冲里的字节真正送进 socket：处理部分写、按需注册或注销可写事件、以及写失败后把客户端断开。

## 先讲个场景

一条 `GET` 命令产生了回复，字节已经被 `addReply*` 写进客户端的两级输出缓冲（16 KB 的静态缓冲 `c->buf` 加回复链表 `c->reply`）。这些字节怎么到达套接字？Redis 有两条路径。

第一条是事件驱动的：为这个套接字注册一个「可写」事件回调 `sendReplyToClient`；当 ae 事件循环由多路复用后端得知该 fd 可写时，就调用它——它只有两行：从连接的私有数据里取出 `client *c`，调 `writeToClient(c, 1)`。第二条是主动冲刷：在主线程即将进入睡眠之前，`beforeSleep` 会调 `handleClientsWithPendingWrites`，它把待写队列（`server.clients_pending_write`）里可能刚从命令执行里产生回复的客户端取出来，当场调 `writeToClient(c, 0)` 试着写一次；一次写完就完了，没必要再装写事件等下一轮。

两条路径最终都走到同一个 `writeToClient`，参数 `handler_installed` 说明「可写事件处理器此刻是否已经挂在连接上」：在事件回调里是已经装了（1），在主动冲刷里是还没装（0）。这个区别很重要，因为写完以后要把写 handler 摘掉，而 `aeDeleteFileEvent` 不是线程安全的——在 IO 线程里调用时只能传 0，避免线程里动事件循环的注册表。

## 数据结构长什么样


### 写回路径涉及的状态

写回不引入新的数据结构，它操作的是已有的客户端状态：`client` 上的 `buf`（静态缓冲）与 `bufpos`/`sentlen`（已写与已发送的字节数）、`reply`（回复链表，写时从链表头逐块消费）、副本的 `ref_repl_buf_node`（对复制积压缓冲块的引用）、`net_output_bytes` 与 `lastinteraction`、`io_flags`（`CLIENT_IO_WRITE_ENABLED` 是否允许写）、`running_tid`（当前在哪个线程运行）。服务器侧：`server.clients_pending_write`（待写队列）、`IOThreads[...]`（IO 线程结构，含 `io_writes_processed` 原子计数）、`server.stat_net_output_bytes` 与 `stat_net_repl_output_bytes`、`server.repl_last_flush_offset`。

### 公平性常量 `NET_MAX_WRITES_PER_EVENT`

`src/server.h` 里定义单次事件最多为一个普通客户端写多少字节（`NET_MAX_WRITES_PER_EVENT`，常见取值 64 KB）。`writeToClient` 的非副本循环每写出一段就检查：只要累计写出的字节超过这个上限、没有超过 `maxmemory`（或者 maxmemory 为 0）、并且这个客户端是普通客户端（不带 `CLIENT_SLAVE`），就提前 `break`，把机会让给别的客户端。副本、MONITOR/槽迁移客户端不受此限。

### 连接状态与错误

写失败（`nwritten == -1`）时用 `connGetState(c->conn)` 判断；非 `CONN_STATE_CONNECTED` 则记一条 verbose 日志并通常 `freeClientAsync(c)` 返回错误。但若断开的是正在应用缓冲命令的主节点连接（`c == server.master` 且 `repl_main_ch_state & REPL_MAIN_CH_STREAMING_BUF`），则只摘掉读写 handler 并置 `REPL_MAIN_CH_CLOSE_ASAP`，保留到缓冲命令应用完再关。

### 三个相关的注册动作

- `putClientInPendingWriteQueue(c)`：把客户端挂入待写队列（不装写 handler）。
- `installClientWriteHandler(c)`：调用 `connSetWriteHandlerWithBarrier(c->conn, sendReplyToClient, ae_barrier)` 装可写回调；`ae_barrier` 在 `aof_state == AOF_ON && aof_fsync == AOF_FSYNC_ALWAYS` 时为 1（同一轮先写后读，留出 beforeSleep 做 fsync 的机会）。
- `sendReplyToClient(connection *conn)`：`connGetPrivateData(conn)` 取 `client`，`writeToClient(c, 1)`。

### 待写队列与客户端上的挂接点

「待写队列」是服务端全局的一条链表 `server.clients_pending_write`；客户端结构体里嵌着一个链表节点（以及是否已在队列里的标志位 `CLIENT_PENDING_WRITE`）。`putClientInPendingWriteQueue` 只在客户端还没有待发数据时才把它挂进去：已经有待发回复说明写 handler 已经装好或者它已经在队列里，不需要重复挂。挂进队列后，客户端在 `handleClientsWithPendingWrites` 遍历时被摘出并清掉标志；若此时写不完，才给它装上可写事件回调。也就是说队列的成员资格是「此刻需要主动试写一次」的标记，而不是「还有数据没写完」的持久状态。

### 写 handler 以什么形式挂在连接上

写事件不是由一个独立的队列对象保存，而是直接注册在连接对象所归属的事件循环上：`connSetWriteHandlerWithBarrier(c->conn, sendReplyToClient, ae_barrier)` 对真实套接字最终落到 `aeCreateFileEvent(eventLoop, fd, AE_WRITABLE, sendReplyToClient, conn)`，在事件数组该 fd 的槽位里填上写回调指针（以及可选的 barrier 标志）。因此取消写事件就是 `connSetWriteHandler(c->conn, NULL)`，它把该槽位的写回调清空。事件循环按 fd 分派，正是「可写事件烧掉 fd」这句话的由来：遍历所有就绪 fd 一遍，每个写回调只会被调一次，它若写不完只能重新注册，等下一次就绪再来；若写完了，回调自己被卸掉，不会再烧第二次。`ae_barrier` 打开时，同一个 fd 上可读与可写同时就绪会先处理写再处理读（详见事件循环那一页）。

## 机制是什么


Redis 有**两条**写回路径：

1. **事件驱动**：`sendReplyToClient` 是注册在 socket 上的可写事件回调，由 ae 事件循环在 fd 可写时触发。
2. **主动冲刷**：`beforeSleep` 里的 `handleClientsWithPendingWrites` 遍历「待写队列」，直接调 `writeToClient`，能一次写完就不必再等一轮事件循环。

两条路径最终都汇到同一个函数 `writeToClient(client *c, int handler_installed)`。`handler_installed` 参数的含义是「可写事件处理器当前是否已装在连接上」：事件回调里传 1，其它地方传 0。这个区分不是可有可无的——源码注释写明 `aeDeleteFileEvent()` **不是线程安全的**，而 `writeToClient` 会在 I/O 线程里被调用，所以线程里必须传 0。

本页只讲写回本身。回复怎么编码进缓冲是 b02，缓冲越界了怎么判是 b03。

### 为什么要「主动冲刷 + 事件驱动」两条路径

只靠事件驱动意味着：客户端产生回复后，要等下一轮多路复用报告这个套接字可写（写事件可能需要注册、返回、再分派）才能把字节送出去——一条 `PING` 的回复平白多出一次事件循环的延迟。主动冲刷利用 `beforeSleep` 这个已有的钩子：在睡之前把所有刚有回复的客户端试着写一遍，绝大多数小回复当场就写完了。只有一次写不完（套接字发送缓冲满）的客户端才需要装一个写事件回调，让事件循环在套接字再次可写时唤醒它继续写。代价是每次睡前的固定开销与偶尔的重复写尝试（写不进去立即返回）。

## 怎么实现的


**`sendReplyToClient`。** 只有两行：从 `connGetPrivateData(conn)` 取出客户端指针，调 `writeToClient(c, 1)`。这个私有数据指针正是在 `createClient` 里用 `connSetPrivateData(conn, c)` 挂上的。

**`writeToClient` 的骨架。**

```c
int writeToClient(client *c, int handler_installed) {
    if (!(c->io_flags & CLIENT_IO_WRITE_ENABLED)) return C_OK;
    atomicIncr(IOThreads[c->running_tid].io_writes_processed, 1);
    ...
```

`CLIENT_IO_WRITE_ENABLED` 是 I/O 线程层面的写开关，关掉就直接返回。随后给本线程的 `io_writes_processed` 计数加一。

**两条分支。** `clientTypeIsSlave(c)` 为真走副本分支：

```c
while(_clientHasPendingRepliesSlave(c)) {
    int ret = _writeToClientSlave(c, &nwritten);
    if (ret == C_ERR) break;
    totwritten += nwritten;
}
atomicIncr(server.stat_net_repl_output_bytes, totwritten);
```

源码注释给出理由：**副本客户端要尽量多发**，否则在高速流量下复制缓冲会无限增长。所以副本不受下面的单次写出上限约束。

非副本分支：

```c
const int is_normal_client = !(c->flags & CLIENT_SLAVE);
while (_clientHasPendingRepliesNonSlave(c)) {
    int ret = _writeToClientNonSlave(c, &nwritten);
    if (ret == C_ERR) break;
    totwritten += nwritten;
    if (totwritten > NET_MAX_WRITES_PER_EVENT &&
        (server.maxmemory == 0 ||
        zmalloc_used_memory() < server.maxmemory) &&
        is_normal_client) break;
}
atomicIncr(server.stat_net_output_bytes, totwritten);
```

这一段有三重与条件，每一条都有出处：

- `NET_MAX_WRITES_PER_EVENT`（`src/server.h` 定义为 `1024*64`，即 64KB）。注释解释：单线程服务端一次事件里最多写这么多是个好主意，这样即使来一个「极快链路上不断发来的巨大请求」（注释举例是对回环接口执行 `KEYS *`），也能匀出时间去服务别的客户端。
- **超 maxmemory 时忽略这个上限**，注释写得很直接：「然而如果我们超过了 maxmemory 限制，我们就不理会这一点，尽力把能送的数据都送出去」。
- `is_normal_client` 的判定是 `!(c->flags & CLIENT_SLAVE)`。注释点明：能走到这个分支但仍带 `CLIENT_SLAVE` 标志的，是 MONITOR 或槽位迁移客户端——它们被打上了副本标志，但对外按普通客户端暴露。

**部分写怎么记。** `c->sentlen` 是已写出的字节数，`c->bufpos` 是静态缓冲里的有效字节数。`_writeToClientNonSlave` 的分支：

- `c->reply` 链表非空 → 走 `_writevToClient`。注释：回复列表非空时用 writev 能省下系统调用和 TCP 包。
- 否则 `c->bufpos > 0`：若 `c->buf_encoded`（编码缓冲）也走 writev，因为里面装的是 bulk string 引用，需要拆成多段；否则直接 `connWrite(c->conn, c->buf + c->sentlen, c->bufpos - c->sentlen)`，写完累加 `c->sentlen`；整个缓冲写完就把 `c->bufpos` 与 `c->sentlen` 双双清零。

**`_writevToClient` 的组装。** `iovmax = min(IOV_MAX, c->conn->iovcnt)`，`struct iovec iov[iovmax]` 放在栈上。先把静态缓冲挂上去（普通缓冲直接挂；编码缓冲要走 `processEncodedBufferForWrite` 逐段拆开），再遍历回复链表把每个非空 `clientReplyBlock` 挂上去。停止条件由 `replyIOVReachLimit` 判定：iovec 槽位用满，或累计字节数达到 `NET_MAX_WRITES_PER_EVENT`。写调用是 `connWritev(c->conn, iov, reply_iov.iovcnt)`；返回字节数后按剩余量定位「还有数据的那一个节点」，把它前面的节点都释放掉。

**副本的写回。** `_writeToClientSlave` 在主线程上从 `server.repl_buffer_blocks` 里按 `c->ref_repl_buf_node` / `c->ref_block_pos` 逐块发：当前块还有剩余就 `connWrite`，发完一块则该块 `refcount--`、下一块 `refcount++`、指针前移，并调 `incrementalTrimReplicationBacklog(REPL_BACKLOG_TRIM_BLOCKS_PER_CALL)` 顺带裁剪复制积压。在 I/O 线程上则走 `_writeToClientSlaveInIOThread`：它受 `c->io_bound_repl_node` / `c->io_bound_block_pos` 这条边界约束（注释：IO 线程不能发出超过边界的数据），并且在「副本已追平当前可用数据」时会强制 flush 压缩器里缓存的数据——注释解释：持续负载下副本很难在两次写之间追平，压缩器会把数据攒在当前帧里，不强制 flush 就要等 `repl-compression-max-latency` 到期才能送达。

**写失败的处置。** `if (nwritten == -1)` 且 `connGetState(c->conn) != CONN_STATE_CONNECTED`：

```c
serverLog(LL_VERBOSE, "Error writing to client: %s", connGetLastError(c->conn));
if (c->running_tid == IOTHREAD_MAIN_THREAD_ID &&
    c == server.master &&
    (server.repl_main_ch_state & REPL_MAIN_CH_STREAMING_BUF))
{
    connSetWriteHandler(c->conn, NULL);
    connSetReadHandler(c->conn, NULL);
    server.repl_main_ch_state |= REPL_MAIN_CH_CLOSE_ASAP;
} else {
    freeClientAsync(c);
}
return C_ERR;
```

注释解释了这个特判：全量同步期间副本正在应用已缓冲的命令时，ACK 写**可能**失败；现在就关掉它会丢掉已收到的命令，副本只能从更老的 offset 重新 PSYNC——如果那段历史已经从主库的 backlog 里消失，就得再来一次全量同步。因此这里只是摘掉读写回调并置 `REPL_MAIN_CH_CLOSE_ASAP`，注释说等缓冲应用结束后 `rdbChannelStreamReplDataToDb()` 会调 `freeClient` 关连接、缓存已应用的 offset 并重连发起 PSYNC。

**写成功后的收尾。** `totwritten > 0` 时更新 `c->lastinteraction = server.unixtime`，但 `CLIENT_MASTER` 除外——注释解释：主库连接总是发 REPLCONF ACK 命令，那只是填 socket 输出缓冲、耗点时间而已，不算一次交互；超时判定只依赖收到的数据或 ping。

`!clientHasPendingReplies(c)`（缓冲已空）时做四件事：

1. `c->sentlen = 0`。
2. 若 `handler_installed` 则 `connSetWriteHandler(c->conn, NULL)` 注销可写事件。注释再次强调：`writeToClient` 会被线程调用，而 `aeDeleteFileEvent()` 不线程安全，所以线程里调用时 `handler_installed` 必须是 0。
3. 若带 `CLIENT_CLOSE_AFTER_REPLY` 标志则 `freeClientAsync(c)` 并返回 `C_ERR`——把整条回复写完后才关连接。
4. 在主线程上 `tryUnlinkClientFromPendingRefReply(c, 1)`；副本客户端若在 I/O 线程上且没有待读的 ACK，则 `enqueuePendingClientsToMainThread(c, 0)` 交回主线程（注释：这样它能尽快拿到新的复制数据；但若还有待读 ACK 就仍留在 I/O 线程）。

最后若在主线程则 `updateClientMemUsageAndBucket(c)` 更新内存占用（注释：因为这不是线程安全的，所以有条件地做）。

**主动冲刷路径 `handleClientsWithPendingWrites`。** 这个函数在 `beforeSleep` 里被调用（见 a02）。它的注释说明了存在的理由：希望「在重新进入事件循环之前就能直接把回复写进客户端的 socket，省掉一次装可写事件的系统调用」。循环体：

- 跳过在 I/O 线程上的副本客户端（注释：由 `putReplicasInPendingClientsToIOThreads` 处理）。
- 清掉 `CLIENT_PENDING_WRITE` 标志并从 `server.clients_pending_write` 摘除。
- 跳过带 `CLIENT_PROTECTED` 的客户端（注释：不要做任何可能触发写错误或重建 handler 的事）。
- 跳过带 `CLIENT_CLOSE_ASAP` 的客户端（本来就要关）。
- 有 I/O 线程且客户端在主线程上、且不是 `CLIENT_CLOSE_AFTER_REPLY`、且 `isClientMustHandledByMainThread(c)` 为假时，`assignClientToIOThread(c)` 交给 I/O 线程。
- 否则 `writeToClient(c, 0)`。写完若仍有数据没发完，`installClientWriteHandler(c)` 装上可写事件，等下一轮事件循环继续。

**`putClientInPendingWriteQueue` 与 `installClientWriteHandler`。** 前者只打标志并把客户端挂到 `server.clients_pending_write` 链表头，**不**装可写事件——它的注释说得很清楚：这样在重新进入事件循环之前可以试着直接写 socket，只有在一次写不完时才真正装 handler。它还对副本做了状态检查（`replstate` 必须是 `REPL_STATE_NONE`、`SLAVE_STATE_SEND_BULK_AND_STREAM`，或 `SLAVE_STATE_ONLINE` 且没有 `repl_start_cmd_stream_on_ack`）。

后者用 `connSetWriteHandlerWithBarrier(c->conn, sendReplyToClient, ae_barrier)`。注释解释了 barrier 的用途：当 `server.aof_state == AOF_ON && server.aof_fsync == AOF_FSYNC_ALWAYS` 时置 barrier=1，**保证同一个 fd 不会在同一轮事件循环里既被读又被写**——这样就能在处理查询的中间、在把回复交给客户端之前，先调 `beforeSleep` 做真正的 AOF fsync。

### 副本与非副本的两套写出函数

`writeToClient` 先分叉：`clientTypeIsSlave(c)` 为真则循环 `_clientHasPendingRepliesSlave(c)` 并调 `_writeToClientSlave(c, &nwritten)`；否则循环 `_clientHasPendingRepliesNonSlave(c)` 并调 `_writeToClientNonSlave(c, &nwritten)`，每次成功后累加 `totwritten` 并检查 `if (totwritten > NET_MAX_WRITES_PER_EVENT && (server.maxmemory == 0 || zmalloc_used_memory() < server.maxmemory) && is_normal_client) break;`。两条循环结束后分别 `atomicIncr(server.stat_net_repl_output_bytes, totwritten)` 与 `atomicIncr(server.stat_net_output_bytes, totwritten)`。非副本的写出路径就是 `connWrite(c->conn, ...)` 写 `c->buf` 的剩余和 `c->reply` 链表块。

## 一次操作里数据怎么变



### 一次大回复的写出

客户端执行 `GET` 得到一个大值，回复内容进入 `c->reply` 链表（超过 16 KB 静态缓冲的部分）。`_prepareClientToWrite` 里没有待发回复，于是 `putClientInPendingWriteQueue(c)` 把它挂进 `server.clients_pending_write`。命令返回，事件循环来到 `beforesleep`，`handleClientsWithPendingWrites` 遍历队列：摘出该客户端、清 `CLIENT_PENDING_WRITE`，不是副本、不保护、不带 `CLIENT_CLOSE_ASAP`，于是调 `writeToClient(c, 0)`。

`writeToClient` 走非副本分支：循环 `_writeToClientNonSlave(c, &nwritten)`——先写静态缓冲剩余，再按链表顺序写块，每块通过 `connWrite` 写入 socket；如果写出的总量超过 `NET_MAX_WRITES_PER_EVENT` 且是普通客户端，就 `break`。若此时仍有待发，`handleClientsWithPendingWrites` 调 `installClientWriteHandler(c)` 给它注册可写回调 `sendReplyToClient`。下一轮事件循环里 fd 可写时，`sendReplyToClient` → `writeToClient(c, 1)` 继续写；直到 `clientHasPendingReplies(c)` 为假：`c->sentlen = 0`，`connSetWriteHandler(c->conn, NULL)` 卸掉写 handler，链表里的块在写出时已被逐个删除释放。写完后 `c->net_output_bytes` 增加、`c->lastinteraction` 更新（除非该客户端是主节点）。

### 一个有界输出缓冲客户端的两轮写回

再设一个场景：普通客户端的硬上限很小（比如 1 MB），它执行 `GET` 一个大值得到约 1.5 MB 的回复。命令结束时，`putClientInPendingWriteQueue` 把它挂进待写队列。睡前冲刷的 `handleClientsWithPendingWrites` 取出它，调用 `writeToClient(c, 0)`：静态缓冲 16 KB 先被写出，接着回复链表的块按顺序逐块写出；每写出一块、链表节点被摘掉释放，`reply_bytes` 随之减少，输出缓冲的逻辑大小也跟着下降。但因为回复总量超过 1 MB 的硬上限，触发点在追加阶段——输出缓冲上限的那个检查在写入一段负载之后发现越界，立刻把客户端标上尽快关闭并入队。于是到了写回这一轮，它要么已经在「尽快关闭」标记下（睡前冲刷会跳过它），要么在 `writeToClient` 写完最后一段后因为带 `CLIENT_CLOSE_AFTER_REPLY` 之类标记而被 `freeClientAsync(c)`。统计上 `c->net_output_bytes` 累加已写字节数；全部写完时 `c->sentlen = 0`，写 handler 被卸掉。

### 主循环在事件循环之间转一圈

回到主循环。`beforeSleep` 冲刷完待写队列，回到 ae 的阻塞等待；多路复用报告某 fd 可读可写后，`aeProcessEvents` 先分派文件事件。写已注册的客户端在 fd 可写那一条上被调到 `sendReplyToClient(conn)`：它从连接私有数据取回客户端，`writeToClient(c, 1)` 继续写剩余字节。若写完后仍有余量，`sendReplyToClient` 返回，事件循环继续处理其它就绪 fd；若写完了，写 handler 已经被卸掉，这个 fd 此后只以可读事件存在。结束时 `server.repl_last_flush_offset` 被设为当前的主节点复制偏移，供复制相关逻辑判断这一轮是否真的冲刷过。

## 边界与常见误解


1. **「回复只在可写事件触发时才写出去」——不是。** `beforeSleep` 会先调 `handleClientsWithPendingWrites` 主动 `writeToClient(c, 0)`；一次能写完就不必装写 handler。
2. **「两条路径各自一套写逻辑」——不是。** 二者都汇到 `writeToClient`，差别只在 `handler_installed` 参数与调用时刻。
3. **「事件回调里与主动冲刷里一样对待写 handler」——不一样。** 事件回调传 `1`（handler 已装，写完后可以 `connSetWriteHandler(c->conn, NULL)`）；主动冲刷传 `0`。「aeDeleteFileEvent 不是线程安全的」，在 IO 线程里必须传 0。
4. **「副本与普通客户端写回一样」——不同。** 副本用共享的复制积压缓冲，尽量多写（不受 `NET_MAX_WRITES_PER_EVENT` 限制）；普通客户端一次事件写出超过它且有 maxmemory 余量时就 `break`，让其他客户端有机会。
5. **「写失败一定立刻释放」——不是。** 用 `freeClientAsync` 异步释放；主节点连接在应用缓冲命令期间更是只摘 handler、延后到应用完再关。
6. **「写完不会动写 handler」——会动。** 待发回复全部写完且 `handler_installed` 为真时调 `connSetWriteHandler(c->conn, NULL)` 卸掉写 handler；`CLIENT_CLOSE_AFTER_REPLY` 则写完后 `freeClientAsync(c)`。

7. **「`writeToClient` 返回 `C_OK` 就表示回复已全部发出」——不一定。** 只要这一轮调用没有遇到写错误就返回 `C_OK`；普通客户端受 `NET_MAX_WRITES_PER_EVENT` 限制中途 `break` 时，返回的仍是 `C_OK`，剩余字节留在缓冲里等待写 handler 被再次触发。
8. **「`writeToClient` 里写 handler 卸不卸、何时卸，对所有调用都一样」——依赖 `handler_installed`。** 主动冲刷传 0，即便此刻全部写完也不在这里调 `connSetWriteHandler(..., NULL)`；写 handler 的摘除只发生在事件回调（传 1）那一侧。

## 关键取舍


**源码事实：** 每次事件最多写 64KB（`NET_MAX_WRITES_PER_EVENT`），但已超 maxmemory 时忽略该上限；副本客户端完全不受该上限约束。**源码事实：** `handler_installed` 参数区分事件回调与线程调用，因为 `aeDeleteFileEvent` 非线程安全。**源码事实：** 写失败一律异步关闭，但全量同步缓冲期的主库连接走特判：摘掉读写回调 + 置 `REPL_MAIN_CH_CLOSE_ASAP`，延后到缓冲应用结束再关。**源码事实：** 主库连接的成功写不更新 `lastinteraction`。**源码事实：** 有两条写回路径——事件回调与 `beforeSleep` 里的主动冲刷。**源码事实：** write barrier 只在 `appendfsync always` 时启用。

**架构推论：** 「待写队列 + 睡前直写」把写回从纯事件驱动改成「事件驱动 + 主动冲刷」的混合模型，在回复量小的常见场景下省掉一次系统调用与一轮事件循环延迟；代价是 `beforeSleep` 的耗时会直接计入命令延迟。**架构推论：** 写失败就断开而不重试，是因为在 TCP 层错误语义不可靠的前提下，重试可能把数据写进一个已失效的连接；断连让客户端用自己的重连语义处理更可靠。**架构推论：** 副本走独立的全局 `repl_buffer_blocks` 而不是客户端私有输出缓冲，天然绕开了输出缓冲上限（b03 的判定里副本是特判分支）；代价是副本的发送进度由共享缓冲的引用计数决定，比私有缓冲多一层 bookkeeping。**架构推论：** 单次写出上限是为了公平——单线程下不能让一个高速客户端吃掉整轮事件循环；但这个上限在内存吃紧时又被主动放弃，说明「公平」与「不 OOM」两个目标冲突时，Redis 选了后者。

### 单线程下的公平性

在单线程模型里，一个大回复（如 `KEYS *` 经高速回环接口返回）如果一次事件里全写完，期间其他客户端得不到服务，延迟抖动非常明显。`NET_MAX_WRITES_PER_EVENT` 的 64 KB 让出规则把一次事件内的工作量限制住，处理完别的客户端后再回来写剩余的——代价是多几次系统调用与写事件。例外是「内存紧张」（超过 maxmemory）与副本：前者必须尽快把缓冲送出去以免内存进一步紧张，后者若限流会让复制积压缓冲无限增长，所以它们不受此限。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/networking.c` | `writeToClient` | 写回主循环：副本与非副本两条分支、部分写记账、单次写出上限、写失败处置、缓冲清空后的收尾 |
| `src/networking.c` | `sendReplyToClient` | 可写事件回调：取出连接上的客户端并转调 `writeToClient`，此时可写事件已安装 |

### 符号与文件对应

- `src/networking.c`：`writeToClient`、`sendReplyToClient`、`handleClientsWithPendingWrites`、`installClientWriteHandler`、`putClientInPendingWriteQueue`、`_writeToClientSlave`、`_writeToClientNonSlave`、`_clientHasPendingRepliesSlave`、`_clientHasPendingRepliesNonSlave`、`clientHasPendingReplies`。
- `src/server.h`：`NET_MAX_WRITES_PER_EVENT`、`CLIENT_PENDING_WRITE`、`CLIENT_CLOSE_AFTER_REPLY`、`CLIENT_IO_WRITE_ENABLED`、`server.clients_pending_write`、`IOThreads`。
- `src/ae.c`：可写事件回调的调用（`aeProcessEvents` 的分派循环）；`src/ae_epoll.c`：`aeApiPoll`。
- `src/server.c`：`beforeSleep` 里对 `handleClientsWithPendingWrites` 的调用。

### 读代码的起点顺序

先看 `src/networking.c` 中 `putClientInPendingWriteQueue`（约 302 行）与 `handleClientsWithPendingWrites`（约 3102 行）理解队列与冲刷；再看 `writeToClient`（约 2971 行）的两个循环分支与写失败分支；最后看 `installClientWriteHandler`（约 278 行）里 `ae_barrier` 的取值条件（`aof_state == AOF_ON && aof_fsync == AOF_FSYNC_ALWAYS`）。常量 `NET_MAX_WRITES_PER_EVENT` 在 `src/server.h`，副本类型判断在 `src/server.h` 的 `clientTypeIsSlave` 宏。

## 参考


- [Redis 源码：networking.c](https://github.com/redis/redis/blob/unstable/src/networking.c) —— 写回、部分写记账、writev 组装与失败处置。
- [Redis 源码：server.h](https://github.com/redis/redis/blob/unstable/src/server.h) —— `NET_MAX_WRITES_PER_EVENT` 等网络相关常量与 `client` 结构定义。
- [Redis 文档：诊断延迟问题](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/) —— 写回节流与事件循环延迟的关系。
- [Redis 文档：协议规范](https://redis.io/docs/latest/develop/reference/protocol-spec/) —— 客户端如何消费返回的字节流。

- [Redis 源码：src/networking.c（writeToClient 与 sendReplyToClient）](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 源码：src/server.c 的 beforeSleep](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 文档：客户端缓冲与流式回复处理](https://redis.io/docs/latest/develop/reference/clients/)

## 与主核 / AI 的关系

「每次事件写出量有上限、且内存吃紧时可以放弃」这组规则，暴露的是 Redis 单线程事件循环下的公平性假设：写回耗时必须可预测，否则一个慢客户端就能拖垮所有客户端。主核是多写者引擎，写回发生在多个线程上，这条公平性约束不再需要同样的形式——但**每连接写出量上限**仍然值得保留，因为它直接对应单连接的内存占用上限。对 AI 流式输出尤其关键：一次推理可能产生数 MB 的 token 流，若照搬 Redis 的 64KB 上限而不做流式背压，缓冲区会迅速膨胀；主核更该做的是按消费者速度施加背压，而不是靠断开连接来止住内存增长。Redis 写失败即断开的策略也不适用于 AI 场景——推理结果不可重放，断连等于让整次推理白做。
