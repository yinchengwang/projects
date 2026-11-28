---
project: sglang
feature: cuda-graph
title: CUDA 图捕获
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/model_executor/cuda_graph_config.py
    symbols: [CudaGraphConfig, Phase, Backend]
  - path: python/sglang/srt/model_executor/cuda_graph_buffer_registry.py
    symbols: [CudaGraphBufferRegistry, GraphSlot, PaddingPolicy]
---

# CUDA 图捕获

## 一句话职责

把「每次迭代都要重新发起的一串 GPU kernel」录成一张可重放的图，让模型前向从「几千次 kernel launch」变成「一次图重放」。

## 机制是什么

GPU 上跑一个模型前向，要发起成千上万次 kernel 启动（每个 transformer 层就有十几个算子，几十层下来上千个）。**每次 kernel 启动都有 CPU 侧的开销**——参数打包、命令提交、驱动调用。

**问题在于：这个开销与批大小无关。** 批里有 1 个请求和 256 个请求，**kernel 启动次数几乎一样**（因为模型结构固定），但计算量差 256 倍。**所以批越小，kernel launch 的相对开销越大。**

**CUDA graph 的思路是「把启动序列录下来，之后重放」**——第一次执行时记录所有 kernel 及其参数，之后直接重放整个序列，**省掉几千次 CPU 侧的启动开销**。

**但 CUDA graph 有一个硬约束：形状必须固定。** 录下来的图只能处理与捕获时完全相同的形状。**而推理的批大小、序列长度每一步都在变。**

**sglang 的解法是「按形状分档」**——常见的批大小各录一张图，其余的走 eager 路径。**这就是 `Phase` 与 `Backend` 两个维度的由来**。

**第二个难题是「padding」。** 录了批大小 8 的图，实际来 5 个请求怎么办？**只能补齐到 8**——**但补齐的行必须是「无害」的**（读到什么都不能影响正确性）。**这正是 [c04](c04-memory-pool.md) 里「0 号 padding row」的用武之地**——**图捕获与内存池的 dummy 槽位是同一套机制的两端**。

**第三个难题是「显存」。** 每张图都要占显存（要保存中间张量的地址与内容）。**批越大、图越多，显存占用越可怕**。所以要有「最大批大小上限」（`max_bs`）与「显存够才录」。

## 怎么实现的

**`Phase` 区分 decode 与 prefill**：

```python
class Phase:
    DECODE = "decode"
    PREFILL = "prefill"
    ALL = (DECODE, PREFILL)
```

**「为什么必须区分 decode 与 prefill」是理解这一层的关键。** decode 阶段每步只生成 1 个 token，**序列长度不变、只变批大小**；prefill 阶段一次消化整个 prompt，**序列长度变、位置数组变**。**两者的形状变化规律完全不同，所以要分别录图**。而且性能画像也不同：decode 是带宽瓶颈、prefill 是算力瓶颈。

**`Backend` 有四种模式**：

```python
class Backend:
    TC_PIECEWISE = "tc_piecewise"
    FULL = "full"
    BREAKABLE = "breakable"
    DISABLED = "disabled"
    ALL = (FULL, BREAKABLE, DISABLED)
```

**`FULL` 是「整段前向录成一张图」**——最快，但任何形状变化都要重录。**`BREAKABLE` 是「可打断」**——图能被拆开，形状变化时只重录受影响的部分。**`TC_PIECEWISE` 是「张量并行分段」**——**TP 场景下每个 rank 录自己那段**。**`DISABLED` 是关闭。**

**这四种模式体现了一个真实的取舍**：**图捕获的收益 vs 灵活性**。`FULL` 最快但最不灵活，`BREAKABLE` 慢一点但能适应更多形状，**`DISABLED` 则是在图捕获本身出问题时的逃生舱**。

**`ALLOWED_BACKENDS_PER_PHASE` 与 `ALLOWED_KEYS_PER_PHASE` 是两张「白名单表」**：

```python
ALLOWED_BACKENDS_PER_PHASE = {...}
ALLOWED_KEYS_PER_PHASE = {...}
```

**「每个阶段允许哪些后端模式」「允许哪些配置键」——这是配置校验表。** **`ALLOWED_KEYS_PER_PHASE` 的存在说明「不同阶段能配的东西不一样」**：比如 prefill 阶段有 `full_prefill_max_req`、`full_prefill_prefix_chunk_tokens` 这些专有选项，decode 阶段没有。**「用白名单表把「阶段专属配置」显式化」避免了两类错误**：**用户给 decode 配了 prefill 的选项（静默无效），以及**代码里读了一个在某些阶段不存在的键（KeyError）。

**`PhaseConfig` 是单个阶段的配置**：

```python
@dataclasses.dataclass
class PhaseConfig:
    backend: str = Backend.DISABLED
    max_bs: Optional[int] = None
    tc_compiler: str = "eager"
    max_context_size: Optional[int] = None
    full_prefill_max_req: Optional[int] = None
    full_prefill_prefix_chunk_tokens: Optional[int] = None
    max_seq_len: Optional[int] = None
```

**注意 `max_context_size` 与 `max_seq_len` 是两个不同的字段**——**「上下文长度上限」与「序列长度上限」不是一回事**：上下文是「整个会话累计多长」，序列是「单次前向的形状维度」。**录图时约束的是后者，而前者影响资源预留。**

**`tc_compiler: str = "eager"` 说明「张量并行分段录制时用哪个编译器」**——**默认 eager 意味着「不额外编译」，这是最保守的默认值**。

**`full_prefill_prefix_chunk_tokens` 是一个非常具体的参数**——**「整段 prefill 图录到多少 token 为止」**。**因为 prefill 的序列长度可以任意大，录图不可能覆盖所有长度**，所以要定一个上限：**超过这个长度的 prefill 走 eager 路径**。**这是「用一条明确的分界线把连续的长度空间切成两段」的典型手法**。

**配置替换用了一个 `replace` 技巧**：

```python
name: replace(getattr(config, name), **(changes if name == phase else {}))
```

**`dataclasses.replace` 在构造新对象时只改指定字段**——**这避免了「先 copy 再 setattr」的样板代码**。**但注意这个表达式里 `changes` 只在 `name == phase` 时才生效**——**这是「按阶段差异化修改」的实现**。

**`CudaGraphBufferRegistry` 管理「图与缓冲区的对应关系」**，1156 行。**`GraphSlot` 是「一个图槽位」**——**它对应一个固定的形状**（一个 batch size × 一个 seq len 组合）。**`PaddingPolicy` 决定「实际批小于槽位时怎么补」**——**这是「dummy 行必须无害」这条规则的落点**。

**「槽位」这个抽象很关键**：**图捕获不是「为每个可能的批大小录一张图」，而是「维护一个槽位池，按需增长」**。**槽位池满了怎么办？** 要么拒绝更大的批（退回 eager），要么销毁重建。**`PaddingPolicy` 与槽位管理共同决定了「显存花在哪」**。

## 关键取舍

**源码事实：** `Phase` 含 `DECODE` / `PREFILL` 与 `ALL = (DECODE, PREFILL)`；`Backend` 含 `TC_PIECEWISE` / `FULL` / `BREAKABLE` / `DISABLED`。

**源码事实：** 存在 `ALLOWED_BACKENDS_PER_PHASE` 与 `ALLOWED_KEYS_PER_PHASE` 两张白名单表。

**源码事实：** `PhaseConfig` 字段含 `backend`（默认 `Backend.DISABLED`）、`max_bs`、`tc_compiler`（默认 `"eager"`）、`max_context_size`、`full_prefill_max_req`、`full_prefill_prefix_chunk_tokens`、`max_seq_len`。

**源码事实：** `CudaGraphBufferRegistry`（1156 行）管理图槽位，`GraphSlot` 表示一个固定形状的槽位，`PaddingPolicy` 决定补齐策略。

**架构推论：** 「按阶段分别录图」的根源是**「形状变化规律不同」**：decode 的形状空间是「批大小 × 固定序列长度」（一维），prefill 的形状空间是「批大小 × 任意序列长度」（二维）。**一维的形状空间容易穷举，二维的不能**——所以 prefill 只能定一个上限（`full_prefill_prefix_chunk_tokens`），超过就走 eager。**「用一条分界线把连续空间切成两段」是处理无限形状空间的通用手法**。

**架构推论：** `Backend` 四档体现「收益 vs 灵活性」的连续谱。**`FULL` 收益最高但最不灵活；`BREAKABLE` 用部分灵活性换取部分收益；`TC_PIECEWISE` 是张量并行下的折中；`DISABLED` 是逃生舱**。**默认 `backend = DISABLED` 意味着「图捕获是可选加速，不是默认路径」**——这很重要，因为图捕获本身有兼容性问题。

**架构推论：** `ALLOWED_KEYS_PER_PHASE` 把「阶段专属配置」显式化，**避免了两类静默错误**：用户给 decode 配了 prefill 专属选项（配了不报错但无效），以及代码读了一个在某些阶段不存在的键。**「配置项的有效范围要能被机器校验」是配置系统成熟的表现**。

**架构推论：** 「槽位池」而不是「按需无限增长」是一个**显存预算的显式化**。**图捕获的显存开销正比于槽位数 × 形状大小**，所以必须有上限（`max_bs`）与淘汰策略。**没有上限的图缓存会把显存吃光——这是图捕获最常见的翻车方式**。

**架构推论：** 「padding 必须无害」这条规则横跨两个模块——内存池提供 dummy 槽位、图捕获决定如何补齐。**这两个模块必须对「第几行是 dummy」有共同约定**，否则就是前面提到的「MLP 补齐的行」那类跨算子耦合。**这类跨模块约定是 GPU 编程中最难排查的一类 bug**。

对 agent 工程最直接的价值有五条。其一，**「启动开销与批大小无关」**：agent 的并发会话少时，模型调用的 CPU 侧开销占比很高，**这是「小批也该用图捕获」的理由**。其二，**「形状空间是一维还是二维决定可穷举性」**：agent 若要缓存「常见请求形状」，**要先想清楚形状有几个自由度**。其三，**「配置项有效范围要能机器校验」**：agent 的模型配置分阶段（prefill / decode）时，同理。其四，**「padding 必须无害」**：agent 的定长批处理里，**补齐的行读到什么都不能影响结果**。其五，**「图缓存要有显存预算」**：agent 若缓存「常见提示词的编译结果」，**必须有上限与淘汰**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `CudaGraphConfig` | 图捕获配置总入口 |
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `Phase` | 阶段枚举（decode / prefill） |
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `Backend` | 捕获模式枚举（四档） |
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `PhaseConfig` | 单阶段配置 |
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `ALLOWED_BACKENDS_PER_PHASE` | 每阶段允许的后端模式白名单 |
| `python/sglang/srt/model_executor/cuda_graph_config.py` | `ALLOWED_KEYS_PER_PHASE` | 每阶段允许的配置键白名单 |
| `python/sglang/srt/model_executor/cuda_graph_buffer_registry.py` | `CudaGraphBufferRegistry` | 图槽位池管理 |
| `python/sglang/srt/model_executor/cuda_graph_buffer_registry.py` | `GraphSlot` | 一个固定形状的图槽位 |
| `python/sglang/srt/model_executor/cuda_graph_buffer_registry.py` | `PaddingPolicy` | 补齐策略 |
| `python/sglang/srt/model_executor/cuda_graph_buffer_registry.py` | `FillContext` | 填充上下文 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/model_executor/cuda_graph_config.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/model_executor/cuda_graph_config.py)
- [sglang 源码：python/sglang/srt/model_executor/cuda_graph_buffer_registry.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/model_executor/cuda_graph_buffer_registry.py)
- [NVIDIA CUDA Graph 文档](https://docs.nvidia.com/cuda/cuda-c-programming-guide/index.html#cuda-graphs)

## 与主核 / AI 的关系

sglang 的 CUDA 图捕获与主核（多模态数据库内核）的**执行计划缓存**在动机上同源——**「把重复的计算固化下来，避免每次重新准备」**——但两者固化的东西与代价完全不同。

**固化什么不同。** 主核的 plan cache 固化的是**执行计划**（一棵算子树 + 参数），**真正的计算每次都重做**；sglang 的 CUDA graph 固化的是**kernel 启动序列本身**，**计算也在图里重放**。**主核省的是「规划」的成本（解析、优化、选索引），sglang 省的是「发起」的成本（kernel launch）**。

**这个差别决定了适用场景不同。** 主核的规划成本在毫秒级，而查询本身可能要秒到分钟，**省规划是锦上添花**；sglang 的 kernel launch 开销在毫秒级，而小批推理本身可能只要几十毫秒，**省 launch 是生死攸关**。**「省下的开销相对于主要开销的比例」决定了这个优化值不值得做**。

**「形状固定」这个约束两边都有，但形态不同。** 主核的 plan cache 键是「表 + 索引 + 参数」——**形状（数据量）是估算值，不是硬约束**；sglang 的图键是「batch size × seq len」——**形状是硬约束，不匹配就不能用**。**所以主核的 plan cache 可以「命中率低但无害」，sglang 的图缓存「不命中就必须走另一条路」**。

**「补齐必须无害」在数据库里没有直接对应，但有精神相近的东西：向量化的补齐行。** 主核的向量化执行（PostgreSQL 10+ 的 `varlena` 数组）会读超出实际行数的部分，**但读的是同一页内的物理数据，不会越界**；sglang 读的是「别人的 KV 槽位」，**必须保证那些槽位的内容不影响 softmax 的结果**——**这就是 [c04](c04-memory-pool.md) 里 0 号 padding row 的作用**。**「补齐的行必须无害」是所有定长批处理系统的共同要求**。

**「缓存有显存预算」对应数据库的「shared_buffers 有上限」。** 主核的 buffer pool 满了会触发淘汰；sglang 的图槽位池满了要么拒绝更大的批、要么销毁重建。**「缓存必须有上限，否则会被吃光」是同一条运维纪律**。

**「按阶段分开配置」对应数据库的「按操作类型分开配置」。** 主核对 seq scan 与 index scan 有不同的参数（`effective_cache_size` 对两者含义不同）；sglang 对 prefill 与 decode 有不同的图策略（`full_prefill_max_req` 只对 prefill 有意义）。**「不同的工作形态需要不同的参数」在两个领域完全一致**。

**「可选加速 + 默认关闭」是成熟系统的共同选择。** sglang 的 `backend = DISABLED` 默认值与 PostgreSQL 的 `enable_*` 一系列开关（`enable_indexscan`、`enable_hashjoin` 默认 on 但可关）是同一哲学：**「优化可能有兼容性问题，所以要能一键关掉，且关掉后行为必须完全正确」**。**「关掉优化不能改变结果，只能改变快慢」——这是所有可选优化应有的性质**。

对 agent 工程最直接的价值有五条。其一，**「启动开销与批大小无关」**：agent 的并发会话少时，模型调用开销占比很高，**这是「小批也该用图捕获」的理由**。其二，**「形状空间是一维还是二维决定可穷举性」**：agent 若要缓存常见请求形状，**要先想清楚形状有几个自由度**。其三，**「配置项有效范围要能机器校验」**：agent 的模型配置分阶段时同理。其四，**「padding 必须无害」**：agent 的定长批处理里，补齐的行读到什么都不能影响结果。其五，**「可选加速必须能一键关掉且结果不变」**：agent 的各种优化开关都该有这条性质。
