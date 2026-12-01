---
project: vanna
feature: agent-loop
title: Agent 消息主循环
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/core/agent/agent.py
    symbols: [Agent, send_message, max_tool_iterations, _build_llm_request]
  - path: src/vanna/core/agent/config.py
    symbols: [AgentConfig, UiFeatures, AuditConfig]
---
## 一句话职责

把一条用户消息从用户解析、工作流短路、LLM 请求构建到工具循环完整编排起来，并以异步生成器持续向客户端吐出 UI 组件。

## 机制是什么

v2 的 `Agent` 是整个框架的枢纽，类 docstring 明说它「orchestrates LLM interactions, tool execution, and conversation management」，并列出 7 个可扩展点。对外的唯一消息入口 `send_message` 是一个 `AsyncGenerator[UiComponent, None]`，它自己不实现业务逻辑，只做一层 `try/except` 兜底：正常路径转发到内部方法 `_send_message`；任何异常都会记录完整 `traceback.format_exc()`，再依次吐出 `StatusCardComponent`（title「Error Processing Message」）、`StatusBarUpdateComponent`（status「error」）与 `ChatInputUpdateComponent`（placeholder「Try again...」），让用户在界面上能重试。

真正的状态机在 `_send_message`，顺序是硬编码的：先 `user_resolver.resolve_user(request_context)`；再判断是否为 starter 请求（空消息或 metadata 里 `starter_ui_request` 为真），若是则直接调 `workflow_handler.get_starter_ui` 并短路、不调用 LLM；随后才生成 `conversation_id` / `request_id`，跑 `before_message` hooks，加载或新建 `Conversation`，再给 `workflow_handler.try_handle` 一次短路机会——`WorkflowResult.should_skip_llm` 为真时连用户消息都不写入会话。

只有通过这两道短路后，消息才 `conversation.add_message(Message(role="user", ...))`，构造 `ToolContext`，跑 `context_enrichers`，拉取 `tool_registry.get_schemas(user)`，构建并增强 system prompt，最后 `_build_llm_request` 进入工具循环。

## 怎么实现的

工具循环是「`while tool_iterations < self.config.max_tool_iterations`」：`config.py` 里 `max_tool_iterations: int = Field(default=10, gt=0)`。循环内按 `config.stream_responses` 选 `_handle_streaming_response` 或 `_send_llm_request`；拿到 `LlmResponse` 后先看 `response.is_tool_call()`。

关键细节是**先把带 tool_calls 的 assistant 消息写入会话再执行工具**，源码注释写明原因「This is required for OpenAI API - tool messages must follow assistant messages with tool_calls」。每个工具调用会生成 `Task`，执行前跑 `before_tool` hooks、查 UI feature 权限（工具名/参数/错误分别由 `UiFeature.UI_FEATURE_SHOW_TOOL_NAMES` 等控制，并可按 `AuditConfig.log_ui_feature_checks` 审计），再 `tool_registry.execute(tool_call, context)`；`after_tool` hook 返回非 None 就能改写 `ToolResult`。执行完把 `role="tool"` 消息逐条加入会话，然后重新 `_build_llm_request` 进入下一轮。

非工具调用分支则吐出 `RichTextComponent` 并 `break`。若循环是因达到上限退出，`tool_iterations >= max_tool_iterations` 分支会吐 warning 状态条与「Tool Execution Limit Reached」提示，明确告诉用户结果可能不完整。收尾是 `auto_save_conversations` 控制下的 `conversation_store.update_conversation`、`after_message` hooks，以及给整个流程打 `agent.send_message` span 并记 `agent.message.duration` 指标（带 `hit_tool_limit` 标签）。

`_build_llm_request` 也不是裸拼装：它先让 `conversation_filters` 逐条过滤消息，再转 `LlmMessage`，再让 `llm_context_enhancer.enhance_user_messages` 增强，最后组装 `LlmRequest`（含 temperature / max_tokens / stream / system_prompt）。

## 关键取舍

**源码事实：** `src/vanna/core/agent/agent.py`（1407 行）的 `Agent.__init__` 同时接收 `lifecycle_hooks` / `llm_middlewares` / `error_recovery_strategy` / `context_enrichers` / `llm_context_enhancer` / `conversation_filters` / `observability_provider` 七个可选扩展点，docstring 逐条列出；`_send_message` 中先「Try workflow handler before adding message to conversation」，注释明确 `should_skip_llm` 时「Exit without calling LLM」；工具循环处注释「This is required for OpenAI API - tool messages must follow assistant messages with tool_calls」。`src/vanna/core/agent/config.py`（123 行）`AgentConfig` 默认值 `max_tool_iterations=10`、`stream_responses=True`、`auto_save_conversations=True`、`temperature=0.7`，`UiFeatures.can_user_access_feature` 用 `bool(user_groups & feature_groups)` 做交集且空列表表示全员可访问，`AuditConfig.include_full_ai_responses` 默认 False 并标注「privacy concern」。

**架构推论：** 「短路优先」把确定性逻辑（命令、starter UI）挡在 LLM 之前，既省钱又把可预期行为留在代码里；代价是 `Agent` 成了巨型编排器，1390 行里绝大多数是观测埋点与 UI 组件拼装。

**架构推论：** 「消息顺序即协议」——assistant(tool_calls) 必须先于 tool 消息，这是被上游 API 形状倒逼的约束，说明框架把会话历史当成对 LLM 的协议载荷而非内部日志。

**架构推论：** 「迭代上限 + 显式警告」把无限循环变成有界任务，但超限时的输出被明确标成 incomplete，诚实优于假装完成。

**而有一处主核明显更强：「执行路径要可查询」。** 主核（多模态数据库内核 `engine/db/`）的 SPI 层能把一次执行拆成可观测的阶段，对应 PG 的 `EXPLAIN ANALYZE` 能给出真实计划与逐算子耗时；v2 Agent 虽有 `observability_provider` 埋点，却没有一个「这次消息为什么调用了这些工具、每轮循环状态如何」的可查询执行视图——span 是外部推送的，不是内部可检索的结构。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/core/agent/agent.py` | `Agent` / `send_message` | 消息入口与异常兜底 |
| `src/vanna/core/agent/agent.py` | `_send_message` | 真实状态机（解析→短路→工具循环→保存） |
| `src/vanna/core/agent/agent.py` | `_build_llm_request` | 会话过滤、消息增强、请求组装 |
| `src/vanna/core/agent/agent.py` | `max_tool_iterations` | 工具循环上限（默认 10） |
| `src/vanna/core/agent/config.py` | `AgentConfig` / `UiFeatures` / `AuditConfig` | 运行参数、UI 权限、审计开关 |
| `src/vanna/core/workflow/base.py` | `WorkflowResult` / `should_skip_llm` | 短路 LLM 的返回值 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Vanna v2 Agents 文档](https://vanna.ai/docs/)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)

## 与主核 / AI 的关系

Agent 主循环与主核（多模态数据库内核 `engine/db/`）在「**一条请求进来后，如何按可预期阶段推进并在异常时留下可追溯状态**」这个问题上同构，但主核把执行状态做成了可查询的结构，vanna 更多靠流式 UI 与外部观测。

**其一，短路与 SPI 的「快速路径」同构。** `_send_message` 里 `WorkflowResult.should_skip_llm` 短路对应 PG 的 SPI  SPI 执行前的计划缓存命中或 utility 命令直通——**确定性工作不该走完整昂贵路径**；vanna 的短路靠 Python 分支，主核则靠分派表与状态机。

**其二，工具循环与执行器的算子循环同构。** `while tool_iterations < max_tool_iterations` 逐轮把 tool 结果回填会话再重新 `_build_llm_request`，像执行器逐算子把中间结果喂给下一步；但主核的 `EXPLAIN ANALYZE` 能输出每个算子的实际行数与耗时，vanna 的循环只有 span 埋点，**没有内建的执行计划视图**。

**其三，消息顺序即协议与 WAL 的顺序性同构。** 源码注释「tool messages must follow assistant messages with tool_calls」说明会话历史有严格顺序约束；对应主核 WAL 的顺序写入与 LSN——**协议正确性依赖顺序，而非内容**。

**其四，有界执行与资源治理对照。** `max_tool_iterations` 超限明确输出「Tool Execution Limit Reached」警告，对应 PG 的 `statement_timeout` / `lock_timeout`：超时要显式告知而非静默截断。

**其五，审计开关与 `pg_settings.source` 对照。** `AuditConfig.include_full_ai_responses` 默认 False 且标注隐私顾虑，`log_ui_feature_checks` 默认 False 因「can be noisy」；主核用 `pg_settings.source` 让每个配置的来源可查——**开关不仅要能开，还要能解释「谁开的、为什么开」**。

对 agent 工程最直接的价值有五条。其一，**确定性逻辑要在 LLM 之前短路**：命令与 starter UI 留在代码里。其二，**协议顺序要显式维护**：工具消息必须跟在带 tool_calls 的助手消息之后。其三，**循环必须有界且超限要诚实**：给出 incomplete 信号。其四，**多扩展点要集中声明**：`Agent` 的七点注入让定制不改主流程。其五，**可观测性要能回答「为什么」**：参考主核把执行状态做成可查询结构，而非只推外部指标。
