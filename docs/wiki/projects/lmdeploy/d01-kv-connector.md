---
project: lmdeploy
feature: kv-connector
title: KV 连接器
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/kv_connector/base.py
    symbols: [KVConnectorRole, KVConnectorStepInput, KVSaveBlockLease, KVConnectorOutput]
  - path: lmdeploy/pytorch/kv_connector/base.py
    symbols: [KVCachePool, KVLoadResult, KVConnectorMetadata]
  - path: lmdeploy/pytorch/kv_connector/factory.py
    symbols: [build_kv_connector, prepare_kv_connector_config]
---

# KV 连接器

## 一句话职责

把 KV cache 与外部存储打通：需要时把 KV 存出去，之后再取回来——**让「前缀」可以跨实例、跨时间复用**。

## 机制是什么

**KV cache 的复用有一个天然的边界：同一台机器上、同一块显存里。**

**而 agent 场景里，这个边界太窄了。** 三个具体场景：

- **同一个会话被路由到另一台机器**（负载均衡、实例漂移）——**KV 得能取回来**；
- **系统提示词在所有会话里相同**——**这份公共前缀应该存一次，所有实例共用**；
- **冷会话的 KV 长期占着显存**——**应该存到磁盘，腾出显存**。

**「KV 连接器」就是干这个的**：**它是一套「KV ↔ 外部存储」的接口。**

**核心难点是「异步 + 分布式 + 生命周期交叉」。** 想象这个场景：

1. prefill 算完，KV 块在 GPU 上；
2. 连接器要把它写到外部存储——**这是异步的，可能要几毫秒到几百毫秒**；
3. 写完之后，这个块才能被回收；
4. **但在这期间，这个块不能被分给别人**——否则会写到别人的数据。

**第 4 步就是「租约（lease）」存在的全部理由**（见 [b01](b01-paging-scheduler.md)）。

**第二个难点是「同一个请求可能有多个并发保存」。** **chunked prefill 会把一个长 prompt 切成几块，每块各自产生一次保存操作**——**所以「保存完成」不能用请求 ID 来标识，必须用操作 ID**。

**第三个难点是「加载完成用请求 ID 标识，而保存完成用操作 ID」**——**这个不对称是有原因的**：**加载时一个请求只有一个活跃的加载**（加载期间请求是暂停的），**而保存时一个请求可能有多个并发的保存**（chunked prefill）。

## 怎么实现的

**`KVConnectorRole` 枚举只有两个角色**：

```python
class KVConnectorRole(enum.Enum):
    """Process role of a KV connector instance."""

    SCHEDULER = enum.auto()
    WORKER = enum.auto()
```

**「连接器实例有两种角色：调度器侧的、worker 侧的」**。**这是分布式系统的经典分层**——**调度器负责「决定存什么取什么」，worker 负责「实际搬数据」**。**两个角色共用一套接口定义，但实例不同**。

**`KVConnectorStepInput` 是「每一步递给连接器的分页快照」**：

```python
@dataclass
class KVConnectorStepInput:
    running: list['SchedulerSequence'] = field(default_factory=list)
    connector_token_lens: tuple[int, ...] = ()
    connector_block_ids: tuple[tuple[int, ...], ...] = ()
    connector_logical_block_ids: tuple[tuple[int, ...], ...] = ()
    connector_state_ids: tuple[int, ...] = ()
    connector_snapshot_ids: tuple[int, ...] = ()
    is_decode_checkpoint: bool = False
    compact_state_references: tuple['StateReference | None', ...] = ()
```

**注释说得很精确**：

> Already copied snapshots transferred to the connector after acceptance.
> Scheduler-local producer identities. Worker metadata serializes IDs only.

**「已复制的快照在接纳后转交连接器」** 与 **「调度器本地的生产者身份；worker 元数据只序列化 ID」**。

**这两句合起来是一个重要设计：「worker 侧只传 ID，不传对象」。** **因为分布式执行器可能通过多进程 RPC 把元数据发给 worker**——**传整个对象会要求两端有相同的类定义**，**只传 ID 则只要求两端对 ID 的语义一致**。**这是「跨进程传递标识而非状态」的标准做法**。

**`KVConnectorMetadata` 是抽象基类，它的 docstring 强调了可序列化要求**：

> Implementations must remain serializable because distributed executors may send an instance to model workers through multiprocessing RPC.

**「必须可序列化」被写进了契约**——**因为它是会被 RPC 传出去的**。**这与 sglang 的 `io_struct.py` 用 msgspec 是同一个动机**。

**`KVConnectorMetadata` 的两个方法返回的是「调度器需要什么」**：

```python
def get_save_block_leases(self) -> tuple['KVSaveBlockLease', ...]:
    """Return scheduler-owned block leases required by this step."""
    return ()

def get_state_save_copies(self) -> tuple[tuple[int, int], ...]:
    """Return host (runtime, snapshot) slot pairs copied after forward."""
    return ()
```

**默认返回空**——**「不需要租约」与「不需要状态拷贝」是默认情况**。

**`KVSaveBlockLease` 是 frozen dataclass**：

```python
@dataclass(frozen=True)
class KVSaveBlockLease:
    """Logical blocks kept alive until one save operation completes."""

    operation_id: KVOperationId
    logical_block_ids: tuple[int, ...]
```

**「逻辑块」而非「物理块」**——**这是整个机制的枢纽**。**租约钉住的是逻辑块号（稳定），物理块可以换但逻辑块的归属不变**。

**`operation_id` 与 `logical_block_ids` 的组合说明「租约是针对某一次保存操作的」**——**一次操作涉及的块被一起钉住**。

**`KVConnectorOutput` 的 docstring 是整组最有信息量的部分**：

> Completion sets are rank-local until the executor aggregates every TP worker. **Load completions use request IDs because a request is paused while its single active load completes. Save completions need operation IDs because chunked prefill can enqueue several concurrent saves for the same request.** Save completion is terminal whether the Store write succeeded or failed, allowing the scheduler to release its block lease in either case. `failed_save_ids` and `failed_receiving` may arrive before all workers finish. The scheduler-side connector retains these failures until completion; **state slots and FA block IDs need not share an address space.**

**四个要点**：

- **「完成集合在执行器聚合所有 TP worker 之前都是 rank 局部的」**——**分布式下的完成汇报要等聚合**；
- **「加载完成用请求 ID，保存完成用操作 ID」**——**理由如前：加载时一个请求只有一个活跃加载，保存时可能有多个**；
- **「保存完成是终态，无论成功还是失败，所以调度器可以释放租约」**——**失败也要释放！**否则块永远钉着、显存慢慢耗尽。**「失败是终态而非悬空」是资源管理的基本要求**；
- **「状态槽位与 FA 块 ID 不必共享地址空间」**——**说明连接器管理的资源可以来自不同的地址空间**（比如状态在 host 内存、KV 在 GPU）。

**`failed_save_ids` 与 `failed_receiving` 是两个失败集合**——**「存失败」与「取失败」分开**。**「取失败」影响的是请求（要重试或报错），「存失败」影响的是资源（要释放租约）**。

**`KVConnectorStepInput.connector_state_ids` 与 `compact_state_references` 说明「连接器也管状态槽位」**——**不只是 KV**。**「有状态模型的状态也可以被存到外部」**是这套机制的完整形态。

**`factory.py` 的两个函数分工明确**：

- **`prepare_kv_connector_config`**：**准备配置**——**这一步可以在不建连接器的情况下先跑**，**便于校验**；
- **`build_kv_connector`**：**造连接器实例**。

**「先校验配置再构造实例」是「快速失败」的做法**——**配置错误应该在启动时就报错，而不是在第一次存取时**。

## 关键取舍

**源码事实：** `KVConnectorRole` 枚举含 `SCHEDULER` / `WORKER` 两值。

**源码事实：** `KVConnectorStepInput` 含 `running` / `connector_token_lens` / `connector_block_ids` / `connector_logical_block_ids` / `connector_state_ids` / `connector_snapshot_ids` / `is_decode_checkpoint` / `compact_state_references`；注释写「Already copied snapshots transferred to the connector after acceptance」与「Scheduler-local producer identities. Worker metadata serializes IDs only.」。

**源码事实：** `KVConnectorMetadata` 是 ABC，docstring 写「Implementations must remain serializable because distributed executors may send an instance to model workers through multiprocessing RPC」；`get_save_block_leases` 与 `get_state_save_copies` 默认返回空。

**源码事实：** `KVSaveBlockLease` 是 frozen dataclass，字段 `operation_id` + `logical_block_ids`，docstring「Logical blocks kept alive until one save operation completes」。

**源码事实：** `KVConnectorOutput` docstring 写「Load completions use request IDs because a request is paused while its single active load completes. Save completions need operation IDs because chunked prefill can enqueue several concurrent saves for the same request. Save completion is terminal whether the Store write succeeded or failed, allowing the scheduler to release its block lease in either case.」与「state slots and FA block IDs need not share an address space」。

**架构推论：** 「加载用请求 ID、保存用操作 ID」这个不对称是**「并发度不同」的直接后果**。**加载是一个请求等一个结果；保存是一个请求产生多个结果**。**「标识符的选择必须匹配并发结构」是一条通用原则**——**用错标识符会导致完成事件无法正确归属**。

**架构推论：** 「失败也是终态，必须释放租约」是**「资源释放不能依赖成功」**的铁律。**如果只在成功时释放，失败的请求会让块永远钉住**——**这是一种缓慢的显存泄漏，最终 OOM**。**「任何终态都要释放资源」是所有资源管理代码必须遵守的纪律**。

**架构推论：** 「只传 ID 不传对象」是为了**跨进程的类定义一致性**。**传整个 `SchedulerSequence` 对象会要求 worker 端有完全相同的类定义与状态**——**而 worker 只需要知道「块在哪」**。**「传最少必要信息」在跨进程边界上是性能与兼容性的双重要求**。

**架构推论：** 「角色二分（调度器 / worker）」把「决策」与「执行」分开。**调度器知道「哪些块该存」但不知道「怎么存最快」；worker 知道「怎么存」但不该决定「存什么」**。**这是所有「控制面 / 数据面」分离的共性**。

**架构推论：** 「先校验配置再构造」体现**「启动期快速失败」**。**连接器配置错了（存储地址不通、权限不足），应该在启动时暴露，而不是在第一次有请求要存 KV 时才炸**——**那时已经在生产流量中了**。

对 agent 工程最直接的价值有五条。其一，**「跨实例复用前缀」**：agent 的系统提示词缓存应该能跨实例共享，**这是成本结构里最大的单项**。其二，**「租约钉住逻辑块」**：agent 的会话状态在异步写盘期间不能被别人抢走。其三，**「失败也是终态要释放」**：agent 的记忆写入失败不能泄漏槽位。其四，**「控制面 / 数据面分离」**：agent 的「决定存什么」与「怎么存」应分开，便于换存储后端。其五，**「只传 ID 不传对象」**：agent 的多进程部署里，跨进程只传标识能避免类定义耦合。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/kv_connector/base.py` | `KVConnectorRole` | 连接器的两种进程角色 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVConnectorStepInput` | 每步递给连接器的分页快照 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVConnectorMetadata` | 调度器到 worker 的元数据（须可序列化） |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVSaveBlockLease` | 保存期间的逻辑块租约 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVConnectorOutput` | worker 侧的进度汇报 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVLoadResult` | 加载结果 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVCachePool` | 连接器侧的缓存池视图 |
| `lmdeploy/pytorch/kv_connector/factory.py` | `build_kv_connector` | 构造连接器实例 |
| `lmdeploy/pytorch/kv_connector/factory.py` | `prepare_kv_connector_config` | 校验并准备配置 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/kv_connector/base.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/kv_connector/base.py)
- [lmdeploy 文档：Mooncake Store 与 KV Connector](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [Mooncake 论文（arXiv:2407.00079）](https://arxiv.org/abs/2407.00079)

## 与主核 / AI 的关系

lmdeploy 的 KV 连接器与主核（多模态数据库内核）在「**把数据放到比本地更远的地方**」这个问题上同构，但**主核的对应物是 WAL，而 lmdeploy 的对应物是「KV 存储」**——**这恰恰暴露了一个本质差别**。

**「跨实例复用」在数据库里是不存在的能力。** 主核的 WAL 只能让**本机**的重启不丢数据、让**本机**的只读副本追上主库；**但一个表的页不会「存到外部存储后再被另一个实例取回继续用」**。**PostgreSQL 里有 `pg_basebackup`（做一份物理备份）、有逻辑复制（把变更流给订阅者）——但都不是「把页缓存存出去再取回」**。

**为什么数据库不需要？因为数据库的持久层本来就是磁盘。** 主核的「KV cache」对应到数据库就是 buffer pool，**而 buffer pool 里的页本来就是「从磁盘读来的」——不需要额外的存/取机制**。**推理引擎的 KV cache 是「算出来的、只存在于显存里的」，要跨实例复用就必须显式存出去**。

**这解释了一个重要的结构差别：数据库的「持久化」是常态，推理引擎的「KV 外部化」是可选优化。** **数据库不做持久化就没有存在的意义；推理引擎不存 KV 只是慢一点，不会错**。**所以 lmdeploy 的连接器设计成「可选插件」而非「核心路径」，而主核的 WAL 是核心路径**。

**「租约」在数据库里有精确对应，但没有完全一样。** PostgreSQL 的 buffer 有 **pin 计数**——一个页被某个后端 pin 住时不会被回收。**这与租约是同一类机制**（「在用，别动」）。**但 PostgreSQL 的 pin 是同步的**——pin 住期间不会去做异步写盘；**lmdeploy 的租约要跨越一次异步 I/O**。**「跨越异步边界的 pin」比「同步 pin」复杂得多**，因为要处理「I/O 失败时也要释放」。

**「失败也是终态要释放」在数据库里有同样的纪律。** PostgreSQL 的 WAL 写入失败会终止后端进程（**而不是让它继续跑）**——**因为不释放就意味着事务状态不一致**。lmdeploy 的做法是「失败也释放租约」——**不释放意味着显存慢慢耗尽**。**两边的共同点是「失败路径必须把资源还回去」**，**只是失败的后果不同**。

**「控制面 / 数据面分离」在数据库里对应「WAL sender 与 WAL writer」。** PostgreSQL 的 `walreceiver`（从库侧）与 `walwriter`（主库侧）是两个进程，**前者决定「要拉什么」，后者负责「怎么写」**。lmdeploy 的 `KVConnectorRole.SCHEDULER` 与 `WORKER` 是完全同构的设计。

**「只传 ID 不传对象」在数据库里对应「共享内存 vs 消息传递」。** PostgreSQL 的后端之间用**共享内存**（页数据直接映射），**代价是必须同机、必须锁**；lmdeploy 的 worker 与调度器之间用 **RPC 传 ID**，**代价是序列化、收益是可跨机**。**「共享内存给性能、消息传递给灵活性」是分布式系统的基本分工**。

对 agent 工程最直接的价值有五条。其一，**「跨实例复用前缀」**：agent 的系统提示词缓存应该能跨实例共享，这是成本结构里最大的单项。其二，**「租约钉住逻辑块」**：agent 的会话状态在异步写盘期间不能被别人抢走。其三，**「失败也是终态要释放」**：agent 的记忆写入失败不能泄漏槽位。其四，**「控制面 / 数据面分离」**：agent 的「决定存什么」与「怎么存」应分开，便于换存储后端。其五，**「只传 ID 不传对象」**：agent 的多进程部署里，跨进程只传标识能避免类定义耦合。
