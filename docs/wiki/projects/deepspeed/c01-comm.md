---
project: deepspeed
feature: comm
title: 通信抽象
page_type: feature
schema_version: 1
refs:
  - path: deepspeed/comm/torch.py
    symbols: [TorchBackend, Noop, StagedWork]
  - path: deepspeed/comm/comm.py
    symbols: [ProcessGroup, P2POp]
---
## 一句话职责

把集合通信包一层：统一的接口、可切换的后端、每次通信的耗时统计。

## 机制是什么

**所有分布式训练都在做同一件事：多个进程之间搬数据**。

**但「搬数据」的原语有很多**：**broadcast / all_gather / all_reduce / reduce_scatter / all_to_all / send / recv / barrier**。

**DeepSpeed 的 `comm/comm.py` 把这些原语统一成一层薄封装**，**并给每次通信加上计时与日志**。

**第二个要点是「通信组（process group）」**——**「一组进程之间的通信范围」**。**数据并行组、流水并行组、张量并行组、专家并行组**——**每个都是不同的 rank 集合**。

**第三个要点是「后端可切换」**——**NCCL（GPU）、Gloo（CPU）、Mori（AMD）**。

**第四个要点是「不同进程组可以并发执行不同的通信」**——**这需要底层支持（如 NCCL 的多流）**。

## 怎么实现的

**`ProcessGroup` 是一个极简的组描述**：

```python
class ProcessGroup():
    def __init__(self, comm_id, ranks=[]):
        self.ranks = ranks
        self.comm_id = comm_id
        self.size = len(ranks)
```

**四个字段**——**组 id、成员 rank 列表、组大小**。**注意它是「描述」而不是「实现」**：**真正的通信由后端负责**。

**`P2POp` 是「点对点操作」**——**描述一次 send/recv**。

**`comm.py` 的顶层函数清单极长**（30 个）：

```
configure  timed_op  init_deepspeed_backend  is_initialized  destroy_process_group
new_group  is_available  set_backend
broadcast  broadcast_object_list  all_gather  all_gather_object
has_reduce_scatter_tensor  reduce_scatter_fn  reduce_scatter_tensor
all_gather_into_tensor  has_all_gather_into_tensor  allgather_fn
all_to_all_single  all_to_all  send  recv  isend  irecv  batch_isend_irecv
gather  scatter  barrier  monitored_barrier  log_summary
```

**「每个原语都有三个变体」是一个很清晰的结构**：

- **`all_gather` / `all_gather_object` / `all_gather_into_tensor`**：**普通版 / Python 对象版 / 写入预分配缓冲版**；
- **`reduce_scatter` / `reduce_scatter_fn` / `reduce_scatter_tensor` / `has_reduce_scatter_tensor`**：**张量版 / 归约函数版 / 能力探测**；
- **`allgather_fn` / `reduce_scatter_fn`**：**接受「归约函数」的通用版**。

**「`has_*` 能力探测函数」是这个设计的精华**——**不是所有后端都支持所有原语**，**所以每个可能不支持的原语都要配一个「有没有」**。

**这与 llama.cpp 的 `get_can_shift`、ollama 的 `HasToolSupport` 是同一模式**——**「能力位代替类型判断」**。

**`timed_op` 是「计时装饰器」**——**它给通信加上自动计时**：

```python
def timed_op(func):
    default_log_name = get_default_args(func).get('log_name', func.__name__)
    # Cache the signature to avoid inspecting it on every communication call.
    func_signature = inspect.signature(func)

    def log_wrapper(*args, **kwargs):
        should_profile = False
        # Add enabled flag so that overhead to each comm
```

**三个细节**：

1. **「`get_default_args(func).get('log_name', func.__name__)`」**——**「日志名可被函数的默认参数覆盖」**——**这让同一个装饰器能给出有意义的日志名**；
2. **「缓存签名以避免每次通信都 inspect」**——**「`inspect.signature` 本身不便宜，**在每次通信调用时都做一遍会成为瓶颈」**。**这是一个真实的性能陷阱**；
3. **「`should_profile` 由 enabled 标志控制」**——**「 profiling 的开销要能被关掉」**。

**第 2 点特别值得学**：**「装饰器本身不能成为性能瓶颈」**——**任何在热路径上做反射的写法都要小心**。

**`configure` 函数统一处理通信相关的配置**（**comms_logger 的启用、profiling 开关、verbose、debug**）。

**`monitored_barrier` 是「带监控的屏障」**——**普通 barrier 只是等待，`monitored_barrier` 还能检测「谁没到」**。

**`log_summary` 是「通信汇总」**——**把累计的通信时间、次数、带宽打出来**。

**`init_deepspeed_backend` 是「初始化后端」**——**根据配置选 NCCL / Gloo / Mori**。

**`set_backend` 允许运行时切换后端**。

**`batch_isend_irecv` 是「批量点对点」**——**把多次 send/recv 合并成一次调用**，**减少同步开销**。**这在流水并行里极重要**。

**`comm/torch.py` 定义三个后端**：

- **`TorchBackend`**：**真正的 torch.distributed 实现**；
- **`Noop`**：**什么都不做的空后端**——**单进程时用**；
- **`StagedWork`**：**「分阶段的工作」**——**把一个通信拆成多步提交**（**可能是为了与计算重叠**）。

## 关键取舍

**源码事实：** `deepspeed/comm/comm.py`（1007 行）定义 `class ProcessGroup`（字段 `ranks` / `comm_id` / `size`）、`class P2POp`，顶层函数含 `configure` / `timed_op` / `init_deepspeed_backend` / `new_group` / `broadcast` / `all_gather` / `all_gather_into_tensor` / `reduce_scatter` / `reduce_scatter_tensor` / `has_reduce_scatter_tensor` / `all_to_all` / `send` / `recv` / `isend` / `irecv` / `batch_isend_irecv` / `barrier` / `monitored_barrier` / `log_summary` 等 30 个；`timed_op` 用 `get_default_args(func).get('log_name', func.__name__)` 取日志名，注释「Cache the signature to avoid inspecting it on every communication call.」并 `func_signature = inspect.signature(func)` 缓存。

**源码事实：** `deepspeed/comm/torch.py`（678 行）定义 `class TorchBackend` / `class Noop` / `class StagedWork`。

**架构推论：** 「每个可能不支持的原语配一个 `has_*` 探测」是**「能力位代替版本判断」**的推广。**这比「按后端名做 if/else」健壮得多**。**主核的多模态内核若要支持多种存储后端，同样需要这套能力探测**。

**架构推论：** 「装饰器不能在热路径上做反射」是**「观测机制本身要有开销预算」**。**DeepSpeed 明确缓存签名来避免这个开销**——**这是很到位的细节**。

**架构推论：** 「统一封装 + 可切换后端」是**「把「用哪个通信库」的决定从业务代码里拿走」**。**这与主核的 `SPIs` / 存储后端抽象是同一思路**——**「核心只认接口，不认实现」**。

**架构推论：** 「`batch_isend_irecv` 合并点对点」是**「把多次同步通信合并成一次」**。**这与 PG 的 `CopyFrom` 用一个协议消息传大量数据、而不是每行一个消息是同一思路**。

**架构推论：** 「`monitored_barrier` 能查出「谁没到」」是**「同步点要能诊断」**。**普通 barrier 只告诉你「卡住了」，monitored 版本告诉你「卡在谁身上」**。

**而有一处主核明显更强：「通信要有统一的资源视图」。** **PG 的 `pg_locks` 能看所有锁的持有者与等待者，**`pg_stat_activity` 能看每个 backend 在干什么**；**DeepSpeed 的通信统计是引擎内部的计时数组**，**要靠方法取**。

**「把逻辑位置映射到物理槽位」在主核里有精确对应：PostgreSQL 的锁表。** **PG 的 `LOCALLOCK` 表记录「谁持有什么锁」**，**而 `ProcessGroup` 记录「哪些 rank 在一个组里」**——**同一形态**。

对 agent 工程最直接的价值有五条。其一，**「每个可能不支持的能力配一个探测函数」**：agent 的能力抽象要能问「支持吗」。其二，**「观测机制本身要有开销预算」**：agent 的埋点不能在热路径上做反射。其三，**「统一封装 + 可切换后端」**：agent 的工具通道要能换实现而不改业务。其四，**「批量点对点合并成一次」**：agent 的并行工具调用要合并发送。其五，**「同步点要能诊断是谁卡住」**：agent 的分布式协调要能定位问题进程。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `deepspeed/comm/comm.py` | `ProcessGroup` | 通信组描述（ranks / comm_id / size） |
| `deepspeed/comm/comm.py` | `P2POp` | 点对点操作描述 |
| `deepspeed/comm/comm.py` | `timed_op` | 通信计时装饰器（缓存签名避免热路径反射） |
| `deepspeed/comm/comm.py` | `has_reduce_scatter_tensor` / `has_all_gather_into_tensor` | 原语能力探测 |
| `deepspeed/comm/comm.py` | `all_gather_into_tensor` / `reduce_scatter_tensor` | 写入预分配缓冲的变体 |
| `deepspeed/comm/comm.py` | `batch_isend_irecv` | 批量点对点（合并同步开销） |
| `deepspeed/comm/comm.py` | `monitored_barrier` | 可诊断「谁没到」的屏障 |
| `deepspeed/comm/comm.py` | `log_summary` | 通信耗时与带宽汇总 |
| `deepspeed/comm/comm.py` | `init_deepspeed_backend` / `set_backend` | 后端初始化与切换 |
| `deepspeed/comm/torch.py` | `TorchBackend` / `Noop` / `StagedWork` | 三种后端实现 |

## 参考

- [DeepSpeed 源码仓库](https://github.com/deepspeedai/DeepSpeed)
- [DeepSpeed 源码：deepspeed/comm/comm.py](https://github.com/deepspeedai/DeepSpeed/blob/master/deepspeed/comm/comm.py)
- [PyTorch 分布式文档](https://pytorch.org/docs/stable/distributed.html)
- [NCCL 文档](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/)

## 与主核 / AI 的关系

DeepSpeed 的通信抽象与主核（多模态数据库内核）的**共享内存与进程间协调机制**在「**多个节点要交换数据，且要能诊断交换的效率**」这个问题上同构——**PG 的共享内存是「零拷贝」的极致，而 NCCL 是「网络加速」的极致，两者解决的是同一个问题的两端**。

**「每个可能不支持的原语配一个 `has_*` 探测」在主核里有极其精确的对应：PostgreSQL 的 `pg_type` 与操作符能力。** **PG 用 `pg_am`（访问方法）与 `pg_opclass` 描述「某种类型支持哪种索引与操作」**，**而不是在代码里按类型名 if/else**。

**这个对照说明了一个通用规律**：**「底层实现有差异时，用能力表而不是类型分支」**。**DeepSpeed 的通信原语、PG 的索引类型、llama.cpp 的 memory 能力、ollama 的工具支持能力——四个项目都是同一个答案**。

**「统一封装 + 可切换后端」在主核里有极其精确的对应：PostgreSQL 的 `FileAccessMethod`（`pg_am`）。** **PG 的「一个表用 heap 还是用 index-only scan」不是写死的，**而是由 AM 框架注册的实现决定的**——**核心只认接口**。

**主核的多模态内核若要支持「多种存储介质（内存 / NVMe / 对象存储）」，**必须走同一套 AM 式抽象**——**否则每加一个后端就要改遍核心**。

**「批量点对点合并成一次」在主核里有教科书级对应：PostgreSQL 的 `COPY` 与 `COPY BINARY`。** **PG 的 `COPY` 把整个表的数据打包成一个协议消息流**，**而不是每行一个消息**——**「把多次小通信合并成一次大通信」**。

**更贴近的对照是 `CopyFrom` 的实现**——**PG 会把数据攒进一个缓冲区再发**，**而不是每行立刻发**。

**「观测机制本身要有开销预算」在主核里有非常有意思的对照：PostgreSQL 的 `log_min_duration_statement`。** **PG 的日志默认只记「超过 N 毫秒的语句」**，**这是「观测的开销要可控」的直接体现**。**DeepSpeed 的 `timed_op` 同样有 `enabled` 开关**——**「关掉就没开销」**。

**「同步点要能诊断是谁卡住」在主核里有极其精确的对应：PostgreSQL 的 `pg_locks` 与 `pg_stat_activity` 的等待事件。** **PG 能查出「backend 123 持有 lock A，正在等 lock B」**——**这比「系统卡住了」有用得多**。

**DeepSpeed 的 `monitored_barrier` 是同一思路的轻量版**——**「知道是谁没到」**。

**「组 = 一组 rank」的抽象在主核里有对照：PostgreSQL 的并行查询组（`ParallelContext`）。** **PG 的并行查询有一个「leader worker」与若干「parallel worker」**，**它们共享一个 `ParallelContext`**——**「一组协同执行的进程」**。

**而有一处主核明显更强：「通信与计算的交织要被显式建模」。** **PG 的并行查询里，**「通信」与「计算」是通过 `ParallelHeapScan` 的共享状态间接协调的**；**DeepSpeed 的 `StagedWork` 明确把工作分成阶段**——**这个概念主核的多模态并行扫描可以借鉴**（**「把一次远程数据获取分成『发起』『等待』『消费』三阶段」**）。

**对 agent 系统的启示尤其直接**：**agent 的多进程/多机协作，通信往往是最慢的一环**——**「先把通信计量清楚，再优化」是唯一正确的顺序**。**而「每次通信都要计时」这个要求，**在 agent 里同样成立**——**但很多 agent 框架根本没做这件事**。

对 agent 工程最直接的价值有五条。其一，**「底层有差异时用能力表而不是类型分支」**：agent 的能力抽象要能问「支持吗」。其二，**「观测机制本身要有开销预算」**：agent 的埋点不能在热路径上做反射，且要能一键关闭。其三，**「统一封装 + 可切换后端」**：agent 的工具通道要能换实现而不改业务。其四，**「批量点对点合并成一次」**：agent 的并行工具调用要合并发送。其五，**「同步点要能诊断是谁卡住」**：agent 的分布式协调要能定位问题进程。
