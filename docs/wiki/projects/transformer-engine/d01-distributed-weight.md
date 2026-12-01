---
project: transformer-engine
feature: distributed-weight
title: 分布式权重
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/distributed_weight.py
    symbols: [DistributedWeight, is_distributed_weight, materialize_weight_for_forward]
  - path: transformer_engine/pytorch/distributed.py
    symbols: [FullyShardedDataParallel, _AsyncHandle]
---
## 一句话职责

把「权重怎么分片、怎么聚合、梯度怎么归约」交给一个结构化协议，TE 只管在这些钩子之间做量化 GEMM。

## 机制是什么

**传统分布式训练的权重是「普通张量 + 框架在外部做 all-gather」**。**TE 换了一个思路**：**让权重本身实现一组协议方法**，**由权重对象自己决定「我怎么聚合、我怎么归约梯度」**。

**`DistributedWeight` 是一个 `typing.Protocol`**——**「鸭子类型」**：**实现者不需要继承它**，**只要有那几个方法就行**。

**四个协议方法**：

- **`materialize_group_for_forward()`**：**返回前向 GEMM 要用的张量**（**可能 all-gather 分片**）；
- **`materialize_group_for_backward()`**：**反向时重新物化完整权重**；
- **`finalize_group_grads(wgrads)`**：**后处理权重梯度**（**比如 reduce-scatter 进 `main_grad`**）；
- **`grad_buffer()`**：**梯度累积缓冲**。

**「物化-计算-归并」三步由权重对象掌控**——**TE 只负责在正确时机调用**。

**第二个要点是「能力标记」**——**`is_distributed_weight: bool`**，**普通张量没有这个属性，实现者有**。**TE 的前反向用它做分支**。

**第三个要点是「必须继承 torch.Tensor」**——**docstring 明确**：

> Implementers MUST be `torch.Tensor` subclasses (needed by `ctx.save_for_backward`, DDP backward hooks, and `torch.compile`); enforced at runtime by `is_distributed_weight`.

**「用运行时检查强制协议的前提」**——**因为 autograd 要能用 `save_for_backward` 保存它**。**不满足前提就「响亮地失败」**，**而不是后面悄悄坏掉**。

## 怎么实现的

**`DistributedWeight` 是一个 Protocol 类**：

```python
class DistributedWeight(Protocol):
    """Structural interface for a custom-weight-parallel weight (AG for the GEMM, reduce/RS the
    grad, re-materialize in backward). Duck-typed ``typing.Protocol``: implementers need not
    subclass it, and all state (shards, group, async handles) lives outside TE on the implementer.

    Implementers MUST be ``torch.Tensor`` subclasses (needed by ``ctx.save_for_backward``, DDP
    backward hooks, and ``torch.compile``); enforced at runtime by :func:`is_distributed_weight`.
    """

    is_distributed_weight: bool

    def materialize_group_for_forward(self) -> Any: ...
    def materialize_group_for_backward(self) -> Any: ...
    def finalize_group_grads(self, wgrads: Any) -> Any: ...
    def grad_buffer(self) -> torch.Tensor: ...
```

**「all state lives outside TE on the implementer」**——**分片、通信组、异步句柄全在实现者那里**，**TE 不持有任何分布式状态**。**这是极彻底的解耦**。

**`is_distributed_weight` 的运行时检查**：

```python
def is_distributed_weight(weight: Any) -> bool:
    flag = bool(getattr(weight, "is_distributed_weight", False))
    if flag and not isinstance(weight, torch.Tensor):
        raise TypeError(
            "DistributedWeight implementers must be torch.Tensor subclasses; got "
            f"{type(weight).__name__}."
        )
    return flag
```

**三步**：**取标记 → 若为 true 且不是 Tensor 子类就抛 TypeError → 返回**。**「fail loudly」**。

**`finalize_group_grads` 的 docstring 有一个重要细节**：

> May consume `wgrads` in-place — reduce-scatter into `main_grad` and set `grad_added_to_main_grad` — returning a dummy grad (or `None` for an async collective) that callers use as the parameter grad(s) or discard.

**「可以原地消费 wgrads，返回一个 dummy grad」**——**这让 reduce-scatter 能直接把结果写进 `main_grad`**，**而 autograd 只需要一个占位返回值**。

**「`None` for an async collective」**——**异步通信时甚至不需要返回**。

**`FullyShardedDataParallel` 在 `distributed.py`**——**TE 自己的 FSDP 实现**（**2255 行**），**带 `_AsyncHandle` 与 `_NVFP4AllGatherAsyncHandle`**（**NVFP4 量化下的异步 all-gather**）。

**「量化 + 分片 + 异步」三者组合**是 TE 分布式层的核心复杂度。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/distributed_weight.py`（140 行）定义 `class DistributedWeight(Protocol)`（docstring「Structural interface for a custom-weight-parallel weight (AG for the GEMM, reduce/RS the grad, re-materialize in backward). Duck-typed typing.Protocol…all state (shards, group, async handles) lives outside TE on the implementer. Implementers MUST be torch.Tensor subclasses…enforced at runtime by is_distributed_weight」）、能力标记 `is_distributed_weight: bool`、方法 `materialize_group_for_forward` / `materialize_group_for_backward` / `finalize_group_grads`（docstring「May consume wgrads in-place — reduce-scatter into main_grad and set grad_added_to_main_grad — returning a dummy grad (or None for an async collective)」）/ `grad_buffer`，以及 `is_distributed_weight` / `materialize_weight_for_forward`。

**源码事实：** `transformer_engine/pytorch/distributed.py`（2255 行）定义 `FullyShardedDataParallel` / `_AsyncHandle` / `_NVFP4AllGatherAsyncHandle` / `CudaRNGStatesTracker` 等。

**架构推论：** 「用 Protocol 而不是继承」是**「结构化类型让第三方能接入而不改 TE」**。**这与主核的 SPI 是同一思想**，**但更进一步——不需要继承任何基类**。

**架构推论：** 「分布式状态全在实现者那里」是**「核心无状态化」**。**TE 不持有分片与通信组**，**这让同一套 GEMM 代码能适配任意分片方案**。

**架构推论：** 「运行时强制 Tensor 子类」是**「协议的前提要显式检查」**。**这与 Megatron 的「fp16 必须有 grad_scaler」是同一纪律**。

**架构推论：** 「原地消费 wgrads + dummy 返回值」是**「适配 autograd 与自定义归约的折中」**。**autograd 期待一个返回值，但 reduce-scatter 的结果已在 `main_grad` 里**——**用 dummy 满足接口**。

**而有一处主核明显更强：「协议实现者要能被验证」。** **TE 只检查「是不是 Tensor 子类」，**不检查「四个方法实现得对不对」**；**PG 的 SPI 有完整的注册与调用契约**。

对 agent 工程最直接的价值有五条。其一，**「用 Protocol 而非继承做扩展」**：agent 的工具接口用结构化类型。其二，**「核心无状态化」**：agent 的核心逻辑不持有第三方状态。其三，**「协议前提要显式检查」**：agent 的扩展加载要校验前提。其四，**「原地消费 + dummy 返回值适配接口」**：agent 的回调接口要能适配不同实现。其五，**「扩展实现要能被验证」**：agent 的工具注册要有契约校验。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/distributed_weight.py` | `DistributedWeight` | 分布式权重协议（四个方法 + 能力标记） |
| `transformer_engine/pytorch/distributed_weight.py` | `is_distributed_weight` | 运行时检查（必须是 Tensor 子类） |
| `transformer_engine/pytorch/distributed_weight.py` | `materialize_weight_for_forward` | 前向权重物化（返回列表） |
| `transformer_engine/pytorch/distributed.py` | `FullyShardedDataParallel` | TE 自己的 FSDP |
| `transformer_engine/pytorch/distributed.py` | `_AsyncHandle` / `_NVFP4AllGatherAsyncHandle` | 异步通信句柄（含 NVFP4） |
| `transformer_engine/pytorch/distributed.py` | `CudaRNGStatesTracker` | 重计算的 RNG 状态追踪 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/distributed_weight.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/distributed_weight.py)
- [PEFT/FSDP 的权重分片设计](https://pytorch.org/docs/stable/fsdp.html)
- [Python typing.Protocol 文档](https://docs.python.org/3/library/typing.html#typing.Protocol)

## 与主核 / AI 的关系

TE 的分布式权重协议与主核（多模态数据库内核）的 SPI 机制在「**核心怎么接入第三方实现而不持有其状态**」这个问题上高度同构。

**「Protocol 而非继承」在主核里有精确对应：PostgreSQL 的 SPI 与 `TableAmRoutine`。** **PG 的扩展实现访问方法时不继承任何 C++ 基类（PG 是 C），**而是填一张函数指针表**——**结构化类型在 C 里的等价物**。**TE 的 `typing.Protocol` 是同一思想在 Python 里的表达**。

**「分布式状态全在实现者那里」在主核里有精确对应：PG 的 `fdw`（外部数据包装器）。** **PG 的 FDW 扩展自己持有「远程连接的句柄、凭据、连接池」**，**核心执行器只调用 `GetForeignRelSize` / `GetForeignPlan` 等回调**——**「核心无状态化」让一套执行器适配任意外部数据源**。

**「运行时强制 Tensor 子类」在主核里有精确对应：PG 的扩展版本检查。** **PG 加载扩展时会检查 `catversion` 与所需函数的存在性**——**前提不满足就拒绝加载**。

**「原地消费 + dummy 返回值」在主核里有非常有意思的对照：PostgreSQL 的 SRF（集合返回函数）。** **PG 的 SRF 通过 `ValuePerCall` 模式逐个返回行**，**最后返回 NULL 表示结束**——**「返回值只是协议信号，真正的结果在共享状态里」**。

**而有一处主核明显更强：「扩展实现要能被验证」。** **TE 只检查「是不是 Tensor 子类」，**不验证四个方法的实现是否正确**；**PG 的扩展有 `CREATE EXTENSION` 时的完整校验**。

**对 agent 的启示**：**agent 的工具注册要有契约校验**——**「实现了接口」不等于「实现对了」**。

对 agent 工程最直接的价值有五条。其一，**「用 Protocol 而非继承做扩展」**：agent 的工具接口用结构化类型。其二，**「核心无状态化」**：agent 的核心逻辑不持有第三方状态。其三，**「协议前提要显式检查」**：agent 的扩展加载要校验前提。其四，**「原地消费 + dummy 返回值适配接口」**：agent 的回调接口要能适配不同实现。其五，**「扩展实现要能被验证」**：agent 的工具注册要有契约校验。**
