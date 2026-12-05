---
project: timescaledb
feature: automation-policies
title: 保留/压缩/重排/刷新四类自动化策略
page_type: feature
schema_version: 1
refs:
  - path: tsl/src/bgw_policy/retention_api.c
    symbols: [policy_retention_add, policy_retention_execute, policy_retention_proc]
  - path: tsl/src/bgw_policy/compression_api.c
    symbols: [policy_compression_add, policy_compression_check, policy_recompression_execute, policy_compression_get_maxchunks_per_job, validate_compress_chunks_hypertable]
  - path: tsl/src/bgw_policy/reorder_api.c
    symbols: [policy_reorder_add, policy_reorder_execute, policy_reorder_proc]
  - path: tsl/src/bgw_policy/continuous_aggregate_api.c
    symbols: [policy_refresh_cagg_add, policy_refresh_cagg_execute, policy_refresh_cagg_proc, policy_refresh_cagg_check]
  - path: tsl/src/reorder.c
    symbols: [tsl_reorder_chunk, reorder_chunk, tsl_move_chunk]
  - path: src/bgw_policy/chunk_stats.c
    symbols: [ts_bgw_policy_chunk_stats_record_job_run, ts_bgw_policy_chunk_stats_find]
---
## 一句话职责

把「删旧数据、压旧 chunk、按索引重排、刷新连续聚合」四种运维动作包装成 `bgw_job` 表里的一行策略记录，并记录每个 chunk 被哪个作业处理过。

## 机制是什么

TimescaleDB 的四类自动化策略（retention / compression / reorder / continuous aggregate refresh）在实现上是**同一个东西的四种配置**：它们都是 `_timescaledb_config.bgw_job` 表里的一行，区别只在 `proc_name` / `check_name` 指向哪个函数、`config` JSONB 里放什么参数。

这不是抽象洁癖，而是必然结果：扩展不能改 PG 的 scheduler，所以「周期性做某事」的唯一表达方式就是「在 jobs 表里插入一行」。`bgw_policy` 这一层就是把「用户语义」翻译成「作业行」的适配层。

四类策略的语义分别是：

- **retention**：`drop_after` 之外的数据删掉。它调 `ts_chunk_drop_chunks_by_boundary`，本质上就是 `drop_chunks`。
- **compression**：`compress_after` 之外的 chunk 压缩。它一次只压有上限的 chunk 数（`policy_compression_get_maxchunks_per_job`），避免单次作业跑太久。
- **reorder**：按某个索引把 chunk 重排（等价于 PG 的 `CLUSTER`，但按 chunk 逐个做）。它调 `tsl_reorder_chunk`。
- **cagg refresh**：刷新连续聚合的某个时间窗口。

四者都遵守同一套「三段式」函数命名约定，这套约定本身是这一层的核心抽象：

| 后缀 | 语义 | 例子 |
|---|---|---|
| `_add` | 建策略（写 jobs 表 + 校验参数） | `policy_retention_add` |
| `_check` | 参数合法性校验（供 add 与 ALTER 复用） | `policy_compression_check` |
| `_proc` | **作业入口**，被调度器调用 | `policy_reorder_proc` |
| `_execute` | 真正干活（被 `_proc` 调用） | `policy_retention_execute` |
| `_read_and_validate_config` | 解析 JSONB 配置并做二次校验 | `policy_retention_read_and_validate_config` |

这套分层让「配置校验」与「执行」彻底分开：`_check` 在 `add` 时跑一遍，`_read_and_validate_config` 在每次执行时再跑一遍——**因为配置可能在两次执行之间被 `ALTER` 改坏**，或者数据库刚从别的版本升级上来。

**chunk 级别的「处理过没有」是一张额外的表。** `_timescaledb_catalog.bgw_policy_chunk_stats` 记录 `(job_id, chunk_id, num_times_job_run, last_time_job_run, last_finish)`。这张表解决的问题是：调度器只知道「这个作业该跑了」，不知道「该处理哪个 chunk」。有了它，策略能实现「每轮只处理一个最老的未处理 chunk，处理完记一笔」——**把「一次做完」变成「每次做一点」**。

## 怎么实现的

**写入侧（建策略）。** 以 `policy_retention_add` 为例（`retention_api.c`），它先做三个前置检查：`ts_feature_flag_check(FEATURE_POLICY)`（许可检查）、`TS_PREVENT_FUNC_IF_READ_ONLY()`（只读模式拒绝）、以及参数非空。然后它**不像 `policy_retention_execute` 那样直接干活**，而是用 `policy_config_create_common` 之类的辅助把 `proc_name` 设成 `policy_retention_proc`、`check_name` 设成 `policy_retention_check`，把 `drop_after` 等参数写进 JSONB，最后 `ts_bgw_job_insert_relation(...)` 插一行。

`policy_reorder_add` 里有个细节值得记：它调 `ts_bgw_job_validate_timezone`、解析 `initial_start`，并**把 `fixed_schedule` 设成 `!PG_ARGISNULL(3)`**——也就是说「用户给了 `initial_start` 就对齐时间槽，没给就漂移」。这是一个用参数存在性编码语义的例子。

**校验侧。** `policy_compression_check` 与 `validate_compress_chunks_hypertable` 要处理「`compress_after` 的类型必须与分区列类型匹配」这个问题。`validate_compress_after_type` 的逻辑是：

```c
if (IS_INTEGER_TYPE(partitioning_type)) {
    Oid now_func = ts_get_integer_now_func(dim, false);
    if (!IS_INTEGER_TYPE(compress_after_type) && OidIsValid(now_func))
        expected_type = partitioning_type;
}
else if (compress_after_type != INTERVALOID)
    expected_type = INTERVALOID;
if (OidIsValid(expected_type))
    ereport(ERROR, ... "unsupported compress_after argument type, expected type : %s" ...);
```

也就是：整数分区列 + 有 `now_func` 时，`compress_after` 也必须是整数；否则必须是 `INTERVAL`。这个判据是「`now()` 能不能参与减法」的直接推论。

`policy_refresh_cagg_check` 还有一条额外的规则：`policy_refresh_cagg_check_for_overlaps` 与 `policy_refresh_cagg_check_if_last_policy` 会检查同一个 cagg 上的多个刷新策略**窗口是否重叠**。这直接连到 d01 里讲的 `apply_extend`：如果不是最后一个策略，刷新窗口需要外扩半桶，否则相邻策略之间的半桶没人管。

**执行侧（`_proc` 到 `_execute`）。** `policy_retention_proc` 是极薄的一层：

```c
if (PG_NARGS() != 2 || PG_ARGISNULL(0) || PG_ARGISNULL(1)) PG_RETURN_VOID();
ts_feature_flag_check(FEATURE_POLICY);
TS_PREVENT_FUNC_IF_READ_ONLY();
policy_retention_execute(PG_GETARG_INT32(0), PG_GETARG_JSONB_P(1));
PG_RETURN_VOID();
```

`job_id` 与 `config` 两个参数是调度器的统一接口——所有策略的 `_proc` 签名完全一致，因为它被存成 `proc_name` 由调度器按名调用。这是「策略即数据」的必然结果：调度器不需要认识具体的策略类型。

`policy_retention_execute` 自身也很短：

```c
policy_retention_read_and_validate_config(config, &policy_data);
verbose_log = policy_get_verbose_log(config);
if (verbose_log)
    log_retention_boundary(LOG, &policy_data, "applying retention policy to hypertable");
ts_chunk_drop_chunks_by_boundary(policy_data.object_relid, policy_data.boundary,
                                 policy_data.boundary_type, policy_data.use_creation_time);
return true;
```

注意 `policy_retention_read_and_validate_config` 里有一段**反向查找**：

```c
/* We need to do a reverse lookup here since the given hypertable might be
   a materialized hypertable, and thus need to call drop_chunks on the
   continuous aggregate instead. */
cagg = ts_continuous_agg_find_by_mat_hypertable_id(hypertable->fd.id, true);
```

也就是说，如果用户给 `add_retention_policy` 传的是 cagg 的物化超表 id，要换成用户视图的 relid 再删——**否则会删掉内部表而留下视图**。

**chunk 级进度。** `policy_reorder_execute` 展示了「一次一个 chunk」的完整模式：

1. `policy_reorder_read_and_validate_config(config, &policy)`（内含 `check_valid_index`：索引不存在报 `"reorder index not found"`，索引不在这个超表上报 `"invalid reorder index"` 并提示 `"The reorder index must by an index on hypertable ..."`——注意那个 `by` 是源码里的笔误）；
2. `ts_hypertable_permissions_check(policy.hypertable->main_table_relid, GetUserId())`；
3. `chunk_id = get_chunk_id_to_reorder(job_id, policy.hypertable)`，它实际调的是 `ts_dimension_slice_oldest_valid_chunk_for_reorder(job_id, dim_id, REORDER_SKIP_RECENT_DIM_SLICES_N)`——**跳过最近 N 个切片**，避免重排正在写入的 chunk；
4. 若 `chunk_id == -1` 就 `NOTICE` / `"no chunks need reordering for hypertable %s.%s"` 并 **返回 true**（`true` 表示成功，不能返回 false 触发退避）；
5. 权限不够时打 `WARNING` 并**仍然记一笔 chunk_stats**——注释解释了原因：「A chunk owned by another role, e.g., an attached table, cannot be reordered by the job owner. Record the run for it anyway so the policy moves on to the next chunk instead of failing on this one every time.」这是「跳过而不是卡住」的纪律；
6. 真正重排后 `ts_bgw_policy_chunk_stats_record_job_run(job_id, chunk_id, ts_timer_get_current_timestamp())`；
7. 如果还有下一个可重排 chunk，调 `enable_fast_restart(job_id, "reorder")`。

第 7 步的 `enable_fast_restart` 是个聪明的小机制：它把 `next_start` 设成 `last_start`（或当前事务时间），于是调度器下一轮立刻再启一次——**用一个 chunk 一次的执行模式，却能得到「连续处理直到清空」的效果**，同时每处理一个 chunk 就提交一次，锁持有时间极短。注释写「the %s job is scheduled to run again immediately」并打 `DEBUG1`。

`ts_bgw_policy_chunk_stats_record_job_run` 的实现是「有就更新、没有就插入」：先按 `(job_id, chunk_id)` 扫，找到就 `num_times_job_run++` 并更新 `last_time_job_run`；找不到就插入新行。`ts_bgw_policy_chunk_stats_find` 是读取侧，供策略判断「这个 chunk 处理过没有」。

## 关键取舍

**源码事实：** 四类策略的 `_proc` / `_check` / `_execute` 分层在四个 `*_api.c` 里一致；`policy_retention_proc` 里 `if (PG_NARGS() != 2 || PG_ARGISNULL(0) || PG_ARGISNULL(1)) PG_RETURN_VOID();` 是所有 `_proc` 共同的入口守卫；`job.c` 里 `policy_reorder_execute` 有注释「Record the run for it anyway so the policy moves on to the next chunk instead of failing on this one every time」；`get_chunk_id_to_reorder` 调 `ts_dimension_slice_oldest_valid_chunk_for_reorder(job_id, ..., REORDER_SKIP_RECENT_DIM_SLICES_N)`；`enable_fast_restart` 里写 `ts_bgw_job_stat_set_next_start(job_id, job_stat->fd.last_start != DT_NOBEGIN ? job_stat->fd.last_start : GetCurrentTransactionStartTimestamp())`；`policy_retention_read_and_validate_config` 里有一整段注释解释为何要对物化超表做反向查找。

**架构推论：** 「策略即 jobs 表的一行」把扩展性做到了极致：新增一类策略不需要改调度器，只需要新写 `_proc` / `_check` 两个函数并插一行。代价是**调度器对策略语义完全无知**——它只按 `proc_name` 调函数，任何「策略之间的协调」（比如 cagg 刷新窗口重叠检测）都必须在策略层自己实现。

**架构推论：** `_check` 与 `_read_and_validate_config` 各校验一次，看似重复，实则是两个不同的信任边界：前者防「用户写错」，后者防「配置漂移」（ALTER、升级、手工改表）。这种「每个入口都重新校验」的纪律在多租户/可升级系统里是必需的。

**架构推论：** 「一个 chunk 一次 + `enable_fast_restart`」是**用调度开销换短事务**。一次做完所有 chunk 意味着一个长事务、长锁、崩溃后全部重来；一个一次则每步可提交、可中断、可观察，代价是每轮都有调度延迟（1 秒级）。对「可以慢慢做」的运维动作，后者明显更优。

**架构推论：** 「跳过失败而不是卡住」是运维型作业的正确默认。`policy_reorder_execute` 对权限不足的 chunk 记日志、记进度、继续下一个，避免了「一个坏 chunk 卡死整个策略」。这个模式值得所有批处理系统抄。

**而有一处主核明显更强：** 保留策略不需要外部表记进度。。 主核 `engine/db/` 的时序模态把 TTL 做成存储层的 `ts_ttl_expire`——过期检查在读路径上触发，按分区窗口判断「这个分区整体过期了吗」，判定与执行在同一个函数里，**不需要 `bgw_policy_chunk_stats` 这样一张表来记「处理过没有」**，因为「过期」是分区自身的属性而不是「作业处理历史」的推断。TimescaleDB 需要额外的进度表，恰恰因为它把「删除」表达成了外部作业，而非数据生命周期的一部分——**这是「扩展式运维」与「存储层生命周期」的结构差异**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsl/src/bgw_policy/retention_api.c` | `policy_retention_add` | 建保留策略（写 jobs 行） |
| `tsl/src/bgw_policy/retention_api.c` | `policy_retention_execute` | 调 `drop_chunks` |
| `tsl/src/bgw_policy/retention_api.c` | `policy_retention_proc` | 调度器入口（统一两参数签名） |
| `tsl/src/bgw_policy/compression_api.c` | `policy_compression_add` / `policy_compression_check` | 建压缩策略与参数校验 |
| `tsl/src/bgw_policy/compression_api.c` | `validate_compress_chunks_hypertable` | 校验超表可压缩 |
| `tsl/src/bgw_policy/compression_api.c` | `policy_compression_get_maxchunks_per_job` | 单次作业的 chunk 上限 |
| `tsl/src/bgw_policy/compression_api.c` | `policy_recompression_execute` | 压缩作业实际执行 |
| `tsl/src/bgw_policy/reorder_api.c` | `policy_reorder_add` / `policy_reorder_execute` / `policy_reorder_proc` | 重排策略三段式 |
| `tsl/src/bgw_policy/continuous_aggregate_api.c` | `policy_refresh_cagg_add` / `_check` / `_execute` / `_proc` | cagg 刷新策略 |
| `tsl/src/reorder.c` | `tsl_reorder_chunk` | SQL 可调的重排入口 |
| `tsl/src/reorder.c` | `reorder_chunk` | 重排主流程（权限、索引、swap） |
| `tsl/src/reorder.c` | `tsl_move_chunk` | 把 chunk 移到别的表空间 |
| `src/bgw_policy/chunk_stats.c` | `ts_bgw_policy_chunk_stats_record_job_run` | 记录「该 chunk 被该作业跑过」 |
| `src/bgw_policy/chunk_stats.c` | `ts_bgw_policy_chunk_stats_find` | 读取处理历史 |

## 参考

- [TimescaleDB 源码：bgw_policy 目录](https://github.com/timescale/timescaledb/tree/main/tsl/src/bgw_policy)
- [TimescaleDB 源码：reorder.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/reorder.c)
- [TimescaleDB 源码：chunk_stats.c](https://github.com/timescale/timescaledb/blob/main/src/bgw_policy/chunk_stats.c)
- [TimescaleDB 官方文档：数据保留策略](https://docs.timescale.com/use-timescale/latest/data-retention/create-a-retention-policy/)
- [TimescaleDB 官方文档：压缩策略](https://docs.timescale.com/use-timescale/latest/compression/compression-policy/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：运维自动化这件事，一个做成了「外部作业」，一个做成了「数据生命周期」。**

TimescaleDB 的四类策略全部是 `bgw_job` 表里的行，由独立的后台进程按时触发。这个模型的必然产物是：需要**额外的进度表**（`bgw_policy_chunk_stats`）来回答「哪个 chunk 处理过了」；需要 `REORDER_SKIP_RECENT_DIM_SLICES_N` 这样的常量来避免碰正在写的 chunk；需要 `enable_fast_restart` 把「一次一个」串成「连续处理」。这些都是**把生命周期外置之后必须补的胶水**。

主核 `engine/db/` 的时序模态把这些做成存储层属性：`ts_ttl_expire` 在 `ts_ttl.c` 里按分区判断「整体过期」并回收页（`ts_ttl_release_pages`），`ts_seal` 按写入节奏封窗。这里没有「作业」概念，因此不需要进度表、不需要跳过最近切片、不需要快速重启——**「过期」是分区自身的属性，不是作业处理历史的推断结果**。

**第二处差别在「跨角色权限」。** TimescaleDB 的 `policy_reorder_execute` 要处理「chunk 属主不是作业属主」这种情况，做法是打 `WARNING` 并记一笔进度继续下一个。主核没有 SQL 层的属主概念，`ts_ttl` 只看分区窗口，不存在这个分支。

**第三处差别在「策略之间的协调」。** cagg 刷新策略要检查窗口重叠、要判断「是不是最后一个策略」来决定是否外扩半桶，这些协调逻辑全在 `continuous_aggregate_api.c` 里手写。主核没有多策略共存的需求，因为它的生命周期是单一路径（封窗 → TTL）。

**第四处差别在「可观测性上的互补」。** TimescaleDB 有 `bgw_job` / `bgw_job_stat` / `bgw_policy_chunk_stats` 三张表，能让用户查「哪个作业上次什么时候跑的、成功还是失败、处理了多少 chunk」——这一面比主核强。主核需要自己在 `catalog_stats.c` 里补对应的统计才能达到同等可观测性。

对 agent 工程的启示有五条。其一，**把运维动作表达成数据**（jobs 表 + JSONB 配置）比写死代码灵活，但代价是「语义无知」——调度器不懂策略，协调必须自己写。其二，**一次一小步 + 立即重排**是批处理的最佳默认：短事务、可中断、可观察。其三，**跳过失败项而不是卡住**：记日志、记进度、继续下一个，这是运维作业能长期跑下去的前提。其四，**每个入口都重新校验配置**：`_check` 防写错，`_read_and_validate_config` 防漂移，两道都要。其五，**进度表是「外置生命周期」的必然代价**：如果能让「过期」成为数据自身的属性，就不需要这张表——这是自研内核相对扩展的结构性优势。
