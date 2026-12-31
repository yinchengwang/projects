---
project: postgres
feature: local-buffer-pool
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/buffer/localbuf.c
    symbols: [LocalBufferAlloc, FlushLocalBuffer]
---

# 后端本地缓冲池

<figure class="wiki-viz" data-viz="postgres-a02-local-buffer-pool" data-kind="flow-chart" data-title="本地缓冲池：temp_buffers 与 per-backend 缓存"></figure>

## 一句话职责

本地缓冲池为单个后端服务临时关系页，避免将无需跨进程共享的缓存状态放入共享池。

## 先讲个场景


临时表只在本次会话里存在，页不属于任何别的会话。那为什么还要走一个缓冲池？因为就算只给自己看，一个查询里也可能反复读同一页；而且临时表可能比 `temp_buffers` 还大，页要进进出出。
PostgreSQL 的答案是另外一套「本地缓冲池」：每个后端在自己进程里有一组槽位（`NLocBuffer` 个，由 `temp_buffers` 决定），每个槽有描述符、有页内存指针、还有一张只属于这个后端的哈希表。它做的事和共享缓冲池几乎一样——命中就 pin，缺页就挑一个受害者，脏页写回——但有一处根本不同：**这一整组数据结构不共享，所以没有分区锁**。
好处很直接：访问本地缓冲不会去争 `ProcArrayLock` 那样的共享锁，也不会和别的后端抢同一批帧；`temp_buffers` 也就可以按会话单独调。代价是每个后端各占一份内存，开很多会话就会累积。
再看一个容易想错的点：本地缓冲不等于「纯内存表」。临时页仍然会落到临时文件里，脏页还会写出去——只是这些 I/O 不需要走 WAL。`FlushLocalBuffer` 里没有 `XLogFlush` 那一行，正是这个差别的落点。

## 数据结构长什么样


### 五个数组/表
- **`LocalBufferDescriptors`**：`BufferDesc *`，长度 `NLocBuffer`。字段和共享帧一样（`tag`、`buf_id`、`state`、`io_wref` 等），但只有本进程能看。
- **`LocalBufferBlockPointers`**：页内存指针数组。懒分配：第一次用到某个槽才向内存上下文要一块 8KB，之前指针为 NULL。
- **`LocalRefCount`**：`int32` 数组，每个槽的本地 pin 次数。它是这套机制里唯一的 pin 计数来源；共享的 `state` 里那个 refcount 只是「有没有人用」的镜像。
- **`LocalBufHash`**：`HTAB *`，键 `BufferTag`，值 `LocalBufferLookupEnt int id`。
- **`LocalBufferLookupEnt`**：`BufferTag key; int id;`——只有这两个字段，页内容在指针数组里。
### 三个下标算式
`GetLocalBufferDescriptor(bufid)` 直接下标取数组；`LocalBufHdrGetBlock(bufHdr)` 用 `LocalBufferBlockPointers[-((bufHdr)->buf_id + 2)]` 取页内存。`BufferDescriptorGetBuffer` 给出的本地 buffer 编号是负数：`-buf_id - 1`。负号就是命名空间：`BufferIsLocal(b)` 只按这个符号判断。
### 两个全局计数
`NLocBuffer` 是配置换算出来的槽位数；`NLocalPinnedBuffers` 是「至少被 pin 过一次」的槽位数。它们用来算 `GetLocalPinLimit()` = `num_temp_buffers / 4`，即一次查询里最多同时 pin 多少页。`check_temp_buffers` 是 `temp_buffers` 这个 GUC 的检查钩子：`NLocBuffer` 一旦初始化，就不允许再改。
### 描述符与页内存是分开的两块
`LocalBufferDescriptors` 里每个 `BufferDesc` 只有元数据：`tag`、`buf_id`、`state`、`io_wref`、`lock_waiters`。页内容不在里面，而是由 `LocalBufferBlockPointers[bufid]` 指向的一块 8KB 内存；两者通过 `buf_id` 对上。这样做的好处是：描述符数组很小，扫描它找受害者时不会把页内容一起拖进缓存。
### 页内存的懒分配与合并申请
`GetLocalBufferStorage` 是分块申请的：第一次只申请 16 个缓冲区的块，之后每次翻倍，直到用满 `nLocBuffer`。它把内存放在自己的 `MemoryContext` 里（`LocalBufferContext`），名字就叫 `LocalBufferContext`，方便统计时一眼认出用途。注释里写得很清楚：既然本地缓冲在一个进程里创建后就不会还回去，那就不必让内存管理器看到大量零碎的小块。页内存还按 `PG_IO_ALIGN_SIZE` 对齐——I/O 缓冲区需要对齐。
### 哈希表与本地索引的对应关系
`LocalBufHash` 的 key 是 `BufferTag`（由 `InitBufferTag` 从 `smgr` 的 rlocator、`forkNum`、`blockNum` 拼出），value 是 `LocalBufferLookupEnt.id`，也就是数组下标。`InvalidBuffer`（0）表示这个槽还没被选过页；`GetLocalBufferDescriptor` 在收到负编号时会减一再取下标，所以负号不是随意的，它是「本地 buffer 编号」这一套约定的起点。
### 本地缓冲与共享缓冲的结构差异
共享缓冲有 `BufferStrategyControl`（那一枚全局表针）、`BufferAccessStrategyData`（ring）、以及 `BufferIOCVArray`（I/O 完成条件变量数组）。本地缓冲**全都不要**：它的表针是 `nextFreeLocalBufId` 这一个进程内的整型变量，没有 ring，也没有跨进程的 I/O 条件变量——注释里明说 `local buffers don't use the IO CV, as no other process can see buffer`。少了这些共享结构，本地的描述符数组里也就不需要 `wait_backend_pgprocno` 那种等待者字段。

## 机制是什么


临时关系由后端本地缓冲管理。源码中的 LocalBuffer 描述符、页内存与映射表属于当前后端；缓冲编号位于本地命名空间，不是 shared buffer ID。命中时增加本地引用计数；缺页时选择本后端可复用的帧，脏页必要时写回后再换入目标页。由于这些结构不共享，后端之间无需为 LocalBuffer 获取共享缓冲表分区锁，也不会共享同一份临时页缓存。这个本地缓冲层只管理页缓存与写回，不覆盖临时表 SQL 生命周期、事务可见性或永久关系缓存。

临时关系由后端本地缓冲管理。源码里的 `LocalBuffer` 描述符、页内存与映射表属于当前后端；缓冲编号位于本地命名空间（负数），不是共享 buffer ID。命中时增加本地引用计数；缺页时选择本后端可复用的帧，脏页必要时写回后再换入目标页。由于这些结构不共享，后端之间无需为 `LocalBuffer` 获取共享缓冲表分区锁，也不会共享同一份临时页缓存。这个本地缓冲层只管理页缓存与写回，不覆盖临时表 SQL 生命周期、事务可见性或永久关系缓存。

补充两点：本地缓冲的 `BufferDesc` 与共享帧的 `BufferDesc` 是同一个类型，只是锁与等待者的字段不用、`state` 里的操作也不走原子 CAS（本进程独享）。本地缓冲的页内存是懒分配的——第一次用到某个槽位才向自己的内存上下文申请一块，之前指针为空。

## 怎么实现的


`LocalBufferAlloc` 以关系存储标识、fork 和块号查找本地映射。命中时增加本地引用计数并返回对应 buffer；缺页时按本后端可用的本地帧策略选取帧，若旧帧脏则调用 `FlushLocalBuffer` 写回，再替换映射并读入目标块。由于数据结构不共享，查找与替换不需要共享缓冲表分区锁；本地状态仍需遵守本地 pin 和脏页生命周期，避免正在使用的页被回收。

临时关系不参与永久关系的 checkpoint/WAL 持久化路径；这正是可简化同步成本的前提，而非通用“无需落盘”。临时页在需要时仍可能通过存储管理器读写临时文件。后端结束时其临时对象及本地缓存按各自清理生命周期回收。

`LocalBufferAlloc` 以关系存储标识、fork 和块号查找本地映射。命中时增加本地引用计数并返回对应 buffer；缺页时按本后端可用的本地帧策略选取帧（`GetLocalVictimBuffer` 的 clock sweep），若旧帧脏则调用 `FlushLocalBuffer` 写回，再替换映射并读入目标块。由于数据结构不共享，查找与替换不需要共享缓冲表分区锁；本地状态仍需遵守本地 pin 和脏页生命周期，避免正在使用的页被回收。

临时关系不参与永久关系的 checkpoint/WAL 持久化路径；这正是可简化同步成本的前提，而非通用「无需落盘」。临时页在需要时仍可能通过存储管理器读写临时文件。后端结束时其临时对象及本地缓存按各自清理生命周期回收。

实现细节：`LocalBufHash` 是内存里的 `HTAB`，键是 `BufferTag`，值是下标；`LocalRefCount` 是 `int32[]`，`NLocalPinnedBuffers` 记录「至少被 pin 过一次」的槽位数。`GetLocalBufferStorage` 每次申请 16 个缓冲区的块并翻倍，放在 `LocalBufferContext` 里。

## 一次操作里数据怎么变


### 一次命中
1. `InitBufferTag(&newTag, ...)` 组出 tag；`LocalBufHash == NULL` 则先 `InitLocalBuffers()`。
2. `hash_search(LocalBufHash, &newTag, HASH_FIND, NULL)` 命中 `hresult`。
3. 取 `bufid = hresult->id`，`bufHdr = GetLocalBufferDescriptor(bufid)`；`Assert(BufferTagsEqual(&bufHdr->tag, &newTag))`。
4. `*foundPtr = PinLocalBuffer(bufHdr, true)` —— 这个返回值是 `bufHdr->state & BM_VALID`，即内容是否可用。
### 一次未命中
1. `GetLocalVictimBuffer()`：从 `nextFreeLocalBufId` 起转圈，每轮加一，到 `NLocBuffer` 归零。
2. 槽的 `LocalRefCount` 为 0 才是候选；`usage_count` 大于 0 就先减一，并重置 `trycounter`。
3. usage_count 也为 0 就 `PinLocalBuffer(bufHdr, false)` 占住它；如果转满一圈全被 pin 着，报 `could not find an unpinned local buffer`。
4. `LocalBufHdrGetBlock` 为空就 `GetLocalBufferStorage()` 补一块内存。
5. 旧帧若带 `BM_DIRTY`，先 `FlushLocalBuffer(bufHdr, NULL)`；再 `InvalidateLocalBuffer` 把旧 tag 从哈希表摘掉。
6. 新 `tag` 写进 `bufHdr->tag`，`state` 里置 `BM_TAG_VALID | BUF_USAGECOUNT_ONE`，`*foundPtr = false`。
### 一次 pin 与 unpin
1. `PinLocalBuffer`：`LocalRefCount[bufid]` 从 0 变 1 时，`NLocalPinnedBuffers++`、`state += BUF_REFCOUNT_ONE`，`adjust_usagecount` 为真再加 `BUF_USAGECOUNT_ONE`。
2. `LocalRefCount[bufid]++` 无论第几次都做；`ResourceOwnerRememberBuffer` 记一条，以便事务结束时能查漏。
3. `UnpinLocalBufferNoOwner`：计数减到 0 时 `NLocalPinnedBuffers--`、`state -= BUF_REFCOUNT_ONE`。
4. `AtEOXact_LocalBuffers(false)` 与 `AtProcExit_LocalBuffers()` 都只调用 `CheckForLocalBufferLeaks()`——只在 `USE_ASSERT_CHECKING` 下报警。
### 第一次进入这个后端
`LocalBufHash == NULL` 时调用 `InitLocalBuffers()`。它按 `temp_buffers` 换算出 `NLocBuffer`，为 `LocalBufferDescriptors`、`LocalBufferBlockPointers`、`LocalRefCount` 分配数组，并把 `LocalBufHash` 建成 `HTAB`。`check_temp_buffers` 就是在这一步之后禁止改动的：`NLocBuffer` 已经决定数组大小，改它会让上面这些数组重新变小或变大。
### 脏页被换出时
`GetLocalVictimBuffer` 选中一个未 pin 的槽之后，如果它带 `BM_DIRTY`，就调用 `FlushLocalBuffer(bufHdr, NULL)` 把它写回。写回期间这个槽仍然被 pin 着（`Assert(LocalRefCount[-BufferDescriptorGetBuffer(bufHdr) - 1] > 0)` 就在函数开头）。写完才把它从哈希表摘掉（`InvalidateLocalBuffer`），再换上新 tag。顺序保证：任何时刻哈希表里的 tag 都指向一个已经写干净的帧。
### 一次 FlushLocalBuffer 的五步
1. `StartLocalBufferIO(bufHdr, false, true, NULL)` 拿 I/O 权；返回不是 `BUFFER_IO_READY_FOR_IO` 就直接报错。
2. `reln == NULL` 时 `smgropen(..., MyProcNumber)`：临时关系的存储管理器按进程号开。
3. `PageSetChecksum(localpage, blockNum)`。
4. `smgrwrite(reln, forkNum, blockNum, localpage, false)`。
5. `TerminateLocalBufferIO(bufHdr, true, 0, false)` 清 `BM_DIRTY`。统计记到 `pgBufferUsage.local_blks_written`。
### 一次释放
`UnpinLocalBuffer(buffer)` 先调 `UnpinLocalBufferNoOwner(buffer)` 再 `ResourceOwnerForgetBuffer(CurrentResourceOwner, buffer)`。前者把 `LocalRefCount[buffid]` 减一，减到 0 时 `NLocalPinnedBuffers--`，并把 `state` 里的 refcount 减一。注意它并不把这一帧从哈希表里摘掉：页还在缓存里，只是不再被任何人 pin，下一次 clock sweep 才可能把它当受害者。调用 `UnpinLocalBufferNoOwner` 的路径（比如事务清理）跳过 ResourceOwner 那一步。
### 一次伪检查（调试用）
`CheckForLocalBufferLeaks()` 遍历 `0..NLocBuffer`，任何一个 `LocalRefCount[i] != 0` 都会 `elog(WARNING, "local buffer refcount leak: ...")`，并在断言开启时 `Assert(RefCountErrors == 0)`。它只在 `USE_ASSERT_CHECKING` 下编译，所以生产构建里没有这段开销。
### 一次带入整段
`FetchLocalBuffer` 之类批量读（`StartReadBuffersImpl`）在本地这块走同一套 `StartLocalBufferIO`：`forInput` 为真时判断的是 `BM_VALID`，为假（写）时判断的是 `BM_DIRTY` 是否还在。两个方向共用一个入口，差别只在那个三元表达式：`forInput ? (buf_state & BM_VALID) : !(buf_state & BM_DIRTY)`。

## 边界与常见误解


- 以为本地缓冲也需要共享锁：这套数组是进程私有的，`LocalBufferAlloc` 的注释直接说「不需要锁」。
- 以为 `temp_buffers` 可以随时调大：`check_temp_buffers` 在 `NLocBuffer` 初始化后拒绝任何改动，除非是 GUC 测试性调用。
- 以为本地缓冲是纯内存表：`GetLocalVictimBuffer` 里会 `FlushLocalBuffer` 脏页，`smgrwrite` 写到临时文件。
- 以为临时页也走 WAL：`FlushLocalBuffer` 里没有 `XLogFlush`；临时关系在崩溃后本就会被删掉。
- 以为本地 buffer 编号和共享 buffer 一样是正数：本地编号是 `-buf_id - 1`，负号就是命名空间。
- 以为 pin 计数只有一份：`LocalRefCount` 是主要的计数，`state` 里的 refcount 只是「有没有人用」的镜像，两者在 pin 时一起改。
- 以为本地缓冲没有上限：`GetLocalPinLimit()` 把一次查询的本地 pin 限制在 `num_temp_buffers / 4`，超过就拒绝。
- 以为本地缓冲按 LRU 淘汰：它用的同样是近似 clock sweep，没有全局链表。
- 以为本地缓冲走 `strategy`：注释说它只支持 default access strategy，`usage_count` 总是往前走（`adjust_usagecount` 为 true）。
- 以为 `PinLocalBuffer` 每次都会改共享 refcount：只有 `LocalRefCount[bufid] == 0` 的第一次才会动 `state`，之后只在本地计数上加一。
- 以为临时页不需要写回：`GetLocalVictimBuffer` 里脏帧会先 `FlushLocalBuffer`，临时文件也是文件。
- 以为 `NLocalPinnedBuffers` 是「当前被 pin 的页数」：它统计的是「至少被 pin 过一次的槽位」数，配合 `GetLocalPinLimit()` 给一次查询设上限，不是实时并发数。
- 以为 `LocalBufferAlloc` 会像共享那样做并发协调：完全没有，注释说「all local」，同一后端里只有这一个调用上下文。

## 关键取舍


- **后端私有而非共享缓存**：以每后端独立占用内存换取无跨进程 LocalBuffer 锁竞争；代价是同一临时页不会在后端间共享，内存预算随并发会话增加。
- **本地 Clock sweep 而非精确 LRU**：本地帧回收可用引用/使用计数近似老化，避免每次命中维护完整全序；若改用精确 LRU，淘汰顺序更贴近最近访问，但热路径需要更多链表更新。
- **临时关系页仍可写到临时文件**：本地缓冲不等于纯内存表；需要时可将页写回临时存储。其 I/O 与永久关系的 WAL 持久化要求不同；不能把“临时”误解为“永不落盘”。

- **后端私有而非共享缓存**：以每后端独立占用内存换取无跨进程 LocalBuffer 锁竞争；代价是同一临时页不会在后端间共享，内存预算随并发会话增加。
- **本地 Clock sweep 而非精确 LRU**：本地帧回收可用引用/使用计数近似老化，避免每次命中维护完整全序；若改用精确 LRU，淘汰顺序更贴近最近访问，但热路径需要更多链表更新。
- **临时关系页仍可写到临时文件**：本地缓冲不等于纯内存表；需要时可将页写回临时存储。其 I/O 与永久关系的 WAL 持久化要求不同；不能把「临时」误解为「永不落盘」。
- **不共享 → 不需要锁**：本地缓冲省掉了共享缓冲池那套分区锁与原子 CAS，代价是每个会话各占一份 `temp_buffers`。
- **懒分配页内存**：`GetLocalBufferStorage` 只在第一次用到某个槽时才申请；好处是 `temp_buffers` 调大不会立刻吃满内存。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/buffer/localbuf.c` | `LocalBufferAlloc` | 本地缓冲查找、分配与读入 |
| `src/backend/storage/buffer/localbuf.c` | `FlushLocalBuffer` | 本地脏页写回 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/buffer/localbuf.c` | `LocalBufferAlloc` | 本地缓冲查找、分配与读入 |
| `src/backend/storage/buffer/localbuf.c` | `FlushLocalBuffer` | 本地脏页写回 |
| `src/backend/storage/buffer/localbuf.c` | `GetLocalVictimBuffer` | 本地 clock sweep 选受害者 |
| `src/backend/storage/buffer/localbuf.c` | `PinLocalBuffer` | 本地 pin 计数 |
| `src/backend/storage/buffer/localbuf.c` | `GetLocalBufferStorage` | 页内存按块懒分配 |
| `src/backend/storage/buffer/localbuf.c` | `InvalidateLocalBuffer` | 从本地哈希表摘掉旧槽 |

## 参考


- [PostgreSQL 文档：临时表与 ON COMMIT 生命周期](https://www.postgresql.org/docs/current/sql-createtable.html)
- [PostgreSQL 文档：临时缓冲区配置](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-TEMP-BUFFERS)
- [PostgreSQL 源码：localbuf.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/buffer/localbuf.c)

- [PostgreSQL 文档：临时表与 ON COMMIT 生命周期](https://www.postgresql.org/docs/current/sql-createtable.html)
- [PostgreSQL 文档：临时缓冲区配置](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-TEMP-BUFFERS)
- [PostgreSQL 源码：localbuf.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/buffer/localbuf.c)
- [PostgreSQL 文档：CREATE TEMPORARY TABLE](https://www.postgresql.org/docs/current/sql-createtable.html#SQL-CREATETABLE-TEMPORARY)

## 与主核 / AI 的关系


临时页缓存可用于对照区分“共享数据缓存”和“会话局部工作集”，但不应直接推导其他引擎的临时数据持久性。

临时页缓存可用于对照区分「共享数据缓存」和「会话局部工作集」，但不应直接推导其他引擎的临时数据持久性。对主核的参考价值在于：本地缓冲把「共享」与「私有」两种缓存的需求分开实现，而不是给同一种结构加开关。

