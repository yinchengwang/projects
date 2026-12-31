---
project: ag2
feature: event-stream
title: 类型化事件流与条件订阅
page_type: feature
schema_version: 2
refs:
  - path: ag2/stream.py
    symbols: [MemoryStream, Stream, sub_scope, subscribe, send, enqueue]
  - path: ag2/events/base.py
    symbols: [BaseEvent, Field, to_dict, from_dict]
---

<figure class="wiki-viz" data-viz="ag2-a02-event-stream" data-kind="flow-chart" data-title="AG2 类型化事件流与条件订阅：MemoryStream、条件与收件箱"></figure>

## 一句话职责

`Stream` 是 ag2 的事件总线：所有智能体循环内的通信都以 `BaseEvent` 发布，`MemoryStream` 按注册顺序分发给普通订阅者与中断型订阅者，并用条件过滤与 `sub_scope` 临时订阅把「谁处理哪个事件」变成可组合的声明。

## 机制是什么

**AG2 v1 是「事件驱动」框架，不是回调式框架。** 仓库的 `AGENTS.md` 明确写："all agent-loop communication flows through the `Stream` as typed events"。`ag2/context.py` 里的 `Stream` Protocol 定义了统一契约：`history`、`pending_messages`、`send`、`enqueue`、`spawn_background`、`where`、`join`、`subscribe`、`unsubscribe`、`sub_scope`、`get`。`MemoryStream` 是内存实现，`SubStream` 是带条件的视图（共享父流 history）。

**订阅分两类、有顺序语义。** `MemoryStream.subscribe(func, interrupt=False, condition=None, timeout=None, sync_to_thread=True)` 把订阅放进 `_subscribers` 或 `_interrupters` 两个字典；`send` 先按注册顺序跑 `_interrupters`——任一中断型订阅者返回假值就 `return`，事件不再下发；随后才跑普通订阅者。**这就是「拦截/改写」与「观察」的分层**：中断者可改写事件（返回新事件赋值 `event = e`），普通者只接收。事件对象上的 `delivery_of(event)` 还会给出 `validate` 钩子，投递前逐订阅者校验。

**`BaseEvent` 是带字段描述与条件匹配的事件基类。** `ag2/events/base.py` 定义 `Field`（描述符，`default_factory`、`__set__`）、`_ConditionMeta`（元类让 `EventType.field == value` 生成 `Condition`）、`BaseEvent`（`source_event`、`to_dict` / `from_dict`、`__repr__` 截断）。`events/conditions.py` 的 `Condition` 支持 `&` / `|` / `~` 组合，`Stream.where(condition)` 返回过滤视图——这正是 `ToolExecutor` 用 `stream.where(ToolCallsEvent).sub_scope(...)` 注册处理器的基础。

### 为什么中断先于普通

拦截语义确定、可预测 —— 代价是注册顺序成为隐式契约。

### 为什么用事件总线而不是回调

所有通信走一条流 —— 可订阅、可过滤、可回放。

### 为什么瞬态事件分级

流式增量不该污染历史 —— 分级存储。

### 为什么中断与观察分层

拦截要改事件、观察只看 —— 两种角色。

### 为什么收件箱不打断回合

异步结果下一回合再处理 —— 不干扰。

### 为什么用条件订阅

过滤与处理分离 —— 声明式。

### 为什么瞬态事件不落历史

实时产物被最终产物取代 —— 不污染回放。

### 为什么用事件类型而不是字符串

类型化 —— 过滤与匹配更稳。

### 为什么一轮投递一个快照

避免迭代中变更 —— 一致。

## 怎么实现的

`MemoryStream.__init__` 默认订阅 `EventHandler(_FilteredStorage(storage).save_event)`：除 `persist_all=True` 外，带 `__transient__` 的事件（流式块、生命周期事件）不落历史——**「实时产物被最终产物取代，不该污染回放」**。`pending_messages` 是跨 `ask` 存活的收件箱：`enqueue()` 只把 `Input` 归一后追加 `ModelRequest(parts, origin=origin)`，不通知任何人；`Stream` 协议注释说明后台任务完成后入队的事件会由下一次 `ask` 合并进初始请求——**「异步结果不打断当前回合」**。`spawn_background` 把任务放进 `_background_tasks` 并在完成时移除。

`send` 的循环把 `validate()` 放在 `condition` 判断之前，并对订阅者字典取 `tuple(...)` 快照——代码里的 TODO 直说："we need to publish under RWLock to prevent subscribers dictionary mutation. Now it is protected by copy"。**「用不可变快照代替锁」是这里的务实取舍**。每个订阅通过 `_InjectedCall(build_model(...))` 做依赖注入，`timeout` 覆盖依赖解析、处理与清理，超时抛 `TimeoutError` 并停止向后续订阅者投递。

`sub_scope` 是 `ABCStream` 提供的上下文管理器：`ToolExecutor.register` 用 `stack.enter_context(context.stream.where(ToolCallsEvent).sub_scope(EventHandler(self.execute_tools)))` 在回合作用域内挂载处理器，退出作用域自动解绑——**「订阅生命周期绑定到执行作用域」**，与 §a01 的 `AsyncExitStack` 是同一套资源管理风格。

### 为什么用快照代替锁

避免迭代时字典变更崩溃 —— 代价是最终一致而非立即一致。

### 为什么用 tuple 快照

迭代中字典可能被改 —— 快照安全。

### 为什么要 persist_all

调试时看完整流 —— 开关。

### 为什么用 _FilteredStorage

过滤 __transient__ —— 存储层先过一道。

### 为什么用 tuple 而不是 list

不可变快照 —— 迭代安全。

### 为什么用 _InjectedCall

依赖注入 —— 订阅函数拿得到所需对象。

### 为什么用 ABCStream

共享子类行为 —— 一个基类。

### 为什么用 _InjectedCall 包订阅

依赖注入 —— 统一。

### 为什么有 sync_to_thread 参数

同步函数可以放线程跑 —— 不阻塞。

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

## 先讲个场景

### 场景一：事件驱动而非回调式

AGENTS.md：all agent-loop communication flows through the Stream as typed events —— 一条总线。

### 场景二：两类订阅有先后

_interrupters 先跑、任一返回假值就 return —— 之后才轮到普通订阅者。

### 场景三：条件过滤

Stream.where(condition) 返回过滤视图 —— 只处理某类事件。

### 场景四：收件箱

pending_messages 跨 ask 存活 —— 后台任务结果由下一次 ask 合并。

### 场景五：validate 钩子

delivery_of(event) 给出 validate —— 投递前逐个订阅者校验。

### 场景六：Where 视图

Stream.where(condition) 返回过滤视图 —— 声明式。

### 场景七：子流共享父 history

SubStream 带条件 —— 共享父流历史。

### 场景八：所有 agent 循环都走 Stream

通信统一为类型化事件 —— 不靠回调。

### 场景九：并发风险写在 TODO

protected by copy —— 用快照替代锁。

### 场景十：检测 ToolCallsEvent

ToolExecutor 订阅 ToolCallsEvent —— 处理工具调用。

### 场景十一：订阅在作用域内

stack.enter_context(...sub_scope(...)) —— 回合结束解绑。

### 场景十二：MemoryStream 落历史

默认订阅 EventHandler —— 存事件。

### 场景十三：persist_all 开关

为真时瞬态事件也落 —— 调试用。

### 场景十四：订阅在注册顺序里

注册顺序就是投递顺序 —— 隐式契约。

### 场景十五：事件被改写后继续

中断者返回新事件 —— 投递给下游。

## 数据结构长什么样

### Stream 协议的方法

history、pending_messages、send、enqueue、spawn_background、where、join、subscribe、unsubscribe、sub_scope、get。

### MemoryStream 的两个订阅字典

_subscribers 与 _interrupters —— 普通与中断两类。

### BaseEvent 的三个面

Field 描述符、_ConditionMeta 元类、source_event 与 to_dict/from_dict。

### Condition 的组合

& / | / ~ —— 三种组合。

### _background_tasks

spawn_background 把任务放进它，完成时移除。

### SubStream

带条件的视图 —— 共享父流 history。

### __transient__ 标记

带它的事件不落历史 —— 流式块与生命周期事件。

### 为什么 Stream 是 Protocol

统一契约 —— 只要实现这些方法。

### 为什么有 join

等待后台任务 —— 汇合。

### 为什么有 get

按条件取事件 —— 查询面。

### 为什么有 spawn_background

后台任务 —— 不阻塞回合。

### 为什么有 unsubscribe

取消订阅 —— 反注册。

### 为什么有 sub_scope

作用域内临时订阅 —— 退出解绑。

### 为什么有 _ag2_turn_lock

MemoryStream 的 __slots__ 里有它 —— 回合锁。

### 为什么 create 要用 Field

字段描述符 —— __set__ 拦截。

### 为什么 to_dict/from_dict 成对

序列化与还原 —— 成对。

### 为什么 __repr__ 要截断

事件内容可能很长 —— 截断。

### 为什么 Condition 可组合

& / | / ~ —— 布尔组合。

### 为什么 ToolExecutor 用 where

stream.where(ToolCallsEvent) —— 只处理工具调用。

### 结构小结

Stream 协议、MemoryStream 的两个订阅字典、BaseEvent 与 Condition —— 事件总线就这些。

### 为什么有 source_event

事件来源链 —— 可追溯。

### 为什么 Condition 是类而非函数

可组合 —— & | ~。

### 为什么有 _FilteredStorage

过滤存储 —— 一层。

### 为什么有 storage

历史存储 —— 回放用。

### 为什么有 where 与条件

过滤视图 —— 只收部分事件。

### 为什么 get 能按条件取

查询事件 —— 与 where 类似的过滤。

### 为什么有 join

后台任务要等 —— 汇合点。

### 为什么有 pending_messages

跨回合的收件箱 —— 一个列表。

### 为什么有 history

事件历史 —— 回放。

### 为什么有 __transient__

标志位 —— 瞬态事件。

### 为什么 ModelRequest 要带 origin

来源信息 —— 包一下。

### 为什么用 Stream Protocol 而非基类

只要行为对即可 —— 结构子类型。

### 为什么有 SubStream

共享父流 history —— 视图。

### 为什么有 sub_scope 的上下文管理器

进入注册、退出解绑 —— 干净。

### 为什么订阅存进两个字典

普通与中断 —— 两类语义。

### 为什么 dict 需要快照

迭代期间可能改 —— 快照安全。


### 为什么 Field 用描述符

字段读写有钩子 —— __set__。事件字段能校验、能默认。

### 为什么事件要带类型

过滤、匹配、处理都按类型走 —— 类型是第一等公民。

### 为什么 Condition 可布尔组合

& / | / ~ —— 复杂过滤用组合表达。

### 为什么 where 返回视图而不是列表

不用复制 —— 共享底层。


### 为什么快照是 tuple 而不是 dict 拷贝

只需要列表式迭代 —— tuple 足够。


### 为什么事件用 to_dict 而不是直接序列化

自定义格式 —— 可控。

## 一次操作里数据怎么变

### 一次 send

先按注册顺序跑 _interrupters；任一返回假值就 return；再跑普通订阅者。

### 一次 中断者改写

return 新事件赋值 event = e —— 下游拿到的是改写后的。

### 一次 validate 校验

delivery_of(event) 给出 validate 钩子 —— 投递前逐订阅者校验。

### 一次 enqueue

把 Input 归一后追加 ModelRequest(parts, origin=origin) —— 不通知任何人。

### 一次 sub_scope

with 块内注册处理器 —— 退出自动解绑。

### 一次 超时

timeout 覆盖依赖解析、处理与清理 —— 超时抛 TimeoutError 并停止后续投递。

### 一次 订阅注册

subscribe 把 func 放进 _subscribers 或 _interrupters。

### 一次 注册时的参数

condition、timeout、sync_to_thread —— 三个可选。

### 一次 依赖注入

_InjectedCall(build_model(...)) —— 每订阅一次注入。

### 一次 后台任务完成

从 _background_tasks 移除 —— 收尾。

### 一次 事件落历史

EventHandler(_FilteredStorage(storage).save_event) —— 默认订阅者。

### 一次 pending 的合并

下一次 ask 把入队事件合进初始请求 —— 不打断当前回合。

### 一次 快照投递

send 对订阅者字典取 tuple(...) —— 快照。

### 一次 事件被拦截

中断者返回假值 —— 事件不再下发。

### 一次 事件被改写

中断者返回新事件 —— event 被替换。

### 一次 校验失败

validate 钩子在投递前 —— 逐订阅者。

### 一次 处理器退出

sub_scope 的 with 块结束 —— 自动解绑。

### 一次 一次 send 的超时

TimeoutError 抛出 —— 停止后续投递。

### 一次 事件传播结束

所有普通订阅者跑完 —— 一次 send。

### 一次 send 中没有中断者

直接进普通订阅者 —— 常见。

### 一次 订阅者抛错

传播给调用方 —— 不吞。

### 一次 where 过滤

只留下符合条件的事件 —— 视图。

### 一次 ToolExecutor 注册

stream.where(ToolCallsEvent).sub_scope(...) —— 作用域内。

### 一次 收件箱入队

ModelRequest 追加 —— 下回合合并。

### 一次 事件类型匹配

ToolCallsEvent 才进处理器 —— where 过滤。

### 一次 普通订阅者拿到事件

只读不改 —— 只观察。

### 一次 中断者改写后下游看到

event 已被替换 —— 新的。

### 一次 一次 validate 失败

投递前被挡 —— 不进处理。

### 一次 快照生成

tuple(...) —— O(n) 复制。

### 一次 事件进历史

save_event —— 写入存储。

### 一次 通过 enqueue 入队

不通知任何订阅者 —— 安静。

### 一次 回合结束收尾

后台任务移除 —— 干净。

### 一次 条件视图与过滤

where 后 sub_scope —— 组合。

## 边界与常见误解

- 不是所有事件都进历史：带 __transient__ 的默认不落历史，除非 persist_all=True。
- 不是订阅立即生效：send 取 tuple(...) 快照，本次投递看不到新订阅。
- 不是普通订阅者能改写事件：只有中断者可以返回新事件。
- 不是 enqueue 会通知：它只追加，不 announce。

- 不是所有事件都会落盘：__transient__ 除外。
- 不是订阅能中断投递：只有 interrupters 能。
- 不是 enqueue 会触发处理：只是追加。
- 不是 sub_scope 会永久注册：退出自动解绑。

- 不是所有订阅者都会被调用：interrupters 返回假值就停。
- 不是快照能保证立即一致：本次投递看不到新订阅。
- 不是 SubStream 有独立 history：共享父流。

- 不是 validate 在 condition 之后：顺序是 validate 先。

- 不是事件都会广播：中断者可以拦下。
- 不是订阅顺序可任意：注册顺序是隐式契约。
- 不是历史一定完整：__transient__ 不落。

- 不是 enqueue 会立即处理：等下一次 ask。

- 不是 where 视图会复制事件：共享底层。
- 不是 validate 是全局的：逐订阅者。
- 不是后台任务能打断回合：结果进收件箱。

- 不是订阅需要锁：快照足够。

- 不是所有事件都有 validate：带钩子的才校验。
- 不是没有订阅就没人看：存储订阅默认存在。
