---
project: infinity
page_type: overview
display_name: Infinity
repo: https://github.com/michaelfeil/infinity
license: MIT
language: C++
stars: 2993
stars_as_of: 2026-11-29
refs:
  - path: libs/infinity_emb/infinity_emb/engine.py
    symbols: [AsyncEmbeddingEngine, AsyncEngineArray]
  - path: libs/infinity_emb/infinity_emb/inference/batch_handler.py
    symbols: [BatchHandler, ModelWorker]
  - path: libs/infinity_emb/infinity_emb/inference/queue.py
    symbols: [CustomFIFOQueue, ResultKVStoreFuture]
  - path: libs/infinity-v3/router/src/http/server.rs
    symbols: [similarity_inner, f32::cosine]
---
## 一句话职责

高性能 embedding / rerank 推理服务：把异构模型后端统一到异步引擎后面，用动态 batching 与多模型部署提供 OpenAI 兼容的 REST API。

## 机制是什么

**infinity 的价值在于「把推理服务的每一层都做成可替换的组件」**，并区分了两个实现世代：

- **`libs/infinity_emb/`（Python V2）**：**成熟的生产路径**——`AsyncEmbeddingEngine` / `BatchHandler` / `ModelWorker` / 模型适配器 / FastAPI 服务；
- **`libs/infinity-v3/`（Rust V3）**：**新世代实现**——`core` 的 tokenizer / 队列 / 推理，`router` 的 HTTP 路由（含 `/similarity`），`backends` 的 torch/CUDA 后端。

**核心是「动态 batching + 按 token 长度优先的队列」**：`BatchHandler._schedule` 把请求包装成带优先级的 future 入队，`CustomFIFOQueue.pop_optimal_batches` 在窗口内按长度排序切批，`ModelWorker` 的三条线程让 tokenize、GPU 前向、后处理重叠。**这是「在线服务把延迟与吞吐同时优化」的典型实现**。

**第二个独有面是「能力声明与后端注册表」**：`BaseTransformer` 用 `capabilities` 集合声明能力，`EmbedderEngine` / `RerankEngine` 等 Enum 把后端类静态注册；`get_engine_type_from_config` 从模型 `config.json` 自动判定任务类型——**「用户只给模型 ID，系统自己决定怎么跑」**。

**第三个独有面是「缓存与推理竞速」**：`Cache.aget_complete` 让 diskcache 查询与模型推理竞争同一个 future，命中就直接完成、跳过 GPU——**缓存是加速层而非数据源**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 引擎与调度（2 篇）**、**B 模型适配器（2 篇）**、**C 批处理与队列（2 篇）**、**D API 与多模态（2 篇）**、**E 配置与优化（2 篇）**。

**A 组讲「引擎入口」。** 异步引擎那一篇讲 **`AsyncEmbeddingEngine` 的生命周期与五种能力委托**、*`AsyncEngineArray` 按 `served_model_name` 路由多模型*、*单模型自动解析的便利与代价*、*`Semaphore(1)` 幂等启停*。模型选择那一篇讲 **`get_engine_type_from_config` 从 config.json 推断任务类型**（*`id2label` 长度区分 rerank 与 classify*），*五个引擎 Enum 做后端注册表*，*按设备映射加载副本并 warmup*。

**B 组讲「模型适配」。** 适配器接口那一篇讲 **`BaseTransformer` 的 pre/core/post 三段抽象与 `capabilities` 集合**、*`run_warmup` 统一计时协议*、*量化装饰器切在 `encode_post`*。多后端那一篇讲 **ST / ONNX Optimum / CTranslate2 / Neuron 四种 embedding 实现**，*复制 tokenizer 供并发计数*、*`truncation="longest_first"` 截断*、*L2 归一化*、*ONNX 图优化缓存*。

**C 组讲「调度核心」。** 动态批处理那一篇讲 **`BatchHandler._publish_towards_model` 的背压与 `max_n_batches=8`**、*`ModelWorker` 三条线程的 `QUEUE_TIMEOUT`/`batch_delay` 调参*、*异步内核 + 同步外观*。优先队列那一篇讲 **`CustomFIFOQueue.pop_optimal_batches` 的窗口内排序**、*优先级即 usage*、*多模态用伪造 token 串计价*、*过滤 `future.done()` 项*。

**D 组讲「协议与能力」。** REST API 那一篇讲 **`create_server` 应用工厂与 `lifespan`**、*判别联合按 modality 分流*、*集中式 `_resolve_engine` 做 400/429*、*base64 对 bitpacking 的拒绝*。重排与相似度那一篇讲 **cross-encoder sigmoid + 排序 + top_n**、*V3 Rust 侧 `similarity_inner` 用 `f32::cosine`*、*多向量拒绝*、*V2/V3 能力不一致*。

**E 组讲「配置与加速」。** 设备量化那一篇讲 **`EngineArgs` 冻结配置与 `__post_init__` 归一化**、*设备自动探测优先级*、*权重量化与向量量化两层*、*校准语料 md5 缓存*。向量缓存那一篇讲 **`Cache.aget_complete` 的竞速**、*命中用 `future.done()` 守卫*、*TTL 一天 / 256MB 上限*、*命中率不可测的退化*。

**盘点范围**：源码为 codeload tarball（717 文件，无 `.git` 元数据）；核心 Python 包 `libs/infinity_emb/infinity_emb/` 51 个 py 文件、8147 行；Rust V3 工程 `libs/infinity-v3/` 约 4.2 万行。`client_infinity/`、`embed_package/`、tests/、infra/、docs/ 不建页。

## 关键取舍

**infinity 最重要的取舍是「动态 batching 而非逐请求推理」。** 队列按长度排序、三段流水线重叠——吞吐优先，但引入 `batch_delay` / 队列容量等调参面。

**第二个取舍是「从模型元数据推断任务」。** `config.json` 决定用哪个引擎，用户不改代码就能换模型——但判定顺序是隐式契约，非标准配置可能误判。

**第三个取舍是「缓存竞速但不持久化真相」。** diskcache 命中省 GPU，但命中率不可测、TTL 有限——加速层不冒充数据源。

**第四个取舍是「V2 Python 与 V3 Rust 双轨」。** V2 成熟稳定，V3 引入 `/similarity` 等新能力——同一项目内能力语义不完全一致。

**与主核（多模态数据库内核 `engine/db/`）的关系**：两者在「统一入口与异构后端」「配置来源」「缓存与 IO」「执行路径可观测」「结果可溯源」五个问题上同构，但成熟度差距明显。**主核有 `pg_settings.source`、`EXPLAIN ANALYZE` 的 `Buffers: hit/read`、`pg_stat_activity.wait_event_type`、`pg_locks`，infinity 只有三个队列数字与恒 0 的 `__len__`**——**「状态、来源、执行路径要能查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：**infinity 的十个机制对 agent 系统直接有用**。其一，**「门面层只做委托」**：agent 工具封装不要混进执行逻辑。其二，**「批量化摊薄成本」**：agent 多次调用能合并就合并。其三，**「能力显式声明」**：agent 工具注册时声明标签。其四，**「共享可变对象隔离」**：agent 的 tokenizer/客户端并发前复制。其五，**「快路径竞速」**：agent 先查缓存再调模型。其六，**「完成态仲裁」**：agent 多来源结果只认先到者。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/engine.py` | `AsyncEmbeddingEngine` / `AsyncEngineArray` | 异步引擎与多模型路由 |
| `libs/infinity_emb/infinity_emb/inference/select_model.py` | `get_engine_type_from_config` | 模型类型判定 |
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `BaseTransformer` | 三段适配器接口 |
| `libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py` | `SentenceTransformerPatched` | ST/PyTorch 后端 |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `BatchHandler` / `ModelWorker` | 动态批处理流水线 |
| `libs/infinity_emb/infinity_emb/inference/queue.py` | `CustomFIFOQueue` | 按长度优先队列 |
| `libs/infinity_emb/infinity_emb/infinity_server.py` | `create_server` | FastAPI 服务 |
| `libs/infinity_emb/infinity_emb/inference/caching_layer.py` | `Cache` | 磁盘向量缓存竞速 |
| `libs/infinity-v3/router/src/http/server.rs` | `similarity_inner` | V3 相似度端点 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [infinity 官方文档](https://michaelfeil.github.io/infinity/)
- [OpenAI Embeddings API](https://platform.openai.com/docs/api-reference/embeddings)
- [Hugging Face Sentence Transformers](https://www.sbert.net/)

## 与主核 / AI 的关系

infinity 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，统一入口与异构后端。** `BaseTransformer` 的三段接口对应主核的分层门禁与 `pg_am` 访问方法——**「接口固定、实现可换」**。

**其二，配置来源。** `EngineArgs` 把环境变量、CLI、Python API 归一成冻结配置，对应主核的 `postgresql.conf` + `ALTER SYSTEM` + `pg_settings.source`——**「配置一旦构造就是真相」**，但 infinity 缺来源追踪。

**其三，缓存与 IO。** `Cache.aget_complete` 的竞速对应主核的 buffer pool 与 `VACUUM FULL`——**「缓存有界、可失效、命中可测」**，但 infinity 的 `__len__` 恒 0，命中率不可测。

**其四，执行路径可观测。** `BatchHandler` 的三段流水线对应主核的 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type`——**「系统当前在做什么要能回答」**，infinity 只有三个队列数字。

**其五，结果可溯源。** `RerankReturnType` 保留 `index` 对应主核的 MVCC 可见性与 `pg_locks`——**「结果要能回答来自哪个版本/请求」**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「状态、来源、执行路径要能查询」。** 主核用 `pg_settings.source` / `EXPLAIN ANALYZE` / `pg_stat_activity` 三件套回答「为什么这样、跑了什么、卡在哪」，infinity 三者都弱——**这是主核值得坚持的方向**。

**对 AI 工程，infinity 的机制直接可用。** 其一，**「门面层只做委托」**：agent 工具封装不要混进执行逻辑。其二，**「批量化摊薄成本」**：agent 多次调用能合并就合并。其三，**「能力显式声明」**：agent 工具注册时声明标签。其四，**「共享可变对象隔离」**：agent 的 tokenizer/客户端并发前复制。其五，**「快路径竞速」**：agent 先查缓存再调模型。其六，**「完成态仲裁」**：agent 多来源结果只认先到者。
