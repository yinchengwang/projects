---
project: ag2
page_type: overview
display_name: AG2
repo: https://github.com/ag2ai/ag2
license: Apache-2.0
language: Python
stars: 5092
stars_as_of: 2026-11-29
refs:
  - path: ag2/agent.py
    symbols: [Agent, AgentRun]
  - path: ag2/network/envelope.py
    symbols: [Envelope]
  - path: ag2/network/transitions.py
    symbols: [TransitionGraph]
  - path: ag2/compact.py
    symbols: [CompactStrategy, SummarizeCompact]
---
## 一句话职责

AG2 v1.0 是一个「协议驱动」的异步多智能体框架：智能体循环、工具执行、人类介入与多智能体编排全部走一条**类型化事件流**，而不是经典 AutoGen 的回调与群聊管理器。

## 机制是什么

**先说清一件关键事实：本仓不是经典 AutoGen。** README 写明："As of AG2 v1.0, the protocol-driven framework is the top-level package, imported as `ag2`."，经典 API（`ConversableAgent` / `AssistantAgent` / `UserProxyAgent` / `GroupChat` / `GroupChatManager` / `register_function` / nested- and sequential-chat）已整体迁到独立仓 `ag2ai/ag2-classic`。我在 `ag2/` 包的 504 个 py 文件里逐一验证，这些符号**全部不存在**——所以本套 10 篇机制页盘点的是 v1 的真实机制，而不是照抄旧文档。

**三个独有机制面：**

**其一，「一切都是事件」。** `Stream`（`ag2/stream.py`）是带条件过滤的发布/订阅总线，`BaseEvent` 是类型化事件基类。`ToolExecutor` 用 `stream.where(ToolCallsEvent).sub_scope(...)` 把工具执行做成**事件往返**而非回调；`HaltCheckMiddleware` 用 `stream.where(HaltEvent).subscribe(...)` 做终止；`HumanInputRequest` / `HumanMessage` 让人类介入也走同一套协议。

**其二，「编排是数据」。** 经典 AutoGen 的发言选择是管理器里的方法，v1 把它写成可序列化的 `TransitionGraph`：`initial_speaker` + 有序 `Transition(when, then, priority)` + `default_target` + `max_turns`，存在 `ChannelMetadata.knobs["graph"]` 里，跨 `Hub.hydrate()` 存活。`TransitionTarget` / `TransitionCondition` 都是 Protocol，可注册自定义实现。

**其三，「状态是日志的折叠」。** `Envelope` 是 agent 间唯一消息载体，`Hub.post_envelope` 在 per-channel WAL 锁内做 `validate → WAL append → fold → on_accepted`，频道状态由 `ChannelAdapter.fold` 从信封序列重建。这与数据库的 write-ahead log + redo 是同一条纪律。

**盘点数字：** `ag2/` 包 504 个 py 文件、约 8.25 万行。最大的区是 `network/`（58 文件、1.34 万行）、`config/`（63 文件、1.01 万行）、`extensions/`（53 文件、0.92 万行）、`tools/`（78 文件、0.77 万行）；单文件最大是 `agent.py`（1775 行）、`hub/core.py`（3057 行）、`config/openai/mappers.py`（862 行）。

## 怎么实现的

本套按五个机制域组织，共 10 篇：

**A 主循环与事件模型（2 篇）。** a01 讲 `Agent` 的双入口与回合状态机：`ask` / `run` 都是外壳，底下 `_make_run` 造 `AgentRun`、`_execute` 阻塞推进、`_drive_scope` 装配订阅者后再 `drive`；docstring 明说拆分的理由——「先进入作用域（订阅者生效）、再订阅流、最后 drive，事件内联流动」。还讲了 per-stream 串行锁与 `as_tool` 委派包装。a02 讲 `Stream`：`_interrupters` 先于 `_subscribers`、返回假值即中止投递；`send` 用 `tuple(...)` 快照而非读写锁（源码 TODO 承认这点）；`__transient__` 事件默认不落历史；`enqueue` 是跨 `ask` 存活的收件箱。

**B 工具与代码执行（2 篇）。** b01 讲 `FunctionTool`：`@tool` 装饰器用 `build_model` 编译调用模型、`_normalize_parameters` 从签名反射 schema（无参函数退回空 object、`**kwargs` 被 pop 并开 `additionalProperties`）、`context` 参数从对外 schema 排除、`with_middleware` deepcopy 而共享状态只许放 `context.dependencies`。b02 讲 `ToolExecutor`：一批调用 `asyncio.ensure_future` + `gather` 并行，失败时先取消再整批 settle（源码诚实承认同步工具线程不可取消）；`final` 工具结果要求恰好一个 part、先 append 历史再发 `response_force`；`LocalSandbox` 拒绝绝对路径、`os.killpg` 杀进程组、`CodeExecutionTool` 只做供应商中立的声明。

**C 人类介入与终止（2 篇）。** c01 讲 HITL：`HumanInputRequest` 携带 `timeout` / `task_id`，`wrap_hitl` 用 `asolve` 调钩子并把结果用 `ensure_message(parent_id=event.id)` 绑回请求，`default_hitl_hook` 直接抛 `HumanInputNotProvidedError`；`ApprovalRequired` 的 `always` 授权按 `event.source`（实现标识）而非工具名记录，`ElicitationPolicy` 只有 `ask` / `decline` 两值，理由是不替用户编数据。c02 讲压缩与终止：`_cut_for_target` 只数对话事件（遥测免费带走）、`snap` 对齐因果边界、先 `persist_dropped` 再丢；`SummarizeCompact` 在一次性流上跑摘要并把 `UsageEvent(kind="compaction")` 回发真实流。`HaltCheckMiddleware` 42 行，`on_llm_call` 短路成 `HALTED: ...`。

**D 模型客户端抽象（2 篇）。** d01 讲双协议：`ModelConfig`（provider/model/copy/create/create_files_client）与 `LLMClient`（一个 async `__call__`）。十一个供应商、十个子目录各自三件套（config / client / mappers），没有 LiteLLM（全量搜索命中 0 次）。可选依赖用 `missing_optional_dependency` 替身而不是导入即崩；`input_acceptance.py` 的 `_MEDIA` 表按 `(position, source, kind)` 声明映射器能力，未描述的一律放行并写明理由。d02 讲 OpenAI 客户端：`CreateOptions` 只有 `model` 必填（所以「未配置」用 `None` 而非空字典）、`_strictify_schema` 递归关 `additionalProperties`、`defer_loading` 快失败、零 choices 也返回响应。

**E 多智能体网络与委派（2 篇）。** e01 讲 `Envelope` 与 `Hub`：字段语义逐条写在 docstring（`audience` / `causation_id` / `depth` / `ttl_seconds` / `idempotency_key`）、`EV_PACKET` 携带 `routing` / `context_updates` / `body`；`_post_envelope_impl` 是分层校验链 + WAL 锁内四步；`create_channel` 握手 all-or-nothing，且**邀请前预检接收方**否则创建者会悬挂等 ack。e02 讲 `TransitionGraph` 与 `run_task`：`fold` 的三段路由（finish 短路 / handoff 信任工具选择 / 静态规则），以及「先应用 context_updates 再 select_next」的原子性；`run_task` 给 worker 独立流、`_inherited_dependencies` 区分请求级与配置级依赖、`HumanInputError` 必须 re-raise。

## 关键取舍

**源码事实：** 三处最能体现 v1 设计取向的原文——其一，`ag2/agent.py`（1775 行）`_drive_scope` 的 docstring："Splitting *open the scope* from *drive the turn* is what lets ``AgentRun`` be observable without a background task."；其二，`ag2/network/hub/core.py`（3057 行）`_post_envelope_impl` 的注释："Critical section: validate, append, fold, on_accepted under lock."；其三，`ag2/compact.py`（165 行）模块 docstring："Compaction removes. Aggregation creates. They are separate concerns."。

**架构推论：** 「作用域与推进拆分」让运行可观察而不需要后台任务，是「同步语义 + 异步实现」的一个干净解法。

**架构推论：** 「先 WAL 后改状态」让重启恢复与审计共用日志，代价是每个适配器必须写出确定的 `fold`。

**架构推论：** 「压缩与聚合分开」避免把「删」和「造」混进一个抽象——这是概念边界清晰的体现。

**而有一处主核明显更强：「运行状态、执行计划与代价要可查询」。** PG 有 `pg_stat_activity`（谁在跑、等什么）、`EXPLAIN (ANALYZE, BUFFERS)`（怎么跑、多少行多少字节）、`pg_locks`（锁在哪），AG2 三处都缺：`Agent` 的锁、`TransitionGraph` 的选择、`Hub` 的积压都只在源码与事件里，**没有可 SELECT 的视图**。

对 agent 工程的四条启示：其一，事件总线要分拦截与观察两层。其二，状态从日志折叠，不另存真相。其三，编排规则做成可序列化数据。其四，运行期状态必须可查询，不能只写在 docstring 里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/agent.py` | `Agent` / `AgentRun` | 核心智能体与运行句柄 |
| `ag2/stream.py` | `MemoryStream` / `Stream` | 类型化事件总线 |
| `ag2/events/base.py` | `BaseEvent` | 事件基类与字段描述 |
| `ag2/tools/executor.py` | `ToolExecutor` | 工具执行与事件结算 |
| `ag2/tools/final/function_tool.py` | `FunctionTool` | 函数工具与 schema |
| `ag2/tools/sandbox/local.py` | `LocalSandbox` | 本地代码执行沙箱 |
| `ag2/hitl.py` | `wrap_hitl` | 人类介入钩子包装 |
| `ag2/middleware/builtin/tools/approval.py` | `ApprovalRequired` | 工具审批中间件 |
| `ag2/compact.py` | `CompactStrategy` / `SummarizeCompact` | 历史压缩策略 |
| `ag2/middleware/halt.py` | `HaltCheckMiddleware` | 终止短路 |
| `ag2/config/config.py` | `ModelConfig` | 模型配置协议 |
| `ag2/config/client.py` | `LLMClient` | 模型调用协议 |
| `ag2/config/openai/openai_client.py` | `OpenAIClient` | Chat Completions 客户端 |
| `ag2/network/envelope.py` | `Envelope` | agent 间消息载体 |
| `ag2/network/hub/core.py` | `Hub` | 频道与投递总线 |
| `ag2/network/transitions.py` | `TransitionGraph` | 可序列化编排图 |
| `ag2/network/adapters/workflow.py` | `WorkflowAdapter` | 折叠式频道适配器 |
| `ag2/tools/subagents/run_task.py` | `run_task` | 子智能体委派 |

## 参考

- [AG2 源码仓库](https://github.com/ag2ai/ag2)
- [AG2 README：v1 与 Classic 的差别](https://github.com/ag2ai/ag2#ag2-classic-the-autogen-namespace)
- [AG2 官方文档](https://docs.ag2.ai/)
- [AG2 Classic 仓（经典 AutoGen API）](https://github.com/ag2ai/ag2-classic)
- [AG2 团队编排迁移指南](https://docs.ag2.ai/docs/user-guide/network/migration_from_group_chat/)

## 与主核 / AI 的关系

AG2 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——这五个同构点正是本套 10 篇的骨架。

**其一，事件流 vs WAL。** `Stream` 的发布/订阅与 `Hub` 的 per-channel WAL，分别对应主核的变更事件与 write-ahead log——**变更要能被观察、被持久化、被重放**。

**其二，状态是日志的折叠。** `WorkflowAdapter.fold(envelope, state) -> state` 与主核 redo 重放同构——**状态是日志的确定性函数**。但主核还有 undo（回滚未提交事务），`fold` 只有前进。

**其三，能力声明要显式。** `_MEDIA` 表与 `ModelProvider` 枚举，对应 PG 的 `pg_type` / `pg_am` / `pg_settings`——**能做什么要登记，不能从实现猜**。差别是 PG 可 `SELECT` 全表，AG2 只能逐项问。

**其四，权限与授权。** `ApprovalRequired` 的 `always` 授权按实现标识记账，与 `GRANT EXECUTE ON FUNCTION` 同构——**授权要有明确对象**。但 PG 可 `REVOKE` 可 `\dp` 查询，AG2 的授权随上下文销毁。

**其五，危险状态的中断。** `HaltEvent` + `HaltCheckMiddleware` 与 `pg_cancel_backend` 同构——**危险状态要能立即停**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「运行状态、执行计划与代价要可查询」。** PG 有 `pg_stat_activity`（谁在跑、等什么）、`pg_stat_progress_vacuum`（压缩进度）、`EXPLAIN (ANALYZE, BUFFERS)`（执行路径与代价）、`pg_locks`（锁持有者）；AG2 三者都没有——`Agent` 的串行锁只在源码 docstring 里，`TransitionGraph` 只存 `to_dict()` 不能解释「这次为什么选了这个人」，`Hub` 没有投递积压视图。**「系统当前处于什么状态、为什么这样、跑了什么」必须能回答。**

**对 AI 工程，AG2 的六个机制直接可用。** 其一，**「事件总线分拦截与观察两层」**：策略拦截与监控观察用不同注册通道。其二，**「编排规则做成可序列化数据」**：多 agent 流程要能存下来、重放、跨进程。其三，**「人类介入是请求/回答协议」**：审批要带超时与选项，不能静默返回空。其四，**「压缩先持久化再丢弃」**：上下文裁剪要可回溯。其五，**「能力不对等宁可快失败」**：不要静默降级成不同行为。其六，**「委派显式构造、依赖分级继承」**：worker 的能力必须可审阅。
