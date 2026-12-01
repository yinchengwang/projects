---
project: swe-agent
feature: history-processors
title: 历史处理器与上下文压缩
page_type: feature
schema_version: 1
refs:
  - path: sweagent/agent/history_processors.py
    symbols: [AbstractHistoryProcessor, LastNObservations, ClosedWindowHistoryProcessor, CacheControlHistoryProcessor, HistoryProcessor, _get_omit_indices]
---
## 一句话职责

在每轮模型查询前对 history 做有损压缩、窗口去重与缓存标记，让有限上下文里保留最有用的观察。

## 机制是什么

**`AbstractHistoryProcessor` 是一个 `Protocol`**：`__call__(history: History) -> History`。**处理器是 `list[HistoryProcessor]` 组成的管线**——`DefaultAgent.messages` 属性先按 `entry["agent"] == self.name` 过滤，再逐个 `messages = processor(messages)`。

**七个处理器**（`HistoryProcessor` 联合类型，390–399 行）：
- `DefaultHistoryProcessor`——恒等，默认配置；
- `LastNObservations`——经典「只保留最后 n 个观察」；
- `ClosedWindowHistoryProcessor`——同一文件的旧窗口折叠成行数摘要；
- `TagToolCallObservations`——给特定工具调用的观察打 tag；
- `CacheControlHistoryProcessor`——Anthropic Claude 的手动缓存标记；
- `RemoveRegex`——正则删除内容；
- `ImageParsingHistoryProcessor`——把 markdown base64 图片转成多模态 content。

**`LastNObservations` 的 docstring 直接点明来源**：「our most classic history processor, used in the original paper to elide but the last 5 observations」，替换文本是 `"Old environment output: (n lines omitted)"`。

**关键警告也在 docstring 里**：「using this history processor will break prompt caching (as the history of every query will change every time)」，并给出 `polling` 作为缓解；文末还说「most SotA models can now fit a lot of context, so generally this history processor is not always needed anymore」。**「压缩有用但有代价」被显式记录**。

## 怎么实现的

**`_get_omit_indices()`（147–155 行）**：
```python
observation_indices = [
    idx for idx, entry in enumerate(history)
    if entry.get("message_type") == "observation" and not entry.get("is_demo", False)
]
last_removed_idx = max(0, (len(observation_indices) // self.polling) * self.polling - self.n)
# Note: We never remove the first observation, as it is the instance template
return observation_indices[1:last_removed_idx]
```
**三个设计点**：只动 `message_type == "observation"` 且非 demo；`polling` 把索引对齐到倍数，减少缓存失效频率；**第一条观察（instance template）永远不删**。

**`LastNObservations.__call__()`** 的 tag 逻辑：
```python
if ((idx not in omit_content_idxs) or (tags & self.always_keep_output_for_tags)) and not (
    tags & self.always_remove_output_for_tags
):
    new_history.append(entry)
else:
    data = entry.copy()
    data["content"] = f"Old environment output: ({num_text_lines} lines omitted)"
    if num_images > 0: data["content"] += f" ({num_images} images omitted)"
```
`always_remove_output_for_tags={"remove_output"}` / `always_keep_output_for_tags={"keep_output"}` 让工具可以显式标记「这条必须删/必须留」。**压缩策略可被上游工具覆盖**。

**`TagToolCallObservations`** 看 `entry.get("tool_calls")` 里的 `call["function"]["name"]`，与 `function_names` 求交，命中就加 tag（默认 `keep_output`）——**它必须在 `LastNObservations` 之前运行**，否则 tag 来不及生效（管线顺序有语义）。

**`ClosedWindowHistoryProcessor.__call__()`（230–258 行）**倒序遍历 history，用 `_pattern = re.compile(r"^(\d+)\:.*?(\n|$)", re.MULTILINE)` 找行号窗口，`_file_pattern` 提取文件名；若 `file in windows`（之前见过更新的窗口）就把内容替换为 `"Outdated window with N lines omitted...\n"`。**倒序 + 集合保证「每个文件的最后一个窗口保持打开」**。

**`CacheControlHistoryProcessor.__call__()`** 倒序遍历，`n_tagged < last_n_messages` 且角色在 `tagged_roles`（user/tool）且 `i_entry >= last_n_messages_offset` 时 `_set_cache_control(entry)`，其余 `_clear_cache_control(entry)`。`_set_cache_control()` 对 `role == "tool"` 有特殊 workaround：把 content[0] 的 cache_control 弹出，改挂到 entry 顶层——注释「Workaround for weird bug」。

**`ImageParsingHistoryProcessor._parse_images()`** 用 `_pattern` 匹配 `![](data:<mime>;base64,<data>)`，校验 MIME 在 `allowed_mime_types`、拼接 text/image_url 段；`_get_content_text()` 断言 `len(entry["content"]) == 1`——**多模态内容只支持单段文本**。

## 关键取舍

**源码事实：** `sweagent/agent/history_processors.py`（399 行）`AbstractHistoryProcessor` 是 Protocol（13–16 行）；`HistoryProcessor` 联合类型含 7 个处理器（390–399 行）；`LastNObservations` docstring（85–112 行）说明来自原论文的「last 5 observations」并警告破坏 prompt caching；`_get_omit_indices()`（153–155 行）带注释「We never remove the first observation, as it is the instance template」；`polling` 注释（117–122 行）解释缓存对齐；`ClosedWindowHistoryProcessor`（215–258 行）倒序遍历 + `windows` 集合；`CacheControlHistoryProcessor` 的 tool workaround（64–67 行）注释「Workaround for weird bug」。`DefaultAgent.messages`（agents.py 539–551 行）先过滤 agent 名再串接处理器。

**架构推论：** 「管线顺序有语义」——打 tag 的处理器必须在压缩处理器之前，配置顺序错了就静默失效。

**架构推论：** 「保留第一条观察」把 instance template 当作不可压缩锚点，避免模型丢失任务定义。

**架构推论：** `polling` 用「多保留几条」换取缓存稳定，是典型的时序 vs 空间折中。

**架构推论：** 「有损压缩」牺牲历史完整性换上下文空间，但 trajectory 仍保留完整数据。

**而有一处主核明显更强：「版本可见性的严格规则」。** 主核 `engine/db/src/txn/mvcc.h` 的 `mvcc_visible()` 对任意快照给出确定的可见性判断，`engine/db/src/txn/vacuum.c/h` 有版本回收协议；swe-agent 的 history processors 是启发式有损变换，**没有「哪条观察在哪个上下文版本可见」的形式化契约**，同一 history 经不同处理器链会得到不同结果且没有版本标识。

对 agent 工程的五条启示：其一，**压缩只作用于模型视图**，审计轨迹要完整保留。其二，**保留任务锚点**（第一条观察/系统提示永不删）。其三，**处理器顺序写入配置契约**，tag 必须先于压缩。其四，**缓存稳定性要显式设计**（`polling` 模式）。其五，**打 tag 机制让上游工具能覆盖压缩策略**，比硬编码规则更灵活。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `sweagent/agent/history_processors.py` | `AbstractHistoryProcessor` | 处理器 Protocol |
| `sweagent/agent/history_processors.py` | `LastNObservations` | 只保留最后 n 条观察 |
| `sweagent/agent/history_processors.py` | `_get_omit_indices` | 计算要压缩的观察索引（保留首条） |
| `sweagent/agent/history_processors.py` | `ClosedWindowHistoryProcessor` | 文件旧窗口折叠 |
| `sweagent/agent/history_processors.py` | `CacheControlHistoryProcessor` | Anthropic 缓存标记 |
| `sweagent/agent/history_processors.py` | `HistoryProcessor` | 7 种处理器联合类型 |

## 参考

- [SWE-agent 源码：history_processors.py](https://github.com/SWE-agent/SWE-agent/blob/main/sweagent/agent/history_processors.py)
- [Anthropic Prompt Caching 文档](https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching)
- [SWE-agent 0.7 配置（GitHub）](https://github.com/SWE-agent/SWE-agent/blob/main/config/sweagent_0_7/07.yaml)

## 与主核 / AI 的关系

历史处理器与主核（多模态数据库内核 `engine/db/`）在「**有限视图下的信息取舍**」这个问题上同构。

**`LastNObservations` 的「压缩后观察」对应主核 `engine/db/src/storage/blob.c/h` 的外部值机制**：大值不进值层，用引用/摘要替代；history 里旧观察被换成 `"Old environment output: (n lines omitted)"`——**用轻量摘要替代重型内容**。

**`ClosedWindowHistoryProcessor` 的窗口去重对应主核 `engine/db/src/storage/heap.c/h` 的 slotted page 整理**：堆页整理时保留最新版本记录、丢弃旧版本；窗口处理器保留每个文件最后一次窗口、折叠旧的。

**「保留第一条观察」对应主核 `engine/db/src/catalog/catalog.c/h` 的元数据根**：catalog 是解析 SQL 的锚点，不可丢；instance template 是 agent 理解任务的锚点，不可删。

**`CacheControlHistoryProcessor` 对应主核 `engine/db/src/storage/pager.c` 的 buffer pool pin/unpin**：缓存标记让热数据留在缓存里，pin 让页留在内存里——**都是「让热数据别被换出」的机制**。

**`TagToolCallObservations` 的 tag 对应主核 `engine/db/src/txn/mvcc.h` 的快照标记**：给条目打标，让后续处理阶段按标记决定可见性；区别是主核的可见性是严格算法，swe-agent 是启发式约定。

**但有一处主核明显更强：「可见性规则的形式化」。** 主核 `mvcc_visible()` 有确定的输入输出契约，`engine/db/src/txn/vacuum.c` 有版本回收协议；swe-agent 的处理器链没有版本标识，同一 history 经不同链得到不同结果，且 `TagToolCallObservations` 与 `LastNObservations` 的顺序依赖只在代码里隐含，**配置错了不会报错，只会静默丢信息**。

**对 AI 工程，本页五条启示。** 其一，**上下文压缩必须有损但可审计**——只改模型视图。其二，**永不删除任务锚点**。其三，**处理器顺序是契约**，要在配置里显式声明并校验。其四，**缓存局部性要主动维护**，不能指望默认行为。其五，**用 tag 让工具覆盖压缩策略**，比全局硬编码更可维护。
