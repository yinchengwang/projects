---
project: megatron-lm
feature: ddp-buffer
title: 数据并行与梯度桶
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/distributed/distributed_data_parallel.py
    symbols: [DistributedDataParallel, _BucketParamReadyCallback]
  - path: megatron/core/distributed/param_and_grad_buffer.py
    symbols: [BufferType, _ParamAndGradBucket, _ParamAndGradBucketGroup, _ParamAndGradBuffer]
  - path: megatron/core/distributed/finalize_model_grads.py
    symbols: [_get_main_grad_attr, _allreduce_word_embedding_grads, _allreduce_router_grads]
---
## 一句话职责

把成千上万个参数的梯度攒进少数几个连续大缓冲，在缓冲满时立刻发起异步归约，并且在流式反向里做到「算完一个桶就通信一个桶」。

## 机制是什么

**数据并行看似简单（梯度一平均就行），但工程上有三个真实难题**：

1. **梯度太碎**——**一个 70B 模型有上千个参数张量**，**逐个 all-reduce 会让通信启动开销吃掉全部时间**；
2. **归约太晚**——**如果等整个反向算完才归约，**通信与计算完全不重叠**；
3. **特殊参数不对**——**词嵌入是「词表并行」的，**路由器的梯度要特殊处理**，**这些不能走普通 DP 归约**。

**Megatron 的三个答案是**：**桶（bucket）、按桶触发、`finalize_model_grads`**。

**「桶」的核心思想是「把多个参数拼成一块连续内存」**：

- **`_ParamAndGradBuffer` 是「一整块大缓冲」**（**参数一份、梯度一份**）；
- **`_ParamAndGradBucket` 是「大缓冲里的一个切片」**——**每个桶是一段连续区间**；
- **`_ParamAndGradBucketGroup` 是「多个桶的集合」**——**归约以组为单位**。

**为什么要有「桶」和「桶组」两级？** **因为「桶」是内存布局单位（要连续），「桶组」是通信单位（要足够大）**。**两者不必一一对应**。

**「按桶触发」是重叠的关键**：**反向过程中，**一旦某个桶里的所有参数的梯度都算完了，**立刻发起这个桶的 all-reduce**，**不等其他桶**。

**这就是「梯度桶 + 异步归约」的完整机制**——**它是 `torch.nn.parallel.DistributedDataParallel` 的核心算法，Megatron 的实现更激进（支持桶组、支持分布式优化器、支持 offload）**。

## 怎么实现的

**`BufferType` 是最简单的枚举**：

```python
class BufferType(Enum):
    """
    Enumeration for buffer type.
    """
    PARAM = 1
    GRAD = 2
```

**只有两个值**——**「参数缓冲」与「梯度缓冲」**。**同一个 `_ParamAndGradBuffer` 里两者并存，**用这个枚举区分**。

**`shard_buffer` 是「按 DP 组切分缓冲」**：

```python
def shard_buffer(buffer: torch.Tensor, data_parallel_world_size: int):
    """
    Shard buffer into data_parallel_world_size chunks of equal size.
    """
    assert buffer.numel() % data_parallel_world_size == 0
    shard_size = buffer.numel() // data_parallel_world_size
    sharded_buffer = [
        buffer[(r * shard_size) : ((r + 1) * shard_size)] for r in range(data_parallel_world_size)
    ]
    return sharded_buffer
```

**三个要点**：

1. **「`assert buffer.numel() % data_parallel_world_size == 0`」**——**「必须整除」**。**这是分布式优化器的硬约束**（**如果元素数不能被 DP 组大小整除，就没法均分**）；
2. **「用切片而不是拷贝」**——**`buffer[...]` 是视图**，**零拷贝**；
3. **「返回列表」**——**每个 rank 拿自己那一份**。

**`_ParamAndGradBucketGroup` 的 docstring 把机制说得很清楚**：

```python
class _ParamAndGradBucketGroup:
    """
    Put multiple buckets into a group so that their communications can be aggregated together.
    Provides functionality to register when params in the bucket group have grads ready to be
    synced; an asynchronous communication call is automatically launched when _all_ params in
    the bucket group have grads ready.
    """
```

**「把所有桶的梯度都就绪时，自动发起一次异步通信」**——**这正是「按桶触发」的精确描述**。

**它的构造参数揭示了「归约用哪个通信组」的复杂逻辑**：

```python
def __init__(self, buckets, ddp_config, collective_group, collective_group_size):
    ...
    # LayerWise parameter sync can use this collective group without the distributed
    # optimizer: asynchronously when overlap is enabled, or synchronously when MXFP8 reuses
    # grad_data as its BF16 all-gather transport.
    if self.ddp_config.param_sync_via_bucket_group:
        self.intra_distributed_optimizer_instance_group = collective_group
        self.intra_distributed_optimizer_instance_size = collective_group_size
        self.intra_distributed_optimizer_instance_rank = collective_group.rank()
    if not self.ddp_config.use_distributed_optimizer:
        self.data_parallel_group = collective_group
```

**「通信组取决于是否用分布式优化器」**：

- **不用分布式优化器**：**归约在整个 DP 组上做**（`self.data_parallel_group = collective_group`）；
- **用分布式优化器**：**归约在「DP × 优化器分片」的组内做**（`intra_distributed_optimizer_instance_group`）。

**这是本组最微妙的一处**——**「归约范围取决于优化器怎么分片」**。**因为分布式优化器已经把优化器状态切到了不同 rank 上，**梯度归约的粒度必须与之匹配**。

**`param_to_bucket` 与 `params` 是「双重索引」**：

```python
    self.param_to_bucket = {}
    self.params = set()
    for bucket in self.buckets:
        for param in bucket.params_list:
            self.param_to_bucket[param] = ...
            self.params.add(param)
```

**「`dict` 用于「查参数属于哪个桶」，`set` 用于「判断是不是我的参数」**——**两种查询模式，两种数据结构**。

**`DistributedDataParallel` 是「包装层」**，**`_BucketParamReadyCallback` 是「梯度就绪的回调」**——**反向算到某个参数时回调，登记「这个参数好了」**。

**`finalize_model_grads.py` 处理「特殊参数的额外归约」**：

- **`_get_main_grad_attr`**：**取 `main_grad` 属性**（**Megatron 用 `main_grad` 而不是 `.grad`，**因为要放在连续缓冲里**）；
- **`_unshard_if_dtensor` / `_reshard_if_dtensor`**：**DTensor 的展开与回缩**；
- **`_allreduce_conditional_embedding_grads`**：**条件嵌入的梯度归约**；
- **`_allreduce_word_embedding_grads`**：**词嵌入的梯度归约**——**因为词嵌入是「词表并行」的，**每个 rank 只有一部分词表**，**所以它的梯度归约要跨越 TP 组**；
- **`_allreduce_position_embedding_grads`**：**位置嵌入**；
- **`_allreduce_router_grads`**：**MoE 路由器的梯度**——**路由器的梯度有特殊语义**（**要保证各 rank 一致**）；
- **`_update_router_expert_bias`**：**更新路由器的专家偏置**——**这是「负载均衡」的实现**（**偏置项按专家负载调整**）；
- **`_full_embedding_grad` / `_copy_embedding_grad_back` / `_allreduce_embedding_grad`**：**完整嵌入梯度的三个辅助函数**；
- **`reset_model_temporary_tensors`**：**清理临时张量**。

**「词嵌入的梯度归约要特殊处理」是本组最有价值的一个细节**——**因为词嵌入是按词表切的**，**每个 rank 只见过一部分词**，**所以要先把各 rank 的梯度拼起来（all-gather），**再按 TP 组做平均**。

**这个「先拼再平均」的顺序不能错**，**否则会得到错误的结果**。

## 关键取舍

**源码事实：** `megatron/core/distributed/param_and_grad_buffer.py`（2038 行）定义 `class BufferType(Enum)`（`PARAM = 1` / `GRAD = 2`）、`shard_buffer(buffer, data_parallel_world_size)`（`assert buffer.numel() % data_parallel_world_size == 0`，返回 `buffer[(r * shard_size):((r + 1) * shard_size)]` 切片列表）、`class _ParamAndGradBucket`、`class _LayerwiseAllGatherHandle`、`class _ParamAndGradBucketGroup`（docstring「Put multiple buckets into a group so that their communications can be aggregated together. … an asynchronous communication call is automatically launched when _all_ params in the bucket group have grads ready.」）、`class _ParamAndGradBuffer`；`_ParamAndGradBucketGroup.__init__` 中 `if self.ddp_config.param_sync_via_bucket_group:` 设置 `intra_distributed_optimizer_instance_group`，`if not self.ddp_config.use_distributed_optimizer:` 设置 `self.data_parallel_group = collective_group`，并用 `param_to_bucket`（dict）与 `params`（set）双索引。

**源码事实：** `megatron/core/distributed/distributed_data_parallel.py`（862 行）定义 `class _BucketParamReadyCallback` 与 `class DistributedDataParallel`。`megatron/core/distributed/finalize_model_grads.py`（826 行）定义 `_get_main_grad_attr` / `_unshard_if_dtensor` / `_reshard_if_dtensor` / `_allreduce_conditional_embedding_grads` / `_allreduce_word_embedding_grads` / `_allreduce_position_embedding_grads` / `_allreduce_router_grads` / `_full_embedding_grad` / `_copy_embedding_grad_back` / `_allreduce_embedding_grad` / `_update_router_expert_bias` / `reset_model_temporary_tensors`。

**架构推论：** 「桶（内存单位）与桶组（通信单位）分离」是**「两个正交关注点分开建模」**。**内存要连续，通信要够大，**两者不必一致**。**这与主核的「页（存储单位）与段（分配单位）分离」是同一手法**。

**架构推论：** 「按桶触发异步归约」是**「把通信塞进反向的间隙」**。**不等整个反向结束**——**这是「计算与通信重叠」的唯一有效方式**。

**架构推论：** 「归约范围取决于优化器分片」揭示了**「并行度之间不是独立的」**。**用了分布式优化器，**DP 组就被切成更小的组**，**归约必须在这个小组内做**。**这与主核的「分区表的每个分区有自己的索引」是同一类「分片要匹配」的问题**。

**架构推论：** 「`main_grad` 而不是 `.grad`」是**「梯度要放在自己的连续缓冲里」**。**PyTorch 的 `.grad` 是每个参数独立分配，**无法保证连续**，**所以 Megatron 自己管 `main_grad`**。

**架构推论：** 「词嵌入梯度先 all-gather 再 all-reduce」是**「并行方式决定了归约顺序」**。**词表并行的梯度在各 rank 上是「不同的词」，**所以要先拼起来才能平均**。**顺序错了结果就错**。

**而有一处主核明显更强：「梯度归约的进展要可观测」。** **Megatron 有 NVTX 与 OTel 追踪**，**但没有「当前有多少桶在等、多少个已完成」的运行时视图**；**PG 有 `pg_stat_progress_*` 系列视图**（**`pg_stat_progress_vacuum` / `pg_stat_progress_create_index`**）**能看长任务的实时进度**。

对 agent 工程最直接的价值有五条。其一，**「桶与桶组分离」**：agent 的存储单位与通信单位要分开设计。其二，**「按桶触发异步归约」**：agent 的中间结果要算完一块就处理一块。其三，**「并行度之间不是独立的」**：agent 的分片策略要相互匹配。其四，**「梯度要放在自己的连续缓冲」**：agent 的大批小对象要打包成连续内存。其五，**「特殊对象的归约顺序有语义」**：agent 的分布式聚合要区分「先拼后平均」与「先平均后拼」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/distributed/param_and_grad_buffer.py` | `BufferType` | 参数缓冲 / 梯度缓冲两态 |
| `megatron/core/distributed/param_and_grad_buffer.py` | `shard_buffer` | 按 DP 组等分缓冲（断言整除，返回视图切片） |
| `megatron/core/distributed/param_and_grad_buffer.py` | `_ParamAndGradBuffer` | 一整块连续大缓冲 |
| `megatron/core/distributed/param_and_grad_buffer.py` | `_ParamAndGradBucket` | 大缓冲里的连续切片 |
| `megatron/core/distributed/param_and_grad_buffer.py` | `_ParamAndGradBucketGroup` | 通信单位（全部就绪即异步发起） |
| `megatron/core/distributed/param_and_grad_buffer.py` | `_LayerwiseAllGatherHandle` | 逐层 all-gather 句柄 |
| `megatron/core/distributed/distributed_data_parallel.py` | `DistributedDataParallel` | DDP 包装层 |
| `megatron/core/distributed/distributed_data_parallel.py` | `_BucketParamReadyCallback` | 梯度就绪回调 |
| `megatron/core/distributed/finalize_model_grads.py` | `_get_main_grad_attr` | 取连续缓冲里的梯度 |
| `megatron/core/distributed/finalize_model_grads.py` | `_allreduce_word_embedding_grads` | 词嵌入梯度（先拼再平均） |
| `megatron/core/distributed/finalize_model_grads.py` | `_allreduce_router_grads` / `_update_router_expert_bias` | MoE 路由梯度与负载均衡 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/distributed/param_and_grad_buffer.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/distributed/param_and_grad_buffer.py)
- [PyTorch DDP 梯度桶设计](https://pytorch.org/docs/stable/notes/ddp.html)
- [Megatron-LM 论文（arXiv:2104.04473）](https://arxiv.org/abs/2104.04473)

## 与主核 / AI 的关系

Megatron 的梯度桶机制与主核（多模态数据库内核）在「**把大量小对象合并成少数大块来摊销固定开销**」这个问题上同构——**而这是两边共有的最基础的工程手法之一**。

**「桶 = 把上千个参数的梯度拼成少数连续大缓冲」在主核里有极其精确的对应：PostgreSQL 的 WAL 缓冲与组提交。**

**PG 的每个事务提交都要写一条 WAL 记录**。**如果每条记录都单独 fsync，**吞吐会低到不可用**。**PG 的做法是**：

- **把 WAL 记录先塞进 `wal_buffers`（默认 16MB 的共享缓冲）**；
- **多个事务的提交记录攒在一起，**由 WAL writer 一次 fsync**；
- **`commit_delay` 与 `commit_siblings` 控制「等多久再一起刷」**。

**「把多次小 I/O 合并成一次大 I/O」与「把多个小梯度合并成一次大通信」是完全同一手法**。

**「桶与桶组分离」在主核里有精确对应：PostgreSQL 的页与段。**

**PG 的存储单位有两级**：

- **页（page）**：**8KB，是 I/O 单位**；
- **段（segment）**：**1GB，是文件切分单位**（**因为某些文件系统对单文件大小有限制**）。

**「页是读写单位、段是文件布局单位」——两个单位各自服务于不同的关注点**。**Megatron 的「桶是内存布局单位、桶组是通信单位」是同一结构**。

**「按桶触发异步归约」在主核里有教科书级对应：PostgreSQL 的 `async_append` 与预取。**

**PG 的 `Append` 节点在从多个子计划取行时，**可以「提前向所有子计划要下一行」，**而不是「用完一个再要下一个」**——**「预取」让等待重叠**。

**更直接的对照是 PG 的 `effective_io_concurrency`**：**它让 PG 同时发起多个 I/O 请求，**而不是串行等待**。

**「算完一块就通信一块」与「要一页就预取下一页」是同一思想：把等待藏进计算里。**

**「归约范围取决于优化器分片」在主核里有极其精确的对应：PostgreSQL 的分区表与 local index。**

**PG 的分区表可以有两种索引**：

- **`local index`**：**每个分区一个独立索引**——**查询要走「每个分区分别查」**；
- **`global index`**：**所有分区共享一个索引**——**但 PG 目前只支持 local**。

**「用了分布式优化器，DP 组就被切成更小的组，归约必须在这个小组内做」**——**这正是 local index 的语义：作用于「局部范围」**。

**「`main_grad` 而不是 `.grad`」在主核里有精确对应：PG 的 `shared_buffers` 与进程私有内存。**

**PG 的数据页在共享内存里（`shared_buffers`）**，**而不是各 backend 私有的 `palloc` 内存里**——**因为「共享的才能被复用与统一管理」**。

**PyTorch 的 `.grad` 是每个参数独立分配的私有内存**，**Megatron 的 `main_grad` 是统一缓冲里的切片**——**「统一管理优于各自分配」**。

**「词嵌入梯度先 all-gather 再 all-reduce」在主核里有非常有意思的对照：PostgreSQL 的 `HashAggregate` 的两阶段聚合。**

**PG 的并行聚合分两阶段**：

1. **`PartialAggregate`**：**每个 worker 本地聚合自己那部分行**；
2. **`FinalizeAggregate`**：**把各 worker 的部分结果汇总**。

**「先各自算、再汇总」与「先拼接、再平均」是同一顺序**。**而如果词嵌入的梯度「先平均再拼接」，**就会得到错误结果**（**因为各 rank 的词表不重叠，平均没有意义**）。

**这个对照给出一个清晰的原则**：**「分片维度上的聚合，必须先合并再归约；数据维度上的聚合，可以先归约再合并」**。

**而有一处主核明显更强：「长任务的进度要可观测」。** **PG 有 `pg_stat_progress_vacuum` / `pg_stat_progress_create_index` / `pg_stat_progress_analyze` / `pg_stat_progress_basebackup` 一整套进度视图**，**能看「完成了多少、还要多久」**；**Megatron 的梯度归约有 NVTX 与 OTel 追踪，**但没有「当前有多少桶在等、多少个已完成」的运行时视图**。

**这对 agent 系统的启示很具体**：**agent 的多步任务（检索、多轮工具调用、长文档处理）**也该有「进度视图」**——**「现在到第几步、还剩几步、卡在哪一步」**。

对 agent 工程最直接的价值有五条。其一，**「把小对象合并成大块摊销开销」**：agent 的多次小 I/O 要合并。其二，**「存储单位与通信单位分离」**：agent 的缓冲布局与传输单元要分开设计。其三，**「算完一块就处理一块」**：agent 的流式处理要边算边传。其四，**「分片维度先合并再归约，数据维度先归约再合并」**：agent 的分布式聚合要注意顺序。其五，**「长任务要有进度视图」**：agent 要能回答「现在到第几步」。**
