---
project: deepspeed
feature: zero-stage12
title: ZeRO 一二阶段
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/zero/stage_1_and_2.py
    symbols: [DeepSpeedZeroOptimizer, IPGBucket, GradPartitionBufferGroup]
---
## 一句话职责

把「优化器状态」与「梯度」按数据并行组切开，每个 GPU 只存 1/N，从而把显存占用从 O(P) 降到 O(P/N)。

## 机制是什么

**这是整批项目里最值得单独理解的一个机制**——**因为它揭示了「训练为什么会爆显存」的根本原因**。

**传统数据并行的显存账本**：**每个 GPU 都要存完整的模型副本**：

- **参数**（fp16）：2 字节 × P；
- **梯度**（fp16）：2 字节 × P；
- **优化器状态**（Adam 的 m 与 v，fp32）：8 字节 × P。

**合计 12 字节 × P**。**模型参数 70B 时，每卡要 840GB**——**单卡放不下**。

**ZeRO 的洞察是「这些数据在每个 GPU 上都是一样的（或可以互相推导）」**：

- **优化器状态**：**每个 GPU 只更新自己那份参数，**但 Adam 的 m/v 是全局一致的**——**可以只存 1/N，step 时用 all-gather 拼回来**；
- **梯度**：**每个 GPU 只算自己那部分数据的梯度**——**可以只存 1/N，step 前 all-reduce**；
- **参数**（Stage 3 才切）：**只在用到某层时才聚合那层**。

**Stage 1 与 Stage 2 的区别**：

| | 切的 | 显存降到 |
|---|---|---|
| **Stage 1** | **优化器状态** | **12P → 12P/N + 4P**（8 字节的 m/v 被切，4 字节的 fp32 master weight 仍全量） |
| **Stage 2** | **优化器状态 + 梯度** | **12P → 4P + 4P/N**（fp32 master weight 仍全量） |
| **Stage 3** | **优化器状态 + 梯度 + 参数** | **12P → 4P/N** |

**这个递进关系是 ZeRO 论文最核心的内容**——**「切得越多，显存越省，但通信越复杂」**。

**第二个要点是「通信与计算的重叠」**——**`overlap_comm` 参数**。**分片省了显存，但 step 时要把碎片 all-gather 回来**，**这段通信如果不与计算重叠，训练会显著变慢**。

**第三个要点是「桶（bucket）」**——**不能一块一块参数地通信（太慢），要打包成大桶（`reduce_bucket_size` 默认 5 亿个元素）**。

## 怎么实现的

**`DeepSpeedZeroOptimizer` 的构造函数有 40 多个参数**——**这是本组最庞大的构造函数**。**关键参数**：

- **`reduce_bucket_size=500000000`**：**归约桶的大小（5 亿个元素）**；
- **`allgather_bucket_size=5000000000`**：**all-gather 桶（50 亿）**——**比归约桶大 10 倍**，**因为 all-gather 的数据量是 N 倍**；
- **`overlap_comm=False`**：**是否让通信与计算重叠**；
- **`contiguous_gradients=True`**：**梯度是否连续存放**（**连续才能一次通信传完**）；
- **`round_robin_gradients=False`**：**梯度是否按轮转顺序分给各 rank**（**减少通信冲突**）；
- **`partition_grads=True`**：**是否分片梯度**——**这就是 Stage 1 与 Stage 2 的开关**；
- **`communication_data_type=torch.float16`**：**通信时的数据精度**（**用 fp16 通信省带宽**）；
- **`gradient_accumulation_dtype=torch.float32`**：**梯度累积用的精度**；
- **`offload_optimizer_config`**：**优化器状态 offload 到 CPU**；
- **`use_multi_rank_bucket_allreduce=True`**：**是否用多 rank 的桶归约**（**新的通信优化**）；
- **`reduce_scatter=True`**：**用 reduce-scatter 代替 all-reduce**——**这一步直接省一半通信量**。

**「`reduce_scatter=True`」是现代 ZeRO 的关键优化**。**传统做法是 all-reduce（结果在每个 rank 都有一份），**reduce-scatter 只把各自负责的那部分结果给对应的 rank**，**通信量从 2N 降到 N**。

**`IPGBucket` 是「一个通信桶」**——**它是一个 dataclass**：

```python
class IPGBucket:
    buffer: List[torch.Tensor] = field(default_factory=list)
    params: List[torch.Tensor] = field(default_factory=list)
    grads: List[torch.Tensor] = field(default_factory=list)
    elements: int = 0
    index: int = 0
    has_moe_params: bool = False
    ready_events: dict = field(default_factory=dict)
    reuse_events: dict = field(default_factory=dict)
```

**六个字段各管一件事**：

- **`buffer` / `params` / `grads`**：**三个平行数组**——**桶里的缓冲区、参数、梯度**；
- **`elements`**：**桶内总元素数**（**用来判断桶是否装满**）；
- **`index`**：**当前处理到第几个参数**；
- **`has_moe_params`**：**桶里是否含 MoE 参数**（**MoE 的通信模式不同**）；
- **`ready_events` / `reuse_events`**：**CUDA 事件**——**分别记录「梯度算好了」与「缓冲区可以复用了」**。

**「`ready_events` 与 `reuse_events`」揭示了「通信重叠的实现细节」**：

- **`ready_events`**：**这个桶的梯度在哪个 CUDA 流上算完了**——**归约前要等它**；
- **`reuse_events`**：**这个桶的缓冲区上次用完是在哪**——**重用前要等它**。

**注释写得很清楚**：

> Streams that produced the gradients of the current bucket fill, oversized ones included. average_tensor must wait on all of them before reducing the bucket, since the copies can be produced on multiple streams (e.g. under torch.compile gradient accumulation).

**「梯度可能在多个 CUDA 流上产生（torch.compile 梯度累积时就是这样）」**——**所以归约前必须等所有相关流**。**这是一个真实的、由编译器引入的复杂性**。

**「`ready_events` 用 dict 而不是 list」**——**说明桶内的参数可能来自不同的流**，**每个流一个事件**。

**`GradPartitionBufferGroup` 是「梯度分区缓冲区组」**——**它管理多个桶的缓冲区**。

**构造函数的校验逻辑体现了「配置一致性」的纪律**：

```python
if not compute_grad_norm and clip_grad > 0.0:
    raise ValueError("zero_optimization.compute_grad_norm=false requires gradient_clipping=0")
```

**「不打算算梯度范数，就不能做梯度裁剪」**——**因为裁剪需要范数**。**这类「配置之间的隐含依赖」必须显式校验**，**否则用户会得到一个诡异的错误**。

## 关键取舍

**源码事实：** `deepspeed/runtime/zero/stage_1_and_2.py`（4273 行）定义 `class DeepSpeedZeroOptimizer(ZeROOptimizer)`，docstring 写「designed to reduce the memory footprint required for training large deep learning models. For more details please see ZeRO: Memory Optimization Towards Training A Trillion Parameter Models https://arxiv.org/abs/1910.02054」；构造参数含 `reduce_bucket_size=500000000` / `allgather_bucket_size=5000000000` / `use_multi_rank_bucket_allreduce=True` / `contiguous_gradients=True` / `round_robin_gradients=False` / `partition_grads=True` / `reduce_scatter=True` / `overlap_comm=False` / `communication_data_type=torch.float16` / `gradient_accumulation_dtype=torch.float32` / `offload_optimizer_config` / `compute_grad_norm` / `clip_grad`；校验 `if not compute_grad_norm and clip_grad > 0.0: raise ValueError("zero_optimization.compute_grad_norm=false requires gradient_clipping=0")`。

**源码事实：** `class IPGBucket` 为 dataclass，字段 `buffer` / `params` / `grads` / `elements` / `index` / `has_moe_params` / `ready_events` / `reuse_events`；注释「Streams that produced the gradients of the current bucket fill, oversized ones included. average_tensor must wait on all of them before reducing the bucket, since the copies can be produced on multiple streams (e.g. under torch.compile gradient accumulation.」。

**架构推论：** 「ZeRO 的显存账本」是**「训练显存 = 参数 + 梯度 + 优化器状态」**这条铁律的展开。**主核的多模态存储有一条同构的账本**——**「一条多模态记录的存储 = 原始数据 + 索引 + 向量 + 元数据」**——**「算清账才能做分片决策」是两边一致的起点**。

**架构推论：** 「reduce-scatter 代替 all-reduce」是**「用更省的通信原语达成同样语义」**。**这与主核的「用 `COPY ... TO PROGRAM` 代替全表导出」是同一思路**——**「原语选对了，通信量自然降」**。

**架构推论：** 「桶大小默认 5 亿元素」是**「通信粒度与开销的平衡」**。**桶太小则通信次数多、启动开销占比高；桶太大则显存峰值高、无法与计算充分重叠**。**这与主核的「页大小 8KB」的取舍是同一类**——**「块大小是两级开销的平衡点」**。

**架构推论：** 「`ready_events` / `reuse_events` 用 dict」是**「编译器引入的复杂性必须被显式建模」**。**torch.compile 让梯度在多个流上产生，**这打破了「一个桶一个流」的假设**。**「外部工具改变假设时，要更新内部数据结构」**。

**架构推论：** 「配置之间的隐含依赖要显式校验」是**「配置系统成熟度的标志」**。**「不打算算范数就不能裁剪」**这种依赖如果不管，**用户会在训练中途看到莫名行为**。

**而有一处主核明显更成熟：「显存账本要能被工具验证」。** **DeepSpeed 的账本是文档里的公式**，**而 PG 有 `pg_buffercache` 视图与 `pg_database_size`**，**能实时看到实际占用**。**「理论账本 vs 实测账本」是主核该补的能力**。

对 agent 工程最直接的价值有五条。其一，**「先算清显存账本再谈优化」**：agent 的长上下文、多工具结果都要算账。其二，**「通信粒度与开销要平衡」**：agent 的跨进程调用要选合适的批大小。其三，**「用更省的通信原语达成同样语义」**：agent 的结果聚合该用 reduce-scatter 式思路。其四，**「配置之间的隐含依赖要显式校验」**：agent 的配置校验要覆盖交叉依赖。其五，**「切分越多越省但越复杂」**：agent 的状态分片策略要考虑可运维性。
---
project: deepspeed
feature: zero-stage12
title: ZeRO 一二阶段
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/zero/stage_1_and_2.py
    symbols: [DeepSpeedZeroOptimizer, IPGBucket, GradPartitionBufferGroup]
---

# ZeRO 一二阶段
---
project: deepspeed
feature: zero-stage12
title: ZeRO 一二阶段
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/zero/stage_1_and_2.py
    symbols: [DeepSpeedZeroOptimizer, IPGBucket, GradPartitionBufferGroup]
---

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/zero/stage_1_and_2.py` | `DeepSpeedZeroOptimizer` | ZeRO 一二阶段优化器（40+ 构造参数） |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `DeepSpeedZeroOptimizer.__init__` | 分片、通信、offload 的全部开关 |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `IPGBucket` | 一个通信桶（dataclass，8 字段） |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `IPGBucket.ready_events` / `reuse_events` | 多流场景的同步事件（dict） |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `GradPartitionBufferGroup` | 梯度分区缓冲区组 |
| `deepspeed/runtime/zero/stage_1_and_2.py` | `reduce_scatter` / `overlap_comm` / `partition_grads` | 三个核心开关 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/zero/stage_1_and_2.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/zero/stage_1_and_2.py)
- [ZeRO 论文（arXiv:1910.02054）](https://arxiv.org/abs/1910.02054)
- [DeepSpeed 教程：内存估算](https://www.deepspeed.ai/tutorials/zero/)

## 与主核 / AI 的关系

DeepSpeed 的 ZeRO 一二阶段与主核（多模态数据库内核）在「**有限资源下怎么把大对象放下**」这个问题上同构——**而且这里有一个非常有意思的对照：两者选的是完全相反的哲学**。

**「显存账本」在主核里有精确对应：PostgreSQL 的表与索引的空间账本。** **一个 PG 表的总空间是「堆页 + 索引页 + TOAST + 空闲空间」**，**要算出这个账才能决定要不要分区、要不要压缩、要不要建索引**。**ZeRO 的「参数 + 梯度 + 优化器状态」是同一形态**——**「先算账，才谈优化」是两边一致的起点**。

**「Stage 1 / 2 / 3 的递进」在主核里有非常有意思的对照：PostgreSQL 的 TOAST 策略。** **PG 有四种存储策略（plain / external / extended / main）**——**本质是「按『值多大』决定『存哪儿』」的分级**：

- **小的、热的** → **直接放在行里**（不额外开销）；
- **大的、不常访问的** → **压缩后放行里**；
- **更大的** → **外置到 TOAST 表**（行里只留指针）。

**ZeRO 的三级是同一思路**——**「越大的东西越要分出去」**。

**「切得越多越省但越复杂」在主核里有精确对应：PostgreSQL 的分区表。** **分区表把一张大表切成 N 个子表**，**查询要定位到哪个分区**，**维护也更复杂**（**分区裁剪做不好就退化成全表扫**）。**ZeRO Stage 3 的「参数也要分」带来的正是这类复杂度**。

**「reduce-scatter 代替 all-reduce」在主核里有极其精确的对应：PostgreSQL 的并行 Hash Join。** **PG 的并行 Hash Join 里，每个 worker 只负责一部分行的哈希表构建**，**最后只把「自己负责的哈希桶」发给对应的 worker**——**这在原理上就是 reduce-scatter**。**「用更省的通信原语达成同样的聚合语义」在两边是同一招**。

**「桶大小是两级开销的平衡点」在主核里有教科书级对应：PostgreSQL 的页大小与 `work_mem`。** **PG 的 B-tree 页 8KB、排序算子的 `work_mem` 块大小，**都是「元数据开销 vs 有效载荷」的平衡**。

**「配置之间的隐含依赖要显式校验」在主核里有精确对应：PostgreSQL 的 GUC 之间的依赖检查。** **PG 在启动时会检查 `max_connections` 与 `superuser_reserved_connections` 的一致性**，**也会拒绝「设了 `log_statement=all` 但没开 `log_min_duration_statement`」这类组合**。**这与 DeepSpeed 的「不算范数就不能裁剪」是同一条纪律**。

**而有一处主核明显更强：「显存账本要能被工具验证」。** **DeepSpeed 的账本是文档里的公式**，**但实际占用受对齐、碎片、临时缓冲影响**，**与公式会有出入**；**而 PG 有 `pg_database_size` 与 `pg_buffercache`**，**能实时看到真实占用**。**「理论账本 vs 实测账本」——主核有这个能力，DeepSpeed 没有**。

**这对 agent 系统的启示很直接**：**agent 的长上下文（KV cache）+ 工具结果缓存 + 向量索引，**三者合起来的显存占用也该有「公式 + 实测」两套账**。**只有公式没有实测的系统，**在生产环境一定会出意外**。

**「切分策略要考虑可运维性」在主核里也有对照：PostgreSQL 的分区维护成本。** **分区的收益是查询裁剪与维护便利，**代价是「分区多了 DDL 变慢、规划时间变长」**——**PG 明确建议「分区数别超过几百」**。**DeepSpeed 的 Stage 3 在 1000 卡上会让「聚合通信」变得复杂**，**同样的权衡**。

对 agent 工程最直接的价值有五条。其一，**「先算清显存账本再谈优化」**：agent 的长上下文、多工具结果都要算账。其二，**「账本要有实测工具」**：agent 要能实时看到各类缓存占了多少显存。其三，**「通信粒度与开销要平衡」**：agent 的跨进程调用要选合适的批大小。其四，**「用更省的通信原语达成同样语义」**：agent 的结果聚合该用 reduce-scatter 式思路。其五，**「切分策略要考虑可运维性」**：agent 的状态分片要考虑可调试性。
