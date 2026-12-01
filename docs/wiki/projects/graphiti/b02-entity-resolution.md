---
project: graphiti
feature: entity-resolution
title: 实体去重与解析
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/utils/maintenance/dedup_helpers.py
    symbols: [DedupCandidateIndexes, DedupResolutionState, _minhash_signature, _lsh_bands, _jaccard_similarity, _name_entropy, _resolve_with_similarity, _resolve_with_identity_properties, _build_candidate_indexes, _promote_resolved_node]
  - path: graphiti_core/utils/maintenance/node_operations.py
    symbols: [resolve_extracted_nodes, resolve_nodes_with_candidates, _resolve_with_llm, _collect_candidate_nodes, _semantic_candidate_search]
  - path: graphiti_core/prompts/dedupe_nodes.py
    symbols: [nodes, NodeDuplicate, NodeResolutions]
---
## 一句话职责

把新抽取的实体/边对齐到图里已有对象：先用 identity 属性、名称、MinHash/LSH 等确定性规则解析，只有不确定时才交给 LLM 仲裁，并输出 `uuid_map` 让边指向规范节点。

## 机制是什么

**Graphiti 把实体解析做成一条「越贵越靠后」的漏斗。** `resolve_nodes_with_candidates` 的 docstring 简洁概括：「Resolve nodes against given candidates: identity rule, similarity rule, then LLM。」每个抽取节点先拿到自己的候选列表，再依次尝试：identity 属性精确匹配 → `_resolve_with_similarity` → 仍未解析的进入 `_resolve_with_llm` 批量仲裁。

**候选来源本身是三路合并。** `_collect_candidate_nodes` 并行收集 `_collect_identity_property_candidate_nodes`、`_collect_exact_name_candidate_nodes` 与 `_semantic_candidate_search`，再按节点 zip 合并。这样后面既不会因为「名字一样」漏掉同名不同实体，也不会因为「语义相似」漏掉改名实体。

**确定性规则有两层。** `_resolve_with_identity_properties` 用 `_identity_key_for_node` 计算（类型, 属性值）键，精确相等才算匹配，且按 `(created_at, uuid)` 排序取最早的候选。 `_resolve_with_similarity`（`dedup_helpers.py`，400 行）先做规范化名称精确匹配（`_normalize_string_exact`：小写 + 折叠空白），唯一命中直接解析；多个命中则升级 LLM；再做熵门槛 `_has_high_entropy`（名字短于 6 且 token 少于 2，或字符熵低于 1.5 就跳过模糊匹配）；最后才用 MinHash/LSH 找候选并算 Jaccard，`_FUZZY_JACCARD_THRESHOLD = 0.9`。

**MinHash/LSH 索引结构是 `DedupCandidateIndexes`**（docstring「Precomputed lookup structures that drive entity deduplication heuristics」）：`existing_nodes`、`nodes_by_uuid`、`normalized_existing`（精确名→节点表）、`shingles_by_candidate`、`lsh_buckets`。`_minhash_signature` 用 32 个 blake2b 置换种子对 3-gram shingle 取最小哈希，`_lsh_bands` 按 4 个一组切 band；`_build_candidate_indexes` 把 `(band_index, band)` 映射到候选 UUID 列表。

**LLM 兜底是「防御性」的。** `_resolve_with_llm` 的 docstring 明说「The guardrails below defensively ignore malformed or duplicate LLM responses so the ingestion workflow remains deterministic even when the model misbehaves」。它把未解析节点重新编号 0..n，用 `NodeResolutions` 解析响应，检查 `missing_ids` / `extra_ids`，对越界 `relative_id`、重复 id、越界 `duplicate_candidate_id` 都 warning 后跳过或视为无重复。

## 怎么实现的

**`resolve_nodes_with_candidates` 的主循环**：维护一个 `DedupResolutionState(resolved_nodes, uuid_map, unresolved_indices, duplicate_pairs)`；对每个 `(node, candidates)` 建局部 `DedupCandidateIndexes`，先跑 identity 规则，命中就 `_commit_resolution` 并 continue；否则跑 `_resolve_with_similarity`，命中同样提交；都不中就把索引塞进 `state.unresolved_indices`。未解析集合非空时，合并所有候选（去重后）一次性交给 `_resolve_with_llm`，避免逐节点调模型。

**`_promote_resolved_node` 决定合并后的节点形态**：把抽取节点的标签提升进候选节点（`resolve_extracted_nodes` 的注释说 trace 记录的是「before the resolution, which promotes labels of candidates in memory」），`_merge_non_empty_attributes` 合并非空属性——**同名实体第二次出现只补属性，不重建节点**。

**uuid_map 的传播是解析阶段的产出契约**：`state.uuid_map[extracted_node.uuid] = resolved_node.uuid`；边阶段用 `_build_directed_uuid_map`（`bulk_utils.py`）把有向别名链压成规范 UUID，再用 `resolve_edge_pointers` 改写边的 `source_node_uuid` / `target_node_uuid`——解析节点若改了 UUID，边必须跟着改，否则会形成悬空边。

**候选搜索在 Neptune 上有下推接口**：`_collect_candidate_nodes` 内部通过 `graphiti_core.search.search_utils.get_relevant_nodes` 用向量 + 全文混合找候选；`_semantic_candidate_search` 复用 name embedding（`reuse_name_embeddings=True` 时已嵌入的节点不再调 embedder）。若底层 provider 不支持某操作会抛 `NotImplementedError`，代码用 `except NotImplementedError: return []` 降级。

**提示词侧同样强调「不确定就别合并」。** `dedupe_nodes.nodes` 的 system prompt 是「NEVER fabricate entity names or mark distinct entities as duplicates」，user prompt 要求「Your response MUST include EXACTLY N resolutions with IDs 0..N-1. Do not skip or add IDs」，并给出 NYC vs New York Knicks、Java 编程语言 vs Java 岛这类同名不同物的反例。

## 关键取舍

**源码事实：** `graphiti_core/utils/maintenance/dedup_helpers.py`（400 行）常量 `_NAME_ENTROPY_THRESHOLD = 1.5`、`_MIN_NAME_LENGTH = 6`、`_FUZZY_JACCARD_THRESHOLD = 0.9`、`_MINHASH_PERMUTATIONS = 32`、`_MINHASH_BAND_SIZE = 4`；`_resolve_with_similarity` 的 docstring「Exact normalized-name matching runs first for all names regardless of length or entropy. The entropy gate only guards the fuzzy (MinHash/LSH) path」。`graphiti_core/utils/maintenance/node_operations.py`（1373 行）`_resolve_with_llm` 对越界 id 记录「Skipping invalid LLM dedupe id %d (valid range: 0-%d...)」；`resolve_nodes_with_candidates` 的 docstring「identity rule, similarity rule, then LLM」。`graphiti_core/prompts/dedupe_nodes.py`（249 行）的 `nodes` prompt 要求「EXACTLY N resolutions」并给出 Java 岛 vs 编程语言的反例。

**架构推论：** 「确定性优先」把绝大多数重复消解压在 O(1)/O(bucket) 的哈希查找上，LLM 只在不确定带调用，成本可控。

**架构推论：** 「熵门槛只保护模糊路径」避免短名（如「AI」）因 shingle 太少产生虚假高相似，同时不阻止精确名匹配。

**架构推论：** 「LLM 输出当不可信输入」是生产 agent 的必备防线：模型可能漏 id、重复 id、返回越界 candidate_id，代码必须能兜住。

**架构推论：** 「uuid_map + 并查集改写边」把节点合并的影响收敛到一份映射，避免边悬空——这是图数据库实体解析的经典坑。

**而有一处主核明显更强：唯一性约束由引擎保证。** PG 的 `UNIQUE` 索引与 `INSERT ... ON CONFLICT` 在写入时原子去重，Graphiti 的解析是「先查候选再决定」的读—判—写序列，中间没有锁，两个并发单元可能解析出不同 UUID 后由 `compress_uuid_map` 事后补救。

对 agent 工程最直接的价值有五条。其一，**实体解析要分确定性层与模型层**。其二，**名称模糊匹配要有熵/长度门槛**。其三，**模型返回的下标必须做越界与重复校验**。其四，**节点合并要输出 uuid_map 并传播到所有引用**。其五，**不确定时宁可新建节点，也不要错误合并**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `DedupCandidateIndexes` | 四套候选索引 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `DedupResolutionState` | 解析状态 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_minhash_signature` / `_lsh_bands` | 模糊匹配索引 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_jaccard_similarity` / `_name_entropy` | 相似度与门槛 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_resolve_with_similarity` | 确定性解析 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_resolve_with_identity_properties` | 属性精确解析 |
| `graphiti_core/utils/maintenance/dedup_helpers.py` | `_build_candidate_indexes` / `_promote_resolved_node` | 建索引与合并节点 |
| `graphiti_core/utils/maintenance/node_operations.py` | `resolve_extracted_nodes` / `resolve_nodes_with_candidates` | 解析总入口 |
| `graphiti_core/utils/maintenance/node_operations.py` | `_resolve_with_llm` | LLM 仲裁与防御校验 |
| `graphiti_core/utils/maintenance/node_operations.py` | `_collect_candidate_nodes` / `_semantic_candidate_search` | 候选收集 |
| `graphiti_core/prompts/dedupe_nodes.py` | `nodes` / `NodeDuplicate` / `NodeResolutions` | 仲裁提示词与响应模型 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/utils/maintenance/dedup_helpers.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/maintenance/dedup_helpers.py)
- [Graphiti 源码：graphiti_core/utils/maintenance/node_operations.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/maintenance/node_operations.py)
- [MinHash / LSH 介绍（Stanford CS246）](http://cs246.stanford.edu/)

## 与主核 / AI 的关系

Graphiti 的实体解析漏斗与主核的「索引查候选 + 约束定唯一」在目标上一致：把多条表示收敛成一个规范对象。差别在于主核把唯一性做成引擎约束，Graphiti 做成应用层读—判—写。

**`_build_candidate_indexes` 的 normalized_existing / lsh_buckets 对应主核的 B-tree 与_HASH 索引。** 都是「按某种键快速找候选」；PG 的 `pg_index.indisvalid` / `EXPLAIN ANALYZE` 能确认索引是否被用，Graphiti 的索引是每轮内存重建，没有执行计划可观测。

**`_resolve_with_identity_properties` 对应 PG 的 `UNIQUE` 约束 + `ON CONFLICT`。** 都按业务键精确匹配；PG 在写入时原子冲突处理，Graphiti 是查到候选后在 Python 里决定，两个并发单元之间没有锁。

**`_resolve_with_llm` 对应主核的「人工裁决 / 外部 ETL 清洗」。** 都是确定性规则失效后的兜底，但主核的兜底有事务包裹，Graphiti 的兜底靠防御性代码把模型错误挡在门外。

**`uuid_map` + 并查集改写边对应主核的外键级联更新。** PG 的 `ON UPDATE CASCADE` 由引擎原子完成，Graphiti 需要 `resolve_edge_pointers` 显式改写每条边——**少了一条就产生悬空边**。

**`_name_entropy` 在主核里没有对应物。** 它是对「短名字模糊匹配不可靠」的领域洞察，类比主核的 `fillfactor` / 统计目标这类调优参数：都是经验阈值，但主核的统计信息有 `pg_stats` 可查，Graphiti 的阈值是模块常量。

**有一处主核明显更强：并发下的唯一性。** PG 的 unique index 在插入时就能保证只有一个赢家；Graphiti 靠 `compress_uuid_map` 事后压缩别名链，属于补偿而非预防——这在多进程并发摄入时尤其脆弱。

对 agent 工程最直接的价值有五条。其一，**实体解析要分级，便宜规则先跑**。其二，**模糊匹配前先做名称熵门槛**。其三，**模型输出的下标要严格校验**。其四，**节点合并要输出并传播 uuid_map**。其五，**不确定时保留两条记录，胜过错误合并**。
