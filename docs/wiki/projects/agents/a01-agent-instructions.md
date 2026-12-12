---
project: agents
feature: agent-instructions
title: Agent 原语与 instructions/functions 字段
page_type: feature
schema_version: 2
refs:
  - path: swarm/swarm/types.py
    symbols: [Agent, AgentFunction, Response, Result]
  - path: swarm/swarm/core.py
    symbols: [get_chat_completion, handle_function_result, handle_tool_calls, run]
  - path: swarm/swarm/util.py
    symbols: [function_to_json, merge_chunk, type_map]
  - path: agents/samples/python/production-reference/src/agent.py
    symbols: [create_agent, AgentApplication]
  - path: agents/automation/teams-sample-sync/src/agent-runner.ts
    symbols: [permissionFor, PermissionRequest, PermissionRequestResult, createSession]
  - path: agents/automation/teams-sample-sync/src/agent-tools.ts
    symbols: [guardCandidate, ToolHost]
---

# Agent 原语与 instructions/functions 字段

## 先讲个场景

你要做一个客服分流：一个角色负责问候并问清楚来意，一个负责查订单，一个负责退款审批。三个角色要不同的提示词、不同的可调用函数，最好还用不同的模型——问候用便宜的小模型，审批用贵的大模型。

最直觉的写法是给每个角色写一个类：构造里存 system prompt，方法里列出这个角色能调的函数。三个角色三份样板代码，而它们的差别其实只有四个值。

接着你想让"问候"在拿到订单号之后把会话交给"查订单"，于是在问候类里加一个方法，返回一个 `OrderAgent()` 实例；再让主循环检查这个返回值是不是某个角色，是就替换掉当前角色。到这里你会发现自己加的每一样东西，都只是几个字段的排列组合——而你已经在为这些排列组合维护三套类，还得为"角色切换"单独定义一个类型。

swarm 的答案是：把"角色"压成一个有六个字段的数据对象 `Agent`，然后只规定两件事——`instructions` 是一个字符串，或者一个返回字符串的零参函数；`functions` 是一串普通的 Python 函数对象。没有基类、没有注册表、没有配置文件。一个 `Agent` 实例的全部内容，就是这六个字段的值。

这个选择的后果值得提前说清楚。既然 Agent 只是一份数据，"切换角色"就等于换一个变量，"给角色加能力"就等于往列表里塞一个函数，"交接"就等于从函数里 `return` 另一个 Agent。整个框架于是只剩两个原语（`Agent` 与 handoff），其余全是这两者的组合，而组合的方式由调用方在普通 Python 代码里写，不需要框架提供语法。

## 一句话职责

`Agent` 是 swarm 唯一的角色载体：六个字段分别声明它叫什么（`name`）、用哪个模型（`model`）、说什么（`instructions`，字符串或读取上下文的零参函数）、能做什么（`functions`，纯 Python 可调用对象列表）、怎么选工具（`tool_choice`）、是否允许并行调用（`parallel_tool_calls`）；`core` 每轮把其中四个字段翻译成一次 chat completion 请求，再把某个函数返回的 `Agent` 写回 `active_agent`——**角色、提示词与工具清单共用同一个原语，所以"交接"不需要额外的类型**。

## 机制是什么

### 它解决什么

三个具体问题，每一个都在真实的多角色系统里出现过：

1. **角色定义散落在三处**。提示词在模板文件里，工具清单在注册表里，模型名在环境变量里，三者靠字符串名字对齐。改一个角色要动三个地方，漏一处就变成"提示词说自己会退款，但工具清单里没有退款函数"。把三者收进一个对象的字段之后，它们至少**在同一行内可对照**。
2. **动态提示词被当成另一套 API**。很多框架给"按上下文变化的提示词"单独发明一个机制（模板引擎、变量替换、pre-hook）。swarm 只允许一个字段装两种形状：`str` 或 `Callable[[], str]`。想动态就传函数，求值点只有一个，在拼 system 消息之前。
3. **交接需要新类型**。如果角色是类，那"把控制权交给另一个角色"就得有个 Handoff 类型、有个注册表、有个"什么时候触发"的判定。swarm 里它就是函数返回值的一种：`handle_function_result` 认出返回的是 `Agent`，就把它放进 `Result.agent`，`run` 主循环看到非空就换 `active_agent`。

### 它不解决什么

四条明确边界：

- **不做提示词工程**。`instructions` 原样成为 messages 数组的第一条 `system` 消息，框架不拼人设、不加约束、不做安全前缀。你在字符串里写什么，模型就看到什么。
- **不做工具参数校验**。`function_to_json` 只是把签名翻译成 JSON Schema 交给模型；模型给错类型时，`handle_tool_calls` 直接把 `**args` 展开调用，错误由 Python 自己抛。没有校验层，也没有重试层。
- **不存任何状态**。`run` 进来先 `copy.deepcopy` 一份 history 与 context_variables，跑完把新增的 messages 通过 `Response` 交出去；下一轮由调用方把 `response.messages` 拼回自己的 `messages` 再传进来。框架内部没有会话表。
- **不管谁有权调用**。字段里没有权限、没有预算、没有审批开关。`agents` 仓里 `permissionFor` 那一层（读、写、URL、自定义工具四类请求逐个裁定）在 swarm 里**完全不存在**——这是两个仓最实质的差别，后文会专门对比。

### 上下游是谁

- **上游**是调用方：构造 `Agent(...)` 的那几行代码，以及把 `messages` 与 `context_variables` 传进 `run` 的那次调用。
- **下游**是 `get_chat_completion`：它把 `instructions` 变成 system 消息、把 `functions` 变成 tools 数组，然后调 `client.chat.completions.create`。再往下就是 OpenAI 兼容的 HTTP 接口，与本页无关。
- **邻居**是 `Response` 与 `Result` 两个模型：它们不参与"定义角色"，只负责把"这一轮发生了什么"和"某个函数想干什么"带出来。三个类都在同一个 `types.py` 里，加起来不到四十行。

<figure class="wiki-viz" data-viz="agent-six-fields" data-kind="struct-layout" data-title="Agent 的六个字段：声明顺序、类型标注与默认值"></figure>

## 数据结构长什么样

### 六个字段的声明顺序与默认值

`Agent` 继承 `pydantic.BaseModel`，六个字段按固定顺序声明，每一个都带默认值，所以 `Agent()` 是一个合法的空角色：

| 序号 | 字段 | 类型标注 | 默认值 | 下发到哪里 |
|---|---|---|---|---|
| 1 | `name` | `str` | `"Agent"` | 不进请求；写进消息的 `sender` 字段 |
| 2 | `model` | `str` | `"gpt-4o"` | `create_params["model"]`，可被 `model_override` 覆盖 |
| 3 | `instructions` | `Union[str, Callable[[], str]]` | `"You are a helpful agent."` | 求值后成为第一条 system 消息 |
| 4 | `functions` | `List[AgentFunction]` | `[]` | 逐个经 `function_to_json` 变成 `tools` |
| 5 | `tool_choice` | `str` | `None` | `create_params["tool_choice"]`，无条件下发 |
| 6 | `parallel_tool_calls` | `bool` | `True` | 仅当 tools 非空时下发 |

`AgentFunction` 是一个类型别名，不是类：`Callable[[], Union[str, "Agent", dict]]`。它声明的是"零参、返回三种东西之一"，但**这个别名只在类型检查时起作用**——`functions` 里放什么函数、带几个参数，运行时没有任何校验，实际参数由 `function_to_json` 从签名里读出来。

### 默认值不是共享对象

`functions: List[AgentFunction] = []` 这一行在纯 Python 里是经典陷阱：可变默认值在函数定义时求值一次，所有实例共享同一个 list。pydantic 在这里做了保护——每次实例化会把默认值复制一份。用一份结构相同的最小模型验证过：两个空实例的 `functions` 不是同一个对象，往其中一个里 append 不会污染另一个。

这条性质对整个设计很关键：**角色是数据，而数据必须可以随便造**。如果默认 list 是共享的，那么给 A 角色加一个函数会同时给 B、C 加上，交接网络立刻变成一个所有角色共享全部工具的网状结构。pydantic 的默认值复制让 `Agent(name="X", instructions="...")` 这种最简写法是安全的。

### `tool_choice` 的类型标注是松的

第六个字段的标注是 `bool = True`，第五个却是 `str = None`——`str` 允许 `None` 作为默认值，但不允许你显式传 `None`。用同一份字段声明复现过：`Agent()` 得到的 `tool_choice` 就是 `None`，而 `Agent(tool_choice=None)` 抛 `ValidationError`。这是一个真实存在的类型标注松口：默认值绕过了校验，只有显式传值才校验。（swarm 包本身依赖 `openai`，未安装时 `import swarm` 会先失败，所以这里的语义是拿等价的字段声明单独验证的，不是从 `types.py` 直接跑出来的。）

后果是：想表达"不指定工具选择策略"只能用默认构造，或者干脆别传这个参数；想传 `"auto"`、`"required"`、`"none"` 都合法。而 `create_params` 里 `tool_choice` 是**无条件**放进去的，所以每个请求都会带上这个键，值可能是 `None`——OpenAI 兼容接口把它当"未指定"处理。

### `Response` 与 `Result` 的两个可选字段

`Response` 有三个字段：`messages`（本轮新增的消息列表）、`agent`（可选，交接目标）、`context_variables`（本轮更新后的上下文字典）。`Result` 结构几乎一样，只是把 `messages` 换成了 `value: str`。

这个对称不是巧合。`Result` 是**单个函数的返回包装**：一个函数可以只返回值（`value`）、只交接（`agent`）、只改上下文（`context_variables`），也可以三者都给。`Response` 是**一整轮的返回包装**：把若干次函数调用的 `Result` 归并起来，加上本轮的 assistant 消息。归并规则在 `handle_tool_calls` 里：`context_variables.update(...)` 逐次累加，`agent` 后写覆盖先写，`messages` 尾部追加。

`Result.value` 的类型是 `str`，注释里也写明了"as a string"。这是刻意的：工具返回值最终要变成一条 `role: "tool"` 的消息内容，而消息内容就是文本。`handle_function_result` 对非 `Result`、非 `Agent` 的返回值做 `str(result)` 转换，转不动就抛 `TypeError` 并提示"让函数返回字符串或 Result 对象"。

<figure class="wiki-viz" data-viz="agent-ref-graph" data-kind="graph-relate" data-title="Agent、AgentFunction 与 Response/Result 的引用关系"></figure>

## 怎么实现的

### 第一步：一行类型标注换来的是运行时校验，不是 schema

`class Agent(BaseModel)` 后面那六行字段声明，最容易被读成"这就是个 dataclass"。差别在于 pydantic 在实例化那一刻会做类型校验与默认值填充，而 `dataclass` 不会。这带来两个直接可见的后果：显式传错类型会报错（`tool_choice=None` 就是例子），以及每个实例拿到的默认值是独立副本。

但它**不**带来"Agent 可以被序列化成 JSON Schema"的能力。`functions` 的元素类型是 `Callable`，pydantic 生成 JSON Schema 时会直接抛 `PydanticInvalidForJsonSchema`：Callable 没有 JSON 表示。这条限制解释了一件事——为什么工具 schema 不是由 pydantic 从 `Agent` 模型里导出的，而是由 `util.function_to_json` 逐个函数手工翻译的。**角色对象本身不可序列化，只有它的一部分字段可以变成请求参数**。

### 第二步：`instructions` 的两种形状在同一个表达式里汇合

`get_chat_completion` 开头的三行是整页最要紧的三行：

```python
instructions = (
    agent.instructions(context_variables)
    if callable(agent.instructions)
    else agent.instructions
)
messages = [{"role": "system", "content": instructions}] + history
```

判据是 `callable(...)`，不是 `isinstance(..., str)`。这个方向的选择有讲究：`isinstance` 会把"某个恰好可调用的字符串子类"判成字符串，而 `callable` 只问"能不能加括号调用"。对 `str` 与函数这两种输入，`callable` 都给出正确答案，而且它对第三种输入（比如一个 `str` 子类同时又实现了 `__call__`）也给出更符合直觉的答案——既然能调用，就当函数用。

求值发生在**拼消息之前**，且**每轮都重新求值**。这一点不能省：`context_variables` 在 `run` 循环里每轮都可能被工具改过，如果 instructions 只在第一轮求值一次然后缓存，那么"根据用户名变化调整语气"这类写法在第二轮就失效了。代价是每轮多一次函数调用——对本机纯计算几乎无成本，但如果有人在 instructions 里发 HTTP 请求，那就是每轮一次。

### 第三步：callable 分支拿到的是 `defaultdict`，不是原始 dict

`get_chat_completion` 的第一行是 `context_variables = defaultdict(str, context_variables)`。这一步把调用方传进来的普通 dict 包成"缺键返回空字符串"的字典，然后才交给 instructions 函数。

为什么要包：README 里的示例 instructions 直接写 `context_variables["user_name"]`。如果用户忘了传这个键，普通 dict 会抛 `KeyError`，而这个异常发生在**构造请求之前**，栈里没有任何框架代码，报错信息对使用者毫无提示性。包成 `defaultdict(str, ...)` 之后，缺键得到空字符串，提示词里就是一句"你好，"——不理想，但不会崩。

代价也很实在：**拼错的键名不会报错**。写 `context_variables["user_nmae"]` 得到空串，模型看到一个空洞的称呼，你从日志里看不出任何异常。这是一处用"不崩"换掉"早失败"的取舍，调试时值得先怀疑这里。

### 第四步：`functions` 被逐个翻译成工具 schema

```python
tools = [function_to_json(f) for f in agent.functions]
```

列表推导，没有过滤、没有去重、没有排序。三个后果：

- **顺序就是列表顺序**。模型看到的 tools 数组顺序与 `functions` 列表一致，而模型对首个工具名有轻微偏好，所以列表顺序在多工具时是个可调参数。
- **重名不去重**。`handle_tool_calls` 里的映射是 `{f.__name__: f for f in functions}`，同名函数后者覆盖前者，但下发给模型的 `tools` 里两条同名 schema 都在。模型可能选中一个名字，而实际执行的是另一个函数——这是 `functions` 列表里最隐蔽的坑。
- **翻译失败会炸在构造请求之前**。`function_to_json` 里 `inspect.signature(func)` 抛 `ValueError` 时会被包成带函数名的 `ValueError` 抛出，整个 `run` 直接中断。某些内置函数（如部分 C 实现）拿不到签名，这类函数不能直接放进 `functions`。

### 第五步：`function_to_json` 只认签名与文档字符串

`function_to_json` 的全部输入是 `func.__name__`、`func.__doc__`、`inspect.signature(func)` 三样。它不读装饰器、不读类型注解之外的元数据、不读 pydantic 模型。翻译规则有三条：

1. **参数类型**用一张 `type_map` 把 Python 类型映射成 JSON Schema 类型：`str` 到 `string`、`int` 到 `integer`、`float` 到 `number`、`bool` 到 `boolean`、`list` 到 `array`、`dict` 到 `object`、`NoneType` 到 `null`。**不在表里的注解一律落到 `string`**，因为查表用的是 `type_map.get(param.annotation, "string")`——注意分支里还写了一个 `except KeyError`，但 `.get` 永远不会抛 `KeyError`，那段是死代码。这意味着 `Optional[str]`、`List[int]`、自定义枚举全部被宣告成 `string`，模型拿到的类型信息是错的。
2. **必填性**由默认值判定：`param.default == inspect._empty` 的进 `required`，其余不进。所以"有默认值的参数"等于"可选参数"，这与 Python 调用语义一致。
3. **描述**只有 `func.__doc__ or ""`。没有 docstring 的工具，模型只能靠函数名猜用途；而函数名是 Python 标识符，不能带空格与中文标点，表达力有限。**给工具写 docstring 是唯一能影响模型选择的文本通道**。

### 第六步：`context_variables` 从 schema 里被摘掉

翻译完之后还有一段后处理：

```python
for tool in tools:
    params = tool["function"]["parameters"]
    params["properties"].pop(__CTX_VARS_NAME__, None)
    if __CTX_VARS_NAME__ in params["required"]:
        params["required"].remove(__CTX_VARS_NAME__)
```

`__CTX_VARS_NAME__` 就是字符串 `"context_variables"`。这一步做的是双向隐藏：从 `properties` 里删掉这个参数，从 `required` 里也删掉，于是模型**根本不知道**有这样一个参数——它既不会传，也不会因为"必填项缺失"而卡住。

但函数签名里那个参数仍然存在，所以 `handle_tool_calls` 得自己补上：

```python
if __CTX_VARS_NAME__ in func.__code__.co_varnames:
    args[__CTX_VARS_NAME__] = context_variables
raw_result = function_map[name](**args)
```

判据是 `co_varnames`——**局部变量名表**，不是参数名表。所以一个函数只要在体内出现过名为 `context_variables` 的局部变量（哪怕只是个中间变量），就会被注入这个字典；反之，如果函数把它拼成了别的名字，就注不进去。用 `inspect.signature` 的参数集合本来更准确，这里选了更便宜的 `co_varnames`，代价是语义比字面宽。

### 第七步：`tool_choice` 无条件下发，`parallel_tool_calls` 有条件

```python
create_params = {
    "model": model_override or agent.model,
    "messages": messages,
    "tools": tools or None,
    "tool_choice": agent.tool_choice,
    "stream": stream,
}
if tools:
    create_params["parallel_tool_calls"] = agent.parallel_tool_calls
```

四行里有三处细节值得单独记：

- `model_override or agent.model` 用的是 `or`，不是 `is not None`。所以传空字符串 `""` 会退回 `agent.model`，而不是被当成"某个空模型名"。对模型名这种永远非空的字符串，这个语义刚好合适。
- `tools or None`：空列表下发的是 `None` 而不是 `[]`。有些兼容接口对空数组会报错，对 `None` 不报。
- `parallel_tool_calls` 只在 tools 非空时才放进去。没有工具时并行调用无从谈起，多传一个参数只增加兼容风险。这也解释了为什么它默认是 `True`——有工具时默认允许并行，是一个性能偏好而不是语义要求。

### 第八步：返回 `Agent` 就是交接，靠 `match` 认出来

```python
match result:
    case Result() as result:
        return result
    case Agent() as agent:
        return Result(value=json.dumps({"assistant": agent.name}), agent=agent)
    case _:
        return Result(value=str(result))
```

三个分支按顺序试。第一支是"函数自己包好了 `Result`"，原样返回；第二支是"函数直接返回了一个 `Agent`"，这里把它包成一个 `Result`，同时**编造了一条给模型看的文本**——`{"assistant": "<名字>"}`。第三支兜底，`str()` 一下。

第二个分支里那条 `value` 很关键。工具调用必须有一条 `role: "tool"` 的回复消息，模型才知道"这个工具返回了什么"。如果交接函数的返回值是 `Agent`，那它没有自然语言可说，于是框架造一条 JSON 文本告诉模型"你现在在和某某助手对话"。**模型看到的是一条工具结果，而不是一个系统事件**——这就是为什么交接后模型会自然地接着说话，而不是等用户再开口。

`match` 的 `case Result()` 是类模式匹配，判据是 `isinstance`。这意味着 `Result` 的子类也走第一支。而 `Agent` 与 `Result` 都是 pydantic 模型，不能同时是两者的实例，所以顺序其实无关——写成 `match` 只是让"三种返回值"这件事在源码里一眼可见。

### 第九步：`handle_tool_calls` 把 N 个调用归并成一个 `Response`

一轮里模型可以请求多个工具调用。`handle_tool_calls` 对每个 `tool_call` 做五件事：从 `function_map` 里查名字、`json.loads` 解参数、按需注入 `context_variables`、调用函数、把结果包成一条 `role: "tool"` 的消息。

两处容错值得单独说：

- **工具不存在时不抛异常**。查不到名字就 append 一条内容为 `Error: Tool <名字> not found.` 的工具消息，然后 `continue`。模型会读到这条错误并自己决定下一步（通常是换个说法或道歉）。用错误消息代替异常，让"模型请求了不存在的工具"变成一次普通的回合，而不是整个 `run` 崩掉。
- **参数解析失败会抛**。`json.loads(tool_call.function.arguments)` 没有 try。模型给出畸形 JSON 时，异常直接冒到 `run` 外面。这是一条不对称的容错边界：工具名错可以继续，参数错必须中断。

归并产物是一个 `partial_response`，`agent` 字段初始为 `None`，只有某个 `Result` 带了 `agent` 才被赋值；多个函数都要交接时，**最后一个赢**。

### 第十步：`run` 循环里 `active_agent` 的三次赋值

`run` 的循环条件有两个：`len(history) - init_len < max_turns` 与 `active_agent`。后者是为了让"某个函数返回了假值"能优雅停机——虽然正常的交接都返回 `Agent` 实例。

循环体内 `active_agent` 出现在三个位置：`get_chat_completion(agent=active_agent, ...)` 把它当作本轮角色；`message.sender = active_agent.name` 把名字盖到返回的 assistant 消息上；最后 `if partial_response.agent: active_agent = partial_response.agent` 完成交接。**下一次循环的第一行就会用新角色重新读 `instructions`、重新翻译 `functions`**——换角色不需要任何重建动作，因为角色本来就是一组字段。

`sender` 那一步是 swarm 给多角色对话留的**唯一可追溯标记**。它不在 OpenAI 的消息 schema 里，是 swarm 自己加的键；写完 `sender` 之后立刻 `json.loads(message.model_dump_json())` 把 pydantic 对象转回普通 dict，注释写了理由："to avoid OpenAI types"。下一轮把 history 发给接口时，`sender` 是一个多余键，兼容接口一般忽略——但严格的接口可能拒绝，这是裸 dict 方案的一个已知风险。

### 第十一步：流式路径里 `sender` 取的不是同一个变量

`run_and_stream` 与 `run` 逻辑同构，但有一处真实的差异：循环开始时构造的消息字典里写的是 `"sender": agent.name`，用的是**外层参数 `agent`**（起始角色），而流式增量里写的是 `delta["sender"] = active_agent.name`，用的是**当前角色**。

后果是：发生交接之后，流式输出的增量片段带着新角色名（正确），但整条 assistant 消息落进 history 时，`sender` 字段仍然是最初那个角色名。同一个概念在一段代码里有两个取值来源，读代码时极易看漏——这也是"两个几乎相同的循环各写一遍"这种结构的典型代价。

### 第十二步：同一个词在 `agents` 仓里是另一样东西

`agents` 仓的 `create_agent(config, storage, telemetry)` 返回的是一个 `AgentApplication` 实例加一个 `AgentAuthConfiguration`。**在这段构造代码里你看不到任何 `instructions=` 或 `functions=` 入参**：构造 `AgentApplication` 时传的是 `adapter`、`storage`、`connection_manager` 与两个开关；"提示词"是 `@agent.activity(ActivityTypes.message)` 装饰的处理函数体里那两处 `await context.send_activity(...)` 的字符串，"能力"是一组装饰器注册的路由（`conversation_update("membersAdded")`、`activity(...)`、`after_turn`、`error`），状态在 `TurnState` 里，通过 `state.set_value` 写入、`await state.save(context)` 提交。

也就是说：swarm 的 Agent 是"一份可交接的配置数据"，agents 的 AgentApplication 是"一个挂在云适配器上的长驻服务对象"。两者共用"Agent"这个词，但一个是值、一个是生命周期宿主。`teams-sample-sync` 里的 `createSession` 又是第三种形态：`systemMessage: {mode: "append", content: [prompt, ...].join("\n")}` 是提示词，`tools` 加 `availableTools` 是工具清单，`excludedTools: ["shell", "bash", "terminal"]` 是减法白名单，再加 `onPreToolUse` 里那句"未冻结计划就 deny 写工具"的判定。

三者的共同点只剩一条抽象：**把"对模型说什么"与"模型能做什么"放在同一个对象上声明**。具体是 dataclass 字段、装饰器路由还是会话配置，取决于这个对象要活多久。swarm 选了最短寿的那种，所以它连状态都不存。

<figure class="wiki-viz" data-viz="agent-instruction-paths" data-kind="matrix-grid" data-title="instructions 三种输入形态在各处理阶段的命中与落空"></figure>

## 一次操作里数据怎么变

拿一次两轮的具体运行走完。起点：`greeter = Agent(name="Greeter", instructions="问候并问清来意", functions=[transfer_to_orders])`，`orders = Agent(name="Orders", model="gpt-4o-mini", instructions="查订单")`，调用方传 `messages=[{"role": "user", "content": "我的订单 42 到哪了"}]` 与空的 `context_variables`。

| 轮 | 动作 | `active_agent` | history 长度 | `context_variables` | 发出去的请求里有什么 |
|---|---|---|---|---|---|
| 起 | `run` 入口 | Greeter | 1（deepcopy 后） | `{}` 被包成 defaultdict | 未发 |
| 1 | `get_chat_completion` | Greeter | 1 | 同左 | system 为问候语；tools 只有 `transfer_to_orders` |
| 1 | 模型返回 tool_calls | Greeter | 2（+assistant） | 同左 | 无 |
| 1 | `handle_tool_calls` 执行交接函数 | **Orders** | 3（+tool 消息） | 同左 | 无 |
| 2 | `get_chat_completion` | Orders | 3 | 同左 | system 换成"查订单"；tools 变成空 |
| 2 | 模型直接回答 | Orders | 4 | 同左 | 无 |
| 2 | 无 tool_calls，`break` | Orders | 4 | 同左 | 无 |
| 终 | 返回 `Response` | Orders | 返回新增 3 条 | 同左 | — |

三处变化值得逐字看：

**第一处是 system 消息的替换。** 第 1 轮和第 2 轮发出去的 `messages` 长度不同（一为 2、一为 4），但**第一条永远是 system**，且内容来自当前 `active_agent.instructions`。历史里没有保留上一轮的 system 消息——`history` 只装 assistant 与 tool 消息，system 是每轮临时拼在最前面的。所以交接之后，模型的自我认知立刻变了，而它看到的对话历史是连续的。

**第二处是 tools 数组的清空。** `orders` 没有 `functions`，于是 `tools` 是空列表，`tools or None` 得到 `None`，`parallel_tool_calls` 也不会被下发。模型这一轮**没有任何工具可选**，只能直接回答。这就是"角色能力由字段决定"最直接的一次体现：清空一个列表，模型的能力面就变了。

**第三处是 `Response` 的切片。** 返回时取 `history[init_len:]`，`init_len` 是入口时的 `len(messages)`。所以调用方拿到的 3 条（assistant、tool、assistant）恰好是本次新增的，不含它自己传进来的 user 消息。`agent` 字段是 `Orders`，`context_variables` 是更新后的字典副本。调用方要做的是三件事：`messages.extend(response.messages)`、`agent = response.agent`、`context_variables = response.context_variables`——REPL 里的 `run_demo_loop` 就是这三行。

### 为什么 `instructions` 只能是字符串而不是消息列表

有人会想把 `instructions` 写成 `[{"role": "system", "content": ...}, {"role": "user", "content": ...}]`，用来做 few-shot 示例。swarm 不允许，理由是 `messages` 数组的第一条被写死成 `{"role": "system", "content": instructions}`，`instructions` 一旦是列表就会变成 `content: [...]`，那不是任何兼容接口认识的形状。

要放 few-shot 示例，正确做法是把示例消息塞进 `messages` 参数的开头。代价是这些示例会**跟着 history 一直往后走**，每轮都重发一次；而如果放在 `instructions` 里，理论上每轮也会重发（system 每轮重新拼）。两者成本相当，区别只在谁负责维护这段文本。

## 关键取舍

### 取舍一：`functions` 存函数对象，不存 schema

放弃的是"工具可以来自非 Python 来源"。因为是 `Callable` 列表，工具必须是当前进程里能直接调用的对象——YAML 里声明的 HTTP 工具、另一个服务暴露的工具、前端传来的工具定义，都不能直接放进去（要么包一层 Python 函数，要么另造一层映射）。

换来的是零样板：写一个函数、加进列表，就完事。工具的参数 schema、必填项、描述全部由签名与 docstring 自动导出，没有第二份声明需要同步。**代价落在类型表达力上**：`type_map` 只登记了七项（`str`、`int`、`float`、`bool`、`list`、`dict`、`NoneType`），`Optional`、`Literal`、嵌套对象全部退化成 `string`，模型拿到的类型信息是错的。工具越复杂，这个代价越明显。

### 取舍二：交接靠返回值，不靠显式 handoff 声明

放弃的是"可静态分析的交接图"。你无法在不运行的情况下画出"哪些角色可以交给哪些角色"，因为交接口就是任意一个普通函数，返回值里可能出现任意 `Agent`。相比之下，显式 `handoffs=[...]` 声明的框架可以直接生成转移图、可以在 UI 上渲染。

换来的是**交接受普通 Python 控制流支配**：可以按条件交接、可以查库再决定交给谁、可以在交接前做副作用、可以从一个循环里按索引挑角色。`transfer_to_agent_b` 这个函数名完全由作者决定，框架只认返回值。代价是交接逻辑散落在函数体里，可观测性全靠 `sender` 这一个字段。

### 取舍三：每轮重新拼 system 消息，不缓存

放弃的是"前缀缓存"能带来的成本优势。每次请求的 `messages` 第一条都是新拼的字符串，即便内容一字未变，服务端也要重新处理这段前缀。

换来的是动态提示词的正确性：`context_variables` 每轮都可能变，`instructions` 是函数时每轮必须重新求值。如果做缓存，就得引入"上下文变了要失效"的判定，而这个判定本身就是 bug 温床。**在正确性与成本之间，这里选了正确性；需要省钱的场景应该自己控制上下文规模，而不是指望框架缓存。**

### 取舍四：工具不存在时返回错误消息，不抛异常

放弃的是"早失败"。模型请求了不存在的工具，框架不中断，而是往 history 里塞一条 `Error: Tool ... not found.` 让模型自己处理。这意味着一个拼错的工具名可能被模型用"抱歉我没法做这个"轻轻带过，你在日志里看不到任何异常。

换来的是**回合不崩**。模型偶尔会幻觉出一个工具名，如果这算致命错误，整个会话就废了；当成一次普通工具结果返回，模型有机会自我纠正。代价是必须靠外部观测（记录每条 tool 消息内容）才能发现这类问题。注意这条容错**只覆盖工具名**，参数 JSON 解析失败仍然会抛。

### 取舍五：状态完全交给调用方

放弃的是"框架托管会话"。`run` 不持有任何跨调用状态：进来先 `copy.deepcopy` 一份 `messages` 与 `context_variables`，跑完把新增的 messages 与那份上下文副本一起交出去，自己一个字段都不留。要做多轮对话，调用方必须自己维护 `messages` 列表并在每轮结束后拼回去。

换来的是**无状态可水平扩展**：同一个 `Swarm` 实例可以并发处理任意多会话，因为实例上只有 `client` 一个字段。这也是 README 把它称作"完全无状态"的由来——但这个说法容易误导，后文会澄清：**框架无状态，不等于系统无状态**。

## 边界与常见误解

**误解一：以为"完全无状态"意味着不需要保存任何东西。** README 说 Swarm 无状态，指的是 `Swarm` 实例不存会话。但 `run` 的续跑完全依赖调用方把 `response.messages` 拼回 `messages`、把 `response.agent` 存成下一轮的 `agent`、把 `response.context_variables` 存成下一轮的入参。这三样少存一样，多轮对话就断。`run_demo_loop` 里那三行赋值就是全部"状态管理"，它落在调用方而不是框架里。

**误解二：以为 `context_variables` 只对工具函数可见。** 它对 `instructions` 也可用。`get_chat_completion` 里先包成 defaultdict 再决定要不要调 `agent.instructions(context_variables)`，所以一个 callable 的 instructions 可以直接读上下文里的用户名、当前阶段、上一次工具结果。反过来说，**instructions 函数能读到的东西和工具函数能读到的是同一份字典**，两条通道共享同一份状态。

**误解三：以为 `functions` 里可以放任意带参数的函数，参数会自动从模型补全。** 参数确实由模型补全，但**只能补 schema 里声明过的**。`function_to_json` 把每个参数按注解映射成 JSON Schema 类型，不在 `type_map` 里的注解一律当 `string`。所以一个 `def f(limit: int)` 会正确声明成 integer，而 `def f(tags: List[str])` 会被声明成 string——模型照 string 传，Python 侧拿到一个字符串再 `**args` 展开，就可能得到一个字符串当列表用。类型注解在这里不是装饰，是协议。

**误解四：以为 `tool_choice` 默认 `None` 表示"不调用工具"。** 不是。`None` 表示"未指定"，接口会按自己的默认策略处理（通常是 `auto`）。要禁止调用工具得传 `"none"`。而且 `tool_choice` 是**无条件下发**的，所以每个请求都带这个键；`parallel_tool_calls` 反而是有条件的，只在 tools 非空时才带。两个相邻字段的下发条件不同，容易记反。

**误解五：以为 `functions` 里重名函数会报错。** 不会。`function_to_json` 逐个翻译，两份同名 schema 都会下发；`handle_tool_calls` 的 `function_map` 是字典推导，后者覆盖前者。模型选中这个名字时，执行的是列表里靠后的那个函数。**静默覆盖，没有任何告警**。

**误解六：以为 `sender` 字段是 OpenAI 消息格式的一部分。** 不是。它是 swarm 自己在 assistant 消息上加的键，用来标记"这句话是哪个角色说的"。`run` 里的取值来自 `active_agent.name`（当前角色），而 `run_and_stream` 里构造初始消息字典时用的是外层参数 `agent.name`（起始角色）——交接之后两者会不一致。如果你的下游代码依赖 `sender` 做统计，流式与非流式路径的结果可能不同。

**误解七：以为 `agents` 仓的 `AgentApplication` 就是 swarm 的 `Agent` 的进化版。** 两者连形状都不同：构造 `AgentApplication` 的入参里没有 `instructions` 与 `functions`（传的是 `adapter`、`storage`、`connection_manager` 与两个开关），它是挂在 `CloudAdapter` 上的长驻对象，靠装饰器注册处理函数，靠 `TurnState` 存对话状态。`teams-sample-sync` 的 `createSession` 又是第三种：提示词是 `systemMessage.mode: "append"` 加一段文件内容，工具是 `tools` 与 `availableTools` 两个集合，还多了一层 swarm 完全没有的东西——`onPermissionRequest` 收到 `PermissionRequest` 后由 `permissionFor` 逐类裁定，返回 `PermissionRequestResult`，`kind` 是 `approve-once` 或 `reject`。**权限这一层不在 Agent 字段里，它在会话配置里。**

**误解八：以为 `max_turns` 数的是"轮数"。** 循环条件是 `len(history) - init_len < max_turns`，数的是**新增消息条数**。一轮里如果模型请求了三个工具，history 会增加四条（一条 assistant 加三条 tool），所以 `max_turns=3` 可能在一轮之内就被耗尽。想按轮数限制，得自己算 assistant 消息的条数。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `swarm/swarm/types.py` | `Agent` | 六个字段的定义、声明顺序与默认值 |
| `swarm/swarm/types.py` | `AgentFunction` | `Callable[[], Union[str, Agent, dict]]` 类型别名 |
| `swarm/swarm/types.py` | `Response` | 一轮的产出：messages、agent、context_variables |
| `swarm/swarm/types.py` | `Result` | 单个函数的产出：value、agent、context_variables |
| `swarm/swarm/core.py` | `get_chat_completion` | instructions 求值、system 拼接、tools 翻译与裁剪 |
| `swarm/swarm/core.py` | `handle_function_result` | match 三分支，返回 Agent 即交接 |
| `swarm/swarm/core.py` | `handle_tool_calls` | 函数映射、context_variables 注入、错误消息兜底 |
| `swarm/swarm/core.py` | `run` | 主循环、active_agent 三次赋值、Response 切片 |
| `swarm/swarm/util.py` | `function_to_json` | 签名到工具 schema 的翻译规则 |
| `swarm/swarm/util.py` | `type_map` | 七项类型映射表，表外一律落到 string |
| `swarm/swarm/util.py` | `merge_chunk` | 流式增量的字段合并 |
| `agents/samples/python/production-reference/src/agent.py` | `create_agent` | 另一种 Agent：装饰器路由加 TurnState |
| `agents/samples/python/production-reference/src/agent.py` | `AgentApplication` | 长驻服务对象，无 instructions 字段 |
| `agents/automation/teams-sample-sync/src/agent-runner.ts` | `createSession` | 第三种形态：systemMessage 加 tools 加 excludedTools |
| `agents/automation/teams-sample-sync/src/agent-runner.ts` | `permissionFor` | 读、写、URL、自定义工具四类请求的裁定 |
| `agents/automation/teams-sample-sync/src/agent-runner.ts` | `PermissionRequest` | 权限请求的类型，swarm 里不存在对应物 |
| `agents/automation/teams-sample-sync/src/agent-runner.ts` | `PermissionRequestResult` | 裁定结果，kind 为 approve-once 或 reject |
| `agents/automation/teams-sample-sync/src/agent-tools.ts` | `guardCandidate` | 自定义工具返回数据前重校验上游树与冻结上下文 |
| `agents/automation/teams-sample-sync/src/agent-tools.ts` | `ToolHost` | 工具宿主：仓库根、样本根、受保护路径、上下文摘要 |

## 参考

- [openai/swarm 仓库](https://github.com/openai/swarm)：本页主线的出处，`swarm/types.py` 与 `swarm/core.py` 两个文件覆盖了 Agent 字段与 run 循环的全部内容。
- [swarm README](https://github.com/openai/swarm/blob/main/README.md)：Agent 字段表、instructions 两种形态、context_variables 注入的官方说明，与本文逐条对得上。
- [microsoft/agents 仓库](https://github.com/microsoft/agents)：本页对照面的出处，`samples/python/production-reference/` 是 AgentApplication 的最小生产示例。
- [Pydantic 模型文档](https://docs.pydantic.dev/latest/concepts/models/)：默认值复制、类型标注校验、以及 Callable 字段无法生成 JSON Schema 的行为依据。
- [OpenAI 函数调用指南](https://platform.openai.com/docs/guides/function-calling)：tools 数组形状、tool_choice 取值、parallel_tool_calls 语义的上游规范。

## 与主核 / AI 的关系

主核目前把"角色"写成一段系统提示加一组命令处理器，与本页的六个字段没有直接对应。对照这一页，四条工程启示：

1. **身份、能力、模型放在同一个对象上，才能被一起演进。** swarm 把三者收进 `Agent` 之后，"改提示词"与"改工具清单"变成同一个 diff。任何把它们拆到三个配置文件里的设计，迟早会出现提示词承诺了工具清单里没有的能力。
2. **动态提示词不值得单独发明一套 API。** 一个"字符串或零参函数"的联合类型就够了，求值点只有一个。多一层模板引擎，就多一层"模板里的变量名与实际上下文不一致"的静默失败。
3. **类型信息是协议不是注释。** `function_to_json` 只认注解，表外的注解一律退化成 `string`，模型照着错误的类型传参。给 agent 生成工具时，必须约束它只用那几种可映射的类型，否则 schema 会说出与实现不符的话。
4. **权限是独立的一层，别指望塞进字段里。** swarm 的 `Agent` 没有任何权限字段，`teams-sample-sync` 则把权限做成了 `onPermissionRequest` 回调加 `permissionFor` 的逐类裁定。要限制 agent 能做什么，正确的做法是在工具调用外面加一层判定，而不是期待模型遵守提示词里的禁令。
