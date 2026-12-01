---
project: camel
feature: message
title: 统一消息与函数调用消息
page_type: feature
schema_version: 1
refs:
  - path: camel/messages/base.py
    symbols: [BaseMessage, make_user_message, to_openai_message, extract_text_and_code_prompts]
  - path: camel/messages/func_message.py
    symbols: [FunctionCallingMessage, to_openai_message]
---
## 一句话职责

`BaseMessage` 与 `FunctionCallingMessage` 是 CAMEL 的消息数据模型：前者统一表示文本/图像/视频等多模态消息并向 OpenAI/ShareGPT 格式转换，后者专门承载函数调用的名字、参数与结果，让工具调用像普通消息一样进入记忆与上下文。

## 机制是什么

`camel/messages/base.py`（696 行）的 `class BaseMessage` 不是 dataclass，而是一组显式字段：`role_name`、`role_type`、`meta_dict`、`content`，加上 `video_bytes`、`image_list`、`image_detail`（默认 `"auto"`）、`video_detail`（默认 `"auto"`）、`parsed`、`reasoning_content`。**角色身份与角色类型分开**：`role_name` 是「Doctor」「User」这类角色名，`role_type` 是 `RoleType.USER/ASSISTANT/SYSTEM` 这类枚举——这正是 RolePlaying 能「两个 assistant 类型角色互相对话」的基础。

构造走三个 classmethod：`make_user_message`、`make_assistant_message`、`make_system_message`。前两者把 `image_detail` / `video_detail` 经 `OpenAIVisionDetailType(...).value` 归一化后传进构造器；`make_system_message` 只接 `content`、`role_name="System"`、`meta_dict`。

`BaseMessage` 还重载了一组 Python 运算符：`__add__`（两条消息拼接 content，或消息加字符串）、`__mul__`（乘整数）、`__len__`（返回 content 长度）、`__contains__`。这些运算符全部通过 `create_new_instance(content)` 造新对象——**保持 role/meta/多模态字段不变，只换正文**，于是消息拼接不会丢掉角色与图像。

`extract_text_and_code_prompts()` 把消息正文按三反引号围栏切成 `TextPrompt` 与 `CodePrompt` 两个列表；docstring 特别注明：若围栏打开却未闭合（例如模型输出被截断），抛 `ValueError`。这是一个**对模型输出残缺的显式防御**，而不是静默把后半段当文本。

`camel/messages/func_message.py`（200 行）的 `@dataclass class FunctionCallingMessage(BaseMessage)` 增加六个字段：`func_name`、`args`、`result`、`tool_call_id`、`mask_output`、`extra_content`。其 `to_openai_message(role_at_backend)` 只接受两种角色：`ASSISTANT` → `to_openai_assistant_message()`，`FUNCTION` → `to_openai_tool_message()`，其余抛 `ValueError(f"Unsupported role: {role_at_backend}.")`。

## 怎么实现的

`BaseMessage.to_openai_message(role_at_backend)` 是一个四路分派：`SYSTEM` → `to_openai_system_message()`，`USER` → `to_openai_user_message()`，`ASSISTANT` → `to_openai_assistant_message()`，其他（包括 `FUNCTION`）抛错。**普通消息与函数调用消息在这里分道**——工具消息必须由 `FunctionCallingMessage` 处理，因为只有它知道 `func_name` 与 `tool_call_id`。

`to_openai_user_message()` 的实现展示了多模态归一化的细节：先塞一个 `{"type": "text", "text": self.content}`，再遍历 `image_list`——若是 `str` 就当 URL 生成 `{"type": "image_url", "image_url": {"url": image, "detail": self.image_detail}}`；若是 PIL `Image`，则检查 `image.format is None` 的情况（缺格式时无法编码），再走 base64 分支。`image_detail` / `video_detail` 在构造时已经被转成枚举的 `.value`，所以这里输出的一定是 OpenAI 认识的字符串。

`FunctionCallingMessage.to_openai_message` 的两分支对应工具调用的两个阶段：**assistant 角色发出调用**（携带 `func_name` + `args` + `tool_call_id`），**function 角色返回结果**（携带 `func_name` + `result`）。`mask_output` 字段与 `ChatAgent._execute_tool` 里的 `_secure_result_store` 配合：当 `mask_tool_output=True` 时，真实结果留在 agent 内部，进入消息/记忆的是占位文本——**这是工具输出脱敏在数据模型层的落点**。

`BaseMessage.from_dict`（`camel/messages/base.py` 另一处）在反序列化 ShareGPT 风格消息时会识别 `from_ == "function"` 与 `from_ == "tool"`：对前者用 `function_format.extract_function_call` 提取调用信息，并用正则 `r"<tool_call>.*?</tool_call>"` + `flags=re.DOTALL` 把调用标记从正文里清掉，注释写「remind consumers of non-considered content」，再构造 `FunctionCallingMessage`。这说明**框架认为「工具调用标记」不应残留在用户可见正文里**。

## 关键取舍

**源码事实：** `camel/messages/base.py`（696 行）`class BaseMessage` 字段含 `image_list`、`image_detail: Literal["auto","low","high"] = "auto"`、`reasoning_content`；`to_openai_message(role_at_backend)` 分派 SYSTEM/USER/ASSISTANT，其余 `raise ValueError(f"Unsupported role: {role_at_backend}.")`；`extract_text_and_code_prompts()` 的 docstring 写明未闭合代码围栏抛 `ValueError`；`camel/messages/func_message.py`（200 行）`class FunctionCallingMessage(BaseMessage)` 含 `func_name`/`args`/`result`/`tool_call_id`/`mask_output`/`extra_content`，`to_openai_message` 只接受 ASSISTANT 与 FUNCTION。

**架构推论：** 「role_name 与 role_type 分离」让同一类型角色可以有不同人格，**是多角色扮演能够成立的数据基础**。

**架构推论：** 「消息即值对象」——`__add__` / `__mul__` 都造新实例，**避免了原地修改导致的记忆污染**。

**架构推论：** 「函数调用消息与普通消息分开类」把工具协议从文本里分离出来，**代价是每次后端转换都要走分派**。

**架构推论：** 「截断代码围栏抛错」选择了 fail-fast——**宁可中断也不静默产出半截代码块**，这对需要解析代码的工具链很关键。

而有一处主核明显更强：**「值的类型与来源可查询」**。CAMEL 的 `image_list` 同时装 URL 字符串与 PIL Image，靠 `isinstance` 在转换时区分；对照 `engine/db/` 的 `storage/value.c` / `value_json.c` 与 TOAST 机制——**主核把「这个值是什么类型、是否外溢到 TOAST 页、原始页在哪」写进 tuple 布局与系统表**，可以查询与验证。CAMEL 的消息类型信息只在 Python 对象里，序列化后靠 `__class__` 字段恢复，缺少独立的类型目录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/messages/base.py` | `BaseMessage` | 统一消息数据模型（文本/图像/视频/推理） |
| `camel/messages/base.py` | `make_user_message` | 用户消息工厂，归一化 vision detail |
| `camel/messages/base.py` | `to_openai_message` | 按后端角色分派到四种 OpenAI 消息 |
| `camel/messages/base.py` | `extract_text_and_code_prompts` | 按三反引号拆分文本与代码 prompt |
| `camel/messages/func_message.py` | `FunctionCallingMessage` | 函数调用消息（名字/参数/结果/id） |
| `camel/messages/func_message.py` | `to_openai_message` | ASSISTANT/FUNCTION 两路转换 |

## 参考

- [CAMEL 源码：messages/base.py](https://github.com/camel-ai/camel/blob/master/camel/messages/base.py)
- [OpenAI Chat Completions 消息格式](https://platform.openai.com/docs/api-reference/chat/create)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

消息层解决的是「一条记录如何跨平台表达」，主核 `engine/db/` 解决的是「一条 tuple 如何跨页、跨事务表达」——两者都在做**值的统一编码与解码**。

**对照一：`role_name`/`role_type` 分离与 RID 的「值 ‖ 身份」。** `engine/db/docs/DESIGN.md` §3.2.1 强调索引 key 必须是复合键「值 ‖ RID」，否则重复值会破坏 B+tree 不变式。CAMEL 的消息同样是「正文 ‖ role_name ‖ role_type」的复合体——**身份不是正文的一部分，但决定消息如何被解释**。**启示：agent 消息的身份字段必须参与去重与检索键**，否则同名角色、同文本的消息会混淆。

**对照二：`to_openai_message` 分派与 SPI 的 AM 抽象。** `engine/db/src/spi/` 定义 `index_am.h` / `storage_am.h`，让同一逻辑操作走不同访问方法；`BaseMessage.to_openai_message` 让同一消息对象走不同后端格式。**区别：主核的 AM 是可插拔注册（`spi/registry.c`），CAMEL 的分派是硬编码 if/else**。**启示：多后端消息转换应当像 AM 一样可注册扩展**，而不是每加一家模型就改基类。

**对照三：`mask_output` 与权限视图/列级脱敏。** `FunctionCallingMessage.mask_output` 把真实结果留在 `_secure_result_store`，对外发占位符；PG 用视图与列权限实现类似边界，且 `information_schema` 能查到权限定义。**启示：脱敏规则本身要可查询**，否则调用方不知道自己看到的是不是真值。

**对照四：`extract_text_and_code_prompts` 的 fail-fast 与 `heap_get` 的裸记录断言。** 代码围栏未闭合就抛 `ValueError`，对应 `engine/db/docs/DESIGN.md` 里「存储层越界碰上层格式，单元测试（用裸记录）就会全挂」——**两层各守各的格式边界，越界即失败**。**启示：agent 的解析器要对「模型输出被截断」这种常见残缺显式报错**。

**对照五：多模态 `image_list` 与 TOAST 外溢。** 图像作为 URL 或 PIL 对象挂在消息上，转换时再编码；PG 的大字段走 TOAST 存到独立页，tuple 里只留指针。**启示：大模型输入里的图片/长上下文应当像 TOAST 一样「消息里留引用、真的载荷外置并可寻址」**，而不是把 base64 塞进消息正文。

对 agent 工程最直接的价值有五条。其一，**角色名与角色类型分离**，支撑多角色复用。其二，**消息是不可变值对象**，运算符返回新实例避免记忆污染。其三，**工具调用有独立消息类型**，协议与文本分离。其四，**解析器对截断 fail-fast**，比静默吞掉残片安全。其五，**「身份参与键、后端可注册、脱敏可查询、大载荷外置」**——这四条是主核领先、agent 框架值得借鉴的方向。
