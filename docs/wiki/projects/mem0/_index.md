---
project: mem0
page_type: overview
display_name: Mem0
repo: https://github.com/mem0ai/mem0
license: Apache-2.0
language: Python
stars: 69585
stars_as_of: 2026-11-29
refs:
  - path: mem0/memory/main.py
    symbols: [Memory, AsyncMemory, _add_to_vector_store, _search_vector_store]
  - path: mem0/vector_stores/base.py
    symbols: [VectorStoreBase, keyword_search]
  - path: mem0/utils/scoring.py
    symbols: [score_and_rank, normalize_bm25]
  - path: mem0/memory/storage.py
    symbols: [SQLiteManager, get_history]
---
## 一句话职责

Mem0 是 agent 长期记忆层：把对话压成可检索的事实，提供跨会话的个性化记忆存取，OSS SDK 用「LLM 抽取 + 向量库 + SQLite 审计」三件套实现。

## 机制是什么

**盘点范围**：`mem0/` 包下 148 个 py 文件、约 3.27 万行，锚点 `mem0@7fabe9f74`（mem0ai 2.2.1）。`mem0/memory/main.py` 3917 行是绝对主文件，`client/` 2314+945 行，`vector_stores/` 约 1.3 万行/26 家后端，`configs/prompts.py` 1063 行。

**Mem0 的价值在于「把记忆操作拆成四个可替换部件」**：`Memory` 门面 + LLM 事实抽取 + 向量库适配器 + SQLite 审计历史。四大依赖都在 `__init__` 里由工厂按配置字符串动态装配。

**三个独有机制面：**

其一，**add 的 V3 八阶段批处理管线**（`_add_to_vector_store`，918–1220 行）：UUID 短 id 映射防幻觉、md5 双重去重、批量 embed/insert/history/entity，且「只有确认落库的记录才回报成功」。

其二，**search 的多信号加性排序**：over-fetch `max(limit*4,60)` 候选池，把语义相似度、长度自适应 sigmoid 归一化的 BM25、带链接数惩罚的实体 boost 用 `score_and_rank` 融合，`explain=True` 给出完整分数分解。

其三，**图记忆已内建化为 entity_store**：`docs/changelog/sdk.mdx` 明确记录 Neo4j 等外部图存储已从 OSS 删除；如今实体存于同一向量库的 `_entities` 集合，用 `linked_memory_ids` 维持二分链接。`LLM.md` 里的 `graph_store=GraphStoreConfig` 已过时。

## 怎么实现的

按 **6 个机制域、11 篇机制页**组织：**A 记忆主类与 CRUD（2 篇）、B 事实抽取与去重（2 篇）、C 检索与排序（2 篇）、D 存储抽象与实体（2 篇）、E 审计与工程护栏（2 篇）、F v2 新增（1 篇）**。

**A 组讲「门面与边界」。** `Memory` / `AsyncMemory` 是两套镜像实现，都继承只有五个方法的 `MemoryBase`；`_build_filters_and_metadata` 把 `user_id/agent_id/run_id` 从自由 metadata 中剥离、统一校验，作为租户边界贯穿向量库与 SQLite 会话分区。

**B 组讲「写路径」。** 事实抽取用 `ADDITIVE_EXTRACTION_PROMPT` 的纯 ADD 协议，用户消息与助手消息都是来源；`generate_additive_extraction_prompt` 拼七段上下文；解析有去代码块/JSON 重试/截取三层兜底，但 LLM 调用失败抛 `LLMError`。落库管线用 md5 去重 + 批量写入 + 三层降级。

**C 组讲「读路径」。** 语义检索、BM25、实体 boost 三路信号在 `score_and_rank` 按动态分母融合；阈值在融合前先 gate 语义分；可选 reranker 失败降级；十一种元数据过滤算子被规范化成后端格式。

**D 组讲「可插拔与实体」。** `VectorStoreBase` 用 11 个抽象方法 + 2 个默认方法定义适配器契约，score 语义写进 docstring；五个工厂按 provider 字符串动态 import。实体链接用 spaCy 本地抽取、精确匹配 + 0.95 语义阈值去重、8 实体上限与 4 线程并行加权。

**E 组讲「审计与护栏」。** SQLite 的 `history` 表记录 ADD/UPDATE/DELETE 事件链，`messages` 只留每 scope 最近 10 条；提示与遥测按配额采样，敏感字段三层脱敏，慢查询阈值 2 秒。

**F 组讲「v2 新增的写路径细化」。** [`f01-v3-batch-pipeline.md`](f01-v3-batch-pipeline.md) 把 `_add_to_vector_store` 的 Phase 0–8 九个阶段、Phase 7 内部 7a–7e 五个子步、以及三条失败出口对 `messages` 窗口的相反影响逐段拆开——这一层颗粒度比 B 组的「落库管线」更细，因为失败路径的差异只有逐阶段读才能发现。

## 关键取舍

**Mem0 最重要的取舍是「纯 ADD + 下游确定性去重」。** LLM 只做语义抽取，md5 哈希与稀疏向量负责去重，**把不可靠的决策从模型移到代码**。

**第二个取舍是「增强能力可选降级」。** BM25 依向量库能力而定、reranker 失败保留原结果、实体清理不阻断主写路径——**核心路径优先，增强层可失败**。

**第三个取舍是「事件溯源而非覆盖更新」。** 向量库存当前事实，SQLite 存全部历史事件，**用分离换审计完整性**。

**第四个取舍是「零外部图数据库」。** 删除 Neo4j 等驱动后图记忆退化为实体倒排，**降低运维成本但失去多跳遍历**。

**而有一处主核明显更强：跨存储原子性。** 主核 WAL + recovery 保证数据页与日志原子提交；mem0 的向量写入、SQLite 历史、entity_store 是三次独立操作，**中间失败会留下不一致窗口**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `Memory` / `AsyncMemory` | 同步/异步门面 |
| `mem0/memory/main.py` | `_add_to_vector_store` | 八阶段写管线 |
| `mem0/memory/main.py` | `_search_vector_store` | 九步融合检索 |
| `mem0/utils/scoring.py` | `score_and_rank` | 多信号打分 |
| `mem0/vector_stores/base.py` | `VectorStoreBase` | 适配器契约 |
| `mem0/memory/storage.py` | `SQLiteManager` | 双表审计历史 |

## 参考

- [Mem0 源码仓库](https://github.com/mem0ai/mem0)
- [Mem0 文档](https://docs.mem0.ai/)
- [Mem0 Changelog](https://github.com/mem0ai/mem0/blob/main/docs/changelog/sdk.mdx)
- [PostgreSQL 文档](https://www.postgresql.org/docs/current/)

## 与主核 / AI 的关系

Mem0 的十个机制与主核（多模态数据库内核）在五个核心问题上同构，但成熟度差距明显。

**其一，统一入口与可插拔实现。** `MemoryBase` 的五方法与主核 `include/db.h` 一样是稳定门面；`VectorStoreFactory` 对应 SPI 注册表，但主核注册表可查询、有分层门禁。

**其二，语义相似度与索引访问方法。** `VectorStoreBase.search` 的「越大越相似」契约对应主核 `index_am.h` 的统一比较器——**适配器一致性是融合检索的前提**。

**其三，事件溯源与 WAL。** `history` 表对应 WAL 的顺序日志；但主核有 recovery 三阶段，mem0 的向量/历史/实体三写没有事务边界。

**其四，多信号排序与查询规划。** `score_and_rank` 的 over-fetch + 动态分母对应主核优化器多路径候选与代价估算；`score_details` 对应 `EXPLAIN ANALYZE`，但看不到召回耗时。

**其五，实体倒排与图模态。** `linked_memory_ids` 只是一跳倒排，主核 `graph_walk.c` 支持多跳遍历与属性 schema——同名「graph」能力不在一个层级。

**而有一处主核明显更强：「状态、来源、执行路径要能查询」。** 主核有 `pg_index.indisvalid`、`pg_settings.source`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`；mem0 没有等价系统视图——**agent 记忆系统要从「能用」走向「可诊断」**。

对 AI 工程的五条启示。其一，**门面契约小、装配集中**。其二，**身份边界贯穿所有存储**。其三，**让模型做语义、让代码做确定性决策**。其四，**增强能力可失败、核心路径要可靠**。其五，**跨存储写入要有事务或补偿**——否则 agent 的记忆会出现「记住了却没审计」的隐性不一致。
