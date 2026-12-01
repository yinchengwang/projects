---
project: megatron-lm
feature: transformer-layer
title: Transformer 层与块
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/transformer/transformer_layer.py
    symbols: [TransformerLayerSubmodules, BaseTransformerLayer, TransformerLayer, MoETransformerLayer, get_transformer_layer_offset]
  - path: megatron/core/transformer/transformer_block.py
    symbols: [TransformerBlock]
  - path: megatron/core/transformer/attention.py
    symbols: [SelfAttention, Attention]
---
## 一句话职责

用「子模块规格」声明一层 Transformer 由哪些部件组成，让同一份层代码既能跑纯 dense 也能跑 MoE、既能用本地算子也能用 Transformer Engine。

## 机制是什么

**这是 Megatron 作为「参考实现」的核心体现**——**它不接收用户自带的层数定义，**而是**自己定义层结构**，**然后把并行切分直接写进每一层**。

**核心抽象是「子模块规格（submodule spec）」**——**一层 Transformer 不再是一个写死的类，**而是**一个「部件清单」**：

- **`input_layernorm`**：输入 LayerNorm；
- **`self_attention`**：自注意力；
- **`self_attn_bda`**：注意力后的 bias-dropout-add；
- **`pre_mlp_layernorm`** / **`mlp`** / **`mlp_bda`**：MLP 三件套；
- **`sharded_state_dict_keys_map`**：分片 checkpoint 的 key 映射。

**「每个部件是一个 `ModuleSpec` 或 `type`，**默认是 `IdentityOp`（空操作）」**——**这让「要不要某一层」变成配置决定**。

**这就解释了为什么 Megatron 能同时支持「本地实现的注意力」与「Transformer Engine 的注意力」**：**只需换掉 `self_attention` 的规格，**层的整体代码不动**。

**第二个要点是「层偏移（layer offset）」**——**流水并行把层切成多段，**每个 stage 要知道「我从第几层开始」**。

**`get_transformer_layer_offset` 就是算这个的**——**它不仅处理「均分」，**还处理「首尾 stage 层数不同」与「自定义 layout」**。

**第三个要点是「同一份层代码有 dense 与 MoE 两个类」**——**`TransformerLayer` 与 `MoETransformerLayer`**——**差别在于 `mlp` 部件换成了 MoE 路由与专家计算**。

## 怎么实现的

**`TransformerLayerSubmodules` 的 docstring 把结构说得非常清楚**：

```python
class TransformerLayerSubmodules:
    """
    Configuration class for specifying the submodules of a transformer layer.

    This class defines the structure and default implementations for various
    components of a transformer layer, allowing for flexible customization
    of the layer's architecture.
    """
    input_layernorm: LayerNormBuilder = IdentityOp
    self_attention_hyper_connection = IdentityOp
    self_attention = IdentityOp
    self_attn_bda = IdentityFuncOp
    pre_cross_attn_layernorm = IdentityOp
    cross_attention_hyper_connection = IdentityOp
    cross_attention = IdentityOp
    cross_attn_bda = IdentityFuncOp
    pre_mlp_layernorm = IdentityOp
    mlp_hyper_connection = IdentityOp
    mlp = IdentityOp
    mlp_bda = IdentityFuncOp
```

**三个关键设计**：

1. **「默认全是 `IdentityOp` / `IdentityFuncOp`」**——**空对象模式（Null Object Pattern）**。**这样「没有这一层」时不需要在代码里写 `if` 判断，**直接调 `.forward()` 就行**（**空操作返回原输入**）；
2. **「`hyper_connection`」是一个不常见的部件**——**它对应残差连接的「超连接」变体**（**如 hyper-connections，用多个残差流提升梯度传播**）；
3. **「`sharded_state_dict_keys_map`」把 checkpoint 的 key 映射也放进了层规格**——**「重命名参数时只改这一处」**。

**「空对象模式消除 if」是本组最值得学的一个设计**——**它让层的执行代码是一条直线，**没有任何「这个部件存不存在」的分支**。

**`TransformerLayer` 的继承链值得注意**：

- **`BaseTransformerLayer`**：**基类**——**包含 forward 的骨架**；
- **`TransformerLayer`**：**dense 层**；
- **`MoETransformerLayer`**：**MoE 层**；
- **`__getattr__`**：**动态属性转发**——**把访问转发到子模块**。

**`get_transformer_layer_offset` 处理三种切分方式**：

```python
def get_transformer_layer_offset(
    config: TransformerConfig, vp_stage=None, pp_rank=None
):
    """Get the index offset of current pipeline stage, given the level of pipelining."""
    if pp_rank is None:
        pp_rank = parallel_state.get_pipeline_model_parallel_rank()

    is_first_pp_stage = pp_rank == 0

    if config.pipeline_model_parallel_size > 1:
        if config.pipeline_model_parallel_layout:
            offset = config.pipeline_model_parallel_layout.get_layer_offset(
                layer_type=LayerType.decoder, vp_stage=vp_stage
            )
        elif (config.num_layers_in_first_pipeline_stage is not None
              or config.num_layers_in_last_pipeline_stage is not None):
            # Calculate number of pipeline stages to distribute the remaining Transformer
            # layers after deducting the layers in the first or last stages
            middle_pipeline_stages = config.pipeline_model_parallel_size
            middle_pipeline_stages -= sum([...])
```

**三种方式按优先级排列**：

1. **`pipeline_model_parallel_layout`**：**自定义 layout**（**最灵活**）——**直接问 layout 对象「这个 vp_stage 从第几层开始」**；
2. **`num_layers_in_first/last_pipeline_stage`**：**首尾 stage 层数不同**——**先扣掉首尾，剩下的均分**；
3. **默认**：**纯均分**。

**「自定义 layout 优先于均分」**——**「显式配置覆盖自动推断」是通用纪律**。

**`TransformerBlock` 是「整块层」**——**它持有一串 `TransformerLayer`，**加上 embedding 与 final norm**。

**`SelfAttention` 与 `Attention` 的分工**——**后者是注意力算子的实现（支持 MHA/GQA/MLA），**前者是「自注意力模块」（**包含 QKV 投影、输出投影、旋转位置编码**）。

## 关键取舍

**源码事实：** `megatron/core/transformer/transformer_layer.py`（2204 行）定义 `class TransformerLayerSubmodules`（docstring「Configuration class for specifying the submodules of a transformer layer…allowing for flexible customization of the layer's architecture.」，字段 `input_layernorm: LayerNormBuilder = IdentityOp` / `self_attention_hyper_connection` / `self_attention` / `self_attn_bda: IdentityFuncOp` / `pre_cross_attn_layernorm` / `cross_attention_hyper_connection` / `cross_attention` / `cross_attn_bda` / `pre_mlp_layernorm` / `mlp_hyper_connection` / `mlp` / `mlp_bda` / `sharded_state_dict_keys_map`）、`MlpInterface` / `MlpBuilder` / `BaseTransformerLayer` / `TransformerLayer` / `MoETransformerLayer`、`get_transformer_layer_offset(config, vp_stage, pp_rank)`（三种切分方式：自定义 layout 优先、首尾 stage 不同、默认均分）、`_get_offloading_interface`、`__getattr__`；`transformer_block.py`（887 行）定义 `TransformerBlock`；`attention.py`（2430 行）定义 `SelfAttention` / `Attention`。

**架构推论：** 「空对象模式消除 if」是**「让执行路径是一条直线」**。**这与主核的「不确定性用状态表达而不是用分支」是同一纪律**。

**架构推论：** 「子模块规格让同一份层代码适配多种实现」是**「把『用什么』从『怎么组织』里抽出来」**。**这与主核的「SPI / 扩展机制」是同一思路**，**也与 DeepSpeed 的「Policy 抽象」呼应**。

**架构推论：** 「checkpoint key 映射放进层规格」是**「重命名只改一处」**。**这与主核的「catalog 的列名是稳定的逻辑标识，物理存储可以变」是同一形态**。

**架构推论：** 「自定义 layout 优先于均分」是**「显式配置覆盖自动推断」**。**猜错层分布的后果是「训练结果不对」，比报错糟糕**。

**架构推论：** 「首尾 stage 层数不同」揭示了**「流水线切分不是纯均分问题」**——**首尾 stage 往往要承担 embedding 与 loss，**计算量不同**，**所以要不对称**。

**而有一处主核明显更强：「层结构要能被自省与验证」。** **Megatron 的层由规格拼装，**但没有「打印出最终装配结果」的内建能力**；**PG 的 `pg_catalog` 与 `EXPLAIN` 让「最终用了什么结构」可被查询**。

对 agent 工程最直接的价值有五条。其一，**「空对象模式消除分支」**：agent 的可选部件用空实现而非 if。其二，**「规格把『用什么』从『怎么组织』抽出」**：agent 的模型部件要可替换。其三，**「重命名只改一处」**：agent 的稳定逻辑名要与物理实现分离。其四，**「显式配置覆盖自动推断」**：agent 的显式参数优先于推断。其五，**「流水线切分要考虑不对称」**：agent 的并行分工要考虑首尾节点的额外负担。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/transformer/transformer_layer.py` | `TransformerLayerSubmodules` | 子模块规格（空对象模式） |
| `megatron/core/transformer/transformer_layer.py` | `BaseTransformerLayer` | 层骨架 |
| `megatron/core/transformer/transformer_layer.py` | `TransformerLayer` | dense 层 |
| `megatron/core/transformer/transformer_layer.py` | `MoETransformerLayer` | MoE 层 |
| `megatron/core/transformer/transformer_layer.py` | `get_transformer_layer_offset` | 算当前 stage 从第几层开始 |
| `megatron/core/transformer/transformer_layer.py` | `sharded_state_dict_keys_map` | checkpoint key 映射 |
| `megatron/core/transformer/transformer_block.py` | `TransformerBlock` | 整块层 |
| `megatron/core/transformer/attention.py` | `SelfAttention` / `Attention` | 自注意力模块与算子 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/transformer/transformer_layer.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/transformer/transformer_layer.py)
- [Transformer 论文（arXiv:1706.03762）](https://arxiv.org/abs/1706.03762)
- [Hyper-Connections 论文（arXiv:2409.19606）](https://arxiv.org/abs/2409.19606)

## 与主核 / AI 的关系

Megatron 的 Transformer 层与主核（多模态数据库内核）在「**同一套骨架怎么容纳多种可替换的部件**」这个问题上同构——**而主核的 SPI 机制在这一点上给出了更完整的答案**。

**「子模块规格让同一份层代码适配多种实现」在主核里有极其精确的对应：PostgreSQL 的 Table Access Method。**

**PG 的 `SeqScan` 节点不关心表是 heap 还是别的存储，**它只调用 `table_beginscan` / `table_scan_getnextslot` / `table_endscan`**——**「访问方法（AM）是可替换的部件，**扫描骨架不变**」**。

**Megatron 的 `TransformerLayer` 不关心注意力是本地实现还是 Transformer Engine，**只调用 `self.self_attention(...)`**——**同一结构**。

**但 PG 做得更彻底**：**PG 的 AM 是「一组函数指针的注册表」（`TableAmRoutine`）**，**能动态选择**；**Megatron 的规格在模型构建时就固定了**，**运行时不能换**。

**「空对象模式消除 if」在主核里有非常有意思的对照：PostgreSQL 的 `NoOp` 计划节点（`Result` 节点无子计划时直接返回一行）。** **PG 的很多算子对「空输入」有明确定义的行为**（**`Aggregate` 无输入时 `count=0`、`sum=NULL`**）——**「空是合法状态，不用特判」**。

**这与 `IdentityOp` 是同一纪律**：**让「不存在」也有明确行为**，**执行路径就不用分叉**。

**「checkpoint key 映射放进层规格」在主核里有极其精确的对应：PostgreSQL 的 catalog 的 OID 稳定性。** **PG 内部用 OID 标识对象，**即使对象重命名，**OID 不变**——**「逻辑标识与物理名字分离」**。**Megatron 的 `sharded_state_dict_keys_map` 是同一目的：参数名可变，**但 checkpoint 的 key 映射集中在一处**。

**「自定义 layout 优先于均分」在主核里有教科书级对应：PostgreSQL 的 `ALTER TABLE ... SET TABLESPACE` 与显式 placement。** **PG 允许用户显式指定表放在哪个表空间，**覆盖默认的「放在数据库默认表空间」**——**「显式覆盖默认」**。

**「首尾 stage 层数不同」在主核里有精确对应：PostgreSQL 的并行扫描里 leader 的特殊角色。** **PG 的并行查询里，**leader 除了参与扫描，**还要负责收集结果、执行非并行的上层算子**——**「首尾节点负担不同」**。

**Megatron 的流水首尾 stage 要额外承担 embedding 与 loss，**所以层数要不对称**——**同一结构约束**。

**而有一处主核明显更强：「装配结果要能被自省」。** **PG 的 `pg_catalog` 与 `EXPLAIN` 让「最终用了什么 AM、什么索引、什么连接算法」都能被查询**；**Megatron 的层由规格拼装，**但没有内建的「打印最终装配结果」能力**。

**对 agent 系统的启示很具体**：**agent 的系统提示、工具定义、上下文注入也是「用规格拼装出来的」**——**「最终装配出了什么」必须能被 dump 出来检查**，**否则「agent 行为不对」时无从排查**。

**「规格 + 空对象」对 agent 还有一层直接价值**：**agent 的能力是可选的，**用空实现代替 if 判断**，**能让编排路径保持直线**，**大大降低组合爆炸带来的复杂度**。

对 agent 工程最直接的价值有五条。其一，**「空对象模式消除分支」**：agent 的可选部件用空实现而非 if。其二，**「规格把『用什么』从『怎么组织』抽出」**：agent 的模型部件要可替换。其三，**「逻辑名与物理实现分离」**：agent 的稳定标识要与实现名解耦。其四，**「显式配置覆盖自动推断」**：agent 的显式参数优先于推断。其五，**「最终装配结果要可 dump」**：agent 的系统提示、工具定义、上下文要能被检查。**
