---
project: postgres
feature: lazy-vacuum-and-pruning
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/vacuumlazy.c
    symbols: [heap_vacuum_rel, lazy_scan_heap]
  - path: src/backend/access/heap/pruneheap.c
    symbols: [heap_page_prune_opt, heap_page_prune_and_freeze]
---

# Lazy VACUUM 与页内剪枝

<figure class="wiki-viz" data-viz="postgres-c02-lazy-vacuum-and-pruning" data-kind="flow-chart" data-title="Lazy VACUUM 与机会式页内剪枝"></figure>

## 一句话职责


Lazy VACUUM 分批扫描堆页并回收可安全处理的死版本，页内剪枝则在访问或维护时机整理单页中的 HOT 链和空间。

`heap_vacuum_rel` / `lazy_scan_heap` 执行一次关系的清理扫描；`heap_page_prune_opt` 是普通访问路径上的机会式剪枝入口；两者最终都调 `heap_page_prune_and_freeze`，它负责一页内行指针的重排、死行标记与冻结。

## 先讲个场景

在 MVCC 里，一行的旧版本不会因为被更新或删除就立刻消失 —— 只要还有某个快照可能需要看到它，它就必须留在页上。等所有可能看到它的快照都没了，它才真正变成「死」的，它的空间才可以被重新利用。问题是，什么时候去回收这些空间？
有两种时机。第一种是**顺手清理**：一次普通的顺序扫描在某一页上取行时，如果发现这一页里有可以丢掉的版本、而且这一页看起来快满了，就趁现在把它清一清。这不需要任何后台进程，代价是普通查询偶尔多做一点工作。第二种是**VACUUM**：一个专门的维护命令，按整张关系逐页扫描，把死行的空间回收、把死索引项删掉、顺便把老的事务号冻结掉、更新可见性图与空闲空间映射、可能还会截断文件的尾部。
这两个时机做的事在页的层面是同一件：重新排列行指针，把指向死版本的行指针标成死或未用，必要时把若干新行合并成重定向指针以维持 HOT 链，还要决定哪些行能标成「对所有事务都可见」或「已冻结」。所以源码把页的清理与冻结统一到一个例程里，机会式剪枝与 VACUUM 只是以不同的参数、不同的锁等待策略去调它。这一页讲这两条路径各自的触发条件、锁的处理方式、VACUUM 的状态机与批处理节奏，以及那个统一例程先规划后应用的内部结构。可见性图位的具体含义、MVCC 快照算法本身、索引内部结构都不在本页展开。

## 数据结构长什么样

### `LVRelState`：一次 VACUUM 的全部上下文

`heap_vacuum_rel` 先把要用的东西收拢到一个大结构里。它包含：被处理的关系与打开的各索引；各种截断点 —— `OldestXmin`、冻结相关的 `FreezeLimit`、多事务的截断、以及「这页上是否有对所有事务都可见的行」所用的全局可见性测试状态；本次是不是 aggressive（必须推进关系的 `relfrozenxid`）、是否要更新可见性图、是否允许跳过页；死项的容器（一个 `TidStore`）与它的内存预算；扫描范围（起始块、块数）；累计的计数 —— 删掉的元组数、冻结的页数与元组数、新设的可见性图位数、截断的页数；以及并行 vacuum 时用的共享状态。扫描前先取定截断点、后开始扫描，这个顺序是有意的：确保「扫描开始时仍然活跃的事务」不会被漏算到冻结判断之外。

### `PruneFreezeParams` 与 `PruneFreezeResult`

统一例程的输入结构 `PruneFreezeParams` 有：`Relation relation`、`Buffer buffer`、`Buffer vmbuffer`（当前块的可见性图页，已 pin）、`PruneReason reason`（谁发起的）、`GlobalVisState *vistest`、`VacuumCutoffs *cutoffs`（VACUUM 时用 VACUUM 的截断点；机会式剪枝时为 NULL，意味着按全局可见性判断）、`uint8 options`（如允许快速路径、是否设置可见性图位）、以及 VACUUM 时用于上报冻结进度的回调。输出结构 `PruneFreezeResult` 包含：这次删掉了多少行、冻结了多少行、新标了多少可见性图位，以及被截断的偏移。

### 页内的工作数组

处理一页时需要一个地方暂存判断结果。源码在栈上（或调用方的结构里）准备了几组按偏移索引的数组：`redirected[]`（重定向对，每对两个偏移）、`nowdead[]`（将变成死行指针的偏移）、`nowunused[]`（可直接变成未用死空间的偏移）、`frozen[]`（要冻结的行及其新标记）；以及 HOT 链分析用的 `root_items[]`（重定向指针与普通非 HOT 元组的偏移，它们可以是独立项，也可以是链的首项）、`heaponly_items[]`（只能随链一起删除的堆内元组）、`processed[]`（某个偏移是否已处理过）、`htsv[]`（该偏移上行的可见性结论，用有符号字节存以便用负值表示「没算过」）。还有一个重定向的目标集合 `redirected_target` 之类的暂存，用于在合并已死的重定向对之前去重。这些数组的上界都是 `MaxHeapTuplesPerPage` 或它的两倍，不需要动态分配。

### `TidStore` 与死项缓冲

VACUUM 不会把所有死行的 TID 一直留在内存里：它用一个 `TidStore`（按块号组织的一棵基数树，见 c09）收集「哪些块的哪些偏移还需要删索引项」，并监控它的内存占用。超过预算就触发一次 `lazy_vacuum`：先让所有索引删掉这批索引项，再回堆页把死行指针变成未用空间，然后清空容器继续扫。这样内存用量有上限，代价是在一张死行很多的表上要多次切换。

### 可见性图的页缓冲与读流

VACUUM 每处理一个块都要 pin 一下该块对应的可见性图页。另外它用一条 maintenance 读流按块号顺序预取未来的页（见 A 组的读流），在 failsafe 时会把读流的缓冲策略清掉，此后不再自限于原来的环形缓冲。

## 机制是什么


`heap_vacuum_rel` 初始化 `LVRelState`：收集关系与索引、冻结及可见性判定 cutoff、页数、死项存储和并行 vacuum 状态，然后调用 `lazy_scan_heap`。首次扫描按页检查元组，按需要回收或冻结，并收集仍需索引清理的 dead TID；当死项缓冲逼近上限时，先做一轮索引批量删除和堆页后处理，再继续扫描。扫描结束后再清理剩余 dead TID、更新 FSM，并完成索引 cleanup。

`heap_page_prune_opt` 是堆访问中的机会式入口：只在非 recovery、页上 `pd_prune_xid` 表明可能有可处理版本，且全局可见性测试允许回收、页空间触发启发式条件时尝试。它先 pin VM 页，再尝试非等待的 cleanup lock；竞争失败就放弃本次剪枝，不阻塞持有者。此页解释扫描/剪枝的触发、锁与流程，不讲 VM 位的具体存储表示或 MVCC 算法。

整个机制可以看成三层：**触发层**决定什么时候去清理（机会式入口的几道筛选、VACUUM 的扫描与跳过），**决策层**决定这一页上每个行指针应该变成什么（`heap_page_prune_and_freeze` 的规划），**应用层**把决定写进页并在同一个 WAL 记录里记下来（执行与冻结）。这种分层使得决策（复杂、可能出错）不发生在不可中断的临界区里，而应用（简单、不可出错）发生在临界区内，保证了 WAL 所记录的状态变化与页上的真实状态完全对应。

## 怎么实现的



1. `heap_vacuum_rel` 创建并填充 `LVRelState`，打开索引，按 vacuum 参数决定 index vacuum/cleanup、截断和 failsafe 行为；先取 `OldestXmin` 等 cutoff 与全局可见性测试状态，再确定 rel 扫描范围，确保后续冻结 XID 统计不会漏掉扫描范围内旧事务。
2. `lazy_scan_heap` 建立 maintenance read stream。回调根据 vacuum 模式、VM 状态及阈值选择可跳过页或必须访问页；遇 wraparound failsafe 时会清掉 read stream 的 buffer strategy，之后不再限制于原策略。
3. 每取一页，VACUUM pin 对应 VM 页，尝试 `ConditionalLockBufferForCleanup`。成功时可完整执行 `lazy_scan_prune`；失败时降级到共享锁下的 `lazy_scan_noprune`，仅收集可安全统计的内容。若 aggressive vacuum 因 XID/MXID 推进要求不能降级完成，则释放共享锁并等待 cleanup lock，再完整处理。失败/新页等分支会释放 page pin/锁并按需要更新统计。
4. 完整处理把 dead TID 累积到受内存预算控制的 `TidStore`。达到预算即暂停 heap 首轮扫描，先执行 `lazy_vacuum`：索引 AM 批量删除对应索引项，再对堆页执行回收；结束后继续扫描。这样不要求把全表死 TID 一次性放入内存。
5. `heap_page_prune_opt` 先用 `PageGetPruneXid` 与 `GlobalVisTest` 快速排除不可能剪枝页；空间阈值使用无锁页读作为启发式。满足条件后 pin VM 页，并用条件 cleanup lock；拿锁后重新检查空间，避免按陈旧估计执行。持锁时填充 `PruneFreezeParams`，以 `PRUNE_ON_ACCESS` 原因调用统一处理例程。
6. `heap_page_prune_and_freeze` 在 buffer cleanup lock 与所需 VM pin 下先规划状态变化，再进入 critical section 应用 line pointer 改动、冻结和必要的 VM/page 标记，并将堆页与 VM 变化纳入相应 WAL 记录。它计算新 prune horizon 并返回回收计数；机会式剪枝结束后释放锁，只有 newly-all-visible 等确需场景才更新 FSM。

关于 VACUUM 与可见性图的交互：扫描开始前会根据关系与参数决定要不要更新可见性图，以及是否允许按可见性图跳过页。跳过是安全的，因为一张页在可见性图里被标为「所有行对所有事务可见」意味着其中没有还能被任何快照看到的死版本，也没有需要冻结的行。而设置位必须在清理锁下与剪枝一起完成，否则可能出现「把页标成全可见，但实际上还有别人刚插入的行」这样的竞态。

另外，VACUUM 统计的每项计数都要与它实际做的事一致：例如「删掉了多少行」不仅包括这次剪枝中转成未用的行，还要包括此前剪枝已经标为死、现在被 `lazy_vacuum_heap_rel` 回收的那些行 —— 它们由 `LP_DEAD` 转成 `LP_UNUSED` 时会计入。这也是为什么机会式剪枝上报「回收」数时要减掉新标死的部分，以免与 VACUUM 将来的统计重复。

关于锁的细节值得再说明一点。`ConditionalLockBufferForCleanup` 与普通的排他锁不同：它除了要求没有人持有该缓冲的排他锁，还要求这个缓冲没有被任何其他进程 pin 住 —— 也就是引用计数只剩调用者自己这一份。原因是剪枝可能要截掉页尾的行指针、移动行指针，而别人如果正拿着一个指向某行的指针（比如正在取这一行），这些操作就会让那个指针失效。VACUUM 因此也会遇到「拿不到清理锁」的情形，它选择降级而不是强等，除了 aggressive 模式必须完成的情形。

还有一个是页头字段 `pd_prune_xid` 的使用方式。它并不是「这页上有死行」的精确标志，而是一个足够保守的提示：当这一页有一次更新没找到空间、或者有删除、或者有新插入的行可能立刻对所有事务可见时，它会被设成相关的事务号。清理路径只把它当作「可能值得检查」的门槛：如果连这个事务号都已经对所有快照不可见了，那页上真正需要处理的东西一定已经就绪；如果它还可见，现在去清理也不会有收获。

最后是 VACUUM 在没有索引时的处理：`lazy_vacuum_heap_rel` 可以直接把死行指针回收而不必先删索引项；有索引时则必须先让每个索引把指向这些 TID 的项删掉，否则索引里会留下指向已变成未用空间的指针。

## 一次操作里数据怎么变

### 机会式剪枝：从一次扫描到页被清理

场景是某个后端在顺序扫描时取到了某一页。它调 `heap_page_prune_opt(relation, buffer, &vmbuffer, rel_read_only)`。第一步检查是否在恢复中 —— 是就返回，因为恢复期间不能写 WAL，而且主库马上也会清理。第二步读页头的 `pd_prune_xid`：无效就返回。这个字段在页上存在「可能变死的版本」或「有新插入的行可能对所有事务可见」时会被设成一个事务号；没有它就没有任何清理或设置可见性图的机会。第三步 `GlobalVisTestFor(relation)` 拿到这个关系的全局可见性测试状态，问「`prune_xid` 这个事务是否对任何快照都不可见了」；还不可见就返回。

第四步是空间启发式：算出这一页应保留的最小空闲空间 —— 关系的填充因子对应的目标值，且不低于页大小的十分之一。然后判断：页是否已满，或者剩余空间是否已经低于这个最小值。这个判断是在没有锁的情况下读的，注释承认最坏情况可能读错，但认为「省掉一次拿锁比偶尔估计错更重要」。两个条件都不满足就返回。

如果看起来值得清理：先 `visibilitymap_pin` 把这一页对应的可见性图页 pin 到 `vmbuffer` 里（注释说这偶尔会在竞争时白 pin 一下，但同一张可见性图页覆盖很多堆页，通常不浪费），然后 `ConditionalLockBufferForCleanup(buffer)`。这个函数要求排他锁且缓冲的引用计数为一（没有别的 pin）—— 因为要重排行指针，不能有别人正在用。拿不到就返回。拿到之后重新读页检查同样的空间条件，通过后才构造参数：`reason = PRUNE_ON_ACCESS`，`cutoffs = NULL`，`vistest` 传刚才拿到的状态，只读关系时再加 `HEAP_PAGE_PRUNE_SET_VM`，统一带上 `HEAP_PAGE_PRUNE_ALLOW_FAST_PATH`。调 `heap_page_prune_and_freeze(&params, &presult, …)`。结束后按返回值更新统计：删除的行数减去新标成死行的项数就是真正记为「回收」的数量（新标死行的项还要留给 VACUUM 清索引）。最后在锁定期间释放缓冲锁，并且只在确有需要时更新空闲空间映射。

### 统一例程：先规划，后应用

`heap_page_prune_and_freeze` 在缓冲区清理锁与所需的可见性图 pin 都已持有的前提下运行。它先处理 HOT 链：把所有行指针分成「根项」与「仅堆内项」，根项包括重定向指针与普通（非 HOT）元组，仅堆内项是只能作为链的一部分被删除的堆内元组。然后按链逐个分析 —— 对每个行指针恰好计算一次可见性并缓存进 `htsv[]`，因为重复计算可能因为提交状态的并发变化而得出不同结论；随后决定链上哪些行还能去掉、哪些重定向指针已经失效可以合并、哪些行可以冻结。规划的结果是三个数组（重定向、变死、可立即变未用）和一份冻结计划。

规划完之后才进入临界区。`heap_page_prune_execute` 按数组改写行指针：重定向指针改成指向新的目标，死行指针标记为 `LP_DEAD`，可立即回收的标记为 `LP_UNUSED`，并调整页头部的下界与空闲空间统计；冻结则写到行头与页上，并把页标记为「所有可见」「所有冻结」以对应地设置可见性图位。所有对页的改动都在这一段不可中断的区域内完成，并且被包在相应的 WAL 记录里（堆页的改动与可见性图的改动可以合并进同一条记录）。函数返回规划计数与新的清理视界，机会式剪枝随后放锁；只有确实新变成全可见等情形才去更新空闲空间映射。

### VACUUM：三遍结构与批处理

`heap_vacuum_rel` 是入口。它打开关系和各索引，决定这次是否做索引清理（vacuum 参数允许跳过）、是否截断、failsafe 怎么处理；取好截断点与全局可见性测试状态；确定扫描范围（可以是整表，也可以是分区的某一段）；然后调 `lazy_scan_heap`。

`lazy_scan_heap` 建立 maintenance 读流，然后按「读流给出下一块」的循环推进。取下一块时回调可以根据 vacuum 的模式、可见性图的状态与阈值决定跳过某些块（例如全可见且全冻结的页），也可以要求必须访问。对每一块，先 pin 可见性图页，再尝试 `ConditionalLockBufferForCleanup`。成功就调 `lazy_scan_prune`：在这个块上做完整的剪枝与冻结，把死行 TID 收集进 `TidStore`，并累计统计。失败则调 `lazy_scan_noprune`：只在共享锁下做那些不需要排他锁的事（统计、更新可见性图信息之类）。凡是 aggressive 模式且因为推进冻结的要求而不能降级的，流程会释放共享锁、转为等待清理锁，拿到后再完整处理。每次收集后检查 `TidStore` 的内存占用，超过预算就暂停扫描，调 `lazy_vacuum`：它先 `lazy_vacuum_all_indexes` 让每个索引把这一批 TID 的索引项删除（各索引方法自己决定怎么批量删），再 `lazy_vacuum_heap_rel` 回到堆页把 `LP_DEAD` 的行指针回收成可用的空闲空间，然后清空容器继续扫描。

扫描结束后，还有一批残留的死 TID，同样经 `lazy_vacuum` 清掉；然后 `lazy_cleanup_all_indexes` 收尾索引清理；更新空闲空间映射，决定是否截断尾部，最后更新关系目录里的冻结事务号、可见性图映射的上界等元数据。

## 边界与常见误解

- 以为机会式剪枝会阻塞等待：不会。它用条件清理锁，拿不到直接返回，下一次扫描还有机会。
- 以为 VACUUM 永远拿清理锁：不是。它优先用条件锁，拿不到就降级成只统计不剪枝的路径；只有在 aggressive 且必须完成时才等待。
- 以为在备库上也会做机会式剪枝：不会。恢复中直接返回，因为恢复不能写 WAL。
- 以为每次扫描都会触发剪枝：不是。先看 `pd_prune_xid` 是否有效、相关事务是否已全局不可见、页是否已满或空闲空间低于目标水平。
- 以为空间判断精确：不是。它是无锁读的启发式估计，拿锁后会再检查一次。
- 以为可见性可以边扫边重复判断：源码特意对每个行指针只判断一次并缓存结果，因为并发事务提交状态会变，重复判断可能前后不一致。
- 以为 VACUUM 一次性把所有死 TID 装进内存：不是。`TidStore` 有内存预算，超了就分批判处理。
- 以为「变死」就等于空间可复用：不是。`LP_DEAD` 的行指针仍指向一个元组，索引项要等 VACUUM 清掉之后才能回收空间，所以统一例程区分「变死」与「可立即变未用」。
- 以为 aggressive 与懒 VACUUM 是两套代码：是同一套流程，只是模式不同；aggressive 要求推进关系的冻结事务号，因此必要时不能降级。
- 以为 failsafe 下仍会清理索引：不会。它放弃昂贵的清理与截断，只求把冻结推进到安全范围。

## 关键取舍


- 源码事实：机会式入口用 `ConditionalLockBufferForCleanup`，拿不到锁便不等待；VACUUM 扫描同样优先尝试 cleanup lock，失败时以 `lazy_scan_noprune` 降级，aggressive vacuum 必须完成时才等待。架构推论：选择让普通访问避免被长时间清理锁拖住，代价是本轮可能少回收一些版本；强制每次访问阻塞等待会提高即时回收率，却可能把扫描延迟放大为锁等待。具体退化 caller 是 `heap_page_prune_opt` 自身的条件锁失败分支及 `lazy_scan_heap` 中 `lazy_scan_noprune` 路径。
- 源码事实：dead TID 有 `TidStoreMemoryUsage` 上限，达到预算就先调用 `lazy_vacuum` 清理索引和堆，再继续第一遍扫描。架构推论：两阶段批处理限制峰值内存，代价是可能多轮扫描索引/堆并增加 I/O；若全程保存所有死 TID 可减少阶段切换，但内存用量随关系死项规模增长。
- 源码事实：剪枝规划与实际页修改分开，实际应用落在 critical section；必要时 WAL 记录同时携带 heap/VM 变化。架构推论：把复杂判定放在不可中断修改区之外，便于保证 redo 对应真实状态转换；若先改页再逐项决定，错误或中断更难维持页与 WAL 一致。

- **机会式剪枝用条件锁、不等待**：普通访问不被清理拖住；代价是本次可能错过回收。
- **VACUUM 支持降级为只统计**：减少长等待；代价是必须推进冻结的场合仍要等。
- **死项按内存预算分批处理**：峰值内存有界；代价是索引与堆被访问多轮、I/O 增加。
- **规划先于修改**：决策可在临界区外完成，临界区只做机械应用；代价是需要在栈上准备多组按偏移索引的数组。
- **每个行指针只判断一次可见性**：避免并发提交状态变化导致的内部不一致；代价是必须缓存结果。
- **区分变死与立即可用**：`LP_DEAD` 需要后续清索引，`LP_UNUSED` 才真正可复用空间。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/vacuumlazy.c` | `heap_vacuum_rel` | 建立 vacuum 关系状态、cutoff 与索引工作，并启动 lazy scan。 |
| `src/backend/access/heap/vacuumlazy.c` | `lazy_scan_heap` | 通过 read stream 扫页、争取 cleanup lock、积累死 TID，必要时穿插索引/堆清理轮次。 |
| `src/backend/access/heap/pruneheap.c` | `heap_page_prune_opt` | 以 prune horizon 和页空间作触发条件，非阻塞地尝试对当前 heap page 剪枝。 |
| `src/backend/access/heap/pruneheap.c` | `heap_page_prune_and_freeze` | 规划并应用单页 line pointer、冻结和相关可见性状态变更。 |

- `src/include/access/heapam.h`：`PruneReason`、`PruneFreezeParams`、`PruneFreezeResult` 与剪枝选项位。
- `src/backend/access/heap/vacuumlazy.c`：`lazy_scan_prune`、`lazy_scan_noprune`、`lazy_vacuum`、`lazy_vacuum_all_indexes`、`lazy_vacuum_heap_rel`、`lazy_cleanup_all_indexes`。
- `src/include/access/heapam.h` 与 `src/backend/access/heap/heapam.c`：`PageGetPruneXid` 等页头辅助。

## 与主核 / AI 的关系


主核没有 PostgreSQL heap tuple 版本队列或 lazy VACUUM 的直接等价物。可借鉴的是维护工作按内存预算分批推进、短期访问机会式清理、锁竞争时退化而非无条件等待的工程模式；不可把这些视为主核对象回收或事务语义。

这是一个「先筛选、再抢锁、拿锁后复查」的典型模式：便宜的检查在不持锁时做，只用来决定「值不值得认真看一眼」；真正的判断必须在锁下重做，因为无锁时读到的一切都可能已经过时。另一个值得记的点是「规划与应用的分离」：把复杂的条件判断放在不可中断的临界区之外，让临界区只做已经决定好的修改。

## 参考


- [PostgreSQL 文档：VACUUM](https://www.postgresql.org/docs/current/sql-vacuum.html) —— 说明 VACUUM 的 SQL 选项及其作为例行维护的作用。
- [PostgreSQL 官方源码：lazy VACUUM 扫描](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/vacuumlazy.c) —— 支撑扫描、死项缓存及分阶段清理流程。

- [PostgreSQL 官方文档：VACUUM](https://www.postgresql.org/docs/current/sql-vacuum.html)
- [PostgreSQL 官方文档：例行的 VACUUM 与空间回收](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 源码：pruneheap.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/pruneheap.c)
- [PostgreSQL 源码：vacuumlazy.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/vacuumlazy.c)

