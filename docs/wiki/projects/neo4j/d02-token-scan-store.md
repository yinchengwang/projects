---
project: neo4j
feature: token-scan-store
title: Token 扫描存储的位图分桶
page_type: feature
schema_version: 1
refs:
  - path: community/kernel/src/main/java/org/neo4j/kernel/impl/index/schema/TokenScanKey.java
    symbols: [TokenScanKey, tokenId, idRange, TokenScanLayout]
  - path: community/kernel/src/main/java/org/neo4j/kernel/impl/index/schema/TokenScanValue.java
    symbols: [TokenScanValue, RANGE_SIZE, TokenIndexValue, set]
---
## 一句话职责

把「标签/关系类型(token) → 拥有该 token 的实体 ID」压成 64 实体一组的位图桶，存进 GBPTree，让 label scan 用极低空间成本回答「哪些节点有这个标签」。

## 机制是什么

Neo4j 的 label scan store 不用为每个节点存一条索引记录，而是用位图分桶。`TokenScanKey` 的 Javadoc 说得很清楚：`each key consists of tokenId and entityIdRange, i.e. entityId/rangeSize, where each range is a small bit set of size TokenScanValue.RANGE_SIZE`。字段只有两个：`int tokenId` 与 `long idRange`。**key 是「token + 实体 ID 区间号」，value 是「该区间内哪些实体拥有此 token」的位集**。

`TokenScanValue` 是一个 64 位位集：`public class TokenScanValue implements TokenIndexValue<TokenScanValue>`，`RANGE_SIZE = Long.SIZE`，字段 `long bits`。`set(int index)` 用 `long mask = 1L << index; bits |= mask`，注释明确 `index=0 is the lowest index, index=63 the highest`。`add(TokenScanValue other)` 用 `bits |= other.bits` 做并集——**位运算让「合并两个范围的结果」几乎免费**。

`TokenScanLayout` 是 GBPTree 的 `Layout` 实现，Javadoc 给出完整语义：`Each keys is a combination of tokenId and entityIdRange (entityId/64)`，`Each value is a 64-bit bit set ... entityId = entityIdRange + bitOffset`。构造器 `super(true, Layout.namedIdentifier(IDENTIFIER_NAME, TokenScanValue.RANGE_SIZE), 0, 1)` 第一个参数 true 表示唯一键。`KEY_SIZE = Integer.BYTES /*tokenId*/ + 6 /*idRange*/`——**注意 idRange 只占了 6 字节，因为 Neo4j 的实体 ID 上限按 48 位设计**，加上 4 字节 tokenId 共 10 字节/键。`compare(o1, o2)` 先比 tokenId 再比 idRange，保证同一 token 的范围在树中连续。

`valueSize` 返回 `RANGE_SIZE_BYTES = Long.BYTES = 8`。也就是说，**每个 key 10 字节 + value 8 字节，覆盖最多 64 个实体**——平均每个实体不到 0.3 字节，比逐实体索引记录紧凑得多。

`TokenScanKey.clear()` 设 `set(-1, -1)`，作为「未初始化」哨兵。`set` 方法返回 this 便于链式调用。这些细节让 key 对象可以被复用而不产生垃圾。

## 怎么实现的

写入时，事务把新增的 (tokenId, entityId) 交给 token scan writer。writer 计算 `idRange = entityId / 64` 与 `bitOffset = entityId % 64`，在 GBPTree 中查找 key `(tokenId, idRange)`，取出 `TokenScanValue`，调用 `set(bitOffset)` 置位，再写回。删除则清位。因为 `TokenScanLayout.compare` 按 tokenId 然后 idRange 排序，同一 token 的所有范围在 B+tree 中连续，扫描某标签只需范围扫描。

读取时，`AllEntriesTokenScanReader`（接口）提供遍历接口，`TokenScanValueIndexProgressor` 把位集展开成实体 ID 流：对每个 value 的 64 位逐位检查，`entityId = idRange * 64 + bitOffset`。`NativeAllEntriesTokenScanReader` 是原生实现。**「位图在存储层压缩、在读取层展开」让磁盘占用与查询灵活性兼得**。

`TokenScanValue` 的 `add` 与 `remove` 方法支持批量合并：事务内对同一范围多次置位可以先在内存聚合再写树，减少写放大。`TokenIndexValue` 接口统一了 `TokenScanValue` 与 `TokenScanDocument`（一致性检查用的文档表示）的操作。

`TokenScanLayout` 构造器里的 `Layout.namedIdentifier(IDENTIFIER_NAME, RANGE_SIZE)` 用 `"LSL"` 作为标识符——这是「Label Scan Layout」的缩写，用于 GBPTree 打开时校验元数据匹配。

## 关键取舍

**源码事实：** `TokenScanKey` 只有 `tokenId` 与 `idRange` 两个字段，Javadoc 注明 `entityId/rangeSize`。`TokenScanValue.RANGE_SIZE = Long.SIZE`，`set(index)` 用 `1L << index`，`add` 用 `bits |= other.bits`。`TokenScanLayout.KEY_SIZE = Integer.BYTES + 6`（6 字节 idRange），`compare` 先 tokenId 再 idRange，`identifier` 名为 `LSL`。

**架构推论：** 「64 实体一位」把 label scan 的空间成本压缩到约 0.28 字节/实体——**位图分桶是低基数属性的最优编码**。

**架构推论：** 「key 按 token+range 排序」让某标签的扫描变成连续范围读——**排序顺序决定访问局部性**。

**架构推论：** 「6 字节 idRange」说明实体 ID 上限被编码进存储格式——**格式设计要预留 ID 空间边界**。

**架构推论：** 「value 的 add/remove 位运算」让事务内批量更新可先在内存合并——**减少写放大从表示方式开始**。

**而有一处主核明显更强：** Neo4j 的 token scan 位图编码紧凑但依赖 `entityId/64` 的均匀分桶，稀疏标签仍占整桶；主核 `engine/db/` 的 `graph/` 模态用邻接表加 `catalog` 中的 label 映射，稀疏场景更省空间且 label 元数据可读。**对 agent 工程而言，「位图压缩」与「元数据可解释」要按数据分布权衡**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/kernel/.../index/schema/TokenScanKey.java` | `TokenScanKey` | tokenId + idRange 组合键 |
| `community/kernel/.../index/schema/TokenScanValue.java` | `TokenScanValue` | 64 位实体位集与位运算 |
| `community/kernel/.../index/schema/TokenScanLayout.java` | `TokenScanLayout` | GBPTree 的布局与排序策略 |

## 参考

- [Neo4j 索引文档：Label 与 token 扫描](https://neo4j.com/docs/cypher-manual/current/indexes/)
- [Neo4j 源码：kernel index schema](https://github.com/neo4j/neo4j/tree/2026.10/community/kernel/src/main/java/org/neo4j/kernel/impl/index/schema)
- [位图索引概念](https://en.wikipedia.org/wiki/Bitmap_index)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `graph/` 模态与 `catalog/catalog.c`，token scan 给 agent 工程五条启示。

**「位图分桶」对应主核的邻接表存储。** 主核用邻接表表达图关系、用 catalog 存 label 元数据；Neo4j 用 64 位桶压实体集合。**agent 的记忆索引若面对低基数标签，位图比逐条记录更省空间。**

**「排序决定局部性」对应主核的 B-tree key 设计。** 主核 `index/btree.c` 的 key 顺序决定范围扫描效率；Neo4j 的 `compare` 先 tokenId 再 idRange。**agent 设计向量/关键词索引时，也要让「常一起查的维度」在 key 中相邻。**

**「ID 上限编入格式」对应主核的 xid 显式传参纪律。** 主核显式管理 ID 以避免隐藏假设；Neo4j 的 6 字节 idRange 假设实体 ID 不超过 48 位。**agent 系统要显式声明 ID 空间上限，避免格式溢出。**

**「位运算批量合并」对应主核 `storage/batch.c` 的批处理。** 主核用批处理减少单次操作开销；Neo4j 的 `TokenScanValue.add` 让事务内多次置位先合并。**agent 批量更新上下文时，也应先聚合再落盘。**

**主核更强的一点：** 主核的 label 元数据集中在 catalog、可读可查；Neo4j 的位图紧凑但稀疏标签仍占整桶、且元数据隐含在位布局中。**agent 应在「存储紧凑」与「元数据可解释」之间按规模选择，别一味追求压缩。**
