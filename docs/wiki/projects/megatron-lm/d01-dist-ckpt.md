---
project: megatron-lm
feature: dist-ckpt
title: 分布式检查点
page_type: feature
schema_version: 1
refs:
  - path: megatron/core/dist_checkpointing/serialization.py
    symbols: [save, load]
  - path: megatron/core/dist_checkpointing/mapping.py
    symbols: [ShardedTensor, ShardedObject, ShardedTensorFactory, get_checkpoint_parameter_id]
  - path: megatron/core/dist_checkpointing/strategies/torch.py
    symbols: [MCoreMetadata, MCoreSavePlanner, MCoreLoadPlanner, TorchDistSaveShardedStrategy, TorchDistLoadShardedStrategy]
---
## 一句话职责

把分散在几百张卡上的参数梯度优化器状态，保存成一个「与并行度无关」的逻辑整体，并且能在不同并行配置下加载回来。

## 机制是什么

**分布式训练的检查点有一个根本难题**：**保存时的并行配置与加载时的并行配置可能完全不同**。

**比如**：**用 TP=8、PP=4、DP=16 训练，**但**要用 TP=1、PP=1、DP=8 做推理**。**如果 checkpoint 是按「每张卡存自己那份」的方式写的，**加载时就对不上**。

**Megatron 的答案是一个优雅的抽象**：**`ShardedTensor`——「本地张量到全局张量的映射」**。

**每个本地张量除了自己的数据，**还要附带**：

- **`global_shape`**：**这个张量在「完整模型」里的形状**；
- **`global_offset`**：**我这一片在全局张量里的偏移**（**按元素数**）；
- **`axis_fragmentations`**：**每个轴被切成几份**；
- **`replica_id`**：**我是第几个副本**（**DP 组里的复制**）。

**有了这四样东西，**保存时不管你有多少卡，**写出来的都是「全局张量的各个切片」**；**加载时不管新配置怎么切，**都能按 `global_offset` 取回自己那片**。

**这就是「逻辑视图与物理布局分离」**——**checkpoint 里存的是逻辑整体，而不是物理分片**。

**第二个要点是「save 有七步」**——**docstring 明确列出**：**应用工厂 → 提取非持久对象 → 提取 ShardedBase → rank 0 存 common.pt → 可选存 ShardedObject → 存所有 ShardedBase → 写 metadata.json**。

**第三个要点是「metadata.json 最后写」**——**而且「异步保存时，metadata 写入被加为最后的 finalization 函数」**。

**这是「原子性的朴素实现」**：**只要 `metadata.json` 没写，**这个 checkpoint 就是「未完成」的**。**加载方看到没有 metadata 就知道不能用**。

## 怎么实现的

**`save` 的签名和 docstring 把流程写得极其清楚**：

```python
def save(
    sharded_state_dict, checkpoint_dir, sharded_strategy=None,
    validate_access_integrity=True, async_sharded_save=False,
    preprocess_common_before_consistancy_check=None,
    content_metadata=None, verify_integrity=False,
) -> Optional[AsyncRequest]:
    """Saving entrypoint.

    Extracts ShardedTensors from the given state dict. Rank 0 saves the
    "regular" part of the checkpoint to common torch file.
    The ShardedTensors are saved according to a strategy specified by the
    config.

    Steps:
    1. Apply factories
    2. Extract and discard LocalNonPersistentObject
    3. Extract all ShardedBase object
    4. Save all other objects to common.pt
    5. (optional) Extract and save ShardedObjects
    6. Save all ShardedBase objects
    7. Write metadata.json file with backend and version metadata.

    Step (6) can be performed asynchronously ... For async request, step (7) is
    added as one of the finalization functions, so that metadata.json is written
    only if the checkpoint is complete.
    """
```

**四个关键设计**：

1. **`validate_access_integrity=True`**：**默认校验「所有分片都被覆盖且无重叠」**——**这是「分片系统的正确性检查」**；
2. **`verify_integrity=False`**：**默认不校验数据内容**（**因为很贵**）；
3. **`async_sharded_save=False`**：**默认同步保存**——**异步是可选的**；
4. **「`metadata.json` 只在 checkpoint 完成时写」**——**原子性保证**。

**「`content_metadata`」参数**——**让用户往 metadata 里塞自定义信息**。**这是「元数据可扩展」**。

**`ShardedTensor` 的 docstring**：

```python
class ShardedTensor(ShardedBase):
    """Represents a mapping between a local tensor and a global tensor.

    Global tensor is assumed to consist of many local tensors distributed
    between different processes.

    Args:
        key: unique identifier of a global tensor
        data: local tensor data. Can be None only for consistency validation
        dtype: tensor dtype
        local_shape: local tensor shape
        global_shape: global tensor shape
        global_offset: offset of a local tensor in a global tensor,
            specified in number of tensor elements
        axis_fragmentations: global tensor fragmentation of each axis
        replica_id: indicates given local tensor's replication wrt.
            local tensors in different processes
        prepend_axis_num: number of axes prepended to the local tensor to
            reflect global tensor shape. The behavior is similar to
            unsqueezing the local tensor.
        allow_shape_mismatch: if True, during loading, the global shape of
            a stored tensor does not have to match the expected global shape.
            Useful for representing tensors with flexible shape, e.g. padded.
        flattened_range: specifies a slice that should be applied to a
            flattened tensor with `local_shape` in order to get
            the tensor stored as `data`
    """
```

**十个字段，每一个都解决一个真实问题**：

- **`data: Optional[torch.Tensor]`**：**「can be None only for consistency validation」**——**「校验时可以只有元数据没有数据」**；
- **`global_offset`**：**「specified in number of tensor elements」**——**用元素数而不是字节**，**与 dtype 解耦**；
- **`prepend_axis_num`**：**「similar to unsqueezing」**——**当本地张量比全局张量少几维时，**靠 prepend 补维**；
- **`allow_shape_mismatch`**：**「useful for representing tensors with flexible shape, e.g. padded」**——**允许变长形状**（**因为 padding 会让形状不固定**）；
- **`flattened_range`**：**「apply a slice to a flattened tensor」**——**把「不连续的切片」表达成「一维上的区间」**。**这是处理「按行切分后又按列切分」的复合分片的关键**。

**`ShardedObject` 与 `ShardedTensorFactory` 是另外两种抽象**：

- **`ShardedObject`**：**非张量的分片对象**（**比如优化器状态里的某些元数据**）；
- **`ShardedTensorFactory`**：**「张量工厂」**——**「不要现在就给我张量，而是给我一个『怎么造这个张量』的配方」**。**用于延迟物化**。

**`get_checkpoint_parameter_id` 是「稳定的参数标识」**——**checkpoint 里不用参数对象本身做 key，**而用一个稳定的字符串 id**。**这样不同版本的模型只要参数 id 一致就能加载**。

**`MCoreSavePlanner` 与 `MCoreLoadPlanner`** 是**「保存计划」与「加载计划」**——**`torch.distributed.checkpoint` 的 planner 抽象**。**plan 描述「谁负责写哪片」，**是「执行前的全局协商」**。

**`TorchDistSaveShardedStrategy` / `TorchDistLoadShardedStrategy`** 是**策略对象**——**「checkpoint 用哪种格式存」是可插拔的**。

**`flatten_state_dict` / `mcore_to_pyt_state_dict` / `_replace_state_dict_keys_with_sharded_keys`** 这一系列函数说明**「key 的映射」是检查点系统最琐碎也最关键的部分**——**因为模型里的参数名与 checkpoint 里的名字可能不同**。

## 关键取舍

**源码事实：** `megatron/core/dist_checkpointing/serialization.py`（485 行）定义 `save(...)`（docstring 的「Steps: 1. Apply factories 2. Extract and discard LocalNonPersistentObject 3. Extract all ShardedBase object 4. Save all other objects to common.pt 5. (optional) Extract and save ShardedObjects 6. Save all ShardedBase objects 7. Write metadata.json file with backend and version metadata.」，注释「For async request, step (7) is added as one of the finalization functions, so that metadata.json is written only if the checkpoint is complete.」）与 `load`；参数含 `validate_access_integrity=True` / `async_sharded_save=False` / `content_metadata` / `verify_integrity=False`。

**源码事实：** `megatron/core/dist_checkpointing/mapping.py`（539 行）定义 `class ShardedTensor(ShardedBase)`（docstring「Represents a mapping between a local tensor and a global tensor.」，字段 `key` / `data: Optional[torch.Tensor]` / `dtype` / `local_shape` / `global_shape` / `global_offset`（「specified in number of tensor elements」）/ `axis_fragmentations` / `replica_id` / `prepend_axis_num`（「similar to unsqueezing the local tensor」）/ `allow_shape_mismatch`（「Useful for representing tensors with flexible shape, e.g. padded.」）/ `flattened_range`）、`ShardedObject` / `ShardedTensorFactory` / `ShardedBase` / `get_checkpoint_parameter_id`，以及 `apply_factories` / `is_main_replica`。

**源码事实：** `megatron/core/dist_checkpointing/strategies/torch.py`（1163 行）定义 `MCoreMetadata` / `MCoreSavePlan` / `MCoreSavePlanner` / `MCoreLoadPlanner` / `TorchDistSaveShardedStrategy` / `TorchDistLoadShardedStrategy` 与 `flatten_state_dict` / `mcore_to_pyt_state_dict` 等 key 映射函数。

**架构推论：** 「ShardedTensor 记录本地到全局的映射」是**「逻辑视图与物理布局分离」的经典实现**。**checkpoint 里存的是「全局张量的切片 + 偏移」**，**而不是「某张卡的内存布局」**——**这让并行度可变**。

**架构推论：** 「metadata.json 最后写」是**「用标记文件表示完成」**。**这比「写完检查目录结构」简单得多**（**不需要扫描目录来判断是否完整**）。

**架构推论：** 「`global_offset` 用元素数而非字节」是**「与 dtype 解耦」**。**换精度时偏移不变**——**这是一个很小但很正确的决定**。

**架构推论：** 「`ShardedTensorFactory` 延迟物化」是**「把『值』换成『怎么造值』的配方」**。**这让「优化器状态」这种巨大的东西可以按需构造**。

**架构推论：** 「`validate_access_integrity` 默认开、`verify_integrity` 默认关」是**「结构校验默认做、内容校验显式开」**。**结构错误（覆盖不全、重叠）会导致结果错，**必须默认检查**；**内容校验很贵，用户自己选**。

**而有一处主核明显更强：「checkpoint 的一致性要与事务语义对齐」。** **PG 的 `pg_basebackup` 在备份期间用 WAL 保证「时间点一致性」**，**恢复后能到达一个一致的 LSN**；**Megatron 的 checkpoint 是「训练步边界的一致性」**，**没有 WAL 那样的持续变更日志**——**「 checkpoint 对应的是哪个训练步」只能靠 metadata 里的 step 号**。

对 agent 工程最直接的价值有五条。其一，**「逻辑视图与物理布局分离」**：agent 的状态快照要存逻辑结构而非进程布局。其二，**「标记文件最后写表示完成」**：agent 的批处理要用完成标记。其三，**「偏移用元素数而非字节」**：agent 的分片元数据要与编码格式解耦。其四，**「结构校验默认做、内容校验显式开」**：agent 的恢复要默认校验结构。其五，**「延迟物化用工厂」**：agent 的大对象要按配方按需构造。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `megatron/core/dist_checkpointing/serialization.py` | `save` | 七步保存流程（工厂 → 提取 → common.pt → ShardedBase → metadata.json） |
| `megatron/core/dist_checkpointing/serialization.py` | `load` | 按新并行度加载 |
| `megatron/core/dist_checkpointing/serialization.py` | `validate_access_integrity` / `verify_integrity` | 结构校验默认开、内容校验显式开 |
| `megatron/core/dist_checkpointing/mapping.py` | `ShardedTensor` | 本地张量 → 全局张量的映射（十个字段） |
| `megatron/core/dist_checkpointing/mapping.py` | `global_offset` | 按元素数计的全局偏移 |
| `megatron/core/dist_checkpointing/mapping.py` | `ShardedObject` / `ShardedTensorFactory` | 非张量对象与延迟物化工厂 |
| `megatron/core/dist_checkpointing/mapping.py` | `get_checkpoint_parameter_id` | 稳定的参数标识 |
| `megatron/core/dist_checkpointing/strategies/torch.py` | `MCoreSavePlanner` / `MCoreLoadPlanner` | 保存与加载计划 |
| `megatron/core/dist_checkpointing/strategies/torch.py` | `TorchDistSaveShardedStrategy` | 可插拔的存储策略 |

## 参考

- [Megatron-LM 源码仓库](https://github.com/NVIDIA/Megatron-LM)
- [Megatron-LM 源码：megatron/core/dist_checkpointing/serialization.py](https://github.com/NVIDIA/Megatron-LM/blob/main/megatron/core/dist_checkpointing/serialization.py)
- [PyTorch 分布式检查点文档](https://pytorch.org/docs/stable/distributed.checkpoint.html)
- [PostgreSQL `pg_basebackup` 文档](https://www.postgresql.org/docs/current/app-pgbasebackup.html)

## 与主核 / AI 的关系

Megatron 的分布式检查点与主核（多模态数据库内核）在「**保存时与加载时的布局可能不同，怎么让状态可迁移**」这个问题上同构——**而 PG 在这个问题上给出了两套截然不同的答案**。

**「ShardedTensor 记录本地到全局的映射」在主核里有极其精确的对应：PostgreSQL 的 `pg_dump` 与逻辑备份。**

**PG 的 `pg_dump` 导出的是「逻辑结构 + 数据行」**，**不包含页号、ctid、文件偏移**——**所以它能在不同版本、不同架构、不同平台上恢复**。

**Megatron 的 checkpoint 里存「全局张量的切片 + 偏移」**，**不包含「哪张卡的内存地址」**——**所以它能在不同并行度下加载**。

**两者的共同点是：存逻辑，不存物理。**

**而与它相对的「物理备份」也两边都有**：**PG 的 `pg_basebackup` 复制数据文件的字节**；**Megatron 的「依赖优化器内部缓冲结构的格式」存的是内部布局**。**两者都快但都绑定特定环境**。

**「metadata.json 最后写」在主核里有极其精确的对应：PostgreSQL 备份的「备份标签」与 WAL 的结束位置。**

**PG 的 `pg_basebackup` 结束时**会记录一个「一致的结束 LSN」，**恢复时从这个 LSN 往后重放 WAL**——**「标记完成点」是备份可用性的保证**。

**Megatron 的 `metadata.json` 是同一角色的轻量版**：**没写就说明没完成**。**但 PG 更进一步——**它还有 WAL 能「补上备份之后的变化」**，**Megatron 没有持续日志，只能停在训练步边界**。

**「`global_offset` 用元素数而非字节」在主核里有精确对应：PostgreSQL 的 `BlockNumber` 与 `OffsetNumber`。** **PG 用「页号 + 页内偏移」定位一行**，**这个定位与「页面以什么格式编码」无关**——**「与编码解耦的地址」是两边共同的追求**。

**「`ShardedTensorFactory` 延迟物化」在主核里有非常有意思的对照：PostgreSQL 的 TOAST 指针与惰性解压缩。** **PG 的查询读到 TOAST 指针时不立刻解压，**只有当算子真正需要那个字段的值时才解压**——**「延迟物化省的是『用不到的数据』」**。

**Megatron 的工厂延迟的是「优化器状态」的构造**——**「加载 checkpoint 时不立刻建出所有优化器状态，**等真正用到时再造**」**。

**「结构校验默认做、内容校验显式开」在主核里有教科书级对应：PostgreSQL 的 `pg_checksums` 与 `amcheck`。** **PG 定期检查页校验和（**`data_checksums`**），但这是可选的**；**而 MVCC 的结构一致性（元组可见性规则）是永远 enforced 的**。

**「结构性错误必须发现，内容性损坏可显式检查」是同一原则**。

**而有一处主核明显更强：「checkpoint 要与持续变更日志对齐」。** **PG 有 WAL**，**备份 + WAL 重放能恢复到任意时间点**；**Megatron 的 checkpoint 只有步边界**——**训练中途挂了，只能从上一个 checkpoint 重跑**。

**这个差距对 agent 系统的启示很清楚**：**agent 的状态若只做「定时快照」，**两次快照之间的工作会丢失**；**若加「操作日志（类似 WAL）」，**就能恢复到任意操作点**——**「快照 + 日志」是比「只有快照」更强的方案**。

对 agent 工程最直接的价值有五条。其一，**「逻辑视图与物理布局分离」**：agent 的状态快照要存逻辑结构而非进程布局。其二，**「完成标记最后写」**：agent 的批处理要用完成标记。其三，**「偏移与编码解耦」**：agent 的分片元数据要用稳定的单位。其四，**「结构校验默认做、内容校验显式开」**：agent 的恢复要默认校验结构。其五，**「快照 + 日志优于只有快照」**：agent 要考虑加操作日志。**
