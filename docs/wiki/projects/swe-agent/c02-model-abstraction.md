---
project: swe-agent
feature: model-abstraction
title: 模型网关与成本闸门
page_type: feature
schema_version: 1
refs:
  - path: sweagent/agent/models.py
    symbols: [AbstractModel, LiteLLMModel, InstanceStats, GLOBAL_STATS_LOCK, _single_query, _history_to_messages, per_instance_cost_limit]
---
## 一句话职责

用 LiteLLM 统一模型调用，并在请求前做 token 检查、在响应后做成本统计与全局/单实例限额闸门。

## 机制是什么

**`AbstractModel` 只有三个契约**：`config`、`stats: InstanceStats`、`query(history, action_prompt) -> dict`，加一个 `instance_cost_limit` 属性。具体实现有 `LiteLLMModel`（真实网关）、`HumanModel` / `HumanThoughtModel`（人在回路）、`ReplayModel`（回放 trajectory）、`InstantEmptySubmitTestModel`（测试）。`get_model(args, tools)` 按 `name` 判别器返回对应实例。

**`LiteLLMModel` 是「模型网关」而非简单 wrapper**：它负责模型注册表（`litellm_model_registry`）、自定义 tokenizer、能力探测（`supports_function_calling()`）、token 计数、成本计算、重试、API key 选择、system→user 转换、thinking_blocks 传播。

**成本是三级统计**：
- `InstanceStats`（`instance_cost` / `tokens_sent` / `tokens_received` / `api_calls`）——单实例；
- `GLOBAL_STATS`（`total_cost` / `last_query_timestamp`）——跨实例，必须持 `GLOBAL_STATS_LOCK` 访问；
- `RetryConfig`（`retries=20` / `min_wait=10` / `max_wait=120`）——失败重试策略。

**限额三闸门**：`per_instance_cost_limit`（默认 3.0）、`total_cost_limit`（默认 0，0 表示不限）、`per_instance_call_limit`（默认 0）。**0 被统一解释为「不启用该限制」**。

## 怎么实现的

**`_single_query()`（679–781 行）**的请求前检查：
```python
self._sleep()
messages_no_cache_control = copy.deepcopy(messages)
for message in messages_no_cache_control:
    if "cache_control" in message: del message["cache_control"]
    if "thinking_blocks" in message: del message["thinking_blocks"]
input_tokens = litellm.utils.token_counter(messages=messages_no_cache_control, model=..., custom_tokenizer=...)
if input_tokens > self.model_max_input_tokens > 0:
    raise ContextWindowExceededError(msg)
```
**token 计数前先剥掉 cache_control / thinking_blocks**——注释指向 litellm bug #1109；`_sleep()` 用 `GLOBAL_STATS.last_query_timestamp` 实现跨实例最小间隔（delay）。

**能力探测与降级**：`__init__` 若 `tools.use_function_calling` 且 `not supports_function_calling(model=...)`，只 `logger.warning` 并提示「use `parse_function='thought_action'` instead」——**软提示而非硬失败**。Claude 3.7/4 无 128k beta header 时默认把 `model_max_output_tokens` 设为 64000 并告警。

**`_update_stats()`（632–670 行）**：
```python
with GLOBAL_STATS_LOCK:
    GLOBAL_STATS.total_cost += cost
self.stats.instance_cost += cost
...
if 0 < total_cost_limit < GLOBAL_STATS.total_cost: raise TotalCostLimitExceededError
if 0 < per_instance_cost_limit < self.stats.instance_cost: raise InstanceCostLimitExceededError
if 0 < per_instance_call_limit < self.stats.api_calls: raise InstanceCallLimitExceededError
```
**成本计算失败时**：若设了限额就抛 `ModelConfigurationError`（提示本地模型应把限额设 0），否则 `cost = 0`。

**`choose_api_key()`（172–190 行）**：API key 可用 `:::` 分隔多个，`$VAR` 从环境变量读；`choose_api_key_by_thread=True` 时按 `threading.current_thread().name` 在 `_THREADS_THAT_USED_API_KEYS` 里的位置取模选 key——**docstring 说明这是为了让 run-batch 同一线程用同一 key，保持 prompt caching 有效**。

**`query()`（794–838 行）**用 `tenacity.Retrying` 包裹 `_query`，`stop_after_attempt(retries)`、`wait_random_exponential(min=10, max=120)`、`reraise=True`；`retry_if_not_exception_type` 列出一长串不该重试的异常（`ContextWindowExceededError`、`CostLimitExceededError`、`ContentPolicyViolationError`、`AuthenticationError` 等）。**「重试什么、不重试什么」是显式清单**。

**`_history_to_messages()`（840–872 行）**把内部 history 转成 LiteLLM messages：`tool` 角色填 `tool_call_id = history_item["tool_call_ids"][0]`（注释「Only one tool call per observations」）、`tool_calls` 原样透传、`thinking_blocks` 可选透传、`cache_control` 可选透传、`system` 可按 `convert_system_to_user` 转成 `user`。最后 `n_cache_control = str(messages).count("cache_control")` 打日志。

## 关键取舍

**源码事实：** `sweagent/agent/models.py`（903 行）`GLOBAL_STATS` 与 `GLOBAL_STATS_LOCK`（283–289 行）带 docstring「Please use the `GLOBAL_STATS_LOCK` ... to avoid race conditions」；`_single_query()`（683–694 行）剥掉 `cache_control`/`thinking_blocks` 再计数，注释指向 litellm issue #1109；`_update_stats()`（632–670 行）三个限额检查；`choose_api_key()`（172–190 行）按线程绑定 key，「so that prompt caching still works」；`query()`（809–832 行）`retry_if_not_exception_type` 显式排除了 14 类异常；`_history_to_messages()`（854–859 行）`tool_call_ids[0]`。

**架构推论：** 「成本闸门在模型层而非 agent 层」让所有调用路径（agent / reviewer / chooser）都自动受限。

**架构推论：** 「0 = 不限」用同一字段表达开/关，简化配置但要求文档清晰。

**架构推论：** 「线程绑定 API key」把 prompt cache 局部性变成调度约束，是性能与正确性的折中。

**架构推论：** 「重试用白名单式排除」默认重试所有异常，只对明确不可恢复的放行——与 agent 主循环的「只重查已知错误」相反。

**而有一处主核明显更强：「并发共享状态的封装」。** 主核 `engine/db/src/common/latch.h` 把 `latch_lock()` / `latch_unlock()` 做成可重入互斥量并有配对纪律；swe-agent 的 `GLOBAL_STATS_LOCK = Lock()` 是裸 `threading.Lock`，`GLOBAL_STATS.total_cost += cost` 依赖调用方记得持锁——`_update_stats()` 只锁了累加，后续限额判断在锁外，**存在读-判-用的竞态窗口**。

对 agent 工程的五条启示：其一，**成本闸门下沉到模型网关**，所有调用方一视同仁。其二，**token 计数要剔除协议元数据**，否则缓存标记会污染计数。其三，**重试清单显式化**，区分可恢复与不可恢复错误。其四，**多 key 绑定线程保缓存**，批处理时不要把同一实例换到别的 key。其五，**共享统计要封装成方法**，不要暴露裸锁加裸变量——参照主核 latch 的配对纪律。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/models.py` | `AbstractModel` | 模型统一协议（query/stats/cost limit） |
| `sweagent/agent/models.py` | `LiteLLMModel` | LiteLLM 网关 + 能力探测 |
| `sweagent/agent/models.py` | `InstanceStats` | 单实例成本/token/调用统计 |
| `sweagent/agent/models.py` | `GLOBAL_STATS_LOCK` | 跨实例总成本锁 |
| `sweagent/agent/models.py` | `_single_query` | token 检查 + 请求 + 成本计算 |
| `sweagent/agent/models.py` | `_history_to_messages` | history → LiteLLM messages |
| `sweagent/agent/models.py` | `per_instance_cost_limit` | 单实例成本闸门（默认 3.0） |

## 参考

- [SWE-agent 源码：models.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/models.py)
- [LiteLLM 文档：模型与成本](https://docs.litellm.ai/docs/providers)
- [Tenacity 重试库文档](https://tenacity.readthedocs.io/)

## 与主核 / AI 的关系

模型网关与成本闸门层和主核（多模态数据库内核 `engine/db/`）在「**共享资源的并发访问与配额约束**」这个问题上同构。

**`GLOBAL_STATS_LOCK` 对应主核 `engine/db/src/common/latch.h` 的 `latch_lock()` / `latch_unlock()`**：两者都是全局互斥设施，保护跨线程共享状态（总成本 vs 全局 latch 保护的页/日志结构）。区别是主核把 latch 做成可重入且要求显式配对，swe-agent 用裸 `threading.Lock` 且只包住累加语句。

**`InstanceStats.__add__/__sub__` 对应主核 `engine/db/src/wal/wal_group.c` 的计数聚合**：`InstanceStats` 逐字段相加，`RetryAgent._total_instance_stats` 把子 agent 与 reviewer 的统计合并；`wal_group.c` 把多事务的 fsync 需求折叠成一次组提交——**都是把分散统计折叠成统一视图**。

**`per_instance_cost_limit` / `total_cost_limit` 对应主核 `engine/db/include/db.h` 的 `DB_E_NOSPACE`**：超限抛异常停机，等价于空间不足时拒绝写入——**资源闸门要产生明确失败，而不是静默降级**。

**`retry_if_not_exception_type` 对应主核 `engine/db/src/wal/recovery.c` 的故障分类**：可恢复的（网络抖动）重试，不可恢复的（权限错误、上下文超限）直接上抛——主核 recovery 也区分要重放、要回滚的不同日志记录。

**`_history_to_messages` 的 `tool_call_id` 对应主核 `engine/db/src/query/exec_internal.h` 的执行上下文传递**：消息角色/调用 id 是协议契约的一部分，丢了就配不上 tool 结果。

**但有一处主核明显更强：「临界区的封装纪律」。** 主核 `engine/db/src/common/latch.h` 的注释明确给出配对规则与「pager_get → page_insert → wal_log」的顺序约束；swe-agent 的 `_update_stats()` 中 `with GLOBAL_STATS_LOCK: GLOBAL_STATS.total_cost += cost` 之后，限额判断 `if 0 < total_cost_limit < GLOBAL_STATS.total_cost` 在锁外，**多线程 batch 场景下可能读到别的线程刚累加的值**，让限额判断与累加不原子。

**对 AI 工程，本页五条启示。** 其一，**共享统计封装成原子方法**，不要「锁内累加、锁外判断」。其二，**网关层统一限流**，agent / reviewer / chooser 都经过它。其三，**协议元数据不参与 token 计数**。其四，**重试白名单/黑名单要显式**，默认重试全部异常风险很高。其五，**多实例运行时绑定 key/线程**，保住 prompt cache 局部性。
