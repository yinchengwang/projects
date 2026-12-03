---
project: janusgraph
feature: vertex-centric-index
title: 顶点中心索引的排序键与切片构造
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/BasicVertexCentricQueryBuilder.java
    symbols: [BasicVertexCentricQueryBuilder, constructSliceQueries, getExtendedSortKey]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/VertexCentricQueryBuilder.java
    symbols: [VertexCentricQueryBuilder, execute, allPropertiesQuery]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/relations/RelationComparator.java
    symbols: [RelationComparator]
---
## 一句话职责

把某个顶点的边/属性查询按关系类型的 sort key 收窄成少量列切片，并在分区顶点的多个代表上把结果合并。

## 机制是什么

**顶点中心索引（vertex-centric index）是 JanusGraph 特有机制**：它不为「全图按某属性查」建索引，而是为「某个顶点的所有边里按某属性取前几条」建索引。物理上，它就是把 sort key 属性的 byte-ordered 编码放在邻接列的开头（`EdgeSerializer.writeRelation` 的 `InlineType.KEY`），于是「取这个顶点权重最大的 10 条边」变成一次列范围扫描。

`BasicVertexCentricQueryBuilder` 是构造核心。`constructQuery` 把条件收窄，`constructSliceQueries` 把每个类型/方向的查询编译成 `SliceQuery`，`getExtendedSortKey` 把用户声明的 sort key 扩展成完整排序键。`RelationComparator` 按类型定义的 sortOrder 比较关系，保证归并后的顺序。

## 怎么实现的

**分区顶点要走多代表。** `VertexCentricQueryBuilder.execute` 的注释解释：如果一个顶点被分区（`isPartitionedVertex(vertex)`），`allRequiredRepresentatives(vertex)` 返回所有代表顶点，查询要在每个代表上执行再合并。若只有一个 `SliceQuery` 就调 `tx.executeMultiQuery(vertices, query, profiler)`，多个则 `tx.executeMultiSliceMultiQuery(vertices, bq.getQueries(), profiler)`。**分区顶点的物理复杂度被封装在查询执行层**，调用方只看到「一个顶点」。

**属性预取有精细判断。** 注释写：「Preload properties, unless the vertex holds them already: the preload is a query of its own, which costs more than the read of one property it is meant to serve.」`prefetchAllVertexProperties` 要满足「返回类型是 PROPERTY、单一类型、非 queryOnlyLoaded、配置开启」四个条件，且 `!propertiesLoaded(vertex)` 才预取。`ALL_PROPERTIES_SLICE = allPropertiesQuery()` 是共享且不可变的，避免每次访问分配查询对象——**这是热路径零分配的细节**。

**简单查询走快速路径。** 类注释说明：若构造出的查询是 simple 的，就用 `SimpleVertexQueryProcessor` 而不是通用 `QueryProcessor`，「for performance reasons and more memory efficient」。这对应「顶点度数其实很小」的常见情况。

## 关键取舍

**源码事实：** `VertexCentricQueryBuilder` 类注释说「vertex-centric index」，简单查询走 `SimpleVertexQueryProcessor`；`ALL_PROPERTIES_SLICE` 是 `static final` 且「Shared, and never mutated」；`execute` 对分区顶点用 `allRequiredRepresentatives` + `executeMultiQuery` / `executeMultiSliceMultiQuery`；`BasicVertexCentricQueryBuilder` 提供 `constructSliceQueries`、`getExtendedSortKey`；`RelationComparator` 按 sortOrder 比较。

**架构推论：** **顶点中心索引是「把索引做进邻接布局」**，不额外占一份存储，读放大也小。

**架构推论：** **分区顶点的查询合并藏在 builder 里**，是「物理模型变化不影响调用方」的好抽象。

**架构推论：** **热查询对象共享不可变实例**，避免每次属性访问都分配 SliceQuery。

**架构推论：** **简单查询走专用处理器**说明「通用路径Correct但慢」，性能要靠分流拿。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `index/btree.c` 对**所有模态**提供统一的 B-tree 索引，任意属性组合都能建索引；JanusGraph 的 vertex-centric index 只对「单顶点内部」有效，跨顶点查询仍要靠图中心索引或混合索引。**主核的索引能力是通用的，JanusGraph 的顶点中心索引是场景特化的**——特化带来极致紧凑，但通用性不足。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/BasicVertexCentricQueryBuilder.java` | `BasicVertexCentricQueryBuilder` | 顶点查询构造与条件收窄 |
| 同上 | `constructSliceQueries` / `getExtendedSortKey` | 编译列切片、扩展排序键 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/VertexCentricQueryBuilder.java` | `VertexCentricQueryBuilder` | 执行与分区顶点合并 |
| 同上 | `execute` / `allPropertiesQuery` | 查询执行与共享属性切片 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/relations/RelationComparator.java` | `RelationComparator` | 关系排序比较器 |

## 参考

- [JanusGraph 顶点中心索引文档](https://docs.janusgraph.org/schema/index-management/index-performance/#vertex-centric-indexes)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)

## 与主核 / AI 的关系

**其一，索引做进邻接布局 vs 独立 B-tree。** 主核 `index/btree.c` 是独立索引结构；JanusGraph 把 sort key 编进邻接列。

**其二，分区顶点封装 vs 单一页结构。** 主核的页寻址单一；JanusGraph 的多代表合并藏在 builder 层。

**其三，共享不可变查询 vs 每次构造对象。** 热路径零分配是性能细节。

**其四，简单查询专用路径 vs 统一执行器。** 分流拿性能是常见手法。

对 agent 工程有五条启示：

**一，把索引直接做进数据布局**，能省一份存储与一次跳转。

**二，物理分片要对调用方透明**，如分区顶点的多代表合并。

**三，热路径对象共享不可变实例**，避免重复分配。

**四，为常见简单场景开专用快速路径**。

**五，特化索引要清楚其边界**：vertex-centric 只解决单顶点内部排序。
