---
project: onyx
feature: document-index
title: 文档索引能力混入
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/document_index/interfaces.py
    symbols: [DocumentIndex, HybridCapable, IdRetrievalCapable, TenantState, IndexingMetadata, ContentMatchCapable, RandomCapable]
  - path: backend/onyx/document_index/factory.py
    symbols: [get_default_document_index, build_opensearch_document_index, _build_tenant_state]
---
## 一句话职责

用八个能力混入组合出可插拔的文档索引接口，并由工厂按 search settings 与多租户状态给出默认实现。

## 机制是什么

`backend/onyx/document_index/interfaces.py` 开头有一段**定义术语的注释**，理解整套设计必须先读它：

```
# NOTE: "Document" in the naming convention is used to refer to the entire
# document as represented in Onyx. What is actually stored in the index is the
# document chunks. By the terminology of most search engines / vector databases,
# the individual objects stored are called documents, but in this case it refers
# to a chunk.
```

**这条命名约定是整套接口的地基**：索引里存的是 chunk，但接口一律说 "document"。如果不先读这段注释，看 `id_based_retrieval` 的 docstring 会以为它取的是文档，实际取的是 chunk 集合。

**`DocumentIndex` 不是一个大接口，而是八个 `abc.ABC` 的组合**：

```python
class DocumentIndex(
    SchemaVerifiable,
    Indexable,
    Updatable,
    Deletable,
    HybridCapable,
    IdRetrievalCapable,
    RandomCapable,
    ContentMatchCapable,
    abc.ABC,
):
    """
    A valid document index that can plug into all Onyx flows must implement all
    of these functionalities.
    """
```

`__all__` 还专门把八个混入列成「Capability mixins - for custom compositions or type checking」，注释写 `# Capability mixins - for custom compositions or type checking`。**这是明确的邀请：调用方可以只继承需要的混入做自定义组合，不必实现整个 `DocumentIndex`。**

**八个混入各自的职责边界写得很细**：

- **`SchemaVerifiable`**：校验索引 schema 定义有效；
- **`Indexable`**：`index(chunks, indexing_metadata)`，注释写 `# Information about chunk counts for efficient cleaning / updating`；
- **`Updatable`**：更新 ACL、文档集归属、boost、hidden 标志、Project 归属，docstring 逐条列出；
- **`Deletable`**：`delete(document_id, chunk_count=None)` 与 `delete_documents(document_ids)`，后者注释写 `# Missing documents are not an error`；
- **`HybridCapable`**：混合检索、纯关键词、纯语义、关键词计数；
- **`IdRetrievalCapable`**：按文档 ID 取整篇/某段，或取 `leading_chunks_retrieval`；
- **`RandomCapable`**：随机抽样，`dirty` 参数用于判断 chunk 是否已迁到 secondary index；
- **`ContentMatchCapable`**：穷举式分页内容匹配，docstring 直接把它类比成 PG 的 keyset 分页。

**第三个要点是「tenant 状态是一等公民」**。`TenantState` 是 frozen pydantic 模型：

```python
class TenantState(BaseModel):
    """
    Captures the tenant-related state for an instance of DocumentIndex.

    NOTE: Tenant ID must be set in multitenant mode.
    """
    model_config = {"frozen": True}
    tenant_id: str
    multitenant: bool
```

配套的 `@model_validator(mode="after")` 在 `multitenant=True` 且 `tenant_id` 为空时抛 `ValueError("Bug: Tenant ID must be set in multitenant mode.")`。**用 frozen 模型 + after validator，而不是让每个索引实现自己判空**——把「多租户必须有租户 ID」这条不变量压进构造期，构造成功之后就永远成立。

**第四个要点是「索引对(\"primary\", \"secondary\")成对出现」**。`get_default_document_index` 返回的是 `OpenSearchIndexPair`：

```python
primary = build_opensearch_document_index(search_settings)
if secondary_search_settings is None:
    return OpenSearchIndexPair(primary=primary, secondary=None, ...)
secondary = build_opensearch_document_index(secondary_search_settings)
return OpenSearchIndexPair(
    primary=primary,
    secondary=secondary,
    secondary_embedding_dim=secondary_indexing_setting.final_embedding_dim,
    primary_backfill_in_progress=primary_backfill_in_progress,
)
```

docstring 解释了 `primary_backfill_in_progress` 的用途：`marks the primary as an INSTANT reindex-port target still backfilling`。**「换 embedding 模型」这件事被建模成「同时持有新旧两个索引」，而不是「原地改」**——读路径可以按需选，写路径可以把数据同时写两边。

## 怎么实现的

**`ContentMatchCapable` 的 docstring 是全文件最「数据库味」的一段**：

```
Documents come in `date_field` order, then document ID in the same
direction. Documents without the date come last. Each page reads the
live index, like a keyset listing in Postgres: a document whose date
changes between pages can be skipped or listed twice.
```

**它主动承认了 keyset 分页的代价**：翻页之间数据变了，某条可能漏掉或重复。**把「已知的不一致窗口」写进 docstring，是一种诚实接口设计**——调用方知道该不该在翻页期间容忍变更，而不是以为拿到快照。

`count_documents_by_content` 还带两个止损参数：`max_count`（数到这么多就停）与 `deadline`（`time.monotonic()` 值，第一页结束时超过就中断）。docstring 写 `# A search timeout after the first page ends the count early with the pages already counted.`——**宁可返回不精确但有限的结果，也不让一次 count 挂死请求**。

**`IdRetrievalCapable.id_based_retrieval` 的 docstring 藏着一条脆弱假设**：

```
Downstream currently assumes that the chunking does not introduce overlaps between the chunks. If there are overlaps for the chunks, then the reconstructed document or extended section will have duplicate segments.
```

**这正是 b02 里 `CHUNK_OVERLAP = 0` 的下游原因**。两处代码相隔很远，但被这一句 docstring 绑定——改切块重叠就必须回来改这里，否则重建文档会出现重复段落。

**`leading_chunks_retrieval` 把知识范围收窄到极致**：docstring 写 `attached_document_ids must be set, and it alone chooses the documents: the other knowledge filters (hierarchy nodes, document sets, persona, project) must be empty.`，并且列出 `Raises: ValueError` 的三种情形。**「前置条件不满足就抛错」而不是「悄悄忽略其它过滤器」**——这是接口层的防御，防止「以为只取了附加文档，实际混进了 persona 的知识」。

**`Updatable.update` 用 `None` 表达「这个字段不用改」**：

```
Each update request in the list applies its changes to a list of
document IDs. None values mean that the field does not need an update.
```

一批 `MetadataUpdateRequest` 可以覆盖多组文档、每组只改部分字段。**这是「批量部分更新」的紧凑表达**，避免为每种字段组合写一个方法。

**`Deletable.delete` 的 TODO 暴露了历史包袱**：`# TODO(andrei): Fine for now but this can probably be a batch operation that takes in a list of IDs.` 与 `# TODO(andrei): Shouldn't this also have some acl filtering at minimum?`。**接口作者知道这两处不理想，但没有为了「设计完美」而阻塞发布**——先留 TODO，等 `delete_documents` 批量版与权限校验成熟。

**工厂里有一条关键的「禁用索引」路径**：

```python
if DISABLE_VECTOR_DB:
    return DisabledDocumentIndex()
```

**`DisabledDocumentIndex` 是空实现（Null Object）**，让上层不必到处写 `if DISABLE_VECTOR_DB`。这是把「功能关闭」建模成「换一个合法实现」，而不是让调用方分支。

**`_build_tenant_state()` 把租户上下文收成一行**：

```python
return TenantState(tenant_id=get_current_tenant_id(), multitenant=MULTI_TENANT)
```

**`get_current_tenant_id()` 来自 contextvar**，因此同一份工厂代码在不同请求里自动带上正确租户，不需要每个调用点传 `tenant_id`。`build_opensearch_document_index` 再把 `IndexingSetting.from_db_model(search_settings).final_embedding_dim` 传进去——**embedding 维度不是硬编码，而是从 search settings 行里解析**，这正是换模型能平滑过渡的前提。

## 关键取舍

**源码事实：** `backend/onyx/document_index/interfaces.py`（660 行）定义 `__all__` 中的八类混入 `SchemaVerifiable` / `Indexable` / `Deletable` / `Updatable` / `IdRetrievalCapable` / `HybridCapable` / `RandomCapable` / `ContentMatchCapable`，以及组合类 `class DocumentIndex(SchemaVerifiable, Indexable, Updatable, Deletable, HybridCapable, IdRetrievalCapable, RandomCapable, ContentMatchCapable, abc.ABC)`（docstring `A valid document index that can plug into all Onyx flows must implement all of these functionalities.`）。`class TenantState(BaseModel)` 带 `model_config = {"frozen": True}` 与 `check_tenant_id_is_set_in_multitenant_mode`，原文 `raise ValueError("Bug: Tenant ID must be set in multitenant mode.")`。`ContentMatchCapable.match_documents_by_content` docstring 原文 `Each page reads the live index, like a keyset listing in Postgres: a document whose date changes between pages can be skipped or listed twice.`；`IdRetrievalCapable.id_based_retrieval` docstring 原文 `Downstream currently assumes that the chunking does not introduce overlaps between the chunks.`；`Deletable.delete` 带两条 TODO。文件头部术语注释原文 `What is actually stored in the index is the document chunks... in this case it refers to a chunk.`。`backend/onyx/document_index/factory.py`（69 行）的 `get_default_document_index` 中 `if DISABLE_VECTOR_DB: return DisabledDocumentIndex()`，返回 `OpenSearchIndexPair(primary, secondary, secondary_embedding_dim=..., primary_backfill_in_progress=...)`；`build_opensearch_document_index` 用 `IndexingSetting.from_db_model(search_settings).final_embedding_dim`；`_build_tenant_state` 用 `TenantState(tenant_id=get_current_tenant_id(), multitenant=MULTI_TENANT)`。

**架构推论：** 八个混入 + 一个组合类，是**「能力可枚举」与「完整实现可验证」两全**。调用方既能 `issubclass(cls, HybridCapable)` 探测能力，又能要求「接入所有 Onyx 流程」的对象必须是 `DocumentIndex`。代价是八个抽象类的空方法样板不少，且混入之间没有依赖约束——比如 `HybridCapable` 并不强制你也实现 `SchemaVerifiable`。

**架构推论：** frozen `TenantState` + after validator，把「多租户必须有租户 ID」从**运行期检查提前到构造期**。一旦对象造出来，任何调用方都不必再判空。这是「不变量下沉到值对象」的典型做法。

**架构推论：** `ContentMatchCapable` 把 keyset 分页的已知不一致窗口写进 docstring，是**把「接口保证的边界」显式化**。它没承诺快照一致，调用方就不会误用。这比一个看似强、实际做不到的承诺要健康。

**架构推论：** `id_based_retrieval` 的「chunk 不重叠」假设，是**跨文件的隐式契约**。它没有被类型表达，只活在 docstring 里；一旦 b02 改了 `CHUNK_OVERLAP`，这里就会静默出错。这是这套分层最脆弱的一处。

**架构推论：** `DisabledDocumentIndex` 用 Null Object 代替分支，让「关掉向量库」不改变上层控制流。**代价是实现方必须补齐全部八个混入的空方法**，否则 Null Object 自己就会破坏 `isinstance` 语义。

**而有一处主核明显更强：「能力集合要能被查询，而不只是被继承」。** onyx 的能力靠 `issubclass` 判定，只能在 Python 进程内做，且没有「哪个索引实现支持哪些能力」的运行期目录；**主核的 `pg_am` / `pg_class.relam` 把访问方法能力登记成行，任何客户端都能 SELECT**。

对 agent 工程最直接的价值有五条。其一，**「能力用混入、组合用一个接口」**：探测与契约两全。其二，**「不变量下沉到不可变值对象」**：构造期校验，之后免检。其三，**「接口保证的边界要写进 docstring」**：keyset 分页的漏/重窗口必须明示。其四，**「跨文件假设要显式标注」**：chunk 不重叠这类假设必须双向引用，否则改动会静默破坏。其五，**「功能开关用 Null Object 而非分支」**：让上层控制流保持不变，代价是实现完整接口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/document_index/interfaces.py` | `DocumentIndex` | 八个能力混入的组合接口（660 行） |
| `backend/onyx/document_index/interfaces.py` | `SchemaVerifiable` / `Indexable` | schema 校验与写入契约 |
| `backend/onyx/document_index/interfaces.py` | `Updatable` / `Deletable` | 部分字段更新与按文档删除 |
| `backend/onyx/document_index/interfaces.py` | `HybridCapable` | 混合 / 关键词 / 语义检索与关键词计数 |
| `backend/onyx/document_index/interfaces.py` | `IdRetrievalCapable` | 按 ID 取 chunk、leading chunks、隐含「chunk 不重叠」假设 |
| `backend/onyx/document_index/interfaces.py` | `RandomCapable` / `ContentMatchCapable` | 随机抽样与 keyset 式穷举匹配 |
| `backend/onyx/document_index/interfaces.py` | `TenantState` | frozen 租户状态，构造期校验多租户 ID |
| `backend/onyx/document_index/interfaces.py` | `IndexingMetadata` | 新旧 chunk 计数差量，供索引精确清理 |
| `backend/onyx/document_index/factory.py` | `get_default_document_index` | 工厂：禁用时 Null Object、正常时 primary/secondary 对 |
| `backend/onyx/document_index/factory.py` | `build_opensearch_document_index` | 用 search settings 的 embedding 维度构造单索引 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：document_index/interfaces.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/document_index/interfaces.py)
- [OpenSearch 索引与映射文档](https://opensearch.org/docs/latest/im-plugin/index/)
- [PostgreSQL 系统目录 pg_am](https://www.postgresql.org/docs/current/catalog-pg-am.html)

## 与主核 / AI 的关系

`DocumentIndex` 的混入体系与主核 `engine/db/` 在「**如何定义一组可插拔的存储能力**」上几乎是一一对应的。

**八个混入对应 PG 的访问方法能力位。** `pg_am` 用 `amcanorder` / `amcanreturn` / `amgettuple` 等字段声明一个索引访问方法支持什么；onyx 用八个 `abc.ABC` 声明一个索引实现必须实现什么。差别是 **PG 的能力是表里的行、可 SELECT；onyx 的能力是 Python 类型、只能 `issubclass`**。

**primary/secondary 索引对对应 PG 的索引换模型重建。** `OpenSearchIndexPair` 同时持有新旧两个索引并标 `primary_backfill_in_progress`，等价于 PG 的 `CREATE INDEX CONCURRENTLY` 期间新旧索引并存，`indisvalid` 标记新索引是否可用。onyx 的 `dirty` 标志（见 `RandomCapable.random_retrieval`）就是「这条 chunk 还没迁过去」的标记。

**`TenantState` 与 `search_path` / 多租户 schema。** frozen 的租户状态在构造期绑定租户；PG 把租户隔离落在 `search_path` 与 schema 上。差别是 PG 的当前 schema 可从 `current_schema()` 查询，onyx 的 `get_current_tenant_id()` 只在 contextvar 里。

**keyset 分页与 `EXPLAIN` 的游标扫描。** `ContentMatchCapable` 明说「翻页期间数据变了会漏或重」，等价于 PG 游标在不同快照下的行为；主核会把访问路径和行数打到 `EXPLAIN ANALYZE`，onyx 没有等价的运行期可观测性。

**Null Object 与 `DISABLE_VECTOR_DB`。** `DisabledDocumentIndex` 对应 PG 里「关闭某功能时返回空实现」的模式，让上层无需分支。但 PG 的系统视图会显示功能是否启用，onyx 的禁用状态只在环境变量里。

**对 agent 的启示。** 其一，能力用混入定义、完整对象用组合接口约束；其二，不变量放进不可变值对象、构造期校验；其三，接口的保证边界（如分页一致性）必须写清；其四，跨文件假设要双向标注，否则一处改动静默破坏另一处；其五，功能开关用 Null Object 保留控制流——但也要像 PG 那样，让「当前状态」可查询。
