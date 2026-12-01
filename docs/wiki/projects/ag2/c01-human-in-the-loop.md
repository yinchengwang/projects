---
project: ag2
feature: human-in-the-loop
title: 人类介入协议与工具审批
page_type: feature
schema_version: 1
refs:
  - path: ag2/hitl.py
    symbols: [wrap_hitl, default_hitl_hook, ElicitationPolicy, HumanHook]
  - path: ag2/middleware/builtin/tools/approval.py
    symbols: [ApprovalRequired, approval_required, BYPASS_KEY]
  - path: ag2/events/types.py
    symbols: [HumanInputRequest, ToolApprovalRequest, HumanMessage, ApprovalChoice]
---
## 一句话职责

把「向人要答案」做成事件协议：`HumanInputRequest` 发到流上，`wrap_hitl` 把用户钩子包装成中间件链，`ApprovalRequired` 用同一套协议实现工具调用审批，并用 `always` 授权把重复确认收敛成一次。

## 机制是什么

**经典 AutoGen 的 `UserProxyAgent` / `human_input_mode` 在本仓不存在。** v1 的人类介入是**事件往返**：智能体发送 `HumanInputRequest`（携带 `content`、`timeout`、`task_id`），等待 `HumanMessage` 作为回答。`ag2/events/types.py` 里 `HumanInputRequest.id` 由 `uuid4()` 生成且 `compare=False`；`timeout` 字段的注释说明它的用途——"It rides on the event so a transport routing the question to a remote human can tell them when it stops being worth answering."**超时是随事件走的，不是锁在本地等待里。**

**`wrap_hitl` 把普通函数变成人类介入执行器。** 它接受 `HumanHook`（同步/异步、返回 `str` 或 `HumanMessage` 都行），用 `build_model(func)` 编译成 `CallModel`，内层 `_call_model` 通过 `call_model.asolve(event, stack=stack, dependency_provider=context.dependency_provider, context=context)` 调用钩子，再用 `HumanMessage.ensure_message(result, parent_id=event.id)` 把结果绑定到请求——**回答与请求通过 `parent_id` 关联**。外层 `make_hook` 把每个中间件的 `on_human_input` 逐层 `partial` 包在 `ask_user` 外面，最终 `wrapper` 做 `reply = await ask_user(event, context)` 再 `await context.send(reply)`。

**`default_hitl_hook` 是「不提供人类介入」的默认实现**：它直接 `raise HumanInputNotProvidedError`——**「没接人」要显式失败，而不是悄悄返回空字符串**。

**审批是同一个协议的专门化。** `ToolApprovalRequest(HumanInputRequest)` 增加 `tool_call_id` 与 `choices`；`ApprovalChoice` 的 docstring 说明："One answer a tool approval offers beyond a plain yes or no." `ApprovalRequired` 是工具中间件：先算 `grant = event.source or event.name`，命中 `context.variables[BYPASS_KEY]` 就直通，否则构造 `ToolApprovalRequest(self._prompt.format(...), tool_call_id=event.id, timeout=self._timeout)` 并 `await context.ask(request)`，按答案分支放行或返回 `ToolResultEvent.from_call(event, result=self._denied_message)`。

## 怎么实现的

`ApprovalRequired.__call__` 的分支处理值得细读。`user_result = (await context.ask(request)).lower()` 之后：`if self._allow_always and user_result == "always"`，把 `context.variables[BYPASS_KEY] = {**context.variables.get(BYPASS_KEY, {}), grant: True}` 写进上下文变量再放行；`elif user_result in ("y", "yes", "1")` 放行；其余一律视为拒绝并发出 `ToolResultEvent`。**`always` 的授权粒度绑在 `event.source`（工具实现的稳定标识），不是工具名**——docstring 明说："An 'always' answer is granted to the tool implementation handling the call (:attr:`ToolCallEvent.source`), so another tool of the same name is still asked about. A call with no ``source`` is granted by name."**同名不同实现仍然会被问。**

`approval_required` 工厂的 docstring 进一步交代设计取向：`timeout` 默认 `None` 表示「一直等」，因为 "An approval is a question for a person, so a deadline is the caller's decision to make"；到期时回合以 `HumanInputTimeoutError` 结束，被门控的工具不执行。`BYPASS_KEY = "ag:approval_required:always"` 是上下文变量里的键，**授权状态存在 `context.variables` 而不是中间件对象**——`ApprovalRequired` 的 docstring 也明说 "Approval state lives in ``context.variables``, not here"，与 §b01 的「工具被 deepcopy，共享状态必须放 context」是同一条纪律。

`hitl.py` 里 `ElicitationPolicy = Literal["ask", "decline"]` 的注释解释了为什么只有两个值、没有 `"auto"`："a permission request carries an allow option a peer can pick blind, whereas an arbitrary elicitation form has no answer AG2 could invent without fabricating data on the user's behalf. So there is no ``'auto'`` — only ask a human, or decline."**「不能替用户编数据」是这条取舍的底线。**

## 关键取舍

**源码事实：** `ag2/hitl.py`（65 行）定义 `HumanHook` / `HitlExecution` / `HitlFactory` 三个别名、`ElicitationPolicy`（注释 "only ask a human, or decline"）、`wrap_hitl`（`build_model(func)` + `call_model.asolve(...)` + `HumanMessage.ensure_message(result, parent_id=event.id)` + 中间件逐层 `partial(middleware.on_human_input, ask_user)`）、`default_hitl_hook`（`raise HumanInputNotProvidedError`）；`ag2/middleware/builtin/tools/approval.py` 定义 `BYPASS_KEY = "ag:approval_required:always"`、`class ApprovalRequired`（docstring "Approval state lives in ``context.variables``, not here."、"An 'always' answer is granted to the tool implementation…so another tool of the same name is still asked about"）、`approval_required`（docstring "An approval is a question for a person, so a deadline is the caller's decision to make"）；`ag2/events/types.py` 定义 `class HumanInputRequest(BaseEvent)`、`class ApprovalChoice`、`class ToolApprovalRequest(HumanInputRequest)`、`class HumanMessage(BaseEvent)`、`class ApprovalChoiceMessage(HumanMessage)`。

**架构推论：** 「请求/回答是事件，超时随事件走」让远程人类介入与本地同步等待共用一套协议，代价是每次问答多一轮事件。

**架构推论：** 「默认钩子显式抛错」比返回空值安全——静默的空回答会被模型当成用户的真实意见。

**架构推论：** 「授权粒度绑实现而非名字」避免了同名工具互相借用权限，是权限模型里少见的正确细粒度。

**而有一处主核明显更强：**「权限与授权状态要可查询、可撤销」。PG 有 `pg_roles`、`pg_settings.source` 与 `GRANT`/`REVOKE`，ag2 的 `always` 授权只活在 `context.variables` 里，随上下文销毁而消失，也没有「当前有哪些 always 授权」的查询面。

对 agent 工程的四条启示：其一，人类介入做成请求/回答事件，超时随请求走。其二，默认实现要显式失败，别静默返回空。其三，审批授权绑实现标识而非工具名。其四，授权状态放显式上下文，不放对象。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ag2/hitl.py` | `wrap_hitl` | 把人类钩子包装成执行器 |
| `ag2/hitl.py` | `default_hitl_hook` | 未提供时显式抛错 |
| `ag2/hitl.py` | `HumanHook` | 钩子签名别名 |
| `ag2/hitl.py` | `ElicitationPolicy` | ask / decline 两值策略 |
| `ag2/events/types.py` | `HumanInputRequest` | 人类输入请求事件 |
| `ag2/events/types.py` | `ToolApprovalRequest` | 工具审批请求 |
| `ag2/events/types.py` | `HumanMessage` / `ApprovalChoice` | 回答与选项 |
| `ag2/middleware/builtin/tools/approval.py` | `ApprovalRequired` | 工具审批中间件 |
| `ag2/middleware/builtin/tools/approval.py` | `approval_required` | 中间件工厂 |
| `ag2/middleware/builtin/tools/approval.py` | `BYPASS_KEY` | always 授权键 |

## 参考

- [AG2 源码：ag2/hitl.py](https://github.com/ag2ai/ag2/blob/main/ag2/hitl.py)
- [AG2 源码：approval.py](https://github.com/ag2ai/ag2/blob/main/ag2/middleware/builtin/tools/approval.py)
- [OWASP：Agentic AI 的权限与人机协同](https://genai.owasp.org/)
- [PostgreSQL GRANT 文档](https://www.postgresql.org/docs/current/sql-grant.html)

## 与主核 / AI 的关系

ag2 的人类介入协议与主核（多模态数据库内核）在「**谁有权批准、批准范围多大、批准记录在哪**」这个问题上同构。

**其一，请求事件对应权限申请。** `HumanInputRequest` 携带 `content` / `timeout` / `task_id` 发到流上等回答，与主核的权限申请同构——**关键操作要有人明确同意**。但 PG 的授权是持久 catalog 行，ag2 的授权是上下文变量。

**其二，`always` 授权对应 `GRANT` 的作用域。** `BYPASS_KEY` 按 `event.source` 记录 always 授权，与 `GRANT EXECUTE ON FUNCTION` 的授予同构——**授权要有明确对象**。差别在于 PG 可 `REVOKE`、可用 `\dp` 查询，ag2 的授权随上下文销毁。

**其三，默认显式抛错对应 `deny by default`。** `default_hitl_hook` 直接 `HumanInputNotProvidedError`，与主核默认拒绝的权限模型同构——**没有明确允许就是不允许**。

**其四，超时随请求走对应 `statement_timeout`。** `HumanInputRequest.timeout` 让远程人类知道什么时候不值得回答，与主核 `statement_timeout` 随语句生效同构——**期限是请求的属性，不是等待者的私事**。

**而有一处主核明显更强：「授权状态可查询、可撤销、可审计」。** PG 有 `pg_roles`、`pg_authid`、`GRANT`/`REVOKE` 与审计日志；ag2 的 `always` 授权只活一个上下文的生命周期，既不能枚举也不能撤销——**谁能做什么、授权到哪一步、谁批的，必须能回答**。

对 agent 工程的四条启示：其一，人类介入做成请求/回答事件，超时随请求走。其二，默认实现显式失败。其三，审批授权绑实现标识而非工具名。其四，授权状态要可枚举、可撤销。
