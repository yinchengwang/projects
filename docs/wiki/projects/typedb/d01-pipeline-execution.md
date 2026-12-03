---
project: typedb
feature: pipeline-execution
page_type: feature
schema_version: 1
refs:
  - path: executor/pipeline/pipeline.rs
    symbols: [Pipeline, build_read_pipeline, ReadPipelineStage, MatchStageExecutor, InsertStageExecutor, WritePipelineStage]
  - path: executor/pipeline/stage.rs
    symbols: [StageAPI, ReadStageIterator, WriteStageIterator, ExecutionContext]
---
## 一句话职责

`Pipeline` 把已编译的 `ExecutableStage` 序列装配成批式迭代器流水线，用 `ReadPipelineStage`/`WritePipelineStage` 两个类型参数把只读与写入执行路径在类型层面分开；它不生成阶段内容，也不负责事务提交。

## 机制是什么

`Pipeline<Snapshot, Nonterminals>` 持有 `initial_iterator`、`stages: Vec<Nonterminals>`、`named_outputs`、`pipeline_structure`、`fetch` 与 `context: ExecutionContext<Snapshot>`。`Nonterminals: StageAPI<Snapshot>` 是抽象参数，`build_read_pipeline` 实例化为 `ReadPipelineStage<Snapshot>`，写路径则是 `WritePipelineStage<Snapshot>`。类型参数使只读流水线在构造时就能拒绝 Insert/Update/Put/Delete 阶段——源码对每个写阶段返回 `InvalidReadPipelineStage`，错误信息带阶段名字符串。

`ReadStageIterator` 是流水线内部的游标抽象，有 `Initial` 变体包装 `InitialStage`。`initial_iterator` 来自 `given_batch`，没有 given 时是一个空批；`InitialStage::new(given_batch)` 把外部传入的行作为流水线的第一行来源。每个阶段实现 `StageAPI`，执行器通过 `ReadStageIterator`/`WriteStageIterator` 在阶段间传递批次。`ExecutionContext` 持有快照、`ThingManager`、`FunctionManager`、参数注册表与 `QueryProfile`，是阶段执行时的共享环境。

## 怎么实现的

`build_read_pipeline` 先从 `executable_stages.last().unwrap().output_row_mapping()` 取最后阶段的输出位置，据此构造 `named_outputs`；随后用 `ExecutionContext::new_with_profile` 装配上下文，建立 `InitialStage` 与 `ReadStageIterator::Initial`。若存在 `executable_given`，先压入 `GivenStageExecutor`，再按 `ExecutableStage` 变体逐个分派：`Match` → `MatchStageExecutor`，`Select` → `SelectStageExecutor`，`Sort` → `SortStageExecutor`，`Distinct`、`Offset`、`Limit`、`Require`、`Reduce` 各自对应执行器；写阶段一律报错。最后调用 `build_with_fetch` 把 fetch 执行器、`named_outputs` 与 `pipeline_structure` 一起封入 `Pipeline`。

`build_with_fetch` 用 `last_stage_output_positions` 与 `variable_names` 反查生成 `HashMap<String, VariablePosition>`；当存在 fetch 时 `rows_positions()` 返回 None，表示调用方不应按命名列读取行。`pipeline_structure` 只在分支数少于 64 时传给执行器，说明结构信息在高度分支查询下会被主动丢弃以控制开销。

写流水线 `build_write_pipeline` 的分支结构类似，但允许 Insert/Update/Put/Delete 阶段进入 `WritePipelineStage`。`StageAPI` 在 `stage.rs` 中把输入迭代器类型、执行与重置操作统一，使流水线可以按批次拉取而非一次性物化全部结果。

## 关键取舍

**源码事实：** 流水线用 `Nonterminals` 类型参数区分读/写；只读构造对每个写阶段报 `InvalidReadPipelineStage`；`given` 由 `InitialStage` 注入；`pipeline_structure` 在分支数 ≥64 时不传；fetch 存在时 `rows_positions()` 返回 None。

**架构推论：**

- 用类型参数而非运行时 flag 区分读/写，可以在编译期挡住一整类非法阶段组合。
- 批次迭代而非全量物化，让大结果集可以流式消费，也便于中断。
- 主动丢弃高度分支查询的结构信息，是用可观测性换内存/拷贝开销的明确取舍。

**而有一处主核明显更强：** `engine/db/` 的 `exec_volcano.c` 以统一的 Volcano 算子接口串联执行，`frame_domain.c` 有明确的帧布局与列访问契约；TypeDB 的阶段执行器分散在多个文件、靠泛型参数与枚举分派协作。主核在「算子接口与行布局的稳定性」上更强，TypeDB 用类型安全换来了读/写路径的静态隔离。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `executor/pipeline/pipeline.rs` | `Pipeline` | 批式流水线容器 |
| `executor/pipeline/pipeline.rs` | `build_read_pipeline` | 只读阶段装配与写阶段拒绝 |
| `executor/pipeline/pipeline.rs` | `ReadPipelineStage` | 只读阶段枚举 |
| `executor/pipeline/pipeline.rs` | `MatchStageExecutor` | 模式匹配阶段执行器 |
| `executor/pipeline/pipeline.rs` | `InsertStageExecutor` | 插入阶段执行器 |
| `executor/pipeline/pipeline.rs` | `WritePipelineStage` | 写入阶段枚举 |
| `executor/pipeline/stage.rs` | `StageAPI` | 阶段接口抽象 |
| `executor/pipeline/stage.rs` | `ReadStageIterator` | 只读阶段游标 |
| `executor/pipeline/stage.rs` | `WriteStageIterator` | 写入阶段游标 |
| `executor/pipeline/stage.rs` | `ExecutionContext` | 阶段共享执行环境 |

## 参考

- [TypeDB 文档：查询执行与事务](https://typedb.com/docs/typedb/concepts/transactions)
- [TypeDB 官方仓库：流水线执行器](https://github.com/typedb/typedb/blob/master/executor/pipeline/pipeline.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：用类型参数把读/写执行路径在编译期隔离，比运行时检查更可靠；流水线以批次为单位传递数据，便于中断、背压与剖析；共享执行上下文集中持有快照/manager/参数，避免每个阶段重复传参；把结构元数据设为可选并在高成本时放弃，是明确的性能取舍；fetch 存在时隐藏命名行位置，能防止调用方误读内部表示。对照 `engine/db/` 的 Volcano 执行器与帧布局，TypeDB 更强调类型安全；agent 若同时需要稳定算子接口与阶段隔离，可以借鉴两者各自的做法。
