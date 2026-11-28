---
project: sglang
feature: io-struct
title: 进程间消息结构
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/io_struct.py
    symbols: [BaseReq, BaseBatchReq, SessionParams]
  - path: python/sglang/srt/managers/io_struct.py
    symbols: [BeamSearchOutput, MMInputsProcessError]
---

# 进程间消息结构

## 一句话职责

定义 tokenizer manager、detokenizer manager、scheduler 三个进程之间传递的所有消息结构——**它们之间的全部契约都定义在这一个文件里**。

## 机制是什么

sglang 把它最复杂的部分做成了**三个独立进程**（scheduler、tokenizer manager、detokenizer manager）。这个选择带来了清晰的好处——**每个进程只干一件事、各自可以独立重启**——但也立刻产生一个新问题：**这三个进程之间要传什么？**

**进程间传的东西与进程内传的东西，需求完全不同。** 进程内可以传对象引用、可以用任意 Python 对象、可以有循环引用；进程间必须序列化、必须能被两端都理解、必须**在两端同时升级时仍然兼容**。

**「必须能被两端同时升级时仍然兼容」是这一层最核心的约束。** 一个生产环境的 sglang 集群，tokenizer 进程可能正在重启，而 scheduler 进程已经跑了一天。**如果消息结构变了，两边不一致会怎样？** 这就是为什么这个文件里的每个类型定义都带着刻意的选择。

**第二个约束是「这条消息要跑多快」。** scheduler 每毫秒都要和 tokenizer 进程通信（发 token 化请求、收结果），detokenizer 也要持续回传增量文本。**这些消息走在进程间通道上，每次序列化都是真实的 CPU 开销**。所以消息结构不能只是「能用」，还要「快」。

## 怎么实现的

文件头部的 docstring 把边界划得很清楚：

> The definition of objects transferred between different processes (TokenizerManager, DetokenizerManager, Scheduler).
>
> Keep this file focused on IPC struct definitions so it stays concise. Put normalizers, helper utilities, and future non-struct logic in the owning module instead, such as sglang.srt.utils.common.

**「这个文件只放 IPC 结构定义，别放工具函数」**——这是一条明确的文件职责约束。**它防止这个文件变成一个什么都往里塞的杂物间**，因为 IPC 结构是兼容性契约，一旦被工具函数污染就很难再动。

**核心是 `msgspec.Struct` 而不是 dataclass。** 这是整个文件最重要的技术选择：

```python
class BaseReq(msgspec.Struct, tag=True, kw_only=True, array_like=True):
    ...

class BaseBatchReq(msgspec.Struct, tag=True, kw_only=True, array_like=True):
    ...
```

**`msgspec` 是为性能设计的序列化库**（基于 C 实现的 msgpack 编解码），比标准库的 `pickle` 快一个数量级，比 `pydantic` 的 JSON 序列化快得多。**在这个文件里，每一条消息都要序列化若干次，所以序列化器的选择直接决定了系统吞吐。**

**`tag=True` 是判别联合（discriminated union）的开关。** 配合 `BaseReq` / `BaseBatchReq` 这两个带 tag 的基类，**同一个基类下的不同消息在反序列化时能被正确区分**。这解决了一个具体问题：`BaseReq` 的子类有 `TokenizedGenerateReqInput`、`TokenizedEmbeddingReqInput`、`DetokenizeReleaseReq`、`ClearHiCacheReqInput`、`FlushCacheReqInput`、`AddExternalCorpusReqInput`……**如果不带 tag，收端只看到一个「基类实例」，不知道该按哪种结构解析。**

**`kw_only=True` 强制关键字参数。** 这看着像风格问题，其实是**兼容性保障**：消息结构会随版本增加字段，**如果新字段插在中间，位置参数调用就会错位**。强制 `kw_only` 之后，加字段不会破坏旧调用方。**这是「加字段是安全的」这个保证的来源。**

**`array_like=True` 让结构可以用数组风格构造。** 对性能敏感的热路径，**`array_like` 允许用位置参数构造，比关键字参数快**——但这与 `kw_only=True` 看起来矛盾。实际语义是：**`kw_only=True` 作用于 `__init__` 的参数声明方式，而 `array_like=True` 是让它支持 `Struct.__init__` 的数组式快速路径**（用于反序列化时的快速构造）。

**`MMInputsProcessError` 用 `frozen=True`**——不可变。因为它是一个**错误**，会在队列里被传递、可能被多处持有。**不可变保证了「谁持有都一样」**，不会出现「A 改了它，B 看到的也变了」。

**`PickleWrapper` 的存在说明「有些东西不能被正常序列化」。** 它包住一个需要 `pickle` 的对象，**让消息本身仍是可 JSON 序列化的**，把不可序列化的部分封装成一个不透明载荷。**这是「类型系统不认的东西」的逃生舱**——代价是这个字段在走快速序列化路径时会有额外开销。

**`SessionParams` 是会话级参数的容器**（`kw_only=True, array_like=True`），它承载跨请求共享的东西——**会话 ID、采样参数、多模态设置这些**。**把会话参数从请求里抽出来单独传**，是为了让「同一个会话的多个请求」可以共享解析结果，而不必每次重新解析。

**`BeamSearchOutput` 继承 `BaseBatchReq`**——**它不是「一个输出」而是「一批输出」**，所以它继承的是批量基类。这体现了**基类划分按「消息形态」而不是按「业务含义」**：单条请求用 `BaseReq`，批量请求用 `BaseBatchReq`，不管它业务上是什么。

**注意 `GenerateReqInput` 用了普通 `class` 而不是 `msgspec.Struct`**（第 220 行），而且它很大（220 → 1207 行，近千行）。这说明它是**内部的、未跨进程的结构**——它要先被规范化成一个 `TokenizedGenerateReqInput` 才发出去。**大文件里混着两种角色，是「原始请求」与「规范化请求」的分界**。

## 关键取舍

**源码事实：** 全部 IPC 结构基于 `msgspec.Struct`，而非 dataclass 或 pydantic；文件 docstring 写明「The definition of objects transferred between different processes (TokenizerManager, DetokenizerManager, Scheduler)」。

**源码事实：** 文件 docstring 明确约束「Keep this file focused on IPC struct definitions so it stays concise. Put normalizers, helper utilities, and future non-struct logic in the owning module instead」。

**源码事实：** `BaseReq` 与 `BaseBatchReq` 均声明 `msgspec.Struct, tag=True, kw_only=True, array_like=True`。

**源码事实：** `MMInputsProcessError` 声明 `frozen=True`；`PickleWrapper` 声明 `tag=True, array_like=True`；`SessionParams` 声明 `kw_only=True, array_like=True`；`BeamSearchOutput` 继承 `BaseBatchReq`。

**源码事实：** `GenerateReqInput` 是普通 class（第 220 行起，近千行），而 `TokenizedGenerateReqInput` / `BatchTokenizedGenerateReqInput` 才是 `msgspec.Struct`——**原始请求与规范化请求是两种不同的结构**。

**架构推论：** 选 `msgspec` 而不是 `pickle` 的理由是**安全与速度的双重需求**：`pickle` 反序列化等于执行任意代码，跨进程接收不可信载荷时是攻击面；msgspec 是纯数据格式。而它的 C 实现又比纯 Python 的 JSON 方案快得多。**「安全 + 快」在 msgpack 与 pickle 之间几乎没有替代品**——这是选型时真正的约束。

**架构推论：** `tag=True` 让「同基类多子类」的消息可以共用一条通道。**没有 tag 的话，要么每种消息用不同的队列（增加连接数与调度复杂度），要么在消息里塞一个手写的类型字段（等于自己实现 tag，但少了序列化器层面的校验）**。**用序列化器原生支持的判别联合，是把类型安全前移到编解码层**。

**架构推论：** `kw_only=True` 是**向前兼容的保险丝**。消息结构一定会加字段（新增采样参数、新增多模态选项），**加在末尾对位置参数安全、加在中间就破坏一切**。强制关键字参数后，「加字段」变成一个无脑安全的操作。**代价是构造时不能按位置传参**——但这与 `array_like` 的快速路径并不冲突，两条路径服务于不同场景（人写代码 vs 反序列化）。

**架构推论：** 批量与单条分成两个基类，说明**「批量」在 sglang 里是一等公民**——scheduler 天生就是批处理引擎，连消息都要区分单条与批量。**这与 vllm 的设计形成对照**：vllm 的前端到核心也是批，但它的消息结构没有把「批量」做成独立的类型层次。

**架构推论：** `PickleWrapper` 是务实的妥协。**完全不用 pickle 会让某些载荷无法传输（自定义对象、numpy 特殊类型）**，那就只能砍功能；完全放开 pickle 会开安全口子。**把不可序列化物封装成一个不透明字段，是把风险限制在「谁生成它」这一侧**。

对 agent 工程最直接的价值有五条。其一，**「跨进程契约集中在一个文件」**——agent 系统的多进程架构（工具执行进程、模型进程、记忆进程）也需要这样的契约文件，且**它必须是性能优先的序列化格式**。其二，**「判别联合让多类型消息共用一条通道」**——agent 的工具调用、模型请求、记忆检索三类消息可以走同一通道。其三，**「加字段必须安全」**：agent 协议要长期演进，`kw_only` 是最省心的保险。其四，**「原始请求与规范化请求分离」**：agent 的「用户输入」与「规范化后的模型输入」也是两种结构。其五，**「不可序列化物要有逃生舱」**：agent 的工具参数里可能有自定义对象。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/io_struct.py` | `BaseReq` | 单条请求消息基类（tag 判别） |
| `python/sglang/srt/managers/io_struct.py` | `BaseBatchReq` | 批量请求消息基类 |
| `python/sglang/srt/managers/io_struct.py` | `SessionParams` | 会话级共享参数 |
| `python/sglang/srt/managers/io_struct.py` | `BeamSearchOutput` | 批量输出（继承 `BaseBatchReq`） |
| `python/sglang/srt/managers/io_struct.py` | `MMInputsProcessError` | 多模态输入处理错误（frozen） |
| `python/sglang/srt/managers/io_struct.py` | `PickleWrapper` | 不可序列化载荷的封装 |
| `python/sglang/srt/managers/io_struct.py` | `GenerateReqInput` | 原始生成请求（普通 class） |
| `python/sglang/srt/managers/io_struct.py` | `TokenizedGenerateReqInput` | 规范化后的生成请求 |
| `python/sglang/srt/managers/io_struct.py` | `BatchTokenizedGenerateReqInput` | 批量规范化请求 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/io_struct.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/io_struct.py)
- [msgspec 官方文档](https://github.com/msgspec/msgspec)
- [sglang 文档：多进程架构](https://docs.sglang.ai/advanced_features/server_arguments.html)

## 与主核 / AI 的关系

sglang 的 IPC 结构与主核（多模态数据库内核）的进程间通信在问题形式上同构：**多个进程要交换数据，契约必须稳定、传输必须快、演进必须不破坏兼容**。但两者的约束强度差得很远，而这个差别决定了各自的做法。

**「兼容」的代价不同。** sglang 的三个进程通常是同版本部署，滚动升级时可能出现「新 tokenizer + 旧 scheduler」的短暂不一致。**消息结构要能容忍这种不一致**——这就是 `tag=True` 的价值：**带 tag 的消息在旧进程收到不认识的 tag 时可以明确拒绝，而不是误解析**。数据库的进程间通信（共享内存、信号、WAL）面对的是同类问题，但**数据库的解法是「版本号 + WAL 格式版本」**，而 sglang 的解法是「消息自带类型标签」。

**「快」的紧迫度不同。** sglang 的 tokenizer manager 每毫秒都在与 scheduler 通信，**序列化开销直接乘在批调度周期上**。数据库的进程间通信频率低得多（后端 fork、共享内存段），性能不是主要矛盾。**这解释了为什么 sglang 选了 msgspec 而不是 pydantic**——**在高频路径上，序列化器本身就是性能组件**。

**「原始 vs 规范化」的两段式是共有的。** sglang 里 `GenerateReqInput`（近千行的普通 class）先被规范化成 `TokenizedGenerateReqInput`（msgspec.Struct）才发出去。**这与数据库的「解析器把 SQL 文本变成语法树、然后执行计划器在语法树上工作」是同一个模式**：**文本形式只存在于边界，跨边界传的是已经归一化的结构**。数据库还有一层更狠的——**语法分析结果会被缓存**（同一条 SQL 只解析一次）。

**「不可序列化物的逃生舱」两边都需要。** 数据库里是 `toast`（把大字段挪到外部存储，行里只留指针）与自定义类型的序列化扩展；sglang 里是 `PickleWrapper`。**共同点是：都承认「不是所有数据都能走主通道」，并且给它一条专门的旁路**。

**结构演进策略不同。** sglang 用 `kw_only=True` + `tag=True` 让「加字段」与「加新类型」都变成安全操作；数据库用「WAL 格式版本号 + 拒绝不支持的版本」。**前者是「向前兼容」，后者是「明确拒绝」**——数据库拒绝旧版本客户端，sglang 则是靠 tag 让旧进程跳过不认识的类型。

对 agent 工程最直接的价值有五条。其一，**agent 的多进程架构（模型进程、工具进程、记忆进程）也需要一份集中的 IPC 契约**，且**格式选择必须性能优先**。其二，**「判别联合让多类型消息共用一条通道」**：agent 的模型请求、工具调用、记忆检索可以走同一通道。其三，**「加字段必须安全」**：agent 协议要长期演进，`kw_only` 是最省心的保险。其四，**「原始请求与规范化请求分离」**：agent 的「用户输入」与「规范化后的模型输入」也是两种结构。其五，**「不可序列化物的旁路」**：agent 的工具参数里可能有自定义对象、文件句柄、二进制数据。
