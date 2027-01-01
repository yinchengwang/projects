---
project: postgres
feature: wal-recovery-and-restore
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlogrecovery.c
    symbols: [PerformWalRecovery, InitWalRecovery]
  - path: src/backend/access/transam/xlogutils.c
    symbols: [XLogReadBufferForRedo]
  - path: src/backend/access/transam/xlogarchive.c
    symbols: [RestoreArchivedFile]
  - path: src/backend/access/transam/timeline.c
    symbols: [readTimeLineHistory]
---

# WAL 恢复与归档取回

<figure class="wiki-viz" data-viz="postgres-b03-wal-recovery-and-restore" data-kind="flow-chart" data-title="WAL 恢复与归档取回：重放循环、来源状态机与时间线"></figure>

## 一句话职责


启动恢复协调器依据检查点定位需要重放的 WAL，按可用来源取得记录并调用资源管理器 redo，使数据页状态追到恢复目标。

恢复这层只负责「让磁盘上的数据被动地追上 WAL」：它不决定记录的内容（由各资源管理器定义），也不决定什么时候该做 checkpoint（由 b02 的流程决定），只负责定起点、取数、按序重放、并把重放进度公布出去。

## 先讲个场景


服务器突然断电。重启时控制文件里记着上一次完成的 checkpoint：重放起点 `redo`、当时的下一个事务号、时间线、以及一堆全局计数器。启动进程从那个 LSN 开始，一条条读 WAL 记录，交给各个资源管理器的重做回调，直到 WAL 的末尾。这些记录里既有「把这一页改成某个样子」的普通数据修改，也有「建一个文件」「提交一个事务」「换一个时间线」之类的特殊记录。重放完之后，数据库就可以接受连接了。
这听起来像是一个简单的「从头读文件」循环，实际上有几处复杂得多的地方。第一，起点不一定是控制文件给的那个：从备份恢复时，目录里会有一份 `backup_label`，它指明的 checkpoint 才是正确的起点，此时控制文件可能是备份那一刻的状态。第二，要读的目的地不只在本地：WAL 可能在归档目录里（通过恢复命令取回），也可能还根本不在本机 —— 热备模式下要等主库的 walreceiver 把流送过来。第三，「读哪一段」还取决于时间线：主库做过提升之后会开出一条新的时间线，它的历史文件说明「从哪个 LSN 起，老的时间线不再有效」。
这一页讲启动进程这一侧的恢复：怎么定起点、主循环怎么转、一条记录怎么交给资源管理器重做、redo 回调怎么通过辅助函数拿到页、以及取 WAL 的那个带重试的来源状态机。怎么解码一条记录的通用接口在 b04，热备会话与恢复冲突的取消在 b05，checkpoint 是怎么产生的在 b02。

## 数据结构长什么样


### 共享的恢复进度：`XLogRecoveryCtl`

恢复期间的进度放在共享内存里，由一个 `info_lck` 自旋锁保护。关键字段是三个位置：`lastReplayedReadRecPtr`（最后重放的那条记录的起点）、`lastReplayedEndRecPtr`（它的末端）、`lastReplayedTLI`（它属于哪条时间线）。另有 `replayEndRecPtr` 与 `replayEndTLI`，这是对外承诺「已经重放到这里」的副本，等待恢复位置的人读的就是它们。此外还有 `recoveryLastXTime`（最后一条提交记录的时间）、`currentChunkStartTime`（当前进度块的开始时间，用于限速输出进度）、`recoveryPauseState`（热备会话是否请求暂停）。

这个结构的初始化有一个容易忽略的细节：主循环一开始并不把这几个位置设成「零」，而是设成「刚好在 redo 之前」。若 `RedoStartLSN < CheckPointLoc`，把 `lastReplayedEndRecPtr` 设为 `RedoStartLSN`；否则设为那条 checkpoint 记录的末端。这样从第一轮开始，「已经重放到的位置」的语义就是连续、单调的。

### `XLogReaderState` 与 `XLogPageReadPrivate`

读取器是一个由 `XLogReaderAllocate` 创建的结构，它不关心字节从哪里来 —— 取页的动作被抽成一个回调 `page_read`，在恢复里指向 `XLogPageRead`。回调的参数之一是一个私有的 `XLogPageReadPrivate`，里面记着「现在正从哪个来源读、读的是哪个文件描述符」。把「读一页」抽象成一个函数指针，使得同一套解码逻辑既能用于 startup，也能用于其他需要读 WAL 的后端（如逻辑解码、归档检查）。

恢复还额外建了一个预取器 `xlogprefetcher`：它提前把后面的段打开并读进来，避免重放被磁盘等待一次次打断。另有 `replay_image_masked` 与 `primary_image_masked` 两块整页大小的缓冲，只在校验镜像时暂用。

### 时间线历史条目

`TimeLineHistoryEntry` 只有三个字段：`tli`（时间线号）、`begin`（这条时间线的起始 LSN）、`end`（它的终点，即切换点；对最末一条为无效值）。`readTimeLineHistory` 返回一个按「目标在前、祖先在后」的顺序排好的链表。恢复在判断「某个 LSN 属于哪条时间线」「能否从这条时间线继续读」时，查的就是这个链。

### 恢复相关的重要全局量

`RedoStartLSN`、`RedoStartTLI`、`CheckPointLoc`、`CheckPointTLI`、`recoveryTargetTLI` 是 `InitWalRecovery` 定下来的五个位置量；`ArchiveRecoveryRequested`、`StandbyModeRequested`、`StandbyMode`、`InArchiveRecovery` 是模式标志；`recoveryTarget`、`recoveryTargetTLI`、`recoveryTargetAction` 是用户配置的停止点与到达后的动作。

### 恢复里的几个模式标志

\ArchiveRecoveryRequested\ 表示「这次不只是崩溃恢复，可能要读归档」；它在发现 ecovery.signal\ 或 \standby.signal\ 时被置上。\StandbyModeRequested\ 表示配置要求进入热备；\StandbyMode\ 是实际是否在热备中（提升请求会把它关掉）。\InArchiveRecovery\ 表示此刻确实在走归档恢复路径。这些标志并不等价：一个恢复本来可以是崩溃恢复，中途因归档配置而转成归档恢复；也可能以热备开始，在提升时退出。取数状态机里的分支几乎全部由它们决定。

### 关于读取器的回调约定

\page_read\ 的返回值有四种：读到、再试、等待、失败。读一页时如果发现这一页的页头无效（典型情形是段被回收后重写了），在非热备下这就算读失败、恢复结束；在热备下则要重试，但重试前会先验证页头，避免对同一页无限重试。这段逻辑写在 \XLogPageRead\ 的尾部 —— 它是恢复与「来源状态机」之间的唯一接口。

## 机制是什么



启动阶段先从控制文件和可选 backup label 确认 checkpoint、redo 起点、目标 timeline 与恢复模式，再由 `PerformWalRecovery` 按顺序读取 WAL、判断恢复目标并应用记录。恢复读取不是一个单纯本地文件循环：归档模式可从 archive 取回段，standby 还可经 walreceiver 取流；timeline history 用来判断不同时间线间的有效区间和切换合法性。

本页负责 startup redo、redo buffer 辅助、archive restore 与 timeline，不讲正常运行期间 WAL 插入、buffer 写出或 checkpoint 编排；通用 record 解码接口见 b04，热备查询与恢复冲突取消见 b05。`XLogReadBufferForRedo` 是 redo handler 使用的页访问帮助函数，不自行决定资源管理器操作语义。

启动恢复的骨架可以概括成三步：`InitWalRecovery` 定下「从哪读、读到哪、在读什么模式」，`PerformWalRecovery` 转主循环，`FinishWalRecovery` 做收尾（一致性检查、清理、准备进入正常写入）。主循环每一步的次序是固定的：处理中断与暂停请求 → 检查是否已在记录之前到达目标 → 可选延迟 → 应用这条记录 → 唤醒等待者 → 检查是否在记录之后到达目标 → 读下一条。把手上的数据从哪来抽象成「来源状态机」之后，同一套重放逻辑才能同时服务崩溃恢复、归档恢复与热备流复制。

为什么恢复不能只是「把记录一条条照做一遍」？因为崩溃可能发生在任何一条指令中间。数据页可能只写了一半；一条记录可能只写进 WAL 一半；控制文件也可能指向一个尚未完成的 checkpoint。恢复必须能从这几种残缺状态里判断出「哪些可以信、哪些要重做」。它依赖的正是前几页讲的那些构造：每条记录有总长与校验和，写坏的记录读出来就能发现；每个页有 LSN，比记录旧的页才需要改；需要整页镜像的块直接拿镜像覆盖，不依赖页上原有内容。于是重放天然是幂等的，中途再崩一次，从头再来一遍结果也一样。

## 怎么实现的



1. `InitWalRecovery` 在 `StartupXLOG` 已读控制文件后检查 signal 文件、恢复参数和 backup label，设置目标 TLI / REDO 位置；初始化 `XLogReaderState` 与 prefetcher，并保留是否来自 archive、standby 的启动状态。
2. `PerformWalRecovery` 从 REDO 位置开始取第一条记录；若 redo 指针指向 checkpoint 前的 `XLOG_CHECKPOINT_REDO`，先验证类型。主循环处理恢复目标、暂停/延迟和中断，然后把记录交给 `ApplyWalRecord`。
3. 每条记录先推进 nextXid，并在 checkpoint/end-of-recovery 记录时核验 timeline 切换；恢复控制共享状态更新后，特殊 XLOG 逻辑与该记录的资源管理器 `rm_redo` 回调依序运行。回放成功才更新 last replayed LSN，供恢复位置等待者观察。
4. redo handler 按 WAL 块引用调用 `XLogReadBufferForRedo`。其扩展路径核对 `WILL_INIT` 与零页模式；若 FPI 标为需应用，则恢复页图像、设页面 LSN 并标脏；否则拿 buffer 锁，依据当前 page LSN 返回 `BLK_DONE`、`BLK_NEEDS_REDO` 或页不存在结果。
5. 获取 WAL 时，startup 的 page-read callback 进入 `WaitForWALToBecomeAvailable` 状态机：archive/pg_wal、standby stream 及失败后的 timeline 重扫和退避重试；不在 standby 的本地/归档检索失败可表示 WAL 尾端。归档恢复经 `RestoreArchivedFile` 用临时文件名调用 restore command，校验文件存在和预期段大小后才作为候选；归档成功优先于本地同名段，避免备份目录里的旧段覆盖归档正确版本。
6. 对非初始 timeline，`readTimeLineHistory` 解析历史文件中的父 timeline 和 switch LSN，验证 ID 递增、目标 timeline 高于父链；timeline 切换处要求记录及读取区间符合 history。archive 拿到的 history 文件会保留到 `pg_wal` 供后续查询。

把「谁做什么」再拆细一点：\InitWalRecovery\ 里的 eadRecoverySignalFile\ 与 \alidateRecoveryParameters\ 决定模式与参数，ead_backup_label\ 决定是否以备份标签为准，\ReadCheckpointRecord\ 把 checkpoint 记录读出来并校验它是两种 checkpoint 之一。若没有备份标签，则以 \ControlFile->checkPoint\ 为记录位置，从 \checkPointCopy\ 取结构。有备份标签而记录读不到时会有提示：要么去建恢复信号文件，要么去掉那个标签 —— 它明确指出「在从备份恢复时删掉 backup_label 会导致集群损坏」。

主循环里「停在哪里」由三个函数共同决定：ecoveryStopsBefore\ 在应用记录**之前**判断这次是否要在它之前停下（用于按 LSN 精确停止）；ecoveryStopsAfter\ 在应用**之后**判断是否达到目标（按时间、事务号的目标可能落在这条记录上）；ecoveryApplyDelay\ 则用于按时间回放时把记录按原时间推迟。到达目标之后，若还没达到「一致点」，直接 FATAL：不能停在数据库自身还不一致的地方。

恢复结束后的收尾在 \FinishWalRecovery\：做一致性检查、清掉备份标签与临时文件、把控制文件更新到当前状态、决定新的时间线号，并让 WAL 从该位置开始可写。若到达目标后配置为暂停或关机，它还会按对应的动作退出。

还有一个容易忽略的约束：重放阶段不允许写新的 WAL。启动进程在读记录时只读不写；只有当恢复结束、进入正常模式之后，`LocalXLogInsertAllowed` 才会被打开（恢复结束 checkpoint 是个例外，它临时打开以写下那条记录）。这样保证「恢复过程中产生的任何变化都能从 WAL 里再次推导出来」，不会出现一边重放一边产生新记录、重放位置与写入位置互相追赶的混乱。

再补一点关于「一致点」的说明。恢复在重放期间会不断检查是否已经达到了一个「数据库自身可以对外服务」的状态（例如所有需要的数据文件与事务状态都已与 WAL 对齐）。在此之前，数据库只能做重放，不能接受连接；达到之后，热备模式就可以开始回答只读查询。这也是为什么「恢复目标不能早于一致点」那条报错是硬性的：停在一个还不一致的位置，数据库根本起不来。

## 一次操作里数据怎么变


### 从 checkpoint 记录开始

`InitWalRecovery` 读完 checkpoint 记录后拿到一个 `CheckPoint` 结构与「这条记录是 shutdown checkpoint 吗」的判断。`PerformWalRecovery` 的开头就把共享进度摆好。接下来要找「逻辑上紧跟 checkpoint 的那条记录」：如果 `RedoStartLSN < CheckPointLoc`（在线 checkpoint 的情形），这个位置离 checkpoint 记录还很远，就 `XLogPrefetcherBeginRead(xlogprefetcher, RedoStartLSN)` 然后读第一条，并断言它是 `XLOG_CHECKPOINT_REDO`；如果不是，FATAL。否则（关机检查点）把读取器推进到 checkpoint 记录的下一条，作为第一条。

### 主循环的一轮

`ProcessStartupProcInterrupts()` 处理启动进程的信号；若 `recoveryPauseState` 不是「未暂停」就进 `recoveryPausesHere(false)` 睡下；`recoveryStopsBefore` 判断「记录之前」是否已经到达目标（按 LSN、时间、事务号）。若配置了延迟应用，`recoveryApplyDelay` 会等一会儿（并且再检查一次暂停请求 —— 源码注释说用户在延迟期间很可能就是想暂停）。然后 `ApplyWalRecord(xlogreader, record, &replayTLI)`。之后 `WaitLSNWakeup` 通知三类等待者（重放、写、刷）。最后 `recoveryStopsAfter` 判断「记录之后」是否到达目标，然后 `ReadRecord` 取下一轮。

### 一条记录被应用时的变化

`ApplyWalRecord` 首先 `AdvanceNextFullTransactionIdPastXid(record->xl_xid)` —— 恢复时没有事务在分配事务号，下一个事务号必须靠重放推进，且必须越过任何看到的 xid。然后检查这条记录是否会引起时间线切换（`XLOG_CHECKPOINT_SHUTDOWN`、`XLOG_END_OF_RECOVERY` 等）：若是，先算出新的 `replayTLI`，并把 `replayEndTLI` 之类的状态改好。接着装上错误上下文，调用资源管理器表里的 `rm_redo`。回调里通过 `XLogReadBufferForRedo` 拿页，修改之后通常要把页 LSN 设为记录的末端 LSN 并标脏。全部成功后更新三个 `lastReplayed*` 字段；如果 `replayEndRecPtr` 因此前进了，就唤醒等待的进程。

### 一条记录在页上的分流

`XLogReadBufferForRedo` 只做两件事：决定「要不要叫资源管理器来改」，以及「把那张缓冲页带锁交出去」。具体是：若这一块有「可应用的整页镜像」，就用 `RBM_ZERO_AND_LOCK` 读到或扩展出一张零页，调 `RestoreBlockImage` 把镜像展开进去，非新页则设页 LSN 为记录 LSN，标脏，返回 `BLK_RESTORED`。否则按普通模式读页，加上排他锁；如果 `lsn <= PageGetLSN(page)`，说明这页已经比这条记录新，返回 `BLK_DONE`；否则返回 `BLK_NEEDS_REDO` 让回调执行；页根本不存在则返回 `BLK_NOTFOUND`。

### 取不到 WAL 时

`XLogPageRead` 调 `WaitForWALToBecomeAvailable`。一旦当前来源失败，状态机就前进到下一个来源：归档 → 本地 pg_wal → （若 standby）流 → 重扫时间线 → 睡 `wal_retrieve_retry_interval` 毫秒后回到开头。从流退回归档/本地之前，要确保 walreceiver 已经停掉，否则它可能覆盖刚取回的段。非 standby 模式下，归档与本地都失败就意味着「到了 WAL 的末尾」，返回失败，主循环便结束。

## 边界与常见误解


- 以为恢复的起点总是控制文件里的 `checkPoint`：有 `backup_label` 时以它指明的 checkpoint 为准，此时控制文件只用来取系统标识等少量信息。
- 以为在线 checkpoint 的 redo 点就是那条 checkpoint 记录的位置：它指向更早的一条 `XLOG_CHECKPOINT_REDO` 记录，恢复代码会校验这个位置上的记录类型。
- 以为恢复时 `nextXid` 是从控制文件里原样读出来的：主循环中每一条记录的 xid 都会推动它向前（`AdvanceNextFullTransactionIdPastXid`）。
- 以为归档恢复必须先有本地段：`restore_command` 会把段取回到一个固定的临时文件名，成功后再改名为正式名；本地同名段可能是旧的、不完整的。
- 以为归档取回失败就直接回到本地：状态机在 standby 模式下会继续尝试流与重扫时间线，并按配置的间隔重试；非 standby 模式则意味着 WAL 末尾。
- 以为时间线历史文件缺失就报错：`readTimeLineHistory` 对「文件不存在」返回只含自身的单元素链表，假定没有父链；文件存在但格式错才会 FATAL。
- 以为整页镜像只是省掉重放：它同时修复「崩溃时写了一半的页」—— 带镜像的块直接恢复镜像并返回 `BLK_RESTORED`，不再执行资源管理器的重做逻辑。
- 以为 redo 回调可以直接读写缓冲页：它必须经过 `XLogReadBufferForRedo` 拿到结论与带锁的页，否则会撞上页 LSN 已经更新的情况。
- 以为恢复能停在任何位置：停止点必须晚于「达到一致」的位置，否则 FATAL（`requested recovery stop point is before consistent recovery point`）。

## 关键取舍


- **按来源状态机取数而不是把恢复耦合到单一介质（源码事实）**：同一恢复读取面可依次查 archive、本地 WAL 或 standby stream；代价是需要处理来源失败、重试、promotion 及 timeline 变动。若只读本地文件，归档恢复和 standby 无法复用统一 redo 循环。
- **归档优先并写临时名（源码事实）**：`RestoreArchivedFile` 不直接覆盖本地 WAL；只有成功后再通过 `KeepFileRestoredFromArchive` 安装，保留失败时回退到本地剩余 WAL 的机会。若先覆盖，restore command 取回错误/不完整段可能破坏仅有可用副本。
- **FPI 与 page-LSN 检查分流（源码事实）**：有效 `BKPIMAGE_APPLY` 标志时恢复经过 CRC 校验的 image，保护 crash 中部分写入的磁盘页；无 FPI 时只在 record LSN 高于页 LSN时请求 rmgr redo。前者会增加 WAL 体量，后者依赖页状态可信及各 redo handler 正确维护 LSN。
- **timeline 文件缺失时假定无父链（源码事实）**：`readTimeLineHistory` 对 ENOENT 返回仅含目标 TLI 的列表；已有文件则严格解析格式和顺序。缺失时可支持没有 history 文件的初始时间线，但错误缺失可能限制识别父 timeline 的能力；不能把此 fallback 写成任意分叉都可安全跟随。

- **按来源状态机取数而不是把恢复耦合到单一介质（源码事实）**：同一恢复读取面可依次查 archive、本地 WAL 或 standby stream；代价是需要处理来源失败、重试、promotion 及 timeline 变动。若只读本地文件，归档恢复和 standby 无法复用统一 redo 循环。
- **归档优先并写临时名（源码事实）**：`RestoreArchivedFile` 不直接覆盖本地 WAL；只有成功后再通过 `KeepFileRestoredFromArchive` 安装，保留失败时回退到本地剩余 WAL 的机会。若先覆盖，restore command 取回错误/不完整段可能破坏仅有可用副本。
- **FPI 与 page-LSN 检查分流（源码事实）**：有效 `BKPIMAGE_APPLY` 标志时恢复经过 CRC 校验的 image，保护 crash 中部分写入的磁盘页；无 FPI 时只在 record LSN 高于页 LSN时请求 rmgr redo。前者会增加 WAL 体量，后者依赖页状态可信及各 redo handler 正确维护 LSN。
- **timeline 文件缺失时假定无父链（源码事实）**：`readTimeLineHistory` 对 ENOENT 返回仅含目标 TLI 的列表；已有文件则严格解析格式和顺序。缺失时可支持没有回切历史的简单部署，代价是对损坏或丢失的历史文件不能察觉。
- **非 standby 读不到即结束，standby 则继续等**：同一条取数路径靠模式标志决定「失败」意味着 WAL 末尾还是「再等等」。代价是多了一层重试与退避逻辑。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlogrecovery.c` | `InitWalRecovery` | 解析启动恢复输入并建立 reader/prefetcher 及恢复起点 |
| `src/backend/access/transam/xlogrecovery.c` | `PerformWalRecovery` | 驱动按序记录重放、恢复目标判定与进度状态维护 |
| `src/backend/access/transam/xlogutils.c` | `XLogReadBufferForRedo` | 将记录块引用转换为 redo handler 可用的 buffer 与 redo action |
| `src/backend/access/transam/xlogarchive.c` | `RestoreArchivedFile` | 调用外部恢复命令取归档段并检查可用性/大小 |
| `src/backend/access/transam/timeline.c` | `readTimeLineHistory` | 读取并验证时间线父链和切换点 |

| \src/backend/access/transam/xlogutils.c\ | \XLogReadBufferForRedo\ | redo 回调取页的辅助函数 |
| \src/backend/access/transam/xlogarchive.c\ | \RestoreArchivedFile\ | 用恢复命令取回归档段到临时文件 |
| \src/backend/access/transam/timeline.c\ | eadTimeLineHistory\ | 解析时间线历史为祖先链 |

## 与主核 / AI 的关系


暂无直接对应。恢复时先定位持久化日志边界再重放的通用思想可作参照；不能推断主核采用 PostgreSQL 的 timeline、归档命令或页面重做协议。

恢复的核心约束是**幂等**：同一段 WAL 重放两次，结果必须与重放一次相同。正因为页上带着 LSN、整页镜像带着校验和、事务号的推进只向前，恢复才敢在读不到下一段时等一等、在来源失败时退到另一个来源、以及在中途被中断后重头再来。对任何需要「日志重放」的系统，幂等性都是第一设计目标。

## 参考


- [PostgreSQL 文档：连续归档与时间点恢复](https://www.postgresql.org/docs/current/continuous-archiving.html) —— 支撑基础备份、归档 WAL 与恢复目标关系。
- [PostgreSQL 官方源码：xlogrecovery.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogrecovery.c) —— 支撑启动 redo 和恢复来源状态机。
- [PostgreSQL 官方源码：timeline.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/timeline.c) —— 支撑时间线历史文件解析和 fork 点语义。

- [PostgreSQL 官方文档：恢复配置与归档恢复](https://www.postgresql.org/docs/current/runtime-config-wal.html)
- [PostgreSQL 官方文档：连续归档与时间点恢复](https://www.postgresql.org/docs/current/continuous-archiving.html)
- [PostgreSQL 源码：xlogrecovery.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogrecovery.c)
- [PostgreSQL 源码：timeline.c](https://github.com/postgres/postgres/blob/master/src/access/transam/timeline.c)

