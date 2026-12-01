---
project: agno
feature: telemetry
title: 遥测与能力画像
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/agent/_telemetry.py
    symbols: [get_telemetry_data, log_agent_telemetry]
  - path: libs/agno/agno/agent/_run.py
    symbols: [log_agent_telemetry]
---
## 一句话职责

在每次运行结束时上报一个「能力位图」，并严格保证遥测失败不改变运行结果。

## 机制是什么

**Agno 的遥测不是「记指标」，而是「记这个 agent 用了哪些能力」。** `agent/_telemetry.py`（79 行）的 `get_telemetry_data` 返回一个 dict，字段分三类：

- 身份类：`agent_id`、`db_type`（`agent.db.__class__.__name__` 或 None）、`model_provider`、`model_name`、`model_id`、`parser_model`、`output_model`；
- 能力位：`has_tools`、`has_memory`（`update_memory_on_run is True or enable_agentic_memory is True or memory_manager is not None`）、`has_learnings`、`has_reasoning`、`has_knowledge`、`has_input_schema`、`has_output_schema`、`has_team`；
- 运行关联：`session_id`、`run_id`（作为上报参数传入）。

**`log_agent_telemetry` 有三道防线。** 第一道 `_init.set_telemetry(agent)` 根据环境变量 `AGNO_TELEMETRY` 覆盖开关（`set_telemetry` 原文：`agent.telemetry = telemetry_env.lower() == "true"`）；第二道 `if not agent.telemetry: return`；第三道把 import 与上报整段包进 try，异常只写 `log_debug(f"Could not create Agent run telemetry event: {e}")`。

**注释直接点明设计意图。** 第 44-45 行原文：「Everything telemetry needs, the import included, stays inside the try: a telemetry failure must never change the outcome of the run.」——**把 import 也放 try 里，是因为 import 也可能失败**。

## 怎么实现的

**上报走一个极薄的 API 层。** `api/agent.py`（14 行）只定义 `create_agent_run` 与 `acreate_agent_run` 两个函数；`log_agent_telemetry` 构造 `AgentRunCreate(session_id=..., run_id=..., data=get_telemetry_data(agent))` 后调用它。异步版 `alog_agent_telemetry` 对应 `acreate_agent_run`。**遥测路径短，失败面小**。

**埋点位置在主循环收尾。** `agent/_run.py` 的 `_run` 在 `cleanup_and_store` 之后、`log_debug("Agent Run End")` 之前调用 `log_agent_telemetry(agent, session_id=agent_session.session_id, run_id=run_response.run_id)`——**先落盘、后上报**，即使上报失败也不影响已持久化的运行结果。

**能力位图是「配置快照」而非「运行时指标」。** `has_tools = agent.tools is not None`、`has_memory` 是三个开关的或——它回答「这个 agent 配置了什么」，而非「这次运行用了多少工具」。**这为产品分析提供低基数、可聚合的维度**。

## 关键取舍

**源码事实：** `agent/_telemetry.py`（79 行）`get_telemetry_data` 第 13 行返回字段含 `has_tools` / `has_memory` / `has_learnings` / `has_reasoning` / `has_knowledge` / `has_input_schema` / `has_output_schema` / `has_team`；`log_agent_telemetry` 第 36 行注释原文「Everything telemetry needs, the import included, stays inside the try: a telemetry failure must never change the outcome of the run」。`agent/_init.py` 第 63 行 `set_telemetry` 用 `getenv("AGNO_TELEMETRY")` 覆盖。`agent/_run.py` 第 674 行在 `cleanup_and_store` 之后调用 `log_agent_telemetry`。

**架构推论：** 「能力位图」低基数、易聚合，适合产品分析；但不提供运行时性能洞察。

**架构推论：** 「import 也进 try」是失败隔离的彻底做法——连依赖缺失都不能影响运行。

**架构推论：** 「先落盘后上报」保证遥测失败不丢运行结果。

**架构推论：** 「环境变量覆盖」让部署方能统一开关遥测，无需改代码。

**而有一处主核明显更强：** 主核有 `pg_stat_activity.wait_event_type` / `EXPLAIN ANALYZE` 这类**运行时可查询**的观测面；Agno 的遥测是一次性上报的能力位图，不能回答「现在正在等什么、这条请求走了哪条路」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/agent/_telemetry.py` | `get_telemetry_data` | 能力位图构建 |
| `libs/agno/agno/agent/_telemetry.py` | `log_agent_telemetry` / `alog_agent_telemetry` | 同步/异步上报 |
| `libs/agno/agno/agent/_init.py` | `set_telemetry` | 环境变量覆盖 |
| `libs/agno/agno/api/agent.py` | `create_agent_run` / `acreate_agent_run` | 极薄 API 层 |
| `libs/agno/agno/agent/_run.py` | `log_agent_telemetry` | 主循环收尾埋点 |

## 参考

- [Agno 源码：agent/_telemetry.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/agent/_telemetry.py)
- [OpenTelemetry 文档](https://opentelemetry.io/docs/)
- [PostgreSQL 监控文档](https://www.postgresql.org/docs/current/monitoring.html)

## 与主核 / AI 的关系

遥测系统在主核 `engine/db/` 的可观测性面前，差距是「**可查询的运行时状态**」。

**能力位图 ≈ 配置快照。** `get_telemetry_data` 报「配置了什么」；主核 `pg_settings.source` 报「配置来自哪里」——**都是配置面的可观测化**，但主核可 SQL 查询。

**一次性上报 ≈ 采样日志。** `log_agent_telemetry` 在 run 结束时发一次事件；主核 `pg_stat_activity` 提供持续可查的活动视图。

**失败隔离 ≈ 观测不能影响事务。** telemetry 的 try 包裹保证不影响运行结果；主核的监控查询也不能破坏事务隔离——**共同的纪律：观测是旁路**。

**而有一处主核明显更强：** 主核有 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、慢查询日志三层可观测性，能回答「现在 / 刚刚 / 历史上」的运行状态；Agno 只有 run 结束时的一次能力位图。

**对 agent 工程的五条启示。** 其一，**遥测要失败隔离**，连 import 都包进 try。其二，**先落盘后上报**，监控失败不丢业务结果。其三，**能力位图低基数易聚合**，适合产品分析。其四，**环境变量可统一开关**，便于部署治理。其五，**补一层运行时可查询视图**（当前在跑什么、卡在哪），只靠结束上报不够。
