---
project: ag2
feature: human-in-the-loop
title: 人类介入协议与工具审批
page_type: feature
schema_version: 2
refs:
  - path: ag2/hitl.py
    symbols: [wrap_hitl, default_hitl_hook, ElicitationPolicy, HumanHook]
  - path: ag2/middleware/builtin/tools/approval.py
    symbols: [ApprovalRequired, approval_required, BYPASS_KEY]
  - path: ag2/events/types.py
    symbols: [HumanInputRequest, ToolApprovalRequest, HumanMessage, ApprovalChoice]
---

<figure class="wiki-viz" data-viz="ag2-c01-human-in-the-loop" data-kind="flow-chart" data-title="AG2 人类介入协议与工具审批：HumanInputRequest、wrap_hitl 与 ApprovalRequired"></figure>

## 一句话职责

把「向人要答案」做成事件协议：`HumanInputRequest` 发到流上，`wrap_hitl` 把用户钩子包装成中间件链，`ApprovalRequired` 用同一套协议实现工具调用审批，并用 `always` 授权把重复确认收敛成一次。

## 机制是什么

**经典 AutoGen 的 `UserProxyAgent` / `human_input_mode` 在本仓不存在。** v1 的人类介入是**事件往返**：智能体发送 `HumanInputRequest`（携带 `content`、`timeout`、`task_id`），等待 `HumanMessage` 作为回答。`ag2/events/types.py` 里 `HumanInputRequest.id` 由 `uuid4()` 生成且 `compare=False`；`timeout` 字段的注释说明它的用途——"It rides on the event so a transport routing the question to a remote human can tell them when it stops being worth answering."**超时是随事件走的，不是锁在本地等待里。**

**`wrap_hitl` 把普通函数变成人类介入执行器。** 它接受 `HumanHook`（同步/异步、返回 `str` 或 `HumanMessage` 都行），用 `build_model(func)` 编译成 `CallModel`，内层 `_call_model` 通过 `call_model.asolve(event, stack=stack, dependency_provider=context.dependency_provider, context=context)` 调用钩子，再用 `HumanMessage.ensure_message(result, parent_id=event.id)` 把结果绑定到请求——**回答与请求通过 `parent_id` 关联**。外层 `make_hook` 把每个中间件的 `on_human_input` 逐层 `partial` 包在 `ask_user` 外面，最终 `wrapper` 做 `reply = await ask_user(event, context)` 再 `await context.send(reply)`。

**`default_hitl_hook` 是「不提供人类介入」的默认实现**：它直接 `raise HumanInputNotProvidedError`——**「没接人」要显式失败，而不是悄悄返回空字符串**。

**审批是同一个协议的专门化。** `ToolApprovalRequest(HumanInputRequest)` 增加 `tool_call_id` 与 `choices`；`ApprovalChoice` 的 docstring 说明："One answer a tool approval offers beyond a plain yes or no." `ApprovalRequired` 是工具中间件：先算 `grant = event.source or event.name`，命中 `context.variables[BYPASS_KEY]` 就直通，否则构造 `ToolApprovalRequest(self._prompt.format(...), tool_call_id=event.id, timeout=self._timeout)` 并 `await context.ask(request)`，按答案分支放行或返回 `ToolResultEvent.from_call(event, result=self._denied_message)`。

### 为什么默认钩子显式抛错

静默的空回答会被模型当成用户的真实意见 —— 必须失败。

### 为什么 HITL 也走流

与事件总线一致 —— 远程与本地共用。

### 为什么授权用 source 粒度

同名不同实现 —— 不能串用权限。

### 为什么把 timeout 放事件上

远端也要知道期限 —— 随事件走。

### 为什么声明与执行分离保持

工具只声明，middleware 挂审批 —— 分离。

### 为什么用事件化人类介入

远程与本地同一套 —— 不绑传输。

### 为什么默认拒绝

没有明确允许就是不允许 —— deny by default。

### 为什么 ask 在 context 上

请求从上下文发出 —— 一次往返。

### 为什么 grant 兼用 source 与 name

有 source 用 source —— 兼容。

### 为什么审批要显式中间件

是否门控需要决定 —— 不是默认。

### 为什么把审批做成同一协议的专门化

复用请求与回答 —— 少一套。

## 怎么实现的

`ApprovalRequired.__call__` 的分支处理值得细读。`user_result = (await context.ask(request)).lower()` 之后：`if self._allow_always and user_result == "always"`，把 `context.variables[BYPASS_KEY] = {**context.variables.get(BYPASS_KEY, {}), grant: True}` 写进上下文变量再放行；`elif user_result in ("y", "yes", "1")` 放行；其余一律视为拒绝并发出 `ToolResultEvent`。**`always` 的授权粒度绑在 `event.source`（工具实现的稳定标识），不是工具名**——docstring 明说："An 'always' answer is granted to the tool implementation handling the call (:attr:`ToolCallEvent.source`), so another tool of the same name is still asked about. A call with no ``source`` is granted by name."**同名不同实现仍然会被问。**

`approval_required` 工厂的 docstring 进一步交代设计取向：`timeout` 默认 `None` 表示「一直等」，因为 "An approval is a question for a person, so a deadline is the caller's decision to make"；到期时回合以 `HumanInputTimeoutError` 结束，被门控的工具不执行。`BYPASS_KEY = "ag:approval_required:always"` 是上下文变量里的键，**授权状态存在 `context.variables` 而不是中间件对象**——`ApprovalRequired` 的 docstring 也明说 "Approval state lives in ``context.variables``, not here"，与 §b01 的「工具被 deepcopy，共享状态必须放 context」是同一条纪律。

`hitl.py` 里 `ElicitationPolicy = Literal["ask", "decline"]` 的注释解释了为什么只有两个值、没有 `"auto"`："a permission request carries an allow option a peer can pick blind, whereas an arbitrary elicitation form has no answer AG2 could invent without fabricating data on the user's behalf. So there is no ``'auto'`` — only ask a human, or decline."**「不能替用户编数据」是这条取舍的底线。**

### 为什么授权状态放 context.variables

工具被 deepcopy —— 共享状态要放显式上下文。

### 为什么用 build_model

钩子也编译成 CallModel —— 统一。

### 为什么用 partial 包中间件

逐层包 —— 责任链。

### 为什么用 ensure_message

保证收到的是 HumanMessage —— 绑定 parent。

### 为什么 lower() 归一

答案大小写不定 —— 归一后比较。

### 为什么用 variables 存授权

上下文变量随上下文销毁 —— 生命周期一致。

### 为什么用一个 dict 存多 grant

{**existing, grant: True} —— 合并。

### 为什么用 from_call

从 ToolCallEvent 生成结果事件 —— 配对。

### 为什么用 variables.get 默认空字典

第一次写 —— 不炸。

### 为什么用 from_call 构造拒绝结果

把调用转成事件 —— 配对。

### 为什么有 deny 默认

不明回答即拒绝 —— 安全。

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

## 先讲个场景

### 场景一：人类介入是事件往返

HumanInputRequest 发到流上，等 HumanMessage 作为回答 —— 一个请求一个回复。

### 场景二：超时随事件走

timeout 字段在事件上 —— 远程人类也知道何时不值得答。

### 场景三：审批用同一套协议

ToolApprovalRequest(HumanInputRequest) 加 tool_call_id 与 choices。

### 场景四：always 按实现授权

grant = event.source or event.name —— 同名不同实现仍会被问。

### 场景五：HumanHook 三种形态

同步、异步、返回 str 或 HumanMessage 都行 —— 一个签名。

### 场景六：hitl.py 只有 65 行

小文件 —— 三个别名加两个函数。

### 场景七：默认钩子不提供人类

default_hitl_hook —— 没接人就失败。

### 场景八：不替用户编数据

ElicitationPolicy 没有 auto —— 只能问或拒绝。

### 场景九：审批也是事件

ToolApprovalRequest 是 HumanInputRequest 的子类 —— 同一协议。

### 场景十：问一个人是调用方决定

approval_required 的 timeout 默认 None —— caller 定期限。

### 场景十一：默认钩子给出明确错误

HumanInputNotProvidedError —— 不是返回空串。

### 场景十二：一个请求一个回答

请求事件带 uuid 的 id —— 每个问答独立。

### 场景十三：审批给一个 always 选项

choices 可带 always —— 一个选项。

## 数据结构长什么样

### HumanInputRequest 的字段

content、timeout、task_id、id（uuid4 生成且 compare=False）。

### ApprovalChoice

One answer a tool approval offers beyond a plain yes or no —— 一个选项。

### ToolApprovalRequest 的两个新字段

tool_call_id 与 choices。

### HumanMessage

回答事件 —— 与请求通过 parent_id 关联。

### ElicitationPolicy

Literal["ask", "decline"] —— 没有 auto。

### BYPASS_KEY

"ag:approval_required:always" —— 授权状态存在 context.variables。

### ApprovalRequired 的字段

prompt、timeout、allow_always、_denied_message —— 中间件属性。

### 为什么 HumanHook 是别名

签名别名 —— 不是类。

### 为什么有 HitlExecution 与 HitlFactory

两个别名 —— 执行与工厂。

### 为什么 HumanInputRequest 继承 BaseEvent

是事件 —— 走流。

### 为什么 compare=False

id 不参与比较 —— 每个请求唯一。

### 为什么 approval 有 prompt

问什么 —— 一段提示。

### 为什么有 _denied_message

拒绝时返回的文本 —— 一个字段。

### 为什么 hitl.py 只有 65 行

薄封装 —— 协议在事件与中间件里。

### 为什么 HumanMessage 是回答

一种事件 —— 回复。

### 为什么 ApprovalChoiceMessage 存在

带选择的回答 —— 子类。

### 为什么有 task_id

关联任务 —— 一个字段。

### 为什么有 tool_call_id

关联工具调用 —— 一个字段。

### 为什么有 choices 列表

多个选项 —— 一个列表。

### 结构小结

HumanInputRequest 三类字段、ToolApprovalRequest 两新增、HumanMessage 回答、BYPASS_KEY 状态键 —— 协议结构。

### 为什么有 prompt 格式化

self._prompt.format(...) —— 问法。

### 为什么有 allow_always

允许多久 —— 一个开关。

### 为什么有 HumanInputTimeoutError

超时异常 —— 一类。

### 为什么有 HumanInputNotProvidedError

没提供钩子 —— 另一类。

### 为什么有 ask 方法

context.ask 发请求 —— 一个入口。

### 为什么 HumanMessage.ensure_message

把 str 也包成 HumanMessage —— 统一。

### 为什么有 ApprovalChoice 类

一个选项 —— 类。

### 为什么有 tool_call_id

知道批的是哪个调用 —— id。

### 为什么 HumanInputRequest 带 task_id

任务关联 —— 可追溯。

### 为什么有 BYPASS_KEY 常量

键名 —— 一个字符串常量。

### 为什么授权按 source

稳定标识 —— 实现粒度。

### 为什么有 HitlFactory 别名

工厂函数 —— 别名。

### 为什么有 promises 一类

吧，先记结构吧。

### 为什么 ElicitationPolicy 只有两个值

问或拒 —— 没有自动。

### 为什么有 timeout 字段类型

可为 None —— 无限等。

### 为什么用 Literal 不用 Enum

简单值 —— Literal。

### 为什么有 HumanInputRequest 的 content

问什么 —— 文本。

### 为什么有 timeout 与 task_id

期限与任务 —— 两个字段。

### 为什么有 ApprovalChoice 的 docstring

一个选项 —— 文档也重要。

### 为什么审批请求带 choices

选项 —— 一个列表。

### 为什么有 ElicitationPolicy 的注释

解释为什么没有 auto —— 有理有据。

### 为什么有 ApprovalChoiceMessage

带选择的回答 —— 子类。

### 为什么有 HumanMessage 的 parent_id

绑到请求 —— 关联。

### 为什么提问事件带 task_id

可以关联到任务 —— 一个字段。

### 为什么有 id 且 compare=False

唯一但不比较 —— 合理。


### 为什么把 timeout 放请求里

远程人类也要知道何时不值得回答 —— 期限随请求。

### 为什么 choices 是列表

审批可能多选项 —— 不止 yes/no。

### 为什么有 HumanInputRequest 与 HumanMessage 两种事件

一问一答 —— 两种类型。

### 为什么 HumanHook 允许返回 str

只回文本也够 —— 宽松。

## 一次操作里数据怎么变

### 一次 ApprovalRequired.__call__

算 grant → 查 BYPASS_KEY → 命中直通；否则构造请求并 await context.ask。

### 一次 用户回答 yes

user_result = (await context.ask(request)).lower() → "y" / "yes" / "1" 放行。

### 一次 用户回答 always

allow_always 为真时写 variables[BYPASS_KEY][grant] = True —— 再放行。

### 一次 其余答案

一律视为拒绝，发 ToolResultEvent.from_call(event, result=self._denied_message)。

### 一次 超时

timeout 默认 None → HumanInputTimeoutError —— 工具不执行。

### 一次 ask_user 包装

每个中间件 on_human_input 逐层 partial 包在 ask_user 外面 —— 串起来。

### 一次 wrap_hitl

build_model(func) → CallModel → 内层调钩子。

### 一次 asolve 调用

call_model.asolve(event, stack, dependency_provider, context) —— 五个参数。

### 一次 ensure_message

HumanMessage.ensure_message(result, parent_id=event.id) —— 绑请求。

### 一次 make_hook

把中间件 on_human_input 逐层 partial —— 包在外面。

### 一次 wrapper

reply = await ask_user(event, context) 再 context.send(reply)。

### 一次 默认钩子

default_hitl_hook 直接 raise —— 不接就失败。

### 一次 context.ask

发请求事件并 await —— 等回答。

### 一次 拒绝分支

from_call(event, result=self._denied_message) —— 发 ToolResultEvent。

### 一次 放行分支

直接继续让工具执行 —— 不产生结果事件。

### 一次 一次 always 写入

variables[BYPASS_KEY] 合并 {**existing, grant: True} —— 写入。

### 一次 一次 HumanInputNotProvidedError

默认钩子抛 —— 没接人。

### 一次 一次 timeout 触发

HumanInputTimeoutError —— 工具不执行。

### 一次 一次请求事件

HumanInputRequest 带 content 与 timeout —— 发。

### 一次 一次回答事件

HumanMessage 回来 —— 用 parent 对上。

### 一次 一次工具被门控

ApprovalRequired 拦在工具前 —— 中间件。

### 一次 一次 bypass 命中

variables 里已有 True —— 直接放行。

### 一次 一次 allow_always 为假

即使回答 always 也不写 bypass —— 只放行。

### 一次 一次 context.send(reply)

把回答发回流 —— 结束。

### 一次 一次审批请求

ToolApprovalRequest(self._prompt.format(...), tool_call_id=event.id, timeout=self._timeout)。

### 一次 一次 ask 的回答

返回字符串 —— lower 后判断。

### 一次 一次拒绝事件

ToolResultEvent.from_call —— 发结果。

### 一次 一次 tool 被批准

工具继续执行 —— 不拦。

### 一次 一次 grant 计算

event.source or event.name —— 有 source 用它。

### 一次 一次 always 写入后

下一次同 grant 直接放行 —— 记着。

### 一次 一次 answer 是空串

不在 y/yes/1 → 视为拒绝。

### 一次 一次待答者超时

HumanInputTimeoutError —— 工具不执行。

### 一次 一次被拒绝

发 ToolResultEvent —— 拒。

### 一次 一次完整链路

请求 → 钩子 → 回答 → 绑定 → send。

### 一次 一次 context.variables 的读

BYPASS_KEY 检查 —— 直通。

### 一次 一次 approval prompt

format 出提示 —— 给用户看。

### 一次 一次 tool 调用的 source

event.source 决定 grant —— 优先。

### 一次 一次 name 回退

无 source 时用 name —— 兼容。

### 一次 一次 vars 更新

把 grant 写进 BYPASS_KEY 的 dict —— 合并。

### 一次 一次 ask 返回

HumanMessage —— 来自钩子。

### 一次 一次 wrapper 发出

context.send(reply) —— 把回答发出去。

### 一次 一次审批记录

授权写进 variables —— 记着。

### 一次 一次回答被 lower

大小写归一 —— 比较。

### 一次 一次拒绝后

工具没执行 —— 没副作用。

## 边界与常见误解

- 不是所有回答都放行：只有 y/yes/1 与 allow_always 的 always。
- 不是授权存在中间件上：状态在 context.variables 里。
- 不是同名工具共享授权：按 event.source 授权，同名不同实现仍会被问。
- 不是默认钩子会返回空串：直接 HumanInputNotProvidedError。

- 不是 all 回答都按 yes：只有 y/yes/1 与 always 放行。
- 不是授权按名字：按 source 授权。
- 不是授权状态在中间件对象上：在 context.variables。
- 不是超时有默认值：默认 None，等 indefinitely。

- 不是 HITL 只用于审批：也可用于任意 elicit 请求。
- 不是 always 一经授权永久有效：只在 context.variables 里，随上下文销毁。
- 不是 tool source 一定存在：没有 source 就按 name。

- 不是没有 auto 就不能自动：可以显式 decline。

- 不是审批是独立的系统：它用同一套请求/回答事件。
- 不是 always 可被别调用借用：只对 grant 生效。
- 不是超时能自动 approve：超时是错误。

- 不是没钩子也能跑：显式报错。

- 不是审批回答只有 yes/no：可以有 choices。
- 不是审批中间件自己存状态：在上下文变量。
- 不是 approval 会重试：一次问答。

- 不是 HumanHook 只能是函数：也可以是对象的方法。

- 不是每个工具都要审批：由中间件决定。
- 不是审批中间件能单独工作：要先有 HITL 钩子。
- 不是回答能是任意字符串：只有白名单答案放行。

- 不是不做审批就拒绝：没中间件就不问。
