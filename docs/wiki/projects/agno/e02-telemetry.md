---
project: agno
feature: telemetry
title: 遥测与能力画像
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/agent/_telemetry.py
    symbols: [get_telemetry_data, log_agent_telemetry]
  - path: libs/agno/agno/agent/_run.py
    symbols: [log_agent_telemetry]
---

<figure class="wiki-viz" data-viz="agno-e02-telemetry" data-kind="flow-chart" data-title="Agno 遥测与能力画像：能力位图、三道防线与收尾埋点"></figure>

## 一句话职责

在每次运行结束时上报一个「能力位图」，并严格保证遥测失败不改变运行结果。

## 机制是什么

**Agno 的遥测不是「记指标」，而是「记这个 agent 用了哪些能力」。** `agent/_telemetry.py`（79 行）的 `get_telemetry_data` 返回一个 dict，字段分三类：

- 身份类：`agent_id`、`db_type`（`agent.db.__class__.__name__` 或 None）、`model_provider`、`model_name`、`model_id`、`parser_model`、`output_model`；
- 能力位：`has_tools`、`has_memory`（`update_memory_on_run is True or enable_agentic_memory is True or memory_manager is not None`）、`has_learnings`、`has_reasoning`、`has_knowledge`、`has_input_schema`、`has_output_schema`、`has_team`；
- 运行关联：`session_id`、`run_id`（作为上报参数传入）。

**`log_agent_telemetry` 有三道防线。** 第一道 `_init.set_telemetry(agent)` 根据环境变量 `AGNO_TELEMETRY` 覆盖开关（`set_telemetry` 原文：`agent.telemetry = telemetry_env.lower() == "true"`）；第二道 `if not agent.telemetry: return`；第三道把 import 与上报整段包进 try，异常只写 `log_debug(f"Could not create Agent run telemetry event: {e}")`。

**注释直接点明设计意图。** 第 44-45 行原文：「Everything telemetry needs, the import included, stays inside the try: a telemetry failure must never change the outcome of the run.」——**把 import 也放 try 里，是因为 import 也可能失败**。

### 为什么把 import 也放 try

import 也可能失败 —— 依赖缺失不能影响运行。

### 为什么叫能力位图

八个布尔 —— 回答配置了什么。

### 为什么遥测失败不改结果

观测是旁路 —— 不能反噬业务。

### 为什么用能力位而不是计数

低基数易聚合 —— 适合产品分析。

### 为什么遥测必须旁路

观测不能改变业务 —— 旁路。

### 为什么遥测只有两个函数

构建与上报 —— 两件事各一个。

### 为什么遥测要提前收尾

主循环结束前上报 —— 与清理同步。

### 为什么遥测放在收尾

运行结束才有完整能力位图 —— 收尾。

### 为什么遥测只有一个 dict

结构简单 —— 方便聚合。

### 为什么遥测字段不用枚举

都是简单值 —— 不必枚举。

### 为什么遥测审计不需要额外权限

只读配置 —— 不涉及数据。


### 为什么遥测能当产品分析素材

能力位图统计「多少 agent 用了工具」—— 低基数聚合，回答产品问题。

### 为什么环境变量比配置项更合适

部署方统一治理 —— 不必改代码。


### 为什么遥测只有一次机会

上报失败就放弃 —— 不重试，免得给运行加延迟。


### 为什么不把遥测与运行结果绑定

结果由 cleanup_and_store 决定 —— 遥测不能参与。


### 为什么遥测没有超时控制

它短，失败静默 —— 无需超时。

## 怎么实现的

**上报走一个极薄的 API 层。** `api/agent.py`（14 行）只定义 `create_agent_run` 与 `acreate_agent_run` 两个函数；`log_agent_telemetry` 构造 `AgentRunCreate(session_id=..., run_id=..., data=get_telemetry_data(agent))` 后调用它。异步版 `alog_agent_telemetry` 对应 `acreate_agent_run`。**遥测路径短，失败面小**。

**埋点位置在主循环收尾。** `agent/_run.py` 的 `_run` 在 `cleanup_and_store` 之后、`log_debug("Agent Run End")` 之前调用 `log_agent_telemetry(agent, session_id=agent_session.session_id, run_id=run_response.run_id)`——**先落盘、后上报**，即使上报失败也不影响已持久化的运行结果。

**能力位图是「配置快照」而非「运行时指标」。** `has_tools = agent.tools is not None`、`has_memory` 是三个开关的或——它回答「这个 agent 配置了什么」，而非「这次运行用了多少工具」。**这为产品分析提供低基数、可聚合的维度**。

### 为什么先落盘后上报

上报失败不丢运行结果 —— 顺序有讲究。

### 为什么用 try 整段包住

import 也可能出错 —— 连它一起包。

### 为什么 log_debug 而不是 raise

失败静默 —— 只留痕迹。

### 为什么用 getenv 读环境变量

部署方统一开关 —— 不改代码。

### 为什么 API 层只有两个函数

遥测路径短 —— 失败面小。

### 为什么用 try 而不用 except Exception 分支

一段包住 —— 最少的代码。

### 为什么用 log_debug

调试时才需要 —— 低噪音。

### 为什么用 try 包住 import

依赖缺失也是失败源 —— 要吞。

### 为什么 API 只有 14 行

调用面窄 —— 易审查。

### 为什么用 log_debug 而不是 log_info

调试级 —— 别刷屏。

### 为什么用两行 import 分别 try

import 失败也要吞 —— 整段包。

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

## 先讲个场景

### 场景一：遥测不是记指标

get_telemetry_data 返回一个能力位图 —— 这个 agent 用了哪些能力。

### 场景二：身份类字段

agent_id、db_type、model_provider、model_name、model_id、parser_model、output_model —— 报的是配置。

### 场景三：能力位八个

has_tools、has_memory、has_learnings、has_reasoning、has_knowledge、has_input_schema、has_output_schema、has_team。

### 场景四：上报失败不影响结果

连 import 都包进 try —— 注释说 a telemetry failure must never change the outcome of the run。

### 场景五：三道防线

set_telemetry 覆盖开关 → if not agent.telemetry: return → try 包住 import 与上报。

### 场景六：埋点在主循环收尾

_run 在 cleanup_and_store 之后调用 log_agent_telemetry —— 先落盘后上报。

### 场景七：遥测是一次上报

运行结束时上报一次 —— 不是持续采样。

### 场景八：两道 import

import 在 try 里 —— 依赖缺失也不炸。

### 场景九：遥测在收尾而非开头

结束后才报 —— 不占运行时间。

### 场景十：身份与能力分开

身份类字段报「谁」，能力位报「会什么」。

### 场景十一：身份类七个字段

agent_id、db_type、model_provider、model_name、model_id、parser_model、output_model —— 报「谁」。

### 场景十二：能力位八个

has_tools 到 has_team —— 报「会什么」。

### 场景十三：为什么能力位不高

八个布尔 —— 低基数，聚合快。

### 场景十四：上报的内容是配置不是结果

不看 messages、不看工具调用 —— 只看配置。

## 数据结构长什么样

### get_telemetry_data 的三类字段

身份类、能力位、运行关联（session_id、run_id）。

### has_memory 的三个来源

update_memory_on_run is True or enable_agentic_memory is True or memory_manager is not None —— 三者或。

### has_tools

agent.tools is not None —— 布尔。

### AgentRunCreate

上报载荷：session_id、run_id、data —— 三个参数。

### db_type

agent.db.__class__.__name__ 或 None —— 数据库类型。

### 能力位图不是运行时指标

回答「这个 agent 配置了什么」，而非「这次运行用了多少工具」。

### 为什么 _telemetry.py 只有 79 行

get_telemetry_data 与 log_agent_telemetry 两个函数 —— 短。

### 为什么上报参数带 session_id 与 run_id

要关联到会话与运行 —— 两个 id。

### 为什么有 parser_model 与 output_model

两个可选模型 —— 也报。

### 为什么有 has_learnings

学习能力 —— 一个能力位。

### 为什么有 has_team

团队协作 —— 一个能力位。

### 为什么有 has_input_schema 与 has_output_schema

输入、输出 schema 各一位 —— 两个能力位。

### 为什么用 dict 而不是类

上报载荷就是 dict —— 直接给 API。

### 为什么 db_type 可以是 None

没有 db 的 agent —— None。

### 为什么 model_provider 与 model_name 分开

提供方与模型名 —— 两个字段。

### 为什么还有 model_id

模型的 id —— 第三个字段。

### 为什么 has_input_schema 单独一位

输入 schema 与输出 schema 分开 —— 两位。

### 为什么只有 79 行就够

只构造 dict 与两个函数 —— 不复杂。

### 为什么 has_reasoning 有

推理能力 —— 一位。

### 为什么 has_knowledge 有

知识能力 —— 一位。

### 为什么 has_learnings 与 has_memory 分开

学习与记忆是两件事 —— 两位。

### 为什么 has_team

团队 —— 一位。

### 为什么字段都是布尔

能力有无 —— 布尔最简。

### 为什么有 agent_id

上报要知道是哪个 agent —— 身份。

### 为什么有 model_id

模型 id —— 与 name 区分。

### 结构小结

三类字段（身份、能力位、运行关联）构成遥测 dict，AgentRunCreate 是它的包裹，API 层只有两个函数。

### 为什么字段都是可选

有些字段可能没有值 —— 需要 None 处理。

### 为什么有 parser_model

可选解析模型 —— 也报。

### 为什么有 output_model

可选输出模型 —— 也报。

### 为什么按运行关联

session_id 与 run_id 一起报 —— 能对上。

### 为什么字段分三类

身份、能力、关联 —— 三个维度。

### 为什么用 dict 做序列化

dict 直接 JSON —— 上报方便。

### 为什么需要 run_id

上报要能对应具体一次运行 —— id。

### 为什么需要 session_id

会话关联 —— 也是 id。

### 为什么 telemetry 是属性

agent 的属性 —— 每个 agent 独立。

### 为什么 has_reasoning 与 has_tools 分开

推理与工具是两种能力 —— 两位。

### 为什么字段名都以 has_ 开头

都是布尔能力位 —— 前缀统一。

### 为什么有 model_id 与 model_name 两个

标识与名字 —— 分开。

### 为什么 db_type 是类名

数据库类型直接取类名 —— 不用枚举。

### 为什么遥测载荷是扁平 dict

聚合方便 —— 不用嵌套。

### 结构收尾

身份、能力位、运行关联三类字段加一个 AgentRunCreate 包裹 —— 数据结构全部。

### 为什么不是一次性类

dict 足够 —— 不要类。

## 一次操作里数据怎么变

### 一次 log_agent_telemetry

set_telemetry 覆盖开关 → 检查 agent.telemetry → try 里 import 与上报 → 异常只 log_debug。

### 一次 环境变量覆盖

AGNO_TELEMETRY 决定 agent.telemetry —— agent.telemetry = telemetry_env.lower() == "true"。

### 一次 上报

构造 AgentRunCreate 后调 create_agent_run —— 一次调用。

### 一次 异步上报

alog_agent_telemetry 对 acreate_agent_run —— 另一条。

### 一次 主循环收尾

cleanup_and_store 之后调用 log_agent_telemetry —— 先落盘、后上报。

### 一次 开关被覆盖

AGNO_TELEMETRY 环境变量 —— 部署方统一。

### 一次 开关关了

if not agent.telemetry: return —— 什么都不做。

### 一次 上报成功

create_agent_run 返回 —— 继续。

### 一次 上报失败

log_debug —— 不抛。

### 一次 import 失败

也是 try 里 —— 一样被吞。

### 一次 清理之后

cleanup_and_store 写了结果 —— 再上报。

### 一次 数据被构造

get_telemetry_data(agent) —— 返回 dict。

### 一次 载荷被包起来

AgentRunCreate(session_id, run_id, data) —— 三个参数。

### 一次 调用上报接口

create_agent_run —— 同步。

### 一次 异步路径

acreate_agent_run —— await。

### 一次 主循环结束前

log_debug(Agent Run End) 之前 —— 收尾。

### 一次 环境变量为 true

agent.telemetry 被设为 True —— 继续上报。

### 一次 遥测被关

不构造 dict —— 直接 return。

### 一次 遥测开着

构造 dict → 包载荷 → 调用。

### 一次 构造异常

异常被 catch —— 只 log_debug。

### 一次 落盘成功

cleanup_and_store 写完 —— 再上报。

### 一次 运行失败

failure 也走收尾 —— 照常上报。

### 一次 异步版本

alog_agent_telemetry —— 对应异步主循环。

### 一次 想关掉遥测

设 AGNO_TELEMETRY=false —— 跳过。

### 一次 遥测开着但 API 挂了

log_debug 记录 —— 继续。

### 一次 正文在 clean 之后

上报发生在持久化后 —— 有序。

### 一次 遥测与运行失败的关系

运行失败也照常上报 —— 失败也要画像。

### 一次 dict 的构造

get_telemetry_data(agent) 一次调用 —— 返回。

### 一次 访问 agent.db 的类型

agent.db.__class__.__name__ —— 或 None。

### 一次 构造时读开关

_init.set_telemetry 在初始化时 —— 一次。

### 一次 读环境变量

os.getenv 读 AGNO_TELEMETRY —— 然后设属性。

### 一次 布尔转换

.lower() == true —— 大小写不敏感。

### 一次 提前返回

agent.telemetry 为假 —— return。

### 一次 create_agent_run 调用

同步上报 —— 一次。

### 一次 acreate_agent_run 调用

异步上报 —— await。

### 一次 开关读取顺序

set_telemetry 在 _init 里 —— 初始化时设。

### 一次 数据被传参

session_id 与 run_id 由调用方给 —— 上报。

### 一次 一次上报没带其他信息

只有三个参数 —— 极简。

### 一次 异步与同步分走

异步版用 acreate_agent_run —— 分路。

### 一次 上报完就结束

不等待结果 —— 尽力而为。

### 一次 上报的输出被忽略

返回值不使用 —— 不阻塞。

### 一次 判定的 and 条件

has_memory 三项或 —— 任一真。

### 一次 遥测的判断与运行无关

只读配置 —— 不影响结果。

## 边界与常见误解

- 不是遥测挂了会失败：异常只写 log_debug，运行结果已持久化。
- 不是所有运行都上报：agent.telemetry 为假直接 return。
- 不是遥测是运行时指标：它是配置快照的能力位图。
- 不是 import 在 try 外面：import 也在 try 里。

- 不是遥测挂了运行会失败：失败只记 debug。
- 不是遥测一定开：环境变量可以覆盖。
- 不是遥测记的是运行时指标：是配置快照。
- 不是上报在上传前：先落盘再上报。

- 不是遥测会上报消息内容：它报的是能力位图。
- 不是遥测会同步阻塞：只是构造与一次调用。
- 不是 AGNO_TELEMETRY 大小写敏感：lower() 后比较。

- 不是每个 agent 都有 telemetry 属性：要看设置是否初始化。

- 不是遥测要求模型返回任何东西：只是上报一个 dict。
- 不是遥测需要网络才能运行：失败静默。
- 不是遥测有重试：一次尝试。

- 不是遥测会报运行结果的内容：它报能力位图。
- 不是遥测依赖运行成功：失败也报。
- 不是遥测不可关：环境变量可以关。

- 不是遥测每次都发网络请求：开关打开才发。
