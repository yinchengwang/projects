---
project: postgres
feature: origin-tracking
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/origin.c
    symbols: [replorigin_create, replorigin_session_setup, replorigin_get_progress]
---

# 复制来源追踪

<figure class="wiki-viz" data-viz="postgres-i09-origin-tracking" data-kind="flow-chart" data-title="复制来源追踪 origin"></figure>

## 一句话职责


复制来源（replication origin）为「变更来自哪个远端节点」和「该远端进度追到哪」提供持久标识，使逻辑复制在崩溃重启后能从正确位置续传，并让输出插件识别并过滤自己产生过的变更以避免环路。

讲复制来源追踪（origin）：pg_replication_origin 的名字到短 ID 映射、共享内存 ReplicationState 数组中的远程/本地 LSN 进度、会话绑定、推进路径与 checkpoint/WAL 持久化。

## 先讲个场景

在逻辑复制里，订阅端从发布端收到变更，并把这些变更应用到本地的表上 —— 本地表因此也产生了新的数据页和新的 WAL。这时一个自然的问题冒出来：**如果这条 WAL 又被复制回发布端，会不会形成循环？** 例如 A 复制到 B、B 又复制回 A，同一条变更就可能在这些节点之间转圈。要检测并切断这样的循环，每条「由复制而来的变更」都需要带上一个标记：它来自哪个外部的复制来源。这就是 **origin**（复制来源）追踪。

除了防环，origin 还有一个同样重要的作用：**记录每个复制来源的进度**。订阅端应用了多少、对应发布端的哪个 LSN，都记在 origin 的运行时状态（`remote_lsn`、`local_lsn`）里。断点续传（重启后从上次应用的位置继续）、级联复制、`pg_replication_origin_progress()` 等功能都依赖它。PostgreSQL 的做法是：给每个来源一个 2 字节的内部 ID（`roident`）与一个最多 512 字节的外部名（`roname`），把名字到 ID 的映射存在 `pg_replication_origin` 目录里，把运行时进度放在共享内存的 `ReplicationState[]` 数组里；然后在 WAL 记录中带上 origin 的 ID 与远端 LSN，这样重放时就能恢复进度。

这一页讲 origin 的这些内容：创建（2 字节 ID 如何分配）、会话绑定、进度读写的两条路径、WAL 中的 origin 信息以及 checkpoint 的持久化。逻辑解码的可见性判定（`snapbuild`）、变更装配（`reorderbuffer`）、订阅端如何应用消息（`worker`）都不在本页；循环检测本身是解码侧调用过滤函数完成，本页只提供「来源」的信息。

## 数据结构长什么样


### `pg_replication_origin` 与 `ReplicationState`

`pg_replication_origin` 是一张系统目录：每行是一个 origin，`roident` 是 2 字节的内部 ID（`RepOriginId`），`roname` 是外部名（`text`/varchar，最长 `MAX_RONAME_LEN` = 512 字节）。这张目录有个特别的约束：**它没有 TOAST 表**。代码里用 `Assert(!OidIsValid(rel->rd_rel->reltoastrelid))` 守着这一点，原因是 origin 的访问（尤其是 `replorigin_create`）需要在没有合适快照的情况下进行（`SnapshotDirty` 甚至更早），若值可能被 TOAST 到外部表，读它们就需要正确快照。512 字节的名字上限正是为了让名字总能装进行内。

`ReplicationState` 则是共享内存里的一个数组（`replication_states[]`，大小有上限），每项对应一个 `roident`：`remote_lsn`（这个来源的远端提交位置，语义是「该来源的 WAL 已应用到该 LSN」）、`local_lsn`（这些远端变更在本地产生的 WAL 位置，用于崩溃后的对齐）、`acquired_by`（当前占用该 origin 的进程 PID，0 表示空闲）、`refcount`（被多少个进程/会话共享引用）、以及 per-slot 的 `LWLock`（保护 lsn 字段）。整个数组的分配与查找由 `ReplicationOriginLock`（一个 LWLock）保护。进程级别还有 `session_replication_state`（本后端绑定到哪个 origin，一个指针缓存）与 `replorigin_xact_state`（当前事务的来源 origin、远端 LSN 与时间戳，提交时写进 WAL）。

### 短 ID 与长名字：为什么拆成两半

`RepOriginId` 是 `uint16`（2 字节）。它会出现在每一条携带来源的 WAL 记录的头部（`xl_xid` 附近的 origin 字段），以及共享内存 `replication_states[]` 数组的索引位置。如果直接用名字，这些地方都放不下（名字最长 512 字节）；如果用一个 4 字节的 OID，每条带 origin 的 WAL 记录与每个共享槽位都要多占空间。所以设计上把它拆成「目录里的名字 ↔ 短 ID」：WAL 与共享内存用短 ID，人读的接口（`pg_replication_origin`、`pg_replication_origin_status`、`pg_replication_origin_advance(text, lsn)`）用名字，两者由目录做映射。源码注释也提醒：2 字节意味着这套设计假设单套复制拓扑中节点数不会超过 65535。

### 每次提交带进 WAL 的 `replorigin_xact_state`

`replorigin_xact_state` 是进程级结构，几个字段：`origin_id`（当前事务的来源 origin，`InvalidRepOriginId` 表示不是复制来的）、`remote_lsn`（远端提交位置）、`local_lsn`（本地对应的位置）、以及时间戳相关字段。当本地事务提交时，提交 WAL 记录会带上这些信息；恢复时重放提交记录即可把该 origin 的进度更新到 `remote_lsn`。这个结构由 `replorigin_session_origin`、`replorigin_session_origin_lsn` 等会话级函数读写；它在 `replorigin_session_setup` 之后有效。

### 两个锁与一个条件变量

`ReplicationOriginLock`（LWLock）保护 `replication_states[]` 的分配、查找、引用计数与 `acquired_by` 的变更；每个 `ReplicationState` 里还有一个自己的 `LWLock`（或轻量锁），保护该槽位的 `remote_lsn`/`local_lsn` 更新（因为 `replorigin_get_progress` 可能在别的进程读它）。此外有一个条件变量用于「等待某 origin 被释放」：当一个进程要 drop 一个 origin 而它还被别的会话占用时，会等在这个条件变量上；占用者退出时（`ReplicationOriginExitCleanup` → `replorigin_session_reset_internal`）把引用计数减到零并 `ConditionVariableBroadcast` 唤醒等待者。

## 机制是什么



origin 由两部分组成：`pg_replication_origin` 里的持久记录（外部名 `roname` 与内部 2 字节 `roident`），以及共享内存 `ReplicationState[]` 数组中的运行时进度（`remote_lsn` 远端提交位置、`local_lsn` 本地对应位置）。文件名与槽位都要在 WAL 与共享内存中使用紧凑的内部 ID，因此需要这个「短 ID + 长名」的拆分；源码注释说明 2 字节来源假设单套复制拓扑中不会超过 65k 个节点。

每个后端最多绑定一个会话级 origin（`session_replication_state`），绑定后可用更廉价的 `replorigin_session_advance` 推进；`replorigin_xact_state` 记录当前事务的来源 origin、远端 LSN 与时间戳，提交记录会把它们写进 WAL，从而让恢复后也能重建精确进度。本页负责 origin 的创建、会话绑定、进度读写与 checkpoint 持久化，不负责逻辑解码的可见性判定（i07）、变更装配（i06）或订阅端消息应用（i05）。循环检测本身（origin 过滤）发生在解码侧调用 `filter_by_origin`，本页只提供被判定的来源信息。

origin 的要点是「两个层面分开」：**持久层**是 `pg_replication_origin` 目录（名字 ↔ 短 ID，持久且需要事务）；**运行层**是共享内存中的 `ReplicationState[]`（每个 origin 当前的 remote_lsn/local_lsn，以及当前被谁占用）。会话绑定（`replorigin_session_setup`）把本进程与一个 origin 联系起来，此后提交事务时就能把「来源 ID + 远端 LSN」写进本地的 WAL 记录，并廉价地推进进度（`replorigin_session_advance` 只做单调比较与写入，不加锁不写日志）。而不在会话中的推进（`replorigin_advance`）则要加锁、可能要写 `xl_replorigin_set`。持久化方面有三条路径：提交 WAL 记录携带 origin 信息、显式的 `xl_replorigin_set`、以及 checkpoint 时把当前的 `remote_lsn` 写入 `pg_logical/replorigin_checkpoint`。这三者一起，保证重启后能重建出每个来源已应用到哪个 LSN。

### 防环：origin 如何被用来做过滤

每个被应用的远端事务在订阅端写入本地 WAL 时会带上前述 `replorigin_xact_state` 里的来源 ID（`origin_id`）。如果这个订阅端本身又是另一条复制链的上游（例如级联复制），它的 walsender 在解码这些 WAL 时就能看到「这条变更的最初来源是谁」。逻辑解码的输出插件（具体由 `filter_by_origin` 这类回调）可以据此判断：如果一条变更的来源正好是「我下游那个节点已经有的」，就不再发给它 —— 这样 A→B→C 且 A→C 的拓扑中，C 不会从 A 和 B 各收到一次同一条变更。origin 在这里的角色就是「给每条变更一个稳定的来源标记」。

## 怎么实现的



1. `replorigin_create` 必须在事务中调用，名字长度上限 `MAX_RONAME_LEN`（源码为 512 字节）。由于内部 ID 只有 2 字节，不能依赖常规 OID 分配：它对 `pg_replication_origin` 加 `ExclusiveLock`，用 `SnapshotDirty` 允许读到其他未提交会话刚插入的行，然后从 1 开始线性扫描 `roident` 找第一个未被占用的值，插入新行并 `CommandCounterIncrement` 让自身可见。
2. 之所以能无快照访问该 catalog，是因为它被刻意设计成没有 TOAST 表（源码以 `Assert(!OidIsValid(rel->rd_rel->reltoastrelid))` 守住这一点），而 `roname` 靠 512 字节上限避免离行存储。若给它加 TOAST 表，就必须在每处访问前准备快照。
3. `replorigin_session_setup` 在 `ReplicationOriginLock` 排他锁下，在 `replication_states[]` 中找该 `roident` 的槽位或一个空槽；`acquired_by == 0` 表示本进程首次获取，要求槽位空闲；传入非零 `acquired_by`（首个进程 PID）表示多进程共用同一 origin（如 parallel apply），仅做一致性断言。成功后 `refcount++`，并把指针缓存到 `session_replication_state` 以避开后续每次提交都线性查找。
4. 进程退出时 `ReplicationOriginExitCleanup` 调 `replorigin_session_reset_internal`：只有 `acquired_by` 恰好是自己时才清 PID，`refcount--`，然后 `ConditionVariableBroadcast` 唤醒可能在等该 origin 释放的 drop 流程。
5. `replorigin_get_progress` 以 `ReplicationOriginLock` 共享锁遍历数组，找到后在其 per-slot `LWLock` 下读 `remote_lsn`/`local_lsn`；`flush` 为真则对 `local_lsn` 调 `XLogFlush`，保证返回的远端位置对应的本地记录已经落盘——否则崩溃后可能丢失本地未持久化部分却已宣告进度。
6. 进度推进有两条路径：非会话路径 `replorigin_advance` 在两张锁下更新，并按 `wal_log` 决定是否写 `xl_replorigin_set` 记录（`force` 字段即 `go_backward`），WAL 重放时不再写日志；会话路径 `replorigin_session_advance` 只单调取较大值，不做锁与日志。
7. checkpoint 时把 `ReplicationState` 的 `remote_lsn` 写入 `pg_logical/replorigin_checkpoint`（临时文件 + rename，magic `REPLICATION_STATE_MAGIC` 0x1257DADE）；写入前对 `local_lsn` 做 `XLogFlush`，保证 checkpoint 中引用的本地事务确实在盘上。

实现里的取舍和细节：**为什么是 2 字节 ID**：origin 的 ID 会出现在每条带 origin 的 WAL 记录里以及共享内存每一个槽位里，短 ID 能省大量空间（源码注释自承用 2 字节是因为单套拓扑不会超过 65k 个节点）；代价是分配用线性扫描（在排他锁下从 1 开始找第一个未占用的值），源码注释也说 "That's not particularly efficient, but this should be a fairly infrequent operation"。**无快照访问**：`replorigin_create` 用 `SnapshotDirty` 才能看到别的未提交会话插入的行（从而避免重复分配同一个 ID），而实现这一点的前提正是该目录没有 TOAST 表、名字长度有上限。**共享计数**：`acquired_by` 记录「第一个占用它的 PID」，`refcount` 统计共享者；parallel apply 多进程共享一个 origin 时，靠传入的 `acquired_by` 做一致性断言。**退出清理**：进程退出时的 `ReplicationOriginExitCleanup` 会调用 `replorigin_session_reset_internal` 递减引用并唤醒可能在等它释放的 drop 流程（`ConditionVariableBroadcast`）。**checkpoint**：`replorigin_checkpoint` 在写文件前 `XLogFlush(local_lsn)`，确保 checkpoint 里引用的本地事务确实已经落盘。

### 共享与复用的细节

`replorigin_session_setup` 支持多个进程共享同一个 origin（例如并行应用时，leader 与 parallel worker 都针对同一个订阅的 origin）。它的参数 `acquired_by` 是「首个占用该 origin 的进程 PID」：第一个进程传 0 并真正把 `acquired_by` 写成自己的 PID；后续进程传这个 PID，函数只做一致性断言（确保大家用的是同一个首进程）并 `refcount++`。这样引用计数能正确反映有多少会话在使用它，退出时逐个减回去。另外 `replorigin_session_reset` 会解除本进程的会话绑定（递减引用、清 `session_replication_state`），通常在 apply worker 结束时调用。

## 一次操作里数据怎么变


看一条「订阅端应用发布端变更」的完整路径。

订阅端的 apply worker 启动时，会用 `replorigin_by_name` 找到（或 `replorigin_create` 建立）它对应的 origin —— 名字通常是订阅生成的。接着 `replorigin_session_setup` 把这个 origin 绑定到当前进程：它取 `ReplicationOriginLock` 排他锁，在 `replication_states[]` 里找到这个 `roident` 对应的槽位（或一个空槽），把 `acquired_by` 设为自己的 PID、`refcount` 加一，并把 `session_replication_state` 指向它。

之后，每当它收到并应用一个远端事务（例如一条 INSERT），在本地执行插入时会写本地 WAL；在提交这个本地事务时，`replorigin_xact_state` 里记着的 origin ID 与远端 LSN 被写进提交 WAL 记录。同时代码调用 `replorigin_session_advance(remote_lsn, local_lsn)` 推进进度：它在会话绑定的那个 `ReplicationState` 上把 `remote_lsn`/`local_lsn` 单调地更新为更大的值。这个更新不需要查共享数组、不写 WAL（因为提交记录已经带上了 origin 信息）、也不加锁。

稍后，如果订阅端崩溃重启，恢复过程会从 checkpoint 的 origin 快照与之后的 WAL 记录（提交记录里的 origin 字段以及 `xl_replorigin_set`）重建这些进度。重启后的 apply worker 再次绑定它的 origin，`replorigin_get_progress`（带 `flush`）就能读回「已经应用到远端哪个 LSN」—— 这就是它向发布端请求继续的起点。如果某个进程要**直接推进**某个 origin 到一个位置（而不是通过提交记录），它用 `replorigin_advance`：这个函数会加锁，并按需要写一条 `xl_replorigin_set` 记录（带有 LSN 与 force 标志），让这次推进也持久化。`flush` 参数在这里很重要：如果调用方要求读到「本地的进度已落盘」，函数会对 `local_lsn` 调 `XLogFlush`，否则在崩溃后可能出现「进度已回报、但本地变更丢了」的不一致。

### 一个具体的进度值如何变化

假设某个 origin（roident = 3，名字 `sub1`）的 `remote_lsn` 当前是 0/1A2B、`local_lsn` 是 0/1A00。apply worker 应用了一个远端事务，它的提交位置是 0/2C00，本地写入该事务产生的 WAL 位置到 0/2D00。提交时 `replorigin_session_advance(0/2C00, 0/2D00)` 把 `remote_lsn` 推到 0/2C00、`local_lsn` 推到 0/2D00（单调取较大值 —— 如果传入比当前更小的值就被忽略）。同时这个事务的提交 WAL 记录里带着 origin ID 3 与远端 LSN 0/2C00。倘若进程在 `local_lsn` 的记录还没落盘时就崩溃，重启后的 `replorigin_get_progress(..., flush=true)` 会先把 `local_lsn` XLogFlush，从而保证「已回报的远端进度」对应的本地变更确实已持久 —— 否则就会出现「告诉发布端我已应用到 0/2C00，但本地其实丢了这段」的情况。

## 边界与常见误解


- **误解：origin 就是一个 LSN 数字。** 不只是。一个 origin 有外部名、2 字节的内部 ID、在共享内存中的进度（remote/local LSN）、会话绑定状态（`acquired_by`、`refcount`）以及在 WAL 记录里携带的来源 ID 与远端 LSN。
- **误解：origin 的内部 ID 可以任意大。** 它是 2 字节（`RepOriginId`），由线性扫描分配。源码注释说这假设单套复制拓扑中不会超过 65k 个节点。
- **误解：origin 的进度只在 checkpoint 时写进磁盘。** 不是。事务提交的 WAL 记录里也会带上 origin 信息（来源 ID、远端 LSN），恢复时可以从重放中重建；此外 `replorigin_advance` 若带 `wal_log` 也会写 `xl_replorigin_set`。checkpoint 只是写一个快照基线。
- **误解：origin 的进度可以回退。** 会话路径 `replorigin_session_advance` 只单调地取较大值；非会话的 `replorigin_advance` 支持 `go_backward`（用于比如 tablesync 把 origin 定位到起点），但它走的是带锁并写 WAL 的路径。
- **误解：每个后端可以同时绑定多个 origin。** 一个后端至多有一个会话级 origin（`session_replication_state`）；多进程可以共享同一个 origin（parallel apply），由 `acquired_by` 的 PID 与 `refcount` 协调。
- **误解：`pg_replication_origin` 可以用 TOAST。** 刻意没有 —— 以便一些路径能在无快照的情况下访问它；`roname` 的长度上限就是为此而设。
- **边界**：本页讲 origin 的创建、绑定、进度读写与持久化。逻辑解码的可见性判定、变更装配、订阅端消息应用、以及循环检测中调用 `filter_by_origin` 的逻辑（只使用这里提供的来源信息）都不在本页。

### 与两阶段事务（prepared transactions）的交界

在两阶段提交中，一个来自远端的 prepared 事务会在本地先预备、之后才提交。origin 的处理也覆盖这一点：prepared 事务的 WAL 记录同样会记下其来源 origin 与远端 LSN；提交 prepared 时再更新进度。`ReplicationState` 本身记录的是「已提交应用到的位置」，所以一个尚未提交的 prepared 事务不应把进度推进到它的 LSN 之后。这一层与两阶段解码（`two_phase`）配合，属于 origin 与两阶段事务的交界。

## 关键取舍


- **源码事实：**内部 ID 只有 2 字节且按线性扫描分配，源码注释自承 "That's not particularly efficient, but this should be a fairly infrequent operation"。放弃通用 OID 分配器的扩展性与速度，换来 WAL 与共享内存中的紧凑表示；若改用 4 字节 ID，每条带 origin 的 WAL 记录与每个槽位都要变大。
- **源码事实：**`replorigin_create` 依赖「`pg_replication_origin` 没有 TOAST 表」这一隐含约束，并用 512 字节名字上限维持它。放弃无长度限制的名字，换来可在无快照下安全读写该 catalog；若允许更长名字或加 TOAST，则必须补齐快照准备，否则会读到不可见的离行数据。
- **源码事实：**`replorigin_get_progress` 的 `flush` 参数决定是否 `XLogFlush(local_lsn)`。调用方若为省 I/O 传 false，可能在崩溃后回报了本地尚未持久化的远端进度，导致重复应用或位置错乱；源码把这条代价显式交给调用方选择。
- **源码事实：**`replorigin_advance` 默认要求调用者持有 `pg_replication_origin` 的 `RowExclusiveLock`（恢复期除外），而 `wal_log` 决定是否产生 WAL。源码注释说明强制设置应记 WAL 以便备库也能获得该信息；若一律不记日志，则强制回退的进度无法传播到备库。

- **源码事实：**内部 ID 只有 2 字节且按线性扫描分配，源码注释自承 "That's not particularly efficient"。**架构推论：**放弃通用 OID 分配器的扩展性与速度，换来 WAL 与共享内存中的紧凑表示；若改用 4 字节 ID，每条带 origin 的 WAL 记录与每个共享槽位都要变大。
- **源码事实：**`replorigin_create` 依赖「`pg_replication_origin` 没有 TOAST 表」这一隐含约束，并用 512 字节名字上限维持它。**架构推论：**放弃无长度限制的名字，换来可在无快照下安全读写该目录；若允许更长名字或加 TOAST，就必须补齐快照准备，否则会读到不可见的离行数据。
- **源码事实：**`replorigin_get_progress` 的 `flush` 参数决定是否 `XLogFlush(local_lsn)`。**架构推论：**调用方若为省 I/O 传 false，可能在崩溃后回报了本地尚未持久化的远端进度，导致重复应用或位置错乱；源码把这条代价显式交给调用方选择。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/origin.c` | `replorigin_create` | 在排他锁与 dirty snapshot 下扫描分配 2 字节内部 ID 并写入持久 origin 记录 |
| `src/backend/replication/logical/origin.c` | `replorigin_session_setup` | 为当前后端绑定共享内存 origin 槽位、维护 `acquired_by`/`refcount` 与查找缓存 |
| `src/backend/replication/logical/origin.c` | `replorigin_get_progress` | 在共享锁下读取该 origin 的远端/本地进度，并按需 flush 本地 WAL |

- `src/backend/replication/logical/origin.c`：`replorigin_create`、`replorigin_by_name`、`replorigin_session_setup`、`replorigin_session_reset_internal`、`replorigin_session_advance`、`replorigin_advance`、`replorigin_get_progress`、`replorigin_checkpoint`、`ReplicationOriginExitCleanup`。
- `src/include/replication/origin.h`：`RepOriginId`、`ReplicationState`、`replorigin_xact_state` 等。
- `src/include/catalog/pg_replication_origin.h`：`pg_replication_origin` 系统目录定义。
- `src/backend/storage/ipc/` 或 `src/backend/access/transam/xlog.c`：checkpoint 时调用 `replorigin_checkpoint`。

## 与主核 / AI 的关系


暂无直接对应。

复制来源追踪看似只是一个 LSN 的记账，却把「防环」「断点续传」「级联复制」「统一进度可查询」串在了一起。它对任何多跳复制系统的启示是：每条被复制的写入都要带上「它最初来自哪里」的标识，并且这个标识要足够便宜（进每条 WAL 记录、每个共享槽位）—— 这里选择了 2 字节的短 ID 与一个名字映射表；进度需要一份运行时的共享状态（快速推进）加上一份持久的基线（checkpoint 快照）和不间断的增量（WAL 里的 origin 信息）。

## 参考

- [PostgreSQL 文档：逻辑复制的冲突与环路处理](https://www.postgresql.org/docs/current/logical-replication-conflicts.html) —— 支撑来源追踪用于避免环路的背景。
- [PostgreSQL 官方源码：origin.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/origin.c) —— 支撑 origin 创建、会话绑定、进度读写与 checkpoint 持久化。
- [PostgreSQL 文档：system administration functions 中的复制来源函数](https://www.postgresql.org/docs/current/functions-admin.html) —— 支撑 origin 进度的可观测接口。
