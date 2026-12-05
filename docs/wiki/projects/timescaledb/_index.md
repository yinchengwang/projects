---
project: timescaledb
page_type: overview
display_name: TimescaleDB
repo: https://github.com/timescale/timescaledb
license: NOASSERTION
language: C
stars: 23888
stars_as_of: 2026-11-22
refs:
  - path: src/dimension.h
    symbols: [Hyperspace, DimensionSlice]
  - path: src/chunk.c
    symbols: [chunk_collision_resolve]
  - path: src/planner/expand_hypertable.c
    symbols: [ts_plan_expand_hypertable_chunks]
  - path: tsl/src/compression/compression.c
    symbols: [RowCompressor]
---

## 一句话职责

TimescaleDB 是 PostgreSQL 的时序扩展：它不造数据库，只在宿主的 catalog、planner、executor 与后台进程框架上加一层「按时间切块的超表」语义。

## 机制是什么

**盘点范围（`.cache/repos/timescaledb`，codeload tar 全量）：3,321 个文件、约 101.5 万行。**

按顶层目录：`src/` 276 文件 / 95,931 行（Apache-2.0 部分，其中 `.c`+`.h` 251 / 95,158）、`tsl/` 2,198 / 727,057（Timescale License 部分，其中 `tsl/src/` 281 / 91,252、`tsl/test/` 1,914 / 635,475）、`sql/` 190 / 14,088（`.sql` 与 `.sql.in` 共 187 / 13,695）、`test/` 466 / 154,102、`docs/` 10 / 1,873。

`src/` 顶层放 114 个核心文件（45,686 行），子目录：`ts_catalog/` 27 / 11,625、`nodes/` 18 / 10,343、`planner/` 8 / 6,039、`bgw/` 15 / 4,660、`import/` 24 / 3,919、`loader/` 20 / 3,747、`telemetry/` 11 / 2,696、`ts_stats/` 7 / 1,937、`net/` 11 / 1,809、`with_clause/` 9 / 1,525、`adts/` 6 / 811、`compat/` 1 / 845、`bgw_policy/` 5 / 289。

`tsl/src/` 的四个大块：`compression/` 98 / 35,139、`nodes/` 102 / 25,936、`continuous_aggs/` 32 / 14,324、`bgw_policy/` 21 / 5,886，另有 `import/` 10 / 3,221。

**两处许可分界必须记清**：`src/` 是 Apache-2.0，`tsl/src/` 是 Timescale License；跨许可调用统一走 `ts_cm_functions` 函数指针表（`src/cross_module_fn.h`），所以只含 Apache 代码的二进制可以在拿到许可后动态加载 tsl 部分。`tsl/src/README.module.md` 把这套机制写成了一节「Cross License Functions」，并规定新增跨模块函数的三步：加结构体成员、加 `ts_cm_functions_default` 的兜底、在 `tsl/src/init.c` 的 `tsl_cm_functions` 里覆盖。

TimescaleDB 的全部设计都可以还原成一句话：**它只能在别人家的数据库上加语义**。因此 10 篇机制页按「扩展从哪里接进去」组织成五组：

- **A 超表与分块**：`Hyperspace` / `Dimension` / `DimensionSlice` 描述分区坐标系，chunk 是坐标系里的超立方体。
- **B 查询规划挂钩**：`_PG_init` 挂四个 planner 钩子，把超表展开成 chunk 的 `Append`；SkipScan 在 `create_upper_paths` 上再插一层 CustomScan。
- **C 时间函数与补洞**：`time_bucket` 是纯 C 标量函数家族；`gapfill` 是 executor 侧 CustomScan。
- **D 连续聚合与压缩**：失效日志 + 失效阈值 + 三事务刷新；压缩是按 `segmentby` 切批后逐列交给算法回调。
- **E 后台作业与策略**：`bgw/scheduler.c` 每库一个调度进程；四类 policy 只是 jobs 表里的记录。

## 怎么实现的

本文按五组展开 10 篇机制页。

**A 超表与分块。** `Hyperspace` 那篇讲 `DimensionType` 的开维（按需生成切片）与闭维（预切固定片数）之分、`calculate_open_range_default` 与 `calculate_closed_range_default` 的溢出保护、`DEFAULT_CHUNK_TIME_INTERVAL` 为何是七天，以及 `ts_hypertable_create_from_info` 里「拿 `AccessExclusiveLock` 之后再复验」的加锁纪律。`Chunk` 那篇讲 `chunk_collision_resolve` 的两道扫描（先对齐后碰撞）、`ChunkStub` 的「部分切片」表示、`chunk_choose_table_name` 的 `NAMEDATALEN` 检查，以及「先算完立方体再建表」的顺序理由。

**B 查询规划挂钩。** 钩子链那篇讲 `_PG_init` 的顺序与 `cleanup_on_pg_proc_exit` 的严格互反、四个 planner 钩子的分工、`expand_all_hypertables` 为何要在 `set_rel_pathlist` 里展开**所有**超表，以及 `ts_hypertable_restrict_info_get_chunks` 如何用 `dimension_restrict_info_is_trivial` 把无约束维挤出数组。SkipScan 那篇讲 `u × log k` 的复杂度判据、`Issue #10758` 的 gating qual 早退、`SkipScanStage` 状态机如何反复改写同一个 `ScanKey`，以及「首次 rescan 免费」的细节。

**C 时间函数与补洞。** `time_bucket` 那篇讲 `TIME_BUCKET_TS` 宏里两次 `TMODULO` 与「C99 向零截断」的注释、`DEFAULT_ORIGIN` 选周一的原因、月桶如何归约成整数取模，以及时区分支对 DST 的两处修补（issue #7059 与 #9136）。GapFill 那篇讲「标记函数 + 执行期节点」两段式、`GapFillFetchState` 的状态机图、`gapfill_exec` 六条判断的顺序，以及 LOCF 换组必须重置缓存。

**D 连续聚合与压缩。** cagg 那篇讲部分聚合状态、两层失效日志、阈值「只增不减」的单调水位线、`[start, end)` 与闭区间的端点混用，以及为什么刷新必须拆成三个事务。压缩那篇讲 8 种算法的稳定编号（`StaticAssertStmt` 钉死磁盘格式）、`RowCompressor` 的切批三判断、`segment_info_datum_is_in_group` 的「NULL 等于 NULL」语义，以及批级元信息（min/max、bloom1、first/last）如何让扫描跳过整批。

**E 后台作业与策略。** 调度器那篇讲「每库一个调度器」的版本隔离理由、崩溃计数为何是保守的高估（启动前提交、结束后撤销）、`MAX_INTERVALS_BACKOFF 5` 与 `MAX_FAILURES_MULTIPLIER 20` 两个上限、`[-0.125, 0.125]` 的抖动，以及 `StartTransactionCommand` 偷走内存上下文这个坑。策略那篇讲 `_add` / `_check` / `_proc` / `_execute` / `_read_and_validate_config` 的五段式分层、`bgw_policy_chunk_stats` 的进度表作用，以及 `enable_fast_restart` 如何把「一次一个 chunk」串成「连续处理」。

## 关键取舍

**源码事实：** 上述机制均可在本仓源码里逐行对上：`src/dimension.h` 的 `DimensionType` 与 `DEFAULT_CHUNK_TIME_INTERVAL`、`src/chunk.c` 的 `do_dimension_alignment` 与 `do_collision_resolution`、`src/planner/planner.c` 的 `_planner_init` 四个钩子赋值、`src/time_bucket.c` 的 `TIME_BUCKET_TS` 宏、`tsl/src/nodes/skip_scan/README.md` 的复杂度推导、`tsl/src/continuous_aggs/README.md` 的三事务说明、`tsl/src/compression/README.md` 的算法清单、`src/bgw/README.md` 的崩溃计数解释。

**架构推论：** 扩展的优化上限由「宿主暴露的钩子」决定，而不是由扩展的聪明程度决定。TimescaleDB 不能在 btree 搜索代码里做跳跃（SkipScan 只能套 CustomScan 反复 rescan）、不能改代价模型（只能给 `skip_scan_run_cost_multiplier` 这种人工旋钮）、不能在崩溃后写库（只能靠「启动前提交」推断崩溃次数）。每一条都对应一处「本可以更好但做不到」。

**而有一处主核明显更强：** 一致性边界。`engine/db/` 是自研内核，catalog/WAL/MVCC/缓冲池/B-tree 全在自己手里，`engine/db/src/modalities/ts/` 的时序模态用 `dod.c` / `gorilla.c` / `rle.c` 三件套做列存压缩、用 `ts_prune.c` 按分区窗口裁剪、用 `ts_ttl.c` 做分区过期、用 `ts_seal.c` 封窗；「过期」与「封窗」是分区自身的属性，写进同一条 WAL 事务即可。TimescaleDB 在功能宽度（连续聚合、SkipScan、gapfill、四类策略、压缩 DML）上明显更成熟，但它必须把刷新拆成三事务、把崩溃次数做保守推断、把删除做成外部作业加进度表——**功能更宽，边界更含糊**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/dimension.h` | `Hyperspace` / `Dimension` / `DimensionSlice` | 分区坐标系 |
| `src/chunk.c` | `chunk_collision_resolve` | 超立方体切分与碰撞消解 |
| `src/hypertable.c` | `ts_hypertable_create_from_info` | 建超表的完整检查链 |
| `src/planner/planner.c` | `timescaledb_planner` / `_planner_init` | 四个 planner 钩子的挂载与入口 |
| `src/planner/expand_hypertable.c` | `ts_plan_expand_hypertable_chunks` | 超表展开成 chunk 的 Append |
| `src/hypertable_restrict_info.c` | `ts_hypertable_restrict_info_get_chunks` | 规划期 chunk 排除 |
| `src/time_bucket.c` | `TIME_BUCKET_TS` / `ts_time_bucket_by_type` | 全部桶化算术与动态分发 |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_exec` / `skip_scan_switch_stage` | 跳跃扫描执行与 ScanKey 改写 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_exec` | 补洞主循环与状态转移 |
| `tsl/src/continuous_aggs/invalidation.c` | `cut_invalidation_along_refresh_window` | 失效区间按刷新窗口切分 |
| `tsl/src/compression/compression.c` | `RowCompressor` / `row_compressor_process_ordered_slot` | 切批与逐列压缩 |
| `src/bgw/scheduler.c` | `ts_bgw_scheduler_process` | 每库一个的调度主循环 |
| `tsl/src/bgw_policy/job.c` | `policy_reorder_execute` | 四类策略的统一执行形态 |
| `src/cross_module_fn.h` | `CrossModuleFunctions` | Apache / Timescale 双许可的函数指针表 |

## 参考

- [TimescaleDB 源码仓库](https://github.com/timescale/timescaledb)
- [TimescaleDB 官方文档](https://docs.timescale.com/)
- [TimescaleDB：超表与 chunk 概念](https://docs.timescale.com/use-timescale/latest/hypertables/)
- [TimescaleDB：连续聚合](https://docs.timescale.com/use-timescale/latest/continuous-aggregates/)
- [PostgreSQL 文档：扩展与钩子](https://www.postgresql.org/docs/current/extend.html)

## 与主核 / AI 的关系

**「扩展式时序」与「自研内核」的取舍，可以归纳成四组对照。**

**其一，对象是什么。** TimescaleDB 的 chunk 是真实的 PostgreSQL 表：有 Oid、有 `relfilenode`、能被 `VACUUM`、能被 `pg_dump`、有独立权限与索引。代价是每建一个 chunk 要写 `pg_class` / `pg_attribute` / `pg_index` / `pg_constraint` 加上 TimescaleDB 自己的三张表，开销直接计入插入延迟。主核 `engine/db/` 的分区是 `ts_dir` 里的目录条目，建分区不碰系统表、不重建索引，代价是分区不能单独 `SELECT`、不能单独 `VACUUM`、没有独立权限粒度。**这条分界线是「SQL 可见性」**：选了可见就继承 PG 的一切（含成本），选了不可见就得自己补运维面。

**其二，优化能改到哪一层。** TimescaleDB 必须借钩子：`set_rel_pathlist` 展开超表、`create_upper_paths` 插 SkipScan、`ProcessUtility` 拦 DDL。它不能改 btree 搜索、不能改代价模型，所以「跳跃」只能靠外层反复 `ExecReScan`，「代价不匹配」只能靠 GUC 人工调。主核的 `query/exec_cost.c` 与 `index/btree.c` 都是自己的，同一个优化可以做到常数更小；但主核没有 PG 成熟的 `Path`/`PathKeys`/`EquivalenceClass` 体系，等价的优化要自己造——**自由度与成熟度是一对不可兼得的东西**。

**其三，一致性边界在哪。** 这是差距最大的一处。TimescaleDB 的 cagg 刷新必须拆成三个事务、崩溃计数只能保守高估、失效区间必须靠「扩到桶边界」与「阈后不记」来控制写放大——全都因为**它不能在宿主的事务/WAL 边界之外做事**。主核有自持的 `wal_append_xid` 与 `mvcc_visible`，能把「数据页 + 目录页 + 作业状态」放进同一个 WAL 事务，能把「过期」做成 `ts_ttl_expire` 这样的分区属性而不需要外部进度表。**自研内核能把语义写进 WAL，扩展只能把语义写进启发式。**

**其四，可观测性谁更强。** 这一面 TimescaleDB 并不弱：`bgw_job` / `bgw_job_stat` / `bgw_policy_chunk_stats` 三张表让「哪个作业上次何时跑的、成功还是失败、处理了多少 chunk」可查，`pgstat_report_activity` 让调度器在 `pg_stat_activity` 里可见。但它缺的是**决策理由**：chunk 排除了几个、因为哪条条件排除、SkipScan 为什么没被选中，这些只能从 `EXPLAIN` 的计划形状反推，或靠 `ts_guc_debug_skip_scan_info` 这类零散调试 GUC。主核的 `exec_explain` 与 `catalog_stats.c` 在这一点上更整齐。

**对 agent 工程的五条启示。** 其一，**先问「我能改到哪一层」再谈优化**：可行集是宿主给的，不是自己想的。其二，**不可原子的事实要用保守推断**：预留中间状态、接受偏差朝安全侧偏（宁多算崩溃、不少算）。其三，**压缩/缓存类机制必须配元信息**：批级 min/max 与 bloom1 才是压缩换性能的关键，光有压缩率没用。其四，**窗口语义的端点归属写进注释**：`[start, end)` 与闭区间的混用是这类 bug 的第一来源，TimescaleDB 里到处 `- 1` / `MIN(... - 1, ...)` 就是这个代价。其五，**用独立状态表达「没有约束」**（`dimension_restrict_info_is_trivial`），比用哨兵值省下的是每一次判断的成本。
