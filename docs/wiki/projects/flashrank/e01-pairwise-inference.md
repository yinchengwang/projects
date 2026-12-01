---
project: flashrank
feature: pairwise-inference
title: CrossEncoder 批量推理与分数归一化
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [rerank, encode_batch, onnx_input, use_token_type_ids, logits, scores]
---
## 一句话职责

把 `(query, passage)` 对批量编码成 ONNX 张量，跑一次推理，再按 logits 形状归一化打分并降序排序。

## 机制是什么

**`rerank` 的 pairwise 分支（第 220–250 行）是 flashrank 的核心计算路径**，入口注释写着「self.session will be instantiated for ONNX based pairwise CE models」。完整流程是「拼对 → 编码 → 组装张量 → 推理 → 归一化 → 写回排序」六步。

**第一步拼 query-passage 对：**

```python
query_passage_pairs = [[query, passage["text"]] for passage in passages]
```

**这是 cross-encoder 的本质：把 query 与每个 passage 拼成一对，一起过模型**，而不是像 bi-encoder 那样分别编码后算相似度。**`passage["text"]` 是唯一硬取的键**——缺这个键会 `KeyError`。

**第二步批量编码：**

```python
input_text = self.tokenizer.encode_batch(query_passage_pairs)
input_ids = np.array([e.ids for e in input_text])
token_type_ids = np.array([e.type_ids for e in input_text])
attention_mask = np.array([e.attention_mask for e in input_text])
```

**一次 `encode_batch` 把所有对编成 `Encoding` 列表，再分别抽 `ids`、`type_ids`、`attention_mask` 堆成 numpy 数组**。`_get_tokenizer` 里设置的截断/填充在这里生效——三个数组形状一致，可直接喂模型。

**第三步组装 ONNX 输入（含一个巧妙判定）：**

```python
use_token_type_ids = token_type_ids is not None and not np.all(token_type_ids == 0)
onnx_input = {"input_ids": input_ids.astype(np.int64),
              "attention_mask": attention_mask.astype(np.int64)}
if use_token_type_ids:
    onnx_input["token_type_ids"] = token_type_ids.astype(np.int64)
```

**`use_token_type_ids` 判断 `token_type_ids` 是否全为 0**——全零意味着模型不需要段 id（很多单段 cross-encoder 就是这样），于是不把这个张量传给 ONNX。**`input_ids` 与 `attention_mask` 则总是传，且都 `astype(np.int64)`**——ONNX 模型通常要求 int64 输入。

**第四步推理：**

```python
outputs = self.session.run(None, onnx_input)
logits = outputs[0]
```

**`session.run(None, onnx_input)` 的第一个参数 `None` 表示「不做输出裁剪，返回所有输出」**；`outputs[0]` 取第一个输出张量作为 logits。

## 怎么实现的

**归一化按 `logits.shape[1]` 分两路（第 240–244 行）：**

```python
if logits.shape[1] == 1:
    scores = 1 / (1 + np.exp(-logits.flatten()))
else:
    exp_logits = np.exp(logits)
    scores = exp_logits[:, 1] / np.sum(exp_logits, axis=1)
```

- **单列 logits（二分类回归输出）**：用 sigmoid `1/(1+exp(-x))`，`flatten()` 成一维；
- **多列 logits（两分类 softmax）**：先 `np.exp(logits)` 取指数，再取第 1 列（正类）除以该行指数和，得到 softmax 概率。

**这对应两类 cross-encoder 模型的输出头**：有的模型输出单个 logit（如 TinyBERT 的 regression head），有的输出两列（如 MiniLM 的分类 head）。**用形状判断而非模型名判断，让同一段代码覆盖所有 ONNX 模型**——这是很务实的设计。

**写回与排序（第 246–250 行）：**

```python
for score, passage in zip(scores, passages):
    passage["score"] = score
passages.sort(key=lambda x: x["score"], reverse=True)
return passages
```

**`zip(scores, passages)` 按顺序配对**——因为 `encode_batch` 保持输入顺序，`scores[i]` 对应 `passages[i]`。**直接给原 passage dict 加 `score` 键，然后原地降序排序**——调用方传入的列表会被改变。`reverse=True` 让高分在前。

**分数是 numpy 标量（`np.float32` / `np.float64`）**，不是 Python `float`。README 的输出示例里 score 显示为 `0.016847236` 这样的十进制小数，序列化时 numpy 标量通常能正常处理，但严格 JSON 序列化可能需要 `.item()` 转换——源码里没有做这个转换。

**空 passages 的边界**：`encode_batch([])` 返回空列表，三个 numpy 数组为空，`session.run` 拿到空输入会怎样取决于 ONNX 模型——源码没有短路保护。**`RerankRequest` 的缺省 `[]` 会把这个边界直接送到这里**。

## 关键取舍

**源码事实：** `flashrank/Ranker.py` 的 `rerank` pairwise 分支（220–250 行）用 `query_passage_pairs = [[query, passage["text"]] for passage in passages]`、`tokenizer.encode_batch(...)` 抽出 `ids`/`type_ids`/`attention_mask`，`use_token_type_ids = token_type_ids is not None and not np.all(token_type_ids == 0)`，`onnx_input` 用 `astype(np.int64)`，`session.run(None, onnx_input)` 取 `outputs[0]` 为 logits；`logits.shape[1] == 1` 走 sigmoid `1/(1+np.exp(-logits.flatten()))`，否则走 softmax `exp_logits[:,1]/np.sum(exp_logits, axis=1)`；最后 `passage["score"] = score` 并 `passages.sort(key=..., reverse=True)`。

**架构推论：** 「cross-encoder 成对编码」让 query 与 passage 互相 attend，精度高于 bi-encoder，但代价是不能预先缓存 passage 向量。

**架构推论：** 「shape 驱动的归一化」用一个 if 覆盖两类模型输出头，避免为每种模型写分支。

**架构推论：** 「token_type_ids 全零则跳过」是无用输入裁剪，减少不必要的张量传输。

**架构推论：** 「原地写回 + 排序」保留了 passage 的全部元数据，但调用方对象被修改。

**架构推论：** 「无空 batch 短路」让缺省空 passages 直接进 ONNX，可能有边界风险。

**而有一处主核明显更强：** 主核的 `EXPLAIN ANALYZE` 能报告实际行数、循环次数与耗时，**执行策略可观测、可调**；flashrank 的批量推理是黑盒——**没有 batch 大小控制、没有耗时统计、没有内存上限**，对大 passage 集合只能靠调用方自己分批。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `rerank` | 批量重排主方法 |
| `flashrank/Ranker.py` | `encode_batch` | 批量编码 query-passage 对 |
| `flashrank/Ranker.py` | `onnx_input` | ONNX 输入张量字典 |
| `flashrank/Ranker.py` | `use_token_type_ids` | 是否传 token_type_ids |
| `flashrank/Ranker.py` | `logits` | 模型输出 |
| `flashrank/Ranker.py` | `scores` | 归一化后分数 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [ONNX Runtime Python API 文档](https://onnxruntime.ai/docs/get-started/with-python.html)

## 与主核 / AI 的关系

**`encode_batch` 一次性编码所有 query-passage 对，对应主核的并行 Hash Join 批次构建。** PG 的 Hash Join 把 inner 关系一批批构建哈希表，而不是一行一行处理；flashrank 把 N 个 passage 的 `(query, text)` 对一次性 tokenize 成矩阵，**吞吐来自批量而非逐条**。差别是：PG 可以 spill 到磁盘处理超大批次，flashrank 的 batch 大小等于 passage 数量，受内存限制。

**`use_token_type_ids` 的判定对应主核的 `EXPLAIN ANALYZE` 分支裁剪。** PG 的 planner 根据实际列的使用情况决定要不要扫描某列（如覆盖索引 / index-only scan）；flashrank 用 `not np.all(token_type_ids == 0)` 判断这一列是否全零——**全零意味着模型不需要段 id，就不传给 ONNX**。这是「无用输入不传」的运行时优化。

**sigmoid/softmax 双分支对应主核的 `CASE WHEN` / 多态函数。** PG 根据输入类型选择不同的函数实现（`pg_proc` 重载）；flashrank 根据 `logits.shape[1]` 选择不同的归一化公式。**都是「按运行时形状分派」**，但 flashrank 用 if，PG 用 catalog 解析。

**`passage["score"] = score` 就地写回对应主核的 `Projection` / targetlist 计算。** PG 的投影阶段把表达式结果作为新列附加到 tuple；flashrank 把 score 作为新键附加到 passage dict。**原 dict 的 id/text/meta 全部保留**——README 的输出示例印证了这一点。

对 agent 工程最直接的价值有五条。其一，**批量推理要把 batch 作为第一公民**：`encode_batch` + numpy 矩阵是吞吐关键。其二，**无用输入要按运行时判定跳过**：`use_token_type_ids` 避免无意义张量。其三，**输出形状决定后处理**：sigmoid/softmax 双分支要由 shape 驱动。其四，**结果就地附加**：保留上游元数据，减少对象拷贝。其五，**排序方向要显式**：`reverse=True` 让相关性分数高的排前面。
