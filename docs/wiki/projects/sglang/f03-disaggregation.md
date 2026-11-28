---
project: sglang
feature: disaggregation
title: PD 分离
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/disaggregation/prefill.py
    symbols: [SchedulerDisaggregationPrefillMixin, PrefillBootstrapQueue]
  - path: python/sglang/srt/disaggregation/decode.py
    symbols: [SchedulerDisaggregationDecodeMixin, DecodeTransferQueue]
  - path: python/sglang/srt/disaggregation/utils.py
    symbols: [TransferBackend, MetadataBuffers, KVClassType]
---

# PD 分离

## 一句话职责

让 prefill 与 decode 跑在不同的机器上：prefill 机器算完 prompt 后把 KV 传给 decode 机器，decode 机器接着逐 token 生成。

## 机制是什么

**prefill 与 decode 是两种截然不同的负载。**

- **prefill**：一次处理整个 prompt（可能几千 token），**计算密集**——每个 token 都要过一次全部的矩阵乘；
- **decode**：每步只生成 1 个 token，**带宽密集**——要读整个 KV cache，但算力只用一点点。

**把它们放在同一台机器上，必然有一方被浪费**：算力强的卡（如 H100）跑 decode 时算力闲着，带宽弱的卡跑 prefill 时瓶颈在计算。**而它们的负载特征与最优硬件配比完全不同**。

**PD 分离（prefill / decode disaggregation）就是把它们拆到不同机器上，各自用最适合的硬件**——prefill 用算力强的、decode 用带宽大且数量多的。

**但拆分带来一个本质困难：KV 必须跨机器传。**

一个 10K token 的 prompt，其 KV 可能有好几百 MB。**把它从 prefill 机器传到 decode 机器，是一笔可观的网络流量**——**如果网络比计算还慢，拆分就变成负优化**。

**所以 PD 分离的核心不是「怎么拆」，而是「**传输怎么与计算重叠**」**。prefill 算完的那一刻，KV 已经就绪；**传输要在这之后立刻开始，同时 decode 机器准备接收**。**如果传输时间超过了 decode 机器处理其他请求的时间还好，否则就成了瓶颈。**

**第三个困难是「谁把请求发给谁」。** prefill 机器不知道 decode 机器的忙闲程度，**需要一个「引导服务」来配对**——这就是 `BOOTSTRAP_SERVER`。

## 怎么实现的

**`KVClassType` 枚举定义了参与 PD 分离的五种角色**：

```python
class KVClassType(Enum):
    KVARGS = "kvargs"
    MANAGER = "manager"
    SENDER = "sender"
    RECEIVER = "receiver"
    BOOTSTRAP_SERVER = "bootstrap_server"
```

**五种角色对应五种进程/对象**：

| 角色 | 职责 |
|---|---|
| `KVARGS` | 传输参数（地址、端口、大小） |
| `MANAGER` | 传输的管理者 |
| `SENDER` | 发送方（prefill 侧） |
| `RECEIVER` | 接收方（decode 侧） |
| `BOOTSTRAP_SERVER` | 引导服务（配对 prefill 与 decode） |

**「把传输参数本身作为一个类」很有意思**——**它意味着「传什么」与「怎么传」是分开的**，**参数可以先通过控制通道传，再建立数据通道**。

**`TransferBackend` 枚举定义了传输的实现方式**——**不同的传输后端（RDMA、TCP、Mooncake 等）在同一套流程下可替换**。

**`MetadataBuffers` 是「元数据缓冲区」**（691 行处定义，1058 行处 `TransferBackend` 之前）。**KV 传输不只传 KV 数据本身，还要传「这些 KV 在什么位置、多长、对应哪个请求」等元数据**。**「元数据与数据分开传输」是所有分布式存储的通用做法**。

**`NetworkTransferWaiter` 是「等待传输完成」的对象**——**异步传输必须有对应的等待句柄**。

**`ReqToMetadataIdxAllocator` 分配「请求 → 元数据索引」的映射**——**传输的元数据要按请求索引存**，因为一批请求的 KV 是打包传的。

**`CustomizedInfoError(ValueError)` 是一个自定义异常**——**「自定义信息」不合法时抛出**。

**`SchedulerDisaggregationPrefillMixin` 与 `SchedulerDisaggregationDecodeMixin` 是 mixin 而不是子类**——**这是关键的设计选择**。**mixin 的意思是「把 PD 分离的能力混入调度器」**，而不是「PD 分离是调度器的一个子类」。

**为什么用 mixin？因为调度器有多种形态**（普通、投机解码、PD 分离、PD 分离 + 投机解码……），**每种组合都需要 PD 分离的能力**。**用继承会产生组合爆炸**（DPDisaggScheduler、DPDisaggSpecScheduler、…），**用 mixin 则可以自由组合**。**这与 [e04](e04-moe-kernels.md) 里的「元数据可以嵌套自己」是同一个设计哲学——用组合代替继承的枚举**。

**`PrefillBootstrapQueue` 是 prefill 侧的「引导队列」**——**它排队等待与 decode 侧配对**。

**`DecodeTransferQueue` 与 `DecodePreallocQueue` 是 decode 侧的两个队列**——**「传输队列」与「预分配队列」分开**。**这个区分很重要**：**decode 机器要提前为即将到来的请求分配槽位**（预分配），**但 KV 还没到**（还在传输队列里等着）。**「先占位后到货」正是 [c04](c04-memory-pool.md) 里 `ReqToTokenPool.alloc` 的用法**。

**`decode.py` 有 4619 行、`prefill.py` 有 2208 行**——**decode 侧复杂得多**。**这是合理的：decode 侧要处理「KV 还在路上」的所有中间状态**，而 prefill 侧算完就传走，状态简单。

**`_DeviceRows`、`_HostStagedAdmissionStats`、`_PendingPublish`、`_PendingReceive` 这些内部结构**（decode.py 的类清单里）说明**decode 侧要同时管理「设备侧的数据行」「主机侧暂存」「待发布」「待接收」四种中间状态**。**「主机侧暂存」的存在说明传输是分阶段的**：**KV 先到主机内存，再搬到设备**——**这样可以与设备的分配同步**。

**`CLIP_MAX_NEW_TOKEN` 常量说明「生成长度有上限」**——**在 PD 分离下这个上限更重要**，因为 decode 侧要为整个生成过程预留空间。

## 关键取舍

**源码事实：** `KVClassType` 枚举含 `KVARGS` / `MANAGER` / `SENDER` / `RECEIVER` / `BOOTSTRAP_SERVER` 五值；`get_kv_class(transfer_backend, class_type)` 按后端与角色取实现。

**源码事实：** `TransferBackend` 为枚举（传输实现可替换）；`MetadataBuffers` 为元数据缓冲结构；`NetworkTransferWaiter` 为异步传输等待对象；`ReqToMetadataIdxAllocator` 分配请求到元数据索引的映射；`CustomizedInfoError(ValueError)` 为自定义信息错误。

**源码事实：** prefill 侧用 `SchedulerDisaggregationPrefillMixin` + `PrefillBootstrapQueue`；decode 侧用 `SchedulerDisaggregationDecodeMixin` + `DecodeTransferQueue` + `DecodePreallocQueue`；两侧均为 **mixin** 而非子类。

**源码事实：** decode.py（4619 行）含 `_DeviceRows` / `_HostStagedAdmissionStats` / `_PendingPublish` / `_PendingReceive` / `DecodeReqToTokenPool` / `HybridMambaDecodeReqToTokenPool` 等内部结构；prefill.py（2208 行）含 `_DeviceRows` / `PrefillBootstrapQueue`；常量 `CLIP_MAX_NEW_TOKEN`。

**架构推论：** 「用 mixin 而非继承」是**「组合优于继承」**的直接应用。**PD 分离不是一个「调度器的种类」，而是「调度器的一项能力」**——它要与投机解码、多模态、DP 等特性自由组合。**用继承枚举组合会导致类的数量指数增长**。

**架构推论：** 「先占位后到货」是**分布式资源分配的标准两阶段模式**。**如果等 KV 到了再分配槽位，传输延迟就直接变成请求延迟；先占位则传输可以与准备并行**。**代价是要处理「占了位但 KV 没到」这个中间态**——`DecodePreallocQueue` 与 `DecodeTransferQueue` 的分离就是为此。

**架构推论：** 「元数据与数据分开传输」是因为**两者的量级与到达时机不同**。**KV 数据是几百 MB 的连续块，元数据是几 KB 的索引**；**元数据必须先到（否则不知道往哪写），数据后到**。**「小而先到的控制信息 + 大而后到的数据」是所有分布式传输的标准分层**。

**架构推论：** 「引导服务做配对」是因为**prefill 与 decode 的忙闲状态互相不可见**。**没有中心配对，prefill 机器只能随机选一个 decode 机器**——**而 decode 机器可能已经满了**。**引入一个协调者增加了延迟，但换来了全局均衡**。

**架构推论：** 「prefill 侧简单、decode 侧复杂」这个不对称，反映了**「谁承担等待谁就更复杂」**。**prefill 算完就走，decode 要等、要管中间态、要管最终交付**。**在分布式流水线里，下游永远比上游复杂**——数据库的 WAL 接收端也比生成端复杂。

对 agent 工程最直接的价值有五条。其一，**「prefill 与 decode 是两种负载」**：agent 的「长上下文预处理」与「逐 token 生成」**同样是两种截然不同的负载**，**如果它们可以拆开跑，agent 的模型服务也能拆**。其二，**「组合优于继承」**：agent 的「PD 分离」「投机解码」「多模态」这些特性应该可自由组合，**用继承枚举会爆炸**。其三，**「先占位后到货」**：agent 的跨服务调用（工具结果从远端来）**应该先占好上下文槽位再等数据**。其四，**「小而先到的控制信息 + 大而后到的数据」**：agent 的工具调用协议**元数据要先到、数据后到**。其五，**「等待方更复杂」**：agent 的任何「上游算完就交付、下游要管中间态」的流水线，下游的实现复杂度必然更高。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/disaggregation/prefill.py` | `SchedulerDisaggregationPrefillMixin` | prefill 侧的 PD 能力（mixin） |
| `python/sglang/srt/disaggregation/prefill.py` | `PrefillBootstrapQueue` | prefill 侧等待配对的引导队列 |
| `python/sglang/srt/disaggregation/prefill.py` | `_DeviceRows` | 设备侧数据行管理 |
| `python/sglang/srt/disaggregation/decode.py` | `SchedulerDisaggregationDecodeMixin` | decode 侧的 PD 能力（mixin） |
| `python/sglang/srt/disaggregation/decode.py` | `DecodeTransferQueue` | KV 传输队列 |
| `python/sglang/srt/disaggregation/decode.py` | `DecodePreallocQueue` | 槽位预分配队列 |
| `python/sglang/srt/disaggregation/decode.py` | `_HostStagedAdmissionStats` | 主机侧暂存统计 |
| `python/sglang/srt/disaggregation/decode.py` | `_PendingPublish` / `_PendingReceive` | 待发布 / 待接收的中间态 |
| `python/sglang/srt/disaggregation/decode.py` | `DecodeReqToTokenPool` | decode 侧专用的请求-槽位映射 |
| `python/sglang/srt/disaggregation/utils.py` | `TransferBackend` | 传输后端枚举 |
| `python/sglang/srt/disaggregation/utils.py` | `KVClassType` | 五种 PD 角色枚举 |
| `python/sglang/srt/disaggregation/utils.py` | `MetadataBuffers` | 传输元数据缓冲 |
| `python/sglang/srt/disaggregation/utils.py` | `NetworkTransferWaiter` | 异步传输等待句柄 |
| `python/sglang/srt/disaggregation/utils.py` | `ReqToMetadataIdxAllocator` | 请求到元数据索引的分配 |
| `python/sglang/srt/disaggregation/utils.py` | `CustomizedInfoError` | 自定义信息不合法异常 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/disaggregation/utils.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/disaggregation/utils.py)
- [sglang 源码：python/sglang/srt/disaggregation/decode.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/disaggregation/decode.py)
- [sglang 文档：PD 分离部署](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [DistServe：prefill 与 decode 分离（OSDI'24）](https://www.usenix.org/conference/osdi24/presentation/zhong-yinmin)

## 与主核 / AI 的关系

sglang 的 PD 分离与主核（多模态数据库内核）的**「日志先行」架构**（WAL 先写日志、数据异步刷盘）在结构上惊人地相似——**两者都是「把一件事拆成两半，让后半段可以并行、可以独立扩展」**——但拆的边界与动机完全不同。

**「拆分的动机」决定了拆法的形态。** 数据库拆 WAL 与刷盘，是因为**日志必须先落（durability）、数据可以后落（performance）**——**「顺序是被正确性强制的」**；PD 分离拆 prefill 与 decode，是因为**两者的硬件配比不同**——**「拆分是为了各配各的硬件」**。**前者是「顺序约束驱动的拆分」，后者是「资源异构驱动的拆分」**。

**「谁先谁后」在两处都是强制的，但强制的原因不同。** 数据库是「日志必须先」因为**崩溃后数据不能丢**；PD 分离是「prefill 必须先」因为**decode 需要 KV 才能算**。**前者是持久性要求，后者是数据依赖**。

**「中间产物的传输」两边都有，但传输的东西与时机不同。** 数据库的 WAL 是**本机磁盘写**，量小、顺序写、有页对齐；PD 分离的 KV 是**跨机网络传**，量大、要考虑分块与乱序。**「本机持久化」与「跨机传输」是两个难度等级的问题**。

**「先占位后到货」在数据库里有精确对应：WAL 刷盘时的 buffer 状态。** PostgreSQL 的 dirty page 在刷盘前先在共享内存里被标记，**「数据已产生但尚未持久化」是一个明确的中间态**。PD 分离的 `DecodePreallocQueue` 与 `DecodeTransferQueue` 分离是同一件事：**「已分配槽位但数据未到」必须是可表达的状态**。

**「引导服务做配对」在数据库里对应「WAL sender / receiver 的建立」。** PostgreSQL 的流复制里，**standby 主动去连 primary**（而不是 primary 推给 standby），**理由是 standby 知道自己的状态、知道自己准备好了**。**PD 分离的 `BOOTSTRAP_SERVER` 是同一个思路的变体——由一个中心做配对**。

**「组合优于继承」在数据库的演进里有完整对照。** PostgreSQL 的复制模式（原生物理复制、逻辑复制）**不是靠继承 `PostgresProcess` 的子类实现的**，而是**靠一整套钩子函数与配置开关**（`wal_level`、`max_wal_senders`、输出插件的回调）。**「用配置与钩子组合特性，而不是用继承枚举组合」是 PostgreSQL 二十年演进得出的结论**——sglang 的 mixin 方案是同一个结论的另一种实现。

**「下游比上游复杂」两边都成立。** 数据库的 WAL 接收端（standby）要比生成端（primary）复杂得多；PD 分离的 decode 侧（4619 行）要比 prefill 侧（2208 行）复杂得多。**「在流水线里，承担等待与状态管理的一方更复杂」是一条普遍规律**。

对 agent 工程最直接的价值有五条。其一，**「prefill 与 decode 是两种负载」**：agent 的「长上下文预处理」与「逐 token 生成」同样是两种截然不同的负载，如果它们可以拆开跑，agent 的模型服务也能拆。其二，**「组合优于继承」**：agent 的「PD 分离」「投机解码」「多模态」应该可自由组合，用继承枚举会爆炸。其三，**「先占位后到货」**：agent 的跨服务调用应该先占好上下文槽位再等数据。其四，**「小而先到的控制信息 + 大而后到的数据」**：agent 的工具调用协议元数据要先到、数据后到。其五，**「等待方更复杂」**：agent 的任何「上游算完就交付、下游要管中间态」的流水线，下游的实现复杂度必然更高。
