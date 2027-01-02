---
project: redis
feature: clients-cron-maintenance
page_type: feature
schema_version: 2
refs:
  - path: src/server.c
    symbols: [clientsCron, clientsCronResizeQueryBuffer, clientsCronResizeOutputBuffer]
---

# 客户端定期维护

<figure class="wiki-viz" data-viz="redis-b05-clients-cron-maintenance" data-kind="flow-chart" data-title="# 客户端定期维护"></figure>

## 一句话职责

周期性给客户端做体检：回收查询缓冲里多余的空间、按实际峰值调整输出静态缓冲的大小、并记下最近占用最大的客户端。

## 先讲个场景

成千上万的客户端都开着连接，每个都可能有没被读走的输入缓冲、用过后留下的大块静态回复缓冲、以及一段时间内占过的最大内存。如果每次定时维护都把全部客户端过一遍，`serverCron` 就会变成延迟来源。Redis 的办法是把维护摊薄：`clientsCron` 每轮只处理 `numclients / server.hz` 个客户端（不少于一个下限），并且**每处理一个就把链表头轮转到尾部**——这样下一轮从头开始，轮到的是另一个客户端；`server.hz` 默认每秒跑十次，于是平均每秒每个客户端都会被看到一次。轮到谁，就调 `clientsCronRunClient`：先做超时检查，再看它的输入缓冲是否浪费（空闲够久就释放，或比近期峰值大一倍以上就缩），看它的静态输出缓冲峰值是否到头（到头就翻倍）或缩下去了（不到一半就减半），记录它在最近一秒里占过的最大内存，并更新内存桶。这一堆动作全部是「安全且可以晚一点做」的，所以摊到每轮一小份才成立。

## 数据结构长什么样


### 伸缩决策依赖的字段

输入侧：`c->querybuf`（输入缓冲，`NULL` 表示下次读用可复用缓冲）、`sdslen`/`sdsalloc`/`sdsavail`（已用、已分配、空闲）、`c->qb_pos`（已处理位置，判断是否有剩余数据）、`c->querybuf_peak`（最近输入峰值）、`c->bulklen`（正在读的批量串长度）、`server.unixtime - c->lastinteraction`（空闲时长）。输出侧：`c->buf`/`c->buf_usable_size`/`c->bufpos`/`c->buf_peak`/`c->buf_peak_last_reset_time`、`c->buf_encoded`（编码缓冲，一旦为真两种伸缩都跳过）。控制项：`server.reply_buffer_resizing_enabled`、`server.reply_buffer_peak_reset_time`。阈值：`PROTO_RESIZE_THRESHOLD`、`PROTO_REPLY_MIN_BYTES`（收缩下限）、`PROTO_REPLY_CHUNK_BYTES`（16KB 初始大小也是扩张上限）、`CLIENTS_CRON_MIN_ITERATIONS`、`CLIENTS_PEAK_MEM_USAGE_SLOTS`（8）。

### 8 个槽位的环形峰值统计

`ClientsPeakMemInput[8]` 与 `ClientsPeakMemOutput[8]` 是两个全局数组，下标是 `server.unixtime % 8`，也就是「最近 8 秒，每秒一个槽」。当前秒由 `CurrentPeakMemUsageSlot` 指出；每次 `clientsCron` 开头把**下一个**槽清零。每轮到的客户端只把自己的输入/输出用量与当前槽比较，大者写进去。查「最近最占内存的客户端」时只扫这 8 个槽，所以不用遍历所有客户端——这就是 `INFO` 的客户端内存峰值部分不会变慢的原因。`clientsCronRunClient` 还调用 `updateClientMemUsageAndBucketInternal`（刷新非共享回复字节），大约每秒一次，允许一个 tick 的松弛。

### 链表节点上的「轮转」不产生新对象

每个客户端在全局客户端链表里有一个固定的节点，节点本身不持有别的状态，只是「上一个/下一个」两个指针加一个指向客户端的值指针。轮转头节点到尾部是纯粹改指针的操作：把第一个节点摘下来接在最后一个节点之后，客户端结构体里的东西一个字节都不动。所以「处理一个客户端」和「改变链表顺序」是同一轮里先后两个独立动作，客户端并不知道自己刚刚被轮转过。这样一来，维护遍历的复杂度只取决于每轮处理的份数，而公平性由节点顺序保证，不需要给客户端编号或维护一个访问时间戳。

### 内存桶与每个客户端的占用记录

`updateClientMemUsageAndBucketInternal` 在每个被轮到的客户端上记下它「此刻占了多少内存」，并把它放进一个按占用大小分档的桶里（内存桶是客户端淘汰用的索引，b06 用）。客户端上的相关字段包括当前的输入输出字节合计、上一次刷新非共享回复字节的时刻，以及一个桶的链表节点。按时间窗口计，每个客户端大约每秒才会被刷新一次；刷新时使用 `now - last_unshared_refresh + 一个 tick 的余量` 判定，这样被轮转的节奏稍微错开时也不会把刷新推迟到两秒。

## 机制是什么



`clientsCron` 是 `serverCron` 每轮都会调的维护入口（见 a03）。它要面对一个矛盾：客户端可能有成千上万个，但每一轮 cron 的时间预算有限，逐个全量处理会把 cron 变成延迟来源。

Redis 的解法是**增量式公平分摊**——每轮只处理 `numclients / server.hz` 个客户端，靠把链表头节点轮转到尾部来保证每个客户端最终都会被轮到。真正对单个客户端动手的是三个函数：`clientsCronResizeQueryBuffer`（回收输入缓冲冗余）、`clientsCronResizeOutputBuffer`（调整输出静态缓冲大小）、以及配套的峰值跟踪。

本页只讲周期性维护本身。客户端的创建与释放在 b01；因为内存压力而**主动**踢客户端是 b06。

### 为什么要「增量 + 轮转」

`serverCron` 是单线程事件循环里的时间事件回调（见 a03），它每轮的工作量必须可控，否则一个周期维护就会让整个服务端卡顿。`clientsCron` 把「所有客户端」这份总量拆成 `hz` 份，每轮只做一份；轮转链表头保证了下一轮处理的是另一批，而不是总是同一批。`iterations` 同时受下限约束（至少 `CLIENTS_CRON_MIN_ITERATIONS` 个，客户端少于它时全部处理），避免客户端很少时维护被跳得太久。由于 `server.hz` 会按客户端数动态上调（a03），每轮处理的量即使在客户端很多时也不会失控。

### 为什么各项维护检查按这个顺序排

`clientsCronRunClient` 里的几个检查有先后：先看这个客户端是否已经超时（`clientsCronHandleTimeout`），若已被判为超时就返回非零、后面的维护都不再做；接着回收输入缓冲、伸缩输出缓冲，再记录它近期占过的峰值内存与最新内存桶。把会「终止客户端」的检查放在最前面，后面那些只做内存整理的动作就天然不用考虑对象是否已被释放——它们要么处理一个仍存活的客户端，要么根本不会被执行。反过来，内存整理与峰值记录都不会终止客户端，所以它们的返回值恒为零，顺序上互相独立。

## 怎么实现的


**`clientsCron` 的分摊逻辑。**

```c
int numclients = listLength(server.clients);
int iterations = numclients/server.hz;
if (iterations < CLIENTS_CRON_MIN_ITERATIONS)
    iterations = (numclients < CLIENTS_CRON_MIN_ITERATIONS) ?
                 numclients : CLIENTS_CRON_MIN_ITERATIONS;
```

`CLIENTS_CRON_MIN_ITERATIONS` 在 `src/server.h` 里定义为 5。注释解释：即使达不到「每秒处理每个客户端一次」的契约，也至少处理几个客户端。

然后是峰值槽的推进：

```c
CurrentPeakMemUsageSlot = server.unixtime % CLIENTS_PEAK_MEM_USAGE_SLOTS;
int zeroidx = (CurrentPeakMemUsageSlot+1) % CLIENTS_PEAK_MEM_USAGE_SLOTS;
ClientsPeakMemInput[zeroidx] = 0;
ClientsPeakMemOutput[zeroidx] = 0;
```

`CLIENTS_PEAK_MEM_USAGE_SLOTS` 在 `src/server.c` 里定义为 8。这一段的注释解释了整个环形数组方案：数组按 `UNIXTIME % 8` 索引，每个槽对应最近的一秒；想知道「最近几秒的峰值」只需扫这 8 个槽取最大值，而不必对全部客户端做一次 O(N) 扫描——注释说这是为了避免 `INFO` 命令变慢。注释也坦白了它的不精确之处：若 `serverCron` 因慢命令而没能按正常频率运行，数组里可能残留超过 8 秒的旧数据；「但这不是问题，因为我们只想知道从内存占用的角度看，最近是否出现过特别奢侈的客户端」。

遍历循环：

```c
while(listLength(server.clients) && iterations--) {
    head = listFirst(server.clients);
    c = listNodeValue(head);
    listRotateHeadToTail(server.clients);
    if (c->tid != IOTHREAD_MAIN_THREAD_ID) continue;
    clientsCronRunClient(c);
}
```

`listRotateHeadToTail` 就是公平性的实现——注释写明「取当前头节点，处理它，然后把头转到尾，这样我们就能一步一步公平地迭代所有客户端」。`c->tid != IOTHREAD_MAIN_THREAD_ID` 的客户端被跳过，注释说明由 I/O 线程的 `IOThreadClientsCron`（定义在 `src/iothread.c`）处理。

**`clientsCronRunClient` 是单客户端的维护流水线**（`src/server.c`）。它的注释定下了协议：各个检查函数返回非零表示客户端应被终止。它依次做：

1. `clientsCronHandleTimeout(c, now)`（定义在 `src/timeout.c`）——超时检查。
2. `clientsCronResizeQueryBuffer(c)`。
3. `clientsCronResizeOutputBuffer(c, now)`。
4. `clientsCronTrackExpansiveClients(c)`。
5. 每秒刷新一次非共享回复字节：`int unshared_refreshed = c->last_unshared_refresh + 1000 - 1000/server.hz <= now;`。注释解释这个「多加一个 tick 的余量」：否则一个客户端若在上次刷新后略少于一秒被访问到，就得再等一轮，刷新会被推迟到约 2 秒。
6. `updateClientMemUsageAndBucketInternal(c, unshared_refreshed)`；若返回 0（该客户端不可驱逐）则退化为 `updateClientMemoryUsage(c)`。注释解释了为什么不能直接遍历所有客户端算一遍：那太慢，会让 `INFO` 命令太慢，所以改成增量计算。
7. `closeClientOnOutputBufferLimitReached(c, 0)`——这是本组里**唯一**的同步关闭点（见 b03）。

**`clientsCronResizeQueryBuffer`：回收输入缓冲的冗余。**

```c
if (c->querybuf == NULL) return 0;          /* 用的是可复用查询缓冲，无事可做 */
size_t querybuf_size = sdsalloc(c->querybuf);
time_t idletime = server.unixtime - c->lastinteraction;
if (sdsavail(c->querybuf) > 1024*4) {
```

注释说：只有当缓冲确实浪费了至少几 KB 时才值得回收（`1024*4` 是硬编码字面量）。触发条件有两个：

**条件一：空闲超过 2 秒**（`idletime > 2`）。

```c
size_t remaining = sdslen(c->querybuf) - c->qb_pos;
if (!(c->flags & CLIENT_MASTER) && !remaining) {
    sdsfree(c->querybuf);
    c->querybuf = NULL;
} else {
    c->querybuf = sdsRemoveFreeSpace(c->querybuf, 1);
}
```

注释解释：客户端不是主库且没有待处理数据时，可以安全地在下次读取时改用可复用查询缓冲，所以直接把 `querybuf` 释放掉并置 NULL；**不立刻**把它挪进可复用缓冲，因为如果给这个客户端分配过私有查询缓冲，说明它很可能很快还会再用。

**条件二：缓冲相对近期峰值过大。**

```c
} else if (querybuf_size > PROTO_RESIZE_THRESHOLD && querybuf_size/2 > c->querybuf_peak) {
    size_t resize = sdslen(c->querybuf);
    if (resize < c->querybuf_peak) resize = c->querybuf_peak;
    if (c->bulklen != -1 && resize < (size_t)c->bulklen + 2) resize = c->bulklen + 2;
    c->querybuf = sdsResize(c->querybuf, resize, 1);
}
```

`PROTO_RESIZE_THRESHOLD` 在 `src/server.h` 里定义为 `1024*32`（32KB）。注释说明裁剪的边界：不裁到近期峰值以下，也不裁到小于当前 bulk 长度（正在读一个 bulk 时不能把缓冲缩到装不下它）。

收尾是把峰值重置，供下一轮比较：

```c
c->querybuf_peak = c->querybuf ? sdslen(c->querybuf) : 0;
if (c->bulklen != -1 && (size_t)c->bulklen + 2 > c->querybuf_peak)
    c->querybuf_peak = c->bulklen + 2;
return 0;
```

函数注释明确：**它永远返回 0，因为它从不终止客户端**。

**`clientsCronResizeOutputBuffer`：按峰值调整输出静态缓冲的大小。** 函数头的注释给出了完整规则：若最近观察到的峰值等于缓冲大小，就扩容一倍；若峰值不到缓冲大小的一半，就缩一半。峰值每 `server.reply_buffer_peak_reset_time` 毫秒重置一次。

```c
const size_t buffer_target_shrink_size = c->buf_usable_size/2;
const size_t buffer_target_expand_size = c->buf_usable_size*2;
if (!server.reply_buffer_resizing_enabled) return 0;
if (c->buf_encoded) return 0;
```

注释解释了第二条早退：编码缓冲里记录着「最后部分写入的 `payloadHeader` 指针」，重新分配会让这个指针失效，所以编码缓冲不参与 resize。

两条调整路径：

```c
if (buffer_target_shrink_size >= PROTO_REPLY_MIN_BYTES &&
    c->buf_peak < buffer_target_shrink_size )
{
    new_buffer_size = max(PROTO_REPLY_MIN_BYTES, c->buf_peak+1);
    server.stat_reply_buffer_shrinks++;
} else if (buffer_target_expand_size < PROTO_REPLY_CHUNK_BYTES*2 &&
    c->buf_peak == c->buf_usable_size)
{
    new_buffer_size = min(PROTO_REPLY_CHUNK_BYTES, buffer_target_expand_size);
    server.stat_reply_buffer_expands++;
}
```

`PROTO_REPLY_MIN_BYTES` 在 `src/server.h` 里定义为 `1024`（回复缓冲的下限），`PROTO_REPLY_CHUNK_BYTES` 是 `16*1024`。把两个条件合起来读：**收缩的下限是 1KB**（`max(PROTO_REPLY_MIN_BYTES, buf_peak+1)`）；**扩容止步于 16KB**——扩容分支的成立条件是 `buf_usable_size*2 < PROTO_REPLY_CHUNK_BYTES*2`，也就是「当前可用大小还不到 16KB」才允许扩，而扩完的新大小取 `min(PROTO_REPLY_CHUNK_BYTES, buf_usable_size*2)`，最多到 16KB。静态缓冲一旦涨到 16KB，条件 `16384*2 < 32768` 就不再成立，于是永远停在 16KB，超出的回复必然落到回复链表里。

新缓冲必须装得下已写入的字节，这一点由断言保证：

```c
serverAssertWithInfo(c, NULL, (!new_buffer_size) || (new_buffer_size >= (size_t)c->bufpos));
```

峰值重置：

```c
if (server.reply_buffer_peak_reset_time >= 0 &&
    now_ms - c->buf_peak_last_reset_time >= server.reply_buffer_peak_reset_time)
{
    c->buf_peak = c->bufpos;
    c->buf_peak_last_reset_time = now_ms;
}
```

注释说这是为了让空闲客户端开始收缩。

真正替换时用 `zmalloc_usable(new_buffer_size, &c->buf_usable_size)` 新分配、`memcpy` 走已用的 `c->bufpos` 字节、`zfree` 旧缓冲。函数同样**恒返回 0**。

**峰值跟踪 `clientsCronTrackExpansiveClients`。** 输入侧用量 = `querybuf` 的大小 + `all_argv_len_sum` + `argv` 数组本身；输出侧用量 = `getClientOutputBufferMemoryUsage(c)`。两者分别与当前秒槽里的历史最大值比较并取大。

### `clientsCronResizeOutputBuffer` 的三段逻辑

**判断目标大小。** 先用 `c->buf_usable_size` 算出两个目标：缩到一半、扩到两倍。收缩只在「缩后目标不小于最小缓冲 `PROTO_REPLY_MIN_BYTES`、且近期峰值 `buf_peak` 小于缩后目标」时发生，新大小取 `max(PROTO_REPLY_MIN_BYTES, buf_peak+1)`；扩张只在「扩后目标小于初始块的两倍且峰值恰好等于当前可用大小」时发生，新大小取 `min(PROTO_REPLY_CHUNK_BYTES, 扩后目标)`；两者都不满足则不改。**重置峰值。** 距上次重置超过 `server.reply_buffer_peak_reset_time` 毫秒时，把 `buf_peak` 重置为当前 `bufpos` 并刷新时间戳。**换缓冲。** 有新大小时 `zmalloc_usable` 分配新缓冲、把旧内容 `memcpy` 过去、`zfree` 旧缓冲。整个过程在 `reply_buffer_resizing_enabled` 为真且不是编码缓冲时才进行。

### `clientsCronResizeQueryBuffer` 的两支

**空闲支（idletime > 2）。** 非主节点且没有待处理字节（`sdslen - qb_pos == 0`）时，释放 `querybuf` 并置空让下次读走可复用缓冲；否则 `sdsRemoveFreeSpace(querybuf, 1)` 只移除尾部空闲。**非空闲支。** 当 `querybuf_size > PROTO_RESIZE_THRESHOLD` 且 `querybuf_size/2 > querybuf_peak` 时，算出目标 `resize = sdslen`，若不足峰值就抬到峰值、若正在读的批量长度加二更大就抬到它，最后 `sdsResize(querybuf, resize, 1)`。两支之外还有 `if (sdsavail(querybuf) <= 4KB)` 直接跳过。结尾无论如何都刷新 `querybuf_peak`。

## 一次操作里数据怎么变


### 一个空闲客户端的输入缓冲被回收

某客户端发完一批命令后空闲下来，它的输入缓冲 `c->querybuf` 里可能还留着大块的空闲容量（`sdsavail > 4KB`），且已空闲超过两秒（`idletime > 2`）。`clientsCron` 的轮转轮到它，`clientsCronRunClient` 先做过期/超时检查，然后进入 `clientsCronResizeQueryBuffer`。此时它是非主节点客户端并且没有待处理的数据（`sdslen - qb_pos == 0`），函数于是 `sdsfree(c->querybuf)` 并把 `c->querybuf = NULL`；该客户端下次有读事件时会改用可复用输入缓冲，从而不再占着那份被缩小的旧缓冲。与之对照：如果还有没处理完的字节，就走另一支——`sdsRemoveFreeSpace(c->querybuf, 1)` 只去掉尾部的空隙，保留现有内容。最后把 `c->querybuf_peak` 重置为当前已用长度（或正在读的批量长度加二，如果更大）。如果它正在读一个大批量串（`bulklen != -1`），即使空闲条件成立也走 else 支，且收缩的结果不会比 `bulklen+2` 小——因为那部分字节马上会被用到。

### 一个持续有回复的客户端的输出缓冲如何先扩后缩

假设该客户端的静态缓冲初始为十六千字节。大量回复令 `buf_peak` 达到可用大小的上限，于是下一轮轮到它时，`clientsCronResizeOutputBuffer` 发现峰值等于可用大小且扩后目标不超过初始块的两倍，就把新大小设为两倍并把旧内容拷过去；此后它峰值一直在上限，扩张条件不再满足，缓冲停在两倍。随后这个客户端空闲下来：过了 `reply_buffer_peak_reset_time` 的窗口，峰值被重置为当前已用字节（很小的数），下一轮里缩后目标不低于最小缓冲且峰值小于它，于是算出 `max(最小值, 峰值+1)` 的新大小，分配新缓冲、拷走当前内容、释放旧缓冲，并让收缩计数加一。一连几轮窗口之后它会缩到最小。每轮还可能有别的动作：同时输入缓冲可能已被空闲判定释放并置空，轮转、内存桶刷新照常进行。

## 边界与常见误解

1. **「每轮 cron 全量遍历所有客户端」——不是。** 只处理 `numclients/hz` 个（有下限），并把处理过的头节点轮转到尾部，下一轮从头开始。
2. **「输入缓冲会不断变小」——不会。** 只有 `sdsavail > 4KB` 且满足两个条件之一（空闲超过两秒，或者大小超过阈值且比近期峰值大一倍以上）才会动；否则保持原样。
3. **「输出缓冲每次 cron 都重新分配」——不会。** 仅在峰值等于当前可用容量且可扩容时翻倍，或者峰值不到一半且不低于最小值时收缩；`clientsCronResizeOutputBuffer` 永远返回 0，从不因此终止客户端。
4. **「编码过的缓冲也能伸缩」——不能。** `c->buf_encoded` 为真时直接返回——编码缓冲里有指向某段的指针，重分配会让指针失效。
5. **「IO 线程上运行的客户端也由主线程维护」——不是。** `c->tid != IOTHREAD_MAIN_THREAD_ID` 的客户端在轮转时被跳过，交给 `IOThreadClientsCron`。
6. **「clientsCron 是每客户端精确每秒一次」——只是平均。** 轮转与轮数保证分摊，但慢命令会让 `serverCron` 的节拍拉长，个别客户端可能隔几轮才被轮到。
7. **「`clientsCronResizeQueryBuffer` 会断开客户端」——不会。** 只有超时检查 `clientsCronHandleTimeout` 等机会返回非零终止；伸缩函数总是返回 0。

## 关键取舍


**源码事实：** 每轮只处理 `numclients / server.hz` 个客户端，靠链表头尾轮转实现公平分摊；最少数是 5。**源码事实：** 两个 resize 函数都恒返回 0，从不终止客户端；终止判断集中在 `clientsCronRunClient` 的最后一行。**源码事实：** 查询缓冲的回收有两个互相独立的触发条件——空闲超 2 秒、或相对近期峰值过大（阈值 32KB）。**源码事实：** 输出静态缓冲的收缩下限是 1KB、扩容止步于 16KB（`PROTO_REPLY_CHUNK_BYTES`），编码缓冲不参与 resize。**源码事实：** 峰值跟踪用 8 槽环形数组，按 `unixtime % 8` 索引。**源码事实：** I/O 线程上的客户端由 `IOThreadClientsCron` 单独处理，主线程的 `clientsCron` 直接跳过。

**架构推论：** 把全量维护改成增量分摊，是把「每个客户端每秒一次」的软契约换成了「平均每秒一次、偶尔某个客户端被多等一轮」的硬摊销——源码注释自己承认这个契约「无法严格保证」，因为 `serverCron` 可能因为慢命令而低于 `server.hz` 的频率。**架构推论：** 输出缓冲「按峰值缩放」比「固定 16KB」更省内存，代价是客户端会经历缓冲反复扩缩带来的 `realloc` 抖动；把扩容止步在 16KB（`PROTO_REPLY_CHUNK_BYTES`）是刻意的分界——静态缓冲是热路径上的单块内存，再大就该交给回复链表分段管理，而不是让单块缓冲无节制地增长。**架构推论：** 查询缓冲在空闲后直接释放（而不是原地收缩）省掉了「下次还要再分配」的往返，代价是要靠 `c->querybuf == NULL` 这个额外状态来表示「当前没有私有缓冲」——Redis 用一个线程局部的可复用缓冲兜住了这个空窗。**架构推论：** 峰值跟踪用固定 8 槽而非精确时间戳，是拿精度换常数级开销；源码注释主动承认了这个不精确性并说明为什么可以接受。

### 一个时间窗口 vs 精确峰值

`buf_peak` 与 `querybuf_peak` 都是「最近一段时间的峰值」：窗口一到就重置为当前已用。这使空闲客户端的缓冲能逐步缩回去，但代价是刚过窗口峰值就忘记——一个周期性使用的客户端可能在低峰处被缩了些，下次高峰又扩回来，形成来回分配。用简单的「比较当前峰值」换掉了对历史分布的完整跟踪。

### 输出缓冲的扩张上限

扩张目标被钳在 `PROTO_REPLY_CHUNK_BYTES`（16KB）以内——它不负责把静态缓冲扩到很大：大回复本来就会溢出到回复链表 `c->reply`（b02），静态缓冲只是首块。收缩下限 `PROTO_REPLY_MIN_BYTES` 也是为了让最忙的客户端不至于每次都分配。

### 相对「内存用完再回收」的取舍

这里只做「空闲/峰值下滑时顺手回收」，内存紧张时的强制回收另走一条路（内存桶与淘汰，见 b06）。客户端级的内存管理因此分成两层：这一页的周期性整理，和那一页的按需驱逐。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server.c` | `clientsCron` | 增量遍历客户端：按 `numclients/server.hz` 分摊迭代、推进峰值槽、跳过 I/O 线程客户端 |
| `src/server.c` | `clientsCronResizeQueryBuffer` | 回收查询缓冲冗余：空闲后释放、或按近期峰值裁剪，并重置峰值 |
| `src/server.c` | `clientsCronResizeOutputBuffer` | 按峰值缩放输出静态缓冲：过载扩容、闲置收缩，带上下限与编码缓冲豁免 |

### 符号与文件对应

- `src/server.c`：`clientsCron`、`clientsCronRunClient`、`clientsCronResizeQueryBuffer`、`clientsCronResizeOutputBuffer`、`clientsCronTrackExpansiveClients`、`clientsCronHandleTimeout`、`ClientsPeakMemInput`/`ClientsPeakMemOutput`/`CurrentPeakMemUsageSlot`。
- `src/server.h`：`CLIENTS_CRON_MIN_ITERATIONS`、`CLIENTS_PEAK_MEM_USAGE_SLOTS`、`PROTO_REPLY_MIN_BYTES`、`PROTO_REPLY_CHUNK_BYTES`、`PROTO_RESIZE_THRESHOLD`、`server.reply_buffer_resizing_enabled` / `reply_buffer_peak_reset_time`。
- `src/networking.c`：`updateClientMemUsageAndBucketInternal`、`updateClientUnsharedReplyBytes`、`getClientOutputBufferMemoryUsage`。

## 参考


- [Redis 源码：server.c](https://github.com/redis/redis/blob/unstable/src/server.c) —— 客户端定期维护与内存桶更新的实现。
- [Redis 源码：server.h](https://github.com/redis/redis/blob/unstable/src/server.h) —— `PROTO_RESIZE_THRESHOLD`、`PROTO_REPLY_MIN_BYTES`、`PROTO_REPLY_CHUNK_BYTES`、`CLIENTS_CRON_MIN_ITERATIONS` 等常量。
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/) —— 客户端缓冲占用与内存统计的官方说明。
- [Redis 命令：INFO](https://redis.io/docs/latest/commands/info/) —— 客户端内存与峰值统计的对外呈现。

- [Redis 源码：src/server.c（clientsCron 与缓冲伸缩）](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 文档：客户端配置与内存使用](https://redis.io/docs/latest/develop/reference/clients/)
- [Redis 配置参考：client-output-buffer-limit 等](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

「把周期性维护摊到时间片上、按增量而非全量做」是 Redis 在单线程里的必然选择，主核的多写者引擎可以直接用后台线程做全量维护，不必学这套摊销。但**按实际峰值缩放缓冲**这个思路值得主核借鉴：Redis 的客户端缓冲大小是自适应的，主核的会话/结果缓冲若是固定大小，在「少量大请求」与「大量小请求」两种负载下都会浪费——主核可以按会话历史峰值为每个连接分配缓冲档位。对 AI 场景尤其相关：一次推理的 token 输出量跨度极大，固定缓冲要么太小造成反复扩缩，要么太大长期占用；按会话峰值调整更贴合实际。此外 Redis 的「空闲即释放私有缓冲」也提示主核：长连接 AI 会话在两轮推理之间的空闲期应当归还内存，而不是一直占着。
