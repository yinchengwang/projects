---
project: sglang
feature: sampling
title: 采样
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/sampling/sampling_batch_info.py
    symbols: [SamplingBatchInfo, ProcessorEntry]
  - path: python/sglang/srt/sampling/sampling_params.py
    symbols: [SamplingParams]
---

# 采样

## 一句话职责

把模型输出的 logits 变成实际吐出的 token：按温度缩放、按 top-k / top-p 截断、处理重复惩罚与停止条件，并把「这一批请求各自的采样参数」组织成 GPU 能批量执行的形式。

## 机制是什么

采样的困难在于**每个请求的参数都不一样**。

温度 0.7 的请求和温度 1.3 的请求、温度 0（贪心）的请求和 top-p 0.9 的请求、要用 logit bias 的和不要的——**它们最终都要在同一个 GPU kernel 里被处理**。而 GPU kernel 只接受张量。

**所以采样的核心机制是「把一组异质的标量参数，规整成几个同构张量」。** 这与「参数各异的 SQL 在同一个执行器里跑」是同一类问题：**要么按参数分组分别跑（批变碎），要么把参数打包成张量一次跑完**。

sglang 选的是后者，而这带来了本组两个文件的存在理由：

- **`SamplingParams`** 是**单个请求**的参数描述——它是「人类可写」的形态（一个大而全的 dataclass）。
- **`SamplingBatchInfo`** 是**一批请求**的采样参数——它是「GPU 可执行」的形态（几个整齐的张量）。

**两者的转换是本组最重要的机制**（`ProcessorEntry` 就是转换的中间产物）。

**第二个困难是「采样必须可复现」。** 用户传一个 seed，期望同样的请求得到同样的输出。**这在批处理环境下不是显然的**——因为同一个批里的其他请求会影响 GPU 的执行顺序、影响归约顺序、影响浮点舍入。**要保证可复现，必须给每个请求分配一个「互不干扰」的随机源**。

## 怎么实现的

**`SamplingParams` 是一份完整的「采样协议」**，从常量能读出它的边界：

```python
_SAMPLING_EPS = 1e-6
TOP_K_ALL = 1 << 30
# 2**64 / golden ratio: a request's samples get seeds far from each other and from
# the small seeds clients pick by hand.
_SAMPLE_SEED_STRIDE = 0x9E3779B97F4A7C15
# The float32 bias is divided by a temperature of at least _SAMPLING_EPS; larger
# values overflow to inf and NaN the softmax.
LOGIT_BIAS_ABS_MAX = 1e30
MAX_STOP_COUNT = 32
MAX_STOP_REGEX_LEN = 256
MAX_STOP_REGEX_COUNT = 32
```

**`TOP_K_ALL = 1 << 30` 是一个「关闭 top-k」的约定值。** 不是 0、不是 -1，而是**一个足够大的数**。原因很实际：**top-k 的实现是「取前 k 个」，k 必须是非负整数**；用 0 会导致「取 0 个」= 空输出。**用一个大数表示「不限制」既避免特判，又保证与 GPU 端的 int32 布局兼容**。

**`LOGIT_BIAS_ABS_MAX = 1e30` 的注释解释了为什么需要这个上限**：

> The float32 bias is divided by a temperature of at least _SAMPLING_EPS; larger values overflow to inf and NaN the softmax.

**「logit bias 会先除以温度」**——这是标准的 softmax 前置缩放。**但温度有下限（`_SAMPLING_EPS = 1e-6`），所以 bias 会被放大约 1e6 倍**。**如果用户传一个 1e300 的 bias，除以 1e-6 之后就是 1e306，超过 float32 上限变成 inf，softmax 出来全是 NaN**。**所以必须在入口处把 bias 限幅。** **这是一个「极小参数放大后溢出」的经典陷阱**——限幅值 1e30 恰好让「除以最小温度」之后还在 float32 范围内。

**`_SAMPLE_SEED_STRIDE = 0x9E3779B97F4A7C15` 是黄金比例的 64 位形式**，注释解释：

> 2**64 / golden ratio: a request's samples get seeds far from each other and from the small seeds clients pick by hand.

**这是「给每个请求分配随机种子」的标准技巧**：用「请求索引 × 黄金比例」作为种子。**黄金比例的连分数性质保证相邻索引对应的种子在数值上尽可能远**，所以即使多个请求在同一个 GPU kernel 里跑、用同一个底层随机数发生器，**它们的随机序列也不会「相关」**。

**注释里「from the small seeds clients pick by hand」这句尤其关键**：**用户手填的 seed 通常是很小的数（0、1、42、1234）**，如果直接用「seed + index」，相邻请求的种子就会挨得很近、产生相关的随机序列。**乘黄金比例把「用户的小种子」散开到了整个 64 位空间**。**这是一个「防止用户输入导致相关性」的防御设计**。

**`MAX_STOP_COUNT = 32` / `MAX_STOP_REGEX_LEN = 256` / `MAX_STOP_REGEX_COUNT = 32` 是三类独立的资源上限。** 停止串数量、单个正则的长度、正则的数量——**每一个都是可能被恶意请求撑爆的输入**（比如传 10 万个停止串，每个 10 万字符）。**在入口处限幅，是所有「用户可控的列表参数」的标准做法。**

**`CustomParamValue` 的定义体现了 IPC 约束**：

```python
# JSON-safe value types for custom_params. Must survive msgpack IPC
# without PickleWrapper.
_JsonScalar = Union[None, bool, int, float, str]
CustomParamValue = Union[
    _JsonScalar,
    List[_JsonScalar],
    Dict[str, _JsonScalar],
]
```

**「必须是 msgpack IPC 能安全通过的类型」被写进了类型定义。** 也就是说，**自定义参数的类型约束不是「任意 JSON」，而是「msgpack 能编码的 JSON」**——这比 JSON 严格（比如二进制数据不行、NaN/Infinity 不行）。**类型定义与传输约束保持一致，避免了「运行到一半才发现传不过去」。**

**`REQUEST_REASONING_END_TOKEN_IDS_KEY` 的注释揭示了一个「搭便车」的设计**：

> Private transport from the OpenAI request renderer to scheduler-side reasoning grammar/accounting. It lives in custom_params so the selected delimiter follows every existing tokenizer/session/disaggregation path without changing the public SamplingParams wire layout.

**「放在 `custom_params` 里，这样就能跟着现有的 tokenizer / session / disaggregation 全套路径走，而不用改 `SamplingParams` 的公开传输布局」。** **这是一个「不改公开协议就加新能力」的技巧**——代价是**新能力藏在一个约定前缀的私有字段里**，类型系统上看不出它的存在。**这与 [c02](c02-base-prefix-cache.md) 里「用可选字段表达模式」是同一个模式：用一个已经存在的通用通道承载新语义。**

**`SamplingBatchInfo` 与 `ProcessorEntry` 承担「异质参数 → 同构张量」的转换。** `ProcessorEntry` 是转换过程的中间产物（每个请求一个 entry），`SamplingBatchInfo` 是转换完成后的批级视图（几个整齐的张量 + 一个索引）。**这个两阶段结构让「参数各不相同」和「GPU 只吃整齐张量」这两个矛盾需求分开处理。**

## 关键取舍

**源码事实：** `TOP_K_ALL = 1 << 30` 是「关闭 top-k」的约定值；`LOGIT_BIAS_ABS_MAX = 1e30` 的注释说明「float32 bias 会被除以至少 `_SAMPLING_EPS` 的温度，更大的值会溢出成 inf 并让 softmax 出 NaN」；`_SAMPLING_EPS = 1e-6`。

**源码事实：** `_SAMPLE_SEED_STRIDE = 0x9E3779B97F4A7C15`（2^64 / 黄金比例），注释写「a request's samples get seeds far from each other and from the small seeds clients pick by hand」。

**源码事实：** `MAX_STOP_COUNT = 32`、`MAX_STOP_REGEX_LEN = 256`、`MAX_STOP_REGEX_COUNT = 32` 三类停止条件上限；`MAX_REQUEST_REASONING_END_TOKEN_IDS = 32`。

**源码事实：** `CustomParamValue` 只允许 `_JsonScalar` 及其 list/dict 组合，注释写「Must survive msgpack IPC without PickleWrapper」。

**源码事实：** `REQUEST_REASONING_END_TOKEN_IDS_KEY = "__sglang_reasoning_end_token_ids"`，注释写它「lives in custom_params so the selected delimiter follows every existing tokenizer/session/disaggregation path without changing the public SamplingParams wire layout」。

**架构推论：** 「用大数表示关闭」比「用特殊值」更稳健。`TOP_K_ALL = 1 << 30` 这个值**在任何实现里都不会与真实语义冲突**（不会有人的 top-k 真是十亿），**而且不需要在 GPU 端加特判分支**。**「用语义上不可能的值表达关闭」是一种零成本的优化**。

**架构推论：** 种子乘黄金比例是「防止输入相关性」的经典做法。**如果直接用「用户 seed + 请求索引」，那么同一批里第 0 个与第 1 个请求的随机序列会高度相关**——在某些模型上这会导致同时生成的多个回答「看起来像同一个答案的变体」。**乘黄金比例把相关变成了「数值上远但统计上独立」**。

**架构推论：** 「温度下限导致 bias 溢出」是**参数之间隐式耦合**的典型。**单独看 logit bias 有 1e30 完全合理（float32 能表示），单独看温度 1e-6 也合理（近似贪心），但两者组合就溢出**。**这类耦合必须在入口处按「组合」检查，而不是逐个参数检查**——限幅值 1e30 正是按「除以最小温度之后仍在 float32 范围内」倒推出来的。

**架构推论：** 「自定义参数搭 public 协议的便车」是一个**协议演进的实用主义策略**。**加一个新的正式字段要改 `SamplingParams` 的布局、要改所有序列化路径、要考虑版本兼容**；**塞进 `custom_params` 则零成本**。**代价是「类型上不可见」与「命名约定脆弱」**（前缀 `__sglang_` 是唯一的线索）。

**架构推论：** 「异质参数 → 同构张量」的两阶段转换（`ProcessorEntry` → `SamplingBatchInfo`）是批处理推理的通用模式。**它与数据库里的「一组不同类型的算子 → 统一的执行器」是同一个问题**：要么按类型分组跑（批变碎、利用率低），要么统一成张量算子（需要参数打包与索引）。**GPU 只能走后者**。

对 agent 工程最直接的价值有五条。其一，**「异质请求参数要规整成批」**：agent 的并发会话各要不同的温度、top-p、工具集，**这正是 GPU 批处理的常态**。其二，**「种子要散开」**：agent 同一个用户的多次重试若用相邻种子，回答会高度相似，**这在测试与回归里尤其致命**。其三，**「参数组合可能溢出」**：agent 的工具调用要用 logit bias 强制某个 token，温度又常被调低，**组合起来容易出 NaN**。其四，**「用户可控的列表参数必须限幅」**：agent 把工具列表透传给模型，**停止串、正则、工具数量都可能被撑爆**。其五，**「搭便车传递私有字段」**：agent 的协议演进可以照此办理，**但要约定清楚前缀**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/sampling/sampling_params.py` | `SamplingParams` | 单请求采样参数 |
| `python/sglang/srt/sampling/sampling_params.py` | `TOP_K_ALL` | 「关闭 top-k」的约定值 |
| `python/sglang/srt/sampling/sampling_params.py` | `LOGIT_BIAS_ABS_MAX` | logit bias 限幅（防温度除法溢出） |
| `python/sglang/srt/sampling/sampling_params.py` | `_SAMPLE_SEED_STRIDE` | 黄金比例种子步长 |
| `python/sglang/srt/sampling/sampling_params.py` | `CustomParamValue` | 自定义参数的 msgpack 安全类型 |
| `python/sglang/srt/sampling/sampling_params.py` | `REQUEST_REASONING_END_TOKEN_IDS_KEY` | 搭便车传递的私有字段 |
| `python/sglang/srt/sampling/sampling_params.py` | `MAX_STOP_COUNT` / `MAX_STOP_REGEX_LEN` / `MAX_STOP_REGEX_COUNT` | 停止条件资源上限 |
| `python/sglang/srt/sampling/sampling_batch_info.py` | `SamplingBatchInfo` | 批级采样参数（张量视图） |
| `python/sglang/srt/sampling/sampling_batch_info.py` | `ProcessorEntry` | 单请求参数转批级参数的中间产物 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/sampling/sampling_params.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/sampling/sampling_params.py)
- [sglang 源码：python/sglang/srt/sampling/sampling_batch_info.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/sampling/sampling_batch_info.py)
- [Hugging Face：文本生成采样策略](https://huggingface.co/docs/transformers/main_classes/text_generation)

## 与主核 / AI 的关系

sglang 的采样与主核（多模态数据库内核）在表面上毫无关系——一个在 GPU 上挑 token，一个在磁盘上管页——但**它们在「同一批工作单元参数各不相同」这个问题上面对着同一个困境，而解法也同构**。

**「异质参数 + 统一执行单元」是通用的。** 主核的一个批里可能有：全表扫描（要全部页）、索引点查（要 1 页）、范围扫描（要连续页）、排序（要临时空间）。**这些操作的「资源需求」完全不同，但它们要跑在同一个执行器里**。主核的解法是「**按操作类型分成不同的执行路径**」（seq scan / index scan / bitmap scan 各一套代码）；sglang 的解法是「**把参数打包成张量，一次 kernel 跑完**」。

**两者的选择不同，因为硬件不同。** CPU 的分支预测能吃掉一部分「同批不同型」的开销，而且不同操作本来就该走不同代码路径；**GPU 的 kernel 一旦编译好，分支是灾难（一个 warp 里走不同分支就是串行）**，所以**必须把差异全部数据化**。**「差异数据化还是分支化」这个选择，由执行单元的架构决定**。

**「防止用户输入造成相关性」两边都需要。** 主核里，用户可以指定「按某个列排序」——如果多个请求用相同的排序键，它们的执行计划完全相同，会争抢同一批页。**主核的对策是「每个后端进程有自己的 buffer pool」**（进程私有），这在物理上就消除了相关性。sglang 的对策是「种子乘黄金比例散开」——**因为它们共享同一个 GPU kernel 与同一个随机数发生器**。**「共享执行单元 → 必须主动消除请求间的相关性」是同一条规律**。

**「参数组合可能溢出」在数据库里有精确对应。** 主核里，「索引选择用的统计信息 +  selectivity 估计 + LIMIT 值」组合起来可能让优化器选出一个灾难性计划；PostgreSQL 的做法是 **`enable_*` 一系列 GUC 开关 + `plan_cache_mode`**——即**提供机制让用户能覆盖自动选择**。sglang 的做法是**在入口处限幅**。**两者的哲学不同：数据库信任用户、给开关；推理引擎不信任、给上限**。**这个差别来自信任模型**——数据库的用户是自己人，推理服务的用户是外部调用方。

**「资源上限」是两边共有的防御。** 主核限制「一个查询能开多少个排序缓冲区」（`work_mem`）、「能嵌套多深的计划」（`max_stack_depth`）；sglang 限制停止串数量与正则长度。**区别在于主核的限制是「可调的 GUC」（因为是可信赖的运维场景），sglang 的限制是「写死的常量」（因为是开放的 API 场景）**。

**「搭便车传递私有字段」在数据库里对应 `application_name` 与 GUC 的自定义变量**。PostgreSQL 允许 `SET myapp.whatever = 'x'`，**用户自定义的 GUC 不进系统目录的核心结构，却能被应用读出来**。sglang 的 `custom_params` 是同一个机制——**一个「不被核心协议认识、但能被携带与读取」的旁路**。

对 agent 工程最直接的价值有五条。其一，**「异质请求参数要规整成批」**：agent 的并发会话各要不同的温度、top-p、工具集，**这正是 GPU 批处理的常态**。其二，**「种子要散开」**：agent 同一个用户的多次重试若用相邻种子，回答会高度相似，**这在测试与回归里尤其致命**。其三，**「参数组合可能溢出」**：agent 的工具调用要用 logit bias 强制某个 token，温度又常被调低，**组合起来容易出 NaN**。其四，**「用户可控的列表参数必须限幅」**：agent 把工具列表透传给模型，**停止串、正则、工具数量都可能被撑爆**。其五，**「搭便车传递私有字段」**：agent 的协议演进可以照此办理，**但要约定清楚前缀**。
