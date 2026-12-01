---
project: megatron-lm
feature: optimizer
title: 优化器与分布式优化器
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/optimizer/optimizer.py
    symbols: [MixedPrecisionOptimizer, Float16OptimizerWithFloat16Params, FP32Optimizer, ChainedOptimizer]
  - path: megatron/core/optimizer/distrib_optimizer.py
    symbols: [DistributedOptimizer, Range, _get_dtype_key]
---
## 一句话职责

把用户给的 Adam 包进混合精度框架（主权重 fp32、梯度缩放、溢出跳过），再把优化器状态按数据并行组切碎。

## 机制是什么

**混合精度训练有一个绕不过去的问题**：**fp16 的精度不足以累积小梯度**。

**标准解法是「主权重（master weights）」**：

- **模型里跑的是 fp16 权重**（**省显存、算得快**）；
- **优化器里另存一份 fp32 主权重**（**用于累积更新**）；
- **每次 step：fp16 梯度 → 反转缩放 → 加到 fp32 主权重上 → 再从 fp32 复制回 fp16**。

**这样「更新量」在 fp32 里累积，**不会因为 fp16 的精度不足而丢失**。

**第二个要点是「梯度缩放（grad scaler）」**：**fp16 的最小正规数约 6e-5**，**小梯度会变成 0**。**所以先把 loss 乘一个放大系数（如 1024），**算完梯度再除回来**。

**代价是「可能溢出」**——**如果放大后超过 fp16 上限（65504），**梯度会变成 inf**。**所以要检测溢出，**溢出就跳过这一步并降低放大系数**。

**第三个要点是「分布式优化器」**：**Adam 的 m 与 v 是 2×fp32 的额外状态**，**对 70B 模型是 560GB**。**分布式优化器把它们按 DP 组切碎，**每卡只存 1/N**。

**这正是 DeepSpeed ZeRO Stage 1 做的同一件事**——**两个项目在这一点上收敛到同一个答案**。

## 怎么实现的

**`MixedPrecisionOptimizer` 是「fp16 优化器与分布式优化器的共同基类」**，**docstring 明确说了**：

```python
class MixedPrecisionOptimizer(MegatronOptimizer):
    """Base class for both the float-16 and the distributed optimizer.

    Args:
        optimizer (torch.optim.Optimizer): base optimizer such as Adam or SGD.
        config (OptimizerConfig): configuration object for optimizer.
        grad_scaler (MegatronGradScaler): used for scaling gradients. Note that
            this can be None. This case happens when `bf16 = True` and we don't
            use any loss scale. Note that for `bf16 = True`, we can have
            a constant gradient scaler. Also for `bf16 = False`, we
            always require a grad scaler.
        init_state_fn (Callable, optional): function to initialize state in the optimizer.
    """
```

**「`grad_scaler` 可以为 `None`」这条 docstring 把 bf16 与 fp16 的差别说透了**：

- **bf16 的动态范围与 fp32 相同**（**8 位指数**），**所以不需要缩放**——`grad_scaler` 可以是 `None`；
- **fp16 的动态范围窄**（**5 位指数**），**必须缩放**——**所以 `grad_scaler` 不能是 `None`**。

**构造里的断言把这条约束固化了**：

```python
# None grad scaler is only supported for bf16.
if self.grad_scaler is None:
    assert not self.config.fp16, 'fp16 expects a grad scaler.'
```

**「`assert not self.config.fp16, 'fp16 expects a grad scaler.'`」**——**错误消息直接说了结论**。

**还有一行配置日志**：

```python
if has_config_logger_enabled(config):
    log_config_to_disk(config, locals(), prefix=type(self).__name__)
```

**「把 `locals()` 打到磁盘」**——**与 DeepSpeed 的 `print_rank_0(..., locals())` 是同一技巧**：**构造函数的局部变量就是全部配置，**不用维护第二份**。

**「`prefix=type(self).__name__`」**——**用类名做前缀，**同一个文件里能区分不同优化器**。

**溢出检测的注释解释了张量的用途**：

```python
# Tensor used to determine if a nan/if has happend.
# Any non-zero value indicates inf/nan.
# Note that we keep this for the cases that grad scaler is none.
```

**「用一个张量累积『有没有 nan/inf』的标记，**非零即溢出**」**——**「把布尔状态放进 GPU 张量里」**，**避免每步都同步到 CPU**。

**这也是一个重要的性能技巧**：**如果在 GPU 上算出布尔值再 `.item()` 取回，**每次都要一次设备同步**，**会打断流水线**。**把标记留在 GPU 张量里，**只在需要时读一次**。

**`DistributedOptimizer` 的 docstring**：

```python
class DistributedOptimizer(MixedPrecisionOptimizer):
    """Optimizer that shards state across data-parallel ranks.

    This class reduces memory usage by distributing optimizer states (like
    momentum and variance buffers) across GPUs in the data-parallel group.

    Attributes:
        model_chunks (List[MegatronModule]): Model segments being optimized.
        per_model_buffers (Dict): Buffers managing contiguous params/grads.
        data_parallel_group (ProcessGroup): Group for sharding and all-gathers.
    """
```

**「`model_chunks`」这个属性值得注意**——**它是「模型段」的列表**，**对应「虚拟流水（interleaving）」**——**一个 rank 上可能有多段不连续的层**，**每段有自己的缓冲**。

**`checkpoint_fully_reshardable_formats` 是一个集合**：

```python
    # enumerates fully reshardable optimizer formats (as opposed to formats
    # which depend on the internal optimizer buffers structure)
    checkpoint_fully_reshardable_formats: set[str] = {
        'fully_reshardable',
        'fully_sharded_model_space',
        'fsdp_dtensor',
    }
```

**「三类完全可重分片的格式」**——**注释说「相对于『依赖优化器内部缓冲结构』的格式」**。

**这个区分是重分片能力的关键**：**如果 checkpoint 里存的是「优化器内部的缓冲布局」，**换一个并行度就加载不了**；**如果存的是「按参数组织的状态」，**就能任意重分片**。

**`_back_compat_normalize_loaded_dtype_keys` 处理「3.1 之前的 checkpoint」**：

```python
    def _back_compat_normalize_loaded_dtype_keys(
        self,
        state_dict: Optional[dict],
        checkpoint_version: Optional[float],
        legacy_grad_dtypes: Optional[Dict[str, str]] = None,
    ) -> None:
        """Adapt optimizer state generated before version 3.1 for loading.
        ...
        """
        if (state_dict is None or checkpoint_version is None
                or checkpoint_version >= _FQN_SAFE_DTYPE_KEY_VERSION):
```

**「版本 < 3.1 的 checkpoint 要特殊适配」**——**因为旧版本的 dtype key 命名方式不同**。

**「`legacy_grad_dtypes` 参数」**——**把「参数 dtype → 梯度 dtype」的映射显式传进来**，**因为旧 checkpoint 里的 FQN 是当时的拼法**。

**这是「checkpoint 格式演进」的教科书处理**：**加版本号 + 加向后兼容适配 + 不改新格式**。

**`Range` 是一个小类**——**表示「一段参数区间」**（**`start` / `end`），**用于分布式优化器的分片边界**。

**`_get_dtype_key` 是「按 dtype 分组的关键函数」**——**同一 dtype 的参数才能一起放进同一个缓冲**。

## 关键取舍

**源码事实：** `megatron/core/optimizer/optimizer.py`（2502 行）定义 `class MixedPrecisionOptimizer(MegatronOptimizer)`（docstring「Base class for both the float-16 and the distributed optimizer.」并说明 `grad_scaler`「can be None. This case happens when `bf16 = True` and we don't use any loss scale… Also for `bf16 = False`, we always require a grad scaler.」）、`Float16OptimizerWithFloat16Params`、`FP32Optimizer`、`ChainedOptimizer`；构造内 `if has_config_logger_enabled(config): log_config_to_disk(config, locals(), prefix=type(self).__name__)`，`if self.grad_scaler is None: assert not self.config.fp16, 'fp16 expects a grad scaler.'`，注释「Tensor used to determine if a nan/if has happend. Any non-zero value indicates inf/nan. Note that we keep this for the cases that grad scaler is none.」。

**源码事实：** `megatron/core/optimizer/distrib_optimizer.py`（3673 行）定义 `class DistributedOptimizer(MixedPrecisionOptimizer)`（docstring「Optimizer that shards state across data-parallel ranks…reduces memory usage by distributing optimizer states (like momentum and variance buffers) across GPUs in the data-parallel group」，属性 `model_chunks` / `per_model_buffers` / `data_parallel_group`）、类属性 `checkpoint_fully_reshardable_formats: set[str] = {'fully_reshardable', 'fully_sharded_model_space', 'fsdp_dtensor'}`（注释「enumerates fully reshardable optimizer formats (as opposed to formats which depend on the internal optimizer buffers structure)」）、`_back_compat_normalize_loaded_dtype_keys(...)`（docstring「Adapt optimizer state generated before version 3.1 for loading.」，对 `checkpoint_version >= _FQN_SAFE_DTYPE_KEY_VERSION` 直接返回）、`class Range`、`_get_dtype_key`、`get_legacy_grad_dtypes`。

**架构推论：** 「fp32 主权重 + fp16 计算权重」是**「用两份表示换精度」**。**与 DeepSpeed 的 `bf16_optimizer` / `fp16` 是同一方案**——**两边独立收敛到同一答案，说明这是这个问题的唯一正解**。

**架构推论：** 「`grad_scaler` 可以为 `None` 但 fp16 时不能」是**「参数有效性取决于模式」**。**用断言把它固化，**而不是靠文档提醒**。

**架构推论：** 「溢出标记留在 GPU 张量里」是**「避免为了读一个布尔值而打断流水线」**。**设备同步是分布式训练里最贵的单次操作之一**。

**架构推论：** 「`checkpoint_fully_reshardable_formats` 区分『可重分片』与『依赖内部缓冲布局』」是**「保存格式决定可移植性」**。**这与主核的「逻辑备份 vs 物理备份」是同一区分**——**`pg_dump` 是逻辑的（可跨版本跨平台），`pg_basebackup` 是物理的（只能在同版本同架构上用）**。

**架构推论：** 「checkpoint 版本 + 向后兼容适配」是**「格式演进的标准动作」**。**加版本号、加适配层、不改新格式**。

**而有一处主核明显更强：「优化器状态的可见性」。** **PG 的 `pg_stat_statements` 能看到「每个查询的规划时间、执行时间」**，**`pg_stat_bgwriter` 能看到后台写进程的活动**；**Megatron 的优化器状态是封装在类里的私有字段**，**用户只能通过日志看 loss scale 变化**。

对 agent 工程最直接的价值有五条。其一，**「用两份表示换精度」**：agent 的高精度累加器加低精度工作副本。其二，**「参数有效性取决于模式，用断言固化」**：agent 的模式相关参数要断言。其三，**「避免为读一个布尔值而同步」**：agent 的状态检查要批量读。其四，**「保存格式决定可移植性」**：agent 的状态快照要选「逻辑」还是「物理」。其五，**「格式演进要加版本号 + 适配层」**：agent 的持久化格式要能升级。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/optimizer/optimizer.py` | `MixedPrecisionOptimizer` | fp16 与分布式优化器的共同基类 |
| `megatron/core/optimizer/optimizer.py` | `MixedPrecisionOptimizer.__init__` | `grad_scaler` 可为 None（仅 bf16）的断言 |
| `megatron/core/optimizer/optimizer.py` | `Float16OptimizerWithFloat16Params` | fp16 权重 + fp16 参数的优化器 |
| `megatron/core/optimizer/optimizer.py` | `FP32Optimizer` | 纯 fp32 优化器 |
| `megatron/core/optimizer/optimizer.py` | `ChainedOptimizer` | 多个优化器串联（对应多个模型段） |
| `megatron/core/optimizer/distrib_optimizer.py` | `DistributedOptimizer` | 优化器状态按 DP 组切碎 |
| `megatron/core/optimizer/distrib_optimizer.py` | `checkpoint_fully_reshardable_formats` | 三类可重分片格式 |
| `megatron/core/optimizer/distrib_optimizer.py` | `_back_compat_normalize_loaded_dtype_keys` | 3.1 之前 checkpoint 的适配 |
| `megatron/core/optimizer/distrib_optimizer.py` | `Range` | 分片区间 |
| `megatron/core/optimizer/distrib_optimizer.py` | `_get_dtype_key` | 按 dtype 分组 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/optimizer/distrib_optimizer.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/optimizer/distrib_optimizer.py)
- [混合精度训练论文（arXiv:1710.03740）](https://arxiv.org/abs/1710.03740)
- [PyTorch AMP 文档](https://pytorch.org/docs/stable/amp.html)

## 与主核 / AI 的关系

Megatron 的优化器层与主核（多模态数据库内核）在「**同一个逻辑值要有多种物理表示，并且每种表示服务于不同的目的**」这个问题上同构——**而主核在这个问题上有一个极其成熟的体系**。

**「fp32 主权重 + fp16 计算权重」在主核里有极其精确的对应：PostgreSQL 的「磁盘格式 vs 内存格式」。**

**PG 的同一个值在不同层有不同表示**：

- **磁盘上**：**按表的列类型与对齐规则存的原始字节**；
- **共享内存页里**：**同样的字节**（**因为 PG 不转换格式**）；
- **算子里**：**转成 `Datum`（可能是值、可能是指针）**；
- **输出时**：**转成文本或二进制协议格式**。

**「多种表示共存，各自服务不同目的」是 PG 的常态**。**Megatron 的 fp16/fp32 双份是同一思路的简化版**（**只有两层**）。

**「`grad_scaler` 仅 bf16 可为 None」在主核里有非常有意思的对照：PostgreSQL 的 `extra_float_digits` 与 `bytea_output`。**

**PG 的 `bytea_output` 有 `hex` 与 `escape` 两种格式**，**而 `hex` 是默认且推荐的**——**「不同格式有不同适用场景，**但有一个是默认的正确选择**」**。

**`assert not self.config.fp16, 'fp16 expects a grad scaler.'` 与 PG 的「参数组合校验」是同一纪律**：**「如果配置组合不自洽就拒绝启动」**。

**「溢出标记留在 GPU 张量里」在主核里有精确对应：PostgreSQL 的「延迟写」与 `fsync` 批量化。**

**PG 不会每写一页就 fsync**——**它把脏页留在 `shared_buffers` 里，**由 background writer 批量刷**。**「把多次小操作攒起来」是同一目的：**避免为了一次确认而打断主流程**。

**更贴近的对照是 PG 的「`pg_stat_*` 的计数器更新方式」**：**PG 的统计信息不是每次操作都立刻写盘，**而是攒在共享内存里、由统计收集进程定期刷**——**「把状态留在原地，批量读」**。

**「`checkpoint_fully_reshardable_formats` 区分可重分片与依赖内部布局」在主核里有教科书级对应：`pg_dump` vs `pg_basebackup`。**

**这是 PG 最经典的一个区分**：

- **`pg_dump`（逻辑备份）**：**导出 SQL 语句或 COPY 数据**——**可以在不同版本、不同架构、不同平台上恢复**；
- **`pg_basebackup`（物理备份）**：**复制数据文件的字节**——**只能在相同版本、相同架构上用**。

**Megatron 的 `fully_reshardable`（按参数组织）对应 `pg_dump`**，**而「依赖优化器内部缓冲结构」的格式对应 `pg_basebackup`**。**两者的取舍完全一致**：**逻辑格式可移植但慢，物理格式快但绑定**。

**这个对照对 agent 系统极有价值**：**agent 的状态快照（会话历史、工具结果缓存、向量索引）也要选「逻辑」还是「物理」**——**逻辑的可迁移，物理的快**。

**「checkpoint 版本 + 向后兼容适配」在主核里有极其精确的对应：PostgreSQL 的 `catversion`。**

**PG 有一个 `catversion`（catalog version）**，**每次系统表结构变化就递增**。**`pg_upgrade` 就是「读旧 `catversion` 的数据，按新结构重建」**。

**`_back_compat_normalize_loaded_dtype_keys` 就是「Megatron 版的 upgrade 适配层」**——**对 `checkpoint_version < 3.1` 的数据做特殊处理**。

**而有一处主核明显更强：「优化器状态的可见性」。** **PG 有 `pg_stat_statements`（每个查询的规划与执行耗时）、`pg_stat_bgwriter`（后台写进程活动）、`pg_stat_progress_*`（长任务进度）**；**Megatron 的优化器状态是私有字段**，**用户只能通过日志看 loss scale 变化**。

**这对 agent 的启示很具体**：**agent 的「内部状态」（当前用的模型、温度、上下文占用、重试次数、缓存命中率）**必须能被查询**——**而不是只能靠日志还原**。

对 agent 工程最直接的价值有五条。其一，**「用两份表示换精度」**：agent 的高精度累加器加低精度工作副本。其二，**「参数有效性取决于模式，用断言固化」**：agent 的模式相关参数要断言。其三，**「避免为读一个布尔值而同步」**：agent 的状态检查要批量读。其四，**「保存格式决定可移植性」**：agent 的状态快照要选「逻辑」还是「物理」。其五，**「格式演进要加版本号 + 适配层」**：agent 的持久化格式要能升级。**
