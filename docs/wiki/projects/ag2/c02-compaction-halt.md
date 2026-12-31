---
project: ag2
feature: compaction-halt
title: 历史压缩与 Halt 终止机制
page_type: feature
schema_version: 2
refs:
  - path: ag2/compact.py
    symbols: [CompactTrigger, TailWindowCompact, SummarizeCompact, CompactStrategy, CompactionSummary]
  - path: ag2/middleware/halt.py
    symbols: [HaltCheckMiddleware, HaltEvent]
  - path: ag2/events/alert.py
    symbols: [ObserverAlert, Severity]
---

<figure class="wiki-viz" data-viz="ag2-c02-compaction-halt" data-kind="flow-chart" data-title="AG2 历史压缩与 Halt 终止：CompactStrategy、切点与 HaltCheckMiddleware"></figure>

## 一句话职责

两件事各管一头：`CompactStrategy` 在事件/令牌上限逼近时把历史压成更短的列表（丢弃或摘要），`HaltCheckMiddleware` 在观察者发出 `HaltEvent` 后短路本回合的模型调用——**一个是「历史太长怎么办」，一个是「必须立刻停怎么办」**。

## 机制是什么

**压缩（compaction）是「尊重约束的操作」。** `compact.py` 的模块 docstring 写得极准："Compaction protects runtime stability. It is the constraint-respecting operation: triggered when measurable limits (event count, token count) are approached. Returns a reduced event list that replaces the current stream history. Compaction removes. Aggregation creates. They are separate concerns."——**「压缩是删、聚合是造」，两者刻意分开，不混在一个抽象里。**

**`CompactStrategy` 是 Protocol，`compact(events, context, store) -> list[BaseEvent]` 三参数。** `store` 的注释说明它用于「persisting dropped content」，`None` 表示没配置——**丢弃的内容可以先持久化再丢**。

**两种实现，取向完全不同：**
- `TailWindowCompact(target)`："Keep the last N events. Drop the rest. Zero LLM cost. Simplest strategy."；
- `SummarizeCompact(target, config)`："Summarize old events into a CompactionSummary event, keep recent. Uses an LLM call…Costs one LLM call per compaction."。

**`CompactTrigger` 是确定性触发条件。** `max_events` / `max_tokens` / `chars_per_token` 三个字段，注释明确 "Compaction fires when ANY condition is exceeded"——**任一超限即触发，0 表示禁用**。

**终止（halt）同样是一个事件。** `HaltEvent(reason, source, alerts)` 由 `events/alert.py` 定义，docstring："Emitted when a FATAL alert triggers execution halt." 它由 `ObserverAlert` 的 FATAL 级别触发，`Severity` 有 `INFO` / `WARNING` / `CRITICAL` / `FATAL` 四级。

### 为什么先持久化再丢弃

把压缩从破坏性操作变成可回溯操作 —— 丢掉的还能找回。

### 为什么切点要 snap

因果完整 —— 不劈开调用与结果。

### 为什么两个策略分开

一个纯丢弃、一个要模型 —— 成本不同。

### 为什么 halt 用中间件

模型调用前拦 —— 一个点。

### 为什么摘要走一次性流

与真实流隔离 —— 不串。

### 为什么 halt 要做中间件

模型调用前检查 —— 一个点。

### 为什么压缩要对齐事件边界

整对工具事件要留 —— 否则流对不上。

### 为什么要区分 removes 与 creates

两种关注点 —— 别混。

### 为什么 halt 要注册顺序

要在 AssemblerMiddleware 之后才停得住。

### 为什么 HaltEvent 要带 reason

告诉用户为什么停了 —— 可读。

### 为什么压缩也算一次 LLM 调用

摘要模型也是模型 —— 成本。

### 为什么 compress 要保留因果

不拆工具调用与结果 —— 一致。

### 为什么 halt 要订阅事件

终止是事件 —— 统一。

## 怎么实现的

`_cut_for_target(events, target)` 决定从哪里切："Index such that ``events[cut:]`` holds the last ``target`` conversational events. Interleaved telemetry rides along free (kept for ``UsageReport``); returns 0 when there are fewer than ``target`` conversational events."——**只数「对话类」事件，夹杂的遥测事件免费带走（`UsageReport` 还要用），数量不够就返回 0 表示「不压缩」**。这是把「按语义计数」与「按物理位置切」解耦的关键。

压缩前还有一步 `cut = snap(events, cut)`：把切点对齐到事件边界，避免把一条 `ToolCallEvent` 与它的 `ToolResultEvent` 拆开——**「切点必须在因果完整的位置」**，`CompactStrategy` 的 docstring 也要求 "Must preserve causal ordering of retained events."。

两种策略在丢弃前都先持久化：`store` 非空时 `EventLogWriter(store).persist_dropped(context.stream.id, dropped)`，**先落盘再丢**。`SummarizeCompact` 额外做一次 LLM 调用：`prompt_event = ModelRequest.ensure_request([...])`，把旧事件用 `render_for_prompt` 拼成摘要提示词，用 `self._config.create()` 得到客户端在**一次性 `MemoryStream()`** 上跑（注释 "The summarization call runs on a throwaway stream"），再把 `UsageEvent(kind="compaction", model=..., provider=...)` 回发到真实智能体流上，避免这次开销在监控里丢失。

`HaltCheckMiddleware` 就 42 行：`on_turn` 里 `context.stream.where(HaltEvent).subscribe(self._on_halt)`，`try/finally` 保证 `unsubscribe`；`_on_halt` 记下 `_halted` 与 `_halt_reason`；`on_llm_call` 一旦 `self._halted` 为真就直接 `return ModelResponse(message=ModelMessage(content=f"HALTED: {self._halt_reason}"))`——**不调用真实模型，返回一条说明文本**。docstring 点明注册顺序要求："Register after ``AssemblerMiddleware`` so a FATAL alert emitted by ``AlertPolicy`` stops the same model call."

### 为什么摘要用一次性流

摘要用的流与智能体流隔离 —— 用量再回发真实流。

### 为什么用 where(HaltEvent)

只订终止事件 —— 过滤。

### 为什么用 try/finally

订阅要解绑 —— 干净。

### 为什么用 where(HaltEvent) 而不是通用订阅

只关心这一种 —— 过滤。

### 为什么有 chars_per_token

token 粗估 —— 一个参数。

### 为什么用 ModelRequest.ensure_request

拼提示词 —— 一次。

### 为什么用 render_for_prompt

把事件渲染成文本 —— 给模型。

### 为什么用 MemoryStream

一次性流 —— 用完即丢。

### 为什么把 UsageEvent 回发真实流

开销不丢 —— 监控可见。

### 为什么用 EventLogWriter

丢前落盘 —— 可追溯。

### 为什么 _cut 命名带 target

按目标数 —— 不是按 token。

### 为什么用 where 过滤

只收 HaltEvent —— 效率。

### 为什么用 MemoryStream 做摘要

与真实流隔离 —— 不混。

## 关键取舍

**源码事实：** `ag2/compact.py`（165 行）定义 `class CompactionSummary(BaseEvent)`（docstring "Synthetic event replacing a sequence of compacted events"）、`class CompactStrategy(Protocol)`（"Compaction removes. Aggregation creates. They are separate concerns."）、`_cut_for_target`（"Interleaved telemetry rides along free (kept for ``UsageReport``)"）、`class CompactTrigger`（"Compaction fires when ANY condition is exceeded"）、`class TailWindowCompact`（"Zero LLM cost. Simplest strategy."）、`class SummarizeCompact`（"Costs one LLM call per compaction."、"The summarization call runs on a throwaway stream; surface its usage onto the real agent stream so it isn't lost to monitoring."）；`ag2/middleware/halt.py`（42 行）定义 `class HaltCheckMiddleware(BaseMiddleware)`（docstring "Register after ``AssemblerMiddleware`` so a FATAL alert emitted by ``AlertPolicy`` stops the same model call"）；`ag2/events/alert.py` 定义 `class Severity(str, Enum)`（四级）、`class ObserverAlert(BaseEvent)`（"Replaces the old Signal event"）、`class HaltEvent(BaseEvent)`（"Emitted when a FATAL alert triggers execution halt"）。

**架构推论：** 「按对话事件计数而非物理事件」让遥测数据免费保留，是「语义计数优先」的一个干净实现。

**架构推论：** 「先持久化再丢弃」把压缩从破坏性操作变成可回溯操作——丢掉的还能找回来。

**架构推论：** 「压缩用一次性流、用量回发真实流」是成本可观测性的最小代价实现。

**而有一处主核明显更强：**「压缩过程要能被观测与回滚」。PG 的 `VACUUM` 有 `pg_stat_progress_vacuum` 进度视图、`VACUUM FULL` 会重写表，两者都有可查询的状态；ag2 的压缩只有 `CompactionStarted`/`Completed`/`Failed` 事件，没有进度查询面，也没有「撤销这次压缩」的路径。

对 agent 工程的四条启示：其一，压缩与聚合分开建模，别混一个抽象。其二，切点对齐因果边界，别拆开调用与结果。其三，先持久化再丢弃，让压缩可回溯。其四，终止用事件传播，但注册顺序是隐式约束。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/compact.py` | `CompactStrategy` | 压缩策略协议 |
| `ag2/compact.py` | `CompactTrigger` | 确定性触发条件 |
| `ag2/compact.py` | `TailWindowCompact` | 尾部窗口丢弃 |
| `ag2/compact.py` | `SummarizeCompact` | LLM 摘要压缩 |
| `ag2/compact.py` | `CompactionSummary` | 替换旧事件的合成事件 |
| `ag2/compact.py` | `_cut_for_target` | 按对话事件计数取切点 |
| `ag2/middleware/halt.py` | `HaltCheckMiddleware` | 短路模型调用 |
| `ag2/events/alert.py` | `HaltEvent` | 终止事件 |
| `ag2/events/alert.py` | `ObserverAlert` | 观察者结构化告警 |
| `ag2/events/alert.py` | `Severity` | 四级严重性 |

## 参考

- [AG2 源码：ag2/compact.py](https://github.com/ag2ai/ag2/blob/main/ag2/compact.py)
- [AG2 源码：ag2/middleware/halt.py](https://github.com/ag2ai/ag2/blob/main/ag2/middleware/halt.py)
- [LLMLingua：提示词压缩（arXiv:2310.05736）](https://arxiv.org/abs/2310.05736)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)

## 与主核 / AI 的关系

压缩与终止机制与主核（多模态数据库内核）在「**空间不足怎么办、危险状态怎么立刻停**」这两个问题上同构。

**其一，尾部窗口压缩对应 `VACUUM` 的回收。** `TailWindowCompact` 丢弃最旧事件、保留最近窗口，与 `VACUUM` 回收死元组同构——**旧的不再有价值就回收**。但 `VACUUM` 有 `pg_stat_progress_vacuum` 进度视图，`TailWindowCompact` 没有任何进度可见性。

**其二，切点对齐因果边界对应 MVCC 的元组边界。** `_cut_for_target` + `snap` 保证不把 `ToolCallEvent` 与它的结果拆开，与主核不能在元组边界中间切断同构——**删除的单位必须是完整的逻辑单元**。

**其三，先持久化再丢弃对应 WAL 先写日志。** `persist_dropped` 在丢弃前落盘，与主核 WAL 先写后改同构——**破坏性操作要有可回溯的日志**。

**其四，`HaltEvent` 对应 `pg_cancel_backend`。** `HaltEvent` 让本回合模型调用短路返回 `HALTED: ...`，与主核取消正在执行的查询同构——**危险状态要能被立即中断**。但 PG 的取消可查 `pg_stat_activity`，ag2 的 halt 只是一条事件。

**而有一处主核明显更强：「压缩与中断的进度、状态、代价要可查询」。** PG 有 `pg_stat_progress_vacuum`、`pg_stat_activity.wait_event_type`、`EXPLAIN (ANALYZE, BUFFERS)`；ag2 有 `CompactionStarted`/`CompactionCompleted` 事件，但没有「压缩了多少、省了多少、这次压缩花了多少 token」的可查询汇总。

对 agent 工程的四条启示：其一，压缩与聚合分开建模。其二，切点对齐因果边界。其三，先持久化再丢弃。其四，终止用事件传播，但注册顺序是隐式约束。

## 先讲个场景

### 场景一：压缩与聚合分开

Compaction removes. Aggregation creates. —— 两个关注点，不混一个抽象。

### 场景二：任一条件超限即触发

max_events / max_tokens / chars_per_token —— Compaction fires when ANY condition is exceeded。

### 场景三：切点不能拆因果

snap(events, cut) 对齐边界 —— 不拆 ToolCallEvent 与它的结果。

### 场景四：先落盘再丢弃

store 非空时 persist_dropped —— 丢掉的还能找回来。

### 场景五：两种策略

TailWindowCompact 零成本、SummarizeCompact 一次 LLM 调用。

### 场景六：halt 用事件传播

HaltEvent 由 FATAL 告警触发 —— 事件也是终止信号。

### 场景七：halt 只有 42 行

HaltCheckMiddleware —— 短小，两个钩子。

### 场景八：两件事一个模块

历史太长怎么办、必须立刻停怎么办 —— 各管一头。

### 场景九：遥测免费带

只数对话事件 —— 遥测不算数却保留。

### 场景十：trigger 0 表示禁用

三个字段任一为 0 —— 就不按它触发。

### 场景十一：策略可换

Protocol 契约 —— 换实现不改调用方。

### 场景十二：一个压缩事件替换一段历史

CompactionSummary 是合成的 —— 一段旧事件的替代。

### 场景十三：tail 策略最省

Zero LLM cost. Simplest strategy. —— 直接切尾。

## 数据结构长什么样

### CompactStrategy 协议

compact(events, context, store) -> list[BaseEvent] —— 三参数。

### CompactTrigger 三字段

max_events、max_tokens、chars_per_token —— 0 表示禁用。

### CompactionSummary

BaseEvent 的子类 —— Synthetic event replacing a sequence of compacted events。

### Severity 四级

INFO / WARNING / CRITICAL / FATAL —— 严重性枚举。

### ObserverAlert

BaseEvent —— Replaces the old Signal event。

### HaltEvent

reason、source、alerts —— 三个字段。

### HaltCheckMiddleware 的两个字段

_halted 与 _halt_reason —— 两个状态。

### 为什么 CompactStrategy 是 Protocol

三参数契约 —— 结构子类型。

### 为什么有 store 参数

可以落盘 —— 可空。

### 为什么 target 是整数

保留多少条 —— 一个数。

### 为什么有 chars_per_token

粗估 token —— 每 token 多少字符。

### 为什么有 alerts 字段

HaltEvent 带告警 —— 一个列表。

### 为什么 compact.py 165 行

策略、触发与摘要类型 —— 都在一个小文件里。

### 为什么有 Severity 四级

INFO/WARNING/CRITICAL/FATAL —— 分级。

### 为什么 ObserverAlert 存在

观察者告警 —— 新事件。

### 为什么 HaltEvent 带 reason

为什么停 —— 要给文本。

### 为什么 HaltEvent 带 source

谁触发的 —— 来源。

### 为什么中间件存 _halt_reason

用它拼 HALTED 文本 —— 一个字段。

### 为什么 tail 与 summary 两个实现

成本不同 —— 两种策略。

### 为什么 trigger 是独立的类

触发与策略分离 —— 可换。

### 为什么 _cut_for_target 返回索引

切点在列表里 —— 一个整数。

### 为什么 snap 要对齐

因果边界 —— 不拆对。

### 为什么有 CompactionStarted/Completed/Failed

三个事件 —— 压缩的生命周期。

### 结构小结

CompactStrategy 协议、CompactTrigger 三字段、两种实现、CompactionSummary 与 HaltEvent 两种事件 —— 两大主题的结构。

### 为什么有 HaltEvent 的 alerts 列表

多个告警 —— 事件带上下文。

### 为什么 Severity 是 str Enum

可比较 —— 继承 str。

### 为什么有 _halted 布尔

是否已停 —— 一个开关。

### 为什么有 _halt_reason

停的原因 —— 拼文本。

### 为什么有 target 与 trigger 两个概念

一个是目标大小，一个是触发条件 —— 两个。

### 为什么 trigger 字段是数

阈值 —— 数量/词元数。

### 为什么有 chars_per_token

估算 token 用 —— 一个系数。

### 为什么有 CompactStrategy.compact 的三参

events、context、store —— 全局。

### 为什么 events 是 BaseEvent 列表

流历史就是事件列表 —— 输入输出同型。

### 为什么返回也是 list[BaseEvent]

压缩后的历史 —— 同样的类型。

### 为什么 context 传进策略

策略要看上下文 —— 拿得到流。

### 为什么 CompactTrigger 独立于策略

触发条件 —— 不跟着策略走。

### 为什么有 target 而不是 max

保留多少 —— 不是上限。

### 为什么 store 类型可空

没人配就没 —— 可空。


### 为什么有两个策略名都带 target

TailWindow 与 Summarize 都按 target 保留窗口 —— 同样的接口。

### 为什么 CompactionSummary 是 BaseEvent

它要进入历史列表 —— 得是事件。

### 为什么 HaltCheckMiddleware 只有两个钩子

on_turn 订阅、on_llm_call 检查 —— 就够。

### 为什么 halt 不需要改模型

返回一条文本响应 —— 不调模型。


### 为什么 store 是可选的

不配就不落盘 —— 可选参数。


### 为什么有 target 与现有数量比对

少了就不压 —— 返回 0。

## 一次操作里数据怎么变

### 一次 _cut_for_target

数对话类事件 → 返回 cut —— 不够就返回 0。

### 一次 snap

cut 对齐到事件边界 —— 因果完整。

### 一次 persist_dropped

EventLogWriter(store).persist_dropped(context.stream.id, dropped) —— 先落盘。

### 一次 SummarizeCompact 的提示词

ModelRequest.ensure_request([...]) + render_for_prompt —— 拼出来。

### 一次 一次性流

self._config.create() 在 MemoryStream() 上跑 —— 与真实流隔离。

### 一次 on_llm_call

_halted 为真 → return ModelResponse(message=ModelMessage(content="HALTED: ..."))。

### 一次 触发判定

任一条件超限 —— 触发。

### 一次 截尾巴

events[cut:] 留尾部 —— 前面丢掉。

### 一次 因果对齐

snap 把 cut 对齐 —— 不拆工具对。

### 一次 一次摘要事件

CompactionSummary 替换旧事件 —— 合成。

### 一次 一次 UsageEvent

kind=compaction —— 记账。

### 一次 一次 unsubscribe

finally 里 —— 订阅解绑。

### 一次 一次 HaltEvent 到达

_on_halt 记 _halted 与 _halt_reason —— 置位。

### 一次 一次 on_llm_call

halted 为真 → 返回假响应 —— 不调用模型。

### 一次 一次 on_turn 退出

finally 里 unsubscribe —— 解绑。

### 一次 一次 drop 的内容

先给 store —— 再丢。

### 一次 一次 MemoryStream

一次性建 —— 摘要会话。

### 一次 一次摘要的用量

UsageEvent 发回真实流 —— 监控用。

### 一次 一次压缩触发

任一条件复核 —— 触发。

### 一次 一次丢弃

dropped 事件被 persist —— 先存。

### 一次 一次摘要调用

config.create() 建客户端 —— 一次。

### 一次 一次摘要输出

CompactionSummary 进保留列表 —— 替换旧事件。

### 一次 一次 alarm

FATAL 告警到达 —— HaltEvent。

### 一次 一次短路返回

ModelResponse(content=HALTED: ...) —— 假响应。

### 一次 一次压缩的成功

CompactionCompleted —— 事件。

### 一次 一次压缩的失败

CompactionFailed —— 事件。

### 一次 一次压缩开始

CompactionStarted —— 事件。

### 一次 一次存储写入

EventLogWriter(store).persist_dropped —— 落盘。

### 一次 一次保留窗口

events[cut:] —— 尾部。

### 一次 一次事件驱动 halt

HaltEvent 由 ObserverAlert 的 FATAL 触发 —— 链。

### 一次 一次对话事件不够

返回 0 —— 不压缩。

### 一次 一次遥测在中间

不改切点 —— 免费带。

### 一次 一次事件边界 snap

切点往回收 —— 对齐。

### 一次 一次 store 为空

不落盘 —— 直接丢。

### 一次 一次摘要失败

压缩失败 —— 不受影响。

### 一次 一次 halt 被订阅

on_turn 里订阅 —— 在回合内。

### 一次 一次压缩后的历史

CompactionSummary + 最近事件 —— 新列表。

### 一次 一次 cut 计算

_cut_for_target 返回索引 —— 一个整数。

### 一次 一次 snap 返回

对齐后的 cut —— 一个新的位置。

### 一次 一次保留事件

events[cut:] —— 切片。

### 一次 一次丢弃事件

events[:cut] —— 另一切片。

### 一次 一次补回摘要

CompactionSummary 进入列表 —— 合成。

## 边界与常见误解

- 不是压缩与聚合是同一个抽象：一个是删、一个是造。
- 不是遥测也计数：只数 conversational events，遥测免费带走。
- 不是切点随便：必须 snap 到因果边界。
- 不是 halt 会打断模型：它只是短路返回文本，不调用真实模型。

- 不是压缩会丢数据：先 persist_dropped 再丢。
- 不是 halt 要新机制：一个中间件一个事件。
- 不是 halt 会停所有模型：只停本回合。

- 不是所有事件都算对话事件：遥测免费带。

- 不是每个告警都 halt：只有 FATAL 才触发。
- 不是 halt 是取消：只是短路。
- 不是压缩可撤销：没有回滚路径。

- 不是摘要一定划算：一次 LLM 调用有成本。

- 不是压缩能自动回滚：没有撤销路径。
- 不是所有告警触发 halt：只有 FATAL。
- 不是遥测会占额度：它不计入对话事件。

- 不是 halt 之后还能继续调模型：本回合被短路。

- 不是压缩一定成功：有 CompactionFailed 事件。
- 不是 halt 事件会持久化：只是本回合。
- 不是摘要只看内容：还要看成本。

- 不是 tail 策略要 LLM：零成本。

- 不是压缩必定减少事件：不够 target 就返回 0。
- 不是 store 一定有：可以是 None。
- 不是 halt 是全局停：只是本回合模型调用短路。

- 不是 HaltEvent 会落到别的流：本流仅此。

- 不是每个策略都看 context：但契约里带着。
- 不是 trigger 一次就用完：可反复。
