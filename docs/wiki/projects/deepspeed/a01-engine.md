---
project: deepspeed
feature: engine
title: 训练引擎
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/engine.py
    symbols: [DeepSpeedEngine, EngineTimers, _EngineBackwardGraphState, _EngineBackwardGraphTracker, _configure_tensor_parallel, _apply_autotp_partitioning]
---
## 一句话职责

把「模型 + 优化器 + 数据 + 一堆并行配置」编排成一个训练循环，并精确计量每一步的时间开销。

## 机制是什么

**`DeepSpeedEngine` 是用户唯一需要接触的类**——**它继承 `torch.nn.Module`**，**所以它能被当成模型用**。

**用户侧的接口极简**：

```python
engine = deepspeed.initialize(args=..., model=..., model_parameters=...)
loss = engine(batch["input_ids"], batch["labels"])
engine.backward(loss)
engine.step()
```

**但引擎内部承担了巨量的编排工作**：

1. **模型切分**（**张量并行 / 流水并行 / 专家并行**）；
2. **优化器包装**（**ZeRO / BF16 / offload**）；
3. **梯度归约**（**跨设备、跨 stage**）；
4. **激活值检查点**（**用时间换显存**）；
5. **数据加载与分布式采样**；
6. **检查点保存与恢复**；
7. **计时与吞吐统计**。

**第二个要点是「用户以为在写 PyTorch，系统在做别的事」**——**这是 DeepSpeed 最大的产品价值，也是它最大的复杂度来源**。

**第三个要点是「计时被做成一等公民」**——**`EngineTimers` 有七个计时器数组**，**分别测前向、反向、反向内部、反向归约、step 的「微」耗时，以及全局耗时**。

## 怎么实现的

**构造函数的参数只有 13 个**——**这很值得注意**：**用户传的是「意图」（模型、优化器、数据），不是「机制」**。

**构造函数的初始化片段信息量很大**：

```python
self.client_optimizer = optimizer
self.client_lr_scheduler = lr_scheduler
self.training_data = training_data
self.collate_fn = collate_fn
self.mpu = mpu
self.all_to_all_group = None
self.data_parallel_group = None
self.global_steps = 0
self.global_samples = 0
self.micro_steps = 0
# Unmanaged mode: backward() calls since the last step(), used to advance global_samples.
self._unmanaged_backward_count = 0
self.skipped_steps = 0
self.gradient_average = config_class.gradient_allreduce_op == GRADIENT_ALLREDUCE_OP_MEAN
self.warn_unscaled_loss = True
```

**几个值得注意的点**：

1. **「`client_optimizer` / `client_lr_scheduler`」**——**前缀 `client_` 表示「这是用户传进来的原件」**，**系统会另外造一份包装版**。**「保留原件以便对比与回退」是个好习惯**；
2. **「`global_steps` / `global_samples` / `micro_steps` 三种计数器」**——**区分了「全局步」「全局样本」「微步」**；
3. **「`_unmanaged_backward_count`」**——**「非托管模式：自上次 `step()` 以来的 `backward()` 调用次数，用来推进 `global_samples`」**——**这处理了「用户手动调 `backward()` 而不用 `engine.backward()`」的场景**；
4. **「`gradient_average = ... == GRADIENT_ALLREDUCE_OP_MEAN`」**——**「归约用求和还是求平均，是一个配置决定」**；
5. **「`warn_unscaled_loss = True`」**——**「默认提醒用户 loss 没缩放」**——**这是一个贴心的默认**。

**紧接着的一段更关键**：

```python
# Reject incompatible layouts before changing process-wide mesh or expert state.
# An explicit mpu replaces groups.mpu; a data/sequence parallel mesh does not.
requested_tp_size = self.autotp_size()
```

**「在改变进程级的 mesh 或专家状态之前，先拒绝不兼容的布局」**——**这是一个非常重要的纪律**。

**理由很清楚**：**「进程级的状态一旦被改了，就改不回来了」**。**如果先改了 mesh 再发现配置冲突，进程已经处于不一致状态**。

**「显式传入的 mpu 会替换 `groups.mpu`；数据/序列并行 mesh 不会」**——**说明「有多个来源能提供同一份拓扑信息」，**必须定义谁优先**。

**`EngineTimers` 是「计时器集合」**：

```python
class EngineTimers(object):
    r"""Wallclock timers for DeepSpeedEngine"""

    def __init__(self, enable_micro_timers, enable_global_timers):
        self.forward_timers = []
        self.backward_timers = []
        self.backward_inner_timers = []
        self.backward_reduce_timers = []
        self.step_timers = []
        self.global_timers = []
        self.micro_timers = []

        if enable_micro_timers:
            self.forward_timers += [FORWARD_MICRO_TIMER]
            self.backward_timers += [BACKWARD_MICRO_TIMER]
            self.backward_inner_timers += [BACKWARD_INNER_MICRO_TIMER]
            self.backward_reduce_timers += [BACKWARD_REDUCE_MICRO_TIMER]
            self.step_timers += [STEP_MICRO_TIMER]
            self.micro_timers += [...]
```

**七个数组，分成三类**：

- **按阶段分的**：`forward_timers` / `backward_timers` / `backward_inner_timers` / `backward_reduce_timers` / `step_timers`；
- **按范围分的**：`global_timers` / `micro_timers`。

**「`backward_inner_timers` 与 `backward_reduce_timers` 分开」尤其值得注意**——**这意味着 DeepSpeed 能区分「反向计算本身慢」与「梯度归约慢」**。

**这个区分在实践中极有价值**：**如果归约慢，说明是通信瓶颈（要调 overlap_comm、换网络）；如果计算慢，说明是算力瓶颈（要换 kernel、减精度）**。

**「微计时与全局计时分开」**——**微计时是「每个微批的耗时」，全局是「每个完整 step 的耗时」**。

**`_EngineBackwardGraphState` 与 `_EngineBackwardGraphTracker` 是两个私有类**——**它们追踪「反向传播图的状态」**，**用于「在图变化时重建某些东西」**（**比如重新计算梯度累积边界**）。

**`_configure_tensor_parallel` 与 `_apply_autotp_partitioning` 是「配置阶段的钩子」**——**引擎初始化时按配置把模型切分**。

## 关键取舍

**源码事实：** `deepspeed/runtime/engine.py`（6368 行）定义 `class EngineTimers(object)`（docstring「Wallclock timers for DeepSpeedEngine」；字段 `forward_timers` / `backward_timers` / `backward_inner_timers` / `backward_reduce_timers` / `step_timers` / `global_timers` / `micro_timers`；`enable_micro_timers` 时挂 `FORWARD_MICRO_TIMER` / `BACKWARD_MICRO_TIMER` / `BACKWARD_INNER_MICRO_TIMER` / `BACKWARD_REDUCE_MICRO_TIMER` / `STEP_MICRO_TIMER`）、`class _EngineBackwardGraphState`、`class _EngineBackwardGraphTracker`、`class DeepSpeedEngine(Module)`（docstring「DeepSpeed engine for training.」；构造参数 `args` / `model` / `optimizer` / `model_parameters` / `training_data` / `lr_scheduler` / `mpu` / `dist_init_required` / `collate_fn` / `config` / `config_class` / `mesh_device` / `dont_change_device`；初始化 `self.client_optimizer` / `self.client_lr_scheduler` / `self.global_steps` / `self.global_samples` / `self.micro_steps` / `self._unmanaged_backward_count`（注释「Unmanaged mode: backward() calls since the last step(), used to advance global_samples.」）/ `self.skipped_steps` / `self.gradient_average = config_class.gradient_allreduce_op == GRADIENT_ALLREDUCE_OP_MEAN` / `self.warn_unscaled_loss = True`；注释「Reject incompatible layouts before changing process-wide mesh or expert state. An explicit mpu replaces groups.mpu; a data/sequence parallel mesh does not.」）。

**架构推论：** 「用户传意图、系统定机制」是**「框架的核心产品决策」**。**这与 vllm 的「引擎对象 + 引擎参数」是同一形态**，**但 DeepSpeed 更激进——它连模型切分都接管了**。

**架构推论：** 「在改变进程级状态前先校验兼容性」是**「不可逆操作前必须有前置校验」**的纪律。**PG 的 `postmaster` 会先检查共享内存能否创建，再 fork backend**——**同一纪律**。

**架构推论：** 「`client_` 前缀保留用户原件」是**「系统包装用户的对象时，要保留原件」**。**这让「用户想拿回原对象」成为可能，也便于对比**。

**架构推论：** 「区分『反向计算慢』与『归约慢』」是**「诊断维度的设计」**。**这两个慢对应完全不同的优化方向**，**把它们混在一个计时里就分不清了**。

**架构推论：** 「微计时与全局计时分开」是**「不同粒度的观测要分开采集」**。**PG 有 `log_min_duration_statement`（语句级）与 `pg_stat_statements`（聚合级），也是同一分层**。

**架构推论：** 「非托管模式也要能推进全局样本计数」是**「系统要能容忍用户绕过部分接口」**。**这与 PG 允许「用 `COPY` 而不是 `INSERT` 灌数据」是同一态度**。

**而有一处主核明显更强：「引擎要能暴露内部状态给用户查」。** **PG 的 `pg_stat_activity` / `pg_stat_statements` / `pg_settings` 是一套完整的、**用户可查询的**运行时视图；**DeepSpeed 的计时器是引擎的内部字段**，**要靠 `engine.get_global_timer()` 之类的方法取**——**「内部状态」与「用户可查询的接口」之间有距离**。

对 agent 工程最直接的价值有五条。其一，**「用户传意图、系统定机制」**：agent 的接口应该接收意图而非机制细节。其二，**「不可逆操作前先校验兼容性」**：agent 的全局状态变更要前置检查。其三，**「区分『计算慢』与『通信慢』」**：agent 的耗时分析要分开这两类。其四，**「不同粒度的观测分开采集」**：agent 的单次与聚合指标要分层。其五，**「内部状态要暴露成用户可查的视图」**：agent 的运行时状态要能被外部查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine` | 训练引擎（继承 `torch.nn.Module`） |
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine.__init__` | 编排切分、优化器包装、归约组建立 |
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine._unmanaged_backward_count` | 非托管模式的 backward 计数 |
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine.gradient_average` | 归约求和还是求平均 |
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine.warn_unscaled_loss` | 默认提醒 loss 未缩放 |
| `deepspeed/runtime/engine.py` | `EngineTimers` | 七组计时器（微/全局 × 阶段） |
| `deepspeed/runtime/engine.py` | `EngineTimers.backward_inner_timers` / `backward_reduce_timers` | 区分反向计算慢与归约慢 |
| `deepspeed/runtime/engine.py` | `_EngineBackwardGraphState` / `_EngineBackwardGraphTracker` | 反向图状态追踪 |
| `deepspeed/runtime/engine.py` | `_configure_tensor_parallel` / `_apply_autotp_partitioning` | 初始化期的切分钩子 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/engine.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/engine.py)
- [DeepSpeed 文档：入门](https://www.deepspeed.ai/docs/getting-started/)
- [DeepSpeed 教程：训练加速器](https://www.deepspeed.ai/tutorials/accelerator/)

## 与主核 / AI 的关系

DeepSpeed 的训练引擎与主核（多模态数据库内核）在「**把用户的一个简单调用，扩展成一整套底层机制的编排**」这个问题上同构——**而这个对照能照出主核设计哲学的一个关键点**。

**「用户传意图、系统定机制」在主核里有极其精确的对应：PostgreSQL 的 `EXPLAIN` 与扩展查询协议。** **用户写 `SELECT * FROM t WHERE c = 1`，**但系统决定用 seq scan 还是 index scan、要不要并行、要不要 JIT**——**「用户表达意图，系统选机制」是两边一致的原则**。

**而 PG 在这一点上比 DeepSpeed 更保守**——**PG 的规划器虽然会改写计划，**但**「用不用索引」这类决策对用户是可见的**（**`EXPLAIN` 能看到**）。**DeepSpeed 的决策（怎么切分模型）是不可见的**——**用户只知道「配了 stage 3」，不知道具体怎么切的**。

**这个对照给 agent 系统的启示很直接**：**agent 的内部编排（怎么切分上下文、怎么并发调工具）应该让用户能看见**。**「不可见的机制优化」在用户出问题时是灾难**。

**「在改变进程级状态前先校验兼容性」在主核里有教科书级对应：PostgreSQL 的 `postmaster` 启动顺序。** **PG 先检查共享内存能否创建（`CreateSharedMemoryAndSemaphores`）、锁文件能否获得（`CreateLockFile`），**再 fork backend**——**「不可逆操作之前先做所有可失败的检查」**。

**「保留用户原件（`client_optimizer`）」在主核里没有直接对应**，**但主核的多模态 SDK 里有**——**「API 接受用户提供的缓冲区，但要在文档里说清『这块内存归你、我只是借用』」**。

**「区分『反向计算慢』与『归约慢』」在主核里有极其精确的对应：PostgreSQL 的 `pg_stat_activity.wait_event_type`。** **PG 把等待原因分成十几类**（**`IO` / `Lock` / `Client` / `Activity` / `LWLock` / `IPC`…**）——**「区分『等 IO』与『等锁』与『等客户端』是诊断的基础」**。

**这正好对应 DeepSpeed 的「反向计算 vs 归约」**——**「性能问题必须先分类，才能选对优化方向」**。

**「不同粒度的观测分开采集」在主核里有精确对应：`pg_stat_statements` vs `log_min_duration_statement`。** **前者是聚合统计（按查询指纹），后者是逐条日志**——**PG 同时提供两种粒度**。

**「内部状态要暴露成用户可查的视图」在主核里做得很好**——**`pg_stat_activity` / `pg_stat_statements` / `pg_settings` / `pg_locks` / `pg_stat_io`** 这一整套视图是 PG 最被称赞的设计之一。

**DeepSpeed 的计时器是引擎的内部字段**——**要靠方法取**。**这是「观测能力」与「观测接口」的区别**。

**而有一处主核明显更强：「引擎要能优雅降级而不是直接失败」。** **PG 的规划器会在索引不可用时退化成顺序扫描**（**代价体现在 `EXPLAIN` 里**）；**DeepSpeed 在配置冲突时选择「拒绝启动」**（**「Reject incompatible layouts before changing process-wide mesh」**）。

**两种策略都对，但适用场景不同**：

- **DeepSpeed 的策略适合「配置错误代价高」的场景**（**切分错了会让训练结果不对**）；
- **PG 的策略适合「性能可降但正确性不可降」的场景**。

**主核的多模态内核在「模态解析失败」时应该学 DeepSpeed（明确报错），在「索引失效」时应该学 PG（降级但不报错）**——**「正确性问题要报错，性能问题要降级」是一条清晰的分工**。

对 agent 工程最直接的价值有五条。其一，**「用户传意图、系统定机制」**：agent 的接口应接收意图而非机制细节。其二，**「内部机制要对用户可见」**：agent 的编排决策要能解释。其三，**「不可逆操作前先校验」**：agent 的全局状态变更要前置检查。其四，**「性能问题要分类诊断」**：agent 要区分「等 IO」「等锁」「等外部调用」。其五，**「正确性问题要报错，性能问题要降级」**：agent 的失败策略要分这两类。
