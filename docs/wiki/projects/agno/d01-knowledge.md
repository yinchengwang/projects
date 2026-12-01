---
project: agno
feature: knowledge
title: 知识检索接口
page_type: feature
schema_version: 1
refs:
  - path: libs/agno/agno/knowledge/knowledge.py
    symbols: [Knowledge, search, asearch, insert]
  - path: libs/agno/agno/vectordb/base.py
    symbols: [VectorDb]
---
## 一句话职责

`Knowledge` 把内容摄取、查询变换、向量检索、重排串成一条可替换的 RAG 管线，并同时支持 page store 与 vector db 两条检索路径。

## 机制是什么

**`Knowledge`（`knowledge/knowledge.py`，5826 行）是「管线的编排者」，而非索引实现。** 它持有 `vector_db`、`contents_db`、`page_store`、`reader`、`reranker`、`query_transformer` 等组件；真正的索引操作委托给 `VectorDb` 抽象基类（`vectordb/base.py`，344 行）。

**检索有两条路径。** `search(query, max_results, filters, search_type, user_id, run_response)` 首先检查 `self.page_store`：若有，则拒绝 filters（「Page knowledge does not support filters」），走 `search_pages` + `_page_documents` + `_rerank_documents`；否则走 `vector_db.search`。这种二分在 `asearch` 里同样存在。

**查询变换与重排是分离的两步。** 代码注释写明：「The transform changes what is searched for; reranking still scores against the question the caller asked, not an invented stand-in for it.」即查询变换只改「搜什么」，重排仍按用户原问题打分。`_skip_transform_for_keyword` 在 keyword 搜索时跳过变换，因为「Keyword search ANDs query terms」。

**`VectorDb` 定义 provider 契约。** 抽象方法含 `create` / `async_create` / `name_exists` / `id_exists` / `content_hash_exists` / `insert` / `async_insert` / `search` / `async_search` / `delete` 等。`content_hash_exists` 的 docstring 要求：「Must match exactly the rows a delete of the same content hash under the same user_id would clear, never more.」——**这是摄取幂等性的契约基础**。

## 怎么实现的

**重排器用 ContextVar 做「每次搜索暂停」。** `_RERANKER_SUPPRESSED: ContextVar[bool]` 与 `suppress_reranker()` 上下文管理器让 `VectorDb.reranker` 属性在本次搜索期间返回 None。docstring 解释：Knowledge 应用自己的 reranker 时暂停 store 的 reranker；flag 是 per-search 而非属性写，**共享同一个 store 的其他 Knowledge 不会看到被别人暂停的值**。

**摄取前先嵌入，避免删除后丢失。** `embed_before_replace` / `aembed_before_replace` 的 docstring：「Embed documents in place before an upsert deletes the chunks they replace.」异步版优先用 embedder 的 batch API（`enable_batch` + `async_get_embeddings_batch_and_usage`），避免「一次批量调用退化成逐文档调用」；`raise_embedding_failures` 会跳过「Event loop is closed」这类可能已成功的情况，但重抛第一个真实错误。

**无嵌入的块被跳过而不是让整批失败。** `retrievable_documents` 注释解释：vector store 会拒绝空向量（「vector must have at least 1 dimension」），这会让整批写入失败、连已嵌入的块一起丢；跳过无嵌入块让好块落盘，摄取计数报 PARTIAL。

**page 同步按摘要跳过重嵌入。** `Knowledge` 的 page 摄取逻辑（第 3400 行附近）注释原文：「A page whose stored text digest is unchanged refreshes its row without re-embedding; a changed page replaces its vectors wholesale」。抓取失败的页面若之前有成功版本则保留旧向量（「a transient fetch failure must not demote good, searchable content」）。

## 关键取舍

**源码事实：** `knowledge/knowledge.py`（5826 行）`search` 第 1210 行注释「The transform applies here too: it is configured on Knowledge, not on a store」与第 1236 行「reranking still scores against the question the caller asked」；第 1203 行「Page knowledge does not support filters」。`vectordb/base.py`（344 行）`suppress_reranker` 第 104 行「Hide the store's own reranker from VectorDb.reranker for this call only」，`retrievable_documents` 第 68 行「Drop documents that carry no embedding, so the rest of the batch can still be written」，`embed_before_replace` 第 35 行「Embed documents in place before an upsert deletes the chunks they replace」。

**架构推论：** 「检索两条路径」让 Knowledge 同时服务文档 RAG 与网页/站点型知识，代价是 page 路径不支持 filters。

**架构推论：** 「ContextVar 暂停重排」比写实例属性更安全——共享 store 不会被跨请求污染。

**架构推论：** 「摄取先嵌入后删除」避免 upsert 的中间态丢失数据。

**架构推论：** 「部分成功 + PARTIAL 报告」比「全有或全无」更适合真实 RAG 摄取。

**而有一处主核明显更强：** `VectorDb` 的幂等靠 `content_hash_exists` 契约约定，没有主核 `index/btree.c` 那样的唯一索引约束强制；主核的约束在存储层拒绝重复，Agno 依赖每个 adapter 正确实现。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/agno/agno/knowledge/knowledge.py` | `Knowledge` | 知识管线编排者 |
| `libs/agno/agno/knowledge/knowledge.py` | `search` / `asearch` | 双路径检索入口 |
| `libs/agno/agno/knowledge/knowledge.py` | `insert` / `ainsert` | 内容摄取 |
| `libs/agno/agno/vectordb/base.py` | `VectorDb` | provider 抽象基类 |
| `libs/agno/agno/vectordb/base.py` | `suppress_reranker` | ContextVar 重排暂停 |
| `libs/agno/agno/vectordb/base.py` | `embed_before_replace` | 先嵌入后替换 |
| `libs/agno/agno/vectordb/base.py` | `retrievable_documents` | 跳过无嵌入块 |

## 参考

- [Agno 源码：knowledge/knowledge.py](https://github.com/agno-agi/agno/blob/main/libs/agno/agno/knowledge/knowledge.py)
- [Agno Knowledge 文档](https://docs.agno.com/knowledge/overview)
- [PostgreSQL 索引文档](https://www.postgresql.org/docs/current/indexes.html)

## 与主核 / AI 的关系

知识检索与主核 `engine/db/` 的 `index/` + `storage/` 在「**索引与使用的分离**」上高度同构。

**向量索引 ≈ B-tree 索引。** `VectorDb.search` 找候选、`Knowledge.search` 重排后返回，对应主核 `index/btree.c` 的 `(key, RID)` 定位 + `storage/heap.c` 的 `heap_get(RID)` 取行。**都是「索引用于找、堆表用于用」**。

**content_hash 幂等 ≈ 唯一索引。** `content_hash_exists` 是契约约定；主核的唯一索引在存储层强制，违例直接拒绝。**差距在于**：Agno 的幂等依赖 adapter 实现正确。

**ContextVar 暂停 ≈ 会话级 GUC。** `suppress_reranker` 是 per-search 设置，对应 PostgreSQL 的 `SET LOCAL` / GUC 在事务内生效、事务结束恢复——**都是作用域受限的设置**。

**而有一处主核明显更强：** 主核有 `EXPLAIN ANALYZE` 展示走了哪个索引、耗时多少；Agno 的检索路径没有可查询的执行计划视图。

**对 agent 工程的五条启示。** 其一，**检索管线分「变换/检索/重排」三步**，职责清晰。其二，**作用域设置用 ContextVar**，别写共享实例属性。其三，**摄取前先嵌入**，避免 upsert 删除中间态丢数据。其四，**部分成功要可报告**（PARTIAL），别让一个坏块毁掉整批。其五，**幂等要写进 provider 契约**，并要求实现方显式保证。
