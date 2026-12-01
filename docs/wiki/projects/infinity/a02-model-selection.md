---
project: infinity
feature: model-selection
title: 模型类型判定与副本选择
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/inference/select_model.py
    symbols: [get_engine_type_from_config, select_model]
  - path: libs/infinity_emb/infinity_emb/transformer/utils.py
    symbols: [EmbedderEngine, RerankEngine, PredictEngine, ImageEmbedEngine, AudioEmbedEngine]
---
## 一句话职责

启动时读取模型的 `config.json`，自动判定它是 embedding / rerank / 分类 / 图像 / 音频模型，并按设备策略实例化若干副本。

## 机制是什么

**infinity 的「模型适配」不是让调用方选类型，而是从模型文件自己推断。**`get_engine_type_from_config` 的 docstring 原文：「resolved the class of inference engine path from config.json of the repo.」

**判定逻辑是一条有序的 if 链**（`select_model.py`）：

1. 若 `engine_args.engine in [InferenceEngine.debugengine]`，直接返回 `EmbedderEngine.from_inference_engine(...)`（调试后端跳过下载）；
2. 否则找 `config.json`：模型路径是目录就 / `config.json`；否则用 `hf_hub_download(model_name_or_path, revision=..., filename="config.json")` 从 HF 下载；
3. `any("SequenceClassification" in arch for arch in config.get("architectures", []))`：若是序列分类，再看 `id2label`——**`len(id2label) < 2` 判为 rerank，否则判为 classify（PredictEngine）**；
4. `config.get("vision_config")` 存在 → 图像；
5. `config.get("audio_config")` 且 `model_type` 含 `"clap"` → 音频；
6. 兜底 → embedding。

**「用 id2label 数量区分 rerank 与分类」是整个判定里最巧的一条**：cross-encoder 做相关性打分时标签只有 1 个（或无意义占位 `{"0": "dummy"}`），而情感分类有多个标签。这是**从模型元数据反推任务语义**，不依赖用户传 `task` 参数。

**第二个函数是 `select_model`**——docstring「based on engine args, fully instantiates the Engine.」。它先调 `get_engine_type_from_config` 得到一个**未加载的枚举值**，再对每个 `device_map in engine_args._loading_strategy.device_mapping` 复制一份 args、设置 `device_placement`，再 `unloaded_engine.value(engine_args=engine_args_copy)` 实例化。**一个模型 → N 个设备副本**。

## 怎么实现的

**引擎类型用 Enum 做「后端注册表」**（`transformer/utils.py`）：`EmbedderEngine` 枚举值有 `torch = SentenceTransformerPatched`、`ctranslate2 = CT2SentenceTransformer`、`optimum = OptimumEmbedder`、`neuron = NeuronOptimumEmbedder`、`debugengine = DummyTransformer`；`RerankEngine` 有 `torch = CrossEncoderTorch`、`optimum = OptimumCrossEncoder`；另有 `PredictEngine`、`ImageEmbedEngine`、`AudioEmbedEngine`。**每个枚举都提供 `from_inference_engine(engine)` 静态方法做字符串/枚举到具体类的映射**，未支持组合抛 `NotImplementedError(f"... for {engine} not implemented")`。

**副本加载循环里的 warmup 很讲究**（`select_model.py`）：默认 `min_inference_t = max_inference_t = 4e-3`；若 `engine_args.model_warmup`，先做 1 token / batch=1 的 10 次 warmup 取最小耗时作为 `min_inference_t`，再做 1 token / full batch 与 512 token / full batch 各一次，取最大耗时作为 `max_inference_t`，并打印「model warmed up, between X-Y embeddings/sec at batch_size=...」。`TODO: Can be parallelized` 注释说明**副本加载目前是串行的**。

**`Path(engine_args.model_name_or_path).is_dir()` 是本地路径与 HF 仓库的分水岭**：本地目录直接读 `config.json`，否则联网下载。这条判断让同一套代码同时支持离线目录与在线模型 ID。

**`assert len(engine_replicas) > 0, "No engine replicas were loaded"` 保证不会返回空副本集**；返回三元组 `(engine_replicas, min_inference_t, max_inference_t)` 给 `AsyncEmbeddingEngine.__init__`，后者把副本交给 `BatchHandler`。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/inference/select_model.py`（113 行）定义 `get_engine_type_from_config`（docstring「resolved the class of inference engine path from config.json of the repo」，按 `SequenceClassification` → `id2label` 长度 → `vision_config` → `audio_config`/`clap` → fallback 的顺序判定）、`select_model`（`TODO: Can be parallelized` 的串行副本循环、1/512 token warmup、`assert len(engine_replicas) > 0`）；`libs/infinity_emb/infinity_emb/transformer/utils.py`（113 行）用 `EmbedderEngine` / `RerankEngine` / `PredictEngine` / `ImageEmbedEngine` / `AudioEmbedEngine` 五个 Enum 做后端注册表，各自 `from_inference_engine` 对不支持组合抛 `NotImplementedError`。

**架构推论：** 「从 config.json 推断任务」免去用户传 task 参数，但把正确性绑死在 HF config 的字段约定上；**「元数据驱动要写明优先级」**，判定顺序就是隐式契约。
**架构推论：** 「`id2label` 数量区分 rerank 与分类」是轻量启发式，遇到非标准标签数会误判；**「启发式要有兜底与显式覆盖入口」**。
**架构推论：** 「副本加载串行 + `TODO` 并行化」说明启动延迟随 GPU 数量线性增长；**「已知瓶颈要留标记」**胜过悄悄忽略。
**架构推论：** 「Enum 当注册表」让后端列表静态可枚举，比字符串 import 更安全。

而有一处主核明显更强：**infinity 的引擎类型无法在运行时查询来源与判定依据**。`get_engine_type_from_config` 判定完只返回类，不保留「为什么判成 rerank」的证据；**主核 `pg_settings.source` 能回答配置来源、`pg_type` 是可查询的系统表、`EXPLAIN` 能展示选择结果**——**「选择结果与其依据都要可观测」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/inference/select_model.py` | `get_engine_type_from_config` | 从 config.json 判定任务类型 |
| `libs/infinity_emb/infinity_emb/inference/select_model.py` | `select_model` | 按设备映射实例化副本并 warmup |
| `libs/infinity_emb/infinity_emb/transformer/utils.py` | `EmbedderEngine` | embedding 后端注册表 |
| `libs/infinity_emb/infinity_emb/transformer/utils.py` | `RerankEngine` | rerank 后端注册表 |
| `libs/infinity_emb/infinity_emb/transformer/utils.py` | `PredictEngine` / `ImageEmbedEngine` / `AudioEmbedEngine` | 分类/图像/音频后端 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Hugging Face config.json 文档](https://huggingface.co/docs/transformers/main/en/model_doc/auto)
- [Sentence Transformers CrossEncoder 文档](https://www.sbert.net/docs/package_reference/cross_encoder.html)
- [PostgreSQL `pg_settings` 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

`select_model` 与主核（多模态数据库内核 `engine/db/`）在「**如何根据元数据选择执行路径**」上同构。

**「从 config.json 推断类型」对应主核的类型解析与 `pg_type`。** PG 从系统表读到类型 OID 再选输入函数；infinity 从配置字段推断引擎类——**「元数据决定执行路径」**。
**「枚举注册表」对应主核的 `pg_am` 访问方法表。** 两者都把可插拔后端做成可枚举集合；**「后端要能被列举」**。
**「判定的 if 链优先级」对应主核 planner 的规则优先级。** PG 按规则匹配选索引/连接策略；infinity 按字段顺序选引擎——**「优先级就是隐式策略」**。
**「多设备副本」对应主核的 `COPY` / 并行 worker。** 一个逻辑任务被拆到多个执行单元；**「并行度来自资源拓扑」**。
**「warmup 计时」对应主核的 `EXPLAIN ANALYZE`。** 两者都用实测时间校准执行参数（前者定 `batch_delay`，后者定代价模型）——**「用测量而非猜测驱动调度」**。

对 agent 工程最直接的价值有五条。其一，**「元数据驱动选择」**：agent 从工具描述推断能力，而非硬编码分支。其二，**「注册表用枚举」**：agent 的后端/工具列表要可枚举。其三，**「启发式要有兜底」**：agent 的意图识别要保留显式覆盖入口。其四，**「启动期预热并计时」**：agent 工具首次调用前做 warmup。其五，**「判定依据要可追溯」**：agent 选择某工具时要能说明原因。
