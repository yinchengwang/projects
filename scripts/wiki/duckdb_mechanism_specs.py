# -*- coding: utf-8 -*-
"""DuckDB 机制清单。

盘点范围：`src/` 下 3,634 个文件、约 80.4 万行。按顶层目录：
`include/` 252,442 行（1,715 文件）、`common/` 100,554 行、`execution/` 70,519 行、
`function/` 70,191 行、`storage/` 60,764 行、`optimizer/` 59,613 行、
`parser/` 57,261 行、`planner/` 54,634 行、`main/` 51,996 行、`catalog/` 10,612 行、
`parallel/` 9,668 行、`transaction/` 3,173 行、`logging/` 2,023 行。
扩展与测试目录不在盘点范围（`extension/`、`test/`、`tools/` 未检出）。

DuckDB 是一个**进程内（in-process）列式 OLAP 数据库**，用 C++ 实现，作者把它叫做
「SQLite for analytics」。它的价值不在「功能多」，而在于**把分析型数据库的四个关键机制做到了同一份
代码里，并且默认可运行**：

- **向量化执行模型**：`DataChunk` 承载 `STANDARD_VECTOR_SIZE`（2048）行，
  `Vector` 有 `FLAT_VECTOR` / `CONSTANT_VECTOR` / `DICTIONARY_VECTOR` / `SEQUENCE_VECTOR`
  / `FSST_VECTOR` / `SHREDDED_VECTOR` 六种形态——**「压缩形态也是向量形态」**，
  算子不必拷贝就能处理常量列、字典列。
- **列段（ColumnSegment）+ 压缩函数回调**：`CompressionFunction` 是一组函数指针
  （`compression_init_analyze_t` / `compression_analyze_t` / `compression_final_analyze_t`
  / `compression_scan_vector_t` …），**压缩算法通过「分析打分」竞争上岗**，
  `CompressionType` 枚举里有 RLE / BITPACKING / FSST / ZSTD / PATAS / ALP 等 16 种。
- **规则型优化器 + 代价型连接顺序**：`Optimizer::RunBuiltInOptimizers` 是一串固定的
  `RunOptimizer(OptimizerType::X, ...)` 调用顺序；连接顺序由 `JoinOrderOptimizer` 走
  DPHyp 精确枚举，**超过 10,000 对（pair）就退化到贪心**（`dphyp_enumerator.cpp` 里的
  `if (pairs >= 10000)`）。
- **管线并行**：`Pipeline` 把 `PhysicalOperator` 链切成「源 → 中间算子 → 汇」
  （`sink`），`MetaPipeline` 管依赖，`TaskScheduler` 按 `ProducerToken` 调度任务；
  `Pipeline::Schedule` 里先试 `ScheduleParallel`，不行才 `ScheduleSequentialTask`。

**三个独有机制面**（与同仓其它 C++ 项目最不一样的地方）：

1. **向量形态与表达式执行解耦**：`ExpressionExecutor` 只认 `UnifiedVectorFormat`，
   `Vector::Flatten` / `ToUnifiedFormat` 把六种形态归一成「取值指针 + 有效性掩码 + 选择向量」
   三件套，`ExecuteExpression` 因此不需要为每种向量形态写一份实现。
2. **压缩候选的「三步打分」协议**：`init_analyze` → `analyze`（可提前返回 `false` 淘汰）
   → `final_analyze`（返回 `idx_t` 分数），`CompressionFunction` 头文件注释把这个协议
   写成三步流水线式的说明。
3. **事务撤销缓冲（UndoBuffer）与 WAL 同源**：`UndoBuffer::WriteToWAL` 与
   `UndoBuffer::Commit` / `Rollback` 共用同一份条目链表，**「写日志、提交、回滚」是同一批
   undo entry 的三种消费方式**。

源码锚点：`duckdb@793e4b0`（`.cache/repos/duckdb`，sparse checkout 仅检出 `src/`）。
"""

GROUP_ORDER = [
    "A-向量化执行",
    "B-列式存储与压缩",
    "C-查询优化与计划",
    "D-事务与并行运行时",
    "E-函数扩展与绑定",
]

MECHANISM_SPECS = [
    # ============ A-向量化执行 ============
    {
        "feature_group": "A-向量化执行",
        "feature": "vectorized-chunk",
        "title": "DataChunk 与六种向量形态",
        "page_file": "a01-vectorized-chunk.md",
        "boundary": "负责以 2048 行固定容量的列向量承载批量数据，并在引用/切片/扁平化之间转换形态；"
                    "不负责算子调度、不负责表达式求值。",
        "refs": [
            {"path": "src/include/duckdb/common/types/data_chunk.hpp",
             "symbols": ["DataChunk", "Initialize", "Append", "Flatten", "ToUnifiedFormat"]},
            {"path": "src/include/duckdb/common/types/vector.hpp",
             "symbols": ["Vector", "Flatten", "ToUnifiedFormat", "GetVectorType"]},
            {"path": "src/include/duckdb/common/enums/vector_type.hpp",
             "symbols": ["VectorType", "FLAT_VECTOR", "DICTIONARY_VECTOR", "SEQUENCE_VECTOR"]},
            {"path": "src/common/types/data_chunk.cpp",
             "symbols": ["DataChunk", "Append", "Flatten", "Slice", "ReferenceColumns"]},
        ],
    },
    {
        "feature_group": "A-向量化执行",
        "feature": "expression-executor",
        "title": "表达式批量求值与选择向量",
        "page_file": "a02-expression-executor.md",
        "boundary": "负责把绑定后的表达式树按批求值到 Vector/DataChunk，并把布尔表达式转成选择向量；"
                    "不负责 SQL 解析、不负责算子流水。",
        "refs": [
            {"path": "src/include/duckdb/execution/expression_executor.hpp",
             "symbols": ["ExpressionExecutor", "Execute", "ExecuteExpression",
                         "SelectExpression", "InitializeState"]},
            {"path": "src/execution/expression_executor.cpp",
             "symbols": ["ExpressionExecutor", "Execute", "ExecuteExpression",
                         "SelectExpression", "EvaluateScalar"]},
        ],
    },

    # ============ B-列式存储与压缩 ============
    {
        "feature_group": "B-列式存储与压缩",
        "feature": "column-scan",
        "title": "列段扫描与选择下推",
        "page_file": "b01-column-scan.md",
        "boundary": "负责在列段上做向量扫描、选择、过滤与跨段推进，并把 zone map 检查前置；"
                    "不负责事务可见性判定、不负责压缩算法本身。",
        "refs": [
            {"path": "src/include/duckdb/storage/table/column_data.hpp",
             "symbols": ["ColumnData", "ScanVector", "SelectVector", "FilterVector", "Append"]},
            {"path": "src/storage/table/column_data.cpp",
             "symbols": ["ColumnData", "ScanVector", "SelectVector", "FilterVector",
                         "BeginScanVectorInternal"]},
            {"path": "src/include/duckdb/storage/table/column_segment.hpp",
             "symbols": ["ColumnSegment", "Scan", "Select", "Filter", "Skip"]},
        ],
    },
    {
        "feature_group": "B-列式存储与压缩",
        "feature": "compression-codecs",
        "title": "压缩候选的三步分析与编解码",
        "page_file": "b02-compression-codecs.md",
        "boundary": "负责按物理类型列出候选压缩函数、三步打分选出一种、再以函数指针驱动写入与扫描；"
                    "不负责行组生命周期、不负责缓冲池淘汰。",
        "refs": [
            {"path": "src/include/duckdb/function/compression_function.hpp",
             "symbols": ["CompressionFunction", "compression_init_analyze_t",
                         "compression_analyze_t", "compression_final_analyze_t",
                         "compression_scan_vector_t"]},
            {"path": "src/include/duckdb/common/enums/compression_type.hpp",
             "symbols": ["CompressionType", "COMPRESSION_RLE", "COMPRESSION_BITPACKING",
                         "COMPRESSION_ZSTD", "CompressionTypeIsAvailable"]},
            {"path": "src/storage/compression/bitpacking.cpp",
             "symbols": ["BitpackingInitAnalyze", "BitpackingAnalyze", "BitpackingFinalAnalyze",
                         "BitpackingCompress", "BITPACKING_METADATA_GROUP_SIZE"]},
        ],
    },

    # ============ C-查询优化与计划 ============
    {
        "feature_group": "C-查询优化与计划",
        "feature": "optimizer-pipeline",
        "title": "固定顺序的优化器规则管线",
        "page_file": "c01-optimizer-pipeline.md",
        "boundary": "负责按固定的规则顺序把逻辑计划改写为可执行计划，并支持逐条规则禁用与计时；"
                    "不负责连接顺序搜索、不负责物理算子执行。",
        "refs": [
            {"path": "src/include/duckdb/optimizer/optimizer.hpp",
             "symbols": ["Optimizer", "Optimize", "RunBuiltInOptimizers", "RunOptimizer"]},
            {"path": "src/optimizer/optimizer.cpp",
             "symbols": ["Optimizer", "OptimizeStatement", "RunBuiltInOptimizers", "RunOptimizer"]},
            {"path": "src/include/duckdb/planner/planner.hpp",
             "symbols": ["Planner", "CreatePlan", "Optimize"]},
        ],
    },
    {
        "feature_group": "C-查询优化与计划",
        "feature": "join-order",
        "title": "DPHyp 连接顺序与过滤下推",
        "page_file": "c02-join-order.md",
        "boundary": "负责把连接谓词建模成超图、在预算内搜索连接顺序、并把过滤条件下推到扫描；"
                    "不负责基数统计采集、不负责扫描数据。",
        "refs": [
            {"path": "src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp",
             "symbols": ["JoinOrderOptimizer", "Optimize"]},
            {"path": "src/optimizer/join_order/join_order_optimizer.cpp",
             "symbols": ["JoinOrderOptimizer", "Optimize", "MAX_RECURSION_DEPTH"]},
            {"path": "src/optimizer/join_order/dphyp_enumerator.cpp",
             "symbols": ["DPHypEnumerator", "ResetAfterGraphChange", "pairs"]},
            {"path": "src/include/duckdb/optimizer/filter_pushdown.hpp",
             "symbols": ["FilterPushdown", "Rewrite", "PushdownFilter"]},
        ],
    },

    # ============ D-事务与并行运行时 ============
    {
        "feature_group": "D-事务与并行运行时",
        "feature": "transactions-wal",
        "title": "撤销缓冲与预写日志",
        "page_file": "d01-transactions-wal.md",
        "boundary": "负责事务提交/回滚、撤销条目链表、以及把同一批条目写成 WAL 记录；"
                    "不负责锁管理、不负责查询计划。",
        "refs": [
            {"path": "src/include/duckdb/transaction/duck_transaction.hpp",
             "symbols": ["DuckTransaction", "Commit", "Rollback"]},
            {"path": "src/transaction/duck_transaction.cpp",
             "symbols": ["DuckTransaction", "Commit", "Rollback"]},
            {"path": "src/include/duckdb/transaction/undo_buffer.hpp",
             "symbols": ["UndoBuffer", "CreateEntry", "WriteToWAL", "Rollback"]},
            {"path": "src/include/duckdb/storage/write_ahead_log.hpp",
             "symbols": ["WriteAheadLog", "WriteHeader", "Initialize"]},
        ],
    },
    {
        "feature_group": "D-事务与并行运行时",
        "feature": "pipeline-scheduler",
        "title": "管线依赖与线程任务调度",
        "page_file": "d02-pipeline-scheduler.md",
        "boundary": "负责把物理算子链切成管线、登记管线间依赖、并在线程池里派发管线任务；"
                    "不负责算子内部算法、不负责优化规则。",
        "refs": [
            {"path": "src/include/duckdb/parallel/pipeline.hpp",
             "symbols": ["Pipeline", "PipelineBuildState", "AddPipelineOperator",
                         "Schedule", "GetMaxThreads"]},
            {"path": "src/parallel/pipeline.cpp",
             "symbols": ["Pipeline", "TryGetMaxThreads", "Schedule", "ScheduleSequentialTask"]},
            {"path": "src/include/duckdb/parallel/pipeline_executor.hpp",
             "symbols": ["PipelineExecutor", "Execute"]},
            {"path": "src/include/duckdb/parallel/task_scheduler.hpp",
             "symbols": ["TaskScheduler", "ScheduleTask", "NumberOfThreads"]},
        ],
    },

    # ============ E-函数扩展与绑定 ============
    {
        "feature_group": "E-函数扩展与绑定",
        "feature": "function-catalog",
        "title": "函数集与重载分派",
        "page_file": "e01-function-catalog.md",
        "boundary": "负责把标量/表/聚合/窗口函数按名字聚成函数集、按参数类型选重载、并登记到目录；"
                    "不负责函数体执行循环。",
        "refs": [
            {"path": "src/include/duckdb/function/function_set.hpp",
             "symbols": ["ScalarFunctionSet", "TableFunctionSet", "GetFunctionByArguments"]},
            {"path": "src/include/duckdb/function/function.hpp",
             "symbols": ["Function", "SimpleFunction", "FunctionProperties", "FunctionSignature"]},
            {"path": "src/include/duckdb/catalog/catalog_set.hpp",
             "symbols": ["CatalogSet", "CreateEntry", "GetEntry", "DropEntry"]},
        ],
    },
    {
        "feature_group": "E-函数扩展与绑定",
        "feature": "parser-binder-extension",
        "title": "SQL 解析、绑定与扩展装载",
        "page_file": "e02-parser-binder-extension.md",
        "boundary": "负责把 SQL 文本切成语句、把名字与类型绑到目录对象、并让扩展通过 loader 注册函数；"
                    "不负责优化与执行。",
        "refs": [
            {"path": "src/include/duckdb/parser/parser.hpp",
             "symbols": ["Parser", "ParseQuery", "Tokenize", "KeywordList"]},
            {"path": "src/parser/parser.cpp",
             "symbols": ["Parser", "ParseQuery", "ParseTopLevelStatement"]},
            {"path": "src/include/duckdb/planner/binder.hpp",
             "symbols": ["Binder", "Bind", "BindSelectNode"]},
            {"path": "src/include/duckdb/main/extension/extension_loader.hpp",
             "symbols": ["ExtensionLoader", "RegisterFunction", "UseDedicatedSchemaForExtension"]},
        ],
    },
]
