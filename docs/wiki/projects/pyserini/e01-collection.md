---
project: pyserini
feature: collection
page_type: feature
schema_version: 1
title: 集合与文档读取
refs:
  - path: pyserini/collection/_base.py
    symbols: [Collection, FileSegment, SourceDocument, JCollections, JFileSegment]
  - path: pyserini/collection/_collection_support.py
    symbols: [Cord19Article, is_full_text, body, cord_uid]
---
## 一句话职责

`Collection` 把磁盘上的语料目录包装成三层可迭代结构——集合 → 文件段 → 源文档，让索引/编码管线用统一接口消费不同格式的语料。

## 机制是什么

**三层包装对应 Anserini 的三个 Java 概念。** `pyserini/collection/_base.py` 顶部 `JFileSegment = autoclass('io.anserini.collection.FileSegment')`、`JSourceDocument = autoclass('io.anserini.collection.SourceDocument')`，`JCollections` 枚举列出 13 种集合类：`AclAnthology` / `JsonCollection` / `TrecCollection` / `TrecwebCollection` / `Cord19AbstractCollection` / `ClueWeb09Collection` / `WashingtonPostCollection` / `WikipediaCollection` 等——**格式差异被 Java 侧的集合类吸收**。

`Collection.__init__(collection_class, collection_path)` 把路径转成 `JPaths.get(collection_path)`，`_get_collection()` 用 `JCollections[self.collection_class].value(self.collection_path)` 实例化，并持有 `self.collection_iterator = self.object.iterator()`。`__next__()` 从 Java iterator 取 `FileSegment(fs, fs.getSegmentPath())`——**每次 next 返回一个文件段而非文档**。

`FileSegment.__next__()` 取 `SourceDocument(d, ...)`，关键在停止条件：当 iterator 耗尽时，若 `self.object.getErrorStatus()` 为真，`logger.error` 并 `self.collection.counters.errors.increment()`；若 `skipped = self.object.getSkippedCount()` 大于 0，`counters.skips.increment(skipped)` 并 warning；然后 `self.object.close()` 再 `raise StopIteration`。**跳过计数与错误计数是语料质量的可观测面**——CORD-19 / ClueWeb 这类脏语料不可避免。`segment_name` 用 `re.sub(r'\\|\/', '-', ...)` 把相对路径变成日志标签。

`SourceDocument` 构造时 `isinstance(document, JSourceDocument)` 校验，缓存 `self.id` / `self.indexable` / `self.contents` / `self.raw` 四个字段——**indexable 标志决定这条文档是否进入索引**。

## 怎么实现的

`Cord19Article`（`_collection_support.py`，78 行）是 Python 侧的专用解析：构造时 `self.json = json.loads(doc)`，用 `if 'cord_uid' in self.json` 判断摘要版、`elif 'paper_id' in self.json` 判断全文版，否则 `raise TypeError`——**用字段存在性判别数据形态**。`is_full_text()` 读 `json['has_full_text']`；`title()` 全文走 `json['metadata']['title']`、摘要走 `json['csv_metadata']['title']`，`except KeyError` 返回空串；`abstract()` 统一用 `csv_metadata['abstract']`，注释解释「全文文章也从 metadata 取摘要，即使全文里有」；`body()` 全文时返回 `[entry['text'] for entry in json['body_text']]`。`bib_entries()` / `cord_uid()` / `metadata()` 直接取字段。

`Collection` 与 `Generator`（在 index 模块）衔接：`Generator.create_document(document)` 调 `self.object.createDocument(document.object)` 把 `SourceDocument` 的 Java 对象转成 Lucene Document——**collection 只读、generator 才写**。`JIndexHelpers.JArgs()` 设 `storeContents=True` / `storeRaw=True` / `dryRun=True`，复用 Anserini 的参数对象而不真建索引。`pyserini.encode.JsonlCollectionIterator` 是另一条纯 Python 路径，按 `batch_size` / `shard_num` 切 JSONL 与多模态字段。

## 关键取舍

**源码事实：** `pyserini/collection/_base.py`（155 行）`FileSegment.__next__()` —— `if self.object.getErrorStatus(): ... self.collection.counters.errors.increment()`、`skipped = self.object.getSkippedCount()`、`self.collection.counters.skips.increment(skipped)`；`SourceDocument.__init__` —— `if not isinstance(document, JSourceDocument): raise TypeError('Invalid JSourceDocument!')`。`pyserini/collection/_collection_support.py`（78 行）`Cord19Article.__init__` —— `if 'cord_uid' in self.json: self.full_text = False; elif 'paper_id' in self.json: self.full_text = True; else: raise TypeError`。

**架构推论：** 其一，三层迭代把「文件级错误」与「文档级跳过」分开计数，便于定位坏语料；其二，用 Java 集合类吸收格式差异，Python 侧只保留 CORD-19 这类需要特殊字段处理的解析器——**只在必要时增加 Python 代码**。其三，`except KeyError: return ''` 的宽松策略让缺字段文档不中断整批读入，但错误被静默吞掉。

**而有一处主核明显更强：** 主核的 `COPY` 导入有明确的行数、错误行、约束冲突反馈，WAL 保证部分失败可回滚；`Collection` 的跳过计数只记到 `Counters.skips`，**没有跳过原因、没有落盘的坏样本、不能重放**——语料质量问题只能靠日志事后追查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/collection/_base.py` | `Collection` | 集合层可迭代包装 |
| `pyserini/collection/_base.py` | `FileSegment` | 文件段层，统计错误与跳过 |
| `pyserini/collection/_base.py` | `SourceDocument` | 源文档层（id/indexable/contents/raw） |
| `pyserini/collection/_base.py` | `JCollections` | 13 种 Java 集合类枚举 |
| `pyserini/collection/_collection_support.py` | `Cord19Article` | CORD-19 专用解析 |

## 参考

- [Pyserini 源码：collection/_base.py](https://github.com/castorini/pyserini/blob/main/pyserini/collection/_base.py)
- [Anserini 集合文档](https://anserini.io/anserini-collections/)
- [CORD-19 数据集](https://www.kaggle.com/datasets/allen-institute-for-ai/CORD-19-research-challenge)

## 与主核 / AI 的关系

**其一，分批读取对应 COPY。** `Collection → FileSegment → SourceDocument` 三层迭代与主核 `COPY` 的分批导入同构，但缺少行数回执与错误行详情——**导入反馈要结构化**。

**其二，跳过计数与错误处理。** `counters.skips` / `counters.errors` 是计数器而非记录；主核 WAL 能定位失败事务并回滚——**坏数据要可定位、可重放**。

**其三，格式适配在外部层。** `JCollections` 枚举把格式差异交给 Java；主核的 SPI 层隔离 modalities，禁止模态间互相依赖——**适配器要放在独立层**。

**其四，字段判别即弱 schema。** `Cord19Article` 用 `'cord_uid' in json` 判形态，等价主核对 TOAST / 变长列的显式处理——**形态判别要写清规则**。

**给 agent 的五条启示**：1）**读取器要分层**——集合/文件段/文档三层让错误处理有落点；2）**跳过要计数更要留样**——至少记 docid 与原因；3）**格式差异交给适配器**——核心逻辑别掺格式判断；4）**缺失字段策略要显式**——`return ''` 会吞掉数据质量问题；5）**只读与可写要分离**——collection 只读，generator 才写索引。
