---
project: megatron-lm
feature: moe
title: MoE 路由与分发
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/transformer/moe/router.py
    symbols: [Router, TopKRouter, InferenceTopKRouter, _AuxLossGroupConfig]
  - path: megatron/core/transformer/moe/token_dispatcher.py
    symbols: [MoEAllGatherTokenDispatcher, MoEAlltoAllTokenDispatcher]
  - path: megatron/core/transformer/moe/moe_layer.py
    symbols: [MoELayer]
---
## 一句话职责

为每个 token 选出 K 个专家，把它送到专家所在的卡上算完，再送回原位——同时用辅助损失防止专家负载失衡。

## 机制是什么

**MoE（Mixture of Experts）要解决的核心矛盾是「参数越多越好，但计算量不能跟着涨」**。

**做法是「稀疏激活」**：**一个 MoE 层有很多专家，但每个 token 只选 K 个**（**K 通常是 2 或 8**）。**参数量涨 10 倍，计算量只涨 2 倍**。

**但稀疏激活带来两个新问题**：

1. **token 要送到专家所在的卡上**——**这需要 all-to-all 通信**；
2. **负载可能不均**——**如果所有 token 都选同一个专家，**那个专家会过载，其他专家闲置**。

**Megatron 的答案是「路由器 + 分发器 + 辅助损失」三件套**。

**第二个要点是「七步工作流」**——**`MoEAlltoAllTokenDispatcher` 的 docstring 完整列出了**：

1. **preprocess**：**算通信元数据 + 重排（permute）token**；
2. **dispatch process**：**permute**；
3. **token dispatch**：**all-to-all（专家并行组）**；
4. **dispatch postprocess**：**all-gather（TP）→ 按 chunk 排序**；
5. **combine preprocess**：**按 chunk 排序 → reduce-scatter（TP）**；
6. **token combine**：**all-to-all 回来**；
7. **combine postprocess**：**unpermute**。

**这七步是 MoE 工程的全部复杂度所在**——**「permute → 通信 → 算 → 通信 → unpermute」**，**中间穿插 TP 与 EP 两个维度的通信**。

**第三个要点是「辅助损失」**——**`_AuxLossGroupConfig`**。**它按「专家组」计算负载均衡损失，**防止路由坍缩**。

## 怎么实现的

**`Router` 是抽象基类**，**docstring 就是「Base Router class」**：

```python
class Router(ABC, MegatronModule):
    """Base Router class"""

    def __init__(self, config, pg_collection=None, is_mtp_layer=False,
                 hash_moe_layer_threshold=None) -> None:
        self.num_experts = self.config.num_moe_experts
        self.moe_aux_loss_func = None
        self.layer_number = None
        self.is_mtp_layer = is_mtp_layer
        self.hash_moe_layer_threshold = hash_moe_layer_threshold
        self.tp_group = pg_collection.tp
        self.expt_tp_group = pg_collection.expt_tp
        self.cp_group = pg_collection.cp
        self.tp_cp_group = pg_collection.tp_cp
        self.tp_dp_cp_group = pg_collection.tp_dp_cp

        # Initialize the gate weights.
        # TODO: Add support for GPU initialization, which requires updating the golden values.
        self.weight = torch.nn.Parameter(
            torch.empty((self.config.num_moe_experts, self.config.hidden_size), dtype=torch.float32)
        )
```

**四个关键设计**：

1. **`weight` 的形状是 `(num_experts, hidden_size)`**——**「每个专家一个权重向量，**与 token 做内积算得分」**；
2. **`weight` 用 fp32 而不用模型的 dtype**——**「路由要精确」，**因为路由决策错了整层都白算**；
3. **「TODO: GPU initialization requires updating golden values」**——**权重在 CPU 上初始化**，**因为 GPU 初始化的随机序列不同会让 golden test 失败**——**「可复现性压过初始化速度」**；
4. **五个不同的通信组**（`tp` / `expt_tp` / `cp` / `tp_cp` / `tp_dp_cp`）——**「MoE 的通信跨越多个并行维度」**。

**`TopKRouter` 与 `InferenceTopKRouter` 是两个实现**——**「训练版」与「推理版」分开**，**因为推理不需要辅助损失与负载均衡**。

**`_AuxLossGroupConfig` 是「辅助损失的分组配置」**——**「不是所有专家共享一个辅助损失，**而是可以分组」**。**这让「不同专家组的负载策略不同」成为可能**。

**`MoEAlltoAllTokenDispatcher` 的七步工作流**（见上）。

**注释中有一句很实用**：

```python
# DtoH copies are performed on this stream for overlapping with the main stream.
cuda_dtoh_stream = None
```

**「Device-to-Host 的拷贝在一个独立 CUDA 流上做，**与主计算流重叠」**——**「元数据要拷回 CPU 做路由决策，**但别让主计算等它」**。

**`MoEAllGatherTokenDispatcher` 是另一种分发器**——**用 all-gather 代替 all-to-all**。**取舍是**：**all-gather 实现简单但通信量大**（**每个 rank 拿到所有 token**），**all-to-all 通信量小但实现复杂**。

**这是 MoE 的一个核心架构选择**——**「专家数量少时用 all-gather，专家数量多时用 all-to-all」**。

**`MoELayer` 是「MoE 层」**——**它组合 router 与 dispatcher**。

## 关键取舍

**源码事实：** `megatron/core/transformer/moe/router.py`（1603 行）定义 `class Router(ABC, MegatronModule)`（docstring「Base Router class」，属性 `num_experts` / `moe_aux_loss_func` / `layer_number` / `is_mtp_layer` / `hash_moe_layer_threshold` / `tp_group` / `expt_tp_group` / `cp_group` / `tp_cp_group` / `tp_dp_cp_group`，门控权重 `torch.nn.Parameter(torch.empty((num_moe_experts, hidden_size), dtype=torch.float32))` 并注释「TODO: Add support for GPU initialization, which requires updating the golden values.」）、`TopKRouter` / `InferenceTopKRouter` / `_AuxLossGroupConfig`。

**源码事实：** `megatron/core/transformer/moe/token_dispatcher.py`（2563 行）定义 `class MoEAlltoAllTokenDispatcher(MoETokenDispatcher)`（docstring 的七步工作流「(1) preprocess: calculate necessary metadata for communication and permute (2) dispatch process: permute tokens (3) token dispatch: A2A(EP) (4) dispatch postprocess: AG(TP)->sort_chunk(if num_local_experts>1) (5) combine preprocess: sort_chunk->RS(TP) (6) token combine: A2A(EP) (7) combine postprocess: unpermute tokens」，注释「DtoH copies are performed on this stream for overlapping with the main stream.」）与 `MoEAllGatherTokenDispatcher`。`moe_layer.py`（1019 行）定义 `MoELayer`。

**架构推论：** 「路由权重用 fp32 且 CPU 初始化」是**「决策要准且要可复现」**。**这与 TGI 的「`StaticWarper` 用 double」是同一纪律——决策路径的精度不能省**。

**架构推论：** 「五个通信组」揭示了**「MoE 的通信是多维的」**——**TP、EP、CP、DP 全都要参与**。**这与主核的「跨分片查询要跨多个节点」是同一复杂度**。

**架构推论：** 「辅助损失分组配置」是**「全局约束要可分组」**。**一个全局的负载均衡损失会让不同专家组互相干扰**——**分组让约束局部化**。

**架构推论：** 「all-gather 与 all-to-all 两种分发器」是**「通信量与实现复杂度的取舍」**。**这与主核的「广播 join vs 重分区 join」是同一选择**——**小表广播简单，大表重分区省通信**。

**架构推论：** 「DtoH 拷贝用独立流重叠」是**「元数据搬运不能阻塞主计算」**。**这与 Megatron P2P 的「计时只包通信不包循环」是同一类细节**。

**而有一处主核明显更强：「路由决策要能被解释」。** **PG 的 `EXPLAIN` 能给出「为什么这行走这个索引」**；**Megatron 的 MoE 路由是学出来的，**「这个 token 为什么去专家 7」没有可解释的答案**。

对 agent 工程最直接的价值有五条。其一，**「决策路径的精度不能省」**：agent 的路由与选择逻辑要用高精度与确定性。其二，**「多维通信要分别建组」**：agent 的不同并行维度要用不同的通道。其三，**「全局约束要可分组」**：agent 的负载均衡策略要按组隔离。其四，**「通信量与实现复杂度的取舍」**：agent 的分发要按规模选 all-gather 还是 all-to-all。其五，**「元数据搬运不能阻塞主计算」**：agent 的控制面与数据面要分离。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/transformer/moe/router.py` | `Router` | 路由基类（fp32 门控权重、五个通信组） |
| `megatron/core/transformer/moe/router.py` | `TopKRouter` / `InferenceTopKRouter` | 训练版与推理版路由 |
| `megatron/core/transformer/moe/router.py` | `_AuxLossGroupConfig` | 辅助损失的分组配置 |
| `megatron/core/transformer/moe/token_dispatcher.py` | `MoEAlltoAllTokenDispatcher` | 七步 all-to-all 分发 |
| `megatron/core/transformer/moe/token_dispatcher.py` | `MoEAllGatherTokenDispatcher` | all-gather 分发（简单但通信量大） |
| `megatron/core/transformer/moe/token_dispatcher.py` | `cuda_dtoh_stream` | DtoH 拷贝独立流（与主计算重叠） |
| `megatron/core/transformer/moe/moe_layer.py` | `MoELayer` | 组合路由与分发 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/transformer/moe/router.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/transformer/moe/router.py)
- [Megatron-LM 源码：megatron/core/transformer/moe/token_dispatcher.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/transformer/moe/token_dispatcher.py)
- [Switch Transformer 论文（arXiv:2101.03961）](https://arxiv.org/abs/2101.03961)

## 与主核 / AI 的关系

Megatron 的 MoE 路由与主核（多模态数据库内核）在「**按请求的特征把它分给不同的处理单元，并防止热点单元过载**」这个问题上同构——**而主核的分区路由给出了一个「确定性」的对照版本**。

**「为每个 token 选 K 个专家」在主核里有极其精确的对应：PostgreSQL 的分区裁剪与 multi-column 分区。**

**PG 的分区表按分区键把行路由到不同分区**——**「按值选目标」**。**而 Megatron 的路由是「学出来的」**，**同一个 token 在不同训练轮次可能选不同专家**。

**这个差别指向主核多模态存储的一个真实设计点**：**按「模态类型」分区是确定性的**（**文本去文本表、图像去图表**）；**按「语义相似度」路由是近似的**（**这正是向量索引做的事**）。**两种路由要分开设计**。

**「all-gather 与 all-to-all 两种分发器」在主核里有精确的对应：PostgreSQL 的并行 join 策略。**

**PG 的并行 Hash Join 有两种数据分发**：

- **`broadcast`**：**把小表广播给所有 worker**——**对应 `MoEAllGatherTokenDispatcher`（简单但通信量大）**；
- **`hash` 重分区**：**按 hash 值把两边的数据分给对应 worker**——**对应 `MoEAlltoAllTokenDispatcher`（复杂但通信量小）**。

**「按数据规模选分发策略」是两边一致的判断**。

**「辅助损失防止负载失衡」在主核里有非常有意思的对照：PostgreSQL 的自动 vacuum 与 autovacuum 的 naptime。** **PG 的表如果更新频繁而死元组堆积，**autovacuum 会加大清理力度**——**「防止某个表无限膨胀」**。**这是一种「系统自动维持均衡」的机制**，**与 MoE 的辅助损失是同一意图**（**虽然一个是存储均衡、一个是计算均衡**）。

**「五个通信组」在主核里有精确对应：PG 的多层锁与读写锁。** **PG 的锁有 `relation` / `tuple` / `page` 多个层级**，**不同层级用不同的锁表**——**「不同并发维度用不同协调机制」**。

**「路由权重用 fp32」在主核里有精确对应：PG 的统计信息用 `float8` 与整数计数。** **PG 的 `pg_statistic` 里 selectivity 与 most-common value 频率用双精度存储**——**「决策依据要用高精度」**。

**而有一处主核明显更强：「路由决策要能被解释」。** **PG 的 `EXPLAIN` 会明确写出「这个查询走了哪个分区、为什么」**；**Megatron 的 MoE 路由是学出来的，**「这个 token 为什么去专家 7」没有可解释答案**。

**这对 agent 系统是关键区分**：**agent 的工具选择/模型路由如果变成「学出来的」，**就必须配套「可解释性」**——**否则「agent 为什么调了这个工具」无法回答**。

**「元数据 DtoH 用独立流」在主核里有精确对应：PostgreSQL 的异步统计收集。** **PG 的 `pgstat` 用 UDP 异步发送统计信息，**不阻塞事务处理**——**「控制面数据不能阻塞数据面」**。

对 agent 工程最直接的价值有五条。其一，**「决策路径的精度不能省」**：agent 的路由与选择逻辑要用高精度与确定性。其二，**「按规模选分发策略」**：agent 的小任务广播、大任务重分区。其三，**「防止热点过载要有显式机制」**：agent 的模型/工具路由要有负载均衡。其四，**「不同并发维度用不同协调机制」**：agent 的多维并行要分别建通道。其五，**「可解释性要配套可学习路由」**：agent 若用学习式路由，必须能回答「为什么选它」。**
