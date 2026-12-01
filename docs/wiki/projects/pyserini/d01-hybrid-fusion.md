---
project: pyserini
feature: hybrid-fusion
page_type: feature
schema_version: 1
title: 混合检索与倒数排名融合
refs:
  - path: pyserini/search/hybrid/_searcher.py
    symbols: [HybridSearcher, _hybrid_results, weight_on_dense, normalization]
  - path: pyserini/fusion/_base.py
    symbols: [reciprocal_rank_fusion, FusionMethod, interpolation, rrf_k]
  - path: pyserini/trectools/_base.py
    symbols: [TrecRun, merge, rescore, RescoreMethod]
---
## 一句话职责

`HybridSearcher` 把稠密与稀疏两路的 top-k 结果按分数合并，`reciprocal_rank_fusion` 与 `TrecRun` 则提供按排名融合、加权插值、min-max 归一等更通用的 run 级融合。

## 机制是什么

**两条融合路径，粒度不同。** `pyserini/search/hybrid/_searcher.py` 只有 82 行，核心是 `_hybrid_results(dense_results, sparse_results, alpha, k, normalization=False, weight_on_dense=False)`——它作用在**单次查询的结果列表**上，把两路 `DenseSearchResult` / `JScoredDoc` 按 docid 转成字典后取并集打分；而 `pyserini/fusion/_base.py` 的 `reciprocal_rank_fusion(runs, rrf_k=60, depth=None, k=None)` 作用在**TREC run 集合**上，用 `TrecRun.rescore(RemoteScoreMethod.RRF)` 改分数再 `TrecRun.merge()`。

**`_hybrid_results()` 的打分逻辑有四个细节**：其一，只在并集里出现的 doc，用另一路的 `min_score` 补分（`dense_score = min_dense_score` 或 `sparse_score = min_sparse_score`）；其二，`normalization=True` 时对每路做 `(x - (min+max)/2) / (max-min)`——**中心化后再缩放**，注意没有防除零；其三，最终分数 `score = alpha * sparse_score + dense_score`，`weight_on_dense=True` 时翻成 `sparse_score + alpha * dense_score`——**alpha 默认 0.1 偏向稠密**；其四，`sorted(..., key=lambda x: x.score, reverse=True)[:k]` 截断。`search()` 先各取 `k0=10`，再融合出 `k=10`。

**`FusionMethod` 枚举有四个值**：`RRF` / `INTERPOLATION` / `AVERAGE` / `NORMALIZE`。`reciprocal_rank_fusion()` 先 `[run.clone().rescore(method=RescoreMethod.RRF, rrf_k=rrf_k) for run in runs]`，再 `TrecRun.merge(rrf_runs, AggregationMethod.SUM, depth, k)`。`TrecRun.rescore()` 的 RRF 实现是 `self.run_data['score'] = 1 / (rrf_k + self.run_data['rank'].values)`——**直接用 run 里的 rank 列**，这就是为什么输入 run 必须先有正确 rank。`merge()` 用 pandas `groupby(['topic','docid'])['score'].sum()`，按 `['topic','score','docid']` 排序（docid 升序做 tie-breaking），再 `groupby('topic').head(k)`。

## 怎么实现的

`HybridSearcher.search(query, k0=10, k=10, alpha=0.1, normalization=False, weight_on_dense=False)` 同时调 `self.dense_searcher.search(query, k0)` 与 `self.sparse_searcher.search(query, k0)`，然后交给 `_hybrid_results()`。两者分数语义不同：FAISS 的 `DenseSearchResult.score` 是内积或归一化后的 cosine，Lucene 的 `JScoredDoc.score` 是 BM25 / QLD——**直接线性组合建立在「分数可比的假设」上**，`normalization` 开关就是为缓和这个假设而设。

`interpolation(runs, alpha=0.5, ...)` 强制 `len(runs) == 2`，否则 `raise Exception('Interpolation must be performed on exactly two runs.')`，两路分别 `SCALE` 到 alpha 与 1-alpha 后 SUM 合并。`average()` 每路乘 `1/len(runs)`；`normalize()` 走 `RescoreMethod.NORMALIZE`，在 `TrecRun.rescore()` 里对每个 topic 分组做 min-max（全等时返回 ones）。

`LuceneFusionSearcher`（在 `_searcher.py` 尾部）是另一种融合：多个 Lucene 索引各搜一次，每路的 `(docid, score)` 转成 `TrecRun.from_search_results()`，再用 RRF（`rrf_k=60, depth=1000, k=1000`）融合，最后把融合分数写回原 `JScoredDoc` 对象——**同一 docid 的命中对象只保留最后一个 searcher 的文档内容，分数用融合值覆盖**。`Qrels` 类用 `pandas.read_csv(sep=r'\s+', names=['topic','q0','docid','relevance_grade'])` 读取判定，`get_relevance_grades()` 返回全部等级集合；`discard_qrels()` / `retain_qrels()` 按 topic 逐组过滤 run。

## 关键取舍

**源码事实：** `pyserini/search/hybrid/_searcher.py`（82 行）`_hybrid_results()` —— `score = alpha * sparse_score + dense_score if not weight_on_dense else sparse_score + alpha * dense_score`，归一化式 `(sparse_score - (min_sparse_score + max_sparse_score) / 2) / (max_sparse_score - min_sparse_score)`。`pyserini/trectools/_base.py`（359 行）`rescore()` —— `self.run_data['score'] = 1 / (rrf_k + self.run_data['rank'].values)`；`merge()` —— `groupby(['topic', 'docid'], as_index=False, sort=False)['score'].sum()`。`pyserini/fusion/_base.py`（138 行）—— `rrf_k=60` 默认，docstring 引 Cormack et al. SIGIR 2009。

**架构推论：** 其一，RRF 用 rank 而非 score，天然绕开两路分数不可比的问题——**融合发生在序上而非值上**；HybridSearcher 的线性加权则把这个问题推给用户。其二，`normalization=True` 没有防除零，说明这是实验工具而非生产服务——**已知边界靠使用者自觉**。其三，run 用 pandas DataFrame 表达，融合算法集中在 `rescore` + `merge` 两步，易读但每次融合都深拷贝整个表。

**而有一处主核明显更强：** 主核的并行 Hash Join 有 `EXPLAIN ANALYZE` 给出每个 join 节点的处理行数与耗时；`_hybrid_results()` 用 `set(dense) | set(sparse)` 做并集，**没有执行计划、没有行数统计、没有 spill 到磁盘的机制**——大规模 run 融合的内存与性能不可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/hybrid/_searcher.py` | `HybridSearcher` | 稠密+稀疏双路检索入口 |
| `pyserini/search/hybrid/_searcher.py` | `_hybrid_results` | docid 并集打分与截断 |
| `pyserini/fusion/_base.py` | `reciprocal_rank_fusion` | RRF 融合（按 rank） |
| `pyserini/fusion/_base.py` | `FusionMethod` | 四种融合策略枚举 |
| `pyserini/trectools/_base.py` | `TrecRun` | run 表格与 rescore/merge |

## 参考

- [Pyserini 源码：search/hybrid/_searcher.py](https://github.com/castorini/pyserini/blob/main/pyserini/search/hybrid/_searcher.py)
- [RRF 论文（SIGIR 2009）](https://dl.acm.org/doi/10.1145/1571941.1572114)
- [Pyserini 源码：trectools/_base.py](https://github.com/castorini/pyserini/blob/main/pyserini/trectools/_base.py)

## 与主核 / AI 的关系

**其一，融合即聚合。** `_hybrid_results()` 的并集打分与 `TrecRun.merge()` 的 `groupby.sum()`，对应主核并行 Hash Join 的聚合阶段；但主核有 `EXPLAIN ANALYZE` 可看计划，Pyserini 的融合是黑盒 Python 循环。

**其二，按序 vs 按值。** RRF 用 `1/(k+rank)` 绕开量纲问题，对应主核对不同模态走独立索引再合并——**异构表示不要强行统一量纲**。

**其三，缺失补分是策略。** 只在并集一侧出现的文档用 `min_score` 补分，等价于主核对 NULL 的 COALESCE 决策——**边界值要显式定义**。

**其四，中间结果要可持久化。** `TrecRun` 能 `save_to_txt()` 落盘，但融合过程的中间分数不落盘；主核的 WAL 让每个聚合阶段可重放——**可重放性是可复现实验的底座**。

**给 agent 的五条启示**：1）**多来源结果先对齐序再做融合**——rank 比 score 更稳；2）**归一化要防除零**——`normalization=True` 的已知边界要补保护；3）**缺失补分规则要写进文档**——min_score 不是数学必然；4）**融合过程要可审计**——记录每路输入 run 与参数；5）**大规模融合要考虑内存**——pandas 全表 deepcopy 不适合生产流。
