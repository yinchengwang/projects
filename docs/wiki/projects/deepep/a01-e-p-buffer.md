---
project: deepep
feature: e-p-buffer
title: EPBuffer 初始化：专家并行通信缓冲的三段内存
page_type: feature
schema_version: 2
refs:
  - path: deep_ep/buffers/ep.py
    symbols: [EPBuffer, get_buffer_size_hint, num_lb_bytes]
  - path: csrc/buffers/ep.hpp
    symbols: [num_buffer_bytes, num_lb_buffer_bytes, num_workspace_bytes, lb_storage, calculate_buffer_size]
  - path: csrc/kernels/comm/context.cpp
    symbols: [num_workspace_bytes, symmetric::alloc, ncclCommWindowRegister, buffer_multimem]
  - path: csrc/kernels/comm/api.hpp
    symbols: [Context, num_gpu_buffer_bytes, main_context, set_barrier_signals]
  - path: deep_ep/include/deep_ep/layout/ep/workspace.cuh
    symbols: [EPSignals, EPWorkspaceLayout, get_num_bytes, barrier_signals]
  - path: deep_ep/buffers/allocator.py
    symbols: [BufferAllocator, materialize, swap_tensors]
---

# EPBuffer 初始化：专家并行通信缓冲的三段内存

## 先讲个场景

你要在一个八卡 NVLink 节点上跑 MoE 训练。每个 rank 手里有一批 token，每批 token 的 top-k 专家散落在全部 rank 上，于是每一层的前向都要做一次全对全：把 token 按专家归属送到目标 rank（dispatch），专家算完再原路收回（combine）。第一次写这段代码的人通常会先盯着通信内核，觉得难点在搬运本身。真正先把你拦住的其实是更前面的一步：**你得先向系统要一块内存，而且这块内存必须所有 rank 都能直接寻址**。

这里有一个反直觉的约束：GPU 的显存分配是进程私有的。你 `torch.empty` 一块显存，另外七个 rank 拿到的虚拟地址完全不同，NCCL 的窗口注册也注册不到一块"大家地址一样"的区域。可 dispatch 的内核逻辑是"我把 token 写到对端 rank 的第 k 个槽位"，如果各 rank 的槽位地址不一致，内核里每写一个字节都要多一次地址换算，或者退化成消息传递——那就没有 NVLink 直写这回事了。

所以初始化这一步要谈的不是"分配多少显存"，而是**一块在所有 rank 上虚拟地址相同的对称内存，以及它内部怎么切段**。DeepEP 的 `EPBuffer` 把这件事收进一个构造函数：你给它一套 MoE 参数（每个 rank 最多多少 token、hidden 多宽、top-k 多少），它算出要多少字节，向 NCCL 要一块对称内存，注册窗口，切出三段区域，再把其中一段包装成一个普通的 `torch.Tensor` 交回给你。

"三段"是这一页的主线。它们不是三块独立申请的内存，而是同一块对称内存里的三个连续区间：最前面是**信号区**（workspace，放 barrier 计数器、各 rank 收发计数、通道尾指针这些跨 rank 可见的同步量），中间是**数据区**（dispatch 与 combine 共用的收发缓冲），最后是**负载均衡区**（LB buffer，红专家权重与梯度的交换场地）。三段共用同一个窗口、同一个基址，只是偏移不同。理解了这个切法，你才能回答后面那些问题：为什么数据区只要 `max(dispatch, combine)` 而不是两者相加，为什么 LB 区能零拷贝变成一个张量，以及为什么改容量必须集体重分配。

## 一句话职责

`EPBuffer.__init__` 先用 `calculate_ep_buffer_size` 把 MoE 参数折成一个 2 MB 对齐的字节数，再让 C++ 侧把「2 MB 对齐的 workspace + 数据区 + LB 区」凑成一块对称内存、注册成一个 NCCL 窗口，把窗口基址当作 workspace、其后当作数据区、数据区尾段 `narrow` 成 `lb_storage` 交回 Python，最后用一次 `torch.cuda.synchronize` 加一次进程组 barrier 宣布这块内存对所有 rank 可见。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实事故：

1. **跨 rank 同址寻址**。对称内存要求每个 rank 上同一逻辑偏移对应同一个虚拟地址，这样内核里 `dst = base + offset` 才能一次性算准，不必查表。`Context` 通过 `ncclCommWindowRegister` 把整块对称内存注册成一个窗口，再用 `ncclGetLsaDevicePointer` 取到本 rank 视角下的基址；所有 rank 拿到的基址是同一个数值。数据区、LB 区都从这个基址加分偏移得到，所以三段天然同址。

2. **两阶段通信共用一块缓冲**。dispatch 是"发出去"，combine 是"收回来"，两者在时间上不重叠（同一层里先后发生），所以没必要各给一块。容量算法取 `max(dispatch_bytes, combine_bytes)`：谁的布局更大就按谁给，另一阶段复用同一片字节。这一条在多阶段流水线里会失效，代码也没打算支持它。

3. **同步量与数据量分开**。barrier 计数器、每个 rank 的收 token 计数、每个通道的尾指针，这些东西的生命周期、访问模式、可见性要求跟 token 字节完全不同：前者要跨 rank 原子读写、要被 host 侧轮询、要在每轮开始时清零；后者是纯搬运。混在一块会把两类访问踩在同一个 cache line 上，也会让"清零"变成清掉数据。所以信号被单独辟成 workspace 段，数据区从它后面开始。

### 它不解决什么

- **不解决容量估计的准确性**。`calculate_ep_buffer_size` 用的是上界：`num_topk` 传 0 时按 32 算，combine 在关闭多次归约时按"每个 rank 都可能收到 `max_tokens × topk` 条"估算。真实路由分布比这均匀，所以给的内存通常有富余。它保证的是"不溢出"，不是"够省"。
- **不解决多阶段并发**。三段共用一块对称内存、数据区 dispatch 与 combine 复用，前提是同一时刻只有一个阶段在跑。想让 dispatch 与 combine 流水重叠，得自己开两个 buffer。
- **不管 token 张量的生命周期**。它只给你缓冲区和 `lb_storage`；dispatch 返回的 `recv_x` 是每次调用新建的张量，跟这块对称内存不是一回事。
- **不做负载均衡决策**。LB 区只是场地，红专家映射怎么算、权重什么时候预取，是 `lb_get_redundancy_mapping`、`lb_prefetch_weights` 那几条路径的事。

### 上下游是谁

- **上游**：调用方持有 `dist.ProcessGroup`；`comm.get_nccl_comm_handle(group)` 负责给出一个 NCCL communicator（复用 PyTorch 的或自建，那是另一页的事）；`_C.calculate_ep_buffer_size` 给出字节数。
- **下游**：`comm::Context` 是真正持有对称内存和窗口的对象；`EPSignals` 是 workspace 段的结构体视图；dispatch / combine 内核拿 `context->buffer` 与 `context->workspace` 两个裸指针干活。
- **邻居**：`BufferAllocator` 先在 meta 设备上排好 LB 张量的形状与偏移，等 `lb_storage` 出现后一次性 `materialize`；`BufferBase` 管 `explicitly_destroy` 与 `destroy()` 的生命周期，也提供 `print_memory_usage` 把三段各自的 GiB 数打出来。

<figure class="wiki-viz" data-viz="ep-segment-layout" data-kind="struct-layout" data-title="一块对称内存里的三段：workspace 22 MiB、数据区 num_bytes、LB 区 num_lb_bytes 的地址边界"></figure>

## 数据结构长什么样

### 三段的地址边界

C++ 的 `EPBuffer` 类注释只有一行，就是布局本身：`[Workspace, dispatch/combine buffer, LB buffer]`。三个成员分别记住后两段的长度：`num_buffer_bytes`（数据区，必须大于 0 且是 2 MB 的整数倍）、`num_lb_buffer_bytes`（LB 区，可以为 0，同样要 2 MB 对齐）。workspace 的长度不进成员，因为它由结构体大小唯一决定：

```cpp
const auto num_workspace_bytes = math::align<int64_t>(
    layout::EPWorkspaceLayout::get_num_bytes(), kNumAllocationAlignmentBytes);
```

`get_num_bytes()` 就是 `sizeof(EPSignals)`。也就是说 workspace 的大小**不是**配置项，你把 rank 数、专家数改了它也不变——它按上限预留。

### EPSignals 里装了什么

`EPSignals` 用 `alignas(kNumRDMAAlignmentBytes)`（64 字节）对齐，字段顺序是有讲究的：

| 字段 | 类型 | 用途 |
|---|---|---|
| `barrier_signals` | `BarrierSignals` | 两级 barrier 的计数器与相位信号 |
| `notify_reduction` | `int64_t[1024 + 2048]` | dispatch 通知阶段的归约槽 |
| `scaleup_rank_expert_count` | `int64_t[2][1024 + 2048]` | 每 scaleup rank / 每专家的到达计数，双缓冲 |
| `scaleup_atomic_sender_count` | `int[1024]` | scaleup 段的原子发送计数 |
| `scaleout_rank_expert_count` | `int[2][1024 + 2048]` | 每 scaleout rank / 每专家的到达计数 |
| `scaleout_channel_signaled_tail` | `int64_t[1280][1024]` | 每通道对每 scaleout rank 的已发尾指针 |
| `channel_scaleup_tail` | `int[1280][1024]` | 每通道对每 scaleup rank 的尾指针 |
| `lb_chunk_idx_counter` | `int` | LB 权重搬运时全局领块的原子计数 |
| `lb_prepare_signals` | `LBPrepareSignals` | LB 规划阶段的路由计数与偏移 |

两张 `1280 × 1024` 的表是体积主力：`int64` 那张 10 MiB，`int` 那张 5 MiB。`LBPrepareSignals` 里还有四张 262144 项的 `int` 表和一张 `[2][262144]` 的表，合计 6 MiB 出头。加起来约 21 MiB，再按 2 MB 向上对齐成 **22 MiB**。

这解释了 workspace 的一个尴尬性质：**它在小配置下比数据区还大**。一个八卡、hidden 7168、每 rank 128 token 的典型配置，数据区算下来是 16 MiB，而 workspace 固定 22 MiB。信号区按上限预留换来了"改专家数不用重新设计内存布局"，代价是任何规模都要先付这二十几兆。

### 数据区的大小从哪来

数据区不含任何信号，纯粹是 token 槽位的二维数组：**每个 rank 一份、每份 `num_max_tokens_per_rank` 个 token 槽**。单 token 的字节数由 `layout::TokenLayout` 算，它的公式是把三段各自向 32 字节（TMA 对齐）抹平、加起来再向 64 字节（RDMA 对齐）抹平：

```cpp
const auto num_data_bytes = math::align<int>(
    math::align(num_hidden_bytes, kNumTMAAlignmentBytes) +
    math::align(num_sf_bytes, kNumTMAAlignmentBytes) +
    math::align(num_metadata_bytes, kNumTMAAlignmentBytes), kNumRDMAAlignmentBytes);
```

- `num_hidden_bytes` 是 `hidden × elem_size`，dispatch 用 bf16（2 字节）或 FP8（1 字节），combine 恒用 bf16；
- `num_sf_bytes` 只在 FP8 dispatch 时非零，是 `ceil_div(hidden, 32) × 4`，即每 32 个元素一个 FP32 缩放因子；
- `num_metadata_bytes` 是 top-k 索引与权重的定长尾巴，dispatch 还多带 `1 + num_topk` 个 int（源 rank 与源 token 下标），combine 不带。

`BufferLayout` 再把它乘成 `num_ranks × num_max_tokens_per_rank × per_token`。所以数据区的粒度是"token 槽"，不是"字节数"——你没法只要 3.5 个 token 的空间。

### 单 token 布局的四个字段

`TokenLayout` 只有四个有意义的量：`num_hidden_bytes`、`num_sf_bytes`、`num_topk`、`with_metadata`，外加一个 `base` 指针。这四个量决定了 `get_num_bytes` 的结果，也决定了一个 token 槽内部的分区次序——hidden 字节在最前，缩放因子跟在后面，元数据尾巴压在末尾：

| 字段 | 归谁 | 何时非零 | 占多少 |
|---|---|---|---|
| `num_hidden_bytes` | dispatch 与 combine 都要 | 恒非零 | `hidden × elem_size` |
| `num_sf_bytes` | 只有 FP8 dispatch | `use_fp8_dispatch` 为真 | `ceil_div(hidden, 32) × 4` |
| top-k 索引与权重 | 两者都带 | 恒非零 | `num_topk × (4 + 4)` |
| 源 rank 与源 token 下标 | 只有 dispatch 带 | `with_metadata` 为真 | `(1 + num_topk) × 4` |

关键是最后一行：`with_metadata` 只控制那 `(1 + num_topk)` 个 int，而 top-k 索引与权重是**无条件**存在的。所以 combine 布局并不是"没有元数据"，而是"少一段元数据"。

### 谁持有谁

Python 侧的 `EPBuffer` 有两个引用字段：`runtime`（`_C.EPBuffer` 的 pybind 对象）和 `context`（`runtime.context`）。C++ 侧 `EPBuffer` 自己持有 `std::shared_ptr<comm::Context> context`，同时基类 `BufferBase` 有一个 `main_context`，构造时 `main_context = context` 让两者指向同一个 `Context`。`Context` 才是那个握着 `symmetric_memory`、`window`、`workspace`、`buffer` 的对象。

`lb_storage` 是 `EPBuffer` 的另一个成员，类型是 `torch::Tensor`。它不是独立分配的，而是从 `context->buffer` 上 `from_blob` 出来再 `narrow` 的**视图**。

<figure class="wiki-viz" data-viz="ep-owner-chain" data-kind="graph-relate" data-title="Python EPBuffer、C++ EPBuffer、Context 与 lb_storage 的持有链，以及 main_context 与 context 的同指关系"></figure>

## 怎么实现的

### 第一步：Python 侧先要 communicator，再决定要不要算字节数

`EPBuffer.__init__` 的头几行只做三件事：记住 `group`、`rank_idx`、`num_ranks`，记住四个布尔开关（`allow_hybrid_mode`、`allow_multiple_reduction`、`prefer_overlap_with_compute`、`deterministic`），然后取 communicator：

```python
self.nccl_comm_handle = comm.get_nccl_comm_handle(group)
```

communicator 必须先于字节数拿到，因为容量算法要问它要拓扑：物理上有几个 NVLink rank、几个 RDMA rank，逻辑上 hybrid 模式把世界切成 `scaleout × scaleup` 还是把 scaleup 撑成整个世界。拿不到拓扑就不知道数据区要开几份。

### 第二步：num_bytes 的两条来路

`num_bytes` 有两种给法，代码里是一个 `if`：

```python
if num_bytes is None:
    num_bytes = _C.calculate_ep_buffer_size(
        self.nccl_comm_handle.get(),
        num_max_tokens_per_rank, hidden, num_topk, use_fp8_dispatch,
        allow_hybrid_mode, allow_multiple_reduction)
```

显式给字节数的路径要求你自己负责 2 MB 对齐；算出来的路径则天然对齐，因为 `calculate_buffer_size` 最后一步就是 `align(max(dispatch, combine), kNumAllocationAlignmentBytes)`。注释把这句写在了计算之前：「already 2 MB-aligned from hint functions / calculate_ep_buffer_size」。同一个算法也通过静态方法 `get_buffer_size_hint` 暴露出去，供调用方在不构造 buffer 的前提下先问一个推荐值。

### 第三步：calculate_buffer_size 的五步换算

这个函数是整条容量链的核心，五步：

1. **参数校验**。`num_max_tokens_per_rank > 0`、`hidden > 0`，外加一条容易忽略的断言：`ceil_div(hidden, 32) * sizeof(float) <= hidden`。它在保证 FP8 的缩放因子永远塞不进 hidden 之外——缩放因子是按 32 元素一个、每个 4 字节算的，占比 1/8，只要 hidden 不小于 32 就成立，但断言把它写成了显式前提。
2. **top-k 兜底**。`num_topk = num_topk == 0 ? 32 : num_topk`，注释说明理由：「there are lots of kNumTopk <= 32 restrictions, so we use 32 to calculate token size」。传 0 表示"我不知道"，那就按最坏情况 32 预留。
3. **拓扑三件套**。`get_physical_domain_size` 拿 `(num_rdma_ranks, num_nvl_ranks)`，`get_logical_domain_size` 拿 `(num_scaleout_ranks, num_scaleup_ranks)`，再判 `is_scaleup_nvlink = num_scaleup_ranks == num_nvl_ranks`。最后这个布尔量决定了"scaleup 段要不要单独的发送缓冲"：如果 scaleup 域正好是一个 NVLink 域，同一份数据可以靠 LSA 直写，就不必留发送副本。
4. **dispatch 与 combine 各算一遍**。
5. **取大再对齐**。`align(max(num_dispatch_bytes, num_combine_bytes), 2 MB)`。

### 第四步：dispatch 段的两种布局

`get_dispatch_buffer_size` 先按 `elem_size`（FP8 为 1、bf16 为 2）和 `num_sf_packs`（FP8 时 `ceil_div(hidden, 32)`，否则 0）造出 token 布局，然后分两条路：

- **直连（`num_scaleout_ranks == 1`）**：发送布局的 rank 数是 `is_scaleup_nvlink ? 0 : 1`，接收布局是 `num_ranks` 份。也就是说纯 NVLink 域里发送段长度为 0——不需要中转副本，直接写对端；跨节点时才留一份自己的发送缓冲。
- **混合（多节点）**：三段首尾相接，`scaleup_recv`（`num_scaleup_ranks` 份）、`scaleout_send`（1 份）、`scaleout_recv`（`num_scaleout_ranks` 份，每份 `num_max_tokens_per_rank + kNumMaxChannels` 个槽）。最后那个 `+ kNumMaxChannels` 是通道转发用的额外槽位，`kNumMaxChannels` 在 `EPBuffer` 里由 `kNumMaxChannelsPerSM × kNumMaxSMs` 定成 1280。

### 第五步：combine 段为什么可能比 dispatch 段大

combine 的 token 布局不带 metadata（`with_metadata` 为假），单 token 反而更小；但它要多留接收份数：

```cpp
const auto num_tokens_in_layout = allow_multiple_reduction ? std::min(num_ranks, num_topk) : num_topk;
```

关闭多次归约时，一个 rank 最多可能收到 `num_ranks × num_topk × max_tokens` 条，所以发送布局的槽数乘上 `num_topk`。打开多次归约时按 `min(num_ranks, num_topk)` 份算。**这就是"允许多次归约"这个词的真实含义：它牺牲一点精度（同一份贡献被分几次归约），换回一块小得多的缓冲。**

对典型配置（八 rank、hidden 7168、bf16、top-k 8、每 rank 128 token、单机 NVLink），单 token 的 dispatch 布局是 `14464` 字节（14336 数据 + 128 元数据，向 64 对齐），combine 是 `14400` 字节。dispatch 总计 `8 × 128 × 14464 = 14811136`，combine 总计 `8 × 128 × 14400 = 14745600`，取大者再向 2 MB 对齐得到 `16 MiB`。

这里有一个容易被误读的地方，值得单独拆开：**两阶段只差 65536 字节，但对齐吃掉了 1966080 字节**。14811136 之外那一个 2 MB 台阶不能算到"两个阶段不一样大"头上——就算两者完全相等，只要它们的值不落在 2 MB 网格上，照样要补齐到下一个边界。**真正的浪费来自"槽位粒度太粗 + 2 MB 网格"这两件事叠加，而不是来自 dispatch 与 combine 的差异**。反过来说，如果你把 `max_tokens` 调小一档、让总量刚好跌破 2 MB 边界，那一个台阶就省下来了——这才是容量调优时唯一值得动的旋钮。

### 第六步：进 C++，先断言再对齐

`_C.EPBuffer` 的构造函数第一件事是两条断言：`num_buffer_bytes > 0` 且是 `kNumAllocationAlignmentBytes`（2 MB）的整数倍；`num_lb_buffer_bytes >= 0` 且同样对齐。这两个断言挡住的是"调用方自己传字节数时忘了对齐"——对称内存的物理分配粒度就是 2 MB 级别，`symmetric::alloc` 里还有一层同样的断言，但那已经太晚：那时你只知道失败，不知道是哪个参数错了。

然后算 workspace 长度并向上取整到 2 MB。注意这里取整的是 `sizeof(EPSignals)` 而不是某个配置值，所以 22 MiB 这个数字对所有 EP 配置都一样。

### 第七步：Context 构造，一块 VA 全 rank 同址

`std::make_shared<comm::Context>` 收到的是六个长度参数：`num_workspace_bytes`、`num_buffer_bytes + num_lb_buffer_bytes`（数据区与 LB 区在这里就**合并成一个长度**了，C++ 侧再没有"它们是两块"的概念）、`num_rdma_storage_bytes = 0`、`use_cpu_rdma_storage = true`，以及 `allow_hybrid_mode`、QP 数、超时。`Context` 里发生的事按顺序是：

1. 断言三个长度都对齐，算 `num_gpu_timeout_cycles = num_gpu_timeout_secs × 时钟频率`；
2. 复用传进来的 NCCL communicator，`ncclCommQueryProperties` 查属性，`ncclDevCommCreate` 建 device communicator（其中 GIN 的信号数按 `num_ranks + 2 × 2` 预留，多出来的 4 个给自定义 RDMA barrier）；
3. 从 `ncclTeamLsa` 拿到本地的 NVLink 域大小与自己的域内下标，推出 `num_rdma_ranks = num_ranks / num_nvl_ranks`，并断言 `rank_idx == rdma_rank_idx × num_nvl_ranks + nvl_rank_idx`；
4. 按 `allow_hybrid_mode` 决定逻辑域：开启时 `scaleout = num_rdma_ranks`、`scaleup = num_nvl_ranks`，关闭时 `scaleout = 1`、`scaleup = num_ranks`；再判 `is_scaleup_nvlink`；
5. `main_context == nullptr` 时自己申请对称内存：`symmetric::alloc(workspace + 数据区 + LB, 0, ...)`。RDMA storage 长度为 0，所以走的是 `GPUSymmetricMemory` 分支，底层就是 `ncclMemAlloc`；
6. 注册窗口：`ncclCommWindowRegister(comm, ptr, num_sym_bytes, &window, NCCL_WIN_STRICT_ORDERING)`。这一步是集体的，内部会做一次 bootstrap barrier，所以注释明确说"不需要额外显式 barrier"；
7. 取本 rank 视角的基址：`ncclGetLsaDevicePointer(window, 0, nvl_rank_idx, &workspace)`，然后 `buffer = advance_ptr(workspace, num_workspace_bytes)`；
8. 只有在自己申请内存的那个分支里才 `cudaMemset(workspace, 0, num_workspace_bytes)`——共享别人的 `Context` 时不能清，那会把别人的信号抹掉。

第 7 步是整页的关键一行：**workspace 和 buffer 的分界不是两次分配，而是一次指针算术**。`workspace` 是窗口基址，`buffer` 是基址加 workspace 长度，`lb_storage` 是基址加 workspace 长度加数据区长度。三段共享同一个 `ncclWindow_t`，也共享同一条 `NCCL_WIN_STRICT_ORDERING` 语义。

### 第八步：lb_storage = from_blob + narrow

C++ 里 `lb_storage` 的构造只有一行链式调用：

```cpp
lb_storage = torch::from_blob(
    context->buffer, {num_buffer_bytes + num_lb_buffer_bytes}, [context = context](void*) {},
    torch::TensorOptions().dtype(torch::kByte).device(torch::kCUDA)
).narrow(0, num_buffer_bytes, num_lb_buffer_bytes);
```

三个细节值得逐个说：

- **`from_blob` 的长度是两段之和**，不是 LB 区长度。先覆盖整块数据区加 LB 区，再用 `narrow` 从偏移 `num_buffer_bytes` 处截取 `num_lb_buffer_bytes` 个元素。这样写的唯一理由是 `narrow` 需要一个真实存在的父张量；直接 `from_blob` 到 `buffer + num_buffer_bytes` 也能做到，但那样父张量的所有权语义就落在裸指针上了。
- **删除器捕获了 `shared_ptr`**。`[context = context](void*) {}` 这个空删除器本身什么都不做，但它持有一份 `Context` 的强引用：只要 `lb_storage` 这个张量还活着，`Context` 就不会析构，底下的对称内存就不会被 `ncclMemFree` 掉。这是"张量比 buffer 活得久"这个场景的唯一护栏——`destroy()` 里也是先把 `lb_storage` 置空再释放别的东西。
- **dtype 是 `kByte`、设备是 `kCUDA`**。所以 `lb_storage` 在 Python 侧看到的是一个 `uint8`、长度为 `num_lb_buffer_bytes` 的一维张量，语义上是"一段字节区"，不是"一批张量"。把它切成张量是 `BufferAllocator` 的事。

<figure class="wiki-viz" data-viz="ep-lb-narrow" data-kind="array-segments" data-title="from_blob 覆盖数据区加 LB 区、再 narrow 出 lb_storage：偏移与长度关系"></figure>

### 第九步：host workspace 是第四段，但不进去

对称内存之外还有一块分配：

```cpp
CUDA_RUNTIME_CHECK(cudaMallocHost(&host_workspace, ...EPWorkspaceLayout::get_num_bytes(), cudaHostAllocMapped));
CUDA_RUNTIME_CHECK(cudaHostGetDevicePointer(&mapped_host_workspace, host_workspace, 0));
std::memset(host_workspace, 0, ...EPWorkspaceLayout::get_num_bytes());
```

`cudaHostAllocMapped` 拿到的是一块 pinned 内存，同时映射进设备地址空间，所以同一块字节有两个指针：CPU 侧 `host_workspace`、设备侧 `mapped_host_workspace`。用途是 dispatch 的 CPU 侧轮询：内核把到达计数写进设备可见的信号区，host 直接读这块 pinned 内存就知道收够了没有，不需要 `cudaMemcpy`。**它不是对称内存的一部分**——只有本进程能看见，也正因为如此它能被 host 直接读。

注意它的长度是 `sizeof(EPSignals)`，不是对齐后的 22 MiB：host 侧只要那几张计数表，不需要 2 MB 对齐。

### 第十步：LB 计划 materialize，swap_tensors 换掉 meta 占位

Python 侧在 `runtime` 建好之后才做这一步，顺序不能反——`materialize` 需要 `lb_storage` 这个真实张量：

```python
if lb_allocation_plan is not None:
    lb_allocation_plan.materialize(self.runtime.lb_storage)
```

`BufferAllocator` 的工作方式是：构造时先用 `torch.empty(shape, dtype=..., device='meta')` 造占位张量，每块按 2 MB 对齐记下偏移，累计出 `num_bytes`；`materialize` 时逐块 `storage.narrow(0, offset, nbytes).view(dtype).view(shape)`，再 `torch.utils.swap_tensors(tensor, value)` 把占位张量**原地换掉**。`swap_tensors` 而不是重新赋值，是为了让调用方手里那个引用自动变成真数据——你没有重新拿一次张量的机会。

这也是为什么构造函数的参数叫 `lb_allocation_plan_or_num_bytes` 而不是两个参数：传 `BufferAllocator` 时取 `plan.num_bytes` 当长度，并在构造前断言 `not plan.materialized`（一个计划只能落一次）；传整数时只留字节数，Python 侧不碰内容。Python 把 `num_lb_bytes` 记成 `self.num_lb_bytes`，`resize` 时用它做旧值。

### 第十一步：QP 数与 barrier，为什么初始化要等所有 rank

QP（queue pair）数是构造前算的：`num_allocated_qps == 0` 时按模式给默认值——hybrid 模式下 `check_fast_rdma_atomic_support()` 为真给 65、否则 129，非 hybrid 给 17。注释说明多出来的那个 QP 是给 notify warp 用的；C++ 侧还要再 `+ (num_rdma_ranks > 1 ? 1 : 0)`，理由写在注释里：「Reserve one dedicated QP for scale-out LB prepare so it never collides with dispatch/combine on comm stream」。**这是"一个数字背后有两处加一"的典型例子：Python 给基线，C++ 按拓扑补专用通道。**

构造函数最后三行是可见性：

```python
torch.cuda.synchronize()
group.barrier()
torch.cuda.synchronize()
```

两次 synchronize 夹一次 barrier，注释是「Call a barrier to ensure initialization visibility for all peers」。第一次 synchronize 保证本 rank 的 memset、窗口注册这些设备侧动作都完成了再进 barrier；barrier 保证所有 rank 都完成；第二次 synchronize 保证 barrier 返回后本 rank 看到的状态是新的。C++ 侧注释还补了一句更关键的：**不要在这里调用 DeepEP 自己的 barrier**，因为 workspace 里的 barrier 信号此刻还没准备好——所以这里必须用 PyTorch 的 `group.barrier()`。

### 第十二步：resize 走的是同一套切法，但要集体

`EPBuffer.resize` 的 Python 包装先做三次同步（`self.barrier(with_cpu_sync=True, sequential=True)`、`self.group.barrier().wait()`、`torch.cuda.synchronize()`），再调 C++。C++ 侧断言三件事：RDMA storage 必须还是 0（"Resizing RDMA storage is not supported"）、新旧段数一致、`symmetric_memory.use_count() == 1`（"Resizing shared symmetric memory is not supported"，即这块内存没被别的 `Context` 共享）。

然后重演一遍分配：`symmetric::alloc` 要一块新的，把 workspace 整段 `cudaMemcpy` 过去，再逐段拷 `min(旧长度, 新长度)` 字节（`old_buffer_bytes` 与 `new_buffer_bytes` 两个向量，元素是数据区和 LB 区）；`cudaDeviceSynchronize` 之后注册新窗口、取新基址、注销旧窗口，最后按新长度重建 `lb_storage`。**workspace 是整段拷的，因为它长度不变；数据区与 LB 区是取小拷贝的，因为长度会变。**这条差异正好说明三段在实现里的地位不同：workspace 是身份，数据区是容器。

扩容方向也有细节：新长度比旧长度小时，`min` 让拷贝量等于新长度，多出来的旧字节被丢掉；新长度更大时拷贝量等于旧长度，多出来的新字节保持未初始化——对数据区这没问题（每轮覆盖写），但 LB 区如果依赖"初始为 0"，就得自己再清一次。

### 第十三步：FP8 开关改的是哪三个量

`use_fp8_dispatch` 不是布尔风格开关，它进布局时变成三处具体差异：

- `elem_size` 从 `sizeof(nv_bfloat16)`（2）变成 `sizeof(__nv_fp8_e4m3)`（1），于是 `num_hidden_bytes` 直接减半；
- `num_sf_packs` 从 0 变成 `ceil_div(hidden, 32)`，乘上 `sizeof(sf_pack_t)`（4 字节）成为 `num_sf_bytes`；
- combine 侧不受影响，`get_combine_token_layout` 里 `elem_size` 写死成 `sizeof(nv_bfloat16)`——**收回来的梯度必须是 bf16，不能是 FP8**。

单 token 的净变化是：数据部分从 14336 字节降到 7168，缩放因子加 896 字节（7168/32×4），元数据不变。所以 FP8 让 dispatch 布局几乎减半，这正是它"省带宽"的来源；但 combine 布局不变，`max` 一取，数据区长度往往还是被 combine 决定。**开了 FP8 却省不下数据区，是容量估算里最反直觉的一条。**

### 第十四步：通道数上限怎么变成 5 MiB 与 10 MiB

`EPBuffer` 里有三个常量：`kNumMaxChannelsPerSM = 8`、`kNumMaxSMs = 160`、`kNumMaxChannels = 8 × 160 = 1280`。`EPSignals` 里两张表都用这个 1280 当第一维：`scaleout_channel_signaled_tail[1280][1024]` 是 `int64`，1280 × 1024 × 8 = 10 MiB；`channel_scaleup_tail[1280][1024]` 是 `int`，5 MiB。两维的顺序也值得注意：**通道在前、rank 在后**，所以同一个通道对 1024 个 rank 的尾指针在内存里是连续的——内核里按 channel 遍历 rank 时是顺序访问，反过来则是跨 8 字节的跳跃。

`kNumMaxChannels` 在容量算法里还出现一次：混合模式下 `scaleout_recv` 每份要留 `num_max_tokens_per_rank + kNumMaxChannels` 个槽。这个 `+ 1280` 是给通道转发的中转槽预留的，与信号区那张表用的是同一个上限常数——**同一个数字在两处出现，一处在信号区、一处在数据区，改它要同时改两个地方。**

### 第十五步：PCIe 检查与 QP 默认值

构造早期还有一步环境检查：`check_nvlink_connections(group)`。它的实现很简单——只有当设备名里含 `PCIE` 时才动手，此时断言 `group.size() <= 2`，理由是「PCIe GPUs only have pairwise NVLink connections」，再通过 `pynvml` 与 `all_gather_object` 核对同组 GPU 的物理连接关系。这条检查放在 QP 计算之前，因为 QP 数量依赖拓扑：hybrid 模式下 `check_fast_rdma_atomic_support()` 会去跑 `ibstat` 找 `mlx5_0` 的 `CA type` 是不是 `MT4131`，是就给 65、不是给 129。

那 65 与 129 的差别是什么？注释只说「Hybrid mode will consume more QPs」与「The extra QP is for notify warps」。可以确定的是它是个**按拓扑与网卡能力给的估算值**，不是最优值——所以参数 `num_allocated_qps` 留了口子，调用方可以自己指定，给 0 表示"你帮我估"。

### 第十六步：print_memory_usage 读的是哪三个字段

基类 `BufferBase` 有一个 const 方法 `print_memory_usage`，打印格式是「rank_idx、num_ranks、GPU 总量（workspace / buffer / RDMA storage 三项）、CPU 总量」。三个数分别读 `main_context->num_workspace_bytes`、`main_context->num_gpu_buffer_bytes`、`main_context->num_rdma_storage_bytes`，再除以 `1 << 30` 换成 GiB。

注意它读的是 `main_context` 而不是 `context`，且 `num_gpu_buffer_bytes` 是数据区加 LB 区的**合并长度**——所以从这一行输出里看不出 LB 区占了多少。要拆开只能回去看 `EPBuffer` 自己的 `num_lb_buffer_bytes`。另外 `use_cpu_rdma_storage` 会决定 RDMA storage 算进 GPU 还是 CPU 那栏，EP 路径传的是 `true`、长度是 0，所以这一栏永远是 0。

### 第十七步：destroy 的释放顺序

`EPBuffer::destroy` 只有五步，顺序不能换：

1. `comm::barrier(*context, ...)` 等所有 GPU 上的工作做完——这一步用的是 DeepEP 自己的 barrier，此时 workspace 早已可用；
2. `cudaFreeHost(host_workspace)` 释放 pinned 内存；
3. `context->finalize()` 注销窗口、释放对称内存；
4. `lb_storage = torch::Tensor()` 把最后一个张量视图放掉；
5. `destroyed = true`。

第 3 步在第 4 步之前是必须的：`finalize()` 注销窗口并释放对称内存，而 `lb_storage` 正是这块内存上的视图——先放视图、后释放内存，中间那一瞬这个张量指着已释放的显存，任何还在用它的人都会踩空。干净的顺序是"先让内存消失，再让视图失效"。

不过这里要说清一件容易被过度解读的事：**顺序的安全边界不是靠 `lb_storage` 的删除器撑住的**。即使先清 `lb_storage`，`EPBuffer` 自己的 `context` 成员仍持有一份 `shared_ptr`，`Context` 也不会提前析构，`finalize()` 照样安全。删除器捕获 `shared_ptr` 真正防的是另一种情形：调用方把 `lb_storage` 传出去、buffer 先被销毁——那时视图还活着，靠的就是它手里那份引用。**两处护栏管的是两条不同的路径，别把它们混成一条。**

还有一处兜底：如果调用方没在析构前调 `destroy()`，`destroy_on_destruction` 会自己调一次，然后打一行「`destroy()` is not called before DeepEP EP buffer destruction, which can leak resources.」——**它仍然会释放，只是要骂你一句。** `explicitly_destroy=True` 时那行警告换成了"你得自己负责"的语义，因为析构不再自动调用 `destroy()`。

<figure class="wiki-viz" data-viz="ep-init-sequence" data-kind="sequence-diagram" data-title="构造期从 communicator 到 barrier 的往返：哪一步在 Python、哪一步在 C++、哪一步是集体操作"></figure>

## 一次操作里数据怎么变

拿一个具体配置走一遍：单机八卡、`hidden = 7168`、bf16、`num_topk = 8`、每 rank 最多 128 token、hybrid 开启但 `allow_hybrid_mode` 在这个组里退化成 scaleup = 8（单节点只有一个 NVLink 域），LB 计划里排了两块 2 MiB 的张量。

| 步 | 动作 | workspace | 数据区 | LB 区 | host workspace |
|---|---|---|---|---|---|
| 0 | 起点 | 未分配 | 未分配 | 未分配 | 未分配 |
| 1 | 取 communicator，算字节数 | 未分配 | 结论：16 MiB | 结论：4 MiB | 未分配 |
| 2 | `num_workspace_bytes` 对齐 | 结论：22 MiB | 16 MiB | 4 MiB | 未分配 |
| 3 | `symmetric::alloc` 拿到 42 MiB 对称内存 | 基址 | 基址 + 22 MiB | 基址 + 38 MiB | 未分配 |
| 4 | 注册窗口，取 LSA 基址 | 同址可见 | 同址可见 | 同址可见 | 未分配 |
| 5 | `cudaMemset(workspace)` | 全零 22 MiB | 未动 | 未动 | 未分配 |
| 6 | `from_blob` + `narrow` | 未动 | 未动 | 多一个视图 | 未分配 |
| 7 | `cudaMallocHost` + memset | 未动 | 未动 | 未动 | 22 MiB 全零 |
| 8 | LB 计划 materialize | 未动 | 未动 | 两块张量落到偏移 0 与 2 MiB | 未动 |
| 9 | 两次 synchronize 夹 barrier | 对外可见 | 对外可见 | 对外可见 | 本进程可见 |

三点值得留意。**第 3 步之后三段就已经定死了**：22 / 16 / 4 这组数字来自三次独立计算（结构体大小、容量算法、LB 计划），C++ 只是把它们加成一个长度去申请，之后再没机会改。**第 5 步只清 workspace**：数据区不清零，因为它是每轮覆盖写的，清零纯属浪费带宽；host workspace 单独清，因为它要被 host 当作"本轮还没收到"的判断依据。**第 6 步和第 8 步是两件事**：`lb_storage` 只是一个字节视图，偏移与形状的分配发生在 materialize 里，两者之间隔着一整套 `BufferAllocator` 的对齐记账。

### 为什么 workspace 垫在最前面

两个理由。其一是对齐：workspace 长度已经按 2 MB 取整，数据区也从 2 MB 边界开始，于是两段各自满足对称内存的粒度要求，任何一个指针减去基址都是 2 MB 的倍数。其二是可见性顺序：所有 rank 的到达计数、barrier 相位都在最前面，内核里对这些地址的访问集中在低偏移处，与 token 搬运的高偏移区不共享 cache line。

### 为什么三段合成一次申请

因为 NCCL 窗口注册是按"一块连续 VA"做的：`ncclCommWindowRegister` 的粒度是 `num_sym_bytes` 一整段。分成三次申请就要注册三个窗口，内核里就要带三份窗口句柄和三套 LSA 换算。合成一块之后，`get_sym_ptr` 只需要一次偏移计算——把任意指针减去 `workspace` 得到偏移，再让 NCCL 换算到目标 rank。**这条"一次注册"的约束反过来决定了三段必须连续。**

## 关键取舍

### 取舍一：workspace 按上限预留，不随配置缩小

代价是每一个 `EPBuffer` 都要先付 22 MiB，哪怕你只有 2 个 rank、32 个专家。`EPSignals` 里 `int64_t[1280][1024]` 那张表就占 10 MiB，而 1280 是 `kNumMaxChannelsPerSM × kNumMaxSMs` 的乘积上限。

换成按实际通道数动态开表会怎样：workspace 长度就变成配置的函数，`resize` 里"workspace 整段拷贝"那条简化立刻失效，所有内核对信号区的偏移计算都要从常量变成运行期变量。**用固定 22 MiB 换掉运行期偏移计算，这是把"内存浪费"换成"内核里少一层乘法"的交换。**

### 取舍二：dispatch 与 combine 复用同一块数据区

代价是同一时刻只能有一个阶段在跑。想把 dispatch 与 combine 流水起来（让第 N 层的 combine 和第 N+1 层的 dispatch 重叠），必须开两个 `EPBuffer`，两份 16 MiB 加两份 22 MiB。

换成各给一块会怎样：容量直接翻倍，而收益只在"两阶段真能重叠"的流水线里成立。**DeepEP 选的是"单阶段够快"，把重叠留给上层用两个 buffer 表达**——这也解释了为什么 `resize` 只接受一组长度而不是两组。

### 取舍三：会话期零拷贝，代价是所有权绑在删除器上

`lb_storage` 是裸内存上的视图，`from_blob` 的删除器捕获 `shared_ptr` 保证"视图活着时内存不会被释放"。代价是这块内存的最后一个引用可能不是 `Context` 成员，而是某个被传出去的张量；`destroy()` 里显式 `lb_storage = torch::Tensor()` 就是为了不留一个指着已 `finalize` 内存的句柄。

换成 materialize 时拷贝一份到普通张量会怎样：`lb_storage` 变成独立显存，LB 内核拿到的指针就不再是对称内存里的地址，`get_sym_ptr` 那套换算全部失效，红专家权重也就没法跨 rank 直写。**零拷贝在这里不是优化，是功能前提。**

### 取舍四：LB 区长度与数据区长度解耦，但必须 2 MB 对齐

两个长度是独立参数：`num_bytes` 与 `num_lb_bytes` 分开算，可以有一个为零（LB 区为 0 就是关掉负载均衡）。代价是两者都必须是 2 MB 的整数倍，所以一个只需要 100 KB 的 LB 计划也要占 2 MiB。

换成"允许任意长度、内部补齐"会怎样：`narrow(0, num_buffer_bytes, num_lb_buffer_bytes)` 这个偏移就不再是 2 MB 网格上的点，`from_blob` 出来的父张量长度对不齐，GPU 侧那张按 2 MB 粒度映射的页表就会出现跨段共享。**用两个 2 MB 的硬约束换掉"偏移一定落在页边界"这条不变量，这是对称内存给所有使用者定的规矩，不是 DeepEP 自己加的门槛。**

## 边界与常见误解

**误解一：以为三段是 NVLink 缓冲、RDMA 缓冲和低延迟缓冲。** 本仓里搜不到 `num_nvl_bytes`、`num_rdma_bytes` 这类符号（README 写明 V1 连同 NVSHMEM 后端已整体移除），当前三段是 **workspace / dispatch-combine 数据区 / LB 区**，C++ 类注释写得很直白：`[Workspace, dispatch/combine buffer, LB buffer]`。NVLink 与 RDMA 不再是两块内存，而是同一块数据区在两种拓扑下的不同布局——`is_scaleup_nvlink` 决定发送段长度是 0 还是 1 份。高吞吐与低延迟两套 API 也已并进同一个 `EPBuffer`（README 的原话是 "High-throughput and low-latency APIs unified into a single `EPBuffer` interface"），共用这同一个 `buffer` 指针。

**误解二：以为 `num_bytes` 是这次分配的总字节数。** 不是。它只是数据区长度，workspace 与 LB 区都不在里面。真正的对称内存长度是 `num_workspace_bytes + num_bytes + num_lb_bytes`，由 `Context` 的 `num_sym_bytes` 记住。`print_memory_usage` 会把三段分开报，就是因为它们不是一回事。

**误解三：以为 `lb_storage` 是单独申请的一块显存。** 它是 `context->buffer` 上 `from_blob` 再 `narrow` 出来的视图，`data_ptr` 落在对称内存内部，偏移恰好是 `num_buffer_bytes`。所以往 `lb_storage` 里写数据等价于往数据区尾部写——**这也是为什么 LB 内核能用 `get_sym_ptr` 把它换算到别的 rank**，普通显存做不到这件事。

**误解四：以为 `main_context` 和 `context` 是两个不同的 Context。** C++ 构造里 `main_context = context`，两者是同一个对象的两份 `shared_ptr`。`main_context` 存在的意义是给"派生 `Context` 共享主 Context 对称内存"这条路径做锚点（`Context` 构造函数里有 `main_context == nullptr` 的分支），`EPBuffer` 自己走的正是"自己当主 Context"那条路。

**误解五：以为构造函数结束时调用的 barrier 是 DeepEP 自己的 barrier。** 不是，是 PyTorch 的 `group.barrier()`。C++ 侧注释明确说「do not call our barrier, as the workspace is not ready yet」——此刻 `EPSignals` 里的 barrier 信号还没被任何 rank 写过，用它做同步会把所有 rank 卡在超时里。真正的 DeepEP barrier 要等到第一次 dispatch 或显式 `barrier()` 调用才可用。

**误解六：以为 `num_topk` 传 0 表示"没有 top-k"。** 它表示"我不知道，按最坏情况算"，于是按 32 预留。这条兜底会显著放大单 token 布局：top-k 从 8 变成 32，dispatch 的 metadata 从 100 字节涨到 `32 × 8 + 33 × 4 = 388` 字节，再向 32 对齐成 416 字节，单 token 从 14464 涨到 14784。**它不保证一定把对齐后的总量顶高一档**——上例里两档都落在 16 MiB 内；但配置越大、越接近台阶边界，这条兜底就越容易多花 2 MB。传 0 是"用内存换不知道自己想要什么"。

**误解七：以为算出来的 `num_bytes` 是"够用的最小值"。** 它是上界加 2 MB 对齐。上界来自"假设每个 rank 都可能收到 `max_tokens × topk` 条"这种最坏分布，对齐又可能再吃掉接近 2 MB。上例里 dispatch 与 combine 只差 65536 字节，对齐后仍然占 16 MiB，实际有效利用率不到 89%。

**误解八：以为 `resize` 可以在运行中随时调。** 它要求所有 rank 集体参与、所有延迟 epilogue 都已完成、`symmetric_memory.use_count() == 1`（没有被别的 Context 共享）、RDMA storage 仍为 0。任何一条不满足都是断言失败而不是返回错误码——**这是"配置期操作"，不是"运行期操作"**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `deep_ep/buffers/ep.py` | `EPBuffer` | Python 侧初始化：取 communicator、算字节数、建 runtime、barrier |
| `deep_ep/buffers/ep.py` | `get_buffer_size_hint` | 不构造 buffer 先问推荐字节数的静态入口 |
| `deep_ep/buffers/ep.py` | `num_lb_bytes` | LB 区长度，来自计划或调用方直接给 |
| `csrc/buffers/ep.hpp` | `num_buffer_bytes` | 数据区长度成员，断言 2 MB 对齐 |
| `csrc/buffers/ep.hpp` | `num_lb_buffer_bytes` | LB 区长度成员，可为 0 |
| `csrc/buffers/ep.hpp` | `num_workspace_bytes` | `sizeof(EPSignals)` 向 2 MB 取整 |
| `csrc/buffers/ep.hpp` | `calculate_buffer_size` | 五步换算：校验、top-k 兜底、拓扑、两阶段布局、取大对齐 |
| `csrc/buffers/ep.hpp` | `lb_storage` | 数据区尾段的 `from_blob` 加 `narrow` 视图 |
| `csrc/kernels/comm/context.cpp` | `Context::Context` | 申请对称内存、注册窗口、切出 workspace 与 buffer |
| `csrc/kernels/comm/context.cpp` | `symmetric::alloc` | 按 RDMA storage 长度选 GPU 或弹性对称内存实现 |
| `csrc/kernels/comm/context.cpp` | `ncclCommWindowRegister` | 集体注册窗口，内部自带 bootstrap barrier |
| `csrc/kernels/comm/context.cpp` | `buffer_multimem` | 多播指针，`enable_lsa_multimem` 为假时为空 |
| `csrc/kernels/comm/api.hpp` | `Context` | 对称内存、窗口、workspace、buffer 的持有者 |
| `csrc/kernels/comm/api.hpp` | `num_gpu_buffer_bytes` | 数据区加 LB 区的合并长度 |
| `csrc/kernels/comm/api.hpp` | `main_context` | 共享对称内存的锚点，`EPBuffer` 里指向自己 |
| `csrc/kernels/comm/api.hpp` | `set_barrier_signals` | 把 `EPSignals::barrier_signals` 挂到 Context |
| `deep_ep/include/deep_ep/layout/ep/workspace.cuh` | `EPSignals` | workspace 段的字段布局，决定 22 MiB |
| `deep_ep/include/deep_ep/layout/ep/workspace.cuh` | `EPWorkspaceLayout` | 把 workspace 基址解释成各类计数表 |
| `deep_ep/include/deep_ep/layout/ep/workspace.cuh` | `get_num_bytes` | 返回 `sizeof(EPSignals)`，workspace 长度来源 |
| `deep_ep/include/deep_ep/layout/ep/workspace.cuh` | `barrier_signals` | 首个字段，barrier 同步量的落点 |
| `deep_ep/buffers/allocator.py` | `BufferAllocator` | 先排 meta 占位与偏移，构造后再落真内存 |
| `deep_ep/buffers/allocator.py` | `materialize` | 按偏移 `narrow` 出视图并换掉占位张量 |
| `deep_ep/buffers/allocator.py` | `swap_tensors` | 原地替换，让调用方引用自动变成真数据 |

## 参考

- [DeepEP 官方仓库](https://github.com/deepseek-ai/DeepEP)：本文所有符号的出处，`deep_ep/buffers/` 与 `csrc/buffers/` 覆盖 Python 与 C++ 两侧的初始化路径。
- [DeepEP README：Buffer initialization](https://github.com/deepseek-ai/DeepEP#buffer-initialization)：构造参数的官方说明，包括"所有 rank 必须对 `num_max_tokens_per_rank` 达成一致"这条要求。
- [DeepJIT](https://github.com/deepseek-ai/DeepJIT)：内核运行期编译框架，`Context` 里 `dev_comm` 与设备属性查询都走它。
- [NVIDIA NCCL 用户指南](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/)：对称内存窗口注册、device communicator 与 GIN 的语义来源。
- [PyTorch `torch.utils.swap_tensors` 文档](https://pytorch.org/docs/stable/generated/torch.utils.swap_tensors.html)：`BufferAllocator.materialize` 依赖的原地替换语义。

## 与主核 / AI 的关系

主核目前没有"跨设备同址内存"的需求，但这一页的五个工程启示是通用的：

1. **三段内存的边界要用一次指针算术固化下来，而不是三次分配。** 一次申请、一次注册、三个偏移，任何"再申请一块"的冲动都会带来第二套生命周期。给 agent 设计共享内存方案时，先把"总长度 = 各段之和"写成不变量，比事后加校验有效。
2. **容量估算要给上界并且显式说明是上界。** `num_topk == 0 → 32` 这种兜底如果没写在文档里，使用者会以为传 0 更省。任何"算不出来就按最坏情况"的分支，都必须在接口注释里标明它会放大多少。
3. **对齐会吃掉可观的有效容量。** 16 MiB 里只有约 14.1 MiB 是真实槽位，其余是 2 MB 台阶的余数。做容量规划时如果只算"需要多少"，上线就会差一个台阶。
4. **零拷贝视图必须自带生命周期护栏。** `from_blob` 的空删除器捕获 `shared_ptr` 是个很好的范式：视图不拥有内存，但持有"内存不会被提前释放"的证明。少了这一条，销毁顺序一换就是 use-after-free。
5. **初始化可见性要用两次同步夹一次 barrier。** 只有 barrier 不够（设备侧 memset 可能没完成），只有 synchronize 也不够（别的 rank 可能还没注册完）。这个"同步、barrier、同步"的三明治是跨 rank 初始化的最小正确形态。
