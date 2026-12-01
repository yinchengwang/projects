---
project: vanna
feature: tool-registry
title: 工具注册表与安全校验
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/core/registry.py
    symbols: [ToolRegistry, register_local_tool, transform_args, _validate_tool_permissions]
  - path: src/vanna/core/tool/models.py
    symbols: [ToolCall, ToolContext, ToolResult, ToolRejection]
---
## 一句话职责

作为 LLM 工具调用的唯一入口，先把住组权限与参数校验两道门，再在真正执行前给调用方一次按用户上下文改写参数（如行级安全）的机会。

## 机制是什么

`ToolRegistry` 是 v2 的「能力铁门」。它内部只有一个 `self._tools: Dict[str, Tool[Any]]`，注册时 `register_local_tool(tool, access_groups)` 做两件事：重名直接 `raise ValueError(f"Tool '{tool.name}' already registered")`；若 `access_groups` 非空，就把工具包进 `_LocalToolWrapper`——这个包装器只覆盖 `name` / `description` / `access_groups` / `get_args_schema` / `execute` 五个成员，其中 `access_groups` 返回注入的组列表，等于在工具外部加了一层权限元数据而不改工具本身。空组列表则直接原样注册，注释明确「accessible to all users」。

`Tool` 抽象基类（core/tool/base.py）要求 `name` / `description` / `get_args_schema` / `execute`，`access_groups` 默认返回空列表。`get_schema()` 把 Pydantic 参数模型转成 `model_json_schema()`，连同名称、描述、访问组一起产出 `ToolSchema`——这是送给 LLM 的工具协议。

`ToolContext` 携带 `user` / `conversation_id` / `request_id` / `agent_memory` / `metadata` / `observability_provider`，是工具执行时的全部上下文；`ToolResult` 则区分 `result_for_llm`（回给模型）与 `ui_component`（渲染给用户）。`ToolRejection` 是专门为 `transform_args` 准备的拒绝类型，docstring 写明「Used by transform_args to reject tool execution when arguments cannot be appropriately transformed for the user's context」。

## 怎么实现的

`execute(tool_call, context)` 是一条六段式流水线：

1. `get_tool(tool_call.name)`，找不到返回 `success=False` 且 error 与 result_for_llm 都是「Tool 'X' not found」；
2. `_validate_tool_permissions(tool, context.user)`：取 `tool.access_groups`，空则放行，否则 `bool(set(user.group_memberships) & set(tool_access_groups))`——**交集非空即授权**；拒绝时若 `audit_config.log_tool_access_checks` 为真，会调 `audit_logger.log_tool_access_check(access_granted=False, reason=msg)`；
3. Pydantic 校验：`args_model = tool.get_args_schema()`，`validated_args = args_model.model_validate(tool_call.arguments)`，异常包装成「Invalid arguments: ...」；
4. `transform_args(tool, validated_args, user, context)`：基类默认 `return args  # Default: no transformation (NoOp)`，docstring 列出子类可做的四件事——应用行级安全（RLS）到 SQL、按权限过滤选项、校验必填参数、脱敏敏感字段；返回 `ToolRejection` 就以 `reason` 直接拒绝；
5. 审计四连：成功访问检查 `log_tool_access_check`、调用 `log_tool_invocation`（带 `sanitize_parameters=self.audit_config.sanitize_tool_parameters`）、执行前后计时（`time.perf_counter()`，把 `execution_time_ms` 写进 `result.metadata`）、执行后 `log_tool_result`；
6. `await tool.execute(context, final_args)` 若抛异常，统一转成 `success=False` / error「Execution failed: ...」。

`get_schemas(user)` 则对每个工具跑 `_validate_tool_permissions`，只给用户可见的工具生成 schema——**权限过滤发生在工具清单构建阶段，而非仅执行阶段**，避免 LLM 看到无权使用的工具。

## 关键取舍

**源码事实：** `src/vanna/core/registry.py`（278 行）`ToolRegistry.register_local_tool` 对重名抛 `ValueError`；`_validate_tool_permissions` 用 `bool(user_groups & tool_groups)` 做交集，`transform_args` 默认实现是 `return args  # Default: no transformation (NoOp)` 且 docstring 明列「Applying row-level security (RLS) to SQL queries」「Redacting sensitive fields」。`execute` 中审计受 `audit_config.log_tool_access_checks` / `log_tool_invocations` / `log_tool_results` 三个开关控制，调用审计还传 `sanitize_parameters=self.audit_config.sanitize_tool_parameters`；权限拒绝文案是「Insufficient group access for tool 'X'」。`src/vanna/core/tool/models.py`（84 行）`ToolContext` 把 `agent_memory` 设为必填字段，`ToolResult` 明确区分 `result_for_llm` 与 `ui_component`，`ToolRejection.reason` 用于拒绝原因。

**架构推论：** 「清单阶段 + 执行阶段双重权限校验」是纵深防御：LLM 只看到有权工具，即使它伪造工具名也会被 execute 再拦一次。

**架构推论：** 「`transform_args` 是 RLS 的正确位置」——把行级安全放在参数层而非 SQL 层，意味着任何工具（不只 SQL）都能统一做用户上下文改写；代价是默认 NoOp，不配置就等于没有 RLS。

**架构推论：** 「参数脱敏开关默认开」体现了安全默认值：`sanitize_tool_parameters=True`，审计日志不会明文记密码 token。

**而有一处主核明显更强：「权限判定要可解释、可查询」。** 主核（多模态数据库内核 `engine/db/`）对应 PG 的 `pg_locks` / `pg_policies`——**谁能访问什么、为什么能访问，是系统里的可查询关系**。vanna 的 `ToolRegistry` 只做布尔交集，拒绝原因只有一句固定文案，没有「用户属于哪个组、工具要求哪个组」的结构化审计视图（虽然 `log_tool_access_check` 记了 required_groups，但调用方拿不到可查询接口）。

对 agent 工程最直接的价值有五条。其一，**权限在清单与执行两处都校验**。其二，**包装器叠加元数据**避免污染工具实现。其三，**RLS 放在参数改写层**而非 SQL 层。其四，**拒绝要结构化**（`ToolRejection.reason`）。其五，**审计默认脱敏**且权限决策要可解释——参考主核把授权关系做成可查询状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/core/registry.py` | `ToolRegistry` | 工具注册与执行单一入口 |
| `src/vanna/core/registry.py` | `register_local_tool` | 重名拒绝 + 权限包装器 |
| `src/vanna/core/registry.py` | `_validate_tool_permissions` | 组交集授权 |
| `src/vanna/core/registry.py` | `transform_args` | 按用户上下文改写参数（RLS 钩子） |
| `src/vanna/core/tool/models.py` | `ToolCall` / `ToolContext` / `ToolResult` | 调用、上下文、结果的数据契约 |
| `src/vanna/core/tool/models.py` | `ToolRejection` | 参数改写阶段的结构化拒绝 |
| `src/vanna/core/tool/base.py` | `Tool` / `get_schema` | 工具抽象与 LLM schema 生成 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [PostgreSQL 行级安全文档](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)

## 与主核 / AI 的关系

工具注册表与主核（多模态数据库内核 `engine/db/`）在「**外部请求进入前，如何把「谁能做什么」变成强制检查**」这个问题上同构，但主核把权限关系做成了可查询的系统状态。

**其一，组交集授权与 PG 的角色成员关系对照。** `_validate_tool_permissions` 的 `bool(user_groups & tool_groups)` 对应 PG 的 `pg_has_role` / `has_table_privilege`——**授权是集合成员判定**；区别在于 PG 的角色关系存系统表、可查询可审计，vanna 的组关系只在 User 对象里。

**其二，清单阶段过滤与 `search_path` 对照。** `get_schemas(user)` 只返回用户有权看到的工具，像 PG 按 `search_path` 与权限过滤可见对象——**不可见即不可调用，先收敛攻击面**。

**其三，`transform_args` 与 RLS 策略对照。** docstring 明说可做「Applying row-level security (RLS) to SQL queries」，对应 PG 的 `CREATE POLICY ... USING (...)`：**策略在执行前注入约束**，而非依赖调用方自觉。但 vanna 默认 NoOp，等于没有策略。

**其四，审计开关与 `pg_locks` / `pg_stat_activity` 对照。** 访问检查、调用、结果三段审计对应主核把锁等待与会话状态做成视图——**安全事件要能事后复盘**。

**其五，参数脱敏与 TOAST / 敏感列对照。** `sanitize_tool_parameters=True` 避免日志泄露，对应主核对敏感数据的存储策略；主核还能通过列级权限限制读取，vanna 只能在日志层脱敏。

对 agent 工程最直接的价值有五条。其一，**双重权限校验**防伪造工具名。其二，**包装器加元数据**不改工具本体。其三，**RLS 落在参数层**让所有工具统一受益。其四，**结构化拒绝原因**便于回喂 LLM 自我纠正。其五，**授权与审计要可查询**，参考主核把「谁属于哪个组、为何被拒」做成系统状态。
