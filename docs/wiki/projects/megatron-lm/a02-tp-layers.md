---
project: megatron-lm
feature: tp-layers
title: 张量并行层
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/tensor_parallel/mappings.py
    symbols: [copy_to_tensor_model_parallel_region, reduce_from_tensor_model_parallel_region, scatter_to_tensor_model_parallel_region, gather_from_tensor_model_parallel_region]
  - path: megatron/core/tensor_parallel/layers.py
    symbols: [ColumnParallelLinear, RowParallelLinear, VocabParallelEmbedding, linear_with_grad_accumulation_and_async_allreduce]
---
## 一句话职责

把一次矩阵乘切成两半分别在两张卡上算，用「前向 all-reduce、反向直接拷贝」和「前向直接拷贝、反向 all-reduce」配对，让总通信量恰好等于一次。

## 机制是什么

**张量并行的全部技巧只有一句话**：**把矩阵乘 `Y = XA + b` 的 `A` 按行或按列切开，然后在前向和反向里各补一次通信**。

**切法有两种，配的通信也相反**：

| 层 | 切什么 | 前向 | 反向 |
|---|---|---|---|
| **ColumnParallelLinear** | **`A` 按第二维切**（`A = [A_1, ..., A_p]`） | **无通信**（各卡算出 `Y_i = XA_i`） | **all-reduce**（要汇总 `∂L/∂X`） |
| **RowParallelLinear** | **`A` 按第一维切** | **all-reduce**（要汇总 `Y = Σ Y_i`） | **无通信** |

**这是张量并行的核心对偶**——**「切列就得在反向通信，切行就得在前向通信」**。

**一个 MLP 里 `ColumnParallelLinear` 接 `RowParallelLinear`**，**前者的无通信 + 后者的前向 all-reduce** 正好构成「一个 MLP 一次 all-reduce」——**这是 Megatron 论文的核心结论**：**张量并行不增加通信总量，只增加通信次数**。

**第二个要点是「autograd Function 承载通信」**——**所有映射都是 `torch.autograd.Function` 的子类**，**因为「前向做通信 A、反向做通信 B」这件事无法用普通算子表达**。

**第三个要点是「通信组大小为 1 时要短路」**——**`get_pg_size(group) == 1` 时直接返回输入**，**否则单卡场景会白做一次集合通信**。

## 怎么实现的

**`mappings.py` 里五个函数各管一种配对**，**每个函数的 docstring 就是它的完整规格**：

```python
def copy_to_tensor_model_parallel_region(input_, group=None):
    """Wrapper for autograd function: forward: copy, backward allreduce"""
    group = get_tensor_model_parallel_group_if_none(group)
    return _CopyToModelParallelRegion.apply(input_, group)


def reduce_from_tensor_model_parallel_region(input_, group=None, *, ordered=False):
    """Forward all-reduce, backward copy; TP linears may opt into ordered sums."""
    group = get_tensor_model_parallel_group_if_none(group)
    return _ReduceFromModelParallelRegion.apply(input_, group, ordered)


def scatter_to_tensor_model_parallel_region(input_, group=None):
    """Wrapper for autograd function: forward: RS, backward: AG <last dim>"""
    group = get_tensor_model_parallel_group_if_none(group)
    return _ScatterToModelParallelRegion.apply(input_, group)


def gather_from_tensor_model_parallel_region(input_, group=None):
    """Wrapper for autograd function: forward: AG, backward: split <last dim>"""
    group = get_tensor_model_parallel_group_if_none(group)
    if get_pg_size(group) == 1:
        return input_
    return _GatherFromModelParallelRegion.apply(input_, group)
```

**四组配对构成一张完整的表**：

| 函数 | 前向 | 反向 |
|---|---|---|
| `copy_to_...` | **拷贝（无通信）** | **all-reduce** |
| `reduce_from_...` | **all-reduce** | **拷贝** |
| `scatter_to_...` | **reduce-scatter** | **all-gather** |
| `gather_from_...` | **all-gather** | **split** |

**「`copy_to` 与 `reduce_from` 互为逆」**——**这就是「切列配反向归约、切行配前向归约」的实现**。

**「`scatter_to` 与 `gather_from` 是另一个对偶」**——**前者前向切、反向拼；后者前向拼、反向切**。**用于序列并行**（**把序列维度切开**）。

**四个值得注意的细节**：

1. **「`reduce_from_...` 有一个 `ordered=False` 的关键字参数」**——**docstring 说「TP linears may opt into ordered sums」**。**这是为了数值可复现**：**浮点加法不满足结合律，**不同的归约顺序会给出不同的结果**。**要复现实验就得有序归约**（**代价是慢一些**）；
2. **「`gather_from_...` 有短路」**——**`get_pg_size(group) == 1` 时 `return input_`**。**注意 `scatter_to_...` 没有短路**——**因为它前向是「切」，大小为 1 时切开等于原样，但反向的 all-gather 仍然要对，所以不短路也不会错**（**略浪费**）；
3. **「`group=None` 时用 `get_tensor_model_parallel_group_if_none(group)`」**——**默认取全局 TP 组，但也允许显式传入**——**这让同一个层可以用在不同的并行配置里**；
4. **「返回的是 `.apply(...)` 的结果」**——**`autograd.Function.apply` 是唯一能把「前向与反向定义成不同行为」的方式**。

**`ColumnParallelLinear` 的 docstring 把数学写得很清楚**：

```
The linear layer is defined as Y = XA + b. A is parallelized along
its second dimension as A = [A_1, ..., A_p].
```

**它的构造参数有 17 个，每一个都对应一个真实的性能取舍**：

- **`gather_output`**：**是否在前向末尾 all-gather 输出**——**`False`（默认）时各卡只持有 `Y_i = XA_i`，交由下游的 `RowParallelLinear` 去汇总**；
- **`skip_bias_add`**：**不加 bias，把它返回给调用方**——**「这样 bias 可以与其他逐元素算子融合」**；
- **`skip_weight_param_allocation`**：**不分配权重，前向时由调用方传入**——**用于 `torch.nn.functional.linear` 风格调用**；
- **`is_expert`**：**这个层是 MoE 专家**——**MoE 的通信模式不同**；
- **`disable_grad_reduce`**：**禁用输出梯度的跨 TP 归约**——**注释说「这是给 NeMo 的 LoRA Adapter 用的，让它把归约延迟并与其他梯度融合」**；
- **`embedding_activation_buffer` / `grad_output_buffer`**：**为 `defer_embedding_wgrad_compute` 预留的激活与梯度缓冲**——**「把最后一层的权重梯度计算延后，让通信与计算重叠」**；
- **`output_dtype`**：**当它与输入 dtype 不同时，走 Transformer Engine 的 `general_gemm`**；
- **`stride` / `keep_master_weight_for_test` / `tp_comm_buffer_name` / `pg_collection`**：**步长、测试用主权重、通信缓冲名、进程组集合**。

**`linear_with_grad_accumulation_and_async_allreduce` 是「带梯度累积与异步 all-reduce 的线性层」**——**它把「梯度累积」与「异步通信」两件事塞进了一次调用**。

## 关键取舍

**源码事实：** `megatron/core/tensor_parallel/mappings.py`（750 行）定义 `copy_to_tensor_model_parallel_region`（docstring「Wrapper for autograd function: forward: copy, backward allreduce」）、`reduce_from_tensor_model_parallel_region(input_, group=None, *, ordered=False)`（docstring「Forward all-reduce, backward copy; TP linears may opt into ordered sums.」）、`scatter_to_tensor_model_parallel_region`（「forward: RS, backward: AG <last dim>」）、`gather_from_tensor_model_parallel_region`（「forward: AG, backward: split <last dim>」，`get_pg_size(group) == 1` 时 `return input_`）、`scatter_to_sequence_parallel_region`（「forward: split, backward: AG <last dim>」），全部委托给 `_CopyToModelParallelRegion` / `_ReduceFromModelParallelRegion` / `_ScatterToModelParallelRegion` / `_GatherFromModelParallelRegion` / `_ScatterToSequenceParallelRegion` 这几个 `autograd.Function`。

**源码事实：** `megatron/core/tensor_parallel/layers.py`（1832 行）定义 `class ColumnParallelLinear(torch.nn.Module)`（docstring「The linear layer is defined as Y = XA + b. A is parallelized along its second dimension as A = [A_1, ..., A_p].」，参数含 `gather_output` / `skip_bias_add` / `skip_weight_param_allocation` / `embedding_activation_buffer` / `grad_output_buffer` / `is_expert` / `disable_grad_reduce`（注释「used by Lora Adapter in Nemo to delay and fuse reduction」）/ `output_dtype` / `pg_collection`）、`RowParallelLinear`、`VocabParallelEmbedding`、`linear_with_grad_accumulation_and_async_allreduce`。

**架构推论：** 「切列配反向归约、切行配前向归约」是**「把通信放在必须的位置」**。**它让「一个 MLP 一次 all-reduce」成为可能**——**这与 PG 的「每个算子只在必要时取锁」是同一纪律**。

**架构推论：** 「用 `autograd.Function` 承载通信」是**「前向与反向行为不同时唯一正确的表达方式」**。**普通算子做不到「前向不通信、反向通信」**。

**架构推论：** 「`ordered` 参数保证归约顺序确定」揭示了**「浮点不满足结合律，所以并行归约天生不可复现」**。**要复现就必须付性能代价**。**这是一个必须显式暴露给用户的取舍**，**而不是偷偷选一个**。

**架构推论：** 「通信组大小为 1 时短路」是**「退化情形要短路」**。**与 [a01](a01-parallel-state.md) 的「大小为 1 的维度可自动补位」是同一类优化**。

**架构推论：** 「17 个构造参数各对应一个性能取舍」说明**「高性能层的接口必然是臃肿的」**——**因为每个优化都需要一个开关**。**这与主核的「模块参数的少数关键开关」形成对比**：**数据库内核更倾向于「自适应」而不是「暴露开关」**。

**而有一处主核明显更强：「通信要能被统一计量」。** **Megatron 的通信散落在几十个 `autograd.Function` 里**，**计数与计时要靠外部 profiler**；**DeepSpeed 至少用 `timed_op` 装饰器统一包了一层**。**「统一计量」是主核的多模态存储要提前设计的**。

对 agent 工程最直接的价值有五条。其一，**「切列配反向归约、切行配前向归约」**：agent 的分工要把协调放在必须的位置。其二，**「用 autograd.Function 表达前后向不对称」**：agent 的工具要能定义「前向便宜反向贵」的行为。其三，**「可复现性要显式暴露取舍」**：agent 的并行归约要么有序要么明确声明不可复现。其四，**「退化情形要短路」**：agent 的单节点路径不该走分布式流程。其五，**「高性能接口必然臃肿」**：agent 的接口要接受「关键开关多于理想值」这一现实。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/tensor_parallel/mappings.py` | `copy_to_tensor_model_parallel_region` | 前向拷贝、反向 all-reduce |
| `megatron/core/tensor_parallel/mappings.py` | `reduce_from_tensor_model_parallel_region` | 前向 all-reduce、反向拷贝（`ordered` 可控） |
| `megatron/core/tensor_parallel/mappings.py` | `scatter_to_tensor_model_parallel_region` | 前向 reduce-scatter、反向 all-gather |
| `megatron/core/tensor_parallel/mappings.py` | `gather_from_tensor_model_parallel_region` | 前向 all-gather、反向 split（大小为 1 时短路） |
| `megatron/core/tensor_parallel/mappings.py` | `scatter_to_sequence_parallel_region` | 序列并行的切分 |
| `megatron/core/tensor_parallel/layers.py` | `ColumnParallelLinear` | 按列切的线性层（17 个构造参数） |
| `megatron/core/tensor_parallel/layers.py` | `RowParallelLinear` | 按行切的线性层 |
| `megatron/core/tensor_parallel/layers.py` | `VocabParallelEmbedding` | 按词表切的 Embedding |
| `megatron/core/tensor_parallel/layers.py` | `linear_with_grad_accumulation_and_async_allreduce` | 梯度累积 + 异步 all-reduce |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/tensor_parallel/layers.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/tensor_parallel/layers.py)
- [Megatron-LM 论文（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053)
- [PyTorch autograd.Function 文档](https://pytorch.org/docs/stable/notes/extending.html)

## 与主核 / AI 的关系

Megatron 的张量并行层与主核（多模态数据库内核）在「**把一个算子切开分给多个执行单元，并保证通信总量不增加**」这个问题上同构——**而主核的并行查询在这一点上有完全相同的数学结构**。

**「切列配反向归约、切行配前向归约」在主核里有极其精确的对应：PostgreSQL 的并行 Hash Join 的「构建侧」与「探测侧」。**

**PG 的并行 Hash Join 里**：

- **构建侧（build）**：**每个 worker 只构建哈希表的一部分**——**这相当于「按列切」**，**代价是「最后要把探测结果汇总」**；
- **探测侧（probe）**：**每个 worker 独立探测自己那份哈希表**——**这相当于「按行切」**，**代价是「探测前要把数据分发」**。

**「两边的工作量与通信量之和守恒」是同一条规律**。

**更贴近的对照是 PG 的 `PartialAggregate` 与 `FinalizeAggregate`**：**partial 阶段各 worker 本地聚合（无通信），finalize 阶段汇总（一次通信）**——**这正是 `ColumnParallelLinear` 接 `RowParallelLinear` 的结构**。

**「用 autograd.Function 表达前后向不对称」在主核里有非常有意思的对照：PostgreSQL 的 `AccessMethod` 的 `ambeginscan` / `amendscan`。** **PG 的索引访问方法要定义「开始扫描」与「结束扫描」两个成对的操作**，**中间的 `amgettuple` 可能被调用多次**——**「生命周期不对称」的接口在两边都存在**。

**「`ordered` 参数保证归约顺序」在主核里有教科书级对应：PostgreSQL 的 `ORDER BY` 与 `parallel_leader_participation`。** **PG 的并行排序里，每个 worker 排自己的部分，最后由 leader 归并**——**「归并顺序决定最终结果」**。**PG 明确保证「并行排序与串行排序结果一致」**（**因为排序是全序**），**但「并行聚合的浮点求和」则不保证**。

**这个对照给出一个清晰的分界**：**「全序操作可以并行且可复现，非结合律操作并行后不可复现」**。**Megatron 的 `ordered=True` 是在「浮点求和」这个非结合律操作上强行恢复可复现性**。

**「通信组大小为 1 时短路」在主核里有精确对应：PostgreSQL 的「单表查询不需要并行计划」。** **PG 的 `min_parallel_table_scan_size` 让「小表直接串行扫」**——**「退化情形不走并行路径」**。

**「17 个构造参数各对应一个性能取舍」与主核形成鲜明对比。** **PG 的 `B-tree` 只有 `fillfactor` 一个有意义的调优参数**——**其他都是自适应的**。**这是两种不同的成熟度**：

- **Megatron**：**用户必须知道每个开关**（**因为训练的性能敏感度极高，且没有自适应空间**）；
- **PG**：**系统自动选择，用户只在必要时调**（**因为查询负载多样，无法预先调优**）。

**而 Megatron 在这件事上有一个明确的局限**：**「通信要能被统一计量」它做不到**——**通信散落在几十个 `autograd.Function` 里，**计数与计时靠外部 profiler**。**DeepSpeed 至少用 `timed_op` 装饰器统一包了一层**。

**主核的多模态存储若要支持跨设备数据搬运，**必须提前设计「统一计量」**——**否则「这次查询搬了多少字节」这个问题永远答不出来**。

对 agent 工程最直接的价值有五条。其一，**「切列配反向归约、切行配前向归约」**：agent 的分工要把协调放在必须的位置，总量守恒。其二，**「全序操作可并行且可复现，非结合律操作并行后不可复现」**：agent 的并行聚合要区分这两类。其三，**「可复现性要显式暴露取舍」**：agent 若需要确定性，必须付出有序归约的代价。其四，**「退化情形要短路」**：agent 的单节点路径不该走分布式流程。其五，**「跨设备搬运要有统一计量」**：agent 要能回答「这次操作搬了多少字节」。
