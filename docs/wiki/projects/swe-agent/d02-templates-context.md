---
project: swe-agent
feature: templates-context
title: 模板驱动与观察截断
page_type: feature
schema_version: 1
refs:
  - path: sweagent/agent/agents.py
    symbols: [TemplateConfig, add_system_message_to_history, add_step_to_history, get_model_requery_history, max_observation_length]
---
## 一句话职责

用 Jinja 模板集中定义所有发给模型的消息，并在写入 history 前对观察做空值/截断/正常三分支处理。

## 机制是什么

**`TemplateConfig` 的 docstring 说它「defines almost all message templates that are formatted by the agent and sent to the LM」**。所有模板字段以 `_template` 结尾：
- `system_template` / `instance_template`——初始消息；
- `next_step_template`（默认 `"Observation: {{observation}}"`）；
- `next_step_truncated_observation_template`——截断模板；
- `next_step_no_output_template`——空输出模板（默认回退到 `next_step_template`）；
- `strategy_template` / `demonstration_template`；
- `shell_check_error_template` / `command_cancelled_timeout_template`——错误模板。

**「模板即协议」**：`TemplateConfig.model_post_init()` 把 `next_step_no_output_template is None` 时回退到 `next_step_template`；`validate_template_jinja_syntax` 遍历所有以 `_template` 结尾的字段调 `_warn_probably_wrong_jinja_syntax()`——**配置加载期就检查 Jinja 语法**。`warnings()` 还会警告演示与 `put_demos_in_history` 冲突、system/instance 模板为空。

**截断是字符数而非 token 数**：`max_observation_length: int = 100_000`，docstring 明说「measured in characters, i.e., as `len(observation)`」。

## 怎么实现的

**`add_system_message_to_history()`（608–615 行）**：
```python
system_msg = Template(self.templates.system_template).render(**self._get_format_dict())
self._append_history({"role": "system", "content": system_msg,
                      "agent": self.name, "message_type": "system_prompt"})
```

**`_get_format_dict()`（658–673 行）**是模板变量的单一来源：`command_docs=self.tools.config.command_docs`、`**self.tools.config.env_variables`、`problem_statement=...`、`repo=self._env.repo.repo_name if ... else ""`、`**self._problem_statement.get_extra_fields()`。**`{{command_docs}}` 来自 `ToolConfig.model_post_init()` 的 `generate_command_docs()`**——工具定义自动进入系统提示。

**`add_step_to_history()`（714–746 行）**的三分支：
```python
elided_chars = 0
if step.observation.strip() == "":
    templates = [self.templates.next_step_no_output_template]
elif len(step.observation) > self.templates.max_observation_length:
    templates = [self.templates.next_step_truncated_observation_template]
    elided_chars = len(step.observation) - self.templates.max_observation_length
else:
    templates = [self.templates.next_step_template]
self._add_templated_messages_to_history(
    templates, observation=step.observation, elided_chars=elided_chars,
    max_observation_length=self.templates.max_observation_length,
    tool_call_ids=step.tool_call_ids, **step.state)
```
截断模板原文会提示模型「use head/tail/grep/redirect the output to a file. Do not use interactive pagers」——**用提示词引导模型产出更短的输出**。

**`_add_templated_messages_to_history()`（675–712 行）**把模板列表逐个渲染后 `"\n".join`，写入 `role=user`、`message_type=observation` 的条目；若 `tool_call_ids` 存在则断言长度为 1，把 role 改成 `"tool"` 并附 `tool_call_ids`。**注释解释了为什么关闭日志高亮**：「some inputs can lead to a complete cross-thread freeze in the agent」（issue #901）。

**演示处理**：`_add_demonstration_to_history()`（622–656 行）从 `.yaml`/`.json` 读 `["history"]`；`put_demos_in_history=True` 时逐条加入并打 `is_demo=True`（跳过 system），否则把所有非 system 的 content 拼接后用 `demonstration_template` 渲染成单条 message。

**`get_model_requery_history()`（789–821 行）**把错误模板渲染后拼成 `self.messages + [assistant output, user error_template]`。**错误模板也走同一套 `_get_format_dict()`**，所以错误提示能引用 `{{command_docs}}`、环境变量等。

**`add_instance_template_to_history()`（748–760 行）**断言 `history[-1]["role"] == "system" or is_demo`，然后渲染 `instance_template`（可追加 `strategy_template`）。**这是 history processor「永不删第一条观察」的原因**。

## 关键取舍

**源码事实：** `sweagent/agent/agents.py` 的 `TemplateConfig`（60–146 行）docstring 说「defines almost all message templates that are formatted by the agent and sent to the LM」；`max_observation_length = 100_000` 的 docstring 说「measured in characters, i.e., as `len(observation)`」；`validate_template_jinja_syntax()`（127–133 行）遍历 `_template` 字段；`_get_format_dict()`（658–673 行）注入 `command_docs` / env_variables / problem_statement / repo / extra_fields；`add_step_to_history()`（729–746 行）三分支模板；截断模板原文（69–74 行）含「use head/tail/grep/redirect the output to a file. Do not use interactive pagers」；`_add_templated_messages_to_history()`（699–712 行）注释指向 issue #901 的 cross-thread freeze；`get_model_requery_history()`（789–821 行）用临时 history 重查。

**架构推论：** 「所有提示集中在 TemplateConfig」让提示工程可配置化，与外部工具文档自动同步。

**架构推论：** 「按字符数截断」简单确定但跨模型不一致（token/字符比例因模型而异）。

**架构推论：** 「截断模板给建议」把超限从单纯裁剪变成行为引导。

**架构推论：** 「演示两种注入模式」支持少样本示例作为单条消息或多轮历史，适配不同模型。

**而有一处主核明显更强：「配置来源的可追踪性」。** 主核 `engine/db` 的 `engine/db/src/common/config.h` 集中定义所有魔法数字，`engine/db/include/db.h` 暴露唯一公共 API；swe-agent 的 `TemplateConfig` 虽然集中，但 `_get_format_dict()` 把 `tools.config.env_variables`、`problem_statement.get_extra_fields()` 等多个来源合并进同一 namespace，**变量冲突时没有显式的来源标注或优先级契约**。

对 agent 工程的五条启示：其一，**提示词集中配置**，不要散落在代码字符串里。其二，**工具文档自动注入**，避免工具变更与提示词脱节。其三，**截断要给模型可操作的建议**，而不只是裁剪。其四，**错误模板复用同一变量字典**，保持消息风格一致。其五，**演示注入模式可配置**，适配不同上下文预算。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/agents.py` | `TemplateConfig` | 全部消息模板的配置模型 |
| `sweagent/agent/agents.py` | `max_observation_length` | 观察截断阈值（100000 字符） |
| `sweagent/agent/agents.py` | `add_system_message_to_history` | 系统消息渲染 |
| `sweagent/agent/agents.py` | `add_step_to_history` | 观察三分支模板选择 |
| `sweagent/agent/agents.py` | `get_model_requery_history` | 错误模板注入重查 |
| `sweagent/agent/agents.py` | `_get_format_dict` | 模板变量单一来源 |

## 参考

- [SWE-agent 源码：agents.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/agents.py)
- [Jinja2 模板文档](https://jinja.palletsprojects.com/)
- [SWE-agent 配置教程](https://swe-agent.com/latest/usage/cl_tutorial/)

## 与主核 / AI 的关系

模板与上下文处理层和主核（多模态数据库内核 `engine/db/`）在「**如何把外部输入规范化成内部可消费形式**」这个问题上同构。

**`TemplateConfig` 对应主核 `engine/db/src/common/config.h`**：两者把散落的魔法值集中到一个定义点。主核集中的是页大小/WAL 参数等数值常量，swe-agent 集中的是所有消息模板——**「单一定义源」是共同纪律**。

**`_get_format_dict()` 注入 `command_docs` 对应主核 `engine/db/src/spi/registry.c/h` 的注册表驱动**：`generate_command_docs()` 从实际加载的工具生成文档，注册表把实际加载的 AM 暴露给 planner——**「能力描述来自实际注册的实现」**。

**「观察三分支截断」对应主核 `engine/db/src/storage/blob.c/h` 的大值处理**：大对象不进普通值层，用引用/分帧；超限观察不进普通 history，用摘要模板替代。

**「错误模板重查」对应主核 `engine/db/src/wal/recovery.c` 的故障处理**：不同错误走不同恢复模板/流程，`shell_check_error_template` / `command_cancelled_timeout_template` 是提示词层的「恢复过程」。

**「演示两种注入模式」对应主核 `engine/db/src/query/parser.c/h` 的多种解析入口**：同一份信息可以按单条或多条组织，调用方按场景选择。

**但有一处主核明显更强：「配置来源的可追踪性」。** 主核 `engine/db/src/common/config.h` 的每个常量都在头文件里有确定位置，`engine/db/include/db.h` 的公共 API 有注释；swe-agent 的 `_get_format_dict()` 用 `**kwargs` 合并多个来源，`get_extra_fields()` 的键可能覆盖 `problem_statement` 或 env_variables，**没有显式的键冲突检测或来源标注**。

**对 AI 工程，本页五条启示。** 其一，**所有提示集中为配置对象**，支持版本化与审阅。其二，**工具文档从注册工具自动生成**。其三，**截断/超限时给模型可操作建议**。其四，**错误提示复用同一模板变量空间**，风格一致。其五，**模板键冲突要显式检测**，避免 `extra_fields` 静默覆盖核心变量。
