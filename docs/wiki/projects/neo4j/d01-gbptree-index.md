---
project: neo4j
feature: gbptree-index
title: GBPTree 与 crab latching 并发控制
page_type: feature
schema_version: 1
refs:
  - path: community/index/src/main/java/org/neo4j/index/internal/gbptree/GBPTree.java
    symbols: [GBPTree, MultiRootGBPTree, seek, writer]
  - path: community/index/src/main/java/org/neo4j/index/internal/gbptree/InternalTreeLogic.java
    symbols: [InternalTreeLogic, insert, remove, search]
  - path: community/index/src/main/java/org/neo4j/index/internal/gbptree/LatchCrabbingCoordination.java
    symbols: [LatchCrabbingCoordination, pessimistic, acquireRead, acquireWrite]
---
## 一句话职责

实现可崩溃恢复的 B+tree 索引：用 generation-safe 指针保证页结构一致性，用乐观/悲观两级 crab latching 让.writer 在分裂/合并时安全更新，同时允许并发读。

## 机制是什么

GBPTree 是 Neo4j 的通用 B+tree 实现（`community/index` 模块），被标签扫描、属性索引等复用。`GBPTree` 类本身很薄——Javadoc 说它 `Merely a convenience for a single-root MultiRootGBPTree`。它继承 `MultiRootGBPTree<SingleRoot, KEY, VALUE>` 并实现 `DataTree<KEY, VALUE>`。**真正的树逻辑在 `InternalTreeLogic`，真正的并发控制在 `LatchCrabbingCoordination`，GBPTree 只是单根场景的门面**。

`GBPTree` 注释提到一个特殊写模式：`writer(int, CursorContext)` 传入 `DataTree.W_BATCHED_SINGLE_THREADED` 时对连续插入更高效，但 `The single writer cannot co-exist with other parallel writers`。**批量导入场景用独占写者换取吞吐，常规场景用并发写者**。

`InternalTreeLogic` 的 Javadoc 详细描述叶分裂的五步：1) 申请新页 id R；2) 把右半 key/value 拷到 R 并设置 key count；3) 把 L 的右兄弟指向 R；4) 更新 L 的 key count；5) 在 L 写入新 key/value。**这五步顺序保证了并发读者在任意中间状态都不会看到不一致**——注释用两个 SCENARIO 图解说明读者如何「忽略已经看过的低 key」来补偿分裂过程中的重复观察。`DEFAULT_SPLIT_RATIO = 0.5` 定义默认分裂比例。

它静态导入了 `KeySearch.childPositionOf`、`isHit`、`positionOf`、`Overflow.YES/NO_NEED_DEFRAG`、`StructurePropagation.BUBBLE/REPLACE`、`ValueMerger.MERGE...`——**搜索、溢出判断、结构传播、值合并是四个可独立演进的组件**。

`LatchCrabbingCoordination` 的注释是其价值所在：`The locking scheme is a variant of what is known as "Better Latch Crabbing" and consists of an optimistic and a pessimistic mode`。乐观模式一路用 `acquireRead()` 到叶子，在叶子升级为写闩；如果遇到不安全操作（split/merge），尝试乐观升级父节点写闩，失败就释放所有闩并切换到悲观模式。悲观模式一路用 `acquireWrite()` 下行，允许分裂/合并。**这是「乐观路径快、冲突时退回保守路径」的经典模式**。

注释里还有一句关键限制：动态大小 key 下，`minimal splitter` 在真正操作前无法确定大小，因此父节点闩锁不能提前释放——**键的变长性直接增加了并发控制的复杂度**。`DEFAULT_RESET_FREQUENCY = 20` 表示每 20 次操作重置一次状态。`pessimistic` 布尔字段标记当前模式。

`KeySearch` 提供 `search`、`childPositionOf`、`isHit` 等静态方法，把「在页内定位 key」的二分查找抽成独立类。`Layout<KEY, VALUE>` 定义 key/value 的序列化与比较逻辑。**GBPTree 是「机制」，Layout 是「策略」，两者解耦**。

## 怎么实现的

一次插入的流程：调用 `GBPTree.writer(...)` 得到 `Writer`，写者内部通过 `LatchCrabbingCoordination` 管理闩锁。从根开始，`KeySearch.childPositionOf` 找到应下降的子节点位置，乐观模式用读闩逐层下降。到叶子后尝试 `acquireWrite()` 升级叶闩；`InternalTreeLogic.insert` 执行插入。

如果叶子溢出（`Overflow.YES`），需要分裂。写者尝试乐观升级父节点闩锁；成功则执行分裂五步——申请新页、拷贝右半、链接右兄弟、更新 key count、写入新 key，再通过 `StructurePropagation.BUBBLE` 把分裂键冒泡到父节点。如果父节点闩锁升级失败（其它写者持有读闩），释放所有闩，置 `pessimistic = true`，从根重新开始，这次一路 `acquireWrite()` 下行，保证分裂/合并能安全完成。

删除走对称路径，`InternalTreeLogic.remove` 处理下溢（`leafUnderflowThreshold`），必要时合并节点并传播结构变化。`StructurePropagation.REPLACE/UPDATE_LEFT_CHILD/UPDATE_MID_CHILD/UPDATE_RIGHT_CHILD` 枚举覆盖了父节点更新的各种情形。

搜索路径不涉及闩锁协调，直接 `GBPTree.seek` 从根下降，`KeySearch` 在每页内二分定位，叶子命中则通过 layout 解码 value。generation-safe 指针（`GenerationSafePointerPair`）让读页时能检测页是否被并发改写，必要时重试。

`MultiRootGBPTree` 支持多根（例如索引的一个 root per partition），`SingleRoot` 是其退化形式。Header 存元数据，`RecoveryCleanupWorkCollector` 在崩溃后回收未完成的 freed 页。

## 关键取舍

**源码事实：** `GBPTree extends MultiRootGBPTree<SingleRoot, KEY, VALUE>`，注释提到 `W_BATCHED_SINGLE_THREADED` 独占写模式。`InternalTreeLogic` 注释列出叶分裂五步与两个并发读者 SCENARIO，`DEFAULT_SPLIT_RATIO = 0.5`。`LatchCrabbingCoordination` 注释定义乐观/悲观双模式：`Optimistic mode uses acquireRead() all the way down to leaf`，失败则 `flip to pessimistic mode`。动态 key 场景因无法预知 splitter 大小而不能提前释放父闩。

**架构推论：** 「乐观快路径 + 悲观保守路径」让常见插入低成本、冲突场景仍正确——**并发控制按冲突概率分层**。

**架构推论：** 「分裂五步的明确顺序」让并发读者无需阻塞——**写操作的步骤顺序本身就是并发协议的一部分**。

**架构推论：** 「树机制与 Layout 策略解耦」让同一 B+tree 服务多种索引——**机制复用来自策略参数化**。

**架构推论：** 「变长 key 削弱闩锁优化」说明数据特性会反向限制并发算法——**不能脱离 key 分布谈性能**。

**而有一处主核明显更强：** Neo4j 的 B+tree 用 generation-safe 指针与闩锁协调实现崩溃安全，复杂度高；主核 `engine/db/` 的 `index/btree.c` 以进程内 B-tree 为主，页级一致性由 `pager.c` 统一保证。**对 agent 工程而言，「把一致性下沉到统一页层」比「每个索引自己实现 generation 机制」更能减少重复与 bug**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/index/.../gbptree/GBPTree.java` | `GBPTree` | 单根 B+tree 门面与批量写模式 |
| `community/index/.../gbptree/InternalTreeLogic.java` | `InternalTreeLogic` | 插入/删除/搜索与分裂五步 |
| `community/index/.../gbptree/LatchCrabbingCoordination.java` | `LatchCrabbingCoordination` | 乐观/悲观 crab latching |

## 参考

- [Neo4j GBPTree 源码](https://github.com/neo4j/neo4j/tree/2026.10/community/index/src/main/java/org/neo4j/index/internal/gbptree)
- [B+tree 维基百科](https://en.wikipedia.org/wiki/B%2Btree)
- [Neo4j 索引文档](https://neo4j.com/docs/cypher-manual/current/indexes/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `index/btree.c` 与 `storage/pager.c`，GBPTree 给 agent 工程五条启示。

**「乐观快路径 + 悲观保守路径」对应主核的 latch 纪律。** 主核用成对 `latch_lock()` / `latch_unlock()` 保护结构；Neo4j 按冲突概率在乐观/悲观间切换。**agent 并发访问共享记忆时，应先尝试无锁读、冲突再退回加锁。**

**「写步骤顺序即并发协议」对应主核的 xid 显式传参。** 主核要求 xid 显式传递以避免藏进共享对象；Neo4j 的分裂五步顺序保证读者一致。**agent 多步写入要设计明确的顺序协议，让并发读能安全补偿。**

**「机制与策略解耦」对应主核的 `index_am.h` 抽象。** 主核用 AM 接口让同一套查询走不同索引实现；Neo4j 的 GBPTree + Layout 同理。**agent 应把「算法骨架」与「领域策略」分开，便于复用。**

**「变长 key 限制并发优化」对应主核的变长字段处理。** 主核 `record.c` 对变长字段有专门策略；Neo4j 因 key 变长而无法提前释放父闩。**agent 设计中要注意数据特性会反向约束算法选择。**

**主核更强的一点：** 主核把页级一致性收敛在 `pager.c` 一处，索引层无需自实现 generation 机制；Neo4j 的 GBPTree 需要 generation-safe 指针与闩锁协调。**「一致性机制集中化」能减少 agent 系统里各模块重复实现同步逻辑的负担。**
