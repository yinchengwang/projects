---
project: pyserini
page_type: overview
display_name: Pyserini
repo: https://github.com/castorini/pyserini
license: Apache-2.0
language: Python
stars: 2239
stars_as_of: 2026-11-29
refs:
  - path: pyserini/search/lucene/_searcher.py
    symbols: [LuceneSearcher, JSimpleSearcher, search_raw, set_bm25, set_qld, batch_search_raw]
  - path: pyserini/fusion/_base.py
    symbols: [reciprocal_rank_fusion, FusionMethod, interpolation, rrf_k]
  - path: pyserini/search/_base.py
    symbols: [get_topics, get_qrels, get_qrels_file, JTopicReader, _download_and_cache, _parse_topics]
---
## 一句话职责

Pyserini 是「可复现 IR 研究工具包」：用 Python 薄壳包装 Anserini/Lucene 的 Java 检索能力，并把 FAISS 稠密检索、encoder、融合与评测拼成一条可组合的实验链路。

## 机制是什么

**Pyserini 的价值不在「自己实现检索」，而在「把检索实验的每一层都做成可替换零件」。** 源码目录 `pyserini/` 提供 136 个 Python 文件、约 2.32 万行，分出五条主线：

- **稀疏检索**：`LuceneSearcher` 包装 Anserini 的 `SimpleSearcher`，`set_bm25()` / `set_qld()` 切换 Lucene 的 `BM25Similarity` / `LMDirichletSimilarity`，打分主体在 Java 侧；
- **稠密检索**：`FaissSearcher` 接受 `QueryEncoder`，把文本编码成 float32 向量交给 FAISS `index.search()`；
- **编码与分析**：`QueryEncoder` / `DocumentEncoder` 定义最小契约，`get_lucene_analyzer()` 生成 Lucene `Analyzer` 并驱动 `JQuery` 构造；
- **融合与评测**：`TrecRun` 用 pandas 表格承载 run，`reciprocal_rank_fusion()` 与 `HybridSearcher` 在结果列表上做二次排序，`trec_eval` / MS MARCO 脚本算指标；
- **数据读取**：`Collection` → `FileSegment` → `SourceDocument` 三层包装磁盘语料，`get_topics()` / `get_qrels()` 从远端元数据定位评测资源。

**三个独有面**：其一，**Java 桥接薄壳**——`autoclass('io.anserini.search.SimpleSearcher')` 把 Java 类拉进 Python，Python 只负责分支与控制；其二，**encoder 与索引解耦**——同一个 `FaissSearcher` 可以喂 DPR、ANCE、TCT-ColBERT 或预编码查询；其三，**run 是一等公民**——不同检索器产出的结果先转成 `TrecRun` 再融合，让「稀疏+稠密」的组合发生在输出侧而非索引侧。

## 怎么实现的

本文按 5 个机制域、10 篇机制页组织，**每组恰好 2 篇**。

**A 组「索引与稀疏检索」**：`a01-lucene-search.md` 讲 `LuceneSearcher.search_raw()` 的四路分支（query generator / JQuery / 字符串 / 字段 boost）与 `set_bm25` / `set_qld` 的相似度切换；`a02-index-reader.md` 讲 `LuceneIndexReader` 如何用 `IndexReaderUtils` 取统计、`validate()` 校验预构建索引、`IndexTerm` / `Posting` 表示倒排项。

**B 组「稠密与重排」**：`b01-faiss-search.md` 讲 `FaissSearcher` 的 encode→float32→FAISS→docid 还原链路与 `normalize_distances` 的 Lucene 风格归一化；`b02-relevance-feedback.md` 讲 `set_rm3(use_python=True)` 如何切到 Python 版 `RM3Reranker`，以及 `RelevanceFeedback.get_document_vector()` 的 df 过滤规则。

**C 组「编码与分析」**：`c01-encoders.md` 讲两个极小基类与 `query_encoder_class_map` 的字符串到类分发；`c02-analysis.md` 讲 `get_lucene_analyzer()` 的多语言 if/elif 链与 `get_term_query()` 的 `analyzer.analyze(term)[0]` 首词取用。

**D 组「融合与评测」**：`d01-hybrid-fusion.md` 讲 `_hybrid_results()` 的并集打分与 `reciprocal_rank_fusion()` 的 `1/(rrf_k+rank)`；`d02-evaluation.md` 讲 `trec_eval` 的 judged@k 伪指标与 MS MARCO 的 `MRR @10` 上限。

**E 组「数据读取与桥接」**：`e01-collection.md` 讲 `Collection` 的三层迭代与跳过计数；`e02-topics-jquery.md` 讲 `get_topics()` 的远端元数据+临时文件原子落盘+`JTopicReader` 解析。

**盘点范围**：341 个 Python 文件、50368 行（顶层 `pyserini/` 136/23238、`scripts/` 112/10514、`tests/` 62/12965、`integrations/` 31/3651）；Java 源码与 jar 不算。`--src-prefix` 取 `pyserini`。

## 关键取舍

**源码事实：** `pyserini/search/lucene/_searcher.py`（723 行）`LuceneSearcher.__init__` 写下 `self.object = JSimpleSearcher(index_dir)`、`self.index_reader = index_reader if index_reader else LuceneIndexReader(index_dir)`——**检索器与读取器是两个独立 Java 对象**；同文件 `set_bm25()` 只做 `self.object.set_bm25(float(k1), float(b))`，一行转发，没有 Python 侧打分公式。`pyserini/search/faiss/_searcher.py`（544 行）`search()` 则完整留在 Python：`emb_q_32 = emb_q.astype('float32')` 后调用 `self.index.search(emb_q_32, k)`，再按 `idx != -1` 过滤空槽。

**架构推论：** 其一，稀疏侧的「可复现」依赖 Java 版本与 Anserini 参数，Python 侧只做编排；稠密侧的向量与过滤逻辑则是 Python 可见、可改。其二，`from_prebuilt_index()` 会下载索引并另建 `LuceneIndexReader` 做 `validate()`——**正确性检查与检索路径刻意分离**，注释直言这是 "janky"。其三，`FaissSearcher` 的 `prebuilt_index_name` 会额外拉一个稀疏索引 `self.ssearcher`，为 PRF 预留跨表示通道。

**而有一处主核明显更强：** Pyserini 的 run 是 pandas DataFrame，融合靠 `clone()` + `rescore()` + `merge()` 的内存重算；主核的 WAL 有持久化的顺序保证、`pg_locks` 能查并发冲突、`EXPLAIN ANALYZE` 能看执行路径——**检索实验跑完即丢中间状态，数据库把状态变成可查询对象**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/lucene/_searcher.py` | `LuceneSearcher` | Anserini 稀疏检索薄壳 |
| `pyserini/index/lucene/_base.py` | `LuceneIndexReader` | 索引统计与校验 |
| `pyserini/search/faiss/_searcher.py` | `FaissSearcher` | 稠密检索入口 |
| `pyserini/analysis/_base.py` | `get_lucene_analyzer` | 多语言分析器工厂 |
| `pyserini/encode/_base.py` | `QueryEncoder` | 查询编码契约 |
| `pyserini/fusion/_base.py` | `reciprocal_rank_fusion` | RRF 融合 |
| `pyserini/trectools/_base.py` | `TrecRun` | run 表格与合并 |
| `pyserini/collection/_base.py` | `Collection` | 语料迭代三层包装 |
| `pyserini/search/_base.py` | `get_topics` | topics/qrels 定位缓存 |

## 参考

- [Pyserini 源码仓库](https://github.com/castorini/pyserini)
- [Anserini 文档](https://anserini.io/)
- [Pyserini GitHub Pages 文档](https://castorini.github.io/pyserini/)
- [Reciprocal Rank Fusion 论文（SIGIR 2009）](https://dl.acm.org/doi/10.1145/1571941.1572114)

## 与主核 / AI 的关系

Pyserini 与主核（PostgreSQL 风格多模态内核）在五个问题上同构，但方向相反——**Pyserini 把重活推给外部（Java FAISS pandas），主核把能力收进内核**。

**其一，索引与查询分离。** `LuceneSearcher` 持有 `JSimpleSearcher` 和 `LuceneIndexReader` 两个对象，对应主核的 `pg_index` 目录与 `EXPLAIN` 计划视图——**一个负责跑、一个负责看**。

**其二，表示可插拔。** `query_encoder_class_map` 把字符串映射到 encoder 类，对应主核 `pg_settings.source` 记录的「默认值 / 配置文件 / ALTER SYSTEM」多来源配置——**同一入口、不同来源**。

**其三，run 合并对应聚合。** `TrecRun.merge()` 按 `(topic, docid)` 分组求和，对应主核并行 Hash Join 的聚合阶段；**但 run 只在内存里活一次，主核的聚合结果可落表、可被 WAL 重放**。

**其四，评测外部进程化。** `trec_eval` 用 `subprocess.Popen` 起 Java 二进制、注释解释不能调 Java main 因为 `System.exit`——对应主核 `COPY` 的批量导入与 `VACUUM FULL` 的离线整理——**重任务走独立进程，避免污染主流程**。

**其五，元数据远端缓存。** `get_topics()` 从固定 commit 的 eval 仓取 `topics.json` 再原子落盘，对应主核 catalog 的持久化与 `pg_locks` 的并发保护——**元数据要可复现、可重放**。

**给 agent 的四条启示**：1）**外部索引要当黑盒，桥接层只做编排**——agent 调向量库时也应只传参、不复制打分逻辑；2）**同一入口要支持多种表示**——把 encoder 当策略注入，而不是写死一种 embedding；3）**中间结果要可命名、可合并**——把每次检索输出存成 run，才能做融合与回溯；4）**评测必须独立且可复现**——指标计算与被测系统分离，固定数据 commit，避免「自己给自己打分」。
