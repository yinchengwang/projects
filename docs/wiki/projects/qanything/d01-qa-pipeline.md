---
project: qanything
feature: qa-pipeline
title: 端到端问答编排
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/core/local_doc_qa.py
    symbols: [LocalDocQA, get_knowledge_based_answer, get_source_documents, generate_response]
---
## 一句话职责

把「问题改写 → 向量/ES 检索 → 重排与 FAQ 短路 → prompt 组装 → 流式生成 → 图文引用回填」串成一条完整的 RAG 问答流水线。

## 机制是什么

`LocalDocQA`（913 行）是整个问答的中枢类，`get_knowledge_based_answer` 是一个超长的 `async generator`，把十几个步骤编排在一起。它的职责边界很清晰：**自己不实现单条检索（交给 ParentRetriever）、不实现模型推理（交给 OpenAILLM）、不实现切分（交给各 splitter），只做编排与决策**。

流水线的关键决策点：

1. **有 chat_history 就改写问题**（`RewriteQuestionChain`），改写结果与原问题 `clear_string` 不同才用于检索；
2. **有 kb_ids 就检索**（`get_source_documents`），检索失败会**重建 Milvus 客户端重试一次**；
3. **need_web_search 时**用 duckduckgo 搜网页，切块后写入 MySQL；
4. **rerank 开启时**用 `YouDaoRerank` 重排，过滤 `score < 0.28`，再按「相对第一名的差距 > 0.5」截断；
5. **FAQ 完全匹配直接短路**（`clear_string_is_equal(question, query)`），不经 LLM；
6. **token 预算不足时**返回明确的中文错误或 WARNING；
7. **流式生成后**若有图片，用 KD 树定位最相关图文并回填 `show_images`。

**这是一条「带大量工程护栏的 RAG 主流程」**：每一步都有 try/except、时间记录（time_record）与降级。

## 怎么实现的

**`get_source_documents` 的重试与清理：** `query_docs = await retriever.get_retrieved_documents(...)`；若 `len(query_docs) == 0`，日志警告「MILVUS SEARCH ERROR, RESTARTING MILVUS CLIENT!」，`retriever.vectorstore_client = VectorStoreMilvusClient()` 后重试一次。随后过滤 `retriever.mysql_client.is_deleted_file(doc.metadata['file_id'])` 的文档，给每个 doc 打 `retrieval_query` 与 `embed_version`；若没有 score 就用 `1 - (idx / len(query_docs))` 兜底——注释直言「TODO 这个score怎么获取呢」。

**重排后的两级过滤（在 `get_knowledge_based_answer`）：** 第一级 `filtered_documents := [doc for doc in source_documents if doc.metadata['score'] >= 0.28]`；第二级从第二篇开始算 `relative_difference = (saved_docs[0].score - doc.score) / saved_docs[0].score`，`> 0.5` 就 break——**「只保留与第一名的分数接近的文档」**。这是防止长尾低分文档进入 prompt 的启发式。

**FAQ 短路：** `high_score_faq_documents = [doc for doc in source_documents if file_name.endswith('.faq') and score >= 0.9]`；若有则 `source_documents = high_score_faq_documents`；再逐篇 `clear_string_is_equal(faq_dict['question'], query)`，命中就 `res = faq_dict['answer']` 并 `generate_response(..., 'MATCH_FAQ')` 直接 yield 返回。

**prompt 模板的双重路径：** 有 custom_prompt 时用 `CUSTOM_PROMPT_TEMPLATE.replace("{{custom_prompt}}", ...)`；否则用 `PROMPT_TEMPLATE.replace("{{system}}", system_prompt).replace("{{instructions}}", INSTRUCTIONS)`，system_prompt 里注入了当天日期与当前时间（`SYSTEM.replace("{{today_date}}", today)...`）。无文档时用 `SIMPLE_PROMPT_TEMPLATE` 并附加「如果无法回答就返回『抱歉，已知的信息不足』」的指令。

**`generate_response` 的输出协议：** `history = chat_history + [[query, res]]`；流式时 `res = 'data: ' + json.dumps({'answer': res}, ensure_ascii=False)`；构造 response dict 含 query/prompt/result/condense_question/retrieval_documents/source_documents；先 yield 一次，流式时再 yield 一个 `data: [DONE]\n\n`。上游据此判断结束。

**生成循环里的统计与图片：** `async for answer_result in custom_llm.generatorAnswer(...)` 逐 chunk 解析 `json.loads(resp[6:])['answer']` 累加到 `acc_resp`；记录 `llm_first_return` / `llm_completed` / token 数。遇到 `[DONE]` 且 `total_images_number != 0`，调 `calculate_relevance_optimized` 用 KD 树找最相关段落，把图片 Markdown 放进 `response['show_images']`。

## 关键取舍

**源码事实：** `qanything_kernel/core/local_doc_qa.py`（913 行）中 `get_source_documents` 在零结果时 `retriever.vectorstore_client = VectorStoreMilvusClient()` 重试；`get_knowledge_based_answer` 里 `filtered_documents := [doc ... if score >= 0.28]` 与 `if relative_difference > 0.5: break`；FAQ 先用 `score >= 0.9` 粗筛再 `clear_string_is_equal` 精确匹配；`generate_response` 流式时 yield 一个 `data: [DONE]\n\n`；`source_documents = source_documents[:top_k]` 注释「es检索+milvus检索结果最多可能是2k」。

**架构推论：** 「检索失败重建客户端」是实用的自愈，但可能掩盖配置错误（如 Milvus 地址错），重试成本也高。

**架构推论：** 分数阈值 0.28 与相对差 0.5 双重启发式让重排结果稳定，但换 rerank 模型后需重新标定。

**架构推论：** FAQ 完全匹配短路是「精确问答快车道」，绕开 LLM 省成本，但依赖 `clear_string` 的归一化质量。

**架构推论：** time_record 贯穿全流程（condense_q_chain / rerank / reprocess / llm_first_return / obtain_images），说明可观测性是刻意设计的——但只随单次响应返回，无聚合视图。

**而有一处主核明显更强：「执行路径与耗时要能被查询而非只随响应返回」。** PG 的 `EXPLAIN ANALYZE` 能展示 plan 节点、实际行数与耗时，`pg_stat_statements` 能聚合历史；QAnything 的 `time_record` 是一次性的字典，事后无从回溯「上周哪类查询慢」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/core/local_doc_qa.py` | `LocalDocQA` | 问答中枢类（913 行） |
| `qanything_kernel/core/local_doc_qa.py` | `get_knowledge_based_answer` | 端到端编排主流程 |
| `qanything_kernel/core/local_doc_qa.py` | `get_source_documents` | 检索 + 重建客户端重试 + 删除文件过滤 |
| `qanything_kernel/core/local_doc_qa.py` | `generate_response` | 流式输出协议与 DONE 信号 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：local_doc_qa.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/core/local_doc_qa.py)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

端到端问答编排与主核在「**多步骤流程的可观测性与失败处理**」这个问题上对照明显——而 PG 的执行器与统计视图是成熟参照。

**「time_record 贯穿流程」对应 PG 的 `EXPLAIN ANALYZE` + `pg_stat_statements`。** 都在记录每个阶段的耗时；但 PG 的结果可查询、可聚合、可对比历史，QAnything 的 time_record 随单次响应返回后即丢失，**agent 无法回答「这类查询过去一周的 P99 是多少」**。

**「检索失败重建客户端重试」对应 PG 的连接失败处理与 `pg_stat_activity`。** PG 会记录后端的等待事件（`wait_event_type`），连接异常可通过日志与视图诊断；QAnything 直接重建客户端重试，**既不记录根因也不区分「暂时故障」与「配置错误」**。

**「FAQ 完全匹配短路」对应 PG 的 prepared statement 与 `plan_cache_mode`。** 都是「命中已知模式就走快路径」，但 PG 的缓存决策有 `pg_prepared_statements` 可查，QAnything 的短路只有日志。

**「重排双阈值」对应 PG 的规划器成本阈值（如 `random_page_cost`）。** 都是工程化启发式，PG 的参数有 `pg_settings.source` 可追溯来源，QAnything 的 0.28/0.5 硬编码。

**而有一处主核明显更强：「失败要被分类记录而非静默重试」。** PG 的错误码（SQLSTATE）有明确分类与 `log_min_error_statement`；QAnything 的 except 大多只 `debug_logger.error(...)` 后走降级，**没有错误分类，也没有「重试了几次、为什么」的结构化信息**。

对 agent 工程最直接的价值有五条。其一，**「编排层不实现细节」**：检索/推理/切分各自独立，主流程只做决策。其二，**「每阶段记录耗时」**：为后续性能诊断留数据。其三，**「精确问答走快车道」**：FAQ 短路省 LLM 成本。其四，**「重试要记录根因」**：避免掩盖配置错误。其五，**「输出协议要有明确结束信号」**：SSE 的 `[DONE]` 让 agent 知道输出边界。
