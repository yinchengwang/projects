---
project: graphiti
feature: llm-prompts
title: LLM 客户端与提示词库
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/llm_client/client.py
    symbols: [LLMClient, generate_response, _clean_input, _apply_attribute_extraction_preamble]
  - path: graphiti_core/llm_client/config.py
    symbols: [LLMConfig, ModelSize]
  - path: graphiti_core/llm_client/cache.py
    symbols: [LLMCache]
  - path: graphiti_core/prompts/lib.py
    symbols: [PromptLibrary, create_prompt_library, _builtin_specs, PromptSpec, validate_prompt_library]
  - path: graphiti_core/prompts/models.py
    symbols: [ChatPrompt, Message, PromptSpec]
  - path: graphiti_core/prompts/summarize_nodes.py
    symbols: [summarize_pair, summaries]
---
## 一句话职责

用统一的 `LLMClient` 收口所有模型调用——注入 schema、清洗输入、缓存、重试、tracing，并通过可版本化、可覆盖的 `PromptLibrary` 管理所有提示词。

## 机制是什么

**Graphiti 把「模型调用」与「提示词定义」分成两层，各自有明确契约。**

`LLMClient`（`llm_client/client.py`，310 行）是抽象基类，构造时接收 `LLMConfig`，持有 `model` / `small_model` / `temperature` / `max_tokens` / `cache_enabled` / `tracer` / `token_tracker`。`generate_response` 是统一入口：可选 `response_model` 时把 `response_model.model_json_schema()` 序列化后追加到最后一条消息（「Respond with a JSON object in the following format: ...」）；追加 `get_extraction_language_instruction(group_id)`；逐条消息跑 `_clean_input`。

**`_clean_input` 是防御性输入清洗**：先 `input.encode('utf-8', errors='ignore').decode('utf-8')` 去掉非法 UTF-8，再删零宽字符 `\u200b\u200c\u200d\ufeff\u2060`，最后过滤 ord < 32 的控制字符（保留 `\n\r\t`）——**模型输入不能携带不可见字符**。

**`_apply_attribute_extraction_preamble` 是针对真实失败模式的补丁**：docstring 详细记录客户用 `Field(description=...)` 描述「电话号码，逗号分隔」时，模型会把描述文本本身当值填进去；于是给 system message 追加带唯一 sentinel `<<graphiti.attr_extraction.preamble.v1>>` 的说明，明确「Field descriptions ... are NEVER themselves valid values」，且幂等（sentinel 在就跳过）。

**重试策略在 `_generate_response_with_retry`**：`stop_after_attempt(4)`、`wait_random_exponential(multiplier=10, min=5, max=120)`、`retry_if_exception(is_server_or_retry_error)`、`reraise=True`——只重试服务端/限流错误，`httpx.HTTPStatusError` 与 `RateLimitError` 在包装层被显式重抛。

**`PromptLibrary` 是可覆盖的提示词仓库**（`prompts/lib.py`，620 行）：`ChatPromptLibrary` ABC 声明 8 个 prompt 组（extract_nodes / dedupe_nodes / extract_edges / extract_nodes_and_edges / dedupe_edges / summarize_nodes / summarize_sagas / eval）与 `specs`；`DefaultChatPromptLibrary` 提供内置实现；`create_prompt_library(overrides)` 做部分覆盖，要求覆盖函数返回 `ChatPrompt`，否则抛带迁移说明的 `TypeError`。

**`PromptSpec` 的「schema 不可覆盖」是重要纪律**：`validate_prompt_library` 逐个核对 `BUILTIN_PROMPT_SPECS`，若覆盖库的 `response_model` 或 `dynamic_schema` 不一致就抛「Prompt schema overrides are not allowed」——**只许改提示词文本，不许改输出契约**。

## 怎么实现的

**`generate_response` 的完整顺序**：先 `_apply_attribute_extraction_preamble(messages, attribute_extraction)`；若有 `response_model`，把 JSON Schema 追加到 `messages[-1].content`；`messages[0].content += get_extraction_language_instruction(group_id)`；所有消息 `_clean_input`；然后 `with self.tracer.start_span('llm.generate')`，写入 `llm.provider` / `model.size` / `max_tokens` / `cache.enabled` / `prompt.name`。

**缓存用 `_get_cache_key`**：`json.dumps([m.model_dump() for m in messages], sort_keys=True)` 拼上 model 名做 MD5（`usedforsecurity=False`）。命中时 `span.add_attributes({'cache.hit': True})` 并直接返回，否则 `cache.hit: False`；写入在 `_generate_response_with_retry` 成功后。`LLMCache` 实现在 `llm_client/cache.py`（69 行）。

**`ModelSize` 只有 `small` / `medium` 两档**（`LLMConfig` 的 `small_model` 用于轻量提示词），但 docstring 提醒使用 `llm_runtime` 路由时 `model_size` 不再选小模型——**两套调用路径语义不同，不能混用**。

**`ChatPrompt` 是「system + user」的强类型对**（`prompts/models.py`，94 行）：`from_messages` 要求恰好两条且顺序为 system→user，否则抛 ValueError；`as_messages` 默认给 system 追加 `DO_NOT_ESCAPE_UNICODE` 说明以保留非 ASCII 字符。旧的 `VersionWrapper` 仍支持 `list[Message]`，但新的覆盖必须返回 `ChatPrompt`。

**`_builtin_specs` 是固定 name → response_model 注册表**：如 `extract_nodes.extract_message → ExtractedEntities`、`dedupe_nodes.nodes → NodeResolutions`、`extract_edges.extract_timestamps → EdgeTimestamps`，其中 `extract_attributes` 标 `dynamic_schema=True`（因为属性 schema 来自用户自定义类型）。

**`summarize_nodes` 的 `summarize_pair` / `summary_description`** 是社区摘要与 saga 摘要共用的提示词函数，返回 `Summary` / `SummaryDescription` 模型——`community_operations.py` 的 `summarize_pair` 与 `generate_summary_description` 都走这里。

## 关键取舍

**源码事实：** `graphiti_core/llm_client/client.py`（310 行）`_generate_response_with_retry` 的 tenacity 参数是 `stop_after_attempt(4)` / `wait_random_exponential(multiplier=10, min=5, max=120)`；`_apply_attribute_extraction_preamble` 的 sentinel `<<graphiti.attr_extraction.preamble.v1>>` 与 docstring「Field descriptions ... are NEVER themselves valid values」；`_clean_input` 删除 `\u200b\u200c\u200d\ufeff\u2060` 与控制字符。`graphiti_core/prompts/lib.py`（620 行）`create_prompt_library` 要求「Override callables must return ChatPrompt」；`validate_prompt_library` 抛「Prompt schema overrides are not allowed」。`graphiti_core/prompts/models.py`（94 行）`ChatPrompt.from_messages` 要求「exactly two messages」。`graphiti_core/llm_client/config.py`（69 行）有 `ModelSize.small/medium` 与 `small_model`。

**架构推论：** 「schema 注入到最后一条消息」是 provider-agnostic 的做法，不依赖 OpenAI 的 `response_format`，代价是占用上下文且需要模型遵守文本指令。

**架构推论：** 「幂等 sentinel 前导」让第三方 provider 的子类也能安全调用，不必协调调用顺序——**用文本标记实现幂等，简单但脆弱（改文案要升 sentinel 版本）**。

**架构推论：** 「只重试服务端错误」避免对 4xx 请求错误做无意义重试，符合 LLM API 的计费现实。

**架构推论：** 「schema 不可覆盖」保证生产提示词互换时不改变输出契约，是 agent 系统可维护性的关键防线。

**而有一处主核明显更强：配置来源可查询。** PG 有 `pg_settings.source` / `ALTER SYSTEM` / `SET LOCAL` 能回答「这个参数是谁设的、作用范围多大」；Graphiti 的 client 配置来自构造参数 + 环境变量 + 实例 prompt_library 覆盖三条路径，没有统一的来源视图。

对 agent 工程最直接的价值有五条。其一，**LLM 调用要统一收口：schema/清洗/缓存/重试/tracing**。其二，**输入清洗要处理零宽字符与控制字符**。其三，**属性抽取要显式警告「描述不是值」**。其四，**提示词可覆盖但 schema 不可覆盖**。其五，**重试只针对服务端错误，别重试请求错误**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/llm_client/client.py` | `LLMClient` | 统一模型调用基类 |
| `graphiti_core/llm_client/client.py` | `generate_response` | 调用总入口 |
| `graphiti_core/llm_client/client.py` | `_clean_input` | 输入清洗 |
| `graphiti_core/llm_client/client.py` | `_apply_attribute_extraction_preamble` | 属性抽取防护 |
| `graphiti_core/llm_client/config.py` | `LLMConfig` / `ModelSize` | 配置与小模型档位 |
| `graphiti_core/llm_client/cache.py` | `LLMCache` | 响应缓存 |
| `graphiti_core/prompts/lib.py` | `PromptLibrary` / `ChatPromptLibrary` | 提示词库抽象 |
| `graphiti_core/prompts/lib.py` | `create_prompt_library` / `_builtin_specs` / `validate_prompt_library` | 覆盖与校验 |
| `graphiti_core/prompts/lib.py` | `PromptSpec` | 输出 schema 注册表 |
| `graphiti_core/prompts/models.py` | `ChatPrompt` / `Message` / `PromptSpec` | 提示词类型 |
| `graphiti_core/prompts/summarize_nodes.py` | `summarize_pair` / `summaries` | 摘要提示词 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/llm_client/client.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/llm_client/client.py)
- [Graphiti 源码：graphiti_core/prompts/lib.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/prompts/lib.py)
- [OpenAI Structured Outputs 文档](https://platform.openai.com/docs/guides/structured-outputs)

## 与主核 / AI 的关系

Graphiti 的 LLM 客户端与主核的配置/函数在概念上对应：都是「可注入的实现 + 固定契约」。但主核把配置来源与函数注册做成系统目录，Graphiti 用 Python 对象表达。

**`LLMConfig` / `ModelSize` 对应主核的 `pg_settings` 与 GUC。** PG 的每个参数有 `source`（default / user / ALTER SYSTEM / SET LOCAL）与上下文作用域；Graphiti 的配置来自构造参数、环境变量、运行时覆盖，没有来源视图——**调了什么模型、为什么调它，得翻代码**。

**`_generate_response_with_retry` 对应主核的重试/等待机制。** PG 的 `pg_locks` / `wait_event_type` 让等待可观察；Graphiti 的 tenacity 重试只打 warning 日志，没有「当前有几个请求在重试、背压如何」的系统视图。

**`LLMCache` 对应主核的 shared buffer / plan cache。** 两者都用键（缓存 key / 查询文本+计划）避免重复昂贵工作；PG 有 `pg_stat_user_tables` / `pg_prepared_statements` 可查命中，Graphiti 的 cache 只在 span 里记一次 `cache.hit`。

**`PromptSpec` 的「schema 不可覆盖」对应主核 catalog 的系统表保护。** PG 不允许普通用户改 `pg_attribute`；Graphiti 用 `validate_prompt_library` 拒绝改 `response_model`——**同一纪律：文本可改，结构不能改**。

**`ChatPrompt.from_messages` 的强类型对应主核的函数签名检查。** PG 在 `CREATE FUNCTION` 时确定参数类型，Graphiti 在 `from_messages` 里检查恰好两条 system→user 消息，把协议错误挡在调用前。

**有一处主核明显更强：配置与缓存的可观测性。** `pg_settings.source`、`pg_stat_activity`、`pg_prepared_statements` 让运维回答「谁设的、在等什么、缓存了什么」；Graphiti 的 LLM 层只能靠 tracer span 与 warning 日志。

对 agent 工程最直接的价值有五条。其一，**模型调用要统一入口**。其二，**输入清洗要处理不可见字符**。其三，**属性抽取要防「描述当值」**。其四，**提示词覆盖不能改输出 schema**。其五，**重试要区分服务端与请求错误**。
