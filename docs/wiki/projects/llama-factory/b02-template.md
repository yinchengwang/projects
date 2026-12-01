---
project: llama-factory
feature: template
title: 提示词模板
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/data/template.py
    symbols: [Template, register_template, parse_template]
  - path: src/llamafactory/data/formatter.py
    symbols: [Formatter, FunctionFormatter, ToolFormatter]
---
## 一句话职责

把统一的对话结构渲染成每个模型自己的 token 序列——包括角色标记、系统提示、工具调用格式与推理标记。

## 机制是什么

**同一个对话，不同模型要的 token 序列完全不同**：**Llama 2 用 `[INST]` / `[/INST]`，ChatML 用 `<|im_start|>user`，DeepSeek 用特殊推理标记**。**如果每个模型写一套渲染逻辑，会爆炸**。

**LlamaFactory 的做法是「模板 = 一组 Formatter + 一些元数据」**：

- **`format_user` / `format_assistant` / `format_system` / `format_function` / `format_observation` / `format_tools` / `format_prefix`**：**七种 Formatter**，**每种负责一种角色的渲染**；
- **`default_system`**：**默认系统提示**；
- **`stop_words` / `thought_words` / `tool_call_words`**：**停止词、推理标记、工具调用标记**；
- **`mm_plugin`**：**多模态插件**——**模板知道该用哪个模态处理器**。

**「Formatter 是可替换部件」是核心设计**——**换模型只需换一组 Formatter**，**渲染逻辑不变**。

**第二个要点是「一轮 vs 多轮」的编码**：**`encode_oneturn` 返回一对 (prompt_ids, response_ids)**；**`encode_multiturn` 返回多对**（**每对是一个「上文 → 回复」的训练样本**）。

**第三个要点是「推理模板（`ReasoningTemplate`）」**——**支持 `enable_thinking` / `preserve_thinking`**，**处理「思考过程」是否保留在训练数据里**。

## 怎么实现的

**`Template` 是一个 dataclass-like 类**，**字段声明就是模板的全部规格**。

**`encode_oneturn` 的实现**：

```python
def encode_oneturn(self, tokenizer, messages, system=None, tools=None):
    """Return a single pair of token ids representing prompt and response respectively."""
    encoded_messages = self._encode(tokenizer, messages, system, tools)
    prompt_ids = []
    for encoded_ids in encoded_messages[:-1]:
        prompt_ids += encoded_ids
    response_ids = encoded_messages[-1]
    return prompt_ids, response_ids
```

**「除了最后一条都是 prompt，最后一条是 response」**——**简洁而明确**。

**`encode_multiturn`**：

```python
return [(encoded_messages[i], encoded_messages[i + 1]) for i in range(0, len(encoded_messages), 2)]
```

**「两两配对」**——**第 0、1 条是一对，第 2、3 条是一对……**。**这依赖「消息数是偶数」的不变量**（**与 [b01](b01-converter.md) 的 `2T-1` 呼应**）。

**`Formatter` 基类**：

```python
class Formatter(ABC):
    slots: SLOTS = field(default_factory=list)
    tool_format: str | None = None

    @abstractmethod
    def apply(self, **kwargs) -> SLOTS:
        r"""Forms a list of slots according to the inputs to encode."""
        ...

    def extract(self, content: str) -> str | list["FunctionCall"]:
        r"""Extract a list of tuples from the response message if using tools."""
        raise NotImplementedError
```

**两个方法**：**`apply` 生成槽位**、`extract` 从回复里提取工具调用。**「渲染与解析成对」**。

**`EmptyFormatter` 的校验**：

```python
def __post_init__(self):
    has_placeholder = False
    for slot in filter(lambda s: isinstance(s, str), self.slots):
        if re.search(r"\{\{[a-zA-Z_][a-zA-Z0-9_]*\}\}", slot):
            has_placeholder = True
    if has_placeholder:
        raise ValueError("Empty formatter should not contain any placeholder.")
```

**「空 Formatter 不该有占位符」——构造时校验**。**这与主核的「配置自洽性检查」是同一纪律**。

**`register_template` 是注册表入口**——**与 converter 的注册表同构**。

## 关键取舍

**源码事实：** `src/llamafactory/data/template.py`（2795 行）定义 `class Template`（字段 `format_user` / `format_assistant` / `format_system` / `format_function` / `format_observation` / `format_tools` / `format_prefix` / `default_system` / `stop_words` / `thought_words` / `tool_call_words` / `efficient_eos` / `replace_eos` / `enable_thinking` / `preserve_thinking` / `mm_plugin`，方法 `encode_oneturn` / `encode_multiturn` / `extract_tool` / `get_stop_token_ids`）、`register_template` / `parse_template`；多个模型模板类 `Glm5NextTemplate` / `MossVLTemplate` / `Llama2Template` / `ReasoningTemplate` / `Qwen38ReasoningTemplate` / `Glm47ReasoningTemplate`。

**源码事实：** `src/llamafactory/data/formatter.py`（159 行）定义 `Formatter(ABC)`（`apply` 抽象方法生成 SLOTS、`extract` 提取工具调用）、`EmptyFormatter`（`__post_init__` 校验「Empty formatter should not contain any placeholder.」）、`StringFormatter` / `FunctionFormatter` / `ToolFormatter`。

**架构推论：** 「模板 = Formatter 集合 + 元数据」是**「把差异收敛到可替换部件」**。**这与 Megatron 的子模块规格、PG 的 AM 框架是同一族抽象**。

**架构推论：** 「渲染与解析成对（`apply` / `extract`）」是**「协议要双向」**。**这与 TE 的 key 构造与解析成对是同一纪律**。

**架构推论：** 「多轮编码两两配对」是**「不变量驱动的简洁实现」**。**依赖「消息数为偶数」，**与 converter 的 `2T-1` 是同一个不变量的不同表述**。

**架构推论：** 「构造时校验占位符」是**「配置自洽性前置」**。**这与主核的「配置依赖显式校验」一致**。

**而有一处主核明显更强：「模板选择要能被记录与解释」。** **PG 的 `EXPLAIN` 会说明用了哪个索引，LlamaFactory 的模板是按模型名自动选的，**但「这条样本用了哪个模板渲染」没有对外记录**。

对 agent 工程最直接的价值有五条。其一，**「模板 = 可替换部件集合」**：agent 的系统提示与工具格式要按模型切换。其二，**「渲染与解析成对」**：agent 的输出格式要有对应的解析器。其三，**「构造时校验配置自洽」**：agent 的模板加载要校验。其四，**「不变量驱动实现」**：agent 的多轮对话要明确不变量。其五，**「格式选择要能被记录」**：agent 要记录用了哪个模板。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/data/template.py` | `Template` | 模板（七种 Formatter + 元数据） |
| `src/llamafactory/data/template.py` | `encode_oneturn` / `encode_multiturn` | 一轮与多轮编码 |
| `src/llamafactory/data/template.py` | `register_template` / `parse_template` | 模板注册表 |
| `src/llamafactory/data/template.py` | `ReasoningTemplate` 等 | 各模型专用模板 |
| `src/llamafactory/data/formatter.py` | `Formatter` | 渲染与解析基类 |
| `src/llamafactory/data/formatter.py` | `EmptyFormatter` / `StringFormatter` | 空与字符串格式化器 |
| `src/llamafactory/data/formatter.py` | `FunctionFormatter` / `ToolFormatter` | 函数与工具调用格式化器 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/data/template.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/data/template.py)
- [ChatML 格式说明](https://cookbook.openai.com/examples/chat_finetuning_instructions)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

LlamaFactory 的模板系统与主核（多模态数据库内核）在「**同一个逻辑结构要按目标格式渲染出不同的物理序列**」这个问题上同构——**而 PG 的协议输出层是这个问题的经典实现**。

**「模板 = Formatter 集合」在主核里有极其精确的对应：PostgreSQL 的 `RowDescription` 与 `DataRow` 协议消息。** **同一个查询结果（内部是 `TupleTableSlot`），**按文本协议还是二进制协议输出，**由不同的输出函数决定**——**「一个内部表示，多种外部渲染」**。

**「渲染与解析成对（apply / extract）」在主核里有精确对应：PG 的类型输入/输出函数（`typinput` / `typoutput`）。** **每种类型注册一对函数**，`timestamp_out` 与 `timestamp_in` 互为逆——**「双向协议要成对维护」**。

**「多轮编码两两配对」在主核里有精确对应：PG 的 `tuple` 与 `slot` 的对齐。** **一个逻辑行在不同层有不同表示，**但「行数与顺序」是不变量**。

**「构造时校验占位符」在主核里有精确对应：PG 的 `CREATE TYPE` 时的函数签名校验。** **PG 在创建类型时会检查 `input`/`output` 函数是否存在且签名正确**——**「注册时校验，而非使用时报错」**。

**「模板选择要能被记录」在主核里有精确对应：PG 的 `pg_settings` 记录当前生效的参数值。** **用户能查「现在用的是哪个设置」**；**LlamaFactory 没有「这条样本用了哪个模板」的记录**。

**对 agent 的启示非常直接**：**agent 的提示词模板（system prompt + 工具定义 + 少样本示例）是「拼装出来的」**——**「最终用了哪个模板、渲染出了什么」必须能被 dump**——**否则 agent 行为不对时无法排查**。

对 agent 工程最直接的价值有五条。其一，**「模板 = 可替换部件集合」**：agent 的系统提示与工具格式要按模型切换。其二，**「渲染与解析成对」**：agent 的输出格式要有对应的解析器。其三，**「构造时校验配置自洽」**：agent 的模板加载要校验。其四，**「不变量驱动实现」**：agent 的多轮对话要明确不变量。其五，**「最终装配结果要可 dump」**：agent 的提示词模板要能检查。**
