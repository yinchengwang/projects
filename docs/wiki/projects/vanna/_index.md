---
project: vanna
page_type: overview
display_name: Vanna
repo: https://github.com/vanna-ai/vanna
license: MIT
language: Python
stars: 23781
stars_as_of: 2026-11-29
refs:
  - path: src/vanna/core/agent/agent.py
    symbols: [Agent, send_message]
  - path: src/vanna/core/registry.py
    symbols: [ToolRegistry, execute]
  - path: src/vanna/legacy/base/base.py
    symbols: [VannaBase, ask, train]
---
## 一句话职责

Text-to-SQL RAG 框架：v2 用 `Agent` + 工具注册表 + 能力接口把「自然语言到 SQL」重构为 agent 工具循环，legacy 保留经典的向量检索 RAG 流水线。

## 机制是什么

vanna 当前版本（2.0.2）同时存在两套机制，这是理解代码的关键。

**v2（`core/` + `agents/` + `capabilities/` + `tools/`）** 以 `Agent` 为中心：`send_message` 从用户解析、工作流短路、LLM 请求构建走到 `while tool_iterations < max_tool_iterations` 的工具循环；工具经 `ToolRegistry` 做组权限交集校验与 Pydantic 参数校验，再由 `transform_args` 提供行级安全钩子；SQL 执行、向量记忆、文件系统都抽象成可注入的能力接口（`SqlRunner` / `AgentMemory` / `FileSystem`），`RunSqlTool` 与 `VisualizeDataTool` 通过「落盘 CSV + 文件名回喂」串成流水线；`DefaultSystemPromptBuilder` 按工具清单动态注入「先搜后存」记忆工作流指令，`DefaultLlmContextEnhancer` 把召回的文本记忆追加到系统提示词。

**legacy（`legacy/base/base.py`）** 是经典的 `VannaBase(ABC)`：`ask` / `train` 编排 `get_similar_question_sql` / `get_related_ddl` / `get_related_documentation` 三类向量检索，`get_sql_prompt` 用 `str_to_approx_token_count`（4 字符/token）在 `max_tokens=14000` 预算内拼装提示词，`extract_sql` 用五段正则从 LLM 文本里抽 SQL，`is_sql_valid` 默认只放行 SELECT，`generate_followup_questions` 生成「一问题对一 SQL」的可点击后续问题。

三个独有机制面：**其一是七个扩展点**（lifecycle hooks / LLM middlewares / error recovery / context enrichers / LLM context enhancer / conversation filters / observability），让配额、缓存、重试不侵入主流程；**其二是记忆学习闭环**（`save_question_tool_args` / `search_saved_correct_tool_uses` 成对，Chroma 后端把复杂对象 JSON 序列化进 metadata、用 `max(0, 1 - distance)` 换算相似度）；**其三是工具安全铁门**（权限在 `get_schemas` 与 `execute` 两处校验，审计默认脱敏）。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A Agent 编排与扩展（2 篇）**、**B 工具与能力抽象（2 篇）**、**C 记忆与提示词（2 篇）**、**D 执行与可视化（2 篇）**、**E Legacy RAG 源流（2 篇）**。

**A 组讲「主循环」。** Agent 主循环那一篇讲 `send_message` 的两道短路（starter UI 与 `WorkflowResult.should_skip_llm`）、工具循环里「assistant(tool_calls) 必须先于 tool 消息」的协议顺序、`max_tool_iterations=10` 超限时的诚实警告。七个扩展点那一篇讲 `LifecycleHook` 的 ABC + NoOp 默认方法、`LlmMiddleware` 的请求/响应改写、`ErrorRecoveryStrategy` 默认 FAIL 的安全哲学，以及每个钩子的观测 span。

**B 组讲「抽象」。** 工具注册表那一篇讲 `_LocalToolWrapper` 的元数据包装、`bool(user_groups & tool_groups)` 的交集授权、`transform_args` 作为 RLS 钩子、审计四连与参数脱敏。能力接口那一篇讲 `SqlRunner` / `AgentMemory` / `Tool` 三层最小接口、依赖注入、Chroma 同步客户端用 `run_in_executor` 包装，以及「接口没声明事务与一致性语义」的缺口。

**C 组讲「记忆与提示词」。** Agent 记忆那一篇讲三个工具构成的闭环、只存成功模式、Chroma 的 JSON 序列化边界与 `success=True` 过滤、DemoAgentMemory 的 Jaccard/difflib 降级。提示词增强那一篇讲按 `has_search` / `has_save` / `has_text_memory` 三个布尔量拼 MEMORY SYSTEM 段、记忆搜索失败只 warning 降级、「raw result 不重复输出」的通道纪律。

**D 组讲「执行与呈现」。** SQL 执行那一篇讲 SELECT / 非 SELECT 分流、大结果落盘 + 文件名回喂的上下文外置、`SqliteRunner` 的影响行数契约歧义、缺失 SQL 白名单的安全缺口。可视化那一篇讲 `PlotlyChartGenerator` 的七条启发式选图规则、四类可行动错误、`ComponentManager` 的六操作增量协议与「有协议未接线」的现状。

**E 组讲「源流」。** Legacy RAG 那一篇讲三类上下文检索、`ask` 成功自动回灌训练样本、token 预算先到先得、`intermediate_sql` 两阶段逃生舱。安全与后续问题那一篇讲五段正则抽 SQL、`is_sql_valid` 默认只读但不强制、follow-up 的「一问题一 SQL」约束、`_sanitize_plotly_code` 剥离 `fig.show()` 副作用。

**盘点范围**：codeload tarball 375 文件（无 .git 目录，版本锚定 `pyproject.toml` 的 2.0.2），`src/vanna/` 283 个 Python 文件、约 3.60 万行；全仓 301 个 Python 文件、约 4.31 万行。*`examples/` / `tests/` / `frontends/` 不单独建页。*

## 关键取舍

**vanna 最重要的取舍是「agent 化而非纯 RAG」。** v2 把「生成 SQL」交给 LLM 在工具循环里自主决策，`SqlRunner` 只是一个工具；legacy 则是固定五步流水线。前者灵活但把正确性更多交给模型，后者可预期但僵化。

**第二个取舍是「能力接口极薄」。** `SqlRunner` 只有一个方法、`Tool` 只有四个，替换后端成本极低；代价是接口不承诺事务、隔离级别、失败语义。

**第三个取舍是「学习闭环靠提示词驱动」。** 「先搜后存」是写进系统提示词的 MUST 指令，模型可以遵守也可以跳过——灵活但非强制。

**第四个取舍是「大对象外置」。** run_sql 把 DataFrame 写 CSV、只把文件名与预览回喂 LLM，避免上下文爆炸；这是「上下文是稀缺资源」的正确工程取舍。

**与主核（多模态数据库内核 `engine/db/`）的关系**：两者在「短路与快速路径」「执行计划可观测」「协议顺序」「有界资源」「配置来源可查」五个问题上同构，但成熟度差距明显。**主核有 `EXPLAIN ANALYZE`、`pg_settings.source`、`pg_stat_activity.wait_event_type`、`pg_locks`、`VACUUM FULL` 与 WAL 的顺序保证，vanna 的观测多是外部 span、状态视图缺失**——「执行路径与系统状态要能查询」是主核值得坚持的方向。

**与 AI 工程的关系**：vanna 的十个机制对 agent 系统直接有用。其一，**确定性逻辑要在 LLM 之前短路**。其二，**权限在清单与执行两处校验**。其三，**RLS 落在参数改写层**。其四，**学习闭环显式化为工具**。其五，**提示词随能力清单生成**。其六，**大结果外置到文件**。其七，**错误分类要可行动**。其八，**只存成功模式**。其九，**安全边界下沉到执行层**。其十，**检索与执行过程要可解释**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/core/agent/agent.py` | `Agent` / `send_message` | v2 消息主循环 |
| `src/vanna/core/registry.py` | `ToolRegistry` | 工具注册与安全校验 |
| `src/vanna/capabilities/agent_memory/base.py` | `AgentMemory` | 记忆能力接口 |
| `src/vanna/tools/run_sql.py` | `RunSqlTool` | SQL 执行工具 |
| `src/vanna/tools/visualize_data.py` | `VisualizeDataTool` | 可视化工具 |
| `src/vanna/core/system_prompt/default.py` | `DefaultSystemPromptBuilder` | 动态提示词 |
| `src/vanna/legacy/base/base.py` | `VannaBase` / `ask` / `train` | legacy RAG 流水线 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Vanna 官方文档](https://vanna.ai/docs/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [PostgreSQL 文档](https://www.postgresql.org/docs/current/)

## 与主核 / AI 的关系

vanna 的 v2 架构与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构但成熟度不同的答案。

**其一，短路与快速路径。** `WorkflowResult.should_skip_llm` 让命令与 starter UI 不进 LLM，对应 PG 的 SPI 分派与计划缓存命中——**确定性工作不该走昂贵路径**。

**其二，执行计划可观测。** `while tool_iterations < max_tool_iterations` 的循环只有外部 span，对应 PG 的 `EXPLAIN ANALYZE` 能显示逐算子行数与耗时——**执行路径应可查询**。

**其三，协议顺序。** 「tool messages must follow assistant messages with tool_calls」对应 WAL 的顺序写入与 LSN——**正确性依赖顺序而非内容**。

**其四，有界资源。** `max_tool_iterations` 与 `max_tokens=14000` 对应 `statement_timeout` / `work_mem`——**资源约束触发时要显式告警**。

**其五，配置来源。** `AuditConfig` 的多个开关只记日志不记来源，对应 PG 的 `pg_settings.source`——**开关要能回答「谁开的、为什么」**。

**但有一处成熟度差距值得警惕：vanna 的系统状态大多只存在于运行时或外部观测系统里。** 主核有 `pg_locks` / `pg_stat_activity.wait_event_type` / TOAST / VACUUM FULL / WAL 把状态做成内核可查询对象；vanna 的组件状态、记忆淘汰、工具改写历史都没有服务端视图——**「系统现在处于什么状态、为什么这样」必须能回答**。

**对 AI 工程，vanna 的机制直接可用。** 其一，**确定性逻辑先短路**。其二，**权限在清单与执行两处校验**。其三，**RLS 落在参数层**。其四，**学习闭环显式化为工具**。其五，**提示词随能力生成**。其六，**大结果外置**。其七，**错误分类可行动**。其八，**只存成功模式**。其九，**安全边界下沉**。其十，**检索与执行可解释**。
