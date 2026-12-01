---
project: pyserini
feature: relevance-feedback
page_type: feature
schema_version: 1
title: RM3 / Rocchio 相关性反馈重排
refs:
  - path: pyserini/search/lucene/rerank/rm3_reranker.py
    symbols: [RM3Reranker, compute_relevance_model, interpolate, fb_terms]
  - path: pyserini/search/lucene/rerank/reranker_base.py
    symbols: [RelevanceFeedback, get_document_vector, filter_terms, l1_normalize]
---
## 一句话职责

RM3 / Rocchio 重排器实现两阶段检索的相关性反馈：用第一轮命中文档的词频向量估计「相关模型」，再与原查询插值生成扩展查询，第二轮检索使用。

## 机制是什么

**Pyserini 把伪相关反馈做成「双实现」。** `LuceneSearcher.set_rm3(..., use_python=False)` 默认调 Java 的 `self.object.set_rm3(...)`；当 `use_python=True` 时先 `self.object.unset_rm3()`，检查 `_reader_has_term_vectors(self.object.reader)`，再构造 `RM3Reranker(fb_terms=fb_terms, fb_docs=fb_docs, original_query_weight=original_query_weight)` 存进 `self.rm3`。**Python 版的存在让我们能看到反馈模型的每一步**：分词 → 截 top-k → L1 归一化 → 插权 → 构造 BooleanQuery。

**`RelevanceFeedback` 基类提供四个工具**：`get_query_vector(query)` 用 `Analyzer.compute_document_vector()` 把查询变成 `{term: tf}`；`prune_top_k(vec, k)` 按 `(-tf, term)` 排序取前 k；`l1_normalize()` 除以 `sum(abs(v))`（为零则原样返回）；`get_document_vector(docid, index_reader, filter_terms=False)` 从索引取原始 tf 向量后过滤——非字母数字词剔除（`not term.isalnum()`）、长度限制 `2 <= len(term) <= 20`、df 比例 `(df / num_docs) <= 0.1`。**这三个阈值把「太短/太长/太常见」的词挡在反馈模型外**。

**RM3 的公式就在 `compute_relevance_model()` 里**：对每个候选词，遍历反馈文档，`weight += (vec[term] / norms[i]) * doc_scores[i]`——**按文档 L1 范数归一化后再用检索分数加权**；最后 `l1_normalize()` 得到相关模型。`interpolate()` 做 `query_weight * q_vec[term] + (1 - query_weight) * rel_vec[term]`，只保留 `score > 0` 的词。

## 怎么实现的

`RM3Reranker.__call__(query, rel_vectors, document_scores)` 的完整流程：先 `query_vector = self.l1_normalize(self.get_query_vector(query))`；`rel_vectors = rel_vectors[:self.fb_docs]` 截反馈文档数（默认 10）；`rel_model = self.compute_relevance_model(rel_vectors, document_scores, fb_terms=self.fb_terms)`——其中 `compute_relevance_model` 对每个向量先 `prune_top_k(vec, fb_terms)`，再算 `norm = sum(abs(v) for v in vec.values())`，`norm > 0.001` 才纳入；`rm3_vec = self.interpolate(query_vector, rel_model, self.original_query_weight)`。

最后一步是**用 Lucene 的 BooleanQueryBuilder 组装查询**：`should = querybuilder.JBooleanClauseOccur["should"].value`、`bq_builder = querybuilder.get_boolean_query_builder()`，对每个 term 构造 `JTermQuery(JTerm("contents", term))`，再用 `querybuilder.get_boost_query(lucene_term, weight)` 包成 boost query，`bq_builder.add(boosted, should)`，返回 `bq_builder.build()`。**扩展查询的每个词都是 should 子句，权重就是插值后的分数**。

`set_rm3()` 的 Java 分支还有一条索引特例：若没有 term vectors 但 `prebuilt_index_name` 是 `msmarco-v1-passage` / `msmarco-v2-doc` 等，会传集合名 `'JsonCollection'` / `'MsMarcoV2PassageCollection'` 给 Java，让它重新从原始内容算向量；否则 `raise TypeError("RM3 is not supported for indexes without document vectors.")`。`RocchioReranker` 同属 `RelevanceFeedback`，额外持有 `top_fb_docs` / `bottom_fb_docs` 做正负反馈，`LuceneSearcher.search()` 里取 `hits[:top_fb_docs]` 与 `hits[-bottom_fb_docs:]` 两截。

## 关键取舍

**源码事实：** `pyserini/search/lucene/rerank/rm3_reranker.py`（109 行）`compute_relevance_model()` —— `weight += (vec[term] / norms[i]) * doc_scores[i]`；`__call__()` —— `bq_builder.add(boosted, should)` 且 `JTerm("contents", term)` 写死 contents 字段。`pyserini/search/lucene/rerank/reranker_base.py`（52 行）`get_document_vector()` —— `if 2 <= len(term) <= 20 and (df / num_docs) <= 0.1: filtered[term] = freq`；`prune_top_k()` —— `sorted(vec.items(), key=lambda x: (-x[1], x[0]))`。

**架构推论：** 其一，Python 版 RM3 把公式写在源码里，适合研究调试；Java 版跑得快但黑盒。其二，`filter_terms=True` 时剔除非 `isalnum()` 词，避免标点进入扩展查询——**用字符集规则代替复杂语言学处理**。其三，`contents` 字段写死，意味着 Python RM3 不能扩到 `title` 等其它字段，这是明确的边界。

**而有一处主核明显更强：** 主核的 `VACUUM FULL` / `TOAST` 让「重算」成为可控的离线过程，WAL 能回放每次变更；RM3 的反馈模型只在内存里活一轮查询，没有持久化、没有可查询的「本次用了哪些扩展词」审计痕迹——**反馈过程不可回溯**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/lucene/rerank/rm3_reranker.py` | `RM3Reranker` | Python 版 RM3 重排器 |
| `pyserini/search/lucene/rerank/rm3_reranker.py` | `compute_relevance_model` | 按文档向量与分数估计相关模型 |
| `pyserini/search/lucene/rerank/rm3_reranker.py` | `interpolate` | 原查询与相关模型插权 |
| `pyserini/search/lucene/rerank/reranker_base.py` | `RelevanceFeedback` | 反馈基类（向量/截 top-k/L1 归一化） |
| `pyserini/search/lucene/rerank/reranker_base.py` | `get_document_vector` | 文档 tf 向量与 df 过滤 |

## 参考

- [Pyserini 源码：RM3Reranker](https://github.com/castorini/pyserini/blob/main/pyserini/search/lucene/rerank/rm3_reranker.py)
- [RM3 论文（SIGIR 2011）](https://dl.acm.org/doi/10.1145/2009916.2010007)
- [Anserini 文档：Reflection and Relevance Feedback](https://anserini.io/)

## 与主核 / AI 的关系

**其一，反馈模型即派生数据。** RM3 的扩展词向量由第一轮命中临时算出；主核的物化视图与 `REFRESH MATERIALIZED VIEW` 把派生结果持久化并可刷新——**派生状态要么可查，要么明确是临时的**。

**其二，阈值是策略。** `2 <= len(term) <= 20` 与 `df/num_docs <= 0.1` 硬编码在 `get_document_vector()`；主核的 `pg_settings.source` 让策略参数可见、可改、可追溯来源——**阈值不该藏在代码里**。

**其三，字段绑定是约束。** `JTerm("contents", term)` 写死字段名，等价于主核建表时固定的列；换字段要改代码，而不是传参——**可配置性要显式设计**。

**其四，双实现要对齐。** Java 版与 Python 版 RM3 并存，靠 `use_python` 开关；主核同一 SQL 语义有 explain 计划可核对——**多实现必须有对照手段**，否则结果漂移无人知晓。

**给 agent 的五条启示**：1）**反馈/重排要可审计**——记录每轮用了哪些扩展词与权重；2）**过滤阈值要可配置**——短词/长词/高频词的边界应来自策略而非硬编码；3）**双实现要能对照**——Python 版做解释、Java 版做性能，输出要可比；4）**字段绑定要显式**——扩展查询打到哪个字段要能传参；5）**拒绝无向量索引**——`TypeError` 比静默退化成空扩展好得多。
