---
project: ragatouille
feature: corpus-processing
title: 语料切分与标识生成
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/data/corpus_processor.py
    symbols: [CorpusProcessor, process_corpus, document_splitter_fn, preprocessing_fn]
  - path: ragatouille/data/preprocessors.py
    symbols: [llama_index_sentence_splitter, SentenceSplitter, chunk_overlap]
  - path: ragatouille/RAGPretrainedModel.py
    symbols: [_process_metadata, _process_corpus]
---
## 一句话职责

在建索引之前，把原始文档切成可检索的块、给每篇文档分配稳定 id，并把预处理函数串成一条可组合的链。

## 机制是什么

`CorpusProcessor`（38 行）是整条切分链的最小抽象。构造参数只有两个：`document_splitter_fn`（默认 `llama_index_sentence_splitter`）与 `preprocessing_fn`（默认是 `None`，可传单个 callable 或 callable 列表）。

`process_corpus(documents, document_ids=None, **splitter_kwargs)` 的顺序是：

1. 若 `document_ids` 为 `None`，为每篇文档生成 `str(uuid4())`；
2. 若 `document_splitter_fn` 非空，用它切分：`documents = self.document_splitter_fn(documents, document_ids, **splitter_kwargs)`；
3. 若 `preprocessing_fn` 非空，是 list 就依次 `for fn in ...: documents = fn(documents, document_ids)` 再 return，否则单次调用；
4. 否则原样返回。

**切分器与预处理器都接收 `(documents, document_ids)` 两个参数**——这是个不成文的契约，让每篇文档在切分/预处理后仍然知道自己属于哪个 document_id。源码里 `# TODO CHECK KWARGS` 说明 `**splitter_kwargs` 的透传还没做严格校验。

默认切分器 `llama_index_sentence_splitter`（20 行）用 LlamaIndex 的 `SentenceSplitter`，并做了一个关键计算：`chunk_overlap = min(chunk_size / 4, min(chunk_size / 2, 64))`——**overlap 取 chunk_size 的 1/4、1/2 与常数 64 三者最小值**。它对每篇文档包一层 `[Document(text=doc)]`，再 `node_parser(doc)` 得到 node 列表，产出 `{"document_id": doc_id, "content": node.text}`。

## 怎么实现的

上层 `RAGPretrainedModel._process_metadata` 先校验 id：无 id 则 `uuid4()`，有 id 则检查长度一致、唯一、非空、类型一致——**这是切分前的身份层**。`_process_corpus` 再判断要不要用 `CorpusProcessor`：

```python
if document_splitter_fn is not None or preprocessing_fn is not None:
    self.corpus_processor = CorpusProcessor(...)
    collection_with_ids = self.corpus_processor.process_corpus(
        collection, document_ids, chunk_size=max_document_length)
```

否则直接构造 `{"document_id": x, "content": y}`。之后：

- `pid_docid_map = {index: item["document_id"] for index, item in enumerate(collection_with_ids)}`——**块位置 → 文档 id**；
- `collection = [x["content"] for x in collection_with_ids]`——**只把文本留给模型编码**。

`index()` 里 `split_documents=False` 会把 `document_splitter_fn` 置 `None`，此时 `max_document_length` 不再切块；`add_to_index()` 复用同一套流程，但 `chunk_size` 取自 `self.model.config.doc_maxlen`——**增量索引沿用建索引时的长度约束**。

`llama_index_sentence_splitter` 对 LlamaIndex 新旧版做了兼容：`try: from llama_index import Document ... except ImportError: from llama_index.core import Document ...`——**导入路径兼容层**。

## 关键取舍

**源码事实：** `ragatouille/data/preprocessors.py`（20 行）的 `chunk_overlap = min(chunk_size / 4, min(chunk_size / 2, 64))`；`ragatouille/data/corpus_processor.py`（38 行）的 `process_corpus` 对 `preprocessing_fn` 列表用 `for fn in self.preprocessing_fn: documents = fn(documents, document_ids)` 串联，并留有 `# TODO CHECK KWARGS`。`RAGPretrainedModel._process_metadata` 有四个 `raise ValueError("document_ids must be ...")`。

**架构推论：** 切分与预处理都做成可注入 callable，让 RAGatouille 不绑定任何具体切分库；默认用 LlamaIndex 只是 convenience。

**架构推论：** overlap 用「比例 + 上限」双约束，避免大 chunk 时 overlap 无限增长——**是「按经验调参且写清边界」的做法**。

**架构推论：** id 校验放在切分之前，保证即使切分成多个块，每个块仍能追到合法的 document_id。

**而有一处主核明显更强：**主核的 `COPY` 与类型输入函数有明确的错误码与事务边界（`DESIGN.md` 的错误码体系），而 ragatouille 的切分错一个 id 只抛 `ValueError`，**没有「整批失败还是跳过坏文档」的策略，也没有分片进度可查**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/data/corpus_processor.py` | `CorpusProcessor` | 切分/预处理编排 |
| `ragatouille/data/corpus_processor.py` | `process_corpus` | id→切分→预处理链 |
| `ragatouille/data/corpus_processor.py` | `document_splitter_fn` / `preprocessing_fn` | 可注入 callable |
| `ragatouille/data/preprocessors.py` | `llama_index_sentence_splitter` | 默认句子切分 |
| `ragatouille/data/preprocessors.py` | `SentenceSplitter` / `chunk_overlap` | LlamaIndex 切分器 |
| `ragatouille/RAGPretrainedModel.py` | `_process_metadata` | id 前置校验 |
| `ragatouille/RAGPretrainedModel.py` | `_process_corpus` | 生成 pid_docid_map |

## 参考

- [RAGatouille 源码：data/corpus_processor.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/data/corpus_processor.py)
- [LlamaIndex SentenceSplitter 文档](https://docs.llamaindex.ai/en/stable/api_reference/node_parsers/sentence_splitter/)
- [PostgreSQL COPY 文档](https://www.postgresql.org/docs/current/sql-copy.html)

## 与主核 / AI 的关系

语料切分与标识生成对应主核（多模态数据库内核 `engine/db/`）的「**数据进入时怎么归一、怎么保持身份可追溯**」。

**其一，注入式切分器对应类型输入函数。** `document_splitter_fn` 是可替换的 callable，与 PG 的 `typinput` 统一入口同构——**入口固定、实现可换**。

**其二，id 前置校验对应约束检查。** `_process_metadata` 的长度/唯一/非空/类型一致四检查，与主核在写入前做约束校验同构——**坏数据在进入昂贵流程前被挡住**。

**其三，切分后保留 document_id 对应父行引用。** 每个块带 `document_id`，与主核 TOAST（大值外置、行里留指针）同构——**切分单元要能回连原始单元**。

**其四，预处理链对应执行器管道。** `preprocessing_fn` 列表顺序执行，与主核 SQL 执行器的一串算子同构——**每步接收上一步的输出**。

**但有一处主核明显更强：**主核 `COPY` 有明确的错误码、事务边界与部分失败语义；ragatouille 的 `CorpusProcessor` 遇到坏文档直接抛异常，**没有「跳过坏行继续」或「批量进度可查」的能力**，也没有切分结果落盘校验。

对 agent 工程最直接的价值有五条。其一，**「切分器可注入、默认实现可换」**：agent 的文档处理要能适配不同来源。其二，**「overlap 用比例加常数上限」**：agent 分块要防大文档失控。其三，**「身份校验前置到切分之前」**：agent 接外部 id 先校验。其四，**「切分后保留父 id」**：agent 命中块要能回溯原文。其五，**「预处理做成有序链」**：agent 的数据清洗要可组合。
