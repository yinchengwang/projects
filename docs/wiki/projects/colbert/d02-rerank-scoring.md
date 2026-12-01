---
project: colbert
feature: rerank-scoring
title: 候选剪枝与精确重排
page_type: feature
schema_version: 1
refs:
  - path: colbert/search/index_storage.py
    symbols: [IndexScorer, rank, score_pids, retrieve, set_embeddings_strided]
  - path: colbert/search/strided_tensor.py
    symbols: [StridedTensor, lookup, lookup_staggered]
---
## 一句话职责

对候选 passage 先用质心近似分数分两级剪枝，再解压残差向量做精确 MaxSim 打分，最后按分数降序重排返回。

## 机制是什么

**`IndexScorer`（`index_storage.py`，194 行）继承 `IndexLoader` 与 `CandidateGeneration`**，是「候选 → 精确分数」的编排者。它把检索拆成两级：

- **粗排（近似）**：用 `centroid_scores`（候选 passage 内每个 token 的质心分数）做 MaxSim 归约，先把候选砍到 `config.ndocs`，再砍到 `config.ndocs // 4`；
- **精排（精确）**：对幸存者 `lookup_pids` 解压残差向量，调 `colbert_score_packed` / `colbert_score` 算真正分数。

**核心洞见：近似分数来自「质心分数矩阵」，不需要解压任何残差。** 质心分数是 `centroid_scores[codes]`——每个 token 的 code 对应的质心对查询的最大相似度，形状与文档 token 对齐，可以直接喂给 `colbert_score_reduce` 做 MaxSim。

**`rank` 是整个检索的收口**：`with torch.inference_mode()` 下，若 `pids is None` 就 `retrieve`（走 IVF 候选），否则把调用方传入的 pids 转成 tensor；若有 `filter_fn`，调 `filtered_pids = filter_fn(pids)` 并**三重断言**（dtype 与 pids 一致、device 一致、是 Tensor），空结果直接 `return [], []`；最后 `scores, pids = self.score_pids(...)`，`scores.sort(descending=True)` 后返回排序后的 `(pids, scores)`。

## 怎么实现的

**`set_embeddings_strided` 决定索引如何在内存里被随机访问。** 若 `load_index_with_mmap`：断言 `num_chunks == 1`，`offsets = torch.cumsum(doclens, 0)` 前面补零；否则 `self.embeddings_strided = ResidualEmbeddingsStrided(self.codec, self.embeddings, self.doclens)`，`offsets` 取 codes_strided 的 offsets——**把 codes 与 residuals 都包成 StridedTensor，支持按 pid 随机取**。

**`rank` 的过滤纪律值得注意**：`filter_fn` 返回的 Tensor 必须「dtype/device 与原 pids 完全一致」，否则断言失败——这是**把过滤器的契约写在执行路径里**，避免过滤后 tensor 类型漂移导致后续索引出错。

**`score_pids` 的粗排是两级漏斗。** GPU 路径：

1. `idx = centroid_scores.max(-1).values >= config.centroid_score_threshold`——**先按阈值把「token 的最劣质心分数都不够」的位置剔掉**；
2. 按 `batch_size = 2**20` 分块，对每块 `lookup_codes(pids_)` 取 codes，`idx_ = idx[codes_packed.long()]`，用 `StridedTensor(idx_, codes_lengths).as_padded_tensor()` 还原成 padded，得到 `pruned_codes_lengths = (pruned_codes_padded * pruned_codes_mask).sum(dim=1)`，再 `approx_scores_ = centroid_scores[codes_packed_[idx_]]`，经 `colbert_score_reduce` 归约；
3. `if config.ndocs < len(approx_scores): pids = pids[torch.topk(approx_scores, k=config.ndocs).indices]`——**第一刀砍到 ndocs**；
4. 再走一遍完整质心分数（不按阈值剪），`if config.ndocs // 4 < len(approx_scores): pids = pids[torch.topk(approx_scores, k=(config.ndocs // 4)).indices]`——**第二刀砍到 ndocs//4**。

CPU 路径把上述逻辑交给 `IndexScorer.filter_pids(pids, centroid_scores, codes, doclens, offsets, idx, ndocs)` C++ 扩展（由 `try_load_torch_extensions` 在 `not use_gpu` 时加载 `filter_pids.cpp` 与 `decompress_residuals.cpp`）。

**精排阶段按设备分路**：GPU 用 `D_packed, D_mask = self.lookup_pids(pids)`（解压走 `embeddings_strided.lookup_pids` → `codec.decompress`）；CPU 用 `IndexScorer.decompress_residuals(...)` 直接传 `bucket_weights` / `reversed_bit_map` / `decompression_lookup_table` / `residuals` / `codes` / `centroids` / `dim` / `nbits` 解压，再 `normalize(... p=2)` 与 `D_mask = self.doclens[pids.long()]`。最后 `Q.size(0) == 1` 走 `colbert_score_packed(Q, D_packed, D_mask, config)`，否则用 `StridedTensor(D_packed, D_mask).as_padded_tensor()` 转 padded 后走 `colbert_score(Q, D_padded, D_lengths, config)`。

**`try_load_torch_extensions` 的条件与别处一致**：`if hasattr(cls, "loaded_extensions") or use_gpu: return`——GPU 不加载，CPU 才加载两个 `-O3` 扩展。

## 关键取舍

**源码事实：** `index_storage.py`（194 行）中 `rank` 用 `torch.inference_mode()`，`filter_fn` 的返回经过 dtype/device/Tensor 三重断言；`score_pids` 的 `batch_size = 2 ** 20`，GPU 粗排先用 `idx = centroid_scores.max(-1).values >= config.centroid_score_threshold`，两刀分别砍到 `config.ndocs` 与 `config.ndocs // 4`；CPU 交给 `IndexScorer.filter_pids`。`retrieve` 里 `Q = Q[:, :config.query_maxlen]` 注释「Candidate generation uses only the query tokens」。

**架构推论：** 「两级剪枝」是**用近似分数换精确打分的候选数**：ndocs → ndocs//4 逐级收紧，把最贵的解压 MaxSim 限制在少数文档上。

**架构推论：** 「阈值剪枝 + topk 剪枝组合」是**先按绝对质量过滤、再按相对排名截断**：两个维度互补。

**架构推论：** 「filter_fn 三重断言」是**把过滤器契约前置**：类型/设备漂移在入口就暴露，不会变成深处的诡异错误。

**架构推论：** 「GPU/CPU 解压两条路径」是**同一语义、不同内核**：GPU 上 StridedTensor 视图批量取，CPU 上 C++ 扩展直出 packed。

**而有一处主核明显更强：「执行路径要可解释、可诊断」。** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type` 能回答「走了哪条索引、扫了多少行、卡在哪」；ColBERT 的剪枝阈值与两刀 topk 是硬编码在 `score_pids` 里的，**没有任何执行统计输出**——调参只能靠外部实验。

对 agent 工程最直接的价值有五条。其一，**「粗排/精排两级漏斗」**：把昂贵计算限制在少数候选。其二，**「绝对阈值 + 相对 topk 组合」**：两个过滤维度互补。其三，**「过滤器契约前置断言」**：类型/设备漂移早暴露。其四，**「同一语义多内核」**：GPU/CPU 各走各的加速路径。其五，**「剪枝参数要可观测」**：否则调参只能靠猜。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/search/index_storage.py` | `IndexScorer` / `rank` | 候选→精确分数的收口（194 行） |
| `colbert/search/index_storage.py` | `score_pids` / `retrieve` | 两级剪枝与精确重排 |
| `colbert/search/index_storage.py` | `set_embeddings_strided` / `lookup_pids` | 随机访问与解压入口 |
| `colbert/search/strided_tensor.py` | `StridedTensor` / `lookup` | 按 pid 取 packed/padded 视图 |
| `colbert/search/strided_tensor.py` | `lookup_staggered` | 长度不齐时的分桶取用 |

## 参考

- [ColBERTv2 论文（arXiv:2112.09118）](https://arxiv.org/abs/2112.09118)
- [ColBERT 源码：colbert/search/index_storage.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/search/index_storage.py)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

**ColBERT 的两级剪枝与主核（多模态数据库内核 `engine/db/`）在「如何把昂贵的精确计算限制在少数候选上」这个问题上同构**：ColBERT 用质心近似分数做粗排，主核用索引扫描 + 谓词下推缩小行数。

**其一，粗排对应主核的 IndexScan。** `centroid_scores` 近似打分先砍候选，像主核 B+tree 范围扫描先拿 RID——**索引只缩小集合，不产出最终结果**。

**其二，ndocs 两刀对应主核的 LIMIT + 谓词下推。** 先砍到 ndocs 再砍到 ndocs//4，像主核把 WHERE 下推到扫描算子、LIMIT 截断——**逐级收紧候选集**。

**其三，filter_fn 断言对应主核的类型系统。** dtype/device 三重断言把过滤器契约前置，像主核对 tuple 解码依赖 schema 的严格类型——**接口契约在执行前校验**。

**其四，解压 MaxSim 对应主核的回表。** 只有幸存者才 `lookup_pids` 解压残差，像主核只对索引命中的 RID 做 `heap_get`——**昂贵操作延迟到必要时**。

**其五，GPU/CPU 双路对应主核的访问方法抽象。** 同一 `rank` 语义不同内核，像主核 `IndexAmRoutine` 下 HNSW/BM25 不同实现——**语义与实现解耦**。

**但有一处主核明显更强：「执行路径要可解释」。** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type`；ColBERT 的阈值和 topk 两刀硬编码在 `score_pids` 里，**没有任何执行统计输出**，调参只能靠外部实验。

对 agent 工程最直接的价值有五条。其一，**「粗排/精排两级漏斗」**：昂贵计算只给少数候选。其二，**「绝对阈值 + 相对 topk」**：互补过滤。其三，**「契约前置断言」**：类型/设备早校验。其四，**「同一语义多内核」**：GPU/CPU 分路。其五，**「剪枝参数可观测」**：别让调参靠猜。
