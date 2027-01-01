---
project: postgres
feature: heap-mvcc-visibility
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/heapam_visibility.c
    symbols: [HeapTupleSatisfiesMVCC, HeapTupleSatisfiesUpdate, HeapTupleSetHintBits]
---

# Heap tuple MVCC 可见性

<figure class="wiki-viz" data-viz="postgres-c04-heap-mvcc-visibility" data-kind="flow-chart" data-title="堆元组的 MVCC 可见性判定"></figure>

## 一句话职责


Heap MVCC 可见性逻辑根据 tuple header 中的事务标记与调用方给定的 snapshot，决定版本对读取是否可见或是否可被修改。

`HeapTupleSatisfiesMVCC` 用一行的事务头与一张快照判断这一行对该快照是否可见；`HeapTupleSatisfiesUpdate` 面向要修改该行的调用者，返回 `TM_Result` 分类；`HeapTupleSetHintBits` 把已知的事务结果写进行头的提示位（调用者须持缓冲排他锁）。

## 先讲个场景

考虑两个事务同时对同一行做事。事务 A 把一行从「甲」改成「乙」，还没提交。事务 B 在这期间开始了一次查询，要扫这张表。B 应当看到哪一版？如果 A 最后回滚了，B 又该看到什么？如果 B 是在 A 提交之后才开始查询的，答案又是另一种。这就是多版本并发控制（MVCC）要回答的问题，而它的答案不是由某个全局变量给出，而是由每一行的行头信息加上查询手里的快照逐行算出来的。
具体怎么算：每次查询开始时，系统拍下一张快照，内容是「此刻哪些事务已经提交、哪些还在运行、下一个事务号是多少」。每一行则在自己头上记着插入它的是哪个事务、删除或更新它的是哪个事务，各在第几条命令做的。把这两份信息放一起，就能判定：插入者提交了吗、它在快照里算不算已经发生？删除者提交了吗、它在快照里算不算已经发生？还有，如果插入或删除就是本事务自己做的，它发生在本条语句之前还是之后？
`HeapTupleSatisfiesMVCC` 就是做这件事的函数：输入一行、一张快照和它所在的缓冲，返回一个布尔值 —— 这一行对这一快照可见吗。而更新、删除这类**要修改一行**的操作，除了要知道能不能看见，还需要知道「是谁在改它、该等它还是该报错」，这是 `HeapTupleSatisfiesUpdate` 返回的分类结果所做的事。这一页讲这两个判定函数、快照与行头里各字段的作用、判断的先后顺序，以及判断过程中顺手把结论缓存进行头的提示位（hint bit）及其约束。快照的构造、事务状态的存储、页内 HOT 链与可见性图都不在本页。

## 数据结构长什么样

### 行头里的信息

每一行（堆元组）有个 `HeapTupleHeaderData` 头，判定可见性用到的是其中几项：`t_xmin` 插入这一版的事务号；`t_xmax` 删除或更新这一版的事务号（无效表示没有）；`t_infomask` 一串状态位；`t_infomask2`（存属性个数、HOT 标志等）；`t_hoff` 头部长度；`t_ctid` 指向自己（最新版本）或下一个版本的位置；以及组合命令号 `t_choice`（普通堆元组时其中存 `t_cid`，也就是插入的命令号 cmin 与更新的命令号 cmax，在更新后可以拆成两个字段）。`t_infomask` 里与可见性有关的位：`HEAP_XMIN_COMMITTED`（插入者已提交）、`HEAP_XMIN_INVALID`（插入者已中止，整行作废）、`HEAP_XMIN_FROZEN`（冻结，等价于「插入者已提交且很久以前」）、`HEAP_XMAX_COMMITTED`、`HEAP_XMAX_INVALID`（删除者无效或已中止）、`HEAP_XMAX_IS_MULTI`（xmax 是 MultiXact，因为多个事务同时锁了这行）、`HEAP_XMAX_LOCK_ONLY`（xmax 的事务只是加了行锁，并没有删除或更新）。还有旧式的 `HEAP_MOVED_OFF` 与 `HEAP_MOVED_IN`，只为兼容 9.0 之前的原地整表整理。

### 快照

判定函数消费一个 `Snapshot`，对 MVCC 快照来说用到三个东西：`xmin` 与 `xmax` 两个事务号边界，`xip` 数组与 `xcnt` 个数（快照时刻仍活跃的事务号），以及 `curcid`（当前命令号）。`XidInMVCCSnapshot(xid, snapshot)` 查这个 xid 在不在活跃集合里；`TransactionIdDidCommit(xid)` 向事务状态存储问这个 xid 的最终结果；`TransactionIdIsInProgress(xid)` 问它是否仍在执行；`TransactionIdIsCurrentTransactionId(xid)` 问它是不是当前事务自己。

### 判定结果与状态

读判定返回 `bool`。修改判定返回 `TM_Result`：`TM_Ok`（这一版仍然有效，可以动手）、`TM_Invisible`（不可见）、`TM_SelfModified`（本事务自己改的）、`TM_Updated`（被别人的更新取代）、`TM_Deleted`（已被别人删除）、`TM_BeingModified`（别人正在改或锁着，尚未结束）。源码里的注释对每种状态在什么条件下返回有详细说明，这里只列出它们的含义。

### 提示位与批量许可

`SetHintBitsState` 是一个小枚举，三个状态：初始（`SHB_INITIAL`）、已允许（`SHB_ENABLED`）、本批禁止（`SHB_DISABLED`）。扫描一页时可以把一个该类型的变量传进判定函数，第一次要写提示位时尝试 `BufferBeginSetHintBits(buffer)` —— 它能成功的前提是这一页此刻没有正在进行的 I/O；成功后同一页上后续的提示位写入都不必再申请，失败则把状态置为禁止，这一页剩下的判定都跳过提示位。单次数调用时不传这个状态，直接用 `BufferSetHintBits16` 把页标记为有提示位改动。`SetHintBitsExt` 是实际写位的函数，`SetHintBits` 是它的单行包装，`HeapTupleSetHintBits` 是对外导出的版本并断言调用者持有缓冲排他锁。

### MultiXact

当多个事务先后对同一行加了行级锁（`SELECT FOR UPDATE` 之类），`xmax` 不能只表示一个事务，于是它会是一个 MultiXact 编号，行头的 `HEAP_XMAX_IS_MULTI` 位被置上。判定时要通过 `HeapTupleGetUpdateXid(tuple)` 从中找出「真正做了更新或删除的那个成员」（锁型成员不算）；如果成员里没有更新者，只有锁，那就是 `HEAP_XMAX_LOCK_ONLY`，对可见性无影响。MultiXact 的内部存储是另一个机制，这里只需要知道「它是一组团，要从里面挑出更新者」。

## 机制是什么



堆 tuple header 记录 `xmin`、`xmax`、命令 ID 与 `t_infomask` 状态位。`HeapTupleSatisfiesMVCC` 将这些局部信息与传入 snapshot 的 XID 边界/活跃事务集合以及事务提交状态结合，判定插入是否已对该 snapshot 生效，以及删除或更新是否应隐藏旧版本；当前事务还要用 `curcid` 区分本语句前后的修改。该函数消费已构建的 snapshot，不负责构造 snapshot 或维护事务状态存储。

`HeapTupleSatisfiesUpdate` 回答的是更偏修改操作的问题：除可见/不可见外还给出 `TM_SelfModified`、`TM_Updated`、`TM_Deleted`、`TM_BeingModified` 等状态，供更新者决定等待、报并发更新或继续。`HeapTupleSetHintBits` 将已确定的 xmin/xmax 状态缓存回 tuple header，但仅在调用者持有 buffer 排他锁时使用。页内 HOT 链和 VM 标志的管理不由这里定义。

核心规则可以写成两句话：**插入者的事务在快照看来已经生效，且删除者的事务在快照看来尚未生效，则这一版可见**；反过来则不可见。而「在快照看来是否生效」的判据是：当前事务自己做的看命令号；别人的看在不在活跃集合里，不在才查是否已提交。命令号与活跃集合这两件东西把「时间」从全局时钟变成了每个事务自己的视角，这正是 MVCC 不需要读锁就能并发的根源。

核心规则可以写成两句话：**插入者的事务在快照看来已经生效，且删除者的事务在快照看来尚未生效，则这一版可见**；反过来则不可见。而「在快照看来是否生效」的判据是：当前事务自己做的看命令号；别人的看在不在活跃集合里，不在才查是否已提交。命令号与活跃集合这两件东西把「时间」从全局时钟变成了每个事务自己的视角，这正是 MVCC 不需要读锁就能并发的根源。

有一条容易被忽视的对称性：判断过程对「插入者」与「删除者」用的是几乎相同的规则，只是结论取反。插入者已生效是可见的前提，删除者已生效是可见的否定。两者的差别主要在命令号的方向上：自己插入的看 cmin 是否小于 curcid，自己删除的看 cmax 是否小于 curcid；以及 xmax 多了几种特殊情况（无效、只加锁、MultiXact），因为这些都意味着「没有被真正删掉」。

## 怎么实现的



1. `HeapTupleSatisfiesMVCC` 要求 snapshot 已注册或激活，并从 tuple header 的 `HEAP_XMIN_COMMITTED`、`HEAP_XMIN_INVALID` 等 hint bits 开始检查，不会为了所有判断都立即查共享事务结构。
2. 若 xmin 尚未判定，先处理旧式 moved tuple 标记，再判断 xmin 是否属于当前事务；当前事务插入用 `cmin >= snapshot->curcid` 判定“当前语句之后插入”。其他事务则用 `XidInMVCCSnapshot` 判断其是否在该快照的活跃集合中；不在其中时才查询是否提交，并据此设置 committed/invalid hint bit。
3. xmin 已提交但仍可能落在快照活跃集合时，未冻结版本仍按快照视为未提交；否则进入 xmax 阶段。`xmax` 无效或仅表示行锁时版本仍可见；`xmax` 为 MultiXact 时提取真正的更新 XID，分别考虑当前事务命令 ID、快照成员、提交结果与中止情况。
4. 普通 xmax 同样区分当前事务 `cmax`、snapshot 活跃集合与提交状态。当前事务在当前命令之后做的删除/更新不影响本语句看到的旧版本；在本命令前完成的则隐藏它。快照内的并发删除者按仍未提交处理；已提交且不在快照中时旧版本不可见。
5. hint bit 更新由 `SetHintBitsExt` 完成。永久关系上设置“提交”类提示前，会检查 commit LSN 与 buffer LSN 的写出关系；若 WAL 尚未安全写出则暂不落位。批量路径还会用 `BufferBeginSetHintBits` 取得可设置状态，不能设置时在本批余下调用中关闭 hint-bit 写入。
6. `HeapTupleSatisfiesUpdate` 使用传入 `curcid` 并返回 `TM_Result`，对正在更新的事务与锁定 MultiXact 保留 `TM_BeingModified` 等状态。导出的 `HeapTupleSetHintBits` 明确断言 buffer 由当前进程排他锁定，避免对共享页状态无保护修改。

补充关于 `HeapTupleGetUpdateXid` 与 MultiXact 的一点：一行被多个人加锁后 xmax 里记的不是一个事务号而是一组团。团里可能有锁型成员（只是拿了行锁，例如 `SELECT FOR KEY SHARE`）、也可能有更新型成员（做了 UPDATE 或 DELETE）。判定可见性时只关心更新型成员；如果没有更新型成员，只有锁，那么这行对读者仍然可见（`HEAP_XMAX_IS_LOCKED_ONLY`）。所以注释里多处出现「取真正的更新者」这一步。

关于批量判定：`HeapTupleSatisfiesMVCCBatch` 允许调用者传入一个 `SetHintBitsState`，在同一页上反复判定时避免每次都申请写提示位的权限。它的状态机三态是：初始时尚未申请，第一次需要写位时申请；成功后改为允许，失败的改为禁止，禁止状态下后续判定跳过所有提示位写入 —— 因为很可能这一页的 I/O 还在进行，重复申请没有意义。

补充关于 `HeapTupleGetUpdateXid` 与 MultiXact 的一点：一行被多个人加锁后 xmax 里记的不是一个事务号而是一组团。团里可能有锁型成员（只是拿了行锁）、也可能有更新型成员（做了 UPDATE 或 DELETE）。判定可见性时只关心更新型成员；如果没有更新型成员，只有锁，那么这行对读者仍然可见（`HEAP_XMAX_IS_LOCKED_ONLY`）。所以注释里多处出现「取真正的更新者」这一步。

关于批量判定：`HeapTupleSatisfiesMVCCBatch` 允许调用者传入一个 `SetHintBitsState`，在同一页上反复判定时避免每次都申请写提示位的权限。它的状态机三态是：初始时尚未申请，第一次需要写位时申请；成功后改为允许，失败的改为禁止，禁止状态下后续判定跳过所有提示位写入 —— 因为很可能这一页的 I/O 还在进行，重复申请没有意义。

关于 `HeapTupleSatisfiesUpdate` 的调用者反应：它在返回 `TM_Updated` 时通常还会提供一个「这一行的最新版本在哪里」的线索（通过行头的 ctid 与后续对版本的判断），更新者据此可以沿 HOT 链找到新版本并重试或报错；返回 `TM_BeingModified` 时调用者可能要等那个事务提交（例如做唯一性检查或更新冲突时），或者干脆报并发更新错误。判定的返回值之所以分得这么细，正是为了让这些不同的动作有据可依。

## 一次操作里数据怎么变

### 读判定：HeapTupleSatisfiesMVCC 的完整路径

函数一开始有断言：快照的引用计数或激活计数大于零、行指针有效、表号有效。然后取行头 `tuple = htup->t_data`，进入第一段 —— 判断插入者。

如果 `!HeapTupleHeaderXminCommitted(tuple)`（没有已提交的提示位或冻结位）：先看 `HeapTupleHeaderXminInvalid(tuple)`，是则返回不可见。再调 `HeapTupleCleanMoved` 清理旧的 MOVED 标记，若它返回不可见则返回。接着若 `TransactionIdIsCurrentTransactionId(xmin)`（自己插入的）：看 `cmin >= snapshot->curcid` —— 是则这条语句开始之后才插入，返回不可见；否则这一版对自己可见，接着看 `xmax`。在「自己插入」的分支里，若 `HEAP_XMAX_INVALID` 或 `HEAP_XMAX_IS_LOCKED_ONLY`，返回可见；若 xmax 是 MultiXact，取 `HeapTupleGetUpdateXid`：更新者不是自己则可见，是自己则比较 `cmax` 与 `curcid`，命令之后删的可见、之前删的不可见；若普通 xmax 不是自己事务设的，设 `HEAP_XMAX_INVALID` 提示并返回可见；若是自己，比 `cmax` 与 `curcid` 决定可见还是不可见。

若不是自己插入的：先 `XidInMVCCSnapshot(xmin, snapshot)`，在活跃集合里则不可见（该事务在快照看还没结束）。不在则 `TransactionIdDidCommit(xmin)`：提交了就设 `HEAP_XMIN_COMMITTED` 提示继续往下；否则设 `HEAP_XMIN_INVALID` 并返回不可见。如果一开始 `HeapTupleHeaderXminCommitted` 为真，还要再检查 `!HeapTupleHeaderXminFrozen(tuple) && XidInMVCCSnapshot(xmin, snapshot)` —— 已提交但未冻结的插入者若落在快照的活跃集合里，说明快照是在它提交之前拍的，返回不可见。

第二段判断删除者（xmax）。若 `HEAP_XMAX_INVALID` → 可见；若 `HEAP_XMAX_IS_LOCKED_ONLY` → 可见。若 `HEAP_XMAX_IS_MULTI`：取更新者 xmax；是当前事务则比 `cmax` 与 `curcid`（命令之后删的可见，之前删的不可见）；在快照活跃集合里 → 可见；已提交 → 不可见；否则（中止）→ 可见。若普通 xmax 没有已提交提示：当前事务自己删的按 `cmax` 与 `curcid` 比；别人删的若在快照活跃集合里 → 可见；否则查 `TransactionIdDidCommit`，没提交则设 `HEAP_XMAX_INVALID` 提示返回可见，提交了则设 `HEAP_XMAX_COMMITTED` 提示。若 xmax 已有已提交提示，但仍 `XidInMVCCSnapshot` 为真（提交发生在快照之后）→ 可见。走到最后，返回不可见。

这段路径的特点是把「便宜的位检查」放在前面：已有提示位就不查事务状态；只有在看不到结论时才去查，并把结论写回提示位。它还刻意不在「快照认为它仍活跃」的分支上设提示位 —— 因为快照视角与全局真实状态不同，按快照视角设位会污染以后别的快照看到的结论。

### 提示位设置的约束

`SetHintBitsExt` 的注释说得很清楚：要写一个位，首先这一页此刻不能正在做 I/O（否则可能损坏页校验和甚至文件系统的校验和）。写位的权力是按页发的，用 `BufferBeginSetHintBits` 取得，同一时刻只有一个后端能写。若调用时传了 `SetHintBitsState` 指针并且处于批量模式，就按页申请；否则用 `BufferSetHintBits16` 直接改并标页脏。

还有一个正确性约束：只有当我们知道这个事务的提交记录保证会在这一页被刷盘之前先落盘时，才能设「已提交」提示位 —— 或者这张表是临时的/不记日志的、崩溃后反正会被清掉。原因是我们这里可能只持有缓冲的共享锁，不能改页的 LSN，所以只能用 LSN 来互锁：如果这一页的 LSN 已经比提交记录的 LSN 新，就说明提交记录已经在它之前被写过；否则 `XLogNeedsFlush(commitLSN)` 为真且 `BufferGetLSNAtomic(buffer) < commitLSN` → 不设位，等以后谁再判断这行时再说。「已中止」的提示位任何时候都能设（中止的结果无论日志怎么写都是安全的）。源码还提到，如果调用者是在清理旧式的 MOVED 标记，可以无条件设位，因为那些时代的整表整理总是同步提交。若永久关系上提交时异步提交还没刷盘，就不设位。

### 修改判定：HeapTupleSatisfiesUpdate

它接收 `curcid` 而不是整张快照（因为修改者总是当前事务，快照就是当下）。它按与读判定相似的顺序检查 xmin：无效 → `TM_Invisible`；自己插入且命令号在 `curcid` 之后 → `TM_Invisible`；在别的活跃事务手里 → 与读判定不同，这里还要看是否有人在等待、是否超时等，涉及 `XmaxInProgress`、锁等待，多处返回 `TM_BeingModified`。确定插入者对自己有效之后，看 xmax：无效或锁型 → `TM_Ok`；自己更新过则 `TM_SelfModified`（命令在 `curcid` 之后）或 `TM_Invisible`（之前）；别人的：若提交了，按 `HEAP_XMAX_IS_MULTI` 取更新者，返回 `TM_Updated` 或 `TM_Deleted`；若未提交、仍在进行 → `TM_BeingModified`；若中止 → `TM_Ok`。具体每一条返回在源码里都有注释说明调用者应当怎么反应（例如等待那个事务、沿 HOT 链取最新版、或报「并发更新」）。源码还提到 `TM_SelfModified` 在 `cmax >= curcid` 时的语义是「本命令之后自己改的」，调用者通常把它当作「再一次拿最新版本重来做」。

### 分派入口

调用者一般不直接调某个判定函数，而是调 `HeapTupleSatisfiesVisibility(htup, snapshot, buffer)`：它按快照的类型分派。`SNAPSHOT_MVCC` → `HeapTupleSatisfiesMVCC`；`SNAPSHOT_SELF` → `HeapTupleSatisfiesSelf`；`SNAPSHOT_ANY` → `HeapTupleSatisfiesAny`（恒真）；`SNAPSHOT_DIRTY` → `HeapTupleSatisfiesDirty`；`SNAPSHOT_TOAST` → `HeapTupleSatisfiesToast`；`SNAPSHOT_HISTORIC_MVCC` → `HeapTupleSatisfiesHistoricMVCC`；`SNAPSHOT_NON_VACUUMABLE` → `HeapTupleSatisfiesNonVacuumable`。这条分派在快照结构里也存有函数指针（快照自带一个「如何判断可见」的例程）。VACUUM 不通过这条分派，它直接调 `HeapTupleSatisfiesVacuum` 或 `HeapTupleSatisfiesVacuumHorizon`，用 `OldestXmin` 与全局可见性状态来判断这一版能不能丢。

## 边界与常见误解

- 以为快照是在判断时构造的：不是。判定函数只消费已经构造好的快照；怎么拍快照、活跃事务集合怎么来是另一套机制。
- 以为 hint bit 是权威的：不是。它只是缓存；没有位时去问事务状态存储，问到的结果再写回去。位之间也可能互相矛盾（不应出现），所以读取时按固定的优先级解释。
- 以为判定过程中总是会设 hint bit：不是。若事务在快照看来仍活跃，就不设；若页正在 I/O，就不设；若提交记录还没刷盘且页 LSN 更旧，也不设「已提交」位。
- 以为设 hint bit 需要改页 LSN：不需要也不能，因为可能只持共享锁；所以「已提交」位要靠已有的页 LSN 与提交 LSN 比较来保证安全。
- 以为可见性判断都要查共享内存：绝大多数情况看提示位就够了，只有不确定时才查事务状态表或 ProcArray。
- 以为「可见」就意味着可以修改：不是。`HeapTupleSatisfiesUpdate` 返回多种冲突类型，可见但正被别人修改时是 `TM_BeingModified`，调用者要等待或重试。
- 以为自己的修改总是对本语句可见：不是。`cmin`/`cmax` 与 `curcid` 的比较决定了本事务在当前语句开始之后做的插入、删除、更新是否被这条语句看到。
- 以为冻结是一个标志：冻结是行头里 xmin 被替换为一个特殊事务号再加位标记，判定时冻结的插入者不再需要在快照里检查。
- 以为 `TM_SelfModified` 都表示错误：不是。它区分命令前与命令后，更新路径据此决定重试。
- 以为 TOAST 表也用 MVCC：不是。TOAST 行只看是否已删除，用专门的判定函数。

## 关键取舍


- 源码事实：MVCC 判定对快照仍视为活跃的插入/删除事务不主动查询其“当前真实状态”来设置 hint bits；源码注释指出这样可避免高频共享结构和 ProcArrayLock 竞争，而该次可见性结果不会因此改变。架构推论：将缓存更新延后给较新 snapshot 的访问者，换取当前热点读取较少的状态查询；更积极的每次探查只会增加争用且无法让旧 snapshot 改变答案。
- 源码事实：已提交事务的 hint bits 在永久页上受 commit LSN/buffer LSN interlock 约束，LSN 条件不满足时直接不设置。架构推论：接受重复事务状态检查的成本来避免页面 hint 先于对应 WAL 持久化；无此检查虽省一次判断，却可能让崩溃恢复后的页提示与事务结果冲突。
- 源码事实：MVCC 读取返回 bool，而 update 判定返回 `TM_Result` 且接收调用方 `curcid`；更新器需要分辨自己修改、别人更新/删除及仍在修改的版本。架构推论：将读可见性和写冲突分类拆开，避免把可见与可安全写入混为一谈；若复用单一 bool，调用者就得额外查询并发状态，且可能丢失等待/重试所需信息。

- **对快照仍活跃的事务不设提示位**：避免按快照视角写下与全局状态不符的缓存；代价是下次还要再查。
- **提示位是延迟设置、可选设置**：把成本摊到真正需要的地方；代价是第一次访问一行时要查事务状态。
- **设「已提交」位需要 LSN 互锁或确认提交记录已刷盘**：防止崩溃后页上的提示与事务实际结果矛盾；代价是异步提交时可能反复不设位。
- **读判定返回布尔，修改判定返回分类枚举**：调用者能区分冲突类型；代价是两个函数路径相似但各自维护。
- **写提示位要页级许可**：防止与页 I/O 冲突损坏校验和；代价是判定函数要携带状态参数。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/heapam_visibility.c` | `HeapTupleSatisfiesMVCC` | 消费 snapshot，对 xmin、xmax、命令 ID 与 hint bits 做快照相对的可见性判定。 |
| `src/backend/access/heap/heapam_visibility.c` | `HeapTupleSatisfiesUpdate` | 把 tuple 状态分类为更新所需的 `TM_Result`，包括自修改、他事务更新/删除与正在修改。 |
| `src/backend/access/heap/heapam_visibility.c` | `HeapTupleSetHintBits` | 在 buffer 已排他锁定的前提下，为调用方提供更新 tuple 状态提示的导出入口。 |

- `src/include/access/heapam.h`：`HeapTupleSatisfiesUpdate`、`HeapTupleSatisfiesVacuum` 等对外声明与 `TM_Result` 枚举所在（更确切地说，`TM_Result` 定义在 `src/include/access/heapam.h` 之外的头里，见 `access/heapam.h` 的引用）。
- `src/include/access/htup_details.h`：`t_infomask` 位常量与行头访问宏。
- `src/backend/access/heap/heapam_visibility.c`：所有可见性判定函数与提示位设置。

- `src/include/access/tableam.h` 之外的 `access/heapam.h`：`HeapTupleSatisfiesUpdate`、`HeapTupleSatisfiesVacuum` 等声明所在。
- `src/include/access/htup_details.h`：`t_infomask` 位常量与行头访问宏。
- `src/include/access/tableam.h`：`TM_Result` 枚举定义（`TM_Ok`、`TM_Invisible`、`TM_SelfModified`、`TM_Updated`、`TM_Deleted`、`TM_BeingModified` 等）。
- `src/backend/access/heap/heapam_visibility.c`：所有可见性判定函数与提示位设置。

## 与主核 / AI 的关系


主核事务状态机制并未采用 PostgreSQL 的 `xmin`/`xmax` tuple header MVCC 表示。可对照理解“持久化对象局部状态 + snapshot 判断 + 结果提示缓存”的职责拆分，但不要映射为主核已有的相同可见性算法。

可见性判定展示了一种「用每条记录的元数据 + 查询自带的时间切面」来判断新旧的办法：没有锁，只靠比较。它的成本被转移到两点 —— 每条记录要多存事务号与状态位，以及需要有人定期回收已经没人能看到的版本（VACUUM）。另一个值得借鉴的是提示位：把「重复计算的昂贵结论」缓存进数据本身，同时用审慎的失效规则保证缓存不会比事实更乐观。

## 参考


- [PostgreSQL 文档：并发控制介绍](https://www.postgresql.org/docs/current/mvcc-intro.html) —— 说明 MVCC 通过多版本与 snapshot 保持并发读取语义。
- [PostgreSQL 官方源码：Heap tuple 可见性判定](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_visibility.c) —— 支撑 xmin/xmax、命令 ID 和 hint bit 的判断流程。

- [PostgreSQL 官方文档：并发控制简介](https://www.postgresql.org/docs/current/mvcc-intro.html)
- [PostgreSQL 源码：heapam_visibility.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_visibility.c)
- [PostgreSQL 源码：htup_details.h](https://github.com/postgres/postgres/blob/master/src/include/access/htup_details.h)
- [PostgreSQL 官方文档：MVCC 与垃圾回收](https://www.postgresql.org/docs/current/mvcc.html)

