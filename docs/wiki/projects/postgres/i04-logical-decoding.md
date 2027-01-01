---
project: postgres
feature: logical-decoding
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/logical.c
    symbols: [CreateDecodingContext, CreateInitDecodingContext, StartupDecodingContext]
  - path: src/backend/replication/logical/decode.c
    symbols: [LogicalDecodingProcessRecord]
---

# 逻辑解码

<figure class="wiki-viz" data-viz="postgres-i04-logical-decoding" data-kind="flow-chart" data-title="逻辑解码"></figure>

## 一句话职责


逻辑解码把 WAL 记录翻译成带事务边界的数据变更流，经输出插件回调交给消费者，同时维护一份与变更流相匹配的 catalog 快照。

逻辑解码的编排层：建立 LogicalDecodingContext、按准入规则加载输出插件、为记录分发到各 rmgr 解码入口、协调 ReorderBuffer 与 SnapBuild。

## 先讲个场景


物理流复制把 WAL 字节原样搬到备库，备库做的是「重放」；但有时我们想要的不是另一份一模一样的数据库，而是「**究竟发生了什么变更**」：哪张表插入了一行、某一行的老值和新值是什么、哪个事务提交了。逻辑解码（logical decoding）把这些物理的 WAL 记录重新解释成逻辑上的变更流，交给插件（如 `test_decoding`、`wal2json`、或内置的 `pgoutput`）形成可读的输出，进而支撑逻辑复制、变更数据捕获（CDC）等应用。

这个功能由好几个模块协作完成：`decode.c` 把 WAL 记录分发给各资源管理器（rmgr）的解码入口；`reorderbuffer.c` 按事务累积变更并在提交时按序输出；`snapbuild.c` 维护解码所需的 catalog 快照；`slot.c` 通过复制槽保留解码还需要用的 WAL 与行版本；`logical.c` 则是**编排者** —— 它建立连接所有部件的上下文（`LogicalDecodingContext`）、加载并准入输出插件、把记录的 xid 归属处理好、驱动整个读写循环。`logical.c` 的文件头注释还说，这个模块不实现解码本身，而是把内部复杂度封装起来，让消费者只需提供少数几个回调（读 WAL、准备写、写出、更新进度）。

本页讲的就是这个编排层：上下文如何搭起来、新槽与已有槽两条创建路径、插件怎样加载与准入、WAL 记录如何被分发到各 rmgr 的解码入口。变更的累积与排序、快照的构建、槽的保留、订阅端的应用，属于其他页。

## 数据结构长什么样


### `LogicalDecodingContext` 的全部组成

`LogicalDecodingContext`（`replication/logical.h`）是解码的核心装配体：`context` 是它专属的内存上下文；`slot` 是关联的复制槽（`ReplicationSlot *`，它决定从哪里开始解码、推进什么进度）；`reader` 是 `XLogReaderState`（读取 WAL 记录）；`reorder` 是 `ReorderBuffer`（按事务累积变更、决定输出顺序）；`snapshot_builder` 是 `SnapBuild`（构造与维护 catalog 快照，供解码判断列类型等）；`callbacks` 是输出插件的回调表（`LogicalOutputPluginCallbacks`：`startup_cb`、`begin_cb`、`commit_cb`、`change_cb`、`truncate_cb`、`message_cb`、`filter_prepare_cb`、以及 streaming/two-phase 的一系列回调）；`options` 是插件选项的链表；`out` 是一个 `StringInfo` 输出缓冲；`streaming` 与 `twophase` 是能力标志（是否流式输出大事务、是否解码两阶段事务）；`fast_forward` 表示只推进槽而不输出；此外还有 `accept_writes`（当前是否允许插件写输出）、`write_location`（写到哪了）、`prepare_write_location`、`end_xact`、`processing_required`、`reader->private_data` 等状态。

### `LogicalOutputPluginCallbacks`：插件要实现的回调

插件通过一张回调表接入：`startup_cb`（解码开始时调用，参数包括 `LogicalDecodingContext *`）、`begin_cb`（事务开始）、`change_cb`（一条变更）、`truncate_cb`、`commit_cb`（事务提交时，带提交 LSN、end LSN、提交时间）、`message_cb`（逻辑消息）、`begin_prepare_cb`/`prepare_cb`/`commit_prepared_cb`/`rollback_prepared_cb`（两阶段）、以及 `stream_start_cb`/`stream_stop_cb`/`stream_abort_cb`/`stream_commit_cb`/`stream_change_cb`/`stream_message_cb`/`stream_truncate_cb` 等流式回调。可选回调可以缺省（会被换成空实现或按需报错）。插件还需要一个 `filter_prepare_cb` 之类的早期过滤回调。每个回调的参数里都有 `LogicalDecodingContext *`，插件用它调用 `OutputPluginPrepareWrite`/`OutputPluginWrite` 来产生输出。

### `ReorderBuffer` 与 `SnapBuild` 的角色（外部视角）

`ReorderBuffer`（`reorderbuffer.h`）是事务变更的累积器：它为每个事务（按 xid）维护一个 `ReorderBufferTXN`，其中有一个按 LSN 顺序排的变更链表（`ReorderBufferChange` 节点：INSERT/UPDATE/DELETE/MESSAGE/…），以及该事务的元数据（commit LSN、end LSN、commit time、是否 prepared、是否 streaming 等）。事务可能嵌套（子事务），`ReorderBufferTXN` 之间有父子关系，变更实际都归到顶层事务下，但要记住子事务的边界（提交/回滚的子事务的变更处理不同）。`SnapBuild`（`snapbuild.h`）维护一个 catalog 快照，它的状态机从 `SNAPBUILD_START` 进展到 `SNAPBUILD_FULL_SNAPSHOT`/`SNAPBUILD_CONSISTENT` —— 只有到达「一致」状态后，解码器才能把关系 OID 解析成实际表结构来解读变更。它通过 `XLOG_RUNNING_XACTS` 记录（`standby_decode` 处理）追踪运行中的事务，从而决定何时快照已经稳定。逻辑解码在上下文中同时持有它们，因为「读 WAL 得到变更」与「保持一个可用的 catalog 快照」必须同步推进。

### `XLogRecordBuffer` 与 `RmgrData`

`decode.c` 里每条记录被包装为 `XLogRecordBuffer`：`origptr`（记录在 WAL 中的位置，由 `XLogRecGetReadRecPtr` 得来）、`endptr`（记录结束位置）、`record`（`XLogReaderState *`，可从中取 rmid、info、xid 与数据）。按 rmid 索引的 `RmgrData`（在 `rmgr.c` 中的 `RmgrTable[]`）里的 `rm_decode` 函数指针决定这条记录交给谁解码。`heap_decode` 等函数再使用 `XLogRecGetInfo` 分出 INSERT/UPDATE/DELETE，并从记录数据里读出 `xl_heap_insert` 等结构（表 OID、元组、列数等）。这些结构定义在 `access/heapam_xlog.h` 里，是 WAL 记录格式的直接反映。

## 机制是什么


`logical.c` 的 NOTES 说明了这个模块的定位：它不实现解码本身，而是协调各模块的交互，主要手段是提供 `LogicalDecodingContext`——目的是把内部复杂度封装起来，让消费者用很少的代码就能创建并消费一条变更流。消费者只需提供三个回调：一个读 WAL、一个准备写数据、一个真正写出（`prepare_write` / `write` / `update_progress`）。内置消费者是 walsender 与 SQL 的 SRF 接口，但源码明确指出也可以在不改核心代码的前提下增加别的消费者，例如在 bgworker 里消费变更。

上下文本身是 `LogicalDecodingContext`（`src/include/replication/logical.h`）：持有专属内存上下文 `context`、关联的复制槽 `slot`、WAL 读取器 `reader`、变更累积器 `reorder`、快照构建器 `snapshot_builder`，加上输出插件回调表 `callbacks`、插件选项 `options`、输出缓冲 `out`、以及 `streaming`/`twophase` 两个能力标志与 `accept_writes`、`write_location` 等输出状态。

`decode.c` 承担另一半职责：它把 xlogreader 读出的低层记录转成可用的形式，分发给 `reorderbuffer`（事务变更本体）与 `snapbuild`（catalog 快照）。该文件头部注释说得很清楚——这里「处理所有低层 xlog 细节」，除了把记录转成更可用的格式之外，不该包含太多关于记录内容本身的智能。

本页只讲**解码的编排层**：上下文如何建立、插件如何被加载与准入、WAL 记录如何被分发到各 rmgr 的解码入口。它不负责变更的累积、事务边界维护与顺序输出（`reorderbuffer.c`），不负责快照的构建算法与 running xacts 追踪（`snapbuild.c`），不负责复制槽对 WAL 的保留（`slot.c`），也不负责在订阅端把变更应用到目标表（`worker.c`）。

逻辑解码的「管线」可以拆成四段。第一段是**读**：`XLogReader` 从槽的 `restart_lsn`/`confirmed_flush` 起顺序读 WAL 记录；第二段是**分发**：`decode.c` 的 `LogicalDecodingProcessRecord` 先处理记录的顶层 xid（`ReorderBufferAssignChild`），再按 rmid 把它交给对应 rmgr 的 `*_decode`，后者从物理记录中提取出逻辑变更；第三段是**累积与排序**：`ReorderBuffer` 按事务保存变更，直到看到 COMMIT/ABORT 才决定按提交顺序输出哪些、丢弃哪些；第四段是**输出**：在提交时，`ReorderBuffer` 回调插件的 `change_cb`/`commit_cb`，插件用 `OutputPluginWrite` 把结果写进 `ctx->out`，由消费者（walsender 或 SRF）取走。`logical.c` 负责搭好这条管线的所有部件、保证它们相互引用正确（`ctx->reorder->private_data = ctx`），并处理插件缺失回调、错误上下文等细节。

## 怎么实现的


1. **前置条件与插件准入。** `CheckLogicalDecodingRequirements` 校验槽要求与 `wal_level >= WAL_LEVEL_REPLICA`、必须连着一个具体数据库（`MyDatabaseId` 有效），并要求备库上解码时主库的 `effective_wal_level` 至少是 logical。插件加载在 `StartupDecodingContext` 里进行，但在 `LoadOutputPlugin` 之前先做准入：`pgrepack` 是特例，只允许 REPACK CONCURRENTLY 场景使用；其它插件名必须在 `output_plugin_libraries` 这个 GUC 的白名单里，否则以 `INSUFFICIENT_PRIVILEGE` 拒绝，错误详情里还会带上当前 GUC 值。fast_forward 模式完全不加载插件。
2. **搭骨架。** `StartupDecodingContext` 新建一个名为 `Logical decoding context` 的内存上下文，在其中 `palloc0_object(LogicalDecodingContext)`。若当前不在事务或事务块里（`!IsTransactionOrTransactionBlock()`），它取 `ProcArrayLock` 独占并置上 `PROC_IN_LOGICAL_DECODING`，源码注释解释：这样 xmin 计算就不必单独检查这个解码后端，因为它的 xmin 由复制槽保证；但在事务内不能这么做，否则已建立的快照/xid 会被忽略。
3. **装配解码基础设施。** `ctx->reader = XLogReaderAllocate(wal_segment_size, NULL, xl_routine, ctx)`；`ctx->reorder = ReorderBufferAllocate()`；`ctx->snapshot_builder = AllocateSnapshotBuilder(ctx->reorder, xmin_horizon, start_lsn, need_full_snapshot, in_create, slot->data.two_phase_at)`；并把 `ctx->reorder->private_data = ctx` 让变更累积器能反查上下文。
4. **用 wrapper 替换插件回调。** `ctx->reorder->begin`、`apply_change`、`apply_truncate`、`commit`、`message` 以及全部 streaming、two-phase 回调，都被替换成 `*_cb_wrapper`。wrapper 的作用是补上错误上下文（`output_plugin_error_callback`）并统一处理插件缺回调的情况。`ctx->streaming` 与 `ctx->twophase` 的判定方式是「插件是否提供了其中任意一个回调」，源码注释说这里只做决定、真正的检查留到 wrapper 里；缺失的可选回调（如 `stream_message`、`stream_truncate`）会被安一个空实现而不是报错。
5. **新槽路径：`CreateInitDecodingContext`。** 它要求已持有槽、槽是逻辑槽、槽属于当前数据库、且不能在一个已经写过数据的事务里创建；把插件名写进 `slot->data.plugin`；若调用者给的 `restart_lsn` 无效就调 `ReplicationSlotReserveWal()` 预留 WAL，否则直接写进槽。随后按固定顺序取 `ReplicationSlotControlLock` 独占、`ProcArrayLock` 独占，用 `GetOldestSafeDecodingTransactionId(!need_full_snapshot)` 算出安全的 xmin 地平线，写入 `slot->effective_catalog_xmin` 与 `slot->data.catalog_xmin`；需要全量快照时连 `slot->effective_xmin` 一起钉住（源码注释解释这是临时的，导出初始快照之后就不需要了）。再 `ReplicationSlotsComputeRequiredXmin(true)`、放锁、`ReplicationSlotMarkDirty()` + `ReplicationSlotSave()` 落盘，最后建上下文并以 `is_init = true` 调用插件的 `startup_cb`。两阶段能力最终被 `ctx->twophase &= slot->data.two_phase` 收窄。
6. **已有槽路径：`CreateDecodingContext`。** 同样要求逻辑槽；非 fast_forward 时要求槽属于当前库；恢复期间若槽是从主库同步来的（`slot->data.synced`）则拒绝使用（源码注释说这类槽是留给 failover 之后的），除非正在做槽同步。`start_lsn` 无效就从 `slot->data.confirmed_flush` 继续；若它小于 `confirmed_flush`，源码选择记一条 LOG 并把起点前移到 `confirmed_flush`，而不是报错——注释解释说客户端经常确认一个自己并不持久保存的 LSN，重启后可能发回更旧的确认值。随后建上下文并调用 `startup_cb`；若两阶段能力是这次才启用的，还要回写 `slot->data.two_phase = true` 与 `two_phase_at = start_lsn` 并落盘，同时 `SnapBuildSetTwoPhaseAt` 通知快照构建器。
7. **逐条记录分发：`LogicalDecodingProcessRecord`。** 它先把记录包装成 `XLogRecordBuffer`（`origptr`、`endptr`、`record`），取 `XLogRecGetTopXid`；若顶层 xid 有效，先 `ReorderBufferAssignChild` 把子事务归到顶层事务下——源码注释强调这一步对所有记录都要做，所以放在按 rmgr 分发之前。之后按 rmid 取 `RmgrData`：若该 rmgr 实现了 `rm_decode` 就调用它（`heap_decode`、`heap2_decode`、`xact_decode`、`standby_decode` 等），否则只调 `ReorderBufferProcessXid` 处理 xid 就结束。函数头注释特别点出：每条记录的 xid 都必须经过 reorderbuffer 处理，即使记录本身与逻辑解码无关；而默认不对每个 record type 都调 `ReorderBufferProcessXid`，是因为在没有先前状态时空事务可以更高效地处理。
8. **各 rmgr 的处理要点。** `heap_decode`/`heap2_decode` 在 `SnapBuildCurrentState(builder) < SNAPBUILD_FULL_SNAPSHOT` 时直接返回——快照没建好之前不解码数据变更；但 fast_forward 模式仍要通过 `SnapBuildProcessChange` 建基础快照，因为需要快照的 xmin 来决定复制槽的候选 catalog_xmin。INSERT/UPDATE/DELETE/TRUNCATE/CONFIRM 分别交给 `DecodeInsert`、`DecodeUpdate`、`DecodeDelete`、`DecodeTruncate`、`DecodeSpecConfirm`；HOT update 按普通 update 处理（注释说本地做 HOT 的事实没有有用信息，且 WAL 布局兼容）；`XLOG_HEAP_INPLACE` 被忽略，因为原地更新只发生在 catalog 元组上、且按定义不改变可见性。`xact_decode` 同样在快照未达 `SNAPBUILD_FULL_SNAPSHOT` 时 bail out；COMMIT 走 `DecodeCommit`：解析 commit 记录、用 `DecodeTXNNeedSkip` 判断是否要跳过这个事务（跳过时用 `ReorderBufferForget` 丢弃内容而不是 `ReorderBufferAbort`，因为还需要执行该事务的 invalidation）、提交子事务、最后 `ReorderBufferCommit` 或 `ReorderBufferFinishPrepared`。`standby_decode` 处理 `XLOG_RUNNING_XACTS`：调 `SnapBuildProcessRunningXacts` 更新解码器对运行中事务的认识并判断是否达到一致状态，再用 `ReorderBufferAbortOld` 掐掉比 `oldestRunningXid` 更老的事务。

实现上有几处值得注意。**插件回调的 wrapper**：`StartupDecodingContext` 把 `reorder` 的各个回调函数指针替换成 `*_cb_wrapper`（如 `begin_cb_wrapper`、`change_cb_wrapper`）；wrapper 的职责一是设置错误上下文（`output_plugin_error_callback`）好让插件里的错误带上「哪条插件、哪个槽」的信息，二是处理插件没有提供某个可选回调时的默认行为。**能力标志的判定**：`ctx->streaming` 与 `ctx->twophase` 由「插件是否提供其中任一相关回调」决定，但真正的检查推迟到 wrapper 里——如果插件只实现了一半，也要在使用时报出清楚的错误。**WAL reader 的分配**：`XLogReaderAllocate` 传入段开闭回调（如 `walsender` 或 `xl_routine`），让 reader 能按槽的起点正确找到 WAL 段。**`PROC_IN_LOGICAL_DECODING`**：如果解码不在一个事务/事务块里进行，代码会把自己标记为「正在逻辑解码」，这样 xmin 计算时不必单独检查这个进程（它的 xmin 由复制槽保证）；但若在事务内就不能这么做，否则已建立的快照会被忽略。

## 一次操作里数据怎么变



以在 SQL 里执行 `SELECT * FROM pg_logical_slot_get_changes('my_slot', NULL, NULL, 'test_decoding')` 为例。

第一步是检查要求：`CheckLogicalDecodingRequirements` 确认这是一个逻辑槽、`wal_level` 足够、当前连接了具体数据库（`MyDatabaseId` 有效）。然后 `ReplicationSlotAcquire` 按名字取得槽（若被别的进程持有，可能要等待或在 `nowait` 时报错）。接着调用 `CreateDecodingContext`（已有槽的路径）：`start_lsn` 为无效值，于是从 `slot->data.confirmed_flush` 开始；`StartupDecodingContext` 建立专属内存上下文，创建 `LogicalDecodingContext`，分配 `XLogReader`、`ReorderBuffer`、`SnapBuild`，并把 `reorder` 的各回调替换成 wrapper；最后调用插件 `test_decoding` 的 `startup_cb`。

随后进入循环：`XLogReadRecord` 从 WAL 读出一条记录，`LogicalDecodingProcessRecord` 先处理顶层 xid 的归属（必要时 `ReorderBufferAssignChild`），再按 rmid 调 `heap_decode` 或 `xact_decode` 等。`heap_decode` 遇到一条 INSERT 时把它解析成一个变更并 `ReorderBufferQueueChange` 放进当前事务的缓冲里（若快照还没达到 `SNAPBUILD_FULL_SNAPSHOT` 就跳过不了解）。当读到该事务的 COMMIT 记录时，`xact_decode` → `DecodeCommit` 调 `ReorderBufferCommit`：它按变更顺序逐条调用插件的 `change_cb`（`test_decoding` 把变更格式化成文本），每条变更通过 `OutputPluginPrepareWrite`/`OutputPluginWrite` 写到 `ctx->out` 缓冲；最后 `commit_cb` 输出提交信息。`pg_logical_slot_get_changes` 这个 SRF 把 `ctx->out` 里的文本作为结果行返回。读到一个「已确认」的位置时调用 `update_progress` 把槽的 `confirmed_flush` 推进（并重算 WAL/行版本下界）。最后 `FreeDecodingContext` 释放上下文、`ReplicationSlotRelease` 释放槽。

### 另一种输出路径：逻辑复制与 walsender

如果是逻辑复制订阅（`pgoutput` 插件），消费者不是 SRF 而是 walsender：它调用 `CreateDecodingContext` 建立上下文后，`WalSndLoop` 里的 `XLogSendLogical` 会驱动 `LogicalDecodingProcessRecord` 读记录并把输出缓冲里的字节通过 `CopyData` 发给订阅端。这里的进度推进是：发出去并得到订阅端确认（feedback）后，`walsender` 调 `PhysicalConfirmReceivedLocation`/`LogicalConfirmReceivedLocation` 类接口推进槽的 `confirmed_flush`。所以在 walsender 这条路上，「写输出」与「推进进度」被网络往返分隔开 —— 未确认的输出不会推进槽，订阅端断线重连后会从上次确认的位置重发。

### 快照未就绪时，循环里发生什么

解码开始时 `SnapBuild` 可能还不处于 `SNAPBUILD_FULL_SNAPSHOT`/`CONSISTENT` 状态：它需要先读到足够的信息（包括运行中事务的记录与「一致点」）才能构造出一个可用、且之后不会被后续记录破坏的 catalog 快照。在这之前，`LogicalDecodingProcessRecord` 仍会把记录分发给各 rmgr，但 `heap_decode`/`heap2_decode` 在检测到快照尚未就绪时直接返回 —— 不解码数据变更；`xact_decode` 同样按需跳过。与此同时 `standby_decode` 处理 `XLOG_RUNNING_XACTS`，调用 `SnapBuildProcessRunningXacts` 推进快照状态，并用 `ReorderBufferAbortOld` 清掉比 `oldestRunningXid` 更老的事务。于是循环表现为：读记录 → 推进快照状态 → 快照达到一致后，后续的数据变更才开始被真正解码并进入变更流。

## 边界与常见误解


- **误解：逻辑解码就是逐条 WAL 记录直接输出。** 不是。变更必须先按事务累积（`ReorderBuffer`），只有事务提交时才按顺序把它的变更交给插件；未提交或回滚的事务的变更不会输出（除非 plugin 支持 streaming 提前输出）。
- **误解：`logical.c` 实现了全部解码逻辑。** 它只是编排：真正的记录解码在 `decode.c` 与各 rmgr 的 `*_decode` 函数里，变更累积与排序在 `reorderbuffer.c`，快照在 `snapbuild.c`。
- **误解：任何输出插件名都能加载。** 插件名必须在 `output_plugin_libraries` GUC 的白名单里（`pgrepack` 是个只允许 REPACK CONCURRENTLY 的特例），否则被拒绝。因为插件是加载进服务端的共享库。
- **误解：逻辑解码可以在任何 `wal_level` 下进行、或对任何数据库使用。** 它要求 `wal_level >= WAL_LEVEL_REPLICA`、连接到一个具体数据库（`MyDatabaseId` 有效）；在备库上解码还要求主库的 `effective_wal_level` 至少是 logical。
- **误解：`fast_forward` 模式也输出变更。** `fast_forward` 不加载插件、不输出，只推进槽的位置（用于跳过一段 WAL）。
- **误解：`start_lsn` 比 `confirmed_flush` 还旧时一定报错。** 源码选择记一条 LOG 并把起点前移到 `confirmed_flush`，因为客户端可能确认过一个自己并不持久保存的 LSN、重启后又发回更旧的值。
- **边界**：本页只讲编排层。变更的累积与排序（`reorderbuffer.c`）、快照构建（`snapbuild.c`）、槽与 WAL 保留（`slot.c`）、订阅端应用（`worker.c`）都是别的页。

## 关键取舍


**用上下文对象封装内部复杂度，让消费者只提供三个回调。** `logical.c` 的 NOTES 把这条写成了设计目标，并明确说新增消费者（例如 bgworker）不必改核心代码。放弃的是让消费者直接操纵 reorderbuffer 与 snapbuild 的自由度，换来插件与消费者两侧的接口稳定。

**插件必须先过白名单才允许加载。** `StartupDecodingContext` 在 `LoadOutputPlugin` 之前检查 `output_plugin_libraries`，注释称之为「blessed for logical decoding」，拒绝时给的是 `INSUFFICIENT_PRIVILEGE` 而不是普通错误。放弃的是「任何插件都能用」的便利，换来 REPLICATION 角色的用户不能借解码之名加载任意动态库；替代方案（放开限制）会把插件目录变成代码执行面。

**请求的起点早于已确认位置时前移而不是报错。** `CreateDecodingContext` 里 `start_lsn < confirmed_flush` 会记 LOG 并前移，注释给出的理由是客户端常确认一个并不持久保存的 LSN，重启后可能发回旧值，源码同时提醒客户端可以自行核对 `confirmed_flush_lsn`。放弃的是「严格按请求起点解码」的语义，换来对不严格客户端的容错；代价是客户端无法通过错误发现自己的起点被改写。

**快照未建好之前不解码数据变更，但 fast-forward 模式仍要建基础快照。** `heap_decode`/`heap2_decode` 用 `SNAPBUILD_FULL_SNAPSHOT` 作门槛，而 fast_forward 分支的注释说明此时仍必须调 `SnapBuildProcessChange`，因为要用快照的 xmin 决定复制槽的候选 catalog_xmin。放弃的是「边建快照边输出变更」，换来变更所引用的 catalog 元组一定可见；代价是解码起点之前的数据变更被整体丢弃。

**缺回调的判定按「有没有提供其中一个」来推断能力开关。** `ctx->streaming` 与 `ctx->twophase` 都是看插件是否实现了对应的一组回调中的任意一个，源码注释说决定在这里做、检查在 wrapper 里做；可选回调缺失时装一个空实现而不是报错。放弃的是「每个能力都要插件显式声明」的严格性，换来插件作者只实现自己支持的那部分即可。

**每条 WAL 记录的 xid 都要过 reorderbuffer，即使记录本身无关。** `LogicalDecodingProcessRecord` 的头注释专门解释了这一点，并说明默认不按 record type 分别调用 `ReorderBufferProcessXid` 是为了空事务在没有先前状态时能更高效地处理。放弃的是「按记录类型精细裁剪」的少量性能空间，换来 xid 记账不会漏。

- **源码事实：用上下文对象封装内部复杂度，让消费者只提供少数回调。** `logical.c` 的 NOTES 把这条写成设计目标，并明确说新增消费者（例如 bgworker）不必改核心代码。**架构推论：**放弃的是让消费者直接操纵 `ReorderBuffer` 与 `SnapBuild` 的自由度，换来插件与消费者两侧的接口稳定、以及内部模块可独立演进。
- **源码事实：快照未建好时 `heap_decode` 等直接返回（不清洗数据变更），但 fast_forward 模式仍要 `SnapBuildProcessChange` 建基础快照。** **架构推论：**解码数据变更必须先有合法的 catalog 快照；而即使不输出，也需要快照的 xmin 来决定复制槽的候选 `catalog_xmin`。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/logical.c` | `StartupDecodingContext` | 两种解码路径共用的内部实现：新建内存上下文、做插件白名单准入、置 `PROC_IN_LOGICAL_DECODING`、分配 WAL 读取器与 reorder buffer 与快照构建器、用 wrapper 装配插件回调 |
| `src/backend/replication/logical/logical.c` | `CreateInitDecodingContext` | 为新建逻辑槽建立解码上下文：校验槽类型与所属库、登记插件名、预留或写入 `restart_lsn`、在双重锁下算出并钉住 xmin 地平线、落盘后调用插件 `startup_cb` |
| `src/backend/replication/logical/logical.c` | `CreateDecodingContext` | 为已有逻辑槽建立解码上下文：校验槽可用性、决定起点 LSN（含对过旧确认值的前移处理）、按需现场开启两阶段解码并回写槽状态 |
| `src/backend/replication/logical/decode.c` | `LogicalDecodingProcessRecord` | 单条 WAL 记录的解码入口：包装记录、归置子事务到顶层事务、按 rmgr 分发到各自的 `rm_decode`，无解码器的 rmgr 则只做 xid 记账 |

- `src/backend/replication/logical/logical.c`：`CreateInitDecodingContext`、`CreateDecodingContext`、`StartupDecodingContext`、`LoadOutputPlugin`、`CheckLogicalDecodingRequirements`、`LogicalDecodingProcessRecord`、`LogicalBeginDecoding`、`LogicalOutputWrite`、`FreeDecodingContext`。
- `src/backend/replication/logical/decode.c`：`LogicalDecodingProcessRecord`、`heap_decode`、`heap2_decode`、`xact_decode`、`standby_decode`、`DecodeInsert`、`DecodeUpdate`、`DecodeDelete`、`DecodeCommit`。
- `src/include/replication/logical.h`：`LogicalDecodingContext`、`LogicalOutputPluginCallbacks` 等。
- `src/backend/replication/logical/reorderbuffer.c`：`ReorderBufferAllocate`、`ReorderBufferQueueChange`、`ReorderBufferCommit`、`ReorderBufferProcessXid`、`ReorderBufferAssignChild`。

## 参考


- [PostgreSQL 文档：逻辑解码](https://www.postgresql.org/docs/current/logicaldecoding.html) —— 解码槽、变更流与快照的整体语义
- [PostgreSQL 文档：逻辑解码输出插件](https://www.postgresql.org/docs/current/logicaldecoding-output-plugin.html) —— `startup_cb`、`begin_cb`、`change_cb`、`commit_cb` 等回调契约
- [PostgreSQL 官方源码：logical.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/logical.c) —— 解码上下文的装配与插件准入实现

- [PostgreSQL 源码：logical.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/logical.c)
- [PostgreSQL 文档：逻辑解码](https://www.postgresql.org/docs/current/logicaldecoding.html)
- [PostgreSQL 文档：逻辑复制协议](https://www.postgresql.org/docs/current/protocol-logical-replication.html)

## 与主核 / AI 的关系


主核 `engine/db` 没有逻辑解码层，它的 WAL 只有重放语义、没有面向订阅者的变更流。不过主核的多模态设计里存在结构同源的问题：把变更流从一个节点送到另一个节点，需要同样的三件套——「变更的顺序与事务边界」（主核的 WAL 记录有 LSN 与事务边界，但没有跨节点累积器）、「变更所依赖的元数据快照」（主核有 catalog 层，但没有版本化快照）、「消费者的进度锚点与重放起点」（主核只有单机 `checkpoint_lsn`）。`LogicalDecodingContext` 把这三者显式挂在一个对象上的做法，可以作为主核将来做跨节点同步时的结构参照。

逻辑解码是 PostgreSQL 把「物理 WAL」重建成「逻辑变更」的桥梁：同一份 WAL，物理复制把它逐字节重放，逻辑解码则把它解读成表与行的变化。它展示了几个在数据库内核中反复出现的思路：日志里包含足够的信息以支持按逻辑重放；事务的顺序通过一个缓冲区（ReorderBuffer）来保证；读取进度通过复制槽持久化；插件式输出把「解码什么」与「输出成什么格式」分开。对自研内核的启发是：如果能在 WAL 里同时保留足够的信息（旧值、表 OID、列号），就能在不重新扫描表的前提下重建逻辑变更。

