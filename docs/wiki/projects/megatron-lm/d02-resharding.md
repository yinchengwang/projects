---
project: megatron-lm
feature: resharding
title: 权重重分片
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/resharding/planner.py
    symbols: [_tp_block_layout, _plan_tp, _iter_global_transfer_ops, _build_execution_batch_ids]
  - path: megatron/core/resharding/execution.py
    symbols: [execute_reshard_plan, _execute_batch, _prepare_refit_dtypes]
  - path: megatron/core/resharding/refit.py
    symbols: [reshard_model_weights, swap_model_weights, _ParallelConfig]
---
## 一句话职责

把训练好的权重直接从「训练的并行布局」搬到「推理的并行布局」，不落磁盘、不需要中间格式。

## 机制是什么

**这是 Megatron 在 2025 年后新增的一个关键能力**——**它解决的是「训练与部署之间的并行度鸿沟」**。

**问题**：**训练时用 TP=8、PP=4、EP=8，**但**推理时用 TP=2、PP=1、EP=1**。**传统的做法是**：

1. **训练结束时保存一份 checkpoint**；
2. **用目标配置启动一个新进程**；
3. **从 checkpoint 加载**。

**这个过程要写几百 GB 的磁盘，**而且**两次启动之间模型要重新初始化**。

**重分片把这三步压缩成一步**：**训练进程还在，直接把权重通过 NCCL 发给推理进程**。**不落磁盘、不重新初始化**。

**核心难点是「切法不同的两个张量之间怎么搬」**：

- **源端**：**TP=8 时某个权重被切成 8 片**；
- **目标端**：**TP=2 时同一权重要切成 2 片**。

**8 片拼起来再切成 2 片？** **不行——**那样要先 all-gather 到每张卡，再切，太慢**。

**Megatron 的做法是「LCM 平铺」**：**取 8 与 2 的最小公倍数 8，**把目标端的每 1 片对应源端的 4 片**，**直接从那 4 张源卡各收一段**。

**这就是 `_plan_tp` 的「LCM tiling」**——**docstring 明确说了**。

**第二个要点是「传输服务抽象」**——**`execute_reshard_plan` 接受一个 `CopyService`**，**它的接口只有三个方法：`submit_send` / `submit_recv` / `run`**。**「搬运机制可插拔」**。

**第三个要点是「可以有只发不收或只收不发的 rank」**——**`src_module=None` 或 `dst_module=None`**。**这支持「训练集群与推理集群不重叠」的部署形态**。

## 怎么实现的

**`_plan_tp` 的 docstring 把算法说得很清楚**：

```python
def _plan_tp(
    param_name: str,
    src_metadata: ParameterMetadata,
    dst_metadata: ParameterMetadata,
    descriptors: list[ShardingDescriptor],
    my_global_rank: int,
) -> list[tuple[int, tuple[slice, ...], tuple[slice, ...]]]:
    """Plan TP transfers via LCM tiling, supporting both plain and block-interleaved TP.

    The block layout is derived once by ``_tp_block_layout`` — the inner
    LCM micro-tile math (``_emit_lcm_block_ops``) is identical for both cases,
    so the single-block plain-TP path is just a special case of the
    multi-block partitioned path.
    """
```

**四步算法**：

1. **只支持单个 TP 描述符**（`if len(descriptors) != 1 or descriptors[0].name != "tp": raise NotImplementedError`）——**「其他维度还没实现」**；
2. **`_tp_block_layout` 算出「块布局」**；
3. **对每个块调 `_emit_lcm_block_ops`**，**用 LCM 微平铺生成一组「源 slice → 目标 slice」的操作**；
4. **`_sort_ops_by_dst_offset`** 按目标偏移排序——**「写入顺序按目标连续」能保证接收端顺序写、缓存友好**。

**「单块 plain-TP 是多块 partitioned 的特例」**——**这是一个很好的抽象**。**用一套代码覆盖两种情形**，**减少分支**。

**`_iter_global_transfer_ops` 是「遍历全局传输操作」**——**plan 是「每个 rank 在本地算出来的」**，**但传输是全局的**。**需要一个「全局视图」来协调谁发给谁**。

**`_build_execution_batch_ids` 是「把操作分批」**——**把多个传输操作合成一个 batch**（**与梯度桶同理：减少同步次数**）。

**`execute_reshard_plan` 的 docstring 把服务契约写得很清楚**：

```python
def execute_reshard_plan(
    plan: ReshardPlan, src_module, dst_module, service: CopyService,
    group=None, transform: Optional[ReshardTransform] = None,
) -> None:
    """
    Execute a reshard plan (built locally on each rank).
    A communication service must be provided to abstract transport.
    Expected service API: submit_send(tensor, dest_rank, task_id),
    submit_recv(tensor, src_rank, task_id), run().

    Supports None for src_module and/or dst_module to allow ranks in non-collocated mode:
    - src_module=None: Rank only receives data (destination-only)
    - dst_module=None: Rank only sends data (source-only)
    - Both provided: Rank participates in both send and recv (collocated mode)
    """
```

**四个关键设计**：

1. **「plan 在每个 rank 本地算出来」**——**不需要一个中央规划器**。**每个 rank 按自己的 `my_global_rank` 算出「我该发给谁、该收谁」**；
2. **「三个方法的服务接口」**——**`submit_send` / `submit_recv` / `run`**。**把「怎么搬」从「搬什么」里抽出来**；
3. **「`src_module=None` / `dst_module=None`」**——**三种参与模式**（只收 / 只发 / 既发又收）；
4. **「`transform` 提供 `prepare_send` / `prepare_recv` / `finalize_recv`」**——**传输中可做变换**（**比如 MXFP8 格式转换**）。

**注释里有一段很实用的说明**：

```python
# Persistent buffers carry training state (e.g. MoE router expert_bias)
# and must be refit alongside parameters. Cached on each module so the
# named_modules() walk happens once per model, not per refit.
_prepare_refit_dtypes(plan, src_module, dst_module, group=group, transform=transform)
```

**「持久化 buffer 携带训练状态（如 MoE 路由器 expert_bias），**必须和参数一起 refit**」**——**「不是所有状态都在 `parameters()` 里」**。**这是一个很容易漏掉的点**。

**「缓存 `named_modules()` 的遍历结果，一次模型只走一次」**——**避免重复的树遍历开销**。

**`reshard_model_weights` 与 `swap_model_weights`** 是两个高层入口：

- **`reshard_model_weights(src_model, target_model)`**：**从源模型搬到目标模型**（**两个不同的模型对象**）；
- **`swap_model_weights`**：**交换权重**（**可能用于「训练与推理共用同一份模型对象」的场景**）。

**`_ParallelConfig` 是「并行配置」的表示**——**重分片要知道源和目标的 TP/PP/DP/EP 配置**。

## 关键取舍

**源码事实：** `megatron/core/resharding/planner.py`（1136 行）定义 `_plan_tp(param_name, src_metadata, dst_metadata, descriptors, my_global_rank)`（docstring「Plan TP transfers via LCM tiling, supporting both plain and block-interleaved TP. The block layout is derived once by _tp_block_layout — the inner LCM micro-tile math (_emit_lcm_block_ops) is identical for both cases, so the single-block plain-TP path is just a special case of the multi-block partitioned path.」）、`_tp_block_layout` / `_emit_lcm_block_ops` / `_sort_ops_by_dst_offset` / `_iter_global_transfer_ops` / `_build_execution_batch_ids`；只支持单个 TP 描述符，其他维度抛 `NotImplementedError`。

**源码事实：** `megatron/core/resharding/execution.py`（574 行）定义 `execute_reshard_plan(plan, src_module, dst_module, service: CopyService, group=None, transform=None)`（docstring「Execute a reshard plan (built locally on each rank). A communication service must be provided to abstract transport. Expected service API: submit_send(tensor, dest_rank, task_id), submit_recv(tensor, src_rank, task_id), run(). Supports None for src_module and/or dst_module to allow ranks in non-collocated mode」，注释「Persistent buffers carry training state (e.g. MoE router expert_bias) and must be refit alongside parameters. Cached on each module so the named_modules() walk happens once per model, not per refit.」）、`_execute_batch` / `_prepare_refit_dtypes` / `_get_execution_batches`。

**源码事实：** `megatron/core/resharding/refit.py`（581 行）定义 `reshard_model_weights` / `swap_model_weights` / `_ParallelConfig` / `get_or_create_service` / `clear_service_cache` / `_build_or_get_plan` / `prepare_swap_model_weights`。

**架构推论：** 「LCM 平铺而不是先拼后切」是**「直接计算源切片到目标切片的映射，避免中间的全量聚合」**。**这与主核的「流式处理而不是先物化整个结果」是同一思想**。

**架构推论：** 「plan 在每个 rank 本地算」是**「去中心化规划」**。**每个节点按自己的编号算出自己该做什么**，**不需要中央协调器**。**这与 PG 的「每个 backend 自己看 catalog 决定访问路径」是同一形态**。

**架构推论：** 「传输服务只有三个方法」是**「把机制抽象到最小」**。**`submit_send` / `submit_recv` / `run` 是任何批量异步传输的最小完备接口**。

**架构推论：** 「持久化 buffer 要和参数一起 refit」揭示了**「状态不止在参数里」**。**MoE 的 expert_bias、批归一化的 running_mean、缓存的 rope 表都在 buffer 里**。

**架构推论：** 「按目标偏移排序」是**「写入顺序要匹配目标的内存布局」**。**顺序写比随机写快**——**这与主核的「顺序扫描优于随机读」是同一硬件事实**。

**而有一处主核明显更强：「重分片要能跨版本」。** **Megatron 的重分片要求源与目标是同一版本的代码**（**因为元数据格式要一致**）；**PG 的 `pg_dump`/`pg_restore` 能跨大版本**——**因为逻辑格式是稳定的 SQL**。

对 agent 工程最直接的价值有五条。其一，**「直接计算切片映射，避免中间全量聚合」**：agent 的数据迁移要算直接映射。其二，**「去中心化规划」**：agent 的分布式任务每个节点自己算自己该做什么。其三，**「机制抽象到最小接口」**：agent 的传输层只用三个方法。其四，**「状态不止在参数里」**：agent 的快照要包含所有 buffer 状态。其五，**「写入顺序匹配目标布局」**：agent 的批量写入要按目标顺序排。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/resharding/planner.py` | `_plan_tp` | LCM 平铺生成 TP 传输操作（仅支持 TP） |
| `megatron/core/resharding/planner.py` | `_tp_block_layout` | 推导块布局（plain 与 block-interleaved 共用） |
| `megatron/core/resharding/planner.py` | `_emit_lcm_block_ops` | LCM 微平铺的数学 |
| `megatron/core/resharding/planner.py` | `_sort_ops_by_dst_offset` | 按目标偏移排序（顺序写） |
| `megatron/core/resharding/planner.py` | `_iter_global_transfer_ops` / `_build_execution_batch_ids` | 全局传输视图与分批 |
| `megatron/core/resharding/execution.py` | `execute_reshard_plan` | 本地 plan + 可插拔 CopyService |
| `megatron/core/resharding/execution.py` | `_execute_batch` / `_prepare_refit_dtypes` | 批次执行与 dtype 准备 |
| `megatron/core/resharding/refit.py` | `reshard_model_weights` / `swap_model_weights` | 高层入口 |
| `megatron/core/resharding/refit.py` | `_ParallelConfig` | 源与目标的并行配置 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/resharding/planner.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/resharding/planner.py)
- [Megatron-LM 源码：megatron/core/resharding/execution.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/resharding/execution.py)
- [Megatron 重分片文档](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/resharding/README.md)

## 与主核 / AI 的关系

Megatron 的权重重分片与主核（多模态数据库内核）在「**同一份数据在两种不同布局之间怎么高效搬运**」这个问题上同构——**而 PG 在这个领域有一个完全相同机制的名字：重分片（reshard）**。

**「LCM 平铺避免先拼后切」在主核里有极其精确的对应：PostgreSQL 的并行查询的「重分区」（repartition）。**

**PG 的并行 Hash Join 里**，**数据先按 hash 值分给各 worker**——**如果上游的分区数与下游不同，**就要「重分区」**。**PG 的做法是**：**每个上游 worker 直接按目标分区把行发给对应的下游 worker**，**不先聚合成一个完整的大表再重新分**。

**「直接算源片到目标片的映射」与 Megatron 的 LCM tiling 是同一算法思想**——**避免中间的全量物化**。

**「plan 在每个 rank 本地算」在主核里有精确对应：PostgreSQL 的分布键路由。**

**PG 的 Citus 扩展里**，**每个 coordinator 与 worker 都按同一份 shard map 独立计算「这一行该去哪个 shard」**，**没有中央调度器逐行决定**。

**Megatron 的每个 rank 按自己的 `my_global_rank` 算「我发给谁、收谁」**——**同一形态的去中心化**。

**「传输服务只有三个方法」在主核里有精确对应：PostgreSQL 的 `CopyFrom` 与 `CopyTo` 协议。** **libpq 的 COPY 协议就三个动作**：**`PQexec("COPY ... FROM STDIN")` 开始、`PQputCopyData` 传数据、`PQputCopyEnd` 结束**。**「最小完备接口」是两边一致的选择**。

**「持久化 buffer 要和参数一起 refit」在主核里有极其精确的对应：PostgreSQL 的 `pg_dump` 必须导出序列（sequence）的当前值。**

**PG 的表里不止有行数据**，**还有序列的当前值、索引的定义、触发器的状态**——**`pg_dump` 必须全部导出**，**否则恢复后「表有了但自增主键从 1 开始」**。

**Megatron 的 `expert_bias` 在 buffer 里而不在 parameters 里**，**漏掉就「模型加载了但路由行为不对」**——**这是同一类遗漏**。

**「按目标偏移排序」在主核里有精确对应：PostgreSQL 的 `COPY` 与聚集索引的插入顺序。** **PG 里「按主键顺序插入数据」比「随机顺序插入」快得多**，**因为页是顺序写的，不用频繁分裂**。

**而有一处主核明显更强：「重分片要能跨版本」。** **Megatron 的重分片要求源与目标是同一版本的代码**——**因为元数据格式与参数名要一致**；**PG 的 `pg_dump`/`pg_restore` 能跨大版本**（**因为逻辑格式是稳定的 SQL**）。

**这个差距提示了一个 agent 工程的关键点**：**agent 的状态迁移如果绑定了内部实现（对象布局、参数名），**换版本就失效**；**如果定义稳定的逻辑格式（比如 JSON + 版本号），**就能跨版本**。

**「不落磁盘」这个选择也值得辩证看**：**Megatron 的重分片走内存直传，**快但要求源与目标同时在**；**PG 的 `pg_dump` 走文件，**慢但能异步、能存档、能异地恢复**。

**agent 的状态迁移同样有两种**：**在线热迁移（快，要求两端同时在线）vs 快照迁移（慢，可存档）**——**两种都要支持**。

对 agent 工程最直接的价值有五条。其一，**「直接计算切片映射，避免中间全量聚合」**：agent 的数据迁移要算直接映射。其二，**「去中心化规划」**：agent 的分布式任务每个节点自己算自己该做什么。其三，**「机制抽象到最小接口」**：agent 的传输层只用三个方法。其四，**「状态不止在参数里」**：agent 的快照要包含所有 buffer 状态。其五，**「在线迁移与快照迁移各有场景」**：agent 的状态迁移两种都要支持。**
