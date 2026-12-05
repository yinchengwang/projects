# -*- coding: utf-8 -*-
"""TimescaleDB 机制清单。

盘点范围（`.cache/repos/timescaledb`，codeload tarball 全量 3,321 文件、约 101.5 万行）：

- `src/` 276 文件 / 95,931 行 —— Apache-2.0 部分（其中 `.c`+`.h` 251 文件 / 95,158 行）。
  顶层 `src/` 放 114 个核心文件（`hypertable.c`、`chunk.c`、`dimension.c`、
  `dimension_slice.c`、`hypercube.c`、`time_bucket.c`、`process_utility.c` 等）；
  子目录 `planner/`（8 文件 / 6,039 行）、`nodes/`（18 / 10,343）、`ts_catalog/`（27 / 11,625）、
  `bgw/`（15 / 4,660）、`import/`（24 / 3,919）、`loader/`（20 / 3,747）、`telemetry/`（11 / 2,696）、
  `net/`（11 / 1,809）、`ts_stats/`（7 / 1,937）、`with_clause/`（9 / 1,525）、`bgw_policy/`（5 / 289）、
  `adts/`（6 / 811）、`compat/`（1 / 845）。
- `tsl/` 2,198 文件 / 727,057 行 —— Timescale License 部分；其中 `tsl/src/` 281 文件 / 91,252 行
  （`.c`+`.h` 253 / 89,758），`tsl/test/` 1,914 / 635,475 行。`tsl/src/` 的四个大块：
  `compression/`（98 / 35,139）、`nodes/`（102 / 25,936）、`continuous_aggs/`（32 / 14,324）、
  `bgw_policy/`（21 / 5,886），加 `import/`（10 / 3,221）。
- `sql/` 190 文件 / 14,088 行（`.sql`/`.sql.in` 187 / 13,695）—— 类型、函数、视图、权限的 SQL 定义。
- `test/` 466 文件 / 154,102 行。

TimescaleDB 是 **PostgreSQL 扩展**，不是独立数据库。它的全部价值来自「在别人家的 planner /
executor 上加一层时序语义」这一件事，因此 10 篇机制页按「扩展从哪里接进去」组织：

- **A 超表与分块**：`Hyperspace` / `Dimension` / `DimensionSlice` 描述 N 维分区空间，
  `chunk` 是这套空间里的超立方体投影。
- **B planner 挂钩**：`_PG_init` 里挂 4 个 planner 钩子 + 1 个 utility 钩子，把 hypertable
  在规划期展开成一串 chunk 的 `Append`；SkipScan 在 `create_upper_paths` 上再插一层
  CustomScan。
- **C 时间函数与补洞**：`time_bucket` 是纯 C 标量函数家族，`gapfill` 是 executor 侧 CustomScan。
- **D 连续聚合与压缩**：失效日志（invalidation log）+ 失效阈值 + 三事务刷新；
  压缩是 `RowCompressor` 按 `segmentby`/`orderby` 切批后交给算法回调。
- **E 后台作业与策略**：`bgw/scheduler.c` 每库一个调度进程，`job_stat` 算下次启动时刻，
  四类 policy 都只是 jobs 表里的一条记录。

源码锚点：`timescaledb`（`.cache/repos/timescaledb`，tar 全量）。两处许可分界要记清：
`src/` 是 Apache-2.0，`tsl/src/` 是 Timescale License，跨许可调用统一走
`ts_cm_functions` 函数指针表（`src/cross_module_fn.h`）。
"""

GROUP_ORDER = [
    "A-超表与分块",
    "B-查询规划挂钩",
    "C-时间函数与补洞",
    "D-连续聚合与压缩",
    "E-后台作业与策略",
]

MECHANISM_SPECS = [
    # ============ A-超表与分块 ============
    {
        "feature_group": "A-超表与分块",
        "feature": "hyperspace-dimension",
        "title": "Hyperspace 与 N 维分区空间",
        "page_file": "a01-hyperspace-dimension.md",
        "boundary": "负责用 Hyperspace 描述一张超表在 N 维上的分区空间，把一行数据算成一个 Point 并"
                    "映射到唯一的 DimensionSlice 组合；不负责建 chunk 表、不负责查询规划。",
        "refs": [
            {"path": "src/dimension.h",
             "symbols": ["Hyperspace", "Dimension", "DimensionSlice", "DimensionType",
                         "DIMENSION_TYPE_OPEN", "DIMENSION_TYPE_CLOSED",
                         "DEFAULT_CHUNK_TIME_INTERVAL", "HYPERSPACE_SIZE", "POINT_SIZE", "Point"]},
            {"path": "src/dimension.c",
             "symbols": ["ts_hyperspace_calculate_point", "ts_dimension_calculate_default_slice",
                         "calculate_open_range_default", "calculate_closed_range_default",
                         "hyperspace_create", "ts_point_create"]},
            {"path": "src/dimension_slice.c",
             "symbols": ["ts_dimension_slice_create", "ts_dimension_slices_collide",
                         "ts_dimension_slice_cut", "ts_dimension_slice_scan_iterator_create"]},
            {"path": "src/hypercube.c",
             "symbols": ["ts_hypercube_calculate_from_point", "ts_hypercubes_collide",
                         "ts_hypercube_get_slice_by_dimension_id"]},
            {"path": "src/hypertable.c",
             "symbols": ["ts_hypertable_create_from_info", "hypertable_insert",
                         "ts_hypertable_get_by_id"]},
            {"path": "src/hypertable.h",
             "symbols": ["Hypertable", "FormData_hypertable"]},
        ],
    },
    {
        "feature_group": "A-超表与分块",
        "feature": "chunk-cube-creation",
        "title": "Chunk 的超立方体切分与建表",
        "page_file": "a02-chunk-cube-creation.md",
        "boundary": "负责把一个待插入点算成候选 Hypercube、与既有 chunk 逐维求交后切小（对齐切与碰撞切），"
                    "再物化成物理表并写 catalog；不负责规划期的 chunk 排除、不负责压缩。",
        "refs": [
            {"path": "src/chunk.c",
             "symbols": ["chunk_collision_resolve", "do_dimension_alignment", "do_collision_resolution",
                         "get_next_chunk_id", "chunk_choose_table_name", "chunk_create_object",
                         "chunk_scan_ctx_init", "ts_chunk_create_table", "chunk_set_replica_identity"]},
            {"path": "src/chunk.h",
             "symbols": ["ts_chunk_create_base", "ts_chunk_find_or_create_without_cuts",
                         "ts_chunk_get_by_id"]},
            {"path": "src/chunk_index.c",
             "symbols": ["ts_chunk_index_create_all"]},
            {"path": "src/partition_chunk.c",
             "symbols": ["ts_partition_chunk_prepare_attributes"]},
            {"path": "src/partitioning.c",
             "symbols": ["ts_get_partition_hash", "ts_get_partition_for_key"]},
        ],
    },
    # ============ B-查询规划挂钩 ============
    {
        "feature_group": "B-查询规划挂钩",
        "feature": "planner-hook-chain",
        "title": "Planner 钩子链与 hypertable 展开",
        "page_file": "b01-planner-hook-chain.md",
        "boundary": "负责在 `_PG_init` 里接管四个 planner 钩子、把 hypertable 在规划期展开成 chunk 的"
                    "Append 关系、并用 restrict info 做 chunk 排除与 now() 常量折叠；不负责执行期取数。",
        "refs": [
            {"path": "src/init.c",
             "symbols": ["_PG_init", "_planner_init", "cleanup_on_pg_proc_exit"]},
            {"path": "src/planner/planner.c",
             "symbols": ["timescaledb_planner", "timescaledb_set_rel_pathlist",
                         "timescaledb_get_relation_info_hook", "ts_classify_relation",
                         "expand_all_hypertables", "rte_should_expand", "_planner_init"]},
            {"path": "src/planner/expand_hypertable.c",
             "symbols": ["ts_plan_expand_hypertable_chunks", "should_order_append", "get_chunks",
                         "timebucket_annotate", "ts_plan_expand_timebucket_annotate"]},
            {"path": "src/hypertable_restrict_info.c",
             "symbols": ["ts_hypertable_restrict_info_create", "ts_hypertable_restrict_info_add",
                         "ts_hypertable_restrict_info_get_chunks",
                         "dimension_restrict_info_open_create"]},
            {"path": "src/planner/constify_now.c",
             "symbols": ["ts_constify_now", "constify_now_expr", "make_now_const"]},
        ],
    },
    {
        "feature_group": "B-查询规划挂钩",
        "feature": "skip-scan",
        "title": "SkipScan 跳跃扫描",
        "page_file": "b02-skip-scan.md",
        "boundary": "负责在 DISTINCT 查询上识别出「按索引有序去重」的路径并插一层 CustomScan，"
                    "执行期反复改写索引扫描的 ScanKey 以跳过重复值；不负责排序、不负责聚合本身。",
        "refs": [
            {"path": "tsl/src/nodes/skip_scan/planner.c",
             "symbols": ["tsl_skip_scan_paths_add", "skip_scan_path_create", "build_skip_qual",
                         "get_distinct_var", "setup_index_plan", "check_notnull_skipkey"]},
            {"path": "tsl/src/nodes/skip_scan/exec.c",
             "symbols": ["skip_scan_begin", "skip_scan_exec", "skip_scan_update_key",
                         "skip_scan_rescan_index", "skip_scan_switch_stage",
                         "tsl_skip_scan_state_create"]},
            {"path": "tsl/src/nodes/skip_scan/skip_scan.h",
             "symbols": ["tsl_skip_scan_paths_add", "tsl_skip_scan_state_create"]},
        ],
    },
    # ============ C-时间函数与补洞 ============
    {
        "feature_group": "C-时间函数与补洞",
        "feature": "time-bucket",
        "title": "time_bucket 家族与时区对齐",
        "page_file": "c01-time-bucket.md",
        "boundary": "负责把任一时刻按固定宽度或整月对齐到桶起点，并处理 offset、origin、时区与整数时间列；"
                    "不负责聚合、不负责补洞注入空桶。",
        "refs": [
            {"path": "src/time_bucket.c",
             "symbols": ["ts_int64_bucket", "ts_timestamp_bucket", "ts_timestamptz_bucket",
                         "ts_timestamptz_timezone_bucket", "ts_time_bucket_by_type",
                         "ts_time_bucket_by_type_extended", "bucket_month", "validate_month_bucket",
                         "DEFAULT_ORIGIN", "TIME_BUCKET_TS", "ts_date_bucket", "ts_uuid_bucket"]},
            {"path": "src/time_bucket.h",
             "symbols": ["ts_time_bucket_by_type", "ts_time_bucket_by_type_extended",
                         "ts_timestamp_bucket", "ts_timestamptz_timezone_bucket"]},
            {"path": "src/time_utils.c",
             "symbols": ["ts_time_get_min", "ts_time_get_max", "ts_time_saturating_add"]},
        ],
    },
    {
        "feature_group": "C-时间函数与补洞",
        "feature": "gapfill-locf-interpolate",
        "title": "GapFill 补洞与 LOCF 插值",
        "page_file": "c02-gapfill-locf-interpolate.md",
        "boundary": "负责在聚合节点之上插一层 CustomScan，为没有数据的时间桶注入空行并按列类型做 "
                    "locf 或 interpolate 填充；不负责 time_bucket 的对齐计算、不负责扫描。",
        "refs": [
            {"path": "tsl/src/nodes/gapfill/gapfill_plan.c",
             "symbols": ["plan_add_gapfill", "gapfill_path_create", "is_gapfill_function_call",
                         "is_marker_function_call", "gapfill_correct_order",
                         "check_args_and_estimate_gapfill_rows"]},
            {"path": "tsl/src/nodes/gapfill/gapfill_exec.c",
             "symbols": ["gapfill_begin", "gapfill_exec", "gapfill_advance_timestamp",
                         "gapfill_state_create", "gapfill_fetch_next_tuple",
                         "gapfill_state_is_new_group"]},
            {"path": "tsl/src/nodes/gapfill/gapfill_internal.h",
             "symbols": ["GapFillState", "GapFillColumnType", "GapFillFetchState",
                         "FETCHED_NEXT_GROUP", "LOCF_COLUMN", "INTERPOLATE_COLUMN"]},
            {"path": "tsl/src/nodes/gapfill/locf.c",
             "symbols": ["gapfill_locf_initialize", "gapfill_locf_tuple_returned",
                         "gapfill_locf_calculate"]},
            {"path": "tsl/src/nodes/gapfill/interpolate.c",
             "symbols": ["gapfill_interpolate_initialize", "gapfill_interpolate_calculate",
                         "interpolate_numeric"]},
        ],
    },
    # ============ D-连续聚合与压缩 ============
    {
        "feature_group": "D-连续聚合与压缩",
        "feature": "cagg-invalidation-threshold",
        "title": "连续聚合的失效日志与失效阈值",
        "page_file": "d01-cagg-invalidation-threshold.md",
        "boundary": "负责把源表变更登记成区间失效、把失效区间按桶边界扩张并在刷新窗口上切分，"
                    "再用阈值控制哪些区间不再记日志；不负责压缩、不负责视图定义。",
        "refs": [
            {"path": "tsl/src/continuous_aggs/invalidation.h",
             "symbols": ["Invalidation", "INVAL_POS_INFINITY", "InternalTimeRange"]},
            {"path": "tsl/src/continuous_aggs/invalidation.c",
             "symbols": ["invalidation_expand_to_bucket_boundaries",
                         "cut_invalidation_along_refresh_window",
                         "process_cagg_invalidations_for_refresh", "invalidation_entry_try_merge",
                         "continuous_agg_invalidate_raw_ht", "invalidation_hyper_log_add_entry"]},
            {"path": "tsl/src/continuous_aggs/invalidation_threshold.c",
             "symbols": ["invalidation_threshold_set_or_get", "invalidation_threshold_compute"]},
            {"path": "tsl/src/continuous_aggs/materialize.c",
             "symbols": ["continuous_agg_update_materialization", "create_materialization_plan",
                         "execute_materialization_plan", "continuous_agg_update_watermark"]},
            {"path": "tsl/src/continuous_aggs/refresh.c",
             "symbols": ["continuous_agg_refresh_execute",
                         "process_cagg_invalidations_and_refresh_txn2",
                         "compute_inscribed_bucketed_refresh_window",
                         "continuous_agg_refresh_internal"]},
        ],
    },
    {
        "feature_group": "D-连续聚合与压缩",
        "feature": "columnar-compression",
        "title": "按 segmentby 切批的列式压缩",
        "page_file": "d02-columnar-compression.md",
        "boundary": "负责把 chunk 行存数据按 segmentby 分组、orderby 排序后切成批，逐列交给压缩算法回调，"
                    "并维护压缩批的元信息；不负责 chunk 生命周期、不负责连续聚合。",
        "refs": [
            {"path": "tsl/src/compression/compression.h",
             "symbols": ["Compressor", "RowCompressor", "COMPRESSION_ALGORITHM_ARRAY",
                         "COMPRESSION_ALGORITHM_DICTIONARY", "COMPRESSION_ALGORITHM_GORILLA",
                         "COMPRESSION_ALGORITHM_DELTADELTA", "COMPRESSION_ALGORITHM_BOOL",
                         "COMPRESSION_ALGORITHM_UUID", "COMPRESSION_ALGORITHM_AIC",
                         "MAX_SEGMENTBY_CANDIDATES"]},
            {"path": "tsl/src/compression/compression.c",
             "symbols": ["row_compressor_process_ordered_slot",
                         "row_compressor_new_row_is_in_new_group",
                         "row_compressor_append_ordered_slot", "row_compressor_flush",
                         "compress_chunk", "decompress_chunk", "analyze_and_get_segmentby",
                         "segment_info_datum_is_in_group"]},
            {"path": "tsl/src/compression/algorithms/simple8b_rle_bitmap.h",
             "symbols": ["simple8brle_rledata_value", "simple8brle_bitmap_decompress"]},
            {"path": "tsl/src/compression/algorithms/aic/aic_analyze.c",
             "symbols": ["aic_decide", "aic_pfor_search", "aic_dict_probe"]},
        ],
    },
    # ============ E-后台作业与策略 ============
    {
        "feature_group": "E-后台作业与策略",
        "feature": "bgw-scheduler-backoff",
        "title": "每库一个调度器与失败退避",
        "page_file": "e01-bgw-scheduler-backoff.md",
        "boundary": "负责每个数据库的作业调度主循环、按 next_start 启动 worker、在成功／失败／崩溃三种结局下"
                    "算出下一次启动时刻；不负责策略语义。",
        "refs": [
            {"path": "src/bgw/scheduler.c",
             "symbols": ["ts_bgw_scheduler_process", "start_scheduled_jobs",
                         "earliest_wakeup_to_start_next_job",
                         "check_for_stopped_and_timed_out_jobs", "scheduled_ts_bgw_job_start"]},
            {"path": "src/bgw/job_stat.c",
             "symbols": ["calculate_next_start_on_success", "calculate_next_start_on_failure",
                         "calculate_next_start_on_crash", "MAX_INTERVALS_BACKOFF",
                         "MAX_FAILURES_MULTIPLIER", "ts_bgw_job_stat_mark_start",
                         "bgw_job_stat_tuple_mark_end"]},
            {"path": "src/bgw/timer.c",
             "symbols": ["ts_timer_wait", "ts_timer_get_current_timestamp"]},
            {"path": "src/bgw/job.c",
             "symbols": ["ts_bgw_job_run_and_set_next_start", "ts_bgw_job_execute"]},
        ],
    },
    {
        "feature_group": "E-后台作业与策略",
        "feature": "automation-policies",
        "title": "保留/压缩/重排/刷新四类自动化策略",
        "page_file": "e02-automation-policies.md",
        "boundary": "负责把 drop_chunks、compress_chunk、reorder、cagg 刷新四种动作包装成 jobs 表里的策略行，"
                    "并记录每个 chunk 被哪个作业处理过；不负责调度时机。",
        "refs": [
            {"path": "tsl/src/bgw_policy/retention_api.c",
             "symbols": ["policy_retention_add", "policy_retention_execute", "policy_retention_proc"]},
            {"path": "tsl/src/bgw_policy/compression_api.c",
             "symbols": ["policy_compression_add", "policy_compression_check",
                         "policy_recompression_execute", "policy_compression_get_maxchunks_per_job",
                         "validate_compress_chunks_hypertable"]},
            {"path": "tsl/src/bgw_policy/reorder_api.c",
             "symbols": ["policy_reorder_add", "policy_reorder_execute", "policy_reorder_proc"]},
            {"path": "tsl/src/bgw_policy/continuous_aggregate_api.c",
             "symbols": ["policy_refresh_cagg_add", "policy_refresh_cagg_execute",
                         "policy_refresh_cagg_proc", "policy_refresh_cagg_check"]},
            {"path": "tsl/src/reorder.c",
             "symbols": ["tsl_reorder_chunk", "reorder_chunk", "tsl_move_chunk"]},
            {"path": "src/bgw_policy/chunk_stats.c",
             "symbols": ["ts_bgw_policy_chunk_stats_record_job_run",
                         "ts_bgw_policy_chunk_stats_find"]},
        ],
    },
]
