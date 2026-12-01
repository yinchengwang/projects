---
project: txtai
feature: graph-network
title: 语义图网络与关系推断
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/graph/base.py
    symbols: [Graph, inferedges, resolverelations, filter, addtopics, upsert]
  - path: src/python/txtai/graph/networkx.py
    symbols: [NetworkX, louvain]
---
## 一句话职责

`Graph` 把文档集合建成一张有节点、有边、有主题/类别属性的语义网络：既支持人工给定的 `relationships` 边，也用相似度搜索推断相似边，再用社区检测生成主题并打标签；`NetworkX` 后端提供 PageRank、中心度、最短路径与 Louvain 社区发现。

## 机制是什么

**基类的 docstring 定义了图的两种能力**：`Base class for Graph instances. This class builds graph networks. Supports topic modeling and relationship traversal.`——即「建图」与「主题建模 + 关系遍历」两条线。构造函数里有两个容易忽略的字段：`self.copyattributes = config.get("copyattributes", False)`，注释原文 `# Attributes to copy - skips text/object/relationship fields - set to True to copy all`；以及 `self.relationships = columns.get("relationships", "relationships")` 与 `self.relations = {}`，注释 `# Relationships are manually-provided edges`。这说明图节点默认只带 `id` 与 `data` 两个属性，其他文档字段要显式开启才复制。

**图上有两种边，来源完全不同**。第一种是人工边：`insert()` 遍历文档时若 `document` 是 dict 就 `relations = document.get(self.relationships)`，然后 `self.addrelations(index, relations)` 暂存进 `self.relations[node]`；`resolverelations(ids)` 再统一通过 `ids()` 把外部 id 解析成内部 indexid，对每条关系 `targets = iids.get(str(relation.pop("id")))`，每个 target 生成 `(node, target, relation)` 三元组，并 `relation["weight"] = relation.get("weight", 1.0)` 补默认权重；最后 `self.addedges(edges)` 且 `self.relations = {}` 清空暂存。第二种是推断边：`inferedges(nodes, search, attributes)` 用搜索函数给每个节点找相似邻居，把相似度当边权。

**`inferedges()` 有一个关键的「近似网络」开关**：`approximate = self.config.get("approximate", True)`，循环里 `if not approximate or not self.hasedge(node): batch.append((node, data))`——注释写明 `# Skip nodes with existing edges when building an approximate network`。也就是说默认近似模式下，已有边的节点会被跳过，避免重复计算；但这也意味着图的连通性依赖处理顺序。批处理大小 `batchsize` 默认 256，`limit` 默认 15，`minscore` 默认 0.1，都来自 `self.config.get(...)`。

**`addbatch()` 把相似度结果转成边**：`for x, result in enumerate(search([data for _, data in batch], limit))`，再 `for y, score in result`，只有 `str(x) != str(y) and score > minscore` 才 `edges.append((x, y, {"weight": score}))`——用字符串比较排除自环，能同时兼容 int 与 str 两类 id。

**主题线由 `Topics` 类驱动**。`addtopics(similarity=None)` 先 `self.cleartopics()`，再 `topics = Topics(self.config["topics"])`、`self.topics = topics(self)`。`Topics.__call__` 的注释与步骤是：`communities = graph.communities(self.config)`、`communities = sorted(communities, key=len, reverse=True)`、`centrality = graph.centrality()`、`topics = [self.score(graph, x, community, centrality) ...]`、`return self.merge(topics)`。`Topics.score()` 里用 `ScoringFactory.create({"method": self.config.get("labels", "bm25"), "terms": True})` 给社区内节点建临时词评分，取 IDF 最低（最常见）的词做主题名。若配置了 `categories` 且传入了 `similarity`，`addtopics()` 会 `results = similarity(self.topics.keys(), config["categories"])` 为每个主题挑一个高层类别，并给节点写 `topic`、`topicrank`、`category` 三个属性。

**增量更新走另一条分支**。`upsert(search, ids, similarity=None)` 里 `hastopics = "topics" in self.config`，先 `resolverelations(ids)`，再 `self.inferedges(self.scan(attribute="data"), search, {"updated": True} if hastopics else None)`，注释 `# Infer node edges using new/updated nodes, set updated flag for topic processing, if necessary`。之后 `if self.topics: self.infertopics()` 否则 `self.addtopics(similarity)`。`infertopics()` 只扫描带 `"updated"` 属性的节点，`ids = self.edges(node)` 取邻居、`topic = self.commonattribute(ids, "topic")` 取最常见主题、`category = self.commonattribute([x for x in ids if self.attribute(x, "topic") == topic], "category")`——即「新节点的主题由邻居投票决定」。`commonattribute()` 用 `Counter(...).most_common(1)[0][0] if values else None`。

## 怎么实现的

**`NetworkX` 是 `Graph` 的一个约 275 行薄后端**。模块顶部条件导入 `networkx as nx` 与 `asyn_lpa_communities, greedy_modularity_communities, louvain_partitions`，失败时置 `NETWORKX = False`；构造时 `if not NETWORKX: raise ImportError('NetworkX is not available - install "graph" extra to enable')`——与 HNSW 一样的「导入不炸、用到才报错」策略。`create()` 返回 `nx.Graph()`，`count()` 返回 `self.backend.number_of_nodes()`，`edgecount()` 返回 `number_of_edges()`，`addnode`/`addnodes`/`addedge`/`addedges` 都是对 `nx` 同名方法的一行转发。

**`edges(node)` 有一个值得注意的排序**：`edges = self.backend.adj.get(node)`，若存在则 `return dict(sorted(edges.items(), key=lambda x: x[1].get("weight", 0), reverse=True))`——按边权降序返回，使「最强关系优先」成为后端保证而非调用方责任。`centrality()` 返回 `dict(sorted(nx.degree_centrality(self.backend).items(), key=lambda x: x[1], reverse=True))`；`pagerank()` 用 `nx.pagerank(self.backend, weight="weight")`；`showpath()` 用 `nx.shortest_path(self.backend, source, target, self.distance)`。

**`distance()` 把相似度转成可走的路径距离**：docstring 原文 `Computes distance between source and target nodes using weight.`，实现是 `distance = max(1.0 - attrs.get("weight", 1.0), 0.0)`、`return distance if distance >= 0.15 else 1.00`，注释解释 `# Distance is 1 - score. Edges without a weight use the default weight of 1.0.` 与 `# Skip minimal distances as they are near duplicates.`——把极近重复边的距离强制设为 1.0，避免最短路总走同一条近重复边。

**`communities(config)` 三选一**：`algorithm == "greedy"` 用 `greedy_modularity_communities(self.backend, weight="weight", resolution=config.get("resolution", 100))`；`"lpa"` 用 `asyn_lpa_communities(self.backend, weight="weight", seed=0)`；否则走 `self.louvain(config)`。`louvain()` 的核心是 `results = list(louvain_partitions(self.backend, weight="weight", resolution=config.get("resolution", 100), seed=0))`，再 `return results[0] if level == "first" else results[-1]`——`level` 默认 `"best"`，即取最后一层分区。固定 `seed=0` 保证可复现。

**`filter(nodes, graph=None)` 是子图投影**：`graph = graph if graph else type(self)(self.config)` 并 `graph.initialize()`；`nodeids = {node[0] if isinstance(node, tuple) else node for node in nodes}`；逐节点 `graph.addnode(node, **self.node(node))`，若带分数则 `graph.addattribute(node, "score", score)`，边只在 `target in nodeids` 时才复制。主题投影时 `topics = {}` 过滤出落在子图内的 id，`topics = sorted(topics.items(), key=lambda x: len(x[1][1]), reverse=True)`，并把 `categories`/`topics` 一并写进子图。

**持久化有两条路径**。`save()` 用 `SerializeFactory.create().save({"nodes": [(uid, self.node(uid)) for uid in self.scan()], "edges": list(self.backend.edges(data=True)), "categories": ..., "topics": ...}, path)`；`load()` 先走同一 SerializeFactory，捕获 `SerializeError` 后 `self.loadtar(path)` 兼容老 TAR 格式——`loadtar()` 用 `SerializeFactory.create("pickle")` 与 `ArchiveFactory.create(directory)` 从 tar 中解出 `graph`/`categories`/`topics` 三个文件。`loaddict`/`savedict` 则用 `json_graph.node_link_graph/data(self.backend, name="indexid")`，附带 categories/topics。

## 关键取舍

**源码事实：** `src/python/txtai/graph/base.py`（790 行）中 `inferedges()` 的参数默认值为 `batchsize=256, limit=15, minscore=0.1`，开关 `approximate = self.config.get("approximate", True)`，注释原文 `# Skip nodes with existing edges when building an approximate network`；`addbatch()` 的过滤条件是 `if str(x) != str(y) and score > minscore: edges.append((x, y, {"weight": score}))`；`resolverelations()` 的默认权重是 `relation["weight"] = relation.get("weight", 1.0)`；`infertopics()` 的 docstring 为 `Infers topics for all nodes with an "updated" attribute. This method analyzes the direct node neighbors and set the most commonly occurring topic and category for each node.`；`src/python/txtai/graph/networkx.py`（275 行）的 `louvain()` 使用 `louvain_partitions(self.backend, weight="weight", resolution=config.get("resolution", 100), seed=0)` 并 `return results[0] if level == "first" else results[-1]`；`distance()` 返回 `distance if distance >= 0.15 else 1.00`。

**架构推论：** 「人工边与推断边分两条路径再统一 `addedges`」让关系来源可区分（人工边带任意属性、推断边只有 weight），但 `resolverelations` 结束后清空 `self.relations` 意味着人工关系只在建图/upsert 时生效一次，不能后期补录。

**架构推论：** 「近似模式跳过已有边节点」把建图复杂度从 O(N × 搜索) 降下来，但结果依赖插入顺序——同一批文档换序可能得到不同连通性，这是需要文档化的取舍。

**架构推论：** 「边权即相似度、距离即 1−权」让最短路、PageRank、社区检测三者共享一套权重语义；`distance >= 0.15` 的截断是在说「相似度 >0.85 的近重复边不算捷径」，这与 RAG 去重需求一致。

**架构推论：** 「主题由社区检测 + 词评分 + 邻居投票三段生成」把无监督主题名与增量节点标注分开处理；固定 `seed=0` 与按大小排序保证可复现，代价是主题名质量依赖社区划分的稳定性。

**而有一处主核明显更强：** 主核 `engine/db/` 的图模态是页式持久化的：`db_graph_create(db, cols, ncols)` / `db_graph_add_node` / `db_graph_add_edge` / `db_graph_walk(db, node, depth, ...)` 都在 `engine/db/include/db.h` 有公开 API，`graph.c` / `graph_edge.c` / `graph_walk.c` / `gstore.c` 实现落盘与遍历，并有 `db_graph_reads` 暴露节点/边读数；WAL 与 MVCC 保证图变更可恢复、可可见性控制。txtai 的图是内存 NetworkX 对象加一次序列化快照，没有事务、没有增量 WAL、没有「这次遍历读了多少节点/边」的观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/graph/base.py` | `Graph` | 图基类（790 行） |
| `src/python/txtai/graph/base.py` | `inferedges` / `resolverelations` | 推断边与人工边解析 |
| `src/python/txtai/graph/base.py` | `upsert` / `filter` / `addtopics` | 增量更新、子图投影、主题生成 |
| `src/python/txtai/graph/networkx.py` | `NetworkX` | NetworkX 后端（275 行） |
| `src/python/txtai/graph/networkx.py` | `louvain` / `communities` | 社区检测三算法 |
| `src/python/txtai/graph/networkx.py` | `distance` / `edges` | 权重转距离、边权排序 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [NetworkX Louvain 社区检测文档](https://networkx.org/documentation/stable/reference/algorithms/generated/networkx.algorithms.community.louvain_communities.html)
- [Louvain 算法论文（arXiv:0803.0476）](https://arxiv.org/abs/0803.0476)

## 与主核 / AI 的关系

txtai 的图与 `engine/db/src/modalities/graph/` 都在做「把实体与关系存起来并支持遍历」，但架构取向不同。主核用属性图模型：`db_graph_col` 声明属性列，`db_graph_add_node(props, nprops)` 写节点、`db_graph_add_edge(src, dst, ...)` 写边，`db_graph_walk` 做有限深度遍历，`gstore.c` / `graph_prop.c` 管属性存储，`graph_am.c` 接入访问方法；所有变更进 WAL，可见性走 `mvcc_visible`。txtai 把图当成一个可替换后端（NetworkX），在 Python 侧用 `Topics` + `ScoringFactory` 组合出主题层。

**逐项对照：** `Graph.addnode`/`addedge` 对应 `db_graph_add_node`/`db_graph_add_edge`；`NetworkX.showpath` 对应 `db_graph_walk` 的有向有界遍历——前者是全图最短路，后者是深度约束的邻域扩展；`filter()` 生成子图对应 SQL 的 `WHERE` 投影后再构图；`Graph.relations` 的人工边对应主核显式 `add_edge` 的属性边；`addtopics` 的社区检测在主核里没有对等能力（主核图模态偏事务遍历而非分析）；`db_graph_reads` 的节点/边读数在 txtai 里完全没有。主核 `EXPLAIN` 能追问「这次遍历选了哪条路径」，txtai 的 `nx.shortest_path` 是黑盒调用。

对 agent 工程最直接的五条启示。其一，**关系来源要区分**（人工 vs 推断），否则无法追溯边为什么存在；其二，**近似建图要声明顺序依赖**，或在文档里明确「先插入的节点更容易获得边」；其三，**边权语义要跨算法统一**（相似度 → 边权 → 1−权距离），否则 PageRank 与最短路会互相矛盾；其四，**增量节点标注可用邻居投票**（`commonattribute` + `Counter`），这是低成本的在线分类手段；其五，**图遍历需要可观测与事务语义**——agent 的记忆图谱若要可信，应借鉴主核 `db_graph_walk` + WAL + `db_graph_reads` 的组合，而不是只依赖内存图的一次快照。
