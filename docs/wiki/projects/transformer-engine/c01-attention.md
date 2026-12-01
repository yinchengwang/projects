---
project: transformer-engine
feature: attention
title: 注意力与旋转位置编码
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/attention/multi_head_attention.py
    symbols: [MultiheadAttention]
  - path: transformer_engine/pytorch/attention/rope.py
    symbols: [RotaryPositionEmbedding, FusedRoPEFunc, FusedQKVRoPEFunc]
---
## 一句话职责

用融合算子实现多头注意力与 RoPE，把 QKV 投影、位置编码、注意力计算、输出投影尽量合并以减少 kernel 启动。

## 机制是什么

**TE 的注意力模块和线性层是同一哲学的延伸**：**「能融合就融合」**。

**多头注意力的完整流程**有五步：**QKV 投影 → RoPE 位置编码 → 注意力计算 → 输出投影 → dropout + bias + residual**。**每一步如果都是独立 kernel，**中间结果要反复读写显存**。

**TE 的策略是「把相邻步骤合成一个融合算子」**：

- **`FusedRoPEFunc`**：**把 RoPE 应用合成一个算子**；
- **`FusedQKVRoPEFunc`**：**把 Q、K、V 三个张量的 RoPE 一次做完**；
- **注意力本身**：**走 `fused_attn` C API**（**底层是 cuDNN 的 fused attention**）。

**第二个要点是「mask 的使用条件」**——**docstring 明确**：

> Argument `attention_mask` in the `forward()` method is only used when `attn_mask_type` includes `"padding"` or `"arbitrary"`.

**「mask 只在特定 mask 类型下生效」**——**如果 mask 类型不是这两种，传了 mask 也没用**。**这是一个容易踩的坑**。

**第三个要点是「位置插值」**——**`seq_len_interpolation_factor` 让短上下文训练的模型能处理长序列**（**YaRN 之类的方法**）。

## 怎么实现的

**`MultiheadAttention` 的构造参数**：

- **`hidden_size`**：**隐藏维度**；
- **`num_attention_heads`**：**头数**；
- **`kv_channels`**：**每个头的 KV 通道数**（**默认 `hidden_size / num_attention_heads`**）——**这里支持 GQA**（**`kv_channels` 小于 head_dim 时就是 GQA**）；
- **`attention_dropout=0.1`**；
- **`layernorm_epsilon=1e-5`**；
- **`init_method` / `output_layer_init_method`**：**QKV 与输出投影分别初始化**（**输出投影通常初始化得更小**）。

**「QKV 与输出投影分开初始化」是训练稳定性的细节**——**残差分支的输出投影要小一些**，**避免一开始就把残差流淹没**。

**`RotaryPositionEmbedding` 的构造参数**：

```python
def __init__(self, dim: int, rotary_percent: float = 1.0,
             seq_len_interpolation_factor: Optional[int] = None,
             pretrained_max_position_embeddings: Optional[int] = None,
             rotary_base: float = 10000.0, interleaved: bool = False):
```

**六个参数各自的意义**：

- **`rotary_percent`**：**只对一部分维度做旋转**（**其余维度保持原样**）；
- **`seq_len_interpolation_factor`**：**位置插值因子**（**处理超出训练长度的序列**）；
- **`pretrained_max_position_embeddings`**：**插值时用的预训练最大长度**；
- **`rotary_base=10000`**：**RoPE 的频率底数**；
- **`interleaved`**：**旋转是「相邻配对」还是「前后两半配对」**（**GPT-NeoX 风格 vs 原始 Llama 风格**）。

**「两种旋转排列方式」是一个真实的模型兼容性问题**——**选错了会让位置编码完全失效**。

**`FusedRoPEFunc` 与 `FusedQKVRoPEFunc` 是 autograd.Function**——**把 RoPE 应用与反向合成一个 kernel**。

**`attention/` 目录下的其他模块**：

- **`multi_head_attention.py`**：**标准 MHA**；
- **`dot_product_attention/`**：**点积注意力的不同后端实现**；
- **`inference.py`**：**推理优化路径**；
- **`fused_mla_q_uproj.py`**：**MLA（多头潜在注意力）的 Q 上投影融合**；
- **`linear_attention/`**：**线性注意力变体**；
- **`sparse_attention/`**：**稀疏注意力**；
- **`rope.py`**：**RoPE 实现**。

**「一个目录下有八种注意力变体」说明「注意力是大模型优化的主战场」**——**这也是为什么 TE 把这么多精力花在算子融合上**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/attention/multi_head_attention.py`（1296 行）定义 `class MultiheadAttention(torch.nn.Module)`（docstring「Multi-head Attention (MHA), including Query, Key, Value and Output projection」，note「Argument attention_mask in the forward() method is only used when attn_mask_type includes 'padding' or 'arbitrary'」，参数 `hidden_size` / `num_attention_heads` / `kv_channels`（默认 `hidden_size / num_attention_heads`）/ `attention_dropout=0.1` / `layernorm_epsilon=1e-5` / `init_method` / `output_layer_init_method`），方法 `set_tensor_parallel_group` / `set_context_parallel_group` / `_create_qk_norm_modules`。

**源码事实：** `transformer_engine/pytorch/attention/rope.py`（1121 行）定义 `class RotaryPositionEmbedding(torch.nn.Module)`（docstring「Implements Rotary Position Embedding from https://arxiv.org/abs/2104.09864」，参数 `dim` / `rotary_percent=1.0` / `seq_len_interpolation_factor` / `pretrained_max_position_embeddings` / `rotary_base=10000.0` / `interleaved=False`）、`FusedRoPEFunc` / `FusedQKVRoPEFunc` / `DSv4RotaryEmbedding` / `_RoPEQTriton` / `_MLARoPEKVTriton`。

**架构推论：** 「相邻步骤融合成一个算子」是**「把中间结果的显存往返降到最低」**。**这与主核的「算子融合与投影下推」是同一思想**——**都在减少中间物化**。

**架构推论：** 「mask 只在特定类型下生效」是**「参数的有效性取决于另一个参数」**。**这与 Megatron 的「fp16 必须有 grad_scaler」是同一纪律**，**但 TE 选择「docstring 说明」而不是「断言」**——**这是个弱点**。

**架构推论：** 「位置插值处理超长序列」是**「用近似换外推能力」**。**这与主核的「bloom filter 用假阳性换空间」是同一类近似取舍**。

**架构推论：** 「QKV 与输出投影分开初始化」是**「残差分支要小一些以保稳定」**。**这是一个很小但很重要的训练稳定性细节**。

**架构推论：** 「两种旋转排列方式」是**「同一算法的不同内存布局」**。**这与主核的「行存 vs 列存」是同一类问题**——**算法相同，布局不同，结果不兼容**。

**而有一处主核明显更强：「多种实现要有统一抽象与选择机制」。** **TE 的八种注意力变体分散在目录里，**没有「按配置自动选最优实现」的统一入口**；**PG 的索引访问方法通过 `pg_am` 与 planner 代价估算自动选择**。

对 agent 工程最直接的价值有五条。其一，**「相邻步骤融合成一个算子」**：agent 的连续工具调用能合并就合并。其二，**「参数有效性取决于另一个参数时要断言」**：agent 的条件参数要明确校验。其三，**「用近似换外推能力」**：agent 的超长上下文可以用采样而非全量。其四，**「同一算法的不同布局不兼容」**：agent 的数据格式要固定一种。其五，**「多实现要有统一选择入口」**：agent 的多后端要能自动选最优。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/attention/multi_head_attention.py` | `MultiheadAttention` | 多头注意力（QKV + 输出投影） |
| `transformer_engine/pytorch/attention/multi_head_attention.py` | `kv_channels` | 支持 GQA 的 KV 通道数 |
| `transformer_engine/pytorch/attention/multi_head_attention.py` | `set_tensor_parallel_group` / `set_context_parallel_group` | 并行配置注入 |
| `transformer_engine/pytorch/attention/rope.py` | `RotaryPositionEmbedding` | RoPE（支持位置插值） |
| `transformer_engine/pytorch/attention/rope.py` | `FusedRoPEFunc` / `FusedQKVRoPEFunc` | 融合 RoPE 算子 |
| `transformer_engine/pytorch/attention/rope.py` | `interleaved` | 两种旋转排列方式 |
| `transformer_engine/pytorch/attention/dot_product_attention/` | 点积注意力后端 | 多后端实现 |
| `transformer_engine/pytorch/attention/sparse_attention/` | 稀疏注意力 | 稀疏变体 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/attention/rope.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/attention/rope.py)
- [RoPE 论文（arXiv:2104.09864）](https://arxiv.org/abs/2104.09864)
- [YaRN 位置插值论文（arXiv:2306.15595）](https://arxiv.org/abs/2306.15595)

## 与主核 / AI 的关系

Transformer Engine 的注意力与 RoPE 在主核（多模态数据库内核）里有一个极其精确的对应——**「同一批数据的多种存储/表示形态」是两边共同面对的问题**。

**「八种注意力变体」在主核里有极其精确的对应：PostgreSQL 的多种索引访问方法。** **PG 有 btree / hash / gist / gin / brin / spgist 等多种索引，**每种适合不同的数据分布与查询模式**——**「同一份数据，多种访问路径」**。

**而 TE 的问题在于**：**这八种注意力变体分散在目录里，**没有像 `pg_am` 那样的「统一注册表 + 代价选择」**——**用户要自己知道该用哪个**。**PG 的 planner 会根据统计信息自动选**。

**这个对照给主核与 agent 的启示是**：**多实现必须有统一入口与选择规则**，**否则「哪个最好」变成用户的负担**。

**「相邻步骤融合成算子」在主核里有教科书级对应：PostgreSQL 的表达式求值与投影融合。** **PG 的 `ExecEvalExpr` 会把一个 target list 里的多个表达式合成一个「表达式状态树」一次求值**，**而不是每次都重新解析**——**「减少中间结果的往返」**。

**「mask 只在特定类型下生效」在主核里有精确对应：PostgreSQL 的 GUC 参数依赖。** **PG 的 `enable_bitmapscan` 只有在有 bitmap 索引时才有用**——**参数的有效性取决于别的条件**。**TE 用 docstring 说明、PG 用运行时检查**——**PG 更严格**。

**「位置插值处理超长序列」在主核里有非常有意思的对照：PostgreSQL 的 `pg_trgm` 的相似度阈值与模糊匹配。** **PG 用 trigram 相似度做模糊匹配**——**这是「用近似换能力」**（**字符串不完全相等也能匹配**）。**RoPE 的位置插值也是「用近似换外推」**。

**「QKV 与输出投影分开初始化」在主核里没有直接对应**，**但有精神相通之处**：**PG 的 `ANALYZE` 会分别统计每列的分布**，**不会用「整个表的平均值」代替**——**「不同角色要分别对待」**。

**「两种旋转排列方式（interleaved）不兼容」在主核里有极其精确的对应：PostgreSQL 的 `bytea_output`（hex vs escape）与日期格式。** **同一份二进制数据按不同格式解读会得到不同结果**——**「格式约定必须固定」**。

**而有一处主核明显更强：「多种实现的自动选择要有代价模型」。** **PG 的 `EXPLAIN` 能告诉你「为什么选 gist 而不是 btree」**——**有明确的代价数字**；**TE 没有注意力实现的代价估算**。

**对 agent 系统的启示很直接**：**agent 若有多种推理后端（本地 / 远程、不同量化精度、不同注意力实现），**「选哪个」要有自动规则与可解释的理由**，**而不是硬编码或用户手动选**。

对 agent 工程最直接的价值有五条。其一，**「相邻步骤融合成一个算子」**：agent 的连续工具调用能合并就合并。其二，**「多实现要有统一入口与代价选择」**：agent 的多后端要能自动选最优并解释。其三，**「参数有效性取决于别的条件时要严格校验」**：agent 的条件参数要明确检查。其四，**「用近似换外推能力」**：agent 的超长上下文可以用采样而非全量。其五，**「格式约定必须固定」**：agent 的数据格式要固定一种。**
