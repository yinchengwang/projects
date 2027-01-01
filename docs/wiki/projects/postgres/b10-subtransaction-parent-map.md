---
project: postgres
feature: subtransaction-parent-map
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/subtrans.c
    symbols: [SubTransSetParent, SubTransGetParent]
---

# 子事务父映射

<figure class="wiki-viz" data-viz="postgres-b10-subtransaction-parent-map" data-kind="flow-chart" data-title="子事务父映射：pg_subtrans 的可丢弃设计"></figure>

## 一句话职责


`pg_subtrans` 为近期子事务保存其直接父 XID，使事务状态检查路径在内存缓存不足时能够沿关系恢复到祖先事务。

每个普通子事务的 XID 对应一个父 TransactionId 槽；`SubTransSetParent` 建立 subXID→parent XID 映射，`SubTransGetParent` 查回直接父项。存储按 XID 定位 SLRU 页，页内每项是 `TransactionId`，表内容不是 commit/abort 状态位，也不决定某事务当前是否仍运行。

## 先讲个场景




PostgreSQL 支持嵌套事务：`BEGIN` 之后可以 `SAVEPOINT a`，再 `SAVEPOINT b`；`ROLLBACK TO a` 会撤销 a 之后的所有修改。每个 `SAVEPOINT` 都会分配一个自己的 XID（子事务），但子事务的提交并不等于整个事务提交 —— 它要等最顶层的事务最终决定。所以当系统看到某个子事务的 XID 时，常常需要问：**它的父是谁？一路往上，顶层又是谁？** 只有知道顶层，才能判断「这个子事务所属的事务是不是还活着、是不是在某个快照的活跃列表里」。
这个父子映射放在 `pg_subtrans` 里：按 XID 直接寻址，每项 4 字节存父 XID。它也是走 SLRU 缓存的一张小表，但和 `pg_xact` 有一个根本区别：**它不需要在崩溃后保留**。理由很直白 —— 崩溃后所有未提交的事务都没了，活着的子事务根本不存在；重启时要处理的只是恢复了的事务（如准备事务）可能引用的范围，把这些范围重新清出来就够了。所以 `pg_subtrans` 没有 WAL、没有重做函数，启动时主动清零、扩展新页时也清零。
这一页讲 `subtrans.c`：存储布局、写映射的约束、读映射、沿父链找顶层、以及这个「可丢弃」生命周期的几个函数。通用 SLRU 机制在 b08，提交状态在 b09。

## 数据结构长什么样




### 页与槽

`SUBTRANS_XACTS_PER_PAGE = BLCKSZ / sizeof(TransactionId)` —— 8KB 页、4 字节一项，得到 2048。`TransactionIdToPage(xid) = xid / SUBTRANS_XACTS_PER_PAGE`，`TransactionIdToEntry(xid) = xid % SUBTRANS_XACTS_PER_PAGE`。页里就是一个 `TransactionId[]`，没有页头、没有位域；第 `entryno` 项存的是这个 XID 的直接父。值 `InvalidTransactionId`（0）表示没有父 —— 对顶层事务是这样，对「还没设置映射的子事务」也是这样，读的人要靠上下文区分（例如通过 XID 是否在 `PGPROC` 的子事务列表里）。

### SLRU 实例的配置

`SubTransSlruDesc`（宏 `SubTransCtl`）由 `SUBTRANSShmemRequest` 用 `SimpleLruRequest` 配置：`name = "subtransaction"`、`Dir = "pg_subtrans"`、`long_segment_names = false`、`nslots = SUBTRANSShmemBuffers()`、`sync_handler = SYNC_HANDLER_NONE`（不登记 fsync 请求）、`PagePrecedes = SubTransPagePrecedes`、`errdetail_for_io_error = subtrans_errdetail_for_io_error`，以及两个 tranche 编号。注意 `nlsns` 没设（为 0），所以没有 LSN 组，也没有写页前刷 WAL 的路径 —— 它压根不写 WAL。`subtransaction_buffers` 为 0 时自动调：`SimpleLruAutotuneBuffers(512, 1024)`，即共享缓冲池每 512 个单位配一个、上限 1024 个槽。

### 两个函数用到的约定

`SubTransSetParent(xid, parent)` 断言 `TransactionIdIsValid(parent)` 与 `TransactionIdFollows(xid, parent)` —— 父必须有效，而且按环绕意义「比子晚」的 XID 反过来意味着父是先分配的，所以子 XID 必须在父之后。`SubTransGetParent(xid)` 断言 `TransactionIdFollowsOrEquals(xid, TransactionXmin)`，并对 `!TransactionIdIsNormal(xid)` 直接返回无效。`SubTransPagePrecedes(page1, page2)` 把页号还原成 XID 再比较（加一个 `FirstNormalTransactionId + 1` 的偏移做校正），并用 `TransactionIdPrecedes` 处理环绕。### 为什么是「一项四字节」的普通数组

`pg_subtrans` 存的是「XID → XID」的映射。一个 XID 是 32 位整数，映射的值也是一个 XID，所以每一项最自然的形状就是一个 `TransactionId`。它不需要任何压缩：子事务的数量远少于事务总数，页里的大多数项长期是零（没有父）。也不需要页头或校验：这份数据丢了可以重建（见下文「可丢弃」的生命周期），读错了也不会造成比「重建一次」更严重的后果。所以它几乎是所有 SLRU 里最简单的一张表。

### 为什么每页是 2048 项

`SUBTRANS_XACTS_PER_PAGE = BLCKSZ / sizeof(TransactionId)`：8KB 页除以 4 字节，恰好整除。这与 CLOG 的「每字节四位、两位一个」不同：那边要位运算，这边直接下标。源码注释还指出：由于 XID 在 `0xFFFFFFFF` 处回绕，页号也在 `0xFFFFFFFF / 每页项数` 处回绕，段号同样。除了截断时的比较要处理环绕，别处不必特意管它。

### `TransactionXmin` 作为边界

`TransactionXmin` 是「当前还在被引用或可能被查询的最老 XID」的全局下界。任何比它老的映射都不会再被问到 —— 因为不会有哪个活跃快照需要追溯到那么早的子事务。读接口用断言要求 `xid` 不早于 `TransactionXmin`，`SubTransGetTopmostTransaction` 在遇到父早于它时停下。截断也以它为界：`TruncateSUBTRANS(oldestXact)` 的入参就是某个运行中事务的最老 `TransactionXmin`，截断只删更早的段。

最后一点：`SlruOpts` 里 `PagePrecedes` 的注释要求，凡是用 `SimpleLruTruncate` 的 SLRU，这个比较都必须是模运算意义上的「更早」。`SubTransPagePrecedes` 正是这样写的：它先把页号还原成 XID，再交给 `TransactionIdPrecedes` 处理环绕，而不是直接比较两个页号的大小。

## 机制是什么



每个普通子事务的 XID 对应一个父 TransactionId 槽；`SubTransSetParent` 建立 subXID→parent XID 映射，`SubTransGetParent` 查回直接父项。存储按 XID 定位 SLRU 页，页内每项是 `TransactionId`，表内容不是 commit/abort 状态位，也不决定某事务当前是否仍运行。

该机制只负责子事务父映射，不负责 CLOG/pg_xact 提交状态（b09）、XID 分配，也不取代 ProcArray 的活跃事务集合或 MultiXact 成员关系。`SubTransGetTopmostTransaction` 可沿父映射迭代，但读取范围受 `TransactionXmin` 约束：更早映射可能已回收，返回中间祖先对特定活跃事务判断仍足够。

这张表可以理解成**事务树的父指针数组**。事务树是嵌套事务的自然产物：根是顶层事务，每个子事务挂在自己的直接父节点下。有了父指针，两个问题才能回答：一是「这个 XID 的修改最终算不算数」（取决于根事务提交与否），二是「这个 XID 所在的事务是否还活跃」（ProcArray 里可能只记着顶层事务的 XID 与一段子事务号，判断某个子事务时得先找到它的根）。

它之所以能被设计成「可以随时丢弃」，是因为这张表服务的对象是**当前还存在的事务**。崩溃之后，未提交事务的全部状态都被放弃；能从崩溃中活下来的只有已提交的结果（已经在 WAL 与 pg_xact 中定型），以及少数被持久化的状态（如 prepared 事务）。所以启动时把活跃范围重新清零、把历史截掉，不会让任何还需要回答的问题失去答案。

再补一层它与其他事务状态的关系。一个 XID 有三种不同的「身份问题」：它分配了没有（XID 分配器回答）、它有没有结果（pg_xact 回答）、它属于哪个顶层事务（pg_subtrans 回答）。第三个问题之所以必须存在，是因为 PostgreSQL 让每个子事务也有自己的 XID：在 WAL 记录、锁、快照里出现的往往是一个子事务的 XID，而最终「算不算数」要看它的根。没有这张表，就只能把子事务的所有信息都摊平到根上去记，那会让每个记录都背上整条祖先链。

## 怎么实现的




1. `SubTransSetParent` 计算子 XID 所在页和 entry，验证 parent 合法且按分配顺序早于 child；获取该页 bank lock 并 `SimpleLruReadPage` 读入。
2. 页内映射必须从 invalid 变为所给 parent；重复写相同 parent 可接受，但从一个有效父 XID 改成另一有效值属于结构损坏，调试断言阻止覆盖。成功时标记 SLRU 页 dirty 并释放锁。
3. `SubTransGetParent` 确认请求 XID 不早于 `TransactionXmin`，非普通 XID（bootstrap/frozen）直接返回 invalid；普通 XID 通过只读 SLRU 页读取 entry，在释放 bank lock 后返回父 XID。
4. 子事务登记在分配/子事务路径建立映射；`ExtendSUBTRANS` 在页边界零化新页，启动恢复时 `StartupSUBTRANS` 将当前活跃 XID 范围的页清零，因为源码不要求 crash 后旧 pg_subtrans 映射本身持久有效。checkpoint 写脏页主要是把 I/O 移给 checkpointer，并非该状态的正确性前提。
5. 向上追祖先时，父 XID 按约定必须早于 child；发现 parent 不早于 child 会报错避免损坏映射导致无限循环。追溯到 `TransactionXmin` 前停止，容许返回最近可用的中间父项。

再补两点它与别的 SLRU 使用者的对照。第一，它在配置里把 `sync_handler` 设为 `SYNC_HANDLER_NONE`，意味着写出去的页不登记 fsync 请求 —— 进一步印证了这个文件的状态不需要持久性保证；页被写出去主要是为了腾出缓冲区或顺手写掉。第二，`extend`/`startup`/`truncate` 这三个生命周期函数分别对应三种「让旧内容不算数」的方式：新页直接归零（不读磁盘）、启动把活跃范围归零、截掉彻底用不到的历史段。它们合起来确保这份「可丢」的数据不会因为磁盘上残留的旧值而被误读。

关于缓冲的大小：`subtransaction_buffers` 默认自动调，共享缓冲池越大，给的槽越多，上限 1024（以 8KB 页计约 8MB）。这是沿用 CLOG 的调参公式；两者处在同一条最热的路径上。

1. `SubTransSetParent` 计算子 XID 所在页和 entry，验证 parent 合法且按分配顺序早于 child；获取该页 bank lock 并 `SimpleLruReadPage` 读入。
2. 页内映射必须从 invalid 变为所给 parent；重复写相同 parent 可接受，但从一个有效父 XID 改成另一有效值属于结构损坏，调试断言阻止覆盖。成功时标记 SLRU 页 dirty 并释放锁。
3. `SubTransGetParent` 确认请求 XID 不早于 `TransactionXmin`，非普通 XID（bootstrap/frozen）直接返回 invalid；普通 XID 通过只读 SLRU 页读取 entry，在释放 bank lock 后返回父 XID。
4. 子事务登记在分配/子事务路径建立映射；`ExtendSUBTRANS` 在页边界零化新页，启动恢复时 `StartupSUBTRANS` 将当前活跃 XID 范围的页清零，因为源码不要求 crash 后旧 pg_subtrans 映射本身持久有效。checkpoint 写脏页主要是把 I/O 移给 checkpointer，并非该状态的正确性前提。
5. 向上追祖先时，父 XID 按约定必须早于 child；发现 parent 不早于 child 会报错避免损坏映射导致无限循环。追溯到 `TransactionXmin` 前停止，容许返回最近可用的中间父项。

几个接口的细节再强调一下。`SubTransSetParent` 取页时传的 `write_ok` 为真 —— 因为这里没有 WAL 需要先刷，不必等一个正在写的页完成。`SubTransGetParent` 用的是 `SimpleLruReadPage_ReadOnly`：它不需要调用方预先持锁，返回时持共享锁，读完由调用方 `LWLockRelease(SimpleLruGetBankLock(...))` 释放 —— 所以函数里那句释放是「释放只读入口拿到的锁」，不是自己拿的。`BootStrapSUBTRANS` 用 `SimpleLruZeroAndWritePage(SubTransCtl, 0)` 而非只清零：初始化时要让磁盘上真的有一页存在。

还要说清它「没有」什么。没有 `redo` 函数 —— 因此在恢复重放里看不到任何与 pg_subtrans 有关的记录；没有 LSN 组 —— 所以 SLRU 写页前不会为它去刷 WAL；没有 fsync 请求处理器 —— 所以它的脏页写出后不会登记同步请求。这三个「没有」是同一个决定的三面：这份数据不要求跨崩溃存活。换来的约束是：任何需要它跨崩溃有效的场合都必须自己重建，恢复路径里对子事务的处理正是这样做的。

## 一次操作里数据怎么变




### 写：建一条父子关系

`SubTransSetParent(xid, parent)`：算页和槽；`SimpleLruGetBankLock(SubTransCtl, pageno)` 拿排他锁；`SimpleLruReadPage(SubTransCtl, pageno, true, &xid)` 取槽（第三个参数 `write_ok = true`：因为不涉及 WAL，不等正在写的页也可以）。取 `ptr = page_buffer[slotno] + entryno`。若 `*ptr != parent`：断言 `*ptr == InvalidTransactionId`（也就是说，不允许把一个有效父改写成另一个），然后 `*ptr = parent`，`page_dirty[slotno] = true`。若相等，说明之前已经设过，什么都不做。放锁。

谁会在什么时候调用它？子事务被分配 XID 之后，在登记为活跃子事务的同时建立映射；另外，从 WAL 重放或恢复出来的事务（比如 prepared transaction 的子事务）也要补建它的父链 —— 重放里子事务的提交只写 pg_xact 而不写 WAL，所以恢复时必须靠别的方式把父关系补上。`SubTransGetTopmostTransaction` 的调用者包括可见性判断、`GetNewTransactionId` 一带的事务号处理，以及各种需要把 XID 归到顶层的地方。

### 读：拿一个父

`SubTransGetParent(xid)`：断言 xid 在 `TransactionXmin` 之后；若不是普通 XID 返回无效（引导事务与冻结的 XID 没有父）。`SimpleLruReadPage_ReadOnly(SubTransCtl, pageno, &xid)` 拿槽 —— 这个只读入口自己管理锁：进来时不必持锁，返回时持共享锁；读 `page_buffer[slotno]` 的第 `entryno` 项；放掉 bank 锁，返回这个值。

### 往上追：到顶为止

`SubTransGetTopmostTransaction(xid)`：`parentXid = previousXid = xid`。循环条件 `TransactionIdIsValid(parentXid)`：先 `previousXid = parentXid`；若 `TransactionIdPrecedes(parentXid, TransactionXmin)` 就 `break`（已到能查的边界）；否则 `parentXid = SubTransGetParent(parentXid)`；然后检查 `TransactionIdPrecedes(parentXid, previousXid)` —— 不成立就 `elog(ERROR, "pg_subtrans contains invalid entry: xid %u points to parent xid %u")`。最后返回 `previousXid`。注释说明：因为不能查 `TransactionXmin` 之前的历史，这个函数可能返回一个中间祖先而不是真正的顶层；但凡是这么早的 XID，在「顶层是否还在运行」的判断里彼此等价。

### 启动、扩展与截断

`BootStrapSUBTRANS` 在初始化时 `SimpleLruZeroAndWritePage(SubTransCtl, 0)`。`StartupSUBTRANS(oldestActiveXID)` 在启动时（`nextXid` 已定之后）从 `TransactionIdToPage(oldestActiveXID)` 到 `nextXid` 所在页，逐页 `SimpleLruZeroPage`；页号递增要处理环绕（超过 `MaxTransactionId` 对应页就回到 0）；同一 bank 的页不重复取锁。`ExtendSUBTRANS(newestXact)` 只在新 XID 是页首时动作（同样有 `FirstNormalTransactionId` 的特例）：拿那个页的 bank 锁、`SimpleLruZeroPage`、放锁。`TruncateSUBTRANS(oldestXact)` 先 `TransactionIdRetreat(oldestXact)`，再算截止页并 `SimpleLruTruncate(SubTransCtl, cutoffPage)` —— 注释解释为什么退一格：如果 `oldestXact` 恰好是某页第一项且等于 `nextXID`，那一页还不存在，直接拿它当 cutoff 会触发 SLRU「回绕」保护而拒绝截断。`CheckPointSUBTRANS` 只是 `SimpleLruWriteAll(SubTransCtl, true)`，源码注释明确说这不是正确性需要，只是让 I/O 由 checkpointer 来做。### 一次页边界上的变化

当 `nextXid` 递增到某页的第一个 XID 时，`GetNewTransactionId` 会调 `ExtendSUBTRANS(newestXact)`。这个函数先检查 `TransactionIdToEntry(newestXact) != 0 && !TransactionIdEquals(newestXact, FirstNormalTransactionId)` —— 不是页首就直接返回（这是绝大多数调用的情形，所以它很快）；是页首则算页号、拿该页的 bank 锁、`SimpleLruZeroPage(SubTransCtl, pageno)`、放锁。`SimpleLruZeroPage` 会把这个页的槽标记为「零页」并更新 `latest_page_number`：所以从这一刻起，这一整页的映射都从「无父」开始，不管磁盘上原来在那儿写着什么。

如果这一页原来在缓存里、还是脏的，`SimpleLruZeroPage` 会先把它写出去；然后把它清成零页再继续用。换句话说，「扩展」这个动作在语义上是「把旧内容作废」，在实现上会借用 SLRU 的正常淘汰与写回路径。

## 边界与常见误解




- 以为 `pg_subtrans` 与 `pg_xact` 一样需要 WAL 保护：不。它没有 WAL 记录、没有重做函数，代码明确说不需要跨崩溃保留。
- 以为启动后磁盘上的旧映射仍然可用：`StartupSUBTRANS` 会把从最老活跃 XID 到 nextXid 的页零掉；`ExtendSUBTRANS` 每进入新页也零掉（不看磁盘上原来是什么）。
- 以为同一个子事务可以改父：不能。写入时断言旧值必须是无效；从有效改成另一个有效是数据损坏。
- 以为 `SubTransGetTopmostTransaction` 总能给出真正的顶层：不一定，父链走到 `TransactionXmin` 之前就会停，返回的可能是中间祖先。
- 以为返回中间祖先是个 bug：不是。它也显式报错 `pg_subtrans contains invalid entry` 来防御环（父必须早于子）。
- 以为顶层事务在 `pg_subtrans` 里也有一项无效值作为标记：所有没设过映射的槽都是无效值，顶层事务与「还没设的子事务」在这个字段上无法区分。
- 以为 `TransactionXmin` 之前的查询只是返回无效：`SubTransGetParent` 有断言，调试构建下直接失败。
- 以为 `TruncateSUBTRANS` 的截止页就是 oldestXact 所在页：它先回退一个 XID，避免「页首且等于 nextXID」的情形触发了回绕保护。
- 以为 checkpoint 写 `pg_subtrans` 是正确性所需：源码说得明白，只是把写 I/O 的活交给 checkpointer。

## 关键取舍


- **只保留直接父映射而非每个子事务重复存顶层 XID（源码事实）**：节省存储，查顶层需逐级读取父链；若每项存完整祖先信息，写入和维护成本将随层级变化且更新更多。
- **不把 crash 后 pg_subtrans 当作可靠历史（源码事实）**：startup 重置仍可能被引用的活动范围并随页扩展重新初始化；恢复时依赖其他恢复状态重建所需关系。强制持久化所有映射可减少启动重建，但需承受更重 WAL/同步开销，源码明确说明当前设计不假设跨崩溃有效。
- **用 TransactionXmin 划定可查询范围（源码事实）**：越界请求由断言拒绝，追顶层时遇到已回收历史可退回中间祖先；对于活跃状态检查足够，但不能用该结果做任意久远历史的完整父树审计。

- **只保留直接父映射而非每个子事务重复存顶层 XID（源码事实）**：节省存储，查顶层需逐级读取父链；若每项存完整祖先信息，写入和维护成本将随层级变化且更新更多。
- **不把 crash 后 pg_subtrans 当作可靠历史（源码事实）**：startup 重置仍可能被引用的活动范围并随页扩展重新初始化；恢复时依赖其他恢复状态重建所需关系。强制持久化所有映射可减少启动重建，但需承受更重 WAL/同步开销。
- **用 TransactionXmin 划定可查询范围（源码事实）**：越界请求由断言拒绝，追顶层时遇到已回收历史可退回中间祖先；对于活跃状态检查足够，但不能用该结果做任意久远历史的完整父树审计。
- **「可丢弃」换掉 WAL**：pg_subtrans 没有 WAL 记录、没有 redo 函数、`sync_handler` 为 `SYNC_HANDLER_NONE`。代价是崩溃后必须重建成活事务可能引用的全部映射；收益是子事务提交这条热路径完全不必为父映射写日志或刷盘。
- **新页直接归零、不看磁盘旧内容**：`ExtendSUBTRANS` 只调 `SimpleLruZeroPage`。这让「旧的不算数」在实现上最省事，代价是如果某一页本应保留却进了这个分支就会丢数据 —— 所以它只在页首 XID 触发。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/subtrans.c` | `SubTransSetParent` | 在对应 SLRU 页中只允许写入子事务的直接父 XID |
| `src/backend/access/transam/subtrans.c` | `SubTransGetParent` | 从近期映射页取回直接父项，过滤非普通 XID |

| `src/backend/access/transam/subtrans.c` | `SubTransSetParent` | 写入 XID 到父 XID 的映射 |
| `src/backend/access/transam/subtrans.c` | `SubTransGetParent` | 只读查一个 XID 的直接父 |
| `src/backend/access/transam/subtrans.c` | `SubTransGetTopmostTransaction` | 沿父链上溯，遇 TransactionXmin 停 |
| `src/backend/access/transam/subtrans.c` | `StartupSUBTRANS` | 启动时把活跃范围各页清零 |
| `src/backend/access/transam/subtrans.c` | `ExtendSUBTRANS` | 新页第一个 XID 时零出该页 |
| `src/backend/access/transam/subtrans.c` | `TruncateSUBTRANS` | 回退一个 XID 后按截止页截断 |
| `src/backend/access/transam/subtrans.c` | `SubTransPagePrecedes` | 处理 XID 环绕的页序比较 |

## 与主核 / AI 的关系


暂无直接对应。父链可帮助区分子事务与其顶层事务，但不能据此替代主核的事务树、状态查询或快照表示。

这张表是「可以随时扔掉的状态」的好例子：它只服务于还活着的事务，所以不需要 WAL、不需要持久化，崩溃后清零重建即可。由此产生的收益是热路径上的写入只是一次内存改值。对任何系统来说，先问清「这份状态丢了能不能重建」往往比想办法把它写进日志更划算。

## 参考


- [PostgreSQL 官方源码：subtrans.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/subtrans.c) —— 支撑直接父映射、启动清零与有效查询范围。
- [PostgreSQL 官方源码：slru.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/slru.c) —— 支撑父映射页缓存的共享读写机制（具体通用算法见 b08）。
- [PostgreSQL 文档：事务 ID](https://www.postgresql.org/docs/current/transaction-id.html) —— 支撑 XID 与子事务背景概念。

- [PostgreSQL 官方文档：子事务与保存点](https://www.postgresql.org/docs/current/subxacts.html)
- [PostgreSQL 源码：subtrans.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/subtrans.c)
- [PostgreSQL 源码：subtrans.h](https://github.com/postgres/postgres/blob/master/src/include/access/subtrans.h)
- [PostgreSQL 官方文档：pg_subtrans 的文件布局](https://www.postgresql.org/docs/current/storage-file-layout.html)

