---
project: r2r
feature: rag-generation
title: 引用感知的流式 RAG
page_type: feature
schema_version: 1
refs:
  - path: py/core/main/services/retrieval_service.py
    symbols: [rag, SearchResultsCollector]
  - path: py/core/utils/__init__.py
    symbols: [CitationTracker, extract_citations, find_new_citation_spans]
---
## 一句话职责

把检索结果格式化成带短 ID 的提示词上下文，生成回答后用 `CitationTracker` 抽取并去重引用，支持一次性返回或 SSE 流式输出。

## 机制是什么

**R2R 的 RAG 回答带「可点击引用」**：检索结果被格式化成 `Source ID [xxxxxxxx]: <text>`，模型在回答里用 `[短ID]` 引用，`rag()` 把短 ID 解析回完整结果对象。

**`CitationTracker` 是流式引用的核心**：`extract_citation_spans()` 用正则找 `[A-Za-z0-9]{7,8}`，`is_new_span()` **既检查又标记**——同一 span 不重复发射。

**`rag()` 一个方法覆盖两种形态**：`generation_config.stream=False` 走普通 LLM 调用返回 `RAGResponse`；`stream=True` 返回 SSE 异步生成器。

## 怎么实现的

非流式路径的关键步骤：

```python
collector = SearchResultsCollector()
collector.add_aggregate_result(aggregated_results)
context_str = format_search_results_for_llm(aggregated_results)
messages = await self.providers.database.prompts_handler.get_message_payload(
    system_prompt_name="system", task_prompt_name="rag",
    task_inputs={"query": query, "context": context_str}, ...)
response = await self.providers.llm.aget_completion(messages=messages, ...)
raw_sids = extract_citations(llm_text or "")
```

**提示词从数据库 `prompts_handler` 取，不在代码里硬编码**——**提示词是可管理资源**。

`RAGResponse.citations` 对每个短 ID 用 `_find_item_by_shortid()` 查回源对象：**遍历 `collector.get_all_results()`，用 `full_id_str.startswith(sid)` 前缀匹配**——**短 ID 是 UUID 的前 7 位**（`id_to_shorthand` 定义 `return str(id)[:7]`）。

流式路径的引用发射逻辑：

```python
partial_text_buffer += delta.content
new_citation_spans = find_new_citation_spans(partial_text_buffer, citation_tracker)
for cid, spans in new_citation_spans.items():
    for span in spans:
        is_new_citation = citation_tracker.is_new_citation(cid)
        payload = None
        if is_new_citation:
            source_obj = self._find_item_by_shortid(cid, collector)
            payload = dump_obj(source_obj)
            citation_payloads[cid] = payload
        citation_data = {"id": cid, "object": "citation", "is_new": is_new_citation,
                         "span": {"start": span[0], "end": span[1]}}
        if is_new_citation and payload:
            citation_data["payload"] = payload
```

**关键点**：`find_new_citation_spans` 在整个累计 buffer 上找引用，但 `CitationTracker` 记住已处理的 span，**所以每次只发射「新出现」的引用**；首次出现的引用带完整 payload，重复出现只带 id + span。**`is_new_citation` 还会修改 tracker 状态**——**检查即标记**。

`finish_reason == "stop"` 时用 `get_all_spans()` 汇总所有 span，发 `rag.final_answer` 事件与 `done` 事件。**`SearchResultsCollector` 保存结果引用，`citation_payloads` 缓存首次解析的 payload**——**避免重复查 collector**。

异常分支有细节：`"NoneType" in str(e)` 映射为 502「Server not reachable」，其余 500。

## 关键取舍

**源码事实：** `py/core/main/services/retrieval_service.py`（2091 行）`rag()` 用 `SearchResultsCollector` 保存结果、`format_search_results_for_llm` 生成 `Source ID [短ID]` 上下文、提示词从 `prompts_handler.get_message_payload` 取；非流式用 `extract_citations` 抽 `[A-Za-z0-9]{7,8}` 并 `_find_item_by_shortid` 前缀匹配；流式用 `find_new_citation_spans` + `CitationTracker.is_new_citation` 去重，首次带 payload、重复只带 id+span，结束时发 `rag.final_answer` 与 done。`py/core/utils/__init__.py`（237 行）`CitationTracker` 的 docstring 明确写「is_new_span both checks AND marks」，`id_to_shorthand` 取 UUID 前 7 位。

**架构推论：** 「检查即标记」把去重状态收敛在一个对象里——**调用方不用维护两个集合**。

**架构推论：** 「短 ID 前缀匹配」简化提示词大小——**但前缀碰撞概率随结果数增长**。

**架构推论：** 「提示词存数据库」让提示词可热更新——**但增加一次 DB 往返**。

**架构推论：** 「首次带 payload、重复带 span」是带宽优化——**前端只下载一次源对象**。

**而有一处主核明显更强：「引用目标要强制存在」。** R2R 的 `_find_item_by_shortid` 查不到就返回 `None`，**模型幻觉出一个 `[abcdefg]` 引用不会报错**；PG 的外键约束会**拒绝指向不存在行的引用**——**「引用有效性」在主核是约束层强制的，R2R 只是尽力解析**。

对 agent 工程最直接的价值有五条。其一，**「检查即标记的去重器」**：agent 流式事件去重用状态对象。其二，**「短 ID 引用」**：上下文用短标识降低 token。其三，**「提示词外部化」**：agent 提示词存 DB 可热更新。其四，**「首次带载荷、重复带位置」**：流式事件带宽优化。其五，**「引用目标要强制存在」**：agent 引用要校验真实存在。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/main/services/retrieval_service.py` | `rag` | 一次性/SSE 流式 RAG 主入口 |
| `py/core/main/services/retrieval_service.py` | `SearchResultsCollector` | 检索结果收集与短 ID 反查 |
| `py/core/utils/__init__.py` | `CitationTracker` | 引用 span 去重（检查即标记） |
| `py/core/utils/__init__.py` | `extract_citations` | 正则抽取 7-8 位短 ID |
| `py/core/utils/__init__.py` | `find_new_citation_spans` | 只返回未处理的引用 span |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/main/services/retrieval_service.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/main/services/retrieval_service.py)
- [R2R 源码：py/core/utils/__init__.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/utils/__init__.py)
- [PostgreSQL 外键约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

R2R 的引用生成与主核在「**引用关系如何表达与约束**」这个问题上同构。

**「Source ID [短ID] 提示词」对应 PG 的主键引用**——**用短标识代表完整对象**。

**「CitationTracker 检查即标记」对应 PG 的 `INSERT ... ON CONFLICT DO NOTHING`**——**幂等去重**。

**「短 ID 前缀匹配」对应 PG 的索引前缀查找**——**用部分键定位完整行**。

**「首次带 payload、重复带 span」对应 PG 的 TOAST 外部存储**——**大对象只取一次，重复引用只带指针**。

**「引用目标要强制存在」在主核里有教科书级对应：PG 的外键 `REFERENCES` 检查**——**插入时验证被引用行存在，不存在就拒绝**。R2R 的 `_find_item_by_shortid` 查不到只返回 `None`，**幻觉引用会静默产生**——这是明确差距。

对 agent 工程最直接的价值有五条。其一，**「检查即标记的去重器」**：流式事件去重。其二，**「短 ID 引用」**：降低 token。其三，**「提示词外部化」**：提示词存 DB 可热更新。其四，**「首次带载荷、重复带位置」**：带宽优化。其五，**「引用目标要强制存在」**：校验引用真实存在。
