---
project: postgres
feature: logical-tapes
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/sort/logtape.c
    symbols: [LogicalTapeSetCreate, LogicalTapeWrite, LogicalTapeRead]
---

# 逻辑磁带

<figure class="wiki-viz" data-viz="postgres-h04-logical-tapes" data-kind="flow-chart" data-title="逻辑磁带"></figure>

## 一句话职责


逻辑磁带把排序所需的多个顺序流复用在同一个临时 BufFile 中，并通过回收已读块把临时空间压到接近实际数据量。

讲 logtape.c 的逻辑磁带：在一个 BufFile 里虚拟出多条带，用块链与块尾 trailer 串起数据、按需分配并回收块、支持预读缓冲与冻结。

## 先讲个场景


做外部归并排序时，手边需要「多条输入带」各读一段有序数据，同时还要「一条输出带」写归并后的结果。最直接的做法是每条带开一个临时文件 —— 可是如果排序的数据量很大、同时有 M 条输入带在阅读、又在写输出带，那么临时文件占用的磁盘空间可能接近数据量的两倍。而且每个文件独立增长，也会带来很多小文件与文件描述符的问题。

PostgreSQL 的 `logtape.c` 给出了另一种做法：**一个逻辑临时文件里，虚拟出多条「逻辑磁带」**。每条磁带是一条顺序流，逻辑上用一条块链把它的数据串起来；块不是预先按带划分好的，而是按需从整个文件的块池里分配、用完回收再复用。这样，同一块磁盘空间在归并的过程中会先属于某条输入带、读完后被回收、再分配给输出带或其他带。所以峰值磁盘占用可以接近数据量本身。多条带之间共享同一个底层文件（`BufFile`，它还能跨操作系统的单文件大小限制把多个物理文件拼成一个）。

这一页讲逻辑磁带的实现：带集与带的结构、块链与块尾的 trailer、写入时块怎样串起来、读出时缓冲怎样跨块预读、块在什么时候被回收、以及「冻结」的含义。tuplesort 怎样用它来做外部排序（何时写 run、归并度多少、如何多路归并），在 tuplesort 那一页；临时文件跨 OS 大小限制的拼接是 BufFile 的事。

## 数据结构长什么样


### `LogicalTapeSet`：一组带共享的文件与空闲块堆

`LogicalTapeSet` 代表「对一个临时文件的一组逻辑磁带」：`fileset` 是底层的 `BufFile`（顺序读写的文件句柄）；`nTapes` 是逻辑带的数量；`nBlocksAllocated` 记录文件中已经分配出去的块数（块号从 0 开始）；`nBlocksWritten` 记录实际写出的块数；`freeBlocks` 是一个 `BinaryHeap`（最小堆），里面装的是被回收（可复用）的块号 —— 取块时优先取最小的块号；`preallocate` 标志决定是否预分配块号（并发多带写入时用）；`forgetFreeSpace` 标志决定是否停止回收记录。另外还有一个「块大小固定」的约定：块是 `BLCKSZ` 字节（通常是 8KB），最后一块的有效数据长度记录在它的 trailer 里。

### `LogicalTape`：一条带

每条逻辑带有一个 `LogicalTapeData`：`firstBlockNumber`（该带的第一个块）、`lastBlockNumber`、`nextBlockNumber`（读时指向「当前正在读的块」）、`prevBlockNumber`、`writing`（写状态）、`frozen`（冻结后只读且保留全部块）、`dirty`、以及读写缓冲相关字段（`buffer`、`pos`、`nbytes`、`read_buffer`、`read_buffer_size`、`read_buffer_pos`、`read_buffer_bytes` 等）。写的时候带里有一个 `BLCKSZ` 大小的缓冲，数据先填缓冲，写满时再分配下一块并写出。读的时候有一个可以容纳若干块的读缓冲，一次预读多个块。

### 块尾 trailer：前驱、后继与末块长度

每个块的末尾有一个 `LogicalTapeBlockTrailer`：`prev`（这个块前面的块号）、`next`（后面的块号）以及 `next` 字段对最后一块的特殊编码（负值表示「这是最后一个块，有效字节数是多少」）。由于 trailer 在块的末尾，数据从块头开始、一直填充到 trailer 之前。这种布局让顺序读时不需要额外的索引：只要记住当前块号，读它的 trailer 就知道下一块在哪；回收时知道它的前后块号，可以把它们重新链接起来。

### 写入与读取时的两个缓冲

写缓冲是 `LogicalTape` 里的 `buffer`（一块 `BLCKSZ` 大小的内存）：数据先写到这里，填满了才向块池要下一块，把缓冲内容写成一块并继续。写时有一对指针 `pos`（已写的字节数）与 `nbytes`（有效数据量）—— 之所以两者可能不同，是因为 trailer 留在块尾，实际可写的数据区是 `BLCKSZ - sizeof(LogicalTapeBlockTrailer)`。读缓冲是 `read_buffer`：它的大小由 `LogicalTapeRewindForRead` 根据当时可用的内存算出（`read_buffer_size`），可以跨多个块；`read_buffer_pos` 是下次要读的位置，`read_buffer_bytes` 是已经读进缓冲的有效字节数。读的时候先把缓冲里的数据拷贝给调用者；用完就调用 `ltsReadFillBuffer` 读下一批块。

### 空闲块堆与「块号即位置」

块集用 `binaryheap` 实现的 `freeBlocks` 存可回收的块号，取块时取最小的块号（`ltsGetFreeBlock`），分配时先看堆里有没有，没有才 `nBlocksAllocated++`。为什么取最小块号？源码注释说明这是为了改善写访问的局部性：同一带或相邻带的块往往靠在一起。这与「块号 → 文件偏移」的映射配合：块号 k 对应文件偏移 k * BLCKSZ（每个块固定大小），所以逻辑磁带不需要额外的「块号到位置」表。这也解释了为什么要给块一个固定的 `BLCKSZ` 大小以及为什么 trailer 要放在块内。

## 机制是什么




外部归并天然需要“多条输入带 + 一条输出带”，但若每条带各建一个文件，峰值磁盘占用会显著高于数据量。logtape.c 在单一逻辑文件内维护多个 `LogicalTape`，每个带的数据由块链串起；块头 trailer 记录前驱块与后继块号，末块用负值编码有效字节数，因此块链既能顺序读，也能在 free 时回收。

它与 tuplesort 的分工是：tuplesort 决定何时生成 run、选哪条输入/输出带、如何多路归并；逻辑磁带只负责带内顺序读写、块分配回收和底层缓冲，不理解元组或比较器。它也不负责临时文件跨 OS 大小限制的拼接，那是 BufFile 的职责。

理解逻辑磁带的关键是「块不是属于某条带的固定分区，而是可以在带之间流动的资源」。每条带只有一条块链的头部（`firstBlockNumber`）和尾部（`lastBlockNumber`）；写入时随着需要去带集取块，读完后把块号还给带集。带集用一个最小堆管理空闲块，取块时取最小的编号 —— 这样同一条带相邻的块往往编号接近，读写时在文件中的位置也接近，对操作系统与磁盘的局部性更好。这个设计只有一个文件，却让许多条独立的顺序流共享空间，正是外部归并所需。

理解逻辑磁带的关键是「块不是属于某条带的固定分区，而是可以在带之间流动的资源」。每条带只有一条块链的头部（`firstBlockNumber`）和尾部（`lastBlockNumber`）；写入时随着需要去带集取块，读完后把块号还给带集。带集用一个最小堆管理空闲块，取块时取最小的编号 —— 这样同一条带相邻的块往往编号接近，读写时在文件中的位置也接近，对操作系统与磁盘的局部性更好。这个设计只有一个文件，却让许多条独立的顺序流共享空间，正是外部归并所需。

另一个维度是「带的状态」：一条带在任一时刻处于写状态（`writing`）或读状态。`LogicalTapeRewindForRead` 负责从写切换到读；`LogicalTapeRewindForWrite` 负责从读切回写（并重置块链，用于「复用一条带」）；`LogicalTapeFreeze` 把一条带在当前写位置冻结（之后只读且不回收它的块）。这些状态转换保证了「同一条带不会同时被读与写」，也让归并的每一遍（pass）可以通过切换带角色来复用同一批磁带。

### 为什么块链要双向（prev 与 next）

如果只要顺序读，块里记一个 `next` 就够了。逻辑磁带还要「回收」：当某条带读完一块并释放它时，带集只是把块号放进空闲堆，不需要改动相邻块的指针。但源码仍然在每块的 trailer 里同时记录 `prev` 与 `next` —— 这既支持「回退到上一块」，也让一条带在冻结（freeze）后可以从任意方向遍历它。对于最终结果带（frozen），正向或反向读取都要靠这双向链来定位相邻块。换句话说，`prev` 的存在是为「随机/反向访问」保留的能力，即使大多数情况下归并只需向前读。

## 怎么实现的



1. `LogicalTapeSetCreate` 建立 `LogicalTapeSet`，初始化已分配/已写出块计数、空闲块最小堆与预分配开关。串行排序创建普通临时 BufFile；并行 worker 在共享 fileset 下按 worker 号创建文件；leader 暂不建文件，等 `LogicalTapeImport` 拼接到首个 worker 文件。
2. 写入时 `LogicalTapeWrite` 惰性分配 BLCKSZ 缓冲。首次写从 tapeset 取块并设该带 firstBlockNumber，trailer 的 `prev` 置 -1；缓冲满时先分配下一块号，把本块 `next` 指向新块、写出本块，再以旧块号作为新块 `prev`，从而保持双向链。
3. 块号来自 `ltsGetBlock`：优先从空闲最小堆取回收块，否则扩展 `nBlocksAllocated`。空闲块堆让写者倾向使用最低块号，注释说明这是为改善写访问局部性所做的选择。
4. 写完一段后 `LogicalTapeRewindForRead` 把剩余脏块刷出，为末块设置有效字节数，然后切换到读状态并按可用内存设置读缓冲。读缓冲可跨多个块，因此一次 `ltsReadFillBuffer` 能连续读入多条带块，减少逐块寻道；读时 trailer 被剥离，缓冲中只剩连续有效数据。
5. `LogicalTapeRead` 在缓冲耗尽时继续填充，按需跨块把数据复制给调用者；请求超出可用数据时返回实际字节数，实现早 EOF 语义。
6. 回收路径在块被完全消费后 `ltsReleaseBlock` 把块号压回最小堆；非 frozen 带读过的块可立即复用，frozen 带（最终结果带）保留全部块，供多次或反向读取。`LogicalTapeSetForgetFreeSpace` 在最终归并前关闭回收记录，避免最后一轮边读边写时做无意义的空间管理。

几个实现细节。**块尾 trailer 在数据之后**：每块的最后几个字节存 `prev`/`next`（末块用负值编码有效字节数），这样读一块之后不需要额外的表就能知道下一块是哪块；但数据必须为 trailer 留出位置（写入缓冲不能填满整个 `BLCKSZ`）。**惰性分配**：`LogicalTapeWrite` 第一次被调用时才分配 `BLCKSZ` 的写缓冲，空带不占缓冲。**读缓冲跨块**：`ltsReadFillBuffer` 一次读入多个块到读缓冲（大小按可用内存设定，但至少 `BLCKSZ`），减少每次只读一块时的系统调用与寻道开销；frozen 带因为是反复随机读，用单块的小缓冲即可，不必浪费内存。**预分配**：并发多带写入时，若即时逐块分配，不同带的块会交错在一起造成碎片；此时 `LogicalTapeSetCreate` 开启预分配，一次给某条带预留若干连续块号，写时按顺序填。**导入**：并行排序时，leader 通过 `LogicalTapeImport` 把 worker 写的带（在共享 fileset 的另一个文件里）拼进自己的带集。

几个实现细节。**块尾 trailer 在数据之后**：每块的最后几个字节存 `prev`/`next`（末块用负值编码有效字节数），这样读一块之后不需要额外的表就能知道下一块是哪块；但数据必须为 trailer 留出位置（写入缓冲不能填满整个 `BLCKSZ`）。**惰性分配**：`LogicalTapeWrite` 第一次被调用时才分配 `BLCKSZ` 的写缓冲，空带不占缓冲。**读缓冲跨块**：`ltsReadFillBuffer` 一次读入多个块到读缓冲（大小按可用内存设定，但至少 `BLCKSZ`），减少每次只读一块时的系统调用与寻道开销；frozen 带因为是反复随机读，用单块的小缓冲即可，不必浪费内存。**预分配**：并发多带写入时，若即时逐块分配，不同带的块会交错在一起造成碎片；此时 `LogicalTapeSetCreate` 开启预分配，一次给某条带预留若干连续块号，写时按顺序填。**导入**：并行排序时，leader 通过 `LogicalTapeImport` 把 worker 写的带（在共享 fileset 的另一个文件里）拼进自己的带集。

实现里还有两个与性能相关的设计。其一，读缓冲读取是「跨块合并」的：`ltsReadFillBuffer` 会循环读入尽可能多的块到缓冲，直到缓冲满或该带结束，这样调用者一次 `LogicalTapeRead` 请求可能只触发一次系统读。其二，`LogicalTapeSet` 里有一个「已写出块数」`nBlocksWritten` 与「已分配块数」`nBlocksAllocated` 的区分，用来在最后确定文件实际大小（只有写出的块才占磁盘；预分配但未写的块不落盘）。此外，`LogicalTapeImport` 会把其他带集（worker 写的）的带拼到本带集中，这是并行排序时 leader 汇总各 worker run 的方式。

## 一次操作里数据怎么变


看一次外部归并排序里一条带从「写」到「读」的完整过程。

`tuplesort` 进入外部排序时调用 `LogicalTapeSetCreate` 建带集（比如 8 条带）。随后 `dumptuples` 把内存里排好序的一批元组逐个写到当前输出带（假设是 0 号带）。第一次写时，`LogicalTapeWrite` 为该带分配一个写缓冲；数据先写进缓冲，直到填满 `BLCKSZ`。缓冲满时它向带集要一个新块号：如果空闲块堆非空，就取出最小的那块；否则把 `nBlocksAllocated` 加一。它把当前块的 `next` 指向新块，把当前块写出到文件，再以旧块号作为新块的 `prev` —— 这样块链双向连接起来了。最后一批数据不足一块时，`LogicalTapeRewindForRead` 会把剩余缓冲刷出去并把末块的有效字节数写进 trailer（负值编码），同时把读缓冲的大小按可用内存设置好。

接下来这条带被当作输入带读：`LogicalTapeRead` 从读缓冲取数据；缓冲不够时 `ltsReadFillBuffer` 连续读几个块（读缓冲可以跨越多个块，减少寻道），把 trailer 剥掉后得到连续的元组字节。`tuplesort` 的变体 `readtup` 按每条记录前面的长度前缀解析出一个元组。读完一个块后，如果这条带不是 frozen 的，它就把这个块号压回空闲块堆，之后可以被任何带（包括正在写出的结果带）重新分配 —— 于是磁盘空间得到复用。最后归并完成、如果结果需要物化，那条结果带会被 freeze（保留全部块，供之后多次或反向读取）；若只是最终归并，`forgetFreeSpace` 会关闭回收记录，因为此后不再有新的带需要分配块了。

再补充一点「回收」发生的时机：`ltsReadFillBuffer` 在把某一块的数据读进读缓冲后，就可以释放这一块（如果它不是 frozen 的）—— 因为读取位置已经越过了它，且 trailer 中的前驱后继信息已经用过了。释放时把块号压回空闲堆，并使带的前进位置指向下一块。所以一条非 frozen 的输入带在被消费的同时，它占用的块是逐步「归还」给带集的；而输出带在同时增长、不断取块。两者恰好形成一种「边读边还、边写边借」的平衡，使得外部归并期间的总块数不会超过大约「输入数据量 + 输出数据量中较大者」，而不是两者之和。

## 边界与常见误解


- **误解：每条逻辑磁带是一个独立的临时文件。** 不是。它们共享同一个 `BufFile`（它内部可以拼接多个物理文件来突破 OS 的单文件大小限制），块是按需从池里分配的。
- **误解：回收的块会把文件空间还给操作系统。** 不会。块只是回到空闲块堆供再分配，文件的逻辑大小不会因此缩小。
- **误解：任何一条磁带都可以随时回头再读。** 非 frozen 的带读过的块会被回收（可能马上被别的带复用），所以不能回头读；只有被冻结（frozen）的最终结果带保留全部块。
- **误解：预分配块号会让文件立刻变大。** 预分配只是预留块号（以免多带并发写入时碎片化），不会立即落盘；必要时用写零来填补空洞。
- **误解：一次读请求保证返回请求的字节数。** `LogicalTapeRead` 到带末端时会返回实际读到的字节数（早 EOF），调用者靠记录长度前缀判断边界。
- **边界**：本页讲逻辑磁带的块级存储（块链、回收、冻结、读缓冲）。外部归并的调度（何时写 run、归并度）在 tuplesort 页；临时文件的管理在 BufFile 层；比较器在 SortSupport。

## 关键取舍


- **源码事实：**所有逻辑带共用一个底层文件，成块分配与回收，空闲块以最小堆管理，倾向于复用最低块号；只有最终输出带会 freeze 保留。**架构推论：**以块级簿记和跨带寻道为代价，把峰值磁盘占用降到接近数据量本身；每带独立文件实现更简单，但输入与输出并存时至少需要近两倍空间。
- **源码事实：**读缓冲可容纳多个块，`LogicalTapeRewindForRead` 的 buffer_size 会在 BLCKSZ 与上限之间取整，frozen 带固定用单块小缓冲。**架构推论：**非随机读取时用大缓冲改善顺序 I/O，随机/反向访问时用小缓冲避免无谓内存占用；统一使用大缓冲会让 frozen 结果带无谓占用 workMem。
- **源码事实：**预分配块号（`TAPE_WRITE_PREALLOC_MIN`/`MAX`）只在并发多带写入时启用，预分配不落盘，必要时写零填补空洞。**架构推论：**批量预留块号减少多带并发写造成的碎片，代价是文件可能出现稀疏空洞；完全顺序即时分配更简单，但并发写者交错时块归属更零散。

- **源码事实：**所有逻辑带共用一个底层文件，成块分配与回收，空闲块以最小堆管理，倾向于复用最低块号；只有最终输出带会 freeze 保留。**架构推论：**以块级簿记和跨带寻道为代价，把峰值磁盘占用降到接近数据量本身；每带独立文件实现更简单，但输入与输出并存时至少需要近两倍空间。
- **源码事实：**读缓冲可容纳多个块；`LogicalTapeRewindForRead` 的 buffer_size 在 `BLCKSZ` 与上限之间取整，frozen 带固定用单块小缓冲。**架构推论：**非随机读取时用大缓冲改善顺序 I/O，随机/反向访问时用小缓冲避免无谓内存占用。
- **源码事实：**预分配块号只在并发多带写入时启用，预分配不落盘，必要时写零填补空洞。**架构推论：**批量预留块号减少多带并发写造成的碎片，代价是文件可能出现稀疏空洞。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/sort/logtape.c` | `LogicalTapeSetCreate` | 建立带集合、空闲块堆并创建或延迟创建底层 BufFile。 |
| `src/backend/utils/sort/logtape.c` | `LogicalTapeWrite` | 按块追加写入带内数据并维护块链前驱/后继。 |
| `src/backend/utils/sort/logtape.c` | `LogicalTapeRead` | 从多块读缓冲按需取值并实现早 EOF 返回。 |

- `src/backend/utils/sort/logtape.c`：`LogicalTapeSetCreate`、`LogicalTapeWrite`、`LogicalTapeRead`、`LogicalTapeRewindForRead`、`LogicalTapeRewindForWrite`、`LogicalTapeFreeze`、`ltsGetBlock`、`ltsReleaseBlock`、`ltsReadFillBuffer`、`LogicalTapeSetForgetFreeSpace`。
- `src/include/utils/logtape.h`：`LogicalTapeSet`、`LogicalTape` 等类型与对外接口。
- `src/backend/utils/sort/tuplesort.c`：作为使用方（`inittapes`、`dumptuples`、`mergeruns`）如何调用逻辑磁带。
- `src/backend/storage/file/buffile.c`：`BufFile` 的底层顺序文件抽象。

- `src/backend/utils/sort/logtape.c`：`LogicalTapeSetCreate`、`LogicalTapeWrite`、`LogicalTapeRead`、`LogicalTapeRewindForRead`、`LogicalTapeRewindForWrite`、`LogicalTapeFreeze`、`ltsGetBlock`、`ltsReleaseBlock`、`ltsReadFillBuffer`、`LogicalTapeSetForgetFreeSpace`。
- `src/include/utils/logtape.h`：`LogicalTapeSet`、`LogicalTape` 等类型与对外接口。
- `src/backend/utils/sort/tuplesort.c`：作为使用方（`inittapes`、`dumptuples`、`mergeruns`）如何调用逻辑磁带。
- `src/backend/storage/file/buffile.c`：`BufFile` 的底层顺序文件抽象。

- `src/backend/utils/sort/logtape.c`：`ltsGetFreeBlock`、`ltsReleaseBlock`、`LogicalTapeImport`、`LogicalTapeSetForgetFreeSpace`。

## 参考


- [PostgreSQL 官方源码：逻辑磁带实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/logtape.c) —— 对照块链、块回收与多块读缓冲。
- [PostgreSQL 文档：work_mem 与临时文件](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-WORK-MEM) —— 说明排序内存阈值与落盘临时文件的配置语境。

- [PostgreSQL 源码：logtape.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/logtape.c)
- [PostgreSQL 源码：logtape.h](https://github.com/postgres/postgres/blob/master/src/include/utils/logtape.h)
- [PostgreSQL 源码：tuplesort.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesort.c)

## 与主核 / AI 的关系


暂无直接对应。可借鉴“单文件多逻辑流 + 已读块回收”的空间复用思路；主核若自建外部排序，应先确定块格式与回收协议，再谈复用。

逻辑磁带是「用存储资源管理换取空间」的一个漂亮例子：它没有引入更复杂的文件格式，只是在现有的缓冲文件抽象之上，做了一套块级分配—回收的逻辑，让多条逻辑流共用一个文件。对自研内核的启发是：当多个临时数据结构（排序、哈希溢写、连接批次）都需要「一批顺序流」时，可以在一个可回收的块池上做虚拟流，比每个流一个文件更省空间、也更容易统一管理。

