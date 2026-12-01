---
project: mem0
feature: entity-linking
title: 内建实体链接（原图记忆）
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [entity_store, _upsert_entity, _normalize_entity_text, _remove_memory_from_entity_store, _link_entities_for_memory]
  - path: mem0/utils/entity_extraction.py
    symbols: [extract_entities, extract_entities_batch, _EntityCandidate]
---
## 一句话职责

用同一个向量库的第二个集合保存「实体 → 关联记忆 id」的二分链接，在 add 时抽取并去重实体、在 search 时按实体相似度给相关记忆加权——这是 2.2.1 版本「图记忆」的真实实现。

## 机制是什么

**重要的版本事实：外部图存储已被删除。** `docs/changelog/sdk.mdx` 明确记录：

> External Graph Store Removed (OSS): `mem0/memory/graph_memory.py`, `memgraph_memory.py`, `kuzu_memory.py`, `apache_age_memory.py`, and `mem0/graphs/` (Neo4j / Memgraph / Kuzu / Apache AGE / Neptune drivers) deleted ... Graph memory now runs natively as built-in entity linking.

本仓 `mem0/` 包下确实没有 `graphs/` 目录，没有 `neo4j` 的 Python 实现；`LLM.md` 里的 `graph_store=GraphStoreConfig(provider="neo4j", ...)` 是过时文档。**写这篇必须以源码与 changelog 为准**。

**现在的「图」是实体集合 + `linked_memory_ids` 字段**：`entity_store` 属性惰性创建第二个向量库集合（集合名 = 主集合名 + `_entities`，s3_vectors 用 `-` 分隔），payload 形如：

```python
{"data": entity_text, "entity_type": ..., "linked_memory_ids": [memory_id, ...], **search_filters}
```

**实体抽取不靠 LLM，靠 spaCy**。`mem0/utils/entity_extraction.py`（772 行）的模块 docstring 说抽取三类实体：专有名词、引号内容、名词复合词；返回 `(entity_type, entity_text)`。`_EntityCandidate` 带 `confidence` 与 `priority`，`_resolve_candidates` 处理重叠区间。spaCy 不可用时 `extract_entities` 返回 `[]`——**实体链接是纯本地 NLP 增强，不消耗 LLM token**。

## 怎么实现的

**`_upsert_entity`（605–650 行）定义去重规则**：先归一化文本 `_normalize_entity_text`（`strip().lower()` + 空白折叠），用 `_existing_entities_by_text` 在实体集合里 `list(top_k=10000)` 做精确匹配；精确未命中才做语义搜索（`top_k=1`），且要求 `score >= 0.95` 才算同一实体。命中则把新 memory_id 追加进 `linked_memory_ids` 并 `update`；否则新建实体记录。

**Qdrant 有专门优化**（569–576 行）：实体集合复用主向量库的 `client`，注释说明「avoid RocksDB lock contention when using embedded mode」——**同一进程两个集合共享嵌入客户端**。

**删除/更新时的清理是非致命的**：`_remove_memory_from_entity_store`（652–705 行）docstring 明确：

> No-op if the entity store has never been initialized in this process. Errors on individual entities are swallowed at debug level; outer failures are swallowed at warning level so the primary delete/update path is never broken by entity cleanup.

若某实体只剩这一条链接则删除实体记录；否则**重新 embed 实体文本再 update**——因为多数向量库的 update 要求同时给向量。

**`_compute_entity_boosts`（1747–1827 行）把实体用于搜索**：查询抽出的实体最多 8 个，去重后批量 embed，4 线程池并行 `entity_store.search(top_k=500)`；相似度 `>= 0.5` 的实体，其链接记忆按 `similarity * 0.5 * memory_count_weight` 加分，**同一记忆取多个实体的最大 boost**（`max`），不是累加。

**add 的 Phase 7 是批处理版本**：7a 全局去重 → 7b 批量 embed → 7c `search_batch` → 7d 分离 insert/update → 7e 批量 insert。与单条 `_upsert_entity` 逻辑一致但省掉大量往返。

## 关键取舍

**源码事实：** `mem0/memory/main.py` 558–580 行 `entity_store` property 惰性创建集合，`_entity_collection_name`（422–424 行）用 `_entities` 后缀；583–584 行 `_normalize_entity_text` 做 lower + 空白折叠；621 行 `semantic_match = existing[0] if existing and existing[0].score >= 0.95 else None`；652–705 行 `_remove_memory_from_entity_store` 的 docstring 说明非致命清理；1747–1827 行 `_compute_entity_boosts` 用 8 实体上限、4 线程、`similarity < 0.5` 过滤、`ENTITY_BOOST_WEIGHT = 0.5` 与链接数惩罚。`mem0/utils/entity_extraction.py`（772 行）751/761 行是 `extract_entities` / `extract_entities_batch`，模块 docstring 说明 spaCy 不可用时返回 `[]`。`docs/changelog/sdk.mdx` 第 398 行记录外部图存储删除。

**架构推论：** 「实体存进同一个向量库」避免引入 Neo4j 等外部依赖，**代价是没有真正的多跳图遍历**。

**架构推论：** 「精确匹配优先、0.95 语义兜底」让同义实体合并可控，**阈值偏高是为了避免误合并**。

**架构推论：** 「实体清理非致命」保证主写路径不被增强功能拖垮——**增强层失败要降级，不能阻断核心操作**。

**架构推论：** 「链接数惩罚」抑制热门实体的泛化加权——**图信号也要防止噪声放大**。

**而有一处主核明显更强：** 主核 `engine/db/src/modalities/graph/` 有真正的邻接链、`graph_walk.c` 的多步遍历、属性 schema 与下推；mem0 只能算「实体倒排索引」，**没有边类型、没有路径查询、没有图事务**——两者名字都叫 graph，能力不在一个层级。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `entity_store` | 惰性实体集合（559 行） |
| `mem0/memory/main.py` | `_upsert_entity` | 精确+语义去重（605 行） |
| `mem0/utils/entity_extraction.py` | `extract_entities` | spaCy 本地抽取（751 行） |
| `docs/changelog/sdk.mdx` | 外部图存储删除记录 | 398 行 |

## 参考

- [Mem0 Changelog：Graph Store 移除](https://github.com/mem0ai/mem0/blob/main/docs/changelog/sdk.mdx)
- [spaCy 文档](https://spacy.io/usage/linguistic-features)
- [Neo4j Cypher 文档](https://neo4j.com/docs/cypher-manual/current/)

## 与主核 / AI 的关系

实体链接与主核的图模态在「关系怎么存、怎么查」这一问题上形成鲜明的能力梯度。

**其一，倒排 vs 真图。** `linked_memory_ids` 是实体→记忆的倒排，对应主核 `graph_edge.c` 的邻接链；**倒排只能一跳，邻接链能多跳遍历**。

**其二，实体去重。** 归一化精确匹配 + 0.95 语义阈值对应主核 catalog 的唯一约束——**关系节点标识要稳定**。

**其三，增强层降级。** 实体清理失败不阻断主路径，对应主核模态插件隔离——**增强失败不能拖垮核心**。

**其四，热门节点惩罚。** `memory_count_weight` 对应主核图遍历的度数控制——**防止超级节点污染结果**。

**其五，图事务差距。** 主核图模态在 WAL 与 MVCC 框架内；mem0 的实体写入与记忆写入无事务边界——**关系与实体的一致性没有保障**。

**而有一处主核明显更强：** 主核 `graph_walk.c` 支持沿边多步走、`graph_prop.c` 有属性编解码、`graph_am_push.c` 有谓词下推；mem0 的「图记忆」只有二分链接，**没有边类型、没有路径查询、没有图级事务**——同名不同物。

对 agent 工程的五条启示。其一，**文档过时要用源码校正**：`LLM.md` 的 Neo4j 配置已失效。其二，**实体抽取可本地化**：spaCy 不耗 LLM token。其三，**实体去重阈值偏高**：避免误合并。其四，**增强层失败要降级**。其五，**图信号要防热门节点放大**：agent 的记忆关联要区分强关联与泛化关联。
