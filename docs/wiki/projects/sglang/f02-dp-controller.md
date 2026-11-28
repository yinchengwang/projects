---
project: sglang
feature: dp-controller
title: 数据并行控制
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/data_parallel_controller.py
    symbols: [DataParallelController, LoadBalanceMethod]
  - path: python/sglang/srt/managers/data_parallel_controller.py
    symbols: [WorkerPortHandshake, DPRoutingUnavailable, DPBudget]
---

# 数据并行控制

## 一句话职责

在数据并行下决定「每个请求交给哪个 rank」：维护各 rank 的负载、做负载均衡路由、并在 rank 数量变化时重新编组。

## 机制是什么

数据并行（DP）是「**每个 rank 跑一个完整的模型副本，各自处理不同的请求**」。它比张量并行简单——**rank 之间几乎不通信**——但它有一个数据并行特有的难题：

**「哪个请求去哪个 rank」直接影响性能。**

**原因在 KV cache 的分布。** 每个 rank 有自己的 KV cache 池。**如果把所有请求都路由到 rank 0，rank 0 的显存会被它的 KV 占满，其他 rank 全空转**——**最坏情况下有效吞吐降到 1/N**。

**但「轮询分配」也不对。** 因为请求长度差异巨大——**一个 10K token 的请求和一个 10 token 的请求，对 KV 池的压力差 1000 倍**。**轮询会让某个 rank 被一个长请求占满，而其他 rank 空闲**。

**所以 DP 的负载均衡必须考虑「token 量」而不是「请求数」。** 这就是 `LoadBalanceMethod` 有四种方法的原因：

```python
class LoadBalanceMethod(Enum):
    """Load balance method."""

    ROUND_ROBIN = auto()
    FOLLOW_BOOTSTRAP_ROOM = auto()
    TOTAL_REQUESTS = auto()
    TOTAL_TOKENS = auto()
```

**四种方法对应四种均衡视角**：

- **`ROUND_ROBIN`**：最简单，**完全不看负载**——**零成本但最差**；
- **`FOLLOW_BOOTSTRAP_ROOM`**：**跟随 bootstrap 阶段测出的容量**——**在启动时测一次，之后按比例分配**；
- **`TOTAL_REQUESTS`**：按「在处理的请求数」均衡；
- **`TOTAL_TOKENS`**：按「在处理的 token 数」均衡——**最准但要维护 token 计数**。

**第二个困难是「rank 数量会变」。** 弹性伸缩意味着 rank 可以被加进来、拿掉。**这不只是「多几个 rank」，而是要重新分配请求、重新计算负载、重新握手**。

**第三个困难是「某个 rank 不可用时怎么办」。** 网络故障、进程崩溃——**请求已经分配给它的怎么办？**

## 怎么实现的

**`DPBudget` 是负载均衡的核心数据结构**：

```python
class DPBudget:
    def __init__(self, num_dp_ranks: int):
    def update_budget(self, loads):
    def dispatch(self, method: LoadBalanceMethod, estimated_tokens: int = 0):
```

**三个方法的语义清晰**：`update_budget` 用当前负载更新预算，`dispatch` 按指定方法选出目标 rank。

**`dispatch` 带一个 `estimated_tokens` 参数**——**「预估的 token 数」**。**这是关键**：**在请求还没跑之前，它的 token 数是未知的**（取决于模型会生成多少）。**所以负载均衡用的是「预估」**。**「预估不准就会失衡」是这套机制的根本不确定���**。

**`DPRoutingUnavailable(RuntimeError)` 是一个专门的异常**——**「没有可用的路由目标」**。**用专门的异常而不是返回 None 或抛通用错误，说明「所有 rank 都不可用」是一个需要被上层明确处理的正常状态**——**上层多半要把它转成「稍后重试」而不是「内部错误」**。

**`WorkerPortHandshake` 是「端口握手」**——**rank 之间的通信端口在启动时协商**。**注意它用的是「端口」而不是「socket 路径」或「服务发现」**——**这是进程同机部署的做法**（DP 的 rank 通常在同一台机器上）。

**`DataParallelController` 的方法清单揭示了它的全部职责**：

| 方法 | 职责 |
|---|---|
| `_send_to_worker` / `send_to_all_workers` / `send_control_message` | 三种发送方式 |
| `update_active_ranks` | 更新活跃 rank 集合 |
| `add_elastic_workers` / `remove_elastic_workers` | 弹性增删 rank |
| `_dispatch_elastic_scale_request` / `_dispatch_elastic_scale_update` | 弹性伸缩的消息转发 |
| `_routable_workers` | 当前可路由的 rank 列表 |
| `_refresh_active_workers` | 刷新活跃集合 |
| `refresh_load_budget` | 刷新负载预算 |
| `dispatching_with_trace` / `dispatch_batch_generate` / `dispatch_batch_embedding` | 三种派发入口 |
| `init_dispatcher` | 初始化派发器 |

**「三种发送方式」的区分很有意思**：

- `_send_to_worker(slot, obj)`：**发给指定的某一个**；
- `send_to_all_workers(obj)`：**发给所有 worker**；
- `send_control_message(obj)`：**发控制消息**——**控制消息与数据消息分开，这是「不同流量特征分通道」**（见 [f01](f01-tp-worker.md)）。

**`send_control_message` 与 `send_to_all_workers` 的区别在于语义**：**「发给所有 worker 的数据」与「控制指令」是两种东西**——**控制消息通常不要求回复，数据消息可能要求**。

**弹性伸缩的四个方法构成一组**：`add_elastic_workers(slot_offset, slot_count)` 与 `remove_elastic_workers(...)` 带 **`slot_offset` 与 `slot_count`**——**「槽位」是抽象的，不是「进程」**。**这说明弹性 rank 是被分配到「槽位」上的**，**槽位号是稳定的标识，rank 的实际进程可以换**。

**这与 [e04](e04-moe-kernels.md) 里「逻辑 id 与物理 id 分离」是同一个模式**——**「槽位」是逻辑位置，「worker」是物理实例**。

**`_routable_workers` 与 `_refresh_active_workers` 分成两个方法，说明「活跃」与「可路由」是两个概念**——**「活跃」是心跳意义上的，「可路由」是「能接受新请求的」**。**「一个 rank 活着但暂时不能接活」是真实存在的情况**（比如正在加载权重、正在恢复）。

**`refresh_load_budget` 是显式的刷新入口**——**它不是每次派发都算的**，说明**负载预算有缓存**。**「负载数据不需要每次都精确」是性能与准确性的权衡**。

**`dispatching_with_trace(req, refresh_load_budget=True)` 带一个 `refresh_load_budget` 布尔开关**——**「派发时是否顺便刷新预算」**。**这暴露了一个真实的权衡**：**刷新预算更准但更贵**。**默认 True 说明「准确性优先」，但允许关掉说明「热路径上要省开销」**。

**`dispatch_batch_generate` 与 `dispatch_batch_embedding` 分开**——**生成与嵌入是两种负载特征**（嵌入是一次性大计算，生成是长尾小步）。

## 关键取舍

**源码事实：** `LoadBalanceMethod` 枚举含 `ROUND_ROBIN` / `FOLLOW_BOOTSTRAP_ROOM` / `TOTAL_REQUESTS` / `TOTAL_TOKENS`，并提供 `from_str` 类方法。

**源码事实：** `DPBudget` 有 `update_budget(loads)` 与 `dispatch(method, estimated_tokens=0)`；`dispatch` 带 `estimated_tokens` 预估参数。

**源码事实：** 存在专门的 `DPRoutingUnavailable(RuntimeError)`；`WorkerPortHandshake` 用端口做握手。

**源码事实：** `DataParallelController` 的发送方法分三种：`_send_to_worker(slot, obj)` / `send_to_all_workers(obj)` / `send_control_message(obj)`。

**源码事实：** 弹性伸缩方法为 `add_elastic_workers(slot_offset, slot_count)` / `remove_elastic_workers(slot_offset, slot_count)`，另有 `_dispatch_elastic_scale_request` / `_dispatch_elastic_scale_update`。

**源码事实：** `_routable_workers` 与 `_refresh_active_workers` 是两个独立方法；`refresh_load_budget` 是显式刷新入口；`dispatching_with_trace(req, refresh_load_budget=True)` 带刷新开关。

**架构推论：** 「按 token 数均衡比按请求数均衡更准」的根源是**「KV cache 的占用与 token 数成正比，而与请求数无关」**。**一个 10K token 的请求占用 1000 倍于 10 token 的请求的 KV**。**所以按请求数均衡会严重低估负载**。**这条推论对任何「请求长度差异大」的场景都成立**。

**架构推论：** 「用预估 token 数」是**无法回避的不确定性**。**请求的真实长度在派发时未知**，所以只能预估。**这意味着负载均衡的效果上限由预估精度决定**——**而预估不准时的后果不是「不均衡」而是「某个 rank 显存爆掉」**。

**架构推论：** 「槽位」抽象让弹性扩缩与物理实例解耦。**加一个 rank 不需要改所有引用它的数据结构，只要占用一个新的槽位号**。**代价是多了一层间接**——**但这层间接换来了「扩缩容不影响逻辑标识」的灵活性**。

**架构推论：** 「活跃」与「可路由」分离，反映了**「进程活着」与「进程能干活」是两件事**。**分布式系统的真实状态机里，「活着但不能接活」是常态**（加载中、恢复中、过载保护中）。**把两者混为一谈会让「看起来健康」的 rank 接收请求然后失败**。

**架构推论：** 「派发时是否刷新预算」做成开关，是**热路径上的经典权衡**。**每次派发都刷新意味着每次都要问所有 rank 的负载（一次通信）**，**这对毫秒级的派发路径是显著开销**。**做成可选参数而非硬编码，是把权衡交给调用方**。

对 agent 工程最直接的价值有五条。其一，**「按 token 量均衡比按请求数均衡准」**：agent 的并发会话长度差异极大，**按会话数分配会让某些实例被长会话占满**。其二，**「请求长度只能预估」**：agent 分配任务时，**预估不准的后果是某个实例过载**。其三，**「槽位与实例分离」**：agent 的模型实例池若支持动态扩缩，这个抽象必需。其四，**「活着不等于能干活」**：agent 的实例健康检查要区分「进程在」与「能接请求」。其五，**「控制消息与数据消息分通道」**：agent 实例池的扩缩指令不该与推理请求混在一条队列里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController` | 数据并行控制器主体 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `LoadBalanceMethod` | 负载均衡方法枚举（四种） |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DPBudget` | 负载预算与派发决策 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `WorkerPortHandshake` | worker 端口握手 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DPRoutingUnavailable` | 无可路由目标的异常 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.add_elastic_workers` | 按槽位增加弹性 worker |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.remove_elastic_workers` | 按槽位移除弹性 worker |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController._routable_workers` | 当前可路由的 worker 列表 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.refresh_load_budget` | 刷新负载预算 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.send_control_message` | 控制消息通道 |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.dispatching_with_trace` | 派发入口（带刷新开关） |
| `python/sglang/srt/managers/data_parallel_controller.py` | `DataParallelController.init_dispatcher` | 初始化派发器 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/data_parallel_controller.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/data_parallel_controller.py)
- [sglang 文档：数据并行与负载均衡](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [SGLang 论文（SOSP'24）](https://arxiv.org/abs/2312.07104)

## 与主核 / AI 的关系

sglang 的数据并行控制与主核（多模态数据库内核）的**连接池 + 查询路由**在问题形式上高度一致：**「有一组等价的资源，来了一个请求，该给谁」**。但两者的均衡依据差别很大，而这个差别直接决定了各自适合什么负载。

**「按什么计量负载」是核心分歧。** 主核的连接池按**连接数**计量（一个连接一个后端进程）；sglang 的 DP 按**token 数**计量。**为什么不同？** 因为主核的后端进程是**通用**的——它处理任何 SQL，负载由查询复杂度决定，而**连接池层面看不到查询复杂度**（那是执行计划阶段才知道的）；**sglang 的 DP 层面能直接看到 token 数**，因为请求在派发时就有 token 估算。

**这引出一条普遍规律：「均衡的计量单位要选在最接近资源消耗的那个层面」。** 主核如果想按查询复杂度均衡，**均衡就得下沉到执行器层**——而 PostgreSQL 确实有「按查询负载分配 worker」的研究方向。**sglang 天然做到了，因为它的负载单元（token）就是资源消耗的直接度量**。

**「预估 vs 精确」的处境也不同。** 主核的连接分配是**精确的**——分配一个连接就是分配一个后端进程，负载立刻确定；sglang 的 DP 分配是**预估的**——**派发时请求还没跑，真实 token 数未知**。**这是「资源消耗发生在被分配的资源内部，且不可预知」造成的**，而这正是数据库的「查询成本估算」要解决的问题。

**「槽位与实例分离」在主核里有更成熟的对应。** PostgreSQL 的「standby」有槽位（`pg_basebackup` 建的复制槽）、有实例、有「同步/异步」的连接关系——**逻辑槽位与物理副本是分开的**，因为复制槽的生命周期与副本的生命周期不同。**sglang 的弹性槽位是同一个模式**。

**「活着不等于能干活」在主核里是常态。** PostgreSQL 的后端进程有 `pg_stat_activity` 的状态（active / idle / idle in transaction），**「idle in transaction」就是一个「活着但不干活」的状态**，而且它有害（持有锁、阻塞 vacuum）。**sglang 把「活跃」与「可路由」分成两个方法，与主核的状态分类是同源的认识**。

**「控制消息与数据消息分通道」在数据库里是硬性要求。** PostgreSQL 把复制流（`walreceiver`）、查询连接、内部控制消息分成不同的进程与不同的 socket——**因为复制流量大且不敏感延迟，查询延迟敏感**。**sglang 把权重更新与前向计算分通道（见 [f01](f01-tp-worker.md)）、把控制消息与数据消息分通道，是完全一致的做法**。

**「轮询是最简单的均衡，也是最差的」两边都成立。** 主核的连接池在连接开销低时轮询足够好；sglang 的 `ROUND_ROBIN` 在请求长度均匀时也够用。**但一旦请求长度差异大，轮询就会把长请求全堆到某些 rank 上**。**「均衡策略的必要性由负载方差决定」是一条通用规律**。

对 agent 工程最直接的价值有五条。其一，**「按 token 量均衡比按请求数均衡准」**：agent 的并发会话长度差异极大，按会话数分配会让某些实例被长会话占满。其二，**「请求长度只能预估」**：agent 分配任务时，预估不准的后果是某个实例过载。其三，**「槽位与实例分离」**：agent 的模型实例池若支持动态扩缩，这个抽象必需。其四，**「活着不等于能干活」**：agent 的实例健康检查要区分「进程在」与「能接请求」。其五，**「控制消息与数据消息分通道」**：agent 实例池的扩缩指令不该与推理请求混在一条队列里。
