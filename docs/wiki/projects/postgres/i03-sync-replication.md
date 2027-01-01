---
project: postgres
feature: sync-replication
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/syncrep.c
    symbols: [SyncRepWaitForLSN, SyncRepReleaseWaiters, SyncRepGetSyncRecPtr]
---

# 同步复制

<figure class="wiki-viz" data-viz="postgres-i03-sync-replication" data-kind="flow-chart" data-title="同步复制"></figure>

## 一句话职责


同步复制在主库侧决定哪几个备库算作同步副本，并把等待提交的 backend 按 LSN 排进队列，直到备库回报的确认位置越过它们的提交点才放行。

讲同步复制在主库侧的实现：等待档位与三条 SyncRep 队列、提交路径的入队与睡眠、按 priority/quorum 计算确认位置、推进水位与带内存屏障的唤醒。

## 先讲个场景



一条 `COMMIT` 返回给客户端，意味着什么？默认（异步复制）下，它意味着主库已经把事务的 WAL 记录写到了自己的磁盘上 —— 但如果此时主库断电、且备库还没来得及收到这条 WAL，那么重启后这个事务就消失了：客户端以为提交成功，数据却没了。**同步复制**（synchronous replication）就是为了避免这种情况：主库在提交时等待选定的备库确认已经收到（更严格地：落盘或已重放）这条 WAL，然后才对客户端说「提交成功」。

同步复制有两个可调的旋钮。`synchronous_standby_names` 决定哪些备库算「同步副本」、需要等几个，以及用优先（priority）还是法定人数（quorum）的方式；`synchronous_commit` 决定等到哪一级：`remote_write`（备库收到写入）、`remote_flush`（备库 fsync 到盘）、`remote_apply`（备库已重放，可用于读一致性）。

`syncrep.c` 的设计前提写在文件头注释里：**同步复制的全部逻辑都在主库**，备库完全不知道主库对它有持久性要求。于是备库只需像往常一样定期回报自己的 write/flush/apply 位置；主库的 walsender 收到反馈后算出「选定副本里已经确认到哪儿了」，唤醒在等待的提交。本页讲的就是这条链路：等待档位与队列、入队与睡眠、确认位置的计算（priority 与 quorum 两种算法）、唤醒与内存屏障。通用的「等某个 LSN」机制（`xlogwait.c`）、把 WAL 发给备库的 walsender、以及复制槽的 WAL 保留，都是别的页。

## 数据结构长什么样




### 配置：`SyncRepConfigData` 与 `SyncRepWaitMode`

`synchronous_standby_names` 解析后得到一个 `SyncRepConfigData`：`config_size`、`num_sync`（要等的同步副本数）、`syncrep_method`（`SYNC_REP_PRIORITY` 或 `SYNC_REP_QUORUM`）、`nmembers`、以及柔性数组 `member_names[]`（成员名字，匹配备库的 `application_name`）。`synchronous_commit` 则是枚举：`synchronous_commit` 的取值映射到内部的 `SyncRepWaitMode`（`SYNC_REP_NO_WAIT`、`SYNC_REP_WAIT_WRITE`、`SYNC_REP_WAIT_FLUSH`、`SYNC_REP_WAIT_APPLY`）。这个 `SyncRepWaitMode` 是每个等待者入队时带的参数（同一时刻不同的提交可能等不同档位）。

### 共享队列：`WalSndCtl->SyncRepQueue[]` 与 `lsn[]`

全局共享内存结构 `WalSndCtl` 里有三个等待队列（按档位）：`SyncRepQueue[SYNC_REP_WAIT_WRITE]`、`[WAIT_FLUSH]`、`[WAIT_APPLY]`，每个是 `dlist_head`（双向链表头）。另有一个数组 `lsn[]`（同样是按档位）记录各档位「已确认到的位置」（水位）。每个等待者不会单独分配队列节点，而是用自己的 `PGPROC` 里的 `syncRepLinks`（所以 `PGPROC` 里包含队列节点的字段）以及 `waitLSN`、`syncRepState` 字段。`SyncRepLock` 是保护这些队列与水位以及 `WalSnd` 中同步候选信息的 LWLock。另有 `WalSndCtl->sync_standbys_status`（一组位标志：`SYNC_STANDBY_INIT`、`SYNC_STANDBY_DEFINED`），让提交路径能无锁地先判断「有没有同步备库」。

### `WalSnd` 里的同步相关字段

每个 walsender 的 `WalSnd` 结构里有 `sync_standby_priority`（它在 `synchronous_standby_names` 里的优先级，0 表示不是候选）、`pid`、`state`（`WALSNDSTATE_STREAMING`/`STOPPING` 等），以及 `write`/`flush`/`apply` 位置（下游反馈的）。`SyncRepReleaseWaiters` 就是遍历 `WalSndCtl->walsnds[]` 里的这些信息来算确认位置的。

### `PGPROC` 里的等待字段

等待同步复制的后端，其实只是其 `PGPROC` 上挂了几个字段：`waitLSN`（本次要等的 WAL 位置）、`syncRepState`（`SYNC_REP_NOT_WAITING` / `SYNC_REP_WAITING` / `SYNC_REP_WAIT_COMPLETE`）、`syncRepLinks`（把自己挂进 `SyncRepQueue[mode]` 的双向链表节点）。没有一个单独的「等待者对象」需要分配：队列直接由这些 `PGPROC` 串起来。等待者在 `pg_stat_activity` 里会带一个与同步复制相关的等待事件描述。`WalSndCtl->walsnds[]` 里是各 walsender 的 `WalSnd`：它们记录 `pid`、`state`、`write`/`flush`/`apply`（下游反馈）、`sync_standby_priority`（0 表示不做同步候选）。

### `SyncRepLock` 与无锁快路径

`SyncRepLock` 是一个 LWLock，保护 `SyncRepQueue[]`、`lsn[]`、候选备库的信息以及同步备库状态标志。为了不在每次提交时都去取锁，代码允许提交路径先**无锁**读 `WalSndCtl->sync_standbys_status`（它是原子读的位标志）：如果 `SYNC_STANDBY_INIT` 已置且 `SYNC_STANDBY_DEFINED` 未置，说明「状态已初始化且没有配置同步备库」，于是一次异步提交连 `SyncRepLock` 都不会碰。这个位标志在配置变化时更新，是快路径与配置解析之间的缓存。

### 三种确认位置怎么来的

每个 walsender 的 `WalSnd` 里存着三类位置：`write`（备库已写进文件缓冲）、`flush`（备库已 fsync 落盘）、`apply`（备库已重放）。它们来自备库反馈的 standby status update 消息（write/flush/apply 三个 LSN），在 `ProcessStandbyReplyMessage` 里写进 `WalSnd`，也写进 `pg_stat_replication`。等待者按自己的档位（`SyncRepWaitMode`）去对应的 `SyncRepQueue[mode]` 里排：等 write 的看 `lsn[WAIT_WRITE]`，等 flush 的看 `lsn[WAIT_FLUSH]`，等 apply 的看 `lsn[WAIT_APPLY]`。三类位置一般逐级递减（apply ≤ flush ≤ write），所以同一时刻一个「等 apply」的提交比「等 flush」的提交要晚被唤醒。`SyncRepGetSyncRecPtr` 正是为每个档位分别调用计算函数，得到三个新的候选确认位置。

## 机制是什么



`syncrep.c` 头部注释写明了整体设计意图：同步复制的全部逻辑都在主库执行，备库完全不知道主库事务的持久性要求，因此 standby 侧不需要传输任何 per-transaction 状态信息，代码与带宽都更省。主库靠备库定期回报的 write / flush / apply 三个位置判断「已经复制到哪儿了」。

策略由两个 GUC 决定。`synchronous_standby_names` 被解析成扁平的 `SyncRepConfigData`（`config_size`、`num_sync` 需要等几个同步副本、`syncrep_method` 是 `SYNC_REP_PRIORITY` 还是 `SYNC_REP_QUORUM`、`nmembers` 与 `member_names[]`）；`synchronous_commit` 则被映射成内部等待档位 `SyncRepWaitMode`：`SYNCHRONOUS_COMMIT_OFF`/`LOCAL_FLUSH` 对应 `SYNC_REP_NO_WAIT`，`REMOTE_WRITE`/`REMOTE_FLUSH`/`REMOTE_APPLY` 对应 `SYNC_REP_WAIT_WRITE`/`SYNC_REP_WAIT_FLUSH`/`SYNC_REP_WAIT_APPLY`。

等待队列按档位分成三条，挂在 `WalSndCtl->SyncRepQueue[mode]` 上，每条队列是一个按 `waitLSN` 升序排列的双向链表，节点直接是等待者自己的 `PGPROC`（`MyProc->syncRepLinks`）。同一档位下，队列头位置由 `WalSndCtl->lsn[mode]` 记录，表示该档位已经确认到的位置。

本页只讲**复制侧的确认与 quorum 策略**：谁算同步副本、需要等几个、确认位置怎么算、等待者怎么排队与被唤醒。它不负责通用的 LSN 等待器（`xlogwait.c` 那套按 LSN 排序的 waiter heap 与 latch 唤醒，属于 WAL 进度等待机制），也不负责把 WAL 发给备库（`walsender.c` 的发送与反馈回路），更不负责复制槽对 WAL 的保留（`slot.c`）。

同步复制要回答三个问题：**谁算数**（`synchronous_standby_names` 指定的备库，按 `application_name` 匹配）、**要等几个、怎么算才算数**（`num_sync` 以及 priority / quorum 两种算法）、**等到哪一级**（`synchronous_commit` 映射的 `SyncRepWaitMode`）。这三个问题决定了「确认位置」的计算方式：把各候选备库反馈的 write/flush/apply 位置，按选择的算法得到一个「已确认 LSN」，再拿它去和等待者的 `waitLSN` 比较。注意等待队列是**按档位分三条**的 —— 等 write 的提交与等 flush 的提交不在同一条队列里，因为它们的确认位置不同（write 位置往往领先于 flush 位置）。主库只维护这些位置与队列，备库不参与决策，也不需要知道谁是同步的。

同步复制要回答三个问题：**谁算数**（`synchronous_standby_names` 指定的备库，按 `application_name` 匹配）、**要等几个、怎么算才算数**（`num_sync` 以及 priority / quorum 两种算法）、**等到哪一级**（`synchronous_commit` 映射的 `SyncRepWaitMode`）。这三个问题决定了「确认位置」的计算方式：把各候选备库反馈的 write/flush/apply 位置，按选择的算法得到一个「已确认 LSN」，再拿它去和等待者的 `waitLSN` 比较。注意等待队列是**按档位分三条**的 —— 等 write 的提交与等 flush 的提交不在同一条队列里，因为它们的确认位置不同（write 位置往往领先于 flush 位置）。主库只维护这些位置与队列，备库不参与决策，也不需要知道谁是同步的。

从代码结构看，这套机制分成「提交侧」与「确认侧」两条路径：提交侧（`SyncRepWaitForLSN`）负责判断要不要等、入队、睡眠和醒来后的收尾；确认侧（`SyncRepReleaseWaiters` 配合 `SyncRepGetSyncRecPtr`）负责收集候选、按算法算出新的确认位置、推进水位并唤醒。两边通过共享内存里的队列与水位以及 `SyncRepLock` 协作；快路径（无锁读状态标志、已确认就返回）让异步提交和「已经追上」的同步提交几乎没有额外开销。

## 怎么实现的


1. **提交路径的快速判定。** `SyncRepWaitForLSN` 由提交路径调用（`xact.c` 的 `CommitTransaction` 在 `wrote_xlog && markXidCommitted` 时以 `XactLastRecEnd` 调用它）。函数先无锁读 `WalSndCtl->sync_standbys_status`：若 `SYNC_STANDBY_INIT` 已置而 `SYNC_STANDBY_DEFINED` 未置，说明根本没有配置同步备库，直接返回不等待。这一步是为了避免每次提交都去取 `SyncRepLock`。
2. **确定等待档位。** commit 记录用 `SyncRepWaitMode` 原值；非 commit 记录被 `Min(SyncRepWaitMode, SYNC_REP_WAIT_FLUSH)` 夹到最高只等 flush，源码注释解释：只有 commit 记录才会带来 apply 反馈。
3. **入队。** 取得 `SyncRepLock` 独占后，再看 `WalSndCtl->lsn[mode]`：若目标 LSN 已经不超过这个已确认位置，说明无需等待，立即返回。若共享内存里的同步备库数据还没被 checkpointer 初始化（`SYNC_STANDBY_INIT` 未置），就退化为直接查 GUC `SyncStandbysDefined()`——GUC 为空则确定不用等；GUC 非空则必须等 checkpointer 更新状态，否则无法判断是否该等。通过检查后置 `MyProc->waitLSN = lsn`、`MyProc->syncRepState = SYNC_REP_WAITING`，调 `SyncRepQueueInsert(mode)` 按 LSN 升序插入（从队尾向前找，找到第一个 `proc->waitLSN < MyProc->waitLSN` 的节点插在它之后）。
4. **睡眠。** 之后是标准的 latch 循环：`ResetLatch(MyLatch)` → 查 `MyProc->syncRepState == SYNC_REP_WAIT_COMPLETE` → 处理 `ProcDiePending` 与 `QueryCancelPending` → `WaitLatch(MyLatch, WL_LATCH_SET | WL_POSTMASTER_DEATH, -1, WAIT_EVENT_SYNC_REP)`。postmaster 死亡时置 `ProcDiePending` 并终止等待。
5. **备库侧算确认位置。** `SyncRepReleaseWaiters` 由 walsender 调用（收到备库反馈的 `ProcessStandbyReply` 里，以及配置重载后 `WalSndHandleConfigReload` 里）。它先做快速排除：自己不是候选同步备库（`sync_standby_priority == 0`）、当前状态不是 `WALSNDSTATE_STREAMING`/`WALSNDSTATE_STOPPING`、或自己的 flush 位置无效，都直接返回。随后取 `SyncRepLock` 独占，调用 `SyncRepGetSyncRecPtr`。
6. **quorum 与 priority 两种算法。** `SyncRepGetSyncRecPtr` 先用 `SyncRepGetCandidateStandbys` 收集候选：必须 pid 非 0、状态是 STREAMING 或 STOPPING、`sync_standby_priority` 非 0、flush 位置有效；priority 模式下若候选多于 `num_sync`，按 `standby_priority_comparator` 排序后只保留前 `num_sync` 个。接着判断本 walsender 是否在候选里（`is_me`）、候选数是否够 `num_sync`，任一不满足就返回 false。满足时：priority 模式用 `SyncRepGetOldestSyncRecPtr` 取所有同步备库中最老的 write/flush/apply；quorum 模式用 `SyncRepGetNthLatestSyncRecPtr`，把三个位置各自降序排序后取第 `num_sync` 新的那个。
7. **推进水位并唤醒。** `SyncRepReleaseWaiters` 先把 `WalSndCtl->lsn[SYNC_REP_WAIT_*]` 单调推进到新的确认位置，再调 `SyncRepWakeQueue(false, mode)`。该函数在 `SyncRepLock` 独占下从队头遍历，因为队列按 LSN 升序，遇到第一个 `WalSndCtl->lsn[mode] < proc->waitLSN` 就停。对已满足的等待者：先 `dlist_delete_thoroughly` 摘链，再 `pg_write_barrier()`（等待者读状态时不持锁，必须保证它先看到摘链、后看到状态变更），然后置 `proc->syncRepState = SYNC_REP_WAIT_COMPLETE`，最后 `SetLatch(&proc->procLatch)`。
8. **等待者收尾。** 醒来后执行 `pg_read_barrier()`，断言自己已不在队列上，把 `MyProc->syncRepState` 复位为 `SYNC_REP_NOT_WAITING`、`MyProc->waitLSN` 复位为 `InvalidXLogRecPtr`，并清掉 `ps` 显示里的等待后缀。

并发边界集中在 `SyncRepLock` 一把 LWLock 上：队列的插入、摘除、确认水位与 `sync_standbys_status` 都在它保护下；而等待者读自己的 `syncRepState` 不持锁，靠 `pg_write_barrier()`/`pg_read_barrier()` 与状态单向性保证可见性——源码注释说明 `SYNC_REP_WAIT_COMPLETE` 一旦设置就不会再改，所以不会读到陈旧值。

实现里最值得说的是并发与内存序。等待者入队后释放 `SyncRepLock` 并睡在 latch 上；唤醒方（walsender）拿到锁、推进水位、从队头弹出满足的节点。由于等待者检查状态时不持锁，双方必须靠屏障保证顺序：唤醒方用 `pg_write_barrier` 确保「从队列摘除」发生在「把状态改成 COMPLETE」之前，然后才 `SetLatch`；被唤醒者用 `pg_read_barrier` 并断言自己不在队列上。代码里在 `SyncRepWakeQueue` 中对每个节点都是「摘链 → 写屏障 → 改状态 → SetLatch」的顺序。另一个细节是提交路径先无锁读 `sync_standbys_status`，若标明「没有定义同步备库」就直接返回 —— 异步复制时提交不会为同步复制付任何锁/队列的开销。此外，如果共享内存里的同步备库状态还没被 checkpointer 初始化（`SYNC_STANDBY_INIT` 未置），代码会退而查 GUC：GUC 为空则确定不用等；非空则必须等初始化完成，因为还不能判断是否该等。

## 一次操作里数据怎么变



把前面几条线合成一次完整的同步提交。

主库上的事务执行 `COMMIT`：写出 commit 的 WAL 记录、`XLogFlush` 把它刷到本地 WAL 段文件（本地持久性已完成）、`MarkXidCommitted` 标记事务提交。接着 `CommitTransaction` 调 `SyncRepWaitForLSN(XactLastRecEnd, waitMode)`。函数先无锁读 `sync_standbys_status`：如果配置了同步备库，就取 `SyncRepLock` 独占，看该档位的 `lsn[mode]` 是否已经超过了本次提交的 LSN（如果备库紧跟主库，经常已经超过，于是直接返回）；若还没超过了，就把 `MyProc->waitLSN` 设为这个 LSN、把 `syncRepState` 设为 `SYNC_REP_WAITING`，并把 `MyProc` 按 LSN 升序插入 `SyncRepQueue[mode]`。然后释放锁，进入 latch 循环：`ResetLatch`、检查状态是否变成 `SYNC_REP_WAIT_COMPLETE`、处理取消/终止信号、`WaitLatch` 睡去。

与此同时，备库的 `walreceiver` 收到这段 WAL、写盘、fsync 后发回反馈。主库上那个 walsender 收到反馈后更新自己 `WalSnd` 的 write/flush/apply 位置，并调用 `SyncRepReleaseWaiters`。它先确认自己是候选（`sync_standby_priority` 非 0、在 STREAMING 状态、flush 位置有效），然后取 `SyncRepLock`，由 `SyncRepGetSyncRecPtr` 收集所有候选并按 `synchronous_standby_names` 的语义算出「已确认位置」：priority 模式下取选中的前 `num_sync` 个备库里最老的那个位置；quorum 模式下取第 `num_sync` 新的那个位置。这个新位置单调地推进 `WalSndCtl->lsn[mode]`，然后 `SyncRepWakeQueue` 从队头开始弹出已经满足 `waitLSN <= lsn[mode]` 的等待者：摘链、写屏障、置状态、`SetLatch`。

被唤醒的提交检查到 `WAIT_COMPLETE` 后，读屏障、复位状态与 `waitLSN`，从 `SyncRepWaitForLSN` 返回，于是 `CommitTransaction` 继续、最终向客户端返回「提交成功」。从提交到返回的时间，就是这次同步复制要付的延迟：一次网络往返 + 备库写盘/fsync 的时间 + 主库的唤醒调度。

### 一次「备库追上后水位推进」的具体变化

假设三个提交 C1、C2、C3 的 LSN 依次为 100、200、300，都在 `WAIT_FLUSH` 队列中等待；当前 `lsn[FLUSH] = 50`。walsender 收到备库反馈 flush 位置 = 250。`SyncRepReleaseWaiters` 计算确认位置得到 250，于是把 `lsn[FLUSH]` 推进到 250，然后 `SyncRepWakeQueue` 从队头看：C1（waitLSN=100 小于等于 250）摘链并唤醒；C2（200 小于等于 250）摘链并唤醒；C3（300 大于 250）停止遍历（因为队列升序，后面都更大）。C1、C2 的提交返回，C3 继续睡。稍后备库再反馈 flush = 320，水位推进到 320，C3 被唤醒 —— 这就是「队列按 LSN 升序」带来的效率：唤醒只需从队头顺序弹出，直到遇到第一个未满足的就停。

## 边界与常见误解



- **误解：备库知道自己是同步备库、需要特殊处理。** 不是。同步复制的逻辑全在主库；备库只像平常一样回报 write/flush/apply 位置。这是 `syncrep.c` 文件头注释明说的设计意图。
- **误解：quorum 模式下等的是「任意 N 个备库里最快的那个位置」。** 不是。它是「把各候选的三类位置分别降序排序，取第 `num_sync` 新的那个」—— 也就是至少有 N 个备库都确认到该位置。priority 模式则不同：取优先级前 N 的备库里最老的位置（这 N 个都得确认）。
- **误解：等待者会一直持有 `SyncRepLock` 睡觉。** 不会。入队后就释放锁，用 latch 睡眠；唤醒方也无需要求等待者持锁。
- **误解：唤醒只是改状态、置 latch 那么简单。** 为了安全，唤醒方先摘链、再写屏障、再改状态、再 `SetLatch`；等待者醒来用读屏障并断言自己已不在队列上。屏障保证了无锁读取的等待者不会看到乱序的状态。
- **误解：`synchronous_commit` 对非提交记录也一样。** 提交路径会对非 commit 记录把等待档位夹到最多 `WAIT_FLUSH`，因为只有 commit 才会有 apply 反馈。
- **边界**：本页讲同步复制的确认与 quorum 策略、等待队列与唤醒。通用的 LSN 等待器（`xlogwait.c` 的 waiter heap）、walsender 的发送/反馈回路（物理流复制页）、复制槽的 WAL 保留（复制槽页），都不在本页。

## 关键取舍

**同步策略完全由主库决定，备库对此无感知。** 源码头部注释给出的理由是：standby 不知道主库事务的持久性要求，可以简化 standby 操作并省掉 per-transaction 状态的网络传输。放弃的是备库侧自行决定「我要不要当同步副本」的能力，代价是主库必须维护每个备库的优先级与三个位置，配置变更（改 `synchronous_standby_names`）也需要主库侧重新解析并让各 walsender 重新计算自己的优先级（`SyncRepInitConfig`）。

**用一条按 LSN 升序的等待队列，而不是每次收到回复就扫所有等待者。** 源码注释直言这是「管理等待 backend 的最佳性能方式」，因为队列有序，唤醒时只需从队头扫到第一个未满足者。代价是入队必须维持有序，`SyncRepQueueInsert` 只能从队尾往前找插入点，源码注释也承认「通常会插到队尾，但也可能乱序到达」。

**事务已本地提交后，遇到管理员终止或查询取消只能发 WARNING 并放弃等待，不能报错。** `SyncRepWaitForLSN` 里 `ProcDiePending` 分支的注释解释了原因：此时若抛 ERROR，客户端会以为事务回滚了，而事务其实已经提交在本地；若继续确认提交，则违反了客户端「已确认提交即已复制」的预期。代价是客户端拿不到结构化的错误码，只能看到一条 WARNING 加连接被终止。真实退化路径是 `SyncRepWaitForLSN` 本身的 `ProcDiePending`/`QueryCancelPending` 分支，调用方在 `src/backend/access/transam/xact.c` 的 `CommitTransaction`。

**非 commit 记录最多只能等到 remote flush。** `SyncRepWaitForLSN` 把非 commit 的等待档位夹到 `SYNC_REP_WAIT_FLUSH`，因为备库的 apply 反馈只对 commit 记录有意义。放弃的是「prepare 记录也等到 remote apply」的可能，代价是 `synchronous_commit = remote_apply` 时两阶段提交的准备阶段并不享受最强的持久性保证。真实 caller 是 `src/backend/access/transam/twophase.c` 里以 `commit = false` 调用的 `SyncRepWaitForLSN(gxact->prepare_end_lsn, false)`。

**priority 模式下取同步备库中最老的位置作为确认位置。** `SyncRepGetOldestSyncRecPtr` 逐个比较取最小值。放弃的是「只要有一个同步备库很快就能确认」的可能性，代价是一个慢备库会拖住所有提交——这正是 priority 模式想要的语义：列表靠前的备库一旦掉线，会被下一优先级的备库立即顶替。

**quorum 模式要排序，priority 模式不排序。** `SyncRepGetNthLatestSyncRecPtr` 对 write/flush/apply 三个数组分别 `qsort` 降序后取第 `num_sync` 个；`SyncRepGetOldestSyncRecPtr` 只做一次线性扫描。源码注释解释了原因：priority 模式用最老算法「更高效一点」，并留了一条 TODO 说明当候选数与请求数相同时 quorum 也可以走最老算法。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/syncrep.c` | `SyncRepWaitForLSN` | 提交侧的等待入口：无锁快速判定是否需要等待、确定等待档位、按 LSN 升序入队、在 latch 上等待并处理管理员终止与查询取消、醒来后清理共享状态 |
| `src/backend/replication/syncrep.c` | `SyncRepReleaseWaiters` | 备库反馈侧的释放入口：排除非候选 walsender，算出新的确认位置后推进 `WalSndCtl->lsn[]` 水位并调用 `SyncRepWakeQueue` 唤醒已满足的等待者 |
| `src/backend/replication/syncrep.c` | `SyncRepGetSyncRecPtr` | 确认位置的计算入口：判定本 walsender 是否为同步副本、候选数是否够，并按 priority 取最老位置、按 quorum 取第 N 新位置 |

- `src/backend/replication/syncrep.c`：`SyncRepWaitForLSN`、`SyncRepReleaseWaiters`、`SyncRepGetSyncRecPtr`、`SyncRepGetCandidateStandbys`、`SyncRepGetOldestSyncRecPtr`、`SyncRepGetNthLatestSyncRecPtr`、`SyncRepQueueInsert`、`SyncRepWakeQueue`。
- `src/include/replication/syncrep.h`：`SyncRepWaitMode`、`SyncRepConfigData` 等。
- `src/include/replication/walsender_private.h`：`WalSndCtl`（同步队列与水位、`sync_standbys_status`）。
- `src/backend/access/transam/xact.c`：`CommitTransaction` 中调用 `SyncRepWaitForLSN`。
- `src/backend/replication/walsender.c`：`ProcessStandbyReplyMessage` 中调用 `SyncRepReleaseWaiters`。

## 参考


- [PostgreSQL 文档：同步复制](https://www.postgresql.org/docs/current/warm-standby.html#SYNCHRONOUS-REPLICATION) —— `synchronous_standby_names` 的 FIRST/ANY 语义与 `synchronous_commit` 档位
- [PostgreSQL 文档：流复制协议](https://www.postgresql.org/docs/current/protocol-replication.html) —— 备库回报 write/flush/apply 位置的反馈报文格式
- [PostgreSQL 官方源码：syncrep.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/syncrep.c) —— 等待队列、quorum 计算与唤醒顺序的实现

- [PostgreSQL 源码：syncrep.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/syncrep.c)
- [PostgreSQL 文档：同步复制](https://www.postgresql.org/docs/current/warm-standby.html#SYNCHRONOUS-REPLICATION)
- [PostgreSQL 文档：synchronous_standby_names](https://www.postgresql.org/docs/current/runtime-config-replication.html)

## 与主核 / AI 的关系


主核 `engine/db` 没有复制层，因此也不存在「同步副本」「quorum」「等待提交确认」这些概念；它的 `wal_truncate` 与 `checkpoint_lsn` 只服务于单机崩溃恢复。若主核将来要支持多副本读或跨节点同步，`syncrep.c` 里两处设计可直接借鉴：一是把「哪些节点算同步副本」完全收在主节点、让副本不感知持久性要求；二是把等待者按 LSN 排成一条有序队列，使每次进度推进只需扫描队列头部一段，而不是遍历全部等待者。

同步复制把「事务提交」从一个本地动作变成了一个分布式确认：主库必须等待足够多的备库确认才能返回。它展示了如何在多进程共享内存的环境里实现一个高效、无锁读取的等待机制：等待者按 LSN 有序排队、确认方一次推进水位并唤醒一批、用屏障保证安全。对分布式数据库或存储复制系统的启发是：确认策略（priority/quorum）与等待机制（按位置排序的队列 + latch 唤醒）可以分开设计，且把逻辑集中在主库一侧能显著减少协议与状态同步的复杂度。

