---
project: infinity
feature: rest-api
title: FastAPI 服务与 OpenAI 兼容层
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/infinity_server.py
    symbols: [create_server, lifespan, _resolve_engine, _models, _embeddings, _rerank, validate_token, Instrumentator]
  - path: libs/infinity_emb/infinity_emb/fastapi_schemas/pymodels.py
    symbols: [MultiModalOpenAIEmbedding, OpenAIEmbeddingResult, to_embeddings_response, get_modality]
---
## 一句话职责

用 FastAPI 暴露 /embeddings、/rerank、/classify、/models、/health 等端点，并保持与 OpenAI Embeddings API 和 Cohere Rerank API 的兼容。

## 机制是什么

**`create_server(...)` 是一个「应用工厂」**，返回一个 FastAPI 实例——docstring「creates the FastAPI server for a set of EngineArgs」。它把 `engine_args_list`、URL 前缀、CORS、api_key、proxy root path 等全部作为关键字参数，**同一个函数既能产生产服也能产出测试用 app**。

**生命周期用 `@asynccontextmanager` 的 `lifespan(app)` 管理**：进入时 `instrumentator.expose(app)`、`app.engine_array = AsyncEngineArray.from_args(engine_args_list)`、启动一个守护线程 `send_telemetry_start`（`time.sleep(60)` 后上报 PostHog）、`await app.engine_array.astart()`；退出时 `await app.engine_array.astop()`。`preload_only=True` 时还有个 hack：`asyncio.create_task(kill_later(3))`——**3 秒后发 SIGINT 退出，用于验证配置可预加载**。

**端点一览**：`GET /health` 返回 `{"unix": time.time()}`；`GET {prefix}/models` 返回每个引擎的 `id` / `stats`（含 `queue_fraction`、`queue_absolute`、`results_pending`、`batch_size`）/ `capabilities` / `backend` / `embedding_dtype` / `dtype` / `revision` / `device` 等；`POST {prefix}/embeddings` 是多模态主端点；`POST /rerank` 对齐 Cohere；`POST /classify`；兼容端点 `/embeddings_image` / `/embeddings_audio` 标了 `deprecated=True`，`summary` 明说「Deprecated: Use `embeddings` with `modality` set to `image`」。

**`_resolve_engine(model)` 是统一的模型解析 + 限流闸门**：先 `app.engine_array[model]`，`IndexError` 转成 `OpenAIException(code=400, "Invalid model: ...")`；再 `if engine.is_overloaded(): raise OpenAIException(..., code=429, "model ... is currently overloaded")`。**每个业务端点第一步都调它**，所以过载保护是集中式的。

## 怎么实现的

**多模态输入用 pydantic v2 的判别联合**（`pymodels.py`）：`MultiModalOpenAIEmbedding(RootModel)` 的 `root` 是三种输入（`_OpenAIEmbeddingInput_Text` / `OpenAIEmbeddingInput_Audio` / `OpenAIEmbeddingInput_Image`）的 `Union`，加 `Discriminator(get_modality)`；`get_modality(obj)` 的 docstring 说明「resolve the modality of the extra_body. If not present, default to text」，并用 `try/except AttributeError` 兜住「very weird request」。**请求体字段 `modality` 决定走哪条解析分支**。

**`/embeddings` 按 modality 三分支**（`infinity_server.py`）：`Modality.text` 时把 str 包成 list 后 `await engine.embed(sentences=input_, matryoshka_dim=data_root.dimensions)`；`Modality.audio` / `image` 时先 `_resolve_mixed_input`（按 `hasattr(inputs, "host")` 判 URL、`hasattr(inputs, "mimetype")` 判 data URI、否则按 list 逐个取 `.data`），再 `audio_embed` / `image_embed`。最后 `OpenAIEmbeddingResult.to_embeddings_response(embeddings, engine_args, encoding_format, usage)` 统一响应。

**响应编码有 base64 分支**：`to_embeddings_response` 里若 `encoding_format == EmbeddingEncodingFormat.base64`，先检查 `engine_args.embedding_dtype.uses_bitpacking()`——bitpacking 时直接 `raise ValueError("... does not support base64 encoding, as it uses uint8-bitpacking ...")`；否则 `base64.b64encode(np.frombuffer(emb.astype(np.float32), dtype=np.float32))`。`usage` 被写进 `dict(prompt_tokens=usage, total_tokens=usage)`，** token 用量来自批处理器返回的第二个值**。

**鉴权是可选依赖**：若 `api_key` 存在，注册 `HTTPBearer(auto_error=False)` 与 `validate_token(credential)`——`credential is None or credential.credentials != api_key` 时 `HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})`，然后把 `Depends(validate_token)` 加进 `route_dependencies`，每条业务路由的 `dependencies=route_dependencies` 都带上。`prometheus_fastapi_instrumentator.Instrumentator` 负责指标暴露，`errors.openai_exception_handler` 负责把内部异常统一成 OpenAI 风格错误体。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/infinity_server.py`（610 行）`create_server` docstring「creates the FastAPI server for a set of EngineArgs」；`lifespan` 里 `app.engine_array = AsyncEngineArray.from_args(...)` + `send_telemetry_start`（`time.sleep(60)`）+ `preload_only` 的 `kill_later(3)` hack；`_models` 暴露 `queue_fraction` / `queue_absolute` / `results_pending`；`_resolve_engine` 集中做 400/429 错误映射；`/embeddings_image` 与 `/embeddings_audio` 标 `deprecated=True`；`validate_token` 用 `HTTPBearer(auto_error=False)`；`Instrumentator` 负责指标。`pymodels.py`（294 行）`MultiModalOpenAIEmbedding(RootModel)` 用 `Discriminator(get_modality)`，`to_embeddings_response` 的 bitpacking 拒绝分支。

**架构推论：** 「应用工厂而非全局 app」让同一套路由能在测试与生产间复用——**「配置注入优于全局单例」**。
**架构推论：** 「集中式 `_resolve_engine`」把限流与模型校验收在一处，端点只管业务——**「横切关注点要单点实现」**。
**架构推论：** 「判别联合按 modality 分流」让 OpenAI 客户端的 `extra_body` 能触发多模态，而不需要新端点——**「兼容协议优于另起炉灶」**。
**架构推论：** 「base64 对 bitpacking 直接拒绝」说明编码能力受量化精度约束——**「输出格式要校验前置条件」**。

而有一处主核明显更强：**infinity 的 `/models` 只暴露三个队列数字，没有「这次请求用了什么执行路径」的观测**。**主核 `EXPLAIN ANALYZE` 展示完整执行路径、`pg_stat_activity.wait_event_type` 展示等待、`pg_settings.source` 展示配置来源**——**「服务状态要能回答为什么」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `create_server` | FastAPI 应用工厂 |
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `lifespan` | 引擎启停与遥测生命周期 |
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `_resolve_engine` | 模型解析 + 429 过载闸门 |
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `_models` / `_embeddings` / `_rerank` | 核心端点 |
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `validate_token` / `Instrumentator` | 可选鉴权与指标 |
| `libs/infinity_emb/infinity_emb/fastapi_schemas/pymodels.py` | `MultiModalOpenAIEmbedding` / `get_modality` | 判别联合与模态分流 |
| `libs/infinity_emb/infinity_emb/fastapi_schemas/pymodels.py` | `OpenAIEmbeddingResult` / `to_embeddings_response` | 响应编码与 usage |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [FastAPI 文档](https://fastapi.tiangolo.com/)
- [OpenAI Embeddings API 参考](https://platform.openai.com/docs/api-reference/embeddings)
- [Cohere Rerank API 文档](https://docs.cohere.com/reference/rerank)

## 与主核 / AI 的关系

REST 层与主核（多模态数据库内核 `engine/db/`）在「**统一协议入口 + 能力声明**」上同构。

**「应用工厂注入配置」对应主核的连接/会话初始化。** 两者都把全局状态收敛到显式构造的上下文——**「配置注入优于全局」**。
**「集中式 `_resolve_engine` 做 429」对应主核的 `pg_locks` 与锁等待。** 请求进入前统一检查资源可用性——**「准入控制要集中」**。
**「判别联合按 modality 分流」对应主核的 SQL 解析与类型分派。** 一个入口按请求形态路由到不同执行路径——**「协议归一化」**。
**「`/models` 暴露队列状态」对应主核的 `pg_stat_activity`。** 都是运行时可观测视图，但前者粒度更粗——**差距在此**。
**「base64 拒绝 bitpacking」对应主核的类型输入函数校验。** 不兼容输入在入口处被拒——**「前条件校验优于运行时崩溃」**。

对 agent 工程最直接的价值有五条。其一，**「应用工厂注入配置」**：agent 服务用工厂构造便于测试。其二，**「准入控制集中」**：agent 的限流/鉴权不要在工具里散落。其三，**「兼容既有协议」**：agent 工具尽量对接已有 API 形状。其四，**「能力/状态可查询」**：agent 服务要有 `/models` 式的状态端点。其五，**「输出格式校验前置条件」**：agent 的序列化要在编码前检查能力。
