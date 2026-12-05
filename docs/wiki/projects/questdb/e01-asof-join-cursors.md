---
project: questdb
feature: asof-join-cursors
title: ASOF JOIN 的多种游标
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/griffin/SqlHints.java
    symbols: [SqlHints, hasAsOfDenseHint, hasAsOfLinearHint, hasAsOfIndexHint, ASOF_DENSE_HINT]
  - path: core/src/main/java/io/questdb/griffin/engine/join/AbstractAsOfJoinFastRecordCursor.java
    symbols: [AbstractAsOfJoinFastRecordCursor, lookaheadTimestamp, nextSlave, scaleTimestamp, linearScan]
  - path: core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinFastRecordCursorFactory.java
    symbols: [AsOfJoinFastRecordCursorFactory, AsOfJoinKeyedFastRecordCursor, toleranceInterval]
  - path: core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinRecordCursorFactory.java
    symbols: [AsOfJoinRecordCursorFactory, mapEvacuationThreshold, slaveValueTimestampIndex]
  - path: core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinLightRecordCursorFactory.java
    symbols: [AsOfJoinLightRecordCursorFactory, MapFactory]
---
## 一句话职责

ASOF JOIN 的语义是「主表每一行，去从表里找时间戳不大于它的最后一行」。这句话听起来只有一个算法，但 QuestDB 为它写了**十余个游标工厂**：`AsOfJoinFast`、`AsOfJoinIndexed`、`AsOfJoinDense`、`AsOfJoinDenseSingleSymbol`、`AsOfJoinLight`、`AsOfJoinLightNoKey`、`AsOfJoinNoKeyFast`、`AsOfJoinMemoized`、`AsOfJoinRecordCursorFactory`（通用哈希版）以及各自的 `Filtered` 变体。选择发生在 `SqlCodeGenerator.generateJoinAsof` 里，依据是「从表是否支持 `TimeFrameCursor`、join 键是不是单个 symbol、有没有 `asof_dense` / `asof_index` / `asof_linear` hint、从表该列有没有索引」。它不负责 join 顺序优化（那是 `SqlOptimiser`），也不负责区间裁剪。它回答的问题是：**「给定主从两表的时间戳与键，用哪条路径找那一行最划算」。**

## 机制是什么

**所有 fast 变体共享一个抽象基类。** `AbstractAsOfJoinFastRecordCursor` 的注释是「Abstract base class for ASOF join record cursors with fast path optimization」。它持有 `lookaheadTimestamp`（线性扫描里「已经看到多远」）、`slaveFrameIndex` / `slaveFrameRow`（从表当前位置）、`isSlaveOpenPending`，并实现了一套 `nextSlave(masterTimestamp)`：若帧已打开且帧号未变，先做一小段线性扫描；否则判断该向前还是向后切帧。`linearScan(masterTimestamp)` 里有 `final long scanHi = Math.min(slaveFrameRow + lookahead, slaveTimeFrame.getRowHi())`——`lookahead` 就是「盲扫多少行」的预算。

**时间戳要按精度缩放后再比较，不能直接比。** `scaleTimestamp(timestamp, scale)` 是 `AbstractAsOfJoinFastRecordCursor` 的静态方法，javadoc 写明「scale 恒为正，溢出时钳到 `Long.MAX_VALUE` / `Long.MIN_VALUE`」。这解决了主表纳秒、从表微秒这类异构精度：`AsOfJoinIndexedRecordCursorFactory` 里的注释举了例子「master 1500ns -> slave 1us」，并且用 `Math.floorDiv(masterTimestamp, slaveTimestampScale)` 在索引里定位——**必须 floor 而不是截断**，否则会多跨一个单位。

**「短路」是一个独立的接口。** `SymbolShortCircuit` 的 javadoc：「Detects master rows whose join keys the slave symbol tables lack」——当从表的某列根本没有这个 symbol 时（查它的 int→symbol 映射就知道），**根本不用去搜从表**，直接返回「无匹配」。它的生命周期写得很清楚：游标先 `setMemoryTracker`，再 `reopen()` 分配原生内存，然后 `of(slaveCursor)` 绑定从游标，关闭时 `close()` 释放；`reopen` 在 `adopt` 之前调用的理由是「分配失败时游标仍归调用方释放」。

**hint 就是策略选择器。** `SqlHints` 里 `ASOF_DENSE_HINT = "asof_dense"`、`ASOF_LINEAR_HINT = "asof_linear"`，配套 `hasAsOfDenseHint` / `hasAsOfLinearHint` / `hasAsOfIndexHint`，都带 `tableNameA` / `tableNameB` 参数——即 hint 是按「这一对表」作用的，不是全局开关。

**通用版与 fast 版的区别在「要不要哈希表」。** `AsOfJoinRecordCursorFactory` 那条路要建 `Map`（`MapFactory.createUnorderedMap`）来把从表的键映射到「最后一行」，参数里有 `mapEvacuationThreshold`（逃逸阈值）与 `slaveValueTimestampIndex`；`AsOfJoinLightRecordCursorFactory` 也建 `MapFactory.createUnorderedMap` 但只存键→行号。而 fast 系列不建表，靠 `TimeFrameCursor` 在有序时间帧上双向定位。

**tolerance 是 ASOF 的第二个谓词。** `generateJoinAsof` 开头就 `long toleranceInterval = tolerance(slaveModel, masterMetadata.getTimestampType(), slaveMetadata.getTimestampType())`，之后把 `toleranceInterval` 传进几乎所有工厂。语义上它限制「允许回溯多远」：超过就当作无匹配。`AsOfJoinRecordCursorFactory` 甚至为它准备了第二张表：`joinKeyMapB` 只在 `toleranceInterval != Numbers.LONG_NULL` 时才创建，注释说「只有设置了 TOLERANCE_INTERVAL 才会执行 evacuations」。

## 怎么实现的

**选择逻辑是一条显式的优先级链。** `generateJoinAsof` 的顺序是：
1. `fullFatJoins || !slave.recordCursorSupportsRandomAccess()` → `createFullFatJoin(..., CREATE_FULL_FAT_AS_OF_JOIN, ...)`（最慢但通用）；
2. `isKeyedTemporalJoin(...)` 且非 `asof_linear` hint 且 `slave.supportsTimeFrameCursor()`：
   - `asof_dense` hint → 单 symbol 走 `AsOfJoinDenseSingleSymbolRecordCursorFactory`，否则 `AsOfJoinDenseRecordCursorFactory`；
   - 单 symbol join 且 `asof_index` hint 且 `slaveMetadata.isColumnIndexed(slaveSymbolColumnIndex)` → `AsOfJoinIndexedRecordCursorFactory`；
   - `asof_memoized` / `asof_memoized_driveby` hint → `AsOfJoinMemoizedRecordCursorFactory`；
   - 否则 `AsOfJoinFastRecordCursorFactory`（`Filtered` 变体用于带从表过滤的情形）；
3. 兜底：`AsOfJoinLightRecordCursorFactory`、`AsOfJoinLightNoKeyRecordCursorFactory`；
4. 无键情形：`AsOfJoinNoKeyFastRecordCursorFactory` / `FilteredAsOfJoinNoKeyFastRecordCursorFactory`，注释说明「用户可以用 `asof_linear_search` hint 关掉这条最优路径」。

**`AsOfJoinFastRecordCursorFactory` 的构造就体现「双 sink」。** 它建两个 `SingleRecordSink`（主表键、从表键），共享 `maxSinkTargetHeapSize = getSqlHashJoinValuePageSize() * getSqlHashJoinValueMaxPages()` 这个上限；`lookahead` 来自 `configuration.getSqlAsOfJoinLookAhead()`。也就是说「盲扫多少行」是可配置参数，不是硬编码。

**indexed 版真的走 bitmap 索引。** `AsOfJoinIndexedRecordCursorFactory` 的注释说「uses the bitmap index to quickly find matching symbol values instead of linear scanning through time-ordered records」；实现里对每一帧 `slaveTimeFrameCursor.getIndexReaderForCurrentFrame(slaveSymbolColumnIndex, IndexReader.DIR_BACKWARD)` 拿一个**反向**索引读器，再 `rowMax = Rows.toLocalRowID(slaveRecB.getRowId())` 从当前位置往前找。反向读正是 ASOF「找不大于」的天然方向。

**memoized 版把「上一次找到的位置」缓存起来。** `AsOfJoinMemoizedRecordCursorFactory` 的类注释列了三条机制：复用缓存位置、**延长有效期**、以及「Drive-By Caching」——「在为目标 symbol 扫描时，顺手把它遇到的所有其他 symbol 也缓存起来」，于是「再去找一个未缓存的 symbol 时可以直接跳过整段」。这是典型的「一次扫描多条收益」。

**dense 版用两张表分别记录正扫与反扫的落点。** `AsOfJoinDenseRecordCursorFactory` 建 `fwdScanKeyToRowId` 与 `bwdScanKeyToRowId` 两张 `Map`，注释说明「主键在多处出现时」两端各存一个位置，从而避免每次从头找。

**README 里那条「ASOF 的快速路径需要从表按时间戳有序」是隐含前提。** `assert slaveFactory.supportsTimeFrameCursor()` 在 `AsOfJoinFast` 与 `AsOfJoinIndexed` 里都出现——`TimeFrameCursor` 的存在就等价于「从表能按时间帧随机定位」。不支持时只能退回 `createFullFatJoin`。

## 关键取舍

**源码事实：** `generateJoinAsof` 的第一道分支是 `fullFatJoins || !slave.recordCursorSupportsRandomAccess()`，最后一档兜底是 `AsOfJoinLightRecordCursorFactory`；`asof_dense` / `asof_linear` / `asof_index` / `asof_memoized` 四类 hint 按「表对」生效；`AbstractAsOfJoinFastRecordCursor.linearScan` 的扫描上界是 `slaveFrameRow + lookahead` 且 `lookahead` 来自 `getSqlAsOfJoinLookAhead()`；`AsOfJoinRecordCursorFactory` 的第二张表 `joinKeyMapB` 只在 `toleranceInterval != Numbers.LONG_NULL` 时创建；`scaleTimestamp` 明确处理溢出钳位。

**架构推论：**
- **十余个实现换来的是一条「按数据形状选策略」的梯度。** 时序 join 的数据形状差异极大（单 symbol / 多 symbol / 有索引 / 无索引 / 有容差 / 有过滤），一个实现无法同时最优。代价是选择链本身成了复杂度来源——加一个策略要改 `generateJoinAsof` 的 if 链。
- **hint 按「表对」而不是全局，是对的。** 同一个查询里可能有多对 ASOF，各对形状不同；全局 hint 会强迫所有对走同一策略。
- **lookahead 这个旋钮揭示了「线性盲扫 vs 二分」的取舍。** 盲扫在数据密集时极快（顺着读就行），在稀疏时会白读；`lookahead` 让用户能按数据密度调。
- **tolerance 需要第二张表，说明「有界回溯」不是免费的。** 一旦允许回溯失败，就必须记住「这个键在容差内的最后位置」，否则每次都要重扫。
- **短路接口把「键不存在」这条最常见的空匹配变成 O(1)。** 这在 symbol 列基数远大于实际匹配集的场景里收益巨大。

**而有一处主核明显更强：** 主核 `engine/db/src/modalities/ts/` 的时间序列模态建立在**通用 B+Tree 索引 + MVCC** 上：`index/btree_cursor.c` 提供有序游标，于是「不大于某时间戳的最后一行」是一次 `btree_search` 加一次回退，语义由索引保证，不需要为每种数据形状写一个专用游标；`query/exec.c` 的 join 是统一算子，ASOF 只是其中一种连接条件。QuestDB 的十余个工厂每个都要自己维护 `slaveFrameIndex` / `slaveFrameRow` / `lookaheadTimestamp` 这套状态机，**状态逻辑重复了十余份**，任何一处边界处理（跨帧、精度缩放、容差越界）写错都是独立的 bug。主核还不需要「`TimeFrameCursor` 才能走快路径」这个前提——B+Tree 对任意有序索引都成立。此外主核的 `exec_cost.c` 能在多个访问路径间比较成本，而 QuestDB 的选择链是纯规则的，选错了只能靠 hint 手动纠正。

## 源码落点

- `core/src/main/java/io/questdb/griffin/SqlHints.java` —— `ASOF_DENSE_HINT = "asof_dense"`、`ASOF_LINEAR_HINT = "asof_linear"`、`hasAsOfDenseHint` / `hasAsOfLinearHint` / `hasAsOfIndexHint` / `hasAsOfMemoizedHint` / `hasAsOfMemoizedDrivebyHint` 全部带 `(model, tableNameA, tableNameB)` 三参、`hasHintWithParams`。
- `core/src/main/java/io/questdb/griffin/engine/join/AbstractAsOfJoinFastRecordCursor.java` —— `columnSplit` / `lookahead` / `lookaheadTimestamp` / `slaveFrameIndex` / `slaveFrameRow` / `isSlaveOpenPending`、`linearScan` 的 `scanHi = Math.min(slaveFrameRow + lookahead, getRowHi())`、`nextSlave` 的正反向切帧、`binarySearchScanDown` 里「要找最后一个 ≤ v 的行，而原 C 代码找第一个 > v」这条差异注释、`scaleTimestamp` 的溢出钳位。
- `core/src/main/java/io/questdb/griffin/engine/join/SymbolShortCircuit.java` —— `isShortCircuit(Record)`、`of(TimeFrameCursor)`、`reopen()` / `setMemoryTracker` / `close()` 的生命周期 javadoc。
- `core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinFastRecordCursorFactory.java` —— `getSqlAsOfJoinLookAhead()`、`getSqlHashJoinValuePageSize() * getSqlHashJoinValueMaxPages()` 的堆上限、两个 `SingleRecordSink`、`assert slaveFactory.supportsTimeFrameCursor()`。
- `core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinRecordCursorFactory.java` —— `mapEvacuationThreshold`、`slaveValueTimestampIndex`、`joinKeyMapA` / `joinKeyMapB` 与「只有设了 TOLERANCE_INTERVAL 才建第二张表」的注释。
- `core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinDenseRecordCursorFactory.java` 与 `...FactoryBase.java` —— `fwdScanKeyToRowId` / `bwdScanKeyToRowId` 两张 `Map`、`AsOfJoinDenseSingleSymbolRecordCursorFactory` 的单 symbol 分支。
- `core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinIndexedRecordCursorFactory.java` —— 类注释「uses the bitmap index ... instead of linear scanning」、`getIndexReaderForCurrentFrame(slaveSymbolColumnIndex, IndexReader.DIR_BACKWARD)`、`Math.floorDiv(masterTimestamp, slaveTimestampScale)`。
- `core/src/main/java/io/questdb/griffin/engine/join/AsOfJoinMemoizedRecordCursorFactory.java` —— 类注释里「Validity Period Extension」与「Drive-By Caching」两条机制。
- `core/src/main/java/io/questdb/griffin/SqlCodeGenerator.java` —— `generateJoinAsof` 的优先级链（`fullFatJoins` → `isKeyedTemporalJoin` → dense / indexed / memoized → fast / filtered → light）、`createFullFatJoin(..., CREATE_FULL_FAT_AS_OF_JOIN, ...)`、`toleranceInterval = tolerance(...)`。

## 参考

- [QuestDB 官方文档：ASOF JOIN](https://questdb.com/docs/reference/sql/join/#asof-join)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：ASOF 性能提示与 hint](https://questdb.com/docs/concept/sql-extensions/)

## 与主核 / AI 的关系

主核用 B+Tree 游标 + 统一 join 算子，QuestDB 为 ASOF 写了十余个专用游标。这个对照给 agent 五条工程启示：

1. **「一个算子 + 通用索引」比「N 个专用算子」更耐维护。** QuestDB 的每个 fast 游标都要自己维护帧号、帧内行、lookahead 三件状态，边界处理因此重复十余份。主核 `index/btree_cursor.c` 的有序游标让「找 ≤ 目标值的最后一行」变成一次搜索加一次回退。给主核加时序算子时，优先复用索引游标而不是新写扫描器。
2. **策略选择要用「可判定条件 + 优先级链」，并保留兜底。** `generateJoinAsof` 第一档是 `!supportsTimeFrameCursor()` → full fat，这是正确性兜底；其余才是性能选择。任何优化链都必须有这样一档，否则新数据形状会直接失败。
3. **异构时间精度比较必须 floor 而非截断，且要有溢出钳位。** `Math.floorDiv` 与 `scaleTimestamp` 的 `Long.MAX_VALUE` / `Long.MIN_VALUE` 钳位是两个独立的正确性要点。主核若支持多种时间精度，同样需要一处集中实现，不能每个算子各写一遍。
4. **hint 要按「对象对」而不是全局。** `hasAsOfDenseHint(model, tableNameA, tableNameB)` 让同一个查询里不同 join 对能走不同策略。主核的 `query/exec_cost.c` 若引入 hint，作用域设计应当一开始就按「算子实例」而非「会话」。
5. **「键根本不存在」值得一个 O(1) 短路接口。** `SymbolShortCircuit` 只用一个 `isShortCircuit(Record)` 方法就把最多次数的空匹配变成零成本，且它的生命周期（`setMemoryTracker` → `reopen` → `of` → `close`）被写成了明确契约。主核里任何「查一个不可能命中的键」的路径都应当先问一次「这个键存在吗」。
