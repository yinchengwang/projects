---
project: transformer-engine
feature: cpu-offload
title: CPU 卸载
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/cpu_offload.py
    symbols: [OffloadableLayerState, OffloadSynchronizer, DefaultOffloadSynchronizer, ManualOffloadSynchronizer, TensorGroupProcessor]
---
## 一句话职责

把激活值与权重临时搬到 CPU 内存，用到时再异步取回，用主机内存换显存。

## 机制是什么

**当模型太大、显存放不下时，除了分片还有一个办法：把暂时用不到的数据搬到 CPU 内存**。

**但 CPU 内存比 GPU 显存慢得多**（**PCIe 带宽远低于 HBM**），**所以卸载必须满足两个条件**：

1. **搬的时机要准**——**只在「确定暂时不用」时搬**；
2. **搬的过程要与计算重叠**——**不能让 GPU 等 CPU**。

**TE 的方案是「张量分组 + 状态机 + 独立 CUDA 流」**：

- **三组张量**：**卸载前的 GPU 张量、CPU 张量、重载后的 GPU 张量**；
- **四态状态机**：`not_offloaded` / `offload_started` / `offload_finished` / `reload_started`；
- **独立流**：**搬运在一个专门的 `offload_stream` 上做**，与主计算流重叠。

**第二个要点是「pinned 内存（页锁定内存）」**——**`retain_pinned_cpu_buffers` 参数**。**pinned 内存不能被换出，**DMA 传输更快**。**这是所有高性能 GPU 服务的标准做法**。

## 怎么实现的

**`OffloadableLayerState` 管理「一层的卸载与重载」**：

```python
class OffloadableLayerState:
    """
    Class that manages offloading and reloading of tensors for a single layer.
    """

    def __init__(self, offload_stream: torch.cuda.Stream,
                 retain_pinned_cpu_buffers: bool = False):
        self.offload_stream = offload_stream
        self.retain_pinned_cpu_buffers = retain_pinned_cpu_buffers

        # There are 3 tensor groups: tensors on gpu before offload,
        # tensors on cpu after offload, tensors on gpu after reload.
        self.fwd_gpu_tensor_group = TensorGroup()
        self.cpu_tensor_group = TensorGroup()
        self.bwd_gpu_tensor_group = TensorGroup()

        self.aux: dict[str, Any] = {}

        # State can be one of: not_offloaded, offload_started,
        # offload_finished, reload_started.
        self.state = "not_offloaded"

    def _validate_state(self, func_name: str, allowed_states: list[str]):
        if self.state not in allowed_states:
            raise RuntimeError(
                f"Invalid state: {self.state} for {func_name}, must be one of {allowed_states}"
            )
```

**四个关键设计**：

1. **三组张量**——**卸载前 GPU / CPU / 重载后 GPU**。**注意「重载后」是新的 GPU 张量而非原来的**，**因为原缓冲可能已复用**；
2. **四态状态机**——**显式建模「卸载进行到哪一步」**；
3. **`_validate_state`**——**每个操作前校验当前状态是否合法**，**非法就抛 `RuntimeError`**。**这是状态机的正确性守卫**；
4. **`aux` 字典**——**任意附加状态**（**如 event、异步句柄**）。

**`start_offload` 的 docstring 揭示了事件同步的细节**：

> Start offloading of tensors. Puts copy from GPU to CPU tasks on offload stream. Before each copy event, the offload stream waits for the event signalling that the tensor is ready to be offloaded. This event is recorded in the start_offl...

**「卸载流在每次拷贝前要等一个事件」**——**这个事件由主计算流记录**，**表示「这个张量已经算完了，可以搬了」**。**「跨流同步靠事件」是 CUDA 编程的标准手法**。

**`OffloadSynchronizer` 是「同步策略的抽象基类」**，**两个实现**：

- **`DefaultOffloadSynchronizer`**：**默认策略**；
- **`ManualOffloadSynchronizer`**：**手动策略**——**用户自己控制同步时机**。

**「同步策略可插拔」说明「什么时候算搬完了」是一个策略决定**——**默认策略自动处理，高级用户手动控制**。

**`TensorGroupProcessor` 是「张量组的处理器」**——**`tensor_group_process_before_offload` 与 `tensor_group_process_after_reload` 两个钩子**：

> 注释里的方法名：`_mark_tensor_for_offload` / `tensor_group_process_before_offload` / `tensor_group_process_after_reload` / `_switch_to_base_tensors` / `_deduplicate_tensors` / `_restore_tensor_duplicates` / `_switch_to_views`

**「去重张量（`_deduplicate_tensors`）」是一个重要细节**——**同一块数据可能被多个视图引用**，**卸载时只搬一份**，**重载时恢复所有视图**。

**`release_activation_forward_gpu_memory` 与 `release_all_memory`**——**显式释放方法**。**「卸载不是自动 GC，要显式释放」**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/cpu_offload.py`（944 行）定义 `class OffloadableLayerState`（docstring「Class that manages offloading and reloading of tensors for a single layer.」；三组张量 `fwd_gpu_tensor_group` / `cpu_tensor_group` / `bwd_gpu_tensor_group`；四态 `not_offloaded` / `offload_started` / `offload_finished` / `reload_started`；`_validate_state(func_name, allowed_states)` 非法状态抛 `RuntimeError`；`start_offload` docstring「Puts copy from GPU to CPU tasks on offload stream. Before each copy event, the offload stream waits for the event signalling that the tensor is ready to be offloaded.」）、`class OffloadSynchronizer` / `DefaultOffloadSynchronizer` / `ManualOffloadSynchronizer` / `TensorGroupProcessor`（方法 `_mark_tensor_for_offload` / `_deduplicate_tensors` / `_restore_tensor_duplicates` / `_switch_to_views` / `release_activation_forward_gpu_memory` 等）、`retain_pinned_cpu_buffers` 参数。

**架构推论：** 「四态状态机 + 校验」是**「异步操作要明确建模中间状态」**。**与主核的「`latch_lock()` / `latch_unlock()` 成对」是同一纪律**——**异步路径尤其要有状态守卫**。

**架构推论：** 「独立流 + 事件同步」是**「搬运不能阻塞主计算」**。**与 Megatron P2P 的「DtoH 用独立流」、DeepSpeed 的 `overlap_comm` 是同一思想**——**三个项目在这一点上完全一致**。

**架构推论：** 「pinned 内存换 DMA 速度」是**「用不可换出的内存换传输带宽」**。**与主核的「buffer pool 固定大小换延迟稳定」是同一类取舍**。

**架构推论：** 「张量去重后只搬一份」是**「视图与底层数据要分离」**。**与主核的 TOAST「多个引用指向同一 chunk」是同一形态**。

**架构推论：** 「同步策略可插拔」是**「何时算完成是策略决定」**。**默认自动、高级手动**——**这与 PG 的 `synchronous_commit` 可在会话级覆盖是同一思路**。

**而有一处主核明显更强：「卸载/换出要有统一的统计视图」。** **PG 的 `pg_stat_io` 能看读、写、evict、reuse 的计划外 I/O 次数与字节数**；**TE 的卸载没有对外的统计接口**。

对 agent 工程最直接的价值有五条。其一，**「异步操作要有显式状态机与校验」**：agent 的长任务要有状态守卫。其二，**「搬运要与主计算重叠」**：agent 的 I/O 不能阻塞推理。其三，**「pinned 缓冲换传输速度」**：agent 的高频交换区要常驻内存。其四，**「视图去重后只搬一份」**：agent 的共享数据要识别重复引用。其五，**「I/O 要有统一统计视图」**：agent 的换出与回收要可计量。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/cpu_offload.py` | `OffloadableLayerState` | 单层卸载状态（三组张量 + 四态机） |
| `transformer_engine/pytorch/cpu_offload.py` | `_validate_state` | 操作前的状态合法性校验 |
| `transformer_engine/pytorch/cpu_offload.py` | `start_offload` | 独立流上的异步 D2H 搬运 |
| `transformer_engine/pytorch/cpu_offload.py` | `retain_pinned_cpu_buffers` | pinned CPU 缓冲（换 DMA 速度） |
| `transformer_engine/pytorch/cpu_offload.py` | `OffloadSynchronizer` | 同步策略抽象基类 |
| `transformer_engine/pytorch/cpu_offload.py` | `DefaultOffloadSynchronizer` / `ManualOffloadSynchronizer` | 默认 / 手动同步策略 |
| `transformer_engine/pytorch/cpu_offload.py` | `TensorGroupProcessor` | 张量组处理（去重与视图恢复） |
| `transformer_engine/pytorch/cpu_offload.py` | `release_all_memory` | 显式释放 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/cpu_offload.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/cpu_offload.py)
- [CUDA Stream 与 Event 文档](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__STREAM.html)
- [PostgreSQL `pg_stat_io` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

TE 的 CPU 卸载与主核（多模态数据库内核）在「**把冷数据搬到慢存储、需要时再取回**」这个问题上同构——**这正是数据库的 buffer pool 换页**。

**「四态状态机 + 校验」在主核里有极其精确的对应：PostgreSQL 的 buffer pin 状态与 `BM_VALID` / `BM_DIRTY` 标志。** **PG 的每个 buffer 有明确的状态位**，**取页与放页必须成对**，**非法状态转换会报错**。**TE 的 `not_offloaded → offload_started → offload_finished → reload_started` 是同一纪律在异步卸载上的体现**。

**「独立流 + 事件同步」在主核里有精确对应：PostgreSQL 的 background writer 与 checkpointer。** **PG 的脏页刷盘由独立进程做，不阻塞 backend 的查询**——**「慢 I/O 不能阻塞主路径」**。

**「pinned 内存换 DMA 速度」在主核里有精确对应：PG 的 `huge_pages` 与 `shared_memory_type`。** **PG 支持用 huge page 分配共享内存**，**减少 TLB miss**——**「用特殊的内存分配换带宽」**。

**「张量去重只搬一份」在主核里有教科书级对应：PostgreSQL 的 TOAST 与主表的指针。** **一个大值可能被多个索引引用，**但只存一份**，**其他都是指针**。**TE 的 `_deduplicate_tensors` 是同一思想在卸载上的应用**。

**「同步策略可插拔」在主核里有精确对应：PostgreSQL 的 `synchronous_commit` 的各级别。** **从 `on` / `remote_apply` / `remote_write` / `local` / `off`**，**用户按持久性需求选**——**「何时算完成」是策略**。

**而有一处主核明显更强：「换入换出要有统一统计视图」。** **PG 的 `pg_stat_io` 能看 `reads` / `writes` / `evictions` / `reuses` 的次数与字节数**，**`pg_stat_database.blks_hit` / `blks_read` 能看缓存命中率**；**TE 的卸载没有对外的统计接口**。

**对 agent 的启示很具体**：**agent 把上下文从内存换出到磁盘（长会话场景）时，**「换出了多少、换回了多少、命中率多少」必须可计量**——**否则「为什么变慢了」无从分析**。

对 agent 工程最直接的价值有五条。其一，**「异步操作要有显式状态机与校验」**：agent 的长任务要有状态守卫。其二，**「慢 I/O 不能阻塞主路径」**：agent 的持久化不能阻塞推理。其三，**「pinned 缓冲换传输速度」**：agent 的高频交换区要常驻内存。其四，**「视图去重只搬一份」**：agent 的共享数据要识别重复引用。其五，**「换入换出要有统一统计视图」**：agent 的换出与回收要可计量。**
