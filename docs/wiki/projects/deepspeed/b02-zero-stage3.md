---
project: deepspeed
feature: zero-stage3
title: ZeRO 三阶段
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/runtime/zero/stage3.py
    symbols: [DeepSpeedZeroOptimizer_Stage3, IPGBucketZ3, _get_parameter_partitions, _configure_offloading, _create_fp16_partitions_with_defragmentation, _split_by_partition_dtype]
  - path: deepspeed/runtime/zero/utils.py
    symbols: [ZeRORuntimeException]
---
## 一句话职责

把参数本身也切碎：每张卡只存 1/N 的参数，用到哪层才临时聚合哪层，用完立刻释放。

## 机制是什么

**ZeRO Stage 3 是本组最激进也最精巧的机制**——**它把「模型参数」这个通常被认为「必须完整存在」的东西变成了「按需聚合的临时状态」**。

**核心思想是「聚合-使用-释放」三步循环**：

1. **前向到某一层时**，**把这层（或这几层）的参数从各卡 all-gather 出来**，**凑成完整的一份**；
2. **用完立刻释放**，**只保留自己那 1/N**；
3. **下一层重复**。

**显存账因此变成**：`参数/N + 梯度/N + 优化器状态/N + 「聚合窗口内的参数」`。

**「聚合窗口」是关键**——**它有多大，显存峰值就有多高**。**这个窗口由两个参数控制**：

- **`prefetch_bucket_size`**：**预取多少参数**（默认 5000 万元素）；
- **`max_reuse_distance`**：**参数被释放后多久内又被用到，就不从磁盘重新加载**；
- **`max_live_parameters`**：**同时保持「已聚合但尚未释放」的参数的上限**；
- **`param_persistence_threshold`**：**小于这个大小的参数不切分**（**小参数切了反而开销大**）。

**第二个要点是「小参数不切」**——**`param_persistence_threshold=100000`**：**一个 10 万元素的参数（20 万字节）就不切了**。**因为「聚合一个小参数的通信开销大于它本身占的显存」**。

**第三个要点是「NVMe swapper」**——**当参数被切到 CPU 都不够时，可以切到 NVMe**。**这是 Stage 3 的极端形态**。

**第四个要点是「碎片整理（defragmentation）」**——**参数被切成很多块后，不同轮的分配可能留下不连续的空隙**，**`_create_fp16_partitions_with_defragmentation` 就是处理这个**。

## 怎么实现的

**`DeepSpeedZeroOptimizer_Stage3` 的构造参数超过 50 个**——**比 Stage 1/2 的 40 多个更多**。**新增的关键参数**：

- **`prefetch_bucket_size=50000000`**：**预取桶**；
- **`max_reuse_distance=1000000000`**：**重用距离**；
- **`max_live_parameters=1000000000`**：**存活参数上限**；
- **`param_persistence_threshold=100000`**：**不切分的小参数阈值**；
- **`model_persistence_threshold=sys.maxsize`**：**模型级别的不切分阈值**；
- **`offload_param_config`**：**参数 offload 到 CPU**；
- **`sub_group_size=1000000000000`**：**子组大小**——**把参数分成多个子组分别管理**；
- **`offload_ratio=0.0`**：**多大比例的参数被 offload**；
- **`zero_hpz_partition_size=1`**：**HPZ（Hierarchical Parallel ZeRO）的分区大小**；
- **`zero_quantized_weights`** / **`zero_quantized_nontrainable_weights`**：**量化权重支持**；
- **`aio_config`**：**异步 offload**；
- **`all2all_process_group`**：**MoE 的 all-to-all 通信组**。

**构造函数的第二行特别值得看**：

```python
print_rank_0(f"initialized {__class__.__name__} with args: {locals()}", force=False)
```

**「把 `locals()` 打出来」**——**这是「配置自省」的极简做法**：**构造函数的局部变量就是全部配置**，**不需要维护一份「参数列表」**。**这个技巧在主核的 C 语言里做不到（没有 `locals()`）**。

**`_get_parameter_partitions` 极简**：

```python
def _get_parameter_partitions(self) -> List[Tensor]:
    return [param.ds_tensor for sub_group in self.fp16_groups for param in sub_group]
```

**「两层推导（子组 → 参数）+ 一个属性（`ds_tensor`）」**——**参数的分片视图是「从完整参数列表推导出来的」，而不是单独维护的**。**这避免了「两份数据不同步」的问题**。

**`_swap_in_sub_group_to_flat_buffer` 揭示了「聚合」的具体动作**：

```python
def _swap_in_sub_group_to_flat_buffer(self, flat_buffer, sub_group_id):
    offset = 0
    elements_in_sub_group = sum([t.ds_numel for t in self.fp16_partitioned_groups[sub_group_id]])
    assert (flat_buffer.numel() == elements_in_sub_group)
    for param, partitioned_param in zip(self.fp16_groups[sub_group_id],
                                        self.fp16_partitioned_groups[sub_group_id]):
        dest = flat_buffer.narrow(0, offset, partitioned_param.ds_numel)
        if partitioned_param.status == PartitionedParamStatus.NOT_AVAILABLE:
            print_rank_0(
                f"Swapping in {param.ds_id} with elements {param.ds_numel} and partition {param.partition_numel()}"
            )
            param.nvme_swapper.swap_in([param], async_op=False)
            dest.data.copy_(partitioned_param.data)
            param.nvme_swapper.remove_partition_and_release_buffers([param])
            print_rank_0(f"Swapping in {param.ds_id} done")
        else:
            dest.data.copy_(partitioned_param.data)
        offset += partitioned_param.ds_numel
```

**五个关键点**：

1. **「`flat_buffer.narrow(0, offset, partitioned_param.ds_numel)`」**——**用 `narrow` 而不是 `view`**：**`narrow` 返回视图但不复制数据**，**这是高性能的关键**；
2. **「`PartitionedParamStatus.NOT_AVAILABLE`」**——**参数有状态**（**在内存 / 在 CPU / 在 NVMe / 不在**）；
3. **「不在时要 `nvme_swapper.swap_in`」**——**按需从 NVMe 换入**；
4. **「换入后立刻 `remove_partition_and_release_buffers`」**——**用完立刻释放**；
5. **「`print_rank_0` 记录换入过程」**——**在 1000 卡上这是关键的可观测信息**。

**「`swap_in` 后立刻 `release`」就是「聚合窗口」的精确实现**——**每一层参数换入、用完、释放**。

**`PartitionedParamStatus` 这个枚举说明「参数的驻留状态是被显式建模的」**——**不是「在不在内存」这种二元判断**。

**`_configure_offloading` / `_create_fp16_partitions_with_defragmentation` / `_split_by_partition_dtype` 三个方法各管一件事**：

- **offload 配置**：**参数放 CPU 还是 NVMe**；
- **碎片整理**：**让分片连续**；
- **按 dtype 切分**：**fp16 与 fp32 的参数分开处理**。

**`ZeRORuntimeException` 是「ZeRO 运行时异常」**（在 `runtime/zero/utils.py`）——**专门的一类错误**。

## 关键取舍

**源码事实：** `deepspeed/runtime/zero/stage3.py`（4681 行）定义 `class DeepSpeedZeroOptimizer_Stage3(ZeROOptimizer)`，构造参数含 `prefetch_bucket_size=50000000` / `max_reuse_distance=1000000000` / `max_live_parameters=1000000000` / `param_persistence_threshold=100000` / `model_persistence_threshold=sys.maxsize` / `offload_param_config` / `sub_group_size=1000000000000` / `offload_ratio=0.0` / `zero_hpz_partition_size=1` / `zero_quantized_weights` / `aio_config` / `all2all_process_group`；构造内 `print_rank_0(f"initialized {__class__.__name__} with args: {locals()}", force=False)`；`_get_parameter_partitions` 返回 `[param.ds_tensor for sub_group in self.fp16_groups for param in sub_group]`；`_swap_in_sub_group_to_flat_buffer` 用 `flat_buffer.narrow(0, offset, partitioned_param.ds_numel)` 视图拷贝，`PartitionedParamStatus.NOT_AVAILABLE` 时 `param.nvme_swapper.swap_in(...)` 后 `remove_partition_and_release_buffers(...)`；另有 `_configure_offloading` / `_create_fp16_partitions_with_defragmentation` / `_split_by_partition_dtype`。

**架构推论：** 「参数必须完整存在」的假设一旦打破，整个执行模型就变了。**「按需聚合-使用-释放」是「把常驻数据变成按需数据」**。**这与主核的 TOAST 外置是同一思想，但深得多**——**TOAST 是「整个字段外置」，Stage 3 是「字段内部按元素切分」**。

**架构推论：** 「小参数不切分」是**「分片粒度要与操作开销匹配」**。**切一个 10 元素的参数，通信开销远大于它省下的 20 字节**。**这与主核的「页太小时 B-tree 会分裂成多页」是同一类粒度问题**。

**架构推论：** 「用 `locals()` 打配置」是**「配置自省的最省实现」**。**它比维护一份「参数说明表」更可靠**——**因为不可能与实际参数不同步**。**这是 Python 特有的便利，主核在 C 里需要显式维护**。

**架构推论：** 「参数驻留状态被显式枚举」是**「资源状态的建模」**。**主核的多模态存储若要支持「数据可能在内存、可能在磁盘、可能在远端」，同样需要这样的状态枚举**。

**架构推论：** 「碎片整理」揭示了**「分片系统的通用难题：长期运行后空间碎片化」**。**这与 PostgreSQL 的表空间碎片、`VACUUM` 的必要性是同一类问题**。

**而有一处主核明显更强：「碎片整理的策略与监控」。** **PG 有 `pgstattuple` 扩展能测碎片率、有 `VACUUM FULL` 能整理**；**DeepSpeed 的 `_create_fp16_partitions_with_defragmentation` 是启动时的一次性整理**——**「运行期碎片 vs 启动期整理」是两种策略**。

对 agent 工程最直接的价值有五条。其一，**「按需聚合-使用-释放」**：agent 的大模型权重可以照此按需加载。其二，**「分片粒度要与操作开销匹配」**：agent 切分上下文时要考虑切换成本。其三，**「资源驻留状态要显式枚举」**：agent 的缓存状态不能是二元判断。其四，**「配置自省要避免维护第二份」**：agent 的配置打印要直接来自实际参数。其五，**「长期运行后的碎片要能整理」**：agent 的长期运行状态存储要定期整理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/runtime/zero/stage3.py` | `DeepSpeedZeroOptimizer_Stage3` | ZeRO 三阶段优化器（50+ 构造参数） |
| `deepspeed/runtime/zero/stage3.py` | `DeepSpeedZeroOptimizer_Stage3.__init__` | 预取/重用/持久化阈值/offload 配置 |
| `deepspeed/runtime/zero/stage3.py` | `_get_parameter_partitions` | 从完整参数列表推导出分片视图 |
| `deepspeed/runtime/zero/stage3.py` | `_swap_in_sub_group_to_flat_buffer` | 聚合窗口的精确实现（换入-拷贝-释放） |
| `deepspeed/runtime/zero/stage3.py` | `_configure_offloading` | 参数 offload 配置 |
| `deepspeed/runtime/zero/stage3.py` | `_create_fp16_partitions_with_defragmentation` | 分片碎片整理 |
| `deepspeed/runtime/zero/stage3.py` | `_split_by_partition_dtype` | 按 dtype 分开处理 |
| `deepspeed/runtime/zero/stage3.py` | `IPGBucketZ3` | 三阶段的通信桶 |
| `deepspeed/runtime/zero/utils.py` | `ZeRORuntimeException` | ZeRO 运行时异常 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/runtime/zero/stage3.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/runtime/zero/stage3.py)
- [ZeRO 论文（arXiv:1910.02054）](https://arxiv.org/abs/1910.02054)
- [DeepSpeed 文档：ZeRO-3](https://www.deepspeed.ai/tutorials/zero/)

## 与主核 / AI 的关系

DeepSpeed 的 ZeRO 三阶段与主核（多模态数据库内核）在「**怎么让一个本来必须完整存在的大对象变成按需存在**」这个问题上同构——**而主核的多模态场景正在逼近这个问题的边界**。

**「按需聚合-使用-释放」在主核里有精确对应：PostgreSQL 的 TOAST 外置。** **PG 把大的字段值外置到 TOAST 表**，**主表里只留一个 18 字节的指针**（**`VARATT_IS_EXTERNAL` 标记 + chunk 编号**）。**「引用时展开、用完不缓存」的语义与 Stage 3 的「聚合后释放」几乎一致**。

**但两者的粒度差了一个量级**：

- **PG 的 TOAST**：**整个字段值外置**（**要么全在行里，要么全在 TOAST 里**）；
- **Stage 3**：**字段内部按元素切分**，**每次只聚合其中几层**。

**这个差别对主核有直接启示**：**主核的多模态记录如果是「一段图像 + 一段文本 + 一个向量」，**「按模态外置」是 TOAST 式，**「按块外置」是 Stage 3 式**。**后者粒度更细、峰值更低，但复杂度高得多**。

**「小参数不切分」在主核里有极其精确的对应：PostgreSQL 的 TOAST 压缩阈值。** **PG 对小于 `TOAST_TUPLE_THRESHOLD`（约 2KB）的值直接内联存储，不压缩也不外置**——**因为「压缩/外置的开销大于它省的」**。

**这与 `param_persistence_threshold=100000` 是完全同构的判断**——**「小到不值得处理的，就直接处理」**。

**「碎片整理」在主核里有教科书级对应：PostgreSQL 的 `VACUUM FULL` 与表空间碎片。** **PG 的表空间在长期运行后会有大量空洞**，**因为行被更新后旧版本留下空间**（**MVCC 的必然结果**）。**Stage 3 的碎片来自「不同轮次的参数分配留下不连续空隙」**——**成因不同，但「长期运行后空间碎片化」是同一现象**。

**两者对策的差别很有意思**：

- **PG**：`VACUUM FULL` **在运行期整理**（代价大，要锁表）；
- **DeepSpeed**：`_create_fp16_partitions_with_defragmentation` **在启动时整理一次**（**训练开始后参数分配就固定了，不再变**）。

**「训练开始后分配就固定」是 DeepSpeed 的优势**——**它的碎片问题是「一次性」而不是「持续积累」**。

**「参数驻留状态显式枚举」在主核里有精确对应：PostgreSQL 的 `VARATT_IS_EXTERNAL` 与 `VARATT_IS_COMPRESSED`。** **PG 用两个位标记一个值的三种形态**（**普通 / 压缩 / 外置**），**取值时按标记决定怎么解**。**Stage 3 的 `PartitionedParamStatus` 是同一形态**——**「同一逻辑值有多种物理表示，状态要能被查」**。

**「用 `locals()` 打配置」在主核里是做不到的**——**C 里没有 `locals()`**。**主核要打印配置，得显式维护一个「参数 → 值」的数组**——**这就有了「文档与实现不同步」的风险**。**这是「用动态语言写基础设施」的一个具体代价**，**而 DeepSpeed 用一行代码消除了它**。

**而有一处主核明显更强：「状态转换要有明确的触发条件与观测」。** **PG 有 `pg_stat_progress_vacuum` 能看整理进度**；**DeepSpeed 的 `_swap_in_sub_group_to_flat_buffer` 只有 `print_rank_0` 的日志**——**「进展可观测」上主核更成熟**。

**「预取桶」这个概念在主核里也有对应：PostgreSQL 的 `effective_io_concurrency` 与预读。** **PG 会预读即将要用的数据页**，**避免逐页等待 IO**。**Stage 3 的 `prefetch_bucket_size` 是同一思想**——**「在用到之前就把数据准备好」**。

对 agent 工程最直接的价值有五条。其一，**「按需聚合-使用-释放」**：agent 的大模型权重可以照此按需加载。其二，**「小到不值得处理的，就直接处理」**：agent 的碎片化缓存不要过度切分。其三，**「资源驻留状态要显式枚举」**：agent 的缓存状态不能是二元判断。其四，**「预取：在用到之前准备好」**：agent 的工具结果与模型权重可预取。其五，**「长期运行后的碎片要能整理」**：agent 的长期状态存储要定期整理。
