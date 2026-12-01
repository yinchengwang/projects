---
project: ragatouille
feature: in-memory-rerank
title: 无索引内存检索与重排
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/models/colbert.py
    symbols: [_set_inference_max_tokens, _index_free_retrieve, _encode_index_free_queries, _encode_index_free_documents, rank, encode, search_encoded_docs, clear_encoded_docs]
  - path: ragatouille/RAGPretrainedModel.py
    symbols: [rerank, encode, search_encoded_docs, clear_encoded_docs]
  - path: ragatouille/integrations/_langchain.py
    symbols: [RAGatouilleLangChainCompressor, compress_documents, relevance_score]
---
## 一句话职责

不建 Faiss/PLAID 索引，直接在内存里编码一批临时文档，用 MaxSim 做 Top-k 重排；文档多时明确警告性能退化。

## 机制是什么

这是 ColBERT 的「index-free use」路径。`RAGPretrainedModel` 暴露三个入口：

- `rerank(query, documents, k=10, zero_index_ranks=False, bsize="auto")`：临时重排，docstring 写「Encode documents and rerank them in-memory. Performance degrades rapidly with more documents」；
- `encode(documents, bsize="auto", document_metadatas=None, verbose=True, max_document_length="auto")`：只编码、留在内存；
- `search_encoded_docs(query, k=10, bsize=32)` 与 `clear_encoded_docs(force=False)`：查内存编码 / 清理。

`ColBERT` 侧对应 `rank` / `encode` / `search_encoded_docs` / `clear_encoded_docs`，底层统一走 `_index_free_retrieve` → `_index_free_search` → `_colbert_score`（MaxSim）。**这条路径完全绕过 `model_index`，因此不需要 `index_name`、不需要落盘**。

## 怎么实现的

`_set_inference_max_tokens`（498–529 行）决定文档最大 token 数：

- `max_tokens="auto"` → 取 `base_model_max_tokens`；
- 显式值 > `base_model_max_tokens` → 先钳到上限，再按文档 90 分位长度估算：`percentile_90 = np.percentile([len(x.split(" ")) for x in documents], 90)`，`max_tokens = min(math.floor((math.ceil((percentile_90 * 1.35) / 32) * 32) * 1.1), base_model_max_tokens)`，再 `max(256, max_tokens)`。**1.35 是词到 token 的经验系数，32 是对齐粒度**；
- 若结果 > 300，打印警告「Your documents are roughly N tokens long at the 90th percentile! This is quite long and might slow down reranking!」；
- 最后同步改 `inference_ckpt.colbert_config.max_doclen` 与 `inference_ckpt.doc_tokenizer.doc_maxlen`，并用 `inference_ckpt_len_set = True` 保证**只设一次**。

`_index_free_retrieve` 有三道护栏：

1. `k > len(documents)` → 打印「k value cannot be larger than the number of documents! aborting...」并 `return None`；
2. `len(documents) > 1000` → 警告内存重排没为大集合优化，建议建索引；
3. `len(set(documents)) != len(documents)` → 警告有重复文档，会拖慢计算且结果变差。

`_encode_index_free_queries` 把 query 的 `maxlen` 设为 `max(min(maxlen, base_model_max_tokens), 32)`，用 `inference_ckpt.queryFromText` 编码并 `unsqueeze(0)`。`_encode_index_free_documents` 的 `bsize="auto"` 在 doc_maxlen > 512 时按 2 的幂次动态缩小 batch，并打印 `BSIZE:`。

`encode` 把 encodings 用 `torch.zeros` 补齐到 `doc_tokenizer.doc_maxlen`，把 mask 用 `-inf` 补齐到 `colbert_config.max_doclen`，然后维护 `in_memory_collection` / `in_memory_metadata` / `in_memory_embed_docs` / `doc_masks` 四个字段（有则 `torch.cat` 追加，无则初始化）。`clear_encoded_docs(force=False)` 默认 `time.sleep(10)` 给用户反悔窗口，再 `del` 这四个字段和 `inference_ckpt_len_set`。

`RAGatouilleLangChainCompressor.compress_documents` 把 LangChain `Document` 列表转成 `page_content` 文本，调 `model.rerank`，再按 `result_index` 回原 Document，把分数写进 `metadata["relevance_score"]`。

## 关键取舍

**源码事实：** `ragatouille/models/colbert.py` 的 `_index_free_retrieve` 原文有三条检查：「k value cannot be larger than the number of documents! aborting...」「Please note ranking in-memory is not optimised for large document counts!」「WARNING! Your documents have duplicate entries!」；`clear_encoded_docs` 打印「All in-memory encodings will be deleted in 10 seconds, interrupt now if you want to keep them!」并 `time.sleep(10)`。`RAGPretrainedModel.rerank` 的 docstring 写「Performance degrades rapidly with more documents」。

**架构推论：** 无索引路径省去建索引成本，适合小集合/临时重排；作者用 1000 条阈值把边界写清楚，而不是让调用者踩坑。

**架构推论：** 90 分位 + 1.35 系数 + 32 对齐 + `max(256, ...)` 是一套经验公式，注释说明它可能影响速度但不影响正确性。

**架构推论：** `clear_encoded_docs` 的 10 秒延迟是「破坏性操作要留反悔窗口」的交互设计，代价是清理固定慢 10 秒。

**而有一处主核明显更强：**主核向量模态把 ANN 页读数与暴力扫做基准对比（`MODALITIES.md` M2 的 IO 可证要求），ragatouille 只给出「> 1000 条会慢」的定性警告，**没有「多慢」的量化指标，调用者无法决定该建索引还是内存重排**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/models/colbert.py` | `_set_inference_max_tokens` | 90 分位动态定长 |
| `ragatouille/models/colbert.py` | `_index_free_retrieve` | 三道护栏 |
| `ragatouille/models/colbert.py` | `_encode_index_free_queries` / `_encode_index_free_documents` | 内存编码 |
| `ragatouille/models/colbert.py` | `rank` / `encode` | 重排/编码入口 |
| `ragatouille/models/colbert.py` | `search_encoded_docs` / `clear_encoded_docs` | 内存查询与清理 |
| `ragatouille/RAGPretrainedModel.py` | `rerank` / `encode` | 门面重排入口 |
| `ragatouille/integrations/_langchain.py` | `RAGatouilleLangChainCompressor` | LangChain 重排适配 |

## 参考

- [RAGatouille 示例：index-free use](https://github.com/AnswerDotAI/RAGatouille/blob/main/examples/06-index_free_use.ipynb)
- [RAGatouille 源码：models/colbert.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/models/colbert.py)
- [LangChain DocumentCompressor 文档](https://python.langchain.com/docs/concepts/retrievers/)

## 与主核 / AI 的关系

无索引内存重排与主核（多模态数据库内核 `engine/db/`）在「**同一查询在索引路径与暴力路径之间怎么选**」这个问题上同构。

**其一，两条执行路径。** 主核有规则 CBO 在索引扫描与全表扫之间选（`PLAN-v1.1.md` 步骤 4）；ragatouille 把选择权交给调用者（`search` vs `rerank`），**没有优化器自动选路**。

**其二，阈值警告对应代价模型。** `> 1000 条` 警告对应主核 `nrows_est` 驱动的 CBO——**两边都靠规模阈值判断路径，但主核把估算写进 EXPLAIN**。

**其三，90 分位定长对应统计信息维护。** `_set_inference_max_tokens` 按数据分布定 max_tokens，对应主核 `reltuples` 由 VACUUM/ANALYZE 校准（`PLAN-v1.1.md`）——**统计驱动参数，但 ragatouille 每次临时算、不持久化**。

**其四，清理的反悔窗口对应事务回滚。** `clear_encoded_docs` 留 10 秒中断，与 PG 的 DDL 谨慎策略同构——**破坏性操作要有确认/回滚路径**。

**但有一处主核明显更强：IO 可证。** 主核 M2 要求核心查询页读数远小于全扫，并用 `db_*_page_reads()` 前后对比；ragatouille 的「性能退化很快」只有文字警告，**既不量化也不在运行时上报代价**。

对 agent 工程最直接的价值有五条。其一，**「小集合跳过建索引」**：agent 临时重排不必先持久化。其二，**「按数据分布定参数」**：agent 的长度截断要基于分位数。其三，**「 scaling 边界写成显式警告」**：agent 要告诉调用者什么时候该换方案。其四，**「破坏性清理留反悔窗口」**。其五，**「重排结果回连原对象与分数」**：agent 的 rerank 输出要带 score 元数据。
