---
project: vanna
feature: prompt-enhancement
title: 提示词与上下文增强
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/core/system_prompt/default.py
    symbols: [DefaultSystemPromptBuilder, build_system_prompt]
  - path: src/vanna/core/enhancer/default.py
    symbols: [DefaultLlmContextEnhancer, enhance_system_prompt]
---
## 一句话职责

根据当前可用工具动态生成系统提示词，并在调用 LLM 前把向量召回的领域记忆注入系统提示词与消息序列。

## 机制是什么

v2 的提示词不是写死的字符串，而是**由工具清单反推出来的**。`DefaultSystemPromptBuilder.build_system_prompt(user, tools)` 先把工具名抽成列表 `tool_names`，再检测三个关键工具是否存在：`has_search = "search_saved_correct_tool_uses" in tool_names`、`has_save = "save_question_tool_args" in tool_names`、`has_text_memory = "save_text_memory" in tool_names`。根据这三个布尔量，它往 `prompt_parts` 里逐段追加 MEMORY SYSTEM 指令——有 search 就要求「BEFORE executing any tool ... MUST first call search_saved_correct_tool_uses」，有 save 就要求「AFTER successfully executing a tool ... MUST call save_question_tool_args」，有 text memory 就追加一段「Use text memory to save / DO NOT save」的清单。若 `base_prompt` 被显式提供，则整个动态生成被短路，直接返回 base_prompt。

基础提示词本身也很有信息量：`f"You are Vanna, an AI data analyst assistant created to help users with data analysis tasks. Today's date is {today_date}."`，加上三条 Response Guidelines，其中一条明说「When you execute a query, that raw result is shown to the user outside of your response so YOU DO NOT need to include it in your response」——这是在提示词层面避免模型重复输出原始表格。

`DefaultLlmContextEnhancer` 则是「另一半」：`enhance_system_prompt(system_prompt, user_message, user)` 用一个临时 `ToolContext`（conversation_id="temp"、request_id 为新建 uuid）调 `agent_memory.search_text_memories(query=user_message, context=context, limit=5)`，把命中的文本记忆拼成「## Relevant Context from Memory」段追加到系统提示词末尾；`enhance_user_messages` 默认原样返回。整个搜索包在 try/except 里，**记忆搜索失败只记 warning 并返回原提示词**，注释写明「Don't fail the entire request due to memory issues」。

## 怎么实现的

系统提示词的构建在 `Agent._send_message` 里的落点是：`system_prompt = await self.system_prompt_builder.build_system_prompt(user, tool_schemas)`，紧接着 `if self.llm_context_enhancer and system_prompt is not None:` 就调 `enhance_system_prompt(system_prompt, message, user)`。注意顺序——先按工具生成指令，再把记忆追加进去，因此「先搜后存」的工作流指令与「相关领域知识」同时出现在最终系统提示词里。

工具列表也被拼进提示词：`f"\nYou have access to the following tools: {', '.join(tool_names)}"`。这让模型知道自己的能力边界，而不是只靠 tools 参数。

`build_system_prompt` 的最后一步是 `prompt_parts = [part for part in prompt_parts if part != ""]` 再 `"\n".join(...)`，清掉条件分支产生的空串。一个细节是工作流示例里用条件表达式选择是否包含「First: Call search_saved_correct_tool_uses...」这一行，若没有对应工具就返回空串被过滤掉。

`enhance_system_prompt` 的记忆段格式是固定前缀加每条 `f"• {memory.content}\n"`，没有相关性分数、没有来源标注——**只把内容原样塞进去**。`limit=5` 是硬编码的，没有暴露为配置。异常路径返回原提示词，保证记忆后端故障不影响主链路。

在 `_build_llm_request` 里还有第二次增强：`messages = await self.llm_context_enhancer.enhance_user_messages(messages, user)`，默认实现不改消息；子类可覆盖以在用户消息层注入上下文。

## 关键取舍

**源码事实：** `src/vanna/core/system_prompt/default.py`（157 行）`DefaultSystemPromptBuilder.build_system_prompt` 先检查 `if self.base_prompt is not None: return self.base_prompt`，再用 `tool_names = [tool.name for tool in tools]` 与三个 `has_*` 布尔量控制 MEMORY SYSTEM 段落；基础提示词含「Today's date is {today_date}」与「raw result is shown to the user outside of your response so YOU DO NOT need to include it in your response」。追加的 search 指令原文含「BEFORE executing any tool (run_sql, visualize_data, or calculator), you MUST first call search_saved_correct_tool_uses」；`DO NOT save` 清单列出「One-time query results or temporary observations」。末尾用 `[part for part in prompt_parts if part != ""]` 过滤空串。`src/vanna/core/enhancer/default.py`（118 行）`enhance_system_prompt` 用 `search_text_memories(query=user_message, context=context, limit=5)`，失败时 `logger.warning` 并返回原 system_prompt，注释「Don't fail the entire request due to memory issues」。

**架构推论：** 「提示词由工具清单生成」让能力与指令同步——加上 search 工具就自动获得“先搜”指令，移除工具就不会留下悬空指令；代价是提示词逻辑与工具名字符串强耦合，改工具名必须同步改提示词。

**架构推论：** 「记忆故障降级而非中断」是正确的可用性选择：增强是 best-effort，主链路不能被旁路系统拖垮。

**架构推论：** 「记忆只给内容不给分数」让提示词简洁，但模型无法判断哪条记忆更可信，也无法溯源。

**而有一处主核明显更强：「配置与上下文的来源要可查询」。** 主核（多模态数据库内核 `engine/db/`）对应 PG 的 `pg_settings.source`——每个生效配置的来源（配置文件 / ALTER SYSTEM / 启动参数）可查；vanna 的最终系统提示词是运行时拼出来的字符串，没有「哪段来自基础提示词、哪段来自工具检测、哪段来自记忆召回」的结构化来源视图，出问题只能打印全文猜。

对 agent 工程最直接的价值有五条。其一，**提示词随能力动态生成**，避免能力与指令漂移。其二，**把工作流写成 MUST 指令**而非隐式约定。其三，**旁路增强要可降级**，不能拖垮主链路。其四，**避免模型重复输出已展示的结果**。其五，**提示词来源要可追溯**，参考主核的 `pg_settings.source` 记录每段上下文的出处。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/core/system_prompt/default.py` | `DefaultSystemPromptBuilder` | 按工具清单动态生成系统提示词 |
| `src/vanna/core/system_prompt/default.py` | `build_system_prompt` | 三个 has_* 开关控制 MEMORY SYSTEM 段 |
| `src/vanna/core/enhancer/default.py` | `DefaultLlmContextEnhancer` | 记忆增强器 |
| `src/vanna/core/enhancer/default.py` | `enhance_system_prompt` | 召回 5 条文本记忆并追加上下文 |
| `src/vanna/core/agent/agent.py` | `enhance_user_messages` | 第二次增强的默认 NoOp 落点 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Prompt Engineering 指南](https://platform.openai.com/docs/guides/prompt-engineering)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

提示词增强与主核（多模态数据库内核 `engine/db/`）在「**运行时上下文如何被组装并解释**」这个问题上同构，但主核让来源可查询，vanna 只产出最终字符串。

**其一，动态提示词与 `pg_settings.source` 对照。** `build_system_prompt` 根据工具清单拼装内容，对应 PG 按配置来源决定生效值；区别在于 PG 能回答「这个值从哪来」，vanna 无法拆分提示词的来源段。

**其二，记忆召回与索引检索对照。** `search_text_memories(limit=5)` 把相关领域知识追加到提示词，像主核 `index/` 层检索后把候选交给 `query/` 层——**检索是生成的前置阶段**，但主核能 `EXPLAIN` 检索路径，vanna 看不到召回细节。

**其三，失败降级与 `wait_event_type` 对照。** 记忆搜索失败只 warning、不中断，对应主核把异常等待归类为可观测事件——**旁路故障要可见**，vanna 只写日志。

**其四，MUST 指令与约束强制对照。** 「BEFORE executing any tool ... MUST first call」是提示词级约束，对应主核的 `CHECK` 约束；提示词约束靠模型遵守，CHECK 由内核强制执行——**两者强度不同**。

**其五，避免重复输出与协议层对照。** 「raw result is shown to the user outside of your response」是提示词层的冗余规避，对应主核 SPI 把结果直接返回通道而非塞进日志——**输出通道要职责单一**。

对 agent 工程最直接的价值有五条。其一，**提示词随能力清单生成**。其二，**关键流程用 MUST 指令**。其三，**旁路增强失败可降级**。其四，**提示词来源要可追溯**。其五，**提示词约束不等于硬约束**，关键正确性仍需代码层保障。
