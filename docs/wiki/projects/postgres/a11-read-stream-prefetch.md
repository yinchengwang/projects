---
project: postgres
feature: read-stream-prefetch
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/aio/read_stream.c
    symbols: [read_stream_begin_impl, read_stream_next_buffer, read_stream_end]
---

# 扫描预读流

<figure class="wiki-viz" data-viz="postgres-a11-read-stream-prefetch" data-kind="flow-chart" data-title="ReadStream：有界预读与 I/O 合并"></figure>

## 一句话职责

ReadStream 把扫描者提供的块序列变成有界、可提前启动并可合并的缓冲区读取。

## 先讲个场景

全表扫描要读一百万块。最笨的写法是循环里调 `ReadBuffer()`，每次拿一个块来 pin 住、检查、放掉。这个循环每走一步都可能撞上一次磁盘 I/O，而且每次 I/O 只读 8KB —— 磁盘大部分时间都在转磁头，没有在传数据。
更好的写法是：把「接下来要读的块」提前知道，于是可以一次读连续的 32 块（`io_combine_limit`），甚至可以同时发出多个读（`effective_io_concurrency` 个）。问题在于块的顺序不是总能预先枚举 —— 它可能是 B-tree 的页链，走着走着才决定下一个去哪；也可能来自回调对索引的探测。
`ReadStream` 就是干这件事的：调用方给一个回调，回调被问一次就给一个块号；流把相邻的块号合成一次 `StartReadBuffers`，把不相邻的排到下一条 I/O 上，同时在缓冲池里先 pin 住若干块。消费方仍然按流顺序每次取一块，不大改代码就能拿到合并 I/O 的全部好处。

## 数据结构长什么样

### `ReadStream` 的字段

- **并发与组合**：`max_ios`（同时允许的在飞 I/O 数）、`io_combine_limit`（一次读最多几块）、`ios_in_progress`、`queue_size`、`max_pinned_buffers`、`pinned_buffers`、`forwarded_buffers`。
- **两个距离**：`combine_distance` 与 `readahead_distance`。注释解释了为什么分开：即使预读距离很小，也值得为「更大的 I/O 更高效」而多合并；反过来，合并距离不该被预读策略牵着走。`distance_decay_holdoff` 是衰减的「冷却时间」。
- **两个环形队列**：`buffers[]` 是 `Buffer` 数组，从 `oldest_buffer_index`（下一个要交付的）走到 `next_buffer_index`（下一个要 pin 的）；`ios[]` 是 `InProgressIO` 数组，`InProgressIO` 只有两个字段 —— `buffer_index` 与 `ReadBuffersOperation op`。
- **回调**：`callback`（`ReadStreamBlockNumberCB`）与 `callback_private_data`；`buffered_blocknum` 是一个块号的「回退槽」（`read_stream_unget_block` 用）。
- **顺扫检测**：`seq_blocknum` 与 `seq_until_processed`，用来决定要不要对内核发 read-ahead 建议（`advice_enabled`）。
- **每块私有数据**：`per_buffer_data_size` 与 `per_buffer_data` 指针，按 `get_per_buffer_data(stream, index)` 用下标取。
- **其他**：`sync_mode`、`batch_mode`、`advice_enabled`、`temporary`、`fast_path`、`stats`（`IOStats *`，可为空）。

### 一次分配出来的整片内存

`read_stream_begin_impl` 只调一次 `palloc`：`size = offsetof(ReadStream, buffers) + sizeof(Buffer) * (queue_size + queue_overflow) + sizeof(InProgressIO) * Max(1, max_ios) + per_buffer_data_size * queue_size + MAXIMUM_ALIGNOF * 2`。`queue_overflow` 是 `io_combine_limit - 1` —— 一次多块读有可能从队列尾部绕回开头，所以得允许「临时溢出」一段，等绕回来再把内容抄到前面。这就是源码里那段 `memcpy` 的来历。

### 为什么是两个环，而不是一个

`buffers[]` 回答「我有哪些块等着交付」，`ios[]` 回答「哪些读已经在路上、还没等到」。两者不对齐：一块可能已 pin 但它的读还没开始（属于 pending），也可能读已发出但前面的块还没交付。用两个环分别记，才能做到「先发出的读先交付」而「后发出的读可以先完成」。`oldest_io_index` 与 `oldest_buffer_index` 是两个独立的下标，只有当某个 I/O 的首块正好轮到时才需要等它。

### 每块私有数据怎么写进去

回调除了返回块号，还能往 `per_buffer_data` 指的那块空间里写自己需要的东西（比如某个叶子页的偏移）。流对这块区域的处理只有三件事：按 `per_buffer_data_size` 切成每块一份、在回调前用 Valgrind 标记为未定义、在消费者推进后把上一格擦掉，用来抓悬空指针。

### 容量是怎么被几个上限一层层压下来的

开流时要同时满足四件事：并发读的个数不能超过配置的并发度；一次读的块数不能超过合并上限；pin 住的块不能超过缓冲策略给的限额；后端总共能 pin 多少块也不能超。于是 `max_pinned_buffers` 被取了一圈最小值 —— 先按「每个 I/O 一份完整大小的读、再加一份余量」算，再与策略限额、后端 pin 限额、以及整型上限取小，最后至少保底为一。保底这一条很重要：缓冲池配得太小的时候，连锁扫描都必须能从某处开始，所以「一块」的保证不能少。

### 两个距离、一个冷却

三个整数撑起了自适应：`readahead_distance` 管「最多提前多少块去看」，`combine_distance` 管「允许为合并多看多远」，`distance_decay_holdoff` 管「多久不回收」。它们不是配置项，而是流自己的状态：每次等待就翻倍，每批命中就衰减，中间还夹一个冷却期。源码注释里说得很坦白：先收一收是怕自己抢了别人的缓冲，先放一放是怕 I/O 发得不够早。

## 机制是什么


它处于扫描/维护代码与缓冲管理及 AIO 读接口之间：调用方以回调逐块提供关系块号，ReadStream 缓冲已固定的 Buffer，并提前调用底层批量读取操作；消费端仍按流顺序取 Buffer。它不决定扫描谓词、块访问顺序，也不保证数据一定命中缓存或磁盘操作必然异步。临时关系受限：不能读取其他会话的临时表，因为当前后端看不到其本地缓冲区。

其目标是降低小块逐次读取的等待并提供相邻 I/O 合并机会，不是关系缓存替代物，也不是通用任意文件流。

它处于扫描/维护代码与缓冲管理及 AIO 读接口之间：调用方以回调逐块提供关系块号，ReadStream 缓冲已固定的 Buffer，并提前调用底层批量读取操作；消费端仍按流顺序取 Buffer。它不决定扫描谓词、块访问顺序，也不保证数据一定命中缓存或磁盘操作必然异步。临时关系受限：不能读取其他会话的临时表，因为当前后端看不到其本地缓冲区。

其目标是降低小块逐次读取的等待并提供相邻 I/O 合并机会，不是关系缓存替代物，也不是通用任意文件流。

换一种说法：`ReadStream` 把「每块一次 `ReadBuffer`」变成「预取若干块、同时发若干读、按顺序还给你」。它不改动读取的语义 —— 哪些块该读、读它们做什么，仍由扫描者决定；它只接管「读」这个动作的编排。

文件头还点明了一个例子：回调每次返回 10、42、43、44、60，流就会把它们组成 [10]、[42..44]、[60] 三段读，10 命中缓冲所以不必等，后面两段发出去后要等。

## 怎么实现的


`read_stream_begin_impl` 按关系/表空间及维护标志确定可并发 I/O 数，并据 `io_combine_limit`、缓冲策略 pin 限额构造有限环形缓冲区及 I/O 队列。回调返回下一块号，`InvalidBlockNumber` 表示结束；也可为每个缓冲区附带私有数据。实现分别维护缓冲区环队列与已启动但尚待完成的 I/O 队列，避免把“已 pin 可交付”与“仍需等待 I/O”混为一事。

`read_stream_next_buffer` 以有序方式取出缓冲区，同时继续向前探测并通过 StartReadBuffers/WaitReadBuffers 一类接口启动、等待操作。相邻块可合并，未相邻块各自形成请求；look-ahead 和合并距离分开调节：缓存命中时逐步收缩，发生需要等待的 miss 时提高预读距离以尝试增加并发，发生需 I/O 的块流时提高合并收益。全缓存且无每块私有数据时有专门快速路径；它只同步探测一步，遇到 miss 后退出快速路径。`read_stream_end` 负责结束流并释放其持有的缓冲区/状态；消费者可以提前终止。

`read_stream_begin_impl` 按关系/表空间及维护标志确定可并发 I/O 数，并据 `io_combine_limit`、缓冲策略 pin 限额构造有限环形缓冲区及 I/O 队列。回调返回下一块号，`InvalidBlockNumber` 表示结束；也可为每个缓冲区附带私有数据。实现分别维护缓冲区环队列与已启动但尚待完成的 I/O 队列，避免把「已 pin 可交付」与「仍需等待 I/O」混为一事。

`read_stream_next_buffer` 以有序方式取出缓冲区，同时继续向前探测并通过 StartReadBuffers/WaitReadBuffers 一类接口启动、等待操作。相邻块可合并，未相邻块各自形成请求；look-ahead 和合并距离分开调节：缓存命中时逐步收缩，发生需要等待的 miss 时提高预读距离以尝试增加并发，发生需 I/O 的块流时提高合并收益。全缓存且无每块私有数据时有专门快速路径；它只同步探测一步，遇到 miss 后退出快速路径。`read_stream_end` 负责结束流并释放其持有的缓冲区/状态；消费者可以提前终止。

容量计算的顺序也值得记住：`max_ios` 先由 `effective_io_concurrency` / 表空间的 io_concurrency 决定；然后 `max_pinned_buffers = (max_ios + 1) * io_combine_limit`，再被缓冲策略的 pin 限额、后端 pin 限额与 int16 上限截断，最后至少取 1；`queue_size = max_pinned_buffers + 1`。这一串取小决定了「预读能看多远」。

## 一次操作里数据怎么变


### 一次 `read_stream_next_buffer`

- `pinned_buffers == 0`（刚开始或刚消费完）：若 `readahead_distance == 0` 返回 `InvalidBuffer`；否则 `read_stream_look_ahead()` 先去取块。
- 取 `oldest_buffer_index` 的那块；若这块在某个在飞 I/O 的首位（`ios[oldest_io_index].buffer_index == oldest_buffer_index`），就 `WaitReadBuffers(&ios[oldest_io_index].op)`。等完，若这次「本应等待」（同步模式下也算），`readahead_distance` 翻倍（上限 `max_pinned_buffers`）、`combine_distance` 翻倍（上限 `io_combine_limit`），`distance_decay_holdoff` 设成 `max_pinned_buffers`。
- 把这格的 `buffers[idx]` 置 `InvalidBuffer`，有溢出区的话把 `buffers[queue_size + idx]` 也清掉；`pinned_buffers--`；`oldest_buffer_index` 前进一格（到 `queue_size` 回绕）。
- 若条件满足（无在飞 I/O、`pinned_buffers == 1`、两个距离都是 1、`per_buffer_data_size == 0`…）切进 `fast_path`：此后的调用只用同一个缓冲格、只发单个同步读。

### 一次「取到尽头」

回调返回 `InvalidBlockNumber` 时，`read_stream_look_ahead` 把 `readahead_distance` 与 `combine_distance` 都置 0，把已攒的 `pending` 读发出去。之后 `next_buffer` 先返回队列里的缓冲，`pinned_buffers` 归零后再看 `readahead_distance == 0` 就返回 `InvalidBuffer`。

### 一次 `read_stream_end`

`read_stream_reset` 把所有队列里还 pin 着的 buffer 逐个 `ReleaseBuffer`、把深度重置、距离恢复成进入流时的值；然后 `pfree(stream)`。`pinned_buffers` 里的每个格子都对应着一个已 pin、但还没交付给调用方的缓冲 —— 漏掉一个就是泄漏。

### 一次「I/O 上限撞上」

`read_stream_look_ahead` 准备发新读时，若 `ios_in_progress == max_ios`（已满）或 `start_pending_read` 返回假（后端 pin 不够了），它会把这个刚拿到的块号 `read_stream_unget_block` 放回去，然后返回。下次调用会先消费那个块号。

### 一次距离衰减

每启动一个不需要等待的读（`need_wait` 为假）、且 `ios_in_progress == 0` 时，若 `distance_decay_holdoff` 还大于 0 就减一；归零之后再减 `readahead_distance` 与 `combine_distance` 各一。也就是「最近没吃过等待的亏，就把预读收一收」。

### 一次 `read_stream_look_ahead` 里的合并

循环里每取到一个块号只有三种结局：和 `pending` 相邻（`pending_read_blocknum + pending_read_nblocks == blocknum`）就 `pending_read_nblocks++`；不相邻就先发掉 `pending` 再开新的 `pending`；如果 `pending` 发不出去（缓冲不足或 I/O 已满）就把块号 `unget` 放回去并停止。`unget` 只能放一个，这也是为什么源码断言 `buffered_blocknum` 是无效的。

### 一次 `start_pending_read` 的拆分

调用 `StartReadBuffers` 时传入的块数可能被缓冲管理器砍短（比如前列的块已经被别人 pin 走了、或者要跨段）。砍短后剩下的部分仍留在 `pending_read_blocknum` / `pending_read_nblocks` 里，下一次再发；已经被 pin 但属于「下一段读」的那几块记在 `forwarded_buffers` 里。

### 一次 `read_stream_pause` / `read_stream_resume`

自引用块的扫描（读到的块内容决定接下来读哪些块）会在回调里调用 `read_stream_pause`：它把 `readahead_distance` 与 `combine_distance` 存进 `resume_*` 再置零，于是这一轮的前瞻就停了、当前位置的缓冲会被交付。调用方读完这块内容后调 `read_stream_resume`，两个距离原样恢复，流继续往后读。

## 边界与常见误解

- 以为 ReadStream 会改变读取顺序：不会。它只决定「什么时候读」，交付顺序就是回调给出的顺序。
- 以为合并只对「相邻且连续」的块：条件正是 `pending_read_blocknum + pending_read_nblocks == blocknum`，不连续就拆成新的一次读。
- 以为预读距离是固定的：它从 1 开始，等过一次就翻倍、没等到就逐渐衰减，由 `distance_decay_holdoff` 控制衰减时机。
- 以为合并距离和预读距离是同一个数：代码里是两个独立字段，注释专门解释为什么分开。
- 以为流能读任意关系：读到其他会话的临时关系会直接 `ereport(ERROR)` —— 本后端看不到对方的本地缓冲。
- 以为 `max_ios` 由 `effective_io_concurrency` 唯一决定：目录关系与不在数据库上下文时才用它，否则按表空间（维护用 maintenance 值的另一个 GUC）。
- 以为 fast_path 是另一种算法：它只是队列轮转的特例，一旦 `ios_in_progress` 不为 0 或距离不为 1 就立刻退出。
- 以为 `read_stream_end` 可以随便调：它释放所有 pin，之后流不可再用（要用就 `reset` 后复用）。
- 以为可以把 `ReadStream` 当成通用文件流：它绑定在一个关系的某个 fork 上、只能读缓冲池里的页，写与 WAL 都不归它管。
- 以为 `read_stream_next_block` 是正常用法：源码自己说它是过渡支持 —— 让你自己决定什么时候读。

## 关键取舍


- **有界 pin 与有限前瞻**：以最多 pin 的缓冲量约束资源占用；换成无界预读会扩大缓存压力，并可能挤出其他工作集。
- **分别控制合并与预读**：即使很浅前瞻也可能合并较大的读取；换成单一距离参数，会把并发等待隐藏与 I/O 大小优化绑定。
- **自适应而非固定深度**：命中流减少无收益前瞻，miss 等待时尝试加深；换成固定深度，可能在缓存热路径增加管理开销，或在冷路径预读不足。
- **按顺序消费**：内部可并行启动 I/O，但对调用者保持块流顺序；不负责重排扫描语义。

- **有界 pin 与有限前瞻**：以最多 pin 的缓冲量约束资源占用；换成无界预读会扩大缓存压力，并可能挤出其他工作集。
- **分别控制合并与预读**：即使很浅前瞻也可能合并较大的读取；换成单一距离参数，会把并发等待隐藏与 I/O 大小优化绑定。
- **自适应而非固定深度**：命中流减少无收益前瞻，miss 等待时尝试加深；换成固定深度，可能在缓存热路径增加管理开销，或在冷路径预读不足。
- **按顺序消费**：内部可并行启动 I/O，但对调用者保持块流顺序；不负责重排扫描语义。
- 一块一格、两块队列分别记账：管理更麻烦，换来「已 pin 的可交付」与「还在路上」可以同时存在且互不混淆。
- 预读深度是「等过一次就翻倍、连续命中就回调」的闭环：省掉调参，但行为依赖近期历史，难预测。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/aio/read_stream.c` | `read_stream_begin_impl` | 计算队列、pin 与 I/O 并发限制并创建流 |
| `src/backend/storage/aio/read_stream.c` | `read_stream_next_buffer` | 拉取块号、预读、等待并按序交付 Buffer |
| `src/backend/storage/aio/read_stream.c` | `read_stream_end` | 结束读取流并清理其资源 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/aio/read_stream.c` | `read_stream_begin_impl` | 计算队列、pin 与 I/O 并发限制并创建流 |
| `src/backend/storage/aio/read_stream.c` | `read_stream_next_buffer` | 拉取块号、预读、等待并按序交付 Buffer |
| `src/backend/storage/aio/read_stream.c` | `read_stream_look_ahead` | 取块号、合并相邻块、发读 |
| `src/backend/storage/aio/read_stream.c` | `read_stream_start_pending_read` | 把一个 pending 读交给 StartReadBuffers |
| `src/backend/storage/aio/read_stream.c` | `read_stream_end` | 结束读取流并清理其资源 |
| `src/include/storage/read_stream.h` | `ReadStreamBlockNumberCB` | 回调签名：返回下一块号 |
| `src/include/storage/read_stream.h` | `block_range_read_stream_cb` | 最常用的顺序块回调 |

（`ReadStream` 结构体定义在 `read_stream.c` 内部，头文件只暴露不透明指针。）`

## 参考


- [PostgreSQL 18 官方文档：异步 I/O](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-IO-METHOD)
- [PostgreSQL 18 官方文档：资源使用配置（I/O 并发）](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 源码：read_stream.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/read_stream.c)

- [PostgreSQL 18 官方文档：异步 I/O](https://www.postgresql.org/docs/18/runtime-config-resource.html#GUC-IO-METHOD)
- [PostgreSQL 18 官方文档：资源使用配置（I/O 并发）](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- [PostgreSQL 源码：read_stream.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/aio/read_stream.c)
- [PostgreSQL 源码：read_stream.h](https://github.com/postgres/postgres/blob/master/src/include/storage/read_stream.h)

## 与主核 / AI 的关系


它属于 PostgreSQL 存储读路径的预取编排层；不改变 SQL 扫描逻辑或缓冲池一致性协议。AI 侧可将回调块序列、队列与 I/O 队列分别视作供给、待消费数据和执行中的工作，而不能据此推断任意存储读都已并行完成。

它属于 PostgreSQL 存储读路径的预取编排层；不改变 SQL 扫描逻辑或缓冲池一致性协议。AI 侧可将回调块序列、队列与 I/O 队列分别视作供给、待消费数据和执行中的工作，而不能据此推断任意存储读都已并行完成。

更贴切地说，`ReadStream` 是「有界预取 + 自适应并发」的教科书式实现：按近期命中与等待翻倍或衰减距离，用环形缓冲与 in-flight 队列把「生产」与「消费」解耦。

