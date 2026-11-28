---
project: sglang
feature: scheduler
title: 调度器主循环
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/scheduler.py
    symbols: [Scheduler]
---

# 调度器主循环

## 一句话职责

在调度器进程里把「等着的请求」变成「一批批喂给 GPU 的 token」：收请求、排批、跑批、回填结果、广播事件。

## 机制是什么

sglang 的调度器是一个**独立进程**（不是线程），这决定了它的全部形态。

进程边界带来两个后果。第一，**调度器不能被请求方直接调用**——它必须通过 socket 收请求、发输出，中间要序列化成消息结构（`io_struct.py` 里的 `BaseReq` / `BaseBatchReq`）。第二，**调度器崩了不等于服务崩了**，但已经排好的批会全部丢失。

于是调度器内部的核心问题变成：「**在不能被直接打断的循环里，怎么把外部输入变成批次，并把结果可靠地送出去**」。

另一个 sglang 特有的困境在 `event_loop_overlap` 里体现得最清楚：**CPU 侧的收尾工作（把输出转成文本、更新状态、广播事件）可以和 GPU 侧的计算重叠**。这要求「批的结果」在 GPU 还在算下一批时就被处理，而不只是算完再处理。**这等价于在推理引擎里做流水线**——但流水线切的是「结果处理」而不是「模型层」。

## 怎么实现的

`event_loop_normal` 是标准的调度循环，七步一行：

```python
def event_loop_normal(self):
    while True:
        if self.gracefully_exit:
            break
        self.increment_scheduler_iterations()
        self.tick_elastic_scale()
        self.ingest_requests()
        if self.pause_state.paused:
            self._record_scheduler_state_for_paused_engine()
            continue
        plan = self.get_next_batch_to_run(running_batch=..., last_batch=...)
        self.running_batch = plan.running_batch
        batch = plan.batch_to_run
        if batch:
            result = self.run_batch(batch)
            self.process_batch_result(batch, result)
        else:
            self._sched_idled = True
            self.on_idle()
        self.last_batch = batch
        self.invariant_checker.run(CheckPhase.BUSY, batch)
```

**`gracefully_exit` 是一个全局退出旗标而不是信号。** 循环顶部检查它。**进程级的信号处理器只负责设置这个旗标**，真正的退出发生在循环边界——这样能保证「不会在处理某个请求的中途退出」。这是所有「热退出」的标准做法：**信号只改状态，退出点在安全的地方**。

**`tick_elastic_scale()` 在每轮循环里被调，不是定时器。** 弹性伸缩意味着「根据负载决定要不要加/减副本」。把它放在循环顶部，意味着**伸缩的决策粒度等于调度粒度**——每个批都可能触发一次伸缩判断。代价是伸缩决策和调度强耦合：调度器一卡住，伸缩也跟着停。

**`pause_state.paused` 是一个正交状态，不是枚举值。** 暂停时它 `continue` 跳过本轮，**但仍在下一轮继续 `ingest_requests()`**。这个设计说明暂停是「暂停 GPU 计算」而不是「暂停整个服务」——**请求照收，只是不往前推**。这与 vllm 里把状态拆成多个独立布尔量的做法是一致的。

**`get_next_batch_to_run` 返回的是一个「计划」而不是一个批。** 注意 `plan.running_batch` 与 `plan.batch_to_run` 是两个字段：`running_batch` 是「当前仍在跑、跨批存活的请求集合」，`batch_to_run` 是「这一轮实际要送进 GPU 的那部分」。**在有连续批（continuous batching）的引擎里，「还在跑的请求」和「这一批送进去的请求」是两个集合**——前者可能包含这一轮被推后的请求。这个区分是 sglang 调度策略（B 组）的输入。

**`last_batch` 被显式保存并作为参数传回。** `get_next_batch_to_run(running_batch=..., last_batch=...)` 同时接收「当前运行批」和「上一批」。**上一批的信息是必需的**：连续批里，新请求可能接续上一批未完成的 prefill，或者需要上一批的 chunked prefill 前缀。**这说明 sglang 支持 chunked prefill**——一个长 prompt 被切成多块跨批推进。

**空批时走 `on_idle()`，这是「空闲自检」。** 注释写着「When the server is idle, do self-check and re-init some states.」**空闲时刻是最好的自检时机**——GPU 闲着，没有请求在等，可以安全地检查状态一致性、必要时重置。这是「用空闲时间做维护」的典型例子，和 vllm「用 GPU 等待时间填 CPU 空闲」是同一个思路的两面。

**`invariant_checker.run(CheckPhase.BUSY, batch)` 每个批都跑不变量检查。** `CheckPhase.BUSY` 说明它是分阶段的（BUSY / IDLE 等）。**批级不变量检查的价值在于「早失败」**：批里的 token 数与 KV 槽位不匹配、位置数组长度不对，这类错误如果等到 GPU 侧才发现，代价是整批作废。

**`event_loop_overlap` 是重叠版本。** 它开 `enable_skip_finishing_decode = True`，并维护一个 `result_queue`：

```python
self.result_queue: Deque[
    Tuple[ScheduleBatch, Union[GenerationBatchResult, EmbeddingBatchResult]]
] = deque()

def pop_and_process():
    tmp_batch, tmp_result = self.result_queue.popleft()
    self.process_batch_result(tmp_batch, tmp_result)
```

**「结果队列」是重叠的关键**。上一批的结果可以推迟处理，让 CPU 先去准备下一批。**代价是结果与批的对应关系由队列维护，而不是由调用栈维护**——一旦某批的结果处理被推迟（比如它要等 detokenizer 回话），后续所有批的结果都得排在它后面。**队列头阻塞**是重叠架构的固有代价。

**`@DynamicGradMode()` 装饰器挂在 `event_loop_overlap` 上。** 调度器进程本身不做训练，但动态图模式（`torch.compile` 的动态形状支持）需要在循环入口设置好上下文。**推理引擎带训练痕迹的一处**：它复用 PyTorch 的训练基础设施来做推理。

## 关键取舍

**源码事实：** `event_loop_normal` 的顺序是「检查 `gracefully_exit` → `increment_scheduler_iterations()` → `tick_elastic_scale()` → `ingest_requests()` → 检查 `pause_state.paused` → `get_next_batch_to_run()` → 有批则 `run_batch()` + `process_batch_result()`，无批则 `on_idle()` → 记录 `last_batch` → `invariant_checker.run(CheckPhase.BUSY, batch)`。

**源码事实：** `get_next_batch_to_run` 返回的对象含 `running_batch` 与 `batch_to_run` 两个独立字段；`last_batch` 与 `running_batch` 一同传入。

**源码事实：** `pause_state.paused` 为真时 `continue`，但下一轮仍执行 `ingest_requests()`——请求继续接收，只是 GPU 侧不推进。

**源码事实：** `event_loop_overlap` 维护 `result_queue`（`deque`），结果由 `pop_and_process()` 从队首取出处理；该函数被 `@DynamicGradMode()` 装饰。

**源码事实：** 空批分支调用 `on_idle()`，注释为「do self-check and re-init some states」；`invariant_checker` 按 `CheckPhase` 分阶段调用。

**源码事实：** 退出由 `gracefully_exit` 旗标驱动，循环顶部检查。

**架构推论：** 调度器独立成进程，代价是**所有请求都要序列化过 socket**，换来的是**调度器与 GPU 计算的故障隔离**——调度器 OOM 或崩了，重启它不会带走 GPU 上的 KV cache。**在长驻服务里，「可独立重启的组件」比「少一次序列化」值钱**。

**架构推论：** `running_batch` 与 `batch_to_run` 分离，说明 sglang 把「请求集合」和「本轮计算单元」当成两个概念。这比 vllm 的单一 batch 观更细，但也意味着**调度策略要同时维护两个集合的一致性**，代码复杂度更高。

**架构推论：** `on_idle()` 把空闲当维护窗口，是「**空闲资源是可以借用的**」这一观念的具体化。与 vllm 的 `_handle_inputs_while_waiting`（用 GPU 等待时间填 CPU 空闲）互为镜像：一个借 CPU，一个借 GPU。**推理引擎的空闲调度能力，基本等于「有多少种等待可以被利用」。**

**架构推论：** 重叠架构用结果队列换 CPU/GPU 并行度，代价是**队列头阻塞**：一个批的结果处理卡住（比如等 detokenizer），后续批的结果全部延后。**这在长尾场景（个别请求 detokenize 慢）会被放大**——一个慢请求能拖慢整条结果流。

**架构推论：** chunked prefill 的存在（`last_batch` 被传回）是长 prompt 场景的关键。**没有 chunked prefill，一个 100K token 的 prompt 会独占一整个批**——这段时间里所有 decode 请求都停摆，GPU 的算力被浪费在「为一条请求算前向」上。**chunked prefill 把「独占」变成「插队」，是吞吐与延迟的直接交换。**

对 agent 工程最直接的价值有五条。其一：**agent 的「模型调用」也该进程隔离**——模型调用崩了不能带崩 agent 的工具链。其二：**「空闲时间是维护窗口」**，agent 的空闲期适合做 checkpoint、预热、清理。其三：**「运行集合」与「计算单元」分离**，对应 agent 里「会话还在」与「这一轮真正调模型的子集」是两回事——**长会话不活跃时不该一直占着模型批**。其四：**chunked prefill 的思想对应 agent 的长上下文**：不该让一条超长上下文独占一次调用。其五：**结果队列的头阻塞**提醒我们：agent 的流式输出链路里，**任何一个慢环节（工具调用、SSE 推送）都会拖住整条流**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/scheduler.py` | `Scheduler` | 调度器主体 |
| `python/sglang/srt/managers/scheduler.py` | `event_loop_normal` | 正常调度循环 |
| `python/sglang/srt/managers/scheduler.py` | `event_loop_overlap` | CPU/GPU 重叠调度循环 |
| `python/sglang/srt/managers/scheduler.py` | `get_next_batch_to_run` | 产出「运行集 + 本轮计算单元」计划 |
| `python/sglang/srt/managers/scheduler.py` | `run_batch` | 执行一个批 |
| `python/sglang/srt/managers/scheduler.py` | `process_batch_result` | 回填批结果 |
| `python/sglang/srt/managers/scheduler.py` | `ingest_requests` | 从消息队列收新请求 |
| `python/sglang/srt/managers/scheduler.py` | `tick_elastic_scale` | 弹性伸缩决策 |
| `python/sglang/srt/managers/scheduler.py` | `on_idle` | 空闲期自检与状态重置 |
| `python/sglang/srt/managers/scheduler.py` | `invariant_checker` | 批级不变量检查 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 文档：服务器架构](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [sglang 源码：python/sglang/srt/managers/scheduler.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/scheduler.py)

## 与主核 / AI 的关系

sglang 的调度器与主核（多模态数据库内核）在「**一批活儿怎么排队**」这个问题上是同类，但两者的批次语义正好相反。

**批的语义相反。** 数据库的批是「**若干事务共享一次资源访问的机会**」——事务之间必须互相不可见，所以数据库宁可串行也不愿共享；vllm / sglang 的批是「**若干请求共享一次 GPU 前向**」——请求之间必须完全隔离，所以数据库的隔离性机制在这里派不上用场。**「批」在数据库里是「共享资源的协调单位」，在推理引擎里是「共享算力的分摊单位」。**

**队头阻塞的两种形态。** 数据库的队头阻塞来自**锁**：一个事务持有行锁，后续事务排队。推理引擎的队头阻塞来自**批的形状**：一个 100K token 的 prompt 进入批里，这一批的 prefill 计算量就压过了所有 decode 请求。**数据库用「等锁超时」处理，推理引擎用「chunked prefill」处理**——把独占变成插队，而不是把独占变成等待。

**「空闲时间是维护窗口」在两边都成立。** 主核在空闲期做 checkpoint、统计信息更新、页整理；sglang 的 `on_idle()` 做自检与状态重置。**差别在触发方式**：数据库的空闲由「没有活跃事务」定义，推理引擎的空闲由「这一轮没排出批」定义——后者更短暂、更频繁，因此**维护逻辑必须极轻量**。

**连续批 vs 数据库的连接池。** 数据库的连接池是「客户端拿到一个连接独占使用」，推理引擎的连续批是「请求加入一个集合，引擎按需把它摘进或踢出批」。**前者是独占式复用，后者是共享式复用**——后者要求请求能随时从批里「半路加入」（decode 阶段加入）或「半路退出」（生成完成）。**主核要做「连接共享」就不能照搬连接池模型**。

**进程隔离 vs 数据库的多进程架构。** sglang 把调度器、分词器、detokenizer 拆成独立进程，本质是**把故障域切小**；PostgreSQL 用多进程 + 共享内存实现同样的目标，但多进程之间是**共享内存**的紧耦合。sglang 的进程间是**消息传递**的松耦合，代价是序列化开销，换来的是「任何一个进程崩了都不带走别人」。

对 agent 工程最直接的价值有五条。其一：**agent 的模型调用链路应当进程隔离**，模型侧 OOM 不该带崩 agent 的工具与状态。其二：**「空闲时间是维护窗口」**可以直接照搬：agent 空闲时做会话压缩、缓存清理、连接预热。其三：**「运行集」与「计算单元」分离**，对应 agent 里「会话仍存在」与「这一轮真的调模型」是两个集合——**不活跃的长会话不该持续占用模型批**。其四：**chunked prefill 对应长上下文**——超长上下文不该独占一次调用，可以分块推进。其五：**结果队列的头阻塞**提醒我们：agent 的流式链路里，任何一个慢环节（工具调用、SSE 写回）都会拖住整条流，**必须给慢环节做隔离或超时**。
