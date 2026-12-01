---
project: qanything
feature: parent-retriever
title: 父子块混合检索
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/core/retriever/parent_retriever.py
    symbols: [SelfParentRetriever, _aget_relevant_documents, aadd_documents, ParentRetriever, get_retrieved_documents]
---
## 一句话职责

用小 chunk 进 Milvus 做向量召回，命中后用 `id_key` 回 MySQL docstore 取大 chunk（父块）全文，再合流 ES 关键词检索的独有结果，实现「小块召回、大块喂 LLM」。

## 机制是什么

这是 QAnything 最核心的 RAG 检索机制，继承 LangChain 的 `ParentDocumentRetriever` 并重写了两个关键方法。

**`SelfParentRetriever._aget_relevant_documents`（检索侧）**：先按 `search_type` 选择 MMR 或 similarity 搜索子块；从子块 metadata 里按 `id_key` 抽出父 id（去重保序）；`await self.docstore.amget(ids)` 回查父文档；把子块的 score 贴回父文档；过滤掉没查到的 `None`；最后记一条日志对比子块与父块的长度分布（`Got child docs: ..., ... and Parent docs: ..., ...`）。

**`SelfParentRetriever.aadd_documents`（入库侧）**：父文档按需切分（带表格的文档 `has_table` 为 True 时不切，避免切坏表格），子文档用 `child_splitter` 再切；子块 metadata 只保留 `child_metadata_fields` 指定的字段，并写入 `id_key` 与带 `[headers]({headers})` 前缀的 `page_content`；父块也加 headers 前缀后存进 docstore；深拷贝一份删掉 `title_lst/has_table/images/file_name/nos_key/faq_dict/page_id` 这些不适合进向量库的字段，再写 Milvus 与 ES。

**`ParentRetriever`（外壳）**：持有一个 `SelfParentRetriever`，提供 `insert_documents`（可动态重建切分器）与 `get_retrieved_documents`（向量 + ES 双路合流）。**「父子分离」让检索精度与生成上下文解耦**：向量库只存小片段，docstore 存可喂给 LLM 的完整段落。

## 怎么实现的

**切分器参数（在 `ParentRetriever.__init__`）：** `parent_splitter` 用 `DEFAULT_PARENT_CHUNK_SIZE`、`chunk_overlap=0`、`length_function=num_tokens_embed`；`child_splitter` 用 `DEFAULT_CHILD_CHUNK_SIZE`、`chunk_overlap=int(DEFAULT_CHILD_CHUNK_SIZE / 4)`。切分分隔符来自 `SEPARATORS`（配置在 `model_config.py`）。**子块有 overlap、父块没有**——父块是「完整语义段落」，子块是「可重叠的检索探针」。

**表格例外（`aadd_documents`）：** `if doc.metadata['has_table'] or num_tokens_embed(doc.page_content) <= parent_chunk_size:` 的文档不进 `need_split_docs`，直接原样作为父块；其余批量送 `parent_splitter.split_documents`。注释表明这是为了避免把表格切开。

**headers 前缀的两处注入：** 子块 `_doc.page_content = f"[headers]({_doc.metadata['headers']})\n" + _doc.page_content`，注释「存入page_content，向量检索时会带上headers」；父块 `doc.page_content = ...`，注释「等检索后rerank时会带上headers信息」。**headers 同时参与向量召回和重排**，但在 `local_doc_qa.py` 里 rerank 之后会被 `re.sub(r'^\[headers]\(.*?\)\n', '', ...)` 剥掉。

**入库时的 metadata 裁剪（`aadd_documents`）：** `embed_docs = copy.deepcopy(docs)` 后逐个 `del doc.metadata['title_lst']` 等 7 个字段——**避免把大对象（images/faq_dict）塞进 Milvus 的 JSON 字段**。ES 写入用 `docs_ids = [doc.metadata['file_id'] + '_' + str(i) ...]`，注意这是按 embed_docs 的序号重算，与 docstore 的 `_id` 可能不同——这是一个潜在的不一致点。

**混合检索合流（`get_retrieved_documents`）：** 先 Milvus 检索，`expr = f'kb_id in {partition_keys}'` 做分区过滤，`self.retriever.set_search_kwargs("similarity", k=top_k, expr=expr)`；给每个结果打 `retrieval_source = 'milvus'`。若 `hybrid_search` 为真，再用 `filter = [{"terms": {"metadata.kb_id.keyword": partition_keys}}]` 走 ES，取 `es_ids` 时**排除已在 Milvus 结果里的 id**（`d.metadata[self.retriever.id_key] not in milvus_doc_ids`），再回 docstore 取父文档，打 `retrieval_source = 'es'`，最后 `query_docs.extend(es_docs)`。源标记写入 metadata，便于下游观测。

**动态切分器重建（`insert_documents`）：** 当用户指定的 `parent_chunk_size != self.parent_chunk_size` 时，重建 parent_splitter 与 child_splitter（`child_chunk_size = min(DEFAULT_CHILD_CHUNK_SIZE, int(parent_chunk_size / 2))`），并**重整个 SelfParentRetriever 实例**。这是「配置变化即重建对象」而非原地改参数。

## 关键取舍

**源码事实：** `qanything_kernel/core/retriever/parent_retriever.py`（247 行）中 `_aget_relevant_documents` 在 MMR 分支只记 `scores = []` 而不填充分数（源码 `if self.search_type == "mmr": sub_docs = ...`，随后 `if scores:` 才贴分），而 `get_retrieved_documents` 里 MMR 分支被注释掉、实际走 `set_search_kwargs("similarity", ...)`；`aadd_documents` 用 `del doc.metadata[...]` 删除 7 个字段；ES 的 `docs_ids` 用 `file_id + '_' + str(i)` 重算；`get_retrieved_documents` 用 `retrieval_source` 标记来源。

**架构推论：** 父子检索是「用空间换精度」——向量库存小片段提升语义匹配，docstore 存大块保证生成上下文，但代价是写入时需要两份 id 映射。

**架构推论：** `has_table` 不切分是正确直觉，但整篇带表格的文档若超长，父块会超 token 预算，只能靠下游 `reprocess_source_documents` 裁剪。

**架构推论：** MMR 分支的 scores 未填充说明 MMR 路径在生产中未被使用（或分数由后续 cosine 兜底），这是一个「半实现」的痕迹。

**架构推论：** ES 的 id 重算与 Milvus 的 `file_id + '_' + i` 生成逻辑一致，但依赖 embed_docs 顺序不变，脆弱。

**而有一处主核明显更强：「索引键到基表的映射要由系统保证」。** PG 的二级索引项通过 `ctid` 指向堆元组，`VACUUM FULL` 改 `ctid` 时会同步重建所有索引；QAnything 的父子 id 映射是应用层约定（`id_key` + docstore key），一旦 docstore 写入失败或 id 格式变化，子块会变成孤儿，没有约束能发现。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/core/retriever/parent_retriever.py` | `SelfParentRetriever` | 继承 ParentDocumentRetriever 的定制检索器 |
| `qanything_kernel/core/retriever/parent_retriever.py` | `_aget_relevant_documents` | 子块召回 → 父块回查 → 贴分 |
| `qanything_kernel/core/retriever/parent_retriever.py` | `aadd_documents` | 父/子切分 + metadata 裁剪 + 双写 |
| `qanything_kernel/core/retriever/parent_retriever.py` | `ParentRetriever` | 外壳：动态切分器与混合检索合流 |
| `qanything_kernel/core/retriever/parent_retriever.py` | `get_retrieved_documents` | Milvus + ES 双路合流，打 retrieval_source |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：parent_retriever.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/core/retriever/parent_retriever.py)
- [LangChain ParentDocumentRetriever 文档](https://python.langchain.com/docs/how_to/parent_document_retriever/)
- [PostgreSQL 索引与 ctid 说明](https://www.postgresql.org/docs/current/storage-page-layout.html)

## 与主核 / AI 的关系

父子块检索与主核（多模态数据库内核）在「**索引项如何回查主数据**」这个问题上完全同构——而 PG 的堆表 + 索引 + `ctid` 是教科书答案。

**「子块进 Milvus、父块进 MySQL」对应 PG 的「索引在 `pg_index`、行在堆表」。** 索引项小、可高密度存放，命中后按指针回堆表取完整行。QAnything 的 `id_key` 手工承担了 `ctid` 的角色，但**没有系统级的完整性保证**。

**「retrieval_source 标记」对应 PG 的 `pg_stat` 视图与 `EXPLAIN ANALYZE`。** 都是「这次结果从哪条路径来」的观测信息；但 PG 能用 `EXPLAIN (ANALYZE, BUFFERS)` 看到每个节点的耗时与命中，QAnything 只在 metadata 里写一个字符串。

**「kb_id 分区过滤」对应 PG 的声明式分区与分区裁剪。** `expr = f'kb_id in {partition_keys}'` 是手工拼表达式，PG 的 `PARTITION BY` + `constraint_exclusion` 由规划器自动裁剪。

**「动态重建 retriever」对应 PG 的 `REINDEX` / `ALTER INDEX`.** 参数变化后重建对象，但 PG 有 `CREATE INDEX CONCURRENTLY` 避免阻塞，QAnything 重建期间新实例直接替换、无在线切换语义。

**而有一处主核明显更强：「回查失败要能被检测与修复」。** PG 的索引项指向无效 `ctid` 时可用 `REINDEX` / `VACUUM FULL` 重建；QAnything 的 `amget` 返回 `None` 只是 `res = [d for d in docs if d is not None]` 静默过滤，**没有「孤儿索引项」的告警或修复**。

对 agent 工程最直接的价值有五条。其一，**「小块召回、大块生成」**：agent 检索用小片段、上下文用大段落。其二，**「回查映射要显式标记来源」**：`retrieval_source` 让 agent 知道证据来自哪路。其三，**「索引键到主数据的映射要有校验」**：避免孤儿引用。其四，**「配置变化即重建对象」**：不要让半新半旧的切分器混用。其五，**「MMR 这类半实现路径要标注」**：避免下游误用未完成的检索模式。
