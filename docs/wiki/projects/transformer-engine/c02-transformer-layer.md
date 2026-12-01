---
project: transformer-engine
feature: transformer-layer
title: Transformer 层
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/transformer.py
    symbols: [TransformerLayer, DropPath]
---
## 一句话职责

把注意力块与 MLP 组装成一层，在残差连接里插 dropout 与 LayerNorm，并且让整层能被量化、能被切分。

## 机制是什么

**TE 的 `TransformerLayer` 是「预制的标准层」**——**用户不用自己拼注意力与 MLP**，**直接用它就得到「Attention Is All You Need」那一层**。

**它与 Megatron 的 `TransformerLayer` 有本质区别**：

- **Megatron 的层是「规格拼装」**——**每层由 `TransformerLayerSubmodules` 声明**，**可替换部件**；
- **TE 的层是「固定结构」**——**注意力 + MLP + 残差都写死**，**好处是能用最大的融合 kernel**。

**这是「极致性能」与「极致灵活」的取舍**——**TE 选择把结构固定，换来更激进的算子融合**。

**第二个要点是「GQA 的完整支持」**——**`num_gqa_groups` 参数**，**docstring 明确说明**：

> GQA-1 is equivalent to Multi-Query Attention (MQA), while GQA-H is equivalent to MHA, i.e. `num_gqa_groups = num_attention_heads`.

**「一个参数统一了 MHA / GQA / MQA」**——**不是三个不同的类**，**而是「同一个类的不同参数值」**。

**第三个要点是「mask 的使用条件」再次出现**——**与 [c01](c01-attention.md) 的注意力模块一致**，**说明这是贯穿 TE 的约定**。

## 怎么实现的

**`TransformerLayer` 的构造参数**：

- **`hidden_size`** / **`ffn_hidden_size`**：**隐藏维度与 MLP 中间维度**；
- **`num_attention_heads`** / **`num_gqa_groups`**：**头数与 GQA 组数**；
- **`layernorm_epsilon=1e-5`** / **`hidden_dropout=0.1`** / **`attention_dropout=0.1`**；
- **`init_method`**：**权重初始化**。

**关键方法**：

- **`set_tensor_parallel_group` / `set_context_parallel_group`**：**注入并行配置**——**层本身知道自己在什么并行环境里**；
- **`reset_fp8_meta_tensors`**：**重置 FP8 元数据张量**——**量化状态要能被显式重置**；
- **`_bias_dropout_add`**：**bias + dropout + 残差的三合一融合**——**这是 TE 的典型融合算子**；
- **`forward`**：**前向**。

**`DropPath` 是「随机深度」**——**训练时随机跳过某些层**（**随机把残差分支置零**），**是一种正则化手段**。

**「`_bias_dropout_add` 融合」值得特别注意**——**这是标准 Transformer 层里最频繁的小操作组合**，**把它融成一个 kernel 能省三次显存往返**。

**「`reset_fp8_meta_tensors`」的存在说明「量化状态是层的属性，且要能重置」**——**与 [a01](a01-autocast.md) 的 `FP8GlobalStateManager.reset()` 呼应**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/transformer.py`（1029 行）定义 `class TransformerLayer(torch.nn.Module)`（docstring「TransformerLayer is made up of an attention block and a feedforward network (MLP). This standard layer is based on the paper 'Attention Is All You Need'.」与 note「Argument attention_mask in the forward call is only used when self_attn_mask_type includes 'padding' or 'arbitrary'」，参数 `hidden_size` / `ffn_hidden_size` / `num_attention_heads` / `num_gqa_groups`（docstring「GQA-1 is equivalent to Multi-Query Attention…GQA-H is equivalent to MHA」）/ `layernorm_epsilon=1e-5` / `hidden_dropout=0.1` / `attention_dropout=0.1`）、`class DropPath`；方法 `set_tensor_parallel_group` / `set_context_parallel_group` / `reset_fp8_meta_tensors` / `_bias_dropout_add` / `forward`。

**架构推论：** 「固定结构换融合机会」是**「用灵活性换性能」**的清晰取舍。**Megatron 的规格拼装能适应任意架构，但融合受限**；**TE 的固定结构只能跑标准 Transformer，但能榨干硬件**。

**架构推论：** 「一个参数统一 MHA/GQA/MQA」是**「用参数范围代替类型分支」**。**这与主核的「一个 GUC 的多个取值」是同一手法**。

**架构推论：** 「`_bias_dropout_add` 融合」是**「把最频繁的小操作合成一个 kernel」**。**这与 [b02](b02-linear.md) 的 layernorm_linear 融合是同一思想的不同位置**。

**架构推论：** 「并行配置注入到层」是**「层要知道自己在什么上下文里」**。**这与 Megatron 的「从 parallel_state 取组」不同**——**TE 是显式注入，Megatron 是隐式全局查询**。

**而有一处主核明显更强：「固定结构与灵活规格要能共存」。** **PG 的 `TableAm` 让「固定的执行器骨架」与「可换的存储实现」共存**；**TE 二选一**——**要么固定（TE），要么全灵活（Megatron）**，**没有中间形态**。

对 agent 工程最直接的价值有五条。其一，**「固定结构换融合机会」**：agent 的高频路径可以固定结构以换取优化。其二，**「一个参数统一多个变体」**：agent 的相似变体用参数范围而非多个类型。其三，**「把最频繁的小操作合成一次」**：agent 的高频组合要合并。其四，**「上下文要显式注入还是隐式查询」**：agent 的配置注入要明确选一种。其五，**「固定与灵活要能共存」**：agent 的骨架要固定、部件要可换。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/transformer.py` | `TransformerLayer` | 标准 Transformer 层（注意力 + MLP） |
| `transformer_engine/pytorch/transformer.py` | `num_gqa_groups` | 一个参数统一 MHA / GQA / MQA |
| `transformer_engine/pytorch/transformer.py` | `set_tensor_parallel_group` / `set_context_parallel_group` | 并行配置显式注入 |
| `transformer_engine/pytorch/transformer.py` | `reset_fp8_meta_tensors` | 量化状态重置 |
| `transformer_engine/pytorch/transformer.py` | `_bias_dropout_add` | bias + dropout + 残差融合 |
| `transformer_engine/pytorch/transformer.py` | `DropPath` | 随机深度正则化 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/transformer.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/transformer.py)
- [Attention Is All You Need（arXiv:1706.03762）](https://arxiv.org/abs/1706.03762)
- [GQA 论文（arXiv:2305.13245）](https://arxiv.org/abs/2305.13245)

## 与主核 / AI 的关系

TE 的 Transformer 层与主核（多模态数据库内核）在「**骨架与部件的耦合程度该怎么定**」这个问题上同构——**而 PG 给出了「骨架固定 + 部件可换」的成熟答案**。

**「固定结构换融合机会」在主核里有极其精确的对应：PostgreSQL 的执行器骨架。** **PG 的 `ExecProcNode` 骨架是固定的**（**取一行 → 处理 → 返回**），**但每种节点（SeqScan / IndexScan / HashJoin）的实现是注册的**——**骨架固定保证了执行协议统一，部件可换保证了扩展性**。

**TE 的层是「骨架与部件都固定」**——**换来极致的融合**，**代价是只能跑标准 Transformer**。**Megatron 的层是「都灵活」**，**代价是融合受限**。**PG 在中间**：**骨架固定、部件可换**。

**这个对照对 agent 系统极有价值**：**agent 的编排骨架（规划→执行→汇总）应该固定**，**但每一步的具体策略（用哪个模型、哪个工具、哪种检索）应该可换**——**这就是 PG 的答案**。

**「一个参数统一 MHA/GQA/MQA」在主核里有精确对应：PostgreSQL 的一个 GUC 的多个取值。** **`work_mem` 从 64KB 到 1GB 是连续的范围**，**不因为范围大而拆成多个参数**。

**「bias+dropout+残差融合」在主核里有精确对应：PostgreSQL 的 `ExecProject` 表达式求值。** **PG 把 target list 的多个表达式合成一个表达式状态树一次求值**，**减少 tuple 构造次数**。

**「并行配置显式注入 vs 隐式全局查询」在主核里有精确对应：PostgreSQL 的两种方式。** **PG 的 GUC 是「隐式全局查询」（`pg_backend_memory_contexts` 等通过全局状态读）**，**而执行节点是「显式注入」（`ExecState` 携带 `PlanState`）**——**两种方式在 PG 里并存**，**各用于不同场景**。

**而有一处主核明显更强：「固定与灵活要能共存」。** **TE 与 Megatron 在这件事上各走极端**；**PG 用统一骨架 + 可换部件做到了两者兼得**。

**对 agent 的启示**：**agent 的编排框架该学 PG**——**骨架固定、部件可注册**，**既能优化高频路径，又能适应新场景**。

对 agent 工程最直接的价值有五条。其一，**「固定结构换融合机会」**：agent 的高频路径可以固定结构以换取优化。其二，**「骨架固定 + 部件可换」**：agent 的编排骨架固定、执行策略可注册。其三，**「一个参数统一多个变体」**：agent 的相似变体用参数范围。其四，**「把最频繁的小操作合成一次」**：agent 的高频组合要合并。其五，**「配置注入方式要明确选一种」**：agent 的上下文传递要统一风格。**
