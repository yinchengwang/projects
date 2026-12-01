---
project: camel
feature: task-datagen
title: 任务分解与推理数据生成
page_type: feature
schema_version: 1
refs:
  - path: camel/tasks/task.py
    symbols: [Task, TaskManager, decompose, compose, topological_sort]
  - path: camel/tasks/task_prompt.py
    symbols: [TASK_DECOMPOSE_PROMPT, TASK_COMPOSE_PROMPT, TASK_EVOLVE_PROMPT]
  - path: camel/datagen/cot_datagen.py
    symbols: [CoTDataGenerator, get_answer, verify_answer, binary_search_error]
---
## 一句话职责

`Task` / `TaskManager` 提供「把一个大任务拆成带依赖的子任务树、再合并结果」的数据结构与算法（含拓扑排序与依赖设置），`CoTDataGenerator` 则用「生成 agent + 验证 agent + 二分错误定位」的自举流程生产带推理链的高质量问答数据。

## 机制是什么

`camel/tasks/task.py`（772 行）的 `class Task(BaseModel)` 是全文最核心的数据结构，字段已经把「任务树」和「调度元数据」都装下了：`content`、`id`（`default_factory=lambda: str(uuid.uuid4())`）、`state: TaskState`（默认 `TaskState.FAILED`，行尾注释写着 `# TODO: Add logic for OPEN in workforce.py`）、`type`、`parent: Optional["Task"]`、`subtasks: List["Task"]`、`result`、`failure_count`、`assigned_worker_id`、`dependencies: List["Task"]`、`additional_info`，以及多模态字段 `image_list` / `image_detail` / `video_bytes` / `video_detail`。

`TaskState` 五态：`OPEN` / `RUNNING` / `DONE` / `FAILED` / `DELETED`，并有 `states()` 类方法返回值的列表。**注意默认值是 `FAILED` 而不是 `OPEN`**——源码里那行 `# TODO: Add logic for OPEN in workforce.py` 说明这是移植 Workforce 时留下的未完成项。

`TaskManager` 持有 `root_task` / `current_task_id` / `tasks` / `task_map`，`gen_task_id()` 的实现是 `f"{len(self.tasks)}"`——**用列表长度当 id**，简单但隐含「任务数只增不减」的假设。

`camel/tasks/task_prompt.py`（69 行）三条模板分工明确：`TASK_DECOMPOSE_PROMPT` 要求「Please format the subtasks as a numbered list within `<tasks>` tags」并强调「Ensure that the task plan is created without asking any questions. Be specific and clear.」；`TASK_COMPOSE_PROMPT` 填 `{content}` / `{additional_info}` / `{other_results}` 后以「so, the final answer of the root task is:」收尾；`TASK_EVOLVE_PROMPT` 要求「The new task should fall within the same domain as the given task but be more complex and unique.」——**任务演进是“同域更难”，这是数据增广的策略**。

`camel/datagen/cot_datagen.py`（444 行）的 `class CoTDataGenerator` docstring 列出它组合的四类算法：「1. Monte Carlo Tree Search (MCTS) 2. Binary Search Error Detection 3. Dual-Agent Verification System 4. Solution Tree Management」。构造支持两种模式：单个 `chat_agent`（legacy，生成与验证共用）或 `generator_agent` + `verifier_agent`（专用分工）；两种都给或都不给都会 `raise ValueError`——**参数互斥在构造期就断言**。

## 怎么实现的

`Task.decompose(agent, prompt=None, task_parser=parse_response, stream_callback=None)` 的流程是：取 `role_name = agent.role_name`，`content = prompt or TASK_DECOMPOSE_PROMPT.format(role_name=role_name, content=self.content)`，包成 `BaseMessage.make_user_message(...)`，`response = agent.step(msg)`。随后用 `from camel.utils import is_streaming_response`（注释写「Auto-detect streaming based on response type (centralized helper)」）判断流式与否，分流到 `_decompose_streaming` 或 `_decompose_non_streaming`。**同一个方法两种返回类型（`List[Task]` 或 `Generator`），靠响应类型自动判定**。

`compose(agent, template=TASK_COMPOSE_PROMPT, result_parser=None)` 先 `if not self.subtasks: return`——**没有子任务就没有可合并的东西**，直接退出。然后 `sub_tasks_result = self.get_result()`（递归拼接子树结果，带缩进），把 `role_name` / `content` / `additional_info` / `image_list` / `image_detail` / `video_bytes` / `video_detail` / `other_results` 全部填进模板，`response = agent.step(msg)`，`result = response.msg.content`，可选 `result_parser`，最后 `self.update_result(result)`（内部 `set_state(TaskState.DONE)`）。

`TaskManager.topological_sort(tasks)` 是标准的 DFS 后序：`visit(task)` 先 `if task.id in visited: return`，再递归所有 `task.subtasks`，最后 `stack.append(task)`——**子任务先入栈、父任务后入栈**，于是返回顺序保证依赖在前。`set_tasks_dependence(root, others, type="parallel")` 支持两种关系，docstring 的画法是 `` `serial` : root -> other1 -> other2 `` 与 `` `parallel`: root -> other1 / -> other2 ``；实现里先 `others = [other for other in others if other != root]`（注释「filter the root task in the others to avoid self-loop dependence.」）——**显式防自环**。`add_tasks` 里对每个新任务 `assert not self.exist(task.id), f"`{task.id}` already existed."`，再 `self.tasks = self.topological_sort(self.tasks + tasks)` 并重建 `task_map`。

`CoTDataGenerator` 的主流程在 `solve(question)` 里四步：1) `solution = self.get_answer(question)`，`if self.verify_answer(question, solution): return solution`；2) 否则进入 `for i in range(self.search_limit)` 的搜索循环——每轮 `current_solution = self.get_answer(question, best_solution)`（**把当前最优解复述给生成器，形成自举**），`score = self.evaluate_partial_solution(question, current_solution)`，`if score > 0.9:` 提前终止，`if score > best_score:` 更新最优；3) `error_pos = self.binary_search_error(question, best_solution)`，`if error_pos == -1: return best_solution`；4) `correct_part = '. '.join(best_solution.split('. ')[:error_pos]) + '.'`，`final_solution = self.get_answer(question, correct_part)`，并记入 `self.solution_tree[question] = {"solution": ..., "error_position": error_pos}`。

`binary_search_error(question, solution)` 是这套流程里最精巧的一段：先把解按句号切句（`solution.replace('。', '.').split('.')`，中英文句号都处理），全集先验一次 `if self.verify_answer(question, solution): return -1`；然后 `left, right = 0, len(sentences)`，每轮 `mid = (left + right) // 2`、`partial_solution = '. '.join(sentences[:mid]) + '.'`，若前缀正确则 `left = mid + 1` 否则 `right = mid`——**用「前缀是否正确」作为单调谓词做二分，把 O(n) 次验证压到 O(log n)**。

`verify_answer` 不用字符串比较而用 LLM 判断：拼出「Question / Student Answer / Correct Answer」并要求「Please respond with 'true' or 'false' only.」，`self.verifier_agent.step(prompt, response_format=VerificationResponse)` 后 `safe_extract_parsed(...)`，解析失败则 `is_correct = False`——**验证器解析失败默认判错，是安全侧的保守选择**。

## 关键取舍

**源码事实：** `camel/tasks/task.py`（772 行）`Task.state` 默认 `TaskState.FAILED` 且行尾注释 `# TODO: Add logic for OPEN in workforce.py`；`TaskManager.gen_task_id()` 返回 `f"{len(self.tasks)}"`；`topological_sort` 为 DFS 后序 `stack.append(task)`；`set_tasks_dependence` 先过滤 `other != root`；`compose` 首行 `if not self.subtasks: return`；`camel/datagen/cot_datagen.py`（444 行）`solve` 的提前退出条件是 `if score > 0.9`，`binary_search_error` 用 `left, right = 0, len(sentences)` 二分前缀；`verify_answer` 用 `response_format=VerificationResponse` 且 `parsed is not None else False`。

**架构推论：** 「任务树 + 显式依赖 + 拓扑序」是**把调度问题转化为图问题**，让串行/并行只由 `set_tasks_dependence` 的 `type` 决定。

**架构推论：** 「二分错误定位」的前提是「前缀正确性单调」——这是个**可验证的强假设**，一旦验证器在中间句子误判，二分就会定位到错误位置。

**架构推论：** 「LLM 当验证器 + 解析失败判错」把正确性判断从字符串匹配升级为语义判断，**代价是引入了模型自身的不确定性**。

**架构推论：** 「`gen_task_id` 用列表长度」在任务只增不减时可用，但**删除任务后会产生 id 冲突**——这是与 `TaskState.DELETED` 状态并存的潜在冲突点。

而有一处主核明显更强：**「状态迁移的合法性与原子性」**。`Task` 有 `OPEN`/`RUNNING`/`DONE`/`FAILED`/`DELETED` 五态，但 `set_state` 没有校验「`DONE` 能否直接回 `OPEN`」，也没有对并发迁移加锁；对照 `engine/db/src/txn/txn.c` 与 `mvcc.c`——**主核的事务状态迁移是有序的、由 xid 与快照决定可见性，且任何写都要先过 WAL**（`DESIGN.md`：「WAL 是横切的」）。**「状态机要有合法迁移表，且迁移必须与日志原子绑定」是这里最该补的一课**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/tasks/task.py` | `Task` | 任务节点（内容 + 状态 + 父子 + 依赖 + 多模态） |
| `camel/tasks/task.py` | `TaskManager` | 任务集合管理、id 生成、演进 |
| `camel/tasks/task.py` | `decompose` / `compose` | 拆分子任务 / 合并子结果 |
| `camel/tasks/task.py` | `topological_sort` | DFS 后序，保证依赖在前 |
| `camel/tasks/task_prompt.py` | `TASK_DECOMPOSE_PROMPT` | 要求用 `<tasks>` 标签输出编号子任务 |
| `camel/tasks/task_prompt.py` | `TASK_COMPOSE_PROMPT` / `TASK_EVOLVE_PROMPT` | 合并模板 / 同域更难的任务演进 |
| `camel/datagen/cot_datagen.py` | `CoTDataGenerator` | 双 agent + 二分定位的 CoT 数据生成 |
| `camel/datagen/cot_datagen.py` | `binary_search_error` | 用前缀正确性做二分找首个错误句 |

## 参考

- [CAMEL 源码：tasks/task.py](https://github.com/camel-ai/camel/blob/master/camel/tasks/task.py)
- [CAMEL 源码：datagen/cot_datagen.py](https://github.com/camel-ai/camel/blob/master/camel/datagen/cot_datagen.py)
- [ReAct 论文（arXiv:2210.03629）](https://arxiv.org/abs/2210.03629)

## 与主核 / AI 的关系

任务树 + 数据生成做的是「把大问题拆小、把坏答案定位到句」，主核 `engine/db/` 做的是「把大事务拆成页级修改、把坏版本定位到 xid」——**两者都在做“分解 + 定位”**。

**对照一：`topological_sort` 与 `wal` 的重放顺序。** 任务按 DFS 后序保证依赖在前；WAL 的 `recovery.c` 必须按 LSN 顺序重放，否则页状态会错。**两者都在强制一个偏序**，但主核的偏序由单调递增的 LSN 表达，**可校验**（新 LSN 必须大于旧 LSN），CAMEL 的偏序只在一次排序结果里成立。**启示：分解出来的顺序应当带可校验的序号**，而不是仅靠一次拓扑排序。

**对照二：`binary_search_error` 的单调假设与 `EXPLAIN ANALYZE` 的可追问。** 二分依赖「前缀正确性单调」，是**用强假设换对数复杂度**；`exec_explain.c` 坚持「EXPLAIN 与执行共用同一份代价代码」，是**用单一来源换可信度**。**启示：任何依赖单调/一致的假设都应当写成前置断言并在失败时显式报出**，否则二分定位会给出错误结论而不自知。

**对照三：`TaskState` 五态与事务状态机的合法性。** `Task` 的 `OPEN`/`RUNNING`/`DONE`/`FAILED`/`DELETED` 没有迁移校验表；`engine/db/src/txn/txn.c` 的事务状态与 `mvcc.c` 的可见性判断由 `xmin`/`xmax` 与快照共同约束。**启示：状态机要有显式迁移表 + 非法迁移直接失败**，这是主核明显更强的一处。

**对照四：`gen_task_id` 用列表长度与 RID 的 `(page_id, slot_no)`。** 用长度当 id 在删除后必然冲突；主核的 RID 由页号与槽位组成，**删除后槽位可复用但通过版本号区分**。**启示：id 生成策略必须考虑删除与复用**，这是最容易留下静默 bug 的地方。

**对照五：`compose` 的递归拼接与 `heap_scan` 的流式读取。** `get_result()` 递归拼子树结果成字符串，一次性进 prompt；主核的扫描是流式的（`exec.c` 火山模型，每个算子 `next()` 返回一个 tuple 或 EOF）。**启示：结果聚合应当支持流式与分块**，否则深任务树的合并会爆上下文——这正是 CAMEL 在 `_decompose_task` 里做流式、却在 `compose` 里做全量拼接的不对称之处。

对 agent 工程最直接的价值有五条。其一，**任务树 + 显式依赖**，让串行/并行只由一处开关决定。其二，**拓扑排序保证依赖在前**，避免调度期临时判断。其三，**二分定位把 O(n) 次验证压到 O(log n)**，是成本敏感场景的实用技巧。其四，**LLM 当验证器且解析失败判错**，安全侧保守。其五，**「状态迁移合法、id 生成抗删除、顺序可校验、聚合可流式」**——这四条是主核领先、任务编排最该补的纪律。
