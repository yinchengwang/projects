---
project: swe-agent
page_type: overview
display_name: SWE-agent
repo: https://github.com/SWE-agent/SWE-agent
license: MIT
language: Python
stars: 20885
stars_as_of: 2026-11-29
refs:
  - path: sweagent/agent/agents.py
    symbols: [DefaultAgent, step, forward, forward_with_handling, handle_action, handle_submission]
  - path: sweagent/tools/tools.py
    symbols: [ToolConfig, ToolHandler, should_block_action]
  - path: sweagent/environment/swe_env.py
    symbols: [SWEEnv, communicate, reset]
  - path: sweagent/agent/history_processors.py
    symbols: [LastNObservations, ClosedWindowHistoryProcessor, CacheControlHistoryProcessor]
  - path: sweagent/run/run_batch.py
    symbols: [RunBatch, main_multi_worker, should_skip]
---
## 一句话职责

开源的软件工程 agent：让语言模型在真实 shell 环境里反复「提出动作—观察结果」，最终交出一份可评测的代码补丁。

## 机制是什么

**swe-agent 的核心不是检索，而是「Agent Computer Interface」**：把模型的文本输出翻译成环境里的 bash 命令，再把命令输出观察喂回模型，直到模型调用 `submit`。

**第一层是 `DefaultAgent` 主循环**：`step()` 依次做「查询模型 → 解析动作 → 执行动作 → 写 history → 写 trajectory」；`run()` 只是 `while not step_output.done: step(); save_trajectory()`。**动作执行不是直接 `subprocess`**：`handle_action()` 先过 `should_block_action()` 封禁检查，再用 `guard_multiline_input()` 把多行命令包成 heredoc，最后走 `SWEEnv.communicate()` 在 SWE-ReX 的持久 bash 会话里执行。

**第二个独有面是「错误分层处理」**：`forward_with_handling()` 把错误分成两类——可重查的（`FormatError`、`_BlockedActionError`、`BashIncorrectSyntaxError` 等，最多 `max_requeries` 次）与致命的（上下文超限、成本超限、环境异常，统一 `attempt_autosubmission_after_error()` 尽力提交已有补丁）。**「失败也要尽量留下可评分的产物」是一等设计目标**。

**第三个独有面是「命令即工具」**：`ToolConfig.commands` 把 YAML/bundle 里的命令定义编译成 `Command`，既能变成 function-calling schema（`get_function_calling_tool()`），也能用 `invoke_format` 把结构化参数还原成 shell 字符串；解析家族（`ThoughtActionParser` / `FunctionCallingParser` / `JsonParser` 等 11 种）统一产出 `(thought, action)`。

**第四个独有面是「重试与评审」**：`RetryAgent` 多次求解，`ScoreRetryLoop` 用另一个模型打分、`ChooserRetryLoop` 用 chooser 优选，按 `cost_limit` / `max_attempts` 停机。

## 怎么实现的

本文按 **5 个机制域、共 10 篇机制页**组织：

**A 主循环与运行编排（2 篇）**、**B 命令解析与工具（2 篇）**、**C 环境与模型抽象（2 篇）**、**D 历史与上下文（2 篇）**、**E 配置与批处理（2 篇）**。

**A 组讲「一次尝试如何跑完」。** `a01-agent-loop.md` 讲 `DefaultAgent.step/forward/handle_action/handle_submission` 的完整调用链、三个内部异常令牌 `RETRY_WITH_OUTPUT_TOKEN` / `RETRY_WITHOUT_OUTPUT_TOKEN` / `EXIT_FORFEIT_TOKEN`，以及超时中断与连续超时计数。`a02-retry-review.md` 讲 `RetryAgent._next_attempt()` 的 `env.hard_reset()`、`_setup_agent()` 的预算裁剪，以及 `ScoreRetryLoop.get_best()`「同分取 API 调用更少者」与 `ChooserRetryLoop` 的 preselector 两级筛选。

**B 组讲「模型文本如何变成安全的 shell 命令」。** `b01-command-parsing.md` 讲 11 种 parser 的 `type` 判别器与 `ParseFunction` 联合类型、反引号代码块栈解析、`view_range` 校验、必须恰好一次 tool call 的约束。`b02-tool-handler.md` 讲 `Bundle.validate_tools()` 的 YAML 装载、`ToolConfig.commands` 的重名检测、`should_block_action()` 的三段拦截（`blocklist` / `blocklist_standalone` / `block_unless_regex`）与 `_guard_multiline_input()` 的 heredoc 保护。

**C 组讲「环境怎么隔离、模型怎么限流」。** `c01-swe-env.md` 讲 `SWEEnv.from_config()`、`start/reset/hard_reset` 三层复位、`_get_git_reset_commands()` 的六步清理，以及 Docker/local 由 SWE-ReX `get_deployment()` 统一抽象。`c02-model-abstraction.md` 讲 `LiteLLMModel._single_query()` 的 token 计数与上下文检查、`GLOBAL_STATS_LOCK` 保护跨实例总成本、`choose_api_key_by_thread` 的线程绑定以保持 prompt cache。

**D 组讲「上下文有限时怎么不爆」。** `d01-history-processors.md` 讲 `LastNObservations` 的 `polling` 对齐、`_get_omit_indices()`「永不删第一条观察」、`ClosedWindowHistoryProcessor` 的倒序文件窗口去重、`CacheControlHistoryProcessor` 的 Anthropic 缓存标记。`d02-templates-context.md` 讲 `TemplateConfig` 的所有 message 模板、观察三分支截断（空/超限/正常）、错误模板注入与 `{{command_docs}}` 的来源。

**E 组讲「规模化运行」。** `e01-config-cli.md` 讲 `BasicCLI.get_config()` 的四步合并、`AutoCorrectSuggestion`、`_convert_path_to_abspath()` 的配置根。`e02-batch-trajectory.md` 讲 `ThreadPoolExecutor` 多 worker、`should_skip()` 断点续跑、`_filter_batch_items()` 的 filter/slice/shuffle，以及 `trajectory` / `history` / `info` 三份数据的落盘边界。

## 关键取舍

**源码事实：** `sweagent/agent/agents.py`（1294 行）的 `DefaultAgent.run()` 只有 `while not step_output.done: step_output = self.step(); self.save_trajectory()`；`forward_with_handling()`（1106–1218 行）把 `FormatError`/`_BlockedActionError`/`BashIncorrectSyntaxError` 归为 requery，把 `ContextWindowExceededError`/`CostLimitExceededError`/`SwerexException` 归为 `handle_error_with_autosubmission()`；`attempt_autosubmission_after_error()` 在环境已死时还会从上一步 trajectory 的 `state["diff"]` 取补丁（836–845 行）。`sweagent/tools/tools.py` 的 `should_block_action()`（353–367 行）用 `startswith` / 精确匹配 / 正则三段拦截。`sweagent/agent/history_processors.py` 的 `_get_omit_indices()`（147–155 行）注释明确写着「We never remove the first observation, as it is the instance template」。

**架构推论：** 「失败也提交」把 agent 的终态从「成功/失败」改成「有补丁/无补丁」，**让下游评测永远有输入**。

**架构推论：** 「重查不进 history」——`get_model_requery_history()` 的 docstring 说错误记录「not part of the history (but they are saved in the trajectory)」，**history 是给模型看的干净视图，trajectory 是给人看的完整审计**。

**架构推论：** 「命令即工具」让同一份 bundle 同时服务文本解析与 function calling，但 `invoke_format` 的字符串拼装也意味着 shell 转义必须由 `_should_quote()` 逐参数保证。

**架构推论：** 「配置即 Pydantic 模型」让 YAML/CLI/env 三种来源收敛到同一校验器，代价是 union 类型报错冗长（`_VALIDATION_ERROR_HELP_TEXT` 专门解释这一点）。

**而有一处主核明显更强：「失败原因与能力边界的可观测性」。** swe-agent 用 `exit_status` 字符串和日志表达停机原因；主核 `engine/db/include/db.h` 用一组语义化的 `DB_E_*` 返回码（`DB_E_IO`/`DB_E_NOSPACE`/`DB_E_CORRUPT`/`DB_E_PARSE`/`DB_E_TXN`/`DB_E_INVAL`/`DB_E_NOTFOUND`/`DB_E_NOTSUP`）作为唯一公共 API `db_exec()` 的契约，**调用方可以分支处理每一类失败**；`DB_E_NOTSUP` 还显式表达「能力协商失败，不许悄悄改道」。swe-agent 的 `exit_status` 更像事后标签，缺少这种调用时强制。

对 agent 工程的五条启示：其一，**终态要可消费**——失败时也尽量产出可评测工件。其二，**模型视图与审计视图要分离**——history 干净、trajectory 完整。其三，**外部命令要有显式拦截层**——不能只靠提示词。其四，**上下文压缩要保留锚点**——第一条观察永不删。其五，**错误类型要可分支**——像 `DB_E_*` 一样给每个失败类一个可判别的契约。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/agents.py` | `DefaultAgent` | 单实例主循环（1294 行） |
| `sweagent/agent/agents.py` | `forward_with_handling` | 错误分层重查/自动提交 |
| `sweagent/agent/reviewer.py` | `ScoreRetryLoop` / `ChooserRetryLoop` | 重试预算与最佳补丁选择 |
| `sweagent/tools/parsing.py` | `ParseFunction` | 11 种输出解析器的联合类型 |
| `sweagent/tools/tools.py` | `ToolHandler.should_block_action` | shell 命令三段拦截 |
| `sweagent/environment/swe_env.py` | `SWEEnv` | 沙箱会话与仓库复位 |
| `sweagent/agent/models.py` | `LiteLLMModel` | 模型网关与成本闸门 |
| `sweagent/agent/history_processors.py` | `LastNObservations` | 观察历史有损压缩 |
| `sweagent/run/common.py` | `BasicCLI` | YAML/CLI/env 配置合并 |
| `sweagent/run/run_batch.py` | `RunBatch` | 多实例并行与断点续跑 |

## 参考

- [SWE-agent 源码仓库](https://github.com/SWE-agent/SWE-agent)
- [SWE-agent 官方文档](https://swe-agent.com/latest/)
- [SWE-bench：评测软件工程 agent 的基准](https://www.swebench.com/)
- [LiteLLM 文档](https://docs.litellm.ai/)

## 与主核 / AI 的关系

swe-agent 与主核（多模态数据库内核 `engine/db/`）在「**如何让一个有状态的会话在有限资源下可靠地推进到终态**」这个问题上给出同构但成熟度不同的答案。

**其一，会话状态视图分离。** `DefaultAgent.messages` 经 history processors 过滤后才是模型输入，`get_trajectory_data()` 却把完整的 `history` + `trajectory` + `info` 都落盘。主核里对应的是 `mvcc_visible()`（`engine/db/src/txn/mvcc.h`）的快照视图与物理多版本堆的分野——**「给观察者看的版本」与「实际存的版本」不是一回事**。

**其二，错误契约。** swe-agent 用 `exit_status` 字符串加日志表达停机；主核 `engine/db/include/db.h` 的 `db_exec()` 统一返回 `DB_E_*`（`DB_E_IO`/`DB_E_NOSPACE`/`DB_E_TXN`/`DB_E_NOTSUP`）。**「错误要能被分支处理」在主核是 API 契约，在 swe-agent 是事后标签**。

**其三，资源闸门。** swe-agent 用 `GLOBAL_STATS_LOCK` 保护跨实例 `GLOBAL_STATS.total_cost`，`per_instance_cost_limit` / `total_cost_limit` 会在 `_update_stats()` 里抛异常停机；主核 `engine/db/src/common/latch.h` 的 `latch_lock()` / `latch_unlock()` 是全局可重入互斥量，`pager.c` 的 buffer pool 是 Clock 置换。**两者都把「共享资源必须串行化」写进基础设施层**。

**其四，重启与恢复。** `SWEEnv.hard_reset()` = `close()` + `start()`，`_get_git_reset_commands()` 六步把仓库拉回 `base_commit`；主核 `engine/db/src/wal/recovery.c` 做分析/重放/回滚，`wal_group.c` 做 group commit。**「把系统恢复到一个已知基线」是两者的共同语言**。

**其五，能力协商。** swe-agent 的 `LiteLLMModel.__init__` 会检查 `supports_function_calling()`，不支持时只告警并提示换 parser；主核 `DB_E_NOTSUP` 明确表示「这张表/这个索引没这个能力」且不许悄悄改道。**主核把「不支持」做成硬约束，swe-agent 还停留在软提示**。

**但有一处主核明显更强：「操作的可观测性与可分支性」。** 主核有 `db_exec()` 的 `DB_E_*` 返回码、`pager_get` 的页读计数口径（见 `engine/db/src/storage/pager.h`）、`mvcc_visible()` 的可见性契约；swe-agent 的 agent 只能在 `exit_status` 里写 `exit_cost` / `exit_context` / `exit_environment_error`，**调用方拿到的是字符串而不是结构化的失败类别**，也没有等价的「解释这次执行路径」的机制。

**对 AI 工程，swe-agent 的十个机制直接可用。** 其一，**终态要可消费**：失败时也尽力产出补丁。其二，**模型视图与审计视图分离**：history 干净、trajectory 完整。其三，**外部命令要有显式拦截层**：blocklist 三段拦截。其四，**上下文压缩保留锚点**：第一条观察永不删。其五，**错误类型可分支**：像 `DB_E_*` 那样定义失败契约。其六，**成本闸门下沉到基础设施**：`GLOBAL_STATS_LOCK` + 限额异常。其七，**重试预算显式化**：`cost_limit` / `max_attempts` / `min_budget_for_new_attempt`。其八，**选优要可解释**：`ScoreRetryLoop.get_best()` 记录 scores 与 chosen_idx。其九，**配置单一来源**：Pydantic 模型统一 YAML/CLI/env。其十，**断点续跑靠终态标签**：`should_skip()` 读 `.traj` 的 `exit_status` 决定是否跳过。
