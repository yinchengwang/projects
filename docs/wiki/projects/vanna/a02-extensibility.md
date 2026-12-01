---
project: vanna
feature: extensibility
title: 七个扩展点
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/core/lifecycle/base.py
    symbols: [LifecycleHook, before_message, after_tool]
  - path: src/vanna/core/middleware/base.py
    symbols: [LlmMiddleware]
  - path: src/vanna/core/recovery/base.py
    symbols: [ErrorRecoveryStrategy, RecoveryActionType]
---
## 一句话职责

在消息、工具与 LLM 请求的每个关键阶段提供可插拔钩子，让配额、日志、重试、缓存等横切关注点不改 Agent 主流程就能接入。

## 机制是什么

v2 把「用户可能想改的地方」抽象成七个扩展点，并在 `Agent` 的 docstring 里逐条列出：`lifecycle_hooks`、`llm_middlewares`、`error_recovery_strategy`、`context_enrichers`、`llm_context_enhancer`、`conversation_filters`、`observability_provider`。这不是随意堆接口——每一个都对应 `_send_message` / `_build_llm_request` / `_send_llm_request` 中的一段明确调用点。

 hooks 类走的是「子类覆盖、基类给 NoOp」的轻量模式：`LifecycleHook` 是 ABC，但四个方法 `before_message` / `after_message` / `before_tool` / `after_tool` 都有默认实现（返回 None 或 pass），子类只覆盖需要的。docstring 明说可用来「Modify messages before processing」「Enforce quotas or rate limits」「Transform tool results」「Add custom validation」，并给出 `QuotaCheckHook()` / `LoggingHook()` 的示例。

`LlmMiddleware` 作用于 `_send_llm_request`：在 `llm_service.send_request(request)` 之前逐条跑 `before_llm_request(request)`，返回值直接替换 request，因此中间件可以重写模型、温度、工具列表；之后才真正发请求。`ErrorRecoveryStrategy` 则是 docstring 里给出「ExponentialBackoffStrategy」示例的策略接口，用 `handle_tool_error` / `handle_llm_error` 返回 `RecoveryAction`（含 `RecoveryActionType.RETRY` / `FAIL` 与 `retry_delay_ms`），不过要注意的是基类默认实现是立即 FAIL。

## 怎么实现的

**生命周期钩子的四个落点**都嵌在 `Agent` 主循环里：`before_message(user, modified_message)` 在会话加载前执行，返回非 None 就替换 `message`，因此可以做输入改写或抛 `AgentError` 阻断；`before_tool(tool, context)` 在 `tool_registry.execute` 之前、且只在 `get_tool` 成功时跑；`after_tool(result)` 在工具执行之后，返回非 None 就替换 `ToolResult`，可以脱敏或补元数据；`after_message(conversation)` 在消息处理收尾时跑。每一处外层都包了 `observability_provider.create_span`，span 名分别是 `agent.hook.before_message` / `agent.hook.before_tool` / `agent.hook.after_tool` / `agent.hook.after_message`，并记录 `agent.hook.duration` 指标（带 hook 类名、phase、tool 标签）。

**`LlmMiddleware` 的链路**在 `_send_llm_request`：循环 `for middleware in self.llm_middlewares`，`request = await middleware.before_llm_request(request)`，然后 `llm_span` 记录 model 与 stream 字段，最后 `response = await self.llm_service.send_request(request)`；响应后还有 `after_llm_response` 一类的后处理（若中间件提供）。这让缓存中间件能在发请求前直接返回缓存响应。

**`ErrorRecoveryStrategy` 的两种错误路径**是 `handle_tool_error(error, context, attempt)` 与 `handle_llm_error(error, request, attempt)`，基类默认都返回 `RecoveryAction(action=RecoveryActionType.FAIL, message=...)`。这里的 `RecoveryActionType` 定义了可选动作，让子类不必自己发明状态机。

**其余四点**各有专职落点：`context_enrichers` 在 `ToolContext` 构造后逐条 `enrich_context(context)`；`llm_context_enhancer` 在系统提示词构建后 `enhance_system_prompt`，并在 `_build_llm_request` 里 `enhance_user_messages`；`conversation_filters` 在 `_build_llm_request` 开头逐条 `filter_messages`；`observability_provider` 则几乎贯穿所有阶段。

## 关键取舍

**源码事实：** `src/vanna/core/lifecycle/base.py`（83 行）`class LifecycleHook(ABC)` 的四个方法都有默认实现：`before_message` 返回 None、`after_message` pass、`before_tool` pass、`after_tool` 返回 None；docstring 写「Subclass this to create custom hooks that can: Modify messages before processing / Add logging or telemetry / Enforce quotas or rate limits / Transform tool results / Add custom validation」。`src/vanna/core/middleware/base.py` 定义 `LlmMiddleware`；`src/vanna/core/recovery/base.py`（84 行）`ErrorRecoveryStrategy` 的 `handle_tool_error` / `handle_llm_error` 在基类默认返回 `RecoveryAction(action=RecoveryActionType.FAIL, message=f"Tool error: {str(error)}")`，docstring 给出指数退避子类示例（`delay = (2 ** attempt) * 1000`）。

**架构推论：** 「ABC + NoOp 默认方法」是低摩擦扩展：用户不必实现整套接口，只覆盖关心的一个方法；代价是接口没有强制约束，漏写方法静默降级。

**架构推论：** 「钩子返回值语义」统一为「None 表示不改写、非 None 表示替换」，简洁但也有歧义风险——`before_message` 返回空字符串是合法改写还是 falsy 忽略？源码用 `is not None` 判断，因此空串是合法改写。

**架构推论：** 「恢复策略默认 FAIL」是一个安全默认值：框架不擅自重试可能有副作用的 SQL 工具，把重试决策权交给显式配置的子类。

**而有一处主核明显更强：「钩子链的顺序与冲突要可解释」。** 主核（多模态数据库内核 `engine/db/`）的分层门禁由 `tools/check_deps.sh` 强制，依赖方向是硬规则；对应 PG 的 `pg_settings.source` 能说明配置来自哪里。vanna 的七个扩展点都是列表顺序执行，却没有「谁改了 request / 谁改了 result」的审计视图，多个中间件冲突时只能靠人读代码。

对 agent 工程最直接的价值有五条。其一，**横切关注点做成钩子**：配额、日志、缓存不侵入主流程。其二，**NoOp 默认降低接入门槛**：只覆盖需要的方法。其三，**返回值语义要写清楚**：None vs 非 None 的替换约定必须文档化。其四，**危险操作默认不重试**：让恢复策略显式声明。其五，**扩展链要有冲突可观测性**：参考主核的分层门禁与配置来源，让每个改写可追溯。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/core/lifecycle/base.py` | `LifecycleHook` | 消息/工具生命周期钩子基类（NoOp 默认） |
| `src/vanna/core/lifecycle/base.py` | `before_message` / `after_tool` | 输入改写与结果改写 |
| `src/vanna/core/middleware/base.py` | `LlmMiddleware` | LLM 请求/响应拦截（缓存、过滤、计费） |
| `src/vanna/core/recovery/base.py` | `ErrorRecoveryStrategy` | 工具/LLM 错误恢复策略 |
| `src/vanna/core/recovery/base.py` | `RecoveryActionType` | RETRY / FAIL 动作枚举 |
| `src/vanna/core/agent/agent.py` | `agent.hook.*` / `agent.middleware.*` span | 每个扩展点的观测埋点 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Vanna Agents 扩展示例](https://github.com/vanna-ai/vanna/tree/main/src/vanna/examples)
- [PostgreSQL 配置来源文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

七个扩展点与主核（多模态数据库内核 `engine/db/`）在「**如何在稳定主流程上开放定制而不破坏不变量**」这个问题上同构，但主核用编译期分层门禁保证方向，vanna 靠运行时约定。

**其一，NoOp 默认钩子与 PG 的 hook 机制对照。** `LifecycleHook` 的四个方法都给默认实现，对应 PG 的 `ProcessUtility_hook` / `ExecutorStart_hook` 一类扩展点——**插件只需覆盖关心的回调**，主流程保持完整。

**其二，中间件链与 SPI 的执行前/后处理对照。** `LlmMiddleware.before_llm_request` / `after_llm_response` 逐条改写 request/response，像 SPI 在执行前后对查询树做改写；但 PG 用 `EXPLAIN ANALYZE` 能看到改写后的实际计划，vanna 的中间件改写没有「最终 request 长什么样」的查询视图。

**其三，恢复策略与 `pg_stat_activity.wait_event_type` 对照。** 主核把等待事件归类为可查询的状态；vanna 的 `RecoveryActionType.RETRY/FAIL` 是离散决策，但没有「为什么这次选择重试」的可查询历史——**策略决策也应可观测**。

**其四，默认 FAIL 与 `checkpoint_timeout` 的安全哲学对照。** 危险操作默认不重试，对应主核事务默认不自动提交——**破坏性动作要显式授权**。

**其五，分层门禁对照。** 主核由 `tools/check_deps.sh` 强制 L0→L4 依赖方向，违反即失败；vanna 的七个扩展点没有类似机制，多个钩子同时改写同一对象时顺序即语义却无校验。

对 agent 工程最直接的价值有五条。其一，**把横切关注点做成钩子**而非散落 if。其二，**默认方法给 NoOp**降低实现成本。其三，**明确 None vs 非 None 的替换语义**避免歧义。其四，**危险路径默认不重试**。其五，**扩展链要能回答「谁改了什么」**，参考主核把状态与配置来源做成可查询对象。
