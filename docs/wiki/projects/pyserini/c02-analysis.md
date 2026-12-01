---
project: pyserini
feature: analysis
page_type: feature
schema_version: 1
title: Analyzer 与查询构造
refs:
  - path: pyserini/analysis/_base.py
    symbols: [get_lucene_analyzer, Analyzer, compute_document_vector, JAnalyzerUtils, JWhiteSpaceAnalyzer]
  - path: pyserini/search/lucene/querybuilder.py
    symbols: [get_term_query, get_boolean_query_builder, get_boost_query, JBooleanClauseOccur]
---
## 一句话职责

`pyserini/analysis` 把 Lucene 的多语言 Analyzer 包装成 Python 可调用对象，`pyserini/search/lucene/querybuilder.py` 再用这些分析器构造 `JTermQuery` / `BoostQuery` / `BooleanQuery`。

## 机制是什么

**分析器全是 Java 类，Python 只做工厂与包装。** `pyserini/analysis/_base.py` 顶部用 `autoclass` 引入二十多个 Analyzer：`JArabicAnalyzer` / `JBengaliAnalyzer` / `JCJKAnalyzer` / `JDefaultEnglishAnalyzer` / `JWhiteSpaceAnalyzer` 等，还有 Anserini 特有的 `JTweetAnalyzer` / `JHuggingFaceTokenizerAnalyzer`。**注意符号名是 `JWhiteSpaceAnalyzer`（大写 S），它 autoclass 的目标是 `org.apache.lucene.analysis.core.WhitespaceAnalyzer`**——Python 别名与 Java 类名大小写不一致，是读源码时容易踩的坑。

`get_lucene_analyzer(language='en', stemming=True, stemmer='porter', stopwords=True, huggingFaceTokenizer=None)` 是一条长 if/elif 链：`'zh'`/`'ko'` → `JCJKAnalyzer()`（中日韩统一用二元切分）；`'tweet'` → `JTweetAnalyzer()`；`'hgf_tokenizer'` → `JHuggingFaceTokenizerAnalyzer(huggingFaceTokenizer)`；`'en'` 最细——四个组合分支：`newStemmingInstance(stemmer)` / `newStemmingInstance(stemmer, JCharArraySet.EMPTY_SET)` / `newNonStemmingInstance()` / `newNonStemmingInstance(JCharArraySet.EMPTY_SET)`，分别对应 stemming×stopwords 的四种开关；其它语言码直接返回对应 Analyzer；否则 `raise ValueError('Invalid configuration.')`。

`Analyzer` 包装类做三件事：`analyze(text)` 调 `JAnalyzerUtils.analyze(analyzer, text)` 把 `results.toArray()` 转成 Python list；`compute_document_vector(text)` 调 `JAnalyzerUtils.computeDocumentVector()` 生成 `{term: tf}` 字典；构造时校验 `isinstance(analyzer, JAnalyzer)`，否则 `TypeError('Invalid JAnalyzer!')`。

## 怎么实现的

`querybuilder.py` 定义了四个 Java 别名：`JTerm = autoclass('org.apache.lucene.index.Term')`、`JBooleanClause`、`JBoostQuery`、`JTermQuery`，加上 Anserini 的 `JQueryGeneratorUtils`。`JBooleanClauseOccur` 枚举通过 `JQueryGeneratorUtils.getBooleanClauseShould()` / `getMust()` / `getMustNot()` / `getFilter()` 取 Java 常量——**连布尔子句类型都从 Java 拿，不自己造**。

`get_term_query(term, field='contents', analyzer=get_lucene_analyzer())` 先把 analyzer 包成 `Analyzer` 对象，然后 `JTermQuery(JTerm(field, analyzer.analyze(term)[0]))`——**只取分词结果的第一个 token** 作为 term query。这个 `[0]` 很关键：多词输入不会展开成短语查询，而是静默只用首词。`get_boost_query(query, boost)` 一行 `JBoostQuery(query, boost)`。`get_boolean_query_builder()` 返回 Java builder，供 RM3 构造 should 子句（见 b02）。

`LuceneSearcher.set_analyzer(analyzer)` / `set_language(language)` 把分析器设置转发给 Java searcher；`set_language()` 让 Anserini 按语言码自动选 Analyzer。`analyze()` 在 `LuceneIndexReader` 里也有同款实现——不指定 analyzer 时用 Anserini 默认，指定时走传入对象。**分析器的选择贯穿索引与查询两侧，是「可复现」的隐形前提**。

## 关键取舍

**源码事实：** `pyserini/analysis/_base.py`（172 行）`get_lucene_analyzer()` —— `elif language.lower() in ['zh', 'ko']: return JCJKAnalyzer()`；英文四分支 —— `JDefaultEnglishAnalyzer.newStemmingInstance(stemmer, JCharArraySet.EMPTY_SET)`；`Analyzer.compute_document_vector()` —— `java_tf_vector = JAnalyzerUtils.computeDocumentVector(self.analyzer, text)`。`pyserini/search/lucene/querybuilder.py`（91 行）—— `JTermQuery(JTerm(field, analyzer.analyze(term)[0]))`；`JBooleanClauseOccur.should = JQueryGeneratorUtils.getBooleanClauseShould()`。

**架构推论：** 其一，把语言到 Analyzer 的映射硬编码成 if/elif，好处是依赖清晰，坏处是新增语言必须改源码。其二，`analyze(term)[0]` 只取首词，适合单元测试里构造单 term 查询，但不适合生产多词输入——**这是个明确的工具函数边界**。其三，中文/韩文统一走 CJKAnalyzer 二元切分，与英文的 porter 词干化并列，体现了「不同语言不同策略」。

**而有一处主核明显更强：** 主核的全文检索分析器配置能通过 `pg_settings.source` 查到来源、通过 catalog 关联到具体索引列；Pyserini 的 Analyzer 是运行时 Python 对象，建索引时用了哪个 analyzer 没有落在索引元数据里——**分析器配置不可回读**，换一个 `stemmer` 可能让同一查询得出不同结果却无从追查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/analysis/_base.py` | `get_lucene_analyzer` | 语言码到 Analyzer 的工厂 |
| `pyserini/analysis/_base.py` | `Analyzer` | Analyzer 包装与 tf 向量计算 |
| `pyserini/analysis/_base.py` | `JAnalyzerUtils` | 分析工具类 Java 别名 |
| `pyserini/analysis/_base.py` | `JWhiteSpaceAnalyzer` | WhitespaceAnalyzer Java 别名 |
| `pyserini/search/lucene/querybuilder.py` | `get_term_query` | 构造单 term 查询 |
| `pyserini/search/lucene/querybuilder.py` | `get_boolean_query_builder` | 取 Java BooleanQuery builder |

## 参考

- [Pyserini 源码：analysis/_base.py](https://github.com/castorini/pyserini/blob/main/pyserini/analysis/_base.py)
- [Lucene Analysis 包文档](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/package-summary.html)
- [Anserini 文档](https://anserini.io/)

## 与主核 / AI 的关系

**其一，分析器是隐形配置。** `get_lucene_analyzer()` 的 stemmer / stopwords 组合决定检索语义；主核的 `pg_settings.source` 把配置来源透明化——**影响结果的设置必须能查到当前值与来源**。

**其二，索引与查询共用分析路径。** `set_analyzer()` 与 `LuceneIndexReader.analyze()` 走同一 Analyzer；主核的全文检索索引与查询也共享文本搜索配置——**两侧不一致是检索 bug 的头号来源**。

**其三，别名与真身的映射。** `JWhiteSpaceAnalyzer` → `WhitespaceAnalyzer` 的大小写差异，相当于主核 SPI 层对外部类型的适配——**桥接层要记录映射，否则排障时找不到真实类型**。

**其四，语言策略要显式。** `zh`/`ko` 统一 `JCJKAnalyzer` 二元切分，对应主核对不同模态走不同索引路径——**模态/语言差异要在入口处分流**。

**给 agent 的五条启示**：1）**检索配置要可回读**——记录 analyzer、stemmer、stopwords，别只记模型名；2）**索引与查询共用同一分析器实例配置**——避免训练/推理不一致；3）**工具函数边界要写清**——`analyze(term)[0]` 只取首词，别拿去做多词查询；4）**别名要可追溯**——Python 名到 Java 类的映射要有文档；5）**多语言策略要显式列出**——别让默认分支静默吞掉不支持的语言。
