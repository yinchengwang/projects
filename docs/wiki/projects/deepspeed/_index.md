---
project: deepspeed
page_type: overview
display_name: DeepSpeed
repo: https://github.com/deepspeedai/DeepSpeed
license: Apache-2.0
language: Python
stars: 43347
stars_as_of: 2026-11-22
refs:
  - path: deepspeed/runtime/zero/partition_parameters.py
    symbols: [DeepSpeedTensorOverride]
  - path: deepspeed/runtime/zero/partitioned_param_coordinator.py
    symbols: [ZeRoTraceMode]
  - path: deepspeed/runtime/zero/parameter_offload.py
    symbols: [ZeROOrderedDict]
  - path: deepspeed/runtime/zero/stage_1_and_2.py
    symbols: [IPGBucket]
---
## 一句话职责

让大模型训练跑得动：把优化器状态、梯度、参数按数据并行组切碎省显存，用流水并行把模型切开省单卡容量，用自动调优替用户找配置。

## 机制是什么

**前七个项目全部是「推理侧」**——vllm / sglang / lmdeploy / llama.cpp / ollama / tgi / triton-server 都在解决「怎么把模型跑起来」。

**DeepSpeed 是「训练侧」**——**它解决的是「怎么把训练跑得动」**。

**训练与推理的差别不是同一件事的两面**：

- **推理的瓶颈是访存与调度**（**decode 每步只算一个 token，权重要读一遍**）；
- **训练的瓶颈是显存与通信**（**参数、梯度、优化器状态三份都要放显存，还要跨卡归约**）。

**DeepSpeed 的全部技术都围绕「怎么省显存」**，**四个方向**：

1. **ZeRO 分片**——把优化器状态、梯度、参数按数据并行组切开，**每卡只存 1/N**；
2. **offload 与激活检查点**——把暂时用不到的东西挪到 CPU / NVMe；
3. **流水并行**——把模型层切开，不同卡算不同的层；
4. **模块注入**——不改用户模型代码，就把切分插进每一层。

**两个别处没有的机制**：

- **自动调优**——**用模型信息、系统信息与实测吞吐替用户找配置**；
- **模块注入**——**运行时替换模型里的层**，**零侵入**。

**与 sglang / vllm 的横向对照极有价值**：**sglang 用 radix tree 做前缀复用来省推理侧的 KV 显存，DeepSpeed 用分片 + offload 来省训练侧的显存**——**两者都在解决「装不下」，但一个在推理侧、一个在训练侧**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 引擎与配置（2 篇）**、**B ZeRO 分片与显存优化（2 篇）**、**C 通信与拓扑（2 篇）**、**D 流水并行与调度（2 篇）**、**E 注入、检查点与自动调优（2 篇）**。

*这个顺序不是随意的：A 决定「怎么配置与编排」，B 决定「怎么省显存」，C 决定「怎么通信」，D 决定「怎么切模型」，E 是「怎么做到零侵入与自动化」。*

**A 组讲「入口」。** 训练引擎那一篇讲**`DeepSpeedEngine` 继承 `torch.nn.Module`**（**所以用户当模型用它**），*40+ 个内部机制被藏在三个方法后面*，*`EngineTimers` 的七组计时器把「反向计算慢」与「归约慢」分开*，*以及「在改变进程级 mesh 之前先拒绝不兼容的布局」这条纪律*。配置体系那一篇讲**`DeepSpeedConfig` 的分块结构 = 子系统结构**，*`DtypeEnum` 用一个枚举成员支持多个别名*，*`ZeroStageEnum` 的成员名直接写「切什么」而非「第几阶段」*，*以及 `_REMOVED_TOP_LEVEL_CONFIG_KEYS` 这个「已移除特性要明确报错并给出替代方案与工单号」的典范*。

**B 组讲「省显存」。** ZeRO 一二阶段那一篇讲**显存账本**（*参数 2 字节 + 梯度 2 字节 + Adam 状态 8 字节 = 12 字节 × P*），*Stage 1/2/3 的递进关系*，*`reduce_scatter` 代替 `all_reduce` 省一半通信*，*`IPGBucket` 的 `ready_events` / `reuse_events` 处理 torch.compile 引入的多流*，*以及「不算范数就不能裁剪」这类配置依赖的显式校验*。ZeRO 三阶段那一篇讲**「聚合-使用-释放」三步循环**（*参数也按需存在*），*`param_persistence_threshold` 让小参数不切分*，*`narrow` 视图拷贝避免复制*，*`PartitionedParamStatus` 显式建模参数驻留状态*，*以及 NVMe swapper 与碎片整理*。

**C 组讲「通信」。** 通信抽象那一篇讲**30 个原语的统一封装**，*每个可能不支持的原语配一个 `has_*` 探测*，*`timed_op` 装饰器缓存签名以避免热路径反射*，*`batch_isend_irecv` 合并点对点*，*`monitored_barrier` 能查出「谁没到」*。MoE 那一篇讲**「路由-分发-聚合」三步**，*`GroupedExperts` 把 token 数相同的专家合并成一批做 GEMM*，*`_ZeroEmptyExpertGrad` 让空专家也参与归约以保证结构对称*，*以及 `routing_replay` 保证训推一致*。

**D 组讲「切模型」。** 流水调度那一篇讲**调度 = 生成器产出指令序列**，*`PipeInstruction` 把关键字参数转成属性、`__repr__` 可打印成调用形式*，*「每一步是原子的，步间可插屏障」这条核心契约*，*GPipe / 1F1B / DualPipe 的气泡差异*，*以及「同步点参与方在切分前未知」的死锁警告*。流水引擎那一篇讲**「指令类型 → 执行函数」的映射表**（*策略与机制解耦*），*`MethodType` 绑定 + `**cmd.kwargs` 调用*，*未知指令立刻报错*，*流水线缓冲区必须克隆*，*以及 `PartitionedTensor.from_meta` 重建完整输入*。

**E 组讲「零侵入与自动化」。** 模块注入那一篇讲**运行时替换模型层**（*`replace_transformer_layer` / `revert_transformer_layer`*），*「策略（Policy）」把模型架构差异抽出来*，*`AutoTPConfig` 让切分变成配置*,*替换与权重加载必须原子*，*以及配置冲突时明确 `NotImplementedError` 而非静默错误*。自动调优那一篇讲**「模型信息 + 系统信息 + 启发式」三条腿**，*理论上限公式 `calculated_max_micro_batch_size = (memory_per_gpu - instantiation_memory) // activation...`*，*「二分查找直到找到那个会 OOM 的最小 micro-batch」*，*候选列表按可行性剪枝*，*以及「调优配置与训练配置分离」*。

**盘点范围**：`deepspeed/` 下 803 个 py 文件、约 16.1 万行（*`runtime/zero/` 1.51 万、`runtime/` 1.42 万、`inference/v2/` 1.36 万、`module_inject/` 1.18 万、`checkpoint/` 8313、`utils/` 5392、`ops/transformer/` 5108、`sequence/` 5046、`moe/` 4066、`compile/` 4061、`runtime/pipe/` 3662*）。*`csrc/`（CUDA 源码）与 `tests/` 不建页。*

## 关键取舍

**DeepSpeed 最重要的取舍是「不改用户代码」。** *`module_inject` 让任意 HuggingFace 模型获得张量并行能力，*代价是「运行时替换比改代码更难调试」*。

**第二个取舍是「用分片换复杂度」。** *ZeRO Stage 3 把参数也切碎，显存降到 1/N，*代价是「聚合-释放的调度、碎片整理、NVMe swapper 全都要自己实现」*。

**第三个取舍是「配置驱动而非代码驱动」。** *`AutoTPConfig` 与 `AutoTPPresets` 让切分规则变成声明，*代价是「配置的表达能力有上限」*。

**第四个取舍是「自动调优要实测」。** *二分找 OOM 边界 + 逐个候选跑吞吐，*代价是「调优本身要花几小时」*。

**与主核（多模态数据库内核）的关系**：**两者在「显存账本」「切分粒度与操作开销的匹配」「分布式执行的结构对称性」「配置错误要明确报错而不是静默忽略」「跨边界约定的单一权威」五个问题上同构**，*但成熟度差距明显*。**PG 的 `pg_settings.source` 能回答「这个值来自哪一层」，DeepSpeed 的配置来源要靠 `write_config` 反推；**PG 的 `pg_stat_activity.wait_event_type` 把等待原因分十几类，DeepSpeed 的计时器只分「反向计算 vs 归约」**。

**与 AI 工程的关系**：**DeepSpeed 的六个机制对 agent 系统直接有用**。*其一，**「先算清显存账本再谈优化」**——*agent 的长上下文、工具结果缓存、向量索引合起来的占用也要算账*。*其二，**「账本要有实测工具」**——*agent 要能实时看到各类缓存占了多少显存*。*其三，**「小到不值得处理的，就直接处理」**——*agent 切分上下文时要考虑切换成本*。*其四，**「分布式执行的结构必须对称」**——*agent 的多副本不能因空任务提前退出*。*其五，**「决策路径必须可复现，性能路径可以变」**——*agent 的工具选择要稳定，但执行顺序可以优化*。*其六，**「搜索结果要能解释」**——*agent 的自动选型要给出理由与瓶颈判断*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/engine.py` | `DeepSpeedEngine` | 训练引擎 |
| `deepspeed/runtime/engine.py` | `EngineTimers` | 七组计时器 |
| `deepspeed/runtime/config.py` | `DeepSpeedConfig` | 总配置对象 |
| `deepspeed/runtime/config.py` | `_REMOVED_TOP_LEVEL_CONFIG_KEYS` | 已移除特性清单 |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `DeepSpeedZeroOptimizer` | ZeRO 一二阶段 |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `IPGBucket` | 通信桶 |
| `deepspeed/runtime/zero/stage3.py` | `DeepSpeedZeroOptimizer_Stage3` | ZeRO 三阶段 |
| `deepspeed/runtime/zero/config.py` | `ZeroStageEnum` | ZeRO 阶段枚举 |
| `deepspeed/comm/comm.py` | `timed_op` / `ProcessGroup` | 通信计时与组抽象 |
| `deepspeed/moe/sharded_moe.py` | `MOELayer` / `TopKGate` | MoE 层与路由 |
| `deepspeed/runtime/pipe/schedule.py` | `PipeSchedule` / `PipeInstruction` | 流水调度与指令 |
| `deepspeed/runtime/pipe/engine.py` | `PipelineEngine` | 流水引擎 |
| `deepspeed/module_inject/auto_tp.py` | `AutoTP` | 自动张量并行注入 |
| `deepspeed/autotuning/autotuner.py` | `Autotuner` | 自动调优器 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 文档](https://www.deepspeed.ai/docs/)
- [ZeRO 论文（arXiv:1910.02054）](https://arxiv.org/abs/1910.02054)
- [DeepSpeed 教程：内存估算](https://www.deepspeed.ai/tutorials/zero/)

## 与主核 / AI 的关系

DeepSpeed 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，显存账本。** DeepSpeed 的「参数 + 梯度 + 优化器状态」与 PG 的「堆页 + 索引页 + TOAST + 空闲空间」是同一种算法——**先算账，才能决定怎么切**。**DeepSpeed 的账本是公式，PG 的账本有 `pg_database_size` 与 `pg_buffercache` 两个视图可以实时查**——**「理论账本 vs 实测账本」的差距在这里**。

**其二，切分粒度与操作开销的匹配。** `param_persistence_threshold` 让小参数不切分，与 PG 的 `TOAST_TUPLE_THRESHOLD` 让小值直接内联是同一判断——**「小到不值得处理的，就直接处理」**。

**其三，分布式执行的结构对称性。** `_ZeroEmptyExpertGrad` 让空专家也参与归约，与 PG 的并行扫描里「分到 0 行的 worker 仍要参与 Gather」是同一纪律——**「结构不对称就会死锁」**。

**其四，配置错误要明确报错而不是静默忽略。** `_REMOVED_TOP_LEVEL_CONFIG_KEYS` 与 PG 的废弃参数警告是同一意图，**但 DeepSpeed 更完整——它给出替代方案与工单号**，**而 PG 只说「参数不存在」**。

**其五，跨边界约定的单一权威。** DeepSpeed 的「按列切 / 按行切」在 TGI 与 vllm 里也各有一套实现；**主核的多模态内核若要支持跨设备存储，也需要一处定义**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「观测的粒度与可解释性」。** **PG 的 `pg_stat_activity.wait_event_type` 把等待原因分成十几类**（IO / Lock / Client / Activity / LWLock / IPC…），**`pg_stat_statements` 给出按查询指纹聚合的耗时画像**；**DeepSpeed 的计时器只分「反向计算」与「归约」两类，**且**不是用户可查询的视图**。

**这对 agent 系统的启示直接而具体**：**agent 的多 agent 编排也是一条流水线**（规划 → 执行 → 校验 → 汇总），**但「这一步在等谁、等多久」通常不可见**。**PG 的等待事件分类是现成的答案模板**。

**另有一处差距在「优化是持续的还是一次性的」**：**PG 的 `auto_explain` 与 `pg_stat_statements` 让优化持续进行**，**DeepSpeed 的自动调优是一次性的**（跑完写一个配置文件）。**这提示了 agent 的一个机会**——**agent 的运行数据若被持续积累，就能支撑持续的自动优化**。

**对 AI 工程，DeepSpeed 的六个机制直接可用。** 其一，**「先算清显存账本再谈优化」**：agent 的长上下文、工具结果缓存、向量索引合起来的占用也要算账。其二，**「账本要有实测工具」**：agent 要能实时看到各类缓存占了多少显存。其三，**「小到不值得处理的，就直接处理」**：agent 切分上下文时要考虑切换成本。其四，**「分布式执行的结构必须对称」**：agent 的多副本不能因空任务提前退出。其五，**「决策路径必须可复现，性能路径可以变」**：agent 的工具选择要稳定，但执行顺序可以优化。其六，**「搜索结果要能解释」**：agent 的自动选型要给出理由与瓶颈判断。
