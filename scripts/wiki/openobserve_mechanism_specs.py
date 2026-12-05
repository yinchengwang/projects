# -*- coding: utf-8 -*-
"""OpenObserve 机制清单（云原生可观测性平台，Rust 后端 + TypeScript 前端）。

盘点范围：`src/` 下 2556 个 `.rs`、约 149.9 万行、43 个 crate；`web/` 下 9165 个
前端文件（6284 `.ts` + 2204 `.vue`）不建页。全仓 14060 个文件。

主要体量：core 40.1 万、infra 27.4 万、api/management 20.6 万、config 18.6 万、
search 7.3 万、db 3.8 万、api/http 3.7 万、synthetics 3.3 万、promql 3.2 万、
api/search 3.0 万、search_service 2.5 万、compaction 1.0 万。

OpenObserve 是「日志/指标/链路三合一的列式可观测性后端」，机制主线有五条：

1. **写入**：`core` 的 `ColumnarBuckets` 把一次请求的行直接写进 Arrow 列构建器并按
   写分区打桶，`ingester` 的 `Writer` 把 Arrow IPC 字节追加进 `wal` crate 的 `.wal`
   文件、同时写 `MemTable`，超阈值就 rotate 出 `Immutable`；
2. **落盘**：`Immutable` 被持久化成 Parquet（文件名里编码 `min_ts`/`max_ts`），或用
   `PackWriter` 打成 `.pack`；崩溃恢复靠 `.lock` 文件清单；
3. **整理**：`compaction` 按小时生成合并作业、`merge_files` 用 DataFusion 读旧文件写出
   新文件；`retention` + `deleted` 负责过期删除与延迟清理；
4. **查询**：`search` 把文件注册成 DataFusion 表（`TableBuilder`），`search_service` 把
   时间范围切成 `generate_partitions` 的多个分区并行查；`tantivy` 索引与 bloom 在扫描前
   裁文件；`promql` 是独立于 SQL 的求值引擎；
5. **元数据**：`stream` 由 `infra::schema` 的 `SchemaCache` 描述并做加宽合并，
   `Organization` + `AuthExtractor` 支撑多租户与请求鉴权。

源码锚点：`.cache/repos/openobserve`（codeload tarball）。
"""

GROUP_ORDER = [
    "A-写入与持久化",
    "B-整理与生命周期",
    "C-查询与索引",
    "D-搜索执行",
    "E-元数据与租户",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-写入与持久化",
        "feature": "wal-ingest",
        "title": "列式写入、WAL 与 memtable 轮转",
        "page_file": "a01-wal-ingest.md",
        "boundary": "负责把一次写入请求变成 WAL 字节与内存行、并在阈值处冻结成不可变表；不负责落盘格式、不负责合并与保留期。",
        "refs": [
            {"path": "src/ingester/src/writer.rs",
             "symbols": ["Writer", "WriterKey", "WRITERS", "should_rotate", "freeze_memtable"]},
            {"path": "src/wal/src/writer.rs", "symbols": ["Writer", "HasherWrapper"]},
            {"path": "src/wal/src/lib.rs",
             "symbols": ["FILE_TYPE_IDENTIFIER", "ENTRY_HEADER_LEN", "build_file_path"]},
            {"path": "src/ingester/src/memtable.rs",
             "symbols": ["MemTable", "MEMTABLE_ID_COUNTER"]},
            {"path": "src/ingester/src/entry.rs",
             "symbols": ["Entry", "RecordBatchEntry", "ENTRY_ARROW_FORMAT_MARKER"]},
            {"path": "src/ingester/src/immutable.rs", "symbols": ["Immutable", "IMMUTABLES"]},
            {"path": "src/core/src/ingestion/columnar.rs",
             "symbols": ["ColumnarBuckets", "ColumnKind", "ColumnBuilder", "BUILDER_START_ROWS"]},
        ],
    },
    {
        "feature_group": "A-写入与持久化",
        "feature": "parquet-persist",
        "title": "Parquet 落盘与文件命名契约",
        "page_file": "a02-parquet-persist.md",
        "boundary": "负责把不可变表编码成列式文件并保证崩溃后可恢复；不负责决定合并哪些文件、不负责查询侧裁剪。",
        "refs": [
            {"path": "src/config/src/utils/parquet.rs",
             "symbols": ["new_parquet_writer", "generate_filename_with_time_range", "parse_time_range_from_filename", "PARQUET_MAX_ROW_GROUP_SIZE"]},
            {"path": "src/ingester/src/partition.rs",
             "symbols": ["Partition", "PartitionFile"]},
            {"path": "src/ingester/src/pack.rs",
             "symbols": ["PackWriter", "PACK_MAGIC", "PackFooter"]},
            {"path": "src/ingester/src/wal.rs",
             "symbols": ["check_uncompleted_lock_files", "clean_orphan_par_files"]},
        ],
    },
    {
        "feature_group": "B-整理与生命周期",
        "feature": "compaction-merge",
        "title": "文件合并与跨节点作业调度",
        "page_file": "b01-compaction-merge.md",
        "boundary": "负责挑选同小时文件重写成少量大文件并更新文件清单；不负责接收写入、不负责过期判定。",
        "refs": [
            {"path": "src/compaction/src/merge/job.rs",
             "symbols": ["generate_job_by_stream", "job_range", "scheduling_level"]},
            {"path": "src/compaction/src/merge/file.rs",
             "symbols": ["merge_files", "publish_merged_output", "generate_inverted_index"]},
            {"path": "src/compaction/src/worker.rs",
             "symbols": ["JobScheduler", "MergeWorker", "MergeBatch"]},
            {"path": "src/db/src/compact/files.rs", "symbols": ["get_offset", "set_offset"]},
        ],
    },
    {
        "feature_group": "B-整理与生命周期",
        "feature": "retention-delete",
        "title": "保留期删除与延迟清理",
        "page_file": "b02-retention-delete.md",
        "boundary": "负责按保留期把过期时间的文件从清单与对象存储里摘掉；不负责合并、不负责压缩编码。",
        "refs": [
            {"path": "src/compaction/src/retention.rs",
             "symbols": ["generate_retention_job", "delete_by_date", "delete_from_file_list", "level_prune_cutoff"]},
            {"path": "src/compaction/src/deleted.rs",
             "symbols": ["delete", "drain", "pause_before_removal"]},
            {"path": "src/db/src/compact/retention.rs",
             "symbols": ["process_stream", "is_deleting_stream"]},
            {"path": "src/compaction/src/lib.rs",
             "symbols": ["run_retention", "run_delay_deletion"]},
        ],
    },
    {
        "feature_group": "C-查询与索引",
        "feature": "datafusion-engine",
        "title": "DataFusion 查询引擎与去重执行计划",
        "page_file": "c01-datafusion-engine.md",
        "boundary": "负责把文件列表注册成可被 SQL 查询的表并给出物理计划；不负责索引构建、不负责分区切分策略。",
        "refs": [
            {"path": "src/search/src/datafusion/exec.rs",
             "symbols": ["create_runtime_env", "DataFusionContextBuilder", "TableBuilder", "register_udf"]},
            {"path": "src/search/src/datafusion/planner.rs",
             "symbols": ["OpenobserveQueryPlanner", "DeduplicationExecPlanner"]},
            {"path": "src/search/src/datafusion/memory_pool.rs", "symbols": ["PeakMemoryPool"]},
            {"path": "src/search/src/datafusion/context.rs",
             "symbols": ["SearchContextBuilder"]},
        ],
    },
    {
        "feature_group": "C-查询与索引",
        "feature": "tantivy-index",
        "title": "全文与倒排索引、Bloom 裁剪",
        "page_file": "c02-tantivy-index.md",
        "boundary": "负责为列值构建可检索的辅助结构并在扫描前排除文件；不负责主数据扫描、不负责合并策略。",
        "refs": [
            {"path": "src/tantivy_utils/src/index_builder/mod.rs",
             "symbols": ["create_tantivy_index", "TantivyIndexOptions", "build_tantivy_schema"]},
            {"path": "src/search/src/tantivy/mod.rs",
             "symbols": ["tantivy_search", "get_tantivy_directory"]},
            {"path": "src/search/src/index/condition.rs",
             "symbols": ["Condition", "MatchAll", "INDEX_FIELD_NAME_FOR_ALL"]},
            {"path": "src/search/src/index/mod.rs",
             "symbols": ["IndexCondition", "to_tantivy_query", "single_equal_term"]},
            {"path": "src/infra/src/bloom/mod.rs", "symbols": ["MAGIC", "BloomReader"]},
            {"path": "src/search/src/bloom_pruner.rs",
             "symbols": ["prune", "BLOOM_SUFFIX_PROBE_BYTES", "try_predicate"]},
        ],
    },
    {
        "feature_group": "D-搜索执行",
        "feature": "search-partition",
        "title": "搜索分区与结果早出",
        "page_file": "d01-search-partition.md",
        "boundary": "负责把一次查询的时间范围切成可并行、可早出结果的分区序列；不负责单分区内的扫描、不负责文件裁剪。",
        "refs": [
            {"path": "src/search_service/src/partition/mod.rs",
             "symbols": ["generate_partitions"]},
            {"path": "src/search_service/src/partition/settings.rs",
             "symbols": ["calculate_partition_settings", "PartitionSettings"]},
            {"path": "src/search_service/src/partition/regular_partition.rs",
             "symbols": ["generate_partitions_with_mini_partition", "create_mini_partition"]},
            {"path": "src/search_service/src/partition/histogram.rs",
             "symbols": ["generate_partitions_aligned_with_histogram_interval"]},
        ],
    },
    {
        "feature_group": "D-搜索执行",
        "feature": "promql-engine",
        "title": "PromQL 兼容求值引擎",
        "page_file": "d02-promql-engine.md",
        "boundary": "负责解析并求值 PromQL 表达式、把系列数据喂给算子；不负责 SQL 计划、不负责指标落盘格式。",
        "refs": [
            {"path": "src/promql/src/lib.rs",
             "symbols": ["DEFAULT_LOOKBACK", "MAX_DATA_POINTS", "TableProvider", "align_start_end"]},
            {"path": "src/promql/src/parser.rs", "symbols": ["parse"]},
            {"path": "src/promql/src/engine/mod.rs", "symbols": ["Engine", "exec"]},
            {"path": "src/promql_service/src/service.rs", "symbols": ["MetricsQueryRequest"]},
        ],
    },
    {
        "feature_group": "E-元数据与租户",
        "feature": "stream-schema",
        "title": "Stream 概念与 Schema 演进",
        "page_file": "e01-stream-schema.md",
        "boundary": "负责维护 stream 的列结构、设置与版本历史，并在新数据到来时决定如何加宽既有 schema；不负责文件组织、不负责查询优化。",
        "refs": [
            {"path": "src/infra/src/schema/mod.rs",
             "symbols": ["STREAM_SCHEMAS_LATEST", "SchemaCache", "mk_key", "is_widening_conversion"]},
            {"path": "src/db/src/schema.rs", "symbols": ["merge", "delete_fields"]},
            {"path": "src/common/src/meta/stream.rs",
             "symbols": ["Stream", "StreamSchema", "SchemaEvolution"]},
            {"path": "src/config/src/utils/schema.rs",
             "symbols": ["infer_json_schema", "format_stream_name"]},
        ],
    },
    {
        "feature_group": "E-元数据与租户",
        "feature": "tenant-auth",
        "title": "多租户与请求鉴权",
        "page_file": "e02-tenant-auth.md",
        "boundary": "负责从请求里解析出组织与用户身份、判定读写权限并维护组织级设置；不负责数据加密、不负责查询语义。",
        "refs": [
            {"path": "src/core/src/auth.rs",
             "symbols": ["AuthExtractor", "org_from_path", "check_permissions", "V2_ORG_MODULES", "UserReads"]},
            {"path": "src/db/src/organization.rs",
             "symbols": ["ORG_KEY_PREFIX", "get_org_setting", "org_retention_defaults"]},
            {"path": "src/common/src/meta/organization.rs",
             "symbols": ["Organization", "OrgUser", "OrgStatus", "OrganizationSetting"]},
        ],
    },
]
