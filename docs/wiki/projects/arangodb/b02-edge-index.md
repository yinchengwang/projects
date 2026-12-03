---
project: arangodb
feature: edge-index
title: 边索引与邻接查询缓存
page_type: feature
schema_version: 1
refs:
  - path: arangod/RocksDBEngine/RocksDBEdgeIndex.cpp
    symbols: [RocksDBEdgeIndex, tryCompress]
  - path: arangod/RocksDBEngine/RocksDBEdgeIndex.h
    symbols: [RocksDBEdgeIndexLookupIterator]
  - path: arangod/Indexes/EdgeIndexDefinition.cpp
    symbols: [EdgeIndexDefinition]
---
## 一句话职责

为文档集合自动维护 `_from`/`_to` 方向的邻接索引，把边查询变成 RocksDB EdgeIndex 列族上的前缀扫描，并用带 LZ4 压缩的事务缓存加速热的邻接读取。

## 机制是什么

**边索引不是用户创建的普通二级索引。** `arangod/Indexes/EdgeIndexDefinition.cpp` 的 `normalize()` 在 `isCreation` 为真时直接返回 `TRI_ERROR_FORBIDDEN`，注释写明「creating these indexes yourself is forbidden」。边索引由系统随边集合自动创建，对外只暴露 `Index::oldtypeName(IndexType::Edge)` 类型名。**「禁止用户建边索引」保证图遍历总能找到正确的邻接结构，不会因用户误配而退化为全集合扫描**。

**边索引的物理布局按方向编码。** `RocksDBEdgeIndex`（`arangod/RocksDBEngine/RocksDBEdgeIndex.cpp`）从 `RocksDBColumnFamilyManager::get(Family::EdgeIndex)` 拿到专用列族；keys 由 `RocksDBKey::constructEdgeIndex(objectId, direction, vertexId, docId)` 之类的方法构造，`direction` 区分出边与入边，`vertexId` 是 `LocalDocumentId`。同一顶点的边按 key 前缀连续排列，邻接查询变成 `NewIterator` + prefix seek。**「方向进 key」让正反向遍历共用同一份存储，而不需要两个索引结构**。

**值是完整的 VelocyPack 边文档（可压缩）。** 文件开头的 `tryCompress` 用 LZ4 压缩边值：只有原大小 ≥ 阈值且压缩后小于 75% 才保留压缩版本；前缀是 `0xff`（VelocyPack Custom 类型，保证不会与未压缩数据首字节冲突）+ 4 字节大端原始长度 + 压缩数据。`maxValueSizeForCompression = 1GB`，`compressedHeaderLength = 5`。**「只在收益超过 25% 时才压缩」避免在短边上浪费 CPU**。

**内存边缓存是事务性的。** `EdgeIndexCacheType = cache::TransactionalCache<cache::BinaryKeyHasher>`，`EdgeIndexFillBlockCache = false`。缓存中的值同样用上述压缩格式，`maxValueSizeForCompression` 注释为「values > this size will not be stored LZ4-compressed in the in-memory edge cache」。缓存与 RocksDB block cache 分开，避免边数据污染通用块缓存。**「专用缓存 + 定制哈希 + 压缩值」让热顶点邻接查询几乎不落盘**。

**`RocksDBEdgeIndexLookupIterator` 是迭代器的另一条路径。** `arangod/RocksDBEngine/RocksDBEdgeIndex.h` 声明该类，用于按 `from/to` 的精确匹配返回边文档 token；与通用 `RocksDBIndex` 迭代器相比，它知道边索引的 key 编码，可以直接定位。**「专用迭代器理解专用编码」是索引层优化的常见形态**。

## 怎么实现的

**写入路径。** `RocksDBEdgeIndex` 的 insert 回调接收文档 VelocyPack slice，提取 `_from`/`_to`，解析成顶点 `LocalDocumentId`（可能通过 primary index 查 `_key`），然后写两个 key：OUT 方向（from → to）与 IN 方向（to → from）。`RocksDBKey::edgeDocumentId(key)` 从 key 尾部取 docId。删除时按同样规则删除两个方向的 key。**「一条边写两个 key」让双向邻居查询都变成一次前缀扫描**，代价是写入放大两倍。

**查询路径。** `lookupIterator` 按给定顶点与方向构造 key 前缀，用事务 methods 的 `NewIterator` 扫过 `EdgeIndex` CF；每条记录的 value 经解压（若首字节 0xff）还原成 VelocyPack，回调拿 `(docId, fromToSlice)`。`nextImpl` 里把内部 `LocalDocumentIdCallback` 适配成图遍历需要的 `(docId, fromTo)` 形式。**「迭代器只吐 token，文档正文由上层按 token 再取」避免邻接查询搬运大文档**。

**缓存接入。** 缓存 key 是二进制编码的 `vertex + direction`，value 是压缩后的边列表。`TransactionalCache` 保证缓存只暴露已提交事务的数据；事务结束时缓存条目随 commit term 生效。**「缓存与主存储共享事务可见性」避免读到未提交或已回滚的边**。

**定义层约束。** `EdgeIndexDefinition::normalize` 对 `isCreation=true` 返回 forbidden，对内部创建路径（isCreation=false）写入 index type 名并返回 `TRI_ERROR_INTERNAL`（表示不应走到用户可见路径）。这是一个强信号：**边索引的生命周期完全由集合类型驱动**。

**估算器。** `RocksDBCuckooIndexEstimator` 之类的数据结构用于基数估算，供优化器决定是否走边索引而不是全集合扫描。**「索引既服务执行也服务代价估算」是优化器与存储层的契约**。

## 关键取舍

**源码事实：** `EdgeIndexDefinition::normalize` 在 `isCreation` 时返回 `TRI_ERROR_FORBIDDEN`；`RocksDBEdgeIndex.cpp` 中 `tryCompress` 用 `0xff` 前缀 + 4 字节大端长度 + LZ4，只有压到 75% 以下才采用；`EdgeIndexCacheType = TransactionalCache<BinaryKeyHasher>`；`RocksDBEdgeIndex.h` 声明 `RocksDBEdgeIndexLookupIterator`。

**架构推论：** 「一条边两个方向 key」让双向遍历对称高效，但写入成本翻倍。

**架构推论：** 「值压缩阈值 25%」是用 CPU 换缓存容量，且 0xff 前缀让格式可自描述。

**架构推论：** 「边索引禁用户创建」用灵活性换取图语义的可靠性。

**架构推论：** 「缓存与主存储共享事务 term」让加速装置不破坏一致性，但增加事务结束时的缓存提交成本。

**而有一处主核明显更强：「图模态的邻接与属性分离且可观测」。** 主核 `engine/db/` 的 `modalities/graph/graph_edge.c` 中 `graph_add_edge` 显式传 `xid`，`modalities/graph/graph_walk.c` 的遍历接口与 `graph_prop.c` 的属性存储分开；`storage/gstore.c` 提供统一的图存储入口。ArangoDB 的边索引把方向编码进 RocksDB key，效率高但邻接结构对优化器不透明——`EXPLAIN` 很难展示「用了哪个方向的边索引」的细节。**主核的「显式 xid + 图遍历与属性分离」更利于诊断与回放**——这是 agent 多步图查询最需要的。

对 agent 工程的直接价值有五条：**其一，「一条边两个方向」**——agent 的关系记忆应双向可查，而不是只存单向；**其二，「关键结构禁止用户自建」**——图/索引这类基础设施由系统托管，避免误配；**其三，「压缩只在收益明显时启用」**——小消息不压缩，避免 CPU 浪费；**其四，「专用缓存共享事务可见性」**——加速不能越过一致性边界；**其五，「索引同时服务代价估算」**——优化器要能问「这个关系有多少邻居」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Indexes/EdgeIndexDefinition.cpp` | `EdgeIndexDefinition / normalize` | 边索引禁止用户创建 |
| `arangod/RocksDBEngine/RocksDBEdgeIndex.cpp` | `RocksDBEdgeIndex / tryCompress` | 双向邻接键与值压缩 |
| `arangod/RocksDBEngine/RocksDBEdgeIndex.h` | `RocksDBEdgeIndexLookupIterator` | 专用邻接迭代器 |
| `arangod/RocksDBEngine/RocksDBColumnFamilyManager.cpp` | `Family::EdgeIndex` | 边索引专用列族 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [ArangoDB 图文档](https://docs.arangodb.com/stable/graphs/)
- [Edge Index 源码](https://github.com/arangodb/arangodb/blob/devel/arangod/RocksDBEngine/RocksDBEdgeIndex.cpp)

## 与主核 / AI 的关系

边索引与主核 `engine/db/` 的图模态对照。

**其一，邻接结构。** 主核 `modalities/graph/graph_edge.c` 的 `graph_add_edge` 显式传 xid，`graph_am.c` 提供图访问方法；ArangoDB 把方向编码进 RocksDB key。

**其二，事务归属。** 主核图操作通过显式 xid 纳入 WAL；ArangoDB 边更新绑定 RocksDB 事务。

**其三，可观测性。** 主核 `graph_walk.c` 与 `storage/gstore_cursor.c` 把遍历与可见性绑定，ArangoDB 的边 key 编码对优化器不透明。

**其四，缓存一致性。** 事务性边缓存对应主核 buffer pool 的 pin/unpin 纪律。

**其五，压缩取舍。** 主核不做值压缩，ArangoDB 用 0xff 前缀自定义 VelocyPack Custom 类型。

**对 agent 的启示：** 关系记忆要双向可索引，关键关系结构由系统托管而非用户自建，且缓存必须共享主存储的事务可见性。
