---
project: camel
feature: tool-calling
title: 函数工具与 Function Calling
page_type: feature
schema_version: 1
refs:
  - path: camel/toolkits/function_tool.py
    symbols: [FunctionTool, get_openai_tool_schema, synthesize_openai_tool_schema, validate_openai_tool_schema]
  - path: camel/toolkits/base.py
    symbols: [BaseToolkit, get_tools, RegisteredAgentToolkit]
  - path: camel/messages/func_message.py
    symbols: [FunctionCallingMessage, to_openai_message]
---
## 一句话职责

`FunctionTool` 把任意 Python 可调用对象包装成「可被 OpenAI 模型调用的工具」：自动从签名与 docstring 推出 JSON Schema、可选地用辅助模型合成 schema 或合成输出、执行时做参数强制转换与异常归一；`BaseToolkit` 再把一组方法批量收集成工具集合。

## 机制是什么

`camel/toolkits/function_tool.py`（1209 行）的 `class FunctionTool` docstring 开门见山：「An abstraction of a function that OpenAI chat models can call. ... By default, the tool schema will be parsed from the func, or you can provide a user-defined tool schema to override.」四个可选能力都体现在构造参数里：

- `openai_tool_schema`：手写 schema 覆盖自动推导；
- `synthesize_schema` + `synthesize_schema_model` + `synthesize_schema_max_retries`：schema 校验失败时**让一个 LLM 反向合成 schema**；
- `synthesize_output` + `synthesize_output_model` + `synthesize_output_format`：执行后用模型把原始返回值**合成成结构化输出**。

构造函数的真实流程：`self.openai_tool_schema = openai_tool_schema or get_openai_tool_schema(func)`；随后若 `synthesize_output` 打开但没给模型，就 `ModelFactory.create(model_platform=ModelPlatformType.DEFAULT, model_type=ModelType.DEFAULT)` 并 `logger.warning("Warning: No synthesize_output_model provided. ...")`——**边兜底边警告**。`synthesize_output_format` 的默认推导很有巧思：`return_annotation = inspect.signature(self.func).return_annotation`，若它是 `BaseModel` 子类就直接拿来当输出格式。

`synthesize_schema` 打开时更激进：若用户同时给了 `openai_tool_schema`，先警告「The user-defined OpenAI tool schema will be overridden by the schema assistant model.」，再 `schema = self.synthesize_openai_tool_schema(synthesize_schema_max_retries)`；合成失败则 `raise ValueError(f"Failed to synthesize a valid schema for {self.func.__name__}.")`——**宁可不注册，也不注册坏 schema**。

`camel/toolkits/base.py`（165 行）的 `class BaseToolkit(metaclass=AgentOpsMeta)` 有两个工程化设计：其一，`__init_subclass__` 遍历 `cls.__dict__` 里所有不以 `__` 开头的可调用属性，跳过带 `_manual_timeout` 标记的、跳过签名里已有 `timeout` 参数的，其余通通 `setattr(cls, attr_name, with_timeout(attr_value))`——**子类方法自动获得超时保护**；其二，`get_tools()` 是抽象方法，子类必须显式实现（`raise NotImplementedError("Subclasses must implement this method.")`）。`class RegisteredAgentToolkit` 是 mixin：「The ChatAgent will check if a toolkit has this mixin and automatically register itself.」——**让工具能反过来持有 agent 引用**。

## 怎么实现的

`validate_openai_tool_schema(openai_tool_schema)` 是这套机制的门禁，四步检查：`if not openai_tool_schema["type"]: raise ValueError("miss `type` in tool schema.")`；`function.description` 缺失时**只警告不报错**（原文「This may affect the quality of tool calling.」）；`parameters` 交给 `JSONValidator.check_schema(parameters)` 校验 JSON Schema 合法性，`SchemaError` 原样上抛；最后遍历 `parameters["properties"]`，每个参数缺 `description` 也**只警告**。**分界线很清楚：结构错（缺 type、非法 JSON Schema）硬失败，质量差（缺描述）软警告**。

`get_openai_tool_schema()` 的实现是一行：`self.validate_openai_tool_schema(self.openai_tool_schema); return self.openai_tool_schema`——**每次读取都重新校验**，所以 `set_openai_tool_schema` 之后读到的一定是校验过的。`get_openai_function_schema()` 取 `["function"]` 子字典，`get_function_name()` 取 `["function"]["name"]`，全都先过同一个校验。

`__call__(*args, **kwargs)` 是执行侧：若 `synthesize_output` 打开则直接走 `synthesize_execution_output(args, kwargs)`；否则先 `_coerce_arguments(self.func, args, kwargs)`——**把 dict 参数强制转成签名声明的 Pydantic 模型**（注释举例 `List[TodoItem]`），失败则 `raise ValueError(f"Argument coercion for function {self.func.__name__} failed. Error: {e}")`；再 `result = self.func(*args, **kwargs)`，异常时把 `args=` / `kwargs=` 拼进错误信息再抛 `ValueError`；若结果是 coroutine 且当前已有运行中的事件循环，则走专门的执行路径（模块顶部有 `_run_async_in_persistent_loop` 处理这类场景）。`is_async` property 用 `inspect.iscoroutinefunction(inspect.unwrap(self.func))`——**先 `unwrap` 再判断，能正确识别被装饰器包住的异步函数**。

执行结果进入对话的路径由 `camel/messages/func_message.py` 的 `FunctionCallingMessage.to_openai_message(role_at_backend)` 收口：`ASSISTANT` → 发出调用、`FUNCTION` → 返回结果；`ChatAgent._execute_tool` 里 `tool = self._internal_tools.get(func_name)` 查表、`raw_result = tool(**args)` 调用，异常时**不抛而是转成 `f"Tool execution failed: {error_msg}"` 字符串结果**——两层错误处理的分工是：**`FunctionTool` 抛（让问题在注册/开发期暴露），`ChatAgent` 兜（让运行期一次失败不毁整轮）**。

## 关键取舍

**源码事实：** `camel/toolkits/function_tool.py`（1209 行）`FunctionTool.__init__` 用 `self.openai_tool_schema = openai_tool_schema or get_openai_tool_schema(func)`；`synthesize_schema` 分支原文警告「The user-defined OpenAI tool schema will be overridden by the schema assistant model.」，失败抛 `Failed to synthesize a valid schema for ...`；`validate_openai_tool_schema` 中缺 `type` 抛 `ValueError`、缺 description 只 `warnings.warn`、`JSONValidator.check_schema(parameters)`；`__call__` 调 `_coerce_arguments` 后 `self.func(*args, **kwargs)`；`camel/toolkits/base.py`（165 行）`__init_subclass__` 用 `with_timeout(attr_value)` 给子类方法自动加超时。

**架构推论：** 「schema 从签名+docstring 自动推导、可覆盖、可由 LLM 合成」是**三层递进的能力**：零配置可用、手工可精调、失败可自愈。

**架构推论：** 「校验分级」是**把「一定不能错」与「最好别太差」分开**——结构硬失败让调用必然失败的错在注册期暴露，描述缺失只影响模型选择质量。

**架构推论：** 「参数强制转换」是**在边界做类型收窄**：模型给的总是 JSON dict，函数要的是 Python 类型，转换点唯一。

**架构推论：** 「工具执行异常在 agent 层转字符串」与「在工具层抛异常」并存，是**开发期严格 / 运行期宽容的分层**。

而有一处主核明显更强：**「类型约束在数据层强制，而非在调用点猜测」**。CAMEL 靠 `_coerce_arguments` 在运行期尝试把 dict 转成 Pydantic 模型，转换失败才发现不匹配；对照 `engine/db/` 的 `storage/value.c` 与 tuple 的 `null bitmap` + 变长偏移数组——**主核的值类型在校验期就确定，写进页布局，读取时必须依赖 schema 解码**（`DESIGN.md` 明确「解码必须依赖 schema，tuple 自身不自描述」）。**agent 的工具参数同理：应当在 schema 注册时就完成类型绑定与校验，而不是每次调用时再试**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/toolkits/function_tool.py` | `FunctionTool` | Python 可调用对象→工具包装 |
| `camel/toolkits/function_tool.py` | `validate_openai_tool_schema` | 结构硬校验 + 描述软警告 |
| `camel/toolkits/function_tool.py` | `get_openai_tool_schema` | 每次读取都重新校验 |
| `camel/toolkits/function_tool.py` | `synthesize_openai_tool_schema` | 用辅助模型合成 schema |
| `camel/toolkits/base.py` | `BaseToolkit` | 工具集合基类，子类方法自动加超时 |
| `camel/toolkits/base.py` | `get_tools` / `RegisteredAgentToolkit` | 批量收集工具 / 反向持有 agent |
| `camel/messages/func_message.py` | `FunctionCallingMessage` | 工具调用与结果的消息载体 |

## 参考

- [OpenAI Function Calling 指南](https://platform.openai.com/docs/guides/function-calling)
- [JSON Schema 官方文档](https://json-schema.org/understanding-json-schema/)
- [CAMEL 源码：toolkits/function_tool.py](https://github.com/camel-ai/camel/blob/master/camel/toolkits/function_tool.py)

## 与主核 / AI 的关系

工具层做的是「把外部能力变成模型可调用的结构化契约」，主核 `engine/db/` 做的是「把外部数据变成可校验的结构化记录」——**两者都在管“边界上的契约”**。

**对照一：`validate_openai_tool_schema` 与 tuple 的 `null bitmap`。** 工具 schema 缺 `type` 直接失败、缺参数描述只警告；主核 tuple 布局里 `null bitmap` 是**必须存在**的（`DESIGN.md` §3.1 原文「`null bitmap` 按列序号置位，必须存在——不能用“值为 0”表示 NULL」）。**前者区分“缺结构”与“缺质量”，后者把“可空性”做成结构的一部分**。**启示：契约里“必须有的”和“最好有的”要在校验层显式分级**，否则关键字段会被当作可选。

**对照二：`_coerce_arguments` 与 `record_decode` 依赖 schema。** CAMEL 在调用点尝试把 dict 转成 Pydantic 模型；主核在读取时必须拿 catalog 的 schema 解码（`heap_get(RID)` → `record_decode()`）。**区别：主核的解码依赖关系是设计出来的、写在文档里的；CAMEL 的转换是运行期尝试、失败才报**。**启示：参数绑定应当在注册期完成，运行期只做值传递**。

**对照三：`with_timeout` 自动注入与 `latch_lock`/`latch_unlock` 成对。** `BaseToolkit.__init_subclass__` 给所有子类方法自动加超时；`engine/db` 的纪律是「新入口必须成对 `latch_lock()` / `latch_unlock()`」。**两者都是用框架强制替代人工自觉**。**启示：凡是“每个入口都必须做”的事情，就该由基类/元类统一注入**——这是 CAMEL 做对的一处。

**对照四：`synthesize_schema` 用 LLM 合成 schema 与 `EXPLAIN` 的双份代价风险。** 让模型合成 schema 是“用不可靠组件产出契约”；`exec_explain.c` 的警告是「EXPLAIN 与执行共用同一份代价代码」以避免双源分叉。**启示：自愈式合成必须留下“这份 schema 是合成的、由哪个模型、第几次尝试”的记录**，否则契约来源不可追溯——CAMEL 这里只打了 warning。

**对照五：`ChatAgent._execute_tool` 的异常兜底与 WAL 的原子性。** 工具异常转成 `Tool execution failed: ...` 字符串，失败被吸收进对话流；主核用 WAL 保证「先 `wal_append` 再改页」，失败可回放。**CAMEL 的做法让 agent 更鲁棒，但代价是失败细节只剩自然语言**。**启示：宽容处理要与结构化错误码配对**，否则上层无法按错误类型决策。

对 agent 工程最直接的价值有五条。其一，**schema 可从签名+docstring 自动推导**，零配置就能用。其二，**校验分级：结构错硬失败、质量差软警告**。其三，**参数转换集中在唯一入口**，避免各处散落。其四，**基类统一注入超时**，比逐个入口记得加更可靠。其五，**「契约在注册期绑定、合成来源可追溯、失败要留结构化错误码」**——这三条是主核明显更强、工具层最该补的地方。
