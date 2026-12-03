# -*- coding: utf-8 -*-
"""typedb 机制清单（Wiki 生产项目）。

盘点范围：`.cache/repos/typedb` codeload tarball，共 841 文件；其中 Rust 源文件约
591 个、约 23 万行。Cargo workspace 含 18 个业务 crate，主力分区：concept/
（49 文件、3.5 万行，thing/type 双层概念模型与校验）、executor/（70 文件、2.9 万行，
流水线/指令/表化函数）、compiler/（62 文件、2.2 万行，类型推断/变换/执行计划）、
server/（74 文件、1.8 万行，gRPC/HTTP 服务面）、encoding/（51 文件、1.2 万行，
RocksDB key 布局与值编码）、storage/（40 文件、1.0 万行，快照/MVCC/隔离/恢复）、
database/（24 文件、0.97 万行，事务与库管理）、durability/（9 文件，WAL 与崩溃恢复）。

TypeDB 是 TypeQL 的类型化图数据库；**本版本源码里没有经典的规则/推理引擎**
（全仓 `reasoning` 只出现在一条注释里，`reduction` 指聚合 reduce 而非推理）。
真正承担「推理」角色的是递归函数 + 表化（tabling/SCC）求值，故 d02 以真实源码
呈现这一机制，并在页面里明确说明边界，绝不编造规则引擎。

refs 前缀为多 crate 目录的逗号列表。所有符号已按 `\\b<sym>\\b` 词边界正则
逐文件验证（见临时脚本 verify_symbols.py），失败 0 条。
"""

GROUP_ORDER = [
    "A-查询编译与类型",
    "B-Schema 与中间表示",
    "C-查询优化与规划",
    "D-执行与函数",
    "E-事务与持久化",
]

MECHANISM_SPECS = [
    # ============ A-查询编译与类型 ============
    {
        "feature_group": "A-查询编译与类型",
        "feature": "query-pipeline",
        "title": "查询解析、翻译与缓存流水线",
        "page_file": "a01-query-pipeline.md",
        "boundary": "负责把 TypeQL 文本解析为 AST、翻译为 IR 阶段序列并管理三级缓存；"
                    "不负责类型推断、执行计划的生成或实际执行。",
        "refs": [
            {"path": "query/query_manager.rs",
             "symbols": ["QueryManager", "parse", "translate", "execute_schema", "ParsedQuery"]},
            {"path": "ir/translation/pipeline.rs",
             "symbols": ["TranslatedPipeline", "translate_pipeline", "TranslatedStage",
                         "translate_pipeline_stages", "translate_stage"]},
        ],
    },
    {
        "feature_group": "A-查询编译与类型",
        "feature": "type-inference",
        "title": "模式约束上的类型推断",
        "page_file": "a02-type-inference.md",
        "boundary": "负责从标签/kind/能力约束出发为每个变量计算可能的类型集合并迭代传播；"
                    "不负责具体数据读取、不负责生成执行指令。",
        "refs": [
            {"path": "compiler/annotation/inference/type_seeder.rs",
             "symbols": ["TypeGraphSeedingContext", "TypeInferenceGraph", "seed_types",
                         "propagate_vertex_annotations", "prune_abstract_types_from_thing_vertex_annotations_recursive"]},
            {"path": "compiler/annotation/type_inference.rs",
             "symbols": ["TypeInferenceMode", "resolve_value_types", "get_all_concept_types"]},
            {"path": "compiler/annotation/inference/match_inference.rs",
             "symbols": ["TypeInferenceGraph", "TypeInferenceEdge", "TypeInferenceExpression"]},
        ],
    },

    # ============ B-Schema 与中间表示 ============
    {
        "feature_group": "B-Schema 与中间表示",
        "feature": "schema-define",
        "title": "Schema 定义与能力约束写入",
        "page_file": "b01-schema-define.md",
        "boundary": "负责把 define 语句中的类型、角色、owns/plays/relates 与注解落到快照；"
                    "不负责数据实例的写入、不负责查询规划。",
        "refs": [
            {"path": "query/define.rs",
             "symbols": ["execute", "process_type_definitions", "define_types", "define_sub",
                         "define_owns_with_annotations", "define_relates_with_annotations"]},
            {"path": "concept/type_/sub.rs",
             "symbols": ["Sub", "SubAnnotation", "Capability", "set_annotation"]},
            {"path": "concept/type_/owns.rs",
             "symbols": ["Owns", "OwnsAnnotation", "is_key", "get_constraint_unique", "get_constraints_regex"]},
            {"path": "concept/type_/plays.rs",
             "symbols": ["Plays", "PlaysAnnotation", "set_annotation"]},
            {"path": "concept/type_/relates.rs",
             "symbols": ["Relates", "RelatesAnnotation", "set_specialise", "is_implicit"]},
        ],
    },
    {
        "feature_group": "B-Schema 与中间表示",
        "feature": "ir-constraint",
        "title": "IR 约束与合取模式结构",
        "page_file": "b02-ir-constraint.md",
        "boundary": "负责把模式表示为变量顶点上的约束集合与嵌套模式树，并给出绑定模式；"
                    "不负责把约束翻译成存储层访问、不负责优化。",
        "refs": [
            {"path": "ir/pattern/constraint.rs",
             "symbols": ["Constraint", "Constraints", "Links", "Has", "Isa", "Unsatisfiable"]},
            {"path": "ir/pattern/conjunction.rs",
             "symbols": ["Conjunction", "NestedPattern", "ConjunctionBuilder", "set_unsatisfiable"]},
        ],
    },

    # ============ C-查询优化与规划 ============
    {
        "feature_group": "C-查询优化与规划",
        "feature": "query-planner",
        "title": "基于统计的束搜索执行计划",
        "page_file": "c01-query-planner.md",
        "boundary": "负责在约束图上做束搜索，决定约束顺序、方向与可连接步骤；"
                    "不负责类型推断、不负责真正执行指令。",
        "refs": [
            {"path": "compiler/executable/match_/planner/plan.rs",
             "symbols": ["plan_conjunction", "beam_search_plan", "MAX_BEAM_WIDTH",
                         "PartialCostPlan", "ConjunctionPlanBuilder"]},
        ],
    },
    {
        "feature_group": "C-查询优化与规划",
        "feature": "static-transformation",
        "title": "静态约束消元与关系索引插入",
        "page_file": "c02-static-transformation.md",
        "boundary": "负责在类型注解之上剪掉不可满足分支与冗余约束、插入关系索引约束；"
                    "不负责代价估算、不负责生成最终执行指令。",
        "refs": [
            {"path": "compiler/transformation/transform.rs",
             "symbols": ["apply_transformations"]},
            {"path": "compiler/transformation/redundant_constraints.rs",
             "symbols": ["optimize_away_statically_unsatisfiable_conjunctions",
                         "prune_redundant_roleplayer_deduplication"]},
        ],
    },

    # ============ D-执行与函数 ============
    {
        "feature_group": "D-执行与函数",
        "feature": "pipeline-execution",
        "title": "分阶段流水线执行器",
        "page_file": "d01-pipeline-execution.md",
        "boundary": "负责把可执行阶段装配成批式迭代器流水线并区分只读/写入阶段；"
                    "不负责生成阶段内容、不负责存储层事务提交。",
        "refs": [
            {"path": "executor/pipeline/pipeline.rs",
             "symbols": ["Pipeline", "build_read_pipeline", "ReadPipelineStage",
                         "MatchStageExecutor", "InsertStageExecutor", "WritePipelineStage"]},
            {"path": "executor/pipeline/stage.rs",
             "symbols": ["StageAPI", "ReadStageIterator", "WriteStageIterator", "ExecutionContext"]},
        ],
    },
    {
        "feature_group": "D-执行与函数",
        "feature": "recursive-tabling",
        "title": "递归函数与表化求值",
        "page_file": "d02-recursive-tabling.md",
        "boundary": "负责识别函数依赖环、按 SCC 决定 tabling 并用答案表+挂起恢复求值递归函数；"
                    "不负责函数语法解析、不负责数据写入。",
        "refs": [
            {"path": "compiler/executable/function/recursion_analyser.rs",
             "symbols": ["determine_compilation_order_and_tabling_types",
                         "determine_post_order_and_cycle_breakers", "assign_scc",
                         "FunctionTablingType", "StronglyConnectedComponentID"]},
            {"path": "executor/read/tabled_functions.rs",
             "symbols": ["TabledFunctions", "CallKey", "TabledFunctionState",
                         "TabledFunctionPatternExecutorState", "FunctionTablingType"]},
            {"path": "executor/read/tabled_call_executor.rs",
             "symbols": ["TabledCallExecutor", "TabledCallResult", "TabledCallExecutorState"]},
        ],
    },

    # ============ E-事务与持久化 ============
    {
        "feature_group": "E-事务与持久化",
        "feature": "transaction-snapshot",
        "title": "事务句柄与可读写快照",
        "page_file": "e01-transaction-snapshot.md",
        "boundary": "负责把数据库、快照与各类 manager 组合为读写事务句柄并提供快照读取/写入接口；"
                    "不负责 WAL 落盘、不负责约束校验。",
        "refs": [
            {"path": "database/transaction.rs",
             "symbols": ["TransactionRead", "TransactionWrite", "CommitIntent", "TransactionId",
                         "open_with_concept_persistence_guarantees"]},
            {"path": "storage/snapshot/snapshot.rs",
             "symbols": ["ReadableSnapshot", "WritableSnapshot", "SnapshotLookupMode",
                         "get_in_lookup_mode", "visit_writes_in_range"]},
        ],
    },
    {
        "feature_group": "E-事务与持久化",
        "feature": "wal-mvcc-recovery",
        "title": "WAL 提交、MVCC 验证与恢复",
        "page_file": "e02-wal-mvcc-recovery.md",
        "boundary": "负责 WAL 记录写入与 fsync、提交冲突验证、RocksDB 批量写与崩溃后重放；"
                    "不负责查询执行、不负责 schema 定义。",
        "refs": [
            {"path": "durability/wal.rs",
             "symbols": ["WAL", "FsyncThread", "sequenced_write", "MAX_WAL_FILE_SIZE", "RecordIterator"]},
            {"path": "storage/isolation_manager.rs",
             "symbols": ["IsolationManager", "Timeline", "validate_commit", "ValidatedCommit", "watermark"]},
            {"path": "storage/write_batches.rs",
             "symbols": ["WriteBatches", "WriteBatch", "from_operations"]},
            {"path": "storage/recovery/commit_recovery.rs",
             "symbols": ["load_commit_data_from", "RecoveryCommitStatus", "StatusRecord"]},
        ],
    },
]
