---
project: deepspeed
feature: pipe-schedule
title: 流水调度
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/pipe/schedule.py
    symbols: [PipeSchedule, TrainSchedule, InferenceSchedule, DataParallelSchedule, DualPipeVSchedule, PipeInstruction]
---
## 一句话职责

决定流水并行每一步该做什么——把「一个 batch 要切成几个微批、每步谁前向谁反向、什么时候同步」变成一串指令。

## 机制是什么

**流水并行的核心矛盾是「每张卡负责几层，所以每步有些卡在算、有些卡在等」**。**调度就是决定「谁在什么时候做什么」**。

**DeepSpeed 的做法非常优雅：调度是一个生成器，产出「指令序列」**。

**三种经典调度**：

| 调度 | 特点 | 气泡 |
|---|---|---|
| **GPipe** | **所有微批先前向完，再全部反向** | **最大（约 1/2）** |
| **1F1B** | **前向一个、反向一个交替** | **最小（约 1/3）** |
| **DualPipe** | **双向流水，前向与反向同时走** | **更小** |

**气泡（bubble）= 流水线的「空转比例」**——**理想情况下流水线应该满载，实际因为「第一个微批要走完整个前向才能开始反向」而必然有空转**。

**1F1B 的核心思想是「前向与反向配对」**——**当前面某个微批的激活值已经不再需要时（因为它的反向已算完），立刻用它的显存位置开始算下一个微批的前向**。

**第二个要点是「调度是数据驱动的指令流」**——**不是一堆 if/else 分支**。

**第三个要点是「同步点要显式」**——**`ReduceGrads` / `OptimizerStep` 是同步点**，**调度器要小心安排它们的顺序以避免死锁**。

## 怎么实现的

**`PipeInstruction` 是「一条指令」**：

```python
class PipeInstruction:
    """Base class for all instructions to be executed by the pipeline engine.

    All keyword arguments are stored as members similar to a ``namedtuple``. These are
    then accessible to the :class:`PipeEngine` during execution.

    Args:
        kwargs (optional): keyword arguments to store as members
    """

    def __init__(self, **kwargs):
        self.name = self.__class__.__name__
        self.kwargs = kwargs
        for key, val in kwargs.items():
            setattr(self, key, val)

    def __repr__(self):
        return call_to_str(self.name, **self.kwargs)
```

**三个设计点**：

1. **「`self.name = self.__class__.__name__`」**——**指令名取类名**，**不需要额外维护**；
2. **「`setattr(self, key, val)`」**——**关键字参数直接变成属性**，**「类似 namedtuple」的访问方式**；
3. **「`__repr__` 用 `call_to_str`」**——**能把指令打印成可执行的调用形式**，**这对调试流水线极有价值**。

**「指令用类表示而不是用元组或字典」**——**好处是「每个指令可以有自己的 docstring 与额外方法」**。

**具体的指令类**：

- **`OptimizerStep`**：**执行一次优化器 step 并清零梯度**。**注释写明「应在 `ReduceGrads` 与 `ReduceTiedGrads` 之后发出」**，且**「可以是数据并行 rank 之间的同步点」**；
- **`ReduceGrads`**：**在 stage 内的数据并行进程之间归约梯度**；
- **`ReduceTiedGrads`**：**在流水并行组内归约「权重绑定模块」的梯度**（**tied embeddings**）。**它的警告很值得注意**：

> The stages included in this synchronization point are not known until the model is partitioned among pipeline stages. **In the worst case, it includes all pipeline stages. This instruction should be scheduled carefully to avoid deadlocks.**

**「同步点的参与方在模型切分前是未知的」**——**这意味着调度器无法静态保证无死锁**。**这是一个真实的工程难题**，**DeepSpeed 明确警告而不是假装能解决**。

- **`BufferOpInstruction`**：**缓冲区操作指令**。

**`PipeSchedule` 是「调度基类」**——**它是一个抽象基类，产出指令序列**：

```python
class PipeSchedule(ABC):
    """Directs the execution of a pipeline engine by generating sequences of
    :class:`PipeInstruction`.

    Schedules are generators that yield sequences of
    :class:`PipeInstruction` to process the micro-batches in one batch.
    Each yielded step is atomic in the sense that a barrier
    synchronization can be placed between successive steps without
    deadlock.
```

**「Each yielded step is atomic in the sense that a barrier synchronization can be placed between successive steps without deadlock.」**——**这是整个设计的核心契约**：**「每一步是原子的，步与步之间可以插入屏障而不死锁」**。

**docstring 里直接给了一个完整示例**：

```python
class DataParallelSchedule(PipeSchedule):
    def steps(self):
        for step_id in range(self.micro_batches):
            cmds = [
                LoadMicroBatch(buffer_id=0),
                ForwardPass(buffer_id=0),
                BackwardPass(buffer_id=0),
            ]
            if step_id == self.micro_batches - 1:
                cmds.extend([
                    ReduceGrads(),
                    OptimizerStep(),
                ])
            yield cmds

    def num_pipe_buffers(self):
        return 1
```

**这个示例极有价值**——**它说明了调度器的完整契约**：

1. **`steps()` 是一个生成器**，**每次 yield 一个「命令列表」**；
2. **每个命令列表对应一个微批的处理**；
3. **`num_pipe_buffers()` 返回流水线缓冲区数**（**决定能同时在飞几个微批**）。

**「`DataParallelSchedule` 就是「数据并行 + 梯度累积」的实现」**——**注意它的 `num_pipe_buffers` 是 1**，**因为它不是真流水**。

**五种调度实现**：

- **`TrainSchedule`**：**训练用（混合并行）**。**docstring 说「流水并行通过梯度累积提取出来，因此收敛性与相同 batch size 的数据并行方法一致」**——**这是一个重要的语义保证**；
- **`InferenceSchedule`**：**推理用**；
- **`DataParallelSchedule`**：**纯数据并行 + 梯度累积**；
- **`DualPipeVSchedule`**：**双向流水（DualPipe-V）**；
- **`PipeSchedule`**：基类。

## 关键取舍

**源码事实：** `deepspeed/runtime/pipe/schedule.py`（645 行）定义 `class PipeInstruction`（`__init__` 存 `self.name = self.__class__.__name__` 与 `self.kwargs = kwargs`，逐项 `setattr(self, key, val)`；`__repr__` 用 `call_to_str`）、`class OptimizerStep(PipeInstruction)`（docstring「Performs one step with the optimizer and zeros gradients」「Should be issued after ReduceGrads and ReduceTiedGrads」「Can be a synchronization point among data-parallel ranks」）、`class ReduceGrads`、`class ReduceTiedGrads`（warning 写明参与 stage 在切分前未知、最坏情况含全部 stage、须小心调度以免死锁）、`class BufferOpInstruction`、`class PipeSchedule(ABC)`（docstring 写「Schedules are generators that yield sequences of PipeInstruction」「Each yielded step is atomic in the sense that a barrier synchronization can be placed between successive steps without deadlock.」并附 `DataParallelSchedule` 示例）、`class TrainSchedule(PipeSchedule)`（docstring「Pipeline parallelism is extracted through gradient accumulation and thus convergence follows that of a data parallel approach with the same batch size.」）、`class InferenceSchedule`、`class DataParallelSchedule`、`class DualPipeVSchedule`。

**架构推论：** 「调度 = 生成器产出指令序列」是**「用数据流代替控制流」**的典范。**它把「什么时候做什么」变成了一张可打印、可存档、可重放的指令表**。**这与主核的「查询计划 = 一棵算子树」是同一思想**——**「把执行决策变成数据结构」**。

**架构推论：** 「每一步是原子的，步间可插屏障」是**「给并行执行建立的最小契约」**。**有了这个契约，引擎就可以自由决定在哪些步之间同步**。**这与主核的「算子之间的 latch 边界」是同一纪律**。

**架构推论：** 「同步点参与方在切分前未知」揭示了**「流水并行的死锁风险是结构性的」**。**DeepSpeed 选择「明确警告用户要小心调度」而不是「加运行时检测」**——**这是务实的取舍**，**但也意味着「某些配置组合会挂死」**。

**架构推论：** 「指令用类表示，`__repr__` 可打印成调用形式」是**「可观测性内建于数据模型」**。**打印出「这一步要执行 LoadMicroBatch(buffer_id=0), ForwardPass(buffer_id=0)」能让人一眼看出调度对不对**。

**架构推论：** 「训练调度通过梯度累积实现，收敛性与等 batch 的数据并行一致」是**「流水并行不该改变数学语义」**的保证。**这与主核的「优化器改写不该改变查询结果」是同一类语义承诺**。

**而有一处主核明显更强：「调度要能预估气泡与吞吐」。** **DeepSpeed 的调度是「生成指令」，但不告诉你「这个调度会有 30% 的气泡」**；**主核的 `EXPLAIN` 会给出行数估算与代价估算**——**「不只给计划，还要给计划的代价」**。

对 agent 工程最直接的价值有五条。其一，**「用数据流代替控制流」**：agent 的执行编排应该产出可打印的步骤表。其二，**「每一步要原子，步间可插同步」**：agent 的工具调用编排要建立这个契约。其三，**「同步点参与方要显式管理」**：agent 的多 agent 协作要防死锁。其四，**「执行决策要变成可存档的数据结构」**：agent 的轨迹要能回放。其五，**「不只给计划，还要给代价」**：agent 的调度要能预估气泡或耗时。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/pipe/schedule.py` | `PipeInstruction` | 指令基类（关键字参数转属性，可打印成调用形式） |
| `deepspeed/runtime/pipe/schedule.py` | `OptimizerStep` | 优化器步进指令（同步点） |
| `deepspeed/runtime/pipe/schedule.py` | `ReduceGrads` | stage 内数据并行梯度归约 |
| `deepspeed/runtime/pipe/schedule.py` | `ReduceTiedGrads` | 流水组内绑定权重梯度归约（死锁警告） |
| `deepspeed/runtime/pipe/schedule.py` | `PipeSchedule` | 调度基类（生成器 + 原子步契约） |
| `deepspeed/runtime/pipe/schedule.py` | `TrainSchedule` | 训练调度（混合并行） |
| `deepspeed/runtime/pipe/schedule.py` | `InferenceSchedule` | 推理调度 |
| `deepspeed/runtime/pipe/schedule.py` | `DataParallelSchedule` | 数据并行 + 梯度累积 |
| `deepspeed/runtime/pipe/schedule.py` | `DualPipeVSchedule` | 双向流水调度 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/pipe/schedule.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/pipe/schedule.py)
- [GPipe 论文（arXiv:1811.06965）](https://arxiv.org/abs/1811.06965)
- [DualPipe 论文（arXiv:2404.02258）](https://arxiv.org/abs/2404.02258)

## 与主核 / AI 的关系

DeepSpeed 的流水调度与主核（多模态数据库内核）在「**把一次复杂执行拆成一串有明确契约的原子步骤**」这个问题上同构——**主核的多模态查询执行正是这样做的**。

**「调度 = 生成器产出指令序列」在主核里有极其精确的对应：PostgreSQL 的执行计划。** **PG 的查询被规划成一棵算子树**，**每个节点是一个算子**，**执行器按某种顺序遍历这棵树**。**「把执行决策变成数据结构」是同一思想**。

**这个对照还揭示了一个更深的对应：「数据并行调度 vs 流水线调度」。** **PG 的执行有三种并行方式**：

- **「数据并行」**：**同一个查询开多个进程各算一部分，最后合并**（**对应 `DataParallelSchedule`**）；
- **「流水线」**：**算子之间用管道连接，前一个算子的输出直接喂给下一个**（**对应 `TrainSchedule`**）；
- **「共享执行」**：**多个查询共享 CPU、内存、I/O 资源**。

**而 PG 的「流水线」与 DeepSpeed 的「流水线」有一个关键差别**——**PG 的流水线是「同一时刻只有一个查询在跑，资源被瓜分」**，**DeepSpeed 的流水线是「同一个查询的多个微批在流水线上跑」**。**两者解决的是不同的问题**：**PG 解决「资源竞争」，DeepSpeed 解决「模型太大装不下」**。

**「每一步是原子的，步间可插屏障」在主核里有教科书级对应：PostgreSQL 的 latch 与 `ExecProcNode`。** **PG 的算子执行时，`ExecProcNode` 要先取 latch（`table_open` 会取 `AccessShareLock`）、用完放 latch（`ExecCloseTable`）**。**「取锁-用-放锁」是一个原子步骤，步与步之间可以安全地插入同步**——**与 DeepSpeed 的「原子步」契约完全同构**。

**「同步点参与方在切分前未知」在主核里有非常有意思的对照：PostgreSQL 的并行查询的「并行组」。** **PG 的并行查询里，`ParallelWorker` 要等 leader 分配任务、要等其他 worker 完成 Gather**——**参与方在计划生成时是确定的**（**因为表在规划时已确定**）。**而 DeepSpeed 的流水并行里，「哪些 stage 参与某个同步」取决于模型怎么切**——**「切分方案在运行时才确定」的并行更危险**。

**这个对照给主核的启示是**：**「如果切分方案是运行时确定的，那么同步点必须能被静态验证」**。**DeepSpeed 用「明确警告」而不是「静态验证」，这是一个明显的短板**。

**「`__repr__` 能把指令打印成调用形式」在主核里有精确对应：PostgreSQL 的 `EXPLAIN`。** **PG 的 `EXPLAIN` 输出的是「可读的算子树」**，**而 `EXPLAIN (VERBOSE, FORMAT_JSON)` 更是机器可读的计划**。**DeepSpeed 的指令 `__repr__` 是同一目的的轻量版**——**但它没有「代价估算」**。

**而有一处主核明显更强：「不只给计划，还要给计划的代价」。** **`EXPLAIN` 会给出「估算行数」「估算代价」「实际行数」「实际耗时」**，**而且能对比估算与实际的偏差**。**DeepSpeed 的调度器只产出「做什么」，不产出「代价多大」**。

**这对 agent 系统的启示非常直接**：**agent 的执行编排如果只有「做什么」没有「代价多大」，就无法回答「这一步慢在哪」**。**agent 要有类似 `EXPLAIN ANALYZE` 的能力**。

**「流水并行通过梯度累积实现，收敛性与等 batch 的数据并行一致」在主核里有一个精确的对应：PostgreSQL 的并行查询不改变查询结果。** **PG 的并行 Seq Scan 与串行 Seq Scan 返回同样的行（只是顺序可能不同）**——**「执行方式不该改变数学语义」是两边一致的原则**。

对 agent 工程最直接的价值有五条。其一，**「用数据流代替控制流」**：agent 的执行编排应该产出可打印的步骤表。其二，**「每一步要原子，步间可插同步」**：agent 的工具调用编排要建立这个契约。其三，**「同步点参与方要显式管理」**：agent 的多 agent 协作要防死锁。其四，**「不只给计划，还要给代价」**：agent 的调度要能预估耗时与气泡。其五，**「执行方式不该改变数学语义」**：agent 的并发执行不能改变结果。
