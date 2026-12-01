---
project: swe-agent
feature: command-parsing
title: 模型输出解析家族
page_type: feature
schema_version: 1
refs:
  - path: sweagent/tools/parsing.py
    symbols: [AbstractParseFunction, ThoughtActionParser, FunctionCallingParser, JsonParser, ParseFunction, FormatError]
---
## 一句话职责

把模型的自由文本或 tool call 统一解析成 `(thought, action)`，并用类型化的错误信息驱动重查。

## 机制是什么

**`parsing.py` 的模块 docstring 开门见山**：「Our parsers parse output from the LM into thoughts and actions.」最基础的是 `ThoughtActionParser`——模型先讨论，再用反引号包住命令；推荐给支持 function calling 模型的则是 `FunctionCallingParser`。

**所有解析器都实现 `AbstractParseFunction` 协议**：一个 `__call__(model_response, commands, strict=False) -> tuple[str, str]` 与一个 `format_error_template` 属性（对 `error_message` 做 `textwrap.dedent`）。**错误信息也是接口的一部分**——解析器不只是拆字符串，还负责告诉模型「怎么改才对」。

**`ParseFunction` 是一个 11 成员的联合类型**（609–621 行）：
`ActionParser | ThoughtActionParser | ActionOnlyParser | XMLThoughtActionParser | XMLFunctionCallingParser | FunctionCallingParser | EditFormat | Identity | JsonParser | BashCodeBlockParser | SingleBashCodeBlockParser`。
每个类用 `type: Literal[...]` 作 pydantic 判别器——**配置文件里写 `parse_function.type: "thought_action"` 就能切换解析器**。

**解析的两条主线**：文本派（反引号/XML/JSON/bash code block）与结构化派（LiteLLM tool call）。前者从字符串里挖命令，后者从 `model_response["tool_calls"]` 读结构。

## 怎么实现的

**`ThoughtActionParser.__call__()`（133–165 行）**用一个代码块栈：
```python
code_block_pat = re.compile(r"^```(\S*)\s*\n|^```\s*$", re.MULTILINE)
stack = []
last_valid_block = None
for match in code_block_pat.finditer(model_response["message"]):
    if stack and not match.group(1):  # Closing
        start = stack.pop()
        if not stack:
            last_valid_block = (start, match)
    elif match.group(1) is not None:  # Opening
        stack.append(match)
```
**只取最后一个「未嵌套在任何块里」的代码块作为 action**。docstring 明确警告：多个无名 ``` 块时只解析第二个。found 时 `thought = message[:start] + message[end:]`，`action = message[start.end():end.start()]`；找不到抛 `FormatError("No action found in model response.")`。

**`FunctionCallingParser`（371–454 行）**要求恰好一个 tool call：
```python
tool_calls = model_response.get("tool_calls", None)
if tool_calls is None or len(tool_calls) != 1:
    error_code = "missing" if num_tools == 0 else "multiple"
    raise FunctionCallingFormatError(msg, error_code, num_tools=num_tools)
```
`_parse_tool_call()` 校验函数名存在于 `commands`、参数是合法 JSON、`required_args - values.keys()` 为空、`extra_args` 为空（忽略 `command.end_name`），再用 `Template(arg.argument_format).render(value=get_quoted_arg(...))` 逐参数渲染，最后 `command.invoke_format.format(**formatted_args).strip()`。**「结构化参数 → shell 字符串」的桥就是 `invoke_format`**。

**`XMLFunctionCallingParser` 有两个兼容映射**（263–267 行）：`execute_bash → bash`、`finish → submit`，注释「Handle different names in SWE-agent vs. SWE-gym」。还专门校验 `view_range` 必须匹配 `\[\d+,\s*\d+\]` 再 `json.loads`。

**`JsonParser.__call__()`（469–540 行）**在 `strict=False` 时遇到未知命令不报错，而是 `" ".join([name, *arguments.values()])` 裸拼；`strict=True` 才抛 `FormatError`。**非严格模式是为「模型自创命令也能跑」留的口子**。

**`BashCodeBlockParser` / `SingleBashCodeBlockParser`** 用 `re.compile(r"```bash\n(.*?)\n```", re.DOTALL)` 提取所有/恰好一个 bash 块，`thought` 用 `pattern.sub("<extracted_code_block>", message)` 占位。

**`ActionParser`** 只认第一个词是合法 command name：`action = model_response["message"].strip().split()[0]`，不在 `{command.name}` 里就 `FormatError("First word in model response is not a valid command.")`。

**`Identity`** 是 echo parser，docstring 说「does not do any parsing」。

## 关键取舍

**源码事实：** `sweagent/tools/parsing.py`（621 行）`ParseFunction` 联合类型含 11 个解析器（609–621 行），每个用 `type: Literal[...]` 判别。`ThoughtActionParser.__call__()`（149–163 行）用 `code_block_pat = re.compile(r"^```(\S*)\s*\n|^```\s*$", re.MULTILINE)` 和 stack 只取最后未嵌套代码块，docstring 警告多块场景。`FunctionCallingParser.__call__()`（441–454 行）要求 `len(tool_calls) == 1`，错误码 `missing`/`multiple`。`_parse_tool_call()`（397–439 行）校验 required/extra args、用 `invoke_format.format()` 拼命令。`XMLFunctionCallingParser.__call__()`（263–267 行）把 `execute_bash` 映射成 `bash`、`finish` 映射成 `submit`。`JsonParser`（515–520 行）非严格模式裸拼未知命令。`FormatError` / `FunctionCallingFormatError` 从 `sweagent.exceptions` 导入（47 行）。

**架构推论：** 「解析器自带错误模板」把「怎么改」的知识放在最懂格式的地方，避免主循环写一堆 if-else。

**架构推论：** 「单 tool call 约束」与 agent 的串行执行模型一致——一步只做一个动作。

**架构推论：** 「非严格 JSON 裸拼」在灵活性与安全性之间偏向灵活，风险由后续 blocklist 兜住。

**架构推论：** 「11 种解析器共存」承认模型能力参差，用配置切换而非代码分支。

**而有一处主核明显更强：「解析/编译错误的结构化定位」。** 主核 `engine/db/src/query/parser.c/h` 与 `lexer.c/h` 属于 L3 层，解析失败经 `engine/db/include/db.h` 的 `DB_E_PARSE` 返回码上抛，调用方能明确区分「语法错」与「语义错」；swe-agent 的 `FormatError` 只有一句 message，`FunctionCallingFormatError` 虽带 `error_code`/`num_tools`，但仍不是统一 API 契约的一部分。

对 agent 工程的五条启示：其一，**解析器要实现统一接口**，让配置切换零成本。其二，**错误模板当归解析器所有**——谁最懂格式谁负责教模型改。其三，**多模型兼容靠映射表**（`execute_bash→bash`），不要写死协议。其四，**严格/非严格模式显式化**，把灵活性选择交给配置。其五，**参数到命令的桥接要集中**（`invoke_format`），避免转义逻辑散落。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/tools/parsing.py` | `AbstractParseFunction` | 解析器统一协议 |
| `sweagent/tools/parsing.py` | `ThoughtActionParser` | 反引号代码块解析（栈式） |
| `sweagent/tools/parsing.py` | `FunctionCallingParser` | LiteLLM tool call（恰好一次） |
| `sweagent/tools/parsing.py` | `XMLFunctionCallingParser` | XML 工具调用 + 名称兼容映射 |
| `sweagent/tools/parsing.py` | `JsonParser` | JSON 输出（strict 双模式） |
| `sweagent/tools/parsing.py` | `ParseFunction` | 11 种解析器联合类型 |
| `sweagent/tools/parsing.py` | `FormatError` | 统一格式错误 |

## 参考

- [SWE-agent 源码：parsing.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/tools/parsing.py)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)
- [LiteLLM 工具调用文档](https://docs.litellm.ai/docs/completion/function_call)

## 与主核 / AI 的关系

解析器家族与主核（多模态数据库内核 `engine/db/`）在「**外部输入如何被翻译成内部可执行形式**」这个问题上同构。

**「parse → thought/action」对应主核 `engine/db/src/query/lexer.c/h` → `parser.c/h` → `exec.c/h` 的流水线**：SQL 文本先词法、再语法、再执行；模型文本先解析成 `(thought, action)`，再由 `ToolHandler` 拼成命令、由 `handle_action()` 执行。**两者都把「解析」与「执行」分成独立层**。

**「解析器自带 error_message」对应主核 `engine/db/include/db.h` 的 `DB_E_PARSE`**：解析失败是一个有名字、可由调用方识别的错误类别，而不是散落的日志字符串。区别在于 swe-agent 的错误模板是给模型看的提示词，主核的返回码是给程序看的契约。

**「单 tool call 约束」对应主核 `db_exec()` 的单语句入口语义**：一次调用产出一份 `Result`，动作边界清晰。

**「11 种解析器联合类型」对应主核 `engine/db/src/spi/storage_am.h` / `index_am.h` 的 SPI 抽象**：多种实现（heap AM / btree AM / blob AM）共享一套接口，调用方通过注册表（`registry.c/h`）选择实现；swe-agent 通过 `parse_function.type` 判别器选择解析器。

**「invoke_format 把参数拼回 shell」对应主核 `engine/db/src/index/btree_search.c` 的键编码**：`index_key.c/h` 把列值编码成索引键，是「逻辑值 → 物理可执行表示」的桥。

**但有一处主核明显更强：「错误的结构化定位与传播」。** 主核 `DB_E_PARSE` 是公共 API `db_exec()` 的统一返回码，L3 层的 parser/exec 与上层调用者之间有明确契约；swe-agent 的 `FormatError` 只带 message，`FunctionCallingFormatError` 带 `error_code`（missing/multiple/unexpected_arg）但仍是异常而非返回值，**调用方要靠 except 分支而非统一错误码来处理**。

**对 AI 工程，本页五条启示。** 其一，**解析层要可插拔**——用判别器 + 联合类型而非 if-else。其二，**格式错误要可自我修复**——错误模板直接告诉模型正确格式。其三，**多协议兼容用映射表**，兼容旧模型命名。其四，**结构化输出优先**——function calling 比正则挖字符串可靠。其五，**桥接逻辑（invoke_format）要唯一**——参数拼命令只在一处做，便于统一转义与审计。
