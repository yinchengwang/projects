---
project: agno
feature: reasoning
title: 原生推理编排
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/reasoning/manager.py
    symbols: [ReasoningManager, ReasoningConfig, ReasoningEvent, ReasoningResult]
  - path: libs/agno/agno/agent/_response.py
    symbols: [handle_reasoning]
---
## 一句话职责

`ReasoningManager` 把各 provider 的原生推理能力归一为层中立事件，让 Agent 主循环无需关心DeepSeek-R1 / o1 / Claude thinking 的差异。

## 机制是什么

**推理在 Agno 里是「可选的前置阶段」，不是模型调用的替代品。** 当 `agent.reasoning_model is not None` 时，`handle_reasoning` 才生效；它调用 `reason(...)` 得到生成器，然后 `deque(reasoning_generator, maxlen=0)`——**消费但不向主循环 yield 事件**（流式版本 `handle_reasoning_stream` 才 `yield from`）。

**核心抽象是 `ReasoningManager`（`reasoning/manager.py`，1054 行）。** 它接收一个 `ReasoningConfig`（含 `reasoning_model`、`reasoning_agent`、`telemetry`、`debug_mode`、`run_context`、`run_metrics`）并在构造时只保存 config 与几个缓存字段（`_reasoning_agent`、`_model_type`、`_model_type_key`）。

**`ReasoningEvent` 是层中立的事件载体。** 注释写明它「can be converted to Agent or Team specific events」，让 manager「emit events without knowing about the specific event types used by Agent or Team」。字段包括 `event_type`（`ReasoningEventType` 枚举：started / content_delta / step / completed / error）、`reasoning_content`、`reasoning_step`、`reasoning_steps`、`error`、`message`、`reasoning_messages`。**这是一次典型的「用中间表示解耦生产者和消费者」**。

**`ReasoningResult` 是同步接口的返回值。** 字段 `message` / `steps` / `reasoning_messages` / `success` / `error`——把「推理是否成功」显式编码进返回值而非靠异常。

## 怎么实现的

**模型类型识别做了按实例 memo。** `_detect_model_type` 的注释说检测「can hit the provider API, and it runs on every reasoning entry point」，所以按 `(model.__class__.__name__, model.id)` 做 cache_key，`_model_type_key` 命中就直接返回。异步版 `_adetect_model_type` 用 `asyncio.to_thread(self._detect_model_type_uncached, model)` 把同步探测放进 worker 线程，注释写明「would block the event loop for the length of the request」。

**检测顺序有讲究。** `_detect_model_type_uncached` 依次判断 deepseek → anthropic → **openrouter → moonshot → openai** → groq → ollama → ai_foundry → gemini → vertexai。代码注释解释：OpenRouter 与 Moonshot 是 `OpenAILike` 子类，**必须排在 OpenAI 检测器之前**，否则会被误判为 openai。这是「更具体的类型先匹配」的经典纪律。

**推理执行按类型分派。** `get_native_reasoning` 拿到 model_type 后，动态 import 对应模块（`agno.reasoning.deepseek` / `anthropic` / `openai` / `groq` / `ollama` / `gemini` 等）调用各自的 `get_*_reasoning(reasoning_agent, messages, run_metrics=...)`。若不是原生推理模型返回 `ReasoningResult(success=False, error="Not a native reasoning model")`。

**事件到 Agent 事件的转换在消费端。** `handle_reasoning_event`（`agent/_response.py` 第 168 行）把 `ReasoningEventType.started` 转成 `create_reasoning_started_event`，`content_delta` 转成 `create_reasoning_content_delta_event`，`step` 先 `update_run_output_with_reasoning` 再用 `format_reasoning_step_content` 拼接 `## 标题 / reasoning / Action: / Result:` 文本。**manager 不知道 Agent 事件类型，Agent 也不知道 provider 的推理格式**。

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
