---
project: sglang
feature: function-call
title: 函数调用解析器
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/function_call/function_call_parser.py
    symbols: [FunctionCallParser]
  - path: python/sglang/srt/function_call/core_types.py
    symbols: [ToolCallItem, StreamingParseResult, StructureInfo]
  - path: python/sglang/srt/function_call/parser_names.py
    symbols: [TOOL_CALL_PARSER_NAMES]
---

# 函数调用解析器

## 一句话职责

把模型吐出的「工具调用文本」解析成结构化的调用：工具名 + 参数 JSON。因为每个模型家族的格式都不一样，所以要有一族专门的检测器。

## 机制是什么

**工具调用是 LLM 与外部世界之间最不统一的一环。**

模型输出工具调用，本质上是**输出了一段文本**，而这段文本的格式由模型家族的训练决定：

- **Llama 3** 用 `{"name": ..., "parameters": {...}}` 的 JSON；
- **Hermes** 用 `<tool_call>{...}</tool_call>` 包裹；
- **Qwen** 用 `<tool_call>\n{...}\n</tool_call>`；
- **Cohere** 用 `Command: ...` 的命令式；
- **Mistral** 用 `[TOOL_CALLS]` 数组；
- **GPT-OSS** 用 harmony 格式的 `commentary` 段；
- **Pythonic** 干脆输出 Python 代码调用函数；
- **Beam**、**GLM**、**Kimi**、**Ling**…… 各有各的。

**而且这些格式还在演进**——sglang 的列表里已经有 `deepseekv31`、`deepseekv32`、`deepseekv4`、`deepseekv41` 四个 DeepSeek 版本，**说明同一家厂商每个模型版本都会改格式**。

**所以这一层的本质是「**四十多个厂商方言的解析器**」**。**这与 JSON 的「标准」形成鲜明对比——JSON 定了标准就没人改，但工具调用格式永远是厂商自定的**。

**第二个难点是「流式」**。**模型是一 token 一 token 吐出来的**，而工具调用是一个完整的 JSON 对象。**服务端必须在流式输出中，边收 token 边判断「这是普通文本还是工具调用的开始」**，并在合适的时机把完整的调用吐出去。**这要求每个解析器都是「增量式」的**——**这是与普通 JSON 解析最大的区别**。

**第三个难点是「边界判定」**。**普通文本里也可能出现 `<tool_call>` 这几个字符**（比如用户在问「怎么写 `<tool_call>`」）。**解析器要能区分「模型在调用工具」与「模型在谈论调用工具」**。

## 怎么实现的

**`parser_names.py` 是一个「依赖无关模块」，它的 docstring 解释了这个设计的动机**：

> Tool-call parser names, kept in a dependency-free module.
>
> `server_args` needs these for the `--tool-call-parser` CLI choices, and
> importing `function_call_parser` for them costs seconds (OpenAI protocol
> models -> xgrammar -> transformers -> torch.distributed). A unit test checks
> this list against `FunctionCallParser.ToolCallParserEnum`; add a name here
> when you register a parser.

**这段注释信息量极大**：

- **「导入 `function_call_parser` 要花几秒」**——因为它会连锁导入 OpenAI 协议模型 → xgrammar → transformers → torch.distributed。**这是一个「导入链太重」的真实问题**。
- **「`server_args` 需要这些名字来生成 CLI 选项」**——**而 `server_args` 是启动早期就要用的**（解析命令行参数），**那时候不该付出几秒的导入代价**。
- **「单元测试会检查这个列表与 `FunctionCallParser.ToolCallParserEnum` 一致」**——**用测试保证「依赖无关的副本」与「真正的枚举」不漂移**。

**这是一个教科书级的「避免重依赖导入」手法**：**把纯数据（名字列表）单独放在一个无依赖的模块里，重的地方照旧，但轻的地方只依赖轻的**。**代价是「同一份数据存在两处」，所以必须有测试守着**。

**`TOOL_CALL_PARSER_NAMES` 是一份四十多个名字的清单**——**这就是「四十多个厂商方言」的直接证据**。

**`ToolCallItem` 是解析结果的最小单元**：

```python
class ToolCallItem(BaseModel):
    """Simple encapsulation of the parsed ToolCall result for easier usage in streaming contexts."""

    tool_index: int
    name: Optional[str] = None
    parameters: str  # JSON string
    source_text: Optional[str] = Field(default=None, exclude=True)
```

**四个字段各有讲究**：

- **`tool_index`**：**第几个工具调用**（`n > 1` 时有多个）；
- **`name` 是 `Optional`**——**因为流式过程中，名字可能还没解析出来**（参数先到、名字后到的情况很少，但**流式解析的中途确实可能只有一半**）；
- **`parameters` 是 `str` 而不是 `dict`**——**注释明确写「JSON string」**。**这很关键**：**解析器不负责把 JSON 字符串变成对象**，只负责把「文本片段」框出来。**JSON 的合法性校验与解析留给下游**（客户端或框架）。
- **`source_text` 带 `exclude=True`**——**「从序列化中排除」**。**这个字段是「原始文本」，只在内部用（比如调试、或者重新拼接），不该出现在对外的响应里**。

**`parameters` 保持字符串还有一个理由：JSON 不完整时不能报错。** 流式解析中途拿到的参数字符串往往不是合法 JSON，**如果解析器要把它变成 dict，就必须容忍中途的非法状态**。**保持字符串让这个责任推给了下游**。

**`StreamingParseResult` 是流式解析的每步结果**：

```python
class StreamingParseResult(BaseModel):
    """Result of streaming incremental parsing."""

    normal_text: str = ""
    calls: List[ToolCallItem] = []
```

**两个字段：「普通文本」与「工具调用列表」**。**这个划分是流式工具调用的核心**——**每一步要么产出普通文本，要么产出一个（完成的）工具调用，要么两者兼有**。**「文本与调用分离」让下游能把它们路由到不同的地方**（文本直接发给用户，调用交给工具执行器）。

**注意 `calls` 的类型注解用了 `List[ToolCallItem] = []`——可变默认值在 dataclass 里是经典的坑，但 pydantic 的 BaseModel 会正确拷贝默认值**，所以这里是安全的。**「同一个写法在 dataclass 与 pydantic 里语义不同」是一个容易踩的坑**。

**`StructureInfo` 是「结构标记」的三元组**：

```python
@dataclass
class StructureInfo:
    begin: str
    end: str
    trigger: str
```

**「开始标记、结束标记、触发标记」**——**这是「用一对分隔符框出一段结构化内容」的抽象**。**大多数厂商格式都是这个模式**：`<tool_call>...</tool_call>` 的 begin/end、`[TOOL_CALLS]...[/TOOL_CALLS]` 之类。**而 `trigger` 是「什么信号触发这段结构的识别」**（比如某个前缀）。

**`_GetInfoFunc = Callable[[str], StructureInfo]` 是一个「函数别名」**：

```python
"""
Helper alias of function
Usually it is a function that takes a name string and returns a StructureInfo object,
which can be used to construct a structural_tag object
"""
_GetInfoFunc = Callable[[str], StructureInfo]
```

**「根据名字返回一个 StructureInfo」**——**这意味着每个解析器可以按模型名返回不同的分隔符**。**同一个解析器家族（同一个厂商的不同版本）通常格式相同，但有些是共用的**。

**「构造一个 structural_tag 对象」这个说法揭示了设计意图**：**「结构标签」是一个把「分隔符 + 触发条件 + 解析逻辑」打包起来的对象**。

**`FunctionCallParser` 是主类**，而 `function_call/` 目录下有四十多个 `*_detector.py` 文件——**每个厂商一个**。

**「detector」（检测器）这个命名很贴切**：**它的职责是「检测这段文本是不是工具调用」**，而不是「解析这个格式」。**「检测」与「解析」分离**，**是流式场景的必然要求**——**在流式的前半段，你只能「检测到开始了」，还不能「解析出内容」**。

## 关键取舍

**源码事实：** `parser_names.py` 的 docstring 写「`server_args` needs these for the `--tool-call-parser` CLI choices, and importing `function_call_parser` for them costs seconds (OpenAI protocol models -> xgrammar -> transformers -> torch.distributed)」，并说明「A unit test checks this list against `FunctionCallParser.ToolCallParserEnum`」。

**源码事实：** `TOOL_CALL_PARSER_NAMES` 含四十多个名字，含 `deepseekv3` / `deepseekv31` / `deepseekv32` / `deepseekv4` / `deepseekv41` 等同厂商多版本。

**源码事实：** `ToolCallItem` 是 pydantic BaseModel，字段 `tool_index` / `name`（Optional）/ `parameters`（JSON 字符串）/ `source_text`（`Field(default=None, exclude=True)`）。

**源码事实：** `StreamingParseResult` 是 BaseModel，字段 `normal_text: str = ""` 与 `calls: List[ToolCallItem] = []`。

**源码事实：** `StructureInfo` 是 dataclass，字段 `begin` / `end` / `trigger`；`_GetInfoFunc = Callable[[str], StructureInfo]`。

**架构推论：** 「依赖无关模块 + 单元测试守着两份数据」是**「重依赖隔离」的标准手法**。**CLI 参数解析必须发生在任何重依赖之前**，否则每次启动都要等几秒。**代价是「同一份列表存在两处」——所以必须有测试，否则注册了新解析器却忘了加名字，CLI 就选不到它**。

**架构推论：** 「参数保持 JSON 字符串而不是 dict」是**「把责任推给下游」**的取舍。**流式解析中途的 JSON 必然不完整**，若解析器要转成 dict，就得维护「半成品 JSON」的状态机。**保持字符串让解析器只做「框定」这一件事**——**职责单一，但下游要自己处理不合法 JSON**。

**架构推论：** 「检测」与「解析」分离是**流式约束的必然结果**。**流式的前半段只能确定「开始了」，不能确定「内容是什么」**。**如果只有一个「解析」函数，它就必须同时处理这两种状态**——**而它们的返回类型是不同的**（一个可能是「不完整」，一个是「完整」）。

**架构推论：** 「同厂商多版本各有解析器」揭示了**「格式演进是持续的，不是偶发的」**。DeepSeek 一个厂商就有四个版本的解析器。**这意味着「加一个新解析器」是常规操作而不是例外**——**所以注册机制（懒加载映射）必须足够省事**。

**架构推论：** 「同一份数据的两个副本」这个模式在数据库里也有对应：PostgreSQL 的 `pg_available_extensions` 视图与 `pg_extension` 系统表。**「有一份权威、一份给轻量调用方用、用测试保证一致」是常见的工程折中**。

对 agent 工程最直接的价值有五条。其一，**「工具调用格式永远是厂商自定的」**：agent 若要支持多个模型，**必须有一层方言适配**，不能指望统一。其二，**「依赖无关模块」**：agent 的 CLI 启动路径不该为了一个参数名列表付出重依赖的代价。其三，**「参数保持字符串」**：agent 拿到模型输出的工具参数时，**中途是不完整的 JSON**，不要急着 parse。其四，**「文本与调用分离」**：agent 的流式输出里，**文本给用户、调用给工具执行器，两者必须分开路由**。其五，**「边界判定」**：agent 的正文里若出现 `<tool_call>` 字样，**不能被误判成工具调用**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/function_call/function_call_parser.py` | `FunctionCallParser` | 解析器主类与注册入口 |
| `python/sglang/srt/function_call/core_types.py` | `ToolCallItem` | 单个工具调用的解析结果 |
| `python/sglang/srt/function_call/core_types.py` | `StreamingParseResult` | 流式解析每步的结果 |
| `python/sglang/srt/function_call/core_types.py` | `StructureInfo` | 结构标记（begin / end / trigger） |
| `python/sglang/srt/function_call/core_types.py` | `_GetInfoFunc` | 由名字取结构标记的函数别名 |
| `python/sglang/srt/function_call/parser_names.py` | `TOOL_CALL_PARSER_NAMES` | 四十多个解析器名字清单（无依赖） |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/function_call/core_types.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/function_call/core_types.py)
- [sglang 源码：python/sglang/srt/function_call/parser_names.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/function_call/parser_names.py)
- [Hugging Face：工具调用与 chat template](https://huggingface.co/docs/transformers/main_classes/chat_template)

## 与主核 / AI 的关系

sglang 的函数调用解析器与主核（多模态数据库内核）在「**同一套语义、不同方言**」这个问题上同构，而且**主核那个问题更古老、更普遍**——**这就是「方言适配层」这一模式的完整样本**。

**「方言适配层」在数据库里的形态是「SQL 方言翻译」。** 数据库的「多方言」是：同一个 SQL 标准，但 PostgreSQL 有 `RETURNING`、MySQL 有 `INSERT ... ON DUPLICATE KEY UPDATE`、SQL Server 有 `OUTPUT`。**每种方言都要一层翻译**，而翻译的产物最终归一到一个内部表示（关系代数或执行计划）。sglang 的工具调用是完全同构的：**「调用模型 A 的工具」与「调用模型 B 的工具」语义相同，但文本格式不同**，所以要有一层翻译到统一结构（`ToolCallItem`）。

**「同一份数据两个副本 + 测试守着」在数据库里是「扩展目录」机制。** PostgreSQL 的 `pg_available_extensions`（给用户看）与 `pg_extension`（已安装的）是两份数据，靠触发器与视图保持一致；sglang 的 `TOOL_CALL_PARSER_NAMES` 与 `FunctionCallParser.ToolCallParserEnum` 是同一模式。

**「参数保持字符串，不在适配层里做类型转换」在数据库里对应「适配层不做语义转换」。** 翻译方言的层只改语法形式，**不改数据的语义**。**「语义转换交给更上层」是一条分层纪律**——**一旦适配层开始做类型转换，第二个方言进来时就会发现「有些东西已经被转过了」**。

**「检测与解析分离」在数据库里对应「词法分析与语法分析分离」。** 词法分析器只负责「认出这是个字符串字面量」，语法分析器负责「它是什么表达式」。**流式场景下，词法分析器必须能对不完整的输入给出「还没完」而不报错**——**这与「检测到工具调用开始但还没解析出内容」是完全同构的**。

**「格式演进是持续的」在数据库里是「SQL 标准版本演进」。** SQL:1999、SQL:2003、SQL:2016，每次都有新特性；**而厂商还会在标准之外加方言**。sglang 的 DeepSeek 四个版本解析器是同一现象。**结论一致：适配层必须是「可增量添加」的，不能设计成一次性完成**。

**「四十多个方言」的数量差异反映了生态的成熟度。** SQL 的方言数量以十计（而且大多互相兼容）；**工具调用的方言数以四十计，且互不兼容**。**原因在于工具调用格式没有标准，只有「模型作者怎么训练就怎么定」**。**「没有标准的地方必然长出大量方言」是一条普遍规律**。

**「边界判定」在 SQL 里也有对应。** SQL 解析器要区分「字符串里的引号」与「语法里的引号」；**工具调用解析器要区分「正文里的 `<tool_call>` 字样」与「真的结构标记」**。**两者的解法都是「上下文敏感」**——但 SQL 有语言规范可依，**工具调用只能靠每个厂商的具体约定**。

对 agent 工程最直接的价值有五条。其一，**「工具调用格式永远是厂商自定的」**：agent 要支持多个模型，必须有一层方言适配，不能指望统一。其二，**「依赖无关模块」**：agent 的 CLI 启动路径不该为一份参数名列表付出重依赖代价。其三，**「参数保持字符串」**：agent 拿到模型输出的工具参数时中途是不完整 JSON，不要急着 parse。其四，**「文本与调用分离」**：agent 的流式输出里，文本给用户、调用给工具执行器，必须分开路由。其五，**「边界判定」**：agent 的正文里若出现 `<tool_call>` 字样，不能被误判成工具调用。
