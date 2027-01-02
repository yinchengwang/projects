---
project: redis
feature: replication-feed
page_type: feature
schema_version: 2
refs:
  - path: src/replication.c
    symbols: [replicationFeedSlaves, replicaofCommand]
---

# 主从复制传播

<figure class="wiki-viz" data-viz="redis-h01-replication-feed" data-kind="flow-chart" data-title="# 主从复制传播"></figure>

## 一句话职责

主从复制在 Redis 里是「命令流复制」：主节点把执行过的写命令重新按 RESP 编码成字节流，汇进一份全局复制缓冲区，各副本连接各自从这段字节流里取走自己那份，从而把一致性建立在**同一条命令流的顺序复制**上。

## 先讲个场景

一台主节点连着两个副本，`appendonly no`、`repl-backlog-size 1mb`。客户端执行一条 `SET foo bar`：命令在 `call()` 里执行完，`propagateNow` 看 `target & PROPAGATE_REPL` 成立，调 `replicationFeedSlaves(server.slaves, dbid, argv, argc)`。函数先确认自己不是副本、当前客户端也不是来自主节点的连接，再看 `server.repl_backlog != NULL` 或至少有一个副本——两者都有，于是往下走：`prepareReplicasToWrite()` 给两个副本装上写处理；`slaveseldb` 记录的上次 SELECT 的库号与 `dbid` 不同，于是先往缓冲里补一条 `SELECT`；然后用 `replBufWriter` 把 `*3\r\n$3\r\nSET\r\n...` 一次写进当前的尾块；`replBufWriterEnd` 把 `master_repl_offset` 与 `backlog->histlen` 各加这么多字节，给两个还没引用的副本各装一个「从这个字节开始读」的引用并把该块引用计数加一；这次如果分配了新块，再顺手裁一次 backlog。命令返回给客户端之后，事件循环进入写阶段，两个副本的写处理器各自从自己引用的块与位置把字节搬进 socket。

副本这一侧：`REPLICAOF 10.0.0.1 6379` 先过三道门禁，再走 `replicationSetMaster` 记下 `masterhost/masterport`、把 `repl_state` 置成 `REPL_STATE_CONNECT`；`connectWithMaster` 发起非阻塞连接进入 `REPL_STATE_CONNECTING`；连上后 `syncWithMaster` 逐段发 `PING`、`AUTH`、`REPLCONF`，发 `PSYNC <replid> <offset>`；主节点回 `+CONTINUE` 或 `+FULLRESYNC`。若断线重连，主节点在 `addReplyReplicationBacklog` 里从 `backlog` 的 `offset` 处接着给副本补齐——只要那个偏移还在 `histlen` 范围内。

## 数据结构长什么样

### 全局复制缓冲：一条链、一堆块

复制流本身没有独立的「一份数据」对象，它就是一串块：`replBufBlock` 是带柔性数组（`char buf[]`）的变长块，链表节点里存着指向它的指针。这样做的直接好处是**零拷贝共享**：同一块字节对 backlog 与 N 个副本只有一份内存，每个副本只要记住「我读到哪个块、块内哪个位置」。块头里 `repl_offset` 记的是「这块第一个字节对应的全局复制偏移」，`used` 是已经写进去多少、`size` 是容量；`refcount` 是引用计数，`id` 是自增编号（`replBufWriterAllocBlock` 里那个 `static long long repl_block_id`）。

### backlog 是同一批块的另一个视图

`replBacklog` 不是一个独立的环形缓冲区，而是「从某个位置开始的一段历史」：`ref_repl_buf_node` 指向该历史的第一块，`histlen` 是历史长度，`offset` 是第一块第一字节的偏移。因为 backlog 与副本共享同一批块，才需要引用计数：backlog 自己算一个引用，每个正在读这块的副本再各加一个。`incrementalTrimReplicationBacklog` 的注释把规则写得很直白——只有当链首块 `refcount != 1`（即除了 backlog 还有副本在引用）时才不裁剪，宁可把 backlog 撑大，也不让副本断流；并且「不会把 backlog 裁到配置大小以下」。索引 `blocks_index` 是 rax：键是 `htonu64(block->repl_offset)`（8 字节大端，所以 rax 的字典序就是偏移序），值是 `listNode *`。

### 副本这件事在服务端长什么样

副本就是 `server.slaves` 里的一个 `client`，带 `CLIENT_SLAVE` 标记，它身上与复制流有关的字段是 `ref_repl_buf_node`、`ref_block_pos`（`src/server.h` 里定义的 `client` 结构尾部）、`replstate`（`SLAVE_STATE_ONLINE` 等）、`repl_ack_off`、`repl_ack_time`。`replicaofCommand` 的三个门禁判断分别读 `server.cluster_enabled`、`server.failover_state` 与 `c->flags & CLIENT_SLAVE`——最后一个的理由写在注释里：这条命令会踢掉所有副本连接，包括当前这个客户端本身。

### 这一侧的状态机

副本侧的 `repl_state` 是一个枚举：`REPL_STATE_NONE`、`CONNECT`、`CONNECTING`、`RECEIVE_PING_REPLY`、`SEND_HANDSHAKE`、`RECEIVE_AUTH_REPLY`、`RECEIVE_PORT_REPLY`、`RECEIVE_IP_REPLY`、`RECEIVE_REQ_REPLY`、`RECEIVE_CLIENT_COMP`、`RECEIVE_CAPA_REPLY`、`SEND_PSYNC`、`RECEIVE_PSYNC_REPLY`、`TRANSFER`、`CONNECTED`。`syncWithMaster` 就是按这个状态逐段推进的回调。主节点侧的 `slaveseldb` 记「上一次写进复制流的 SELECT 是哪个库」，初值 -1，确保握手之后的第一条命令一定会带 SELECT。
### 取数路径：块引用如何变成 socket 字节

副本的输出缓冲里存的是「待发的块引用 + 块内起点」，而不是字节副本。`clientHasPendingReplies` 会用 `ref_repl_buf_node` 与 `ref_block_pos` 判断这个副本是否还有未发送的数据：只要还有引用，写处理器就会把块里 `used - ref_block_pos` 这段 `connWrite` 到 socket；发完一块就 `ref_block_pos = 0`、`ref_repl_buf_node = listNextNode(...)`，并把旧块 `refcount--`（归零的块由释放路径摘掉）。这正是「N 个副本只持有一份数据」的兑现方式，也解释了为什么副本读得慢只会让它自己的引用停在旧块上，而不会复制数据。

### 快照/重写时副本与缓冲的关系

做 `BGSAVE` / `BGREWRITEAOF` 这些 fork 时，子进程继承的是当时那一整条 `repl_buffer_blocks` 的写时复制视图；父进程继续往尾块追加不在子进程视野里。因此子进程与父进程不会互相看到对方的新写入，这既不影响 fork 的正确性，也说明「复制缓冲」只是父进程的内存结构，不会被子进程修改。

## 机制是什么

本机制由两个方向相反的入口组成。

**主节点方向**——`replicationFeedSlaves` 是把客户端写命令转成复制流的入口。它不负责连接本身，也不负责把数据写进 socket：它只把命令序列化成字节，追加进全局复制缓冲区（`server.repl_buffer_blocks`），并为每个副本维护「我从这块缓冲区的哪个位置开始读」的引用。副本真正拿到字节走的是它自己的客户端输出缓冲。

**副本方向**——`replicaofCommand` 是用户可见的 `REPLICAOF` / `SLAVEOF` 入口，负责切换本实例的主从身份。它自己不碰网络：`REPLICAOF host port` 调 `replicationSetMaster` 落定目标地址并触发连接；`REPLICAOF NO ONE` 调 `replicationUnsetMaster` 把自己提升为主。连接建立之后的握手与全量/增量同步由 `syncWithMaster`、`slaveTryPartialResynchronization` 驱动——本页只交代入口与状态推进，同步数据本身的格式与落盘写出属于 g01 的范围。

副本的连接维护与偏移推进由 `replicationCron` 承担：它的函数注释写明「called 1 time per second」，实际由 `serverCron` 按周期调用（正常路径约每秒一次，处于故障转移中时更频繁），负责连接超时、全量传输超时、重连、保活 PING、断开僵死副本、回收无主 backlog。

把上面三段串起来看，这套机制的核心是三个约束：

- **单写者**：只有顶层主节点执行写命令并把它序列化进复制流；副本收到的命令不再走 `replicationFeedSlaves` 的序列化路径（那个函数一开头就因 `server.masterhost != NULL` 返回），而是由 `replicationFeedStreamFromMasterStream` 把原始字节喂进缓冲。这保证了复制流只有一份、顺序只有一种。
- **共享缓冲 + 每副本引用**：N 个副本不会产生 N 份队列。每个副本只保存「我读到哪里」，真正被复制的字节永远只有一份。代价是内存回收依赖引用计数：只要还有副本没读完最老的块，backlog 就不能裁。
- **偏移是复制流自带的坐标**：`server.master_repl_offset` 是当前复制流的末尾偏移，`backlog->offset + backlog->histlen` 应等于它；副本上报的 `REPLCONF ACK <offset>` 也是这个空间的坐标。`PSYNC` 能不能部分重同步，就看副本要的偏移是否仍落在 backlog 区间里。

本页的两个入口一个在写路径（`replicationFeedSlaves`），一个在命令路径（`replicaofCommand`）；`syncWithMaster` 与 `replicationCron` 是连接的生命周期，`addReplyReplicationBacklog` 是「部分重同步时把 backlog 直接接给副本输出缓冲」的地方。

## 怎么实现的

### 主节点侧：一条写命令如何变成复制流

`replicationFeedSlaves` 的函数体按固定顺序做这些事。

**1. 参数断言。** 函数第一行是 `serverAssert(dictid == -1 || (dictid >= 0 && dictid < server.dbnum))`。`dictid == -1` 表示这条命令不触碰键空间，函数上方的注释举例是 `PING` 与 `REPLCONF`——这种情况不需要复制 `SELECT`。

**2. 两条早退路径。**

- `if (server.masterhost != NULL) return;`：本节点自己是副本。源码注释给的理由是：非顶层主节点只做代理，把从主节点收到的流原样转发给下游，好让下游副本**对外宣告与顶层主相同的 replication ID**（因为它共享同一份复制历史、同一份 backlog 与同一组偏移）。这条路径由 `replicationFeedStreamFromMasterStream` 承接，它把收到的原始字节直接喂进自己的复制缓冲区，不重新序列化。
- `if (server.current_client && server.current_client->flags & CLIENT_MASTER) return;`：当前命令的来源客户端就是主节点连接（`CLIENT_MASTER`），说明这条命令本身是从主节点转发来的，再序列化一遍就是多余。函数上方的注释补充：槽位原子迁移期间同样走代理。

**3. 无副本且无 backlog 的早退。** `if (server.repl_backlog == NULL && listLength(slaves) == 0)` 时只把 `server.master_repl_offset` 加 1 就返回。源码注释解释：这个偏移即使没有复制活动也要推进，因为 AOF 的 fsync 追踪依赖它；并注明「如果 AOF 也关掉了，这段代码不会走到」。

**4. 先装副本的写通道，再喂数据。** `prepareReplicasToWrite()` 的位置被源码注释明确约束：必须在把复制流喂进全局复制缓冲**之前**调用，因为 `prepareClientToWrite` 里的 `clientHasPendingReplies` 会访问全局复制缓冲做判断。`prepareReplicasToWrite` 遍历 `server.slaves`，先用 `canFeedReplicaReplBuffer` 过滤，排除四类副本：只想要 RDB 的（`CLIENT_REPL_RDBONLY`）、槽迁移目标（`CLIENT_ASM_MIGRATING`）、还在等 BGSAVE 开始或等 RDB 通道的（`SLAVE_STATE_WAIT_BGSAVE_START` / `SLAVE_STATE_WAIT_RDB_CHANNEL`）、以及即将被关闭的（`CLIENT_CLOSE_ASAP`）。通过筛选的调 `prepareClientToWrite`，成功则计数。

**5. 按需补一条 SELECT。** 只有 `dictid != -1` 且 `server.slaveseldb != dictid` 时才补。db 号小于 `PROTO_SHARED_SELECT_CMDS`（`src/server.h` 里定义为 10）时直接复用预生成的 `shared.select[dictid]`；否则现场拼 `"*2\r\n$6\r\nSELECT\r\n$<len>\r\n<id>\r\n"`。补完后调 `clusterSlotStatsDecrNetworkBytesOutForReplication` 把这段字节从按槽统计的网络流出里扣掉——源码注释说明 SELECT 不属于任何槽，但写入复制缓冲的过程把它算进去了，所以要抵消。写完更新 `server.slaveseldb = dictid`。

**6. 序列化命令本身。** 用 `replBufWriter` 这个批量写结构（`src/replication.c` 内定义，注释写明「数据写入只是 memcpy 进尾部块，全部记账推迟到 `replBufWriterEnd`」）先写多 bulk 计数 `*<argc>`，再逐参数写 `$<len>` 与内容。长度头走 `replBufWriterAppendBulkLen`：值落在 `OBJ_SHARED_BULKHDR_LEN`（`src/server.h` 里定义为 32）以内时直接取预建的 `shared.bulkhdr` / `shared.mbulkhdr` 表项，否则手工格式化。参数对象若 `encoding == OBJ_ENCODING_INT`（共享整数对象），用 `ll2string` 转成十进制文本写入——因为对象里存的是 `long` 的二进制内存，直接写出去从库无法解析。

**7. 偏移推进与引用维护（发生在 `replBufWriterEnd`）。** `server.master_repl_offset += wr->total_len`、`server.repl_backlog->histlen += wr->total_len`；随后遍历副本，把还没建立引用的副本的 `ref_repl_buf_node` / `ref_block_pos` 指向本次写入的起点块并增加该块引用计数；只有当本次分配了新块时才调 `closeClientOnOutputBufferLimitReached` 检查副本的输出缓冲上限。若本次新分配了块，还会调 `incrementalTrimReplicationBacklog(REPL_BACKLOG_TRIM_BLOCKS_PER_CALL)` 增量裁剪 backlog（该常量在 `src/server.h` 里定义为 64）。

**真实 caller（谁会调它）。** 一共四处：`src/server.c` 的 `propagateNow`（`PROPAGATE_REPL` 分支，即写命令执行后的传播登记点）；`src/server.c` 的 `sendGetackToReplicas`（上一轮有客户端在等复制确认，向副本索取 ACK）；`src/replication.c` 的 `replicationCron`（保活 PING，见下）；`src/rdb.c` 的 RDB 载入路径（载入时把已过期的键补一条 `DEL`/`UNLINK` 传播给副本）。另有 `src/debug.c` 的 `DEBUG replicate` 与 `src/cluster_asm.c` 的槽迁移路径会直接调用它。

### 副本侧：`REPLICAOF` 如何切换身份

`replicaofCommand` 先做三道门禁：集群模式下直接回 `"REPLICAOF not allowed in cluster mode."`（注释说明集群模式用当前节点地址自动配置复制）；故障转移进行中回 `"REPLICAOF not allowed while failing over."`；若客户端本身带 `CLIENT_SLAVE` 标记则回 `"Command is not valid when client is a replica."`——源码注释给的理由是：这条命令会 flush 掉所有副本的连接，而当前客户端也在其中。

参数上，主机名原样取 `c->argv[1]->ptr`，端口用 `getRangeLongFromObjectOrReply` 校验落在 0–65535。若当前已连着同一个 host:port，函数不做任何动作，回 `"+OK Already connected to specified master\r\n"`。

`REPLICAOF NO ONE`（大小写不敏感）走 `replicationUnsetMaster`：它先把 `server.masterhost` 置空再 `freeClient(server.master)`，源码注释解释了这个顺序——`freeClient` 会触发 `replicationHandleMasterDisconnection`，而后者可能在函数内部直接发起重连。随后调 `shiftReplicationId()`（注释：从主节点继承来的复制 ID 在当前偏移之前作为次 ID 保留，同时生成新的复制 ID 继续新的复制历史）、`disconnectSlaves()`（注释：副本必须知道复制 ID 变了，但因为它们仍能部分重同步，重连会很快）、把 `server.repl_state` 置为 `REPL_STATE_NONE`、把 `server.slaveseldb` 置为 -1（注释：保证新的主节点会以一条 SELECT 开始复制流），并把 `server.repl_no_slaves_since` 设为当前时间。

`REPLICAOF host port` 走 `replicationSetMaster`：它同样先释放旧主客户端，再置 `server.masterhost`——源码注释强调「必须在 `freeClient` 之后设置 `masterhost`」，理由与上面相同。若本实例原本是主（`was_master`），会先 `replicationDiscardCachedMaster()` 再 `replicationCacheMasterUsingMyself()`，注释写明这是为了之后能用新主节点做 PSYNC。它**不会**断开已有的下游副本——注释说它们有可能与新主做部分重同步，只有在复制 ID 变化或全量同步完成时才会被断开以强制重同步。最后它把 `server.repl_state` 置为 `REPL_STATE_CONNECT`、清零同步尝试计数、记日志 `"Connecting to MASTER %s:%d"`，并调 `connectWithMaster()`。

`connectWithMaster` 走非阻塞连接：`connCreate` 后 `connConnect(server.el, connTypeOfReplication())` 连到 `masterhost:masterport`，连接回调是 `syncWithMaster`；失败则记 `"Unable to connect to MASTER: %s"`、关连接、返回 `C_ERR`；成功则置 `server.repl_state = REPL_STATE_CONNECTING` 并记 `"MASTER <-> REPLICA sync started"`。

### 副本侧：握手、连接维护与偏移推进

**握手状态机在 `syncWithMaster` 里。** 它按 `server.repl_state` 逐段推进：连上后先发 `PING`，接受的有效回复只有 `+` 开头（源码注释说明老版本 Redis 用的是 `"operation not permitted"`，所以 `-NOPERM`、`-ERR operation not permitted` 也放行）；随后在 `REPL_STATE_SEND_HANDSHAKE` 段依次发出：需要时 `AUTH`（带 `masteruser` 时发用户名+密码）、`REPLCONF listening-port`、`REPLCONF ip-address`（仅当配了 `slave-announce-ip`）、`REPLCONF rdb-no-compress 1 rdb-no-checksum 1`（仅当走 diskless load，注释说这样能加快 RDB 交付与载入）、`REPLCONF compression <level>`（仅当 `repl-compression` 大于 0 且连接有可用的 IO 线程，否则记日志说明不请求）、以及 `REPLCONF capa eof capa psync2`（外加 RDB 通道能力）。之后才是 PSYNC。

**部分/全量同步的判据在 `slaveTryPartialResynchronization`。** 有缓存主客户端时用它的 replication ID 与 `reploff+1` 发 `PSYNC <replid> <offset>`，否则发 `PSYNC ? -1` 并记日志 `"Partial resynchronization not possible (no cached master)"`。主节点的三种回复各有分支：`+FULLRESYNC` 解析出新 replid 与初始偏移；`+RDBCHANNELSYNC` 表示部分同步不可行、改走专用 RDB 通道；`+CONTINUE` 表示部分同步被接受——此时若主节点的复制 ID 变了，副本把旧 ID 存为 `replid2`、把 `second_replid_offset` 设为当前偏移加一，并 `disconnectSlaves()` 通知自己的下游。

**偏移回报。** 副本侧 `replicationSendAck` 发 `REPLCONF ACK <reploff>`，当 `server.fsynced_reploff != -1` 时还附带 `FACK <fsynced_reploff>`。主节点侧由 `replconfCommand` 的 `ack` 分支接收：只有带 `CLIENT_SLAVE` 标记的客户端才被接受，且 `c->repl_ack_off` 只在「新值大于旧值」时前进（单调不回退），`fack` 同理更新 `c->repl_aof_off`；最后把 `c->repl_ack_time` 置为当前时间，这就是超时判定用的时间戳。

**连接维护在 `replicationCron` 里（函数注释写明「called 1 time per second」）。** 它依次处理：连接超时的副本侧检查（处于 `REPL_STATE_CONNECTING` 或握手中且 `time(NULL)-server.repl_transfer_lastio` 超过 `server.repl_timeout` → 记 `"Timeout connecting to the MASTER..."` 并 `cancelReplicationHandshake(1)`）；全量传输超时（`REPL_STATE_TRANSFER` 且同样超过 `repl_timeout` → 记 `"Timeout receiving bulk data from MASTER..."`）；`repl_state` 回到 `REPL_STATE_CONNECT` 时重连；给副本发保活 PING（条件是本实例不是副本、有副本、且距上次发复制流已超过 `server.repl_ping_slave_period`——该配置项在 `src/config.c` 里默认值为 10 秒）；给等待 BGSAVE 的副本写一个换行保活（注释说明这类副本只收代理数据，没有显式 ping，以免改动复制偏移）；断开僵死副本（在线状态副本的 `repl_ack_time` 超过 `repl_timeout` 就 `freeClient`；磁盘化全量同步的副本在 `SLAVE_STATE_WAIT_BGSAVE_END` 阶段也检查部分写超时）；最后在没有副本且空闲超过 `repl_backlog_time_limit` 时回收 backlog（注释详细解释了为什么必须同时 `changeReplicationId()` 与 `clearReplicationId2()`：否则旧主与新主可能持有相同 replid，导致后续 PSYNC 接受却数据不一致）。

保活 PING 走的就是 `replicationFeedSlaves(server.slaves, -1, ping_argv, 1)`——`dictid` 传 -1 表示它不触碰键空间、也不需要 SELECT。但源码注释指出：集群手动故障转移进行中不发这个 PING，因为它会改动主从双方的复制偏移，与 `mf_master_offset` 记录的状态对不上。

### `replicationFeedSlaves` 收到的命令从哪里来

真实调用点只有几处，都在 `propagateNow`（`src/server.c` 里）：一个写命令在 `call()` 执行完、`MULTI/EXEC` 里的子命令在 `queueMultiCommand` 提交后，`alsoPropagate` 把要传播的（dbid, argv, argc, target）排进 `server.also_propagate`；`propagateNow` 里 `if (target & PROPAGATE_REPL) replicationFeedSlaves(server.slaves, dbid, argv, argc);` 之后紧接着 `asmFeedMigrationClient(argv, argc)`。除了数据命令，还有两条内部命令走同一个入口：`replicationCron` 里的保活 `PING`（`replicationFeedSlaves(server.slaves, -1, ping_argv, 1)`）与 `sendGetackToReplicas`（`replicationCron` 在 `min-slaves` 相关路径上发的 `REPLCONF GETACK *`）。`propagateNow` 的注释说明 `dbid == -1` 的约定：它表示这条命令不需要 `SELECT`——`server.c` 里 `PING` 就按这个传。

### 缓冲块的生命周期

分配在 `replBufWriterAllocBlock`：`size_t limit = max(server.repl_backlog_size/16, PROTO_REPLY_CHUNK_BYTES)`，`bsize = min(max(hint, PROTO_REPLY_CHUNK_BYTES), limit)`，分配 `sizeof(replBufBlock) + bsize` 并把 `zmalloc_usable` 给到的可用多出来的字节也算进 `size`（减少碎片浪费）。新块 `repl_offset = server.master_repl_offset + wr->total_len + 1`——写入开始前偏移的下一字节。释放发生在 `incrementalTrimReplicationBacklog` 与副本断开时：`releaseReplicasBuffer` 一类路径按引用计数减一，归零的块从链表头摘掉。`replicationCron` 末尾还有一条自检断言：链表首块必须 `refcount > 0` 且 `<= 副本数 + 1`（backlog 算 1），否则就会 OOM——说明「首块必须有人引用」是这套结构的硬不变式。

### `replicationFeedStreamFromMasterStream` 的补充

中间节点转发主节点的流时走 `feedReplicationBuffer(buf, buflen)`——同样进 `replBufWriter`。它不解析命令、不重新编码，因此下游副本看到的字节与顶层主发出的完全一致。没有 backlog 也没有下游副本时，若本节点是顶层主且 AOF 开着，就把 `master_repl_offset` 加 1（注释：偏移仍要推进，因为 AOF 的 fsync 追踪依赖它）。

### `replicationCron` 的节拍

`serverCron` 里：`if (server.failover_state != NO_FAILOVER) run_with_period(100) replicationCron(); else run_with_period(1000) replicationCron();`——正常每秒一次，故障转移中每 100 毫秒一次以加速握手。函数一开头 `updateFailoverStatus()`，然后依次：连接/握手超时、全量传输超时、`REPL_STATE_CONNECT` 时重连、`replicationCronRunMasterClient()`（副本侧主客户端超时与定时 `REPLCONF ACK`）、给副本发保活 `PING`（条件：本节点非副本、有副本、且距上次 `repl_stream_lastio` 超过 `repl_ping_slave_period`，默认 10 秒）、给预同步阶段的副本写一个换行保活（不进偏移）、踢掉确认超时的在线副本与全量同步卡住的副本、无副本超过 `repl_backlog_time_limit`（默认 3600 秒）时释放 backlog（释放前先 `changeReplicationId()` 并 `clearReplicationId2()`，注释详细解释了为什么必须两个都做）、最后 `refreshGoodSlavesCount()`。

## 一次操作里数据怎么变

### 一次 `SET` 的字节流

假设 `master_repl_offset` 当前是 1000、`backlog->offset` 是 900、`histlen` 是 100，尾块 `used` 是 1000 而 `size` 是 65536（未写满）。`SET foo bar` 变成 RESP：`*3\r\n`（4 字节）+ `$3\r\nSET\r\n`（10 字节）+ `$3\r\nfoo\r\n`（10 字节）+ `$3\r\nbar\r\n`（10 字节）= 34 字节；因为上一次 SELECT 的库号不同，还会先加一条 `*2\r\n$6\r\nSELECT\r\n$1\r\n0\r\n`（22 字节）。这 56 字节被 `memcpy` 到 `tail->buf + used`，`tail->used` 变成 1056。结束时的 `End` 把 `master_repl_offset` 从 1000 变到 1056、`histlen` 从 100 变到 156；两个副本此前都没有 `ref_repl_buf_node`（假设它们刚从全量同步转 ONLINE），于是各把 `ref_repl_buf_node` 设成这块、`ref_block_pos` 设成 1000，块的 `refcount` 从 1（backlog）变到 3（backlog + 两个副本）。没有分配新块，所以这次不裁剪、也不查输出缓冲上限。

### 一次断线重连：部分重同步

副本以 `PSYNC <replid> 1057` 回来，主节点判 `replid` 相同、`1057` 落在 `[backlog->offset, backlog->offset + backlog->histlen)` 里，于是走 `addReplyReplicationBacklog(c, 1057)`：`skip = 1057 - 900 = 157`，索引里查到包含偏移 1057 的块，从该块内偏移 157 处开始把 backlog 剩余字节接给副本输出缓冲，副本接着往下读。若副本要的偏移小于 `backlog->offset`（已经被裁掉）或者 `histlen == 0`，它得不到部分重同步，只能走全量。

### 一次全量同步的前后

主节点为它起 `BGSAVE` 之前，会先调 `replicationSetupSlaveForFullResync(slave, psync_initial_offset)`：把 `slave->psync_initial_offset` 记为「全量快照对应的主节点偏移」、`replstate` 改 `SLAVE_STATE_WAIT_BGSAVE_END`、`server.slaveseldb = -1` 强制下一条增量命令带 SELECT；并回 `+FULLRESYNC <replid> <offset>`。RDB 发完之后，副本进入在线，主节点从 `psync_initial_offset` 起把它从复制缓冲里补齐差异。
### 一次裁剪：为什么「有了引用就不裁」

假设 `repl_backlog_size` 是 1 MB，`histlen` 已经涨到 1.2 MB，链表头是块 A（`refcount == 1`，只有 backlog 自己引用）。`incrementalTrimReplicationBacklog(64)` 看到 `histlen > repl_backlog_size`，再检查两件事：链表长度是否大于 1（否则直接 break，**永远不会裁到一块都不剩**）；链首块 `refcount` 是否等于 1（否则说明有副本的读取起点还停在这里，break）。两关都过，就把 `refcount` 减到 0、`histlen -= 块大小`、把 `backlog->ref_repl_buf_node` 挪到下一块并给下一块加一个引用，同时把该块的偏移条目从 `blocks_index` 里删掉，最后把这块从链表头摘掉（内存交还分配器）。循环最多做 64 次就停。如果这段里恰好有一个副本的 `ref_repl_buf_node` 还指着块 A，那么整轮裁剪一次都不做，backlog 继续越长越大——这就是注释里说的「隐式地把 backlog 撑大，以换取尽可能多的部分重同步机会」。

## 边界与常见误解

1. **「每条命令写给每个副本一份」——不是。** 只有一份全局缓冲 `server.repl_buffer_blocks`，每个副本只持有对这个缓冲的一个引用（`ref_repl_buf_node` + `ref_block_pos`），真正的字节搬运发生在每个副本自己的写处理器里。
2. **「副本是从 socket 里直接读到主节点写的」——副本确实从 socket 收字节，但主节点不是对每个副本单独序列化命令。** `replicationFeedSlaves` 只序列化一次，然后让所有副本共享。
3. **「中间节点（从节点的从节点）会把命令重新序列化一遍」——不会。** `replicationFeedSlaves` 第一行就判 `if (server.masterhost != NULL) return;`，中间节点走 `replicationFeedStreamFromMasterStream` 把从主节点收到的**原始字节**原样喂进自己的缓冲，所以下游副本宣告的是与顶层主相同的复制 ID 与偏移。
4. **「来自主节点的命令还会再被传播一次」——不会。** 当前客户端带 `CLIENT_MASTER` 时直接 return，避免把同一个命令从主节点再「序列化转发」一遍（转发走的是 `replicationFeedStreamFromMasterStream`）。
5. **「SELECT 命令每条都写」——不是。** 只在 `dictid != -1` 且与 `server.slaveseldb` 不同时补一条；`dictid == -1` 用于 `PING`、`REPLCONF` 这类不碰键空间的命令，不写 SELECT。
6. **「`replicationFeedSlaves` 就是写 socket」——不是。** 它只写内存缓冲并装引用；真正把字节写给副本发生在事件循环的写处理器里。
7. **「backlog 的裁剪是一刀切」——是增量、且会被引用卡住。** `incrementalTrimReplicationBacklog` 每次最多裁 `REPL_BACKLOG_TRIM_BLOCKS_PER_CALL`（64）块；只要首块 `refcount != 1` 就停手，哪怕 `histlen` 已经超过 `repl_backlog_size`。
8. **「buffer 里的块大于配置值就会被切」——`replBufWriterAllocBlock` 按块大小上限（`repl_backlog_size/16` 与 `PROTO_REPLY_CHUNK_BYTES` 取大）切，块不大于上限，避免出现一块大到无法裁剪。**
9. **「`REPLICAOF` 在集群模式可以用」——不能。** `replicaofCommand` 在 `server.cluster_enabled` 时直接回 `REPLICAOF not allowed in cluster mode.`；故障转移中回 `REPLICAOF not allowed while failing over.`；当前客户端自己是副本也拒绝。
10. **「`REPLICAOF` 会立即断开所有副本」——不。** 代码注释：它不会断开已有的下游副本（「may be able to partially resync with the new master」），只有复制 ID 变化或全量同步完成时才断开它们。不过 `REPLICAOF` 本身有「flush all slaves」的注释。

## 关键取舍

**源码事实：** 复制流是**命令级**而非数据级的——主节点不复制键值，而是复制命令的 RESP 字节；这意味着副本必须能重放同样的命令才能得到同样的结果。**源码事实：** 副本不直接消费主节点的 socket，而是共享一份全局复制缓冲区，各自用块引用计数标记读取位置（`ref_repl_buf_node` / `ref_block_pos`），因此多个副本的读取进度彼此独立。**源码事实：** backlog 的裁剪是**增量**的：`incrementalTrimReplicationBacklog` 每次最多释放 `REPL_BACKLOG_TRIM_BLOCKS_PER_CALL`（64）个块，源码注释说明原因是「若副本断开时需要一次释放很多块，会花很久并冻结服务端」。**源码事实：** 引用计数阻止裁剪——源码注释写明：只要还有副本引用第一个缓冲块，就不裁剪 backlog，即使此时 backlog 实际大小已经超过配置值；这等于「隐式地把 backlog 撑大」以换取尽可能多的部分重同步机会。**源码事实：** `replicationFeedSlaves` 写共享整数对象时会转成十进制文本，而不是直接写 `long` 的内存。**源码事实：** 保活 PING 与给预同步副本写的换行都刻意区分：前者走正常复制流会改动偏移，后者是带外数据不影响偏移。

**架构推论：** 用「全局缓冲 + 每副本独立引用」代替「主节点为每个副本单独维护一份队列」，把 N 个副本的内存占用从 O(N×数据量) 降到 O(数据量 + N×块引用)，代价是多了一层引用计数与裁剪逻辑，也带来了「有副本引用时 backlog 撑大」的不可预测内存占用。**架构推论：** 命令级复制把一致性责任推给了副本的执行环境：副本重放命令时若读到不同的键空间状态，就会与主节点分叉。Redis 用「单线程 + 相同命令序列」来保证两者一致，这套前提在主核的多写者引擎里不成立——主核若要复制，不能照搬命令流。**架构推论：** `replicaofCommand` 把「身份切换」做成一条命令而不是配置项，意味着切换是运行期可逆的；代价是切换瞬间的复制流是不连续的，需要靠 PSYNC/backlog 去缝合。**架构推论：** 把超时判定集中在 `replicationCron` 而不是分散在事件回调里，好处是判定口径统一（都用 `server.unixtime` 秒级时间戳），代价是最坏要等一个 cron tick 才发现僵死连接。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/replication.c` | `replicationFeedSlaves` | 主节点侧的写命令传播入口：早退判定、补 SELECT、序列化命令、推进偏移与副本引用 |
| `src/replication.c` | `replicaofCommand` | `REPLICAOF` / `SLAVEOF` 命令实现：门禁校验、切换主从身份 |
| `src/replication.c` | `prepareReplicasToWrite` / `canFeedReplicaReplBuffer` | 给可喂数据的副本装写处理器，并排除只想拿 RDB 的、槽迁移目标、等 BGSAVE 的与即将关闭的副本 |
| `src/replication.c` | `replBufWriterBegin` / `replBufWriterAppend` / `replBufWriterEnd` | 一次命令的批写：记录起始块与块内位置、memcpy、结束时推进偏移并装引用、裁剪 backlog |
| `src/replication.c` | `feedReplicationBuffer` / `replicationFeedStreamFromMasterStream` | 把字节喂进全局缓冲；后者是中间节点原样转发主节点字节流的路径 |
| `src/replication.c` | `addReplyReplicationBacklog` / `createReplicationBacklogIndex` / `rebaseReplicationBuffer` | 部分重同步时按偏移从 backlog 取数：稀疏索引定位 + 沿链表找块；重对齐所有块偏移 |
| `src/replication.c` | `incrementalTrimReplicationBacklog` | 增量裁剪：最多 64 块、链首被引用就停 |
| `src/replication.c` | `syncWithMaster` / `slaveTryPartialResynchronization` / `connectWithMaster` | 副本侧握手与 PSYNC 判全量/部分 |
| `src/server.h` | `replBufBlock` / `replBacklog` | 全局复制缓冲的块与 backlog 视图的结构定义 |

## 参考

- [Redis 源码：replication.c](https://github.com/redis/redis/blob/unstable/src/replication.c)
- [Redis 文档：复制](https://redis.io/docs/latest/operate/oss_and_stack/management/replication/)
- [Redis 文档：PSYNC 部分重同步](https://redis.io/docs/latest/commands/psync/)
- [Redis 命令：REPLICAOF](https://redis.io/docs/latest/commands/replicaof/)
- [Redis 命令：PSYNC](https://redis.io/docs/latest/commands/psync/)
- [Redis 命令：REPLCONF（ACK/FACK 的载体）](https://redis.io/docs/latest/commands/replconf/)

## 与主核 / AI 的关系

Redis 的复制是**单写者 + 命令流**模型：一致性来自「只有主节点执行写命令，副本重放同一条命令流」。主核是多写者引擎，写可以来自任意会话与任意节点，不存在「一个主节点产生唯一命令序列」的前提，因此不能照搬这套传播机制；主核若做复制，更可能复制 WAL 记录或带版本戳的数据版本，而不是重放命令。

AI 侧若用 Redis 做向量缓存的副本读扩展，复制延迟会直接表现为「主库刚写入的向量在副本上暂时查不到」。Redis 本身给的一致性保证是**最终一致**且**不保证副本读到的一定是最新**——`repl_ack_off` 与 `master_repl_offset` 的差值正是这个滞后的度量，运维时应盯这个差值而不是假设副本强一致。另外，命令级复制意味着副本会重放主节点执行过的**所有**写命令，包括那些业务上并不希望被副本执行的副作用（如本地文件写入），这类副作用在主核的多租户场景里需要额外的写入抑制标记。

对 AI 侧还有一层：向量写入常通过 `HSET` 或 `FT.ADD` 一类命令进入 Redis，复制流里是这些**命令本身**，而不是最终嵌入向量。若嵌入计算在客户端做、结果以浮点数组写入，复制流里的字节就包含这些浮点数文本，增大复制流量；若在服务端模块里做，复制流里却是模块内部结果写回的命令序列——两者对带宽与 CPU 的影响完全不同，估容量时要看清是哪种。