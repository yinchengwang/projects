---
project: ag2
feature: agent-ask-run
title: Agent 的 ask/run 双入口与回合状态机
page_type: feature
schema_version: 1
refs:
  - path: ag2/agent.py
    symbols: [Agent, AgentRun, ask, run, _execute, _drive_scope, as_tool]
---
## 一句话职责

`Agent` 是 AG2 v1.0 的核心智能体类：`ask()` / `run()` 两种入口都把一个事件喂进同一条异步回合流水线，`_drive_scope` 装配工具、中间件与订阅者后由 `_execute` 推进到完成，`as_tool()` 再把整个智能体包装成可委派的工具。

## 机制是什么

**本仓不是经典 AutoGen。** README 明确写着：AG2 v1.0 起顶层 `ag2` 包是协议驱动框架，经典 `ConversableAgent` / `GroupChat` / `UserProxyAgent` / `register_function` / nested chat 已迁到独立仓 `ag2ai/ag2-classic`；本仓 `ag2/` 包内不存在这些符号。真正的「主类」是 `ag2/agent.py` 的 `Agent`（`class Agent(PluginTarget, Generic[TResult])`），真正的「生成回复」入口是 `ask()` / `run()` 及其 `_ask` / `_execute` / `_drive_scope` 私有链。

**`Agent` 采用「双入口 + 单一回合状态机」：**
- `ask(*msg)` 传若干 `SendableMessage | Input`，`run(*events)` 传 `BaseEvent`；两者最终都经 `_make_run` 构造一个 `AgentRun` 句柄；
- `AgentRun` 是「可观察的运行句柄」：`stream()` 拿事件流、`enqueue()` 追加后续输入、`start()` / `result()` 控制推进；
- `_execute` 是「阻塞回合」：打开 `_turn_scope` 后立即 `drive()` 到完成；`_drive_scope` 把「打开作用域」与「推进回合」拆开，让 `AgentRun` 的调用方先订阅事件再 `drive`；
- `_prepare_turn` 在每回合解析 `ModelConfig`（无配置抛 `ConfigNotProvidedError`）、注入 `MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY`、用系统提示词与动态提示词填充 `context.prompt`，再 `config.create()` 得到 `LLMClient`。

**第三个独有面是 `as_tool()`**：把智能体封装成 `FunctionTool`（默认工具名 `task_{agent.name}`、参数 `objective` 必填 + `context` 可选），这是 v1 版的「nested chat」替代物——委派是显式构造 worker 并传 `worker.as_tool(...)`，没有父工具自动继承。

## 怎么实现的

`_drive_scope`（`_drive_scope` 定义处）的 docstring 把设计意图写得非常直白："Splitting *open the scope* from *drive the turn* is what lets `AgentRun` be observable without a background task: a caller enters the scope (so the subscribers are live), subscribes to the stream, then calls `drive` — events flow inline as the turn runs." 它用 `AsyncExitStack` 管理整回合的资源：逐 `ScopedMiddlewareFactory` 进入作用域、解析 `response_schema`、聚合 `self.tools` 与 `additional_tools`、调用 `resolve_tools(all_tools, context)` 得到确定的 schema 列表（其中 `ToolSearchToolSchema` 单独处理、最后追加）、实例化中间件、把 `client` 包成 `LLMCall`、再经 `_wrap_in_middleware` 逐层包裹 `agent_turn` 与 `llm_call`。

**关键的同流串行化在 docstring 里点名：** "The per-stream lock serialises turns on a shared stream. Tool executor subscribers register on the stream while the scope is open; if two turns shared a stream and overlapped, both turns' subscribers would see every event — causing duplicate tool execution, racing `set_result` calls on `context.stream.get` futures, and orphaned tool_use records that break subsequent Anthropic turns." 这个锁是懒创建的 per-stream `asyncio.Lock`，新单回合流几乎零开销；委派 worker 跑在独立流上，不与父回合争锁。

`_prepare_turn` 先 `config or self.config`，没有就 `raise ConfigNotProvidedError()`；随后 `context.dependencies[MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY] = config`，再在 `context.prompt` 为空时追加 `_system_prompt` 并逐个 `await dp(trigger, context)` 取动态提示词。这把「配置选择、提示词注入、客户端创建」收敛在一个地方，`ask` 与 `run` 共用。

## 关键取舍

**源码事实：** `ag2/agent.py`（1775 行）定义 `class Agent(PluginTarget, Generic[TResult])`、`class AgentRun(Generic[TResult, TAgent])`（`stream()`、`enqueue()`、`start()`、`result()`）、`ask`（五个重载）、`run`（五个重载）、`_ask`（docstring「`Agent.ask()` alternative method to call agent with prebuild `context`」）、`_execute`（docstring「Blocking turn: open the scope and immediately drive it to completion」）、`_prepare_turn`（`raise ConfigNotProvidedError()` + `MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY`）、`_drive_scope`（docstring逐条解释拆分、锁与订阅者）、`as_tool`（`as_tool` 定义处）。

**架构推论：** 「ask/run 双入口、单一状态机」把「输入形态的差异」挡在入口层，底下只有一条可测的执行路径。

**架构推论：** 「打开作用域与推进回合拆分」让运行句柄可观察（先订阅后推进），比后台任务方案少一层竞态。

**架构推论：** 「per-stream 串行锁」是事件总线架构必然要付的代价——共享流上的重叠回合会让订阅者看到别人的事件。

**而有一处主核明显更强：**「谁能改回合状态、改动是否可审计」在 PG 里有 `pg_stat_activity` 与 `pg_locks` 可查，`Agent` 的锁与订阅者生命周期只在源码 docstring 里约定，运行时不可查询。

对 agent 工程的四条启示：其一，双入口统一到单一状态机。其二，执行句柄要支持先订阅再推进。其三，共享事件流的并发必须显式串行化。其四，委派要显式构造 worker，不继承父能力。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/agent.py` | `Agent` | 核心智能体类 |
| `ag2/agent.py` | `AgentRun` | 可观察的运行句柄 |
| `ag2/agent.py` | `ask` / `run` | 两种公开入口 |
| `ag2/agent.py` | `_execute` | 阻塞推进单回合 |
| `ag2/agent.py` | `_drive_scope` | 装配订阅者并产出 drive |
| `ag2/agent.py` | `_prepare_turn` | 解析配置/提示词/客户端 |
| `ag2/agent.py` | `as_tool` | 把智能体包成委派工具 |

## 参考

- [AG2 源码仓库](https://github.com/ag2ai/ag2)
- [AG2 README：Classic 与 v1 的区别](https://github.com/ag2ai/ag2#ag2-classic-the-autogen-namespace)
- [AG2 官方文档](https://docs.ag2.ai/)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)

## 与主核 / AI 的关系

`Agent` 的回合状态机与主核（多模态数据库内核）在「**一次执行怎么被装配、观测与串行化**」这个问题上同构。

**其一，入口收敛对应统一执行器。** `ask` / `run` 两种输入形态汇入 `_execute` / `_drive_scope` 一条路径，与主核把多种查询入口收敛到统一执行器同构——**入口可以多样，执行路径必须唯一**。

**其二，per-stream 锁对应 `pg_locks`。** `Agent._drive_scope` 的懒 `asyncio.Lock` 串行化共享流上的回合，与主核的锁管理同构——**并发访问必须显式串行化**。但 PG 的 `pg_locks` 可查询当前锁持有者，`Agent` 的锁只存在于运行时对象里。

**其三，订阅者装配对应执行计划。** `_drive_scope` 按 `AsyncExitStack` 装配中间件与工具订阅者，与 PG 规划器生成执行计划同构——**执行前的装配阶段决定后续行为**。PG 可用 `EXPLAIN ANALYZE` 查看执行计划与耗时，`Agent` 没有这样的可观测面。

**其四，委派流隔离对应事务隔离。** `run_task` 给子智能体独立 `MemoryStream`，父流不被污染，与主核事务隔离同构——**子任务的执行上下文不能覆盖父上下文**。

**而有一处主核明显更强：「执行状态与锁状态要可查询」。** PG 有 `pg_stat_activity.wait_event_type`、`pg_locks`、`EXPLAIN ANALYZE`，`Agent` 只有源码 docstring 描述设计意图——**系统当前在跑什么、被谁阻塞、为什么这样跑，必须能回答**。

对 agent 工程的四条启示：其一，双入口统一到单一状态机。其二，执行句柄要支持先订阅再推进。其三，共享事件流的并发必须显式串行化。其四，委派要显式构造 worker，不继承父能力。
