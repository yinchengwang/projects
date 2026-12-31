---
project: agno
feature: structured-output
title: 结构化输出与响应模型
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/agent/_response.py
    symbols: [get_response_format, convert_response_to_structured_format, model_should_return_structured_output]
  - path: libs/agno/agno/models/response.py
    symbols: [ModelResponse]
---

<figure class="wiki-viz" data-viz="agno-e01-structured-output" data-kind="flow-chart" data-title="Agno 结构化输出与响应模型：能力探测、三路分支与解析回退"></figure>

## 一句话职责

根据模型能力在「原生结构化输出 / JSON Schema / JSON 模式」之间选择路径，并把响应解析成调用方声明的 pydantic 类型。

## 机制是什么

**结构化输出在 Agno 里是「能力探测 + 三路分支」。** `agent/_response.py`（1948 行）的 `get_response_format` 根据 `output_schema`（来自 `run_context`）与模型能力位决定 `response_format`：

1. `model.supports_native_structured_outputs` 为真且（未开 `use_json_mode` 或 `structured_outputs` 为真）→ 直接返回 `output_schema`；
2. `model.supports_json_schema_outputs` 为真 → 返回 `{"type": "json_schema", "json_schema": {"name": ..., "schema": output_schema.model_json_schema()}}`（若 output_schema 是 dict 则直接透传）；
3. 都不支持 → 返回 `{"type": "json_object"}`。

**`model_should_return_structured_output` 判断模型是否能原生返回结构化结果。** 条件：`supports_native_structured_outputs and output_schema is not None and (not use_json_mode or structured_outputs)`。日志里能看到分支选择：「Model supports native structured outputs but it is not enabled. Using JSON mode instead.」——**把「为什么走这条路」写进日志**。

**`ModelResponse`（`models/response.py`，284 行）是中立的响应对象。** `ModelResponseEvent` 枚举含 `tool_call_paused` / `tool_call_started` / `tool_call_completed` / `assistant_response` / `compression_started` / `compression_completed` / `model_request_started` / `model_request_completed` / `fallback_model_activated`；`ToolExecution` 承载 HITL 字段（`requires_confirmation` / `confirmed` / `requires_user_input` / `answered` / `approval_type` / `approval_id`），`is_paused` 属性直接布尔化三个 HITL 标记。

### 为什么把能力判定写进日志

排查时要知道为什么走了这条路 —— 可观测。

### 为什么三路而不是一路

模型能力差异大 —— 按能力选。

### 为什么用 output_schema 来自 run_context

每次运行可能不同 —— 上下文里带。

### 为什么用三路而不强迫模型

模型能力不一样 —— 还要适配本地模型。

### 为什么解析失败只告警

可用性优先 —— 严苛校验会让整次运行失败。

### 为什么事件要分开始与结束

流式里要能配对 —— 开始与结束。

### 为什么把能力位放模型上

能力是模型属性 —— 不是调用参数。

### 为什么有 fallback 事件

回退是运行的一部分 —— 要通知。

### 为什么把 schema 声明成类

调用方要类型 —— pydantic 能验。

### 为什么 interfaces 要与能力对齐

能力位决定用什么格式 —— 对齐就好。

### 为什么模型响应要中立化

上层不该认识 provider —— 中立。

## 怎么实现的

**解析分「dict 直接解析」与「pydantic 模型解析」两路。** `convert_response_to_structured_format` 检查 content 类型：若 output_schema 是 dict，用 `parse_response_dict_str` 把字符串转 dict 并设置 `content_type = "dict"`；若 output_schema 是 pydantic 类且 `agent.parse_response` 为真，用 `parse_response_model_str(content, output_schema)` 转成 BaseModel，并设置 `content_type = output_schema.__name__`。失败只 log warning——**解析失败不改变响应内容**。

**模型侧还有 `parse_tool_calls` 与输出模型回退。** 主循环第 9 步之后，`generate_response_with_output_model` / `parse_response_with_parser_model` 分别处理「用输出模型再生成一次」与「用解析模型单独解析」——**结构化输出不只有「模型原生」一条路**。

**响应事件有统一的存储/跳过机制。** `handle_event`（`utils/events.py`）在 Agent 层按 `agent.events_to_skip` 与 `agent.store_events` 决定是否 yield 与存储；`ModelResponseEvent` 的中立枚举让 provider 子类只需产出标准事件。

### 为什么 dict 走单独一路

dict 没有 model_json_schema —— 直接透传。

### 为什么用 model_json_schema()

pydantic 生成 Schema —— 标准接口。

### 为什么 dict 要透传

dict 已经是 schema 形态 —— 不用转换。

### 为什么两个解析函数分开

dict 与 pydantic 两路 —— 类型不同。

### 为什么要有回退模型

主力模型不支持时可以换模型再生成。

### 为什么用 model_json_schema

pydantic v2 的接口 —— 生成 schema。

### 为什么 fallback 也发事件

回退要可见 —— 可观测。

### 为什么两个 parse 函数分开写

目标类型不同 —— 分开。

### 为什么用日志而不是异常

结构化是尽力而为 —— 不阻断。

### 为什么先看 supports_native

能力最强 —— 先试原生。

### 为什么判断是 and 条件

三项都要满足 —— 缺一不可。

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

## 先讲个场景

### 场景一：能力探测 + 三路分支

get_response_format 按 output_schema 与模型能力位决定 response_format —— 原生、JSON Schema、JSON 对象三路。

### 场景二：日志说明走了哪条路

Setting Model.response_format to Agent.output_schema —— 原因写进日志。

### 场景三：解析分两路

输出是 dict 用 parse_response_dict_str，是 pydantic 用 parse_response_model_str —— 各自的结果类型。

### 场景四：失败只告警

解析失败 log warning —— 不改变响应内容。

### 场景五：三路选择

原生、JSON Schema、JSON 对象 —— 按能力选。

### 场景六：事件有九个

ModelResponseEvent 九值 —— 覆盖请求、压缩、工具与回退。

### 场景七：agent 有 1948 行的响应模块

_response.py 很长 —— 结构化、解析、事件都在里面。

### 场景八：三段式输出

模型给结果 → 解析成结构 → 事件流里可观察。

### 场景九：fallback 也会通知

fallback_model_activated 是一个事件 —— 回退了能知道。

### 场景十：一个 schema 三处用

请求里、解析里、校验里 —— 结构单一定义源。

### 场景十一：日志能回答为什么

每条日志说明走到哪条路 —— 可追溯。

### 场景十二：能力不支持就走 JSON 模式

最后兜底是 json_object —— 最通用。

### 场景十三：两个能力位决定分支

supports_native 与 supports_json_schema —— 两条路径。

## 数据结构长什么样

### ModelResponseEvent 九个值

tool_call_paused、tool_call_started、tool_call_completed、assistant_response、compression_started、compression_completed、model_request_started、model_request_completed、fallback_model_activated。

### ToolExecution 的 HITL 字段

requires_confirmation、confirmed、requires_user_input、answered、approval_type、approval_id。

### is_paused 属性

bool(requires_confirmation or requires_user_input or external_execution_required) —— 三个标记布尔化。

### output_schema 的两种形态

dict 与 pydantic 类 —— 决定走哪条解析路。

### ModelResponse

models/response.py（284 行）的中立响应对象 —— provider 无关。

### response_format 的三种取值

output_schema 本身、json_schema 包装、{"type": "json_object"} —— 三路。

### 为什么 output_schema 来自 run_context

它是本次运行的一部分 —— 上下文里。

### 为什么 use_json_mode 存在

JSON 模式 —— 一个开关。

### 为什么 structured_outputs 开关

原生结构化输出 —— 另一个开关。

### 为什么 ToolExecution 带 confirmed

确认了没有 —— HITL。

### 为什么带 answered

用户输入回答了没有 —— HITL。

### 为什么有 approval_id

审批记录 —— 标识。

### 为什么用模型能力位

supports_native_structured_outputs —— 能力探测位。

### 为什么有 supports_json_schema_outputs

另一种能力 —— JSON Schema。

### 为什么 resolve 在 get_response_format

响应格式是运行期决定的 —— 要解析。

### 为什么 ModelResponse 有 content_type

解析后的类型 —— dict 或类名。

### 为什么有 parse_tool_calls

工具调用解析是另一端 —— parse_tool_calls。

### 为什么 parse_response 是布尔

是否解析为 pydantic —— 开关。

### 为什么事件名这么具体

请求开始/结束、压缩开始/结束 —— 分得细。

### 为什么有 assistant_response 事件

助手回答本身也是一个事件 —— 流里可见。

### 为什么 compression_started/Completed 成对

压缩有开始有结束 —— 成对事件。

### 为什么 model_request_started/completed 成对

请求也有始有终 —— 成对。

### 为什么有 tool_call_paused

暂停事件 —— HITL。

### 为什么有 approval_type 字段

审批级别 —— 进 ToolExecution。

### 结构小结

output_schema 与能力位决定三路，ModelResponseEvent 九值，ToolExecution 带 HITL —— 结构与协议都在这。

### 为什么 response 带 content_type

解析后的类型 —— dict 还是类名。

### 为什么 ToolExecution 在模型响应里

工具执行与响应同源 —— 一起持久化。

### 为什么有 content 与 schema 两份

一份数据、一份形状 —— 两回事。

### 为什么 schema 由 pydantic 生成

声明式 —— model_json_schema。

### 为什么 dict 也能当 schema

json schema 就是 dict —— 直接给。

### 为什么把三路格式写清楚

response_format 的具体形状要能对照 —— 三路各一个。

### 为什么 content 是字符串

模型返回的是文本 —— 待解析。

### 为什么 ToolExecution 是类

要持久化、要判断暂停 —— 类有属性。

### 为什么事件枚举有九个

请求、压缩、工具、回退 —— 覆盖全流程。

### 结构的核心是一张判断表

三个布尔 × 一句 output_schema is not None —— 条件到格式的映射。

### 为什么格式用一个对象表达

response_format 是 dict —— 直接给请求。

### 为什么数据类在 models/response.py

响应模型与事件都属于模型层 —— 不是代理层。


### 为什么有三条 response_format 形态

一条给原生 schema、一条给 JSON Schema 包装、一条只给 json_object —— 三档能力各对应一种。

### 为什么 content_type 能被设置

解析后才知道类型 —— 所以是动态设。


### 为什么 content 可能与 schema 对不上

模型自由生成 —— 解析时才发现，失败了也保留原样。

### 为什么证据要多份

判断看的能力位、实际用的格式 —— 两份维度要一致。


### 为什么结构化输出要三重保障

能力判定、格式选择与解析告警 —— 每一步都可降级，最终仍有内容。


### 为什么还有解析模型这条路

模型自身未必输出合法结构 —— 由另一个模型专门解析可能更稳。


### 为什么解析只有一次机会

拿到就转，失败就告警。

## 一次操作里数据怎么变

### 一次 get_response_format

看 supports_native_structured_outputs → 原生还是包装，都不行就 json_object。

### 一次 model_should_return_structured_output

条件三项全真才为真 —— 否则走 JSON 模式。

### 一次 convert_response_to_structured_format

按 content 类型分派 —— dict 路径或 pydantic 路径。

### 一次 解析失败

log warning —— 内容不变。

### 一次 输出模型回退

generate_response_with_output_model —— 用输出模型再生成一次。

### 一次 handle_event

按 events_to_skip 与 store_events 决定 yield 与存储。

### 一次 走原生

直接返回 output_schema —— 模型原生支持。

### 一次 走 JSON Schema

包装成 {type: json_schema, json_schema: ...} —— 模型能读。

### 一次 走 JSON 模式

只给 {type: json_object} —— 最弱但最通用。

### 一次 dict 透传

output_schema 是 dict 就原样给 —— 包一层都不需要。

### 一次 parse_response 开关

agent.parse_response 为真才转 pydantic。

### 一次 content_type 的设置

dict 与 output_schema.__name__ —— 两个值。

### 一次 事件被产出来

provider 子类产出标准事件 —— 少做适配。

### 一次 事件被跳过

events_to_skip 命中就跳过 —— 不 yield。

### 一次 事件被存储

store_events 为真才存 —— 落库。

### 一次 日志输出

走分支时打日志 —— 可观测。

### 一次 解析成 BaseModel

parse_response_model_str 用 pydantic —— 实例化。

### 一次 解析成 dict

parse_response_dict_str —— 字符串转字典。

### 一次 响应被解析前

content 是字符串 —— 待解析。

### 一次 响应被解析后

content_type 有值 —— 解析完成。

### 一次 输出模型被调用

generate_response_with_output_model —— 再生成一次。

### 一次 解析模型被调用

parse_response_with_parser_model —— 单独解析。

### 一次 运行里的三项条件

supports_native + schema 非空 + (use_json_mode 或 structured_outputs)。

### 一次 解析失败的日志

warning —— 不改内容。

### 一次 从 content 到 BaseModel

parse_response_model_str(content, output_schema) —— 返回实例。

### 一次 从字符串到 dict

parse_response_dict_str —— 返回字典。

### 一次 内存里的事件

handle_event 决定 yield 与否 —— 流里。

### 一次 事件的存储

store_events —— 与 yield 分开控制。

### 一次 回退路径

fallback_model_activated —— 主力挂了。

### 一次 解析失败的返回

内容保持字符串 —— 不崩溃。

### 一次 structured_outputs 打开

use_json_mode 为真但 structured_outputs 为真 —— 仍走原生。

### 一次 use_json_mode 打开

structured_outputs 为假 —— 退 JSON 模式。

### 一次 output_schema 为空

不用结构化 —— 不解析。

### 一次 parse_response 为假

不转 pydantic —— 保留字符串。

### 一次 解析成功

content_type 设为类名 —— 调用方能识别。

### 一次 解析模型的选择

parse_response 为假就不转 —— 另一条路。

### 一次 请求里带 response_format

格式进了请求 —— 模型据此输出。

### 一次 结果被校验

pydantic 实例化即校验 —— 一次机会。

### 一次 JSON 模式下的解析

仍要人工解析 —— 没有 schema 约束。

## 边界与常见误解

- 不是所有模型都能原生结构化：不支持时退到 JSON Schema 或 JSON 模式。
- 不是解析失败会抛错：只 log warning，内容不变。
- 不是只有「模型原生」一条路：还有输出模型与解析模型回退。
- 不是响应事件由 provider 自己定义：用中立的 ModelResponseEvent。

- 不是模型都支持原生：不支持就退 JSON Schema 或 JSON 模式。
- 不是 output_schema 一定是类：也可能是 dict。
- 不是解析失败要抛：只告警。
- 不是只有一条结构化输出路：还有输出模型与解析模型。

- 不是所有模型都能给 JSON：json_object 是最后兜底。
- 不是事件都要存：store_events 控制。
- 不是每个事件都 yield：events_to_skip 控制。

- 不是解析失败会改 content：内容原样保留。

- 不是 content_type 一开始就有：解析后才设置。
- 不是 JSON Schema 路一定可用：要支持才走。
- 不是输出模型回退免费：多一次模型调用。

- 不是压缩事件人人都有：压缩触发才有。

- 不是 response_format 总是 schema 对象：也可能是 json_object。
- 不是支持 JSON Schema 就一定能原生：两条判断分开。
- 不是 content_type 永远有值：解析前为空。

- 不是回退一定成功：取决于 fallback_models 配没配。

- 不是 use_json_mode 打开就一定走 JSON：structured_outputs 为真仍走原生。
- 不是 schema 一定可生成：dict 也能透传。

- 不是有 schema 就会解析：parse_response 开关控制。
