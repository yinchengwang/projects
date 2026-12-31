---
project: agno
feature: model-adapter
title: 模型适配与重试层
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/models/base.py
    symbols: [Model, response, _is_retryable_error, _format_tools, _invoke_with_retry]
  - path: libs/agno/agno/models/response.py
    symbols: [ModelResponse, ToolExecution]
---

<figure class="wiki-viz" data-viz="agno-b01-model-adapter" data-kind="flow-chart" data-title="Agno 模型适配与重试层：Model 基类、工具循环与错误分类"></figure>

## 一句话职责

`Model` 抽象基类把各 provider 的请求/响应差异收敛到 `invoke` / `invoke_stream` / `response` 四个口，并在其上运行工具调用循环、缓存与重试。

## 机制是什么

**Agno 的模型层是「抽象基类 + provider 子类」结构。** `models/base.py`（3320 行）定义 `Model(ABC)`：字段含 `id`、`name`、`provider`、`model_type`（`ModelType.MODEL` / `OUTPUT_MODEL` / `PARSER_MODEL`）、`supports_native_structured_outputs`、`supports_json_schema_outputs`、`cache_response`、`retries`、`delay_between_retries`、`exponential_backoff`、`retry_with_guidance`。子类（如 `models/openai/chat.py`）实现 `invoke` / `ainvoke` / `invoke_stream` / `ainvoke_stream` / `parse_tool_calls` / `_format_function`。

**`response()` 不是单次请求，而是「一轮工具调用循环」。** 它构建 `_tool_dicts = self._format_tools(tools)` 与 `_functions = {tool.name: tool for tool in tools if isinstance(tool, Function)}`，然后进入 `while True`：压缩工具结果 → `invoke` → 解析 tool calls → 执行函数 → 把结果格式化回 messages → 决定是否继续循环。

**`ModelResponse` 是中立的响应对象。** `models/response.py`（222 行）定义 `ModelResponseEvent`（`tool_call_started` / `tool_call_completed` / `tool_call_paused`）与 `ToolExecution`，把不同 provider 的 tool call 表达成统一结构；`merge_tool_executions` 负责合并执行记录。

### 为什么把工具循环放模型层

多轮 tool use 收敛进模型层 —— Agent 主循环只需一次 call_model_with_fallback。

### 为什么需要中立响应

上层不该认识 provider 的 tool call 格式 —— 要归一。

### 为什么有 guidance 消息

重试时告诉模型怎么修 —— 不只是重发。

### 为什么工具排序跨 provider 有效

Anthropic、OpenAI、Gemini 都要求稳定前缀 —— 一处排序三处受益。

### 为什么先 classify 再判断

错误类别不同 —— 分类后才知道能不能重试。

### 为什么错误分类放模型层

错误来自 provider —— 模型层最清楚。

### 为什么工具定义要排序

缓存前缀稳定 —— 直接关系到成本。

### 为什么缓存要带 tools

工具列表变了响应会不同 —— key 必须包含。

### 为什么工具循环放这里

多轮调用不污染 Agent —— 收敛在模型层。

### 为什么错误分类是表

状态码与模式都是固定表 —— 一眼能看。

### 为什么重试对 5xx 开放

服务端临时故障 —— 重试有价值。


### 为什么要在模型层做错误分类

各 provider 的错误码与措辞不同 —— 统一成可重试 / 不可重试两类。

### 为什么 guidance 重试只有一次路径

给模型一条修错提示就够 —— 再多就成无限循环了。


### 为什么工具循环要显式 break 条件

没有明确的退出条件，工具调用会无限循环 —— 三类 HITL 与 stop 都在守门。


### 为什么重试与模型调用分离

重试是策略，调用是执行 —— 两者分开好测。

## 怎么实现的

**工具列表排序以命中 prompt cache。** `_format_tools` 把 `Function` 转成 `{"type": "function", "function": ...}`，dict 直接当内置工具透传；然后 `_tool_dicts.sort(key=self._tool_name)`。注释原文：「Deterministic ordering so prompt caching gets consistent cache hits. Applies across providers — Anthropic, OpenAI, and Gemini prompt/context caching all require stable request prefixes.」**这是把「排序」从细节提升为跨 provider 的一致性纪律**。

**重试分两类。** `_invoke_with_retry` 捕获 `ModelProviderError`：先 `ModelProviderError.classify(e)` 分类，再 `_is_retryable_error` 判断——`ContextWindowExceededError` 直接不可重试；`error.status_code in NON_RETRYABLE_STATUS_CODES`（400/401/403/404/413/422）不可重试；错误消息含 `CONTEXT_WINDOW_PATTERNS` 也不可重试（纵深防御）；429 与 5xx 可重试。`RetryableModelProviderError` 则走「追加 guidance message 后重试一次」的路径，计数到 `retry_with_guidance_limit` 后抛 `ModelProviderError`。

**工具循环的退出条件写得极细。** 每轮结束后检查：`stop_after_tool_call` → break；`after_tool_results` 回调（注释「failure to checkpoint must not kill a working run」，异常只 log）；`requires_confirmation` / `external_execution_required` / `requires_user_input` → break（HITL）；`run_response.requirements` 有未解决项 → break。若 `tool_call_paused` 事件出现，会把 `RunRequirement(tool_execution=...)` 追加到 run_response。

**缓存按 key 命中。** `cache_response=True` 时用 `_get_model_cache_key(messages, stream, response_format, tools)` 生成 key，命中则 `_model_response_from_cache` 直接返回。

### 为什么确定性排序重要

Anthropic、OpenAI 与 Gemini 的 prompt cache 都要求稳定前缀 —— 排序是前提。

### 为什么用 _is_retryable_error 单独判断

错误分类是独立策略 —— 好测试。

### 为什么用 NON_RETRYABLE_STATUS_CODES 集合

状态码表 —— 加码就改集合。

### 为什么用 patterns 做纵深防御

状态码之外再看消息文本 —— 两层。

### 为什么缓存 key 带 tools

工具变了响应就不同 —— key 必须包含。

### 为什么用 set 查状态码

O(1) 判定 —— 集合。

### 为什么用正则配消息

CONTEXT_WINDOW_PATTERNS 覆盖不同措辞的报错。

### 为什么 BASE 里两个工具表

一份给协议、一份给执行 —— 两种用途。

### 为什么用异常类判断类型

ModelProviderError 的子类携带分类信息。

### 为什么 guidance 计数到 limit 抛错

避免无限重试 —— 有上限。

### 为什么用消息模式匹配

有些错误状态码一样但消息不同 —— 再判一层。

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

## 先讲个场景

### 场景一：抽象基类加 provider 子类

Model(ABC) 定义统一接口，子类实现 invoke / ainvoke / invoke_stream / ainvoke_stream —— 各 provider 只关心自己的请求格式。

### 场景二：response 是一轮工具循环

不是单次请求 —— while True 里压缩、invoke、解析、执行、格式化、再决定是否继续。

### 场景三：工具顺序要稳定

_tool_dicts.sort(key=self._tool_name) —— 注释说这是为了跨 provider 一致的缓存命中。

### 场景四：错误要分类重试

429 与 5xx 可重试，400/401/403/404/413/422 与 context overflow 不可重试。

### 场景五：四个口

invoke / invoke_stream / response / aresponse —— 差异收敛到这。

### 场景六：HITL 三类 break

requires_confirmation、external_execution_required、requires_user_input —— 协议字段。

### 场景七：模型层 3320 行

models/base.py 很长 —— 接口、循环、缓存、重试都在。

### 场景八：Agent 只需要调一次

call_model_with_fallback 是 Agent 侧的入口 —— 多轮循环在里面。

### 场景九：缓存按 key 命中

cache_response=True 时算 key —— 命中就返回缓存响应。

### 场景十：重试有上限

retries 决定总次数 —— 指数退避决定间隔。

### 场景十一：多轮工具之后收尾

工具执行完，下一轮模型拿到结果 —— 最后没有 tool call 就返回。

### 场景十二：429 重试

限流是 429 —— 可重试，按 backoff 等。

## 数据结构长什么样

### Model 的字段

id、name、provider、model_type（ModelType.MODEL / OUTPUT_MODEL / PARSER_MODEL）。

### 支持性开关

supports_native_structured_outputs、supports_json_schema_outputs、cache_response。

### 重试参数

retries、delay_between_retries、exponential_backoff、retry_with_guidance。

### ModelResponse 与 ToolExecution

models/response.py（222 行）定义 ModelResponseEvent（tool_call_started / tool_call_completed / tool_call_paused）与 ToolExecution。

### _tool_dicts 与 _functions

_tool_dicts = self._format_tools(tools)；_functions = {tool.name: tool for tool in tools if isinstance(tool, Function)}。

### merge_tool_executions

负责合并执行记录 —— 多个工具调用并起来。

### 为什么 Model 是 ABC

provider 必须实现 invoke 等 —— 类层次替代鸭子类型。

### 为什么有 model_type 三种

模型、输出模型与解析模型 —— 三种用途。

### 为什么 supports_* 两个布尔

原生结构化输出与 json schema 输出 —— 两种能力。

### 为什么 retry_with_guidance 单独

带 guidance 的重试是另一条路。

### 为什么有 cache_response 开关

不是所有场景都缓存 —— 显式打开。

### 为什么 ToolExecution 单列

一次工具调用的执行记录 —— 有独立类型。

### 为什么有 provider 字段

区分 OpenAIChat、Anthropic 等 —— 统一类型上的一个字符串。

### 为什么有 retries 与 delay

一次失败后等多久再试 —— 两个参数。

### 为什么 exponential_backoff 单独

退避是否指数化 —— 一个开关。

### 为什么 _functions 是 map

按名字找函数 —— 字典。

### 为什么 ModelResponseEvent 三值

tool_call_started / completed / paused —— 工具调用生命周期。

### 为什么 merge_tool_executions 存在

并发工具调用要合并 —— 一个 helper。

### 为什么响应可以中立

ModelResponse 不带 provider 细节 —— 上层只处理统一结构。

### 为什么有 pause 事件

工具调用可能被暂停等确认 —— 三态之一。

### 为什么 ToolExecution 带状态

执行记录需要知道进度 —— 字段。

### 为什么用 dict 传 tools

协议需要的形状 —— 近似 JSON Schema。

### 为什么 _format_function 单独

每个子类实现自己的格式化 —— 差异留在子类。

### 为什么 provider 抽象出 ABC

不是每个调用方都该知道细节 —— 基类定契约。

### 结构小结

Model 字段装能力与重试参数，工具循环靠 _tool_dicts 与 _functions 两份表 —— 外加 ModelResponse 与 ToolExecution。

### 为什么有 guidance 计数器

带 guidance 的重试要单独计数 —— retry_with_guidance_limit。

### 为什么 _tool_dicts 是列表

协议按列表传 —— 顺序有意义。

### 为什么 _functions 只放 Function

dict 透传的那种不走执行 —— 只 Function 能调用。

### 为什么有 cache key 函数

输入有四个 —— 单独一个函数组装。

### 为什么 ModelResponse 也要 event

事件流里有它 —— 统一。

### 为什么用 dict 而不是类存 tool 字典

协议要的就是 dict —— 直接给。

### 为什么 ToolExecution 是独立对象

执行记录要合并、要追踪 —— 不能只是字符串。

### 为什么 Model 字段这么多

能力、重试、缓存、类型 —— 都在基类。

### 为什么 _format_tools 返回列表

按顺序 —— 排序后有确定顺序。

### 结构收尾

Model 的字段装能力与重试参数，工具循环靠两份工具表 —— 外加中立的 ModelResponse 与 ToolExecution。

### 为什么用 dataclass 装响应

响应是个数据篮子 —— 字段多。

## 一次操作里数据怎么变

### 一次 _format_tools

Function 转成 {"type": "function", "function": ...}，dict 直接当内置工具透传，然后按 _tool_name 排序。

### 一次 _invoke_with_retry

捕获 ModelProviderError → classify → _is_retryable_error —— 可重试才重试。

### 一次 RetryableModelProviderError

走「追加 guidance message 后重试一次」—— 计数到 retry_with_guidance_limit 后抛。

### 一次 缓存命中

_get_model_cache_key(messages, stream, response_format, tools) → _model_response_from_cache 直接返回。

### 一次 工具循环的 break

stop_after_tool_call；三类 HITL；run_response.requirements 未解决 —— 各自 break。

### 一次 压缩工具结果

每轮开头先压缩 —— 上下文太长要收缩。

### 一次 解析 tool calls

parse_tool_calls 交给子类 —— 各 provider 格式不同。

### 一次 执行函数

_functions 按名字找 —— 执行完格式化回 messages。

### 一次 决定继续还是 break

stop_after_tool_call 与要求未解决都会结束循环。

### 一次 合并工具执行

merge_tool_executions 把并发的执行并起来。

### 一次 guidance 重试

计数器到 retry_with_guidance_limit 后抛异常。

### 一次 进入 while True

每轮：压缩 → invoke → 解析 → 执行 → 格式化。

### 一次 after_tool_results 的回调

per tool batch, after tool result messages are appended and before the next model call。

### 一次 回调异常被吞

注释：Failure to checkpoint must not kill a working run —— 只记录。

### 一次 要求未解决就停

run_response.requirements 有未解决项 —— break。

### 一次 缓存 key 的输入

messages、stream、response_format、tools —— 四个。

### 一次 状态码检查

error.status_code in NON_RETRYABLE_STATUS_CODES —— 集合判定。

### 一次 工具结果进消息

执行完格式化回 messages —— 下一轮模型能读到。

### 一次 模型返回无 tool call

没有调用就没有下一轮 —— 循环结束。

### 一次 tool_call_paused

追加 RunRequirement —— 等待外部确认。

### 一次 重试前等待

delay_between_retries 与指数退避 —— 决定等多久。

### 一次 多工具并发

merge_tool_executions 把它们并起来。

### 一次 cache_response 命中

返回缓存的 ModelResponse —— 不打模型。

### 一次 一轮结束的判断

没有 tool call 或命中 break 条件 —— 循环结束。

### 一次 工具结果格式化

把结果转回消息 —— 模型下一轮要看。

### 一次 guidance 消息追加

在 messages 后加一条 —— 再试一次。

### 一次 压缩触发

工具结果太长 —— 循环开头压缩。

### 一次 流式调用

invoke_stream 逐块返回 —— 流式路径。

### 一次 工具执行记录合并

merge_tool_executions 把同轮结果并在一起。

### 一次 收到 5xx

可重试 —— 等一会再 invoke。

### 一次 收到 401

不可重试 —— 直接抛，省时间。

### 一次 context overflow

ContextWindowExceededError —— 立即失败。

### 一次 事件流

tool_call_started / completed / paused —— 三种事件。

### 一次 回调成功后继续

after_tool_results 正常返回 —— 进入下一轮模型调用。

## 边界与常见误解

- 不是重试所有错误：400/401/403/404/413/422 与 context overflow 不可重试。
- 不是工具定义顺序随意：排序为了 prompt cache 命中率。
- 不是回调失败要中断：Failure to checkpoint must not kill a working run —— 只记日志。
- 不是 tool_call_paused 会被忽略：会追加 RunRequirement(tool_execution=...)。

- 不是所有 provider 都支持 json schema：看 supports_json_schema_outputs。
- 不是工具都是 Function：dict 直接透传。
- 不是 response 一次就返回：可能进多轮工具循环。
- 不是 tool call 总是同步：有 invoke_stream 与 aresponse。

- 不是所有错误都给 guidance：只有 RetryableModelProviderError 才走。
- 不是重试计数无限：retry_with_guidance_limit 封顶。
- 不是缓存一定命中：key 要看四个输入。

- 不是排序可以省：排序是缓存命中的前提。

- 不是第一次调用就返回：可能多轮。
- 不是每个错误都值得重试：状态码决定。
- 不是回调有问题就失败：日志后继续。

- 不是缓存 key 只看 messages：还看 stream、response_format 与 tools。
- 不是 guidance 重试无限：有 limit。
- 不是每轮都压缩：只在需要时。

- 不是所有方法都在基类实现：子类要实现 invoke。

- 不是工具循环一定结束：没有 tool call 才自然结束。
- 不是每个 provider 报错格式一样：classify 负责归一。

- 不是所有 provider 报错格式相同：先 classify 再判断。
- 不是 guidance 重试可以无限：有 limit。
- 不是重试能救一切：context overflow 直接失败。
