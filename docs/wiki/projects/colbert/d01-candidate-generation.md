---
project: colbert
feature: candidate-generation
title: IVF 候选生成与变长存储
page_type: feature
schema_version: 1
refs:
  - path: colbert/search/candidate_generation.py
    symbols: [CandidateGeneration, get_cells, generate_candidates, generate_candidate_pids]
  - path: colbert/search/strided_tensor_core.py
    symbols: [StridedTensorCore, _create_view, _create_mask, as_padded_tensor, offsets]
---
## 一句话职责

用查询向量对 IVF 质心打分选出 ncells 个探针，从倒排表取出候选 passage id；并用 `StridedTensor` 把变长数据统一成可批量取用的 packed/padded 视图。

## 机制是什么

**候选生成是「先找桶、再取内容」**。`CandidateGeneration`（`candidate_generation.py`，64 行）是 `IndexScorer` 的基类之一，依赖 `self.codec.centroids`（质心）与 `self.ivf`（一个 `StridedTensor`）。

- **`get_cells(Q, ncells)`**：`scores = self.codec.centroids @ Q.T` 算每个质心对查询的分数。`ncells == 1` 时 `scores.argmax(dim=0, keepdim=True).permute(1, 0)`；否则 `scores.topk(ncells, dim=0, sorted=False).indices.permute(1, 0)`。然后 `cells.flatten().contiguous().unique(sorted=False)`——**多个查询词命中的质心去重**。
- **`generate_candidate_pids(Q, ncells)`**：`cells, scores = get_cells(...)`，再 `pids, cell_lengths = self.ivf.lookup(cells)`——直接从 IVF 取 passage id。
- **`generate_candidates(config, Q)`**：完整入口。先 `Q = Q.squeeze(0)`，`if self.use_gpu: Q = Q.cuda().half()`，断言 `Q.dim() == 2`，调 `generate_candidate_pids(Q, ncells)`，然后 `pids.sort()` → `torch.unique_consecutive(pids, return_counts=True)`——**把倒排表里重复的 passage id 去重计数**，返回 `(pids, centroid_scores)`。

**注意「只用查询 token 做候选」的边界**：`IndexScorer.retrieve` 里 `Q = Q[:, :config.query_maxlen]  # NOTE: Candidate generation uses only the query tokens`——**全长度搜索时多余的背景 token 不参与质心探针**。

## 怎么实现的

**`StridedTensorCore`（`strided_tensor_core.py`，130 行）是变长数据的核心抽象。** 构造时：

```python
self.lengths = lengths.long() if torch.is_tensor(lengths) else torch.LongTensor(lengths)
self.strides = _select_strides(self.lengths, [.5, .75, .9, .95]) + [self.lengths.max().item()]
self.offsets = torch.cat((zero, torch.cumsum(self.lengths, dim=0)))
```

**strides 取长度分位数 .5/.75/.9/.95 加最大长度**——`_select_strides` 对超过 5000 个长度时先采样 2000 个再算 quantile，避免全量 quantile 太慢。若 `offsets[-2] + max_stride > tensor.size(0)`，在尾部补 max_stride 个零，让所有视图都能安全读取。

**`_create_view(tensor, stride, inner_dims)` 用 `torch.as_strided`**：`size = (outdim, stride, *inner_dims)`，`stride = [inner_dim_prod, inner_dim_prod] + [1]*len(inner_dims)`——**第一维步幅与第三维相同（0,0,1,2 可以用同一个视图），第二维步幅等于 inner_dim 乘积（按元素而非按行前进）**，这是 packed 数据能被「滑动窗口」式访问的关键。

**`as_padded_tensor()`** 用 `_create_view(tensor, max_stride, ...)[offsets[:-1]]` 取出每段起点，再用 `_create_mask(lengths, max_stride, like=view)` 生成布尔掩码（`torch.arange(stride) + 1 <= lengths.unsqueeze(-1)`，并按 `like.dim() - mask.dim()` 补维度）。**GPU 时先把 tensor/lengths 搬到 CUDA**。

**`StridedTensor.lookup(pids, output='packed')`** 先 `_prepare_lookup` 把 pids 转成 CPU long，取 `lengths[pids]` / `offsets[pids]`；GPU 时选一个 >= 最长长度的 stride，从 `self.views[stride][offsets]` 取张量并搬到 GPU，生成 mask，`output == 'padded'` 就返回 `(tensor, mask)`，否则 `tensor[mask]` 取 packed。`output == 'packed'` 时 CPU 走 `StridedTensor.segmented_lookup(self.tensor, pids, lengths, offsets)` C++ 扩展（由 `try_load_torch_extensions` 在 `not use_gpu` 时加载 `segmented_lookup.cpp`，`-O3`）。

**`lookup_staggered` / `lookup_packed_unordered`** 处理「一批里长度参差不齐」：按 strides 分桶（sentinel = max_stride + 1），对每个 stride 取视图，最后用 `permute_idxs = torch.sort(all_orders).indices` 恢复原顺序。

## 关键取舍

**源码事实：** `candidate_generation.py`（64 行）中 `get_cells` 在 `ncells == 1` 时用 `argmax`，否则 `topk(ncells, sorted=False)`，最后 `cells.unique(sorted=False)`；`generate_candidates` 用 `torch.unique_consecutive(pids, return_counts=True)` 去重 passage。`strided_tensor_core.py`（130 行）的 strides 是 quantile `[.5, .75, .9, .95] + [max]`，`_create_view` 用 `torch.as_strided(tensor, size, stride=[inner_dim_prod, inner_dim_prod, 1...])`；`as_padded_tensor` 的 mask 是 `torch.arange(stride) + 1 <= lengths.unsqueeze(-1)`。

**架构推论：** 「质心探针 ncells 而非全库扫描」是**用可召回率换延迟**：ncells 越大召回越高、候选越多。

**架构推论：** 「unique_consecutive 去重」是**把倒排表的 embedding 级命中折叠成 passage 级候选**：打分粒度与 IVF 粒度不同。

**架构推论：** 「strides 用分位数」是**为常见长度预建视图**：长尾长度走 max_stride，牺牲一点内存换批量效率。

**架构推论：** 「as_strided 双维同步幅」是**零拷贝视图技巧**：无需复制就能得到滑动窗口，但需要严格的长度/offset 不变量。

**而有一处主核明显更强：「变长视图的越界要有硬校验」。** 主核的 B+tree 页面操作对 offset/length 有明确不变式断言（如 key 复合编码与 separator 不变式）；ColBERT 的 `_create_view` 靠 `offsets[-2] + max_stride` 补零来避免越界，**是一种隐式容忍而非显式校验**。

对 agent 工程最直接的价值有五条。其一，**「候选生成与精排分离」**：质心只负责找桶。其二，**「去重在粒度转换处做」**：embedding → passage。其三，**「按分位数建多视图」**：常见长度快、长尾兜底。其四，**「零拷贝视图要显式不变量」**：offset/length 要校验。其五，**「GPU/CPU 视图切换接口一致」**：lookup 的 output 参数统一形态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/search/candidate_generation.py` | `CandidateGeneration` / `get_cells` | 质心打分与 ncells 探针（64 行） |
| `colbert/search/candidate_generation.py` | `generate_candidates` / `generate_candidate_pids` | 候选 passage 生成与去重 |
| `colbert/search/strided_tensor_core.py` | `StridedTensorCore` | 变长数据视图核心（130 行） |
| `colbert/search/strided_tensor_core.py` | `_create_view` / `_create_mask` / `as_padded_tensor` / `offsets` | 分位数 stride、掩码与 padded 视图 |

## 参考

- [ColBERTv2 论文（arXiv:2112.09118）](https://arxiv.org/abs/2112.09118)
- [ColBERT 源码：colbert/search/candidate_generation.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/search/candidate_generation.py)
- [PyTorch torch.as_strided 文档](https://pytorch.org/docs/stable/generated/torch.as_strided.html)

## 与主核 / AI 的关系

**ColBERT 的候选生成与变长存储与主核（多模态数据库内核 `engine/db/`）在「如何把变长数据组织成可批量访问的结构」这个问题上同构**：ColBERT 用 `StridedTensor`；主核用页面槽位与变长偏移数组。

**其一，IVF 倒排对应主核的索引扫描。** `get_cells` 选质心 → `ivf.lookup` 取候选，像主核 `IndexScan(root, key)` 先用 B+tree 定位 RID 再回表——**索引缩小候选集**。

**其二，packed/padded 视图对应主核的「索引键 vs 堆表行」。** packed 是紧凑存储、padded 是可消费视图，像主核索引里存 RID、堆表里存元组——**存储形态与使用形态分离**。

**其三，分位数 strides 对应主核的页面槽位管理。** `[.5,.75,.9,.95,max]` 预建视图，像主核按页容量组织槽位——**为常见情形优化、长尾兜底**。

**其四，unique_consecutive 对应主核的 MVCC 去重。** embedding 级命中折叠成 passage 级候选，像主核扫描时按可见性过滤重复版本——**返回给上层的粒度要一致**。

**其五，as_strided 零拷贝对应主核的直接页内指针。** `torch.as_strided` 不复制数据，像主核用页内偏移直接访问元组——**零拷贝视图要严格校验不变量**。

**但有一处主核明显更强：「越界与不变式要显式校验」。** 主核对 B+tree separator 不变式、页内偏移有明确断言；ColBERT 的 `_create_view` 靠尾部补零隐式避免越界，**没有显式的 offset/length 范围检查**。

对 agent 工程最直接的价值有五条。其一，**「候选与精排分离」**：质心只找桶。其二，**「粒度转换处去重」**：embedding→passage。其三，**「分位数建多视图」**：常见快、长尾兜底。其四，**「零拷贝要显式不变量」**：offset/length 校验。其五，**「接口统一 GPU/CPU 差异」**：output 参数统一。
