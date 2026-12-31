---
project: vespa
feature: document-model
title: 文档类型与序列化模型
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/DocumentType.java
    symbols: [DocumentType, StructDataType, fieldSets, inherits, contentStruct, isValueCompatible]
  - path: document/src/main/java/com/yahoo/document/Document.java
    symbols: [Document, docId, SERIALIZED_VERSION, getSerializedSize, internalSetId]
---

<figure class="wiki-viz" data-viz="vespa-a01-document-model" data-kind="flow-chart" data-title="a01-document-model"></figure>

## 一句话职责

用 `DocumentType` 定义文档的类型结构，让 `Document` 在类型约束下绑定字段并稳定序列化。

## 机制是什么

Vespa 的「文档」不是自由 JSON：它是**有类型的字段绑定集合**。源码 docstring 说得很直白——`Document` 是「an identifiable set of value bindings of a DocumentType document type」。类型定义在 `DocumentType.java`（526 行），它继承 `StructuredDataType`，内部持有一个 `StructDataType contentStructType`，字段名到字段集合的映射放在 `Map<String, Set<Field>> fieldSets`。文档类型可以继承其他文档类型，`inherits` 是一个 `List<DocumentType>`；不显式继承时默认继承名为 `document` 的类型。

这里的设计取舍是**类型先于数据、结构与值分离**：`DocumentType` 负责结构（字段是什么、什么类型、继承谁），`Document` 只持有 `docId` 与 `Struct content`。`DocumentType.isValueCompatible` 明确用 `doc.getDataType().inherits(this)` 判断一个值是否兼容——类型兼容不是看名字相等，而是看继承链。

## 怎么实现的

`DocumentType` 的构造器把名字转成 `<name>.header` 的 `StructDataType`（`createContentStructType`），文档类型 ID 由名字哈希生成。`Document.java`（346 行）中 `Document(DocumentType, DocumentId)` 调用 `setNewType(docType)` 让 `content = type.contentStruct().createFieldValue()`——**文档实例的内容就是一个 Struct 值**，类型系统统一。`internalSetId` 有一处关键校验：若 `id.hasDocType()` 且 id 中的类型名与 `DocumentType` 名字不一致，直接抛 `IllegalArgumentException`——**文档 ID 自带类型信息且必须与类型匹配**。

序列化走 `DocumentSerializerFactory.createHead(new GrowableByteBuffer(8 * 1024, 2.0f))`，`SERIALIZED_VERSION = 8` 是线上的线格式版本。`getSerializedSize()` 真的写一遍到 buffer 再取 position，而 `getApproxSize()` 直接返回固定 4096（源码注释承认是「approximation」）。这体现了两档粒度：**精确大小用于写入/计费，近似大小用于内存估算**。字段集合 `fieldSets` 让「所有字段/某组字段」可以在序列化和摘要阶段被快速引用。

## 关键取舍

**源码事实：** `document/src/main/java/com/yahoo/document/DocumentType.java`（526 行）中 `class DocumentType extends StructuredDataType`，字段 `private StructDataType contentStructType`、`private List<DocumentType> inherits`、`private final Map<String, Set<Field>> fieldSets`，docstring 写「A document definition is a list of fields. Documents may inherit other documents」。`isValueCompatible` 用 `doc.getDataType().inherits(this)`。`Document.java`（346 行）中 `SERIALIZED_VERSION = 8`，`internalSetId` 对类型不匹配抛「Trying to set a document id (type ...) that doesn't match the document type (...)」，`getApproxSize()` 返回固定 4096。

**架构推论：** 类型先于数据让序列化无需携带字段名 schema——**省带宽，但要求读写双方共享同一份类型定义**。

**架构推论：** ID 自带类型且强制匹配，等于在入口处挡住「把 A 类型文档塞进 B 类型 bucket」——**这是文档层的类型安全**。

**架构推论：** `getSerializedSize` 真写一遍、`getApproxSize` 用常量，说明**精确与估算两条路径并存**：前者用于持久化，后者用于内存预算。

**架构推论：** 字段集合映射把「字段分组」变成类型元数据，摘要/字段集选择可以直接查——**结构信息可复用而非每次解析**。

**而有一处主核明显更强：** 主核的 catalog 会持久化类型定义并支持在线 schema 演进与版本校验；Vespa 这里的 `DocumentType` 是 Java 对象，跨进程/跨版本一致性靠部署时的配置分发保证，**类型定义的持久化与可查询性不在文档类本身**。

对 agent 的启示有五条。其一，**结构化数据的类型要在入口校验**，不要等到检索阶段才发现字段类型错。其二，**ID 自带命名空间/类型信息**能挡住交叉写入。其三，**精确路径与估算路径分开**，大系统两样都需要。其四，**字段分组要做成元数据**而不是每次运行时解析。其五，**类型定义要能被独立持久化和演进**，这是 agent 长期记忆系统的底座。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `DocumentType` | 文档类型定义（继承 `StructuredDataType`） |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `StructDataType` / `contentStruct` | 内容结构体类型 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `fieldSets` / `inherits` | 字段集合与继承链 |
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `isValueCompatible` | 沿继承链判断值兼容性 |
| `document/src/main/java/com/yahoo/document/Document.java` | `Document` / `docId` | 有类型的值绑定集合 |
| `document/src/main/java/com/yahoo/document/Document.java` | `SERIALIZED_VERSION` / `getSerializedSize` | 线格式版本与精确序列化大小 |
| `document/src/main/java/com/yahoo/document/Document.java` | `internalSetId` | 文档 ID 与类型一致性校验 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 文档类型参考](https://docs.vespa.ai/en/documents.html)
- [PostgreSQL 系统目录与类型定义](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

`DocumentType` 与主核 catalog 在「**类型定义如何成为可信的单一来源**」这个问题上同构——字典前者是 Java 对象，后者是持久化系统表。

**类型定义 vs catalog：** `DocumentType` 把字段、继承、字段集合放在一个 Java 对象里；主核的 `pg_type` / `pg_attribute` 把类型与字段放进系统表，**可被 SQL 查询、可被其他会话看到**。Vespa 的类型靠部署时下发到各节点，运行时不在文档对象里持久化。

**ID 自带类型 vs 强类型主键：** `internalSetId` 拒绝类型不匹配的 id，和主核对主键类型的静态检查同构——**入口拦错比存储后纠错便宜**。

**继承链 vs 表继承：** `inherits` 列表与主核的 `pg_inherits` / `ONLY` 查询语义同构——**类型复用要显式、可遍历**。

**精确/估算两档大小 vs `pg_column_size` 与统计估算：** `getSerializedSize` 真写一遍，`getApproxSize` 固定 4096；主核既有 `pg_column_size()` 的精确值，也有 `pg_stats` 里的平均宽度估算——**两套数各有用途**。

**而有一处主核明显更强：** 主核有 `pg_settings.source` 式的配置来源可查、DDL 版本可追溯；Vespa 的 `DocumentType` 本身没有「我是从哪个 schema 文件、哪个版本构建的」这种自描述。

对 agent 的启示有五条。其一，**类型定义要可持久化、可查询**，不能只活在内存对象里。其二，**入口强校验**省掉后续一切歧义。其三，**继承要可遍历**，agent 的实体体系会演化。其四，**精确与估算指标并存**，规划器用估算、执行器用精确。其五，**给类型定义打上来源与版本**，这是长期演进的关键。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
