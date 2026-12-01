---
project: agno
page_type: overview
display_name: Agno
repo: https://github.com/agno-agi/agno
license: Apache-2.0
language: Python
stars: 43255
stars_as_of: 2026-11-22
refs:
  - path: libs/agno/agno/agent/_run.py
    symbols: [_run, run_dispatch, checkpoint_run]
  - path: libs/agno/agno/models/base.py
    symbols: [Model, response]
  - path: libs/agno/agno/tools/function.py
    symbols: [Function, ToolResult]
---
## 一句话职责

Agno 是「agentic software 的编程语言」：把 Agent 主循环、Team 协作、Workflow 编排做成同构组件，统一由持久化层与事件流支撑。

## 机制是什么

**Agno 的定位不是「又一个模型客户端」，而是把 agent 程序当作一等公民来设计。** 核心包 `libs/agno/agno/` 下 1232 个 py 文件、约 56 万行；`tools/`（199 文件）与 `os/`（197）占最大头，说明框架把「工具生态」与「服务化运行」放在与模型同等重要的位置。

**第一个独有面是三层同构。** `Agent`、`Team`、`Workflow` 都是 `@dataclass`，主循环各自有一份对偶实现：`agent/_run.py`（6726 行）、`team/_run.py`（10735 行）、`workflow/workflow.py`（12165 行）。三者共享 `RunContext`、`RunStatus`、`AgentSession` 之类的状态载体，但各自保留独立的调度语义——这不是抽象不足，而是刻意的「每层有自己的取消/暂停/检查点语义」。

**第二个独有面是工具协议化。** `Function`（`tools/function.py`（3132 行））从 Python callable 的签名、docstring、类型注解派生 JSON Schema，并缓存派生结果；`Toolkit` 负责注册与 instructions 去重。框架参数（agent、run_context 等）按名字或注解注入，模型只看到它该看到的参数。

**第三个独有面是「遥测永不失败」。** `log_agent_telemetry` 把 import 与上报整段包在 try 里，失败只写 debug 日志——**可观测性不能改变业务运行结果**。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：**A 核心执行（2 篇）**、**B 模型与工具（2 篇）**、**C 协作与状态（2 篇）**、**D 知识与编排（2 篇）**、**E 输出与可观测（2 篇）**。

**A 组讲「一次运行怎么走完」。** 主循环那篇讲 `_run` docstring 明列的 16 步（读 session → 依赖 → pre-hooks → tools → 消息 → 后台记忆/学习 → 推理 → 模型调用 → 结构化 → post-hooks → 持久化 → telemetry），`register_run` 注册取消句柄，`checkpoint_run` 只在 `tool-batch` 模式写中途检查点。推理那篇讲 `ReasoningManager` 按 provider 分派原生推理，`ReasoningEvent` 作为层中立的事件，`handle_reasoning` 用 `deque(..., maxlen=0)` 消费生成器。

**B 组讲「模型与工具两个适配层」。** 模型适配那篇讲 `Model.response` 的 while True 主循环、`_format_tools` 按工具名排序以命中 prompt cache、`_is_retryable_error` 把 400/401/403/404/413/422 判为不可重试。工具那篇讲 `Toolkit.register` 的自动 async 检测与 include/exclude 过滤、`Function` 的 schema 派生缓存与 `_emits_toolkit_instructions` 的「最后一个成员才发 instructions」。

**C 组讲「协作与状态」。** Team 那篇讲 `TeamMode` 的 coordinate/route/broadcast/tasks 四模式与 `TaskList` 的依赖阻塞/失败传播。会话与记忆那篇讲 `AgentSession.upsert_run` 的 run 幂等替换与 `queue_attempt` 粘性字段、`MemoryManager` 的 agentic 记忆工具与后台抽取。

**D 组讲「知识与流程」。** 知识那篇讲 `Knowledge.search` 的两条路径（page_store 与 vector_db）、查询转换与重排分离、`insert` 的按摘要跳过重嵌入。工作流那篇讲 `Workflow._execute` 的逐步循环、HITL 暂停与 `Step.execute` 的嵌套执行。

**E 组讲「结果怎么落地」。** 结构化输出那篇讲 `get_response_format` 按 `supports_native_structured_outputs` / `supports_json_schema_outputs` 三路分支。遥测那篇讲 `get_telemetry_data` 的能力位图与 try 包裹的失败隔离。

## 关键取舍

**源码事实：** `agent/_run.py`（6726 行）的 `_run` docstring 逐条列出 16 个步骤，末尾第 674 行调用 `log_agent_telemetry`；`models/base.py`（3320 行）的 `_format_tools` 注释写明「Deterministic ordering so prompt caching gets consistent cache hits」；`agent/_telemetry.py`（79 行）的 `log_agent_telemetry` 注释写明「a telemetry failure must never change the outcome of the run」。

**架构推论：** 三层同构优于强行统一——Agent/Team/Workflow 共享状态载体但保留各自取消语义。

**架构推论：** 工具协议化把「Python 函数」提升为「带 schema 与副作用声明的协议」，这是 agent 生态可组合的前提。

**架构推论：** 确定性排序、缓存版本号、能力位图都体现「可预测优先于聪明」。

**而有一处主核明显更强：** Agno 的 `Checkpoint` 只写运行态快照，没有 WAL 式的顺序写与恢复重放纪律；`engine/db/` 的 WAL 先行与 LSN 回放更可靠。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/agent/_run.py` | `_run` | Agent 十六步主循环 |
| `libs/agno/agno/reasoning/manager.py` | `ReasoningManager` | 原生推理编排 |
| `libs/agno/agno/models/base.py` | `Model` / `response` | provider 抽象与工具调用循环 |
| `libs/agno/agno/tools/function.py` | `Function` / `ToolResult` | 工具协议化 |
| `libs/agno/agno/team/team.py` | `Team` | 多 Agent 协作 |
| `libs/agno/agno/team/task.py` | `TaskList` | 共享任务列表 |
| `libs/agno/agno/session/agent.py` | `AgentSession` | 会话快照 |
| `libs/agno/agno/knowledge/knowledge.py` | `Knowledge` / `search` | 知识检索接口 |
| `libs/agno/agno/workflow/workflow.py` | `Workflow` / `_execute` | 工作流编排 |
| `libs/agno/agno/agent/_telemetry.py` | `get_telemetry_data` | 能力位图遥测 |

## 参考

- [Agno 源码仓库](https://github.com/agno-agi/agno)
- [Agno 文档](https://docs.agno.com/)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

Agno 与多模态数据库内核 `engine/db/` 在五个问题上形成对照，且各有长短。

**其一，运行态快照 vs WAL 重放。** `checkpoint_run` 在 `tool-batch` 模式把 `RunStatus.running` 与消息索引写进 session；对应 `engine/db/` 的 `wal/` 层「WAL 先行、页后写、按 LSN 恢复」。**Agno 的快照是状态拷贝，主核的 WAL 是操作序列**——后者能重建中间过程。

**其二，能力位图 vs 配置来源视图。** `get_telemetry_data` 输出 `has_tools` / `has_memory` 等布尔位；对应主核的 `pg_settings.source`（配置来自默认/文件/ALTER SYSTEM）与 `pg_stat_activity.wait_event_type`（当前等待类型）——**都回答「系统处于什么状态、为什么」**，但主核可查询、Agno 只上报一次。

**其三，工具注册表 vs catalog 系统表。** `Function` 的 schema 派生与 `Toolkit.register` 对应主核 `catalog/` 与 `pg_attribute` / `pg_proc`——**结构单一定义源**。Agno 的 schema 缓存有 `CACHE_FORMAT = 2` 版本号，主核有 catalog 版本化，思路一致。

**其四，HITL 暂停 vs 事务锁等待。** `RunRequirement` 的 `requires_confirmation` / `requires_user_input` 让运行暂停等待外部输入；对应主核 `pg_locks` 的锁等待与 `wait_event_type = 'Lock'`——**都是「挂起—恢复」状态机**。

**其五，确定性排序 vs 执行计划stable。** `_format_tools` 排序以命中 prompt cache，对应主核 `EXPLAIN ANALYZE` 展示的稳定计划形状——**可预测性是可缓存、可优化的前提**。

**对 agent 工程的五条启示。** 其一，**主循环阶段要显式列出来**（像 `_run` 的 16 步 docstring），便于插桩与排查。其二，**工具要有副作用声明**（`has_side_effects` / `requires_confirmation`），高危动作才能拦。其三，**遥测必须失败隔离**，不能让监控拖垮业务。其四，**中间态要可持久化**（`checkpoint_run`），长任务才抗中断。其五，**schema 派生要有版本号**（`CACHE_FORMAT`），升级才不会读到陈旧摘要。
