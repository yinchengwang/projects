---
project: mem0
feature: fact-extraction
title: LLM 驱动的事实抽取
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [_should_use_agent_memory_extraction, parse_messages, remove_code_blocks, extract_json]
  - path: mem0/configs/prompts.py
    symbols: [ADDITIVE_EXTRACTION_PROMPT, generate_additive_extraction_prompt, AGENT_CONTEXT_SUFFIX]
  - path: mem0/memory/utils.py
    symbols: [get_fact_retrieval_messages, normalize_facts]
---
## 一句话职责

用 LLM 把对话压成一组「自包含、带上下文的事实」：把用户与助手消息序列化成结构化提示词，要求 JSON 输出，再用多层兜底解析成可落库的文本列表。

## 机制是什么

**当前 OSS 主路径是「纯 ADD 抽取」**，不是早期的 ADD/UPDATE/DELETE 三决策。提示词 `ADDITIVE_EXTRACTION_PROMPT`（`configs/prompts.py` 468 行起）自称：

> You are a Memory Extractor — a precise, evidence-bound processor ... Your sole operation is ADD

**它从两类消息抽取**：user 消息提供个人事实、偏好、计划、经历；assistant 消息提供具体推荐、日程、研究结果、达成的约定。提示词明确排除「vague assistant characterizations」「Generic assistant acknowledgments」「Assistant meta-commentary」。

**「上下文丰富」是刻意设计**：提示词要求每条记忆自包含，因为 `add()` 的 docstring 说抽取结果用于 future personalization——**脱离对话还能读懂的事实才有长期价值**。时间锚点用 `Observation Date`（对话发生时间）而非 `Current Date`：

> CRITICAL: "User went to Paris last week" is useless 6 months later. "User went to Paris the week of May 15, 2023" is meaningful forever.

**agent 场景有专属提示词分支**：`_should_use_agent_memory_extraction`（739–758 行）判断「有 agent_id 且消息里有 assistant 角色」，为真时在 system prompt 后拼 `AGENT_CONTEXT_SUFFIX`。

**旧的抽取辅助函数仍在源码里但不在主路径**：`mem0/memory/utils.py` 的 `get_fact_retrieval_messages` 按 `is_agent_memory` 选 `USER_MEMORY_EXTRACTION_PROMPT` / `AGENT_MEMORY_EXTRACTION_PROMPT`，`normalize_facts` 兼容小模型返回 `{"fact": ...}` / `{"text": ...}` 对象而非字符串的情况——**这是历史兼容层，主路径已改用生成式 prompt + JSON 解析**。

## 怎么实现的

**`_add_to_vector_store`（881 行起）的 Phase 1–2 是抽取核心。**

Phase 1 做上下文收集：

```python
session_scope = _build_session_scope(filters)
last_messages = self.db.get_last_messages(session_scope, limit=10)
parsed_messages = parse_messages(messages)
```

`parse_messages`（`memory/utils.py` 61–76 行）把消息压成 `role: content\n` 文本，跳过 `content is None` 的 tool-call 消息，跳过 system 内容的抽取但保留在文本里。

Phase 2 调 LLM：

```python
response = self.llm.generate_response(
    messages=[{"role":"system","content":system_prompt},
              {"role":"user","content":user_prompt}],
    response_format={"type":"json_object"},
)
```

`generate_additive_extraction_prompt`（`prompts.py` 1016–1062 行）按固定顺序拼 7 个 section：`## Summary` / `## Last k Messages` / `## Recently Extracted Memories` / `## Existing Memories` / `## New Messages` / `## Observation Date` / `## Current Date`，可选 `## Custom Instructions` 与语言要求。**顺序本身就是上下文优先级的表达**。

**解析有三层兜底**（974–986 行）：先 `remove_code_blocks` 去掉 ```json 包裹与 `<think>...</think>`；再 `json.loads(response, strict=False).get("memory", [])`；JSONDecodeError 时用 `extract_json` 从首个 `{` 到末个 `}` 截取后重试。**任何异常都降级为空列表，不会让整条 add 崩掉**。

**但 LLM 调用失败不是降级而是抛错**（957–971 行）：源码注释解释了 2026 年的修复——

> The original silent ``return []`` made upstream callers unable to distinguish "LLM unavailable" (429/5xx/timeout) from "LLM extracted no facts"

改为 `raise LLMError(...)`。**「抽取为空」与「服务不可用」必须可区分**，这是从事故里学来的教训。

## 关键取舍

**源码事实：** `mem0/configs/prompts.py`（1062 行）的 `ADDITIVE_EXTRACTION_PROMPT`（468 行）声明「Your sole operation is ADD」，并要求「Every piece of memorable information must be captured」。`generate_additive_extraction_prompt`（1016 行）按 `Summary → Last k → Recently Extracted → Existing → New Messages → Observation Date → Current Date` 拼段。`mem0/memory/main.py` 957–971 行对 LLM 失败 `raise LLMError`，注释引用原来静默 `return []` 的问题；974–986 行用 `remove_code_blocks` + `json.loads(strict=False)` + `extract_json` 三层解析兜底。`mem0/memory/utils.py` 90–112 行 `normalize_facts` 兼容 `{"fact":...}` / `{"text":...}` 形状，注释说明「Smaller LLMs (e.g. llama3.1:8b) sometimes return facts as objects」。

**架构推论：** 「纯 ADD + 下游去重」把冲突决策从 LLM 移到确定性代码——**让模型只做擅长的语义判断，让代码做可靠的去重**。

**架构推论：** 「自包含事实」牺牲存储效率换检索质量：**长事实更易独立命中查询**。

**架构推论：** 「时间锚定到 Observation Date」避免相对时间在几个月后失效——**记忆要有绝对时间坐标**。

**架构推论：** 「解析降级、调用失败抛错」区分了数据问题与服务问题——**静默降级会掩盖故障**。

**而有一处主核明显更强：** 主核的词法/语法分析器对 malformed SQL 给出精确语法错误与位置；mem0 对 LLM 输出只做「尽力解析」，**解析失败后没有结构化错误报告、无法追溯是哪一段提示词导致的**——主核的 `lexer.c`/`parser.c` 错误定位更可诊断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/configs/prompts.py` | `ADDITIVE_EXTRACTION_PROMPT` | 纯 ADD 抽取系统提示（468 行） |
| `mem0/configs/prompts.py` | `generate_additive_extraction_prompt` | 七段式用户提示（1016 行） |
| `mem0/memory/main.py` | `_should_use_agent_memory_extraction` | agent 提示词分支（739 行） |
| `mem0/memory/utils.py` | `remove_code_blocks` / `extract_json` | 输出解析兜底 |

## 参考

- [Mem0 源码：mem0/configs/prompts.py](https://github.com/mem0ai/mem0/blob/main/mem0/configs/prompts.py)
- [OpenAI Structured Outputs 文档](https://platform.openai.com/docs/guides/structured-outputs)
- [Mem0 文档：Memory 工作原理](https://docs.mem0.ai/core-concepts/overview)

## 与主核 / AI 的关系

LLM 事实抽取与主核的解析层在「非结构化输入怎么变成可信结构化数据」这一问题上同构。

**其一，结构化输出作为契约。** `response_format={"type":"json_object"}` 对应主核 SQL 语法的确定性——**输入协议越严格，下游越简单**。

**其二，多层解析兜底。** `remove_code_blocks` → `json.loads` → `extract_json` 的降级链对应主核 `lexer.c` → `parser.c` 的分层错误处理——**每层只解决一类畸形**。

**其三，错误分类。** 「解析失败降级为空、调用失败抛 LLMError」对应主核 SQLSTATE 把语法错误与连接错误分开——**可恢复与不可恢复必须区分**。

**其四，时间锚定。** `Observation Date` 对应主核 `db_ts.c` 的时间模态：记忆要有绝对时间坐标，否则相对时间会腐坏。

**其五，能力探测差距。** 主核 `EXPLAIN ANALYZE` 能看解析后的执行树；mem0 抽取后只看「有没有 memory 键」，**没有抽取质量的可观测信号**。

**而有一处主核明显更强：** 主核的 `pg_settings.source` 让「规则从哪来」可追溯；mem0 的 `custom_instructions` 与提示词拼接后不可逆，**无法回答这次抽取用了哪条自定义规则**。

对 agent 工程的五条启示。其一，**让模型只做语义判断**：ADD/去重决策交给确定性代码。其二，**事实要自包含**：脱离对话仍可读。其三，**时间绝对化**：用事件时间而非当前时间。其四，**解析失败与调用失败分级**：静默降级会掩盖故障。其五，**提示词版本要可追踪**：agent 输出的schema与规则变更都要能复盘。
