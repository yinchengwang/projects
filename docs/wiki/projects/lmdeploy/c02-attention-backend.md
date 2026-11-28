---
project: lmdeploy
feature: attention-backend
title: 注意力后端
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/backends/attention.py
    symbols: [AttentionMetadata, AttentionImpl, PagedAttentionBuildSpec]
  - path: lmdeploy/pytorch/backends/attention.py
    symbols: [V4AttentionImpl, V4AttentionBuildSpec, V4AttentionMetadata]
---

# 注意力后端

## 一句话职责

定义注意力算子的规格与实现：普通稠密注意力与 DeepSeek-V4 的稀疏注意力各有一套契约，后端负责把规格变成能跑的算子。

## 机制是什么

**注意力是推理引擎里最复杂的一层**，因为它是唯一同时受这几个因素约束的算子：

- **形状**：q 长度在 prefill 与 decode 之间差几个数量级；
- **布局**：KV 是分页的，不是连续的；
- **模型差异**：有的模型有 MLA（多头潜在注意力）、有的有滑窗、有的有 ALiBi、有的有 logit softcapping；
- **硬件差异**：FlashAttention、FlashInfer、原生实现各有各的要求。

**lmdeploy 把这堆差异拆成「两套契约」**：

- **`AttentionImpl`**：普通的、稠密的注意力；
- **`V4AttentionImpl`**：DeepSeek-V4 的**稀疏**注意力。

**为什么要分成两套而不是一套加参数？** **因为稀疏注意力的输入形态根本不同**——**它需要「索引」（哪些 KV 块被选中）、需要「压缩比」、需要「attn_sink」**，**这些字段在稠密注意力里根本不存在**。**强行合并会让两边的接口都变得臃肿**。

**第二个机制是「元数据分层」**。**`AttentionMetadata` 是所有后端共用的基类**（一个泛型参数 `T`），**`V4AttentionMetadata` 继承它并加上 V4 专属字段**。

**第三个机制是「每步构建一次，穿过所有子模块」**——**这是 V4 元数据 docstring 明确说的**：

> Built once per step from attn_metadata + step_ctx, then passed through all V4 sub-modules (Attention, Compressor, Indexer).

**V4 的注意力有三个子模块**：Attention（算注意力）、Compressor（压缩 KV）、Indexer（选索引）。**它们都需要同一批序列长度信息**，**所以元数据只构建一次然后共用**。

## 怎么实现的

**`V4AttentionMetadata` 的字段布局就是「稀疏注意力需要什么」的完整清单**：

```python
is_decoding: bool
# [bsz, 1, topk] logical compressed KV indices; CUDA backend converts them to physical paged-cache indices.
indices_in_kvcache: torch.Tensor = None
topk_length: torch.Tensor = None              # [bsz] int32
extra_indices_in_kvcache: torch.Tensor = None  # [bsz, 1, extra_topk] ring-buffer positions
extra_topk_length: torch.Tensor = None        # [bsz] int32
# Sequence-length metadata (from attn_metadata, pre-extracted once)
block_offsets: torch.Tensor = None
cu_q_seqlens: torch.Tensor = None
kv_seqlens: torch.Tensor = None
q_seqlens: torch.Tensor = None
max_kv_seqlen: int = None
max_q_seqlen: int = None
block_size: int = 0
cu_seqlens_k: torch.Tensor = None
sum_kv_seqlen: int = None
start_pos: torch.Tensor = None                      # [bsz] long
```

**注释里的「logical compressed KV indices」与「CUDA backend converts them to physical paged-cache indices」是一个重要的两层设计**：

- **逻辑索引**：**「这个序列的第 i 个压缩 KV 块是第几块」**——**这是模型层面的语义**；
- **物理索引**：**「这一块在显存里的哪个位置」**——**这是存储层面的事实**。

**「逻辑到物理的转换在后端做」意味着「模型语义与存储布局解耦」**。**这与 [b01](b01-paging-scheduler.md) 里「逻辑块 ID 与物理块 ID 分离」是同一条设计原则**——**同一个原则在两个层次上各出现一次**。

**`extra_indices_in_kvcache` 与 `extra_topk_length` 是「环形缓冲区位置」**——**注释写「ring-buffer positions」**。**这说明 V4 用了环形缓冲区来保留最近的位置**——**这是一种「用固定大小的环保存最近 N 个索引」的常见做法**。

**序列长度元数据被「预先提取一次」**（注释「from attn_metadata, pre-extracted once」）——**与 vllm 的 sglang 那组页里的「每前向准备一次、各层复用」完全同构**。

**`from_step_context` 类方法是「构建元数据」的入口**：

```python
@classmethod
def from_step_context(cls, attn_metadata, step_ctx, **kwargs) -> 'V4AttentionMetadata':
    is_decoding = attn_metadata.is_decoding
    cache_config = step_ctx.cache_config
    max_kv_seqlen = (cache_config.block_size * cache_config.num_gpu_blocks
                     if is_decoding else step_ctx.max_kv_seqlen)
    ...
    start_pos=(kv_seqlens.to(torch.long) - q_seqlens.to(torch.long)),
```

**三个要点**：

- **「decode 时 `max_kv_seqlen` 直接取「块大小 × GPU 块数」的最大可能值」**——**因为 decode 阶段每个请求的 KV 长度都可能不同，而 kernel 要按最大长度分配工作空间**。**这是一个「用物理上限代替逻辑上限」的取舍**——**代价是 decode 时 kernel 按最大长度分配、浪费一部分**；
- **「`start_pos` 由 `kv_seqlens - q_seqlens` 算出来」**——**这是「这次前向从 KV 的哪个位置开始读」**；
- **「`**kwargs` 供子类加后端专属的预计算」**——**docstring 明确说「Subclasses can accept additional keyword arguments for backend-specific pre-computation」**。

**`build_indexer_metadata` 是「为索引器单独构造一份元数据」**：

```python
def build_indexer_metadata(self):
    from lmdeploy.pytorch.backends.indexer import V4IndexerMetadata
    kv_seqlens = self.kv_seqlens
    return V4IndexerMetadata(
        ...
        num_index_r4=torch.div(kv_seqlens, 4, rounding_mode='floor').to(torch.int32),
        num_index_r128=torch.div(kv_seqlens, 128, rounding_mode='floor').to(torch.int32),
    )
```

**「r4」与「r128」是「两种压缩粒度」**——**每 4 个 token 一个索引、每 128 个 token 一个索引**。**这正是稀疏注意力的核心：不是每个 token 都能被选，而是「按块选」**。**「两级粒度」是为了兼顾精度与效率**——**粗粒度用于快速筛选，细粒度用于精确选择**。

**`torch.div(..., rounding_mode='floor')` 与 `.to(torch.int32)`**——**「向下取整」是对的**：**「每 128 个 token 一个索引」意味着不足 128 的部分没有索引**，**向上取整会多算一个索引**。

**`V4AttentionImpl.forward` 的签名暴露了 V4 注意力的全部输入**：

```python
def forward(self, query, kv, attn_sink, attn_metadata, caches, slot, index_out=None) -> torch.Tensor:
```

**注意「`kv` 是一整个张量而不是分开的 key/value」**——**因为 V4 用的是 MLA（多头潜在注意力），K 与 V 是压缩在同一个潜在空间里的**。**`attn_sink` 是「注意力汇」**——**一种给「无注意力」的情况留一个可学习权重的机制**（类似 softmax 里多加一项）。**`index_out` 是「输出索引」**——**把选中的索引写回去，供下一步用**。

**`V4AttentionBuildSpec` 是 frozen dataclass**：

```python
@dataclass(frozen=True)
class V4AttentionBuildSpec(BuildSpec[V4AttentionImpl]):
    """Immutable requirements for constructing DeepSeek-V4 attention."""

    head_dim: int
    scale: float
    window_size: int
    compress_ratio: int
```

**「不可变」+「泛型绑定产出类型」**——**这正是 [c01](c01-backend-spec.md) 里 `BuildSpec` 泛型机制的具体应用**：`BuildSpec[V4AttentionImpl]` **在类型上保证「这个规格只能造出 V4 实现」**。

**四个规格字段对应 V4 的四个关键参数**：头维度、缩放系数、窗口大小、**压缩比**。

**`AttentionImpl` 是泛型抽象类**：

```python
T = TypeVar('T', bound=AttentionMetadata)

class AttentionImpl(ABC, Generic[T]):
```

**「`T` 被约束为 `AttentionMetadata` 的子类」**——**这在类型层面保证「实现类的元数据类型是受约束的」**。**这比 sglang 的「一个 `AttentionBackend` 类带一堆方法」要严格**——**sglang 无法在类型上区分「V4 后端」与「普通后端」**。

**构造函数里的默认值处理值得注意**：

```python
if scale is None:
    scale = 1.0 / (head_size**0.5)
if num_kv_heads is None:
    num_kv_heads = num_heads
if v_head_size is None:
    v_head_size = head_size
```

**「GQA 的默认是 `num_kv_heads = num_heads`（即 MHA）」**、**「V 的头维默认等于 K 的头维」**。**这些默认值把「常见的模型形态」作为默认，把「特殊的」（MLA 的 v_head_size 不同）作为显式参数**。

**`sliding_window: int | tuple[int, int] | None`**——**「滑窗可以是单个数（左滑窗）或二元组（左右各多少）」**。**这种「一个参数表达两种语义」的写法很常见**。

**`make_alibi_slopes` 用 `@lru_cache(maxsize=4)` 缓存**——**ALiBi 斜率只跟头数与头范围有关，跟请求无关，所以可以缓存**。**「缓存键是形状相关的静态参数」是这类缓存的标准判据**。

**斜率的计算用「2 的幂次」技巧**：

```python
num_heads_p2 = num_heads_tensor.log2().to(torch.int64).exp2()
mask = head_ids < num_heads_p2
head_ids = torch.where(mask, head_ids, (head_ids - num_heads_p2) * 2)
closest_power_of_2 = torch.where(mask, num_heads_p2, num_heads_p2 * 2)
start = torch.sub(3, closest_power_of_2.log2()).exp2().neg()
start = start.exp2()
```

**「先取不小于头数的最近的 2 的幂」**，**「前一半的头用一套斜率、后一半用另一套」**。**这正是 ALiBi 论文里的几何斜率构造**。**「log2().to(int64).exp2()」是为了避免浮点误差**——**先取整再幂，保证得到精确的 2 的幂**。

**`fill_and_flatten_latent_kv_cache` 默认抛异常**：

```python
def fill_and_flatten_latent_kv_cache(self, ...):
    raise NotImplementedError(f'{type(self).__name__} does not support latent KV cache flattening.')
```

**「默认不支持，错误信息里带上类名」**——**这比 `OpsBackend` 里的「默认返回 False」要严格**：**这是一个「不是每个实现都该支持」的能力，误用要立刻炸**。**「可选能力用异常而非静默降级」是更安全的做法**。

## 关键取舍

**源码事实：** `V4AttentionMetadata` docstring 写「Built once per step from attn_metadata + step_ctx, then passed through all V4 sub-modules (Attention, Compressor, Indexer). Backends should subclass this to add their own pre-computed fields and override `from_step_context`.」

**源码事实：** `indices_in_kvcache` 注释「[bsz, 1, topk] logical compressed KV indices; CUDA backend converts them to physical paged-cache indices.」；`extra_indices_in_kvcache` 注释「[bsz, 1, extra_topk] ring-buffer positions」。

**源码事实：** `from_step_context` 中 decode 时 `max_kv_seqlen = cache_config.block_size * cache_config.num_gpu_blocks`；`start_pos = kv_seqlens.to(torch.long) - q_seqlens.to(torch.long)`。

**源码事实：** `build_indexer_metadata` 产出 `num_index_r4 = torch.div(kv_seqlens, 4, rounding_mode='floor')` 与 `num_index_r128 = torch.div(kv_seqlens, 128, rounding_mode='floor')`。

**源码事实：** `V4AttentionImpl.forward(query, kv, attn_sink, attn_metadata, caches, slot, index_out=None)`；`V4AttentionBuildSpec(BuildSpec[V4AttentionImpl])` 是 frozen dataclass，字段 `head_dim` / `scale` / `window_size` / `compress_ratio`。

**源码事实：** `AttentionImpl(ABC, Generic[T])`，`T = TypeVar('T', bound=AttentionMetadata)`；构造默认 `scale = 1.0/(head_size**0.5)`、`num_kv_heads = num_heads`、`v_head_size = head_size`；`sliding_window: int | tuple[int, int] | None`。

**源码事实：** `make_alibi_slopes` 带 `@lru_cache(maxsize=4)`，用 `log2().to(torch.int64).exp2()` 取精确的 2 的幂；`fill_and_flatten_latent_kv_cache` 默认抛 `NotImplementedError`（消息含类名）。

**架构推论：** 「逻辑索引 vs 物理索引」的分层是**「模型语义与存储事实分离」**的第三次出现（另见分页调度器的逻辑/物理块、KV 连接器的租约句柄）。**这条原则的通用形式是：「上层表达意图，下层落实地址」**。**代价是多一次转换，收益是上层代码不依赖存储布局**。

**架构推论：** 「两套契约而不是一套加参数」是**「差异大到不值得统一」**的判断。**稀疏注意力与稠密注意力的输入形态、状态、算法完全不同**——**强行合并会产生一个到处是 `if is_sparse` 的接口**。**sglang 与 vllm 都用「一套接口 + 能力位」，lmdeploy 选择了「按算法族分裂」**——**这与 lmdeploy 支持的模型种类有关**（它要同时吃下 MLA、 NSA、V4 这些新架构）。

**架构推论：** 「稀疏注意力的两级粒度（r4 / r128）」揭示了**「粗筛 + 精选」是稀疏注意力的通用结构**。**「先按 128 粒度选一批候选块，再在块内按 4 粒度细选」**——**这与 HNSW 的「粗量化层 + 精量化层」是同构的**。**主核的向量索引也有同样的分层**（IVF 粗分桶 + 桶内精算）。**「两级筛选」是「召回率 vs 效率」权衡的通用解法**。

**架构推论：** 「decode 时用物理上限当 `max_kv_seqlen`」是**「为了 kernel 的统一接口而牺牲一点效率」**。**若用逻辑最大值（所有请求里最长的那个），要额外做一次归约；若用物理上限，kernel 按最大值分配但计算量不变**——**实际上 kernel 的计算量由实际长度决定，分配的工作空间才受影响**。**「用上限代替精确值」在 GPU 上是低成本的**。

**架构推论：** 「可选能力用异常而非静默降级」与 lmdeploy 后端层的「默认返回 False」形成对比。**前者是「必须支持的能力缺失就炸」，后者是「能力探测」**。**两者都对，取决于该能力是不是「核心路径」**。

对 agent 工程最直接的价值有五条。其一，**「逻辑索引与物理索引分离」**：agent 的长上下文检索若要跨存储后端，**上层必须只表达「要哪几块」而不是「在哪」**。其二，**「按算法族分裂契约」**：agent 若要同时支持稠密与稀疏检索，**不要塞进一个接口**。其三，**「两级筛选」**：agent 的记忆检索可以照此做「粗召回 + 精排序」。其四，**「用上限代替精确值在 GPU 上是低成本的」**：agent 的批量推理可以为省一次归约而牺牲一点分配量。其五，**「可选能力用异常」**：agent 的后端若不支持某个能力，**要立刻炸而不是静默走慢路径**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/backends/attention.py` | `AttentionImpl` | 稠密注意力实现契约（泛型） |
| `lmdeploy/pytorch/backends/attention.py` | `AttentionMetadata` | 注意力元数据基类 |
| `lmdeploy/pytorch/backends/attention.py` | `PagedAttentionBuildSpec` | 分页注意力的构建规格 |
| `lmdeploy/pytorch/backends/attention.py` | `AttentionImpl.make_alibi_slopes` | ALiBi 斜率构造（带 LRU 缓存） |
| `lmdeploy/pytorch/backends/attention.py` | `AttentionImpl.fill_and_flatten_latent_kv_cache` | 潜在 KV 展平（默认不支持） |
| `lmdeploy/pytorch/backends/attention.py` | `V4AttentionImpl` | DeepSeek-V4 稀疏注意力契约 |
| `lmdeploy/pytorch/backends/attention.py` | `V4AttentionMetadata` | V4 稀疏注意力元数据 |
| `lmdeploy/pytorch/backends/attention.py` | `V4AttentionMetadata.from_step_context` | 每步构建一次元数据 |
| `lmdeploy/pytorch/backends/attention.py` | `V4AttentionMetadata.build_indexer_metadata` | 两级索引粒度（r4 / r128） |
| `lmdeploy/pytorch/backends/attention.py` | `V4AttentionBuildSpec` | V4 注意力的不可变规格 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/backends/attention.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/backends/attention.py)
- [FlashAttention 论文（arXiv:2205.14135）](https://arxiv.org/abs/2205.14135)
- [DeepSeek-V3 技术报告：MLA（arXiv:2412.19437）](https://arxiv.org/abs/2412.19437)

## 与主核 / AI 的关系

lmdeploy 的注意力后端与主核（多模态数据库内核）在「**多路检索的召回机制**」这个层面有精确的对应关系，而 V4 稀疏注意力的两级粒度恰好揭示了主核向量索引的一个设计逻辑。

**「稀疏注意力的本质是『检索』」这一点值得先说清。** 稠密注意力里，**每个 query 都要看全部 KV**；稀疏注意力里，**每个 query 只看被选中的 KV 块**。**「选哪些块」就是一次 top-k 检索**——**模型自己学会判断哪些历史 token 重要**。**这与数据库的「从索引里取回相关行」在功能上完全一致**。

**「两级粒度（r128 粗筛 + r4 细选）」与主核的 IVF 索引是同构的。** IVF 的做法是：

- **粗量化层**：把向量空间用 k-means 分成 nlist 个桶；
- **粗筛**：query 只查 nprobe 个桶（而不是全部 nlist 个）；
- **细查**：在这 nprobe 个桶内做精算。

**V4 的做法是**：

- **r128 粒度**：每 128 个 token 一个索引，先选出 topk 个大块；
- **r4 粒度**：在这 topk 个大块内，每 4 个 token 一个索引，再精确选择。

**两者的结构完全对应**：**「先按粗粒度大幅缩小候选集，再在候选集内精算」**。**代价也对应**——**「粗筛漏掉的候选永远找不回来」**（IVF 的 recall 上限由 nprobe 决定，V4 的召回上限由 r128 层的 topk 决定）。

**「逻辑索引 vs 物理索引」在主核的向量索引里有精确对应。** 主核的 HNSW 里，**节点的 ID 是逻辑的（向量内容 + 层级），而它存放在哪个页、哪个槽位是物理的**；**检索返回的是节点 ID，实际读取时才做「ID → 存储位置」的翻译**。**这与 V4 的「逻辑压缩 KV 索引 → 后端转物理分页缓存索引」是同一层间接**。

**「`max_kv_seqlen` 在 decode 时取物理上限」对应主核的「扫描预算」。** 主核做向量检索时，**候选集大小要一次定下来**（因为 kernel 需要统一的分配）；**IVF 的 `nprobe` 是一个固定值，不会按 query 动态变化**。**「用固定预算换取 kernel 的统一接口」是同一个取舍**。

**「`attn_sink`（注意力汇）对应主核的「零值行 / 空值哨兵」。** 主核的多模态存储里，**有些模态可能缺失**（这张图没有 OCR 结果），**需要一个「什么都不提供但仍占位」的表示**；V4 的 `attn_sink` 是「给『无注意力』一个可学习权重」，**让 softmax 在「所有 token 都不重要」时仍能输出合理结果**。**「缺失要有明确的表示，不能靠隐式约定」是两边的共同纪律**。

**「按算法族分裂契约」在主核里对应「模态分层」。** 主核把 modalities 单独放在 L4 层、**模态之间禁互相 include**——**因为不同模态的检索算法、索引结构、算子完全不同**。**lmdeploy 把「稠密注意力」与「V4 稀疏注意力」分成两套契约，是完全同构的判断**。

**但主核有一个 lmdeploy 没有的东西：代价模型。** 主核的优化器能估算「这个查询扫 100 个桶 vs 1000 个桶哪个更划算」；**V4 的索引选择是模型学出来的，没有「代价估算」这一层**——**「学出来的策略」与「估算出来的策略」是两种不同的可优化性来源**。

对 agent 工程最直接的价值有五条。其一，**「稀疏注意力本质是检索」**：agent 的长上下文压缩可以照此思路——**「让模型自己学出哪些历史重要」**。其二，**「两级筛选」**：agent 的记忆检索可以照此做粗召回 + 精排序。其三，**「逻辑索引与物理索引分离」**：agent 的长上下文检索若要跨存储后端，上层必须只表达「要哪几块」。其四，**「按算法族分裂契约」**：agent 若要同时支持稠密与稀疏检索，不要塞进一个接口。其五，**「缺失要有明确表示」**：agent 的工具结果若可能缺失，需要一个「空但合法」的表示，而不是隐式跳过。
