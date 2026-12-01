---
project: open-webui
feature: tool-calling
title: 工具调用协议净化
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/utils/tool_calling.py
    symbols: [parse_arguments, normalize_arguments, prepare_tool_call, tool_repetition_error, recover_tool_calls, add_tool_call_metadata]
---
## 一句话职责

把模型产出的「JSON / Python 字面量 / 双重编码 / Markdown 围栏」工具参数统一净化成严格 JSON 对象，并在同参连续失败两次后强制模型收尾。

## 机制是什么

**LLM 的函数调用输出并不可靠。** 它可能给合法 JSON，可能给 Python 风格的字面量（`{'x': 1}`），可能把整个对象再编码一次（字符串套字符串），可能在参数外裹一层 ```json 围栏，也可能截断成半截。`utils/tool_calling.py` 的模块 docstring 把职责划得很清楚："Pure helpers for complete argument parsing, schema normalization, explicit tool markup, and repetition checks. Callers own execution, history, and persistence."——**这里只做净化，执行与持久化归调用方**。

**核心函数 `parse_arguments(raw)` 的处理顺序**：

1. 若是字符串，先 `strip()`，再用正则 `re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', ...)` 剥掉 Markdown 围栏；
2. 先试 `json.loads(text or '{}')`——**空串当空对象**；
3. 失败则试 `ast.literal_eval(text)`，但**独立设 65,536 字符上限**，注释 "Literal recovery is bounded independently of valid JSON/code arguments."；
4. 若解出来还是字符串，再 `json.loads` 一次，**但只剥一层**——注释 "Some providers encode the entire argument object twice. Unwrap only one extra layer."；
5. 最后必须是 `dict`，否则 `raise ValueError('Tool arguments must be a JSON object.')`，并调 `_check_json_value` 递归校验。

**`_check_json_value` 的严格性**：深度超过 32 拒绝；字典键必须是字符串；float 必须 `math.isfinite`（拒绝 NaN/Infinity）；其余只允许 `str/int/float/bool/None`。**这是把「模型输出」变成「可信 JSON」的完整防线**。

## 怎么实现的

**`normalize_arguments(raw, schema)` 在解析之后做 schema 驱动的类型强制**：`_coerce` 递归遍历，遇到 `$ref` / `oneOf` / `anyOf` / `allOf` / `if` 这些「歧义联合」就**原样返回**（注释："Ambiguous unions/references must be validated without guessing which branch was intended."）——不猜分支，把验证留给工具本身。`_coerce_scalar` 会做温和转换：数字转字符串、"true"/"false" 转布尔、字符串形式的 JSON 按 schema 类型解析成 object/array/int/float。**「温和」体现在失败时原样保留，不抛异常**。

**`prepare_tool_call` 是审批前的最后一道**：它调 `parse_arguments` + `normalize_arguments`，成功则把参数重新序列化成 `json.dumps(..., ensure_ascii=False)`，若与原串不同则保留 `original_arguments`；失败则返回一条**给模型看的可操作错误**：`f'Error: {exc} Correct the arguments before retrying.'`。它还处理两个应用自注入的元数据字段：`__labels__`（UI 展示标签，校验 running/completed 两个字符串 1–120 字符）与 `__approval__`（审批标记，必须是 `{'required': bool}`），**校验后从参数中 pop 掉，写到 call 的 `display_labels` / `permission_review` 字段**。

**`add_tool_call_metadata` 是反向过程**：在请求-local schema 里注入 `__labels__` 与 `__approval__` 两个属性，并加 `display_labels` / `approval_review` 标记。**它对 schema 形态有严格前置条件**：`tool_id == 'builtin:call_tool'`、非 object 类型、或含 `$ref`/`oneOf`/`anyOf`/`allOf`/`if` 的工具一律跳过——**避免破坏复杂 schema**。注入的属性 `additionalProperties: False`，并强制进 `required` 列表。

**`recover_tool_calls(text, allowed_names)` 处理「模型把调用写成纯文本」的情况**：它认两种包装——`<tool_call>...</tool_call>` 与 `<function=name>...</function>`（后者内部可带 `<parameter=k>v</parameter>`）。**关键约束：整段文本必须「只有完整调用包装」**——任何包装外的非空文本（`if text[cursor:match.start()].strip(): return []`）或结尾残留文本都会让函数返回空列表。注释写明 "Recover a message consisting ONLY of complete call wrappers; examples and prose stay text."——**防止把示例/说明文字误当成真实调用**。名字必须在 `allowed_names` 里，参数仍走 `parse_arguments`。文本超过 65,536 字符直接返回空。

**`tool_repetition_error` 的防循环规则很精确**：只看最近两次调用（`previous_calls[-2:]`），当两次都「同键且 status 为 failed」时返回 "Error: the same tool call failed twice. Finish using the available results."。`tool_call_key` 用「解析后的参数 + `sort_keys=True` 序列化」比较，**独立于供应商生成的 call id**；docstring 特别说明 "successful polls can repeat."——**轮询类工具的成功重复是合法的，只有失败的重复才被拦截**。

**`split_tool_calls` 处理模型把多个调用拼在一个 arguments 字符串里的情况**：用 `json.JSONDecoder().raw_decode` 逐个解出完整对象，若解出多于一个就克隆原 call 并为后续调用生成新 id（`f'call_{uuid4().hex[:24]}'`）。**`final_answer_payload` 则把一次续请求的 `tool_choice` 设为 `'none'` 并追加 `FINAL_ANSWER_PROMPT`**，让模型在工具循环停止后只能基于已有结果作答。

## 关键取舍

**源码事实：** `backend/open_webui/utils/tool_calling.py`（341 行）模块 docstring 明确 "Callers own execution, history, and persistence."；`parse_arguments`（第 116 行）有 65,536 字符 literal recovery 上限与「只剥一层双重编码」；`_check_json_value`（第 145 行）设 `depth > 32` 拒绝、float 必须 finite；`_coerce`（第 183 行）对 `$ref`/`oneOf`/`anyOf`/`allOf`/`if` 原样返回；`prepare_tool_call`（第 308 行）返回可操作错误并 pop `__labels__`/`__approval__`；`recover_tool_calls`（第 249 行）docstring "Recover a message consisting ONLY of complete call wrappers; examples and prose stay text."；`tool_repetition_error`（第 299 行）docstring "Stop unchanged retries after two consecutive failures; successful polls can repeat."；`final_answer_payload`（第 335 行）设 `tool_choice='none'`。

**架构推论：** 「多层解析 + 严格校验」把不可靠的 LLM 输出当作不可信输入处理——**工具调用是攻击面，不是可信数据**。

**架构推论：** 「歧义 schema 不猜」避免在类型强制里引入错误语义——**不确定就交给下游验证**。

**架构推论：** 「文本恢复要求整段只有调用」宁可漏恢复也不误触发——**安全侧偏保守**。

**架构推论：** 「只拦失败重复、不拦成功轮询」理解真实工具语义——**防循环不能一刀切**。

**而有一处主核明显更强：「调用参数的类型校验在数据库层是强制的」。** 主核的列类型、NOT NULL、CHECK 约束在写入时拒绝非法值；open-webui 的 `normalize_arguments` 只是「温和强制」，注释明说验证留给工具本身——**「格式净化不等于语义校验」**，工具作者若忘了校验，非法参数仍可能到达执行层。

对 agent 工程最直接的价值有五条。其一，**「把模型输出当不可信输入」**：agent 的工具参数要多层解析 + 严格校验。其二，**「歧义处不猜」**：agent 的类型强制要保守。其三，**「文本恢复偏保守」**：agent 宁可漏触发不可误触发。其四，**「防循环要区分成功与失败」**：agent 的重复检测要看状态。其五，**「格式净化不等于语义校验」**：agent 的工具本身才是最终防线。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/tool_calling.py` | `parse_arguments` | JSON/字面量/围栏/双重编码解析 |
| `backend/open_webui/utils/tool_calling.py` | `_check_json_value` | 深度、键类型、有限数递归校验 |
| `backend/open_webui/utils/tool_calling.py` | `normalize_arguments` | schema 驱动的温和类型强制 |
| `backend/open_webui/utils/tool_calling.py` | `prepare_tool_call` | 审批前净化 + 元数据 pop |
| `backend/open_webui/utils/tool_calling.py` | `add_tool_call_metadata` | 注入 `__labels__`/`__approval__` |
| `backend/open_webui/utils/tool_calling.py` | `recover_tool_calls` | 纯文本调用包装恢复 |
| `backend/open_webui/utils/tool_calling.py` | `tool_repetition_error` | 同参连续失败两次拦截 |
| `backend/open_webui/utils/tool_calling.py` | `final_answer_payload` | 关工具调用强制收尾 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 工具调用源码：backend/open_webui/utils/tool_calling.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/utils/tool_calling.py)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)
- [OWASP LLM01 提示注入](https://genai.owasp.org/llm-top-10/)

## 与主核 / AI 的关系

open-webui 的工具调用净化与多模态数据库内核在「**如何把不可信输入在进入执行前变成受控结构**」这个问题上同构——而 PG 的类型系统与约束是经典答案。

**「多层解析 + 严格 JSON 校验」在主核里对应 `COPY` 的数据解析。** PG 的 `COPY` 会严格按列类型解析输入，非法值直接报错；open-webui 的 `parse_arguments` 把模型的各种输出形态归一成严格 JSON 对象——**「入口处严格解析」是共同纪律**。

**「歧义 schema 不猜」在主核里对应 `jsonb` 与 `json` 的区别。** PG 明确区分类型，不在解析时猜语义；open-webui 遇到 `$ref`/`oneOf` 原样返回——**「不确定就不要硬转」**。

**「文本恢复要求整段只有调用」在主核里对应 `pg_locks` 的精确匹配。** 主核不会把「看起来像锁」的文本当锁，open-webui 不会把示例文字当调用——**「误触发的代价高于漏触发」**。

**「只拦失败重复、不拦成功轮询」在主核里对应 MVCC 的可见性判断。** 主核区分「同一行的旧版本不可见」与「新版本可见」，open-webui 区分「失败重试要拦」与「成功轮询合法」——**「重复是否允许取决于状态」**。

**「格式净化不等于语义校验」在主核里有教科书级对应：CHECK 约束与外键。** 主核在写入时拒绝非法值与不存在的引用，open-webui 的净化只保证格式合法——**「工具参数的类型/范围/权限校验必须由工具自己完成」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「把模型输出当不可信输入」**：agent 的工具参数要多层解析 + 严格校验。其二，**「歧义处不猜」**：agent 的类型强制要保守。其三，**「文本恢复偏保守」**：agent 宁可漏触发不可误触发。其四，**「防循环要区分成功与失败」**：agent 的重复检测要看状态。其五，**「格式净化不等于语义校验」**：agent 的工具本身才是最终防线。
