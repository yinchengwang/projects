---
project: sglang
feature: attn-backend-contract
title: 注意力后端契约
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/layers/attention/base_attn_backend.py
    symbols: [AttentionBackend, SharedReadEnds]
  - path: python/sglang/srt/layers/attention/attention_registry.py
    symbols: [ATTENTION_BACKENDS, OOT_LINEAR_ATTENTION_BACKENDS]
---

# 注意力后端契约

## 一句话职责

定义「一个注意力实现必须能做什么」的契约——元数据怎么准备、CUDA 图里放什么、哪些能力它支持——并用一张注册表把实现与配置对上。

## 机制是什么

注意力是推理里最吃显存带宽的一环，也是**最需要按硬件与模型形态换实现**的一环。FlashAttention、FlashInfer、FlexAttention、MLA、SSM、线性注意力……**每种实现的元数据布局、是否支持图捕获、是否支持稀疏、是否支持跨 rank 合并，全都不同**。

**如果这些差异直接渗进模型层，模型代码就没法写了。** 所以必须有契约：**模型层只说「我要做注意力」，后端自己决定怎么算**。

**但契约的设计难度远超「定义几个方法」。** 真正的困难有三个：

**困难一：元数据准备的时机与 CUDA 图的关系。** CUDA 图要求「捕获时记录的 kernel 序列在重放时能原样执行」。**但每一步的批大小、序列长度都不同**——所以必须把「随批变化的部分」（元数据）提前算好、放进固定形状的缓冲区，把「不随批变化的部分」（kernel 本身）放进图里。**于是「元数据准备」要分成两半：一半在图外、一半在图内。**

**困难二：能力差异的表达。** 「支持不支持图捕获」「支持不支持稀疏注意力」「支持不支持跨 rank 的 LSE 合并」——**这些都是布尔能力位**，而调用方需要根据它们走不同路径。

**困难三：注册机制的选择。** 用类注册器（继承 + 装饰器）还是用数据表（模块级常量字典）？**前者类型安全、后者扁平易扩展**。

## 怎么实现的

**`AttentionBackend` 是抽象基类，它的 docstring 就是整份契约**：

```
Forward-data init contract (3 methods):

  - ``init_forward_metadata(fb)`` — eager entry point. Default is a wrapper
    that calls ``_out_graph(fb)`` then ``_in_graph(fb)``. Backends may
    override to keep an independent eager body.
  - ``init_forward_metadata_out_graph(fb, in_capture=False)`` — per-iter
    metadata prep, runs outside ``with graph.capture():``. Capture
    sites pass ``in_capture=True``; replay/eager use the default
    ``False``. Backends read ``in_capture`` only when capture / replay
    bodies diverge.
  - ``init_forward_metadata_in_graph(fb)`` — graph-recordable static-shape
    GPU op, runs inside ``with graph.capture():`` at capture time and
    is auto-replayed by ``graph.replay()``. Default is no-op.
```

**三个方法对应「图外准备 / 图内准备 / 统一入口」**，职责划分非常清楚：

- **`init_forward_metadata_out_graph(fb, in_capture=False)`** 在 `with graph.capture():` **之外**运行，是「每次迭代都要做的、与批形状相关」的准备工作；
- **`init_forward_metadata_in_graph(fb)`** 在 `with graph.capture():` **之内**运行，是「形状固定、可以录进图」的 GPU 操作，**重放时自动执行**；
- **`init_forward_metadata(fb)`** 是统一入口，默认实现就是「先 out_graph 再 in_graph」两段。

**`in_capture` 参数解决了一个很实际的矛盾**：**捕获时与重放时需要准备的东西可能不同**（捕获时要按最大形状准备，重放时可能只需要用已备好的）。注释说「Backends read `in_capture` only when capture / replay bodies diverge」——**这是一个「按需读取」的参数，默认不读**，**不增加实现的负担**。

**契约还写明了向后兼容策略**：

> The legacy ``init_forward_metadata_capture_cuda_graph`` and
> ``init_forward_metadata_replay_cuda_graph`` overrides are fully
> deprecated and removed from the ABC: out-of-tree backends overriding
> those must migrate to ``init_forward_metadata_out_graph(fb, in_capture)``.

**「老方法已从抽象基类里彻底移除」**——不是保留但标记废弃，而是**直接删掉**。**这样「忘记迁移」会在实例化时立刻失败（抽象方法未实现），而不是静默地不被调用**。**这是「强制迁移」的正确做法**——**留着一个 deprecated 的空实现，等于允许旧实现继续存在但行为错误**。

**能力位是一组类属性**，每一行都是一种「后端之间的真实差异」：

```python
plans_padded_extend_rows: bool = False
supports_ragged_verify_graph: bool = False
max_window_sub_pools: int = 1
supports_dcp_target_verify: bool = False
```

**`plans_padded_extend_rows` 的注释解释了一个非常具体的耦合**：

> Whether extend metadata covers the rows MLP sync pads the batch to, so attention takes the padded queries rather than only the real rows.

**「MLP 的同步会把批补齐到固定长度，而注意力要不要读那些补齐的行」**——这是一个**跨算子的隐式约定**：MLP 补了行，注意力必须知道这些行存在（否则行数对不上）。**这类「一个算子的补齐行为影响另一个算子的元数据」的耦合，是 GPU 编程里最难排查的一类 bug**——所以用能力位显式声明。

**`max_window_sub_pools` 是个整数上限而非布尔**——**「一个 runner 的层最多能通过几个窗口子池做注意力」**。**不是「支持不支持」而是「最多几个」**，这说明**这个维度是连续而非二元的**。

**`supports_dcp_target_verify` 的注释写得很细**：

> Whether target verify runs correctly under decode context parallelism:
> each rank reads its shard of the DCP-widened pages with the global causal
> bound and returns its LSE for the cross-rank merge.

**「每个 rank 读自己那份分片、带全局因果边界、返回自己的 LSE 供跨 rank 合并」**——**LSE（log-sum-exp）是 softmax 跨分片合并的关键**。**「能不能参与跨 rank 合并」是一个必须显式声明的能力**，因为**错误的 LSE 合并不会报错，只会给出错误的数值**。

**`window_capacity_children()` 这个方法返回「包装型后端把各层注意力交给哪些子后端」**：

```python
def window_capacity_children(self) -> list:
    """The backends a wrapper runs its layers' attention through, whose
    window capacity binds in its place; none for a leaf."""
    return []
```

**「叶后端返回空列表，包装型后端返回它的子后端」**——**这是一棵后端树的遍历入口**。**「窗口容量由子后端绑定」** 说明窗口容量这个属性**沿着树向下传递**。

**`SharedReadEnds` 枚举刻画了「共享数据在哪里被读完」**：

```python
class SharedReadEnds(Enum):
    """Where an attention backend finishes reading the shared data"""

    PRE_REPLAY = 1  # After the init_forward_metadata_out_graph
    IN_REPLAY = 2   # After the init_forward_metadata_in_graph
    POST_REPLAY = 3 # Metadata snapshot not implemented
    UNKNOWN = 4     # not audited -> coarse whole-forward fence
```

**四个值按「多晚」排序**，注释写「Ordered by lateness: the latest end covers every child」。**`max_of` 用 `max(items, key=lambda x: x.value)` 取最大值**——**「最晚的那个覆盖所有更早的」**，这正是同步屏障（fence）的语义：**所有读到共享数据的后端都读完之后，才算读完**。

**`UNKNOWN = 4` 的注释「not audited -> coarse whole-forward fence」**——**没审计过的后端会退化成「整个前向都当屏障」，即最保守的同步**。**这是一个「不确定时选安全值」的设计**。

**`attention_registry.py` 用模块级常量字典做注册**：

```python
ATTENTION_BACKENDS = ...
OOT_LINEAR_ATTENTION_BACKENDS = ...
HYBRID_GDN_SM100_BACKENDS = ...
```

**三个常量字典分别是「普通后端」「带外（out-of-tree）线性注意力后端」「特定硬件（SM100）上的混合 GDN 后端」**。**「带外后端」单独一张表**说明**第三方实现有独立的注册通道**，**不会与内置的混在一起**。

## 关键取舍

**源码事实：** `AttentionBackend` 的 docstring 定义了三个方法契约：`init_forward_metadata(fb)`（eager 入口，默认先 out 后 in）、`init_forward_metadata_out_graph(fb, in_capture=False)`（图外逐迭代准备）、`init_forward_metadata_in_graph(fb)`（图内静态形状操作，默认 no-op）。

**源码事实：** docstring 写明老方法 `init_forward_metadata_capture_cuda_graph` / `init_forward_metadata_replay_cuda_graph` 已「fully deprecated and removed from the ABC」，树外后端必须迁移到 `init_forward_metadata_out_graph(fb, in_capture)`。

**源码事实：** 能力位含 `plans_padded_extend_rows`（是否覆盖 MLP 同步补齐的行）、`supports_ragged_verify_graph`、`max_window_sub_pools`（整数上限）、`supports_dcp_target_verify`（DCP 下返回 LSE 供跨 rank 合并）。

**源码事实：** `window_capacity_children()` 返回包装型后端把各层注意力交给的子后端，叶后端返回空列表。

**源码事实：** `SharedReadEnds` 枚举含 `PRE_REPLAY` / `IN_REPLAY` / `POST_REPLAY` / `UNKNOWN`，注释写「Ordered by lateness: the latest end covers every child」，`UNKNOWN` 注释为「not audited -> coarse whole-forward fence」；`max_of` 按 `value` 取最大。

**源码事实：** `attention_registry.py` 用模块级常量字典 `ATTENTION_BACKENDS` / `OOT_LINEAR_ATTENTION_BACKENDS` / `HYBRID_GDN_SM100_BACKENDS` 注册实现。

**架构推论：** 「图外 / 图内」两段划分是 CUDA 图的必然要求，但要做好不容易。**划分错了会有一类极难查的 bug：捕获时按形状 A 录的图，重放时按形状 B 的元数据喂进去**——**不报错，数值错**。**`in_capture` 参数的存在说明这个区分必须由后端自己把握**，代价是每个后端都要理解两者的差别。

**架构推论：** 「彻底移除老方法」而不是「保留并废弃」，是为了**让不迁移的实现立刻失败**。**保留一个 deprecated 空实现，会让旧后端继续跑但行为悄悄不对**（比如永远不准备元数据，图重放时读到脏数据）。**「快速失败」在这里优于「平滑兼容」**——因为错误的数值比启动失败危险得多。

**架构推论：** 能力位用「类属性 + 默认值」表达，而不是抽象方法，**意味着新能力加进来时所有后端自动获得安全的默认值**。**代价是「能力位多了以后，类会变成一堆布尔的集合」**——此时用 `__slots__` 或 dataclass 会更清爽，但类的形式更灵活。

**架构推论：** `SharedReadEnds` 的「取最晚者」语义是一个**「同步屏障的保守合成」**。**当多个后端读同一块共享数据时，最晚的那个读完才算读完**——**这是「不确定时选安全」原则的体现**。`UNKNOWN` 退化成整个前向当屏障，是这个原则的极端形态。

**架构推论：** 「带外后端单独一张表」说明**扩展机制与内置实现被刻意隔离**。**好处是第三方后端不会意外依赖内部实现细节；代价是它们拿不到内部后端的辅助能力**（比如某些统一的元数据处理）。

对 agent 工程最直接的价值有五条。其一，**「能力位显式声明」**：agent 若要支持多种执行后端（如本地推理 / 远端推理 / CPU 回退），**能力差异必须显式声明，不能靠运行时试错**。其二，**「不确定时选保守值」**：agent 的可观测与同步逻辑里，**「没审计过就用最保守的同步」是安全默认值**。其三，**「跨组件合并要交换中间量而非最终值」**：LSE 合并的模式对应 agent 的多分支结果聚合——**合并的是可组合的中间量，不是最终答案**。其四，**「彻底移除旧接口优于平滑废弃」**：agent 的协议演进里，**旧接口留着比删掉更危险**。其五，**「第三方扩展与内置隔离」**：agent 的插件机制若与核心耦合过深，第三方会依赖内部细节。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/layers/attention/base_attn_backend.py` | `AttentionBackend` | 注意力后端抽象基类（契约定义处） |
| `python/sglang/srt/layers/attention/base_attn_backend.py` | `SharedReadEnds` | 共享数据读完点的枚举 |
| `python/sglang/srt/layers/attention/base_attn_backend.py` | `SharedReadEnds.max_of` | 取最晚读完点（屏障合成） |
| `python/sglang/srt/layers/attention/base_attn_backend.py` | `AttentionBackend.window_capacity_children` | 包装型后端的子后端列表 |
| `python/sglang/srt/layers/attention/base_attn_backend.py` | `resolve_window_id_space` | 窗口子池的 id 空间解析 |
| `python/sglang/srt/layers/attention/attention_registry.py` | `ATTENTION_BACKENDS` | 内置后端注册表 |
| `python/sglang/srt/layers/attention/attention_registry.py` | `OOT_LINEAR_ATTENTION_BACKENDS` | 带外线性注意力后端注册表 |
| `python/sglang/srt/layers/attention/attention_registry.py` | `HYBRID_GDN_SM100_BACKENDS` | 特定硬件上的混合 GDN 后端 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/layers/attention/base_attn_backend.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/attention/base_attn_backend.py)
- [sglang 源码：python/sglang/srt/layers/attention/attention_registry.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/layers/attention/attention_registry.py)
- [FlashAttention 论文](https://arxiv.org/abs/2205.14135)

## 与主核 / AI 的关系

sglang 的注意力后端契约与主核（多模态数据库内核）的**存储访问方法接口**（AMJ）在结构上惊人地相似——**两者都是「上层说我要什么，底层决定怎么拿到」的抽象层**——但它们面对的差异维度完全不同。

**「实现的多样性」两边都有，但差异的成因不同。** 主核的访问方法有「顺序扫描 / 索引扫描 / 位图扫描 / 外部排序」等，**差异来自「数据怎么组织」**（聚簇 vs 堆表、索引类型）；sglang 的注意力后端有 FlashAttention / FlashInfer / MLA / SSM 等，**差异来自「硬件怎么算」与「模型结构怎么变」**。**主核的差异是「逻辑的」，sglang 的差异是「物理的」**——这决定了主核的后端多用策略组合（`SeqScan` + `IndexScan`），而 sglang 的后端多用能力位（布尔 + 整数上限）。

**「能力位」在数据库里对应「代价模型」与「限制条件」。** PostgreSQL 的 index AM 有一个 `amcanorder`、`amcanunique`、`amcanbackward` 的能力向量，**扫描器据此决定能否用这个索引做反向扫描、能否省去排序**。**这与 sglang 的能力位是同一个模式**：**「能不能用某条优化路径」必须被显式声明，否则优化器只能靠猜**。**PostgreSQL 早期也靠猜，后来才把能力位制度化**——因为猜错的代价是「选错计划」。

**「不确定时选保守值」两边都有，但表现不同。** 主核的 `cost_seqscan` 与 `cost_indexscan` 是估算值，**估算不准则选错计划**；sglang 的 `SharedReadEnds.UNKNOWN` 是同步点，**不确定则退化成整段屏障**。**差别在于「主核的估算错误有统计信息来纠正，sglang 的同步错误没有事后补救」**——所以 sglang 必须更保守。

**「彻底移除老接口」在数据库演进里也有先例。** PostgreSQL 在大版本里移除过一些扩展 API（`pg_class.relhasindex` 之类），**当时的争议正是「平滑废弃 vs 快速失败」**。PostgreSQL 的选择偏保守（保留一版），而 sglang 在这个内部契约上选了激进。**激进在「内部契约、无人依赖」时是对的，在「公开扩展点」时是危险的**——所以 sglang 同时保留了 `OOT_LINEAR_ATTENTION_BACKENDS` 这张独立表，**给外部实现留了迁移后的注册通道**。

**「跨分片合并要交换中间量」在数据库里有精确对应。** PostgreSQL 的并行查询要合并多个 worker 的部分聚合结果，**合并的是「部分和 + 行数」这样的可结合中间量，而不是最终结果**。sglang 的 LSE 合并同理：**softmax 的分母（sum of exp）必须跨 rank 合并，否则结果错误**。**「分布式聚合必须交换可结合的中间量」是同一条规律**——**数据库的并行聚合与推理的跨 rank 注意力是同一类问题的两个实例**。

**「图外准备 / 图内准备」在数据库里没有对应，但「重放 vs 执行」的分离有。** 主核的 WAL 重放与正常执行走不同代码路径（重放要跳过约束检查、要按 LSN 判断可见性）；sglang 的图捕获与图重放同理（重放时元数据已备好、不再准备）。**「同一段逻辑在『首次执行』与『重放』时需要不同处理」是存储系统与 GPU 系统共同的模式**。

对 agent 工程最直接的价值有五条。其一，**「能力位显式声明」**：agent 若要支持多种执行后端（本地推理 / 远端推理 / CPU 回退），能力差异必须显式声明，不能靠运行时试错。其二，**「不确定时选保守值」**：agent 的同步逻辑里，「没审计过就用最保守的同步」是安全默认值。其三，**「跨组件合并要交换中间量而非最终值」**：LSE 合并的模式对应 agent 的多分支结果聚合——**合并的是可组合的中间量**。其四，**「彻底移除旧接口优于平滑废弃」**：agent 的协议演进里，旧接口留着比删掉更危险。其五，**「第三方扩展与内置隔离」**：agent 的插件机制若与核心耦合过深，第三方会依赖内部细节。
