---
project: megatron-lm
feature: pp-schedules
title: 流水调度
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/pipeline_parallel/schedules.py
    symbols: [get_forward_backward_func, forward_backward_pipelining_without_interleaving, forward_backward_pipelining_with_interleaving, forward_step_calc_loss, backward_step]
---
## 一句话职责

按流水度选一套前向反向编排：不交织的 1F1B、交织的虚拟流水、或者干脆全前向后全反向，并处理各自的收尾。

## 机制是什么

**流水并行的核心矛盾是「气泡」**——**流水线起停时，总有 stage 在空等**。

**气泡的多少完全由「微批怎么排」决定**。**Megatron 支持三种排法**：

| 排法 | 特点 | 何时用 |
|---|---|---|
| **`without_interleaving`** | **经典 1F1B**——每个 stage 只持有一段连续的层 | `virtual_pipeline_model_parallel_size` 为 1 |
| **`with_interleaving`** | **虚拟流水**——每个 stage 持有多段不连续的层，**交替算** | `vp_size > 1` |
| **无流水（`pp=1`）** | **全部微批先前向再全反向** | 单卡或不切流水 |

**「交织」的核心洞察是「一个 stage 里的多段层可以交替算，从而填满气泡」**。**代价是「同一时刻要多存几份激活值」**。

**第二个要点是「调度是一个函数工厂」**——**`get_forward_backward_func` 不返回结果，而是「返回一个函数」**。**这个函数知道怎么跑这个配置的前向反向**。

**这与 `triton-server` 的「指令映射表」、`deepspeed` 的「调度生成器」是同一类抽象**——**「把『怎么执行』变成可替换的第一个类对象」**。

**第三个要点是「一整个 batch 被切成 micro_batch × num_microbatches」**——**而「梯度累积」就发生在「多个微批共用一次 optimizer step」上**。

**所以流水并行天然依赖梯度累积**——**不能有「一个微批一个 step」**。

## 怎么实现的

**`get_forward_backward_func` 的签名只有三个参数，但 docstring 极长**：

```python
def get_forward_backward_func(
    pp_size: Optional[int] = None,
    vp_size: Optional[int] = None,
    schedule_pg_collection: Optional[MultiModuleProcessGroupCollection] = None,
):
    """Retrieves the appropriate forward_backward function given the
    configuration of parallel_state.

    Returns a function that will perform all of the forward and
    backward passes of the model given the pipeline model parallel
    world size and virtual pipeline model parallel world size in the
    global parallel_state.
    ...
    """
```

**「函数工厂 + 惰性选择」的两个好处**：

1. **调用方不需要知道有几种调度**——**拿到函数就能用**；
2. **调度可以在运行时根据并行配置决定**——**不需在启动时就分支到不同的代码路径**。

**docstring 对 `forward_step_func` 的契约有一条很实用的说明**：

> A third argument, `checkpoint_activations_microbatch`, indicates that the activations for this microbatch should be checkpointed. A `None` value for this argument indicates that the default from the configuration should be used. **This is used when the `num_microbatches_with_partial_activation_checkpoints` is used.**

**「第三种参数用 `None` 表示『按配置的默认』」**——**这是一个很常见的模式**（**与 Triton 的「三态更新」异曲同工**），**但这里只用了两态（显式指定 / 用默认）**。

**docstring 里还直接给了一个完整的 loss 函数示例**：

```python
def loss_func(loss_mask, output_tensor):
    losses = output_tensor.float()
    loss_mask = loss_mask.view(-1).float()
    loss = torch.sum(losses.view(-1) * loss_mask) / loss_mask.sum()

    # Reduce loss for logging.
    averaged_loss = average_losses_across_data_parallel_group([loss])
```

**「`torch.sum(...) / loss_mask.sum()`」是最标准的「按 token 数归一」的 loss**——**因为不同样本的有效 token 数不一样，直接平均会让短样本被高估**。

**「`average_losses_across_data_parallel_group`」**——**log 用的 loss 要跨 DP 组求平均**，**因为每个 rank 只看到一部分数据**。

**三个调度函数**：

- **`forward_backward_pipelining_without_interleaving`**：**经典 1F1B**；
- **`forward_backward_pipelining_with_interleaving`**：**虚拟流水（交织 1F1B）**；
- **`forward_step_calc_loss`**：**把前向输出喂给 loss 函数**；
- **`backward_step` / `backward_step_multimodule`**：**反向一步**（**`multimodule` 版本处理多模块**）。

**其他关键函数**：

- **`deallocate_output_tensor`**：**释放输出张量**——**1F1B 的关键动作**（**用完立刻释放激活值**）；
- **`custom_backward`**：**自定义反向**；
- **`_normalize_loss_scale` / `_compute_loss_scale` / `_get_moe_loss_scale` / `_get_mtp_loss_scale` / `_set_mtp_loss_scale`**：**各种 loss 缩放**（**MoE 的辅助损失、MTP 的多 token 预测损失各有各的缩放**）；
- **`_build_default_pg_collection`**：**建立默认的进程组集合**；
- **`check_first_val_step`**：**检查「是不是第一个验证步」**。

**「loss 缩放被拆成这么多函数」说明「一个 batch 的 loss 不是一个数」**——**它至少包含「主 loss + MoE 辅助损失 + MTP 损失 + 各种正则项」**，**每一项的缩放规则不同**。

**`_get_moe_loss_scale` 与 `_get_mtp_loss_scale` 分开**——**MoE 辅助损失要按「专家数」缩放，MTP 损失要按「预测深度」缩放**。

## 关键取舍

**源码事实：** `megatron/core/pipeline_parallel/schedules.py`（2550 行）定义 `get_forward_backward_func(pp_size=None, vp_size=None, schedule_pg_collection=None)`（docstring「Retrieves the appropriate forward_backward function given the configuration of parallel_state. Returns a function that will perform all of the forward and backward passes of the model given the pipeline model parallel world size and virtual pipeline model parallel world size」，并说明 `forward_step_func` 的第三个参数 `checkpoint_activations_microbatch`「A None value for this argument indicates that the default from the configuration should be used. This is used when the num_microbatches_with_partial_activation_checkpoints is used.」）、`forward_backward_pipelining_without_interleaving`、`forward_backward_pipelining_with_interleaving`、`forward_step_calc_loss`、`backward_step` / `backward_step_multimodule`、`deallocate_output_tensor`、`custom_backward`、`_normalize_loss_scale`、`_compute_loss_scale`、`_get_moe_loss_scale`、`_get_mtp_loss_scale`、`_set_mtp_loss_scale`、`_build_default_pg_collection`、`check_first_val_step`；docstring 内附 `loss_func` 示例（`torch.sum(losses.view(-1) * loss_mask) / loss_mask.sum()` 与 `average_losses_across_data_parallel_group([loss])`）。

**架构推论：** 「函数工厂按配置选调度」是**「把策略选择推迟到运行时」**。**这与 Triton 的「指令类型 → 执行函数映射表」、DeepSpeed 的「调度生成器」是同一族抽象**——**「怎么执行」是可替换的第一类对象**。

**架构推论：** 「流水并行天然依赖梯度累积」是**「并行方式的数学约束」**。**流水线要多个微批在飞，就不能一个微批一次 step**。**这个约束不是实现选择，而是结构必然**。

**架构推论：** 「`None` 表示用配置默认」是**「两态参数」**（显式 / 默认）。**比 Triton 的三态（设置 / 保持 / 清除）弱一档**，**但在「每次调用都是独立的」场景下够用**。

**架构推论：** 「loss 缩放拆成多个函数」揭示了**「一个 batch 的 loss 是多项之和」**。**MoE 的辅助损失要按专家数缩放、MTP 损失要按预测深度缩放**——**「每一类正则项的缩放规则都不同」**。

**架构推论：** 「`deallocate_output_tensor` 是 1F1B 的关键动作」——**气泡优化的本质是「尽早释放激活值以腾出显存给下一个微批」**。**这与 PG 的「尽早 `ReleaseBuffer` 让 buffer 可被复用」是同一纪律**。

**而有一处主核明显更强：「调度要能给出气泡的量化估计」。** **Megatron 的三种调度是「选一个跑」，**但没有「这个配置的气泡占比是多少」的输出**；**PG 的 `EXPLAIN` 会给出「这个计划的代价」**。

对 agent 工程最直接的价值有五条。其一，**「函数工厂按配置选执行策略」**：agent 的执行编排要能按配置切换。其二，**「并行方式的数学约束要认」**：agent 的并发模型有其内在约束，不能随意组合。其三，**「`None` 表示用默认」**：agent 的可选参数用两态表达。其四，**「多项 loss 各有缩放规则」**：agent 的多目标奖励要分别定义缩放。其五，**「尽早释放中间结果」**：agent 的中间产物要及时释放以腾出上下文。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/pipeline_parallel/schedules.py` | `get_forward_backward_func` | 按 pp_size / vp_size 选调度（函数工厂） |
| `megatron/core/pipeline_parallel/schedules.py` | `forward_backward_pipelining_without_interleaving` | 经典 1F1B |
| `megatron/core/pipeline_parallel/schedules.py` | `forward_backward_pipelining_with_interleaving` | 虚拟流水（交织 1F1B） |
| `megatron/core/pipeline_parallel/schedules.py` | `forward_step_calc_loss` | 前向输出喂给 loss 函数 |
| `megatron/core/pipeline_parallel/schedules.py` | `backward_step` / `backward_step_multimodule` | 反向一步 |
| `megatron/core/pipeline_parallel/schedules.py` | `deallocate_output_tensor` | 用完立刻释放激活值 |
| `megatron/core/pipeline_parallel/schedules.py` | `_get_moe_loss_scale` / `_get_mtp_loss_scale` | 各类损失的不同缩放 |
| `megatron/core/pipeline_parallel/schedules.py` | `_build_default_pg_collection` | 默认进程组集合 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/pipeline_parallel/schedules.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/pipeline_parallel/schedules.py)
- [Megatron-LM 论文（arXiv:2104.04473）](https://arxiv.org/abs/2104.04473)
- [GPipe 论文（arXiv:1811.06965）](https://arxiv.org/abs/1811.06965)

## 与主核 / AI 的关系

Megatron 的流水调度与主核（多模态数据库内核）在「**把一次大执行切成多个可并发的子任务，并安排它们的时序以最小化空转**」这个问题上同构——**而 PG 在这个领域有一个 Megatron 没有的东西：显式的代价模型**。

**「气泡」在主核里有极其精确的对应：PostgreSQL 的并行查询启动开销。** **PG 启动一个并行查询要 fork worker、建立共享内存、初始化通信**——**这段开销就是「气泡」**。**所以 PG 有 `min_parallel_table_scan_size` 与 `parallel_setup_cost` / `parallel_tuple_cost` 两个代价参数**——**「小查询不值得并行」**。

**Megatron 的 `get_forward_backward_func` 是「按配置选调度」**，**但它不告诉你「这个配置的气泡占比」**；**PG 的 `EXPLAIN` 会明确告诉你「并行版的代价是 X，串行版是 Y」**。

**这个对照给 agent 系统的启示非常直接**：**agent 的并行执行（同时调多个工具、同时跑多个子任务）**也有启动开销**（**建立连接、准备上下文、合并结果**）——**「什么时候不值得并行」必须能被估算**，**而不是「能并行就并行」**。

**「流水并行天然依赖梯度累积」在主核里有精确对应：PostgreSQL 的「批量提交」。** **PG 的 `COMMIT` 有 `synchronous_commit=off` 与「组提交」机制**——**多个事务的 WAL 记录一次性 fsync**——**「多个小操作合批才有收益」**。

**「不能一个微批一个 step」与「不能一个事务一次 fsync」是同一类结构约束**。

**「1F1B 的核心是尽早释放激活值」在主核里有教科书级对应：PostgreSQL 的 `ReleaseBuffer` 与 buffer 复用。** **PG 的每个算子算完一页就 `ReleaseBuffer`**，**让那一页能被别的算子复用**——**「尽早释放」是「有限缓冲池能跑大查询」的前提**。

**这与 1F1B 的 `deallocate_output_tensor` 完全同构**。

**「loss 缩放拆成多个函数」在主核里有精确对应：PostgreSQL 的 `pg_stat_statements` 的各项统计分离。** **PG 把 `shared_blks_hit` / `shared_blks_read` / `temp_blks_written` 分开统计**——**「不同来源的开销要分开记」**。

**Megatron 把「主 loss / MoE 辅助损失 / MTP 损失」分开缩放**——**同一纪律：混在一起就分不清谁在起作用**。

**而有一处主核明显更强：「调度要能给出量化估计」。** **PG 的 `EXPLAIN` 不只给计划，还给 `cost=0.00..35.50 rows=2550 width=4` 这样的量化代价**。**Megatron 的三种调度是「选一个跑」，**跑完才知道快不快**。

**这对 agent 系统的启示**：**agent 若提供「并行 / 串行」的选择，**必须能给出「预估耗时」**——**否则用户无法判断该选哪个**。

**「虚拟流水（交织）」这个概念在主核里有非常有意思的对照：PostgreSQL 的「交错执行多个子计划」。** **PG 的 `Append` 节点会按顺序从多个子计划取行**——**「多个子计划交替产出」**。**但 PG 的交替是「按需拉取」，Megatron 的交替是「按调度强制」**——**「拉取式 vs 推送式」是两种不同的编排哲学**。

**Megatron 的调度是「推送式」**（**引擎决定什么时候算什么**），**PG 的执行器是「拉取式」**（**上层算子向上层要一行**）。**两者各有优势**：**推送式适合「固定的流水线」，拉取式适合「动态的查询**。

**主核的多模态查询若要做「模态间的流式处理」，**拉取式更自然**（**「文本模型要一行，就去拉一行图像特征」**）；**若做「固定的预处理流水线」，推送式更高效**。

对 agent 工程最直接的价值有五条。其一，**「并行要有启动开销的估算」**：agent 不能「能并行就并行」。其二，**「多个小操作合批才有收益」**：agent 的批处理要跨操作合并。其三，**「尽早释放中间结果」**：agent 要及时清理已消费的上下文。其四，**「不同来源的开销要分开记」**：agent 的多项奖励与损失要分别统计。其五，**「推送式 vs 拉取式是两种编排哲学」**：agent 的流水线要按场景选一种。
