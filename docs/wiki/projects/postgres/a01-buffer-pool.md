---
project: postgres
feature: buffer-pool
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/buffer/bufmgr.c
    symbols: [ReadBufferExtended, BufferAlloc, FlushBuffer]
  - path: src/backend/storage/buffer/freelist.c
    symbols: [StrategyGetBuffer, StrategySyncStart]
---

# 共享缓冲池与替换

<figure class="wiki-viz" data-viz="postgres-a01-buffer-pool" data-kind="flow-chart" data-title="共享缓冲池与 clock sweep 替换"></figure>

## 一句话职责



共享缓冲池把关系页缓存为全实例可协作访问的共享帧：命中时 pin 住帧、未命中时挑一个可回收的受害者、脏页先写回，并用 clock sweep 而不是精确 LRU 来决定淘汰谁。

## 先讲个场景

读完这一页，你应该能回答：一次 `SELECT` 要读一页，为什么在动不动就内存大的机器上还要先 pin 一下？为什么库里的页缓存比操作系统页缓存多做了一层？

PostgreSQL 的共享缓冲池是每个后端都看得见的一块共享内存：`shared_buffers` 默认 128MB，里面是一排固定大小的页帧，每帧 8KB（`BLCKSZ`）。一个后端要读某张表的某一页，不会先摸文件，而是先问缓冲池：这一页在不在？在就把它 pin 住直接用；不在就挑一个帧，把原来装着的页赶出去，再把新页读进来。

这条路上有四个角色要分清楚，它们经常被混成一件事：

- **分区锁**（`BufMappingPartitionLock`）保护的是缓冲表，不是页内容。它只在查表、插表、改表时持有，持有时间很短。
- **pin**（`BufferDesc.state` 里的 18 位 refcount）表示「这一帧我正在用，你不能把它换掉」。
- **内容锁**（同一个 state 变量里的 lock 位）表示「页内容正在被读或写」。它和 pin 是两回事：pin 了不等于锁了。
- **页的有效性**（`BM_VALID`）：帧在表里不代表内容已经读进来；`PinBuffer` 可能返回 valid=false。

理解了这四者的分工，再看 `ReadBufferExtended` 那一串调用就不乱了：它做的事是「让调用者拿走一个能放心用的 buffer」，而不是「读一个文件」。

## 数据结构长什么样

### 三个共享结构，一个私有结构

- **BufferTag**（`buf_internals.h`）：`spcOid`、`dbOid`、`relNumber`、`forkNum`、`blockNum` 五个字段，决定「这一帧装的是哪个表的第几页」。它是缓冲表的键，也是哈希函数的输入。注释里特别说明它必须能独立决定写到哪个文件，不依赖 `pg_class` 或 `pg_tablespace`——因为写回那一端可能是一个还看不见这个关系的后端。
- **BufferDesc**：`BufferTag tag`、`int buf_id`、`pg_atomic_uint64 state`、`int wait_backend_pgprocno`、`PgAioWaitRef io_wref`、`proclist_head lock_waiters`。注释特意把这些字段压进 64 字节，因为 `BufferDescPadded` 按缓存行对齐；`wait_backend_pgprocno` 是「有人在等这个 pin 归零」的唯一等待者槽位，配合 `BM_PIN_COUNT_WAITER` 位用。
- **BufferStrategyControl**（`freelist.c`）：`nextVictimBuffer`（原子，只增不减）、`completePasses`、`numBufferAllocs`（原子）、`bgwprocno`，加一把 `buffer_strategy_lock` 自旋锁。它只是一小块统计与控制信息，不存任何页。
- **BufferAccessStrategyData**（`freelist.c`）：`btype`、`nbuffers`、`current`，以及弹性数组 `buffers[]`。它是「ring」——每类访问（批量读、批量写、vacuum）一小圈专用帧；`buffers[]` 里 `InvalidBuffer`（0）表示这个槽还没选过页。

### `state` 这一个 64 位字同时装着五样东西

`buf_internals.h` 的开头把位宽写死了：18 位 refcount、4 位 usage count、12 位 flags、18 位共享锁计数、1 位 share-exclusive、1 位 exclusive。合并进一个原子变量，是为了让「加 refcount」「减 usage count」「上锁」都能用一次 CAS 完成，不必真的去拿缓冲区头自旋锁。

`#define BUF_REFCOUNT_BITS 18` 下面的 `StaticAssertDecl` 就是那句 `parts of buffer state space need to be <= 64` 的落点：位宽加不上去，所以这五项的设计是定死的。

### 缓冲表与分区

`NUM_BUFFER_PARTITIONS` 个分区锁，映射规则是 `BufTableHashPartition(hashcode) = hashcode % NUM_BUFFER_PARTITIONS`，注释里强调这个数必须是 2 的幂。每个后端手里还有一张**私有**的引用计数表：本地的 pin 次数记在那里，共享的 refcount 才是「别的后端也看得见」的那个数。两张表的差别意味着：同一页被同一个后端 pin 两次，共享 refcount 只记它自己数出来的一次增长，私有表记两次。

### 两个容易漏掉的字段

`wait_backend_pgprocno`：当有后端要把某个页整个作废（比如删表）时，它必须等这个页上的所有 pin 消失，于是把自己的 procno 写进这个字段并置 `BM_PIN_COUNT_WAITER`。同一时刻一个 buffer 只允许一个这样的等待者。

`lock_waiters`：等这一页内容锁的 PGPROC 队列。它是 `proclist_head`，在 `BufferDesc` 尾部；注释里说这个字段和 `wait_backend_pgprocno` 都由缓冲区头自旋锁保护。

### 两个状态常量

`BM_TAG_VALID` 表示这个 tag 已经登记进缓冲表；`BM_VALID` 表示页内容已经读进来、可用；`BM_DIRTY` 表示内容和磁盘不一致；`BM_IO_IN_PROGRESS` 表示有 I/O 正在跑。四个位各管一段，缺一个都会出问题：没有 `BM_TAG_VALID` 的表项查不到，没有 `BM_VALID` 的 `found` 不成立，没有 `BM_DIRTY` 就不会被写回。

## 机制是什么



PostgreSQL 的 shared buffers 是共享内存中的固定页帧集合（默认 `shared_buffers` 128MB、每帧 8KB）。每个共享帧都带一份 `BufferDesc` 描述符：它记录这个帧装的是哪一页（`BufferTag`）、被 pin 了几次（`refcount`）、最近被访问了几轮（`usage_count`）、以及脏/有效/正在读这些状态位。缓冲表（一个哈希表）负责把「页的身份」映射到描述符，因此查页就是查这张表。

命中时只做一件事：把 refcount 加一。pin 一旦成立，别的后端就不能把这帧当成受害者换掉；页内容的读写互斥由**内容锁**负责，它和 pin 是两套机制——pin 住不代表拿了锁。未命中时 `BufferAlloc` 协调两件事：先在缓冲表里查一次（可能别人刚好插了同一个 tag），再向 `StrategyGetBuffer` 要一个 pin 住的受害者，把它的 `tag` 改成新页的标识，然后安排一次 I/O 把页读进来。

替换策略是近似 clock sweep：没有全局的 LRU 链表，只有一枚在 `BufferStrategyControl.nextVictimBuffer` 里不断前进的表针，加上每个帧 4 位的 `usage_count`。被访问过的页 usage_count 会被加一，扫描时先减它，减到 0 的那一轮才可能被选中。`GetBufferFromRing` 给批量顺序扫描（`BAS_BULKREAD` 之类）留了一小圈专用帧，避免它们把整个缓冲池冲刷一遍。

写回由 `FlushBuffer` 完成：它先取页上的 LSN 并让 WAL 刷到这个位置（只对 `BM_PERMANENT` 的页做），再经存储管理器把页写出去、清掉脏标记。缓冲池本身不定义持久化协议，也不判断事务可见性——它只负责「哪些页在内存里、谁在用、什么时候写回」。

补充三点。第一，`BufferAlloc` 的注释写明它「DMA 没有持有任何锁」：进入时没有锁，返回时也没有锁，锁的获取与释放全在函数体里成对出现。第二，未命中路径上的受害者帧是「先拿到、再登记」：中间那段时间它仍是原来那一页，所以别的后端依然能查表查到它，这也是 `BufTableInsert` 必须再判一次的原因。第三，`StrategyGetBuffer` 只会返回「没有被任何 pin 引用」的帧，但它在返回前已经把这帧 pin 给了调用者，注释说得很清楚：调用方要负责用 `TrackNewBufferPin()` 记账。

## 怎么实现的



`ReadBufferExtended` 是通常的同步读入口：处理完 fork/block 之后交给 `ReadBuffer_common`，后者按 `mode` 分流——`P_NEW` 走 `ExtendBufferedRel`，`RBM_ZERO_AND_LOCK` 走 `PinBufferForBlock` 加 `ZeroAndLockBuffer`，其余走 `StartReadBuffer` 加 `WaitReadBuffers`。普通路径下 `readflags` 带 `READ_BUFFERS_SYNCHRONOUS`，所以一页真的不在内存时，这个后端会等 I/O 完成。

`BufferAlloc` 是并发协调的核心。它先按 `BufTableHashCode` 算哈希并用 `BufMappingPartitionLock` 拿分区锁：拿共享锁查表，命中就 `PinBuffer`；未命中在释放锁后向 `GetVictimBuffer` 要一个受害者，再拿排他锁 `BufTableInsert` 把这个新 tag 登记进去。如果插入时发现别人已经登记了同一个 tag，就把自己拿到的受害者 `UnpinBuffer` 还回去，改用别人的那一帧。改 tag 要用 `LockBufHdr` 拿缓冲区头自旋锁，改完置 `BM_TAG_VALID`。

`PinBuffer` 本身不用锁，它在 `state` 这个 64 位字上做 CAS：refcount 加一、usage_count 加一（默认策略下加到上限 `BM_MAX_USAGE_COUNT`）。`state` 里同时装着 18 位 refcount、4 位 usage count、12 位标志和锁计数字段，所以一次 CAS 能把几件事一起做完。

替换在 `freelist.c`：`StrategyGetBuffer` 先试 `GetBufferFromRing`（有策略对象时），槽位里 usage_count 为 0 或 1 的页可以被复用；拿不到就进 clock sweep，每轮 `ClockSweepTick` 用一次原子加把 `nextVictimBuffer` 往前推一格。扫到的帧如果 refcount 非 0 就跳过并减 `trycounter`，减到 0 说明所有帧都被 pin 住，直接报 `could not find an unpinned shared buffer`；usage_count 非 0 就先减一，复位 `trycounter` 继续扫。`StrategySyncStart` 给 bgwriter 返回扫描起点（`nextVictimBuffer % NBuffers`）和已完成轮数。

写回路径是 `GetVictimBuffer` 见到 `BM_DIRTY` 时用条件方式拿内容锁，拿不到就换一个受害者；`FlushBuffer` 里先 `StartSharedBufferIO`，再 `BufferGetLSN` 与 `XLogFlush`（仅永久页），然后 `PageSetChecksum`、`smgrwrite`、`TerminateBufferIO`。I/O 进行中 `BM_IO_IN_PROGRESS` 保证只有一个后端在写这一页。

补充三个实现细节。其一，`PinBufferForBlock` 只是按 `relpersistence` 分流：临时关系走 `LocalBufferAlloc`（本地缓冲，不进共享池），其余走共享的 `BufferAlloc`。其二，`PinBuffer` 里如果这个后端已经 pin 过这一页（本地的 `PrivateRefCountEntry` 命中），它只是把本地计数加一，不去碰共享的 `state`；私有表里空出来的 pin 槽位靠 `ReservePrivateRefCountEntry()` 预先预留。其三，命中后 `PinBuffer` 返回的 `valid` 若为假，`BufferAlloc` 会把 `*foundPtr` 改回 false——注释说这只会在三种情况下发生：别人还在读这页、上次读失败了、或者有人调了 `StartReadBuffers` 但还没 `WaitReadBuffers`。

## 一次操作里数据怎么变

### 一次命中

1. `InitBufferTag` 填 `newTag`；`BufTableHashCode` 算 `newHash`；`BufMappingPartitionLock(newHash)` 得到分区锁。
2. `LWLockAcquire(newPartitionLock, LW_SHARED)`，`BufTableLookup(&newTag, newHash)` 返回 `existing_buf_id >= 0`。
3. `PinBuffer(buf, strategy, false)`：refcount 加一（在 `state` 的 CAS 里一起做），返回 `valid` 的值。
4. `LWLockRelease(newPartitionLock)`，`*foundPtr = true`。调用者得到一个已 pin 的 buffer。
5. 若 `valid` 为假：`*foundPtr = false`，调用者仍要走一遍 I/O 等待，因为别人可能正在读这页，或者上次读失败了。

### 一次未命中

1. 查表没中，先 `LWLockRelease(newPartitionLock)`，然后 `GetVictimBuffer(strategy, io_context)` —— 它返回一个已 pin、已记到 `TrackNewBufferPin` 的候选帧。取 victim 期间不持分区锁，这是为了避免长时间阻塞别人。
2. 重新拿**同一个**分区锁的排他模式，`BufTableInsert(&newTag, newHash, buf_id)`。
3. 若返回值 `>= 0`：别人抢了同一个 tag，`UnpinBuffer(victim_buf_hdr)` 还回去，改用 `existing_buf_id`，再 pin 一次。
4. 若返回 `-1`：`LockBufHdr(victim_buf_hdr)`，改 `tag`，置 `BM_TAG_VALID | BUF_USAGEONE`（永久关系或 init fork 再加 `BM_PERMANENT`），`UnlockBufHdrExt` 释放。
5. 改完 tag 后 `*foundPtr = false`、释放分区锁、返回：这时帧里是无效内容（`BM_VALID` 未置），必须先读进来。

### 一次 clock sweep

1. `ClockSweepTick()` 原子地 `nextVictimBuffer += 1`，取模 `NBuffers`。
2. 读 `buf->state`；refcount 非 0 就 `--trycounter`，归零报 `could not find an unpinned shared buffer`。
3. usage_count 非 0 就减一（CAS），减完把 `trycounter` 复位为 `NBuffers` 继续扫。
4. usage_count 为 0 且 CAS 加了 `BUF_REFCOUNT_ONE` 成功：这帧归你，`AddBufferToRing`（有 strategy 时）再返回。
5. 回绕时 `completePasses` 加一，必须带 `buffer_strategy_lock`，否则 `StrategySyncStart` 读到的两个数会不一致。

### 一次写回

1. `GetVictimBuffer` 见到 `BM_DIRTY`，用 `BufferLockConditional` 拿 `BUFFER_LOCK_SHARE_EXCLUSIVE`；拿不到就 `goto again`，换一个 victim。
2. `FlushBuffer`：`StartSharedBufferIO` → 读 `BufferGetLSN` → 若是 `BM_PERMANENT` 则 `XLogFlush` → `PageSetChecksum` → `smgrwrite`。
3. `TerminateBufferIO(buf, true, 0, true, false)` 把 `BM_DIRTY` 清掉，`BM_IO_IN_PROGRESS` 也结束。
4. 整个写回期间，`BM_IO_IN_PROGRESS` 就相当于「这一页的 I/O 归我」，别的后端要等它。

### 一次释放

调用方用完之后 `ReleaseBuffer`，走 `UnpinBuffer`：共享 refcount 减一，减到 0 的帧才允许被 clock sweep 选中。脏页不会因为 refcount 归零就立刻写回，它留在脏链表里，等 `FlushBuffer` 或被替换时再说。

### 一次 GetVictimBuffer 的循环

1. 先 `ReservePrivateRefCountEntry()` 和 `ResourceOwnerEnlarge(CurrentResourceOwner)`：在 pin 之前给自己预留记账槽位，避免 pin 到一半失败。
2. `StrategyGetBuffer(strategy, &buf_state, &from_ring)` 选出一个 victim，返回时它已经 pin 住、并 `TrackNewBufferPin` 登记过。
3. `CheckBufferIsPinnedOnce(buf)` 断言这个 buffer 只有本次一个 pin —— 走的就是这个分支。
4. 脏页转 `FlushBuffer`；不脏就直接返回。期间如果内容锁拿不到，`UnpinBuffer` 退回并重新选，`goto again`。

这一步的要点是：**选 victim 和改 tag 是两次独立的加锁**，中间没有任何锁，所以别的后端完全可能在这段窗口里抢走同一个页，这就是 `BufTableInsert` 还要再判一次的原因。

另外，`ReadBuffer_common` 在进入这条路径前会把 `operation` 结构体填满：`smgr`、`rel`、`persistence`、`forkNum`、`strategy` 各归各位，后面的 `StartReadBuffer` 才能按它来拼 I/O 请求。

## 边界与常见误解

- 以为 pin 就等于锁：pin 只是 refcount，保证这帧不会被别人换走；要读或写页内容还得单独拿内容锁（`BufferLockAcquire`）。
- 以为缓冲表的锁保护页内容：分区锁只保护「哪一帧对应哪个 tag」这张表，查完就放。
- 以为 `foundPtr=true` 就一定数据可用：`PinBuffer` 返回 valid=false 时 `*foundPtr=false`，因为页可能还在读。
- 以为 clock sweep 是 LRU：它只有一枚表针和 4 位 usage_count，没有全局链表；访问一次最多把 usage_count 加到 `BM_MAX_USAGE_COUNT`。
- 以为 ring 里的页不会被别人换走：ring 只是给批量扫描留的一圈偏向，别的后端的 clock sweep 照样可能选中它；而且自己用 ring 时也有 usage_count 大于 1 就放弃槽位的规则。
- 以为脏页写回一定会等 WAL：只有 `BM_PERMANENT` 的页才 `XLogFlush`；unlogged 页的 LSN 是假的（`XLogGetFakeLSN`），追到 WAL 里没有意义。
- 以为 `ReadBufferExtended` 会阻塞在文件上：它先经过缓冲表；只有未命中且页没被别人读过时才真的发起 I/O。
- 以为 `strategy` 一定会给：`NULL` 表示默认策略，直接走 clock sweep（注释里 `BAS_NORMAL` 的 `GetAccessStrategy` 返回的就是 NULL）。
- 以为这层管事务可见性：缓冲池只管页在不在、能不能用、什么时候写回；可见性和隔离级别是上层的事。
- 以为 `ReadBufferExtended` 不检查临时表：`RELATION_IS_OTHER_TEMP` 的检查就在 `ReadBuffer_common` 的最前面，别的会话的临时表直接报错。
- 以为 `strategy` 只在批量扫描时有用：`IOContextForStrategy` 把策略映射成 IOContext，统计按它分桶；普通读也有默认的 IOContext。

## 关键取舍



采用固定共享帧和近似 clock sweep，换取多进程共享缓存和较低的元数据维护成本，代价是放弃严格按最近访问顺序淘汰。若换成精确 LRU，每次命中都要争用并更新一个全局队列，热点访问的并发会明显下降；而把使用计数塞进 `state` 的 4 位里，代价只是「刚被访问的页也可能被扫掉」，这对页缓存来说可以接受。

第二个取舍是「pin 用 refcount 记在共享内存里，而每个后端只需要在自己那份私有表里记本地 pin 次数」。前者让别的后端知道这帧有人在用，后者避免共享内存被无谓争用；两份计数相加才是这一帧真实的 pin 数。

第三个取舍是分区锁：`NUM_BUFFER_PARTITIONS` 个锁把缓冲表切成若干段，查表只锁一段。哈希取模要求这个数是 2 的幂，否则分区分布会不均。ring 只是一种缓冲池污染控制提示，不是独立缓存，也不改变页一致性或持久化语义。

另一个容易被忽略的取舍是 `BufferDesc` 的「64 字节边界」：注释明确说刻意不增加结构体大小，把它压在一条缓存行的长度以内，因为并发争用缓冲区头时更有效率。多出来的 I/O 条件变量（`BufferIOCVArray`）被放在结构体数组之外，就是为了守住这条线。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/buffer/bufmgr.c` | `ReadBufferExtended` | 缓冲读取入口 |
| `src/backend/storage/buffer/bufmgr.c` | `BufferAlloc` | 命中查询及帧分配协调 |
| `src/backend/storage/buffer/bufmgr.c` | `PinBufferForBlock` | 按持久化类型分派到共享或本地缓冲 |
| `src/backend/storage/buffer/bufmgr.c` | `GetVictimBuffer` | 取候选帧；脏页先写回 |
| `src/backend/storage/buffer/bufmgr.c` | `FlushBuffer` | 脏页写出：WAL 先行、clears BM_DIRTY |
| `src/backend/storage/buffer/freelist.c` | `StrategyGetBuffer` | ring 与 clock sweep 取候选 |
| `src/backend/storage/buffer/freelist.c` | `StrategySyncStart` | 给 bgwriter 的同步扫描起点 |
| `src/include/storage/buf_internals.h` | `BufferDesc` | 帧的描述符：tag、state、等待者 |

这些符号大多只在文件里出现一次，表里的路径就是它们的定义位置；`ReadBufferExtended` 与 `BufferAlloc` 在 `bufmgr.c`，`StrategyGetBuffer` 与 `StrategySyncStart` 在 `freelist.c`。

## 参考



- [PostgreSQL 文档：资源消耗与共享缓冲区](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-SHARED-BUFFERS)
- [PostgreSQL 官方源码：shared buffer 与写回实现](https://github.com/postgres/postgres/blob/master/src/backend/storage/buffer/bufmgr.c)
- [PostgreSQL 官方源码：freelist 与 clock sweep](https://github.com/postgres/postgres/blob/master/src/backend/storage/buffer/freelist.c)
- [PostgreSQL 官方源码：buf_internals.h（BufferDesc 布局）](https://github.com/postgres/postgres/blob/master/src/include/storage/buf_internals.h)
- [PostgreSQL 官方文档：WAL 与数据文件写入顺序](https://www.postgresql.org/docs/current/wal-async-commit.html)

## 与主核 / AI 的关系

共享缓冲池适合作为页缓存与并发 pin/内容锁机制的参照；不能直接等同于事务快照或数据库完整缓存策略。
