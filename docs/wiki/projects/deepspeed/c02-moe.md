---
project: deepspeed
feature: moe
title: MoE 专家并行
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/moe/sharded_moe.py
    symbols: [MOELayer, TopKGate, _AllToAll]
  - path: deepspeed/moe/ep_experts.py
    symbols: [GroupedExperts, ExpertActivation, _ZeroEmptyExpertGrad]
  - path: deepspeed/moe/ep_router.py
    symbols: [TokenChoiceTopKRouter]
---
## 一句话职责

把 MoE 的专家分散到多张卡上，用 all-to-all 把 token 送到对应的专家那里去。

## 机制是什么

**MoE（Mixture of Experts）的核心想法是「用更多的参数，但每个 token 只激活一小部分」**。

**标准 MoE 的一层要做三件事**：

1. **路由（router）**：**每个 token 选出 K 个最合适的专家**（**K 通常是 2 或 8**）；
2. **分发（dispatch）**：**把 token 送到它选中的专家所在的卡上**；
3. **聚合（combine）**：**把专家算完的结果送回原 token 的位置**。

**第 2、3 步是 all-to-all 通信**——**「token 散到各卡 → 算完再收回来」**。

**第二个要点是「专家并行 vs 数据并行」**：

- **数据并行**：**每个卡有完整的专家集合**，**但只处理一部分数据**；
- **专家并行**：**每个卡只有一部分专家**，**但所有卡的数据都要经过它**。

**MoE 通常两者都要**（**MoE 层用专家并行，MoE 层之间的 dense 层用数据并行**）——**这就是「MoE 的 3D 并行」**。

**第三个要点是「负载不均」**——**有的专家被选中的次数多，有的少**。**这会导致：**

- **某些卡很忙，某些卡很闲**；
- **all-to-all 的等待时间取决于最慢的那张卡**。

**DeepSpeed 的应对是「`_ZeroEmptyExpertGrad`」**——**「零个 token 的专家也要参与梯度归约」**。

## 怎么实现的

**`MOELayer` 是「MoE 层」**——**它有 `forward` 与 `backward` 两个方法**。

**`TopKGate` 是「Top-K 门控」**——**路由器**。

**`_AllToAll` 是「all-to-all 的封装」**——**它处理「token 怎么散出去、怎么收回来」**。

**`GroupedExperts` 是「分组的专家计算」**——**这是本组最值得看的一个设计**。

**「分组」的含义是：把所有专家按「收到多少 token」排序，**然后把「token 数量相同的专家合并成一组」，**用一次批量矩阵乘法算这一组**。

**这是 MoE 计算的核心优化**——**因为「token 数量不同的专家」如果一个个算，**每组的 GEMM 形状都不同，**kernel 无法复用**。

**把相同形状的合并成一批，**一次 GEMM 算完**，**这与 vllm / sglang 的「MoE 专家分组」是同一思路**。

**`ExpertActivation` 是「专家激活记录」**——**记录每个专家这一轮处理了多少 token**。**这是分组的基础数据**。

**`_ZeroEmptyExpertGrad` 是「零 token 专家的梯度处理」**：

**问题是**：**如果某个专家这一轮没收到任何 token，它就没有前向输出，也就没有梯度**。**但优化器仍然要更新它的权重**（**因为 Adam 的动量需要连续性**）。

**更麻烦的是**：**如果某些 rank 上的专家是空的而另一些不是，**梯度归约就会不对称**。

**解法是「让空专家也参与归约，梯度为零」**——**这样所有 rank 的归约结构一致，不会死锁**。

**`TokenChoiceTopKRouter` 是「Top-K token 选择路由器」**——**与 `TopKGate` 并列**，**说明 DeepSpeed 支持多种路由策略**（**「按 token 选专家」vs「按专家选 token」**）。

**`ep_experts.py` 里还有 `_DeferredWeightGradExperts` 与 `MoeDeferredDwStaging`**——**「延迟权重梯度」机制**：**权重的梯度可以延迟计算**（**因为权重梯度需要知道所有 token 的贡献**）。

**`ep_kernels.py`（470 行）、`ep_repack.py`（364 行）、`ep_tp_dispatch.py`（550 行）、`fused_expert_layout.py`（48 行）、`routing_replay.py`（162 行）**——**这些是 MoE 的专门优化模块**：

- **`ep_repack.py`**：**「重打包」**——**把专家的权重重新排布成对 GPU 友好的布局**；
- **`ep_tp_dispatch.py`**：**「张量并行分发」**——**专家内部的张量并行**；
- **`fused_expert_layout.py`**：**「融合的专家布局」**；
- **`routing_replay.py`**：**「路由重放」**——**训练时记录路由决策，推理时复用**（**保证训推一致**）。

**`routing_replay.py` 特别值得注意**——**「训练时记录路由、推理时重放」**是保证训推一致性的重要手段。**这与 llama.cpp 的「采样确定性」是同一类问题**。

## 关键取舍

**源码事实：** `deepspeed/moe/sharded_moe.py`（755 行）定义 `class _AllToAll`、`class TopKGate`、`class MOELayer`（有 `forward` / `backward` / `_set_ep_group`）；`deepspeed/moe/ep_experts.py`（979 行）定义 `class GroupedExperts`、`class ExpertActivation`、`class _ZeroEmptyExpertGrad`、`class _DeferredWeightGradExperts`、`class MoeDeferredDwStaging`；`deepspeed/moe/ep_router.py`（243 行）定义 `class TokenChoiceTopKRouter`；另有 `ep_kernels.py`（470）、`ep_repack.py`（364）、`ep_tp_dispatch.py`（550）、`fused_expert_layout.py`（48）、`routing_replay.py`（162）。

**架构推论：** 「把 token 数相同的专家合并成一组做批量 GEMM」是**「为 kernel 优化数据形状」**的典范。**这与 llama.cpp 的「把同形状的算子合并成一次 graph_compute」是同一思路**——**「kernel 要形状统一才能高效」**。

**架构推论：** 「空专家也要参与梯度归约」是**「分布式执行的结构对称性优先于数据正确性优化」**的体现。**如果某些 rank 结构不同，**死锁风险立刻出现**。**这与主核的「所有 backend 必须走相同的锁获取路径」是同一纪律**。

**架构推论：** 「路由重放保证训推一致」是**「训练时的不确定性要在推理时可控」**。**这与 sglang 的「采样器要确定性」、llama.cpp 的「分词 tiebreak」是同一类纪律**——**「同样的输入必须给出同样的输出」**。

**架构推论：** 「all-to-all 是 MoE 的通信骨架」揭示了**「MoE 的并行维度与 dense 模型不同」**。**dense 模型的数据并行是「各卡算各的」，MoE 的专家并行是「所有卡的数据都要流过每张卡」**——**通信模式完全不同**。

**而有一处主核明显更强：「负载不均要能被观测与缓解」。** **DeepSpeed 的 `ExpertActivation` 记录了激活分布**，**但主核的多模态场景若引入 MoE 式的「动态路由」，**必须能回答「哪个模态被冷落了」**——**这需要一套完整的分布观测**。

对 agent 工程最直接的价值有五条。其一，**「为 kernel 优化数据形状」**：agent 的批量工具调用要合并同形状任务。其二，**「分布式执行的结构对称性优先」**：agent 的多副本执行要保证各副本路径一致。其三，**「路由重放保证训推一致」**：agent 的决策路径要可复现。其四，**「负载不均要可观测」**：agent 的模型路由要能看出冷门路径。其五，**「并行维度的通信模式各不相同」**：agent 的不同并行策略要分别设计通信。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/moe/sharded_moe.py` | `MOELayer` | MoE 层（forward / backward / `_set_ep_group`） |
| `deepspeed/moe/sharded_moe.py` | `TopKGate` | Top-K 门控路由器 |
| `deepspeed/moe/sharded_moe.py` | `_AllToAll` | all-to-all 分发与聚合封装 |
| `deepspeed/moe/ep_experts.py` | `GroupedExperts` | 按 token 数分组的批量专家计算 |
| `deepspeed/moe/ep_experts.py` | `ExpertActivation` | 每专家的 token 激活记录 |
| `deepspeed/moe/ep_experts.py` | `_ZeroEmptyExpertGrad` | 空专家也参与梯度归约 |
| `deepspeed/moe/ep_experts.py` | `_DeferredWeightGradExperts` / `MoeDeferredDwStaging` | 延迟权重梯度 |
| `deepspeed/moe/ep_router.py` | `TokenChoiceTopKRouter` | 另一种路由策略 |
| `deepspeed/moe/ep_repack.py` | 重打包 | 权重重排成 GPU 友好布局 |
| `deepspeed/moe/routing_replay.py` | 路由重放 | 训推一致性保证 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/moe/sharded_moe.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/moe/sharded_moe.py)
- [DeepSpeed 源码：deepspeed/moe/ep_experts.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/moe/ep_experts.py)
- [MoE 论文（arXiv:1701.06538）](https://arxiv.org/abs/1701.06538)

## 与主核 / AI 的关系

DeepSpeed 的 MoE 专家并行与主核（多模态数据库内核）在「**同一批数据要按『谁最适合处理它』分流到不同的处理单元**」这个问题上同构——**而主核的多模态场景正在逼近这个形态**。

**「路由 = 按 token 选专家」在主核里有极其精确的对应：PostgreSQL 的分区路由（Partition Pruning）。** **PG 的分区表按某个键的值把行路由到不同的分区**，**每个分区独立存储**——**「按值决定去哪个处理单元」**。

**这个对照非常有意思，因为两者的「路由键」性质不同**：

- **PG 的分区键是确定的**（**`WHERE dt >= '2026-01-01'` 一定去那个分区**）；
- **MoE 的路由是学出来的**（**同一个 token 在不同训练轮次可能选不同专家**）。

**而这恰恰指向主核的一个真实设计点**：**主核的多模态存储如果按「模态类型」分区，**路由是确定的；**如果按「语义相似度」把相似的向量放在一起（这正是向量索引做的事），**路由就是「近似的」**。

**「把 token 数相同的专家合并成一组做批量 GEMM」在主核里有非常有意思的对照：PostgreSQL 的 `HashAggregate` 与 `GroupAggregate`。** **PG 在做哈希聚合时，**会先把相同 group key 的行聚到一起**——**「按 key 分组，批量处理」**。

**更贴近的对照是「多值索引的排序扫描」**——**PG 在做 `= ANY(array)` 的索引扫描时，**要把多个值排序后一次定位**（**避免重复扫描同一页**）——**「把多个相同的操作合并成一次」**。

**「空专家也要参与梯度归约」在主核里有极其精确的对应：PostgreSQL 的并行扫描中的空分片。** **PG 的并行 Seq Scan 里，**某个 worker 可能分到 0 行**——**但它仍然要参与后续的 Gather**（**否则 Gather 会等不到它**）。

**这与 DeepSpeed 的「空专家也参与归约」是同一纪律**：**「分布式执行的结构必须对称，否则会死锁」**。

**主核的多模态并行扫描在设计时必须守住这一条**——**「某个 worker 拿到 0 条记录时不能提前退出」**。

**「路由重放保证训推一致」在主核里有一个非常有趣的对照：PostgreSQL 的 `plan_cache` 与「参数化查询的计划稳定性」。** **PG 的 prepared statement 在参数变化时可能从 custom plan 变成 generic plan**——**「同样的查询，不同时候走不同计划」**。

**而路由重放是相反的追求**——**「同样的输入，必须走同样的路径」**。**这对 agent 系统是关键区分**：

- **性能路径允许变**（**PG 换计划是优化**）；
- **决策路径不能变**（**agent 的工具选择、模型路由若变了，行为就不可复现**）。

**「负载不均要可观测」在主核里有精确对应：PostgreSQL 的 `pg_stat_user_tables` 的 `n_tup_ins` 分布与索引使用统计。** **PG 能看出「这张表被大量插入但索引没被用」**——**「哪些路径热、哪些路径冷」**。

**主核的多模态场景若引入「按语义路由」，同样需要这样的分布观测**——**否则会有一批「很少被匹配的向量索引分区」长期占用空间却几乎无用**。

**而有一处主核明显更强：「路由决策本身要能被解释」。** **PG 的 `EXPLAIN` 会明确写出「Partition Scan: 分区 p_2026_01」**——**「为什么这行走这里」有答案**。**DeepSpeed 的 MoE 路由是学出来的，解释不了**——**这是学习式路由的固有代价**。

对 agent 工程最直接的价值有五条。其一，**「按值路由要区分确定与近似」**：agent 的请求路由要明确是按规则还是按相似度。其二，**「分布式执行的结构必须对称」**：agent 的多副本不能因空任务提前退出。其三，**「把相同形状的操作合并成一次」**：agent 的批量处理要按形状分组。其四，**「决策路径必须可复现，性能路径可以变」**：agent 的工具选择要稳定。其五，**「冷路径要可观测」**：agent 的资源分配要能看出哪些路径闲置。
