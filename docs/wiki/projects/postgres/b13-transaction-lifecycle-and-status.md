---
project: postgres
feature: transaction-lifecycle-and-status
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xact.c
    symbols: [StartTransaction, CommitTransaction, AbortTransaction]
  - path: src/backend/access/transam/transam.c
    symbols: [TransactionIdDidCommit, TransactionIdDidAbort, TransactionIdCommitTree]
---

# 事务生命周期与状态接口

<figure class="wiki-viz" data-viz="postgres-b13-transaction-lifecycle-and-status" data-kind="flow-chart" data-title="事务生命周期与状态接口：两套状态枚举与提交回滚的编排"></figure>

## 一句话职责

事务控制器把客户端的 `BEGIN`、语句完成、`COMMIT`、`ROLLBACK` 解释成一组分层状态迁移，调用存储子系统完成提交/回滚，并通过独立接口读取或更新事务结局状态。

## 先讲个场景


`BEGIN` 之后跑了三条语句，然后 `COMMIT`。对客户端来说这是「一个事务」，但对后端内部来说，它是一连串状态转换：还没有事务 → 正在开始 → 进行中 → 提交中 → 回到空闲。每一条语句的开始与结束，都要由命令层的两个函数（`StartTransactionCommand`、`CommitTransactionCommand`）去推动这个状态机。而如果用了 `SAVEPOINT`，就会有第二层、第三层状态叠上去，每层都有自己的子事务号、自己的内存上下文、自己的资源拥有者。
这一页讲的是 `xact.c` 里的事务生命周期：状态结构与状态枚举、开始事务做什么（其实只做本地准备，不分配 XID）、提交与回滚的编排顺序、以及命令边界怎么驱动这套状态机。它也会带到 `transam.c` —— 那是查询侧的一层薄接口：把持久化的提交状态读成布尔值。至于持久状态本身的存储（`pg_xact` 的两位、SLRU 的页缓存、跨页提交的中间态），那是 b08 与 b09 的内容；XID 怎么分配是 b12。

## 数据结构长什么样


### 两套状态枚举

`TransState`（低层）：`TRANS_DEFAULT`（空闲）、`TRANS_START`（正在开始）、`TRANS_INPROGRESS`（在有效事务内）、`TRANS_COMMIT`（正在提交）、`TRANS_ABORT`（正在回滚）、`TRANS_PREPARE`（正在准备）。

`TBlockState`（高层，客户端事务块）：不在事务块里的 `TBLOCK_DEFAULT`、`TBLOCK_STARTED`；事务块中的 `TBLOCK_BEGIN`、`TBLOCK_INPROGRESS`、`TBLOCK_IMPLICIT_INPROGRESS`、`TBLOCK_PARALLEL_INPROGRESS`、`TBLOCK_END`、`TBLOCK_ABORT`、`TBLOCK_ABORT_END`、`TBLOCK_ABORT_PENDING`、`TBLOCK_PREPARE`；以及子事务专用的 `TBLOCK_SUBBEGIN`、`TBLOCK_SUBINPROGRESS`、`TBLOCK_SUBRELEASE`、`TBLOCK_SUBCOMMIT`、`TBLOCK_SUBABORT`、`TBLOCK_SUBABORT_END`、`TBLOCK_SUBABORT_PENDING`、`TBLOCK_SUBRESTART`、`TBLOCK_SUBABORT_RESTART`。注释说明：子事务状态只用在非顶层事务上，其余只出现在顶层。

### `TransactionStateData`

字段：`FullTransactionId fullTransactionId`（还没分配时为无效）、`SubTransactionId subTransactionId`、`char *name`（保存点名字）、`int savepointLevel`、`TransState state`、`TBlockState blockState`、`int nestingLevel`、`int gucNestLevel`、`MemoryContext curTransactionContext`、`ResourceOwner curTransactionOwner`、`MemoryContext priorContext`、`TransactionId *childXids` / `nChildXids` / `maxChildXids`（已提交的子事务号）、`Oid prevUser`、`int prevSecContext`、`bool prevXactReadOnly`、`startedInRecovery`、`didLogXid`、`int parallelModeLevel`、`bool parallelChildXact`、`bool chain`（提交后立即开始下一个）、`topXidLogged`、`struct TransactionStateData *parent`。

全局变量 `TopTransactionStateData` 是静态的顶层结构，初始为 `TRANS_DEFAULT` / `TBLOCK_DEFAULT`；`CurrentTransactionState` 指向当前最深的一层（空闲或顶层事务时指向它）。

### 事务级（不随子事务变化）的全局量

`currentSubTransactionId`、`currentCommandId`、`currentCommandIdUsed`、`xactStartTimestamp`、`stmtStartTimestamp`、`xactStopTimestamp`、`prepareGID`、`forceSyncCommit`。注释解释它们为什么不放在状态栈里：它们是「整个事务共享」的，进出子事务时不应当改变。另有 `TransactionAbortContext`（启动时预留的、回滚时用的内存上下文，保证内存耗尽时也能回滚）与两组回调链 `Xact_callbacks`、`SubXact_callbacks`。

### 并行用的序列化形态

`SerializedTransactionState`：`xactIsoLevel`、`xactDeferrable`、`topFullTransactionId`、`currentFullTransactionId`、`currentCommandId`、`nParallelCurrentXids` 与柔性数组 `parallelCurrentXids[]`。它把事务的只读属性与 XID 集合摊平后放进共享内存，让并行 worker 不必自己分配 XID 就能看到同样的快照。### 为什么状态有「两套」

如果只有低层的六个阶段，命令层就分不清「客户端发了 COMMIT 但我还没执行」与「我已经提交完了」，也分不清「出错后等着客户端发 ROLLBACK」与「正在回滚」。反过来，如果只有高层的块状态，又无法描述「我正在执行提交」这种中间时刻 —— 而提交中间恰恰是最需要区分的时候（比如要防止重入、要在回滚钩子里判断自己处在什么阶段）。所以两套都用：低层描述执行阶段，高层描述客户端看到的事务块边界。它们不是一一对应的：一个 `TBLOCK_INPROGRESS` 可能对应 `TRANS_INPROGRESS`，而 `TBLOCK_END` 对应的是「还没开始提交」。

### 子事务在结构上怎么表示

每进入一层子事务，就新建一个 `TransactionStateData`，`parent` 指向上一个当前状态，`nestingLevel` 比父大一，`savepointLevel` 记下它所在的保存点层，`name` 是保存点名字（如果是从 `SAVEPOINT` 来的）。`CurrentTransactionState` 改指新的这一层。提交子事务时把它的子事务号并入父的 `childXids` 数组，再把它释放；回滚到某个保存点时则把从当前层到那一层之间的所有状态一起丢掉。这样「嵌套」在内存里就是一条链，深度由嵌套层数决定，而不是靠递归调用栈。

### 两个「拥有者」与两片内存

每层状态有自己的 `curTransactionOwner`（资源拥有者）与 `curTransactionContext`（内存上下文）。事务开始时另建 `TopTransactionResourceOwner` 与 `TopTransactionContext`/`CurTransactionContext`。结束时按「子事务先、顶层后」释放，所以子查询申请的资源不会活过它所属的那一层。`TransactionAbortContext` 则是一个预先储备的独立上下文：回滚要在内存已经用尽的情况下也能进行，因此不能依赖要为它分配内存。

## 机制是什么



`xact.c` 同时维护两套互补但不等价的状态。低层 `TransState` 描述后端当前执行事务的阶段（`TRANS_DEFAULT`、`TRANS_START`、`TRANS_INPROGRESS`、`TRANS_COMMIT`、`TRANS_ABORT`、`TRANS_PREPARE`）；高层 `TBlockState` 描述客户端事务块控制状态（如 `TBLOCK_BEGIN`、`TBLOCK_INPROGRESS`、`TBLOCK_ABORT`、`TBLOCK_END`），还包括 savepoint 对应的子事务状态。两套状态都放在每个 backend 的 `TransactionStateData` 链上：当前指针 `CurrentTransactionState` 指向最深一层，子事务 `parent` 回链到父层；结构还持有 `fullTransactionId`、`childXids[]`、事务内存上下文、`ResourceOwner`、前一用户安全上下文等生命周期数据。

`StartTransaction` 建立**后端本地事务上下文**：初始化状态栈与计数器、创建内存/资源拥有者、登记 virtual xid、初始化 GUC/cache/trigger 管理器；它不立刻分配永久 XID。永久 XID 惰性延后到 `AssignTransactionId`，那是 b12 的发号机制。顶层提交/回滚由 `CommitTransaction` / `AbortTransaction` 编排；真正的持久状态字节在 CLOG/`pg_xact` 页里，本文不讲 CLOG 页的布局、缓存、截断或 SLRU I/O（b08）；也不讲 `TransactionIdDidCommit` 如何从持久状态作事务可见性判定的细节（b09）。

`transam.c` 是另一侧的状态接口：`TransactionIdDidCommit` / `TransactionIdDidAbort` 把 `TransactionLogFetch` 取到的 CLOG 状态转成布尔结果；遇到 `SUB_COMMITTED` 会沿 `SubTransGetParent` 递归查父事务，但 XID 早于 `TransactionXmin` 时不再查子事务映射。`TransactionIdCommitTree` 则将父 XID 和子 XID 数组交给 CLOG 的 `TransactionIdSetTreeStatus`。这里只说明 xact 状态机如何调用它；状态字节编码/写页分组/原子性边界属于 CLOG 机制，不重复展开。

`xact.c` 维护的是**后端私有**的事务状态；真正持久、所有后端共享的只有两样：WAL 里的提交/回滚记录，与 `pg_xact` 里的两位状态。两者之间还有一个共享的「谁还活着」的名单（ProcArray）。这三样东西的更新顺序，构成了这一页最要紧的几条规则：先写 WAL 记录、再让状态可见（提交）、先宣布自己结束、再释放资源。

两套状态枚举的分工值得再强调：`TransState` 是后端内部的执行阶段，只有六个值，描述「我正在开始 / 进行 / 提交 / 回滚」；`TBlockState` 描述的是客户端事务块的语法状态，它必须记住「客户端已经发了 COMMIT 但还没执行」「已经出错等着 ROLLBACK」「这是一个子事务的保存点」这些更细的情形。命令层的两个函数就是在这两套状态之间翻译。

`xact.c` 同时维护两套互补但不等价的状态。低层 `TransState` 描述后端当前执行事务的阶段（`TRANS_DEFAULT`、`TRANS_START`、`TRANS_INPROGRESS`、`TRANS_COMMIT`、`TRANS_ABORT`、`TRANS_PREPARE`）；高层 `TBlockState` 描述客户端事务块控制状态（如 `TBLOCK_BEGIN`、`TBLOCK_INPROGRESS`、`TBLOCK_ABORT`、`TBLOCK_END`），还包括 savepoint 对应的子事务状态。两套状态都放在每个 backend 的 `TransactionStateData` 链上：当前指针 `CurrentTransactionState` 指向最深一层，子事务 `parent` 回链到父层；结构还持有 `fullTransactionId`、`childXids[]`、事务内存上下文、`ResourceOwner`、前一用户安全上下文等生命周期数据。

`StartTransaction` 建立**后端本地事务上下文**：初始化状态栈与计数器、创建内存/资源拥有者、登记 virtual xid、初始化 GUC/cache/trigger 管理器；它不立刻分配永久 XID。永久 XID 惰性延后到 `AssignTransactionId`，那是 b12 的发号机制。顶层提交/回滚由 `CommitTransaction` / `AbortTransaction` 编排；真正的持久状态字节在 CLOG/`pg_xact` 页里，本文不讲 CLOG 页的布局、缓存、截断或 SLRU I/O（b08）；也不讲 `TransactionIdDidCommit` 如何从持久状态作事务可见性判定的细节（b09）。

`transam.c` 是另一侧的状态接口：`TransactionIdDidCommit` / `TransactionIdDidAbort` 把 `TransactionLogFetch` 取到的 CLOG 状态转成布尔结果；遇到 `SUB_COMMITTED` 会沿 `SubTransGetParent` 递归查父事务，但 XID 早于 `TransactionXmin` 时不再查子事务映射。`TransactionIdCommitTree` 则将父 XID 和子 XID 数组交给 CLOG 的 `TransactionIdSetTreeStatus`。这里只说明 xact 状态机如何调用它；状态字节编码/写页分组/原子性边界属于 CLOG 机制，不重复展开。

## 怎么实现的



1. **语句边界驱动状态机**。`StartTransactionCommand` 看 `blockState`：`TBLOCK_DEFAULT` 时调 `StartTransaction` 并置 `TBLOCK_STARTED`；`BEGIN` 命令经 `TBLOCK_BEGIN` 转成 `TBLOCK_INPROGRESS`。每条语句完成时 `CommitTransactionCommandInternal` 在普通进行态执行 `CommandCounterIncrement`；遇到 `TBLOCK_END` 才进入顶层 `CommitTransaction`。外层 `CommitTransactionCommand` 用循环迭代处理嵌套 savepoint，避免深度递归。
2. **开始只初始化本地生命周期**。`StartTransaction` 先将 `CurrentTransactionState` 置为顶层结构，并断言状态为 `TRANS_DEFAULT`；接着置 `TRANS_START`、清空 XID/子 XID/子事务计数、保存用户与安全上下文，依据 `RecoveryInProgress()` 设成只读或使用默认事务属性，初始化 `AtStart_Memory` / `AtStart_ResourceOwner`，创建 virtual xid 并先锁入虚拟事务锁表再向 ProcArray 公告。接下来设 `transaction_timestamp()`、初始化 GUC/cache/after-trigger 状态，最后才置 `TRANS_INPROGRESS`。任何启动中途错误都会进入 abort wrapper，避免遗留半初始化资源。
3. **提交先跑可能执行用户代码的前置动作**。`CommitTransaction` 先检查 deferred triggers、关闭 portals（可能再次产生触发器，所以循环到稳定），再执行 pre-commit callbacks、并行清理、ON COMMIT 动作、待同步文件、通知队列与 SSI 检查。只有进入不可再调用用户代码的收尾阶段后，才持 `HOLD_INTERRUPTS`，置 `TRANS_COMMIT` 并禁用事务超时。
4. **持久提交由 `RecordTransactionCommit` 完成**。有 XID 的非并行 worker 会把提交信息写入 XACT WAL；如果要求同步提交，先 `XLogFlush` 再调用 `TransactionIdCommitTree` 更新 CLOG；异步提交则以提交 LSN 调用 `TransactionIdAsyncCommitTree`，该 LSN 被 CLOG 存在 `group_lsn[]` 里，`TransactionIdGetStatus` 会把它一起返回。这份 LSN 的真实消费者是 `heapam_visibility.c` 的 `SetHintBitsExt`：它用 `TransactionIdGetCommitLSN` 取 LSN 后判 `XLogNeedsFlush(commitLSN) && BufferGetLSNAtomic(buffer) < commitLSN`，两个条件都成立才**不**设置 hint bit——也就是说，异步提交的检查是在读侧按需做，而不是让人去阻塞等待。无 XID 事务不会强行分配 XID，也不会写普通 COMMIT 记录。并行 worker 不标记提交状态，由 leader 负责。
5. **对外宣布结束与资源释放有严格顺序**。`CommitTransaction` 在记录提交后调用 `ProcArrayEndTransaction`，但必须在释放事务锁之前；之后先放可被其他 backend 观察的资源，再释放锁，最后清理 backend-local GUC、SPI、snapshot、memory 等状态，清空 `fullTransactionId` 并回到 `TRANS_DEFAULT`。源码注释特别强调，等锁等待者被唤醒时事务要已经完整收尾。
6. **异常与回滚路径**。`AbortCurrentTransaction` 的循环 wrapper 按 `TBlockState` 决定简单回滚并清理，还是留在 `TBLOCK_ABORT` 等客户端显式 `ROLLBACK`。`AbortTransaction` 先 `HOLD_INTERRUPTS`、恢复 abort memory/resource owner、尽快释放所有 LWLock 与 buffer content lock、清理 LSN/锁等待；之后置 `TRANS_ABORT`，撤销通知等子系统动作，再由 `RecordTransactionAbort` 写 ABORT WAL 并调用 `TransactionIdAbortTree`。源码注释明确：abort WAL 不 flush，因为崩溃时默认推定事务已 abort 即可。最后 `ProcArrayEndTransaction`，状态留在 `TRANS_ABORT` 直至 `CleanupTransaction` 真正清除本地资源、回到 `TRANS_DEFAULT`。
7. **状态查询层不等同于运行中名单**。`TransactionIdDidCommit` 先查单项缓存，缓存只记不会再变化的 committed/aborted，不缓存 in-progress/sub-committed。普通 XID 才查 `TransactionIdGetStatus`；sub-committed 子事务则借 `pg_subtrans` 递归问父 XID。`TransactionIdDidAbort` 对显式 aborted 返回 true，但源码注释指出，崩溃前未清理的事务可能仍显示 in-progress，不能将它理解为「所有实际上回滚的事务都已显式标记 aborted」。

最后再补几处结构性的细节。第一，子事务有自己的 `TransactionStateData`，由 `StartSubTransaction` 压到栈上（`parent` 指向原来的当前状态），`CommitSubTransaction` 把它弹掉并把它的子事务号并入父的 `childXids`；`RollbackToSavepoint` 则回滚到某一层并清掉其上所有层。这样嵌套的保存点不需要递归，只需遍历链。

第二，`AtStart_Memory` 建立 `CurTransactionContext` 与 `TopTransactionContext` 两个内存上下文，事务结束时整块释放；`AtStart_ResourceOwner` 建立对应的资源拥有者，用来追踪这个事务打开的文件、持有的 buffer pin 与锁。释放时 `ResourceOwnerRelease` 分三段（`BEFORE_LOCKS`、`LOCKS`、`AFTER_LOCKS`），这个顺序对应「先放可见资源、再放锁、最后放后端本地资源」。

第三，`Xact_callbacks` 与 `SubXact_callbacks` 是给扩展用的回调链，在提交/回滚的若干时刻（PRE_COMMIT、COMMIT、ABORT、PREPARE 等）被调用；`xact.c` 自己并不依赖它们，但很多子系统（复制、统计、两阶段）靠它们完成收尾。

第四，事务特性（隔离级别、只读、可延迟）在事务链（`COMMIT AND CHAIN`）时要用 `SaveTransactionCharacteristics` 保存、`RestoreTransactionCharacteristics` 恢复 —— 因为 GUC 系统会在事务结束时把这些重置掉。

1. **语句边界驱动状态机**。`StartTransactionCommand` 看 `blockState`：`TBLOCK_DEFAULT` 时调 `StartTransaction` 并置 `TBLOCK_STARTED`；`BEGIN` 命令经 `TBLOCK_BEGIN` 转成 `TBLOCK_INPROGRESS`。每条语句完成时 `CommitTransactionCommandInternal` 在普通进行态执行 `CommandCounterIncrement`；遇到 `TBLOCK_END` 才进入顶层 `CommitTransaction`。外层 `CommitTransactionCommand` 用循环迭代处理嵌套 savepoint，避免深度递归。
2. **开始只初始化本地生命周期**。`StartTransaction` 先将 `CurrentTransactionState` 置为顶层结构，并断言状态为 `TRANS_DEFAULT`；接着置 `TRANS_START`、清空 XID/子 XID/子事务计数、保存用户与安全上下文，依据 `RecoveryInProgress()` 设成只读或使用默认事务属性，初始化 `AtStart_Memory` / `AtStart_ResourceOwner`，创建 virtual xid 并先锁入虚拟事务锁表再向 ProcArray 公告。接下来设 `transaction_timestamp()`、初始化 GUC/cache/after-trigger 状态，最后才置 `TRANS_INPROGRESS`。任何启动中途错误都会进入 abort wrapper，避免遗留半初始化资源。
3. **提交先跑可能执行用户代码的前置动作**。`CommitTransaction` 先检查 deferred triggers、关闭 portals（可能再次产生触发器，所以循环到稳定），再执行 pre-commit callbacks、并行清理、ON COMMIT 动作、待同步文件、通知队列与 SSI 检查。只有进入不可再调用用户代码的收尾阶段后，才持 `HOLD_INTERRUPTS`，置 `TRANS_COMMIT` 并禁用事务超时。
4. **持久提交由 `RecordTransactionCommit` 完成**。有 XID 的非并行 worker 会把提交信息写入 XACT WAL；如果要求同步提交，先 `XLogFlush` 再调用 `TransactionIdCommitTree` 更新 CLOG；异步提交则以提交 LSN 调用 `TransactionIdAsyncCommitTree`，该 LSN 被 CLOG 存在 `group_lsn[]` 里，`TransactionIdGetStatus` 会把它一起返回。这份 LSN 的真实消费者是 `heapam_visibility.c` 的 `SetHintBitsExt`：它用 `TransactionIdGetCommitLSN` 取 LSN 后判 `XLogNeedsFlush(commitLSN) && BufferGetLSNAtomic(buffer) < commitLSN`，两个条件都成立才**不**设置 hint bit——也就是说，异步提交的检查是在读侧按需做，而不是让人去阻塞等待。无 XID 事务不会强行分配 XID，也不会写普通 COMMIT 记录。并行 worker 不标记提交状态，由 leader 负责。
5. **对外宣布结束与资源释放有严格顺序**。`CommitTransaction` 在记录提交后调用 `ProcArrayEndTransaction`，但必须在释放事务锁之前；之后先放可被其他 backend 观察的资源，再释放锁，最后清理 backend-local GUC、SPI、snapshot、memory 等状态，清空 `fullTransactionId` 并回到 `TRANS_DEFAULT`。源码注释特别强调，等锁等待者被唤醒时事务要已经完整收尾。
6. **异常与回滚路径**。`AbortCurrentTransaction` 的循环 wrapper 按 `TBlockState` 决定简单回滚并清理，还是留在 `TBLOCK_ABORT` 等客户端显式 `ROLLBACK`。`AbortTransaction` 先 `HOLD_INTERRUPTS`、恢复 abort memory/resource owner、尽快释放所有 LWLock 与 buffer content lock、清理 LSN/锁等待；之后置 `TRANS_ABORT`，撤销通知等子系统动作，再由 `RecordTransactionAbort` 写 ABORT WAL 并调用 `TransactionIdAbortTree`。源码注释明确：abort WAL 不 flush，因为崩溃时默认推定事务已 abort 即可。最后 `ProcArrayEndTransaction`，状态留在 `TRANS_ABORT` 直至 `CleanupTransaction` 真正清除本地资源、回到 `TRANS_DEFAULT`。
7. **状态查询层不等同于运行中名单**。`TransactionIdDidCommit` 先查单项缓存，缓存只记不会再变化的 committed/aborted，不缓存 in-progress/sub-committed。普通 XID 才查 `TransactionIdGetStatus`；sub-committed 子事务则借 `pg_subtrans` 递归问父 XID。`TransactionIdDidAbort` 对显式 aborted 返回 true，但源码注释指出，崩溃前未清理的事务可能仍显示 in-progress，不能将它理解为「所有实际上回滚的事务都已显式标记 aborted」。

## 一次操作里数据怎么变


### 开始一个事务

`StartTransaction`：`s = &TopTransactionStateData; CurrentTransactionState = s`；断言 `s->state == TRANS_DEFAULT`。置 `TRANS_START`、`fullTransactionId = InvalidFullTransactionId`（尚未分配）。随机决定是否采样日志（`xact_is_sampled`）。置 `nestingLevel = 1`、`gucNestLevel = 1`、`childXids = NULL`、`nChildXids = 0`、`maxChildXids = 0`。`GetUserIdAndSecContext(&s->prevUser, &s->prevSecContext)`。若 `RecoveryInProgress()`：`startedInRecovery = true`、`XactReadOnly = true`；否则用默认值。置 `XactIsoLevel`、`XactDeferrable` 为默认，`forceSyncCommit = false`，`MyXactFlags = 0`。`subTransactionId = TopSubTransactionId`、`currentCommandId = FirstCommandId`、`currentCommandIdUsed = false`。`AtStart_Memory()`、`AtStart_ResourceOwner()`。取 `vxid.localTransactionId = GetNextLocalTransactionId()`，`VirtualXactLockTableInsert(vxid)`，写 `MyProc->vxid.lxid`。设 `xactStartTimestamp`（通常等于 `stmtStartTimestamp`；在非原子 SPI 上下文里另取；并行 worker 里用已设好的值）。`AtStart_GUC()`、`AtStart_Cache()`、`AfterTriggerBeginXact()`。最后 `s->state = TRANS_INPROGRESS`，并调度事务超时。

### 提交：从执行用户代码到持久化

`CommitTransaction`：`s->state` 不是 `TRANS_INPROGRESS` 就 WARNING；断言 `s->parent == NULL`。循环：`AfterTriggerFireDeferred()` 再 `PreCommit_Portals(false)`，直到没有 portal 要关为止（关闭游标可能又触发延迟触发器，所以循环）。然后 `CallXactCallbacks(XACT_EVENT_PRE_COMMIT)`、`AtEOXact_Parallel(true)`、`AfterTriggerEndXact(true)`、`PreCommit_on_commit_actions()`、`smgrDoPendingSyncs(true, ...)`、`AtEOXact_LargeObject(true)`、`PreCommit_Notify()`、`PreCommit_CheckForSerializationFailure()`（非并行 worker）。`HOLD_INTERRUPTS()`，`AtEOXact_RelationMap(true, ...)`，置 `TRANS_COMMIT`、清 `parallelModeLevel`、关超时。非并行 worker 调 `RecordTransactionCommit()` 得到 `latestXid`；并行 worker 不标提交，只 `ParallelWorkerReportLastRecEnd(XactLastRecEnd)`。然后 `ProcArrayEndTransaction(MyProc, latestXid)`。之后是清理：`CallXactCallbacks(XACT_EVENT_COMMIT)`、`ResourceOwnerRelease(..., BEFORE_LOCKS)`、`AtEOXact_Aio`、`AtEOXact_Buffers`、`AtEOXact_RelationCache`、`AtEOXact_TypeCache`、`AtEOXact_Inval(true)`、`AtEOXact_MultiXact`、`ResourceOwnerRelease(..., LOCKS)` 与 `AFTER_LOCKS`、`smgrDoPendingDeletes(true)`、`AtCommit_Notify`；再是一长串 `AtEOXact_*` 的后端本地清理；`ResourceOwnerDelete`、`AtCommit_Memory`；把状态字段清空，`XactTopFullTransactionId = InvalidFullTransactionId`，最后 `s->state = TRANS_DEFAULT`、`RESUME_INTERRUPTS()`。

### 提交的持久化细节

`RecordTransactionCommit` 先收集要写进记录的东西：`nrels = smgrGetPendingDeletes(true, &rels)`、`nchildren = xactGetCommittedChildren(&children)`、`ndroppedstats`、热备时 `xactGetCommittedInvalidationMessages`。`markXidCommitted = TransactionIdIsValid(xid)`。若无 XID：不能有待删文件（否则报错「cannot commit a transaction that deleted files but has no xid」）；有失效消息就 `LogStandbyInvalidations`；若 `!wrote_xlog` 直接跳到清理。若有 XID：`START_CRIT_SECTION()`、`MyProc->delayChkptFlags |= DELAY_CHKPT_IN_COMMIT`、`pg_write_barrier()`，`XactLogCommitRecord(...)` 写提交记录；若在追复制源则推进其 LSN；`TransactionTreeSetCommitTsData(xid, nchildren, children, timestamp, origin)` 写提交时间戳（b11）。然后判断是否立即刷：`(wrote_xlog && markXidCommitted && synchronous_commit > SYNCHRONOUS_COMMIT_OFF) || forceSyncCommit || nrels > 0` → `XLogFlush(XactLastRecEnd)` 后 `TransactionIdCommitTree(xid, nchildren, children)`；否则异步：`XLogSetAsyncXactLSN(XactLastRecEnd)` 与 `TransactionIdAsyncCommitTree(xid, nchildren, children, XactLastRecEnd)`。清 `DELAY_CHKPT_IN_COMMIT`、`END_CRIT_SECTION()`，算 `latestXid = TransactionIdLatest(...)`，若写了 WAL 且有 XID 则 `SyncRepWaitForLSN(XactLastRecEnd, true)`。

### 回滚

`AbortTransaction`：`HOLD_INTERRUPTS()`、关超时；`AtAbort_Memory()` 与 `AtAbort_ResourceOwner()`（用预留的上下文，保证内存耗尽时也能回滚）；`LWLockReleaseAll()`、`WaitLSNCleanup()`、`pgstat_report_wait_end()`、`pgstat_progress_end_command()`、`pgaio_error_cleanup()`、`UnlockBuffers()`、`XLogResetInsertion()`、`ConditionVariableCancelSleep()`、`LockErrorCleanup()`、`reschedule_timeouts()`、解除信号屏蔽。置 `TRANS_ABORT`，恢复用户与安全上下文，`ResetReindexState`、`ResetLogicalStreamingState`、`SnapBuildResetExportedSnapshotState`，`AtEOXact_Parallel(false)`；然后按顺序 `AfterTriggerEndXact(false)`、`AtAbort_Portals()`、`smgrDoPendingSyncs(false)`、`AtEOXact_LargeObject(false)`、`AtAbort_Notify()`、`AtEOXact_RelationMap(false)`、`AtAbort_Twophase()`。非并行 worker 调 `RecordTransactionAbort(false)` 得 `latestXid`。然后 `ProcArrayEndTransaction(MyProc, latestXid)`，再按与提交相同的骨架释放资源（传 false）。状态**留在** `TRANS_ABORT`，直到 `CleanupTransaction` 才清空并回到 `TRANS_DEFAULT`。

### 命令边界

`StartTransactionCommand`：`TBLOCK_DEFAULT` → `StartTransaction()` 并置 `TBLOCK_STARTED`；`TBLOCK_INPROGRESS` / `TBLOCK_IMPLICIT_INPROGRESS` / `TBLOCK_SUBINPROGRESS` → 什么也不做；`TBLOCK_ABORT` / `TBLOCK_SUBABORT` → 什么也不做；其余状态是错误。最后切到 `CurTransactionContext`。`CommitTransactionCommand` 用 `while (!CommitTransactionCommandInternal())` 迭代。`CommitTransactionCommandInternal`：`TBLOCK_STARTED` → `CommitTransaction()` 并回 `TBLOCK_DEFAULT`；`TBLOCK_BEGIN` → 转 `TBLOCK_INPROGRESS`；`TBLOCK_INPROGRESS` 等 → `CommandCounterIncrement()`；`TBLOCK_END` → `CommitTransaction()`、回 `TBLOCK_DEFAULT`，若 `s->chain` 则立即 `StartTransaction()` 并恢复事务特性；`TBLOCK_ABORT` 等由对应分支处理回滚。### 一次子事务的提交或回滚

`StartSubTransaction` 在保存点、`BEGIN ... EXCEPTION` 块或某些命令要求时被调用：它从当前层派生一个新状态，赋一个 `subTransactionId`（`GetCurrentSubTransactionId` 递增），建立这一层的资源拥有者与内存上下文，并把 `blockState` 置成 `TBLOCK_SUBBEGIN`。语句结束时 `CommitTransactionCommandInternal` 见到 `TBLOCK_SUBRELEASE` 就调 `CommitSubTransaction`：把这一层申请的资源交给父、把它的子事务号记进父的 `childXids`、把子事务的 `pg_subtrans` 映射与状态留待顶层提交时处理（见 b09/b10）。`ROLLBACK TO` 用 `TBLOCK_SUBRESTART` 调 `RollbackToSavepoint`：释放那一层之上的全部资源、回滚其上的修改，但保存点本身仍然存在。如果当前已经出错（`TBLOCK_SUBABORT`），`ROLLBACK TO` 同时会把事务从失败状态里救回来 —— 这正是 `EXCEPTION` 块能吞掉错误继续执行的原因。

## 边界与常见误解


- 以为 `BEGIN` 之后就有了 XID：没有。`StartTransaction` 只把 `fullTransactionId` 置为无效；真正分配在第一次需要它的操作里（b12）。
- 以为只读事务也会消耗 XID：不会，所以它们不会给回卷加压。
- 以为 `CommitTransaction` 一开始就进入不可打断的临界区：不是。前置动作（延迟触发器、关闭游标、ON COMMIT 动作）可能执行用户代码、可能出错，此时还能回滚；只有进入收尾才 `HOLD_INTERRUPTS` 并置 `TRANS_COMMIT`。
- 以为提交记录写完就算提交完成：还要更新 `pg_xact`；并且必须先让 `ProcArrayEndTransaction` 宣布「我不再运行」，才能放锁 —— 顺序反了，等待者会在事务尚未收尾时被唤醒。
- 以为同步提交与异步提交只是「等不等」：异步时 `pg_xact` 的更新也不等 WAL 刷盘，而是把提交 LSN 记进 `group_lsn`，由写页的人先刷 WAL（见 b09）；读侧检查 hint bit 时再决定要不要设。
- 以为回滚一定要把 ABORT 记录刷盘：不需要。崩溃后默认推定未提交的事务已中止，丢失 ABORT 记录不致命。
- 以为回滚结束状态就回到 `TRANS_DEFAULT`：`AbortTransaction` 把它留在 `TRANS_ABORT`，要等 `CleanupTransaction`。
- 以为事务回滚可以先慢慢清理锁：不。`AbortTransaction` 一上来就 `LWLockReleaseAll`、`UnlockBuffers`、`LockErrorCleanup`，先把可能挡路的都放掉。
- 以为并行 worker 会自己标提交或回滚：不会。它们只把 WAL 写到哪报告给 leader，由 leader 统一写提交/回滚状态。
- 以为 `TransactionIdDidAbort` 对「实际上被回滚了」的事务都返回真：崩溃时没有清理的事务在 `pg_xact` 里可能还是 in-progress，它只认显式标成 ABORTED 的。
- 以为子事务的提交是独立提交：`CommitSubTransaction` 只把子事务号记进父的 `childXids`，最终由顶层提交一并标状态。

## 关键取舍

**把「事务是否存在」与「永久 XID 是否分配」拆开。** `StartTransaction` 已进入 `TRANS_INPROGRESS`，但 `fullTransactionId` 仍无效；只有事务第一次做需要 XID 的事才在 `AssignTransactionId` 分配。这避免只读事务和不改变数据库状态的事务污染 XID 空间，代价是一些提交路径必须处理「有有效事务但无 XID」的分支：`RecordTransactionCommit` 对无 XID 事务不写 COMMIT WAL；若有需要传播的 invalidation 消息，它改写专门的消息记录。替代方案是启动时一律发号，实施简单但会让大量纯读事务加快回卷压力。

**先做可能失败的提交前工作，再进入提交临界区并落状态。** deferred trigger、portal 关闭、ON COMMIT 与 SSI 检查都可能报错，因此在这些结束前不能不可逆地标记已提交。进入 `TRANS_COMMIT` 后 `RecordTransactionCommit` 才先写 WAL，满足同步提交时先 flush，再写 CLOG committed 状态；如果反过来先落 CLOG，崩溃可能留下「状态显示 committed、提交记录却未持久」的矛盾。异步提交是明确的性能取舍：`TransactionIdAsyncCommitTree` 先把 commit LSN 与状态一起交给 CLOG，后续读取者需等 WAL flush，换较少的前台等待，代价是 postmaster 崩溃可能丢失事务。

**中断与错误路径显式分两段清理，而不试图把 abort 压成一个函数返回。** `AbortTransaction` 先进入 `TRANS_ABORT` 并清理必须立即释放的锁/等待状态，`CleanupTransaction` 再清空内存、snapshot、resource owner 并将状态复位；显式事务块在两者之间还可能留在 `TBLOCK_ABORT`，只允许后续 `ROLLBACK` 脱离。放弃的是简单线性流程，换来错误发生时仍保留客户端协议状态，避免把一个失败语句误当成整个会话已回到 idle。真实 caller 是 `AbortCurrentTransactionInternal`：普通语句块错误立即 Abort+Cleanup，而显式 `BEGIN` 内错误只 Abort 并保持 `TBLOCK_ABORT` 等待 rollback。

**`TransactionIdDidAbort` 的判定不止一条路径，且对 crash 遗留 XID 不做推断。** 源码事实：`TRANSACTION_STATUS_ABORTED` 直接返回 true；`TRANSACTION_STATUS_SUB_COMMITTED` 会走 `SubTransGetParent` 递归查父事务，且在递归前先判 XID 是否早于 `TransactionXmin` —— 若早于则假定父事务随崩溃遗弃了子事务登记，直接返回 true；`SubTransGetParent` 取不到有效父 XID 时先 elog WARNING 再返回 true。只有 crash 后仍为 `IN_PROGRESS` 的状态返回 false（源码注释明言这类 XID 实际上已被回滚，但不因此判为 abort）。放弃的是「单次调用给出所有终局」的强语义，代价是 caller 常需配合 `TransactionIdIsInProgress` / `TransactionIdDidCommit` 组合判定；替代方案是把每个 crash 遗留 XID 在恢复期同步补写为 aborted，恢复阶段将承担额外全量清理与持久化成本。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xact.c` | `StartTransaction` | 建立顶层 `TransactionStateData` 生命周期、事务内存/资源拥有者、virtual xid 与本地事务属性；不立即发永久 XID |
| `src/backend/access/transam/xact.c` | `CommitTransaction` | 提交的编排器：触发 pre-commit 工作，最终调用 `RecordTransactionCommit`，然后结束 ProcArray 状态并按依赖顺序释放资源 |
| `src/backend/access/transam/xact.c` | `AbortTransaction` | 回滚的低层收尾器：解除等待与轻量锁、撤销子系统动作、写 abort 记录并结束 ProcArray 状态，但将最终本地清理留给 `CleanupTransaction` |
| `src/backend/access/transam/transam.c` | `TransactionIdDidCommit` | 读 CLOG 状态并把 committed/sub-committed 状态转成事务结局查询；子事务可能经 `pg_subtrans` 递归追父 XID |
| `src/backend/access/transam/transam.c` | `TransactionIdDidAbort` | 三条判定路径：显式 aborted 直接 true；sub-committed 递归查父 XID（XID 早于 `TransactionXmin` 或取不到父登记时也判 true）；crash 遗留 `IN_PROGRESS` 判 false |
| `src/backend/access/transam/transam.c` | `TransactionIdCommitTree` | CLOG 状态写入的高层适配器，将父 XID 与子 XID 数组转交 `TransactionIdSetTreeStatus`；不负责事务块状态迁移 |

| `src/backend/access/transam/xact.c` | `StartTransaction` | 事务开始：本地上下文与虚拟事务号 |
| `src/backend/access/transam/xact.c` | `CommitTransaction` | 提交编排：前置动作、持久化、清理 |
| `src/backend/access/transam/xact.c` | `RecordTransactionCommit` | 写提交 WAL、同步或异步更新 pg_xact |
| `src/backend/access/transam/xact.c` | `AbortTransaction` | 回滚编排：先放锁，再记录与清理 |
| `src/backend/access/transam/xact.c` | `StartTransactionCommand` | 每条语句开始时的状态推进 |
| `src/backend/access/transam/xact.c` | `CommitTransactionCommandInternal` | 每条语句结束时按块状态决定动作 |
| `src/backend/access/transam/xact.c` | `CleanupTransaction` | 把事务状态真正清回 TRANS_DEFAULT |
| `src/backend/access/transam/transam.c` | `TransactionIdDidCommit` | 把持久状态读成布尔，递归处理 SUB_COMMITTED |
| `src/backend/access/transam/transam.c` | `TransactionIdCommitTree` | 把事务树交给 CLOG 写状态 |

## 参考


- [PostgreSQL 文档：事务管理](https://www.postgresql.org/docs/current/tutorial-transactions.html) —— 客户端事务块 begin/commit/rollback 的外部语义
- [PostgreSQL 文档：事务隔离与 MVCC](https://www.postgresql.org/docs/current/transaction-iso.html) —— 提交状态与并发可见性的关系
- [PostgreSQL 官方源码：xact.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xact.c) —— 事务生命周期编排实现

- [PostgreSQL 官方文档：事务管理与保存点](https://www.postgresql.org/docs/current/transaction-iso.html)
- [PostgreSQL 官方文档：BEGIN 与 COMMIT](https://www.postgresql.org/docs/current/sql-begin.html)
- [PostgreSQL 源码：xact.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xact.c)
- [PostgreSQL 源码：transam.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/transam.c)

## 与主核 / AI 的关系


暂无直接对应。

事务生命周期的编排给了一个通用模板：**先做可能失败、可能回调外部代码的事；进入不可回头的阶段后不再执行用户代码；把持久化放在临界区里；对外宣布结果之后才释放别人等待的资源；最后做纯本地的清理。** 几乎所有需要「多步操作要么全成要么全不成」的系统，都能在顺序上找到同样的三段。

