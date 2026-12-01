---
project: ag2
feature: compaction-halt
title: 历史压缩与 Halt 终止机制
page_type: feature
schema_version: 1
refs:
  - path: ag2/compact.py
    symbols: [CompactTrigger, TailWindowCompact, SummarizeCompact, CompactStrategy, CompactionSummary]
  - path: ag2/middleware/halt.py
    symbols: [HaltCheckMiddleware, HaltEvent]
  - path: ag2/events/alert.py
    symbols: [ObserverAlert, Severity]
---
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

## 怎么实现的

`_cut_for_target(events, target)` 决定从哪里切："Index such that ``events[cut:]`` holds the last ``target`` conversational events. Interleaved telemetry rides along free (kept for ``UsageReport``); returns 0 when there are fewer than ``target`` conversational events."——**只数「对话类」事件，夹杂的遥测事件免费带走（`UsageReport` 还要用），数量不够就返回 0 表示「不压缩」**。这是把「按语义计数」与「按物理位置切」解耦的关键。

压缩前还有一步 `cut = snap(events, cut)`：把切点对齐到事件边界，避免把一条 `ToolCallEvent` 与它的 `ToolResultEvent` 拆开——**「切点必须在因果完整的位置」**，`CompactStrategy` 的 docstring 也要求 "Must preserve causal ordering of retained events."。

两种策略在丢弃前都先持久化：`store` 非空时 `EventLogWriter(store).persist_dropped(context.stream.id, dropped)`，**先落盘再丢**。`SummarizeCompact` 额外做一次 LLM 调用：`prompt_event = ModelRequest.ensure_request([...])`，把旧事件用 `render_for_prompt` 拼成摘要提示词，用 `self._config.create()` 得到客户端在**一次性 `MemoryStream()`** 上跑（注释 "The summarization call runs on a throwaway stream"），再把 `UsageEvent(kind="compaction", model=..., provider=...)` 回发到真实智能体流上，避免这次开销在监控里丢失。

`HaltCheckMiddleware` 就 42 行：`on_turn` 里 `context.stream.where(HaltEvent).subscribe(self._on_halt)`，`try/finally` 保证 `unsubscribe`；`_on_halt` 记下 `_halted` 与 `_halt_reason`；`on_llm_call` 一旦 `self._halted` 为真就直接 `return ModelResponse(message=ModelMessage(content=f"HALTED: {self._halt_reason}"))`——**不调用真实模型，返回一条说明文本**。docstring 点明注册顺序要求："Register after ``AssemblerMiddleware`` so a FATAL alert emitted by ``AlertPolicy`` stops the same model call."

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
