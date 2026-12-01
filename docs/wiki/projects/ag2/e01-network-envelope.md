---
project: ag2
feature: network-envelope
title: Envelope 消息封装与 Hub 总线
page_type: feature
schema_version: 1
refs:
  - path: ag2/network/envelope.py
    symbols: [Envelope, visible_to, EV_PACKET, Priority]
  - path: ag2/network/hub/core.py
    symbols: [Hub, post_envelope, create_channel, _dispatch, read_wal]
---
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

## 怎么实现的

`Hub.post_envelope` → `_post_envelope_impl` 是一个**分层校验链**，顺序很讲究：发送者必须已注册（`NotFoundError`）→ `arbiter.authorize_send` 出站访问与委派深度（`Deny` 即抛）→ 频道必须存在且非终态（`channel ... is {state}`）→ 非协议事件要求频道 `ACTIVE` → 发送者必须是参与者（除「对等取消请求」这一例外）→ 频道必须有已注册的适配器（注释区分了「频道没注册」与「频道不存在」两种错误）→ 非协议事件才做收件箱容量检查（"Protocol invites / acks / opens / closes must always reach participants for the channel machine to advance."）。

**关键段在 per-channel 的 WAL 锁内**：注释 "Critical section: validate, append, fold, on_accepted under lock." 顺序是 `adapter.validate_send(metadata, envelope, state)` → `envelope.envelope_id = self._mint_envelope_id()` 与 `envelope.created_at = self._clock()` 盖章 → 可选 tracer 开 span 并 `inject_traceparent` → `await self._wal_append(envelope)` **先写日志** → `new_state = adapter.fold(envelope, state)` → `adapter.on_accepted(metadata, envelope, new_state)`。**「先 WAL 后改状态」与数据库的 write-ahead 是同一条纪律。**

`create_channel` 是一段握手协议：校验创建者已注册、参与者非空且无重复、非创建者参与者已注册，创建者自动前置进列表；`arbiter.authorize_channel_open` 做**预检**（注释解释 "The dispatch path silently filters envelopes whose sender is not in the recipient's whitelist; without a pre-check, an invite to a blocking recipient would be dropped and the creator would hang on the ack waiter."）；然后分配 `channel_id`、解析 TTL（`parse_duration` + `_expires_at`）、按人数分配角色（2 人时创建者 `INITIATOR` / 另一人 `RESPONDENT`，多人时其余为 `PARTICIPANT`）、带 `order` 与 `joined_at`、状态置 `PENDING`、发邀请等 ack。docstring 明确握手语义："the handshake is all-or-nothing — any reject fails creation"。

`read_wal` 与 `_load_channel` / `_load_task` / `_load_agent` 构成恢复路径：`hydrate()` 从磁盘把 passport、resume、rule、skill、频道元数据、任务元数据读回内存，**频道状态靠重放 WAL 的 `fold` 重建**——**「状态是日志的折叠」**，这正是 `WorkflowAdapter.fold` 存在的理由。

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
