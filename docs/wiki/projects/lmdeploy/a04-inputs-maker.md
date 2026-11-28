---
project: lmdeploy
feature: inputs-maker
title: 前向输入构造
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/engine/inputs_maker.py
    symbols: [InputsMakerAsync, LongContextChunker, InputsMakerConfig]
---

# 前向输入构造

## 一句话职责

把「一批要跑的序列」变成「一次前向所需的全部张量与元数据」，并处理长上下文分块、投机解码、多模态这些复杂输入的组织问题。

## 机制是什么

**这是整个引擎里最「脏」的一层**——因为它要面对所有输入形态的组合。

**第一个问题是「批里既有 prefill 又有 decode」。** **prefill 是「算一大段」，decode 是「算一个 token」**。**两者的输入形状完全不同**——prefill 要 `input_ids` 是一段序列，decode 是一个 token。**所以「一个批」实际上是「一个 prefill 子批 + 一个 decode 子批」的组合**，而且它们要**拼成一次前向**（为了 GPU 利用率）。

**第二个问题是「长上下文分块」。** **一个 100K token 的 prompt 一次 prefill 会爆显存**，**所以要切成若干块分次 prefill**。**但切分不是随便切的**：

- **多模态片段不能切开**——**一张图像的 patch 序列必须完整地在一个块里**；
- **切分点要与前缀缓存的边界对齐**——**否则切出来的块与缓存里的块对不上，缓存就白存了**。

**第三个问题是「投机解码的 draft 输入」。** **draft 模型要吃「主模型上一步生成的 token」作为输入**，**这部分要跟着主模型的输出一起构造**。

**第四个问题是「异步构造」。** **构造输入可能涉及 GPU 上的操作（比如预分配 attention 元数据），所以不能阻塞事件循环**。

## 怎么实现的

**`LongContextChunker` 的 docstring 把长上下文分块的规则讲得非常清楚**：

```python
class LongContextChunker:
    """Split a single long prefill into model-safe chunks.

    Multimodal spans, together with any preceding draft input dependency,
    are indivisible, so a span larger than
    ``max_prefill_token_num`` temporarily raises the chunk limit.  Prefix-cache
    restore can skip over the span itself, but the enlarged limit still needs
    to be derived from the whole request history so the remaining text tail is
    chunked the same way as the no-cache path.
    """
```

**三个关键规则**：

- **「多模态片段（连同其前置的 draft 输入依赖）不可分割」**——**所以一个超过 `max_prefill_token_num` 的片段会临时抬高上限**；
- **「前缀缓存恢复可以跳过片段本身」**——**缓存命中的部分不需要重新 prefill**；
- **「但抬高的上限仍要从整个请求历史推导，这样剩余的文本尾部与无缓存路径的分块方式一致」**。

**最后一条是本组最精细的设计**：**「分块方式必须与缓存路径一致」**。**如果缓存命中路径与未命中路径切出的块边界不同，缓存里的块就永远对不上**——**缓存会静默失效，而且是那种「命中率显示正常但实际没省算力」的隐性失效**。

**「临时抬高上限」处理了「不可分割的片段比上限还大」的边界情况**——**这在多模态长上下文里很常见**（一张高分辨率图展开成几千个 token）。**「不可分割的东西可以临时突破限制，但只能突破到刚好容纳它」**。

**分块的方法名揭示了完整的功能集**：

```python
def enabled(self):                    # 是否正在分块
def is_long_context(self, seq):       # 这个序列是不是长上下文
def set_seq(self, seq):               # 设定要分块的序列
def next_chunk_size(self):            # 下一块多大、附带哪些多模态
def is_last_chunk(self):              # 是不是最后一块
def clear(self):                      # 清空
def update_step(self, inputs):        # 每步更新
def check_enable(self):               # 检查是否启用
```

**`next_chunk_size` 返回二元组 `(chunk_size, multimodals)`**——**「这一块多大」与「这一块带哪些多模态数据」是一起决定的**，**因为多模态片段不能切开**。

**`set_seq` 里的注释解释了状态的生命周期**：

```python
# Only remaining multimodals are emitted by next_chunk_size().
self.multimodals = sort_long_context_multimodals(input_mm)
# Input/restore happens before set_seq; each new turn or re-admission
# rebuilds this capacity. Only history/checkpoint cuts vary while active.
self.max_prefill_num = get_long_context_chunk_capacity(seq, self.max_prefill_token_num)
```

**「只有剩余的多模态由 `next_chunk_size()` 产出」**——**已消耗的多模态要从列表里移除**（否则会重复处理）。**「输入/恢复发生在 `set_seq` 之前；每个新回合或重新接纳都会重建这个容量」**——**说明容量是「每回合重算」而不是「全程固定」**。

**`is_long_context` 里的分支处理「对齐」模式**：

```python
def is_long_context(self, seq):
    limit = get_long_context_chunk_limit(seq, self.max_prefill_token_num)
    if seq._seq_meta.prefill_save_alignment:
        plan = plan_long_context_chunk(seq, limit, include_multimodals=False)
        return not plan.is_last_chunk
    return seq.num_token_ids > min(self.max_prefill_token_num, limit)
```

**「有 `prefill_save_alignment` 时，要实际算一遍分块计划才知道是不是最后一块」**——**因为对齐模式下块边界由「保存对齐」决定，不是简单比长度**。**「不能靠长度估算的场合，就老老实实算」**。

**`InputsMakerConfig` 与 `from_engine(engine)` 是「配置从引擎来」的模式**——**与 [a02](a02-engine-loop.md) 的 `EngineLoopConfig.from_engine` 同一手法**。

**`_ForwardInputsState` / `_ForwardInputsResult` / `_ForwardInputsTask` 三个内部类把「构造输入」拆成了「状态 / 结果 / 任务」**：

- **`_ForwardInputsTask` 有 `run()` 方法**——**「任务」是可执行的单元**；
- **`_ForwardInputsResult` 有 `is_empty()` 与 `set_work(...)`**——**「结果」可以被判空、被填充**。

**「任务」这个抽象说明构造是异步的**——**可能有多个任务在跑，结果可能被合并**。

**方法名里的 `_select_` / `_can_` / `_should_` / `_try_` 前缀把「决策逻辑」与「执行逻辑」分得很清楚**：

```python
def _select_active_chunk_work(self):
def _should_defer_active_chunk(self):
def _should_try_short_prefill_first(self):
def _select_prefill_work(self):
def _can_fallback_to_short_prefill(self):
def _can_try_decode(self):
def _can_try_short_after_defer(self):
def _can_retry_deferred_chunk(self):
def _try_short_prefill(self):
def _try_active_chunk(self):
```

**这些名字画出了一张「调度决策图」**：

- **「有活跃的长块要不要推迟」**（`_should_defer_active_chunk`）；
- **「要不要先试短的 prefill」**（`_should_try_short_prefill_first`）；
- **「长块推后能不能退回短 prefill」**（`_can_fallback_to_short_prefill`）；
- **「能不能跑 decode」**（`_can_try_decode`）；
- **「推后之后能不能重试被推后的块」**（`_can_retry_deferred_chunk`）。

**这五个问题共同刻画了一个真实的调度矛盾：**

**「长上下文的分块 prefill 会占住整个 GPU，而短请求本可以趁机跑完」**。**如果只跑长块，所有短请求都要等它做完（可能几十秒）**；**如果只跑短块，长请求永远排不上**。**正确的做法是「两者都跑」——用 chunked prefill 的机制让长块分段跑，中间穿插短请求**。

**「能不能退回短 prefill」与「能不能重试被推后的块」是一对**——**前者是「长块太大时的降级」，后者是「长块被推后但后来又该跑了」**。**这两个回退路径保证了「决策不会走进死胡同」**。

## 关键取舍

**源码事实：** `LongContextChunker` 的 docstring 写「Multimodal spans, together with any preceding draft input dependency, are indivisible, so a span larger than `max_prefill_token_num` temporarily raises the chunk limit. Prefix-cache restore can skip over the span itself, but the enlarged limit still needs to be derived from the whole request history so the remaining text tail is chunked the same way as the no-cache path.」

**源码事实：** `set_seq` 注释「Only remaining multimodals are emitted by next_chunk_size().」与「Input/restore happens before set_seq; each new turn or re-admission rebuilds this capacity.」

**源码事实：** `is_long_context` 在 `prefill_save_alignment` 为真时实际调用 `plan_long_context_chunk(seq, limit, include_multimodals=False)` 并取 `not plan.is_last_chunk`；否则比较 `seq.num_token_ids > min(self.max_prefill_token_num, limit)`。

**源码事实：** `next_chunk_size` 返回 `(plan.chunk_size, plan.multimodals)`；`is_last_chunk` 同样走 `limit_long_context_checkpoint` + `plan_long_context_chunk`。

**源码事实：** `inputs_maker.py` 定义 `InputsMakerConfig`（含 `from_engine(engine)`）、`LongContextChunker`、`_ForwardInputsState`、`_ForwardInputsResult`（含 `is_empty()` / `set_work(...)`）、`_ForwardInputsTask`（含 `run()`）；决策方法前缀含 `_select_` / `_should_` / `_can_` / `_try_`。

**架构推论：** 「分块方式必须与缓存路径一致」揭示了**「缓存键的构造必须与计算路径同构」**是一条通用纪律。**主核里同理**：**如果索引用一种编码、而存储用另一种，索引就永远对不上**。**「缓存/索引的键构造要和写入路径用同一个函数」是避免隐性失效的关键**。

**架构推论：** 「不可分割片段可以临时抬高上限」是**「硬约束与软目标的区分」**。**分块上限是软目标（为了效率），多模态片段的完整性是硬约束（为了正确性）**。**硬约束必须优先，软目标可以让步**。**「上限只能被抬高到刚好容纳不可分割物」是「让步要有界」**。

**架构推论：** 「决策逻辑与执行逻辑用命名分开」是**「让复杂分支可读」**的手法。**`_can_` / `_should_` / `_try_` 三个前缀对应「能不能」「该不该」「试不试」三种语义**——**读方法名就能读出决策树**。**代价是「每个决策都要一次函数调用」**，**但这是 CPU 侧逻辑，不在热路径上**。

**架构推论：** 「长块与短请求的穿插」是**「chunked prefill 的真正目的」**。**chunked prefill 的价值不只是「长 prompt 不爆显存」，更是「长请求不会饿死短请求」**——**这与数据库的「大查询不阻塞小查询」是完全同构的问题**。

对 agent 工程最直接的价值有五条。其一，**「缓存键构造要与写入路径同构」**：agent 的上下文缓存若用哈希算键、但写入时用另一种编码，**缓存会静默失效**。其二，**「不可分割物优先」**：agent 的一段工具输出、一个完整文件、一个图片块，**不能被切开分批处理**。其三，**「长任务不饿死短任务」**：agent 的一个超长上下文请求不该让所有短会话排队。其四，**「决策逻辑与执行逻辑命名分离」**：agent 的调度代码若全是 `if` 嵌套，会变得不可维护。其五，**「决策要有回退路径」**：agent 的调度若某个决策走进死胡同就没有兜底，会表现为请求永久挂起。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/inputs_maker.py` | `InputsMakerAsync` | 异步前向输入构造器 |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `LongContextChunker` | 长上下文分块器 |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `LongContextChunker.next_chunk_size` | 下一块大小与随附多模态 |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `LongContextChunker.is_long_context` | 是否长上下文（对齐模式实算计划） |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `LongContextChunker.set_seq` | 设定待分块序列并重建容量 |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `InputsMakerConfig` | 输入构造配置（含 `from_engine`） |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `_ForwardInputsTask` | 可执行的构造任务（含 `run()`） |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `_ForwardInputsResult` | 构造结果（含 `is_empty()` / `set_work`） |
| `lmdeploy/pytorch/engine/inputs_maker.py` | `_ForwardInputsState` | 构造过程的状态 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/engine/inputs_maker.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/inputs_maker.py)
- [lmdeploy 文档：长上下文推理](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [Orca 论文：chunked prefill（OSDI'22）](https://www.usenix.org/conference/osdi22/presentation/yu)

## 与主核 / AI 的关系

lmdeploy 的前向输入构造与主核（多模态数据库内核）在「**长任务不阻塞短任务**」这个问题上是同一类问题的两种解法，而 lmdeploy 的解法细节恰好补上了主核的一个盲区。

**「长请求不饿死短请求」在数据库里的对应是「大查询不阻塞小查询」。** PostgreSQL 的并行查询曾因为一个 worker 慢而拖垮整个查询；**MySQL 有 `max_execution_time` 来兜底**；**Oracle 有自适应并发（Adaptive Concurrency）来防止大查询占满资源**。**三者的共同目标都是「防止一个长任务独占系统」**。

**但两者的机制截然不同，这反映了两类系统的本质差别。** 数据库的隔离手段是**「限制资源」**（限时、限内存、限并发）；**lmdeploy 的手段是「切碎 + 穿插」**——**把长 prefill 切成块，每块之间穿插短请求**。

**「切碎 + 穿插」明显更优，因为它不损失吞吐**。**限资源是「不让长任务跑快」，切碎穿插是「让长任务跑慢一点但不停下来」**。**主核如果要处理「一个巨大的多模态对象扫描」这类长任务，切碎 + 穿插的思路同样适用**——**这与主核的「模态数据可能远超内存」的现实直接相关**。

**「分块方式必须与缓存路径一致」在主核里对应「索引项的构造必须与写入路径同构」。** 主核的向量索引里，**索引项的编码方式（归一化、量化、分段）必须与查询时的编码方式完全一致**，否则查不到。**主核的分层纪律把「模态之间禁互相 include」写成编译期门禁，正是为了保证「写入路径与查询路径用同一套实现」**。

**「不可分割物优先」在主核里对应「一个多模态对象不能被拆到两个页里」**（或者要付出跨页拼接的代价）。**主核的多模态行通常有大字段**，**一个图像 embedding 可能几十 KB**——**它必须完整地在一个页里，或者被显式外置**。**这与 lmdeploy 的「多模态片段不可分割」是同一个约束**。

**「决策逻辑与执行逻辑命名分离」在主核里对应「计划器与执行器分离」。** 主核的 `L3 query/ spi/` 层不碰 `L4 modalities/`，**正是因为「决定怎么做」与「实际做」的职责必须分开**。**lmdeploy 用命名而非文件边界来分离，粒度更细但约束更弱**——**这反映了 Python 项目与 C 项目的不同约束能力**。

**「异步构造输入」对应主核的「执行计划与执行分离」。** **PostgreSQL 的 `EXPLAIN` 与 `EXPLAIN ANALYZE` 的差别就体现了这一点**——**构造执行计划可能很慢（要访问目录、要估算代价），所以不能在前端做**。

**有一处主核领先：主核有「查询成本估算」这层抽象，lmdeploy 的输入构造没有。** **主核知道「这个查询大概要扫多少页」，所以能提前判断该不该用并行**；**lmdeploy 的 `InputsMaker` 不知道「这个 prefill 有多贵」，只能按 token 数判断**。**主核的「代价模型」是推理引擎目前没有的能力**。

对 agent 工程最直接的价值有五条。其一，**「缓存键构造要与写入路径同构」**：agent 的上下文缓存若用哈希算键、但写入时用另一种编码，缓存会静默失效。其二，**「不可分割物优先」**：agent 的一段工具输出、一个完整文件、一个图片块，不能被切开分批处理。其三，**「长任务不饿死短任务」**：agent 的一个超长上下文请求不该让所有短会话排队。其四，**「决策逻辑与执行逻辑命名分离」**：agent 的调度代码若全是 if 嵌套，会变得不可维护。其五，**「决策要有回退路径」**：agent 的调度若某个决策走进死胡同就没有兜底，会表现为请求永久挂起。
