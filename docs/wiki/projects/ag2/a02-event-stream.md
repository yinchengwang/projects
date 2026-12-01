---
project: ag2
feature: event-stream
title: 类型化事件流与条件订阅
page_type: feature
schema_version: 1
refs:
  - path: ag2/stream.py
    symbols: [MemoryStream, Stream, sub_scope, subscribe, send, enqueue]
  - path: ag2/events/base.py
    symbols: [BaseEvent, Field, to_dict, from_dict]
---
## 一句话职责

`Stream` 是 ag2 的事件总线：所有智能体循环内的通信都以 `BaseEvent` 发布，`MemoryStream` 按注册顺序分发给普通订阅者与中断型订阅者，并用条件过滤与 `sub_scope` 临时订阅把「谁处理哪个事件」变成可组合的声明。

## 机制是什么

**AG2 v1 是「事件驱动」框架，不是回调式框架。** 仓库的 `AGENTS.md` 明确写："all agent-loop communication flows through the `Stream` as typed events"。`ag2/context.py` 里的 `Stream` Protocol 定义了统一契约：`history`、`pending_messages`、`send`、`enqueue`、`spawn_background`、`where`、`join`、`subscribe`、`unsubscribe`、`sub_scope`、`get`。`MemoryStream` 是内存实现，`SubStream` 是带条件的视图（共享父流 history）。

**订阅分两类、有顺序语义。** `MemoryStream.subscribe(func, interrupt=False, condition=None, timeout=None, sync_to_thread=True)` 把订阅放进 `_subscribers` 或 `_interrupters` 两个字典；`send` 先按注册顺序跑 `_interrupters`——任一中断型订阅者返回假值就 `return`，事件不再下发；随后才跑普通订阅者。**这就是「拦截/改写」与「观察」的分层**：中断者可改写事件（返回新事件赋值 `event = e`），普通者只接收。事件对象上的 `delivery_of(event)` 还会给出 `validate` 钩子，投递前逐订阅者校验。

**`BaseEvent` 是带字段描述与条件匹配的事件基类。** `ag2/events/base.py` 定义 `Field`（描述符，`default_factory`、`__set__`）、`_ConditionMeta`（元类让 `EventType.field == value` 生成 `Condition`）、`BaseEvent`（`source_event`、`to_dict` / `from_dict`、`__repr__` 截断）。`events/conditions.py` 的 `Condition` 支持 `&` / `|` / `~` 组合，`Stream.where(condition)` 返回过滤视图——这正是 `ToolExecutor` 用 `stream.where(ToolCallsEvent).sub_scope(...)` 注册处理器的基础。

## 怎么实现的

`MemoryStream.__init__` 默认订阅 `EventHandler(_FilteredStorage(storage).save_event)`：除 `persist_all=True` 外，带 `__transient__` 的事件（流式块、生命周期事件）不落历史——**「实时产物被最终产物取代，不该污染回放」**。`pending_messages` 是跨 `ask` 存活的收件箱：`enqueue()` 只把 `Input` 归一后追加 `ModelRequest(parts, origin=origin)`，不通知任何人；`Stream` 协议注释说明后台任务完成后入队的事件会由下一次 `ask` 合并进初始请求——**「异步结果不打断当前回合」**。`spawn_background` 把任务放进 `_background_tasks` 并在完成时移除。

`send` 的循环把 `validate()` 放在 `condition` 判断之前，并对订阅者字典取 `tuple(...)` 快照——代码里的 TODO 直说："we need to publish under RWLock to prevent subscribers dictionary mutation. Now it is protected by copy"。**「用不可变快照代替锁」是这里的务实取舍**。每个订阅通过 `_InjectedCall(build_model(...))` 做依赖注入，`timeout` 覆盖依赖解析、处理与清理，超时抛 `TimeoutError` 并停止向后续订阅者投递。

`sub_scope` 是 `ABCStream` 提供的上下文管理器：`ToolExecutor.register` 用 `stack.enter_context(context.stream.where(ToolCallsEvent).sub_scope(EventHandler(self.execute_tools)))` 在回合作用域内挂载处理器，退出作用域自动解绑——**「订阅生命周期绑定到执行作用域」**，与 §a01 的 `AsyncExitStack` 是同一套资源管理风格。

## 关键取舍

**源码事实：** `ag2/stream.py` 定义 `class Stream(Protocol)`（注释："Every event sent on this stream, and the storage backing them"，`enqueue` 注释 "Low-level: it only appends and announces nothing"）、`class MemoryStream(ABCStream)`（`__slots__` 含 `_ag2_turn_lock`，`__init__` 默认过滤 `__transient__`，`send` 的 TODO "protected by copy"）、`class SubStream(ABCStream)`（共享父 history）；`ag2/events/base.py` 定义 `Field` 描述符、`_ConditionMeta` 元类、`BaseEvent`（`to_dict` / `from_dict`）。

**架构推论：** 「中断型订阅先于普通订阅」让拦截语义确定可预测，代价是注册顺序成为隐式契约。

**架构推论：** 「快照代替锁」避免了迭代中字典变更崩溃，但订阅变更在本次投递中不会生效，是最终一致而非立即一致。

**架构推论：** 「瞬态事件不落历史」节省存储与回放成本，代价是调试时需要 `persist_all=True` 才能看到完整流。

**而有一处主核明显更强：**「订阅与投递要可观测、可审计」。PG 有 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE` 的执行路径，ag2 的 `MemoryStream` 只有源码 TODO 提示并发风险——**运行时谁订阅了、谁拦截了、投递耗时多少，都查不到**。

对 agent 工程的四条启示：其一，事件总线要区分拦截与观察两层。其二，订阅生命周期绑定到执行作用域。其三，跨回合输入用收件箱而非中断当前回合。其四，瞬态事件与持久事件要分级存储。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/context.py` | `Stream` | 事件流协议契约 |
| `ag2/stream.py` | `MemoryStream` | 内存事件总线实现 |
| `ag2/stream.py` | `subscribe` / `send` | 订阅注册与顺序投递 |
| `ag2/stream.py` | `sub_scope` | 作用域绑定的临时订阅 |
| `ag2/stream.py` | `enqueue` | 跨回合输入收件箱 |
| `ag2/events/base.py` | `BaseEvent` | 类型化事件基类 |
| `ag2/events/base.py` | `Field` | 事件字段描述符 |
| `ag2/events/conditions.py` | `Condition` | 可组合事件条件 |

## 参考

- [AG2 源码：ag2/stream.py](https://github.com/ag2ai/ag2/blob/main/ag2/stream.py)
- [AG2 源码：ag2/events/base.py](https://github.com/ag2ai/ag2/blob/main/ag2/events/base.py)
- [发布-订阅模式（Wikipedia）](https://en.wikipedia.org/wiki/Publish%E2%80%93subscribe_pattern)
- [PostgreSQL `pg_stat_activity` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)

## 与主核 / AI 的关系

`Stream` 事件总线与主核（多模态数据库内核）在「**变更如何被传播、订阅如何被管理**」这个问题上同构。

**其一，中断型订阅对应主核的约束检查。** `MemoryStream.send` 先跑 `_interrupters`、返回假值即终止投递，与主核写入前的约束校验同构——**不合法的操作在执行前被拒绝**。但主核的约束定义在 catalog 里可查询，ag2 的中断型订阅只在运行时字典里。

**其二，条件订阅对应 `WHERE` 子句与索引。** `Stream.where(condition)` 与 `Condition` 的 `&`/`|`/`~` 组合，把「只处理某类事件」做成声明式过滤，与 SQL 的谓词下推同构——**过滤条件与处理逻辑分离**。

**其三，收件箱对应主核的异步任务队列。** `pending_messages` 跨 `ask` 存活、后台任务结果由下一次 `ask` 合并，与主核后台任务写入待处理队列同构——**异步结果不能打断当前事务**。

**其四，快照投递对应 MVCC 快照。** `send` 对订阅字典取 `tuple(...)` 快照，本次投递不受订阅变更影响，与主核 MVCC 的读快照同构——**一次观察看到一致的世界**。

**而有一处主核明显更强：「事件投递路径与状态要可查询」。** PG 有 `EXPLAIN ANALYZE`、`pg_stat_activity.wait_event_type`、`pg_locks`，ag2 的 `MemoryStream` 只有源码 TODO 承认并发风险——**系统正在投递什么、被谁拦截、为什么慢，必须能回答**。

对 agent 工程的四条启示：其一，事件总线要区分拦截与观察两层。其二，订阅生命周期绑定到执行作用域。其三，跨回合输入用收件箱而非中断当前回合。其四，瞬态事件与持久事件要分级存储。
