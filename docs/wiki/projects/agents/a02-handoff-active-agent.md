---
project: agents
feature: handoff-active-agent
title: handoff 交接与 active_agent 切换
page_type: feature
schema_version: 2
refs:
  - path: swarm/swarm/core.py
    symbols: [run, run_and_stream, handle_function_result, handle_tool_calls]
  - path: swarm/swarm/types.py
    symbols: [Agent, Response, Result]
  - path: swarm/tests/test_core.py
    symbols: [test_handoff, test_tool_call]
  - path: swarm/examples/basic/agent_handoff.py
    symbols: [english_agent, spanish_agent, transfer_to_spanish_agent]
  - path: swarm/examples/triage_agent/agents.py
    symbols: [triage_agent, transfer_to_sales, transfer_to_refunds, transfer_back_to_triage]
  - path: swarm/swarm/repl/repl.py
    symbols: [run_demo_loop]
---

# handoff 交接与 active_agent 切换

## 先讲个场景

你要做一个只讲英文的客服入口，但用户第一句就是西班牙语。正确做法是：入口先接住，认出语种，然后把整段对话交给一个只会西语的同事，由后者接着说。用户不应该感觉到"换人了"这件事被中断过——他只看到回答换了一种语言，前面的寒暄还在上下文里。

最直觉的写法是给主循环加一个分支：模型这次返回的东西如果是个"转接指令"，就查一张注册表，找到目标角色，把当前角色变量换掉。注册表要在启动时登记，转接指令要有个类型，主循环要认得这个类型。于是"交接"变成了框架的一个功能，而框架一有功能，就得有配置、有校验、有"注册了但没用上"的死条目。

swarm 的做法短得多：一个函数 `return` 了另一个 `Agent` 实例，就完成了交接。没有注册表、没有指令类型、没有 `handoff()` 声明。识别这件事的地方只有一个——`handle_function_result` 里那个 `match` 的第二个分支；执行这件事的地方也只有一个——`run` 循环末尾那两行 `if partial_response.agent: active_agent = partial_response.agent`。

这个选择的代价与收益都很具体。收益是交接的触发条件由普通 Python 控制流决定：可以查库再决定交给谁、可以在交接前写审计日志、可以从列表里按索引挑一个。代价是**交接图不可静态分析**，而且交接的"证据"只剩历史消息里的 `sender` 字符串与那条伪造的工具结果文本。

本页就讲这条链：一个函数返回 `Agent` 之后，`Result.agent` 怎么被填上、`partial_response.agent` 怎么被覆盖、`active_agent` 在哪一行被换掉、`Response.agent` 怎么把它交回调用方，以及 `context_variables` 在这中间到底传不传。a01 页讲的是 `Agent` 这个原语本身有哪六个字段；本页只讲"换角色"这一件事在这六个字段之外还牵动了什么。

## 一句话职责

交接是**函数返回值的一种形状**：`handle_function_result` 认出返回值是 `Agent`（或带 `agent` 字段的 `Result`），就把它放进 `Result.agent`；`handle_tool_calls` 把它拷进 `partial_response.agent`（多个交接时后者覆盖前者）；`run` 在每轮末尾用 `if partial_response.agent` 把它写进 `active_agent`；下一轮循环的第一件事就是拿这个新变量去 `get_chat_completion`——**换角色不需要重建任何对象，因为要换的全部内容就是"下一轮读哪个 `Agent` 的字段"**。

## 机制是什么

### 它解决什么

三个具体的麻烦，每一个都在真实的多角色系统里出现过：

1. **交接不该是一个新类型**。如果 `Agent` 是类，交接就得有 `Handoff` 类、有目标字段、有触发条件字段（"模型说到退货时转"），三者都是容易写错又不好测的配置。swarm 只规定"返回值里可以出现 `Agent`"，于是交接的表达力等于 Python 的表达力，而交接的测试就等于一个纯函数测试——`tests/test_core.py` 里的 `test_handoff` 之所以能写成十几行，就是因为交接没有独立的运行时设施。
2. **切换要发生在循环边界，而不是模型内部**。模型只能"请求调用某个函数"，它不知道函数会返回什么，更不知道返回的东西会把当前角色换掉。这个信息差是有意的：**换角色的决定权在执行侧，不在生成侧**。副作用是模型会看到一条 `{"assistant": "目标角色名"}` 的工具结果，它据此调整措辞——从模型视角看，这不是"我被替换了"，而是"我调用的工具告诉我该找谁"。
3. **历史不能被交接抹掉**。用户在入口角色那里说的第一句话、入口角色追问的一句，都必须还留在 `history` 里。swarm 的做法是：`history` 是 `run` 的局部变量，交接只改 `active_agent` 一个变量，`messages` 一个字都不动；而 system 消息本来就不在 `history` 里，它是每轮临时拼在最前面的。于是"提示词换了、对话没断"是这套结构自然的结果，不需要额外写代码去保护历史。

### 它不解决什么

四条明确边界：

- **不做交接图**。没有任何地方记录"谁交给谁过"。`Response` 里只有最后一个 `active_agent`，中间经过谁要靠 `sender` 序列和工具消息去猜。想要转移图，得自己在交接函数里打点。
- **不做交接前的确认**。函数一被调用就交接了，没有"是否确认转接"这一步。要确认只能在函数体里自己做，而那意味着函数可能返回 `None` 或一句话而不返回 `Agent`——此时这一轮不算交接。
- **不做并发隔离**。`context_variables` 是 `run` 的局部变量，同一个 `run` 里的所有角色共享它。交接时它原样带过去，没有"只把一部分上下文交给新角色"的能力。
- **不做权限**。任何被放进 `functions` 的函数都可以返回任意 `Agent`。`agents` 仓里那套 `permissionFor` 逐类裁定（读、写、URL、自定义工具）在 swarm 里不存在；这里能拦住交接的只有"这个函数有没有被下发给模型"这一层，而那是 `functions` 列表决定的，不是运行时策略决定的。

### 上下游是谁

- **上游**是那个普通函数：它 `return spanish_agent`，或者 `return Result(value="Done", agent=sales_agent, context_variables={...})`。它不知道框架会怎么用它。
- **下游**是 `get_chat_completion`：下一轮它拿到的是新的 `active_agent`，于是重新读 `instructions`、重新翻译 `functions`、重新拼 system 消息。它不关心这个 `Agent` 是初始传进来的还是交接换上的。
- **邻居**是 `Response` 与 `Result` 两个包装层，以及 `run_demo_loop` 里那两行 `messages.extend(response.messages)` 与 `agent = response.agent`——后者是"交接在会话层面真正生效"的那一步，少了它，框架内部的 `active_agent` 换得再对，下一次调用又从旧角色开始。

<figure class="wiki-viz" data-viz="handoff-step-machine" data-kind="step-machine" data-title="一次 handoff 从工具返回到 active_agent 改写的六步推进"></figure>

## 数据结构长什么样

### 交接链上的四个容器，各自只有一个槽

交接这条路径上没有链表、没有事件队列，全靠四个"单槽"结构逐级搬运。把它们并排列出来，才能看清每一级丢掉了什么信息：

| 层 | 结构 | 承载交接的字段 | 槽数 | 后一个覆盖前一个？ |
|---|---|---|---|---|
| 函数返回 | 裸 `Agent` 或 `Result` | `Result.agent`（裸 `Agent` 会被包成 `Result`） | 1 | 不涉及，一次调用一个 |
| 单次调用 | `Result` | `agent: Optional[Agent]` | 1 | 不涉及 |
| 一轮内归并 | `partial_response` | `agent: Optional[Agent]` | 1 | 是，后写覆盖先写 |
| 跨轮 | `run` 的局部变量 | `active_agent` | 1 | 是，每轮末尾覆盖 |
| 出参 | `Response` | `agent: Optional[Agent]` | 1 | 不涉及，就是最后那个 |

四个槽都只有一个位置，这是"只有最后一次交接生效"这条 README 声明的结构性原因——不是代码里写了"取最后一个"，而是根本没有地方存第二个。

### `Result` 与 `Response` 的字段顺序几乎一样

```python
class Response(BaseModel):
    messages: List = []
    agent: Optional[Agent] = None
    context_variables: dict = {}

class Result(BaseModel):
    value: str = ""
    agent: Optional[Agent] = None
    context_variables: dict = {}
```

两个模型的 `agent` 与 `context_variables` 声明完全一致（类型、默认值、顺序），差别只在第一个字段：`Response` 装一整轮新增的 `messages` 列表，`Result` 装单个函数的 `value` 字符串。这个对称是刻意的——`Result` 归并成 `Response` 时，两个字段是**直接搬**（`context_variables.update(...)` 与 `agent` 赋值），只有 `messages` 需要"把 `value` 包成一条 `role: tool` 的消息"这一步转换。

`agent: Optional[Agent] = None` 这个默认值在交接语义里承担了两件事：一是"这次调用没有交接"的表示，二是 `if result.agent:` 这个判据能在不写 `is not None` 的情况下工作。但要记住 `Agent()` 本身是**恒真**的（pydantic `BaseModel` 没有定义 `__bool__`，也没有 `__len__`，所以任何实例都是真值），所以这个判据拦下的永远只有 `None`，不会是"某个看起来空的 Agent"。

### `Agent.name` 是这条链上唯一的可追溯标识

`run` 里写 `message.sender = active_agent.name`，`handle_function_result` 里写 `json.dumps({"assistant": agent.name})`，两处都只取 `name` 一个字段。后果值得单独一段：

- **`Agent` 的默认 `name` 是字符串 `"Agent"`**。两个都用 `Agent()` 构造出来的角色，在历史消息里完全无法区分，它们的 `sender` 都是 `"Agent"`，交接时那条工具结果也都是 `{"assistant": "Agent"}`。
- **`Agent` 不可哈希**。它是 pydantic 模型，`__eq__` 按字段值比较且没有 `__hash__`，所以既不能放进 `set`，也不能当 `dict` 的键。想在外部维护"角色到统计数据的映射"，只能用 `name` 当键——于是又回到"同名角色无法区分"。
- **`__eq__` 是值相等，不是同一对象**。两个字段全同的 `Agent` 实例 `==` 为真。`tests/test_core.py` 的 `test_handoff` 断言的正是 `response.agent == agent2`，这条断言即使框架交回的是另一个字段相同的实例也会通过。要断言"确实是那一个"，得用 `is`。

<figure class="wiki-viz" data-viz="handoff-state-diff" data-kind="state-diff" data-title="交接前后 system 提示、chat history 与 sender 标记的差异"></figure>

## 怎么实现的

### 第一步：交接的触发面只有一处——返回值分派

整条链的入口是 `handle_function_result`，它是 `handle_tool_calls` 里对每次函数调用结果做的唯一一次归一化：

```python
def handle_function_result(self, result, debug) -> Result:
    match result:
        case Result() as result:
            return result
        case Agent() as agent:
            return Result(
                value=json.dumps({"assistant": agent.name}),
                agent=agent,
            )
        case _:
            try:
                return Result(value=str(result))
            except Exception as e:
                ...
                raise TypeError(error_message)
```

它的契约可以用一句话说清：**吃任意 Python 对象，吐一个 `Result`**。吐出来之后，调用方只认三个字段，不再关心原本是什么类型。这个"归一化点只有一个"的性质，是交接能与普通工具共用一个通道的原因——框架不需要知道"这个函数是不是交接函数"，它只知道"返回值里有没有 `agent`"。

归一化之后，`handle_tool_calls` 里那三行就变成了完全类型无关的搬运：

```python
partial_response.context_variables.update(result.context_variables)
if result.agent:
    partial_response.agent = result.agent
```

注意 `messages.append(...)` 里写的是 `result.value`，也就是说**裸 `Agent` 分支编造的那条 JSON 文本，和普通工具返回的字符串，走的是同一条通道、进的是同一个字段**。这是整页最容易被读漏的一处：交接在数据层面不是"特殊事件"，它只是一条内容长得像 JSON 的工具消息。

### 第二步：`match` 三分支的判据是 `isinstance`，不是字段探测

`case Result() as result` 与 `case Agent() as agent` 都是类模式，编译后等价于 `isinstance` 判断。三个直接推论：

- **子类会走父类的分支**。写 `class MyResult(Result)` 再返回它，进的是第一支，`agent` 字段原样带出；第一支是 `return result`，不做任何字段补齐，所以子类上多出来的字段不会丢。
- **顺序对这两个分支其实无所谓**，因为 `Agent` 与 `Result` 都是 pydantic 模型、没有继承关系，一个对象不可能同时是两者的实例。写成 `match` 而不是 `if/elif`，收益是可读性——三种返回值的形状在源码里一眼可见。
- **判据只看类型，不看内容**。一个 `Result()` 空实例也会走第一支，得到一个 `value` 为 `""` 的结果；`if result.agent` 随后为假，于是这次调用既没交接也没有文本，历史里会多一条内容为空的工具消息。模型读到空结果，通常的反应是重新表述或道歉。

### 第三步：`case Agent()` 分支为什么要编造一条 JSON 文本

`value=json.dumps({"assistant": agent.name})` 这行不是日志，是给模型看的话。理由在于协议：模型这次发出了 `tool_calls`，接口要求每条 `tool_call` 都必须有对应的 `role: "tool"` 消息，否则下一次请求的消息序列是不合法的。而一个只做交接、不做事的函数没有自然语言可说——它唯一的语义是"接下来找某某"。

于是框架替它说了：一条 `{"assistant": "Spanish Agent"}`。模型读到这条工具结果，会自然地接着以新身份说话，而不是停下来等用户再开口。**这是交接后对话不中断的机制性原因**：它不是靠"系统事件"通知模型，而是靠一条普通的工具结果把信息塞进对话流。

用 `json.dumps` 而不是 `f"转给 {agent.name}"`，是为了让这条文本有确定的形状，下游程序可以 `json.loads` 后取 `assistant` 字段做归因。代价是模型看到的是一条机器味很重的字符串，措辞上不如自然语言自然。

### 第四步：`Result` 分支是"原样返回"，不补任何字段

第一支 `case Result() as result: return result` 什么都不做。这带来一个必须自己负责的后果：**`Result(agent=sales)` 的 `value` 是空字符串**（默认值），于是工具消息的内容是空串。

如果想让模型同时看到一句人话和一次交接，必须显式写全：

```python
return Result(value="已为你转接销售", agent=sales_agent, context_variables={"department": "sales"})
```

三个字段彼此独立，可以只给其中任意子集。`Result(context_variables={"k": "v"})` 不交接、不改文本，只更新上下文——这是"工具函数顺手记一笔状态"的最短写法。

### 第五步：兜底分支的 `str()` 与它造不出的错误

第三支 `Result(value=str(result))` 兜住的是一切"既不是 `Result` 也不是 `Agent`"的返回值：字符串、数字、`None`、字典、列表。`str()` 几乎不会失败，所以外面那层 `try/except` 在实践中近乎死代码——`__str__` 抛异常要自定义类才可能。

但它的**语义**值得注意：`str({"department": "sales"})` 得到的是单引号的 Python repr，不是 JSON。一个工具函数返回字典，模型看到的是 `{'department': 'sales'}`——不是合法 JSON。想让模型读到 JSON，得自己 `json.dumps` 后返回字符串，或者干脆返回 `Result(value=...)`。

还有一处边界：`Result.value` 的类型标注是 `str`，pydantic 会拒绝非字符串。`Result(value=123)` 抛 `ValidationError`，不是"自动转成 `'123'`"。所以要给数字，得自己 `str()`。

### 第六步：`handle_tool_calls` 先冻结 `function_map`，再逐个执行

```python
function_map = {f.__name__: f for f in functions}
partial_response = Response(messages=[], agent=None, context_variables={})
for tool_call in tool_calls:
    ...
```

`function_map` 在循环**之前**建好，而 `functions` 是 `active_agent.functions`——也就是本轮开始时的角色的函数表。这个顺序决定了一件容易被忽略的事：**同一轮里发生了交接，后半批工具调用仍然在旧角色的函数表里查名字**。

假设模型一口气请求了两个调用：`transfer_to_b`（属于 A）与 `only_on_b`（只属于 B）。第二个调用查 `A.functions` 查不到，于是历史里落一条 `Error: Tool only_on_b not found.`。真正的交接要到本轮结束、`active_agent` 被改写之后，下一轮才会用 B 的函数表。所以**交接在一轮之内是不生效的**，它只对下一轮生效。

这条性质对设计有直接影响：不要在交接函数的同一次工具调用批次里安排"新角色的动作"，模型得等到下一轮。用户感知上这只是一次额外的补全往返。

### 第七步：`partial_response.agent` 是单槽，后写覆盖先写

一个函数返回 `Agent`，`if result.agent: partial_response.agent = result.agent` 就写一次；下一个函数又返回一个 `Agent`，就再写一次，前一个被覆盖。README 那句"只有一个交接会被使用"对应的就是这一行赋值。

覆盖发生的位置在 `handle_tool_calls` 内部，而**工具消息是一条都不少的**。三个交接函数被调用，历史里就有三条 `{"assistant": ...}` 工具结果，但 `active_agent` 只会变成最后那个。于是模型看到的证据与实际生效的结果不一致：它读到的三条消息说"你可以找 X、找 Y、找 Z"，而下一轮它其实已经是 Z。

这也解释了为什么"多个交接同时发生"在实践中很少见但一旦发生就很难查：历史是完整的、结果是对的、只有中间那两次交接被静默丢弃。

<figure class="wiki-viz" data-viz="handoff-last-wins" data-kind="collection-state" data-title="三个工具调用落在 partial_response.agent 单槽上的覆盖过程"></figure>

### 第八步：`if result.agent` 拦下的不只是 `None`

判据是**真值**，不是 `is not None`。对 `Agent` 而言两者等价（实例恒真），但存在一类值让它们分岔：任何假值对象。如果某个函数返回了 `Result(agent=0)` 或 `Result(agent="")`，pydantic 会在赋值时就抛 `ValidationError`（`agent` 要 `Agent` 或 `None`），所以到不了这一步。真正到得了的只有 `None`。

反过来说，这条判据**不能用来表达"取消交接"**。想从 B 退回 A，必须 `return triage_agent` 显式返回那个对象，而不是 `Result(agent=None)`——后者什么都不做，`active_agent` 保持原样。`triage_agent` 示例里的 `transfer_back_to_triage` 正是显式返回：`sales_agent` 与 `refunds_agent` 各挂了一个，都指回同一个入口对象，靠的就是这个。

### 第九步：`run` 里 `active_agent` 的两次赋值与循环边界

`run` 的循环骨架是：

```python
active_agent = agent
context_variables = copy.deepcopy(context_variables)
history = copy.deepcopy(messages)
init_len = len(messages)

while len(history) - init_len < max_turns and active_agent:
    completion = self.get_chat_completion(agent=active_agent, history=history, ...)
    message = completion.choices[0].message
    message.sender = active_agent.name
    history.append(json.loads(message.model_dump_json()))
    if not message.tool_calls or not execute_tools:
        break
    partial_response = self.handle_tool_calls(
        message.tool_calls, active_agent.functions, context_variables, debug
    )
    history.extend(partial_response.messages)
    context_variables.update(partial_response.context_variables)
    if partial_response.agent:
        active_agent = partial_response.agent
```

`active_agent` 在这个函数体里一共出现七次，其中**两次是赋值、五次是读取**：

- **赋值一，入口**：`active_agent = agent`，把调用方传进来的起始角色接管过来。
- **读，循环守卫**：`while ... and active_agent`。
- **读，传参**：`get_chat_completion(agent=active_agent, ...)`——本轮用谁的 `instructions`、`model`、`functions`、`tool_choice`、`parallel_tool_calls`。
- **读，写标**：`message.sender = active_agent.name`——**在交接之前**执行，所以那条"请求了交接函数"的 assistant 消息，`sender` 记的是**旧角色**。这条消息确实是旧角色说的，语义上没错，但读日志时容易误判成"新角色接手后还在调旧工具"。
- **读，取函数表**：`active_agent.functions`——同上，是旧角色的表，第六步那条"同轮不生效"的来源。
- **赋值二，交接**：循环体最后一行，用 `partial_response.agent` 覆盖。
- **读，出参**：`Response(..., agent=active_agent, ...)`，把最终角色交回调用方。

循环条件里的 `and active_agent` 值得单独说：它**实际上拦不住任何交接**。因为 `partial_response.agent` 只在真值时被赋值，`active_agent` 一旦被写就必然是个真值 `Agent`。这个守卫真正起作用的唯一场景是**调用方传了 `agent=None`**——此时 `while` 一次都不进，直接返回 `Response(messages=[], agent=None, context_variables={})`。这是一个"看起来在防交接异常、其实在防调用方传空"的守卫。

### 第十步：`context_variables` 是 `run` 的局部变量，跨交接连续

这是本页最需要说清的一个问题：**交接时 `context_variables` 传不传？** 答案是它压根不在"传"的范畴里——它不是 `Agent` 的字段，也不是 `Result` 的字段，它是 `run` 的一次调用的局部变量：

```python
context_variables = copy.deepcopy(context_variables)   # 入口一次
...
completion = self.get_chat_completion(..., context_variables=context_variables, ...)
...
partial_response = self.handle_tool_calls(..., context_variables, debug)
context_variables.update(partial_response.context_variables)
```

每一轮的两个消费者（`get_chat_completion` 与 `handle_tool_calls`）拿到的都是**同一个 dict 对象的引用**，而交接只改 `active_agent`。所以：

- **交接不会重置上下文**。新角色在它的第一轮就拿到全部上下文，不需要"传递"动作。README 示例里 `talk_to_sales` 返回 `Result(..., context_variables={"department": "sales"})`，`department` 与用户传入的 `user_name` 同时出现在返回的 `context_variables` 里，原因就在这——`update` 只覆盖出现过的键。
- **上下文没有角色维度**。所有角色共享一份，没有"每个角色一份视图"，也没有"只把一部分交给新角色"的能力。
- **它是副本，不是调用方那个对象**。入口处 `copy.deepcopy`，所以工具函数怎么改都不会污染调用方传进来的 dict；`Response.context_variables` 返回的是这份副本，调用方要自己接住再传回来，才算续上。

### 第十一步：`instructions` 拿到的是 `defaultdict` 副本，工具拿到的是原件

同一次 `run` 里，两份代码拿到的 `context_variables` **不是同一个对象**，这个不对称很值得记：

```python
# get_chat_completion 的第一行
context_variables = defaultdict(str, context_variables)
```

这行把传进来的 dict 包成一个新的 `defaultdict`，然后才交给 `instructions`（若是可调用对象）。`defaultdict(...)` 是**浅拷贝包装**：新对象的键值指向原来的值对象，但新对象本身不是原来那个 dict。所以在 `instructions` 里写 `context_variables["x"] = 1`，改动留在那个 `defaultdict` 里，`run` 侧的 dict 看不到；缺键时得到 `""`，不抛 `KeyError`。

而工具函数那边完全不同：

```python
if __CTX_VARS_NAME__ in func.__code__.co_varnames:
    args[__CTX_VARS_NAME__] = context_variables
raw_result = function_map[name](**args)
```

这里塞进去的是 `run` 的那个 dict 对象本身，没有拷贝、没有包装。于是**工具函数可以就地改上下文，而且改动立刻对同一批次里后续的工具调用可见**——即使它没有返回 `Result(context_variables=...)`。这条通道 README 没写，但它确实开着。想做"只读"的工具，得自己不去改那个入参。

把两处并排看：`instructions` 侧是"缺键不炸但改了不算"，工具侧是"改了就算”，而两条通道的键名是同一套。写工具时误以为自己也拿到了拷贝，是最容易踩的一脚。

### 第十二步：`sender` 在交接之前写死，只记名字

`message.sender = active_agent.name` 紧接着 `history.append(json.loads(message.model_dump_json()))`。两件事要做清：

- **写的是字符串，不是引用**。`sender` 只留 `name`。两个 `Agent()` 默认实例都叫 `"Agent"`，在历史里无法区分。要么给每个角色起名字，要么接受归因失效。
- **`model_dump_json()` 之后再 `json.loads()`**，是把 pydantic 对象转回普通 dict 的迂回写法，源码注释写着"to avoid OpenAI types"。副作用是所有非 JSON 原生类型都会被序列化成字符串——`Agent` 里的 `functions` 字段本来也没进消息，所以这里没出问题，但如果你往消息里塞自定义对象，它会被静默字符串化。

`run_demo_loop` 的 `pretty_print_messages` 正是靠这个 `sender` 给每行加角色前缀：

```python
for message in messages:
    if message["role"] != "assistant":
        continue
    print(f"\033[94m{message['sender']}\033[0m:", end=" ")
```

它跳过所有非 assistant 消息，所以工具消息里那条 `{"assistant": ...}` 不会被打印出来——用户看不到交接发生的那一瞬间，只看到下一条 assistant 消息换了颜色前缀。

### 第十三步：`run_and_stream` 的循环守卫少了一半

`run_and_stream` 与 `run` 逻辑同构，但循环条件不一样：

```python
while len(history) - init_len < max_turns:          # run_and_stream
while len(history) - init_len < max_turns and active_agent:   # run
```

流式版本没有 `and active_agent`。按第九步的分析，这道守卫在 `run` 里本来就拦不住交接，所以少它不影响正常交接路径；但在"调用方传 `agent=None`"这个场景下两条路径的行为就分岔了：`run` 直接返回空 `Response`，`run_and_stream` 会进循环、拿 `None` 去读 `instructions`，抛 `AttributeError`。

另一处差异在初始消息的 `sender`：`run_and_stream` 构造的那个 dict 里写的是 `"sender": agent.name`，用的是**外层参数 `agent`**（起始角色），而流式增量里写的是 `delta["sender"] = active_agent.name`（当前角色）。交接之后，增量片段带新名字，整条消息落进历史时带的是最初那个名字。同一个概念，两个取值来源。

<figure class="wiki-viz" data-viz="handoff-exit-paths" data-kind="flow-chart" data-title="三种返回值在 handle_function_result 里归一成 Result 的三条出口"></figure>

### 第十四步：`Response` 只交回最后一个 `active_agent`

`run` 的返回是：

```python
return Response(
    messages=history[init_len:],
    agent=active_agent,
    context_variables=context_variables,
)
```

`agent` 字段是**循环结束时的那个**。如果一次 `run` 里交接了两跳（A 给 B，B 给 C），调用方拿到的只有 C，中间那个 B 只能从 `sender` 序列里推。想让"下一轮还从 C 开始"，调用方做的是：

```python
messages.extend(response.messages)
agent = response.agent
```

`run_demo_loop` 与 `simple_loop_no_helpers.py` 都是这两行。第二行是交接真正生效的地方——框架内部的 `active_agent` 随 `run` 返回而销毁，跨调用的交接完全依赖调用方把 `response.agent` 存回去。少这一行，下一次 `run` 又从起始角色开始，而 `messages` 里已经全是新角色说过的话，形成"人格分裂"式的不一致。

`messages=history[init_len:]` 这个切片还保证了另一件事：调用方拿到的工具消息里，那条 `{"assistant": "目标角色"}` 是**在**的。它不只是给模型看的，也是给人看的交接回执。

## 一次操作里数据怎么变

拿 `agent_handoff.py` 那个最小例子走完，再叠一个"同轮双调用"的变体。起点：`english_agent`（`functions=[transfer_to_spanish_agent]`）与 `spanish_agent`（无 functions），调用方传 `messages=[{"role": "user", "content": "Hola. ¿Como estás?"}]`，`context_variables={}`。

| 轮 | 动作 | `active_agent` | `history` 长度 | `context_variables` | 关键产物 |
|---|---|---|---|---|---|
| 起 | `run` 入口 | English | 1（deepcopy 后） | `{}` 复制一份 | `init_len=1` |
| 1 | `get_chat_completion` | English | 1 | 同左（内部包成 defaultdict） | system 为 `"You only speak English."`；tools 只有 `transfer_to_spanish_agent` |
| 1 | 模型返回 `tool_calls` | English | 2（+assistant） | 同左 | `sender="English Agent"`，`tool_calls` 在消息里 |
| 1 | `handle_tool_calls` 执行 | English | 3（+tool） | 同左 | 工具消息内容 `{"assistant": "Spanish Agent"}`；`partial_response.agent=Spanish` |
| 1 尾 | `active_agent = partial_response.agent` | **Spanish** | 3 | 同左 | 循环回到顶部 |
| 2 | `get_chat_completion` | Spanish | 3 | 同左 | system 换成 `"You only speak Spanish."`；tools 变 `None` |
| 2 | 模型直接回答 | Spanish | 4 | 同左 | `sender="Spanish Agent"` |
| 2 | 无 `tool_calls`，`break` | Spanish | 4 | 同左 | — |
| 终 | 返回 `Response` | Spanish | 返回新增 3 条 | 同左 | `response.agent is spanish_agent` |

四处变化值得逐字看：

**第一处是 system 消息整条换掉。** 第 1 轮与第 2 轮发出去的 `messages` 长度不同（2 条对 4 条），但第一条永远是 system，内容来自当前 `active_agent.instructions`。历史里不存 system 消息，所以"提示词换了"这件事在数据上表现为"下一轮拼在最前面的那一行换了"，`history` 本身没有留下任何痕迹。这也是为什么 README 能说"system prompt 会变、chat history 不会变"——它在描述结构，不是在描述策略。

**第二处是 `tools` 从数组变成 `None`。** `spanish_agent` 没有 `functions`，`[function_to_json(f) for f in []]` 得到空列表，`tools or None` 得到 `None`。于是第 2 轮请求里没有 `tools` 键（值为 `None`），`parallel_tool_calls` 也不下发。模型这一轮**没有任何工具可选**，只能直接回答。能力面由字段决定，交接等于换了一套能力面。

**第三处是 `history` 里那条工具消息的内容。** 它不是"转接成功"之类的自然语言，而是 `{"assistant": "Spanish Agent"}`。模型读到它，才决定"那我用西语回答"。如果交接函数返回的是 `Result(value="已转接", agent=spanish_agent)`，这条内容就变成 `已转接`——模型看到的提示也跟着变弱（它只知道"转接完成了"，不知道转给了谁）。**这条 `value` 是可以用来影响交接后行为的旋钮**。

**第四处是 `Response.agent` 的身份。** 它 `== spanish_agent` 且 `is spanish_agent`——不是新构造的实例，就是函数里 `return` 的那个对象本身。整个交接链上没有一次 `deepcopy` 或重建。这也意味着**交接目标的状态是共享的**：如果 `spanish_agent.functions` 在运行中被改，下一个 `run` 立刻看到新表。

再看"同轮双调用"变体：模型一次请求 `transfer_to_spanish_agent` 与另一个只属于 `spanish_agent` 的工具。`function_map` 在循环前就用 `english_agent.functions` 建好，所以第二个调用查不到，历史里落一条 `Error: Tool ... not found.`，而 `partial_response.agent` 仍是 Spanish。用户看到的是"转接成功，但顺手想做的那件事失败了"，然后下一轮才补上。

### 交接两跳时 `sender` 序列长什么样

A 交给 B、B 交给 C，一次 `run` 到底。历史里的 assistant 消息 `sender` 依次是 `A`、`B`、`C`，中间夹两条工具消息内容分别是 `{"assistant": "B"}` 与 `{"assistant": "C"}`。想还原交接链，得把 assistant 消息的 `sender` 与工具消息的 JSON 配对读——`sender` 告诉你"这句话谁说的"，工具消息告诉你"这句之后打算换谁"。两者都不是专为可观测性设计的字段，读起来需要一点耐心。

## 关键取舍

### 取舍一：交接靠返回值，不靠声明式 `handoffs`

放弃的是"可静态分析的交接图"与"框架级的目标校验"。你无法在不运行的情况下回答"哪些角色能交给哪些角色"，也无法在启动时检查"某个角色的 `functions` 里有没有指向不存在的角色"。显式声明 `handoffs=[...]` 的框架可以直接产出转移图、可以在 UI 上渲染、可以在测试里断言图的结构。

换来的是交接受普通 Python 控制流支配：可以按条件交接、可以查库再决定交给谁、可以在交接前写审计、可以从一个循环里按索引挑角色、可以返回一个刚刚构造出来的临时 `Agent`。代价落在可观测性上——交接的证据只剩 `sender` 与那条 JSON 工具消息，两者都要靠读历史来还原。

### 取舍二：`context_variables` 全角色共享，不做按角色的视图

放弃的是"新角色只看到该看的那部分上下文"。客服入口知道的内部工单号、审批角色知道的金额阈值，在 swarm 里是同一份 dict——交接之后新角色的 `instructions` 函数能读到全部键。

换来的是零成本的连续性：交接不需要序列化、不需要挑字段、不需要"上下文投影"这一层。而且因为 `instructions` 拿到的是 `defaultdict` 副本，新角色想读什么键直接读，缺键得到空串。要用"按角色裁剪"，只能自己在 `instructions` 函数里挑键，或者在交接函数里 `Result(context_variables=...)` 只写一部分——但 `update` 是**合并**语义，写不了"删掉某些键"。

### 取舍三：同一轮内交接不生效，需要一次额外往返

放弃的是"一次补全里完成转接加执行"。`function_map` 与本轮的 `functions` 在循环前就固定了，交接只对下一轮生效。模型如果在同一次 `tool_calls` 里既请求交接又请求只属于新角色的工具，后者会得到 `Error: Tool ... not found.`。

换来的是实现上的一处极简：`handle_tool_calls` 完全不需要知道"交接会不会改变函数表"，它就是一遍纯函数分派。如果改成"边执行边换表"，就得处理"第二个调用该用旧表还是新表"这种顺序依赖，还要处理"换了表之后本轮剩下的调用算谁的"——那是另一个数量级的复杂度。代价是一次额外的模型往返，延迟与成本都翻一倍。

### 取舍四：交接失败静默，不报错

放弃的是"交接链路的早失败"。多个交接同时发生时只有最后一个生效，前几个被 `partial_response.agent = ...` 静默覆盖；交接目标是一个 `Agent()` 空实例时也没有任何校验，下一轮会用默认提示词 `"You are a helpful agent."` 和默认模型 `"gpt-4o"` 继续说。

换来的是交接路径上没有一处会抛异常（除非函数体自己抛）。交接是"返回值的一种形状"，形状对就行，内容对不对是作者的责任。这在示例仓里是合适的——`agent_handoff.py` 只有二十几行；在生产系统里就意味着必须在交接函数里自己加断言与日志。

## 边界与常见误解

**误解一：以为 `context_variables` 需要在交接时显式传递。** 它不是 `Agent` 的字段，也不是 `Result` 的必需字段，它是 `run` 的局部变量。交接只改 `active_agent` 一个变量，两份消费者每轮都从同一个 `run` 局部变量取值，所以上下文天然连续。`Result(context_variables={...})` 的作用是**增量更新**（`update` 语义），不是"传给下一个角色"。想在新角色那里读到老键，什么都不用做；想加键，才需要更新。

**误解二：以为 `Result(agent=None)` 能取消交接或退回上一个角色。** `None` 在 `if result.agent:` 里为假，那一行赋值根本不执行，`partial_response.agent` 保持之前的值（或保持初始的 `None`）。要退回去，必须显式返回那个目标 `Agent`。`triage_agent` 示例里每个下游角色都挂着 `transfer_back_to_triage`，就是显式返回。

**误解三：以为 `test_handoff` 里那句 `response.agent == agent2` 证明了"是同一个对象"。** `Agent` 是 pydantic 模型，`==` 走字段值比较。两个字段全同的实例 `==` 为真。幸运的是本例里 `spanish_agent` 确实是 `return` 的那个对象（交接链上没有重建），但断言语义上只能证明"字段相同"。要断言身份得写 `is`。

**误解四：以为工具函数拿到的 `context_variables` 是只读副本。** 它拿到的是 `run` 那个 dict 的**原对象**，直接赋值会立刻生效，并且对同一批次后续的工具调用可见——不需要返回 `Result`。而 `instructions` 拿到的是 `defaultdict(str, ...)` 包装出来的**新对象**，改了不生效。两条通道的写权限不对称，README 没提这一点。

**误解五：以为交接会对下一轮之外的东西生效。** 三个地方都不生效：本轮剩余的工具调用（`function_map` 已冻结）、本轮已写好的 `message.sender`（旧角色名）、本轮已发出的请求（`tools` 是旧角色的）。交接只影响"下一轮 `get_chat_completion` 读到哪个 `Agent`"。

**误解六：以为 `sender` 能唯一定位到角色实例。** 它存的是 `name` 字符串，而 `name` 的默认值就是 `"Agent"`。两个默认构造的角色在历史里完全同形。而且 `sender` 不是 OpenAI 消息格式的一部分，是 swarm 自己加的键，严格的上游接口可能拒绝。

**误解七：以为 `run` 与 `run_and_stream` 的守卫一致。** 流式版本的 `while` 少了 `and active_agent`。正常交接路径上无差别，但调用方传 `agent=None` 时，非流式返回空 `Response`，流式会在读 `instructions` 时抛 `AttributeError`。

**误解八：以为 `Agent` 可以放进 `set` 或当字典键去统计角色。** pydantic 模型不可哈希（有 `__eq__` 无 `__hash__`），`hash(agent)` 抛 `TypeError`。要按角色分组，只能用 `name` 字符串当键，于是又回到"同名无法区分"。

**误解九：以为 `handle_function_result` 的 `try/except` 有意义。** `str()` 几乎不会失败，那段兜底近乎死代码；它真正暴露的信息是"框架作者预期函数返回值可能是任何东西"，而不是"这里会拦住错误"。工具函数自己抛的异常会从 `function_map[name](**args)` 直接冒到 `run` 外面，`handle_function_result` 完全看不到。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `swarm/swarm/core.py` | `run` | 主循环、`active_agent` 三次读一次写、`Response` 切片 |
| `swarm/swarm/core.py` | `run_and_stream` | 同构循环，但守卫少了 `and active_agent` |
| `swarm/swarm/core.py` | `handle_function_result` | `match` 三分支，返回 `Agent` 即交接 |
| `swarm/swarm/core.py` | `handle_tool_calls` | `function_map` 冻结、单槽 `partial_response.agent` 覆盖 |
| `swarm/swarm/types.py` | `Agent` | 六个字段，`name` 是唯一可追溯标识 |
| `swarm/swarm/types.py` | `Result` | `value`、`agent`、`context_variables` 三个独立字段 |
| `swarm/swarm/types.py` | `Response` | 一轮的产出，`agent` 是最后一个 `active_agent` |
| `swarm/tests/test_core.py` | `test_handoff` | 交接的最小断言，`==` 是值比较 |
| `swarm/tests/test_core.py` | `test_tool_call` | 普通工具调用的对照，证明两者共用一个通道 |
| `swarm/examples/basic/agent_handoff.py` | `transfer_to_spanish_agent` | 最小的交接函数：`return spanish_agent` |
| `swarm/examples/basic/agent_handoff.py` | `english_agent` | 起始角色，`functions` 里挂交接函数 |
| `swarm/examples/basic/agent_handoff.py` | `spanish_agent` | 交接目标，无 `functions` |
| `swarm/examples/triage_agent/agents.py` | `transfer_back_to_triage` | 显式返回入口对象，用于"退回" |
| `swarm/examples/triage_agent/agents.py` | `transfer_to_sales` | 分诊到销售 |
| `swarm/examples/triage_agent/agents.py` | `transfer_to_refunds` | 分诊到退款 |
| `swarm/examples/triage_agent/agents.py` | `triage_agent` | 共享的入口对象，三个下游都指回它 |
| `swarm/swarm/repl/repl.py` | `run_demo_loop` | 跨调用续跑：`messages.extend` 加 `agent = response.agent` |

## 参考

- [openai/swarm 仓库](https://github.com/openai/swarm)：本页主线的出处，`swarm/core.py` 里 `run` 与 `handle_function_result` 两个函数覆盖了交接的全部实现。
- [swarm README 的 Handoffs 一节](https://github.com/openai/swarm/blob/main/README.md)：`return` 一个 `Agent` 即交接、`Result` 三字段、以及"只有最后一次交接生效"的官方说明，与本文逐条对得上。
- [OpenAI Agents SDK 的 handoffs 文档](https://openai.com/index/new-tools-for-building-agents/)：swarm 的继任者在同一概念上选了声明式 `handoffs` 加 `on_handoff` 回调，可与本页"取舍一"对照。
- [Pydantic 模型文档](https://docs.pydantic.dev/latest/concepts/models/)：`__eq__` 按字段比较、不可哈希、`Optional` 字段的默认值语义的行为依据。

## 与主核 / AI 的关系

主核目前没有"交接"这个概念：一次会话由一个提示词加一组命令处理器承载，角色切换靠换提示词字符串，能力面不随角色变化。对照这一页，四条工程启示：

1. **交接的最小实现是两个赋值。** 一个把目标放进中间结果，一个把中间结果写回当前角色变量。任何比这更重的设计，都要能说清多出来的部分解决了什么——注册表解决的是"目标从哪来"，声明式解决的是"图能不能被画出来"，两者都不是交接本身。
2. **切换发生在循环边界，就别指望它在循环内生效。** `function_map` 与 `tools` 在请求发出时就定了，交接天然只对下一轮有效。设计多角色流程时要把这次额外往返算进延迟预算，而不是当成零成本。
3. **上下文的写权限必须明说。** 同一个名字在两处拿到的是不同对象：`instructions` 侧是副本，工具侧是原件。不写清楚就会有人以为"改了没用"或"改了会串"。
4. **静默覆盖是最贵的省事。** 多个交接只有最后一个生效、同名角色无法区分、`==` 断言看不出身份差异——这三件事都能在测试里全绿的情况下把错误带到线上。多一行业务侧的交接日志，比事后从 `sender` 序列里倒推便宜得多。
