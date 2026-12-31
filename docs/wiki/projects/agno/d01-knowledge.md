---
project: agno
feature: knowledge
title: 知识检索接口
page_type: feature
schema_version: 2
refs:
  - path: libs/agno/agno/knowledge/knowledge.py
    symbols: [Knowledge, search, asearch, insert]
  - path: libs/agno/agno/vectordb/base.py
    symbols: [VectorDb]
---

<figure class="wiki-viz" data-viz="agno-d01-knowledge" data-kind="flow-chart" data-title="Agno 知识检索接口：Knowledge 管线、VectorDb 契约与检索重排"></figure>

## 一句话职责

`Knowledge` 把内容摄取、查询变换、向量检索、重排串成一条可替换的 RAG 管线，并同时支持 page store 与 vector db 两条检索路径。

## 机制是什么

**`Knowledge`（`knowledge/knowledge.py`，5826 行）是「管线的编排者」，而非索引实现。** 它持有 `vector_db`、`contents_db`、`page_store`、`reader`、`reranker`、`query_transformer` 等组件；真正的索引操作委托给 `VectorDb` 抽象基类（`vectordb/base.py`，344 行）。

**检索有两条路径。** `search(query, max_results, filters, search_type, user_id, run_response)` 首先检查 `self.page_store`：若有，则拒绝 filters（「Page knowledge does not support filters」），走 `search_pages` + `_page_documents` + `_rerank_documents`；否则走 `vector_db.search`。这种二分在 `asearch` 里同样存在。

**查询变换与重排是分离的两步。** 代码注释写明：「The transform changes what is searched for; reranking still scores against the question the caller asked, not an invented stand-in for it.」即查询变换只改「搜什么」，重排仍按用户原问题打分。`_skip_transform_for_keyword` 在 keyword 搜索时跳过变换，因为「Keyword search ANDs query terms」。

**`VectorDb` 定义 provider 契约。** 抽象方法含 `create` / `async_create` / `name_exists` / `id_exists` / `content_hash_exists` / `insert` / `async_insert` / `search` / `async_search` / `delete` 等。`content_hash_exists` 的 docstring 要求：「Must match exactly the rows a delete of the same content hash under the same user_id would clear, never more.」——**这是摄取幂等性的契约基础**。

### 为什么用 ContextVar

共享 store 下 per-search 的暂停 —— 不能写成实例属性，会撞车。

### 为什么 page 路径不支持 filters

page 检索不是向量检索 —— 过滤语义不同。

### 为什么用摘要跳过重嵌入

摘要没变说明内容没变 —— 省一次嵌入。

### 为什么顺序是「嵌入→删除→写入」

中间态不能丢数据 —— 顺序有讲究。

### 为什么 page 路径不共享 filters

过滤对方不认 —— 直接拒绝。

### 为什么过滤只在 vector 路

page 存储没有过滤语义。

### 为什么 suppress 用 with

出了作用域就恢复 —— 作用域受限。

### 为什么把组件都做成可替换

reader、transformer、vector_db、reranker —— 各换各的。

### 为什么一条管线串起来

读、变换、检索、重排 —— 顺序就是数据流。

### 为什么每个组件可替换

检索链路长 —— 要能换某一环。

### 为什么在 store 层留 reranker

旧的用法还在 —— 兼容。

### 为什么页面摘要能跳过嵌入

摘要代表内容 —— 没变就不用重算。

## 怎么实现的

**重排器用 ContextVar 做「每次搜索暂停」。** `_RERANKER_SUPPRESSED: ContextVar[bool]` 与 `suppress_reranker()` 上下文管理器让 `VectorDb.reranker` 属性在本次搜索期间返回 None。docstring 解释：Knowledge 应用自己的 reranker 时暂停 store 的 reranker；flag 是 per-search 而非属性写，**共享同一个 store 的其他 Knowledge 不会看到被别人暂停的值**。

**摄取前先嵌入，避免删除后丢失。** `embed_before_replace` / `aembed_before_replace` 的 docstring：「Embed documents in place before an upsert deletes the chunks they replace.」异步版优先用 embedder 的 batch API（`enable_batch` + `async_get_embeddings_batch_and_usage`），避免「一次批量调用退化成逐文档调用」；`raise_embedding_failures` 会跳过「Event loop is closed」这类可能已成功的情况，但重抛第一个真实错误。

**无嵌入的块被跳过而不是让整批失败。** `retrievable_documents` 注释解释：vector store 会拒绝空向量（「vector must have at least 1 dimension」），这会让整批写入失败、连已嵌入的块一起丢；跳过无嵌入块让好块落盘，摄取计数报 PARTIAL。

**page 同步按摘要跳过重嵌入。** `Knowledge` 的 page 摄取逻辑（第 3400 行附近）注释原文：「A page whose stored text digest is unchanged refreshes its row without re-embedding; a changed page replaces its vectors wholesale」。抓取失败的页面若之前有成功版本则保留旧向量（「a transient fetch failure must not demote good, searchable content」）。

### 为什么先嵌入后删除

upsert 会删掉被替换的块 —— 先算好新嵌入再删，避免丢数据。

### 为什么用 hashing 判重

content_hash_exists 契约 —— 同一内容同 hash。

### 为什么 is_closed 被跳过

Event loop is closed 可能已成功 —— 不能误判。

### 为什么用摘要比对

摘要没变就不用重算嵌入 —— 便宜。

### 为什么异步走 to_thread 风格

embedder 的批量接口优先 —— 避免退化。

### 为什么先读摘要

用来判断是否需要重嵌 —— 前置。

### 为什么按 content_hash 去重

同内容同 hash —— 幂等基础。

### 为什么用 ContextVar 而不是线程局部

异步任务下上下文 —— ContextVar 更合适。

### 为什么用 hashing 而不是 id

内容相同就是重复 —— 按内容判。

### 为什么用 to 前缀判重

content_hash 之外还有 id 判重。

### 为什么用 dict 做 context

ContextVar 存 bool —— 一个开关。

### 为什么用 ContextVar 的 set/reset

with 块里 set，出块 reset —— 安全。

### 为什么用 async 版批量接口

一次批量调用而不是逐个 —— 更省。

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

## 先讲个场景

### 场景一：两条检索路径

有 page_store 就走 search_pages + _page_documents + _rerank_documents，否则走 vector_db.search —— 两条路。

### 场景二：page 路径拒绝 filters

注释：Page knowledge does not support filters —— 走 page 时不带过滤。

### 场景三：变换只改搜什么

注释：The transform changes what is searched for; reranking still scores against the question the caller asked。

### 场景四：重排是 per-search 的

suppress_reranker 用 ContextVar 暂停 store 的 reranker —— 共享 store 的其他 Knowledge 看不到。

### 场景五：keyword 搜索跳变换

_skip_transform_for_keyword —— Keyword search ANDs query terms。

### 场景六：部分成功要报告

跳过无嵌入块后计数报 PARTIAL —— 不是全有或全无。

### 场景七：一条管线四个组件

reader、query_transformer、vector_db、reranker —— 全可替换。

### 场景八：三个入口

insert、search 与 asearch —— 摄取与检索。

### 场景九：adapter 必须守契约

content_hash_exists 必须与 delete 覆盖范围一致 —— 否则判重不可靠。

### 场景十：两条路一个入口

search(query, max_results, filters, search_type, user_id, run_response) —— 统一入口。

### 场景十一：变换配置在 Knowledge 上

The transform applies here too: it is configured on Knowledge, not on a store。

### 场景十二：理解要的是可替换

管线的每个组件都能换 —— 实现不动上层。

### 场景十三：PARTIAL 是一种结果

不是失败 —— 一部分成功。

### 场景十四：一次搜索从变换开始

query_transformer 改 query → 检索 → 重排 —— 三步。

### 场景十五：page 与 vector 复算

两条路共用一套变换与重排 —— 只在检索这一步分叉。

## 数据结构长什么样

### Knowledge 持有的组件

vector_db、contents_db、page_store、reader、reranker、query_transformer —— 一条可替换的管线。

### VectorDb 的抽象方法

create / async_create / name_exists / id_exists / content_hash_exists / insert / async_insert / search / async_search / delete。

### _RERANKER_SUPPRESSED ContextVar

ContextVar[bool] —— 让 VectorDb.reranker 本次搜索返回 None。

### suppress_reranker 上下文管理器

在 with 语句内生效 —— per-search。

### embed_before_replace

一个异步 or 同步的辅助 —— 先嵌入再替换。

### retrievable_documents

过滤掉没有嵌入的文档 —— 剩下的还能写。

### ContextVar 与实例属性的区别

前者 per-task，后者全局共享 —— 同一个 store 的多个 Knowledge 不会互相影响。

### 为什么 Knowledge 有 5826 行

摄取、检索、变换、重排都在这。

### 为什么 contents_db 单独存在

内容库与向量库分开 —— 两套存储。

### 为什么 reader 可替换

文档解析器 —— 换实现不动管线。

### 为什么 reranker 可替换

重排模型 —— 独立组件。

### 为什么 query_transformer 可替换

变换策略 —— 独立组件。

### 为什么 page_store 存在就能走 page 路

它是 page 知识的来源 —— 有就优先。

### 为什么 VectorDb 有 async 方法

异步 provider —— 对应一套 async 接口。

### 为什么 content_hash 要做契约

判重靠它 —— 同一内容同 hash。

### 为什么有 id_exists

按 id 判重 —— 另一条判重路径。

### 为什么有 name_exists

集合名判重 —— create 前检查。

### 为什么有 search 与 async_search

两个入口 —— 同步与异步。

### 为什么有 delete

删除也是契约的一部分 —— 摄取要清旧。

### 为什么 VectorDb 有 344 行

抽象方法多 —— 接口宽度。

### 为什么 async 方法成对

每个方法一个 async 版 —— 接口对称。

### 为什么 hashing 叫 content_hash

按内容算 hash —— 不是 id。

### 为什么 Knowledge 依赖 contents_db

内容库记录 —— 与向量分开。

### 为什么 reranker 可空

可选组件 —— 不做重排也能检索。

### 为什么 query_transformer 可空

可选 —— 不做变换也行。

### 为什么 search_type 是参数

全文还是向量 —— 一个枚举。

### 为什么 max_results 是参数

返回条数 —— 调用方定。

### 为什么 user_id 参与检索

按用户过滤 —— 隔离。

### 为什么 run_response 也传

结果要挂到 run 上 —— 上下文。

### 为什么 insert 有许多参数

文档、metadata、一批参数 —— 一个入口。

### 为什么 filter 在 search 里

检索可按 payload 过滤 —— 但 page 路不支持。

### 结构小结

Knowledge 持六个可替换组件，VectorDb 定契约，ContextVar 管重排抑制 —— 分层的管线结构。

### 为什么 page_store 是可选的

没有 page 就走向量 —— 两路。

### 为什么 page 路重排单独一个函数

_page_documents 与 _rerank_documents —— 两步。

### 为什么 store 的 reranker 能被抑制

同一 store 被多个 Knowledge 共享 —— 要能暂停。

### 为什么 Knowledge 有 5826 行

它是整条 RAG 管线的编排者，包含摄取、检索、变换与重排的全部逻辑。

### 为什么 store 的 reranker 与 Knowledge 的分开

suppress 只隐藏 store 的 —— Knowledge 的照常工作。

### 为什么要有 Content 计数器

PARTIAL 与 SUCCESS 都要能数出来。

## 一次操作里数据怎么变

### 一次 search

检查 page_store → 选路径 → 变换 → 检索 → 重排 → 返回。

### 一次 suppress_reranker

with block 里 VectorDb.reranker 属性返回 None —— 出 block 恢复。

### 一次 embed_before_replace

先把新嵌入算出来 → 再让 upsert 删除旧块 —— 中间态不丢数据。

### 一次 page 摘要判定

摘要没变就刷新行不重嵌入 —— 变了就整批替换向量。

### 一次 抓取失败

有过成功版本的页面保留旧向量 —— 不降级旧内容。

### 一次 insert 内容

摄取 → 嵌入 → 存储 —— 三步。

### 一次 insert 重复内容

content_hash_exists 判断 —— 幂等。

### 一次 报 PARTIAL

跳过无嵌入块 —— 计数为 PARTIAL。

### 一次 page 抓取

fetch → 摘要比对 → 嵌入 —— page 摄取。

### 一次 异步批量嵌入

enable_batch 与 async_get_embeddings_batch_and_usage —— 避免逐文档退化。

### 一次 异常处理

raise_embedding_failures 跳过 Event loop is closed，重抛第一个真实错误。

### 一次 search 里的 transform

transform 配置在 Knowledge，不在 store —— 第 1210 行注释。

### 一次 rerank 用原问题

reranking still scores against the question the caller asked —— 第 1236 行注释。

### 一次 无嵌入块

retrievable_documents 丢掉它 —— 其余还能写。

### 一次 upsert 替换

先嵌入新块，再删旧块 —— 顺序不能反。

### 一次 摘要变了

页面改变 → 整批替换向量 —— A changed page replaces its vectors wholesale。

### 一次 摘要没变

刷新行但不重新嵌入 —— 省。

### 一次 检索命中 page 路

search_pages → _page_documents → _rerank_documents。

### 一次 检索命中 vector 路

vector_db.search —— 直接走向量库。

### 一次 过滤被拒绝

page 路里带 filters —— 报错。

### 一次 变换被跳过

_skip_transform_for_keyword —— 关键字搜索。

### 一次 两个重排器

store 自己的 + Knowledge 的 —— 用 suppress 停掉前者。

### 一次 释放上下文

with 结束 → ContextVar 复位 —— 为下一次搜索准备。

### 一次 查询经变换

query_transformer 改写 —— 再检索。

### 一次 重排分两处

store 的重排 + Knowledge 自己的 —— 前者已被抑制。

### 一次 文档预处理

reader 读入 → 分块 → 嵌入 —— 摄取链。

### 一次 索引写入

vector_db.insert —— 委托给 provider。

### 一次 读 content_db

内容与向量分库存 —— 查内容库。

### 一次 一次完整 search

query → transform → search → rerank → 返回。

### 一次 拒 filters

page 路带 filters 就报错 —— 不支持。

### 一次 走 vector_db

search 按 query 拿结果 —— 与 page 路二选一。

### 一次 重排结果

_score 排序后返回 —— 前端看到的顺序。

### 一次 变换后的 query

新字符串作为检索词 —— 仍按原问题重排。

### 一次 批量失败

raise_embedding_failures 重抛第一个真实错误。

### 一次 page 摘要

相同就跳过嵌入 —— 不同才整批替换。

### 一次 返回结果带来源

文档带元数据 —— 供上层引用。

### 一次 变换失败

变换抛错 —— 检索中止。

### 一次 嵌入后统计

成功数与失败数分开报 —— PARTIAL。

## 边界与常见误解

- 不是 page 路径也能过滤：page knowledge 拒绝 filters。
- 不是 query transform 影响打分：「搜什么」与「拿什么打分」两回事。
- 不是幂等由存储层强制：content_hash_exists 是契约，靠 adapter 实现。
- 不是每个块都能进索引：没有嵌入的块被跳过，整批报 PARTIAL。

- 不是 keyword 也做变换：keyword 跳变换。
- 不是 page 抓取失败就要清空：保留旧向量。
- 不是检索总能重排：reranker 可空。
- 不是所有块都能进：空向量被拒。

- 不是所有场景都要 page_store：没有就走 vector 路。
- 不是所有 block 都有向量：空向量的会被拒。
- 不是 transform 会改打分：两回事。

- 不是异步批量一定快：要看 embedder 支不支持 batch。

- 不是 page_store 永远走 page：要看有没有 page。
- 不是 reranker 一定用 store 的：可以 suppress 掉。
- 不是所有页面都会重嵌：摘要不变就不。

- 不是 batch API 一定存在：要 embedder 支持。

- 不是所有查询都要变换：keyword 跳过。
- 不是所有检索都要重排：reranker 为空就不做。

- 不是所有内容都写 contents_db：取决于配置。

- 不是所有 page 都重嵌：摘要不变就跳过。
- 不是每个空块都抛错：被过滤掉。
- 不是每次 search 都 fiters：参数可空。

- 不是每批都能写完：部分成功是常态。

- 不是两个重排器先后都跑：store 的被 suppress。
- 不是每页都整批替换：摘要不变则刷新。
