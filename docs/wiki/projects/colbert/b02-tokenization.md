---
project: colbert
feature: tokenization
title: 查询与文档分词编码
page_type: feature
schema_version: 1
refs:
  - path: colbert/modeling/tokenization/query_tokenization.py
    symbols: [QueryTokenizer, tensorize, max_len, full_length_search, background_maxlen]
  - path: colbert/modeling/tokenization/doc_tokenization.py
    symbols: [DocTokenizer, tensorize, doc_maxlen]
  - path: colbert/modeling/checkpoint.py
    symbols: [Checkpoint, queryFromText, docFromText, pool_embeddings_hierarchical]
---
## 一句话职责

把查询与文档文本转成带 `[Q]` / `[D]` 标记、掩码和 `[MASK]` 补位的定长张量，再编码成归一化的词级向量。

## 机制是什么

**ColBERT 的查询与文档在分词阶段就已经分道扬镳**，不是进了模型才区分。

- **`QueryTokenizer`**：docstring 相关的关键在 `tensorize`——查询默认填到 `query_maxlen`（默认 32），padding 位不是 `[PAD]` 而是 `[MASK]`（`ids[ids == self.pad_token_id] = self.mask_token_id`）。类里还有 `background_maxlen = 512 - self.query_maxlen + 1`，注释 `FIXME: Make this configurable`。`full_length_search` 时走 `max_len(length)`——`min(500, max(query_maxlen, length))`，注释「Ensure that query_maxlen <= length <= 500 tokens」，并且**只允许单条推理**（`assert full_length_search == False or (type(batch_text) == list and len(batch_text) == 1)`）。
- **`DocTokenizer`**：`tensorize` 用 `padding='longest'`、`truncation='longest_first'`、`max_length=(doc_maxlen - 1)`，再 `_insert_prefix_token` 插入 `[D]` 对应的 id 与 mask 位。不像查询那样补 `[MASK]`。
- **`Checkpoint`**（`checkpoint.py`）：docstring「Easy inference with ColBERT」。`__init__` 断言 `self.training is False`，创建 `QueryTokenizer` / `DocTokenizer` 与 `MixedPrecisionManager(True)`；`query` / `doc` 方法都在 `torch.no_grad()` + `amp_manager.context()` 下包一层。`queryFromText` 与 `docFromText` 是文本到向量的最终入口。

**核心洞见：查询补 `[MASK]` 是一种「软查询扩展」**——把空白位变成可学习的 mask token，配合 `attend_to_mask_tokens` 决定是否让它们参与注意力。

## 怎么实现的

**查询侧 `tensorize` 的流水线**：

1. 按 `full_length_search` 决定 `max_length`——默认 `query_maxlen`，否则 `max_len(max_length_in_batch)`。
2. `self.tok(batch_text, padding='max_length', truncation=True, return_tensors='pt', max_length=(max_length - 1))`。
3. `_insert_prefix_token(obj['input_ids'], self.Q_marker_token_id)` 与 `_insert_prefix_token(obj['attention_mask'], 1)`——**把 `[Q]` 标记和它的 mask 位插在最前面**。
4. `ids[ids == self.pad_token_id] = self.mask_token_id`——**padding 变 `[MASK]`**。
5. 若传了 `context`，把背景文本 tokenize 成 `ids_2` / `mask_2`（`max_length=background_maxlen`，跳过首个 `[SEP]`），`torch.cat` 到查询后面——**查询 + 外部上下文拼接**。
6. 若 `config.attend_to_mask_tokens`：`mask[ids == self.mask_token_id] = 1`，并断言 `mask.sum() == mask.size(0) * mask.size(1)`——**所有位都参与注意力**。
7. 若给了 `bsize`，`_split_into_batches` 切批；否则第一次调用会打印输入输出形状（`self.used` 标志）。

**文档侧 `tensorize` 的流水线**：`padding='longest'` + `truncation='longest_first'` + `max_length=(doc_maxlen - 1)`，然后 `_insert_prefix_token(..., D_marker_token_id)` 与 attention mask 插入 1，按 bsize 时用 `_sort_by_length(ids, mask, bsize)` **先按长度排序再切批**，并返回 `reverse_indices` 以恢复原顺序。

**`Checkpoint.docFromText` 的 `keep_dims='flatten'` 分支是索引期的主路径**：逐批 `self.doc(..., keep_dims='return_mask')`，收集 `D` / `mask`，拼回后 `doclens = mask.squeeze(-1).sum(-1).tolist()`，再 `D = D.view(-1, dim); D = D[mask.bool().flatten()].cpu()`——**把所有 passage 的 token 向量拼成一条长带，并用 doclens 记录每段长度**。若 `pool_factor > 1`，调 `pool_embeddings_hierarchical(D, doclens, pool_factor, protected_tokens, showprogress)`：对每个 passage 的 token 嵌入算 cosine 相似度 → `1 - similarities` → `linkage(metric='euclidean', method='ward')` → `fcluster(t=max_clusters, criterion='maxclust')`，按簇求均值，前 `protected_tokens` 个 token 原样保留。**这是「hierarchical token pooling」的真实实现**。

**AMP 的落点**：`MixedPrecisionManager(True)` 的 `context()` 返回 `torch.cuda.amp.autocast()`，`query` / `doc` 在 no_grad + autocast 下执行，**推理期也走混合精度**。

## 关键取舍

**源码事实：** `query_tokenization.py`（115 行）中 `background_maxlen = 512 - self.query_maxlen + 1` 带 `FIXME: Make this configurable`，`max_len` 是 `min(500, max(self.query_maxlen, length))`，`full_length_search` 断言单条；`tensorize` 把 pad id 换成 `mask_token_id`，`attend_to_mask_tokens` 时断言所有 mask 位为 1。`doc_tokenization.py`（62 行）用 `padding='longest'` + `_sort_by_length`。`checkpoint.py`（249 行）的 `docFromText(keep_dims='flatten')` 用 `doclens = mask.squeeze(-1).sum(-1).tolist()` 并把 D 压平；`pool_embeddings_hierarchical` 用 scipy `linkage(method='ward')` + `fcluster(criterion='maxclust')`。

**架构推论：** 「查询补 `[MASK]` 而非 `[PAD]`」是**把空位变成可训练信号**，但也意味着查询长度语义不再由 attention mask 表达。

**架构推论：** 「文档按长度排序切批」是**减少 padding 浪费**：`_sort_by_length` + `reverse_indices` 恢复顺序，代价是额外的索引张量。

**架构推论：** 「flatten 编排一条长带 + doclens」是**把变长文档变成连续存储**：为索引期的 codes/residuals 连续落盘做准备。

**架构推论：** 「hierarchical pooling 用 cosine → ward 聚类」是**有损压缩 token**：`pool_factor > 1` 时用一个可调参数换索引体积，但 `protected_tokens` 保留了特殊位置。

**而有一处主核明显更强：「变长字段的边界要显式且可校验」。** 主核的 tuple 用变长偏移数组（每项 2B 相对起点）明确界定每列数据，解码依赖 schema；ColBERT 的 `doclens` 只是一个长度列表，packed 张量的边界靠它推算，**没有类似 schema 的自描述校验**。

对 agent 工程最直接的价值有五条。其一，**「查询与文档的预处理要允许非对称」**：补 `[MASK]` vs 不补。其二，**「按长度排序切批」**：减少 padding 算力浪费。其三，**「变长序列用长度数组 + 连续存储」**：为磁盘友好布局做准备。其四，**「有损压缩要保留特权位置」**：`protected_tokens` 的思路。其五，**「魔法常量要标注」**：`512 - query_maxlen` 的 FIXME 提醒它该配置化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/modeling/tokenization/query_tokenization.py` | `QueryTokenizer` / `tensorize` | 查询定长张量（115 行） |
| `colbert/modeling/tokenization/query_tokenization.py` | `max_len` / `full_length_search` / `background_maxlen` | 全长度查询与背景拼接 |
| `colbert/modeling/tokenization/doc_tokenization.py` | `DocTokenizer` / `tensorize` | 文档变长张量与长度排序（62 行） |
| `colbert/modeling/checkpoint.py` | `Checkpoint` / `queryFromText` / `docFromText` | 文本到向量的推理入口 |
| `colbert/modeling/checkpoint.py` | `pool_embeddings_hierarchical` | ward 聚类的 token 池化 |

## 参考

- [ColBERT 源码：colbert/modeling/tokenization/query_tokenization.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/modeling/tokenization/query_tokenization.py)
- [ColBERT 源码：colbert/modeling/checkpoint.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/modeling/checkpoint.py)
- [BERT 论文（arXiv:1810.04805）](https://arxiv.org/abs/1810.04805)

## 与主核 / AI 的关系

**ColBERT 的分词编码与主核（多模态数据库内核 `engine/db/`）在「如何把变长输入变成可存储的连续布局」这个问题上同构**：ColBERT 用 `doclens` + 拼平张量；主核用 tuple 的变长偏移数组。

**其一，长度数组对应主核的变长偏移数组。** `doclens = mask.squeeze(-1).sum(-1).tolist()` 记录每段 token 数，像主核 tuple 用 2B 偏移指向变长区——**「长度元数据 + 连续数据区」**。

**其二，按长度排序切批对应主核的页面槽位管理。** `_sort_by_length` 减少 padding，像主核算子尽量把变长记录塞进定长页——**空间效率优先**。

**其三，`[D]`/`[Q]` 标记对应主核的 tuple 头。** 插入 marker token 区分查询/文档，像主核 tuple 头部的 `xmin`/`xmax`/flags——**用固定前缀表达语义**。

**其四，hierarchical pooling 对应主核的 TOAST/压缩。** `pool_factor` 有损压 token，像主核对大字段做压缩存储——**用可调的有损换体积**。

**其五，`attend_to_mask_tokens` 对应主核的配置开关。** 是否让 `[MASK]` 参与注意力由配置控制，像主核用 GUC 开关控制行为——**策略外置**。

**但有一处主核明显更强：「变长字段要能自描述和校验」。** 主核 tuple 的变长偏移数组依赖 schema 解码，schema 从 catalog 拿，字段边界可校验；ColBERT 的 `doclens` 只是裸长度列表，packed 张量边界靠推算，**缺少 schema 级别的自描述**。

对 agent 工程最直接的价值有五条。其一，**「非对称预处理」**：查询/文档用不同补位策略。其二，**「按长度排序切批」**：省 padding 算力。其三，**「长度数组 + 连续存储」**：为磁盘友好做准备。其四，**「有损压缩保留特权位置」**：`protected_tokens`。其五，**「魔法常量要标注可配置化」**：`512 - query_maxlen` 的 FIXME。
