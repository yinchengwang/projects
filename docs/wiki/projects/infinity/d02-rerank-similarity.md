---
project: infinity
feature: rerank-similarity
title: 重排与相似度计算
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/inference/batch_handler.py
    symbols: [rerank, RerankReturnType]
  - path: libs/infinity_emb/infinity_emb/transformer/crossencoder/torch.py
    symbols: [CrossEncoderPatched, encode_pre, encode_core, truncation]
  - path: libs/infinity-v3/router/src/http/server.rs
    symbols: [similarity_inner, SimilarityRequest, f32::cosine]
---
## 一句话职责

把 query–document 对送进 cross-encoder 打分、做 sigmoid 与排序；V3 Rust 侧另提供基于嵌入余弦距离的 /similarity 端点。

## 机制是什么

**rerank 与 embedding 是两种不同范式**：embedding 把文本映射成向量再用向量相似度间接比较，rerank 直接把 `(query, document)` 对送进 cross-encoder 输出一个相关性分数。infinity 两者都支持。

**`BatchHandler.rerank` 的后处理链**（`batch_handler.py`）：

1. 检查 `"rerank" not in self.capabilities` → `ModelNotDeployedError`；
2. `rerankables = [ReRankSingle(query=query, document=doc) for doc in docs]`；
3. `scores, usage = await self._schedule(rerankables)`；
4. **若 `not raw_scores`，做 `scores = 1 / (1 + np.exp(-np.array(scores)))`（sigmoid）**——docstring 明说「return raw scores instead of sigmoid」；
5. 组装 `RerankReturnType(relevance_score=scores[i], index=i, document=docs[i])`（`@dataclass(kw_only)`）；
6. `results = sorted(results, key=lambda x: x.relevance_score, reverse=True)`；
7. `top_n` 有效时 `results[:top_n]`——docstring「if top_n is None, <= 0 or out of range, all scores are returned」。

**`CrossEncoderPatched`（`crossencoder/torch.py`）的 docstring 与 ST 后端对称**：「CrossEncoder with .encode_core() and no microbatching」。`encode_pre` 把输入对 `texts = [[t[0].strip(), t[1].strip()] ...]`，再 `self.tokenizer(texts, padding=True, truncation="longest_first", return_tensors="pt")`——**截断策略与 embedding 一致**。`encode_core` 取 `self.model(**features, return_dict=True)["logits"]`，`encode_post` 把 logits flatten 成 `float32` numpy 数组（**不做 sigmoid，sigmoid 在 BatchHandler 层**）。

**`f32::cosine` 出现在 V3 Rust 的 `router/src/http/server.rs`**：这里有一个独立的 `/similarity` 端点（`similarity_inner`）。它把 `source_sentence` + `sentences` 拼成一次 embed 请求（`normalize: false`），用 `1.0 - f32::cosine(source, candidate)` 得到余弦距离。

## 怎么实现的

**`similarity_inner`（V3）有一串显式校验**：

- `if info.is_multi_vector()` → 返回错误「Multi-vector embeddings require late-interaction scoring」（**多向量模型不走简单余弦**）；
- `if req.inputs.sentences.is_empty()` → `ErrorType::Empty` + metrics counter `infinity_request_failure`；
- `batch_size = req.inputs.sentences.len() + 1`，若 `> info.max_client_batch_size` → `ErrorType::Validation` + counter（**+1 是 source 本身**）；
- 把输入转成 `EmbedRequest { encoding_format: Float, normalize: false, dimensions: None, truncate: parameters.truncate, ... }`，调 `embed_inner` 得到 embeddings；
- `let Embedding::Float(source) = &embeddings[0] else { unreachable!() }`——**只接受 float 嵌入**；
- `(1..batch_size).map(|i| 1.0 - f32::cosine(source, candidate).unwrap() as f32).collect()`。

**注意 `normalize: false`**：既然余弦相似度本身会消除模长，端点不做归一化，直接把原始向量喂给 `f32::cosine`。这与 embedding 端点默认 `normalize=True` 不同。

**`RerankInput` 与 `ReRankResult` 在 pymodels 里定义**：`raw_scores` / `top_n` / `return_documents` 等字段从 HTTP 请求透传到 `BatchHandler.rerank` 与 `ReRankResult.to_rerank_response`（见 D01 页）。**V2 Python 服务端没有 similarity 端点**——`infinity_server.py` 只有 embeddings / rerank / classify / models / health；similarity 是 V3 Rust router 特有的能力。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/inference/batch_handler.py`（625 行）`rerank` 方法：`scores = 1 / (1 + np.exp(-np.array(scores)))`（`raw_scores=False` 默认 sigmoid）、`RerankReturnType(relevance_score=..., index=..., document=...)`、`sorted(..., reverse=True)`、`top_n` 切片；`crossencoder/torch.py`（123 行）`CrossEncoderPatched`（docstring「no microbatching」）、`encode_pre` 用 `truncation="longest_first"`、`encode_core` 取 `["logits"]`、`encode_post` 只做 flatten；`libs/infinity-v3/router/src/http/server.rs`（3694 行）`similarity_inner` 的 multi-vector 拒绝、空输入/批量校验、`normalize: false`、`1.0 - f32::cosine(...)`。

**架构推论：** 「sigmoid 放在 BatchHandler 而非模型后端」让不同 cross-encoder 后端的输出口径统一——**「后处理归调度层」**。
**架构推论：** 「rerank 按 index 回带原文」让调用方能对上输入顺序，即便结果已重排——**「重排不丢原位置」**。
**架构推论：** 「V3 similarity 拒绝多向量模型」说明简单余弦不适用于 late-interaction 场景——**「简化算法要明确适用边界」**。
**架构推论：** 「similarity 复用 embed_inner」避免重复实现向量化路径——**「能力组合优于重复造轮子」**。

而有一处主核明显更强：**V3 的 similarity 在 Rust 侧实现，但 V2 Python 侧没有对应端点，两份服务能力不一致**。**主核 `engine/db/` 的向量索引/相似度算子有统一入口，`EXPLAIN` 能展示用了哪个算子；infinity 要回答「similarity 走哪条路径」必须知道部署的是 V2 还是 V3**——**「同一能力跨版本要有一致语义」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `rerank` | 分数 sigmoid、排序与 top_n |
| `libs/infinity_emb/infinity_emb/inference/batch_handler.py` | `RerankReturnType` | 带 index 的结果结构 |
| `libs/infinity_emb/infinity_emb/transformer/crossencoder/torch.py` | `CrossEncoderPatched` | cross-encoder 适配器 |
| `libs/infinity_emb/infinity_emb/transformer/crossencoder/torch.py` | `encode_pre` / `encode_core` / `encode_post` | 截断、前向、logits 展平 |
| `libs/infinity-v3/router/src/http/server.rs` | `similarity_inner` | V3 相似度端点 |
| `libs/infinity-v3/router/src/http/server.rs` | `SimilarityRequest` / `f32::cosine` | 请求结构与余弦距离 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [Sentence Transformers CrossEncoder 文档](https://www.sbert.net/docs/package_reference/cross_encoder.html)
- [Cohere Rerank API 文档](https://docs.cohere.com/reference/rerank)
- [向量相似度度量综述](https://en.wikipedia.org/wiki/Cosine_similarity)

## 与主核 / AI 的关系

rerank 与相似度计算与主核（多模态数据库内核 `engine/db/`）在「**相关性如何定义与计算**」上同构。

**「cross-encoder 直接评分」对应主核的精确匹配算子。** 不经过向量近似、逐对计算——**「精度换成本」**。
**「sigmoid 归一到 0-1」对应主核的类型规范化。** 把不同后端的 logits 统一成可比分数——**「输出归一化在入口统一」**。
**「保留 index 回带原文」对应主核的 MVCC 可见性。** 结果集保留原始元组身份，即便顺序变了——**「结果要可溯源」**。
**「V3 复用 embed_inner 算相似度」对应主核的算子复用。** 同一向量化路径服务不同上层操作——**「算子共享」**。
**「多向量拒绝」对应主核的 `EXPLAIN` 算子选择。** 不同数据形态走不同算子——**「算法适用边界要明确」**。

对 agent 工程最直接的价值有五条。其一，**「精排与向量召回分工」**：agent 检索用 embedding、精排用 cross-encoder。其二，**「后处理归调度层」**：agent 不同模型的分数统一归一。其三，**「重排不丢原位」**：agent 结果保留输入索引。其四，**「算法边界写进校验」**：agent 不适用的输入提前拒绝。其五，**「能力跨版本要一致」**：agent 多版本服务要统一语义。
