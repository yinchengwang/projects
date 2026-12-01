---
project: agno
feature: agent-loop
title: Agent 主循环与运行器
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/agent/_run.py
    symbols: [_run, run_dispatch, _arun, register_run, checkpoint_run]
  - path: libs/agno/agno/run/base.py
    symbols: [RunContext, RunStatus]
---
## 一句话职责

`Agent._run` 把一次 agent 运行拆成十六个显式阶段，并统一处理取消、重试、检查点与持久化。

## 机制是什么

**Agno 没有把「跑一次 agent」藏进一个黑箱生成器里，而是把流程写成一份可阅读的清单。** `agent/_run.py` 中 `_run` 的 docstring 原文列出 16 步：

1. Read or create session；
2. Update metadata and session state；
3. Resolve dependencies；
4. Execute pre-hooks；
5. Determine tools for model；
6. Prepare run messages；
7. Start memory creation in background thread；
8. Reason about the task if reasoning is enabled；
9. Generate a response from the Model (includes running function calls)；
10. Update the RunOutput with the model response；
11. Store media if enabled；
12. Convert the response to the structured format if needed；
13. Execute post-hooks；
14. Wait for background memory creation；
15. Create session summary；
16. Cleanup and store the run response and session。

**这份清单不是装饰——它就是函数体的真实骨架。** 函数体先 `register_run(run_context.run_id)` 把本次运行登记进全局取消表，然后进入 `for attempt in range(agent.retries + 1)` 的重试循环，每个阶段之间穿插 `raise_if_cancelled(run_response.run_id)`。

**运行器层做了「同步/异步/流式/后台」四种形态的分发。** `run_dispatch` 与 `arun_dispatch` 是根据 `stream`、`background` 等参数选择具体执行路径的入口；底层对应 `_run` / `_run_stream` / `_arun` / `_arun_stream`。`RunContext`（`run/base.py` 18 行）携带 `run_id`、`session_id`、`output_schema`、`dependencies`、`authorization` 以及运行时解析出的 `tools` / `knowledge` / `members`——**它是整条运行链上唯一贯穿的上下文对象**。

## 怎么实现的

**取消是「全局注册表 + 多点检查」。** `_run` 开头 `register_run(run_context.run_id)`，收尾 `cleanup_and_store`；在每个阶段前调用 `raise_if_cancelled`。异常分支 `except RunCancelledException` 会调 `_handle_run_cancellation` 生成取消事件，再尽力 `cleanup_and_store`，**连失败都写回存储**。`_CANCEL_BYPASS_EVENT_TYPES` 只允许 `RunCancelledEvent` 与 `RunCompletedEvent` 绕过逐事件取消检查，让运行自己的取消处理器能把终止事件吐给流。

**重试靠外层循环，内层模型调用另有 provider 级重试。** Agent 层 `num_attempts = agent.retries + 1`；异常时用 `agent.exponential_backoff` 决定延迟是否 `delay_between_retries * (2**attempt)`。模型层另有 `_invoke_with_retry`（见 b01），两层职责不同。

**检查点是「显式、幂等、可关」。** `checkpoint_run` 的 docstring 写明只在 `agent.checkpoint == "tool-batch"` 生效（`"tools"` 在 2.x 是为 3.0 保留的、会抛 `NotImplementedError`），设置 `RunStatus.running` 与 `last_checkpoint_at_message_index`，再 `persist_run_in_session`。docstring 明确「Idempotent — calling twice in a row writes the same state twice」。调用方需保证 `run_response.messages` 与 `tools` 已经同步（`_sync_run_response_with_model_response`）。

**后台任务用 future 并行、收尾合并指标。** 第 7 步 `start_memory_future` 与 `start_learning_future` 在模型调用前启动；第 14 步 `wait_for_open_threads` 等待，`merge_background_metrics(collect_background_metrics(...))` 把后台耗时并回主指标。

## 关键取舍

**源码事实：** `agent/_run.py`（6726 行）`_run` 的 docstring 原文列 16 步，函数体第 418 行 `register_run(run_context.run_id)`，第 428 行 `for attempt in range(num_attempts)`，第 465/544/550/580/643 行多次 `raise_if_cancelled`，第 669 行 `cleanup_and_store(...)`，第 674 行 `log_agent_telemetry(...)`。`checkpoint_run`（第 6420 行）docstring 含「No-op when checkpointing is not \"tool-batch\"」与「Idempotent」。`run/base.py`（484 行）`RunContext` 字段含 `authorization`（注释「Never reconstructed from persisted run metadata」）与 `messages`（注释「Hooks receive a shallow copy」）。

**架构推论：** 「16 步显式清单」让主循环可读、可插桩、可对照——**流程本身就是文档**。

**架构推论：** 「取消注册表 + 多点检查」比异常传播更可控，能区分 `KeyboardInterrupt` 与外部取消。

**架构推论：** 「检查点只在 tool-batch 生效」是**成本与恢复粒度的折中**：每次工具批次写一次，而非每消息写一次。

**架构推论：** 「遥测放在收尾且失败隔离」体现**可观测性不能反噬业务**的纪律。

**而有一处主核明显更强：** Agno 的检查点是「当前状态快照」，没有 WAL 的顺序追加与 LSN 回放；`engine/db/` 的 `wal/` 能重建中间过程并做崩溃恢复，Agno 只能回到最近一次快照。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/agent/_run.py` | `_run` | 十六步主循环主体 |
| `libs/agno/agno/agent/_run.py` | `run_dispatch` / `arun_dispatch` | 同步/异步分发 |
| `libs/agno/agno/agent/_run.py` | `_arun` / `_arun_stream` | 异步与流式路径 |
| `libs/agno/agno/agent/_run.py` | `register_run` | 取消注册表登记 |
| `libs/agno/agno/agent/_run.py` | `checkpoint_run` / `acheckpoint_run` | tool-batch 检查点 |
| `libs/agno/agno/agent/_run.py` | `cleanup_and_store` | 收尾持久化 |
| `libs/agno/agno/run/base.py` | `RunContext` | 贯穿运行的上下文对象 |
| `libs/agno/agno/run/base.py` | `RunStatus` | 运行状态枚举 |

## 参考

- [Agno 源码：agent/_run.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/agent/_run.py)
- [Agno 文档：Agent](https://docs.agno.com/agents/overview)
- [PostgreSQL WAL 内部](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

Agent 主循环与主核 `engine/db/` 的执行层在「**阶段化、可取消、可恢复**」三个问题上同构。

**阶段化：** `_run` 的 16 步对应主核 SQL 执行的 10 阶段（文本 → 词法 → 语法 → 语义 → 逻辑计划 → 物理计划 → 执行 → 定位 → 取行 → 换页）。**两者都把复杂流程拆成可阅读的固定序列**，便于插桩和排查。

**可取消：** `register_run` + `raise_if_cancelled` 对应主核 `pg_stat_activity` 的查询取消（`pg_cancel_backend`）与 `wait_event_type`。**都需要「外部能打断长任务」**。

**可恢复：** `checkpoint_run` 对应主核的 WAL + `wal_append` + LSN 回放。**差距在于**：Agno 的快照是「状态拷贝」，主核的 WAL 是「操作序列」——后者能重建中间过程并做崩溃一致性恢复。

**而有一处主核明显更强：** 主核的 `checkpoint` 与 WAL 有严格的刷盘顺序与持久性纪律；Agno 的 `checkpoint_run` 是普通写 session，没有 fsync 语义，进程崩在两次检查点之间就只能回到上一快照。

**对 agent 工程的五条启示。** 其一，**长任务必须有显式阶段清单**，才能定位卡在哪一步。其二，**取消要全局可触发、多点检查**，而不是靠异常碰运气。其三，**检查点要幂等且可关**，避免默认开销。其四，**后台任务（记忆/学习）要与主流程并行并在收尾合并指标**，否则延迟叠加。其五，**遥测放最后且失败隔离**，监控永远不能改变运行结果。
