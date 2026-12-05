---
project: iotdb
feature: insert-tablet
title: Tablet 批写与写入计划节点
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertTabletNode.java
    symbols: [InsertTabletNode, splitByDevice, serializeToWAL, rowCount]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertNode.java
    symbols: [InsertNode, getDeviceID]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertRowsNode.java
    symbols: [InsertRowsNode]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/DataRegion.java
    symbols: [insertTablet, doInsert, splitUnprocessedTabletRows]
---
## 一句话职责

`InsertTabletNode` 是 IoTDB 写入路径上的**列式批写载体**，同时兼任 WAL 的载荷类型（`extends InsertNode implements WALEntryValue`）。它把「一台设备的 N 行 × M 列」摊成 `long[] times` + `BitMap[] bitMaps` + `Object[] columns` 的纯数组结构，自己能按时间分区、按副本组、按设备切分，能序列化成 WAL 字节流，也能反序列化回来。它不负责内存表怎么存、不负责文件怎么写。

## 机制是什么

`InsertTabletNode` 的字段极少但每个都有精确语义：

- `protected long[] times`，注释只有一句：**times 必须有序，排序由 Session API 完成**。也就是说「有序」是调用方的契约，不是节点自己校验的不变式；
- `protected BitMap[] bitMaps` 与 `protected Object[] columns`，每列一个 bitmap 一个值数组，缺值用 bitmap 标记而不是用列里的特殊值；
- `protected int rowCount`；
- `protected List<Integer> range`，注释给了一个完整例子：若本计划是从父计划切出来的，父计划有 5 个时间戳、`range = [1,4,10,12]`，则本计划前 3 个时间戳来自父计划 `[1,4)` 区段、后 2 个来自 `[10,12)` 区段 —— 用途是「把异常回填到父计划时不丢失原本位置」；
- `private Boolean shouldCheckTTL`，一个三态布尔：`null` 表示还没算过，算的时候扫一遍 `measurementSchemas`，只要有 `TSDataType.OBJECT` 类型就置 `false`。

`InsertNode` 是它的父类，提供设备维度的通用能力（`getDeviceID` 等）。`InsertRowsNode` 是同一族的「多行混设备」形态：一个节点里装多条 `InsertRowNode`，对应 `InsertRowsStatement` 这类一次写多设备多测量的语句。

三种形态的分工可以这样理解：`InsertTabletNode` 是「一台设备、多列、多行」的紧凑数组；`InsertRowNode` 是「一台设备、一行」；`InsertRowsNode` 把它们打包，避免一行一个计划节点。

## 怎么实现的

**写入顺序是 TTL → 按设备切 → 逐段写 → 更新 last cache。** `DataRegion.executeInsertTablet` 四步走：先按 `shouldCheckTTL()` 决定调不调 `checkTTL(results, getTTL(...))` 并把返回值当起始行号 `loc`；再 `insertTabletNode.splitByDevice(loc, getRowCount())` 得到 `List<Pair<IDeviceID, Integer>>`（设备 + 该设备在数组里的结束偏移）；再 `splitAndInsert(...)` 真正写；最后若开了 `isLastCacheEnable()` 且本节点不是远端共识 leader 生成的，就调 `tryToUpdateInsertTabletLastCache` —— 注释明确「follower 上不更新 last cache」。

**切分是为了让失败能按行回填。** `splitAndInsert` 先建 `TabletInsertionProgress`（内部一个 `BitSet processedRows`，长度 `rowCount`），再 `splitUnprocessedTabletRows` 得到 `Map<Long, List<int[]>[]>`（时间分区 -> 每设备的行区间列表），最后 `doInsert`。若中途抛 `DataTypeInconsistentException`，代码注释说明该异常会触发 flush，因此 flush 时间必须重算 —— 这是一个「异常改变状态机」的真实案例。

**`TsFileProcessor.insertTablet` 的七步是写入路径最完整的切片。** 依次是 `ensureMemTable(infoForMetrics)`、`workMemTable.checkDataType(insertTabletNode)`、`splitTabletByDevice(insertTabletNode, rangeList)`、`takeAlignedTVListRamCostSnapshotFromDeviceRanges(...)`（只为对齐模型取内存快照）、`scheduleMemoryBlock(...)` 返回 `WriteMemoryDelta memIncrements`、`clearDataRegionReplicaSet(...)`，然后才 `walNode.log(workMemTable.getMemTableId(), insertTabletNode, rangeList)` 并 `walFlushListener.waitForResult()`；只有 `Status.FAILURE` 才抛。异常分支里逐行填 `results[i]`（`IoTDBRuntimeException` 用自己的 error code，其它一律 `INTERNAL_SERVER_ERROR`）再 `rollbackMemoryInfo(memIncrements)`。

**写 WAL 成功之后才写内存。** WAL 之后是 Pipe 的通知（`assignSimpleProgressIndexIfNeeded`、`PipeInsertionDataNodeListener.listenToInsertNode`），然后按 `rangeList` 逐段 `workMemTable.insertAlignedTablet(...)` 或 `workMemTable.insertTablet(...)`，累计 `pointInserted`。顺序是硬约束：先日志后内存，否则崩溃会丢数据。

**序列化是两条独立代码路径。** `serializeToWAL` 与 `deserializeFromWAL` 成套，另有 `serializeAttributes` / `deserialize` 走普通 RPC。`getValidMeasurementNumberForWAL()` 与 `shouldSerializeMeasurementToWAL()` 专门回答「这次写 WAL 要带哪些列」——因为多设备节点里某些设备可能没写某些列。

## 关键取舍

**源码事实：** `times` 的「必须有序」写在字段注释里且依赖 Session API 保证；`range` 字段的注释带一个 `[1,4,10,12]` 的具体例子；`shouldCheckTTL` 是 `Boolean` 三态且只为 `TSDataType.OBJECT` 关掉 TTL 检查；`TsFileProcessor.insertTablet` 里 WAL 写失败要 `rollbackMemoryInfo` 并逐行回填状态；`DataRegion.executeInsertTablet` 里 follower 不更新 last cache。

**架构推论：**
- **把「批」做成计划节点，是为了让批写也走共识与 WAL。** 如果 tablet 只是 RPC 参数，就没法作为 WAL 载荷、没法被共识复制。让 `InsertTabletNode` 同时是 `PlanNode` 与 `WALEntryValue`，等于让「网络传输格式 = 日志格式 = 计划格式」三合一，省掉一次转换。
- **有序性是调用方契约而不是节点不变式。** 这让节点省掉排序开销，但也意味着任何绕过 Session API 的写入方（例如 Pipe 回放、LOAD）都得自己保证有序，否则会得到乱序 TsFile。
- **`range` 字段是分布式失败的必需品。** 只有切分过的计划才需要它，而只要存在多副本/多分区，就一定有切分 —— 这条字段可视为「分布式写入」的指纹。
- **TTL 检查要能整段跳过。** 大 tablet 上逐行判 TTL 很贵，所以用 `shouldCheckTTL` 一次算好、后面复用；`OBJECT` 类型跳过则是因为其 TTL 语义不同。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入入口是「一个函数 + 一个显式事务」：`xid` 传进去，WAL 追加与页修改在同一个临界区内完成，失败就整笔回滚，没有「部分行成功、部分行失败」的中间态。IoTDB 的 tablet 写入天然是**部分成功**的 —— `results` 数组逐行填状态，`BatchProcessException` 携带整张状态表返回，调用方必须自己决定重试哪些行。这既是分布式批写的必然，也意味着任何「写完再算」的逻辑都要处理半成功。主核那种 all-or-nothing 语义在排查时成本低得多。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertTabletNode.java` —— `times` 的「必须有序」注释、`range` 的 `[1,4,10,12]` 例子、`shouldCheckTTL` 的 `OBJECT` 短路、`splitByDevice` / `splitByPartition` / `splitByReplicaSet` 三个切分维度、`serializeToWAL` 与 `deserializeFromWAL`、`getValidMeasurementNumberForWAL`、`markFailedMeasurement`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertNode.java` —— 设备维度的公共能力。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/planner/plan/node/write/InsertRowsNode.java` —— 多行混设备的打包形态。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/DataRegion.java` —— `executeInsertTablet` 的四步顺序、`splitAndInsert` 的 `TabletInsertionProgress`、`DataTypeInconsistentException` 触发 flush 重算的注释、`insertTabletToTsFileProcessor` 的 javadoc（它明确写了「列里的 null 会被后一个非空值替换」）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/memtable/TsFileProcessor.java` —— `insertTablet` 的七步与 `walNode.log` 的位置。

## 参考

- [Apache IoTDB 官方文档：写入接口](https://iotdb.apache.org/UserGuide/latest/API/Programming-Java-Native-API.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache TsFile 项目主页](https://tsfile.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的写入是事务内 all-or-nothing，IoTDB 的 tablet 写入是逐行状态。对照两者，给 agent 五条启示：

1. **先决定「批写的失败语义」。** 若选择部分成功，就必须像 `InsertTabletNode` 一样提供一个逐行状态容器（这里是 `results` 数组），并让异常携带它；否则调用方永远不知道该重试什么。
2. **网络格式、日志格式、计划格式能合一就合一。** `InsertTabletNode` 三合一省掉了转换层与一类不一致 bug。主核若要加复制或逻辑订阅，优先复用同一个结构体而不是新造一个 DTO。
3. **把「已排序」写成契约并留证据。** `times` 的注释说明排序发生在 Session API；主核里凡是依赖外部有序的接口（例如批量 merge），都应在头注释里点名谁负责排序。
4. **切分过的对象要记住原始位置。** `range` 字段的设计值得抄：任何「从大对象切出小对象」的实现，都应带上父对象中的区间，否则错误无法回填。
5. **先日志后内存，且日志失败要能回滚内存预留。** `walNode.log` 之后才是 `workMemTable.insertTablet`，失败时 `rollbackMemoryInfo`。主核 `wal/` 与 `storage/` 的调用顺序若反过来，崩溃后就会看到内存里有、日志里没有的数据。
