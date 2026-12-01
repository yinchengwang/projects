---
project: infinity
feature: embedding-backends
title: Embedding 多后端实现
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py
    symbols: [SentenceTransformerPatched, _infinity_tokenizer, tokenize_lengths, mode_colbert, encode_core, encode_post]
  - path: libs/infinity_emb/infinity_emb/transformer/embedder/optimum.py
    symbols: [OptimumEmbedder, encode_pre, encode_post]
  - path: libs/infinity_emb/infinity_emb/transformer/utils_optimum.py
    symbols: [mean_pooling, cls_token_pooling, normalize, optimize_model, get_onnx_files]
  - path: libs/infinity_emb/infinity_emb/transformer/embedder/ct2.py
    symbols: [CT2SentenceTransformer, CT2Transformer, compute_type]
---
## 一句话职责

用同一套 pre/core/post 接口接入 SentenceTransformers（PyTorch）、ONNX Optimum、CTranslate2 与 Neuron 四种 embedding 后端。

## 机制是什么

**infinity 的 embedding 不是单一实现，而是「一个接口、多套算子」。**`SentenceTransformerPatched`（`sentence_transformer.py`）的 docstring 直白：「SentenceTransformer with .encode_core() and no microbatching」——**它把 HF 的 `SentenceTransformer` 拆开，让外层 `BatchHandler` 控制 batch，而不是 SentenceTransformers 自己的 microbatching**。

**第二个后端 `OptimumEmbedder`（`optimum.py`）走 ONNX Runtime**：`device_to_onnx(engine_args.device)` 把设备映射到 execution provider（CPU→OpenVINO/CPU、CUDA→ROCm/MIGraphX/CUDA、MPS→CoreML、auto→按可用性优先级选 TensorRT/CUDA/.../CPU）。`get_onnx_files` 在仓库文件里按 `quantize` 或 `model.onnx` 正则挑文件；`optimize_model` 用 `ORTOptimizer` 做 level 99 优化，把结果缓存到 `HUGGINGFACE_HUB_CACHE/infinity_onnx/<provider>/<model>` 下的 `_optimized.onnx`，**命中缓存直接跳过优化**，失败则 `logger.warning(...)` 退回未优化模型。

**第三个后端 `CT2SentenceTransformer`（`ct2.py`）继承 `SentenceTransformerPatched` 并替换第 0 个模块为 `CT2Transformer`**——docstring「Extension of sentence_transformers.SentenceTransformer using a CTranslate2 model for accelerated inference-only」。`CT2Transformer.__init__` 里 `logger.warning("deprecated: ct2 inference is deprecated and will be removed in the future.")`——**明确标记弃用**。

**第四个是 `NeuronOptimumEmbedder`（AWS Neuron）**，通过 `EmbedderEngine.neuron` 注册。

## 怎么实现的

**ST 后端构造时做四件事**：

1. `check_if_bettertransformer_possible` 决定是否 `attn_implementation="eager"`；
2. `loading_dtype` → `model_kwargs["torch_dtype"]`，`super().__init__(..., trust_remote_code=..., device=ls.device_placement)`；
3. `fm = self._first_module()`，**`self._infinity_tokenizer = copy.deepcopy(fm.tokenizer)`**——注释解释「make a copy of the tokenizer, to be able to could the tokens in another thread without corrupting the original」；
4. `mode_colbert` 判定：`if "colbert" in fm.auto_model.config.architectures[0].lower()`，ColBERT 模式关掉归一化并返回 token 级向量。

**`tokenize_lengths` 用 `_infinity_tokenizer.batch_encode_plus(..., add_special_tokens=False, truncation="longest_first")`**——**截断策略是 `longest_first`**，且注释掉的 `max_length=...model_max_length` 说明曾经试过显式上限。这条链路供 `BatchHandler._get_prios_usage` 按 token 数排优先级。

**`encode_core` 把特征搬到设备后 `self.forward(features)`，取 `out["sentence_embedding"].detach().cpu()`**；ColBERT 分支改为返回 `token_embeddings` + `attention_mask` 字典。`encode_post` 上 `@quant_embedding_decorator()`，默认 `normalize_embeddings=True` 时做 `torch.nn.functional.normalize(embeddings, p=2, dim=1)`，**L2 归一化让向量可直接做余弦相似度**。

**ONNX 后端 `encode_pre` 用 `self.config.max_position_embeddings` 作 max_length、`padding=True`、`truncation="longest_first"`，并把所有张量 `astype(np.int64)`**——注释「int64 is required for onnxruntime on Windows」。`encode_post` 按 `pooling_method` 选 `mean_pooling`（带 attention mask 的加权平均，`mask_sum` 用 `np.maximum(..., 1e-9)` 防除零）或 `cls_token_pooling`（`model_output[:, 0]`），最后 `normalize(...).astype(np.float32)`。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py`（169 行）定义 `SentenceTransformerPatched`（docstring「no microbatching」）、`_infinity_tokenizer = copy.deepcopy(...)`（注释「without corrupting the original」）、`mode_colbert`、`tokenize_lengths` 用 `truncation="longest_first"`、`encode_post` 带 `@quant_embedding_decorator()` 与 L2 归一化；`optimum.py`（112 行）`OptimumEmbedder.encode_pre` 用 `max_position_embeddings` 与 `astype(np.int64)`（注释「required for onnxruntime on Windows」）；`utils_optimum.py`（263 行）`mean_pooling` / `cls_token_pooling` / `normalize` / `optimize_model` / `get_onnx_files`；`ct2.py`（181 行）`CT2SentenceTransformer` / `CT2Transformer` / `compute_type`（含 deprecation 警告「will be removed in the future」）。

**架构推论：** 「复制 tokenizer 供并发 token 计数」说明 tokenize 被视作可能与推理并发的副作用操作——**「共享可变对象要复制隔离」**。
**架构推论：** 「no microbatching」把 batch 控制权交给外层调度器，换来的是**后端必须接受任意 batch 形状**；与动态 batching 是配套设计。
**架构推论：** 「ONNX 优化结果缓存到 HF cache」把昂贵的图优化从每次启动移到一次——**「编译产物要可缓存」**。
**架构推论：** 「CT2 标弃用仍保留」是兼容策略；**「弃用要有明确日志」**胜过静默保留。

而有一处主核明显更强：**infinity 的归一化/截断策略散落在各后端里，没有统一的可查询配置面**。**主核 `pg_settings.source` 能回答参数来源、`EXPLAIN ANALYZE` 能回答执行用了什么算子；这里要回答「这次用的是 mean 还是 cls 池化、截断到多少」只能读代码**——**「执行策略要能外显」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py` | `SentenceTransformerPatched` | PyTorch/ST 后端 |
| `libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py` | `_infinity_tokenizer` / `tokenize_lengths` | 并发安全的 token 计数与截断 |
| `libs/infinity_emb/infinity_emb/transformer/embedder/sentence_transformer.py` | `mode_colbert` / `encode_core` / `encode_post` | ColBERT 与归一化分支 |
| `libs/infinity_emb/infinity_emb/transformer/embedder/optimum.py` | `OptimumEmbedder` / `encode_pre` / `encode_post` | ONNX 后端 |
| `libs/infinity_emb/infinity_emb/transformer/utils_optimum.py` | `mean_pooling` / `cls_token_pooling` / `normalize` | 池化与归一化 |
| `libs/infinity_emb/infinity_emb/transformer/utils_optimum.py` | `optimize_model` / `get_onnx_files` | 图优化与文件选择 |
| `libs/infinity_emb/infinity_emb/transformer/embedder/ct2.py` | `CT2SentenceTransformer` / `CT2Transformer` / `compute_type` | CTranslate2 后端（弃用） |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Sentence Transformers 文档](https://www.sbert.net/docs/package_reference/SentenceTransformer.html)
- [ONNX Runtime Execution Providers](https://onnxruntime.ai/docs/execution-providers/)
- [Hugging Face Optimum 文档](https://huggingface.co/docs/optimum/index)

## 与主核 / AI 的关系

多后端实现与主核（多模态数据库内核 `engine/db/`）在「**同一操作在多实现间切换**」上同构。

**「一个接口四种后端」对应主核的访问方法（am）。** PG 同一表可用不同 `pg_am` 访问，主核同 modality 有多索引实现；infinity 同一 embed 可用 ST/ONNX/CT2/Neuron——**「接口固定、实现可换」**。
**「tokenizer 深拷贝」对应主核的 latch 锁。** 两者都防止共享可变状态在并发路径里被破坏；**「并发读共享对象要么加锁、要么复制」**。
**「L2 归一化让向量可直接比余弦」对应主核的 TOAST 与类型规范化。** 存储前统一格式，查询时少一次转换——**「归一化在写入侧做」**。
**「ONNX 优化缓存」对应主核的 `VACUUM FULL` 与预计算索引。** 把昂贵变换做一次、持久化结果——**「重活前置并缓存」**。
**「CT2 弃用仍保留」对应主核的旧顶层兼容入口。** 两种都靠日志/标记提醒迁移而不是硬删——**「兼容要有可见信号」**。

对 agent 工程最直接的价值有五条。其一，**「后端可插拔」**：agent 的模型调用抽象不要绑死一家。其二，**「共享可变对象要隔离」**：agent 的 tokenizer/客户端并发前先复制。其三，**「输出归一化前置」**：agent 工具返回统一格式，省掉下游转换。其四，**「昂贵准备要缓存」**：agent 的图优化/索引构建一次完成。其五，**「弃用要有日志」**：agent 旧工具下线前显式告警。
