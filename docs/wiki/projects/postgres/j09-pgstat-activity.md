---
project: postgres
feature: pgstat-activity
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/activity/pgstat.c
    symbols: [pgstat_report_stat, pgstat_build_snapshot, pgstat_read_statsfile]
  - path: src/backend/utils/activity/backend_status.c
    symbols: [pgstat_report_activity]
---

# 运行统计

<figure class="wiki-viz" data-viz="postgres-j09-pgstat-activity" data-kind="flow-chart" data-title="运行统计 pgstat"></figure>

## 一句话职责


运行统计把各后端的活动计数器汇总进共享内存、按一致性级别为查询提供快照视图，并在服务正常关停时把累计统计落到磁盘、下次启动时读回。

讲 PostgreSQL 运行统计（pgstat）的链路：后端本地攒增量、按节奏 nowait flush 到共享内存（固定偏移与 dshash+dsa）、读取时的一致性（none/cache/snapshot 与 st_changecount 无锁读）、以及关停落盘 / 启动读回。

## 先讲个场景


数据库需要回答很多关于「运行得怎么样」的问题：每个后端现在在做什么（`pg_stat_activity`）？每张表被读了多少次、插入了多少行（`pg_stat_user_tables`）？checkpointer、bgwriter、WAL 写了多少页（`pg_stat_bgwriter`、`pg_stat_wal`）？archiver 归档了多少文件？这些就是 PostgreSQL 的**运行统计**（cumulative statistics，`pgstat`）。它要同时满足两个相互矛盾的要求：**收集要便宜**（每个后端在每次操作里都可能想记一笔，不能为此去抢共享锁），**读取要一致**（用户查询 `pg_stat_*` 视图时希望看到的是某个时刻的一致快照，而不是一堆中间状态）。

PostgreSQL 的做法是把统计的存储分成两层：每个后端在本地 `pgStatPending` 里先攒增量（无锁），再按节奏 flush 到共享内存；共享内存里，**固定数量**的统计（每类只有一份，如 checkpointer 的）放在固定偏移，**变长**的统计（按对象计数，如表、索引、函数、数据库）放在 `dshash` 哈希表加 `dsa` 共享内存段里，每条用一把 `LWLock` 保护。读取时由 GUC `stats_fetch_consistency` 决定风格：`none` 每次重建、`cache` 缓存固定值、`snapshot` 在开始取时把可变统计整体拷进本进程私有表 —— 这样后续多次读取看到同一批次。最后，正常关停时 checkpointer 把统计写入一个文件；下次启动时读回并删除该文件，使统计能跨重启保留。

本页讲的就是「收集 → flush → 快照 → 落盘/读回」这条完整链路。至于每个统计项（每个视图列）的具体含义、autovacuum 如何消费统计，都不在本页。

## 数据结构长什么样



### 两层存储

**固定统计**（`PgStat_Kind` 里 `fixed_amount` 为真的种类）在共享内存里有一块固定的位置（`pgStatLocal.shmem` 的某个偏移），每种只有一份数据（例如 checkpointer 的统计 `PgStat_CheckpointerStats`）。**变长统计**（按对象计数）存放在 `dshash`（动态共享哈希表）里，键是 `PgStat_HashKey`（包含对象类型、数据库 OID、对象 OID 等），值是 `PgStat_EntryRef` 与数据体；数据体由 `dsa`（动态共享内存分配器）分配，每个条目内部有一把 `LWLock`（`stats_data->lock`）保护其内容。后端本地的 `pgStatPending` 是一张按「对象」聚合的本地哈希/列表：记录本进程还没 flush 出去的增量。

### `PgBackendStatus` 与 `st_changecount`

每个后端还有一个在共享内存里的 `PgBackendStatus` 结构（`pgstat_internal.h`），`pg_stat_activity` 的数据就来自这里：`st_procpid`、`st_backendType`、`st_userid`、`st_databaseid`、`st_state`（`STATE_IDLE`、`STATE_RUNNING`、`STATE_IDLEINTRANSACTION` 等）、`st_activity`（当前查询文本，截断到 `pgstat_track_activity_query_size`）、`st_state_start_timestamp`、`st_xact_start_timestamp`、`st_query_start_timestamp`、`wait_event_info`、`st_query_id`/`st_plan_id` 等。**`st_changecount`** 是一个非常关键的字段：写者在修改前把它加一、修改后再加一；读者在读取前后检查它是否变化（或为奇数），若是则说明读到了「撕裂」的数据、要重试。这是一种无锁读（seqlock）协议 —— 一个后端写、任意后端读，不需要读者去加锁。

### 统计种类的元数据：`PgStat_Kind` 与 `pgstat_kind_info`

每个统计种类（`PgStat_Kind` 枚举：`PGSTAT_KIND_DATABASE`、`PGSTAT_KIND_RELATION`、`PGSTAT_KIND_FUNCTION`、`PGSTAT_KIND_CHECKPOINTER`、`PGSTAT_KIND_BGWRITER`、`PGSTAT_KIND_WAL`、`PGSTAT_KIND_ARCHIVER`、`PGSTAT_KIND_REPLSLOT`、`PGSTAT_KIND_SUBSCRIPTION`、`PGSTAT_KIND_IO` 等）在 `pgstat_kinds.c` 里有一条元数据 `PgStat_KindInfo`：它是否 `fixed_amount`（固定一份）还是变长、是否 `write_to_file`（是否随统计文件持久化）、它写入/读取/删除条目的函数指针（`flush_static_cb`、`snapshot_cb`、`write_to_file_cb`、`read_from_file_cb` 等），以及它的键格式（如按对象键或按名字键）。统计子系统的大部分通用代码都是「遍历所有 kind，调它的回调」，因此新增一种统计只需登记一个 kind。

### `PgStat_EntryRef` 与条目引用缓存

为了加速「把本地增量 flush 到共享条目」，每个后端会缓存一些 `PgStat_EntryRef`（指向 `dshash` 里某条目的引用，以及该条目的锁与指针）。当 `pgstat_report_stat` 要更新某个对象的统计时，它先看本地是否有该对象的条目引用缓存；没有就 `dshash_find_or_insert`，有了就直接用。这种「引用缓存」减少了对 `dshash` 的查找开销。`dshash` 本身是一个动态共享哈希表（桶数可增长），支持在共享内存里用 `LWLock` 分区保护；`dsa` 是动态共享内存分配器，为条目数据体分配空间。

### `PgStat_StatTabEntry` 之类的条目长什么样

以表的统计条目 `PgStat_StatTabEntry` 为例（变长统计的一种），它记录一张表的累计计数：`numscan`、`seq_scan`、`idx_scan`、`n_tup_ins`/`n_tup_upd`/`n_tup_del`/`n_tup_hot_upd`、`n_live_tup`/`n_dead_tup`、`n_mod_since_analyze`、`n_ins_since_vacuum`、`lastscan`/`lastvacuum`/`lastanalyze`、`vacuum_count`/`autovacuum_count`、`total_vacuum_time` 等。这些字段就是 `pg_stat_user_tables` 各列的数据来源（视图会把它们按表名/模式名连接起来展示）。每个 kind 有自己的条目结构，但它们的存放方式是统一的：作为 `dshash` 的值（数据体在 `dsa` 中），由该条目的 `LWLock` 保护；`PgStat_KindInfo` 声明了条目大小与读写回调，因此通用代码能「按 kind」地分配、拷贝、序列化它们。

### 文件格式里「条目类型」的判别

统计文件（`pgstat.stat` 的临时版与正式版）的每个条目以一个类型标签开头：`PGSTAT_FILE_ENTRY_FIXED`（后面跟 kind 与固定统计数据）、`PGSTAT_FILE_ENTRY_HASH`（后面跟 `PgStat_HashKey` 与变长数据）、`PGSTAT_FILE_ENTRY_NAME`（按名字的变长条目）等，最后是 `PGSTAT_FILE_ENTRY_END` 与 `EOF`。文件头有 `PGSTAT_FILE_FORMAT_ID`，用于检测「这是不是我们这个版本的统计文件」。读取时如果发现标签不认识、kind 不合法、条目类型与 kind 的 `fixed_amount` 不符，就会认为是损坏并走降级路径。

## 机制是什么


统计数据有两类存储形态。**固定数量统计**（如 checkpointer、bgwriter、WAL、archiver 等每类只有一份）直接放在 `pgStatLocal.shmem` 的固定偏移里；**变长统计**（表、索引、函数、数据库等按对象计数的）放在 `dshash` 哈希表加 `dsa` 共享内存段里，每个条目内部再用一把 `LWLock` 保护其数据。后端本地则把增量攒在 `pgStatPending` 里，按需 flush 到共享内存，因此普通执行路径不需要为每次计数去抢共享锁。

读取侧由 GUC `stats_fetch_consistency` 决定：`none` 每次取都重建、`cache` 缓存固定统计、`snapshot` 在开始取时把可变统计整体拷进本进程私有 hash 表，使后续多次读取看到同一批次。本页负责“收集 → flush → 快照 → 落盘/读回”这条链路；具体每个统计种类的计数器含义（如 `pg_stat_activity` 各列、`pg_stat_user_tables` 各列）属于各自的视图语义，不在本页展开，autovacuum 如何消费统计选择候选库也不在本页。

pgstat 的设计围绕三个问题。**收集怎么便宜**：每个后端把增量先记在本地的 `pgStatPending`（无锁、无共享内存访问），只有在事务结束或按需时（`pgstat_report_stat`）才把它 flush 到共享内存；而且非强制 flush 用 `nowait`，抢不到锁就跳过。**读取怎么一致**：`pg_stat_activity` 这类每后端一行、频繁变化的数据用 `st_changecount`（seqlock）让读者乐观地读取、发现撕裂就重试；而对 `pg_stat_user_tables` 这类按对象计数的变长统计，`stats_fetch_consistency = snapshot` 会在读取开始时把整个可变统计拷贝到本进程的私有表里，之后多次读都基于这份副本。**怎么跨重启**：正常关停时 checkpointer 把统计写入一个文件，下次启动读回并删除文件（一次性交接）。这三条分别对应本页的「收集/flush」「快照读取」「落盘/读回」。

## 怎么实现的


1. `pgstat_report_stat(bool force)` 只在没有活跃事务时调用（源码断言 `!IsTransactionOrTransactionBlock()`），因为它要用事务停止时间做节奏判定。先吸收 `pgStatForceNextFlush` 的强制请求；若 `pgStatPending` 为空且 `pgstat_report_fixed` 为假就立刻返回 0，连时钟都不读。
2. 非强制路径用 `GetCurrentTransactionStopTimestamp()` 做时基。若挂起已超过 `PGSTAT_MAX_INTERVAL`（60000ms）则升级为强制；若距上次 flush 不足 `PGSTAT_MIN_INTERVAL`（1000ms）就记录 `pending_since` 并返回 `PGSTAT_IDLE_INTERVAL`（10000ms），让调用方知道下次再来的最早时刻。
3. 真正 flush 时 `nowait = !force`：变长统计走 `pgstat_flush_pending_entries(nowait)`，固定统计则遍历所有 `PgStat_Kind` 调各自的 `flush_static_cb`。`nowait` 的语义是“抢不到共享锁就先跳过”，所以非强制 flush 允许部分成功：一旦 `partial_flush` 为真就保留 `pending_since` 并返回 `PGSTAT_IDLE_INTERVAL`，等下一次再来；全部成功才清 `pending_since` 与 `pgstat_report_fixed`。
4. 会话活动由 `pgstat_report_activity(state, cmd_str)` 写入自己的 `PgBackendStatus`：若 `track_activities` 被关闭，它只做**一次收尾写**——把 `st_state` 置 `STATE_DISABLED` 并清空活动文本、各类起始时间戳与 `wait_event_info`，之后不再更新。开启时先算好待写数据（`len = Min(strlen(cmd_str), pgstat_track_activity_query_size - 1)`、语句起始时间、当前时间），再进临界写。
5. 状态切换时补记时长：旧状态是 `STATE_RUNNING`/`STATE_FASTPATH` 就累加 `pgstat_count_conn_active_time`，是 `STATE_IDLEINTRANSACTION`/`STATE_IDLEINTRANSACTION_ABORTED` 就累加 `pgstat_count_conn_txn_idle_time`，差值来自 `beentry->st_state_start_timestamp` 到当前时间。进入 `STATE_RUNNING` 会把 `st_query_id`/`st_plan_id` 归零，避免把上一条语句的标识当成新语句的。
6. 写入 `beentry` 统一用 `PGSTAT_BEGIN_WRITE_ACTIVITY` / `PGSTAT_END_WRITE_ACTIVITY` 包裹，靠前后各增一次 `st_changecount` 让读取方（`pg_stat_get_activity` 一侧）能识别撕裂读并重试；这是为“一个后端写、任意后端读”的共享状态设计的无锁读协议。
7. `pgstat_build_snapshot()` 仅在 `stats_fetch_consistency = snapshot` 下被调用，且已建好就直接返回。它为每个变长 hash 用 `dshash_seq_init/next` 顺序扫描：跳过属于其它数据库且 `accessed_across_databases` 为假的条目、跳过 `dropped` 条目，为每条目在私有 context 里分配 `pgstat_get_entry_len(kind)` 大小的副本，在 `stats_data->lock` 共享锁下 `memcpy` 整块数据。固定统计随后按 kind 逐个 `pgstat_build_snapshot_fixed()`。
8. `pgstat_build_snapshot_fixed(kind)` 的行为随一致性级别分三支：`none` 每次把 `valid[idx]` 置假强制重建；`cache` 若已 `valid[idx]` 为真直接返回；`snapshot` 下若被重复调用则触发断言，因为快照模式不应二次构建。真正构建走 kind 自己的 `snapshot_cb()`，成功后置 `valid[idx] = true`。
9. 落盘发生在关停路径：`pgstat_before_server_shutdown` 先 `pgstat_report_stat(true)` 把自己挂起的增量刷掉，然后**只在退出码为 0（正常关停）**时置 `shmem->is_shutdown = true` 并调 `pgstat_write_statsfile()`；异常关停不写文件，也不置 shutdown 标记，因为此时无法保证自己是最后退出的进程。源码注释明确这个回调必须由“恰好一个进程”调用，实际是 checkpointer 通过 `before_shmem_exit` 注册的。
10. `pgstat_write_statsfile` 断言调用者是 `B_CHECKPOINTER`（或单用户模式），先把 `stats_fetch_consistency` 强制改成 `none` 以免写盘过程中重建快照，再写临时文件 `PGSTAT_STAT_PERMANENT_TMPFILE`：头部写 `PGSTAT_FILE_FORMAT_ID`，然后对每个 `fixed_amount` 且 `write_to_file` 的 kind 写 `PGSTAT_FILE_ENTRY_FIXED` + kind + 数据；变长条目按 `PgStat_HashKey` 或名字序列化。
11. `pgstat_read_statsfile` 反向恢复：它由 `pgstat_restore_stats()` 在启动早期调用，断言不在 postmaster 里。文件不存在（`ENOENT`）视为“还没有统计”而不是错误，走 `pgstat_reset_after_failure()` 并置 `STATS_DISCARD`；其它 open 失败记 LOG 同样降级。format ID 不匹配、条目类型未知、kind 非法、`fixed_amount` 与条目类型不符、重复 key 等任何异常都记 WARNING 后 `goto error`，最终记 LOG “corrupted statistics file” 并整体丢弃。
12. 恢复时固定统计直接写进 `shmem` 的 `shared_ctl_off + shared_data_off` 偏移或自定义 kind 的 `custom_data[idx]`；变长条目先 `pgstat_alloc_entry_body` 分配 DSA body，再 `dshash_find_or_insert_extended(..., DSHASH_INSERT_NO_OOM)` 插入，失败（OOM）选择 `elog(ERROR)` 而非降级为 WARNING——源码注释说明若降级，环境 OOM 会导致**全部统计被丢弃**，因此宁可报错。名字型条目可通过 `from_serialized_name` 判定“不关心”的条目并 `fseek` 跳过其数据。
13. 读完后必须 `PGSTAT_FILE_ENTRY_END` 之后紧跟 `EOF`，否则按损坏处理；成功路径 `unlink(statfile)` —— 统计文件是一次性交接介质，读完即删，避免下次启动再读到旧内容。最后对所有 kind 调 `finish(status)` 回调，用 `STATS_READ`/`STATS_DISCARD` 告知最终结果。

几个实现上的要点。**节奏控制**：`pgstat_report_stat` 以「事务停止时间」为时基，有最小间隔（约 1 秒）与最大间隔（约 60 秒）的两端：太频繁就等到下次、挂起太久就强制。**固定与变长分开**：固定统计在共享内存固定偏移、更新时只需调 kind 的 `flush_static_cb`；变长统计在 `dshash` 里按键查找条目（可能新建）、在条目自己的锁下更新。**读取路径**：`pgstat_build_snapshot` 对变长统计顺序扫描并复制，`pgstat_build_snapshot_fixed` 则按一致性级别决定是否重建（`none` 置无效、`cache` 已有效就返回、`snapshot` 不允许重复构建）。**写文件**：`pgstat_write_statsfile` 断言调用者是 checkpointer，先把 `stats_fetch_consistency` 改成 `none`（否则写的过程中可能触发重建快照），写临时文件后由 `before_shmem_exit` 的时机保证它是最后写的。**读文件**：`pgstat_read_statsfile` 对「文件不存在」宽容（视为还没有统计），对「文件损坏」宽容（记日志丢弃统计），但对 OOM 报错（因为丢弃损失太大）。

## 一次操作里数据怎么变


以「一张表的统计计数增加，然后被查询、跨重启保留」的过程为例。

一个后端执行对表 `t` 的插入，在执行 `table_tuple_insert` 的路径上会调用 `pgstat_count_heap_insert(rel, 1)` 之类的函数。它**不会**立刻访问共享内存：只是把增量记在该后端本地的 `pgStatPending` 里（按表/索引等对象聚合）。这就是「收集很便宜」的体现：热路径上没有任何共享锁、共享内存写。

事务结束（或者按需）时，某个代码路径调用 `pgstat_report_stat(force)`。它首先确认当前没有活动事务（否则相关的时间节奏无意义）。如果没有挂起的统计、也没有需要上报的固定统计，就直接返回。否则用 `GetCurrentTransactionStopTimestamp()` 做时基：若距上次 flush 还不足 `PGSTAT_MIN_INTERVAL`（约 1 秒）就记下 `pending_since` 并返回一个「下次再来的最早时刻」；若挂起太久（超过 `PGSTAT_MAX_INTERVAL` 约 60 秒）就升级为强制。真正 flush 时，非强制路径传 `nowait = true`：变长统计走 `pgstat_flush_pending_entries`，对每个对象在 `dshash` 里找到条目（必要时新建）、在它的 `LWLock` 下把增量加到共享的计数上；固定统计则调用各种类的 `flush_static_cb` 更新固定偏移。`nowait` 的语义是「抢不到锁就先跳过」—— 所以非强制 flush 可能只成功了一部分（`partial_flush` 为真），那就保留 `pending_since` 下次再来。

当另一个会话查询 `pg_stat_user_tables` 时，视图会调用统计读取函数。如果 `stats_fetch_consistency = snapshot`，它先调用 `pgstat_build_snapshot()`：对每个变长 hash 顺序扫描（`dshash_seq_next`），跳过属于其它数据库且不需要跨库访问的条目、跳过已被删除的条目，为每个条目分配一份私有副本，在条目的共享锁下 `memcpy` 数据；固定统计也逐个拷贝。之后的多次读取都基于这份私有副本，于是看到的是同一个时刻的一致数据（本进程内）。如果设置是 `cache`，固定统计会被缓存（`valid[idx]` 标记）；`none` 则每次都重建。

数据库正常关停时，checkpointer 在退出前（`before_shmem_exit`）调用 `pgstat_before_server_shutdown`：它先 `pgstat_report_stat(true)` 刷掉挂起增量，然后（因为退出码是 0）设置 `shmem->is_shutdown = true` 并调用 `pgstat_write_statsfile()`，把固定统计与变长条目写入临时文件（带格式 ID、每条目类型标签）。下次启动时，`pgstat_restore_stats` 调用 `pgstat_read_statsfile` 把文件读回，恢复共享内存里的统计；读成功后 `unlink` 这个文件（一次性交接介质）。如果文件不存在或损坏，通常降级为「丢弃统计」并记日志，而不是让启动失败。

### 另一个细节：本地 pending 的聚合

`pgStatPending` 是后端本地的一个「待上报列表」。对表/索引这类按对象计数的统计，同一个对象在一次 flush 之前可能被计数很多次，因此本地可以按对象聚合（把多次增量累加在同一个本地项上），到 flush 时只更新共享内存一次。这也是为什么 flush 不是「每计数一次就写共享内存」—— 它把多次计数合并为一次写入。与固定统计不同（固定统计没有再聚合的必要），变长统计的本地聚合尤其能减少争用：一个后端在事务里对同一张表做了 1000 次插入，本地只记 1000 这个总数，flush 时去 shmem 里加一次。

## 边界与常见误解


- **误解：每次计数都会立即更新共享内存。** 不是。后端先把增量攒在本地的 `pgStatPending` 里，按节奏（约 1 秒到 60 秒、或强制、或事务结束时）才 flush 到共享内存；热路径上没有共享锁。
- **误解：flush 必须成功抢到锁才算完成。** 非强制 flush 用 `nowait`，抢不到锁就跳过该条目，允许部分成功（`partial_flush`），保留 `pending_since` 等下一次再试。
- **误解：读取统计时靠一把大锁保证一致。** 读取 `pg_stat_activity` 这类数据用的是 `st_changecount` 的无锁读（seqlock）—— 读者若检测到写者正在修改就重试；而 `stats_fetch_consistency = snapshot` 的一致性是靠「一次性把可变统计拷进本进程的私有表」实现的。
- **误解：统计文件在启动时读完后还留着。** 不会。读成功后 `unlink` 它 —— 统计文件是一次性交接介质，避免下次启动又读到旧内容。
- **误解：异常关停时也会写统计文件。** 不会。只有正常关停（退出码 0）时才写，因为此时无法保证自己是最后退出的进程，写出来的「最终统计」可能不完整、不可信。
- **误解：统计文件损坏就会导致数据库无法启动。** 通常不会：格式不匹配、条目类型未知、重复 key 等异常都会记日志并把统计整体丢弃（`STATS_DISCARD`），启动继续；但读回时如果分配内存失败（OOM），源码选择报错而不是丢弃（因为丢弃会导致全部统计丢失）。
- **误解：`stats_fetch_consistency` 影响的是计数器含义。** 它只影响读取时的策略（`none`/`cache`/`snapshot`），与每个统计计数器表示什么无关。
- **边界**：本页讲统计的存储、flush、快照与文件往返。每个统计种类各列的含义、以及 autovacuum 如何消费统计都不在本页。

## 关键取舍

- 源码事实：`pgstat_report_stat` 非强制路径用返回值的毫秒数（`PGSTAT_IDLE_INTERVAL` = 10000，`PGSTAT_MIN_INTERVAL` = 1000，`PGSTAT_MAX_INTERVAL` = 60000）来指导调用方何时再来，且 flush 抢不到锁时保留 `pending_since` 返回 idle 间隔。架构推论：把“什么时候 flush”做成调用方驱动的建议值，而不是后台线程定时器，让统计上报搭在既有的会话空闲周期上；代价是上报延迟受调用方节奏影响，因此必须靠 `PGSTAT_MAX_INTERVAL` 兜底防止无限堆积，并由 `postgres.c` 在进入 idle 时按返回值设超时。
- 源码事实：`pgstat_report_stat` 在 `!force` 时用 `nowait` 抢锁，允许 `partial_flush` 部分成功；`force` 时断言不可能部分失败。架构推论：普通查询路径不能被统计上报的锁竞争拖慢，宁可这一轮少报一些；而关停/进程退出等强制路径必须完整落地，否则数据丢失。若所有 flush 都阻塞等锁，高并发下统计会成为写入路径的新争用点。
- 源码事实：`pgstat_build_snapshot` 只在 `stats_fetch_consistency = snapshot` 下跑，且把变长条目整块 `memcpy` 到私有 hash 表、固定条目按 kind 缓存 `valid` 位。架构推论：用“每会话拷一份”换取一次查询内多次读取的一致性（避免同一视图不同行来自不同瞬间）；代价是快照内存开销与一次全量拷贝，且写方仍可能在你拷贝中途更新，只能靠条目级共享锁保证单条不撕裂，跨条目一致性靠“同一时间窗”近似。
- 源码事实：`pgstat_read_statsfile` 对 OOM 与重复 key 用 `elog(ERROR)`，但对格式/内容异常只用 WARNING 后整体 `STATS_DISCARD`；`pgstat_before_server_shutdown` 只在 `code == 0` 时写文件并置 `is_shutdown`。架构推论：正常关停才值得信任“我是最后一个退出、共享内存状态完整”，异常关停直接丢弃统计更安全；读取时区分“环境资源不足”（重试也无意义但不应静默丢弃，故报错）与“文件本身不可信”（可安全重置为全零）。
- 源码事实：`pgstat_report_activity` 在 `track_activities` 关闭时只做一次 `STATE_DISABLED` 收尾写，并在状态切换时把时长累加进 `pgstat_count_conn_active_time`/`pgstat_count_conn_txn_idle_time`。架构推论：关闭采样不能让共享条目停在过期状态（否则 `pg_stat_activity` 会长期显示一个虚假的 active 会话），也不能丢掉已经发生的累计时长，因此在“关掉”这一刻做最后一次结算；代价是该函数必须记住旧状态与起始时间，并依赖 `st_changecount` 协议让读方看到一致结果。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/activity/pgstat.c` | `pgstat_report_stat` | 后端增量统计的 flush 调度：按 min/max 间隔与强制标记决定是否上报，用 nowait 抢锁允许部分成功，并返回下次建议时刻。 |
| `src/backend/utils/activity/pgstat.c` | `pgstat_build_snapshot` | 按 `stats_fetch_consistency` 建立一致视图：扫描各变长 hash 拷入私有 hash，再构建固定统计，供一次查询内多次读取复用。 |
| `src/backend/utils/activity/pgstat.c` | `pgstat_read_statsfile` | 启动时从统计文件恢复：校验 format ID 与条目布局，把固定统计写入共享内存固定偏移、把变长条目插入 dshash，异常则整体丢弃并重置。 |
| `src/backend/utils/activity/backend_status.c` | `pgstat_report_activity` | 维护本会话的 `PgBackendStatus`：写状态与活动文本、结算上一状态的持续时长、按 `st_changecount` 协议让读方安全读取。 |

- `src/backend/utils/activity/pgstat.c`：`pgstat_report_stat`、`pgstat_build_snapshot`、`pgstat_build_snapshot_fixed`、`pgstat_write_statsfile`、`pgstat_read_statsfile`、`pgstat_flush_pending_entries`。
- `src/backend/utils/activity/backend_status.c`：`pgstat_report_activity`、`pgstat_begin_activity_write`/`pgstat_end_activity_write`（`st_changecount` 协议）。
- `src/backend/utils/activity/pgstat_*.c`：各统计种类（table、index、function、database、checkpointer、bgwriter、wal、archiver 等）的 flush/snapshot 回调。
- `src/include/utils/pgstat_internal.h`：`PgStat_Kind`、`PgBackendStatus`、`PgStat_HashKey` 等结构。
- `src/backend/postmaster/checkpointer.c`：注册 `before_shmem_exit(pgstat_before_server_shutdown)`。

## 与主核 / AI 的关系


主核没有 PostgreSQL 这种“共享内存固定统计 + dshash 变长统计 + 会话私有快照 + 关停落盘”的运行统计体系，也没有 `pg_stat_activity` 这类会话状态共享条目。可借鉴的是把高频计数留在本地、按间隔批量 flush，并读侧显式区分 `none`/`cache`/`snapshot` 三档一致性；不要把它当作主核已有的指标系统。

运行统计系统是「做什么都要记账，但不能让记账变慢」的经典工程问题。PostgreSQL 的解法是分层：本地缓冲、定时/按需 flush、共享内存分区（固定与变长）、读侧的一致性策略（seqlock 与私有快照）、以及关停时的落盘与启动时的读回。对自研内核的启发是：计数器收集要尽量不进入共享临界区（每核/每进程本地累加再合并），读取一致性可以用快照式拷贝，而跨重启的持久化要注意「谁是最后一个退出的进程」这类时机问题。

## 参考


- [PostgreSQL 文档：监控数据库活动](https://www.postgresql.org/docs/current/monitoring-stats.html) —— 说明统计视图、`pg_stat_activity` 与会话状态字段。
- [PostgreSQL 文档：统计收集器配置](https://www.postgresql.org/docs/current/runtime-config-statistics.html) —— 说明 `track_activities`、`stats_fetch_consistency` 等参数语义。
- [PostgreSQL 官方源码：pgstat 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/activity/pgstat.c) —— 支撑 flush 节奏、快照构建与统计文件读写事实。

- [PostgreSQL 源码：pgstat.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/activity/pgstat.c)
- [PostgreSQL 文档：监控统计收集器](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [PostgreSQL 源码：backend_status.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/activity/backend_status.c)

