---
project: pyserini
feature: faiss-search
page_type: feature
schema_version: 1
title: FAISS 稠密检索
refs:
  - path: pyserini/search/faiss/_searcher.py
    symbols: [FaissSearcher, DenseSearchResult, search, batch_search, _normalize_to_unit_interval, search_and_reconstruct]
---
## 一句话职责

`FaissSearcher` 把查询文本交给 `QueryEncoder` 变成向量，调用 FAISS 索引做近邻搜索，再把 FAISS 的内部整数下标还原成外部 docid 与分数。

## 机制是什么

**这一篇的机制全在 Python 侧。** 与稀疏检索不同，`pyserini/search/faiss/_searcher.py`（544 行）没有 Java 桥接的主流程——它直接 `import faiss`、`import numpy as np`。顶部设 `os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "True")`，注释写明是 workaround for duplicate OpenMP runtimes in the same Python process on macOS。

**`DenseSearchResult` 是只有两个字段的 dataclass**：`docid: str`、`score: float`。这是 Pyserini 稠密世界的货币——`HybridSearcher` 融合的也是它。

**三个解耦点**：其一，`query_encoder` 既可以是字符串（用 `_init_encoder_from_str` 按名字查表构造）也可以是 `QueryEncoder` 实例——**索引与编码器解耦**；其二，`load_index(index_dir)` 同时返回 `index` 和 `docids`，`self.dimension = self.index.d`、`self.num_docs = self.index.ntotal`，并断言 `self.docids is None or self.num_docs == len(self.docids)`——**向量与 docid 表必须对齐**；其三，`normalize_distances` 开关决定是否把内积分映射到 Lucene 风格区间。

## 怎么实现的

`search(query, k=10, threads=1, remove_dups=False, return_vector=False)` 接受三种 query：字符串 → `self.query_encoder.encode(query)` 并断言 `len(emb_q) == self.dimension`；dict → `self.query_encoder.encode(**query)`；ndarray → 直接用。统一 `astype('float32')` 后 `faiss.omp_set_num_threads(threads)`。

`return_vector=True` 时调用 `self.index.search_and_reconstruct(emb_q_32, k)` 拿 (distances, indexes, vectors)，返回原始查询向量 + `PrfDenseSearchResult(self.docids[idx], score, vector)` 列表，并过滤 `idx != -1` 的 FAISS 空槽——这是伪相关反馈（PRF）的入口。普通路径调用 `self.index.search(emb_q_32, k)`，把 `distances.flat` / `indexes.flat` 展平后：若 `normalize_distances` 则走 `_normalize_to_unit_interval()`——注释写 "Apply Lucene-style score normalization: (1 + cosine) / 2. This maps cosine similarity from [-1, 1] to [0, 1]"，且只在 `self.index.metric_type == 0`（INNER_PRODUCT）时生效；若 `remove_dups` 则用 `unique_docs` 集合按 FAISS 内部 idx 去重；最后 `DenseSearchResult(self.docids[idx], score)` 还原 docid。

`batch_search()` 先将 queries 编码成矩阵：若有 `encode_batch` 方法就批量编码，否则逐条；对变长向量（如 ColBERT，每个 query 返回 `(n_tokens, dim)`）会 `q_emb.reshape((1, self.dimension))` 再 `np.vstack` 拼成 `(n, dim)`，断言 `m == self.dimension`。`from_prebuilt_index()` 保留两个论文里的历史别名：`'msmarco-passage-tct_colbert-hnsw'` → `'msmarco-v1-passage.tct_colbert.hnsw'`、`'wikipedia-dpr-dkrr-nq'` → `'wikipedia-dpr-100w.dkrr-nq'`，注释注明是为了 preserve working commands published in papers。

## 关键取舍

**源码事实：** `pyserini/search/faiss/_searcher.py`（544 行）`search()` —— `emb_q_32 = emb_q.astype('float32')`、`distances, indexes = self.index.search(emb_q_32, k)`；`_normalize_to_unit_interval()` —— "This is a function to match the behavior of Lucene's dense search. Apply Lucene-style score normalization: (1 + cosine) / 2."；`__init__` —— `assert self.docids is None or self.num_docs == len(self.docids)`；`from_prebuilt_index()` —— 两个别名改写的注释 "preserve working commands published in papers"。

**架构推论：** 其一，float32 强转是 FAISS 的硬约束，embedding 精度在这里被截断——研究复现必须记住这一点。其二，把 Lucene 风格归一化搬进 FAISS，是为了让混合检索里两路分数落在同一量纲，但**只在内积索引上生效**，L2 索引不走这条路。其三，历史别名的保留说明这个项目把「论文里的命令能跑」当作兼容性要求，比 API 整洁更重要。

**而有一处主核明显更强：** 主核的向量索引与表数据在同一事务视图里，`pg_locks` 与 WAL 保证批量导入时索引与行一致；`FaissSearcher` 的 `docids` 列表与 FAISS `ntotal` 只靠一条 `assert` 保证，**没有持久化的一致性约束**——错位的 docid 表会静默给出错误结果。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/faiss/_searcher.py` | `FaissSearcher` | 稠密检索主类 |
| `pyserini/search/faiss/_searcher.py` | `search` | 单查询 encode→FAISS→docid |
| `pyserini/search/faiss/_searcher.py` | `batch_search` | 批量查询与变长向量堆叠 |
| `pyserini/search/faiss/_searcher.py` | `_normalize_to_unit_interval` | Lucene 风格分数归一化 |
| `pyserini/search/faiss/_searcher.py` | `search_and_reconstruct` | PRF 用向量重建 |
| `pyserini/search/faiss/_searcher.py` | `DenseSearchResult` | 稠密结果数据类 |

## 参考

- [Pyserini 源码：FaissSearcher](https://github.com/castorini/pyserini/blob/main/pyserini/search/faiss/_searcher.py)
- [FAISS 官方 Wiki](https://github.com/facebookresearch/faiss/wiki)
- [Dense Retrieval 综述（arXiv:2007.00808）](https://arxiv.org/abs/2007.00808)

## 与主核 / AI 的关系

**其一，向量与主键的绑定。** `FaissSearcher.load_index()` 用一条 `assert num_docs == len(docids)` 保证 FAISS 下标与 docid 对齐；主核的向量索引与堆表行在同一事务里，`pg_locks` 和 WAL 保证批量写入时二者一致——**向量库最容易踩的坑就是「索引换了、ID 没换」**。

**其二，分数归一化是表示层职责。** `_normalize_to_unit_interval()` 只在 `metric_type == 0` 时做 `(1+cosine)/2`；主核的全文检索与向量检索在同一 SQL 里通过 `ORDER BY` 组合，排序规则由查询显式指定——**相似度语义要在接口上说清楚**。

**其三，float32 精度边界。** `astype('float32')` 悄悄把 double embedding 降精度；主核的 TOAST 与数值类型在建表时固定，类型变换要显式 DDL——**隐性转换是复现实验的敌人**。

**其四，历史别名即兼容层。** `from_prebuilt_index()` 保留两处论文别名，对应主核 `pg_settings.source` 的多来源配置——**旧入口要能映射到新名字，且映射可查**。

**给 agent 的五条启示**：1）**向量与 ID 要一起版本化**——只备份 index 不备份 docids 是事故；2）**相似度量纲要显式**——混合两路分数前先确认归一化规则；3）**编码方式要可注入**——同一个索引支持不同 query encoder 才能做对照实验；4）**批量编码优先用 batch API**——`encode_batch` 存在时不要逐条循环；5）**外部库的精度约束要记进日志**——float32 转换等细节决定结果能否复现。
