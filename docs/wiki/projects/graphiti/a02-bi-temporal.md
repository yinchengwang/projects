---
project: graphiti
feature: bi-temporal
title: 双时间模型与矛盾消解
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/edges.py
    symbols: [EntityEdge, valid_at, invalid_at, expired_at, reference_time]
  - path: graphiti_core/utils/maintenance/temporal_edge_utils.py
    symbols: [normalize_future_temporal_bounds, apply_extracted_timestamps, _FUTURE_ASSERTION_RE, _DEADLINE_RE]
  - path: graphiti_core/utils/maintenance/edge_operations.py
    symbols: [_apply_temporal_invalidation, resolve_edge_contradictions, _extract_edge_timestamps]
---
## 一句话职责

给事实边维护两套独立时间轴——现实中「何时为真」（valid_at / invalid_at）与系统中「何时写入/作废」（created_at / expired_at），并在新事实到达时判定矛盾、让旧事实失效。

## 机制是什么

**Graphiti 的双时间模型把「事实的时间」与「认知的时间」彻底分开。** `EntityEdge`（`graphiti_core/edges.py`，1026 行）的字段定义里，`expired_at` 的描述是「datetime of when Graphiti marked the edge as invalidated (transaction time); use invalid_at to find when the fact stopped being true」——**这一句就是双时间的白皮书**：`invalid_at` 是事实在现实中停止成立的时间，`expired_at` 是 Graphiti 在系统里把它标记为失效的时间。

**四个时间字段各有明确语义**（来自字段的 `Field(description=...)` 原文）：

- `valid_at`：「when the fact became true; future-tense plans/promises use the episode reference time rather than the future occurrence date」；
- `invalid_at`：「when the fact stopped being true; soft deadlines are not invalid_at」；
- `reference_time`：「reference timestamp from the episode that produced this edge」；
- `expired_at`：「when Graphiti marked the edge as invalidated (transaction time)」。

**第二个独有面是未来断言归一化。** `normalize_future_temporal_bounds`（`temporal_edge_utils.py`，96 行）用三个正则区分语言现象：`_FUTURE_ASSERTION_RE` 匹配 will/shall/is going to/plans to/intends to/promises to/scheduled to/aims to 等；`_DEADLINE_RE` 匹配 by/before/no later than/deadline/due by/due on；`_ONGOING_STATE_END_RE` 匹配 until/through/expires/ends/stops/ceases/no longer。docstring 给出规则：对 planned/promised/scheduled 的未来事实，`valid_at` 取说话的 reference time 而非未来发生日；「a soft deadline like 'will complete by Friday' is not an invalidation time」。

**第三个独有面是矛盾消解。** `resolve_edge_contradictions` 用区间交叠判定：若两条边的有效区间不重叠（旧边的 invalid_at ≤ 新边的 valid_at，或新边的 invalid_at ≤ 旧边的 valid_at）则互不冲突；若新边的 `valid_at` 早于旧边的 `valid_at`，就把旧边 `invalid_at` 设为新边的 `valid_at` 并写 `expired_at = utc_now()`。

## 怎么实现的

**`apply_extracted_timestamps` 是写入口**：把 LLM 返回的 `valid_at` / `invalid_at` 字符串用 `datetime.fromisoformat(valid_at.replace('Z', '+00:00'))` 解析，经 `ensure_utc` 归一，解析失败只 `logger.debug('Error parsing valid_at: %s')` 而不抛出；随后调用 `normalize_future_temporal_bounds(edge.fact, reference_time, edge.valid_at, edge.invalid_at)` 得到最终区间。

**`normalize_future_temporal_bounds` 的三步逻辑**：先 `ensure_utc` 三个入参；若 `reference_time` 为空或事实不匹配 `_FUTURE_ASSERTION_RE`，原样返回；否则若 `valid_at` 为空或晚于 `reference_time`，就把 `valid_at` 改成 `reference_time`；最后若 `invalid_at` 晚于 `reference_time` 且事实含 `_DEADLINE_RE` 而不含 `_ONGOING_STATE_END_RE`（即「软截止」而非「状态终止」），就把 `invalid_at` 清空。

**`_extract_edge_timestamps` 是一次轻量 LLM 调用**：若边已有 `valid_at` 或 `invalid_at` 就跳过；用 `edge.reference_time or episode.valid_at` 作参考时间；提示词走 `prompt_library.extract_edges.extract_timestamps`，`response_model=EdgeTimestamps`，`model_size=ModelSize.small`；异常只 warning，不中断摄入。

**`_apply_temporal_invalidation` 决定谁作废**：先若 `resolved_edge.invalid_at` 存在而 `expired_at` 不存在，说明这条新边「生来就是历史」，立刻 `expired_at = now`；否则把候选边按 `(c.valid_at is None, ensure_utc(c.valid_at))` 排序，找第一条 `candidate.valid_at > resolved_edge.valid_at` 的「后起事实」，把新边自己的 `valid_at` 截断到该时刻并 `expired_at = now`；最后 `return resolve_edge_contradictions(resolved_edge, invalidation_candidates)`。

**`resolve_edge_contradictions` 的区间比较**（4 个 UTC 转换后）：`edge_invalid_at <= resolved_valid_at` 或 `resolved_invalid_at <= edge_valid_at` 时视为不重叠、continue；`edge_valid_at < resolved_valid_at` 时用新边的 `valid_at` 把旧边的 `invalid_at` 截断，`expired_at = edge.expired_at if ... else utc_now()`，并加入 `invalidated_edges`。函数注释直白：「Every check here compares dates, so the caller must have dated the edge first」——**先定时间、再判矛盾，顺序是硬约束**。

**`EntityEdge` 还带 `episodes: list[str]`**：记录引用该事实的 episode id 列表，让 `get_episodes_by_mentions` 能从边反查证据；`generate_embedding` 只对 `fact.replace('\n', ' ')` 做嵌入，说明向量化的是事实文本而非时间字段。

## 关键取舍

**源码事实：** `graphiti_core/edges.py`（1026 行）`class EntityEdge` 的 `expired_at` 字段描述原文「datetime of when Graphiti marked the edge as invalidated (transaction time); use invalid_at to find when the fact stopped being true」，`invalid_at` 描述含「soft deadlines are not invalid_at」。`graphiti_core/utils/maintenance/temporal_edge_utils.py`（96 行）的 `_FUTURE_ASSERTION_RE` 列出 will/shall/plans to/promised to/scheduled to/aims to 等模式，`_DEADLINE_RE` 列出 by/before/deadline/due by，`_ONGOING_STATE_END_RE` 列出 until/expires/stops/ceases/no longer；`normalize_future_temporal_bounds` 的 docstring 原话「a soft deadline like 'will complete by Friday' is not an invalidation time」。`graphiti_core/utils/maintenance/edge_operations.py`（1237 行）`_apply_temporal_invalidation` 的 docstring「Every check here compares dates, so the caller must have dated the edge first」，且 `expired_at = utc_now()` 用系统时钟。

**架构推论：** 「事务时间与有效时间分离」让系统能回答两个不同问题：「现在还成立吗」（看 invalid_at）与「系统何时知道它失效」（看 expired_at）。

**架构推论：** 「软截止不算失效」避免了把「计划周五完成」误当成「周五后这条事实就假了」——**语言现象要显式建模，不能全交给 LLM 自由发挥**。

**架构推论：** 「先定时间再判矛盾」把不确定性集中在 LLM 抽时间戳一步，后续区间比较完全确定性、可单测。

**架构推论：** 「解析失败只 debug 不抛」说明时间抽取是尽力而为；缺失时间的边仍可入库，但矛盾消解会跳过它——**可用性与一致性的折中**。

**而有一处主核明显更强：系统时间的来源可控性。** PG 有 `transaction_timestamp()`、`statement_timestamp()`、`clock_timestamp()` 与 `pg_settings` 可审计时间语义；Graphiti 直接 `utc_now()` 取机器时钟，没有时间来源的记录，也没有「按某个历史时刻回放状态」的快照隔离。

对 agent 工程最直接的价值有五条。其一，**记忆要有双时间轴**，别把「知道的时刻」和「事实发生的时刻」混成一列。其二，**未来断言的 valid_at 要钉在说话时刻**。其三，**软截止不要当失效时间**。其四，**矛盾判定要用区间比较而非简单覆盖**。其五，**时间抽取失败要降级但不阻断写入**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/edges.py` | `EntityEdge` | 双时间事实边 |
| `graphiti_core/edges.py` | `valid_at` / `invalid_at` | 事实有效/失效时间 |
| `graphiti_core/edges.py` | `expired_at` | 系统标记失效时间 |
| `graphiti_core/edges.py` | `reference_time` | 来源 episode 参考时间 |
| `graphiti_core/utils/maintenance/temporal_edge_utils.py` | `normalize_future_temporal_bounds` | 未来断言归一化 |
| `graphiti_core/utils/maintenance/temporal_edge_utils.py` | `apply_extracted_timestamps` | ISO 字符串解析入口 |
| `graphiti_core/utils/maintenance/temporal_edge_utils.py` | `_FUTURE_ASSERTION_RE` / `_DEADLINE_RE` | 语言模式识别 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `_apply_temporal_invalidation` | 新边失效判定 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `resolve_edge_contradictions` | 区间矛盾消解 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `_extract_edge_timestamps` | LLM 时间戳抽取 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/edges.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/edges.py)
- [Graphiti 源码：graphiti_core/utils/maintenance/temporal_edge_utils.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/maintenance/temporal_edge_utils.py)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)
- [ bitemporal data 模式（Martin Fowler）](https://martinfowler.com/articles/bitemporal.html)

## 与主核 / AI 的关系

Graphiti 的双时间模型与主核的 MVCC/事务时间几乎是一一对应的概念移植，但实现层次完全不同：Graphiti 在领域对象里手工维护，主核在存储引擎里统一维护。

**`valid_at` / `invalid_at` 对应 PG 的业务时间列（如 `valid_from` / `valid_to`），`created_at` / `expired_at` 对应 xmin / xmax。** 两者都允许「同一主键多行、按时间选可见版本」。差别是 PG 的 xmin/xmax 由事务系统原子写入，Graphiti 的 `expired_at = utc_now()` 只是应用层赋值——**主核的时间语义有引擎背书，Graphiti 有调用方自律**。

**`resolve_edge_contradictions` 对应主核写路径上的约束检查与 MVCC 可见性判定。** 都是「新版本来了，旧版本何时不再可见」的判断；PG 有 `pg_locks` 与 `pg_stat_activity.wait_event_type` 能观察并发写冲突，Graphiti 的区间比较是纯函数、无锁，也没有等待视图。

**`normalize_future_temporal_bounds` 在主核里没有直接对应物。** 它更接近「输入语义归一化」——类比 PG 的 `timestamptz` 输入解析与 `AT TIME ZONE`，但 Graphiti 处理的是自然语言里的「will / by Friday」，属于 agent 特有的语义层。

**`_extract_edge_timestamps` 的 `model_size=small` 对应主核的轻量索引查询路径。** 都是「用便宜操作先拿候选信息」，但主核的索引查找有 `EXPLAIN ANALYZE` 可解释，LLM 抽时间戳是个黑盒，只能靠 `logger.warning` 与 `EdgeTimestamps` schema 约束。

**`episodes: list[str]` 对应主核的 WAL 记录引用。** 两者都保留「产生这个状态的原始输入」，但 WAL 有 LSN、检查点、回放机制，Graphiti 的 `episodes` 只是一个 UUID 列表，没有重放能力。

**有一处主核明显更强：时间的一致性与可回放性。** PG 能用 `pg_export_snapshot()` 导出快照、用 PITR 恢复到某个时间点；Graphiti 的 `utc_now()` 来自机器时钟且没有快照概念，无法回答「上周二系统认为哪些事实有效」。

对 agent 工程最直接的价值有五条。其一，**记忆系统的双时间是基础设施，不是可选字段**。其二，**未来断言要归一化到话语时间**。其三，**软截止与硬失效要在语言层区分**。其四，**矛盾判定要做成纯函数便于测试**。其五，**时间抽取失败要能降级，但不能静默污染区间**。
