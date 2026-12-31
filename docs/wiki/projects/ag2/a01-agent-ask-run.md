---
project: ag2
feature: agent-ask-run
title: Agent 的 ask/run 双入口与回合状态机
page_type: feature
schema_version: 2
refs:
  - path: ag2/agent.py
    symbols: [Agent, AgentRun, ask, run, _execute, _drive_scope, as_tool]
---

<figure class="wiki-viz" data-viz="ag2-a01-agent-ask-run" data-kind="flow-chart" data-title="AG2 Agent 的 ask 与 run 双入口：回合状态机与 per-stream 锁"></figure>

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

### 为什么拆开打开作用域与推进

让 AgentRun 能在没有后台任务的情况下可观察 —— 先订阅后推进。

### 为什么共享流必须串行

订阅者只看流 —— 重叠会串事件。

### 为什么用 per-stream 锁而不是全局锁

不同流可以并行 —— 只在同一流上串行。

### 为什么把注册放在作用域里

订阅者要随作用域生死 —— 先注册后跑。

### 为什么用 AsyncExitStack

多层资源要按栈进出 —— 顺序可控。

### 为什么订阅者在作用域内注册

作用域退出时订阅者也要退出 —— 生命周期一致。

### 为什么回合状态机是单一的

ask 与 run 最终一条路 —— 好测。

### 为什么把 Ask 与 Run 收敛到 _make_run

两个输入形态一个句柄 —— 一致。

### 为什么 per-stream 锁而不是每 agent 一把

并发只在同一流上成问题 —— 粒度到流。

## 怎么实现的

`_drive_scope`（`_drive_scope` 定义处）的 docstring 把设计意图写得非常直白："Splitting *open the scope* from *drive the turn* is what lets `AgentRun` be observable without a background task: a caller enters the scope (so the subscribers are live), subscribes to the stream, then calls `drive` — events flow inline as the turn runs." 它用 `AsyncExitStack` 管理整回合的资源：逐 `ScopedMiddlewareFactory` 进入作用域、解析 `response_schema`、聚合 `self.tools` 与 `additional_tools`、调用 `resolve_tools(all_tools, context)` 得到确定的 schema 列表（其中 `ToolSearchToolSchema` 单独处理、最后追加）、实例化中间件、把 `client` 包成 `LLMCall`、再经 `_wrap_in_middleware` 逐层包裹 `agent_turn` 与 `llm_call`。

**关键的同流串行化在 docstring 里点名：** "The per-stream lock serialises turns on a shared stream. Tool executor subscribers register on the stream while the scope is open; if two turns shared a stream and overlapped, both turns' subscribers would see every event — causing duplicate tool execution, racing `set_result` calls on `context.stream.get` futures, and orphaned tool_use records that break subsequent Anthropic turns." 这个锁是懒创建的 per-stream `asyncio.Lock`，新单回合流几乎零开销；委派 worker 跑在独立流上，不与父回合争锁。

`_prepare_turn` 先 `config or self.config`，没有就 `raise ConfigNotProvidedError()`；随后 `context.dependencies[MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY] = config`，再在 `context.prompt` 为空时追加 `_system_prompt` 并逐个 `await dp(trigger, context)` 取动态提示词。这把「配置选择、提示词注入、客户端创建」收敛在一个地方，`ask` 与 `run` 共用。

### 为什么用 AsyncExitStack

整回合的资源要一层层进出 —— 栈式管理。

### 为什么用 _wrap_in_middleware

agent_turn 与 llm_call 各裹一层 —— 责任链。

### 为什么 _prepare_turn 要统一

配置、提示词、客户端 —— 一处收敛。

### 为什么用 _make_run

两个入口共用一个句柄构造 —— 复用。

### 为什么用 Generic 参数

Agent 与 AgentRun 都泛型 —— 结果类型可传。

### 为什么用 _turn_scope

整回合上下文需要范围边界 —— with 块。

### 为什么用 lazily 建锁

新流很少并发 —— 不为单回合付成本。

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

## 先讲个场景

### 场景一：双入口一个状态机

ask(*msg) 传消息、run(*events) 传事件 —— 都经 _make_run 构造 AgentRun 句柄。

### 场景二：先订阅再推进

_drive_scope 先打开作用域让订阅者生效，调用方订阅后 drive —— 事件 inline 流出。

### 场景三：共享流要串行

per-stream lock 防止两个回合重叠 —— 否则订阅者会看到彼此事件。

### 场景四：委派用 as_tool

as_tool 把 agent 包成 FunctionTool —— objective 必填、context 可选。

### 场景五：_make_run 产出句柄

两种入口最后都调它 —— 一个 AgentRun。

### 场景六：区块与订阅者

订阅者在作用域内注册 —— 先订后跑。

### 场景七：as_tool 就是委派

v1 的 nested chat 替代物 —— 显式构造 worker。

### 场景八：工具执行订阅者在作用域内注册

Tool executor subscribers register on the stream while the scope is open。

### 场景九：两个回合重叠会怎样

订阅者看到彼此事件 —— 重复执行、set_result 竞争。

### 场景十：AgentRun 是可观察句柄

stream 拿事件流 —— 不靠后台任务。

### 场景十一：_execute 阻塞回合

打开 _turn_scope 后立即 drive() 到完成。

### 场景十二：两种入口共用一条执行链

ask 与 run 底层都走 _execute / _drive_scope —— 一条。

## 数据结构长什么样

### AgentRun 的方法

stream() 拿事件流、enqueue() 追加后续输入、start() / result() 控制推进。

### Agent 的类声明

class Agent(PluginTarget, Generic[TResult]) —— ag2/agent.py 1775 行。

### AgentRun 的泛型

AgentRun(Generic[TResult, TAgent]) —— 两个类型参数。

### _drive_scope 的装配清单

ScopedMiddlewareFactory、response_schema、self.tools 与 additional_tools、resolve_tools 的输出、中间件、LLMCall、_wrap_in_middleware。

### ToolSearchToolSchema

单独处理、最后追加 —— 工具搜索 schema。

### as_tool 的签名

工具名 task_{agent.name}，参数 objective 必填 + context 可选。

### 为什么 Agent 是 Generic[TResult]

结果类型由调用方定 —— 泛型。

### 为什么 AgentRun 有 stream()

拿事件流 —— 观察入口。

### 为什么有 enqueue()

运行中追加后续输入 —— 双向。

### 为什么有 start()

手动开始推进 —— 控制。

### 为什么有 result()

拿最终结果 —— 一个句柄面。

### 为什么有 _turn_scope

整回合的作用域 —— 资源边界。

### 为什么 _turn_scope 存在

整回合的资源与订阅者作用域 —— 一起进出。

### 为什么有 response_schema

回合的响应结构 —— 每回合解析。

### 为什么有 additional_tools

在 self.tools 之上再给工具 —— 追加。

### 为什么有 ScopedMiddlewareFactory

中间件工厂带作用域 —— 每个回合实例化。

### 为什么 LLMCall 是包装

给 client 套一层 —— 中间件链的节点。

### 为什么有 MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY

配置进依赖表 —— 让下游能读到。

### 为什么 Agent 的 ask 有五个重载

不同输入形态 —— 五个 overload。

### 为什么 run 也有五个重载

与 ask 对称 —— 五种事件形态。

### 为什么 _ask 要 prebuilt context

带预建上下文的变体 —— 内部用。

### 为什么有 generic TResult

结果类型 —— 由调用方声明。

### 为什么 Agent 继承 PluginTarget

插件挂点 —— 可扩展。

### 结构小结

Agent 与 AgentRun 两个类、AGENT 的 ask/run 两入口、_drive_scope 的装配链 —— 状态机的结构。

### 为什么要有 turn_scope 与 drive_scope 两个 scope

一个管回合边界，一个管装配 —— 各管一层。

### 为什么 _drive_scope 返回一个可调用物

调用方拿它来 drive —— 时序控制。

### 为什么中间件要实例化

每回合独立实例 —— 不共享状态。

### 为什么 in-回合 状态少

状态都在作用域里 —— 对象上只有基本字段。

### 为什么 _drive_scope 要聚合 tools

工具来自多处 —— 聚合后才确定 schema。

### 为什么有 module scope

中间件在每回合进入作用域 —— 一个 scope。

### 为什么 Ask/run 输入类型两种

SendableMessage 与 BaseEvent —— 两者的入口。

### 为什么 Context 里有 dependencies

依赖注入表 —— 配置与工具靠它。

### 为什么 Task 中有 objective 参数

as_tool 的第一个参数 —— 任务目标。

### 为什么 worker 要有独立流

委派不争父锁 —— 独立流。


### 为什么结构里有两个 scope

一个 turn_scope 管回合边界、一个 drive_scope 管装配 —— 两层分别负责。

### 为什么 AgentRun 是泛型

结果类型 T 随 schema 变 —— 泛型参数。


### 为什么每回合建新 client

config.create() —— 一回合一个客户端。

## 一次操作里数据怎么变

### 一次 _prepare_turn

config or self.config → 没有就 ConfigNotProvidedError → 注入 MODEL_CONFIG_CONTEXT_DEPENDENCY_KEY → 填 prompt → config.create()。

### 一次 _execute

打开 _turn_scope → 立即 drive() 到完成 —— 阻塞回合。

### 一次 drive

在作用域内推进回合 —— 事件在订阅者处流转。

### 一次 通知订阅者

Tool executor subscribers register on the stream while the scope is open。

### 一次 加锁

per-stream asyncio.Lock 懒创建 —— 回合前拿锁、回合后释放。

### 一次 _make_run

构造 AgentRun —— 入口与句柄之间。

### 一次 打开作用域

AsyncExitStack 进入 —— 订阅者就绪。

### 一次 注册中间件

ScopedMiddlewareFactory 逐个进入 —— 一层层。

### 一次 聚合工具

self.tools 与 additional_tools —— 两个来源。

### 一次 resolve_tools

得到确定的 schema 列表 —— 顺序稳定。

### 一次 包成 LLMCall

client 包一层 —— 中间件看得见。

### 一次 进入 turn scope

_turn_scope 打开 —— 整个回合的边界。

### 一次 逐层包裹

_wrap_in_middleware 包 agent_turn 与 llm_call。

### 一次 工具搜索 schema

ToolSearchToolSchema 单独处理 —— 最后追加。

### 一次 动态提示词

await dp(trigger, context) 逐个取 —— 补充 prompt。

### 一次 配置创建客户端

config.create() 得到 LLMClient —— 每回合。

### 一次 enqueue 追加输入

运行中再喂一条 —— 后续回合处理。

### 一次 共享流上并行两个回合

等锁 —— 一个接一个。

### 一次 委派 worker 开独立流

不争同一个锁 —— 并行。

### 一次 回合完成释放

lock 释放 —— 下一个回合能进来。

### 一次 subscriber 看到事件

每个事件按序到订阅者 —— 有序。

### 一次 prompt 为空

才追加 _system_prompt —— 不重复。

### 一次 动态提示词被逐个 await

可能多个 —— 逐个取。

### 一次 拿到 AgentRun

_make_run 之后 —— 调用方的句柄。

### 一次 stream() 订阅

拿到事件流 —— 之后再 drive。

### 一次 result() 取结果

回合结束后取 —— 最终值。

### 一次 start() 手动启动

不是自动跑 —— 由调用方推。

### 一次 工具列表的确定顺序

resolve_tools 返回确定 schema 列表 —— 顺序稳定。

### 一次 重复的 tool_use 记录

重叠回合会造成孤儿 tool_use 记录 —— 破坏下轮 Anthropic。

### 一次 回合结束

AsyncExitStack 退出 —— 作用域释放。

### 一次 错误中途

栈退出，资源回滚 —— 干净。

### 一次 工具集合为空的回合

resolve_tools 返回空列表 —— 仍能跑。

### 一次 动态提示词抛错

_prepare_turn 里 await —— 异常传播。

### 一次 回合抛异常

栈退出 —— 清理干净。

### 一次 回合结束 enqueue 的输入

留到下一回合 —— 排队。

### 一次 共享流写竞争

set_result 竞争 —— 锁避免。

## 边界与常见误解

- 不是经典 AutoGen：ConversableAgent / GroupChat / UserProxyAgent 已迁到 ag2-classic。
- 不是单一入口：ask 与 run 两种输入形态，底下同一条流水线。
- 不是所有流都加锁：新单回合流几乎零开销，因为锁是懒创建的。
- 不是委派自动继承：要显式构造 worker 并传 worker.as_tool(...)。

- 不是每个回合都新建 stream：委派 worker 用独立流。
- 不是锁一定建：per-stream 懒创建。
- 不是订阅者能看见旧事件：先订阅再推进。
- 不是没有配置能跑：缺 ConfigNotProvidedError。

- 不是委派的 worker 共享父流：独立 MemoryStream。
- 不是单回合流也要锁：懒创建，代价小。
- 不是工具都来自 self.tools：还有 additional_tools 与 ToolSearchToolSchema。

- 不是配置能缺省：没有就抛 ConfigNotProvidedError。

- 不是所有调用都用同一 context：_ask 可带预建 context。
- 不是 worker 会继承父工具：委派要显式构造。
- 不是流锁是全局：per-stream。

- 不是回合不能追加输入：enqueue 可以。

- 不是回合状态在 Agent 上：在 scope 里。
- 不是工具 schema 顺序随机：确定顺序。
- 不是 ConfigNotProvidedError 可忽略：没配置就报。

- 不是流锁会泄漏：scope 结束释放。

- 不是每个回合都会创建新锁：懒创建。
- 不是所有工具都来自 resolve_tools：还有些内置。
- 不是回合可以重入：同一流上串行。
