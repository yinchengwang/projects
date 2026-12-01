---
project: private-gpt
feature: memory-condensation
title: 会话记忆压缩与裁剪
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py
    symbols: [condense_chat_history, CondenseResponse, CACHE_CONDENSE_STRATEGY, _byte_upper_bound, trim_to_last_tldr]
  - path: private_gpt/components/memory/trimming_memory.py
    symbols: [TrimmingMemory, TrimStrategy, DEFAULT_TOKEN_LIMIT_RATIO, validate_memory]
---
## 一句话职责

在会话历史 token 超限时先按 TLDR 裁剪旧消息，再按策略压缩为摘要，并在裁剪时保留 system 消息与消息序列完整性。

## 机制是什么

**private-gpt 有两套记忆治理机制，分别处理「压缩」与「裁剪」。** `condense_chat_history`（tldr_processor.py，294 行）是**压缩路径**：先 `get_system_and_conversation_messages(chat_history)` 把 system 消息与对话历史分开，然后第一步 `conversation_history = await asyncio.to_thread(trim_to_last_tldr, conversation_history)`——**把上一条 TLDR 之前的旧消息丢掉，只保留最近一次摘要及其后内容**。

**压缩前有「无需 tokenizer 的快速跳过」。** `_byte_upper_bound(chat_history, tools)` 用 UTF-8 字节长度给 prompt token 数算上界：从 `_TEMPLATE_TOKENS_FIXED = 256` 起，每条消息加 `_TEMPLATE_TOKENS_PER_MESSAGE = 16`，每个 TextBlock 加 `len(block.text.encode())`，tool 也计入；**若遇到非 TextBlock（图片/音频）直接返回 `sys.maxsize`，因为「no byte bound」**。判定逻辑是 `byte_bound <= max_length` 或 `byte_bound // _MIN_BYTES_PER_TOKEN <= max_length * _HEURISTIC_FILL`（`_MIN_BYTES_PER_TOKEN = 2`、`_HEURISTIC_FILL = 0.75`）时直接返回不压缩，**注释解释「tokenizer 是远程调用且会渲染整段对话，字节数在明显安全时可以省掉它」**。

**system 消息单独扣除预算。** 若 `estimate_token_count(system_messages) >= max_length`，抛 `ValueError("System messages alone exceed the maximum length. Cannot condense conversation history.")`；否则 `remaining_max_length -= system_token_count`。**「system 消息不可压缩且优先占预算」**。

**策略是可注册/可缓存的。** `CACHE_CONDENSE_STRATEGY: dict[str, BaseMemoryStrategy] = {}` 缓存策略实例；`condense_strategy` 为空时按 `strategy_type`（`CondenseStrategyType.from_string`）查缓存，未命中则 `get_condense_memory_strategy(strategy_type, ...)` 创建。`BaseMemoryStrategy`（base_strategy.py）有 `get_memory` 抽象方法，`register_condense_strategy` 可注册新策略。

**`TrimmingMemory`（trimming_memory.py，369 行）是裁剪路径**：`TrimStrategy` 枚举有 `FIRST`（保留最早消息）与 `LAST`（保留最新消息）两种；`DEFAULT_TOKEN_LIMIT_RATIO = 0.75`、`DEFAULT_TOKEN_LIMIT = 3000`。`validate_memory` 是 `model_validator(mode="before")`，强制 `token_limit > 0`、必须提供 `tokenizer_fn`、默认 `_default_text_splitter`，并拒绝 `start_on` 或 `include_system` 与 `FIRST` 策略组合。**「配置冲突在构造期就拒绝」**。

## 怎么实现的

**`condense_chat_history` 返回的是 `AsyncGenerator[CondenseResponse]`**，`CondenseResponse` 含 `is_condensed`、`chat_history`、`condense_blocks` 三个字段。**流式返回让压缩过程可以把「摘要块」边生成边发出**，而不是等全部摘要完成。

**快速跳过之外还有 span 观测**：判定不压缩时 `set_span_attributes(pgpt.condensation.max_tokens=..., pgpt.condensation.byte_bound=..., pgpt.condensation.messages_before=..., pgpt.condensation.needed=False)`。**「为什么没压缩」也有可观测记录**。

**`TrimmingMemory.aget(input, initial_token_count=0)` 先校验 `initial_token_count > self.token_limit` 抛错，再算 `max_tokens = self.token_limit - initial_token_count`**，按策略调 `_trim_first_max_tokens` 或 `_trim_last_max_tokens`。`_trim_last_max_tokens` 先处理 `end_on` 约束，再逐条算 token 直到超限；`allow_partial=True` 时用 `_try_include_partial_message` 按 `text_splitter`（默认按换行切）尝试塞进部分消息。**「partial 支持」让最后一条消息可以被截断而不是丢弃**。

**`from_defaults` 里若有 `llm` 则用 `int(llm.metadata.context_window * DEFAULT_TOKEN_LIMIT_RATIO)` 自动定 token 上限**——**记忆预算与模型上下文窗口绑定**，与切分器的 `0.9 × embed context window` 是同一纪律。

## 关键取舍

**源码事实：** `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py`（294 行）定义 `CondenseResponse`（字段 `is_condensed` / `chat_history` / `condense_blocks`）、`CACHE_CONDENSE_STRATEGY`、`_TEMPLATE_TOKENS_PER_MESSAGE = 16`、`_TEMPLATE_TOKENS_FIXED = 256`、`_MIN_BYTES_PER_TOKEN = 2`、`_HEURISTIC_FILL = 0.75`；`_byte_upper_bound` 遇非 TextBlock 返回 `sys.maxsize` 并注释「images/audio: no byte bound」。第一步 `trim_to_last_tldr` 用 `asyncio.to_thread` 调用。`private_gpt/components/memory/trimming_memory.py`（369 行）定义 `TrimStrategy.FIRST` / `LAST`、`DEFAULT_TOKEN_LIMIT_RATIO = 0.75`、`DEFAULT_TOKEN_LIMIT = 3000`，`validate_memory` 拒绝 `start_on` / `include_system` 与 `FIRST` 组合。

**架构推论：** 「字节上界快速跳过」用保守近似省掉远程 tokenizer 调用，但**对图片/音频直接返回 maxsize 意味着永远走精确计数**——多模态会话的成本更高。

**架构推论：** 「TLDR 优先裁剪」保留最近摘要而非全量历史，**信息有损但 token 可控**；摘要质量直接决定后续回答质量。

**架构推论：** 「system 消息不可压缩且单独扣预算」是正确的优先级，但**system 过长时直接抛错**——把配置问题变成运行时异常。

**架构推论：** 「FIRST 策略禁止 include_system/start_on」是构造期防御，但**LAST 策略下这些约束的语义并不自动保证序列合法**——`guarantee_valid_message_sequence` 在另一个模块兜底。

**而有一处主核明显更强：「状态变化要可观测且可回滚」。** private-gpt 的压缩直接改写 chat_history，**没有「压缩前的历史版本」可回退**；PG 的 MVCC 让 `UPDATE` 保留旧版本直到 VACUUM，`pg_stat_activity` 还能看到当前事务状态。

对 agent 工程最直接的价值有五条。其一，**「记忆要有预算且与模型窗口绑定」**：0.75 倍上下文窗口。其二，**「压缩前先做廉价跳过」**：字节上界省远程调用。其三，**「system 消息优先保留」**：不可压缩且先扣预算。其四，**「配置冲突构造期拒绝」**：`validate_memory`。其五，**「状态变化要可观测可回退」**：agent 压缩历史要留版本。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `condense_chat_history` | 压缩主流程（AsyncGenerator） |
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `CondenseResponse` | 压缩结果结构 |
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `CACHE_CONDENSE_STRATEGY` | 策略实例缓存 |
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `_byte_upper_bound` | 字节上界快速跳过 |
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `trim_to_last_tldr` | 按 TLDR 裁剪旧消息 |
| `private_gpt/components/memory/trimming_memory.py` | `TrimmingMemory` | token 裁剪记忆 |
| `private_gpt/components/memory/trimming_memory.py` | `TrimStrategy` | FIRST/LAST 策略 |
| `private_gpt/components/memory/trimming_memory.py` | `validate_memory` | 构造期配置校验 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 记忆压缩源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

private-gpt 的会话记忆压缩与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**有限资源下的状态治理**」这个问题上同构。

**「token 预算 = 0.75 × context window」在主核里有对应：`shared_buffers` 与 `work_mem` 的内存预算。** **「资源上限要绑定系统参数」**是共同纪律。

**「TLDR 裁剪旧消息」在主核里有对应：`VACUUM` 回收死元组与 `pg_repack`。** 都是「丢掉旧状态保留有效状态」，**但 VACUUM 不丢仍可见的数据，TLDR 裁剪是有损压缩**。

**「字节上界快速跳过」在主核里有对应：`EXPLAIN` 的成本估算与 `pg_stat_statements`。** **「用廉价估算避免昂贵精确计算」**是共同思路。

**「system 消息单独扣预算」在主核里有对应：`pg_settings` 的 `context` 分类与 `ALTER SYSTEM` 的优先级。** **高优先级配置不可被普通操作覆盖**。

**而有一处主核明显更强：「状态变化要可观测且可回滚」。** private-gpt 的压缩直接改写 chat_history，**没有压缩前版本可回退**；PG 的 MVCC 保留旧版本直到 VACUUM，`pg_stat_activity` 还能看到事务状态。

对 agent 工程最直接的价值有五条。其一，**「记忆要有预算且与模型窗口绑定」**。其二，**「压缩前先做廉价跳过」**。其三，**「system 消息优先保留」**。其四，**「配置冲突构造期拒绝」**。其五，**「状态变化要可观测可回退」**：agent 压缩历史要留版本。**
