---
project: redis
feature: client-lifecycle
page_type: feature
schema_version: 2
refs:
  - path: src/networking.c
    symbols: [createClient, freeClient, resetClient]
---

# 客户端对象生命周期

<figure class="wiki-viz" data-viz="redis-b01-client-lifecycle" data-kind="flow-chart" data-title="# 客户端对象生命周期"></figure>

## 一句话职责

`createClient` 造出一个客户端对象，`resetClient` 把它复位到可以处理下一条命令的状态，`freeClient` 把它连同持有的所有资源一起释放掉——三段合起来就是「一个客户端在 Redis 里的全部一生」。

## 先讲个场景

一个客户端用 TCP 连上 Redis：服务端 `accept` 一个新的套接字，调用 `createClient(conn)`，分配一个 `client` 结构体。这个结构体是全仓最庞大的结构之一，它同时装着连接句柄、输入缓冲、输出缓冲、参数数组、当前命令指针、阻塞状态、WATCH 键集合、订阅通道字典、复制状态、内存桶指针和一大堆标志位。函数不做一次 `memset`，而是逐字段显式赋初值：有的连接上 `connEnableTcpNoDelay` 关闭 Nagle 算法，挂上读回调 `readQueryFromClient`；有真实连接的才把自己挂进全局客户端链表，无连接的「假客户端」则供脚本、模块等需要在客户端上下文里执行命令的场合使用。

之后每条命令执行完，`resetClient` 把这条命令留下的东西清掉（参数数组、命令指针、耗时等），但连接、输入缓冲、输出缓冲这些跨命令的东西一概不动。当这个客户端该消失了——客户端断开、被驱逐、协议出错、被 `CLIENT KILL`——`freeClient` 做完整的拆除。但有一个棘手的时机问题：很多地方调用「释放客户端」时，这个指针还在当前调用栈上被后面继续使用；于是 `freeClientAsync` 只给它打上「尽快关闭」的标记并放入 `server.clients_to_close` 队列，真正的释放推迟到 `beforeSleep` 里的 `freeClientsInAsyncFreeQueue`。

## 数据结构长什么样


### `struct client` 的成员分组（`server.h`）

`client` 结构体的字段极多，可按组概括：

| 组 | 成员举例 |
|---|---|
| 连接与身份 | `connection *conn`、`uint64_t id`、`int tid`、`int running_tid`、`sds name`、`sds lib_name`、`sds lib_ver`、`sds peerid`、`sds sockname` |
| 输入 | `sds querybuf`、`size_t qb_pos`、`size_t querybuf_peak`、`size_t multibulklen`、`long bulklen` |
| 参数与命令 | `int argc`、`robj **argv`、`size_t argv_len`、`struct redisCommand *cmd, *lastcmd, *realcmd, *lookedcmd`、`int original_argc`、`robj **original_argv` |
| 输出 | `char buf[PROTO_REPLY_CHUNK_BYTES]`、`size_t bufpos`、`list *reply`、`size_t reply_bytes`、`size_t sentlen`、`size_t woff` |
| 标志 | `uint64_t flags`（`CLIENT_CLOSE_ASAP`、`CLIENT_PROTECTED`、`CLIENT_MULTI`、`CLIENT_BLOCKED`、…）、`uint64_t io_flags` |
| 阻塞/事务/订阅 | blocking 状态、`list *watched_keys`、`dict *pubsub_channels`、`dict *pubsub_patterns`、`dict *pubsubshard_channels` |
| 复制 | `int replstate`、`long long reploff`、`repl_ack_off`、`repl_ack_time`… |
| 缓存/内存统计 | `size_t net_input_bytes`、`commands_processed`、`last_memory_usage`、`mem_usage_bucket` |
| 模块与扩展 | `void *module_blocked_client`、`auth_callback`、`void *task` |
| 链表节点（内嵌） | `listNode client_list_node`、`clients_pending_write_node`、`pending_ref_reply_node`、`postponed_list_node`、`mem_usage_bucket_node` |
| 时间 | `time_t ctime`、`lastinteraction`、`obuf_soft_limit_reached_time` |

### 重要的标志位

- `CLIENT_CLOSE_ASAP`：已加入待关闭队列，异步释放。
- `CLIENT_PROTECTED`：被 `protectClient` 保护期间，`freeClient` 会转成异步释放；`freeClientsInAsyncFreeQueue` 也跳过它。
- `CLIENT_CLOSE_AFTER_REPLY`、`CLIENT_CLOSE_AFTER_COMMAND`：回复（或命令）后关闭。
- `CLIENT_BLOCKED`、`CLIENT_MULTI`、`CLIENT_SCRIPT`、`CLIENT_SLAVE`、`CLIENT_MASTER`：阻塞、事务、脚本、副本、主节点身份。
- `CLIENT_REEXECUTING_COMMAND`：阻塞解除后重新执行命令。

### 相关的全局结构

`server.clients`（客户端链表）、`server.clients_to_close`（待异步释放链表）、`server.clients_index`（`rax`，按客户端 id 查指针，`lookupClientByID`）、`server.next_client_id`（原子递增的 id 计数器）、`server.io_threads_clients_num[]`（每个 IO 线程上的客户端数）。

### 客户端在全局结构中的位置

服务端全局对象里维护着几份与客户端有关的容器：一条按创建顺序追加的客户端链表，所有有真实连接的客户端都挂在这里，客户端列表命令就遍历它；一份按编号索引的字典（基数树），用来按客户端编号在常数时间内找回客户端指针，这份索引里只有注册过的客户端，没有连接的那种假客户端不在其中；一条等待异步释放的链表，里面是已经打上关闭标记但还没有真正释放的客户端；每个处理输入输出的线程还有一个属于自己的客户端计数。此外，每个客户端内部嵌入了若干链表节点（分别用于全局客户端链表、待写队列、延迟回复队列、内存桶等），这些节点随结构体一起分配，插入和摘除时不需要额外申请内存。

### 连接对象与客户端的互相指向

客户端结构体持有连接句柄；连接对象则在它的私有数据字段里存回客户端的指针。这种互相指向是分配时就建立好的：新建一个带连接的客户端时，先给连接设好读写回调与私有数据，再把客户端挂进全局容器。之后当事件循环从套接字就绪事件里拿到连接对象时，可以通过私有数据一步取回客户端，不必再按套接字号查找。当读回调或写回调需要判断「这个连接属于谁、在哪个线程」时，也依赖这一对指针与客户端上的线程归属字段。

## 机制是什么


Redis 的 `client` 结构体（定义在 `src/server.h`）是全仓最庞大的结构之一：它同时持有连接句柄、输入缓冲、输出缓冲、参数向量、阻塞状态、WATCH 键集合、订阅通道字典、复制状态、内存桶指针等等。与之配套的三段式生命周期是：

- **创建**：`createClient` 分配结构体并逐字段初始化，之后（仅当有真实连接时）把它挂进全局客户端链表。
- **复位**：`resetClient` 在每条命令执行完之后被调用，只清掉「与这条命令有关的状态」，连接、输入缓冲、输出缓冲一概不动。
- **释放**：`freeClient` 拆掉一切：释放缓冲、摘掉全局索引、关 socket、最后 `zfree` 掉结构体本身。

与之并行的还有一条**异步释放**路径 `freeClientAsync`：需要终止客户端但当前调用栈里还得继续用这个指针时，先打标记（`CLIENT_CLOSE_ASAP`），真正释放推迟到 `beforeSleep` 里的 `freeClientsInAsyncFreeQueue`。

本页只讲客户端对象的创建、复位与释放。协议解析在 a06，输出缓冲上限的判定在 b03，阻塞状态机在 i01。

### 为什么既能 reset 又要 free，还有 async free

`resetClient` 和 `freeClient` 解决的是不同层次的问题：前者保证一个长连接的 client 在两条命令之间不携带上一条命令的残留状态（argv 引用、cmd 指针、错误缓冲），而后者是在连接真正结束时把全部资源归还。异步释放则是为解决指针生命周期问题：`freeClientAsync` 在很多场景下被调用——协议错误、写超时、内存超限、驱逐、客户端主动断开——调用点常常还在使用 `c`，或者 `c` 正处在 `CLIENT_PROTECTED` 状态（脚本或 `DEBUG RELOAD` 重入事件循环时）。所以「释放」必须被拆成「标记为将关闭」与「在一个安全时刻真正释放」两步。

## 怎么实现的



**`createClient` 的初始化顺序。** 第一行是 `zmalloc(sizeof(client))`，随后是一长串逐字段赋值——没有用 `memset` 清零，而是每个字段显式写值。

有连接时（`conn` 非 NULL）先做四件事：`connEnableTcpNoDelay(conn)` 关闭 Nagle、`connKeepAlive(conn, server.tcpkeepalive)` 按配置开 TCP keepalive、`connSetReadHandler(conn, readQueryFromClient)` 挂上读回调、`connSetPrivateData(conn, c)` 把 client 指针存进连接对象（`sendReplyToClient` 之后就是靠这个把连接还原成客户端的）。

`conn` 传 NULL 表示造一个「假客户端」。源码注释写明理由：所有命令都需要在客户端上下文里执行，当命令在别的上下文里跑时（比如 Lua 脚本）就需要一个没有连接的客户端。

接下来的字段初始化分几类：

- **标识与归属**：`atomicGetIncr(server.next_client_id, client_id, 1)` 分配全局唯一 id；`c->tid = c->running_tid = IOTHREAD_MAIN_THREAD_ID` 表示初始归属主线程；`selectDb(c, 0)` 选中 0 号库（`selectDb` 定义在 `src/db.c`）；`c->ctime = c->lastinteraction = server.unixtime`。
- **输出静态缓冲**：`c->buf = zmalloc_usable(PROTO_REPLY_CHUNK_BYTES, &c->buf_usable_size)`。`PROTO_REPLY_CHUNK_BYTES` 在 `src/server.h` 里定义为 `16*1024`。
- **协议版本**：`c->resp` 在 `LOG_REQ_RES` 编译开关打开时取 `server.client_default_resp`，否则固定为 2。
- **输出链表**：`c->reply = listCreate()`，并给它装上 `listSetFreeMethod(c->reply, freeClientReplyValue)` 与 `listSetDupMethod(c->reply, dupClientReplyValue)` 两个回调。
- **命令侧**：`c->argc`/`c->argv`/`c->argv_len`/`c->all_argv_len_sum` 清零，`c->cmd = c->lastcmd = c->realcmd = c->lookedcmd = NULL`，`c->pending_cmds` 置空。
- **阻塞状态**：`initClientBlockingState(c)`（定义在 `src/blocked.c`），把 `bstate.btype` 设为 `BLOCKED_NONE` 并建好 `bstate.keys` 字典。
- **订阅与监听**：`c->watched_keys = listCreate()`；`c->pubsub_channels`、`c->pubsub_patterns`、`c->pubsubshard_channels` 三个字典都用 `objectKeyPointerValueDictType`。
- **事务**：`initClientMultiState(c)` 建好 MULTI/EXEC 的队列状态。
- **计时**：`resetClientCommandDuration(c)`（`src/server.h` 里的 static inline）一次清掉 `duration`、`cpu_duration`、`cpu_nvcsw`、`cpu_nivcsw` 四个字段，注释说明这样写是为了「不漏字段」。

最后 `if (conn) linkClient(c)`——只有真实连接的客户端才进 `server.clients` 链表与 `server.clients_index`（rax 索引）。`linkClient` 的注释说明它记住了链表节点位置，这样 `unlinkClient` 摘除时是常数时间，不用线性扫。

**`resetClient` 只做一件事。** 它转调 `resetClientInternal(c, num_pcmds_to_free)`，内部逻辑是：

- 有 `c->current_pending_cmd` 就 `freeClientPendingCommands(c, num_pcmds_to_free)`，清空后断言 `c->all_argv_len_sum == 0`；否则若 `c->argv` 还在（源码注释举的例子是模块的 `RM_Call`），就 `freeClientArgvInternal(c, 1)` 并把 `all_argv_len_sum` 清零。
- 把 `argc`、`cmd`、`argv_len`、`argv`、`cur_script`、`slot`、`cluster_compatibility_check_slot` 归位，清掉 `CLIENT_EXECUTING_COMMAND`。
- `serverAssert(c->duration == 0)`——断言命令耗时必须已经记到某条命令上了。
- 释放 `deferred_reply_errors`。
- 三个标志各有一条「延后一跳」语义：`CLIENT_ASKING` 在不在 MULTI 里、且刚执行的命令不是 `askingCommand` 时清掉；`CLIENT_TRACKING_CACHING` 同理，参照 `clientCommand`；`CLIENT_REPLY_SKIP` 被清掉，而 `CLIENT_REPLY_SKIP_NEXT` 被提升成 `CLIENT_REPLY_SKIP`。
- 清 `net_input_bytes_curr_cmd` 与 `net_output_bytes_curr_cmd`。

关键在于 `resetClient` **不碰** `querybuf`、不碰 `reply` 链表、不碰 `c->buf`、不碰大部分 `flags`——这正是它与 `freeClient` 的分界线。

**`freeClient` 的释放顺序。** 开头有两道前置处理：

1. 若客户端带 `CLIENT_PROTECTED` 标志，直接退化为 `freeClientAsync(c)` 并返回。源码注释说明：受保护的客户端此刻必须释放，就至少走异步释放。`protectClient` 的注释解释了保护的理由——重新进入事件循环时客户端可能被别的路径释放。
2. 若 `c->running_tid != IOTHREAD_MAIN_THREAD_ID` 则 `fetchClientFromIOThread(c)`；若 `c->tid != IOTHREAD_MAIN_THREAD_ID` 则 `keepClientInMainThread(c)`。然后 `server.io_threads_clients_num[c->tid]--`。

接着是模块与统计通知：`moduleFireServerEvent(REDISMODULE_EVENT_CLIENT_CHANGE, REDISMODULE_SUBEVENT_CLIENT_CHANGE_DISCONNECTED, c)`、`moduleNotifyUserChanged(c)`、`moduleFreeAuthBlockedClient(c)`；若客户端已带 `CLIENT_CLOSE_ASAP`，还要从 `server.clients_to_close` 里把它摘掉（注释说明这必须在前面做，因为后面可能调 `replicationCacheMaster`，那时客户端应当已经从待关闭链表里移除了）。

**第一条退化路径：与主库断连。** `if (server.master && c->flags & CLIENT_MASTER)` 且客户端没有 `CLIENT_PROTOCOL_ERROR`/`CLIENT_BLOCKED` 标志时，Redis **不释放这个对象**，而是清掉 `CLIENT_CLOSE_ASAP`/`CLIENT_CLOSE_AFTER_REPLY`、调 `replicationCacheMaster(c)` 然后直接 return。源码注释写明意图：把状态缓存下来以便稍后尝试部分重同步。

**第二条退化路径：受保护客户端转异步。** 见上，`freeClientAsync` 在主线程上是置 `CLIENT_CLOSE_ASAP` 并挂进 `server.clients_to_close`（副本还要先 `freeReplicaReferencedReplBuffer(c)`）；在 I/O 线程上则 `pauseIOThread` → 置 `CLIENT_IO_CLOSE_ASAP` → `enqueuePendingClientsToMainThread(c, 1)` → `resumeIOThread`。注释说明它适用于「需要终止客户端但客户端在当前流程里还得有效」的场合。真正释放发生在 `freeClientsInAsyncFreeQueue`，它遍历 `server.clients_to_close` 逐个 `freeClient(c)`——这个函数在 `beforeSleep` 里被调用（见 a02）。

**资源回收的清单。** `freeClient` 依次处理：

- 压缩状态：`clientDestroyCompressionState(c)`。
- 查询缓冲：带 `CLIENT_IO_REUSABLE_QUERYBUFFER` 标志则先 `resetReusableQueryBuf(c)`，再 `sdsfree(c->querybuf)` 并置 NULL。
- 阻塞状态：`resetClientCommandDuration(c)`；带 `CLIENT_BLOCKED` 标志则 `unblockClient(c, 1)`（注释说在途命令的耗时不再记录）；`dictRelease(c->bstate.keys)`。
- WATCH：`unwatchAllKeys(c)` 后断言 `c->watched_keys_mem == 0`，再 `listRelease(c->watched_keys)`。
- 订阅：`clearClientPubSubState(c)` 后断言 `c->pubsub_names_mem == 0`，再释放三个 pubsub 字典。
- 输出缓冲：`releaseAllBufReferences(c)`（先释放编码缓冲里对字符串对象的引用，避免释放对象后缓冲里还挂着野指针），`listRelease(c->reply)`，`zfree(c->buf)`。
- 其余：`freeReplicaReferencedReplBuffer(c)`、`freeClientOriginalArgv(c)`、`freeClientDeferredObjects(c, 1)`、`freeClientIODeferredObjects(c, 1)`、`tryUnlinkClientFromPendingRefReply(c, 1)`。
- 内存统计回退三条：`server.stat_clients_type_memory[c->last_memory_type] -= c->last_memory_usage`、`server.stat_clients_shared_memory -= c->last_memory_shared`、`server.stat_clients_unshared_memory -= c->last_memory_unshared`。这里的源码注释特别点明了一个坑：判断条件是 `if (c->conn || c == server.cached_master)`——只按 `c->conn` 判断会漏掉被缓存的主库客户端，因为它的 conn 已经被 `replicationCacheMaster()` 摘掉了，那样每次丢弃部分重同步状态都会泄漏一份 `mem_clients_normal`。

**`unlinkClient` 才是真正断开的地方。** 它先把 `server.current_client` 置空（若指向该客户端），然后：从 `server.clients_index`（rax）里按 id 删除、从 `server.clients` 链表摘除、清理 diskless 复制用的 `server.rdb_pipe_conns`、调 `connShutdown`/`connClose` 关掉 socket 并把 `c->conn` 置 NULL；从 `server.clients_pending_write` 摘除；从 `server.unblocked_clients` 摘除；`freeClientPendingCommands(c, -1)` 清空待处理命令；带 `CLIENT_TRACKING` 标志则 `disableTracking(c)`。它的注释说明这一段会关 socket、移除 I/O handler，并把仍然有效的待处理命令一并清掉。

**最后一段。** `freeClientMultiState(c)` 后断言 `pending_cmds.len == 0`。主从相关的两条分支分别是：`CLIENT_SLAVE` 时——若没配置 `save`、处于 `SLAVE_STATE_WAIT_BGSAVE_END`、子进程是磁盘型 RDB、且没有别的副本在等，就 `killRDBChild()`；处于 `SLAVE_STATE_SEND_BULK` 时关掉 `c->repldbfd`、释放 `c->replpreamble`；从 `server.monitors` 或 `server.slaves` 摘除；副本数归零时记 `server.repl_no_slaves_since`；调 `refreshGoodSlavesCount()`；并发出 `REDISMODULE_EVENT_REPLICA_CHANGE` / `OFFLINE` 事件。`CLIENT_MASTER` 时调 `replicationHandleMasterDisconnection()`。之后把客户端从内存桶里摘掉（`c->mem_usage_bucket->mem_usage_sum -= c->last_memory_usage` 并 `listDelNode`），最后 `himportFieldsetsFree(c)`、`decrRefCount` 掉 `name`/`lib_name`/`lib_ver`、断言 `c->all_argv_len_sum == 0`、`sdsfree` 掉 `peerid`/`sockname`/`slave_addr`/`node_id`，`zfree(c)`。

### `resetClientInternal` 与 `freeClientArgv`

`resetClient(c, num_pcmds_to_free)` 委托 `resetClientInternal`：释放 `c->argv`（`freeClientArgv` 对每个 `robj` 调 `decrRefCount` 后 `zfree` 数组）、`original_argv`，清 `argc`、`original_argc` 为 0，把 `c->cmd`、`c->lastcmd`、`c->realcmd`、`c->lookedcmd` 置 NULL，清 `cur_script` 与 deferred 缓冲等。`freeClientArgv` 只处理参数向量：遍历 `argc` 个元素 `decrRefCount`，清零 `argc` 并置 `argv = NULL`。`resetClientCommandDuration(c)` 单独负责把耗时统计清零。

### 为什么释放要先处理「归属线程」与「被保护」

客户端可能正在某个输入输出线程上运行，也可能属于某个输入输出线程而此刻没在运行。所以在真正释放之前要先做两件事：若它正在别的线程上运行，就把它从那个线程取回来；若它归属于别的线程，就把它改归主线程。这两步做完，才能安全地减少线程计数、触发断开事件、摘除各类容器并释放字段。另外，若客户端带着「受保护」标记（在脚本或重载等可能重入事件循环的场景里被设上，同时摘掉了套接字的读写回调），立即释放会把还在调用栈上的使用者带进悬空指针，于是直接转为异步释放，由下一轮睡前的固定点处理。

## 一次操作里数据怎么变



### 一次「proto 错误 → 关闭客户端」的完整释放

客户端发出非法协议，`readQueryFromClient` 在解析中发现错误，调用 `freeClientAsync(c)`：此时 `c->flags` 还没有 `CLIENT_CLOSE_ASAP`，于是置上这个位、把 `c` 尾插进 `server.clients_to_close`。当前的 `readQueryFromClient` 调用栈继续返回，期间没有人再访问 `c` 之外的东西。回到事件循环，`beforeSleep` 里调用 `freeClientsInAsyncFreeQueue()`：它遍历 `server.clients_to_close`，对 `c` 若没有 `CLIENT_PROTECTED`，就清掉 `CLIENT_CLOSE_ASAP` 并 `freeClient(c)`，再 `listDelNode` 把节点摘掉。

`freeClient(c)` 内部：检查 `CLIENT_PROTECTED`（没有）、`running_tid`/`tid` 是否在主线程（是，跳过 IO 线程切换）、`io_threads_clients_num[c->tid]--`、模块事件 `DISCONNECTED`、若之前在待关闭队列则该队列节点已在外面摘除、释放 querybuf、argv、`reply` 列表（逐个调用 `freeClientReplyValue`）、`watched_keys`、三个 pubsub 字典、从 `server.clients_index` 里摘掉并让 `lookupClientByID` 找不到它、从 `server.clients` 链表摘除、若它是主节点则尝试 `replicationCacheMaster` 缓存状态、最后关闭套接字并 `zfree(c)`。从这一刻起，`client` 这块内存已经归还。

### 脚本执行期间一个受保护客户端的标记变化

脚本开始运行前，发起脚本的客户端先被保护起来：打上受保护标记、摘掉它套接字上的读写回调，这样在脚本执行的事件循环里它不会因为套接字出错而被释放。假如此时另一个连接对它发起强制关闭，关断路径发现它受保护、不能立即销毁，于是只是把它加进异步释放队列并置上「尽快关闭」标记。等脚本执行完，原本的调用方解除保护：清除标记、重新挂上读写回调，若它还有待发回复就重新放进待写队列。下一轮睡前钩子刷新异步释放队列时，它会因为已经不再受保护而被真正释放：连接断开、字段释放、从索引与链表中摘除。如果这时它还在受保护（比如脚本仍在运行），这一轮就跳过它，留在队列里等下一次。

### 主节点连接断开时的状态变化

当一个连接被识别为主服务器（主节点）且会话仍处于正常状态时，释放流程不会直接销毁它，而是先清掉它的关闭标记，把它的复制状态缓存起来，以便之后重连时能做部分重同步。这发生在通用释放流程处理模块事件与压缩状态之后、释放查询缓冲之前。被缓存的客户端随后以「主节点缓存」的形式保留，不算作被销毁；而如果一个普通客户端同样走到释放流程，就没有这一步，字段逐个释放后结构体本身也被归还。可见同一段释放代码对不同身份、不同来源的连接走的是「先判断身份、再决定是否真的销毁」的分支，而不仅仅是销毁。

## 边界与常见误解


1. **「`createClient` 会把结构体清零」——不是。** 它是 `zmalloc` 后逐字段显式赋值；新字段若忘了初始化就可能带垃圾值。
2. **「`conn` 为 NULL 时不能 `createClient`」——可以。** `conn` 为 NULL 造的是「假客户端」：不挂进全局客户端链表、不注册 socket 回调，但拥有完整的命令执行上下文（脚本、模块等需要）。
3. **「`freeClient` 会立刻释放」——被保护的客户端不会。** 若 `c->flags & CLIENT_PROTECTED`，`freeClient` 直接转 `freeClientAsync` 并返回。
4. **「`freeClientAsync` 立即释放」——不，只打标记入队。** `freeClientsInAsyncFreeQueue` 在 `beforeSleep` 里执行；队列里仍带 `CLIENT_PROTECTED` 的客户端会被跳过。
5. **「`resetClient` 会重置连接」——不会。** 它只清命令级状态（参数数组、命令指针、耗时）；连接、输入缓冲、输出缓冲都保留。
6. **「假客户端可以被 CLIENT LIST 看到」——看不到。** 无 `conn` 时不 `linkClient`、不进 `clients_index`；`lookupClientByID` 的注释明确「fake clients … are not registered clients」。

7. **「被加入关闭队列的客户端下一轮一定被释放」——不一定。** 睡前钩子刷新释放队列时会跳过仍带受保护标记的客户端；脚本运行期间被标记关闭的客户端要等到保护解除之后的某一轮才会被真正释放。
8. **「客户端没有待发回复时就不需要写回调」——逻辑上如此，实现上由待写队列决定。** 有待发输出时客户端被放进待写队列，睡前钩子统一尝试写出，写不完的才安装写回调；解除保护后若还有待发回复，也会把它重新放回待写队列。

## 关键取舍


**源码事实：** `createClient` 用逐字段赋值而不是 `memset` 清零，字段全部显式写值。**源码事实：** 同一个结构既表示「真实连接客户端」也表示「无连接假客户端」，二者的区分靠 `c->conn` 是否为 NULL。**源码事实：** `resetClient` 只清命令相关状态，连接与两个缓冲一概保留。**源码事实：** `freeClient` 内部有两条明确的「不释放」退化路径——受保护客户端转异步释放、与主库断连时改为缓存状态。**源码事实：** 异步释放被拆成「打标记」与「实际释放」两段，后者在 `beforeSleep` 的 `freeClientsInAsyncFreeQueue` 里发生。**源码事实：** 内存统计的回退特意用 `c->conn || c == server.cached_master` 来兜住已缓存的主库客户端。

**架构推论：** 把释放拆成「标记」与「实际释放」两段，是为了让命令执行栈上的 `client *` 在当前调用栈内始终有效——否则 `addReply` 之后紧跟一次可能释放客户端的调用，就会是典型的 use-after-free。**架构推论：** 逐字段初始化虽然冗长，但让「新增一个 client 字段」成为编译期可见的改动点；代价是 `createClient` 本身随字段数线性变长。**架构推论：** 假客户端与真实客户端共用一套结构和一套回复 API，使模块、Lua 脚本、AOF 载入都能复用同一批 `addReply*` 函数；代价是每个写入点都要先过 `_prepareClientToWrite` 判断能不能写。**架构推论：** 把主从的特殊处理内嵌在通用的 `freeClient` 里，使复制语义成为「释放」的一部分而不是独立的一层；代价是这个函数无法保持纯粹的「释放资源」职责，任何复制侧改动都要在这里落一刀。

### 一个超大结构体的取舍

`struct client` 把几十类状态全部放在一起：连接、输入、输出、阻塞、事务、订阅、复制、内存统计。好处是命令实现可以只拿一个 `client *c` 指针就访问到所有上下文，缓存局部性好、调用签名简洁；代价是结构体很大（每次 `createClient` 要初始化几十个字段，每连接的内存开销可观），而且不同类型客户端的字段（普通客户端 vs 副本 vs 主节点）混在一起，大多数情况下都用不到。Redis 的做法是接受这个大结构体以换取简洁的统一接口，并把最常访问的字段（如 `flags`、`bufpos`）放在结构体的前面，让微小命令的执行路径尽量集中在水印之前（配合 `probabilistic array` 式的内存桶统计）。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/networking.c` | `createClient` | 分配并逐字段初始化客户端对象，装配连接回调、缓冲、字典与阻塞状态，真实连接才挂进全局链表 |
| `src/networking.c` | `resetClient` | 每条命令执行后的复位：清参数、命令指针、耗时与几个延后一跳的标志 |
| `src/networking.c` | `freeClient` | 释放全部资源：缓冲、字典、复制状态、内存统计回退、摘除全局索引、关连接，最后 `zfree` 结构体 |

### 符号与文件对应

- `src/server.h`：`struct client` 的全部字段、`CLIENT_*` 标志常量、`server.clients` / `clients_to_close` / `clients_index` / `next_client_id`。
- `src/networking.c`：`createClient`、`linkClient`、`unlinkClient`、`resetClient`、`resetClientInternal`、`freeClientArgv`、`freeClient`、`freeClientAsync`、`freeClientsInAsyncFreeQueue`、`protectClient`、`unprotectClient`、`lookupClientByID`、`fetchClientFromIOThread`、`keepClientInMainThread`。
- `src/server.c`：`freeClientsInAsyncFreeQueue` 在 `beforeSleep` 里的调用点；`resetClient` 在命令处理之后的调用；`clientsCron` 中的客户端回收。
- `src/io_threads.c` / `src/networking.c`：IO 线程与 `client->tid`/`running_tid` 的归属切换。

## 参考


- [Redis 源码：networking.c](https://github.com/redis/redis/blob/unstable/src/networking.c) —— 客户端对象的创建、复位、释放与全部回复写入路径。
- [Redis 源码：server.h](https://github.com/redis/redis/blob/unstable/src/server.h) —— `client` 结构体定义与各类标志位、缓冲尺寸常量。
- [Redis 文档：客户端](https://redis.io/docs/latest/develop/reference/clients/) —— 客户端分类与连接管理的官方说明。
- [Redis 命令：CLIENT LIST](https://redis.io/docs/latest/commands/client-list/) —— 从运维视角观察客户端对象。

- [Redis 源码：src/networking.c（createClient / freeClient / freeClientAsync）](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 源码：src/server.h 的 client 结构体](https://github.com/redis/redis/blob/unstable/src/server.h)
- [Redis 文档：CLIENT KILL 与客户端连接管理](https://redis.io/docs/latest/commands/client-kill/)

## 与主核 / AI 的关系

「创建—复用—释放」三段式与主核的连接/会话对象模型可以直接对照，但 Redis 的复位是**每条命令**都做一遍的轻量复位，主核的会话往往跨多条事务、需要更强的隔离与可见性语义，不能照抄这个粒度。Redis 的「标记 + 延迟释放」是单线程事件循环下的必然选择；主核是多写者引擎，连接对象可能正被另一个线程持有，延迟释放需要配合引用计数或 epoch 回收才能安全。AI 侧若把推理请求挂在长连接上，客户端对象会长期驻留且反复累积输出缓冲，Redis 的 `resetClient` 只清命令状态、不回收缓冲这一点尤其值得注意——主核需要额外的会话级资源上限与回收策略。
