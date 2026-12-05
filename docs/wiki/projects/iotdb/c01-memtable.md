---
project: iotdb
feature: memtable
title: 内存表与 TsFileProcessor
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/TsFileProcessor.java
    symbols: [TsFileProcessor, shouldFlush, flushOneMemTable]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/AbstractMemTable.java
    symbols: [AbstractMemTable, IMemTable]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/PrimitiveMemTable.java
    symbols: [PrimitiveMemTable]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/WritableMemChunk.java
    symbols: [WritableMemChunk]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/AlignedWritableMemChunk.java
    symbols: [AlignedWritableMemChunk]
---
## 一句话职责

内存表是「写入数据在变成文件之前住的地方」，`TsFileProcessor` 是它的宿主与生命周期管理者：哪张 memtable 正在写、哪张正在刷、什么时候该换一张、什么时候该把文件关掉。`IMemTable` 定义「一张内存表能做什么」，`PrimitiveMemTable` 是唯一的生产实现，数据按 `IDeviceID -> IWritableMemChunkGroup -> IWritableMemChunk` 三层下钻，最底层是 TsFile 的 `TVList`（对齐模型用 `AlignedTVList`）。

## 机制是什么

**`AbstractMemTable` 的字段是一份内存账本。** 除了 `Map<IDeviceID, IWritableMemChunkGroup> memTableMap`，还有：`public static final AtomicLong memTableIdCounter`（注释：每个 memtable 有唯一 int 标识，在恢复 WAL 时初始化）、`FIXED_SERIALIZED_SIZE = Byte.BYTES + 2 * Integer.BYTES + 6 * Long.BYTES`、`boolean shouldFlush` 与 `volatile FlushStatus flushStatus`（初值 `FlushStatus.WORKING`）、`long memSize`（注释明确「包含 TEXT 值」）、`seriesNumber`、`totalPointsNum`、`totalValueCount`、`nullValueCount`、`totalPointsNumThreshold`、`maxPlanIndex` / `minPlanIndex`。

更关键的是**四块独立内存配额**：`arrayMemoryBlock`、`binaryMemoryBlock`、`structureMemoryBlock`、`recoveredMemoryBlock`，全部是 `WriteMemoryBlock`，构造名形如 `MemTable[<id>].Arrays`，分类枚举是 `WriteMemoryBlock.Category.MEMTABLE_ARRAY / MEMTABLE_BINARY / MEMTABLE_STRUCTURE / MEMTABLE_RECOVERED`。数组、文本、结构、恢复四类内存分开记账，意味着「文本写爆了」能和「指针数组写爆了」区分开。

**`release()` 的注释承认了归还不等于可回收。** 方法里先遍历 `memTableMap` 逐个 `entry.getValue().release()`，再摘掉 `residentSeriesCounter`，然后关掉四个 memory block；注释写着：保留既有的写侧归还点，查询持有的 TVList 与数组池仍各自持有资源所有权，**这不是一次堆存活的测量**。

**两种 chunk 对应两种数据模型。** `WritableMemChunk` 是「非对齐」：一个 `IMeasurementSchema`、一个 `TVList list`、一个 `List<TVList> sortedList` + `sortedRowCount`、一个 `TypeServices.TVListObjectWriter rowWriter`、以及 `TVLIST_SORT_THRESHOLD = CONFIG.getTvListSortThreshold()`。注释提示：flush 时用 `AbstractWritableMemChunk.workingListForFlush` 而不是这里的 list。`AlignedWritableMemChunk` 是「对齐」：`Map<String, Integer> measurementIndexMap`、`List<TSDataType> dataTypes`、`List<IMeasurementSchema> schemaList`、一个 `AlignedTVList list` 与它的 sorted 副本 —— 对齐模型把所有测量放进同一张时间轴，所以用「测量 -> 列下标」的映射代替每测量一个 list。

**`PrimitiveMemTable` 有四个构造函数，其中一个专门给反序列化用。** 注释只有一句 `this constructor only used when deserialize`；另一个接 `ResidentSeriesCounter` 并在构造里 `counter.add(this)`，即把「这张表里驻留了哪些序列」登记出去，供查询侧的元数据裁剪使用。`copy()` 做浅拷贝 map 后重建表并带上 `encryptParameter`；`isSignalMemTable()` 恒 `false` —— 与之相对，`TsFileProcessor.flushOneMemTable()` 会检查 `isSignalMemTable()`，因为关文件时可能塞进一张「信号表」。

## 怎么实现的

**「该不该刷」是两级判定。** `TsFileProcessor.shouldFlush()` 只做转发：`workMemTable == null` 返回 `false`；否则看 `workMemTable.shouldFlush()`，真时顺手 `WritingMetrics.recordMemControlFlushMemTableCount(1)` 再返回 `true`。而 `AbstractMemTable.shouldFlush()` 直接返回那个 `boolean` 字段，字段由 `setShouldFlush()` 置位 —— 也就是说**触发源不在这两个类里**，而在内存配额管理与 `totalPointsNumThreshold` 的比较处。

**flush 一张表是「取队首 -> 建任务 -> 同步刷 -> 记点数」。** `flushOneMemTable()` 先 `flushingMemTables.getFirst()`；若是 signal 表就跳过；若是空表只打日志；否则 `writer.mark()`、`new MemTableFlushTask(memTableToFlush, writer, dataRegionName, dataRegionIdString, isTableModel())`、`flushTask.syncFlushMemTable()`、最后把 `memTableFlushPointCount = memTableToFlush.getTotalPointsNum()`。

**写入侧的顺序是配额先于日志。** `TsFileProcessor.insertTablet` 里 `scheduleMemoryBlock(...)` 返回 `WriteMemoryDelta`，之后才 `walNode.log(...)`；日志失败要 `rollbackMemoryInfo(memIncrements)`。所以在 IoTDB 里「内存先占、日志后写」是显式的：先向内存账本申请额度，拿到额度才允许写日志。

## 关键取舍

**源码事实：** `AbstractMemTable` 把内存拆成 `MEMTABLE_ARRAY` / `MEMTABLE_BINARY` / `MEMTABLE_STRUCTURE` / `MEMTABLE_RECOVERED` 四类配额块；`shouldFlush` 只是一个由 `setShouldFlush()` 置位的普通 `boolean`，`shouldFlush()` 只读；`PrimitiveMemTable` 有一个「只给反序列化用」的构造与一个接 `ResidentSeriesCounter` 的构造；`WritableMemChunk` 与 `AlignedWritableMemChunk` 各自带 `TVLIST_SORT_THRESHOLD` 与 sorted 副本；`release()` 的注释声明「这不是一次堆存活的测量」。

**架构推论：**
- **内存按用途分块，是为了能在压力下选择牺牲谁。** 单一 memSize 只能回答「满了」，四块能回答「是文本列满了还是结构满了」，从而让写入侧能做不同决策（例如只拒绝 TEXT 列）。
- **`shouldFlush` 只是一个标志位，把「该不该刷」的判断权留给上层。** 好处是 flush 触发条件可以随时加（点数、内存、手动命令、关文件），坏处是行为分散在多个调用点，读 `shouldFlush()` 完全看不出原因。
- **对齐与非对齐各一套 chunk，是这个数据模型的根本分叉。** 对齐模型下一次写入横跨多个测量，非对齐模型下每测量独立时间轴；两条路径没法共用一套 `TVList`，所以只能分成两个类。
- **`release()` 显式声明「不证明堆可回收」**，等于承认查询侧持有引用是常态。这是「引用计数式所有权」与「GC 语言」之间的妥协：账本归零不等于内存已还。

**而有一处主核明显更强：** 主核 `engine/db/` 的缓冲池有**唯一的内存归属**：页在 buffer pool 里，pin 计数归零即可被替换，脏页回写时机与替换策略都写在一个文件里，所以「这块内存现在归谁」永远只有一个答案。IoTDB 的内存表把所有权拆成了三层：memtable 的 `WriteMemoryBlock` 记账、TVList 自己的数组池（`PrimitiveArrayManager`）、以及查询持有的 chunk 句柄；`release()` 的注释直接承认三者可以不一致。要在 IoTDB 里排查「为什么释放了内存还没降」，需要同时看三处账本；主核看 pin count 一个数就够。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/AbstractMemTable.java` —— `memTableIdCounter` 与「恢复 WAL 时初始化」的注释、`FIXED_SERIALIZED_SIZE`、四个 `WriteMemoryBlock` 与其 `Category`、`memSize` 的「包含 TEXT 值」注释、`setShouldFlush` / `shouldFlush` 的纯转发、`release()` 里「不是堆存活测量」的注释。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/TsFileProcessor.java` —— `shouldFlush()` 的两级转发与 `recordMemControlFlushMemTableCount`、`flushOneMemTable()` 的取队首 / signal 表跳过 / 空表只打日志 / `writer.mark()` / `syncFlushMemTable()`、`insertTablet` 里 `scheduleMemoryBlock` 与 `walNode.log` 的先后。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/PrimitiveMemTable.java` —— 四个构造（含「只给反序列化用」那个）、`ResidentSeriesCounter` 的注册、`copy()` 带 `encryptParameter`、`isSignalMemTable()` 恒 `false`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/WritableMemChunk.java` —— `workingListForFlush` 的注释、`sortedList` / `sortedRowCount` / `rowWriter`、`TVLIST_SORT_THRESHOLD`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/AlignedWritableMemChunk.java` —— `measurementIndexMap`、`AlignedTVList` 与其 sorted 副本、`dataTypes` 与 `schemaList` 的并列。

## 参考

- [Apache IoTDB 官方文档：存储引擎](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Storage-Engine.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache TsFile 项目主页](https://tsfile.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的内存归属单一（buffer pool + pin count），IoTDB 的 memtable 有三套账。对照两者，给 agent 四条启示：

1. **内存账本要按用途分块。** `MEMTABLE_ARRAY` / `MEMTABLE_BINARY` / `MEMTABLE_STRUCTURE` / `MEMTABLE_RECOVERED` 让压力下的取舍有依据。主核 buffer pool 若只有一个总容量，就无法回答「该淘汰哪类页」。
2. **把「该刷」的判断与「能刷」的动作分开。** `shouldFlush()` 只读标志、`flushOneMemTable()` 只做动作，这样新增触发条件不用改刷盘代码。主核若把判断写进 checkpoint 触发处，每次加条件都要动热路径。
3. **释放接口的注释要说清它不保证什么。** `release()` 明确写「不是堆存活测量」，这是防止下一个人拿它当内存泄漏检查点。主核所有 `*_free` 类接口都该有这样一句。
4. **一个数据模型两套物理布局，就要两个类而不是一堆 `if`。** `WritableMemChunk` 与 `AlignedWritableMemChunk` 的并列，让两种模型的代码互不污染。主核若同时支持行存与列存，也应分成两个实现而不是在同一个结构里加分支。
5. **恢复期的表要能「原样重建」。** `PrimitiveMemTable` 的「只给反序列化用」构造 + `memTableId` 在恢复时初始化，说明快照恢复走的是同构路径。主核的恢复若另建一套结构，就会长期存在两条需要同步维护的代码。
