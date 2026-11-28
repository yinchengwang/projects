---
project: llama.cpp
feature: backend-sched
title: 后端调度器
page_type: feature
schema_version: 1
refs:
  - path: ggml/src/ggml-backend.cpp
    symbols: [ggml_backend_sched, ggml_backend_sched_split, ggml_backend_sched_alloc_splits, ggml_backend_sched_compute_splits]
---

# 后端调度器

## 一句话职责

把一张计算图切成若干段，每段交给一个后端执行，并在段与段之间搬运数据——让同一份模型代码能在 CPU、CUDA、Metal、Vulkan 上跑。

## 机制是什么

**「同一个计算图要能在不同硬件上跑」**——这是 ggml 存在的根本理由。**llama.cpp 的卖点就是「一个二进制在任何设备上都能跑」**：**Mac 用 Metal、Linux 用 CUDA 或 Vulkan、Windows 用 Vulkan、树莓派用 CPU**。

**但计算图不是为某一个硬件手写的**——**它是通用的**（`ggml_mul_mat` 不知道自己要跑在哪儿）。

**于是需要一层「图分割」**：

1. **决定每个节点归哪个后端**；
2. **按后端把图切成若干连续的段**（split）；
3. **为每段分配内存**；
4. **执行时，段与段之间要传数据**（上一个后端算出来的结果，搬到下一个后端要的设备上）。

**第四步是性能的关键**。**如果一段图的输出要给下一段用，而两段在不同设备上，就必须做一次「设备间拷贝」**——**而设备间拷贝（尤其是 PCIe）是极慢的**。

**所以「切分」的目标是「让尽量多的节点留在同一个后端上，减少切换次数」**。

**但这里有个矛盾**：**如果模型里有一小部分运算只能跑在 CPU（比如某种不支持 GPU 的算子），那图就被强行切成两段，中间要拷贝整个张量**。

**ggml 的解法是「把这类节点提升到别的后端算」**——**这就是 `op_offload` 字段的用途**。

## 怎么实现的

**`ggml_backend_sched` 结构体是整个调度的状态中心**：

```c
struct ggml_backend_sched {
    bool is_reset;
    bool is_alloc;
    int n_backends;
    ggml_backend_t backends[GGML_SCHED_MAX_BACKENDS];
    ggml_backend_buffer_type_t bufts[GGML_SCHED_MAX_BACKENDS];
    ggml_gallocr_t galloc;

    struct ggml_hash_set  hash_set;
    int                 * hv_tensor_backend_ids;
    struct ggml_tensor ** hv_tensor_copies;
    bool                * hv_tensor_requires_copy;

    int * node_backend_ids;
    int * leaf_backend_ids;
    int * prev_node_backend_ids;
    int * prev_leaf_backend_ids;

    struct ggml_cgraph graph;
    struct ggml_backend_sched_split * splits;
    int n_splits;
    int splits_capacity;

    int n_copies;
    int cur_copy;
    int next_copy;
    ggml_backend_event_t events[GGML_SCHED_MAX_BACKENDS][GGML_SCHED_MAX_COPIES];
    ...
    bool op_offload;
    ...
};
```

**几个关键字段值得逐一读**：

**`hv_tensor_copies` 与 `hv_tensor_requires_copy`**——**「每个张量在每个后端上的副本」与「是否需要拷贝」**。**这是「一份计算图要在多设备上跑」的根本数据结构**：**同一个张量可能需要在多个后端各有一份，因为不同的 split 要读它**。

**`node_backend_ids` 与 `leaf_backend_ids`**——**每个节点、每个叶子被分配到哪个后端**。**分配结果是「一个 id 数组」**。

**`prev_node_backend_ids` / `prev_leaf_backend_ids`**——**上一轮分配的备份**。**为什么要备份？** **因为「重新分配」可能是错的，要能回退**。**这与 sglang 的「shared read ends 要能退化到全屏障」是同一类「保守回退」的设计**。

**`n_copies` / `cur_copy` / `next_copy` 与 `events[][]` 是「流水线并行」**——注释写「pipeline parallelism support」。**每个后端有多个「副本槽位」，`cur_copy` 与 `next_copy` 是双缓冲式的轮转**。**这让「一个后端算 split N 的同时，可以准备 split N+1 的输入」**。

**「双缓冲」这个手法在数据库与推理里都在用**——**主核的 buffer pool 的「当前页 / 空闲页」双链就是同一结构**。

**`op_offload` 是「算子卸载」开关**——**开启后，不被支持的张量会被搬到 CPU 算**。**这是「优先用 GPU，实在不行用 CPU」的兜底策略**。

**`galloc` 是「图分配器」**——**调度器持有一个图分配器，负责给各 split 分配中间张量的内存**（见 [b02](b02-alloc-pool.md)）。

**`callback_eval` / `callback_copy` / `callback_realloc` 三个回调**——**分别是「执行时」「拷贝时」「重分配时」的通知钩子**。**这让上层（llama.cpp 本体）能观测调度器的行为**。

**`prefetch_events[]` 与 `ggml_backend_sched_prefetch_inputs`**——注释写「inputs of the next split read from the backend of the current split before it computes」。**这是「预取」：在当前 split 还在算的时候，提前把下一个 split 要读的输入从别的后端拉过来**。

**「预取」是这段调度器里最精细的优化**——**它把设备间拷贝与计算重叠起来**。**因为拷贝是 PCIe 带宽受限的、计算是算力受限的，两者重叠就能把拷贝时间藏起来**。

**`debug_realloc` 与 `graph_size` / `prev_graph_size`**——注释引用了 PR #17617，**说明「图大小变化导致的重分配」是一个被专门跟踪的问题**。**图的形状变了，之前的内存布局就失效了**。

**分段的结构 `ggml_backend_sched_split` 记录「一段图用哪个后端、从哪个节点到哪个节点」**。

## 关键取舍

**源码事实：** `ggml_backend_sched` 含 `n_backends` / `backends[]` / `bufts[]` / `galloc` / `hash_set` / `hv_tensor_backend_ids` / `hv_tensor_copies` / `hv_tensor_requires_copy` / `node_backend_ids` / `leaf_backend_ids` / `prev_node_backend_ids` / `prev_leaf_backend_ids` / `graph` / `splits` / `n_splits` / `n_copies` / `cur_copy` / `next_copy` / `events[][]` / `op_offload` / `graph_size` / `prev_graph_size` / `debug_realloc` / `prefetch_events[]`。

**源码事实：** 公共函数含 `ggml_backend_sched_new` / `ggml_backend_sched_reserve` / `ggml_backend_sched_split` / `ggml_backend_sched_alloc_splits` / `ggml_backend_sched_compute_splits` / `ggml_backend_sched_set_tensor_backend`。

**架构推论：** 「图分割」是**「把设备异构性表达在计划层」**。**这与数据库的「执行计划决定数据在哪个节点处理」完全同构**——**PostgreSQL 的并行查询把查询切给多个 worker，切分逻辑在计划器里**。**两者的共同点是「切分的目标都是让每个片段在本地完成，减少跨节点搬运」**。

**架构推论：** 「算子卸载（`op_offload`）」是**「用通用性换性能」的兜底**。**它保证「任何图都能跑」，代价是「一旦触发就慢」**。**这与数据库的「某个索引类型不可用时退化成顺序扫描」是同一形态**——**「永远有路可走，但那条路可能很慢」**。

**架构推论：** 「`prev_node_backend_ids` 备份」是**「保守回退」的设计**。**重新分配后端可能破坏已有的正确性假设**，**所以保留上一轮的分配结果以便回退**。**主核的事务恢复也有同类机制**——**「保存旧状态以便回滚」是所有需要容错的系统的共同手法**。

**架构推论：** 「预取把拷贝与计算重叠」是**「用并发掩盖串行成本」**的典范。**PCIe 拷贝耗时几毫秒，如果不重叠就是纯损耗**；**预取把它挪到当前 split 的计算时间里**。**主核的「预读页」与「异步刷盘」是同一思路**——**「IO 与计算重叠」是所有存储系统的基本优化**。

**架构推论：** 「双缓冲式的 `cur_copy` / `next_copy`」是**「用两份资源换流水线」**。**这与主核 buffer pool 的「当前 / 空闲双链」是同构的**——**「准备下一份的同时用着这一份」**。

**架构推论：** 「多副本 + 事件」是**「流水线的同步原语」**。**`ggml_backend_event_t` 是后端提供的事件对象**——**「这一段算完了」的信号**。**这与 vllm 的 `SharedReadEnds` 是同一类问题的不同实现**（vllm 在软件层做共享读取屏障，llama.cpp 在设备层用事件）。

**架构推论：** 「`graph_size` 变化触发重分配」是**「形状变化打破缓存」**的具体表现。**llama.cpp 的图本来是固定的，但输入长度可变（不同 prompt），所以图大小会变**——**这迫使调度器必须能重新分配内存**。**「可变输入 vs 固定图」是所有推理引擎都要面对的矛盾**。

对 agent 工程最直接的价值有五条。其一，**「切分目标是减少切换次数」**：agent 的多设备部署若把模型切成多段，**段数就是拷贝次数**。其二，**「算子卸载兜底」**：agent 的自定义算子若某设备不支持，要有 CPU 兜底。其三，**「预取把拷贝与计算重叠」**：agent 的跨机推理必须做预取，否则带宽就是瓶颈。其四，**「保守回退」**：agent 的资源重新分配失败时要能退回上一轮。其五，**「形状变化打破缓存」**：agent 的 prompt 长度可变，**内存布局必须能重排**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched` | 调度器状态中心 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched_split` | 一段图的后端与节点范围 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched_alloc_splits` | 给各段分配内存 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched_compute_splits` | 依次执行各段 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched_set_tensor_backend` | 指定某个张量所在后端 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched_new` / `ggml_backend_sched_reserve` | 构造与容量预留 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched` 的 `hv_tensor_copies` | 每张量在各后端的副本 |
| `ggml/src/ggml-backend.cpp` | `ggml_backend_sched` 的 `events[][]` | 流水线并行的事件 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：ggml/src/ggml-backend.cpp](https://github.com/ggml-org/llama.cpp/blob/master/ggml/src/ggml-backend.cpp)
- [GGML 后端接口说明](https://github.com/ggml-org/ggml)
- [llama.cpp 的 CUDA 后端](https://github.com/ggml-org/llama.cpp/tree/master/ggml/src/ggml-cuda)

## 与主核 / AI 的关系

llama.cpp 的后端调度器与主核（多模态数据库内核）在「**一份计算要在多种硬件上跑，且硬件边界会切开计算**」这个问题上高度同构。**主核没有 GPU 后端，但它的「存储层 / 执行层」边界造成的切分问题一模一样**。

**「图分割」对应主核的「执行计划里的算子分层」。** **PostgreSQL 的执行计划是一棵算子树**——`Seq Scan` → `Hash Join` → `Aggregate`，**每个节点在哪个后端跑是确定的**。**而 PostgreSQL 有一个与 ggml 几乎一模一样的概念：`postgres.c` 里的「计划节点之间要传 tuple」**。

**「段间要搬数据」对应主核的「算子之间要传元组」。** **PostgreSQL 的 `ExecProcNode` 就是「上一个节点把 tuple 交给下一个节点」**。**差别在于：PG 的元组传的是「一个 tuple」，ggml 传的是「一个完整张量」**——**所以 ggml 的段间拷贝代价高得多**。

**这引出一个有意思的推论：主核的「逐行流过」在数据移动上其实更优。** **PostgreSQL 的一次 `Hash Join` 传的是几百万个 tuple（每个几十字节），但它们是连续流过的；llama.cpp 的一次跨设备段间拷贝传的是整个张量（可能几百 MB）**。**「流式 vs 批量」的差别在异构场景下被放大了**。

**但两边在「异构切分」这个核心问题上给出了一致的答案：切分点应该选在数据量最小的位置。** **PostgreSQL 的并行查询把切分放在「表的行范围」上**（每个 worker 扫一段行）**，**切分点的数据量是可控的**；**ggml 的切分点在算子之间**（**一个张量一个边界**）。

**「算子卸载兜底」对应主核的「某个索引类型不可用时退化」。** **PostgreSQL 在 `enable_indexscan = off` 时退化成顺序扫描**——**「永远有路可走，但那条路可能很慢」**。**llama.cpp 的 `op_offload` 是同一形态**，**而且它更极端：不是「关掉一个优化」，而是「把一整个节点搬到 CPU」**。

**「保守回退（`prev_node_backend_ids`）」对应主核的「执行失败后的事务回滚」。** **PostgreSQL 在一条语句出错时，会把已经产生的副作用（临时表、缓冲区修改）回滚**；**llama.cpp 在重新分配后端后发现不对，要退回上一轮的分配**。**「保留旧状态以便回滚」是所有需要容错的系统的共同手法**。

**「预取把拷贝与计算重叠」在主核里有更成熟的对应：`effective_io_concurrency` 与 `readahead`。** **PostgreSQL 的预读（`readahead`）与 `posix_fadvise` 都在做同一件事：把 IO 提前发起，让它与查询处理重叠**。**llama.cpp 的 `prefetch_events` 是设备间版本**——**「提前把下一个 split 要读的数据从别的设备拉过来」**。

**「双缓冲式的 `cur_copy` / `next_copy`」对应主核 buffer pool 的「当前页 / 空闲页双链」。** **PostgreSQL 的 `BufferDesc` 有 `content` 与 `io_done` 两个状态位，配合 `StrategyReadCompleted` 的「先标记已读、后真正可用」的乱序读机制**——**这与 llama.cpp 的多副本 + 事件是完全同构的「乱序完成 + 顺序消费」模式**。

**「可变输入导致图大小变化」对应主核的「计划缓存因统计信息变化而失效」。** **PostgreSQL 的 plan cache 在 `relpages` 变化后要重新规划**；**llama.cpp 在 prompt 长度变化后要重排内存**。**两边都是「输入形态的变化会打破按某种形状做的优化」**。

**而有一处主核领先：llama.cpp 的调度器没有「成本模型」。** **PostgreSQL 的优化器会估算「这个计划要扫多少页、多少 IO、多少 CPU」，再在候选计划里挑最优**；**llama.cpp 的切分只按「哪些后端支持这个算子」来分，没有「哪个切法更省」**。**这正是「解释器式切分」与「优化器式切分」的差别**——**主核在异构资源管理上做得更深**。

对 agent 工程最直接的价值有五条。其一，**「切分目标是减少切换次数」**：agent 的多设备部署若把模型切成多段，段数就是拷贝次数。其二，**「算子卸载兜底」**：agent 的自定义算子若某设备不支持，要有 CPU 兜底。其三，**「预取把拷贝与计算重叠」**：agent 的跨机推理必须做预取，否则带宽就是瓶颈。其四，**「保守回退」**：agent 的资源重新分配失败时要能退回上一轮。其五，**「形状变化打破缓存」**：agent 的 prompt 长度可变，内存布局必须能重排。
