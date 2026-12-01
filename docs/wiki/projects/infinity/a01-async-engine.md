---
project: infinity
feature: async-engine
title: 异步引擎与模型数组
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/engine.py
    symbols: [AsyncEmbeddingEngine, AsyncEngineArray, from_args, astart, astop, embed, rerank, classify, image_embed, audio_embed, overload_status, _assert_running]
---
## 一句话职责

把 embed / rerank / classify / image_embed / audio_embed 五种能力封装成一个异步引擎，并用 `AsyncEngineArray` 按模型名路由多个引擎。

## 机制是什么

**`AsyncEmbeddingEngine` 是整个 `infinity-emb` 库的主 worker。**它的类 docstring 原文：

> An LLM engine that receives requests and embeds them asynchronously. This is the main worker of the infinity-emb library. It is responsible for handling the requests and embedding them asynchronously. Initialize via `from_args` method.

**它本身不做推理**——它只做三件事：**持有配置（`EngineArgs`）**、**管理生命周期（`astart` / `astop`）**、**把请求委托给 `BatchHandler`**。真正的模型计算在 `BatchHandler` 后面的 `ModelWorker` 里。

**第二个抽象是 `AsyncEngineArray`**——它把多个 `AsyncEmbeddingEngine` 按 `served_model_name` 组织成字典，**对外提供同一套 `embed` / `rerank` / `classify` / `image_embed` / `audio_embed` 接口，但每个方法都要多传一个 `model` 参数**。这是「一个进程部署多个模型」的关键：**HTTP 层的 `model` 字段最终落到 `engine_array[model]`**。

**第三个细节是「单模型自动解析」**——`AsyncEngineArray.__getitem__` 的 docstring 原文是「resolve engine by model name -> Auto resolve if only one engine is present」：**当且仅当只部署了一个引擎时，传任意模型名（甚至不存在）都返回那个唯一引擎**。这既方便了单模型部署，也埋下了一个「模型名写错也不报错」的边界。

## 怎么实现的

**构造走工厂，不走 `__init__`。**`__init__` 带 `_show_deprecation_warning=True`，并打印「AsyncEmbeddingEngine() is deprecated since 0.0.25. Use `AsyncEmbeddingEngine.from_args()` instead」。推荐路径是 `from_args(engine_args)`：它把 `engine_args.to_dict()` 展开后回调 `cls(**...)`，并关掉弃用警告。

**`__init__` 做两件事**：`self._engine_args = EngineArgs(**kwargs)`，以及 `self._model_replicas, self._min_inference_t, self._max_inference_t = select_model(self._engine_args)`——**构造时就把模型加载好、并测出快慢两次推理耗时**（后者目前只用于 `__str__` 展示）。

**生命周期用 `Semaphore(1)` 保护**。`astart` 在 `async with self._running_sepamore` 里检查 `if not self.running`，才创建 `BatchHandler(max_batch_size=self._engine_args.batch_size, model_replicas=self._model_replicas, vector_disk_cache_path=..., lengths_via_tokenize=...)` 并 `await self._batch_handler.spawn()`。`astop` 对称地 `await self._batch_handler.shutdown()`。`running` 标志与信号量一起保证**幂等启停、并发安全**。`__aenter__` / `__aexit__` 让它能当异步上下文管理器用。

**五个能力方法全是「断言运行 + 委托」**：`embed` 里 `self._assert_running()` 后 `await self._batch_handler.embed(sentences=..., matryoshka_dim=...)`；`rerank` 传 `query` / `docs` / `raw_scores` / `top_n`；`classify` 传 `sentences` / `raw_scores`；`image_embed` 与 `audio_embed` 类似。`_assert_running` 在未启动时抛出带建议的 ValueError：「didn't start `AsyncEmbeddingEngine` recommended use is via AsyncContextManager `async with engine: ..`」。

**`AsyncEngineArray` 的构造有两条硬校验**：`if not engines: raise ValueError("Engines cannot be empty")`，以及按 `served_model_name` 去重，重复则 `raise ValueError("Engines must have unique model names")`。**`__getitem__` 的三段分支**：单引擎直接返回、int 按位置、str 按名字，否则 `IndexError` 并列出「Available model names are ...」。**`overload_status` / `is_overloaded` 也在此转发**给 `_batch_handler`，供 API 层做 429 限流。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/engine.py`（459 行）定义 `class AsyncEmbeddingEngine`（docstring「This is the main worker of the infinity-emb library」）、`from_args`、`astart`（`Semaphore(1)` + `BatchHandler`）、`astop`、`embed` / `rerank` / `classify` / `image_embed` / `audio_embed`、`_assert_running`（提示「recommended use is via AsyncContextManager」），以及 `class AsyncEngineArray`——按 `served_model_name` 去重、`__getitem__` 的「Auto resolve if only one engine is present」分支。

**架构推论：** 「引擎只做生命周期与委托」让推理调度可以整体替换（换 `BatchHandler` 不动 API），是**「薄门面 + 重内核」**的分层。
**架构推论：** 「单模型自动解析」降低单模型部署的接入成本，但把模型名校验弱化成人肉约定；**「便利性不能以掩盖错误为代价」**。
**架构推论：** 「构造即加载模型」让启动失败早暴露，但 `from_args` 里模型下载/编译的耗时全压在构造路径上；**「启动期重、请求期轻」**是推理服务的典型取舍。
**架构推论：** 「`Semaphore(1)` 保护启停」说明并发 start/stop 被视为真实风险；**生命周期原语必须显式并发安全**。

而有一处主核明显更强：**引擎的运行状态无法查询细节**。`AsyncEmbeddingEngine` 只有 `running` 布尔量和 `overload_status()` 三个数字；**主核 `engine/db/` 有 `pg_settings.source` 能回答配置来自哪里、`pg_stat_activity.wait_event_type` 能回答正在等什么、`EXPLAIN ANALYZE` 能回答执行路径与耗时**——**「系统当前处于什么状态、为什么这样」必须可查询**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/engine.py` | `AsyncEmbeddingEngine` | 五种能力的主 worker |
| `libs/infinity_emb/infinity_emb/engine.py` | `from_args` / `astart` / `astop` | 工厂与生命周期 |
| `libs/infinity_emb/infinity_emb/engine.py` | `embed` / `rerank` / `classify` | 请求委托到批处理器 |
| `libs/infinity_emb/infinity_emb/engine.py` | `image_embed` / `audio_embed` | 多模态能力委托 |
| `libs/infinity_emb/infinity_emb/engine.py` | `AsyncEngineArray` | 按 `served_model_name` 路由多模型 |
| `libs/infinity_emb/infinity_emb/engine.py` | `_assert_running` | 未启动时的显式错误 |
| `libs/infinity_emb/infinity_emb/engine.py` | `overload_status` | 队列压力对外可见 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [infinity 文档：Python Engine](https://michaelfeil.github.io/infinity/docs/python_engine/)
- [OpenAI Embeddings API 参考](https://platform.openai.com/docs/api-reference/embeddings)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

`AsyncEmbeddingEngine` 与主核（多模态数据库内核 `engine/db/`）在「**统一入口后面挂多种执行后端**」这个问题上同构。

**「薄门面 + 委托」对应主核的 SQL 层与存储层分离。** 引擎只做生命周期与参数转发，真正的批调度在 `BatchHandler`；主核里 `query/` 只负责解析与计划，`storage/` 才碰页与 WAL——**「接口层不碰执行细节」**。

**「按模型名路由」对应主核的 `search_path` 与 schema 限定。** `engine_array[model]` 用 `served_model_name` 选择执行实例，PG 用 schema 限定对象解析；**「同一接口、按名字落到不同实例」**是同一族抽象。

**「单模型自动解析」对应主核的默认数据库选择。** 只部署一个引擎时任意名字都返回它，类似 PG 未指定数据库时连默认库——**便利性与严格性的取舍**。

**「构造即加载」对应主核启动期的 shared buffer 初始化。** 两者都把重资源准备放在启动路径，让请求期只做轻量操作。

**「`Semaphore(1)` 保护启停」对应主核的 `latch_lock()` / `latch_unlock()`。** 主核要求新入口成对加解锁；引擎用信号量保证 start/stop 幂等——**「生命周期原语必须显式并发安全」**。

对 agent 工程最直接的价值有五条。其一，**「门面层只做委托」**：agent 的工具封装不要混进执行逻辑。其二，**「按名字路由执行后端」**：agent 的多模型/多工具要有显式名字解析。其三，**「自动解析要可关闭」**：单实例便利不能掩盖调用方写错名字。其四，**「启动期重、请求期轻」**：agent 把模型/连接预热放到初始化。其五，**「状态要可查询」**：agent 编排层要能回答「现在跑的是哪个后端、压力多大」。
