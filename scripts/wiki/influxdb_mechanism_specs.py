# -*- coding: utf-8 -*-
"""InfluxDB 3.x Core 机制清单（Rust 时序数据库）。

盘点范围：`.cache/repos/influxdb`（codeload tarball，1845 文件）。Rust 源码分布在
仓根数组的 `influxdb3_*` crate 与 `core/` 下的 60 个 iox 期 crate：`core` 527 个
`.rs`、约 21.6 万行；`influxdb3_catalog` 203 文件 / 7.60 万行；`influxdb3` 42 / 2.60 万；
`influxdb3_write` 34 / 2.38 万；`influxdb3_processing_engine` 21 / 1.00 万；
`influxdb3_cache` 17 / 0.82 万；`influxdb3_server` 11 / 0.67 万；`influxdb3_wal` 9 / 0.36 万；
`influxdb3_authz` 12 / 0.38 万。全仓 `.rs` 合计 1023 个、约 40.5 万行。

项目定位：InfluxDB 3 是**以对象存储为唯一真实存储的列式时序库**。它不做原地更新的
B-tree 页，而是把「写入 → 内存列式缓冲 → 按时间窗切 chunk → 排序列化去重 → 写 Parquet
单文件 → 用 snapshot 清单记账 → 删掉对应 WAL」串成一条单向流水线；catalog 用「乐观并发
事务 + 增量日志 + 周期快照」把元数据也做成对象存储上的可重放日志。

五个机制域（每组 2 篇，共 10 篇）：

1. **A-WAL 与快照调度**：WAL 单文件帧格式（`idb3.001` 魔术 + CRC32 + bitcode）与损坏判定；
   WAL 期间（period）追踪、触发快照的 1.5×/3× 双阈值与墙钟年龄兜底。
2. **B-写入路径与内存表**：行协议校验的类型状态机与 schema-on-write 的 catalog 事务；
   以 `chunk_time` 为键的列式内存表与覆盖写的行键哈希去重。
3. **C-落盘与文件记账**：sort/dedupe/persist 这一「就地 compaction」步骤与 buffer↔parquet
   的单锁交接；对象存储路径编码、snapshot/checkpoint 清单与保留期清理。
4. **D-目录与查询执行**：catalog 的乐观并发提交与二进制日志帧；DataFusion table provider
   扫描、InfluxQL 重写与 chunk 统计剪枝。
5. **E-缓存与鉴权**：last/distinct/parquet 三类缓存提供者与 UDTF 出口；token 哈希鉴权与
   权限位图。
"""

GROUP_ORDER = [
    "A-WAL 与快照调度",
    "B-写入路径与内存表",
    "C-落盘与文件记账",
    "D-目录与查询执行",
    "E-缓存与鉴权",
]

MECHANISM_SPECS = [
    # ============ A-WAL 与快照调度 ============
    {
        "feature_group": "A-WAL 与快照调度",
        "feature": "wal-file-framing",
        "title": "WAL 单文件帧格式与损坏判定",
        "page_file": "a01-wal-file-framing.md",
        "boundary": "负责一个 WAL 文件在对象存储上的字节布局（魔术串、CRC32、bitcode 载荷）、"
                    "写入与读回路径，以及「哪些错误算持久损坏」的判定；不负责何时刷缓冲、"
                    "也不负责快照时机与文件清理。",
        "refs": [
            {"path": "influxdb3_wal/src/serialize.rs",
             "symbols": ["FILE_TYPE_IDENTIFIER", "serialize_to_file_bytes",
                         "verify_file_type_and_deserialize", "is_durable_wal_corruption",
                         "Crc32Mismatch"]},
            {"path": "influxdb3_wal/src/lib.rs",
             "symbols": ["WalContents", "WalOp", "WriteBatch", "WalFileSequenceNumber",
                         "WalConfig"]},
        ],
    },
    {
        "feature_group": "A-WAL 与快照调度",
        "feature": "snapshot-tracker",
        "title": "WAL 期间追踪与快照触发的双阈值",
        "page_file": "a02-snapshot-tracker.md",
        "boundary": "负责把每个 WAL 期间登记进追踪器、按 1.5 倍与 3 倍阈值与墙钟年龄决定何时"
                    "快照、把刷缓冲结果交给通知者，并在快照完成后删除对应 WAL 文件；"
                    "不负责 Parquet 内容如何生成。",
        "refs": [
            {"path": "influxdb3_wal/src/snapshot_tracker.rs",
             "symbols": ["SnapshotTracker", "WalPeriod", "snapshot",
                         "snapshot_in_order_wal_periods", "snapshot_all",
                         "number_of_periods_to_snapshot_after"]},
            {"path": "influxdb3_wal/src/object_store.rs",
             "symbols": ["flush_buffer_into_contents_and_responses", "acquire_snapshot_permit",
                         "WalFileRemover", "remove_snapshot_wal_files", "wal_path"]},
            {"path": "influxdb3_wal/src/lib.rs",
             "symbols": ["background_wal_flush", "SnapshotDetails", "force_flush_buffer",
                         "unsnapshotted_since", "cleanup_snapshot"]},
        ],
    },

    # ============ B-写入路径与内存表 ============
    {
        "feature_group": "B-写入路径与内存表",
        "feature": "write-validator",
        "title": "行协议校验的类型状态机与 schema-on-write",
        "page_file": "b03-write-validator.md",
        "boundary": "负责把一段行协议解析成带 catalog id 的行、把新表与新列累积进一个 catalog "
                    "事务并在提交成功后才产出可写 WAL 的批次；不负责缓冲结构、也不负责 WAL 落盘。",
        "refs": [
            {"path": "influxdb3_write/src/write_buffer/validator.rs",
             "symbols": ["WriteValidator", "Initialized", "LinesParsed",
                         "CatalogChangesCommitted", "ValidatedLines",
                         "v1_parse_lines_and_catalog_updates", "commit_catalog_changes",
                         "convert_lines_to_buffer"]},
            {"path": "influxdb3_catalog/src/catalog/versions/v3/transaction.rs",
             "symbols": ["DatabaseCatalogTransaction", "TableTransaction", "Prompt",
                         "table_or_create", "column_or_create", "finalize"]},
        ],
    },
    {
        "feature_group": "B-写入路径与内存表",
        "feature": "table-buffer",
        "title": "chunk_time 列式内存表与覆盖写去重",
        "page_file": "b04-table-buffer.md",
        "boundary": "负责按 gen1 时间窗把行装进列式缓冲、用行键哈希折叠同一行键的覆盖写、"
                    "把冻结中的 chunk 与活跃 chunk 分层，并在超限时按列拆分；"
                    "不负责序列化成 Parquet，也不负责查询剪枝。",
        "refs": [
            {"path": "influxdb3_write/src/write_buffer/table_buffer.rs",
             "symbols": ["TableBuffer", "ChunkTimeBuffer", "MutableTableChunk", "SnapshotChunk",
                         "BufferedBatches", "var_col_max_bytes", "partitioned_record_batches"]},
            {"path": "influxdb3_write/src/lib.rs",
             "symbols": ["ChunkFilter"]},
        ],
    },

    # ============ C-落盘与文件记账 ============
    {
        "feature_group": "C-落盘与文件记账",
        "feature": "sort-dedupe-persist",
        "title": "缓冲落盘：排序去重与 buffer 到 Parquet 的单锁交接",
        "page_file": "c05-sort-dedupe-persist.md",
        "boundary": "负责把一个快照窗口的缓冲 chunk 经 DataFusion 的 compact 计划排序列化去重、"
                    "写成 Parquet 对象，并在同一把缓冲写锁内完成「加文件 + 摘缓冲」；"
                    "不负责路径命名、也不负责清单记账。",
        "refs": [
            {"path": "influxdb3_write/src/write_buffer/queryable_buffer.rs",
             "symbols": ["QueryableBuffer", "sort_dedupe_persist", "SortDedupePersistSummary",
                         "notify_and_snapshot", "get_table_chunks_and_parquet_files"]},
            {"path": "core/iox_query/src/frontend/reorg.rs",
             "symbols": ["ReorgPlanner", "compact_plan"]},
            {"path": "influxdb3_write/src/persister.rs",
             "symbols": ["persist_parquet_file", "TrackedMemoryArrowWriter",
                         "ROW_GROUP_WRITE_SIZE"]},
        ],
    },
    {
        "feature_group": "C-落盘与文件记账",
        "feature": "persisted-file-ledger",
        "title": "对象存储路径编码、快照清单与保留期回收",
        "page_file": "c06-persisted-file-ledger.md",
        "boundary": "负责为每个 Parquet 文件与快照清单编码出可反解的路径、把已落盘文件登记进"
                    "内存与 checkpoint、按保留期截止时间清理过期文件；不负责内容如何生成，"
                    "也不负责 catalog 元数据。",
        "refs": [
            {"path": "influxdb3_write/src/paths.rs",
             "symbols": ["ParquetFilePath", "SnapshotInfoFilePath", "SnapshotCheckpointPath",
                         "object_store_file_stem", "PARQUET_FILE_EXTENSION"]},
            {"path": "influxdb3_write/src/write_buffer/persisted_files.rs",
             "symbols": ["PersistedFiles", "sort_by_min_time_desc", "ObjectDeleter"]},
            {"path": "influxdb3_write/src/write_buffer/checkpoint.rs",
             "symbols": ["build_file_index", "add_snapshot_files", "group_snapshots_by_month",
                         "process_removed_files"]},
            {"path": "influxdb3_write/src/retention_period_handler.rs",
             "symbols": ["RetentionPeriodHandler", "enforce_retention_for_table"]},
        ],
    },

    # ============ D-目录与查询执行 ============
    {
        "feature_group": "D-目录与查询执行",
        "feature": "catalog-transaction",
        "title": "目录的乐观并发提交与二进制日志帧",
        "page_file": "d07-catalog-transaction.md",
        "boundary": "负责 catalog 的状态机：事务起草、按序列号乐观提交、增量日志的持久化与"
                    "回放、周期快照与订阅广播；不负责行数据、也不负责 WAL。",
        "refs": [
            {"path": "influxdb3_catalog/src/catalog/versions/v3/catalog.rs",
             "symbols": ["Catalog", "commit_transaction", "CheckpointPolicy", "Committed",
                         "shard_count"]},
            {"path": "influxdb3_catalog/src/catalog/versions/v3/transaction.rs",
             "symbols": ["CatalogTransaction", "Prompt", "sequence_number"]},
            {"path": "influxdb3_catalog/src/catalog/versions/v3/events.rs",
             "symbols": ["CatalogEvent", "CatalogUpdate", "CatalogSubscriptions"]},
            {"path": "influxdb3_catalog/src/format/header.rs",
             "symbols": ["Header", "is_snapshot", "file_flags", "SNAPSHOT"]},
            {"path": "influxdb3_catalog/src/format/record.rs",
             "symbols": ["Record", "RECORD_HEADER_SIZE", "RecordFlags"]},
        ],
    },
    {
        "feature_group": "D-目录与查询执行",
        "feature": "query-execution",
        "title": "DataFusion 扫描、InfluxQL 重写与 chunk 剪枝",
        "page_file": "d08-query-execution.md",
        "boundary": "负责把一条 SQL 或 InfluxQL 变成物理计划：注册 table provider、把缓冲 chunk "
                    "与已落盘 Parquet 一起喂给执行器、用统计信息剪掉不可能命中的 chunk；"
                    "不负责写入侧与 catalog 变更。",
        "refs": [
            {"path": "influxdb3_query_executor/src/lib.rs",
             "symbols": ["QueryExecutorImpl", "QueryTable", "supports_filters_pushdown",
                         "CreateQueryExecutorArgs"]},
            {"path": "influxdb3_query_executor/src/query_planner.rs",
             "symbols": ["Planner", "SqlQueryPlanner", "InfluxQLQueryPlanner"]},
            {"path": "core/iox_query/src/pruning.rs",
             "symbols": ["prune_chunks", "ChunkPruningStatistics", "PruningObserver",
                         "NotPrunedReason"]},
            {"path": "core/data_types/src/lib.rs",
             "symbols": ["Statistics", "ColumnSummary"]},
        ],
    },

    # ============ E-缓存与鉴权 ============
    {
        "feature_group": "E-缓存与鉴权",
        "feature": "cache-providers",
        "title": "last 与 distinct 缓存的树形结构与 UDTF 出口",
        "page_file": "e09-cache-providers.md",
        "boundary": "负责在写入路径上同步维护 last/distinct 两类内存缓存、把缓存注册成可查询的"
                    "表函数、以及 Parquet 对象缓存的取用接口；不负责缓存与 WAL 的一致性协议之外的"
                    "任何落盘逻辑。",
        "refs": [
            {"path": "influxdb3_cache/src/last_cache/cache.rs",
             "symbols": ["LastCache", "LastCacheKey", "LastCacheStore", "ValueColumnType",
                         "CreateLastCacheArgs"]},
            {"path": "influxdb3_cache/src/last_cache/provider.rs",
             "symbols": ["LastCacheProvider", "write_wal_contents_to_cache",
                         "evict_expired_cache_entries", "create_cache_from_definition"]},
            {"path": "influxdb3_cache/src/last_cache/table_function.rs",
             "symbols": ["LAST_CACHE_UDTF_NAME", "LastCacheFunction"]},
            {"path": "influxdb3_cache/src/distinct_cache/table_function.rs",
             "symbols": ["DISTINCT_CACHE_UDTF_NAME", "DistinctCacheFunction"]},
            {"path": "influxdb3_cache/src/parquet_cache/mod.rs",
             "symbols": ["ParquetCacheOracle", "MemCacheOracle",
                         "create_cached_obj_store_and_oracle"]},
        ],
    },
    {
        "feature_group": "E-缓存与鉴权",
        "feature": "token-authz",
        "title": "token 哈希鉴权与权限位图",
        "page_file": "e10-token-authz.md",
        "boundary": "负责请求级认证（token 哈希查目录、过期判定）与授权（把资源+动作请求翻译成"
                    "权限位图匹配）；不负责 HTTP 路由，也不负责权限如何被写入 catalog。",
        "refs": [
            {"path": "influxdb3_authz/src/lib.rs",
             "symbols": ["AuthProvider", "TokenAuthenticator", "AccessRequest", "Subject",
                         "AuthenticatorError"]},
            {"path": "influxdb3_authz/src/authorizer.rs",
             "symbols": ["TokenAuthenticatorAndAuthorizer", "TokenPermissionProvider",
                         "CatalogProvider"]},
            {"path": "influxdb3_authz/src/permissions.rs",
             "symbols": ["TokenPermissions", "PermissionKey", "ActionsBitmap",
                         "AUTHZ_READ_DB_ACTION", "AUTHZ_WRITE_DB_ACTION"]},
            {"path": "influxdb3_authz/src/role/role_permissions.rs",
             "symbols": ["Permissions", "RolePermission"]},
            {"path": "influxdb3_authz/src/role/role_defaults.rs",
             "symbols": ["ACCOUNT_ADMIN_ROLE_NAME", "DefaultRoleDefinition"]},
        ],
    },
]
