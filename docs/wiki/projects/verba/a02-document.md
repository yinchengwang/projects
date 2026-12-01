---
project: verba
feature: document
title: 文档与块模型
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/document.py
    symbols: [Document]
  - path: goldenverba/components/chunk.py
    symbols: [Chunk]
---
## 一句话职责

定义 Document 与 Chunk 两种核心数据结构，并在构造时就用 spaCy 做语言检测与 NLP 预处理。

## 机制是什么

**Verba 的数据流水线围绕两个结构**：**`Document`（整篇文档）与 `Chunk`（切分后的块）**。

**`Document` 的独特之处是「构造时就做 NLP 预处理」**——**它在 `__init__` 里检测语言、加载对应 spaCy 模型、把 content 处理成 `spacy_doc`**。

**第二个要点是「超大文档分批」**——**`MAX_BATCH_SIZE = 500000`**，**超过就切成 500K 的批次分别处理，再用 `Doc.from_docs(docs)` 合并**。**「大对象分批处理」是防止内存爆炸的标准手法**。

**第三个要点是「Chunk 同时保留带 overlap 与不带 overlap 的内容」**——**`content` 与 `content_without_overlap` 两个字段**。**「检索时用带重叠的，展示时用不带重叠的」**——**这是 overlap 机制的完整实现**。

## 怎么实现的

**`Document.__init__` 的分批处理**：

```python
MAX_BATCH_SIZE = 500000
if len(content) > MAX_BATCH_SIZE:
    docs = []
    detected_language = detect_language(content[0:MAX_BATCH_SIZE])
    nlp = load_nlp_for_language(detected_language)
    for i in range(0, len(content), MAX_BATCH_SIZE):
        docs.append(nlp(content[i : i + MAX_BATCH_SIZE]))
    doc = Doc.from_docs(docs)
else:
    detected_language = detect_language(content)
    nlp = load_nlp_for_language(detected_language)
    doc = nlp(content)
self.spacy_doc = doc
```

**四步**：**检测语言（大文档只看第一块）→ 加载对应 NLP 模型 → 分批或整体处理 → 合并**。**「用第一块的语言代表整篇」是一个务实假设**。

**`Chunk` 的字段**：

```python
self.content = content                      # 带 overlap
self.content_without_overlap = content_without_overlap  # 不带 overlap
self.chunk_id = chunk_id
self.vector = None                          # 嵌入向量（后填）
self.doc_uuid = None                        # 所属文档
self.pca = [0, 0, 0]                        # PCA 可视化坐标
self.start_i / end_i = start_i / end_i      # 原文位置
self.labels = []
```

**「`pca = [0,0,0]` 可视化坐标」是一个产品级字段**——**Verba 有向量可视化 UI**，**所以 Chunk 自带 PCA 坐标**。**「领域对象要包含产品的展示需求」**。

**`to_json` / `from_json` 成对**——**序列化协议双向**。**`Document.to_json` 用 `json.dumps(document.meta)` 把 meta 转成字符串**——**嵌套 dict 存进扁平字段**。

## 关键取舍

**源码事实：** `goldenverba/components/document.py`（144 行）定义 `class Document`（构造参数 title/content/extension/fileSize/labels/source/meta/metadata，构造中 `MAX_BATCH_SIZE = 500000`，超限时按 500K 分批 `detect_language` + `load_nlp_for_language` + `nlp(...)` 后 `Doc.from_docs(docs)` 合并，存 `self.spacy_doc`；`to_json` 用 `json.dumps(document.meta)`）；`goldenverba/components/chunk.py`（52 行）定义 `class Chunk`（字段 `content` / `content_without_overlap` / `chunk_id` / `vector` / `doc_uuid` / `pca=[0,0,0]` / `start_i` / `end_i` / `labels`，`to_json` / `from_json` 成对）。

**架构推论：** 「构造时做 NLP 预处理」是**「数据对象自带处理能力」**。**与 PG 的 `Datum` 是纯值不同**——**这是「活跃数据对象」的设计**，**代价是构造成本高**。

**架构推论：** 「大对象分批 + 合并」是**「有界内存处理无界输入」**。**与 LlamaFactory 的 packing、TE 的分块 GEMM 是同一纪律**。

**架构推论：** 「content 与 content_without_overlap 双字段」是**「检索视图与展示视图分离」**。**与 kotaemon 的 `original_text`/`window` 同构**。

**架构推论：** 「pca 坐标是领域字段」是**「产品需求渗透进数据模型」**。**这有利有弊**——**UI 方便，但领域对象不再纯粹**。

**而有一处主核明显更强：「序列化格式要有版本」。** **Verba 的 `to_json` 没有版本号**，**格式变了无法兼容旧数据**；**Megatron checkpoint 有 `metadata.json` 与 version 字段**。

对 agent 工程最直接的价值有五条。其一，**「大对象分批 + 合并」**：agent 处理超大文档要分批。其二，**「检索视图与展示视图分离」**：agent 的证据与展示要分开。其三，**「能力可放进数据对象」**：agent 的文档对象可自带处理。其四，**「UI 需求渗透数据模型要权衡」**：agent 的领域对象要克制。其五，**「序列化格式要有版本」**：agent 的持久化数据要带版本号。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/document.py` | `Document` | 文档对象（144 行） |
| `goldenverba/components/document.py` | `MAX_BATCH_SIZE=500000` | 大文档分批处理 |
| `goldenverba/components/document.py` | `spacy_doc` | 构造时的 NLP 预处理结果 |
| `goldenverba/components/document.py` | `to_json` | 序列化（meta 用 json.dumps） |
| `goldenverba/components/chunk.py` | `Chunk` | 块对象（52 行） |
| `goldenverba/components/chunk.py` | `content_without_overlap` | 不带重叠的展示内容 |
| `goldenverba/components/chunk.py` | `pca` / `vector` / `doc_uuid` | 可视化与检索字段 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/document.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/document.py)
- [spaCy 文档](https://spacy.io/usage)
- [Megatron 分布式检查点元数据设计](https://github.com/NVIDIA/Megatron-LM)

## 与主核 / AI 的关系

Verba 的文档与块模型与主核（多模态数据库内核）在「**领域对象要承载哪些处理与展示信息**」这个问题上同构。

**「大对象分批 + 合并」在主核里有极其精确的对应：PostgreSQL 的 TOAST 与 `heap` 的大元组处理。** **PG 把超过 2KB 的字段外置到 TOAST 表、切成 chunk**，**查询时按 chunk 拼回**——**「大值分块存储与重组」**。

**「检索视图与展示视图分离（content / content_without_overlap）」在主核里有精确对应：PG 的索引键 vs 堆表行、TOAST 的压缩值 vs 原值**——**「一个逻辑对象两种表示」**。

**「构造时做 NLP 预处理（spacy_doc）」在主核里有非常有意思的对照：PG 的 `tsvector` 与表达式索引。** **PG 可以在插入时就计算好 `tsvector`（**生成列 / 表达式索引**），**避免查询时重复计算**——**「预处理前置」是同一手法**，**代价是写入成本**。

**「pca 坐标渗透数据模型」在主核里有对照**：**PG 的 `pg_statistic` 也为优化器存储统计信息**——**「为特定消费者附加数据」**。**但 PG 把它放在独立的系统表里而非塞进用户元组**——**更干净的分层**。

**「序列化格式要有版本」在主核里有教科书级对应：PG 的 `catversion` 与页面布局版本。** **PG 的页头有版本号**，**格式不兼容时直接拒绝加载**——**「格式演进要有版本号」**。

对 agent 工程最直接的价值有五条。其一，**「大对象分批 + 合并」**：agent 处理超大文档要分批。其二，**「检索视图与展示视图分离」**：agent 的证据与展示要分开。其三，**「预处理前置要权衡写入成本」**：agent 的文档入库时要不要预计算。其四，**「附加数据放独立结构更干净」**：agent 的展示信息别污染领域对象。其五，**「序列化格式要有版本」**：agent 的持久化数据要带版本号。**
