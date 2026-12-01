---
project: pyserini
feature: lucene-search
page_type: feature
schema_version: 1
title: Lucene 稀疏检索与 BM25 入口
refs:
  - path: pyserini/search/lucene/_searcher.py
    symbols: [LuceneSearcher, JSimpleSearcher, search_raw, set_bm25, set_qld, batch_search_raw]
  - path: pyserini/search/lucene/__init__.py
    symbols: [JQuery, JQueryGenerator, JScoredDoc, JBagOfWordsQueryGenerator]
---
## 一句话职责

`LuceneSearcher` 是 Pyserini 的稀疏检索入口：把 Python 侧的查询、字段 boost、相关性反馈配置转成对 Anserini `SimpleSearcher` Java 对象的调用，再取回 `JScoredDoc` 列表。

## 机制是什么

**这个文件是薄壳，不是打分器。** `pyserini/search/lucene/_searcher.py` 顶部 docstring 写明 "The main entry point is the `LuceneSearcher` class, which wraps the Java class with the same name in Anserini." 第 38 行用 `JSimpleSearcher = autoclass('io.anserini.search.SimpleSearcher')` 把 Java 类拉进来；`__init__` 里 `self.object = JSimpleSearcher(index_dir)` 真正打开索引，`self.num_docs = self.object.get_total_num_docs()` 直接问 Java 要文档数。BM25 打分、倒排表遍历、TopDocs 收集全在 Anserini/Lucene，Python 不写任何打分公式。

**它承担的是「编排」**：一是 `search()` 的两阶段结构（RM3 / Rocchio / 直通三分支），二是 `search_raw()` 的四路查询分发，三是相似度切换 `set_bm25(k1, b)` / `set_qld(mu)`，四是结果后处理（剥离 segment 后缀、去重）。`LuceneSimilarities.bm25()` 直接 `autoclass('org.apache.lucene.search.similarities.BM25Similarity')(k1, b)`——连相似度对象都是 Java 的。

**查询类型有三个来源**：字符串（交给 Anserini 默认分析）、`JQuery`（已经是 Lucene 查询对象）、`query_generator`（`JQueryGenerator` 子类，定制查询构造）。`pyserini/search/lucene/__init__.py` 导出 `JQuery = autoclass('org.apache.lucene.search.Query')`、`JScoredDoc = autoclass('io.anserini.search.ScoredDoc')`、`JBagOfWordsQueryGenerator` / `JDisjunctionMaxQueryGenerator` 等——**这些名字只是 Java 类的 Python 别名**，不是 Python 实现。

## 怎么实现的

`search(q, k=10, query_generator=None, fields=dict(), strip_segment_id=False, remove_dups=False)` 先看 `self.rm3` / `self.rocchio`：RM3 时第一轮 `search_raw(q, self.rm3.fb_docs, ...)` 取反馈文档，逐个 `self.rm3.get_document_vector(docid, self.index_reader, filter_terms=True)` 抽文档向量，调用 `self.rm3(query=q, document_scores=scores, rel_vectors=rel_feedback_vectors)` 得到扩展查询，再第二轮 `search_raw(rm3_query, k, ...)`。Rocchio 分支取 `hits[:self.rocchio.top_fb_docs]` 与末尾 `bottom_fb_docs` 做正负反馈，同样两轮。

`search_raw()` 的四路分支：有 `query_generator` 时走 `self.object.search(query_generator, q, k)` 或 `search_fields(query_generator, q, jfields, k)`；`isinstance(q, JQuery)` 时直接 `self.object.search(q, k)`，并且**主动抛异常**——`if self.is_using_rm3() and not self.rm3: raise NotImplementedError('RM3 incompatible with search using a Lucene query.')`，注释解释「如果只给 Lucene query，什么算 query 词并不清楚，等想清楚再做」；`fields` 非空且 JQuery 时也拒绝。普通字符串走 `self.object.search(q, k)` 或 `search_fields(q, jfields, k)`，`jfields` 用 `JHashMap` + `JFloat(boost)` 构造。结果循环里 `strip_segment_id` 时对 docid 做 `hit.docid.split('.')[0]`，`remove_dups` 时用 `docids` 集合去重——**注意集合只在 `remove_dups` 为真时才 add**，这是刻意的：默认保留分段文档的多条命中。

`batch_search_raw()` 用 `JArrayList` 打包 queries/qids，调用 `self.object.batch_search(query_strings, qid_strings, int(k), int(threads))`，返回 `{r.getKey(): r.getValue() for r in results.entrySet().toArray()}`。`from_prebuilt_index()` 下载索引后另建 `LuceneIndexReader` 做 `validate()`，注释坦承 "This is janky as we're created a separate LuceneIndexReader for the sole purpose of validating index stats."——**没有从 SimpleSearcher 拿底层 reader 的方法**（引用 Anserini issue 2013）。`set_bm25()` 默认 `k1=0.9, b=0.4`，`set_qld()` 默认 `mu=1000`。

## 关键取舍

**源码事实：** `pyserini/search/lucene/_searcher.py`（723 行）：`LuceneSearcher.__init__` —— `self.object = JSimpleSearcher(index_dir)`；`set_bm25()` —— `self.object.set_bm25(float(k1), float(b))`；`search_raw()` 的 JQuery 分支 —— `raise NotImplementedError('RM3 incompatible with search using a Lucene query.')`；`from_prebuilt_index()` 注释 —— "Currently, the only way to validate stats is to create a separate LuceneIndexReader"。`pyserini/search/lucene/__init__.py`（30 行）—— `JQuery = autoclass('org.apache.lucene.search.Query')`。

**架构推论：** 其一，把打分留在 Java 保证与 Anserini 论文结果逐位一致，代价是 Python 侧无法微调打分细节。其二，对 JQuery + RM3 直接抛错而非猜测，是**宁可拒绝也不静默做错**的研究工具纪律。其三，去重与 segment 剥离放在结果循环里，让同一入口同时支持「分段索引」和「合并索引」两种预构建产物。

**而有一处主核明显更强：** 主核的 `EXPLAIN ANALYZE` 能把打分、过滤、排序每一步的耗时与行数暴露出来；`LuceneSearcher.search_raw()` 只有四路 `if` 分支，运行时走了哪条、Java 侧花了多久，Python 侧没有任何可查询的执行视图——**检索路径不可解释**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/lucene/_searcher.py` | `LuceneSearcher` | 稀疏检索薄壳，`__init__` 建 Java 对象 |
| `pyserini/search/lucene/_searcher.py` | `search_raw` | 四路查询分发与结果后处理 |
| `pyserini/search/lucene/_searcher.py` | `set_bm25` / `set_qld` | 相似度切换（转发到 Java） |
| `pyserini/search/lucene/__init__.py` | `JQuery` / `JScoredDoc` | Java 类的 Python 别名 |

## 参考

- [Pyserini 源码：LuceneSearcher](https://github.com/castorini/pyserini/blob/main/pyserini/search/lucene/_searcher.py)
- [Anserini SimpleSearcher 文档](https://anserini.io/anserini-searcher/)
- [Lucene BM25Similarity API](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)

## 与主核 / AI 的关系

**其一，执行路径可观测性。** `search_raw()` 的四路分支在 Python 里是静态的 `if/elif`，运行时没有「本次走了哪条、各阶段耗时多少」的记录；主核的 `EXPLAIN ANALYZE` 把算子树、实际行数、循环次数都吐出来——**可解释性是数据库比检索工具包成熟的地方**。

**其二，状态与配置视图。** `set_bm25()` 调完 Java 后没有本地字段记录「当前相似度是什么」；主核的 `pg_settings.source` 能区分默认值、配置文件、`ALTER SYSTEM` 来源——**当前配置要可查询**，否则多租户实验里很容易串参数。

**其三，对象生命周期。** `LuceneSearcher` 持有 `self.object` 与 `self.index_reader` 两个 Java 对象，`close()` 只关前者；主核的 `pg_locks` 与 MVCC 可见性让并发会话的读写状态透明——**资源句柄要能枚举、能追踪**。

**其四，重复结果的语义。** `remove_dups` 只在为真时才把 docid 加入集合，默认保留分段命中；主核的 `VACUUM FULL` 与 TOAST 把「逻辑行」与「物理存储」分开——**重复是业务决策，不是存储事故**。

**给 agent 的五条启示**：1）**外部工具的能力要如实映射**——桥接层不要假装自己实现了打分；2）**不支持的组合要主动拒绝**——JQuery + RM3 的 `NotImplementedError` 是好榜样；3）**参数切换要可回读**——把当前相似度/参数存在对象里，便于日志与复现；4）**结果去重要有开关**——不同下游对「同一文档多段命中」的需求不同；5）**预构建索引要校验**——`validate()` 虽 janky，但把「下载错版本」挡在检索之前。
