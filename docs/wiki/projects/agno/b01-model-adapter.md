---
project: agno
feature: model-adapter
title: 模型适配与重试层
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/models/base.py
    symbols: [Model, response, _is_retryable_error, _format_tools, _invoke_with_retry]
  - path: libs/agno/agno/models/response.py
    symbols: [ModelResponse, ToolExecution]
---
## 一句话职责

`Model` 抽象基类把各 provider 的请求/响应差异收敛到 `invoke` / `invoke_stream` / `response` 四个口，并在其上运行工具调用循环、缓存与重试。

## 机制是什么

**Agno 的模型层是「抽象基类 + provider 子类」结构。** `models/base.py`（3320 行）定义 `Model(ABC)`：字段含 `id`、`name`、`provider`、`model_type`（`ModelType.MODEL` / `OUTPUT_MODEL` / `PARSER_MODEL`）、`supports_native_structured_outputs`、`supports_json_schema_outputs`、`cache_response`、`retries`、`delay_between_retries`、`exponential_backoff`、`retry_with_guidance`。子类（如 `models/openai/chat.py`）实现 `invoke` / `ainvoke` / `invoke_stream` / `ainvoke_stream` / `parse_tool_calls` / `_format_function`。

**`response()` 不是单次请求，而是「一轮工具调用循环」。** 它构建 `_tool_dicts = self._format_tools(tools)` 与 `_functions = {tool.name: tool for tool in tools if isinstance(tool, Function)}`，然后进入 `while True`：压缩工具结果 → `invoke` → 解析 tool calls → 执行函数 → 把结果格式化回 messages → 决定是否继续循环。

**`ModelResponse` 是中立的响应对象。** `models/response.py`（222 行）定义 `ModelResponseEvent`（`tool_call_started` / `tool_call_completed` / `tool_call_paused`）与 `ToolExecution`，把不同 provider 的 tool call 表达成统一结构；`merge_tool_executions` 负责合并执行记录。

## 怎么实现的

**工具列表排序以命中 prompt cache。** `_format_tools` 把 `Function` 转成 `{"type": "function", "function": ...}`，dict 直接当内置工具透传；然后 `_tool_dicts.sort(key=self._tool_name)`。注释原文：「Deterministic ordering so prompt caching gets consistent cache hits. Applies across providers — Anthropic, OpenAI, and Gemini prompt/context caching all require stable request prefixes.」**这是把「排序」从细节提升为跨 provider 的一致性纪律**。

**重试分两类。** `_invoke_with_retry` 捕获 `ModelProviderError`：先 `ModelProviderError.classify(e)` 分类，再 `_is_retryable_error` 判断——`ContextWindowExceededError` 直接不可重试；`error.status_code in NON_RETRYABLE_STATUS_CODES`（400/401/403/404/413/422）不可重试；错误消息含 `CONTEXT_WINDOW_PATTERNS` 也不可重试（纵深防御）；429 与 5xx 可重试。`RetryableModelProviderError` 则走「追加 guidance message 后重试一次」的路径，计数到 `retry_with_guidance_limit` 后抛 `ModelProviderError`。

**工具循环的退出条件写得极细。** 每轮结束后检查：`stop_after_tool_call` → break；`after_tool_results` 回调（注释「failure to checkpoint must not kill a working run」，异常只 log）；`requires_confirmation` / `external_execution_required` / `requires_user_input` → break（HITL）；`run_response.requirements` 有未解决项 → break。若 `tool_call_paused` 事件出现，会把 `RunRequirement(tool_execution=...)` 追加到 run_response。

**缓存按 key 命中。** `cache_response=True` 时用 `_get_model_cache_key(messages, stream, response_format, tools)` 生成 key，命中则 `_model_response_from_cache` 直接返回。

## 关键取舍

**源码事实：** `models/base.py`（3320 行）`_format_tools` 第 602 行注释原文「Deterministic ordering so prompt caching gets consistent cache hits」；`_is_retryable_error` 第 199 行 docstring 明列不可重试的 400/401/403/404/413/422 与 context-window 模式；`response` 第 655 行的 docstring 说明 `after_tool_results` 是「per tool batch, after tool result messages are appended and before the next model call」；第 852-859 行注释「Failure to checkpoint must not kill a working run — log and continue」。`models/response.py`（222 行）定义 `ModelResponse` / `ToolExecution` / `merge_tool_executions`。

**架构推论：** 「响应 = 工具循环」把多轮 tool use 收敛进模型层，Agent 主循环只需一次 `call_model_with_fallback`。

**架构推论：** 「确定性排序」是prompt cache 的前提，属于**用微小成本换大缓存收益**。

**架构推论：** 「不可重试错误分类」避免对 401/context overflow 做无意义的重试，节省延迟与费用。

**架构推论：** 「HITL 三类 break 条件」把人工介入点做成协议字段，而非提示词约定。

**而有一处主核明显更强：** Agno 的重试分类是硬编码状态码表，没有可观测的「重试计数 / 等待事件类型」；主核有 `pg_stat_activity.wait_event_type` 与 `pg_settings` 可查询系统正在等什么、配置来自哪里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/models/base.py` | `Model` | provider 抽象基类 |
| `libs/agno/agno/models/base.py` | `response` / `aresponse` | 工具调用主循环 |
| `libs/agno/agno/models/base.py` | `_format_tools` | 工具定义排序（prompt cache） |
| `libs/agno/agno/models/base.py` | `_invoke_with_retry` / `_is_retryable_error` | 错误分类与重试 |
| `libs/agno/agno/models/base.py` | `_format_function` | Function → 请求格式 |
| `libs/agno/agno/models/response.py` | `ModelResponse` / `ToolExecution` | 中立响应与工具执行记录 |
| `libs/agno/agno/models/response.py` | `merge_tool_executions` | 执行记录合并 |

## 参考

- [Agno 源码：models/base.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/models/base.py)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)
- [Anthropic Prompt Caching 文档](https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching)

## 与主核 / AI 的关系

模型适配层与主核 `engine/db/` 的 `spi/` 适配层在「**稳定前缀与错误分类**」上形成对照。

**确定性排序 ≈ 稳定的执行计划形状。** `_format_tools` 排序保证 prompt cache 命中；主核 `EXPLAIN ANALYZE` 展示的执行计划也要求结构稳定才能复用 prepared statement 与缓存。**「可缓存性来自确定性」是共同定律**。

**错误分类 ≈ 错误码映射。** `_is_retryable_error` 把 provider 错误分成可重试（429/5xx）与不可重试（4xx/context overflow）；主核内部 `E_*` 错误码统一映射到公开 `DB_E_*`。**都要把外部混乱归一为内部有序**。

**工具循环 ≈ 执行算子循环。** `Model.response` 的 while True 对应主核 `query/exec.c` 的火山模型 `next()` 循环——**每轮产出、检查条件、决定是否继续**。

**而有一处主核明显更强：** 主核有 `pg_stat_activity.wait_event_type` 与 `EXPLAIN ANALYZE` 让「正在等什么、走了哪条路」可查询；Agno 的工具循环只有 log，没有结构化的执行路径视图。

**对 agent 工程的五条启示。** 其一，**请求结构要确定性排序**，否则 prompt cache 命中率崩塌。其二，**错误要分类重试**，别对不可恢复错误做指数退避。其三，**工具循环要有明确 break 条件**（stop / HITL / requirement）。其四，**回调失败不能拖垮主流程**，只记录日志。其五，**响应要中立化**，上层不该认识 provider 的 tool call 格式。
