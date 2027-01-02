---
project: redis
feature: stream-consumer-groups
page_type: feature
schema_version: 2
refs:
  - path: src/t_stream.c
    symbols: [streamCreateCG]
---

# 流的消费者组

<figure class="wiki-viz" data-viz="redis-f08-stream-consumer-groups" data-kind="flow-chart" data-title="# 流的消费者组"></figure>

## 一句话职责

`streamCreateCG` 在流上建起一个消费者组：一个组级游标 `last_id`、一份待确认条目列表（组 PEL）、一组消费者——由此把「投递」与「确认」拆成两件事，并用 `cgroups_ref` 反向索引记下每条消息还被哪些组引用着。

## 先讲个场景

一个订单处理队列：`XGROUP CREATE orders g1 $ MKSTREAM` 建出一个组，组的 `last_id` 取当前流尾，`pel` 是空 rax，`consumers` 也是空 rax。消费者 `c1` 用 `XREADGROUP GROUP g1 c1 COUNT 10 STREAMS orders >` 读：组把 `orders` 里 ID 大于 `last_id` 的条目按 ID 序交出来，每交一条就把 `g1.last_id` 推进到它，并给这条建一个 `streamNACK`——同时挂进三处：组 PEL（`g1.pel`）、`c1` 的消费者 PEL（`c1.pel`）、以及按投递时间排序的 `pel_time_head` 链表尾部；还会在流上的反向索引 `cgroups_ref` 里记下「这条消息被 g1 引用」。`c1` 处理完发 `XACK orders g1 <id>`，那条 NACK 从三个位置同时摘掉并被释放；若 `c1` 挂了，另一个消费者 `c2` 用 `XCLAIM` 或 `XAUTOCLAIM` 把它空闲超时的条目接过所有权——旧消费者 PEL 里摘掉、时间链上重新定位、新消费者 PEL 里挂上，NACK 本体不动。

所有这些状态都在一个流上按组名分开：多个组各自有 `last_id` 与 `pel`，彼此互不可见；同一个消费者名可以在不同组里出现，是两份完全独立的消费者对象。组的生命周期也是显式的：`XGROUP DESTROY` 会把它挂着的每个 NACK 从 `cgroups_ref` 摘掉再释放，并唤醒所有被阻塞在 `XREADGROUP` 上等待这个组的客户端（它们会收到 `-NOGROUP`）。`XINFO GROUPS` 则从 `entries_added` 与组的 `entries_read` 估算「还有多少条没读」，遇到被删条目造成的碎片时这个滞后值可能退化成空值。

## 数据结构长什么样

### 组、消费者与待确认条目（src/stream.h）

```
typedef struct streamCG {
    streamID last_id;        // 已投递（未确认）的最大 ID，新消费者拿 > last_id
    long long entries_read;  // 该组已读条目数（可估算/无效为 SCG_INVALID_ENTRIES_READ）
    rax *pel;                // 键 16 字节大端 ID -> streamNACK*
    streamNACK *pel_time_head, *pel_time_tail;  // 时间链头尾
    streamNACK *pel_nack_tail;                  // NACK 区尾（head..nack_tail 为被退回的条目）
    rax *consumers;          // 消费者名 -> streamConsumer*
} streamCG;
typedef struct streamConsumer {
    mstime_t seen_time, active_time; sds name; rax *pel;  // pel 与组 PEL 共享 NACK 指针
} streamConsumer;
struct streamNACK {
    mstime_t delivery_time; uint64_t delivery_count; streamConsumer *consumer;
    listNode *cgroup_ref_node; streamID id; streamNACK *pel_prev, *pel_next;
};
```

四个容器共享同一批 `streamNACK`：**组 PEL**（`cg->pel`，权威集合，键大端 16 字节 ID）、**每个消费者的 PEL**（`consumer->pel`，值是指向同一个 NACK 的指针）、**时间链表**（`pel_time_head/tail` 与 NACK 的 `pel_prev/pel_next`，按 `delivery_time` 升序，`XCLAIM` 用 `min-idle` 找最老的与 `XREADGROUP ... CLAIM` 按 idle 扫描都靠它）、**`cgroups_ref`**（流上的 rax：ID → `list`，元素为 `streamCG*`，每个 NACK 的 `cgroup_ref_node` 是它在列表中的节点）。`pel_nack_tail` 划出 NACK 区：`pel_time_head` 到 `pel_nack_tail` 之间是 `XNACK` 退回的条目（`delivery_time = 0`、`consumer = NULL`），区尾 O(1) 插入（`pelListInsertNacked`），`pelListInsertSorted` 扫回时以它为边界不插进 NACK 区。`cgroups_ref` 只记录「有 PEL 引用的组」，`XACK` 后列表空了就把这个 ID 从索引里删掉。

`stream` 与组相关的字段：`rax *cgroups`（组名 → `streamCG*`）、`streamID min_cgroup_last_id` 与 `uint32_t min_cgroup_last_id_valid:1`（所有组 `last_id` 的最小值缓存），以及 f07 页的 `first_id`、`last_id`、`entries_added`、`max_deleted_entry_id`（算 lag 与合法性校验时用）。常量 `SCG_INVALID_ENTRIES_READ` 是 `entries_read` 的无效哨兵；`XGROUP CREATE` 没给 `ENTRIESREAD` 时组里就是它。

### 时间链表的五种操作

- `pelListInsertAfter(cg, after, nack)`：在某个节点后插入（`after` 为 NULL 时插到表头），改双方 `pel_prev/pel_next`，必要时更新 `pel_time_head`/`pel_time_tail`。
- `pelListInsertAtTail(cg, nack)` = `pelListInsertAfter(cg, cg->pel_time_tail, nack)`，投递时间取当前时的常见路径。
- `pelListUnlink(cg, nack)`：从链表摘除；若它是 `pel_nack_tail` 则把该指针退回它的前驱；**注意它不改 `delivery_count`/`consumer`**。
- `pelListInsertSorted(cg, nack)`：按 `delivery_time` 有序插入；为空或比尾新就插尾；否则从尾向前扫到 `pel_nack_tail` 边界（不进入 NACK 区），O(常见) 通常只扫一两步。
- `pelListInsertNacked(cg, nack)`：`delivery_time = 0` 后插到 `pel_nack_tail` 之后并把 `pel_nack_tail` 指向它，保持 NACK 区 FIFO。
- `pelListUpdate(cg, nack, new_time)` = 先 unlink、改 `delivery_time`、再 `pelListInsertSorted`。


### lag 相关的三个计数字段

`entries_added`（在 stream 上，f07 页）是「从建流到现在一共加入过多少条」；`length` 是「现在还活着多少条」；`s->max_deleted_entry_id` 与 `s->first_id` 是判断「碎片在哪」的两个锚点。组侧对应的是 `entries_read`：理想情况下它等于「组读过的条目数」，`lag = entries_added - entries_read`。`XGROUP CREATE` / `SETID` 可以显式给 `ENTRIESREAD <n>`（内部用途或复制回放）、也可以让它保持 `SCG_INVALID_ENTRIES_READ`；`XREADGROUP` 读到新条目且条件允许时 `entries_read++`，否则用 `streamEstimateDistanceFromFirstEverEntry` 估算。`min_cgroup_last_id` 与 `min_cgroup_last_id_valid` 是跨组缓存，给 `streamEntryIsReferenced` 的「至少还有一个组没读到它」这一条 O(1) 判断用。这几个字段一起决定 `XINFO GROUPS` 与 `XINFO STREAM` 里的 `entries-read` / `lag` 是数字还是 `null`，也决定 `XTRIM ACKED` 敢不敢删某条消息。

### XINFO 里展示的结构

`XINFO CONSUMERS` 每个元素是 4 个键的映射：`name`（消费者名）、`pending`（`raxSize(consumer->pel)`）、`idle`（`now - seen_time`，负数归 0）、`inactive`（`active_time != -1 ? now - active_time : -1`，从未成功读过就是 -1）。`XINFO GROUPS` 每个元素 6 个键：`name`、`consumers`（组内消费者数）、`pending`（组 PEL 大小）、`last-delivered-id`、`entries-read`（无效时回 null）、`lag`。`XINFO STREAM FULL COUNT n` 额外给出组、消费者与待确认条目的明细，`COUNT` 默认 10 用于限制 FULL 的输出大小。

### 组名、消费者名的键与查找

`cgroups` 是 rax，键是组的原始名字字节（`namelen`，不是 16 字节）；`consumers` 也是 rax，键是消费者名字的 `sdslen`。查找都直接 `raxFind(cgroups, name, namelen, &cg)`，建组时用 `raxFindLink` 拿到「该插在哪」的 `link`，插入用 `raxInsertAt(..., &link)`，省掉查重之后的第二次下降。PEL 的 rax 键才是 16 字节大端 ID：`streamEncodeID` 把 `(ms, seq)` 各 `htonu64` 写进去，因此 `raxSeek` 的 `>="`、`"^"`、`"$"` 都按 ID 序工作。`raxNewEx(metadata_size, &alloc_size, key_size)` 的 `alloc_size` 参数把分配记到流的 `alloc_size` 上；`sizeof(streamID)` 让 PEL rax 知道键宽。

### 消费者 PEL 与组 PEL 的一致性假设

`consumer->pel` 与 `cg->pel` 存的是同一个 `streamNACK *`，所以任何「从消费者 PEL 删掉」的操作都只是 `raxRemove(consumer->pel, ...)`，NACK 本体还留在组 PEL 与时间链里；反过来组 PEL 的条目被删除（XACK、XDEL 后的清理、DELCONSUMER）时，必须同时 `raxRemove` 掉持有者消费者 PEL 里的那个键，再 `streamFreeNACK`。注释里反复强调这一共享关系（`src/stream.h` 的 `streamConsumer.pel` 注释：「the value is the same streamNACK structure referenced in the 'pel' of the consumer group structure itself, so the value is shared」）。`streamDestroyNACK(s, na, key)` 就是「摘 cgroups_ref + 释放」的二合一（内部先 `streamUnlinkEntryFromCGroupRef(s, na, key)` 再 `streamFreeNACK(s, na)`）。


## 机制是什么


消费者组把流从「一份可重复读的日志」变成「一份可分摊消费的工作队列」。每个组维护三样东西：

1. **组级游标 `last_id`**：`src/stream.h` 的注释写得很明确——「Last delivered (not acknowledged) ID for this group. Consumers that will just ask for more messages will served with IDs > than this」。它是**已投递但未确认**的最后一条 ID，因此「再要更多消息」的消费者拿到的是 `> last_id` 的条目。
2. **待确认列表 PEL**（`cg->pel`）：一棵 radix tree，key 是 128 位大端 ID，value 是 `streamNACK`。它装着所有「已投递给消费者（NOACK 除外）但尚未被确认处理完」的消息。
3. **消费者表**（`cg->consumers`）：按名字索引的 radix tree，每个消费者有自己的 `pel`，**但与组 PEL 共享同一个 `streamNACK` 结构**——`src/stream.h` 的注释写明「the value is shared」。

`streamNACK` 是待确认条目的实体：`delivery_time`（最后一次投递时间）、`delivery_count`（投递次数）、`consumer`（当前持有它的消费者）、`id`、`cgroup_ref_node`（它挂在流的 `cgroups_ref` 反向索引上的位置），以及 `pel_prev`/`pel_next` 两个指针——组成一条**按投递时间排序的双向链表**，用来 O(1) 取到最老的那条待确认条目。

流的条目本身（追加、迭代、裁剪）在 f07 页，本页只讲组这一层的语义。

### 三个概念：游标、待确认、所有权

消费者组把「读到哪」与「确认了没」分开。`cg->last_id` 是组的投递游标：`XREADGROUP ... >` 只会给比它大的条目，每投一条就把它推进到该条目的 ID。只要一条消息被投递过（且没带 NOACK），就在组的 PEL 里留下一个 `streamNACK`，直到 `XACK` 才摘掉。`XREADGROUP ... 0`（给定具体 ID）不会拿到新条目，只会在该消费者自己的 PEL 里重放「已投递给它、尚未确认」的条目——这是抢占失败后的重投机制。所有权是谁 `nack->consumer` 指向的那位：`XCLAIM`/`XAUTOCLAIM` 可以改变它（带最小空闲时间门槛），`XGROUP DELCONSUMER` 则会把一个人的所有条目从组 PEL 里删掉（不是转移）。

### 四个容器必须同步

`streamNACK` 被四处引用：组 PEL（`cg->pel`，权威集合）、消费者 PEL（`consumer->pel`，与组 PEL 共享同一 NACK 指针）、按 `delivery_time` 排序的时间链表（`pel_time_head/tail` + `pel_prev/pel_next`）、流级引用索引 `cgroups_ref`（ID → 组列表）。`XACK`/`streamDelConsumer`/`streamDestroyCG`/`streamCleanupEntryCGroupRefs` 都必须把四处都处理干净；`XACK` 的 `streamDestroyNACK` 会经 `streamUnlinkEntryFromCGroupRef` 摘 `cgroups_ref`。`cgroups_ref` 的存在是为了 `XTRIM ... ACKED` 与 `DELREF` 能 O(1) 判断「这条消息还被谁引用」（`streamEntryIsReferenced` 先看所有组的最小 `last_id` 是否落后于该 ID，再看索引里有没有人）。`min_cgroup_last_id` 是缓存，任何 `streamUpdateCGroupLastId` 若涉及当前最小值或新值更小就把它标为无效，下次重算。

### 时间链表与 NACK 区

`pel_time_head..pel_time_tail` 按 `delivery_time` 有序，常见操作 O(1)：新投递 `pelListInsertAtTail`；`XCLAIM`/`XREADGROUP`/`XAUTOCLAIM` 重投时 `pelListUpdate` 摘掉再 `pelListInsertSorted`。`pel_nack_tail` 切出一块「NACK 区」放在头部：`XNACK` 让条目无人认领（consumer = NULL、时间 0）并被 `pelListInsertNacked` 插到区的末尾，保持 FIFO；`pelListInsertSorted` 以 `pel_nack_tail` 为下界，**绝不插进 NACK 区**（否则被退回的条目顺序会被打乱）；`pelListUnlink` 删的是 `pel_nack_tail` 时把它退回前驱。`XREADGROUP ... CLAIM` 这类带 `min_idle_time` 的读取从时间链表头开始扫并记录 `tail = pel_time_tail` 作为上界，防止「移到队尾」的动作让自己死循环。

### 术语

「投递」= `XREADGROUP` 给消费者并建 NACK；「认领」= `XCLAIM`/`XAUTOCLAIM` 改所有权；「确认」= `XACK` 把 NACK 从 PEL 与索引里删除；「退回」= `XNACK` 把它变成无主放回 NACK 区；「滞后」= `entries_added - entries_read` 的估算值。f07 页的条目本身（追加/迭代/裁剪/墓碑）与 `stream` 结构在本页边上（PEL 挂在 `stream` 上）。

## 怎么实现的


**建组：`streamCreateCG(s, name, namelen, id, entries_read)`。**

1. 流还没有组表时先建：`s->cgroups = raxNewEx(0, &s->alloc_size, 0)`。
2. **重名检查**：`raxFindLink(s->cgroups, name, namelen, NULL, &link)`——命中就**返回 NULL**，一个指针都不分配。调用方 `xgroupCommand` 拿到 NULL 时回 `-BUSYGROUP Consumer Group name already exists`。
3. 分配 `streamCG` 结构，尺寸记进 `s->alloc_size`。
4. **建组 PEL**：`cg->pel = raxNewEx(sizeof(streamDistribStamp), &s->alloc_size, sizeof(streamID))`。这个 rax 带一段自定义元数据（`streamDistribStamp`），源码注释说明它承载 INFO Streams 用的组级统计戳；头部的分配类别留了空间放它。key 长度是 `sizeof(streamID)`，即 16 字节。
5. **时间链表初始化**：`pel_time_head`、`pel_time_tail`、`pel_nack_tail` 全置 NULL。最后一个是「NACK 区」的尾部指针——NACK 掉的条目占据链表头部到 `pel_nack_tail` 之间的位置。
6. **建消费者表**：`cg->consumers = raxNewEx(0, &s->alloc_size, 0)`。
7. **设组级游标**：先把 `cg->last_id.ms` 与 `cg->last_id.seq` 置 0，再调 `streamUpdateCGroupLastId(s, cg, id)` 写入目标值。这个函数顺带维护流级的缓存：若该组原来的 `last_id` 正好等于全流的最小 `last_id`，或者新值比当前最小值还小，就把 `s->min_cgroup_last_id_valid` 清掉——缓存失效后需要重新扫所有组才能算回最小值。
8. `cg->entries_read = entries_read`；统计戳的 `epoch` 置 `STREAM_DISTRIB_NEVER_COUNTED`、`counted` 置 0。
9. `raxInsertAt(s->cgroups, name, namelen, cg, NULL, &link)` 落位——用的是第 2 步 `raxFindLink` 顺手记下的插入位，省掉一次树遍历。

**投递即入 PEL。** `XREADGROUP` 真正把一条消息交给消费者时，会调 `streamCreateNACK(s, consumer, &id)` 建 NACK（`delivery_time` 取 `commandTimeSnapshot()`、`delivery_count` 置 1、`consumer` 指向接收方），然后 `raxTryInsert(group->pel, buf, sizeof(buf), nack, NULL)`。**插入失败说明这条 ID 已经在组 PEL 里**——源码注释解释了为什么会这样：管理员可以用 `XGROUP SETID` 改组的最后投递 ID，所以同一条消息可能被再次投递。此时的处理是**转移所有权**而不是新建：把旧消费者 PEL 里的同 ID 项删掉、把 `nack->consumer` 改成新消费者、插进新消费者的 PEL、把 `delivery_count` 重置为 1，再调 `pelListUpdate(group, nack, cmd_time_snapshot)` 更新投递时间并在时间链表里重新定位。新建成功的那条分支则是：插进消费者 PEL、`streamLinkCGroupToEntry` 挂到流的 `cgroups_ref` 反向索引、`pelListInsertAtTail` 挂到时间链表尾部。

**时间链表的三种插入。** `pelListInsertAtTail` 是 O(1) 的尾部追加，也是最常见的路径（投递时间就是当前时间）。`pelListInsertSorted` 处理「投递时间被设成过去时刻」的边缘情况与 RDB 载入——它从尾部往回扫（注释说「most times are recent, so the common case is still fast」），并且**绝不插进 NACK 区**：扫描的边界是 `cg->pel_nack_tail`，这样 NACK 区的 FIFO 顺序不会被破坏。`pelListInsertNacked` 则把 NACK 掉的条目放到 NACK 区末尾，并把它的时间置 0。

**转移：`XCLAIM`。** `xclaimCommand` 找到目标 ID 在组 PEL 里的 NACK 后，先检查 `minidle`（`now - nack->delivery_time` 小于要求的空闲时间就跳过这条），随后若持有者不是目标消费者，就从旧消费者的 PEL 里摘掉；`pelListUpdate(group, nack, deliverytime)` 改投递时间；投递次数按 `retrycount` 参数设为指定值，否则自增 1（已经到 `LLONG_MAX` 就不再增）；最后插进新消费者的 PEL 并把 `nack->consumer` 指向它。`FORCE` 选项还能为「流里根本不存在」的 ID **凭空造一个 PEL 条目**——源码注释写明这是为了「be used to create entries in the PEL. Useful for AOF and replication of consumer groups」。

**确认：`XACK`。** `xackCommand` 的执行顺序值得注意：**先把所有 ID 参数解析完再动手**。源码注释给的理由是「the return value of this command cannot be an error in case the client successfully acknowledged some messages, so it should be executed in an 'all or nothing' fashion」——参数解析出错就直接 `goto cleanup`，不会造成「确认了一半」的中间状态。

逐个 ID 处理时：在组 PEL 里 `raxFind` 找到对应的 NACK → `pelListUnlink` 从时间链表摘掉 → `raxRemove(group->pel, ...)` → 若 `nack->consumer` 非空则 `raxRemove(nack->consumer->pel, ...)` → `streamDestroyNACK` 释放 NACK 并把它从流的 `cgroups_ref` 反向索引里摘掉。每确认一条 `acknowledged++`、`server.dirty++`、调 `keyModified`。ID 不在 PEL 里就**不计数**——回复的数字是「实际确认掉的条数」，不是「请求确认的条数」。

**释放：`streamDestroyCG`。** 销毁组时先遍历该组的 PEL，把每个 NACK 从流的 `cgroups_ref` 反向索引里摘掉（`streamUnlinkEntryFromCGroupRef`）；然后若被销毁的组正好持有全流最小的 `last_id`，把 `s->min_cgroup_last_id_valid` 清掉，让缓存失效；最后 `streamFreeCG` 释放 PEL 与消费者表。释放 PEL 时用 `raxFreeWithCbAndContext(cg->pel, streamFreeNACKGeneric, &ctx)`，回调里先 `pelListUnlink` 再释放 NACK，函数末尾断言三个链表指针都已是 NULL。

**传播。** 消费者组的变更要传播到 AOF 与副本，但传播的不是原始命令：一次 `XREADGROUP` 投递被传播成 `XCLAIM`（`streamPropagateXCLAIM` 带上组 last_id、消费者名、投递时间与投递次数）；`NOACK` 模式下没有 PEL 变更可传播，就改传播 `XGROUP SETID <key> <group> <id> ENTRIESREAD <n>`（`streamPropagateGroupID`）；某条 PEL 条目在 `XCLAIM`/`XAUTOCLAIM` 时已不存在且没有持有者时，传播成 `XACK`（`streamPropagateXACK`）。注释说明了原因：`XCLAIM` 的传播需要 NACK 上有消费者指针，无主的条目不适用。

### 组的命令：xgroupCommand

`opt = argv[1]` 决定子命令。除了 `HELP`，都要求有键与组名：`lookupKeyWrite(argv[2])` 得到键；`mkstream` 允许键不存在（只对 CREATE）。选项循环解析 `MKSTREAM` 与 `ENTRIESREAD <long long>`（负数只允许 `SCG_INVALID_ENTRIES_READ`）。若 `argc >= 4 && !mkstream` 且键不存在 → 报错「The XGROUP subcommand requires the key to exist. ... MKSTREAM」；`SETID`/`CREATECONSUMER`/`DELCONSUMER` 找不到组 → `-NOGROUP`。各子命令：`CREATE`（`$` 或严格 ID；MKSTREAM 时 `createStreamObject` + `dbAdd` + `streamKeyLoaded`；`streamCreateCG` 返回 NULL 回 BUSYGROUP；成功回 OK 并通知 `xgroup-create`）；`SETID`（`$` 或严格 ID；`entries_read` 超 `s->entries_added` 钳到它；`streamUpdateCGroupLastId` + 设 `entries_read`；通知 `xgroup-setid`）；`DESTROY`（`raxRemove(s->cgroups)`，`streamDestroyCG`，回 1，通知 `xgroup-destroy`，`signalKeyAsReady` 唤醒被阻塞的 XREADGROUP——它们会拿到 -NOGROUP）；`CREATECONSUMER`（`streamCreateConsumer`，回 1/0）；`DELCONSUMER`（取 `pending = raxSize(consumer->pel)`，`streamDelConsumer`，回 pending）。很多子命令末尾都有 `streamStatsReenterStructural`、`streamUpdateCGStat`/`streamUpdateStreamStat`（INFO Streams 直方图的采样）以及 `keyModified`。

### 消费者的生命周期与 block 的交互

`streamCreateConsumer` 由 `XREADGROUP`/`XCLAIM`/`XAUTOCLAIM`/`XGROUP CREATECONSUMER` 共同调用：`raxTryInsert` 成功才分配，通知 `xgroup-createconsumer`（由 flags 控制是否通知/是否 dirty）。`XREADGROUP` 带 `BLOCK` 时客户端阻塞（blocked clients 在 i01 页），`XADD` 后 `signalKeyAsReady`；等到新数据再走同一 `streamReplyWithRange` 路径。若读的是 `>` 且 `count` 已满足，会把组游标推进到读过的最大 ID。`streamReplyWithRange` 的结构：先从 `args` 里拆出 `group`、`consumer`、`min_idle_time`、`flags`（`STREAM_RWR_NOACK`、`STREAM_RWR_RAWENTRIES`、`STREAM_RWR_CLAIMED`、`STREAM_RWR_HISTORY` 等）、`spi`（传播信息）；组 + `min_idle_time != -1` 时先扫时间链表（只取 idle 够的，改所有权/计数/传播 XCLAIM），再走正常迭代（`group` 且没 `STREAM_RWR_CLAIMED`）。

### XCLAIM 逐段

`child argv[0..4] = XCLAIM key group consumer min-idle-time`；ID 列表从 `argv[5]` 开始，直到遇到第一个不含 `-` 的合法 ID 解析失败的参数（变成选项）；`FORCE`、`JUSTID`、`IDLE <ms>`（`deliverytime = now - ms`）、`TIME <ms-epoch>`、`RETRYCOUNT <n>`、`LASTID <id>`。`deliverytime` 若不在 `(now, future)`？源码：若选项没给 `deliverytime = now`；`if (deliverytime < 0 || deliverytime > now) deliverytime = now`（IDLE 正值合法，TIME 未来被钳到 now）。`consumer` 不存在就创建（`consumer_created`）；`seen_time = now`。`addReplyDeferredLen` 开数组，然后逐 ID 执行上面「一次 XCLAIM」的 1–4 步；没有 `nack` 且非 FORCE 的 ID 直接跳过。`arraylen == 0` 的返回值可能是空数组；最后 `setDeferredArrayLen`、`preventCommandPropagation`、`keyModified`。

### XAUTOCLAIM 与 merge-join

`xautoclaimCommand` 解析 `minidle`、`start`（`(` 前缀是开区间，`streamIncrID` 得起点）、`COUNT`（默认 100，上限 `LONG_MAX / (max(sizeof(streamID), 10))`）、`JUSTID`。`deleted_ids = ztrymalloc(count * sizeof(streamID))`。`streamIteratorStart(&si, s, &startid, &maxid, 0)` 开一个**贯穿整条命令**的流迭代器；`raxStart(&ri, group->pel)` 后 `raxSeek(">=", startkey, 16)`。循环 `while (attempts-- && count && raxNext(&ri))`：每个 PEL 条目调 `xautoclaimAdvance(&si, s, &id, &entry_id, &entry_numfields, &have_entry, &last_id, &last_master, &have_last)`——把共享迭代器推进到第一个 ID ≥ 当前 PEL ID 的流条目；它缓存当前 listpack 的最后一个 ID（`lpGetEdgeStreamID`），若目标已越过该节点就 `streamIteratorStop` + `streamIteratorStart(si, s, target, &maxid, 0)` 直接重定位（注释：Sparse PEL: jump past this node instead of walking intervening entries），否则逐条前进。若找不到 → 记 `deleted_ids`、从组与消费者 PEL 摘除、`streamDestroyNACK`（有 consumer 传播 XCLAIM，否则 XACK）；`count--`。找到且 idle 够 → 转移所有权、`pelListUpdate`、非 JUSTID 时 `delivery_count++`（JUSTID 不加）、回 `[id, fields]`；`have_entry = 0` 表示字段已消费，下次 `GetID` 取下一个条目。循环后 `raxNext` 一次取「下一个游标」，`setDeferredReplyStreamID` 回 `endid`（到尾部回 `0-0`），再回 `deleted_ids` 数组。因为整条命令不修改流条目，迭代器可以一直有效。

### XACK / XNACK / XPENDING 细节

`xackCommand` 的 `static_ids[8]` 缓冲与 `streamParseStrictIDOrReply` 全部解析；`lookupKeyRead` 拿键与组；逐 ID 用 `raxFind(group->pel)`，命中就 `pelListUnlink` → `raxRemove(group->pel)` → `raxRemove(consumer->pel)` → `streamDestroyNACK`。`xnackCommand` 解析模式（SILENT/FAIL/FATAL）与 `IDS numids id...`、`RETRYCOUNT`、`FORCE`：对每个 ID 找组 PEL 的 NACK，设置 `consumer = NULL`（从旧消费者 PEL 摘）、`delivery_count` 按模式/`RETRYCOUNT`、`pelListUpdate` 或直接 `pelListInsertNacked` 到 NACK 区尾（`delivery_time = 0`）；`FORCE` 且 NACK 不存在时就 `streamCreateNACK(s, NULL, &id)` 并插入组 PEL 与 cgroups_ref。`xpendingCommand`：3 参数只回汇总 `[raxSize(group->pel), 首ID, 尾ID, 消费者列表]`；带范围时在组 PEL 或消费者 PEL 上 `raxSeek(">=", startkey)`，`while(count && raxNext(&ri) && memcmp(ri.key, endkey, len) <= 0)`，按 `nack->consumer` 回 `[id, 消费者名或空串, idle（无主为 -1）, delivery_count]`，`nack->consumer && minidle` 时过滤。消费者不存在回空数组。

### lag 与 entries_read 的比较

`streamReplyWithCGLag`（只读，给 XINFO GROUPS）按顺序：`!s->entries_added` → lag 0 有效；`!s->length`（全删光）→ 0 有效；`cg->last_id < s->first_id && s->max_deleted_entry_id < s->first_id`（组还没读过任何现存条目且删除点也在首个条目之前）→ `lag = s->length`；否则若 `cg->entries_read != SCG_INVALID_ENTRIES_READ` 且 `streamRangeHasTombstones(s, &cg->last_id, NULL)` 为假 → `lag = entries_added - entries_read`；否则用 `streamEstimateDistanceFromFirstEverEntry(s, &cg->last_id)` 估：`entries_added == 0` → 0；流为空且 `id <= last_id` → `entries_added`；`id` 非零且 `id < max_deleted_entry_id` → 无效；`id == last_id` → `entries_added`；`id > last_id`（未来 ID）→ 无效；`max_deleted_entry_id` 为零或小于 `first_id`（无碎片）时：`id < first_id` → `entries_added - length`，`id == first_id` → `entries_added - length + 1`；其余（碎片之后或任意 ID）→ 无效。`streamUpdateCGroupLastId` 在 `last_id` 等于缓存的最小值或新值更小时清 `min_cgroup_last_id_valid`；`streamDestroyCG` 若删的组 last_id 恰是最小值也清。

### XINFO STREAM FULL 与 XINFO GROUPS/CONSUMERS

`xinfoCommand`：`CONSUMERS` 回每个消费者的 `{name, pending, idle, inactive}`（`inactive = active_time != -1 ? now - active_time : -1`）；`GROUPS` 回 `{name, consumers, pending, last-delivered-id, entries-read（无效回 null）, lag}`；`STREAM [FULL [COUNT n]]` 由 `xinfoReplyWithStreamInfo` 输出（基本信息 + FULL 时的组/消费者/PEL 条目明细，COUNT 默认 10 用于限制 FULL 输出大小）。`xinfoCommand` 对不存在的键回 `-ERR no such key`。

## 一次操作里数据怎么变

### 一次 XREADGROUP 读到新条目

组 `g1` 的 `last_id` 是 `1700000000000-0`，`c1` 执行 `XREADGROUP GROUP g1 c1 COUNT 10 STREAMS orders >`。

1. `xreadCommand` 解析：`GROUP g1 c1`、`COUNT 10`、`STREAMS orders >`。对 `>` 计算出要从组的 `last_id` 之后开始（传给 `streamReplyWithRange` 的 `start` 是 `last_id` 的 ID，迭代器内部对 `>` 的语义是「> group->last_id」，实际由调用方换成区间起点）。
2. `streamReplyWithRange`：没有 `min_idle_time`（-1），所以先走 `streamIteratorStart(&si, s, start, end, rev)`；`while (streamIteratorGetID(&si, &id, &numfields))` 取到 `1700000000500-0`。
3. 组分支：`streamCompareID(&id, &group->last_id) > 0` → 若 `group->entries_read` 有效、`group->last_id >= s->first_id` 且 `streamRangeHasTombstones(s,&group->last_id,NULL)` 为假，则 `group->entries_read++`；否则 `group->entries_read = streamEstimateDistanceFromFirstEverEntry(s, &id)`。然后 `streamUpdateCGroupLastId(s, group, &id)` 把 `group->last_id` 推到新 ID（并可能清掉 `min_cgroup_last_id` 缓存）。
4. 回 `[id, [field, value, ...]]`（`streamIteratorGetField` 逐对取值）。
5. 因为不是 `NOACK`：`nack = streamCreateNACK(s, consumer, &id)`（`delivery_time = commandTimeSnapshot()`、`delivery_count = 1`、`consumer = c1`）→ `streamEncodeID(buf, &id)` → `raxTryInsert(group->pel, buf, 16, nack, NULL)` 返回 1（新插入成功）→ `raxInsert(c1->pel, buf, 16, nack, NULL)`（消费者 PEL）→ `nack->cgroup_ref_node = streamLinkCGroupToEntry(s, group, buf)`（`cgroups_ref` 里对这个 ID 的列表尾部追加 `g1`）→ `pelListInsertAtTail(group, nack)`（时间链表尾）。`c1->active_time = now`。若有 `spi`（AOF/复制）就发一条 XCLAIM 改写传播。
6. `arraylen++`；到 `count` 或用完就 `streamIteratorStop`、回填数组长度。若 `propagate_last_id` 为真还发 `XGROUP SETID` 传播组的推进（`XREADGROUP` 推进游标对副本必须可见）。

### 一次 XACK

`XACK orders g1 1700000000500-0 1700000000900-0`：先把两个 ID 都 `streamParseStrictIDOrReply` 解析进 `ids[]`（解析失败直接 cleanup，不会确认一半）。然后对每个 ID：
`streamEncodeID(buf, &id)` → `raxFind(group->pel, buf, 16, &result)` 命中 `nack` → `pelListUnlink(group, nack)`（从时间链表摘，若是 `pel_nack_tail` 就把它退回前驱）→ `raxRemove(group->pel, buf, 16, NULL)` → `if (nack->consumer) raxRemove(nack->consumer->pel, buf, 16, NULL)` → `streamDestroyNACK(s, nack, buf)`：`streamUnlinkEntryFromCGroupRef` 找到 `cgroups_ref[ID]` 的列表 `listDelNode(cglist, nack->cgroup_ref_node)`（列表空了就 `raxRemove` + `listRelease`），然后 `streamFreeNACK`（`zfree_usable`、扣 `s->alloc_size`）。`acknowledged++`、`server.dirty++`、`keyModified`。回 `acknowledged`。若第二个 ID 不在 PEL 里（不存在或被删），`raxFind` 不命中就跳过，只回 1。

### 一次 XCLAIM

`XCLAIM orders g1 c2 60000 1700000000500-0 FORCE JUSTID`：`xclaimCommand` 先解析 `minidle`（<0 归 0）、ID 列表（遇到非 ID 的参数就当选项开始）；`deliverytime` 由 `IDLE/TIME` 指定，缺省为 `now`，落在未来的值会被钳到 `now`。`c2` 不存在就 `streamCreateConsumer`（`consumer_created = 1`）。对每个 ID：
1. `raxFind(group->pel, buf, 16, &result)` 拿 `nack`。
2. `streamEntryExists(s, &id)`：为假（消息已被 XDEL 或不存在）→ 若 PEL 里有 `nack`：有 consumer 就传播 XCLAIM（让副本也删），无主（XNACK 的 NACK 区条目）就传播 XACK；`pelListUnlink` → `raxRemove(group->pel)` → 若 `nack->consumer` 也 `raxRemove(其 PEL)` → `streamDestroyNACK`；`continue`。
3. `FORCE && nack == NULL` → `nack = streamCreateNACK(s, NULL, &id)`、`raxInsert(group->pel, ...)`、`pelListInsertAtTail`、`cgroup_ref_node = streamLinkCGroupToEntry(s, group, buf)`（消费者为 NULL 的「无主」条目）。
4. `nack != NULL`：若 `nack->consumer && minidle`，`now - delivery_time < minidle` 就 `continue`（FORCE 新建的 unowned 不受 minidle 限制）。`nack->consumer != consumer` 时若原 consumer 存在就 `raxRemove(old->pel)`。`pelListUpdate(group, nack, deliverytime)`（改时间并按时间重排）。`RETRYCOUNT` 给了就设，否则非 JUSTID 时 `delivery_count++`（到 `LLONG_MAX` 不再加）。若 `nack->consumer != consumer` → `raxInsert(consumer->pel, buf, 16, nack, NULL)` 并 `nack->consumer = consumer`。回 `JUSTID ? ID : 消息`；`active_time = now`；传播 XCLAIM；`dirty++`。
最后 `preventCommandPropagation`（因为已经单独发了 XCLAIM），若 `consumer_created && arraylen == 0` 补发 `XGROUP CREATECONSUMER` 传播（有认领时 XCLAIM 传播本身会隐式创建消费者）。

### 一次 XAUTOCLAIM 的游标与「被删 ID」

`XAUTOCLAIM orders g1 c2 60000 1700000000000-0 COUNT 5`：解析 `startid`、`COUNT`（默认 100）、`JUSTID`；`deleted_ids = ztrymalloc(count * sizeof(streamID))`；`streamIteratorStart(&si, s, &startid, &maxid, 0)` 开一个贯穿整个命令的迭代器；`raxStart(&ri, group->pel)` 后 `raxSeek(">=", startkey, 16)`。循环 `while (attempts-- && count && raxNext(&ri))`（`attempts = count * 10`）：
1. 取 PEL 条目的 `nack` 与它的 ID；`xautoclaimAdvance` 把共享迭代器推进到第一个 ID ≥ 该 PEL ID 的流条目（它缓存当前节点的最后 ID，目标越过节点就直接 `streamIteratorStart(si, s, target, &maxid, 0)` 重定位，否则逐条 `streamIteratorGetID`）。
2. 找不到（消息已被 XDEL）→ `deleted_ids[deleted_id_num++] = id`；`pelListUnlink` → `raxRemove(group->pel)` → 若 `nack->consumer` 也摘它的 PEL → `streamDestroyNACK`（有 consumer 传播 XCLAIM，否则传播 XACK）；`raxSeek(&ri, ">=", ri.key, ri.key_len)` 让迭代器重新落位；`count--`（注释：count 是回复大小上限）。
3. 找到且 `nack->consumer && minidle` 时 `now - delivery_time < minidle` 就 `continue`；否则若持有者不同就从旧消费者 PEL 摘、`pelListUpdate(group, nack, now)`、非 JUSTID 时 `delivery_count++`（到 LLONG_MAX 不再加）、插进 `c2->pel` 并改 `nack->consumer`。回 `JUSTID ? ID : [ID, [f,v,...]]`；字段被消费所以 `have_entry = 0`。`arraylen++`、`count--`、`active_time = now`、传播 XCLAIM、`dirty++`。
循环结束 `streamIteratorStop(&si)`；`raxNext` 一次取「下一个游标」并 `streamDecodeID`；回 `[游标, 认领数组, deleted_ids]`（游标到尾部是 `0-0`）。


## 边界与常见误解

1. **「组游标 last_id 只在投递时前进」——对，且它是「已投递未确认」的边界。** 注释：Consumers that will just ask for more messages will served with IDs > than this。NOACK 的投递同样推进 last_id（只是不入 PEL）。
2. **「已入 PEL 的条目不会被再次投递给别的消费者」——不一定。** `XGROUP SETID` 能把组游标往回拨，于是 `XREADGROUP` 又读到同样的 ID；此时 `raxTryInsert` 失败，复用那条 NACK、转移 `consumer`、`delivery_count` **重置为 1**、`pelListUpdate` 刷新时间。
3. **「XACK 返回错误会停在确认了一半」——不会。** `xackCommand` 先解析完所有 ID 再动手（注释：all or nothing），解析失败时 `goto cleanup`，回错误而不是回 ID 数。
4. **「XACK 不存在的 ID 报错」——不报错。** 组 PEL 里 `raxFind` 不命中就跳过，只计入命中的 `acknowledged`；键或组不存在时直接回 0。`XCLAIM` 对不存在的组回的是 `-NOGROUP`。
5. **「XCLAIM 会改投递时间戳」——会，且默认重置为 now。** `IDLE <ms>` 设为「相对当前的空闲时间」，`TIME <unix-ms>` 设为绝对时间；落在未来的时间会被钳到 `now`（注释：computer time a bit in the future）。不带这两个参数就是 `now`。
6. **「XCLAIM 的 RETRYCOUNT 可以不增计数」——设置 RETRYCOUNT 时直接用给定值；没设置且非 JUSTID 才自增（到 LLONG_MAX 后不再加）；带 JUSTID 时**不自增**（注释：auto-increment unless JUSTID option provided）。**
7. **「FORCE 能给不存在的消息造 PEL」——源码注释写的是「即使不在 PEL 里也建」；但当前实现会先 `streamEntryExists(s, &id)`，**流里不存在的 ID 会被忽略**（注释：the message must exist in the stream, otherwise IDs of non existing messages are ignored），而且如果该 ID 的 PEL 条目还在而消息已被 XDEL，会把它从 PEL 清掉。
8. **「FORCE 也要满足 min-idle-time」——不用。** FORCE 新建的 NACK 的 `consumer` 为 NULL，而 minidle 只对 `nack->consumer != NULL` 的条目检查（`if (nack->consumer && minidle)`）——文档注释也这么写。
9. **「XAUTOCLAIM 返回的 deleted 是别的意思」——它是「PEL 里有、流里已经没有」而被清掉的 ID 列表**（第三项）；第二项是认领到的 `[id, fields]` 或 JUSTID 下的 `id`；第一项是下一次调用的起点游标 ID（走到尾则是 `0-0`）。`COUNT` 默认 100，扫描次数上限是 `COUNT * 10`（`attempts_factor = 10`）。
10. **「XAUTOCLAIM 的 COUNT 限定扫描条数」——它是「返回的条目数」上限。** 注释：count is a limit of the command response size；被删的条目也让 `count--`。
11. **「组游标的推进不进 AOF」——会进。** `streamReplyWithRange` 末尾 `if (spi && propagate_last_id) streamPropagateGroupID(...)`——发 `XGROUP SETID key group id ENTRIESREAD n`；新入 PEL 则发 `XCLAIM ... FORCE JUSTID LASTID`。`xclaimCommand`/`xautoclaimCommand` 结束时调用 `preventCommandPropagation` 因为已经单独发了 XCLAIM；若 `consumer_created && arraylen == 0` 才补发 `XGROUP CREATECONSUMER`。
12. **「XDEL 删除消息后 PEL 会自己清掉」——不会。** XDEL 只管流的条目；组 PEL 里那份 NACK 仍在，直到 `XAUTOCLAIM`/`XCLAIM` 发现消息不存在才清理，或 `XACK` 时 `pelListUnlink`（XACK 不检查消息是否还在）。
13. **「entries_read 总是精确值」——可能无效（`-1`）或估算。** lag 的计算路径：没有条目或流为空 → 0；组 last_id 与 `max_deleted_entry_id` 都落后于 `first_id` → 就是 `s->length`；`entries_read` 有效且 `last_id` 之后没有墓碑 → `entries_added - entries_read`；否则用 `streamEstimateDistanceFromFirstEverEntry`；估不出来就 `null`。
14. **「XGROUP DELCONSUMER 只删名字」——不是。** `streamDelConsumer` 遍历该消费者的 PEL，对每个 NACK 摘 `cgroups_ref`、`pelListUnlink`、从组 PEL `raxRemove`、`streamFreeNACK`；`XGROUP DELCONSUMER` 返回的是删除前它的 pending 数。
15. **「XNACK 是 XACK 失败才出现的东西」——它是一个命令。** `XNACK key group SILENT|FAIL|FATAL IDS numids id... [RETRYCOUNT n] [FORCE]`：把待确认条目退回组 PEL 的 NACK 区（`consumer = NULL`、`delivery_time = 0`、移到时间链头），`delivery_count` 按模式调（SILENT 减一、FAIL 不变、FATAL 设 LLONG_MAX），`RETRYCOUNT` 直接设；`FORCE` 给不在 PEL 里的 ID 新建无主条目。
16. **「XINFO GROUPS 的 lag 一定是个数字」——可能为 null。** `streamReplyWithCGLag` 用 `valid` 标志决定回 `lag` 还是 `addReplyNull`。

## 关键取舍


**源码事实：** 组的游标是「已投递未确认」的位置，不是「已确认」的位置。**源码事实：** 组 PEL 与消费者 PEL **共享同一个 `streamNACK` 对象**，所以转移所有权只需改一个指针。**源码事实：** PEL 之外还挂了一条按投递时间排序的双向链表，用于 O(1) 取最老条目与 O(1) 追加。**源码事实：** 重复投递时**转移**已有 NACK 而不新建，`delivery_count` 被重置为 1。**源码事实：** `XACK` 先全量解析参数再执行，保证「要么全确认要么不确认」。**源码事实：** `XACK` 的回复是实际确认掉的条数。**源码事实：** 组 PEL 的 rax 携带一段自定义元数据用于 INFO Streams 的统计戳。**源码事实：** `FORCE` 允许为不存在的消息 ID 凭空创建 PEL 条目，服务于 AOF 与复制。

**架构推论：** 用「投递即入 PEL、确认才移除」实现至少一次投递，主键是把「处理失败」与「还没处理」区分开；代价是每个消费者都必须记得 XACK，否则待确认列表会无限增长——这也是 XAUTOCLAIM 存在的理由。**架构推论：** 组 PEL 与消费者 PEL 共享 NACK 对象，把「一个消费者转交消息给另一个消费者」的成本降到 O(1)；代价是两份 rax 的一致性必须靠「同时从两边删」来维持，源码里 `xackCommand` 就是严格按这个顺序删的。**架构推论：** 额外维护一条按投递时间排序的双向链表，是为了让「找空闲时间最长的待确认条目」变成 O(1)——否则 XAUTOCLAIM 要在 rax 上做范围扫描。代价是每次投递/确认/转移都要多维护两个指针，三处数据结构必须同步。**架构推论：** 把投递传播成 XCLAIM 而不是传播原始的 XREADGROUP，是为了让副本能重放出完全一致的组状态；代价是持久化流里的命令与用户实际发出的命令不一致，排查时需要额外的心智映射。**架构推论：** 组级最小 `last_id` 用「缓存 + 失效标志位」而不是每次现算，是典型的空间/时间换；代价是缓存失效的那一次要全量扫描所有组。

### 为什么 PEL 是 rax 而不是哈希表

PEL 需要同时支持三件事：「按 ID 精确查」（`XACK`/`XCLAIM`/`XREADGROUP` 的 `raxFind`/`raxTryInsert`）、「按 ID 范围顺序扫」（`XPENDING start end count`、`XAUTOCLAIM start` 的 `raxSeek(">=")` 与 `raxNext`）、「取最小/最大」（`XPENDING` 汇总的 `raxSeek("^")`/`"$"`）。rax 的键是 16 字节大端整数等价表示，天然有序，正好三件事都做。再加上时间链表做「按空闲时间」的 O(1) 头部访问，组 PEL 就同时有了 ID 序与时间序两个视图；代价是同一个 NACK 被多个容器共享引用，每次增删都要四处同步，且共享指针是引用计数由约定（谁拥有、谁释放）而非自动管理。

### 为什么 cgroups_ref 要多一个反向索引

`XTRIM ... ACKED` 要问「这条消息是否还被任何组引用」：`streamEntryIsReferenced` 的前半个条件是「所有组里最小的 `last_id` 是否小于该 ID」（也就是「至少还有一个组没读到它」），这靠 `min_cgroup_last_id` 缓存 O(1) 判断；后半个条件是「它是否在某个组的 PEL 里」——如果只靠遍历所有组的 PEL，成本是组数 × PEL 大小。`cgroups_ref` 把「ID → 哪些组引用」做成 O(1) 的 rax 查找；维护成本是 `streamLinkCGroupToEntry`/`streamUnlinkEntryFromCGroupRef`/`streamCleanupEntryCGroupRefs` 三处每次投递/确认/清理都要动列表。`DELREF` 删除时正是遍历这个列表来清理每个组的 PEL 与消费者的 PEL（一个「chokepoint」，注释说这里一次可能缩小多个组的 PEL，因此 INFO 的统计在这里更新）。

### 为什么投递/认领要改写成 XCLAIM 传播

`XREADGROUP` 这种会改变 PEL 状态（新建 NACK）的命令，其效果在副本/AOF 上不能用同样的 `XREADGROUP` 重放（读命令在副本上不会产生 PEL 变化，且组的 `last_id` 推进也要同步）。所以 `streamPropagateXCLAIM` 发一条幂等的 `XCLAIM key group consumer 0 id TIME <delivery_time> RETRYCOUNT <count> FORCE JUSTID LASTID <group_last_id>`（注释：so that when we read from a consumer group, the XCLAIM that gets propagated to give ownership to the consumer, is also used in order to update the group current ID）；不带消费依赖的 JUSTID 让副本不必去取消息内容。只推进游标（NOACK 或 `XGROUP SETID`）时发 `XGROUP SETID ... ENTRIESREAD`。XCLAIM 命令本身调 `preventCommandPropagation`，因为已经逐条发了传播；消费者自动创建而没认领到任何东西时补发 `XGROUP CREATECONSUMER`。

### 为什么需要 entries_read 与 lag 估算

`entries_added` 是历史总数，`length` 是有效条目数，两者相减就是被删的条目数；组的 `entries_read` 是「从建流到现在这个组逻辑上读过了多少条」。理论上 `lag = entries_added - entries_read` 是精确的；但 `XGROUP SETID` 可以把游标改到任意位置，`XDEL` 会造出「碎片」（被删掉的 ID 之间），此时无法从 ID 反推读了多少条，于是 `entries_read` 可能无效（`-1`），lag 只能按 ID 与碎片的相对位置粗估甚至为 null。`streamEstimateDistanceFromFirstEverEntry` 的几条分支正是「没有碎片时按位置算、有碎片时放弃」。

## 源码落点


- 命令与符号对应：`xgroupCommand` 处理 CREATE/SETID/DESTROY/CREATECONSUMER/DELCONSUMER；`xackCommand` 逐 ID 摘组 PEL/消费者 PEL/时间链/cgroups_ref；`xclaimCommand` 与 `xautoclaimCommand` 共用「转移所有权」的写法但扫描方式不同（逐 ID `raxFind` 对 `raxSeek` 游标）；`xnackCommand` 写 NACK 区；`xpendingCommand` 两个变体；`xinfoCommand` 的 CONSUMERS/GROUPS 与 `xinfoReplyWithStreamInfo`。
- INFO Streams 的采样函数：`streamUpdateCGStat`、`streamRemoveCGStat`、`streamUpdateStreamStat`、`streamStatsReenterStructural`、`streamCGroupSample`、`streamStreamSample`。
- 键空间通知事件：`xgroup-create`、`xgroup-setid`、`xgroup-destroy`、`xgroup-createconsumer`、`xgroup-delconsumer`。

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_stream.c` | `streamCreateCG` | 建消费者组：重名检查返回 NULL、建组 PEL（带统计戳元数据）、建消费者表、设组级游标与已读计数、登记到流的组表 |

### 符号与文件对应

- `src/stream.h`：`streamCG`、`streamConsumer`、`streamNACK`、`streamPropInfo`、`streamReplyRangeArgs`、`SCG_INVALID_ENTRIES_READ`、`STREAM_RWR_*`、`SCC_DEFAULT`。
- `src/t_stream.c`：`streamCreateCG`、`streamFreeCG`、`streamDestroyCG`、`streamLookupCG`、`streamCreateConsumer`、`streamLookupConsumer`、`streamDelConsumer`、`streamLinkCGroupToEntry`、`streamUnlinkEntryFromCGroupRef`、`streamCleanupEntryCGroupRefs`、`streamEntryIsReferenced`、`streamCreateNACK`、`streamFreeNACK`、`streamDestroyNACK`、`streamUpdateCGroupLastId`、`streamUpdateCGStat`、`pelListInsertAfter`、`pelListInsertAtTail`、`pelListUnlink`、`pelListInsertSorted`、`pelListInsertNacked`、`pelListUpdate`、`pelListNackedCount`、`streamPropagateXCLAIM`、`streamPropagateXCLAIMCopyFree`、`streamPropagateXACK`、`streamPropagateGroupID`、`streamPropagateConsumerCreation`、`streamReplyWithRange`、`streamReplyWithRangeFromConsumerPEL`、`streamReplyWithCGLag`、`streamEstimateDistanceFromFirstEverEntry`、`xreadCommand`、`xgroupCommand`、`xackCommand`、`xnackCommand`、`xpendingCommand`、`xclaimCommand`、`xautoclaimCommand`、`xautoclaimAdvance`、`xinfoCommand`、`xinfoReplyWithStreamInfo`、`xsetidCommand`、`streamStatsReenterStructural`、`trackStreamClaimTimeouts`。
- 其他：`src/blocked.c`（阻塞客户端的流唤醒，见 i01 页）；`src/rdb.c` 加载组的 PEL 与 `cgroups_ref`；`src/rax.c`（树实现，e04 页）。

## 参考


- [Redis 源码：t_stream.c](https://github.com/redis/redis/blob/unstable/src/t_stream.c)
- [Redis 文档：流数据类型](https://redis.io/docs/latest/develop/data-types/streams/)
- [Redis 命令：XGROUP](https://redis.io/docs/latest/commands/xgroup/)
- [Redis 命令：XACK](https://redis.io/docs/latest/commands/xack/)
- [Redis 命令：XCLAIM](https://redis.io/docs/latest/commands/xclaim/)

- [Redis 源码：src/t_stream.c（消费者组实现）](https://github.com/redis/redis/blob/unstable/src/t_stream.c)
- [Redis 源码：src/stream.h（streamCG / streamConsumer / streamNACK）](https://github.com/redis/redis/blob/unstable/src/stream.h)
- [Redis 文档：流的消费者组](https://redis.io/docs/latest/develop/data-types/streams/)
- [Redis 命令文档：XREADGROUP / XACK / XCLAIM / XAUTOCLAIM](https://redis.io/docs/latest/commands/xreadgroup/)
- [Redis 命令文档：XPENDING / XGROUP / XINFO](https://redis.io/docs/latest/commands/xpending/)
- [Redis 命令文档：XCLAIM / XAUTOCLAIM](https://redis.io/docs/latest/commands/xclaim/)
- [Redis 命令文档：XNACK](https://redis.io/docs/latest/commands/xnack/)

## 与主核 / AI 的关系

消费者组是 Redis 里最接近「分布式任务队列」的结构：投递即入待确认列表、显式确认才移除、超时未确认可被他人认领（XAUTOCLAIM），配套的 `delivery_count` 就是重试次数。主核要做推理任务的分发与回收，这套语义可以整体照搬，但**「至少一次」必须配套幂等**——Redis 把幂等责任完全推给了使用者（消息可能被投递多次）。

AI 侧的映射非常直接：一批推理请求进流，多个 worker 组成一个消费者组各自读，谁读到谁处理，处理完 XACK；某个 worker 挂掉后，它手里未确认的条目由 XAUTOCLAIM 按空闲时间回收给别的 worker。这里有两个 Redis 的设计细节特别值得注意：一是**重复投递时 `delivery_count` 被重置为 1**（而不是累加），主核若做重试统计必须自己修正这个语义；二是 **`XACK` 是全有或全无**的，参数解析失败不会确认任何一条，这给了客户端一个「要么整批确认、要么一条都不确认」的安全边界。

主核是多写者引擎，Redis 的消费者组建立在单线程顺序推进之上——「组游标只前进」这条不变量在并发下需要额外机制。Redis 用「所有状态变更都在主线程」把它免费拿到，主核必须用锁或事务边界把它显式建立起来；否则两个消费者同时读会拿到重叠的区间，破坏「分摊」语义。

另外，Redis 的组 PEL 是一棵 radix tree、按 ID 排序，它天然只能按 ID 区间检索，无法回答「这个消费者的所有待确认条目」这类查询——主核的 AI 任务场景里，「列出某 worker 的全部在途任务」是高频需求，若直接照抄 radix tree 结构会需要额外的索引；这一点 Redis 是靠消费者各自的 PEL rax 补上的，代价是每次转移都要同步维护两份树。
