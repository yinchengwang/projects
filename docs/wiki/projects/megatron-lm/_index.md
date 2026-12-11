---
project: megatron-lm
page_type: overview
display_name: Megatron-LM
repo: https://github.com/NVIDIA/Megatron-LM
license: NOASSERTION
language: Python
stars: 18454
stars_as_of: 2026-11-22
refs:
  - path: megatron/core/tensor_parallel/mappings.py
    symbols: [_reduce]
  - path: megatron/core/tensor_parallel/layers.py
    symbols: [EmbeddingWithGradAccumulationFusion]
  - path: megatron/core/tensor_parallel/generalized_tensor_parallelism.py
    symbols: [GTPChain]
  - path: megatron/core/pipeline_parallel/schedules.py
    symbols: [get_forward_backward_func]
---
## 一句话职责

NVIDIA 的大模型训练参考实现：把张量、流水、数据、上下文四个并行维度直接写进每一层，规模越大越能榨干硬件。

## 机制是什么

**DeepSpeed 是「框架」**——**它尽量不改用户的模型，用注入与包装把并行能力叠加上去**；**Megatron-LM 是「参考实现」**——**它自己定义模型结构，把并行切分直接写进每一层的定义里**。

**这是两种根深蒂固的设计哲学**：

- **DeepSpeed 赌「通用」**——任意 HuggingFace 模型都能用，代价是抽象层要覆盖所有形态；
- **Megatron 赌「极致」**——每一层的切分、每一次通信、每个融合算子都为最大规模训练手工优化过，代价是换模型架构就要改代码。

**核心概念是「四个并行维度」**：

- **张量并行（TP）**：把矩阵乘切开（`ColumnParallelLinear` / `RowParallelLinear`）；
- **流水并行（PP）**：把层切成多段（1F1B / interleaved）；
- **数据并行（DP）**：复制模型、切数据（`DistributedDataParallel` + 梯度桶）；
- **上下文并行（CP）**：把序列维度切开。

**四者组合成「4D 并行」**，`RankGenerator` 就是把全局 rank 映射到四维坐标的那个组件。

**第二个独有面是「权重重分片（resharding）」**：**在训练并行度与推理并行度之间直接搬权重，不落磁盘**——这是 2025 年后大模型部署的关键能力。

**第三个独有面是「子模块规格」**：**一层 Transformer 是「部件清单」而非写死的类**，**同一份代码能跑 dense 也能跑 MoE、能用本地算子也能用 Transformer Engine**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 并行拓扑与张量并行（2 篇）**、**B 流水并行与调度（2 篇）**、**C 数据并行与优化器（2 篇）**、**D 检查点与重分片（2 篇）**、**E Transformer 与 MoE（2 篇）**。

*这个顺序不是随意的：A 是地基，B 决定模型怎么切，C 决定数据怎么并行，D 决定状态怎么存与搬，E 是模型结构本身。*

**A 组讲「地基」。** 并行拓扑那一篇讲**`RankGenerator` 用「维度大小 + 维度顺序」两样东西完全确定 rank 排布**，*`get_ranks(token)` 用 mask 表达「取哪几个维度的组」*，*「大小为 1 的维度自动补位、大于 1 却漏写就报错」的对称处理*，*以及「专家并行与上下文并行互斥」的断言*。张量并行层那一篇讲**「切列配反向归约、切行配前向归约」的对偶**，*四个 autograd.Function 的前后向配对表*，*`ordered` 参数保证浮点归约可复现*，*以及「通信组大小为 1 时短路」*。

**B 组讲「模型怎么切」。** 流水调度那一篇讲**`get_forward_backward_func` 作为函数工厂按配置选调度**，*经典 1F1B 与虚拟流水（交织）的气泡差异*，*「流水并行天然依赖梯度累积」的数学约束*，*以及 loss 缩放按 MoE 辅助损失与 MTP 损失分别处理*。流水线点对点通信那一篇讲**九个方法覆盖「收发组合矩阵」**，*`_communicate_shapes` 用固定三维 `(3,)` 传形状*，*收发合并让等待取最大值而非求和*，*以及 OTel + NVTX 双装饰器内建观测*。

**C 组讲「数据怎么并行」。** 数据并行与梯度桶那一篇讲**「桶是内存单位、桶组是通信单位」的分离**，*按桶触发异步归约实现计算通信重叠*，*「归约范围取决于优化器分片」的复杂度*，*以及词嵌入梯度「先 all-gather 再 all-reduce」的顺序语义*。优化器那一篇讲**fp32 主权重 + fp16 工作副本的双表示**，*bf16 不需要 grad scaler 而 fp16 必须有的断言*，*溢出标记留在 GPU 张量避免同步*，*以及「三类可重分片 checkpoint 格式」与 3.1 之前格式的兼容适配*。

**D 组讲「状态怎么存与搬」。** 分布式检查点那一篇讲**`ShardedTensor` 记录「本地张量 → 全局张量」的映射**（*global_shape / global_offset / axis_fragmentations / replica_id*），*七步保存流程与「metadata.json 最后写表示完成」*，*结构校验默认开、内容校验显式开*，*以及 `ShardedTensorFactory` 延迟物化*。权重重分片那一篇讲**LCM 平铺直接算源片到目标片的映射**（*避免先拼后切*），*plan 在每个 rank 本地算的去中心化规划*，*三个方法的 `CopyService` 最小接口*，*以及「持久化 buffer（如 expert_bias）要和参数一起 refit」*。

**E 组讲「模型结构」。** Transformer 层那一篇讲**子模块规格让同一份层代码适配多种实现**，*空对象模式（`IdentityOp`）消除 if 分支*，*checkpoint key 映射放进层规格实现「重命名只改一处」*，*以及 `get_transformer_layer_offset` 处理自定义 layout / 首尾不对称 / 均分三种切分*。MoE 那一篇讲**「路由 + 分发 + 辅助损失」三件套**，*路由权重用 fp32 且 CPU 初始化以保可复现*，*七步 all-to-all 工作流*，*以及 all-gather 与 all-to-all 两种分发器的通信量取舍*。

**盘点范围**：`megatron/` 下 967 个 py 文件、约 39.6 万行（*`core/transformer/` 7.64 万、`core/inference/` 5.65 万、`bridge/models/` 3.05 万、`core/models/` 2.67 万、`core/distributed/` 2.19 万、`training/` 2.14 万、`core/ssm/` 1.97 万、`core/optimizer/` 1.35 万、`core/resharding/` 7876、`core/dist_checkpointing/` 6795*）。*`tests/` 与 `examples/` 不建页。*

## 关键取舍

**Megatron 最重要的取舍是「参考实现而非通用框架」。** *每层都手工优化到极致，*代价是「换架构要改代码」*。

**第二个取舍是「四维度正交且可组合」。** *`RankGenerator` 用一套机制覆盖所有并行组合，*代价是「rank 编排的复杂度随维度上升」*。

**第三个取舍是「显式开关优先于自适应」。** *张量并行层有 17 个构造参数，*这与 PG 的「少调参、多自适应」形成对比*——**训练的性能敏感度极高，没有自适应空间** *。

**第四个取舍是「逻辑 checkpoint 而非物理布局」。** *`ShardedTensor` 让 checkpoint 与并行度无关，*代价是「元数据更复杂」*。

**与主核（多模态数据库内核）的关系**：**两者在「逻辑视图与物理布局分离」「把小 I/O 合并成大块摊销开销」「去中心化规划」「结构校验默认做、内容校验显式开」「状态不止在参数里」五个问题上高度同构**，*但成熟度差距明显*。**PG 有 `EXPLAIN` 的代价模型与 `pg_locks` 的锁等待视图，Megatron 都没有**——**「计划要能估代价、卡住要能定位到对端」是主核值得坚持的方向**。

**与 AI 工程的关系**：**Megatron 的六个机制对 agent 系统直接有用**。*其一，**「两个正交参数表达复杂映射」**——*agent 的并发拓扑用「维度大小 + 维度顺序」*。*其二，**「决策路径的精度不能省」**——*agent 的路由与选择用高精度与确定性*。*其三，**「避免为读一个布尔值而同步」**——*agent 的状态检查要批量读*。*其四，**「快照 + 日志优于只有快照」**——*agent 要考虑加操作日志*。*其五，**「逻辑名与物理实现分离」**——*agent 的稳定标识要与实现名解耦*。*其六，**「可解释性要配套可学习路由」**——*agent 若用学习式路由，必须能回答「为什么选它」*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/parallel_state.py` | `RankGenerator` | 全局 rank → 四维坐标 |
| `megatron/core/tensor_parallel/mappings.py` | `copy_to_...` / `reduce_from_...` | 前后向通信配对 |
| `megatron/core/tensor_parallel/layers.py` | `ColumnParallelLinear` / `RowParallelLinear` | 按列/按行切分 |
| `megatron/core/pipeline_parallel/schedules.py` | `get_forward_backward_func` | 流水调度工厂 |
| `megatron/core/pipeline_parallel/p2p_communication.py` | `P2PCommunicator` | 相邻 stage 收发 |
| `megatron/core/distributed/param_and_grad_buffer.py` | `_ParamAndGradBucketGroup` | 梯度桶组 |
| `megatron/core/optimizer/distrib_optimizer.py` | `DistributedOptimizer` | 优化器状态分片 |
| `megatron/core/dist_checkpointing/mapping.py` | `ShardedTensor` | 本地到全局的映射 |
| `megatron/core/resharding/planner.py` | `_plan_tp` | LCM 平铺重分片 |
| `megatron/core/transformer/transformer_layer.py` | `TransformerLayerSubmodules` | 子模块规格 |
| `megatron/core/transformer/moe/router.py` | `Router` / `TopKRouter` | MoE 路由 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 文档](https://docs.nvidia.com/megatron-core/developer-guide/latest/)
- [Megatron-LM 论文（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053)
- [Megatron 并行训练论文（arXiv:2104.04473）](https://arxiv.org/abs/2104.04473)

## 与主核 / AI 的关系

Megatron 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，逻辑视图与物理布局分离。** Megatron 的 `ShardedTensor`（本地张量 → 全局张量的映射）与 PG 的 `pg_dump`（逻辑备份）是同一思想——**存逻辑不存物理，才能跨配置迁移**。

**其二，把小 I/O 合并成大块摊销开销。** Megatron 的梯度桶与 PG 的 WAL 组提交是同一手法——**固定开销要被多个操作平摊**。

**其三，去中心化规划。** Megatron 的每个 rank 本地算自己的 plan，PG 的每个 backend 自己看 catalog 决定访问路径——**没有中央调度器逐条决定**。

**其四，结构校验默认做、内容校验显式开。** Megatron 的 `validate_access_integrity=True` / `verify_integrity=False`，与 PG 的 MVCC 结构规则永久 enforced / `data_checksums` 可选是同一纪律。

**其五，状态不止在参数里。** Megatron 的 `expert_bias` 在 buffer 里要和参数一起 refit，PG 的 `pg_dump` 必须导出序列当前值——**漏掉非主体状态的后果都是「加载了但行为不对」**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「计划要能估代价、卡住要能定位到对端」。** **PG 的 `EXPLAIN` 给出逐项代价与行数估算，`pg_locks` + `pg_stat_activity` 能回答「谁卡住了谁」**；**Megatron 的调度只给「选了哪个」，**P2P 挂住时也不知道对端在干什么**。

**对 agent 系统的启示极其直接**：**agent 的多 agent 编排也需要「代价视图」与「锁等待视图」**——**「这一步预估多久」「谁在等谁」必须能被查询**，**而不是靠日志猜**。

**另有一处差距在「可解释性」**：**PG 的路由决策（走哪个索引、哪个分区）有 `EXPLAIN` 解释**；**Megatron 的 MoE 路由是学出来的，无法回答「这个 token 为什么去专家 7」**。**agent 若采用学习式路由，必须配套可解释性机制**。

**对 AI 工程，Megatron 的六个机制直接可用。** 其一，**「两个正交参数表达复杂映射」**：agent 的并发拓扑用「维度大小 + 维度顺序」表达。其二，**「决策路径的精度不能省」**：agent 的路由与选择用高精度与确定性。其三，**「避免为读一个布尔值而同步」**：agent 的状态检查要批量读。其四，**「快照 + 日志优于只有快照」**：agent 要考虑加操作日志。其五，**「逻辑名与物理实现分离」**：agent 的稳定标识要与实现名解耦。其六，**「可解释性要配套可学习路由」**：agent 若用学习式路由，必须能回答「为什么选它」。
