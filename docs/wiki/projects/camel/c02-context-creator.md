---
project: camel
feature: context-creator
title: 上下文构建与 token 记账
page_type: feature
schema_version: 1
refs:
  - path: camel/memories/context_creators/score_based.py
    symbols: [ScoreBasedContextCreator, create_context, set_cached_token_count]
  - path: camel/memories/records.py
    symbols: [MemoryRecord, ContextRecord, from_dict]
---
## 一句话职责

`ScoreBasedContextCreator` 负责把记忆里的 `ContextRecord` 列表转成「给模型的 OpenAI 消息列表 + 总 token 数」，并用缓存做增量估算；`MemoryRecord` / `ContextRecord` 则是这套转换的输入输出数据契约。

## 机制是什么

`camel/memories/context_creators/score_based.py`（169 行）的 docstring 第一句是「A context creation strategy that orders records chronologically.」，并说明它「supports token count estimation to reduce expensive repeated token counting」。构造参数只有两个：`token_counter`（真正会调用的计数器）与 `token_limit`。但 `token_limit` 的 docstring 里有一句关键说明：「**Retained for API compatibility. No longer used to filter records.**」——**这个类已经不再按 token 上限裁剪记录了**，名字里的“ScoreBased”也只体现在它保留了 `ContextRecord.score` 的排序能力，而不是按分数淘汰。

它的任务因此被压缩成三件事：把系统消息挑出来放最前、其余按时间排序、给出一个尽量准的 token 数。

`camel/memories/records.py`（195 行）定义两个数据结构。`MemoryRecord` 是「记忆存储的基本单元」：`message: BaseMessage`、`role_at_backend: OpenAIBackendRole`、`uuid`（`default_factory=uuid4`）、`extra_info`（默认空 dict）、`timestamp`（`default_factory=lambda: time.time_ns() / 1_000_000_000`，注释写「Nanosecond precision」）、`agent_id`（默认空串）。docstring 特别提示 `role_at_backend`「is different from the `RoleType` used in the CAMEL role playing system」——**角色系统有两套枚举，消息层用 OpenAI 后端角色**。

`ContextRecord` 是「The result of memory retrieving.」：`memory_record`、`score`、`timestamp`。**score 与 timestamp 分开**——分数来自检索（`VectorDBBlock.retrieve` 把 `result.similarity` 填进 score），时间来自写入。

## 怎么实现的

`create_context(records)` 的实现顺序可以逐行读：

1. 遍历 `records`，若 `system_record is None` 且 `record.memory_record.role_at_backend == OpenAIBackendRole.SYSTEM`，记为 `system_record` 并 `continue`；其余进 `remaining_records`。**只取第一条 SYSTEM**，后面重复的系统消息会被当普通记录。
2. `remaining_records.sort(key=lambda record: record.timestamp)`。
3. `messages` 先放 `system_record.memory_record.to_openai_message()`（若有），再 `messages.extend(record.memory_record.to_openai_message() for record in remaining_records)`。
4. 空列表直接 `return [], 0`。
5. `current_count = len(messages)`；若 `self._cached_token_count is not None` 且 `self._cached_message_count > 0`：
   - `current_count == self._cached_message_count` → 直接返回缓存值（`return messages, self._cached_token_count`）；
   - `current_count > self._cached_message_count` → 对新追加的 `messages[self._cached_message_count:]` 逐条 `_estimate_message_tokens` 求和，返回 `self._cached_token_count + estimated_new_tokens`；
   - `current_count < self._cached_message_count` → 缓存失效（源码注释：「current_count < cached: messages were removed, cache invalid」），落到全量计算。
6. 无缓存或失效：`total_tokens = self.token_counter.count_tokens_from_messages(messages)`。

`_estimate_message_tokens(message)` 是估计算法的核心，docstring 写明「Uses ~2 chars/token as a conservative approximation to handle both ASCII (~4 chars/token) and CJK text (~1-2 chars/token).」——**故意取保守值**。实现里 `token_estimate = 4`（消息头开销），内容若是 list 则逐 part 处理：`part.get("type") == "image_url"` 时加 1500（注释写「Images: 85 (low) to ~1500 (high detail large image)，Use 1500 as conservative estimate」），其余 `len(str(part)) // 2`；非 list 则 `len(str(content)) // 2`；有 `tool_calls` 再 `len(str(message.get("tool_calls"))) // 2`。

`set_cached_token_count(token_count, message_count)` 由 `ChatAgent` 在模型返回后调用——用**真实 usage** 覆盖估算值，下一次 `create_context` 就能从“真实基准 + 增量估算”继续，避免每次都全量重算。`clear_cache()` 把两个缓存字段清空。

`MemoryRecord.from_dict` 是这套契约的反序列化面：按 `record_dict["message"]["__class__"]` 从 `_MESSAGE_TYPES` 里选 `BaseMessage` 或 `FunctionCallingMessage`，把 `role_type` 字符串转回枚举，把 `image_list` 的 `{"type": "url"}` 保持为字符串、`{"type": "base64"}` 解码成 PIL Image（并恢复 `img.format`），把 `video_bytes` base64 解码，最后用 `_get_constructor_params(message_cls)` 缓存后的签名把参数与额外字段分开——**未知字段合并进 `meta_dict`**（`merged_meta = {**existing_meta, **extra_fields}`），从而做到「旧字段不丢、新字段也不报错」的前向兼容。

## 关键取舍

**源码事实：** `camel/memories/context_creators/score_based.py`（169 行）`token_limit` docstring 原文「Retained for API compatibility. No longer used to filter records.」；`create_context` 只保留第一条 SYSTEM 并对其余按 `record.timestamp` 排序；`_estimate_message_tokens` 用 `len(str(content)) // 2` 与图片 `+= 1500`；`camel/memories/records.py`（195 行）`MemoryRecord.timestamp` 用 `time.time_ns() / 1_000_000_000`；`from_dict` 把未知字段并入 `meta_dict`。

**架构推论：** 「缓存真实 usage + 增量估算」是**在准确性与成本之间取平衡**：全量计数贵，纯估算偏，混合策略两者兼顾。

**架构推论：** 「按 2 字符/token 的保守估计」是**宁可高估**——高估只会让上下文更早触发摘要，不会爆窗。

**架构推论：** 「不再按 token_limit 裁剪」说明裁剪职责已上移到 `ChatAgent`（`_get_context_with_summarization` + `summarize_threshold`），**这个类退化为纯格式化 + 计数**——名字与职责有轻微错位，是演进留下的痕迹。

**架构推论：** 「序列化用 `__class__` 标记 + 未知字段入 meta_dict」是**宽松反序列化**，代价是类型安全靠运行时断言而非静态约束。

而有一处主核明显更强：**「代价估算与实际执行共用同一套代码」**。`engine/db/src/query/exec_explain.c` 明确写「如果 EXPLAIN 自己算一遍代价、执行时再算一遍，两份代码迟早分叉：那时 EXPLAIN 说“走索引”、实际走了全扫，用户就再也不信它了」。CAMEL 这里恰好有两套：`_estimate_message_tokens` 的估算与 `token_counter.count_tokens_from_messages` 的真实计数。**它们不一致是设计使然，但也意味着“报给用户的 token 数”与“实际 API 用量”会系统性偏离**——主核坚持的“单一代价来源”正是这里该学的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/memories/context_creators/score_based.py` | `ScoreBasedContextCreator` | 记录→OpenAI 消息 + token 数的转换器 |
| `camel/memories/context_creators/score_based.py` | `create_context` | 提系统消息、按时间排序、缓存/全量计数 |
| `camel/memories/context_creators/score_based.py` | `set_cached_token_count` | 用真实 usage 覆盖估算基准 |
| `camel/memories/records.py` | `MemoryRecord` | 记忆存储单元（消息 + 后端角色 + uuid + 时间戳） |
| `camel/memories/records.py` | `ContextRecord` | 检索结果（记录 + score + timestamp） |
| `camel/memories/records.py` | `from_dict` | 宽松反序列化，未知字段并入 meta_dict |

## 参考

- [CAMEL 源码：score_based.py](https://github.com/camel-ai/camel/blob/master/camel/memories/context_creators/score_based.py)
- [OpenAI Token 计数指南](https://platform.openai.com/docs/guides/text-generation)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

上下文构建做的是「把历史压进预算」，主核 `engine/db/` 做的是「把页压进 buffer pool」——**两者都在有限的资源预算下做取舍，都需要一个“够便宜又够准”的度量**。

**对照一：`_estimate_message_tokens` 与统计信息 `nrows_est`。** CAMEL 用 2 字符/token 的保守估算，主核用 `engine/db/src/catalog/catalog_stats.c` 维护的 `nrows_est`（v1.1 步骤 4）给优化器做决策。**两者都是估算，但主核把估算值存进 catalog 让 `EXPLAIN` 能展示，CAMEL 的估算值只在内存里一闪而过**。**启示：估算结果应当被记录并可查询**，否则无法判断估算误差是否在恶化。

**对照二：缓存 token 数与 `pg_stat` 的累计统计。** `set_cached_token_count` 用真实 usage 校准缓存，是“用观测值修正模型”的好做法；PG 的 `pg_stat_*` 视图同样把观测值持久化供后续决策。**启示：agent 应当把每次请求的真实 token usage 持久化**，而不是只用作内存缓存。

**对照三：`create_context` 只保留第一条 SYSTEM 与 `pg_settings` 的单一来源。** 只取第一条 SYSTEM 是“身份只能有一个”的隐含约束；PG 的 `pg_settings` 每个参数也只有一行的当前值 + 来源。**启示：系统级设定必须去重并在数据层强制单一**，而不是靠调用方不重复传。

**对照四：`from_dict` 的宽松反序列化与 TOAST 外溢的兼容处理。** 未知字段并入 `meta_dict`，图片 base64 解码并恢复 `format`，对应主核 `modalities/doc/json_ovf_read.c` 读取外溢 JSON 时对旧格式的兼容。**启示：跨版本序列化必须显式设计兼容路径**，CAMEL 的“额外字段进 meta_dict”就是一个可借鉴的兜底。

**对照五：两套计数与“单一代价来源”。** `exec_explain.c` 的核心纪律是「EXPLAIN 与执行共用同一份代价代码」。CAMEL 的估算与真实计数是两条路径，**高估会让摘要提前触发、低估会导致 API 报错**。**启示：要么让估算路径在可控范围内成为唯一来源，要么在两者偏离时记录偏差**——这正是主核明显更强的地方。

对 agent 工程最直接的价值有五条。其一，**用真实 usage 校准估算基准**，降低重复计数的成本。其二，**保守估算 > 精确但昂贵**，宁可早摘要不要爆窗。其三，**系统消息与普通记录分开排序**，保证身份稳定在前。其四，**检索分数随记录返回**，为将来按分淘汰留口子。其五，**「估算可查询、偏差可记录、代价来源单一」**——这是主核领先、agent 上下文管理最该对标的纪律。
