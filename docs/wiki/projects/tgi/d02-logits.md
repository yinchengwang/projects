---
project: tgi
feature: logits
title: Logits 处理
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/logits_process.py
    symbols: [LogitsProcessor, LogitsWarper, StaticWarper, HeterogeneousTemperatureLogitsWarper, HeterogeneousTopKLogitsWarper, HeterogeneousTopPLogitsWarper, HeterogeneousRepetitionPenaltyLogitsProcessor]
---
## 一句话职责

在真正抽样之前，对模型输出的分数做一串加工：温度、惩罚、top-k、top-p、典型、语法约束。

## 机制是什么

**这一步是「模型输出」与「采样结果」之间的缓冲区。**

**模型给出的是「每个词的概率分布」，但用户想要的是「按我的参数采样出来的文本」**。**中间的加工就是这一层**。

**要区分两类加工**：

1. **「Warper」**（**变换器**）：**改变分布本身**——**温度缩放、top-k 截断、top-p 核采样**；
2. **「Processor」**（**处理器**）：**基于历史做额外计算**——**重复惩罚、频率惩罚、语法约束**。

**第二类的关键点是「依赖历史」**——**重复惩罚要看之前生成了什么**，**语法约束要看当前解析到的状态**。**这让它们不能是纯函数**。

**还有一个更重要的区分：「静态」与「异构」**：

- **静态（Static）**：**整个批用同一套参数**——**比如「都用 top-k = 50」**；
- **异构（Heterogeneous）**：**每个序列有各自的参数**——**「序列 0 用 top-k=50，序列 1 用 top-p=0.9」**。

**「异构」这一整套是 TGI 的特色**——**10 个类里 8 个带 `Heterogeneous` 前缀**。

**第三个要点是「语法约束」。** **`GrammarLogitProcessor` 把一个语法（GBNF）编译成一张「哪些 token 在当前状态下是合法的」的掩码**，**在每一步把不合法的 token 分数置为 -inf**。

**这是「用采样而非校验来保证输出格式」**——**比「先生成再检查再重试」高效得多**。

## 怎么实现的

**九个类**：

```
StaticWarper
HeterogeneousRepetitionPenaltyLogitsProcessor
FrequencyPenaltyLogitsProcessor
HeterogeneousFrequencyPenaltyLogitsProcessor
HeterogeneousTemperatureLogitsWarper
HeterogeneousTopPLogitsWarper
HeterogeneousTopKLogitsWarper
HeterogeneousTypicalLogitsWarper
HeterogeneousProcessorWrapper
GrammarLogitProcessor
HeterogeneousGrammarLogitProcessor
```

**注意「`StaticWarper` 是唯一不带 `Heterogeneous` 的 Warper」**——**因为「静态」是「异构」的特例**。

**「`FrequencyPenaltyLogitsProcessor` 与 `HeterogeneousFrequencyPenaltyLogitsProcessor` 并存」**——**说明静态版与异构版是分别实现的，不是「异构版的特例」**。**这带来代码重复，但也让两条路径都能各自优化**。

**「`HeterogeneousProcessorWrapper`」的命名很关键**——**它是「包装器」**。**它的作用是「把一组异构处理器打包成一个统一接口」**——**这样调用方不需要知道每个处理器是异构的还是静态的**。

**这与 llama.cpp 的 `llama_sampler_chain_add` 是同一形态**——**采样器链把不同能力（温度、top-k、grammar）串起来，调用方只管 `llama_sampler_sample`**。

**「`GrammarLogitProcessor` 与 `HeterogeneousGrammarLogitProcessor` 并存」**——**语法约束也有静态与异构两版**。**异构版意味着「每个请求可以用不同的语法」**——**这对 agent 场景极有价值**（**每个工具的 schema 不同**）。

**「`HeterogeneousTypicalLogitsWarper`」**——**典型采样（typical sampling）**是「按分布与目标分布的 KL 散度挑最典型的 token 集合」——**它比 top-p 更能保持文本的自然度**。

**温度的实现方式值得注意**：**它不是「Warper」在概率空间操作，而是「在 logits 空间除以温度」**。**因为「先除温度再 softmax」与「先 softmax 再除温度」结果完全不同**——**前者是标准做法**。

**「top-k 与 top-p 的实现必须在 logits 空间而非概率空间」**——**因为截断阈值是按概率算的，但排序按 logits 更稳**（**logits 的相对顺序与概率一致，但数值稳定**）。

**「重复惩罚需要历史」**：**`RepetitionPenaltyLogitsProcessor` 要看已生成的 token 集合**，**对出现过的 token 做惩罚**。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/logits_process.py` 共 625 行；类 `StaticWarper` / `FrequencyPenaltyLogitsProcessor` / `HeterogeneousRepetitionPenaltyLogitsProcessor` / `HeterogeneousFrequencyPenaltyLogitsProcessor` / `HeterogeneousTemperatureLogitsWarper` / `HeterogeneousTopPLogitsWarper` / `HeterogeneousTopKLogitsWarper` / `HeterogeneousTypicalLogitsWarper` / `HeterogeneousProcessorWrapper` / `GrammarLogitProcessor` / `HeterogeneousGrammarLogitProcessor`。

**架构推论：** 「Warper 与 Processor 分类」是**「纯变换」与「依赖状态」的区分**。**这个区分决定了「能不能在多个序列间复用中间结果」**——**纯变换可以批量化，依赖状态的必须带历史**。

**架构推论：** 「静态版与异构版分别实现」是**「两条路径各自优化」**的取舍。**如果异构版是静态版的特例，静态版就会慢一些；反过来异构版会带一堆特判**。**TGI 选了各自实现**——**代价是两份代码要同步维护**。

**架构推论：** 「`HeterogeneousProcessorWrapper` 统一接口」是**「用适配器消除调用方的分支」**。**调用方不需要写 `if isinstance(p, HeterogeneousXXX)`**——**这与 llama.cpp 的 `llama_sampler_chain` 是同一手法**。

**架构推论：** 「用采样保证格式而非事后校验」是**「把约束前移到生成过程」**的取舍。**事后校验的代价是「生成错了要重来」，前移约束的代价是「每步要算掩码」**——**但前者在 agent 场景下可能重试很多次**。

**架构推论：** 「温度在 logits 空间做」是**「数值稳定性」**的要求。**logits 可能是 -30 这样的值，**先 softmax 再除温度会损失精度**。

**而有一处主核明显更严格：「异构的粒度」。** **TGI 的异构是「per-sequence 的标量参数」**（**每个序列一个 top-k 值**）；**主核的异构执行要处理「每个序列一套算子、一套顺序、一套内存布局」**——**这才是真正的异构**。**两者的「异构」只是同名**。

对 agent 工程最直接的价值有五条。其一，**「纯变换与依赖状态要分类」**：agent 的采样加工要分清哪些能批量化。其二，**「用采样保证格式而非事后校验」**：agent 的结构化输出应作为采样约束而非重试策略。其三，**「适配器统一接口消除调用方分支」**：agent 的处理器链要有统一包装。其四，**「约束在 logits 空间而非概率空间做」**：agent 的数值处理要注意稳定性。其五，**「异构的粒度要说清」**：agent 若只支持 per-sequence 标量参数，就不该宣称支持任意异构。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/logits_process.py` | `LogitsProcessor` | 处理器接口（可依赖历史） |
| `server/text_generation_server/utils/logits_process.py` | `LogitsWarper` | 变换器接口（纯分布变换） |
| `server/text_generation_server/utils/logits_process.py` | `StaticWarper` | 静态变换器（整批同参数） |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousTemperatureLogitsWarper` | 异构温度 |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousTopKLogitsWarper` | 异构 top-k |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousTopPLogitsWarper` | 异构 top-p |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousTypicalLogitsWarper` | 异构典型采样 |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousRepetitionPenaltyLogitsProcessor` | 异构重复惩罚 |
| `server/text_generation_server/utils/logits_process.py` | `HeterogeneousProcessorWrapper` | 统一包装器 |
| `server/text_generation_server/utils/logits_process.py` | `GrammarLogitProcessor` / `HeterogeneousGrammarLogitProcessor` | 语法约束（静态 / 异构） |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/logits_process.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/logits_process.py)
- [llama.cpp 的采样器链](https://github.com/ggml-org/llama.cpp/blob/master/src/llama-sampling.cpp)
- [典型采样论文（arXiv:2202.00666）](https://arxiv.org/abs/2202.00666)

## 与主核 / AI 的关系

TGI 的 logits 处理层与主核（多模态数据库内核）在「**在数据流向下一阶段之前，先按规则加工一下**」这个问题上同构——**而这在数据库里有一个非常成熟的对应：查询重写与计划改造**。

**「Warper 与 Processor 分类」在主核里有精确对应：PostgreSQL 的算子分类。** **PG 的算子分三类**——**扫描算子（Scan）、投影算子（Projection）、聚合算子（Aggregate）**。**「扫描算子不改数据、投影算子改列、聚合算子改行数」**——**这与「Warper 改分布、Processor 改分数并依赖历史」是同一类分类**。

**更贴近的对照是 PG 的「限制子句（Restriction Clause）」与「投影子句（Projection Clause）」**。**PG 的优化器会把用户写的 `WHERE` 条件拆成「Restriction Clause（能下推到扫描节点的）」与「Join Clause（必须在连接时判的）」**——**「能不能提前做、依赖什么」被显式分类**。

**这与 TGI 的「哪些加工能批量化、哪些需要带历史」是同一个分类维度**。

**「静态版与异构版分别实现」在主核里有非常有意思的对照：PostgreSQL 的 `enable_*` GUC 参数。** **PG 有 `enable_seqscan` / `enable_nestloop` / `enable_hashjoin`**，**每个开关会让优化器多考虑一条路径**——**「同一份 SQL 的多种执行路径，由配置与代价共同选择」**。

**但 PG 的做法与 TGI 相反**：**PG 是「一套通用代码 + 代价估算选路径」，TGI 是「静态一套、异构一套」**。**PG 的通用性代价是「优化器很复杂」，TGI 的分离代价是「两份代码」**。

**「用采样保证格式而非事后校验」在主核里有一个极其精确的对应：PostgreSQL 的 `CHECK` 约束与「约束下推」。** **PG 有两种保障数据正确性的手段**：

1. **约束检查**（**插入时检查，违反就报错**）；
2. **查询重写**（**把谓词改写成更高效的形式**）。

**而「用生成过程保证格式」最贴近的是「用索引结构保证范围」**——**「把不变量编码进数据结构，让错误根本无法表示」**。

**主核的多模态场景里这个对照极有价值**：**如果多模态记录要保证「图像与文本对齐」，**「生成后校验」与「生成时约束」是两种路线**——**前者简单（错了返工），后者高效（一次成功）**。

**「温度在 logits 空间做」在主核里有数值稳定性的精确对应：PostgreSQL 的定点数（numeric）运算。** **PG 的 `numeric` 用 base-10000 的十进制数组存储**，**而不是二进制浮点**——**因为十进制的加减乘在二进制浮点里会有舍入误差**。**「在最合适的数值表示上做运算，而不是先转成方便但有损的形式」**。

**「异构的粒度要说清」在主核里对应 PostgreSQL 的并行查询的「并行粒度」**——**是按行、按页还是按查询？** **PG 的并行 Seq Scan 是「按块」分给 worker**；**并行 Hash Join 是「按行」**。**「粒度不同则机制不同」**。

**而有一处 TGI 明显更受限：「异构只到标量参数一级」。** **PG 的异构执行可以「每个 worker 用不同的算子组合」（比如一个走索引、一个走顺序扫描）」；**TGI 的异构是「每个序列一个 top-k 值」**。**这两者差着两个数量级的复杂度**。

对 agent 工程最直接的价值有五条。其一，**「纯变换与依赖状态要分类」**：agent 的采样加工要分清哪些能批量化。其二，**「用采样保证格式而非事后校验」**：agent 的结构化输出应作为采样约束而非重试策略。其三，**「适配器统一接口消除调用方分支」**：agent 的处理器链要有统一包装。其四，**「在无损的数值表示上做运算」**：agent 的分数处理要选对数值空间。其五，**「异构粒度不同则机制不同」**：agent 若只支持 per-sequence 标量，就不该宣称支持任意异构。
