---
project: postgres
feature: memory-contexts
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/mmgr/mcxt.c
    symbols: [MemoryContextInit, MemoryContextAlloc, MemoryContextReset, palloc]
  - path: src/backend/utils/mmgr/aset.c
    symbols: [AllocSetContextCreateInternal, AllocSetAlloc]
---

# 内存上下文体系

<figure class="wiki-viz" data-viz="postgres-h01-memory-contexts" data-kind="flow-chart" data-title="内存上下文体系"></figure>

## 一句话职责


内存上下文把分配的生存期组织成可切换、可批量 reset/delete 的层级，并让 `palloc` 使用当前上下文完成请求。

讲 PostgreSQL 的内存上下文体系：MemoryContext 的树形所有权、palloc 的分配路径、AllocSet 的 block/freelist，以及 Reset/Delete 的区别。

## 先讲个场景


PostgreSQL 的后端进程里，几乎每一次分配都不是直接调用 `malloc`，而是调用 `palloc`。`palloc` 从「当前内存上下文」（`CurrentMemoryContext`）里分配一块内存。所谓内存上下文，就是一组按「生命周期」组织在一起的内存：例如一次查询有一个属于它的上下文，查询里创建的所有对象（计划状态、元组槽位、表达式状态、哈希表……）都从这里分配；查询结束，只要把这个上下文删掉，整片内存就一次性回收了。

这套机制叫 **MemoryContext 体系**。它的价值在错误路径上尤其明显：一条 SQL 执行到一半报错，中间可能已经分配了几百个对象；如果每个对象都要单独 `free`，错误处理路径很容易漏掉某个，导致内存泄漏。有了上下文，清理只需删除这棵树上的相应节点，不管中间分配了什么都会被一并回收。反过来，上下文只负责「内存」—— 文件描述符、buffer pin、锁这些非内存资源不会被它释放，必须由另外的机制（如资源所有者）管理。

本页就讲这套体系：`MemoryContext` 的结构与「当前上下文」，标准分配器 `AllocSet` 怎样用 block 与 freelist 分配，`palloc` 与 `MemoryContextAlloc` 的分派，以及 `Reset`/`Delete` 的区别。它不涉及具体业务对象该挂在哪个上下文（那是各模块自己的设计），也不涉及共享内存（那是另一套机制）。

## 数据结构长什么样



### `MemoryContext` 通用头与 `MemoryContextMethods`

每个上下文对象以 `MemoryContextData` 开头：`type`（节点类型）、`methods`（指向一张 `MemoryContextMethods` 函数表 —— `alloc`、`free_p`、`realloc`、`reset`、`delete`、`is_empty`、`get_chunk_context`、`get_chunk_space` 等）、`parent` 与 `firstchild`/`nextchild`/`prevchild`（父子兄弟链表，构成一棵树）、`name`（名称）、`ident`（标识符）、`reset_cbs`（重置回调列表）、`isReset`、`allowInCritSection` 以及记账字段（已分配字节数、总大小等）。`MemoryContextMethods` 让调用方通过统一接口操作不同的分配器实现：`AllocSet` 是标准实现，另有 `Bump`（极简单调递增）、`Slab`（固定大小对象）、`Generation`（按代回收）等。

### `AllocSet` 的内部：block 与 freelist

`AllocSet` 的私有数据包括：`blocks`（所有 block 的单链表）、`keeper`（当前保留的 block）、`freelist[ALLOCSET_NUM_FREELISTS]`（每个大小类别一个空闲 chunk 链表）、`freelist_initialized`、`allocChunkLimit`（chunk 大小上限）、`totalSpace`/`allocated`/`free`（记账）。一个 block 以 `AllocBlockData` 开头（有 `aset`、`next`/`prev`、`size`、`freeptr`、`endptr`），后面是连续的 chunk 区；每个 chunk 有一个 `AllocChunkData` 头（标记其所属 set 与大小类别）加用户数据。分配时，常规大小先查 freelist，没有就从当前 block 的 `freeptr` 向上「bump」切一块；block 不够就申请新 block。大请求（超过 `allocChunkLimit`）单独分配一个 block，不走 freelist。

### 重置回调

`MemoryContext` 的 `reset_cbs` 是一个回调列表：一些子系统在上下文里注册回调，当这个上下文被 reset（或 delete）时回调会被调用，用于清理那些**不是普通内存**、但与该上下文生命周期绑定的东西（比如释放某种缓存、解除注册）。`MemoryContextResetOnly` 会先按注册顺序的逆序运行这些回调，再调用分配器的 `reset`。这给上下文一个「除了内存之外，还有哪些东西要在重置时顺手处理」的挂载点。

### `MemoryContextData` 的真实布局与「字对齐」

`MemoryContextData` 是每个上下文对象最前面的公共部分（所有具体分配器的 context 结构都以它为第一个成员，从而可以用 `MemoryContext` 指针通用地操作）。除上面提到的 `type`、`methods`、`parent`、`firstchild`/`nextchild`/`prevchild`、`name`、`ident`、`reset_cbs`、`isReset`、`allowInCritSection` 之外，还有内存追踪相关的 `MemAllocSize` 等字段：它们记录这个上下文当前已分配多少字节、总大小多少。开启内存分配统计时，`AllocSet` 还会记录每个 block 的大小与已用空间以便准确汇报。上下文对象本身也是从父上下文分配出来的（`MemoryContextCreate` 用父的 allocator 分配自己的内存），因此「子 context 的生命周期不能超过父」—— 父被删除时整棵子树一起没了。

### `AllocSet` 的 chunk 头与大小类别

一个 chunk 的用户数据前面有 `AllocChunkData` 头：里面能拿到它所属的 set（`aset`）与它的大小类别（`size`，用 `AllocSetFreeIndex` 从请求大小算出）。大小类别对应 `freelist[]` 的一个槽：`ALLOCSET_NUM_FREELISTS` 个链表，从很小的 8 字节到 `allocChunkLimit`（默认上限与块大小相关，约 8KB），每级约 1.25 倍增长。请求小于等于 `allocChunkLimit` 时，先按大小算类别、查该 freelist 是否有空闲 chunk，有就直接用；没有就从当前 block 的 `freeptr` 处切出所需大小（bump）。请求超过 `allocChunkLimit` 时，分配一个正好够大的独立 block，`AllocChunkData` 里标记它不在 freelist 中。`pfree` 一个 chunk 时，若它属于可复用类别就挂回对应 freelist；大块或独立 block 则可能直接归还。

### 几种专门用途的分配器

除了最常用的 `AllocSet`，PostgreSQL 还提供几种更专门的分配器，它们同样实现 `MemoryContextMethods`：`Bump`（所有分配都只是把指针向前推，不支持单独释放，reset 时整块回到起点 —— 用于「只增不减」的短期内存，如排序的一趟临时数据）；`Slab`（专为固定大小的对象设计：按对象大小分池，分配/释放都是 O(1) 地从 freelist 取/还）；`Generation`（按「代」回收，适合生命周期可分层的小对象）。这些分配器与 `AllocSet` 共享同一套 `MemoryContext` 接口，因此调用者可以照常用 `palloc`，只是由上下文创建时选择的分配器决定实际行为。

## 机制是什么



`MemoryContext` 是分配器无关的接口对象，保存父子关系、实现方法表、名称、重置回调和记账状态；具体 allocator 通过方法表实现 alloc/reset/delete。`CurrentMemoryContext` 让调用代码可在局部切换分配归属，`palloc` 快速调用当前 context 的 `alloc` 方法。`AllocSet` 是标准分配实现，以多个 block 统筹较小 chunk，并对大请求采用独立 block 路径。

上下文负责内存块的所有权及批量生命周期，不负责 libc 对象或文件、buffer pin、锁等非内存资源的释放；这些须由其他机制管理。`MemoryContextReset` 保留命名 context 本身并重置其内容、删除后代 context；`MemoryContextDelete` 则连 context 节点与后代一并删除。reset 释放的是该 allocator 的可回收空间语义，并不保证每次都把保留 block 归还操作系统。

为什么用「上下文」而不是逐个 `malloc`/`free`？核心是**生命周期成批**：数据库里大多数内存对象的寿命都与其所属的某个阶段一致（一次事务、一条消息、一次查询、一行的表达式求值）。如果每个对象单独管理，分配点与释放点会分散在成百上千处代码里，错误路径尤其容易遗漏。上下文把「一批内存」打包成一个有父子的树节点：分配只是从当前节点里取块，回收则是删掉这个节点（连同后代）。这让释放变得 O(1) 于「一批」而不是 O(n) 于「对象数」。同时，通过 `MemoryContextSwitchTo` 临时切换当前上下文，调用一段公共代码时可以决定它分配出来的内存归谁所有 —— 例如同一段解析代码，为查询准备的放到查询上下文，为会话缓存的放到缓存上下文。

为什么用「上下文」而不是逐个 `malloc`/`free`？核心是**生命周期成批**：数据库里大多数内存对象的寿命都与其所属的某个阶段一致（一次事务、一条消息、一次查询、一行的表达式求值）。如果每个对象单独管理，分配点与释放点会分散在成百上千处代码里，错误路径尤其容易遗漏。上下文把「一批内存」打包成一个有父子的树节点：分配只是从当前节点里取块，回收则是删掉这个节点（连同后代）。这让释放变得 O(1) 于「一批」而不是 O(n) 于「对象数」。同时，通过 `MemoryContextSwitchTo` 临时切换当前上下文，调用一段公共代码时可以决定它分配出来的内存归谁所有 —— 例如同一段解析代码，为查询准备的放到查询上下文，为会话缓存的放到缓存上下文。

还有一点值得强调：**切换当前上下文**是让公共代码适配不同生命周期的关键手段。调用者先 `old = MemoryContextSwitchTo(ctx)`，调用一段（可能是通用的、不知道调用场景的）函数，最后 `MemoryContextSwitchTo(old)` 恢复。这段函数里所有的 `palloc` 都会落进 `ctx`；它不需要知道自己分配的内存最终由谁回收，调用者通过「选哪个上下文」来安排寿命。Go 语言里 `context` 不是这个意思，PostgreSQL 的 `MemoryContext` 更接近于「arena/区域分配器」的概念。

## 怎么实现的




1. `MemoryContextInit` 创建 `TopMemoryContext` 并设为初始 `CurrentMemoryContext`，再创建供错误报告使用的 `ErrorContext`；后续 context 通过 `MemoryContextCreate` 初始化通用头并链接到父节点的 child list。
2. `AllocSetContextCreateInternal` 校验 block 参数，优先复用相同尺寸类别的 reset context freelist；否则通过 malloc 建立 keeper block，再初始化 AllocSet 私有状态与方法表。
3. `palloc` 读取 `CurrentMemoryContext`，校验 context 与 critical section 限制，将 `isReset` 清除后调 `context->methods->alloc`。显式 `MemoryContextAlloc` 则以传入 context 做相同分派。
4. `AllocSetAlloc` 对超过 chunk 限制的大请求走独立 block；常规请求按 size class 查 freelist，或从当前 block bump 分配。空间不足时申请新 block，并更新 chunk/header 与记账信息。
5. `MemoryContextReset` 先删除所有后代，再调用 `MemoryContextResetOnly`；后者先按注册顺序逆序运行 reset callbacks，再调用 allocator 的 reset。AllocSetReset 清空 free lists、释放非 keeper blocks、重用 keeper block，降低重复短期分配的 malloc churn。
6. `MemoryContextDelete` 迭代式从叶节点向根删除，以免递归清理在错误处理期间触发栈深问题；每个 context 执行回调、allocator 删除并从父子树摘除。内存分配失败进入统一 OOM 错误路径，若设置 NO_OOM 则 allocator 可返回 NULL。

实现上，`MemoryContextMethods` 这层虚函数表把「接口」与「分配器」解耦：`palloc` 只是调 `CurrentMemoryContext->methods->alloc`，不同上下文可以用不同的分配策略（`AllocSet` 通用、`Bump` 极快、`Slab` 用于固定大小对象等）。`AllocSet` 自己的设计则是典型的内存池：按大小类别划分 freelist 避免频繁向系统要内存，从当前 block 的 freeptr 递增分配（bump）避免每次查找空闲块，大块单独走一个 block 避免污染小对象池，reset 时保留 keeper block 以免下次又向 malloc 要。`MemoryContextDelete` 用迭代而非递归从叶向根删除，是为了避免上下文树很深时递归导致栈溢出（错误处理期间尤其不能出问题）。`palloc` 里还有对临界区（critical section）的检查：在临界区内默认不允许可能失败并抛错的分配。

实现上，`MemoryContextMethods` 这层虚函数表把「接口」与「分配器」解耦：`palloc` 只是调 `CurrentMemoryContext->methods->alloc`，不同上下文可以用不同的分配策略（`AllocSet` 通用、`Bump` 极快、`Slab` 用于固定大小对象等）。`AllocSet` 自己的设计则是典型的内存池：按大小类别划分 freelist 避免频繁向系统要内存，从当前 block 的 freeptr 递增分配（bump）避免每次查找空闲块，大块单独走一个 block 避免污染小对象池，reset 时保留 keeper block 以免下次又向 malloc 要。`MemoryContextDelete` 用迭代而非递归从叶向根删除，是为了避免上下文树很深时递归导致栈溢出（错误处理期间尤其不能出问题）。`palloc` 里还有对临界区（critical section）的检查：在临界区内默认不允许可能失败并抛错的分配。

`AllocSetContextCreateInternal` 的启动过程也值得一提：它会先尝试从「相同尺寸类别的、刚被重置过的上下文」的 freelist 里复用一个现成的 context 结构（避免频繁新建/删除上下文的开销），否则才通过 `malloc` 建一个 keeper block 并在其中初始化 `AllocSet` 私有数据与方法表。每个新上下文都会挂到父节点的 child list 上。创建时还要校验 block 大小参数（`minContextSize`、`initBlockSize`、`maxBlockSize`）的合法性与对齐。`palloc` 本身是一个被广泛使用的宏/内联函数，它先读取 `CurrentMemoryContext`，检查 `isReset` 并清除之，再检查临界区约束，最后走 `methods->alloc` —— 这条路径被设计得尽可能短，因为整个后端都在频繁调用它。

还有一套「内存使用统计」路径：当启用 `MEMORY_CONTEXT_CHECKING` 或内存统计时，`AllocSet` 会记录每个块/每个 chunk 的额外开销，`MemoryContextMemAllocated` 能报告每个上下文已分配的字节数（`EXPLAIN (ANALYZE, MEMORY)` 里显示的节点内存就依赖这些计数）。这些计数在正常构建下可能被裁剪掉，但理解它们有助于解释「为什么上下文能用来做内存限额的计算」。

## 一次操作里数据怎么变


看一次简单查询里内存的「出生」与「死亡」。

查询开始时，`PortalRun` 或执行器入口会创建一个 per-query 的内存上下文（`es_query_cxt`，执行器里的 `CreateExecutorState` 会以当前上下文为父建它）。之后，`ExecutorStart` 初始化计划状态树、分配 `TupleTableSlot`、建立 `ExprContext` 及其 per-tuple 上下文、创建排序状态与哈希表……这些分配都发生在 `CurrentMemoryContext` 指向这个查询上下文（或其子上下文）的时候，于是所有内存都挂在这棵子树下。执行过程中，每处理一行会重置 per-tuple 上下文（`ResetExprContext`）—— 那是一个子上下文，重置它只是把这一行的临时数据释放，不影响查询级的状态。

查询结束时，`ExecutorEnd` 和 `FreeExecutorState` 最终调用 `MemoryContextDelete(es_query_cxt)`。删除是迭代式的：它从叶节点向根遍历这棵子树，对每个节点先跑 reset 回调、再调用其分配器的 `delete`（对 `AllocSet` 而言是释放所有 block，包括 keeper），然后把节点从父子链上摘除。整个查询期间分配的槽位、表达式状态、哈希表、临时缓冲，就此一次回收，无需逐个 `pfree`。如果在执行中途发生错误，PostgreSQL 的错误处理会用长跳转回到事务处理循环；事务清理会删除相关的上下文（包括这个查询上下文），所以错误路径同样不会泄漏这些内存。

再来看一个更细的变化：在一个查询内部，`ResetExprContext` 会重置 `ExprContext` 的 per-tuple 内存上下文。每处理一行，表达式求值过程中分配的任何临时内存（函数返回的字符串、中间数组等）都进入这个 per-tuple 上下文；一行处理完，`ResetExprContext` 就把它重置 —— 也就是删掉它的后代、跑回调、清空 freelist、保留 keeper block。下一行又从同一片空间重新分配。这样，即使一条查询处理一亿行、每行都分配几 KB 的临时数据，内存也不会随之增长：它在同一个上下文里被反复重置复用。这正是「按生命周期分组」的最直接收益。

## 边界与常见误解


- **误解：`MemoryContextReset` 会把内存还给操作系统。** 不会保证。`AllocSetReset` 会保留 keeper block 供下次复用，只释放非 keeper 的 block 并清空 freelist。它的语义是「把这片内存的已用空间回收」，而不是「把内存还给系统」。
- **误解：`palloc` 的内存需要逐个 `pfree`。** 通常不需要，也不推荐：绝大多数内存的生命周期跟随其上下文，一次 reset/delete 就回收了。`pfree` 只在想提前归还给 freelist 复用、或要释放不再需要的大块时才用。
- **误解：删除上下文能清理所有资源。** 它只清理内存。buffer pin、锁、文件描述符、共享内存段等非内存资源必须由专门的机制（如资源所有者、锁管理）显式释放。
- **误解：在 critical section 里可以随意 `palloc`。** 默认不允许：分配可能失败并抛错，而在临界区（不能出错的地方）里抛错是危险的。只有 `ErrorContext` 等 `allowInCritSection` 的上下文例外。
- **边界**：本页讲 `MemoryContext` 的接口与 `AllocSet` 的实现。业务对象该挂在哪个上下文（例如执行器把查询级数据放进 `es_query_cxt`）是各模块自己的设计；共享内存（DSM、缓冲池）的分配则是另一套体系。
- **误解：`MemoryContextReset` 与 `MemoryContextDelete` 的区别只在于性能。** 二者语义不同：Reset 保留 context 节点（名字、父关系、回调），只是清空其内容并删掉所有后代；Delete 则把节点本身与后代一起删掉，之后该指针失效。

## 关键取舍

- **源码事实：**AllocSet 将小请求分入按大小类别复用的 chunk/free list，block 空间采用 bump 分配；较大请求走独立 block，reset 时保留 keeper block。**架构推论：**以小块内部碎片与保留少量内存为代价，避免每次分配都向系统 allocator 请求内存；完全逐次 malloc/free 更能即时归还内存，但会增加调用开销及碎片风险。
- **源码事实：**context tree 使 reset 可删除所有后代 context，而 reset 本身保留 context 节点；delete 迭代式自叶向上执行。**架构推论：**调用方可复用同一工作区管理对象并通过树界定依赖生命周期；如果每个对象独立释放，就要显式维护大量释放点，错误路径容易漏清理。
- **源码事实：**`palloc` 直调当前 context 方法以降低通用包装开销，且默认不允许 critical section 中可能失败的分配；ErrorContext 被特别允许。**架构推论：**保留快速路径与错误报告的最低可用内存，代价是调用者必须提前安排临界区所需空间，不能把一般分配当作无风险操作。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/mmgr/mcxt.c` | `MemoryContextInit` | 建立顶层与错误处理 context，并设置初始当前 context。 |
| `src/backend/utils/mmgr/mcxt.c` | `MemoryContextAlloc` | 按指定 context 的 allocator 方法分配内存。 |
| `src/backend/utils/mmgr/mcxt.c` | `MemoryContextReset` | 删除后代并重置当前 context 的分配内容。 |
| `src/backend/utils/mmgr/mcxt.c` | `palloc` | 走 `CurrentMemoryContext` 的轻量分配入口。 |
| `src/backend/utils/mmgr/aset.c` | `AllocSetContextCreateInternal` | 创建或复用标准 AllocSet context 与初始 block。 |
| `src/backend/utils/mmgr/aset.c` | `AllocSetAlloc` | 以 freelist、当前 block 或独立大块满足请求。 |

- `src/backend/utils/mmgr/mcxt.c`：`MemoryContextInit`、`MemoryContextCreate`、`MemoryContextAlloc`、`MemoryContextReset`、`MemoryContextResetOnly`、`MemoryContextDelete`、`MemoryContextSwitchTo`、`palloc`（宏/内联）。
- `src/backend/utils/mmgr/aset.c`：`AllocSetContextCreateInternal`、`AllocSetAlloc`、`AllocSetFree`、`AllocSetRealloc`、`AllocSetReset`、`AllocSetDelete`。
- `src/include/utils/memutils.h` 与 `src/include/nodes/memnodes.h`：`MemoryContext`、`MemoryContextData`、`MemoryContextMethods` 的定义。

- `src/backend/utils/mmgr/mcxt.c`：`MemoryContextInit`、`MemoryContextCreate`、`MemoryContextAlloc`、`MemoryContextReset`、`MemoryContextResetOnly`、`MemoryContextDelete`、`MemoryContextSwitchTo`、`palloc`（宏/内联）。
- `src/backend/utils/mmgr/aset.c`：`AllocSetContextCreateInternal`、`AllocSetAlloc`、`AllocSetFree`、`AllocSetRealloc`、`AllocSetReset`、`AllocSetDelete`。
- `src/include/utils/memutils.h` 与 `src/include/nodes/memnodes.h`：`MemoryContext`、`MemoryContextData`、`MemoryContextMethods` 的定义。

- `src/include/nodes/memorycontext.h` 或 `src/include/utils/memutils.h`：`MemoryContext` 方法的宏与内联包装（不同版本位置略有差异）。
- `src/backend/utils/mmgr/memdebug.c`：`MemoryContextMemAllocated` 等统计/调试辅助。

## 参考



- [PostgreSQL 文档：内存上下文统计](https://www.postgresql.org/docs/current/monitoring-stats.html) —— 介绍观察内存上下文统计信息的接口。
- [PostgreSQL 官方源码：MemoryContext 核心](https://github.com/postgres/postgres/blob/master/src/backend/utils/mmgr/mcxt.c) —— 对照 context 树、reset/delete 和 palloc 分派。

- [PostgreSQL 源码：mcxt.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/mmgr/mcxt.c)
- [PostgreSQL 源码：aset.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/mmgr/aset.c)
- [PostgreSQL 文档：资源消耗](https://www.postgresql.org/docs/current/kernel-resources.html)

- [PostgreSQL 源码：mcxt.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/mmgr/mcxt.c)
- [PostgreSQL 源码：aset.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/mmgr/aset.c)
- [PostgreSQL 源码：memutils.h](https://github.com/postgres/postgres/blob/master/src/include/utils/memutils.h)

## 与主核 / AI 的关系


暂无直接对应。可借鉴主核短生命周期对象按上下文批量回收的边界；allocator 具体策略及错误期语义应由主核自身内存模型决定。

内存上下文是 PostgreSQL 内存管理的基石，几乎所有模块（缓存、解析、规划、执行、WAL、复制）都依赖它来管理生命周期。它也是「用所有权而非逐对象释放来简化错误处理」的经典设计。对自研内核的启发是：当你的对象有清晰的阶段寿命（连接、事务、语句、一行）时，用 arena/上下文式的批量回收往往比逐个 free 更安全也更快；但也要记住它不管非内存资源，pin 与锁仍要单独跟踪。

