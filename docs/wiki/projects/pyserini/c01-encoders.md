---
project: pyserini
feature: encoders
page_type: feature
schema_version: 1
title: 查询与文档编码器契约
refs:
  - path: pyserini/encode/_base.py
    symbols: [QueryEncoder, DocumentEncoder, load_encoded_queries, _load_embeddings, _mean_pooling]
  - path: pyserini/encode/__init__.py
    symbols: [AutoQueryEncoder, AnceQueryEncoder, DprQueryEncoder, TctColBertQueryEncoder]
---
## 一句话职责

`QueryEncoder` / `DocumentEncoder` 定义 Pyserini 中「文本→向量」的最小契约，让 FAISS、impact index 等下游只依赖 `encode()` / `encode_batch()` 而不依赖具体模型。

## 机制是什么

**两个基类都极简。** `pyserini/encode/_base.py` 里 `DocumentEncoder` 只有一个 `encode(self, texts, **kwargs)` 方法（`pass` 占位）与一个静态 `_mean_pooling(last_hidden_state, attention_mask)`——后者做 mask 加权平均：`input_mask_expanded.unsqueeze(-1).expand(...)`，`sum_embeddings = torch.sum(token_embeddings * input_mask_expanded, 1)`，分母 `torch.clamp(input_mask_expanded.sum(1), min=1e-9)`。**`min=1e-9` 防止空序列除零**，是 Sentence-BERT 风格 pooling 的标准实现。

`QueryEncoder` 稍复杂：`__init__(encoded_queries_dir=None)` 时若给了目录就 `self.embeddings = self._load_embeddings(encoded_queries_dir)`、`self.has_encoded_queries = True`；`encode(query)` 直接 `return self.embeddings[query]`——**预编码查询走字典查表，不跑模型**。`_load_embeddings()` 用 `pd.read_pickle(os.path.join(dir, 'embedding.pkl'))`，再 `dict(zip(df['text'], df['embedding']))`。`load_encoded_queries()` 先判断 `os.path.isdir(encoded_queries)`，是则直接用本地目录，否则 `download_encoded_queries()` 下载（失败返回 None）。

**真正的模型实现都在子类**：`pyserini/encode/__init__.py` 的 `query_encoder_class_map` 把字符串映射到类——`"dpr" → DprQueryEncoder`、`"ance" → AnceQueryEncoder`、`"tct_colbert" → TctColBertQueryEncoder`、`"auto" / "sentence" / "contriever" → AutoQueryEncoder` 等；`document_encoder_class_map` 也有 17 项。可选模型（UniIR / MMEB）用 `try/except ImportError` 包裹，缺失时置 None 而不是让整个包导入失败。

## 怎么实现的

`FaissSearcher.__init__` 里的 `query_encoder` 参数类型标注是 `Union[QueryEncoder, str]`：传字符串就走 `_init_encoder_from_str(query_encoder)`，按 `query_encoder_class_map` 查表实例化；传对象就用实例。`search()` 只调用 `self.query_encoder.encode(query)` 并断言维度——**完全不知道背后是 DPR 还是 ANCE**。`batch_search()` 优先检查 `hasattr(self.query_encoder, 'encode_batch')`，有就批量，没有就逐条 `_enc(q)`。

`JsonlCollectionIterator`（同在 `_base.py`）服务于文档编码：按 `batch_size` / `shard_id` / `shard_num` 切分数据集，`__iter__` 里 `shard_size = int(total_len / self.shard_num)`，`start_idx = self.shard_id * shard_size`，最后一片 `end_idx = total_len`。`_parse_fields_from_info()` 支持字段名直取与 `contents` 按 delimiter 拆两种模式——注释记录了 CACM / SciFact / Fiqa 的尾随换行语义差异，以及 Bright 数据集必须保留尾随空格（否则与 Diver embedding 的余弦相似度掉到 0.87）。**这些数据细节说明 encoder 层不只是模型调用，还包含语料解析的边界处理**。

`load_bert_tokenizer()` / `load_auto_tokenizer()` / `load_roberta_tokenizer()` 用 `warnings.catch_warnings()` 屏蔽上游 tokenizers 的 WordPiece/BPE 弃用警告；`load_auto_tokenizer()` 还在异常时回退 `use_fast=False`——**为了稳定复现而冻结依赖行为**。

## 关键取舍

**源码事实：** `pyserini/encode/_base.py`（307 行）`DocumentEncoder._mean_pooling()` —— `sum_mask = torch.clamp(input_mask_expanded.sum(1), min=1e-9)`；`QueryEncoder.encode()` —— `return self.embeddings[query]`；`_load_embeddings()` —— `pd.read_pickle(...'embedding.pkl')` 后 `dict(zip(df['text'].tolist(), df['embedding'].tolist()))`；`JsonlCollectionIterator` 注释 —— "In Bright datasets, stripping trailing spaces drops the cosine similarity ... to 0.87"。`pyserini/encode/__init__.py`（95 行）—— `"dkrr": DkrrDprQueryEncoder`、`"contriever": AutoQueryEncoder`。

**架构推论：** 其一，用两个极简基类 + class map 实现「模型可插拔」，新增模型只加子类与注册项。其二，预编码查询走 pickle 字典查表，把「跑模型」与「跑实验」分开——**分析阶段不需要 GPU**。其三，尾随空格这种细节被显式保留，说明这套代码把「逐位复现」置于「输入规范化」之上。

**而有一处主核明显更强：** 主核的类型系统与 catalog 让「这一列是什么 embedding 模型产出的」可查询、可约束；Pyserini 的 `embedding.pkl` 只有文本到向量的字典，**没有模型版本、维度、归一化方式的元数据**——换了 encoder 生成同名字典，下游无法察觉。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/encode/_base.py` | `QueryEncoder` | 查询编码契约与预编码加载 |
| `pyserini/encode/_base.py` | `DocumentEncoder` | 文档编码契约与 mean pooling |
| `pyserini/encode/_base.py` | `load_encoded_queries` | 预编码查询下载/本地加载 |
| `pyserini/encode/_base.py` | `JsonlCollectionIterator` | 分片语料读取 |
| `pyserini/encode/__init__.py` | `AutoQueryEncoder` | 字符串到编码器类的注册项 |

## 参考

- [Pyserini 源码：encode/_base.py](https://github.com/castorini/pyserini/blob/main/pyserini/encode/_base.py)
- [Sentence-BERT 论文（arXiv:1908.10084）](https://arxiv.org/abs/1908.10084)
- [Hugging Face Transformers 文档](https://huggingface.co/docs/transformers/)

## 与主核 / AI 的关系

**其一，最小接口即深模块。** `QueryEncoder.encode()` 一行契约让 FAISS 无需知道模型；主核的 SPI 分层（`L3 query/spi` 禁依赖 modalities）同理——**上层只依赖稳定接口**。

**其二，派生数据缺元数据。** `embedding.pkl` 是 `dict(zip(text, embedding))`，没有模型版本与维度；主核 catalog 把列类型、约束、来源记在系统表里——**每个派生向量都要带「谁生成的」**。

**其三，预计算与在线计算分离。** `load_encoded_queries()` 走 pickle 查表，省去在线 GPU；主核的 `COPY` 批量导入与 `VACUUM FULL` 离线整理是同一类「把重活挪出热路径」的思路。

**其四，复现细节是数据。** 尾随空格影响 cosine 相似度到 0.87 的注释，等价于主核 `pg_settings.source` 级别的复现参数——**输入规范化规则要被记录，而不是悄悄做**。

**给 agent 的五条启示**：1）**编码器当策略注入**——下游只认 `encode()` 契约；2）**预编码产物要带签名**——模型/维度/归一化写进 payload；3）**批量与分片是标配**——`encode_batch` 与 `shard_num` 让大数据集可跑；4）**不要静默规范化输入**——尾随空格这类细节要显式决定；5）**可选依赖降级而非崩溃**——`try/except ImportError` 置 None 让核心功能可用。
