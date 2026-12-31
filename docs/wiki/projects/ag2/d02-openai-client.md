---
project: ag2
feature: openai-client
title: OpenAI 客户端与映射层
page_type: feature
schema_version: 2
refs:
  - path: ag2/config/openai/openai_client.py
    symbols: [OpenAIClient, CreateOptions, _process_stream]
  - path: ag2/config/openai/mappers.py
    symbols: [convert_messages, tool_to_api, normalize_usage, response_proto_to_schema]
---

<figure class="wiki-viz" data-viz="ag2-d02-openai-client" data-kind="flow-chart" data-title="AG2 OpenAI 客户端与映射层：四线转换、严格模式与流式 index 归并"></figure>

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

### 为什么必填字段决定空值语义

model 是 Required —— 所以「未配置」用 None 而不是空字典。

### 为什么映射层是纯函数

隔离供应商差异 —— 可读、可测。

### 为什么四条线不合并

各自独立 —— 纯函数，互不依赖。

### 为什么 tool_to_api 要 raise

不支持就报错 —— 不部分支持。

### 为什么零 choices 还要建 ModelResponse

花了 token —— 要有回执。

### 为什么统计与内容分开

usage 归一与 choices 解析 —— 两回事。

### 为什么客户端薄映射层厚

供应商差异都在 mappers —— 客户端只转发。

### 为什么 helper 用 or omit

空值不传 —— 语义清晰。

### 为什么 strict 是递归改

嵌套 object 也要关 —— 递归。

### 为什么四条线都叫 mapper

它们是纯函数 —— 同一类。

### 为什么客户端不自己转消息

交给 serializer 与 mappers —— 分工。

## 怎么实现的

**`_strictify_schema` 是 OpenAI 严格模式适配的核心**："Recursively coerce a JSON Schema into OpenAI's strict subset." 它对 `type == "object"` 的节点 `setdefault("additionalProperties", False)`，再递归处理 `properties`——**严格模式要求每个 object 都显式关闭额外属性，这是供应商特定约束在映射层被吸收的典型例子**。

**`tool_to_api` 有一条「快失败」分支值得注意**：`if t.defer_loading:` 就 `raise UnsupportedToolError("function with defer_loading (use the Responses API)", "openai-completions")`。注释解释："Tool search / deferred loading is a Responses-API feature; the Chat Completions API has no way to load deferred tools. Fail fast instead of silently sending the tool eagerly (which would defeat defer_loading and give no error)."——**能力不对等时宁可报错，也不静默降级**。

**`_process_completion` 处理「零 choices」的边界**："A completion can arrive with no choices — a content filter answers that way. The turn still spent tokens and still has to come back as a response." 于是 `if completion.choices:` 才解析内容与工具调用，但**无论有无 choices 都构造 `ModelResponse` 并归一 usage**——**花了 token 就必须回一个响应**。

**`_process_stream` 按 index 累积工具调用。** 注释写明原因："Accumulate tool calls by index (streaming sends partial updates per index)"——流式下同一工具调用的 name 与 arguments 分片到达，必须按 `index` 归并而不是按到达顺序拼接。流式过程中通过 `context.send(ModelMessageChunk(...))` 逐个推增量，最终仍返回完整 `ModelResponse`。

**工具调用只接受函数工具**：`if not isinstance(call, ChatCompletionMessageFunctionToolCall): raise UnsupportedToolError(call.type, "openai-completions")`，注释 "ag2 sends function tools only, so there is nothing else to call back."——**内部只支持函数工具，其他类型直接失败而不是部分支持**。

### 为什么 collection 要用 or omit

response_schema 为空时不传 response_format —— omit 而非 None。

### 为什么 _process_stream 用 dict

按 index 累积 —— 一个映射。

### 为什么 ModelMessageChunk 逐个 send

增量推送 —— 中间态。

### 为什么最终还要 ModelResponse

流结束要给完整结果 —— 终态。

### 为什么 cache 字段要映射

供应商字段名不同 —— 归一。

### 为什么 _process_completion 分开处理

choices 有或无 —— 两条路。

### 为什么 usage 归一放最后

无论成败都记 —— 统计。

### 为什么 defer_loading 提示 Responses API

错误要可操作 —— 告诉怎么办。

### 为什么 _strictify_schema 要 setdefault

已有就尊重 —— 只补缺。

### 为什么 properties 要递归

嵌套结构 —— 递归。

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

## 先讲个场景

### 场景一：客户端只做三件事

拼请求、发请求、归一响应 —— 就这些。

### 场景二：四条映射线

convert_messages、tool_to_api、response_proto_to_schema、normalize_usage。

### 场景三：严格模式要显式关额外属性

_strictify_schema 对每个 object setdefault(additionalProperties, False)。

### 场景四：流式按 index 归并

name 与 arguments 分片到达 —— 按稳定键拼，不按到达顺序。

### 场景五：AsyncOpenAI 连接八件套

api_key、organization、project、base_url、timeout、max_retries、default_headers、http_client —— 原样交出去。

### 场景六：system 提示拼成一条

system_prompt 用换行 join —— 一条 role=system 消息。

### 场景七：结构化输出要 strict

response_format 里 strict=True —— 供应商要求。

### 场景八：零 choices 是内容过滤

不是异常 —— 仍要回执。

### 场景九：openai_client 272 行

客户端文件 —— 不长。

### 场景十：mappers 862 行

纯函数文件 —— 才是大头。

### 场景十一：十条映射线

mappers 里不止四条 —— 数量不少。

### 场景十二：只支持函数工具

ag2 sends function tools only —— 其它类型直接失败。

### 场景十三：模型参数可缺省

_create_options 有一个 model —— 必填。

### 场景十四：缓存统计要映射

cache_read_input_tokens / cache_creation_input_tokens。

### 场景十五：思考 token 也归一

thinking_tokens —— 一个字段。

### 场景十六：调用返回 ModelResponse

统一响应类型 —— 与供应商无关。

### 场景十七：错误带 api 名

UnsupportedToolError(tool, api) —— 两个参数。

## 数据结构长什么样

### CreateOptions

TypedDict(total=False)，只有 model 是 Required —— 生成参数全是可选项。

### 四个映射函数

convert_messages 三参、tool_to_api 一参、response_proto_to_schema 一参、normalize_usage 一参。

### ModelResponse 与 ModelMessageChunk

完整响应与流式增量两种 —— 一个终态一个中间。

### UnsupportedToolError

带 (tool, api) 两参 —— 说清是谁不支持。

### 为什么 CreateOptions 用 total=False

只有 model 必填 —— 其余可选。

### 为什么 model 是 Required

空选项集不存在 —— 必填。

### 为什么 response_format 走 or omit

没 schema 就不传 —— 留空。

### 为什么 convert_messages 接三参

prompt、messages、serializer —— 三个输入。

### 为什么 tool_to_api 只接 ToolSchema

类型分派 —— 不是 dict。

### 为什么 response_proto_to_schema 要 name

json_schema 需要名字 —— 一个字段。

### 为什么 normalize_usage 有缓存字段

cache_read / cache_creation —— 两个。

### 为什么有 thinking_tokens

推理用量 —— 一个字段。

### 为什么有 __init__ 的连接参数

八个连接参数 —— 原样透传。

### 为什么客户端持 _client

私有 SDK 实例 —— 一个字段。

### 为什么客户端持有 serializer

convert_messages 要它 —— 一个参数。

### 为什么 CreateOptions 列了二十来个字段

温度、max_tokens、tool_choice、parallel_tool_calls、metadata 等。

### 为什么有 prompt_cache_key

缓存键 —— 一个字段。

### 为什么有 service_tier

服务档位 —— 一个字段。

### 为什么有 verbosity 与 reasoning_effort

推理参数 —— 两个。

### 为什么有 extra_body

透传额外字段 —— 逃生口。

### 结构小结

CreateOptions 必填 model、四条纯函数、ModelResponse 与 ModelMessageChunk 两种形态、UnsupportedToolError —— 映射层的结构。

### 为什么消息映射要 serializer

消息与供应商格式不同 —— 借它转。

### 为什么 ToolResultEvent 也要映射

工具结果也是消息 —— 一类。

### 为什么 TextInput 也是消息

用户输入 —— 也要转。

### 为什么 response_format 里带 name

json_schema 要标识 —— 一个字段。

### 为什么 schema 要 strict True

严格模式 —— 供应商要求。

### 为什么 serializer 是参数不是属性

调用期给 —— 可换。

### 为什么 tool_to_api 按 isinstance 分派

类型决定转换 —— 分支。

### 为什么 normalize_usage 收 CompletionUsage

供应商自己的对象 —— 入参。

### 为什么 response_proto_to_schema 收 ResponseProto

内部类型 —— 入参。

### 为什么 convert_messages 收 system_prompt

系统提示是字符串列表 —— join。

### 为什么模型响应先归一再返回

调用方看到一种类型 —— 统一。

### 为什么 ToolSchema 是基类

FunctionToolSchema 继承 —— 类型分派靠它。

### 为什么 strict 要落在 json_schema 里

response_format 的嵌套字段 —— 一个层级。

### 为什么 name 与 strict 并列

同级的三个键 —— schema、name、strict。

### 为什么 ConvertOptions 有 metadata

键值对 —— 一个字段。

### 为什么有 max_tokens 无上限约定

由调用方给 —— 一个字段。

### 为什么有 tool_choice

选哪个工具 —— 一个字段。

### 为什么有 parallel_tool_calls

是否并行 —— 一个开关。


### 为什么 options 里是 Required[ChatModel | str]

模型既可是枚举也可字符串 —— 一个联合类型。


### 为什么 convert_messages 要逐事件分派

不同事件类型对应不同角色 —— 分派。


### 为什么 Client 要持住 options

调用时展开 —— 一个字段。

## 一次操作里数据怎么变

### 一次 一次同步调用

convert_messages → tool_to_api → response_proto_to_schema → create → 归一。

### 一次 一次流式调用

chunk 逐个 context.send，按 index 累积，最终仍返回完整 ModelResponse。

### 一次 一次零 choices

filter 说没内容 —— 仍构造 ModelResponse 并归 usage。

### 一次 一次 defer_loading 工具

tool_to_api 直接抛 —— 让调用方改用 Responses API。

### 一次 一次拼系统消息

system_prompt → role=system —— 第一条。

### 一次 一次消息逐事件转

ModelResponse / ToolResultEvent / TextInput —— 各映射。

### 一次 一次工具转 API

FunctionToolSchema → {type: function} —— 一个对象。

### 一次 一次 schema 转 strict

_strictify_schema 递归 —— 关额外属性。

### 一次 一次 create 调用

await self._client.chat.completions.create(...) —— 发出。

### 一次 一次 usage 归一

CompletionUsage → Usage —— 记账。

### 一次 一次工具调用被判类型

ChatCompletionMessageFunctionToolCall —— 只认函数。

### 一次 一次 derive model 校验

_create_options 为 None 才报错 —— 有就继续。

### 一次 一次工具数组

[tool_to_api(t) for t in tools] —— 列表推导。

### 一次 一次 response_schema 可空

没给就 omit —— 不留 None。

### 一次 一次工具名判别

ChatCompletionMessageFunctionToolCall —— 不是就抛。

### 一次 一次索引累积

按 index 归 —— 分片合并。

### 一次 一次增量推送

ModelMessageChunk —— 每个片段。

### 一次 一次流结束

完整 ModelResponse —— 收尾。

### 一次 一次 choices 为空

跳过解析 —— 只归一 usage。

### 一次 一次 choices 非空

解析内容与工具调用 —— 正常路。

### 一次 一次流式开始

首个 chunk 到来 —— 推增量。

### 一次 一次流式结束

完整 ModelResponse —— 收尾。

### 一次 一次工具调用分片

name 先到 arguments 后到 —— 合并。

### 一次 一次严格化

additionalProperties 关掉 —— 每个 object。

### 一次 一次 defer_loading 拒绝

在转 API 前就抛 —— 入口说清。

### 一次 一次调用前检查

_create_options 为 None 就 ValueError —— 入口校验。

### 一次 一次 create 的 kwargs

_create_options 展开 + response_format/messages/tools。

### 一次 一次流式工具增量

按 index 拼 name 与 arguments —— 累积。

### 一次 一次内容过滤

零 choices —— 仍归一 usage。

### 一次 一次异常传播

UnsupportedToolError 向上抛 —— 调用方接。

### 一次 一次消息角色

system / user / tool —— 各归其位。

### 一次 一次工具转换后的形态

{type: function, function: {name, description, parameters}} —— 三层。

### 一次 一次消息角色映射

TextInput → user，ModelResponse → assistant。

### 一次 一次工具结果映射

ToolResultEvent → role=tool —— 带 tool_call_id。

### 一次 一次严格化后的对象

每个 object 都带 additionalProperties False。

### 一次 一次流式增量推送

content 片段与工具片段分别推。

### 一次 一次响应归一

completion → ModelResponse —— 一个转换。


### 一次 一次配置缺失

_create_options 为 None 时在入口就 ValueError。


### 一次 一次结果被调用方拿到

ModelResponse 是最终交付物。

## 边界与常见误解

- 不是 CreateOptions 可以为空：model 必填，空选项集不存在。
- 不是只有 choice 才有响应：零 choices 也返回，花了 token 就要有回执。
- 不是流式按到达顺序拼：必须按 index。
- 不是任何工具类型都能映射：只认 FunctionToolSchema。
- 不是 defer_loading 可以静默降级：直接抛 UnsupportedToolError。

- 不是空字典等于没配置：None 才表示没配。
- 不是所有 JSON Schema 都合法：要转成 strict 子集。
- 不是流式 chunk 直接拼：要按 index 归并。

- 不是 defer_loading 能发给 Chat Completions：必须换 Responses API。

- 不是客户端能猜 model：_create_options 必须带。
- 不是 extra_body 一定合法：是逃生口不是保证。

- 不是所有 chunk 都能直接拼 text：工具调用要按 index。

- 不是 model 可省略：它是 Required。
- 不是映射出错会回退：直接抛加明确提示。
- 不是流式只有 text chunk：工具调用也有分片。

- 不是所有 response_schema 都能转：要 strict。
- 不是 thinking_tokens 必存在：供应商可能不给。

- 不是 chat 接口支持所有 feature：defer_loading 要 Responses API。
- 不是 strict 模式适用于所有 schema：要递归满足子集约束。
- 不是空 prompt 要单独发：system 为空就不发？注释未写，保守按空串处理。

- 不是所有缓存字段都有：有的供应商不返回。
- 不是工具结果能直接给 API：要经 convert_messages。

- 不是拼接即完成：分片合完之后才成完整调用。
- 不是所有 errors 都能被调用方读懂：要带 api 名。

- 不是 thinking 字段必有：无则省略。
