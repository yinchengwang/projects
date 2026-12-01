---
project: graphiti
feature: community
title: 社区检测与增量汇总
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/utils/maintenance/community_operations.py
    symbols: [get_community_clusters, label_propagation, build_community, build_communities, update_community, determine_entity_community, summarize_pair, Neighbor]
  - path: graphiti_core/nodes.py
    symbols: [CommunityNode]
  - path: graphiti_core/edges.py
    symbols: [CommunityEdge]
---
## 一句话职责

从实体图里检测社区（标签传播算法）、用归约式 LLM 摘要生成社区描述，并在新实体到来时增量更新所属社区，而不重算全图。

## 机制是什么

**Graphiti 的社区检测是一个纯 Python 实现 + LLM 摘要的两段式流水线。**

**第一段是加权的标签传播。** `get_community_clusters`（`community_operations.py`，426 行）先按 group_id 取全部 `EntityNode`，对每个节点跑一条 Cypher `MATCH (n:Entity {group_id, uuid})-[e:RELATES_TO]-(m:Entity {group_id})` 并 `WITH count(e) AS count, m.uuid AS uuid`，把邻居与边数装进 `Neighbor(node_uuid, edge_count)`，构成 `projection: dict[str, list[Neighbor]]`——**边数就是传播权重**。随后调用 `label_propagation(projection)`。

**`label_propagation` 的四条规则写在注释里**：① 每个节点初始自成社区；② 每个节点取邻居中多数所属的社区；③ 平局时取最大的社区；④ 直到没有社区变化。代码用 `community_candidates[community_map[neighbor.node_uuid]] += neighbor.edge_count` 累加边数，`community_lst.sort(reverse=True)` 后取最高；若候选数 ≤ 1 就 `max(community_candidate, curr_community)` 保留当前标签——**避免单个弱邻居把节点拉走**。

**第二段是归约式总结。** `build_community` 取社区内每个实体的 summary，用 while length>1 循环两两配对：`summarize_pair` 把两个摘要交给 LLM（`response_model=Summary`，再 `truncate_at_sentence(..., MAX_SUMMARY_CHARS)`），奇数时把落单的摘要原样保留到下一轮；最后调 `generate_summary_description` 给最终摘要起一句话名字，构造 `CommunityNode(name=name, group_id=..., labels=['Community'], summary=summary)` 与 `build_community_edges(cluster, node, now)`。这是**树形归约而非一次性把所有摘要塞进 prompt**，能处理大社区。

**增量更新走 `update_community`**：先用 `determine_entity_community` 查实体是否已在社区（`(c:Community)-[:HAS_MEMBER]->(n:Entity)`）；若没有，就查它周围实体所属社区，按出现次数投票选最多数（`community_map[uuid] += 1`，取 max count）；找到后把 `entity.summary` 与 `community.summary` 再跑一次 `summarize_pair`，更新 name/summary，重新生成 name embedding 并保存。若实体是「新加入社区」，还补一条 `build_community_edges([entity], community, utc_now())[0]`。

## 怎么实现的

**`get_community_clusters` 的 provider 下推**：先试 `driver.graph_operations_interface.get_community_clusters(driver, group_ids)`，捕获 `NotImplementedError` 回退本地 Cypher 实现。若 `group_ids is None`，先 `MATCH (n:Entity) WHERE n.group_id IS NOT NULL RETURN collect(DISTINCT n.group_id)` 自动发现所有分区。

**并发控制有明确注释**：`build_communities` 用 `semaphore_gather(*[build_community(...)], max_coroutines=max_coroutines or MAX_COMMUNITY_BUILD_CONCURRENCY)`，常量是 10；注释说明「We let semaphore_gather enforce the cap directly rather than wrapping each coroutine in a redundant asyncio.Semaphore」——**避免两层限流叠加**。

**`Graphiti.__init__` docstring 特别指出一个 carve-out**：当 `GraphDriver` 实现了 `graph_operations_interface.get_community_clusters` 时，这条路径在 driver 内部是串行的，不遵守 `max_coroutines`；社区构建中只有 LLM 摘要 fan-out 受限于该值。

**`remove_communities` 有三层回退**：`graph_operations_interface` → `driver.graph_ops` → 手写 Cypher `MATCH (c:Community) [WHERE c.group_id IN $group_ids] DETACH DELETE c`。

**`determine_entity_community` 的返回是 `(CommunityNode | None, bool)`**：bool 表示「是否新加入」；注释「If the node has no community, add it to the mode community of surrounding entities」。若周围实体也没有社区，返回 `(None, False)`，`update_community` 就什么也不做。

**`CommunityNode` / `CommunityEdge`**：`CommunityNode` 继承 `Node`，有 `name_embedding` 与 `summary`（「region summary of member nodes」）；`CommunityEdge` 是连接实体与社区的边，由 `build_community_edges` 构造。社区节点本身可被 `community_fulltext_search` / `community_similarity_search` 检索，也会出现在 `SearchResults.communities` 里。

## 关键取舍

**源码事实：** `graphiti_core/utils/maintenance/community_operations.py`（426 行）`label_propagation` 的注释逐条列出「Start with each node being assigned its own community」「take on the community of the plurality of its neighbors」「Ties are broken by going to the largest community」「Continue until no communities change」，并用 `neighbor.edge_count` 加权；`build_community` 用奇偶配对归约摘要，`MAX_COMMUNITY_BUILD_CONCURRENCY = 10`；`build_communities` 的注释「rather than wrapping each coroutine in a redundant asyncio.Semaphore」。`graphiti_core/nodes.py`（1223 行）`CommunityNode.summary` 的描述是「region summary of member nodes」。

**架构推论：** 「边数加权」让强连接主导社区归属，比简单多数更稳定；平局取最大社区避免社区碎片化。

**架构推论：** 「树形归约摘要」把 O(n) 个摘要压成 1 个，每次 LLM 调用只看两段文本，代价是语义在多层压缩中逐层损失。

**架构推论：** 「增量更新而非全量重建」让 `update_communities=True` 的摄入可用，但社区划分一旦变化（节点换社区）不会自动分裂旧社区。

**架构推论：** 「下推接口优先、Cypher 兜底」与 driver 抽象一致，但下推路径的并发语义可能不同（docstring 的 carve-out）。

**而有一处主核明显更强：图算法的规模与事务性。** PG 有递归 CTE、并行查询与 `pg_stat_activity` 可观察长查询；Graphiti 的标签传播是 Python 单机循环，每节点一条 Cypher，规模上去后会成为 N+1 查询瓶颈，且社区写入没有事务快照。

对 agent 工程最直接的价值有五条。其一，**社区检测可用轻量图算法在应用层实现**。其二，**边数加权比简单投票稳定**。其三，**大摘要要树形归约**。其四，**社区更新要增量**。其五，**两层限流要避免叠加**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/utils/maintenance/community_operations.py` | `Neighbor` | 带边数的邻居 |
| `graphiti_core/utils/maintenance/community_operations.py` | `get_community_clusters` | 构建图投影 |
| `graphiti_core/utils/maintenance/community_operations.py` | `label_propagation` | 标签传播聚类 |
| `graphiti_core/utils/maintenance/community_operations.py` | `build_community` | 单社区构建与归约摘要 |
| `graphiti_core/utils/maintenance/community_operations.py` | `build_communities` | 并发构建所有社区 |
| `graphiti_core/utils/maintenance/community_operations.py` | `update_community` | 增量更新 |
| `graphiti_core/utils/maintenance/community_operations.py` | `determine_entity_community` | 实体社区归属 |
| `graphiti_core/utils/maintenance/community_operations.py` | `summarize_pair` | 摘要归并 |
| `graphiti_core/nodes.py` | `CommunityNode` | 社区节点 |
| `graphiti_core/edges.py` | `CommunityEdge` | 社区成员边 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/utils/maintenance/community_operations.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/maintenance/community_operations.py)
- [Label Propagation 算法（Physica Review E）](https://arxiv.org/abs/0709.1083)
- [Zep: A Temporal Knowledge Graph Architecture for Agent Memory](https://arxiv.org/abs/2501.13956)

## 与主核 / AI 的关系

Graphiti 的社区检测把图算法放在应用层（Python 循环 + Cypher 查询），主核的 graph 模态把遍历与索引放在引擎内；两者都在回答「哪些节点属于同一簇」，但规模能力差距明显。

**`projection` 的每节点一条 Cypher 对应主核 graph 模态的邻接索引扫描。** 主核用邻接索引一次取一跳邻居，Graphiti 的 N+1 查询在小图可行、大图会成为瓶颈；PG 的 `EXPLAIN ANALYZE` 能显示扫描行数，Graphiti 没有查询代价视图。

**`label_propagation` 的迭代收敛对应主核的递归查询或图算法扩展。** PG 可用递归 CTE 表达多跳遍历并有 `work_mem` / `max_parallel_workers` 调优，Graphiti 的循环是单进程 Python，没有并行与内存 spill 机制。

**`build_community` 的归约摘要对应主核的聚合函数（`array_agg` / `string_agg`）。** 都是把多行压成一行；PG 的聚合在引擎内、可并行，Graphiti 的 LLM 归约每次调用都要付 token 成本与网络延迟。

**`update_community` 的增量更新对应主核的物化视图刷新。** PG 有 `REFRESH MATERIALIZED VIEW ... CONCURRENTLY` 且不阻塞读；Graphiti 的社区更新直接写节点，没有快照隔离，读者可能看到新旧摘要混杂。

**`CommunityNode.name_embedding` 对应主核的向量索引列。** 两者都给社区建可检索向量；PG 的 pgvector 有 HNSW 索引与 `vector_cosine_ops`，Graphiti 的社区向量由 `community_similarity_search` 走 Cypher 内联余弦。

**有一处主核明显更强：大规模图算法与并发刷新。** Graphiti 的社区构建在万节点级别就会遇到 N+1 与 O(n²) 摘要成本，主核的聚合与并行查询有明确的资源控制与可观测性。

对 agent 工程最直接的价值有五条。其一，**社区划分可用轻量算法在应用层实现**。其二，**边数加权的标签传播更稳定**。其三，**大摘要要树形归约**。其四，**社区信息要可增量更新**。其五，**社区本身也要可检索，才能作为 agent 上下文**。
