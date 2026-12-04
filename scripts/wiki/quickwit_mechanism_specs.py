# -*- coding: utf-8 -*-
"""Quickwit 机制清单（Rust 云原生日志搜索引擎，基于 tantivy）。

盘点范围：`.cache/repos/quickwit`（codeload tarball，1393 文件）。Rust workspace
全部在 `quickwit/` 下，36 个 crate 合计 692 个 `.rs`、约 31.1 万行。主要 crate：
`quickwit-indexing` 77 文件/3.57 万行、`quickwit-serve` 79/2.27 万、
`quickwit-proto` 48/3.41 万、`quickwit-query` 49/1.47 万、
`quickwit-search` 34/2.87 万、`quickwit-storage` 54/1.72 万、
`quickwit-metastore` 44/2.18 万、`quickwit-ingest` 35/1.98 万、
`quickwit-control-plane` 20/1.92 万、`quickwit-config` 19/1.13 万、
`quickwit-doc-mapper` 18/1.26 万、`quickwit-common` 55/1.26 万、
`quickwit-actors` 19/0.60 万、`quickwit-cluster` 8/0.40 万、
`quickwit-directories` 8/0.28 万、`quickwit-index-management` 3/0.18 万。

项目定位：Quickwit 是**建在 tantivy 之上的分布式日志搜索引擎**。它没有重新发明
倒排索引，而是把 tantivy 的「不可变索引」原语包装成可分布式运维的对象：
一个索引被切成若干自包含的 `.split` 单文件，split 的元数据由 metastore 统一记账，
索引进程是一组 actor 组成的流水线，检索走 root/leaf 两阶段 +  rendezvous 哈希派发。

五个机制域（每组 2 篇，共 10 篇）：

1. **A-Split 与合并**：split 的三态生命周期（Staged/Published/MarkedForDeletion）与
   内嵌恢复元数据；StableLogMergePolicy 的对数分级与 split 成熟度。
2. **B-索引流水线与配置**：actor 邮件箱 + 心跳 + supervisor 组成的流水线拓扑；
   doc mapping 到 tantivy schema 的映射与 partition routing。
3. **C-分布式搜索**：root 规划 + leaf 执行的两阶段检索；leaf 侧 split bundle
   打开、warmup 与 collector 归并。
4. **D-元数据与存储**：MetastoreService 抽象与 Postgres / 文件双后端；Storage
   对象存储抽象与 split footer 寻址。
5. **E-删除与集群**：delete task 的 opstamp 传播与 stale split 清扫；chitchat
   集群成员与就绪状态。
"""

GROUP_ORDER = [
    "A-Split 与合并",
    "B-索引流水线与配置",
    "C-分布式搜索",
    "D-元数据与存储",
    "E-删除与集群",
]

MECHANISM_SPECS = [
    # ============ A-Split 与合并 ============
    {
        "feature_group": "A-Split 与合并",
        "feature": "split-lifecycle",
        "title": "Split 的三态生命周期与内嵌恢复元数据",
        "page_file": "a01-split-lifecycle.md",
        "boundary": "负责 split 从暂存到可搜索到待删除的状态迁移、不可变元数据字段，"
                    "以及写进 split 文件内的恢复元数据；不负责 split 的物理封装格式，"
                    "也不负责合并策略如何挑段。",
        "refs": [
            {"path": "quickwit/quickwit-metastore/src/split_metadata.rs",
             "symbols": ["SplitMetadata", "SplitState", "SplitMaturity", "Split", "SplitInfo"]},
            {"path": "quickwit/quickwit-proto/protos/quickwit/metastore.proto",
             "symbols": ["SplitRecoveryMetadata", "StageSplits", "PublishSplits",
                         "MarkSplitsForDeletion", "ListStaleSplits"]},
            {"path": "quickwit/quickwit-indexing/src/models/split_attrs.rs",
             "symbols": ["SplitAttrs", "create_split_metadata", "replaced_split_ids"]},
            {"path": "quickwit/quickwit-metastore/src/split_metadata_version.rs",
             "symbols": ["VersionedSplitMetadata"]},
        ],
    },
    {
        "feature_group": "A-Split 与合并",
        "feature": "stable-log-merge",
        "title": "对数分级合并策略与 split 成熟度",
        "page_file": "a02-stable-log-merge.md",
        "boundary": "负责把已发布 split 分成文档数对数级别、选出可合并候选并给出成熟度；"
                    "不负责合并数据的重写与上传，也不负责 split 状态记账。",
        "refs": [
            {"path": "quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs",
             "symbols": ["StableLogMergePolicy", "build_split_levels",
                         "merge_candidate_from_level", "MergeCandidateSize"]},
            {"path": "quickwit/quickwit-indexing/src/merge_policy/mod.rs",
             "symbols": ["MergePolicy", "MergeOperation", "compute_merge_score", "MergeTask"]},
            {"path": "quickwit/quickwit-config/src/merge_policy_config.rs",
             "symbols": ["StableLogMergePolicyConfig", "default_merge_factor",
                         "default_maturation_period"]},
            {"path": "quickwit/quickwit-indexing/src/actors/merge_planner.rs",
             "symbols": ["MergePlanner", "MergePartition", "known_split_ids"]},
            {"path": "quickwit/quickwit-indexing/src/actors/merge_scheduler_service.rs",
             "symbols": ["MergeSchedulerService", "schedule_merge", "MergePermit"]},
        ],
    },

    # ============ B-索引流水线与配置 ============
    {
        "feature_group": "B-索引流水线与配置",
        "feature": "actor-pipeline",
        "title": "Actor 邮件箱驱动索引流水线",
        "page_file": "b01-actor-pipeline.md",
        "boundary": "负责 launcher/actor 的邮件箱、退出状态、心跳与 supervisor 重启语义，"
                    "以及索引流水线的 actor 拓扑与背压来源；不负责每个 actor 内部的业务逻辑。",
        "refs": [
            {"path": "quickwit/quickwit-actors/src/actor.rs",
             "symbols": ["Actor", "Handler", "ActorExitStatus"]},
            {"path": "quickwit/quickwit-actors/src/mailbox.rs",
             "symbols": ["Mailbox", "QueueCapacity"]},
            {"path": "quickwit/quickwit-actors/src/supervisor.rs",
             "symbols": ["Supervisor", "SupervisorState"]},
            {"path": "quickwit/quickwit-actors/src/lib.rs", "symbols": ["HEARTBEAT"]},
            {"path": "quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs",
             "symbols": ["IndexingPipeline", "IndexingPipelineHandles",
                         "SPAWN_PIPELINE_SEMAPHORE"]},
        ],
    },
    {
        "feature_group": "B-索引流水线与配置",
        "feature": "doc-mapping-partitioning",
        "title": "Doc mapping 建 schema 与分区路由",
        "page_file": "b02-doc-mapping-partitioning.md",
        "boundary": "负责把 index config 里的 doc mapping 编译成 tantivy schema、"
                    "解析 tag 与 partition key，以及索引期按分区号把文档落进不同 split；"
                    "不负责 split 的写出与发布。",
        "refs": [
            {"path": "quickwit/quickwit-doc-mapper/src/doc_mapping.rs",
             "symbols": ["DocMapping", "Mode", "ModeType", "tag_fields",
                         "max_num_partitions"]},
            {"path": "quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs",
             "symbols": ["DocMapper", "doc_from_json_obj", "tag_named_fields",
                         "partition_key"]},
            {"path": "quickwit/quickwit-config/src/index_config/mod.rs",
             "symbols": ["IndexConfig", "IndexingSettings", "split_num_docs_target"]},
            {"path": "quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs",
             "symbols": ["RoutingExpr", "RoutingExprContext", "eval_hash"]},
            {"path": "quickwit/quickwit-doc-mapper/src/tag_pruning.rs",
             "symbols": ["extract_tags_from_query", "TagFilterAst", "append_to_tag_set"]},
        ],
    },

    # ============ C-分布式搜索 ============
    {
        "feature_group": "C-分布式搜索",
        "feature": "root-leaf-routing",
        "title": "Root 规划与 Leaf 执行的两阶段检索",
        "page_file": "c01-root-leaf-routing.md",
        "boundary": "负责 root 侧索引解析、split 剪枝、作业切分与叶子节点派发，"
                    "以及两阶段（partial hits + fetch docs）结果归并；不负责单 split 内的检索执行。",
        "refs": [
            {"path": "quickwit/quickwit-search/src/root.rs",
             "symbols": ["root_search", "search_partial_hits_phase", "fetch_docs_phase",
                         "plan_splits_for_root_search"]},
            {"path": "quickwit/quickwit-search/src/search_job_placer.rs",
             "symbols": ["SearchJobPlacer", "assign_jobs", "Job"]},
            {"path": "quickwit/quickwit-search/src/lib.rs",
             "symbols": ["list_relevant_splits", "SearcherNode", "GlobalDocAddress"]},
            {"path": "quickwit/quickwit-metastore/src/metastore/mod.rs",
             "symbols": ["ListSplitsQuery", "SortBy", "MetastoreServiceExt"]},
        ],
    },
    {
        "feature_group": "C-分布式搜索",
        "feature": "leaf-tantivy-integration",
        "title": "Leaf 侧 tantivy 打开、预热与收集",
        "page_file": "c02-leaf-tantivy-integration.md",
        "boundary": "负责在 leaf 节点把远端 split 打开成 tantivy Index、按查询预热必要数据结构、"
                    "在 split 内执行检索并归并 partial hits；不负责跨节点派发与索引解析。",
        "refs": [
            {"path": "quickwit/quickwit-search/src/leaf.rs",
             "symbols": ["leaf_search_single_split", "open_split_bundle", "warmup",
                         "open_index_with_caches", "multi_index_leaf_search"]},
            {"path": "quickwit/quickwit-search/src/collector.rs",
             "symbols": ["QuickwitCollector", "QuickwitSegmentCollector", "merge_fruits"]},
            {"path": "quickwit/quickwit-search/src/leaf_cache.rs",
             "symbols": ["LeafSearchCache", "CacheKey"]},
            {"path": "quickwit/quickwit-search/src/service.rs",
             "symbols": ["SearcherContext", "SearchService"]},
            {"path": "quickwit/quickwit-directories/src/hot_directory.rs",
             "symbols": ["HotDirectory", "write_hotcache"]},
        ],
    },

    # ============ D-元数据与存储 ============
    {
        "feature_group": "D-元数据与存储",
        "feature": "metastore-abstraction",
        "title": "Metastore 服务抽象与 Postgres 与文件双后端",
        "page_file": "d01-metastore-abstraction.md",
        "boundary": "负责索引/源/split/删除任务的元数据读写接口、流式列举协议，"
                    "以及 Postgres 与文件后端各自的并发与迁移模型；不负责 split 数据的存储。",
        "refs": [
            {"path": "quickwit/quickwit-metastore/src/metastore/mod.rs",
             "symbols": ["MetastoreServiceExt", "STREAM_SPLITS_CHUNK_SIZE", "FilterRange"]},
            {"path": "quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs",
             "symbols": ["PostgresqlMetastore"]},
            {"path": "quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs",
             "symbols": ["FileBackedMetastore", "LazyIndexStatus", "mutate"]},
            {"path": "quickwit/quickwit-metastore/src/metastore_factory.rs",
             "symbols": ["MetastoreFactory", "UnsupportedMetastore"]},
            {"path": "quickwit/quickwit-metastore/src/metastore/postgres/migrator.rs",
             "symbols": ["Migrations"]},
        ],
    },
    {
        "feature_group": "D-元数据与存储",
        "feature": "storage-abstraction",
        "title": "对象存储抽象与 split bundle 寻址",
        "page_file": "d02-storage-abstraction.md",
        "boundary": "负责 Storage trait 的读写与列举语义、按 URI 协议解析后端、"
                    "以及把 split 单文件当作随机可读 bundle 来定位 footer；"
                    "不负责元数据记账，也不负责合并与检索逻辑。",
        "refs": [
            {"path": "quickwit/quickwit-storage/src/storage.rs",
             "symbols": ["Storage", "ObjectMetadata", "get_slice", "bulk_delete"]},
            {"path": "quickwit/quickwit-storage/src/storage_resolver.rs",
             "symbols": ["StorageResolver", "resolve"]},
            {"path": "quickwit/quickwit-storage/src/bundle_storage.rs",
             "symbols": ["BundleStorage", "locate_split_footer_range",
                         "SPLIT_FOOTER_TRAILER_MAGIC"]},
            {"path": "quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs",
             "symbols": ["S3CompatibleObjectStorage", "create_s3_client", "MD5_CHUNK_SIZE"]},
            {"path": "quickwit/quickwit-storage/src/versioned_component.rs",
             "symbols": ["VersionedComponent", "MAGIC_NUMBER"]},
        ],
    },

    # ============ E-删除与集群 ============
    {
        "feature_group": "E-删除与集群",
        "feature": "delete-task-opstamp",
        "title": "删除任务的 opstamp 传播与 stale split 清扫",
        "page_file": "e01-delete-task-opstamp.md",
        "boundary": "负责 delete task 的 opstamp 分配与下发、按 split 判断是否需要重写、"
                    "重写后回收被替换的 split；不负责普通写入与合并决策。",
        "refs": [
            {"path": "quickwit/quickwit-janitor/src/actors/delete_task_planner.rs",
             "symbols": ["DeleteTaskPlanner", "NUM_STALE_SPLITS_TO_FETCH",
                         "ongoing_delete_operations_inventory"]},
            {"path": "quickwit/quickwit-janitor/src/actors/delete_task_pipeline.rs",
             "symbols": ["DeleteTaskPipeline"]},
            {"path": "quickwit/quickwit-indexing/src/actors/merge_executor.rs",
             "symbols": ["MergeExecutor", "MergeOperationType", "process_merge"]},
            {"path": "quickwit/quickwit-index-management/src/garbage_collection.rs",
             "symbols": ["run_garbage_collect", "delete_splits_from_storage_and_metastore",
                         "DELETE_SPLITS_BATCH_SIZE"]},
            {"path": "quickwit/quickwit-proto/protos/quickwit/metastore.proto",
             "symbols": ["LastDeleteOpstamp", "UpdateSplitsDeleteOpstamp"]},
        ],
    },
    {
        "feature_group": "E-删除与集群",
        "feature": "cluster-gossip",
        "title": "Chitchat 集群成员与就绪状态",
        "page_file": "e02-cluster-gossip.md",
        "boundary": "负责基于 chitchat 的成员表、节点键值（服务集、就绪、可用区）、"
                    "变更事件流与节点摘要接口；不负责作业调度决策本身。",
        "refs": [
            {"path": "quickwit/quickwit-cluster/src/cluster.rs",
             "symbols": ["Cluster", "change_stream_with_initial", "parse_indexing_tasks",
                         "ready_nodes"]},
            {"path": "quickwit/quickwit-cluster/src/member.rs",
             "symbols": ["ClusterMember", "ENABLED_SERVICES_KEY", "READINESS_KEY",
                         "is_ready"]},
            {"path": "quickwit/quickwit-cluster/src/change.rs",
             "symbols": ["ClusterChange", "compute_cluster_change_events",
                         "ClusterChangeStream"]},
            {"path": "quickwit/quickwit-proto/protos/quickwit/cluster.proto",
             "symbols": ["ChitchatId", "NodeState", "ClusterService"]},
        ],
    },
]
