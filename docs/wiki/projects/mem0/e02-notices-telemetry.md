---
project: mem0
feature: notices-telemetry
title: 用量提示与遥测护栏
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/notices.py
    symbols: [display_first_run_notice, detect_scale_threshold_from_top_k, _evaluate_notice_flags]
  - path: mem0/memory/telemetry.py
    symbols: [capture_event, AnonymousTelemetry, _sampling_before_send]
  - path: mem0/memory/main.py
    symbols: [_SENSITIVE_FIELDS_EXACT, _is_sensitive_field]
---
## 一句话职责

在不打扰用户的前提下，按配额采样展示首用提示、规模阈值提示与慢查询提示；同时把操作事件脱敏后异步上报，且对热点事件做采样。

## 机制是什么

**`notices.py` 有 1668 行，是主类之外最大的辅助模块。** 它管理五类提示：first-run、temporal（平台专属功能提示）、decay（过期特性）、scale-threshold（记忆规模）、performance-slow-query。`main.py` 在 add/search/get 等路径末尾按优先级调用：temporal → scale → performance → first-run，**一次操作最多显示一条提示**。

**配额机制是「按用户 + 按提示类型」的频控**：`_evaluate_notice_flags(user_id)` 从远端或内置配置取 flag，`_claim_first_run_notice`、`_record_*_opportunity`、`_*_at_capacity` 等函数成对出现——**先判断容量、再记录机会**，避免重复刷屏。源码顶层还提供 `StaticFlagResult` 类作为无网络时的静态兜底。

**慢查询阈值是硬编码常量**：`PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS = 2.0`（127 行）。`search()` 用 `time.perf_counter()` 计时，超 2 秒才提示。

**遥测侧是「生命周期事件全量、热点事件采样」**：`_LIFECYCLE_EVENTS = {"mem0.init","mem0.reset","mem0._create_procedural_memory","mem0.notice_displayed","$identify"}`；`_sampling_before_send` 对非生命周期事件按 `MEM0_TELEMETRY_SAMPLE_RATE` 丢弃，并给存活事件打 `sample_rate` 属性以便服务端按 1/rate 外推。

## 怎么实现的

**脱敏是显式白名单 + 拒绝列表**（`main.py` 93–132 行）：

- `_RUNTIME_FIELDS = {"http_auth","auth","connection_class","ssl_context"}` 是最高优先级允许集（不可序列化的连接对象，不是密钥）；
- `_SENSITIVE_FIELDS_EXACT` 列出 `api_key`/`password`/`token`/`credentials`/`service_account_json` 等 20+ 精确字段名；
- `_SENSITIVE_SUFFIXES = ("_password","_secret","_token","_credential","_credentials")` 兜底模式匹配。

`_is_sensitive_field`（254 行起）按「运行字段白名单 → 精确拒绝 → 后缀拒绝」三层判断。`process_telemetry_filters`（`memory/utils.py` 235 行）对 filters 的 key/value 做同样处理，`capture_event` 只拿到 `keys` 与 `encoded_ids`——**ID 也被编码，不明文上报**。

**telemetry 的采样率解析永不抛异常**（`telemetry.py` 35–53 行）：`_parse_sample_rate` 对非数字、越界值都回退默认值，注释「Never raises」。这是**遥测不能影响主流程**的直接体现。

**提示与遥测交叉**：提示展示本身会上报 `mem0.notice_displayed` 事件，而该事件在生命周期白名单里——**提示是否展示可被观测，但不会被采样丢失**。

## 关键取舍

**源码事实：** `mem0/memory/notices.py`（1668 行）127 行 `PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS = 2.0`；34 行 `StaticFlagResult` 提供静态 flag 兜底；90 行 `_evaluate_notice_flags` 与 938 行 `_claim_first_run_notice`、1371 行 `_performance_slow_query_at_capacity` 等成对频控函数。`mem0/memory/telemetry.py` 43–49 行 `_LIFECYCLE_EVENTS` 白名单，58–73 行 `_sampling_before_send` 按 `MEM0_TELEMETRY_SAMPLE_RATE` 丢弃热点事件并打 `sample_rate`；35–53 行 `_parse_sample_rate` 注释「Never raises」。`mem0/memory/main.py` 96–132 行定义 `_RUNTIME_FIELDS` / `_SENSITIVE_FIELDS_EXACT` / `_SENSITIVE_SUFFIXES`，254 行 `_is_sensitive_field` 三层判断。`main.py` 1525–1535 行按 temporal → scale → performance → first-run 优先级展示提示。

**架构推论：** 「提示按配额采样」让引导信息不打扰重度用户，**频控状态本身要持久化才能跨进程生效**。

**架构推论：** 「生命周期事件全量 + 热点采样」保证关键漏斗不丢，**统计意义与成本之间取得平衡**。

**架构推论：** 「脱敏用白名单优先于拒绝列表」避免运行时对象被误当密钥——**精确规则与兜底规则要分层**。

**架构推论：** 「遥测解析永不抛」把可观测性放在不影响业务的位置——**副作用代码必须有最严格的失败隔离**。

**而有一处主核明显更强：** 主核有 `pg_stat_activity.wait_event_type` 与 `EXPLAIN ANALYZE` 这样的运行时可观测视图，等待事件、执行路径都是可查询的系统表；mem0 只有「超 2 秒提示一下」的粗粒度信号，**没有等待事件分类、没有历史性能趋势**——生产可观测性差距明显。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/notices.py` | `_evaluate_notice_flags` | 提示配额与静态兜底（90 行） |
| `mem0/memory/notices.py` | `PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS` | 2 秒慢查询阈值（127 行） |
| `mem0/memory/telemetry.py` | `_sampling_before_send` | 热点事件采样（58 行） |
| `mem0/memory/main.py` | `_is_sensitive_field` | 三层脱敏（254 行） |

## 参考

- [Mem0 源码：mem0/memory/telemetry.py](https://github.com/mem0ai/mem0/blob/main/mem0/memory/telemetry.py)
- [PostHog 采样文档](https://posthog.com/docs/data/sampling)
- [PostgreSQL 统计视图文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

提示与遥测在主核里有更成熟的对应物：系统视图与统计收集器。

**其一，慢查询提示 vs `EXPLAIN ANALYZE`。** 2 秒阈值只是「有没有慢」的二值信号；主核的执行统计给出真实耗时与行数——**可观测性要从告警升级到度量**。

**其二，事件采样 vs `pg_stat_statements`。** 主核按语句归一化统计；mem0 按事件名采样——**都要在成本与统计意义间平衡**。

**其三，脱敏 vs 权限。** 主核用角色与视图控制可见性；mem0 在客户端做字段脱敏——**敏感数据的边界最好在服务端再确认一次**。

**其四，配置来源。** `MEM0_TELEMETRY_SAMPLE_RATE` 对应主核 `pg_settings.source`——**运行时参数要能回答「谁设的」**。

**其五，生命周期事件白名单。** 对应主核关键系统表的持久日志——**关键事件不能被采样丢失**。

**而有一处主核明显更强：** 主核 `pg_stat_activity.wait_event_type` 把等待原因分类（IO/Lock/LWLock...），mem0 只知道「这次超过 2 秒」，**不知道是 LLM 慢、向量库慢还是 entity embed 慢**——agent 记忆系统的性能瓶颈定位需要分段计时。

对 agent 工程的五条启示。其一，**提示要按配额采样**。其二，**关键事件全量、热点事件采样**。其三，**脱敏白名单优先于拒绝列表**。其四，**可观测性代码永不抛异常影响主流程**。其五，**性能计时要分段**：LLM、embed、向量库、实体分别统计才能定位瓶颈。
