---
project: postgres
feature: shared-memory-message-queues
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/ipc/shm_mq.c
    symbols: [shm_mq_create, shm_mq_send, shm_mq_receive]
---

# 共享内存消息队列

<figure class="wiki-viz" data-viz="postgres-a14-shared-memory-message-queues" data-kind="flow-chart" data-title="共享内存消息队列：shm_mq 的有界环与背压"></figure>

## 一句话职责


shm_mq 在共享内存环形缓冲区上提供单发送者到单接收者的消息传递。

shm_mq 在共享内存环形缓冲区上提供单发送者到单接收者的消息传递。它是一条有界的字节通道：两条游标由双方各自推进，满则阻塞或返回可重试，断则双方都会得知。

## 先讲个场景


并行查询里，`Gather` 节点要收集各个 worker 传来的元组；后台工作进程也要回报进度或错误信息。这些数据要跨进程传，但都不算大、也不需要持久化 —— 走表、走文件都太重。
PostgreSQL 的做法是：在一块共享内存（通常来自 DSM 段）上放一个环形缓冲，叫 `shm_mq`。一方写、一方读；写的人把消息按「长度字 + 内容」塞进环里，读的人取出来。如果环满了写方就睡下（或者返回 `WOULD_BLOCK`），读方腾出空间再叫醒它。
它长得不像通用消息队列：**只允许一个发送者、一个接收者**，两端必须各有一个 `PGPROC`（好拿它的 latch 叫人），队列丢了也不能重连。正是这种简化，让它能做到「读写环区完全不加锁」：写方只读 `mq_bytes_read` 并推进 `mq_bytes_written`，读方只读 `mq_bytes_written` 并推进 `mq_bytes_read`，谁都不会踩到对方正在改的东西。
这页讲这个环怎么组织、一次发送/接收在字段上发生什么、以及为什么它是「有界 + 背压」而不是「先攒起来再说」。

## 数据结构长什么样


### `shm_mq`：共享内存里的队列本体

字段按声明顺序：`slock_t mq_mutex`、`PGPROC *mq_receiver`、`PGPROC *mq_sender`、`pg_atomic_uint64 mq_bytes_read`、`pg_atomic_uint64 mq_bytes_written`、`Size mq_ring_size`、`bool mq_detached`、`uint8 mq_ring_offset`、`char mq_ring[FLEXIBLE_ARRAY_MEMBER]`。

同步约定写在了源码注释里：`mq_receiver` 与 `mq_sender` 由 `mq_mutex` 保护，但**设过就不再变**，所以确认设置好之后可以免锁读；两个字节计数**不受 mutex 保护**，用 8 字节原子读写，内存屏障要仔细配对；`mq_detached` 不需要锁（只会从假变真）；`mq_ring_size` 与 `mq_ring_offset` 初始化后不变。

环的合法状态：`mq_bytes_read` 与 `mq_bytes_written` 的差就是环里未读的字节数；读方只能推进前者，写方只能推进后者。于是「读方知道存在的字节，不用加锁就能读」，「写方在无人使用的区域写，也不用加锁」。

`mq_ring_offset` 是 `mq_ring` 相对结构体起点的对齐填充：`shm_mq_create` 时算 `data_offset = MAXALIGN(offsetof(shm_mq, mq_ring))`，`mq_ring_offset` 存差值。

### `shm_mq_handle`：进程私有的句柄

字段：`mqh_queue`、`mqh_segment`、`mqh_handle`（`BackgroundWorkerHandle *`）、`mqh_buffer` 与 `mqh_buflen`、`mqh_consume_pending`、`mqh_send_pending`、`mqh_partial_bytes`、`mqh_expected_bytes`、`mqh_length_word_complete`、`mqh_counterparty_attached`、`mqh_context`。

这些字段分三组用途：**生命周期**（segment、handle、context）、**批量发布**（两个 pending）、**nowait 续传**（partial / expected / length_word_complete）。最后 `mqh_counterparty_attached` 是个优化标记：一旦知道对方挂进来了，之后就读字段而不用先拿 mutex。

### 相关的类型

`shm_mq_iovec{ const char *data; Size len; }` 是一条向量段；`shm_mq_result` 只有三个枚举值：`SHM_MQ_SUCCESS`、`SHM_MQ_WOULD_BLOCK`、`SHM_MQ_DETACHED`。消息本身的格式没有结构体 —— 就是 `MAXALIGN(sizeof(Size))` 长度的长度字，后跟 `MAXALIGN(nbytes)` 的载荷。

### 两个游标的读法

写方在每一轮循环里先读 `mq_bytes_read`（原子读），再拿自己已经写出去的 `mq_bytes_written` 加上还没写回共享内存的 `mqh_send_pending` 做减法，算出环里已被占用的字节数，剩下的就是这次能写的空间。这个算法不需要任何锁，因为只有读方会改 `mq_bytes_read`，而且它只增不减；写方即便读到稍旧的数值，最坏也只是少写一点，下轮再看。读方同理：只读 `mq_bytes_written`，而且只把它当成「写方已经宣布写到这里」的下界。

计数是单调递增的 64 位整数，不是环形下标。落进环里的位置要用取模算：写方 `offset = wb % ringsize`，读方 `offset = rb % ringsize`。取模只做一次、每次写一段，所以一次消息即使跨过环尾，也只会被切成两段。

### 对齐与填充

消息的每一段都要求按最大对齐量对齐：长度字占 `MAXALIGN(sizeof(Size))` 字节，载荷占 `MAXALIGN(nbytes)` 字节。写方在推进游标时加的是对齐后的长度（`mqh_send_pending += MAXALIGN(sendnow)`），读方算消费量时也用对齐后的值。注释说「除了消息末尾实际上不会真的插填充」，因为环大小与每次读写量都是对齐量的倍数。

环大小本身是 `size - data_offset`，而 `size` 在 `shm_mq_create` 里先被向下对齐到 `MAXALIGN_DOWN(size)`。一个消息不能超过 `MaxAllocSize`：发送端会直接报错，接收端读到长度字之后也会再检查一遍，免得按一个荒谬的大小去分配本地缓冲。

## 机制是什么


队列本体嵌入调用方提供的共享内存区域，通常可位于 DSM 中；队列并不自行创建或拥有 DSM 段。每个队列只允许一个 sender 和一个 receiver，双方都需要 PostgreSQL 的 PGPROC，以使用进程 latch 等待/唤醒。队列负责字节环、消息长度边界、背压与对端 detach 处理，不负责序列化消息内容或管理多发送者/多接收者拓扑。

队列本体嵌入调用方提供的共享内存区域，通常可位于 DSM 中；队列并不自行创建或拥有 DSM 段。每个队列只允许一个 sender 和一个 receiver，双方都需要 PostgreSQL 的 PGPROC，以使用进程 latch 等待/唤醒。队列负责字节环、消息长度边界、背压与对端 detach 处理，不负责序列化消息内容或管理多发送者/多接收者拓扑。

换句话说，`shm_mq` 是一个「只有两端、只有字节」的共享内存管道：它不管消息里是什么，只保证顺序、完整性与边界。有界是它的核心属性之一 —— 环多大就最多能积压多少，写方想多写就得等读方腾出空间，这就是背压。这比无界队列更安全，因为共享内存是启动时按估算分配、通常无法增长的资源。

它也不负责「两端是谁、什么时候连上」：那部分由 `shm_mq_set_sender` / `shm_mq_set_receiver` 与 `shm_mq_attach` 完成，而脱钩sync 由 `shm_mq_detach` 与 DSM 的 detach 回调共同保证。

## 怎么实现的


`shm_mq_create` 初始化队列头、环缓冲区大小、读写原子计数及端点身份槽。发送/接收句柄是进程私有对象，可在 attach 时关联 DSM，以便在 DSM detach 前先脱离队列；也可关联后台 worker 句柄，以识别对端启动失败。

环区用单调读写字节计数表示未读范围，写入端只能写空闲区，读取端只能推进已消费位置。各自拥有的计数以原子 64 位访问，配合内存屏障保证数据可见性；端点指针由短暂自旋锁保护。`shm_mq_send` 封装为向量发送，消息先写入 `Size` 长度字，再写 payload。满环时阻塞模式等待进程 latch 后续写；nowait 模式返回 WOULD_BLOCK，调用者须以相同参数重试，不能中途改消息。写入端会批量发布已写字节以减少缓存行争用和 latch 唤醒，`force_flush` 可要求立即发布。接收端依长度读取完整消息；连续且不跨环边界的数据可直接返回环内指针，大消息或环绕消息则复制到后端本地缓冲。发送方必须明确每条消息的结束边界。

`shm_mq_create` 初始化队列头、环缓冲区大小、读写原子计数及端点身份槽。发送/接收句柄是进程私有对象，可在 attach 时关联 DSM，以便在 DSM detach 前先脱离队列；也可关联后台 worker 句柄，以识别对端启动失败。

环区用单调读写字节计数表示未读范围，写入端只能写空闲区，读取端只能推进已消费位置。各自拥有的计数以原子 64 位访问，配合内存屏障保证数据可见性；端点指针由短暂自旋锁保护。`shm_mq_send` 封装为向量发送，消息先写入 `Size` 长度字，再写 payload。满环时阻塞模式等待进程 latch 后续写；nowait 模式返回 WOULD_BLOCK，调用者须以相同参数重试，不能中途改消息。写入端会批量发布已写字节以减少缓存行争用和 latch 唤醒，`force_flush` 可要求立即发布。接收端依长度读取完整消息；连续且不跨环边界的数据可直接返回环内指针，大消息或环绕消息则复制到后端本地缓冲。发送方必须明确每条消息的结束边界。

从分层看：`shm_mq_send` / `shm_mq_sendv` 处理「消息」的边界，`shm_mq_send_bytes` 处理「环里还能放多少字节」；接收侧是 `shm_mq_receive` 负责拆出消息，`shm_mq_receive_bytes` 只负责回答「此刻能连续读到多少字节、在哪」。

## 一次操作里数据怎么变


### 一次 `shm_mq_send`

`shm_mq_send` 把参数包成一个 iovec 调 `shm_mq_sendv`。第一步写长度字（`sizeof(Size)` 字节）——可能被 `shm_mq_send_bytes` 拆成几次（nowait 返回 `WOULD_BLOCK` 时记下已写多少）；写满后 `mqh_length_word_complete = true`。第二步沿 iovec 写 payload，每写完一段 `mqh_send_pending += MAXALIGN(sendnow)`。最后若 `force_flush` 或 `mqh_send_pending > mq_ring_size >> 2`，就 `shm_mq_inc_bytes_written(mq, send_pending)` 并 `SetLatch(&receiver->procLatch)`（若 receiver 已知）。

`shm_mq_send_bytes` 的循环：读 `mq_bytes_read`，算 `used = written + send_pending - read`、`available = ring_size - used`；为 0 就先把 pending 写回共享内存、叫醒读方、再 `WaitLatch(MyLatch, WAIT_EVENT_MESSAGE_QUEUE_SEND)` 等自己；否则 `offset = wb % ring_size`、`sendnow = Min(available, ring_size - offset)`（绕回处分两次），`pg_memory_barrier()` 后 `memcpy` 进 `mq_ring[ring_offset + offset]`。

### 一次 `shm_mq_receive`

先处理「对方还没 attach」：`nowait` 返 `WOULD_BLOCK`，否则 `shm_mq_wait_internal` 等；等不到（对方已 detach / worker 已死）置 `mq_detached = true` 返 `SHM_MQ_DETACHED`。然后若 `mqh_consume_pending > mq_ring_size / 4`，调 `shm_mq_inc_bytes_read` 把已消费量写回共享内存。接着读长度字：`shm_mq_receive_bytes(mqh, sizeof(Size) - partial_bytes, ...)`，一次拿到长度后可算 `needed = MAXALIGN(sizeof(Size)) + MAXALIGN(nbytes)`；若环里已有整条就**直接返回指向环内的指针**。否则填 `mqh_expected_bytes`、`mqh_length_word_complete = true`，循环把剩下的字节拷进 `mqh_buffer`（不够就 `pg_nextpower2_size_t` 扩到 2 的幂、上限 `MaxAllocSize`）。

### 一次 `shm_mq_detach`

若还有 `mqh_send_pending` 就先 `shm_mq_inc_bytes_written` 冲刷掉；`shm_mq_detach_internal` 在 mutex 下把 `mq_detached = true` 并 `SetLatch` 对方；然后 `cancel_on_dsm_detach` 摘掉回调、`pfree(mqh_buffer)` 与句柄。已经写进环里的消息还能被读方读完 —— 之后读方再读才得到 `DETACHED`。

### 一次 nowait 的断点续传

非阻塞发送可能走到一半发现环满了。这时候 `shm_mq_send_bytes` 把已经写进去的字节数写进 `*bytes_written`，而 `shm_mq_sendv` 把它们记进 `mqh_partial_bytes`，然后原样返回 `SHM_MQ_WOULD_BLOCK`。调用方等自己的 latch 被置位后再调一次同样的参数，函数就从 `mqh_partial_bytes` 接着写，不会重新发长度字（`mqh_length_word_complete` 已经为真）。接收端的 `mqh_partial_bytes`、`mqh_expected_bytes`、`mqh_length_word_complete` 三个字段是同一套机制，用来在多次调用之间记住「长度字读了一半」「已经知道消息多大」「数据还差多少」。

### 一次对端消失

`shm_mq_detach_internal` 只做两件事：在 mutex 下把 `mq_detached` 置为真，再 `SetLatch` 对方（如果对方已经登记）。之后对方的读写循环在下一轮检查 `mq_detached` 时发现并返回 `SHM_MQ_DETACHED`。之所以要分离出这个内部函数，是因为 DSM 的 detach 回调可能在本进程的句柄已经被释放之后才触发，那时只能碰共享队列本身，不能碰本地句柄。

如果带上了 `BackgroundWorkerHandle`，对方「还没 attach 就死了」也能被发现：`shm_mq_counterparty_gone` 会去问该工作进程是否仍然活着，于是等待不会永远挂住。

## 边界与常见误解


- 以为 `shm_mq` 是通用 MPMC 队列：只允许一个 sender 与一个 receiver，两端都必须是 `PGPROC`。
- 以为返回的 `*datap` 一直有效：只到下一次对同一句柄的 receive 操作为止；绕回时它指向本地缓冲，更是随时会被复用。
- 以为消息在环里的位置和 `mq_bytes_written` 一一对应：写方会「攒」着不发（`mqh_send_pending`），直到攒够四分之一环或 `force_flush` 才写回共享内存并叫醒读方。
- 以为长度字可省：消息体没有结束符，每条都靠前缀的 `Size` 划界。
- 以为收到 `WOULD_BLOCK` 后可以换参数重试：一旦开始写（或读）一条消息，必须用同样的参数重来；改长度或内容会让队列里的字节对不上。
- 以为环区读写也要加 `mq_mutex`：环区完全无锁，只有设置 `mq_receiver` / `mq_sender` 才用它；靠两个原子计数与屏障保证不重叠。
- 以为 sender/receiver 可以中途换人：设过就不能再改，`shm_mq_set_sender` 里有 `Assert(mq->mq_sender == NULL)`。
- 以为队列自己能活多久：`shm_mq` 只是调用方给的一块内存，它不分配也不释放；DSM 一解除映射，`on_dsm_detach` 回调会先让队列 detach。
- 以为 `shm_mq` 是一种「共享内存堆分配器」：它只是环，不分配内存；内存由调用方按 `shm_mq_minimum_size` 或更大提供。
- 以为消息可以不带长度直接写：没有长度字就无法知道一条消息到哪结束，读方会一直等下去。

## 关键取舍


- **SPSC 专用而非 MPMC**：读写端各自单写计数，避免每个字节操作都锁住队列；换成多生产者/消费者需额外仲裁序列与同步。
- **环区零拷贝优先**：连续消息可直接引用共享区，减少复制；换成始终复制会简化调用者生命周期，却提高带宽与分配成本。
- **批量发布字节**：降低原子写与 latch 成本；换成每次写入立即通知会更低延迟但有更多同步开销。
- **阻塞与 nowait 双模式**：支持简单同步流程及事件循环整合；非阻塞调用一旦开始必须延续同一消息，不能任意取消。

- **SPSC 专用而非 MPMC**：读写端各自单写计数，避免每个字节操作都锁住队列；换成多生产者/消费者需额外仲裁序列与同步。
- **环区零拷贝优先**：连续消息可直接引用共享区，减少复制；换成始终复制会简化调用者生命周期，却提高带宽与分配成本。
- **批量发布字节**：降低原子写与 latch 成本；换成每次写入立即通知会更低延迟但有更多同步开销。
- **阻塞与 nowait 双模式**：支持简单同步流程及事件循环整合；非阻塞调用一旦开始必须延续同一消息，不能任意取消。
- 队列的字节流是「长度字 + 对齐填充 + 载荷」，靠对齐换取读写两端的无锁分段；换成不带填充的紧凑布局，跨段写时要处理更多边界。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_create` | 初始化队列本体及环缓冲区元数据 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_send` / `shm_mq_sendv` | 发送一条消息或向量消息并处理背压 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_receive` | 接收完整消息并处理等待/复制 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_attach` | 建立本进程端点句柄 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_create` | 初始化队列本体及环缓冲区元数据 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_attach` | 建立本进程端点句柄 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_send` / `shm_mq_sendv` | 发送一条消息或向量消息并处理背压 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_send_bytes` | 在环里逐段写入字节，满则等或返回 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_receive` | 接收完整消息并处理等待/复制 |
| `src/backend/storage/ipc/shm_mq.c` | `shm_mq_detach` | 通知对端并释放本进程句柄 |

## 参考


- [PostgreSQL 官方文档：后台工作进程](https://www.postgresql.org/docs/18/bgworker.html)
- [PostgreSQL 18 官方文档：并行查询概念](https://www.postgresql.org/docs/18/parallel-query.html)
- [PostgreSQL 源码：shm_mq.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shm_mq.c)

- [PostgreSQL 官方文档：后台工作进程](https://www.postgresql.org/docs/18/bgworker.html)
- [PostgreSQL 18 官方文档：并行查询概念](https://www.postgresql.org/docs/18/parallel-query.html)
- [PostgreSQL 源码：shm_mq.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shm_mq.c)
- [PostgreSQL 源码：shm_mq.h](https://github.com/postgres/postgres/blob/master/src/include/storage/shm_mq.h)

## 与主核 / AI 的关系


shm_mq 常用于协调 PostgreSQL 后台工作进程，是 DSM 之上的消息原语而非独立内存管理器。AI 可把长度前缀、环区读写游标和 latch 视作流控协议；不能将其误描述成任意多端队列或持久消息代理。

shm_mq 常用于协调 PostgreSQL 后台工作进程，是 DSM 之上的消息原语而非独立内存管理器。AI 可把长度前缀、环区读写游标和 latch 视作流控协议；不能将其误描述成任意多端队列或持久消息代理。它示范了一种朴素但有效的流控：两个单调计数之差就是占用量，满则回退给发送方，所有同步都落在边界上而不是每个字节上。

