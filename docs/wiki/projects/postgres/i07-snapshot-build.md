---
project: postgres
feature: snapshot-build
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/snapbuild.c
    symbols: [AllocateSnapshotBuilder, SnapBuildProcessRunningXacts, SnapBuildBuildSnapshot]
---

# 逻辑解码快照构建

<figure class="wiki-viz" data-viz="postgres-i07-snapshot-build" data-kind="flow-chart" data-title="逻辑解码快照构建"></figure>

## 一句话职责


SnapBuild 依据 WAL 中的 running xacts 记录推算出一个可安全开始解码的一致点，并把该点的「哪些事务已提交」编码成解码期使用的历史快照。

讲逻辑解码的历史快照构建（SnapBuild）：状态机从 START 经 BUILDING、FULL 到 CONSISTENT，靠 running xacts 记录推进，维护 committed/catchange xid 集合，构造并序列化 SNAPSHOT_HISTORIC_MVCC 快照。

## 先讲个场景



逻辑解码读的是 WAL 记录。一条记录可能写着「表 OID 16385 的第 2 列被更新了」，解码器要把它变成「表 t 的 name 列变成了 'x'」—— 这中间需要去查阅系统目录（`pg_class`、`pg_attribute`、`pg_type`），把 OID 解析成表名、列名、类型。可是这里的棘手之处是：**解码是“事后”发生的**。当日志记录被写入时，表 t 可能只有 2 列；而现在（解码时）它可能有 5 列。如果解码器用当前的目录去解析，就会把旧记录解释错。

所以逻辑解码需要一个「**历史快照**」：在某些历史时刻（某个事务发生时）的 catalog 是什么样。`snapbuild.c` 做的就是构建这样一份快照：它从 WAL 里的 `xl_running_xacts` 记录（记录着某一时刻正在运行的事务）逐步推断出「哪些事务在解码起点已经提交、但它们的 WAL 还没被读到」，把这些 xid 收集起来 —— 这样当解码器遇到这些事务的变更时，就能知道它们是否已经提交、在快照中应该怎样被看待。这个状态机必须一步步推进，直到到达一个「一致点」（`SNAPBUILD_CONSISTENT`），此后解码输出才可信。

本页讲这个状态机：`SnapBuild` 的结构、四个状态如何推进、committed/catchange 集合的维护、快照对象的构造与序列化/恢复。它不是变更排序（RebufferBuffer 那一页的事），也不是解码的上下文与插件回调（logical.c 那一页）。

## 数据结构长什么样




### `SnapBuild`：集合与阈值

`SnapBuild`（`snapbuild.h`，在 `snapbuild.c` 里的私有结构）里有：`context`（它自己的 AllocSet 内存上下文）、`state`（上述四个状态）、`committed`（一个 xip 集合：`xip` 指针、`xcnt`、`xcnt_space` 容量、`includes_all_transactions` 标志）、`catchange`（catalog 变更事务的 xid 集合，用于判断「某个 catalog 元组是否被这个事务修改过」）、`xmin`、`xmax`、`start_decoding_at`、`initial_xmin_horizon`、`building_full_snapshot`、`in_slot_creation`、`next_phase_at`、`serialized` 路径、`two_phase_at`、以及 `ondisk`（从磁盘恢复的快照）等。`committed.xip` 就是「必须当作已提交的事务 xid」的数组，`includes_all_transactions` 为真表示「还没有排除掉任何已提交的事务」。

### `SnapshotData` 被借用的两个数组

`SnapBuildBuildSnapshot` 生成的是一个标准的 `SnapshotData` 结构，只是 `snapshot_type` 被设为 `SNAPSHOT_HISTORIC_MVCC`。这里有一个关键的设计：**它借用了普通 MVCC 快照的 `xip`/`subxip` 字段**来存放「按已提交处理的事务集合」。在普通快照里 `xip` 是「正在运行的事务」（对它们视为不可见）；而在这个历史快照里，`xip` 被复用为「必须当作已提交、但可能还没在日志里读到的事务」—— 源码注释直言这是 "We misuse the original meaning"。之所以这么做，是为了能直接复用 MVCC 的可见性判断代码（如 `heapam_visibility.c`）：例如插入可见性、删除可见性都依赖 snapshot 的 xmin/xmax/xip 数组。这种借用节省了一套新快照结构，但也要求阅读者清楚这里 `xip` 的语义变了。

### `SnapBuildState` 枚举与 xid 集合的三个操作

状态枚举定义在 `snapbuild.h`：`SNAPBUILD_START = -1`、`SNAPBUILD_BUILDING_SNAPSHOT = 0`、`SNAPBUILD_FULL_SNAPSHOT = 1`、`SNAPBUILD_CONSISTENT = 2`。代码里各处都用这些值判断（例如 `heap_decode` 里 `SnapBuildCurrentState(builder) < SNAPBUILD_FULL_SNAPSHOT` 就直接返回）。对 `committed` 集合有几个常用操作：`SnapBuildCommitTxn`（一个 catalog 事务提交时更新集合与 `xmax`、`catchange`）；成员查询（用排序后的 xip 做 `bsearch`）；以及判断某个 xid 是否应当跳过。`catchange` 集合记住「修改了 catalog 的事务」，用于判断某个 catalog 元组在某个记录所属事务的时刻是否被改过。

### `xl_running_xacts` 记录的字段

`standby_decode` 处理的 `XLOG_RUNNING_XACTS` 记录来自 `xl_running_xacts` 结构：`nextXid`（下一个要分配的 xid）、`oldestRunningXid`（当前仍在运行的最老 xid）、`xlcnt`（正在运行的事务数）、`xids[]`（这些 xid 的列表）、以及 `nextCommitXid` 等（版本不同字段略有差异）。对 `SnapBuild` 最有用的就是 `oldestRunningXid` 与 `nextXid`：前者用于判断是否越过 `next_phase_at`，后者用于确定一批事务的边界。这些记录由 `LogStandbySnapshot` 周期性地打出（在 checkpointer 等进程里），因此解码器能定期收到一次「当前运行事务的视图」。

### `SnapshotData` 在这里长什么样

普通 MVCC 快照里，`xmin` 是「最早仍在运行的事务」（小于它的都已提交），`xmax` 是「已分配的 xid 上限」（大于它的都还没开始），`xip` 是「正在运行的事务 xid 列表」，`xmax` 与 `xip` 的区别在于有些在区间内的 xid 可能已经提交或回滚。而在这个历史快照里，语义有所不同：`xip` 存放的是「必须当作已提交」的事务，`xmax` 只在 catalog 修改事务提交时前推。`SnapshotData` 的 `xip` 是紧跟结构体之后的一个柔性数组（`struct { ... TransactionId xip[FLEXIBLE_ARRAY_MEMBER]; }`），`SnapBuildBuildSnapshot` 按 `sizeof(SnapshotData) + committed.xcnt + 1` 一次分配，然后把 `committed` 的 xid 拷进去并排序。`subxip` 一般不用，只有在需要区分「本事务自己的子事务」时由 `ReorderBufferCopySnap` 填 —— 用于判断一个 catalog 元组的修改来自子事务还是别的并发事务。

## 机制是什么



逻辑解码要在没有真实 MVCC 环境的情况下判断一行在某个历史时刻是否可见。做法是把「在解码起点时刻已经提交、但可能在 WAL 中还没读到的 catalog 事务 xid」收集成集合，再用 `xl_running_xacts` 记录逐层收窄，直到所有在该点仍在运行的事务都已结束，才认为拿到了完整的历史 catalog 快照。这时刻称为 consistent point，之后才能输出变更。

`SnapBuild` 状态从 `SNAPBUILD_START`（-1）经 `BUILDING_SNAPSHOT`（0）、`FULL_SNAPSHOT`（1）到 `SNAPBUILD_CONSISTENT`（2），每一步都要靠新的 running xacts 记录满足条件才推进。本页负责状态推进、committed/catchange xid 集合维护、快照对象构造与序列化/恢复，不负责变更排序与事务装配（i06 ReorderBuffer），也不负责解码上下文与输出插件回调（i04）。它管理的是「解码起点的可见性判定」，不是执行期普通的 `GetTransactionSnapshot`。

为什么要这么「小心地等」？这是 `SnapBuild` 的核心难点。`xl_running_xacts` 记录的是「某一时刻正在运行的事务」，但这个「某一时刻」与提交记录写入的时间并不严格一致：一个事务可能先被标记为 committing、写了 commit WAL 记录，但仍挂在 procarray 里（还没被清理），所以在后续的 running xacts 记录里它仍可能显示为 running；反之，一个已经不在 running 列表里的事务也不一定其 commit WAL 已经被解码器读到。因此只凭一条记录的 xids 列表无法判断「某个 xid 是否已经提交」。`SnapBuild` 的解法是「等」：它只相信一个单调的量 —— `oldestRunningXid`，并在每一级推进时要求这个值越过一个阈值（`next_phase_at`）。等到阈值被越过，说明该批事务都已经不再 running 了，才把下一批的信息纳入快照。这种保守的等待换来的是快照的「一致」：到达 `CONSISTENT` 之后，解码器所看到的事务集合与真实执行顺序对齐。

为什么要这么「小心地等」？这是 `SnapBuild` 的核心难点。`xl_running_xacts` 记录的是「某一时刻正在运行的事务」，但这个「某一时刻」与提交记录写入的时间并不严格一致：一个事务可能先被标记为 committing、写了 commit WAL 记录，但仍挂在 procarray 里（还没被清理），所以在后续的 running xacts 记录里它仍可能显示为 running；反之，一个已经不在 running 列表里的事务也不一定其 commit WAL 已经被解码器读到。因此只凭一条记录的 xids 列表无法判断「某个 xid 是否已经提交」。`SnapBuild` 的解法是「等」：它只相信一个单调的量 —— `oldestRunningXid`，并在每一级推进时要求这个值越过一个阈值（`next_phase_at`）。等到阈值被越过，说明该批事务都已经不再 running 了，才把下一批的信息纳入快照。这种保守的等待换来的是快照的「一致」：到达 `CONSISTENT` 之后，解码器所看到的事务集合与真实执行顺序对齐。

另一个角度看，`SnapBuild` 在整个逻辑解码中的位置是「为解析提供可见性」：`ReorderBuffer` 在提交事务时需要 `SetupHistoricSnapshot` 安装一个历史快照，而那份快照并不只是一张静态的图，它是把 `SnapBuild` 的状态与 `ReorderBuffer` 的 `tuplecid_hash`（catalog 元组的命令 ID 映射）结合后对一个具体事务生效的视图。也就是说，`SnapBuild` 维护的是「历史快照的骨架（xid 集合与边界）」，`ReorderBuffer` 在输出每个事务时按需把骨架具体化。

## 怎么实现的



1. `AllocateSnapshotBuilder` 在独立 AllocSet 上下文中分配 `SnapBuild`，把 `state` 置为 `SNAPBUILD_START`，并预分配 `committed.xip`（初值 `xcnt_space` = 128，源码注释标为 arbitrary number），把 `committed.includes_all_transactions` 置真，表示「尚未排除任何事务」。同时记下 `initial_xmin_horizon`、`start_decoding_at`、`in_slot_creation`、`building_full_snapshot`、`two_phase_at`。
2. `SnapBuildProcessRunningXacts` 是状态机驱动器。未达 CONSISTENT 时调 `SnapBuildFindSnapshot` 尝试推进；已达 CONSISTENT 则调 `SnapBuildSerialize` 把快照落盘。之后无论如何更新 `builder->xmin = running->oldestRunningXid`、清理不再需要的事务记录，并通过 `LogicalIncreaseXminForSlot` 推进槽位 xmin 以允许 vacuum 回收。
3. 推进路径按源码注释的 a/b/c 分支：若 `oldestRunningXid == nextXid`（无运行事务），直接把 xmin/xmax 设为 `nextXid`、置 CONSISTENT；或从磁盘恢复旧快照（`SnapBuildRestore`）；`SNAPBUILD_START` → `BUILDING_SNAPSHOT` 时记下 `next_phase_at = running->nextXid`，并 `SnapBuildWaitSnapshot` 等待该批事务结束；此后 `oldestRunningXid >= next_phase_at` 才允许再进一级。
4. 每级推进都要等待的原因是源码注释指出的时间差问题：被标记为 running 的事务可能已经写入了 commit 记录，但还没从 procarray 移除；仅凭 `xl_running_xacts` 的 xids 无法确定。因此 `SnapBuildWaitSnapshot` 反复等待直到 `oldestRunningXid` 越过阈值。
5. `SnapBuildBuildSnapshot` 在 `state >= SNAPBUILD_FULL_SNAPSHOT` 后按 `sizeof(SnapshotData) + committed.xcnt + 1` 一次性分配快照，把 `snapshot_type` 设为 `SNAPSHOT_HISTORIC_MVCC`。它复用了 `SnapshotData` 的 `xip`/`subxip` 字段：`xip` 存放「必须当作已提交」的事务 xid 并对数组做 `qsort` 以便 `bsearch`；`subxip` 初始为空，只有在 catalog 修改事务需要区分自己的子事务时才由 `ReorderBufferCopySnap` 填充。
6. `xmax` 只在 catalog 修改事务提交时前推（见 `SnapBuildCommitTxn`），因此可能出现 `xmax < xmin` 这种「看起来矛盾」的状态；源码注释说明这是刻意为之，因为解码只关心 catalog 事务，可以利用 `heapam_visibility.c` 的快路径。

实现上几个关键点：**committed 集合的维护**：`SnapBuildAddCommitCompletion`/`SnapBuildCommitTxn` 一类函数在提交记录到达时把 xid 加入或从前推 `xmax`；`SnapBuild` 还有个 `catchange` 集合专门追踪「修改了 catalog 的事务」，因为它们会影响后续 record 的解析（解码需要判断某个表的定义是否被本事务改过）。**快照的内存布局**：`SnapBuildBuildSnapshot` 用一次 `palloc` 分配出 `SnapshotData` 与紧随其后的 xip 数组（长度为 `committed.xcnt + 1`），并把 xip 排序（`qsort`）以便用 `bsearch` 查「某个 xid 是否在 ping 数组里」。**序列化**：`SnapBuildSerialize` 把状态、xmin/xmax、xip 集合、catchange 等写进槽的磁盘文件（带校验/版本）；`SnapBuildRestore` 负责读回并校验是否需要恢复到某个状态。**两阶段**：`two_phase_at` 记录两阶段事务开始的位置，影响快照对 prepared 事务的处理。

实现上几个关键点：**committed 集合的维护**：`SnapBuildAddCommitCompletion`/`SnapBuildCommitTxn` 一类函数在提交记录到达时把 xid 加入或从前推 `xmax`；`SnapBuild` 还有个 `catchange` 集合专门追踪「修改了 catalog 的事务」，因为它们会影响后续 record 的解析（解码需要判断某个表的定义是否被本事务改过）。**快照的内存布局**：`SnapBuildBuildSnapshot` 用一次 `palloc` 分配出 `SnapshotData` 与紧随其后的 xip 数组（长度为 `committed.xcnt + 1`），并把 xip 排序（`qsort`）以便用 `bsearch` 查「某个 xid 是否在 ping 数组里」。**序列化**：`SnapBuildSerialize` 把状态、xmin/xmax、xip 集合、catchange 等写进槽的磁盘文件（带校验/版本）；`SnapBuildRestore` 负责读回并校验是否需要恢复到某个状态。**两阶段**：`two_phase_at` 记录两阶段事务开始的位置，影响快照对 prepared 事务的处理。

代码里还有几个函数值得知道：`SnapBuildProcessChange` —— 解码器处理一条变更记录时先调它，确保快照状态已经足够（必要时继续按条件推进或标记这条变更还不能解码）；`SnapBuildCommitTxn` —— 提交时更新集合与 `xmax`；`SnapBuildXactNeedsSkip` —— 判断某个事务是否属于快照之前、应当跳过。`SnapBuildSerialize` 写出的文件放在槽的目录下，带版本与校验，且只在状态至少 `FULL_SNAPSHOT` 时才写（`CONSISTENT` 后每遇到 running xacts 都会写）。

## 一次操作里数据怎么变



以「创建新逻辑槽并开始解码」到「一致点」的过程为例。

创建槽时（`in_slot_creation = true`），需要全量快照，于是 `building_full_snapshot = true`。此时 `AllocateSnapshotBuilder` 把状态设为 `SNAPBUILD_START`，`committed.xip` 预分配 128 个槽位，`includes_all_transactions = true`。

开始解码后，解码器从 `restart_lsn` 起读 WAL。在读到数据变更之前，它会先遇到一些 `xl_running_xacts` 记录（PostgreSQL 周期性地通过 `LogStandbySnapshot` 打出这些记录，列出当时正在运行的事务与一些 LSN）。每遇到一条，`standby_decode` 就调用 `SnapBuildProcessRunningXacts`。第一次调用时，状态是 `START`，于是 `SnapBuildFindSnapshot` 走到「START → BUILDING」分支：它记下 `next_phase_at = running->nextXid`，然后调 `SnapBuildWaitSnapshot` 等待 —— 也就是要等到后面的 running xacts 记录里 `oldestRunningXid >= next_phase_at`，才认为「当时在跑的这一批事务」都结束了。这一步之后，`BUILDING_SNAPSHOT` 状态会继续收集信息。再往后，当条件满足（这些批次的事务都已结束）时，它会把「起点时已提交但 WAL 尚未读到」的 catalog 事务 xid 收集进 `committed`，进入 `FULL_SNAPSHOT`；再等一轮（起点时仍在运行的事务都已结束），到达 `CONSISTENT`。

在此之前，`heap_decode`/`xact_decode` 遇到数据变更会直接返回（快照还没到 FULL，不解读）；到达 CONSISTENT 之后，数据变更才开始被真正解码并加入 ReorderBuffer。此后每遇到一条 `xl_running_xacts`，`SnapBuildProcessRunningXacts` 会调用 `SnapBuildSerialize` 把当前快照写到槽的磁盘状态里、更新 `builder->xmin = running->oldestRunningXid`、清理不再需要的事务记录，并通过 `LogicalIncreaseXminForSlot` 推进槽位的 xmin —— 于是 vacuum 得知「再老的 xid 已经不需要保留行版本了」。如果其间数据库重启，下次解码时 `SnapBuildRestore` 会尝试从磁盘恢复之前序列化的快照状态。

### 具体到一次状态推进的条件

`SnapBuildFindSnapshot` 的推进判断可以更具体地看：在 `SNAPBUILD_BUILDING_SNAPSHOT` 状态下，它调用 `SnapBuildWaitSnapshot(builder, running)` 来等这一批事务结束。这个函数检查 `running->oldestRunningXid` 是否已经越过之前的 `next_phase_at`；如果还没越过，它把 `next_phase_at` 更新为 `running->nextXid` 并继续等待，不会推进状态。一旦某条 running xacts 记录的 `oldestRunningXid >= next_phase_at`，说明「上一批里所有曾经运行的事务现在都已不再运行」；此时收集并提交那些「已提交但尚未在 WAL 里看到其 commit 记录」的 catalog 事务，状态推进到 `FULL_SNAPSHOT`。再继续等到「解码起点时仍在运行的事务」也都结束（即到 `CONSISTENT`）之后，才能开始输出。所以可以概括为：**状态推进只在 running xacts 记录到达时发生，且每次只相信 oldestRunningXid 越过了阈值**。

## 边界与常见误解



- **误解：解码器直接读当前系统目录来解析 OID。** 不是。它用的是 `SnapBuild` 构造的历史快照（`SNAPSHOT_HISTORIC_MVCC`），这样读到旧事务的 WAL 记录时看到的是当时的 catalog，而不是被后来的 DDL 改过的现在的 catalog。
- **误解：看到一条 `xl_running_xacts` 记录就能到 `SNAPBUILD_CONSISTENT`。** 不是。状态推进是分级的，并且每一级都要求 `oldestRunningXid` 越过某个阈值。源码注释明确说明不能靠 running xacts 里的 xids 列表去推断：因为标记为 running 的事务可能已经写入了 commit 记录但还没从 procarray 移除，仅凭 xids 无法确定。
- **误解：快照的 `xmax` 总是大于等于 `xmin`。** 在这个历史快照里，`xmax` 只在 catalog 修改事务提交时才向前推进，所以它可能小于 `xmin` —— 源码注释说这是刻意为之，因为解码只关心 catalog 事务，利用 `heapam_visibility.c` 的快路径。
- **误解：每提交一个事务都要把快照序列化一次。** 不是。序列化发生在遇到 running xacts 记录时（一致后），而不是每次提交；源码注释说每次提交都写会触发逻辑槽位状态文件的 fsync。
- **误解：`committed` 集合里放的是「运行中的事务」。** 恰恰相反：它放的是「必须当作已提交」（但 WAL 中可能尚未读到其提交）的 catalog 事务 xid。
- **边界**：本页讲快照的构建与序列化/恢复（`snapbuild.c`）。变更的排序与事务装配（`reorderbuffer.c`）、解码上下文与插件回调（`logical.c`）、执行期普通的 MVCC 快照（`GetTransactionSnapshot`）都不在本页。

## 关键取舍


- **源码事实：**`SnapshotData` 的 `xip`/`subxip` 语义被改用作「按已提交处理的事务集合」，源码注释直言 "We misuse the original meaning"。放弃为解码单建一套快照结构，换来可直接复用 MVCC 可见性判断代码；代价是语义要靠注释维持，误用会静默错判可见性。
- **源码事实：**状态推进刻意保守——只信 `oldestRunningXid` 是否越过 `next_phase_at`，不使用 `xl_running_xacts` 里的 xids 来加速。源码注释说明这是因为 running 标记与 commit 记录写入之间存在无法用锁消除的窗口。若激进采用 xids 推断，可能把尚未真正结束的事务当作已完成，从而漏掉其 catalog 变更。
- **源码事实：**一致性快照在 CONSISTENT 后每次遇到 running xacts 记录就 `SnapBuildSerialize` 落盘，而非每次提交都写。源码注释给出的理由是会触发逻辑槽位状态文件的 fsync；降低落盘频率换取重启后仍需回退读取部分 WAL。
- **源码事实：**`xmax` 可低于 `xmin`，只在 catalog 事务提交时前推。若为了「看起来整齐」而在每条 running xacts 上同步抬高 xmax，会让快照区间变宽、命中更多非必要判定，源码注释明确认为当前做法更高效。

- **源码事实：**`SnapshotData` 的 `xip`/`subxip` 语义被改用作「按已提交处理的事务集合」，源码注释直言 "We misuse the original meaning"。**架构推论：**放弃为解码单独设计一套快照结构，换来直接复用 MVCC 可见性判断代码（`heapam_visibility.c` 的快路径）；代价是语义要靠注释维持，误用会静默错判可见性。
- **源码事实：**状态推进刻意保守，只信 `oldestRunningXid` 是否越过 `next_phase_at`，不用 `xl_running_xacts` 的 xids 列表来加速。**架构推论：**若激进地凭 xids 推断，可能把尚未真正结束的事务当作已完成，从而漏掉它的 catalog 变更；保守的代价是快照构建要等更多轮 running xacts，首条变更输出更晚。
- **源码事实：**一致后序列化快照的时机是遇到 running xacts 记录，而不是每次提交。**架构推论：**降低写盘与 fsync 频率；代价是重启后仍需回退读取部分 WAL 来补齐。
- **源码事实：**`xmax` 可低于 `xmin`，只在 catalog 事务提交时前推。**架构推论：**若为了「看起来整齐」而在每条 running xacts 上同步抬高 xmax，会让快照区间变宽、命中更多需要被当作已提交的事务，降低可见性判断的快路径效率。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/snapbuild.c` | `AllocateSnapshotBuilder` | 建立 builder 内存上下文、初始状态与 committed/catchange 集合初值 |
| `src/backend/replication/logical/snapbuild.c` | `SnapBuildProcessRunningXacts` | 依 running xacts 记录推进状态机、更新 xmin、落盘快照并推进槽位 xmin |
| `src/backend/replication/logical/snapbuild.c` | `SnapBuildBuildSnapshot` | 构造 `SNAPSHOT_HISTORIC_MVCC` 快照，填充已提交 xid 数组并排序供二分查找 |

- `src/backend/replication/logical/snapbuild.c`：`AllocateSnapshotBuilder`、`SnapBuildFindSnapshot`、`SnapBuildProcessRunningXacts`、`SnapBuildWaitSnapshot`、`SnapBuildBuildSnapshot`、`SnapBuildSerialize`、`SnapBuildRestore`、`SnapBuildCommitTxn`、`SnapBuildProcessChange`、`SnapBuildAnythingForDbase` 等。
- `src/include/replication/snapbuild.h`：`SnapBuild`、`SnapBuildState`、相关函数声明。
- `src/backend/replication/logical/decode.c`：`standby_decode`（调用 `SnapBuildProcessRunningXacts`）、`heap_decode`（检查快照状态）。
- `src/backend/replication/logical/reorderbuffer.c`：`ReorderBufferCopySnap`（填充 subxip）。

- `src/backend/replication/logical/snapbuild.c`：`AllocateSnapshotBuilder`、`SnapBuildFindSnapshot`、`SnapBuildProcessRunningXacts`、`SnapBuildWaitSnapshot`、`SnapBuildBuildSnapshot`、`SnapBuildSerialize`、`SnapBuildRestore`、`SnapBuildCommitTxn`、`SnapBuildProcessChange`、`SnapBuildAnythingForDbase` 等。
- `src/include/replication/snapbuild.h`：`SnapBuild`、`SnapBuildState`、相关函数声明。
- `src/backend/replication/logical/decode.c`：`standby_decode`（调用 `SnapBuildProcessRunningXacts`）、`heap_decode`（检查快照状态）。
- `src/backend/replication/logical/reorderbuffer.c`：`ReorderBufferCopySnap`（填充 subxip）。

- `src/include/replication/snapbuild.h`：`SnapBuildState` 枚举与 `SnapBuild`。
- `src/backend/replication/logical/snapbuild.c`：`SnapBuildCurrentState`、`SnapBuildProcessChange`、`SnapBuildCommitTxn`、`SnapBuildXactNeedsSkip`。

## 与主核 / AI 的关系


暂无直接对应。

逻辑解码的难点之一在于「事后解析日志却要看到当时的世界」。`SnapBuild` 给出的方案是：用一组周期性记录的运行事务信息，构造一个被「冻结」的历史快照，并小心翼翼地推进到一致点。这个思路（用一个保守的、单调的量去判定一致性，而不是从可能不精确的记录里推断）对任何「读日志重建历史状态」的系统都有启发：日志与内存中的实际状态之间存在时间窗口，必须找某个单调的信号（如最老的运行事务）作为同步点。

## 参考


- [PostgreSQL 文档：逻辑解码概念](https://www.postgresql.org/docs/current/logicaldecoding-explanation.html) —— 支撑一致性点与历史快照在解码中的作用。
- [PostgreSQL 官方源码：snapbuild.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/snapbuild.c) —— 支撑状态机推进、快照构造与序列化。
- [PostgreSQL 官方源码：snapbuild.h](https://github.com/postgres/postgres/blob/master/src/include/replication/snapbuild.h) —— 支撑 `SnapBuildState` 各阶段定义。

- [PostgreSQL 源码：snapbuild.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/snapbuild.c)
- [PostgreSQL 文档：逻辑解码](https://www.postgresql.org/docs/current/logicaldecoding.html)
- [PostgreSQL 源码：snapbuild.h](https://github.com/postgres/postgres/blob/master/src/include/replication/snapbuild.h)

