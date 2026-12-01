---
project: ragatouille
feature: late-interaction-scoring
title: 后期交互打分
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/models/base.py
    symbols: [LateInteractionModel]
  - path: ragatouille/models/colbert.py
    symbols: [ColBERT, _colbert_score, _index_free_search]
---
## 一句话职责

把 query 和 document 都编码成「每个 token 一个向量」的多向量表示，用 MaxSim 逐 token 取最大相似度再求和，而不是把整段压成单向量。

## 机制是什么

`LateInteractionModel` 是一个极小的 ABC（37 行），只声明 `__init__` / `train` / `index` / `add_to_index` / `search` / `_search` / `_batch_search` 七个抽象方法，没有实现。**它定义了「晚期交互模型」的最小契约**：训练、建索引、单查、批查。

`ColBERT` 是这个契约的实现者（747 行）。它继承 `LateInteractionModel`，构造时决定 GPU 数量（`n_gpu == -1` 时 `1 if torch.cuda.device_count() == 0 else torch.cuda.device_count()`），并从 checkpoint 的 BERT 配置里取 `base_model_max_tokens = max_position_embeddings - 4`——**减 4 是给特殊 token 留位**。

**核心机制在 `_colbert_score`（456–466 行）**，代码只有几行：

```python
scores = D_padded @ Q.to(dtype=D_padded.dtype).permute(0, 2, 1)
scores = scores.max(1).values
return scores.sum(-1)
```

`Q` 形状 `[1, n_query_tokens, dim]`，`D_padded` 是 `[n_docs, n_doc_tokens, dim]`。矩阵乘得到「每个 query token × 每个 doc token」的内积张量，`max(1)` 沿 doc token 维取最大值（**每个 query token 只保留与它最匹配的那个 doc token**），`sum(-1)` 把所有 query token 的最大值加起来——**这就是 ColBERT 的 MaxSim**。

**后期交互的含义就在这里**：query 与 doc 的 token 向量先各自算好（交互发生在打分阶段，不是编码阶段），因此一个 query token 可以命中文档里任意位置的 token，不受词序对齐限制。

## 怎么实现的

构造分两条路径：

- **从 checkpoint**：`ColBERTConfig.load_from_checkpoint(path)` 得到 `ckpt_config`，再用 `ColBERTConfig.from_existing(ckpt_config, local_config)` 合并调用方 `**kwargs`，`config.experiment = "colbert"`、`config.root = index_root or ".ragatouille/"`；非训练模式下构造 `Checkpoint(checkpoint, colbert_config=config)`，并把 `base_model_max_tokens` 从 BERT 的 `max_position_embeddings` 减 4 得到。
- **从索引**：`ColBERTConfig.load_from_index(path)` + `ModelIndexFactory.load_from_file(...)`，再从 `metadata.json` 恢复 config，`_get_collection_files_from_disk` 读回集合与映射。

`Run().context(run_config)` 被手动 `__enter__()`（注释写 `Manually enter the context`），`__del__` 里对称地 `__exit__`——**ColBERT 运行期上下文的生命周期与 Python 对象绑定**。

有 GPU 时 `_colbert_score` 把 `Q`、`D_padded`、`D_mask` 都 `.cuda()`，并对三个张量做维度断言（`Q.dim()==3`、`D_padded.dim()==3`、`Q.size(0) in [1, D_padded.size(0)]`）。打分结果用于 `_index_free_search`：对每个 query 调用 `_colbert_score`，`torch.topk(scores, k)` 取 Top-k，结果 dict 写 `content` / `score` / `rank` / `result_index`；`rank` 在 `zero_index=True` 时减 1。

** masks 的处理是另一个细节**：`_encode_index_free_documents` 用 `torch.full(shape[:2], -float("inf"))` 构造 `doc_mask`，`encode()` 里再用 `torch.zeros` / `-float("inf")` 把 encodings 与 mask 补齐到 `doc_tokenizer.doc_maxlen`——**让变长 doc 张量对齐成一个可批处理的方阵**。

## 关键取舍

**源码事实：** `ragatouille/models/base.py`（37 行）只有 `class LateInteractionModel(ABC)` 与七个 `@abstractmethod`。`ragatouille/models/colbert.py` 的 `_colbert_score` 原文是 `scores = D_padded @ Q.to(dtype=D_padded.dtype).permute(0, 2, 1)` → `scores = scores.max(1).values` → `return scores.sum(-1)`；`_index_free_search` 用 `torch.topk(scores, k)`，并提示「`k` value cannot be larger than the number of documents」。

**架构推论：** MaxSim 把「相关性」定义为「每个 query token 在 doc 中最好的归宿之和」，天然支持长文档与词序无关匹配；代价是存储与计算量随 token 数增长（每篇文档不是一个向量而是 N 个向量）。

**架构推论：** 先编码后交互，使文档端可以离线预计算并建索引——这是 PLAID / 量化索引存在的前提。

**架构推论：** ABC 只有 37 行、零实现，把「可替换后端」的接口成本压到最低；但实际只有 ColBERT 一个实现。

**而有一处主核明显更强：**主核向量模态明确写「多向量 / 稀疏向量」本版不做（`MODALITIES.md` §5 的非目标表），**而 ragatouille 的整个存在理由就是多向量**——**这是 late interaction 对单向量 ANN 的正面补位**：主核做深单向量 HNSW，ragatouille 做深 token 级 MaxSim，两者恰好互补。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/models/base.py` | `LateInteractionModel` | 晚期交互模型 ABC |
| `ragatouille/models/colbert.py` | `ColBERT` | ColBERT 实现（747 行） |
| `ragatouille/models/colbert.py` | `_colbert_score` | MaxSim 核心打分 |
| `ragatouille/models/colbert.py` | `_index_free_search` | 内存 Top-k 检索 |
| `ragatouille/models/colbert.py` | `base_model_max_tokens` | checkpoint 最大 token 上限 |

## 参考

- [ColBERT 论文（arXiv:2004.12832）](https://arxiv.org/abs/2004.12832)
- [RAGatouille 源码：models/colbert.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/models/colbert.py)
- [PyTorch `torch.topk` 文档](https://pytorch.org/docs/stable/generated/torch.topk.html)

## 与主核 / AI 的关系

`MaxSim` 把「相关性」拆成 token 级匹配，与主核（多模态数据库内核 `engine/db/`）在「**最小可寻址单元是什么**」这个问题上形成直接对照。

**其一，最小单元不同。** 主核向量模态的一行 = 一个向量（`MODALITIES.md` §5 的对齐规则），`db_vec_knn` 返回一个向量；ragatouille 的一个 passage 对应一整组 token 向量，打分时才逐 token 聚合。**「一行 = 一个向量」对 B+tree / 列式页很自然，对 late interaction 则需要额外的 multi-vector 容器**。

**其二，符号对齐方式不同。** 主核向量靠 row_id 与向量序号「列对齐」，不做指针；ragatouille 靠 `pid_docid_map` 把 passage id 回连 document id，两种对齐解决不同层次的问题。

**其三，索引可建性。** 文档端向量可预计算，才让 PLAID 的 KMeans 分区 + 量化成为可能——主核向量模态也把 HNSW 索引设计成「checkpoint 式、可重建」（`MODALITIES.md` 坑 M3-6）。

**其四，量化粒度。** ragatouille 的 `nbits=2/4` 压缩的是每个 token 向量；主核目前只做精确 fp32、把 PQ/SQ 列为正交优化（§5 非目标表）——**量化是两者的共同未来课题**。

**但有一处主核明显更强：过滤与距离排序的边界。** 主核把标量下推与距离排序分开（「标量属性能进 SQL；距离排序不进」），ragatouille 的 `doc_ids` 预过滤靠 Python dict 查 `docid_pid_map`，没有查询优化器。

对 agent 工程最直接的价值有五条。其一，**「相关性可以是一组 token 的最大匹配之和」**：agent 检索不必把整段压成一个向量。其二，**「先编码后交互」**：agent 可预计算文档端。其三，**「变长序列用 mask + padding 对齐」**：agent 批处理张量要先解决对齐。其四，**「最小可寻址单元决定索引结构」**：agent 设计存储前先定粒度。其五，**「量化与召回是正交维度」**：agent 调检索要先固定评测。
