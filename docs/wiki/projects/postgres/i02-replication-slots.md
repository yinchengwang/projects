---
project: postgres
feature: replication-slots
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/slot.c
    symbols: [ReplicationSlotCreate, ReplicationSlotSave, ReplicationSlotsComputeRequiredLSN]
  - path: src/backend/replication/slotfuncs.c
    symbols: [pg_replication_slot_advance]
---

# 复制槽

<figure class="wiki-viz" data-viz="postgres-i02-replication-slots" data-kind="flow-chart" data-title="复制槽"></figure>

## 一句话职责


复制槽在主库上为一个消费方锚定进度点，使它对应的 WAL 段与旧行版本在消费方确认之前不被回收。

复制槽（replication slot）的持久化对象：结构、创建/占用/释放/推进位置、pg_replslot 下的原子持久化、WAL 与行版本两条下界、以及失效兜底。

## 先讲个场景


备库需要主库的 WAL 才能重做。可是主库上的 WAL 文件是会被回收的（`min_wal_size`/`max_wal_size`、归档策略等）：如果备库断线太久，或者逻辑复制暂停了一段时间，主库很快就会把旧 WAL 删掉，等备库回来时发现自己需要的段已经不在了 —— 只能重做基础备份。**复制槽**（replication slot）就是为了解决这个问题：它是一个持久化的对象，告诉主库「从某个 LSN 开始的 WAL 还请保留，直到我把消费进度推过去」。

复制槽有两种：**物理槽**只关心 WAL 位置（`restart_lsn`），供物理流复制使用；**逻辑槽**还要记录逻辑解码的进度（`confirmed_flush`）、使用哪个解码插件（`plugin`），以及一个 `catalog_xmin` —— 因为逻辑解码需要看到一致时刻的系统目录。两种槽都会影响 WAL 的回收，逻辑槽还会影响 vacuum（钉住行版本不被提前删除）。

这一页讲复制槽本身：它的结构（持久数据 + 运行态）、创建/占用/释放、位置怎样推进、状态怎样持久化（`pg_replslot` 目录而不是系统目录）、以及保留策略怎样落到「WAL 与行版本」两条全局下界上、失效时如何兜底。同步复制的确认机制、逻辑解码的解码过程、事务变更的累积与排序（重排缓冲）都不在本页。

## 数据结构长什么样



### `ReplicationSlot`：持久数据与运行态

共享内存里的槽是 `ReplicationSlot` 结构：其中 `data` 是 `ReplicationSlotPersistentData` —— 这部分会被持久化到磁盘：`name`（槽名）、`database`（所属数据库 OID，`InvalidOid` 表示物理槽）、`persistency`（持久策略：`RS_PERSISTENT` 跨重启、`RS_EPHEMERAL` 只在本次会话、`RS_TEMPORARY` 临时）、`xmin`（该槽需要保留的最老行版本事务号）、`catalog_xmin`（需要保留的最老目录版本）、`restart_lsn`（从此 LSN 起的 WAL 不能删）、`confirmed_flush`（逻辑解码已确认消费到的位置）、`two_phase`/`two_phase_at`、`plugin`（逻辑解码插件名）、`failover`、`synced` 等。其余字段是运行态，只在共享内存中：`dirty`/`just_dirtied`（是否需要写盘）、`effective_xmin`/`effective_catalog_xmin`（实际生效的地平线）、`candidate_xmin_lsn`/`candidate_restart_lsn`（候选推进位置）、`in_use`、`active_proc`（当前持有者的进程号）、`active_cv`（条件变量，等待槽可用的进程睡在这里）、`invalidated`（是否已失效）、`mutex`（保护槽内字段的自旋锁）、`io_in_progress_lock`（写盘互斥）等。

### 共享内存数组与槽的分类

所有槽放在一个共享内存数组里（`ReplicationSlotCtl->replication_slots`），数组长度足够容纳 `max_replication_slots` 个普通槽（加上 REPACK 专用的槽段）。宏 `SlotIsPhysical`/`SlotIsLogical` 判断一个槽是物理还是逻辑 —— 依据就是 `data.database` 是否有效。持久化不是写进系统目录，而是每个槽在 `$PGDATA/pg_replslot/<槽名>/state` 有一个状态文件，`StartupReplicationSlots` 在崩溃恢复之前把这些文件读回共享内存的数组。

### 持久化文件 `state` 的格式

`state` 文件的内容是：文件头（`magic` = `SLOT_MAGIC`、`version` = `SLOT_VERSION`、`length`），后面是 `ReplicationSlotPersistentData` 的字节，末尾是 CRC32C 校验和（覆盖前面所有字段）。代码里用 `ReplicationSlotOnDisk` 之类的结构描述这个布局。读取时 `RestoreSlotFromDisk` 会校验 magic 与版本、核对 CRC，若发现文件损坏（例如半截）就报错。之所以把 `length` 也写进去，是为了将来结构体扩展时能知道旧文件的长度（版本兼容）；`version` 与 `magic` 则在格式不兼容变更时提供明确的拒绝依据。这个文件放在 `pg_replslot/<slotname>/state`，目录名就是槽名。

### 槽名称与保留字

`ReplicationSlotValidateName` 检查槽名：只能包含小写字母、数字与下划线，且长度必须小于 `NAMEDATALEN`。此外有保留名（如 `pg_conflict_detection` 只允许逻辑 launcher 使用）。校验名称的理由不只是风格：槽名直接用来构造 `pg_replslot` 下的目录名，允许任意字符会带来路径安全问题。`failover` 属性也有约束：只能在主库上创建，且不能与 `RS_TEMPORARY` 组合 —— 因为临时槽不会同步到备库，二者语义冲突。

### 物理槽与逻辑槽的字段差异对照

物理槽：`database` 为 `InvalidOid`，`plugin` 为空，没有 `confirmed_flush` 的有效值，`xmin` 通常无效（不钉行版本），`restart_lsn` 是它的唯一位置。它由物理流复制的 walsender/备库推进，`catalog_xmin` 也不使用。逻辑槽：`database` 是具体库 OID，`plugin` 是解码插件名，`confirmed_flush` 记录已确认消费到哪，`restart_lsn` 通常可以早于 `confirmed_flush`（用于解码所需的重启点），`xmin` 与 `catalog_xmin` 钉住行版本与目录版本，`two_phase`/`two_phase_at` 在两阶段解码时使用。两者的共享内存布局是同一个 `ReplicationSlot`，只是字段含义与是否写入取决于类别。

### `effective_xmin` 与两个「候选」位置

运行态里的 `effective_xmin` / `effective_catalog_xmin` 和 `candidate_xmin_lsn` / `candidate_restart_lsn` 是解码过程中逐步确认的地平线：解码器可能先提出一个候选的 `xmin`（在某个 LSN 处），但要等到事务状态明确、或某个位置之后才能让这个 `xmin` 生效（`effective_xmin`）。这样做是因为「某个 xmin 是否真的还需要保留」取决于它对应的事务是否已被看到/已提交；在确定之前不能贸然用它去阻塞 vacuum。`last_saved_confirmed_flush` / `last_saved_restart_lsn` 则记录「上一次写进 state 文件的值」，用来判断是否需要写盘、以及写入时给 `dirty` 清标志的正确性。

## 机制是什么


复制槽把「谁还没消费完」从 WAL 回收与 vacuum 的隐式假设变成显式的、可持久化的对象。每个槽是共享内存数组 `ReplicationSlotCtl->replication_slots` 里的一项，由两部分组成：跨重启保留的 `ReplicationSlotPersistentData`（名字、所属数据库 `database`、`persistency`、`xmin`/`catalog_xmin`、`restart_lsn`、`confirmed_flush`、`two_phase`/`two_phase_at`、`plugin`、`failover`、`synced`）与只在共享内存里存在的运行态字段（`dirty`/`just_dirtied`、`effective_xmin`、`effective_catalog_xmin`、候选推进位置 `candidate_xmin_lsn`/`candidate_restart_lsn`、以及 `last_saved_confirmed_flush`/`last_saved_restart_lsn`）。持久态落在 `$PGDATA/pg_replslot/<槽名>/state`，由 `StartupReplicationSlots` 在崩溃恢复之前读回共享内存。

槽按 `data.database` 是否有效分成物理槽与逻辑槽（`SlotIsPhysical`/`SlotIsLogical` 宏）：物理槽只记 WAL 位置，逻辑槽还要额外钉住 catalog 的 xmin 地平线，因为解码需要看到一致时刻的 catalog 快照。槽本身不搬运任何字节：它只声明「从这里开始的 WAL 与这些行版本还不能删」，把数据发给客户端属于物理流复制侧，把 WAL 变成事务变更属于逻辑解码侧。

保留策略最终落到两条全局下界上。`ReplicationSlotsComputeRequiredXmin` 汇总所有有效槽中最老的 `effective_xmin` 与 `effective_catalog_xmin`，交给 procarray 作为 replication slot xmin，阻止 vacuum 提前删掉仍可能被解码看到的行版本；`ReplicationSlotsComputeRequiredLSN` 汇总所有有效槽中最老的 `restart_lsn`，交给 xlog 的 `XLogSetReplicationSlotMinimumLSN`，阻止对应 WAL 段被回收。本页不负责同步复制的确认与 quorum 策略（`syncrep.c`）、不负责逻辑解码本身（`logical.c`、`decode.c`）、也不负责事务变更的累积与排序（`reorderbuffer.c`）。

槽的失效是这条保留链的兜底：当 `max_slot_wal_keep_size` 等上限已经越过槽需要的资源时，`InvalidateObsoleteReplicationSlots` 会用 `RS_INVAL_WAL_REMOVED`/`RS_INVAL_HORIZON`/`RS_INVAL_WAL_LEVEL`/`RS_INVAL_IDLE_TIMEOUT` 标记槽失效，失效的槽不再参与下界计算，也不能再被取用。

把复制槽理解成「一个声明保留的句柄」最贴切。它不搬数据、不发 WAL（发 WAL 是 walsender 的事），也不解码变更（那是逻辑解码的事）。它做的只有两件事：第一，记录消费进度（物理槽的 `restart_lsn`、逻辑槽的 `confirmed_flush`）；第二，根据进度推导出「哪些资源还不能回收」—— WAL 从 `restart_lsn` 起不能删，行版本（以及逻辑槽的目录版本）从 `xmin`/`catalog_xmin` 起不能 vacuum 掉。保留并不是每条 WAL 或每个行版本都做标记，而是通过两条汇总出来的「下界」全局生效：`ReplicationSlotsComputeRequiredLSN` 把所有槽里最老的 `restart_lsn` 交给 xlog 做回收下界，`ReplicationSlotsComputeRequiredXmin` 把所有槽里最老的 `effective_xmin`/`effective_catalog_xmin` 交给 procarray 做真空下界。

## 怎么实现的


1. **创建与命名。** `ReplicationSlotCreate` 先用 `ReplicationSlotValidateName` 校验名字：只允许小写字母、数字与下划线，长度必须小于 `NAMEDATALEN`；`pg_conflict_detection` 是保留名，仅逻辑 launcher 可用。带 `failover` 的槽不允许建在备库上，也不允许与 `RS_TEMPORARY` 组合（临时槽不会同步到备库）。
2. **在共享数组里占位。** `ReplicationSlotCreate` 先取 `ReplicationSlotAllocationLock` 独占（防止并发分配同一个槽名，也防止与正在清理的旧槽目录打架），再取 `ReplicationSlotControlLock` 共享扫全数组查重名并挑一个空闲槽。普通槽取 `max_replication_slots` 段，REPACK 专用槽取 `max_repack_replication_slots` 段；源码里这两个 GUC 的默认值分别是 10 与 5。全部被占用时报 `CONFIGURATION_LIMIT_EXCEEDED` 并提示调大对应 GUC。
3. **初始化状态并落盘。** 填充 `data`（`database` 按 `db_specific` 取 `MyDatabaseId` 或 `InvalidOid`，`two_phase_at` 置 `InvalidXLogRecPtr`）并复位运行态字段；随后 `CreateSlotOnDisk` 建 `pg_replslot/<名字>.tmp` 目录、置 `dirty = true` 让 `SaveSlotToPath` 写出 `state`，再把目录 `rename` 成正式名字，并在临界区里 fsync 槽目录与 `pg_replslot` 目录。
4. **置为 in_use 并归属本进程。** 再取 `ReplicationSlotControlLock` 独占，置 `slot->in_use = true`，在 `slot->mutex` 自旋锁下把 `active_proc` 设为 `MyProcNumber`，并把 `MyReplicationSlot` 指向它；逻辑槽还要建 pgstat 统计项。之后释放 `ReplicationSlotAllocationLock`，广播 `slot->active_cv`。
5. **占用与释放。** `ReplicationSlotAcquire` 在 `ReplicationSlotControlLock` 共享下按名字找槽；若已被别的进程持有，`nowait` 为假时用条件变量 `active_cv` 睡眠等待，为真时直接报 `OBJECT_IN_USE`。拿到槽后复查 `invalidated`，已失效的槽不再可用。`ReplicationSlotRelease` 对 `RS_EPHEMERAL` 槽直接 drop，对 `RS_PERSISTENT` 槽只清 `active_proc`、记 `inactive_since` 并广播，槽本身保留。
6. **预留 WAL。** `ReplicationSlotReserveWal` 在 `ReplicationSlotAllocationLock` 独占下写 `data.restart_lsn`：物理槽取 `GetRedoRecPtr()`，备库上的逻辑槽取 `GetXLogReplayRecPtr(NULL)`，主库逻辑槽取 `GetXLogInsertRecPtr()`（随后由 `LogStandbySnapshot` 打出构建快照所需的记录并 `XLogFlush`）。写完立刻重算下界，并检查 `XLogGetLastRemovedSegno()`，发现需要的 WAL 已被并发回收就直接报错。
7. **推进位置。** `pg_replication_slot_advance` 先做权限校验，把目标 LSN 夹到本机已 flush 的位置（恢复中则夹到 replay 位置），再以 `nowait = true` 取槽。若槽的 `restart_lsn` 从未有效，报「槽从未预留过 WAL 或已被失效」。逻辑槽的下限是 `confirmed_flush`（更早的数据已不可用），物理槽的下限是 `restart_lsn`；目标小于下限时直接报错。通过后按槽类型分派：物理槽在 `restart_lsn` 前移时置脏并唤醒持有 failover 逻辑槽的 walsender，逻辑槽交给 `LogicalSlotAdvanceAndCheckSnapState`。函数末尾重算 xmin 与 LSN 下界、释放槽，返回（槽名，实际到达位置）。
8. **持久化。** `ReplicationSlotSave` 把当前持有的槽写到 `pg_replslot/<槽名>`。真正干活的是 `SaveSlotToPath`：只有 `dirty` 为真才动手，先取 `slot->io_in_progress_lock` 独占，写 `state.tmp`（`O_CREAT|O_EXCL|O_WRONLY`），填入 `magic`（`SLOT_MAGIC`）、`version`（`SLOT_VERSION`）、`length`，在 `slot->mutex` 下拷出 `slot->data`，对校验和覆盖区算 CRC32C，然后 `pg_fsync`、`close`、`rename` 成 `state`，最后在临界区里 fsync 文件、槽目录与 `pg_replslot` 目录。成功后清 `dirty`（若期间又被置 `just_dirtied` 则保留），并把 `last_saved_confirmed_flush`、`last_saved_restart_lsn` 记成刚写下去的值。

实现层面的要点：**并发控制**用三把锁 —— `ReplicationSlotAllocationLock`（分配/释放槽的目录与共享数组位置）、`ReplicationSlotControlLock`（扫数组、查名、改 `in_use` 等短临界区）、`slot->mutex`（保护单个槽的字段，自旋锁），外加 `active_cv` 条件变量让「槽正被占用」的等待变成睡眠而不是忙等。**持久化的原子性**：`SaveSlotToPath` 写 `state.tmp` 带 CRC 校验、fsync 后 rename 成 `state`，再 fsync 目录；目录本身也是先建 `<name>.tmp` 再 rename。这样即使写到一半崩溃，硬盘上要么是完整的旧 state、要么是完整的新 state，不会出现半截文件。**预留 WAL 的边界**：创建槽时 `ReplicationSlotReserveWal` 会通过 `XLogGetLastRemovedSegno()` 检查「我预留的位置是不是已经被回收掉了」，若已被回收就直接报错（因为那个位置已经不可用）。**推进位置时的夹取**：`pg_replication_slot_advance` 会把目标 LSN 夹到本机已 flush（或恢复中的 replay）位置，防止把槽推到尚未产生的 WAL 位置。

## 一次操作里数据怎么变



以创建一个逻辑槽为例（`SELECT pg_create_logical_replication_slot('myslot', 'test_decoding')` → 内部的 `ReplicationSlotCreate`）。

首先校验名字（小写字母、数字、下划线，长度有限），检查前置条件（带 `failover` 的槽不能在备库建，也不能与临时槽组合）。然后拿 `ReplicationSlotAllocationLock` 的独占锁，扫共享数组看有没有同名槽、找一个空闲位置；逻辑槽的 `database` 被设为当前数据库 OID（`db_specific` 为真时）—— 这就是它与物理槽的区分所在。接着填充 `data` 的初值（`restart_lsn` 后面由 `ReplicationSlotReserveWal` 预留；`confirmed_flush` 初值无效；`two_phase_at` 无效），复位运行态。落盘：`CreateSlotOnDisk` 在 `pg_replslot` 下建 `<名字>.tmp` 目录、置 `dirty` 后调 `SaveSlotToPath` 写出 `state`（含 magic、version、length、CRC32C），fsync 后再把目录 `rename` 成正式名字并在临界区 fsync 槽目录与 `pg_replslot`。随后再拿一次 `ReplicationSlotControlLock` 独占，把 `in_use` 置真、在 `slot->mutex` 下把 `active_proc` 设为当前进程号、把 `MyReplicationSlot` 指向它（即「当前进程持有这个槽」），最后释放 allocation lock 并广播 `active_cv`。

之后 `ReplicationSlotReserveWal` 为它预留 WAL：对主库上的逻辑槽，`restart_lsn` 取「当前的插入位置」（`GetXLogInsertRecPtr()`），然后 `LogStandbySnapshot` 打出一条记录并 `XLogFlush`，确保从这儿起的 WAL 与快照都能被解码用到。当这个槽被逻辑解码消费时，每确认一批变更就把 `confirmed_flush` 往前推（`LogicalSlotAdvanceAndCheckSnapState`），并重新计算两条下界：`ReplicationSlotsComputeRequiredLSN` 取所有槽中最老的 `restart_lsn` 设置 WAL 回收下界，`ReplicationSlotsComputeRequiredXmin` 取最老的 `effective_xmin`/`effective_catalog_xmin` 设置行版本下界。每当槽的位置变化、或槽被释放、或槽失效时，这两条下界都会重新汇总。

还有一个常见的操作是**创建物理槽**，它比逻辑槽少几步：`database` 设为 `InvalidOid`（这就是物理槽的判据），不指定 `plugin`，也不涉及 `catalog_xmin`；`restart_lsn` 由 `ReplicationSlotReserveWal` 取 `GetRedoRecPtr()`（主库上）；没有 `confirmed_flush`，位置由 `restart_lsn` 表示。删除槽（`pg_drop_replication_slot`）会释放它的占用、把共享数组里的那一项清空，并删除 `pg_replslot/<槽名>` 目录 —— 在这之后，它曾经阻挡的 WAL 回收与 vacuum 下界就被重新汇总（释放了保留）。

### 物理流复制如何推进槽

当物理 walsender 在发送 WAL 时，它先从槽的 `restart_lsn` 起开始发；下游备库反馈 `flush` 位置后，walsender 会更新槽的 `restart_lsn`（通过 `PhysicalConfirmReceivedLocation`，它把 `restart_lsn` 推到下游已落盘的位置），并把槽标为 dirty，让下一次保存能把新位置写进 `state` 文件。这一步很关键：槽的 `restart_lsn` 就是 WAL 回收的下界，它必须跟着下游的真实进度走，否则主库会保留过多不必要的 WAL（或者因为 AI 推送了错误位置而丢 WAL）。逻辑槽则由解码消费方在确认一批变更后推进 `confirmed_flush`，并同时更新 `restart_lsn`/`xmin` 等。

## 边界与常见误解


- **误解：复制槽会保存 WAL 或数据本身。** 不会。槽只是一个「保留声明 + 消费进度」，数据仍然在 WAL 文件里、在堆表里；槽的作用是让主库**不要删**这些资源。
- **误解：有槽就一定不会丢 WAL。** 槽的保留受 `max_slot_wal_keep_size`、idle 超时等上限约束。当上限被越过、所需 WAL 已经被移除时，`InvalidateObsoleteReplicationSlots` 会把槽标记为失效（`RS_INVAL_WAL_REMOVED` 等），失效的槽不再参与下界计算，也不再能被取用。
- **误解：复制槽存在系统目录里（像普通表那样）。** 不是，它保存在 `$PGDATA/pg_replslot` 下的文件里。源码给出的理由是槽必须能在备库上使用（支持级联），把状态放在文件系统才能达到这个目标；代价是它没有 SQL 层的事务可见性，需要自己用临时文件 + fsync + rename 保证崩溃安全。
- **误解：物理槽与逻辑槽结构一样、只是用法不同。** 逻辑槽还有 `confirmed_flush`、`plugin`、`catalog_xmin`、`two_phase` 等字段，并额外钉住目录的地平线。
- **误解：一个槽可以同时被多个进程使用。** 同一时刻只有一个持有者（`active_proc`）；其他尝试获取的进程要么在 `active_cv` 上等待，要么（`nowait`）直接得到 `OBJECT_IN_USE` 错误。
- **边界**：本页讲槽的对象生命周期、持久化、保留下界与失效。同步复制的 quorum 与确认（`syncrep.c`）、逻辑解码的核心解码过程（`logical.c`/`decode.c`）、事务变更的累积与排序（`reorderbuffer.c`）、物理流复制的发送接收（walsender/walreceiver）都是别的页。

## 关键取舍


**槽状态放文件系统而不是系统目录。** `slot.c` 顶部 NOTES 直接给出理由：槽必须在备库上也能用（支持级联），这条要求排除了存系统目录的做法。放弃的是 SQL 层可见性与事务性（不能靠 `CREATE TABLE` 之类保证原子创建），换来的是崩溃安全与备库可创建；代价是槽必须在崩溃恢复之前由 `StartupReplicationSlots` 手工从目录读回共享内存，且目录操作要自己处理 fsync 与 rename 的原子性。

**用 `dirty` 位做延迟落盘，而不是每次位置前进都 fsync。** `confirmed_flush` 每次前进都落盘会产生大量小 IO。放弃的是「崩溃后位置绝不回退」，换来吞吐；代价是崩溃后 `confirmed_flush` 可能退回，源码用两处补偿：`CheckPointReplicationSlots` 在关库时若逻辑槽的 `confirmed_flush` 已超过 `last_saved_confirmed_flush` 就强制置脏补写一次，`ReplicationSlotsComputeRequiredLSN` 对持久槽改用 `last_saved_restart_lsn` 作为 WAL 下界。真实退化路径的 caller 就是 `CheckPointReplicationSlots`（`src/backend/replication/slot.c`）。

**持久槽的 WAL 下界取 `min(restart_lsn, last_saved_restart_lsn)`，而不是只取 `restart_lsn`。** `ReplicationSlotsComputeRequiredLSN` 对 `RS_PERSISTENT` 槽额外检查：若 `last_saved_restart_lsn` 有效且小于 `restart_lsn`，就用更早的那个。放弃的是 WAL 保留量（多留一段），换来崩溃后重启时不会发现需要的段已被回收；替代方案（只用 `restart_lsn`）会让持久槽在崩溃后指向一段并不存在的 WAL。非持久槽不做这个修正，因为它们本来就活不过崩溃。

**槽位耗尽时硬失败，而不是自动驱逐最老的槽。** `ReplicationSlotCreate` 在数组全满时报错并提示调大 `max_replication_slots`。放弃的是「自动回收闲置槽」的便利，换来不会在管理员不知情时丢掉某个消费方的进度锚点；替代方案需要额外的引用计数与淘汰策略，而槽没有可靠的使用计数可用。

**推进接口对逻辑槽和物理槽采用不同的下限语义。** `pg_replication_slot_advance` 里逻辑槽用 `confirmed_flush`、物理槽用 `restart_lsn` 作下限。放弃的是「两者统一用同一个 LSN」的简洁，换来符合两者的实际数据可用性边界：物理槽更早的位置会被检查点直接删掉，逻辑槽更早的位置已经被解码消费掉。

- **源码事实：槽状态放文件系统而不是系统目录。** `slot.c` 顶部注释给出的理由是槽必须在备库上也能用（支持级联），这排除了存系统目录的做法。**架构推论：**放弃了 SQL 层的可见性与事务性（不能靠 `CREATE TABLE` 之类保证原子创建），换来崩溃安全与备库可创建；代价是槽必须在崩溃恢复之前由 `StartupReplicationSlots` 手工从目录读回共享内存，且目录操作要自己处理 fsync 与 rename 的原子性。
- **源码事实：保留策略用「汇总出两条全局下界」而不是逐资源标记。** **架构推论：**内存与计算开销低，任何槽变化只需重算下界；代价是「失效」必须被正确处理，否则一个永远不推进的槽会无限阻止 WAL 回收（所以才需要 `max_slot_wal_keep_size` 一类的上限来把槽标为失效）。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/slot.c` | `ReplicationSlotCreate` | 校验槽名与 failover 组合，在共享内存数组中查重名并占位，初始化持久态与运行态字段，通过 `CreateSlotOnDisk` 落盘后置 `in_use`/`active_proc` 并把槽归属当前 backend |
| `src/backend/replication/slot.c` | `ReplicationSlotSave` | 把当前持有的槽序列化到 `pg_replslot/<槽名>`，是崩溃安全的入口；实际写入细节由 `SaveSlotToPath` 完成 |
| `src/backend/replication/slot.c` | `ReplicationSlotsComputeRequiredLSN` | 汇总所有有效槽最老的 `restart_lsn`（持久槽再与 `last_saved_restart_lsn` 取较早者），交给 `XLogSetReplicationSlotMinimumLSN` 作为 WAL 回收下界 |
| `src/backend/replication/slotfuncs.c` | `pg_replication_slot_advance` | SQL 侧的推进入口：夹紧目标 LSN、校验槽已预留 WAL 且目标不低于下限，按物理/逻辑分派实际推进，最后重算 xmin 与 LSN 下界 |

- `src/backend/replication/slot.c`：`ReplicationSlotCreate`、`ReplicationSlotAcquire`、`ReplicationSlotRelease`、`ReplicationSlotReserveWal`、`ReplicationSlotSave`、`SaveSlotToPath`、`ReplicationSlotsComputeRequiredLSN`、`ReplicationSlotsComputeRequiredXmin`、`InvalidateObsoleteReplicationSlots`、`StartupReplicationSlots`。
- `src/backend/replication/slotfuncs.c`：`pg_create_physical_replication_slot`、`pg_create_logical_replication_slot`、`pg_replication_slot_advance`、`pg_drop_replication_slot` 等 SQL 函数。
- `src/include/replication/slot.h`：`ReplicationSlot`、`ReplicationSlotPersistentData`、`SlotIsPhysical`/`SlotIsLogical` 等。
- `src/backend/replication/logical/logical.c`：`LogicalSlotAdvanceAndCheckSnapState` 等逻辑槽的推进与快照状态检查。

## 参考


- [PostgreSQL 文档：流复制槽](https://www.postgresql.org/docs/current/warm-standby.html#STREAMING-REPLICATION-SLOTS) —— 槽对 WAL 保留与 xmin 地平线的用户可见语义
- [PostgreSQL 文档：复制槽管理函数](https://www.postgresql.org/docs/current/functions-admin.html#FUNCTIONS-REPLICATION-SLOT-FUNCS) —— `pg_replication_slot_advance` 等 SQL 入口的调用契约
- [PostgreSQL 官方源码：slot.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/slot.c) —— 槽的共享内存布局、锁顺序与落盘实现

- [PostgreSQL 源码：slot.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/slot.c)
- [PostgreSQL 源码：slotfuncs.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/slotfuncs.c)
- [PostgreSQL 文档：复制槽](https://www.postgresql.org/docs/current/warm-standby.html#STREAMING-REPLICATION-SLOTS)

## 与主核 / AI 的关系


主核 `engine/db` 目前没有复制或消费方锚点概念：它的 `wal_truncate` 只按单一 `checkpoint_lsn` 截断日志，`engine/db` 中的 “slot” 指的是 slotted page 的页内槽位，与复制槽无关。但两者要解决的是同一类问题——「日志/旧版本能删到哪」。主核若将来出现多读者（只读副本、多模态索引副本、外部同步），复制槽的 `restart_lsn` + `confirmed_flush` 双锚点与「按读者取最小下界」的汇总方式，可以直接作为设计参照。

复制槽是 WAL「能不能删」与行版本「能不能 vacuum」的决策者之一：把数据库的保留策略从全局参数（`wal_keep_size`、`max_wal_size`）细化到「每个消费者各自的进度」。这个思想对任何「日志 + 多个消费者」的系统都适用：消费者需要声明自己的进度，系统据此决定资源何时可回收；同时也要有「消费太慢时的兜底」避免资源被无限保留。对自研内核的启发是：把保留与回收解耦 —— 保留用「汇总结算」得到下界，回收只需比较下界；而持久化消费者进度时要考虑崩溃一致性。

