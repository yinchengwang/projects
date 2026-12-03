---
project: janusgraph
feature: schema-property-key
title: 属性键的模式约束与缓存
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/types/StandardPropertyKeyMaker.java
    symbols: [StandardPropertyKeyMaker, dataType, cardinality, sortKey, make]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/database/cache/SchemaCache.java
    symbols: [SchemaCache]
---
## 一句话职责

在 `makePropertyKey()` 时校验数据类型、基数与 sort key，把属性键作为「模式顶点」写进图，并用专门的 SchemaCache 加速频繁的模式查找。

## 机制是什么

JanusGraph 的模式（schema）本身就是一张图：属性键、边标签、顶点标签都是顶点，它们之间的关系（signature、sort key、索引）都是边。这样 DDL 就走 DML/事务的同一套路径。`StandardPropertyKeyMaker` 继承 `StandardRelationTypeMaker` 并实现 `PropertyKeyMaker`，`make()` 之前的所有方法都在 builder 上累积配置。

## 怎么实现的

**构造器就设了默认基数。** `StandardPropertyKeyMaker(tx, name, indexSerializer, attributeHandler)` 里先 `super(...)`，再 `cardinality(Cardinality.SINGLE)`，然后 `cardinalityIsSet = false`——**默认值被设了，但「是否被显式设置过」单独记着**。这和 ClickHouse 把「校验和存在」与「可信」分开是一个思路：默认值可以覆盖，但需要知道来源。

**`make()` 是一串前置条件。** 源码里能看到：
- `Preconditions.checkArgument(dataType != null, "Need to specify a data type")`；
- `tx.validDataType(dataType)` 验证类型受支持；
- `!dataType.isPrimitive()`——「Primitive types are not supported. Use the corresponding wrapper class, e.g. Integer.class instead of int.class」；
- `!dataType.isInterface()`；
- `dataType.isArray() || !Modifier.isAbstract(...)`——抽象类不行。

这些不是泛泛的「类型检查」，而是**为 byte-ordered 序列化做准备**：属性键的 dataType 决定 `EdgeSerializer.readPropertyValue` 走 `readObjectByteOrder` 还是 `readClassAndObject`，所以类型必须在建键时就确定且可序列化。

**`sortKey` / `signature` 是构建邻接字节布局的入口。** `sortKey(PropertyKey... types)` 与 `signature(PropertyKey... types)` 把类型列表记进关系类型定义。前者决定顶点中心索引的列前缀，后者决定内联在边上的属性。由于 sort key 直接变成列字节，**属性键一旦参与 sort key，它的 dataType 就不可更改**——这是模式不可变性的根源。

**SchemaCache 专缓存两类查询。** 接口注释写：「A SchemaCache is maintained ... in order to make the frequent lookups of schema vertices and their attributes more efficient through a dedicated caching layer.」两类是：按名字取类型（索引查找，`getSchemaId(String)`）和取模式顶点的关系（`getSchemaRelations(schemaId, BaseRelationType, Direction)`）。还提供 `expireSchemaElement(schemaId)` 做定向失效。嵌套的 `StoreRetrieval` 接口把「缓存未命中时怎么回源」分离出来——**缓存类自己不做后端读取**，这是干净的依赖倒置。

## 关键取舍

**源码事实：** `StandardPropertyKeyMaker` 构造函数先 `cardinality(Cardinality.SINGLE)` 再 `cardinalityIsSet = false`；`make()` 检查 `dataType != null`、`tx.validDataType(dataType)`、`!dataType.isPrimitive()`、`!dataType.isInterface()`、非抽象类；`sortKey(PropertyKey...)` / `signature(PropertyKey...)` 累积关系类型定义；`SchemaCache` 注释定义两类加速查找，`getSchemaId` / `getSchemaRelations` / `expireSchemaElement` 三个方法，嵌套 `StoreRetrieval` 负责回源。

**架构推论：** **默认值与「显式设置」分开，让模式演进可判定。** 用户没写基数时系统可以安全调整默认；写了就不能擅自改。

**架构推论：** **模式校验为序列化服务。** 禁止 primitive/interface/abstract，是因为 byte-ordered 编码必须知道确切的包装类型。

**架构推论：** **缓存回源与缓存本身分离**，让失效逻辑与存储实现互不依赖。

**架构推论：** **模式即图数据，统一了事务与 DDL 路径**，但也意味着每次类型查找都要走缓存——所以 SchemaCache 是必需而非优化。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `catalog/catalog.c` 是**独立的类型化 catalog**，schema 记录有固定布局与版本校验，且与 heap/index 通过明确的 SPI 交互；JanusGraph 把模式存成普通图顶点，校验逻辑散在 Maker 类里，`SchemaCache` 只是加速手段。**主核的 schema 有明确的结构契约与生命周期，JanusGraph 的 schema 更像「约定加缓存」**——灵活但约束较弱。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/types/StandardPropertyKeyMaker.java` | `StandardPropertyKeyMaker` | 属性键构建器 |
| 同上 | `dataType` / `cardinality` | 类型与基数约束 |
| 同上 | `sortKey` / `make` | 邻接排序键与最终校验 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/database/cache/SchemaCache.java` | `SchemaCache` | 模式顶点与类型查找缓存 |
| 同上 | `getSchemaId` / `getSchemaRelations` | 两类加速查找 |
| 同上 | `expireSchemaElement` / `StoreRetrieval` | 定向失效与回源分离 |

## 参考

- [JanusGraph schema 文档](https://docs.janusgraph.org/schema/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)

## 与主核 / AI 的关系

**其一，模式即图 vs 独立 catalog。** 主核 `catalog/catalog.c` 单独管 schema；JanusGraph 把属性键做成顶点，走同一事务路径。

**其二，校验为序列化服务 vs 固定元组布局。** `make()` 的 primitive/interface 检查是为 byte-ordered 编码；主核的 `DbValue` 布局统一，不需要逐类型校验。

**其三，缓存回源分离 vs catalog 直读。** `StoreRetrieval` 把回源逻辑分离；主核 catalog 直接读页。

**其四，默认值与显式设置分离 vs 单一字段。** `cardinalityIsSet` 让「谁设的」可追溯；主核的配置来源靠 `pg_settings.source` 类似机制记录。

对 agent 工程有五条启示：

**一，模式可以做成普通数据**，但要有专门的缓存层。

**二，默认值要记来源**，否则无法判断能否演进。

**三，类型校验要考虑下游编码约束**，不能只在入口检查。

**四，缓存回源要作为独立接口**，便于失效与测试。

**五，把 sort key 当契约**：一旦参与排序，类型就不可变。
