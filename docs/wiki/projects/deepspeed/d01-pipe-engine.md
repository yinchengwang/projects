---
project: deepspeed
feature: pipe-engine
title: 流水引擎
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/pipe/engine.py
    symbols: [PipelineEngine, _exec_schedule, _exec_forward_pass, _exec_backward_pass, _exec_send_activations, _exec_recv_activations, _exec_reduce_grads]
---
## 一句话职责

执行调度器产出的指令：把激活值在 stage 之间传来传去，把梯度归约掉，推进训练。

## 机制是什么

**流水引擎要解决的核心问题是「数据在 stage 之间怎么流动」**。

**一条完整的数据流**：

1. **Stage 0** 拿到原始输入，**前向**，**把第 0 层的输出（激活值）发给 Stage 1**；
2. **Stage 1** 收到激活值，**前向**，**发给 Stage 2**；
3. ……
4. **最后一个 stage** 算出 loss，**反向**，**把第 L-1 层的梯度发给 Stage L-2**；
5. ……
6. **Stage 0** 收到第一层的梯度，**反向完毕**。

**「每个 stage 要同时处理多个微批」**——**这是流水并行的本质**：**Stage 0 在算微批 2 的前向时，微批 1 的激活值还占着显存**。

**所以要管理「流水线缓冲区」**——**每个缓冲区存一个微批在某层的激活值**。

**第二个要点是「激活值是最大的显存占用」**——**一个 batch 的所有层的激活值全存下来，显存直接爆**。**1F1B 调度就是为此设计的**：**算完反向的微批立刻释放它的激活值**。

**第三个要点是「通信与计算要重叠」**——**Stage 0 在算当前微批时，要同时接收上一个 stage 发来的激活值**。

## 怎么实现的

**`_exec_schedule` 是「执行一个调度」的入口**——**它极短但信息量极大**：

```python
def _exec_schedule(self, pipe_schedule):
    # Reserve and reset buffers.
    self._reserve_pipe_buffers(pipe_schedule.num_pipe_buffers())
    self.fwd_outputs = []

    # For each step in the schedule
    for step_cmds in pipe_schedule:
        # For each instruction in the step
        for cmd in step_cmds:
            if type(cmd) not in self._INSTRUCTION_MAP:
                raise RuntimeError(f'{self.__class__.__name__} does not understand instruction {repr(cmd)}')

            # Equivalent to: self._exec_forward_pass(buffer_id=0)
            self._exec_instr = MethodType(self._INSTRUCTION_MAP[type(cmd)], self)
            self._exec_instr(**cmd.kwargs)
```

**四个设计点**：

1. **「`_INSTRUCTION_MAP` 是「指令类型 → 执行函数」的映射」**——**调度器产出的指令类型，引擎这边用字典查表**；
2. **「未知指令直接 `RuntimeError`」**——**「调度器与引擎的契约不匹配要立刻暴露，不能静默跳过」**；
3. **「`MethodType(self._INSTRUCTION_MAP[type(cmd)], self)`」**——**把执行函数绑定成方法**，**这样函数内部可以用 `self.` 访问引擎状态**。**注释「Equivalent to: self._exec_forward_pass(buffer_id=0)」说明了它的效果**；
4. **「`self._exec_instr(**cmd.kwargs)`」**——**用指令的关键字参数调用**——**这正是 `PipeInstruction` 把 kwargs 转成属性的原因**。

**「指令 → 方法的映射表」是本组最值得学的一个设计**——**它让「调度策略」与「执行机制」彻底解耦**：**加一种新调度，只需写一个生成器；加一种新指令，只需在引擎里加一个方法并注册到映射表**。

**`_exec_forward_pass` 揭示了「激活值怎么传」**：

```python
def _exec_forward_pass(self, buffer_id):
    self.tput_timer.start()

    if isinstance(self.pipe_buffers['inputs'][buffer_id], tuple):
        inputs = tuple(t.clone() for t in self.pipe_buffers['inputs'][buffer_id])
    else:
        inputs = self.pipe_buffers['inputs'][buffer_id].clone()

    # collect the partitioned input from the previous stage
    if self.is_pipe_partitioned and not self.is_first_stage():
        if self.pipe_partition_input_meta_cache is None:
            self.pipe_partition_input_meta_cache = inputs[0].to('cpu')
        part_input = PartitionedTensor.from_meta(meta=self.pipe_partition_input_meta_cache,
                                                 local_part=inputs[1],
                                                 group=self.grid.get_slice_parallel_group())

        inputs = (part_input.full(), *inputs[2:])
        inputs[0].requires_grad = True
```

**五个关键点**：

1. **「`.clone()`」**——**必须克隆**，**因为流水线缓冲区会被重用**，**直接用会被下一次覆盖**；
2. **「`t.clone() for t in ...`」**——**tuple 输入要逐个克隆**；
3. **「`pipe_partition_input_meta_cache`」**——**「流水并行 + 序列并行」组合时，**上一个 stage 发来的是分片数据**，**要重新聚合**；
4. **「`PartitionedTensor.from_meta(meta=..., local_part=..., group=...)`」**——**「从元信息 + 本地分片重建完整张量」**——**这与 llama.cpp 的「分页 KV」是同一思路的变体**；
5. **「`inputs[0].requires_grad = True`」**——**输入张量要能回传梯度**。

**「`is_pipe_partitioned` 与 `is_first_stage()` 两个条件」说明「流水与序列并行可以叠加」**。

**其余方法各司其职**：

- **`_exec_backward_pass`**：反向；
- **`_exec_send_activations` / `_exec_recv_activations`**：**stage 间的激活值收发**；
- **`_exec_send_grads` / `_exec_recv_grads`**：**stage 间的梯度收发**；
- **`_exec_reduce_grads` / `_exec_reduce_tied_grads` / `_bf16_reduce_grads`**：**三种梯度归约**（**普通 / 绑定权重 / bf16 特殊路径**）；
- **`_reserve_pipe_buffers`**：**预留流水线缓冲区**；
- **`is_gradient_accumulation_boundary`**：**判断当前是否是梯度累积边界**；
- **`get_pipeline_parallel_rank`**：**本进程在流水组里的排名**；
- **`is_first_stage` / `is_last_stage`**：**是不是首/末 stage**；
- **`_loss_stage_global_rank`**：**算 loss 的那个 stage 的全局 rank**；
- **`tput_log`**：**吞吐日志**；
- **`_aggregate_total_loss`**：**跨 stage 汇总 loss**；
- **`set_has_attention_mask`**：**设置是否有 attention mask**；
- **`_bcast_pipe_scalar`**：**广播标量**（**比如 loss 因子**）。

**「`_exec_reduce_tied_grads` 与 `_exec_reduce_grads` 分开」**——**绑定权重的梯度归约跨越流水 stage，**而普通梯度归约在 stage 内的数据并行组内**，**两者的通信组不同**。

**「`_bf16_reduce_grads` 单独一条路径」**——**bf16 的梯度归约需要特殊处理**（**数值稳定性**）。

## 关键取舍

**源码事实：** `deepspeed/runtime/pipe/engine.py`（1381 行）定义 `class PipelineEngine`；`_exec_schedule(pipe_schedule)` 先 `self._reserve_pipe_buffers(pipe_schedule.num_pipe_buffers())` 与 `self.fwd_outputs = []`，再双层循环 `for step_cmds in pipe_schedule` / `for cmd in step_cmds`，未知指令抛 `RuntimeError(f'{self.__class__.__name__} does not understand instruction {repr(cmd)}')`，执行时 `self._exec_instr = MethodType(self._INSTRUCTION_MAP[type(cmd)], self)` 与 `self._exec_instr(**cmd.kwargs)`；`_exec_forward_pass(buffer_id)` 对 tuple 输入逐个 `.clone()`、对张量 `.clone()`，在 `is_pipe_partitioned and not self.is_first_stage()` 时用 `PartitionedTensor.from_meta(meta=self.pipe_partition_input_meta_cache, local_part=inputs[1], group=self.grid.get_slice_parallel_group())` 重建完整输入并置 `inputs[0].requires_grad = True`；另有 `_exec_backward_pass` / `_exec_send_activations` / `_exec_recv_activations` / `_exec_reduce_grads` / `_exec_reduce_tied_grads` / `_bf16_reduce_grads` / `_reserve_pipe_buffers` / `is_gradient_accumulation_boundary` / `get_pipeline_parallel_rank` / `is_first_stage` / `is_last_stage` / `tput_log` / `_aggregate_total_loss`。

**架构推论：** 「指令类型 → 执行函数的映射表」是**「策略与机制解耦」**的标准形态。**这与主核的「算子节点类型 → 执行函数」是同一思想**——**PG 的 `ExecProcNode` 按节点类型分派到不同的执行函数**。**「加新行为只需注册，不改核心流程」**。

**架构推论：** 「未知指令立刻报错」是**「契约不匹配要早暴露」**。**在并行系统里，一个被静默忽略的指令可能导致部分 stage 卡死、其余 stage 空转**——**报错比挂死好排查得多**。

**架构推论：** 「`MethodType` 绑定 + `**cmd.kwargs` 调用」是**「用数据描述调用」**。**指令携带参数，引擎按参数执行**——**这让指令可以被打印、存档、跨进程传输**。

**架构推论：** 「缓冲区内容必须克隆」揭示了**「流水线缓冲区是被重用的，持有者不能假设独占」**。**这与主核的「buffer pool 里的页会被复用，持有者要 pin 住」是同一纪律**。

**架构推论：** 「流水并行与序列并行可叠加」说明**「并行维度是正交的」**。**这与主核的「数据并行 + 索引并行 + 分区裁剪」叠加是同一思路**。

**而有一处主核明显更强：「流水引擎要能观测气泡与吞吐」。** **DeepSpeed 有 `tput_log` 记录吞吐**，**但没有「这个调度实际产生了多少气泡」的指标**；**PG 的 `EXPLAIN ANALYZE` 会给出「实际行数 vs 估算行数」，能看出计划偏差**。

对 agent 工程最直接的价值有五条。其一，**「策略与机制解耦，用映射表注册」**：agent 的能力注册要走这条路。其二，**「未知指令要立刻报错」**：agent 的编排指令不匹配不能静默。其三，**「被重用的缓冲区持有者要克隆或 pin」**：agent 的上下文缓存不能假设独占。其四，**「并行维度正交可叠加」**：agent 的并发策略要能组合。其五，**「要能观测实际偏差」**：agent 要能看出「实际执行与计划差多少」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/pipe/engine.py` | `PipelineEngine` | 流水引擎（唯一类） |
| `deepspeed/runtime/pipe/engine.py` | `_exec_schedule` | 指令分发（映射表 + `MethodType` 绑定） |
| `deepspeed/runtime/pipe/engine.py` | `_exec_forward_pass` | 前向与激活值聚合（`PartitionedTensor.from_meta`） |
| `deepspeed/runtime/pipe/engine.py` | `_exec_backward_pass` | 反向 |
| `deepspeed/runtime/pipe/engine.py` | `_exec_send_activations` / `_exec_recv_activations` | stage 间激活值收发 |
| `deepspeed/runtime/pipe/engine.py` | `_exec_reduce_grads` / `_exec_reduce_tied_grads` / `_bf16_reduce_grads` | 三种梯度归约路径 |
| `deepspeed/runtime/pipe/engine.py` | `_reserve_pipe_buffers` | 流水线缓冲区预留 |
| `deepspeed/runtime/pipe/engine.py` | `is_first_stage` / `is_last_stage` / `get_pipeline_parallel_rank` | 拓扑位置判定 |
| `deepspeed/runtime/pipe/engine.py` | `is_gradient_accumulation_boundary` | 梯度累积边界判定 |
| `deepspeed/runtime/pipe/engine.py` | `tput_log` / `_aggregate_total_loss` | 吞吐日志与 loss 汇总 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/pipe/engine.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/pipe/engine.py)
- [DeepSpeed 文档：3D 并行](https://www.deepspeed.ai/tutorials/pipeline/)
- [PipeDream 论文（arXiv:1806.03377）](https://arxiv.org/abs/1806.03377)

## 与主核 / AI 的关系

DeepSpeed 的流水引擎与主核（多模态数据库内核）在「**多个处理单元之间传递中间结果并协同完成一次执行**」这个问题上同构——**这正是 PG 的「并行查询」与「共享执行」在做的事**。

**「指令类型 → 执行函数的映射表」在主核里有教科书级对应：PostgreSQL 的算子节点分派。** **PG 的 `ExecProcNode` 是一大串 `switch`**，**按 `nodeTag`（`T_SeqScan` / `T_IndexScan` / `T_NestLoop` / `T_HashJoin`…）分派到 `ExecSeqScan` / `ExecIndexScan` / `ExecNestLoop` / `ExecHashJoin`**。

**这是同一思想**：**「执行决策 = 节点类型，执行机制 = 一组处理函数」**。

**而 PG 的做法更进一步：每种算子是一个独立的 C 结构（`SeqScanState` / `IndexScanState`）**，**各自持有自己的状态**。**DeepSpeed 的指令则不带状态**（**只有 kwargs**），**状态在引擎里**。

**这个差别很重要**：

- **PG**：**算子状态是私有的**，**一个算子实例可以有多份状态**（**同一个计划节点在并行 worker 里各有一份**）；
- **DeepSpeed**：**指令是无状态的描述**，**状态在引擎的 `pipe_buffers` 里按 buffer_id 索引**。

**主核的多模态内核若要做并行查询执行，应该走 PG 的路**——**「算子状态私有」才能支持「同一个算子在多个 worker 里并发执行」**。

**「未知指令立刻报错」在主核里有精确对应：PostgreSQL 的 `elog(ERROR, ...)`。** **PG 遇到不认识的节点类型会直接报错**，**而不是跳过**——**这在并行查询里至关重要**（**一个 worker 报错但另一个继续跑，会导致全体卡死**）。

**「缓冲区内容必须克隆」在主核里有极其精确的对应：PostgreSQL 的 `ReleaseBuffer` 与 buffer pin。** **PG 里你 `ReadBuffer` 拿到的页，**在 `ReleaseBuffer` 之后可能被别人覆盖**——**所以 PG 用「pin（`BufferLock`）来保证独占」**，**而不是「无条件克隆」**。

**这个对照给出一个明确的取舍**：

- **DeepSpeed 用克隆**：简单、安全，**但显存开销翻倍**；
- **PG 用 pin**：零拷贝，**但需要显式的生命周期管理**。

**在显存紧张的训练场景选克隆是对的**；**在内存充裕但 IO 敏感的场景选 pin 是对的**。

**「流水并行与序列并行可叠加」在主核里有精确对应：PostgreSQL 的「数据并行 + 并行表扫描」。** **PG 的一个查询可以同时用「多个 worker 扫同一张表的不同块」（数据并行）与「多个 worker 扫不同的表」（并行 append）」**——**「不同的并行维度可以同时启用」**。

**「`PartitionedTensor.from_meta` 重建完整张量」在主核里有非常有意思的对照：PostgreSQL 的 `ParallelQuery` 的 `ParallelHeapScan`。** **PG 的并行 worker 各自持有一部分行**，**要「聚合成完整结果」时用 `Gather` 节点**——**「元信息 + 本地分片 → 完整结果」的模式与 `from_meta` 几乎一致**。

**而有一处主核明显更强：「气泡与吞吐要有指标」。** **DeepSpeed 的 `tput_log` 记录吞吐**，**但没有「这个调度实际产生了多少气泡」的指标**；**PG 的 `EXPLAIN (ANALYZE)` 会给出「实际行数 vs 估算行数」，并能算出偏差**。

**这对 agent 系统的启示**：**agent 的多 agent 编排也是一条「流水线」**（**规划 → 执行 → 校验 → 汇总**），**但 agent 目前普遍没有「气泡」的度量**——**「这一步在等谁」通常不可见**。

对 agent 工程最直接的价值有五条。其一，**「策略与机制解耦，用映射表注册」**：agent 的能力注册要走这条路。其二，**「未知指令要立刻报错」**：agent 的编排指令不匹配不能静默。其三，**「被重用的缓冲区要么克隆要么 pin」**：agent 的上下文缓存要明确选一种。其四，**「元信息 + 本地分片 → 完整结果」**：agent 的分片数据聚合要能重建。其五，**「要能观测实际偏差与气泡」**：agent 要能看出「这一步在等谁、等多久」。
