---
project: agents
feature: result
title: Result 三合一返回值
page_type: feature
schema_version: 2
refs:
  - path: swarm/swarm/types.py
    symbols: [Result, Response, Agent]
  - path: swarm/swarm/core.py
    symbols: [handle_function_result, handle_tool_calls, run, run_and_stream]
  - path: swarm/tests/test_core.py
    symbols: [test_tool_call, test_handoff]
  - path: swarm/README.md
    symbols: [Result, talk_to_sales]
---

# Result 三合一返回值

## 先讲个场景

设想一个客服工具函数：它查到了用户工单的状态，要把这句话回给模型看；同时它判断这笔工单该转给退款组，于是要换角色；最后它还要顺手记一笔，告诉后面的角色“这位用户的诉求类型是退款”。这三件事发生在同一次函数调用里。

最直觉的接口有两种，都别扭。第一种是让函数只返回一段话，然后由框架猜：这段话是给模型看的，还是说“转接”？框架猜不了，只能在函数外面再挂一个回调，或者让函数去改一个全局状态。第二种是约定返回值是一段打包好的字符串，里面塞 JSON，字段名定死：`{"text": "...", "agent": "...", "ctx": {...}}`。JSON 能表达，但转接目标是 `Agent` 对象，塞进字典就变成了名字字符串，下一轮再按名字查表，查表失败怎么办、对象是谁构造的，都成了新的问题。

swarm 的答案是一个 pydantic 模型，`Result`，只有三个字段：`value`（一段文本）、`agent`（一个 `Agent` 或 `None`）、`context_variables`（一个字典）。函数想回几样就填几样，不填的那几样保持默认值，不影响另外几项。框架对每一项的处置各不相同：`value` 变成一条工具消息，`context_variables` 用 `update` 合并进本轮上下文，`agent` 在本轮末尾覆盖当前角色。三条处置路径互不干扰，这就是“三合一”的准确含义——它不是把三个返回值塞进一个tuple，而是让一次返回同时打开三个彼此独立的开关。

本页只讲这个返回值类型本身：三个字段各是什么默认值、`Result` 与裸返回值（裸字符串、裸 `Agent`）在归一化之后差在哪、一次 `Result` 怎样被拆到三个去处、以及“只填一项”时另外两项是否安安静静不动。a01 页讲了 `Agent` 原语的六个字段，a02 页讲了交接之后 `active_agent` 怎么换；那两页的结论本页只引用一句，不再展开。

## 一句话职责

`Result` 是工具函数返回值的**归一化终点**：`handle_function_result` 保证不管函数返回裸字符串、裸 `Agent`、`None`、字典还是 `Result` 本身，进了 `handle_tool_calls` 的永远是一个三字段俱全的 `Result`；后者只对三个字段做三件互不相干的事——`value` 进工具消息、`context_variables` 合并进上下文、`agent` 在条件成立时覆盖单槽。**字段之间没有联动：填了 `value` 不会清空 `agent`，没填 `agent` 也不会抹掉刚合并的上下文**。

## 机制是什么

### 它解决什么麻烦

一个工具调用可能同时产生三类副作用，真实场景里它们经常同时出现：

1. **要对模型说一句话**。查工单返回状态文本，这是 `value` 的活。注意它进的是 `role: "tool"` 消息，不是最终给用户看的 assistant 文本。模型读到它之后还要再组织一轮回答。
2. **要换角色**。判断结果是“该去退款组”，于是 `agent` 填目标角色，下一轮用新角色的提示词与函数表工作。
3. **要留一笔状态**。比如 `{"department": "sales"}`，让后面的角色知道前面发生过什么。这是 `context_variables` 的活，它合并，而不是替换。

如果没有 `Result`，这三件事要么拆成三条通道（返回值、全局变量、回调），要么全压在“返回值是字典”这一种约定上。`Result` 的价值是三项各有类型、各有默认值，并要求框架在归一化之后只认字段，不认来路。

### 它不解决什么

四条明确边界：

- **不做返回值校验 beyond 类型**。`value` 是 `str`、`agent` 是 `Agent` 或 `None`、`context_variables` 是 `dict`，类型不对由 pydantic 在构造时抛 `ValidationError`；但“`value` 为空却填了 `agent`”这种语义上别扭的组合不拦。
- **不保证模型能正确解读 `value`**。`value` 只是被原样放进工具消息。写成自然语言还是 JSON 字符串，由函数作者决定，框架不加工。
- **不保存中间交接**。同一轮里多个函数都填了 `agent`，只有最后一个进单槽。前几个的 `value` 与上下文合并都还有效，唯独 `agent` 被覆盖（a02 页已展开单槽细节，这里只点明它是 `Result` 三项处置中唯一“覆盖式”的一项）。
- **不是函数签名的法定类型**。`types.py` 里 `AgentFunction` 的标注写的是 `Callable[[], Union[str, "Agent", dict]]`，根本没有 `Result`。也就是说静态类型上 `Result` 不被承认为合法返回值，运行时靠 `match` 的类模式认它。注解与运行时契约不一致，这是源码里既存的事实。

### 上下游是谁

- **上游**是挂在 `Agent.functions` 里的普通函数。它 `return Result(value="Done", agent=sales_agent, context_variables={"department": "sales"})`，或者只 `return "It's sunny today."`，两种写法走同一个归一化点。
- **中游**是 `handle_function_result`（归一化）与 `handle_tool_calls`（拆分三字段）。`run` 与 `run_and_stream` 各自在轮末把归并结果收进 `history` 与本轮上下文。
- **下游**有三条各自独立的路：模型在下一轮请求里读到工具消息；`instructions` 可调用时读更新后的上下文拼系统提示；下一轮的 `active_agent` 决定提示词、模型与工具清单。`Result` 的任何一项都不会直接“执行”什么，它只是改变这三条路下一轮读到的东西。

<figure class="wiki-viz" data-viz="result-three-fields" data-kind="struct-layout" data-title="Result 的 value、agent、context_variables 三段字段与默认值"></figure>

## 数据结构长什么样

### 三个字段，各有默认值，彼此独立

```python
class Result(BaseModel):
    value: str = ""
    agent: Optional[Agent] = None
    context_variables: dict = {}
```

就三行声明，值得逐字段对照：

| 字段 | 类型 | 默认值 | 为空时的处置 |
|---|---|---|---|
| `value` | `str` | `""` | 工具消息内容为空串，照样追加一条消息 |
| `agent` | `Optional[Agent]` | `None` | `if result.agent:` 为假，不覆盖，不交接 |
| `context_variables` | `dict` | `{}` | `update({})` 是无操作，不动既有键 |

三个默认值不是装饰，它们共同定义了“只填一项”的语义：`Result(value="Done")` 的另外两项就是表里的默认值，于是只产生第一项效果；`Result(agent=sales_agent)` 产生交接，但 `value` 默认空串，工具消息是空的——模型被要求响应一条空工具结果，这是作者必须自己意识到的组合，而不是框架替他补好的。

还有一个类型层面的不对称：`value` 的 `str` 不是摆设。pydantic 构造 `Result(value=123)` 会抛 `ValidationError`，不会自动转成 `"123"`。归一化兜底分支里的 `str(result)` 就是为此存在的——裸数字返回先在那里转成字符串，再进 `Result`；而显式构造 `Result` 时作者须自己保证 `value` 是字符串。

### 与 `Response` 的字段对称是刻意的

`Response` 的声明与 `Result` 几乎相同，只是第一个字段换成了 `messages: List = []`。这不是巧合：`handle_tool_calls` 里那个临时的 `partial_response` 本身就是一个 `Response`——`messages` 收集每条工具消息，`agent` 与 `context_variables` 收集归并结果。`Result` 到 `Response` 的搬运之所以能写成三行直白的代码，正是因为两边字段一一对应，框架不需要为“三合一”另发明一种中间结构。

上面那张字段表还藏着一个细节：`partial_response` 是每轮新建的 `Response(messages=[], agent=None, context_variables={})`，所以“本轮四个工具调用分别填了什么，只反映在这一轮的归并结果里”。`agent` 槽从 `None` 开始，谁填谁入槽，后写覆盖；`context_variables` 是个空字典，用 `update` 叠加；`messages` 是列表，逐条追加。三项的合并策略各不相同，这是理解多调用行为的钥匙：**文本追加、上下合并、角色覆盖**。

### 裸返回与 `Result` 返回，归一化后只差填了几项

`handle_function_result` 的 `match` 有三条出口，归一化之后的结果形态分别是：

- 返回 `Result` 本身：原样返回，同一个对象，三个字段是什么就是什么。
- 返回裸 `Agent`：包成 `Result(value=json.dumps({"assistant": agent.name}), agent=... , context_variables={})`。注意它多了一段编造文本，上下文保持默认空字典。
- 返回其他一切（字符串、数字、`None`、字典、列表）：包成 `Result(value=str(result))`，`agent` 与 `context_variables` 保持默认。

所以同一调用点上，裸返回与显式 `Result` 的差别只是“填了哪几项”，走的处置路径完全相同。普通文本工具（如测试里返回 `"It's sunny today."` 的 `get_weather`）与交接函数共用同一条通道，不是因为它们长得像，而是因为归一化把来路差异抹平了。区别只剩一点：裸 `Agent` 那条被编造的 JSON 文本是框架替作者写的，显式 `Result` 时文本由作者负责。

<figure class="wiki-viz" data-viz="result-bare-vs-result" data-kind="state-diff" data-title="裸字符串返回与 Result 返回在 partial_response 上的差异"></figure>

## 怎么实现的

### 第一步：`handle_function_result` 是唯一的归一化点

全部逻辑在 `Swarm.handle_function_result` 里，`match result` 三个分支，逐分支说清判据与产物：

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
                error_message = f"Failed to cast response to string: {result}. ..."
                debug_print(debug, error_message)
                raise TypeError(error_message)
```

契约一句话：**吃任意对象，吐 `Result`**。调用方 `handle_tool_calls` 拿到吐出来的东西之后只认三个字段，再也不用 `isinstance` 区分来源。`raw_result` 这个局部变量名也印证了分工：框架内部先把函数原始返回值接在 `raw_result` 里，归一化之后才改名叫 `result`。

第一支是原样返回：`return result`，不拷贝、不补字段。推论是 `Result` 子类实例走这条路，多出来的自定义字段在对象上还在，但 `handle_tool_calls` 只读三个标准字段，额外字段实际被忽略。第二支编造文本：`json.dumps({"assistant": agent.name})`，是给模型看的工具结果，让模型读到“接下来找某某”从而以新身份继续说话（a02 页讲了这条文本为什么必需，本页只强调它是框架代填的 `value`）。第三支兜底：`str(result)` 转文本，包在 `try/except` 里，失败时抛 `TypeError`，错误信息明确写着“ Make sure agent functions return a string or Result object ”。

### 第二步：兜底分支的 `str()` 有两个语义陷阱

第三支看起来无害，实则有两个值得单写的细节。

其一，`str()` 的结果未必是模型期待的格式。函数返回字典 `{"department": "sales"}`，`str()` 得到的是单引号的 Python 表示 `{'department': 'sales'}`，不是合法 JSON。虽然 delta 那类场景另说，但工具结果这条通道上，模型读到的就是这串 Python 风格文本。作者想让模型读到 JSON，必须自己 `json.dumps` 再返回字符串，或者干脆返回 `Result(value=json.dumps(...))`。

其二，`str(None)` 是字符串 `"None"`，不是空。函数没写 `return` 语句、隐式返回 `None` 时，工具消息内容会是字面量 `None` 这四个字符。对比之下，显式 `return Result()` 的 `value` 是空字符串。两种“没结果”写法的产物不同，排障时看到工具消息里孤零零一个 `None`，应想到函数忘了返回。

`try/except` 本身在实践中近乎死代码：`str()` 只有在对象自定义了会抛异常的 `__str__` 时才失败。它的意义是错误信息的归属——把“返回了转不了文本的东西”这件事说成确定性的报错，而不是任其在上层以奇怪的堆栈冒出。

### 第三步：`handle_tool_calls` 把三字段拆到三个去处

每处理一次工具调用，归一化之后的 `result` 在这里被拆开：

```python
partial_response.messages.append({
    "role": "tool",
    "tool_call_id": tool_call.id,
    "tool_name": name,
    "content": result.value,
})
partial_response.context_variables.update(result.context_variables)
if result.agent:
    partial_response.agent = result.agent
```

三行对应三项处置，策略差异集中在这一帧：

- `value` 进 `messages` 列表，每次调用必然追加一条，`content` 原样取 `result.value`，不做任何再加工。哪怕 `value` 是空串，那一条工具消息也会存在。
- `context_variables` 用 `update` 合并进 `partial_response.context_variables`。`update` 的语义是“已有键被覆盖、新键叠加、未出现的键不动”，所以多个调用的增量是叠加关系而不是替换关系。
- `agent` 在真值时赋值进单槽 `partial_response.agent`。没有 `else` 分支，所以 `agent=None` 时这一行什么也不做，保持先前值——这是“没填不清空”的直接来源。

注意这三行没有任何联动判断：不检查“填了 `agent` 就必须给 `value`”，也不检查“`value` 为空还填 `agent` 是否合理”。框架只保证形状，别扭的组合是作者的责任。

<figure class="wiki-viz" data-viz="result-trace-path" data-kind="trace-path" data-title="一次 Result 从 handle_function_result 到 run 返回的三路轨迹"></figure>

### 第四步：`run` 轮末把归并结果收进 history 与上下文

`partial_response` 只是本轮工具批次的临时容器。`run` 在拿到它之后做三件事，顺序是：先 `history.extend(partial_response.messages)` 把本轮工具消息追加进历史，再 `context_variables.update(partial_response.context_variables)` 把增量并进本轮上下文，最后 `if partial_response.agent: active_agent = partial_response.agent` 决定下一轮角色。`run_and_stream` 里的收尾顺序相同，只是守卫写法略有差异（a02 页所述），对 `Result` 三字段的处置没有影响。

这里有个容易被读漏的层次：`Result.context_variables` 只更新“本轮归并字典”，再由 `run` 合并进自己的上下文变量；两级 `update` 串起来才构成“增量进入后续轮次”。而工具函数若在签名里声明了 `context_variables` 参数，拿到的是 `run` 那一份字典的原对象，能就地修改并立刻对同批次后续调用可见——这条绕过 `Result` 的通道与返回值通道并存，写工具时要分清自己在走哪一条。`get_chat_completion` 一侧的 `instructions` 调用拿到的则是 `defaultdict` 副本，改了不回写。这条不对称 a02 页已详细写过，本页只提醒：**上下文的更新有两条路，`Result` 的 `update` 只是其中声明式的一条**。

### 第五步：同批多调用时，三项策略各走各的

一轮里模型可能发出多个工具调用，`handle_tool_calls` 的 `for` 循环逐个执行、逐个归一化、逐个拆分。结果是：

- `messages`：每个调用追加一条工具消息，一条不少，顺序与调用顺序一致。
- `context_variables`：逐个 `update`，后调用覆盖同名先调用的键，不同名键全部并存。
- `agent`：只有最后一个非空赋值留在 `partial_response.agent` 里。

README 专门用一条 NOTE 声明“多个交接函数同批发生时，只有最后一个生效”。其余两项没有这条说明，因为它们本来就不是覆盖语义：文本各自成条，上下文本来是累积字典。理解这页时最该记住的对比就是这一段——**同样是“三合一”，文本与上下文是留痕的，交接是覆盖的**。

### 第六步：`Result` 的“原样返回”与子类的命运

第一支 `case Result() as result: return result` 不做任何补齐，这意味着作者在 `Result` 上加的自定义属性、或者子类新加的字段，归一化之后还在对象上，却不会被 `handle_tool_calls` 读到。换句话说，`Result` 是可扩展的容器，但消费方只认三个标准字段，想新增第四项效果，必须改框架 triage 代码，或者把第四项信息塞进 `context_variables` 用字典键表达。

还有一条类型层面的落差：`AgentFunction` 的注解联合里没有 `Result`，静态检查下返回 `Result` 的函数会被标为类型不合规，运行时却畅通无阻。反过来，注解里允许的 `dict` 返回，运行时走兜底变 `str` 而不是原样透传——所以“注解合法”与“运行时符合预期”之间隔着归一化这层翻译，读签名猜行为会猜错。

## 一次操作里数据怎么变

用 README 的 `talk_to_sales` 为主例，初始上下文 `{"user_name": "John"}`，函数返回 `Result(value="Done", agent=sales_agent, context_variables={"department": "sales"})`。走完一轮三个字段各自去了哪：

| 时刻 | `value` | `agent` | `context_variables` |
|---|---|---|---|
| 函数返回 | `"Done"` | `sales_agent` | `{"department": "sales"}` |
| 归一化后 | 原样（走第一支） | 原样 | 原样 |
| `handle_tool_calls` 后 | 进工具消息 `content` | 进单槽 `partial_response.agent` | `update` 进归并字典 |
| `run` 收尾后 | 随 `history.extend` 进历史 | 赋值 `active_agent` | `update` 进本轮上下文 |
| `run` 返回 | 消息切片里有一条 `role: tool`、`content: "Done"` | `response.agent` 是 `sales_agent` | `{"department": "sales", "user_name": "John"}` |

三行变化值得逐字看。

**第一处，`value` 去了哪。** 它成了工具消息的 `content`，对象是 `{"role": "tool", "tool_call_id": ..., "tool_name": "talk_to_sales", "content": "Done"}`。模型下一轮读到它，知道“函数办完了”。注意 `value` 并不是给用户看的最终回答，用户看到的是模型读完工具结果之后再生成的那一轮回答。把 `value` 写得像最终答复（“已为您转接”）本身没错，但要明白它上场的位置：它先喂给模型，模型再转述。

**第二处，`context_variables` 为什么只多一个键。** 两级 `update` 都是合并：先合进本轮的归并字典（从空 `{}` 起步，结果 `{"department": "sales"}`），再合进 `run` 的上下文（从 `{"user_name": "John"}` 起步，多了 `department`）。`user_name` 没被冲掉，因为没有任何一层做整体替换。README 里那句打印结果 `{'department': 'sales', 'user_name': 'John'}` 正是这个两级合并的产物。推论：想在 `Result` 里删掉某个上下文键是做不到的，`update` 没有删除动词；真要删除，只能在函数体里直接改那个被注入的字典对象，或者在后续返回里给同名键赋新值。

**第三处，`agent` 为什么是覆盖而非追加。** 本例只有一个调用，覆盖也看不出覆盖；但结构上它就是单槽赋值。后面还有一句需要补：`agent` 槽的覆盖只决定 `partial_response.agent`，再往后 `run` 用它改写 `active_agent`，而 `Response.agent` 交回最终角色。这一段 a02 页已写细，本页要补的只是来源：**槽里的值永远来自某个 `Result.agent`**（或者裸 `Agent` 被归一化后填进去的 `agent`），没有别的写入点。

再用一张表对照“同批双调用、第二调用只更新上下文”时的三项状态，突显留痕与覆盖的差别。假设第一个调用返回 `Result(value="已转接", agent=sales_agent)`，第二个返回 `Result(context_variables={"ticket": "T-1042"})`：

| 项 | 第一个调用后 | 第二个调用后 | 是否留痕 |
|---|---|---|---|
| `messages` | 一条工具消息，内容“已转接” | 再追加一条，内容空串 | 两条都在，与调用顺序一致 |
| `context_variables` | 归并字典仍为空 | 并入 `{"ticket": "T-1042"}` | 增量在，未出现的键不动 |
| `agent` 槽 | `sales_agent` | 没填该项，保持 `sales_agent` | 第二个调用没填就不覆盖 |

值得注意的是第二个调用的 `value` 是默认空串，所以它在历史里留下一条内容为空的工具消息。作者若在乎历史的干净程度，应给只更新上下文的调用也填一个明确的 `value`，哪怕只是一个短词。

## 关键取舍

### 取舍一：三项独立赋值，换取“填几项做几项”

放弃的是强约束：框架不会要求“交接必须同时给一句话”或“更新上下文必须附带文本”。于是一个只填 `agent` 的 `Result` 合法地产生一条空工具消息，一个只填上下文的 `Result` 也合法地只更新状态。换来的是表达力与噪音的解耦：纯记账的函数不必编一句假话哄模型，纯交接的函数不必被迫附带一段与交接无关的文本。代价全部落在作者自觉性上——想让模型在交接后知道转给了谁，就得在 `value` 里写明；框架只会给裸 `Agent` 这条路代填 JSON，显式 `Result` 时不代填。

### 取舍二：上下文用 `update` 合并，放弃整体替换

放弃的是“一次返回把上下文统治权拿走”的能力。`Result(context_variables={"only": "this"})` 不会让后面的角色只能看到这一个键；它只是把 `only` 并进去，其余键原封不动。换来的是调用方预置的上下文不会被某个工具的一次返回意外清空，增量语义与字典的日常用法一致。想做替换，得自己先知道键的全体，或者在函数里拿到注入字典后手动清。清单式替换的缺席在示例仓里是优点，在需要强隔离的场景里就是要绕的路。

### 取舍三：归一化只认类型，不发明第五种返回值

`match` 按类型分三支：`Result` 原样、`Agent` 代填、`str()` 兜底。放弃的是对返回值内容形状的进一步加工：字典不转 JSON、自定义对象不转字段展开、列表不逐项拼接。换来的是归一化点只有一个、分支一眼可穷举，任何函数返回任何东西都能得到确定性的三字段结果。代价是“字典返回”这种看起来最顺手的写法，模型读到的是 Python 表示而不是 JSON——作者必须自己在函数里 `json.dumps`，或者显式走 `Result(value=...)`。

### 取舍四：文本逐条留痕，交接单槽覆盖——不做对称化

放弃的是整齐：三项处置的合并策略并不统一，文本追加、上下合并、角色覆盖。换来的是每一项都符合它在协议里的天然位置——工具消息本来就逐条存在，字典本来就按键叠加，当前角色本来就只有一个。若强行对称（比如把 `agent` 也做成列表收集），轮末还得再定义“以谁为准”，复杂度平白多出一层。代价是读多调用日志时三项的留痕方式不同，得逐项对，不能用一套心智模型套全部。

## 边界与常见误解

**误解一：以为 `Result(agent=sales_agent)` 会让模型看到“已转接”之类的提示。** 它不会。显式 `Result` 时框架不再代填文本，`value` 默认空串，工具消息就是空的。代填 JSON 只发生在裸返回 `Agent` 那条支上。如果希望模型读到转接信息，显式写 `value`；如果只想换角色、不想让模型多读一句，空串正是你要的。

**误解二：以为填了 `value` 就把 `agent` 或上下文清空了。** 三项独立，没填的保持默认值，归一化与拆分都不做联动。`Result(value="Done")` 的 `agent` 是 `None`，后续 `if result.agent` 为假，于是单槽保持原值；反过来 `Result(agent=X)` 的上下文是空字典，`update({})` 不动任何键。

**误解三：以为 `Result(context_variables={...})` 是替换本轮上下文。** 两级都是 `update`，替换不了没出现的键，更删不掉键。看到 `{"department": "sales", "user_name": "John"}` 这样的打印输出，应读作“增量合并后”，而不是“函数完整提交了它看到的字典”。

**误解四：以为返回字典会变成 JSON 给模型。** 字典走兜底 `str()`，得到 Python 单引号表示。模型通常能勉强读懂，但若下游有程序 `json.loads` 这条工具消息，会直接失败。要 JSON 就自己.dumps。

**误解五：以为函数忘了写 `return` 等于返回空结果。** 隐式 `None` 经 `str()` 变成字面量 `"None"` 作为工具消息内容。而显式 `return Result()` 产生空串。两种“没有内容”在历史里长得不一样。

**误解六：以为 `Result` 是 `functions` 签名承认的合法返回类型。** `AgentFunction` 注解里写的是 `Union[str, "Agent", dict]`，没有 `Result`。运行时 `match` 认它，静态类型不认。给函数加返回标注时若照注解抄，会把最顺手的写法标注掉。

**误解七：以为给 `Result` 子类多加的字段会被框架消费。** `handle_function_result` 原样返回对象，`handle_tool_calls` 却只读标准三字段。子类字段在日志里看得见，在行为上不存在。需要新效果就改消费方，或者借 `context_variables` 的字典键传。

**误解八：以为多返回值合一会被框架拆成多次工具消息。** 一个调用产生恰好一个 `Result`、恰好追加一条工具消息。文本里写多个段落是 `value` 字符串内部的事，框架不拆。反过来，三个独立调用则产生三条工具消息，即便其中两个只填了上下文。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `swarm/swarm/types.py` | `Result` | 三字段定义与默认值 |
| `swarm/swarm/types.py` | `Response` | 归并容器，与 `Result` 对称字段 |
| `swarm/swarm/types.py` | `Agent` | `agent` 字段的归宿类型 |
| `swarm/swarm/core.py` | `handle_function_result` | `match` 三分支归一化 |
| `swarm/swarm/core.py` | `handle_tool_calls` | 三字段拆分：追加、合并、覆盖 |
| `swarm/swarm/core.py` | `run` | 轮末两级 `update` 与角色改写 |
| `swarm/swarm/core.py` | `run_and_stream` | 同构收尾，处置不变 |
| `swarm/tests/test_core.py` | `test_tool_call` | 裸字符串返回走兜底归一化的对照例 |
| `swarm/tests/test_core.py` | `test_handoff` | 裸 `Agent` 返回的对照例（交接细节见 a02） |
| `swarm/README.md` | `Result` | 官方对三项可同时或部分填写的说明 |
| `swarm/README.md` | `talk_to_sales` | 三项全填的完整示例给出处 |

## 参考

- [swarm README 的 Hand-offs 一节](https://github.com/openai/swarm/blob/main/README.md)：`Result` 可同时承载文本、交接与上下文更新的官方说明，`talk_to_sales` 示例亦在此。
- [Pydantic 模型文档](https://docs.pydantic.dev/latest/concepts/models/)：字段默认值、`Optional` 与类型校验行为的依据，`Result(value=123)` 被拒的来源。
- [OpenAI Agents SDK 官方仓库](https://github.com/openai/agents-sdk)：swarm 的继任者，工具返回用结构化输出对象另行定义，可与本页“取舍三”对照阅读。

## 与主核 / AI 的关系

主核没有“工具函数的返回值同时携带三类副作用”这一形状：命令处理函数的返回通常只决定一条回复或一个状态变更，文本、状态、角色三类效果要么由同一函数一次做完，要么拆到不同层。本页的工程启示有三条：

1. **归一化应该只有一个点。** 三条出口全部汇成同一个三字段形状，消费方才写得短。出口多而归一化点散开时，每加一种新返回值都要改所有消费方。
2. **三项独立意味着要为每项写清合并策略。** 追加、合并、覆盖的选择必须逐项明说，否则读者会默认三项同策略，在多调用场景里误判哪一项留痕。
3. **默认值即语义。** 空串、`None` 与空字典不是“还没填”的临时状态，而是“这一项不做事”的正式约定。把这一层写进文档，比在代码注释里顺带提一句更可靠。

<figure class="wiki-viz" data-viz="result-space-scale" data-kind="space-scale" data-title="聊天历史、工具结果与上下文变量三块空间随轮次的增长"></figure>
