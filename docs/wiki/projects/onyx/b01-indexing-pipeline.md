---
project: onyx
feature: indexing-pipeline
title: 索引批次流水线
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/indexing/indexing_pipeline.py
    symbols: [index_doc_batch, run_indexing_pipeline, index_doc_batch_prepare, embed_and_stream, filter_documents, add_contextual_summaries, get_docs_to_update, IndexingPipelineResult]
---
## 一句话职责

把「一个文档批次」从过滤、变化检测、图像摘要、切块、嵌入、写索引走完，并保证每篇文档要么落索引、要么有失败记录。

## 机制是什么

`backend/onyx/indexing/indexing_pipeline.py` 有 1987 行，是整个后端最长的单文件之一。它承担的是**从「连接器交出来的 `Document` 列表」到「OpenSearch 里的 chunk 行」这一整段**。

**第一个要点是「两段式入口」**。`run_indexing_pipeline(...)` 是外层：它先加载该批次要写的那份 search settings（`written_search_settings_id`），据此决定 multipass、contextual RAG、图像摘要是否开启，再构造 `Chunker`，最后把一切交给 `index_doc_batch_with_handler(...)`。`index_doc_batch(...)` 是真正干活的批次函数。**外层负责「配置决定」，内层负责「数据流转」**，两者职责不混。

外层的 docstring 特别解释了一个容易被误解的点：

```
written_search_settings_id is the id of the search settings whose index
`document_index` writes into, as the caller resolved it when the batch
started (never a fresh lookup: a batch can straddle a swap).
```

**「绝不在批内重新查」是关键**：一次重新索引（reindex）正在换索引时，一个批次可能跨越 swap，若中途重查会拿到「换过去之后」的 settings，导致同一批数据的切块参数前后不一致。**批次开始时的快照是唯一真相。**

**第二个要点是「两道变化门（two-gate dedup）」**。`get_docs_to_update(...)` 决定哪些文档真的需要重写，docstring 把两道门写得很细：

- **时间戳门**：连接器给了 `doc_updated_at` 且没有比已索引的更新，立即跳过，不算哈希；
- **内容哈希门**：时间戳没前进时才计算 `DocumentBase.content_hash()` 并比对存量哈希。

以及三条例外：权限变更绕过两道门（否则 ACL 更新永远落不下来）、源类型或大小与存量不同也绕过、`ignore_timestamp_gate=True`（docprocessing 依赖连接器预过滤）与 `ignore_content_hash_gate` 各自单独关掉一道门。**这段 docstring 末尾那句 `a timestamp advance is authoritative evidence of a change and must not be overridden` 是这套设计的核心判断**：时间戳前进比哈希更权威，因为同一 `image_file_id` 底下的字节可能已经变了，而哈希会误判为「没变」。

**第三个要点是「嵌入写到磁盘、再流式读回」**。`embed_and_stream(...)` 的 docstring 写：

```
The store owns the temp directory — files are cleaned up when the context
manager exits.
```

它返回 `(result, ChunkBatchStore)`，调用方在 `with` 体内 `for chunk in chunk_store.stream():` 逐批读回并 enrich，然后才写索引。**这一步是为了压住内存**：一个批次可能有上千个 chunk，如果全留在内存里再 enrich，峰值内存会翻倍。源码里有一句直白的注释：

```python
# The write reads the chunks back from the store, one batch file
# at a time. Free the full list before it starts.
del chunks, embedded_chunks
```

**第四个要点是「文档级加锁只在写索引前一刻」**。源码注释写：

```python
# Acquires a lock on the documents so that no other process can modify
# them.  Not needed until here, since this is when the actual race
# condition with vector db can occur.
with adapter.lock_context(context.updatable_docs) as db_session:
```

**锁的范围被压到最小**——切块、嵌入、摘要都不锁，只在「准备元数据 + 写 chunk」这一段持锁。这既避免了长事务，又保证了「chunk 计数与文档行」在写入时是一致的。

**第五个要点是「完整性校验」**。`_verify_indexing_completeness(...)` 把三类来源的文档 ID 取并集——成功插入的、写失败的、嵌入失败的——然后和 `updatable_ids` 做严格相等比较，不等就 `raise RuntimeError`，消息里带那句 `This should never happen.`。**这是「静默丢文档」的兜底闸门**：清点对不上就整批失败，而不是悄悄少写一批。

**第六个要点是「LLM 富化的预算闸」**。`_system_llm_enrichment_is_allowed()` 先探一次全局 token 限流，捕获 `OnyxError` 时只放行一种错误码——`error_code != OnyxErrorCode.RATE_LIMITED` 才重抛，是限流就记一条 warning 并返回 `False`。返回 `False` 后 `_partition_documents_blocked_by_llm_spend_limit(...)` 会把需要富化的文档挑出来记成失败，消息常量 `LLM_ENRICHMENT_SPEND_LIMIT_FAILURE_MESSAGE` 写得很具体：

```
"Document requires {enrichments}, but the workspace global LLM usage limit "
"has been reached. Adjust the limit or wait for it to reset, then retry."
```

**这是「配额耗尽也要落一条可读失败」而不是「静默跳过富化」**——后者会让文档以「没有摘要」的状态进索引，用户看到的是一堆没有上下文的 chunk。

## 怎么实现的

**入口按关键字参数展开**，`run_indexing_pipeline` 与 `index_doc_batch` 都是 `*` 之后的纯关键字签名——**19 个参数**，全部命名，调用点不会因为位置错位而静默传错值：

```python
return index_doc_batch_with_handler(
    chunker=chunker,
    embedder=embedder,
    document_index=document_index,
    document_batch=document_batch,
    request_id=attempt.request_id if attempt else None,
    on_indexable_batch=start_enrichment_trace if llm_enrichment_configured else None,
    ...
)
```

**追踪用 `ExitStack` 延后开**。`run_indexing_pipeline` 里定义 `start_enrichment_trace()`，只有真正要跑 LLM 富化时才由 `on_indexable_batch` 回调触发 `ensure_trace(...)`，且 `content_mode=TraceContentMode.METADATA_ONLY`。**「只在需要时开 span、且只记元数据」是成本控制**：富化是唯一会产生大量内容 token 的阶段，追踪若默认记全文会让成本翻几倍。

**`index_doc_batch` 的阶段计时用上下文管理器**，每一步都包一层 `time_stage_if_set(IndexAttemptStage.XXX, attempt_id)`——`DOC_DB_PREPARE`、`IMAGE_PROCESSING`、`CHUNKING`、`CONTEXTUAL_RAG`、`EMBEDDING`、`VECTOR_DB_WRITE`。**`if_set` 这个后缀说明 attempt_id 为 None 时整段计时是空操作**，因此离线脚本复用同一份代码而不产生脏指标。

**过滤在切块之前、且在 hook 之前**：

```python
filtered_documents, filter_failures = filter_fnc(document_batch)
filtered_documents = _apply_document_ingestion_hook(filtered_documents)
```

`filter_documents(...)` 的规则很具体：既没有标题、`semantic_identifier` 也是空、且没有任何非空 `TextSection` 的文档直接丢掉；超长文档按 `MAX_DOCUMENT_CHARS` 记账并记失败。**它是纯函数，签名收 `list[Document]` 返回 `(documents, failures)` 二元组**，所以能被替换——`index_doc_batch` 把它作为默认参数 `filter_fnc: Callable[...] = filter_documents`，测试与特殊路径可以注入自己的过滤。

**图像摘要与文本富化走两条不同的开关**。`_get_image_summarization_llm(...)` 依赖 `get_image_extraction_and_analysis_enabled()`；`contextual_rag_configured = search_settings.enable_contextual_rag or ENABLE_CONTEXTUAL_RAG`——**一个来自 search settings 行、一个来自环境变量，取或**。两者合成 `llm_enrichment_configured`，再用预算闸算 `llm_enrichment_allowed`。

**上下文富化的 token 预算做过一次「降级」**。`add_contextual_summaries(...)` 里先算 `trunc_doc_summary_tokens = llm.config.max_input_tokens - len(tokenizer.encode(DOCUMENT_SUMMARY_PROMPT))`，再算 prompt 自身的 token 数；`add_document_summaries` 与 `add_chunk_summaries` 各有一段「`contextual_rag_reserved_tokens == 0` 就直接 return」的短路。**`0` 这个哨兵值是切块阶段写进去的**（见 b02 那篇：剩余空间不足时置 0），**富化阶段据此跳过**——一个状态值在切块与富化两段之间传递，避免了「富化侧重新算一遍空间够不够」。

**切块器 tokenizer 与 LLM tokenizer 是两套**。源码注释写：

```python
# Because the chunker's tokens are different from the LLM's tokens,
# We add a fudge factor to ensure we truncate prompts to the LLM's token limit
```

于是 `add_contextual_summaries` 收到的是 `chunker.chunk_token_limit * 2`——**一个显式的经验倍数**，而不是假装两套 tokenizer 等价。

**写索引前把 chunk 计数差异算成 `IndexingMetadata`**：

```python
doc_id_to_chunk_cnt_diff[doc_id] = IndexingMetadata.ChunkCounts(
    old_chunk_cnt=enricher.doc_id_to_previous_chunk_cnt.get(doc_id, 0),
    new_chunk_cnt=enricher.doc_id_to_new_chunk_cnt.get(doc_id, 0),
)
```

**这把「上一批有多少个 chunk、这一批有多少个」告诉索引实现**，让它能精确删掉多出来的尾巴，而不必整篇重写。这是「增量更新 chunk」的前提。

## 关键取舍

**源码事实：** `backend/onyx/indexing/indexing_pipeline.py`（1987 行）定义 `class IndexingPipelineResult(BaseModel)`、`class DocumentPushFailure(Exception)`（docstring `The push to the external sink failed after the documents were written and their content hashes committed.`）、`class ChunkEmbeddingResult(BaseModel)`、`class DocumentBatchPrepareContext(BaseModel)`；函数 `index_doc_batch`（带 `@log_function_time(debug_only=True)`，docstring `End-to-end indexing for a pre-batched set of documents.`）、`run_indexing_pipeline`、`index_doc_batch_with_handler`、`index_doc_batch_prepare`、`embed_and_stream`、`_embed_chunks_to_store`、`get_docs_to_update`、`filter_documents`、`add_document_summaries`、`add_chunk_summaries`、`add_contextual_summaries`、`_verify_indexing_completeness`、`_maybe_push_documents`、`_system_llm_enrichment_is_allowed`、`_partition_documents_blocked_by_llm_spend_limit`、`_process_image_sections`、`_apply_document_ingestion_hook`。常量 `MAX_CONTEXTUAL_RAG_WORKERS = 128  # Assume 8mb of memory per worker`、`MAX_IMAGE_WORKERS = 16`、`CONTEXTUAL_RAG_ENRICHMENT_NAME = "contextual RAG"`、`LLM_ENRICHMENT_SPEND_LIMIT_FAILURE_MESSAGE`、`INDEXING_PIPELINE_TRACE_NAME = "indexing_pipeline"`、`CONTEXTUAL_RAG_REASONING_EFFORT = ReasoningEffort.OFF`。`get_docs_to_update` docstring 原文 `Two-gate dedup:` 与 `a timestamp advance is authoritative evidence of a change and must not be overridden (e.g. GDrive in-place image replacement: same image_file_id, but image bytes changed; hash would incorrectly say "skip").`；`_verify_indexing_completeness` 原文 `This should never happen.`；`run_indexing_pipeline` docstring 原文 `(never a fresh lookup: a batch can straddle a swap)`。锁注释原文 `# Acquires a lock on the documents so that no other process can modify them.  Not needed until here, since this is when the actual race condition with vector db can occur.`

**架构推论：** 「配置在批次开始时快照、批内绝不重查」是**把「跨越换索引的批次」当成一等公民**。若中途重查，同一批数据会有一半用旧 embedding 维度、一半用新维度，写进同一个索引就是数据损坏。代价是：批次必须显式携带 `written_search_settings_id`，调用方不能图省事。

**架构推论：** 两道变化门加上三条豁免，本质是**「用版本证据替代内容比较」的优先级排序**：时间戳前进 > 内容哈希 > 权限变更（最高优先级，无门可拦）。这是把「什么算变化」写成一张可读的判据表，而不是散在多个 if 里。

**架构推论：** 嵌入落盘再流式读回，是**用磁盘换内存**。`ChunkBatchStore` 做上下文管理器，退出时清理临时目录，所以失败路径也不会留垃圾。代价是多一次磁盘往返；收益是峰值内存与批大小解耦。

**架构推论：** 文档级锁只压到写索引前，是**把临界区缩到「真正会冲突的窗口」**。这样长耗时的 LLM 富化不占锁，多个租户的批次可以并行。代价是「切块时的 chunk 数」与「写入时的 chunk 数」可能因为并发而不同，所以要用 `IndexingMetadata.ChunkCounts` 显式传差量。

**架构推论：** `_verify_indexing_completeness` 用「集合严格相等」而非「数量相等」，是**把「丢哪篇」也纳入校验**。数量相等但换了一篇，是更隐蔽的 bug；集合相等能立刻抓到。

**而有一处主核明显更强：「批次进度要能被查询，而不是靠日志猜」。** onyx 的阶段计时靠 `IndexAttemptStage` 写进指标表，但**「这一批现在卡在哪一步」在运行中不可查**；主核的 `pg_stat_progress_create_index` / `pg_stat_progress_vacuum` 会把当前阶段、已处理块数、耗时实时暴露成可 SELECT 的行。

对 agent 工程最直接的价值有五条。其一，**「配置快照要跟着批次走」**：agent 的长任务若中途配置变了，必须用入口快照，不能每步重查。其二，**「变化判据要成表」**：缓存/重算的判定写成优先级明确的判据表，含豁免条款。其三，**「大中间产物落盘」**：embedding 这类可能上千条的结果落磁盘再流式消费，比全留内存稳。其四，**「临界区最小化」**：只在真正会冲突的写窗口加锁，长耗时计算放在锁外。其五，**「完整性用集合相等」**：批次结束必须校验「输入集合 == 成功集合 ∪ 各类失败集合」，不等就整批失败。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/indexing/indexing_pipeline.py` | `run_indexing_pipeline` | 外层入口：加载 settings 快照、决定富化开关、构造 Chunker |
| `backend/onyx/indexing/indexing_pipeline.py` | `index_doc_batch` | 批次主体：过滤 → 准备 → 切块 → 富化 → 嵌入 → 写索引 |
| `backend/onyx/indexing/indexing_pipeline.py` | `index_doc_batch_prepare` | 关系库侧准备（权限、元数据、暂存文件提升） |
| `backend/onyx/indexing/indexing_pipeline.py` | `get_docs_to_update` | 两道变化门（时间戳 / 内容哈希）+ 权限变更豁免 |
| `backend/onyx/indexing/indexing_pipeline.py` | `filter_documents` | 纯函数过滤：无标题无内容、超长文档记失败 |
| `backend/onyx/indexing/indexing_pipeline.py` | `embed_and_stream` | 嵌入写盘并返回 `(result, ChunkBatchStore)` |
| `backend/onyx/indexing/indexing_pipeline.py` | `add_contextual_summaries` | 文档摘要 + chunk 上下文富化 |
| `backend/onyx/indexing/indexing_pipeline.py` | `_verify_indexing_completeness` | 集合严格相等校验，不等即 raise |
| `backend/onyx/indexing/indexing_pipeline.py` | `IndexingPipelineResult` | 新文档数 / 总文档数 / 总 chunk 数 / 失败列表 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：indexing_pipeline.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/indexing/indexing_pipeline.py)
- [Anthropic Contextual Retrieval 说明](https://www.anthropic.com/news/contextual-retrieval)
- [OpenSearch Bulk API](https://opensearch.org/docs/latest/api-reference/document-apis/bulk/)

## 与主核 / AI 的关系

`indexing_pipeline` 与主核 `engine/db/` 在「**如何用同一份代码处理『全量重建』与『增量补写』两种写入模式**」上同构。

**两段式入口与 PG 的执行器/计划器分离。** `run_indexing_pipeline` 负责「按 settings 决定参数」，`index_doc_batch` 负责「按参数流转数据」，对应主核的 planner 与 executor：planner 决定路径，executor 只照着跑。主核还有第三层——`EXPLAIN ANALYZE` 能把每一层的实际行数与耗时打出来；onyx 的 `IndexAttemptStage` 只把耗时写进指标表，运行中不可查。

**两道变化门与 MVCC 的可见性判据。** onyx 用时间戳优先、哈希兜底，等价于 PG 用 `xmin`/`xmax` 判断「这一行对当前快照可见」。差别在于 PG 的判据是**系统列**（任何表都自带，不可绕过），而 onyx 的判据是**业务层计算**（`content_hash()` 忽略 `TabularSection` 这类特例，正是「业务判据不够普适」的体现，所以才有 `force_update` 逃生门）。

**嵌入落盘与 buffer pool 的脏页刷回。** `ChunkBatchStore` 把 embedding 先写临时文件、再流式读回，等价于 PG 把脏页先落共享缓冲池再刷数据文件。差别是 PG 有 `checkpointer` 后台进程与 `pg_stat_bgwriter` 的计数，onyx 的临时目录生命周期只由 `with` 管理。

**文档级锁与行级锁。** onyx 用 `adapter.lock_context(context.updatable_docs)` 锁一批文档，对应 PG 的 `SELECT ... FOR UPDATE`。但 PG 的锁会在 `pg_locks` 里可见（谁持有、等什么），onyx 的锁只存在于缓存后端里，出问题时只能看日志。

**完整性校验与 `VACUUM FULL` 的前后核对。** `_verify_indexing_completeness` 要求输入集合等于「成功 ∪ 各类失败」，这个纪律正是主核做 `VACUUM FULL` 时会核对 `pg_class.relpages` 与重写后的实际页数的思路：**写完必须能自证没漏**。

**对 agent 的启示。** 其一，长任务的配置要入口快照、中途不重查；其二，变化判据要原来写清优先级与豁免；其三，大中间产物落盘再流式处理；其四，临界区只覆盖真正冲突的写窗口；其五，批次收尾必须做「输入 == 成功 ∪ 失败」的集合核对——这五条都能直接搬到 agent 的批量工具调用与长任务执行器上。
