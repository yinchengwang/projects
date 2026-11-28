---
project: sglang
feature: moe-kernels
title: MoE 算子与路由
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/layers/moe/fused_moe_triton/layer.py
    symbols: [FusedMoE]
  - path: python/sglang/srt/layers/moe/topk.py
    symbols: [select_experts, TopK, TopKConfig]
  - path: python/sglang/srt/layers/moe/moe_runner/triton_utils/moe_align_block_size.py
    symbols: [moe_align_block_size]
---

# MoE 算子与路由

## 一句话职责

为混合专家（Mixture-of-Experts）模型做两件事：**把每个 token 路由到几个专家**（top-k 选择），以及**把这些「token × 专家」的散乱分配整理成矩阵乘能吃的规整布局**。

## 机制是什么

MoE 模型的思路是：**每个 token 只经过少数几个专家**，而每个专家只处理一部分 token。**这让参数量可以很大而计算量可控。**

**但它把「矩阵乘」变成了「分组矩阵乘」**，这是全部复杂度的来源。

一个稠密层的矩阵乘是「B 行 × K 维 → B 行 × N 维」，规整。**MoE 层则是「B 行中每行去不同的专家那里」**——于是变成了「**分组 GEMM**」：把 B 行按目标专家分成 G 组，每组在自己的专家权重上做 GEMM。

**「分组」带来了两个具体麻烦：**

**麻烦一：分组是不规则的。** 专家 0 可能分到 1000 个 token，专家 1 只有 5 个。**而 GPU 的矩阵乘要求规整的 tile**——所以要把「每个专家的 token 数」**向上取整到 tile 大小的倍数**。**这必然产生 padding**。

**麻烦二：路由本身有负载问题。** **top-k 路由不是均匀的**——某些专家会「抢手」，某些会「冷清」。**这在专家并行（把专家分散到多张卡）时会致命**：一张卡上的专家收到的 token 多到算不完，另一张卡闲着。**所以 MoE 的负载均衡是一个真问题，不只是训练技巧。**

**sglang 的解法分三层**：

1. **`TopK` / `select_experts`**：路由——算出每个 token 该去哪些专家；
2. **`moe_align_block_size`**：把散乱的分配整理成「按专家分组的、各自补齐到 tile 倍数的」布局；
3. **`FusedMoE`**：在规整布局上做实际的分组矩阵乘。

## 怎么实现的

**`moe_align_block_size` 的返回值是三个张量**：

```python
def moe_align_block_size(
    topk_ids: torch.Tensor,
    block_size: int,
    num_experts: int,
    ignore_invalid_expert: bool = False,
    *,
    return_inactive_prefix_count: bool = False,
    pad_expert_ids: bool = False,
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """
    Aligns the token distribution across experts to be compatible with block
    size for matrix multiplication.
```

**「把 token 分布对齐到 block size 以兼容矩阵乘」**——一句话说清了全部职责。

**参数里有两个有意思的设计**：

- **`ignore_invalid_expert`**：**「忽略无效的专家」**——**当专家被驱逐（从显存里卸掉）时，路由仍可能指向它**，这时要么报错、要么忽略。**「忽略」比「崩溃」更适合推理服务**（专家驱逐是动态优化，不该因为一次陈旧的路由而让整个请求失败）。
- **`pad_expert_ids`**：**「给专家 id 做 padding」**——**这是为了某些后端需要专家 id 是连续整数的情况**。
- **`return_inactive_prefix_count`**：**「返回未激活前缀的数量」**——**「本批有多少 token 一个专家都没进」**。**这个统计对负载均衡诊断极有价值**——**它直接告诉你路由有多偏**。

**这个函数的核心是「排序 + 计数 + 前缀和」**：

1. 按专家 id 把 topk_ids 排序（**这样同一专家的 token 就聚在一起了**）；
2. 统计每个专家的 token 数（**直方图**）；
3. 计算每个专家的起始偏移（**前缀和**）；
4. 把每个专家的起始偏移向上取整到 block_size 的倍数（**这一步就是「对齐」**）；
5. 生成「每个槽位属于哪个专家」的映射（**这是给 kernel 用的**）。

**第 4 步是「padding」的来源，也是全部额外开销的来源。** **如果 token 分布极不均匀（一个专家占了 1000 个、另一个只有 3 个），padding 会浪费大量算力**——**所以路由的均衡性直接决定了 MoE 的效率**。

**`_CUDA_SMALL_BATCH_MAX_BUCKETS = 64` 与其注释解释了「小批特判」的来由**：

> Where the CUDA kernel's own small-batch single-block path stops: its per-thread histogram costs 4 * (buckets + 1) ** 2 bytes of shared memory.

**「每线程的直方图要占 `4 * (buckets + 1)²` 字节的共享内存」**——**桶数的平方**！**这意味着桶数（= 专家数）稍大一点，共享内存就爆了**。所以有个「小批单块路径」的上限：**当批很小时，用一个 block 就能处理完，不用开多个 block、也不用每线程一份直方图**。

**这个注释非常有价值，因为它揭示了「专家数」这个模型参数对硬件的约束**——**专家数不是随便定的，它受共享内存限制**。

**注意 `moe_align_block_size` 从 `sglang.kernels.ops.moe` 导入 CUDA 实现**：

```python
if _is_cuda or _is_hip or _is_xpu or _is_musa:
    from sglang.kernels.ops.moe import moe_align_block_size as sgl_moe_align_block_size
```

**「四个平台共用一份实现」**——CUDA / HIP（AMD）/ XPU / MUSA（摩尔线程）。**这说明这些后端的 MoE kernel 是同一套代码的不同编译目标**。**而且 `_is_cuda` 分支还额外导入了一个 `moe_align_small_numel`**——**「小元素数」的特化路径**，与上面的「小批单块路径」呼应。

**`topk.py` 里的 `TopK` 是一个 `BaseFusedOp` 的子类**——**路由本身也是一个融合算子**（softmax + top-k + 归一化融合在一起，避免多次读写显存）。

**`TopKConfig` 是它的配置**，而 `TopKOutputFormat` 是一个 `IntEnum`：

```python
class TopKOutputFormat(IntEnum):
```

**「输出的格式」是个枚举**——**因为不同的下游 kernel 要不同的输出布局**（有的要「专家 id + 权重」分开、有的要打包成一个 int64）。**「同一份计算的多种输出格式」在算子库里很常见**，**用一个枚举而不是多个函数来表达**。

**`TopKOutput` 是一个 `Protocol`，还有 `StandardTopKOutput`、`StandardTopKOutputPacked`、`BypassedTopKOutput`、`PackedTopKOutput` 四个 `NamedTuple` 实现**——**「协议 + 多个具名元组实现」**。**`Bypassed`（旁路）与 `Packed`（打包）暗示着两条路径：一条是「完全跳过某些步骤」（比如后端自己会做 top-k），一条是「把 id 与权重打包成一个整数减少传输」**。

**`is_batch_invariant_mode_enabled()` 的存在很重要**——**「批不变性」是 sglang 的一个特殊模式**：**保证同样的输入在不同批大小下得到同样的输出**。**这对 MoE 尤其关键**——因为路由依赖「与其他 token 的相对比较」，**如果批变了，被选中的专家就会变**。**「批不变模式」通过固定比较集合来消除这种不确定性**。

**`expert_location_dispatch` 与 `topk_ids_logical_to_physical` 来自 `sglang.srt.eplb`**——**EPLB 是 Expert Parallel Load Balancer**（专家并行负载均衡器）。

**「逻辑专家 id → 物理专家 id」的映射是 EPLB 的核心**。**因为专家会被在多张卡之间动态迁移**（哪个卡上哪个专家，是运行时决定的），**所以「逻辑 id」（模型里的第几号专家）与「物理 id」（实际在哪张卡的哪个槽位）必须分开**。

**`topk_ids_logical_to_physical_and_record` 这个名字里的「and_record」说明映射的同时还要「记录」**——**记录到 `get_global_expert_distribution_recorder()`**。**这个记录器是负载均衡器的反馈信号**：**它统计每个专家收到多少 token，然后据此决定下次把专家搬到哪**。

**「专家可以被驱逐」这件事从 `ignore_invalid_expert` 与 EPLB 的存在可以推知**——**专家不是永久绑定在某张卡上的**。

## 关键取舍

**源码事实：** `moe_align_block_size(topk_ids, block_size, num_experts, ignore_invalid_expert=False, *, return_inactive_prefix_count=False, pad_expert_ids=False)` 返回三个张量，docstring 写「Aligns the token distribution across experts to be compatible with block size for matrix multiplication」。

**源码事实：** `_CUDA_SMALL_BATCH_MAX_BUCKETS = 64`，注释写「its per-thread histogram costs 4 * (buckets + 1) ** 2 bytes of shared memory」。

**源码事实：** `_is_cuda` 分支额外导入 `moe_align_small_numel`（`SMALL_NUMEL_LIMIT` / `moe_align_small_numel`）；CUDA/HIP/XPU/MUSA 四平台共用 `sglang.kernels.ops.moe` 的实现。

**源码事实：** `TopK` 继承 `BaseFusedOp`；`TopKConfig` 为配置；`TopKOutputFormat` 是 `IntEnum`；`TopKOutput` 是 `Protocol`，实现有 `StandardTopKOutput` / `StandardTopKOutputPacked` / `BypassedTopKOutput` / `PackedTopKOutput`（均为 `NamedTuple`）。

**源码事实：** `topk.py` 导入 `expert_location_dispatch` 与 `topk_ids_logical_to_physical` / `topk_ids_logical_to_physical_and_record`（来自 `sglang.srt.eplb`），以及 `get_global_expert_distribution_recorder`；还有 `is_batch_invariant_mode_enabled`。

**架构推论：** 「对齐必然产生 padding」是**分组 GEMM 的固有代价**。**每个专家的 token 数向上取整到 tile 倍数**——一个只有 3 个 token 的专家也要占一整个 tile。**所以 MoE 的效率直接由路由的均衡度决定**：完全均衡时 padding 浪费接近 0，极不均衡时可能浪费一半以上的算力。**这解释了为什么 EPLB 这类负载均衡器是推理服务的必需品而非可选项**。

**架构推论：** 「每线程直方图占共享内存的平方」揭示了**专家数与硬件的耦合**。**专家数不是模型自由决定的——它受共享内存容量限制**。**这是「模型结构参数必须满足硬件约束」的一个具体案例**，与 vllm 里「注意力头数必须能被并行度整除」同源。

**架构推论：** 「逻辑 id 与物理 id 分离」是**动态放置的必要前提**。**如果专家 id 直接编码了「哪张卡」，专家就不能被移动**。**分离之后，「移动专家」只是改一张映射表，而不用动模型权重**——**这是「间接层换来灵活性」的典型代价**。

**架构推论：** 「批不变模式」是对 MoE 特有确定性的应对。**路由依赖「与其他 token 的比较」，所以批大小会改变结果**——**这让 MoE 模型的输出难以复现**。**「批不变」的做法是固定比较集合**，代价是失去一些优化自由度。**「需要复现的场合 vs 需要极致性能的场合」是所有这类开关的存在理由**。

**架构推论：** 「ignore_invalid_expert」体现**「推理服务的降级优先于崩溃」**。**专家被驱逐是动态优化的正常结果，路由表的短暂不一致不该让整个请求失败**。**这与「缓存未命中不是失败」是同一条原则**（见 [c02](c02-base-prefix-cache.md)）。

对 agent 工程最直接的价值有五条。其一，**「不均衡的分组必然浪费算力」**：agent 若用 MoE 模型做多路路由，**路由的均衡性直接影响成本**。其二，**「负载均衡器是必需品」**：agent 的多实例部署里，**「哪台机器处理哪个请求」必须动态均衡**。其三，**「逻辑 id 与物理 id 分离」**：agent 的模型实例池若支持动态扩缩，**这个映射层是必需的**。其四，**「批不变性」**：agent 的测试与回归依赖可复现输出，**MoE 模型的批敏感是个真实陷阱**。其五，**「降级优先于崩溃」**：agent 的一次工具调用失败不该让整个会话崩掉。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/layers/moe/topk.py` | `TopK` | 融合的 top-k 路由算子 |
| `python/sglang/srt/layers/moe/topk.py` | `TopKConfig` | 路由配置 |
| `python/sglang/srt/layers/moe/topk.py` | `TopKOutputFormat` | 输出布局枚举 |
| `python/sglang/srt/layers/moe/topk.py` | `TopKOutput` | 输出协议 |
| `python/sglang/srt/layers/moe/topk.py` | `StandardTopKOutput` | 标准输出（id 与权重分开） |
| `python/sglang/srt/layers/moe/topk.py` | `PackedTopKOutput` | 打包输出 |
| `python/sglang/srt/layers/moe/topk.py` | `BypassedTopKOutput` | 旁路输出 |
| `python/sglang/srt/layers/moe/topk.py` | `select_experts` | 专家选择 |
| `python/sglang/srt/layers/moe/moe_runner/triton_utils/moe_align_block_size.py` | `moe_align_block_size` | token 分布按 block size 对齐 |
| `python/sglang/srt/layers/moe/moe_runner/triton_utils/moe_align_block_size.py` | `_CUDA_SMALL_BATCH_MAX_BUCKETS` | 小批单块路径的桶数上限 |
| `python/sglang/srt/layers/moe/fused_moe_triton/layer.py` | `FusedMoE` | 分组矩阵乘的融合实现 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/layers/moe/topk.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/moe/topk.py)
- [sglang 源码：python/sglang/srt/layers/moe/moe_runner/triton_utils/moe_align_block_size.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/moe/moe_runner/triton_utils/moe_align_block_size.py)
- [Mixtral 论文（arXiv:2401.04088）](https://arxiv.org/abs/2401.04088)
- [SGLang 论文（SOSP'24）](https://arxiv.org/abs/2312.07104)

## 与主核 / AI 的关系

sglang 的 MoE 路由与主核（多模态数据库内核）在「**把散乱的分配整理成规整的批量计算单元**」这个问题上高度同构，而且**两边遇到的具体困难几乎一一对应**。

**「分组 + 对齐 + padding」是同一个问题。** 主核的并行查询要把一个大表按某种规则切成若干块分给 worker，**块的大小若不整除就会有余数**；sglang 的 MoE 要把 token 按专家分组，**每组的数量要向上取整到 tile 倍数**。**两者的「padding 浪费」是同一回事**——**而且两边的解法都是「让分组的边界尽可能均匀」**。

**「负载均衡是一个真问题」在数据库里同样成立。** PostgreSQL 的并行查询里，若某个 worker 分到的数据量特别多，**整个查询要等它**——这就是著名的「长尾 worker」问题，**PostgreSQL 的并行查询曾经因为一个 worker 慢而拖垮整体**。sglang 的 EPLB 是同一类问题的专家版本：**专家的负载不均会拖慢整个 MoE 层**。

**「动态放置需要逻辑 id 与物理 id 分离」在数据库里有精确对应：分片表的重分布。** PostgreSQL 的 `pg_shard` 或者 Citus 的分片，**「逻辑分片 id」与「物理 worker 位置」必须分开**——**否则「把一个分片搬到别的 worker」就意味着要重写所有引用**。**EPLB 的 `topk_ids_logical_to_physical` 是同一个设计**。

**「记录负载分布作为反馈信号」对应数据库的统计信息收集。** PostgreSQL 的 `ANALYZE` 收集表的行数与分布，优化器据此选计划；**EPLB 的 `get_global_expert_distribution_recorder` 收集每个专家收到的 token 数，负载均衡器据此决定下次怎么搬**。**「用运行时观测指导下一次布局」是同一套方法论**。

**「批不变性」在数据库里没有对应，因为数据库的结果本来就不依赖批。** **但这恰恰是 sglang 特有的问题**：**MoE 的路由依赖「与其他 token 的相对比较」，所以同一段文本在不同批里会被路由到不同专家，输出因此不同**。**「GPU 批处理引入的不可复现性」是数据库完全没有的问题**——**数据库的查询结果是确定的（同一快照下），而 GPU 的批处理结果可能不是**。**这是 GPU 时代新增的确定性挑战**。

**「降级优先于崩溃」两边都遵守，但触发原因不同。** 主核的降级是「IO 错误时重试或报错」；sglang 的降级是「专家被驱逐时忽略这个路由」。**共同点是「这是一个正常的运行时状态，不该让整个操作失败」**。

对 agent 工程最直接的价值有五条。其一，**「不均衡的分组必然浪费算力」**：agent 若用 MoE 模型做多路路由，路由的均衡性直接影响成本。其二，**「负载均衡器是必需品」**：agent 的多实例部署里，「哪台机器处理哪个请求」必须动态均衡。其三，**「逻辑 id 与物理 id 分离」**：agent 的模型实例池若支持动态扩缩，这个映射层是必需的。其四，**「批不变性」**：agent 的测试与回归依赖可复现输出，**MoE 模型的批敏感是个真实陷阱**。其五，**「降级优先于崩溃」**：agent 的一次工具调用失败不该让整个会话崩掉。
