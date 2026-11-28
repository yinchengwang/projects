---
project: lmdeploy
feature: paging-scheduler
title: 分页调度器
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/paging/scheduler.py
    symbols: [Scheduler, SchedulerOutput]
---

# 分页调度器

## 一句话职责

决定「哪些序列进入这一批、它们的 KV 页怎么分配、哪些页要换入换出」，并把这一轮的分页决策与连接器快照一起交给下游。

## 机制是什么

分页调度器要同时管三样东西，而它们的时间尺度不同：

- **序列生命周期**（一个请求从进来到结束，中途还要能被暂停、被抢占）；
- **物理页分配**（每个序列的 KV 放在哪些 GPU 块上）；
- **外部存储同步**（哪些块要写出去、哪些块要读回来）。

**三者的耦合点是「所有权」。** 一个物理块在某个时刻可能同时被三个东西关注：**某个序列正在用它**、**连接器正在把它写出去**、**连接器正在把它读回来**。**如果块在异步 I/O 期间被重新分配给别人，就会读到错的数据**。

**这就是本组的核心机制：「逻辑页 ID 与物理页 ID 分离」**。

**第二个困难是「换入换出」。** KV cache 装不下所有序列时，要么把某些序列的 KV 换到 CPU 内存（swap out），要么把它们的 KV 存到外部存储（connector save）。**换出与换入都有延迟，所以要有预取机制**——**「提前把马上要用的页准备好」是分页系统的必备能力**。

**第三个困难是「紧凑状态（compact state）」。** Mamba / SSM 这类有状态模型的「状态」是固定大小的，但更新时会产生大量中间状态，**需要周期性压缩**。**「压缩状态容量」因此成为分页调度的一个独立维度**。

## 怎么实现的

**`SchedulerOutput` 揭示了「一轮调度到底要交代什么」**：

```python
@dataclass
class SchedulerOutput:
    """Paging selection and connector snapshots for one model step."""

    running: SeqList
    swap_in_map: MapType
    swap_out_map: MapType
    copy_map: MapType
    connector_token_lens: tuple[int, ...] = ()
    connector_block_ids: tuple[tuple[int, ...], ...] = ()
    connector_logical_block_ids: tuple[tuple[int, ...], ...] = ()
```

**前三张 map 是三种不同的页操作**：`swap_in_map`（换入）、`swap_out_map`（换出）、`copy_map`（复制）。**「复制」是第三种操作**——**「同一份 KV 被两个序列共享」**（前缀共享的实现）。

**三个 connector 相关字段的注释是本组最有价值的内容**：

```python
# Absolute post-forward token boundary for each request. The connector
# rounds it down to full blocks and saves only the suffix not saved before.
connector_token_lens: tuple[int, ...] = ()

# Current physical GPU block table for each request. Workers use these IDs
# to locate KV tensors, but paging may reuse them after ownership is lost.
connector_block_ids: tuple[tuple[int, ...], ...] = ()

# Logical paging IDs corresponding to connector_block_ids. Save leases pin
# these stable ownership handles until all TP ranks finish asynchronous I/O,
# preventing their physical blocks from being reassigned too early.
connector_logical_block_ids: tuple[tuple[int, ...], ...] = ()
```

**第一段讲「存多少」**：「绝对的前向后 token 边界」——**连接器会把它向下取整到整块，只存之前没存过的后缀**。**「只存增量」是存储系统的基本要求**。

**第二段讲「物理块会失效」**：

> Current physical GPU block table for each request. Workers use these IDs to locate KV tensors, **but paging may reuse them after ownership is lost**.

**「所有权丢失后物理块会被复用」**——**这是核心事实**。**worker 用物理块号定位 KV 张量，但那个块随时可能被别人接管**。

**第三段讲「逻辑 ID 是稳定的」**：

> Logical paging IDs corresponding to connector_block_ids. **Save leases pin these stable ownership handles until all TP ranks finish asynchronous I/O, preventing their physical blocks from being reassigned too early.**

**「保存租约（save lease）把稳定的逻辑句柄钉住，直到所有 TP rank 完成异步 I/O，防止它们的物理块被过早重新分配」。**

**这是整组最精巧的机制**，它包含三个要点：

- **逻辑 ID 是稳定的**——**物理块会被复用，逻辑 ID 不会**；
- **租约（lease）是一个「 pinning 」概念**——**在 I/O 期间把资源钉住不让它走**；
- **「直到所有 TP rank 完成」**——**张量并行下每个 rank 都在读这块，所以所有 rank 都要完成才能释放**。

**「逻辑 vs 物理」的分离与 sglang 的「slot vs worker」、vllm 的「content hash vs block」是同一个模式**——**「当物理资源会被复用时，必须有一个稳定的逻辑句柄」**。

**`Scheduler` 的 docstring 说明了它的职责边界**：

```python
class Scheduler:
    """Coordinate sequence lifecycle and paging-resource admission.

    Args:
        scheduler_config: Batch and eviction policy.
        cache_config: KV and state-cache configuration.
    """
```

**「协调序列生命周期与分页资源准入」**——**「准入（admission）」这个词很准**：**不是所有序列都能同时在批里，要看资源够不够**。

**构造函数里的「紧凑状态」检查暴露了一个硬约束**：

```python
compact_capacity = cache_config.compact_state_capacity
if compact_capacity is not None:
    if cache_config.use_mooncake_store or kv_connector is not None:
        if (not cache_config.use_mooncake_store
                or not callable(getattr(kv_connector, 'bind_compact_state_manager', None))):
            raise NotImplementedError('Compact scheduler requires the configured Store scheduler connector.')
    expected = SSMStateCapacity.from_cache_config(
        cache_config, compact_capacity.max_update_tokens, runtime_is_auxiliary=cache_config.enable_replayssm)
    if not cache_config.states_shapes or compact_capacity != expected:
```

**三条硬规则**：

- **「紧凑状态必须配 Mooncake store 或者带 `bind_compact_state_manager` 的连接器」**——**否则 `NotImplementedError`**；
- **「紧凑容量必须与从 cache_config 推导出的期望值完全一致」**——**期望值依赖 `max_update_tokens` 与 `enable_replayssm`**；
- **「必须声明了状态形状」**——**否则无法计算容量**。

**「启动期严格校验，运行时不做」是这一层的重要纪律**：**容量算错了会在运行时炸（状态写超界），所以必须在启动时拦住**。**「配置的一致性要在启动时验证」是所有有状态系统的通用做法**。

**「`enable_replayssm` 影响容量推导」说明「重放（replay）语义会改变资源需求」**——**SSM 模型的 replay 模式需要额外的状态副本**。

**依赖的 `_PrefillScheduler`、`_PrefillTurnPolicy`、`_TentativePrefixMatch` 说明「prefill 有专门的调度子机制」**——**prefill 与 decode 的调度策略不同（见 [b02](b02-state-manager.md) 的状态部分）**。

**`_TentativePrefixMatch` 是「试探性前缀匹配」**——**在分页环境里，前缀匹配要跨物理块，所以要「试探」**。

## 关键取舍

**源码事实：** `SchedulerOutput` 是 dataclass，字段 `running` / `swap_in_map` / `swap_out_map` / `copy_map` / `connector_token_lens` / `connector_block_ids` / `connector_logical_block_ids`；`MapType = dict[int, int]`。

**源码事实：** `connector_token_lens` 注释写「The connector rounds it down to full blocks and saves only the suffix not saved before」。

**源码事实：** `connector_block_ids` 注释写「Workers use these IDs to locate KV tensors, but paging may reuse them after ownership is lost」。

**源码事实：** `connector_logical_block_ids` 注释写「Save leases pin these stable ownership handles until all TP ranks finish asynchronous I/O, preventing their physical blocks from being reassigned too early」。

**源码事实：** `Scheduler` 的 docstring 写「Coordinate sequence lifecycle and paging-resource admission」。

**源码事实：** 构造函数中紧凑状态有三条校验：必须配 Mooncake store 或带 `bind_compact_state_manager` 的连接器（否则 `NotImplementedError`）；容量必须等于 `SSMStateCapacity.from_cache_config(...)` 的推导值；必须声明 `states_shapes`。

**架构推论：** 「逻辑 ID 与物理 ID 分离 + 租约钉住」是**「资源会被复用时的标准解法」**。**没有这层分离，异步 I/O 期间块被抢走就只能靠全局锁**——**而全局锁会毁掉并发**。**用「稳定句柄 + 租约」替代「锁」，是分布式系统里释放并发的标准手法**。

**架构推论：** 「只存增量后缀」说明**外部存储的写入必须是幂等且可续的**。**「向下取整到整块」保证存储粒度与内存粒度一致**，否则「块」这个单位在两侧就分裂了。**「存储单位必须与内存单位一致」是分页存储系统的基础约束**。

**架构推论：** 「紧凑状态必须配特定连接器」是**「某些优化路径依赖特定基础设施」**的体现。**紧凑状态要压缩、要存到外部、要能取回**，**没有对应的存储后端就实现不了**。**代价是「开启某个优化前必须满足一串前置条件」**——**但这比「默默退化成不压缩」要好**。

**架构推论：** 「启动期严格校验容量」体现**「资源类配置必须在启动时验证」**的纪律。**KV 块数、状态容量这些值算错了，运行时表现为「写到别人的槽位」这类极难查的 bug**——**启动时拦住是唯一可靠的做法**。

**架构推论：** 「copy_map 与 swap 分离」说明**「前缀共享」是独立于「换入换出」的一等操作**。**共享一份 KV 与把 KV 搬进搬出，代价与语义都不同**——**混在一起会让「共享」的实现被换页逻辑污染**。

对 agent 工程最直接的价值有五条。其一，**「逻辑 ID 与物理 ID 分离 + 租约」**：agent 的会话状态槽位同样会被复用，**异步写盘期间必须钉住**。其二，**「只存增量后缀」**：agent 的会话持久化应该只写新增部分。其三，**「资源类配置启动时校验」**：agent 的显存配额、上下文上限配错时，**必须在启动时炸而不是运行时**。其四，**「复制与搬移分离」**：agent 的会话分支（子 Agent 继承父上下文）是「复制」而非「搬移」。其五，**「准入是独立概念」**：agent 的并发会话数要与资源配额挂钩，**不是来者不拒**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/paging/scheduler.py` | `Scheduler` | 分页调度器主体 |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput` | 一轮调度的分页决策与连接器快照 |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.swap_in_map` | 换入映射 |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.swap_out_map` | 换出映射 |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.copy_map` | 前缀共享的复制映射 |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.connector_block_ids` | 物理块表（会被复用） |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.connector_logical_block_ids` | 逻辑页 ID（租约钉住） |
| `lmdeploy/pytorch/paging/scheduler.py` | `SchedulerOutput.connector_token_lens` | 需存储的 token 边界 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/paging/scheduler.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/paging/scheduler.py)
- [lmdeploy 文档：KV Cache 量化与分页](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [vLLM 的 PagedAttention 论文（arXiv:2309.01180）](https://arxiv.org/abs/2309.01180)

## 与主核 / AI 的关系

lmdeploy 的分页调度器与主核（多模态数据库内核）的 buffer pool 管理在「**物理块会被复用**」这个核心事实上完全一致，而 lmdeploy 的「逻辑 ID + 租约」是主核目前没有的机制——**这正好暴露了主核的一个潜在缺口**。

**「物理页会被复用」在两边都是事实，但主核用另一套办法解决。** 主核的 buffer pool 里，一个页帧被回收后会交给新事务使用；**旧事务如果还持有这个页帧的引用，就可能读到别人的数据**。PostgreSQL 的解法是**页帧号（buffer id）与页号（page number）分离**——**页号是逻辑的、稳定的，页帧号是物理的、会变**，**每次读页都要通过 buffer mapping 表把逻辑页号翻译成物理页帧号**。

**这与 lmdeploy 的「logical block id vs physical block id」是同一个模式**。**但 PostgreSQL 的做法更保守**：**它在读页的那一刻做翻译，翻译完就释放引用**；而 lmdeploy 的做法是**「在异步 I/O 期间把逻辑句柄钉住」**。

**为什么 lmdeploy 需要租约而 PostgreSQL 不需要？** 因为 **PostgreSQL 的 I/O 是同步的**——读页时它拿着 buffer 的 pin 计数，读完就释放，**没有「我拿着页帧但要去写盘」的窗口**。**lmdeploy 的 KV 连接器是异步的**——**块要在 I/O 期间保持归属**，**所以必须有租约**。

**结论是：「同步 I/O 不需要租约，异步 I/O 一定需要」**。**这是主核若引入异步 IO（比如后台刷盘、远程存储）时必须补上的一环**。

**「准入是独立概念」在数据库里对应「锁与快照的准入」。** PostgreSQL 的 `max_connections` 与 `max_locks_per_transaction` 都是准入限制，**超出时要么拒绝、要么排队**。lmdeploy 的「分页资源准入」是同一形态：**资源不够时不是硬塞，而是推迟**。

**「只存增量后缀」在数据库里对应 WAL 的增量写与 checkpoint 的增量刷写**。PostgreSQL 的 checkpoint 只写脏页、且只写从上次 checkpoint 以来变过的部分；lmdeploy 的连接器只存未存过的 token 后缀。**「增量存储的边界要与内存里的单位对齐」两边一致**。

**「紧凑状态」在数据库里对应「TOAST 与压缩」**。PostgreSQL 把大字段挪到 TOAST 表、必要时压缩；lmdeploy 把 SSM 的中间状态周期性压缩。**「状态有大小上限、必须压缩」的机制在两边同构**。

对 agent 工程最直接的价值有五条。其一，**「逻辑 ID 与物理 ID 分离 + 租约」**：agent 的会话状态槽位同样会被复用，异步写盘期间必须钉住。其二，**「只存增量后缀」**：agent 的会话持久化应该只写新增部分。其三，**「资源类配置启动时校验」**：agent 的显存配额、上下文上限配错时必须在启动时炸。其四，**「复制与搬移分离」**：agent 的会话分支（子 Agent 继承父上下文）是「复制」而非「搬移」。其五，**「准入是独立概念」**：agent 的并发会话数要与资源配额挂钩，不是来者不拒。
