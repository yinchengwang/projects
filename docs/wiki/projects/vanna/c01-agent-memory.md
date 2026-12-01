---
project: vanna
feature: agent-memory
title: Agent 记忆学习闭环
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/tools/agent_memory.py
    symbols: [SaveQuestionToolArgsTool, SearchSavedCorrectToolUsesTool, SaveTextMemoryTool]
  - path: src/vanna/integrations/chromadb/agent_memory.py
    symbols: [ChromaAgentMemory, save_tool_usage, search_similar_usage]
---
## 一句话职责

把「这次问题用了哪个工具、传了什么参数」与领域文本记忆存进可检索后端，让 Agent 下次遇到相似问题时能先召回成功模式再行动。

## 机制是什么

v2 的记忆不是简单的聊天历史，而是**显式的工具级学习闭环**，由三个工具实现：`SaveQuestionToolArgsTool`（name「save_question_tool_args」）保存「问题 + 工具名 + 参数」三元组，`SearchSavedCorrectToolUsesTool`（name「search_saved_correct_tool_uses」）按问题检索相似的成功模式，`SaveTextMemoryTool`（name「save_text_memory」）保存自由文本领域知识。三者都通过 `ToolContext.agent_memory` 访问能力接口，工具本身不持有后端。

闭环的「何时搜、何时存」由提示词驱动：`DefaultSystemPromptBuilder` 检测到 `search_saved_correct_tool_uses` 在工具列表里，就往系统提示词注入「BEFORE executing any tool (run_sql, visualize_data, or calculator), you MUST first call search_saved_correct_tool_uses」；检测到 `save_question_tool_args` 则注入「AFTER successfully executing a tool that produces correct and useful results, you MUST call save_question_tool_args」。这把学习流程变成了模型必须遵守的工作流指令，而非库函数的副作用。

`search_saved_correct_tool_uses` 的结果会同时喂给 LLM（格式化成「1. tool_name (similarity: 0.85) / Question: ... / Args: ...」）和 UI：若用户有 `UiFeature.UI_FEATURE_SHOW_MEMORY_DETAILED_RESULTS` 权限，就渲染可折叠的 `CardComponent`（标题「🧠 Memory Search: N Result(s)」），否则只给一条 `StatusBarUpdateComponent`。零结果时同样区分 admin 与普通用户两种呈现。

## 怎么实现的

`save_question_tool_args` 的 `execute` 调用 `context.agent_memory.save_tool_usage(question=..., tool_name=..., args=..., context=..., success=True)`，成功返回带「Saved to memory」状态条的 `ToolResult`；失败则返回 error 状态条。注意它硬编码 `success=True`——工具只保存「成功」的模式，失败调用不会写入记忆。

`search_saved_correct_tool_uses` 调 `search_similar_usage(question, context, limit=args.limit or 10, similarity_threshold=args.similarity_threshold or 0.7, tool_name_filter=args.tool_name_filter)`。结果里每条 `ToolMemorySearchResult` 含 memory 与 similarity_score，格式化时保留两位小数。它把「检索到的记忆原文」全部塞进 `result_for_llm`，让模型真正看到历史成功案例。

后端实现 `ChromaAgentMemory` 有两层关键设计。其一是**序列化边界**：Chroma 的 metadata 只接受基本类型，所以 `args` 与 `metadata` 分别 `json.dumps` 成 `args_json` / `metadata_json`，question 作为 document 文本嵌入；时间戳用 ISO 格式字符串。其二是**过滤与相似度换算**：`search_similar_usage` 构造 `where_filter`——无 tool 名过滤时是 `{"success": True}`，有过滤时用 `{"$and": [{"success": True}, {"tool_name": tool_name_filter}]}`；查询返回 L2 distance 后换算 `similarity_score = max(0, 1 - distance)`，低于 `similarity_threshold` 的丢弃。所有 Chroma 调用都经 `run_in_executor(self._executor, ...)` 丢进最多 2 个 worker 的线程池，避免阻塞事件循环。

本地零依赖实现 `DemoAgentMemory` 则不用向量：`_similarity` 取 `max(Jaccard(token sets), difflib.SequenceMatcher.ratio())`，`_tokenize` 按空白切词，带 `asyncio.Lock` 与 FIFO 淘汰（`max_items=10_000`）。这提供了一个「无嵌入模型也能跑」的降级路径。

## 关键取舍

**源码事实：** `src/vanna/tools/agent_memory.py`（322 行）三个工具类 `SaveQuestionToolArgsTool` / `SearchSavedCorrectToolUsesTool` / `SaveTextMemoryTool` 的 name 分别是「save_question_tool_args」「search_saved_correct_tool_uses」「save_text_memory」；`SaveQuestionToolArgsTool.execute` 调用 `save_tool_usage(..., success=True)`，注释与 docstring 均表明保存成功模式；`SearchSavedCorrectToolUsesTool.execute` 默认 `limit=10`、`similarity_threshold=0.7`，并按 `UiFeature.UI_FEATURE_SHOW_MEMORY_DETAILED_RESULTS` 决定 UI 呈现。`src/vanna/integrations/chromadb/agent_memory.py`（488 行）注释「ChromaDB only accepts primitive types in metadata」「Serialize complex objects to JSON strings」；`where_filter` 在无过滤时为 `{"success": True}`，有过滤时 `{"$and": [{"success": True}, {"tool_name": tool_name_filter}]}`；相似度换算 `similarity_score = max(0, 1 - distance)`；docstring 的 Limitation 明确不校验复用 collection 时嵌入函数是否一致。

**架构推论：** 「先搜后存」把记忆变成工作流的一部分，而不是后台副作用——模型能看到历史案例，决策可解释；但强依赖模型遵守提示词，模型跳过搜索就退化成无记忆。

**架构推论：** 「只存成功模式」避免把错误尝试固化成范式，但也意味着失败教训无法被学习。

**架构推论：** 「L2 distance 直接换算相似度」是简化假设，对不同量纲的嵌入并不可靠；阈值 0.7 是经验值。

**而有一处主核明显更强：「记忆的持久化、淘汰与一致性要可配置可查询」。** 主核（多模态数据库内核 `engine/db/`）的 WAL 保证持久性、TOAST 管理大字段、对应 PG 的 `VACUUM FULL` 可回收空间；vanna 的记忆后端把淘汰策略（`max_items`）、嵌入函数一致性、距离换算都埋在实现里，没有「当前存储了多少记忆、淘汰了多少、嵌入版本是什么」的可查询视图。

对 agent 工程最直接的价值有五条。其一，**学习闭环要做成工具而非隐式副作用**：模型能看见也就能解释。其二，**只存成功模式**避免错误经验污染。其三，**检索结果同时喂 LLM 与 UI**，并按权限分级展示。其四，**序列化边界要显式**：复杂对象进向量库的 metadata 必须先扁平化。其五，**存储状态要可查询**，参考主核的 WAL/TOAST/VACUUM 把持久化、淘汰与一致性做成显式机制。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/tools/agent_memory.py` | `SaveQuestionToolArgsTool` | 保存成功的问题-工具-参数三元组 |
| `src/vanna/tools/agent_memory.py` | `SearchSavedCorrectToolUsesTool` | 检索相似成功模式（阈值 0.7） |
| `src/vanna/tools/agent_memory.py` | `SaveTextMemoryTool` | 保存文本领域知识 |
| `src/vanna/integrations/chromadb/agent_memory.py` | `ChromaAgentMemory` | 向量记忆后端（持久化 + 线程池） |
| `src/vanna/integrations/chromadb/agent_memory.py` | `save_tool_usage` / `search_similar_usage` | 存取与相似度过滤 |
| `src/vanna/integrations/local/agent_memory/in_memory.py` | `DemoAgentMemory` | 零依赖降级（Jaccard/difflib + FIFO） |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [ChromaDB 文档](https://docs.trychroma.com/)

## 与主核 / AI 的关系

Agent 记忆闭环与主核（多模态数据库内核 `engine/db/`）在「**经验如何被持久化、检索并安全淘汰**」这个问题上同构，但主核把存储生命周期做成了内核能力。

**其一，记忆即索引数据。** `save_tool_usage` 把 question 嵌入、参数序列化进 metadata，对应主核 `index/` 层把文档切成可检索单元——**存进去是为了将来召回**，不是流水日志。

**其二，相似度阈值与查询选择性对照。** `similarity_threshold=0.7` 与 `where={"success": True}` 组合过滤，像 SQL 的 `WHERE` + `LIMIT` 控制结果集；对应 PG 的 `EXPLAIN` 能看见选择性，vanna 的距离换算 `max(0, 1 - distance)` 没有可解释性视图。

**其三，FIFO 淘汰与 VACUUM 对照。** `DemoAgentMemory` 的 `max_items=10_000` 超出即删最老，对应主核对应 PG 的 `VACUUM FULL` 与 TOAST 大字段管理——**存储有界是硬需求**，但淘汰策略应可查询可配置。

**其四，持久化与 WAL 对照。** `ChromaAgentMemory` 用 `PersistentClient` 落盘，重启可恢复；主核用 WAL 保证写入顺序与崩溃恢复——**持久化不只是写文件，还要定义恢复语义**。

**其五，嵌入函数一致性与 catalog 对照。** docstring 承认不校验 collection 的嵌入函数一致性，对应 PG 的 `pg_class` 元数据一致性检查——**存储结构版本要能被系统自己验证**。

对 agent 工程最直接的价值有五条。其一，**学习闭环显式化为工具**。其二，**只存成功且分级展示**。其三，**阈值与过滤条件可调**。其四，**序列化与嵌入边界显式化**。其五，**存储生命周期要做成可查询的系统状态**，参考主核的 WAL / TOAST / VACUUM 三件套。
