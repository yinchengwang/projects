---
project: swe-agent
feature: agent-loop
title: 动作观察主循环
page_type: feature
schema_version: 1
refs:
  - path: sweagent/agent/agents.py
    symbols: [DefaultAgent, step, forward, forward_with_handling, handle_action, handle_submission, max_requeries]
---
## 一句话职责

把模型的单次输出变成一条真实 shell 命令并执行，把观察写回 history 与 trajectory，直到提交补丁或命中停机条件。

## 机制是什么

**`DefaultAgent` 的 docstring 说得很直白**：「The agent handles the behaviour of the model and how it interacts with the environment. To run the agent, either call `self.run` or `self.setup` and then `self.step` in a loop.」

`run()` 本身只有几行：
```python
self.setup(env=env, problem_statement=problem_statement, output_dir=output_dir)
self._chook.on_run_start()
step_output = StepOutput()
while not step_output.done:
    step_output = self.step()
    self.save_trajectory()
self._chook.on_run_done(trajectory=self.trajectory, info=self.info)
```
**「主循环是显式的 while，不是回调驱动」**——每一步都落盘一次 trajectory，崩溃时至少保留已完成步骤。

**`step()` 是七件事的编排**：`on_step_start()` → `forward_with_handling(self.messages)` → `add_step_to_history(step_output)` → 更新 `info`（submission / exit_status / edited_files30/50/70 / model_stats）→ `add_step_to_trajectory()` → `on_step_done()`。注意参数传的是 `self.messages`——**history 处理器链在这里生效**。

**真正干活的是 `forward()`**：先查总执行时间 `self._total_execution_time > self.tools.config.total_execution_timeout` 就抛 `_TotalExecutionTimeExceeded()`；然后可选 `self._action_sampler.get_action()`（轨迹采样器）或直接 `self.model.query(history)`；把 `output["message"]` 记为 `step.output`，`self.tools.parse_actions(output)` 拆成 `thought/action`；记录 `thinking_blocks` / `tool_calls` / `tool_call_ids`；最后 `return self.handle_action(step)`。**每一步的中间状态都挂在同一个 `StepOutput` 上**——因为异常处理需要它们来渲染重查模板。

## 怎么实现的

**`handle_action()` 的执行顺序（源码 936–1004 行）**：

1. `if self.tools.should_block_action(step.action): raise _BlockedActionError()`——**封禁检查在一切之前**；
2. `step.action.strip() == "exit"` 直接置 `done=True`、`exit_status="exit_command"`，并调 `tools.get_state(env)`；
3. `run_action = self.tools.guard_multiline_input(step.action).strip()`——多行命令包 heredoc；
4. `step.observation = self._env.communicate(input=run_action, timeout=execution_timeout, check="raise" if _always_require_zero_exit_code else "ignore")`；
5. 捕获 `CommandTimeoutError`：`_n_consecutive_timeouts += 1`，达到 `max_consecutive_execution_timeouts`（默认 3）就抛；否则 `self._env.interrupt_session()` 打断会话，把 `command_cancelled_timeout_template` 渲染成观察；
6. 成功后清零连续超时计数，`on_action_executed()`，`step.state = self.tools.get_state(env=self._env)`；
7. **三个控制令牌检查**：`RETRY_WITH_OUTPUT_TOKEN` → `_RetryWithOutput()`（带输出重查）、`RETRY_WITHOUT_OUTPUT_TOKEN` → `_RetryWithoutOutput()`（不带输出重查）、`EXIT_FORFEIT_TOKEN` → `_ExitForfeit()`；
8. `return self.handle_submission(step)`。

**`handle_submission()`** 检查观察里是否有 `<<SWE_AGENT_SUBMISSION>>`（由 `tools.check_for_submission_cmd()` 判定），然后 `self._env.read_file("/root/model.patch", encoding="utf-8", errors="backslashreplace")`，非空则写 `step.submission`、`step.exit_status="submitted"`、`step.done=True`。**提交内容不是模型直接给的，而是从环境里的 patch 文件读回来的**——这是「模型只能改环境，不能自称完成」的关键约束。

**`forward_with_handling()` 的错误分层（1106–1218 行）**是可重查与致命两类：

- **可重查**：`FormatError`（用 `tools.format_error_template`）、`_BlockedActionError`（用 `filter.blocklist_error_template`）、`BashIncorrectSyntaxError`（用 `shell_check_error_template`）、`_RetryWithOutput`（用 `next_step_template`）、`ContentPolicyViolationError`（直接重采样）。每次 `n_format_fails += 1`，`while n_format_fails < self.max_requeries`（默认 3）。
- **致命**：`_ExitForfeit` / `_TotalExecutionTimeExceeded` / `CommandTimeoutError` / `ContextWindowExceededError` / `CostLimitExceededError` / `RetryError` / `SwerexException` / `RuntimeError` / 兜底 `Exception` 全部走 `handle_error_with_autosubmission(exit_status, message)`，即 `attempt_autosubmission_after_error()`。

**`get_model_requery_history()` 的 docstring 是关键设计声明**：「If the model is able to correct itself, the records of the mistakes will not be part of the history (but they are saved in the trajectory).」它返回 `self.messages + [assistant output, user error_template]`——**用临时 history 重问，错了就丢掉**。

**`attempt_autosubmission_after_error()`** 先 `is_alive(timeout=10)`：若环境已死，从上一步 `self.trajectory[-1]["state"]["diff"]` 取补丁（注释明说 "Maybe we can take a 'diff' that was saved for a previous step"）；否则手动执行 `git add -A && git diff --cached > /root/model.patch`，再 `handle_submission(step, observation="", force_submission=True)`。**「失败也要留下补丁」是硬要求**。

## 关键取舍

**源码事实：** `sweagent/agent/agents.py`（1294 行）`handle_action()`（936–1004 行）先 `should_block_action()`，再 `guard_multiline_input()`，再 `_env.communicate()`；`CommandTimeoutError` 分支累加 `_n_consecutive_timeouts`，达到 `tools.config.max_consecutive_execution_timeouts` 就抛，否则 `interrupt_session()` 并渲染 `command_cancelled_timeout_template`。`RETRY_WITH_OUTPUT_TOKEN = "###SWE-AGENT-RETRY-WITH-OUTPUT###"` 等三个令牌定义在 219–221 行。`get_model_requery_history()`（789–821 行）docstring 明写错误记录「not part of the history (but they are saved in the trajectory)」。`handle_submission()`（870–905 行）从 `/root/model.patch` 读回提交内容。`attempt_autosubmission_after_error()`（823–868 行）在环境死亡时回退到上一步 `state["diff"]`。`max_requeries` 默认 3（451 行）。

**架构推论：** 「先封禁再执行」把安全策略放在了唯一执行入口，模型无法绕过。

**架构推论：** 「提交从环境读回」避免模型自称成功，把「是否真的改了代码」变成文件系统事实。

**架构推论：** 「重查不进 history」让模型看到的是干净视图，错误只进审计轨迹。

**架构推论：** 「连续超时才退出」容忍偶发慢命令，但用计数防止死循环。

**而有一处主核明显更强：「失败返回值的结构化程度」。** swe-agent 用 `exit_status` 字符串（`exit_cost` / `exit_context` / `exit_error` 等）表达停机原因；主核 `engine/db/include/db.h` 的 `db_exec()` 返回 `DB_E_IO` / `DB_E_NOSPACE` / `DB_E_TXN` / `DB_E_NOTSUP` 等 `DB_E_*` 枚举，**调用方可以直接分支判断错误类别并决定回滚还是重试**，swe-agent 的调用方只能做字符串比较。

对 agent 工程的五条启示：其一，**执行入口要唯一且前置检查**——封禁/配额都放在 `handle_action()` 之前。其二，**「完成」必须由外部工件证明**——从环境读 patch 而非信模型自述。其三，**错误纠正记录要与模型视图分离**——重查用临时 history。其四，**致命错误也要尽力产出可评测工件**——自动提交兜底。其五，**失败类别要是可判别的类型**——参照 `DB_E_*` 设计 `exit_status` 枚举。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/agents.py` | `DefaultAgent.step` | 单步编排（history + trajectory + info） |
| `sweagent/agent/agents.py` | `forward` | 模型查询 → 解析 → 执行 |
| `sweagent/agent/agents.py` | `forward_with_handling` | 可重查/致命错误分层 |
| `sweagent/agent/agents.py` | `handle_action` | 封禁检查、超时中断、令牌检查 |
| `sweagent/agent/agents.py` | `handle_submission` | 从 `/root/model.patch` 读回补丁 |
| `sweagent/agent/agents.py` | `get_model_requery_history` | 临时 history 重查（不写回正式 history） |
| `sweagent/agent/agents.py` | `attempt_autosubmission_after_error` | 致命错误时的自动提交兜底 |
| `sweagent/agent/agents.py` | `max_requeries` | 默认 3 次重查上限 |

## 参考

- [SWE-agent 源码：agents.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/agents.py)
- [SWE-agent 文档：Agent 配置](https://swe-agent.com/latest/config/)
- [SWE-bench 评测说明](https://www.swebench.com/)

## 与主核 / AI 的关系

动作/观察主循环与主核（多模态数据库内核 `engine/db/`）在「**一次有状态的推进如何保证可恢复、可审计**」这个问题上同构。

**「主循环每步落盘 trajectory」对应主核的 `wal.c`（`engine/db/src/wal/`）**。主核 `wal.c/h` 负责日志的 append / 截断 / 扫描，`recovery.c/h` 做分析 / 重放 / 回滚——**两者都把「每步写一条持久记录」当作可靠性的基础**。区别是主核的 WAL 有 group commit（`wal_group.c`）把多次事务共享一次 fsync，swe-agent 是每步直接 `write_text()` 重写整个 `.traj` 文件。

**「先封禁再执行」对应主核的 `DB_E_NOTSUP` 能力协商**。`engine/db/include/db.h` 的注释说 `DB_E_NOTSUP` 是「操作不支持（能力协商：这张表/这个索引没这个能力）」，并且「不能悄悄跑到别处去」——**swe-agent 的 `should_block_action()` 是同类纪律的执行侧版本**。

**「提交从环境读回」对应主核的 `pager_get()` → `buffer pool` 视图**。`engine/db/src/storage/pager.h` 的 `pager_get()` 拿到的是页帧（PageFrame），调用方操作的是页缓存中的真实内容，不是自造的表示——**证据必须来自被管理的对象本身**。

**「连续超时计数」对应主核的 `latch_lock()` / `latch_unlock()`（`engine/db/src/common/latch.h`）的死锁防范**：两者都在防止「一次卡住拖死整个会话」，只是一个按时间计数、一个按锁协议。

**「重查不进 history」对应主核的 `mvcc_visible()`（`engine/db/src/txn/mvcc.h`）的快照视图**：模型看到的是过滤后的快照，磁盘上仍保留完整版本。

**但有一处主核明显更强：「恢复的原子性与代价」。** 主核 `wal_group.c` 的 `wal_group_durable()` 给出明确的 group commit 协议和测试注入点，`wal.c` 的 append/截断有 crc 校验（`engine/db/src/common/crc.c/h`）；swe-agent 的 `save_trajectory()` 是 `self.traj_path.write_text(json.dumps(data, indent=2))`，**没有原子写、没有校验、崩溃时可能留下半截 JSON**。

**对 agent 工程，本页的五条启示最直接。** 其一，**执行入口唯一化**：所有 shell 命令必须经过同一函数，封禁/超时/审计才有保证。其二，**完成 externality**：提交工件必须从被操作的环境读回。其三，**纠正记录与推理视图分离**：错误重查用临时 history。其四，**兜底提交**：致命错误也要尽力留下可评分产物。其五，**落盘要原子**：参照 WAL 的 append + crc，避免 `.traj` 写成半截。
