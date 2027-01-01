---
project: postgres
feature: tuple-slots
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/execTuples.c
    symbols: [MakeTupleTableSlot, ExecStoreVirtualTuple, tts_buffer_heap_store_tuple, tts_virtual_init]
---

# TupleTableSlot 表示

<figure class="wiki-viz" data-viz="postgres-f05-tuple-slots" data-kind="flow-chart" data-title="TupleTableSlot：四种形态、懒物化与所有权"></figure>

## 一句话职责


`TupleTableSlot` 是执行器内部承载「一行」的统一句柄，它把元组放在哪、由谁负责释放这件事收敛进一张 `TupleTableSlotOps` 虚表，让上层节点只按「取 slot、取列」编程。

`TupleTableSlot` 是执行器节点之间传递的「一行容器」：它用 `tts_ops`（`TupleTableSlotOps` 函数表）区分四种形态（`Virtual`、`HeapTuple`、`MinimalTuple`、`BufferHeapTuple`），并携带 `tts_tupleDescriptor`、`tts_values`/`tts_isnull`、`tts_tid`/`tts_tableOid`；`getsomeattrs` 做按需增量的列物化，虚拟槽位的值要独立保存时需 `materialize`/copyslot；`ExecStore*` 写入（缓冲元组两种 pin 模式：自己加或接管调用者的）、`ExecClearTuple` 调 `release` 放 pin/释自有元组、`ExecResetTupleTable` 统一清理，`ExecFetchSlotHeapTuple` 等统一取物理元组。

## 先讲个场景


执行器的节点之间传递数据，话术上常说「上层把下一行交给你」，但在 PostgreSQL 里，节点之间传递的其实是一个 `TupleTableSlot *`（元组槽位）—— 一个「一行的容器」，而不是一整行的元组数据。这个区分看起来只是实现细节，实际决定了执行器能有多快、内存怎么管。
一个 slot 同时带着五样东西：它用哪套行为（`tts_ops`，一个函数表）、这一行有哪些列（`tts_tupleDescriptor`）、各列的值与是否空（`tts_values`/`tts_isnull` 数组）、这一行的行标识（`tts_tid`）与该行来自哪张表（`tts_tableOid`）。`tts_ops` 在运行时反过来说明「这行的数据住在哪里、由谁负责释放」：
- **虚拟形态**（`TTSOpsVirtual`）：数据就是 `tts_values` 数组里的 Datum（通常是节点计算出来的值）。没有「物理元组」，也没有需要释放的东西。
- **自有堆元组**（`TTSOpsHeapTuple`）：slot 自己拥有一份 palloc 出来的 `HeapTuple`（有 `SHOULDFREE` 标志），要负责释放。
- **最小元组**（`TTSOpsMinimalTuple`）：拥有一个去掉系统列的紧凑元组，排序/哈希时用。
- **缓冲元组**（`TTSOpsBufferHeapTuple`）：元组在共享缓冲区的一页里，slot **持有那一页的 pin**；清空时必须放掉 pin。
槽位里还有两个「延迟」设计：
1. **取值懒物化**：把堆元组装进 slot 时，各列的值不一定马上解出来；第一次需要某列时才从物理元组「形变」到 `tts_values`（增量的，已解出的列不重解）。
2. **虚拟槽位的物化延迟**：虚拟槽位里的传引用 Datum 往往「指向别处」（共享缓冲区、上游的槽位、每行重置的临时内存）；只要你马上用它就不必复制；但要让这个值「活得更久」，就必须 `materialize`/copy 成独立副本。
这一页讲 slot 的表示与所有权/释放语义：四种形态及它们的 ops 虚表、懒物化、存入（`ExecStore*`）与清空（`ExecClearTuple`）的协议、缓冲元组的 pin 转移、`ExecResetTupleTable` 的清理，以及「哪些值必须复制」这条所有权边界。可见性、物理元组的字节布局、pin 如何从缓冲池取得等，是其他机制的事 —— 本页只讲 slot 这一层。

## 数据结构长什么样


### `TupleTableSlot`

公共部分：`tts_tupleDescriptor`（`TupleDesc`，描述这一行的列）、`tts_values`（`Datum *`，按列序排列的各列值）、`tts_isnull`（`bool *`）、`tts_nvalid`（目前有效（已物化）的列数）、`tts_ops`（指向 `TupleTableSlotOps` 的指针 —— 形态的「类型对象」）、`tts_flags`（`TTS_FLAG_EMPTY`、`TTS_FLAG_SHOULDFREE`、`TTS_FLAG_FIXED`、`TTS_FLAG_STILL_HAVE_TUPLE` 等）、`tts_tid`（`ItemPointerData`：行标识）、`tts_tableOid`（Oid：来自哪张表）。各形态还有自己的附加部分：`HeapTupleTableSlot` 有 `tts_tuple`、`BufferHeapTupleTableSlot` 有 `tts_buffer` 与 `tts_off`、`MinimalTupleTableSlot` 有 `tts_mintuple`、`VirtualTupleTableSlot` 有 `data`（一般用于物化后的副本）。

`MakeTupleTableSlot` 分配时，`tts_values` 紧跟在 slot 本体的后面（按列数与对齐计算），`tts_isnull` 放在其后并 8 字节对齐（注释说这是因为 `populate_isnull_array` 一次处理 8 个元素）。新槽位带 `TTS_FLAG_EMPTY`；若给了 `tupleDescriptor` 也会设置 `TTS_FLAG_FIXED` 并 `PinTupleDesc`（引用计数）。

### `TupleTableSlotOps`

它是「虚表」：一个 `const struct TupleTableSlotOps`，包含函数指针（可以为 NULL 表示「不支持」）。常见的：`init`（分配/初始化形态特有字段）、`release`（释放内容/资源）、`getsomeattrs`（把前 attnum 列物化）、`getsysattr`（取系统列：ctid/xmin/xmax/tableoid）、`is_current_xact_tuple`、`materialize`（把值独立出来）、`copyslot`（复制到另一个 slot）、`get_heap_tuple` / `get_minimal_tuple`（直接给出物理元组，若没有则 NULL）、`copy_heap_tuple` / `copy_minimal_tuple`（复制成一份物理元组，调用者拥有）。四种形态分别是 `TTSOpsVirtual`、`TTSOpsHeapTuple`、`TTSOpsMinimalTuple`、`TTSOpsBufferHeapTuple`。判别形态的宏（`TTS_IS_VIRTUAL(slot)` 等）比较 `slot->tts_ops == &TTSOpsVirtual` 这样的指针。

### 四种槽位结构的「附加字段」

`TupleTableSlot` 这个公共头之后，每种形态还有自己的字段：
- **VirtualTupleTableSlot**：除了公共部分，主要就是 `tts_values`/`tts_isnull` 这两个数组（它们按 `tts_tupleDescriptor->natts` 的列数分配，紧跟在结构体之后）。物化之后可能还有一块 `data`（用来存放独立复制后的值）。
- **HeapTupleTableSlot**：`tts_tuple`（指向一个 `HeapTupleData`，元组的实际内容由 slot 拥有还是借来，由 `TTS_FLAG_SHOULDFREE` 与来源决定）。
- **MinimalTupleTableSlot**：`tts_mintuple`（指向 `MinimalTuple`）；它没有 `xmin`/`xmax` 等系统列，所以 `getsysattr` 取这些系统列时会报错。
- **BufferHeapTupleTableSlot**：`tts_buffer`（缓冲区的 `Buffer` 号 —— 也就是 slot 持有 pin 的那一页）、`tts_tuple`（指向该页里的 `HeapTupleData`，它只是指向缓冲区内的数据，不拥有那页）、`tts_off`（元组在页内的偏移）。清空这个形态的槽位时要 `ReleaseBuffer(tts_buffer)`。

### `tts_flags` 里的几个标志

`TTS_FLAG_EMPTY`：当前槽位为空（没有有效行，`TupIsNull` 为真）。`TTS_FLAG_SHOULDFREE`：这个槽位拥有的元组（或内存）在清空时应当被释放（对 HeapTuple/MinimalTuple 意味着 `heap_freetuple`/`pfree`；对 BufferHeapTuple 它不能与持有 buffer 同时为真）。`TTS_FLAG_FIXED`：槽位的 `tts_values`/`tts_isnull` 使用的是固定（内嵌或预先分配）的数组，不需要（也不能）单独释放。`TTS_FLAG_STILL_HAVE_TUPLE`：槽位还持有物理元组（供某些操作判断）。还有一个与 NOT NULL 校验有关的标志（`TTS_FLAG_OBEYS_NOT_NULL_CONSTRAINTS`）：它让 `MakeTupleTableSlot` 从 `TupleDesc` 里取 `firstNonGuaranteedAttr` 记录 `tts_first_nonguaranteed`，形变时跳过必然非空的列。

### 分配时的布局细节

`MakeTupleTableSlot` 的 `palloc0` 一趟分配了「slot 本体 + tts_values 数组 + tts_isnull 数组」：`tts_values` 紧接本体之后（按 `natts * sizeof(Datum)`），`tts_isnull` 在其后并按 8 字节对齐（`TYPEALIGN(8, ...)` 是因为它的初始化函数 `populate_isnull_array()` 一次填 8 个）。它把传入的 `flags` 先与 `~TTS_FLAGS_TRANSIENT` 相与（防止把「空」「自有元组」这类临时状态在创建时就固化），然后设置 `TTS_FLAG_EMPTY`（新槽位是空的）；若给了 `tupleDesc`，设 `TTS_FLAG_FIXED` 并 `PinTupleDesc`（增加描述符引用计数，防止它被释放），最后调 `tts_ops->init(slot)`。

## 机制是什么


执行器在计划节点之间传递的是 slot 指针而不是元组本身。一个 slot 同时携带五样东西：指向实现行为的 `tts_ops`、行描述 `tts_tupleDescriptor`、当前行的 `tts_values`/`tts_isnull` 数组，以及 `tts_tid`/`tts_tableOid` 两个身份字段。有了这层，「这行的数据住在别处」与「这行的数据归我」的区别由 slot 自己记账，上层不必知道。

slot 有四种内置形态，各自对应一种「行的存放位置 + 释放责任」：Virtual（只有 Datum/isnull 数组，数组即权威数据）、HeapTuple（palloc 出来的物理元组）、MinimalTuple（不含系统列的精简物理元组）、BufferHeapTuple（元组位于共享缓冲的页里，slot 持有该页的 pin）。四种形态由 `TTSOpsVirtual`、`TTSOpsHeapTuple`、`TTSOpsMinimalTuple`、`TTSOpsBufferHeapTuple` 四张 const 虚表区分，`tts_ops` 指针本身就是形态判别依据（`TTS_IS_VIRTUAL` 等宏按指针相等比较）。

两套「延迟」机制并存。其一是**取值延迟**：`tts_values`/`tts_isnull` 不是存行时填满，而是第一次访问某列时才从物理元组解形变，且是增量的——已解出的列不重解。其二是**物化延迟**：virtual slot 里的 pass-by-reference Datum 初始指向下游节点的存储或 per-tuple 上下文，只有当它必须独立存在时才把数据复制进 slot 自己的内存上下文。

本页只讲 slot 的表示与 slot 之间的所有权/释放语义。它**不负责**：一行是否对本事务可见（快照与 heap AM 的判断）、元组在页内的字节布局与行标识、buffer pin 如何取得与页如何被换出（缓冲池），以及执行期状态对象的分配与释放（`EState`/`ExprContext` 的生命周期另页）。

槽位的核心机制是「把所有权放在对象里」：同一行数据可以来自共享缓冲区（要 pin）、可以是我们自己分配的元组（要 free）、可以是节点临时算出来的值数组（不用释放）—— 上层不必知道是哪一种，只需调用 `tts_ops`。而 `tts_ops`（虚表）和 `tts_flags`（例如 `SHOULDFREE`）就是「谁拥有这份数据」的记录。再叠上两种延迟（列的懒物化、虚拟值延迟复制），这条数据流既避免了不必要的拷贝，也清晰地划定了「何时必须复制以免悬空」。

## 怎么实现的


1. **创建**。`MakeTupleTableSlot` 按 `tts_ops->base_slot_size` 加上两个按列数计算的数组，一次性 `palloc0` 出整块内存：`tts_values` 紧跟在 slot 本体之后，`tts_isnull` 再往后并按 `TYPEALIGN(8, ...)` 对齐（源码注释说明 `populate_isnull_array()` 一次处理 8 个元素）。传入的 `flags` 先与 `~TTS_FLAGS_TRANSIENT` 相与，调用方无法把「空」「自有元组」这类瞬时状态固化进 slot。新 slot 置 `TTS_FLAG_EMPTY`；给了 `tupleDesc` 就额外置 `TTS_FLAG_FIXED` 并 `PinTupleDesc` 增加一次引用。若 `TTS_FLAG_OBEYS_NOT_NULL_CONSTRAINTS` 打开，则把 `tupleDesc->firstNonGuaranteedAttr`（第一个可空列的下标）抄进 `tts_first_nonguaranteed`，供后续形变时跳过必然非空的列。最后调 `tts_ops->init(slot)` 让具体形态做自己的初始化。
2. **虚表**。`TupleTableSlotOps` 是纯虚表：`init`/`release`/`clear` 管生命周期，`getsomeattrs`/`getsysattr`/`is_current_xact_tuple` 管取值，`materialize` 管独立化，`copyslot` 管复制，`get_heap_tuple`/`get_minimal_tuple`/`copy_heap_tuple`/`copy_minimal_tuple` 管物理元组形态的导出。「不支持」的回调可以是 NULL——virtual slot 的 `get_heap_tuple` 为 NULL，buffer heap slot 的 `get_minimal_tuple` 为 NULL——调用方经 `ExecFetchSlotHeapTuple` 这类统一入口分派到 copy 版本并置 `shouldFree`。
3. **虚拟形态**。`tts_virtual_init` 是空实现：virtual slot 的额外字段只有 `data`，只在物化之后才用得上，初始化阶段不必动作。写入协议分三步：先 `ExecClearTuple` 把 slot 标记为空，直接把值写进 `tts_values`/`tts_isnull`，最后调 `ExecStoreVirtualTuple` 清掉 `TTS_FLAG_EMPTY` 并把 `tts_nvalid` 置为 `natts`。源码注释直说这样安排「avoids one round of data copying」。virtual slot 的 `getsomeattrs` 直接 `elog(ERROR)`——它的数组天生就是满的；`getsysattr` 与 `is_current_xact_tuple` 也各自报错，因为虚拟行既没有系统列也没有事务信息。
4. **自有元组形态**。`tts_heap_store_tuple` 在接元组时先做一次 `heap_datum_check`（源码注释：与其在每次复制和每次增量形变时都检查，不如在元组进入 slot 时校验一次），然后清空旧内容、挂上新元组、清 `tts_nvalid`、记 `tts_tid`，并按 `shouldFree` 决定是否置 `TTS_FLAG_SHOULDFREE`。`shouldFree` 为假时所有权留在下游节点的 slot 里，上层必须保证比下游更早放弃该元组，否则应自行 `heap_copytuple` 留一份副本。
5. **页内元组形态**。`tts_buffer_heap_store_tuple` 是这里最讲究的一处。页内元组本身不可 `pfree`，因此「自有元组」与「持有 buffer pin」互斥：`TTS_FLAG_SHOULDFREE` 置位时断言 slot 不再持有 buffer。pin 分两种模式：`transfer_pin` 为假（`ExecStoreBufferHeapTuple`）时 slot 自己 `IncrBufferRefCount` 一次；为真（`ExecStorePinnedBufferHeapTuple`）时把调用方的 pin 接管过来，调用方不得再释放。若新 buffer 与 slot 原先持有的 buffer 相同，源码刻意**不做** release/re-pin——注释说这在 seqscan 里是常见情形，重新拿一次 pin 是白费。真实调用方是 `src/backend/access/heap/heapam.c` 的 `heap_getnextslot`，它把 `&scan->rs_ctup` 与 `scan->rs_cbuf` 交给 slot。
6. **释放与物化**。`tts_buffer_heap_clear` 分两种情况：slot 已物化（元组是自有副本）则 `heap_freetuple` 并断言此时没有 buffer；否则若 buffer 有效则 `ReleaseBuffer`。`tts_buffer_heap_materialize` 反向做这件事：把元组复制进 slot 自己的内存上下文，释放 buffer pin，最后才置 `TTS_FLAG_SHOULDFREE`。源码注释解释了顺序：先释放 buffer 再置自有标志，是为了避免出现「slot 既自有元组又持有 buffer」的瞬时状态，从而不违反断言。virtual slot 的物化是另一条路：`tts_virtual_materialize` 先逐列计算总长度（expanded 对象会被 flatten 成自持数据），再一次 `MemoryContextAlloc` 分配整块，再逐列拷入并把 `tts_values` 改指向新空间。
7. **延迟取值**。`slot_getattr`/`slot_getsomeattrs` 只在 `attnum > slot->tts_nvalid` 时才调 `ops->getsomeattrs`。物理元组形态的 `getsomeattrs` 走 `slot_deform_heap_tuple`：它标了 `pg_always_inline`，把每次解形后的字节偏移记在 slot 自己的 `off` 字段里，于是第二次取列只从上次位置继续；元组列数不足时调 `slot_getmissingattrs` 按描述符里的缺省值补齐，请求列数超出描述符则报错。

实现上，`MakeTupleTableSlot` 一次性分配 slot 及其数组（`tts_values` 紧跟着、`tts_isnull` 对齐在后），`tts_ops->init` 只初始化形态特有的字段；`ExecClearTuple` 只是调 `tts_ops->release` 并置 EMPTY 标志。各个形态的 `*_store_tuple` 函数做「先清空旧内容、再挂上新内容、设 nvalid 为 0、记录 SHOULDFREE/缓冲区」的固定套路。懒物化由 `getsomeattrs` 实现（内部调 `slot_deform_heap_tuple`/相应函数），并在 `slot_getattr` 这类访问器里自动触发（它会检查 `attnum > tts_nvalid` 就先调 getsomeattrs）。

`slot_getattr` 是一个常被调用的内联访问器：先确保列号在范围内，再保证它已物化（调 ops 的 getsomeattrs 到该列），然后返回 `tts_values[attnum-1]` 与 `tts_isnull[attnum-1]`。表达式求值里的 `EEOP_*_VAR` 步骤最后就是调用这类访问器。

## 一次操作里数据怎么变


### 写入一个虚拟槽位

最快的路径是「直接把值填进数组」：节点先 `ExecClearTuple(slot)`（把槽位清空、从 EMPTY 里恢复可用状态，虚拟形态没有要释放的资源）；然后把各列的值写进 `slot->tts_values[i]` 与 `slot->tts_isnull[i]`；最后调 `ExecStoreVirtualTuple(slot)`：它清掉 `TTS_FLAG_EMPTY` 并把 `tts_nvalid` 设为 `natts`（即所有列都已有效）。这条三步协议省掉了「先构造 HeapTuple、再解包到 tts_values」的一轮拷贝。

### 存入一个堆元组

`ExecStoreHeapTuple(HeapTuple tuple, TupleTableSlot *slot, bool shouldFree)`（或对缓冲页中的元组用 `ExecStoreBufferHeapTuple`）：先 `ExecClearTuple(slot)` 清掉旧内容；对堆元组形态：`tts_heap_store_tuple` 做 `heap_datum_check`（一次校验，检查元组的 Datum 是否合法，免得每次复制/形变都查）；设 `tts_tuple = tuple`、`tts_nvalid = 0`（列未物化）、`tts_tid = tuple->t_self`；按 `shouldFree` 设置 `TTS_FLAG_SHOULDFREE`（若为真，slot 负责释放这个元组；若为假，元组的所有权还在别处）。接下来读列时（`ExecGetAttribute` 等）会调 ops 的 `getsomeattrs`：它调用 `slot_deform_heap_tuple` 一类的函数把前 n 列从元组解到 `tts_values`/`tts_isnull`，把 `tts_nvalid` 推到 n。

### 存入一个缓冲页中的元组：pin 的处理

`ExecStoreBufferHeapTuple(tuple, slot, buffer)`（或 `ExecStorePinnedBufferHeapTuple` 若调用方已经把 pin 拿在手里）：先 `ExecClearTuple`；`tts_buffer_heap_store_tuple`：
- 若 `transfer_pin == false`：slot 自己 `IncrBufferRefCount(buffer)`（为它自己持有一个 pin）；
- 若 `transfer_pin == true`：接管理论上属于调用者的 pin（调用方之后不能再 ReleaseBuffer 这个 buffer）；
- **优化**：若这个 slot 原先持有的 buffer 与新的 buffer 是同一个，就不做 release/re-pin（源码注释：在顺序扫描中这很常见，重新 pin 一次是白费功夫）；
- 设 `tts_buffer = buffer`、`tts_tuple = tuple`、`tts_off = OffsetNumberGetOffset(...)`（在页内的偏移）、`tts_nvalid = 0`；
- 因为页内元组不能 pfree，这里`SHOULDFREE` 与「持有 buffer」是互斥的（有断言）。

### 读列：懒物化各形态

- 虚拟槽位：`tts_values` 就是权威数据；`getsomeattrs` 会被调用吗？一般不会（`tts_nvalid == natts`）；它的 `getsomeattrs` 是 `elog(ERROR)`（不适用）。
- 堆元组 / 缓冲元组：`ExecGetAttribute` 等会保证取到「至少到第 attnum 列」；`slot_deform_heap_tuple` 从元组头（或页里的元组）解出每一列到 `tts_values`（对传引用类型，Datum 可以是指向缓冲区/元组内存的指针，不复制）。
- 最小元组：它没有系统列（事务信息），所以 `getsysattr` 对 xmin/xmax 等会报错/返回值；`getsomeattrs` 把数据列解出来。

### 物化（让值独立）

`ExecMaterializeSlot(slot)`：若槽位当前是虚拟形态，它的 Datum 可能指向别处（共享缓冲区、上游槽位、per-tuple 内存）。物化会把它变为「自有的、独立缓冲」：对所有传引用类型的 Datum 做一份副本（放到槽位自己的内存上下文里），并把槽位的内容变成那种「拥有自己数据」的形态（`tts_virtual_materialize`：虚拟槽位有自己的 `data` 区，复制后指向它）。对已经是物理形态（heap/minimal/buffer）的槽位，物化通常不需要做（数据已经在它拥有的内存或缓冲区里，而缓冲区被 pin 住）。需要物化的情形：要把一个值长期保留、跨行使用、或逃出当前 per-tuple 内存的生命周期。

### 取出物理元组

`ExecFetchSlotHeapTuple(slot, materialize, &shouldFree)`：若槽位形态有 `get_heap_tuple`（自有堆元组）可直接返回（视 materialize）；否则（虚拟/最小）用 `copy_heap_tuple` 复制一份并设 `shouldFree = true`。同理 `ExecFetchSlotMinimalTuple`。这让上层（如需要 HeapTuple 的代码）无需知道 slot 的形态。

### 清空与整表清理

`ExecClearTuple(slot)`：调用 `slot->tts_ops->release(slot)`（对 BufferHeapTuple 是 `ReleaseBuffer(tts_buffer)` 放 pin；对 HeapTuple 是若 SHOULDFREE 则 `heap_freetuple`；对 MinimalTuple 类似；Virtual 是 no-op），然后设 `TTS_FLAG_EMPTY`。注意 `release` **只是清内容**，不释放 slot 对象本身。`ExecResetTupleTable(tupleTable, shouldFree)`：对所有 slot 先 `ExecClearTuple`，再 `ReleaseTupleDesc`（放掉 slot 对 tuple descriptor 的引用），若 `shouldFree` 则 `pfree` slot 及其数组，最后释放列表 —— 这通常发生在整个执行结束时（`ExecutorEnd`）。

## 边界与常见误解


- 以为节点之间传的是元组数据：不 —— 传的是 `TupleTableSlot *`（一个可被覆写、可被共享的容器）；下一行数据会覆写同一个槽位。
- 以为每次取行都复制一份元组：不 —— 虚拟槽位是最常用、零拷贝的形态；只在需要「活得更久」时才物化/复制。
- 以为一个 slot 只有一种实现：它总有 `tts_ops` 指向四种形态之一（virtual、heap、minimal、buffer），不同形态「数据住哪、谁释放」不同。
- 以为 `ExecClearTuple` 就释放了 slot 对象：不 —— 它只清内容（放 pin、释放自有元组），slot 对象仍在 `TupleTable` 里可复用；释放对象是 `ExecResetTupleTable` 的 `shouldFree` 或别处。
- 以为缓冲元组槽位与自有元组一样是 pfree：不 —— 页内元组不可 pfree；`SHOULDFREE` 与「持有 buffer」互斥。清空时放的是 pin，不是 `pfree` 内存。
- 以为 pin 总是由 slot 自己拿：不 —— 有两种模式：`ExecStoreBufferHeapTuple` 由 slot 自己 `IncrBufferRefCount`；`ExecStorePinnedBufferHeapTuple` 接管调用者的 pin（调用者不得再释放）。
- 以为把虚拟槽位的 Datum 存下来以后还可以用：不一定 —— 这些 Datum 可能指向共享缓冲区（pin 一放就悬空）、上游的槽位（会被覆写）、或 per-tuple 内存（每行重置）—— 要长期保存就必须物化/复制。
- 以为 `getsomeattrs` 是「把整行一次解出来」：不 —— 它是按需的、增量的（只解到所需列号，已解的不重解）。
- 以为虚拟槽位能给出堆元组：不 —— `TTSOpsVirtual.get_heap_tuple` 为 NULL；`ExecFetchSlotHeapTuple` 会改为复制。
- 以为 `TupleTableSlotOps` 是每个槽位实例的动态对象：不 —— 它是 `const` 的静态函数表（`TTSOpsVirtual` 等），槽位只保存一个指针。

## 关键取舍


- **用虚表而不是标志位分派形态。** 源码事实：四种形态各有一张 `const TupleTableSlotOps`，`tts_ops` 指针同时充当形态标识。放弃「在每个取数点写 `if (slot->tts_flags & ...)`」的直白做法，换来新增 slot 形态不必改核心代码；代价是每次取列多一次间接调用、每个 slot 多一个指针，且调用方必须经 `slot->tts_ops->` 取值而不能直接摸 `tts_values`，否则会绕过 `getsomeattrs` 的延迟解形。
- **取值延迟 + 增量解形。** 源码事实：`tts_nvalid` 与各形态私有的 `off` 字段一起记录解形进度，`slot_deform_heap_tuple` 明确标为 `pg_always_inline` 以便让各形态的 `offp` 被优化掉。放弃「store 时一次解出所有列」的简单实现，换取只投影两列的查询不必解析整行；代价是每个 slot 多两个状态字段、取列路径上多一次比较，缺列场景还要走 `slot_getmissingattrs` 补值。
- **slot 持有 buffer pin 直到被清空，而不是取到元组就放 pin。** 源码事实：`tts_buffer_heap_clear` 负责 `ReleaseBuffer`，`tts_buffer_heap_store_tuple` 只在 buffer 变化时才重新 pin。放弃「取出元组立刻释放 pin」的写法（那会读到已被换出、已失效的页），代价是被 pin 的页在 slot 清空前不能被缓冲池换出，扫描期间会抬高换出压力；替代方案是每次扫描把元组拷出来再放 pin，等于每行多一次内存拷贝——这也是 `tts_buffer_heap_materialize` 只在明确要求独立化时才做的原因。
- **virtual slot 物化时先算总长再一次性分配。** 源码注释写明这样「good for cache hit ratio, but more importantly requires only memory allocation/deallocation」。放弃逐列单独分配的简单写法，换取一次分配一次释放；代价是要先把所有列的长度与对齐算一遍，并为 expanded 对象额外走一次 flatten。
- **materialize 之后必须先释放 buffer 才置自有标志。** 源码事实：`tts_buffer_heap_materialize` 的注释明确说明这一顺序是为避免「自有 slot 不持有 buffer」这条断言被瞬时状态违反，并承认「若 `ReleaseBuffer()` 报错，我们会泄漏拷贝出来的元组，但这似乎是无害的」。放弃「先置标志后释放」的直觉写法，换取断言始终成立；代价是承认了一条极小概率的泄漏路径。

- **传槽位而非传元组**：避免每一跳的复制；代价是「下一个 ExecProcNode 会覆写同一个槽位」，需要保留就得复制。
- **四种形态（虚表分派）**：每个节点可以使用对它最自然的存储（扫描用缓冲元组零拷贝、投影结果用虚拟、排序用最小元组）；代价是每种操作都要正确分派/处理形态（`tts_ops` 的兼容处理较多）。
- **懒物化（按列增量）**：只解需要的列、避免全行解包；代价是维护 `tts_nvalid` 与正确的 `getsomeattrs` 实现。
- **虚拟值的延迟复制 / materialize**：省去大部分 pass-by-reference 的复制；代价是「什么时候需要复制」成为正确性的关键（悬空风险）。
- **缓冲元组的 pin 在槽位里**：把 pin 的生命周期与行数据绑定（读取一行期间页不会被换出）；代价是 pin 管理要按两种模式（自己拿 / 接管）且释放必须经过 `ExecClearTuple`。
- **`SHOULDFREE` 与 `tts_ops` 的约定**：谁拥有内存由调用方与标志共同决定；代价是约定繁琐、出错会导致泄漏或悬空。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/execTuples.c` | `MakeTupleTableSlot` | 按 ops 的 `base_slot_size` 一次分配 slot 与两个数组，掩掉瞬时标志，置空/固定标志并 pin 描述符 |
| `src/backend/executor/execTuples.c` | `ExecStoreVirtualTuple` | 虚拟元组写入协议的收尾动作：清掉空标志并把 `tts_nvalid` 置满，省掉一轮数据拷贝 |
| `src/backend/executor/execTuples.c` | `tts_buffer_heap_store_tuple` | 页内元组入槽：管理 buffer pin 的取得与接管、同页免重 pin 的优化，并维持「自有元组」与「持有 pin」互斥 |
| `src/backend/executor/execTuples.c` | `tts_virtual_init` | virtual 形态的初始化钩子；空实现，因为 `data` 字段只在物化之后才被使用 |

- `src/backend/executor/execTuples.c`：`MakeTupleTableSlot`、`ExecClearTuple`、`ExecStoreHeapTuple`、`ExecStoreBufferHeapTuple`、`ExecStorePinnedBufferHeapTuple`、`ExecStoreMinimalTuple`、`ExecStoreVirtualTuple`、`ExecMaterializeSlot`、`ExecFetchSlotHeapTuple`、`ExecFetchSlotMinimalTuple`、`ExecCopySlot`、`ExecResetTupleTable`。
- `src/backend/executor/execTuples.c` 内的静态 ops 表：`TTSOpsVirtual`、`TTSOpsHeapTuple`、`TTSOpsMinimalTuple`、`TTSOpsBufferHeapTuple` 与其实现函数（`tts_virtual_*`、`tts_heap_*`、`tts_buffer_heap_*`、`tts_minimal_*`）。
- `src/include/executor/tuptable.h`：`TupleTableSlot`、`TupleTableSlotOps`、`TTS_IS_VIRTUAL` 等宏、`slot_getattr`/`slot_getsysattr` 等内联访问器。
- `src/backend/access/heap/heapam.c`：`heap_getnextslot`（把扫描的元组放进 slot 的调用方）。

## 与主核 / AI 的关系


主核当前没有等价的执行器行槽层：`engine/db/src/query/exec.h` 的 `QueryResult` 直接把结果行存成格式化的字符串数组加 NULL 位图，行在执行期即被物化。要注意概念同名不同层——主核 `engine/db/src/storage/page.h` 里的 slot 指「页内槽号」，与本页的执行器行槽不是一回事。若主核后续引入投影/表达式算子，可借鉴「形态变体 + ops 虚表 + 取值延迟」的分层，让行数据的存放位置与释放责任随形态变化，而不外泄到算子代码里。

槽位是一个「统一的数据容器 + 延迟」的优秀例子：同一行数据可以来自不同存储（共享缓冲区/自有内存/临时数组），用一个类型对象的函数表统一操作；同时用两种延迟（按需取值、按需复制）避免不必要的数据搬运。这对任何高性能数据处理系统的数据表示都有启发：**数据的「住在哪、谁拥有」与「怎么取」应当以对象/类型的方式管理**；而「什么时候必须复制」往往是由生命周期（临时内存何时释放）决定的，不能靠直觉。

## 参考


- [PostgreSQL 官方源码：TupleTableSlot 实现与各形态 ops](https://github.com/postgres/postgres/blob/master/src/backend/executor/execTuples.c) —— 支撑 slot 家族、延迟解形与 pin 归属的源码事实
- [PostgreSQL 官方源码：TupleTableSlot 与 TupleTableSlotOps 定义](https://github.com/postgres/postgres/blob/master/src/include/executor/tuptable.h) —— 支撑虚表回调集合、标志位语义与四种内置形态
- [PostgreSQL 官方源码：heap 扫描把页内元组存入 buffer slot](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam.c) —— 支撑 `ExecStoreBufferHeapTuple` 的真实调用方

- [PostgreSQL 源码：execTuples.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execTuples.c)
- [PostgreSQL 源码：tuptable.h](https://github.com/postgres/postgres/blob/master/src/include/executor/tuptable.h)
- [PostgreSQL 源码：execTuples.c（ops 表）](https://github.com/postgres/postgres/blob/master/src/backend/executor/execTuples.c)
- [PostgreSQL 文档：EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

