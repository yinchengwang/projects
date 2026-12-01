---
project: qanything
feature: context-budget
title: 上下文预算与证据重组
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/core/local_doc_qa.py
    symbols: [reprocess_source_documents, generate_prompt, aggregate_documents, incomplete_table, calculate_relevance_optimized]
  - path: qanything_kernel/utils/general_utils.py
    symbols: [deduplicate_documents, cosine_similarity]
---
## 一句话职责

在 LLM 上下文窗口约束下裁剪证据、把分散的 chunk 聚合成整篇文档、补全被切坏的表格，并在生成后用 KD 树定位最相关的图文引用。

## 机制是什么

这一组机制回答 RAG 的一个核心工程问题：**检索到的证据很多，但 prompt 窗口有限，怎么选、怎么拼、怎么在回答后回填图文**。四个方法各管一段：

- **`reprocess_source_documents`**：算出「留给文档的 token 预算」`limited_token_nums = token_window - max_token - offcut_token - query_token_num - history_token_num - template_token_num - reference_field_token_num`，然后从前往后装文档，超预算就停。
- **`generate_prompt`**：把文档按 `file_id` 分组，同一个文件的连续 chunk 合并进一个 `<reference [N]>` 块，注释「headers」写进去。
- **`aggregate_documents` / `incomplete_table`**：若候选集中在 1-2 个文件，就回 MySQL 取整篇文档替代碎片 chunk；若某 chunk 带 `table_doc_id`，就把整张表补回来。
- **`calculate_relevance_optimized`**：生成回答后，把回答 embedding 与引用文档分段做 KD 树最近邻，用「回答-段落余弦相似度」与「原问题分数」的加权几何平均排序，找最相关段落配图。

**核心思路是「结构化利用，而非简单截断」**：优先保留整篇文档的完整上下文，预算不够才退回碎片，并且表格这种结构化数据特殊照顾。

## 怎么实现的

**`reprocess_source_documents` 的预算公式细节：** `query_token_num = int(custom_llm.num_tokens_from_messages([query]) * 4)`（**乘 4**），而日志里的 tokens_msg 又说 `query_token_num * 4`——代码里 query 已经乘过 4，日志记录时又除回 4，注释里公式与实际代码有一处不一致。`reference_field_token_num` 按每篇文档的 `<reference>[N]</reference>` 算。装文档时 `headers_token_num` 只对**每个 file_id 的第一篇**计算一次（`if file_id not in not_repeated_file_ids`），避免重复计费。用 `re.sub(r'!\[figure]\(.*?\)', '', doc.page_content)` 去掉图片标记再算 token。

**`generate_prompt` 的分组合装：** 遍历 source_docs，遇到新的 `file_id` 就先 `context += '</reference>\n'` 闭合上一个块，然后写 `<reference {headers}>[N]` 或 `<reference>[N]`；同一 file_id 的后续 chunk 直接追加内容。模板用 `.replace("{{context}}", context).replace("{{question}}", query)` 而非 `.format()`——**避开花括号转义问题**。

**`aggregate_documents` 的整篇回取：** 先统计候选涉及几个 file_id，超过 2 个直接 `return []`（放弃聚合）。否则 `get_completed_document(file_id)` 回 MySQL 把该文件的所有 chunk 拼成完整文档。若 `first_doc_tokens + ori_second_docs_tokens > limited_token_nums`，就把 doc_id 的最小最大值作为 `doc_limit` 截取一段（`get_completed_document(file_id, doc_limit)`）；还不满足就 `return new_docs`。评分用 `max` 或 `min`（取决于 rerank 开关）——**rerank 后取最高分、否则取最低分代表整篇**。

**`incomplete_table` 的表格补全：** 找出 `metadata['has_table']` 的 doc 与带 `table_doc_id` 的碎片；回 MySQL 取完整表格 doc；计算 `current_doc_tokens + table_doc_tokens - subtract_table_doc_tokens > limited_token_nums` 判断能否补进去；放不下就把 table_doc_id 记入 `verified_table_ids`，保留原碎片。

**`deduplicate_documents` 的朴素实现：** 用 `set()` 按 `doc.page_content` 去重——**只按内容文本，不看 metadata**，两份内容相同但来源不同的文档会被合并成一份。注意 `get_knowledge_based_answer` 里调用它后，source_documents 数量减少会触发 token 裁剪有关的告警。

**`calculate_relevance_optimized` 的 KD 树流程：** 把回答 embedding 与所有引用文档分段（`doc_splitter.split_documents`，`chunk_size=LOCAL_EMBED_MAX_LENGTH/2`）做 embedding，`cKDTree(reference_embeddings).query(answer_vec, k=top_k)`；用 `np.cumsum([0] + doc_segment_lengths)` 与 `np.searchsorted(..., side='right') - 1` 把分段索引映射回文档；`similarity_llm = 1 - cosine(...)`；`combined_score = weighted_geometric_mean([similarity_llm, rerank_score], weights=[0.5, 0.5])`；按综合分降序返回。

## 关键取舍

**源码事实：** `qanything_kernel/core/local_doc_qa.py`（913 行）中 `reprocess_source_documents` 的 `query_token_num = int(custom_llm.num_tokens_from_messages([query]) * 4)`，而 tokens_msg 里却写 `query_token_num * 4`（日志与代码不一致）；`aggregate_documents` 遇到第三个 file_id `return []`；`incomplete_table` 用 `verified_table_ids` 记录放不下的表；`deduplicate_documents`（general_utils.py 449 行）用 `set()` 按 `page_content` 去重；`calculate_relevance_optimized` 的 `weights = [0.5, 0.5]`。注意 `prepare_source_documents` 第一行就是 `return retrieval_documents, retrieval_documents`，后面的 `aggregate_documents` / `incomplete_table` 调用是**死代码**。

**架构推论：** `prepare_source_documents` 的提前 return 让 `aggregate_documents` / `incomplete_table` 这两个精心实现的重组逻辑实际不生效——**这是「功能写了但被关掉」的典型**，可能是因为效果不稳定。

**架构推论：** 按 page_content 去重会误伤「同内容不同来源」，对 FAQ/重复文档场景也可能过度去重。

**架构推论：** token 预算公式的 query 系数在代码与日志间不一致，反映这段逻辑经过多次调整、注释未同步。

**架构推论：** KD 树用欧氏距离找最近邻、再用 cosine 算相似度，两者度量不一致；top_k=1 时只取一段配图，`question_score` 却按整篇文档取，粒度错配。

**而有一处主核明显更强：「视图重组要有明确的启用/禁用开关与理由」。** PG 的 `enable_hashjoin` / `enable_indexscan` 等 GUC 显式控制优化器策略且可用 `SET` 切换；QAnything 用一行 `return` 悄悄关掉整篇重组，**既不暴露开关也不说明原因**，维护者难以判断这是有意关闭还是遗留代码。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/core/local_doc_qa.py` | `reprocess_source_documents` | 计算 token 预算并裁剪文档 |
| `qanything_kernel/core/local_doc_qa.py` | `generate_prompt` | 按 file_id 分组装 `<reference>` |
| `qanything_kernel/core/local_doc_qa.py` | `aggregate_documents` | 1-2 文件场景回取整篇（当前被提前 return 关闭） |
| `qanything_kernel/core/local_doc_qa.py` | `incomplete_table` | 补全被切坏的表格（当前未生效） |
| `qanything_kernel/core/local_doc_qa.py` | `calculate_relevance_optimized` | KD 树 + 加权几何平均定位图文 |
| `qanything_kernel/utils/general_utils.py` | `deduplicate_documents` | 按 page_content 去重 |
| `qanything_kernel/utils/general_utils.py` | `cosine_similarity` | 余弦相似度并映射到 0-1 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：local_doc_qa.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/core/local_doc_qa.py)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)
- [LangChain Prompt Template 文档](https://python.langchain.com/docs/concepts/prompt_templates/)

## 与主核 / AI 的关系

上下文预算与证据重组与主核在「**有限资源下的数据重组策略**」这个问题上高度同构——而 PG 的 TOAST、填充因子与优化器开关提供了成熟范式。

**「整篇回取替代碎片」对应 PG 的 TOAST 外存策略。** 都在「大对象放哪里、怎么拼回来」上做权衡；PG 的 `pg_toast` 关系与 `pg_column_size` 可查，QAnything 的 `get_completed_document` 是手写拼接，且**当前被 `prepare_source_documents` 的提前 return 关掉**。

**「表格补全」对应 PG 的行迁移与 TOAST 指针。** PG 对超长列自动外挂并保持指针一致性；QAnything 用 `table_doc_id` 手工关联表格，且因提前 return 未生效。

**「优化器开关」对应 PG 的 `enable_*` GUC。** PG 的 `enable_hashjoin` 等开关可用 `SET` 切换且 `pg_settings.source` 可查来源；QAnything 用一行 `return` 静默关闭重组，**没有开关、没有理由记录**。

**「按 page_content 去重」对应 PG 的 `SELECT DISTINCT`。** PG 可指定列名或 `DISTINCT ON`，基于类型语义比较；QAnything 只比字符串，`{"faq":...}` 这类 metadata 差异被忽略。

**而有一处主核明显更强：「优化策略的启用状态要可查询」。** PG 的 `pg_settings` 能回答「当前 hashjoin 开没开、是谁设的、默认值是什么」；QAnything 的重组逻辑是否有效只能读代码才知道——**agent 调试「为什么整篇文档没被利用」时会浪费大量时间**。

对 agent 工程最直接的价值有五条。其一，**「token 预算公式要写在单一处并同步日志」**：避免代码与说明漂移。其二，**「关掉的功能要有显式开关」**：不要用一行 return 隐藏。其三，**「去重键要包含来源」**：同内容不同出处的证据要保留。其四，**「结构化数据要补全上下文」**：表格碎片必须带表头。其五，**「图文引用定位要有可解释分数」**：`similarity_llm` 与 `question_score` 的粒度要对齐。
