---
project: ag2
feature: openai-client
title: OpenAI 客户端与映射层
page_type: feature
schema_version: 1
refs:
  - path: ag2/config/openai/openai_client.py
    symbols: [OpenAIClient, CreateOptions, _process_stream]
  - path: ag2/config/openai/mappers.py
    symbols: [convert_messages, tool_to_api, normalize_usage, response_proto_to_schema]
---
## 一句话职责

`OpenAIClient` 把内部事件序列与工具 schema 经 `mappers` 映射成 Chat Completions 的请求体，调用供应商 SDK，再把同步响应或异步流归一成 `ModelResponse`；`mappers` 是一组纯函数，负责消息、工具、响应 schema 与用量四条转换线。

## 机制是什么

**客户端只做三件事：拼请求、发请求、归一响应。** `OpenAIClient.__init__` 把所有连接参数原样交给 `AsyncOpenAI`（`api_key` / `organization` / `project` / `base_url` / `timeout` / `max_retries` / `default_headers` / `http_client`），并保留一份 `CreateOptions`；`__call__` 里 `convert_messages(prompt, messages, serializer)` 得消息、`[tool_to_api(t) for t in tools]` 得工具、`response_proto_to_schema(response_schema) or omit` 得结构化输出格式，然后 `await self._client.chat.completions.create(**self._create_options, response_format=..., messages=..., tools=...)`。

**`CreateOptions` 是 `TypedDict(total=False)`，只有 `model` 是 `Required`。** 它逐条列出温度、`max_tokens`、`tool_choice`、`parallel_tool_calls`、`metadata`、`prompt_cache_key`、`service_tier`、`verbosity`、`reasoning_effort`、`extra_body` 等生成参数。**`model` 必填是硬约束**：`__call__` 里 `if self._create_options is None: raise ValueError("OpenAIClient was built without create options, so it has no model to call.")`——**空选项集在语义上不存在，所以用 `None` 而不是空字典表示「未配置」**，源码注释也明说："Left as ``None`` rather than widened to an empty mapping: ``model`` is required, so there is no such thing as an empty set of create options."**

**四条映射线各自独立、都是纯函数：**
- `convert_messages(system_prompt, messages, serializer)`：系统提示词 `"\n".join(system_prompt)` 拼成一条 `{"role": "system"}`，然后逐事件转成 `ModelResponse` / `ToolResultEvent` / `TextInput` 等对应的 Chat 消息；
- `tool_to_api(t: ToolSchema)`：`FunctionToolSchema` 转 `{"type": "function", ...}`，其余类型抛 `UnsupportedToolError`；
- `response_proto_to_schema(response)`：把 `ResponseProto` 转成 `response_format={"type": "json_schema", "json_schema": {"schema": ..., "name": ..., "strict": True"}}`；
- `normalize_usage(usage)`：把 `CompletionUsage` 归一成内部 `Usage`。

## 怎么实现的

**`_strictify_schema` 是 OpenAI 严格模式适配的核心**："Recursively coerce a JSON Schema into OpenAI's strict subset." 它对 `type == "object"` 的节点 `setdefault("additionalProperties", False)`，再递归处理 `properties`——**严格模式要求每个 object 都显式关闭额外属性，这是供应商特定约束在映射层被吸收的典型例子**。

**`tool_to_api` 有一条「快失败」分支值得注意**：`if t.defer_loading:` 就 `raise UnsupportedToolError("function with defer_loading (use the Responses API)", "openai-completions")`。注释解释："Tool search / deferred loading is a Responses-API feature; the Chat Completions API has no way to load deferred tools. Fail fast instead of silently sending the tool eagerly (which would defeat defer_loading and give no error)."——**能力不对等时宁可报错，也不静默降级**。

**`_process_completion` 处理「零 choices」的边界**："A completion can arrive with no choices — a content filter answers that way. The turn still spent tokens and still has to come back as a response." 于是 `if completion.choices:` 才解析内容与工具调用，但**无论有无 choices 都构造 `ModelResponse` 并归一 usage**——**花了 token 就必须回一个响应**。

**`_process_stream` 按 index 累积工具调用。** 注释写明原因："Accumulate tool calls by index (streaming sends partial updates per index)"——流式下同一工具调用的 name 与 arguments 分片到达，必须按 `index` 归并而不是按到达顺序拼接。流式过程中通过 `context.send(ModelMessageChunk(...))` 逐个推增量，最终仍返回完整 `ModelResponse`。

**工具调用只接受函数工具**：`if not isinstance(call, ChatCompletionMessageFunctionToolCall): raise UnsupportedToolError(call.type, "openai-completions")`，注释 "ag2 sends function tools only, so there is nothing else to call back."——**内部只支持函数工具，其他类型直接失败而不是部分支持**。

## 关键取舍

**源码事实：** `ag2/config/openai/openai_client.py`（272 行）定义 `class CreateOptions(TypedDict, total=False)`（`model: Required[ChatModel | str]`）、`class OpenAIClient(LLMClient)`（注释 "Left as ``None`` rather than widened to an empty mapping: ``model`` is required, so there is no such thing as an empty set of create options."、`"A completion can arrive with no choices — a content filter answers that way."`、`"Accumulate tool calls by index (streaming sends partial updates per index)"`、`"ag2 sends function tools only, so there is nothing else to call back."`）、`_process_stream`；`ag2/config/openai/mappers.py`（862 行）定义 `convert_messages`（system 拼 `"\n".join(system_prompt)`）、`tool_to_api`（"Fail fast instead of silently sending the tool eagerly (which would defeat defer_loading and give no error)"）、`response_proto_to_schema`、`_strictify_schema`（"Recursively coerce a JSON Schema into OpenAI's strict subset"）、`normalize_usage`（映射 `cache_read_input_tokens` / `cache_creation_input_tokens` / `thinking_tokens`）。

**架构推论：** 「映射层是纯函数」让供应商差异完全被隔离在 `mappers.py`，客户端代码可读且可测，代价是每加一个工具类型要改十个供应商的映射器。

**架构推论：** 「必填字段决定空值语义」比「约定不能为空」更可靠——`None` 与 `{}` 在语义上必须不同。

**架构推论：** 「能力不对等快失败」避免了静默行为漂移，但把兼容负担推给调用方（要换 Responses API）。

**而有一处主核明显更强：**「映射与表达能力的差异要可查询」。PG 通过 `pg_am`、`pg_type` 与 `EXPLAIN` 让「这个访问方式支持什么、这次查询走了哪条路径」可枚举可验证；ag2 的映射差异只体现在运行时抛出的 `UnsupportedToolError` 上，事前无法查询「这个供应商支持哪些工具类型」。

对 agent 工程的四条启示：其一，供应商差异收敛到纯函数映射层。其二，必填字段决定「未配置」用 `None` 而非空容器。其三，能力不对等宁可快失败，不要静默降级。其四，流式增量必须按稳定键归并。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/config/openai/openai_client.py` | `OpenAIClient` | Chat Completions 客户端 |
| `ag2/config/openai/openai_client.py` | `CreateOptions` | 生成参数 TypedDict |
| `ag2/config/openai/openai_client.py` | `_process_stream` | 流式响应累积 |
| `ag2/config/openai/mappers.py` | `convert_messages` | 事件序列 → Chat 消息 |
| `ag2/config/openai/mappers.py` | `tool_to_api` | 工具 schema → 供应商格式 |
| `ag2/config/openai/mappers.py` | `response_proto_to_schema` | 结构化输出格式 |
| `ag2/config/openai/mappers.py` | `normalize_usage` | 用量归一 |
| `ag2/config/openai/mappers.py` | `_strictify_schema` | 严格模式适配 |

## 参考

- [AG2 源码：openai_client.py](https://github.com/ag2ai/ag2/blob/main/ag2/config/openai/openai_client.py)
- [AG2 源码：openai/mappers.py](https://github.com/ag2ai/ag2/blob/main/ag2/config/openai/mappers.py)
- [OpenAI 结构化输出与 JSON Schema 严格模式](https://platform.openai.com/docs/guides/structured-outputs)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`OpenAIClient` 与它的映射层与主核（多模态数据库内核）在「**方言差异怎么被吸收、能力不对等怎么处理**」这个问题上同构。

**其一，mappers 对应主核的方言适配层。** 十条映射线与主核把标准 SQL 翻译成存储引擎私有格式同构——**方言差异集中在一层，不污染核心逻辑**。PG 用 `pg_am` 登记每种访问方式的能力，ag2 的映射能力只体现在运行时 `UnsupportedToolError`。

**其二，`_strictify_schema` 对应主核的类型输入函数。** 递归关闭 `additionalProperties` 与主核把输入强制转成内部表示同构——**供应商的严格子集必须被显式满足，不能假设对方宽容**。

**其三，零 choices 也返回响应对应「失败也要留痕」。** 内容过滤导致零 choices 时仍归一 usage 并返回 `ModelResponse`，与主核事务失败仍写错误日志并会计入统计同构——**消耗了资源就必须留下可核对的记录**。

**其四，快失败对应主核的能力检查。** `tool_to_api` 对 `defer_loading` 直接抛错而不是静默降级，与主核在计划期就拒绝不支持的查询形状同构——**「做不到」要在入口说清楚**。

**而有一处主核明显更强：「能力与执行路径要事前可查询」。** PG 可以用 `EXPLAIN` 拿到执行路径、用 `pg_am` 查访问方式能力，事前一清二楚；ag2 只能在运行到 `tool_to_api` 才知道「这个供应商不支持 defer_loading」——**「哪些工具能在哪个供应商上用」应该能在发起请求前回答**。

对 agent 工程的四条启示：其一，供应商差异收敛到纯函数映射层。其二，必填字段决定「未配置」用 `None`。其三，能力不对等宁可快失败。其四，流式增量按稳定键归并。
