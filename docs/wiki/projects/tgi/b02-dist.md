---
project: tgi
feature: dist
title: 分布式并行
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/dist.py
    symbols: [FakeGroup, FakeBarrier, initialize_torch_distributed]
  - path: server/text_generation_server/utils/kernels.py
    symbols: [load_kernel]
---
## 一句话职责

多 GPU 时的进程组建立与通信：谁是谁、怎么 all-reduce、怎么在单卡时假装成多卡。

## 机制是什么

**TGI 的并行主要是「张量并行」（Tensor Parallelism，TP）**——**把一个模型的层按维度切到多张 GPU 上**。

**「为什么是张量并行而不是数据并行？」**

- **数据并行**：**每张 GPU 一个完整模型副本，处理不同的请求**——**简单，但模型必须放得下**；
- **张量并行**：**一个模型被切开，多卡协同算一次前向**——**复杂，但能跑更大的模型**。

**大模型必须用张量并行**（70B 的模型单卡放不下），**所以 TP 是 TGI 的核心能力**。

**「张量并行需要两原语」**：

- **`allreduce`**：**求和并让所有 GPU 都拿到结果**——**用于「按行切」的层**（**输入要 all-reduce**）；
- **`allgather`**：**收集各 GPU 的局部结果并让所有 GPU 都拿到完整结果**——**用于「按列切」的层**（**输出要 all-gather**）。

**第二个要点：「单卡时也要能跑同一套代码」。** **TGI 的做法是提供一个「假进程组」**——**`FakeGroup`**。

## 怎么实现的

**`initialize_torch_distributed()` 是入口**，**它的分支结构很值得读**：

```python
def initialize_torch_distributed():
    if torch.cuda.is_available():
        from torch.distributed import ProcessGroupNCCL
        assert WORLD_SIZE <= torch.cuda.device_count(), "Each process is one gpu"
        device = RANK % torch.cuda.device_count()
        torch.cuda.set_device(device)
        torch.cuda.set_per_process_memory_fraction(MEMORY_FRACTION, device)
        backend = "nccl"
        options = ProcessGroupNCCL.Options()
        options.is_high_priority_stream = True
        options._timeout = timedelta(seconds=120)
    else:
        backend = "gloo"
        options = None
```

**几个细节**：

1. **「`RANK % torch.cuda.device_count()`」**——**一个进程可能看到多张卡，但只用一张**；**取模是为了「进程数多于卡数时也能分配」**；
2. **「`set_per_process_memory_fraction(MEMORY_FRACTION, device)`」**——**限制每个进程能用多少显存**（**默认 1.0 即全部**）。**这是「防止一个进程吃满显存导致 OOM」的保险**；
3. **「`options.is_high_priority_stream = True`」**——**通信流用高优先级**——**通信延迟直接影响每步的耗时**；
4. **「`options._timeout = timedelta(seconds=120)`」**——**通信超时 120 秒**——**避免一个卡住让整个组挂死**；
5. **「CPU 时用 gloo」**——**gloo 是 PyTorch 的 CPU 通信后端**。

**然后是「假并行」的三条路径**：

```python
if WORLD_SIZE == 1:
    return FakeGroup(RANK, WORLD_SIZE), RANK, WORLD_SIZE
else:
    if os.getenv("DEBUG", None) == "1":
        return FakeGroup(RANK, WORLD_SIZE), RANK, WORLD_SIZE
    ...  # 真正初始化
```

**三个条件都返回 `FakeGroup`**：

1. **只有一张卡**；
2. **`DEBUG=1`**；
3. **（隐含）某些不支持的场景**。

**「`FakeGroup` 继承 `ProcessGroup`」**——**它必须实现 PyTorch 的进程组接口**，**但所有通信都是空操作**。

**`FakeGroup.allgather` 的实现值得细看**：

```python
def allgather(self, inputs, local_tensor, **kwargs):
    assert len(inputs[0]) == len(local_tensor) == 1, \
        f"{len(inputs[0])} != {len(local_tensor)} != 1, and the FakeGroup is supposed to join on simple tensors"
    for input_ in inputs:
        input_[0].data = local_tensor[0].data
    return FakeBarrier()
```

**「把 local_tensor 的数据直接赋给每个 output」**——**这等价于「所有 GPU 都拿到了完整结果」**，**因为单卡时 local 就是完整的**。

**「`assert` 里明确写出「假进程组只能处理简单张量」」**——**这是一个诚实的限制声明**：**如果 allgather 的输入不是「每个 GPU 一份完整结果」的形态（比如 gather 变体），这个假实现就是错的**。**断言消息写清了这个前提**。

**「`FakeBarrier.wait()` 是 `pass`」**——**单卡时不需要真的同步**。

**「`FakeGroup.size()` / `rank()` 返回构造时的值」**——**让上层的 TP 切分逻辑照常计算**（**「1 张卡时切成 1 份」**）。

**`utils/kernels.py` 的 `load_kernel` 是「加载自定义 CUDA kernel」**——**它从 HF Hub 拉预编译的 kernel**（**比如 `kernels-community/paged-attention`，见 [c01](c01-attention.md)）**。

**「`load_kernel(module=..., repo_id=...)` 的形态」说明「kernel 也可以像模型一样从 Hub 分布式」**——**这是一个很巧的设计**：**不用自己编译 CUDA 扩展**。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/dist.py`（112 行）定义 `FakeBarrier` / `FakeGroup` / `initialize_torch_distributed`；模块级 `RANK = int(os.getenv("RANK", "0"))` / `WORLD_SIZE = int(os.getenv("WORLD_SIZE", "1"))` / `MEMORY_FRACTION = float(os.getenv("CUDA_MEMORY_FRACTION", "1.0"))`。

**源码事实：** `initialize_torch_distributed` 中 CUDA 分支用 `ProcessGroupNCCL`，设 `options.is_high_priority_stream = True`、`options._timeout = timedelta(seconds=120)`、`torch.cuda.set_per_process_memory_fraction(MEMORY_FRACTION, device)`、`device = RANK % torch.cuda.device_count()`；CPU 分支用 `gloo`；`WORLD_SIZE == 1` 或 `DEBUG=1` 时返回 `FakeGroup(RANK, WORLD_SIZE), RANK, WORLD_SIZE`；`FakeGroup.allgather` 断言「只处理简单张量」后把 `local_tensor[0].data` 赋给各 input。

**源码事实：** `server/text_generation_server/utils/kernels.py` 定义 `load_kernel`（从 `kernels-community/paged-attention` 加载预编译 kernel）。

**架构推论：** 「单卡时返回假进程组」是**「让并行路径在单卡上也能被测试」**的关键设计。**如果没有它，「TP 切分逻辑」这条路径在单卡开发机上根本走不到**——**大量代码只在线上被执行**。**这与主核的「单节点模式用同一套代码路径」是同一纪律**。

**架构推论：** 「`FakeGroup` 继承 `ProcessGroup` 而非用鸭子类型」是**「为了通过类型检查必须实现完整接口」**的代价——**它必须实现 PyTorch 要求的全部方法**。**更轻的做法是「在调用点做分支」，但那会把 `if distributed` 散落到各处**。

**架构推论：** 「断言里写明限制」是**「假实现的边界要显式声明」**。**如果 `FakeGroup` 悄悄处理了不该处理的情况，**测试会通过但线上会错**。

**架构推论：** 「通信用高优先级流 + 120 秒超时」是**「通信是一等公民的资源」**。**在张量并行里，每层的前向都要同步一次**——**通信延迟直接乘以层数**。

**架构推论：** 「`set_per_process_memory_fraction`」是**「给每个进程设显存上限」**——**这是「防止一个进程 OOM 拖垮整个组」的保险**。**PostgreSQL 的 `shared_buffers` 是同一种「预先划定资源上限」的思路**。

**架构推论：** 「kernel 也从 Hub 分布式加载」是**「把编译负担从用户身上移走」**。**用户 `pip install text-generation-inference` 就能用上 CUDA kernel，不需要本地 nvcc**。**这与主核的「把 SIMD 变体预编译好随包发布」是同一决策**。

**而有一处主核明显更严谨：「通信失败要能区分是哪一环」。** **PG 的并行查询在某个 worker 挂掉时，其他 worker 会收到「远端进程意外退出」的错误**；**TGI 的 NCCL 超时只会说「通信超时」**——**诊断信息较粗**。

对 agent 工程最直接的价值有五条。其一，**「单卡也要能跑并行路径」**：agent 的分布式代码要有假实现。其二，**「假实现的边界要显式声明」**：agent 的测试替身要写清支持什么。其三，**「通信是一等资源」**：agent 的多机协调要设超时与优先级。其四，**「给每个进程设资源上限」**：agent 的 worker 要有显存/内存配额。其五，**「把编译负担移走」**：agent 的加速组件应能预编译分发。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/dist.py` | `initialize_torch_distributed` | 进程组建立入口（NCCL / gloo / Fake） |
| `server/text_generation_server/utils/dist.py` | `FakeGroup` | 单卡与 DEBUG 模式下的假进程组 |
| `server/text_generation_server/utils/dist.py` | `FakeGroup.allgather` | 假 allgather（只处理简单张量） |
| `server/text_generation_server/utils/dist.py` | `FakeBarrier` | 空同步屏障 |
| `server/text_generation_server/utils/dist.py` | `RANK` / `WORLD_SIZE` / `MEMORY_FRACTION` | 环境变量读入的并行参数 |
| `server/text_generation_server/utils/kernels.py` | `load_kernel` | 从 Hub 加载预编译 CUDA kernel |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/dist.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/dist.py)
- [PyTorch 分布式文档](https://pytorch.org/docs/stable/distributed.html)
- [Megatron-LM 的张量并行论文（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053)

## 与主核 / AI 的关系

TGI 的分布式并行层与主核（多模态数据库内核）的**多进程协调机制**在「**多个进程要一起做一件事，还要能单进程调试**」这个问题上同构——**而 TGI 的 `FakeGroup` 恰好照出了主核的一个同类设计**。

**「单卡时返回假进程组」在主核里有非常精确的对应：PostgreSQL 的并行查询被禁用时的退化路径。** **当 `max_parallel_workers_per_gather = 0` 时，PG 的并行计划退化为串行计划**——**「同一套代码在「真并行」与「假并行」之间切换」**。**TGI 的 `FakeGroup` 是这个思想的极端形态**——**连通信本身都是假的**。

**「假实现的边界要显式声明」在主核里有精确对应：PostgreSQL 的并行能力探测。** **PG 在启动时会检查 `max_worker_processes`、`max_parallel_workers` 等参数是否合理**，**并在 `postmaster.log` 里明确记录「并行被禁用」**。**「能力不可用时要明确说明，而不是静默降级」**。

**「通信是一等资源，设超时与优先级」在主核里有教科书级对应：PostgreSQL 的 `wal_sender_timeout` 与 `lock_timeout`。** **PG 对复制连接设无数据超时**（`wal_sender_timeout`），**对锁等待设 `lock_timeout`**——**「等待要有上限，否则会无限挂住」**。**TGI 的 NCCL 120 秒超时是同一纪律**。

**「给每个进程设资源上限」在主核里有非常直接的对应：PostgreSQL 的 `shared_buffers` 与 `work_mem`。** **PG 给整个集群设共享内存上限，给每个 backend 设工作内存上限**——**「资源上限要预先划定，不能让某个进程吃满」**。**`set_per_process_memory_fraction` 是同一思想在显存上的应用**。

**「`FakeGroup` 继承 `ProcessGroup`」在主核里有精确对应：PostgreSQL 的算子节点子类体系。** **PG 用 `SeqScan` / `IndexScan` / `NestedLoop` / `HashJoin` 等不同子类表达不同的执行方式**，**上层优化器不用知道具体是哪个**。**TGI 的 `FakeGroup` 冒充 `ProcessGroup`，上层也不用知道**。

**而这里有一个重要的观察：PG 的这个设计（子类化）比 TGI 的（继承 + 空实现）更彻底。** **PG 的 `SeqScan` 与 `IndexScan` 是真正不同的实现**，**而 `FakeGroup` 的 `allreduce` 什么都不做**。**「假实现」与「另一种真实现」在 PG 里是分开的两套**。

**「kernel 从 Hub 加载」在主核里有精确对应：PostgreSQL 的扩展机制。** **PG 的扩展也是「从外部获取的可加载组件」**——**用户 `CREATE EXTENSION` 就装上了**。**TGI 把预编译 kernel 也做成 Hub 分发的形式**——**「让组件的获取路径统一」**。

**而有一处主核明显更成熟：「通信失败的诊断」。** **PG 的并行查询在 worker 崩溃时，会由错误处理路径把「哪个 worker、什么错误、哪个查询」都报出来**（**形如「worker process with PID … was terminated by signal 11」**）。**TGI 的 NCCL 超时通常只说「通信超时」**——**定位信息差着一个量级**。

对 agent 工程最直接的价值有五条。其一，**「单卡也要能跑并行路径」**：agent 的分布式代码要有假实现。其二，**「假实现的边界要显式声明」**：agent 的测试替身要写清支持什么。其三，**「通信是一等资源」**：agent 的多机协调要设超时与优先级。其四，**「给每个进程设资源上限」**：agent 的 worker 要有显存/内存配额。其五，**「组件获取路径要统一」**：agent 的可加载组件应能通过统一渠道获取。
