---
project: neo4j
feature: record-store-layout
title: RecordStore 记录页布局与游标复用
page_type: feature
schema_version: 1
refs:
  - path: community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/RecordStore.java
    symbols: [RecordStore, getRecordByCursor, newRecord, openPageCursorForReading]
  - path: community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/NodeStore.java
    symbols: [NodeStore, NodeRecord, dynamicLabelStore, readOwnerFromDynamicLabelsRecord]
  - path: community/record-storage-engine/src/main/java/org/neo4j/kernel/impl/store/PropertyStore.java
    symbols: [PropertyStore, PropertyRecord, PropertyBlock, RecordPropertyCursor]
---
## 一句话职责

把节点、关系、属性映射成定长记录并放进页槽，通过可复用 PageCursor 读写，区分「轻记录」与加载了关联存储的「重记录」。

## 机制是什么

Neo4j 最初的存储引擎是 record storage engine：`community/record-storage-engine` 模块里，各种 `*Store` 类把图元素映射成定长记录。`RecordStore` 是一个泛型接口 `RecordStore<RECORD extends AbstractBaseRecord>`，它的 Javadoc 解释了一个重要设计决策：**获取记录有两种方式**——逐条用 `getRecordByCursor(long, RECORD, RecordLoad, PageCursor, MemoryTracker)`，其中 target 由 `newRecord()` 创建；或者打开一个 `PageCursor` 后连续读取多条。`A PageCursor can be kept open to read multiple records before closing it`。**游标复用是性能设计：避免每条记录都重新定位页**。

`newRecord()` 的注释说明意图：`passing in record retrieved from newRecord() ... figure out ways to reduce number of record instances created`——把 record 实例的创建交给调用方，让调用方有机会复用对象。**这是「对象池化」的入口，虽然接口本身不强制池化**。

`RecordLoad` 枚举定义了四种读取强度，代码里用注释列出：`CHECK` 只判断是否 in use，不加载数据；`NORMAL` 同样判断，但对未使用记录抛 `InvalidRecordException`；`FORCE` 不管 in use 与否都加载全部内容；`ALWAYS` 类似 FORCE 但始终启用数据完整性检查。**「读多少」由调用方按场景选择，而不是一律读全量**。

`getRecordByCursor` 会「redirected to the correct page if needed」——游标在读取过程中可能被重定向到正确的页。`nextRecordByCursor` 则要求调用前游标已指向目标记录首字节，读完自动跨页。这两个方法分别服务「随机读」与「顺序扫描」。

`NodeStore` 是具体实现：`extends CommonAbstractStore<NodeRecord, NoStoreHeader>`，持有 `DynamicArrayStore dynamicLabelStore`。它的 `ensureHeavy` 检查 `NodeLabelsField.fieldPointsToDynamicRecordOfLabels(node.getLabelField())`，如果标签字段指向动态记录，就加载那些记录把节点变「重」。**light/heavy 的区分是 record store 的核心抽象：主记录只存常用字段，超出部分动态存储，按需加载**。`readOwnerFromDynamicLabelsRecord` 从动态记录的字节里读出 owner id——用 `header[2]` 得到 `requiredBits`，再用 `BitBuffer.bitsFromBytes(array).getLong(requiredBits)` 还原。

`PropertyStore` 的文件头注释是一张精美的位布局表。属性记录布局：`0: high bits (1 byte) / 1: next (4 bytes) / 5: prev (4 bytes) / 9: payload (32 bytes - 4 x 8 byte blocks)`。类型占据 payload 的位段 `type (0x0000_0000_0F00_0000)`，key 占 `key (0x0000_0000_00FF_FFFF)`。属性类型有 14 种：BOOL、BYTE、SHORT、CHAR、INT、LONG、FLOAT、DOUBLE、STRING REFERENCE、ARRAY REFERENCE、SHORT STRING、SHORT ARRAY、GEOMETRY、TEMPORAL。**每个 8 字节块里塞进「类型 + key + 值」，短字符串/数组 bitwise 打包跨块**。

## 怎么实现的

读取一条节点记录的路径是：调用方先 `newRecord()` 得到一个 `NodeRecord` 实例，打开 `PageCursor`（`openPageCursorForReading(id, cursorContext)`），然后 `getRecordByCursor(id, target, RecordLoad.NORMAL, cursor, memoryTracker)`。游标定位到 id 所在页的槽位，按 `RecordFormats.node()` 定义的格式解码字节到 target。如果只需要判断存在性，用 `RecordLoad.CHECK` 跳过 payload 解码。扫描场景用 `nextRecordByCursor` 顺序推进，游标跨页时自动重定向。

如果节点标签太多，主记录的 label field 存不下，`ensureHeavy` 会检查 `NodeLabelsField.fieldPointsToDynamicRecordOfLabels(...)`，用 `NodeLabelsField.firstDynamicLabelRecordId(...)` 找到第一条动态记录，加载后把节点标记为 heavy。**「轻记录」让常见的小节点保持单记录访问，「重记录」只在必要时付额外 I/O**。

属性的存储更紧凑。`PropertyRecord` 用 `next`/`prev` 形成双向链，因为一个实体的属性可能跨多条记录。每条记录 payload 是 4 个 8 字节块，每块按「类型 + 24 位 key + 值位」编码。短字符串（`SHORT STRING`）把编码标志、长度、payload 位打包进块，注释特别注明 `bits are densely packed, bytes torn across blocks`。超出短字符串长度的值存到动态 string store，通过 `STRING REFERENCE` 类型引用。

`PropertyBlock` 在读取时作为中间表示，`RecordPropertyCursor` 遍历属性链并解码成 `Value`。`PropertyStore` 注释还提到 `CYCLE_DETECTION_THRESHOLD`——用 `InconsistentDataReadException` 防止属性链成环导致死循环。

`RecordStore.updateRecord` 把记录写回页，接受 `IdUpdateListener` 回调通知 id 分配变化。`openPageCursorForWriting` 返回的游标用于写入。**读路径与写路径都用同一个游标抽象，但语义不同**。

## 关键取舍

**源码事实：** `RecordStore` 接口 Javadoc 明确两种读法（逐条 `getRecordByCursor` 与游标连续读），`RecordLoad` 有 CHECK/NORMAL/FORCE/ALWAYS 四档。`NodeStore.ensureHeavy` 用 `NodeLabelsField.fieldPointsToDynamicRecordOfLabels` 判断是否加载动态标签记录。`PropertyStore` 注释中的记录布局是 `high bits(1) / next(4) / prev(4) / payload(32)`，14 种属性类型，`SHORT STRING` 部分标注 `bits are densely packed, bytes torn across blocks`。

**架构推论：** 「调用方提供 target record」把对象生命周期交给上层，让批量扫描能复用实例——**分配策略与读取逻辑解耦**。

**架构推论：** 「四档 RecordLoad」让读取强度成为显式参数——**「读多少」是调用方的决策，不是存储层的猜测**。

**架构推论：** 「light/heavy 二分」让常见节点保持单记录访问——**可变长数据不应拖慢定长主键路径**。

**架构推论：** 「属性位布局与跨块打包」把空间效率推到极致——**位级编码的代价是格式复杂度上升**。

**而有一处主核明显更强：** Neo4j 的属性记录用 14 种类型 + 位段打包，格式紧凑但解读复杂；主核 `engine/db/` 的 `storage/heap.c` 用带类型标记的元组槽 + `catalog` 类型定义，类型信息在 schema 层集中管理。**对 agent 工程而言，「格式紧凑」与「schema 可解释」需要权衡：把类型定义分散在位布局里，会让工具链难以自动解析**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/record-storage-engine/.../store/RecordStore.java` | `RecordStore` | 泛型记录存储接口与四档读取 |
| `community/record-storage-engine/.../store/NodeStore.java` | `NodeStore` | 节点记录与动态标签加载 |
| `community/record-storage-engine/.../store/PropertyStore.java` | `PropertyStore` | 属性链的位布局编码 |

## 参考

- [Neo4j 存储引擎架构](https://neo4j.com/docs/operations-manual/current/storage/)
- [Neo4j 源码：record-storage-engine](https://github.com/neo4j/neo4j/tree/2026.10/community/record-storage-engine)
- [Neo4j 存储格式说明](https://neo4j.com/developer/kb/understanding-neo4j-storage-file-formats/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `storage/heap.c` 与 `catalog/catalog.c`，record store 给 agent 工程五条启示。

**「游标复用 + 调用方提供 target」对应主核的 `pager.c` 接口。** 主核的页访问也把缓冲区所有权交给调用方；Neo4j 的 `getRecordByCursor` 让上层决定 record 实例生命周期。**agent 处理批量数据时，应把缓冲区/实例的复用权交给调用方，而不是内部偷偷分配。**

**「四档读取强度」对应主核的 `record.c` 变长字段策略。** 主核区分定长前缀读取与全量读取；Neo4j 的 `RecordLoad` 把「读多少」显式化。**agent 查询外部状态时，也应提供「只看存在性 / 看完整内容」两档，避免默认拉全量。**

**「light/heavy 二分」对应主核的 `heap.c` 元组槽设计。** 主核把变长字段放到单独区域，主页槽保持定长；Neo4j 的动态标签/属性存储同理。**agent 的记忆系统应把常用元数据放热路径、大对象放冷存储。**

**「位打包格式」对应主核的 WAL 位布局。** 主核也用位段编码类型与长度；Neo4j 的 14 种属性类型是同类设计。**但位打包降低了自描述性——agent 生成的中间格式要在紧凑与可解释之间权衡。**

**主核更强的一点：** 主核把类型定义集中在 `catalog/catalog.c`，格式解析能查 schema；Neo4j 的属性类型散落在位布局里。**「类型定义集中管理」让工具链能自动解析与校验，这是 agent 系统设计中间格式时更该对齐的目标。**
