---
project: transformer-engine
feature: autocast
title: 自动混合精度上下文
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/quantization.py
    symbols: [autocast, FP8GlobalStateManager, fp8_autocast, DelayedScalingRecipeState, NVFP4BlockScalingRecipeState]
  - path: transformer_engine/pytorch/fp8.py
    symbols: [fp8_model_init, get_default_fp8_recipe]
---
## 一句话职责

用一个 `with` 块圈定「哪些计算走低精度」，并在退出时统一归约 amax、更新缩放因子。

## 机制是什么

**FP8 训练最大的难点不是「怎么把 fp16 转成 fp8」，而是「缩放因子怎么定」**。

**FP8（E4M3）的动态范围很窄**——**最大 448，最小约 0.002**。**所以要把张量乘一个 scale 再量化**，**而这个 scale 必须从张量的历史最大绝对值（amax）算出来**。

**上下文管理器 `autocast` 就是「缩放因子的生命周期边界」**：

1. **进入时**：**告诉全局状态「现在处于低精度区域」，选择 recipe**；
2. **区域内**：**每个量化 Linear 把自己的 amax 记进全局 buffer**；
3. **退出时**：**跨进程归约 amax（如果 recipe 要求），更新 scale**。

**第二个要点是「同一个模块不能在 autocast 区域内调用两次」**——**docstring 明确警告**：

> When `recipe.reduce_amax==True`, any module must not be invoked more than once inside a single `autocast` region. This is unsupported behavior because the amax reduction is handled during the exit of the `autocast` context. Calling the same module more than once inside an `autocast` region overrides the amax tensors before reduction can occur.

**「重复调用会覆盖 amax 张量，导致归约前就被改写」**——**这是一个非常隐蔽的正确性陷阱**。

**第三个要点是「形状必须能被 16 整除」**——**docstring 说**：

> Support for FP8 in the Linear layer of Transformer Engine is currently limited to tensors with shapes where both dimensions are divisible by 16. In terms of the input to the full Transformer network, this typically requires padding sequence length to be multiple of 16.

**「序列长度要 pad 到 16 的倍数」**——**这是 FP8 kernel 的硬件约束**。

**第四个要点是「弃用的 API 明确说替代方案」**——**`fp8_autocast` 已经是 deprecated**，**它的 docstring 直接写「Use `autocast(...)` instead」**，**而 `fp8.py` 文件开头整个标了 DEPRECATED**。

**这与 DeepSpeed 的 `_REMOVED_TOP_LEVEL_CONFIG_KEYS`、Triton 的「错误消息给补救方法」是同一纪律**。

## 怎么实现的

**`fp8_autocast` 现在只是一个 wrapper**：

```python
def fp8_autocast(
    enabled: bool = True,
    calibrating: bool = False,
    fp8_recipe: Optional[Recipe] = None,
    fp8_group: Optional[dist_group_type] = None,
    _graph: bool = False,
) -> "autocast":
    """
    .. warning::
       ``fp8_autocast`` is deprecated and will be removed in a future release.
       Use ``autocast(enabled=..., calibrating=..., recipe=..., group=..., _graph=...)`` instead.
    """
    warnings.warn(...)
    return autocast(
        enabled=enabled, calibrating=calibrating,
        recipe=fp8_recipe, amax_reduction_group=fp8_group, _graph=_graph,
    )
```

**「旧 API 转发到新 API + 发 DeprecationWarning」**——**这是向后兼容的标准手法**。

**注意几个参数改名**：**`fp8_recipe` → `recipe`、`fp8_group` → `amax_reduction_group`**。**新名字更准确地表达了语义**——**「这个 group 是用来归约 amax 的」，不是泛泛的「fp8 组」**。

**`autocast` 的构造参数**（**docstring 里**）：

- **`enabled=True`**：**是否启用低精度**；
- **`calibrating=False`**：**校准模式**——**「即使不量化也收集 amax 与 scale 统计，便于保存一个『推理就绪』的 checkpoint」**；
- **`recipe=None`**：**配方**；
- **`amax_reduction_group=None`**：**跨进程归约 amax 的组**。

**「calibrating 模式」极有价值**——**它解决了「训练用高精度、推理用低精度」的矛盾**：**训练时开着 autocast 跑一遍校准，**收集好 scale 存进 checkpoint**，**推理时直接用**。

**`FP8GlobalStateManager` 是「全局状态」**：

```python
class FP8GlobalStateManager:
    """Class to keep track of and manipulate the global
    FP8 state at different stages of execution.
    """
    quantization_state = FP8GlobalState()

    @classmethod
    def set_skip_fp8_weight_update_tensor(cls, skip: bool) -> None:
        if cls.quantization_state.skip_fp8_weight_update_tensor is None:
            cls.quantization_state.skip_fp8_weight_update_tensor = torch.empty(
                1, dtype=torch.float32, device=te_device_type()
            )
        cls.quantization_state.skip_fp8_weight_update_tensor.fill_(skip)
```

**四个关键点**：

1. **`quantization_state = FP8GlobalState()` 是类属性**——**全局单例**；
2. **「`skip_fp8_weight_update_tensor` 是一个 GPU 张量」**——**把布尔标记放在 GPU 上**，**避免设备同步**（**与 Megatron 的溢出标记张量完全同构**）；
3. **`fill_(skip)` 原地更新**——**不重新分配**；
4. **`reset()` 重建状态对象**——**「重置」是一等函数**。

**「`is_fp8_available` / `is_mxfp8_available` / `is_nvfp4_available`」三个能力探测**——**与 DeepSpeed 的 `has_*`、llama.cpp 的能力位、ollama 的工具能力是同一模式**。

**多个 `RecipeState` 类**：

- **`DelayedScalingRecipeState`**：**延迟缩放**（**经典 FP8**）；
- **`Float8CurrentScalingRecipeState`**：**用当前张量的 amax 直接缩放**；
- **`MXFP8BlockScalingRecipeState`**：**按块缩放**；
- **`NVFP4BlockScalingRecipeState`**：**NVFP4 格式的块缩放**。

**「不同 recipe 对应不同的缩放策略」**——**这是 FP8 工程的核心复杂性**。

**`fp8.py` 文件开头**：

```
"""
DEPRECATED in favor of `transformer_engine.pytorch.quantization.py`.
"""
```

**「整个文件标弃用，但保留所有 import 以兼容」**——**注释甚至给出了 GitHub PR 链接**（**https://github.com/Lightning-AI/lightning-thunder/pull/2635**），**说明「为什么还要留着」**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/quantization.py`（2063 行）定义 `def fp8_autocast(enabled=True, calibrating=False, fp8_recipe=None, fp8_group=None, _graph=False) -> autocast`（docstring「deprecated…Use autocast(enabled=..., calibrating=..., recipe=..., group=..., _graph=...) instead.」）、`class autocast`（Context manager for quantization schemes like FP8 or FP4；两条 note：「Support for FP8 in the Linear layer of Transformer Engine is currently limited to tensors with shapes where both dimensions are divisible by 16…requires padding sequence length to be multiple of 16」「When recipe.reduce_amax==True, any module must not be invoked more than once inside a single autocast region…overrides the amax tensors before reduction can occur」；参数 `enabled` / `calibrating`（「allows collecting statistics such as amax and scale…useful for saving an inference ready checkpoint while training using a higher precision」）/ `recipe` / `amax_reduction_group`）、`class FP8GlobalStateManager`（`quantization_state = FP8GlobalState()` 类属性、`set_skip_fp8_weight_update_tensor` 用 `torch.empty(1, dtype=torch.float32, device=te_device_type())` + `fill_(skip)`、能力探测 `is_fp8_available` / `is_mxfp8_available` / `is_nvfp4_available`）、多个 `*RecipeState` 类。

**源码事实：** `transformer_engine/pytorch/fp8.py`（68 行）整个文件标「DEPRECATED in favor of transformer_engine.pytorch.quantization.py」，但保留对 `fp8_model_init` / `get_default_fp8_recipe` / `fp8_autocast` 等大量符号的向后兼容 import，注释含 GitHub PR 链接。

**架构推论：** 「autocast 是缩放因子的生命周期边界」是**「把有状态的转换绑到显式作用域」**。**与主核的「事务边界」是同一思想**——**离开了作用域，状态就失效**。

**架构推论：** 「重复调用会覆盖 amax」揭示了**「有状态的计算不能随意重入」**。**这不是 bug，而是设计约束**——**但必须写在 docstring 里**。

**架构推论：** 「形状要被 16 整除」是**「硬件约束泄漏到 API」**。**FP8 kernel 的对齐要求直接变成了用户要 pad 序列长度**——**这与主核的「BLCKSZ 对齐」是同类约束**。

**架构推论：** 「标记张量留在 GPU 上」与 Megatron 的溢出标记完全同构——**「避免为读一个布尔值而同步」是分布式训练的通用纪律**。

**架构推论：** 「弃用 API 保留转发 + 警告」是**「向后兼容的标准手法」**。**比直接删除好**，**但比「明确版本计划移除」差**（**docstring 只说「future release」，没给具体版本**）。

**而有一处主核明显更强：「校准模式要能被验证」。** **TE 的 `calibrating=True` 收集 scale 存进 checkpoint，**但没有「这些 scale 是否适用」的验证**；**PG 的 `ANALYZE` 之后有 `pg_statistic` 能看统计结果**。

对 agent 工程最直接的价值有五条。其一，**「有状态转换要绑到显式作用域」**：agent 的模式切换用上下文管理器。其二，**「有状态计算不能随意重入」**：agent 的可重入组件要明确说明。其三，**「硬件约束会泄漏到 API」**：agent 的底层限制要显式告知用户。其四，**「标记张量留在计算设备上」**：agent 的状态检查要避免跨设备同步。其五，**「弃用 API 保留转发 + 警告」**：agent 的 API 演进要有兼容期。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/quantization.py` | `autocast` | 量化上下文管理器（进入/退出/归约边界） |
| `transformer_engine/pytorch/quantization.py` | `fp8_autocast` | 弃用的旧入口（转发 + DeprecationWarning） |
| `transformer_engine/pytorch/quantization.py` | `autocast.calibrating` | 校准模式（收集 scale 存推理就绪 checkpoint） |
| `transformer_engine/pytorch/quantization.py` | `autocast.amax_reduction_group` | 跨进程归约 amax 的组 |
| `transformer_engine/pytorch/quantization.py` | `FP8GlobalStateManager` | 全局量化状态单例 |
| `transformer_engine/pytorch/quantization.py` | `skip_fp8_weight_update_tensor` | GPU 上的布尔标记张量 |
| `transformer_engine/pytorch/quantization.py` | `*RecipeState` | 多种缩放配方的状态 |
| `transformer_engine/pytorch/quantization.py` | `is_fp8_available` / `is_nvfp4_available` | 能力探测 |
| `transformer_engine/pytorch/fp8.py` | `fp8_model_init` / `get_default_fp8_recipe` | 弃用文件的兼容 import |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/quantization.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/quantization.py)
- [FP8 格式说明（arXiv:2209.05433）](https://arxiv.org/abs/2209.05433)
- [Transformer Engine 文档](https://docs.nvidia.com/deeplearning/transformer-engine/user-guide/)

## 与主核 / AI 的关系

Transformer Engine 的 autocast 与主核（多模态数据库内核）在「**一个有状态的转换需要明确的边界，边界内外的语义不同**」这个问题上同构——**而主核的事务就是这个概念最成熟的实例**。

**「autocast 是缩放因子的生命周期边界」在主核里有极其精确的对应：PostgreSQL 的事务。**

**PG 的事务是「状态变化的边界」**：**事务内的修改对其他会话不可见**，**提交时统一生效**，**回滚时统一撤销**。**TE 的 autocast 是「量化状态的边界」**：**区域内的 amax 被累积**，**退出时统一归约与更新**。

**「离开作用域状态就失效」是两边共同的纪律**。

**「同一个模块不能在 autocast 区域内调用两次」在主核里有非常有意思的对照：PostgreSQL 的 `SELECT ... FOR UPDATE` 的重入限制与「同一行不能被同一事务更新两次」。** **PG 允许同一事务多次更新同一行，但 MVCC 会让后续版本链变长**——**「技术上允许但语义上有代价」**；**TE 则直接声明「不支持」**。

**这个差别反映了一个成熟度问题**：**PG 把「重入」的代价显式化（版本链变长），TE 把「重入」判为 unsupported**。**主核的多模态内核在设计「有状态算子」时，应该明确选一种**：**要么支持重入并说明代价，要么明确禁止**。

**「形状要被 16 整除，要 pad 序列长度」在主核里有教科书级对应：PostgreSQL 的 `BLCKSZ` 与对齐。**

**PG 的元组必须按 `MAXALIGN`（通常 8 字节）对齐**，**所以 `char(1)` 实际也占 8 字节的空位**——**「硬件对齐要求泄漏到存储格式」**。

**TE 的「pad 到 16」与 PG 的「MAXALIGN 8」是同一类约束，只是对象不同**（**张量维度 vs 元组字段**）。

**「标记张量留在 GPU 上」与 Megatron 的溢出标记完全同构**——**「避免为读一个布尔值而同步」是分布式训练的通用纪律**，**而主核在 C 里的对应是「共享内存里的标志位」**（**如 `ShmemVariableCache` 里的 `nextOid`**）——**「把高频状态放在最近的存储层」**。

**「弃用 API 保留转发 + 警告」在主核里有精确对应：PostgreSQL 的废弃 GUC 参数。** **PG 对废弃参数给 WARNING 但继续运行**，**TE 对 `fp8_autocast` 给 DeprecationWarning 但继续工作**——**同一手法**。

**而有一处主核明显更强：「校准/统计结果要能被验证」。** **TE 的 `calibrating=True` 收集 scale 存进 checkpoint，**但**没有「这些 scale 是否适用于新数据」的验证机制**；**PG 的 `ANALYZE` 之后有 `pg_statistic` 能查看统计结果**，**且 `EXPLAIN` 能看出估算是否准确**。

**这对 agent 系统的启示很具体**：**agent 若做「校准」（比如确定上下文长度上限、确定工具超时、确定缓存大小），**校准结果要能被查看与验证**——**否则「校准过了」只是一句无法核实的声明**。

**「autocast 只包一层上下文」对 agent 还有一层直接价值**：**agent 的模式切换（调试 / 生产、精确 / 快速）**也应该用「上下文管理器 + 全局状态」实现**，**而不是在每个函数里传一堆布尔参数**。

对 agent 工程最直接的价值有五条。其一，**「有状态转换要绑到显式作用域」**：agent 的模式切换用上下文管理器。其二，**「重入要么支持并说明代价，要么明确禁止」**：agent 的有状态组件要说明。其三，**「硬件约束会泄漏到 API」**：agent 的底层限制要显式告知用户。其四，**「标记留在计算设备上避免同步」**：agent 的状态检查要避免跨设备往返。其五，**「校准结果要能被验证」**：agent 的校准要有可查看的结果。**
