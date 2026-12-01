---
project: mem0
feature: add-dedup
title: add 的去重与批量落库
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [_add_to_vector_store, lemmatize_for_bm25, batch_add_history, extract_entities_batch]
  - path: mem0/memory/utils.py
    symbols: [process_telemetry_filters]
---
## 一句话职责

把 LLM 抽出的候选事实经过「批次内 + 历史 md5 双重去重」后批量写入向量库，并保证只有真正落库的记录才进入历史、实体链接与返回值。

## 机制是什么

**`_add_to_vector_store` 的 Phase 0–8 是一条显式编号的批处理管线**（918–1220 行）。源码里每个阶段都有 `# Phase N:` 注释，这是理解整条 add 路径的骨架：

- **Phase 0** 上下文收集（session scope + 最近消息）；
- **Phase 1** 向量检索已有记忆（`top_k=10`）；
- **Phase 2** LLM 单次抽取；
- **Phase 3** 批量 embed（`embed_batch`，失败则逐条 embed）；
- **Phase 4** CPU 处理 + 哈希去重；
- **Phase 5**（与 4 合并注释）生成记录；
- **Phase 6** 批量持久化；
- **Phase 7** 批量实体链接；
- **Phase 8** 保存消息并返回。

**两个反幻觉/一致性设计值得单独说。**

其一，**UUID 映射**（935–940 行）：

```python
uuid_mapping = {}
for idx, mem in enumerate(existing_results):
    uuid_mapping[str(idx)] = mem.id
    existing_memories.append({"id": str(idx), "text": mem.payload.get("data", "")})
```

把真实 UUID 映射成 `"0"`, `"1"`... 再喂给 LLM，**避免模型幻觉出不存在的 id**——提示词里 `linked_memory_ids` 只能用这些短 id。

其二，**只回报已确认落库的记录**（1052–1056 行注释）：

> Only records confirmed to be stored make it into history, entity links, and the returned results — a record the store rejected must never be reported back as a successful ADD.

批量 `insert` 失败时降级为逐条插入，逐条也失败的被丢弃；**全失败则抛 `VectorStoreError`**。

## 怎么实现的

**去重键是 `md5(text)`**（1022 行）：`mem_hash = hashlib.md5(text.encode()).hexdigest()`，与已检索到的记忆 payload 中的 `hash` 以及本批次 `seen_hashes` 比对。命中就 `logger.debug("Skipping duplicate memory (hash match)")` 并跳过——**纯字符串级去重，不做语义去重**（语义去重交给提示词里的「Existing Memories」段）。

**payload 在 Phase 4 统一构造**（1031–1041 行）：`data`（事实文本）、`text_lemmatized`（`lemmatize_for_bm25(text)`，供 BM25 用）、`hash`、`created_at`（UTC ISO）、`updated_at`（等于 created_at）、可选 `attributed_to`。**BM25 所需的词形归一化在写入时就计算好**，搜索时只对查询做归一化。

**写路径的容错分三层**：`embed_batch` 失败→逐条 embed；批量 `insert` 失败→逐条 insert；`batch_add_history` 失败→逐条 `add_history`。**每层都保留「能写多少写多少」的能力**。

**Phase 7 的实体批处理有 5 个子步骤（7a–7e）**：全局去重（归一化 key → 关联 memory_ids 集合）、单次批量 embed、`search_batch` 批量查已有实体、分离 insert/update、单次批量 insert。注释解释 7b 的 padding/truncation：

> embed_batch returned %d vectors for %d entity texts — padding/truncating to avoid dropping entity links

**embedding 数量不匹配时用 `None` 补齐再过滤**，宁可跳过坏实体也不丢整个批次。

**`infer=False` 走短路**（882–916 行）：逐条消息直接 `_create_memory`，跳过 LLM，适合「用户明确要求逐字保存」的场景。

## 关键取舍

**源码事实：** `mem0/memory/main.py` 918–1220 行是带 `# Phase 0` 到 `# Phase 8` 注释的 V3 管线；936–940 行用 `uuid_mapping[str(idx)] = mem.id` 做 UUID→短 id 映射；1022–1026 行用 `hashlib.md5(text.encode()).hexdigest()` 对 `existing_hashes` 与 `seen_hashes` 双重去重；1052–1056 行注释「Only records confirmed to be stored make it into history, entity links, and the returned results」；1072–1076 行全失败时 `raise VectorStoreError`；1133–1141 行对 `embed_batch` 返回数量不匹配做 padding/truncation。`mem0/memory/utils.py` 的 `process_telemetry_filters`（235 行）在 1214 行被调用以脱敏上报。

**架构推论：** 「批次内 + 历史双重去重」把重复事实挡在写之前，**比写后清理便宜得多**。

**架构推论：** 「UUID 短 id 映射」把 LLM 的 id 幻觉约束在可映射范围——**给模型的标识空间要可控**。

**架构推论：** 「只回报已落库记录」让返回值成为可靠真相——**API 不能把尝试当成功**。

**架构推论：** 「三层降级」提升可用性，但静默跳过坏记录需要配套日志——源码用 debug/error 分级处理。

**而有一处主核明显更强：** 主核的 WAL 有 `wal_group.c` 的 group commit 与 `recovery.c` 的分析/重放/回滚，跨存储原子性强；mem0 的向量库写入、SQLite 历史、entity_store 是三次独立操作，**中间失败会留下不完整状态**——无事务边界是明显差距。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `_add_to_vector_store` | V3 八阶段批处理管线（881 行） |
| `mem0/memory/main.py` | `lemmatize_for_bm25` | 写入期词形归一化 |
| `mem0/memory/storage.py` | `batch_add_history` | 批量审计写入（193 行） |
| `mem0/utils/entity_extraction.py` | `extract_entities_batch` | 批量实体抽取（761 行） |

## 参考

- [Mem0 源码：mem0/memory/main.py](https://github.com/mem0ai/mem0/blob/main/mem0/memory/main.py)
- [Mem0 Changelog](https://github.com/mem0ai/mem0/blob/main/docs/changelog/sdk.mdx)
- [SQLite 事务文档](https://www.sqlite.org/lang_transaction.html)

## 与主核 / AI 的关系

add 的批处理管线与主核的写路径在「多步写入怎么保证一致性」这一问题上形成对照。

**其一，批量化降低往返。** Phase 3/6/7 的 batch embed/insert/entity 对应主核 `COPY` 的批量装载——**减少往返是吞吐优化的第一步**。

**其二，降级路径。** 批量失败逐条重试对应主核 WAL group commit 失败后的单条提交——**批处理不能牺牲成功率**。

**其三，返回值真相。** 「只回报已落库记录」对应主核事务的原子可见性——**API 不能把尝试当成功**。

**其四，哈希去重。** md5 文本哈希对应主核 B+tree 的唯一键约束——**重复要在写入前挡住**。

**其五，跨存储原子性差距。** 主核有 WAL + recovery，向量/历史/实体三写中任一失败可回滚；mem0 三步独立，无补偿——**这是 agent 记忆系统最该补的一致性缺口**。

**而有一处主核明显更强：** 主核 `VACUUM FULL` 与 `freelist.c` 管理空间回收；mem0 的实体删除只从 payload 移除 id，**没有统一的垃圾收集机制**，长期运行会积累孤儿实体。

对 agent 工程的五条启示。其一，**写路径编号分阶段**：便于排障与优化。其二，**去重前置**：写入前挡住重复。其三，**只报成功**：返回值要可信。其四，**降级要分级**：批处理失败不该全盘失败。其五，**跨存储写入要有补偿或事务**：否则 agent 记忆会出现「记住了但没审计」的状态。
