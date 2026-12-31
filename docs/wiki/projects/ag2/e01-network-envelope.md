---
project: ag2
feature: network-envelope
title: Envelope 消息封装与 Hub 总线
page_type: feature
schema_version: 2
refs:
  - path: ag2/network/envelope.py
    symbols: [Envelope, visible_to, EV_PACKET, Priority]
  - path: ag2/network/hub/core.py
    symbols: [Hub, post_envelope, create_channel, _dispatch, read_wal]
---

<figure class="wiki-viz" data-viz="ag2-e01-network-envelope" data-kind="flow-chart" data-title="AG2 Envelope 消息封装与 Hub 总线：WAL 先写后折与握手预检"></figure>

## 一句话职责

`Envelope` 是 agent 之间唯一的消息载体（含频道、发送者、受众、事件类型、因果与深度字段），`Hub` 是中心总线：建频道、投递信封、写 per-channel WAL、在锁内折叠状态，并在重启后从 WAL 恢复。

## 机制是什么

**先说与经典 AutoGen 的差别：本仓没有 `GroupChat` / `GroupChatManager`。** 多 agent 编排从「一个管理器持有 agent 列表并轮流选人」变成了「Hub 持有频道、参与者在频道里发 `Envelope`」。`GroupChat` 被拆成两件东西：`Envelope`（消息怎么描述）+ `ChannelAdapter`（这个频道的事件如何被折叠成状态）。这是 v1.0 最结构性的一次改写。

**`Envelope` 是 dataclass，字段语义逐条写进 docstring：**
- `envelope_id`："hub-stamped on accept (UUID7-like). Sender-side construction leaves this empty; ``Hub.post_envelope`` populates."；
- `audience`："``None`` broadcasts within the channel; a list targets a subset. Hub WAL stores the full envelope regardless of addressing (audit + debug); ``notify`` lands only on listed peers."；
- `causation_id`："envelope this is responding to. Used by view policies to thread replies to their prompts."；
- `depth`："delegation hop count. Hub auto-increments on the reply path; ``Rule.limits.delegation_depth`` caps it."；
- `ttl_seconds`："per-envelope TTL. ``None`` defers to the channel's ``expires_at``."；
- `idempotency_key`："dedup key reserved for cross-process transports; the in-process hub serialises under a per-channel lock and ignores it."。

**事件类型是固定的常量集，不是运行时字符串。** `envelope.py` 顶部定义 `EV_TEXT = "ag2.msg.text"`、`EV_PACKET = "ag2.packet"`、`EV_CHANNEL_INVITE` / `ACK` / `REJECT` / `OPENED` / `CLOSED` / `EXPIRED`、`EV_EXPECTATION_VIOLATED`、`EV_CONTEXT_SET`、`EV_TASK_CANCEL_REQUEST` / `EV_TASK_CANCELLED`。注释说明："Fixed set; new names are added in code, not at runtime. User-defined event types may be posted with arbitrary strings — the framework only special-cases the names below."

**`EV_PACKET` 是「一次完整回合」的原子载体。** 注释给出 `event_data` 结构：`routing`（`kind: handoff|text`、可选 `tool` / `reason` / `target`）、`context_updates`（`set` / `delete`）、`body`（最终文本）。**这就是 v1 里「谁下一位发言」的信息来源**——不是管理器状态，而是包里的 `routing.target`。

**`visible_to(envelope, participant_id)` 是唯一的可见性判据**：发送者总能看到自己的信封，`audience=None` 对全频道可见，子集寻址只对列出的参与者可见。

### 为什么可见性只有三个判据

发送者总可见、audience=None 广播、子集只对列出者 —— visible_to 一处定义。

### 为什么预检在握手前

否则邀请会被静默过滤，创建者挂在 ack 等待上。

### 为什么折叠在锁内

validate、append、fold、on_accepted 要原子 —— 锁内。

### 为什么 WAL 按频道分

per-channel WAL —— 各自重放。

### 为什么地址与可见性分离

审计要全量、投递要私密 —— 两个口径。

### 为什么 Hub 串行化

进程内锁替代幂等键 —— 简单。

### 为什么 hub 持 per-channel 锁

投递与折叠要串行 —— 一个锁。

### 为什么 fold 是纯函数

状态重建可重放 —— 确定性。

### 为什么 arbiter 有四个入口

register / channel_open / send / inbox —— 四条门。

### 为什么 Allow/Deny 是两种结果

二值判定 —— 简单。

### 为什么把 GroupChat 拆成两个东西

Envelope 描述消息、ChannelAdapter 折叠事件 —— 拆开。

### 为什么折叠是纯函数

状态是日志的确定性函数 —— 可重放。

## 怎么实现的

`Hub.post_envelope` → `_post_envelope_impl` 是一个**分层校验链**，顺序很讲究：发送者必须已注册（`NotFoundError`）→ `arbiter.authorize_send` 出站访问与委派深度（`Deny` 即抛）→ 频道必须存在且非终态（`channel ... is {state}`）→ 非协议事件要求频道 `ACTIVE` → 发送者必须是参与者（除「对等取消请求」这一例外）→ 频道必须有已注册的适配器（注释区分了「频道没注册」与「频道不存在」两种错误）→ 非协议事件才做收件箱容量检查（"Protocol invites / acks / opens / closes must always reach participants for the channel machine to advance."）。

**关键段在 per-channel 的 WAL 锁内**：注释 "Critical section: validate, append, fold, on_accepted under lock." 顺序是 `adapter.validate_send(metadata, envelope, state)` → `envelope.envelope_id = self._mint_envelope_id()` 与 `envelope.created_at = self._clock()` 盖章 → 可选 tracer 开 span 并 `inject_traceparent` → `await self._wal_append(envelope)` **先写日志** → `new_state = adapter.fold(envelope, state)` → `adapter.on_accepted(metadata, envelope, new_state)`。**「先 WAL 后改状态」与数据库的 write-ahead 是同一条纪律。**

`create_channel` 是一段握手协议：校验创建者已注册、参与者非空且无重复、非创建者参与者已注册，创建者自动前置进列表；`arbiter.authorize_channel_open` 做**预检**（注释解释 "The dispatch path silently filters envelopes whose sender is not in the recipient's whitelist; without a pre-check, an invite to a blocking recipient would be dropped and the creator would hang on the ack waiter."）；然后分配 `channel_id`、解析 TTL（`parse_duration` + `_expires_at`）、按人数分配角色（2 人时创建者 `INITIATOR` / 另一人 `RESPONDENT`，多人时其余为 `PARTICIPANT`）、带 `order` 与 `joined_at`、状态置 `PENDING`、发邀请等 ack。docstring 明确握手语义："the handshake is all-or-nothing — any reject fails creation"。

`read_wal` 与 `_load_channel` / `_load_task` / `_load_agent` 构成恢复路径：`hydrate()` 从磁盘把 passport、resume、rule、skill、频道元数据、任务元数据读回内存，**频道状态靠重放 WAL 的 `fold` 重建**——**「状态是日志的折叠」**，这正是 `WorkflowAdapter.fold` 存在的理由。

### 为什么盖章在锁内

envelope_id 与 created_at 的分配要串行 —— 锁内。

### 为什么 hydrate 读回各类元数据

passport、resume、rule、skill —— 都要。

### 为什么 read_wal 要重放

状态是日志的折叠 —— 重放即重建。

### 为什么有 on_inbox_pressure 回调

积压要能通知 —— 一个回调。

### 为什么有 health()

总线健康检查 —— 一个入口。

### 为什么 create_channel 要校验重复

参与者不能重复 —— 去重。

### 为什么创建者自动前置

第一个位置 —— 前置。

### 为什么按人数分角色

2 人 vs 多人 —— 不同角色集。

### 为什么带 order 与 joined_at

顺序与时间 —— 两个字段。

### 为什么区分「频道没注册」与「频道不存在」

两种错误 —— 诊断要清楚。

## 关键取舍

**源码事实：** `ag2/network/envelope.py`（163 行）定义 `Priority = Literal["background", "normal", "urgent"]`、`class Envelope`（字段 docstring 逐条解释 `audience` / `causation_id` / `depth` / `ttl_seconds` / `idempotency_key`）、`EV_PACKET = "ag2.packet"`（注释给出 `routing` / `context_updates` / `body` 结构）、`visible_to`；`ag2/network/hub/core.py`（3057 行）定义 `class Hub`（`open` / `hydrate` / `start` / `close` / `create_channel`（docstring "the handshake is all-or-nothing — any reject fails creation"）/ `post_envelope` / `_post_envelope_impl`（注释 "Critical section: validate, append, fold, on_accepted under lock."）/ `_dispatch` / `read_wal` / `_load_channel`）。

**架构推论：** 「状态 = 日志的折叠」让重启恢复与审计共用一条数据源，代价是每个适配器必须实现纯函数式的 `fold`。

**架构推论：** 「预检比事后补偿重要」——邀请前先查对方是否接受，否则创建者会挂在等待 ack 上。这是分布式握手的经典陷阱。

**架构推论：** 「地址与可见性分离」让 WAL 存完整信封（审计需要）而投递只落受众（隐私需要），两者用不同口径是正确的。

**而有一处主核明显更强：**「总线状态与投递积压要可查询」。PG 有 `pg_stat_activity`、`pg_stat_replication`、`pg_locks`；`Hub` 有 `health()` 与 `on_inbox_pressure` 回调，但没有「当前频道数、积压信封数、最慢投递」的查询视图。

对 agent 工程的四条启示：其一，消息载体要把因果、深度、TTL、幂等键都显式带上。其二，状态从日志折叠而来，别另存一份真相。其三，握手前做接收方预检，避免悬挂等待。其四，审计口径与投递口径可以不同。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/network/envelope.py` | `Envelope` | agent 间消息载体 |
| `ag2/network/envelope.py` | `visible_to` | 可见性判定 |
| `ag2/network/envelope.py` | `EV_PACKET` | 回合包事件类型 |
| `ag2/network/envelope.py` | `Priority` | 优先级字面量 |
| `ag2/network/hub/core.py` | `Hub` | 中心总线 |
| `ag2/network/hub/core.py` | `create_channel` | 建频道与握手 |
| `ag2/network/hub/core.py` | `post_envelope` | 投递入口 |
| `ag2/network/hub/core.py` | `_dispatch` | 分发到参与者 |
| `ag2/network/hub/core.py` | `read_wal` | 重放日志 |
| `ag2/network/hub/layout.py` | `wal_path` | 每频道 WAL 路径 |

## 参考

- [AG2 源码：ag2/network/envelope.py](https://github.com/ag2ai/ag2/blob/main/ag2/network/envelope.py)
- [AG2 源码：ag2/network/hub/core.py](https://github.com/ag2ai/ag2/blob/main/ag2/network/hub/core.py)
- [Write-ahead logging（Wikipedia）](https://en.wikipedia.org/wiki/Write-ahead_logging)
- [PostgreSQL pg_locks 文档](https://www.postgresql.org/docs/current/view-pg-locks.html)

## 与主核 / AI 的关系

`Envelope` + `Hub` 与主核（多模态数据库内核）在「**消息怎么被持久化、状态怎么被重建、并发怎么被保护**」这个三角上高度同构。

**其一，WAL 先写后改就是 write-ahead log。** `_post_envelope_impl` 的 "Critical section: validate, append, fold, on_accepted under lock." 与主核 WAL 协议同构——**先落日志再改内存状态**。差别在于主核的 WAL 有 LSN、有检查点、有崩溃恢复三段式，ag2 的 per-channel WAL 只有「重放 + fold」两段，没有检查点机制。

**其二，`fold` 对应主核的 redo/undo。** `ChannelAdapter.fold(envelope, state) -> state` 是纯函数式状态重建，与主核 redo 重放同构——**状态是日志的确定性函数**。但主核还需 undo（回滚未提交事务），ag2 的 fold 只有前进没有回退。

**其三，`visible_to` 对应行级权限。** 发送者可见、广播可见、子集寻址可见，与主核的行级安全（RLS）同构——**同一份数据对不同主体可见性不同**。差别在于 PG 的 RLS 由 catalog 里的策略定义并可用 `EXPLAIN` 验证，ag2 的 `visible_to` 是硬编码函数。

**其四，`arbiter` 对应 `pg_hba.conf` 的连接与授权规则。** `authorize_send` / `authorize_inbox` / `authorize_channel_open` / `authorize_register` 四道门，与主核按规则判定是否放行同构——**访问控制集中在一处**。`Allow` / `Deny` 两个结果类型，与主核的「允许/拒绝」二值判定同构。

**而有一处主核明显更强：「总线与投递的运行状态要可查询」。** PG 有 `pg_stat_activity`（谁在跑什么、等什么）、`pg_stat_replication`（复制积压）、`pg_locks`（谁锁了什么）；`Hub` 只有 `health()` 与 `on_inbox_pressure` 回调，**积压多少、最慢一次投递多久、哪个频道 WAL 最大，都查不到**。

对 agent 工程的四条启示：其一，消息载体显式带上因果、深度、TTL、幂等键。其二，状态从日志折叠，别另存真相。其三，握手前预检接收方，避免悬挂。其四，审计口径与投递口径分离。

## 先讲个场景

### 场景一：Envelope 是唯一载体

频道、发送者、受众、事件类型、因果与深度 —— 全在信封里。

### 场景二：没有 GroupChat 管理器

编排变成 Hub 持有频道、参与者在频道里发 Envelope —— 结构性改写。

### 场景三：Hub 写 per-channel WAL

投递前先落日志 —— 与 write-ahead 同一条纪律。

### 场景四：频道的状态是日志的折叠

重启后靠重放 WAL 的 fold 重建 —— 这就是 fold 存在的理由。

### 场景五：envelope.py 163 行

消息载体很小 —— 语义写在 docstring。

### 场景六：hub/core.py 3057 行

总线是大文件 —— 校验链与锁都在里面。

### 场景七：envelope_id 由 hub 盖章

发送方留空 —— 接受时分配。

### 场景八：audience 列表只落通知

WAL 存全量 —— notify 只给列出的人。

### 场景九：tracer span 注入 traceparent

可选 —— 有 tracer 才开。

### 场景十：role 按人数分

2 人 INITIATOR / RESPONDENT，多人其余 PARTICIPANT。

### 场景十一：state 置 PENDING

握手完成才 ACTIVE —— 一个状态机。

### 场景十二：频道有过期时间

expires_at 由 parse_duration 算出 —— TTL。

### 场景十三：频道事件五个

INVITE / ACK / REJECT / OPENED / CLOSED / EXPIRED —— 六个名字。

### 场景十四：任务取消两个

EV_TASK_CANCEL_REQUEST 与 EV_TASK_CANCELLED —— 请求与确认。

## 数据结构长什么样

### Envelope 的六个字段

envelope_id（hub 盖章）、audience、causation_id、depth、ttl_seconds、idempotency_key。

### 事件类型常量集

EV_TEXT、EV_PACKET、EV_CHANNEL_OPENED/CLOSED/EXPIRED 等 —— 固定名字，新名写进代码。

### EV_PACKET 的三个键

routing（kind handoff|text）、context_updates（set/delete）、body（最终文本）。

### Priority 字面量

background / normal / urgent —— 三档。

### 为什么 envelope_id 留空

发送方不分配 —— hub 盖章。

### 为什么 audience 可为 None

None 广播 —— 一个哨兵值。

### 为什么有 causation_id

对接回复提问 —— 因果链。

### 为什么有 depth

委派跳数 —— Hub 自动加一。

### 为什么有 ttl_seconds

每信封 TTL —— None 用频道。

### 为什么有 idempotency_key

跨进程去重 —— 进程内忽略。

### 为什么事件名是常量

固定集 —— 新名写代码。

### 为什么有 created_at

hub 盖章时间 —— 与 id 一起。

### 为什么 has sender 字段

发送者 —— 参与者之一。

### 为什么有 channel_id

信封属于哪个频道 —— 一个字段。

### 为什么有 event_type

事件是哪种 —— 常量之一。

### 为什么 event_data 是 dict

包内容多态 —— 结构在注释里。

### 为什么 priority 是 Literal

三档 —— 类型层约束。

### 为什么 routing 分 handoff 与 text

两类动作 —— 一个枚举。

### 结构小结

Envelope 六字段、事件常量集、EV_PACKET 三键、visible_to 判据 —— 消息载体就这些。

### 为什么有 EV_CONTEXT_SET

上下文更新 —— 一个事件名。

### 为什么有 EV_EXPECTATION_VIOLATED

期望被违背 —— 一个事件名。

### 为什么有 ChannelAdapter 接口

validate_send / fold / on_accepted —— 三个方法。

### 为什么有 view 策略

causation_id 给它们用 —— 一个消费者。

### 为什么有 Rule.limits

delegation_depth —— 一个上限。

### 为什么有 on_accepted

折叠之后的钩子 —— 一个回调。

### 为什么 Envelope 带因果与深度

回复要与提示挂钩 —— causation；委派要限跳数 —— depth。

### 为什么带 TTL

每条信封可以有自己的寿命 —— 一个字段。

### 为什么带幂等键

跨进程传输去重用 —— 留一个口子。

### 为什么事件常量集中在模块顶部

一处定义 —— 全仓引用。

### 为什么有 routing 与 body

动作信息与文本分开 —— 两个键。

### 为什么有 context_updates

随包更新上下文 —— set 与 delete。

### 为什么 priority 三档而非数值

语义更清楚 —— Literal。

### 为什么 visible_to 要 participant_id

判据是身份 —— 一个参数。

### 为什么有 EV_PACKET 的三层结构

routing 决定去向、context_updates 改上下文、body 是文本 —— 三层各司其职。

### 为什么 event_type 用常量而非枚举

字符串直接比较 —— 简单。

### 为什么 Hub 有 adapter 表

频道到适配器 —— 一个映射。

### 为什么有 inbox

参与者收件箱 —— 一个容器。

### 为什么有 state 对象

频道状态由 fold 生成 —— 一类数据。

### 为什么有 limits 对象

委派深度上限 —— 一种约束。


### 为什么 Envelope 是事件类型加数据

事件名与数据分开存 —— 两个字段。


### 为什么有 depth 与 causation 的配合

回复时带上前文因果 —— 一起维护。

## 一次操作里数据怎么变

### 一次 一次 post_envelope

校验链 → 锁内 validate → 盖章 → WAL → fold → on_accepted。

### 一次 一次 create_channel

校验 → 预检 → 分配 id → 解析 TTL → 分角色 → PENDING → 等 ack。

### 一次 一次收到拒绝

握手 all-or-nothing —— 任一 reject 就失败。

### 一次 一次重启恢复

read_wal 重放，fold 重建状态 —— 不另存真相。

### 一次 一次发送者未注册

NotFoundError —— 第一道。

### 一次 一次 authorize_send 拒绝

Deny 即抛 —— 第二道。

### 一次 一次频道终态

channel ... is {state} —— 拒绝。

### 一次 一次非协议事件

要求频道 ACTIVE —— 协议事件例外。

### 一次 一次非参与者发送

除对等取消请求 —— 拒绝。

### 一次 一次适配器未注册

与频道不存在分开报 —— 两个错。

### 一次 一次收件箱容量

非协议事件才查 —— 满了。

### 一次 一次出站授权

arbiter.authorize_send 判 —— 出站访问与深度。

### 一次 一次频道状态检查

存在且非终态 —— 一个判断。

### 一次 一次参与者检查

发送者必须是参与者 —— 一个集合。

### 一次 一次适配器检查

频道有已注册的适配器 —— 一个表。

### 一次 一次收件箱检查

容量够了才收 —— 非协议事件。

### 一次 一次 validate_send

适配器自校验 —— 投递前。

### 一次 一次 append WAL

先写日志 —— 再 fold。

### 一次 一次 fold

adapter.fold(envelope, state) —— 新状态。

### 一次 一次 on_accepted

adapter.on_accepted(metadata, envelope, new_state) —— 通知。

### 一次 一次 mint id

_mint_envelope_id —— 一个方法。

### 一次 一次 clock 盖章

created_at = self._clock() —— 时间。

### 一次 一次 dispatch

按 audience 分发 —— 投递。

### 一次 一次拒绝后不写日志

校验失败直接抛 —— 不入 WAL。

### 一次 一次握手 ack 到达

状态从 PENDING → ACTIVE —— 一个迁移。

### 一次 一次信封被盖章

envelope_id 与 created_at —— 锁内写。

### 一次 一次 WAL 追加

await self._wal_append(envelope) —— 先写。

### 一次 一次状态折叠

new_state = adapter.fold(...) —— 后改。

### 一次 一次通知回调

on_accepted(metadata, envelope, new_state) —— 钩子。

### 一次 一次地址过滤

_dispatch 按 audience 过滤 —— 只投给列出的。

### 一次 一次加入收件箱

落入参与者的收件箱 —— 满了会拒。

### 一次 一次频道关闭

EV_CHANNEL_CLOSED —— 状态变终态。

### 一次 一次 adapter 校验通过

进入锁内 —— 盖章。

### 一次 一次 WAL 写入完成

信封持久化 —— 再折叠。

### 一次 一次状态变化

fold 返回新 state —— 替换旧。

### 一次 一次通知完成

on_accepted 调完 —— 投递。

### 一次 一次发送者被授权

arbiter 返回 Allow —— 放行。

### 一次 一次收件箱有空间

容量内 —— 入列。

### 一次 一次频道缺少适配器

抛错 —— 无法折叠。

## 边界与常见误解

- 不是 idempotency_key 对进程内生效：Hub 串行化并忽略它，留给跨进程传输。
- 不是 audience 决定存储：WAL 存完整信封，notify 只落受众。
- 不是所有事件都查收件箱容量：协议事件必达，否则频道机器动不了。
- 不是 fold 能回退：只有前进没有 undo。
- 不是 depth 无限：Rule.limits.delegation_depth 封顶。

- 不是所有消息都广播：audience 可以只列子集。
- 不是频道状态在内存里是真相：真相在 WAL。
- 不是 depth 由发送者管：Hub 自动加一。

- 不是 advisory 的可见性：visible_to 硬编码。
- 不是每条事件都查容量：协议事件必达。

- 不是消息发出即被看见：要过 visible_to。
- 不是适配器可缺：缺了报错且区分两类。
- 不是频道不存在与没注册是一回事：两种错误。
- 不是 pre-check 可省：省了会悬挂。

- 不是 tracer 必有：可选。

- 不是事件名能运行时新增：固定集写代码里。
- 不是 packet 与 text 同构：packet 分三键。
- 不是 WAL 永远能读：要靠 hydrate 重建。

- 不是可见性由发送者决定：由 visible_to 判。
- 不是 depth 自动减：只加不减。

- 不是 Envelope 字段都可省略：多数有默认。
- 不是 PENDING 时能发普通消息：要 ACTIVE。

- 不是握手成功即已活跃：还要 OPENED。
