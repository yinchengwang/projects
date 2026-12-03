# -*- coding: utf-8 -*-
"""terminusdb 机制清单（wiki 生产）。

源码锚点：.cache/repos/terminusdb（codeload tarball，629 文件）。
盘点：src/ 261 文件约 23.34 万行，src/core 161872/149、src/rust 44088/64、
src/server 9908/9；builtin_plugins 33998/13。Prolog 主力：json.pl 18900 行、
woql_compile.pl 12158 行、migration.pl 6652 行、api_document.pl 5272 行。
所有 refs 符号均先经词边界正则脚本逐条验证。
"""

GROUP_ORDER = [
    "A-WOQL与编译",
    "B-Schema与推理",
    "C-文档与图存储",
    "D-版本与事务",
    "E-迁移与服务",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-WOQL与编译",
        "feature": "woql-compiler",
        "title": "WOQL 查询到 Prolog 目标的编译",
        "page_file": "a01-woql-compiler.md",
        "boundary": "负责把 WOQL AST 编译为可执行的 Prolog 目标并维护查询上下文；不负责 HTTP 路由，不负责物理索引。",
        "refs": [
            {"path": "src/core/query/woql_compile.pl",
             "symbols": ["compile_query", "empty_context", "query_context", "merge_output_bindings", "trampoline", "defined_predicate", "mode_for"]},
            {"path": "src/core/query/json_woql.pl",
             "symbols": ["json_woql", "woql_context", "json_value_cast_type"]},
        ],
    },
    {
        "feature_group": "A-WOQL与编译",
        "feature": "query-reorder",
        "title": "合取重排与代数代价排序",
        "page_file": "a02-query-reorder.md",
        "boundary": "负责按 mode 与代价重排 WOQL 合取项、压平逻辑代数；不负责编译后的图查询执行，不负责结果序列化。",
        "refs": [
            {"path": "src/core/query/reorder.pl",
             "symbols": ["optimize_read_order", "po_comp", "commutative_partitions", "deep_order", "undummy_bind"]},
            {"path": "src/core/query/algebra.pl",
             "symbols": ["termlist_conjunction", "termlist_disjunction", "conjunct", "precedence"]},
            {"path": "src/core/query/definition.pl",
             "symbols": ["definition", "cost", "metasub"]},
        ],
    },
    {
        "feature_group": "B-Schema与推理",
        "feature": "schema-modeling",
        "title": "类、属性键与类型描述符建模",
        "page_file": "b01-schema-modeling.md",
        "boundary": "负责用 sys:Class 图节点表达类、属性、键与基数并把属性值域解析为类型描述符；不负责实例写入，不负责版本提交。",
        "refs": [
            {"path": "src/core/document/schema.pl",
             "symbols": ["class_predicate_type", "type_descriptor", "is_key", "is_schemaless", "concrete_subclass", "schema_property_is_mandatory", "is_schema_enum"]},
        ],
    },
    {
        "feature_group": "B-Schema与推理",
        "feature": "type-inference",
        "title": "类型推断与分层约束验证",
        "page_file": "b02-type-inference.md",
        "boundary": "负责为无显式类型的文档推断唯一主类型并按需触发 refute 约束检查；不负责 schema 迁移计划，不负责 HTTP 认证。",
        "refs": [
            {"path": "src/core/document/inference.pl",
             "symbols": ["infer_type", "check_type", "no_unique_type_for_document", "candidate_subsumed_", "inference_level_set"]},
            {"path": "src/core/document/validation.pl",
             "symbols": ["refute_validation_objects", "needs_schema_instance_validation", "migration_is_weakening"]},
        ],
    },
    {
        "feature_group": "C-文档与图存储",
        "feature": "json-ld",
        "title": "JSON-LD 文档到三元组的映射",
        "page_file": "c01-json-ld.md",
        "boundary": "负责把嵌套 JSON 文档展开为 RDF 三元组并在读取时还原，含内容寻址哈希；不负责磁盘页布局，不负责分支合并。",
        "refs": [
            {"path": "src/core/document/json_rdf.pl",
             "symbols": ["json_document_triple", "json_subdocument_triple", "json_type_rdf_type", "json_pieces_hash", "is_json_document_type"]},
            {"path": "src/core/document/json.pl",
             "symbols": ["json_elaborate", "insert_document", "get_document", "idgen_uuid_v7"]},
            {"path": "src/core/document/normalize.pl",
             "symbols": ["normalize_document"]},
        ],
    },
    {
        "feature_group": "C-文档与图存储",
        "feature": "triplestore-layer",
        "title": "三元组存储与持久层实体",
        "page_file": "c02-triplestore-layer.md",
        "boundary": "负责打开归档或 gRPC 三元组存储、按命名图读写四元组，并把层标识注册为图节点；不负责 WOQL 编译，不负责提交图遍历。",
        "refs": [
            {"path": "src/core/triple/triplestore.pl",
             "symbols": ["xrdf", "xquad", "xrdf_added", "xrdf_deleted", "safe_open_named_graph", "default_triple_store"]},
            {"path": "src/core/transaction/layer_entity.pl",
             "symbols": ["has_layer", "layer_id_uri", "insert_layer_object"]},
        ],
    },
    {
        "feature_group": "D-版本与事务",
        "feature": "commit-graph",
        "title": "提交图、分支头与公共祖先",
        "page_file": "d01-commit-graph.md",
        "boundary": "负责把每次写操作变成带 parent 的 commit 节点、移动分支 head 并计算最近公共祖先；不负责磁盘层格式，不负责 HTTP 会话。",
        "refs": [
            {"path": "src/core/transaction/ref_entity.pl",
             "symbols": ["branch_head_commit", "insert_child_commit_object", "insert_commit_object_on_branch", "most_recent_common_ancestor", "commit_uri_to_history_commit_ids", "layer_uri_for_commit"]},
            {"path": "src/core/document/history.pl",
             "symbols": ["document_history", "commits_changed_id", "commit_info_dict", "squashed_delta_transaction"]},
        ],
    },
    {
        "feature_group": "D-版本与事务",
        "feature": "transaction-consistency",
        "title": "事务重试与数据版本一致性",
        "page_file": "d02-transaction-consistency.md",
        "boundary": "负责用 with_transaction 包裹写操作、冲突时退避重试并以 data_version_guard 做 CAS 校验；不负责 diff 计算，不负责索引刷新。",
        "refs": [
            {"path": "src/core/transaction/database.pl",
             "symbols": ["with_transaction", "retry_transaction", "compute_backoff", "multi_transaction", "partial_commits", "assert_data_version_at_commit", "data_version_guard", "throw_data_version_cas_lost"]},
            {"path": "src/core/transaction/validate.pl",
             "symbols": ["commit_validation_objects", "validate_validation_objects", "graph_validation_obj"]},
        ],
    },
    {
        "feature_group": "E-迁移与服务",
        "feature": "schema-migration",
        "title": "模式迁移计划与弱化推断",
        "page_file": "e01-schema-migration.md",
        "boundary": "负责推断弱化或强化迁移操作、预演预期模式并对实例做批量改写；不负责提交图移动，不负责 WAL 落盘。",
        "refs": [
            {"path": "src/core/document/migration.pl",
             "symbols": ["plan_schema_migration", "stage_schema_migration", "infer_weakening_migration", "operations_are_weakening", "type_weaken", "perform_instance_migration"]},
        ],
    },
    {
        "feature_group": "E-迁移与服务",
        "feature": "index-http-api",
        "title": "增量索引与 HTTP 请求调度",
        "page_file": "e02-index-http-api.md",
        "boundary": "负责按提交差量刷新索引并处理 HTTP 文档路由与 worker 队列；不负责事务提交本身，不负责模式推断。",
        "refs": [
            {"path": "src/server/routes.pl",
             "symbols": ["document_handler", "db_handler", "authenticate", "api_report_errors"]},
            {"path": "src/server/routes/request_worker_pool.pl",
             "symbols": ["dispatch_request", "worker_pool_stats", "worker_busy_stats"]},
            {"path": "src/core/api/api_indexer.pl",
             "symbols": ["api_indexable", "indexer_process_commit", "schema_store_indices"]},
        ],
    },
]
