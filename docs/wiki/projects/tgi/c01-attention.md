---
project: tgi
feature: attention
title: 注意力后端
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/layers/attention/cuda.py
    symbols: [FlashAttention, PagedAttention, flash_attn, paged_attention]
---
## 一句话职责

在同一套 KV 缓存布局之上，切换三种注意力实现：FlashInfer、FlashAttention v2、vLLM 的分页注意力。

## 机制是什么

**TGI 的注意力层是「一个接口 + 多个后端」的结构**——**这一点与 vllm 高度相似**，**但 TGI 的选择面更窄、更聚焦**。

**三个后端**：

1. **flashinfer**：**专门为分页 KV 设计的推理引擎**——**prefill 与 decode 都走它**；
2. **flash-attn v2**：**经典的 varlen（变长）接口**——**prefill 用它**；
3. **paged attention（来自 vllm）**：**decode 阶段用它**。

**这个组合背后的推理很清楚**：

- **prefill（处理输入 prompt）**：**要算的是「一段长序列的完整注意力」**，**用 FlashAttention v2 的 varlen 接口最直接**；
- **decode（逐 token 生成）**：**每步只算一个 query，但要读整段 KV**，**这是分页注意力最擅长的场景**。

**而 TGI 的分页注意力是从 vllm 直接移植的**——**源码里的注释写得很清楚**：

```python
# Adapted from: https://github.com/vllm-project/vllm/blob/f8a1e39fae05ca610be8d5a78be9d40f5274e5fc/vllm/model_executor/layers/attention.py
# Copyright 2023 The vLLM team. All rights reserved.
# Licensed under the Apache License, Version 2.0
```

**这是一个很有意思的事实**：**两个项目互相借鉴**——**vllm 的分页注意力进了 TGI，而 TGI 的「flashdecoding / paged / flashinfer 三分」思路又影响了后来的引擎**。

## 怎么实现的

**`attention()` 是统一的入口函数**：

```python
def attention(
    *, query, key, value, kv_cache, kv_scales, seqlen,
    block_tables, softmax_scale, window_size_left=-1, causal=True, softcap=None,
):
    can_scale = kv_cache.can_scale(kv_scales)
    if ATTENTION == "flashinfer":
        ...
    elif V2:
        ...
```

**「全部参数是 keyword-only（`*` 开头）」**——**这是一个好习惯**：**参数多的时候，位置参数容易记错**。

**「`can_scale = kv_cache.can_scale(kv_scales)`」**——**KV cache 知道自己能不能被缩放**（**FP8 KV cache 的场景**）。

**flashinfer 分支**：

```python
return prefill_with_paged_kv_state.get().forward(
    query,
    causal=causal,
    paged_kv_cache=(kv_cache.key, kv_cache.value),
    logits_soft_cap=softcap,
    sm_scale=softmax_scale,
    k_scale=kv_scales.key_scale_cpu if can_scale else 1.0,
    v_scale=kv_scales.value_scale_cpu if can_scale else 1.0,
    window_left=window_size_left,
)
```

**「`prefill_with_paged_kv_state.get()`」的 `.get()` 形态很特别**——**flashinfer 的模块是惰性加载的**（**用时才 import，避免启动时就要求 GPU 环境就绪**）。**「可选重型依赖要惰性加载」是所有推理框架的共同做法**。

**「`kv_cache.key` 与 `kv_cache.value` 直接作为 `paged_kv_cache` 传进去」**——**说明 flashinfer 直接接管了 KV cache 的物理布局**。

**FlashAttention v2 分支**：

```python
out = torch.empty_like(query)
if window_size_left <= 0 and window_size_left != -1:
    raise ValueError("`window_size_left` must be > 0 or -1")
return flash_attn_2_cuda.varlen_fwd(
    query,
    kv_cache.key if ATTENTION == "flashdecoding" else key,
    kv_cache.value if ATTENTION == "flashdecoding" else value,
    out,
    seqlen.cu_seqlen_q, seqlen.cu_seqlen_k,
    ...
    block_tables if ATTENTION == "flashdecoding" else None,
    ...
)[0]
```

**注释解释了这段的语义**：

> If we are using flashdecoding or paged, we always use flash-attn for the prefill. We have to branch on whether we use flash-attn v1 or v2.

**「同一套 flash-attn 调用，参数按后端变化」**——**`kv_cache.key` vs `key`、`block_tables` 传不传**，**都由 `ATTENTION` 全局变量决定**。

**「`ATTENTION` 是一个全局字符串」**（从 `models.globals` 导入）——**这是「用全局配置而不是参数传递」的典型做法**。**好处是「不用改一堆函数签名」，代价是「同一进程里不能同时用两种后端」**。

**`window_size_left <= 0 and window_size_left != -1` 这个检查很讲究**——**它允许 `-1`（无限制）与正值（滑窗），拒绝 `0` 这种非法值**。**「把非法值挡在边界上」是好实践**。

**`paged_attention()` 是 vllm 移植来的分页注意力**：

```python
def paged_attention(
    query, kv_cache, kv_head_mapping, softmax_scale,
    block_tables, seqlen, max_s, *, kv_scales, softcap=None, window_size_left=-1,
):
```

**参数 `kv_head_mapping` 是「KV 头的映射」**——**这是 GQA（Grouped-Query Attention）必需的**：**当 query 有 32 个头而 KV 只有 8 个头时，每个 KV 头要服务 4 个 query 头**。

**`block_tables` 是「块表」**——**逻辑序列 → 物理块的映射表**，**这正是 PagedAttention 的核心数据结构**（见 [c02](c02-cache.md)）。

**「`major, minor = torch.cuda.get_device_capability()`」与 `is_sm75 = major == 7 and minor == 5`」**——**按 GPU 架构（SM 7.5 = Turing）分支**。**「针对特定架构优化」是 kernel 层的必要手段**。

**`_PARTITION_SIZE = 512`**——**分页注意力的分区大小**，**用于把长序列切分并行处理**。

## 关键取舍

**源码事实：** `server/text_generation_server/layers/attention/cuda.py` 共 357 行；`attention()` 按 `ATTENTION == "flashinfer"` 分支到 `prefill_with_paged_kv_state.get().forward(...)`，`elif V2` 分支到 `flash_attn_2_cuda.varlen_fwd(...)`；`paged_attention()` 接受 `kv_cache` / `kv_head_mapping` / `block_tables` / `seqlen` / `max_s` / `kv_scales` / `softcap` / `window_size_left`；注释写「Adapted from: https://github.com/vllm-project/vllm/.../vllm/model_executor/layers/attention.py」「Copyright 2023 The vLLM team」「If we are using flashdecoding or paged, we always use flash-attn for the prefill」；`is_sm75` 判定 SM 7.5；`_PARTITION_SIZE = 512`。

**架构推论：** 「prefill 用 flash-attn、decode 用 paged」的分工是**「不同阶段的最优 kernel 不同」**的体现。**prefill 是「长序列 × 长序列」的规则形状**，**flash-attn 的 varlen 专为它设计**；**decode 是「1 × 长序列」的极端形状**，**分页注意力能按块并行**。

**架构推论：** 「全局 `ATTENTION` 字符串选择后端」是**「配置简单 vs 多后端并存」**的取舍。**全局变量的代价是「测试时无法同时测两个后端、同一进程无法混用」**。**这与 vllm 的「后端注册表 + 每层对象」相比是更粗的抽象**——**但也更简单**。

**架构推论：** 「从 vllm 直接移植分页注意力并保留许可声明」是**「开源协作的正常形态」**。**但也暴露了一个维护风险**——**上游改了，TGI 要跟着改**。**这与主核的「参考轨镜像第三方源码」是同一权衡**。

**架构推论：** 「`kv_head_mapping` 显式传进 kernel」揭示了 **GQA 的实现代价**：**模型有 32 个 query 头但只有 8 个 KV 头时，**「哪个 query 头用哪个 KV 头」这个映射必须被 kernel 知道**，**否则内存访问会不连续**。**这与主核的「列存下同一列被多个逻辑列共享」是同一类映射问题**。

**架构推论：** 「`can_scale` 由 KV cache 自己回答」是**「能力位代替类型判断」**的又一次出现——**与 llama.cpp 的 `get_can_shift`、ollama 的 `HasToolSupport` 完全同构**。

**架构推论：** 「窗口大小检查挡在边界上」是**「参数合法性要在最外层拦住」**的纪律。**在 kernel 里报错会浪费 GPU 时间**。

对 agent 工程最直接的价值有五条。其一，**「不同阶段用不同 kernel」**：agent 的推理引擎该按阶段选算子。其二，**「全局配置 vs 后端注册表」**：agent 若要同时支持多后端，得有注册表而非全局变量。其三，**「重型可选依赖要惰性加载」**：agent 的模型后端该用时才 import。其四，**「能力位代替类型判断」**：agent 的缓存该不该缩放由缓存自己回答。其五，**「参数合法性挡在最外层」**：agent 的参数校验要在进 kernel 前做完。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/layers/attention/cuda.py` | `attention` | 统一入口（按 `ATTENTION` 分派三后端） |
| `server/text_generation_server/layers/attention/cuda.py` | `paged_attention` | 分页注意力（移植自 vllm） |
| `server/text_generation_server/layers/attention/cuda.py` | `FlashAttention` | flash-attn 接入点 |
| `server/text_generation_server/layers/attention/cuda.py` | `PagedAttention` | paged 模式接入点 |
| `server/text_generation_server/layers/attention/cuda.py` | `flash_attn` | flash-attn 的调用封装 |
| `server/text_generation_server/layers/attention/cuda.py` | `_PARTITION_SIZE` | 分页注意力的分区大小（512） |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/layers/attention/cuda.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/layers/attention/cuda.py)
- [FlashAttention 2 论文（arXiv:2307.08691）](https://arxiv.org/abs/2307.08691)
- [vllm 源码：attention 层](https://github.com/vllm-project/vllm/blob/main/vllm/model_executor/layers/attention.py)

## 与主核 / AI 的关系

TGI 的注意力后端与主核（多模态数据库内核）在「**同一份数据布局之上，要能切换不同的访问实现**」这个问题上同构——**而且这个对照能照出「索引方法与数据布局的关系」这个数据库里的经典议题**。

**「prefill 用 flash-attn、decode 用 paged」在主核里有精确对应：PostgreSQL 的索引扫描与顺序扫描的选择。** **同一个查询，代价估算决定走哪条路**——**「没有哪条路总是对的」**。**TGI 的注意力后端是「按阶段硬编码选择」，而 PG 是「按代价动态选择」**——**前者简单，后者灵活**。

**「全局 `ATTENTION` 字符串 vs 后端注册表」在主核里有精确对应：PostgreSQL 的索引访问方法（AM）框架。** **PG 的 `IndexAmRoutine` 是一张函数指针表，**b-tree / hash / gist / gin / brin 各自实现**——**「同一套接口、多个实现、由代价估算选」**。**TGI 的全局变量是「同一套接口、多个实现、由配置选」**。

**这个对照说明了一个重要事实：主核的 AM 框架比 TGI 的全局变量更完备，但代价是复杂得多。** **PG 的代价估算器（`costsize.c`）要读统计信息、算选择率**；**TGI 只要用户在启动参数里写清楚**。

**「从 vllm 移植分页注意力并保留许可声明」在主核里有精确对应：主核的「参考轨」与外部算法借鉴。** **主核的 `engine/src/index/` 里的 HNSW、IVF、DiskANN 都是参考公开论文实现并标注出处**——**「借鉴要标出处、要保留许可」是同一纪律**。

**「`kv_head_mapping` 显式传进 kernel」在主核里有一个非常有意思的对照：PostgreSQL 的 `TID` 与堆元组的列映射。** **当一个表的物理列与逻辑列顺序不同时**（**比如 `ALTER TABLE ADD COLUMN` 后新列在末尾，但查询要按声明顺序**），**PG 用 `HeapTuple` 的属性序号来映射**。**这与「32 个 query 头映射到 8 个 KV 头」是同一类「多个逻辑实体共享少数物理实体」的映射**。

**而这个映射为什么必须传进 kernel 而不是在外面算好？** **因为「共享关系」决定了内存访问模式**——**GQA 下 4 个 query 头要读同一个 KV 头，如果物理布局不匹配就会大量 cache miss**。**这与主核的「列存下把同一列的多个逻辑列物理相邻」是同一条优化原则**。

**「能力位代替类型判断」（`can_scale`）在主核里有精确对应：PostgreSQL 的 `typmod` 与 `AM` 能力。** **PG 的 `int4` 支持 `typmod`（精度）而 `int2` 不支持**，**调用方查 `type_cache` 就能知道**——**「能力可查而非靠类型分支」**。

**「参数合法性挡在最外层」在主核里有精确对应：`CheckExplicitCast` 与类型转换检查。** **PG 在进入实际执行前会检查「这个转换是否存在、是否要显式写」**——**「代价高的操作之前先做便宜的检查」**。

**而有一处 TGI 明显更简单：「没有 prefix cache、没有 radix tree」。** **PG 的索引本身就是「前缀可复用」的结构**——**一个 B-tree 的内部节点被多个查询共享**；**而 TGI 的 KV cache 只是一个「块表 + 物理块」的池子**，**「哪些前缀可以共享」完全没有建模**。**这正是 vllm / sglang 后来补上的那一块**——**sglang 的 radix tree、TGI 的 v3 都没有**。

对 agent 工程最直接的价值有五条。其一，**「不同阶段用不同 kernel」**：agent 的推理引擎该按阶段选算子。其二，**「全局配置 vs 后端注册表」**：agent 若要同时支持多后端，得有注册表而非全局变量。其三，**「重型可选依赖要惰性加载」**：agent 的模型后端该用时才 import。其四，**「能力位代替类型判断」**：agent 的缓存该不该缩放由缓存自己回答。其五，**「共享映射要显式传给 kernel」**：agent 的多头共享（KV 头共享、参数共享）要考虑内存局部性。
