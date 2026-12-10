---
project: aerospike
feature: replica-write-ack
title: 复制写入与 ack 等待时序：一次写为什么要等齐所有人
page_type: feature
schema_version: 2
refs:
  - path: as/src/transaction/write.c
    symbols: [as_write_start, write_master, start_write_repl_write, start_write_repl_write_forget, write_repl_write_cb, write_timeout_cb, send_write_response, write_dup_res_start_cb]
  - path: as/src/transaction/replica_write.c
    symbols: [repl_write_make_message, repl_write_setup_rw, repl_write_reset_replicas, repl_write_handle_op, repl_write_handle_ack, send_repl_write_ack, pack_info_bits, drop_replica]
  - path: as/include/transaction/rw_request.h
    symbols: [rw_request, dest_nodes, dest_complete, wait_queue_head, wait_queue_depth, repl_write_cb, timeout_cb, response_db, n_dest_nodes, rw_request_release]
  - path: as/src/transaction/rw_utils.c
    symbols: [send_rw_messages, send_rw_messages_forget, pickle_all]
  - path: as/src/transaction/rw_utils_ce.c
    symbols: [set_replica_destinations, sufficient_replica_destinations, finished_replicated, finished_not_replicated, repl_write_should_retransmit_replicas, repl_write_send_confirmation]
  - path: as/include/transaction/rw_utils.h
    symbols: [respond_on_master_complete, will_replicate, repl_write_should_retransmit_replicas]
  - path: as/src/transaction/rw_request_hash.c
    symbols: [rw_request_hash_fn, rw_request_hash_insert, handle_hot_key, run_retransmit, retransmit_reduce_fn, rw_msg_cb, RW_MSG_SCRATCH_SIZE]
  - path: as/include/transaction/rw_request_hash.h
    symbols: [rw_msg_field, RW_OP_REPL_WRITE, RW_OP_WRITE_ACK, RW_INFO_NO_REPL_ACK, rw_request_hkey, NUM_RW_FIELDS]
  - path: as/include/base/transaction_policy.h
    symbols: [AS_WRITE_COMMIT_LEVEL_MASTER, AS_WRITE_COMMIT_LEVEL_ALL, PROTO_COMMIT_LEVEL, TR_WRITE_COMMIT_LEVEL]
  - path: as/src/fabric/partition.c
    symbols: [as_partition_get_other_replicas, as_partition_reserve_replica, as_partition_reserve_write, partition_reserve_lockfree]
  - path: as/include/fabric/partition.h
    symbols: [as_partition, as_partition_reservation, AS_PARTITION_RESERVATION_INIT, as_partition_getid]
  - path: as/include/base/transaction.h
    symbols: [as_transaction, AS_TRANSACTION_HEAD_SIZE, AS_TRANSACTION_FLAG_SWITCH_TO_COMMIT_ALL, as_transaction_copy_head]
  - path: as/src/base/transaction.c
    symbols: [as_transaction_init_from_rw, as_transaction_init_head_from_rw]
  - path: as/src/base/record.c
    symbols: [as_record_replace_if_better]
  - path: as/src/base/thr_tsvc.c
    symbols: [transaction_ttl]
  - path: as/src/base/cfg.c
    symbols: [transaction_retry_ms, transaction_max_ns]
  - path: as/src/storage/storage.c
    symbols: [as_storage_overloaded]
  - path: as/include/fabric/fabric.h
    symbols: [as_fabric_send, AS_FABRIC_CHANNEL_RW, AS_FABRIC_SUCCESS]
  - path: as/include/base/health.h
    symbols: [AS_HEALTH_NS_REPL_LAT, as_health_sample_replica_write, as_health_add_ns_latency]
---

# 复制写入与 ack 等待时序：一次写为什么要等齐所有人

## 先讲个场景

凌晨两点，一个订单状态被改成了「已发货」。客户端连的只是三台机器里的一台，另外两台在不同机架上。如果这台机器在返回成功之后的第 200 毫秒掉电，而第二台还没来得及写下去，重启后集群会发现同一个订单在两个副本上有两个版本：一个说已发货，一个说还在出库中。用户刷新一下页面，看到的是「还在出库」。

这不是「复制没做」的问题——复制肯定做了。问题是**「什么时候算复制完成」**这件事没有定义清楚。你可以让 master 一写完就回客户端，也可以等所有副本都确认，还可以等一部分。三种做法在代码路径上是同一个函数里的三个分支，但在故障时的行为差别大到能决定一次促销事故的定性。

更麻烦的是，等待这件事本身有代价。等齐所有人，就得等最慢的那一个：可能是一台正在做 defrag 的机器，可能是一条被交换机丢掉的 ack，也可能是某个副本的分区正在迁移、暂时没有资格接写。你要给这个等待设一个上限，不能让客户端挂在那里；一旦设了上限，就必须回答「等不到怎么办」——回超时？还是回成功但悄悄降级？还是重传一遍再等？

Aerospike 的答案集中在 `rw_request` 这一个结构上：它把一次写从「本地提交完了」变成「所有目标副本都回话了」，用一个目标数组、一个完成位图和一个 5 毫秒一圈的重传线程来收敛这堆异步事件。这一页要讲的就是这条链：目标从哪来、消息怎么发出去、ack 怎么被识别和计数、等不齐的时候谁先动手。

**如果你的系统里也有「一次写要落到 N 个地方」的需求，这条链几乎可以照抄**——它处理的每一个细节（乱序、重复、迟到、目标变更、超时与回调的竞态）在任何多副本系统里都会出现，只是大多数实现把它们藏在了「反正有重传」这句话后面。

## 一句话职责

`rw_request` 是一次写的跨节点账本：它记下这张写要发往哪几个副本、谁已经回过话，并保证客户端只收到一个响应——要么全部到位，要么在事务截止时间到达时明确失败。

## 机制是什么

### 它解决什么

三个具体问题：

1. **把一次本地提交扩展成一次集群提交**。`write_master` 只管本地：拿记录锁、改 bin、写存储、把 pickled 记录留下副本。之后是否算「写成功」，由 `rw_request` 的 `n_dest_nodes` 决定。本地提交和集群提交被切成两段，中间只有一个交接点——`set_replica_destinations`。
2. **把 N 个乱序异步事件收敛成一个同步返回**。每个副本独立回 ack，到达顺序和发出顺序无关，还可能重复、可能来自已经过期的上一笔事务。`dest_complete[]` 这一排布尔位负责「去重 + 计数」，只有最后一位被置上时才触发一次回调。
3. **让「等多久」和「等谁」都能被配置而不改代码**。客户端用 commit level 选「等 master」还是「等全部」，服务端用 `transaction-max-ms` 给等待设上限，用 `transaction-retry-ms` 决定重传间隔。三个旋钮各自独立，走的是同一条状态机。

### 它不解决什么

四条明确的边界，每一条都对应真实的使用事故：

- **不解决跨分区原子性**。一次写只落在一个分区上（分区由 digest 的低 12 位决定），所以一个 `rw_request` 只对应一把分区预留、一棵索引树。想「一个事务改两个 key 要么都成要么都不成」，这层没有。
- **不解决读的线性一致**。等齐 ack 只证明写到了，读路径另有自己的判定（副本 ping、重复解析）。写完立刻从另一个节点读，能不能读到新值取决于读一致性设置，不取决于这里的 ack。
- **不解决 master 本地提交失败后的回滚**。副本写是在 master 已经落盘之后才发的；如果某个副本因为存储过载拒绝（回 `AS_ERR_DEVICE_OVERLOAD`），master 不会撤销自己的写入，只是把这次事务判成失败。后续靠重复解析和迁移把版本拉齐。
- **不解决 ack 携带数据**。`RW_OP_WRITE_ACK` 只带命名空间序号、digest、事务号和结果码，不带记录内容。所以 ack 无法被用来做「顺便把值推给别的副本」这类优化。

### 上下游是谁

- **上游**：`as_write_start` 决定要不要进入复制阶段（有没有副本目标、要不要等 ack）；`TSVC` 线程在入队时按消息里的 `transaction_ttl` 或全局 `transaction-max-ms` 算出 `end_time`，这是所有等待的硬截止。
- **下游**：`as_fabric_send` 把消息塞进 `AS_FABRIC_CHANNEL_RW` 通道；对端 `rw_msg_cb` 按 `RW_FIELD_OP` 分派到 `repl_write_handle_op`，落盘后回 `RW_OP_WRITE_ACK`，本端 `repl_write_handle_ack` 收口。
- **邻居**：`rw_request_hash` 既做「同 key 请求排队」（热点 key 的第二笔写挂在第一笔的 `wait_queue` 上），又做「ack 反查」（ack 只带 digest 和 tid，必须靠哈希找回是哪本账）。

<figure class="wiki-viz" data-viz="replica-write-ack-sequence" data-kind="sequence-diagram" data-title="一次写从本地提交到 ack 收齐的六个阶段"></figure>

## 数据结构长什么样

### rw_request：和 as_transaction 同构的前 64 字节

`rw_request` 的开头刻意抄了 `as_transaction` 的字段顺序，注释里写着 `Matches as_transaction` 与 `End of as_transaction look-alike`：

```c
struct cl_msg_s* msgp;
uint32_t msg_fields;
uint8_t origin;
uint8_t from_flags;
union { void* any; struct as_file_handle_s* proto_fd_h; ... } from;
union { uint32_t any; uint32_t batch_index; uint32_t proxy_tid; } from_data;
cf_digest keyd;
uint64_t start_time;
uint64_t benchmark_time;
```

这不是巧合，是为了能让 `as_transaction_init_from_rw` 在回调里**零拷贝地把账本还原成一个事务**：`as_transaction_init_head_from_rw` 逐字段拷贝，然后把 `rw->from.any` 置空（表示事务的归属权转移给了回调），`as_transaction_init_from_rw` 再补上 `rsv`、`end_time`、`generation`、`void_time`、`last_update_time`。还原之后 `send_write_response` 才有一份完整的事务可以用来拼响应。

`as_transaction` 的注释把这条边界写得很直白：`//<><><><><><><><><><><> 64 bytes <><><><><><><><><><><>`，而 `AS_TRANSACTION_HEAD_SIZE` 正是 `offsetof(as_transaction, rsv)`。**队列里排队的只有这 64 字节**——热点 key 排队的元素是一个 `uint8_t tr_head[AS_TRANSACTION_HEAD_SIZE]` 加一个 next 指针，消息体和分区预留都不进队列。

<figure class="wiki-viz" data-viz="replica-write-ack-slots" data-kind="collection-state" data-title="rw_request 的目标表、完成位与等待队列在一次写里的变化"></figure>

### 目标表：dest_nodes 与 dest_complete 各 8 槽

```c
uint32_t n_dest_nodes;
cf_node dest_nodes[AS_CLUSTER_SZ];
bool dest_complete[AS_CLUSTER_SZ];
```

`AS_CLUSTER_SZ` 在 `fabric/hb.h` 里默认是 8。两个数组下标一一对应：`dest_nodes[i]` 是第 i 个目标节点，`dest_complete[i]` 是它有没有回过话。**没有链表、没有动态分配**——集群规模的上限直接烧进了结构体尺寸，代价是一个节点最多算 8 台机器，收益是收 ack 的时候不需要任何查找就能定位到第几位。

同样是 8 长的还有 `as_partition` 里的 `replicas[AS_CLUSTER_SZ]`、`dupls[AS_CLUSTER_SZ]`、`witnesses[AS_CLUSTER_SZ]`。分区的副本名单和这次写的目标名单是两套数组：分区的那个是「集群此刻认为谁该持有这个分区」，`rw_request` 的那个是「这笔写实际发出的目标快照」。**快照会过期**，后面 `repl_write_reset_replicas` 专门处理这件事。

### 线上字段：RW_FIELD_* 枚举与 INFO 位

`rw_msg_field` 枚举决定消息里每个字段的序号，注释第一句就是 `These values go on the wire, so mind backward compatibility if changing`：

```c
typedef enum {
	RW_FIELD_OP, RW_FIELD_RESULT, RW_FIELD_NAMESPACE, RW_FIELD_NS_IX,
	RW_FIELD_GENERATION, RW_FIELD_DIGEST, RW_FIELD_RECORD, RW_FIELD_ORIG_RECORD,
	RW_FIELD_UNUSED_8, RW_FIELD_UNUSED_9, RW_FIELD_TID, RW_FIELD_UNUSED_11,
	RW_FIELD_INFO, RW_FIELD_UNUSED_13, RW_FIELD_UNUSED_14, RW_FIELD_UNUSED_15,
	RW_FIELD_LAST_UPDATE_TIME, RW_FIELD_UNUSED_17, RW_FIELD_UNUSED_18,
	RW_FIELD_REGIME, NUM_RW_FIELDS
} rw_msg_field;
```

注意那几个 `UNUSED_*`：它们不是待用的预留，而是**删掉之后不能改号的占位**。`rw_mt[]` 模板数组必须与枚举一一对应，`COMPILER_ASSERT(sizeof(rw_mt) / sizeof(msg_template) == NUM_RW_FIELDS)` 把它钉死；`RW_MSG_SCRATCH_SIZE` 是 192 字节，接收端按这个大小准备草稿空间。改了枚举顺序，混版本集群就会把 `TID` 读成 `DIGEST`。

`RW_FIELD_INFO` 是一个位图，Aerospike 社区版里真正用到的只有一位：

```c
#define RW_INFO_NO_REPL_ACK 0x0002
```

`pack_info_bits` 在 commit level 为 master 时把它置上，`send_repl_write_ack` 读到这一位就直接 `as_fabric_msg_put`——**连 ack 都不发**。所以「只等 master」不只是本端提前返回，它还让对端省掉一次回程。

### 哈希键：ns_ix 加 digest

```c
typedef struct rw_request_hkey_s {
	uint32_t ns_ix;
	cf_digest keyd;
} __attribute__((__packed__)) rw_request_hkey;
```

键由命名空间序号和 20 字节摘要组成，但**哈希函数只用了摘要里的一段**：

```c
return *(uint32_t*)&hkey->keyd.digest[DIGEST_HASH_BASE_BYTE];
```

四个字节决定桶的分布，另外十六个字节与 `ns_ix` 都不参与散列——它们只负责在桶内区分具体是哪一笔写。这里有一个容易看漏的后果：**桶的散列质量完全由摘要的那一段决定**，而摘要是由客户端对 key 做哈希得到的，所以热点写在哈希层的分布早就定了，服务端改不了。想缓解写热点，只能在应用层打散 key，或者在命名空间上做隔离。

结构体末尾的 `response_db`、`pickle`、`key`、`set_name` 四个字段则是另一类：它们不参与任何判定，只是「等 ack 期间必须活着」的东西。`response_db` 是 `cf_dyn_buf`，`pickle` 与 `key` 都是裸指针加长度，`set_name` 干脆只指向 vmap（注释写着 `points directly into vmap - never free it`）。**这些字段的生命周期由账本本身担保，账本一销毁它们就全部释放**——`rw_request_destroy` 里的释放顺序是 `msgp`、`pickle`、`key`、`response_db`、`dest_msg`，最后才 `as_partition_release` 交还分区预留。

## 怎么实现的

### 入口三道闸

`as_write_start` 在碰索引之前先过三关，每一关都能让事务当场结束：

```c
if (! xdr_allows_write(tr)) { ... AS_ERR_FORBIDDEN ... return TRANS_DONE; }
if (as_storage_overloaded(tr->rsv.ns, 0, "write")) { ... AS_ERR_DEVICE_OVERLOAD ... }
rw_request* rw = rw_request_create(&tr->keyd);
transaction_status status = rw_request_hash_insert(&hkey, rw, tr);
```

第一关是 XDR 过滤（这条写要不要发到远端数据中心），第二关是本地存储队列深度（`n_wblocks_to_flush` 超过 `storage_max_write_q` 就拒绝，margin 传 0，一分不让），第三关是哈希插入——**插入失败并不等于错误**，它意味着同一个 digest 已经有一笔写在飞，这笔要排队。

第三关的细节值得单独看。`rw_request_hash_insert` 用一个 `while` 循环反复 `cf_rchash_put_unique`，失败了就把已有的那本账捞出来加锁，交给 `handle_hot_key`：

- `FROM_READ_TOUCH`：直接回 `AS_ERR_KEY_BUSY`——读时顺带 touch 不必排队，前面那笔写会顺带把 TTL 推上去。
- `FROM_RE_REPL`：插到队头——这是别的节点转来的重放写，必须最先重试。
- 其他（客户端、代理、batch、后台）：检查 `transaction_pending_limit`，超了就回 `AS_ERR_KEY_BUSY`，没超就 `rw_request_wait_q_push`。

`rw_request_wait_q_push` 只拷贝那 64 字节的头，然后把原事务的 `from.any` 和 `msgp` 置空——**排队的那笔写此时已经交出了客户端连接的所有权**，等前一笔完成后由 `rw_request_destroy` 把它们重新塞回服务线程队列（置上 `FROM_FLAG_RESTART`）。这条设计让「同一个 key 的并发写天然串行」，也解释了为什么热点 key 的延迟是「第一笔的延迟 × 排队深度」。

### 本地提交与 pickle

`write_master` 做三件事：拿记录锁、改 bin、写存储。复制相关的代码夹在中间：

```c
if (! set_replica_destinations(tr, rw)) {
	write_master_failed(tr, &r_ref, tree, &rd, AS_ERR_UNAVAILABLE);
	return TRANS_DONE;
}
rd.keep_pickle = rw->n_dest_nodes != 0;
```

先定目标，再决定要不要留 pickled 记录。这块内存是在 `as_storage_record_write` 里真正产生的——存储驱动写完写缓冲之后，如果 `keep_pickle` 为真，就再拷一份出来：

```c
if (rd->keep_pickle) {
	rd->pickle_sz = flat_sz;
	rd->pickle = cf_malloc(flat_sz);
	memcpy(rd->pickle, flat_in_swb, flat_sz);
}
```

所以 pickle **是一次独立的内存分配加一次拷贝，不是复用写缓冲**——写缓冲马上要交给刷盘线程，不可能借出来。接着 `pickle_all` 把这块内存从 `rd` 移交给 `rw`：

```c
if (rd->keep_pickle) {
	rw->pickle = rd->pickle;
	rw->pickle_sz = rd->pickle_sz;
}
```

这一步是真移交（指针搬家，不拷贝）。最后 `repl_write_make_message` 用 `MSG_SET_HANDOFF_MALLOC` 把它交给 fabric 消息，交完立刻 `rw->pickle = NULL`，防止账本析构时重复释放。**总成本是「一次拷贝 + 两次指针移交」，与副本数无关**：两个副本共用同一块 pickle，`msg_incr_ref` 加的是消息引用而不是数据拷贝。

如果目标数为零，`rd.keep_pickle` 就是假，`pickle_all` 什么都不做——单副本命名空间连一次序列化都不花。这是「复制不是免费但也不重复收费」的实现方式。

### 目标从哪来

社区版的 `set_replica_destinations` 只有一行：

```c
rw->n_dest_nodes = as_partition_get_other_replicas(tr->rsv.p, rw->dest_nodes);
return true;
```

`as_partition_get_other_replicas` 加分区锁、遍历 `p->replicas[0 .. p->n_replicas)`、跳过自己、把其余节点拷进调用者给的数组。所以**目标名单 = 分区副本名单减去自己**，顺序就是副本数组的顺序（也就是优先级顺序，`replicas[0]` 是 master）。

注意这个函数是社区版实现，同名函数在企业版里还有一层：检查剩余目标数够不够满足 rack-aware 或强一致的要求，不够就返回假，调用方回 `AS_ERR_UNAVAILABLE`。社区版的 `sufficient_replica_destinations` 直接 `return true`，`finished_replicated`、`finished_not_replicated`、`repl_write_send_confirmation` 都是空函数体——**这几个空壳不是没写完，而是企业版功能的挂载点**。

### 广播：一次消息，N 次发送

```c
for (uint32_t i = 0; i < rw->n_dest_nodes; i++) {
	if (rw->dest_complete[i]) continue;
	msg_incr_ref(rw->dest_msg);
	if (as_fabric_send(rw->dest_nodes[i], rw->dest_msg, AS_FABRIC_CHANNEL_RW) != AS_FABRIC_SUCCESS) {
		as_fabric_msg_put(rw->dest_msg);
		rw->xmit_ms = 0; // force a retransmit on next cycle
	}
}
```

同一份 `dest_msg` 被引用计数 N 次发出去，接收端各自有一份。发送失败只做两件事：还引用、把 `xmit_ms` 清零。**不清零的话，下一次重传要等到 `xmit_ms` 到点；清零等于「下一圈立刻重试」**——重传线程每 5 毫秒一圈（`RETRANSMIT_PERIOD_US`），所以发送失败的实际恢复时间在毫秒级，而不是退避间隔级。

`dest_complete[i]` 在发送循环里当跳过条件，这一点在重传时很重要：已经回过话的副本不会收到第二份。

### 从副本落位

接收端 `rw_msg_cb` 按 `RW_FIELD_OP` 分派，`RW_OP_REPL_WRITE` 进 `repl_write_handle_op`。它先查命名空间，再分两条路：

- **带 digest 不带记录 = drop**。删一条记录不需要传内容，只传 20 字节摘要，接收端 `as_partition_reserve_replica` 拿到预留后 `drop_replica`。
- **带记录 = 正常复制写**。先把消息字段填进 `as_remote_record`（`via = VIA_REPLICATION`、`src = 发送方节点`、`regime`），`as_flat_unpack_remote_record_meta` 解出摘要与元数据，再过一次存储过载检查：`as_storage_overloaded(ns, 192, "replica write")`。

那个 192 是**给副本写留的余量**，源码注释写着 `Replica writes are the last thing cut off when storage is backed up`——同样的队列深度，客户端直写早就被拒了，副本写还能再挤进去 192 个块。这是一条明确的优先级：**宁可让新请求排队，也要让已经在飞的复制落完**，否则 master 和副本会长期分叉。

落位不是「覆盖」，是 `as_record_replace_if_better`，而它内部先用 `as_record_resolve_conflict` 判胜负：

```c
if (! is_create && (result = as_record_resolve_conflict(policy, r->generation,
			 r->last_update_time, (uint16_t)rr->generation, rr->last_update_time)) <= 0) {
	if (rr->via != VIA_REPLICATION || result < 0) { ... return AS_ERR_GENERATION; }
	...
	return AS_ERR_RECORD_EXISTS;
}
```

`as_record_resolve_conflict` 的返回值是「-1 = 左边（本地）赢、1 = 右边（远端）赢、0 = 平」，社区版的策略是 `AS_NAMESPACE_CONFLICT_RESOLUTION_POLICY_LAST_UPDATE_TIME`：先比最后更新时间，平了再比代际。所以两个失败出口要分开看：

- **本地严格更新（`result < 0`）→ 回 `AS_ERR_GENERATION`**，副本保留自己的版本，丢掉这次复制写的内容。
- **完全平局（`result == 0`）→ 回 `AS_ERR_RECORD_EXISTS`**，内容相同不必重写，但仍然把 `as_xdr_submit` 走一遍——注释解释了原因：迁移路径不提交 XDR，所以如果迁移抢在复制写之前把记录搬走了，这里补一次提交才能让远端数据中心不丢这条变更。

两个结果码都会随 ack 回到 master，而 master 收到后都不重试——`repl_write_should_retransmit_replicas` 只对 `AS_ERR_CLUSTER_KEY_MISMATCH` 返回真。理由很硬：重试不会让一个更旧的版本变成更新的版本。真正把两边拉齐的是后续的分区迁移与重复解析。

### ack 逐位收齐

`repl_write_handle_ack` 是一条纯校验流水线，任何一步不合就丢弃，且**丢弃前必须先放引用**：

| 检查 | 不通过时的含义 |
|---|---|
| `RW_FIELD_NS_IX` 存在 | 消息畸形 |
| `RW_FIELD_DIGEST` 可解 | 消息畸形 |
| `RW_FIELD_TID` 存在 | 消息畸形 |
| 哈希里能找到 `rw_request` | 账本已经销毁，这是一条迟到 ack |
| `rw->tid == tid` 且 `!repl_write_complete` | ack 属于同一 digest 的**上一笔**事务，或账本已收尾 |
| `rw->from.any != NULL` | 超时线程先动手了，客户端已经拿到超时 |
| `index_of_node(dest_nodes, node) != -1` | 来自不在目标表里的节点 |
| `!dest_complete[i]` | 这个副本重复回了 |

全部通过之后才是三行实质动作：

```c
rw->dest_complete[i] = true;
as_health_add_ns_latency(node, ns_ix, AS_HEALTH_NS_REPL_LAT, rw->repl_start_us);
for (uint32_t j = 0; j < rw->n_dest_nodes; j++) {
	if (! rw->dest_complete[j]) { ... unlock ... return; }
}
repl_write_send_confirmation(rw);
rw->repl_write_cb(rw);
rw->repl_write_complete = true;
```

`repl_write_complete` 在回调**之后**才置真，这是有意的顺序：回调里会 `as_transaction_init_from_rw` 把账本搬走、发响应、删哈希，如果先置真再回调，中途出问题就再也没人能判断这笔账的状态了。

延迟统计用的是 `rw->repl_start_us` 而不是本次 ack 的时间——它记录的是「这笔写开始复制」的时刻，所以 `AS_HEALTH_NS_REPL_LAT` 这条直方图衡量的是**整轮复制的耗时**，不是单个副本的往返。

### 重传线程与指数退避

全局只有一个重传线程，每 5 毫秒把哈希整个 `reduce` 一遍：

```c
if (now->now_ns > rw->end_time) { rw->timeout_cb(rw); return CF_RCHASH_REDUCE_DELETE; }
if (rw->xmit_ms < now->now_ms) {
	rw->xmit_ms = now->now_ms + rw->retry_interval_ms;
	rw->retry_interval_ms *= 2;
	if (rw->repl_write_cb != NULL) {
		repl_write_reset_replicas(rw);
		repl_write_with_orig(rw);
	}
	send_rw_messages(rw);
}
```

两个判断的顺序很关键：**先判超时再判重传**。所以只要 `end_time` 先到，重传根本轮不到。默认值恰好把这件事摆在明面上：`transaction-max-ms` 默认 1000（`transaction_max_ns` 设成 1 秒），`transaction-retry-ms` 默认 1002，注释写着 `1 second + epsilon, so default timeout happens first`。**出厂配置下，重传永远发生在超时之后，也就是永远不发生**。想让重传真正起作用，必须把 `transaction-max-ms` 调到比 `transaction-retry-ms` 大。

退避是纯翻倍，没有上限也没有抖动：1002、2004、4008……直到 `end_time` 把它截断。单线程 + 全表扫描的结构决定了重传不是精细的定时器，而是「一圈一圈扫过去」，所以注释里特意说明统计计数不需要原子操作（`only one retransmit thread, so no need for atomic increments`）。

### 超时与回调的令牌

ack 回调和超时回调都可能先到，两者都会「结束这笔事务」。仲裁只用一个字段：`rw->from.any`。

```c
static void write_timeout_cb(rw_request* rw)
{
	if (! rw->from.any) return; // lost race against dup-res or repl-write callback
	finished_not_replicated(rw);
	... AS_ERR_TIMEOUT ...
	rw->from.any = NULL; // inform other callback it lost the race
}
```

`as_transaction_init_from_rw` 会把这个指针搬去事务并清空 `rw->from.any`，于是**谁先把它搬走，谁就赢了**。后到的那个看到空指针直接返回，不会重复给客户端发响应。`rw_request_destroy` 里还有一条 `cf_crash`：析构时 `from.any` 必须为空，否则说明有回调忘了清——这是把一个本该靠约定维持的纪律，变成了崩溃时能立刻定位的断言。

超时路径调用 `finished_not_replicated(rw)` 而不是 `finished_replicated`，社区版两者都是空函数；企业版靠这个区分「复制成功」与「复制未完成」，用来决定是否给客户端降级结果或标记未复制。

### 两种 commit level 的分叉

`as_write_start` 在拿到 `n_dest_nodes` 之后有三个出口，顺序不能换：

```c
if (rw->n_dest_nodes == 0) { finished_replicated(tr); send_write_response(tr, &rw->response_db); ... return TRANS_DONE; }
if (respond_on_master_complete(tr)) { start_write_repl_write_forget(rw, tr); send_write_response(tr, &rw->response_db); ... return TRANS_DONE; }
start_write_repl_write(rw, tr);
```

`respond_on_master_complete` 的判据是三个条件的与：

```c
return tr->origin == FROM_CLIENT &&
		TR_WRITE_COMMIT_LEVEL(tr) == AS_WRITE_COMMIT_LEVEL_MASTER &&
		(tr->flags & AS_TRANSACTION_FLAG_SWITCH_TO_COMMIT_ALL) == 0;
```

第一个条件把代理转发的写、batch 子事务、后台 UDF 全部排除在外——**只有客户端直连的写才能选「只等 master」**。第二个条件读的是消息里的 `info3` 位（`PROTO_COMMIT_LEVEL`），命名空间配置可以覆盖它。第三个条件是运行时的自我否定：如果此刻 fabric 的 RW 通道已经过载，即使是 master 模式也会被翻转成 commit-all：

```c
if (respond_on_master_complete(tr) && as_fabric_is_overloaded(rw->dest_nodes, rw->n_dest_nodes, AS_FABRIC_CHANNEL_RW, 0)) {
	tr->flags |= AS_TRANSACTION_FLAG_SWITCH_TO_COMMIT_ALL;
}
```

理由很实际：fire-and-forget 的写会瞬间把发送队列灌满，灌满之后所有写（包括需要等 ack 的）都会变慢。**牺牲一次写的延迟，换整条通道的稳定**。

fire-and-forget 走 `send_rw_messages_forget`：它不检查 `dest_complete`、不关心发送是否成功、失败也不置 `xmit_ms`。发完就 `rw_request_hash_delete`，账本当场销毁——所以这种写**没有任何重传机会**，丢了就是丢了。

### 重试时目标会变

分区的副本名单不是常量。迁移期间 `replicas[]` 会被改写，所以重传前必须重新取一次目标：

```c
void repl_write_reset_replicas(rw_request* rw)
{
	cf_node nodes[AS_CLUSTER_SZ];
	uint32_t n_nodes = as_partition_get_other_replicas(rw->rsv.p, nodes);
	if (n_nodes == rw->n_dest_nodes && memcmp(nodes, rw->dest_nodes, n_nodes * sizeof(cf_node)) == 0) {
		return; // almost always - replica destinations unchanged
	}
	...
	bool complete[n_nodes];
	for (uint32_t n = 0; n < n_nodes; n++) {
		complete[n] = false;
		for (uint32_t old_n = 0; old_n < rw->n_dest_nodes; old_n++) {
			if (nodes[n] == rw->dest_nodes[old_n]) { complete[n] = rw->dest_complete[old_n]; break; }
		}
	}
```

关键是最后那段嵌套循环：**按节点 ID 而不是按下标继承完成状态**。副本列表可能只是重新排序，也可能换成完全不同的节点；按下标继承会让「A 已经回过话」被记到「B」头上，凭空少等一个副本。所以旧账要按身份对，对不上的新目标从假开始。

社区版的 `sufficient_replica_destinations` 恒真，所以这段里「新目标不够」的分支不会触发；企业版会在这里拦住目标数不足的情况，宁可不换目标（继续按旧名单重传）也不降级到不足的副本数。

### 响应缓冲为什么留到最后

`rw->response_db` 是 ops 回复的暂存区（比如 `operate` 里那些要回读的 bin）。它挂在账本上而不是栈上，原因只有一个：**响应内容的生命周期必须覆盖整个 ack 等待期**。

`write_repl_write_cb` 拿到账本之后才把它交给客户端：

```c
as_transaction tr;
as_transaction_init_from_rw(&tr, rw);
finished_replicated(&tr);
send_write_response(&tr, &rw->response_db);
```

如果在本地提交完就把 `response_db` 释放，等待期一过客户端拿到的是一个已经失效的缓冲区；如果提前把它拷进事务，每个事务都要为「可能等很久」付一份内存。**挂在账本上等于「按在飞事务数计费」，这是唯一正确的粒度**。

## 一次操作里数据怎么变

以一次 `commit level = ALL`、三副本命名空间的写为例：

| 阶段 | `rw_request` 关键字段 | `dest_complete[]` | 客户端 |
|---|---|---|---|
| 0 入口 | `keyd` 已填，`tid` 分配，`n_dest_nodes=0` | 全假（数组未用） | 已发出，等待 |
| 1 本地提交 | `rsv` 持有分区预留，`pickle` 指向序列化记录 | 全假 | 等待 |
| 2 定目标 | `n_dest_nodes=2`，`dest_nodes=[B,C]` | `[假,假]` | 等待 |
| 3 广播 | `dest_msg` 引用计数 +2，`xmit_ms=now+1002` | `[假,假]` | 等待 |
| 4 B 回 ack | `dest_complete[0]=true` | `[真,假]` | 等待 |
| 5 C 回 ack | 全真，`repl_write_complete=true`，哈希项删除 | `[真,真]` | 收到成功 + 代际 |
| 5' C 不回（超时） | `from.any=NULL`，哈希项由 reduce 删除 | `[真,假]` | 收到 `AS_ERR_TIMEOUT` |

**关键观察：`dest_complete` 只会从假变真，永不回退**。重传时 `reset_replicas` 会重建整个数组，但真值按节点 ID 迁移过去，不会因为重传而「重新等一遍已经等过的副本」。这个单调性是多副本收敛的基础。

### 慢副本到底慢在哪

把三副本写成一次 8 毫秒的旅程：本地提交 1 毫秒，广播 1 毫秒，两个快副本 3 毫秒内回话，第三个副本正在做 defrag、用了 40 毫秒。commit level = ALL 时，客户端的延迟是 **40 毫秒**，不是 8 毫秒——等待窗口的宽度由最慢的那个决定，其余两个快得毫无意义。

这就是为什么跨机房的副本会显著拉高尾延迟：同机架往返是百微秒级，跨机房是毫秒级，而这个差距**直接加在每一次写的最慢副本上**。想缓解只有三条路：把 commit level 降到 master（放弃持久性）、把副本挪近（放弃容灾）、或者让慢副本先回一个「我收到了，稍后落盘」的中间态（代码里没有这条路）。

### 为什么顺序不能反过来

三处顺序是硬约束，颠倒任何一处都会出真实故障：

1. **必须先 `set_replica_destinations` 再 `write_master_apply`**。因为 `rd.keep_pickle` 由目标数决定；先写存储再定目标，pickle 已经释放，复制阶段就没有内容可发，只能让副本写空消息。
2. **必须先把 `dest_complete[i]` 置真再判「是否全齐」**。反过来的话，最后一票永远不算数，客户端会一直等到超时。
3. **必须先 `rw->repl_write_cb(rw)` 再置 `repl_write_complete = true`**。回调会搬走 `from.any` 并删哈希项；先置真会让「账本已收尾但响应还没发」的窗口里，任何校验都失去依据。

同理，`send_repl_write_ack` 必须在 `as_partition_release(&rsv)` **之后**才发——代码里就是 `as_partition_release(&rsv); send_repl_write_ack_w_digest(...)`。先发 ack 再放锁，master 可能立刻发起下一笔写并在同一个分区上排队，而这一笔的记录锁还没释放。

<figure class="wiki-viz" data-viz="replica-write-ack-timeline" data-kind="timeline-gantt" data-title="重传线程、最慢副本与 1 秒截止时间在同一条时间轴上的重叠"></figure>

## 关键取舍

### 取舍一：目标抄快照，而不是每次都问分区

代价是快照会过期。分区的 `replicas[]` 在迁移期间随时可能改写，而 `rw_request` 里的 `dest_nodes` 是 `write_master` 那一刻的副本。极端情况下，一个副本已经不再持有这个分区，消息到了会被 `as_partition_reserve_replica` 拒掉（回 `AS_ERR_CLUSTER_KEY_MISMATCH`）。

换成每次发送都问分区会怎样：`as_partition_get_other_replicas` 要拿分区锁，而它会在发送循环里被调用 N 次，热点分区上这把锁会成为瓶颈；更糟的是「同一笔写的不同目标来自不同时刻的快照」，`dest_complete[]` 的下标和节点就对不上了。**抄快照换来的是「整笔写看到同一份目标名单」这个不变量，过期问题交给 `reset_replicas` 在重传时修**。

### 取舍二：位图加全表扫描，而不是引用计数

代价是每次处理一笔写都要遍历 `n_dest_nodes` 个布尔值判断是否全齐（最多 8 个），并且每个 ack 都要扫一遍。收益是这个判断无锁——所有修改都在 `rw->lock` 里，但「是否全齐」这个结论只在锁内算一次，不需要额外的原子计数。

换成原子计数会怎样：每来一个 ack 就 `as_add` 一次，读到 `n_dest_nodes` 就触发回调。省掉了 8 次布尔判断，代价是**丢掉「谁回过话」这个信息**——重复 ack 无法识别（第二次也会让计数 +1），`reset_replicas` 也无法按节点继承完成状态。**位图换来的可诊断性和幂等性，比那几次比较值钱得多**。

### 取舍三：5 毫秒一圈的全表重传，而不是每笔事务一个定时器

代价是精度受限于扫描周期：`xmit_ms` 到了之后，最坏要等一整圈才被发出去。另一个代价是重传逻辑必须自身足够便宜——它对每个账本都要读几个字段，哈希大时这一圈会明显变长。

换成每笔事务一个 `cf_timer` 会怎样：精度上去了，但每个在飞事务都要注册一个定时器，十万在飞事务就有十万个定时器；而且事务完成时要精确注销，注销与触发之间的竞态比现在这个「锁 + 空指针」的仲裁复杂得多。**用一个笨但确定的扫描器换掉了整类定时器竞态**。

### 取舍四：默认让超时先于重传

代价是出厂配置下重传形同虚设——丢一个包就意味着那笔写在 1 秒后超时，而不是 1.002 秒后补发。这也意味着**默认配置更偏向「快速失败」而不是「尽力送达」**：客户端拿到超时，可以自己决定重试还是放弃。

换成重传先到会怎样：超时上限必须显著大于重试间隔，比如 1 秒重试、5 秒超时。好处是丢包被自动吸收，坏处是**最坏延迟从 1 秒变成 5 秒**，且重试会把已经压力很大的 RW 通道再压一遍。源码注释把选择写得很清楚：`1 second + epsilon, so default timeout happens first`——**这是一个有意的默认值，不是巧合**。

### 取舍五：过载时把 master 模式翻转成 commit-all

代价是延迟不可预测：同一个客户端在通道空闲时 1 毫秒返回，在通道拥塞时突然要等所有 ack，甚至可能等到超时。这种「同一 API 两种延迟量级」的行为对 SLA 很不友好。

换成不翻转会怎样：fire-and-forget 的写会持续往队列里塞消息，队列越满，`as_fabric_send` 失败越多，失败又触发更多重试，形成正反馈。**翻转是主动的刹车：牺牲一小部分写的延迟，避免整条通道进入拥塞崩溃**。这条取舍值得抄，但要配一个能观测的指标——`RW_INFO_NO_REPL_ACK` 有没有被置上，就是这次写到底走了哪条路的证据。

## 边界与常见误解

**误解一：以为 commit level = ALL 就一定会等所有副本。** 不会。`n_dest_nodes == 0` 时直接 `finished_replicated` 并回成功——单副本命名空间、或者分区已经迁走只剩自己，都是这条路。**「等全部」的语义是「等全部目标」，而目标是空的**。所以把 commit level 设成 ALL 并不能补偿副本数配置错误。

**误解二：以为 master 返回成功就代表其余副本已经落盘。** 恰恰相反，`respond_on_master_complete` 成立的场景里，代码走的是 `start_write_repl_write_forget`，发完消息立刻 `rw_request_hash_delete` 销毁账本，**连 ack 都不等**，还顺手在消息里置上 `RW_INFO_NO_REPL_ACK` 让对端省掉回程。这条路径上如果机器在 200 毫秒后掉电，副本上就没有这条记录，而客户端已经收到了成功。

**误解三：以为默认配置下重传能兜住丢包。** 不能。`transaction-retry-ms` 默认 1002，`transaction-max-ms` 默认 1000，而 `retransmit_reduce_fn` 先判超时再判重传——第一次重传的计划时间是第 1002 毫秒，超时在第 1000 毫秒就已经动手了。想让重传生效，必须显式把 `transaction-max-ms` 调大。

**误解四：以为 ack 里只有一个结果码。** ack 还带着命名空间序号、digest 和事务号。其中事务号（`tid`）是防串台的唯一手段：同一个 digest 可能已经进入下一笔事务，旧 ack 迟到时 `rw->tid != tid` 会把它丢掉；`digest` 用来反查账本，`ns_ix` 用来定位命名空间。**少了 tid，一次迟到的 ack 会把新事务判成完成**。

**误解五：以为社区版没有复制写入。** 有，而且是真的：`replica_write.c` 里 `repl_write_make_message`、`repl_write_handle_op`、`repl_write_handle_ack` 全是完整实现，从副本真的会 `as_record_replace_if_better` 落盘并回 ack。空的是另一批函数——`finished_replicated`、`finished_not_replicated`、`repl_write_send_confirmation`、`sufficient_replica_destinations`——它们是**企业版语义的挂载点**（强一致、rack-aware、regime 校验）。看代码时把它们当成「没实现」会误判整条链路。

**误解六：以为从副本会无条件覆盖本地记录。** 不会。`as_record_replace_if_better` 先调 `as_record_resolve_conflict` 判胜负，本地严格更新时回 `AS_ERR_GENERATION` 并**保留本地版本**，完全平局时回 `AS_ERR_RECORD_EXISTS` 表示「内容一样、不必重写」。两个码都会随 ack 回到 master，而 master 都不会重试。真正把两边拉齐的是后续的分区迁移与重复解析。

**误解七：以为超时之后客户端一定收到 `AS_ERR_TIMEOUT`。** 取决于谁先拿到 `from.any`。如果 ack 回调先到并搬走了它，超时回调看到空指针直接返回，客户端收到的是**成功**——即使那一刻已经过了 `end_time`。这不是 bug，而是「以先发生的事实为准」：记录确实在截止时间前被所有副本确认了，只是回调线程稍微晚了一点。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `as/src/transaction/write.c` | `as_write_start` | 三道闸、三个出口，决定这笔写走哪条复制路径 |
| `as/src/transaction/write.c` | `write_master` | 本地提交，`set_replica_destinations` 与 `keep_pickle` 在此 |
| `as/src/transaction/write.c` | `start_write_repl_write_forget` | fire-and-forget：发完即销毁账本 |
| `as/src/transaction/write.c` | `write_repl_write_cb` | ack 全齐后的收尾，还原事务并回响应 |
| `as/src/transaction/write.c` | `write_timeout_cb` | 超时仲裁，`from.any` 为空即认输 |
| `as/src/transaction/replica_write.c` | `repl_write_make_message` | 组复制消息，pickle 所有权移交 |
| `as/src/transaction/replica_write.c` | `repl_write_setup_rw` | 初始化账本：目标清空、`xmit_ms` 与退避起点 |
| `as/src/transaction/replica_write.c` | `repl_write_handle_ack` | 八道校验 + 逐位置真 + 全齐回调 |
| `as/src/transaction/replica_write.c` | `repl_write_handle_op` | 从副本落位，过载余量 192 |
| `as/src/transaction/replica_write.c` | `repl_write_reset_replicas` | 重传前按节点 ID 重新对齐目标与完成位 |
| `as/src/transaction/replica_write.c` | `send_repl_write_ack` | `RW_INFO_NO_REPL_ACK` 时不发 ack |
| `as/include/transaction/rw_request.h` | `rw_request` | 账本结构，前 64 字节与 `as_transaction` 同构 |
| `as/include/transaction/rw_request.h` | `dest_complete` | 完成位图，逐位置真、永不回退 |
| `as/src/transaction/rw_utils.c` | `send_rw_messages` | 引用计数广播，失败清零 `xmit_ms` |
| `as/src/transaction/rw_utils.c` | `send_rw_messages_forget` | 不关心成败的广播 |
| `as/src/transaction/rw_utils.c` | `pickle_all` | pickled 记录所有权转移给账本 |
| `as/src/transaction/rw_utils_ce.c` | `set_replica_destinations` | 目标 = 分区副本减自己 |
| `as/src/transaction/rw_utils_ce.c` | `sufficient_replica_destinations` | 社区版恒真，企业版的检查点 |
| `as/src/transaction/rw_request_hash.c` | `retransmit_reduce_fn` | 先判超时后判重传，退避翻倍 |
| `as/src/transaction/rw_request_hash.c` | `handle_hot_key` | 同 digest 排队与 `AS_ERR_KEY_BUSY` |
| `as/src/transaction/rw_request_hash.c` | `rw_msg_cb` | 按 `RW_FIELD_OP` 分派七种消息 |
| `as/include/transaction/rw_request_hash.h` | `rw_msg_field` | 线上字段序号，`UNUSED_*` 占位不可删 |
| `as/include/transaction/rw_request_hash.h` | `RW_INFO_NO_REPL_ACK` | 唯一在用的 INFO 位 |
| `as/include/transaction/rw_utils.h` | `respond_on_master_complete` | 三条件与，决定是否 fire-and-forget |
| `as/include/base/transaction_policy.h` | `TR_WRITE_COMMIT_LEVEL` | 命名空间覆盖优先于消息位 |
| `as/src/fabric/partition.c` | `as_partition_get_other_replicas` | 副本名单减自己，顺序即优先级 |
| `as/src/fabric/partition.c` | `as_partition_reserve_replica` | 从副本落位前的资格校验 |
| `as/include/fabric/partition.h` | `as_partition` | 副本数组与预留结构，8 槽上限 |
| `as/src/base/record.c` | `as_record_replace_if_better` | 冲突解析，本地更新则拒绝 |
| `as/src/base/thr_tsvc.c` | `transaction_ttl` | 截止时间来源，缺省用全局上限 |
| `as/src/base/cfg.c` | `transaction_retry_ms` | 默认 1002，刻意大于超时 |
| `as/src/base/cfg.c` | `transaction_max_ns` | 默认 1 秒，等待的硬上限 |
| `as/src/storage/storage.c` | `as_storage_overloaded` | 队列深度判定，副本写余量 192 |
| `as/include/fabric/fabric.h` | `AS_FABRIC_CHANNEL_RW` | 复制与重复解析专用的 fabric 通道 |

## 参考

- [Aerospike Database 源码仓库](https://github.com/aerospike/aerospike-server)
- [Aerospike 文档：集群与节点发现](https://aerospike.com/docs/database/learn/architecture/clustering/)
- [Aerospike 文档：一致性模式与 commit level](https://aerospike.com/docs/database/learn/architecture/clustering/consistency-modes/)

这一页所有代码片段与字段宽度都取自本机浅克隆的社区版源码，逐条锚点见上面的「源码落点」表；三条外链分别对应仓库首页与官方文档里关于集群、一致性模式的说明，用于核对 `commit level` 与 `replication-factor` 的公开语义。官方文档描述的是「用户能看到的行为」，本页描述的是「代码里怎么实现的」——两者在默认值上有一处值得注意的落差：文档通常强调 `commit level = all` 保证所有副本确认，而代码里的「所有」指的是**这份写当时的目标名单**，目标为空时它立即返回成功。核对这类语义时，以源码为准，文档只作意图参考。

## 与主核 / AI 的关系

主核目前是单机内核，没有任何跨节点复制。对照这一页，给 agent 五条工程启示：

1. **把「本地提交」和「集群提交」切成两段，中间只留一个交接点。** 这里的交接点是 `set_replica_destinations` 加 `keep_pickle`。agent 生成多副本代码时最常犯的错是把两者揉在一起，结果「本地成功了但没发出去」这种状态无处安放。
2. **等 N 个异步事件的收口，优先用「按身份的位图」而不是计数器。** 位图能去重、能按节点迁移完成状态、能在超时时告诉运维「还差谁」。计数器只有个数，丢了信息就再也补不回来。
3. **超时与回调的竞态要用一个可原子判定的令牌，不要靠标志位加锁。** 这里的令牌就是 `from.any` 指针本身——搬走即获胜。agent 生成并发代码时应该优先找这种「搬走即获胜」的机制，而不是加更细的锁。
4. **默认值要能表达立场。** `transaction-retry-ms = 1000 + 2` 这一个 `+2` 就是「宁可快速失败，也不做无效重传」的立场，注释里写明了原因。agent 生成配置项时，如果给不出这样一句理由，就该怀疑这个默认值是拍脑袋定的。
5. **盘点机制要按代码里的真实落点，不要按名字。** `finished_replicated` 在社区版是空函数，但它不是没实现，而是企业版的钩子；`replica_write.c` 看起来像「复制模块」，实际上社区版就完整可用。看名字下结论，会把整条链路的边界判反。
