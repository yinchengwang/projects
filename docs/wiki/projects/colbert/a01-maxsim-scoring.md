---
project: colbert
feature: maxsim-scoring
title: 词级 MaxSim 打分
page_type: feature
schema_version: 1
refs:
  - path: colbert/modeling/colbert.py
    symbols: [colbert_score, colbert_score_reduce, colbert_score_packed, score, segmented_maxsim]
---
## 一句话职责

把「查询词向量矩阵 × 文档词向量矩阵」算成一个相关性标量：每个查询 token 对所有文档 token 取最大内积，再沿查询维求和（MaxSim）。

## 机制是什么

**ColBERT 不是「一句查询压成一个向量、一段文档压成一个向量，然后算一次余弦」**，而是**保留每个 token 的向量**，让查询的每个词去文档里找「最像它的那个词」，**把每行的最大值加起来**。

源码里这件事由 `colbert/modeling/colbert.py` 的三个纯函数承担，分工很清楚：

- **`colbert_score(Q, D_padded, D_mask, config)`**：**面向 padded 张量的标准入口**。docstring 原话是「Supply sizes Q = (1 | num_docs, *, dim) and D = (num_docs, *, dim)」，并说明「If Q.size(0) is 1, the matrix will be compared with all passages. Otherwise, each query matrix will be compared against the *aligned* passage」——**同一函数兼容「一查询多文档」与「多查询对齐文档」两种形态**。
- **`colbert_score_packed(Q, D_packed, D_lengths, config)`**：**面向 packed（拼接）张量的入口**，docstring 明确「Works with a single query only」。
- **`colbert_score_reduce(scores_padded, D_mask, config)`**：**两入口共用的归约层**——**掩码 → 逐行最大 → 全查询求和**，并在这里分岔出 `flipr` 变体。

**这就是「late interaction」的落点**：交互不在编码阶段被压扁，而留到打分时才发生，代价是每篇文档要存一整串 token 向量。

## 怎么实现的

**标准路径只有一行矩阵乘。** `colbert_score` 先按 `config.total_visible_gpus > 0` 决定是否把 `Q` / `D_padded` / `D_mask` 搬到 CUDA，再做三项断言（`Q.dim() == 3`、`D_padded.dim() == 3`、`Q.size(0) in [1, D_padded.size(0)]`），核心计算是：

```python
scores = D_padded @ Q.to(dtype=D_padded.dtype).permute(0, 2, 1)
return colbert_score_reduce(scores, D_mask, config)
```

**`D_padded @ Q^T` 的结果形状是 `(文档数, 文档 token 数, 查询 token 数)`**——**每个 `(文档 i, 文档词 j, 查询词 k)` 一个内积**。`Q` 被 cast 成 `D_padded.dtype`，是因为 GPU 路径下文档向量是 `half()`，两侧 dtype 必须一致。

**归约层先把 padding 的位置毒化。** `colbert_score_reduce` 里：

```python
D_padding = ~D_mask.view(scores_padded.size(0), scores_padded.size(1)).bool()
scores_padded[D_padding] = -9999
scores = scores_padded.max(1).values
```

**文档侧 padding 位被置成 `-9999`**，于是 `max(1)`（沿文档 token 维）绝不会选中填充位。注意注释 `TODO: Wherever this is called, pass config=` 与 `EVENTUALLY: Consider masking with -inf for the maxsim (or enforcing a ReLU)`——**`-9999` 是作者自认的权宜值，不是数学上的负无穷**。

**归约层还内建了第二个交互模式。** `assert config.interaction in ['colbert', 'flipr']`：默认分支就是 `scores.sum(-1)`（每行最大再求和）；`flipr` 分支额外断言 `query_maxlen == 64`，取 `K1 = query_maxlen // 2`（32）个查询位做 `topk` 求和，再对 `scores[:, query_maxlen:]` 取 `K2 = 8` 个「背景 token」位求和，返回 `A + B`。**即「主查询位 + 少量背景位」的两段式打分**。

**packed 路径为 CPU 准备了 C++ 扩展。** `colbert_score_packed` 里 `Q = Q.squeeze(0)`，算完 `D_packed @ Q.T` 后分岔：GPU 或 `flipr` 时用 `StridedTensor(...).as_padded_tensor()` 转回 padded 再走 `colbert_score_reduce`；否则 `return ColBERT.segmented_maxsim(scores, D_lengths)`。`ColBERT.try_load_torch_extensions` 的条件是 `if hasattr(cls, "loaded_extensions") or use_gpu: return`——**GPU 上用 torch 算子，只有 CPU 才加载 `segmented_maxsim.cpp`（`-O3` 编译）**，加载成功打上 `cls.loaded_extensions = True`。

## 关键取舍

**源码事实：** `colbert/modeling/colbert.py`（202 行）中，`colbert_score` 的矩阵乘是 `D_padded @ Q.to(dtype=D_padded.dtype).permute(0, 2, 1)`；`colbert_score_reduce` 用 `scores_padded[D_padding] = -9999` 屏蔽 padding 后 `max(1).values`，默认返回 `scores.sum(-1)`，`flipr` 分支断言 `query_maxlen == 64` 并取 `K1 = 32`、`K2 = 8`；`colbert_score_packed` 的注释是「Works with a single query only」，CPU 分支交给 `ColBERT.segmented_maxsim`。

**架构推论：** 「保留 token 级交互」换来的是**检索质量的表达力**——一个查询词的匹配不会被整句平均向量稀释。

**架构推论：** 「padded / packed 双入口」是**存储布局与计算内核的解耦**：磁盘上按 passage 连续存（packed），打分时按需 padded 或走分段内核。

**架构推论：** 「`-9999` 而非 `-inf`」是**工程权宜**：配合 float16 够用，但留下了注释里的 TODO——**魔法数字要有边界说明，否则换精度就埋雷**。

**架构推论：** 「GPU 走 torch、CPU 走 C++ 扩展」是**按硬件选内核**：GPU 上避免自建 kernel 的维护成本，CPU 上用 `-O3` 分段 MaxSim 补性能。

**而有一处主核明显更强：「掩码要在数值语义上正确」。** 主核的 MVCC 可见性判断是离散的布尔判定（`xmin`/`xmax` 决定版本可见），不会用「`-9999` 近似负无穷」这种精度相关的哨兵值；ColBERT 这里一旦换成不同数值范围，padding 位就可能参与 MaxSim。

对 agent 工程最直接的价值有五条。其一，**「交互留到最后一刻」**：agent 的查询与文档表示不要过早压扁。其二，**「同一打分函数兼容一对多与多对多」**：用形状断言明确契约。其三，**「掩码用显式语义而非魔法值」**：能布尔就别用数值哨兵。其四，**「按硬件选内核、接口保持一致」**：把加速藏在实现层。其五，**「变体模式放在归约层而非入口层」**：`flipr` 只在 `colbert_score_reduce` 分岔，入口不用改。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/modeling/colbert.py` | `colbert_score` | padded 张量的标准 MaxSim 入口 |
| `colbert/modeling/colbert.py` | `colbert_score_reduce` | 掩码 + `max(1)` + `sum(-1)` 归约层 |
| `colbert/modeling/colbert.py` | `colbert_score_packed` | packed 张量入口（单查询） |
| `colbert/modeling/colbert.py` | `score` | `ColBERT.score` 按 `similarity == 'l2'` 分岔到手写公式或 `colbert_score` |
| `colbert/modeling/colbert.py` | `segmented_maxsim` | CPU 上的 C++ 分段 MaxSim 扩展 |

## 参考

- [ColBERT 论文（arXiv:2004.12832）](https://arxiv.org/abs/2004.12832)
- [ColBERT 源码：colbert/modeling/colbert.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/modeling/colbert.py)
- [PyTorch torch.as_strided 文档](https://pytorch.org/docs/stable/generated/torch.as_strided.html)

## 与主核 / AI 的关系

**ColBERT 的 MaxSim 与主核（多模态数据库内核 `engine/db/`）在「一个查询如何对候选集做细粒度比较」这个问题上给出两种答案**：ColBERT 保留每个 token 的向量、逐词比对再求和；主核的向量模态走 HNSW/BM25 等索引，把候选筛选与精确比较分开。

**其一，接口与内核分离。** `colbert_score` / `colbert_score_packed` 两个入口对应主核的 `IndexAmRoutine`（索引访问方法）——**同一语义、不同存储布局走不同实现**。主核的 `hnsw_search.c` 与 `bm25.c` 也是同一查询语言下的不同执行路径。

**其二，掩码的语义强度。** `-9999` 哨兵对应主核 MVCC 的 `xmin`/`xmax` 离散判定——**后者是布尔语义，不会因数值精度失效**，这是 ColBERT 明显弱于主核的地方。

**其三，packed/padded 双视图对应主核的「索引键 vs 堆表行」。** 索引里存 RID（紧凑键），堆表里存元组（可消费的行）；ColBERT 磁盘上是 packed codes/residuals，打分时按需 padded——**存储形态与使用形态分离**。

**其四，按硬件选内核对应主核的平台抽象。** CPU 走 C++ 扩展、GPU 走 torch，像主核用 `put_u16/put_u32` 统一页内字节序而把平台差异留在底层。

**其五，变体放在归约层对应主核的算子下推。** `flipr` 只在 `colbert_score_reduce` 里分岔，像主核把谓词下推到索引扫描而不改上层执行器。

**但有一处主核明显更强：「执行路径要可观测」。** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type` 的对应设计，能回答「走了哪条索引、花了多少时间」；ColBERT 的打分只是纯函数，没有「解释分数是怎么来的」的路径记录。

对 agent 工程最直接的价值有五条。其一，**「交互留到最后一刻」**：agent 的查询与文档表示不要过早压扁。其二，**「一对多/多对多同接口」**：用形状断言明确契约。其三，**「掩码用布尔语义而非数值哨兵」**：能显式就别近似。其四，**「存储布局与计算内核解耦」**：packed 磁盘 + padded 计算。其五，**「变体在最内层分岔」**：减少入口层的条件爆炸。
