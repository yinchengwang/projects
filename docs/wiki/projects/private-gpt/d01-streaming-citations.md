---
project: private-gpt
feature: streaming-citations
title: 流式增量引用抽取
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/chat/processors/events/citations/citations.py
    symbols: [process_citations, RawContentBlockDeltaEvent, TextDelta, ThinkingDelta, extract_citations_by_original_text, citation_indices]
  - path: private_gpt/components/engines/citations/utils.py
    symbols: [ORIGINAL_START_TOKEN, ORIGINAL_END_TOKEN, SHORTER_ID_LENGTH, generate_shorter_id, extract_citations_by_original_text]
---
## 一句话职责

在 SSE 流式输出的每个文本/思考增量上抽取引用并转成带属性的 `<citation>` 标签，让引用与生成同步可见而不是回答结束后再补。

## 机制是什么

**private-gpt 的引用不是「生成完再解析」，而是「边生成边解析」。** `process_citations` 是一个 async generator，包住上游的 `event_generator`，对三类事件做不同处理：`RawContentBlockStartEvent` 重置 `send_text` / `send_citations` / `current_text` / `last_delta_type`；`RawContentBlockDeltaEvent`（且 `event.delta` 存在）按 `TextDelta` 或 `ThinkingDelta` 分别累积 `current_text`，调用 `extract_citations_by_original_text` 得到 `(cleaned_text, current_citations, citation_indices)`；`RawContentBlockStopEvent` 与生成器结束时再做一次 `is_final=True` 的最终抽取。

**增量去重的办法是「前缀切片」。** 每次抽取返回的是**从头到当前的完整 cleaned_text 与完整 citations 列表**，代码用 `delta_text = cleaned_text[len(send_text):]` 与 `delta_citation = current_citations[len(send_citations):]` 只取新增部分，然后 `event.delta = TextDelta.from_citations(delta_text, delta_citation)`（ThinkingDelta 同理），并更新 `send_text = cleaned_text`、`send_citations.extend(delta_citation)`。**「全量重算 + 前缀差量发送」让流式增量始终保持正确，即使早期引用被后续 token 修正**。

**引用标记是「原文 token + 短 ID」。** `utils.py` 定义 `ORIGINAL_START_TOKEN = "["`、`ORIGINAL_END_TOKEN = "]"`、`SHORTER_ID_LENGTH = 4`、`DEFAULT_SPLIT_CITATION_TOKEN = ","`。`generate_shorter_id(index, node_id, length)` 有两种模式：`NUMERICAL_SHORTER_ID`（来自 `settings().chat.numerical_shorter_citations`）为真时返回 `f"{index:0{length}}"` 的定宽数字；否则用 `random.Random(x=node_id)` 以 node_id 为种子生成 4 位大写字母+数字。**docstring 说这是为了「reduce token usage in the citation references and reduce the length of the citation references」**。

**`extract_citations_by_original_text` 把文本解析成结构化引用。** 它构造 `CitationTextParser(documents, format_cite, start_token=..., end_token=..., separator=split_token, identifier_length=shorter_id_length, citation_indices=citation_indices, ...)`，调用 `parser.parse(text, final=is_final)` 得到 `(result, updated_indices)`，再 `return result, _extract_citations_from_text(result), updated_indices`。`format_cite` 把引用渲染成 `<citation id='...' index='...' artifact_id='...' source_id='...' correlation_id='...'></citation>`——**过滤掉 None 字段后才拼属性**。**引用带完整溯源字段（artifact/source/correlation），而不是简单编号**。

## 怎么实现的

**`process_citations` 的所有抽取都走 `await asyncio.to_thread(...)`**，把 CPU 密集的正则/解析放到线程池，避免阻塞事件循环。**这是流式服务的正确做法**。

**`citation_indices` 是跨增量传递的状态。** 每个 delta 到来时 `if not citation_indices: citation_indices = citation_indices_fn() if citation_indices_fn else {}`，然后把上一次返回的 `updated_indices` 继续传给下一次抽取。**这样解析器能记住「某个短 ID 已经分配给了哪篇文档」，避免同一引用在流里反复重新解析**。

**`documents_fn()` 每次增量都重新调用**，拿当前可用的文档列表——**因为工具调用可能在流中途返回新文档**。若 `current_documents` 为空则跳过抽取，直接透传原事件。

**最终兜底在两处**：`RawContentBlockStopEvent` 分支里用 `last_delta_type` 决定最终 delta 用 `TextDelta.from_citations` 还是 `ThinkingDelta.from_citations`；生成器尾部在所有事件处理完后，若还有 `current_documents and current_text` 再做一次 `is_final=True` 抽取并更新 `send_text`/`send_citations`，最后调用 `callback(send_text, send_citations)`。**双保险确保最后一段文本不会因为没有 stop 事件而丢失引用**。

**`generate_shorter_id` 的随机种子是 node_id 而不是全局随机**：同一节点每次得到相同短 ID（可复现），不同节点大概率不同；定宽模式则用 index 保证紧凑。**「短 ID 稳定且紧凑」是降低 token 成本与提高引用可读性的关键**。

## 关键取舍

**源码事实：** `private_gpt/components/chat/processors/events/citations/citations.py`（169 行）的 `process_citations` 对每个 `RawContentBlockDeltaEvent` 用 `asyncio.to_thread(extract_citations_by_original_text, text=current_text, documents=..., citation_indices=..., is_final=False)`，并用 `delta_text = cleaned_text[len(send_text):]` / `delta_citation = current_citations[len(send_citations):]` 做差量。`private_gpt/components/engines/citations/utils.py`（522 行）定义 `ORIGINAL_START_TOKEN = "["` / `ORIGINAL_END_TOKEN = "]"` / `SHORTER_ID_LENGTH = 4`，`generate_shorter_id` 在 `NUMERICAL_SHORTER_ID` 为真时返回定宽数字，否则 `random.Random(x=node_id)` 生成 4 位 ID；`format_cite` 渲染 `<citation id='...' index='...' artifact_id='...' source_id='...' correlation_id='...'></citation>`。

**架构推论：** 「全量重算 + 前缀差量」保证一致性，但**每个 token 都重跑一遍解析**，长回答时 CPU 成本随文本长度平方增长——`to_thread` 只是缓解而非消除。

**架构推论：** 「短 ID 4 位」降低 token 成本，但**随机模式有碰撞概率**（36^4 约 168 万组合），文档很多时可能重复。

**架构推论：** 「引用带 artifact/source/correlation 字段」比纯编号强，但**依赖调用方正确填充 metadata**——`filtered_data` 只过滤 None，不校验字段真实性。

**架构推论：** 「documents_fn 每次重取」支持动态文档集，但**若中途文档集合变化，早期引用可能指向已不存在的文档**——没有失效机制。

**而有一处主核明显更强：「引用目标必须能被验证存在」。** private-gpt 的 `format_cite` 只是把 doc 的 metadata 拼成标签，**没有「引用的 source_id 是否真的存在于本次检索结果」的校验**；PG 的外键约束会在写入时检查被引用行是否存在。

对 agent 工程最直接的价值有五条。其一，**「引用要随流式输出同步生成」**：不要等回答结束再补。其二，**「全量重算 + 差量发送」**：保证增量一致性。其三，**「引用 ID 要短且稳定」**：降低 token 成本。其四，**「溯源字段要完整」**：artifact/source/correlation 缺一不可。其五，**「引用目标要能验证存在」**：agent 引用要有外键式校验。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/chat/processors/events/citations/citations.py` | `process_citations` | 流式事件引用抽取器 |
| `private_gpt/components/chat/processors/events/citations/citations.py` | `RawContentBlockDeltaEvent` | 增量事件类型 |
| `private_gpt/components/chat/processors/events/citations/citations.py` | `TextDelta` / `ThinkingDelta` | 文本/思考增量 |
| `private_gpt/components/chat/processors/events/citations/citations.py` | `citation_indices` | 跨增量解析状态 |
| `private_gpt/components/engines/citations/utils.py` | `ORIGINAL_START_TOKEN` | 引用起始标记 `[` |
| `private_gpt/components/engines/citations/utils.py` | `ORIGINAL_END_TOKEN` | 引用结束标记 `]` |
| `private_gpt/components/engines/citations/utils.py` | `SHORTER_ID_LENGTH` | 短 ID 长度（4） |
| `private_gpt/components/engines/citations/utils.py` | `generate_shorter_id` | 稳定短 ID 生成 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 流式引用源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/chat/processors/events/citations/citations.py)
- [PostgreSQL 外键约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

private-gpt 的流式引用抽取与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**引用关系要结构化且可溯源**」这个问题上同构。

**「`<citation>` 标签带 artifact/source/correlation」在主核里有对应：PG 的外键与复合主键。** 引用标签把多个溯源字段打包，类似外键元组指向被引用行；**但 private-gpt 只生成标签、不校验目标存在**，PG 的 `REFERENCES` 在插入时强制检查。

**「短 ID 映射」在主核里有对应：`pg_class.oid` 与 `pg_depend`。** 短 ID 是文档的紧凑代理，OID 是对象的紧凑代理，**但 OID 由系统分配且全局唯一**，4 位随机短 ID 有碰撞风险。

**「全量重算 + 差量发送」在主核里有对应：`MATERIALIZED VIEW` 增量刷新与 `EXPLAIN ANALYZE`。** **「维护完整状态、只输出变化」**是共同思路。

**「to_thread 避免阻塞事件循环」在主核里有对应：异步 I/O 与 `pg_stat_activity.wait_event_type`。** **「CPU 密集操作不能阻塞服务主线程」**是共同纪律。

**而有一处主核明显更强：「引用目标必须能被验证存在」。** private-gpt 的 `format_cite` 只拼 metadata，**没有校验 source_id 是否真在本次检索结果里**；PG 的外键约束在存储层强制，且 `pg_constraint` 可查询约束定义。

对 agent 工程最直接的价值有五条。其一，**「引用要随流式输出同步生成」**。其二，**「全量重算 + 差量发送」**：保证增量一致。其三，**「引用 ID 要短且稳定」**：降 token 成本。其四，**「溯源字段要完整」**：artifact/source/correlation。其五，**「引用目标要能验证存在」**：外键式校验。**
