---
project: postgres
feature: tablesync
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/tablesync.c
    symbols: [start_table_sync, copy_table, TableSyncWorkerMain]
---

# 表同步

<figure class="wiki-viz" data-viz="postgres-i08-tablesync" data-kind="flow-chart" data-title="表同步 tablesync"></figure>

## 一句话职责


表同步 worker 负责把一张发布端表的既有数据完整复制到订阅端，并把该表从「初始同步」推进到「已就绪」状态，使后续增量变更可以由 apply worker 接管。

讲逻辑复制的表同步（tablesync）：每张表的初始全量 COPY、临时同步槽的增量追平、pg_subscription_rel 状态机与崩溃续跑、以及交给 apply worker 的交接。

## 先讲个场景



建好一个逻辑复制订阅之后，订阅端会开始收到发布端的新增、更新、删除。可如果订阅端的目标表一开始是空的（或是有旧数据的），光有新变更还不够 —— 它还要把发布端那张表**现有的数据**先拷一份过来。这就是「表同步」（table synchronization）：对订阅中的每一张表，后台的 tablesync worker 先做一次全量拷贝（用 COPY 协议），然后在这张表上接管增量变更，直到它完全追上。

麻烦的地方在于：**在做全量拷贝的这段时间里，发布端上的表还在被修改**。如果只是拷完就完事，拷的过程中产生的变更就丢了；如果从头到尾拦截写入，又会影响线上负载。PostgreSQL 的做法是「先建一个临时的 tablesync 复制槽，从拷贝开始的位置起暂存变更」；拷贝完成后，同一个 worker 继续从这个临时槽消费拷贝期间积累的变更，把自己追平到 apply worker 的位置，然后才把这张表标记为 READY、交给 apply worker 正常处理。整个推进过程由 `pg_subscription_rel.srsubstate` 这个状态机记录：从 `INIT` 到 `DATASYNC`（数据同步中）到 `FINISHEDCOPY`、`SYNCWAIT`、`CATCHUP`、`SYNCDONE`，最后 `READY`。

这一页讲这个单表的初始同步：tablesync worker 的入口与起手、状态机的各个状态与续跑分支、COPY 的构造与执行、以及同步完后的交接。apply worker 怎样应用已就绪表的行变更（i05）、快照构建（i07）、origin 进度存储（i09）都不在本页。

## 数据结构长什么样




### `pg_subscription_rel`：每张表的同步状态

`pg_subscription_rel`（系统目录，头文件 `pg_subscription_rel.h`）记录「某个订阅里的某张表同步到哪了」。字段：`srsubid`（订阅 OID）、`srrelid`（本地表的 OID）、`srsubstate`（状态字符：上面列出的 `INIT`/`DATASYNC`/.../`READY`/`UNKNOWN`）、`srsublsn`（这张表同步到的 LSN —— `FINISHEDCOPY` 时是 origin 起点，`SYNCDONE` 时是追平的位置）、`srsubstatechange`/时间相关字段（版本而异）。它的主键是 (subid, relid)；访问通过 `GetSubscriptionRelState`/`UpdateSubscriptionRelState`，更新时把状态落盘并同时更新共享内存里的 worker 状态（`MyLogicalRepWorker->relstate/relstate_lsn`）。`apply worker` 在应用一张表的增量前会检查这张表是不是 `READY`，未就绪则等待 tablesync。

### worker 共享状态与 `ApplyContext`

`LogicalRepCtx->workers[]` 里的每个 `LogicalRepWorker` 槽位有 `type`（这里是 tablesync）、`dbid`、`subid`、`relid`、`pid`、`relstate`、`relstate_lsn`、`state`（worker 的运行状态）、`generation`、以及 `streaming`/`tablesync` 相关的状态量。tablesync worker 启动时从自己的槽位读出这些（`relstate` 即 pg_subscription_rel 的状态），写回时通过共享内存与 `UpdateSubscriptionRelState` 保持同步。进程内还有一个 `ApplyContext`（worker 进程私有的、生命周期较长的上下文），保存如 `tablesync_slot_name`（临时槽位名）等；`start_table_sync` 返回的槽位名被复制到这里，供后续追平阶段使用。

### 状态枚举与两个进程的握手

`pg_subscription_rel.h` 里的 `SUBREL_STATE_INIT`（'i'）、`SUBREL_STATE_DATASYNC`（'d'）、`SUBREL_STATE_FINISHEDCOPY`（'f'）、`SUBREL_STATE_SYNCWAIT`（'w'）、`SUBREL_STATE_CATCHUP`（'c'）、`SUBREL_STATE_SYNCDONE`（'s'）、`SUBREL_STATE_READY`（'r'）、`SUBREL_STATE_UNKNOWN`（'\0'）是一组以字符编码的枚举。`LogicalRepSyncTableStart` 用它们决定续跑分支；`ProcessSyncingTablesForSync`/`ForApply` 也按状态做判断。`UpdateSubscriptionRelState(relid, subid, state, state_lsn)` 会构造一个 `pg_subscription_rel` 元组、更新其状态与 LSN、写回目录并同步索引，同时更新共享内存里的 worker 状态 —— 这一步是持久的、可跨崩溃的。

### `LogicalRepWorker` 字段与同步相关状态

`LogicalRepWorker` 里的 `type`（`WORKERTYPE_APPLY`、`WORKERTYPE_TABLESYNC`、`WORKERTYPE_SEQUENCESYNC`、`WORKERTYPE_PARALLEL_APPLY`）、`dbid`、`subid`、`relid`、`pid`、`relstate`、`relstate_lsn`、`state`（worker 当前状态）、`generation`。对 tablesync 来说，`relid` 就是它负责的那张表，`relstate` 与 `pg_subscription_rel` 的状态对应，`relstate_lsn` 是状态对应的 LSN；`wait_for_worker_state_change(target)` 就是睡眠等待 `MyLogicalRepWorker->relstate` 变成某个目标值 —— 它依赖别的进程（apply worker）用共享内存更新这个状态并唤醒等待者。

### 一次拷贝的数据是怎么流过去的

拷贝用的不是普通查询，而是复制协议里的 COPY：订阅端向发布端发一条 `COPY … TO STDOUT` 的变体命令，发布端就把行按 COPY 的文本或二进制格式从服务端流向客户端。订阅端这一侧用 `BeginCopyFrom` 建立「从客户端读入」的 COPY 状态并调用 `CopyFrom`，把读到的行逐条构造为堆元组插入本地表。`fetch_remote_table_info` 先从发布端取回这张表的信息：它的列（哪些列属于发布列）、列的类型、以及是否存在行过滤（WHERE 子句）或发布生成列（列表达式）。这些信息决定了拼接出来的 COPY 语句：如果直接 `COPY 表 TO STDOUT` 足以表达发布内容，就用简单形式；否则必须包成 `COPY (SELECT …)` 才能把行过滤或生成列算上。之后 `logicalrep_relmap_update` 把远端关系登记进本地的关系映射表，`logicalrep_rel_open` 取出对应的本地映射（本地表的关系、列对应），供后续把远端元组转换成本地行的槽位。

### 临时槽位与追平位置

在开始拷贝之前，tablesync 先与发布端建立一个临时逻辑复制槽（这个名字由订阅 OID、表 OID 和集簇的 system identifier 拼成，保证同一张表在同一个集簇里名字稳定），并把自己的 origin 位置定位到「从这个槽开始消费」的 LSN 上。`relstate_lsn` 与 `origin_startpos` 记录的就是这个起点：拷贝完成时状态记为 `FINISHEDCOPY`，并把 `relstate_lsn` 设为该起点，之后追平只要消费到 `current_lsn >= relstate_lsn` 就可以判定追上了。临时槽里的变更数量从拷贝开始那一刻起累积，拷贝越久积累越多，所以追平阶段可能要花不少时间 —— 这也是为什么需要状态机区分「拷贝完成」与「追平完成」两个不同的时刻。

## 机制是什么



逻辑复制只传送变更，不传送历史数据。订阅创建或 `refresh` 之后，每张需要同步的表要经历一次全量拷贝，拷贝期间产生的新变更则通过一个临时的 tablesync 复制槽暂存，等拷贝完成后由同一 worker 继续消费并追平到 apply worker 的位置。`pg_subscription_rel` 的 `srsubstate` 记录这个推进过程：`SUBREL_STATE_INIT`（'i'，初始化）、`DATASYNC`（'d'，数据同步中）、`FINISHEDCOPY`（'f'，COPY 阶段完成）、`SYNCWAIT`（'w'，等 apply 放行）、`CATCHUP`（'c'，追平中）、`SYNCDONE`（'s'，追平完成）、`READY`（'r'，就绪），另有 `UNKNOWN`（'\0'）。

本页只负责「单张表的初始同步与状态推进」。不负责 apply worker 如何应用已就绪表的行变更（i05），不负责快照构建（i07），不负责 origin 进度存储机制本身（i09；本页只是调用方）。表同步也不做冲突检测与用户订阅的 DDL 校验。

表同步的状态机是它的骨架：`INIT` 表示刚登记；`DATASYNC` 表示正在拷贝（如果从这里重试，源码选择「删槽重拷」）；`FINISHEDCOPY` 表示拷贝完成；`SYNCWAIT` 表示等 apply worker 放行；`CATCHUP` 表示正在用临时槽追平拷贝期间产生的变更；`SYNCDONE` 表示追平完成、可以交接；`READY` 表示由 apply worker 正式接管。每个状态转换都通过 `UpdateSubscriptionRelState` 落到 `pg_subscription_rel`，因此无论在哪一步崩溃，重启后的 worker 都能读状态、走对应的续跑分支。另一个要点是「两个进程的协作」：tablesync worker 在 COPY 后停在 `SYNCWAIT` 等 apply worker 把它切到 `CATCHUP`；追平后它把状态写成 `SYNCDONE`、删掉临时槽；apply worker 看到 `SYNCDONE` 且自己已追到对应 LSN，就删 origin、置 `READY`。

表同步的状态机是它的骨架：`INIT` 表示刚登记；`DATASYNC` 表示正在拷贝（如果从这里重试，源码选择「删槽重拷」）；`FINISHEDCOPY` 表示拷贝完成；`SYNCWAIT` 表示等 apply worker 放行；`CATCHUP` 表示正在用临时槽追平拷贝期间产生的变更；`SYNCDONE` 表示追平完成、可以交接；`READY` 表示由 apply worker 正式接管。每个状态转换都通过 `UpdateSubscriptionRelState` 落到 `pg_subscription_rel`，因此无论在哪一步崩溃，重启后的 worker 都能读状态、走对应的续跑分支。另一个要点是「两个进程的协作」：tablesync worker 在 COPY 后停在 `SYNCWAIT` 等 apply worker 把它切到 `CATCHUP`；追平后它把状态写成 `SYNCDONE`、删掉临时槽；apply worker 看到 `SYNCDONE` 且自己已追到对应 LSN，就删 origin、置 `READY`。

另一点是「谁与谁协作」：tablesync worker 和 apply worker 是**不同的进程**，它们通过共享内存（`LogicalRepWorker` 的 `relstate`/`relstate_lsn`）与系统目录（`pg_subscription_rel`）来同步。tablesync 在 COPY 完成后把自己置为 `SYNCWAIT` 并等待 `CATCHUP`（这是 apply worker 给的放行信号）；apply worker 在轮到这张表时把它置为 `CATCHUP`；tablesync 追平后又置 `SYNCDONE`，apply 看到后置 `READY`。每一步都是「改状态 + 唤醒等待者」，因此整个过程是一个分布式的两进程握手。

## 怎么实现的



1. `TableSyncWorkerMain` 是入口：`SetupApplyOrSyncWorker` 完成共享槽位 attach、信号与 libpqwalreceiver 初始化，然后调 `run_tablesync_worker`，最后 `FinishSyncWorker` 退出。`run_tablesync_worker` 先 `start_table_sync` 拿 `origin_startpos` 与 tablesync 槽位名，再按该位置设置流选项并 `start_apply`。
2. `start_table_sync` 用 PG_TRY 包住 `LogicalRepSyncTableStart`：失败时若订阅设了 `disableonerr` 就 `DisableSubscriptionAndExit`，否则 `AbortOutOfAnyTransaction` 后上报订阅错误并重抛。返回的槽位名被复制到长生命周期的 `ApplyContext`。
3. `LogicalRepSyncTableStart` 先读 `pg_subscription_rel` 的当前状态并写入 `MyLogicalRepWorker->relstate/relstate_lsn`。若状态已是 `SYNCDONE`/`READY`/`UNKNOWN`，直接 `FinishSyncWorker` 不再干活；然后按 `pg_%u_sync_%u_<system_identifier>` 生成槽位名并连接发布端，以槽位名（而非订阅名）作为 `application_name`，使同步复制能区分两个会话。
4. 续跑分支按状态处理：`DATASYNC` 说明上次在拷贝阶段失败，槽位可能还残留，先 `ReplicationSlotDropAtPubNode` 删掉再重来；`FINISHEDCOPY` 说明 COPY 已完成但后续崩溃，则跳过拷贝直接复用已存在的 origin，从 `FINISHEDCOPY` 之后继续。
5. 无论哪条分支，都会在拷贝之前先做 `replorigin_advance(..., go backward = true, WAL log = true)` 并 `replorigin_session_setup`，把 origin 定位到开始同步的位置；源码注释明确这样是为了「避免因为推进 origin 或建立 origin 跟踪出错而重做整次拷贝」。
6. `copy_table` 先 `fetch_remote_table_info` 取发布端表结构与行过滤条件、`logicalrep_relmap_update` 登记关系、`logicalrep_rel_open` 取本地映射；然后按情形拼 `COPY table TO STDOUT` 或 `COPY (SELECT ... FROM ...) TO STDOUT`（有行过滤、发布生成列、或分区表且发布端版本不足时需要后者），必要时加 `WITH (FORMAT binary)`，最后用本地 `BeginCopyFrom` + `CopyFrom` 把数据落库。
7. 拷贝结束后 `CommandCounterIncrement` 让数据可见，`UpdateSubscriptionRelState(..., SUBREL_STATE_FINISHEDCOPY, ...)` 落盘并把共享内存状态切到 `SYNCWAIT`、`relstate_lsn` 设为 `origin_startpos`，随后 `wait_for_worker_state_change(SUBREL_STATE_CATCHUP)` 等 apply worker 放行，再返回进入追平阶段。
8. 两个协作函数分别在不同进程里推进状态：`ProcessSyncingTablesForSync` 在 tablesync 侧判断 `CATCHUP` 且 `current_lsn >= relstate_lsn` 时置 `SYNCDONE`、`walrcv_endstreaming` 并删除 tablesync 槽位；`ProcessSyncingTablesForApply` 在 apply 侧判断 `SYNCDONE` 且已追到该 LSN 时，先删 origin 再置 `READY`。

实现里的几个细节：**槽位命名与身份**：tablesync 在发布端创建的临时槽名是 `pg_<suboid>_sync_<relid>_<system_identifier>`，连接发布端时的 `application_name` 也用它（而不是订阅名），这样发布端的 walsender / 同步复制配置可以区分 tablesync 与 apply。**origin 的前置建立**：`LogicalRepSyncTableStart` 在拷贝之前就先 `replorigin_advance(..., go_backward = true, ...)` 并 `replorigin_session_setup`，注释说这样即便后续出错，也不会因为 origin 相关错误而重做整次 COPY。**COPY 的构造**：`copy_table` 根据情况在 `COPY table TO STDOUT` 与 `COPY (SELECT ... FROM ...) TO STDOUT` 之间选择（有行过滤、生成列、或某些分区表情形必须用子查询），并可加 `WITH (FORMAT binary)`；普通表上要显式 `ONLY`，否则继承的子表会被父表和自身各拷一次。**本地落库**：`BeginCopyFrom`/`CopyFrom` 把 COPY 行转成堆插入，复用 COPY 的批量写入路径（触发器/约束按 COPY 的低开销设置）。**出错处理**：`start_table_sync` 用 `PG_TRY` 包住，失败时按 `disableonerr` 决定禁用订阅还是上报并重抛。

实现里的几个细节：**槽位命名与身份**：tablesync 在发布端创建的临时槽名是 `pg_<suboid>_sync_<relid>_<system_identifier>`，连接发布端时的 `application_name` 也用它（而不是订阅名），这样发布端的 walsender / 同步复制配置可以区分 tablesync 与 apply。**origin 的前置建立**：`LogicalRepSyncTableStart` 在拷贝之前就先 `replorigin_advance(..., go_backward = true, ...)` 并 `replorigin_session_setup`，注释说这样即便后续出错，也不会因为 origin 相关错误而重做整次 COPY。**COPY 的构造**：`copy_table` 根据情况在 `COPY table TO STDOUT` 与 `COPY (SELECT ... FROM ...) TO STDOUT` 之间选择（有行过滤、生成列、或某些分区表情形必须用子查询），并可加 `WITH (FORMAT binary)`；普通表上要显式 `ONLY`，否则继承的子表会被父表和自身各拷一次。**本地落库**：`BeginCopyFrom`/`CopyFrom` 把 COPY 行转成堆插入，复用 COPY 的批量写入路径（触发器/约束按 COPY 的低开销设置）。**出错处理**：`start_table_sync` 用 `PG_TRY` 包住，失败时按 `disableonerr` 决定禁用订阅还是上报并重抛。

再补充几个实现细节。**worker 的退出**：`FinishSyncWorker` 是 tablesync worker 的结束路径，它清理本 worker 的共享槽位、释放内存并退出；`TableSyncWorkerMain` 在 `run_tablesync_worker` 之后调用它。**拷贝前的流选项**：`run_tablesync_worker` 在 `start_table_sync` 之后按 `origin_startpos` 设置流选项并 `start_apply` —— 同一个 worker 先 COPY、后追平：COPY 完成后 `start_apply` 进入 `LogicalRepApplyLoop` 消费临时槽的变更流（这段代码与 apply worker 共用）。**两种 worker 的 `application_name`**：apply 用订阅名，tablesync 用临时槽名，连接时据此区分。**`disableonerr`**：`start_table_sync` 的 `PG_TRY` 失败路径中，如果订阅开启了 `disable_on_error`，会禁用该订阅并退出，否则中止事务后重抛错误并上报订阅错误状态。

## 一次操作里数据怎么变




以一个新订阅里的一张表 `t` 的完整同步为例。

`launcher` 发现这张表的 `srsubstate = INIT`，于是拉起一个 tablesync worker（`TableSyncWorkerMain`）。它做完 setup 后进入 `run_tablesync_worker`，调用 `LogicalRepSyncTableStart`。后者读取 `pg_subscription_rel` 发现状态是 `INIT`，然后按 `pg_<suboid>_sync_<relid>_<sysid>` 生成临时槽位名、以这个名字作为 `application_name` 连接发布端，请求在发布端创建一个临时逻辑槽（从 `origin_startpos` 起）。连接之后，它先把 origin 建立/推进到起点（`replorigin_advance(..., go_backward = true, ...)`、`replorigin_session_setup`），然后执行 `copy_table`：先从发布端取表结构与行过滤信息（`fetch_remote_table_info`），登记关系映射（`logicalrep_relmap_update`），再拼 COPY 语句 —— 对普通表就是 `COPY t TO STDOUT`，若发布端有行过滤或生成列则用 `COPY (SELECT ... FROM t) TO STDOUT`（并在普通表上显式 `ONLY`）。订阅端用 `BeginCopyFrom`/`CopyFrom` 接收这些行并插入本地表 `t`。

拷贝完成，`CommandCounterIncrement` 后，`UpdateSubscriptionRelState(..., FINISHEDCOPY, ...)` 把状态记为 `FINISHEDCOPY`，共享状态变为 `SYNCWAIT`，`relstate_lsn` 记下 `origin_startpos`，然后 `wait_for_worker_state_change(SUBREL_STATE_CATCHUP)` 等待 apply worker 放行（apply worker 看到该表进入 `FINISHEDCOPY`，会在合适的时候把它推到 `CATCHUP`）。放行后，`run_tablesync_worker` 调用 `start_apply` 进入追平：它从那个临时槽消费拷贝期间产生的变更（这些变更由发布端的 slot 缓存着），逐条应用，直到 `current_lsn >= relstate_lsn`。此时 `ProcessSyncingTablesForSync` 把它置为 `SYNCDONE`、结束流，并删除发布端的临时槽。最后 apply worker 的 `ProcessSyncingTablesForApply` 发现这张表 `SYNCDONE` 且它自己已追到那个 LSN，就删除该表的 origin 并把状态置为 `READY`。从此以后，这张表的变更由 apply worker 像普通订阅表一样应用。

还有一个细节：**初始登记**。当用户在订阅里新加一张表（`ALTER SUBSCRIPTION ... ADD TABLE`，或创建订阅时指定表列表）时，`subscriptioncmds.c` 会往 `pg_subscription_rel` 插入一行，`srsubstate` 为 `INIT`、没有有效 LSN；tablesync 的 worker 会从这里开始。若用户后来 `REFRESH SUBSCRIPTION`，相关表的状态会被重置，让它们重新做一次表同步。如果 apply 端在表还没 `READY` 之前就收到该表的行变更消息，它会等待 tablesync 完成（通过检查 `pg_subscription_rel` 的状态）—— 两条路径靠状态字段对齐。

### 追平阶段里数据怎么变

进入追平（`CATCHUP`）后，tablesync worker 走的其实是和 apply worker 相同的应用循环：它从连接上读取发布端发来的协议消息（BEGIN、INSERT、UPDATE、DELETE、RELATION、COMMIT 等），交给同样的分派函数，在本地执行行操作。区别在于它是从自己的临时槽消费、从 `origin_startpos` 开始、并且只追到这张表的 `relstate_lsn` 为止。假设拷贝耗时若干秒，期间发布端这张表上发生了 500 次增删改 —— 这些变更都躺在临时槽对应的 WAL 里；追平阶段把这 500 条逐条应用到本地表。追平完成时，`current_lsn` 达到 `relstate_lsn`，worker 把状态记为 `SYNCDONE`、结束与发布端的流式连接（`walrcv_endstreaming`）并删除临时槽。随后 apply worker 接力：它此前一直在正常应用其它表的变更，这张表变为 `SYNCDONE` 后，只要它自己已经追到该 LSN，就会把状态置为 `READY` 并删除这张表对应的 origin 记录。

## 边界与常见误解



- **误解：表同步会「重建」订阅端的表（先 DROP 再建）。** 不是。它把行通过 COPY 拷进已经存在的本地表（该表需事先由用户建好，结构匹配）。表同步只负责搬数据与状态推进。
- **误解：COPY 期间产生的变更会丢。** 不会。发布端为这张表开了一个临时的 tablesync 复制槽，从拷贝起点起暂存变更；拷贝完成后同 worker 从这个槽把它们追平。
- **误解：同步失败后能从断点继续拷贝。** 源码选择的是另一种做法：如果状态是 `DATASYNC`（上次在拷贝阶段失败），先删掉可能残留的槽，再**重拷整表**；只有 `FINISHEDCOPY`（拷贝已完成，后续崩溃）时才跳过拷贝继续。注释解释了为什么不做断点续拷：需要清理 COPY 的中间状态，且网络中断下也未必能成功。
- **误解：表同步用的是订阅的主复制槽。** 它用独立的临时槽，名字基于 `suboid + relid + <system_identifier>`；源码注释说这是为了让 tablesync 自己负责清理 —— 如果沿用订阅槽名，一旦订阅改名就无法反推要删哪个槽。代价是每个正在同步的表都要在发布端占一个槽位（受 `max_replication_slots` 限制）。
- **误解：表同步不需要占用发布端资源。** 每张同步表都有槽位；此外还需要 origin 跟踪。
- **误解：READY 之后 tablesync worker 还在跑。** READY 之后由 apply worker 接管该表，tablesync worker 退出。
- **边界**：本页只讲单表初始同步：tablesync worker、状态机、COPY、交接。apply worker 如何应用已就绪表的行变更（i05）、快照构建（i07）、origin 进度存储机制（i09）、冲突检测与 DDL 校验都不在本页。

## 关键取舍

- **源码事实：**tablesync 使用独立槽位而非订阅主槽位，槽位名基于 `suboid + relid + system_identifier`。源码注释给出的理由是这批槽位由 tablesync 自己负责清理，若沿用订阅槽位名，一旦订阅槽位改名就无法反推要清理哪个槽。代价是每个同步表都要在发布端占一个槽位，受发布端 `max_replication_slots` 限制。
- **源码事实：**`DATASYNC` 失败重试时选择「删槽重拷」而非「断点续拷」。源码注释直言另一个方案（保留并尝试从中断处继续）需要清理 COPY 中间状态，且网络中断下也未必成功，故不值得。代价是重复传输整表数据。
- **源码事实：**origin 推进与 session 建立放在拷贝之前，即使拷贝失败也已完成。放弃的是「拷贝成功后才建 origin」的整洁顺序，换来不会因 origin 相关错误重跑一次全量拷贝。
- **源码事实：**有行过滤或存活生成列时改用 `COPY (SELECT ...)`，并在普通表上显式 `ONLY` 避免把子表数据重复拷进来。若一律用 `COPY table`，行过滤会无法表达；若不加 `ONLY`，继承子表会被父表与自身各拷一次。
- **源码事实：**`ProcessSyncingTablesForSync` 先把状态写成 `SYNCDONE` 再删槽位、删 origin，且 `ReplicationSlotDropAtPubNode` 传 `missing_ok = false`。源码注释说明若允许静默成功，槽位会残留到订阅被删除为止；顺序反过来则出错时无法回滚已删槽位。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/tablesync.c` | `start_table_sync` | 以错误处理包裹初始同步启动，并在长生命周期上下文中保留槽位名 |
| `src/backend/replication/logical/tablesync.c` | `copy_table` | 构造发布端 COPY 命令并驱动本地 COPY FROM 完成一张表的全量拷贝 |
| `src/backend/replication/logical/tablesync.c` | `TableSyncWorkerMain` | 表同步 worker 入口，串联 attach、同步与退出清理 |

- `src/backend/replication/logical/tablesync.c`：`TableSyncWorkerMain`、`run_tablesync_worker`、`start_table_sync`、`LogicalRepSyncTableStart`、`copy_table`、`fetch_remote_table_info`、`wait_for_worker_state_change`、`ProcessSyncingTablesForSync`、`ProcessSyncingTablesForApply`、`FinishSyncWorker`。
- `src/include/catalog/pg_subscription_rel.h`：`pg_subscription_rel` 的结构与状态枚举。
- `src/backend/commands/subscriptioncmds.c`：创建订阅时对 `pg_subscription_rel` 的登记（`INIT`）。
- `src/backend/replication/logical/worker.c`：apply worker 侧的 `ProcessSyncingTablesForApply` 调用点（以及应用时的就绪检查）。

- `src/backend/replication/logical/tablesync.c`：`TableSyncWorkerMain`、`run_tablesync_worker`、`start_table_sync`、`LogicalRepSyncTableStart`、`copy_table`、`fetch_remote_table_info`、`wait_for_worker_state_change`、`ProcessSyncingTablesForSync`、`ProcessSyncingTablesForApply`、`FinishSyncWorker`。
- `src/include/catalog/pg_subscription_rel.h`：`pg_subscription_rel` 的结构与状态枚举。
- `src/backend/commands/subscriptioncmds.c`：创建订阅时对 `pg_subscription_rel` 的登记（`INIT`）。
- `src/backend/replication/logical/worker.c`：apply worker 侧的 `ProcessSyncingTablesForApply` 调用点（以及应用时的就绪检查）。

- `src/backend/commands/subscriptioncmds.c`：`AlterSubscription`、`CreateSubscription` 中对 `pg_subscription_rel` 的登记与 `RefreshSubscription`。

## 与主核 / AI 的关系


暂无直接对应。

表同步是逻辑复制「从零开始」的那一环：它把一张表的现有数据搬过去，再把搬运期间发生的变更追平，最后把这条表交给日常的增量应用。它体现了两个常见的设计要点：一是用「一个临时的进度对象」（这里是 tablesync 槽）来捕捉拷贝期间的并发写入，二是用「持久化的状态机」让每一步都可中断、可续跑。对自研的复制/同步系统来说，这两个点几乎是一定会遇到的：拷贝同时有变更、拷贝可能失败要重试，而如何处理它们决定了系统的正确性与恢复能力。

## 参考


- [PostgreSQL 文档：逻辑复制的初始同步](https://www.postgresql.org/docs/current/logical-replication-architecture.html) —— 支撑表的初始拷贝与状态推进语义。
- [PostgreSQL 官方源码：tablesync.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/tablesync.c) —— 支撑拷贝实现、状态机与协作更新。
- [PostgreSQL 官方源码：pg_subscription_rel.h](https://github.com/postgres/postgres/blob/master/src/include/catalog/pg_subscription_rel.h) —— 支撑 `SUBREL_STATE_*` 状态常量定义。

- [PostgreSQL 源码：tablesync.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/tablesync.c)
- [PostgreSQL 文档：逻辑复制](https://www.postgresql.org/docs/current/logical-replication.html)
- [PostgreSQL 文档：订阅](https://www.postgresql.org/docs/current/sql-createsubscription.html)

