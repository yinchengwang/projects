---
project: postgres
feature: reorder-buffer
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/reorderbuffer.c
    symbols: [ReorderBufferAllocate, ReorderBufferQueueChange, ReorderBufferCommit]
---

# ReorderBuffer

<figure class="wiki-viz" data-viz="postgres-i06-reorder-buffer" data-kind="flow-chart" data-title="ReorderBuffer"></figure>

## 一句话职责


ReorderBuffer 按 WAL 出现顺序收集 WAL 中零散的解码变更，把它们重新装配成完整事务，并在读到该事务的提记录后一次性交给输出插件。

讲 ReorderBuffer：按事务累积逻辑解码出的变更、按 LSN 合并子事务变更流、提交时才输出给插件，以及内存上限下的流式与溢写策略。

## 先讲个场景


逻辑解码从 WAL 里读到的是一串混杂的记录：某个事务插入了一行、某个子事务更新了一行、某个事务提交了、某个事务回滚了……这些记录在日志里的顺序是数据库写日志的顺序，而不是「一个已提交事务所见的变化」的顺序。如果直接把日志喂给输出插件，插件会看到还没提交的变更、看到交错的子事务、看到后来被回滚的内容。**ReorderBuffer** 就是中间那个「按事务重新汇编」的缓冲区：它把同属一个事务（含其子事务）的变更收集起来，等到看见 COMMIT 才把这一整个事务的变更按正确的 LSN 顺序交给插件；若看见 ABORT 或 ROLLBACK，就把这些变更丢弃。

这个过程还带来两个必须面对的约束。第一是**顺序**：同一事务里变更可能来自顶层和多个子事务，插件的输出必须反映它们真实的先后关系 —— ReorderBuffer 通过为每个子事务维护迭代器、每次取最小 LSN 来归并。第二是**内存**：大事务、长时间未提交的事务会积累大量变更，不能无限占用内存 —— 于是它设有 `logical_decoding_work_mem` 上限，超限时要么把变更**流式**交给插件（需要插件支持），要么把它们**溢写**到磁盘、提交时再读回。

本页讲的就是这个缓冲区：它的数据结构（`ReorderBuffer`、`ReorderBufferTXN`、`ReorderBufferChange`）、入队与内存检查、提交时的提交路径与子事务归并、以及溢写/流式策略。快照（`snapbuild.c`）和输出格式（插件）都是别的页。

## 数据结构长什么样



### 三种数据结构

`ReorderBuffer` 是整个缓冲区：`by_txn` 一个以 XID 为键的哈希表（找事务）；`by_txn_last_xid`/`by_txn_last_txn` 是单条查找缓存（同一个事务连续处理时省一次哈希）；`toplevel_by_lsn` 是按顶层事务首次 LSN 排序的链表（遍历「尚未完成的事务」）；`txn_heap` 是按事务占用内存大小排序的最大堆（选出要溢写/流式的事务）；`size`/`maxsize` 与 `logical_decoding_work_mem` 用于内存记账；`buffer`、`slab`、`tup_context` 是三种内存上下文（分别用 AllocSet、Slab、Generation 分配器），`ReorderBufferChange` 与 `ReorderBufferTXN` 从 slab 分配（定长、复用快），解码出的元组从 `tup_context`（按代回收）。`ReorderBufferTXN` 表示一个事务：`xid`、`lsn`、`final_lsn`/`end_lsn`、`commit_time`、`origin_id`、`changes`（变更链，`dlist_head`）、`nentries`/`nentries_mem`、`tupvalue`（`tuplecid_hash`）、`base_snapshot`、`subxacts`（子事务数组）、`flags`（是否已提交、是否流式等）。`ReorderBufferChange` 是一条变更：`action`、`lsn`、`txn`、`data`（联合体，按 action 解释：新增元组、旧元组、截断信息、消息等）、`node`（链节点）。

### 内存上下文的分工

`ReorderBufferAllocate` 给了三个上下文：`buffer`（AllocSet）用于较杂的分配；`slab`（`SlabContext`）用于 `ReorderBufferChange` 这类定长对象（分配/释放都是 O(1)）；`tup_context`（`GenerationContext`）用于解码出的元组。选不同分配器是为了性能：变更对象生命短、数量多，用 slab 最好；元组大小不一但同代生命周期一致，用 generation 合适。所有这些分配都算在 `rb->size` 里（除事务结构本身，源码注释说它很小），所以 `logical_decoding_work_mem` 能准确限制内存。

### 变更的种类与数据形态

`ReorderBufferChange` 的 `action` 是一个枚举：`REORDER_BUFFER_CHANGE_INSERT`、`_UPDATE`、`_DELETE`、`_MESSAGE`、`_INVALIDATION`、`_TRUNCATE`、以及 `REORDER_BUFFER_CHANGE_INTERNAL_*`（内部的命令 ID、快照、speculative 确认、两阶段相关的标记等）。对 INSERT/UPDATE/DELETE，`data` 的 `tuplebuf` 是一个 `ReorderBufferTupleBuf`（带 `tuple` 头与 `data` 的整块缓冲）：它既可以装「新元组」（INSERT 的值，或 UPDATE 后的新行），也可以装「旧元组」（UPDATE 前、DELETE 掉的行的 key 或整行，取决于 replica identity 设置）。`data.tp` 里还带 `clear_toast_afterwards` 之类的标志（解码时某些 toast 值需要清理）。对 TRUNCATE，`data.truncate` 是一个 `ReorderBufferTruncate`（哪些 relation 被截断、是否 restart identity 等）。对 MESSAGE，`data.msg` 里是逻辑消息的前缀/内容字节。不同 action 让插件可以分别接到 `change_cb`（旧式统一）或 `insert_cb`/`update_cb`/`delete_cb` 等具体回调。

### 标志与“部分变更”

`ReorderBufferTXN` 的 `flags` 里有一组标志：`RBTXN_IS_COMMITTED`（顶层事务已提交）、`RBTXN_IS_PREPARED`、`RBTXN_IS_COMMITTED_PREPARED`、`RBTXN_IS_STREAMED`（已流式输出过）、`RBTXN_HAS_PARTIAL_CHANGE`（有未完成的部分变更，如 toast 插入或 speculative 插入）、`RBTXN_HAS_CATALOG_CHANGES`（事务改了 catalog）、`RBTXN_IS_SERIALIZED`（变更已溢写到磁盘）等。其中「部分变更」对能否流式输出是决定性的：只要事务里还有一条变更被标为未完成，`ReorderBufferProcessPartialChange`/`ReorderBufferCheckMemoryLimit` 就不会把这个事务流式输出，因为流式意味着下游会立即看到这些变更 —— 半条逻辑行是不行的。

### 两种按大小组织的结构对比

`toplevel_by_lsn` 与 `txn_heap` 是同一批顶层事务的两种排序：前者按「事务首次出现的 LSN」升序（一个 dlist），用于在需要时按顺序遍历仍活跃的事务（例如计算重启点时找到最老的那个）；后者是按「事务当前占用的内存大小」组织的最大堆（`binaryheap`），用于在内存超限时迅速找到最大的事务来溢写或流式。`ReorderBufferTXN` 里有一个 `size` 字段记录自己的内存占用，并在 `ReorderBufferQueueChange`（以及清理）时更新 —— 同时会调整它在 `txn_heap` 里的位置（`ReorderBufferLargestTXN` 一类辅助）。只有当事务是顶层事务时才进入这两个结构；子事务只挂在父事务的 `subxacts` 里，不单独参与大小比较（它的大小算进顶层事务）。

## 机制是什么



逻辑解码从 WAL 中逐条读到的是行级变更、快照、命令 ID 等碎片，而输出插件需要的是「一个已提交事务的完整变更序列」。ReorderBuffer 就是这两者之间的装配层：它按 XID 建立 `ReorderBufferTXN`，把 `ReorderBufferChange` 链到所属事务，再按 LSN 顺序把子事务的变更流合并进顶层事务。事务在提交（或 prepare、abort）之前对外不可见，因此解码结果的事务边界与源库一致。

本页负责变更累积、子事务合并、事务边界处理与内存/落盘策略，不负责构建 MVCC 快照（由 snapbuild.c 提供，见 i07），也不负责把变更翻译成发布端可发给订阅方的 JSON 格式（那是输出插件与 pgoutput 的职责）。ReorderBuffer 也不决定重启点位置，`current_restart_decoding_lsn` 只是随事务记录下来的可供回退的起点提示。

ReorderBuffer 可以理解成「逻辑解码的事务管理器」。它有三个维度上的索引：按 XID 找事务（`by_txn` 哈希）、按顶层事务首次出现的 LSN 遍历（`toplevel_by_lsn`）、按事务大小选最大的（`txn_heap` 最大堆）。变更进来时按 XID 归到事务下（`dlist_push_tail`）；子事务通过 `ReorderBufferAssignChild` 建立父子关系，其变更独立成链但在提交时与顶层一起按 LSN 归并；事务提交时走 `ReorderBufferCommit`，先填元数据再按顺序回调插件；事务中止则把其变更全部丢弃。内存方面有一个上限 `logical_decoding_work_mem`，超出时优先把最大的事务流式输出（若插件支持 streaming 且没有未完成的部分变更），否则把它的变更溢写磁盘、提交时再读回。

ReorderBuffer 可以理解成「逻辑解码的事务管理器」。它有三个维度上的索引：按 XID 找事务（`by_txn` 哈希）、按顶层事务首次出现的 LSN 遍历（`toplevel_by_lsn`）、按事务大小选最大的（`txn_heap` 最大堆）。变更进来时按 XID 归到事务下（`dlist_push_tail`）；子事务通过 `ReorderBufferAssignChild` 建立父子关系，其变更独立成链但在提交时与顶层一起按 LSN 归并；事务提交时走 `ReorderBufferCommit`，先填元数据再按顺序回调插件；事务中止则把其变更全部丢弃。内存方面有一个上限 `logical_decoding_work_mem`，超出时优先把最大的事务流式输出（若插件支持 streaming 且没有未完成的部分变更），否则把它的变更溢写磁盘、提交时再读回。

还有两个经常被忽略的事实。其一，**顶层事务的可见性边界**：ReorderBuffer 不会在事务提交前把它的变更交给插件（除非流式）；插件此时也看不到一个「半截的事务」。其二，**命令 ID 的追踪**：`ReorderBufferTXN.tupvalue`（`tuplecid_hash`）记录「某个 catalog 元组被本事务的哪个命令 ID 修改过」，这样解码器在解码引用这些元组的记录（例如插入一行、要判断它属于哪个命令）时，可以还原正确的命令 ID。它由 `ReorderBufferProcessTXN` 在提交时构建，供 `SetupHistoricSnapshot` 安装历史快照时使用。

## 怎么实现的



1. `ReorderBufferAllocate` 在独立 AllocSet 上下文中建立缓冲区，并用 SlabContext 存放定长的 `ReorderBufferChange` 与 `ReorderBufferTXN`，用 GenerationContext 存放解码元组；建立 `by_txn` 哈希（键为 XID）、单条查找缓存 `by_txn_last_xid`/`by_txn_last_txn`、按事务大小的 `txn_heap`，以及按顶层事务 LSN 排序的 `toplevel_by_lsn` 链表。分配时还清理该槽位上次残留的磁盘溢写目录，避免同一槽位复用后重复处理旧事务。
2. 解码器每个变更调用 `ReorderBufferQueueChange`：先以 `ReorderBufferTXNByXid` 查或建事务（`create_as_top` 时同时挂入 `toplevel_by_lsn`），若事务已被标记 abort 则直接丢弃该变更（不计内存），否则写入 `lsn`、`txn` 并 `dlist_push_tail` 到 `txn->changes`，同时累加 `nentries`/`nentries_mem`。
3. 累积之后立刻做两件事：`ReorderBufferProcessPartialChange` 标记流式边界（toast 与 speculative 变更未完成时不得流式），`ReorderBufferCheckMemoryLimit` 在 `rb->size` 超过 `logical_decoding_work_mem` 时按事务大小从 `txn_heap` 挑最大者，能流式就流式输出，否则溢写磁盘。
4. 读到 commit 记录时 `ReorderBufferCommit` 按 XID 找到事务（找不到说明该事务没有产生变更，直接返回），再走 `ReorderBufferReplay`：填入 `final_lsn`/`end_lsn`/`commit_time`/origin 信息；已流式的事务转为 `stream_commit`，没有 `base_snapshot` 的事务说明未改数据库，仅清理结构。
5. 普通路径由 `ReorderBufferProcessTXN` 在内部子事务或独立事务中遍历变更：构建 `tuplecid_hash` 以便按 catalog 元组定位命令 ID，`SetupHistoricSnapshot` 安装历史快照；然后按 `ReorderBufferIterTXNNext` 从各子事务变更流（或磁盘分块）中按最小 LSN 依次取出，断言 LSN 单调不减（`MULTI_INSERT` 允许同 LSN），逐条调输出插件的变更回调。
6. 结束阶段按事务类型与调用点发 `commit`/`prepare`/`abort` 回调，随后 `ReorderBufferCleanupTXN` 释放变更与磁盘溢写文件；变更处理的 PG_TRY 失败路径重置资源所有者与历史快照，保证错误后不留下已部分输出的悬浮状态。

实现上的关键细节：**磁盘溢写的形态**。`ReorderBufferSerializeTXN` 把事务的变更链写成临时文件里的记录（每条变更带一个前导的记录长度、LSN、类型与数据），并在内存里维护一个分块的索引（`symbol/block` 之类），提交时 `ReorderBufferIterTXNNext` 在磁盘分支里按顺序读回。**提交路径的快照**：`ReorderBufferProcessTXN` 用 `SetupHistoricSnapshot` 安装一份历史快照，这样插件在回调里读系统目录（把 OID 解析成表名/类型名）时看到的是「变更发生时刻」的 catalog，而不是当前的 —— 这就是 Snapshot Builder 提供的那份 `base_snapshot`。**错误安全（PG_TRY）**：变更回调过程包在 PG_TRY 里，失败路径重置资源所有者与历史快照，以免留下「已经输出一半」的悬浮状态。**LSN 单调断言**：迭代器吐出的 LSN 应单调不减（`MULTI_INSERT` 产生的同 LSN 多条是例外），代码里有断言检查。

实现上的关键细节：**磁盘溢写的形态**。`ReorderBufferSerializeTXN` 把事务的变更链写成临时文件里的记录（每条变更带一个前导的记录长度、LSN、类型与数据），并在内存里维护一个分块的索引（`symbol/block` 之类），提交时 `ReorderBufferIterTXNNext` 在磁盘分支里按顺序读回。**提交路径的快照**：`ReorderBufferProcessTXN` 用 `SetupHistoricSnapshot` 安装一份历史快照，这样插件在回调里读系统目录（把 OID 解析成表名/类型名）时看到的是「变更发生时刻」的 catalog，而不是当前的 —— 这就是 Snapshot Builder 提供的那份 `base_snapshot`。**错误安全（PG_TRY）**：变更回调过程包在 PG_TRY 里，失败路径重置资源所有者与历史快照，以免留下「已经输出一半」的悬浮状态。**LSN 单调断言**：迭代器吐出的 LSN 应单调不减（`MULTI_INSERT` 产生的同 LSN 多条是例外），代码里有断言检查。

实现里有两处与「排序」相关。一是 `ReorderBufferAssignChild` 建立子事务关系：它在顶层事务的 `subxacts` 数组里登记子事务 xid，并把子事务的 `ReorderBufferTXN` 的 `toplevel_xid` 指向顶层事务；此后属于该子事务的变更进入子事务的 `changes` 链。二是 `ReorderBufferIterTXNNext` 的归并：`ReorderBufferIterTXNState` 里每个子事务（包括顶层自身）有一个迭代器状态，指向它的下一条待输出变更（若溢写则指向磁盘分块位置）；`ReorderBufferIterTXNNext` 在所有这些「当前头」里选 LSN 最小的一个输出并推进它 —— 因此它既保证顺序又不需要把所有变更合并到一数组。另外，`ReorderBufferCommit` 在找不到对应事务时会直接返回（说明这个事务没有产生变更，或者变更已经被丢弃）。

## 一次操作里数据怎么变


看一个事务从开始到被输出的过程：某个事务（xid=100）先 INSERT 一行，再开一个子事务（xid=101）UPDATE 一行，然后子事务提交，最后主事务也提交。

在解码阶段，`heap_decode` 遇到那条 INSERT 时调用 `ReorderBufferQueueChange(rb, 100, lsn1, change)`：`ReorderBufferTXNByXid` 查不到 xid=100，于是新建一个 `ReorderBufferTXN` 并挂入 `toplevel_by_lsn`，`change` 追加到它的 `changes` 链，`rb->size` 增加。遇到子事务 UPDATE 时，先由 `ReorderBufferAssignChild(rb, 100, 101, lsn)` 把 xid=101 建成 xid=100 的子事务，再 `ReorderBufferQueueChange(rb, 101, lsn2, change)` 把 UPDATE 挂到子事务的 `changes` 链。子事务的提交记录（XLOG_XACT_ASSIGNMENT 或子提交）让 ReorderBuffer 知道子事务已提交，但并不会立刻输出它的变更 —— 它们仍归属顶层事务。这个过程中每次 `QueueChange` 之后都检查内存上限：若总量超过 `logical_decoding_work_mem`，就在 `txn_heap` 里找最大的事务，把它流式输出或溢写。

当读到顶层事务的 COMMIT 记录（xid=100，commit_lsn、end_lsn、commit_time）时，`xact_decode` 调用 `ReorderBufferCommit`。它找到 xid=100 的事务，`ReorderBufferReplay` 填好 `final_lsn`/`end_lsn`/`commit_time`，然后走 `ReorderBufferProcessTXN`。后者为顶层事务和它的子事务各建一个迭代器（`ReorderBufferIterTXNState`），反复调用 `ReorderBufferIterTXNNext`：它比较各迭代器当前条目的 LSN，取出最小者 —— 若 lsn1 < lsn2，先输出 xid=100 的 INSERT，再输出 xid=101 的 UPDATE。每取出一条，就调用插件的变更回调（`change_cb`，带变更类型、表、元组），插件据此产生输出。所有变更输出完后，调用插件的 `commit_cb`（带 commit_lsn、end_lsn、commit_time），最后 `ReorderBufferCleanupTXN` 释放这条事务的全部变更（以及若有溢写，删除溢写文件）。事务“不可见”的那段时间里，它可能的变更都只存在于 ReorderBuffer 里，插件只在提交时看到它们。

### 溢写时数据怎么变

假设在事务提交之前，`rb->size` 超过了 `logical_decoding_work_mem`。`ReorderBufferCheckMemoryLimit` 从 `txn_heap` 里弹出当前最大的事务（假设就是正在累积的 xid=100）。若插件不支持流式输出（或者该事务有未完成的部分变更），就会调用 `ReorderBufferSerializeTXN`：它为事务创建一个磁盘文件（在 `pg_replslot/<槽名>/` 目录下，名为 xid 之类的），沿 `changes` 链逐条把变更（包括它引用的元组字节）序列化写进文件；写完后，事务在内存里的变更链（以及元组）被释放，只留下一个溢写位置索引，内存记账也相应减少。之后若再有属于 xid=100 的变更到达，它们仍可以进内存链（或者按同样规则再溢写一个块）。等 xid=100 提交时，`ReorderBufferProcessTXN` 的迭代器在「磁盘」分支下从这个溢写文件里把变更一条条反序列化读回，再按 LSN 顺序交给插件。提交完成后 `ReorderBufferCleanupTXN` 删除这个溢写文件。

## 边界与常见误解


- **误解：变更一解码出来就交给插件。** 不是。变更先按事务累积，只有事务提交（或插件支持流式且遇到内存压力/特定时机）才会输出。回滚的事务的变更永远不会输出。
- **误解：子事务的变更会排在顶层事务的变更之后输出。** 不是。提交时会把顶层与各子事务的变更流按 LSN 归并（每条取最小 LSN），保持事务内真实的执行顺序。
- **误解：溢写是「把整个事务对象都写到磁盘」。** 溢写的是解码后的变更（`ReorderBufferChange` 及其元组），事务的索引结构本身仍留在内存 —— 源码注释明确说事务本身很小、不计入内存上限。代价是子事务数量极大的单个事务仍可能占用可观内存。
- **误解：流式输出随时都可进行。** 有未完成的 toast 插入或 speculative 插入时，变更被标记为「不完整」，此时即使超过内存阈值也不能流式，必须等待确认 —— 否则下游会收到半条逻辑行。
- **误解：淘汰策略会考虑事务的年龄（最老优先）。** 目前的淘汰算法非常简单：只按事务占用的大小选最大者（源码注释承认考虑 LSN 年龄可能更利于 Generational 内存的释放），放弃更精细的淘汰换来热路径上不需要维护额外的年龄索引。
- **边界**：本页讲 ReorderBuffer 的累积、合并、事务边界与内存/落盘策略。快照的构建（`snapbuild.c`，i07）、输出格式与协议（插件 / `pgoutput`）、以及重启点位置的选择都不在本页。

## 关键取舍


- **源码事实：**磁盘溢写只针对解码后的变更，事务结构体本身不参与内存上限统计（源码注释明确说明事务记录很小）。这样能保住「事务索引仍在内存」，代价是子事务极多的单个事务仍可能占用可观内存。
- **源码事实：**淘汰策略只按事务大小选最大者，源码注释直言「current eviction algorithm is very simple - the transaction is picked merely by size」，并承认考虑 LSN 年龄可能更利于 Generational 内存真正释放。放弃的是更精细的淘汰收益，换来无需在热路径维护额外年龄索引。
- **源码事实：**事务在被 abort 标记后，后续变更直接释放不再收集（`ReorderBufferQueueChange` 的早退分支）。这依赖上游能及时判定 abort；若判定滞后，已收集的变更要等到 abort 记录才被整体清理。
- **源码事实：**流式输出必须等「完整变更」——toast 插入与 speculative 插入在确认前被标为不完整（`RBTXN_HAS_PARTIAL_CHANGE` 一类标志），此时即使超过内存阈值也不流式，宁可等待。放弃的是低延迟，换来下游不会收到半条逻辑行。

- **源码事实：**磁盘溢写只针对解码后的变更，事务结构体本身不参与内存上限统计（源码注释说明事务记录很小）。**架构推论：**保住「事务索引仍在内存」，代价是子事务极多的单个事务仍可能占用可观内存。
- **源码事实：**淘汰策略只按事务大小选最大者，源码注释直言「current eviction algorithm is very simple - the transaction is picked merely by size」。**架构推论：**放弃更精细的淘汰收益（按 LSN 年龄可能更利于 Generational 内存释放），换来热路径无需维护额外年龄索引。
- **源码事实：**事务被标记 abort 后，后续变更直接释放不再收集（`ReorderBufferQueueChange` 的早退分支）。**架构推论：**节省被回滚事务后续变更的开销；若 abort 判定滞后，已收集的变更要等到 abort 记录才整体清理。
- **源码事实：**流式输出必须等「完整变更」—— toast 插入与 speculative 插入在确认前被标为不完整（`RBTXN_HAS_PARTIAL_CHANGE` 一类标志），此时即使超过内存阈值也不流式。**架构推论：**放弃低延迟，换来下游不会收到半条逻辑行。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/reorderbuffer.c` | `ReorderBufferAllocate` | 建立内存上下文、XID 哈希、大小堆与 LSN 有序顶层事务表，并清理槽位残留溢写 |
| `src/backend/replication/logical/reorderbuffer.c` | `ReorderBufferQueueChange` | 把单条解码变更按 XID 归入事务链表，推进内存记账并触发流式/溢写检查 |
| `src/backend/replication/logical/reorderbuffer.c` | `ReorderBufferCommit` | 在 commit 记录到达时定位事务并交由重放路径输出完整事务 |

- `src/backend/replication/logical/reorderbuffer.c`：`ReorderBufferAllocate`、`ReorderBufferQueueChange`、`ReorderBufferCommit`、`ReorderBufferReplay`、`ReorderBufferProcessTXN`、`ReorderBufferIterTXNNext`、`ReorderBufferCheckMemoryLimit`、`ReorderBufferSerializeTXN`、`ReorderBufferCleanupTXN`、`ReorderBufferAssignChild`。
- `src/include/replication/reorderbuffer.h`：`ReorderBuffer`、`ReorderBufferTXN`、`ReorderBufferChange`、`ReorderBufferChangeType` 等。
- `src/backend/replication/logical/logical.c`：`LogicalDecodingProcessRecord` 等领域入口（调用方）。

## 与主核 / AI 的关系


暂无直接对应。

ReorderBuffer 是「逻辑解码」把日志主序转换成事务序的关键部件：它让插件在提交时才看到一个完整、正确排序的事务。这套「按事务缓冲、按 LSN 归并、内存不足时流式或落盘」的模式，对任何「从追加日志重建事务性输出」的系统都有借鉴意义。它也展示了几个工程取舍：简单但够用的淘汰策略（按大小）、只溢写必要的数据（变更而非事务结构）、以及流式输出必须保证「变更完整」。

## 参考


- [PostgreSQL 文档：逻辑解码](https://www.postgresql.org/docs/current/logicaldecoding.html) —— 支撑逻辑解码按事务边界向输出插件交付变更的模型。
- [PostgreSQL 官方源码：reorderbuffer.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/reorderbuffer.c) —— 支撑变更累积、子事务合并、内存阈值溢写与提交输出流程。
- [PostgreSQL 官方源码：reorderbuffer.h](https://github.com/postgres/postgres/blob/master/src/include/replication/reorderbuffer.h) —— 支撑 `ReorderBufferTXN`/`ReorderBufferChange` 结构与变更类型定义。

- [PostgreSQL 源码：reorderbuffer.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/reorderbuffer.c)
- [PostgreSQL 文档：逻辑解码](https://www.postgresql.org/docs/current/logicaldecoding.html)
- [PostgreSQL 源码：reorderbuffer.h](https://github.com/postgres/postgres/blob/master/src/include/replication/reorderbuffer.h)

