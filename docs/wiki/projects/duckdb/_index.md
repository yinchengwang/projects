---
project: duckdb
page_type: overview
display_name: DuckDB
repo: https://github.com/duckdb/duckdb
license: MIT
language: C++
stars: 43261
stars_as_of: 2026-11-23
refs:
  - path: src/include/duckdb/common/types/data_chunk.hpp
    symbols: [DataChunk, Flatten]
  - path: src/include/duckdb/optimizer/optimizer.hpp
    symbols: [Optimizer, Optimize]
  - path: src/include/duckdb/parallel/pipeline.hpp
    symbols: [Pipeline, Schedule]
---

## 一句话职责

DuckDB 是进程内（in-process）列式分析数据库，用向量化执行、列段压缩、规则优化和管线并行把 OLAP 查询压到单机本地。

## 机制是什么

**盘点范围：`src/` 下 3,634 个文件、约 80.4 万行。** 按顶层目录：`include/` 252,442 行（1,715 文件）、`common/` 100,554 行、`execution/` 70,519 行、`function/` 70,191 行、`storage/` 60,764 行、`optimizer/` 59,613 行、`parser/` 57,261 行、`planner/` 54,634 行、`main/` 51,996 行、`catalog/` 10,612 行、`parallel/` 9,668 行、`transaction/` 3,173 行、`logging/` 2,023 行。

DuckDB 的价值不在「功能多」，而在**把分析型数据库的四个关键机制做到同一份代码里并且默认可运行**：

- **向量化执行**：`DataChunk` 以 `STANDARD_VECTOR_SIZE=2048` 行为批，`VectorType` 有 FLAT / CONSTANT / DICTIONARY / SEQUENCE / FSST / SHREDDED 六种形态——**压缩形态也是向量形态**。
- **列段压缩**：`CompressionFunction` 是一组回调，候选算法按「init_analyze → analyze → final_analyze」三步打分竞争上岗。
- **规则优化器 + 代价型连接顺序**：`RunBuiltInOptimizers` 是固定的规则序列；`JoinOrderOptimizer` 用 DPHyp 精确枚举，10,000 对预算后退化到贪心。
- **管线并行**：`Pipeline` 切成 source→operators→sink，`MetaPipeline` 管依赖，`TaskScheduler` 按生产者令牌派任务。

## 怎么实现的

本文按五组展开 10 篇机制页。

**A 向量化执行。** 数据容器那篇讲 `DataChunk::Append`/`SetChildCardinality` 的基数硬约束、`Vector::ToUnifiedFormat` 对复杂形态先扁平化、以及 `SelectionVector::get_index` 的零成本默认路径。表达式执行那篇讲 `ExpressionExecutor` 的 `Execute`/`ExecuteExpression`/`SelectExpression` 三入口、`EvaluateScalar` 复用批量路径做常量折叠、以及 `TryEvaluateScalar` 把折叠失败变成可恢复探测。

**B 列式存储与压缩。** 列段扫描那篇讲 `BeginScanVectorInternal` 的跨段续扫、`SelectVector` 的重基选择向量、`FilterVector` 的段内过滤与 `CheckZonemap` 的提前淘汰。压缩编解码那篇讲三步分析协议、`CompressionType` 的 16 种编码、bitpacking 的位宽统计与 `CompressionTypeIsAvailable` 的版本兼容。

**C 查询优化与计划。** 优化器管线那篇讲 `RunOptimizer` 的中断检查/禁用/计时/验证四步、`RunBuiltInOptimizers` 的固定顺序与两次 `JOIN_ELIMINATION` 反馈回路。连接顺序那篇讲超图建模、`MAX_RECURSION_DEPTH` 与 `pairs >= 10000` 两道预算、`FilterPushdown` 的屏障判定。

**D 事务与并行运行时。** 事务与 WAL 那篇讲 `UndoBuffer` 同时驱动提交/回滚/WAL、WAL 的「长度+校验和+负载」记录格式与不校验版本头的取舍。管线调度那篇讲 `Schedule` 的并行尝试与串行保底、`TryGetMaxThreads` 的能力探测、以及 sink 的分区要求是硬错误。

**E 函数扩展与绑定。** 函数目录那篇讲 `SimpleFunction`/`FunctionProperties`/`FunctionSet` 的签名与属性、`CatalogSet` 的目录版本链。解析绑定那篇讲 Parser/Binder/ExtensionLoader 三段分离、子查询作用域链、扩展独立 schema。

## 关键取舍

**源码事实：** 上述机制均由 `src/` 下真实 C++ 类与函数实现：2048 行批宽来自 `vector_size.hpp`，压缩回调协议写在 `compression_function.hpp` 的注释里，DPHyp 的 10,000 pair 预算在 `dphyp_enumerator.cpp`，并行回退在 `pipeline.cpp`。

**架构推论：** 嵌入式数据库优先保证单进程内存局部性、可预测终止和协议自描述——这解释了为什么 DuckDB 用固定规则顺序、硬预算和「版本头不校验」。

**与主核对照：** `engine/db/` 用 4096 字节页、Clock 替换缓冲池、WAL/MVCC/catalog、SPI 注册与 EXPLAIN；DuckDB 在向量形态、列段压缩和并行管线上明显更成熟，而主核在页碎片诊断、LSN/快照可观测与 PG 风格目录上更有工程纪律。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/common/types/data_chunk.hpp` | `DataChunk` | 批量列容器 |
| `src/include/duckdb/execution/expression_executor.hpp` | `ExpressionExecutor` | 表达式批量求值 |
| `src/include/duckdb/storage/table/column_data.hpp` | `ColumnData` | 列段扫描 |
| `src/include/duckdb/function/compression_function.hpp` | `CompressionFunction` | 压缩回调协议 |
| `src/include/duckdb/optimizer/optimizer.hpp` | `Optimizer` | 规则优化管线 |
| `src/optimizer/join_order/join_order_optimizer.cpp` | `JoinOrderOptimizer` | 连接顺序搜索 |
| `src/include/duckdb/transaction/undo_buffer.hpp` | `UndoBuffer` | 撤销条目链表 |
| `src/include/duckdb/parallel/pipeline.hpp` | `Pipeline` | 并行管线 |
| `src/include/duckdb/function/function_set.hpp` | `ScalarFunctionSet` | 函数重载分派 |
| `src/include/duckdb/parser/parser.hpp` | `Parser` | SQL 解析 |

## 参考

- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)
- [DuckDB 官方文档](https://duckdb.org/docs/)
- [DuckDB：SQLite for Analytics（arXiv）](https://arxiv.org/abs/1502.03167)

## 与主核 / AI 的关系

DuckDB 与 `engine/db/` 在五个问题上同构：**批式执行**（`DataChunk` vs `BatchCtx`/`VEC_BATCH=1024`）、**存储与缓冲**（列段 vs 4096 字节页的 Clock 缓冲池）、**事务日志**（`WriteAheadLog`+`UndoBuffer` vs `wal_append_xid`+`mvcc_visible`）、**代价决策**（`CostModel` vs `exec_cost_decide`+`EXPLAIN`）、**注册与扩展**（`FunctionSet`/`ExtensionLoader` vs SPI `registry.c`）。

差距也很具体：DuckDB 的六种向量形态、列段压缩回调和 Pipeline DAG 是主核目前没有的；主核的 `page_fragmentation()`、`wal_flushed_lsn`、`pg_settings.source` 风格的配置来源与 `pg_locks` 风格锁视图，则是 DuckDB 没有显式暴露的可观测面。**「机制成熟」与「状态可查」是两件事**——这正是本组页面反复对照的焦点。

对 agent 工程最直接的价值有五条。其一，**批量接口优先**：工具调用、嵌入计算、存储写入尽量成批。其二，**压缩形态也是一等公民**：常量/字典值保持懒解码。其三，**搜索必须有预算与降级**：DPHyp 的 10,000 pair 是范例。其四，**能力探测失败要回退串行**：`TryGetMaxThreads` 的纪律。其五，**决策理由要能查询**：agent 的规划与执行 trace 应结构化、可追问。
