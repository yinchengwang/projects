---
project: ragatouille
feature: plaid-index-build
title: PLAID 索引构建与后端替换
page_type: feature
schema_version: 1
refs:
  - path: ragatouille/models/index.py
    symbols: [PLAIDModelIndex, ModelIndexFactory, faiss_kmeans, pytorch_kmeans, CollectionIndexer, Indexer]
  - path: ragatouille/models/torch_kmeans.py
    symbols: [compute_pytorch_kmeans, _train_kmeans, KMeans]
---
## 一句话职责

按集合规模自动选量化位数与 KMeans 迭代次数，构造 PLAID 索引，并在小集合上把上游的 FAISS KMeans 替换为纯 PyTorch 实现。

## 机制是什么

`ModelIndex` 是 ABC，声明 `construct` / `load_from_file` / `build` / `search` / `_search` / `_batch_search` / `add` / `delete` / `_export_config` 九个抽象方法与一个 `export_metadata()`。它有三个子类：`FLATModelIndex` 与 `HNSWModelIndex` **只有一行 `index_type = "FLAT"` / `"HNSW"`**，没有任何实现；`PLAIDModelIndex` 才是唯一真正可用的后端。

`ModelIndexFactory._MODEL_INDEX_BY_NAME` 把三种类型映射到类，`construct("auto", ...)` 的注释直接写：**`NOTE: For now only PLAID indexes are supported.`**，然后 `index_type = "PLAID"`。`_raise_if_invalid_index_type` 对非法类型抛 `ValueError("Unsupported index_type...")`。**「声明三种、实装一种」是这里最诚实的源码事实**。

`PLAIDModelIndex.build` 是核心（156–245 行）。它先按集合大小做三档配置：

- `nbits`：`< 10000` 用 4，否则 2——**小集合数据量少，可以花更多 bit 保精度**；
- `kmeans_niters`：`> 100000` 用 4，`> 50000` 用 10，否则 20——**大集合减少迭代次数控制建索引时间**；
- `avoid_fork_if_possible = True`——**禁止 colbert-ai 在 `nranks == 1` 时 fork**。

## 怎么实现的

**后端替换是最有特色的一段。** 当 `len(collection) < 75000 and kwargs.get("use_faiss", False) is False`，`monkey_patching = True`，打印一段长警告：「You are using PLAID with an experimental replacement for FAISS for greater compatibility… considerably slower than FAISS and could cause worse results… pass `use_faiss=True` to revert」。随后：

```python
CollectionIndexer._train_kmeans = self.pytorch_kmeans
```

`pytorch_kmeans = staticmethod(torch_kmeans._train_kmeans)`，`faiss_kmeans = staticmethod(deepcopy(CollectionIndexer._train_kmeans))`——**用 `deepcopy` 保存上游原实现，便于回退**。若 PyTorch 版 `indexer.index(...)` 抛异常，捕获后设 `monkey_patching = False`，再走 `CollectionIndexer._train_kmeans = self.faiss_kmeans` 的 FAISS 路径重建。**这是「实验性替换 + 自动回退」的完整闭环**。

`torch_kmeans._train_kmeans` 先 `torch.cuda.empty_cache()`（若 `use_gpu`），调用 `compute_pytorch_kmeans(sample, config.dim, num_partitions, kmeans_niters, use_gpu)`，对 centroids 做 `torch.nn.functional.normalize(dim=-1)`，GPU 上半精度 `half()`、CPU 上 `float()`。`compute_pytorch_kmeans` 用 `fast_pytorch_kmeans.KMeans(n_clusters=num_partitions, mode="euclidean", max_iter=kmeans_niters, minibatch=...)`；**样本过多时按 `num_partitions * max_points_per_centroid`（256）子采样，过少时打印警告**；`num_partitions > 15000` 启用 minibatch，`> 30000` 减半 batch size；`torch.manual_seed(seed=123)` 固定随机性。

FAISS 路径还检查 GPU 可用性：有 GPU 但只装了 `faiss-cpu` 时打印安装建议并 `time.sleep(5)` 再继续。**索引构建过程本身是「根据硬件/规模动态调参」的工程集合，不是一个固定算法调用**。

## 关键取舍

**源码事实：** `ragatouille/models/index.py`（504 行）里 `FLATModelIndex` / `HNSWModelIndex` 各只有一行 `index_type`；`ModelIndexFactory.construct` 注释「For now only PLAID indexes are supported」。`build` 里 `nbits = 2; if len(collection) < 10000: nbits = 4`，`kmeans_niters` 三档 4/10/20，`monkey_patching = len(collection) < 75000 and kwargs.get("use_faiss", False) is False`。`torch_kmeans.py`（320 行，含大段注释掉的手写实现）的活跃实现只到 75 行，依赖 `fast_pytorch_kmeans.KMeans`。

**架构推论：** 用 monkey-patch 替换上游 KMeans 是**低侵入但高耦合**的选择——不改 colbert-ai 源码就能试新后端，但依赖上游内部符号 `CollectionIndexer._train_kmeans` 的名字稳定。

**架构推论：** 量化位数按集合大小分档，是「小数据保精度 / 大数据保时间」的经验规则，注释明确说这些值「empirically didn't degrade performance at all on 3 benchmarks, more tests required」——**作者自己标注了证据强度有限**。

**架构推论：** 自动回退让实验性后端不会成为可用性瓶颈，但两条路径的 `centroids` 数值精度不同（half vs FAISS），**同一份数据可能得到略有差异的索引**。

**而有一处主核明显更强：** 主核把「索引类型 + 状态 + 重建策略」写进可查询的元数据与能力位（`AM_CAP_INDEX` / `MODALITIES.md` §5 的非目标表），而 PLAID 的 nbits / kmeans_niters / 是否走了 PyTorch 后端只在运行时变量里，索引落盘后难以追溯**当时用了哪条路径**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ragatouille/models/index.py` | `ModelIndex` | 索引 ABC（9 个抽象方法） |
| `ragatouille/models/index.py` | `PLAIDModelIndex` | 唯一实装后端 |
| `ragatouille/models/index.py` | `ModelIndexFactory` | 工厂与 `auto` 选择 |
| `ragatouille/models/index.py` | `build` | nbits / kmeans_niters 分档 |
| `ragatouille/models/index.py` | `faiss_kmeans` / `pytorch_kmeans` | 上游备份与实验替换 |
| `ragatouille/models/index.py` | `CollectionIndexer` / `Indexer` | colbert-ai 索引入口 |
| `ragatouille/models/torch_kmeans.py` | `compute_pytorch_kmeans` | PyTorch KMeans |
| `ragatouille/models/torch_kmeans.py` | `_train_kmeans` / `KMeans` | 替换用质心训练 |

## 参考

- [RAGatouille 源码：models/index.py](https://github.com/AnswerDotAI/RAGatouille/blob/main/ragatouille/models/index.py)
- [ColBERT/PLAID 论文（arXiv:2202.10447）](https://arxiv.org/abs/2202.10447)
- [FAISS 文档](https://faiss.ai/)
- [fast-pytorch-kmeans 仓库](https://github.com/facebookresearch/fast_pytorch_kmeans)

## 与主核 / AI 的关系

PLAID 索引构建与主核（多模态数据库内核 `engine/db/`）在「**索引后端怎么选、怎么换**」这个问题上形成对照。

**其一，声明与实现分离。** `ModelIndex` 声明 FLAT/HNSW/PLAID 三种，但只有 PLAID 有实现；主核同样用 `index_am` 抽象 + 各模态 AM（`MODALITIES.md` §5），**但主核的 `AM_CAP_INDEX` 能力位让「不支持」显式可查**。

**其二，参数按规模自适应。** `nbits` 按 1 万阈值切 4/2，`kmeans_niters` 按 5 万/10 万分档——与主核 CBO 用 `nrows_est` 估行数是同一类「按数据量调策略」的思路（`PLAN-v1.1.md` 步骤 4）。

**其三，后端可替换。** monkey-patch `_train_kmeans` 对应主核把 HNSW 邻接表节点下沉到 `storage/` 以复用定长槽页（`MODALITIES.md` 坑 M2-5）——**两边都在处理「上游组件不满足需求时如何插入自己的实现」**。

**其四，回退路径。** 实验性 PyTorch KMeans 失败回退 FAISS，对应主核 `EXPLAIN` 与执行共用 `plan_push()`（`PLAN-v1.1.md`），**保证「说出来的策略」与「实际执行的策略」不分叉**。

**但有一处主核明显更强：可解释性。** 主核坚持「性能优化的第一产出不是数字，是解释数字的能力（EXPLAIN + 基准分解）」；ragatouille 的量化位数、KMeans 迭代次数、是否 monkey-patch 只写在运行时变量里，索引建完后**无法回答「这个索引当初是怎么建出来的」**。

对 agent 工程最直接的价值有五条。其一，**「声明接口与实装后端要分开记」**：agent 不要假装支持未实现能力。其二，**「按数据规模调参要写清阈值」**：agent 的自适应策略要可审计。其三，**「实验性替换要有自动回退」**：agent 的新模块不能拖垮可用性。其四，**「保存上游实现的副本以便回退」**：`deepcopy` 是小而关键的技巧。其五，**「构建参数必须随索引落盘」**：否则不可复现。
