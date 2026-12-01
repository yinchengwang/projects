---
project: swe-agent
feature: retry-review
title: 重试与评审循环
page_type: feature
schema_version: 1
refs:
  - path: sweagent/agent/agents.py
    symbols: [RetryAgent, get_trajectory_data]
  - path: sweagent/agent/reviewer.py
    symbols: [ScoreRetryLoop, ChooserRetryLoop, Reviewer, retry, get_best]
---
## 一句话职责

在单个实例上多次求解，用评分模型或 chooser 选出最佳补丁，并按成本/次数预算决定何时停机。

## 机制是什么

**swe-agent 把「一次求解」与「多次求解后选优」拆成两个类**：`DefaultAgent` 跑一次，`RetryAgent` 包装多个 `DefaultAgent` 尝试。

`RetryAgent.run()` 的主循环在语义上和 `DefaultAgent.run()` 一样，但多了一层：
```python
while not step_output.done:
    step_output = self.step()
    self.save_trajectory(choose=False)
    if step_output.done:
        self._rloop.on_submit(ReviewSubmission(
            trajectory=self._agent.trajectory,
            info=self._agent.info,
            model_stats=self._agent.model.stats,
        ))
        self._finalize_agent_run()
        self.save_trajectory(choose=False)
        if self._rloop.retry():
            self._next_attempt()
            step_output.done = False
self.save_trajectory(choose=True)
```
**每次提交后都先问 `rloop.retry()`，答案为真就 `hard_reset()` 环境再来一次**。

**两种 retry loop**：`ScoreRetryLoop` 用 `Reviewer` 给每次提交打分，`ChooserRetryLoop` 用 `Chooser` 在多个提交里选最佳。`get_retry_loop_from_config()` 按配置的 `type` 判别器构造。

**`Reviewer.review()`** 的 docstring 说它「checks a single solution and tries to predict if it successfully solves the issue」。它做 `n_sample`（默认 5）次模型查询，取最后一次线上的数值（`re.findall(r"-?\d+\.?\d*", last_line)`），均值减 `failure_score_penalty`（若 exit_status 不是 `submitted`）再可选减 `std * reduce_by_std`。

**`Chooser.choose()`** 先过滤：`n_submitted = sum(s.info.get("exit_status", "") == "submitted" for s in input)`，若至少 2 个则用提交成功的，否则全量。若有 preselector 且候选 > 2，先让 preselector 缩小范围，再让 chooser 选。**两级筛选是为了控制 prompt 长度和选择噪声**。

## 怎么实现的

**`RetryAgent._setup_agent()`（303–319 行）**按 `self._i_attempt % len(self.config.agent_configs)` 轮转配置；预算裁剪很关键：
```python
remaining_budget = self.config.retry_loop.cost_limit - self._total_instance_stats.instance_cost
if remaining_budget < agent_config.model.per_instance_cost_limit:
    agent_config.model.per_instance_cost_limit = remaining_budget
```
**把总预算剩余值压进子 agent 的单实例上限**，防止一次尝试超支。

**`RetryAgent._next_attempt()`（321–326 行）**只有三行：`self._i_attempt += 1`；`self._env.hard_reset()`；`self._setup_agent()`。**环境完全重启是新尝试的前提**——不带着上一次的脏状态继续。

**`RetryAgent.step()`（328–349 行）**有 1.1 倍的容错因子：`if self._total_instance_stats.instance_cost > 1.1 * self.config.retry_loop.cost_limit > 0:` 就 `attempt_autosubmission_after_error()`。子 agent 的 `TotalCostLimitExceededError` 直接上抛，其它异常也走自动提交。注释解释 1.1 是因为「sub-agent might only catch the cost limit after attempting」。

**`RetryAgent.get_trajectory_data(choose)`（358–383 行）**先收集 `attempts = self._attempt_data`，`choose=True` 时用 `self._rloop.get_best()` 选出最佳尝试索引，把该 attempt 的数据深拷贝到顶层，并写入 `info["best_attempt_idx"]` / `info["rloop_model_stats"]` / `info["model_stats"]`（用总量覆盖）。`ChooserRetryLoop` 还会写 `info["chooser"]`。**`attempts` 保留全部，`info` 暴露最佳——两种视图并存**。

**`ScoreRetryLoop.get_best()`（647–658 行）**：
```python
scores = [r.accept for r in self._reviews]
max_indices = [i for i, s in enumerate(scores) if np.isclose(s, max_score)]
max_indices = sorted(max_indices, key=lambda i: self._submissions[i].model_stats.api_calls or float("inf"))
chosen_idx = max_indices[0]
```
**同分时取 API 调用更少者**——源码注释「If there are multiple submissions with the same score, choose the shortest one」。

**`ScoreRetryLoop.retry()`（617–645 行）**依次检查：`_total_stats.instance_cost > cost_limit > 0`、`_n_attempts >= max_attempts > 0`、`_n_accepted >= max_accepts > 0`、`remaining_budget < min_budget_for_new_attempt > 0`。**四个停机条件都是显式数字，没有隐式启发式**。

**`ChooserRetryLoop.get_best()`（548–555 行）**用了缓存：注释「Important note: This is cached. Only call this at the end.」——`_chooser_output` 一旦算出就复用。

## 关键取舍

**源码事实：** `sweagent/agent/agents.py` 的 `RetryAgent._setup_agent()`（303–319 行）把 `cost_limit - instance_cost` 压进子 agent 的 `per_instance_cost_limit`；`_next_attempt()`（321–326 行）调用 `env.hard_reset()`；`step()`（336 行）用 `1.1 * cost_limit` 容错因子；`get_trajectory_data()`（358–383 行）写 `best_attempt_idx` / `rloop_model_stats` / `chooser`。`sweagent/agent/reviewer.py` 的 `Reviewer.review()`（416–449 行）取 `n_sample`（默认 5）次评分均值，`failure_score_penalty` 惩罚非 `submitted`；`ScoreRetryLoop.get_best()`（647–658 行）同分按 `api_calls` 排序取最少者；`ChooserRetryLoop.get_best()`（548–555 行）带缓存注释。

**架构推论：** 「预算下压」把全局约束翻译成局部约束，避免子 agent 各自为政。

**架构推论：** 「每次尝试前硬重置」把多次尝试变成独立实验，避免脏状态污染评分。

**架构推论：** 「同分取调用少者」是在只有标量分数时引入 second-order 偏好——** cheaper 的等价解更优**。

**架构推论：** 「chooser 缓存」说明选优是终态操作，不能在循环里反复调用。

**而有一处主核明显更强：「多版本结果的可见性与选择契约」。** 主核 `engine/db/src/txn/mvcc.h` 的 `mvcc_visible()` 有明确的快照可见性规则，`engine/db/src/txn/vacuum.c/h` 负责版本清理；swe-agent 的 `attempts` 数组虽然保留全部尝试，但没有「哪个版本对哪个观察者可见」的契约，`info` 只是把最佳尝试复制到顶层。

对 agent 工程的五条启示：其一，**重试前必须完全重置环境**，否则尝试之间互相污染。其二，**全局预算要下压到子单元**，不能只靠事后检查。其三，**同分要有确定性的 tie-break**（调用次数、补丁长度等）。其四，**多次尝试要保留全部审计数据，同时暴露最佳视图**。其五，**选优模型的成本也要计入总预算**——`ScoreRetryLoop._total_stats` 把 `_model.stats` 加进去。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/agents.py` | `RetryAgent` | 多次尝试的外层包装 |
| `sweagent/agent/agents.py` | `get_trajectory_data` | attempts + best 双视图 |
| `sweagent/agent/reviewer.py` | `Reviewer` | 多次采样评分（n_sample=5） |
| `sweagent/agent/reviewer.py` | `ScoreRetryLoop` | 评分驱动的停机与选优 |
| `sweagent/agent/reviewer.py` | `ChooserRetryLoop` | chooser 优选（带缓存） |
| `sweagent/agent/reviewer.py` | `retry` | 四个显式停机条件 |
| `sweagent/agent/reviewer.py` | `get_best` | 最佳尝试索引 |

## 参考

- [SWE-agent 源码：reviewer.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/reviewer.py)
- [SWE-bench 论文（ICLR 2024）](https://arxiv.org/abs/2310.06770)
- [LLM-as-a-Judge 综述（arXiv:2311.05661）](https://arxiv.org/abs/2311.05661)

## 与主核 / AI 的关系

重试与评审循环与主核（多模态数据库内核 `engine/db/`）在「**多个候选版本如何取舍、何时停机**」这个问题上同构。

**「attempts 全留 + info 只暴露最佳」对应主核的多版本与快照视图**。`engine/db/src/txn/mvcc.h` 的 `mvcc_visible()` 决定某个版本对某个快照是否可见，`engine/db/src/txn/vacuum.c/h` 负责清理不再可见的版本——**swe-agent 留下全部尝试供审计，但只有 `best_attempt_idx` 指向的版本进入下游评测**。

**「预算下压」对应主核的 `wal_group.c` 的 group commit 配额思路**：`wal_group_durable(w, target)` 以目标 LSN 为统一闸门，把多个事务的持久化需求折叠成一次 fsync；`RetryAgent._setup_agent()` 把 `cost_limit` 剩余值折叠进子 agent 的 `per_instance_cost_limit`——**都是把全局资源约束折叠进局部单元**。

**「硬重置后新尝试」对应主核的 `recovery.c/h`**：分析/重放/回滚把数据库拉回一致基线，再开始新事务；`env.hard_reset()` 把容器拉回 `base_commit`。

**「四个显式停机条件」对应主核的 `DB_E_*` 返回码**：`cost_limit` / `max_attempts` / `max_accepts` / `min_budget_for_new_attempt` 是可枚举的停机原因，类似 `DB_E_NOSPACE` / `DB_E_NOTSUP` 的语义化分类。

**「同分取调用少者」对应主核 `engine/db/src/index/btree_search.c` 的确定性路径选择**：在多个可用路径里按明确规则择一，避免随机性导致不可复现。

**但有一处主核明显更强：「版本的正式可见性契约」。** 主核 `mvcc_visible()` 是一段有明确输入（快照、事务表、元组）和布尔输出的算法，`vacuum.c` 有版本回收协议；swe-agent 的 `get_trajectory_data(choose=True)` 只是 `copy.deepcopy(self._attempt_data[best_attempt_idx])` 覆盖到顶层，**没有「哪些字段来自哪个 attempt」的显式标记**，`chooser` 的评分依据也只留在 `info["chooser"]` 的字典里。

**对 AI 工程，本页五条启示尤其重要。** 其一，**选优要独立于求解**——评分/chooser 模型与 agent 分开，避免自我评判偏差。其二，**停机条件显式化**——成本、次数、接受数、最低预算四项都要可配置。其三，**选优成本计入总账**——`ScoreRetryLoop._total_stats` 包含 `_model.stats`。其四，**同分要有确定性规则**——按 `api_calls` 排序。其五，**审计视图与消费视图分离**——`attempts` 全留、`info` 暴露最佳。
