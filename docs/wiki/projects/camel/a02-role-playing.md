---
project: camel
feature: role-playing
title: 双角色扮演会话
page_type: feature
schema_version: 1
refs:
  - path: camel/societies/role_playing.py
    symbols: [RolePlaying, step, _reduce_message_options, _init_agents, _init_critic]
  - path: camel/generators.py
    symbols: [SystemMessageGenerator, from_dict]
---
## 一句话职责

`RolePlaying` 把两个 `ChatAgent` 配对成「用户—助手」对话：先按角色与任务生成各自的系统消息，再在每一轮 `step()` 里依次驱动 user agent 与 assistant agent 各走一步，从而把「角色扮演」变成可循环的两跳消息流。

## 机制是什么

`camel/societies/role_playing.py`（853 行）的 `class RolePlaying` 是 CAMEL 最具标志性的抽象。构造函数签名很有代表性：`assistant_role_name`、`user_role_name` 是必填位置参数，其余全是关键字参数——`task_prompt=""`、`with_task_specify=True`、`with_task_planner=False`、`with_critic_in_the_loop=False`、`critic_role_name="critic"` 等。也就是说，**默认行为就是「两个角色 + 一个被自动具体化的任务」**，批评者与规划者是可选插件。

初始化顺序由源码固定：`_init_specified_task_prompt(...)` → `_init_planned_task_prompt(...)` → `SystemMessageGenerator(task_type=self.task_type, ...)` → `_get_sys_message_info(...)` → `_init_agents(...)` → `_init_critic(...)`。

`_init_specified_task_prompt` 的 docstring 说得很清楚：「Use a task specify agent to generate a specified task prompt. Generated specified task prompt will be used to replace original task prompt.」——用 `TaskSpecifyAgent.run(self.task_prompt, meta_dict=...)` 的返回值**替换**原始任务。`_init_planned_task_prompt` 则不替换，而是把 `TaskPlannerAgent.run(...)` 的结果**追加**成 `f"{self.task_prompt}\n{self.planned_task_prompt}"`。全局 `model` 参数若有，会注入到这些辅助 agent 的 kwargs 中（仅在未显式给出 `model` 时）。

系统消息来自 `camel/generators.py` 的 `SystemMessageGenerator`：`_get_sys_message_info` 先造 `sys_msg_meta_dicts = [dict(task=self.task_prompt) for _ in range(2)]`，在 `AI_SOCIETY` / `MISALIGNMENT` 两种 task type 下补上 `assistant_role` / `user_role`，再 `from_dicts(...)` 一次生成两条消息。`SystemMessageGenerator.from_dict` 会先 `validate_meta_dict_keys(meta_dict)`——**meta dict 的键必须是 prompt 模板里实际出现的占位符**，否则 `ValueError`。

## 怎么实现的

`RolePlaying.step(assistant_msg)` 返回 `Tuple[ChatAgentResponse, ChatAgentResponse]`，是两个 response 而不是一个。流程严格是两跳：

1. `user_response = self.user_agent.step(assistant_msg)`；若 `user_response.terminated or user_response.msgs is None`，立即返回一对「空的 assistant response + 带终止信息的 user response」。
2. `user_msg = self._reduce_message_options(user_response.msgs)`——从多条候选中选一条。
3. **多响应补丁**：源码注释解释「ChatAgent.step automatically saves the response to memory only when a single message is returned. When multi-response support is enabled (n > 1), it is the caller's responsibility to record the selected message.」因此 `if self._is_multi_response(self.user_agent): self.user_agent.record_message(user_msg)`。
4. `assistant_response = self.assistant_agent.step(user_msg)`，同样检查 terminated / msgs。
5. 再 `_reduce_message_options(assistant_response.msgs)`，对 assistant agent 做同样的 `record_message` 补丁。
6. 返回 `(ChatAgentResponse(msgs=[assistant_msg], ...), ChatAgentResponse(msgs=[user_msg], ...))`。

`astep` 是逐行对应的异步版本，只是把 `.step(...)` 换成 `await ....astep(...)`，并保留同样的多响应 `record_message` 补丁。这个补丁是本页最值得记的实现细节：**框架把「选择哪条候选」的决定权留给调用方，但负责把选择结果写回记忆**，避免记忆里出现「模型生成了却没被选中的消息」这种幽灵记录。

`_init_agents` 还处理了「外部传入 agent」的情形：若传入的 `assistant_agent` / `user_agent` 已有 `output_language`、`stop_event` 属性且本轮显式给了值，会覆盖它们；若它们没有 system message，则回退到 `init_*_sys_msg`，都没有就抛 `ValueError("Assistant system message cannot be None")`。**既有注入又有回退**——这是它以「现成 agent 优先、缺失部分补齐」的方式支持自定义编排。

## 关键取舍

**源码事实：** `camel/societies/role_playing.py`（853 行）定义 `class RolePlaying`；docstring「Role playing between two agents」；`step()` 依次执行 `user_response = self.user_agent.step(assistant_msg)` 与 `assistant_response = self.assistant_agent.step(user_msg)`；源码注释原文「To prevent recording missing messages: ChatAgent.step automatically saves the response to memory only when a single message is returned.」；`_get_sys_message_info` 调 `sys_msg_generator.from_dicts(...)`，`from_dict` 在 `camel/generators.py` 里先 `validate_meta_dict_keys(meta_dict)`。

**架构推论：** 「一轮 = 两跳」把多角色协作压缩成确定性的消息传递序列，**比自由协商更容易调试与复现**。

**架构推论：** 「任务具体化替换 + 规划追加」是两种不同语义——`TaskSpecifyAgent` 改写 prompt，`TaskPlannerAgent` 扩展 prompt，**分工写死在初始化顺序里**。

**架构推论：** 「多响应时由调用方补记」是框架与用户在记忆一致性上的责任切分——**框架保证选中项入账，但不替用户选**。

**架构推论：** 「外部 agent 优先、属性覆盖 + 系统消息回退」让 `RolePlaying` 可嵌入已有编排，**代价是 agent 配置来源变多变复杂**。

而有一处主核明显更强：**「数据来源与配置来源可查询」**。`RolePlaying` 的 `task_prompt` 到底是原始值、`TaskSpecifyAgent` 的替换值还是 `TaskPlannerAgent` 的追加值，只能靠读代码推断；对照 `engine/db/` 的 `pg_settings.source`（能查到配置来自 `default` / `ALTER SYSTEM` / 启动参数）与 catalog 的表定义单一来源，**主核把「这个值从哪来」做成了系统表的一列**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/societies/role_playing.py` | `RolePlaying` | 双角色会话编排类 |
| `camel/societies/role_playing.py` | `step` | 一轮两跳：user.step → assistant.step |
| `camel/societies/role_playing.py` | `_init_agents` | 创建/接入两个 ChatAgent 并注入模型与系统消息 |
| `camel/societies/role_playing.py` | `_init_critic` | 可选批评者初始化 |
| `camel/societies/role_playing.py` | `_reduce_message_options` | 多响应候选选择 |
| `camel/generators.py` | `SystemMessageGenerator` / `from_dict` | 从模板+meta dict 生成系统消息 |

## 参考

- [CAMEL 论文（arXiv:2303.17760）](https://arxiv.org/abs/2303.17760)
- [CAMEL RolePlaying 源码](https://github.com/camel-ai/camel/blob/master/camel/societies/role_playing.py)
- [CAMEL 文档：Role Playing](https://docs.camel-ai.org/key_modules/societies.html)

## 与主核 / AI 的关系

`RolePlaying` 的「两个 agent 轮转 + 任务预处理 + 可选 critic」，与主核 `engine/db/` 的「一条 SQL 穿过 lexer→parser→binder→planner→executor」在**阶段化流水线**上同构：每一阶段有明确输入/输出，上一阶段的产物是下一阶段的输入。

**对照一：`sys_msg_meta_dicts` 与 binder 的 schema 解析。** `SystemMessageGenerator.validate_meta_dict_keys` 拒绝模板里不存在的键，等价于 binder 查 catalog 时拒绝不存在的列名——**「模板/表结构的键集合是硬契约」**。PG 用 `pg_attribute` 让这份契约可查询，CAMEL 的 `key_words` 只在运行时抛异常。**启示：agent 的提示词变量集合应该像 schema 一样可枚举、可校验**。

**对照二：`task_prompt` 被替换/追加与 `pg_settings.source`。** `TaskSpecifyAgent.run` 的返回值直接替换 `self.task_prompt`，`TaskPlannerAgent.run` 的返回值追加；最终值来源有三条路径，但对象上没有记录「当前值来自哪一步」。**对照主核的 `pg_settings.source`**：每个配置值都带来源标签。**启示：agent 的关键配置（任务、角色、模型）应当保留来源链**。

**对照三：两跳轮转与二阶段提交/事务生命周期。** `step()` 里 user 先走、assistant 后走，任一跳 terminated 就返回部分结果；这类似事务里「一步失败保留已完成步骤的信息」的处理，但 CAMEL 返回的是两个 `ChatAgentResponse` 而非显式的状态机。**对照 `engine/db/src/txn/txn.c` 的状态与 `mvcc.c` 的 `xmin`/`xmax`**：数据库把每一步的可见性后果写进 tuple 头。**启示：多 agent 轮转要有显式的步骤状态与回滚语义**，否则一旦中途失败，记忆里留下什么全靠约定。

**对照四：`record_message` 补丁与 WAL 的「先写日志再改页」。** 多响应时框架负责补记选中消息，本质上是「决定发生后必须落账」；`engine/db/docs/DESIGN.md` 明确「任何一次修改，都必须先 `wal_append` 再改页」。**启示：agent 的选择一旦影响后续上下文，就必须先入账再继续**——CAMEL 这笔账是补记的，顺序上晚于选择，仍有窗口不一致。

**对照五：`critic` 可选与 `CHECK` 约束。** `with_critic_in_the_loop=False` 默认关闭批评者，相当于默认不开启外部校验；PG 的约束是默认开启、违反即拒绝。**启示：关键正确性检查不应当默认关闭**，agent 系统至少应把「是否启用 critic」作为可观测配置暴露出来。

对 agent 工程最直接的价值有五条。其一，**角色名与任务分开传参**，让同一任务可换角色复用。其二，**任务具体化与规划是两个不同阶段**，可独立开关。其三，**系统消息从模板+meta dict 生成并校验键**，把 prompt 变成结构化契约。其四，**多响应时框架补记选中项**，避免记忆与决策脱节。其五，**「配置来源链」与「步骤状态可回滚」是主核领先的方向**，agent 编排应当向 `pg_settings.source` 与事务状态机学习。
