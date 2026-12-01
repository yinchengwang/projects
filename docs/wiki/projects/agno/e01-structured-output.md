---
project: agno
feature: structured-output
title: 结构化输出与响应模型
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/agent/_response.py
    symbols: [get_response_format, convert_response_to_structured_format, model_should_return_structured_output]
  - path: libs/agno/agno/models/response.py
    symbols: [ModelResponse]
---
## 一句话职责

根据模型能力在「原生结构化输出 / JSON Schema / JSON 模式」之间选择路径，并把响应解析成调用方声明的 pydantic 类型。

## 机制是什么

**结构化输出在 Agno 里是「能力探测 + 三路分支」。** `agent/_response.py`（1948 行）的 `get_response_format` 根据 `output_schema`（来自 `run_context`）与模型能力位决定 `response_format`：

1. `model.supports_native_structured_outputs` 为真且（未开 `use_json_mode` 或 `structured_outputs` 为真）→ 直接返回 `output_schema`；
2. `model.supports_json_schema_outputs` 为真 → 返回 `{"type": "json_schema", "json_schema": {"name": ..., "schema": output_schema.model_json_schema()}}`（若 output_schema 是 dict 则直接透传）；
3. 都不支持 → 返回 `{"type": "json_object"}`。

**`model_should_return_structured_output` 判断模型是否能原生返回结构化结果。** 条件：`supports_native_structured_outputs and output_schema is not None and (not use_json_mode or structured_outputs)`。日志里能看到分支选择：「Model supports native structured outputs but it is not enabled. Using JSON mode instead.」——**把「为什么走这条路」写进日志**。

**`ModelResponse`（`models/response.py`，284 行）是中立的响应对象。** `ModelResponseEvent` 枚举含 `tool_call_paused` / `tool_call_started` / `tool_call_completed` / `assistant_response` / `compression_started` / `compression_completed` / `model_request_started` / `model_request_completed` / `fallback_model_activated`；`ToolExecution` 承载 HITL 字段（`requires_confirmation` / `confirmed` / `requires_user_input` / `answered` / `approval_type` / `approval_id`），`is_paused` 属性直接布尔化三个 HITL 标记。

## 怎么实现的

**解析分「dict 直接解析」与「pydantic 模型解析」两路。** `convert_response_to_structured_format` 检查 content 类型：若 output_schema 是 dict，用 `parse_response_dict_str` 把字符串转 dict 并设置 `content_type = "dict"`；若 output_schema 是 pydantic 类且 `agent.parse_response` 为真，用 `parse_response_model_str(content, output_schema)` 转成 BaseModel，并设置 `content_type = output_schema.__name__`。失败只 log warning——**解析失败不改变响应内容**。

**模型侧还有 `parse_tool_calls` 与输出模型回退。** 主循环第 9 步之后，`generate_response_with_output_model` / `parse_response_with_parser_model` 分别处理「用输出模型再生成一次」与「用解析模型单独解析」——**结构化输出不只有「模型原生」一条路**。

**响应事件有统一的存储/跳过机制。** `handle_event`（`utils/events.py`）在 Agent 层按 `agent.events_to_skip` 与 `agent.store_events` 决定是否 yield 与存储；`ModelResponseEvent` 的中立枚举让 provider 子类只需产出标准事件。

## 关键取舍

**源码事实：** `agent/_response.py`（1948 行）`get_response_format`（第 857 行）三路分支原文日志「Setting Model.response_format to Agent.output_schema」/「Model supports native structured outputs but it is not enabled. Using JSON mode instead.」/「Model does not support structured or JSON schema outputs」；`convert_response_to_structured_format`（第 904 行）_parse_response_dict_str_ 与 `parse_response_model_str` 两路。`models/response.py`（284 行）`ModelResponseEvent` 第 12 行九个事件值，`ToolExecution.is_paused` 第 72 行 `bool(requires_confirmation or requires_user_input or external_execution_required)`。

**架构推论：** 「能力探测 + 三路分支」让同一套 Agent 代码适配从 OpenAI 到本地模型的各种结构化能力。

**架构推论：** 「解析失败只告警」保证结构化解析不会让整次运行失败——**可用性优先于严格性**。

**架构推论：** 「中立响应事件」让 provider 差异止步于适配层。

**架构推论：** 「HITL 字段进响应模型」让暂停状态与工具执行一起持久化。

**而有一处主核明显更强：** Agno 的 `output_schema` 是运行时友好解析，没有数据库约束层的强制校验；主核 `CHECK` 约束与 `NOT NULL` 在写入时就拒绝非法值。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/agent/_response.py` | `get_response_format` | 按能力选择响应格式 |
| `libs/agno/agno/agent/_response.py` | `model_should_return_structured_output` | 原生结构化判定 |
| `libs/agno/agno/agent/_response.py` | `convert_response_to_structured_format` | 响应解析 |
| `libs/agno/agno/agent/_response.py` | `generate_response_with_output_model` | 输出模型回退 |
| `libs/agno/agno/models/response.py` | `ModelResponse` | 中立响应对象 |
| `libs/agno/agno/models/response.py` | `ModelResponseEvent` | 标准化响应事件 |
| `libs/agno/agno/models/response.py` | `ToolExecution` | 工具执行与 HITL 字段 |

## 参考

- [Agno 源码：agent/_response.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/agent/_response.py)
- [Agno 结构化输出文档](https://docs.agno.com/agents/structured-output)
- [Pydantic 文档](https://docs.pydantic.dev/)

## 与主核 / AI 的关系

结构化输出与主核 `engine/db/` 的 `catalog/` 约束层在「**结构定义与校验**」上对照。

**output_schema ≈ schema 定义。** Agno 用 pydantic 类声明结构；主核 `catalog/` 存列定义。两者都是「结构单一定义源」。

**三路能力分支 ≈ 存储适配。** 原生 / JSON Schema / JSON 模式对应主核 `spi/` 对不同存储引擎的适配——**同一意图，多种落地方式**。

**ModelResponseEvent ≈ 执行事件。** 主核 `EXPLAIN ANALYZE` 输出执行事件与耗时；Agno 用标准事件让上层统一消费。

**而有一处主核明显更强：** 主核 `CHECK` / `NOT NULL` 在写入时就拒绝非法值（fail-fast）；Agno 的 `output_schema` 是生成后友好解析，失败只告警不改内容——非法值已经进入系统。

**对 agent 工程的五条启示。** 其一，**结构化输出按能力分路**，别假设所有模型都支持。其二，**把能力判定记进日志**，便于排查为何走了某条路。其三，**解析失败只告警**，可用性优先。其四，**响应事件标准化**，provider 差异止于适配层。其五，**HITL 字段随执行记录一起持久化**，暂停状态才能续跑。
