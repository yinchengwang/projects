---
project: agno
feature: reasoning
title: 原生推理编排
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/reasoning/manager.py
    symbols: [ReasoningManager, ReasoningConfig, ReasoningEvent, ReasoningResult]
  - path: libs/agno/agno/agent/_response.py
    symbols: [handle_reasoning]
---

<figure class="wiki-viz" data-viz="agno-a02-reasoning" data-kind="flow-chart" data-title="Agno 原生推理编排：ReasoningManager、类型识别与层中立事件"></figure>

## 一句话职责

`ReasoningManager` 把各 provider 的原生推理能力归一为层中立事件，让 Agent 主循环无需关心DeepSeek-R1 / o1 / Claude thinking 的差异。

## 机制是什么

**推理在 Agno 里是「可选的前置阶段」，不是模型调用的替代品。** 当 `agent.reasoning_model is not None` 时，`handle_reasoning` 才生效；它调用 `reason(...)` 得到生成器，然后 `deque(reasoning_generator, maxlen=0)`——**消费但不向主循环 yield 事件**（流式版本 `handle_reasoning_stream` 才 `yield from`）。

**核心抽象是 `ReasoningManager`（`reasoning/manager.py`，1054 行）。** 它接收一个 `ReasoningConfig`（含 `reasoning_model`、`reasoning_agent`、`telemetry`、`debug_mode`、`run_context`、`run_metrics`）并在构造时只保存 config 与几个缓存字段（`_reasoning_agent`、`_model_type`、`_model_type_key`）。

**`ReasoningEvent` 是层中立的事件载体。** 注释写明它「can be converted to Agent or Team specific events」，让 manager「emit events without knowing about the specific event types used by Agent or Team」。字段包括 `event_type`（`ReasoningEventType` 枚举：started / content_delta / step / completed / error）、`reasoning_content`、`reasoning_step`、`reasoning_steps`、`error`、`message`、`reasoning_messages`。**这是一次典型的「用中间表示解耦生产者和消费者」**。

**`ReasoningResult` 是同步接口的返回值。** 字段 `message` / `steps` / `reasoning_messages` / `success` / `error`——把「推理是否成功」显式编码进返回值而非靠异常。

### 为什么用中间事件

manager 不认识 Agent/Team 的事件类型 —— 生产者与消费者被解耦。

### 为什么 manager 不认识事件类型

它只发层中立事件 —— 转成什么由消费端定。

### 为什么用枚举表示事件类型

五种类别 —— 枚举让消费者能穷尽分派。

### 为什么把模型类型检测拿出来

检测 costly 且与推理无关 —— 单独缓存。

### 为什么用 to_thread 走 worker

事件循环不能阻塞 —— 跑在别的线程。

### 为什么模型类型要分十个

每个 provider 的原生接口不同 —— 分派不同模块。

### 为什么用 ReasoningConfig 一站装齐

构造参数多 —— 一个配置对象。

### 为什么推理是可选择的前置

有些模型自己会思考 —— 不需要额外阶段。

### 为什么事件要层中立

Agent 与 Team 的事件类型不同 —— 中间表示统一。

### 为什么推理可以不吃事件

同步路径只关心结果 —— 过程丢给 output。

### 为什么消费端才做类型转换

中间表示与本框架无关 —— 各端自己译。

### 为什么推理阶段单独存在

模型自己会思考，但框架还需要拿到过程——于是把推理做成可插拔前置阶段。

## 怎么实现的

**模型类型识别做了按实例 memo。** `_detect_model_type` 的注释说检测「can hit the provider API, and it runs on every reasoning entry point」，所以按 `(model.__class__.__name__, model.id)` 做 cache_key，`_model_type_key` 命中就直接返回。异步版 `_adetect_model_type` 用 `asyncio.to_thread(self._detect_model_type_uncached, model)` 把同步探测放进 worker 线程，注释写明「would block the event loop for the length of the request」。

**检测顺序有讲究。** `_detect_model_type_uncached` 依次判断 deepseek → anthropic → **openrouter → moonshot → openai** → groq → ollama → ai_foundry → gemini → vertexai。代码注释解释：OpenRouter 与 Moonshot 是 `OpenAILike` 子类，**必须排在 OpenAI 检测器之前**，否则会被误判为 openai。这是「更具体的类型先匹配」的经典纪律。

**推理执行按类型分派。** `get_native_reasoning` 拿到 model_type 后，动态 import 对应模块（`agno.reasoning.deepseek` / `anthropic` / `openai` / `groq` / `ollama` / `gemini` 等）调用各自的 `get_*_reasoning(reasoning_agent, messages, run_metrics=...)`。若不是原生推理模型返回 `ReasoningResult(success=False, error="Not a native reasoning model")`。

**事件到 Agent 事件的转换在消费端。** `handle_reasoning_event`（`agent/_response.py` 第 168 行）把 `ReasoningEventType.started` 转成 `create_reasoning_started_event`，`content_delta` 转成 `create_reasoning_content_delta_event`，`step` 先 `update_run_output_with_reasoning` 再用 `format_reasoning_step_content` 拼接 `

### 为什么 to_thread 能省阻塞

同步探测可能要发 HTTP 请求 —— 放进 worker 线程后 await 不占用事件循环。

### 为什么动态 import 反而划算

只有真正用到的 provider 才加载 —— 依赖不总装齐。

## 关键取舍

**源码事实：** `reasoning/manager.py`（1054 行）`ReasoningEvent` 注释原文「allows the ReasoningManager to emit events without knowing about the specific event types used by Agent or Team」；`_detect_model_type` 注释原文「Detection can hit the provider API, and it runs on every reasoning entry point, so the result is memoized per model for the life of this manager」；`_detect_model_type_uncached` 注释「OpenRouter and Moonshot are OpenAILike subclasses, so they must be checked before the OpenAI detector」。`agent/_response.py` 第 75 行 `handle_reasoning` 用 `deque(reasoning_generator, maxlen=0)` 消费生成器。

**架构推论：** 「中间事件 + 转换层」让一套推理逻辑同时服务 Agent 与 Team——**解耦生产者与消费者**。

**架构推论：** 「检测 memo + 异步 to_thread」把昂贵的 provider 探测压缩到每实例一次且不阻塞事件循环。

**架构推论：** 「更具体类型先匹配」是继承体系下类型识别的通用纪律。

**架构推论：** 「同步用 deque 消费、流式才 yield」让推理在非流式路径上不污染主循环的事件序列。

**而有一处主核明显更强：** Agno 的模型类型检测缓存只在单个 manager 实例生命周期内有效，没有跨实例的持久化目录；主核的 catalog 是全局、持久化、可被 `EXPLAIN` 查询的「类型/能力单一定义源」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/reasoning/manager.py` | `ReasoningManager` | 推理编排管理器 |
| `libs/agno/agno/reasoning/manager.py` | `ReasoningConfig` | 推理配置载体 |
| `libs/agno/agno/reasoning/manager.py` | `ReasoningEvent` | 层中立的推理事件 |
| `libs/agno/agno/reasoning/manager.py` | `ReasoningResult` | 同步推理结果 |
| `libs/agno/agno/reasoning/manager.py` | `_detect_model_type` / `_adetect_model_type` | 模型类型识别（带缓存） |
| `libs/agno/agno/reasoning/manager.py` | `get_native_reasoning` / `areason` | 按类型分派推理 |
| `libs/agno/agno/agent/_response.py` | `handle_reasoning` / `handle_reasoning_event` | 消费与事件转换 |

## 参考

- [Agno 源码：reasoning/manager.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/reasoning/manager.py)
- [Agno 推理示例](https://docs.agno.com/reasoning/overview)
- [DeepSeek-R1 论文（arXiv:2501.12948）](https://arxiv.org/abs/2501.12948)

## 与主核 / AI 的关系

推理编排与主核 `engine/db/` 的 `spi/` 适配层在「**用中间表示隔离上层与下层**」这个问题上同构。

**中间事件 ≈ 执行算子接口。** `ReasoningEvent` 让 manager 不依赖 Agent/Team 的事件类型；主核 `spi/` 让 `query/` 不依赖具体存储引擎。**两者都是「上游只认抽象、下游只认契约」**。

**类型检测缓存 ≈ catalog 缓存。** `_detect_model_type` 按 `(class, id)` memo 检测结果；主核 `catalog/` 缓存 schema 与 root_page，避免每次 SQL 都查磁盘。**差距在于**：Agno 的缓存是实例内、进程内；主核的 catalog 是持久化、全局一致、可查询。

**更具体类型先匹配 ≈ 模态分派顺序。** `openrouter`/`moonshot` 必须先于 `openai` 判断，对应主核 `modalities/` 分层里「特化模态先于通用模态处理」的纪律。

**而有一处主核明显更强：** 主核有 `pg_proc` / `catalog` 这样的全局注册表，能回答「系统认识哪些类型、哪个处理器负责」；Agno 的检测规则硬编码在 `_detect_model_type_uncached` 的 if 链里，新增 provider 必须改代码。

**对 agent 工程的五条启示。** 其一，**跨 provider 能力用中间事件归一**，别让上层认识每个厂商的格式。其二，**能力检测要缓存**，探测可能要打网络。其三，**异步路径别在事件循环里做同步探测**，用 `to_thread`。其四，**继承体系下更具体的实现先匹配**，否则子类被父类吞掉。其五，**推理事件与业务事件分层**，消费者按需转换。

## 先讲个场景

### 场景一：推理是可选的上前置阶段

agent.reasoning_model is not None 时 handle_reasoning 才生效 —— 它不是模型调用的替代品。

### 场景二：同步消费、流式 yield

同步路径用 deque(reasoning_generator, maxlen=0) 消费 —— 流式路径才 yield from。

### 场景三：层中立事件

ReasoningEvent 注释：allows the ReasoningManager to emit events without knowing about the specific event types used by Agent or Team。

### 场景四：能力探测可能打网络

_detect_model_type 注释：Detection can hit the provider API —— 所以按模型 memo。

### 场景五：两个入口

handle_reasoning 与 handle_reasoning_stream —— 一个同步一个流式。

### 场景六：结果显式编码

success 与 error 在返回值里 —— 失败不靠异常判断。

### 场景七：流式才吐出事件

handle_reasoning_stream 用 yield from —— 事件流走这条路。

### 场景八：ReasoningManager 不是模型

它是编排者 —— 把推理事件翻译给主循环。

### 场景九：检测会打网络

第一次探测可能请求 provider —— 所以 memo。

### 场景十：一场推理的进与出

进的是 messages 与 reasoning_agent —— 出的是 ReasoningResult 或事件流。

### 场景十一：为什么要有层中立事件

Agent 与 Team 消费事件的方式不同 —— 统一中间表示。

### 场景十二：ReasoningManager 是推理的总入口

reason(...) 与 areason(...) —— 两个方法对应同步与异步。


### 场景十三：推理事件也可以不进流水线

同步路径的消费只是取结果 —— 事件并不用于下游渲染。

### 场景十四：事件流里每一条都带类型

消费端按 event_type 分派 —— 不会混淆增量与整步。

## 数据结构长什么样

### ReasoningConfig 的字段

reasoning_model、reasoning_agent、telemetry、debug_mode、run_context、run_metrics —— 构造时只存 config 与几个缓存字段。

### ReasoningEvent 的字段

event_type（ReasoningEventType 枚举）、reasoning_content、reasoning_step、reasoning_steps、error、message、reasoning_messages。

### ReasoningEventType 五个值

started / content_delta / step / completed / error —— 层中立事件的种类。

### ReasoningResult 的字段

message、steps、reasoning_messages、success、error —— 同步接口的返回值。

### 三个缓存字段

_reasoning_agent、_model_type、_model_type_key —— 构造时预置。

### model_type 的十个候选

deepseek、anthropic、openrouter、moonshot、openai、groq、ollama、ai_foundry、gemini、vertexai。

### 为什么 ReasoningConfig 含 run_context

推理也要知道运行上下文 —— 一个配置对象。

### 为什么 telemetry 在配置里

推理阶段的遥测 —— 与运行遥测分开。

### 为什么 debug_mode 也在里面

调试要能看到推理过程 —— 配置开关。

### 为什么 long reasoning_content

推理内容是一段文本 —— 整个放进去。

### reasoning_step 与 reasoning_steps

单步与全步 —— 一个任务可能多步。

### 为什么 ReasoningEvent 带 message

事件有时要带说明 —— 比如错误。

### ReasoningManager 的两个缓存

_model_type 与 _model_type_key —— 一对。

### 为什么用 cache_key 元组

(类名, id) —— 两个维度。

### 为什么 _reasoning_agent 懒建

用到了推理才需要 agent —— 构造时先空着。

### 为什么 manager 有 1054 行

十来个 provider 的分派、检测与事件构造都在里面。

### 为什么 ReasoningResult 没有 event 列表

同步接口只知道结果 —— 事件是流式的产物。

### 为什么 reasoning_messages 要带

要能还原推理过程 —— 消息形式最通用。

### 为什么 event_type 是枚举

五种事件 —— 消费端按枚举分派。

### 为什么 reasoning_content 是字符串

一段推论文本 —— 整块放。

### 为什么 error 与 message 分开

error 是错误、message 是说明 —— 两条。

### 为什么 ReasoningEvent 有 reasoning_steps

多个步骤累计 —— 列表。

### 为什么 get_native_reasoning 是自由函数

按类型分派 —— 不属于 manager 实例。

### 为什么 areason 是异步版

推理调用可能 IO —— 异步。

### 为什么用的是 lru 式 memo

同一个 manager 内只查一次 —— 写回两个字段。

### 为什么 _model_type 可为空

探测前为空 —— 探测后才有值。

### 为什么 ReasoningConfig 是 dataclass

简单配置载体 —— 字段平铺。

### 为什么 _model_type_key 是元组

两个维度做键 —— 类名与 id。

### 为什么 get_native_reasoning 收 messages

推理要看上下文消息 —— 不是空调用。

### 为什么 run_metrics 传进去

推理耗时也要计量 —— 与主运行指标合并。

### 结构小结

ReasoningConfig 装配置、ReasoningEvent 装事件、ReasoningResult 装结果 —— 三个数据类型包住 manager。

### 为什么 manager 有两个异步方法

areason 与 _adetect_model_type —— 各自异步。

### 为什么模型类型有 memo 字段

再查一次太贵 —— 记住它。

### 为什么 ReasoningEvent 带 error

推理失败也要事件 —— 有 error 字段。

### 为什么 manager 也要 _reasoning_agent

推理用 agent 要建一次 —— 缓存下来。

### 结构收尾

配置、事件、结果三件套 —— 配 manager 的缓存字段，数据结构就齐了。


### 结构收尾

配置、事件、结果三件套 —— 加上 manager 的缓存字段，推理编排的数据结构就齐了。

## 一次操作里数据怎么变

### 一次 handle_reasoning 调用

它调用 reason(...) 得到生成器，然后 deque(reasoning_generator, maxlen=0) 消费 —— 不向主循环 yield 事件。

### 一次 流的两种用法

流式版本 handle_reasoning_stream 才 yield from —— 事件逐个吐给调用方，非流式路径只取结果。

### 一次 类型检测的命中

_detect_model_type 先算 cache_key = (model.__class__.__name__, model.id)，命中就直接返回 —— 否则走 uncached 并写回缓存。

### 一次 异步检测不阻塞

_adetect_model_type 用 asyncio.to_thread(self._detect_model_type_uncached, model) —— 注释说同步探测会阻塞事件循环。

### 一次 类型分派

get_native_reasoning 拿到 model_type 后动态 import 对应模块，调 get_*_reasoning(reasoning_agent, messages, run_metrics=…)。

### 一次 非原生模型

返回 ReasoningResult(success=False, error=Not a native reasoning model) —— 不抛异常，失败显式编码。

### 一次 事件转 Agent 事件

handle_reasoning_event 把 started 转成 create_reasoning_started_event，content_delta 转成 create_reasoning_content_delta_event。

### 一次 步骤文本

format_reasoning_step_content 把一步拼成标题、reasoning、Action、Result 四段文本。

### 一次 结果写回

update_run_output_with_reasoning 把推理结果写进 RunOutput —— 推理过程落到 output 里。

### 一次 两步消费的区别

同步路径 deque 消费完就丢事件；流式路径 yield 给调用方 —— 同一生成器两种用法。

### 一次 探测失败时的返回值

匹配不到任何 provider 时 get_native_reasoning 返回 success=False —— 上层拿到的是显式失败，而不是异常。

### 一次 缓存的粒度

_model_type 与 _model_type_key 只缓存一次探测结果 —— 同一 manager 内后续调用不再打 provider API。

### 一次 异步探测的路径

_adetect_model_type 提交 to_thread 后 await 结果 —— 事件循环继续处理其他任务。

### 一次 分派看起来像查表

model_type 到模块名的映射写在 if 链里 —— 顺序决定优先级，而不是查字典。

### 一次 消费空生成器的情形

非原生模型返回的不是生成器路径 —— 直接走 ReasoningResult 的失败路径，事件一个也不发。

### 一次 消息被带进推理

messages 与 reasoning_agent 一并传给 get_*_reasoning —— 推理需要看到用户问题与历史。

### 一次 推理结果里没有事件

ReasoningResult 只有 message / steps / success / error，没有 event 列表 —— 过程事件只在流式路径出现。

### 一次 step 与 content_delta 的区别

step 是完整一步，content_delta 是一步里的增量文本 —— 粒度不同。

### 一次 失败也不抛异常

SDK 统一把失败塞进 ReasoningResult，不让调用方去猜异常类型。

### 一次 失败情形也走同一入口

get_native_reasoning 返回失败结果，调用方拿到 success=False 与 error 字符串。

## 边界与常见误解

- 不是所有模型都能推理：非原生推理模型返回 success=False 而不是报错。
- 不是推理总是在流式路径：只有 handle_reasoning_stream 才 yield。
- 不是检测顺序无关紧要：OpenRouter 与 Moonshot 是 OpenAILike 子类，必须在 OpenAI 之前判断。
- 不是检测没有代价：会打 provider API，所以按 (class, id) memo。

- 不是推理总会 yield：同步 handle_reasoning 用 deque 消费完就丢。
- 不是模型一定能原生推理：返回 success=False 并带 error 字符串。
- 不是检测顺序随便排：子类必须排在父类检测器之前。
- 不是缓存跨实例：memo 只在 manager 生命周期内有效。

- 不是所有推理都记到 output：update_run_output_with_reasoning 才写。
- 不是 provider 差异由上层处理：manager 分派到各模块。
- 不是 to_thread 一定需要：只有会阻塞的同步探测才用。

- 不是 type 检测没有失败路径：匹配不到就落到 Not a native reasoning model。

- 不是 manager 知道事件类型：它只发层中立事件。
- 不是所有推理都进 output：只有调用 update 才写。
- 不是缓存永不过期：它跟着 manager 实例。

- 不是所有 provider 都有原生推理：只有识别出的类型才分派。
- 不是 detection 一定成功：匹配不到就落到 Not a native reasoning model。
- 不是 to_thread 一定起新线程：asyncio 自己调度。

- 不是 reason 总有返回：可能没有推理模型可用（success=False）。
- 不是 memo 会被清理：它跟 manager 一遍。

- 不是所有模型都给原生推理：非原生直接 success=False。
- 不是检测永远正确：子类必须排在父类之前判定。
