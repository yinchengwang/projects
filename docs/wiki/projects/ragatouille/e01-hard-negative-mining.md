---
project: ragatouille
feature: hard-negative-mining
title: 硬负例挖掘
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/negative_miners/simpleminer.py
    symbols: [SimpleMiner, DenseModels, mine_hard_negatives, build_index, query_index, corpus_map]
  - path: ragatouille/negative_miners/base.py
    symbols: [HardNegativeMiner]
---
## 一句话职责

用一个小型稠密向量模型 + Voyager 向量索引，从检索结果的 10–100 名区间里挑「看起来很像正例但其实不是」的硬负例，供训练使用。

## 机制是什么

`HardNegativeMiner`（26 行）是 ABC，声明 `export_index` / `mine_hard_negatives` / `_mine` 三个方法。**它只描述「挖负例」这件事的接口，不绑定具体模型或索引**。

`SimpleMiner` 的 docstring 直接说明策略：**「Select the most appropriate, small-sized embedding model for the target language. And retrieve random negatives in the top 10-100 results. Strong baseline for quick, low-engineering hard negative mining.」**

`DenseModels` 是一个 Enum，按语言 × 尺寸映射 Hugging Face 模型：

- `en_small` / `en_base` / `en_large` → `BAAI/bge-{small,base,large}-en-v1.5`；
- `zh_*` → `thenlper/gte-*-zh`；
- `fr_*` → `OrdalieTech/Solon-embeddings-*-0.1`；
- `other_*` → `intfloat/multilingual-e5-*`。

构造时若 `language_code not in ["en", "zh", "fr"]` 就退化成 `"other"`，用 `f"{language_code}_{model_size}"` 拼出 Enum 成员名，再 `DenseModels[self.model_name].value` 取模型——**语言与尺寸的笛卡尔积用一个 Enum 表达，不支持的语言统一落到多语种模型**。默认 `min_rank = 10`、`has_index = False`。

## 怎么实现的

`build_index` 分三步：

1. 若 `len(collection) > 1000`，用 `model.start_multi_process_pool()` + `encode_multi_process()` 多进程编码，否则单进程 `model.encode(collection, batch_size=128)`；
2. 计算 `max_rank = min(110, int(len(collection) // 10))` 再 `min(max_rank, len(collection))`——**负例候选只取全集合前 10% 且最多 110 条**；
3. `storage_type = StorageDataType.Float32`，仅当 `len(collection) > 500000 and not force_fp32` 才用 `E4M3`——**大集合才降精度省内存**；用 `voyager.Index(Space.Cosine, num_dimensions=..., storage_data_type=...)` 建索引，`add_items(vectors=..., ids=..., num_threads=-1)`。

`corpus_map = {i: doc for i, doc in enumerate(collection)}` 把 Voyager 返回的整数 id 回连原文。

`mine_hard_negatives` 的入口逻辑：若 `has_index is False and collection is not None` 则现场建索引；字符串 query 走 `_mine`，列表走 `_batch_mine`。`_mine` 编码 query 后 `query_index(q_emb, top_k=self.max_rank)`，若结果多于 `min_rank` 则切片 `[min_rank:max_rank]`——**跳过 top 10 的最相似结果（太像正例，可能是假负例），取 10 名之后的段落作为硬负例**。

`_batch_mine` 用 `tqdm` 逐 query 编码再切片，注释写「Separate function to parallelise later on」——**并行化是留白，未实现**。`query_index` 用 `k=min(top_k, voyager_index.__len__())` 防止越界。

## 关键取舍

**源码事实：** `ragatouille/negative_miners/simpleminer.py`（163 行）的 `SimpleMiner` docstring 原文「retrieve random negatives in the top 10-100 results」；`build_index` 里 `self.max_rank = min(110, int(len(collection) // 10))`；`_mine` 里 `if len(query_results) > self.min_rank: query_results = query_results[self.min_rank : self.max_rank]`；`_batch_mine` 的注释「Separate function to parallelise later on」。`base.py`（26 行）只有 ABC 声明。

**架构推论：** 用独立的稠密模型（不是 ColBERT 本身）挖负例，避免「自己挖给自己」的同质化偏差；代价是多引入一个 sentence-transformers 依赖。

**架构推论：** 跳过 top 10 是防止「假负例」（检索排名最高的可能其实相关），**这是训练数据质量的关键经验规则**。

**架构推论：** `min_rank` 默认 10 但 `TrainingDataProcessor.process_raw_data` 会用 `hard_negative_minimum_rank` 覆盖它——**参数在训练器与 miner 之间传递，容易漂移**。

**而有一处主核明显更强：**主核向量模态明确把「量化」列为正交优化、把 HNSW 索引设计成可重建（`MODALITIES.md` §5），而 `SimpleMiner.build_index` 的 Voyager 索引**只在内存里、默认不落盘**（`save_index=False`），每次训练都要重建，没有索引复用或状态视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/negative_miners/base.py` | `HardNegativeMiner` | 负例挖掘 ABC |
| `ragatouille/negative_miners/simpleminer.py` | `SimpleMiner` | 默认实现 |
| `ragatouille/negative_miners/simpleminer.py` | `DenseModels` | 语言×尺寸模型表 |
| `ragatouille/negative_miners/simpleminer.py` | `build_index` | Voyager 索引构建 |
| `ragatouille/negative_miners/simpleminer.py` | `mine_hard_negatives` / `query_index` | 10–100 名区间采样 |
| `ragatouille/negative_miners/simpleminer.py` | `corpus_map` | id→原文回连 |

## 参考

- [RAGatouille 源码：negative_miners/simpleminer.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/negative_miners/simpleminer.py)
- [Voyager 向量索引仓库](https://github.com/spotify/voyager)
- [SentenceTransformers 文档](https://www.sbert.net/)

## 与主核 / AI 的关系

硬负例挖掘与主核（多模态数据库内核 `engine/db/`）在「**用一个索引去生成另一个流程的输入**」这个问题上同构。

**其一，独立稠密模型对应不同 ANN 后端。** `SimpleMiner` 用 Voyager + bge/gte/e5，而主检索引擎用 ColBERT/PLAID——**两条检索路径服务不同目的**，对应主核向量模态 HNSW 与其他检索路径的并存（`MODALITIES.md` §5）。

**其二，min_rank 切片对应过滤下推。** 跳过 top 10 再取后续结果，与主核「ANN 给超集 + 执行器过滤」同构（`MODALITIES.md` §5）——**先拿候选，再按业务规则筛**。

**其三，索引可导出对应可持久化对象。** `export_index` 存在但默认 `save_index=False`，对应主核向量索引页可落盘/可重建（`MODALITIES.md` 坑 M3-6）。

**其四，语言路由对应模态路由。** `DenseModels` 按语言选模型，与主核按模态分发到不同 AM 同构——**入口统一、实现分流**。

**但有一处主核明显更强：资源与状态可观测。** 主核有 `db_vec_knn` 的页读数基准、索引常驻内存估算（约 93.3 MB，`MODALITIES.md` §5）；Voyager 索引大小、构建耗时、召回质量在 ragatouille 里都没有统计。

对 agent 工程最直接的价值有五条。其一，**「用独立模型生成训练信号」**：agent 的数据增强别只靠自身输出。其二，**「跳过最相似结果以防假负例」**：agent 构造对比样本要防标签噪声。其三，**「语言/领域路由表要显式」**：agent 的多模型选择要可枚举。其四，**「索引默认不落盘要说明代价」**。其五，**「负例范围要可配置且可审计」**：agent 训练数据的质量决定上限。
