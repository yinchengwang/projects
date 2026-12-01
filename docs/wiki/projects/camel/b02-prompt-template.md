---
project: camel
feature: prompt-template
title: 提示词模板体系
page_type: feature
schema_version: 1
refs:
  - path: camel/prompts/base.py
    symbols: [TextPrompt, key_words, format]
  - path: camel/prompts/role_description_prompt_template.py
    symbols: [RoleDescriptionPromptTemplateDict, AISocietyPromptTemplateDict]
  - path: camel/generators.py
    symbols: [SystemMessageGenerator, from_dicts]
---
## 一句话职责

CAMEL 的提示词体系把模板做成“会自检占位符的字符串子类”：`TextPrompt` 从 `{...}` 里自动提取关键词，`TextPromptDict` 按任务类型/conversation 角色索引模板，`SystemMessageGenerator` 再用 meta dict 格式化成真正的系统消息，从而让提示词成为可校验、可组合的数据。

## 机制是什么

`camel/prompts/base.py`（235 行）最关键的两处是 `return_prompt_wrapper` / `wrap_prompt_functions` 与 `@wrap_prompt_functions class TextPrompt(str)`。`TextPrompt` 继承内置 `str`，但额外有 `key_words` 属性——它调用 `get_prompt_template_key_words(self)`，从模板文本里抽出所有 `{...}` 占位符名。类装饰器 `wrap_prompt_functions` 遍历类的所有可调用属性（排除 `__init__` / `__new__` / `__str__` / `__repr__`），用 `return_prompt_wrapper` 包一层：**凡是方法返回字符串，自动转成 `TextPrompt`；返回元组则逐项转换**。这样，模板拼出来的结果仍然是模板，仍可继续 `.format()` 与检查 `key_words`。

`TextPrompt.format(*args, **kwargs)` 覆盖了 `str.format`：先 `default_kwargs = {key: '{' + f'{key}' + '}' for key in self.key_words}`，再用传入的 `kwargs` 覆盖。含义是**未提供的占位符保持原样**——这个“部分格式化”能力是模板能分阶段填充的基础。`CodePrompt(TextPrompt)` 再增加 `code_type` 等属性，用于代码类输出。

`AISocietyPromptTemplateDict`（`camel/prompts/ai_society.py`）是 `TextPromptDict` 的子类，集中定义 `GENERATE_ASSISTANTS`、`GENERATE_USERS`、`GENERATE_TASKS`、`TASK_SPECIFY_PROMPT`、`ASSISTANT_PROMPT`、`USER_PROMPT`、`CRITIC_PROMPT` 等模板。其中 `ASSISTANT_PROMPT` 原文写着「Never forget you are a {assistant_role} and I am a {user_role}. Never flip roles! Never instruct me!」，`USER_PROMPT` 写着「You should instruct me not ask me questions.」并要求任务完成时只回复 `<CAMEL_TASK_DONE>`。**这些占位符不是装饰，而是 SystemMessageGenerator 校验的键集合来源**。

`RoleDescriptionPromptTemplateDict`（59 行）展示模板的组合方式：`ROLE_DESCRIPTION_PROMPT` 描述两角色的 competencies/characteristics/duties/workflows，`ASSISTANT_PROMPT = TextPrompt(ROLE_DESCRIPTION_PROMPT + AISocietyPromptTemplateDict.ASSISTANT_PROMPT)`——**字符串相加生成新模板**，再在 `__init__` 里 `self.update({"role_description": ..., RoleType.ASSISTANT: ..., RoleType.USER: ...})`。

## 怎么实现的

`SystemMessageGenerator`（`camel/generators.py`，21 行起）在 `__init__` 里若没传 `sys_prompts`，就用 `PromptTemplateGenerator().get_system_prompt(task_type, RoleType.X)` 依次取 ASSISTANT / USER / CRITIC / EMBODIMENT 四类模板，并把它们的 `key_words` 并集存进 `self.sys_msg_meta_dict_keys`。若 `RoleType.DEFAULT` 不在字典里，补一句 `"You are a helpful assistant."`。

`validate_meta_dict_keys(meta_dict)` 的实现只有一句核心判断：`if not set(meta_dict.keys()).issubset(self.sys_msg_meta_dict_keys): raise ValueError(...)`。**传入未知的 meta key 直接失败**——这就是 RolePlaying 里 meta dict 不能随便加字段的原因。

`from_dict(meta_dict, role_tuple=("", RoleType.DEFAULT))` 先校验，再 `sys_prompt = self.sys_prompts[role_type]`，`sys_prompt = sys_prompt.format(**meta_dict)`，返回一个 `BaseMessage(role_name=role_name, role_type=role_type, meta_dict=meta_dict, content=sys_prompt)`。`from_dicts(meta_dicts, role_tuples)` 先断言两个列表长度相同，再逐个 `from_dict`。RolePlaying 的 `_get_sys_message_info` 正是用一次 `from_dicts(...)` 同时拿到 assistant 与 user 两条系统消息。

`TextPromptDict` 位于 `camel/prompts/base.py`，本质是按 key（如 `RoleType` 枚举）索引 `TextPrompt` 的字典；`PromptTemplateGenerator` 按 `task_type` 选择具体的 `TextPromptDict` 子类。于是整条链路是：**task type → 模板字典 → 角色模板 → key_words 校验 → meta dict 格式化 → BaseMessage**。每一步都保留类型信息，而不是把 prompt 当成一次性字符串。

## 关键取舍

**源码事实：** `camel/prompts/base.py`（235 行）`class TextPrompt(str)` 的 `key_words` 调 `get_prompt_template_key_words(self)`；`format()` 先为所有 `key_words` 生成 `default_kwargs` 保留未填占位符；`wrap_prompt_functions` 用 `return_prompt_wrapper` 把方法的 str 返回值转成模板；`camel/prompts/ai_society.py` 的 `ASSISTANT_PROMPT` 原文「Never flip roles! Never instruct me!」、`USER_PROMPT` 原文「You should instruct me not ask me questions.」；`camel/generators.py` 的 `SystemMessageGenerator.validate_meta_dict_keys` 用 `issubset` 判断，未知键抛 `ValueError`。

**架构推论：** 「模板即类型」让 prompt 能参与校验与组合，**比裸字符串更能防错**，代价是多一层包装与“未填占位符保留原样”的隐式行为。

**架构推论：** 「key_words 并集作为合法键集合」把模板结构提升为契约——**改模板就等于改 API**，调用方必须同步。

**架构推论：** 「部分格式化」让同一模板可分阶段填参数（先填角色、后填任务），**但也意味着忘填的占位符会带进最终 prompt**——源码没有对“剩余占位符”做最终检查。

**架构推论：** 「模板字典按 task type 索引」便于扩展新任务类型，**但 `RoleDescriptionPromptTemplateDict` 用字符串相加组合模板**，可读性不如结构化拼接——这是轻量化的代价。

而有一处主核明显更强：**「契约的执行时校验与可查询性」**。CAMEL 在 `from_dict` 时校验 meta key，但不会在最终 prompt 里检查是否仍有 `{...}` 未填；对照 `engine/db/` 的 binder 查 catalog（`DESIGN.md` §2 第 4 步「name 解析成列序号」）与 `query/parser.c` 的语法校验——**主核把“字段名是否存在、类型是否匹配”在绑定阶段一次性查清，并可通过 catalog 系统表查询**。模板占位符若也能像 catalog 字段一样被枚举与追踪，agent 提示词的可观测性会好得多。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/prompts/base.py` | `TextPrompt` | 带 `key_words` 的 str 子类，支持部分格式化 |
| `camel/prompts/base.py` | `key_words` | 提取模板中的 `{...}` 占位符 |
| `camel/prompts/base.py` | `format` | 未填占位符保留原样 |
| `camel/prompts/role_description_prompt_template.py` | `RoleDescriptionPromptTemplateDict` | 角色描述模板 + 基础模板组合 |
| `camel/prompts/ai_society.py` | `AISocietyPromptTemplateDict` | AI Society 全套模板（含 `<CAMEL_TASK_DONE>`） |
| `camel/generators.py` | `SystemMessageGenerator` / `from_dicts` | 校验 meta key 批量生成系统消息 |

## 参考

- [CAMEL 源码：prompts/base.py](https://github.com/camel-ai/camel/blob/master/camel/prompts/base.py)
- [CAMEL 源码：prompts/ai_society.py](https://github.com/camel-ai/camel/blob/master/camel/prompts/ai_society.py)
- [Python str.format 文档](https://docs.python.org/3/library/stdtypes.html#str.format)

## 与主核 / AI 的关系

提示词模板体系解决的是「让一段可变文本成为可校验的契约」，主核 `engine/db/` 解决的是「让一条可变 SQL 成为可校验的计划」——**两者核心动作相同：解析占位符/字段名，校验它是否存在，再绑定真实值**。

**对照一：`key_words` 提取与 `query/lexer.c` 的词法。** `TextPrompt` 用正则抽出 `{...}`，lexer 抽出 token 序列；`SystemMessageGenerator.validate_meta_dict_keys` 用 `issubset` 拒绝未知键，等价于 binder 在 `catalog` 里查列名，找不到就报错。**区别：PG 有 `pg_attribute`，模板体系只有运行时异常**。**启示：agent 的提示词变量集合应当可枚举、可版本化**，像 schema 一样被工具检查。

**对照二：`format` 的“未填保留”与 SQL 的参数占位。** `TextPrompt.format` 让未提供的占位符原样留存；PG 的 prepared statement 里参数有明确的位置与类型，缺参直接报错。**启示：分阶段填充模板时，应当能查出“还剩哪些未绑定”**，否则残缺 prompt 会被静默发送。

**对照三：`SystemMessageGenerator.from_dicts` 与批量绑定。** 一次 `from_dicts` 生成两条系统消息，长度不等即 `ValueError`；这对应 `DESIGN.md` 里“绑定 `BoundStmt` 一次性解析所有列”的批量语义。**启示：多角色初始化应当原子化**——要么两条消息都成功，要么都不生成。

**对照四：`RoleDescriptionPromptTemplateDict` 的字符串相加与预编译视图。** 用 `ROLE_DESCRIPTION_PROMPT + ASSISTANT_PROMPT` 组合模板，等价于把两段 SQL 片段拼起来；PG 的视图 `CREATE VIEW` 会把子查询编译成规则存进系统表，可被 `EXPLAIN` 检查。**启示：模板组合结果应当可检查、可缓存、可解释**，而不是每次临时拼接。

**对照五：`<CAMEL_TASK_DONE>` 终止标记与 `EXPLAIN ANALYZE` 的可观测性。** 框架让模型用一个字面标记表示任务完成，靠的是 prompt 约定；PG 用执行器状态与统计视图。**启示：终止条件最好同时有“协议信号”和“可查询状态”两条路径**，只靠自然语言标记容易被模型误用。

对 agent 工程最直接的价值有五条。其一，**模板是类型而非字符串**，能参与校验与组合。其二，**占位符集合即契约**，改模板等于改 API。其三，**系统消息生成前先校验键**，把 prompt 错误前移到初始化阶段。其四，**部分格式化支持分阶段填充**，便于分层构造上下文。其五，**「剩余占位符可查询、组合结果可解释」是主核领先的方向**，agent 的 prompt 组装应该向 binder + `EXPLAIN` 的思路学习。
