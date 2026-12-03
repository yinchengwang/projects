---
project: janusgraph
feature: adjacency-layout
title: 邻接条目与边切割的字节布局
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/EdgeSerializer.java
    symbols: [EdgeSerializer, readRelation, parseRelation, DEFAULT_COLUMN_CAPACITY]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/IDHandler.java
    symbols: [IDHandler, DirectionID, RelationTypeParse, readRelationType]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/VariableLong.java
    symbols: [VariableLong, writePositive, readPositive, readPositiveBackward]
---
## 一句话职责

把边/属性编码成以顶点 ID 为行键的列条目——每条边在两个端点各存一份（edge cut），并用 sort key 把邻接区排成可切片的范围。

## 机制是什么

JanusGraph 的图不是「邻接表对象图」，而是**一组 KCVS 行**：每个顶点的 ID 就是行键，它的所有出边、入边和属性都是这个行键下的列。一条边 `(A)-[label]->(B)` 会被写成**两条列条目**：A 行下一个 `EDGE_OUT_DIR` 条目指向 B，B 行下一个 `EDGE_IN_DIR` 条目指向 A。这就是**边切割（edge cut）**：以「边被切成两份」换「读取某个顶点的所有邻接只需一次行切片」。

`EdgeSerializer` 负责这套编码。`readRelation` 先查 `data.getCache()`——缓存的 `RelationCache` 若是「完整解析」就能服务任何后续读取；注释写得很细：「A cached parse serves a header-only read whatever it is, and a full read when it is a full parse. That is told apart from a header-only parse by whether the properties were parsed.」**「是否解析过属性」成了「解析是否完整」的判据**。

## 怎么实现的

**列 = 类型前缀 + sort key + 关系 ID + 另一端 ID + 属性。** `writeRelation` 先 `IDHandler.writeRelationType(out, typeId, dirID, type.isInvisibleType())` 写列头。类型头用 `DirectionID` 的三个值：`PROPERTY_DIR(0)` / `EDGE_OUT_DIR(2)` / `EDGE_IN_DIR(3)`，编码公式 `((systemType?0:invisible?2:1)<<1) + getRelationType()` 把「系统/不可见/普通」压进 3 位前缀（`PREFIX_BIT_LEN = 3`）。读回时 `readRelationType` 反解出 `typeId` 与 `dirID`，再按 dir 是 property 还是 edge 还原成 `UserPropertyKey` / `SystemEdgeLabel` 等 schema ID。

**约束多重度决定 ID 放哪一段。** `parseRelation` 里有个关键分支：如果 `multiplicity.isConstrained()`（唯一/一对一），「另一端 ID + 关系 ID」放在**列键**里；否则 `in.movePositionTo(data.getValuePosition())`，把它们放到**值**里，并记录 `endKeyPos`。这是因为唯一约束下可以靠列键直接定位，非唯一时列键只放 sort key，值里放变长的实用信息。读 sort key 时还有 `Order.DESC` 分支：`if (def.getSortOrder() == Order.DESC) inKey = in.subrange(keyLength, true)`——**逆序排序靠「反向子缓冲区」实现，不是排序结果**。

**变长整数是压缩的关键。** `VariableLong.writePositive` / `readPositive` / `readPositiveBackward` 让小 ID 只占 1-2 字节。`readPositiveBackward` 尤其巧妙：从值末尾往前读，这样「追加属性」不会移动关系 ID 的位置。

**属性分三档内联。** `readInlineTypes` 处理 sort key 属性（inline KEY），`def.getSignature()` 是签名属性，`while (in.hasRemaining())` 读剩余普通属性。`readPropertyValue` 根据 `InternalAttributeUtil.hasGenericDataType(key)` 决定用 `readClassAndObject` 还是 byte-ordered 的 `readObjectByteOrder`——**byte-ordered 编码让 sort key 的字节序等于值的逻辑序**，这是 vertex-centric index 能工作的前提。元数据（timestamp / TTL）通过 `ImplicitKey.MetaData2ImplicitKey` 也变成属性。

## 关键取舍

**源码事实：** `EdgeSerializer.java` 的 `readRelation` 用「属性是否被解析」区分完整解析；`parseRelation` 对 `multiplicity.isConstrained()` 分支决定 ID 在键还是值；`Order.DESC` 用 `in.subrange(keyLength, true)` 反向读；`writeRelation` 先写 `IDHandler.writeRelationType`，常量 `DEFAULT_COLUMN_CAPACITY = 60`、`DEFAULT_CAPACITY = 128`；sort key 用 `InlineType.KEY`、签名用 `InlineType.SIGNATURE`；`IDHandler.DirectionID` 定义 `PROPERTY_DIR=0` / `EDGE_OUT_DIR=2` / `EDGE_IN_DIR=3`，`PREFIX_BIT_LEN=3`；`VariableLong` 提供 `readPositiveBackward`。

**架构推论：** **边切割把「图的随机游走」变成「行的顺序读」。** 顶点度数再大，邻接也只是一次列范围扫描；代价是边写两次、删除要改两行。

**架构推论：** **把方向编进列前缀，让「只看出边」「只看入边」成为一次切片。** 这是用字节布局换索引结构的典型做法。

**架构推论：** **byte-ordered 属性编码是「索引可切片」的地基。** 如果字节序与值序不一致，sort key 就无法被转成列区间。

**架构推论：** **解析缓存按「信息量」分级。** header-only 解析与完整解析共存，避免为「只需要方向/类型」的调用付出全部反序列化成本。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `modalities/graph/` 把图模态建在统一的 B-tree + catalog 之上，边关系是有类型的元组，索引由 `index/btree.c` 统一提供；JanusGraph 的边布局是**手写字节协议**，每种属性类型都要自己实现 byte-ordered 编码，改格式就得处理兼容。主核用统一的元组与 B-tree 换来了更少的手写编码面；JanusGraph 用字节紧凑换来了在 Cassandra/HBase 上的可扩展性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/EdgeSerializer.java` | `EdgeSerializer` | 关系的字节序列化与反序列化 |
| 同上 | `readRelation` / `parseRelation` | 分级解析，缓存判定完整性 |
| 同上 | `DEFAULT_COLUMN_CAPACITY` | 列缓冲区初始容量 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/IDHandler.java` | `IDHandler` | 类型/方向/边界的字节编码 |
| 同上 | `DirectionID` / `RelationTypeParse` | 属性/出边/入边方向与类型解析 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/idhandling/VariableLong.java` | `VariableLong` | 变长正整数编码 |
| 同上 | `writePositive` / `readPositiveBackward` | 前向写、反向读，属性追加不移位 |

## 参考

- [JanusGraph 数据建模文档](https://docs.janusgraph.org/schema/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)
- [TinkerPop 图结构文档](https://tinkerpop.apache.org/docs/current/reference/#graph)

## 与主核 / AI 的关系

**其一，边切割 vs 邻接 B-tree。** 主核 `modalities/graph/` 的边是统一索引结构里的元组；JanusGraph 把边写成两端的字节列，按行切片读取。

**其二，字节序即索引序 vs 显式比较器。** `readObjectByteOrder` 保证 byte-ordered 编码的序等于值序；主核用 `index/btree.c` 的显式比较器。

**其三，分级解析 vs 全行读取。** `readRelation` 只解 header 还是全解，由是否解析属性决定；主核的元组读取是统一的。

**其四，变长编码 vs 固定宽字段。** `VariableLong` 压缩 ID 但增加编码复杂度；主核的 `DbValue` 固定 272 字节，以空间换简单。

对 agent 工程有五条启示：

**一，把遍历变成范围读**，能显著降低随机访问成本——context 图也应尽量按实体分片。

**二，把方向/类型编进键前缀**，让过滤成为区间扫描而非逐项判断。

**三，编码要保证「字节序 == 逻辑序」**，否则范围查询无从谈起。

**四，解析结果分级缓存**，只取所需信息。

**五，变长编码要配套反向读工具**，否则追加字段会破坏布局。
