---
project: janusgraph
page_type: overview
display_name: JanusGraph
repo: https://github.com/JanusGraph/janusgraph
license: NOASSERTION
language: Java
stars: 5867
stars_as_of: 2026-11-23
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/Backend.java
    symbols: [Backend]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/StandardJanusGraphTx.java
    symbols: [StandardJanusGraphTx]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/EdgeSerializer.java
    symbols: [EdgeSerializer]
---

## 一句话职责

分布式图数据库：把 Gremlin/TinkerPop 图语义编译到可插拔的宽列存储与索引后端之上，提供事务、锁、索引与顶点中心索引。

## 机制是什么

**JanusGraph 的本质是「图语义到键值存储的编译器 + 运行时」。** 它不自己写存储引擎：Cassandra、HBase、BerkeleyJE、InMemory 都能作为后端，Elasticsearch、Lucene、Solr 作为混合索引。统一这些异构底座的，是一层 `Backend` 装配器与 `StoreFeatures` 能力表——上层按「后端能做什么」选择算法，而不是要求所有后端平等。

**图的物理形态是边切割。** 每条边写成两个列条目（出边端 + 入边端），以顶点 ID 为行键。`EdgeSerializer` 把关系类型、方向、sort key、关系 ID、另一端 ID 与内联属性编成字节列，byte-ordered 编码保证「字节序等于逻辑序」，从而让列范围扫描承担索引职责。

**一致性靠 consistent-key 协议。** 因为后端只保证「行级强一致」，JanusGraph 用「写一列（时间戳+rid）→ 等待 → 读回判定谁先」实现跨进程锁与唯一 ID 块申请；ID 高位编码元素类型与分区信息。

**查询走「策略折叠 + 迭代器栈」。** Gremlin 的 GraphStep/HasStep/order/limit 被 `JanusGraphStepStrategy` 折进起点查询，编译成 `JointIndexQuery`，再由 `QueryProcessor` 的归并迭代器栈返回结果。

## 怎么实现的

本组十篇机制页按 5 个域组织：

**A 后端抽象与存储布局（2 篇）**：Backend 的多后端装配与能力探测；KCVS 的切片读取与锁校验写入契约。
**B 事务锁与标识分配（2 篇）**：图事务的写缓冲与分层提交；一致键锁与 ID 申请协议。
**C 图布局与模式定义（2 篇）**：邻接条目与边切割的字节布局；属性键的模式约束与缓存。
**D 查询执行与索引选择（2 篇）**：Gremlin 步骤折叠与执行；复合/混合索引的选择与写入。
**E 顶点中心索引与缓存指标（2 篇）**：顶点中心索引的排序键；多级缓存与查询计量。

**盘点范围**：`.cache/repos/janusgraph` 共 1974 文件、约 27.84 万行；`janusgraph-core` 772 文件（10.09 万行）为核心，`janusgraph-cql` 129、`janusgraph-es` 90、`janusgraph-inmemory` 54、`janusgraph-lucene` 16、`janusgraph-berkeleyje` 33 为后端与索引实现。机制页只引用源码，不引用测试数据与文档。

## 关键取舍

**源码事实：** `Backend.java` 把 `EDGESTORE_NAME` / `INDEXSTORE_NAME` 标为「fixed and should NEVER be changed」；`StoreFeatures` 提供 `hasTxIsolation` / `hasLocking` / `isKeyConsistent` 等能力声明；`ConsistentKeyLocker` 用「8 字节时间戳 + rid」的锁列实现 7 步写读协议；`IDManager` 的位模式把顶点类型编进 ID 高位；`EdgeSerializer` 用 `DirectionID`（PROPERTY/EDGE_OUT/EDGE_IN）与 byte-ordered 属性编码；`ThresholdBasedIndexSelectionStrategy` 把索引选择定性为 NP-complete 集合覆盖，阈值默认 10。

**架构推论：** **能力协商换来了跨后端自由，代价是条件式一致性。** 一切正确性都建立在 `isKeyConsistent` / `hasTimestamps` 等能力声明之上。

**架构推论：** **边切割把随机游走变成行切片读取**，但写边要改两行、删除要两处协调。

**架构推论：** **把索引做进邻接布局**（vertex-centric index）省了额外存储，但只对单顶点内部有效。

**架构推论：** **混合索引分散提交必然产生失配窗口**，所以源码里有 IndexRepairJob 等修复作业。

**而有一处主核明显更强：** 主核 `engine/db/` 用单一 WAL + LSN + MVCC 给出确定性的事务顺序与全局读视图，`index/btree.c` 与 heap 同事务原子更新，catalog 是类型化独立结构。JanusGraph 用能力协商与多后端换来了水平扩展与全文/地理索引能力，但**没有跨存储与索引的原子提交，也没有全局 MVCC**。主核在单进程内的正确性边界更硬、更可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/Backend.java` | `Backend` | 多后端装配与能力协商 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/KeyColumnValueStore.java` | `KeyColumnValueStore` | 行键—列切片契约 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/StandardJanusGraphTx.java` | `StandardJanusGraphTx` | 图事务与写缓冲 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/locking/consistentkey/ConsistentKeyLocker.java` | `ConsistentKeyLocker` | 一致键锁协议 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/EdgeSerializer.java` | `EdgeSerializer` | 邻接条目字节布局 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/types/StandardPropertyKeyMaker.java` | `StandardPropertyKeyMaker` | 属性键模式约束 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/tinkerpop/optimize/strategy/JanusGraphStepStrategy.java` | `JanusGraphStepStrategy` | Gremlin 步骤折叠 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/index/ThresholdBasedIndexSelectionStrategy.java` | `ThresholdBasedIndexSelectionStrategy` | 索引选择双策略 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/vertex/BasicVertexCentricQueryBuilder.java` | `BasicVertexCentricQueryBuilder` | 顶点中心索引构造 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/vertexcache/CaffeineVertexCache.java` | `CaffeineVertexCache` | 顶点缓存与脏对象保护 |

## 参考

- [JanusGraph 官网](https://janusgraph.org/)
- [JanusGraph 文档](https://docs.janusgraph.org/)
- [Apache TinkerPop 文档](https://tinkerpop.apache.org/docs/current/reference/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)

## 与主核 / AI 的关系

十篇页面反复落到同一组对照：主核 `engine/db/` 是**单一实现、硬约束、强一致**；JanusGraph 是**多后端、能力协商、最终一致**。

**其一，分层铁律 vs 运行时能力表。** 主核用 `check_deps.sh` 在构建期锁死 L0→L4；JanusGraph 用 `StoreFeatures` 在运行期决定走哪条路径。

**其二，WAL/LSN vs consistent-key 时钟协议。** 主核提交顺序是因果序，JanusGraph 的锁与 ID 靠时间戳 + 等待判定。

**其三，统一 B-tree vs 三类索引。** 主核 `index/btree.c` 对所有模态通用且与 heap 原子；JanusGraph 分 composite/mixed/vertex-centric 三套。

**其四，pin 计数 vs 应用层脏标记。** 主核 buffer pool 的淘汰由 pin 硬约束，JanusGraph 的 vertex cache 靠 removalListener + volatileVertices 约定。

**其五，EXPLAIN 同源 vs 策略改写。** 主核的计划与执行同源且打印否决原因；JanusGraph 的 `QueryProfiler` 记录实际执行但不解释「为何没选某索引」。

对 agent 工程有五条启示：

**一，环境异构时先做能力表**，别在各调用点试探。

**二，弱一致环境下用写—等—读回协议**，但要清楚时钟假设。

**三，把索引做进数据布局**能省存储，但要知道边界。

**四，外部服务异步写入要配修复任务**，不要假设原子。

**五，观测与身份内建到对象**，才能回答「何时为何走了哪条路」。
