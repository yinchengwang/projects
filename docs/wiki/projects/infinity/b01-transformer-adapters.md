---
project: infinity
feature: transformer-adapters
title: Transformer 统一适配器接口
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/transformer/abstract.py
    symbols: [BaseTransformer, BaseEmbedder, BaseCrossEncoder, encode_pre, encode_core, encode_post, run_warmup]
---
## 一句话职责

用 `BaseTransformer` 定义所有模型后端必须实现的 pre / core / post 三段接口，并用 `capabilities` 集合声明能力。

## 机制是什么

**infinity 的模型适配器核心是「把一次推理切成三段」**——`BaseTransformer`（`abstract.py` 的 ABC）声明四个抽象方法：

- `encode_pre`: docstring「takes care of the tokenization and feature preparation」；
- `encode_core(features)`: docstring「runs plain inference, on cpu/gpu」；
- `encode_post`: docstring「postprocessing of the inference」；
- `tokenize_lengths(sentences)`: docstring「gets the lengths of each sentences according to tokenize/len etc.」；
- `warmup(batch_size, n_tokens)`: 返回「embeddings per second, inference time, and a log message」。

**这个切分不是装饰，而是与 `ModelWorker` 的三条线程一一对应**：`_preprocess_batch` 调 `encode_pre`、`_core_batch` 调 `encode_core`、`_postprocess_batch` 调 `encode_post`。**接口形状直接决定了流水线形状**——这是全项目最重要的架构约束。

**第二个机制是「能力集合」**。`BaseTransformer.capabilities: set[ModelCapabilites] = set()` 是空集；子类各自覆盖：`BaseEmbedder.capabilities = {"embed"}`、`BaseTIMM = {"embed", "image_embed"}`、`BaseAudioEmbedModel = {"embed", "audio_embed"}`、`BaseClassifer = {"classify"}`、`BaseCrossEncoder = {"rerank"}`。`ModelCapabilites` 是 `Literal["embed", "rerank", "classify", "image_embed", "audio_embed"]`。**`BatchHandler.embed/rerank/...` 开头都检查 `"embed" not in self.capabilities` 再抛 `ModelNotDeployedError`**——能力声明是运行时校验依据，不是文档。

**第三个机制是 `run_warmup`**——它不是某个后端的方法，而是模块级函数，用 `perf_counter` 在四个点打时间戳：tokenize 前、`encode_pre` 后、`encode_core` 后、`encode_post` 后，拼出含「ms tokenization / ms inference / ms post-processing / ms total / embeddings/sec」的 `analytics_string`，返回 `(emb_per_sec, inference_time - tokenization_time, analytics_string)`。**所有子类的 `warmup` 都构造示例输入后调用它**，保证计时口径一致。

## 怎么实现的

**继承层次是一条清晰的类型树**：`BaseTransformer` → `BaseEmbedder` → `BaseTIMM` / `BaseAudioEmbedModel`；`BaseTransformer` → `BaseClassifer`；`BaseTransformer` → `BaseCrossEncoder`。`BaseTypeHint` 是这六类的 `Union`，`BatchHandler.model_replicas` 就是这个联合类型的列表。

**各子类的 `warmup` 构造不同的示例输入**：`BaseEmbedder` 用 `["warm " * n_tokens] * batch_size` 的 `EmbeddingSingle`；`BaseTIMM` 用一半文本 + 一半 128x128 白色 PIL 图，`random.shuffle(inp)` 后跑；`BaseClassifer` 用 `PredictSingle`；`BaseCrossEncoder` 用 `ReRankSingle(query=s, document=s)`。`BaseAudioEmbedModel` 的音频 warmup 是 TODO（列表里只放文本），注释里写着 `# TODO: warmup for audio`——**「能力声明与 warmup 覆盖度不完全一致」是真实边界**。

**`encode_post` 的量化钩子**：`BaseCrossEncoder.encode_post` 上直接加 `@quant_embedding_decorator()`；`BaseEmbedder.encode_post` 的签名里有 `skip_quanitzation=True`（原文拼写如此）。**量化逻辑以装饰器形式切入后处理**，而不是塞进每个后端。

**`BaseEmbedder.embedding_dtype` 属性返回 `self.engine_args.embedding_dtype`**——把量化精度配置从引擎参数传进适配器，装饰器据此决定是否量化。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/transformer/abstract.py`（250 行）定义 `class BaseTransformer(ABC)`（四个 `encode_pre` / `encode_core` / `encode_post` / `tokenize_lengths` 抽象方法，docstring 分别为 tokenization / plain inference / postprocessing / lengths）、`capabilities: set[ModelCapabilites] = set()`，`BaseEmbedder` / `BaseCrossEncoder` / `BaseClassifer` / `BaseTIMM` / `BaseAudioEmbedModel` 各自覆盖能力集合，模块级 `run_warmup` 用四个 `perf_counter` 点拼 `analytics_string`。

**架构推论：** 「三段接口」把模型适配与调度解耦，换来的是**所有后端必须按这个形状写**——这是有意的「窄腰」设计。
**架构推论：** 「能力集合做运行时校验」比 `isinstance` 分支更灵活，但集合声明与真实能力可能漂移（音频 warmup TODO 就是例子）。
**架构推论：** 「统一 warmup 口径」让不同后端的吞吐可比；**「测量协议要统一」**才能做跨后端 benchmark。
**架构推论：** 「量化用装饰器切入 encode_post」避免每个后端重复实现，但把量化时机绑定到 post 阶段——**横切逻辑要有固定切点**。

而有一处主核明显更强：**infinity 的能力集合是静态声明，无法查询「当前实例实际支持什么」的动态证据**。`capabilities` 是类属性；**主核 `pg_proc.prokind` / `pg_am` / `EXPLAIN` 能从系统表与执行路径回答「有哪些函数、哪些访问方法、这次用了哪个」**——**「声明的能力要有运行时证据」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `BaseTransformer` | 三段推理抽象基类 |
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `BaseEmbedder` | embed 能力与 dtype 属性 |
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `BaseCrossEncoder` | rerank 能力与量化装饰器 |
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `encode_pre` / `encode_core` / `encode_post` | 三段接口 |
| `libs/infinity_emb/infinity_emb/transformer/abstract.py` | `run_warmup` | 统一预热计时协议 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Python `abc` 抽象基类文档](https://docs.python.org/3/library/abc.html)
- [Sentence Transformers 文档](https://www.sbert.net/)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

适配器接口与主核（多模态数据库内核 `engine/db/`）在「**用统一接口收编异构实现**」上同构。

**「pre/core/post 三段」对应主核的分层门禁。** 主核 L0 common / L1 storage / L2 index / L4 modalities 各司其职，依赖单向；infinity 的三段线程也只允许 `encode_pre → encode_core → encode_post` 单向流动——**「流水线各段职责单一」**。
**「capabilities 集合做校验」对应主核的模态能力声明。** 主核每种模态有自己的 `db_<模态>_<动作>` API 前缀；infinity 用 `{"embed", "rerank", ...}` 声明——**「能力要在接口层显式标注」**。
**「统一 warmup 计时」对应主核的 `EXPLAIN ANALYZE`。** 两者都以实测毫秒数校准上层决策。
**「量化装饰器切入 post」对应主核的 TOAST。** TOAST 在存储层透明压缩/解压，上层 SQL 不感知；量化在 post 阶段透明压缩向量——**「压缩切在固定层」**。
**「能力声明与实现漂移」对应主核的 `pg_index.indisvalid`。** 主核用有效性标记区分「声明存在」与「可用」；infinity 缺这层——**这是差距**。

对 agent 工程最直接的价值有五条。其一，**「窄腰接口」**：agent 的工具统一成 `prepare/call/postprocess` 三段。其二，**「能力显式声明」**：agent 工具注册时声明能力标签。其三，**「统一计时协议」**：agent 对所有工具用同一套 warmup 口径。其四，**「横切逻辑用装饰器固定切点」**：agent 的日志/量化/重试不要散落。其五，**「声明要有运行时证据」**：agent 工具「支持」与「当前可用」要分开。
